import isolated_home  # noqa: F401
import contextlib
import io
import json
import os
from types import SimpleNamespace
import urllib.parse
from unittest import mock

import channel_adapters as ca
import deadline_watch as dw


def _write(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _msg(**items):
    return dw.build_notification(weekly=False, **dict({"deadlines": [], "bounces": [], "replies": []}, **items))


def _court(check, tmp):
    old = dict(delivery_id="old", case_no="sample", doc_name="旧通知", sent_at="2026-01-01", sign_status="待签收")
    prior = dict(ok=True, status="AUTH_OK", fetched_at=1700000000, deliveries=[old],
                 filings=[dict(id="filing", status="待补充材料")], cases=[dict(case_no="sample", case_status="审理中")],
                 notices=[dict(id="notice", title="旧消息", unread=True)])
    path = _write(tmp / "court-old.json", prior)
    first = dict(delivery_id="new", doc_name="新通知", sign_status="待签收")
    partial = dict(prior, incomplete=["deliveries"], deliveries=[first],
                   cases=prior["cases"] + [dict(case_no="next", title="示例案")])
    adapter = SimpleNamespace(fetch_cases=lambda **kw: partial)
    state_path = _write(tmp / "court-state.json", dict(court_intaked=["older"], configured_channels=["court_online"]))

    def poll():
        state = dw.load_notify_state(state_path)
        alerts, _, notice = dw.fetch_court_alerts(adapter=adapter, cursor_file=path, notify_state=state)
        dw.save_notify_state(state_path, state)
        return _msg(court_alerts=alerts, channel_notices=[notice] if notice else [])

    with mock.patch.object(dw.time, "time", return_value=1800000000) as clock:
        results = [poll()]
        retained = json.loads(path.read_text())["deliveries"]
        partial.update(deliveries=[])
        results.extend([poll(), poll()])
        clock.return_value += 72 * 3600
        results.append(poll())
        partial.update(incomplete=[], deliveries=[old, first])
        results.append(poll())
    warning = "法院的「文书送达」还是没能查全，我会再试。"
    check("Court migration: partial and complete feeds alert once, retain both deliveries, silently retry the missing list",
          retained == [old, first] and results == ["法院已经给示例案分配了案号。\n法院的《新通知》还需要你签收。",
                                                 None, None, None, None])


def _menus(check, tmp):
    snap = dict(ok=True, deliveries=[], cases=[], filings=[], notices=[],
                missing_menus=["notices", "filings"], incomplete=[])
    adapter = SimpleNamespace(portal_url="https://one.example.test", fetch_cases=lambda **kw: snap)
    path = _write(tmp / "menus", dict(ok=True, deliveries=[], cases=[], filings=[], notices=[]))
    state = {}

    def poll():
        return dw.fetch_court_alerts(adapter=adapter, cursor_file=path, notify_state=state)[2]

    notes = [poll(), poll()]
    snap.update(missing_menus=[])
    notes.append(poll())
    snap.update(missing_menus=["notices", "filings"])
    notes.extend([poll(), poll()])
    adapter.portal_url = "https://two.example.test"
    notes.extend([poll(), poll()])
    check("Optional court lists become expected per host after verified empty success",
          notes == [None] * 7 and any("one.example.test/filings" in k for k in state["poll_failures"]))


def _collector(check, tmp):
    import court_feeds
    import advisor_ops

    collector = court_feeds.CourtFeeds()
    root = "https://zxfw.court.gov.cn/yzw/"
    collector.observe(SimpleNamespace(url=root + "sdfw/list", status=200, json=lambda: {
        "data": {"list": [{"sdbh": "a"}, None, {"unexpected": 1}, {"sdbh": "b"}], "total": 4}}))
    collector.observe(SimpleNamespace(url=root + "yzw-zxfw-ajfw/api/v1/ajlist", status=200,
                                      json=lambda: {"data": [{"cah": "sample"}]}))
    check("Court malformed row cannot erase siblings or other lists",
          collector.coverage()["incomplete"] == ["deliveries"] and "deliveries" in collector.odd and collector.complete_list("cases")
          and collector.rows["deliveries"] == [{"sdbh": "a"}, {"sdbh": "b"}])
    court = ca.CourtOnlineAdapter()
    results = dict(ok=True, cases=[], filings=[], deliveries=[dict(doc_name="样本")], notices=[],
                   incomplete=["deliveries"])
    buf = io.StringIO()
    with mock.patch.object(advisor_ops, "maybe_delegate"), \
         mock.patch.object(advisor_ops.ca, "get_adapter", return_value=court), \
         mock.patch.object(court, "fetch_cases", return_value=results), contextlib.redirect_stdout(buf), \
         mock.patch("sys.argv", ["advisor_ops", "check-cases", "--channel", "court_online"]):
        code = advisor_ops.main()
    shown = json.loads(buf.getvalue())
    check("Interactive check-cases prints the available rows and a short note", code == 0
          and shown["deliveries"] == results["deliveries"] and "文书送达" in shown.get("detail", ""))


def _files(check, tmp):
    import court_feeds as feeds
    import pymupdf
    from notice_checks import write_pdf

    path = tmp / "sample-signed.pdf"
    write_pdf(path)
    content = path.read_bytes()
    broken_xref = content.split(b"startxref")[0] + b"startxref\n1\n%%EOF\n"
    with pymupdf.open(stream=broken_xref, filetype="pdf") as repaired:
        check("Repaired complete PDF is valid, empty and truncated data are not",
              repaired.is_repaired and feeds.valid_pdf(broken_xref)
              and not feeds.valid_pdf(content[:-12]) and not feeds.valid_pdf(b""))
    rows = [dict(qdzt="已签收", sdbh=key, wsurl="https://example.test/doc") for key in ("a", "b")]
    request = mock.Mock()
    login = b"<html>login</html>"
    request.get.return_value.body.side_effect = [b"bad", content, content, login, login, login, b"<html>error</html>"]
    first, errors, auth = feeds.downloads(request, tmp / "stage", rows, {})
    second, remaining, _ = feeds.downloads(request, tmp / "stage", rows, {})
    expired = feeds.downloads(request, tmp / "login", rows, {})[2]
    mixed = feeds.downloads(request, tmp / "other", rows, {})[2]
    check("Mixed downloads retain good PDFs, retry the failed one, only unanimous login HTML expires",
          set(first) == {"b"} and errors == {"a"} and not auth and set(second) == {"a", "b"}
          and not remaining and expired and not mixed)
    cursor = _write(tmp / "delivery", {"ok": True, "deliveries": []})
    row = dict(delivery_id="a", doc_name="送达通知", download_failed=True, is_signed=True, sign_status="已签收")
    snap = dict(ok=True, cases=[], filings=[], notices=[], deliveries=[row])
    state = {}
    adapter = SimpleNamespace(fetch_cases=lambda **kw: snap)

    def poll():
        alerts, _, note = dw.fetch_court_alerts(adapter=adapter, notify_state=state, cursor_file=cursor)
        return _msg(court_alerts=alerts, channel_notices=[note] if note else [])

    check("The delivery reaches the owner without repeating the file failure", [poll(), poll(), poll()] == [
        "法院的《送达通知》已发出，请查收。", None, None])


def _petitions(check, tmp):
    import petition_closures as pc
    collection = pc.PetitionList()
    response = SimpleNamespace(url="getTsjyxxList", status=200, json=lambda: {"code": "200", "data": {
        "total": 7, "tsjyxxList": [None, {"recordid": "s", "blzt": 8}, {"recordid": "ok", "blzt": 2}]}})
    collection.observe(response)
    page = mock.Mock()
    page.locator.return_value.first.count.return_value = 0
    collection.paginate(page, 100)
    clean = pc.PetitionList()
    clean.observe(SimpleNamespace(url=response.url, status=200, json=lambda: {
        "code": 200, "data": {"total": 2, "tsjyxxList": [{"recordid": "ok", "blzt": 1}]}}))
    clean.paginate(page, 100)
    check("Petition list reports missing next page and keeps valid rows around malformed entries",
          clean.failed and collection.received and collection.failed and collection.rows == [{"recordid": "ok", "blzt": 2}])
    old = dict(petition_no="old", record_id="old", status="已办结/已答复", closed_at="2026-01-10", target_organ="示例局")
    saved = dict(old, record_id="absent", petition_no="absent", status="办理中", closed_at="")
    cursor = _write(tmp / "old-petitions", dict(ok=True, status="AUTH_OK", count=2, petitions=[old, saved]))
    state = dw.load_notify_state(_write(tmp / "pet-notify", dict(petitions=["old|review30", "absent|close50"])))
    pending = dict(old, record_id="pending", petition_no="pending")
    new = dict(old, record_id="fresh", petition_no="fresh")
    active = dict(saved, record_id="other", petition_no="other")
    snap = dict(ok=True, incomplete=True, petitions=[pending, old, new, active])
    pet = mock.Mock()
    pet.fetch_petitions.return_value = snap

    def lookup(key):
        if key == "pending" and snap["incomplete"]:
            raise TimeoutError
        return {"ok": True, "notice_text": {"old": "旧答复。", "fresh": "新答复。", "pending": "补查答复。"}[key]}

    def poll():
        alerts, _, warning = dw.fetch_petition_alerts(adapter=pet, cursor_file=cursor, notify_state=state)
        return alerts, _msg(petition_alerts=alerts, channel_notices=[warning] if warning else [])

    pet.fetch_petition_detail.side_effect = lookup
    alerts, first = poll()
    retained = json.loads(cursor.read_text())["petitions"]
    second = poll()[1]
    snap.update(incomplete=False, petitions=snap["petitions"] + [saved])
    check("Old closed petitions stay quiet, separate list/detail failures preserve other updates and retry",
          len(retained) == 5 and any(x.get("petition_no") == "other" for x in alerts)
          and [first, second, poll()[1], poll()[1]] == [
              "示例局有了答复，新答复。请看看有无异议，需要复查/复核的话告诉我。",
              None,
              "示例局有了答复，补查答复。请看看有无异议，需要复查/复核的话告诉我。", None])


def _mail(check, tmp):
    import mail_cursor
    from notice_checks import _Mailbox

    box = _Mailbox()
    box.count = 4
    path = _write(tmp / "fingerprints", {"bounces": ["postmaster|退信|昨天"], "replies": ["示例局|旧答复|昨天"]})
    attempts = []

    def fetch(box, uid):
        if uid == b"3":
            attempts.append(uid)
            if len(attempts) == 1:
                raise mail_cursor.MessageError({"from": "示例局", "subject": "回函", "date": "昨天"})
            raise ValueError
        sender, title = {b"1": ("postmaster", "退信"), b"2": ("示例局", "旧答复"), b"4": ("示例局", "新答复")}[uid]
        return {"from": sender, "subject": title, "date": "昨天"}

    def read(cursor):
        return dict(ok=True, **mail_cursor.read_inbox(box, cursor, 15, fetch))

    adapter = SimpleNamespace(check_inbox_updates=read)
    results, saved = [], []
    with mock.patch.dict(os.environ, AI_INBOX_TRIAGE="off"):
        for _ in range(4):
            state = dw.load_notify_state(path)
            bounces, replies, note = dw.fetch_womail_alerts(state, adapter=adapter)
            results.append(_msg(bounces=bounces, replies=replies, channel_notices=[note] if note else []))
            dw.save_notify_state(path, state)
            saved.append(json.loads(path.read_text())["mail_cursor"]["pending"])
    check("Legacy fingerprints, restart between retries, last known headers, no notice for an unreadable message",
          len(attempts) == 3 and saved[0]["3"]["attempts"] == 1 and saved[1]["3"]["attempts"] == 2
          and saved[2:] == [{}, {}] and results == ["收到邮件《新答复》。", None,
              None, None])


def _deadlines(check, tmp):
    path = _write(tmp / "legacy-done", {"dismissed_deadlines": ["*|举证"], "deadlines": {"2026-12-20|旧案": "today"}})
    rows = [dict(summary=f"{name} · 举证", date="2026-12-20", days_left=0, deadline_id=name) for name in ("旧案", "新案")]

    def run():
        state = dw.load_notify_state(path)
        msg = _msg(deadlines=dw.filter_new_urgent_deadlines(dw.undismissed(rows, state), state))
        dw.save_notify_state(path, state)
        return msg

    check("Wildcard migration preserves the prior milestone without muting the new obligation",
          [run(), run()] == ["新案的证据今天（12 月 20 日）截止，要尽快交。", None]
          and dw.load_notify_state(path)["retired_wildcards"] == ["*|举证"])


def _relay(rows, reverse, offset=True):
    def fetch(request, timeout):
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)
        after = int(params["since"][0])
        start = int(params.get("offset", ["0"])[0]) if offset else 0
        window = [row for row in rows if row["ts_ms"] >= after]
        if reverse:
            window.reverse()
        payload = window[start:start + min(200, int(params["limit"][0]))]
        reply = mock.MagicMock()
        reply.__enter__.return_value.read.return_value = json.dumps({"messages": payload}).encode()
        return reply
    return fetch


