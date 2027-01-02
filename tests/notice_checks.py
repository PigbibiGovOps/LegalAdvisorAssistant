import isolated_home  # noqa: F401
import datetime as dt
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import approval_store
import case_event_bus as bus
import case_state as cs
import channel_adapters as ca
import deadline_watch as dw
import petition_queue as pq


def blank_alert(rid="sample", step="已办结"):
    return dict(ok=True, record_id=rid, blank_closure=True, closure="blank", has_substantive_notice=False,
                timeline=[{"step": step, "notice": ""}], notice_text="", reply_attachments=[])


def write_pdf(path, text=""):
    import pymupdf
    with pymupdf.open() as doc:
        doc.new_page().insert_text((32, 55), text, fontname="china-s")
        doc.save(path)


def _closures(check, tmp):
    row = dict(petition_no="XF-DEMO-A", record_id="one", status="已办结", target_organ="示例局",
               summary="请核查空白办结", closed_at="2026-01-01")
    snap = {"ok": True, "petitions": [row]}
    prev = {"petitions": [dict(row, status="办理中")]}
    pet = mock.Mock()
    pet.fetch_petition_detail.return_value = dict(blank_alert("one"), notice_text="已出具书面意见")
    alerts = dw._enrich_blank_closure_alerts(pet, snap, ca.PetitionAdapter.summarize_petition_updates(snap, prev))
    store = cs.CaseStateStore(tmp / "reply")
    store.create(case_id="demo", title="示例", case_refs={"query_code": row["petition_no"]})
    bus.ingest_watch_events(store, petition_alerts=alerts)
    false_alert = {"tag": "空白办结", "summary": "空白办结", "case_ref": "XF-DEMO-B"}
    with mock.patch.object(dw, "enqueue_non_tier1_followup", return_value={"ok": True}) as enqueue:
        dw.run_plan_a_silent_autonomy(alerts + [false_alert], {}, store=approval_store.ApprovalStore(tmp / "auto"),
                                      policy_path=Path(__file__).parents[1] / "config/autonomy.example.json")
    msg = dw.build_notification(deadlines=[], replies=[], bounces=[], petition_alerts=alerts, weekly=False) or ""
    check("Notice 1: text beats a conflicting blank flag, no tag-only autonomy, review preserved",
          "已出具书面意见" in msg and "空白办结" not in msg and not enqueue.called
          and [(d["date"], d["nominal"], d["due"]) for d in store.open_deadlines()]
          == [("2026-01-30", "2026-01-31", "2026-02-02")])
    detail = ca.PetitionAdapter.parse_gd_detail_lines(["办理进度：", "办理时间：已办结", "告知内容：",
                                                      "办理相关附件：处理意见.pdf", "主要诉求：空白办结"])
    incomplete = ca.PetitionAdapter.parse_gd_detail_lines(["办理进度：", "办理时间：已办结"])
    state_path = tmp / "old-blank"
    state_path.write_text(json.dumps({"retry_case_events": [{"event_type": "petition_blank_closure",
                                                            "summary": "空白办结"}]}))
    retry = dw.load_notify_state(state_path)["retry_case_events"][0]
    check("Notice 1: inline reply attachment and incomplete page cannot prove blank",
          retry["event_type"] == "petition_update" and not detail["blank_closure"] and detail["reply_attachments"] == ["处理意见.pdf"]
          and not incomplete["blank_closure"])
    proc_row = dict(petition_no="XF-DEMO-PROC", record_id="proc1", status="已办结/已答复", target_organ="示例局",
                    summary="关于示例事项的反映", closed_at="2026-12-29")
    proc_snap = {"ok": True, "petitions": [proc_row]}
    proc_prev = {"petitions": [dict(proc_row, status="办理中")]}
    proc_pet = mock.Mock()
    proc_pet.fetch_petition_detail.return_value = dict(
        blank_alert("proc1"), blank_closure=False, has_substantive_notice=True,
        notice_text="2026年11月2日您提出的信访事项，根据《信访工作条例》的有关规定，本机关予以受理，并将在60日内作出书面答复，请耐心等待，并配合办理。特此告知。",
    )
    with mock.patch("ai_page_helper._call_gemini_json", return_value={"kind": "procedural", "reason": "仅受理告知，无实质处理意见"}):
        proc_alerts = dw._enrich_blank_closure_alerts(proc_pet, proc_snap, ca.PetitionAdapter.summarize_petition_updates(proc_snap, proc_prev))
    proc_store = cs.CaseStateStore(tmp / "proc")
    proc_store.create(case_id="demo-proc", title="示例程序件", case_refs={"query_code": proc_row["petition_no"]})
    bus.ingest_watch_events(proc_store, petition_alerts=proc_alerts)
    check("Notice 1: procedural acceptance notice never creates a 30-day review deadline",
          len(proc_alerts) == 1 and proc_alerts[0].get("closure") == "pseudo_closure"
          and proc_alerts[0].get("notify_immediate") is False
          and not any("复查" in d.get("name", "") for d in proc_store.open_deadlines()),
          (proc_alerts, proc_store.open_deadlines()))
    with mock.patch("ai_page_helper._call_gemini_json", return_value={"kind": "unclear", "reason": "文本过短无法判定"}):
        unclear_alerts = dw._enrich_blank_closure_alerts(proc_pet, proc_snap, ca.PetitionAdapter.summarize_petition_updates(proc_snap, proc_prev))
    unclear_store = cs.CaseStateStore(tmp / "unclear")
    unclear_store.create(case_id="demo-unclear", title="示例待核件", case_refs={"query_code": proc_row["petition_no"]})
    bus.ingest_watch_events(unclear_store, petition_alerts=unclear_alerts)
    check("Notice 1: unclear petition notice marks review_period and avoids fabricating a 30-day deadline",
          len(unclear_alerts) == 1 and unclear_alerts[0].get("review_period") is True
          and not any("复查" in d.get("name", "") for d in unclear_store.open_deadlines()),
          (unclear_alerts, unclear_store.open_deadlines()))


