"""Final review regressions through the owner, worker and adapter entry points."""
import contextlib
import json
import os
from unittest.mock import patch

import approval_store as aps
import channel_adapters as ca
import session_manager as sm
import telegram_agy_bridge as bridge
from approval_delivery import send_worker_cards
from approval_review_checks import _handle, _make


def check_native_card(ws, check):
    store = aps.ApprovalStore(ws / "native_card")
    att = ws / "实际附件.txt"
    att.write_text("sample")
    payload = {"spec": {"url": "https://stale.example", "submit_selector": "#send",
                        "steps": [{"action": "fill", "selector": "#body", "value": "过时正文"}]},
               "respondent_name": "示例对象", "body": "实际投诉内容", "categories": ["示例类别"],
               "material_name": "实际材料", "material_pages": "三页", "attachments": [str(att)]}
    rec = _make(store, channel="gdla_bar", payload=payload)
    cards = [aps.format_telegram_card(rec), aps.format_batch_telegram_card([rec, _make(store)])]
    check("FINAL-2 原生律协卡显示实际投诉字段", all(
        all(value in card for value in ("示例对象", "实际投诉内容", "示例类别", "实际材料", "三页", "实际附件.txt"))
        and "过时正文" not in card and "stale.example" not in card for card in cards))


def check_petition_executor(ws, check):
    store = aps.ApprovalStore(ws / "petition_executor")
    adapter = ca.get_adapter("petition", approval_store=store, region="guangdong")
    channels = []
    goal_runner = ca.WebPortalAdapter._run_goal_agent_commit

    def goal(web, **kwargs):
        def capture(**call):
            channels.append(call["channel"])
            return {"ok": True, "confirmed": True, "receipt_no": "SAMPLE-908"}
        return goal_runner(web, **{**kwargs, "agent_runner_fn": capture})

    with patch.dict(os.environ, {"LEGAL_LEDGER_PATH": str(ws / "petition-ledger.md")}):
        for extra in ({}, {"session_key": "explicit"}, {"portal_key": "gd_gz"}):
            rec = _make(store, channel="petition", payload={"agent_goal": "填写材料", **extra})
            store.approve(rec["approval_id"], confirm_code=rec["confirm_code"])
            with patch.object(ca.WebPortalAdapter, "_run_goal_agent_commit", goal):
                executor = ca.get_adapter("petition", approval_store=store) if "portal_key" in extra else adapter
                executor.commit(rec["approval_id"])
        spec = {"sms_submit": {"submit_button_selector": "#send"}}
        rec = _make(store, channel="petition", payload={"spec": spec})
        store.approve(rec["approval_id"], confirm_code=rec["confirm_code"])
        receipt = {"ok": True, "status": "SUBMITTED_VIA_SMS", "receipt_no": "SAMPLE-912",
                   "receipt_screenshot": "receipt.png", "receipt_excerpt": "示例受理回执"}
        with patch.object(sm, "run_prefill_auto_submit", return_value=receipt) as run:
            res = adapter.commit(rec["approval_id"])
        goal_only = _make(store, channel="web_portal", payload={"agent_goal": "填写材料"})
        store.approve(goal_only["approval_id"], confirm_code=goal_only["confirm_code"])
        unverified = ca.get_adapter("web_portal", approval_store=store).commit(
            goal_only["approval_id"], agent_runner_fn=lambda **_: receipt)
    check("FINAL-4 信访网页使用区域会话并保留显式选择",
          channels == ["petition_guangdong", "explicit", "petition_guangdong"] and run.call_args.kwargs["spec"]["channel"] == channels[0])
    saved = store.get(rec["approval_id"])["receipt"]
    check("FINAL-5 短信方案的已核实回执登记成功", res["ok"] and res["status"] == "SUBMITTED"
          and unverified["status"] == "SUBMISSION_UNKNOWN"
          and saved.get("receipt_excerpt") == receipt["receipt_excerpt"]
          and saved.get("receipt_screenshot") == receipt["receipt_screenshot"])


