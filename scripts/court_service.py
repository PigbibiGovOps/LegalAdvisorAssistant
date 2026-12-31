"""Court service provenance, verified reminders and idempotent signed-file intake."""
import datetime as dt
import hashlib
import os
import re
from pathlib import Path

import case_watch_updates as updates
import court_feeds
import evidence_index
import legal_deadlines as ld
import trusted_files as files


def timestamps(row):
    out = {}
    for field, keys in (("served_at", ("sdsj", "served_at", "service_at")),
                        ("arrived_at", ("ddsj", "arrived_at", "delivered_at")),
                        ("signed_at", ("qdsj", "qssj", "signed_at"))):
        for key in keys:
            if row.get(key):
                out[field] = str(row[key])
                out[field + "_source"] = key
                break
    return out


def _date(raw):
    try:
        stamp = dt.datetime.fromisoformat(raw.replace("/", "-"))
        if stamp.tzinfo:
            stamp = stamp.astimezone(ld.TZ)
        if stamp.date() <= dt.datetime.now(ld.TZ).date():
            return stamp.date().isoformat()
    except ValueError:
        pass
    return ""


def details(delivery):
    data = {**delivery, **timestamps(delivery)}
    sent = str(data.get("sent_at") or "")
    key = data.get("delivery_id") or f"{data.get('case_no')}|{data.get('doc_name')}|{sent}"
    result = dict(key=key, court=delivery.get("court", ""), sent_at=sent, earliest=_date(sent), date="", timestamp="", source="")
    if data.get("legacy_intake"):
        result["legacy_intake"] = True
    for field in ("served_at", "arrived_at", "signed_at"):
        raw = str(data.get(field) or "").strip()
        day = _date(raw)
        if day:
            result.update(date=day, timestamp=raw, source=delivery.get(field + "_source", data[field + "_source"]))
            break
    return result


def _protected_copy(path, digest):
    return (files.is_file(path) and not files.file_stat(path).st_mode & 0o222
            and evidence_index.sha256_file(path) == digest)


def archive_pdf(source, directory, label, case):
    """Reuse a verified archive on retry, including after a failed Telegram send."""
    with files.open_local(source) as handle:
        content = handle.read()
    if not court_feeds.valid_pdf(content):
        raise ValueError("Invalid court PDF")
    digest = hashlib.sha256(content).hexdigest()
    for item in case.get("evidence", []):
        path = Path(item["path"])
        if item["sha256"] == digest and _protected_copy(path, digest):
            return path
    target = directory / f"{label}_{digest[:12]}.pdf"
    version = 1
    while files.is_file(target):
        if _protected_copy(target, digest):
            return target
        version += 1
        target = directory / f"{label}_{digest[:12]}_{version}.pdf"
    with files.atomic_output(target, replace=False) as dst:
        dst.write(content)
        os.fchmod(dst.fileno(), 0o444)
    return target


def document_type(name):
    if ld.incoming_label(name or ""):
        return "other"
    for pattern, kind in (("判决书", "judgment"), ("裁定书", "ruling"), ("决定书", "decision"),
                          ("传票|开庭|出庭|到庭", "hearing_notice"), ("举证", "evidence_notice"),
                          ("应诉|答辩", "defence_notice"), ("缴费|预交|补缴|诉讼费|交费|受理费", "payment_notice"),
                          ("补正|补充材料", "supplement_notice")):
        if re.search(pattern, name or ""):
            return kind
    return "other"


def _read(service, paths, case):
    from intake_official_doc import document_text, analyse_document
    text = document_text(paths, ocr=service.get("read_scans", False)) if service.get("archived_file") else service.get("text") or service.get("document_text", "")
    result = analyse_document(text, service["date"], case=case)
    if (text and not result.get("ignored") and not result.get("cancellation") and service.get("custom_days") and not result["duties"] and not result["final"]
            and not result["document"] and not result["unresolved"] and service["date"]):
        label_txt = str(service.get("label") or "")
        is_admin_rev = ld.is_admin_reconsideration_context(text, label_txt) and bool(
            re.search(r"行政复议|复议机关", label_txt)
        )
        info = ld.custom_deadline(service["date"], service["custom_days"], who=service["custom_who"],
                                  reconsideration=is_admin_rev)
        result.update(duties=[dict(info, label="指定期限")], review=False)
        result.pop("reader_pending", None)
    for row in result["duties"]:
        row.pop("days_left", None)
    return result


def _context_changed(snapshot, case):
    return (case.get("parties") != snapshot.get("parties") or
            updates.open_hearing(snapshot) != updates.open_hearing(case))


def register(store, cid, service, label, rule, path, *, custom_days=None, custom_who="owner", paths=None):
    """Commit the signed original, analysis and all distinct duties under one lock."""
    key = service["key"]
    snapshot = store.get(cid)
    prior = snapshot.get("court_services", {}).get(key, {})
    service = dict(service, label=label, archived_file=str(path), pending=not service["date"], rule=None)
    # Do not reinterpret pre-upgrade service records when the watcher replays them.
    if prior.get("read_scans", not prior):
        service["read_scans"] = True
    if paths and len(paths) > 1:
        service["archived_files"] = list(map(str, paths))
    if custom_days is not None and custom_days > 0:
        service.update(custom_days=custom_days, custom_who=custom_who)
    elif prior.get("custom_days"):
        service.update(custom_days=prior["custom_days"], custom_who=prior["custom_who"])
    service["analysis"] = analysis = _read(service, paths or [path], snapshot)
    with files.file_lock(store._path(cid)):
        case = store.get(cid)
        registered = case.setdefault("court_services", {})
        if registered.get(key, {}) != prior or _context_changed(snapshot, case):
            raise ValueError("Service changed during intake")
        if prior != service:
            registered[key] = service
            if not service.get("channel"):
                note = "送达日待确认" if service["pending"] else f"送达时间 {service['timestamp']}（{service['source']}）"
                case["events"].append(dict(type="official_doc_received", source="court_online",
                                           summary=f"已归档《{label}》，{note}", at=dt.datetime.now(ld.TZ).isoformat()))
            _apply_analysis(case, service)
            store._write(case)
    rows = analysis["duties"]
    return {"service": service, "analysis": analysis, "deadlines": rows, "deadline": rows[0] if rows else None,
            "review_message": review_message(service) if analysis["review"] else "", "provisional_deadline": None}


