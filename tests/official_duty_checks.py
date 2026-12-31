import isolated_home  # noqa: F401  (must stay first)
import datetime as dt
import os
from unittest.mock import patch

import pymupdf as pdf

import ai_inbox_triage as triage
import approval_cards
import approval_law
import case_event_bus as bus
import case_state
import channel_adapters
import court_service
import deadline_watch as watch
import intake_official_doc as intake
import law_citations
import legal_calc
import legal_deadlines as ld
import pack_evidence as pack
import quiet_messages as quiet


DAY = "2026-03-02"
HEARING = "示例区人民法院开庭传票。定于2026年3月16日下午二时三十分在第三法庭开庭。地址：示例路东楼。"
CASES = [
    ("一审民事判决书", "appeal:17"),
    ("民事判决书。（样例）民初。判决如下：驳回其他请求。", "appeal:17"),
    ("第一审行政判决书", "appeal:17"),
    ("行政判决书。行初。", "appeal:17"),
    ("刑事附带民事判决书（一审）", "appeal:12"),
    ("刑事附带民事判决书。如不服本判决，收到判决书后十日内上诉。", "appeal:12"),
    ("民事判决书（一审）。如不服本判决，可自送达之日起三日内向上一级法院提起上诉。", "appeal:05"),
    ("如不服本判决，可以在判决书送达之日起十五日内递交上诉状。", "appeal:17"),
    ("行政判决书。如不服本判决，可于2026年3月14日前提起上诉。", "appeal:14"),
    ("民事裁定书（一审）。裁定如下：不予受理。", "appeal:12"),
    ("一审民事裁定书。驳回原告的起诉。", "appeal:12"),
    ("民事裁定书。民初。驳回被告提出的管辖权异议。", "appeal:12"),
    ("行政裁定书（一审）。不予立案。", "appeal:12"),
    ("行政一审裁定书。驳回起诉。", "appeal:12"),
    ("行政裁定书。行初。管辖异议不成立。", "appeal:12"),
    ("民事裁定书。驳回起诉。如不服本裁定，可在送达之日起五日内提起上诉。", "appeal:09"),
    ("执行裁定书。送达后十日内向上一级人民法院申请复议。", "review:12"),
    ("执行异议裁定书。本裁定送达后即发生法律效力。如有异议，可在签收后三日内提出书面异议。", "objection:05"),
    ("行政复议决定书。如不服本决定，可自收到之日起十五日内提起行政诉讼。", "suit:17"),
    ("劳动人事争议仲裁裁决书。本裁决非终局，收到之日起十五日内起诉。", "suit:17"),
    ("缴费通知书。请在收到本通知后三日内缴费60元。", "payment:05"),
    ("预交诉讼费通知书。请于七日内预交案件受理费300元。", "payment:09"),
    ("请于2026年3月8日前补缴案件受理费50元。", "payment:08"),
    ("补正通知书。签收之日起三个工作日内补正。", "correction:05"),
    ("补充材料通知书。请在3天内补齐材料。", "correction:05"),
    ("举证通知书。请自签收之日起十日内提交证据。", "evidence:12"),
    ("举证期限至二〇二六年三月七日止。", "evidence:07"),
    ("举证通知书。举证期限为七日。", "evidence:09"),
    ("应诉通知书。自收到之日起15日内提交答辩状。", "defence:17"),
    ("答辩期限截止2026-03-21。", "defence:21"),
    ("请在五个工作日内应诉。", "defence:09"),
    (HEARING, "hearing:16"),
    ("出庭通知书。请于2026/03/10上午9:15到庭。", "hearing:10"),
    ("传票。应到时间：2026年3月18日14时。应到处所：第六法庭。", "hearing:18"),
    ("领取通知。请于三日内领取文书。", "other:05"),
    ("三日内补正，七日内缴费。2026年3月14日前举证。", "correction:05 payment:09 evidence:14"),
    ("请在收到后七日内补正并缴费。", "correction:09 payment:09"),
    ("民事判决书。二审。", "final"),
    ("本判决为终审判决。", "final"),
    ("民事判决书。本案一审终审。", "final"),
    ("民事判决书，民终。原审告知送达后十五日内上诉。本判决为终审判决。", "final"),
    ("本裁定送达后即发生法律效力。", "final"),
    ("行政裁定书。不得上诉。", "final"),
    ("民事再审判决书。本判决为终审判决。", "final"),
    ("民事判决书（再审）。本案按照第二审程序审理。", "final"),
    ("民事判决书（一审）。本判决为生效判决。", "final"),
    ("仲裁裁决书。本裁决为终局裁决。", "final"),
    ("执行裁定书。请在十日内履行付款义务。如有异议，可于五日内提出异议。", "objection:09"),
    ("请在收到本通知后五日内补交诉讼费500元。", "payment:09"),
    ("传票。日期：2026年3月7日。时间：上午9时。开庭地点：某市人民法院第三审判庭。", "hearing:07"),
    ("二审开庭通知书。定于2026-03-12 14:30在示例人民法院第三法庭开庭。", "hearing:12"),
    ("判决书", "review"),
    ("民事判决书", "review"),
    ("一审裁定书。不予受理。", "review"),
    ("民事裁定书（一审）。保全财产。如不服本裁定，十日内上诉。", "review"),
    ("行政一审裁定书。准许撤诉。", "silent"),
    ("民事再审判决书。", "review"),
    ("执行裁定书。终结本次执行程序。", "silent"),
    ("缴费通知书。请核对。", "review"),
    ("通知。自公告之日起十五日内提交证据。", "review"),
    ("举证通知书。自公告之日起，请在十五日内提交证据。", "review"),
    ("举证通知书。自收到起诉状副本之日起十五日内举证。", "review"),
    ("出庭通知书。请于2026年2月31日到庭。", "review"),
]


