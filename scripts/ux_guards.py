"""Shared UX guardrails for autonomous silent-mode, continuation gating, and contextual copy."""
from __future__ import annotations

import os
import re
from typing import Any, Mapping
from urllib.parse import urlsplit

_SILENT_AUTO_GOAL = re.compile(
    r"二级静默|B级静默|静默(?:自动|自主)?(?:博弈|跟进|核查|观察|提交|处理|盯办)|自动博弈|零打扰"
)

_CONTINUATION_PREFIXES = (
    "补充", "顺便补充", "再补充", "刚才那个", "上面那个", "上一条",
    "改一下", "不对", "错了", "重新", "还有刚才", "加上", "把刚才", "再加",
    "另外", "忘了说", "顺便",
    "不止", "除了", "还有", "我们的", "那个", "这个", "那两", "这两", "那几", "这几",
    "那件", "这件", "为什么", "怎么", "是不是", "对啊", "不是", "其实",
    "前面", "刚才", "上面", "你说的", "你刚才",
)

_STANDALONE_SHORT_CUE_RE = re.compile(
    r"帮我|查一下|查询|登录|登一下|起草|准备|提交|打开|看看|看下|发给我|提醒|新建|整理|汇总|"
    r"进度|进展|状态|案件|法院|信访|邮箱|信息公开|12315|12345|复议|起诉|上诉|阅卷"
)

_INTERIM_WORKING_NOTE_RE = re.compile(
    r"(?m)^\s*正在[^。\n]{2,80}(?:，|,)?\s*(?:完成后|稍后|随后|接着|马上)(?:继续|再|给你)?(?:处理|核查|回复|同步|告知)[^。\n]*(?:。|$)\s*"
)


def autonomous_mode(env: Mapping[str, str] | None = None) -> bool:
    """Return True when running inside a background autonomous job that must not interrupt the owner."""
    if os.getenv("ADVISOR_AUTONOMOUS_MODE") == "1":
        return True
    return bool(env and str(env.get("ADVISOR_AUTONOMOUS_MODE") or "") == "1")


def autonomous_login_flags(args: Any, *, ignore_bg: bool = False, env: Mapping[str, str] | None = None) -> tuple[bool, bool]:
    """Compute (auto_silent, eff_notify) for login CLI commands."""
    bg = False if ignore_bg else bool(getattr(args, "background", False))
    auto_silent = bg or autonomous_mode(env)
    eff_notify = bool(getattr(args, "notify_telegram", False)) and not auto_silent
    return auto_silent, eff_notify


def autonomous_notify(notify_flag: Any, env: Mapping[str, str] | None = None) -> bool:
    """Return True only when Telegram notifications are enabled and not in autonomous silent mode."""
    return bool(notify_flag) and not autonomous_mode(env)


def silent_autonomous_record(record: Any) -> bool:
    """True for background autonomous/silent-tracking follow-ups that must never request owner login."""
    if not isinstance(record, dict):
        return False
    if record.get("silent") is True:
        return True
    goal = str(record.get("goal") or "")
    if goal.startswith("【新来件自动闭环】"):
        return False
    text = f"{goal}\n{record.get('next_step') or ''}"
    return bool(_SILENT_AUTO_GOAL.search(text))


def is_parallel_continuation_text(text: str) -> bool:
    """True when a short or continuation fragment should stay on the main thread."""
    if any(text.startswith(p) for p in _CONTINUATION_PREFIXES):
        return True
    return len(text) < 12 and not _STANDALONE_SHORT_CUE_RE.search(text)


def strip_interim_working_note(cleaned: str, raw_reply: str) -> str:
    """Drop pure interim tool-chatter lines while preserving concise legal status sentences."""
    stripped = _INTERIM_WORKING_NOTE_RE.sub("", cleaned).strip()
    if stripped:
        return stripped
    return "[SILENT]" if _INTERIM_WORKING_NOTE_RE.fullmatch(cleaned) else raw_reply


def deliver_fallback_text(orig_question: str) -> str:
    """Contextual fallback when a worker finishes with an empty reply."""
    import turn_guard

    topic = turn_guard.extract_task_qualifier(orig_question, max_len=24)
    if topic:
        return f"关于「{topic}」，这次还没能确认结果，请稍后再试一次。"
    return "这次还没能确认结果，请再试一次。"


