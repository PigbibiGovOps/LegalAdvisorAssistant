"""Shared quiet-progress policy for structured watch events and generated text."""
import datetime as dt
import hashlib
import re

import legal_deadlines as ld
import submission_index as receipts

_WAIT = re.compile(r"待办理|待受理|办理中|正在办理|尚未受理|仍未受理|还没受理|仍在等受理|还没办结|仍未办结|等待受理|等待办理|等待处理|待处理|待答复|等待答复")
_OWNER_PERIOD = re.compile(r"(?:\d{1,3}|[一二三四五六七八九十百零两]{1,6})个?(?:工作日|自然日|日|天|月)内"
                           r"(?:申请|提出|提起)?(?:提交|补正|补交|提供|上诉|复查|复核|起诉|行政复议|举证|答辩)")
_ACTION = re.compile(r"不予受理|不再受理|拒绝受理|驳回|退回|补正|补充材料|补交|补齐|请.{0,6}提供|终止办理|不予立案|拒绝办理|已答复|已回复|收到答复|反馈：|已送达|开庭|传票|请于|请在")
_ID = re.compile(r"(?:查询码|信访编号|单号|编号|回执号)?[：: ]*(?:[A-Za-z_-]*\d[A-Za-z0-9_-]{5,}|[A-Fa-f0-9]{24,})")
_PROCEDURAL_NOTICE_RE = re.compile(
    r"予以受理[^。！？\n]{0,36}(?:日|天)内[^。！？\n]{0,18}(?:作出)?(?:书面)?答复|"
    r"您的(?:信访|投诉|举报|反映|诉求)?(?:事项)?已受理[^。！？\n]{0,24}(?:耐心等待|正在办理)|"
    r"(?:告知)?已(?:依法|按规定)?(?:转送|转交|转办|移送)[^。！？\n]{1,48}|"
    r"(?:因情况复杂|经批准)?(?:延长办理期限|延期至|现延期到|需进一步调处)|"
    r"已收悉[，, ]*(?:正在|将)?(?:按规定|依法)?(?:研究|办理|处理)"
)
_SUBSTANTIVE_OUTCOME_GUARD_RE = re.compile(
    r"处理意见书|答复意见书|不予受理|不再受理|拒绝受理|不予直接办理|不予立案|驳回|退回|补正|补充材料|补交|补齐|"
    r"请(?:改向|另行向|自行向)|偷换概念|混同|另填[^。！？\n]{0,16}申请表|"
    r"行政处罚|立案查处|责令改正|罚款|没收|退款|退赔|赔偿|予以公开|不予公开|本机关认为|经核查|经查实|经调查|"
    r"开庭|传票|裁定书|判决书|决定书|调解书|"
    r"请于|请在|请[^。！？\n]{0,10}(?:提交|提供|补正|补交|补齐|寄送|递交|到庭|答辩|举证)|书面答辩|举证|质证|听证"
)


def is_procedural_non_substantive_notice(text: str) -> bool:
    """True when text is purely an acceptance, internal transfer, auto-receipt, or statutory extension notice."""
    s = " ".join(str(text or "").split())
    if not s or _SUBSTANTIVE_OUTCOME_GUARD_RE.search(s) or _OWNER_PERIOD.search(s):
        return False
    return bool(_PROCEDURAL_NOTICE_RE.search(s))


UNCOVERED_CALENDAR_ORGAN_BUFFER_DAYS = 10


def show_deadline(item, horizon):
    if item["days_left"] > horizon:
        return False
    if item.get("who") == "organ" and waiting(item.get("summary", "")):
        threshold = -UNCOVERED_CALENDAR_ORGAN_BUFFER_DAYS if item.get("calendar_warning") else 0
        return item["days_left"] < threshold
    return True


def deadline_subject(item):
    text = item["summary"]
    if item.get("who") in ("owner", "organ") and waiting(text):
        return _WAIT.sub("", text).strip(" ·，：。｜（）") or "这件事的期限"
    return text


