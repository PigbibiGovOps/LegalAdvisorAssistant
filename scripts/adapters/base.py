#!/usr/bin/env python3
"""Shared adapter base class, declarative config loader, portal router, and ledger helper."""
from __future__ import annotations

import contextlib
import datetime as dt
import legal_deadlines as ld
import json
import os
import tempfile
import trusted_files as files
from pathlib import Path
from typing import Any

import approval_store as aps
import auth_challenge as ac
import captcha_solver
import gate_check as gc
import session_manager as sm
import sms_relay as sr
import tg_client as tg

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = SCRIPTS_DIR.parent
CHANNELS_CONFIG_PATH = REPO_ROOT / "config" / "channels.json"
CONFIG_PATH = CHANNELS_CONFIG_PATH
DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)


class AdapterError(RuntimeError):
    """Raised when a channel adapter fails closed."""


class PreSubmissionError(AdapterError):
    """The adapter stopped before reaching the external submission action."""


def load_channels_config() -> dict[str, Any]:
    if CONFIG_PATH.is_file():
        try:
            import personal_profile  # noqa: PLC0415

            return personal_profile.load_merged_config("channels", CONFIG_PATH)
        except Exception:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    return {}


def resolve_petition_portal(
    *,
    region: str = "",
    level: str = "",
    target_organ: str = "",
    env: dict[str, str] | os._Environ[str] = os.environ,
) -> dict[str, Any]:
    """Resolve hierarchical/regional online petition portal (district -> city -> province -> national)
    to submit directly at the competent level without unnecessary upper-level transfer delays.
    """
    cfg = load_channels_config()
    portals = cfg.get("petition_portals") or {}
    gd_cities: dict[str, list[str]] = cfg.get("gd_petition_cities") or {}
    gd_districts: dict[str, list[str]] = cfg.get("gd_petition_districts") or {}
    custom_url = str(env.get("PETITION_PORTAL_URL", "")).strip()
    custom_preset = str(env.get("PETITION_SMS_PRESET", "")).strip()

    key_hint = region.strip().lower()
    haystack = f"{region} {target_organ}".strip()
    sms_preset = custom_preset or "guangdong-sso-auth"

    # 1. Explicit 6-digit Guangdong district/county GB/T 2260 code (e.g. 440104 Yuexiu, 440106 Tianhe)
    if len(key_hint) == 6 and key_hint.isdigit() and key_hint.startswith("44") and not key_hint.startswith("4403"):
        dname = (gd_districts.get(key_hint) or [key_hint])[-1]
        return {
            "portal_key": f"gd_{key_hint}",
            "level": "district",
            "display_name": f"{dname}网上信访投诉平台（区县直达）",
            "portal_url": f"https://ts.gdwsxf.gd.gov.cn/{key_hint}/web/index",
            "session_group": "petition_guangdong",
            "sms_preset": sms_preset,
        }

    # 2. Match Guangdong district aliases first (most specific tier -> skips province & city transfer)
    if haystack:
        for code, aliases in gd_districts.items():
            if any(a and a in haystack for a in aliases):
                dname = aliases[-1]
                return {
                    "portal_key": f"gd_{code}",
                    "level": "district",
                    "display_name": f"{dname}网上信访投诉平台（区县直达）",
                    "portal_url": f"https://ts.gdwsxf.gd.gov.cn/{code}/web/index",
                    "session_group": "petition_guangdong",
                    "sms_preset": sms_preset,
                }

    # 3. Match Guangdong city 2-letter codes or city aliases (e.g. gz -> /gz/web/index)
    if key_hint in gd_cities:
        cname = gd_cities[key_hint][-1]
        return {
            "portal_key": f"gd_{key_hint}",
            "level": "city",
            "display_name": f"{cname}网上信访投诉平台（市级直达）",
            "portal_url": f"https://ts.gdwsxf.gd.gov.cn/{key_hint}/web/index",
            "session_group": "petition_guangdong",
            "sms_preset": sms_preset,
        }
    if haystack:
        for code, aliases in gd_cities.items():
            if any(a and a in haystack for a in aliases):
                cname = aliases[-1]
                return {
                    "portal_key": f"gd_{code}",
                    "level": "city",
                    "display_name": f"{cname}网上信访投诉平台（市级直达）",
                    "portal_url": f"https://ts.gdwsxf.gd.gov.cn/{code}/web/index",
                    "session_group": "petition_guangdong",
                    "sms_preset": sms_preset,
                }

    # 4. Direct match against top-level petition_portals (guangdong, shenzhen, sichuan, national)
    if key_hint in portals:
        entry = dict(portals[key_hint])
        entry["portal_key"] = key_hint
        entry.setdefault("session_group", f"petition_{key_hint}")
        if custom_preset:
            entry["sms_preset"] = custom_preset
        return entry

    # Alias match against top-level portals (prefer city -> province -> national)
    ordered_keys = sorted(
        portals.keys(),
        key=lambda k: {"city": 0, "province": 1, "national": 2}.get(str(portals[k].get("level", "")), 3),
    )
    if haystack:
        for pk in ordered_keys:
            p = portals[pk]
            if any(alias and alias in haystack for alias in (p.get("aliases") or [])):
                entry = dict(p)
                entry["portal_key"] = pk
                entry.setdefault("session_group", f"petition_{pk}")
                if custom_preset:
                    entry["sms_preset"] = custom_preset
                return entry

    if level.strip().lower() == "national" and "national" in portals:
        entry = dict(portals["national"])
        entry["portal_key"] = "national"
        entry.setdefault("session_group", "petition_national")
        return entry

    if custom_url:
        return {
            "portal_key": "custom",
            "level": level.strip().lower() or "custom",
            "display_name": "自定义网上信访平台",
            "portal_url": custom_url,
            "session_group": "petition_custom",
            "sms_preset": sms_preset,
        }

    if "national" in portals:
        entry = dict(portals["national"])
        entry["portal_key"] = "national"
        entry.setdefault("session_group", "petition_national")
        return entry
    return {
        "portal_key": "national",
        "level": "national",
        "display_name": "国家信访局网上信访（国家级）",
        "portal_url": "https://wsxf.gjxfj.gov.cn/",
        "session_group": "petition_national",
        "sms_preset": sms_preset,
    }


