#!/usr/bin/env python3
"""Unit tests for scripts/select_best_model.py (Gemini >= 4 Neon floor, quota-efficient Neon default)."""
from __future__ import annotations

import isolated_home  # noqa: F401  (must stay first)
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SELECTOR = ROOT / "scripts" / "select_best_model.py"


def run_selector(models: list[str], allow_empty: bool = False, profile: str = "neon") -> tuple[int, dict]:
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as fh:
        json.dump(models, fh)
        fpath = fh.name
    try:
        cmd = [sys.executable, str(SELECTOR), "--catalog-json", fpath, "--profile", profile]
        if allow_empty:
            cmd.append("--allow-empty")
        res = subprocess.run(cmd, capture_output=True, text=True)
        return res.returncode, json.loads(res.stdout)
    finally:
        Path(fpath).unlink(missing_ok=True)


def run_tests() -> None:
    results: list[tuple[str, bool, str]] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        results.append((name, cond, detail))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))

    # 1. Selects gemini-4-neon over weaker hydrogen / flash / 3.1-pro
    rc, out = run_selector([
        "google/gemini-2.5-flash",
        "google/gemini-3.1-pro-preview",
        "google/gemini-4-hydrogen",
        "google/gemini-4-neon",
    ])
    check("MS-1 精准选中 gemini-4-neon 拒绝低档模型", rc == 0 and out["selected"] == "google/gemini-4-neon", str(out))

    # 2. Default neon profile prefers gemini-4-neon-high over heavy carbon & xhigh to save quota
    rc, out = run_selector([
        "gemini-4-hydrogen-high",
        "gemini-4-neon-low",
        "gemini-4-neon-medium",
        "gemini-4-neon-high",
        "gemini-4-neon-xhigh",
        "gemini-4-carbon-high",
    ])
    check("MS-2 默认档优先 gemini-4-neon-high 省额度且不选 carbon", rc == 0 and out["selected"] == "gemini-4-neon-high", str(out))

    # 3. Optional max profile selects carbon-high when explicitly requested
    rc, out = run_selector([
        "gemini-4-neon-high",
        "gemini-4-carbon-high",
    ], profile="max")
    check("MS-3 max 档位按需支持切回 carbon", rc == 0 and out["selected"] == "gemini-4-carbon-high", str(out))

    # 4. Auto-upgrades to future generation gemini-5-neon over gemini-4-carbon
    rc, out = run_selector([
        "google/gemini-4-neon",
        "google/gemini-4-carbon",
        "google/gemini-5-neon-preview",
    ])
    check("MS-4 新一代发布时自动升级至 gemini-5", rc == 0 and out["selected"] == "google/gemini-5-neon-preview", str(out))

    # 5. Prefers stable release over preview at identical gen+tier
    rc, out = run_selector([
        "google/gemini-4-neon-preview",
        "google/gemini-4-neon",
    ])
    check("MS-5 同代同档优先正式版而非预览版", rc == 0 and out["selected"] == "google/gemini-4-neon", str(out))

    # 6. Hard-blocks when only weak models exist (refuses downgrade)
    rc, out = run_selector([
        "google/gemini-3.1-pro",
        "google/gemini-4-hydrogen",
        "google/gemini-4-flash",
    ])
    check("MS-6 低于 gemini-4-neon 硬拦截拒绝降级", rc == 1 and out["selected"] is None, str(out))

    # 7. Ignores non-text utility & orchestrator models
    rc, out = run_selector([
        "google/gemini-5-embedding",
        "google/gemini-5-tts-carbon",
        "gemini-pro-orchestrator-neon",
        "google/gemini-4-neon",
    ])
    check("MS-7 自动过滤非对话与编排模型", rc == 0 and out["selected"] == "google/gemini-4-neon", str(out))

    # 8. Empty catalog with --allow-empty exits 0 gracefully before first OAuth login
    rc, out = run_selector([], allow_empty=True)
    check("MS-8 未登录空目录安全跳过不崩流水线", rc == 0 and out["selected"] is None, str(out))

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\nMODEL_SELECTOR SUMMARY: {passed}/{len(results)} tests passed")
    if passed != len(results):
        sys.exit(1)


if __name__ == "__main__":
    run_tests()
