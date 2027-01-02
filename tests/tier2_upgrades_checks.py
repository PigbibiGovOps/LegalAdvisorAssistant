"""Offline regression checks for Tier-2 autonomy upgrades (A2, B1, B2, B3b, B4a, B4b, B5)."""
from __future__ import annotations

import datetime as dt
import io
import json
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import advisor_ops
import approval_store as aps
import autonomy_policy as autopol
import autonomy_submission as autosub
import case_state as cs
import channel_adapters as ca
from adapters.petition import _petition_quota_used_today

_GATE_OK = {"passed": True, "errors": [], "warnings": []}
_DAY_TIME = dt.datetime(2027, 1, 2, 14, 0, tzinfo=autopol.LEGAL_TZ)
_NIGHT_TIME = dt.datetime(2027, 1, 2, 21, 0, tzinfo=autopol.LEGAL_TZ)
_ACTIVE_CASE = {
    "case_id": "case-t2-001",
    "title": "示例在办实名案",
    "stage": "awaiting_reply",
    "identity_mode": "real_name",
    "case_refs": {},
    "events": [],
}


def _full_tier2_policy() -> dict:
    return {
        "version": 1,
        "enabled": True,
        "trial_until": "2027-12-31",
        "channels": [
            "womail", "12315", "petition", "hotline12345", "gd_ysqgk",
            "web_portal", "petition_national", "12309", "12388", "12389", "court_online",
        ],
        "actions": sorted(autopol.ALL_ALLOWED_B_ACTIONS),
        "petition_evening_after": "20:30",
        "allowed_recipient_domains": ["gov.cn"],
        "require_prior_recipient": True,
        "max_per_day": 8,
        "allow_attachments": True,
        "allow_cc_bcc": True,
        "allow_case_verified_mailboxes": True,
        "allow_route_discovered_gov_mailboxes": True,
        "allow_brokered_tier2": True,
        "check_womail_sent_items": False,
        "verified_prior_recipients": ["xf@example.gov.cn"],
    }


def _fake_case(payload: dict):
    return _ACTIVE_CASE if str(payload.get("case_id") or "") == "case-t2-001" else None


def _eval_new(store, pol, channel, target, summary, payload, now=_DAY_TIME):
    rec = store.create(channel=channel, target_label=target, summary=summary, payload=payload, gate_report=_GATE_OK)
    return autopol.evaluate(rec, store, pol, now=now)


def _check_t2u_12309(tmp: Path, pol: dict, check) -> None:
    st = aps.ApprovalStore(tmp / "t2u_a2")
    with mock.patch.object(autopol, "_active_real_name_case", side_effect=_fake_case):
        ad = ca.get_adapter("12309", approval_store=st)
        prep = ad.prepare({
            "case_id": "case-t2-001", "action_class": "procuratorate_procedural_supervision",
            "target_organ": "示例区人民检察院", "summary": "向12309申请民事诉讼执行程序违法检察监督",
            "body_text": "原审存在超期未送达裁定及程序违法，请求检察监督纠正程序违法。",
        })
        rec_ok = st.get(prep["approval_id"])
        ok_main, why_main = autopol.evaluate(rec_ok, st, pol, now=_DAY_TIME)
        sub = autosub.gov_portal_submission({**rec_ok, "approved_by": "autonomy:B"})
        ok_protest, why_protest = _eval_new(st, pol, "12309", "示例区人民检察院", "申请检察院提请抗诉撤销原判", {
            "case_id": "case-t2-001", "action_class": "procuratorate_procedural_supervision",
            "target_organ": "示例区人民检察院", "summary": "提请抗诉",
        })
        ok_retrial, _ = _eval_new(st, pol, "12309", "示例区人民检察院", "请求申请再审并依法改判", {
            "case_id": "case-t2-001", "action_class": "procuratorate_procedural_supervision",
            "target_organ": "示例区人民检察院", "summary": "申请再审",
        })
        ok_withdraw, _ = _eval_new(st, pol, "12309", "示例区人民检察院", "申请撤回申诉", {
            "case_id": "case-t2-001", "action_class": "procuratorate_procedural_supervision",
            "target_organ": "示例区人民检察院", "summary": "撤回申诉",
        })
        ok_bad_org, _ = _eval_new(st, pol, "12309", "示例区政府", "程序违法监督", {
            "case_id": "case-t2-001", "action_class": "procuratorate_procedural_supervision",
            "target_organ": "示例区政府", "summary": "程序违法监督",
        })
        ok_unlinked, _ = _eval_new(st, pol, "12309", "示例区人民检察院", "新事项程序监督", {
            "action_class": "procuratorate_procedural_supervision", "target_organ": "示例区人民检察院", "summary": "新事项程序监督",
        })
        ok_smuggle, _ = _eval_new(st, pol, "womail", "示例邮箱", "顺便申请12309检察监督", {
            "case_id": "case-t2-001", "action_class": "admin_supervision_email",
            "to": ["xf@example.gov.cn"], "subject": "关于12309检察监督", "body": "请求转办12309检察监督。",
        })
    passed = (
        ok_main is True
        and sub["portal_url"] == "https://www.12309.gov.cn/"
        and "绝不勾选或改提交抗诉" in sub["agent_goal"]
        and not any((ok_protest, ok_retrial, ok_withdraw, ok_bad_org, ok_unlinked, ok_smuggle))
        and "抗诉" in why_protest
    )
    check("T2U-1 12309已建档在办实名案程序监督放行且默认official URL，抗诉/再审/撤回/非检察机关/未建档/邮件夹带一律硬拦截", passed, f"ok={ok_main}({why_main})")


