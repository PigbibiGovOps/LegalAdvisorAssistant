"""Check the deployed browser guard and its live DOM decisions."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path


def check_deployed_guard(root, check):
    guard = root / "scripts" / "browser_submit_guard.js"
    guard_text = guard.read_text(encoding="utf-8") if guard.is_file() else ""
    deploy = (root / "scripts" / "deploy_workspace.sh").read_text(encoding="utf-8")
    check(
        "GOV-2 浏览器最终提交防护脚本存在且随运行时部署",
        "提交" in guard_text
        and "发送" in guard_text
        and "__DSH_SUBMIT_BLOCKED__" in guard_text
        and "browser_submit_guard.js" in deploy,
        "",
    )

    check(
        "G3 generic browser guard covers custom clicks, Enter and native form methods",
        all(fragment in guard_text for fragment in (
            "composedPath()", '"keydown"', '"submit", "requestSubmit"', "HTMLFormElement.prototype",
            "loginOrSearch", "confirm.test", "event.preventDefault()",
        )) and "data-dsh-allow-submit" not in guard_text,
    )


def check_live_guard(gate, action, context_script, check):
    if shutil.which("node"):
        proc = subprocess.run(["node", str(Path(__file__).resolve().parent / "browser_submit_guard.cjs")],
                              input=context_script, text=True, capture_output=True)
        cases = json.loads(proc.stdout) if proc.returncode == 0 else []
        failures = [row["label"] for row in cases if row["blocked"] != (row["expected"] != "allow")
                    or gate.evaluate(action, target_el=row["context"])["decision"] != row["expected"]]
        check(f"R1–R5 live JS guard and DOM probe on {len(cases)} synthetic click paths, Enter and form methods",
              bool(cases) and not failures, str(failures) if cases else proc.stderr[-1000:])