def _queued(check, tmp):
    path = tmp / "legacy_queue"
    summary = "空白办结程序违规督办：XF-DEMO-A"
    pq.enqueue_petition(region="guangdong", target_organ="示例局", summary=summary, payload={}, queue_path=path)
    pet = mock.Mock()
    pet.fetch_petitions.side_effect = AssertionError("No list scan")
    pet.fetch_petition_detail.side_effect = [TimeoutError(), dict(blank_alert("one"), reply_attachments=["答复.pdf"])]
    notes = []

    def run(day=20):
        pq._dispatch_prepared(queue_path=path, adapter_factory=lambda _: pet, notify_state_path=tmp / "ns",
                                  now=dt.datetime(2026, 12, day, 21), notify_fn=lambda msg: notes.append(msg) or True,
                                  store=approval_store.ApprovalStore(tmp / "st"))

    with mock.patch("petition_closures.search", return_value=("one", "已办结")), \
         mock.patch.object(pq, "_attempt_queued", return_value=("sample", {"allowed": True, "ok": True})) as sent:
        run()
        pending = bool(pq.list_queue(status="QUEUED", queue_path=path))
        run(21)
    check("Notice 1: legacy complaint waits on error and is withdrawn on attachment",
          pending and not sent.called and not pq.list_queue(status="QUEUED", queue_path=path)
          and not notes and not pet.fetch_petitions.called)


def _retry(check, tmp):
    cursor = tmp / "petitions"
    old = {"ok": True, "petitions": []}
    cursor.write_text(json.dumps(old))
    rows = [dict(record_id=str(i), petition_no=f"XF-DEMO-{i}", status="已办结") for i in range(4)]
    pet = mock.Mock()
    pet.fetch_petitions.return_value = {"ok": True, "petitions": rows}
    state = {}
    failed = True

    def lookup(key):
        if failed and key == "3":
            raise TimeoutError()
        return dict(ok=True, has_substantive_notice=True, notice_text="答复" + key)

    def poll():
        return dw.fetch_petition_alerts(adapter=pet, cursor_file=cursor, notify_state=state)

    pet.fetch_petition_detail.side_effect = lookup
    first, _, quiet = poll()
    second, _, warning = poll()
    saved = json.loads(cursor.read_text())["petitions"]
    retained = len(saved) == 4 and saved[-1].get("detail_pending") == "new"
    failed = False
    last, _, _ = poll()
    check("Notice 16: fourth closure failure keeps pending row, remains quiet, retries unchanged status",
          len(first) == 3 and not second and not quiet and not warning and retained and any("答复3" in x["summary"] for x in last)
          and not poll()[0] and state["_poll_ok"]["petition"])


