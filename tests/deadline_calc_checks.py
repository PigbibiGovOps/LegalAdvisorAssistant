import isolated_home  # noqa: F401  (must stay first)
from contextlib import redirect_stdout, redirect_stderr
import datetime as dt
import io
import json
import os
import sys
from unittest.mock import patch

import case_event_bus as bus
import case_state
import channel_adapters
import court_service
import deadline_watch
import intake_official_doc
import legal_deadlines as ld
import pack_evidence as pack
from notice_checks import write_pdf


def _dates(check):
    for rule, start in [("civil_appeal", "2026-09-16"), ("admin_litigation", "2026-04-01")]:
        result = ld.deadline_for(rule, start)
        check("DL holiday " + rule, result["due"] == "2026-10-08" and result["nominal"] == "2026-10-01"
              and result["act_by"] == "2026-09-30" and result["who"] == "owner" and "交邮" in result["note"])
    check("DL working weekend", ld.deadline_for("civil_appeal", "2026-09-25")["due"] == "2026-10-10")
    check("DL leap anniversary", ld.deadline_for("labor_arbitration", "2023-03-01")["due"] == "2024-03-01")
    check("DL leap clamp", ld.deadline_for("labor_arbitration", "2024-02-29")["nominal"] == "2025-02-28")
    for kind in ("years", "months", "working", "natural"):
        out = io.StringIO()
        with patch.object(sys, "argv", ["ld", "--start", "2027-12-28", "--kind", kind, "--days", "7"]), redirect_stdout(out):
            rc = ld.main()
        check("DL uncovered " + kind, rc == 0 and ("2034" if kind == "years" else "2028") in json.loads(out.getvalue())["calendar_warning"])
    check("DL empty calendar", "calendar_warning" in ld.custom_deadline("2026-01-02", 3, calendar=ld.Calendar()))
    for n, due in [(3, "2026-10-09"), (5, "2026-10-12"), (7, "2026-10-14"), (10, "2026-10-19")]:
        res = ld.custom_deadline("2026-09-29", n, reconsideration=True)
        check(f"DL article 88 days={n}", res["kind"] == "working" and res["due"] == due and "88" in res["basis"])
    check("DL ordinary 10 days", ld.custom_deadline("2026-09-29", 10)["due"] == "2026-10-09")


def _presets(check):
    two = ld.deadline_for("failure_to_act", "2026-08-01")
    check("DL two distinct stages", two["organ"]["due"] == "2026-10-08" and two["organ"]["who"] == "organ"
          and two["nominal"] == "2027-04-08" and two["who"] == "owner")
    for rule in ("labor_arbitration", "execution_application", "general_limitation"):
        check("DL restart " + rule, "重新计算" in ld.deadline_for(rule, "2026-03-01")["note"])
    expected = {"civil_retrial": "216", "admin_retrial": "110", "defence": "128", "labor_award_suit": "50",
                "preservation_to_suit": "104", "state_compensation": "39", "work_injury": "17",
                "market_complaint_accept": "14", "reconsideration_simplified": "62",
                "reconsideration_decision": "62", "reconsideration_extension": "62"}
    for rule, article in expected.items():
        check("DL basis " + rule, article in ld.deadline_for(rule, "2026-01-08")["basis"])
    check("DL market update", "第15" in ld.deadline_for("market_complaint_accept", "2026-04-15")["basis"])


def _callers(check, tmp):
    for hint, date in [("十五日内上诉", "2026-09-30"), ("本机关15日内答复", "2026-10-08")]:
        dl = bus.extract_deadline_from_hint(hint, start_date=dt.date(2026, 9, 16))
        check("DL hint " + hint, dl and dl["date"] == date and dl["due"] == "2026-10-08")
    organ = bus.extract_deadline_from_hint("复议机关七日内作出决定", start_date=dt.date(2026, 9, 29))
    check("DL review hint", organ["kind"] == "working" and organ["date"] == "2026-10-14" and organ["who"] == "organ")
    store = case_state.CaseStateStore(tmp / "state")
    store.create(case_id="example", title="示例案")
    doc = tmp / "notice.txt"
    doc.write_text("测试")
    intake_official_doc.intake_official_document(case_id="example", file_paths=[doc], doc_type="other",
                                                service_date="2026-09-16", custom_days=15, cases_root=tmp,
                                                state_dir=store.base_dir)
    argv = ["cs", "deadline-rule", "--case-id", "example", "--rule", "reconsideration_decision", "--start", "2026-08-02"]
    with patch.object(sys, "argv", argv), patch.object(case_state, "CaseStateStore", return_value=store), redirect_stdout(io.StringIO()):
        case_state.main()
    items = store.open_deadlines("2026-10-01")
    check("DL stored dates", [d["date"] for d in items] == ["2026-09-30", "2026-10-08"]
          and all(d["due"] == "2026-10-08" for d in items))
    text = deadline_watch.build_notification(deadlines=items, bounces=[], replies=[], weekly=False)
    check("DL guard both dates", "2026-10-08" in text and "2026-09-30" in text and "超期" not in text)
    organ_msg = deadline_watch.build_notification(deadlines=items[1:], bounces=[], replies=[], weekly=True)
    check("DL organ follows due", organ_msg is None)


