#!/usr/bin/env python3
"""Silent SMS verification intercept lease client (PushPlus Relay Inbox compatible).

Reuses the user's protected PUSHPLUS_RELAY_INBOX_URL + PUSHPLUS_RELAY_INBOX_TOKEN
protocol (compatible with external SMS relay workers):
  - PUT    {origin}/intercepts/leases/{preset}/{lease_id}  -> acquire silent intercept lease
  - GET    {inbox_url}?since={since_ms}&limit=30           -> poll matching OTP silently
  - DELETE {origin}/intercepts/leases/{preset}/{lease_id}  -> always release lease in finally

Security guarantees:
  - Never prints, logs, or writes raw SMS bodies, senders, or OTP codes to disk.
  - Strictly for SMS OTP retrieval on the user's own relay; graphic CAPTCHAs are handled
    separately by `captcha_solver.py`, not by this module.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "channels.json"

PRESET_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
LEASE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
USER_AGENT = "Mozilla/5.0 (compatible; LegalAdvisorAssistant/1.0)"

CHANNEL_SMS_DEFAULTS: dict[str, dict[str, Any]] = {
    "womail": {
        "preset": "womail-login",
        "keywords": ("沃邮箱", "联通在线", "联通", "wo.cn", "沃邮"),
    },
    "court_online": {
        "preset": "court-online-login",
        "keywords": ("人民法院", "最高法", "在线服务", "微法院", "移动微法院", "诉讼服务"),
    },
    "petition": {
        "preset": "guangdong-sso-auth",
        "keywords": (
            "信访",
            "国家信访",
            "网上信访",
            "政务短信平台",
            "广东信访",
            "统一身份认证",
            "广东政务服务",
            "广东省政务服务",
            "粤省事",
            "粤信签",
            "数字广东",
            "政务服务网",
        ),
    },
    "hotline12345": {
        "preset": "guangdong-sso-auth",
        "keywords": (
            "12345",
            "粤省心",
            "政务短信平台",
            "统一身份认证",
            "广东政务服务",
            "广东省政务服务",
            "粤省事",
            "粤信签",
            "数字广东",
            "政务服务网",
        ),
    },
    "gd_ysqgk": {
        "preset": "guangdong-sso-auth",
        "keywords": (
            "信息公开",
            "依申请公开",
            "政府信息公开",
            "广东政务",
            "政务短信平台",
            "统一身份认证",
            "广东省政务服务",
            "政务服务网",
            "数字广东",
            "粤省事",
        ),
    },
    "gdla_bar": {
        "preset": "gdla-bar-submit",
        "keywords": ("律师协会", "广东省律师协会", "律协", "投诉受理"),
    },
    "12309": {
        "preset": "12309-sms",
        "keywords": ("12309", "检察", "检察院", "中国检察网", "检察服务"),
    },
    "12388": {
        "preset": "login-code",
        "keywords": ("12388", "纪检", "监察", "纪委", "举报"),
    },
    "12389": {
        "preset": "login-code",
        "keywords": ("12389", "公安", "警务督察", "督察", "举报"),
    },
}

OTP_PATTERNS = (
    re.compile(r"(?:验证码|动态码|动态密码|登录码|校验码|短信码|确认码)[^\d]{0,12}(\d{4,8})"),
    re.compile(r"(\d{4,8})[^\d]{0,12}(?:为您的|是您的)?(?:验证码|动态码|动态密码|登录码|校验码)"),
)


_URL_RE = re.compile(r"(?:https?://|www\.)[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+", re.I)
_ENVELOPE_RE = re.compile(
    r"^\s*(?:链接|发件号码|发件人|发件时间|本机号码|开机时长|运营商|信号|卡槽|SIM\d?)\s*[:：].*$",
    re.M,
)


def _otp_body(text: str) -> str:
    """Drop forwarder envelope (links, phone numbers, timestamps) before OTP matching."""
    text = _URL_RE.sub(" ", text or "")
    text = _ENVELOPE_RE.sub(" ", text)
    return text.replace("#SMS", " ")


def _otp_codes(text: str) -> list[str]:
    """Codes in one SMS; keyword-before matches win over keyword-after ones."""
    body = _otp_body(text)
    for pattern in OTP_PATTERNS:
        found = []
        for match in pattern.finditer(body):
            start, end = match.span(1)
            before = body[max(0, start - 1):start]
            if (before.isascii() and before.isalnum()) or body[end:end + 1].isdigit():
                continue
            if match[1] not in found:
                found.append(match[1])
        if found:
            return found
    return []


class SmsRelayError(RuntimeError):
    """Base error for protected SMS relay operations."""


class SmsRelayAuthError(SmsRelayError):
    """Relay rejected bearer token (401/403)."""


HOLD_PRESET = "login-code"
HOLD_SECONDS = 180
MIN_LEASE_TTL = 60
AUTONOMOUS_MAX_LEASE_TTL = 60


def is_autonomous_mode(env: dict[str, str] | os._Environ[str] = os.environ) -> bool:
    """Return True when running inside an unattended background autonomous task."""
    return str(env.get("ADVISOR_AUTONOMOUS_MODE", "")).strip().lower() in {"1", "true", "on", "yes"}


def is_silent_intercept_enabled(
    env: dict[str, str] | os._Environ[str] = os.environ,
    *,
    autonomous: bool | None = None,
) -> bool:
    """Return whether PushPlus silent SMS interception is enabled.

    Plan C split policy:
      - Explicit `SMS_SILENT_INTERCEPT` env var always wins (e.g. `off` hard-disables).
      - Interactive logins default to False (0 interception; SMS goes to owner's phone).
      - Unattended background autonomous tasks (`ADVISOR_AUTONOMOUS_MODE=1` or `autonomous=True`)
        auto-enable a short (<=60s, relay/KV minimum) lease that is released immediately on code receipt.
    """
    raw_env = str(env.get("SMS_SILENT_INTERCEPT", "")).strip().lower()
    if raw_env:
        return raw_env not in {"0", "false", "off", "no", "n", "disabled"}
    is_auto = bool(autonomous) if autonomous is not None else is_autonomous_mode(env)
    if is_auto:
        return True
    try:
        data = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
        cfg = data.get("sms_relay") if isinstance(data, dict) else None
        if isinstance(cfg, dict) and "silent_intercept" in cfg:
            return bool(cfg["silent_intercept"])
    except Exception:
        pass
    return False


def is_sms_relay_configured(
    env: dict[str, str] | os._Environ[str] = os.environ,
    *,
    for_intercept: bool = True,
    autonomous: bool | None = None,
) -> bool:
    if for_intercept and not is_silent_intercept_enabled(env, autonomous=autonomous):
        return False
    return bool(str(env.get("PUSHPLUS_RELAY_INBOX_URL", "")).strip() and str(env.get("PUSHPLUS_RELAY_INBOX_TOKEN", "")).strip())


def build_lease_url(inbox_url: str, preset: str, lease_id: str) -> str:
    if not PRESET_PATTERN.fullmatch(preset):
        raise ValueError(f"非法短信拦截预设名: {preset}")
    if not LEASE_ID_PATTERN.fullmatch(lease_id):
        raise ValueError("非法短信拦截租约 ID")
    parsed = urllib.parse.urlsplit(inbox_url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("PUSHPLUS_RELAY_INBOX_URL 必须是不含凭据的 HTTPS 地址")
    path = f"/intercepts/leases/{urllib.parse.quote(preset, safe='')}/{urllib.parse.quote(lease_id, safe='')}"
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def manage_intercept_lease(
    action: str,
    preset: str,
    *,
    lease_id: str | None = None,
    ttl_seconds: int = 300,
    env: dict[str, str] | os._Environ[str] = os.environ,
    opener: Callable[..., Any] = urllib.request.urlopen,
    words: tuple[str, ...] = (),
    code_read: bool = False,
    timeout: float = 20,
) -> dict[str, Any]:
    if action not in {"acquire", "release"}:
        raise ValueError("action 必须是 acquire 或 release")
    inbox_url = str(env.get("PUSHPLUS_RELAY_INBOX_URL", "")).strip()
    token = str(env.get("PUSHPLUS_RELAY_INBOX_TOKEN", "")).strip()
    if not inbox_url and not token:
        return {"skipped": True, "reason": "sms_relay_not_configured"}
    if not inbox_url or not token:
        raise SmsRelayError("PUSHPLUS_RELAY_INBOX_URL 与 PUSHPLUS_RELAY_INBOX_TOKEN 必须同时配置")

    lid = lease_id or f"legal-{os.getpid()}-{int(time.time())}"
    url = build_lease_url(inbox_url, preset, lid)
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {token}",
        "User-Agent": USER_AGENT,
    }
    data = json.dumps({"codeRead": True}).encode() if code_read else None
    method = "DELETE"
    if action == "acquire":
        ttl = max(MIN_LEASE_TTL, min(3600, int(ttl_seconds)))
        method = "PUT"
        data = json.dumps(dict(ttlSeconds=ttl, **({"words": words} if words else {}))).encode("utf-8")
    if data:
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with opener(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            resp.read(4096)
    except urllib.error.HTTPError as exc:
        if exc.code in {401, 403}:
            raise SmsRelayAuthError("受保护短信收件箱令牌无效或被拒绝") from exc
        raise SmsRelayError(f"短信拦截租约 {action} 失败: HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise SmsRelayError(f"短信拦截租约 {action} 网络请求失败") from exc
    if not 200 <= status < 300:
        raise SmsRelayError(f"短信拦截租约 {action} 失败: HTTP {status}")
    return {"skipped": False, "lease_id": lid, "preset": preset, "action": action}


class Hold:
    """Keep one expected code out of the owner's chat. The relay delivers it there unless it was read."""
    def __init__(self, words, env=os.environ):
        self.env, self.lease = env, None
        words = tuple(dict.fromkeys(w.strip() for w in words if 2 <= len(w.strip()) <= 64))[:40]
        off = str(env.get("SMS_SILENT_INTERCEPT", "")).strip().lower() in {"0", "false", "off", "no", "n", "disabled"}
        if words and not off:
            self.lease = self._call("acquire", words=words, ttl_seconds=HOLD_SECONDS).get("lease_id")

    def _call(self, action, **kw):
        try:
            return manage_intercept_lease(action, HOLD_PRESET, env=self.env, timeout=5, **kw)
        except (SmsRelayError, ValueError, OSError):
            return {}  # Without a lease the code shows up in his chat as before.

    def end(self, read):
        lease, self.lease = self.lease, None
        if lease:
            self._call("release", lease_id=lease, code_read=read)


def normalize_lease_words(
    channel: str,
    keywords: tuple[str, ...] | list[str] = (),
) -> tuple[str, ...]:
    """Normalize deduplicated intercept words for universal login-code leases."""
    raw = tuple(keywords) or tuple(CHANNEL_SMS_DEFAULTS.get(channel, {}).get("keywords", ())) or (channel,)
    return tuple(dict.fromkeys(w.strip() for w in raw if isinstance(w, str) and 2 <= len(w.strip()) <= 64))[:40]


def mark_lease_code_read(lease_info: Any, code: Any) -> None:
    """Record whether an OTP was read so login-code release suppresses PushPlus push."""
    if isinstance(lease_info, dict):
        lease_info["code_read"] = bool(code)


def _acquire_lease_with_fallback(
    resolved_preset: str,
    effective_ttl: int,
    fallback_words: tuple[str, ...],
    env: dict[str, str] | os._Environ[str],
    opener: Callable[..., Any],
) -> tuple[str, dict[str, Any]]:
    words_arg = fallback_words if resolved_preset == HOLD_PRESET else ()
    try:
        info = manage_intercept_lease(
            "acquire", resolved_preset, ttl_seconds=effective_ttl, env=env, opener=opener, words=words_arg
        )
        return resolved_preset, info
    except SmsRelayAuthError:
        raise
    except SmsRelayError as exc:
        if resolved_preset == HOLD_PRESET or not fallback_words or "HTTP 400" not in str(exc):
            raise
        info = manage_intercept_lease(
            "acquire", HOLD_PRESET, ttl_seconds=effective_ttl, env=env, opener=opener, words=fallback_words
        )
        if isinstance(info, dict):
            info = {**info, "requested_preset": resolved_preset, "fallback_preset": HOLD_PRESET}
        return HOLD_PRESET, info


def _release_lease_quietly(
    active_preset: str,
    info: Any,
    is_auto: bool,
    env: dict[str, str] | os._Environ[str],
    opener: Callable[..., Any],
) -> None:
    if not isinstance(info, dict) or info.get("skipped"):
        return
    try:
        manage_intercept_lease(
            "release",
            active_preset,
            lease_id=str(info["lease_id"]),
            env=env,
            opener=opener,
            code_read=bool(info.get("code_read", is_auto)) if active_preset == HOLD_PRESET else False,
        )
    except Exception:
        # Never mask primary auth error; lease also expires via TTL.
        pass


@contextlib.contextmanager
def silent_sms_lease(
    channel: str,
    *,
    preset: str | None = None,
    ttl_seconds: int = 300,
    env: dict[str, str] | os._Environ[str] = os.environ,
    opener: Callable[..., Any] = urllib.request.urlopen,
    autonomous: bool | None = None,
    keywords: tuple[str, ...] | list[str] = (),
) -> Iterator[dict[str, Any]]:
    """Acquire a silent intercept lease with automatic HTTP 400 login-code fallback."""
    channel_env_preset = str(env.get(f"{channel.upper()}_SMS_PRESET", "")).strip()
    resolved_preset = preset or channel_env_preset or str(env.get("PUSHPLUS_INTERCEPT_PRESET", "")).strip() or (
        CHANNEL_SMS_DEFAULTS.get(channel, {}).get("preset") or f"{channel}-login"
    )
    is_auto = bool(autonomous) if autonomous is not None else is_autonomous_mode(env)
    effective_ttl = (
        max(MIN_LEASE_TTL, min(int(ttl_seconds), AUTONOMOUS_MAX_LEASE_TTL))
        if is_auto
        else max(MIN_LEASE_TTL, int(ttl_seconds))
    )
    fallback_words = normalize_lease_words(channel, keywords)
    active_preset, info = _acquire_lease_with_fallback(resolved_preset, effective_ttl, fallback_words, env, opener)
    try:
        yield info
    finally:
        _release_lease_quietly(active_preset, info, is_auto, env, opener)


def _parse_messages(raw_body: str) -> list[dict[str, Any]]:
    try:
        obj = json.loads(raw_body)
    except Exception:
        return []
    if isinstance(obj, list):
        return [m for m in obj if isinstance(m, dict)]
    if isinstance(obj, dict):
        for key in ("messages", "items", "data", "result"):
            val = obj.get(key)
            if isinstance(val, list):
                return [m for m in val if isinstance(m, dict)]
    return []


def _message_text(item: dict[str, Any]) -> str:
    parts = [
        str(item.get(k) or "")
        for k in ("title", "content", "text", "body", "message")
    ]
    return " ".join(p for p in parts if p).strip()


def _received_at_ms(item: dict[str, Any]) -> int | None:
    for key in ("receivedAtMs", "received_at_ms", "timestampMs", "timestamp_ms", "ts_ms"):
        val = item.get(key)
        if isinstance(val, (int, float)):
            return int(val)
    for key in ("receivedAt", "received_at", "timestamp", "ts"):
        val = item.get(key)
        if isinstance(val, (int, float)):
            return int(val * 1000) if val < 10_000_000_000 else int(val)
    return None


def extract_otp_from_messages(
    messages: list[dict[str, Any]],
    *,
    keywords: tuple[str, ...],
    since_ms: int,
) -> str | None:
    """Return newest matching 4-8 digit OTP without ever logging message contents."""
    candidates: list[tuple[int, str]] = []
    for item in messages:
        ts = _received_at_ms(item)
        if since_ms > 0 and (ts is None or ts < since_ms):
            continue
        text = _message_text(item)
        if not text:
            continue
        low = text.lower()
        if keywords and not any(kw.lower() in low for kw in keywords):
            continue
        codes = _otp_codes(text)
        if codes:
            candidates.append((ts or 0, codes[0]))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates[0][1]


def unique_login_code(messages, *, keywords, since_ms):
    codes = set()
    for item in messages:
        if (_received_at_ms(item) or 0) <= since_ms:
            continue
        text = _message_text(item)
        if not any(word and word.casefold() in text.casefold() for word in keywords):
            continue
        codes.update(_otp_codes(text))
    return codes.pop() if len(codes) == 1 else None


def poll_sms_otp(
    channel: str,
    *,
    since_ms: int,
    keywords: tuple[str, ...] | None = None,
    timeout_seconds: float = 35.0,
    poll_interval: float = 2.0,
    env: dict[str, str] | os._Environ[str] = os.environ,
    opener: Callable[..., Any] = urllib.request.urlopen,
    clock: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    extract: Callable = extract_otp_from_messages,
    override_code_fn: Callable[[], str | None] | None = None,
) -> str:
    inbox_url = str(env.get("PUSHPLUS_RELAY_INBOX_URL", "")).strip()
    token = str(env.get("PUSHPLUS_RELAY_INBOX_TOKEN", "")).strip()
    if not inbox_url or not token:
        raise SmsRelayError("sms_relay_not_configured")
    parsed = urllib.parse.urlsplit(inbox_url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("PUSHPLUS_RELAY_INBOX_URL 必须是不含凭据的 HTTPS 地址")

    kw = keywords if keywords is not None else tuple(CHANNEL_SMS_DEFAULTS.get(channel, {}).get("keywords", ()))
    deadline = clock() + float(timeout_seconds)
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {token}",
        "User-Agent": USER_AGENT,
    }
    while clock() < deadline:
        if override_code_fn is not None:
            early = override_code_fn()
            if early:
                return early
        pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True) + [
            ("since", str(max(0, int(since_ms)))),
            ("limit", "30"),
        ]
        url = urllib.parse.urlunsplit(parsed._replace(query=urllib.parse.urlencode(pairs)))
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with opener(req, timeout=15) as resp:
                raw = resp.read(262144).decode("utf-8", errors="ignore")
        except urllib.error.HTTPError as exc:
            if exc.code in {401, 403}:
                raise SmsRelayAuthError("受保护短信收件箱令牌无效或被拒绝") from exc
            if exc.code >= 500 or exc.code == 429:
                sleep_fn(poll_interval)
                continue
            raise SmsRelayError(f"拉取短信收件箱失败: HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError):
            sleep_fn(poll_interval)
            continue

        otp = extract(_parse_messages(raw), keywords=kw, since_ms=since_ms)
        if otp:
            return otp
        sleep_fn(poll_interval)
    raise SmsRelayError("sms_otp_timeout")
