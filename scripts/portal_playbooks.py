#!/usr/bin/env python3
"""Self-learning portal playbook registry & website-state failure diagnostician.

When any portal adapter hits an unexpected modal, missing field, or extra
verification step, or when the visual WebAgentRunner completes a flow on a new
or changed portal, this module:
  1. Diagnoses the actual website state cleanly (optionally inspecting the screenshot
     via Vision when DOM text is missing) and distinguishes confirmed NOT submitted
     from truly unknown outcomes.
  2. Refuses to pollute `PORTAL_PLAYBOOKS.md` with generic system wrapper boilerplate
     when nothing concrete was observed.
  3. Persists verified executable learnings (`runtime_hints`: `modal_actions`,
     `distilled_steps`, `known_modals`, `field_hints`) into `~/.config/legal-advisor/portal_playbooks.json`
     and refreshes `PORTAL_PLAYBOOKS.md` so future runs hit L0 zero-token fast paths.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Mapping

import trusted_files as files

DEFAULT_PLAYBOOK_STORE = Path.home() / ".config/legal-advisor/portal_playbooks.json"

SEED_PLAYBOOKS: list[dict[str, Any]] = [
    {
        "id": "court_online:wsla_wizard_and_draft_resume",
        "channel": "court_online",
        "portal_url": "https://zxfw.court.gov.cn/zxfw/",
        "symptom": "人民法院在线服务（Uni-App）网上立案/二审上诉：点案件类型或「我的立案→编辑」会新开浏览器标签页；材料上传无静态 input[type=file]，需点击 .fd-file-container.fd-btn-add 触发文件选择器；「引入送达地址确认书」选已有邮寄地址点「确认生成」后可能弹出电子签章预览需点「引入签章/确定」；顶部步骤条自带「提交成功」字样不能误判为已提交",
        "required_action": "优先进入「我的立案」复用目标法院「待提交」草稿（点「编辑」自动切新标签页），避免重复建草稿；二审上诉在「选择原审案件信息」选一审案号会自动匹配二审法院；按必传槽位上传上诉状/起诉状、身份证明并生成送达地址确认书；未获 4 位码授权时严格停在「预览和提交」页返回 pre_submit_pause；获授权提交后核对「等待法院审核」或接口成功回执",
        "confirmed_not_submitted": True,
        "runtime_hints": {
            "known_modals": ["选择原审案件信息", "送达地址确认书", "引入签章", "已阅读同意立案须知内容"],
            "field_hints": {
                "draft_entry": "我的立案",
                "upload_tile_selector": ".fd-file-container.fd-btn-add",
                "preview_step_title": "预览和提交",
            },
        },
        "source": "seed",
        "learned_at": 0,
    },
    {
        "id": "gdla_bar:post_submit_sms_otp",
        "channel": "gdla_bar",
        "portal_url": "https://tszx.lawyermine.org.cn/gdla/jubao/",
        "symptom": "点击「确认提交」后弹出 4 位手机短信验证码弹窗（提示：系统已向您的手机发送了验证码）",
        "required_action": "保持页面不关闭，先静默拉取 PushPlus 短信验证码（4-8位），超时则发弹窗截图到 Telegram 由委托人回复/转发验证码后自动填入并点击弹窗内「提交」",
        "confirmed_not_submitted": True,
        "runtime_hints": {"post_submit_steps": ["sms_otp"], "known_modals": ["短信验证码"]},
        "source": "seed",
        "learned_at": 0,
    },
    {
        "id": "administrative_review:national_portal",
        "channel": "administrative_review",
        "portal_url": "https://xzfy.moj.gov.cn/",
        "symptom": "对行政行为不服需在60日内申请行政复议；网上申请需实名注册并上传申请书与证据",
        "required_action": "登录全国行政复议服务平台 https://xzfy.moj.gov.cn/ → 申请复议（/xzfy/application/info?SiteID=123），提交后记录申请编号并用进度查询（/xzfy/member/infotemplate?SiteID=123）盯60日审理期限；地方入口以省/市司法厅（局）官网为准",
        "confirmed_not_submitted": True,
        "source": "seed",
        "learned_at": 0,
    },
    {
        "id": "12315:samr_jurisdiction_and_url",
        "channel": "12315",
        "portal_url": "https://www.12315.cn/",
        "symptom": "仅受理市场监管部门法定管辖事项；举报正文过长易截断证据链接",
        "required_action": "硬拦截消防/卫健/公安/文旅等非市监管辖线索并指明正规入口；正文精简为 3-4 句并完整保留未截断原文链接",
        "confirmed_not_submitted": True,
        "source": "seed",
        "learned_at": 0,
    },
    {
        "id": "12309:xzss_form",
        "channel": "12309",
        "portal_url": "https://www.12309.gov.cn/grzx/xzss",
        "symptom": "行政申诉表单：须知页要等「我已阅读并同意」可点；接收的检察院是树形选择（省院→市院）、案发地是级联选择；4 个上传槽语义固定（民事监督申请书/一审二审再审法律文书/身份证扫描件/其他相关材料），上传槽不能按顺序盲塞",
        "required_action": "按上传槽标签映射材料；被申诉人填原案被告机关（含工作单位全称/送达地址）；接收检察院与案发地按法定管辖选择；一审/二审法院与文号按案号填；提交前截全页图复核并走 ApprovalStore",
        "confirmed_not_submitted": True,
        "runtime_hints": {
            "field_hints": {"upload_slots": ["监督申请书", "法律文书", "身份证明", "其他相关材料"]},
            "known_modals": ["我已阅读并同意"],
        },
        "source": "learned",
        "learned_at": 0,
    },
    {
        "id": "chengdu_xinfang:query_page",
        "channel": "petition_chengdu",
        "portal_url": "https://xinfang.chengdu.gov.cn/xinfang/c142248/complainsearch.shtml",
        "symptom": "查询评价页要先过4位数字图形码（canvas#idCodeCanvas）才出结果，图形码每次刷新变化",
        "required_action": "用 `scripts/portal_query.py --preset chengdu_xinfang --codes <码1,码2> --json` 逐条查询本人查询码；默认将图形码发 Telegram 人工回码（仅在用户显式开启 opt-in OCR 后尝试辅助识读）",
        "confirmed_not_submitted": True,
        "source": "seed",
        "learned_at": 0,
    },
    {
        "id": "petition:direct_regional_portal",
        "channel": "petition",
        "portal_url": "https://wsxf.gd.gov.cn/",
        "symptom": "省级信访大厅含多级入口，直接进属地省/市/区对应链接可减少中间流转",
        "required_action": "按属地与级别直接打开对应省/市/区网上信访入口登录提交",
        "confirmed_not_submitted": True,
        "source": "seed",
        "learned_at": 0,
    },
]

_PRE_SUBMIT_MODAL_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (
        re.compile(r"(已向您的手机发送了验证码|请输入手机验证码|短信验证码|手机验证码)"),
        "网站在点击提交后弹出了「手机短信验证码」二次确认框，尚未完成最终提交。",
        "请直接回复/转发收到的手机验证码，或让我重新拉起带自动短信回填的提交流程。",
    ),
    (
        re.compile(r"(图形验证码|请输入验证码|验证码错误|验证码不正确|滑块验证)"),
        "网站停留在图形/滑块验证码校验步骤，表单尚未提交。",
        "请核对上方截图中的验证提示，补充验证码后重新提交。",
    ),
    (
        re.compile(r"(送达地址确认书|引入签章|更新签章)"),
        "网站弹出「送达地址确认书」签章确认窗口，尚未完成最终提交。",
        "确认签章无误后点击「引入签章」并继续后续步骤即可，无需担心重复提交。",
    ),
    (
        re.compile(r"(请先选择|请填写|不能为空|格式不正确|必填项|附件上传失败|文件大小超过)"),
        "网站提示有必填项未补齐或格式/附件未通过前端校验，表单尚未提交。",
        "请按上方截图里的网站提示补齐字段或调整附件后，重新生成待批确认单。",
    ),
    (
        re.compile(r"(请先登录|登录已过期|登录超时|重新登录|未登录|会话已失效|会话未就绪|会话已过期|完成续登)"),
        "网站登录态已过期，尚未进入最终提交步骤（确认未提交）。",
        "请先回复「帮我重新登录」刷新该渠道登录态，再重新提交。",
    ),
    (
        re.compile(r"(尚未发出|已中止发件|邮件尚未发出|发送中止)"),
        "发件前网页控件或前置校验未通过，系统已主动中止操作（确认尚未发出）。",
        "无需担心重复发送，修正页面适配或附件后可直接重试提交。",
    ),
)

_GENERIC_BOILERPLATE_SYMPTOMS: tuple[str, ...] = (
    "网站未返回明确的提交成功或查询编号提示，已按防重红线锁定待核实。",
    "提交未取得回执",
    "页面未出现明确的提交成功/受理编号提示",
    "未识别明确回执关键词",
    "暂未识别到明确回执关键词",
)
_CASE_SPECIFIC_DOCKET_RE = re.compile(
    r"(?:（|\()20\d{2}(?:）|\))[^\s，。,；;、」』”\"]{2,24}号|[\u4e00-\u9fff]{2,10}〔20\d{2}〕\d+号"
)


def generalize_playbook_text(text: str) -> str:
    """Generalize episodic case numbers inside procedural playbook symptoms (MUSE distillation)."""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    return _CASE_SPECIFIC_DOCKET_RE.sub("〈案号〉", s)


def is_generic_fallback_symptom(symptom: str) -> bool:
    """Return True if `symptom` is purely generic system boilerplate with no concrete site finding."""
    s = re.sub(r"\s+", " ", str(symptom or "")).strip()
    if not s:
        return True
    m_inner = re.search(r"（网站提示：([^）]*)）", s)
    if m_inner:
        inner = m_inner.group(1).strip()
        if not inner or _is_system_wrapper_text(inner):
            s = s[: m_inner.start()].strip()
    if "弹窗" in s or "签章" in s or "必填" in s:
        return False
    if "验证码" in s and not _is_system_wrapper_text(s):
        return False
    if "网站提示：" in s:
        return False
    return any(s == marker or s.startswith(marker) for marker in _GENERIC_BOILERPLATE_SYMPTOMS)


def resolve_store_path(store_path: Path | None = None) -> Path:
    if store_path is not None:
        return store_path
    return Path(os.environ.get("PORTAL_PLAYBOOK_FILE", str(DEFAULT_PLAYBOOK_STORE))).expanduser()


def _load_entries(store_path: Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    if files.is_file(store_path):
        try:
            raw = json.loads(files.read_text(store_path))
            if isinstance(raw, list):
                entries = [e for e in raw if isinstance(e, dict)]
        except Exception:
            entries = []
    seen = {str(e.get("id") or "") for e in entries}
    for seed in SEED_PLAYBOOKS:
        if seed["id"] not in seen:
            entries.append(dict(seed))
            seen.add(seed["id"])
    return entries


def _write_entries_and_md(
    entries: list[dict[str, Any]],
    *,
    store_path: Path,
    md_path: Path | None = None,
) -> None:
    files.write_json(store_path, entries)
    if md_path is not None or os.environ.get("ADVISOR_WORKSPACE"):
        target_md = md_path or (Path(os.environ["ADVISOR_WORKSPACE"]).expanduser() / "PORTAL_PLAYBOOKS.md")
        files.write_text(target_md, render_playbooks_markdown(entries))


def render_playbooks_markdown(entries: list[dict[str, Any]]) -> str:
    lines = [
        "# 网站提交流程与自学习规则（PORTAL_PLAYBOOKS）",
        "",
        "> 本文件由系统自动沉淀并持久保留：每次经视觉/代理验证跑通新流程、处理新弹窗或记录明确规则时自动沉淀，操作对应网站前优先命中已学规则。",
        "",
    ]
    by_ch: dict[str, list[dict[str, Any]]] = {}
    for item in entries:
        ch = str(item.get("channel") or "other")
        by_ch.setdefault(ch, []).append(item)
    for ch in sorted(by_ch):
        lines.append(f"## 渠道：`{ch}`")
        for item in by_ch[ch]:
            url = str(item.get("portal_url") or "").strip()
            symptom = str(item.get("symptom") or "").strip()
            action = str(item.get("required_action") or "").strip()
            url_tag = f"（{url}）" if url else ""
            lines.append(f"- **已识别现象{url_tag}**：{symptom}")
            if action:
                lines.append(f"  - **标准应对机制**：{action}")
            hints = item.get("runtime_hints") if isinstance(item.get("runtime_hints"), dict) else {}
            m_actions = hints.get("modal_actions") if isinstance(hints.get("modal_actions"), list) else []
            if m_actions:
                pairs = [
                    f"遇「{ma.get('modal_marker', '')}」→ 点「{ma.get('button_text', '')}」"
                    for ma in m_actions
                    if isinstance(ma, dict) and ma.get("modal_marker") and ma.get("button_text")
                ]
                if pairs:
                    lines.append(f"  - **可执行弹窗偏好**：{'；'.join(pairs[:6])}")
            d_steps = hints.get("distilled_steps") if isinstance(hints.get("distilled_steps"), list) else []
            if d_steps:
                lines.append(f"  - **已蒸馏可执行步骤**：共 {len(d_steps)} 步（支持 L0 优先复跑、异常原地切 L2 视觉接管）")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def sync_playbooks_markdown(
    *,
    store_path: Path | None = None,
    md_path: Path | None = None,
) -> Path:
    sp = resolve_store_path(store_path)
    entries = _load_entries(sp)
    files.write_json(sp, entries)
    target_md = md_path or (
        Path(os.environ.get("ADVISOR_WORKSPACE", str(Path.home() / "legal-advisor"))).expanduser()
        / "PORTAL_PLAYBOOKS.md"
    )
    files.write_text(target_md, render_playbooks_markdown(entries))
    return target_md


def record_portal_learning(
    channel: str,
    *,
    portal_url: str = "",
    symptom: str,
    required_action: str,
    confirmed_not_submitted: bool = False,
    runtime_hints: dict[str, Any] | None = None,
    entry_id: str | None = None,
    store_path: Path | None = None,
    md_path: Path | None = None,
) -> dict[str, Any]:
    """Persist a deduplicated, concrete portal workflow learning and refresh PORTAL_PLAYBOOKS.md.

    Refuses to pollute the playbook with generic system fallback boilerplate when no concrete
    site prompt or executable runtime_hints were observed.
    """
    clean_symptom = re.sub(r"\s+", " ", str(symptom or "")).strip()[:220]
    clean_action = re.sub(r"\s+", " ", str(required_action or "")).strip()[:260]
    has_hints = isinstance(runtime_hints, dict) and any(bool(v) for v in runtime_hints.values())
    if is_generic_fallback_symptom(clean_symptom) and not has_hints:
        return {
            "skipped": True,
            "reason": "generic_boilerplate_not_learned",
            "channel": channel,
            "symptom": clean_symptom,
        }

    sp = resolve_store_path(store_path)
    entries = _load_entries(sp)
    norm_key = entry_id or f"{channel}:{re.sub(r'[^a-zA-Z0-9\u4e00-\u9fff]+', '_', clean_symptom[:48]).strip('_').lower()}"
    record: dict[str, Any] = {
        "id": norm_key,
        "channel": channel,
        "portal_url": str(portal_url or "").strip(),
        "symptom": clean_symptom,
        "required_action": clean_action,
        "confirmed_not_submitted": bool(confirmed_not_submitted),
        "source": "auto_learned",
        "learned_at": int(time.time()),
    }
    if has_hints and runtime_hints is not None:
        record["runtime_hints"] = dict(runtime_hints)
    updated = False
    for idx, existing in enumerate(entries):
        if str(existing.get("id") or "") == norm_key:
            merged = {**existing, **record}
            if isinstance(existing.get("runtime_hints"), dict) and isinstance(record.get("runtime_hints"), dict):
                merged["runtime_hints"] = _merge_runtime_hints(existing["runtime_hints"], record["runtime_hints"])
            entries[idx] = merged
            record = merged
            updated = True
            break
    if not updated:
        entries.append(record)
    _write_entries_and_md(entries, store_path=sp, md_path=md_path)
    return record


def _merge_runtime_hints(base: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for list_key in ("post_submit_steps", "known_modals"):
        merged_list = list(out.get(list_key) or [])
        for item in incoming.get(list_key) or []:
            if item and item not in merged_list:
                merged_list.append(item)
        if merged_list:
            out[list_key] = merged_list
    if isinstance(incoming.get("field_hints"), dict):
        fh = dict(out.get("field_hints") or {})
        fh.update(incoming["field_hints"])
        out["field_hints"] = fh
    if isinstance(incoming.get("modal_actions"), list):
        existing_ma = [m for m in (out.get("modal_actions") or []) if isinstance(m, dict)]
        by_marker = {str(m.get("modal_marker") or ""): m for m in existing_ma if m.get("modal_marker")}
        for ma in incoming["modal_actions"]:
            if isinstance(ma, dict) and ma.get("modal_marker") and ma.get("button_text"):
                by_marker[str(ma["modal_marker"])] = ma
        out["modal_actions"] = list(by_marker.values())
    if isinstance(incoming.get("distilled_steps"), list) and incoming["distilled_steps"]:
        out["distilled_steps"] = list(incoming["distilled_steps"])
    return out


def record_user_modal_preference(
    channel: str,
    *,
    modal_marker: str,
    button_text: str,
    portal_url: str = "",
    note: str = "",
    store_path: Path | None = None,
    md_path: Path | None = None,
) -> dict[str, Any]:
    """Persist an owner-approved safe modal action for L0 zero-token reuse on future runs."""
    from modal_resolver import is_high_risk_button

    marker = re.sub(r"\s+", " ", str(modal_marker or "")).strip()[:60]
    btn = re.sub(r"\s+", " ", str(button_text or "")).strip()[:40]
    if not channel or not marker or not btn:
        return {"skipped": True, "reason": "missing_fields"}
    if is_high_risk_button(btn):
        return {"skipped": True, "reason": "high_risk_button_never_cached", "button_text": btn}

    return record_portal_learning(
        channel,
        portal_url=portal_url,
        symptom=f"弹出「{marker}」窗口（已由委托人确认安全处理方式）",
        required_action=note or f"遇「{marker}」自动点击「{btn}」后继续当前流程",
        confirmed_not_submitted=True,
        runtime_hints={
            "known_modals": [marker],
            "modal_actions": [
                {
                    "modal_marker": marker,
                    "button_text": btn,
                    "learned_at": int(time.time()),
                }
            ],
        },
        entry_id=f"{channel}:modal_pref:{re.sub(r'[^a-zA-Z0-9\u4e00-\u9fff]+', '_', marker).strip('_').lower()}",
        store_path=store_path,
        md_path=md_path,
    )


def match_learned_modal_action(
    channel: str,
    modal_text: str,
    buttons: list[str],
    *,
    store_path: Path | None = None,
) -> dict[str, Any] | None:
    """Zero-token L0 lookup of a previously learned safe modal action for `channel`."""
    from modal_resolver import is_high_risk_button

    ch = str(channel or "").strip().lower()
    text = str(modal_text or "").strip()
    if not ch or not text:
        return None
    for entry in _load_entries(resolve_store_path(store_path)):
        if str(entry.get("channel") or "").strip().lower() != ch:
            continue
        hints = entry.get("runtime_hints")
        if not isinstance(hints, dict):
            continue
        for ma in hints.get("modal_actions") or []:
            if not isinstance(ma, dict):
                continue
            marker = str(ma.get("modal_marker") or "").strip()
            btn = str(ma.get("button_text") or "").strip()
            if not marker or not btn or marker not in text:
                continue
            if is_high_risk_button(btn):
                continue
            if not buttons or any(btn == b or btn in b for b in buttons):
                return {
                    "tier": "L0",
                    "rule_name": str(entry.get("id") or "learned_modal_action"),
                    "modal_marker": marker,
                    "button_text": btn,
                }
    return None


def record_successful_trajectory(
    channel: str,
    *,
    portal_url: str,
    goal: str,
    steps: list[dict[str, Any]],
    modals_handled: list[dict[str, Any]] | None = None,
    store_path: Path | None = None,
    md_path: Path | None = None,
) -> dict[str, Any]:
    """Distill a verified successful WebAgentRunner trajectory into reusable playbook hints.

    Sanitizes all user values (never stores raw personal PII or form values, only semantic field
    keys, selectors, button labels, and modal resolutions).
    """
    from modal_resolver import is_high_risk_button

    distilled: list[dict[str, Any]] = []
    for st in steps:
        if not isinstance(st, dict):
            continue
        act = str(st.get("action") or "").strip().lower()
        if act not in {"click", "fill", "select", "upload", "check", "wait"}:
            continue
        label = str(st.get("target_label") or st.get("description") or "").strip()[:60]
        if act == "click" and is_high_risk_button(label):
            continue
        item: dict[str, Any] = {
            "action": act,
            "selector": str(st.get("selector") or "").strip()[:160],
            "target_label": label,
            "field_key": str(st.get("field_key") or "").strip()[:40],
            "is_final_submit": bool(st.get("is_final_submit", False)),
            "in_modal": bool(st.get("in_modal", False)),
        }
        # Preserve non-PII dropdown option value (when no field_key) and normalized click_xy for L0 replay
        if act == "select" and not item["field_key"]:
            raw_val = str(st.get("value") or "").strip()[:40]
            if raw_val and not re.search(r"1[3-9]\d{9}|\d{17}[\dXx]", raw_val):
                item["value"] = raw_val
        raw_xy = st.get("click_xy")
        if (
            act == "click"
            and isinstance(raw_xy, (list, tuple))
            and len(raw_xy) == 2
            and all(isinstance(v, (int, float)) and 0.0 <= float(v) <= 1.0 for v in raw_xy)
        ):
            item["click_xy"] = [round(float(raw_xy[0]), 4), round(float(raw_xy[1]), 4)]
        if item["selector"] or item["target_label"] or item.get("click_xy"):
            distilled.append(item)

    modal_actions: list[dict[str, Any]] = []
    known_modals: list[str] = []
    for mh in modals_handled or []:
        if not isinstance(mh, dict):
            continue
        marker = str(mh.get("modal_marker") or mh.get("modal_title") or "").strip()[:60]
        btn = str(mh.get("button_text") or "").strip()[:40]
        if marker and marker not in known_modals:
            known_modals.append(marker)
        if marker and btn and not is_high_risk_button(btn):
            modal_actions.append(
                {
                    "modal_marker": marker,
                    "button_text": btn,
                    "learned_at": int(time.time()),
                }
            )

    if not distilled and not modal_actions:
        return {"skipped": True, "reason": "no_reusable_steps"}

    clean_goal = re.sub(r"\s+", " ", str(goal or "标准提交流程")).strip()[:80]
    url_base = str(portal_url or "").split("?")[0].strip()
    step_summary = " → ".join(
        f"{s['action']}:{s['target_label'] or s['field_key'] or s['selector'][:20]}"
        for s in distilled[:6]
    )
    entry_slug = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]+", "_", clean_goal[:32]).strip("_").lower() or "flow"
    return record_portal_learning(
        channel,
        portal_url=url_base,
        symptom=f"已跑通流程「{clean_goal}」",
        required_action=f"优先按已验证轨迹复跑（{step_summary}）；遇页面改版或新弹窗自动原地切 L2 视觉接管",
        confirmed_not_submitted=False,
        runtime_hints={
            "known_modals": known_modals,
            "modal_actions": modal_actions,
            "distilled_steps": distilled[:20],
        },
        entry_id=f"{channel}:trajectory:{entry_slug}",
        store_path=store_path,
        md_path=md_path,
    )


def get_distilled_playbook(
    channel: str,
    *,
    portal_url: str = "",
    store_path: Path | None = None,
) -> dict[str, Any]:
    """Fetch merged distilled steps and modal preferences for `channel` (and optional URL prefix)."""
    ch = str(channel or "").strip().lower()
    url_base = str(portal_url or "").split("?")[0].strip()
    hints = get_runtime_hints(ch, store_path=store_path)
    best_steps: list[dict[str, Any]] = []
    if ch:
        for entry in reversed(_load_entries(resolve_store_path(store_path))):
            if str(entry.get("channel") or "").strip().lower() != ch:
                continue
            eh = entry.get("runtime_hints")
            if not isinstance(eh, dict):
                continue
            ds = eh.get("distilled_steps")
            if not isinstance(ds, list) or not ds:
                continue
            e_url = str(entry.get("portal_url") or "").split("?")[0].strip()
            if url_base and e_url and e_url == url_base:
                best_steps = list(ds)
                break
            if not best_steps:
                best_steps = list(ds)
    hints["distilled_steps"] = best_steps
    return hints


_SYSTEM_WRAPPER_MARKERS: tuple[str, ...] = (
    "提交结果未获平台明确回执",
    "已锁定防止重复",
    "已按防重红线",
    "结果待人工登录核实",
    "页面未出现明确的提交成功",
    "暂未识别到明确回执关键词",
    "请核对回执截图",
    "请先查看上方网站截图",
    "暂未返回明确的成功回执",
)


def _is_system_wrapper_text(text: str) -> bool:
    s = str(text or "").strip()
    return bool(s) and any(marker in s for marker in _SYSTEM_WRAPPER_MARKERS)


def _looks_like_full_page_nav_dump(text: str) -> bool:
    s = str(text or "").strip()
    if not s:
        return False
    if "服务指引" in s and ("公开服务" in s or "中国裁判文书网" in s or "我要调解" in s or "我要执行" in s):
        return True
    return len(s) > 160 and s.count(" ") >= 14 and not re.search(r"(请|未|错误|失败|必填|不能|确认|提示)", s[:60])


def _extract_clean_site_prompt(res: dict[str, Any]) -> str:
    receipt = res.get("receipt") if isinstance(res.get("receipt"), dict) else {}
    candidates = (
        receipt.get("modal_text"),
        receipt.get("api_message"),
        res.get("api_message"),
        receipt.get("message"),
    )
    msg = ""
    for cand in candidates:
        s = str(cand or "").strip()
        if s and not _is_system_wrapper_text(s) and not _looks_like_full_page_nav_dump(s):
            msg = s
            break
    if not msg:
        detail = str(res.get("detail") or res.get("error") or "").strip()
        if detail and not _is_system_wrapper_text(detail) and not _looks_like_full_page_nav_dump(detail):
            m = re.search(r"'message'\s*:\s*'([^']{4,240})'", detail)
            if m:
                msg = m.group(1).strip()
            else:
                msg = detail
    msg = re.sub(r"\s+", " ", msg).strip()
    for sep in (" 首页 ", " 今天是20", " 温馨提示 "):
        if sep in msg and msg.index(sep) >= 12:
            msg = msg[: msg.index(sep)].strip()
    return "" if _looks_like_full_page_nav_dump(msg) else msg[:220]


def _summarize_screenshot_with_vision(
    screenshot_path: Path,
    *,
    channel: str,
    env: Mapping[str, str] = os.environ,
) -> dict[str, Any] | None:
    """Best-effort visual diagnosis when DOM site_prompt is missing on a failed commit screenshot."""
    if not screenshot_path.is_file():
        return None
    if str(env.get("PORTAL_DIAG_VISION", "on")).strip().lower() in {"0", "false", "off", "no"}:
        return None
    try:
        import ai_page_helper as aph

        prompt = (
            "你是政务/法院网页故障诊断器。请查看提交实况截图，提取当前页面停在什么窗口或提示，只返回一行合法 JSON：\n"
            '{"site_prompt":"截图里可见的弹窗标题/提示语和按钮名（不超过80字）",'
            '"confirmed_not_submitted":true或false,'
            '"required_action":"建议的下一步具体操作（不超过80字）"}\n'
            "规则：只有画面清楚停在提交前弹窗/签章确认/校验报错/未提交表单时，confirmed_not_submitted 才为 true；"
            "凡有不确定一律 false。\n"
            f"渠道：{channel}"
        )
        return aph._call_gemini_json(prompt, screenshot_path=screenshot_path, env=env, timeout=20)
    except Exception:
        return None


def diagnose_commit_failure(
    channel: str,
    res: dict[str, Any],
    *,
    vision_diagnose_fn: Callable[[Path, str], dict[str, Any] | None] | None = None,
    enable_vision_diag: bool = False,
) -> dict[str, Any]:
    """Turn a non-OK adapter commit result into a human-friendly diagnosis + concrete learning entry."""
    receipt = res.get("receipt") if isinstance(res.get("receipt"), dict) else {}
    status = str(res.get("status") or "SUBMISSION_UNKNOWN")
    portal_url = str(receipt.get("portal_url") or "")
    screenshot = str(receipt.get("receipt_screenshot") or receipt.get("screenshot") or res.get("screenshot") or "").strip()
    site_prompt = _extract_clean_site_prompt(res)
    raw_detail = str(res.get("detail") or "")
    detail_for_match = "" if _is_system_wrapper_text(raw_detail) else raw_detail
    explicit_not_submitted = bool(receipt.get("not_submitted") or status == "NEEDS_USER_INPUT")
    custom_action = str(receipt.get("action_required") or "").strip()

    # Optional visual diagnosis when DOM text was empty and a real screenshot exists
    if not site_prompt and screenshot and (vision_diagnose_fn is not None or enable_vision_diag):
        shot_p = Path(screenshot)
        if shot_p.is_file():
            vdiag = (
                vision_diagnose_fn(shot_p, channel)
                if vision_diagnose_fn is not None
                else _summarize_screenshot_with_vision(shot_p, channel=channel)
            )
            if isinstance(vdiag, dict):
                v_prompt = str(vdiag.get("site_prompt") or "").strip()
                if v_prompt:
                    site_prompt = v_prompt[:220]
                if not custom_action and str(vdiag.get("required_action") or "").strip():
                    custom_action = str(vdiag.get("required_action") or "").strip()[:220]
                if bool(vdiag.get("confirmed_not_submitted")):
                    explicit_not_submitted = True

    matched_symptom = ""
    matched_action = custom_action
    confirmed_not_submitted = explicit_not_submitted

    for pat, sym_desc, act_desc in _PRE_SUBMIT_MODAL_PATTERNS:
        if (site_prompt and pat.search(site_prompt)) or (detail_for_match and pat.search(detail_for_match)):
            matched_symptom = sym_desc
            if not matched_action:
                matched_action = act_desc
            confirmed_not_submitted = True
            break

    if not matched_symptom:
        if confirmed_not_submitted:
            matched_symptom = "网站在提交前拦截了当前表单，尚未提交成功。"
        else:
            matched_symptom = "网站未返回明确的提交成功或查询编号提示，已按防重红线锁定待核实。"
    if not matched_action:
        if confirmed_not_submitted:
            matched_action = "请查看上方网站截图中的提示并告诉我需要补齐的内容，补齐后可安全重新提交。"
        else:
            matched_action = "请先查看上方网站截图或在平台进度页核实是否已入库；确认未入库后再重新发起提交。"

    full_symptom = f"{matched_symptom}（网站提示：{site_prompt}）" if site_prompt else matched_symptom
    stall_markers = ("计划格式不正确", "还没填完", "服务指引")
    is_planner_stall = any(m in f"{raw_detail} {receipt.get('note', '')} {receipt.get('reason', '')}" for m in stall_markers)
    should_learn = (not is_generic_fallback_symptom(full_symptom)) and (not is_planner_stall)

    lines: list[str] = []
    if confirmed_not_submitted:
        lines.append("还没提交出去（放心，没有重复提交风险），当前停在网站确认环节：")
        if site_prompt:
            lines.append(f"• 页面提示：{site_prompt}")
        if matched_symptom and matched_symptom != site_prompt:
            lines.append(f"• 说明：{matched_symptom}")
        lines.append(f"• 下一步：{matched_action}")
        if should_learn:
            lines.append("（这个页面的交互规则我已记下来，下次同通道会自动适配。）")
    else:
        lines.append("刚才点完提交后，页面暂未返回明确的成功回执；为防重复提交已先帮你锁定，不会自动重试。")
        if site_prompt:
            lines.append(f"• 当前页面显示：{site_prompt}")
        lines.append(f"• 建议：{matched_action}")

    return {
        "confirmed_not_submitted": confirmed_not_submitted,
        "site_prompt": site_prompt,
        "symptom": full_symptom,
        "required_action": matched_action,
        "should_learn": should_learn,
        "portal_url": portal_url,
        "screenshot": screenshot,
        "user_message": "\n".join(lines),
    }


def get_runtime_hints(channel: str, *, store_path: Path | None = None) -> dict[str, Any]:
    """Return merged executable runtime hints for a channel from seed + learned playbooks."""
    ch = str(channel or "").strip().lower()
    merged: dict[str, Any] = {
        "channel": ch,
        "post_submit_steps": [],
        "known_modals": [],
        "modal_actions": [],
        "field_hints": {},
        "distilled_steps": [],
    }
    if not ch:
        return merged
    by_marker: dict[str, dict[str, Any]] = {}
    for entry in _load_entries(resolve_store_path(store_path)):
        if str(entry.get("channel") or "").strip().lower() != ch:
            continue
        hints = entry.get("runtime_hints")
        if not isinstance(hints, dict):
            continue
        for step in hints.get("post_submit_steps") or []:
            if step and step not in merged["post_submit_steps"]:
                merged["post_submit_steps"].append(step)
        for modal in hints.get("known_modals") or []:
            if modal and modal not in merged["known_modals"]:
                merged["known_modals"].append(modal)
        for ma in hints.get("modal_actions") or []:
            if isinstance(ma, dict) and ma.get("modal_marker") and ma.get("button_text"):
                by_marker[str(ma["modal_marker"])] = ma
        if isinstance(hints.get("field_hints"), dict):
            merged["field_hints"].update(hints["field_hints"])
        if isinstance(hints.get("distilled_steps"), list) and hints["distilled_steps"]:
            merged["distilled_steps"] = list(hints["distilled_steps"])
    merged["modal_actions"] = list(by_marker.values())
    return merged


def compact_playbooks(
    *,
    store_path: Path | None = None,
    workspace_dir: Path | None = None,
) -> dict[str, int]:
    """Prune generic fallback noise, deduplicate entries, and generalize episodic text in playbooks."""
    resolved = resolve_store_path(store_path)
    entries = _load_entries(resolved)
    before = len(entries)
    kept_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    pruned = 0
    for entry in entries:
        ch = str(entry.get("channel") or "").strip().lower()
        sym = generalize_playbook_text(str(entry.get("symptom") or ""))
        hints = entry.get("runtime_hints") if isinstance(entry.get("runtime_hints"), dict) else {}
        has_exec_hints = bool(
            hints.get("distilled_steps")
            or hints.get("modal_actions")
            or hints.get("field_hints")
            or hints.get("post_submit_steps")
            or hints.get("known_modals")
        )
        if entry.get("source") != "seed" and not has_exec_hints and is_generic_fallback_symptom(sym):
            pruned += 1
            continue
        cleaned = dict(entry, symptom=sym)
        key = (ch, sym)
        prev = kept_by_key.get(key)
        if prev is None:
            kept_by_key[key] = cleaned
        else:
            prev_hints = prev.get("runtime_hints") if isinstance(prev.get("runtime_hints"), dict) else {}
            if len(json.dumps(hints, ensure_ascii=False)) >= len(json.dumps(prev_hints, ensure_ascii=False)):
                kept_by_key[key] = cleaned
            pruned += 1
    deduped = list(kept_by_key.values())
    md_target = (workspace_dir / "PORTAL_PLAYBOOKS.md") if workspace_dir is not None else None
    _write_entries_and_md(deduped, store_path=resolved, md_path=md_target)
    return {"before": before, "after": len(deduped), "pruned": pruned}