def append_receipt_to_ledger(
    record: dict[str, Any],
    receipt: dict[str, Any],
    *,
    ledger_path: Path | None = None,
) -> bool:
    """Safely append a submitted receipt entry to `案件总台账.md` without altering existing rows.

    Anonymous `hotline12345` records are strictly isolated from the real-name legal ledger.
    """
    ch = str(record.get("channel") or "").strip()
    identity_mode = str(record.get("identity_mode") or "").strip().lower()
    payload_obj = record.get("payload") if isinstance(record.get("payload"), dict) else {}
    is_anonymous = (
        identity_mode == "anonymous"
        or bool(record.get("anonymous"))
        or bool(payload_obj.get("anonymous"))
        or "匿名反映" in str(record.get("target_label") or "")
    )
    if is_anonymous or (ch == "hotline12345" and identity_mode != "real_name"):
        return False

    target = ledger_path
    if target is None:
        env_p = os.environ.get("LEGAL_LEDGER_PATH", "").strip()
        if env_p:
            target = Path(env_p).expanduser()
        else:
            cand = Path(os.environ.get("LEGAL_CASES_DIR", str(Path.home() / "LegalCases"))).expanduser() / "案件总台账.md"
            target = cand if files.is_file(cand) else (Path.home() / "Dropbox" / "案件总台账.md")
    if not files.is_file(target):
        return False

    today = dt.datetime.now(ld.TZ).date()
    followup_days = 15 if ch in {"womail", "email", "petition"} else 7
    due = (today + dt.timedelta(days=followup_days)).isoformat()
    ref_code = str(
        receipt.get("query_code")
        or receipt.get("case_no")
        or receipt.get("receipt_id")
        or receipt.get("receipt_no")
        or receipt.get("mode")
        or "已提交"
    ).strip()
    for _prefix in ("receipt_keyword:", "url_changed:", "modal_confirmed:", "dom_text:", "submit_response:"):
        if ref_code.startswith(_prefix):
            ref_code = ref_code[len(_prefix):].strip() or "已提交"
            break
    target_label = str(record.get("target_label") or ch).replace("|", "/")
    summary = str(record.get("summary") or "").replace("|", "/")[:80]
    row = f"| {today.isoformat()} | {ch} | {target_label} | {summary} | 回执：{ref_code}（下次查看 {due}） | 在办 |"

    return files.append_ledger(target, row)