def complaint_alerts(snapshot, previous, today=None):
    """Persist the reminder in the same cursor as the verified complaint list."""
    seen = {(row.get("case_no"), row.get("created_at")) for row in (previous or {}).get("cases", [])
            if row.get("acceptance_alerted")}
    alerts = []
    day = today or dt.datetime.now(ld.TZ).date()
    for row in snapshot.get("cases", []):
        cid, start = row.get("case_no"), row.get("created_at")
        if not cid or row.get("kind") != "complaint" or row.get("status") != "待受理":
            continue
        if (cid, start) in seen:
            row["acceptance_alerted"] = True
        elif overdue({"deadline_rule": "market_complaint_accept"}, row["status"], start, day):
            row["acceptance_alerted"] = True
            topic = row.get("enterprise") or "这家企业"
            alerts.append(dict(case_no=cid, subject=topic, tag="投诉受理期限已过", overdue=True,
                               summary=f"对{topic}的投诉已过受理决定期限，请核对有没有收到通知。"))
    return alerts


def verified_events(case):
    return [ev for ev in case.get("events") or [] if isinstance(ev, dict) and not ev.get("matched_automatically")]


def message(lines):
    return "\n".join(line for line in lines if not waiting(line)) or None


def waiting(text):
    return bool(_WAIT.search(text) and not _ACTION.search(text) and not _OWNER_PERIOD.search(text))


def court_sms(row):
    raw = _raw_summary(row)
    if is_non_substantive_court_reminder(raw):
        return False
    text = f"{row.get('tag', '')} {raw}"
    return any(k in text for k in ("12368", "电子送达", "法院", "传票"))


def important(entry):
    text = _raw_summary(entry)
    has_owner_duty = bool(
        entry.get("due_date")
        or (entry.get("deadline") or {}).get("who") == "owner"
        or _OWNER_PERIOD.search(text)
    )
    if entry.get("closure") in ("procedural", "pseudo_closure") and not has_owner_duty:
        return False
    if is_procedural_non_substantive_notice(text) and not court_sms(entry) and not entry.get("overdue") and not has_owner_duty:
        return False
    if entry.get("silent_autonomy") and not court_sms(entry) and not has_owner_duty:
        if entry.get("event_type") in {"petition_update", "consumer12315_update", "petition_blank_closure"} and not _SUBSTANTIVE_OUTCOME_GUARD_RE.search(text):
            return False
    urgent = {"court_delivery", "official_reply", "petition_substantive_reply"}
    if entry.get("event_type") in urgent or entry.get("category") in urgent or entry.get("closure") == "reply":
        return True
    if entry.get("preview") and court_sms(entry):
        return True
    tag = entry.get("tag", "")
    if entry.get("overdue") or entry.get("deadline_hint") or "实质答复" in tag or _ACTION.search(tag):
        return True
    if waiting(text) and (entry.get("deadline") or {}).get("who") != "owner":
        return False
    return bool(entry.get("due_date") or _ACTION.search(text) or _OWNER_PERIOD.search(text))


def routine(row):
    return waiting(_raw_summary(row)) and not important(row)


def status_updates(rows, *, weekly=True):
    for row in rows or []:
        if not routine(row) and (weekly or immediate(row)):
            yield row


def overdue(item, status, submitted, today):
    if not _WAIT.search(status):
        return None
    rule = item.get("deadline_rule")
    if not rule:
        rule = "petition_accept" if "待受理" in status else "petition_decide"
    start = item.get("accepted_at") if rule == "petition_decide" else submitted
    if not start:
        return None
    try:
        deadline = ld.deadline_for(rule, str(start)[:10])
    except (ld.DeadlineError, ValueError):
        return None
    if deadline["who"] != "organ":
        return None
    due_day = dt.date.fromisoformat(deadline["due"])
    buffer_days = UNCOVERED_CALENDAR_ORGAN_BUFFER_DAYS if deadline.get("calendar_warning") else 0
    if (today - due_day).days <= buffer_days:
        return None
    if rule == "petition_accept":
        return "accept15", "信访超15日未受理", "受理告知期限已过，仍未收到通知"
    if rule == "petition_decide":
        return "close60", "信访超60日未办结", "办结期限已过，请核对有没有延期通知"
    return rule, deadline["label"], f"{deadline['label']}已过"