def _daily(rows):
    return deadline_watch.build_notification(deadlines=rows, bounces=[], replies=[], weekly=False)


def _judgment(check, tmp):
    store = case_state.CaseStateStore(tmp / "judgments")
    court = channel_adapters.CourtOnlineAdapter()
    pdf = tmp / "judgment.pdf"
    write_pdf(pdf, "一审民事判决书")
    delivery = dict(is_signed=True, doc_name="判决书", case_no="example", delivery_id="sample",
                    served_at="2026-09-16 10:00:00", local_file=str(pdf))
    with patch.dict(os.environ, LEGAL_CASES_ROOT=str(tmp / "archive")):
        alert, = court_service.intake_notifications(court, store, [delivery], {})
    row, = store.open_deadlines("2026-09-30")
    stored, = store.get(row["case_id"])["deadlines"]
    check("DL signed judgment stores both dates", stored["date"] == stored["act_by"] == "2026-09-30"
          and stored["due"] == "2026-10-08" and stored["nominal"] == "2026-10-01"
          and stored["who"] == "owner" and "171" in stored["basis"])
    state = {}

    def fresh(day):
        return deadline_watch.filter_new_urgent_deadlines(store.open_deadlines(day), state)

    check("DL judgment reminders follow action day", not fresh("2026-09-26") and fresh("2026-09-27")
          and not fresh("2026-09-29") and fresh("2026-09-30") == [row] and row["days_left"] == 0)
    for text in (alert["summary"], _daily([row]), store.render_digest_markdown(today="2026-09-30")):
        check("DL judgment names legal last day", "2026-09-30" in text and "法定最后一天是 2026-10-08" in text)
    _ledger(check, store, row)


def _ledger(check, store, row):
    ledger = dict(summary=row["summary"], date="2026-10-08", days_left=8)
    other = dict(row, deadline_id="different", name="缴费", summary="example · 缴费")
    merge = deadline_watch.merge_and_dedupe_deadlines
    for day in ("2026-09-30", "2026-10-01", "2026-10-08"):
        match = dict(ledger, date=day, summary="民事诉讼 · " + ledger["summary"])
        combined = merge([match], [row, other])
        check("DL ledger keeps both IDs and the calculated dates " + day,
              combined == [dict(row, summary=match["summary"]), other])
    store.close_deadline(row["case_id"], deadline_id=row["deadline_id"])
    check("DL completed judgment suppresses only its own ledger action",
          merge([ledger], [other], store.closed_deadlines()) == [other])


def _provisional(check, tmp):
    store = case_state.CaseStateStore(tmp / "pending")
    court = channel_adapters.CourtOnlineAdapter()
    pdf = tmp / "pending.pdf"
    write_pdf(pdf, "一审民事判决书")
    delivery = dict(is_signed=True, doc_name="判决书", case_no="pending", delivery_id="pending",
                    sent_at="2026-09-16", local_file=str(pdf))
    state = {}

    def poll():
        with patch.dict(os.environ, LEGAL_CASES_ROOT=str(tmp / "archive")):
            alert, = court_service.intake_notifications(court, store, [delivery], state)
        return alert["summary"]

    initial = poll()
    check("DL pending needs actual service", not store.open_deadlines() and "实际送达日期" in initial)
    delivery.update(served_at="2026-09-25")
    corrected = poll()
    actual, = store.open_deadlines("2026-09-30")
    check("DL correction replaces estimate in place", not actual["provisional"]
          and actual["date"] == actual["due"] == "2026-10-10"
          and actual["days_left"] == 10 and "2026-10-10" in corrected and "2026-10-08" not in corrected)
    store.close_deadline(actual["case_id"], deadline_id=actual["deadline_id"], note="已办妥")
    delivery.update(served_at="2026-09-17")
    poll()
    closed, = store.get(actual["case_id"])["deadlines"]
    check("DL later correction keeps completion", closed["note"] == "已办妥" and not store.open_deadlines()
          and closed["date"] == "2026-09-30" and closed["due"] == "2026-10-08")


