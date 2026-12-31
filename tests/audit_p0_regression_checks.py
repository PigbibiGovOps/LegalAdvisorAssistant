#!/usr/bin/env python3
"""Regression suite for 2026-12 comprehensive audit Batch 1 (P0-1..P0-7, P1-2, P1-13)."""
from __future__ import annotations

import datetime as dt
import io
import ipaddress
import json
import os
import shutil
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import advisor_ops as ops
import approval_store as aps
import auth_challenge as ac
import broker_policy
import case_event_bus as bus
import channel_adapters as ca
import court_service
import intake_official_doc as intake
import lead_12315_router as l12315
import legal_deadlines as ld
import petition_receipts
import quiet_messages as quiet
import session_manager as sm
import telegram_agy_bridge as bridge
import telegram_inbox as inbox
import trusted_runtime
import watch_progress as progress
import web_agent_submission as was


def run(check) -> None:
    # P0-1: Court judicial reconsideration (3/5/10 natural days) vs Administrative Reconsideration (working days)
    hint_court = bus.extract_deadline_from_hint(
        "自裁定书送达之日起10日内向上一级人民法院申请复议",
        start_date=dt.date(2026, 9, 29),
    )
    hint_pres = bus.extract_deadline_from_hint(
        "如不服本保全裁定，可在收到裁定书之日起五日内向本院申请复议一次",
        start_date=dt.date(2026, 9, 29),
    )
    hint_admin = bus.extract_deadline_from_hint(
        "请于收到行政复议补正通知书之日起5日内向本复议机关补正材料",
        start_date=dt.date(2026, 9, 29),
    )
    ruling_text = "示例市第一区人民法院\n执行裁定书\n（2026）示0005执异100号\n如不服本裁定，可以自本裁定书送达之日起十日内向上一级人民法院提交复议申请书。"
    parsed_ruling = intake.analyse_document(ruling_text, "2026-09-29")
    svc_res = court_service._read(
        {"date": "2026-09-29", "text": "测试", "custom_days": 3, "custom_who": "owner", "label": "罚款决定申请复议"},
        [],
        {},
    )
    check(
        "AUDIT-P0-1 法院司法复议(3/5/10日)严格按民诉法自然日计期，行政复议程序内仍按工作日计期",
        bool(hint_court and hint_court["due"] == "2026-10-09")
        and bool(hint_pres and hint_pres["due"] == "2026-10-08")
        and bool(hint_admin and hint_admin["due"] == "2026-10-12")
        and any(d.get("due") == "2026-10-09" for d in parsed_ruling.get("duties", []))
        and svc_res["duties"][0]["due"] == "2026-10-08"
        and ld._clock("请于中午11:30前到庭") == "11:30"
        and ld.RULES["procuratorate_receipt"]["kind"] == "working",
        f"court10={hint_court} pres5={hint_pres} admin5={hint_admin} ruling={parsed_ruling.get('duties')}",
    )

    # P1-2: Uncovered 2028 calendar year does not permanently silence organ overdue alerts & keeps warning note
    over_soon = progress.overdue(
        {"deadline_rule": "info_disclosure"},
        "待答复",
        "2027-12-20",
        dt.date(2028, 1, 20),
    )
    over_late = progress.overdue(
        {"deadline_rule": "info_disclosure"},
        "待答复",
        "2027-12-20",
        dt.date(2028, 2, 10),
    )
    uncovered_dl = ld.custom_deadline("2027-12-28", 10, "natural")
    short_msg = quiet.short_deadline(
        {**ld.stored_dates(uncovered_dl), "provisional": True},
        "提交材料",
    )
    check(
        "AUDIT-P1-2 跨入2028未覆盖年份留出节假日缓冲后正常触发机关超期提醒且保留待核对提示",
        over_soon is None
        and over_late is not None
        and "放假安排待核对" in short_msg
        and quiet.valid(short_msg),
        f"soon={over_soon} late={over_late} msg={short_msg}",
    )

    # P0-2: Guangdong SSO anonymity fail-closed on petition/gd_ysqgk & unified anonymous flag on hotline12345
    with tempfile.TemporaryDirectory() as td:
        store = aps.ApprovalStore(Path(td) / "approvals")
        pet = ca.PetitionAdapter(approval_store=store)
        ysq = ca.GdYsqgkAdapter(approval_store=store)
        hot = ca.Hotline12345Adapter(approval_store=store)
        pet_blocked = False
        ysq_blocked = False
        try:
            pet.prepare({"target_organ": "广东省信访局", "summary": "测试", "identity_mode": "anonymous"})
        except ca.AdapterError:
            pet_blocked = True
        try:
            ysq.prepare({"target_organ": "广东省政务服务和数据管理局", "summary": "测试", "identity_mode": "anonymous"})
        except ca.AdapterError:
            ysq_blocked = True
        hot_res = hot.prepare({"target_subject": "示例商户", "summary": "测试匿名反映", "identity_mode": "anonymous"})
        hot_rec = store.get(hot_res["approval_id"])
        check(
            "AUDIT-P0-2 实名SSO渠道(信访/信息公开)硬拒匿名模式，12345仅传identity_mode=anonymous亦同步匿名标记",
            pet_blocked
            and ysq_blocked
            and hot_res.get("anonymous") is True
            and hot_rec["payload"]["anonymous"] is True
            and "匿名反映" in hot_rec["target_label"],
            f"pet={pet_blocked} ysq={ysq_blocked} hot={hot_rec['target_label']}",
        )

    # P0-3: Sandbox broker rejects `--repo` on prepare-lead-12315, enforces repo allowlist, and blocks maybe_auto_commit
    repo_flag_blocked = False
    try:
        broker_policy.parse("advisor_ops", ["prepare-lead-12315", "--issue", "1", "--repo", "evil/repo"])
    except Exception:
        repo_flag_blocked = True
    untrusted_repo_blocked = False
    try:
        l12315.fetch_travel_issue(1, repo="evil/repo")
    except ValueError:
        untrusted_repo_blocked = True

    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        store_dir = tdir / "apr"
        pfile = tdir / "payload.json"
        pfile.write_text(
            json.dumps(
                {
                    "target_subject": "示例商户",
                    "summary": "日常服务监督",
                    "action_class": "hotline_12345_complaint",
                    "identity_mode": "real_name",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        auto_called = []
        buf = io.StringIO()
        with (
            patch.dict(os.environ, {"ADVISOR_BROKERED": "1", "APPROVAL_STORE_DIR": str(store_dir)}),
            patch.object(ops.autopol, "maybe_auto_commit", side_effect=lambda *a, **k: auto_called.append(1)),
            patch.object(sys, "argv", ["advisor_ops", "prepare", "--channel", "hotline12345", "--payload-json", str(pfile)]),
            redirect_stdout(buf),
        ):
            rc = ops.main()
        check(
            "AUDIT-P0-3 Broker沙箱模式硬禁prepare/prepare-lead-12315触发maybe_auto_commit并拒绝外部仓库参数",
            repo_flag_blocked and untrusted_repo_blocked and rc == 0 and not auto_called,
            f"repo_flag={repo_flag_blocked} allowlist={untrusted_repo_blocked} rc={rc} auto={auto_called}",
        )

    # P0-4: Dual-pending 4-digit code collision asks user instead of auto-committing, and /cancel clears active challenge
    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        store = aps.ApprovalStore(tdir / "apr")
        ch_store = ac.AuthChallengeStore(tdir / "chl")
        rec = store.create(
            channel="womail",
            target_label="政务邮箱",
            summary="碰撞测试邮件",
            payload={"to": ["office@example.gov.cn"], "subject": "测试", "body": "正文"},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        code = rec["confirm_code"]
        chl = ch_store.create_challenge(channel="court_online", kind="captcha", initial_status="WAITING_USER_CODE")
        sent_msgs: list[str] = []
        commits: list[str] = []
        relayed = inbox.relay(
            {"text": code},
            ch_store,
            bridge.extract_user_auth_code,
            sent_msgs.append,
            store,
        )
        # Silent POLLING_SMS must not swallow unrelated bare 4-digit text like "2026"
        chl_poll = ch_store.create_challenge(channel="petition", kind="sms", initial_status="POLLING_SMS")
        poll_swallowed = inbox.relay({"text": "2026"}, ch_store, bridge.extract_user_auth_code, sent_msgs.append, store)
        assert chl_poll["challenge_id"]
        # /cancel cancels active challenge without touching PENDING approval card
        ch_store.create_challenge(channel="court_online", kind="captcha", initial_status="WAITING_USER_CODE")
        bridge.handle_message_batch(
            [{"chat": {"id": 1}, "text": "/cancel"}],
            "1",
            {},
            tdir,
            "agy",
            None,
            None,
            lambda _c, t: sent_msgs.append(t),
            exec_agy_fn=lambda *_: (0, "", ""),
            approval_store=store,
            challenge_store=ch_store,
            commit_fn=lambda aid: commits.append(aid) or {"ok": True},
        )
        check(
            "AUDIT-P0-4 双挂起无引用4位碰撞码必先询问不误提交、静默轮询期不吞普通数字且/cancel同步取消验证挑战",
            relayed is True
            and any("登录验证码还是提交确认码" in m for m in sent_msgs)
            and not commits
            and store.get(rec["approval_id"])["status"] == "PENDING"
            and poll_swallowed is False
            and ch_store.get_active() is None,
            f"relayed={relayed} poll_swallowed={poll_swallowed} msgs={sent_msgs}",
        )

    # P0-5: Post-submit network request transmitted -> never reset final_submit_clicked; petition verifies baseline list
    fake_page = MagicMock()
    win = was.FinalClickWindow(fake_page, {})
    win.pending = True
    win.counter = MagicMock(count=1)
    reset_after_post = win.observe(fake_page, {"has_modal": False}, "not_submitted", baseline_known=True)
    fake_pet_adapter = SimpleNamespace(
        fetch_live_cases=lambda **_: {
            "ok": True,
            "list_verified": True,
            "cases": [{"query_code": "GD202612309999", "target_organ": "广东省信访局", "summary": "实况已入库核验"}],
        }
    )
    reconciled = petition_receipts.verified_result(
        fake_pet_adapter,
        before=set(),
        payload={"target_organ": "广东省信访局", "summary": "实况已入库核验"},
        result={"confirmed": False, "not_submitted": True, "note": "弹窗误判未提交"},
    )
    check(
        "AUDIT-P0-5 POST请求已发出后严禁重置提交点击态，且信访not_submitted先核查实况列表防漏记重提",
        reset_after_post is False
        and reconciled.get("confirmed") is True
        and reconciled.get("not_submitted") is False
        and reconciled.get("receipt_no") == "GD202612309999",
        f"reset={reset_after_post} reconciled={reconciled}",
    )

    # P0-6: Block loopback, RFC1918, cloud metadata, CGNAT/Tailscale, and file:// URLs
    link_local_meta = ipaddress.IPv4Address(bytes((169, 254, 169, 254)))
    cgnat_meta = ipaddress.IPv4Address(bytes((100, 100, 100, 200)))
    bad_urls = (
        "file:///etc/passwd",
        "http://127.0.0.1:8080/admin",
        "http://localhost:3000/",
        f"http://{link_local_meta}/latest/meta-data/",
        "http://192.168.1.1/",
        f"http://{cgnat_meta}/",
        "https://node.tailnet.ts.net/",
    )
    blocked_all = True
    for u in bad_urls:
        try:
            trusted_runtime.validate_public_portal_url(u)
            blocked_all = False
        except ValueError:
            pass
    allowed_gov = trusted_runtime.validate_public_portal_url("https://wsxf.gd.gov.cn/portal") == "https://wsxf.gd.gov.cn/portal"
    check(
        "AUDIT-P0-6 公网URL硬守卫拦截file://、127.0.0.1、localhost、RFC1918、云元数据与Tailscale地址",
        blocked_all and allowed_gov,
        f"blocked_all={blocked_all} allowed_gov={allowed_gov}",
    )

    # P0-7: /send confines paths via open_below, and reap_orphan_tailscale_funnels cleans dead-PID leases
    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        ws = tdir / "ws"
        (ws / "outbound").mkdir(parents=True)
        good_doc = ws / "outbound" / "ok.txt"
        good_doc.write_text("deliverable", encoding="utf-8")
        secret_env = tdir / "bot.env"
        secret_env.write_text("SECRET=1", encoding="utf-8")
        delivered: list[str] = []
        refusals: list[str] = []
        bridge.handle_message_batch(
            [{"chat": {"id": 1}, "text": f"/send {secret_env}"}],
            "1",
            {},
            ws,
            "agy",
            None,
            None,
            lambda _c, t: refusals.append(t),
            send_doc_fn=lambda _c, p, _cap: delivered.append(p.name),
            exec_agy_fn=lambda *_: (0, "", ""),
        )
        bridge.handle_message_batch(
            [{"chat": {"id": 1}, "text": "/send outbound/ok.txt"}],
            "1",
            {},
            ws,
            "agy",
            None,
            None,
            lambda _c, t: refusals.append(t),
            send_doc_fn=lambda _c, p, _cap: delivered.append(p.name),
            exec_agy_fn=lambda *_: (0, "", ""),
        )
        ops_dir = tdir / "cfg" / "ops"
        ops_dir.mkdir(parents=True)
        lease_file = ops_dir / "tailscale_funnel_443.json"
        lease_file.write_text(
            json.dumps({"pid": 99999999, "https_port": 443, "tailscale_bin": shutil.which("true") or "true", "expires_at": 1}),
            encoding="utf-8",
        )
        reaped = sm.reap_orphan_tailscale_funnels(tdir / "cfg")
        check(
            "AUDIT-P0-7 /send越界机密路径被open_below拒绝、白名单文件正常投递且孤儿Tailscale Funnel租约自动回收",
            delivered == ["ok.txt"] and len(refusals) == 1 and reaped == [443] and not lease_file.exists(),
            f"delivered={delivered} refusals={refusals} reaped={reaped}",
        )
