"""Notification state recovery, deferred cursor writes and manual triage commands."""
import json
import sys
import time
from pathlib import Path
from typing import Any

import case_event_bus as ceb
from petition_closures import migrate_unverified
import petition_window
import case_state as cs
import watch_progress as progress
from io_utils import atomic_write_json, file_lock


def read_cursor(path: Path) -> dict | None:
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                return loaded
        except Exception:
            pass
    return None


def _record_cursor(path, snapshot, pending):
    if pending is not None:
        pending[path] = snapshot
    else:
        with file_lock(path):
            atomic_write_json(path, snapshot, mode=0o600)


def load_notify_state(path: Path, *, dry_run: bool = False) -> dict[str, Any]:
    default: dict[str, Any] = {
        "deadlines": {},
        "dismissed_deadlines": [],
        "bounces": [],
        "replies": [],
        "leads": [],
        "petitions": [],
        "petition_weekly_digest": [],
        "auth_expired": {},
        "reauth_backoff": {},
        "court_intaked": [],
        "auto_planned_cases": {},
        "auto_blank_closure_done": [],
        "ingested_case_event_keys": [],
        "resolved_triage_keys": [],
        "petition_queue_auth_alert_date": "",
        "triage": [],
        "retry_case_events": [],
        "poll_failures": {},
        "configured_channels": [],
        "case_alert_times": {},
        "notify_state_recovered": False,
    }
    if path.is_file():
        with file_lock(path):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("Expected a notification state object")
            except (OSError, ValueError):
                default["notify_state_recovered"] = True
                if not dry_run:
                    backup = path.with_name(path.name + ".corrupt")
                    if backup.exists():
                        backup = path.with_name(f"{path.name}.{time.time_ns()}.corrupt")
                    path.rename(backup)
                    # Keep the recovery notice pending across previews, keepalives and failed sends.
                    atomic_write_json(path, default, mode=0o600)
            else:
                default.update(data)
                petition_window.prune(default)
                upgraded_keys = migrate_unverified(default["triage"] + default["retry_case_events"])
                if upgraded_keys and isinstance(default.get("matching_attempts"), dict):
                    for k in upgraded_keys:
                        default["matching_attempts"].pop(k, None)
                for bucket_key in ("triage", "retry_case_events"):
                    kept = []
                    for ev in default[bucket_key]:
                        raw_ev = str(ev.get("raw_summary") or ev.get("summary") or "") if isinstance(ev, dict) else ""
                        if isinstance(ev, dict) and (
                            progress.is_truncated_pushplus_sms(ev)
                            or (ev.get("source") == "sms" and progress.is_non_substantive_court_reminder(raw_ev))
                        ):
                            ek = str(ev.get("event_key") or "")
                            if ek:
                                if ek not in default["ingested_case_event_keys"]:
                                    default["ingested_case_event_keys"].append(ek)
                                if isinstance(default.get("matching_attempts"), dict):
                                    default["matching_attempts"].pop(ek, None)
                            continue
                        kept.append(ev)
                    default[bucket_key] = kept
                default["petition_weekly_digest"] = [r for r in default["petition_weekly_digest"]
                                                     if not progress.silent_digest(r)]
                dismissed = default["dismissed_deadlines"]
                old = [t for t in dismissed if t.startswith("*|")]
                if old:
                    default.setdefault("retired_wildcards", []).extend(old)
                    default["dismissed_deadlines"] = [t for t in dismissed if t not in old]
    return default


def save_matching_attempts(path, state, dry_run):
    """Retry delivery without repeating paid decisions or a failed login."""
    if dry_run:
        return
    previous = load_notify_state(path)
    changed = False
    for key in ("matching_attempts", "reauth_backoff", "renew_first"):
        if (previous.get(key) or None) != (state.get(key) or None):
            previous[key] = state.get(key)
            changed = True
    if changed:
        save_notify_state(path, previous)


