"""Read-only channel polling, reauthentication backoff and failure reminders."""
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import tempfile
import private_trace as trace
import time
from typing import Any

REAUTH_FIRST_BACKOFF_SECONDS = 6 * 3600
REAUTH_CIRCUIT_OPEN_SECONDS = 23 * 3600
REAUTH_MAX_CONSECUTIVE_FAILURES = 2


_CHANNEL_INFO = {
    "court_online": ("人民法院在线服务", "帮我登法院", "COURT_AUTH_REMIND_MODE"),
    "petition": ("广东省网上信访", "帮我登广东信访", "PETITION_QR_REMIND_MODE"),
    "12315": ("消费投诉平台", "帮我登12315", "P12315_AUTH_REMIND_MODE"),
    "gd_ysqgk": ("广东政府信息公开平台", "帮我登广东依申请公开", "YSQGK_AUTH_REMIND_MODE"),
    "womail": ("沃邮箱", "帮我登沃邮箱", "WOMAIL_AUTH_REMIND_MODE"),
}


_SUBJECTS = {
    "court_online": "法院的案件和立案进展", "petition": "信访办理进展和答复",
    "womail": "邮箱里的新回复和退信", "12315": "消费投诉和举报的办理进展",
    "gd_ysqgk": "政府信息公开申请的答复和期限",
    "sms": "短信里的重要通知", "leads": "新收到的合规线索",
    "deliveries": "法院新送达的文书", "cases": "法院的案件进展",
    "filings": "法院的立案进展", "notices": "法院的新消息", "detail": "信访答复的具体内容",
    "document": "法院已签收的文书内容", "sync": "法院案件的归卷情况",
}


def _muted(channel):
    if channel not in _CHANNEL_INFO:
        return False
    mode = os.environ.get(_CHANNEL_INFO[channel][2], "").strip().lower()
    if not mode:
        mode = os.environ.get("WATCH_AUTH_REMIND_MODE", "").strip().lower()
    return mode == "silent"


def _sentence(channel, subject, auth):
    if auth:
        return f"{_CHANNEL_INFO[channel][0]}登录已过期，暂时看不到{subject}，请点下面的按钮登录后我接着帮你查。"
    if subject == _SUBJECTS["deliveries"]:
        return "法院新送达的文书连续一天没读全，怕漏掉期限，后台会优先补查。"
    return f"连续两天没读全{subject}，后台会自动补查，不用你处理。"


def _due(channel, key, rec, now, auth=False):
    part = "document" if "/document/" in key else key.split("/")[-1]
    wait = 86400 if part == "deliveries" else 172800
    rec["count"] = rec.get("count", 0) + 1
    age = now - rec.setdefault("first_seen", now)
    if age < wait or rec.get("alerted") or rec.get("ready") or _muted(channel):
        return None
    rec["ready"] = True
    return _sentence(channel, _SUBJECTS.get(part, _SUBJECTS[channel]), auth)


def due_gaps(state, lines, slots):
    """Mark only displayed gaps. The normal successful-send checkpoint commits them."""
    records = state.get("poll_failures", {})
    button = None
    for channel in ("court_online", "petition", "womail", "sms", "12315", "gd_ysqgk", "leads"):
        if not slots or _muted(channel):
            continue
        gaps = {key: rec for key, rec in records.items() if key.split("/")[0] == channel}
        pending = [key for key, rec in gaps.items() if rec.get("ready") and not rec.get("alerted")]
        if not pending:
            continue
        auth = channel in state.get("auth_expired", {})
        if auth and button:
            continue
        parts = ["document" if "/document/" in k else k.split("/")[-1] for k in pending]
        subjects = dict.fromkeys(_SUBJECTS.get(k, _SUBJECTS[channel]) for k in parts)
        lines.append(_sentence(channel, "、".join(subjects), auth))
        if auth:
            button = channel
        for key in pending:
            gaps[key]["alerted"] = True
        slots -= 1
    if button:
        return {"inline_keyboard": [[{"text": "继续登录", "callback_data": "login:" + button}]]}


