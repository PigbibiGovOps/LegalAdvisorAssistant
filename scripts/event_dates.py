"""Resolve periods tied to a named event independently of service of the notice."""
import re


_EVENTS = {
    "庭审": r"开庭|庭审|休庭|闭庭",
    "调解不成": r"调解(?:未成|不成|失败|未果|终止)",
    "鉴定意见送达": r"鉴定(?:意见|报告|结论)书?(?:送达|签收)|(?:收到|签收)鉴定(?:意见|报告|结论)书?",
    "判决生效": r"判决书?(?:生效|发生法律效力)",
    **{key: key for key in ("询问", "听证", "庭前会议", "证据交换", "调解")},
}
_TRIGGER = re.compile("(?:" + "|".join(_EVENTS.values()) + r")(?:结束|完毕|完成|终结)?(?:之日|次日|当日|以后|后|起)")
_FAILED = re.compile(r"调解[^，,。；]{0,20}(?:未成|不成|失败|未果|终止)")


# A letter that hands over an enclosure serves both at the same time.
_ENCLOSED = re.compile(r"现(?:将|向)[^，,。；;]{0,30}(?:送达|发送|寄送|转交|送交)(?:给)?[你您](?:方|单位|公司)?")


def without_enclosure(prefix):
    return _ENCLOSED.sub("", prefix)


def trigger(prefix):
    matches = list(_TRIGGER.finditer(prefix))
    if matches:
        word = matches[-1][0]
        return next(key for key, pattern in _EVENTS.items() if re.match(pattern, word))
    return ""


def other_trigger(prefix):
    """An unrecognised event cannot silently inherit service of this document."""
    if trigger(prefix):
        return True
    tail = re.split(r"[，,。；]", prefix.strip("，,"))[-1]
    if not re.search(r"(?:后|以后|之日起|次日起)(?:的|第)?$", tail):
        return False
    return not re.search(r"送达|签收|收到|接到|收悉|接收|收取|收件", tail)


def event_fact(part):
    return bool(_FAILED.search(part) or re.search(r"(?:开庭|庭审)(?:结束|完毕|终结)(?:时间|日期|于|为)", part))


def _matches(event, part):
    if event == "调解不成":
        return _FAILED.search(part)
    if event == "鉴定意见送达":
        return re.search("鉴定意见|鉴定报告|鉴定结论", part) and re.search("送达|收到|签收", part)
    if event == "判决生效":
        return "判决" in part and re.search("生效|发生法律效力", part)
    return re.search(_EVENTS[event], part) and (not trigger(part) or re.search(r"[日号](?:的)?(?:开庭|庭审|询问|听证)", part))


def event_day(event, text, start):
    import legal_deadlines as ld
    from case_watch_updates import uncertain_appointment
    year = ld.document_year(text, start)
    candidates = set()
    for part in re.split("[，,。；;！]", text):
        if not _matches(event, part) or uncertain_appointment(part):
            continue
        if re.search(r"原定|取消|改期|另行|如未|尚未|延期|日前|之前|以前", part):
            continue
        dates = list(ld.DATE.finditer(part))
        if len(dates) == 1:
            candidates.add(ld.exact_date(dates[0], year))
    return candidates.pop() if len(candidates) == 1 else ""


def period_date(event, period, text, start, case):
    import legal_deadlines as ld
    from case_watch_updates import open_hearing
    day = event_day(event, text, start)
    if not day and not ld.DATE.search(text) and event in ("庭审", "听证", "询问", "庭前会议", "证据交换"):
        day = open_hearing(case, "出庭" if event == "庭审" else "参加" + event)
    if day and (result := ld.stated_date(period, day)):
        return dict(result, start_event=event, basis=f"按文书从{event}次日起算")


def period_prefix(sentence, left, match):
    import legal_deadlines as ld
    prefix = sentence[left:match.start()]
    if match.re is not ld.PERIOD or prefix:
        return prefix
    prior = re.split("[，,、]", sentence[:match.start()])[-1]
    return prior if trigger(prior) else prefix


def period_actions(part, allowed, changed):
    import legal_deadlines as ld
    # Neither a period nor a mention of the triggering event is an appointment.
    event = trigger(part)
    if event:
        part = _TRIGGER.sub("", part)
    choices = [key for key in allowed if key != "hearing"]
    actions = ld._instruction_actions(part, choices, changed)
    if not actions and event:
        return ["other"] if "other" in allowed else None
    return actions
