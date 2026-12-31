import isolated_home  # noqa: F401
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import second_look_checks
import datetime as dt
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import ai_page_helper as ai
import approval_store as aps
import approval_delivery as delivery
import web_agent_runner as war
import autonomy_policy as policy
import channel_adapters as ca
from adapters.base import PreSubmissionError
import petition_queue
import session_manager as sm
import telegram_agy_bridge as bridge
from adapters import gdla_bar, womail


MAIL = {"to": ["unit@example.invalid"], "subject": "示例主题", "body": "请告知进度。"}
PETITION = {"summary": "请核对示例事项办理进度和答复", "target_organ": "示例单位", "body_text": "示例正文"}


def _create(store, channel="womail", payload=None, **kwargs):
    return store.create(channel=channel, payload=MAIL if payload is None else payload,
                        target_label="示例单位", summary="示例事项", gate_report={"passed": True}, **kwargs)


def _approve(store, rec):
    key = rec["approval_id"]
    store.approve(key, confirm_code=rec["confirm_code"])
    return key


def _confirm(ws, store, rec, commit):
    messages = []
    bridge.handle_message_batch(
        [{"chat": {"id": 1}, "text": rec["confirm_code"]}], "1", {}, ws, "agy", None, None,
        lambda _, msg: messages.append(msg), approval_store=store, commit_fn=commit, extra_dirs=[])
    return messages


def check_dispatch(ws, check):
    for unknown in (False, True):
        store = aps.ApprovalStore(ws / f"repeat-{unknown}")
        adapter = ca.WoMailAdapter(approval_store=store)
        draft = dict(MAIL, batch_id="same")
        aid = adapter.prepare(draft)["approval_id"]
        other = adapter.prepare(draft)["approval_id"]
        rec = store.card_records(aid)[0]
        repeated = adapter.prepare(draft)["approval_id"]
        transport = Mock(side_effect=TimeoutError() if unknown else None, return_value={"mode": "webmail"})
        _confirm(ws, store, rec, lambda key: adapter.commit(key, send_fn=transport))
        check(f"SAFETY-2 repeated preparation and one confirmation, uncertain={unknown}",
              aid == other == repeated and transport.call_count == 1
              and store.get(aid)["status"] == ("SUBMISSION_UNKNOWN" if unknown else "SUBMITTED"))
    store = aps.ApprovalStore(ws / "late-match")
    first = _create(store, batch_id="pair", payload=dict(MAIL, body="另一件事"))
    second = _create(store, batch_id="pair")
    earlier = _create(store)
    sent = []
    def dispatch(aid):
        sent.append(aid)
        store.mark_unknown(earlier["approval_id"], "timeout")
        return {"ok": True}
    store.card_records(first["approval_id"])
    _confirm(ws, store, first, dispatch)
    check("SAFETY-2 recheck unresolved content between batch members", sent == [first["approval_id"]]
          and store.get(second["approval_id"]).get("dispatch_started") is False)
    single = _create(store)
    _confirm(ws, store, single, dispatch)
    check("SAFETY-2 recheck before a single dispatch", sent == [first["approval_id"]])


def check_unsent_retry(ws, check):
    store = aps.ApprovalStore(ws / "unsent")
    adapter = ca.WoMailAdapter(approval_store=store)
    sent = Mock(side_effect=[PreSubmissionError("尚未发出"), {"mode": "webmail"}])
    keys = []
    for _ in range(2):
        rec = _create(store)
        keys.append(rec["approval_id"])
        try:
            _confirm(ws, store, rec, lambda key: adapter.commit(key, send_fn=sent))
        except PreSubmissionError:
            pass
    check("SAFETY-2 a failure before sending does not block the next attempt", sent.call_count == 2
          and [store.get(key)["status"] for key in keys] == ["APPROVED", "SUBMITTED"])


