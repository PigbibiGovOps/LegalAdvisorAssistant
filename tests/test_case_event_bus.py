#!/usr/bin/env python3
"""Unit tests for scripts/case_event_bus.py and unified AI client fallback in ai_service_client.py."""
from __future__ import annotations

import isolated_home  # noqa: F401  (must stay first)
import datetime as dt
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import ai_service_client as asc  # noqa: E402
import case_event_bus as ceb  # noqa: E402
import case_state as cs  # noqa: E402
from watch_event_checks import run_watch_checks
import watch_regression_checks

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    status = "PASS" if ok else "FAIL"
    print(f"[{status}] {name}" + (f" :: {detail}" if detail else ""))


def run_all_watch_checks(check, tmp, today, ns_path):
    # These checks share one home with simulated chats. chat_login_checks covers the quiet gap.
    __import__("chat_activity").QUIET = 0
    run_watch_checks(check, tmp, today, ns_path)
    watch_regression_checks.run(check, tmp)
    __import__("watch_ownership_checks").run(check, tmp)
    __import__("quiet_checks").run(check, tmp)
    __import__("received_file_checks").run(check, tmp)


def run_tests() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        store = cs.CaseStateStore(tmp / "case_state")
        store.create(
            case_id="case-review-01",
            title="镜湖区行政复议履职监督案",
            track="judicial",
            parties={"respondent": "镜湖区司法局"},
            case_refs={"review_no": "镜行复字2026第100号"},
        )
        store.create(
            case_id="case-pet-02",
            title="广州市政务公开信息答复信访案",
            track="supervision",
            parties={"organ": "广州市政务服务和数据管理局"},
            case_refs={"petition_code": "WT20261210888"},
        )

        # CEB-1: Official reply + petition substantive reply match tracked cases, compute statutory deadlines, and deduplicate
        notify_state: dict[str, Any] = {}
        today = dt.date(2026, 12, 22)
        res1 = ceb.ingest_watch_events(
            store,
            replies=[
                {
                    "from": "review_office@example.gov.cn",
                    "subject": "镜行复字2026第100号终止决定书",
                    "date": "2026-12-22", "service_date": "2026-12-22", "body": "自送达之日起15日内上诉",
                    "summary": "镜湖区复议机构送达终止决定书",
                    "deadline_hint": "15日内上诉",
                    "category": "court_delivery",
                }
            ],
            petition_alerts=[
                {
                    "tag": "信访收到单位实质答复（请确认有无异议）",
                    "summary": "WT20261210888 · 已出具书面处理意见书",
                    "case_ref": "WT20261210888",
                    "organ": "广州市政务服务和数据管理局",
                }
            ],
            today=today,
            notify_state=notify_state,
        )
        # Second identical run must deduplicate cleanly
        res2 = ceb.ingest_watch_events(
            store,
            replies=[
                {
                    "from": "review_office@example.gov.cn",
                    "subject": "镜行复字2026第100号终止决定书",
                    "date": "2026-12-22", "service_date": "2026-12-22", "body": "自送达之日起15日内上诉",
                    "summary": "镜湖区复议机构送达终止决定书",
                    "deadline_hint": "15日内上诉",
                    "category": "court_delivery",
                }
            ],
            petition_alerts=[
                {
                    "tag": "信访收到单位实质答复（请确认有无异议）",
                    "summary": "WT20261210888 · 已出具书面处理意见书",
                    "case_ref": "WT20261210888",
                    "organ": "广州市政务服务和数据管理局",
                }
            ],
            today=today,
            notify_state=notify_state,
        )
        c1 = store.get("case-review-01")
        c2 = store.get("case-pet-02")
        check(
            "CEB-1 事件总线自动匹配案卷、写入事件/法定红线/下一步动作并在二次巡检严格去重",
            res1["ingested_count"] == 2
            and res1["deadlines_added"] == 2
            and res1["actions_added"] == 2
            and res2["ingested_count"] == 0
            and c1["deadlines"][0]["date"] == "2027-01-06"
            and c1["next_actions"][0]["owner"] == "advisor"
            and "受控闭环代签收" in c1["next_actions"][0]["action"]
            and c2["deadlines"][0]["date"] == "2027-01-21"
            and c2["next_actions"][0]["owner"] == "advisor",
            f"res1={res1} res2={res2} c1_dl={c1['deadlines']} c2_dl={c2['deadlines']}",
        )

        # CEB-2: Bounce generates B_OR_C proposal; unrelated event stays unmatched without polluting existing cases
        res3 = ceb.ingest_watch_events(
            store,
            bounces=[
                {
                    "from": "postmaster@wo.cn",
                    "subject": "退信：镜湖区行政复议履职监督案材料投递失败",
                    "date": "2026-12-22",
                    "summary": "550 mailbox unavailable 镜湖区行政复议",
                }
            ],
            consumer12315_alerts=[
                {
                    "tag": "12315 进展变化",
                    "summary": "完全无关的某外省装修公司投诉已受理",
                    "case_no": "1653999999",
                }
            ],
            today=today,
            notify_state=notify_state,
        )
        ctx_text = ceb.format_proposals_for_context(res3["proposals"])
        check(
            "CEB-2 退信自动生成改投建议、无关事件保持未匹配不污染现有案卷并可输出上下文摘要",
            res3["ingested_count"] == 0
            and res3["unmatched_count"] == 2
            and any(p["event_type"] == "email_bounce" and p["risk_level"] == "B_OR_C" for p in res3["proposals"])
            and "[事件驱动自动入卷与推进建议]" in ctx_text,
            f"res3={res3}",
        )

        # CEB-3: Working-day deadline hint uses 2026-2027 holiday calendar accurately
        dl_work = ceb.extract_deadline_from_hint("请在7个工作日内补正材料", start_date=dt.date(2026, 12, 28))
        check(
            "CEB-3 工作日相对期限短语调用 legal_deadlines 含法定节假日精确推算",
            dl_work is not None
            and dl_work["kind"] == "working"
            and dl_work["date"] > "2027-01-06",
            f"dl_work={dl_work}",
        )

        # CEB-4: Unified AI JSON client tries AI Gateway first, then falls back cleanly to direct GEMINI_API_KEY
        seen_urls: list[str] = []

        class _FakeResp:
            def __init__(self, obj: dict[str, Any]) -> None:
                self._raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")

            def read(self, n: int = -1) -> bytes:
                return self._raw if n < 0 else self._raw[:n]

            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *args: Any) -> bool:
                return False

        def _fallback_opener(req: Any, timeout: int = 30) -> _FakeResp:
            url = str(req.full_url)
            seen_urls.append(url)
            if "gw.example.invalid" in url:
                raise OSError("gateway temporarily unavailable")
            return _FakeResp({"candidates": [{"content": {"parts": [{"text": '{"ok": true, "source": "direct"}'}]}}]})

        unified = asc.call_unified_json(
            "return json",
            {"type": "object", "properties": {"ok": {"type": "boolean"}}},
            env={
                "AI_GATEWAY_URL": "https://gw.example.invalid",
                "AI_GATEWAY_TOKEN": "tok-gw",
                "GEMINI_API_KEY": "key-direct",
            },
            opener=_fallback_opener,
            diag_tag="test_unified",
        )
        check(
            "CEB-4 ai_service_client.call_unified_json 先走中央Gateway失败后平滑降级直连Gemini",
            unified == {"ok": True, "source": "direct"}
            and len(seen_urls) == 2
            and "gw.example.invalid" in seen_urls[0]
            and "generativelanguage.googleapis.com" in seen_urls[1],
            f"unified={unified} urls={seen_urls}",
        )

        # CEB-5: Codex regressions - shared court metadata, actual receipt date anchoring, elapsed-duration rejection, SMS preview, notify_state persistence
        import deadline_watch as dw

        store.create(
            case_id="case-court-a",
            title="示例高新法院案例A",
            track="judicial",
            case_refs={"court": "示例高新技术产业开发区人民法院", "case_no": "（2026）示0001行初0001号"},
        )
        store.create(
            case_id="case-court-b",
            title="示例高新法院案例B",
            track="judicial",
            case_refs={"court": "示例高新技术产业开发区人民法院", "case_no": "（2026）示0001行初0008号"},
        )
        matched_b = ceb.match_case_id(
            store,
            text_blob="示例高新技术产业开发区人民法院 （2026）示0001行初0008号 开庭通知",
        )
        # Historical reply date (2026-12-01) must anchor deadline to 2026-12-16, not polling date 2026-12-22
        ns_path = tmp / "dw_notify.json"
        ns_mem = dw.load_notify_state(ns_path)
        res_hist = ceb.ingest_watch_events(
            store,
            replies=[
                {
                    "from": "court@example.gov.cn",
                    "subject": "（2026）示0001行初0008号 判决书",
                    "date": "Tue, 01 Dec 2026 09:00:00 +0800",
                    "summary": "裁定书送达", "service_date": "2026-12-01", "body": "如不服本判决，送达后15日内上诉。",
                    "deadline_hint": "15日内上诉",
                    "category": "court_delivery",
                }
            ],
            petition_alerts=[
                {
                    "tag": "信访已办结/需核查是否实质答复",
                    "summary": "WT20261210888 提交已 60 天仍未办结",
                    "case_ref": "WT20261210888",
                }
            ],
            sms_alerts=[
                {
                    "tag": "法院电子送达短信",
                    "preview": "12368提醒：（2026）示0001行初0001号 电子送达请查收",
                }
            ],
            today=dt.date(2026, 12, 22),
            notify_state=ns_mem,
        )
        dw.save_notify_state(ns_path, ns_mem)
        ns_reloaded = dw.load_notify_state(ns_path)
        cb = store.get("case-court-b")
        ca_ev = store.get("case-court-a")["events"]
        cp_dls = store.get("case-pet-02")["deadlines"]
        check(
            "CEB-5 共享法院字段不串案、按真实收件日算期、拒把已过60天当未来期限、读SMS preview并持久化去重键",
            matched_b == ("case-court-b", "exact")
            and cb["deadlines"][0]["date"] == "2026-12-16"
            and any("12368提醒" in e["summary"] for e in ca_ev)
            and len(cp_dls) == 1
            and len(ns_reloaded.get("ingested_case_event_keys") or []) >= 3,
            f"matched={matched_b} cb_dl={cb['deadlines']} ca_ev={ca_ev} cp_dls={cp_dls}",
        )
        run_all_watch_checks(check, tmp, today, ns_path)

        # UX-P0 regressions: modern court dockets with digits, petition subject matching, dirty procedural triage migration, and partial detail silence
        import petition_closures as pc_mod
        import watch_polling as wp_mod
        import watch_progress as wprog_mod

        ux_store = cs.CaseStateStore(tmp / "ux_p0_cases")
        ux_store.create(
            case_id="case-demo-retrial",
            title="示例网络侵权审判监督案 （2025）示0002民初0004号",
            track="supervision",
            case_refs={"case_no": "（2025）示0002民初0004号"},
        )
        ux_store.create(
            case_id="case-notary-fee",
            title="示例市公证处公证费用咨询监督",
            track="supervision",
        )
        m_docket = ceb.match_case_id(
            ux_store,
            case_ref="DEMO-WT-0001",
            text_blob="向示例市中级人民法院申请院长依职权审判监督纠错 不服示例互联网法院（2025）示0002民初0004号民事裁定",
        )
        dirty_ns_path = tmp / "dirty_triage_state.json"
        dirty_ns_path.write_text(
            json.dumps(
                {
                    "triage": [
                        {
                            "event_key": "proc_fake_01",
                            "source": "petition",
                            "event_type": "petition_substantive_reply",
                            "subject": "咨询示例市公证处公证费用减免及材料要求的事项",
                            "raw_summary": "承办单位有了答复，2026年10月14日您提出的信访事项，根据《信访工作条例》的有关规定，本机关予以受理，并将在60日内作出书面答复，请耐心等待，并配合办理。 特此告知。请看看有无异议，需要复查/复核的话告诉我。",
                            "summary": "承办单位有了答复，2026年10月14日您提出的信访事项，根据《信访工作条例》的有关规定，本机关予以受理，并将在60日内作出书面答复，请耐心等待，并配合办理。 特此告知。请看看有无异议，需要复查/复核的话告诉我。",
                            "text_blob": "DEMO-WT-0002 信访收到单位实质答复",
                            "deadline_hint": "30日内复查",
                            "deadline": {"name": "30日内复查", "date": "2027-01-27", "due": "2027-01-27", "who": "owner"},
                            "due_date": "2027-01-27",
                            "first_seen": "2026-12-29",
                            "notified": False,
                        },
                        {
                            "event_key": "real_reply_02",
                            "source": "petition",
                            "event_type": "petition_substantive_reply",
                            "subject": "向示例市中级人民法院申请院长依职权审判监督纠错",
                            "raw_summary": "经审查，您的申诉材料已出具书面答复意见。",
                            "summary": "承办单位有了答复，经审查，您的申诉材料已出具书面答复意见。",
                            "text_blob": "DEMO-WT-0003 信访收到单位实质答复",
                            "deadline_hint": "30日内复查",
                            "deadline": {"name": "30日内复查", "date": "2027-01-28", "due": "2027-01-28", "who": "owner"},
                            "due_date": "2027-01-28",
                            "first_seen": "2026-12-29",
                            "suggested_case_id": "case-demo-retrial",
                            "notified": False,
                        },
                    ],
                    "matching_attempts": {"real_reply_02": ["sig", ""]},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        cleaned_ns = dw.load_notify_state(dirty_ns_path)
        due_after_clean = ceb.due_triage_entries(cleaned_ns["triage"], dt.date(2026, 12, 30))
        q_single = wprog_mod.question(due_after_clean)
        kb_triage = dw.build_triage_inline_keyboard(due_after_clean, ux_store)
        fb_nature = pc_mod.reply_nature(
            {"notice_text": "根据《信访工作条例》规定，本机关予以受理，并将在60日内作出书面答复，请耐心等待。"},
            ask=lambda *a, **kw: (_ for _ in ()).throw(TimeoutError("llm timeout")),
        )
        check(
            "UX-P0 含数字法院案号精确匹配、历史程序性假复查期自动静默清洗、单事项四要素提问与一键归卷按钮",
            m_docket == ("case-demo-retrial", "exact")
            and fb_nature == "procedural"
            and cleaned_ns["triage"][0]["event_type"] == "petition_update"
            and cleaned_ns["triage"][0]["due_date"] == ""
            and cleaned_ns["triage"][0]["notified"] is True
            and "向示例市中级人民法院" in cleaned_ns["triage"][1]["text_blob"]
            and "real_reply_02" not in cleaned_ns["matching_attempts"]
            and len(due_after_clean) == 1
            and "网上信访" in q_single
            and "复查截止 2027-01-28" in q_single
            and "请留意" not in q_single
            and kb_triage is not None
            and len(kb_triage["inline_keyboard"]) == 2
            and not wp_mod.incomplete("petition", {"ok": True, "incomplete": False, "detail_failed": True}),
            f"docket={m_docket} nature={fb_nature} q={q_single} kb={kb_triage}",
        )

        # UX-P1 regressions: clipped PushPlus SMS auto-prune, court reminder filtering, closed-case button guard & clear button titles
        import muse_portal_reader as mpr_mod
        import quiet_messages as qm_mod
        import sms_daily_advisor as sda_mod

        ux1_store = cs.CaseStateStore(tmp / "ux_p1_cases")
        ux1_store.create(
            case_id="closed-court-filing",
            title="示例省示例市中级人民法院 张某诉示例区人民政府行政复议一案（网上立案）",
            track="judicial",
            stage="closed",
        )
        ux1_store.create(
            case_id="active-court-filing",
            title="示例省示例市中级人民法院 张某诉示例市市场监督管理局行政复议一案（网上立案）",
            track="judicial",
            stage="awaiting_reply",
        )
        ux1_store.create(
            case_id="active-archived-exec",
            title="民事执行 · （2026）示0304执9999号 · 诉某乙侵权执行",
            track="judicial",
            stage="awaiting_reply",
        )
        ux1_store.add_event(
            "active-archived-exec",
            event_type="court_delivery",
            summary="已代签收归档：（2026）示0304执9999号执行裁定书",
            source="court_online",
            at="2026-12-29T09:00:00+08:00",
        )
        ux1_store.create(
            case_id="active-stale-exec",
            title="民事执行 · （2026）示0304执7777号 · 诉某丙侵权执行",
            track="judicial",
            stage="awaiting_reply",
        )
        ux1_store.add_event(
            "active-stale-exec",
            event_type="court_delivery",
            summary="已代签收归档：（2026）示0304执7777号执行裁定书",
            source="court_online",
            at="2026-01-10T10:00:00+08:00",
        )
        ux1_store.add_evidence(
            "active-stale-exec",
            evidence_id="ev_7777",
            path=str(tmp / "2026-01-10_exec_7777.pdf"),
            sha256="c" * 64,
            size=512,
            kind="pdf",
            label="2026-01-10 示例区人民法院执行裁定书（2026）示0304执7777号",
        )
        active_arch_chk = mpr_mod.check_local_court_archive(
            "【示例市中级人民法院】示例区人民法院温馨提醒:您在“示例数字法庭”小程序收到的（2026）示0304执9999号的裁定书等送达文书已超2小时未查看，请及时登录查看。",
            case_store=ux1_store,
            reference_date="2026-12-29",
        )
        stale_arch_chk = mpr_mod.check_local_court_archive(
            "【示例市中级人民法院】示例区人民法院温馨提醒:您在“示例数字法庭”小程序收到的（2026）示0304执7777号的裁定书等送达文书已超2小时未查看，请及时登录查看。",
            case_store=ux1_store,
            reference_date="2026-12-29",
        )
        newer_date_chk = mpr_mod.check_local_court_archive(
            "【示例市中级人民法院】示例区人民法院温馨提醒:您在“示例数字法庭”小程序收到的12月31日（2026）示0304执9999号的裁定书已超2小时未查看，请及时登录查看。",
            case_store=ux1_store,
            reference_date="2026-12-31",
        )
        non_court_duty_keep = not wprog_mod.is_non_substantive_court_reminder(
            "【行政复议中心】温馨提醒：请在7日内提交申请表，逾期视为放弃。"
        )
        court_duty_keep = not wprog_mod.is_non_substantive_court_reminder(
            "【示例区人民法院】温馨提醒：请在7日内提交申请表，逾期视为放弃。"
        )
        filtered_sms, _ = dw.filter_legal_sms_messages(
            [
                {
                    "receivedAtMs": 3000,
                    "text": "【示例市中级人民法院】示例区人民法院温馨提醒:",
                },
                {
                    "receivedAtMs": 4000,
                    "text": "【示例市中级人民法院】示例区人民法院温馨提醒：假期暂停对外接待。",
                },
                {
                    "receivedAtMs": 4500,
                    "text": "【行政复议中心】温馨提醒：请在7日内提交申请表，逾期视为放弃。",
                },
                {
                    "receivedAtMs": 5000,
                    "text": "【示例市中级人民法院】示例区人民法院温馨提醒:您在“示例数字法庭”小程序收到的（2026）示0305民初88888号的裁定书已送达，请登录查看。",
                },
            ],
            since_ms=1000,
        )
        sda_cands, _, _ = sda_mod.filter_candidate_sms(
            [
                {"receivedAtMs": 3000, "text": "【示例市中级人民法院】示例区人民法院温馨提醒:"},
                {"receivedAtMs": 3500, "text": "【行政复议中心】温馨提醒：请在7日内提交申请表，逾期视为放弃。"},
                {
                    "receivedAtMs": 4000,
                    "text": "【示例市中级人民法院】示例区人民法院温馨提醒:您在“示例数字法庭”小程序收到的（2026）示0305民初88888号的裁定书已送达，请登录查看。",
                },
            ],
            since_ms=1000,
        )
        legacy_sms_path = tmp / "legacy_sms_triage.json"
        legacy_sms_path.write_text(
            json.dumps(
                {
                    "triage": [
                        {
                            "event_key": "item_01",
                            "source": "sms",
                            "event_type": "court_delivery",
                            "raw_summary": "短信转发 标题：短信转发 链接：https://www.pushplus.plus/shortMessage/aaa111 【示例市中级人民法院】示例区人民法院温馨提醒:",
                            "summary": "12368：短信转发 标题：短信转发 链接：https://www.pushplus.plus/shortMessage/aaa111 【示例市中级人民法院】示例区人民法院温馨提醒:",
                            "first_seen": "2026-12-28",
                            "due_date": "",
                            "notified": False,
                        },
                        {
                            "event_key": "item_02",
                            "source": "sms",
                            "event_type": "court_delivery",
                            "raw_summary": "短信转发 标题：短信转发 链接：https://www.pushplus.plus/shortMessage/bbb222 【示例市中级人民法院】张某,（2026）示0304执21",
                            "summary": "12368：短信转发 标题：短信转发 链接：https://www.pushplus.plus/shortMessage/bbb222 【示例市中级人民法院】张某,（2026）示0304执21",
                            "first_seen": "2026-12-28",
                            "due_date": "",
                            "notified": False,
                        },
                        {
                            "event_key": "item_03",
                            "source": "sms",
                            "event_type": "court_delivery",
                            "raw_summary": "【示例市中级人民法院】示例区人民法院温馨提醒:您在“示例数字法庭”小程序收到的（2026）示0304执9999号的裁定书等送达文书已超2小时未查看，请及时登录查看。",
                            "summary": "12368：【示例市中级人民法院】示例区人民法院温馨提醒:您在“示例数字法庭”小程序收到的（2026）示0304执9999号的裁定书等送达文书已超2小时未查看，请及时登录查看。",
                            "text_blob": "12368 （2026）示0304执9999号 裁定书 已超2小时未查看",
                            "first_seen": "2026-12-29",
                            "due_date": "",
                            "suggested_case_id": "closed-court-filing",
                            "notified": False,
                        },
                        {
                            "event_key": "item_04",
                            "source": "womail",
                            "event_type": "official_reply",
                            "subject": "Re:政府信息公开申请（示例酒店食品经营许可）",
                            "raw_summary": "示例行政公署不予直接办理，指引改向示例市人民政府依申请公开网址申请",
                            "summary": "示例行政公署｜示例行政公署不予直接办理，指引改向示例市人民政府依申请公开网址申请",
                            "text_blob": "示例行政公署 政府信息公开申请 示例酒店食品经营许可",
                            "event_date": "2026-12-30",
                            "first_seen": "2026-12-30",
                            "due_date": "",
                            "suggested_case_id": "closed-court-filing",
                            "notified": False,
                        },
                    ],
                    "matching_attempts": {"item_01": ["sig", ""]},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        loaded_sms_ns = dw.load_notify_state(legacy_sms_path)
        ceb.ingest_watch_events(ux1_store, notify_state=loaded_sms_ns, today=dt.date(2027, 1, 1))
        remaining_keys = [e["event_key"] for e in loaded_sms_ns["triage"]]
        cleaned_nested = wprog_mod.clean("【示例省示例市中级人民法院】示例省示例市甲区人民法院温馨提醒:")
        non_doc_court_phrase = wprog_mod._triage_event_phrase(
            {"source": "sms", "event_type": "court_delivery", "summary": "12368：示例区人民法院提示联系书记员"}
        )
        q_womail = wprog_mod.question(loaded_sms_ns["triage"])
        kb_closed = dw.build_triage_inline_keyboard(
            [{"event_key": "000011112222", "suggested_case_id": "closed-court-filing"}], ux1_store
        )
        kb_active = dw.build_triage_inline_keyboard(
            [{"event_key": "000011112222", "suggested_case_id": "active-court-filing"}], ux1_store
        )
        fuzzy_closed_skip = ceb.match_case_id(
            ux1_store,
            text_blob="示例省示例市中级人民法院 张某诉示例区人民政府行政复议",
        )
        check(
            "UX-P1 截断PushPlus短信与近期已归档催看自动消项、旧归档不误抑新裁定、非法院及含限期义务提醒保留、双法院冒号清洗与按钮优化",
            active_arch_chk.get("status") == "ALREADY_ARCHIVED"
            and stale_arch_chk.get("status") == "MINIPROGRAM_ONLY_NEEDS_EXPORT"
            and newer_date_chk.get("status") == "MINIPROGRAM_ONLY_NEEDS_EXPORT"
            and non_court_duty_keep
            and court_duty_keep
            and len(filtered_sms) == 2
            and any("提交申请表" in item["preview"] for item in filtered_sms)
            and any("88888号" in item["preview"] for item in filtered_sms)
            and len(sda_cands) == 2
            and remaining_keys == ["item_04"]
            and "item_01" in loaded_sms_ns["ingested_case_event_keys"]
            and "item_02" in loaded_sms_ns["ingested_case_event_keys"]
            and "item_03" in loaded_sms_ns["ingested_case_event_keys"]
            and len(ux1_store.get("active-archived-exec")["events"]) == 2
            and loaded_sms_ns["triage"][0]["suggested_case_id"] is None
            and cleaned_nested == "示例省示例市甲区人民法院温馨提醒"
            and ":" not in cleaned_nested
            and non_doc_court_phrase == "有法院通知"
            and "12月30日邮箱《政府信息公开申请（示例酒店食品经营许可）》" in q_womail
            and "Re:" not in q_womail
            and "摘要：" in q_womail
            and qm_mod.valid(q_womail)
            and kb_closed is not None
            and len(kb_closed["inline_keyboard"]) == 1
            and kb_active is not None
            and len(kb_active["inline_keyboard"]) == 2
            and "市场监督管理局行政复议" in kb_active["inline_keyboard"][0][0]["text"]
            and "中级人民法院" not in kb_active["inline_keyboard"][0][0]["text"]
            and fuzzy_closed_skip != ("closed-court-filing", "fuzzy"),
            f"arch={active_arch_chk} filt={filtered_sms} rem={remaining_keys} cleaned={cleaned_nested!r} "
            f"phrase={non_doc_court_phrase!r} q={q_womail!r} kb_c={kb_closed} kb_a={kb_active} fuzzy={fuzzy_closed_skip}",
        )

        # FIX-01: Codex P2 — _has_recent_archived_doc reads received_at, service_date, service.timestamp (TZ-aware),
        # official_doc_received + event_date, ignores ancestor folder date, and AUTH_REQUIRED fallback avoids **
        f1_store = cs.CaseStateStore(tmp / "fix01_cases")
        f1_store.create(case_id="c-svc-ts", title="行政一审 · （2026）示7101行初5536号 · 诉甲局", track="judicial", stage="awaiting_reply")
        c_svc = f1_store.get("c-svc-ts")
        c_svc["evidence"] = [
            {
                "id": "ev_svc",
                "path": str(tmp / "2025-03-01_old_case_dir" / "行政裁定书.pdf"),
                "label": "（2026）示7101行初5536号 行政裁定书",
                "acquisitions": [{"source": "court", "service": {"timestamp": "2026-12-30T16:30:00Z"}}],
            }
        ]
        f1_store._write(c_svc)
        chk_tz_svc = mpr_mod.check_local_court_archive(
            "【示例铁路运输法院】您在小程序收到12月31日（2026）示7101行初5536号行政裁定书已超2小时未查看。",
            case_store=f1_store,
            reference_date="2026-12-31",
        )
        f1_store.create(case_id="c-recv-at", title="行政一审 · （2026）示7101行初5537号 · 诉乙局", track="judicial", stage="awaiting_reply")
        c_rec = f1_store.get("c-recv-at")
        c_rec["evidence"] = [
            {
                "id": "ev_rec",
                "path": str(tmp / "2025-02-01_old_case_dir" / "裁定书.pdf"),
                "label": "（2026）示7101行初5537号 裁定书",
                "acquisitions": [{"source": "womail", "received_at": "2026-12-31T08:00:00+08:00"}],
            }
        ]
        f1_store._write(c_rec)
        chk_recv_at = mpr_mod.check_local_court_archive(
            "【示例铁路运输法院】您在小程序收到（2026）示7101行初5537号裁定书已超2小时未查看。",
            case_store=f1_store,
            reference_date="2026-12-31",
        )
        f1_store.create(case_id="c-ev-date", title="行政一审 · （2026）示7101行初5538号 · 诉丙局", track="judicial", stage="awaiting_reply")
        c_evd = f1_store.get("c-ev-date")
        c_evd["events"].append(
            {"type": "official_doc_received", "event_date": "2026-12-30", "summary": "（2026）示7101行初5538号 行政裁定书"}
        )
        f1_store._write(c_evd)
        chk_ev_date = mpr_mod.check_local_court_archive(
            "【示例铁路运输法院】您在小程序收到（2026）示7101行初5538号行政裁定书已超2小时未查看。",
            case_store=f1_store,
            reference_date="2026-12-31",
        )
        check(
            "FIX-01 归档判定识别 service.timestamp(含跨零点时区)/received_at/official_doc_received 且不被父目录旧日期误杀",
            chk_tz_svc.get("status") == "ALREADY_ARCHIVED"
            and chk_recv_at.get("status") == "ALREADY_ARCHIVED"
            and chk_ev_date.get("status") == "ALREADY_ARCHIVED",
            f"tz={chk_tz_svc} recv={chk_recv_at} evd={chk_ev_date}",
        )

        # FIX-02: watch_state.save_notify_state preserves concurrently resolved triage keys under file_lock
        import watch_state as ws_mod

        ws_path = tmp / "concurrent_notify_state.json"
        initial_ns = ws_mod.load_notify_state(ws_path)
        initial_ns["triage"] = [{"event_key": "k_race_1", "summary": "待分拣通知A"}, {"event_key": "k_race_2", "summary": "待分拣通知B"}]
        ws_mod.save_notify_state(ws_path, initial_ns)
        stale_snapshot = ws_mod.load_notify_state(ws_path)
        resolved_state = ws_mod.resolve_triage_atomic(ws_path, f1_store, "k_race_1", case_id=None)
        # Stale deadline_watch run saves its older in-memory triage list containing k_race_1
        ws_mod.save_notify_state(ws_path, stale_snapshot)
        reloaded_ns = ws_mod.load_notify_state(ws_path)
        check(
            "FIX-02 并发保存 watch_state 不会复活已通过按钮解决的分拣项",
            isinstance(resolved_state, dict)
            and [x["event_key"] for x in reloaded_ns["triage"]] == ["k_race_2"]
            and "k_race_1" in reloaded_ns["resolved_triage_keys"],
            f"reloaded={reloaded_ns}",
        )

        # FIX-03: SMS preserves long .court.gov.cn URL past 120 chars, reads docket into case_ref, and avoids prefix collision
        long_url = "https://zxfw.court.gov.cn/zxfw/#/pagesAjkj/app/wssd/index?qdbh=" + ("a" * 32) + "&sdbh=" + ("b" * 32)
        sms_f3, _ = dw.filter_legal_sms_messages(
            [
                {
                    "receivedAtMs": 1798684269000,
                    "text": f"【示例铁路运输法院】张某你好，请查收（2026）示7101行初5536号案件中你的送达文书：行政裁定书。请及时登录查看详情并点击链接查阅：{long_url}",
                },
                {
                    "receivedAtMs": 1798684271000,
                    "text": f"【示例铁路运输法院】张某你好，请查收（2026）示7101行初5537号案件中你的送达文书：行政裁定书。请及时登录查看详情并点击链接查阅：{long_url}",
                },
            ],
            since_ms=1,
        )
        ev_f3_a = ceb._sms_event(sms_f3[0])
        ev_f3_b = ceb._sms_event(sms_f3[1])
        check(
            "FIX-03 短信告警保留 120 字后法院链接、写入 docket 到 case_ref 且同前缀不同案号生成独立 event_key",
            len(sms_f3) == 2
            and long_url in sms_f3[0].get("text", "")
            and ev_f3_a["case_ref"] == "（2026）示7101行初5536号"
            and ev_f3_b["case_ref"] == "（2026）示7101行初5537号"
            and ev_f3_a["event_key"] != ev_f3_b["event_key"],
            f"a={ev_f3_a} b={ev_f3_b}",
        )

        # FIX-04: gd_ysqgk routes separately with source=gd_ysqgk, emits 20-working-day due alerts deduped per stage, survives quiet_messages
        from adapters.gd_ysqgk import GdYsqgkAdapter

        ysq_snap1 = {
            "applications": [
                {
                    "apply_no": "YSQ20261201001",
                    "organ": "示例市司法局",
                    "title": "关于公开执法记录的申请",
                    "status": "办理中",
                    "submitted_at": "2026-12-01",
                }
            ]
        }
        ysq_alerts1 = GdYsqgkAdapter.summarize_application_updates(ysq_snap1, None, today=dt.date(2026, 12, 28))
        ysq_snap2 = json.loads(json.dumps(ysq_snap1))
        ysq_alerts2 = GdYsqgkAdapter.summarize_application_updates(ysq_snap2, ysq_snap1, today=dt.date(2026, 12, 28))
        ysq_notices = list(qm_mod.notices("ysqgk", ysq_alerts1))
        ysq_store = cs.CaseStateStore(tmp / "ysq_cases")
        ysq_store.create(
            case_id="case-ysq-01",
            title="示例市司法局政府信息公开申请",
            track="regulatory",
            stage="awaiting_reply",
            case_refs={"ysqgk_no": "YSQ20261201001"},
        )
        ysq_ns = ws_mod.load_notify_state(tmp / "ysq_ns.json")
        ysq_ing = ceb.ingest_watch_events(ysq_store, ysqgk_alerts=ysq_alerts1, notify_state=ysq_ns, today=dt.date(2026, 12, 28))
        ysq_case_events = ysq_store.get("case-ysq-01")["events"]
        check(
            "FIX-04 广东依申请公开独立源入库、20工作日临期/超期按阶段去重且通过 quiet_messages",
            len(ysq_alerts1) == 1
            and not ysq_alerts1[0].get("overdue")
            and bool(ysq_alerts1[0].get("due_date"))
            and ysq_alerts2 == []
            and len(ysq_notices) == 1
            and ysq_ing["ingested_count"] == 1
            and any(ev.get("source") == "gd_ysqgk" for ev in ysq_case_events),
            f"a1={ysq_alerts1} a2={ysq_alerts2} notices={ysq_notices} evs={ysq_case_events}",
        )

        # FIX-05: intake_official_doc honors LEGAL_CASES_DIR over LEGAL_CASES_ROOT
        import intake_official_doc as iod_mod

        iod_dir_a = tmp / "dir_a"
        iod_dir_b = tmp / "dir_b"
        iod_dir_a.mkdir()
        iod_dir_b.mkdir()
        iod_src = tmp / "official_ruling.txt"
        iod_src.write_text("行政裁定书示例内容", encoding="utf-8")
        iod_cases_state = tmp / "iod_state"
        iod_st = cs.CaseStateStore(iod_cases_state)
        iod_st.create(case_id="case-iod-01", title="示例行政案", track="judicial", stage="awaiting_reply")
        with patch.dict(os.environ, {"LEGAL_CASES_DIR": str(iod_dir_a), "LEGAL_CASES_ROOT": str(iod_dir_b)}):
            iod_res = iod_mod.intake_official_document(
                case_id="case-iod-01",
                file_paths=[iod_src],
                doc_type="ruling",
                service_date="2026-12-30",
                delivery_channel="mail_ems",
                state_dir=iod_cases_state,
            )
        archived_paths = [str(x) for x in (iod_res.get("archived_files") or [])]
        check(
            "FIX-05 intake_official_doc 优先读取 LEGAL_CASES_DIR",
            bool(archived_paths) and all(str(iod_dir_a) in p for p in archived_paths),
            f"archived={archived_paths!r}",
        )

        # FIX-06: sms_realtime_subscriber PAGE_SIZE=200, strips **, defers cursor/dedupe on failed card send, holds keyboard when recent chat
        import chat_activity as ca_mod
        import sms_backlog as sb_mod
        import sms_realtime_subscriber as srs_mod

        brief_clean = srs_mod.format_realtime_mail_briefing(
            [],
            [{"subject": "行政复议受理通知书", "from": "office@example.invalid", "summary": "**请于5日内补正**"}],
        )
        sb_rows = [{"receivedAtMs": 1000 + i, "text": f"m{i}"} for i in range(10)]
        sb_sel, sb_alerts, sb_cur, _sb_note = sb_mod.batch(
            sb_rows,
            {"last_ts_ms": 0, "processed": {}, "retries": {}},
            {},
            None,
            lambda page: {},
            page_size=sb_mod.PAGE_SIZE,
        )
        rt_cursor_held = tmp / "rt_sub_held.json"
        held_cards: list[tuple[str, dict | None]] = []
        sub_held = srs_mod.RealtimeSmsSubscriber(
            cursor_file=rt_cursor_held,
            workspace=tmp,
            env={"TELEGRAM_BOT_TOKEN": "tok-demo", "TELEGRAM_CHAT_ID": "999"},
            portal_read_fn=lambda _ev: {
                "ok": True,
                "status": "AUTH_REQUIRED",
                "advisor_card": "需要重新登录信访平台",
                "reply_markup": {"inline_keyboard": [[{"text": "登录", "callback_data": "login:petition"}]]},
            },
        )
        portal_task_stub = {
            "target_url": "https://wsxf.gd.gov.cn",
            "target_organ": "示例市司法局",
            "submitted_date": "2026-12-20",
            "query_code": "WT20261220001",
        }
        sub_held.push_webhook_payload({"sender": "10680001", "text": "【示例信访】您反映的事项已有新答复，请登录平台查询"}, now_ms=1798700000000)
        with patch.object(srs_mod.mpr, "plan_portal_read_task", return_value=portal_task_stub), patch.object(
            ca_mod, "recent", return_value=True
        ), patch.object(
            ca_mod, "hold", side_effect=lambda txt, kb=None: (held_cards.append((txt, kb)), True)[1]
        ):
            srs_res_held = sub_held.process_once(now=dt.datetime(2026, 12, 31, 14, 0, tzinfo=dw.TZ))
        rt_cursor_fail = tmp / "rt_sub_fail.json"
        sub_fail = srs_mod.RealtimeSmsSubscriber(
            cursor_file=rt_cursor_fail,
            workspace=tmp,
            env={"TELEGRAM_BOT_TOKEN": "tok-demo", "TELEGRAM_CHAT_ID": "999"},
            send_fn=lambda _t: False,
            portal_read_fn=lambda _ev: {
                "ok": True,
                "status": "AUTH_REQUIRED",
                "advisor_card": "需要重新登录信访平台",
            },
        )
        sub_fail.push_webhook_payload({"sender": "10680001", "text": "【示例信访】您反映的事项已有新答复，请登录平台查询"}, now_ms=1798700000000)
        with patch.object(srs_mod.mpr, "plan_portal_read_task", return_value=portal_task_stub), patch.object(
            ca_mod, "recent", return_value=False
        ):
            srs_res_fail = sub_fail.process_once(now=dt.datetime(2026, 12, 31, 14, 0, tzinfo=dw.TZ))
        check(
            "FIX-06 实时订阅剥离星号、分页步长一致、活跃聊天暂存带按钮卡片且发送失败不推进游标也不记防重",
            "**" not in brief_clean
            and sb_cur["last_ts_ms"] == 1009
            and len(held_cards) == 1
            and held_cards[0][1] is not None
            and srs_res_held.get("portal_cards_sent") == 1
            and bool(sub_held._recent_portal_triggers)
            and srs_res_fail.get("event") == "send_failed"
            and not rt_cursor_fail.exists()
            and not sub_fail._recent_portal_triggers,
            f"brief={brief_clean!r} held={held_cards!r} res_held={srs_res_held} res_fail={srs_res_fail}",
        )

        # Archive DB exact matching: unique work-order match, multi-case subject disambiguation, and ID-card guard.
        import sqlite3
        import case_event_matching as cem_mod
        import quiet_messages as qm_mod
        import watch_progress as wp_mod
        db_path = tmp / "case_search_match.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE docs (path TEXT, rel_path TEXT, case_dir TEXT, filename TEXT, text TEXT)")
        conn.executemany(
            "INSERT INTO docs (path, rel_path, case_dir, filename, text) VALUES (?, ?, ?, ?, ?)",
            [
                ("/cases/a.md", "再审监督/（2025）示例终2005号/a.md", "再审监督/（2025）示例终2005号", "a.md",
                 "工单0199052111330284401 涉省厅警务督察总队投诉及再审材料"),
                ("/cases/b.md", "行政诉讼/（2026）示例行初9001号/b.md", "行政诉讼/（2026）示例行初9001号", "b.md",
                 "工单0199052111330284401 政府信息公开起诉状"),
                ("/cases/c.md", "行政诉讼/（2026）示例行初9002号/c.md", "行政诉讼/（2026）示例行初9002号", "c.md",
                 "工单0199052111330284401 与唯一工单0199099988887777666 及长号0199088877776666555123"),
                ("/cases/d.md", "行政诉讼/（2026）示例行初9002号/id.md", "行政诉讼/（2026）示例行初9002号", "id.md",
                 "身份证440106199001011234"),
            ],
        )
        conn.commit()
        conn.close()
        mock_cases = [
            {"case_id": "ledger-reexam", "stage": "active", "title": "再审监督 · （2025）示例终2005号",
             "case_refs": {"ledger_dir": "再审监督/（2025）示例终2005号"}, "events": []},
            {"case_id": "lit-9001", "stage": "active", "title": "行政诉讼 · （2026）示例行初9001号",
             "case_refs": {"ledger_dir": "行政诉讼/（2026）示例行初9001号"}, "events": []},
            {"case_id": "lit-9002", "stage": "active", "title": "行政诉讼 · （2026）示例行初9002号",
             "case_refs": {"ledger_dir": "行政诉讼/（2026）示例行初9002号"}, "events": []},
        ]
        with patch.dict(os.environ, {"CASE_SEARCH_DB": str(db_path)}):
            m_unique = cem_mod.match_case(mock_cases, "WT4400002026121199999", "反映工单0199099988887777666处理结果", "")
            m_disamb = cem_mod.match_case(
                mock_cases,
                "WT4400002026121126661",
                "示例市公安局 【请转示例省公安厅警务督察总队】 涉及12345工单0199052111330284401核查问题",
                "",
            )
            m_ambig = cem_mod.match_case(mock_cases, "WT4400002026121188888", "仅提及工单0199052111330284401无特定机关", "")
            m_id_guard = cem_mod.match_case(mock_cases, "WT4400002026121177777", "当事人身份证440106199001011234来信", "")
            m_prefix_guard = cem_mod.match_case(mock_cases, "WT4400002026121166666", "反映工单0199088877776666555处理结果", "")
        check(
            "Archive DB exact match resolves unique and subject-disambiguated work orders while blocking ID cards and prefix collisions",
            m_unique == ("lit-9002", "exact")
            and m_disamb == ("ledger-reexam", "exact")
            and m_ambig == (None, None)
            and m_id_guard == (None, None)
            and m_prefix_guard == (None, None),
            f"unique={m_unique} disamb={m_disamb} ambig={m_ambig} id_guard={m_id_guard} prefix_guard={m_prefix_guard}",
        )

        # Petition event preserves full notice_text, and triage question cleans routing titles & reply gists.
        long_notice = (
            "张三：本机关于2026年12月16日收到您向示例网上信访投诉平台反映的事项。"
            "现回复如下：1.关于12345工单0199052111330284401核查问题。"
            "经核查，当时承办工作人员未能留存回复您的证明材料，已责令落实整改。"
        )
        pet_evs = ceb._build_events_from_watch(
            petition_alerts=[{
                "tag": "信访收到单位实质答复（请确认有无异议）",
                "organ": "示例市公安局",
                "subject": "【请转示例省公安厅警务督察总队】",
                "closure": "reply",
                "case_ref": "WT4400002026121126661",
                "reply_date": "2026-12-31",
                "notice_text": long_notice,
                "summary": f"示例市公安局有了答复，{long_notice[:100]}。请看看有无异议，需要复查/复核的话告诉我。",
            }]
        )
        triage_q = wp_mod.question([{
            **pet_evs[0],
            "event_date": "2026-12-31",
            "due_date": "2027-01-29",
            "deadline": {"name": "30日内复查", "due": "2027-01-31"},
        }])
        clipped_q = wp_mod.question([{
            "source": "petition",
            "event_type": "petition_substantive_reply",
            "organ": "示例市公安局",
            "subject": "【请转示例省公安厅警务督察总队】",
            "raw_summary": "示例市公安局有了答复，张三：本机关于2026年12月16日收到您向示例网上信访平台反映的",
            "summary": "收到答复",
            "event_date": "2026-12-31",
        }])
        check(
            "Petition event keeps full notice_text and triage copy uses parenthetical routing title and clean substantive gist",
            "0199052111330284401" in pet_evs[0]["text_blob"]
            and pet_evs[0].get("notice_text") == long_notice
            and "《示例市公安局（请转示例省公安厅警务督察总队）》" in triage_q
            and "示例市公安局的请转" not in triage_q
            and "张三" not in triage_q
            and "本机关于" not in triage_q
            and "未能留存回复您的证明材料" in triage_q
            and qm_mod.valid(triage_q)
            and "摘要：" not in clipped_q
            and "张三" not in clipped_q,
            f"triage_q={triage_q!r} clipped_q={clipped_q!r}",
        )
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\nCASE_EVENT_BUS SUMMARY: {passed}/{len(RESULTS)} tests passed")
    if passed != len(RESULTS):
        sys.exit(1)


if __name__ == "__main__":
    run_tests()
