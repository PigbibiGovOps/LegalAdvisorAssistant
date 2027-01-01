"""Bounded host-only diagnostics. Only fixed vocabulary and allowlisted API path segments are retained."""
import contextvars
from datetime import datetime, timedelta, timezone
import json
import re
import scan_worker
import time
from contextlib import contextmanager
from functools import wraps
from urllib.parse import urlsplit

from io_utils import atomic_write_json, file_lock
from trusted_runtime import private_dir

LOGIN_BUDGET = 100
_DRY = contextvars.ContextVar("dry", default=False)
_SCAN = contextvars.ContextVar("scan", default=None)
_LOGIN = contextvars.ContextVar("login", default=None)
_END = contextvars.ContextVar("poll_end", default=None)
_RUNTIME = contextvars.ContextVar("runtime", default=None)
BUDGET = {"court_online": 65, "petition": 150, "12315": 65, "womail": 30, "sms": 15, "leads": 8}
_PHASES = {"cases", "deliveries", "filings", "notices", "list", "detail", "download", "poll", "login"}
_REASONS = {"advanced", "visible", "backoff", "refused", "maintenance", "site_down", "signed_out", "missing_key", "missing_response",
            "invalid_row", "navigation", "preview", "unavailable", "ok", "timeout", "failed", "auth", "missing", "partial", "skipped", "stalled", "no_next", "invalid"}
_FIELDS = {"account", "password", "phone", "picture_code", "sms_code"}
_METHODS = {"sms", "password", "qr", "persistent_profile", "takeover", "auto"}
_ACTIONS = {"planner", "fill", "click", "wait", "back", "reload", "done", "needs_owner", "select", "press", "scroll", "click_at", "fill_at", "drag"}
_LABEL = re.compile(r"(?:(?:账号|密码|用户|个人|短信|手机|验证码|扫码|立即|确认|重新|统一)*登录|下一步|确定|同意|获取验证码|发送验证码|返回|刷新|切换|登录|验证|提交|login|sign in|next)", re.I)


def path(name):
    return private_dir() / (name + "-trace.json")


def read(name, limit=20):
    try:
        rows = json.loads(path(name).read_text())
        return rows[-limit:] if isinstance(rows, list) else []
    except (ValueError, OSError):
        return []


def show(name):
    data = read(name)
    if name == "login":
        entries = read("login-ways", 60)
        counts = {}
        for entry in entries:
            tally = counts.setdefault(entry["channel"], {"quick": 0, "general": 0})
            if entry["result"] == "ok":
                tally[entry["way"]] += 1
        data = dict(traces=data, successes=counts, entries=entries, turns=read("turn"))
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def _save(name, row, limit=20):
    try:
        with file_lock(path(name)):
            atomic_write_json(path(name), read(name, limit - 1) + [row], mode=0o600)
    except OSError:
        pass


def save_turn(row):
    kinds = {k: v for k, v in row["kinds"].items() if re.fullmatch(r"[A-Za-z_]{1,24}", k)}
    _save("turn", dict(row, kinds=kinds, at=datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="minutes")))


def save_look(row):
    """How often the second reading had something to add. Never what it was."""
    _save("look", dict(row, at=datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="minutes")))


def login_way(channel, way, reason):
    """Keep only registered profile keys and fixed outcomes, never page or exception text."""
    from login_sites import _config
    if channel not in _config()["credential_sites"] or way not in ("quick", "general"):
        return
    if reason not in {"ok", "account", "exception", "timeout", "page_changed", "auth_required", "site_down",
                      "frequent", "register", "ambiguous", "silent",
                      "picture_code", "sms", "unverified", "attempt_limit", "unavailable", "origin", "challenge"}:
        reason = "auth_required"
    trace = _LOGIN.get()
    if trace is not None:
        trace["channel"] = channel
        trace[way] = reason
        if reason == "ok":
            trace["way"] = way
    day = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    _save("login-ways", dict(channel=channel, way=way, day=day, result=reason), 60)


def seconds(start):
    return round(max(0, time.monotonic() - start), 2)


def trace_adapter(fn):
    @wraps(fn)
    def wrapped(channel, adapter, **kwargs):
        @trace_login
        def run(channel, url):
            code = fn(channel, adapter, **kwargs)
            return dict(ok=code == 0, code=code)
        url = getattr(adapter, "portal_url", "") or getattr(adapter, "login_origin_url", "")
        return run(channel, url)["code"]
    return wrapped