_PUSHPLUS_ENVELOPE = re.compile(
    r"^(?:(?:\d{3,15}|[\u4e00-\u9fff]{1,8})[：:]\s*)?短信转发\s*(?:标题[：:]\s*短信转发\s*)?(?:链接[：:]\s*https?://\S+\s*)?"
    r"|^(?:\d{3,15}[：:]\s*)?(?:标题[：:]\s*短信转发\s*)?(?:链接[：:]\s*https?://\S+\s*)?",
    re.I,
)
_PUSHPLUS_RAW_LINK = re.compile(r"短信转发.*https?://(?:www\.)?pushplus\.plus/shortMessage/", re.I)
_URL_TOKEN = re.compile(r"https?://\S+", re.I)
_RAW_DOCKET = re.compile(r"[（(〔\[]20\d\d[）)〕\]][\u4e00-\u9fff]{1,6}\d{1,5}[\u4e00-\u9fff]{1,4}\d+号")
_UNCLOSED_DOCKET_RE = re.compile(r"[（(〔\[]20\d\d[）)〕\]][\u4e00-\u9fff]{1,6}\d{1,5}[\u4e00-\u9fff]{1,4}\d*$")
_COURT_SOURCE_RE = re.compile(r"人民法院|法院|12368|数字法庭|法院在线服务|司法送达")
_COURT_REMINDER_MARKER_RE = re.compile(r"温馨提醒|友情提示")
_COURT_DELIVERY_ACTION_RE = re.compile(
    r"送达|文书|裁定书?|判决书?|调解书?|决定书?|通知书|传票|开庭|补正|补交|补齐|补充材料|提交|举证|质证|答辩|缴费|交费|缴纳|立案|受理|驳回|执行|听证|签收|领取|查封|冻结|扣划|上诉|复议|起诉|撤诉|撤回|视为放弃|限期|逾期|截止|期限内|\d+\s*[个天日周月]|https?://"
)
_COURT_ACTUAL_DOC_RE = re.compile(r"送达|文书|裁定书?|判决书?|调解书?|决定书?|通知书|传票")
_NESTED_COURT_HDR_RE = re.compile(r"^【[^】]{2,24}人民法院】\s*(?=[\u4e00-\u9fff]{2,20}人民法院)")
_DUP_BRACKET_HDR_RE = re.compile(r"^【([^】]{2,24})】\s*(?=\1)")
_MAIL_REPLY_PREFIX_RE = re.compile(r"^(?:(?:Re|Fwd|回复|转发)\s*[：:]\s*)+", re.I)


def is_non_substantive_court_reminder(text: str) -> bool:
    """True only for court courtesy or clipped '温馨提醒' SMS with no docket, document, duty, deadline, or URL."""
    raw = " ".join(str(text or "").split())
    body = _PUSHPLUS_ENVELOPE.sub("", raw).strip() or raw
    if not body or not _COURT_SOURCE_RE.search(body) or not _COURT_REMINDER_MARKER_RE.search(body):
        return False
    if _RAW_DOCKET.search(body) or _COURT_DELIVERY_ACTION_RE.search(body):
        return False
    return True


def is_truncated_pushplus_sms(entry: dict) -> bool:
    """True for legacy 120-char PushPlus-envelope SMS records clipped mid-sentence or mid-docket."""
    if not isinstance(entry, dict) or entry.get("source") != "sms":
        return False
    raw = " ".join(str(entry.get("raw_summary") or entry.get("summary") or "").split())
    if not _PUSHPLUS_RAW_LINK.search(raw):
        return False
    body = _PUSHPLUS_ENVELOPE.sub("", raw).strip()
    if not body or is_non_substantive_court_reminder(raw):
        return True
    if _UNCLOSED_DOCKET_RE.search(body):
        return True
    if body[-1] in (":", "：", ",", "，", "、", "（", "(", "【", "的", "于", "通", "请", "已"):
        return True
    return False