def review_message(service):
    import quiet_messages as quiet
    title = quiet.phrase(service.get("label"), "官方文书")
    info = service["analysis"]
    if info.get("unreadable"):
        return f"《{title}》收到了，正文看不清，请马上核对原件里的期限，发一份清晰的照片给我。"
    instruction = next(iter(info.get("unresolved", [])), "") or info.get("remedy", "")
    if question := _event_question(info, title, instruction):
        return question
    if (copy := re.search(ld._COPY, instruction)) and "答辩" in instruction and not info.get("copy_enclosed"):
        return f"《{title}》要求交答辩状，但起算日还不清楚。你是哪天收到{copy[0]}的？"
    return _date_question(service, info, title, instruction)


def _event_question(info, title, instruction):
    import quiet_messages as quiet
    if question := info.get("appointment_question"):
        return f"《{title}》里写着“{question['quote']}”，这次{question['event']}需要你按这个日期参加吗？"
    if info.get("side_question"):
        return f"《{title}》写明了履行要求。{info['side_question']}"
    if event := info.get("missing_event"):
        return f"《{title}》要求在{event}后办理，请告诉我{event}的具体日期？"
    if info.get("missing_hearing"):
        event = "开庭" if info["missing_hearing"] in (True, "庭审", "开庭") else info["missing_hearing"]
        return f"《{title}》要求提前办妥“{quiet.instruction_excerpt(instruction)}”，这次是哪天{event}？"


def _date_question(service, info, title, instruction):
    import quiet_messages as quiet
    excerpt = quiet.instruction_excerpt(instruction)
    if "公告" in instruction:
        return f"《{title}》里写着“{excerpt}”，你知道公告是哪天发布、哪天期满的吗？"
    if not service.get("date") and instruction:
        return f"《{title}》提到“{excerpt}”，请尽快告诉我实际送达日期，我好核对期限。"
    if event := ld._OTHER_START.search(instruction):
        return f"《{title}》里写着“{excerpt}”，能告诉我{event[0]}的具体日期吗？"
    if instruction:
        return f"《{title}》提到“{excerpt}”，我还算不准截止日，能马上帮我核对这句里的期限吗？"
    if info.get("document") in ("判决", "裁定"):
        if not service.get("date"):
            return f"《{title}》的上诉期需要核对，请尽快告诉我实际送达日期。"
        return f"《{title}》还看不出能否上诉，请马上核对原件末尾有没有写上诉期限。"
    return f"《{title}》没写清办理期限，能马上发我写着截止日期的那一页吗？"


def _apply_analysis(case, service):
    from case_watch_updates import identify_deadlines, prepare_hearing, supersede_previous
    updates.apply_cancellation(case, service)
    updates.save_undated(case, service)
    rows = service["analysis"]["duties"]
    items = [d for d in case["deadlines"] if d.get("delivery_key") == service["key"]]
    if not items and service.get("legacy_intake"):
        items = _legacy_items(case, service)
    for row in rows:
        supersede_previous(case, row, service["key"])
        item = _corresponding(items, case, row)
        if item is None:
            item = dict(status="open")
            case["deadlines"].append(item)
        elif item in items:
            items.remove(item)
        _store_row(item, row, service)
    for stale in items:
        if stale["status"] == "open":
            stale.setdefault("previous_date", stale["date"])
            stale.update(status="superseded", date="", delivery_key=service["key"])
            for field in ld.DATE_FIELDS:
                stale.pop(field, None)
    identify_deadlines(case)
    prepare_hearing(case, service["key"])


def refresh_parties(case):
    """Re-evaluate the archived order locally when the owner identifies their side."""
    from intake_official_doc import analyse_document, document_text
    for service in case.get("court_services", {}).values():
        if not service.get("analysis", {}).get("performance"):
            continue
        paths = service.get("archived_files") or [service.get("archived_file")]
        text = document_text(paths, ocr=service.get("read_scans", False)) if paths[0] else service.get("text")
        if text:
            service["analysis"] = analyse_document(text, service["date"], case=case, second_reader=False)
            _apply_analysis(case, service)


def _corresponding(items, case, row):
    for item in items:
        if "duty" not in item or (item["duty"], item.get("quote")) == (row.get("duty"), row.get("quote")):
            return item
    if row.get("duty") == "hearing":
        # Enrich the feed appointment instead of issuing a second reminder.
        return next((d for d in case["deadlines"] if d.get("source") == "court_online"
                     and d["name"] == "开庭时间" and d["date"] == row["due"]), None)


def _legacy_items(case, service):
    label = "（" + service["label"] + "）"
    hits = [d for d in case["deadlines"] if d["name"].endswith(label)
            and d.get("source", "").startswith("court_online:service_date=")]
    if len(hits) != 1:
        return []
    item = hits[0]
    old_key = item.get("delivery_key", "")
    if old_key.startswith("legacy:"):
        case["court_services"].pop(old_key, None)
    item.setdefault("previous_source", item["source"])
    item.setdefault("previous_date", item["date"])
    return hits


