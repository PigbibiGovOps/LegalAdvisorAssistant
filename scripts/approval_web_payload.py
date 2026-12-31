"""Read the bound web execution plan for previews and file integrity checks."""
import hashlib
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from approval_codes import ApprovalError
from approval_files import from_base, map_spec, read_input


COURT_PORTAL_URL = "https://zxfw.court.gov.cn/zxfw/#/pages/pc/fwzy/index"
GDLA_FORM_URL = "https://tszx.lawyermine.org.cn/gdla/jubao/"
_FILE_SPEC_CHANNELS = {"12315", "hotline12345", "court_online"}


def _file_fingerprint(path_str: str) -> dict[str, Any]:
    p = Path(path_str).expanduser()
    with read_input(p) as fh:
        h = hashlib.file_digest(fh, "sha256")
        size = os.fstat(fh.fileno()).st_size
    return {"name": p.name, "size": size, "sha256": h.hexdigest()}


def _prefill_spec_fingerprints(spec_path_str: str, base=None) -> dict[str, Any]:
    """Hash a bound prefill_spec_json file plus any local upload files referenced inside its steps."""
    fp = _file_fingerprint(spec_path_str)
    spec = read_spec_file(spec_path_str, base=base)
    return {"spec": fp, "uploads": [_file_fingerprint(f) for f in spec_uploads(spec)]}


def _legacy_files(payload):
    att_digests: list[tuple[str, Any]] = []
    for key in ("docs", "attachments"):
        items = payload.get(key) or []
        if isinstance(items, list):
            att_digests.append((key, [_file_fingerprint(str(x)) for x in items]))
    if payload.get("body_file"):
        att_digests.append(("body_file", _file_fingerprint(str(payload["body_file"]))))
    if payload.get("prefill_spec_json"):
        att_digests.append(("prefill_spec_json", _prefill_spec_fingerprints(str(payload["prefill_spec_json"]), payload.get("prefill_upload_base"))))
    return att_digests


def _hash_material(channel, payload, files):
    material = {"channel": channel, "payload": payload, "files": files}
    canonical = json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _extra_uploads(payload):
    return (("upload_map", sorted(mapped_uploads(payload))), ("spec_uploads", spec_uploads(inline_spec(payload))))


def _add_uploads(files, payload):
    for key, paths in _extra_uploads(payload):
        if paths:
            files.append((key, [_file_fingerprint(f) for f in paths]))


def compute_payload_hash(channel: str, payload: dict[str, Any]) -> str:
    files = _legacy_files(payload)
    _add_uploads(files, payload)
    return _hash_material(channel, payload, files)


def approval_hashes(channel, payload):
    files = _legacy_files(payload)
    business_files = []
    for key, fingerprints in files:
        if key in ("attachments", "docs"):
            business_files.extend(item["sha256"] for item in fingerprints)
        elif key == "body_file":
            business_files.append(fingerprints["sha256"])
    _add_uploads(files, payload)
    return _hash_material(channel, payload, files), business_files


def needs_upload_migration(record):
    return not record.get("payload_hash_version") and any(paths for _, paths in _extra_uploads(record["payload"]))


def migrate_upload_digest(record):
    """Only rebind upload bytes after verifying everything the earlier format covered."""
    payload = record["payload"]
    files = _legacy_files(payload)
    legacy = _hash_material(record["channel"], payload, files)
    _add_uploads(files, payload)
    current = _hash_material(record["channel"], payload, files)
    if record["payload_hash"] == current:
        record["payload_hash_version"] = 2
    if record["payload_hash"] == legacy and legacy != current:
        record.update(payload_hash=current, payload_hash_version=2)
        return True
    return False


def inline_spec(payload):
    return payload.get("prefill_spec") or payload.get("spec")


def read_spec_file(path, *, strict=False, base=None):
    if path:
        try:
            with read_input(path) as stream:
                spec = json.load(stream)
            return map_spec(spec, lambda p: from_base(p, base)) if base and isinstance(spec, dict) else spec
        except (OSError, ValueError, ApprovalError) as exc:
            if strict:
                raise ApprovalError("无法读取提交步骤，请提供 agent_goal 或有效的提交步骤") from exc
    return None


