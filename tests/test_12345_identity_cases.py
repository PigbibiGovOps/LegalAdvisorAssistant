#!/usr/bin/env python3
"""Separate real-name vs anonymous 12345 case-shape tests.

Fixtures are synthetic and modeled after the two real-name records and the
anonymous records that legitimately carry responsible-person phone leads in
external anonymous hotline bots. No source record content is copied or modified.
"""
from __future__ import annotations

import isolated_home  # noqa: F401  (must stay first)
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import approval_store as aps  # noqa: E402
import gate_check as gc  # noqa: E402


def run_tests() -> None:
    results: list[tuple[str, bool, str]] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        results.append((name, cond, detail))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        # Case A: historical real-name shape (anonymous=False; no lead phone required).
        real = tmp / "real_name_case.txt"
        real.write_text("实名反映：某派出所接处警程序问题。联系人 test@example.com。", encoding="utf-8")
        ok_real, err_real, _ = gc.evaluate_gates(channel="hotline12345", docs=[real], identity_mode="real_name")
        check("12345CASE-1 实名案例允许联系人信息", ok_real, str(err_real[:2]))

        # Case B: anonymous shape that legitimately carries a responsible-person lead.
        anon_lead = tmp / "anonymous_lead_case.txt"
        anon_lead.write_text("匿名反映：某单位负责人电话 13800138000，请核查该线索。", encoding="utf-8")
        ok_anon_hotline, err_anon_hotline, _ = gc.evaluate_gates(channel="hotline12345", docs=[anon_lead], identity_mode="anonymous")
        ok_anon_womail, err_anon_womail, _ = gc.evaluate_gates(channel="womail", docs=[anon_lead], identity_mode="anonymous")
        check(
            "12345CASE-2 匿名案例保留负责人电话线索；非12345匿名仍拦截",
            ok_anon_hotline and not ok_anon_womail and any("匿名模式" in e for e in err_anon_womail),
            f"hotline={err_anon_hotline[:1]} womail={err_anon_womail[:1]}",
        )

        store = aps.ApprovalStore(tmp / "approvals")
        real_rec = store.create(
            channel="hotline12345",
            target_label="12345 → 某单位",
            summary="实名案例",
            payload={"identity_mode": "real_name", "anonymous": False, "to": ["hotline@example.gov.cn"], "subject": "x", "body": "x"},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        anon_rec = store.create(
            channel="hotline12345",
            target_label="12345 → 某单位",
            summary="匿名案例",
            payload={"identity_mode": "anonymous", "anonymous": True, "to": ["hotline@example.gov.cn"], "subject": "x", "body": "x"},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        check(
            "12345CASE-3 两个案例分别记录实名/匿名模式且卡片可见",
            real_rec["identity_mode"] == "real_name"
            and anon_rec["identity_mode"] == "anonymous"
            and "实名" in aps.format_telegram_card(real_rec)
            and "匿名" in aps.format_telegram_card(anon_rec),
            "",
        )

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n12345_IDENTITY_CASES SUMMARY: {passed}/{len(results)} tests passed")
    if passed != len(results):
        sys.exit(1)


if __name__ == "__main__":
    run_tests()
