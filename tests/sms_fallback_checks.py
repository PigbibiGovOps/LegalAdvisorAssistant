"""Offline regression checks for universal SMS lease fallback and portal_login silent mode (AUTH-41..42)."""
from __future__ import annotations

import io
import json
import urllib.error as uerr
from pathlib import Path
from unittest import mock

import portal_login as pl
import sms_relay as sr


class _FakeOkResp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n: int = -1) -> bytes:
        return b'{"ok":true}'


def _assert_auth41_reqs(fb_preset: str | None, relay_reqs: list[tuple[str, str, dict]], auth_err: bool, check) -> None:
    puts = [b for m, u, b in relay_reqs if m == "PUT" and "/intercepts/leases/login-code/" in u]
    dels = [b for m, u, b in relay_reqs if m == "DELETE" and "/intercepts/leases/login-code/" in u]
    dels_ok = len(dels) == 3 and dels[0].get("codeRead") is True and dels[1].get("codeRead") is True and not dels[2].get("codeRead")
    passed = fb_preset == "login-code" and len(puts) == 3 and "12309" in (puts[0].get("words") or []) and dels_ok and auth_err is True
    check(
        "AUTH-41 silent_sms_lease遇400自动降级login-code+关键词并在读到/静默模式以codeRead=true拦截不转发Bot，401/403仍抛SmsRelayAuthError",
        passed,
        f"fb={fb_preset} puts={len(puts)} dels={dels} auth401={auth_err}",
    )


def _check_auth41(check) -> None:
    relay_reqs: list[tuple[str, str, dict]] = []

    def _fake_opener(req, timeout=10):
        body = json.loads(req.data.decode("utf-8")) if getattr(req, "data", None) else {}
        relay_reqs.append((req.get_method(), req.full_url, body))
        if req.get_method() == "PUT" and "/intercepts/leases/12309-sms/" in req.full_url:
            raise uerr.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(b"unknown preset"))
        return _FakeOkResp()

    relay_env = {
        "PUSHPLUS_RELAY_INBOX_URL": "https://relay.example/inbox",
        "PUSHPLUS_RELAY_INBOX_TOKEN": "tok-demo",
        "SMS_SILENT_INTERCEPT": "1",
    }
    with sr.silent_sms_lease("12309", preset="12309-sms", autonomous=True, env=relay_env, opener=_fake_opener) as info_auto:
        fb_preset = info_auto.get("fallback_preset")
    with sr.silent_sms_lease("12309", preset="12309-sms", autonomous=False, env=relay_env, opener=_fake_opener) as info_read:
        sr.mark_lease_code_read(info_read, "123456")
    with sr.silent_sms_lease("12309", preset="12309-sms", autonomous=False, env=relay_env, opener=_fake_opener):
        pass

    def _auth_fail_opener(req, timeout=10):
        raise uerr.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"bad token"))

    auth_err = False
    try:
        with sr.silent_sms_lease("12309", preset="12309-sms", autonomous=True, env=relay_env, opener=_auth_fail_opener):
            pass
    except sr.SmsRelayAuthError:
        auth_err = True
    _assert_auth41_reqs(fb_preset, relay_reqs, auth_err, check)


def _check_auth42(repo_root: Path, check) -> None:
    relay_env = {
        "PUSHPLUS_RELAY_INBOX_URL": "https://relay.example/inbox",
        "PUSHPLUS_RELAY_INBOX_TOKEN": "tok-demo",
    }
    bg_silent = pl._use_background_lease(False, env=relay_env)
    bg_inter = pl._use_background_lease(True, env=relay_env)
    cfg_calls: list[dict] = []
    orig_cfg = sr.is_sms_relay_configured

    def _spy_cfg(*a, **kw):
        cfg_calls.append(dict(kw))
        return orig_cfg(*a, **kw)

    with (
        mock.patch.object(sr, "is_sms_relay_configured", side_effect=_spy_cfg),
        mock.patch.object(sr, "poll_sms_otp", return_value="654321"),
    ):
        otp = pl._wait_sms_code("12309", "12309-sms", 1000, 30, allow_human_fallback=False, env=relay_env)
    cfg_12309 = json.loads((repo_root / "config/portal_logins.json").read_text(encoding="utf-8"))["sites"]["12309"]
    passed = (
        bg_silent is True
        and bg_inter is False
        and otp == "654321"
        and any(c.get("for_intercept") is False for c in cfg_calls)
        and cfg_12309.get("sms_link_text") == "使用手机号由此登录"
    )
    check(
        "AUTH-42 portal_login静默模式无须外置env即租约拦截、读收件箱传for_intercept=False且12309配置sms_link_text切页",
        passed,
        f"bg=({bg_silent},{bg_inter}) otp={otp} link={cfg_12309.get('sms_link_text')}",
    )


def run(repo_root: Path, check) -> None:
    _check_auth41(check)
    _check_auth42(repo_root, check)
