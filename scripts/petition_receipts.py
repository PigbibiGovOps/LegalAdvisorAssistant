"""Require a petition receipt or a new, identifiable row from the same list."""
import datetime as dt
import re

from submission_content import petition_form
from submission_index import record_submission
from submission_evidence import explicit_receipt as receipt_number, receipt_code


def saved_code(response, url, before):
    if response:
        data = response.get("data")
        if response.get("code") not in ("200", 200) or not isinstance(data, dict):
            return ""
        code = receipt_code(data.get("searchCode"))
    else:
        match = re.search(r"[?&]searchCode=([A-Za-z0-9_-]+)(?:[&#]|$)", url)
        code = receipt_code(match[1]) if match else ""
    return code if before is not None and code not in before else ""


def _ids(row):
    return {value for key in (
        "query_code", "search_code", "case_no", "petition_no", "record_id")
            if re.fullmatch(r"[A-Za-z0-9_-]+", value := str(row.get(key) or "").strip())}


class LoginRequired(Exception):
    pass


def _current_list(adapter, fetch, renew):
    live = fetch(within_days=2)
    if renew and live.get("status") == "AUTH_REQUIRED":
        if adapter._attempt_autonomous_reauth():
            live = fetch(within_days=2)
        if live.get("status") == "AUTH_REQUIRED":
            raise LoginRequired()
    return live


def _rows(adapter, renew=False):
    fetch = getattr(adapter, "fetch_live_cases", None) or getattr(adapter, "fetch_petitions", None)
    if not fetch:
        return None
    try:
        live = _current_list(adapter, fetch, renew)
        if live.get("ok") is not True or live.get("list_verified") is not True or live.get("incomplete") or live.get("skipped_rows"):
            return None
        rows = live.get("cases", live.get("petitions"))
        if isinstance(rows, list) and all(isinstance(row, dict) and _ids(row) for row in rows):
            return rows
    except LoginRequired:
        raise
    except Exception:
        pass
    return None


def baseline(adapter, store, *, renew=False):
    rows = _rows(adapter, renew)
    if rows is None:
        return None
    seen = {key for row in rows for key in _ids(row)}
    for rec in store.list_records(status="SUBMITTED"):
        if rec["channel"] == "petition":
            seen.update(_ids(rec.get("receipt") or {}))
    return seen


def _matches(row, payload, day):
    """The live list shows the start of the body and, in Guangdong, the respondent."""
    fields = {**(payload.get("payload") or {}), **payload}
    form = petition_form(fields)
    topic = str(payload.get("summary") or "").strip()
    first_line = form["body"].split("\n", 1)[0].strip()
    organs = {str(name).strip() for name in (
        fields.get("target_organ"), fields.get("organ_name"), form["respondent"]) if name}
    when = str(row.get("created_at") or row.get("submitted_at") or row.get("date") or "")
    if when and day not in when.replace("/", "-"):
        return False
    if organs.isdisjoint(str(row.get(k) or "").strip() for k in ("target_organ", "organ", "department")):
        return False
    shown = {str(row.get(k) or "").strip() for k in ("summary", "title", "content")} - {""}
    return any(text == topic or (len(text) >= 8 and first_line[:90].strip() == text) for text in shown)


def new_entry(adapter, before, payload, day=None, *, capture=None):
    if before is None:
        return ""
    day = day or dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date().isoformat()
    matches = [row for row in _rows(adapter) or [] if _ids(row).isdisjoint(before) and _matches(row, payload, day)]
    if len(matches) != 1:
        return ""
    row = matches[0]
    if capture is not None:
        capture["receipt_codes"] = sorted(_ids(row))
    return next((str(row[k]).strip() for k in (
        "query_code", "search_code", "case_no", "petition_no", "record_id") if str(row.get(k) or "").strip() in _ids(row)), "")


def verified_result(adapter, before, payload, result):
    if result.get("not_submitted"):
        if before is not None:
            verified = {}
            try:
                entry = new_entry(adapter, before, payload, capture=verified)
            except Exception:
                entry = ""
            if entry:
                cleaned = dict(result, confirmed=True, not_submitted=False, list_verified=True, receipt_no=entry, **verified)
                cleaned.pop("status", None)
                return cleaned
        return result
    number = receipt_number(result)
    if result.get("confirmed") and number and number not in (before or set()):
        return dict(result, receipt_no=number)
    verified = {}
    entry = new_entry(adapter, before, payload, capture=verified)
    return dict(result, confirmed=bool(entry), list_verified=bool(entry), receipt_no=entry, **verified)
