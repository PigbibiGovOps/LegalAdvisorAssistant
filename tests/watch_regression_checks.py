import isolated_home  # noqa: F401
import datetime as dt
import json
import os
from types import SimpleNamespace
from unittest.mock import Mock, patch

import ai_inbox_triage as ai
import case_event_bus as bus
import case_state
import court_service
import deadline_watch as watch
import intake_official_doc as intake
import mail_cursor
from notice_checks import write_pdf
import petition_closures as closures
import petition_receipts as receipts
import sms_daily_advisor as sms
import state_backup as backup
import followup_store as tasks


def restored(name, value):
    return json.loads(backup.content(name + ".json", json.dumps(value), restoring=True))


def restore(check):
    rows = [{"status": s, "dispatch_pid": 1} for s in ("QUEUED", "DISPATCHING", "DISPATCHED")]
    queue = restored("petition_queue", rows)
    check("R03 restored queue cannot dispatch", [r["status"] for r in queue] ==
          ["NEEDS_REVIEW", "NEEDS_REVIEW", "DISPATCHED"] and "dispatch_pid" not in queue[1])
    work = tasks.add(dict(items=[]), goal="查进度", kind="work", now=1000, at=6000)
    work.update(lease_until=7000, lease_revision=1)
    data = restored("followups", dict(items=[work, dict(work, status="done")], review_until=42))
    active, done = data["items"]
    check("R03 interrupted work waits for owner", active["status"] == "waiting_owner" and active.get("question")
          and not any(r["lease_until"] for r in data["items"]) and done["status"] == "done"
          and not data.get("review_until") and tasks.valid_record(active)
          and active["pending_notices"][-1]["status"] == "waiting_owner")
    check("R03 backup cannot re-enable submission", not restored("autonomy", {"enabled": True})["enabled"])
    check("R03 non-dispatchable approval", restored("approvals/apr_a", {"status": "APPROVED"})["status"]
          == "SUBMISSION_UNKNOWN")


def snapshot(check, tmp):
    paths = {name: tmp / name for name in ("MEMORY.md", "deadline_notify_state.json", "petition_cursor.json")}
    paths["MEMORY.md"].write_text("示例")
    path = paths["deadline_notify_state.json"]
    state = {"mail_cursor": {"uidvalidity": 1, "last_uid": 3}}
    seen = {"mail_uid": "1:4", "subject": "旧消息"}
    watch.filter_new_email_items([seen], "replies", state)
    path.write_text(json.dumps(state))
    paths["petition_cursor.json"].write_text('{"petitions":[{"record_id":"old"}]}')
    archive = tmp / "state.tar.gz"
    with patch.object(backup, "paths", return_value=paths), patch.object(backup, "approvals", return_value=tmp / "empty"), \
         patch.object(backup.files, "file_lock", wraps=backup.files.file_lock) as locks:
        backup.snapshot(archive)
        plan = backup.read_archive(archive)
    saved = json.loads(plan["deadline_notify_state.json"][1])
    new = dict(mail_uid="1:5", subject="新消息")
    check("R03 watcher snapshot at one poll boundary, overlap deduplicates without a gap",
          locks.call_args_list[0].args[0] == path.with_suffix(".watch") and saved["mail_cursor"]["last_uid"] == 3
          and watch.filter_new_email_items([seen, new], "replies", saved) == [new]
          and json.loads(plan["petition_cursor.json"][1])["petitions"][0]["record_id"] == "old")


