#!/usr/bin/env python3
"""Deterministic Legal Advisor Bot, Auth & Dropbox Sync Watchdog.

Silent when healthy. On failure:
  1. For a failed bot probe, attempts one self-heal (`systemctl --user restart legal-advisor-bot.service`) unless --dry-run.
  2. Re-probes bot heartbeat, systemd service, optional agy auth, and channel sessions. Checks sync freshness separately.
  3. Sends a deduplicated Telegram alert ONLY if still unhealthy.
"""
from __future__ import annotations

import host_health
from legal_deadlines import TZ
import argparse
import datetime as dt
import json
import os
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
import io_utils  # noqa: E402
import followup_store
import state_backup


def probe_tcp(host: str, port: int, timeout: float = 3.0) -> tuple[bool, str]:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, f"tcp://{host}:{port} reachable"
    except OSError as exc:
        return False, f"tcp://{host}:{port} unreachable ({exc})"


def probe_systemd(service: str) -> tuple[bool, str]:
    try:
        res = subprocess.run(
            ["systemctl", "--user", "is-active", service],
            capture_output=True,
            text=True,
            timeout=10,
        )
        state = (res.stdout or res.stderr).strip()
        return res.returncode == 0 and state == "active", f"{service}={state}"
    except FileNotFoundError:
        return True, "systemctl unavailable (skipped)"
    except Exception as exc:
        return False, f"systemctl error ({exc})"


def probe_failed_oneshot_units(units: list[str]) -> tuple[bool, str]:
    """Detect user systemd oneshot units (e.g. deadline-watch, evening dispatch) stuck in failed state."""
    clean = [u.strip() for u in units if u and u.strip()]
    if not clean:
        return True, "oneshot units check skipped"
    failed: list[str] = []
    running = []
    for unit in clean:
        try:
            res = subprocess.run(
                ["systemctl", "--user", "is-failed", unit],
                capture_output=True,
                text=True,
                timeout=10,
            )
            state = (res.stdout or res.stderr).strip().lower()
            if state == "failed":
                failed.append(f"{unit}=failed")
            elif state in {"activating", "reloading", "deactivating"}:
                running.append(f"{unit}=running")
            elif state not in {"inactive", "active"}:
                failed.append(f"{unit}=probe_error")
        except FileNotFoundError:
            return False, "systemctl unavailable"
        except Exception as exc:
            failed.append(f"{unit}=probe_error({type(exc).__name__})")
    if failed:
        return False, "oneshot units failed: " + ", ".join(failed + running)
    return True, f"oneshot units ok ({len(clean)} tracked) " + ", ".join(running)


def probe_dropbox_freshness(marker_file: Path | None, max_age_min: int, label: str = "dropbox sync") -> tuple[bool, str]:
    if marker_file is None:
        return True, f"{label} check skipped"
    try:
        stamp = marker_file.stat().st_mtime
    except OSError:
        return False, f"{label} marker missing or unreadable"
    age_min = (time.time() - stamp) / 60.0
    if age_min < 0:
        return False, f"{label} future timestamp"
    if age_min > max_age_min:
        return False, f"{label} stale ({age_min:.0f}m > {max_age_min}m)"
    return True, f"{label} fresh ({age_min:.1f}m ago)"


def probe_bridge_in_flight(
    bridge_state_file: Path | None,
    max_age_min: int = 20,
) -> tuple[bool, str]:
    """Detect a stuck in-flight Telegram batch left unprocessed in bridge_state.json."""
    if bridge_state_file is None or not bridge_state_file.exists():
        return True, "bridge in-flight check skipped"
    try:
        data = json.loads(bridge_state_file.read_text(encoding="utf-8"))
    except Exception as exc:
        return False, f"bridge state unreadable ({type(exc).__name__})"
    batch = data.get("in_flight_batch")
    if not isinstance(batch, list) or not batch:
        return True, "bridge in-flight idle"
    started_at = data.get("in_flight_started_at")
    try:
        ref_ts = float(started_at) if started_at else bridge_state_file.stat().st_mtime
    except (TypeError, ValueError, OSError):
        ref_ts = bridge_state_file.stat().st_mtime
    age_min = max(0.0, (time.time() - ref_ts) / 60.0)
    if age_min > max_age_min:
        return False, f"bridge in-flight batch stuck ({len(batch)} msg, {age_min:.0f}m > {max_age_min}m)"
    return True, f"bridge in-flight active ({len(batch)} msg, {age_min:.1f}m)"