def clean(text, max_len: int = 52):
    from case_event_matching import _QUERY_CODE_RE
    value = " ".join(str(text or "").split())
    stripped = _PUSHPLUS_ENVELOPE.sub("", value).strip()
    if stripped:
        value = stripped
    value = _URL_TOKEN.sub("", value)
    value = _NESTED_COURT_HDR_RE.sub("", value)
    value = _DUP_BRACKET_HDR_RE.sub("", value)
    value = value.replace("【", "").replace("】", " ")
    value = _MAIL_REPLY_PREFIX_RE.sub("", value).strip()
    value = _RAW_DOCKET.sub("", value)
    value = _QUERY_CODE_RE.sub("", " ".join(value.split()))
    value = _ID.sub("", value).strip(" ·，：:；;。｜|,")
    if value.startswith("（") and value.endswith("）") and value.count("（") == 1 and value.count("）") == 1:
        value = value[1:-1].strip()
    elif value.endswith("）") and value.count("）") > value.count("（"):
        value = value.rstrip("）")
    elif value.startswith("（") and value.count("（") > value.count("）"):
        value = value.lstrip("（")
    return value[:max_len]


_ROUTING_TOPIC_RE = re.compile(r"^(?:请转|转交|转送|请求|要求|关于|反映|投诉|举报|申请|查询|依法|向)")


def subject(entry):
    info = entry.get("own") or entry
    organ, topic = clean(info.get("organ")), clean(info.get("subject"))
    if not topic:
        topic = clean(entry.get("summary"))
    if organ and organ not in topic:
        if topic and _ROUTING_TOPIC_RE.match(topic):
            return f"{organ}（{topic}）"
        return f"{organ}的{topic or '来信'}"
    return topic or organ or "这份通知"


def describe(entry):
    text = entry.get("summary", "")
    if not entry.get("own"):
        return clean(text)
    reason = _ACTION.search(text) or _ACTION.search(entry.get("tag", ""))
    action = reason[0] if reason else "对方有了答复"
    if action in ("补充材料", "补正", "补齐", "补交"):
        action = "对方请你补充材料"
    elif action in ("收到答复", "已答复", "已回复"):
        action = "对方已经答复了"
    elif action in ("请在", "请于", "反馈："):
        action = clean(text)
    elif reason:
        action = "对方" + action
    if "复查期临近" in entry.get("tag", ""):
        action = "请核对收到答复的日期，看看是否需要复查"
    elif entry.get("overdue"):
        action = "已经过了办理期限"
    if period := _OWNER_PERIOD.search(text):
        action = "通知里写了期限，" + clean(text[period.start():])
    elif hint := entry.get("deadline_hint"):
        action += "，期限写的是" + clean(hint)
    if entry.get("due_date"):
        action += "，期限是 " + entry["due_date"]
    return f"关于{subject(entry)}，{action}。"


_TRIAGE_SOURCES = {
    "petition": "网上信访",
    "womail": "邮箱",
    "12315": "消费投诉平台",
    "gd_ysqgk": "政府信息公开平台",
    "sms": "短信",
    "court": "法院平台",
    "court_online": "法院平台",
}


def _triage_event_phrase(entry):
    ev_type = str(entry.get("event_type") or "")
    source = str(entry.get("source") or "")
    text = str(entry.get("summary") or "")
    if ev_type == "email_bounce":
        return "邮件被退回"
    if ev_type == "court_delivery" and (source in {"court", "court_online"} or _COURT_ACTUAL_DOC_RE.search(text)):
        return "有法院送达文书"
    if ev_type == "petition_blank_closure":
        return "显示已办结但未见书面答复"
    action = _ACTION.search(text)
    if action:
        tok = action[0]
        if tok in ("补正", "补充材料", "补交", "补齐"):
            return "要求补充材料"
        if tok in ("不予受理", "不再受理", "拒绝受理", "不予立案", "拒绝办理", "驳回", "退回", "终止办理"):
            return f"收到{tok}通知"
        if tok in ("开庭", "传票"):
            return "发来开庭通知"
    if ev_type == "court_delivery":
        return "有法院通知"
    if ev_type in ("petition_substantive_reply", "official_reply"):
        return "收到答复"
    return "有新通知"


def _triage_deadline_phrase(entry):
    deadline = entry.get("deadline") or {}
    dates = list(dict.fromkeys(filter(None, (entry.get("due_date"), deadline.get("due")))))
    if not dates:
        return "建议核对期限" if entry.get("overdue") else ""
    raw_name = str(deadline.get("name") or "")
    label = re.sub(r"^(?:\d+|[一二三四五六七八九十百零两]+)个?(?:工作日|自然日|日|天|月|年)内", "", raw_name).strip()
    label = re.sub(r"[/｜|·:：]+", "或", label)
    if not label or not re.fullmatch(r"[\u4e00-\u9fff]{2,10}", label):
        label = "办理"
    if len(dates) >= 2:
        return f"{label}建议 {dates[0]} 前、最晚 {dates[1]}"
    return f"{label}截止 {dates[0]}"


