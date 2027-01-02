#!/usr/bin/env python3
"""Governance regression checks: hard gates, CI coverage, and soft/hard policy wiring."""
from __future__ import annotations

import isolated_home  # noqa: F401  (must stay first)
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from approval_interface_checks import check_wrong_attempts  # noqa: E402
import approval_store as aps  # noqa: E402
import evidence_guard as eg  # noqa: E402
import legal_deadlines as ld  # noqa: E402
from sandbox_broker_checks import run as check_sandbox
from browser_guard_checks import check_deployed_guard
from audit_p0_regression_checks import run as check_audit_p0
from audit_p1_regression_checks import run as check_audit_p1
from audit_p2_regression_checks import run as check_audit_p2
from ux_guardrail_checks import run as check_ux_guardrails


def _run_audit_suites(check) -> None:
    check_sandbox(check)
    check_audit_p0(check)
    check_audit_p1(check)
    check_audit_p2(check)
    check_ux_guardrails(check)



def run_tests() -> None:
    results: list[tuple[str, bool, str]] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        results.append((name, cond, detail))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))

    with tempfile.TemporaryDirectory() as td:
        store = aps.ApprovalStore(Path(td) / "approvals")
        rec = store.create(
            channel="womail",
            target_label="沃邮箱 → 政务邮箱",
            summary="治理测试",
            payload={"to": ["office@example.gov.cn"], "subject": "测试", "body": "测试"},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        try:
            store.verify_ready_for_commit(rec["approval_id"])
        except aps.ApprovalError:
            gate_ok = True
        else:
            gate_ok = False
        check("GOV-1 未批准的待批单被硬闸门拒绝", gate_ok, "")
        check_wrong_attempts(store, rec, check)
    with tempfile.TemporaryDirectory() as td:
        f = Path(td) / "evidence.pdf"
        f.write_bytes(b"evidence-content")
        store = aps.ApprovalStore(Path(td) / "approvals")
        digest = eg.sha256_file(f)
        rec = store.create(
            channel="womail",
            target_label="证据删除审批",
            summary="删除测试证据",
            payload={"action_class": "evidence_delete", "evidence": [{"sha256": digest}]},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        try:
            eg.delete_with_approval([f], approval_id=rec["approval_id"], store=store)
            denied = False
        except aps.ApprovalError:
            denied = True
        store.approve(rec["approval_id"], confirm_code=store.get(rec["approval_id"])["confirm_code"])
        trash = Path(td) / "trash"
        out = eg.delete_with_approval([f], approval_id=rec["approval_id"], store=store, trash_dir=trash)
        check(
            "GOV-8 证据删除必须 APPROVED 且哈希匹配并进回收站",
            denied and out["ok"] and not f.exists() and Path(out["deleted"][0]).is_file(),
            str(out),
        )

    check_deployed_guard(ROOT, check)
    _run_audit_suites(check)
    sec = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
    check(
        "GOV-3 安全策略写明四位码确认和同用户隔离限制",
        "owner-only four-digit code" in sec and "same user" in sec,
        "",
    )

    constraints = (ROOT / "skills" / "legal-advisor" / "references" / "constraints-soft-hard.md")
    ctext = constraints.read_text(encoding="utf-8") if constraints.is_file() else ""
    check(
        "GOV-4 软硬约束矩阵存在并标记 GAP",
        "软约束" in ctext and "硬约束" in ctext and "GAP" in ctext,
        "",
    )

    workflows = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
    perms_ok = bool(workflows)
    for wf in workflows:
        text = wf.read_text(encoding="utf-8")
        if "permissions:" not in text or "contents: read" not in text:
            perms_ok = False
            break
    check("GOV-5 所有 GitHub Actions 工作流最小权限 contents:read", perms_ok, str([w.name for w in workflows]))

    ut = (ROOT / ".github" / "workflows" / "unit-tests.yml").read_text(encoding="utf-8")
    required_tests = (
        "test_gates.py",
        "test_watchdog.py",
        "test_model_selector.py",
        "test_bridge.py",
        "test_captcha_solver.py",
        "test_autonomy_policy.py",
        "test_case_ops.py",
        "test_workflow_ops.py",
    )
    missing = [t for t in required_tests if t not in ut]
    check("GOV-6 CI 覆盖全部关键回归套件", not missing, str(missing))

    cal = ld.Calendar.load(ROOT / "config" / "legal_calendar.json")
    check(
        "GOV-7 2026 官方节假日日历已加载",
        not cal.is_working_day(ld.dt.date(2026, 2, 17))
        and cal.is_working_day(ld.dt.date(2026, 2, 14)),
        "",
    )

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\nGOVERNANCE_CONSTRAINTS SUMMARY: {passed}/{len(results)} tests passed")
    if passed != len(results):
        sys.exit(1)


if __name__ == "__main__":
    run_tests()
