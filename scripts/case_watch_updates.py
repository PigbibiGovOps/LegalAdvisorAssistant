"""Apply the deadline and action changes associated with a new watch event."""
import datetime as dt
import re

import event_dates
import legal_deadlines as ld
from legal_deadlines import stored_dates


def _same_deadline(item, incoming):
    if incoming.get("deadline_id"):
        return item.get("deadline_id") == incoming["deadline_id"]
    # Different nominal dates can share both working dates during a long holiday.
    def original_day(row):
        return row.get("nominal") or stored_dates(row)["date"]

    return (item["name"] == incoming["name"] and original_day(item) == original_day(incoming)
            and all(item.get(k) == incoming.get(k) for k in ("duty", "reference", "amount")))


def update_deadlines_and_action(data, deadline, proposal, should_close, closure_note, stamp, *, automatic=False, event=None):
    closed = []
    for item in data["deadlines"]:
        if not automatic and closure_note and item.get("status") != "done" and should_close(data, item):
            item.update(status="done", closed_at=stamp, note=closure_note)
            closed.append((item["date"], item["name"]))
    event = event or {}
    if event.get("acknowledgement"):
        return closed, 0, False
    add_deadline = _append_duties(data, event, deadline, automatic)
    if automatic:
        return closed, add_deadline, False
    add_action = not any(
        a.get("action") == proposal["action"] and a.get("status") == "open" for a in data["next_actions"]
    )
    if add_action:
        data["next_actions"].append({
            "action": proposal["action"], "owner": proposal["owner"], "due": proposal["due"],
            "status": "open", "created_at": stamp,
        })
    return closed, add_deadline, add_action


def _append_duties(data, event, deadline, automatic):
    if event.get("source") == "womail":
        rows = event.get("verified_duties") or []
    else:
        rows = [deadline] if deadline else []
    count = 0
    for row in rows:
        incoming = dict(row, **stored_dates(row))
        if any(_same_deadline(d, incoming) for d in data["deadlines"]):
            continue
        if automatic:
            incoming["matched_automatically"] = True
        key = event.get("event_key")
        if incoming.get("duty") == "hearing":
            incoming["delivery_key"] = key
        supersede_previous(data, incoming, key)
        data["deadlines"].append(dict(incoming, status="open"))
        count += 1
        if incoming.get("duty") == "hearing":
            prepare_hearing(identify_deadlines(data), key)
    return count


def locked_change(method):
    from functools import wraps
    import trusted_files as files

    @wraps(method)
    def change(store, *args, **kwargs):
        case_id = args[0] if args else kwargs["case_id"]
        with files.file_lock(store._path(case_id)):
            return method(store, *args, **kwargs)
    return change


def identify_deadlines(data):
    """Give legacy rows reproducible identities until the next locked write persists them."""
    from uuid import NAMESPACE_URL, uuid5

    if not data.get("case_id") or not isinstance(data.get("deadlines", []), list):
        return data  # iter_cases reports malformed files individually.
    for index, row in enumerate(data.get("deadlines", [])):
        if isinstance(row, dict) and not row.get("deadline_id"):
            key = (data["case_id"], index, row.get("name"), row.get("date"), row.get("source"))
            row["deadline_id"] = uuid5(NAMESPACE_URL, repr(key)).hex
    return data


def choose_deadline(items, *, deadline_id, index, name, date):
    if deadline_id:
        matches = [d for d in items if d["deadline_id"] == deadline_id]
    elif index != -1:
        return items[index] if 0 <= index < len(items) else None
    else:
        matches = [d for d in items if (name or date) and (not name or d["name"] == name)
                   and (not date or d["date"] == date)]
    return matches[0] if len(matches) == 1 else None


def _pages(entry):
    if entry.get("pages") or entry.get("page"):
        return str(entry.get("pages") or entry["page"])
    try:
        import pymupdf
        import trusted_files
        with trusted_files.open_local(entry["path"]) as fp, pymupdf.open(stream=fp.read(), filetype="pdf") as doc:
            return "1" if len(doc) == 1 else f"1–{len(doc)}"
    except Exception:
        return "待核对"


