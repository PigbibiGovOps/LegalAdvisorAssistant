#!/usr/bin/env python3
"""Vendor-neutral Telegram bot bridge entrypoint for LegalAdvisorAssistant.

Wraps `telegram_agy_bridge` with runner-agnostic CLI flags (`--runner`, `--profile-dir`,
`--model`, `--workspace`, `--mode`) while keeping `scripts/telegram_agy_bridge.py` 100%
intact for backwards compatibility.

Examples:
  python3 scripts/telegram_bot_bridge.py --runner claude --workspace ~/legal-advisor
  python3 scripts/telegram_bot_bridge.py --runner codex --model o4-mini
  python3 scripts/telegram_bot_bridge.py --runner openai_compat --profile-dir ~/.config/legal-advisor/custom
"""
from __future__ import annotations

import os
import sys

_VALUE_FLAGS = ("--runner", "--profile-dir", "--model", "--workspace", "--mode")
_USAGE = (
    "Usage: telegram_bot_bridge.py [--runner TYPE] [--profile-dir DIR] "
    "[--model MODEL] [--workspace DIR] [--mode MODE]"
)


def _extract_wrapper_flags(argv: list[str]) -> tuple[dict[str, str], list[str]]:
    values: dict[str, str] = {
        "runner": "",
        "profile_dir": "",
        "model": "",
        "workspace": "",
        "mode": "",
    }
    passthrough: list[str] = []
    idx = 0
    while idx < len(argv):
        tok = argv[idx]
        matched = False
        for flag in _VALUE_FLAGS:
            key = flag.lstrip("-").replace("-", "_")
            if tok == flag and idx + 1 < len(argv):
                values[key] = argv[idx + 1].strip()
                idx += 2
                matched = True
                break
            if tok.startswith(flag + "="):
                values[key] = tok.split("=", 1)[1].strip()
                idx += 1
                matched = True
                break
        if matched:
            continue
        passthrough.append(tok)
        idx += 1
    return values, passthrough


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if any(tok in {"-h", "--help"} for tok in raw_argv):
        print(_USAGE)
        return 0

    flags, passthrough = _extract_wrapper_flags(raw_argv)
    if flags["runner"]:
        os.environ["ADVISOR_AGENT_RUNNER"] = flags["runner"]
    if flags["profile_dir"]:
        os.environ["LEGAL_ADVISOR_PROFILE_DIR"] = flags["profile_dir"]
    if flags["model"]:
        os.environ["ADVISOR_MODEL"] = flags["model"]
    if flags["workspace"]:
        os.environ["ADVISOR_WORKSPACE"] = flags["workspace"]
    if flags["mode"]:
        os.environ["ADVISOR_MODE"] = flags["mode"]
        os.environ["ADVISOR_AGY_MODE"] = flags["mode"]

    import telegram_agy_bridge as bridge

    prev_argv = sys.argv
    try:
        sys.argv = [prev_argv[0], *passthrough]
        rc = bridge.main()
        return int(rc) if isinstance(rc, int) else 0
    finally:
        sys.argv = prev_argv


if __name__ == "__main__":
    sys.exit(main())
