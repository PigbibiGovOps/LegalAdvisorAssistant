#!/usr/bin/env python3
"""Legal deadline arithmetic in Asia/Shanghai using configured holidays and make-up workdays."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import event_dates
from performance_duties import payment_amount

TZ = ZoneInfo(os.environ.get("LEGAL_TZ", "Asia/Shanghai"))
DEFAULT_CALENDAR = Path(__file__).resolve().parent.parent / "config" / "legal_calendar.json"
# Read dates in the operative text before considering any statutory default.
_DIGITS = r"[〇零一二两三四五六七八九十百\d]"
ABSOLUTE = re.compile(rf"({_DIGITS}{{4}})[年./-]({_DIGITS}{{1,3}})[月./-]({_DIGITS}{{1,3}})[日号]?")
DATE = re.compile(ABSOLUTE.pattern + rf"|(?<!{_DIGITS})({_DIGITS}{{1,3}})月({_DIGITS}{{1,3}})[日号]")
PERIOD = re.compile(rf"(?<!{_DIGITS})({_DIGITS}{{1,4}})个?(工作日|自然日|日|天|月|年)(?:以?内|之内|为期|(?=[，。；]|$))")
_CLOCK = re.compile(rf"(上午|下午|晚上|中午|早上)?({_DIGITS}{{1,3}})(?:[:：]({_DIGITS}{{2}})|[时点](半|{_DIGITS}{{1,3}}分?)?)")
_ACTIONS = {
    "payment": r"缴费|交费|预[交缴]|补缴|缴纳|交纳|诉讼费|案件受理费|缴款|(?:付清|支付|补交|交清|缴清)(?:所欠)?(?:欠租|租金|房租)",
    "correction": r"补正|补交(?!诉讼费|案件受理费|费用)|补齐|补充(?:提交)?材料|更正材料",
    "evidence": r"举证|(?:提交|上传|提供|递交)(?:书面|新|补充)?证据|交换证据",
    "defence": r"答辩|应诉",
    "hearing": r"开庭|传票|到庭|出庭|庭审",
    "objection": r"提出.{0,6}异议|执行异议|有异议(?![^。；]*(?:复[核议查]|诉)).{0,50}?(?:书面|提出|提交)",
    "review": r"申请复[议查核]|提[交出](?:书面)?复[议查核]申请|请求[^，。；]{0,20}复[查核]|向.{0,18}(?<!行政)复议",
    "appeal": r"提起上诉|递交上诉状|提交上诉状|上诉",
    "suit": r"起诉|提起.{0,4}诉讼",
    "other": r"反馈|退费|退款|发还|执行款|提交|递交|签收|领取|质证|听证|报到|办理|申报|报送|提供|携带|到场|到案|上传|(?:确认|核实)[^，。；]{0,6}?事实|提出(?:书面)?申诉|返还房屋|交还钥匙|报告财产|回复|申请撤销|申请行政复议",
}
LABELS = dict(payment="缴费", correction="补正材料", evidence="提交证据", defence="提交答辩状",
              hearing="出庭", objection="提出异议", review="申请复议", appeal="上诉", suit="起诉")
_SERVICE = re.compile(r"送达|签收|收到|接到|收悉|接收|收取|收件")
_OTHER_START = re.compile(r"生效|作出|发出|寄出|公告|刊登|发布|(?:立案|受理)(?:之日|后|起|当日)|履行期|开庭前|知道|知悉|届满")


def document_year(text, start):
    explicit = written_date(text) or next((exact_date(m) for m in ABSOLUTE.finditer(text)), "")
    return (explicit or _field(r"(?<!\d)(20\d{2})年", text) or str(start or ""))[:4]


def exact_date(match, year=""):
    from law_source import number
    try:
        parts = match.groups()[:3] if match[1] else (year, match[4], match[5])
        return dt.date(*map(number, parts)).isoformat() if parts[0] else ""
    except ValueError:
        return ""


def _clock(text):
    from law_source import number
    m = _CLOCK.search(text)
    if not m:
        return ""
    hour = number(m[2])
    minutes = m[3] or m[4] or "0"
    minute = 30 if minutes == "半" else number(minutes.rstrip("分"))
    if (m[1] in ("下午", "晚上") and hour < 12) or (m[1] == "中午" and 1 <= hour <= 4):
        hour += 12
    return f"{hour:02}:{minute:02}" if hour < 24 and minute < 60 else ""


def _field(pattern, text):
    match = re.search(pattern, text)
    return match[1] if match else ""


def notice_fields(text):
    payment_ref = _field(r"(?:缴[款费]码|缴[款费](?:通知书)?(?:编号|单号|号)|支付码|参考号)[:：为]?([\w-]+)", text)
    return dict(court=_field(r"(?:^|[，。；：:\n]|到|在|于|至)(?:地点[:：]?)?([^\d，。；：:\n向到在于至]{1,25}?法院)", text),
                courtroom=_field(r"((?:第?[一二三四五六七八九十百零\d]+号?|互联网|在线|网络|大)法庭|第?[一二三四五六七八九十百零\d]+号?审判庭|[A-Z]?\d+室)", text),
                reference=payment_ref or _field(r"(?:案号|编号)[:：为]?([^，。；、]{1,40})", text),
                address=_field(r"(?:地址|住址|地点|寄至|送至)[:：为]?([^。；]{1,70})", text))


def incoming_label(text):
    for token, label in (("退费", "办理退费"), ("退款", "办理退款"), ("执行款", "领取执行款"), ("发还", "办理款项领取")):
        if token in text:
            return label
    collecting = "领取" in text and re.search("诉讼费|受理费|缴费|费款|案款|款项", text)
    return "领取款项" if collecting else ""


def _actions(text, allowed):
    text = re.sub(r"(?:缴费|举证|应诉|出庭|补正|开庭|答辩)通知书?", "", text)
    text = re.split(r"逾期|否则|如未|但未|无需|无须|不必", text)[0]
    text = re.sub(r"起诉状副本|起诉书副本|起诉材料|提交的(?:民事|行政)?起诉状|(?:自|经)?签收(?:后|本|之日)|上诉人|上诉(?:案件)?(?:受理费|诉讼费|费)|撤回上诉|上诉状副本|如不服本(?:判决|裁定)", "", text)
    if "other" in allowed and incoming_label(text):
        return ["other"]
    matches = []
    for key in allowed:
        if key == "other" and matches:
            continue
        match = re.search(_ACTIONS[key], text)
        if match and not any(a <= match.start() < b for a, b, _ in matches):
            matches.append((match.start(), match.end(), key))
    return [key for _, _, key in sorted(matches)]


_WEEK = re.compile(r"(?:本|这|下下?|今)?(?:周|星期|礼拜)[一二三四五六日天]|(?:本|这|下)?月底|后天|明天|今天")


def weekday_date(word, start):
    if not start:
        return ""
    day = parse_date(start)
    if word.endswith("月底"):
        return str(add_months(day.replace(day=1), 2 if word.startswith("下") else 1) - dt.timedelta(days=1))
    if word in ("后天", "明天", "今天"):
        return str(add_natural_days(day, {"后天": 2, "明天": 1, "今天": 0}[word]))
    offset = "一二三四五六日".index(word[-1].replace("天", "日")) - day.weekday()
    weeks = word.count("下")
    if offset < 0 and word.startswith(("周", "星期", "礼拜")):
        weeks = 1
    return str(add_natural_days(day, 7 * weeks + offset))


def _anchors(text, *, summons=False):
    yield from _WEEK.finditer(text)
    dates = list(DATE.finditer(text))
    signature = written_date(text) if _WEEK.search(text) else ""
    for match in dates:
        if signature and match[1] and exact_date(match) == signature:
            continue
        before, after = text[:match.start()], text[match.end():]
        if re.match(r"(?:已|正式)?(?:收到|签收|送达|生效|发出|作出|起算)", after):
            continue
        if re.search(r"(?:送达|签收|收到|收件|立案|发出|落款|发文|签发|成文|作出)(?:日期|时间)?[:：为]?$", before):
            continue
        if not (summons and re.match("日期[:：]", text)) and not re.search(r"前|上午|下午|中午|下班|领取|开庭|听证|询问|庭前会议|证据交换|调解|到庭|出庭|应到|传票|庭审|截止|截至|期限|限至|延长.{0,15}至|最迟|请(?:你|您)?(?:于|在)|定于|不得迟于|时间|之前|以前|为止|变更为|改为|改至|调整为|延长至|缓交至|缓缴至|延期至|推迟至|缴费日期|交费日期", before[-20:] + after[:18]):
            continue
        yield match
    for match in PERIOD.finditer(text):
        if not any(d.start() <= match.start() < d.end() for d in dates):
            yield match


def _relative(match, start, prefix, reconsideration):
    from law_source import number
    prefix = event_dates.without_enclosure(prefix)
    if not start or event_dates.other_trigger(prefix) or _OTHER_START.search(prefix) or re.search("起诉[状书]副本|另行通知|上诉状副本|鉴定意见|受领|解封|裁定执行完毕", prefix):
        return None
    if re.search("之日起|之次日起|次日起", prefix) and not _SERVICE.search(prefix):
        return None
    count = number(match[1])
    if not 0 < count <= 3660:
        return None
    kind = {"月": "months", "年": "years", "工作日": "working"}.get(match[2], "natural")
    try:
        result = custom_deadline(start, count, kind, reconsideration=reconsideration and match[2] in ("日", "天"))
    except (ValueError, OverflowError, DeadlineError):
        return None
    if result["kind"] != "working" or not reconsideration or match[2] == "工作日":
        result["basis"] = "按文书明示的期限计算"
    result["start_event"] = "service"
    return result


def stated_date(match, start, prefix="", *, reconsideration=False, year=""):
    if match.re is PERIOD:
        return _relative(match, start, prefix, reconsideration)
    date = weekday_date(match[0], start) if match.re is _WEEK else exact_date(match, year)
    if date:
        return dict(kind="absolute", nominal=date, act_by=date, due=date, who="owner",
                    basis="文书明确指定日期", start_event="absolute")


def _clause_end(sentence, end, limit):
    between = sentence[end:limit]
    condition = re.search(r"[，,](?=(?:如需|如无法|如不能|若需|若无法|如选择))", between)
    if condition:
        return end + condition.end()
    cut = max(between.rfind(c) for c in "，,、")
    return end + cut + 1 if cut >= 0 else limit


_ORGAN = re.compile(r"(?:本院|本委|本局|我局|我委|本机关|本单位|本中心|本所|本处|管理中心|经办机构|本部门|我院|承办单位|复议机关|被申请人|该局)"
                     r"(?:已|将|应当|应|拟|须|决定|自|在|于|依法)|(?:作出|做出)(?:行政复议)?决定|审查终结|办结|延长办理期限")
_OWNER = re.compile(r"你|您|当事人|(?<!被)申请人|原告|被告|信访人|请(?:于|在|自)|应当|务必|有权")


def organ_instruction(part):
    # Keep the actor next to the instruction, not the person mentioned in a salutation.
    if re.search(r"(?:准许|同意|批准|准予)?(?:被告|被申请人|对方)[^。；，,]{0,20}(?:延长|延期)|(?:延长|延期)(?:被告|被申请人|对方)", part):
        return True
    clause = re.split(r"[，,：:]", part)[-1]
    if re.search(r"(?:你|您|请|(?<!被)申请人|当事人|原告|被告)(?:方|单位)?(?:可|应|须|务必|在|自|于|有权)", clause):
        return False
    return bool(_ORGAN.search(part) and not re.search("如不服|可[以在自于]|请[你您于在自]|限你", part))


def _eligible_actions(part, prefix, match, allowed, changed):
    import case_watch_updates as updates
    if re.search("无需|无须|不必|免予", part) or (match.re is DATE and event_dates.event_fact(part)):
        return
    if match.re is DATE and (updates.uncertain_appointment(part) or updates.historical_appointment(part)):
        return
    moved = changed not in ("", "hearing") and _REVISED.search(part)
    if match.re is DATE and "hearing" in allowed and not moved and updates.appointment_label(part):
        return ["hearing"]
    if re.search(r"已经|已于|逾期|超过|已满|本院将|我局将|本机关将|开庭前|庭前", re.split("[，,](?=请)", prefix)[-1]) or organ_instruction(part):
        return
    choose = event_dates.period_actions if match.re is PERIOD else _instruction_actions
    return choose(part, allowed, changed)


def _instructions(text, allowed, changed=""):
    summons = bool(re.search("传票|开庭通知|出庭通知", text))
    for sentence in re.split(r"[。；;！\n]", text):
        anchors = sorted(_anchors(sentence, summons=summons), key=lambda m: m.start())
        left = 0
        for i, match in enumerate(anchors):
            right = (_clause_end(sentence, match.end(), anchors[i + 1].start())
                     if i + 1 < len(anchors) else len(sentence))
            part = sentence[left:right].strip("，,、")
            prefix = event_dates.period_prefix(sentence, left, match)
            left = right
            actions = _eligible_actions(part, prefix, match, allowed, changed)
            if actions is None:
                continue
            if not actions:
                if re.search("支付|履行|交付|返还|承担|送交|付款|答复|处理|回复|判决如下|裁定如下|对方", part):
                    continue
                actions = [key for key in allowed if key != "other" and re.search(_ACTIONS[key], text)]
                if len(actions) != 1 or (match.re is PERIOD and "hearing" in actions):
                    continue
            yield part, prefix, match, actions


_COPY = r"(?:起诉[状书]|上诉状)副本"
_ENCLOSED = re.compile(
    rf"(?<![未不无没])(?:现(?:向你方?|将|随文|一并)?(?:发送|送达|附送|附上|随附)|随(?:本通知书?|文)(?:一并)?(?:附送|发送|寄送|附上|送达)|随附)"
    rf"(?:给你方?|如下材料[:：]?|一份)?({_COPY})|({_COPY})随(?:本通知书?|文)一并送达|"
    rf"(?:现|随文|一并)(?:将|把)?({_COPY})(?:一份)?(?:送达|寄送|发送|附送)")
_REVISED = re.compile(r"(?:现(?:决定|将)?|改期)?(?:变更|更改|调整|改期|改|延期|延长|推迟)(?:至|为|到)|另定于|重新定于")


def _instruction_actions(part, allowed, changed):
    if changed in allowed and _REVISED.search(part):
        return [changed]
    actions = _actions(part, allowed)
    if "defence" in actions and re.search(_COPY, part):
        return ["defence"]
    if "payment" in actions and "appeal" in actions and not re.search("内[^。；]{0,30}(?:提起上诉|[交递]上诉状)", part):
        actions.remove("appeal")
    return actions


def written_date(text):
    for match in ABSOLUTE.finditer(text):
        if re.search(r"(?:落款|发文|签发|成文|通知日期)(?:日期)?[：:]?$", text[:match.start()]):
            return exact_date(match)
        if not match.start() and re.match("通知|[。；，]|请|开具", text[match.end():]):
            return exact_date(match)
        if re.fullmatch(r"。?", text[match.end():]) and not re.search(r"于|截至|截止|至|定为|时间|前往", text[max(0, match.start()-2):match.start()]):
            return exact_date(match)
    return ""


def is_admin_reconsideration_context(text: str, clause: str = "") -> bool:
    """Distinguish Administrative Reconsideration Law Art. 88 (working days) from court judicial review (natural days)."""
    local = str(clause or "")
    if re.search(r"向(?:上一级)?(?:人民)?法院[^。；]{0,16}复议|向本院[^。；]{0,16}复议", local):
        return False
    head = str(text or "")[:250]
    if re.search(r"人民法院\s*(?:民事|执行|行政|赔偿)?(?:裁定书|决定书|通知书)", head[:120]) and not re.search(
        r"行政复议决定书|复议机关", head
    ):
        return False
    if re.search(r"向(?:上一级)?(?:人民)?法院[^。；]{0,16}复议|向本院[^。；]{0,16}复议", head) and not re.search(
        r"行政复议|复议机关", local or head
    ):
        return False
    return bool(
        re.search(
            r"行政复议[^。；]{0,16}(?:通知|告知|决定书|答复书|申请)|复议机关|行政复议期间",
            head,
        )
        or (
            re.search(r"复议申请(?:书|材料)|复议期间", head)
            and not re.search(r"法院|本院|(?:民事|执行|行政|保全)裁定|执行异议|罚款决定|拘留决定", f"{head} {local}")
        )
    )


def instruction_date(match, start, prefix, text, action, case=None):
    if match.re is PERIOD and (event := event_dates.trigger(prefix)):
        return event_dates.period_date(event, match, text, start, case)
    if match.re is _WEEK:
        return stated_date(match, written_date(text) or start)
    if action == "defence":
        for enclosure in _ENCLOSED.finditer(text):
            prefix = prefix.replace(next(filter(None, enclosure.groups())), "")
    inside = action not in ("suit", "appeal") and is_admin_reconsideration_context(text, prefix + match.group(0))
    return stated_date(match, start, prefix, reconsideration=inside, year=document_year(text, start))


def _fill_details(row, text, mail):
    if row["label"].startswith("领取") and (choice := re.search(r"(?:或者?|亦可|也可)([^。；]{0,20}电子送达)", row["quote"])):
        row["alternative"] = "也可以回复同意电子送达。" if "回复" in choice[1] else "也可以选择电子送达。"
    if row["duty"] == "payment":
        amount = payment_amount(row["quote"]) or ("" if incoming_label(text) else payment_amount(text))
        row.update(amount=amount, payment_evidence=None, relief_evidence=None)
    if row["duty"] == "hearing":
        from case_watch_updates import hearing_details
        hearing_details(row, text)
    if mail:
        row.update(name=row["quote"], source="mail_original", **stored_dates(row))


def stated_duties(text, start, *, allowed=None, mail=False, unresolved=None, case=None):
    """Each entry carries the instruction that justified it, even when two share a day."""
    from case_watch_updates import revision
    from quiet_messages import instruction_label
    allowed, original = allowed or tuple(_ACTIONS), text
    text, changed, old, appointment = revision(text, start)
    fields = notice_fields(text)
    if changed and not fields["court"]:
        fields["court"] = notice_fields(original)["court"]
    rows = []
    for part, prefix, match, actions in _instructions(text, allowed, changed):
        for action in actions:
            result = instruction_date(match, start, prefix, original, action, case)
            if not result:
                if unresolved is not None and part not in unresolved:
                    unresolved.append(part)
                continue
            row = dict(result, **fields, duty=action, label=instruction_label(action, part, original), quote=part, time=_clock(part))
            if action == changed and _REVISED.search(part):
                row.update(rescheduled=True, previous_due=old)
                if appointment:
                    row["label"] = appointment
            _fill_details(row, text, mail)
            if row not in rows:
                rows.append(row)
    return rows


def _rule(label, days, basis, kind="natural", who="owner"):
    return dict(label=label, days=days, basis=basis, kind=kind, who=who)


RULES = {
    "civil_appeal": _rule("民事判决上诉期", 15, "《民事诉讼法》第171条"),
    "ruling_appeal": _rule("裁定上诉期", 10, "《民事诉讼法》第171条、《行政诉讼法》第85条"),
    "civil_retrial": _rule("民事再审申请期", 6, "《民事诉讼法》第216条", "months"),
    "admin_retrial": _rule("行政再审申请期", 6, "《最高人民法院关于适用〈行政诉讼法〉的解释》第110条", "months"),
    "execution_application": _rule("申请执行时效", 2, "《民事诉讼法》第250条", "years"),
    "defence": _rule("民事答辩期", 15, "《民事诉讼法》第128条"),
    "preservation_to_suit": _rule("诉前保全后起诉或申请仲裁期限", 30, "《民事诉讼法》第104条"),
    "supplement_notice": _rule("补正或交费期限", 7, "以通知指定期限为准，按《民事诉讼法》第85条计算"),
    "reconsideration_to_litigation": _rule("行政复议决定后起诉期", 15, "《行政诉讼法》第45条"),
    "admin_reconsideration": _rule("行政复议申请期", 60, "《行政复议法》第20条"),
    "reconsideration_decision": _rule("行政复议决定期限", 60, "《行政复议法》第62条", who="organ"),
    "reconsideration_simplified": _rule("简易程序复议决定期限", 30, "《行政复议法》第62条", who="organ"),
    "reconsideration_extension": _rule("经批准的复议延长期限上限", 30, "《行政复议法》第62条", who="organ"),
    "admin_litigation": _rule("行政诉讼直接起诉期", 6, "《行政诉讼法》第46条", "months"),
    "organ_performance": _rule("行政机关履职期限", 2, "《行政诉讼法》第47条", "months", "organ"),
    "failure_to_act": _rule("不履行法定职责起诉期", 6, "《行政诉讼法》第47条、《最高人民法院关于适用〈行政诉讼法〉的解释》第66条", "months"),
    "state_compensation": _rule("单独请求国家赔偿时效", 2, "《国家赔偿法》第39条", "years"),
    "general_limitation": _rule("普通诉讼时效", 3, "《民法典》第188条、第195条", "years"),
    "labor_arbitration": _rule("劳动仲裁申请时效", 1, "《劳动争议调解仲裁法》第27条", "years"),
    "labor_award_suit": _rule("劳动仲裁非终局裁决起诉期", 15, "《劳动争议调解仲裁法》第50条"),
    "work_injury": _rule("职工申请工伤认定期限", 1, "《工伤保险条例》第17条", "years"),
    "market_complaint_accept": _rule("市场监管投诉受理决定期限", 7, "《市场监督管理投诉举报处理暂行办法》第14条", "working", "organ"),
    "info_disclosure": _rule("政府信息公开答复期", 20, "《政府信息公开条例》第33条", "working", "organ"),
    "info_disclosure_extend": _rule("政府信息公开延长答复期", 20, "《政府信息公开条例》第33条", "working", "organ"),
    "petition_accept": _rule("信访受理告知期", 15, "《信访工作条例》第23条", who="organ"),
    "petition_decide": _rule("信访办结期", 60, "《信访工作条例》第34条", who="organ"),
    "petition_extend": _rule("信访延期上限", 30, "《信访工作条例》第34条", who="organ"),
    "petition_review": _rule("信访复查申请期", 30, "《信访工作条例》第35条"),
    "petition_recheck": _rule("信访复核申请期", 30, "《信访工作条例》第36条"),
    "petition_review_reply": _rule("信访复查答复期", 30, "《信访工作条例》第35条", who="organ"),
    "petition_recheck_reply": _rule("信访复核答复期", 30, "《信访工作条例》第36条", who="organ"),
    "procuratorate_receipt": _rule("检察机关程序性回复期", 7, "《人民检察院信访工作规定》第19条（7个工作日程序性回复）", "working", "organ"),
    "procuratorate_reply": _rule("检察机关办理过程或结果答复期", 3, "最高检群众来信件件有回复承诺，参照《民法典》第201、203条计期", "months", "organ"),
}


class DeadlineError(RuntimeError):
    """Raised when a date, rule, or calendar is invalid."""


_CALENDAR_CACHE: dict[tuple[str, int, int], "Calendar"] = {}


@dataclass(frozen=True)
class Calendar:
    holidays: frozenset[dt.date] = frozenset()
    makeup_workdays: frozenset[dt.date] = frozenset()
    covered_years: frozenset[int] = frozenset()

    @classmethod
    def load(cls, path: Path | str | None = None) -> "Calendar":
        p = Path(path) if path else DEFAULT_CALENDAR
        try:
            st = p.stat()
        except OSError:
            return cls()
        if not os.path.isfile(p):
            return cls()
        cache_key = (str(p), st.st_mtime_ns, st.st_size)
        cached = _CALENDAR_CACHE.get(cache_key)
        if cached is not None:
            return cached
        holidays: set[dt.date] = set()
        makeup: set[dt.date] = set()
        years: set[int] = set()
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            raise DeadlineError(f"无法读取法定日历：{p}") from exc
        for raw_y in data.get("covered_years") or []:
            try:
                years.add(int(raw_y))
            except (TypeError, ValueError):
                continue
        if not years and data.get("year") is not None:
            try:
                years.add(int(data["year"]))
            except (TypeError, ValueError):
                pass
        for raw in data.get("holidays") or []:
            try:
                d = dt.date.fromisoformat(str(raw))
                holidays.add(d)
                years.add(d.year)
            except ValueError:
                continue
        for raw in data.get("makeup_workdays") or []:
            try:
                d = dt.date.fromisoformat(str(raw))
                makeup.add(d)
                years.add(d.year)
            except ValueError:
                continue
        cal = cls(
            holidays=frozenset(holidays),
            makeup_workdays=frozenset(makeup),
            covered_years=frozenset(years),
        )
        if len(_CALENDAR_CACHE) > 32:
            _CALENDAR_CACHE.clear()
        _CALENDAR_CACHE[cache_key] = cal
        return cal

    def uncovered_years(self, start: dt.date, end: dt.date) -> list[int]:
        lo, hi = min(start.year, end.year), max(start.year, end.year)
        return [y for y in range(lo, hi + 1) if y not in self.covered_years]

    def is_working_day(self, day: dt.date) -> bool:
        if day in self.makeup_workdays:
            return True
        if day in self.holidays:
            return False
        return day.weekday() < 5


def parse_date(value: str) -> dt.date:
    try:
        return dt.date.fromisoformat(str(value).strip())
    except ValueError as exc:
        raise DeadlineError(f"日期格式必须是 YYYY-MM-DD：{value!r}") from exc


def add_natural_days(start: dt.date, days: int) -> dt.date:
    return start + dt.timedelta(days=int(days))


def add_months(start: dt.date, months: int) -> dt.date:
    month_index = start.year * 12 + (start.month - 1) + int(months)
    year, month0 = divmod(month_index, 12)
    month = month0 + 1
    # Clamp to the last day of the target month.
    if month == 12:
        next_month = dt.date(year + 1, 1, 1)
    else:
        next_month = dt.date(year, month + 1, 1)
    last_day = (next_month - dt.timedelta(days=1)).day
    return dt.date(year, month, min(start.day, last_day))


def add_working_days(start: dt.date, days: int, calendar: Calendar | None = None) -> dt.date:
    cal = calendar or Calendar.load()
    remaining = int(days)
    current = start
    # Counting starts from the next day; if start itself is a working day it is
    # not counted as one of the days.
    while remaining > 0:
        current += dt.timedelta(days=1)
        if cal.is_working_day(current):
            remaining -= 1
    return current


def _period(rule, start, spec, cal):
    day = parse_date(start) if isinstance(start, str) else start
    kind, count = spec["kind"], spec["days"]
    if count <= 0 or spec["who"] not in ("owner", "organ"):
        raise DeadlineError("请核对期限和办理人。")
    if kind == "natural":
        nominal = add_natural_days(day, count)
    elif kind == "working":
        nominal = add_working_days(day, count, cal)
    elif kind in ("months", "years"):
        nominal = add_months(day, count * (12 if kind == "years" else 1))
    else:
        raise DeadlineError(f"未知期限类型：{kind}")
    due = act = nominal
    while not cal.is_working_day(due):
        due += dt.timedelta(days=1)
    while not cal.is_working_day(act):
        act -= dt.timedelta(days=1)
    out = dict(spec, rule=rule, start=day.isoformat(), nominal=nominal.isoformat(),
               due=due.isoformat(), act_by=act.isoformat())
    out["days_left"] = (parse_date(stored_dates(out)["date"]) - dt.datetime.now(TZ).date()).days
    missing = cal.uncovered_years(min(day, act) if spec["kind"] == "working" else act, due)
    if missing:
        years = "、".join(map(str, missing))
        out["calendar_warning"] = f"{years} 年的放假调休安排还没录入，暂按周末推算，请核对官方通知。"
        print(out["calendar_warning"], file=sys.stderr)
    return out


def custom_deadline(start, days, kind="natural", *, calendar=None, who="owner", reconsideration=False):
    basis = "按指定期限及《民法典》第201、203条计算"
    if reconsideration:
        basis = "《行政复议法》第88条"
        if kind == "natural" and days in (3, 5, 7, 10):
            kind = "working"
    return _period("custom", start, _rule("自定义期限", days, basis, kind, who), calendar or Calendar.load())


def deadline_for(rule: str, start: str | dt.date, *, calendar: Calendar | None = None) -> dict[str, Any]:
    if rule not in RULES:
        raise DeadlineError(f"未知期限规则：{rule}（可用：{', '.join(sorted(RULES))}）")
    cal = calendar or Calendar.load()
    first = None
    if rule == "failure_to_act":
        first = deadline_for("organ_performance", start, calendar=cal)
        start = first["due"]
    out = _period(rule, start, RULES[rule], cal)
    if first:
        out.update(organ=first, start=first["start"], litigation_start=first["due"])
        if first.get("calendar_warning") and first["calendar_warning"] != out.get("calendar_warning"):
            out["calendar_warning"] = first["calendar_warning"] + out.get("calendar_warning", "")
    if rule == "market_complaint_accept" and out["start"] >= "2026-04-15":
        out["basis"] = "《市场监督管理投诉举报处理办法》第15、46条（原暂行办法第14条）"
    if rule in ("labor_arbitration", "execution_application", "general_limitation"):
        out["note"] = "时效依法中断后可以重新计算，请核对中断事由和日期。"
    if "诉讼法" in out["basis"] and out["who"] == "owner":
        out["note"] = out.get("note", "") + "诉讼文书在期满前交邮的，不算过期（《民事诉讼法》第85条）。"
    return out


DATE_FIELDS = ("due", "nominal", "act_by", "who", "basis", "calendar_warning", "note")


def stored_dates(result):
    """Use the original date for legacy rows with no calculated action date."""
    key = "due" if result.get("who") == "organ" else "act_by"
    date = result.get(key) or result.get("date") or result.get("due", "")
    return {"date": date, **{k: result[k] for k in DATE_FIELDS if k in result}}


def watch_date(item, today):
    date = stored_dates(item)["date"]
    if date and date < today.isoformat() == item.get("due"):
        return item["due"]
    return date


def _plain_reminder(name, date, days):
    if days is None:
        return f"{name}的日期是 {date}，请留意安排。"
    when = "今天到期" if days == 0 else ("已经过期，请尽快核对" if days < 0 else f"仅剩 {days} 天")
    return f"{name}，期限是 {date}，{when}。"


def reminder(item):
    name = item.get("summary") or item.get("label") or item.get("name") or "这件事"
    date = stored_dates(item)["date"]
    due = item.get("due", date)
    passed = item.get("days_left", 0) < 0
    if item.get("duty") == "performance":
        from performance_duties import reminder_text
        return reminder_text(item)
    if item.get("provisional"):
        last = f"，估算的法定最后一天是 {due}" if due != date else ""
        text = f"{name}。为免耽误，请先留意 {date}{last}，并告诉我实际送达日期。"
    elif item.get("who") == "organ":
        text = f"{name}到 {due} 截止。"
        text += "如果还没收到答复，我们可以查一下进度。" if passed else "到时我们再核对办理情况。"
    elif due != date:
        action = f"建议办理日是 {date}" if passed else f"最好在 {date} 当天或之前办妥"
        text = f"{name}，{action}，法定最后一天是 {due}。"
    elif item.get("who") == "owner":
        text = f"{name}到 {due} 截止，请留意办理时间。"
    else:
        text = _plain_reminder(name, date, item.get("days_left"))
    return text + item.get("calendar_warning", "")


def main() -> int:
    ap = argparse.ArgumentParser(description="Compute a legal deadline in Asia/Shanghai")
    ap.add_argument("--rule", choices=sorted(RULES), help="Preset legal rule")
    ap.add_argument("--start", required=True, help="Start date YYYY-MM-DD")
    ap.add_argument("--days", type=int, help="Custom number of days (with --kind)")
    ap.add_argument("--kind", choices=["natural", "working", "months", "years"], default="natural")
    ap.add_argument("--who", choices=["owner", "organ"], default="owner", help="Custom period only")
    ap.add_argument("--reconsideration", action="store_true", help="Apply article 88 to custom periods")
    ap.add_argument("--calendar", default="", help="Optional legal_calendar.json path")
    args = ap.parse_args()

    try:
        cal = Calendar.load(args.calendar or None)
        if args.rule:
            out = deadline_for(args.rule, args.start, calendar=cal)
        else:
            if args.days is None:
                raise DeadlineError("--rule 或 --days 必须提供一个")
            out = custom_deadline(args.start, args.days, args.kind, calendar=cal,
                                  who=args.who, reconsideration=args.reconsideration)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except DeadlineError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
