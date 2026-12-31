#!/usr/bin/env python3
"""Graceful drain helper run before restarting `legal-advisor-bot.service`.

Waits until the Telegram bridge has no in-flight message/commit batch, no active
SMS/captcha auth challenge, and no running `advisor_ops.py commit` subprocess,
preventing CI deployments from slicing through an active user submission.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


# Exceeds telegram_agy_bridge's default 2700s max turn timeout so live long turns are never cut short.
IN_FLIGHT_STALE_SECONDS = 3000.0


def _is_bot_service_active() -> bool:
    """Return False only when systemd explicitly reports legal-advisor-bot.service is stopped/failed."""
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "is-active", "legal-advisor-bot.service"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        state = (proc.stdout or "").strip().lower()
        if proc.returncode == 0 or state == "active":
            return True
        if state in {"inactive", "failed", "deactivating", "dead"} and not (proc.stderr or "").strip():
            # Verify the unit is actually installed on this host (not an absent CI unit)
            load = subprocess.run(
                ["systemctl", "--user", "show", "-p", "LoadState", "--value", "legal-advisor-bot.service"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if (load.stdout or "").strip().lower() == "loaded":
                return False
        return True
    except Exception:
        # On non-systemd hosts (e.g. macOS/CI runners), assume active so state file is respected
        return True


def _live_workers(stale_seconds, workers_file):
    if workers_file is None:
        from parallel_worker_pool import default_parallel_status_path
        workers_file = default_parallel_status_path()
    workers = _read_json(workers_file)
    updated = workers.get("updated_at")
    return (bool(workers.get("active")) and isinstance(updated, (int, float))
            and time.time() - updated <= stale_seconds)


def _busy_turn(state_file, stale_seconds, check_commit_proc, workers_file):
    st = _read_json(state_file)
    in_flight = st.get("in_flight_batch")
    if isinstance(in_flight, list) and in_flight:
        started_at = st.get("in_flight_started_at")
        is_stale = False
        if isinstance(started_at, (int, float)) and started_at > 0:
            is_stale = (time.time() - float(started_at)) > float(stale_seconds)
        if not is_stale and ((not check_commit_proc) or _is_bot_service_active()):
            return True, "in_flight_batch"

    if _live_workers(stale_seconds, workers_file) and (not check_commit_proc or _is_bot_service_active()):
        return True, "parallel_workers"
    return None


def is_bridge_busy(
    *,
    state_file: Path,
    challenge_file: Path,
    resume_file: Path | None = None,
    workers_file: Path | None = None,
    check_commit_proc: bool = True,
    stale_seconds: float = IN_FLIGHT_STALE_SECONDS,
) -> tuple[bool, str]:
    """Return `(busy, reason)` describing whether a restart would interrupt active work."""
    turn = _busy_turn(state_file, stale_seconds, check_commit_proc, workers_file)
    if turn:
        return turn

    chl = _read_json(challenge_file)
    if (
        chl.get("status") in {"POLLING_SMS", "WAITING_USER_CODE", "CODE_SUBMITTED"}
        and time.time() <= float(chl.get("expires_at", 0))
    ):
        return True, f"active_auth_challenge:{chl.get('channel', 'unknown')}"

    if resume_file is not None:
        rpath = resume_file
    elif os.environ.get("POST_LOGIN_RESUME_FILE", "").strip():
        rpath = Path(os.environ["POST_LOGIN_RESUME_FILE"].strip()).expanduser()
    else:
        rpath = state_file.parent / "post_login_resume.json"
    res_rec = _read_json(rpath)
    if (
        res_rec.get("status") == "WAITING_LOGIN"
        and time.time() <= float(res_rec.get("expires_at", 0))
    ):
        return True, f"waiting_login_resume:{res_rec.get('channel', 'unknown')}"

    if check_commit_proc:
        try:
            proc = subprocess.run(
                ["pgrep", "-f", "advisor_ops\\.py (commit|prefill-submit|prefill-submit-sms|prefill-takeover|web-agent|login|login-takeover|web-login)"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return True, "running_commit_subprocess"
        except Exception:
            pass

    return False, "idle"


def wait_until_idle(
    *,
    state_file: Path,
    challenge_file: Path,
    timeout_seconds: float = 180.0,
    poll_interval: float = 2.0,
    check_commit_proc: bool = True,
) -> bool:
    """Wait up to `timeout_seconds` for the bridge to become idle. Returns True if idle."""
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    announced = False
    while True:
        busy, reason = is_bridge_busy(
            state_file=state_file,
            challenge_file=challenge_file,
            check_commit_proc=check_commit_proc,
        )
        if not busy:
            if announced:
                print("[wait_bridge_idle] bridge is now idle; safe to restart.", flush=True)
            return True
        if time.monotonic() >= deadline:
            print(f"[wait_bridge_idle] drain timeout reached ({reason}); proceeding with restart.", flush=True)
            return False
        if not announced:
            print(f"[wait_bridge_idle] waiting for active work to finish ({reason})...", flush=True)
            announced = True
        time.sleep(poll_interval)


def main() -> int:
    ap = argparse.ArgumentParser(description="Wait for legal-advisor-bot.service to drain active turns/commits before restart")
    ap.add_argument("--timeout", type=float, default=180.0)
    ap.add_argument("--poll", type=float, default=2.0)
    ap.add_argument(
        "--state-file",
        default=os.environ.get("BRIDGE_STATE_FILE", str(Path.home() / ".config/legal-advisor/bridge_state.json")),
    )
    ap.add_argument(
        "--challenge-file",
        default=os.environ.get("AUTH_CHALLENGE_FILE", str(Path.home() / ".config/legal-advisor/auth_challenges/active.json")),
    )
    args = ap.parse_args()
    wait_until_idle(
        state_file=Path(args.state_file).expanduser(),
        challenge_file=Path(args.challenge_file).expanduser(),
        timeout_seconds=args.timeout,
        poll_interval=args.poll,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
