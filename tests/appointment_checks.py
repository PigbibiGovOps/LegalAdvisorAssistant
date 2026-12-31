"""Synthetic notices with independently specified expected owner appointments and actions."""
import isolated_home  # noqa: F401
from unittest.mock import patch

import intake_official_doc as intake
from notice_reader_checks import DAY, GATEWAY


# Expected labels, day and optional time, in document order. All dates in 2026.
MIXED = [
    ("原定于3月9日的庭审取消。本院现安排3月23日上午十时在第一法庭开庭。",
     "出庭 03-23 10:00"),
    ("本案此前中止诉讼，现恢复审理，定于3月27日下午两点开庭，请于3月19日前提交证据。",
     "出庭 03-27 14:00 / 提交证据 03-19"),
    ("行政复议通知。听证由原定的2026年3月11日改至3月18日9时，请在3月13日中午前反馈出席名单。",
     "参加听证 03-18 09:00 / 反馈出席名单 03-13"),
    ("本院准许被告某局延长答辩期限至3月30日，请你在3月10日前提供原件。",
     "提供原件 03-10"),
    ("本院将于3月26日上午9时组织证据交换，如需委托代理人，请在3月20日前提交授权书。",
     "参加证据交换 03-26 09:00 / 提交授权书 03-20"),
    ("现随文送达上诉状副本，请在收到副本之日起十五日内提交答辩状，并于3月24日参加庭前会议。",
     "提交答辩状 03-17 / 参加庭前会议 03-24"),
    ("本机关将在3月11日前作出决定。请你于3月16日下班前凭缴费凭证办理退款。",
     "办理退款 03-16"),
    ("如选择纸质送达，请在3月12日上午到窗口领取裁定书，或者回复同意电子送达。",
     "领取裁定书 03-12"),
    ("本院定于3月17日14时进行询问，被申请人应于3月10日前提交答辩状。",
     "参加询问 03-17 14:00"),
    ("原定3月10日开庭，现延期至3月31日15时。请在开庭三日前提交证据。",
     "出庭 03-31 15:00 / 提交证据 03-28"),
    ("此前调解已取消，现定于3月25日下午三时进行调解，如无法参加，请于3月20日前反馈原因。",
     "参加调解 03-25 15:00 / 反馈原因 03-20"),
    ("请于3月13日前领取执行款，另请于3月16日前缴纳鉴定费300元。",
     "领取执行款 03-13 / 缴费 03-16"),
]


def describe(result):
    rows = [" ".join(filter(None, (r["label"], r["due"][5:], r["time"]))) for r in result["duties"]]
    if result["review"]:
        rows.append("询问本人")
    return " / ".join(rows) or "无"


RESTORED = "恢复审理通知书 李四：本案中止原因已消除，本院决定恢复审理，并于2026年3月25日14:00在第二法庭开庭。"
APPEAL = "上诉状副本送达通知 李四：上诉人松石公司不服一审判决提起上诉，现将上诉状副本送达给你，请在收到之日起十五日内提出答辩状。"
COLLECT = "李四，你的民事判决书已制作完成，请在3月6日下班前到本院二楼窗口领取，或回复同意电子送达。"
EXTENSION = "通知 本院决定准许被告示例局延长提交答辩状和证据的期限至2026年3月30日。"


def _reader(check):
    from ai_inbox_triage import read_official
    for text, event, actions, expected in [
        (RESTORED, "absolute", [], "出庭 03-25 14:00"),
        (APPEAL, "service", ["提出答辩状"], "提交答辩状 03-17"),
        (COLLECT, "absolute", ["到本院二楼窗口领取", "回复同意电子送达"], "领取判决书 03-06"),
        (EXTENSION, "absolute", ["提交答辩状和证据"], "无"),
    ]:
        items = [dict(who="owner", start_event=event, quote=text, action=a) for a in actions]
        result = intake.analyse_document(text, DAY, second_reader=False)
        check("Deterministic " + expected, describe(result) == expected)
        # Exercise the gateway too, even when the first pass no longer needs to call it.
        if actions:
            result.update(duties=[], unresolved=[] if text == EXTENSION else ["".join(text.split()).strip("。")])
        with patch(GATEWAY, return_value={"items": items}) as reader:
            read_official(result, text, DAY, original=text)
        check("Gateway " + expected, reader.call_count == 1 and describe(result) == expected
              and "预约" in reader.call_args.args[0] and "庭前会议" in reader.call_args.args[0])
        if text in (APPEAL, COLLECT):
            row, = result["duties"]
            check("Literal quote and validated date", row["quote"] == text and row["start_event"] == event
                  and row["second_reader"] and not result["review"])
        if text == COLLECT:
            check("Two model actions become one choice", "同意电子送达" in row["alternative"])


