"""One authentication operation across adapter, browser, and pre-submit recovery."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
import os

import private_trace

_active = ContextVar("login_attempts", default=None)


@dataclass
class Attempts:
    limit: int
    passwords: int = 0
    sms: int = 2
    stopped: bool = False
    ambiguous: bool = False
    account_error: bool = False


def attempts(channel, interactive, maximum=3):
    limit = {"gd_ysqgk": 0, "gdla_bar": 0, "petition_chengdu": 0,
             "womail": 2 if interactive else 1, "12315": 2, "petition_guangdong": 2,
             "hotline12345": 2, "hotline12345_guangzhou": 2, "hotline12345_guangdong": 2,
             "petition_national": 1, "petition_shenzhen": 2}.get(channel, 3)
    pool = _active.get()
    budget = Attempts(min(limit, maximum))
    if pool is None:
        return budget
    shared = pool.setdefault(channel, budget)
    shared.limit = min(shared.limit, budget.limit)
    return shared


@contextmanager
def scope():
    if _active.get() is not None:
        yield
        return
    token = _active.set({})
    try:
        yield
    finally:
        _active.reset(token)


def operation(fn):
    @wraps(fn)
    def run(*args, **kwargs):
        with scope():
            return fn(*args, **kwargs)
    return run


def can_renew(channel):
    """Use the same password aliases and unattended SMS eligibility as the live form."""
    import login_sites
    import sms_relay
    rules = login_sites._rules(channel)
    def value(field):
        return any(os.environ.get(k, "").strip() for k in login_sites._site_aliases(channel, field, rules))
    if value("user_env") and value("pwd_env"):
        return True
    return bool((value("phone_env") or login_sites.owner_phone(os.environ))
                and sms_relay.is_sms_relay_configured(autonomous=True))


def check(adapter):
    # SMTP credentials say nothing about the browser used for external mail.
    probe = adapter._check_webmail_session if adapter.channel_id == "womail" else adapter.check_session
    return probe_session(probe)


def probe_session(probe):
    try:
        return probe() or {}
    except Exception:
        private_trace.login("reload", issue="navigation")
        return {"status": "AUTH_REQUIRED"}


def verified(adapter):
    result = check(adapter)
    return result.get("status") == "AUTH_OK" and result.get("auth_method") != "public_form_no_login"


def login(adapter, *, allow_human_fallback=True, notify_photo_fn=None, notify_text_fn=None,
          ttl_seconds=240, allow_web_takeover=True, max_attempts=3, fresh=False, **credentials):
    import portal_login
    key = getattr(adapter, "session_key", adapter.channel_id)
    url = getattr(adapter, "login_origin_url", None) or getattr(adapter, "login_url", None) or adapter.portal_url
    if not fresh:
        probed = check(adapter)
        if probed.get("status") == "AUTH_OK" and probed.get("auth_method") != "public_form_no_login":
            return dict(ok=True, status="AUTH_OK", channel=key, method="persistent_profile")
        if probed.get("status") == "SITE_DOWN" or probed.get("reason") == "site_down":
            return dict(ok=False, status="SITE_DOWN", channel=key, reason="site_down")
    env = dict(os.environ)
    if not allow_human_fallback:
        env["ADVISOR_AUTONOMOUS_MODE"] = "1"
    for arg, suffix in (("account", "USER"), ("username", "USER"), ("password", "PWD"), ("phone", "PHONE")):
        if credentials.get(arg):
            env[key.upper() + "_" + suffix] = credentials[arg]
    try:
        result = portal_login.smart_login_url(
            key, url, session_mgr=adapter.sessions, timeout=ttl_seconds, env=env,
            allow_human_fallback=allow_human_fallback, notify_photo_fn=notify_photo_fn,
            notify_text_fn=notify_text_fn, allow_web_takeover=allow_web_takeover and key != "court_online",
            adapter=adapter, max_attempts=max_attempts, fresh=fresh)
    except Exception as exc:
        private_trace.login("reload", refused="navigation")
        reason = "timeout" if type(exc).__name__ == "TimeoutError" else "auth_required"
        return {"ok": False, "status": "AUTH_REQUIRED", "channel": key, "reason": reason}
    return result


def _builtin(site, mgr):
    import channel_adapters
    from login_sites import supports_builtin
    key = site.channel
    base, _, region = key.partition("_") if key.startswith(("petition_", "hotline12345_")) else (key, "", "")
    if base not in {"court_online", "12315", "petition", "hotline12345", "gd_ysqgk", "womail", "gdla_bar"}:
        return None
    if not supports_builtin(key, site.requested_url):
        return None
    adapter = channel_adapters.get_adapter(base, region=region, session_mgr=mgr)
    if getattr(adapter, "session_key", adapter.channel_id) == key:
        return adapter


def _validate(result, adapter, current, key):
    if result.get("status") != "AUTH_OK":
        return result, result.get("reason", "auth_required")
    if current is None and not verified(adapter):
        adapter.sessions.write_metadata(key, status="AUTH_REQUIRED", auth_method="", note="登录状态未能核实")
        return dict(ok=False, status="AUTH_REQUIRED", channel=key), "unverified"
    return result, "ok"


def _try_way(fn, way, site, adapter, current):
    import quick_login
    import takeover_jobs
    key = site.channel
    try:
        result, reason = _validate(fn(), adapter, current, key)
    except takeover_jobs.ParkForm:
        raise
    except Exception as exc:
        if way == "general":
            private_trace.login_way(key, way, "exception")
            raise
        result = dict(ok=False, status="AUTH_REQUIRED", channel=key)
        reason = quick_login.failure(exc)
        if reason == "site_down":
            result["status"] = "SITE_DOWN"
            result["reason"] = "site_down"
    if reason == "account" or site.budget.account_error:
        site.stop_password()
        reason = "account"
        result = dict(ok=False, status="AUTH_REQUIRED", channel=key, reason="password_limit")
    # Reopening a session is not evidence that either login implementation works.
    if result.get("method") != "persistent_profile" or reason != "ok":
        private_trace.login_way(key, way, reason)
    return result


def _default_photo_notifier(site):
    text_notify = getattr(site, "notify", None)
    env = getattr(site, "env", None) or {}

    def _send_photo(photo_path, caption=""):
        token = str(env.get("TELEGRAM_BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
        chat_id = str(env.get("TELEGRAM_CHAT_ID") or os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
        if token and chat_id and photo_path:
            try:
                from pathlib import Path
                from tg_client import tg_send_photo
                tg_send_photo(token, chat_id, Path(photo_path), str(caption or ""))
                return
            except Exception:
                pass
        if callable(text_notify) and caption:
            try:
                text_notify(str(caption))
            except Exception:
                pass

    return _send_photo


def _maybe_auto_register_gov_site(result, site, mgr, current, general):
    """Auto-registration is disabled in the open-source distribution; hand back to the user."""
    return result


def run(site, mgr, adapter, current, general):
    """Use one origin binding, profile and budget for both automatic routes."""
    import quick_login
    import takeover_jobs
    if adapter is None:
        if site.mode != "auto":
            return _maybe_auto_register_gov_site(general(), site, mgr, current, general)
        adapter = _builtin(site, mgr)
    if adapter is None:
        return _maybe_auto_register_gov_site(general(), site, mgr, current, general)
    site.adapter = adapter
    if site.budget.account_error:
        return dict(ok=False, status="AUTH_REQUIRED", channel=site.channel, reason="password_limit")
    if hasattr(adapter, "_quick_login") and not takeover_jobs.replay() and site.mode == "auto":
        result = _try_way(lambda: quick_login.attempt(adapter, site, current), "quick", site, adapter, current)
        if result.get("status") == "AUTH_OK" or site.budget.account_error:
            return result
        if result.get("reason") == "site_down":
            return dict(result, status="SITE_DOWN", reason="site_down")
    res = _try_way(general, "general", site, adapter, current)
    return _maybe_auto_register_gov_site(res, site, mgr, current, general)


def save(mgr, ctx, page, channel, method):
    mgr.persist_authenticated_context(channel, ctx, page)
    meta = mgr.write_metadata(channel, status="AUTH_OK", auth_method=method, note="已登录")
    return dict(ok=True, status="AUTH_OK", method=method, channel=channel, url=page.url, metadata=meta)


def start_page(ctx, site, mgr, target, current, load):
    if current is not None:
        return current, False
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    fresh = getattr(site, "fresh", False) is True
    if not fresh:
        mgr.restore_browser(ctx, site.channel)
    site.navigation_retry = site.reloaded = load(page, target)
    return page, not fresh and mgr.read_metadata(site.channel).get("status") == "AUTH_OK"


def configure(site, adapter, channel, mode, maximum, fresh):
    site.mode = mode
    if adapter is not None:
        site.channel = channel
        region = getattr(adapter, "region", "") or getattr(adapter, "portal_key", "")
        site.login_spec = adapter.channel_id + (":" + region if region else "")
    site.budget = attempts(site.channel, site.interactive, maximum)
    site.fresh = fresh


def ensure_page(adapter, page, url):
    """A public form can start requiring login while its browser is already locked."""
    from form_job import signed_out
    from web_agent_runner import extract_page_elements_with_modal
    import portal_login
    if not signed_out(extract_page_elements_with_modal(page)):
        return
    result = portal_login.smart_login_url(adapter.channel_id, url, adapter=adapter, current=page,
                                           session_mgr=adapter.sessions, allow_human_fallback=False)
    if result.get("status") != "AUTH_OK":
        raise RuntimeError("请先登录再填写表单。")
    page.goto(url, wait_until="domcontentloaded", timeout=30000)


disabled = ContextVar("login_disabled", default=False)


def anonymous(payload):
    return payload.get("anonymous") or str(payload.get("identity_mode", "")).strip().lower() == "anonymous"


@contextmanager
def without_login():
    token = disabled.set(True)
    try:
        yield
    finally:
        disabled.reset(token)