def _store_row(item, row, service):
    key = service["key"]
    if item.get("superseded_by"):
        return
    if item["status"] == "superseded":
        item["status"] = "open"
    _replace_dates(item, row)
    extra = {k: v for k, v in row.items() if k not in ld.DATE_FIELDS and k != "days_left"}
    for field in ("payment_evidence", "relief_evidence"):
        if item.get(field):
            extra.pop(field, None)
    channel = service.get("channel", "court_online")
    item.update(extra, delivery_key=key, name=f"{row['label']}（{service['label']}）", provisional=False,
                source=f"{channel}:{service['source']}={service['timestamp']}")
    if row.get("duty") == "hearing":
        item["name"] = row["label"] if row["label"].startswith("参加") else "开庭时间"
        item["court"] = row["court"] or service.get("court", "")


def _replace_dates(item, info):
    dates = ld.stored_dates(info or {})
    for field in ld.DATE_FIELDS:
        if field == "note" and item.get("status") == "done":
            dates.pop(field, None)  # Preserve the owner's completion note.
        else:
            item.pop(field, None)
    item.update(dates)


def _old_service(case, item):
    key = item.get("delivery_key")
    if key:
        prior = case.get("court_services", {}).get(key, {})
        if "analysis" in prior or prior.get("rule") not in _OLD_RULES:
            return
        return dict(prior, key=key)
    if ":service_date=" not in item.get("source", ""):
        return
    if not item["name"].startswith(_OLD_LABELS):
        return
    channel, date = item["source"].split(":service_date=", 1)
    label = item["name"].partition("（")[2].removesuffix("）")
    hits = [e for e in case.get("evidence", []) if e.get("label") == label]
    path = hits[0].get("path") if len(hits) == 1 else ""
    return dict(key="legacy:" + item["deadline_id"], channel=channel, label=label, date=date, archived_file=path)


_OLD_RULES = ("civil_appeal", "ruling_appeal", "supplement_notice", "reconsideration_to_litigation",
              "admin_reconsideration", "petition_review", "info_disclosure")
_OLD_LABELS = tuple(ld.RULES[r]["label"] + "（" for r in _OLD_RULES) + ("补正/免交诉讼费材料期限（",)


def _recheck(case, item, service):
    from intake_official_doc import analyse_document, document_text
    date = service.get("date", "")
    service.update(rule=None, date=date, timestamp=service.get("timestamp") or date, pending=not date)
    service.setdefault("source", "service_date")
    service.setdefault("label", item["name"])
    text = service.get("text") or service.get("document_text") or item.get("document_text") or item.get("text")
    if not text and service.get("archived_file"):
        text = document_text(service.get("archived_files") or [service["archived_file"]], ocr=service.get("read_scans", False))
    service["analysis"] = analyse_document(text or "", date, second_reader=False, case=case)
    if service["analysis"].get("reader_pending") and not service.get("archived_file"):
        service["text"] = text
    for row in service["analysis"]["duties"]:
        row.pop("days_left", None)
    item.update(delivery_key=service["key"], previous_date=item["date"], previous_source=item.get("source"))
    case.setdefault("court_services", {})[service["key"]] = service
    _apply_analysis(case, service)


def restore_deadlines(case):
    """Correct old open rows on read. The next locked write or watch persists the result."""
    if case.get("stage") == "closed" or not isinstance(case.get("deadlines"), list):
        return case
    for item in list(case["deadlines"]):
        if not isinstance(item, dict) or item.get("status") != "open":
            continue
        if service := _old_service(case, item):
            _recheck(case, item, service)
            case["_rechecked"] = True
    return case


def _withdrawn(analysis, date):
    if analysis.get("cancellation", {}).get("previous_due") == date:
        return True
    return any(row.get("duty") == "hearing" and row.get("previous_due") == date and row["due"] != date
               for row in analysis.get("duties", []))


def feed_hearing(store, cid, date, record):
    """The case feed and the signed summons can describe the same hearing."""
    from case_watch_updates import identify_deadlines, prepare_hearing
    key = "feed:" + date
    with files.file_lock(store._path(cid)):
        case = store.get(cid)
        if any(d["date"] == date and d["name"] == "开庭时间" for d in case["deadlines"]):
            return
        if any(_withdrawn(s.get("analysis", {}), date) for s in case.get("court_services", {}).values()):
            return
        raw = str(record["hearing_time"])
        venue = str(record.get("courtroom") or record.get("hearing_place") or "")
        room = ld.notice_fields(venue or raw)["courtroom"] or venue
        case["deadlines"].append(dict(status="open", source="court_online", duty="hearing",
                                      date=date, due=date, time=ld._clock(raw), delivery_key=key,
                                      court=record.get("court", ""), courtroom=room,
                                      who="owner", name="开庭时间", label="出庭", kind="absolute"))
        prepare_hearing(identify_deadlines(case), key)
        store._write(case)


def _retry_readers(store, case, attempted):
    """Read outside the lock and compare against the snapshot before merging."""
    cid = case["case_id"]
    for key, prior in list(case.get("court_services", {}).items()):
        if key in attempted or not prior.get("analysis", {}).get("reader_pending"):
            continue
        paths = prior.get("archived_files") or [prior.get("archived_file")]
        snapshot = case
        analysis = _read(prior, paths, snapshot)
        if analysis.get("unreadable") or analysis.get("reader_pending"):
            continue
        with files.file_lock(store._path(cid)):
            case = store.get(cid)
            current = case.get("court_services", {}).get(key)
            if current != prior or case.get("stage") == "closed" or _context_changed(snapshot, case):
                continue
            current["analysis"] = analysis
            _apply_analysis(case, current)
            store._write(case)
    return case


def _cancellation_notice(service, seen, today):
    change = service.get("analysis", {}).get("cancellation")
    if not change:
        return
    day = change["previous_due"]
    token = "cancel:" + service["key"]
    if token in seen or not day or (not change.get("matched") and day < today.isoformat()):
        return
    seen[token] = True
    return dict(tag="法院文书", summary=f"原定 {day} 的庭审取消了，新的开庭时间会另行通知。")