def _draft(case, row):
    paths = {s.get("archived_file") for s in case.get("court_services", {}).values()
             if s.get("key") == row.get("delivery_key")}
    exhibits = []
    for entry in case.get("evidence", []):
        if entry.get("path") not in paths:
            exhibits.append(dict(label=entry.get("label") or "证据", evidence_id=entry.get("id"),
                                 pages=_pages(entry), purpose=entry.get("purpose", "待核对证明目的")))
    subject = case.get("title") or "本案"
    return dict(issues=[f"{subject}的具体请求和依据是什么？", "哪些关键事实有争议，各由哪份证据支持？",
                        "对方是否已经履行，损失和请求金额如何证明？"],
                evidence=exhibits, objections=["真实性可能受质疑，请备原件和形成记录。",
                                              "对方可能否认关联性，逐项说明证明目的和对应页码。",
                                              "核实取证方式和来源，准备回应合法性质疑。"],
                carry=["有效身份证件", "证据原件", "证据目录和副本（复印件）", "传票或出庭通知"])


def prepare_hearing(case, key):
    for row in case["deadlines"]:
        if row.get("delivery_key") != key or row.get("duty") != "hearing" or row["status"] != "open":
            continue
        due = ld.parse_date(row["due"])
        cal = ld.Calendar.load()
        for _ in range(2):
            due -= dt.timedelta(days=1)
            while not cal.is_working_day(due):
                due -= dt.timedelta(days=1)
        actions = case.setdefault("next_actions", [])
        task = next((a for a in actions if a.get("hearing_id") == row["deadline_id"]), None)
        if not task:
            task = dict(status="open", owner="advisor", hearing_id=row["deadline_id"],
                        created_at=dt.datetime.now(ld.TZ).isoformat())
            actions.append(task)
        if task["status"] == "open":
            task.update(due=due.isoformat(), action="准备庭审争点、证据页码、可能的质证意见和携带清单",
                        draft=_draft(case, row))


def hearing_offers(case, seen, today):
    for task in case.get("next_actions", []):
        key = task.get("hearing_id")
        if not key or task["status"] != "open" or task["due"] > today.isoformat():
            continue
        hearing = next((r for r in case["deadlines"] if r["deadline_id"] == key and r["status"] == "open"), None)
        if not hearing or hearing["due"] <= today.isoformat() or "prep:" + key in seen:
            continue
        seen["prep:" + key] = True
        action = hearing.get("label", "出庭").replace("出庭", "开庭")
        yield dict(tag="庭前准备", summary=f"{hearing['due']} 要{action}，我整理了争点、证据页码、可能的异议和要带的材料，现在发给你看看吗？")


def _previous_duty(row, duty):
    if row.get("duty"):
        return row["duty"] == duty
    pattern = "开庭|出庭|到庭|传票" if duty == "hearing" else "举证|提交证据"
    return bool(re.search(pattern, row.get("name", "")))


def supersede_previous(case, row, key):
    if not row.get("rescheduled"):
        return
    old = row.get("previous_due")
    candidates = [d for d in case["deadlines"] if d["status"] == "open"
                  and _previous_duty(d, row["duty"]) and d.get("delivery_key") != key
                  and d.get("due", d["date"]) != row["due"]]
    if not old and len(candidates) != 1:
        return
    for item in candidates:
        if old and old not in (item.get("due"), item.get("nominal"), item["date"]):
            continue
        item.update(status="superseded", superseded_by=key, previous_date=item["date"])
        _retire_preparation(case, item, key)


def _retire_preparation(case, item, key):
    if not _previous_duty(item, "hearing"):
        return
    for linked in case["deadlines"]:
        if (linked["status"] == "open" and linked.get("start_event") in ("hearing", "庭审", "询问", "听证", "庭前会议", "证据交换")
                and linked.get("start") == item.get("due", item["date"])):
            linked.update(status="superseded", superseded_by=key, previous_date=linked["date"])
    for task in case.get("next_actions", []):
        if task.get("hearing_id") and task["hearing_id"] == item.get("deadline_id") and task["status"] == "open":
            task["status"] = "superseded"


_EVENT = re.compile(r"开庭|庭审|出庭|到庭|听证|询问|证据交换|庭前会议|调解")
_SUBJECT = re.compile(r"举证|提交证据|传票|" + _EVENT.pattern)
_STOP = re.compile(r"取消|延期开庭|延期审理|推迟|中止(?:审理|诉讼)?|暂停(?:审理|开庭)|不开庭|延期")
_RESUMED = re.compile(r"原因.{0,5}消除|恢复(?:审理|诉讼|开庭)|解除(?:中止|暂停)")
_UNCERTAIN = re.compile(r"是否|可能|预计|拟于|拟在|待定|待确认|尚未确定|如需|若需|另行确定")


def _event_name(name):
    if name in ("听证", "询问", "证据交换", "庭前会议", "调解"):
        return "参加" + name
    return "出庭"