def _write(path, text, *, photo=False):
    with pdf.open() as doc:
        page = doc.new_page()
        page.insert_textbox((20, 20, 570, 740), text, fontname="china-s")
        if photo:
            image = page.get_pixmap().tobytes()
            doc.delete_page(0)
            page = doc.new_page()
            page.insert_image(page.rect, stream=image)
        doc.save(path)


def _read(text):
    result = intake.analyse_document(text, DAY)
    if result["duties"]:
        return " ".join(d["duty"] + ":" + d["due"][-2:] for d in result["duties"])
    return "review" if result["review"] else "final" if result["final"] else "silent"


def _documents(check, tmp):
    for i, (text, expected) in enumerate(CASES):
        path = tmp / f"doc{i}.pdf"
        _write(path, text)
        values = [_read(text), _read(intake.document_text([path]))]
        check(f"Official {i} text and PDF {expected} got {values}", values == [expected] * 2)
    final = intake.analyse_document("民事判决书（二审）。判决如下：被告于本判决生效后十日内给付500元。"
                                    "未按期履行应加倍支付迟延履行期间的债务利息。本判决送达后即生效。", DAY)
    check("Final information has no alarm", not final["duties"] and final["performance"][0]["end_date"] == "2026-03-12"
          and "加倍" in final["late_interest"] and "250" in final["enforcement"]["basis"]
          and "216" in final["retrial"]["basis"])
    other = intake.analyse_document("民事判决书。判决如下：自本判决生效之日起十日内返还款项。本判决为终审判决。", DAY)
    check("Final judgment uses service only for performance", other["performance"][0]["end_date"] == "2026-03-12"
          and not other["effective_date"] and not other["duties"] and other["side_question"])
    mixed = "请于2026年3月12日前提交证据，并在公告期满后七日内补正。"
    partial = intake.analyse_document(mixed, DAY)
    mail = triage.check_original(dict(body=mixed, signed_at=DAY), {})
    check("Mixed known and unknown triggers", partial["review"] and mail["review_period"]
          and [d["duty"] for d in partial["duties"]] == ["evidence"]
          and [d["duty"] for d in mail["verified_duties"]] == ["evidence"])