def _review_token(analysis, case_id, key):
    if analysis.get("side_question") and not analysis.get("appointment_question"):
        return "side:" + case_id
    return "review:" + key


def _service_updates(service, seen, today, case_id):
    if notice := _cancellation_notice(service, seen, today):
        yield notice
    analysis = service.get("analysis", {})
    token = _review_token(analysis, case_id, service["key"])
    if analysis.get("review") and token not in seen:
        seen[token] = True
        yield dict(tag="法院文书", summary=review_message(service))
    token = "alternative:" + service["key"]
    for row in analysis.get("duties", []):
        if row.get("alternative") and token not in seen and row["due"] >= today.isoformat():
            seen[token] = True
            from quiet_messages import _received_duty
            yield dict(tag="法院文书", summary=_received_duty(row) + "。")


def scheduled_notices(store, state, today, dry_run=False):
    from case_watch_updates import hearing_offers
    from performance_duties import receipts
    seen = state.setdefault("court_service_seen", {})
    attempted = state.pop("_read_this_scan", [])
    for case in store.iter_cases():
        if case.get("stage") == "closed":
            continue
        if case.get("_rechecked") and not dry_run:
            with files.file_lock(store._path(case["case_id"])):
                case = store.get(case["case_id"])
                if case.pop("_rechecked", None):
                    store._write(case)
        if not dry_run:
            case = _retry_readers(store, case, attempted)
        for key, service in case.get("court_services", {}).items():
            yield from _service_updates(dict(service, key=key), seen, today, case["case_id"])
        yield from receipts(case, seen, today)
        yield from hearing_offers(case, seen, today)


def record_signed_deliveries_seen(items, *, notify_state_path=None):
    """Persist ad-hoc signed delivery IDs into deadline_notify_state so scheduled scans do not re-alert."""
    keys = []
    for item in items or []:
        if not isinstance(item, dict) or not item.get("ok"):
            continue
        dkey = str(item.get("delivery_key") or item.get("delivery_id") or "").strip()
        if dkey:
            keys.append((dkey, str(item.get("signed_at") or "signed")))
    if not keys:
        return 0
    import deadline_watch as dw
    state_path = Path(notify_state_path) if notify_state_path is not None else dw.default_notify_state_path()
    added = 0
    changed = False
    with files.file_lock(state_path.with_suffix(".watch")):
        state = dw.load_notify_state(state_path)
        seen = state.setdefault("court_service_seen", {})
        intaked = state.setdefault("court_intaked", [])
        for dkey, signed_at in keys:
            if dkey not in seen:
                seen[dkey] = signed_at
                added += 1
                changed = True
            if dkey not in intaked:
                intaked.append(dkey)
                changed = True
        if changed:
            dw.save_notify_state(state_path, state)
    return added


def intake_notifications(court, store, deliveries, state):
    alerts = []
    seen = state.setdefault("court_service_seen", {})
    intaked = state.setdefault("court_intaked", [])
    state["_read_this_scan"] = []
    for d in deliveries:
        if not d.get("is_signed") or not d.get("local_file"):
            continue
        try:
            alert = _intake_delivery(court, store, d, seen, intaked, state["_read_this_scan"])
            if alert:
                alerts.append(alert)
        except Exception:
            d["intake_failed"] = True
    return alerts


def _normalize_docket_token(raw: str) -> str:
    return re.sub(r"[\s()（）〔〕\[\]【】]", "", str(raw or "").strip())


def resolve_or_create_case(store, d):
    import case_state as cs
    cno = str(d.get("case_no") or "").strip()
    if not cno:
        raise ValueError("Missing delivery case")
    norm_cno = _normalize_docket_token(cno)
    if norm_cno:
        for existing in store.iter_cases():
            refs = existing.get("case_refs") or {}
            ref_cno = _normalize_docket_token(str(refs.get("case_no") or ""))
            if ref_cno and ref_cno == norm_cno:
                return existing
            title_txt = _normalize_docket_token(str(existing.get("title") or ""))
            if norm_cno in title_txt:
                return existing
    cid = f"court-{hashlib.sha1(cno.encode()).hexdigest()[:10]}"
    try:
        return store.get(cid)
    except cs.CaseStateError:
        return store.create(
            case_id=cid,
            title=f"{d.get('court') or ''} {cno}".strip(),
            track="judicial",
            stage="awaiting_reply",
            case_refs={"case_no": cno, "court": d.get("court", ""), "source": "court_online"},
        )


def _mask_pii_excerpt(raw: str) -> str:
    compact = re.sub(r"\s+", " ", str(raw or "")).strip()
    if not compact:
        return ""
    # Collapse intra-line-wrap spaces between CJK chars and digits in court PDFs
    compact = re.sub(r"(?<=[\u4e00-\u9fff\d])\s+(?=[\u4e00-\u9fff\d])", "", compact)
    compact = re.sub(r"(?<!\d)\d{17}[\dXx](?!\d)", "[身份证号已脱敏]", compact)
    compact = re.sub(r"(?<!\d)(?:\+?86)?1[3-9]\d{9}(?!\d)", "[手机号已脱敏]", compact)
    compact = re.sub(r"(?:身份证)?住址[:：]?[^，。；\n]{4,60}", "住址[已脱敏]", compact)
    return compact


_PARTY_HEADER_PREFIX_RE = re.compile(
    r"^(?:[\u4e00-\u9fff]{2,24}人民法院\s*)?(?:民事|行政|刑事|执行)?(?:判决书|裁定书|决定书|通知书)?\s*"
    r"(?:[（(]20\d\d[）)][^。；\s]{1,24}号\s*)?"
    r"(?:(?:原告|被告|上诉人|被上诉人|申请人|被申请人|第三人|委托代理人|法定代表人)[^。]{0,140}。)+"
)