def check_live_row(check):
    from petition_receipts import _matches
    payload = dict(PETITION, respondent_unit="示例公司", body_text="示例公司拖欠工资三个月，请依法处理。\n经过如下。")
    row = {"summary": "示例公司拖欠工资三个月，请依法处理。", "target_organ": "示例公司", "submitted_at": "2026-12-21"}
    queued = {"summary": payload["summary"], "target_organ": payload["target_organ"], "payload": payload}
    check("SAFETY-3 live list row matches by body start and respondent", all((
        _matches(row, payload, "2026-12-21"), _matches(row, queued, "2026-12-21"),
        not _matches(row, payload, "2026-12-22"), not _matches(dict(row, target_organ="别的单位"), payload, "2026-12-21"),
        not _matches(dict(row, summary="示例公司"), payload, "2026-12-21"))))


def check_claims(ws, check):
    store = aps.ApprovalStore(ws / "atomic")
    ids = [_approve(store, _create(store)) for _ in range(2)]
    def claim(key):
        try:
            aps.ApprovalStore(store.store_dir).claim_for_commit(key)
            return True
        except aps.ApprovalError:
            return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        check("SAFETY-2 simultaneous identical claims", sum(pool.map(claim, ids)) == 1)
    store = aps.ApprovalStore(ws / "legacy")
    a = _create(store, batch_id="legacy")
    b = _create(store, batch_id="legacy", payload=dict(MAIL, body="另一份"))
    b.update(payload=a["payload"], payload_hash=a["payload_hash"], business_key=a["business_key"])
    b.pop("dispatch_key", None)
    store._write(b)
    store.card_records(a["approval_id"])
    sent = []
    _confirm(ws, store, a, lambda key: sent.append(key) or {"ok": True})
    check("SAFETY-2 duplicate legacy frozen members never reach dispatch", not sent)


def check_receipts(ws, check):
    markers = ("查询码", "信访编号", "已提交", "提交成功")
    for text in ("请保存查询码以备查询", "查看已提交", "提交成功", "信访编号", "示例查询码：TEST-901"):
        result = ai.verify_submission_outcome_with_ai(text, channel="petition", action_desc="核对",
                                                       success_markers=markers, env={"AI_PAGE_HELPER": "off"})
        check(f"SAFETY-3 no petition receipt in {text}", result["verdict"] == "unknown")
    check("SAFETY-3 generic site labels and GDLA instructions are inconclusive",
          not gdla_bar._extract_receipt_info("请记录投诉编号并凭查询码查询")["confirmed"]
          and not sm.submission_text_evidence("查看已提交", "", markers)[0])
    with patch.object(ai, "verify_submission_outcome_with_ai", return_value={
            "verdict": "confirmed_submitted", "evidence": "已发送"}):
        try:
            womail._validate_webmail_send_outcome("收件箱 已发送")
            refused = False
        except RuntimeError:
            refused = True
    check("SAFETY-3 AI cannot certify a folder label", refused)
    for web in (True, False):
        store = aps.ApprovalStore(ws / f"receipt-{web}")
        payload = dict(PETITION, agent_goal="提交示例事项") if web else PETITION
        aid = _approve(store, _create(store, "petition", payload))
        fake = {"ok": True, "confirmed": True, "receipt_no": "查询码"}
        if web:
            res = ca.WebPortalAdapter(channel_id="petition", approval_store=store).commit(
                aid, agent_runner_fn=lambda **kw: fake)
        else:
            res = ca.PetitionAdapter(approval_store=store).commit(aid, submit_fn=lambda **kw: fake)
        check(f"SAFETY-3 unverified petition locked, web={web}", res["status"] == "SUBMISSION_UNKNOWN")