def _check_t2u_12388_12389(tmp: Path, pol: dict, check) -> None:
    st = aps.ApprovalStore(tmp / "t2u_b2")
    dummy_txt = tmp / "proof_b2.txt"
    dummy_txt.write_text("演示说明文本", encoding="utf-8")
    with mock.patch.object(autopol, "_active_real_name_case", side_effect=_fake_case):
        ok_88, _ = _eval_new(st, pol, "12388", "示例市纪委监委", "反映程序违法不履职督办", {
            "case_id": "case-t2-001", "action_class": "discipline_supervision",
            "target_organ": "示例市纪委监委", "summary": "反映程序违法不履职督办",
        })
        ok_88_u, _ = _eval_new(st, pol, "12388", "示例市纪委监委", "首次纪检举报", {
            "action_class": "discipline_supervision", "target_organ": "示例市纪委监委", "summary": "首次纪检举报",
        })
        rec_89 = st.create(
            channel="12389", target_label="示例市公安局督察支队", summary="反映警务执法程序超期未答复",
            payload={
                "case_id": "case-t2-001", "action_class": "police_supervision",
                "target_organ": "示例市公安局督察支队", "summary": "反映警务执法程序超期未答复",
                "attachments": [str(dummy_txt)],
            },
            gate_report=_GATE_OK,
        )
        ok_89, _ = autopol.evaluate(rec_89, st, pol, now=_DAY_TIME)
        sub_89 = autosub.gov_portal_submission({**rec_89, "approved_by": "autonomy:B"})
        ok_89_u, _ = _eval_new(st, pol, "12389", "示例市公安局督察支队", "首次警务举报", {
            "action_class": "police_supervision", "target_organ": "示例市公安局督察支队", "summary": "首次警务举报",
        })
    passed = (
        ok_88 is True and ok_88_u is False and ok_89 is True and ok_89_u is False
        and sub_89["portal_url"] == "https://12389.mps.gov.cn/" and sub_89["upload_map"] == {}
    )
    check("T2U-2 12388/12389已建档在办实名案放行、未建档首次举报拦截且12389纯文本剥离附件并默认官方URL", passed, f"88=({ok_88},{ok_88_u}) 89=({ok_89},{ok_89_u})")