def clean_display_filename(arc_path: Path, doc_name: str = "") -> str:
    """Return a clean user-facing filename without internal 12-hex SHA suffixes."""
    ext = arc_path.suffix or ".pdf"
    base = str(doc_name or "").strip()
    if base:
        if base.lower().endswith(ext.lower()):
            base = base[: -len(ext)]
        base = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", base).strip()
        if base:
            return f"{base}{ext}"
    stem = re.sub(r"_[0-9a-f]{12}(?:_\d+)?$", "", arc_path.stem)
    return f"{stem or arc_path.stem}{ext}"


def extract_dispositive_excerpt(text: str, *, max_chars: int = 220) -> str:
    """Extract the core holding/dispositive clause ('裁定如下/判决如下/决定如下') without PII or party headers."""
    clean = _mask_pii_excerpt(text)
    if not clean:
        return ""
    m = re.search(r"(?:依照|根据)[^。]{0,120}?(?:裁定如下|判决如下|决定如下|判令如下)[:：]?\s*(.+)", clean)
    if not m:
        m = re.search(r"(?:裁定如下|判决如下|决定如下|判令如下)[:：]?\s*(.+)", clean)
    if m:
        tail = m.group(0).strip()
        tail = re.split(
            r"如不服本(?:裁定|判决|决定)|本(?:裁定|判决|决定)(?:为终审|一经送达|自送达)|"
            r"审判长|审判员|独任审判员|书记员|法官助理|本件与原本核对无异",
            tail,
        )[0].strip()
        return tail[:max_chars].rstrip("，、。； ")
    m_opinion = re.search(r"本院认为[，,：:]?\s*(.+)", clean)
    if m_opinion:
        tail = re.split(r"审判长|审判员|独任审判员|书记员|法官助理", m_opinion.group(1))[0].strip()
        return tail[:max_chars].rstrip("，、。； ")
    stripped = _PARTY_HEADER_PREFIX_RE.sub("", clean).strip()
    if stripped and not re.match(r"^(?:原告|被告|上诉人|被上诉人|法定代表人|委托代理人)", stripped):
        return stripped[:max_chars].rstrip("，、。； ")
    return ""


_ADVERSE_ORDER_RE = re.compile(
    r"驳回[^。；]{0,36}(?:起诉|诉讼请求|上诉|申请|异议|复议)|不予(?:受理|立案)|按(?:自动)?撤诉处理"
)
_DOCKET_IN_TITLE_RE = re.compile(r"[（(〔\[]20\d\d[）)〕\]][^《》，。；\s]{1,24}号\s*")


def _clean_watch_doc_label(raw_label: str) -> str:
    stripped = _DOCKET_IN_TITLE_RE.sub("", str(raw_label or "")).strip(" _-·")
    stripped = re.sub(r"[A-Za-z0-9_-]{4,}", "", stripped).strip()
    return (stripped or "法院文书")[:32]


def _short_holding_phrase(text: str) -> str:
    if re.search(r"驳回[^。；]{0,20}起诉", text):
        return "（裁定驳回起诉）"
    if re.search(r"不予立案", text):
        return "（裁定不予立案）"
    if re.search(r"不予受理", text):
        return "（裁定不予受理）"
    if re.search(r"驳回[^。；]{0,20}诉讼请求", text):
        return "（驳回诉讼请求）"
    if re.search(r"驳回[^。；]{0,20}上诉", text):
        return "（驳回上诉）"
    if re.search(r"驳回[^。；]{0,20}(?:异议|申请|复议)", text):
        return "（驳回申请或异议）"
    return ""


