"""Private check schedules, grouped independently of legal obligations."""
import datetime as dt
from email.utils import parseaddr
import hashlib
import re
import time

import followup_store as tasks
import quiet_messages as quiet
import submission_index as receipts
import trusted_files as files
import watch_progress as progress
from case_watch_updates import locked_change

RESULT = re.compile(r"已(?:经)?(?:有结果|收到.{0,6}(?:答复|回复|结果)|答复|回复|办结|结案|完成|处理完|关闭|撤回)|无需跟进|不用跟进|处理结果[：:]")
CODE = re.compile(r"(?:回执|查询码|编号|单号)[：: ]+([A-Za-z0-9_-]{6,80})")
DATE = re.compile(r"(?<!\d)20\d\d-\d\d-\d\d(?!\d)")


def digest(key):
    return hashlib.sha256(str(key).encode()).hexdigest()[:32]


def normalize(value):
    return re.sub(r"[\s·《》：:，。]+", "", str(value or "")).casefold()


def pair(target, subject):
    if not target or not subject:
        return ""
    target = str(target).split("→")[-1].strip()
    if "@" in target:
        target = parseaddr(target)[1].casefold()
        subject = re.sub(r"^(?:(?:re|回复|答复)\s*[:：]\s*)+", "", str(subject), flags=re.I)
    return "pair:" + normalize(target) + "|" + normalize(subject) if target else ""


def aliases(row):
    codes = receipts.codes(row) | receipts.codes({"receipt_no": row.get("receipt_id")})
    keys = {"ref:" + code for code in codes}
    if row.get("case_no") and not str(row["case_no"]).isascii():
        keys.add("docket:" + normalize(row["case_no"]))
    if row.get("case_id"):
        keys.add("case:" + row["case_id"])
    target = row.get("organ") or row.get("target_organ") or row.get("target_label") or row.get("target")
    if identity := pair(target or row.get("from"), row.get("subject") or row.get("title")):
        keys.add(identity)
    return keys


def eligible(line, cols):
    if len(cols) < 4 or "匿名反映" in line or "hotline12345" in line:
        return False
    return quiet.checking(line) or RESULT.search(line) or quiet.ledger_action(line)


def ledger_rows(text):
    for line in text.splitlines():
        cols = [s.strip(" *`") for s in line.strip("| ").split("|")]
        if not eligible(line, cols):
            continue
        execution = bool(DATE.fullmatch(cols[0]))
        numbered = cols[0].isdigit() and len(cols) >= 5
        row = dict(organ=cols[2] if execution else "", subject=cols[3] if execution or numbered else cols[0],
                   receipt_codes=CODE.findall(line), resolved=bool(RESULT.search(" ".join(cols[4:] or cols[1:]))))
        if numbered:
            row["case_id"] = "ledger-" + hashlib.sha1((cols[2] or cols[3]).encode()).hexdigest()[:10]
        if execution:
            row["submitted_at"] = cols[0]
        if quiet.checking(line) and (dates := DATE.findall(line)):
            row["check_at"] = dates[-1]
        if action := quiet.ledger_action(line):
            row.update(action=action, ledger_key=digest(line.strip()))
        yield row


def _iso_ts(value):
    if isinstance(value, (int, float)):
        return int(value / 1000 if value > 1e12 else value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.strip())
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=tasks.BEIJING)
        return int(parsed.timestamp())
    except (ValueError, OSError, OverflowError):
        return None


def case_row(case):
    refs = case.get("case_refs") or {}
    codes = receipts.codes(refs) | receipts.codes({"receipt_no": refs.get("receipt_id")})
    is_resolved = resolved(case)
    row = dict(case, receipt_codes=list(codes), organ=case.get("organ") or refs.get("organ") or refs.get("target_organ"),
               subject=case.get("subject") or refs.get("subject", ""), resolved=is_resolved,
               resolved_at=resolved_at(case) if is_resolved else None)
    row["case_no"] = refs.get("case_no", "")
    return add_dates(row)