def _check_t2u_court_dossier(tmp: Path, pol: dict, check) -> None:
    st = aps.ApprovalStore(tmp / "t2u_b3")
    co_ad = ca.CourtOnlineAdapter(approval_store=st)
    id_png = tmp / "申请人身份证明.png"
    id_png.write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    with mock.patch.object(autopol, "_active_real_name_case", side_effect=_fake_case):
        prep = co_ad.prepare({
            "case_id": "case-t2-001", "action_class": "dossier_reading_request",
            "court_name": "示例区人民法院", "case_no": "（2026）示0101行初999号",
            "summary": "申请在线阅卷调取行政诉讼全案卷宗材料", "attachments": [str(id_png)],
        })
        rec_dos = st.get(prep["approval_id"])
        dos_payload = rec_dos.get("payload") or {}
        ok_dos, why_dos = autopol.evaluate(rec_dos, st, pol, now=_DAY_TIME)
        ok_bad, _ = _eval_new(st, pol, "court_online", "示例区人民法院", "申请在线阅卷并同步递交上诉及诉讼费退费", {
            "case_id": "case-t2-001", "action_class": "dossier_reading_request",
            "court_name": "示例区人民法院", "case_no": "（2026）示0101行初999号", "summary": "在线阅卷及上诉",
        })
        ok_nocno, _ = _eval_new(st, pol, "court_online", "示例区人民法院", "申请在线阅卷", {
            "case_id": "case-t2-001", "action_class": "dossier_reading_request",
            "court_name": "示例区人民法院", "summary": "申请在线阅卷",
        })
        ok_custom, why_custom = _eval_new(st, pol, "court_online", "示例区人民法院", "申请在线阅卷", {
            "case_id": "case-t2-001", "action_class": "dossier_reading_request",
            "court_name": "示例区人民法院", "case_no": "（2026）示0101行初999号",
            "summary": "申请在线阅卷", "agent_goal": "自定义点击其他按钮",
        })
    passed = (
        "agent_goal" not in dos_payload and "upload_map" not in dos_payload
        and ok_dos is True and not any((ok_bad, ok_nocno, ok_custom)) and "自定义网页操作" in why_custom
    )
    check("T2U-3 法院在线阅卷prepare保持业务载荷纯净(无agent_goal/upload_map)并放行已建档只读阅卷，立案上诉涉费/缺案号/自定义目标硬拦截", passed, f"ok={ok_dos}({why_dos})")


def _check_t2u_petition_eval(tmp: Path, pol: dict, check) -> None:
    st = aps.ApprovalStore(tmp / "t2u_b4a")
    pet_ad = ca.PetitionAdapter(approval_store=st, region="guangdong")
    with mock.patch.object(autopol, "_active_real_name_case", side_effect=_fake_case):
        prep = pet_ad.prepare({
            "case_id": "case-t2-001", "action_class": "petition_evaluate",
            "target_organ": "示例市某局", "record_id": "rec-blank-001",
            "rating": "不满意", "summary": "空白办结未出具书面处理意见书",
        })
        ok_eval, why_eval = autopol.evaluate(st.get(prep["approval_id"]), st, pol, now=_DAY_TIME)
        ok_sat, why_sat = _eval_new(st, pol, "petition", "示例市某局", "信访评价", {
            "case_id": "case-t2-001", "action_class": "petition_evaluate", "record_id": "rec-blank-002", "rating": "满意",
        })
        ok_basic, _ = _eval_new(st, pol, "petition", "示例市某局", "信访评价", {
            "case_id": "case-t2-001", "action_class": "petition_evaluate", "record_id": "rec-blank-003", "rating": "基本满意",
        })
        auto_eval = autopol.maybe_auto_commit(
            prep["approval_id"], st,
            lambda aid: pet_ad.commit(aid, submit_fn=lambda payload: {"confirmed": True, "receipt_no": "EVAL-001"}),
            policy=pol, now=_DAY_TIME,
        )
        quota_used = _petition_quota_used_today(st)
        slot_busy = autopol._petition_slot_busy_today(st, "apr_other", _DAY_TIME.date())
    passed = (
        ok_eval is True and ok_sat is False and "不满意" in why_sat and ok_basic is False
        and auto_eval.get("ok") is True and quota_used is False and slot_busy is False
    )
    check("T2U-4 信访静默评价仅放行已建档案件「不满意」、严禁静默「满意/基本满意」，且提交后不占用当日1件新信访配额", passed, f"ok={ok_eval}({why_eval})")