def check_batch_restart(ws, check):
    store = aps.ApprovalStore(ws / "batch_restart")
    items = [_make(store, label, batch_id="restart") for label in ("已完成", "已开始", "剩余甲", "剩余乙")]
    ids = [item["approval_id"] for item in items]
    original = items[0]["confirm_code"]
    store.card_records(ids[0])
    message = {"chat": {"id": 1}, "text": original}
    state = {}
    saved = ws / "dispatch_state.json"
    bridge.begin_in_flight_turn(state, saved, [message], approval_store=store)
    def interrupted(aid):
        if aid == ids[1]:
            raise KeyboardInterrupt
        store.mark_submitted(aid, {"receipt_no": "示例回执"})
        return {"ok": True, "receipt": {}}
    try:
        bridge.handle_message_batch([message], allowed_chat_id="1", state=state, workspace=ws, agy_bin="agy",
                                    mode=None, model=None, approval_store=store, send_text_fn=lambda *_: None,
                                    commit_fn=interrupted, state_file=saved)
    except KeyboardInterrupt:
        pass
    notices = []
    replay, _ = bridge.recover_in_flight_state(json.loads(saved.read_text()), saved, allowed_chat_id="1",
                                               send_text_fn=lambda _, msg: notices.append(msg), approval_store=store,
                                               proactive_context_file=ws / "dispatch_context")
    fresh = [store.get(aid) for aid in ids]
    code = fresh[2]["confirm_code"]
    approved = []
    old_rejected = False
    try:
        store.approve_unit(ids[2], confirm_code=original)
    except aps.ApprovalError:
        old_rejected = True
    with contextlib.suppress(aps.ApprovalError):
        approved = store.approve_unit(ids[2], confirm_code=code)
    check("FINAL-3 批次重启仅为未开始的成员换码出卡", replay is None
          and [r["status"] for r in fresh] == ["SUBMITTED", "SUBMISSION_UNKNOWN", "PENDING", "PENDING"]
          and old_rejected and [r["approval_id"] for r in approved] == ids[2:]
          and fresh[2]["batch_unit"] == fresh[3]["batch_unit"] != items[0]["batch_unit"]
          and fresh[3]["confirm_code"] == code != original
          and any(all(word in msg for word in ("剩余甲", "剩余乙", code)) for msg in notices))


def check_mixed_legacy(ws, check):
    store = aps.ApprovalStore(ws / "mixed_legacy")
    records = [_make(store, channel="web_portal", batch_id="legacy"), _make(store, "有效邮件", batch_id="legacy")]
    for rec in records:
        rec.pop("batch_unit")
        store._write(rec)
    cards = []
    bridge.resend_legacy_cards(store, cards.append)
    invalid, valid = [store.get(rec["approval_id"]) for rec in records]
    check("FINAL-6 混合旧批次保留有效邮件并补卡", invalid["status"] == "CANCELLED"
          and valid["status"] == "PENDING" and valid["confirm_code"] != records[1]["confirm_code"]
          and any(valid["confirm_code"] in card and "有效邮件" in card for card in cards))


def check_numbered_cancel(ws, check):
    store = aps.ApprovalStore(ws / "numbered_cancel")
    _make(store)
    _make(store)
    other, target = store.list_records(status="PENDING")
    msg = {"chat": {"id": 1}, "text": "取消提交 1 " + target["confirm_code"]}
    state = {"approval_numbers": {"1": target["approval_id"], "2": other["approval_id"]}}
    saved = ws / "numbered_cancel.json"
    bridge.begin_in_flight_turn(state, saved, [], [{"message": msg}], approval_store=store)
    _, updates = bridge.recover_in_flight_state(json.loads(saved.read_text()), saved, allowed_chat_id="1",
                                                send_text_fn=lambda *_: None, approval_store=store)
    _handle(ws, store, updates[0]["message"], [], [], [])
    check("FINAL-7 缓冲取消按出卡编号恢复", target["confirm_code"] not in saved.read_text()
          and store.get(target["approval_id"])["status"] == "CANCELLED"
          and store.get(other["approval_id"])["status"] == "PENDING")


def check_worker_retry(ws, check):
    store = aps.ApprovalStore(ws / "worker_retry")
    first, second = [_make(store, label, batch_id="worker") for label in ("工作甲", "工作乙")]
    ids = [r["approval_id"] for r in (first, second)]
    attempts = []
    def transient(_, card):
        attempts.append(card)
        if len(attempts) == 1:
            raise OSError("offline")
    send_worker_cards(ids, store, "1", transient, None, None, None)
    delivered = len(attempts) == 2 and all(label in attempts[-1] for label in ("工作甲", "工作乙"))
    send_worker_cards(ids[:1], store, "1", lambda *_: (_ for _ in ()).throw(OSError("offline")), None, None, None)
    cards = []
    bridge.resend_legacy_cards(store, cards.append)
    bridge.resend_legacy_cards(store, cards.append)
    check("FINAL-9 工作卡发送成功后去重，失败可补发", delivered and len(cards) == 1 and cards[0] == attempts[-1])


def check_pending_year(ws, check):
    store = aps.ApprovalStore(ws / "year")
    rec = _make(store)
    # A legacy ID suffix can itself be a valid locator. Keep this fixture unrelated.
    while rec["approval_id"].endswith("2026"):
        store.cancel(rec["approval_id"])
        rec = _make(store)
    prompts = []
    _handle(ws, store, {"text": "2026"}, [], prompts, [])
    saved = {}
    bridge.begin_in_flight_turn(saved, None, [{"text": "2026"}], approval_store=store)
    check("FINAL-10 唯一待批时案件年份仍进入对话", len(prompts) == 1 and "2026" in prompts[0]
          and not store.get(rec["approval_id"]).get("wrong_attempts")
          and not bridge.should_bypass_coalesce({"text": "2026"}, approval_store=store)
          and not bridge._is_approval_commit_batch(saved["in_flight_batch"]))


def check_final_review(ws, check):
    check_native_card(ws, check)
    check_batch_restart(ws, check)
    check_petition_executor(ws, check)
    check_mixed_legacy(ws, check)
    check_numbered_cancel(ws, check)
    check_worker_retry(ws, check)
    check_pending_year(ws, check)
