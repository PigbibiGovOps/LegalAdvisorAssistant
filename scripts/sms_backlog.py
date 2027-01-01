"""Drain the relay in bounded digests. Persist only timestamps and replay fingerprints."""
from dataclasses import dataclass
import hashlib
import json
import urllib.parse
import urllib.request

import sms_relay as sr

PAGE_SIZE = 200
DIGEST_SIZE = 3
GAP_NOTE = "短信里还有一段记录没能查全，请先在手机上核对一下。"


def fetch(*, since_ms, env, opener, limit=PAGE_SIZE, **paging):
    parsed = urllib.parse.urlsplit(str(env.get("PUSHPLUS_RELAY_INBOX_URL", "")).strip())
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return []
    pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    pairs.extend([("since", max(0, since_ms)), ("limit", limit), *paging.items()])
    url = urllib.parse.urlunsplit(parsed._replace(query=urllib.parse.urlencode(pairs)))
    token = str(env.get("PUSHPLUS_RELAY_INBOX_TOKEN", "")).strip()
    req = urllib.request.Request(url, headers={
        "Accept": "application/json", "Authorization": f"Bearer {token}", "User-Agent": sr.USER_AGENT,
    })
    with opener(req, timeout=15) as resp:
        return sr._parse_messages(resp.read().decode("utf-8", errors="ignore"))


def _stamp(row):
    try:
        ts = sr._received_at_ms(row)
        return ts if ts and 0 < ts < 253402214400000 else 0
    except (ValueError, OverflowError):
        return 0


def _fingerprint(row):
    data = json.dumps(row, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(data).hexdigest()


def _older(rows, since, env, opener, *, page_size=PAGE_SIZE):
    page = fetch(since_ms=since, env=env, opener=opener, limit=page_size, offset=len(rows) - 1)
    if page and page[0] == rows[-1] and page != rows[-page_size:]:
        return page[1:], len(page) < page_size
    # Some relays only implement since and limit. A capped response cannot certify coverage.
    limit = 2 * len(rows)
    larger = fetch(since_ms=since, env=env, opener=opener, limit=limit)
    if len(larger) <= len(rows) or larger[:len(rows)] != rows:
        return [], False
    return larger[len(rows):], len(larger) < limit


def _window(rows, since, env, opener, *, page_size=PAGE_SIZE):
    """Require a one-row overlap for newest-first pagination. Never jump an unproven gap."""
    rows = list(rows)
    effective_page = max(1, int(page_size or PAGE_SIZE))
    if len(rows) < effective_page:
        return rows, True
    stamps = [_stamp(r) for r in rows]
    if stamps == sorted(stamps) and stamps[0] < stamps[-1]:
        # The final timestamp can straddle the page. Read it again next time.
        return [r for r in rows if _stamp(r) < stamps[-1]], True
    for _ in range(32):
        try:
            older, end = _older(rows, since, env, opener, page_size=effective_page)
            rows.extend(older)
            if end:
                return rows, True
            if not older or len(rows) > 6400:
                break
        except Exception:
            break
    return rows, False


def _fresh(window, since, processed):
    if window and _stamp(window[0]) > _stamp(window[-1]):
        window = reversed(window)
    occurrences = {}
    for row in sorted(window, key=_stamp):
        stamp = _stamp(row)
        if stamp and stamp <= since:
            continue
        fingerprint = _fingerprint(row)
        occurrences[fingerprint] = occurrences.get(fingerprint, 0) + 1
        key = f"{fingerprint}/{occurrences[fingerprint]}"
        if not stamp:
            # Keep the content available without passing broken timestamps into date formatting.
            row = {k: row[k] for k in ("sender", "from", "phone", "text", "title", "body", "content", "message")
                   if k in row}
        if key not in processed:
            yield stamp, key, row


@dataclass
class Retry:
    notice: dict


def _decision(key, item, retries):
    if not isinstance(item, Retry):
        retries.pop(key, None)
        return item
    retries[key] = retries.get(key, 0) + 1
    if retries[key] >= 3:
        retries.pop(key)
        return item.notice
    return None


def _missing_note(retries, fresh, covered, gap):
    if not covered:
        return "" if gap else GAP_NOTE
    missing = retries.keys() - {key for _, key, _ in fresh}
    expired = False
    for key in missing:
        retries[key] += 1
        if retries[key] >= 3:
            del retries[key]
            expired = True
    return "之前有短信没能判断是否需要处理，现在找不到原文了，请在手机上核对一下。" if expired else ""


def batch(rows, cursor, env, opener, classify, *, page_size=PAGE_SIZE):
    since = cursor["last_ts_ms"]
    window, covered = _window(rows, since, env, opener, page_size=page_size)
    seen = dict(cursor.get("processed", {}))
    fresh = list(_fresh(window, since, seen))
    selected, alerts = [], []
    retries = dict(cursor.get("retries", {}))
    last = max((_stamp(r) for r in window), default=since)
    for offset in range(0, len(fresh), 40):
        page = fresh[offset:offset + 40]
        decisions = classify([row for _, _, row in page])
        for i, (stamp, key, row) in enumerate(page):
            if alert := _decision(key, decisions.get(i), retries):
                alerts.append(alert)
            if key not in retries:
                seen[key] = stamp
            selected.append(row)
            if len(alerts) == DIGEST_SIZE:
                break
        if len(alerts) == DIGEST_SIZE:
            break
    if len(selected) < len(fresh):
        from rollout_limit import deferred
        deferred(len(fresh) - len(selected))
        last = fresh[len(selected)][0] - 1
    note = _missing_note(retries, fresh, covered, cursor.get("gap"))
    if retries:
        last = since
    # Never advance past an undelivered item, even when timestamps are tied.
    last = max(since, last) if covered else since
    pending = {key: ts for key, ts in seen.items() if ts > last or not ts}
    checkpoint = {"last_ts_ms": last, "processed": pending, "gap": not covered}
    if retries:
        checkpoint["retries"] = retries
    return selected, alerts, checkpoint, note