def _check_t2u_route_mail(tmp: Path, pol: dict, check) -> None:
    import route_discovery as rd

    st = aps.ApprovalStore(tmp / "t2u_b4b")
    fake_routes = [
        {"kind": "email", "email": "supervision@example.gov.cn", "verified": True},
        {"kind": "email", "email": "vendor@example.com", "verified": True},
        {"kind": "email", "email": "unverified@example.gov.cn", "verified": False},
    ]
    with (
        mock.patch.object(autopol, "_active_real_name_case", side_effect=_fake_case),
        mock.patch.object(rd, "find_routes", return_value=fake_routes),
    ):
        rec_gov = st.create(
            channel="womail", target_label="示例局监督邮箱", summary="依法督办履职进度",
            payload={
                "case_id": "case-t2-001", "action_class": "admin_supervision_email",
                "target_organ": "示例市某局", "to": ["supervision@example.gov.cn"],
                "subject": "关于履职进度的督办函", "body": "请求书面答复办理进度。",
            },
            gate_report=_GATE_OK,
        )
        ok_gov, why_gov = autopol.evaluate(rec_gov, st, pol, now=_DAY_TIME)
        ok_dis, _ = autopol.evaluate(rec_gov, st, {**pol, "allow_route_discovered_gov_mailboxes": False}, now=_DAY_TIME)
        ok_nongov, _ = _eval_new(st, pol, "womail", "非官方邮箱", "督办", {
            "case_id": "case-t2-001", "action_class": "admin_supervision_email",
            "target_organ": "示例市某局", "to": ["vendor@example.com"],
            "subject": "关于履职进度的督办函", "body": "请求书面答复办理进度。",
        })
        ok_unver, _ = _eval_new(st, pol, "womail", "未核实官方邮箱", "督办", {
            "case_id": "case-t2-001", "action_class": "admin_supervision_email",
            "target_organ": "示例市某局", "to": ["unverified@example.gov.cn"],
            "subject": "关于履职进度的督办函", "body": "请求书面答复办理进度。",
        })
    passed = ok_gov is True and not any((ok_dis, ok_nongov, ok_unver))
    check("T2U-5 route_discovery已核实官方.gov.cn邮箱在开关启用且绑定在办案时放行，非.gov.cn/未核实/开关关闭均拒绝", passed, f"gov={ok_gov}({why_gov})")


def _check_t2u_petition_review(tmp: Path, pol: dict, check) -> None:
    st = aps.ApprovalStore(tmp / "t2u_b5")
    with mock.patch.object(autopol, "_active_real_name_case", side_effect=_fake_case):
        rec_pet = st.create(
            channel="petition", target_label="示例市政府", summary="依法申请信访复查",
            payload={
                "case_id": "case-t2-001", "action_class": "petition_review",
                "record_id": "rec-orig-001", "target_organ": "示例市政府",
                "summary": "依据信访工作条例第三十五条提起信访复查申请",
            },
            gate_report=_GATE_OK,
        )
        ok_day, _ = autopol.evaluate(rec_pet, st, pol, now=_DAY_TIME)
        ok_night, why_night = autopol.evaluate(rec_pet, st, pol, now=_NIGHT_TIME)
        ok_noref, _ = _eval_new(st, pol, "petition", "示例市政府", "缺少原记录号的信访复查", {
            "case_id": "case-t2-001", "action_class": "petition_review",
            "target_organ": "示例市政府", "summary": "依法申请信访复查",
        }, now=_NIGHT_TIME)
        ok_nat, _ = _eval_new(st, pol, "petition_national", "示例省政府", "信访复查申请", {
            "case_id": "case-t2-001", "action_class": "petition_review",
            "target_organ": "示例省政府", "summary": "依法申请信访复查",
        })
        ok_mail, _ = _eval_new(st, pol, "womail", "示例复查机关邮箱", "信访复查申请", {
            "case_id": "case-t2-001", "action_class": "petition_review",
            "target_organ": "示例市政府", "to": ["xf@example.gov.cn"],
            "subject": "关于不服处理意见书的信访复查申请", "body": "现依法申请信访复查。",
        })
        ok_recheck, why_recheck = _eval_new(st, pol, "petition", "示例省政府", "依法申请信访复核", {
            "case_id": "case-t2-001", "action_class": "petition_review", "record_id": "rec-orig-002",
            "target_organ": "示例省政府", "summary": "依法提交信访复核申请",
        }, now=_NIGHT_TIME)
        ok_unlinked, _ = _eval_new(st, pol, "petition", "示例市政府", "未建档信访复查申请", {
            "action_class": "petition_review", "record_id": "rec-orig-003",
            "target_organ": "示例市政府", "summary": "信访复查申请",
        }, now=_NIGHT_TIME)
    passed = (
        ok_day is False and ok_night is True and ok_noref is False and ok_nat is True and ok_mail is True
        and ok_recheck is False and "信访复核" in why_recheck and ok_unlinked is False
    )
    check("T2U-6 已建档在办案信访复查(petition夜间含原编号/国家信访/沃邮箱)放行，白天配额/缺原编号/终局信访复核/未建档一律拦截", passed, f"night={ok_night}({why_night})")


def _run_ops(*argv: str):
    buf = io.StringIO()
    with mock.patch.object(sys, "argv", ["advisor_ops.py", *argv]), redirect_stdout(buf):
        rc = advisor_ops.main()
    return rc, json.loads(buf.getvalue())


