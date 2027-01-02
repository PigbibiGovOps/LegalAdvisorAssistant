#!/usr/bin/env python3
"""Regression tests for the narrow B-level routine-email authorization."""
from __future__ import annotations

import isolated_home, datetime as dt  # noqa: E401, F401  (isolated_home must stay first)
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import approval_store as aps  # noqa: E402
import autonomy_policy as ap  # noqa: E402
from trusted_boundary_checks import routine_attachment
from autonomy_execution_checks import PreSubmissionError, check_authorized_execution, check_petition_categories, pre_submit_failure

def run_tests() -> None:
    results: list[tuple[str, bool, str]] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        results.append((name, cond, detail))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))

    with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"LEGAL_CASES_DIR": td}):
        tmp = Path(td)
        store = aps.ApprovalStore(tmp / "approvals")
        future = (dt.date.today() + dt.timedelta(days=14)).isoformat()
        policy_path = tmp / "autonomy.json"
        policy_path.write_text(json.dumps({
            "enabled": True,
            "trial_until": future,
            "channels": ["womail"],
            "actions": ["routine_inquiry", "document_request"],
            "allowed_recipient_domains": ["gov.cn"],
            "require_prior_recipient": True,
            "max_per_day": 3,
        }, ensure_ascii=False), encoding="utf-8")
        policy = ap.load_policy(policy_path)

        # Seed a prior successful send to the official recipient.
        prior = store.create(
            channel="womail",
            target_label="沃邮箱 → 政务邮箱",
            summary="历史事项",
            payload={"to": ["office@example.gov.cn"], "subject": "历史事项", "body": "历史正文"},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        store.approve(prior["approval_id"], confirm_code=store.get(prior["approval_id"])["confirm_code"])
        store.mark_submitted(prior["approval_id"], {"status": "SUBMITTED"})

        base_payload = {
            "action_class": "routine_inquiry",
            "to": ["office@example.gov.cn"],
            "case_ref": "WT20261210001",
            "signer": "测试委托人",
            "contact": "test@example.com",
            "subject": "调用方想覆盖的主题",
            "body": "调用方想覆盖的正文",
        }
        rendered = ap.render_payload(dict(base_payload), policy)
        check(
            "AUTO-1 B级固定模板覆盖调用方正文/主题",
            rendered["subject"] == "关于WT20261210001办理进度的查询"
            and "WT20261210001" in rendered["body"]
            and "调用方想覆盖" not in rendered["body"]
            and rendered["autonomy_template"] == "routine_inquiry",
            rendered["subject"],
        )

        record = store.create(
            channel="womail",
            target_label="沃邮箱 → 政务邮箱",
            summary="进度查询",
            payload=rendered,
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        allowed, reason = ap.evaluate(record, store, policy)
        check("AUTO-2 合法B级例行查询被授权", allowed, reason)

        # 3. Any attachment or CC/BCC is out of scope.
        with_att = routine_attachment(tmp, rendered)
        rec_att = store.create(channel="womail", target_label="x", summary="x", payload=with_att, gate_report={"passed": True})
        ok_att, why_att = ap.evaluate(rec_att, store, policy)
        with_cc = dict(rendered); with_cc["cc"] = ["other@example.gov.cn"]
        rec_cc = store.create(channel="womail", target_label="x", summary="x", payload=with_cc, gate_report={"passed": True})
        ok_cc, why_cc = ap.evaluate(rec_cc, store, policy)
        check("AUTO-3 B级禁止附件/抄送", not ok_att and not ok_cc, f"{why_att} | {why_cc}")

        # 4. Non-official recipient / non-womail channel denied.
        bad_to = dict(rendered); bad_to["to"] = ["someone@example.com"]
        rec_bad_to = store.create(channel="womail", target_label="x", summary="x", payload=bad_to, gate_report={"passed": True})
        ok_bad_to, why_bad_to = ap.evaluate(rec_bad_to, store, policy)
        rec_bad_ch = store.create(channel="email", target_label="x", summary="x", payload=rendered, gate_report={"passed": True})
        ok_bad_ch, why_bad_ch = ap.evaluate(rec_bad_ch, store, policy)
        check("AUTO-4 非官方域名/非沃邮箱渠道拒绝", not ok_bad_to and not ok_bad_ch, f"{why_bad_to} | {why_bad_ch}")

        # 5. Prior-recipient requirement blocks a brand-new address.
        new_payload = dict(rendered); new_payload["to"] = ["brandnew@example.gov.cn"]
        rec_new = store.create(channel="womail", target_label="x", summary="x", payload=new_payload, gate_report={"passed": True})
        ok_new, why_new = ap.evaluate(rec_new, store, policy)
        check("AUTO-5 未成功用过的新收件人需先人工确认", not ok_new, why_new)

        # 6. Tampered body denied.
        tampered = dict(rendered); tampered["body"] = rendered["body"] + "\n另请处理新诉求"
        rec_tampered = store.create(channel="womail", target_label="x", summary="x", payload=tampered, gate_report={"passed": True})
        ok_tampered, why_tampered = ap.evaluate(rec_tampered, store, policy)
        check("AUTO-6 模板正文被篡改拒绝", not ok_tampered, why_tampered)

        # 7. Auto-approve + commit path records the policy approver.
        calls: list[str] = []
        auto = ap.maybe_auto_commit(record["approval_id"], store, lambda aid: calls.append(aid) or {"ok": True, "status": "SUBMITTED", "receipt": {"receipt_no": "R-100"}}, policy=policy)
        store.mark_submitted(record["approval_id"], {"status": "SUBMITTED", "receipt_no": "R-100"})
        rec_after = store.get(record["approval_id"])
        check(
            "AUTO-7 符合条件时自动批准并提交且留痕",
            auto.get("ok") and calls == [record["approval_id"]] and rec_after["approved_by"] == "autonomy:B",
            f"auto={auto} approved_by={rec_after.get('approved_by')}",
        )

        # 8. Daily cap counts SUBMITTED B-level records.
        for idx in range(2):
            p = ap.render_payload({**base_payload, "case_ref": f"WT-CAP-{idx}"}, policy)
            r = store.create(channel="womail", target_label="x", summary="x", payload=p, gate_report={"passed": True})
            store.auto_approve(r["approval_id"])
            store.mark_submitted(r["approval_id"], {"status": "SUBMITTED"})
        p4 = ap.render_payload({**base_payload, "case_ref": "WT-CAP-3"}, policy)
        r4 = store.create(channel="womail", target_label="x", summary="x", payload=p4, gate_report={"passed": True})
        ok_cap, why_cap = ap.evaluate(r4, store, policy)
        check("AUTO-8 达到每日上限后拒绝自动发送", not ok_cap and "上限" in why_cap, why_cap)

        # 9. Disabled/expired policy denies.
        disabled = dict(policy); disabled["enabled"] = False
        expired = dict(policy); expired["trial_until"] = "2000-01-01"
        ok_disabled, _ = ap.evaluate(record, store, disabled)
        ok_expired, _ = ap.evaluate(record, store, expired)
        check("AUTO-9 关闭授权或试用过期即拒绝", not ok_disabled and not ok_expired, "")

        # 10. Missing required variable is rejected at render time.
        try:
            ap.render_payload({"action_class": "document_request", "to": ["office@example.gov.cn"], "case_ref": "X", "signer": "S", "contact": "C"}, policy)
        except ValueError:
            missing_ok = True
        else:
            missing_ok = False
        check("AUTO-10 缺少文书名时拒绝渲染", missing_ok, "")

        # 11. blank_closure_inquiry fixed template renders cleanly under B-level policy
        bc_policy = {**policy, "actions": ["routine_inquiry", "document_request", "blank_closure_inquiry"]}
        bc_payload = ap.render_payload(
            {"action_class": "blank_closure_inquiry", "to": ["office@example.gov.cn"], "case_ref": "WT20261210002", "signer": "申请人", "contact": "13800138000"},
            bc_policy,
        )
        check(
            "AUTO-11 空白办结固定模板索要《处理意见书》符合B级静默授权",
            "书面处理意见书" in bc_payload["subject"] and "信访事项处理意见书" in bc_payload["body"],
            bc_payload["subject"],
        )

        # 12. Plan A admin_supervision_email passes for verified .gov.cn & hard-blocks Tier-1 judicial/review keywords
        plan_a_policy = {
            **policy,
            "channels": ["womail", "12315"],
            "actions": ["routine_inquiry", "document_request", "blank_closure_inquiry", "admin_supervision_email", "samr_12315_report"],
            "max_per_day": 5,
        }
        admin_ok_rec = {
            "channel": "womail",
            "summary": "关于行政履职催办与政府信息公开申请",
            "gate_report": {"passed": True, "errors": [], "warnings": []},
            "payload": {
                "action_class": "admin_supervision_email",
                "to": ["office@example.gov.cn"],
                "subject": "关于请求依法履行督查督办职责的申请",
                "body": "正文略",
            },
        }
        ok_a, rsn_a = ap.evaluate(admin_ok_rec, store, plan_a_policy)
        tier1_rec = {
            **admin_ok_rec,
            "summary": "信访复查申请书",
            "payload": {**admin_ok_rec["payload"], "subject": "信访复查申请书"},
        }
        ok_t1, rsn_t1 = ap.evaluate(tier1_rec, store, plan_a_policy)
        check(
            "AUTO-12 方案A常规行政督办/信息公开发.gov.cn放行且硬拦截一档复查/起诉/复议关键词",
            ok_a and (not ok_t1) and "一档核心" in rsn_t1,
            f"ok_a={ok_a} ({rsn_a}) ok_t1={ok_t1} ({rsn_t1})",
        )

        # 13. Plan A samr_12315_report passes only when SAMR jurisdiction & gate_check both passed
        c12315_ok = {
            "channel": "12315",
            "summary": "示例酒店价格欺诈举报",
            "gate_report": {"passed": True, "errors": [], "warnings": []},
            "payload": {
                "action_class": "samr_12315_report",
                "kind": "report", "samr_jurisdiction": {"samr_eligible": True},
                "fact_content": "存在虚假宣传与价格欺诈",
            },
        }
        c12315_bad = {
            **c12315_ok,
            "payload": {**c12315_ok["payload"], "fact_content": "治安管理", "samr_jurisdiction": {"samr_eligible": True}},
        }
        ok_12315, rsn_12315 = ap.evaluate(c12315_ok, store, plan_a_policy)
        bad_12315, rsn_bad_12315 = ap.evaluate(c12315_bad, store, plan_a_policy)
        check(
            "AUTO-13 方案A 12315仅放行过市监管辖硬门禁线索并拒绝对非市监自动提交",
            ok_12315 and (not bad_12315) and "管辖硬门禁" in rsn_bad_12315,
            f"ok={ok_12315} bad={bad_12315} ({rsn_bad_12315})",
        )

        # 14. Evening 20:30 petition dispatch enforces time window, owner priority, and Tier-1 block
        ev_policy = {
            **plan_a_policy,
            "channels": ["womail", "12315", "petition"],
            "actions": list(plan_a_policy["actions"]) + ["evening_petition_dispatch"],
            "petition_evening_after": "20:30",
        }
        ev_rec = {
            "approval_id": "apr_ev_01",
            "channel": "petition",
            "summary": "常规行政履职催办反映",
            "gate_report": {"passed": True, "errors": [], "warnings": []},
            "payload": {"action_class": "evening_petition_dispatch", "target_organ": "某市行政局"},
        }
        # ApprovalStore stamps records with the real clock, so anchor the synthetic
        # window on today's date in the legal timezone instead of a fixed date.
        _today = ap._now().date()
        day_dt = dt.datetime.combine(_today, dt.time(15, 0), tzinfo=ap.LEGAL_TZ)
        night_dt = dt.datetime.combine(_today, dt.time(20, 35), tzinfo=ap.LEGAL_TZ)
        ok_day, rsn_day = ap.evaluate(ev_rec, store, ev_policy, now=day_dt)
        ok_night, rsn_night = ap.evaluate(ev_rec, store, ev_policy, now=night_dt)
        # Simulate owner's own PENDING petition created today -> MUST block evening dispatch
        owner_pet = store.create(
            channel="petition",
            target_label="委托人优先信访",
            summary="委托人主动提交",
            payload={"target_organ": "示例民政部门"},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        ok_busy, rsn_busy = ap.evaluate(ev_rec, store, ev_policy, now=night_dt)
        store.cancel(owner_pet["approval_id"])
        check(
            "AUTO-14 晚间信访配额白天硬拒、20:30后空档放行、委托人当日有待批/已交信访时严格让路",
            (not ok_day) and "20:30" in rsn_day
            and ok_night
            and (not ok_busy) and "委托人优先" in rsn_busy,
            f"day={ok_day}({rsn_day}) night={ok_night}({rsn_night}) busy={ok_busy}({rsn_busy})",
        )

        # 15. B-level auto-sent routine success stays silent on Telegram and records into weekly digest;
        # failures or SUBMISSION_UNKNOWN still alert Telegram.
        import advisor_ops as aops
        import deadline_watch as dw

        sent_msgs: list[str] = []
        nstate_path = tmp / "notify_state.json"
        ok_res = {
            "ok": True,
            "auto_sent": True,
            "status": "SENT",
            "target_label": "广州市政务公开办",
            "summary": "常规进度催办",
            "receipt": {"receipt_no": "MSG-001"},
        }
        aops._handle_auto_sent_notification(
            ok_res,
            {"subject": "常规进度催办"},
            "womail",
            notify_telegram=True,
            notify_state_path=nstate_path,
            send_text_fn=sent_msgs.append,
        )
        digest_items = dw.load_notify_state(nstate_path).get("petition_weekly_digest") or []

        fail_res = {
            "ok": False,
            "auto_sent": True,
            "status": "AUTO_SEND_FAILED",
            "target_label": "广州市政务公开办",
            "summary": "失败测试",
            "receipt": {},
        }
        aops._handle_auto_sent_notification(
            fail_res,
            {"subject": "失败测试"},
            "womail",
            notify_telegram=True,
            notify_state_path=nstate_path,
            send_text_fn=sent_msgs.append,
        )
        unk_res = {
            "ok": True,
            "auto_sent": True,
            "status": "SUBMISSION_UNKNOWN",
            "target_label": "广东省网上信访",
            "summary": "未核验回执",
            "receipt": {},
        }
        aops._handle_auto_sent_notification(
            unk_res,
            {"subject": "未核验回执"},
            "petition",
            notify_telegram=True,
            notify_state_path=nstate_path,
            send_text_fn=sent_msgs.append,
        )
        check(
            "AUTO-15 B级自动跟进成功不进周报，仅失败或SUBMISSION_UNKNOWN告警",
            (ok_res.get("notified_telegram") is False)
            and (ok_res.get("recorded_weekly_digest") is False)
            and not digest_items
            and (fail_res.get("notified_telegram") is True)
            and (unk_res.get("notified_telegram") is True)
            and len(sent_msgs) == 2,
            f"digest={len(digest_items)} alerts={len(sent_msgs)}",
        )

        # A fresh event is evidence only, even with a previously used recipient.
        bc_policy_path = tmp / "bc_autonomy.json"
        bc_policy_path.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "trial_until": future,
                    "channels": ["womail"],
                    "actions": ["routine_inquiry", "document_request", "blank_closure_inquiry"],
                    "allowed_recipient_domains": ["gov.cn"],
                    "require_prior_recipient": True,
                    "max_per_day": 5,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        dw_store = aps.ApprovalStore(tmp / "dw_approvals")
        dw_prior = dw_store.create(
            channel="womail",
            target_label="沃邮箱 → 政务邮箱",
            summary="历史事项",
            payload={"to": ["office@example.gov.cn"], "subject": "历史事项", "body": "历史正文"},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        dw_store.approve(dw_prior["approval_id"], confirm_code=dw_store.get(dw_prior["approval_id"])["confirm_code"])
        dw_store.mark_submitted(dw_prior["approval_id"], {"receipt_no": "HIST-01"})

        class _FakeWoMailAdapter:
            def prepare(self, payload: dict):
                rec = dw_store.create(
                    channel="womail",
                    target_label="沃邮箱 → office@example.gov.cn",
                    summary=payload.get("subject", ""),
                    payload=payload,
                    gate_report={"passed": True, "errors": [], "warnings": []},
                )
                return {"approval_id": rec["approval_id"], "status": "PENDING"}

            def commit(self, aid: str):
                dw_store.mark_submitted(aid, {"receipt_no": "AUTO-BC-01"})
                return {"ok": True, "status": "SUBMITTED", "receipt": {"receipt_no": "AUTO-BC-01"}}

        from notice_checks import blank_alert
        bc_alerts = [
            {
                **blank_alert(), "tag": "信访空白办结",
                "summary": "WT20261218001 标注办结但未见答复",
                "case_ref": "WT20261218001",
                "official_email": "office@example.gov.cn",
                "notify_immediate": False,
            }
        ]
        bc_nstate: dict = {"petition_weekly_digest": []}
        auto_out = dw.run_plan_a_silent_autonomy(
            bc_alerts,
            bc_nstate,
            store=dw_store,
            adapter_factory=lambda ch: _FakeWoMailAdapter(),
            policy_path=bc_policy_path,
        )
        check(
            "AUTO-16 A blank event cannot trigger mail", not auto_out and not bc_alerts[0].get("auto_handled")
            and len(dw_store.list_records()) == 1 and not bc_nstate["petition_weekly_digest"],
        )

        # 17. enqueue_non_tier1_followup enqueues routine follow-ups and hard-blocks Tier-1 keywords
        q_file = tmp / "pet_queue.json"
        enq_ok = dw.enqueue_non_tier1_followup(
            region="guangdong",
            target_organ="某市行政审批局",
            summary="常规履职进度催办",
            payload={"target_organ": "某市行政审批局", "body": "请核查办理进度"},
            queue_path=q_file,
        )
        enq_blk = dw.enqueue_non_tier1_followup(
            region="guangdong",
            target_organ="某市中级人民法院",
            summary="行政复议起诉状提交",
            payload={"target_organ": "某市中级人民法院", "body": "起诉状正文"},
            queue_path=q_file,
        )
        check(
            "AUTO-17 常规非一档后续事项自动入20:30晚间队列且硬拦截一档司法/复议关键词",
            enq_ok.get("ok") is True and enq_blk.get("ok") is False and enq_blk.get("blocked") is True,
            f"ok={enq_ok.get('ok')} blk={enq_blk}",
        )

        # 18. Decoupled 12315 lead dedup defaults to local_only without cross-repo gh writeback
        import lead_12315_router as l12315
        import channel_adapters as ca

        local_leads_file = tmp / "reported_leads.json"
        c12315 = ca.Consumer12315Adapter(approval_store=dw_store)
        sample_issue = {
            "number": 99,
            "title": "示例酒店价格欺诈未明码标价",
            "url": "https://example.invalid/issues/99",
            "labels": [{"name": "strong"}],
            "body": "涉事企业：示例清风酒店有限公司\n经营地址：广州市天河区某路1号\n存在价格欺诈和隐形收费。证据：https://example.invalid/e/99",
        }
        p12315 = l12315.build_12315_report_payload(
            sample_issue,
            source_repo="example-org/compliance-watch",
            staging_dir=tmp / "stg_12315",
        )
        prep12315 = c12315.prepare(p12315)
        dw_store.approve(prep12315["approval_id"], confirm_code=dw_store.get(prep12315["approval_id"])["confirm_code"])
        old_rep_path = l12315.DEFAULT_REPORTED_LEADS_PATH
        old_ledger_env = os.environ.get("LEGAL_LEDGER_PATH")
        try:
            l12315.DEFAULT_REPORTED_LEADS_PATH = local_leads_file
            os.environ["LEGAL_LEDGER_PATH"] = str(tmp / "test_ledger.md")
            commit12315 = c12315.commit(
                prep12315["approval_id"],
                submit_fn=lambda payload: {"confirmed": True, "receipt_no": "12315-LOCAL-99"},
            )
        finally:
            l12315.DEFAULT_REPORTED_LEADS_PATH = old_rep_path
            if old_ledger_env is None:
                os.environ.pop("LEGAL_LEDGER_PATH", None)
            else:
                os.environ["LEGAL_LEDGER_PATH"] = old_ledger_env
        check(
            "AUTO-18 12315举报默认本地解耦去重不反向写外部仓库且透传samr_12315_report动作类",
            p12315.get("action_class") == "samr_12315_report"
            and commit12315.get("ok") is True
            and (commit12315.get("lead_writeback") or {}).get("mode") == "local_only"
            and l12315.is_local_lead_reported("example-org/compliance-watch#99", path=local_leads_file),
            f"ac={p12315.get('action_class')} wb={commit12315.get('lead_writeback')}",
        )

        # 19. WoMailAdapter.prepare() must not leak temp gate-check draft_body.txt into payload["docs"]
        import session_manager as sm

        wm_adapter = ca.WoMailAdapter(
            approval_store=dw_store,
            session_mgr=sm.SessionManager(base_dir=tmp / "wm_sessions"),
        )
        pure_payload = ap.render_payload(
            {
                "action_class": "routine_inquiry",
                "to": ["office@example.gov.cn"],
                "case_ref": "WT20261218009",
                "signer": "申请人",
                "contact": "13800138000",
            },
            policy,
        )
        wm_prep = wm_adapter.prepare(pure_payload)
        wm_rec = dw_store.get(wm_prep["approval_id"])
        ok_wm_b, rsn_wm_b = ap.evaluate(wm_rec, dw_store, policy)
        check(
            "AUTO-19 沃邮箱纯正文预填不把临时门禁草稿写入docs，B级自动授权不再误报携带附件",
            not (wm_rec.get("payload") or {}).get("docs")
            and ok_wm_b is True,
            f"docs={(wm_rec.get('payload') or {}).get('docs')} ok={ok_wm_b} ({rsn_wm_b})",
        )

        # 20. _prior_recipient recognizes verified_prior_recipients in policy for early Sent Items emails
        pol_with_verified = {**policy, "verified_prior_recipients": ["report@example.gov.cn"]}
        check(
            "AUTO-20 历史已发送官方邮箱可通过policy白名单或Sent Items识别",
            ap._prior_recipient("report@example.gov.cn", dw_store, pol_with_verified) is True
            and ap._prior_recipient("unknown@example.gov.cn", dw_store, {**policy, "check_womail_sent_items": False}) is False,
            "",
        )

        # 21. Plan A real-name hotline_12345_complaint passes while anonymous & Tier-1 are hard-blocked
        h12345_policy = {
            **plan_a_policy,
            "channels": list(plan_a_policy["channels"]) + ["hotline12345"],
            "actions": list(plan_a_policy["actions"]) + ["hotline_12345_complaint"],
        }
        h_ok_rec = {
            "channel": "hotline12345",
            "summary": "政务公开办理超期履职反映",
            "gate_report": {"passed": True, "errors": [], "warnings": []},
            "payload": {"action_class": "hotline_12345_complaint", "anonymous": False, "identity_mode": "real_name"},
        }
        h_anon_rec = {
            **h_ok_rec,
            "payload": {"action_class": "hotline_12345_complaint", "anonymous": True, "identity_mode": "anonymous"},
        }
        h_t1_rec = {
            **h_ok_rec,
            "summary": "行政复议决定不服反映",
        }
        ok_h, rsn_h = ap.evaluate(h_ok_rec, dw_store, h12345_policy)
        bad_anon, rsn_anon = ap.evaluate(h_anon_rec, dw_store, h12345_policy)
        bad_ht1, rsn_ht1 = ap.evaluate(h_t1_rec, dw_store, h12345_policy)
        check(
            "AUTO-21 方案A实名12345放行常规监督，硬拦截匿名12345与一档司法/复议关键词",
            ok_h and (not bad_anon) and "匿名" in rsn_anon and (not bad_ht1) and "一档核心" in rsn_ht1,
            f"ok={ok_h} anon={bad_anon}({rsn_anon}) t1={bad_ht1}({rsn_ht1})",
        )

        # Owner dates do not authorize filings.
        planner_pol_path = tmp / "planner_autonomy.json"
        planner_pol_path.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "trial_until": future,
                    "channels": ["womail", "12315", "petition", "hotline12345"],
                    "actions": list(ap.ALL_ALLOWED_B_ACTIONS),
                    "max_per_day": 5,
                    "petition_evening_after": "20:30",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        planner_q = tmp / "planner_queue.json"
        planner_state: dict = {}
        mixed_deadlines = [
            {"days_left": -2, "organ": "广州市天河区人民法院", "summary": "民事起诉状立案审核"},
            {"days_left": -1, "organ": "广东省司法厅", "summary": "行政复议案卷评查"},
            {"days_left": 2, "organ": "广州市政府政务公开办", "summary": "12345工单超期政务公开监督事项"},
        ]
        plan1 = dw.run_daily_autonomous_planner(
            mixed_deadlines,
            planner_state,
            queue_path=planner_q,
            policy_path=planner_pol_path,
        )
        check("AUTO-22 Never plan from stale reminder rows", not plan1["enqueued"] and not planner_q.exists())

        bc_no_email_alerts = [
            {
                **blank_alert(), "tag": "信访空白办结",
                "summary": "WT20261210999 显示已办结但正文和附件均为空",
                "case_ref": "WT20261210999",
                "notify_immediate": False,
            }
        ]
        bc_no_email_state: dict = {}
        import petition_queue as pq

        old_q_default = pq.DEFAULT_QUEUE_PATH
        try:
            pq.DEFAULT_QUEUE_PATH = tmp / "bc_fallback_queue.json"
            bc_out = dw.run_plan_a_silent_autonomy(
                bc_no_email_alerts,
                bc_no_email_state,
                store=dw_store,
                policy_path=planner_pol_path,
            )
            bc_queued = pq.list_queue(status="QUEUED", queue_path=pq.DEFAULT_QUEUE_PATH)
        finally:
            pq.DEFAULT_QUEUE_PATH = old_q_default
        check(
            "AUTO-23 No blank-closure fallback petition", not bc_out and not bc_queued,
        )

        # 24. maybe_auto_commit enables ADVISOR_AUTONOMOUS_MODE during commit and cancels dangling APPROVED on pre-submit failure
        import os as _os

        auto_mode_seen: list[str | None] = []
        fail_store = aps.ApprovalStore(tmp / "auto_fail_approvals")
        fail_rec = fail_store.create(
            channel="petition",
            target_label="网上信访 · 广东省 → 广东省信访局",
            summary="常规进度监督",
            payload={"action_class": "evening_petition_dispatch", "target_organ": "示例单位", "body_text": "常规进度监督正文"},
            gate_report={"passed": True, "errors": []},
        )
        ev_policy = {
            "enabled": True,
            "trial_until": "2099-12-31",
            "channels": ["petition"],
            "actions": ["evening_petition_dispatch"],
            "max_per_day": 5,
            "petition_evening_after": "20:30",
        }
        ev_time = dt.datetime(2026, 12, 20, 20, 35, tzinfo=ap.LEGAL_TZ)

        old_auto_env = _os.environ.pop("ADVISOR_AUTONOMOUS_MODE", None)
        try:
            fail_res = ap.maybe_auto_commit(fail_rec["approval_id"], fail_store, lambda aid: pre_submit_failure(auto_mode_seen, aid), policy=ev_policy, now=ev_time)
            env_after = _os.environ.get("ADVISOR_AUTONOMOUS_MODE")
        finally:
            if old_auto_env is not None:
                _os.environ["ADVISOR_AUTONOMOUS_MODE"] = old_auto_env
        fail_rec_after = fail_store.get(fail_rec["approval_id"])
        check(
            "AUTO-24 maybe_auto_commit自动透传自主模式并在提交前异常时释放悬空审批单防占配额",
            auto_mode_seen == ["1"]
            and env_after is None
            and fail_res.get("ok") is False
            and fail_rec_after.get("status") == "NEEDS_USER_INPUT",
            f"seen={auto_mode_seen} env_after={env_after} status={fail_rec_after.get('status')}",
        )

        # 25. Count failed evenings, not timer invocations.
        pq_fail_file = tmp / "pq_fail_queue.json"
        pq_fail_store = aps.ApprovalStore(tmp / "pq_fail_approvals")
        enq_item = pq.enqueue_petition(
            region="guangdong",
            target_organ="广东省信访局",
            summary="常规督办队列测试",
            payload={"target_organ": "广东省信访局", "summary": "常规督办队列测试", "body": "正文归一化测试"},
            priority=10,
            queue_path=pq_fail_file,
        )
        alerts_sent: list[str] = []

        class _FailingPetitionAdapter:
            def __init__(self, mode: str) -> None:
                self.mode = mode

            def prepare(self, payload: dict) -> dict:
                rec = pq_fail_store.create(
                    channel="petition",
                    target_label="网上信访 → 广东省信访局",
                    summary=str(payload.get("summary") or "x"),
                    payload=payload,
                    gate_report={"passed": True, "errors": []},
                )
                return {"ok": True, "approval_id": rec["approval_id"], "status": "PENDING"}

            def commit(self, approval_id: str) -> dict:
                if self.mode == "unknown":
                    pq_fail_store.mark_unknown(approval_id, "uncertain submit")
                    return {"ok": False, "status": "SUBMISSION_UNKNOWN", "detail": "待人工核实"}
                if self.mode == "auth":
                    raise PreSubmissionError("广东省网上信访会话未就绪或已过期")
                raise PreSubmissionError("目标页面加载超时")

        d1 = pq._dispatch_prepared(
            store=pq_fail_store,
            policy=ev_policy,
            queue_path=pq_fail_file,
            adapter_factory=lambda _r: _FailingPetitionAdapter("transient"),
            notify_fn=lambda m: alerts_sent.append(m) or True,
            now=dt.datetime(2026, 12, 20, 20, 35, tzinfo=ap.LEGAL_TZ),
        )
        d2 = pq._dispatch_prepared(
            store=pq_fail_store,
            policy=ev_policy,
            queue_path=pq_fail_file,
            adapter_factory=lambda _r: _FailingPetitionAdapter("transient"),
            notify_fn=lambda m: alerts_sent.append(m) or True,
            now=dt.datetime(2026, 12, 20, 20, 40, tzinfo=ap.LEGAL_TZ),
        )
        # 3rd failure within 24h cooldown does not spam another alert
        d3 = pq._dispatch_prepared(
            store=pq_fail_store,
            policy=ev_policy,
            queue_path=pq_fail_file,
            adapter_factory=lambda _r: _FailingPetitionAdapter("transient"),
            notify_fn=lambda m: alerts_sent.append(m) or True,
            now=dt.datetime(2026, 12, 20, 20, 45, tzinfo=ap.LEGAL_TZ),
        )
        # A second failed evening alerts and locks the uncertain submission.
        d4 = pq._dispatch_prepared(
            store=pq_fail_store,
            policy=ev_policy,
            queue_path=pq_fail_file,
            adapter_factory=lambda _r: _FailingPetitionAdapter("unknown"),
            notify_fn=lambda m: alerts_sent.append(m) or True,
            now=dt.datetime(2026, 12, 21, 20, 35, tzinfo=ap.LEGAL_TZ),
        )
        # An expired session uses the same evening threshold.
        pq_auth_file = tmp / "pq_auth_fail.json"
        pq_auth_alerts: list[str] = []
        pq.enqueue_petition(
            region="guangdong",
            target_organ="广东省信访局",
            summary="测试会话过期首败即告警",
            payload={"target_organ": "广东省信访局", "summary": "测试会话过期首败即告警", "body": "正文测试"},
            queue_path=pq_auth_file,
        )
        d_auth_1 = pq._dispatch_prepared(
            store=pq_fail_store,
            policy=ev_policy,
            queue_path=pq_auth_file,
            adapter_factory=lambda _r: _FailingPetitionAdapter("auth"),
            notify_fn=lambda m: pq_auth_alerts.append(m) or True,
            now=dt.datetime(2026, 12, 20, 20, 35, tzinfo=ap.LEGAL_TZ),
        )
        d_auth_2 = pq._dispatch_prepared(
            store=pq_fail_store,
            policy=ev_policy,
            queue_path=pq_auth_file,
            adapter_factory=lambda _r: _FailingPetitionAdapter("auth"),
            notify_fn=lambda m: pq_auth_alerts.append(m) or True,
            now=dt.datetime(2026, 12, 21, 20, 40, tzinfo=ap.LEGAL_TZ),
        )
        final_q_items = pq.list_queue(queue_path=pq_fail_file)
        check(
            "AUTO-25 Failures count distinct evenings, including expired sessions",
            enq_item["payload"].get("body_text") == "正文归一化测试"
            and d1.get("notified_failure") is False
            and d2.get("notified_failure") is False
            and d3.get("notified_failure") is False
            and d4.get("notified_failure") is True
            and len(alerts_sent) == 1 and "不会重复提交" in alerts_sent[0]
            and d_auth_1.get("notified_failure") is False
            and d_auth_2.get("notified_failure") is True
            and len(pq_auth_alerts) == 1
            and "登录" in pq_auth_alerts[0]
            and final_q_items[0].get("status") == "NEEDS_REVIEW"
            and final_q_items[0].get("attempts") == 2,
            f"alerts={len(alerts_sent)} auth_alerts={pq_auth_alerts} status={final_q_items[0].get('status')} attempts={final_q_items[0].get('attempts')}",
        )

        # 26. Blank closure propagates organ/case_ref, blocks judicial/litigation items from petition queue, and daily planner rejects empty organ
        class _FakeBlankPetAdapter:
            def fetch_petition_detail(self, rid: str) -> dict:
                return blank_alert(rid)

        raw_bc_alerts = [{"tag": "信访已办结", "summary": "WT001 · 涉法案件办结"}]
        raw_bc_snap = {
            "petitions": [
                {"petition_no": "WT001", "query_code": "WT001", "record_id": "rec-1", "status": "已办结", "target_organ": "广州市中级人民法院", "summary": "涉法执行投诉"}
            ]
        }
        enr_judicial = dw._enrich_blank_closure_alerts(_FakeBlankPetAdapter(), raw_bc_snap, raw_bc_alerts)
        bc_jud_q = tmp / "bc_jud_queue.json"
        old_q26 = pq.DEFAULT_QUEUE_PATH
        try:
            pq.DEFAULT_QUEUE_PATH = bc_jud_q
            jud_dispatched = dw.run_plan_a_silent_autonomy(
                enr_judicial,
                {},
                store=dw_store,
                policy_path=planner_pol_path,
            )
            jud_queued = pq.list_queue(status="QUEUED", queue_path=bc_jud_q)
        finally:
            pq.DEFAULT_QUEUE_PATH = old_q26

        empty_organ_plan = dw.run_daily_autonomous_planner(
            [{"days_left": 1, "organ": "", "summary": "某未标明责任机关的常规事项"}],
            {},
            queue_path=tmp / "empty_organ_q.json",
            policy_path=planner_pol_path,
        )
        check(
            "AUTO-26 空白办结透传organ/case_ref并拦截涉法涉诉入信访队列，且每日排期拒绝对空机关占位入队",
            enr_judicial[0].get("case_ref") == "WT001"
            and enr_judicial[0].get("organ") == "广州市中级人民法院"
            and enr_judicial[0].get("is_judicial_litigation") is True
            and len(jud_dispatched) == 0
            and len(jud_queued) == 0
            and empty_organ_plan.get("enqueued") is False,
            f"enr={enr_judicial[0].get('is_judicial_litigation')} jud_q={len(jud_queued)} empty_plan={empty_organ_plan}",
        )

        # 27. petition_queue self-verifies SUBMISSION_UNKNOWN via PetitionAdapter.fetch_petitions (real method name)
        pq27_file = tmp / "pq27.json"
        pq27_store = aps.ApprovalStore(tmp / "pq27_apr")
        pq.enqueue_petition(
            region="guangdong",
            target_organ="广州市政务服务和数据管理局",
            summary="反映政务公开答复缺项",
            payload={"target_organ": "广州市政务服务和数据管理局", "summary": "反映政务公开答复缺项", "body_text": "请求依法补发书面答复。"},
            queue_path=pq27_file,
        )

        class _FetchPetitionsOnlyAdapter:
            def prepare(self, payload: dict) -> dict:
                rec = pq27_store.create(
                    channel="petition",
                    target_label="网上信访 → 广州市政务服务和数据管理局",
                    summary=str(payload.get("summary") or "x"),
                    payload=payload,
                    gate_report={"passed": True, "errors": []},
                )
                return {"ok": True, "approval_id": rec["approval_id"], "status": "PENDING"}

            def commit(self, approval_id: str) -> dict:
                pq27_store.mark_unknown(approval_id, "timeout")
                return {"ok": False, "status": "SUBMISSION_UNKNOWN", "detail": "待核实"}

            def fetch_petitions(self, *, within_days: int = 2) -> dict:
                if not pq27_store.list_records(status="SUBMISSION_UNKNOWN"):
                    return {"ok": True, "list_verified": True, "petitions": []}
                return {"ok": True, "list_verified": True, "petitions": [
                        {
                            "summary": "反映政务公开答复缺项",
                            "target_organ": "广州市政务服务和数据管理局",
                            "created_at": "2026-12-21 20:35:00",
                            "query_code": "GD202612210027",
                        }
                    ],
                }

        pq27_alerts: list[str] = []
        d27 = pq._dispatch_prepared(
            store=pq27_store,
            policy=ev_policy,
            queue_path=pq27_file,
            notify_state_path=tmp / "pq27_notify.json",
            adapter_factory=lambda _r: _FetchPetitionsOnlyAdapter(),
            notify_fn=lambda m: pq27_alerts.append(m) or True,
            now=dt.datetime(2026, 12, 21, 20, 35, tzinfo=ap.LEGAL_TZ),
        )
        # Same-organ, same-day petition with a DIFFERENT summary must NOT falsely reconcile SUBMISSION_UNKNOWN
        pq27b_file = tmp / "pq27b.json"
        pq27b_store = aps.ApprovalStore(tmp / "pq27b_apr")
        pq.enqueue_petition(
            region="guangdong",
            target_organ="广州市政务服务和数据管理局",
            summary="另一个完全不同的主题事项",
            payload={"target_organ": "广州市政务服务和数据管理局", "summary": "另一个完全不同的主题事项", "body_text": "请求核查另一事项。"},
            queue_path=pq27b_file,
        )

        class _UnrelatedSameOrganAdapter(_FetchPetitionsOnlyAdapter):
            def prepare(self, payload: dict) -> dict:
                rec = pq27b_store.create(
                    channel="petition",
                    target_label="网上信访 → 广州市政务服务和数据管理局",
                    summary=str(payload.get("summary") or "x"),
                    payload=payload,
                    gate_report={"passed": True, "errors": []},
                )
                return {"ok": True, "approval_id": rec["approval_id"], "status": "PENDING"}

            def commit(self, approval_id: str) -> dict:
                pq27b_store.mark_unknown(approval_id, "timeout")
                return {"ok": False, "status": "SUBMISSION_UNKNOWN", "detail": "待核实"}

        d27b = pq._dispatch_prepared(
            store=pq27b_store,
            policy=ev_policy,
            queue_path=pq27b_file,
            notify_state_path=tmp / "pq27b_notify.json",
            adapter_factory=lambda _r: _UnrelatedSameOrganAdapter(),
            notify_fn=lambda m: True,
            now=dt.datetime(2026, 12, 21, 20, 36, tzinfo=ap.LEGAL_TZ),
        )
        check(
            "AUTO-27 晚间信访SUBMISSION_UNKNOWN通过真实fetch_petitions精准匹配主题自核查，且同机关不同主题绝不误判已提交",
            d27.get("ok") is True
            and d27.get("reconciled_from_list") is True
            and d27.get("receipt_no") == "GD202612210027"
            and len(pq27_alerts) == 0
            and d27b.get("ok") is False
            and d27b.get("reconciled_from_list") is False,
            f"d27={d27} d27b={d27b} alerts={len(pq27_alerts)}",
        )

        # 28. sms_relay clamps sub-60s lease TTL to 60s (Cloudflare KV min), wait_bridge_idle ignores stale in_flight_batch, and petition category infers smartly
        import adapters.petition as pet_mod
        import sms_relay as sr_mod
        import wait_bridge_idle as wbi_mod

        seen_ttl: list[int] = []

        class _FakeSmsResp:
            status = 200

            def read(self, n: int = -1) -> bytes:
                return b"{}"

            def __enter__(self) -> "_FakeSmsResp":
                return self

            def __exit__(self, *args: object) -> bool:
                return False

        def _fake_sms_open(req: object, timeout: int = 20) -> _FakeSmsResp:
            body = getattr(req, "data", None)
            if body:
                seen_ttl.append(json.loads(body.decode("utf-8"))["ttlSeconds"])
            return _FakeSmsResp()

        sr_mod.manage_intercept_lease(
            "acquire",
            "gd-sso",
            ttl_seconds=45,
            env={"PUSHPLUS_RELAY_INBOX_URL": "https://relay.example.invalid/inbox", "PUSHPLUS_RELAY_INBOX_TOKEN": "tok"},
            opener=_fake_sms_open,
        )
        stale_st = tmp / "stale_bridge_state.json"
        stale_st.write_text(
            json.dumps({"in_flight_batch": [{"text": "old"}], "in_flight_started_at": 1000.0}),
            encoding="utf-8",
        )
        stale_busy, _ = wbi_mod.is_bridge_busy(
            state_file=stale_st,
            challenge_file=tmp / "no_chl.json",
            resume_file=tmp / "no_res.json",
            check_commit_proc=False,
        )
        cat_gov = pet_mod._infer_gd_petition_category("示例市政务公开办", "空白办结督办", "请求补发处理意见书")
        cat_civic = pet_mod._infer_gd_petition_category("示例市民政局", "无障碍设施", "社会救助与福利")
        check(
            "AUTO-28 自主短信短租约自动夹紧至60s(满足KV最小TTL)、wait_bridge_idle忽略陈旧in_flight状态且信访分类按关键词准确匹配",
            seen_ttl == [60]
            and stale_busy is False
            and cat_gov[-1] != "社会事务"
            and cat_civic == ["民政与应急", "社会事务"],
            f"ttl={seen_ttl} stale_busy={stale_busy} cat_gov={cat_gov} cat_civic={cat_civic}",
        )

        # 29. Non-judicial agency blank closure mentioning court background in summary is NOT falsely skipped
        class _FakeNonJudBlankAdapter:
            def fetch_petition_detail(self, rid: str) -> dict:
                return blank_alert(rid, "2026-12-18 示例政务监督部门 已办结")

        bg_lit_snap = {
            "petitions": [
                {
                    "petition_no": "DEMO-WT-0099",
                    "query_code": "DEMO-WT-0099",
                    "record_id": "rec-bg-1", "status": "已办结",
                    "target_organ": "示例政务监督部门",
                    "closed_at": "2026-12-18",
                    "summary": "反映某法院诉讼背景下的行政履职协助不作为",
                }
            ]
        }
        bg_lit_alerts = [
            {
                "tag": "信访已办结/需核查是否实质答复",
                "summary": "DEMO-WT-0099 · 反映某法院诉讼背景下的行政履职协助不作为 → 已办结",
            }
        ]
        enr_non_jud = dw._enrich_blank_closure_alerts(_FakeNonJudBlankAdapter(), bg_lit_snap, bg_lit_alerts)
        bc_non_jud_q = tmp / "bc_non_jud_queue.json"
        old_q29 = pq.DEFAULT_QUEUE_PATH
        try:
            pq.DEFAULT_QUEUE_PATH = bc_non_jud_q
            non_jud_dispatched = dw.run_plan_a_silent_autonomy(
                enr_non_jud,
                {},
                store=dw_store,
                policy_path=planner_pol_path,
            )
            non_jud_queued = pq.list_queue(status="QUEUED", queue_path=bc_non_jud_q)
        finally:
            pq.DEFAULT_QUEUE_PATH = old_q29
        check(
            "AUTO-29 Nonjudicial background stays eligible for assessment, never direct dispatch",
            enr_non_jud[0].get("is_judicial_litigation") is False
            and enr_non_jud[0].get("closed_at") == "2026-12-18" and not non_jud_dispatched and not non_jud_queued,
        )
        check_petition_categories(pet_mod, [dict(payload=dw.followup_payload("示例局", "示例申请", "办理记录"))], check)
        import matter_filing_checks, evening_checks, tier2_upgrades_checks
        matter_filing_checks.run(tmp, check)
        evening_checks.run(tmp, check, ev_policy, ev_time)
        check_authorized_execution(ev_policy, ev_time, base_payload, tmp, check)
        tier2_upgrades_checks.run(tmp, check)

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\nAUTONOMY_POLICY SUMMARY: {passed}/{len(results)} tests passed")
    if passed != len(results):
        sys.exit(1)


if __name__ == "__main__":
    run_tests()