def resolved_at(case):
    if case.get("stage") == "closed":
        events = case.get("events") or []
        stamps = [_iso_ts(case.get("updated_at")), _iso_ts(events[-1].get("at")) if events else None,
                  _iso_ts(case.get("created_at"))]
        stamps = [t for t in stamps if t is not None]
        return max(stamps) if stamps else None
    events = progress.verified_events(case)
    for ev in reversed(events):
        if ev.get("source") == "owner_chat":
            break
        if RESULT.search(str(ev.get("summary"))) or ev.get("type") in ("official_reply", "petition_substantive_reply"):
            return _iso_ts(ev.get("at")) or _iso_ts(case.get("updated_at"))
    return None


def resolved(case):
    if case.get("stage") == "closed":
        return True
    events = progress.verified_events(case)
    for ev in reversed(events):
        if ev.get("source") == "owner_chat":
            break
        if RESULT.search(str(ev.get("summary"))) or ev.get("type") in ("official_reply", "petition_substantive_reply"):
            return True
    return False


def add_dates(row):
    import datetime as _dt
    for item in row.get("deadlines", []):
        if item.get("status") != "open":
            continue
        if item.get("who") == "organ":
            raw_due = item.get("due") or item.get("date") or ""
            if raw_due and item.get("calendar_warning"):
                try:
                    raw_due = (_dt.date.fromisoformat(str(raw_due)[:10]) + _dt.timedelta(
                        days=progress.UNCOVERED_CALENDAR_ORGAN_BUFFER_DAYS
                    )).isoformat()
                except ValueError:
                    pass
            if raw_due:
                row["limit"] = max(row.get("limit", ""), raw_due)
        if quiet.checking(item.get("name")) or item.get("who") == "organ":
            row["check_at"] = min(row.get("check_at") or "9999", item.get("date") or "9999")
    return row


def add_tasks(rows):
    for r in tasks.read()["items"]:
        if r["status"] in tasks.OPEN or r.get("outcome_key"):
            item = dict(title=r["goal"], case_id=r["case_id"], task=r["number"])
            item["receipt_codes"] = CODE.findall(r["goal"])
            matches = {c["case_id"] for c in rows if c.get("case_id") and c.get("title") and c["title"] in r["goal"]}
            if not item["case_id"] and len(matches) == 1:
                item["case_id"] = matches.pop()
            if quiet.internal(r):
                item["check_at"] = tasks.local_time(r["next_at"])[:10]
            rows.append(item)


def groups(store, text):
    rows = [case_row(c) for c in store.iter_cases() if c.get("identity_mode") != "anonymous"]
    rows.extend(ledger_rows(text))
    add_tasks(rows)
    return [combine(g) for g in cluster(rows)]


def cluster(rows):
    """Join transitively, including preserved links from earlier filings."""
    index = receipts.watch_index(preview=True)
    by_key = {}
    for row in rows:
        own = receipts.lookup(index, row) or {}
        keys = aliases(row) | aliases(own) | set(row.get("links", ()))
        if not keys:
            keys.add("topic:" + normalize(row.get("subject") or row["title"]))
        group = [row]
        previous = {id(by_key[key]): by_key[key] for key in keys if key in by_key}
        for members in previous.values():
            keys.update(members[0]["keys"])
            group.extend(members)
        group[0]["keys"] = keys
        for key in keys:
            by_key[key] = group
    return list({id(v): v for v in by_key.values()}.values())


def combine(rows):
    keys = sorted(rows[0]["keys"])
    group = dict(keys=keys, ids={r["case_id"] for r in rows if r.get("case_id")},
                 tasks={r["task"] for r in rows if r.get("task")}, resolved=any(r.get("resolved") for r in rows))
    for key in ("title", "organ", "subject", "events", "submitted_at", "limit", "check_at", "resolved_at"):
        values = [r[key] for r in rows if r.get(key)]
        if values:
            group[key] = min(values) if key == "check_at" else max(values) if key in ("limit", "resolved_at") else values[-1]
    group["ledger"] = {r["ledger_key"]: r["action"] for r in rows if r.get("ledger_key")}
    group["key"] = digest(keys[0])
    return group