def bound_spec(payload, *, strict=False):
    spec = inline_spec(payload)
    if not isinstance(spec, dict):
        spec = read_spec_file(payload.get("prefill_spec_json"), strict=strict, base=payload.get("prefill_upload_base"))
    return spec if isinstance(spec, dict) else {}


def has_submit(spec):
    return isinstance(spec, dict) and bool(
        str(spec.get("submit_selector") or "").strip()
        or (isinstance(spec.get("submit"), dict) and spec["submit"])
        or (isinstance(spec.get("sms_submit"), dict) and spec["sms_submit"])
    )


def spec_url(spec):
    return spec.get("portal_url") or spec.get("url") or ""


def execution_spec(channel, payload):
    if channel in _FILE_SPEC_CHANNELS:
        spec = read_spec_file(payload.get("prefill_spec_json"), base=payload.get("prefill_upload_base"))
        return spec if isinstance(spec, dict) else {}
    return bound_spec(payload)


def validate_spec_host(payload, channel=""):
    from trusted_runtime import validate_public_portal_url
    spec = execution_spec(channel, payload)
    site = str(payload.get("portal_url") or "").strip()
    s_url = str(spec_url(spec) or "").strip() if isinstance(spec, dict) else ""
    for candidate in (site, s_url):
        if candidate:
            try:
                validate_public_portal_url(candidate)
            except ValueError as exc:
                raise ApprovalError(str(exc)) from exc
    if site and s_url and urlsplit(site).hostname != urlsplit(s_url).hostname:
        raise ApprovalError("预填方案和提交材料指向不同的网站，请核对后重新准备")
    anchor_host = urlsplit(site or s_url).hostname
    for step in _steps(spec):
        if str(step.get("action") or "").strip().lower() == "goto":
            goto_url = str(step.get("url") or "").strip()
            if goto_url:
                try:
                    validate_public_portal_url(goto_url)
                except ValueError as exc:
                    raise ApprovalError(str(exc)) from exc
                if anchor_host and urlsplit(goto_url).hostname != anchor_host:
                    raise ApprovalError("安全红线：预填步骤 goto 禁止跨域跳转至其他主机")


def _steps(spec):
    if not isinstance(spec, dict):
        return []
    return [step for step in spec.get("steps") or [] if isinstance(step, dict)]


def spec_uploads(spec):
    paths = []
    for step in _steps(spec):
        if str(step.get("action")).strip().lower() == "upload" or step.get("files"):
            files = step.get("files") or []
            paths.extend([files] if isinstance(files, str) else map(str, files))
    return paths


def mapped_uploads(payload):
    uploads = payload.get("upload_map") or {}
    return [str(path) for paths in uploads.values() if isinstance(paths, list) for path in paths]


def preview_uploads(channel, payload):
    return mapped_uploads(payload) + spec_uploads(execution_spec(channel, payload))


def _spec_fields(spec):
    fields = []
    for step in _steps(spec):
        action = str(step.get("action")).strip().lower()
        if action == "goto":
            fields.append(("打开网页", step.get("url")))
        if action in ("click", "click_at"):
            fields.append(("点击选项", step.get("selector") or step.get("text") or step.get("target_label") or "页面选项"))
        if action == "upload":
            names = spec_uploads({"steps": [step]})
            fields.append((step.get("selector") or step.get("label") or "上传文件", "、".join(Path(p).name for p in names)))
        if action not in {"fill", "select", "check"}:
            continue
        fields.append(_input_field(action, step))
    return fields


def _input_field(action, step):
    label = step.get("label") or step.get("selector") or "字段"
    if step.get("selector") and step.get("label") and action != "select":
        label = f"{label}（{step['selector']}）"
    value = str(step.get("value") or "")
    if action == "select" and step.get("label") is not None:
        label, value = step.get("selector") or "选项", step["label"]
    if action == "check":
        value = "勾选"
    return label, value