def _notice(check, tmp):
    store = case_state.CaseStateStore(tmp / "receipts")
    store.create(case_id="example", title="测试纠纷")
    path = tmp / "notice.txt"
    path.write_text("缴费通知。请于收到之日起3日内预交案件受理费1,210.50元。缴款码：样例甲。地址：示例路。七日内补正。")
    intake.intake_official_document(case_id="example", file_paths=[path], doc_type="supplement_notice",
                                    service_date=DAY, cases_root=tmp, state_dir=store.base_dir, custom_days=7)
    payment, correction = store.open_deadlines(DAY)
    check("Distinct instructions beat defaults", payment["due"] == "2026-03-05" and payment["amount"] == "1210.50"
          and payment["reference"] == "样例甲" and payment["address"] == "示例路"
          and "交诉讼费" in quiet.deadline(payment) and "补正" in quiet.deadline(correction))
    path = tmp / "photo.pdf"
    _write(path, "民事判决书（一审）", photo=True)
    with patch.dict(os.environ, LEGAL_CASES_ROOT=str(tmp)):
        court = channel_adapters.CourtOnlineAdapter()
        row = dict(case_no="sample", delivery_id="photo", is_signed=True, served_at=DAY,
                   doc_name="民事判决书", local_file=str(path))
        state = {}
        first = court_service.intake_notifications(court, store, [row], state)
        repeat = court_service.intake_notifications(court, store, [row], state)
    text = watch.build_notification(deadlines=[], bounces=[], replies=[], weekly=False, court_alerts=first)
    check("Photographed PDF one urgent review", len(first) == 1 and not repeat and "核对" in text and "期限" in text
          and "2026" not in text and len(store.open_deadlines(DAY)) == 2)


def _watch(check, tmp):
    store = case_state.CaseStateStore(tmp / "watch")
    store.create(case_id="case", title="测试纠纷")
    store.add_deadline("case", name="上诉期限", computed=ld.deadline_for("civil_appeal", "2026-03-06"))
    state = {}
    def poll(day):
        rows = watch.filter_new_urgent_deadlines(store.open_deadlines("2026-03-" + day), state)
        return watch.build_notification(deadlines=rows, bounces=[], replies=[], weekly=False)
    check("Distinct Friday and Monday", "2026-03-23" in poll("20") and not poll("21") and not poll("22")
          and "法定最后一天" in poll("23") and not poll("23"))
    store.close_deadline("case", index=0)
    _hearing(check, tmp, store, poll, state)


def _hearing(check, tmp, store, poll, state):
    path = tmp / "evidence.pdf"
    _write(path, "证据示例")
    store.add_evidence("case", evidence_id="paper", path=str(path), sha256="", size=path.stat().st_size,
                       kind="pdf", label="测试凭证")
    notice = tmp / "summons.txt"
    notice.write_text(HEARING)
    court_service.feed_hearing(store, "case", "2026-03-16", dict(hearing_time="2026-03-16 14:30"))
    for _ in range(2):
        intake.intake_official_document(case_id="case", file_paths=[notice], doc_type="other", service_date=DAY,
                                        cases_root=tmp, state_dir=store.base_dir)
    task, = store.get("case")["next_actions"]
    row, = store.open_deadlines(DAY)
    draft = task["draft"]
    check("Linked hearing draft", task["hearing_id"] == row["deadline_id"] and task["due"] == "2026-03-12"
          and draft["evidence"][0]["pages"] == "1" and draft["issues"] and draft["objections"] and len(draft["carry"]) >= 3)
    def offer(day):
        return list(court_service.scheduled_notices(store, state, dt.date(2026, 3, day)))
    check("One offer two working days before", not offer(11) and len(offer(12)) == 1 and not offer(12))
    for day in ("13", "15", "16"):
        msg = poll(day) or ""
        check("Hearing reminders " + day, all(word in msg for word in ("14时30分", "示例区人民法院", "第三法庭", "16"))
              and not poll(day))