def _organ(check, tmp):
    store = case_state.CaseStateStore(tmp / "organ")
    store.create(case_id="answer", title="示例答复")
    doc = tmp / "answer.txt"
    doc.write_text("示例")
    intake_official_doc.intake_official_document(case_id="answer", file_paths=[doc], doc_type="other",
        service_date="2026-09-16", custom_days=15, custom_who="organ", cases_root=tmp, state_dir=store.base_dir)
    row, = store.open_deadlines("2026-09-30")
    check("DL organ does not fire on owner date", row["act_by"] == "2026-09-30"
          and row["date"] == "2026-10-08" and row["days_left"] == 8 and not _daily([row]))
    text = _daily(store.open_deadlines("2026-10-08"))
    check("DL organ due date stays internal", text is None)
    result = bus.ingest_watch_events(store, replies=[dict(subject="来信", date="2026-09-16", body="15日内上诉", service_date="2026-09-16", deadline_hint="15日内上诉")])
    triage = deadline_watch.build_notification(deadlines=[], replies=[], bounces=[], weekly=False,
                                              triage_entries=result["triage_due"])
    check("DL proposal and triage preserve both dates", result["triage_due"][0]["due_date"] == "2026-09-30"
          and all("2026-09-30" in s and "2026-10-08" in s for s in
                  (triage, bus.format_proposals_for_context(result["proposals"]))))


def _legacy(check, tmp):
    store = case_state.CaseStateStore(tmp / "old")
    case = store.create(case_id="old", title="旧案")
    case["court_services"] = {"signed": dict(date="2026-09-16", rule="civil_appeal", text="一审民事判决书")}
    case["deadlines"] = [dict(name="开庭", date="2026-09-30", status="open"),
                         dict(name="上诉", date="2026-10-01", status="open", delivery_key="signed")]
    store._path("old").write_text(json.dumps(case))
    plain, recovered = store.open_deadlines("2026-09-30")
    check("DL old manual date keeps exact reminder", _daily([plain]) == "旧案今天开庭，请按通知出庭。")
    check("DL old court date recoverable without polling", recovered["date"] == "2026-09-30"
          and recovered["due"] == "2026-10-08" and recovered["deadline_id"] != plain["deadline_id"])


def _holiday_events(check, tmp):
    store = case_state.CaseStateStore(tmp / "events")
    store.create(case_id="two", title="示例", case_refs={"case_no": "sample"})
    replies = [dict(subject="来信", case_ref="sample", date=day, body="15日内上诉", service_date=day, deadline_hint="15日内上诉")
               for day in ("2026-09-16", "2026-09-17")]
    bus.ingest_watch_events(store, replies=replies)
    bus.ingest_watch_events(store, replies=replies)
    rows = store.open_deadlines("2026-09-30")
    check("DL distinct events share working dates without collapsing",
          [r["nominal"] for r in rows] == ["2026-10-01", "2026-10-02"]
          and len({r["deadline_id"] for r in rows}) == 2
          and len(deadline_watch.filter_new_urgent_deadlines(rows, {})) == 2)


def _pack(check, tmp):
    def write(specs, output, **kwargs):
        with output.open("wb") as stream:
            stream.truncate(size)

    for slots, size, fails in [(3, 3774873, True), (1, 5033165, True), (4, 3145728, True), (3, 3000000, False)]:
        specs = [f"{k}=test.pdf" for k in list(pack.SLOT_12309_OUTPUT_NAMES)[:slots]]
        out, error = io.StringIO(), ""
        with patch.object(pack, "pack_lossless_pdf", write), patch.object(pack, "pack_email_pdf"), redirect_stdout(out):
            try:
                pack.pack_12309_slots(specs, tmp / "pack")
            except SystemExit as exc:
                error = str(exc)
        check(f"PACK final limits {slots} x {size}", ("[PACK:12309] OK" in out.getvalue()) != fails
              and (not fails or ("application" in error and "total" in error)))


def run(check, tmp):
    with redirect_stderr(io.StringIO()):
        _dates(check)
        _presets(check)
    _callers(check, tmp)
    _judgment(check, tmp)
    _provisional(check, tmp)
    _organ(check, tmp)
    _legacy(check, tmp)
    _holiday_events(check, tmp)
    _pack(check, tmp)
    import money_checks
    money_checks.run(check, tmp)
    import official_duty_checks
    official_duty_checks.run(check, tmp)
