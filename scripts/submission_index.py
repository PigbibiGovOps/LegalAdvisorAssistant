"""Private receipt index shared by approval commits, reconciliation and watch ingestion."""
import json
import os
from pathlib import Path
import re

from io_utils import atomic_write_json, file_lock
from trusted_runtime import private_dir

_FIELDS = ("receipt_no", "query_code", "search_code", "searchCode", "case_no", "petition_no", "xfjbh", "recordid", "searchcode",
           "record_id", "ticket_no", "report_no", "complaint_no", "filing_no", "case_ref")
_CODE_RE = re.compile(r"[a-zA-Z0-9_-]{6,80}")
_LOOKUP_RE = re.compile(r"(?<![A-Z0-9_./-])[A-Z0-9_-]{6,80}(?![A-Z0-9_-]|[./][A-Z0-9])")


def codes(row):
    if not isinstance(row, dict):
        return set()
    found = set()
    for k in _FIELDS:
        val = row.get(k)
        if val:
            s = str(val).strip()
            if s and _CODE_RE.fullmatch(s):
                found.add(s.upper())
    rc = row.get("receipt_codes")
    if rc:
        for v in rc:
            sv = str(v)
            if _CODE_RE.fullmatch(sv):
                found.add(sv.upper())
    for k in ("receipt", "result", "list_entry"):
        sub = row.get(k)
        if isinstance(sub, dict):
            found.update(codes(sub))
    return found


def _path():
    return Path(os.getenv("APPROVAL_STORE_DIR", private_dir() / "approvals")).expanduser() / "receipts.json"


def _read():
    try:
        return json.loads(_path().read_text())
    except FileNotFoundError:
        return {"items": {}}


def _description(record):
    data = record.get("payload") or {}
    return dict(case_id=data.get("case_id") or data.get("case_state_id") or record.get("case_id") or "",
                organ=data.get("target_organ") or data.get("organ_name") or record.get("target_organ") or record.get("target_label") or "",
                subject=data.get("subject") or data.get("summary") or record.get("summary") or "")


def _add(items, record):
    if record.get("status") not in {"SUBMITTED", "DISPATCHED"}:
        return
    info = _description(record)
    for code in codes(record):
        old = items.get(code, {})
        if old.get("ambiguous") or (old.get("case_id") and info["case_id"] and old["case_id"] != info["case_id"]):
            items[code] = {"ambiguous": True}
        else:
            items[code] = {k: value or old.get(k, "") for k, value in info.items()}


def record_submission(record):
    """Index only durable successes. A cache failure cannot change the dispatch result."""
    try:
        with file_lock(_path()):
            data = _read()
            _add(data["items"], record)
            atomic_write_json(_path(), data)
    except (OSError, ValueError, TypeError):
        pass


def index(*, preview=False):
    from approval_store import ApprovalStore
    from petition_queue import list_queue

    data = _read()
    if data.get("backfilled") or preview:
        return data["items"]
    records = list_queue(status="DISPATCHED", strict=True) + ApprovalStore().list_records(status="SUBMITTED")
    with file_lock(_path()):
        data = _read()
        for row in records:
            _add(data["items"], row)
        data["backfilled"] = True
        atomic_write_json(_path(), data)
    return data["items"]


def lookup(items, row):
    refs = codes(row)
    if not refs:
        text = str(row.get("summary") or row.get("preview") or row.get("text") or "")
        refs = set(_LOOKUP_RE.findall(text.upper()))
    hits = [items[code] for code in refs if code in items]
    if hits and not hits[0].get("ambiguous") and all(h == hits[0] for h in hits):
        return hits[0]
    return None


def list_fields(row):
    return dict(petition_no=str(row.get("xfjbh") or ""), query_code=str(row.get("searchCode") or row.get("searchcode") or ""),
                accepted_at=str(row.get("slsj") or row.get("accepted_at") or ""))


def petition_fields(row):
    return dict(organ=row.get("target_organ", ""), subject=row.get("summary", ""),
                submitted_at=row.get("submitted_at", ""), receipt_codes=sorted(codes(row)))


def watch_index(*, preview=False):
    """Build a missing index from the stored submissions. A damaged one is no evidence of ownership and is kept."""
    try:
        items = index(preview=preview)
        if isinstance(items, dict):
            return {k: v for k, v in items.items() if isinstance(v, dict) and isinstance(v.get("case_id"), str)}
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        pass
    return {}
