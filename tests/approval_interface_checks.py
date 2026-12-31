"""Regression checks for preparation and owner confirmation interfaces."""
import contextlib
import io
import json
import re
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import advisor_ops as ops
import approval_store as aps
import channel_adapters as ca


def rejects_interactive(adapter):
    try:
        adapter.prepare({"summary": "测试事项", "target_organ": "示例单位"})
    except ca.AdapterError as exc:
        return "agent_goal" in str(exc)
    return False



def _shown(code, text):
    """The code as a number of its own. A random code can also be a part of the channel number 12309."""
    return re.search(rf"(?<!\d){code}(?!\d)", text) is not None


def check_prepare_cli(wp_store, tmp, check):
    check("AUTH-16 通用站及别名缺少提交方式时须重新准备",
          all(rejects_interactive(ca.get_adapter(ch, approval_store=wp_store))
              for ch in ("web_portal", "12309", "judicial", "regulatory"))
          and not wp_store.has_pending())


    draft = tmp / "cli_payload.json"
    def run_cli(*args):
        output = io.StringIO()
        with patch.object(sys, "argv", ["advisor_ops", *args]), contextlib.redirect_stdout(output):
            status = ops.main()
        return status, json.loads(output.getvalue())

    with patch.dict(os.environ, {"APPROVAL_STORE_DIR": str(wp_store.store_dir)}):
        with patch.object(sys, "argv", ["advisor_ops", "approve", "--approval-id", "apr_test"]), contextlib.redirect_stderr(io.StringIO()):
            try:
                ops.main()
            except SystemExit as exc:
                rejected = exc.code == 2
            else:
                rejected = False
        check("AUTH-16e 命令行无批准入口", rejected)
        draft.write_text(json.dumps({"summary": "测试"}))
        rc, err = run_cli("prepare-web", "--channel", "12309", "--payload-json", str(draft))
        check("AUTH-16a prepare-web 建单前要求可执行的提交方案",
              rc != 0 and "agent_goal" in err["error"] and not wp_store.has_pending())
        owner_cards = []
        for title, verb, channel in (("第一项", "prepare", "womail"), ("第二项", "prepare-web", "12309")):
            payload = {"subject": title, "summary": title, "body": "测试正文", "to": ["test@example.gov.cn"],
                       "agent_goal": "提交已核对的材料", "batch_id": "cli"}
            draft.write_text(json.dumps(payload))
            options = ["--notify-telegram"] if verb == "prepare-web" else []
            with patch.object(ops, "_make_tg_notifiers", side_effect=lambda enabled:
                              (None, owner_cards.append if enabled else None)):
                rc, public = run_cli(verb, "--channel", channel, "--payload-json", str(draft), *options)
            code = wp_store.get(public["approval_id"])["confirm_code"]
            check(f"AUTH-16b {verb} 模型输出只含无确认码摘要",
                  rc == 0 and "confirm_code" not in public and not _shown(code, public["card_text"])
                  and not _shown(code, public["batch_card_text"]))
        _, listing = run_cli("list-approvals")
        check("AUTH-16c 通知呈现完整批次，查询列表隐藏确认码",
              all(t in owner_cards[0] for t in ("第一项", "第二项", code))
              and all("confirm_code" not in r for r in listing))
        with patch.object(ops.l12315, "fetch_travel_issue", return_value={}), patch.object(
            ops.l12315, "build_12315_report_payload",
            return_value={"summary": "测试价格欺诈", "target_enterprise": "示例企业", "kind": "report"},
        ):
            rc, public = run_cli("prepare-lead-12315", "--issue", "1")
        check("AUTH-16d 线索出卡输出隐藏确认码",
              rc == 0 and "confirm_code" not in public
              and not _shown(wp_store.get(public["approval_id"])["confirm_code"], public["card_text"]))


def check_wrong_attempts(store, rec, check):
    try:
        store.approve(rec["approval_id"])
    except TypeError:
        missing_rejected = True
    else:
        missing_rejected = False

    def attempt(_):
        try:
            aps.ApprovalStore(store.store_dir).approve(rec["approval_id"], confirm_code="0000")
        except aps.ApprovalError:
            return True
        return False

    with ThreadPoolExecutor(max_workers=5) as pool:
        rejected = list(pool.map(attempt, range(5)))
    after = store.get(rec["approval_id"])
    check("GOV-9 审批接口要求确认码，并发输错五次后原子作废",
          missing_rejected and all(rejected) and after["status"] == "CANCELLED"
          and after["wrong_attempts"] == 5 and "五次" in after["cancel_reason"])


def check_snapshot_hash(store, check):
    first = store.create(channel="womail", target_label="甲", summary="甲", payload={"subject": "甲"},
                         gate_report={"passed": True}, batch_id="snapshot")
    second = store.create(channel="womail", target_label="乙", summary="乙", payload={"subject": "乙"},
                          gate_report={"passed": True}, batch_id="snapshot")
    store.card_records(first["approval_id"])
    second["payload"]["subject"] = "另一个主题"
    second["payload_hash"] = aps.compute_payload_hash("womail", second["payload"])
    store._write(second)
    try:
        store.approve(first["approval_id"], confirm_code=first["confirm_code"])
        frozen_blocked = False
    except aps.ApprovalError:
        frozen_blocked = True
    check("OPS-61 批量确认核对出卡时冻结的每项载荷摘要",
          frozen_blocked and all(store.get(r["approval_id"])["status"] == "PENDING" for r in (first, second)))
    for r in (first, second):
        store.cancel(r["approval_id"])