def _deadlines(check, tmp):
    import telegram_agy_bridge as bridge
    store = cs.CaseStateStore(tmp / "obligations")
    store.create(case_id="two", title="示例事项")
    day = dt.datetime.now(dw.TZ).date().isoformat()
    for action in ("举证", "缴费"):
        store.add_deadline("two", name=action, date=day)
    state_path = tmp / "dismissals"
    state_path.write_text(json.dumps({"dismissed_deadlines": ["*|上诉", "*|举证"], "replies": ["keep"]}))
    rows = store.open_deadlines()
    merged = dw.merge_and_dedupe_deadlines([dict(date=day, days_left=0, summary="示例事项 · 举证")], rows)
    notes = []

    def done(arg):
        bridge.handle_message({"chat": {"id": 1}, "text": "/done " + arg}, allowed_chat_id="1", state={},
                              workspace=tmp, agy_bin="unused", model=None, mode=None, extra_dirs=[],
                              send_text_fn=lambda c, text: notes.append(text), case_state_dir=store.base_dir,
                              ledger_path=tmp / "none", approval_store=approval_store.ApprovalStore(tmp / "st"))

    with mock.patch.dict(os.environ, DEADLINE_NOTIFY_STATE_FILE=str(state_path)):
        done("示例事项")
        done("上诉")
        open_before = store.open_deadlines()
        done("缴费")
    state = dw.load_notify_state(state_path)
    check("Notice 8: ambiguous and unmatched done ask, unique done closes only its own stable ID",
          len(merged) == len(open_before) == len(dw.filter_new_urgent_deadlines(merged, {})) == 2
          and all("哪一件" in n for n in notes[:2]) and store.open_deadlines() == rows[:1]
          and state["replies"] == ["keep"] and not dw._is_deadline_dismissed(rows[0], state)
          and not dw._is_deadline_dismissed(dict(summary="乙案 · 上诉", date="2028-01-01"), state))


def _delivery(check, tmp):
    rows = [dict(date="2026-01-01", days_left=0, summary=f"事项{i} · 举证") for i in range(8)]
    items = [dict(subject=f"邮件{i}", preview=f"短信{i}", summary=f"通知{i}") for i in range(8)]
    msg = dw.build_notification(deadlines=dw.filter_new_urgent_deadlines(rows, {}), bounces=items, replies=items,
                                sms_alerts=items, court_alerts=items, weekly=False)
    check("Notice 9: three full duties and one sentence for all other urgent duties",
          msg.count("的证据") == 3 and msg.count("提交证据") == 5 and len(msg.splitlines()) == 4)
    path = tmp / "delivery"
    argv = ["deadline_watch.py", "--force", "--case-state-dir", str(tmp / "empty"), "--ledger", str(tmp / "missing"),
            "--check-womail"]
    env = {"DEADLINE_NOTIFY_STATE_FILE": str(path), "PROACTIVE_CONTEXT_FILE": str(tmp / "context"),
           "DEADLINE_WATCH_AI_POLISH": "on"}
    mail = mock.Mock()
    mail.check_inbox_updates.return_value = dict(ok=True, replies=items, mail_cursor={"last_uid": 8})
    with mock.patch.dict(os.environ, env), mock.patch("sys.argv", argv), \
         mock.patch.object(dw.ca, "WoMailAdapter", return_value=mail), mock.patch.object(dw, "run_daily_autonomous_planner"), \
         mock.patch.object(dw.notice_voice.aph, "_call_gemini_json", return_value={"messages": []}), \
         mock.patch.object(dw, "send_telegram", side_effect=[False, True]) as send:
        dw.main()
        retained = not path.exists()
        dw.main()
    check("Notice 9: AI skip and rejected send cannot acknowledge mail",
          retained and send.call_count == 2 and "邮件2" in send.call_args.args[2] and len(dw.load_notify_state(path)["pending_lines"]) == 5
          and len(dw.load_notify_state(path)["replies"]) == 8)


