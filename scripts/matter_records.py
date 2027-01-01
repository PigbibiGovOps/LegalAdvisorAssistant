"""Join recorded requests, statutory dates, replies and actual dispatches without changing watch state."""
import datetime as dt
import json
import os
from pathlib import Path
from email.utils import parseaddr
import re

import case_state
import followup_store
import legal_deadlines as ld
import matter_checks as mc
import owner_outcomes
import petition_closures
import petition_window
import quiet_messages as quiet
import submission_index as receipts
import trusted_files as files

PROGRESS = re.compile(r"空白办结|履职进度监督|查询.{0,8}进度|办理进度.{0,6}查询|补发.{0,6}答复|催办|催复|索要书面")
DISCLOSURE = re.compile(r"信息公开申请|申请.{0,6}公开.{0,16}(?:记录|材料)|调取.{0,12}办理记录")
SUPERVISE = re.compile(r"督办|督促|监督办理|履职监督")
ROUTES = ("official_email", "superior_organ", "higher_organ", "petition_office", "supervision_email",
          "disclosure_email", "review_organ", "review_email", "remedy_organ", "remedy_email",
          "city", "district", "category_path", "region")
TERMINAL = {"SUBMITTED", "DISPATCHED"}
UNCERTAIN = {"SUBMISSION_UNKNOWN", "COMMITTING", "NEEDS_REVIEW", "DISPATCHING"}


def day(raw):
    if isinstance(raw, (float, int)) and raw:
        return dt.datetime.fromtimestamp(raw, ld.TZ).date().isoformat()
    try:
        value = dt.datetime.fromisoformat(str(raw))
        return (value.astimezone(ld.TZ) if value.tzinfo else value).date().isoformat()
    except ValueError:
        return str(petition_window.date(raw) or "")


def means(data, title, automatic):
    if data.get("matter_means") in ("progress", "supervision", "disclosure", "review", "reconsider", "action"):
        return data["matter_means"]
    if data.get("blank_case_ref") or PROGRESS.search(title):
        return "progress"
    if DISCLOSURE.search(title):
        return "disclosure"
    if SUPERVISE.search(title):
        return "supervision"
    for word, key in (("信访复查", "review"), ("行政复议申请", "reconsider"), ("起诉状", "action")):
        if word in title:
            return key
    if automatic:
        return {"admin_supervision_email": "supervision", "document_request": "disclosure"}.get(
            data.get("action_class"), "progress")
    return ""


_REF_RE = re.compile(r"[a-zA-Z0-9_-]+")
_BLANK_LINK_RE = re.compile(r"空白办结程序违规督办[：:]\s*([A-Za-z0-9_-]+)")
_PROGRESS_BODY_RE = re.compile(r"关于「([^」]+)」办理进度")


def refs(row):
    return receipts.codes(row) | {v.upper() for v in petition_window.refs(row) if _REF_RE.fullmatch(v)}


def normalize(data, *, _codes=None):
    row = dict(data)
    row["organ"] = str(data.get("organ") or data.get("target_organ") or data.get("organ_name") or "").strip()
    row["subject"] = str(data.get("subject") or data.get("summary") or data.get("title") or "").strip()
    row["submitted_at"] = day(data.get("submitted_at"))
    row["receipt_codes"] = list(_codes) if _codes is not None else sorted(refs(data))
    row["links"] = ["ref:" + code for code in row["receipt_codes"]]
    row["title"] = row.get("title") or row["subject"]
    return row


def previous_links(data, row):
    title = row["subject"]
    links = set(row["links"])
    if match := _BLANK_LINK_RE.search(title):
        links.add("ref:" + match[1].upper())
    original = data.get("matter_subject") or title.removeprefix("履职进度监督：")
    if match := _PROGRESS_BODY_RE.search(row["body"]):
        original = match[1]
    if pair := mc.pair(data.get("matter_organ") or row["organ"], original):
        links.add(pair)
    if row.get("to") and isinstance(row["to"], list) and row["subject"]:
        links.add(mc.pair(row["to"][0], row["subject"]))
    return sorted(links)