def uncertain_appointment(part):
    if not _EVENT.search(part):
        return False
    # A condition attached to the next request does not qualify the appointment.
    context = re.split("[，,](?=如需|若需|如无法|如不能)", part)[0]
    return bool(_UNCERTAIN.search(context))


def historical_appointment(part):
    if not _EVENT.search(part):
        return False
    # Inspect only the clause with this date, not introductory procedural history.
    date = ld.DATE.search(part)
    if not date:
        return False
    left = re.split("[，,]", part[:date.start()])[-1]
    right = re.split("[，,]", part[date.end():])[0]
    if re.search("现定|现于|重新|恢复|解除|另定|改为|改至|延期至", left):
        return False
    return bool(re.search(r"曾于|此前于|已于|曾在|取消(?:了|原定于?)?$", left)
                or re.search(r"(?:已|现|予以)?取消|中止审理|中止诉讼", right))


def hearing_details(row, text):
    row["online"] = bool(re.search("线上|在线|视频|远程|网络", row["quote"]))
    if len(list(ld.DATE.finditer(text))) == 1:
        row["time"] = row["time"] or ld._clock(text)


def appointment_label(part):
    """Distinguish attendance from requests about an event, such as applying for a hearing."""
    if not _EVENT.search(part):
        return ""
    part = part.replace("不开庭", "")
    body = re.sub(r"(?:开庭|庭审|听证|询问|证据交换|庭前会议|调解)(?:通知书?|告知书|申请书?|协议书?|书|员)", "", part)
    if re.search(r"到案|提出听证|申请听证|参加听证人员|(?:反馈|提交|报送|提供).{0,12}名单|调解协议|无需|不必|无须", body):
        return ""
    if uncertain_appointment(body) or historical_appointment(body):
        return ""
    event = _EVENT.search(body)
    if not event:
        return ""
    return _event_name(event[0])


def _revision_context(before, after):
    head = re.split("[。；]", before)
    context = head[-1]
    if len(head) > 1 and re.search("原定|原举证|原开庭|原期限", head[-2]) and not ld.DATE.search(context):
        context = head[-2] + before[-len(context)-1:]
    if old := re.search("原定|原排|原举证|原开庭", context):
        boundary = max(context.rfind(c, 0, old.start()) for c in "，,")
        if boundary >= 0 and ld.DATE.search(context[:boundary]):
            context = context[boundary+1:]
    names = list(_SUBJECT.finditer(context))
    if names:
        return context, names[-1][0]
    if "原定" in context and (match := _SUBJECT.search(re.split("[。；]", after)[0])):
        return context, match[0]
    return context, ""


def revision(text, start):
    """Keep only the replacement time and venue. Never borrow a later, unrelated date."""
    for change in ld._REVISED.finditer(text):
        before, after = text[:change.start()], text[change.end():]
        if not ld.DATE.search(re.split("[，,；。]", after)[0]):
            continue
        context, name = _revision_context(before, after)
        if not name:
            continue
        action = "evidence" if name in ("举证", "提交证据") else "hearing"
        dates = list(ld.DATE.finditer(context))
        old = ld.exact_date(dates[-1], ld.document_year(text, start)) if dates else ""
        revised = before[:-len(context)] + text[change.start():]
        return revised, action, old, _event_name(name) if action == "hearing" else ""
    return text, "", "", ""


def _current_stop(before, after):
    clause = re.split("[。；，,]", before)[-1]
    if re.search("期限|审限|举证|缴费|交费|答辩|鉴定|保全|评估", clause) and not re.search("开庭|庭审|听证|询问|调解|会议|交换|审理", clause):
        return False
    if re.search(r"(?:申请|请求|是否|可以|如需|不予|不准|未|不|拟|拒绝|解除)(?:予以|将|决定)?$", before):
        return False
    if re.search("此前|曾|先前|之前|原已", clause) or _RESUMED.search(after):
        return False
    return not re.match("举证|缴费|证人|鉴定|申请|资格|原因", after)


def _withdrawn_date(before, after, year):
    # A date following a stop belongs to it only when the stop word opens the sentence about it.
    target = re.split("[，,。；]", after)[0]
    if not re.search("原定|原排|原于", target) and not (_EVENT.search(target) and ld.DATE.search(target)):
        target = ""
    context = re.split("[。；]", before)[-1] + target
    if not ld.DATE.search(context) and not target:
        previous = re.split("[。；]", before)[-2:-1]
        if previous and re.search("原定|原排|原安排", previous[0]):
            context = previous[0]
    if not target:
        original = re.search("原定|原排|原安排", context)
        context = context[original.start():] if original else re.split("[，,]", context)[-1]
    dates = [m for m in ld.DATE.finditer(context) if not re.search("落款|发文日期", context[:m.start()][-5:])]
    return ld.exact_date(dates[-1], year) if dates else ""


