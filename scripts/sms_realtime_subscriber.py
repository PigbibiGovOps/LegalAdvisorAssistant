#!/usr/bin/env python3
"""Real-time async webhook callback and incremental PushPlus relay subscriber for urgent legal SMS.

Architecture:
  1. Push callback (0s latency): Optional authenticated HTTP listener (`POST /webhooks/sms`) bound
     strictly to loopback or private tunnel interface (`SMS_WEBHOOK_BIND_HOST` / `TAKEOVER_BIND_HOST`,
     never `0.0.0.0`). Accepts SmsForwarder / PushPlus JSON pushes or Cloudflare Relay wakeup pings
     authenticated with constant-time Bearer token comparison, buffers inline items in memory only,
     and wakes the subscriber immediately.
  2. Incremental relay subscription (<=60s latency out-of-the-box): Polls `PUSHPLUS_RELAY_INBOX_URL`
     using `?since={last_ts_ms}` during waking hours (`08:30`--`22:00` Asia/Shanghai). Spends zero
     LLM tokens when idle or when incoming messages are OTPs / courier notices / routine ads.
  3. First-time closed-loop execution:
     - Urgent 12368 / court electronic delivery SMS triggers controlled `sign-court-delivery`
       (`0444` read-only PDF archive + `legal_deadlines.py` deadline + `CaseStateStore` / `followup`
       registration + clean Telegram PDF & dispositive excerpt push) right away.
     - Other actionable legal/official SMS runs L1+L2 semantic triage and notifies Telegram immediately.
     - Shares the locked `sms_daily_advisor_cursor.json` checkpoint with the 21:00 daily timer so
       messages handled in real time are never duplicated in the evening safety-net sweep.
"""
from __future__ import annotations

from collections import deque
import datetime as dt
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import urllib.request
from typing import Any, Callable, Mapping

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from io_utils import atomic_write_json, file_lock  # noqa: E402
import court_sms  # noqa: E402
import legal_deadlines as ld  # noqa: E402
import muse_portal_reader as mpr  # noqa: E402
import quiet_messages as quiet  # noqa: E402
import sms_backlog  # noqa: E402
import sms_daily_advisor as sda  # noqa: E402
import sms_relay as sr  # noqa: E402
from tg_client import tg_send_document, tg_send_text  # noqa: E402
from trusted_runtime import child_env, private_cwd  # noqa: E402

MAX_WEBHOOK_BODY_BYTES = 65536
FORBIDDEN_WILDCARD_HOSTS = {"0.0.0.0", "::", "::0", "*", ""}

_COURT_SENDER_OR_BODY_RE = re.compile(r"12368|人民法院|法院|诉讼服务")
_COURT_DELIVERY_HINT_RE = re.compile(
    r"电子送达|文书送达|送达|裁定书|判决书|决定书|调解书|传票|举证通知|应诉通知|补正通知|受理案件通知|\.court\.gov\.cn"
)
_WOMAIL_NEW_MAIL_SMS_RE = re.compile(r"您收到新邮件.{0,24}(?:沃邮箱|查看详情)|沃邮箱.{0,20}收到新邮件")
_TRIVIAL_AUTO_REPLY_RE = re.compile(r"^(?:自动回复|auto[\s-]*reply)[:：]", re.I)
_URL_CANDIDATE_RE = re.compile(r"https://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+")
_TRAILING_URL_PUNCT = ".,;:!?)>]}，。；：！？）》】”’'\""


def is_womail_new_mail_sms(sender: str, text: str) -> bool:
    blob = f"{sender} {text}"
    return bool(_WOMAIL_NEW_MAIL_SMS_RE.search(blob))


def is_quiet_hours(now: dt.datetime | None = None) -> bool:
    """Return True during 22:00--08:30 Beijing Do-Not-Disturb hours."""
    cur = now or dt.datetime.now(ld.TZ)
    cur = cur.astimezone(ld.TZ) if cur.tzinfo else cur.replace(tzinfo=ld.TZ)
    hm = (cur.hour, cur.minute)
    return hm >= (22, 0) or hm < (8, 30)


def is_court_delivery_sms(sender: str, text: str) -> bool:
    blob = f"{sender} {text}"
    return bool(_COURT_SENDER_OR_BODY_RE.search(blob) and _COURT_DELIVERY_HINT_RE.search(blob))