def is_automatic(rec):
    return rec.get("approved_by") == "autonomy:B" or bool(rec.get("queue_id") or (rec.get("autonomy") or {}).get("auto"))


def submission_date(rec):
    receipt = rec.get("receipt") or {}
    return rec.get("dispatched_at") or receipt.get("submitted_at") or rec.get("committed_at") or rec.get("created_at")


def route_from_prior(data, row):
    to = data.get("to") or []
    if row["channel"] != "womail" or not row["filed"] or len(to) != 1 or row["means"]:
        return
    if (data.get("target_organ") or data.get("organ")) and not row.get("official_email"):
        row["official_email"] = parseaddr(to[0])[1]


def filing(rec):
    data = rec.get("payload") or {}
    status = rec["status"]
    automatic = is_automatic(rec)
    stamp = submission_date(rec)
    rec_refs = refs(rec)
    all_codes = sorted(rec_refs | refs(data))
    row = normalize(dict(data, receipt_codes=all_codes,
                         submitted_at=stamp, case_id=data.get("case_id") or data.get("case_state_id") or rec.get("case_id"),
                         summary=data.get("summary") or rec.get("summary"),
                         target_organ=data.get("target_organ") or rec.get("target_organ") or rec.get("target_label")),
                    _codes=all_codes)
    row.update(channel=rec.get("channel", "petition"), automatic=automatic, status=status,
               body=data.get("body") or data.get("body_text") or "", source_id=rec.get("approval_id") or rec.get("queue_id"),
               filed=status in TERMINAL, pending=status in UNCERTAIN or status in ("PENDING", "APPROVED"),
               own_codes=sorted(rec_refs), identity_mode=rec.get("identity_mode") or data.get("identity_mode"))
    row["means"] = means(data, row["subject"], automatic)
    row["links"] = previous_links(data, row)
    route_from_prior(data, row)
    return {k: v for k, v in row.items() if k in ROUTES or k in (
        "case_id", "organ", "subject", "title", "submitted_at", "receipt_codes", "links", "means",
        "source_id", "channel", "body", "status", "automatic", "filed", "pending", "own_codes",
        "deadline_rule", "accepted_at", "identity_mode", "anonymous", "request", "matter_subject", "matter_organ")}


def record_rows(records, queue, state, today):
    """Retain successful uses beyond the portal window. A queued request is not evidence of a send."""
    history = state.setdefault("history", {})
    pending = []
    for rec in [*queue, *records]:
        if rec["status"] not in TERMINAL | UNCERTAIN | {"PENDING", "APPROVED"}:
            continue
        row = filing(rec)
        key = row["source_id"]
        if row["pending"]:
            pending.append(row)
            continue
        if not row["submitted_at"] or not key:
            row["pending"] = True
            pending.append(row)
            continue
        if key not in history and (today - ld.parse_date(row["submitted_at"])).days > 180:
            continue
        old = history.get(key, {})
        row["links"] = sorted(set(old.get("links", [])) | set(row["links"]))
        row["own_codes"] = sorted(set(old.get("own_codes", [])) | set(row["own_codes"]))
        history[key] = row
    return [dict(row) for row in history.values()] + pending


def case_rows(store, ledger):
    errors = []
    rows = []
    for case in store.iter_cases(errors):
        data = dict(case.get("case_refs") or {})
        data.update({k: v for k, v in mc.case_row(case).items() if v})
        if not data.get("submitted_at"):
            evidence = [e for e in mc.progress.verified_events(case) if e.get("type") in ("submitted", "petition_submitted")]
            if evidence:
                data["submitted_at"] = evidence[0].get("at")
        data["is_case"] = True
        rows.append(normalize(data))
    if errors:
        raise ValueError("Unreadable case history")
    completed = owner_outcomes.completed_ledger()
    rows.extend(normalize(r) for r in mc.ledger_rows(ledger) if r.get("ledger_key") not in completed)
    mc.add_tasks(rows)
    active = {r["number"]: r for r in followup_store.read()["items"] if r["status"] in followup_store.OPEN}
    for row in rows:
        if task := active.get(row.get("task")):
            row["owner_task"] = task["kind"] == "remind" or quiet.owner_date(dict(action=task["goal"]))
    return rows


