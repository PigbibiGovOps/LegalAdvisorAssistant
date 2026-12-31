"""Regression checks for contextual codes, changed batches and web approval cards."""
import json
import time
from unittest.mock import patch

import advisor_ops
import approval_store as aps
import channel_adapters as ca
import telegram_agy_bridge as bridge


def _record(store, label, *, batch="", payload=None, channel="womail"):
    return store.create(channel=channel, target_label=label, summary=label, batch_id=batch,
                        payload=payload or {}, gate_report={"passed": True})


def check_contextual_codes(ws, check):
    store = aps.ApprovalStore(ws / "context_codes")
    with patch("secrets.token_hex", return_value="abcdefabcdef"):
        rec = _record(store, "查询进度")
    rec["confirm_code"] = "2026"  # A legacy code which can coincide with ordinary business data.
    store._write(rec)
    business = ("赔偿12026元，确认2026元，确认2026-12-24，案号（2026）示例字第2026号，"
                "联系电话 000-2026-0000，查询码 2026，编号 EX2026")
    cases = {
        "「2026」！": "「[确认码]」！",
        "确认2026，取消 2026": "确认[确认码]，取消 [确认码]",
        "我用2026确认，查询码 2026 确认过了": "我用[确认码]确认，查询码 2026 确认过了",
        "确认码为2026，验证码：2026": "确认码为[确认码]，验证码：[确认码]",
        business: business,
    }
    check("REWORK-1a 只遮盖明确给出的确认码", all(aps.mask_codes(k, [rec]) == v for k, v in cases.items()))
    payload = {"confirm_code": "2026", "金额": "2026", "详情": business, "备注": "确认2026"}
    check("REWORK-1b 命令行保留独立的数值字段并移除确认码字段",
          advisor_ops._model_view(payload, [rec]) == {"金额": "2026", "详情": business, "备注": "确认[确认码]"})
    with patch("secrets.randbelow", side_effect=[900, 1026, 1099, 1100, 7300, 3281]):
        check("REWORK-1c 生成器跳过年份与整百数", aps._generate_4digit_code() == "4281")

    prompts = []
    with patch.object(bridge, "default_extra_dirs", return_value=[]):
        bridge.handle_message_batch(
            [{"chat": {"id": 1}, "text": business}, {"chat": {"id": 1}, "text": "「2026」"},
             {"chat": {"id": 1}, "text": "确认提交2026，请保留金额12026元"}],
            allowed_chat_id="1", state={}, workspace=ws, agy_bin="agy", mode=None, model=None,
            approval_store=store, send_text_fn=lambda *_: None,
            exec_agy_fn=lambda cmd, _: (prompts.append(cmd[2]) or (0, '{"response":"ok"}', "")))
    check("REWORK-1d 合并消息中保留案情原文并按消息边界处理回码",
          len(prompts) == 1 and business in prompts[0] and "「2026」" not in prompts[0]
          and "确认提交[确认码]，请保留金额12026元" in prompts[0])


def _exit_unit(store, rec, action):
    if action == "expire":
        store._write({**rec, "expires_at": 0})
    else:
        getattr(store, action)(rec["approval_id"])


def _reply(store, ws, text, sent, commits):
    bridge.handle_message_batch(
        [{"chat": {"id": 1}, "text": text}], allowed_chat_id="1", state={}, workspace=ws,
        agy_bin="agy", mode=None, model=None, approval_store=store,
        send_text_fn=lambda _, msg: sent.append(msg),
        exec_agy_fn=lambda *_: (_ for _ in ()).throw(AssertionError("Unexpected model call")),
        commit_fn=lambda aid: commits.append(aid) or {"ok": True, "receipt": {}})


