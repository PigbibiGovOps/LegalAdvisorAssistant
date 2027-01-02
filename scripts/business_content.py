"""Identify repeated submissions independently of approval presentation."""
import hashlib
import json
import unicodedata

from approval_codes import ApprovalError
from approval_files import read_input
from io_utils import file_lock
from submission_content import addresses, dispatch_key
from lead_12315_router import report_facts
from petition_form_fields import _infer_gd_petition_category, _normalize_gd_category_token, petition_purpose_code

CHANNELS = {"womail", "petition", "12315", "hotline12345"}


def normalized(value):
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).split())


class DuplicateSubmission(ApprovalError):
    """A submission matches a previous dispatch."""


def incident_fields(payload):
    categories = payload.get("category_path") or _infer_gd_petition_category(
        payload.get("target_organ", ""), payload.get("summary", ""), payload.get("body_text") or payload.get("body", ""))
    values = [payload.get("occurred_date"), payload.get("city") or "广州市", payload.get("district"),
              payload.get("address_detail"), payload.get("respondent_unit") or payload.get("respondent"),
              petition_purpose_code(payload.get("purpose")), bool(payload.get("allow_public")),
              *map(_normalize_gd_category_token, categories[:3])]
    return [normalized(value) for value in values]


def _petition_business_text(payload, summary, body):
    action = normalized(payload.get("action_class"))
    if action == "petition_evaluate":
        ref_no = payload.get("record_id") or payload.get("petition_no") or payload.get("query_code")
        rating = payload.get("rating") or payload.get("evaluation")
        reason = payload.get("reason") or body or payload.get("summary") or summary
        return [action, ref_no, rating, reason]
    if action == "petition_review":
        ref_no = payload.get("record_id") or payload.get("petition_no") or payload.get("query_code")
        return [action, ref_no, payload.get("summary") or summary, body]
    return [payload.get("summary") or summary, body]


def business_fields(channel, payload, target_label, summary):
    body = payload.get("body_text") or payload.get("body")
    if channel == "womail":
        target = sorted(normalized(p).casefold() for p in addresses(payload, "to"))
        text = [payload.get("subject"), payload.get("body")]
    elif channel == "12315":
        target = normalized(payload.get("target_enterprise") or payload.get("target_subject") or target_label)
        text = [payload.get("kind"), payload.get("summary"), report_facts(payload), payload.get("enterprise_address")]
    elif channel == "petition":
        target = normalized(payload.get("target_organ") or payload.get("organ_name") or target_label)
        text = _petition_business_text(payload, summary, body)
    else:
        target = normalized(payload.get("target_subject") or payload.get("target_organ") or target_label)
        text = [payload.get("summary") or summary, body or payload.get("summary")]
    return [channel, target, [normalized(v) for v in text]]


def business_key(channel, payload, target_label, summary, hashes=None):
    if channel not in CHANNELS:
        return ""
    fields = business_fields(channel, payload, target_label, summary)
    if hashes is None:
        paths = [*(payload.get("docs") or []), *(payload.get("attachments") or [])]
        if payload.get("body_file"):
            paths.append(payload["body_file"])
        hashes = []
        for path in paths:
            with read_input(path) as src:
                hashes.append(hashlib.file_digest(src, "sha256").hexdigest())
    digest = hashlib.sha256(json.dumps([fields, sorted(hashes)], ensure_ascii=False).encode()).hexdigest()
    if channel == "petition":
        incident = json.dumps(incident_fields(payload), ensure_ascii=False)
        return digest + ":" + hashlib.sha256(incident.encode()).hexdigest()
    return digest


def unresolved_or_recent(rec, cutoff):
    status = rec["status"]
    if status == "SUBMITTED":
        return cutoff is not None and (rec.get("committed_at") or rec.get("created_at") or 0) >= cutoff
    if status in {"SUBMISSION_UNKNOWN", "COMMITTING"}:
        return True
    if (rec.get("receipt") or {}).get("not_submitted"):
        return False
    # Every submitter claims the record first, so an unclaimed one was never sent.
    # Records without a dispatch key are from the time before that rule.
    legacy = rec.get("dispatch_started") and "dispatch_key" not in rec
    return bool(legacy or rec.get("claiming_at")
                or (status == "APPROVED" and rec.get("approved_by") == "autonomy:B"))


def refuse_duplicate(store, record, now):
    channel = record["channel"]
    current = business_fields(channel, record["payload"], record["target_label"], record["summary"])
    key = record.get("business_key") or business_key(channel, record["payload"], record["target_label"], record["summary"])
    for prior in store.list_records():
        if prior["channel"] != channel or prior["approval_id"] == record["approval_id"]:
            continue
        if not unresolved_or_recent(prior, now - 30 * 86400):
            continue
        if business_fields(channel, prior["payload"], prior["target_label"], prior["summary"]) != current:
            continue
        if channel == "petition" and incident_fields(prior["payload"]) != incident_fields(record["payload"]):
            continue
        old_key = prior.get("business_key")
        if not old_key:
            # Old records only retain the combined approval hash. If the source
            # bytes have since changed, their original file hashes are unknowable.
            from approval_web_payload import compute_payload_hash
            try:
                if prior["payload_hash"] == compute_payload_hash(channel, prior["payload"]):
                    old_key = business_key(channel, prior["payload"], prior["target_label"], prior["summary"])
            except ApprovalError:
                pass
        # The prefix is the original content/file digest; old petitions have no incident suffix.
        if not old_key or old_key.partition(":")[0] == key.partition(":")[0]:
            raise DuplicateSubmission("相同内容已在办理、结果待核实或近三十天内已提交，请先核对原记录。")


def pending_copy(store, records, record):
    """Reuse a live preparation, including a frozen unit, without changing its membership."""
    batch = record.get("batch_id")
    if not batch or not record["dispatch_key"]:
        return None
    from approval_web_payload import compute_payload_hash
    for old in records:
        if old.get("batch_id") != batch or old["status"] != "PENDING":
            continue
        if old.get("identity_mode") != record["identity_mode"] or old.get("action_class") != record["action_class"]:
            continue
        if old.get("dispatch_key", record["dispatch_key"]) != record["dispatch_key"]:
            continue
        with file_lock(store._record_path(old["approval_id"])):
            current = store.get(old["approval_id"])
            if current["status"] != "PENDING":
                continue
            try:
                if (compute_payload_hash(current["channel"], current["payload"]) == current["payload_hash"]
                        and dispatch_key(current) == record["dispatch_key"]):
                    return current
            except ApprovalError:
                pass
    return None


def distinct_members(group):
    keys = set()
    for rec in group:
        key = dispatch_key(rec)
        if key and key in keys:
            raise DuplicateSubmission("这批材料里有重复的内容。我还没发出，请先核对。")
        if key:
            keys.add(key)


def refuse_unresolved(store, record):
    """Run with the units lock held, immediately before reserving a dispatch or claim."""
    key = dispatch_key(record)
    if not key:
        return
    for prior in store.list_records():
        if prior["channel"] != record["channel"] or prior["approval_id"] == record["approval_id"]:
            continue
        if not unresolved_or_recent(prior, None):
            continue
        old = prior.get("dispatch_key")
        if old is None:
            from approval_web_payload import compute_payload_hash
            try:
                if prior["payload_hash"] == compute_payload_hash(prior["channel"], prior["payload"]):
                    old = dispatch_key(prior)
            except ApprovalError:
                pass
        if old is None or key == old:
            raise DuplicateSubmission("相同的内容还没核实是否送达。我先不重复提交，请核对原来的回执。")