def _legacy(check, tmp):
    store = case_state.CaseStateStore(tmp / "legacy")
    case = store.create(case_id="old", title="测试纠纷")
    case["court_services"] = {
        "closed": dict(rule="civil_appeal", date=DAY),
        "final": dict(rule="civil_appeal", date=DAY, text="本判决为终审判决。"),
        "unknown": dict(rule="ruling_appeal", date=DAY),
        "pay": dict(rule="supplement_notice", date=DAY, text="三日内缴费50元。"),
    }
    case["deadlines"] = [dict(delivery_key=k, name="旧期限", date="2026-03-17", status="done" if k == "closed" else "open")
                         for k in case["court_services"]]
    store._write(case)
    state = {}
    first = list(court_service.scheduled_notices(store, state, dt.date.fromisoformat(DAY)))
    with patch.object(intake, "analyse_document", side_effect=AssertionError):
        second = list(court_service.scheduled_notices(store, state, dt.date.fromisoformat(DAY)))
        rows = store.open_deadlines(DAY)
    check("Legacy corrected once without reopening", len(first) == 1 and not second and len(rows) == 1
          and rows[0]["date"] == "2026-03-05" and store.get("old")["deadlines"][0]["status"] == "done")


def _mail(check, tmp):
    store = case_state.CaseStateStore(tmp / "mail")
    store.create(case_id="mail", title="测试", case_refs={"case_no": "sample"})
    header = "Mon, 02 Mar 2026 18:30:00 +0000"
    model = dict(idx=0, category="official_reply", summary="15日内上诉", deadline_hint="15日内上诉")
    with patch.object(triage, "_call_gemini_triage", return_value=[model]):
        ack, = triage.triage_inbox_messages([dict(date=header, snippet="您的来信已收悉。")])["replies"]
    ack.update(case_ref="sample")
    result = bus.ingest_watch_events(store, replies=[ack])
    check("Mail acknowledgement has no duty or invented hint", not result["deadlines_added"]
          and not store.get("mail")["next_actions"] and "上诉" not in str(ack))
    check("Beijing day for both mail formats", str(bus._parse_event_date(header)) == "2026-03-03"
          and str(bus._parse_event_date("2026-03-02T18:30:00Z")) == "2026-03-03")
    original = "三日内补正，七日内缴费。"
    for i, item in enumerate([dict(body=original), dict(body="材料在附件中。", received_at=DAY),
                              dict(body="自公告之日起15日内上诉", signed_at=DAY)]):
        row = dict(item, mail_uid=f"x:{i}", case_ref="sample", date=header, deadline_hint="15日内上诉")
        check(f"Unverified mail {i}", not bus.ingest_watch_events(store, replies=[row])["deadlines_added"])
    row = dict(body=original, mail_uid="a", case_ref="sample", received_at=header, deadline_hint="三日内补正")
    fixed = dict(body="2026年3月8日前缴费", mail_uid="b", case_ref="sample", date=header)
    result = bus.ingest_watch_events(store, replies=[row, fixed])
    check("Original multiple and exact dates", result["deadlines_added"] == 3 and
          [r["due"] for r in store.open_deadlines(DAY)] == ["2026-03-06", "2026-03-08", "2026-03-10"])