def probe_session_states(session_dir: Path | None) -> tuple[bool, str]:
    """Check cached channel session metadata files written by session_manager.py."""
    if session_dir is None or not session_dir.is_dir():
        return True, "channel sessions skipped"
    flagged: list[str] = []
    checked = 0
    for fp in sorted(session_dir.glob("*.session.json")):
        checked += 1
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            flagged.append(f"{fp.stem}=corrupt")
            continue
        status = str(data.get("status") or "UNKNOWN")
        if status in {"AUTH_REQUIRED", "AUTH_EXPIRED"}:
            flagged.append(f"{data.get('channel') or fp.stem}={status}")
    if flagged:
        return False, "channel sessions need auth: " + ", ".join(flagged)
    return True, f"channel sessions ok ({checked} tracked)"


def attempt_self_heal(service: str, dry_run: bool) -> str:
    if dry_run:
        return "dry-run: skipped restart"
    try:
        res = subprocess.run(
            ["systemctl", "--user", "restart", service],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if res.returncode == 0:
            time.sleep(2)
            return f"restarted {service}"
        return f"restart failed ({res.returncode}): {(res.stderr or res.stdout).strip()}"
    except Exception as exc:
        return f"restart exception: {exc}"


def send_telegram(token: str, chat_id: str, text: str, dry_run: bool) -> bool:
    if dry_run:
        print(f"[DRY-RUN TELEGRAM] {text}")
        return True
    if not token or not chat_id:
        print("[WATCHDOG] Telegram credentials not set; printing alert only:\n" + text)
        return False
    import chat_activity
    chat_activity.wait()
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=data, method="POST")
            with urllib.request.urlopen(req, timeout=10) as resp:
                return 200 <= resp.status < 300
        except Exception as exc:
            if attempt < 2:
                time.sleep(1.0 * (attempt + 1))
                continue
            print(f"[WATCHDOG] Telegram alert send failed after retries: {type(exc).__name__}: {exc}", file=sys.stderr)
            return False
    return False


def ping_deadman_switch(url: str, token: str, detail: str, dry_run: bool) -> tuple[bool, str]:
    """Push a best-effort liveness heartbeat to an external dead-man's switch (e.g. Cloudflare Worker)."""
    target = (url or "").strip()
    if not target:
        return True, "disabled"
    if dry_run:
        return True, "dry-run"
    payload = json.dumps({"status": "ok", "detail": detail[:300], "ts": int(time.time())}).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "legal-advisor-watchdog"}
    if token.strip():
        headers["Authorization"] = f"Bearer {token.strip()}"
    req = urllib.request.Request(target, data=payload, headers=headers, method="POST")
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                return 200 <= resp.status < 300, f"http_{resp.status}"
        except Exception as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(0.8 * (attempt + 1))
                continue
    return False, f"error:{type(last_exc).__name__ if last_exc else 'unknown'}"


def load_state(state_file: Path) -> dict:
    if state_file.exists():
        try:
            return json.loads(state_file.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"status": "healthy", "last_alert_ts": 0, "consecutive_failures": 0}


def save_state(state_file: Path, state: dict) -> None:
    with io_utils.file_lock(state_file):
        io_utils.atomic_write_json(state_file, state, mode=0o600)


def check_followups(detail, now):
    """Include overdue reminders in alerts without restarting a healthy bot."""
    try:
        data = followup_store.read()
        records = data["items"]
    except (OSError, ValueError, TypeError, OverflowError):
        return False, f"{detail}；无法读取跟进记录，请检查文件。"
    if any(r.get("source") != "bot" and r["kind"] == "remind" and r["status"] == "active" and r["next_at"] < now - 900
           for r in records):
        return False, f"{detail}；有提醒已迟发超过 15 分钟。"
    if data["enabled"] and any(overdue_work(r, now) for r in records):
        return False, f"{detail}；有跟进到了时间却还没开始，请看一下。"
    return True, detail


def overdue_work(r, now):
    # Work runs by day only and may wait for a model quota, so four working hours must have passed.
    daytime = followup_store.work_hours(now) and followup_store.work_hours(now - 4 * 3600)
    return (daytime and r["kind"] == "work" and r.get("source") != "bot" and r["status"] == "active"
            and r["lease_until"] <= now and followup_store.start_time(r) + 4 * 3600 <= now)