def _sms(check, tmp):
    import sms_daily_advisor as daily

    env = {"PUSHPLUS_RELAY_INBOX_URL": "https://example.test/inbox", "PUSHPLUS_RELAY_INBOX_TOKEN": "unused",
           "AI_SMS_TRIAGE": "off"}
    stamp = 1700000000000
    rows = [dict(ts_ms=stamp + 1 + i // 3, text=f"法院送达样本{i}") for i in range(211)]
    rows.insert(0, dict(ts_ms=stamp, text="法院旧通知"))
    rows.append(dict(ts_ms=stamp + 1000, text="法院验证码"))
    for reverse in (False, True):
        relay = _relay(rows, reverse)
        path = _write(tmp / f"fixed-{reverse}", {"last_ts_ms": stamp})
        batches = [dw.fetch_legal_sms_alerts(cursor_file=path, env=env, opener=relay) for _ in range(73)]
        check(f"SMS outage over 200 with ties, newest first = {reverse}, exact bounded digests",
              max(map(len, batches)) == 3 and not batches[-1] and
              [_msg(sms_alerts=b) for b in batches if b] == [
                  "\n".join("收到短信，" + row["text"] for row in rows[i:i+3] if "验证码" not in row["text"])
                  for i in range(1, 212, 3)])
    path = _write(tmp / "daily-old", {"last_ts_ms": stamp, "updated_at": stamp // 1000})
    sent = []
    for _ in range(73):
        daily.run_daily_sms_advisor(env=env, cursor_file=path, opener=relay, send_fn=sent.append)
    check("Daily SMS old cursor drains the same burst without replay or OTP leakage",
          sent == ["\n".join(f"短信里说法院送达样本{i}。请看看是否需要回复或申请复查。"
                             for i in range(start, min(start + 3, 211))) for start in range(0, 211, 3)])
    path = _write(tmp / "blocked", {"last_ts_ms": stamp})
    notes, alerts = [], []
    for _ in range(2):
        alerts.extend(dw.fetch_legal_sms_alerts(cursor_file=path, env=env, opener=_relay(rows, True, False), notices=notes))
    saved = json.loads(path.read_text())
    for _ in range(73):
        alerts.extend(dw.fetch_legal_sms_alerts(cursor_file=path, env=env, opener=relay, notices=notes))
    check("Ignored offset retains the last safe timestamp and individual receipts until recovery",
          saved["last_ts_ms"] == stamp and "法院" not in json.dumps(saved, ensure_ascii=False)
          and notes == ["短信里还有一段记录没能查全，请先在手机上核对一下。"]
          and len(alerts) == len({row["preview"] for row in alerts}) == 211)


def _reauth(check, tmp):
    prior = _write(tmp / "before-login", dict(ok=True, cases=[], filings=[], notices=[], deliveries=[]))
    court = mock.Mock(portal_url="https://example.test")
    court.fetch_cases.side_effect = [
        dict(ok=False, status="AUTH_REQUIRED", incomplete=[], deliveries=[dict(delivery_id="a", doc_name="通知书")]),
        dict(ok=True, incomplete=["deliveries"], filings=[], notices=[], deliveries=[], cases=[dict(case_no="case")]),
    ]
    court.authenticate_with_password_and_telegram_captcha.return_value = {"status": "AUTH_OK"}
    with mock.patch.dict(os.environ, COURT_ONLINE_USER="demo", COURT_ONLINE_PWD="demo"):
        alerts, _, _ = dw.fetch_court_alerts(adapter=court, cursor_file=prior, notify_state={})
    check("An incomplete post-login refresh does not erase what arrived before reauthentication",
          _msg(court_alerts=alerts) == "法院已经给这件案子分配了案号。\n法院的《通知书》已发出，请查收。"
          and json.loads(prior.read_text())["deliveries"][0]["delivery_id"] == "a")


def _upgrade(check, tmp):
    import datetime as dt
    from watch_event_checks import _make_cli

    today = dt.datetime.now(dw.TZ).date()
    day = today.isoformat()
    store = dw.cs.CaseStateStore(tmp / "upgraded-cases")
    for key, title in (("old", "旧案"), ("new", "新案")):
        store.create(case_id=key, title=title)
        store.add_deadline(key, name="举证", date=day)
    court = dict(ok=True, status="AUTH_OK", counts={"filings": 0, "cases": 0, "deliveries": 1, "notices": 1},
                 cases=[], filings=[], deliveries=[dict(delivery_id="d", doc_name="旧裁定", sign_status="待签收")],
                 notices=[dict(id="n", title="旧通知", unread=True)])
    petition = dict(ok=True, status="AUTH_OK", count=1, petitions=[
        dict(petition_no="example", record_id="r", target_organ="示例局", status="已办结/已答复", closed_at="2026-01-01")])
    state = dict(deadlines={day + "|旧案": "today"}, dismissed_deadlines=["*|举证"], petitions=["example|review30"],
                 replies=["示例局|旧答复|昨天"], bounces=["postmaster|退信|昨天"], court_intaked=["other"])
    env = dict(HOME=str(tmp), DEADLINE_NOTIFY_STATE_FILE=str(_write(tmp / "upgraded", state)),
               COURT_WATCH_CURSOR_FILE=str(_write(tmp / "upgraded-court", court)),
               PETITION_WATCH_CURSOR_FILE=str(_write(tmp / "upgraded-petition", petition)),
               PROACTIVE_CONTEXT_FILE=str(tmp / "upgraded-context"))
    court["notices"].append(dict(id="fresh", title="新通知"))
    mail = dict(ok=True, replies=[{"from": "示例局", "subject": "旧答复", "date": "昨天", "mail_uid": "2:1"}],
                bounces=[{"from": "postmaster", "subject": "退信", "date": "昨天", "mail_uid": "2:2"}],
                mail_cursor={"uidvalidity": 2, "last_uid": 2})
    with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(dw, "run_daily_autonomous_planner"), \
         mock.patch.object(ca.CourtOnlineAdapter, "fetch_cases", return_value=court), \
         mock.patch.object(ca.PetitionAdapter, "fetch_petitions", return_value=petition), \
         mock.patch.object(ca.PetitionAdapter, "fetch_petition_detail", return_value=dict(ok=True, notice_text="旧回复")), \
         mock.patch.object(ca.WoMailAdapter, "check_inbox_updates", return_value=mail), \
         mock.patch.object(dw, "send_telegram", return_value=True) as send:
        for _ in range(2):
            _make_cli(tmp, store)("--check-court", "--check-petition", "--check-womail")
    check("Deployment against legacy files sends exactly one Telegram message, next run silent",
          [call.args[2] for call in send.call_args_list] ==
          [f"新案的证据今天（{today.month} 月 {today.day} 日）截止，要尽快交。\n法院发来了通知，请看看《新通知》。"])


def _bad_case(check, tmp):
    store = dw.cs.CaseStateStore(tmp / "bad-case")
    store.create(case_id="good", title="正常案件")
    store.add_deadline("good", name="缴费", date="2026-01-01")
    _write(store.base_dir / "broken.json", {"case_id": "broken", "deadlines": 1})
    damaged = []
    check("One malformed legacy file cannot prevent reminder ID assignment in another case",
          len(list(store.iter_cases(damaged))) == 1 and damaged == ["broken.json"] and len(store.open_deadlines()) == 1)


def _rollover(check, tmp):
    import mail_cursor
    from notice_checks import _Mailbox

    box = _Mailbox()
    box.count = 1
    headers = {"from": "示例局", "subject": "回函", "date": "昨天"}
    cursor = dict(uidvalidity=9, last_uid=8, pending={"7": dict(headers, attempts=1)}, checked_on="2026-12-20")
    with mock.patch.dict(os.environ, AI_INBOX_TRIAGE="off"):
        lookup = mock.Mock(side_effect=mail_cursor.MessageError(headers))
        retry = mail_cursor.read_inbox(box, cursor, 15, lookup)
        final = mail_cursor.read_inbox(box, retry["mail_cursor"], 15, lookup)
        quiet = mail_cursor.read_inbox(box, final["mail_cursor"], 15, lookup)
    check("A pending mail retry survives UID reassignment without dereferencing a stale UID",
          [call.args[1] for call in lookup.call_args_list] == [b"1", b"1"] and not retry["unreadable"]
          and final["unreadable"] == ["我试了几次，还是没能读到示例局发来的《回函》（昨天），请到邮箱里看一下。"]
          and not quiet["unreadable"])


def _mixed_intake(check, tmp):
    from notice_checks import write_pdf

    court = ca.CourtOnlineAdapter()
    good = tmp / "legal.pdf"
    write_pdf(good)
    broken = tmp / "bad.pdf"
    broken.write_bytes(b"<html>error</html>")
    deliveries = [dict(delivery_id=key, case_no="sample", doc_name=title, is_signed=True, local_file=str(path),
                       sign_status="已签收", served_at="2026-01-01")
                  for key, title, path in [("failed", "损坏通知", broken), ("good", "有效通知", good)]]
    store = dw.cs.CaseStateStore(tmp / "mixed-intake")
    state = {}
    with mock.patch.dict(os.environ, LEGAL_CASES_ROOT=str(tmp / "mixed-archive")):
        alerts = dw.court_service.intake_notifications(court, store, deliveries, state)
    check("One invalid staged file cannot prevent intake of a valid sibling",
          state["court_intaked"] == ["good"] and deliveries[0].get("intake_failed")
          and "有效通知" in _msg(court_alerts=alerts) and "损坏通知" not in _msg(court_alerts=alerts))


def run_partial_checks(check, tmp):
    root = tmp / "partial"
    root.mkdir()
    for run in (_court, _menus, _collector, _files, _petitions, _mail, _deadlines, _sms, _reauth,
                _upgrade, _bad_case, _rollover, _mixed_intake):
        run(check, root)
