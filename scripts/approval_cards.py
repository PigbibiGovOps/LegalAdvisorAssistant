"""Owner and model views of prepared submissions."""
import hashlib
import os
import re

from pathlib import Path
from typing import Any

import approval_reconciliation as reconciliation
import trusted_files
from approval_files import read_input
from approval_law import agent_hint
from approval_codes import ApprovalError
from approval_codes import _normalize_batch_id, batch_sort_key, confirmation_code
from submission_content import content

_BUILTIN_NAMED_CHANNELS = {
    "womail",
    "court_online",
    "petition",
    "12315",
    "gdla_bar",
    "gd_ysqgk",
    "hotline12345",
}

_HIDDEN_CARD_LABELS = {
    "anonymous",
    "identity_mode",
    "case_id",
    "case_state_id",
    "_approval_id",
    "max_steps",
    "replay_distilled",
    "session_key",
    "portal_key",
    "region",
    "level",
    "deadline_keywords",
    "prefill_spec_json",
    "prefill_upload_base",
    "upload_map",
    "live_prefill",
    "samr_jurisdiction",
    "source_repo",
    "source_issue_number",
    "matter_means",
    "search_keyword",
}

_UPLOAD_SLOT_KEYS = {
    "main_pleading",
    "supporting_materials",
    "attachment_files",
    "pleading_files",
    "evidence_files",
    "id_files",
    "upload_files",
    "files",
}

_FIELD_LABELS_ZH = {
    "body_text": "正文",
    "body": "正文",
    "#body": "填写内容",
    "#content": "填写内容",
    "summary": "事项摘要",
    "subject": "主题",
    "to": "收件人",
    "cc": "抄送",
    "bcc": "密送",
    "target_organ": "受理机关",
    "organ": "受理机关",
    "organ_name": "受理机关",
    "court_name": "受理法院",
    "first_instance_case_no": "原审案号",
    "case_no": "案号",
    "filing_type": "立案类型",
    "cause": "案由",
    "target_subject": "反映对象",
    "respondent": "被反映方",
    "respondent_unit": "被反映单位",
    "respondent_name": "被投诉人",
    "target_enterprise": "企业名称",
    "enterprise_address": "企业地址",
    "fact_content": "事实经过",
    "occurred_date": "发生日期",
    "city": "城市",
    "district": "区县",
    "address_detail": "详细地址",
    "portal_url": "提交网站",
    "phone": "联系电话",
    "contact_phone": "联系电话",
    "contact_name": "联系人",
    "title": "标题",
    "category": "类别",
    "categories": "类别",
    "purpose": "诉求类型",
    "applicant": "申请人",
    "plaintiff": "原告",
    "defendant": "被告",
    "defendant_1": "被告一",
    "defendant_2": "被告二",
    "appellant": "上诉人",
    "appellee": "被上诉人",
    "appellee_1": "被上诉人一",
    "appellee_2": "被上诉人二",
    "first_instance_court": "原审法院",
    "application_type": "申请类型",
    "request_item": "申请类别",
    "application_purpose": "申请用途",
    "inspect_purpose": "申请用途",
    "inspect_content": "需查阅内容",
    "inspect_scope": "需查阅内容",
    "inspect_mode": "阅卷方式",
    "other_note": "其他说明",
    "other_notes": "其他说明",
    "remark": "备注说明",
    "note": "说明",
    "appeal_claims": "上诉请求",
    "appeal_facts": "事实与理由",
    "facts_and_reasons": "事实与理由",
    "claims": "诉讼请求",
    "delivery_address": "送达地址",
    "delivery_email": "电子送达邮箱",
    "matter_title": "申请事项",
    "matter_type": "事项类型",
    "matter_description": "申请说明",
    "description": "说明",
    "reason": "申请理由",
    "application_reason": "申请理由",
    "request_content": "请求事项",
    "evidence_name": "证据名称",
    "evidence_source": "证据来源",
}

_SELECTOR_SUFFIX_RE = re.compile(r"（(?:#|\.|input|textarea|select|\[|xpath=|text=)[^）]{1,80}）$")
_RAW_SELECTOR_RE = re.compile(r"^(?:#|\.|input\[|textarea\[|select\[|xpath=|css=|text=)")


def format_matter_ref(summary: Any, recipient: str = "") -> str:
    """Format a matter summary cleanly without nested book-title quotes or repeated recipient clauses."""
    s = re.sub(r"\s+", " ", str(summary or "").strip())
    if not s:
        return "这份材料"
    if recipient and recipient in s:
        dedup = re.sub(rf"(?:向|至|致){re.escape(recipient)}", "", s).strip()
        if dedup:
            s = dedup
    if "《" in s or "》" in s:
        clean_inner = s.replace("《", "「").replace("》", "」")
        return f"「{clean_inner}」"
    if len(s) > 22 and s.startswith(("就", "关于", "针对", "申请", "请求", "提起", "向")):
        return f"「{s}」"
    return f"《{s}》"