def _packing(check, tmp):
    src, out = tmp / "pages.pdf", tmp / "finished.pdf"
    with pdf.open() as doc:
        for n in "123":
            doc.new_page().insert_text((30, 45), n)
        doc.save(src)
    for selection in ("0", "8", "2-4", "3-1,2", "2,2", "999999999-9999999999"):
        try:
            pack.pack_lossless_pdf([f"{src}:{selection}"], out, "print")
        except ValueError as exc:
            check("Reject " + selection, "页" in str(exc) and not out.exists())
        else:
            check("Invalid pages accepted " + selection, False)
    pack.pack_lossless_pdf([f"{src}:3,1-2"], out, "print")
    with pdf.open(out) as doc:
        check("Order", [p.get_text().strip() for p in doc] == list("312"))
        with pdf.open(src) as source:
            wrong = [pack.proof_pages.fingerprint(p) for p in source]
        try:
            pack.proof_pages.verify(doc, wrong)
        except ValueError:
            check("Independent final page comparison", True)
        else:
            check("Wrong order not detected", False)
    pack.pack_email_pdf([f"{src}:3,1-2"], out, 880)
    with pdf.open(out) as doc:
        check("Compressed copy keeps the pages", len(doc) == 3)


def _law(check, tmp):
    def refs(text):
        return [(r.article, r.paragraph, r.item) for r in law_citations.find_citations("《民事诉讼法》" + text)]
    check("Compact citations", refs("第171、999条") == [("171", None, None), ("999", None, None)])
    check("Range with subparts", refs("第171条至第175条第二款第（一）、（三）项") ==
          [(str(i), None, None) for i in range(171, 175)] + [("175", 2, 1), ("175", 2, 3)])
    check("Compact paragraphs", refs("第171条第一、二款") == [("171", 1, None), ("171", 2, None)])
    check("Oversize range flagged", law_citations.unsupported_range("《民事诉讼法》第171条至第9000条"))
    check("Item ranges", refs("第一百七十一条第二款第（一）至（三）项") == [("171", 2, i) for i in range(1, 4)])
    with patch.object(approval_law.LawSource, "search", side_effect=OSError):
        result = approval_law.approval_check("womail", {"body": "《民事诉讼法》第171、999条"})
    card = approval_cards.format_telegram_card(dict(channel="womail", summary="测试", payload={}, **result), owner=False)
    check("Lookup failure visible in preview", "没核对完" in card)
    result = approval_law.approval_check("womail", {"docs": [str(tmp / "missing.pdf")]})
    check("Unreadable attachment visible", "没核对完" in result["law_check"]["summary"])
    for region in ("示例省", "示例市", "未知地区"):
        args = legal_calc.parser().parse_args(["court-fee", "--type", "personality", "--jurisdiction", region])
        result = legal_calc.fees(args)
        check("National personality range " + region, result["min"] == "100.00" and result["max"] == "500.00" and "全国" in str(result))
    args = legal_calc.parser().parse_args(["court-fee", "--type", "divorce", "--jurisdiction", "未知地区"])
    result = legal_calc.fees(args)
    check("National range", result["min"] == "50.00" and result["max"] == "300.00" and "全国" in str(result))
    args = legal_calc.parser().parse_args(["court-fee", "--notice-amount", "87.65", "--jurisdiction", "示例省", "--half"])
    check("Court amount overrides estimate", legal_calc.fees(args)["amount"] == "87.65")


def run(check, tmp):
    root = tmp / "official-duties"
    root.mkdir()
    from notice_reader_checks import run as reader_checks
    with patch("ai_service_client.call_unified_json", return_value=None):
        for test in (_documents, _notice, _watch, _legacy, _earlier_names, _mixed_letters, _mail, _packing, _law, _withdrawn_hearings, _hearing_offsets, _signed_changes, reader_checks):
            test(check, root)


def _earlier_names(check, _):
    import deadline_watch as watch
    today = dt.date(2026, 3, 9)
    def fresh(prev, date):
        row = dict(summary="合成案件 · 开庭", deadline_id="d", duty="hearing", date=date, due=date, act_by=date,
                   days_left=(dt.date.fromisoformat(date) - today).days, status="open")
        return len(watch.filter_new_urgent_deadlines([row], {"deadlines": {watch.deadline_key(row): prev} if prev else {}}))
    check("An update does not repeat an announced hearing", [
        fresh("soon", "2026-03-12"), fresh("today", "2026-03-09"), fresh("hearing_3", "2026-03-12"),
        fresh("soon", "2026-03-10"), fresh("", "2026-03-12")] == [0, 0, 0, 1, 1])


