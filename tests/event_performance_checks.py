"""Synthetic appointments and reciprocal obligations, with expectations fixed before parsing."""
import isolated_home  # noqa: F401
import datetime as dt
from unittest.mock import patch

import case_state
import court_service
import intake_official_doc as intake
import quiet_messages as quiet
from notice_reader_checks import DAY, GATEWAY, _archive

PARTIES = {"owner": "甲某", "other": "乙某"}
EXAMPLES = [
    ("本案不开庭审理，定于3月19日下午二时在线询问。请在询问前上传新证据。",
     "参加询问19线上14:00 提交证据18"),
    ("原定3月9日的听证取消。是否于3月23日举行听证尚未确定。请在3月12日前提交材料。",
     "提交材料12 问预约"),
    ("请在庭审后五个工作日内递交书面代理意见。本院定于3月11日开庭。", "出庭11 提交代理意见18"),
    ("调解于3月10日宣告不成。请自调解不成之日起三日内补交材料。", "补正材料13"),
    ("请在鉴定意见送达后十日内提交书面意见。请于3月13日前反馈名单。", "反馈名单13 问起算"),
    ("民事判决书（二审）。判决如下：甲某自本判决生效之日起七日内给付乙某13500元。", "履行09/13500"),
    ("民事判决书（一审）。判决如下：甲某在判决生效后两日内交付样品。", "上诉17 履行20如果不上诉"),
    ("民事调解协议。甲某于3月16日前退还相机，乙某于3月20日前支付甲某600元。", "履行16 收款20/600"),
    ("仲裁裁决书。裁决如下：被申请人乙某于3月26日前向申请人甲某支付报酬2400元。", "收款26/2400"),
    ("行政处罚决定书。被处罚人甲某应于3月23日前缴纳罚款350元。", "履行23/350"),
]


def describe(text):
    result = intake.analyse_document(text, DAY, case={"parties": PARTIES})
    parts = []
    for row in result["duties"]:
        label = "上诉" if row["duty"] == "appeal" else row["label"]
        parts.append(label + row["due"][-2:] + ("线上" if row.get("online") else "")
                     + row.get("time", "") + ("/" + row["amount"] if row.get("amount") else "")
                     + ("如果不上诉" if row.get("conditional") else ""))
    for row in result.get("performance", []):
        if row.get("receivable"):
            parts.append("收款" + row["end_date"][-2:] + "/" + row["amount"])
    if result["review"]:
        parts.append("问预约" if result.get("appointment_question") else "问起算" if result.get("missing_event") else "待核对")
    return " ".join(parts) or "无"


def run(check, tmp):
    with patch(GATEWAY, return_value={"items": []}):
        _appointments(check)
        _events(check)
        _boundaries(check)
        _unseen(check)
        _orders(check)
        _scheduled(check, tmp)
        for text, wanted in EXAMPLES:
            got = describe(text)
            check(f"Expected {wanted}, got {got}", sorted(wanted.split()) == sorted(got.split()))


def _appointments(check):
    for form in ["以线上方式询问，不开庭审理", "进行视频询问，本案不开庭", "远程询问双方，不开庭", "在线询问"]:
        text = f"询问通知书。本院定于4月2日上午10:00{form}。请于询问前提交新证据。"
        a = intake.analyse_document(text, DAY)
        check(form, [(r["label"], r["due"]) for r in a["duties"]] ==
              [("参加询问", "2026-04-02"), ("提交证据", "2026-04-01")] and not a["review"]
              and a["duties"][0]["online"] and a["duties"][0]["time"] == "10:00"
              and "线上" in quiet.event_text("court", dict(service_duties=a["duties"])))
    for old in ["原定3月12日的开庭已取消", "取消原定于3月12日的庭审", "原排3月12日听证，现延期"]:
        a = intake.analyse_document(old + "。请于3月13日前上传材料。是否在3月20日开庭尚未确定。", DAY)
        check("Only the withdrawn date is exempt", a["review"] and a["appointment_question"]["date"] == "2026-03-20"
              and a["cancellation"]["previous_due"] == "2026-03-12")
        check("Withdrawal alone", not intake.analyse_document(old, DAY)["review"])