def _clean_field_label(raw_label: Any, *, builtin_channel: bool = True) -> str:
    lbl = str(raw_label or "").strip()
    if not lbl:
        return "信息"
    if lbl in _FIELD_LABELS_ZH:
        return _FIELD_LABELS_ZH[lbl]
    if builtin_channel:
        lbl = _SELECTOR_SUFFIX_RE.sub("", lbl).strip()
        if lbl in _FIELD_LABELS_ZH:
            return _FIELD_LABELS_ZH[lbl]
        if _RAW_SELECTOR_RE.match(lbl):
            return "填写内容"
    if re.fullmatch(r"[a-z][a-z0-9_]{1,40}", lbl):
        return "补充项"
    return lbl


def _preview_path(record, label, value):
    digest = hashlib.sha256(value.encode()).hexdigest()
    title = str(record.get("summary") or "材料")
    filename = re.sub(r"[^一-鿿a-zA-Z0-9_-]", "", title[:24] + "的" + str(label)[:12])
    return Path.home() / ".config/legal-advisor/artifacts" / digest / (filename + ".txt")


def _is_redundant_upload_slot(raw_label: str, value: str, file_names: set[str]) -> bool:
    if raw_label in _UPLOAD_SLOT_KEYS:
        return True
    if not file_names or raw_label in {"材料名称", "主题", "标题"}:
        return False
    parts = [p.strip() for p in str(value).split("、") if p.strip()]
    return bool(parts) and all(p in file_names for p in parts)


_PARTY_PREFIX_RE = re.compile(
    r"^(?:被上诉人[一二三四五1-9]?|上诉人|被申请人[一二三四五1-9]?|申请人|被告[一二三四五1-9]?|原告[一二三四五1-9]?|第三人[一二三四五1-9]?)"
)


def _split_party_prefix(label: str) -> tuple[str, str]:
    m = _PARTY_PREFIX_RE.match(label)
    if not m:
        return "", label
    return m.group(0), label[m.end() :]


def _synonym_merge_action(prev_label: str, cur_label: str) -> str:
    """Return 'skip', 'upgrade', or '' when two rendered fields carry the exact same value."""
    if prev_label == cur_label:
        return "skip"
    p_party, p_core = _split_party_prefix(prev_label)
    c_party, c_core = _split_party_prefix(cur_label)
    if p_party and c_party and p_party != c_party:
        return ""
    if p_party != c_party:
        if p_core and p_core == c_core:
            return "upgrade" if (not p_party and c_party) else "skip"
        return ""
    # Same party prefix (including both empty)
    if p_core in c_core or c_core in p_core:
        return "skip"
    if {p_core, c_core} <= {"标的金额", "标的额"}:
        return "skip"
    if p_core.endswith("日期") and c_core.endswith("日期") and ("裁判" in p_core or "裁定" in p_core) and ("裁判" in c_core or "裁定" in c_core):
        return "skip"
    return ""


def _preview(record):
    fields, files = content(record)
    channel = str(record.get("channel") or "").strip()
    summary = str(record.get("summary") or "").strip()
    target = str(record.get("target_label") or "").strip()
    file_names = {Path(path).name for path in files}
    documents = {}
    lines = []
    emitted: list[tuple[str, str, int]] = []

    if channel == "hotline12345" and (
        "identity_mode" in (record.get("payload") or {}) or "anonymous" in (record.get("payload") or {})
    ):
        mode_zh = "匿名" if record.get("identity_mode") == "anonymous" else "实名"
        if mode_zh not in summary:
            lines.append(f"• 提交身份：{mode_zh}")

    for raw_key, raw in fields:
        if raw in (None, "", []):
            continue
        key_s = str(raw_key or "").strip()
        if key_s in _HIDDEN_CARD_LABELS:
            continue
        is_builtin = channel in _BUILTIN_NAMED_CHANNELS
        if is_builtin and key_s in {"操作目的", "agent_goal"}:
            continue
        value = "、".join(map(str, raw)) if isinstance(raw, list) else str(raw).strip()
        if not value:
            continue
        if _is_redundant_upload_slot(key_s, value, file_names):
            continue
        if is_builtin and key_s in {"点击选项", "打开网页"} and _RAW_SELECTOR_RE.match(value):
            continue
        label = _clean_field_label(key_s, builtin_channel=is_builtin)
        if label == "提交网站" and is_builtin:
            continue
        if label in {"受理法院", "法院", "受理机关"} and value in target:
            continue
        if label == "事项摘要" and value == summary:
            continue
        if label.endswith("简称") and any(value in prev_val for _, prev_val, _ in emitted):
            continue
        norm_val = re.sub(r"\s+", "", value)
        merged = False
        for idx_e, (prev_label, prev_norm, line_idx) in enumerate(emitted):
            if prev_norm != norm_val:
                continue
            action = _synonym_merge_action(prev_label, label)
            if action == "skip":
                merged = True
                break
            if action == "upgrade":
                if not lines[line_idx].endswith("》"):
                    lines[line_idx] = _field_line(label, value)
                emitted[idx_e] = (label, prev_norm, line_idx)
                merged = True
                break
        if merged:
            continue
        limit = 600 if record.get("payload", {}).get("matter_means") else 220
        if len(value) > limit and label not in {"收件人", "抄送", "密送", "主题", "提交网站"}:
            path = _preview_path(record, label, value)
            documents[path] = value
            lines.append(f"• {label}：篇幅较长，完整内容见上方《{path.name}》")
        else:
            lines.append(_field_line(label, value))
        emitted.append((label, norm_val, len(lines) - 1))
    if files:
        unique_names = list(dict.fromkeys(Path(path).name for path in files))
        lines.append("• 附件：" + "、".join(unique_names))
    return lines, documents, files