def _check_t2u_brokered_ops(tmp: Path, pol: dict, check) -> None:
    st_dir, cs_dir, pol_path = tmp / "t2u_b1_apr", tmp / "t2u_b1_cases", tmp / "t2u_b1_pol.json"
    pol_path.write_text(json.dumps(pol, ensure_ascii=False), encoding="utf-8")
    cs.CaseStateStore(cs_dir).create(case_id="case-b1-001", title="隔离代理二级测试案", track="supervision", stage="awaiting_reply")
    p_ok = tmp / "b1_12309_ok.json"
    p_ok.write_text(json.dumps({
        "case_id": "case-b1-001", "action_class": "procuratorate_procedural_supervision",
        "target_organ": "示例区人民检察院", "summary": "申请程序违法检察监督", "body_text": "请求就超期未送达程序违法开展监督。",
    }, ensure_ascii=False), encoding="utf-8")
    p_bad = tmp / "b1_12309_protest.json"
    p_bad.write_text(json.dumps({
        "case_id": "case-b1-001", "action_class": "procuratorate_procedural_supervision",
        "target_organ": "示例区人民检察院", "summary": "提请抗诉撤销原判", "body_text": "请求提起抗诉。",
    }, ensure_ascii=False), encoding="utf-8")
    p_dos = tmp / "b1_court_dos.json"
    p_dos.write_text(json.dumps({
        "case_id": "case-b1-001", "action_class": "dossier_reading_request",
        "court_name": "示例区人民法院", "case_no": "（2026）示0101行初888号", "summary": "申请在线阅卷调取全案卷宗",
    }, ensure_ascii=False), encoding="utf-8")
    env_b1 = {
        "ADVISOR_BROKERED": "1", "LEGAL_APPROVAL_DIR": str(st_dir),
        "LEGAL_CASE_STATE_DIR": str(cs_dir), "AUTONOMY_POLICY_FILE": str(pol_path),
    }
    with (
        mock.patch.dict(os.environ, env_b1, clear=False),
        mock.patch.object(autopol, "DEFAULT_POLICY_PATH", pol_path),
        mock.patch.object(ca.WebPortalAdapter, "commit", return_value={"ok": True, "status": "SUBMITTED", "receipt": {"receipt_no": "12309-AUTO-1"}}),
        mock.patch.object(ca.CourtOnlineAdapter, "commit", return_value={"ok": True, "status": "SUBMITTED", "receipt": {"receipt_no": "DOS-AUTO-1"}}),
    ):
        rc_ok, out_ok = _run_ops("prepare-web", "--channel", "12309", "--payload-json", str(p_ok))
        rc_bad, out_bad = _run_ops("prepare-web", "--channel", "12309", "--payload-json", str(p_bad))
        rc_dos, out_dos = _run_ops("prepare", "--channel", "court_online", "--payload-json", str(p_dos))
    passed = (
        rc_ok == 0 and out_ok.get("auto_sent") is True and out_ok.get("status") == "SUBMITTED"
        and rc_bad == 0 and not out_bad.get("auto_sent") and out_bad.get("status") == "PENDING"
        and rc_dos == 0 and out_dos.get("auto_sent") is True and out_dos.get("status") == "SUBMITTED"
    )
    check("T2U-7 隔离模式prepare-web(12309)与prepare(court_online阅卷)打通Tier-2静默闭环，含抗诉则降级PENDING等4位码", passed, f"ok={out_ok.get('status')} bad={out_bad.get('status')} dos={out_dos.get('status')}")