def _events(check):
    for trigger, fact in [
        ("庭审结束后", "庭审时间为2026年3月10日"), ("开庭后", "3月10日开庭"), ("庭审后", "庭审定于3月10日"),
        ("调解不成之日起", "3月10日调解不成"), ("鉴定意见送达后", "鉴定意见已于3月10日送达"),
        ("判决生效后", "判决于3月10日生效"), ("收到鉴定报告后", "3月10日收到鉴定报告"),
        ("听证结束后", "听证定在3月10日"), ("询问结束之日起", "询问时间为3月10日"),
    ]:
        text = "请于" + trigger + "七日内提交书面代理意见。"
        result = intake.analyse_document(text + fact + "。", DAY)
        check("Count from " + trigger, any(r["label"] == "提交代理意见" and r["due"] == "2026-03-17"
              and r["start"] == "2026-03-10" for r in result["duties"]) and not result["review"]
              and all(r["due"] == "2026-03-10" for r in result["duties"] if r["duty"] == "hearing"))
        missing = intake.analyse_document(text, DAY)
        check("Ask for " + trigger, missing["review"] and not missing["duties"] and missing.get("missing_event"))
    for text in ["收到本通知后三日内开庭。", "传票。七日内到庭。", "收到之日起五日内参加庭审。"]:
        item = dict(who="owner", quote=text, action=text[-3:-1], start_event="service")
        with patch(GATEWAY, return_value=dict(items=[item])):
            check("Periods cannot create hearings", not intake.analyse_document(text, DAY)["duties"])
    for verb in ("缓交", "缓缴", "延期缓缴"):
        text = f"本院准许案件受理费{verb}至5月10日。"
        check("Deferred fee " + verb, describe(text) == "缴费10")


def _orders(check):
    for text, wanted in [
        ("民事判决书（二审）。判决如下：甲某于判决生效后十日内支付乙某1200元。", "履行12/1200"),
        ("民事判决书。判决如下：甲某自生效之日起三日内交付样品。本判决为终审判决，3月10日起生效。", "履行13"),
        ("民事判决书。原告乙某，被告甲某。判决如下：被告于3月25日前迁出。本判决为终审判决。", "履行25"),
        ("调解书。甲某应于3月18日前赔礼道歉。", "履行18"),
        ("民事调解协议书。甲某须在3月19日前返还乙某设备。", "履行19"),
        ("民事调解书。甲某在3月12日前向乙某清偿900元。", "履行12/900"),
        ("仲裁裁决书。裁决如下：被申请人甲某于收到本裁决书之日起十五日内向乙某支付工资3200元。", "履行17/3200"),
        ("仲裁裁决书。裁决如下：甲某应于3月24日前退还样品。", "履行24"),
        ("仲裁裁决书。甲某应于3月16日前给付乙某300元。本裁决为终局裁决。", "履行16/300"),
        ("处罚决定书。责令甲某于3月18日前改正违法行为。", "履行18"),
        ("行政处罚决定书。甲某须于3月12日前缴纳罚款900元。", "履行12/900"),
        ("行政处罚决定书 甲某：你应于收到本决定书之日起十五日内缴纳罚款200元，逾期加处罚款。", "履行17/200"),
    ]:
        got = describe(text)
        check(f"Order {text} got {got}", wanted == got)
    for verb in ("支付欠款", "给付报酬", "偿还借款"):
        text = f"民事判决书（一审）。判决如下：甲某应于判决生效之日起两日内{verb}18000元。"
        a = intake.analyse_document(text, DAY, case={"parties": PARTIES})
        row = a["duties"][-1]
        message = quiet.event_text("court", dict(service_duties=a["duties"]))
        check("First-instance condition", row["due"] == "2026-03-20" and row["start"] == "2026-03-18"
              and quiet.valid(message) and all(t in message for t in ("如果不上诉", "18,000", "强制执行", "加倍支付")))
    for intro in ("受送达人：甲某。被告：甲某。", "致被告甲某：本院通知。", "收件人：被告甲某。", "受送达人：甲某（被告）。"):
        text = "民事判决书。" + intro + "判决如下：被告于3月19日前交付设备。本判决为终审判决。"
        a = intake.analyse_document(text, DAY, case={})
        check("Confirmed addressee " + intro, [r["label"] for r in a["duties"]] == ["履行"])


