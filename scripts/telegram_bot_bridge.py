#!/usr/bin/env python3
"""Vendor-neutral Telegram bot bridge entrypoint for LegalAdvisorAssistant.

Wraps `telegram_agy_bridge` with runner-agnostic CLI flags (`--runner`, `--profile-dir`)
while keeping `scripts/telegram_agy_bridge.py` 100% intact for backwards compatibility.

Examples:
  python3 scripts/telegram_bot_bridge.py --runner claude --workspace ~/legal-advisor
  python3 scripts/telegram_bot_bridge.py --runner codex --model o4-mini
  python3 scripts/telegram_bot_bridge.py --runner openai_compat --profile-dir ~/.config/legal-advisor/custom
"""
from __future__ import annotations

import os
import sys


def _extract_wrapper_flags(argv: list[str]) -> tuple[str, str, list[str]]:
    runner = ""
    profile_dir = ""
    passthrough: list[str] = []
    idx = 0
    while idx < len(argv):
        tok = argv[idx]
        if tok == "--runner" and idx + 1 < len(argv):
            runner = argv[idx + 1].strip()
            idx += 2
            continue
        if tok.startswith("--runner="):
            runner = tok.split("=", 1)[1].strip()
            idx += 1
            continue
        if tok == "--profile-dir" and idx + 1 < len(argv):
            profile_dir = argv[idx + 1].strip()
            idx += 2
            continue
        if tok.startswith("--profile-dir="):
            profile_dir = tok.split("=", 1)[1].strip()
            idx += 1
            continue
        passthrough.append(tok)
        idx += 1
    return runner, profile_dir, passthrough


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    runner, profile_dir, passthrough = _extract_wrapper_flags(raw_argv)
    if runner:
        os.environ["ADVISOR_AGENT_RUNNER"] = runner
    if profile_dir:
        os.environ["LEGAL_ADVISOR_PROFILE_DIR"] = profile_dir

    import telegram_agy_bridge as bridge

    prev_argv = sys.argv
    try:
        sys.argv = [prev_argv[0], *passthrough]
        bridge.main()
        return 0
    finally:
        sys.argv = prev_argv


if __name__ == "__main__":
    sys.exit(main())