def _chunks(check, tmp):
    path = tmp / "chunked-state"
    argv = ["deadline_watch.py", "--force", "--case-state-dir", str(tmp / "empty"), "--ledger", str(tmp / "missing"),
            "--check-womail", "--no-ai-polish"]
    env = {"DEADLINE_NOTIFY_STATE_FILE": str(path), "PROACTIVE_CONTEXT_FILE": str(tmp / "context"),
           "TELEGRAM_BOT_TOKEN": "unused", "TELEGRAM_CHAT_ID": "unused"}
    mail = mock.Mock()
    items = [dict(subject=f"示例{i}" + "甲" * 60) for i in range(8)]
    mail.check_inbox_updates.return_value = dict(ok=True, replies=items)
    accepted = []

    def send(token, method, payload, **options):
        accepted.append(payload["text"])
        return {"ok": len(accepted) != 2}

    with mock.patch.dict(os.environ, env), mock.patch("sys.argv", argv),          mock.patch.object(dw.ca, "WoMailAdapter", return_value=mail), mock.patch.object(dw, "run_daily_autonomous_planner"),          mock.patch.object(dw.tg, "MAX_TG_LEN", 160), mock.patch.object(dw.tg, "tg_call", side_effect=send):
        try:
            dw.main()
        except RuntimeError:
            pass
        retained = not path.exists() and len(accepted) == 2
        dw.main()
    check("Notice 9: a rejected second Telegram chunk leaves the batch replayable",
          retained and "示例2" in "".join(accepted[2:]) and "示例7" in str(dw.load_notify_state(path)["pending_lines"]) and len(dw.load_notify_state(path)["replies"]) == 8)


def _transactions(check, tmp):
    import threading

    store = cs.CaseStateStore(tmp / "transactions")
    other = cs.CaseStateStore(store.base_dir)
    store.create(case_id="case", title="示例")
    writing, resume = threading.Event(), threading.Event()
    original = store._write

    def pause(data):
        writing.set()
        resume.wait(3)
        return original(data)

    with mock.patch.object(store, "_write", side_effect=pause):
        one = threading.Thread(target=store.add_event, args=("case",), kwargs=dict(event_type="test", summary="测试"))
        two = threading.Thread(target=other.add_deadline, args=("case",), kwargs=dict(name="举证", date="2027-01-01"))
        one.start()
        writing.wait(2)
        two.start()
        two.join(0.15)
        resume.set()
        one.join(2)
        two.join(2)
    check("Notice 10: concurrent event and deadline survive", len(store.get("case")["events"]) == 2
          and len(store.open_deadlines()) == 1)
    path = tmp / "queue"

    def add(summary):
        pq.enqueue_petition(region="guangdong", target_organ="示例局", summary=summary, payload={}, queue_path=path)

    def dispatch(*args):
        add("B")
        return "sample", {"ok": True, "allowed": True}

    add("A")
    with mock.patch.object(pq, "_attempt_queued", side_effect=dispatch):
        pq._dispatch_prepared(queue_path=path, adapter_factory=lambda _: None, notify_state_path=tmp / "state",
                                  now=dt.datetime(2026, 12, 20, 21), store=approval_store.ApprovalStore(tmp / "st"))
    check("Notice 10: enqueue while remote dispatch waits survives", [x["summary"] for x in pq.list_queue(
        status="QUEUED", queue_path=path)] == ["B"])