def _mixed_letters(check, _):
    def read(text):
        a = intake.analyse_document(text, "2026-12-27", second_reader=False)
        return a.get("cancellation"), [(d["duty"], d["due"]) for d in a["duties"]] + ["ask"] * a["review"]
    for text, wanted in (("本案举证期限延期，开庭时间不变。", []),
                         ("本案举证期限延期至2027年1月12日，开庭时间不变。", [("evidence", "2027-01-12")]),
                         ("答辩期限中止，2027年1月8日9时开庭照常进行。", [("hearing", "2027-01-08")])):
        check("Another delay leaves the hearing alone " + text, read(text) == (None, wanted))
    check("A hearing put off for another reason", read("原定2027年1月8日的开庭因鉴定未完成，现予延期，时间另行通知。")[0]["previous_due"]
          == "2027-01-08")
    check("An unchanged hearing with its own date still counts", read("举证期限延期，2027年1月8日9时的开庭时间不变。")[1]
          in ([("hearing", "2027-01-08")], ["ask"]))
    def mail(body):
        row = triage.check_original(dict(subject="回复", body=body), dict(summary="回复"))
        return bool(row.get("acknowledgement")), [d["due"] for d in row.get("verified_duties", [])], bool(row.get("review_period"))
    check("A receipt can also ask for something", mail("已收到您的材料，请于2027年1月8日前补正材料。") == (False, ["2027-01-08"], False)
          and mail("已收悉。请在收到本通知后五日内补正材料。") == (False, [], True))
    check("A plain receipt stays silent", mail("您的来信已收悉，我局将在15日内答复。") == (True, [], False)
          and mail("已收到您的邮件。\n> 请贵局于2027年1月8日前提交证据。") == (True, [], False))
    check("Spaces do not lose a hearing", mail("开庭通知。请于2027年1月8日 上午9时到庭。")[1] == ["2027-01-08"])


def _withdrawn_hearings(check, tmp):
    from notice_reader_checks import _archive, TODAY
    store = case_state.CaseStateStore(tmp / "cancel")
    for cid in ("example", "independent"):
        store.create(case_id=cid, title="合成案件")
        court_service.feed_hearing(store, cid, "2026-03-16", dict(hearing_time="2026-03-16 09:00"))
    court_service.feed_hearing(store, "example", "2026-03-30", dict(hearing_time="2026-03-30 10:00"))
    state = {}
    text = "因故取消原定于2026年3月16日上午九时的庭审，日期另行通知。"
    for _ in range(2):
        result = _archive(tmp, store, text)
        court_service.feed_hearing(store, "example", "2026-03-16", dict(hearing_time="2026-03-16 09:00"))
    case = store.get("example")
    old, later = case["deadlines"]
    check("Cancellation has no duty, preparation only retires for matching appointment",
          not result["deadline"] and not result["review_message"] and old["status"] == "superseded"
          and later["status"] == "open" and [t["status"] for t in case["next_actions"]] == ["superseded", "open"]
          and store.get("independent")["deadlines"][0]["status"] == "open")
    messages = list(court_service.scheduled_notices(store, state, TODAY))
    check("One plain cancellation even after replay", len(messages) == 1 and quiet.valid(messages[0]["summary"])
          and "2026-03-16" in messages[0]["summary"] and "另行通知" in messages[0]["summary"]
          and not list(court_service.scheduled_notices(store, state, TODAY)))
    _archive(tmp, store, "本案中止审理，恢复后将另行通知。")
    check("Undated suspension of a single remaining hearing", not any(t["status"] == "open"
          for t in store.get("example")["next_actions"]) and "2026-03-30" in
          next(court_service.scheduled_notices(store, state, TODAY))["summary"])
    _archive(tmp, store, "原定2026年3月25日开庭，现延期开庭，时间另行通知。")
    _archive(tmp, store, "原安排2026年2月9日庭审，现已取消。")
    notices = list(court_service.scheduled_notices(store, state, TODAY))
    check("Unmatched future notice once, past silent", len(notices) == 1 and "2026-03-25" in notices[0]["summary"]
          and not list(court_service.scheduled_notices(store, state, TODAY)))