def save_notify_state(path: Path, state: dict[str, Any]) -> None:
    trimmed = {
        "deadlines": state.get("deadlines", {}),
        "checks": state.get("checks", {}), "pending_lines": state.get("pending_lines", []),
        "pending_details": state.get("pending_details", {}),
        "unsure_news": state.get("unsure_news", []), "judged_news": state.get("judged_news", []),
        "old_court_news_dropped": state.get("old_court_news_dropped", False),
        "renew_first": state.get("renew_first"),
        "dismissed_deadlines": list(state.get("dismissed_deadlines") or []),
        "retired_wildcards": state.get("retired_wildcards", []),
        "pending_owner_notes": state.get("pending_owner_notes", []),
        "mail_cursor": state.get("mail_cursor", {}),
        "partial_closures": state.get("partial_closures", {}),
        "bounces": list(state.get("bounces") or [])[-200:],
        "replies": list(state.get("replies") or [])[-200:],
        "leads": list(state.get("leads") or [])[-100:],
        "petitions": list(state.get("petitions") or [])[-400:],
        "petition_weekly_digest": list(state.get("petition_weekly_digest") or []),
        "auth_expired": dict(state.get("auth_expired") or {}),
        "reauth_backoff": dict(state.get("reauth_backoff") or {}),
        "court_intaked": list(state.get("court_intaked") or []),
        "court_service_seen": state.get("court_service_seen", {}),
        "auto_planned_cases": dict(list((state.get("auto_planned_cases") or {}).items())[-100:]),
        "auto_blank_closure_done": list(state.get("auto_blank_closure_done") or [])[-100:],
        "ingested_case_event_keys": list(state.get("ingested_case_event_keys") or [])[-300:],
        "resolved_triage_keys": list(state.get("resolved_triage_keys") or [])[-200:],
        "petition_queue_auth_alert_date": str(state.get("petition_queue_auth_alert_date") or ""),
        "triage_asked": state.get("triage_asked", ""),
        "delivered_alerts": state.get("delivered_alerts", [])[-400:],
        "matching_attempts": state.get("matching_attempts", {}),
        "triage": ceb.list_triage(state),
        "retry_case_events": state.get("retry_case_events", []),
        "poll_failures": state.get("poll_failures", {}),
        "configured_channels": state.get("configured_channels", []),
        "case_alert_times": state.get("case_alert_times", {}),
        "notify_state_recovered": state.get("notify_state_recovered", False),
    }
    with file_lock(path):
        # Preserve triage items resolved concurrently (e.g., via Telegram button while a watch scan ran).
        if path.is_file():
            try:
                disk = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                disk = None
            if isinstance(disk, dict):
                disk_resolved = [str(k) for k in (disk.get("resolved_triage_keys") or []) if str(k)]
                if disk_resolved:
                    merged_resolved = list(dict.fromkeys([*disk_resolved, *trimmed["resolved_triage_keys"]]))[-200:]
                    resolved_set = set(merged_resolved)
                    trimmed["resolved_triage_keys"] = merged_resolved
                    trimmed["triage"] = [
                        e for e in trimmed["triage"]
                        if not isinstance(e, dict) or str(e.get("event_key") or "") not in resolved_set
                    ]
                    trimmed["retry_case_events"] = [
                        e for e in trimmed["retry_case_events"]
                        if not isinstance(e, dict) or str(e.get("event_key") or "") not in resolved_set
                    ]
                    seen = list(trimmed["ingested_case_event_keys"])
                    seen_set = set(seen)
                    for rk in disk_resolved:
                        if rk not in seen_set:
                            seen.append(rk)
                            seen_set.add(rk)
                    trimmed["ingested_case_event_keys"] = seen[-300:]
        atomic_write_json(path, trimmed, mode=0o600)


def resolve_triage_atomic(
    path: Path,
    store: cs.CaseStateStore,
    prefix: str,
    *,
    case_id: str | None = None,
) -> dict[str, Any]:
    """Atomically load, resolve, and persist a triage decision under the short state-file lock."""
    with file_lock(path):
        state = load_notify_state(path)
        ceb.resolve_triage(store, state, prefix, case_id=case_id)
        save_notify_state(path, state)
        return state


def resolve_triage_command(args, notify_state_path):
    state = load_notify_state(notify_state_path, dry_run=args.dry_run)
    if args.triage_list:
        print(json.dumps(ceb.list_triage(state), ensure_ascii=False, indent=2))
        return 0
    prefix = args.triage_assign if args.case_id else args.triage_drop
    try:
        store = cs.CaseStateStore(Path(args.case_state_dir).expanduser() if args.case_state_dir else None)
        if args.dry_run and args.case_id:
            store.get(args.case_id)
        ceb.resolve_triage(store, state, prefix, case_id=None if args.dry_run else args.case_id)
    except (ValueError, cs.CaseStateError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if not args.dry_run:
        save_notify_state(notify_state_path, state)
    return 0


def recover_ingestion(notify_state, prior_poll_keys, pending_cursors, today):
    pending_cursors.clear()
    notify_state.update(prior_poll_keys)
    # Ingestion may itself have failed while reading triage. Keep those entries for replay.
    try:
        triage_due = ceb._pending(ceb.list_triage(notify_state), today, notify_state)
    except Exception:
        triage_due = []
    return {
        "triage_due": triage_due, "unreadable_files": [],
        "repeated_retries": notify_state["retry_case_events"],
    }