def _service(check, tmp):
    root = tmp / "documents"
    store = cs.CaseStateStore(tmp / "service")
    store.create(case_id="court", title="示例")
    court = ca.CourtOnlineAdapter()
    path = tmp / "notice.pdf"
    write_pdf(path, "补正通知书。请在收到后七日内补正材料。")
    delivery = dict(is_signed=True, sign_status="已签收", doc_name="补正通知书", delivery_id="sample")

    def intake(**extra):
        return court.intake_signed_delivery_file(case_id="court", delivery=dict(delivery, **extra),
                                                 file_path=path, cases_root=root, state_dir=store.base_dir)

    missing = intake()
    early = intake(sent_at="2026-01-01")
    known = intake(sent_at="2026-01-01", served_at="2026-01-03 10:20:00", signed_at="2026-01-05")
    check("Notice 6: archive without invented date, no estimate from send, replace with actual service",
          not missing["service_date"] and not missing["deadline"] and Path(missing["archived_files"][0]).is_file()
          and not early["deadline"] and not early["provisional_deadline"] and early["review_message"]
          and known["deadline"]["nominal"] == "2026-01-10" and known["deadline"]["due"] == "2026-01-12"
          and [d["date"] for d in store.open_deadlines()] == ["2026-01-09"]
          and "served_at=2026-01-03 10:20:00" in store.open_deadlines()[0]["source"])
    state = {"court_intaked": ["legacy"]}
    import hashlib
    cid = "court-" + hashlib.sha1(b"demo").hexdigest()[:10]
    store.create(case_id=cid, title="示例")
    store.add_deadline(cid, name=known["deadline"]["label"] + "（补正通知书）", date="2026-01-20",
                       source="court_online:service_date=2026-01-13")
    snap = dict(ok=True, cases=[], filings=[], notices=[], deliveries=[
        dict(delivery, case_no="demo", delivery_id="legacy", local_file=str(path))])
    with mock.patch.dict(os.environ, LEGAL_CASES_ROOT=str(root)), mock.patch.object(court, "fetch_cases", return_value=snap):
        def poll():
            return dw.fetch_court_alerts(adapter=court, notify_state=state, cursor_file=tmp / "court",
                                         case_store=store)[0]
        first = poll()
        pending = store.get(cid)["deadlines"][0]
        repeat = poll()
        snap["deliveries"][0].update(signed_at="2026-01-02")
        corrected = poll()
    check("Notice 6: legacy receipt still asks immediately and a later date resolves it",
          any("告诉我实际送达日期" in a["summary"] for a in first) and not repeat
          and not pending["date"] and pending["previous_date"] == "2026-01-20"
          and len(store.get(cid)["deadlines"]) == 1 and any("2026-01-09" in a["summary"] for a in corrected))


def _invalid_pdf(check, tmp):
    store = cs.CaseStateStore(tmp / "invalid")
    store.create(case_id="demo", title="示例")
    path = tmp / "login.pdf"
    path.write_bytes(b"<html>login</html>")
    refused = False
    try:
        ca.CourtOnlineAdapter().intake_signed_delivery_file(
            case_id="demo", delivery=dict(doc_name="判决书", is_signed=True, signed_at="2026-01-01"),
            file_path=path, cases_root=tmp / "bad-root", state_dir=store.base_dir)
    except (ValueError, ca.AdapterError):
        refused = True
    check("Notice 18: no evidence or deadline from a login page", refused
          and not store.get("demo")["evidence"] and not store.open_deadlines())


def _feed(check, tmp):
    cursor = tmp / "broken"
    old = {"ok": True, "deliveries": [{"delivery_id": "demo"}]}
    cursor.write_text(json.dumps(old))
    state = {}
    adapter = SimpleNamespace(fetch_cases=lambda **kw: dict(ok=True, filings=[], cases=[], notices=[]))
    results = [dw.fetch_court_alerts(adapter=adapter, cursor_file=cursor, notify_state=state)[2] for _ in range(2)]
    check("Notice 17: missing delivery feed retains previous cursor and silently retries",
          json.loads(cursor.read_text()).get("deliveries") == old["deliveries"] and results == [
              None, None] and not state["_poll_ok"]["court_online"])