def _short_event_date(raw_date):
    m = re.fullmatch(r"20\d{2}-(\d{2})-(\d{2})", str(raw_date or "").strip())
    return f"{int(m.group(1))}月{int(m.group(2))}日" if m else ""


_GIST_WRAPPER_RE = re.compile(
    r"^(?:承办单位|[^，。]{2,24})(?:有了答复|把事项标为已办结，但只写了|发出了程序性告知)[，,：:]\s*"
)
_GIST_TRAILING_RE = re.compile(r"\s*(?:查看评价历史[。.]?)?\s*请看看有无异议.*$")
_GIST_SALUTATION_RE = re.compile(r"^(?:尊敬的)?[\u4e00-\u9fff]{2,4}(?:先生|女士|同志)?\s*[：:]\s*")
_GIST_GREETING_RE = re.compile(r"^(?:您|你)好[！!，,。\s]*")
_GIST_PREAMBLE_MARKER_RE = re.compile(
    r"(?:现(?:将有关情况|就有关情况)?(?:回复|答复|告知|处理意见)如下|回复如下|答复如下|处理意见如下|核查情况如下|调查情况如下)[：:]\s*"
)
_GIST_RECEIPT_SENT_RE = re.compile(
    r"^(?:本机关|我局|我委|我院|我单位|我厅)于?\d{4}年\d{1,2}月\d{1,2}日(?:收到|收悉)(?:您|你)?[^。！？!?]{0,120}[。！？!?]\s*"
)
_GIST_RECEIPT_PREFIX_RE = re.compile(
    r"^(?:本机关|我局|我委|我院|我单位|我厅)于?\d{4}年\d{1,2}月\d{1,2}日(?:收到|收悉)"
)
_GIST_SECTION_NO_RE = re.compile(r"^(?:[一二三四五六七八九十]+[、.．]|[（(][一二三四五六七八九十\d]+[）)]|\d+[.、．])\s*")
_GIST_COURTESY_RE = re.compile(r"^(?:感谢您|特此回复|特此告知|此复|如对本处理意见不服|如不服)")
_GIST_LONG_NUM_RE = re.compile(r"(?:工单号为|案件编号为|编号为|单号为|工单号|编号|单号)?[：:\s]*\d{5,}\s*的?")
_HOTLINE_LABELS = (
    ("12345", "政务热线"),
    ("12315", "消保热线"),
    ("12309", "检察热线"),
    ("12368", "法院热线"),
)


def _triage_gist(entry, raw_name):
    raw = str(entry.get("notice_text") or entry.get("raw_summary") or "").strip()
    if not raw or not clean(entry.get("subject")):
        return ""
    body = " ".join(raw.split())
    body = _GIST_WRAPPER_RE.sub("", body)
    body = _GIST_TRAILING_RE.sub("", body)
    body = _GIST_SALUTATION_RE.sub("", body)
    body = _GIST_GREETING_RE.sub("", body)
    marker = _GIST_PREAMBLE_MARKER_RE.search(body)
    if marker:
        body = body[marker.end() :].strip()
    else:
        body = _GIST_RECEIPT_SENT_RE.sub("", body).strip()
    for code, label in _HOTLINE_LABELS:
        body = body.replace(code, label)
    body = _GIST_LONG_NUM_RE.sub("", body)
    body = clean(body, max_len=240)
    sentences = []
    for part in re.split(r"[。！？!?]+", body):
        s = _GIST_SECTION_NO_RE.sub("", part.strip()).strip(" ·，：:；;｜|（）(),")
        if len(s) >= 6 and not _GIST_COURTESY_RE.match(s) and not _GIST_RECEIPT_PREFIX_RE.match(s):
            sentences.append(s)
    if not sentences:
        return ""
    gist = sentences[0]
    if (
        len(sentences) >= 2
        and len(gist) <= 22
        and (gist.startswith("关于") or gist.endswith(("问题", "事项", "情况", "诉求")))
    ):
        gist = sentences[1]
    if not gist or len(gist) < 6 or gist in raw_name or raw_name in gist:
        return ""
    if len(gist) > 42:
        gist = gist[:41].rstrip(" ·，：:；;、") + "…"
    return gist