def check_other_receipts(ws, check):
    for channel in ("12315", "hotline12345", "court_online", "gdla_bar", "gd_ysqgk"):
        store = aps.ApprovalStore(ws / channel)
        aid = _approve(store, _create(store, channel, {"body": "示例正文"}))
        adapter = ca.get_adapter(channel, approval_store=store)
        result = adapter.commit(aid, submit_fn=lambda **kw: {"confirmed": True, "receipt_no": "查询码"})
        check(f"SAFETY-3 {channel} bare label cannot certify a hook", result["status"] == "SUBMISSION_UNKNOWN")
    runner = war.WebAgentRunner(channel="petition_guangdong", artifact_dir=ws)
    with patch.object(war.pp, "record_successful_trajectory") as learn:
        result = runner._finalize_submitted(portal_url="https://example.invalid", goal="填表", receipt_no="",
                                            completed_by="agent_l1:提交成功", screenshot=ws / "example.png",
                                            trajectory=[], modals_handled=[])
    check("SAFETY-3 no learning from unverified petition takeover",
          result["status"] == "SUBMISSION_UNKNOWN" and not learn.called)


def check_native_receipts(ws, check):
    row = dict(PETITION, query_code="TEST-904")
    for name, rows, expected in (("stale", [row], False), ("fresh", [], True)):
        store = aps.ApprovalStore(ws / f"native-{name}")
        aid = _approve(store, _create(store, "petition", PETITION))
        adapter = ca.PetitionAdapter(approval_store=store, region="guangdong")
        events = []
        def fetch(**kwargs):
            events.append("read")
            return {"ok": True, "list_verified": True, "petitions": rows if "submit" not in events else [row]}
        def submit(payload):
            events.append("submit")
            return {"confirmed": True, "receipt_no": row["query_code"] if rows else ""}
        with (patch.object(adapter, "fetch_petitions", fetch),
              patch.object(adapter, "_commit_live_petition_submission", submit)):
            result = adapter.commit(aid)
        check(f"SAFETY-3 native {name} entry requires a pre-click baseline",
              result["ok"] is expected and events == ["read", "submit", "read"]
              and store.get(aid)["status"] == ("SUBMITTED" if expected else "SUBMISSION_UNKNOWN"))


def check_list(ws, check):
    row = {**PETITION, "query_code": "TEST-903"}
    for name, before, after, expected in (
        ("stale", [row], [row], False), ("new", [], [row], True),
        ("prefix", [], [dict(row, summary=row["summary"][:12] + "不同")], False),
        ("no baseline", None, [row], False), ("missing identifier", [], [PETITION], False)):
        store = aps.ApprovalStore(ws / name)
        q = ws / (name + ".json")
        petition_queue.enqueue_petition(region="guangdong", payload=PETITION, queue_path=q,
                                        target_organ=PETITION["target_organ"], summary=PETITION["summary"])
        adapter = SimpleNamespace()
        def prepare(payload):
            return _create(store, "petition", payload)
        def commit(aid):
            store.mark_unknown(aid, "timeout")
            return {"status": "SUBMISSION_UNKNOWN", "ok": False}
        def fetch(**kwargs):
            rows = after if store.list_records(status="SUBMISSION_UNKNOWN") else before
            return {"ok": rows is not None, "list_verified": True, "petitions": rows or []}
        adapter.prepare, adapter.commit, adapter.fetch_petitions = prepare, commit, fetch
        with patch.object(policy, "evaluate", return_value=(True, "")):
            result = petition_queue._dispatch_prepared(
                store=store, queue_path=q, adapter_factory=lambda _: adapter, notify_fn=lambda *_: True,
                now=dt.datetime(2026, 12, 21, 21, tzinfo=policy.LEGAL_TZ), notify_state_path=ws / "digest")
        check(f"SAFETY-3 queue list comparison {name}", result.get("reconciled_from_list") is expected
              and store.get(result["approval_id"])["status"] == ("SUBMITTED" if expected else "SUBMISSION_UNKNOWN"))


