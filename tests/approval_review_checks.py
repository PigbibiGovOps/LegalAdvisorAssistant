"""Regression checks for owner replies, durable approvals and delivery."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import os
import sys
from unittest.mock import patch

import advisor_ops as ops
import approval_store as aps
import channel_adapters as ca
import session_manager
import telegram_agy_bridge as bridge


def _make(store, label="材料", **kwargs):
    return store.create(target_label=label, summary=label, payload=kwargs.pop("payload", {}),
                        channel=kwargs.pop("channel", "womail"), gate_report={"passed": True}, **kwargs)


def _handle(ws, store, message, replies, prompts, commits):
    bridge.handle_message_batch(
        [{"chat": {"id": 1}, **message}], allowed_chat_id="1", state={}, workspace=ws,
        agy_bin="agy", mode=None, model=None, approval_store=store, extra_dirs=[],
        send_text_fn=lambda _, msg: replies.append(msg),
        exec_agy_fn=lambda cmd, _: (prompts.append(cmd[2]) or (0, '{"response":"ok"}', "")),
        commit_fn=lambda aid: commits.append(aid) or {"ok": True, "receipt": {}})


def check_reply_recovery(ws, check):
    store = aps.ApprovalStore(ws / "review_replies")
    replies, prompts, commits = [], [], []
    _handle(ws, store, {"text": "2026"}, replies, prompts, commits)
    check("REV-10 案件年份进入对话", len(prompts) == 1 and "2026" in prompts[0]
          and not bridge.should_bypass_coalesce({"text": "2026"}, approval_store=store))
    for punctuation in ("?", "？"):
        rec = _make(store)
        code = rec["confirm_code"]
        _handle(ws, store, {"text": code + punctuation}, replies, prompts, commits)
        check("REV-1 问号回码重显卡片 " + punctuation, not commits and code in replies[-1]
              and store.get(rec["approval_id"])["status"] == "PENDING")
        store.cancel(rec["approval_id"])

    target, other = _make(store), _make(store)
    state_file = ws / "review_state.json"
    buffered = {"chat": {"id": 1}, "text": "取消 " + target["confirm_code"]}
    bridge.begin_in_flight_turn({}, state_file, [], [{"message": buffered}], approval_store=store)
    saved = state_file.read_text()
    _, updates = bridge.recover_in_flight_state(json.loads(saved), state_file, allowed_chat_id="1",
                                               send_text_fn=lambda *_: None, approval_store=store)
    _handle(ws, store, updates[0]["message"], replies, prompts, commits)
    check("REV-9 重启后只取消缓冲消息指定的一单", buffered["text"] not in saved
          and store.get(target["approval_id"])["status"] == "CANCELLED"
          and store.get(other["approval_id"])["status"] == "PENDING")


def check_interrupted_batch(ws, check):
    store = aps.ApprovalStore(ws / "review_transition")
    first, second = [_make(store, batch_id="pair") for _ in range(2)]
    aid, other = first["approval_id"], second["approval_id"]
    code = store.card_records(aid)[0]["confirm_code"]
    write = store._write

    def interrupt(rec):
        if rec["approval_id"] == other and rec["status"] == "APPROVED":
            raise OSError("simulated interruption")
        write(rec)

    with patch.object(store, "_write", side_effect=interrupt), contextlib.suppress(OSError):
        store.approve_unit(aid, confirm_code=code)
    restarted = aps.ApprovalStore(store.store_dir)
    try:
        restarted.verify_ready_for_commit(aid)
        blocked = False
    except aps.ApprovalError:
        blocked = True
    try:
        resumed = restarted.approve_unit(other, confirm_code=code)
    except aps.ApprovalError:
        resumed = []
    check("REV-6 批量写入中断时不能部分提交，重试可完成原批",
          blocked and [r["approval_id"] for r in resumed] == [aid, other]
          and all(restarted.verify_ready_for_commit(i)["status"] == "APPROVED" for i in (aid, other)))


def _legacy_digest(rec, files=None):
    material = {"channel": rec["channel"], "payload": rec["payload"],
                "files": files or [["docs", []], ["attachments", []]]}
    canonical = json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def check_digest_upgrade(ws, check):
    path = ws / "review-upload.txt"
    for key in ("upload_map", "spec"):
        store = aps.ApprovalStore(ws / ("review_legacy_" + key))
        path.write_text("sample")
        payload = {"agent_goal": "测试", key: {"材料": [str(path)]} if key == "upload_map" else {
            "submit_selector": "#send", "steps": [{"action": "upload", "files": [str(path)]}]}}
        rec = _make(store, channel="web_portal", payload=payload)
        rec["payload_hash"] = _legacy_digest(rec)
        rec.pop("payload_hash_version", None)
        store._write(rec)
        replies, prompts, commits = [], [], []
        _handle(ws, store, {"text": rec["confirm_code"]}, replies, prompts, commits)
        fresh = store.get(rec["approval_id"])
        rotated = (fresh["status"] == "PENDING" and fresh["confirm_code"] != rec["confirm_code"]
                   and fresh["confirm_code"] in replies[-1] and path.name in replies[-1])
        path.write_text("edited")
        if rotated:
            _handle(ws, store, {"text": fresh["confirm_code"]}, replies, prompts, commits)
        check("REV-7 旧摘要核验、换码并绑定上传文件 " + key, rotated and not commits
              and store.get(rec["approval_id"])["status"] == "CANCELLED")


def check_frozen_digest_upgrade(ws, check):
    store = aps.ApprovalStore(ws / "review_frozen_digest")
    path = ws / "frozen-upload.txt"
    path.write_text("bound")
    payload = {"agent_goal": "测试", "upload_map": {"材料": [str(path)]}}
    first = _make(store, channel="web_portal", batch_id="set", payload=payload)
    second = _make(store, batch_id="set")
    aid, code = first["approval_id"], first["confirm_code"]
    store.card_records(aid)
    snapshot_path = store._snapshot_path(first)
    snapshot = json.loads(snapshot_path.read_text())
    first["payload_hash"] = snapshot["members"][aid] = _legacy_digest(first)
    first.pop("payload_hash_version", None)
    store._write(first)
    snapshot_path.write_text(json.dumps(snapshot))
    with contextlib.suppress(aps.ApprovalError):
        store.approve_unit(aid, confirm_code=code)
    fresh = store.get(aid)
    try:
        approved = store.approve_unit(aid, confirm_code=fresh["confirm_code"])
    except aps.ApprovalError:
        approved = []
    check("REV-7b 已冻结旧卡换码后仍一次批准原批", fresh["status"] == "PENDING"
          and fresh["confirm_code"] != code and [r["approval_id"] for r in approved] == [aid, second["approval_id"]])


def check_delivery_failure(ws, check):
    store = aps.ApprovalStore(ws / "review_delivery")
    draft = ws / "review-mail.json"
    draft.write_text(json.dumps({"subject": "测试", "body": "测试", "to": ["test@example.gov.cn"]}))
    output = io.StringIO()
    with patch.dict(os.environ, {"APPROVAL_STORE_DIR": str(store.store_dir), "TELEGRAM_CHAT_ID": "1",
                                 "TELEGRAM_BOT_TOKEN": "test"}), contextlib.redirect_stdout(output), patch.object(
        sys, "argv", ["advisor_ops", "prepare", "--channel", "womail", "--payload-json", str(draft), "--notify-telegram"]
    ), patch.object(ops.tg, "tg_send_document"), patch.object(ops.tg, "tg_send_text", side_effect=RuntimeError("rejected")):
        rc = ops.main()
    rec, = store.list_records()
    sent = []
    bridge.resend_legacy_cards(store, sent.append)
    check("REV-8 通知失败返回错误，原卡可以补发", rc != 0 and not json.loads(output.getvalue())["ok"]
          and rec["status"] == "PENDING" and rec["confirm_code"] not in output.getvalue()
          and len(sent) == 1 and rec["confirm_code"] in sent[0])


def check_petition_plan(ws, check):
    store = aps.ApprovalStore(ws / "review_petition")
    upload = ws / "bound.txt"
    upload.write_text("sample")
    spec = {"url": "https://forms.example/test", "submit_selector": "#send", "steps": [
        {"action": "fill", "selector": "#body", "value": "方案正文"},
        {"action": "upload", "selector": "#file", "files": [str(upload)]}]}
    path = ws / "petition-spec.json"
    path.write_text(json.dumps(spec))
    rec = _make(store, channel="petition", payload={"body_text": "不同正文", "prefill_spec_json": str(path)})
    aid = rec["approval_id"]
    store.approve(aid, confirm_code=rec["confirm_code"])
    adapter = ca.get_adapter("petition", region="guangdong", approval_store=store)
    with patch.object(adapter, "_commit_live_petition_submission", return_value={"confirmed": True}) as native, patch.object(
        session_manager, "run_prefill_auto_submit", return_value={"ok": True, "confirmed": True, "receipt_no": "SAMPLE-908"}
    ) as planned, patch.dict(os.environ, {"LEGAL_LEDGER_PATH": str(ws / "review-ledger.md")}):
        result = adapter.commit(aid)
    card = aps.format_telegram_card(rec)
    check("REV-4 信访执行卡片绑定的字段和上传", result["ok"] and not native.called and planned.called
          and planned.call_args.kwargs["spec"]["steps"][0] == spec["steps"][0]
          and Path(planned.call_args.kwargs["spec"]["steps"][1]["files"][0]).name == upload.name
          and "方案正文" in card and upload.name in card and "不同正文" not in card)


def check_review(ws, check):
    check_reply_recovery(ws, check)
    check_interrupted_batch(ws, check)
    check_digest_upgrade(ws, check)
    check_frozen_digest_upgrade(ws, check)
    check_delivery_failure(ws, check)
    check_petition_plan(ws, check)