def plan_post_sign_action(
    *,
    delivery: dict,
    intake_res: dict | None = None,
    text: str = "",
    sign_error: str = "",
) -> dict:
    """Build mandatory closed-loop handling plan after proxy-signing a court delivery.

    Guarantees:
    - Never returns silent/empty action when a document was signed.
    - Escalates to `ask_owner` whenever download/parse fails, deadline is ambiguous,
      or substantive litigation strategy (appeal / retrial / fee / objection) needs owner decision.
    - Emits `watch_line` formatted within `quiet_messages.valid` constraints (<=2 sentences, no raw docket/ASCII).
    """
    court = re.sub(r"[A-Za-z0-9_-]+", "", str(delivery.get("court") or "法院")).strip() or "法院"
    case_no = str(delivery.get("case_no") or "").strip()
    doc_label = str((intake_res or {}).get("doc_label") or delivery.get("doc_name") or "法院电子送达文书").strip()
    watch_doc = _clean_watch_doc_label(doc_label)
    signed_ts = str(delivery.get("signed_at") or delivery.get("served_at") or "").strip()
    svc_date = str((intake_res or {}).get("service_date") or _date(signed_ts) or "").strip()
    case_prefix = f"{court}{case_no}" if case_no and case_no not in doc_label else court

    if sign_error or not intake_res or not intake_res.get("ok"):
        reason = _mask_pii_excerpt(sign_error or "原件下载或归档校验未完成")[:90]
        q = (
            f"已代签收{case_prefix}《{doc_label}》（签收时间 {signed_ts or '刚刚'}），"
            f"但原件拉取或校验异常（{reason}）。法定期限已从签收起算，"
            "请确认让我立即重试拉取原件，或把平台文书 PDF 发我核算期限。"
        )
        wline = f"已代签收{court}《{watch_doc}》，但原件下载未完成且期限已从今日起算。要我马上重新拉取原件算期限，还是你把文书发我？"
        return {
            "mode": "ask_owner",
            "urgent": True,
            "doc_label": doc_label,
            "service_date": svc_date,
            "dispositive_excerpt": "",
            "due_date": "",
            "next_action": f"补拉已签收《{doc_label}》原件并核算法定期限",
            "summary": q,
            "question": q,
            "watch_line": wline,
        }

    analysis = intake_res.get("analysis") or {}
    deadlines = intake_res.get("deadlines") or []
    primary_dl = intake_res.get("deadline") or (deadlines[0] if deadlines else None)
    due_date = str((primary_dl or {}).get("due") or (ld.stored_dates(primary_dl)["date"] if primary_dl else "") or "").strip()
    act_by = str((primary_dl or {}).get("act_by") or "").strip()
    dl_label = str((primary_dl or {}).get("label") or "办理期限").strip()
    norm_text = _mask_pii_excerpt(text)
    excerpt = extract_dispositive_excerpt(norm_text or str(intake_res.get("text_summary") or "")).rstrip("。； ")
    holding_tag = _short_holding_phrase(f"{excerpt}\n{norm_text}")

    if analysis.get("review") or intake_res.get("review_message"):
        rev_msg = str(intake_res.get("review_message") or review_message(intake_res.get("service") or {})).strip()
        body = f"已代签收并归档{case_prefix}《{doc_label}》（签收日 {svc_date or '待确认'}）。"
        if excerpt:
            body += f"文书要点：{excerpt}。"
        q = f"{body}{rev_msg}"
        wline = f"已代签收并归档{court}《{watch_doc}》{holding_tag}，但文书里的办理期限还算不准。能帮我核对原件末尾的期限说明吗？"
        return {
            "mode": "ask_owner",
            "urgent": True,
            "doc_label": doc_label,
            "service_date": svc_date,
            "dispositive_excerpt": excerpt,
            "due_date": due_date,
            "next_action": f"向委托人核实《{doc_label}》期限/起算信息并推进办理",
            "summary": q,
            "question": q,
            "watch_line": wline,
        }

    doc_type = str(intake_res.get("doc_type") or document_type(doc_label))
    duty_kind = str((primary_dl or {}).get("duty") or "")
    is_adverse = bool(_ADVERSE_ORDER_RE.search(f"{excerpt}\n{norm_text}"))
    m_app_court = re.search(r"上诉于([\u4e00-\u9fff]{4,24}人民法院)", norm_text)
    app_court = m_app_court.group(1) if m_app_court else ""

    if doc_type in {"ruling", "judgment", "decision"} or duty_kind in {"appeal", "objection", "review"}:
        if due_date:
            is_appeal = duty_kind == "appeal" or "上诉" in dl_label
            appeal_doc = (
                "《行政上诉状》"
                if "行" in (case_no + doc_label)
                else "《民事上诉状》"
                if "民" in (case_no + doc_label)
                else "《上诉状》"
            )
            if is_adverse:
                app_target = f"向{app_court}" if app_court else ""
                candidate_dirs: list[Path] = []
                ir = intake_res or {}
                for k in ("case_dir", "archive_dir"):
                    raw_d = str(ir.get(k) or "").strip()
                    if raw_d:
                        p = Path(raw_d)
                        candidate_dirs.append(p)
                        if k == "archive_dir":
                            candidate_dirs.append(p.parent)
                for fp in ir.get("archived_files") or []:
                    raw_f = str(fp or "").strip()
                    if raw_f:
                        pf = Path(raw_f)
                        candidate_dirs.extend([pf.parent, pf.parent.parent])
                has_appeal_draft = False
                if is_appeal and candidate_dirs:
                    seen_dirs: set[Path] = set()
                    for cdir_p in candidate_dirs:
                        if cdir_p in seen_dirs or not cdir_p.is_dir():
                            continue
                        seen_dirs.add(cdir_p)
                        if any(
                            (cdir_p / fname).is_file()
                            for fname in ("行政上诉状.pdf", "民事上诉状.pdf", "上诉状.pdf")
                        ):
                            has_appeal_draft = True
                            break
                if is_appeal and has_appeal_draft:
                    rec_line = f"案卷内已有{appeal_doc}定稿（上诉期至 {due_date} 截止），如需我直接{app_target}线上预填提交请告诉我。"
                    w_ask = f"案卷已有{appeal_doc}定稿，如需我直接线上预填提交请告诉我。"
                else:
                    rec_line = (
                        f"如不服可在 {due_date} 前{app_target}提起上诉。要我现在按一审卷宗起草{appeal_doc}并预填至提交前发你确认，还是不上诉？"
                        if is_appeal
                        else f"可在 {due_date} 前提交书面异议或复议材料。要我现在起草文书发你审阅确认吗？"
                    )
                    w_ask = (
                        f"默认建议提起上诉，要我现在起草{appeal_doc}并准备提交材料吗？"
                        if is_appeal
                        else "默认建议在期限内提异议或复议，要我现在起草材料发你审阅吗？"
                    )
            else:
                rec_line = f"{dl_label}至 {due_date} 截止。我拿不准你是否需要就该裁判结果提起上诉，请告诉我是否需要起草上诉文书，还是按当前结论跟进？"
                w_ask = "我拿不准是否需要就该结果提上诉或异议，要起草文书还是按当前结论处理？"
            q = (
                f"已代签收并归档{case_prefix}《{doc_label}》（{svc_date} 签收）。"
                + (f"裁判结果：{excerpt}。" if excerpt else "")
                + rec_line
            )
            wline = f"已代签收并归档{court}《{watch_doc}》{holding_tag}，{dl_label}期至 {due_date} 截止。{w_ask}"
            return {
                "mode": "ask_owner",
                "urgent": True,
                "doc_label": doc_label,
                "service_date": svc_date,
                "dispositive_excerpt": excerpt,
                "due_date": due_date,
                "next_action": f"就《{doc_label}》在 {due_date} 前决定并起草上诉/救济文书",
                "summary": q,
                "question": q,
                "watch_line": wline,
            }
        # Final or non-appealable ruling/judgment without open appeal duty
        q = (
            f"已代签收并归档{case_prefix}《{doc_label}》（签收日 {svc_date}）。"
            + (f"裁判要点：{excerpt}。" if excerpt else "")
            + (
                "本件属终审/送达生效且结果不利，是否需要我评估申请再审或检察监督方案，还是暂按结案归档？"
                if is_adverse
                else "该文书未见上诉期限，请确认是否按当前结论跟进履行/结案，还是需要其他应对动作？"
            )
        )
        wline = (
            f"已代签收并归档{court}生效《{watch_doc}》{holding_tag}。本件不可上诉，需要我评估再审或检察监督方案，还是按结案归档？"
            if is_adverse
            else f"已代签收并归档{court}《{watch_doc}》{holding_tag}。这份文书未写上诉期，要按当前结论跟进履行还是另做应对？"
        )
        return {
            "mode": "ask_owner",
            "urgent": is_adverse,
            "doc_label": doc_label,
            "service_date": svc_date,
            "dispositive_excerpt": excerpt,
            "due_date": "",
            "next_action": f"确认《{doc_label}》生效后处置策略（再审/监督/履行或结案）",
            "summary": q,
            "question": q,
            "watch_line": wline,
        }

    if doc_type == "payment_notice" or duty_kind == "payment":
        q = (
            f"已代签收并归档{case_prefix}《{doc_label}》（签收日 {svc_date}），"
            + (f"{dl_label}至 {due_date} 截止。" if due_date else "")
            + "请告诉我直接缴费，还是让我起草《免交/缓交诉讼费用申请书》提交法院？"
        )
        dl_part = f"，缴费截止 {due_date}" if due_date else ""
        wline = f"已代签收并归档{court}《{watch_doc}》{dl_part}。请告诉我直接交费，还是让我起草《免交诉讼费用申请书》？"
        return {
            "mode": "ask_owner",
            "urgent": True,
            "doc_label": doc_label,
            "service_date": svc_date,
            "dispositive_excerpt": excerpt,
            "due_date": due_date,
            "next_action": f"办理《{doc_label}》诉讼费交纳或司法救助申请（截止 {due_date or '待核'}）",
            "summary": q,
            "question": q,
            "watch_line": wline,
        }

    if due_date:
        from quiet_messages import quoted_source
        dl_desc = "".join(quoted_source(r) + ld.reminder(r) + r.get("alternative", "") for r in deadlines)
        msg = (
            f"已代签收并归档{case_prefix}《{doc_label}》（签收日 {svc_date}）。"
            f"{dl_desc}我已登记期限并着手准备对应材料，有需要特别补充的事实或证据请告诉我。"
        )
        wline = f"已代签收并归档{court}《{watch_doc}》，请留意 {due_date} {dl_label}截止。我已登记期限并准备材料，有要补充的证据请告诉我。"
        return {
            "mode": "act",
            "urgent": True,
            "doc_label": doc_label,
            "service_date": svc_date,
            "dispositive_excerpt": excerpt,
            "due_date": due_date,
            "next_action": f"按《{doc_label}》在 {due_date} 前准备并核对提交材料",
            "summary": msg,
            "question": "",
            "watch_line": wline,
        }

    if any(k in doc_label for k in ("答辩", "证据", "质证", "反诉")):
        msg = (
            f"已代签收并归档{case_prefix}《{doc_label}》（签收日 {svc_date}）。"
            "我将核对对方答辩与证据要点，评估是否起草《书面质证暨补充意见书》。"
        )
        wline = f"已代签收并归档{court}《{watch_doc}》，我会梳理对方答辩与证据并评估起草《书面质证意见书》。"
        return {
            "mode": "act",
            "urgent": False,
            "doc_label": doc_label,
            "service_date": svc_date,
            "dispositive_excerpt": excerpt,
            "due_date": "",
            "next_action": f"审阅已签收《{doc_label}》并评估起草书面质证/补充意见书",
            "summary": msg,
            "question": "",
            "watch_line": wline,
        }

    msg = f"已代签收并归档{case_prefix}《{doc_label}》（签收日 {svc_date}），当前无需单独补交材料，我会继续跟进案件排期与审理进展。"
    wline = f"已代签收并归档{court}《{watch_doc}》，当前无需单独补交材料。"
    return {
        "mode": "noted",
        "urgent": False,
        "doc_label": doc_label,
        "service_date": svc_date,
        "dispositive_excerpt": excerpt,
        "due_date": "",
        "next_action": "",
        "summary": msg,
        "question": "",
        "watch_line": wline,
    }