def portal_row(raw):
    row = normalize(raw)
    row.update(channel="petition", portal=True)
    if "重复" in row.get("status", "") and not row.get("notice_text"):
        row["notice_text"] = row["status"]
    if "不予受理" in row.get("status", "") and not row.get("notice_text"):
        row["detail_pending"] = True
    if not row.get("verified_blank") and (row.get("closure") == "blank" or
                                           petition_closures.closed(row.get("status", "")) and not row.get("closure")):
        row["detail_pending"] = True
    return row


def sources(store, queue, state, today, *, snapshot=None, cases=None, ledger=None, current=None):
    from deadline_watch import default_ledger_path, default_petition_cursor_path
    path = Path(os.getenv("LEGAL_LEDGER_PATH") or default_ledger_path()).expanduser()
    if ledger is None:
        ledger = files.read_text(path) if files.is_file(path) else ""
    if snapshot is None:
        cursor = default_petition_cursor_path()
        snapshot = json.loads(cursor.read_text()) if cursor.is_file() else {}
    records = store.list_records()
    if len(records) < len(list(store.store_dir.glob("apr_*.json"))):
        raise ValueError("Incomplete approval history")
    if current:
        records = [r for r in records if r["approval_id"] != current]
        queue = [r for r in queue if r.get("dispatch_pid") != os.getpid()]
    rows = record_rows(records, queue, state, today)
    rows.extend(case_rows(cases or case_state.CaseStateStore(), ledger))
    rows.extend(portal_row(r) for r in snapshot.get("petitions", []))
    rows.extend(dict(r) for r in state.get("signals", {}).values())
    legacy_links(rows, state)
    return rows


def legacy_links(rows, state):
    if "prior_blanks" not in state:
        from deadline_watch import default_notify_state_path
        path = default_notify_state_path()
        legacy = json.loads(path.read_text()) if path.is_file() else {}
        state["prior_blanks"] = legacy.get("auto_blank_closure_done", [])
    for ref in state["prior_blanks"]:
        if not any(r.get("means") and "ref:" + ref.upper() in r["links"] for r in rows):
            rows.append(normalize(dict(case_ref=ref, pending=True)))


def answers_from_case(row):
    for event in mc.progress.verified_events(row):
        kind = event.get("type")
        if kind in ("official_reply", "petition_substantive_reply", "reply", "answer"):
            yield dict(answer=event.get("notice_text") or event.get("summary"), reply_date=day(event.get("at")))
        elif kind == "petition_blank_closure" and event.get("verified_blank"):
            yield dict(closure="blank", verified_blank=True, closed_at=day(event.get("at")))


def signal(row):
    """Persist only the observed text, never its suggested instructions or a generated summary."""
    data = normalize(row)
    text = row.get("notice_text") or row.get("answer") or row.get("reply_text") or row.get("preview") or ""
    blank = petition_closures.verified_blank(row)
    data.update(answer=text, verified_blank=blank,
                reply_date=day(row.get("reply_date") or row.get("received_at") or row.get("date") or row.get("closed_at")))
    if row.get("from") and (pair := mc.pair(row["from"], data["subject"])):
        data["links"].append(pair)
    return {k: v for k, v in data.items() if k in (
        "links", "answer", "reply_date", "subject", "title", "case_id", "organ", "receipt_codes", "submitted_at",
        "record_id", "case_ref", "closure", "verified_blank", "closed_at", "official_email", "is_judicial_litigation")}


def clustered(rows):
    outcomes = owner_outcomes.read()["latest"]
    done = {a for item in outcomes.values() if item["kind"] != "reopen" for a in item.get("aliases", [])}
    for group in mc.cluster(rows):
        keys = sorted(group[0]["keys"])
        if keys and any(r.get("submitted_at") or r.get("is_case") for r in group):
            yield dict(rows=group, aliases=keys, key=mc.digest(keys[0]),
                       owner_done=any(mc.digest(k) in done for k in keys))