def preview_documents(record: dict[str, Any], *, max_files: int | None = None, on_refused=None) -> list[Path]:
    """Collect complete long fields, supporting drafts and the actual uploads."""
    payload = record["payload"]
    _, documents, files = _preview(record)
    for path, body in documents.items():
        trusted_files.write_text(path, body)
    paths = list(documents)
    # An unaddressed draft has no outbound message yet. Keep its source files available for review.
    if record.get("channel") == "womail" and not payload.get("body") and not payload.get("to"):
        paths.extend(Path(p) for p in payload.get("docs") or [])
    paths.extend(Path(p).expanduser() for p in files)
    out = []
    for path in dict.fromkeys(paths):
        try:
            with read_input(path):
                pass
        except ApprovalError as exc:
            if on_refused:
                on_refused(str(exc))
            continue
        out.append(path)
    return out[:max_files]


def prepared_result(record, **details):
    return {
        "ok": True,
        "approval_id": record["approval_id"],
        "status": record["status"],
        "payload_hash": record["payload_hash"],
        "card_text": format_telegram_card(record, owner=os.getenv("ADVISOR_BROKERED") != "1"),
        "preview_screenshot": record["preview_screenshot"],
        **({"law_check": record["law_check"], **agent_hint(record)} if "law_check" in record else {}),
        **details,
    }


def _field_line(label, value):
    if label in {"正文", "投诉内容", "填写内容", "事实经过"} and ("\n" in value or len(value) > 70):
        return f"• {label}：\n{value}"
    return f"• {label}：{value}"


def _item(record, *, index: int | None = None):
    target = str(record.get("target_label") or "").replace("（每日1件稀缺配额）", "")
    summary = str(record.get("summary") or "").strip()
    anonymous = record.get("identity_mode") == "anonymous"
    prefix = f"{index}. " if index is not None else ""
    if record["channel"] == "womail" and record["payload"].get("to"):
        ref = format_matter_ref(summary)
        headline = f"{prefix}{ref}这封{'匿名' if anonymous else ''}邮件准备好了，你看看："
    else:
        site, _, recipient = target.partition(" → ")
        ref = format_matter_ref(summary, recipient=recipient)
        where = f"通过{site}交给{recipient}" if recipient else f"交到{target}"
        headline = f"{prefix}{ref}准备好了，{where}{'，匿名提交' if anonymous else ''}。你看看："

    detail_lines = list(_preview(record)[0])
    notices: list[str] = []
    if anonymous:
        notices.append("提示：正文和附件里请确认未留个人身份信息。")
    if record["channel"] == "petition":
        notices.append("提示：信访每天只能交一件，交了今天就不能再交别的。")
    import proof_review

    for extra in (
        proof_review.approval(record),
        (record.get("law_check") or {}).get("summary"),
        record.get("call_brief_card"),
    ):
        if extra:
            notices.append(str(extra).strip())

    blocks = [headline]
    if detail_lines:
        blocks.append("\n".join(detail_lines))
    if notices:
        blocks.append("\n".join(notices))
    return "\n\n".join(blocks)


def format_telegram_card(
    record: dict[str, Any],
    *,
    number: int | None = None,
    total: int | None = None,
    owner: bool = True,
) -> str:
    return format_batch_telegram_card([record], number=number, total=total, owner=owner)


def group_records_by_batch(records: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group records sharing the same non-empty (batch_id, confirm_code) while preserving order."""
    groups: list[list[dict[str, Any]]] = []
    batch_index: dict[tuple[str, str], int] = {}
    for rec in records:
        bid = _normalize_batch_id(rec.get("batch_id"))
        code = confirmation_code(rec)
        if bid:
            key = (bid, code)
            if key in batch_index:
                groups[batch_index[key]].append(rec)
            else:
                batch_index[key] = len(groups)
                groups.append([rec])
        else:
            groups.append([rec])
    for grp in groups:
        if len(grp) > 1:
            grp.sort(key=batch_sort_key)
    return groups


def format_batch_telegram_card(records, *, number=None, total=None, owner=True):
    if not records:
        return ""
    first = records[0]
    if first["channel"] == reconciliation.CHANNEL:
        return reconciliation.card_text(first, owner)
    lines = []
    if owner and first.get("retired_codes"):
        lines.append("材料已变更，请重新核对。")
    multi = len(records) > 1
    lines.extend(_item(rec, index=(idx if multi else None)) for idx, rec in enumerate(records, 1))
    if owner:
        action = "一起提交这些材料" if multi else "提交"
        lines.append(f"没问题就回 4 位数字「{confirmation_code(first)}」，我就{action}。要改或者不交了，直接跟我说。")
    return "\n\n".join(lines)
