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
    "那件", "这件", "旧的", "为什么", "怎么", "是不是", "对啊", "不是", "其实",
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


_CONVERSATIONAL_NOISE_RE = re.compile(
    r"属于|同一个|报一个|算一个|算一件|一共|多少|没有了|没了|关了|算了|不用|不要|别再|"
    r"是不是|为什么|怎么|如果|因为|所以|但是|不过|其实|已经|觉得|以为|只要|除了|其他|都是|全部|分开算|按.+算"
)
_CHATTY_START_RE = re.compile(
    r"^(?:旧的|新的|那个|这个|这里|那里|不是|没有|没|不|别|就|只|都|也|还|再|那(?!封|份|条)|这(?!封|份|条))"
)
_CHATTY_END_RE = re.compile(r"[吗呢吧啊呀哦哈啦]$")
_PROCEDURAL_LIST_RE = re.compile(
    r"^(?:[一二三再初终]审|一二审|再审|检察院|法院|复议|起诉|上诉|信访|行政|民事|刑事|案件|案子|和|与|及|、)+$"
)
_VAGUE_REGION_ONLY_RE = re.compile(r"(?:^|[的和与及在到向从给把将])(?:省里|市里|区里|县里)")
_STAGE_RULES = (
    (re.compile(r"起草|拟写|代写|帮我写|写一份"), "正在起草「{topic}」", "正在帮你起草文书"),
    (re.compile(r"在线立案|网上立案|预填|填表|填写|提起.*上诉|行政二审|上诉提交|事项申请|在线阅卷|阅卷申请|上传材料|上传诉讼材料"), "正在为你填表准备「{topic}」", "正在为你填表准备"),
    (re.compile(r"处理.*(?:回复|答复|邮件|来信|意见|裁定|通知)"), "正在核对「{topic}」并拟写方案", "正在核对答复并拟写应对方案"),
)
_SUMMARY_INTENT_RE = re.compile(r"汇总|统计|梳理|整理|合并|去重|一共多少|算一下|清单|明细|对账")
_QUERY_INTENT_RE = re.compile(r"查一下|查询|帮我查|查查|查看|查进度|看看|核对|核查")
_LEGAL_TOPIC_RE = re.compile(r"咨询|驳回|上诉|复议|起诉|策略|可行|法条|法律|规定|公开|案子|案件|文书|证据|理由|分析|评估|对比|判断")


def is_natural_matter_clause(clause: str, *, docket_re: re.Pattern[str]) -> bool:
    """Reject conversational chatter/meta-instructions so progress text never quotes raw broken sentences."""
    if docket_re.search(clause):
        return True
    if _CONVERSATIONAL_NOISE_RE.search(clause):
        return False
    if _CHATTY_START_RE.search(clause) or _CHATTY_END_RE.search(clause):
        return False
    if _PROCEDURAL_LIST_RE.fullmatch(clause) or _VAGUE_REGION_ONLY_RE.search(clause):
        return False
    return True


def _infer_continuation_stage(t: str) -> str:
    import turn_guard

    site_label, cont_topic = turn_guard.extract_continuation_context(t)
    head = f"{site_label}已登录" if site_label else "已登录"
    if re.search(r"portal-read|读取|查收|查询|查一下", t):
        return f"{head}，正在接着读取「{cont_topic}」" if cont_topic else f"{head}，正在接着读取答复内容"
    return f"{head}，正在接着处理「{cont_topic}」" if cont_topic else f"{head}，正在接着处理刚才的事项"


def pick_matter_clause(
    cleaned: str,
    *,
    polite_re: re.Pattern[str],
    generic_re: re.Pattern[str],
    cue_re: re.Pattern[str],
    docket_re: re.Pattern[str],
) -> str:
    """Select the first clean, non-conversational matter clause from owner text."""
    for raw in re.split(r"[。！？!?；;，,\n]", cleaned)[:8]:
        clause = raw.strip(" ，,、：:；;“”\"'「」")
        if not clause or generic_re.fullmatch(clause):
            continue
        stripped = polite_re.sub("", clause).strip(" ，,、：:；;")
        if not stripped or generic_re.fullmatch(stripped) or not cue_re.search(stripped):
            continue
        if not is_natural_matter_clause(stripped, docket_re=docket_re):
            continue
        stripped = re.sub(r"^(?:关于|针对|把|将|给)\s*", "", stripped).strip()
        if len(re.findall(r"[\u4e00-\u9fff]", stripped)) >= 3:
            return stripped
    return ""


def _infer_single_stage(t: str, topic: str, neutral: str) -> str:
    for pat, topic_tmpl, bare in _STAGE_RULES:
        if pat.search(t):
            return topic_tmpl.format(topic=topic) if topic else bare
    if _SUMMARY_INTENT_RE.search(t):
        if topic:
            return f"正在整理「{topic}」"
        return "正在帮你汇总整理案件" if re.search(r"案件|案子|审|检察|立案|诉|件", t) else "正在帮你整理汇总"
    if _QUERY_INTENT_RE.search(t):
        return f"正在查询「{topic}」" if topic else ("正在核查法院在线平台" if "法院" in t else "正在帮你查询")
    if topic:
        return f"正在处理「{topic}」"
    return "正在结合案卷和法规核对" if _LEGAL_TOPIC_RE.search(t) else neutral


def infer_initial_stage(prompt_text: str) -> str:
    """Pick a natural initial progress label without quoting raw conversational fragments."""
    import login_router
    import turn_guard

    t = str(prompt_text or "").strip()
    if t.startswith("[系统自动续跑]"):
        return _infer_continuation_stage(t)
    if login_router.only(t):
        return "正在帮你登录"
    topics = turn_guard.extract_task_qualifiers(t)
    if len(topics) >= 2:
        return f"正在一并处理「{topics[0]}」与「{topics[1]}」" if len(topics) == 2 else f"正在一并处理「{topics[0]}」等 {len(topics)} 件事"
    return _infer_single_stage(t, topics[0] if topics else "", turn_guard.NEUTRAL)
