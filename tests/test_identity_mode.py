#!/usr/bin/env python3
"""Regression tests for real_name vs anonymous disclosure modes."""
from __future__ import annotations

import isolated_home  # noqa: F401  (must stay first)
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import approval_store as aps  # noqa: E402
import case_state as cs  # noqa: E402
import gate_check as gc  # noqa: E402


def run_tests() -> None:
    results: list[tuple[str, bool, str]] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        results.append((name, cond, detail))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        anon_body = tmp / "anon.txt"
        anon_body.write_text("匿名反映：某单位未依法办理。联系电话 13800138000，邮箱 test@example.com。", encoding="utf-8")
        ok_anon, err_anon, _ = gc.evaluate_gates(channel="womail", docs=[anon_body], identity_mode="anonymous")
        ok_real, err_real, _ = gc.evaluate_gates(channel="womail", docs=[anon_body], identity_mode="real_name")
        check(
            "IDM-1 匿名模式拒绝正文中的手机号/邮箱，实名模式放行",
            not ok_anon and any("匿名模式" in e for e in err_anon) and ok_real,
            str(err_anon[:2]),
        )

        ok_hotline, err_hotline, _ = gc.evaluate_gates(channel="hotline12345", docs=[anon_body], identity_mode="anonymous")
        check("IDM-1b 12345 匿名举报保留负责人电话/邮箱线索，不做 PII 改写", ok_hotline, str(err_hotline[:2]))

        clean = tmp / "clean.txt"
        clean.write_text("匿名反映：某单位未依法办理，请书面答复。", encoding="utf-8")
        ok_clean, err_clean, _ = gc.evaluate_gates(channel="womail", docs=[clean], identity_mode="anonymous")
        check("IDM-2 脱敏后的匿名正文放行", ok_clean, str(err_clean[:2]))

        store = aps.ApprovalStore(tmp / "approvals")
        rec = store.create(
            channel="womail",
            target_label="测试",
            summary="匿名测试",
            payload={"identity_mode": "anonymous", "to": ["office@example.gov.cn"], "subject": "x", "body": "x"},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        check("IDM-3 待批单记录匿名披露模式", rec["identity_mode"] == "anonymous" and "匿名" in aps.format_telegram_card(rec), "")
        try:
            store.create(
                channel="womail",
                target_label="测试",
                summary="非法模式",
                payload={"identity_mode": "secret", "to": ["office@example.gov.cn"], "subject": "x", "body": "x"},
                gate_report={"passed": True, "errors": [], "warnings": []},
            )
        except aps.ApprovalError:
            invalid_ok = True
        else:
            invalid_ok = False
        check("IDM-4 非法 identity_mode 拒绝建档", invalid_ok, "")

        cs_store = cs.CaseStateStore(tmp / "cases")
        case = cs_store.create(case_id="anon-001", title="匿名测试案", track="supervision", identity_mode="anonymous")
        check("IDM-5 案件状态记录匿名模式并在摘要返回", case["identity_mode"] == "anonymous" and cs_store.summary("anon-001")["identity_mode"] == "anonymous", "")

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\nIDENTITY_MODE SUMMARY: {passed}/{len(results)} tests passed")
    if passed != len(results):
        sys.exit(1)


if __name__ == "__main__":
    run_tests()