def extract_official_court_delivery_url(text: str) -> str:
    """Return the first official `.court.gov.cn` / `.gov.cn` HTTPS URL in an SMS, or empty string."""
    import channel_adapters as ca

    for m in _URL_CANDIDATE_RE.finditer(str(text or "")):
        cand = m.group(0).rstrip(_TRAILING_URL_PUNCT)
        if not cand:
            continue
        try:
            ca.CourtOnlineAdapter.validate_official_court_delivery_url(cand)
            return cand
        except Exception:
            continue
    return ""


def normalize_webhook_payload(payload: Any, *, now_ms: int | None = None) -> list[dict[str, Any]]:
    """Normalize SmsForwarder / PushPlus / Relay webhook JSON into relay message dicts."""
    ts_default = now_ms if now_ms is not None else int(time.time() * 1000)
    if isinstance(payload, list):
        raw_items = payload
    elif isinstance(payload, dict):
        if isinstance(payload.get("messages"), list):
            raw_items = payload["messages"]
        elif any(payload.get(k) for k in ("content", "body", "text", "msg", "message", "sms_content")):
            raw_items = [payload]
        else:
            raw_items = []
    else:
        raw_items = []

    normalized: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        body = str(
            item.get("body")
            or item.get("content")
            or item.get("text")
            or item.get("msg")
            or item.get("message")
            or item.get("sms_content")
            or ""
        ).strip()
        if not body:
            continue
        sender = str(
            item.get("sender")
            or item.get("from")
            or item.get("phone")
            or item.get("from_phone")
            or ""
        ).strip()
        ts_ms = sr._received_at_ms(item) or ts_default
        normalized.append(
            {
                "sender": sender[:60],
                "body": body[:1000],
                "received_at_ms": int(ts_ms),
            }
        )
    return normalized