def _withdraws_hearing(before, after):
    context = re.split("[。；]", before)[-1] + re.split("[。；]", after)[0]
    if re.search(r"询问|听证|调解|证据交换|庭前会议", context):
        return False
    return bool(ld.DATE.search(context) or re.search("原定|原排|改期|另行通知", context))


def cancellation(text, start=None):
    if not _STOP.search(text) or revision(text, start)[1] == "hearing":
        return
    for match in _STOP.finditer(text):
        before, after = text[:match.start()], text[match.end():]
        if match[0] == "不开庭" and not _withdraws_hearing(before, after):
            continue
        if not _current_stop(before, after):
            continue
        if not (_EVENT.search(text) or re.search("传票|中止审理|中止诉讼", text)):
            continue
        day = _withdrawn_date(before, after, ld.document_year(text, start))
        return dict(duty="hearing", rescheduled=True, previous_due=day, due="")


def remaining_schedule(text, change, start):
    """Separate an abandoned appointment from independently dated instructions."""
    year = ld.document_year(text, start)
    kept = []
    for part in re.split("[，,。；]", text):
        dates = [ld.exact_date(m, year) for m in ld.DATE.finditer(part)]
        if change["previous_due"] not in dates and (dates or re.search("提交|上传|补交|提供|递交", part)):
            kept.append(part)
    return "。".join(kept)


def record_change(meta, change):
    replacement = next((r for r in meta["duties"] if r["duty"] == "hearing"), None)
    if replacement:
        replacement.update(rescheduled=True, previous_due=change["previous_due"])
    else:
        meta["cancellation"] = change


def _attached_schedule(meta, text, start):
    """A ruling can carry a separate operative appointment outside its remedy clause."""
    if meta["document"] not in ("裁定", "判决", "调解") or not _EVENT.search(text):
        return
    for row in ld.stated_duties(text, start, allowed=("hearing",)):
        if row.get("start_event") != "absolute" or not appointment_label(row["quote"]):
            continue
        if row["due"] >= str(start or dt.datetime.now(ld.TZ).date()):
            meta["duties"].append(row)


def _source_sentence(sentence, raw):
    for source in re.split("[。；;！]", raw):
        compact = re.sub(r"(?<=\d)\s+(?=\d{1,2}[:：时点])", "T", source)
        if sentence == re.sub(r"\s+", "", compact):
            return source.strip()
    return sentence


def _past_withdrawal(part):
    if uncertain_appointment(part) or re.search(r"(?:未|不|申请|请求|不予)取消", part):
        return False
    return bool(re.search(r"(?:此前|曾|已经|已)?取消(?:了|原定于?|原排)?(?:于)?$", part[:ld.DATE.search(part).start()])
                or re.search(r"原定|原排|曾于", part) and re.search(r"已取消|现取消|取消$", part))


def _appointment_dates(sentence, year):
    # Pair each date with its own instruction, independently of the stop-word filter.
    dates = list(ld.DATE.finditer(sentence))
    left = 0
    for index, match in enumerate(dates):
        right = (ld._clause_end(sentence, match.end(), dates[index + 1].start())
                 if index + 1 < len(dates) else len(sentence))
        part, left = sentence[left:right], right
        body = re.sub(r"调解书|调解协议|调解员|调解通知书?|听证申请|申请听证|不开庭|(?:开庭|询问|听证)通知书?", "", part)
        event = _EVENT.search(body)
        if not event or event_dates.event_fact(body) or re.search("反馈.{0,12}名单|提交.{0,12}名单", body):
            continue
        if re.search("曾于|此前于|已于", body) and not uncertain_appointment(body):
            continue
        if _past_withdrawal(part):
            continue
        yield ld.exact_date(match, year), event[0]


_UNCHANGED = re.compile("(?:开庭|庭审|听证|询问|调解)[^，,。]{0,8}(?:不变|照常|不受影响)")


def check_appointments(meta, text, start, raw):
    """Check the unfiltered source, even when another duty or withdrawal was recorded."""
    today = str(start or dt.datetime.now(ld.TZ).date())
    year = ld.document_year(text, start)
    covered = {meta.get("cancellation", {}).get("previous_due")}
    for row in meta["duties"]:
        if row.get("duty") == "hearing" or row.get("label", "").startswith("到案"):
            covered.update((row["due"], row.get("previous_due")))
    for sentence in re.split("[。；;！]", text):
        if _UNCHANGED.search(sentence):
            sentence = "，".join(p for p in re.split("[，,]", sentence) if ld.DATE.search(p) or not _UNCHANGED.search(p))
        for day, event in _appointment_dates(sentence, year):
            if day < today or day in covered:
                continue
            meta["appointment_question"] = dict(quote=_source_sentence(sentence, raw), event=event, date=day)
            if sentence not in meta["unresolved"]:
                meta["unresolved"].append(sentence)
            return