def _uses_spec(channel, payload, spec):
    return bool(spec and (channel in _FILE_SPEC_CHANNELS or has_submit(spec) or not payload.get("agent_goal")))


def approved_web_plan(record, mode):
    """A CLI override cannot select a different execution path than the one reviewed."""
    payload, channel = record["payload"], record["channel"]
    spec = execution_spec(channel, payload)
    use_spec = _uses_spec(channel, payload, spec)
    if channel in {"womail", "gdla_bar", "gd_ysqgk"}:
        raise ApprovalError("请通过确认时选定的渠道提交。")
    if mode == "file":
        if use_spec and (channel in _FILE_SPEC_CHANNELS or not inline_spec(payload)):
            return record
    elif not use_spec and payload.get("agent_goal"):
        return record
    raise ApprovalError("提交方式和确认时不同，请重新核对材料。")


def goal_fields(channel, payload):
    fields = dict(payload.get("field_values") or {})
    if channel in {"12315", "hotline12345"} and payload.get("body_text"):
        fields.setdefault("body_text", str(payload["body_text"]))
    return fields


def execution_fields(channel, payload):
    spec = execution_spec(channel, payload)
    site = (spec_url(spec) if has_submit(spec) else payload.get("portal_url")) or spec_url(spec) or ""
    if not site and channel == "court_online":
        site = COURT_PORTAL_URL
    fields = [("提交网站", site)]
    if _uses_spec(channel, payload, spec):
        fields.extend(_spec_fields(spec))
        return fields, spec_uploads(spec)
    if payload.get("agent_goal"):
        fields.append(("操作目的", payload["agent_goal"]))
    fields.extend((label, str(value)) for label, value in goal_fields(channel, payload).items())
    for slot, paths in (payload.get("upload_map") or {}).items():
        fields.append((slot, "、".join(Path(path).name for path in paths)))
    return fields, mapped_uploads(payload)


def petition_uses_web_plan(channel, payload):
    return channel == "petition" and any(
        payload.get(key) for key in ("prefill_spec_json", "prefill_spec", "spec", "agent_goal", "field_values", "upload_map")
    )


def complaint_card_payload(payload):
    labels = {
        "respondent_name": "被投诉人", "body": "投诉内容", "region": "地区", "categories": "投诉类别",
        "material_name": "材料名称", "material_pages": "页数", "respondent_type": "被投诉人类别",
        "respondent_firm": "所属律所", "respondent_license": "执业证号", "respondent_phone": "被投诉人电话",
        "other_respondent_name": "其他被投诉人", "other_respondent_phone": "其他被投诉人电话",
        "complainant_name": "投诉人", "complainant_phone": "投诉人电话", "complainant_address": "通讯地址",
        "complainant_id": "投诉人证件号",
    }
    fields = {label: payload[key] for key, label in labels.items() if payload.get(key)}
    if isinstance(fields.get("投诉类别"), list):
        fields["投诉类别"] = "、".join(fields["投诉类别"])
    return {"portal_url": GDLA_FORM_URL, "field_values": fields,
            "body_text": payload.get("body"), "attachments": (payload.get("attachments") or [])[:1]}


def card_payload(record):
    payload = record.get("payload") or {}
    if record.get("channel") == "gdla_bar":
        return complaint_card_payload(payload)
    if not petition_uses_web_plan(record.get("channel"), payload):
        return payload
    # The web executor only uses the selected spec or goal, never native petition fields.
    spec = bound_spec(payload)
    site = payload.get("portal_url") or spec_url(spec)
    if has_submit(spec):
        return {"portal_url": site, "spec": spec, "attachments": spec_uploads(spec)}
    return {"portal_url": site, "agent_goal": payload.get("agent_goal"), "attachments": mapped_uploads(payload),
            "field_values": payload.get("field_values"), "upload_map": payload.get("upload_map")}