def completion(name, quote):
    verbs = set(quiet._ACTION.findall(name)) - {"提交", "递交", "寄送"}
    if verbs.intersection({"缴纳", "缴费", "交费", "支付诉讼费"}):
        verbs.update({"缴费", "交费", "缴纳诉讼费"})
    if verbs.intersection({"申请行政复议", "行政复议", "申请复议", "复议"}):
        verbs.update({"申请行政复议", "申请复议"})
    if not verbs or re.search("不确定|打算|上诉期|上诉期限|补正期|举证期|缴费期", quote):
        return False
    if re.search("没|未|尚|准备|对方|被告|原告|法院已|已收到", quote):
        return False
    done = "(?:我)?(?:已经|已|完成了?|办完了?|提交了|寄了|做完了|已提交|已完成)"
    return any(re.search(f"{done}{v}(?:了|完毕|[，。！]|$)|{v}(?:材料|申请|状)?(?:已经|已)?(?:完成|办完|交了|提交了?|办好了|了)", quote)
               for v in verbs)


def change_item(item, key, quote, undo):
    name = item.get("name") or item.get("action", "")
    if undo:
        if item.get("outcome_key") == key:
            item.pop("outcome_key")
            item.update(status="open")
    elif item.get("status") == "open" and (quiet.checking(name) or completion(name, quote)):
        item.update(status="done", outcome_key=key)


def completed_dates(items, quote):
    matches = [d for d in items if d.get("status") == "open" and not quiet.checking(d.get("name"))
               and completion(d.get("name", ""), quote)]
    if len(matches) < 2:
        return matches
    return [d for d in matches if d.get("date") and d["date"] in quote]


@locked_change
def record(store, case_id, key, quote, kind):
    case = store.get(case_id)
    if case.get("stage") == "closed" or case.get("identity_mode") == "anonymous":
        return
    changed = False
    legal = completed_dates(case["deadlines"], quote)
    for item in case["deadlines"] + case["next_actions"]:
        before = item.get("status")
        if item in legal or item not in case["deadlines"] or kind == "reopen" or quiet.checking(item["name"]):
            change_item(item, key, quote, kind == "reopen")
        changed |= before != item.get("status")
    if not quote and not changed:
        return
    if quote:
        case["events"].append(dict(at=dt.datetime.now(tasks.BEIJING).isoformat(), type=kind, source="owner_chat",
                                   summary=quote, outcome_key=key))
    store._write(case)


def change_task(r, key, quote, undo, owner, before=None):
    if undo and r.get("outcome_key") == key:
        r.update(status="active", result="", failures=0, nudged=False)
        r.pop("outcome_key")
    elif not undo and r["status"] in tasks.OPEN:
        if before is not None and int(r.get("created_at") or 0) > before:
            return
        if not (quiet.internal(r) or completion(r["goal"], quote) or owner and r["kind"] == "work"
                and not quiet.owner_date({"action": r["goal"]})):
            return
        r.update(status="done", result=quote or "已记录结果", outcome_key=key)
    else:
        return
    r.update(lease_until=0, pending_notices=[])
    tasks.touch(r, int(time.time()))
    r["announced_revision"] = r["revision"]


def apply(store, group, quote="", kind="result", before=None):
    for cid in group["ids"]:
        if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}", cid) and files.is_file(store._path(cid)):
            record(store, cid, group["key"], quote, kind)
    if group["tasks"]:
        with tasks.transaction() as data:
            for r in data["items"]:
                if r["number"] in group["tasks"]:
                    change_task(r, group["key"], quote, kind == "reopen", bool(quote), before=before)