def check_cards(ws, check):
    store = aps.ApprovalStore(ws / "cards")
    files = [ws / f"proof-{idx}.txt" for idx in range(21)]
    for path in files:
        path.write_text("example")
    payload = dict(MAIL, cc=[" copy@example.invalid "], bcc=["private@example.invalid"],
                   body="首行\n第二行", body_text="无关正文", attachments=list(map(str, files)))
    rec = _create(store, payload=payload)
    peer = _create(store, payload=dict(MAIL, subject="同批材料"))
    cards = [aps.format_telegram_card(rec), aps.format_batch_telegram_card([rec, peer])]
    send = Mock(return_value={"mode": "webmail"})
    ca.WoMailAdapter(approval_store=store).commit(_approve(store, rec), send_fn=send)
    sent = send.call_args.kwargs
    values = [*sent["recipients"], *sent["cc"], "private@example.invalid", sent["subject"], sent["body"],
              *(p.name for p in sent["attachments"])]
    check("SAFETY-4 complete single and batch mail preview matches transport",
          all(all(v in card for v in values) and "无关正文" not in card for card in cards)
          and sent.get("bcc") == payload["bcc"] and aps.preview_documents(rec) == files)
    long_text = ("正文。\n" * 1250) + "最后一行"
    for channel, draft in (
        ("womail", dict(MAIL, body=long_text)), ("petition", dict(PETITION, body_text=long_text)),
        ("gdla_bar", {"body": long_text}), ("gd_ysqgk", dict(PETITION, body_text=long_text)),
        ("12315", {"agent_goal": "填表", "body_text": long_text}),
        ("hotline12345", {"agent_goal": "填表", "field_values": {"诉求": long_text}}),
        ("web_portal", {"spec": {"submit_selector": "#go", "steps": [
            {"action": "fill", "selector": "#body", "value": long_text}]}}),
        ("court_online", {"agent_goal": "填表", "field_values": {"案情": long_text}})):
        rec = _create(store, channel, draft)
        paths = aps.preview_documents(rec)
        check(f"SAFETY-4 full body document for {channel}", len(paths) == 1 and paths[0].read_text() == long_text
              and paths[0].name in aps.format_telegram_card(rec)
              and paths[0].name in aps.format_batch_telegram_card([peer, rec]))


def check_smtp(ws, check):
    store = aps.ApprovalStore(ws / "smtp")
    adapter = ca.WoMailAdapter(approval_store=store)
    blind = "private@example.invalid"
    payload = dict(MAIL, cc=["copy@example.invalid"], bcc=[blind])
    rec = _create(store, payload=payload)
    cfg = {"user": "sender@example.invalid", "auth_code": "", "smtp_host": "example.invalid", "smtp_port": 0}
    server = MagicMock()
    server.sendmail.return_value = {}
    with (patch.dict(os.environ, {"WOMAIL_SEND_MODE": "smtp"}),
          patch.object(adapter, "_smtp_config", return_value=cfg),
          patch.object(womail.smtplib, "SMTP_SSL") as smtp,
          patch.object(womail, "_verify_sent_in_imap", return_value={"verified_in_sent": True})):
        smtp.return_value.__enter__.return_value = server
        result = adapter.commit(_approve(store, rec))
    _, recipients, message = server.sendmail.call_args.args
    check("SAFETY-4 SMTP delivers reviewed BCC only via the envelope",
          result["ok"] and recipients == payload["to"] + payload["cc"] + [blind]
          and blind in aps.format_telegram_card(rec) and blind.encode() not in message and b"Bcc:" not in message)


def check_delivery(ws, check):
    store = aps.ApprovalStore(ws / "delivery")
    body = "示例正文。" * 400
    rec = _create(store, payload=dict(MAIL, body=body))
    key = rec["approval_id"]
    delivery.send_worker_cards([key], store, "1", Mock(), Mock(side_effect=RuntimeError()), None, Mock())
    refused = False
    try:
        _approve(store, rec)
    except aps.ApprovalError:
        refused = True
    received = []
    delivery.resend_legacy_cards(store, Mock(), lambda path, caption: received.append(path.read_text()))
    check("SAFETY-4 missing preview blocks approval until delivered",
          refused and received == [body] and not store.get(key).get("pending_previews") and _approve(store, rec) == key)