def check_changed_units(ws, check):
    for action in ("cancel", "request_revision", "expire"):
        store = aps.ApprovalStore(ws / ("changed_" + action))
        a, b, c = [_record(store, label, batch="set") for label in ("剩余甲", "退出乙", "剩余丙")]
        store.card_records(a["approval_id"])
        late = _record(store, "另批丁", batch="set")
        _exit_unit(store, b, action)
        old = a["confirm_code"]
        sent, commits = [], []
        if action == "request_revision":
            group = store.card_records(b["approval_id"])
            check("REWORK-2a 原卡入口重发完整剩余清单",
                  [r["approval_id"] for r in group] == [a["approval_id"], c["approval_id"]])
        _reply(store, ws, old, sent, commits)
        fresh = store.get(a["approval_id"])
        card = sent[-1]
        check(f"REWORK-2b {action} 后旧码显示剩余成员与新码",
              not commits and fresh["confirm_code"] != old and fresh["batch_unit"] != a["batch_unit"]
              and all(word in card for word in ("已变更", "剩余甲", "剩余丙", fresh["confirm_code"]))
              and all(word not in card for word in ("退出乙", "另批丁")))
        _reply(store, ws, old, sent, commits)
        check(f"REWORK-2c {action} 后再次使用旧码只重发新卡",
              not commits and sent[-1] == card and not store.get(a["approval_id"]).get("wrong_attempts"))
        _reply(store, ws, fresh["confirm_code"], sent, commits)
        check(f"REWORK-2d {action} 后新码仅批准新卡所列成员",
              commits == [a["approval_id"], c["approval_id"]] and store.get(late["approval_id"])["status"] == "PENDING")


def check_web_cards(ws, check):
    store = aps.ApprovalStore(ws / "web_card_cases")
    files = [ws / name for name in ("拟上传甲.txt", "拟上传乙.txt")]
    for path in files:
        path.write_text("example")
    goal = {"agent_goal": "提交已填写的事项", "portal_url": "https://review.example/draft",
            "field_values": {"诉求": "甲" * 74, **{f"资料{i}": str(i) for i in range(16)}},
            "upload_map": {"材料": [str(files[0])]}}
    spec = {"url": "https://forms.example/start", "submit_selector": "#send", "steps": [
        {"action": "fill", "selector": "#request", "label": "事项", "value": "真实填写值"},
        {"action": "select", "selector": "#type", "label": "示例选项", "value": "未使用"},
        {"action": "upload", "selector": "#file", "files": str(files[1])}]}
    spec_file = ws / "form_plan.json"
    spec_file.write_text(json.dumps(spec))
    first = _record(store, "材料甲", channel="web_portal", batch="pair", payload=goal)
    for key, value in (("prefill_spec_json", str(spec_file)), ("prefill_spec", spec), ("spec", spec)):
        second = _record(store, "材料乙", channel="web_portal", batch="pair",
                         payload={key: value, "field_values": {"诱饵": "无关内容"}})
        combined = aps.format_batch_telegram_card([first, second])
        for rec, markers in ((first, ("review.example", "提交已填写的事项", "甲" * 74, "资料15", files[0].name)),
                             (second, ("forms.example", "真实填写值", "#type", "示例选项", files[1].name))):
            single = aps.format_telegram_card(rec)
            check(f"REWORK-3a {key} {rec['summary']}的单卡、批卡均展示实际提交内容",
                  all(word in single and word in combined for word in markers)
                  and all(word not in combined for word in ("未使用", "无关内容")))
        check(f"REWORK-3b {key} 引用的上传材料可供预览", aps.preview_documents(second) == [files[1]])
    check("REWORK-3c upload_map 引用的材料可供预览", aps.preview_documents(first) == [files[0]])
    store.card_records(first["approval_id"])
    files[0].write_text("changed")
    try:
        store.approve_unit(first["approval_id"], confirm_code=first["confirm_code"])
    except aps.ApprovalError:
        pass
    check("REWORK-3d 已展示的上传文件同路径等长换内容会作废整批",
          all(r["status"] == "CANCELLED" for r in store.list_records()))

    for key, value in (("prefill_spec", spec), ("prefill_spec_json", str(spec_file))):
        payload = {key: value, "portal_url": "https://other.example/start"}
        try:
            ca.get_adapter("web_portal", approval_store=store).prepare(payload)
        except ca.AdapterError as exc:
            refused = "网站" in str(exc)
        else:
            refused = False
        check(f"REWORK-3e {key} 与申报材料主机不一致时拒绝建单", refused and not store.has_pending())