def evidence(group, rows):
    for row in rows:
        if aliases(row).intersection(group["keys"]):
            yield row


def result(signal):
    text = str(signal.get("status") or signal.get("case_status") or signal.get("summary") or "")
    return (signal.get("closure") or signal.get("is_closed") or RESULT.search(text)
            or signal.get("category") == "official_reply")


def visit(store, group, rec, today, signals):
    current = today.isoformat()
    was_done = bool(rec.get("done"))
    if group["resolved"]:
        rec["done"] = True
        if group.get("resolved_at"):
            rec["done_at"] = max(int(rec.get("done_at") or 0), int(group["resolved_at"]))
        elif not was_done:
            rec.setdefault("done_at", int(time.time()))
    if rec.get("done"):
        cutoff = rec.get("done_at") or group.get("resolved_at")
        if not cutoff and rec.get("found"):
            cutoff = _iso_ts(rec["found"] + "T23:59:59+08:00")
        if group.get("check_at") and (cutoff or not was_done):
            apply(store, group, before=cutoff)
        return False
    if not group.get("check_at"):
        return False
    limit = group.get("limit") or ""
    for signal in evidence(group, signals):
        if signal.get("overdue"):
            rec["limit_passed"] = True
            continue
        if result(signal):
            now = int(time.time())
            apply(store, group, before=now)
            rec.update(done=True, done_at=now, found=current, important=progress.important(signal))
            return False
    if (current > limit if limit else rec.get("limit_passed")):
        return True
    if current < rec.get("next", group["check_at"]):
        return False
    count = rec.get("attempts", 0) + 1
    delay = min(30, 2 ** min(count, 5))
    rec.update(attempts=count, next=(today + dt.timedelta(days=delay)).isoformat())
    defer(group, rec["next"])
    return False


def defer(group, date):
    if not group["tasks"]:
        return
    next_at = int(dt.datetime.fromisoformat(date).replace(tzinfo=tasks.BEIJING, hour=9).timestamp())
    with tasks.transaction() as data:
        for r in data["items"]:
            if r["number"] not in group["tasks"] or r["status"] not in tasks.OPEN or not quiet.internal(r):
                continue
            if r["next_at"] < next_at:
                r.update(next_at=next_at, slot_at=next_at)


def schedule(store, groups, state, today, signals, journal):
    checks = state.setdefault("checks", {})
    due = []
    state["_resolved"] = set()
    known = {alias: key for key, info in {**checks, **journal}.items() for alias in info.get("aliases", [])}
    for group in groups:
        aliases = list(map(digest, group["keys"]))
        prior = {known[a] for a in aliases if a in known}
        if len(prior) == 1:
            group["key"] = prior.pop()
        rec = checks.setdefault(group["key"], {})
        latest = journal.get(group["key"], {})
        if latest and rec.get("event") != latest["event"]:
            rec.clear()
            rec.update(done=latest["kind"] != "reopen", event=latest["event"])
            if latest["kind"] != "reopen" and isinstance(latest.get("at"), (int, float)) and latest["at"] >= 1_000_000_000:
                rec["done_at"] = int(latest["at"])
        rec["aliases"] = aliases
        if visit(store, group, rec, today, signals):
            due.append(group)
        if rec.get("done"):
            state["_resolved"].update(group["keys"])
    return due


def question(groups, state, today, slots):
    if not groups or slots <= 0 or state.get("triage_asked") == today.isoformat():
        return ""
    chosen = groups[:slots]
    for group in chosen:
        state["checks"][group["key"]]["done"] = True
        state["checks"][group["key"]]["asked"] = today.isoformat()
    state["triage_asked"] = today.isoformat()
    names = "、".join(dict.fromkeys(quiet.topic(g) for g in chosen))
    return quiet.gate(f"关于{names}，你收到答复或延期通知了吗？", "之前等答复的事，你收到消息了吗？")