def _dates(check):
    for text, expected in [
        ("此前取消了3月10日的开庭，现定于3月26日开庭。", "出庭 03-26"),
        ("原定3月8日的庭审已取消，现恢复审理，于3月21日开庭。", "出庭 03-21"),
        ("本案曾于3月10日开庭，现恢复审理。定于3月19日开庭。", "出庭 03-19"),
        ("民事裁定书。本案恢复审理，3月12日开庭。", "出庭 03-12"),
        ("请于3月12日前反馈听证参加人员名单，听证时间为3月24日14时。", "反馈听证参加人员名单 03-12 / 参加听证 03-24 14:00"),
        ("请在3月5日前提供材料，本院原定3月12日的庭审改至3月19日。", "提供材料 03-05 / 出庭 03-19"),
        ("本院此前中止审理，已恢复审理，将于3月25日开庭。", "出庭 03-25"),
        ("本案曾暂停开庭，现定于3月20日上午九时进行庭审。", "出庭 03-20 09:00"),
        ("中止诉讼的原因业已消除，本院于3月31日下午一点开庭。", "出庭 03-31 13:00"),
        ("本院解除中止，3月26日14时开庭审理。", "出庭 03-26 14:00"),
        ("本院已取消原定于3月11日的庭审，现于3月18日下午2时开庭。", "出庭 03-18 14:00"),
        ("本委定于3月24日开庭，请于3月18日前提供原件。", "出庭 03-24 / 提供原件 03-18"),
        ("听证通知书 甲某：3月20日上午9时举行听证，请在三月十六日下班前反馈名单。",
         "参加听证 03-20 09:00 / 反馈名单 03-16"),
        ("请在3月9日前提交材料，并于3月17日中午参加庭前会议。", "提交材料 03-09 / 参加庭前会议 03-17"),
        ("定于2026年3月24日下午3点举行听证，请于3月20日前反馈参加人员名单。",
         "参加听证 03-24 15:00 / 反馈参加人员名单 03-20"),
    ]:
        got = describe(intake.analyse_document(text, DAY))
        check(f"Appointments {expected} got {got}", got == expected)
    for text in ["发文日期：2027年1月3日。请于3月19日前反馈名单。",
                 "定于2027年3月26日开庭，请于3月19日前提交材料。",
                 "请于3月19日上午提交清单。落款：2027年3月1日。"]:
        rows = intake.analyse_document(text, DAY)["duties"]
        check("Year from notice", rows and rows[-1]["due"] == "2027-03-19")


def _safety(check, tmp):
    from notice_reader_checks import _archive, TODAY
    import case_state
    import court_service
    store = case_state.CaseStateStore(tmp / "guard")
    store.create(case_id="example", title="合成案件")
    for event in ("开庭", "庭审", "听证", "询问", "证据交换", "庭前会议", "调解"):
        sentence = "是否需要参加3月27日的" + event + "尚未确定"
        with patch(GATEWAY, return_value={"items": []}) as reader:
            result = _archive(tmp, store, "事项通知。" + sentence + "。")
        msg = result["review_message"]
        check("One specific question " + event, reader.called and not result["deadline"]
              and sentence in msg and msg.count("？") == 1 and "参加" in msg)
    seen = {}
    check("No repeat questions", len(list(court_service.scheduled_notices(store, seen, TODAY))) == 7
          and not list(court_service.scheduled_notices(store, seen, TODAY)))
    import quiet_messages as quiet
    for event in ("听证", "询问", "庭审"):
        sentence = f"是否在2026年3月12日 14:30举行{event}尚未确定"
        service = {"analysis": intake.analyse_document(sentence, DAY), "date": DAY}
        msg = court_service.review_message(service)
        delivered = quiet.update({"tag": "法院文书", "summary": msg}, "court", msg)
        check("A quoted clock survives the message filter", sentence in msg and "14：30" in delivered
              and event in delivered and delivered.count("？") == 1)
    for text in ("本案现中止诉讼。", "原定3月27日开庭，现取消。", "原定3月23日的听证延期，日期另行通知。"):
        result = intake.analyse_document(text, DAY)
        check("A recorded withdrawal needs no attendance", result.get("cancellation") and describe(result) == "无")


def _copies(check):
    for copy in ("现向你送达上诉状副本。", "随本通知书附送上诉状副本一份。", "上诉状副本随文一并送达。"):
        text = copy + "请自收到上诉状副本之日起十五日内提交答辩状。"
        result = intake.analyse_document(text, DAY)
        check("Enclosed " + copy, result.get("copy_enclosed") and describe(result) == "提交答辩状 03-17")
        check("No assumed arrival date", not intake.analyse_document(text, "")["duties"])
    for copy in ("未随附上诉状副本。", "上诉状副本另行送达。", "现随文送达起诉状副本。"):
        text = copy + "请自收到上诉状副本之日起十五日内答辩。"
        check("Missing or different enclosure " + copy, describe(intake.analyse_document(text, DAY)) == "询问本人")
    for text in ("本院准予被告某局延长答辩期限至3月26日。", "被申请人某局申请延长提交证据的期限至3月19日。",
                 "经审查，同意延长对方提交答辩状的期限至3月12日。", EXTENSION):
        answer = dict(who="owner", start_event="absolute", quote=text, action="答辩" if "答辩" in text else "提交证据")
        with patch(GATEWAY, return_value=dict(items=[answer])) as call:
            result = intake.analyse_document(text, DAY)
        check("Reject misattributed extension", call.called and describe(result) == "无")