def question(entries):
    parts = []
    chosen = entries[:1] if entries and len(subject(entries[0])) >= 16 else entries[:2]
    for entry in chosen:
        src = _TRIAGE_SOURCES.get(str(entry.get("source") or ""), "")
        raw_name = subject(entry).strip("《》")
        date_lbl = _short_event_date(entry.get("event_date"))
        if date_lbl and date_lbl in raw_name:
            date_lbl = ""
        titled = f"《{raw_name}》" if raw_name else "有条通知"
        what = _triage_event_phrase(entry)
        item = f"{date_lbl}{src}{titled}{what}" if what not in raw_name else f"{date_lbl}{src}{titled}"
        dl_note = _triage_deadline_phrase(entry)
        if dl_note:
            item += f"（{dl_note}）"
        if len(chosen) == 1:
            gist = _triage_gist(entry, raw_name)
            if gist:
                cand_item = f"{item}，摘要：{gist}"
                cand_q = cand_item + "，我还没对上是哪件案子，归到哪件或不用管请告诉我？"
                try:
                    import quiet_messages as _qm
                    if _qm.valid(cand_q):
                        item = cand_item
                except Exception:
                    if len(cand_q) <= 170:
                        item = cand_item
        if item not in parts:
            parts.append(item)
    return "、".join(parts) + "，我还没对上是哪件案子，归到哪件或不用管请告诉我？"


def _raw_summary(row):
    return row.get("summary") or row.get("preview") or row.get("subject") or ""


def _show_result(state, source, row):
    return row["matter_reply"] and _new_alert(state, source, row, row["matter_reply"])


def display_alerts(rows, state, source):
    items = receipts.watch_index(preview=True)
    triage = state.get("triage", []) + state.get("retry_case_events", [])
    unmatched = {e.get("raw_summary", e.get("summary")) for e in triage if e.get("source") == source}
    visible = []
    for row in rows:
        if row.get("auto_handled"):
            continue
        if "matter_reply" in row:
            if _show_result(state, source, row):
                visible.append(dict(row, review_message=row["matter_reply"]))
            continue
        summary = _raw_summary(row)
        own = receipts.lookup(items, row)
        entry = dict(row, own=own, summary=summary)
        if source == "womail":
            entry["event_type"] = row.get("category") or "official_reply"
        if silent_digest(entry):
            continue
        if own:
            if not important(entry):
                continue
            description = describe(entry)
            row = dict(row, summary=description, preview=description, subject=description, notify_immediate=True)
        elif source != "womail" and summary in unmatched:
            continue
        if own or entry.get("closure") == "reply":
            if not _new_alert(state, source, entry, summary):
                continue
        visible.append(row)
    return visible


def _new_alert(state, source, row, summary):
    # This state is checkpointed together with the source cursors only after delivery.
    identity = (source, sorted(receipts.codes(row)), row.get("mail_uid"), row.get("tag"),
                row.get("reply_date") or row.get("date") or row.get("received_at"), summary)
    key = hashlib.sha256(repr(identity).encode()).hexdigest()[:24]
    seen = state.setdefault("delivered_alerts", [])
    if key in seen:
        return False
    seen.append(key)
    return True


def immediate(row):
    return row.get("notify_immediate") or important(row)


def silent_digest(row):
    automatic = row.get("tag") in {"晚间未用配额自动投放", "B级自动博弈", "B级自动博弈（空白办结催复）"}
    return (automatic or waiting(_raw_summary(row))) and not important(row)


def context_fields(row):
    return {"raw_summary": _raw_summary(row), "receipt_codes": sorted(receipts.codes(row)), "organ": row.get("organ") or row.get("target_organ", ""),
            "subject": row.get("subject") or row.get("title", ""), "submitted_at": row.get("submitted_at", ""),
            "parties": row.get("parties", ""), "overdue": row.get("overdue", False)}