def custom_period(check, tmp):
    for who in ("owner", "organ"):
        store = case_state.CaseStateStore(tmp / ("custom-" + who))
        store.create(case_id="sample", title="示例案")
        pdf = tmp / (who + ".pdf")
        write_pdf(pdf, "另行指定期限")
        args = dict(case_id="sample", doc_type="other", file_paths=[pdf], cases_root=tmp / who,
                    state_dir=store.base_dir, delivery_channel="court_online", index_dir=tmp / ("index-" + who))
        service = court_service.details(dict(delivery_id="doc", sent_at="2026-09-15"))
        intake.intake_official_document(**args, service_date="", service=service)
        first = intake.intake_official_document(**args, service_date="2026-09-16", custom_days=15, custom_who=who)
        before = store.get("sample")["deadlines"]
        intake.intake_official_document(**args, service_date="2026-09-18")
        after = store.get("sample")["deadlines"]
        check("R04 confirmation and correction " + who, (first["deadline"] or {}).get("who") == who
              and len(before) == len(after) == 1 and before[0]["deadline_id"] == after[0]["deadline_id"]
              and after[0]["nominal"] == "2026-10-03" and after[0]["who"] == who)
        court_service.register(store, "sample", dict(service, date="2026-09-19"), "官方来文", None, pdf)
        rows = store.get("sample")["deadlines"]
        check("R04 fresh delivery retains period " + who, len(rows) == 1 and rows[0]["nominal"] == "2026-10-04"
              and rows[0]["who"] == who)


def hints(check):
    def parse(text, context="", day=16):
        return bus.extract_deadline_from_hint(text, start_date=dt.date(2026, 9, day), context=context)
    for actor in ("您", "你", "申请人", "当事人", ""):
        row = parse(f"请{actor}在十五日内回复本函")
        check("R05 owner " + actor, row["who"] == "owner" and row["date"] == "2026-09-30")
    for actor in ("我局", "本机关", "该单位"):
        row = parse(f"{actor}将在十五日内处理")
        check("R05 organ " + actor, row["who"] == "organ" and row["date"] == "2026-10-08")
    check("R05 summary supplies matching subject", parse("十五日内答复", "我局将在十五日内答复本函")["who"] == "organ")
    check("R06 matching explicit summary unit", parse("七日内补正", "复议机关要求七个自然日内补正")["kind"] == "natural")
    for unit, expected in (("自然日", "natural"), ("工作日", "working"), ("日", "natural")):
        row = parse("七个" + unit + "内补正", "另可申请复议。", 29)
        check("R06 period " + unit, row["kind"] == expected and
              row["due"] == ("2026-10-14" if expected == "working" else "2026-10-08"))


def triage(check, tmp):
    box = Mock()
    box.select.return_value = ("OK", [])
    box.response.return_value = ("OK", [b"3"])
    box.uid.return_value = ("OK", [b"1 2"])
    def read(cursor):
        return mail_cursor.read_inbox(box, cursor, 15, lambda *_: {"from": "test@example.org",
                                      "subject": "材料", "body": "七日内补正"})
    with patch.dict(os.environ, AI_INBOX_TRIAGE="on"), patch.object(ai, "_call_gemini_triage") as model:
        model.return_value = [{"idx": 1, "category": "noise"}, {"idx": 0, "category": "bad"}]
        fallback = mail_cursor.read_inbox(box, {}, 15, lambda *_: {"subject": "受理通知书"})
        check("R07 missing model decision retains even a header match",
              not fallback["replies"] and list(fallback["mail_cursor"]["pending"]) == ["1"])
        first = read({})
        model.return_value = None
        second = read(first["mail_cursor"])
        third = read(second["mail_cursor"])
        check("R07 partial mail retries only undecided UID, surfaces once", list(first["mail_cursor"]["pending"]) == ["1"]
              and not second["unreadable"] and len(third["unreadable"]) == 1 and "材料" in third["unreadable"][0]
              and not read(third["mail_cursor"])["unreadable"])
        model.return_value = [dict(idx=0, category="official_reply", deadline_hint="七日内补正")]
        recovered = read(first["mail_cursor"])
        check("R07 semantic retry recovers deadline", len(recovered["replies"]) == 1 and
              recovered["replies"][0]["review_period"] and not recovered["mail_cursor"]["pending"])
    cursor = tmp / "sms-retry"
    cursor.write_text('{"last_ts_ms":1700000000000}')
    rows = [dict(text=t, ts_ms=1700000000001) for t in ("七日内提交材料", "验证码", "法院送达")]
    sent = []
    with patch.object(sms.sr, "is_sms_relay_configured", return_value=True), \
         patch.object(sms, "fetch_today_sms_messages", return_value=rows), \
         patch.object(sms, "triage_and_advise_sms", side_effect=lambda c, **kw: sms._actionable([], c)):
        for _ in range(4):
            sms.run_daily_sms_advisor(cursor_file=cursor, send_fn=sent.append, env={})
    check("R07 SMS retries without replaying legal alerts or including OTPs", len(sent) == 2
          and "法院送达" in sent[0] and "七日内提交材料" in sent[1] and "验证码" not in str(sent)
          and "材料" not in cursor.read_text())
    state = dict(last_ts_ms=1700000000000, retries={"absent": 2})
    _, _, saved, note = sms.sms_backlog.batch(rows, state, {}, None, lambda page: {})
    check("R07 missing SMS cannot stall later checkpoints", "手机" in note and "retries" not in saved
          and saved["last_ts_ms"] == 1700000000001)