def trace_login(fn):
    @wraps(fn)
    def logged(channel, url, **kwargs):
        from login_permissions import origin
        if _LOGIN.get() is not None:
            return fn(channel, url, **kwargs)
        host = urlsplit(origin(str(url))).hostname or ""
        row = dict(host=host, actions=[], reason="error", method="auto")
        start = time.monotonic()
        token = _LOGIN.set(row)
        try:
            result = fn(channel, url, **kwargs)
            if result.get("method") in _METHODS:
                row["method"] = result["method"]
            if result.get("ok"):
                row["ended"] = "signed"
            elif result.get("reason") in ("origin", "password_limit", "site_down"):
                row["ended"] = result["reason"]
            if row["reason"] == "error" or result.get("ok"):
                row["reason"] = "ok" if result.get("ok") else (
                    "site_down" if result.get("reason") == "site_down" else "auth_required"
                )
            return result
        finally:
            _LOGIN.reset(token)
            _save("login", dict(row, seconds=seconds(start)))
    return logged


LOGIN_ENDS = {"signed", "planner_unavailable", "time", "steps", "rejected", "owner_needed", "password_limit", "origin", "site_down"}
LOGIN_PAGES = {"form", "second_factor", "identity_choice", "face", "qr", "bind", "change_password",
               "terms", "captcha", "error", "loading", "home_signed_out", "home_unclear"}


def login_page(site, kind, url):
    from login_permissions import official, origin
    if kind not in LOGIN_PAGES:
        return
    site.last_page = kind
    if (row := _LOGIN.get()) is not None:
        row["last_page"] = kind
        value = origin(str(url))
        if official(value):
            row["last_host"] = value[8:]
        else:
            row.pop("last_host", None)


def login_end(site, reason):
    if reason in LOGIN_ENDS:
        site.ended = reason
        if (row := _LOGIN.get()) is not None:
            row["ended"] = reason


def login(action, method="", key="", label="", issue="", refused=""):
    row = _LOGIN.get()
    if row is None:
        return
    step = {"action": action if isinstance(action, str) and action in _ACTIONS else "unknown"}
    if isinstance(method, str) and method in _METHODS:
        row["method"] = step["method"] = method
    if isinstance(key, str) and key in _FIELDS:
        step["field"] = key
    if isinstance(label, str) and _LABEL.fullmatch(label.strip()):
        step["label"] = label.strip()[:12]
    if issue in {"wrong", "silent", "account", "ambiguous", "register", "frequent", "navigation",
                 "fields", "address", "content", "entries", "unavailable"}:
        step["message"] = issue
    if refused:
        if refused == "origin":
            row.pop("last_host", None)
        reason = refused if refused in {"origin", "guard", "invalid_plan", "challenge", "duplicate",
                                        "unavailable", "attempt_limit", "navigation", "unverified"} else "guard"
        row["reason"] = step["refused"] = reason
    row["actions"].append(step)


@contextmanager
def scan(enabled=True, *, dry=False, keepalive=False):
    start = time.monotonic()
    rows = []
    token = _SCAN.set(rows if enabled else None)
    preview = _DRY.set(dry)
    budget = _RUNTIME.set((start + 380, {}, keepalive and not dry) if enabled else None)
    try:
        yield
    finally:
        _SCAN.reset(token)
        _RUNTIME.reset(budget)
        _DRY.reset(preview)
        if enabled:
            _save("watch", dict(seconds=seconds(start), phases=rows[:100], dry=dry))


def note(channel, phase, reason, pages=0, rows=0, field="", start=None, attempted=None, via=None):
    log = _SCAN.get()
    if channel not in BUDGET and channel != "gd_ysqgk" or phase not in _PHASES or reason not in _REASONS:
        return
    entry = dict(channel=channel, phase=phase, reason=reason, pages=int(pages), rows=int(rows))
    if via in ("size", "next", "number", "more", "scroll"):
        entry["via"] = via
    if isinstance(attempted, bool):
        entry["attempted"] = attempted
    if start is not None:
        entry["seconds"] = seconds(start)
    if field in ("cah", "sdbh", "id", "title", "recordid", "blzt", "status", "total", "list"):
        entry["field"] = field
    if log is None:
        if not scan_worker.send("trace", entry) and reason not in ("ok", "advanced"):
            _save("watch", dict(phases=[entry]))
    elif entry not in log:
        log.append(entry)
        scan_worker.send("trace", entry)


def outline(value, prefix="", depth=0):
    """Field names and types of an unknown answer, never a value. Names that could be data are left out."""
    if isinstance(value, list):
        value = value[0] if value else {}
        prefix += "[]"
    if not isinstance(value, dict) or depth > 3:
        return
    for key, item in list(value.items())[:40]:
        if re.fullmatch(r"[A-Za-z_]{1,24}", str(key)):
            yield f"{prefix}.{key}:{type(item).__name__}".lstrip(".")
            yield from outline(item, f"{prefix}.{key}", depth + 1)


def shape(channel, reason, body):
    record(dict(channel=channel, phase="list", reason=reason, pages=0, rows=0, shape=list(outline(body))[:60]))


