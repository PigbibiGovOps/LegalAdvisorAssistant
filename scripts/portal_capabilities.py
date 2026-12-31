#!/usr/bin/env python3
"""Declarative platform action matrix (12309 / petitions / court online).

Every site action the advisor may run is declared here with a risk tier and a spec template.
`auto_forbidden` actions (payment, withdrawal) are hard-blocked from automation regardless of
operator intent, keeping legal dispositions and money with the owner.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "config" / "portal_capabilities.json"


class CapabilityError(RuntimeError):
    """Raised when an action is unknown or forbidden for automation."""


def load(path: Path | str | None = None) -> dict[str, Any]:
    data = json.loads(Path(path or DEFAULT_PATH).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("actions"), dict):
        raise CapabilityError("portal_capabilities.json 结构非法")
    return data


def get_action(channel: str, action: str, *, path: Path | str | None = None) -> dict[str, Any]:
    cfg = load(path)
    entry = (cfg["actions"].get(channel) or {}).get(action)
    if not isinstance(entry, dict):
        raise CapabilityError(f"未登记的动作：{channel}/{action}")
    return entry


def assert_allowed(channel: str, action: str, *, path: Path | str | None = None) -> dict[str, Any]:
    entry = get_action(channel, action, path=path)
    if entry.get("auto_forbidden"):
        raise CapabilityError(f"{channel}/{action} 禁止自动化：{entry.get('reason') or '不可逆或资金动作'}")
    return entry


def list_channel(channel: str, *, path: Path | str | None = None) -> dict[str, Any]:
    cfg = load(path)
    return cfg["actions"].get(channel) or {}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="List declared platform actions and risk tiers")
    ap.add_argument("--channel", choices=["12309", "petition", "court_online"], required=True)
    args = ap.parse_args(argv)
    print(json.dumps(list_channel(args.channel), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
