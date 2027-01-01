#!/usr/bin/env python3
"""Offline unit tests for guarded deployment, rollout limits and recovery."""
from __future__ import annotations

import isolated_home  # noqa: F401  (must stay first)
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import deployment_checks  # noqa: E402


def run_tests() -> None:
    results: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        results.append((name, bool(ok), detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))

    deployment_checks.run(check)
    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\nDEPLOYMENT SUMMARY: {passed}/{len(results)} tests passed")
    if passed != len(results):
        sys.exit(1)


if __name__ == "__main__":
    run_tests()