def check_data_files(detail, now, dropbox_marker, dropbox_max_age_min, notify, dry_run):
    if not dry_run:
        try:
            state_backup.check_age(notify, now)
        except (OSError, ValueError):
            print("[WATCHDOG] Unable to check backup age", file=sys.stderr)
    ok, detail = check_followups(detail, now)
    if dropbox_marker is not None:
        sync_ok, sync_detail = probe_dropbox_freshness(dropbox_marker, dropbox_max_age_min)
        ok = ok and sync_ok
        detail = f"{detail}; {sync_detail}"
    return ok, detail


def _run_id(unit):
    try:
        result = subprocess.run(["systemctl", "--user", "show", "--property=ExecMainStartTimestampMonotonic",
                                 "--value", unit], capture_output=True, text=True, timeout=10)
        value = result.stdout.strip()
        return value if result.returncode == 0 and value.isdigit() and value != "0" else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _retry(unit):
    try:
        proc = subprocess.run(["systemctl", "--user", "start", "--no-block", unit],
                              capture_output=True, text=True, timeout=10)
        return "queued" if not proc.returncode else f"start failed ({proc.returncode})"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return type(exc).__name__


def _failed_again(item, stamp, now):
    """A second failed run, or a retry that never became a run."""
    if stamp and item["stamp"] and stamp != item["stamp"]:
        return True
    return item.get("retry", "queued") != "queued" or now - item["since"] >= 3600


def _oneshots(units, probe, state, now, dry_run):
    ok, detail = probe() if probe else probe_failed_oneshot_units(units)
    prior = state.get("oneshots", {})
    pending, broken = {}, {}
    if not ok and ("probe_error" in detail or "=failed" not in detail):
        broken["probe"] = now
    for unit in units:
        if f"{unit}=failed" not in detail:
            if f"{unit}=" in detail and unit in prior:
                pending[unit] = prior[unit]
            continue
        stamp = _run_id(unit)
        item = prior.get(unit)
        if not item:
            item = dict(since=now, stamp=stamp)
            if not dry_run:
                item["retry"] = _retry(unit)
                detail += f"; {unit} retry: {item['retry']}"
        elif _failed_again(item, stamp, now):
            broken[unit] = item["since"]
        pending[unit] = item
    state["oneshots"] = pending
    return broken, detail


def _message(key, since, told=()):
    notice = host_health.file_notice(key, told)
    if notice:
        return notice
    when = dt.datetime.fromtimestamp(since, TZ).strftime("%m月%d日%H点%M分")
    words = {
        **host_health.WORDS,
        "bot": "我一直没能正常回复消息，请检查家里电脑的电源和网络",
        "sync": "案件文件一直没能同步，请检查云盘连接",
        "reminders": "有提醒没能按时送到，请先核对近期要办的事",
        "records": "我一直没能读取跟进记录，请先核对近期要办的事",
        "deadline-watch.service": "我一直没能核对案件进度，请先查看近期的办理期限",
        "sms-daily-advisor.service": "我一直没能整理短信，请先看看有没有重要通知",
    }
    return f"从{when}起，" + words.get(key, "有定时任务没能完成，我会在下次运行时再试") + "。"


def _settled(key, item, oneshot, now, cooldown):
    if "sent" not in item:
        return False
    if key in host_health.LISTS:
        return not host_health.unseen(key, item.get("told", []))
    return oneshot or key in host_health.ONCE or now - item["sent"] < cooldown


def _alerts(state, issues, notify, now, cooldown, dry_run):
    prior = state.get("issues", {})
    active = {key: prior.get(key, dict(since=since)) for key, since in issues.items()}
    state["issues"] = active
    event = "recovered" if prior else "healthy_silent"
    for key, item in active.items():
        oneshot = key in state.get("oneshots", {})
        if key not in prior and not oneshot:
            event = "waiting_for_recheck"
            continue
        if _settled(key, item, oneshot, now, cooldown):
            event = "alert_suppressed_oneshot_dedup" if oneshot else "alert_suppressed_cooldown"
            continue
        if not dry_run and notify(_message(key, item["since"], item.get("told", []))):
            item["sent"] = now
            if key in host_health.LISTS:
                item["told"] = host_health.named(key)
            return "alert_sent"
        return "alert_pending"
    return event