def check_replacement_integrity(ws, check):
    store = aps.ApprovalStore(ws / "rotation_integrity")
    upload = ws / "batch_document.txt"
    upload.write_text("before")
    a = _record(store, "含文件", batch="review", payload={"docs": [str(upload)]})
    b = _record(store, "退回", batch="review")
    store.card_records(b["approval_id"])
    store.request_revision(b["approval_id"])
    upload.write_text("edited")
    try:
        store.card_records(a["approval_id"])
    except aps.ApprovalError:
        pass
    check("REWORK-2e 成员退出时仍按原卡摘要核验剩余文件",
          store.get(a["approval_id"])["status"] == "CANCELLED" and store.get(b["approval_id"])["status"] == "REVISION_REQUESTED")

    group = [_record(store, name, batch="again") for name in ("甲", "乙", "丙")]
    first, second, last = [rec["approval_id"] for rec in group]
    original_code = store.card_records(first)[0]["confirm_code"]
    store.cancel(first)
    second_code = store.card_records(last)[0]["confirm_code"]
    store.cancel(second)
    restarted = aps.ApprovalStore(store.store_dir)
    survivor, = restarted.card_records(first)
    check("REWORK-2f 再次缩批后重启仍能找回最后一项，两次旧码仅定位新卡",
          survivor["approval_id"] == last and len({original_code, second_code, survivor["confirm_code"]}) == 3
          and all(bridge.match_text_approval_command(code, [survivor])[0] == "locate"
                  for code in (original_code, second_code)))


def check_web_cli_host(ws, check):
    payload_file = ws / "mismatched_plan.json"
    payload_file.write_text(json.dumps({"portal_url": "https://review.example",
                                      "spec": {"url": "https://elsewhere.example", "submit_selector": "#submit"}}))
    import contextlib
    import io
    import os
    import sys

    directory = ws / "cli_host"
    output = io.StringIO()
    with patch.dict(os.environ, {"APPROVAL_STORE_DIR": str(directory)}), contextlib.redirect_stdout(output), patch.object(
        sys, "argv", ["advisor_ops", "prepare-web", "--channel", "12309", "--payload-json", str(payload_file)]
    ):
        rc = advisor_ops.main()
    check("REWORK-3f prepare-web 发现目标主机不一致时不创建待批单",
          rc != 0 and "网站" in json.loads(output.getvalue())["error"] and not aps.ApprovalStore(directory).has_pending())
    check_day_long_cards(ws, check)


def check_day_long_cards(ws, check):
    """A card waits a day for the owner. What the owner approved is carried out now or not at all."""
    store = aps.ApprovalStore(ws / "day_long")
    real = time.time
    with patch("time.time", side_effect=lambda: real() + shift[0]):
        shift = [0]
        first, late, changed = [_record(store, label, payload=body) for label, body in
                                (("材料甲", None), ("材料乙", None), ("材料丙", {"subject": "原文"}))]
        code = {r["approval_id"]: r["confirm_code"] for r in (first, late, changed)}
        shift[0] = 23 * 3600
        check("REWORK-4a a card can still be answered the next morning, and no longer stops the memory from being tidied",
              store.has_pending() and not store.has_pending(within=3600))
        store._write({**store.get(changed["approval_id"]), "payload": {"subject": "改过"}})
        try:
            store.approve(changed["approval_id"], confirm_code=code[changed["approval_id"]])
            refused = False
        except aps.ApprovalError:
            refused = True
        check("REWORK-4b changed content still cancels the card",
              refused and store.get(changed["approval_id"])["status"] == "CANCELLED")
        done = store.approve(first["approval_id"], confirm_code=code[first["approval_id"]])
        left = done["expires_at"] - real() - shift[0]
        shift[0] += 3700
        check("REWORK-4c an approval that was not carried out ends after an hour, a card after a day",
              done["status"] == "APPROVED" and 3500 < left <= 3600
              and [store.get(r["approval_id"])["status"] for r in (first, late)] == ["EXPIRED", "EXPIRED"])