def check_interruption(ws, check):
    for startup in (True, False):
        store = aps.ApprovalStore(ws / f"interrupted-{startup}")
        rec = _create(store, "court_online", {"court_name": "示例法院"})
        aid = rec["approval_id"]
        def interrupted(key):
            claimed = store.claim_for_commit(key)
            claimed["claiming_pid"] = 999999
            store._write(claimed)
            raise ca.AdapterError("interrupted")
        notices = []
        with patch("os.kill", side_effect=ProcessLookupError):
            if startup:
                with suppress(ca.AdapterError):
                    interrupted(_approve(store, rec))
                bridge.recover_in_flight_state({}, None, allowed_chat_id="1", approval_store=store,
                                               send_text_fn=lambda _, msg: notices.append(msg))
            else:
                notices = _confirm(ws, store, rec, interrupted)
        recovered = store.get(aid)
        check(f"SAFETY-5 dead court claim is reconcilable, startup={startup}",
              recovered["status"] == "SUBMISSION_UNKNOWN" and not recovered.get("claiming_pid")
              and any("我的案件" in msg and aid not in msg for msg in notices)
              and store.resolve_unknown(aid, outcome="submitted")["status"] == "SUBMITTED")
    store = aps.ApprovalStore(ws / "alive")
    active = _approve(store, _create(store, "court_online", {}))
    store.claim_for_commit(active)
    report = Mock()
    bridge.recover_in_flight_state({}, None, allowed_chat_id="1", approval_store=store, send_text_fn=report)
    check("SAFETY-5 live process keeps its claim", not report.called and store.get(active)["status"] == "COMMITTING")


def check_timeout(ws, check):
    store = aps.ApprovalStore(ws / "court-timeout")
    aid = _approve(store, _create(store, "court_online", {"court_name": "示例法院"}))
    claimed = store.claim_for_commit(aid)
    claimed["claiming_pid"] = 999999
    store._write(claimed)
    child = Mock(stdout=None, stderr=None)
    child.poll.side_effect = [None, -9, -9]
    with (patch.object(bridge.subprocess, "Popen", return_value=child) as launch,
          patch.object(bridge, "_kill_process_group") as kill, patch("os.kill", side_effect=ProcessLookupError),
          suppress(ca.AdapterError)):
        bridge._run_commit_via_ops(aid, store, timeout_seconds=-1)
    check("SAFETY-5 parent reaps timed out child exactly once and unlocks reconciliation",
          launch.call_count == kill.call_count == child.wait.call_count == 1
          and store.get(aid)["status"] == "SUBMISSION_UNKNOWN")


def check_quota(ws, check):
    store = aps.ApprovalStore(ws / "allowance")
    action = "blank_closure_inquiry"
    for mark in (store.mark_unknown, store.mark_submitted):
        aid = _approve(store, _create(store, payload=dict(MAIL, action_class=action)))
        mark(aid, "timeout" if mark == store.mark_unknown else {})
    automatic = _create(store, payload=dict(MAIL, action_class=action, body="自动查询"))
    store.auto_approve(automatic["approval_id"])
    store.mark_submitted(automatic["approval_id"], {})
    check("SAFETY-22 only the legacy automatic dispatch consumes a slot", policy._sent_today(store, {action}) == 1)


def run(ws, check):
    with patch.dict(os.environ, {"LEGAL_LEDGER_PATH": str(ws / "offline-ledger.md")}):
        check_dispatch(ws, check)
        check_unsent_retry(ws, check)
        check_live_row(check)
        check_claims(ws, check)
        check_receipts(ws, check)
        check_other_receipts(ws, check)
        check_native_receipts(ws, check)
        check_list(ws, check)
        check_cards(ws, check)
        check_smtp(ws, check)
        check_delivery(ws, check)
        check_interruption(ws, check)
        check_timeout(ws, check)
        check_quota(ws, check)
    second_look_checks.run(ws, check)  # Last: a real talk holds back other notices for ten minutes.