def _data_issues(detail: str) -> list[str]:
    found: list[str] = []
    if "无法读取跟进记录" in detail:
        found.append("records")
    if "提醒已迟发" in detail or "跟进到了时间" in detail:
        found.append("reminders")
    if any(
        tok in detail
        for tok in ("dropbox sync marker missing", "dropbox sync future timestamp", "dropbox sync stale")
    ):
        found.append("sync")
    return found or ["sync"]


def _data_issue(detail):
    return _data_issues(detail)[0]


def run_watchdog(
    host: str,
    port: int,
    service: str,
    state_file: Path,
    cooldown_sec: int,
    dry_run: bool,
    skip_systemd: bool,
    dropbox_marker: Path | None,
    dropbox_max_age_min: int,
    tg_token: str,
    tg_chat_id: str,
    probe_fn=None,
    heal_fn=None,
    notify_fn=None,
    deadman_fn=None,
    oneshot_units: list[str] | None = None,
    oneshot_probe_fn=None,
    check_host=False, agy_bin="", bridge_state=None,
) -> tuple[int, dict]:
    _probe = probe_fn or (lambda: _default_probe(host, port, service, skip_systemd))
    _heal = heal_fn or (lambda: attempt_self_heal(service, dry_run))
    _notify = notify_fn or (lambda msg: send_telegram(tg_token, tg_chat_id, msg, dry_run))

    state = load_state(state_file)
    now = int(time.time())
    ok, detail = _probe()
    heal_note = ""
    issues = {}

    if not ok and not skip_systemd:
        heal_note = _heal()
        ok_after, detail_after = _probe()
        if ok_after:
            ok = True
            detail = f"self-healed ({heal_note}); {detail_after}"
        else:
            detail = f"{detail}; after restart: {detail_after}"

    bot_ok = ok
    data_ok, detail = check_data_files(detail, now, dropbox_marker, dropbox_max_age_min, _notify, dry_run)
    if not bot_ok:
        issues["bot"] = now
    if not data_ok:
        for dkey in _data_issues(detail):
            issues[dkey] = now
    issues.update(host_health.issues(now, check_host, agy_bin, bridge_state, _notify, dry_run))
    if oneshot_units and not skip_systemd:
        broken, note = _oneshots(oneshot_units, oneshot_probe_fn, state, now, dry_run)
        issues.update(broken)
        detail += "; " + note
    event = _alerts(state, issues, _notify, now, cooldown_sec, dry_run)
    if not issues and heal_note:
        event = "self_healed"
    state["status"] = "unhealthy" if issues else "healthy"
    if not dry_run:
        save_state(state_file, state)
    report = dict(ok=not issues, event=event, detail=detail, heal=heal_note, notified=event == "alert_sent")
    if bot_ok and deadman_fn is not None:
        dm_ok, dm_note = deadman_fn(detail)
        report["deadman_ping"] = {"ok": bool(dm_ok), "note": str(dm_note)}
    return int(bool(issues)), report


def _default_probe(
    host: str,
    port: int,
    service: str,
    skip_systemd: bool,
    heartbeat_file: Path | None = None,
    heartbeat_max_age_min: int = 5,
    session_dir: Path | None = None,
    fail_on_session_auth: bool = False,
    bridge_state_file: Path | None = None,
    in_flight_max_age_min: int = 20,
) -> tuple[bool, str]:
    checks: list[tuple[bool, str]] = []
    if heartbeat_file is not None:
        checks.append(probe_dropbox_freshness(heartbeat_file, heartbeat_max_age_min, label="bot heartbeat"))
    elif port > 0:
        checks.append(probe_tcp(host, port))
    if not skip_systemd:
        checks.append(probe_systemd(service))
    if bridge_state_file is not None:
        checks.append(probe_bridge_in_flight(bridge_state_file, in_flight_max_age_min))
    notes = [c[1] for c in checks]
    if session_dir is not None:
        sess_ok, sess_msg = probe_session_states(session_dir)
        notes.append(sess_msg)
        if fail_on_session_auth:
            checks.append((sess_ok, sess_msg))
    ok = all(c[0] for c in checks)
    return ok, "; ".join(notes)


