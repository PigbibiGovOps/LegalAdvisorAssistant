"""Find and normalize the case rows in an answer of the 12315 site."""
from __future__ import annotations

import datetime as dt
import re
from typing import Any

C12315_CLZT_MAP: dict[str, str] = {
    "0": "处理中",
    "1": "待受理",
    "2": "已受理",
    "3": "调解中",
    "4": "已立案",
    "5": "已办结",
    "9": "不予立案",
    "10": "不再另行处理",
}

# WHATWG windows-1252 reverse byte map (cp1252 + 5 C1 passthrough bytes 0x81,0x8D,0x8F,0x90,0x9D)
_WIN1252_REV: dict[str, int] = {
    (chr(b) if b in (0x81, 0x8D, 0x8F, 0x90, 0x9D) else bytes([b]).decode("cp1252")): b
    for b in range(256)
}


def repair_windows1252_utf8_mojibake(text: str) -> str:
    """Losslessly restore UTF-8 Chinese text mis-decoded as WHATWG windows-1252/ISO-8859-1.

    Idempotent and safe: strings that already contain CJK characters, pure ASCII,
    or cannot round-trip cleanly into valid UTF-8 with CJK characters are returned unchanged.
    """
    s = str(text or "")
    if not s or any("\u4e00" <= ch <= "\u9fff" for ch in s):
        return s
    if all(ord(ch) < 0x80 for ch in s):
        return s
    buf = bytearray()
    for ch in s:
        b = _WIN1252_REV.get(ch)
        if b is None:
            return s
        buf.append(b)
    try:
        decoded = buf.decode("utf-8")
    except UnicodeDecodeError:
        return s
    return decoded if any("\u4e00" <= ch <= "\u9fff" for ch in decoded) else s


_LISTS = ("pageSet", "rows", "list", "records", "data")
_COUNTS = ("total", "totalCount", "totalRecords", "recordCount", "count", "totalElements")


def list_rows(body):
    """The case rows of an answer, [] for an account without cases, None when the answer has no list."""
    if not isinstance(body, dict) or body.get("success") is False:
        return None
    level = [body]
    empty = False
    for _ in range(4):
        named = [box[key] for box in level for key in _LISTS if isinstance(box.get(key), list)]
        if rows := max(named, key=len, default=[]):
            return rows
        # Other names are accepted only for rows that read as cases.
        other = [v for box in level for v in box.values() if isinstance(v, list) and v and all(map(_readable, v))]
        if other:
            return max(other, key=len)
        empty |= bool(named) or any(str(box.get(key)) == "0" for box in level for key in _COUNTS)
        level = [v for box in level for v in box.values() if isinstance(v, dict)]
    return [] if empty else None


def _readable(row):
    parsed = parse_12315_list_case_payload({"rows": [row]})
    return bool(parsed and parsed[0]["case_no"] and parsed[0]["status"])


def _scalar_case(row):
    keys = ("ID", "regNo", "caseNo", "complaintNo", "id", "statusName", "handleStatus", "stateName", "status", "CLZT")
    return all(type(row[k]) in (str, int) for k in keys if row.get(k) is not None)


def _first(row, *keys):
    return next((str(row[key]).strip() for key in keys if row.get(key)), "")


def _status(row):
    named = _first(row, "statusName", "handleStatus", "stateName", "status")
    return named or C12315_CLZT_MAP.get(str(row.get("CLZT")).strip(), "")


def parse_12315_list_case_payload(
    body: Any,
    *,
    default_kind: str = "complaint",
    resp_url: str = "",
) -> list[dict[str, Any]]:
    """Extract normalized 12315 complaint/report rows from `/cuser/portal/listCase` JSON."""
    rows = list_rows(body) or []
    inferred_kind = "report" if re.search("jubao|jbxx|report", resp_url, re.I) else default_kind
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict) or not _scalar_case(row):
            continue
        case_no = _first(row, "ID", "regNo", "caseNo", "complaintNo", "id")
        ent = repair_windows1252_utf8_mojibake(
            _first(row, "MDSENAME", "entName", "enterpriseName", "targetName", "title"))
        raw_status = repair_windows1252_utf8_mojibake(_status(row))
        if not (case_no or ent):
            continue
        reply_summary = repair_windows1252_utf8_mojibake(_first(row, "INVOPT", "replyContent", "handleResult"))
        out.append(
            {
                "case_no": case_no,
                "kind": inferred_kind,
                "enterprise": ent[:80],
                "status": raw_status[:40],
                "created_at": _first(row, "TSRQ", "createTime", "regTime")[:32],
                "reply_summary": reply_summary[:200],
            }
        )
    return out


def unique(rows):
    """The first entry of each case number, in order."""
    found = {}
    for row in rows:
        found.setdefault(row["case_no"], row)
    return list(found.values())


def _day(row):
    found = re.match(r"\s*(\d{4})\D(\d{1,2})\D(\d{1,2})", str(row.get("created_at") or ""))
    try:
        return dt.date(*map(int, found.groups())) if found else None
    except ValueError:
        return None


def _place(row):
    return row.get("enterprise"), _day(row)


def merge(snapshot, before):
    """Return a look-up of the earlier status. Cases missing from a partly read list are kept.

    The page can show another number than the site's data, so name and date identify a case too.
    """
    rows = (before or {}).get("cases") or []
    places = [_place(row) for row in rows]
    known = {_place(row): row for row in rows if all(_place(row)) and places.count(_place(row)) == 1}
    numbers = {str(row.get("case_no") or row.get("id") or ""): row for row in rows}

    def number(row):
        return str(row.get("case_no") or row.get("id") or "")

    if any(number(row) in numbers for row in snapshot.get("cases") or []):
        known = {}

    def earlier(row):
        return numbers.get(number(row)) or known.get(_place(row))

    old = [earlier(row) for row in snapshot.get("cases") or []]
    if snapshot.get("partial"):
        snapshot["cases"] = snapshot["cases"] + [row for row in rows if not any(row is seen for seen in old)]
    return lambda row: str(match.get("status") or "") if (match := earlier(row)) else None


def stale(row, today=None):
    """A case seen for the first time is no news when it is older than a month."""
    start = _day(row)
    return bool(start) and ((today or dt.date.today()) - start).days > 30
