#!/usr/bin/env python3
"""Unit tests for scripts/case_event_bus.py and unified AI client fallback in ai_service_client.py."""
from __future__ import annotations

import isolated_home  # noqa: F401  (must stay first)
import datetime as dt
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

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
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\nCASE_EVENT_BUS SUMMARY: {passed}/{len(RESULTS)} tests passed")
    if passed != len(RESULTS):
        sys.exit(1)


if __name__ == "__main__":
    run_tests()