def persist_post_sign_obligation(
    store,
    case_id: str,
    delivery_key: str,
    plan: dict,
    *,
    create_followup: bool = True,
    followup_source: str = "bot",
    already_notified: bool = False,
) -> dict:
    """Persist next_action on CaseStateStore and durable followup obligation (idempotent per delivery_key)."""
    out = {"next_action_added": False, "followup_number": 0, "followup_status": ""}
    next_act = str(plan.get("next_action") or "").strip()
    due_date = str(plan.get("due_date") or "").strip()
    marker_tag = f"[送达闭环:{str(delivery_key)[:16]}]"

    if case_id and next_act:
        try:
            case = store.get(case_id)
            existing_acts = [
                str(a.get("action") or "")
                for a in (case.get("next_actions") or [])
                if isinstance(a, dict) and a.get("status") != "done"
            ]
            if not any(marker_tag in a or next_act == a for a in existing_acts):
                store.set_next_action(
                    case_id,
                    action=f"{next_act} {marker_tag}",
                    owner="owner" if plan.get("mode") == "ask_owner" else "advisor",
                    due=due_date,
                )
                out["next_action_added"] = True
        except Exception:
            pass

    if not create_followup or plan.get("mode") not in {"ask_owner", "act"}:
        return out

    try:
        import followup_store as fs
        import time as _time

        now = int(_time.time())
        goal_txt = f"{next_act or plan.get('doc_label') or '处理新签收法院文书'} {marker_tag}"[:480]
        step_txt = str(plan.get("summary") or next_act or goal_txt)[:480]
        src = followup_source if followup_source in {"owner", "bot", "continuation"} else "bot"
        with fs.transaction() as data:
            existing = next(
                (
                    r
                    for r in data.get("items", [])
                    if r.get("status") in fs.OPEN and marker_tag in f"{r.get('goal', '')} {r.get('next_step', '')}"
                ),
                None,
            )
            if existing is not None:
                out["followup_number"] = int(existing["number"])
                out["followup_status"] = str(existing["status"])
                return out
            rec = fs.add(
                data,
                kind="work",
                goal=goal_txt,
                next=step_txt,
                at=now + 1800,
                case_id=case_id,
                source=src,
                now=now,
            )
            if already_notified:
                rec["pending_notices"] = []
                rec["announced_revision"] = rec["revision"]
            if plan.get("mode") == "ask_owner" and plan.get("question"):
                fs.change(
                    data,
                    "wait",
                    rec["number"],
                    now,
                    question=str(plan["question"])[:480],
                    told=already_notified,
                )
            out["followup_number"] = int(rec["number"])
            out["followup_status"] = str(rec["status"])
    except Exception:
        pass
    return out