def _court_pages(check, tmp):
    import court_feeds as feeds
    paths = ("/yzw-zxfw-lafw/api/v3/layy", "/yzw-zxfw-ajfw/api/v1/ajlist", "/message", "/sdfw/getSdList")
    collector = feeds.CourtFeeds()

    def receive(endpoint, rows, total, status=200):
        collector.observe(SimpleNamespace(url="https://zxfw.court.gov.cn/yzw/" + endpoint, status=status,
                                          json=lambda: {"data": {"list": rows, "total": total}}))

    for path in paths[:-1]:
        receive(path, [], 0)
    receive(paths[-1], [{"sdbh": str(n)} for n in range(100)], 101)
    partial = not collector.complete()
    page = mock.Mock()
    page.locator.return_value.first.click.side_effect = lambda **kw: receive(paths[-1], [{"sdbh": "last"}], 101)
    collector.paginate(page, "文书送达")
    complete = collector.complete()
    receive(paths[-1], [], 0, status=500)
    check("Notice 17: verified empty datasets, page beyond 100 and HTTP failure", partial and complete
          and collector.rows["deliveries"][-1]["sdbh"] == "last" and not collector.complete())
    request = mock.Mock()
    body = request.get.return_value.body
    real = tmp / "real.pdf"
    write_pdf(real)
    body.side_effect = [real.read_bytes(), b"%PDF-1.4\n%%EOF", real.read_bytes()]
    dest = Path(feeds.stage_pdf(request, "unused", tmp, {"sdbh": "sample"}))
    dest.write_bytes(b"<html>login</html>")
    with_error = False
    try:
        feeds.stage_pdf(request, "unused", tmp, {"sdbh": "sample"})
    except ValueError:
        with_error = True
    feeds.stage_pdf(request, "unused", tmp, {"sdbh": "sample"})
    import court_service
    record = dict(local_file=str(dest), archived_file=str(real), delivery_id="sample")
    cache = court_service.finish_staging([record], tmp)
    reused = feeds.stage_pdf(request, "unused", tmp, {"sdbh": "sample"}, cache)
    check("Notice 18: reject truncated download and refetch corrupt cache",
          with_error and not dest.exists() and reused == str(real) and feeds.check_pdf(real))


class _Mailbox:
    validity = 11
    count = 90
    fail = None

    def login(self, *args):
        pass

    def select(self, *args, **kw):
        return "OK", []

    def response(self, key):
        return key, [str(self.validity).encode()]

    def uid(self, op, *args):
        if op == "SEARCH":
            if args[1] == "SINCE" and self.validity == 13:
                return "OK", [b""]
            return "OK", [b" ".join(str(i).encode() for i in range(1, self.count + 1))]
        uid, fields = args
        if int(uid) == self.fail:
            return "NO", []
        return "OK", [(b"RFC822.SIZE 23", b"From: office@example.gov.cn\r\nSubject: test-" + uid + b"\r\n\r\n")]


def _mail(check, tmp):
    from adapters import womail

    mail = ca.WoMailAdapter()
    box = _Mailbox()
    state = {"replies": ["office@example.gov.cn|test-90|"]}
    path = tmp / "mail-state"
    config = dict(imap_host="example.invalid", imap_port=0, user="", auth_code="")
    with mock.patch.object(mail, "_smtp_config", return_value=config), \
         mock.patch.object(mail, "_check_inbox_via_webmail", return_value={"ok": False}), \
         mock.patch.object(womail.imaplib, "IMAP4_SSL") as factory, \
         mock.patch.dict(os.environ, AI_INBOX_TRIAGE="off"):
        factory.return_value.__enter__.return_value = box
        first = dw.fetch_womail_alerts(state, adapter=mail)[1]
        dw.save_notify_state(path, state)
        state = dw.load_notify_state(path)
        box.count = 123
        box.fail = 109
        failed = dw.fetch_womail_alerts(state, adapter=mail)[1]
        last = state.get("mail_cursor", {}).get("last_uid")
        box.fail = None
        new = dw.fetch_womail_alerts(state, adapter=mail)[1]
        quiet = dw.fetch_womail_alerts(state, adapter=mail)[1]
        box.validity, box.count = 12, 2
        changed = dw.fetch_womail_alerts(state, adapter=mail)[1]
        box.validity, box.count = 13, 300
        rollover = dw.fetch_womail_alerts(state, adapter=mail)[1]
        box.count += 1
        latest = dw.fetch_womail_alerts(state, adapter=mail)[1]
    check("Notice 19: bounded migration, failed page retry, UID burst, rollover",
          len(first) == 14 and len(failed) == 32 and last == 123 and failed[0]["subject"] == "test-91"
          and [item["subject"] for item in new] == ["test-109"]
          and not quiet and len(changed) == 2 and state["mail_cursor"]["uidvalidity"] == 13
          and not rollover and [item["subject"] for item in latest] == ["test-301"])