def _default_court_delivery_runner(
    *,
    case_no: str,
    delivery_url: str,
    env: Mapping[str, str],
) -> dict[str, Any]:
    uv_bin = Path.home() / ".local/bin/uv"
    ops_script = SCRIPT_DIR / "advisor_ops.py"
    runner = (
        [
            str(uv_bin),
            "run",
            "--no-project",
            "--no-config",
            "--with",
            "playwright",
            "--with",
            "pymupdf",
            "--with",
            "pillow",
            "python3",
        ]
        if uv_bin.is_file()
        else [sys.executable]
    )
    cmd = [*runner, str(ops_script.absolute()), "sign-court-delivery", "--notify-telegram"]
    if case_no:
        cmd.extend(["--case-no", case_no])
    if delivery_url:
        cmd.extend(["--delivery-url", delivery_url])
    run_env = child_env()
    for k, v in env.items():
        if isinstance(k, str) and isinstance(v, str):
            run_env.setdefault(k, v)
    proc = subprocess.run(
        cmd,
        cwd=private_cwd(),
        env=run_env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    out = (proc.stdout or "").strip()
    for line in reversed(out.splitlines()):
        s = line.strip()
        if s.startswith("{"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
    try:
        parsed = json.loads(out)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    return {"ok": False, "signed_count": 0}


def format_realtime_mail_briefing(bounces: list[dict[str, Any]], replies: list[dict[str, Any]]) -> str:
    """Format newly arrived official email replies and bounces into a clean, pure-Chinese Telegram card."""
    import watch_progress as wp

    blocks: list[str] = []
    for b in bounces[:3]:
        subj = str(b.get("subject") or "投递退信").replace("**", "").strip()
        summ = str(b.get("summary") or "目标邮箱退信，请核实有效地址后重发。").replace("**", "").strip()
        blocks.append(f"收到邮箱退信提醒\n• 原主题：{subj[:70]}\n• 详情：{summ}")

    for r in replies[:4]:
        subj = str(r.get("subject") or "来信回复").replace("**", "").strip()
        summ = str(r.get("summary") or "").replace("**", "").strip()
        if not r.get("requires_action") and (
            _TRIVIAL_AUTO_REPLY_RE.match(subj)
            or "验证码" in f"{subj} {summ}"
            or wp.is_procedural_non_substantive_notice(f"{subj} {summ}")
        ):
            continue
        raw_from = str(r.get("from") or "").replace("**", "").strip()
        sender_label = raw_from.split("<")[0].strip(" \"'") or raw_from[:40] or "对方单位"
        dl_hint = str(r.get("deadline_hint") or "").replace("**", "").strip()
        lines = [f"收到政务回信 · {sender_label[:32]}", f"• 事项：{subj[:72]}"]
        if summ:
            lines.append(f"• 要点：{summ}")
        if dl_hint and dl_hint not in summ:
            lines.append(f"• 期限提示：{dl_hint}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _default_womail_intake_runner(
    *,
    now_dt: dt.datetime,
    env: Mapping[str, str],
    send_fn: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    import case_event_bus as ceb
    import case_state as cs
    import channel_adapters as ca
    import deadline_watch as dw
    import matter_autonomy as ma

    ns_path = dw.default_notify_state_path()
    ns_path.parent.mkdir(parents=True, exist_ok=True)
    adapter = ca.WoMailAdapter()
    with file_lock(ns_path.with_suffix(".watch"), timeout_seconds=30.0):
        state = dw.load_notify_state(ns_path)
        new_bounces, new_replies, _ = dw.fetch_womail_alerts(state, dry_run=False, adapter=adapter)

        if new_replies:
            try:
                ma.observe([], new_replies, now_dt.date())
            except Exception:
                pass

        auto_summary: dict[str, Any] = {}
        if new_bounces or new_replies:
            try:
                import autonomous_reply_handler as arh

                auto_summary = arh.enqueue_autonomous_mail_tasks(
                    new_bounces,
                    new_replies,
                    adapter=adapter,
                    now_ts=now_dt.timestamp(),
                )
            except Exception:
                auto_summary = {}

            try:
                cdir_env = str(env.get("LEGAL_CASE_STATE_DIR") or os.environ.get("LEGAL_CASE_STATE_DIR") or "").strip()
                cstore = cs.CaseStateStore(Path(cdir_env).expanduser() if cdir_env else None)
                ceb.ingest_watch_events(
                    cstore,
                    replies=new_replies,
                    bounces=new_bounces,
                    today=now_dt.date(),
                    notify_state=state,
                    dry_run=False,
                )
            except Exception:
                pass

        unhandled_bounces = [b for b in new_bounces if not b.get("auto_handled")]
        unhandled_replies = [r for r in new_replies if not r.get("auto_handled")]

        briefing = format_realtime_mail_briefing(unhandled_bounces, unhandled_replies)
        tg_token = str(env.get("TELEGRAM_BOT_TOKEN") or "").strip()
        tg_chat = str(env.get("TELEGRAM_CHAT_ID") or "").strip()
        sent_docs = 0
        if tg_token and tg_chat:
            for r in unhandled_replies[:4]:
                muid = str(r.get("mail_uid") or "").strip()
                if not muid:
                    continue
                for att_path in adapter.download_reply_attachments(muid):
                    try:
                        tg_send_document(tg_token, tg_chat, att_path, f"邮件附件：{att_path.name}")
                        sent_docs += 1
                    except Exception:
                        pass

        notified = False
        delivery_ok = True
        if briefing:
            try:
                if send_fn is not None:
                    notified = send_fn(briefing) is not False
                    delivery_ok = notified
                elif tg_token and tg_chat:
                    tg_send_text(tg_token, tg_chat, briefing)
                    notified = True
            except Exception:
                notified = False
                delivery_ok = False

        if delivery_ok:
            dw.save_notify_state(ns_path, state)
        return {
            "ok": delivery_ok,
            "bounces": len(new_bounces),
            "replies": len(new_replies),
            "auto_enqueued": len(auto_summary.get("enqueued_followups") or []),
            "attachments_sent": sent_docs,
            "notified": notified,
        }


class RealtimeSmsSubscriber:
    """Event-driven SMS subscriber combining async webhook wakeups with incremental cursor polling."""

    def __init__(
        self,
        *,
        cursor_file: Path | None = None,
        workspace: Path | None = None,
        env: Mapping[str, str] | None = None,
        opener: Callable[..., Any] = urllib.request.urlopen,
        send_fn: Callable[[str], Any] | None = None,
        court_delivery_fn: Callable[..., dict[str, Any]] | None = None,
        womail_intake_fn: Callable[..., dict[str, Any]] | None = None,
        portal_read_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        poll_interval_sec: int = 60,
    ) -> None:
        self.env: dict[str, str] = dict(os.environ if env is None else env)
        self.cursor_file = cursor_file or Path(
            str(
                self.env.get("SMS_DAILY_ADVISOR_CURSOR_FILE")
                or Path.home() / ".config/legal-advisor/sms_daily_advisor_cursor.json"
            )
        ).expanduser()
        self.workspace = workspace or Path(
            self.env.get("ADVISOR_WORKSPACE", str(Path.home() / "legal-advisor"))
        ).expanduser()
        self.opener = opener
        self.send_fn = send_fn
        self.court_delivery_fn = court_delivery_fn
        self.womail_intake_fn = womail_intake_fn
        self.portal_read_fn = portal_read_fn
        self.poll_interval_sec = max(15, min(600, int(poll_interval_sec)))
        self.wakeup = threading.Event()
        self._inline_lock = threading.Lock()
        self._inline_queue: deque[dict[str, Any]] = deque(maxlen=200)
        self._recent_court_triggers: dict[str, float] = {}
        self._recent_portal_triggers: dict[str, float] = {}
        self._last_womail_trigger_ts: float = 0.0
        self._stop = False

    def push_webhook_payload(self, payload: Any, *, now_ms: int | None = None) -> int:
        items = normalize_webhook_payload(payload, now_ms=now_ms)
        if items:
            with self._inline_lock:
                self._inline_queue.extend(items)
        self.wakeup.set()
        return len(items)

    def _peek_inline(self) -> list[dict[str, Any]]:
        with self._inline_lock:
            return list(self._inline_queue)

    def _drain_inline_up_to(self, max_ts_ms: int) -> None:
        with self._inline_lock:
            kept = [
                m
                for m in self._inline_queue
                if (sr._received_at_ms(m) or 0) > max_ts_ms
            ]
            self._inline_queue.clear()
            self._inline_queue.extend(kept)

    def _maybe_trigger_court_delivery(self, sender: str, text: str, *, now_ts: float) -> bool:
        if not is_court_delivery_sms(sender, text):
            return False
        info = court_sms.details(text)
        docket = str(info.get("docket") or "").strip()
        official_url = extract_official_court_delivery_url(text)
        dedupe_seed = f"{docket}|{official_url or hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]}"
        prev_ts = self._recent_court_triggers.get(dedupe_seed)
        if prev_ts is not None and now_ts - prev_ts < 21600:
            return False
        self._recent_court_triggers[dedupe_seed] = now_ts
        if len(self._recent_court_triggers) > 128:
            cutoff = now_ts - 86400
            self._recent_court_triggers = {
                k: ts for k, ts in self._recent_court_triggers.items() if ts >= cutoff
            }
        runner_fn = self.court_delivery_fn or (
            lambda case_no, delivery_url: _default_court_delivery_runner(
                case_no=case_no,
                delivery_url=delivery_url,
                env=self.env,
            )
        )
        try:
            res = runner_fn(case_no=docket, delivery_url=official_url)
        except Exception:
            res = {}
        if isinstance(res, dict) and res.get("ok") and int(res.get("signed_count") or 0) > 0:
            return True
        if official_url and docket:
            try:
                res2 = runner_fn(case_no=docket, delivery_url="")
            except Exception:
                return False
            return bool(isinstance(res2, dict) and res2.get("ok") and int(res2.get("signed_count") or 0) > 0)
        return False

    def process_once(self, *, now: dt.datetime | None = None, dry_run: bool = False) -> dict[str, Any]:
        """Process newly arrived webhook/relay SMS messages immediately when outside quiet hours."""
        cur_dt = now or dt.datetime.now(ld.TZ)
        if is_quiet_hours(cur_dt):
            return {"ok": True, "event": "quiet_hours_deferred", "notified": False, "signed_deliveries": 0}

        has_relay = sr.is_sms_relay_configured(self.env, for_intercept=False)
        inline_items = self._peek_inline()
        if not has_relay and not inline_items:
            return {"ok": True, "event": "idle_unconfigured", "notified": False, "signed_deliveries": 0}

        self.cursor_file.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self.cursor_file):
            cursor = sda._read_cursor(self.cursor_file, cur_dt)
            since_ms = int(cursor.get("last_ts_ms") or 0)
            relay_msgs: list[dict[str, Any]] = []
            if has_relay:
                try:
                    relay_msgs = sda.fetch_today_sms_messages(
                        since_ms=since_ms,
                        env=self.env,
                        opener=self.opener,
                        limit=sms_backlog.PAGE_SIZE,
                    )
                except Exception as exc:
                    if not inline_items:
                        return {
                            "ok": False,
                            "event": "sms_fetch_failed",
                            "error": type(exc).__name__,
                            "notified": False,
                            "signed_deliveries": 0,
                        }
            combined_msgs = [*relay_msgs, *inline_items]
            if not combined_msgs:
                return {"ok": True, "event": "no_new_sms", "notified": False, "signed_deliveries": 0}

            womail_triggered = False
            now_ts = cur_dt.timestamp()
            if not dry_run and now_ts - self._last_womail_trigger_ts >= 30.0:
                has_new_mail_ping = any(
                    (sr._received_at_ms(m) or 0) > since_ms
                    and is_womail_new_mail_sms(
                        str(m.get("sender") or m.get("from") or ""),
                        sr._message_text(m),
                    )
                    for m in combined_msgs
                )
                if has_new_mail_ping:
                    self._last_womail_trigger_ts = now_ts
                    womail_runner = self.womail_intake_fn or (
                        lambda: _default_womail_intake_runner(
                            now_dt=cur_dt,
                            env=self.env,
                            send_fn=self.send_fn,
                        )
                    )
                    try:
                        womail_res = womail_runner()
                        womail_triggered = bool(isinstance(womail_res, dict) and womail_res.get("ok"))
                    except Exception:
                        womail_triggered = False

            cases_hint = ""
            signed_positions: set[int] = set()
            portal_cards: list[tuple[str, dict[str, Any] | None, list[str], str]] = []
            pending_portal_dedupes: set[str] = set()

            def _maybe_run_portal_read(sender_s: str, text_s: str) -> bool:
                task = mpr.plan_portal_read_task(sender_s, text_s)
                if not task:
                    return False
                dedupe_k = hashlib.sha256(
                    f"{task['target_url']}|{task['target_organ']}|{task['submitted_date']}|{task['query_code']}".encode("utf-8")
                ).hexdigest()[:20]
                if dedupe_k in pending_portal_dedupes or (now_ts - self._recent_portal_triggers.get(dedupe_k, 0.0) < 10800):
                    return False
                runner = self.portal_read_fn or (
                    lambda t: mpr.execute_closed_loop_portal_intake(
                        t,
                        today=cur_dt.date(),
                        env=self.env,
                    )
                )
                try:
                    pres = runner(task)
                except Exception:
                    return False
                card = str((pres or {}).get("advisor_card") or "").strip()
                if not card:
                    return False
                pending_portal_dedupes.add(dedupe_k)
                portal_cards.append(
                    (
                        card,
                        pres.get("reply_markup") if isinstance(pres.get("reply_markup"), dict) else None,
                        [str(p) for p in (pres.get("downloaded_files") or []) if str(p).strip()],
                        dedupe_k,
                    )
                )
                return True

            def classify(page: list[dict[str, Any]]) -> dict[int, Any]:
                nonlocal cases_hint
                candidates, _, _ = sda.filter_candidate_sms(page, since_ms=since_ms)
                if not candidates:
                    return {}
                remaining_candidates: list[dict[str, Any]] = []
                auto_resolved_positions: set[int] = set()
                for cand in candidates:
                    c_sender = str(cand.get("sender") or "")
                    c_text = str(cand.get("text") or "")
                    pos = int(cand["position"])
                    if not dry_run and is_court_delivery_sms(c_sender, c_text):
                        local_chk = mpr.check_local_court_archive(c_text, reference_date=cand.get("ts_ms") or None)
                        if local_chk.get("status") in {"ALREADY_ARCHIVED_CLOSED", "ALREADY_ARCHIVED"}:
                            auto_resolved_positions.add(pos)
                            continue
                        if self._maybe_trigger_court_delivery(c_sender, c_text, now_ts=now_ts):
                            signed_positions.add(pos)
                            auto_resolved_positions.add(pos)
                            continue
                        if local_chk.get("status") == "MINIPROGRAM_ONLY_NEEDS_EXPORT" and local_chk.get("message"):
                            portal_cards.append((str(local_chk["message"]), None, [], ""))
                            auto_resolved_positions.add(pos)
                            continue
                    if not dry_run and _maybe_run_portal_read(c_sender, c_text):
                        auto_resolved_positions.add(pos)
                        continue
                    remaining_candidates.append(cand)

                if not remaining_candidates:
                    return {}
                if not cases_hint:
                    cases_hint = sda.load_active_cases_hint(workspace=self.workspace)
                try:
                    result = sda.triage_and_advise_sms(
                        remaining_candidates,
                        known_cases_hint=cases_hint,
                        env=self.env,
                        opener=self.opener,
                    )
                except Exception:
                    result = sda._actionable([], remaining_candidates)
                decisions = sda._decisions(remaining_candidates, result)
                for pos in auto_resolved_positions:
                    decisions.pop(pos, None)
                return decisions

            selected, actionable, checkpoint, note = sms_backlog.batch(
                combined_msgs,
                cursor,
                self.env,
                self.opener,
                classify,
                page_size=sms_backlog.PAGE_SIZE,
            )
            _, _, total_new = sda.filter_candidate_sms(selected, since_ms=since_ms)
            digest = sda.format_daily_sms_digest(actionable, total_scanned=total_new)
            if note and quiet.valid(note):
                message = quiet.batch([*digest.splitlines(), note]) if digest else note
            else:
                message = digest

            notified = False
            portal_notified = False
            portal_delivered = 0
            tg_token = str(self.env.get("TELEGRAM_BOT_TOKEN") or "").strip()
            tg_chat = str(self.env.get("TELEGRAM_CHAT_ID") or "").strip()
            if portal_cards and not dry_run:
                import chat_activity

                sender_cb = chat_activity.sender(self.send_fn)
                for card_txt, card_kb, dl_files, dedupe_k in portal_cards:
                    for fp in dl_files[:3]:
                        f_obj = Path(fp)
                        if tg_token and tg_chat and f_obj.is_file():
                            try:
                                tg_send_document(tg_token, tg_chat, f_obj, f"平台答复附件：{f_obj.name}")
                            except Exception:
                                pass
                    card_sent = False
                    try:
                        if tg_token and tg_chat and card_kb:
                            if chat_activity.recent():
                                card_sent = bool(chat_activity.hold(card_txt, card_kb))
                            else:
                                tg_send_text(tg_token, tg_chat, card_txt, reply_markup=card_kb)
                                card_sent = True
                        elif sender_cb is not None:
                            card_sent = sender_cb(card_txt) is not False
                        elif tg_token and tg_chat:
                            if chat_activity.recent():
                                card_sent = bool(chat_activity.hold(card_txt, None))
                            else:
                                tg_send_text(tg_token, tg_chat, card_txt)
                                card_sent = True
                    except Exception:
                        card_sent = False
                    if card_sent:
                        portal_delivered += 1
                        if dedupe_k:
                            self._recent_portal_triggers[dedupe_k] = now_ts
                portal_notified = portal_delivered == len(portal_cards)

            if message and not dry_run:
                import chat_activity

                sender_cb = chat_activity.sender(self.send_fn)
                try:
                    if sender_cb is not None:
                        notified = sender_cb(message) is not False
                    elif tg_token and tg_chat:
                        tg_send_text(tg_token, tg_chat, message, parse_mode=None)
                        notified = True
                except Exception:
                    notified = False

            if ((message and not notified) or (portal_cards and not portal_notified)) and not dry_run:
                return {
                    "ok": False,
                    "event": "send_failed",
                    "notified": False,
                    "signed_deliveries": len(signed_positions),
                }
            notified = notified or portal_notified
            if not dry_run:
                atomic_write_json(self.cursor_file, dict(checkpoint, updated_at=int(time.time())), mode=0o600)
                self._drain_inline_up_to(int(checkpoint.get("last_ts_ms") or since_ms))

            return {
                "ok": True,
                "event": "processed",
                "notified": notified,
                "actionable_count": len(actionable),
                "portal_cards_sent": len(portal_cards) if portal_notified else 0,
                "signed_deliveries": len(signed_positions),
                "womail_triggered": womail_triggered,
                "message": message or ("\n\n".join(c[0] for c in portal_cards) if portal_cards else ""),
            }

    def run_forever(self) -> None:
        while not self._stop:
            self.wakeup.wait(timeout=self.poll_interval_sec)
            self.wakeup.clear()
            if self._stop:
                break
            try:
                self.process_once()
            except Exception:
                pass


def _extract_bearer_or_header_token(headers: Mapping[str, str]) -> str:
    auth = str(headers.get("Authorization") or headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return str(headers.get("X-Webhook-Token") or headers.get("x-webhook-token") or "").strip()


def start_webhook_server(
    subscriber: RealtimeSmsSubscriber,
    *,
    bind_host: str = "127.0.0.1",
    port: int = 0,
    expected_token: str,
) -> ThreadingHTTPServer:
    """Start a local/tunnel-only authenticated HTTP callback server for instant SMS pushes."""
    clean_host = str(bind_host or "127.0.0.1").strip()
    if clean_host in FORBIDDEN_WILDCARD_HOSTS:
        raise ValueError("安全红线：禁止将短信回调接口绑定到 0.0.0.0 公网通配地址")
    clean_token = str(expected_token or "").strip()
    if not clean_token:
        raise ValueError("短信回调接口必须配置鉴权令牌（SMS_WEBHOOK_TOKEN 或 PUSHPLUS_RELAY_INBOX_TOKEN）")

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return None

        def _authorized(self) -> bool:
            supplied = _extract_bearer_or_header_token(self.headers)
            if not supplied:
                return False
            return hmac.compare_digest(supplied.encode("utf-8"), clean_token.encode("utf-8"))

        def _reply_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.split("?", 1)[0] != "/webhooks/sms/health":
                self._reply_json(404, {"ok": False, "error": "not_found"})
                return
            if not self._authorized():
                self._reply_json(401, {"ok": False, "error": "unauthorized"})
                return
            self._reply_json(200, {"ok": True, "service": "sms_realtime_subscriber"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path.split("?", 1)[0] != "/webhooks/sms":
                self._reply_json(404, {"ok": False, "error": "not_found"})
                return
            if not self._authorized():
                self._reply_json(401, {"ok": False, "error": "unauthorized"})
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            if length < 0 or length > MAX_WEBHOOK_BODY_BYTES:
                self._reply_json(413, {"ok": False, "error": "payload_too_large"})
                return
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                parsed = json.loads(raw_body.decode("utf-8") or "{}")
            except Exception:
                self._reply_json(400, {"ok": False, "error": "invalid_json"})
                return
            queued = subscriber.push_webhook_payload(parsed)
            self._reply_json(202, {"ok": True, "queued": queued})

    srv = ThreadingHTTPServer((clean_host, int(port)), _Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, name="sms-webhook-server", daemon=True).start()
    return srv


def start(
    *,
    token: str,
    chat_id: str,
    workspace: Path,
    send_fn: Callable[[str], Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[RealtimeSmsSubscriber | None, ThreadingHTTPServer | None]:
    """Launch background real-time SMS subscriber (and optional local/tunnel webhook listener)."""
    eff_env = dict(os.environ if env is None else env)
    enabled_raw = str(eff_env.get("SMS_REALTIME_ENABLED", "on")).strip().lower()
    if enabled_raw in {"0", "false", "off", "no", "disabled"}:
        return None, None

    webhook_port = 0
    try:
        webhook_port = int(str(eff_env.get("SMS_WEBHOOK_PORT") or "0").strip() or "0")
    except ValueError:
        webhook_port = 0

    has_relay = sr.is_sms_relay_configured(eff_env, for_intercept=False)
    if not has_relay and webhook_port <= 0:
        return None, None

    try:
        interval = int(str(eff_env.get("SMS_REALTIME_INTERVAL_SEC") or "60").strip() or "60")
    except ValueError:
        interval = 60

    eff_env.setdefault("TELEGRAM_BOT_TOKEN", token)
    eff_env.setdefault("TELEGRAM_CHAT_ID", chat_id)
    sub = RealtimeSmsSubscriber(
        workspace=workspace,
        env=eff_env,
        send_fn=send_fn,
        poll_interval_sec=interval,
    )
    srv: ThreadingHTTPServer | None = None
    if webhook_port > 0:
        bind_host = (
            str(eff_env.get("SMS_WEBHOOK_BIND_HOST") or eff_env.get("TAKEOVER_BIND_HOST") or "127.0.0.1").strip()
            or "127.0.0.1"
        )
        auth_tok = str(
            eff_env.get("SMS_WEBHOOK_TOKEN") or eff_env.get("PUSHPLUS_RELAY_INBOX_TOKEN") or ""
        ).strip()
        if auth_tok and bind_host not in FORBIDDEN_WILDCARD_HOSTS:
            try:
                srv = start_webhook_server(
                    sub,
                    bind_host=bind_host,
                    port=webhook_port,
                    expected_token=auth_tok,
                )
            except OSError as exc:
                print(f"[sms_realtime] webhook bind skipped ({bind_host}:{webhook_port}): {exc}", file=sys.stderr, flush=True)

    threading.Thread(target=sub.run_forever, name="sms-realtime-subscriber", daemon=True).start()
    sub.wakeup.set()
    return sub, srv
