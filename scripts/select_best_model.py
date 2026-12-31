#!/usr/bin/env python3
"""Enforce minimum Gemini 4 Neon floor and select optimal Gemini model for Pro quota efficiency.

Rules:
  - Minimum allowed generation: Gemini >= 4
  - Forbidden weak/utility tiers: hydrogen, flash, lite, nano, mini, embedding, imagen, veo, tts, live
  - Default profile ('neon'): prefers `neon` over heavy `carbon` to preserve 5-hour Pro quota,
    and prefers `high` effort over `xhigh`/`medium`/`low` (selects `gemini-4-neon-high` today,
    and auto-upgrades to `gemini-5-neon-high` when Gemini 5 releases).
  - Optional profile ('max'): prefers `carbon > ultra > pro > neon` and `xhigh > high > medium > low`.
  - Never silently downgrades below Gemini 4 Neon; exits non-zero if no qualifying model is available.
"""
from __future__ import annotations

from agent_launcher import capture
import argparse
import json
import re
import subprocess
import sys

BLOCKED_KEYWORDS = (
    "hydrogen",
    "flash",
    "lite",
    "nano",
    "mini",
    "embed",
    "imagen",
    "veo",
    "tts",
    "aqa",
    "bisheng",
    "robotics",
    "gemma",
    "orchestrator",
)

TIER_SCORES_BY_PROFILE = {
    "neon": {
        "neon": 40,
        "pro": 30,
        "ultra": 25,
        "carbon": 20,
    },
    "max": {
        "carbon": 40,
        "ultra": 35,
        "pro": 30,
        "neon": 20,
    },
}

EFFORT_SCORES_BY_PROFILE = {
    "neon": {
        "high": 4,
        "medium": 3,
        "xhigh": 2,
        "low": 1,
    },
    "max": {
        "xhigh": 4,
        "high": 3,
        "medium": 2,
        "low": 1,
    },
}


def score_model(model_id: str, profile: str = "neon") -> tuple[int, int, int, int, int, str] | None:
    low = model_id.lower().strip()
    if "gemini" not in low:
        return None
    if any(re.search(rf"(?:^|[-_ /]){bad}(?:$|[-_ /])", low) for bad in BLOCKED_KEYWORDS):
        return None

    m = re.search(r"gemini[-_ ]?(\d+)(?:\.(\d+))?", low)
    if not m:
        return None
    major = int(m.group(1))
    minor = int(m.group(2) or 0)
    if major < 4:
        return None

    tier_map = TIER_SCORES_BY_PROFILE.get(profile, TIER_SCORES_BY_PROFILE["neon"])
    effort_map = EFFORT_SCORES_BY_PROFILE.get(profile, EFFORT_SCORES_BY_PROFILE["neon"])

    tier_score = 0
    for tier, sc in tier_map.items():
        if re.search(rf"(?:^|[-_ /]){tier}(?:$|[-_ /])", low):
            tier_score = max(tier_score, sc)
    if tier_score == 0:
        return None

    effort_score = 3  # unspecified defaults near medium/high
    for eff, esc in effort_map.items():
        if re.search(rf"(?:^|[-_ /]){eff}(?:$|[-_ /])", low):
            effort_score = esc
            break

    stability = 0 if any(tag in low for tag in ("exp", "preview", "alpha", "beta")) else 1
    return (major, minor, tier_score, effort_score, stability, low)


def select_best(models: list[str], profile: str = "neon") -> str | None:
    ranked: list[tuple[tuple[int, int, int, int, int, str], str]] = []
    for mid in models:
        sc = score_model(mid, profile=profile)
        if sc is not None:
            ranked.append((sc, mid))
    if not ranked:
        return None
    ranked.sort(key=lambda item: item[0], reverse=True)
    return ranked[0][1]


def fetch_agy_models(agy_bin: str = "agy") -> list[str]:
    res = capture([agy_bin, "models"], capture_output=True, text=True, timeout=15)
    if res.returncode:
        return []
    found: list[str] = []
    for line in (res.stdout or "").splitlines():
        for tok in line.split():
            clean = tok.strip(",;()[]*`")
            if "gemini" in clean.lower():
                found.append(clean)
    return found


def main() -> int:
    ap = argparse.ArgumentParser(description="Select optimal Gemini model >= Gemini 4 Neon via official agy CLI")
    ap.add_argument("--catalog-json", default="", help="Optional JSON file containing list of model IDs (for testing)")
    ap.add_argument("--agy-bin", default="agy", help="Path to official agy CLI binary")
    ap.add_argument("--profile", choices=["neon", "max"], default="neon", help="Model selection profile (default: neon for quota efficiency)")
    ap.add_argument("--env-file", default="", help="Optional bot.env file to persist ADVISOR_MODEL=<selected>")
    ap.add_argument("--allow-empty", action="store_true", help="Exit 0 with status note if agy is not logged in yet")
    args = ap.parse_args()

    if args.catalog_json:
        models = json.loads(open(args.catalog_json, encoding="utf-8").read())
    else:
        models = fetch_agy_models(args.agy_bin)

    if not models:
        msg = {"ok": False, "selected": None, "reason": "no_models_in_catalog (login official agy CLI first)"}
        print(json.dumps(msg, ensure_ascii=False))
        return 0 if args.allow_empty else 2

    best = select_best(models, profile=args.profile)
    if not best:
        msg = {
            "ok": False,
            "selected": None,
            "reason": "no_model_meets_floor (>= gemini-4-neon required; refused downgrade)",
            "candidates_count": len(models),
        }
        print(json.dumps(msg, ensure_ascii=False))
        return 1

    applied = False
    if args.env_file:
        from pathlib import Path
        from io_utils import atomic_write_text, file_lock

        ep = Path(args.env_file).expanduser()
        ep.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(ep):
            lines = ep.read_text(encoding="utf-8").splitlines() if ep.exists() else []
            lines = [ln for ln in lines if not ln.startswith("ADVISOR_MODEL=")]
            lines.append(f"ADVISOR_MODEL={best}")
            atomic_write_text(ep, "\n".join(lines) + "\n", mode=0o600)
        applied = True

    print(json.dumps({"ok": True, "selected": best, "profile": args.profile, "applied": applied, "floor": ">= gemini-4-neon"}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