def _scheduled(check, tmp):
    for i, text in enumerate([
        "民事调解书。甲某于3月12日前归还工具；乙某于3月19日前支付甲某8000元。",
        "仲裁裁决书。裁决如下：乙某在3月19日前向甲某给付货款8000元。",
        "民事判决书（二审）。判决如下：乙某应于3月19日前返还甲某8000元。",
    ]):
        store = case_state.CaseStateStore(tmp / f"orders{i}")
        store.create(case_id="example", title="合成案")
        state = {}
        def scan(day):
            return [row["summary"] for row in court_service.scheduled_notices(store, state, dt.date(2026, 3, day))]
        result = _archive(tmp, store, text)
        check("Ask once which side", not result["deadlines"] and "哪一方" in result["review_message"]
              and len(scan(3)) == 1 and not scan(4))
        _archive(tmp, store, "调解书。甲某应于3月27日前赔礼道歉。")
        check("One side question per case", not scan(5))
        store.update("example", parties=PARTIES)
        current = store.open_deadlines(DAY)
        check("Re-evaluate all orders", sum(r["due"] == "2026-03-27" for r in current) == 1)
        rows = [r for r in current if r["due"] != "2026-03-27"]
        check("Account for both sides after clarification", len(rows) == (i == 0)
              and all(r["duty"] == "performance" and "归还工具" in quiet.deadline(r) for r in rows))
        check("No early receipt", not scan(19))
        messages = scan(20)
        check("Next-day receipt exactly once", len(messages) == 1 and quiet.valid(messages[0])
              and all(t in messages[0] for t in ("8,000", "到账", "强制执行", "两年")) and not scan(20) and not scan(21))
        store.update("example", stage="closed")
        state.clear()
        check("No receipt after closure", not scan(20))


def _boundaries(check):
    for day, event in (("10", "庭审"), ("11", "询问"), ("12", "听证")):
        label = "出庭" if event == "庭审" else "参加" + event
        row = dict(duty="hearing", date="2026-03-" + day, status="open", label=label)
        result = intake.analyse_document(f"请于{event}结束后七日内提交代理意见。", DAY, case=dict(deadlines=[row]))
        check("Known case appointment " + event, [r["start"] for r in result["duties"]] == [row["date"]])
    for text in ("3月10日庭审结束后七日内提交书面代理意见。", "3月10日开庭，庭审后七日内请提交代理意见。",
                 "请在本判决生效后七日内提交代理意见。判决已于3月10日生效。"):
        a = intake.analyse_document(text, DAY)
        check("Keep the anchor across a clause split", not a["review"]
              and any(r["label"] == "提交代理意见" and r["due"] == "2026-03-17" for r in a["duties"]))
    for event in ("设备验收后", "勘验完成后", "复核结束后"):
        a = intake.analyse_document(f"请于{event}五日内提交材料。", DAY)
        check("Unknown trigger " + event, a["review"] and not a["duties"])
    for word in ("取消", "延期", "中止审理"):
        a = intake.analyse_document(f"原定于3月12日的庭审是否{word}尚待确认。", DAY)
        check("Possible withdrawal " + word, a["review"] and a.get("appointment_question"))
    for text in ("履行通知 乙某应于3月19日前向甲某支付货款50000元。",
                 "民事调解书。乙某应于3月19日前向甲某退还货款50000元。",
                 "民事判决书（二审）。判决如下：乙某于3月19日前向甲某清偿50000元。"):
        check("Never debit a beneficiary", describe(text) == "收款19/50000")
    for word in ("宣判", "作出", "公告"):
        doc = f"民事判决书（二审）。判决如下：甲某应在本判决生效后十日内给付100元。本判决自{word}之日起生效。"
        a = intake.analyse_document(doc, DAY, case=dict(parties=PARTIES))
        check("Service cannot override " + word, a["review"] and not a["duties"])


def _unseen(check):
    def duties(text):
        a = intake.analyse_document(text, DAY, case=dict(parties=PARTIES))
        return [(r["duty"], r["due"][-2:]) for r in a["duties"]], a
    got, _ = duties("补正通知书 甲某：你提交的起诉材料缺少被告信息，请在收到本通知后七日内补齐。")
    check("Filed papers are not a duty to sue", got == [("correction", "09")])
    got, _ = duties("通知 甲某：现将鉴定意见书送达你方，如有异议，应于收到之日起十五日内以书面形式提出。")
    check("An enclosure arrives with its letter", got == [("objection", "17")])
    got, _ = duties("通知 甲某：请在收到鉴定意见之日起十五日内以书面形式提出意见。")
    check("A later enclosure keeps its own start", not got)
    got, a = duties("调解协议 甲某应在3月22日前将沙发交还乙某，乙某收到后三日内支付2100元。")
    check("Each party keeps its own amount", got == [("performance", "22")] and not a["duties"][0]["amount"]
          and a["duties"][0]["action"] == "把沙发交还乙某")
    check("Receipt of goods is not service", [p["end_date"] for p in a["performance"] if p["who"] == "other"] == [""])
