#!/usr/bin/env python3
"""Daily evening (21:00) silent PushPlus SMS semantic triage & legal advisor digest.

Fetches new SMS records from the user's protected PushPlus relay inbox, strips OTPs
and routine noise at L1, runs PII-sanitized L2 semantic triage against active legal cases
to produce concise actionable advisor opinions, and sends a single Telegram digest ONLY
when at least one actionable legal/official/Tianyi SMS needs attention (strictly silent
when calm).

Security guarantees:
  - Never prints, logs, or writes raw SMS bodies, senders, or OTP codes to disk.
  - Redacts 18-digit ID numbers and 11-digit mobile numbers before any L2 AI call.
"""
from __future__ import annotations

import argparse
import datetime as dt
import legal_deadlines as ld
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from ai_page_helper import sanitize_text_for_ai  # noqa: E402
from io_utils import atomic_write_json, file_lock  # noqa: E402
import sms_backlog
import court_sms
import quiet_messages as quiet
from watch_progress import waiting, important, describe, is_non_substantive_court_reminder
import submission_index
import sms_relay as sr  # noqa: E402
from tg_client import tg_send_text  # noqa: E402

OTP_EXCLUDE_KEYWORDS: tuple[str, ...] = (
    "验证码",
    "校验码",
    "动态码",
    "动态密码",
    "确认码",
    "一次性密码",
)

NOISE_EXCLUDE_PHRASES: tuple[str, ...] = (
    "您收到新邮件，请前往沃邮箱查看详情",
    "申请延期处理",
    "因情况复杂需进一步调处，现延期到",
    "需进一步调处，现延期到",
    "请在5天内评价",
    "满意度评价",
    "邀请您对",
    "回TD",
    "退订回",
    "取件码",
    "菜鸟驿站",
    "丰巢",
    "话费余额",
    "流量提醒",
    "信用卡账单",
    "优惠券",
)

L1_LEGAL_FALLBACK_KEYWORDS: tuple[str, ...] = (
    "12368", "法院", "检察机关", "送达", "判决", "裁定", "应诉", "举证",
    "人民法院",
    "电子送达",
    "传票",
    "裁定书",
    "判决书",
    "开庭",
    "补正",
    "信访",
    "12315",
    "12345",
    "12309",
    "检察院",
    "行政复议",
    "司法局",
    "市场监督",
    "仲裁",
    "天翼通信助理",
    "法律援助",
    "听证",
)


def _today_start_ms(now: dt.datetime | None = None) -> int:
    cur = (now or dt.datetime.now(ld.TZ))
    cur = cur.astimezone(ld.TZ) if cur.tzinfo else cur.replace(tzinfo=ld.TZ)
    start = cur.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp() * 1000)


def _candidate_text(text, receipts):
    compact = re.sub(r"\s+", " ", text).strip()
    if own := submission_index.lookup(receipts, {"text": compact}):
        event = dict(own=own, summary=compact)
        return describe(event) if important(event) else ""
    return compact


def filter_candidate_sms(
    messages: list[dict[str, Any]],
    *,
    since_ms: int,
) -> tuple[list[dict[str, Any]], int, int]:
    """Filter out OTPs and routine noise while advancing cursor safely.

    Returns (candidates, max_ts_ms, total_new_count).
    """
    candidates: list[dict[str, Any]] = []
    max_ts = since_ms
    total_new = 0
    receipts = submission_index.watch_index(preview=True)
    for index, item in enumerate(messages):
        ts = sr._received_at_ms(item) or 0
        if ts and ts <= since_ms:
            continue
        if ts > max_ts:
            max_ts = ts
        text = sr._message_text(item)
        if not text:
            continue
        total_new += 1
        if waiting(text) or any(kw in text for kw in OTP_EXCLUDE_KEYWORDS):
            continue
        if any(phrase in text for phrase in NOISE_EXCLUDE_PHRASES):
            continue
        sender = str(item.get("sender") or item.get("from") or item.get("phone") or "").strip()
        import muse_portal_reader as mpr
        if mpr.is_anonymous_12345_signal(sender, text, receipts=receipts):
            continue
        if is_non_substantive_court_reminder(text):
            continue
        if (
            ("人民法院" in text or "12368" in f"{sender} {text}")
            and mpr.check_local_court_archive(text, reference_date=ts or None).get("status") in {"ALREADY_ARCHIVED_CLOSED", "ALREADY_ARCHIVED"}
        ):
            continue
        compact = _candidate_text(text, receipts)
        if not compact:
            continue
        rec: dict[str, Any] = {
            "sender": sender[:60],
            "text": compact[:500],
            "ts_ms": ts,
            "position": index,
        }
        if ts:
            rec["received_at"] = dt.datetime.fromtimestamp(ts / 1000, ld.TZ).strftime("%H:%M")
        candidates.append(rec)
    return candidates, max_ts, total_new


