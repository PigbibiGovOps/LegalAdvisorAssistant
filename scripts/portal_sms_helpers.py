"""Shared portal SMS tab-switching, keyword resolution, and OTP wait helpers."""
from __future__ import annotations

import os
from typing import Any, Callable

DEFAULT_PORTAL_SMS_KEYWORDS: tuple[str, ...] = ("检察", "12309", "政务短信平台", "统一身份认证")


def portal_sms_keywords(site: str, sr_mod: Any, keywords: tuple[str, ...] | None = None) -> tuple[str, ...]:
    """Return channel-specific SMS keywords with a safe default tuple."""
    if keywords:
        return tuple(keywords)
    defaults = tuple(sr_mod.CHANNEL_SMS_DEFAULTS.get(site, {}).get("keywords", ()))
    return defaults or DEFAULT_PORTAL_SMS_KEYWORDS


def ensure_sms_phone_input(page: Any, cfg: dict[str, Any]) -> Any:
    """Ensure the SMS phone input is visible, clicking sms_link_text when landing on password tab."""
    phone_in = page.locator("input[placeholder='手机号码']").first
    try:
        phone_visible = bool(phone_in.is_visible())
    except Exception:
        # Playwright visibility queries may fail on detached locators; fall through to tab switch.
        phone_visible = False
    if not phone_visible:
        sms_link_text = str(cfg.get("sms_link_text") or "使用手机号由此登录").strip()
        sms_link = page.get_by_text(sms_link_text, exact=False) if sms_link_text else None
        if sms_link is not None and sms_link.count() > 0:
            sms_link.first.click()
            page.wait_for_timeout(1200)
        else:
            page.goto(cfg["login_url"], wait_until="load", timeout=30000)
            page.wait_for_timeout(1500)
        phone_in = page.locator("input[placeholder='手机号码']").first
    return phone_in


def setup_interactive_hold(
    allow_human_fallback: bool,
    sms_kw: tuple[str, ...],
    env: Any,
    lease_stack: Any,
    sr_mod: Any,
) -> Any:
    """Create and register an interactive Hold when interactive mode avoids background lease."""
    if not allow_human_fallback or sr_mod.is_autonomous_mode(env):
        return None
    hold = sr_mod.Hold(sms_kw, env=env)
    lease_stack.callback(hold.end, False)
    return hold


def lease_kwargs(preset: str | None, env: Any, allow_human_fallback: bool, sms_kw: tuple[str, ...]) -> dict[str, Any]:
    """Build keyword arguments for sr.silent_sms_lease from portal login options."""
    return {
        "preset": preset,
        "env": env,
        "autonomous": True if not allow_human_fallback else None,
        "keywords": sms_kw,
    }


def mark_portal_sms_read(sr_mod: Any, lease_info: Any, otp: Any, allow_human_fallback: bool) -> None:
    """Mark a portal login lease as read whenever OTP was received or running silently."""
    sr_mod.mark_lease_code_read(lease_info, bool(otp) or (not allow_human_fallback))


def resolve_use_relay(
    lease_acquired: bool,
    allow_human_fallback: bool,
    env: Any,
    sr_mod: Any,
) -> bool:
    """Return True when SMS inbox polling should be attempted."""
    if lease_acquired:
        return True
    return (not allow_human_fallback) and bool(sr_mod.is_sms_relay_configured(env, for_intercept=False))


def wait_sms_code(
    site: str,
    since_ms: int,
    timeout_seconds: float,
    *,
    allow_human_fallback: bool,
    site_label: str,
    use_relay: bool,
    env: Any,
    keywords: tuple[str, ...] | None,
    hold: Any,
    sr_mod: Any,
    notify_fn: Callable[..., Any],
) -> str | None:
    """Wait for SMS OTP via relay inbox first, or interactive Telegram challenge when allowed."""
    target_env = os.environ if env is None else env
    kw = portal_sms_keywords(site, sr_mod, keywords)
    if allow_human_fallback and not sr_mod.is_autonomous_mode(target_env):
        import login_sms

        with login_sms.challenge(site_label, timeout_seconds) as reply:
            if hold is not None:
                reply.hold = hold
            return login_sms.wait(reply, since_ms, kw, target_env, site_label, notify_fn, timeout_seconds)
    if use_relay and sr_mod.is_sms_relay_configured(target_env, for_intercept=False):
        try:
            return sr_mod.poll_sms_otp(
                site,
                since_ms=since_ms,
                keywords=kw,
                env=target_env,
                extract=sr_mod.unique_login_code,
                timeout_seconds=min(float(timeout_seconds), 45.0),
            )
        except Exception:
            # Relay poll failure returns None so caller degrades cleanly.
            pass
    return None