def _poll_result(channel, status, state, *, configured=True, dry_run=False, now_ts=None):
    if state is None or dry_run:
        return None
    state.setdefault("_poll_ok", {})[channel] = status == "ok"
    expired = state.setdefault("auth_expired", {})
    failed = state.setdefault("poll_failures", {})
    if channel == "petition":
        # Fold legacy part timers into one continuous outage, including changes of cause.
        for key in ("petition/list", "petition/detail"):
            old = failed.pop(key, None)
            if old and old.get("first_seen", 0) < failed.get(channel, {}).get("first_seen", float("inf")):
                failed[channel] = old
    if status == "ok":
        expired.pop(channel, None)
        failed.pop(channel, None)
        return None
    if not configured:
        return None
    now = int(time.time()) if now_ts is None else now_ts
    rec = failed.setdefault(channel, dict(expired.get(channel, {})))
    auth = status == "AUTH_REQUIRED"
    if auth:
        expired[channel] = {"first_seen": rec.get("first_seen", now)}
    else:
        expired.pop(channel, None)
    # A whole court outage also interrupts service monitoring. Use that earlier
    # warning only, including when the failure changes from transport to auth.
    if channel == "court_online":
        rec.setdefault("first_seen", now)
        return None
    return _due(channel, channel, rec, now, auth)


def _channel_configured(channel, adapter, credentials, prior_poll, state):
    sessions = getattr(adapter, "sessions", None)
    session_key = getattr(adapter, "session_key", channel)
    configured = credentials or prior_poll or (sessions and (
        sessions.state_path(session_key).is_file() or sessions.storage_path(session_key).is_file()
    ))
    if state is not None:
        watched = state.setdefault("configured_channels", [])
        if configured and channel not in watched:
            watched.append(channel)
        configured = channel in watched
    return configured


@contextmanager
def _preview(adapter, channel, dry):
    """Only restore exported browser state into a disposable profile during a preview."""
    from auth_challenge import AuthChallengeStore
    from session_manager import SessionManager
    original = getattr(adapter, "sessions", None)
    if not dry or not isinstance(original, SessionManager):
        yield
        return
    key = getattr(adapter, "session_key", channel)
    with trace.preview(), tempfile.TemporaryDirectory(prefix="watch-preview-") as root:
        temp = SessionManager(Path(root))
        for path in (original.state_path(key), original.storage_path(key), original.metadata_path(key)):
            if path.is_file() and not path.is_symlink():
                shutil.copyfile(path, temp.base_dir / path.relative_to(original.base_dir))
        challenges = getattr(adapter, "challenges", None)
        if challenges is not None:
            adapter.challenges = AuthChallengeStore(Path(root) / "challenges")
        adapter.sessions = temp
        try:
            yield
        finally:
            adapter.sessions = original
            if challenges is not None:
                adapter.challenges = challenges


def _renew(channel, reauth):
    trace.phase("login", trace.LOGIN_BUDGET)
    start = time.monotonic()
    try:
        answer = reauth()
        if answer.get("status") == "AUTH_OK":
            outcome = "ok"
        elif answer.get("reason") == "site_down" or answer.get("status") == "SITE_DOWN":
            outcome = "site_down"
        elif answer.get("reason") in ("time", "timeout") or answer.get("status") == "TIMEOUT":
            outcome = "timeout"
        else:
            outcome = "refused"
    except Exception as exc:
        outcome = "timeout" if type(exc).__name__ == "TimeoutError" else "refused"
    trace.note(channel, "login", outcome, attempted=True, start=start)
    return outcome


def _attempt(channel, read, credentials, reauth, state, preview):
    resume = (state or {}).get("renew_first") == channel and credentials and reauth
    snap = dict(ok=False, status="AUTH_REQUIRED") if resume and not preview else read()
    if snap.get("status") != "AUTH_REQUIRED" or snap.get("ok"):
        return snap
    if not _should_attempt_auto_reauth(channel, state):
        reason = "backoff"
    elif preview:
        reason = "preview"
    elif not credentials or not reauth:
        reason = "unavailable"
    else:
        outcome = _renew(channel, reauth)
        if outcome == "ok":
            trace.phase("poll", trace.BUDGET.get(channel, 65))
            retry = read()
            if channel == "court_online":
                from court_feeds import after_relogin
                retry = after_relogin(snap, retry)
            return dict(retry, renewal=outcome)
        if outcome == "site_down":
            return dict(snap, status="SITE_DOWN", reason="site_down", renewal=outcome)
        return dict(snap, renewal=outcome)
    trace.note(channel, "login", reason, attempted=False)
    return dict(snap, renewal=reason)


def _record_renewal(channel, snap, state):
    if state is None:
        return
    outcome = snap.get("renewal")
    if outcome == "timeout" and channel == "petition":
        state["renew_first"] = channel
    elif outcome in ("refused", "site_down", "ok") or snap.get("ok"):
        if state.get("renew_first") == channel:
            state.pop("renew_first")
        _record_auto_reauth_result(channel, succeeded=outcome not in ("refused", "site_down"), notify_state=state)