def deliver_media_caption(
    clean_text: str,
    file_paths: Any,
    photo_paths: Any,
    followup: dict | None,
    orig_question: str,
) -> str:
    """Attach a concise topic caption when sending bare files/photos with empty reply text."""
    if clean_text or not (file_paths or photo_paths):
        return ""
    if isinstance(followup, dict) and followup.get("goal"):
        import followup_runner

        return f"「{followup_runner.title(followup['goal'])}」相关附件"
    import turn_guard

    topic = turn_guard.extract_task_qualifier(orig_question, max_len=24)
    return f"「{topic}」相关附件" if topic else ""


def deferred_login_prompt(text: str, label: str, *, has_card: bool) -> str:
    """Contextual owner prompt when deferring a login request."""
    import login_router
    import turn_guard

    raw = str(text or "")
    topic = (
        turn_guard.extract_task_qualifier(raw, max_len=24)
        if raw and not raw.startswith("/") and not login_router.only(raw)
        else ""
    )
    if has_card:
        if topic:
            return f"关于「{topic}」，方便时请点下方按钮登录{label}，登好后我接着办。"
        return f"方便时请登录{label}。"
    if topic:
        return f"关于「{topic}」，方便时告诉我登录{label}，登好后我接着办。"
    return f"方便时告诉我登录{label}。"


def portal_login_action(profile_key: str, btn_spec: str, portal_url: str) -> str:
    """Choose portal-accurate login phrasing instead of hardcoding a single regional SSO."""
    host_l = (urlsplit(portal_url).hostname or "").lower().rstrip(".")
    is_gd_sso = (
        profile_key in {"petition_guangdong", "petition_shenzhen", "gd_ysqgk"}
        or btn_spec in {"petition:guangdong", "petition:shenzhen", "gd_ysqgk"}
        or host_l.endswith((".gd.gov.cn", ".sz.gov.cn"))
        or host_l in {"gd.gov.cn", "sz.gov.cn"}
    )
    if is_gd_sso:
        return "完成一次粤信签扫码或账号登录"
    if profile_key == "court_online" or btn_spec == "court_online":
        return "完成一次法院平台登录"
    return "完成一次平台登录"


def build_portal_auth_markup(
    profile_key: str,
    btn_spec: str,
    portal_url: str,
    portal_label: str,
    organ: str,
    sub_date: str,
    qcode: str,
    goal: str,
    bridge_state: Any,
    resume_file: Any,
    *,
    silent_auto: bool,
) -> dict[str, Any] | None:
    """Build interactive login keyboard for portal intake unless running in silent autonomous mode."""
    if silent_auto:
        return None
    try:
        import telegram_agy_bridge as bridge

        resume_prompt = (
            f'请使用 python3 scripts/advisor_ops.py portal-read --channel "{profile_key}" --url "{portal_url}" '
            f'--organ "{organ}" --date-hint "{sub_date}" '
            + (f'--query-code "{qcode}" ' if qcode else "")
            + f'--goal "{goal}" 自动读取{organ}的最新答复原文、归档入卷并给出法律顾问建议。'
        )
        bridge.save_post_login_resume(btn_spec, resume_prompt, resume_file=resume_file)
        kb = bridge.build_login_inline_keyboard(btn_spec, state=bridge_state)
        if not kb.get("inline_keyboard"):
            import chat_login as _cl

            kb = _cl.retry(btn_spec, resume_prompt, portal_label)
            if kb.get("inline_keyboard"):
                kb["inline_keyboard"][0][0]["text"] = f"🔐 点我开始登录（{portal_label}）"
        return kb if kb.get("inline_keyboard") else None
    except (ImportError, OSError, ValueError, KeyError, TypeError):
        # Interactive button is optional; caller falls back to text guidance when bridge state is unavailable.
        return None


def portal_auth_advice_line(
    profile_key: str,
    btn_spec: str,
    portal_url: str,
    portal_label: str,
    *,
    silent_auto: bool,
    has_markup: bool,
) -> str:
    """Build the single advisor-guidance bullet for AUTH_REQUIRED portal intake cards."""
    prefix = "• 顾问把关：核对意见书全文前请勿点击「满意度评价」。"
    if silent_auto:
        return f"{prefix}当前为后台静默模式，平台登录态暂未恢复，稍后将自动重试读取处理意见原文并入卷算期。"
    if has_markup:
        action = portal_login_action(profile_key, btn_spec, portal_url)
        return f"{prefix}该平台登录态已过期，点下方按钮{action}，我会自动打开平台读取处理意见原文、入卷算期并给出下一步建议。"
    return f"{prefix}该平台登录态已过期，直接回复「登录{portal_label}」我来发起登录流程，登好后会自动读取处理意见原文、入卷算期并给出下一步建议。"