def petitions(check):
    for code in (400, "503", None, "200", 200):
        feed = closures.PetitionList()
        feed.observe(SimpleNamespace(url="getTsjyxxList", status=200,
                                     json=lambda: dict(code=code, data=dict(tsjyxxList=[]))))
        check("R10 strict success " + str(code), (feed.received and not feed.failed) == (code in ("200", 200)))
    pet = SimpleNamespace(fetch_petitions=Mock(return_value={"ok": True, "petitions": []}))
    store = Mock()
    store.list_records.return_value = []
    check("R10 unverified list cannot establish receipt baseline", receipts.baseline(pet, store) is None)
    old_snap = dict(petitions=[dict(status="办理中", record_id="known")])
    unverified = dict(ok=True, list_verified=False, petitions=[])
    check("R10 unverified empty cannot erase cursor", closures.prepare(unverified, old_snap)["petitions"]
          == old_snap["petitions"])
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
    old = (now.date() - dt.timedelta(days=26)).isoformat()
    prev = dict(fetched_at=int(now.timestamp()) - 86400, petitions=[dict(record_id="known", status="办理中")])
    row = dict(status="已办结", submitted_at=old, closed_at=old)
    rows = [dict(row, record_id="older"), dict(row, record_id="known"),
            dict(row, record_id="new", closed_at=now.date().isoformat())]
    pet.fetch_petitions.return_value = dict(ok=True, petitions=rows, list_verified=True)
    pet.fetch_petition_detail = Mock(return_value={"ok": True, "notice_text": "示例答复"})
    snap, alerts = watch._petition_poll(pet, prev, 180, {})
    check("R11 uncovered historical closures and milestones silent, real changes visible",
          "older" not in str(alerts) and all(key in str(alerts) for key in ("known", "new"))
          and len(snap["petitions"]) == 3)


def legacy(check):
    for label in ("补正/免交诉讼费材料期限", "补正或交费期限"):
        case = dict(deadlines=[dict(status="done", note="已办", name=label + "（通知书）", date="2026-09-10",
                                    source="court_online:service_date=2026-09-03")])
        service = dict(key="doc", rule="supplement_notice", label="通知书", legacy_intake=True, pending=False,
                       source="served_at", timestamp="2026-09-04")
        service["analysis"] = intake.analyse_document("七日内补正", "2026-09-04")
        court_service._apply_analysis(case, service)
        item = case["deadlines"][0]
        check("R12 migration " + label, len(case["deadlines"]) == 1 and item.get("delivery_key") == "doc"
              and item["status"] == "done" and item["note"] == "已办")


def run(check, tmp):
    restore(check)
    snapshot(check, tmp)
    custom_period(check, tmp)
    hints(check)
    triage(check, tmp)
    petitions(check)
    legacy(check)