def apply_cancellation(case, service):
    info = service["analysis"]
    change = info.get("cancellation")
    if not change:
        return
    key = service["key"]
    if not any(d.get("superseded_by") == key for d in case["deadlines"]):
        supersede_previous(case, change, key)
    for item in case["deadlines"]:
        if item.get("superseded_by") == key and _previous_duty(item, "hearing"):
            change.update(matched=True, previous_due=item.get("due") or item["date"])
            break


def open_hearing(case, label=None):
    rows = [d for d in (case or {}).get("deadlines", [])
            if d.get("status") == "open" and _previous_duty(d, "hearing")
            and (not label or d.get("label", "出庭") == label)]
    if len(rows) == 1:
        return rows[0].get("due") or rows[0]["date"]
    return ""


def _count_back(day, count, working):
    if not day or not 0 < count <= 3660:
        return
    cal = ld.Calendar.load()
    nominal = ld.parse_date(day)
    while count:
        nominal -= dt.timedelta(days=1)
        if not working or cal.is_working_day(nominal):
            count -= 1
    act = nominal
    while not cal.is_working_day(act):
        act -= dt.timedelta(days=1)
    result = dict(kind="before_hearing", start=day, start_event="hearing", who="owner",
                  nominal=str(nominal), due=str(nominal), act_by=str(act), basis="按通知从预约日倒推")
    if cal.uncovered_years(act, ld.parse_date(day)):
        result["calendar_warning"] = "放假调休安排还没录全，暂按周末推算，请核对通知。"
    return result


def split_hearing_requests(text):
    """Isolate backward periods before normal forward/service anchors are scanned."""
    span = rf"({ld._DIGITS}{{1,4}})个?(工作日|自然日|日|天)"
    pattern = re.compile(rf"({_EVENT.pattern})(?:开始)?(?:之?前{span}(?:以?内)?|{span}(?:以|之)?前|之?前(?=请|提交|递交|上传|提供|补交|反馈|报送|办理))")
    if not pattern.search(text):
        return text, []
    forward, requests = [], []
    for sentence in re.split("[。；;！]", text):
        for part in re.split(rf"[，,](?=[^，,]{{0,15}}(?:{_EVENT.pattern})(?:开始)?(?:之?前|{ld._DIGITS}))", sentence):
            match = pattern.search(part)
            if not match:
                forward.append(part)
                continue
            if not ld.organ_instruction(part) and not re.search("无需|不必|无须|已于|逾期", part):
                requests.append((part, match))
    return "。".join(forward), requests


def hearing_requests(meta, requests, case):
    from law_source import number
    for part, match in requests:
        label = _event_name(match[1])
        hearings = [r["due"] for r in meta["duties"] if r.get("duty") == "hearing" and r["label"] == label]
        day = hearings[0] if len(hearings) == 1 else "" if hearings else open_hearing(case, label)
        dates = _count_back(day, number(match[2] or match[4] or "1"), (match[3] or match[5]) == "工作日")
        if not dates:
            meta["unresolved"].append(part)
            meta["missing_hearing"] = match[1]
            continue
        action = part[match.end():].lstrip("，,") or part[:match.start()]
        kinds = ld._actions(action, [k for k in ld._ACTIONS if k != "hearing"])
        duty = kinds[0] if kinds else "other"
        from quiet_messages import instruction_label
        label = instruction_label(duty, action, part)
        meta["duties"].append(dict(dates, duty=duty, label=label, quote=part, time=ld._clock(action)))


def save_undated(case, service):
    """Keep additional requests alongside dated duties without borrowing their date."""
    tasks = case.setdefault("next_actions", [])
    key = service["key"]
    pending = service["analysis"].get("undated", [])
    for task in tasks:
        if task.get("delivery_key") == key and task["status"] == "open" and task["action"] not in pending:
            task["status"] = "superseded"
    for text in pending:
        if not any(t.get("delivery_key") == key and t["action"] == text for t in tasks):
            tasks.append(dict(action=text, owner="owner", status="open", due="", delivery_key=key,
                              created_at=dt.datetime.now(ld.TZ).isoformat()))