def _hearing_offsets(check, tmp):
    from notice_reader_checks import _archive, TODAY
    store = case_state.CaseStateStore(tmp / "offsets")
    for cid in ("example", "unrelated"):
        store.create(case_id=cid, title="合成案件")
    court_service.feed_hearing(store, "unrelated", "2026-03-26", dict(hearing_time="2026-03-26 09:00"))
    question = _archive(tmp, store, "请于庭审前两日上传材料。")
    check("Never borrow another case's hearing", not question["deadline"] and "哪天开庭" in question["review_message"])
    court_service.feed_hearing(store, "example", "2026-04-07", dict(hearing_time="2026-04-07 09:00"))
    row = _archive(tmp, store, "开庭前1日内提交原始凭证。")["deadline"]
    check("Single open hearing, holiday rolls only back", row["start_event"] == "hearing"
          and row["due"] == row["nominal"] == "2026-04-06" and row["act_by"] == "2026-04-03")
    court_service.feed_hearing(store, "example", "2026-04-09", dict(hearing_time="2026-04-09 10:00"))
    result = _archive(tmp, store, "开庭五天前请提交证据副本。")
    check("Several hearings require clarification", "哪天开庭" in result["review_message"] and not result["deadlines"])
    _archive(tmp, store, "庭审延期，日期另行通知。")
    check("Ambiguous suspension leaves meetings alone",
          sum(t["status"] == "open" for t in store.get("example")["next_actions"]) == 2)
    state = {}
    messages = list(court_service.scheduled_notices(store, state, TODAY))
    check("One question per unresolved delivery", len(messages) == 2 and
          all(m["summary"].count("？") == 1 for m in messages) and not list(court_service.scheduled_notices(store, state, TODAY)))


def _signed_changes(check, tmp):
    from notice_reader_checks import TODAY
    store = case_state.CaseStateStore(tmp / "signed-cancel")
    court, state = channel_adapters.CourtOnlineAdapter(), {}
    docs = []
    for n, text in enumerate((
        "传票。应到时间2026年3月24日九时。请在庭审前两日上传证据清单。",
        "原定2026年3月24日开庭，现决定中止审理。",
        "支付令。债务人如有异议，应自收到本令之日起十五日内向法院书面提出。",
    )):
        path = tmp / f"change{n}.pdf"
        _write(path, text)
        docs.append(dict(case_no="synthetic", delivery_id=f"change{n}", is_signed=True, served_at=DAY,
                         doc_name="示例文书", local_file=str(path)))
    with patch.dict(os.environ, LEGAL_CASES_ROOT=str(tmp)):
        court_service.intake_notifications(court, store, docs[:1], state)
        alerts = court_service.intake_notifications(court, store, docs[1:], state)
        alerts.extend(court_service.intake_notifications(court, store, docs[1:], state))
        alerts.extend(court_service.scheduled_notices(store, state, TODAY))
    message = watch.build_notification(deadlines=[], bounces=[], replies=[], weekly=False, court_alerts=alerts)
    check("Signed file, scheduler and final message agree", len(alerts) == 2 and message.count("另行通知") == 1
          and message.count("清偿债务") == 1 and "书面异议" in message and "2026-03-17" in message)
    check("No active linked evidence after cancellation", [r["duty"] for r in store.open_deadlines(DAY)] == ["objection"])
