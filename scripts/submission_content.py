"""The business fields and files used by transports and owner previews."""
import hashlib
import json
import re
from pathlib import Path

from approval_files import read_input, within_file_scope
from approval_web_payload import card_payload, execution_fields, execution_spec
from petition_form_fields import _infer_gd_petition_category, _normalize_gd_category_token, petition_purpose_code


def addresses(payload, field):
    values = payload.get(field) or []
    if isinstance(values, str):
        values = [values]
    out: list[str] = []
    for value in values:
        for part in re.split(r"[,;\s]+", str(value).strip()):
            if part:
                out.append(part)
    return out


@within_file_scope
def mail_fields(payload):
    body = str(payload.get("body") or "")
    if not body and payload.get("docs"):
        import gate_check
        with read_input(payload["docs"][0]) as stream:
            body = gate_check.extract_text(Path(stream.name)).strip()
    return (addresses(payload, "to"), addresses(payload, "cc"), addresses(payload, "bcc"),
            str(payload.get("subject") or ""), body, [Path(p) for p in payload.get("attachments") or []])


def petition_form(payload):
    body = str(payload.get("body_text") or payload.get("body") or "").strip()
    if not body and payload.get("body_file"):
        with read_input(payload["body_file"]) as src:
            body = src.read().decode("utf-8").strip()
    categories = payload.get("category_path") or _infer_gd_petition_category(
        payload.get("target_organ", ""), payload.get("summary", ""), body)
    city = str(payload.get("city") or "").strip()
    district = str(payload.get("district") or "").strip()
    return {
        "purpose": petition_purpose_code(payload.get("purpose")),
        "respondent": str(payload.get("respondent_unit") or payload.get("respondent") or "").strip(),
        "date": str(payload.get("occurred_date") or "").strip(), "city": city, "district": district,
        "address": str(payload.get("address_detail") or "").strip(),
        "categories": list(map(_normalize_gd_category_token, categories[:3])),
        "public": bool(payload.get("allow_public")), "body": body,
    }


def petition_fields(payload):
    form = petition_form(payload)
    purpose = {"01": "建议", "02": "申诉", "03": "求决", "04": "举报"}[form["purpose"]]
    return [
        ("提交网站", payload.get("portal_url")), ("受理机关", payload.get("target_organ") or payload.get("organ_name")),
        ("信访目的", purpose), ("引导页的四个问题", "否"), ("被反映人或单位", form["respondent"]),
        ("发生日期", form["date"]), ("城市", form["city"]), ("区县", form["district"]),
        ("详细地址", form["address"]), ("问题类别", "、".join(form["categories"])),
        ("是否公开", "是" if form["public"] else "否"), ("正文", form["body"]),
    ]


def petition_eval_fields(payload):
    ref_no = str(payload.get("record_id") or payload.get("petition_no") or payload.get("query_code") or "").strip()
    rating = str(payload.get("rating") or payload.get("evaluation") or "").strip()
    reason = str(payload.get("reason") or payload.get("body") or payload.get("summary") or "").strip()
    return [
        ("操作类型", "网上信访满意度评价"),
        ("提交网站", payload.get("portal_url")),
        ("承办单位", payload.get("target_organ") or payload.get("organ_name") or "原承办单位"),
        ("信访记录编号", ref_no),
        ("评价等级", rating),
        ("评价理由", reason),
    ]


def _petition_content_fields(payload):
    action = str(payload.get("action_class") or "").strip()
    if action == "petition_evaluate":
        return petition_eval_fields(payload), []
    fields = petition_fields(payload)
    if action == "petition_review":
        ref_no = str(payload.get("record_id") or payload.get("petition_no") or payload.get("query_code") or "").strip()
        fields = [("操作类型", "信访复查申请"), ("原信访记录编号", ref_no), *fields]
    return fields, payload.get("attachments") or []


def content(record):
    channel = record.get("channel")
    payload = card_payload(record)
    if isinstance(payload, dict) and payload.get("action_class") == "evidence_delete":
        ev_items = [
            f"{Path(str(e.get('path') or '证据文件')).name}（SHA256:{str(e.get('sha256') or '')[:12]}）"
            for e in (payload.get("evidence") or [])
            if isinstance(e, dict)
        ]
        mode_desc = "彻底销毁原件（不可恢复）" if payload.get("allow_purge") else "移入证据回收站"
        return [("操作类型", mode_desc), ("待处理证据", ev_items)], []
    if channel == "womail":
        to, cc, bcc, subject, body, files = mail_fields(payload)
        return [("收件人", to), ("抄送", cc), ("密送", bcc), ("主题", subject), ("正文", body)], files
    if channel == "gdla_bar":
        return list(payload["field_values"].items()), payload["attachments"]
    if channel == "petition" and not (execution_spec(channel, payload) or payload.get("agent_goal")):
        return _petition_content_fields(payload)
    if channel != "gd_ysqgk" and any((execution_spec(channel, payload), payload.get("agent_goal"),
                                       payload.get("field_values"), payload.get("upload_map"))):
        return execution_fields(channel, payload)
    return _document_fields(channel, payload)


def _document_fields(channel, payload):
    files = [*(payload.get("docs") or []), *(payload.get("attachments") or [])]
    if payload.get("body_file"):
        files.append(payload["body_file"])
    fields = [(k, v) for k, v in payload.items() if k not in {
        "docs", "attachments", "body_file", "preview_screenshot", "call_brief_card", "batch_id",
        "ttl_seconds", "identity_mode", "action_class", "live_prefill", "prefill_upload_base"}]
    if channel == "gd_ysqgk":
        fields = [(k, v) for k, v in fields if k not in {"upload_map", "field_values"}]
        fields.extend((payload.get("field_values") or {}).items())
        for slot, paths in (payload.get("upload_map") or {}).items():
            fields.append((slot, "、".join(Path(path).name for path in paths)))
            files.extend(paths)
    return fields, files


@within_file_scope
def dispatch_key(record):
    """Ignore presentation, approval metadata and local file paths."""
    channel = record["channel"]
    payload = record["payload"]
    if not payload or (channel == "womail" and not payload.get("to")):
        return ""
    fields, files = content(record)
    if channel == "womail":
        fields = [(k, sorted(v.casefold() for v in val) if isinstance(val, list) else val) for k, val in fields]
    elif not execution_spec(channel, payload):
        fields.sort(key=lambda field: field[0])
    hashes = []
    for path in files:
        with read_input(path) as src:
            hashes.append(hashlib.file_digest(src, "sha256").hexdigest())
    material = [channel, fields, sorted(hashes)]
    return hashlib.sha256(json.dumps(material, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