class BaseChannelAdapter:
    channel_id: str = ""
    display_name: str = ""
    portal_url: str = ""
    requires_call_brief: bool = False

    def __init__(
        self,
        *,
        approval_store: aps.ApprovalStore | None = None,
        session_mgr: sm.SessionManager | None = None,
        challenge_store: ac.AuthChallengeStore | None = None,
    ) -> None:
        self.approvals = approval_store or aps.ApprovalStore()
        self.sessions = session_mgr or sm.SessionManager()
        self.challenges = challenge_store or ac.AuthChallengeStore()

    def check_session(self) -> dict[str, Any]:
        raise NotImplementedError

    def _is_logged_in_page(self, page: Any) -> bool:
        raise NotImplementedError

    def _prepare_login_page(self, page: Any) -> None:
        """Optional hook to switch to QR login tab before screenshotting."""
        return

    def login_takeover(
        self,
        *,
        ttl_seconds: int = 300,
        on_ready_fn=None,
        on_qr_fn=None,
        allow_web_takeover: bool = True,
    ) -> dict[str, Any]:
        return sm.run_playwright_takeover(
            session_mgr=self.sessions,
            channel=self.channel_id,
            portal_url=self.portal_url,
            is_logged_in_fn=self._is_logged_in_page,
            before_capture_fn=self._prepare_login_page,
            on_ready_fn=on_ready_fn,
            on_qr_fn=on_qr_fn,
            ttl_seconds=ttl_seconds,
            allow_web_takeover=allow_web_takeover,
        )

    def prepare(self, payload: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def commit(self, approval_id: str) -> dict[str, Any]:
        raise NotImplementedError

    def _run_gate_check(self, payload: dict[str, Any]) -> dict[str, Any]:
        with gate_inputs_context(self.channel_id, payload) as (docs, attachments):
            recipients = list(payload.get("to") or [])
            passed, errors, warnings = gc.evaluate_gates(
                channel=self.channel_id,
                docs=docs,
                attachments=attachments,
                recipients=recipients,
                silent_litigation=bool(payload.get("silent_litigation", False)),
                forbid_phones=list(payload.get("forbid_phones") or []),
                require_written_clause=bool(payload.get("require_written_clause", False)),
                identity_mode=str(payload.get("identity_mode") or "real_name"),
            )
        return {"passed": passed, "errors": errors, "warnings": warnings}


@contextlib.contextmanager
def gate_inputs_context(channel: str, payload: dict[str, Any]):
    """Materialize inline payload text, body_file, and upload_map/spec uploads for gate_check without mutating payload."""
    from approval_web_payload import execution_spec, preview_uploads

    docs = [Path(p) for p in (payload.get("docs") or [])]
    extra_uploads = [Path(p) for p in preview_uploads(channel, payload)]
    attachments = list(dict.fromkeys([*(Path(p) for p in (payload.get("attachments") or [])), *extra_uploads]))

    has_draft_doc = any("draft_body" in p.name for p in docs)
    inline_parts: list[str] = []
    if payload.get("body_file"):
        bp = Path(str(payload["body_file"]))
        if bp not in docs:
            try:
                btxt = gc.extract_text(bp).strip()
            except Exception:
                btxt = ""
            if btxt:
                inline_parts.append(btxt)
    if not has_draft_doc:
        for key in ("body_text", "body", "fact_content", "information_name", "doc_no", "description"):
            val = str(payload.get(key) or "").strip()
            if val and val not in inline_parts:
                inline_parts.append(val)
        fvals = payload.get("field_values")
        if isinstance(fvals, dict):
            for val in fvals.values():
                sval = str(val or "").strip()
                if sval:
                    inline_parts.append(sval)
        spec = execution_spec(channel, payload)
        if isinstance(spec, dict):
            for step in spec.get("steps") or []:
                if isinstance(step, dict) and str(step.get("action") or "").strip().lower() == "fill":
                    sval = str(step.get("value") or "").strip()
                    if sval:
                        inline_parts.append(sval)
        if not inline_parts and not docs:
            for key in ("summary", "subject"):
                val = str(payload.get(key) or "").strip()
                if val:
                    inline_parts.append(val)

    with tempfile.TemporaryDirectory(prefix="gate-inline-") as td:
        if inline_parts:
            inline_doc = Path(td) / "inline_payload.md"
            inline_doc.write_text("\n".join(inline_parts), encoding="utf-8")
            docs.append(inline_doc)
        yield docs, attachments


def resolve_captcha_code(
    *,
    challenges: ac.AuthChallengeStore,
    image_path: Path,
    spec: captcha_solver.CaptchaSpec,
    channel: str,
    attempt: int,
    first_caption: str,
    retry_caption: str,
    notify_photo_fn=None,
    notify_text_fn=None,
    ttl_seconds: int = 300,
    policy: captcha_solver.CaptchaPolicy | None = None,
    allow_human_fallback: bool = True,
) -> tuple[str, bool]:
    """Return (code, auto_solved).

    Tries the local vision engine first (bounded by `max_auto_attempts`) and
    falls back to the existing Telegram human-in-the-loop challenge when
    `allow_human_fallback=True`. The code is returned in memory only and is
    never logged here.
    """
    policy = policy or captcha_solver.CaptchaPolicy.load()
    if policy.enabled and attempt <= policy.max_auto_attempts:
        result = captcha_solver.solve_captcha(image_path, spec, policy=policy)
        if result is not None:
            return result.code, True

    if not allow_human_fallback:
        raise AdapterError(f"{spec.label}自动识码未成功（静默巡检模式不打扰人工）")

    challenge = challenges.create_challenge(channel=channel, kind="captcha", ttl_seconds=ttl_seconds)
    caption = first_caption if attempt <= 1 else retry_caption
    if notify_photo_fn:
        notify_photo_fn(image_path, caption)
    elif notify_text_fn:
        notify_text_fn(caption)
    code = challenges.wait_for_code(challenge["challenge_id"], timeout_seconds=float(ttl_seconds))
    return code, False


def collect_portal_sms_otp(
    *,
    channel: str,
    display_name: str,
    since_ms: int,
    modal_screenshot: Path | None = None,
    challenges: ac.AuthChallengeStore | None = None,
    silent_timeout_seconds: float = 25.0,
    user_timeout_seconds: float = 180.0,
    notify_photo_fn=None,
    notify_text_fn=None,
    env: dict[str, str] | os._Environ[str] = os.environ,
) -> tuple[str | None, str]:
    """Collect a post-submit portal SMS OTP while keeping the live browser page open.

    Order:
      1. Silent PushPlus relay inbox polling (4-8 digits) while simultaneously watching
         Telegram fast-track replies (`override_code_fn`) so proactive SMS forwarding
         is consumed immediately.
      2. If not received silently within `silent_timeout_seconds`, send the modal
         screenshot + plain-Chinese prompt to Telegram and wait for the owner's reply.

    Returns `(code, source)` where `source` is `"pushplus"`, `"telegram"`, or
    `"cancelled"` / `"timeout"` (when `code is None`). Never logs raw SMS or OTP.
    """
    ch_store = challenges or ac.AuthChallengeStore()
    chl = ch_store.create_challenge(
        channel=channel,
        kind="sms",
        ttl_seconds=int(silent_timeout_seconds + user_timeout_seconds + 30),
        initial_status="POLLING_SMS",
    )
    chl_id = str(chl["challenge_id"])

    def _tg_photo(img: Path, caption: str) -> None:
        if notify_photo_fn is not None:
            notify_photo_fn(img, caption)
            return
        tok = str(env.get("TELEGRAM_BOT_TOKEN", "")).strip()
        cid = str(env.get("TELEGRAM_CHAT_ID", "")).strip()
        if tok and cid and img.is_file():
            try:
                tg.tg_send_photo(tok, cid, img, caption)
            except Exception:
                pass

    def _tg_text(msg: str) -> None:
        if notify_text_fn is not None:
            notify_text_fn(msg)
            return
        tok = str(env.get("TELEGRAM_BOT_TOKEN", "")).strip()
        cid = str(env.get("TELEGRAM_CHAT_ID", "")).strip()
        if tok and cid:
            try:
                tg.tg_send_text(tok, cid, msg)
            except Exception:
                pass

    try:
        # Phase 1: Silent PushPlus poll ONLY when this channel has a configured intercept preset
        # and lease acquisition succeeds; new/unknown portals jump immediately to manual Telegram SMS.
        if sr.is_sms_relay_configured(env) and channel in sr.CHANNEL_SMS_DEFAULTS:
            lease_ctx, lease_ok = None, False
            try:
                lease_ctx = sr.silent_sms_lease(channel, ttl_seconds=180, env=env)
                lease_info = lease_ctx.__enter__()
                lease_ok = not bool((lease_info or {}).get("skipped"))
            except sr.SmsRelayError:
                lease_ctx = None
                lease_ok = False
            try:
                if lease_ok:
                    code = sr.poll_sms_otp(
                        channel,
                        since_ms=since_ms,
                        timeout_seconds=silent_timeout_seconds,
                        env=env,
                        override_code_fn=lambda: ch_store.try_consume_code(chl_id),
                    )
                    sr.mark_lease_code_read(lease_info, code)
                    return code, "pushplus"
            except ac.AuthChallengeError:
                return None, "cancelled"
            except sr.SmsRelayError:
                pass
            finally:
                if lease_ctx is not None:
                    try:
                        lease_ctx.__exit__(None, None, None)
                    except Exception:
                        pass

        # Phase 2: Human-in-the-loop Telegram fallback (send actual modal screenshot!)
        ch_store.promote_to_waiting_user(chl_id)
        prompt_text = (
            f"【{display_name}｜提交短信确认】网站弹出了手机短信验证码框（页面已保持打开）。\n"
            "请直接回复短信里的数字验证码，或整条转发收到的短信即可（回复「取消」可中止，表单尚未提交）。"
        )
        if modal_screenshot and modal_screenshot.is_file():
            _tg_photo(modal_screenshot, prompt_text)
        else:
            _tg_text(prompt_text)

        try:
            code = ch_store.wait_for_code(chl_id, timeout_seconds=user_timeout_seconds)
            return code, "telegram"
        except ac.AuthChallengeError as exc:
            reason = "cancelled" if "取消" in str(exc) else "timeout"
            return None, reason
    finally:
        ch_store.clear()