def main() -> int:
    unfinished = Path.home() / ".config/legal-advisor/deployment/unfinished.json"
    if unfinished.exists():
        try:
            if time.time() - unfinished.stat().st_mtime < 6 * 3600:
                return 0
        except OSError:
            pass
    ap = argparse.ArgumentParser(description="Legal Advisor Bot, Auth & Dropbox Sync Watchdog")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--service", default="legal-advisor-bot.service")
    ap.add_argument("--state-file", default=str(Path.home() / ".config/legal-advisor/watchdog_state.json"))
    ap.add_argument("--heartbeat-file", default="", help="Optional bot heartbeat timestamp file")
    ap.add_argument("--heartbeat-max-age-min", type=int, default=5)
    ap.add_argument("--bridge-state-file", default="", help="Optional bridge_state.json path to detect stuck in-flight batches")
    ap.add_argument("--in-flight-max-age-min", type=int, default=50)
    ap.add_argument("--cooldown-sec", type=int, default=3600, help="Suppress duplicate alerts within N seconds")
    ap.add_argument("--skip-systemd", action="store_true", help="Remote probe mode (skip local systemctl)")
    ap.add_argument("--dropbox-marker", default="", help="Optional path to Dropbox sync timestamp marker file")
    ap.add_argument("--dropbox-max-age-min", type=int, default=90)
    ap.add_argument("--check-agy-auth", action="store_true", help="Also verify official agy CLI login readiness")
    ap.add_argument("--check-runner-health", action="store_true", help="Also verify configured pluggable agent runner health")
    ap.add_argument("--check-host", action="store_true")
    ap.add_argument("--agy-bin", default=os.getenv("AGY_BIN") or str(Path.home() / ".local/bin/agy"))
    ap.add_argument("--session-dir", default="", help="Optional directory containing *.session.json channel states")
    ap.add_argument("--fail-on-session-auth", action="store_true", help="Treat external portal AUTH_REQUIRED as watchdog failure")
    ap.add_argument(
        "--watch-oneshot-units",
        default="",
        help="Optional comma-separated user systemd oneshot services to alert if failed (never restarts bot)",
    )
    ap.add_argument("--deadman-url", default=os.environ.get("WATCHDOG_DEADMAN_URL", ""), help="Optional external dead-man switch ping URL")
    ap.add_argument("--deadman-token", default=os.environ.get("WATCHDOG_DEADMAN_TOKEN", ""), help="Optional Bearer token for dead-man switch")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    hb = Path(args.heartbeat_file) if args.heartbeat_file else None
    bsf = Path(args.bridge_state_file) if args.bridge_state_file else None
    dbm = Path(args.dropbox_marker) if args.dropbox_marker else None
    sdir = Path(args.session_dir) if args.session_dir else None
    oneshot_units = [u.strip() for u in args.watch_oneshot_units.split(",") if u.strip()]
    agy_probe = args.agy_bin if args.check_agy_auth else ""
    deadman_fn = (
        (lambda d: ping_deadman_switch(args.deadman_url, args.deadman_token, d, args.dry_run))
        if args.deadman_url.strip()
        else None
    )
    rc, report = run_watchdog(
        host=args.host,
        port=args.port,
        service=args.service,
        state_file=Path(args.state_file),
        cooldown_sec=args.cooldown_sec,
        dry_run=args.dry_run,
        skip_systemd=args.skip_systemd,
        dropbox_marker=dbm,
        dropbox_max_age_min=args.dropbox_max_age_min,
        tg_token=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        tg_chat_id=os.environ.get("TELEGRAM_CHAT_ID", ""),
        probe_fn=lambda: _default_probe(
            args.host,
            args.port,
            args.service,
            args.skip_systemd,
            hb,
            args.heartbeat_max_age_min,
            sdir,
            args.fail_on_session_auth,
            bsf,
            args.in_flight_max_age_min,
        ),
        deadman_fn=deadman_fn,
        oneshot_units=oneshot_units, check_host=args.check_host, agy_bin=agy_probe, bridge_state=bsf,
    )
    if args.check_runner_health:
        rh = host_health.runner_health()
        report["runner_health"] = rh
        if not rh.get("ok"):
            rc = 1
    print(json.dumps(report, ensure_ascii=False))
    return rc


if __name__ == "__main__":
    sys.exit(main())