def incomplete(channel, snap):
    if channel == "petition":
        return snap.get("incomplete") or snap.get("skipped_rows")
    cursor = snap.get("mail_cursor") or {}
    return snap.get("unreadable") or cursor.get("pending") or cursor.get("unresolved")


def _poll_channel(channel, adapter, poll, reauth, *, credentials, prior_poll, state, dry_run):
    def read():
        try:
            return poll()
        except Exception:
            return {"ok": False}

    preview = dry_run and not trace.keeping_alive()
    with _preview(adapter, channel, preview):
        snap = trace.bounded(channel, lambda: _attempt(channel, read, credentials, reauth, state, preview),
                             {"ok": False})
    if preview:
        if not snap.get("renewal"):
            trace.note(channel, "login", "skipped", attempted=False)
        return snap, None
    _record_renewal(channel, snap, state)
    if dry_run:
        state.setdefault("_poll_ok", {})[channel] = bool(snap.get("ok"))
        return snap, None
    status = snap.get("status") or "error"
    if snap.get("ok"):
        status = "partial" if incomplete(channel, snap) else "ok"
    configured = _channel_configured(channel, adapter, credentials, prior_poll or snap.get("ok"), state)
    return snap, _poll_result(channel, status, state, configured=configured)


def _should_attempt_auto_reauth(
    channel: str,
    notify_state: dict[str, Any] | None,
    *,
    now_ts: int | None = None,
) -> bool:
    """Circuit-breaker & backoff for background auto-reauth so expired sessions never spam OTPs."""
    if notify_state is None:
        return True
    backoff_map = notify_state.get("reauth_backoff")
    if not isinstance(backoff_map, dict):
        return True
    rec = backoff_map.get(channel)
    if not isinstance(rec, dict):
        return True
    now_i = int(time.time()) if now_ts is None else int(now_ts)
    cooldown_until = int(rec.get("cooldown_until") or 0)
    return now_i >= cooldown_until


def _record_auto_reauth_result(
    channel: str,
    *,
    succeeded: bool,
    notify_state: dict[str, Any] | None,
    now_ts: int | None = None,
) -> None:
    """Update auto-reauth failure counter / cooldown; clears immediately upon any AUTH_OK."""
    if notify_state is None:
        return
    backoff_map = notify_state.setdefault("reauth_backoff", {})
    if not isinstance(backoff_map, dict):
        backoff_map = {}
        notify_state["reauth_backoff"] = backoff_map
    if succeeded:
        backoff_map.pop(channel, None)
        return
    now_i = int(time.time()) if now_ts is None else int(now_ts)
    prev = backoff_map.get(channel) if isinstance(backoff_map.get(channel), dict) else {}
    failures = int(prev.get("consecutive_failures") or 0) + 1
    cooldown_s = (
        REAUTH_CIRCUIT_OPEN_SECONDS
        if failures >= REAUTH_MAX_CONSECUTIVE_FAILURES
        else REAUTH_FIRST_BACKOFF_SECONDS
    )
    backoff_map[channel] = {
        "consecutive_failures": failures,
        "last_attempt_at": now_i,
        "cooldown_until": now_i + cooldown_s,
    }


def part_notice(state, channel, key, failed, message, dry_run):
    """Only successful reads of this part can clear its streak."""
    if state is None or dry_run:
        return None
    records = state.setdefault("poll_failures", {})
    name = f"{channel}/{key}"
    if not failed:
        records.pop(name, None)
        return None
    state.setdefault("_poll_ok", {})[channel] = False
    rec = records.setdefault(name, {})
    return _due(channel, key, rec, int(time.time()), channel in state.get("auth_expired", {}))


def court_notices(state, snap, host, failed, dry_run):
    import court_feeds as feeds
    import court_news

    if not dry_run and "filings" not in failed:
        court_news.forget(state, snap)
    notes = []
    for kind in feeds.LABELS:
        if kind in snap.get("missing_menus", []) and kind not in failed:
            continue
        notes.append(part_notice(state, "court_online", f"{host}/{kind}", kind in failed,
                                 "", dry_run))
    for row in snap.get("deliveries", []):
        if not row.get("is_signed"):
            continue
        key = feeds.row_key("deliveries", row)
        error = row.get("download_failed") or row.get("intake_failed")
        if not error and not row.get("local_file"):
            continue
        notes.append(part_notice(state, "court_online", f"{host}/document/{key}", error,
                                 "", dry_run))
    if "sync_failed" in snap:
        notes.append(part_notice(state, "court_online", f"{host}/sync", snap["sync_failed"],
                                 "法院有些案件还没能归卷，我会再试。", dry_run))
    return "\n".join(filter(None, notes)) or None