def _messages(check, tmp):
    import case_state
    import court_service
    import quiet_messages as quiet
    from notice_reader_checks import _archive, TODAY
    texts = [
        ("请于2026年6月30日前持身份证和缴费票据到本院诉讼服务中心办理退费1025元。", "办理退费"),
        ("请在3月9日前领取退回的诉讼费300元。", "领取款项"),
        ("请于3月18日前持缴费单办理退款100元。", "办理退款"),
        ("请于3月19日前办理案件受理费发还手续。", "办理款项领取"),
        ("请在3月20日前凭缴费票据领取执行款。", "领取执行款"),
    ]
    for title in ("诉讼费退费通知", "案件受理费退款通知书", "已缴费款发还手续通知"):
        check("Incoming title " + title, court_service.document_type(title) != "payment_notice")
    for text, label in texts:
        row, = intake.analyse_document(text, DAY)["duties"]
        message = quiet.deadline(dict(row, date=row["due"], days_left=3)) + quiet.event_text("court", dict(service_duties=[row]))
        check("Incoming funds " + label, row["duty"] == "other" and not row.get("amount") and label in message
              and all(token not in message for token in ("交诉讼费", "缴费", "付款")))
    for i, (text, label) in enumerate([
        (COLLECT, "领取判决书"), ("你的裁定书已经备好，请在3月6日上午领取，或回复同意电子送达。", "领取裁定书"),
        ("请在3月6日中午前到窗口领取决定书，或者回复同意电子送达。", "领取决定书"),
        ("调解书已制好，请于3月6日下班前领取，或选择电子送达。", "领取调解书"),
    ]):
        store = case_state.CaseStateStore(tmp / f"pickup{i}")
        store.create(case_id="example", title="示例")
        result = _archive(tmp, store, text)
        row, = store.open_deadlines(DAY)
        seen = {}
        alert, = court_service.scheduled_notices(store, seen, TODAY)
        for msg in (alert["summary"], quiet.deadline(row), quiet.event_text("court", dict(service_duties=result["deadlines"]))):
            check("One choice for " + label, row["due"] == "2026-03-06" and label in msg and "电子送达" in msg
                  and "支付令" not in msg and "书面异议" not in msg and not result["review_message"])


def _labels_and_replacement(check, tmp):
    import case_state
    import court_service
    import quiet_messages as quiet
    from notice_reader_checks import _archive
    for i, condition in ((4, "如需委托代理人"), (10, "如无法参加")):
        result = intake.analyse_document(MIXED[i][0], DAY)
        msg = quiet.event_text("court", dict(service_duties=result["duties"]))
        check("Preserve scope of conditional request", condition in msg and condition in result["duties"][-1]["quote"])
    for bad in ("听证通知书甲某本机关定", "甲某", "办理委托并", "反馈参加人员名单和", "提交" + "很长" * 8):
        check("Invalid label falls back intact", quiet.instruction_label("other", bad, bad, bad) == "按通知办理")
    store = case_state.CaseStateStore(tmp / "replacement")
    store.create(case_id="example", title="合成案件")
    for i in (0, 2, 9):
        result = _archive(tmp, store, MIXED[i][0])
        day = result["deadlines"][0]["previous_due"]
        court_service.feed_hearing(store, "example", day, dict(hearing_time=day + " 09:00"))
    current = [r for r in store.open_deadlines(DAY) if r["duty"] == "hearing"]
    check("No reactivation by stale feeds after replacements",
          sorted(r["due"] for r in current) == ["2026-03-18", "2026-03-23", "2026-03-31"])
    check("Hearing message keeps administrative purpose", "参加听证" in quiet.deadline(current[0]))


def run(check, tmp):
    from official_duty_checks import _write
    with patch(GATEWAY, return_value=dict(items=[])):
        for i, (text, expected) in enumerate(MIXED):
            path = tmp / f"combined{i}.pdf"
            _write(path, text)
            got = [describe(intake.analyse_document(t, DAY)) for t in (text, intake.document_text([path]))]
            check(f"Mixed {i+1} expected {expected} got {got}", got == [expected]*2)
        _dates(check)
        _safety(check, tmp)
        _reader(check)
        _copies(check)
        _messages(check, tmp)
        _labels_and_replacement(check, tmp)
