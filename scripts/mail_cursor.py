"""Read all outstanding IMAP UIDs, triaging in bounded batches."""

from contextvars import ContextVar
import datetime as dt

import ai_inbox_triage

# Only the private watch poll needs the original reply. Do not expose it in general inbox results.
WATCH_REPLIES = ContextVar("watch_replies", default=False)


def original_replies(page, replies):
    by_uid = {m["mail_uid"]: m for m in page}
    for row in replies:
        item = by_uid.get(row.get("mail_uid"), {})
        raw = item.get("body") or item.get("snippet") or ""
        row["reply_text"] = raw.partition("\n>")[0].partition("-----原始邮件-----")[0].strip()[:1600]



def _search(box, *criteria):
    status, data = box.uid("SEARCH", None, *criteria)
    if status != "OK" or not data or not isinstance(data[0], bytes):
        raise ValueError("Cannot enumerate inbox UIDs")
    return sorted({int(uid) for uid in data[0].split()})


def _uids(box, cursor, lookback, mailbox="INBOX"):
    if box.select(mailbox, readonly=True)[0] != "OK":
        raise ValueError(f"Cannot select mailbox {mailbox}")
    validity = int(box.response("UIDVALIDITY")[1][0])
    same = bool(cursor) and cursor.get("uidvalidity") == validity
    last = int(cursor["last_uid"]) if same else 0
    criteria = ("UID", f"{last + 1}:*") if same else ("ALL",)
    today = dt.datetime.now(dt.timezone.utc).date()
    floor = last
    if cursor and not same and cursor.get("checked_on"):
        # Snapshot before the overlap search so an empty result cannot replay the mailbox.
        floor = max(_search(box, "ALL"), default=0)
        # UID reassignment invalidates every old number. Overlap the last successful scan.
        since = dt.date.fromisoformat(cursor["checked_on"]) - dt.timedelta(days=1)
        criteria = ("SINCE", since.strftime("%d-%b-%Y"))
    # A reversed n:* range may include the mailbox's previous highest UID.
    ids = [uid for uid in _search(box, *criteria) if uid > last]
    if not cursor:
        ids = ids[-lookback:]
    return ids, {"uidvalidity": validity, "last_uid": max(floor, ids[-1]) if ids else floor, "checked_on": today.isoformat()}


class MessageError(ValueError):
    def __init__(self, headers):
        super().__init__("Unparseable mail")
        self.headers = headers


def _failure_notice(record):
    sender, subject, date = (record.get(k) for k in ("from", "subject", "date"))
    title = f"《{subject}》" if subject else "一封邮件"
    source = f"{sender}发来的" if sender else ""
    when = f"（{date}）" if date else ""
    if record.get("semantic"):
        return f"我试了三次，还是没能判断{source}{title}{when}是否需要处理，请到邮箱核对内容和期限。"
    return f"我试了几次，还是没能读到{source}{title}{when}，请到邮箱里看一下。"


def _failed(result, pending, uid, headers, *, semantic=False):
    rec = dict(pending.get(uid, {}), semantic=semantic)
    for key in ("from", "subject", "date"):
        if headers.get(key):
            rec[key] = " ".join(str(headers[key]).split())[:160]
    rec["attempts"] = rec.get("attempts", 0) + 1
    if rec["attempts"] >= 3:
        result["unreadable"].append(_failure_notice(rec))
    else:
        result["mail_cursor"]["pending"][uid] = rec


def _triage(page, result, pending):
    if not page:
        return
    try:
        triaged = ai_inbox_triage.triage_inbox_messages(page)
    except Exception:
        if len(page) > 1:
            for item in page:
                _triage([item], result, pending)
            return
        item = page[0]
        _failed(result, pending, item["mail_uid"].rsplit(":", 1)[1], item, semantic=True)
        return
    if WATCH_REPLIES.get():
        original_replies(page, triaged["replies"])
    # Do not consume the event fingerprint with a header-only reply before semantic retry.
    retry = {page[i]["mail_uid"]: page[i] for i in triaged["retry_indices"]}
    for key, item in retry.items():
        _failed(result, pending, key.rsplit(":", 1)[1], item, semantic=True)
    for bucket in ("bounces", "replies"):
        result[bucket].extend(row for row in triaged[bucket] if row.get("mail_uid") not in retry)
    result["triage_used_ai"] |= bool(triaged.get("used_ai"))


def _match_reassigned(unresolved, headers):
    # Never retry an invalid UID against a different message in the new namespace.
    if not unresolved:
        return None
    for key, rec in unresolved.items():
        known = [k for k in ("from", "subject", "date") if rec.get(k)]
        if known and all(rec[k] == " ".join(str(headers.get(k, "")).split())[:160] for k in known):
            return unresolved.pop(key)
    return None


def _read_page(box, ids, fetch, result, pending, unresolved, uid_prefix=""):
    page = []
    for uid in ids:
        try:
            item = fetch(box, str(uid).encode())
            if not isinstance(item, dict):
                raise ValueError("Missing mail")
            if prior := _match_reassigned(unresolved, item):
                pending[str(uid)] = prior
            page.append(dict(item, mail_uid=f"{uid_prefix}{result['mail_cursor']['uidvalidity']}:{uid}"))
        except Exception as exc:
            headers = exc.headers if isinstance(exc, MessageError) else {}
            prior = _match_reassigned(unresolved, headers)
            if prior:
                pending[str(uid)] = prior
            _failed(result, pending, str(uid), headers)
    _triage(page, result, pending)


def read_inbox(box, cursor, lookback, fetch, *, mailbox="INBOX", uid_prefix=""):
    ids, checkpoint = _uids(box, cursor, lookback, mailbox=mailbox)
    cursor = cursor or {}
    pending = dict(cursor.get("pending", {}))
    unresolved = dict(cursor.get("unresolved", {}))
    if cursor.get("uidvalidity") != checkpoint["uidvalidity"]:
        unresolved.update({f"{cursor['uidvalidity']}:{key}": rec for key, rec in pending.items()})
        pending = {}
    ids = sorted(set(ids).union(map(int, pending)))
    checkpoint["pending"] = {}
    result = {"bounces": [], "replies": [], "triage_used_ai": False, "mail_cursor": checkpoint, "unreadable": []}
    for offset in range(0, len(ids), 15):
        _read_page(box, ids[offset:offset + 15], fetch, result, pending, unresolved, uid_prefix=uid_prefix)
    for key, rec in unresolved.items():
        if rec["attempts"] >= 2:
            result["unreadable"].append(_failure_notice(rec))
        else:
            checkpoint.setdefault("unresolved", {})[key] = dict(rec, attempts=rec["attempts"] + 1)
    if checkpoint["pending"] and cursor and cursor.get("checked_on"):
        checkpoint["checked_on"] = cursor["checked_on"]
    return result