def record(entry):
    log = _SCAN.get()
    if log is None:
        if not scan_worker.send("trace", entry):
            _save("watch", dict(phases=[entry]))
    else:
        log.append(entry)
        scan_worker.send("trace", entry)


def unmatched(phase, paths):
    if phase not in {"filings", "cases", "deliveries", "notices"}:
        return
    safe = sorted(set(paths) & {"api", "layy", "yzw", "sdfw", "ajlist", "list", "query", "notice",
                                "message", "xxzx", "msglist", "tzgg", "page", "records", "count"})
    record(dict(channel="court_online", phase=phase, reason="missing", segments=safe))


def left():
    end = _END.get()
    return end - time.monotonic() if end is not None else float("inf")


def remaining():
    budget = _RUNTIME.get()
    return max(0, budget[0] - time.monotonic()) if budget else float("inf")


def await_page(page, arrived, ticks=25):
    # Pump browser events until the response arrives, without a fixed delay per page.
    for _ in range(ticks):
        if arrived() or left() < 3:
            break
        page.wait_for_timeout(100)


def keeping_alive():
    runtime = _RUNTIME.get()
    return bool(runtime and runtime[2])


def background():
    return _DRY.get() or _END.get() is not None


@contextmanager
def preview():
    token = _DRY.set(True)
    try:
        yield
    finally:
        _DRY.reset(token)


def detail(fn):
    if _SCAN.get() is None:
        return fn()
    deadline = time.monotonic() + min(20, max(0, left() - 3))
    outcome, value = scan_worker.run(fn, deadline, _SCAN.get())
    if outcome != "result":
        note("petition", "detail", outcome)
        raise TimeoutError
    return value


def phase(name, allowance):
    if _RUNTIME.get() is not None:
        end = time.monotonic() + min(allowance, remaining())
        _END.set(end)
        scan_worker.send("phase", (name, end))


def _outcome(value):
    if isinstance(value, dict) and "ok" in value and not value["ok"]:
        if value.get("status") == "SITE_DOWN" or value.get("reason") == "site_down":
            return "site_down"
        return "auth" if value.get("status") == "AUTH_REQUIRED" else "failed"
    if isinstance(value, dict) and (value.get("incomplete") or value.get("detail_failed")):
        return "partial"
    return "ok"


def bounded(channel, fn, fallback):
    """Limit each phase by both its own allowance and the shared scan deadline."""
    log = _SCAN.get()
    if log is None:
        return fn()
    started = time.monotonic()
    spent = _RUNTIME.get()[1]
    limit = min(BUDGET.get(channel, 65) - spent.get(channel, 0), remaining())
    if limit <= 0:
        note(channel, "poll", "timeout")
        return fallback
    token = _END.set(started + limit)
    try:
        outcome, value = scan_worker.run(fn, started + limit, log)
    finally:
        _END.reset(token)
    spent[channel] = spent.get(channel, 0) + seconds(started)
    if outcome == "result":
        note(channel, "poll", _outcome(value), start=started)
        return value
    if outcome == "timeout" and value == "login":
        note(channel, "login", "timeout", attempted=True)
        fallback = dict(ok=False, status="AUTH_REQUIRED", renewal="timeout")
    note(channel, "poll", outcome, start=started)
    return fallback


def unreadable(channel, phase="list", field="list"):
    note(channel, phase, "invalid", field=field)
    return dict(ok=False, status="INCOMPLETE", incomplete=True, reason="page_changed")


def reading(phase):
    def decorate(fn):
        @wraps(fn)
        def wrapped(adapter, *args, **kwargs):
            try:
                return fn(adapter, *args, **kwargs)
            except Exception as exc:
                reason = "timeout" if type(exc).__name__ == "TimeoutError" else "failed"
                note(adapter.channel_id, phase, reason)
                raise
        return wrapped
    return decorate


def dispatch(phase, reason):
    if phase in {"login", "form", "list", "detail", "submit", "prepare"} and reason in {
            "login", "form", "category", "picture_code", "page_changed", "not_confirmed"}:
        _save("petition", dict(phase=phase, reason=reason, at=int(time.time())))


def read_table(page, fields, limit):
    """Only accept one table with explicit, unique column headings and aligned cells."""
    tables = page.evaluate("""() => Array.from(document.querySelectorAll("table"), t =>
        Array.from(t.rows, r => Array.from(r.cells, c => c.innerText.trim())))""")
    matches = [table for table in tables if table and all(table[0].count(h) == 1 for h in fields.values())]
    if len(matches) != 1:
        return []
    headings, *rows = matches[0]
    output = []
    for row in rows[:limit]:
        if len(row) != len(headings):
            return []
        item = {key: row[headings.index(h)] for key, h in fields.items()}
        if not all(item.values()):
            return []
        output.append(item)
    return output