def _intake_delivery(court, store, d, seen, intaked, attempted):
    case = resolve_or_create_case(store, d)
    cid = case["case_id"]
    alert = _intake_one(court, store, d, case, seen, intaked, attempted)
    key = details(d)["key"]
    d["archived_file"] = store.get(cid)["court_services"][key]["archived_file"]
    return alert


def _valid_archive(previous, delivery):
    path = previous.get("archived_file")
    return (path and files.is_file(path) and court_feeds.check_pdf(path)
            and evidence_index.sha256_file(path) == evidence_index.sha256_file(delivery["local_file"]))


def _retain_basis(delivery, previous, legacy):
    if legacy:
        delivery = dict(delivery, legacy_intake=True)
    if previous.get("earliest") and not _date(str(delivery.get("sent_at") or "")):
        delivery = dict(delivery, sent_at=previous["sent_at"])
    if not previous.get("date"):
        return delivery
    source = previous["source"]
    current = details(delivery)
    signs = ("signed_at", "qdsj", "qssj")
    if (not current["date"] or source == "owner" or
            (source not in signs and current["source"] in signs)):
        delivery = dict(delivery, served_at=previous["timestamp"], served_at_source=source)
    return delivery


def _intake_one(court, store, delivery, case, seen, intaked, attempted):
    key = details(delivery)["key"]
    previous = case.get("court_services", {}).get(key, {})
    delivery = _retain_basis(delivery, previous, key in intaked and not previous)
    service = details(delivery)
    marker = service["timestamp"] or "pending"
    if seen.get(key) == marker and previous.get("analysis") and _valid_archive(previous, delivery):
        return None
    attempted.append(key)
    res = court.intake_signed_delivery_file(case_id=case["case_id"], delivery=delivery,
                                           file_path=Path(delivery["local_file"]), state_dir=store.base_dir)
    if not res.get("ok"):
        raise ValueError("Intake failed")
    historical = key in intaked and key not in seen and service["date"]
    seen[key] = marker
    token = _review_token(res.get("analysis", {}), case["case_id"], key)
    if key not in intaked:
        intaked.append(key)
    return _received_notice(res, service, delivery, seen, token, historical)


def _received_notice(res, service, delivery, seen, token, historical):
    if res.get("analysis", {}).get("cancellation") and not res.get("review_message"):
        return _cancellation_notice(res["service"], seen, dt.datetime.now(ld.TZ).date())
    if res.get("review_message"):
        if token in seen:
            return None
        seen[token] = True
        return service_notice(res["review_message"], res, service)
    if historical or not res.get("deadline"):
        return None
    summary = f"我已把{delivery.get('court') or '法院'}的《{res['doc_label']}》归档。"
    if any(row.get("alternative") for row in res["deadlines"]):
        seen["alternative:" + service["key"]] = True
    from quiet_messages import quoted_source
    summary += "".join(quoted_source(row) + ld.reminder(row) + row.get("alternative", "") for row in res["deadlines"])
    return service_notice(summary, res, service)


def service_notice(summary, res, service):
    deadline = res["deadline"] or res.get("provisional_deadline")
    return {"tag": "法院文书", "summary": summary, "title": res["doc_label"], "review_message": res.get("review_message"),
            "service_duties": res.get("deadlines", []),
            "service_deadline": dict(deadline, date=ld.stored_dates(deadline)["date"],
                                     provisional=False) if deadline else None}


def finish_staging(deliveries, directory):
    """Discard only verified, byte-identical staging copies in the watcher's own cache."""
    archives = {}
    for row in deliveries:
        if not row.get("archived_file"):
            continue
        try:
            path = Path(row["archived_file"])
            staged = Path(row["local_file"])
            digest = evidence_index.sha256_file(path)
            if evidence_index.sha256_file(staged) != digest:
                raise ValueError("Court archive differs from staging file")
            if staged.parent == directory and staged != path:
                staged.unlink()
            row["local_file"] = str(path)
            archives[details(row)["key"]] = {"path": str(path), "sha256": digest}
        except Exception:
            row["intake_failed"] = True
    return archives


def sync_rows(snapshot, store, sync):
    failed = False
    for kind in ("cases", "filings"):
        for row in snapshot[kind]:
            try:
                sync({kind: [row]}, store)
            except Exception:
                failed = True
    return failed