def _check_t2u_petition_exec_and_dedup(tmp: Path, pol: dict, check) -> None:
    import adapters.petition_eval as pe
    import business_content as bc
    import submission_content as sc

    st = aps.ApprovalStore(tmp / "t2u_b5_exec")
    pet_ad = ca.PetitionAdapter(approval_store=st, region="guangdong")
    p1 = pet_ad.prepare({
        "case_id": "case-t2-001", "action_class": "petition_evaluate",
        "target_organ": "示例市某局", "record_id": "rec-dedup-001",
        "rating": "不满意", "summary": "空白办结未出具书面处理意见书",
    })
    p2 = pet_ad.prepare({
        "case_id": "case-t2-001", "action_class": "petition_evaluate",
        "target_organ": "示例市某局", "record_id": "rec-dedup-002",
        "rating": "不满意", "summary": "空白办结未出具书面处理意见书",
    })
    r1, r2 = st.get(p1["approval_id"]), st.get(p2["approval_id"])
    st.mark_submitted(p1["approval_id"], {"confirmed": True, "receipt_no": "EVAL-rec-dedup-001"})
    dedup_distinct = (
        sc.dispatch_key(r1) != sc.dispatch_key(r2)
        and bc.business_fields("petition", r1["payload"], r1["target_label"], r1["summary"])
        != bc.business_fields("petition", r2["payload"], r2["target_label"], r2["summary"])
    )
    bc.refuse_duplicate(st, r2, now=1800000000)

    class _FakePage:
        def __init__(self, url: str, body: str):
            self.url = url
            self._body = body

        def inner_text(self, _sel: str) -> str:
            return self._body

    raw_runner = {"ok": False, "confirmed": False, "status": "SUBMISSION_UNKNOWN", "trajectory": [{"is_final_submit": True, "ok": True}]}
    v_ok = pe._verify_eval_outcome(
        _FakePage("https://wsxf.gdwsxf.gd.gov.cn/web/detail?id=rec-eval-99", "编号：rec-eval-99 评价成功 评价结果：不满意"),
        raw_runner, "编号：rec-eval-99 待评价", [], ref_no="rec-eval-99", rid="rec-eval-99", rating="不满意",
    )
    v_bad_rec = pe._verify_eval_outcome(
        _FakePage("https://wsxf.gdwsxf.gd.gov.cn/web/detail?id=other", "编号：rec-other 评价成功 评价结果：不满意"),
        raw_runner, "待评价", [], ref_no="rec-eval-99", rid="rec-eval-99", rating="不满意",
    )
    v_bad_rate = pe._verify_eval_outcome(
        _FakePage("https://wsxf.gdwsxf.gd.gov.cn/web/detail?id=rec-eval-99", "编号：rec-eval-99 评价成功 评价结果：满意"),
        raw_runner, "待评价", [], ref_no="rec-eval-99", rid="rec-eval-99", rating="不满意",
    )
    rev_prep = pet_ad.prepare({
        "case_id": "case-t2-001", "action_class": "petition_review",
        "record_id": "rec-rev-001", "target_organ": "示例市政府", "summary": "依法申请信访复查",
    })
    rev_calls: list[str] = []
    with (
        mock.patch.object(pe, "commit_live_petition_review", side_effect=lambda *a, **kw: rev_calls.append("review") or {"confirmed": True, "receipt_no": "FC20270102001"}),
        mock.patch.object(pet_ad, "_verified_submission", side_effect=AssertionError("must not route petition_review to new-complaint flow")),
    ):
        rev_res = pe.dispatch_petition_commit(
            pet_ad, st.get(rev_prep["approval_id"])["payload"], None,
            approval_id=rev_prep["approval_id"], browser_fn=lambda *a, **kw: None, sm_mod=None, error_cls=RuntimeError,
        )
    bad_url_rec = pe._format_review_receipt(
        pet_ad, {"confirmed": True, "receipt_no": "GD20270102009"}, "rec-rev-001", "示例市政府",
        "https://wsxf.gdwsxf.gd.gov.cn/web/detail?id=rec-rev-001", "https://wsxf.gdwsxf.gd.gov.cn/web/complaint",
    )
    passed = (
        dedup_distinct and v_ok["confirmed"] is True and v_ok["receipt_no"] == "EVAL-rec-eval-99"
        and v_bad_rec["confirmed"] is False and v_bad_rate["confirmed"] is False
        and rev_calls == ["review"] and rev_res.get("confirmed") is True and bad_url_rec["confirmed"] is False
    )
    check("T2U-8 评价按原记录去重且无新信访码仍按记录与等级核验确认，信访复查强制走专用复查执行器且拒绝普通投诉页", passed, f"rev={rev_calls} v_ok={v_ok['confirmed']}")


def run(tmp: Path, check) -> None:
    pol = _full_tier2_policy()
    _check_t2u_12309(tmp, pol, check)
    _check_t2u_12388_12389(tmp, pol, check)
    _check_t2u_court_dossier(tmp, pol, check)
    _check_t2u_petition_eval(tmp, pol, check)
    _check_t2u_route_mail(tmp, pol, check)
    _check_t2u_petition_review(tmp, pol, check)
    _check_t2u_brokered_ops(tmp, pol, check)
    _check_t2u_petition_exec_and_dedup(tmp, pol, check)