def _night(check, tmp):
    import sms_daily_advisor as daily
    then = dt.datetime(2026, 12, 20, 21)
    stamp = int(then.timestamp() * 1000)
    rows = [dict(text=text, ts_ms=stamp + 3600000 + i) for i, text in enumerate(
        ["【12368】电子送达，请查收判决书", "检察院来函", "12309", "送达回证", "裁定书", "判决书", "12368 验证码"])]
    fixed, _ = dw.filter_legal_sms_messages(rows, since_ms=stamp)
    path = tmp / "sms"
    path.write_text(json.dumps({"last_ts_ms": stamp}))
    messages = []
    env = {"AI_SMS_TRIAGE": "off"}
    with mock.patch.object(daily.sr, "is_sms_relay_configured", return_value=True), \
         mock.patch.object(daily, "fetch_today_sms_messages", return_value=rows):
        def run(send):
            daily.run_daily_sms_advisor(cursor_file=path, now=then + dt.timedelta(days=1), env=env, send_fn=send)
        run(lambda _: False)
        retained = json.loads(path.read_text())["last_ts_ms"] == stamp
        run(messages.append)
        run(messages.append)
    check("Notice 20: after-hours service survives midnight and rejected send, OTP excluded",
          len(fixed) == 6 and retained and len(messages) == 2 and "判决书" in str(messages) and "验证码" not in str(messages))


def _event_wakeup(check, tmp):
    import followup_store as fs
    now = 1_800_000_000
    later = now + 5 * 86400
    far = now + 10 * 86400
    fu_path = tmp / "wake_followups.json"
    with mock.patch.dict(os.environ, FOLLOWUPS_FILE=str(fu_path)):
        with fs.transaction() as data:
            r1 = fs.add(data, kind="work", goal="示例主案件跟进", at=later, every_days=7,
                        case_id="demo-case-a", now=now)
            r2 = fs.add(data, kind="work", goal="等关联案件出裁定后继续", next="盯紧 demo-case-a 裁定落地后联动立案",
                        at=far, case_id="demo-case-b", now=now)
            r3 = fs.add(data, kind="work", goal="无关案件", at=later, case_id="demo-case-z", now=now)
            r4 = fs.add(data, kind="remind", goal="示例提醒", at=later, case_id="demo-case-a", now=now)
            r5 = fs.add(data, kind="work", goal="系统自建", at=later, case_id="demo-case-a", source="bot", now=now)
            for item in (r1, r2, r3, r4, r5):
                item["pending_notices"] = []
                item["announced_revision"] = item["revision"]
        store = cs.CaseStateStore(tmp / "wake_cases")
        store.create(case_id="demo-case-a", title="示例主案件", case_refs={"query_code": "XF-WAKE-01"})
        summary = bus.ingest_watch_events(
            store,
            petition_alerts=[{
                "petition_no": "XF-WAKE-01",
                "status": "已出具答复",
                "target_organ": "示例局",
                "summary": "已出具书面答复意见",
            }],
        )
        woken_dry = dw._wake_case_followups(summary, [], dry_run=True)
        with mock.patch.object(fs.time, "time", return_value=now):
            woken = dw._wake_case_followups(summary, [], dry_run=False)
            woken_again = dw._wake_case_followups(summary, [], dry_run=False)
        items = {item["number"]: item for item in fs.read()["items"]}
    check("Notice 21: watch event wakes matching direct and cross-case active owner work silently",
          summary.get("affected_case_ids") == ["demo-case-a"]
          and woken_dry == []
          and woken == [1, 2]
          and woken_again == []
          and items[1]["next_at"] == now + 60 and items[1]["slot_at"] == later
          and items[2]["next_at"] == now + 60 and items[2]["slot_at"] == far
          and items[1]["pending_notices"] == [] and items[2]["pending_notices"] == []
          and items[1]["announced_revision"] == items[1]["revision"]
          and items[3]["next_at"] == later and items[4]["next_at"] == later and items[5]["next_at"] == later,
          (summary.get("affected_case_ids"), woken_dry, woken, woken_again,
           {k: (v["next_at"], v["slot_at"], v["pending_notices"]) for k, v in items.items()}))


def run_notice_checks(check, tmp):
    import scan_checks
    scan_checks.run(check, tmp)
    import gd_ysqgk_checks
    gd_ysqgk_checks.run(check, tmp)
    import feed_window_checks
    feed_window_checks.run(check, tmp)
    from watch_partial_checks import run_partial_checks
    run_partial_checks(check, tmp)
    for run in (_closures, _queued, _retry, _deadlines, _delivery, _chunks, _transactions, _service, _invalid_pdf,
                _feed, _court_pages, _mail, _night, _event_wakeup):
        run(check, tmp)