def load_active_cases_hint(workspace: Path | None = None, *, max_chars: int = 1800) -> str:
    """Load a sanitized summary of active legal cases for matching SMS to cases."""
    ws = workspace or Path(os.environ.get("ADVISOR_WORKSPACE", str(Path.home() / "legal-advisor"))).expanduser()
    for name in ("ACTIVE_CASES_DIGEST.md", "MEMORY.md"):
        p = ws / name
        if p.is_file():
            try:
                raw = p.read_text(encoding="utf-8", errors="ignore")
                if raw.strip():
                    return sanitize_text_for_ai(raw, max_chars=max_chars)
            except Exception:
                continue
    return ""


def _l1_fallback_items(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Conservative L1 fallback when L2 AI is unavailable: never drop legal/court/Tianyi SMS."""
    out: list[dict[str, Any]] = []
    for item in candidates:
        text = str(item.get("text") or "")
        matched = [kw for kw in L1_LEGAL_FALLBACK_KEYWORDS if kw in text or kw == item.get("sender")]
        if not matched:
            continue
        tag = matched[0]
        if tag in {"12368", "人民法院", "电子送达", "传票", "裁定书", "判决书", "开庭", "补正"}:
            advice = "这可能是法院的通知，请尽快查收文书，核对期限。"
        elif any(k in text for k in ("信访", "处理意见", "复查", "复核", "答复")):
            advice = "收到信访或政务答复提示，建议尽快核对原文及 30 日复查期限，需要我跟进直接转发给我。"
        elif any(k in text for k in ("复议", "信息公开", "听证", "告知书", "决定书")):
            advice = "收到政务办理通知，建议核对答复内容与法定救济期限，需要我处理直接告诉我。"
        elif any(k in text for k in ("12315", "12345", "投诉", "举报", "受理", "办结")):
            advice = "收到投诉举报办理通知，请核对处理结果与期限，需要我跟进直接告诉我。"
        else:
            advice = "请看看是否需要回复或申请复查。"
        out.append(
            {
                **court_sms.details(text),
                "category": "actionable_legal",
                "matched_case": "",
                "summary": sanitize_text_for_ai(text, max_chars=80),
                "deadline_hint": "",
                "advice": advice,
                "received_at": str(item.get("received_at") or ""),
                "position": item.get("position"),
            }
        )
    return out


def triage_and_advise_sms(
    candidates: list[dict[str, Any]],
    *,
    known_cases_hint: str = "",
    env: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] = urllib.request.urlopen,
    timeout: int = 30,
) -> dict[str, Any]:
    """Classify candidate SMS with L2 AI and generate concise legal advisor opinions."""
    if not candidates:
        return {"actionable": [], "used_ai": False, "triage_note": "no_candidates"}

    ai_disabled = str(env.get("AI_SMS_TRIAGE", "on")).strip().lower() in {"0", "false", "off", "no"}
    if ai_disabled:
        return {
            "actionable": _l1_fallback_items(candidates),
            "used_ai": False,
            "triage_note": "l1_fallback_disabled",
        }

    sanitized_batch: list[dict[str, Any]] = []
    for idx, msg in enumerate(candidates[:40]):
        sanitized_batch.append(
            {
                "idx": idx,
                "time": str(msg.get("received_at") or ""),
                "sender": sanitize_text_for_ai(str(msg.get("sender") or ""), max_chars=40),
                "text": sanitize_text_for_ai(str(msg.get("text") or ""), max_chars=360),
            }
        )

    prompt = (
        "你是私人法律顾问的每日晚间短信静默分诊与意见助手。请逐条审阅今日收到的非验证码短信，"
        "结合当前活跃案件台账，只返回合法 JSON（不要 markdown 代码块）：\n"
        '{"items":[{"idx":0,"category":"actionable_legal|routine_info|noise",'
        '"matched_case":"匹配到的案件简称，未匹配写空字符串",'
        '"summary":"不超过50字的中文事实摘要",'
        '"deadline_hint":"原文明确提及的期限短语或空字符串",'
        '"advice":"1到2句直接可执行的法律顾问意见（routine_info或noise写空字符串）"}]}\n'
        "分类与意见规则：\n"
        "1. actionable_legal：法院/12368 电子送达、开庭/补正/裁定/判决、信访/12315/12345/行政机关实质答复或办结、"
        "听证通知、律协/司法局/检察院通知、天翼通信助理涉及案件/政务热线的代接留言、相对方或律师重要通知；\n"
        "2. routine_info：纯程序性受理/转办/办理中提醒、无实质结论且无需当事人操作的通知；\n"
        "3. noise：快递物流、营销广告、银行账单、运营商常规提醒、匿名12345工单通知、与实名法律事务无关的日常短信；\n"
        "4. deadline_hint 仅抄录原文期限短语，严禁自行编造具体日期；advice 必须体现法律顾问专业把关（例如信访处理意见提示核对实质结论与30日复查/60日复议期且核对前勿点满意度评价），严禁照抄官样套话『请自行登录平台查看并及时作出评价』。\n"
        + (f"当前活跃案件参考：\n{sanitize_text_for_ai(known_cases_hint, max_chars=1800)}\n" if known_cases_hint else "")
        + f"今日待分诊短信列表：{json.dumps(sanitized_batch, ensure_ascii=False)}"
    )

    import ai_service_client as asc

    model = str(
        env.get("AI_SMS_TRIAGE_MODEL")
        or env.get("AI_INBOX_TRIAGE_MODEL")
        or env.get("MODAL_VISION_MODEL")
        or asc.DEFAULT_GEMINI_VISION_MODEL
    ).strip()
    parsed = asc.call_unified_json(
        prompt,
        {"type": "object", "properties": {"items": {"type": "array"}}, "required": ["items"]},
        gemini_model=model,
        timeout_seconds=timeout,
        env=env,
        opener=opener,
        diag_tag="sms_daily_advisor",
    )
    items = parsed.get("items") if isinstance(parsed, dict) else None
    if not isinstance(items, list):
        return {
            "actionable": _l1_fallback_items(candidates),
            "used_ai": False,
            "triage_note": "l1_fallback_ai_unavailable",
        }

    return _actionable(items, candidates)


def _valid_index(idx, candidates, decided):
    return type(idx) is int and 0 <= idx < len(candidates) and idx not in decided


_SHIRK_ADVICE_RE = re.compile(
    r"请(?:及时|尽快)?登录.{0,22}平台.{0,16}(?:查看|查询).{0,12}(?:并.{0,6}评价|评价)?|及时作出评价"
)


def _clean_advisor_opinion(orig_text: str, advice: str) -> str:
    adv = str(advice or "").strip()
    if not adv or _SHIRK_ADVICE_RE.search(adv):
        if "信访" in orig_text or "处理意见" in orig_text:
            return "核对答复实质结论前请勿点击满意度评价，若不服可在收到之日起三十日内申请信访复查。"
        return "把答复或文书内容发我核对实质结论，我来核算复议或救济期限。"
    return adv


def _actionable(items, candidates):
    actionable: list[dict[str, Any]] = []
    decided = set()
    for entry in items:
        if not isinstance(entry, dict):
            continue
        idx = entry.get("idx")
        if not _valid_index(idx, candidates, decided):
            continue
        category = str(entry.get("category", "")).strip().lower()
        if category in ("routine_info", "noise"):
            decided.add(idx)
        if category != "actionable_legal":
            continue
        decided.add(idx)
        orig = candidates[idx]
        orig_text = str(orig.get("text") or "")
        summary = str(entry.get("summary") or "").strip() or sanitize_text_for_ai(
            orig_text, max_chars=80
        )
        advice = _clean_advisor_opinion(orig_text, str(entry.get("advice") or ""))
        actionable.append(
            {
                **court_sms.details(orig_text),
                "category": "actionable_legal",
                "matched_case": str(entry.get("matched_case") or "").strip(),
                "summary": summary[:120],
                "deadline_hint": str(entry.get("deadline_hint", "")).strip()[:60],
                "advice": advice[:220],
                "received_at": str(orig.get("received_at") or ""),
                "position": orig.get("position"),
            }
        )
    actionable.extend(_l1_fallback_items([item for i, item in enumerate(candidates) if i not in decided]))
    return {
        "actionable": actionable,
        "used_ai": True, "decided": [candidates[i]["position"] for i in decided],
        "triage_note": "ai_semantic_advisor",
    }


def format_daily_sms_digest(
    actionable: list[dict[str, Any]],
    *,
    total_scanned: int = 0,
) -> str:
    """Format a concise Telegram digest with matched cases and legal advisor opinions."""
    if not actionable:
        return ""
    lines = []
    for item in actionable:
        if waiting(item.get("summary", "")) or waiting(item.get("advice", "")):
            continue
        case = quiet.spoken(item.get("matched_case", ""))
        who = quiet.spoken(item.get("court") or item.get("sms_sender") or "")
        summary = quiet.spoken(item.get("summary", "")).rstrip("。！？!?")
        hint = quiet.spoken(item.get("deadline_hint", ""))
        if hint and hint not in summary:
            summary += f"，期限写的是{hint}"
        advice = quiet.spoken(item.get("advice", "")).strip()
        if advice:
            # Collapse internal sentence breaks in advice so summary + advice stays within two natural sentences.
            body_adv = re.sub(r"[。！？!?]+(?=.)", "，", advice.rstrip("。！？!?"))
            advice = body_adv + ("。" if body_adv else "")
        prefix = f"关于{case}，" if case else (f"{who}发来短信，" if who and who not in summary else "")
        text = f"{prefix}{summary}。{advice}" if prefix.endswith("短信，") else f"{prefix}短信里说{summary}。{advice}"
        if len(text) > 175 and advice:
            text = f"{prefix}{summary}。" if prefix.endswith("短信，") else f"{prefix}短信里说{summary}。"
        lines.append(quiet.sms(item, text))
    return quiet.batch(lines)


def fetch_today_sms_messages(
    *,
    since_ms: int,
    env: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] = urllib.request.urlopen,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Fetch recent SMS messages from the user's protected PushPlus relay inbox."""
    if not sr.is_sms_relay_configured(dict(env), for_intercept=False):
        return []
    return sms_backlog.fetch(since_ms=since_ms, env=env, opener=opener, limit=max(10, min(200, limit)))


def _read_cursor(cpath, now):
    since_ms = _today_start_ms(now) - 86400000
    if cpath.is_file():
        try:
            saved = json.loads(cpath.read_text(encoding="utf-8"))
            if isinstance(saved, dict) and isinstance(saved.get("last_ts_ms"), int):
                return saved
        except Exception:
            pass

    return {"last_ts_ms": since_ms}


def _decisions(candidates, result):
    decisions = {item["position"]: item for item in result["actionable"]}
    resolved = set(result.get("decided", []))
    if result.get("triage_note") != "l1_fallback_disabled":
        for item in candidates:
            pos = item["position"]
            if pos not in resolved and pos not in decisions:
                decisions[pos] = sms_backlog.Retry({
                    "summary": sanitize_text_for_ai(item["text"], max_chars=80),
                    "advice": "这条短信暂未完成自动研判，请先看上面摘要，如涉及案件或期限直接转发给我处理。",
                })
    return decisions


def run_daily_sms_advisor(
    *,
    dry_run: bool = False,
    cursor_file: Path | None = None,
    workspace: Path | None = None,
    env: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] = urllib.request.urlopen,
    send_fn: Callable[[str], None] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Run one silent-when-calm daily PushPlus SMS check and advisor opinion pass."""
    if not sr.is_sms_relay_configured(dict(env), for_intercept=False):
        return {"ok": True, "event": "sms_relay_unconfigured", "notified": False, "actionable_count": 0}

    cpath = cursor_file or Path(
        str(env.get("SMS_DAILY_ADVISOR_CURSOR_FILE") or Path.home() / ".config/legal-advisor/sms_daily_advisor_cursor.json")
    ).expanduser()
    cpath.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(cpath):
        cursor = _read_cursor(cpath, now)
        since_ms = cursor["last_ts_ms"]
        try:
            raw_msgs = fetch_today_sms_messages(since_ms=since_ms, env=env, opener=opener)
        except Exception as exc:
            return {"ok": False, "event": "sms_fetch_failed", "error": type(exc).__name__, "notified": False}

        cases_hint = load_active_cases_hint(workspace=workspace)
        triage = {}

        def classify(page):
            candidates, _, _ = filter_candidate_sms(page, since_ms=since_ms)
            try:
                result = triage_and_advise_sms(candidates, known_cases_hint=cases_hint, env=env, opener=opener)
            except Exception:
                result = _actionable([], candidates)
            triage.update(result)
            return _decisions(candidates, result)

        selected, actionable, checkpoint, note = sms_backlog.batch(raw_msgs, cursor, env, opener, classify)
        candidates, _, total_new = filter_candidate_sms(selected, since_ms=since_ms)
        digest = format_daily_sms_digest(actionable, total_scanned=total_new)
        if note and quiet.valid(note):
            message = quiet.batch([*digest.splitlines(), note]) if digest else note
        else:
            message = digest

        notified = False
        if message and not dry_run:
            import chat_activity
            send_fn = chat_activity.sender(send_fn)
            if send_fn is not None:
                notified = send_fn(message) is not False
            else:
                tg_token = str(env.get("TELEGRAM_BOT_TOKEN") or "").strip()
                tg_chat = str(env.get("TELEGRAM_CHAT_ID") or "").strip()
                if tg_token and tg_chat:
                    tg_send_text(tg_token, tg_chat, message, parse_mode=None)
                    notified = True

        if message and not notified and not dry_run:
            return {"ok": False, "event": "send_failed", "notified": False}
        if not dry_run:
            atomic_write_json(cpath, dict(checkpoint, updated_at=int(time.time())), mode=0o600)

    return {
        "ok": True,
        "event": "digest_sent" if notified else ("dry_run" if dry_run and message else "silent_calm"),
        "notified": notified,
        "total_scanned": total_new,
        "candidate_count": len(candidates),
        "actionable_count": len(actionable),
        "used_ai": bool(triage.get("used_ai")),
        "triage_note": str(triage.get("triage_note") or ""),
        "preview": message if dry_run else "",
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Daily 21:00 silent PushPlus SMS semantic triage & advisor opinion")
    ap.add_argument("--dry-run", action="store_true", help="Inspect and print summary without sending Telegram or advancing cursor")
    args = ap.parse_args(argv)
    res = run_daily_sms_advisor(dry_run=args.dry_run)
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
