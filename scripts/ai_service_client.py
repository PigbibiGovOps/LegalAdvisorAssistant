#!/usr/bin/env python3
"""Minimal AI Gateway V2 (`task.routing.v1`) client with automatic OAuth refresh-token rotation.

Authentication order:
  1. Explicit `AI_SERVICE_TOKEN` / `PERSONAL_AI_SERVICE_TOKEN` (e.g. GitHub Actions OIDC JWT).
  2. Persistent OAuth state at `~/.config/legal-advisor/ai_service_oauth.json` (chmod 0600),
     optionally bootstrapped from `AI_SERVICE_CLIENT_ID` + `AI_SERVICE_REFRESH_TOKEN`.
     Access tokens are reused until 120s before expiry; refresh uses a file lock and
     atomically persists rotated refresh tokens.

Security guarantees:
  - Never logs, prints, or returns raw tokens or image bytes.
  - Rejects non-HTTPS service URLs or URLs containing embedded credentials.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

from io_utils import atomic_write_json, file_lock

DEFAULT_OAUTH_PATH = Path.home() / ".config/legal-advisor/ai_service_oauth.json"
DEFAULT_GATEWAY_TOKEN_PATH = Path.home() / ".config/legal-advisor/ai_gateway_token.json"
DEFAULT_GATEWAY_USAGE_PATH = Path.home() / ".config/legal-advisor/gateway_usage.jsonl"
DEFAULT_GEMINI_VISION_MODEL = "gemini-3.5-flash-lite"
DEFAULT_AGY_PLANNER_MODEL = "gemini-4-hydrogen-low"
DEFAULT_GATEWAY_PLANNING_RESERVE_USD = 1.0
MAX_CAPTCHA_CROP_WIDTH = 520
MAX_CAPTCHA_CROP_HEIGHT = 360
MAX_CAPTCHA_CROP_PIXELS = 180_000
_QUOTA_CACHE_TTL_SECONDS = 60.0
USER_AGENT = "legal-advisor-ai/2.0"
MAX_INLINE_IMAGE_B64 = 1_400_000
COMPACT_IMAGE_B64_THRESHOLD = 260_000
_QUOTA_EXHAUSTED_UNTIL: dict[tuple[str, str], float] = {}
_QUOTA_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_LAST_GATEWAY_META: dict[str, Any] = {}
_CAPTCHA_DISALLOWED_NAME_TOKENS: tuple[str, ...] = (
    "full_page",
    "fullpage",
    "preview",
    "receipt",
    "som_",
    "login_page",
    "step_",
    "modal",
    "drafts",
    "qr_login",
    "sent_",
    "submit_",
    "page_",
)
_CAPTCHA_SENSITIVE_TEXT_RE = re.compile(
    r"(?<!\d)\d{17}[\dXx](?!\d)|(?<!\d)1[3-9]\d{9}(?!\d)|[（(]20\d{2}[）)]\s*[\u4e00-\u9fff]{1,4}\d{2,4}(?:民|行|刑|执|赔|知|破|诉|申|复|终|初|再)|(?:姓名|身份证|证件号|手机号|案号)"
)


def _is_captcha_scenario(scenario: str) -> bool:
    return str(scenario or "").strip().lower() == "ocr_captcha"


def _gateway_planning_reserve_usd(env: Mapping[str, str] = os.environ) -> float:
    raw = str(env.get("AI_GATEWAY_PLANNING_RESERVE_USD") or "").strip()
    if not raw:
        return DEFAULT_GATEWAY_PLANNING_RESERVE_USD
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return DEFAULT_GATEWAY_PLANNING_RESERVE_USD


def _image_dimensions(raw: bytes) -> tuple[int, int] | None:
    """Return `(width, height)` for PNG/GIF/JPEG/WEBP bytes without trusting external headers."""
    if not raw:
        return None
    if raw.startswith(b"\x89PNG\r\n\x1a\n") and len(raw) >= 24 and raw[12:16] == b"IHDR":
        w, h = struct.unpack(">II", raw[16:24])
        return (int(w), int(h)) if w > 0 and h > 0 else None
    if raw[:6] in (b"GIF87a", b"GIF89a") and len(raw) >= 10:
        w, h = struct.unpack("<HH", raw[6:10])
        return (int(w), int(h)) if w > 0 and h > 0 else None
    if raw.startswith(b"\xff\xd8"):
        pos = 2
        n = len(raw)
        while pos + 4 <= n:
            if raw[pos] != 0xFF:
                pos += 1
                continue
            while pos < n and raw[pos] == 0xFF:
                pos += 1
            if pos >= n:
                break
            marker = raw[pos]
            pos += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if pos + 2 > n:
                break
            seg_len = struct.unpack(">H", raw[pos : pos + 2])[0]
            if seg_len < 2 or pos + seg_len > n:
                break
            if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF} and seg_len >= 7:
                h, w = struct.unpack(">HH", raw[pos + 3 : pos + 7])
                return (int(w), int(h)) if w > 0 and h > 0 else None
            pos += seg_len
    try:
        from io import BytesIO
        from PIL import Image

        with Image.open(BytesIO(raw)) as img:
            w, h = img.size
            return (int(w), int(h)) if w > 0 and h > 0 else None
    except Exception:
        return None


def _is_safe_cropped_captcha_image(
    image_path: Path | None,
    *,
    cropped_hint: bool | None = None,
    objective: str = "",
) -> bool:
    """Fail-closed check ensuring only small cropped captcha images ever reach the free `captcha` channel."""
    if cropped_hint is not True or image_path is None or not image_path.is_file():
        return False
    if _CAPTCHA_SENSITIVE_TEXT_RE.search(str(objective or "")):
        return False
    name_low = image_path.name.lower()
    if any(tok in name_low for tok in _CAPTCHA_DISALLOWED_NAME_TOKENS):
        return False
    try:
        raw = image_path.read_bytes()
    except OSError:
        return False
    dims = _image_dimensions(raw)
    if dims is None:
        return False
    w, h = dims
    if w <= 0 or h <= 0:
        return False
    if w > MAX_CAPTCHA_CROP_WIDTH or h > MAX_CAPTCHA_CROP_HEIGHT or (w * h) > MAX_CAPTCHA_CROP_PIXELS:
        return False
    return True


def _gateway_usage_path(env: Mapping[str, str] = os.environ) -> Path:
    custom = str(env.get("AI_GATEWAY_USAGE_PATH") or "").strip()
    return Path(custom).expanduser() if custom else DEFAULT_GATEWAY_USAGE_PATH


def get_last_gateway_meta() -> dict[str, Any]:
    """Return a copy of metadata (`scenario`, `vendor`, `model`, `fallback`) from the latest gateway 200 reply."""
    return dict(_LAST_GATEWAY_META)


def _record_gateway_usage(entry: Mapping[str, Any], *, env: Mapping[str, str] = os.environ) -> None:
    try:
        if str(env.get("GITHUB_ACTIONS") or os.environ.get("GITHUB_ACTIONS") or "").strip().lower() == "true":
            return
        if Path.home().name.startswith("advisor-test-home-"):
            return
        path = _gateway_usage_path(env)
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(dict(entry), ensure_ascii=False, separators=(",", ":")) + "\n"
        with file_lock(path):
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    except Exception:
        pass


def summarize_gateway_usage(
    *,
    hours: float = 24.0,
    env: Mapping[str, str] = os.environ,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Summarize local gateway calls over the trailing window (default 24h) by scenario and vendor."""
    cutoff = (float(now_ts) if now_ts is not None else time.time()) - max(0.1, float(hours)) * 3600.0
    path = _gateway_usage_path(env)
    by_scenario: dict[str, int] = {}
    by_vendor: dict[str, int] = {}
    total = 0
    if path.is_file():
        try:
            for ln in path.read_text(encoding="utf-8").splitlines():
                if not ln.strip():
                    continue
                row = json.loads(ln)
                if not isinstance(row, dict):
                    continue
                if float(row.get("ts") or 0.0) < cutoff:
                    continue
                total += 1
                scn = str(row.get("scenario") or "unknown")
                vnd = str(row.get("vendor") or "unknown")
                by_scenario[scn] = by_scenario.get(scn, 0) + 1
                by_vendor[vnd] = by_vendor.get(vnd, 0) + 1
        except Exception:
            pass
    return {
        "hours": float(hours),
        "total_calls": total,
        "vision_calls": by_scenario.get("vision", 0),
        "captcha_calls": by_scenario.get("captcha", 0),
        "by_scenario": by_scenario,
        "by_vendor": by_vendor,
    }


def fetch_gateway_quota(
    gw_url: str = "",
    *,
    gw_token: str = "",
    timeout_seconds: float = 10.0,
    env: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] | None = None,
    use_cache: bool = True,
) -> dict[str, Any] | None:
    """Query `GET /v1/quota` on the unified AI Gateway (60s cache when using default opener)."""
    url = (gw_url or _resolve_gateway_url(env)).strip().rstrip("/")
    if not url:
        return None
    http_open = opener or urllib.request.urlopen
    is_default_opener = (opener is None or opener is urllib.request.urlopen) and not hasattr(http_open, "_mock_name")
    now_m = time.monotonic()
    if is_default_opener and use_cache:
        cached = _QUOTA_CACHE.get(url)
        if cached is not None and cached[0] > now_m:
            return cached[1]

    token = gw_token or _resolve_gateway_token(url, env=env, opener=opener)
    if not token:
        return None
    req_timeout = max(1.0, min(20.0, float(timeout_seconds)))
    for attempt in range(2):
        req = urllib.request.Request(
            f"{url}/v1/quota",
            headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT},
            method="GET",
        )
        try:
            with http_open(req, timeout=req_timeout) as resp:
                payload = _decode_http_json(resp)
            if isinstance(payload, dict):
                if is_default_opener:
                    _QUOTA_CACHE[url] = (time.monotonic() + _QUOTA_CACHE_TTL_SECONDS, payload)
                return payload
            return None
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and attempt == 0 and not str(env.get("AI_GATEWAY_TOKEN") or "").strip():
                _evict_gateway_token_cache(env)
                token = _resolve_gateway_token(url, env=env, opener=opener)
                if token:
                    continue
            _log_diag("ai_gateway", f"quota_check_failed http={exc.code}")
            return None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            _log_diag("ai_gateway", f"quota_check_failed err={type(exc).__name__}")
            return None
    return None


def gateway_budget_allows_planning(
    gw_url: str,
    *,
    gw_token: str = "",
    timeout_seconds: float = 10.0,
    env: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] | None = None,
) -> tuple[bool, float | None]:
    """Check `GET /v1/quota` so non-captcha calls skip the gateway when remaining budget < $1.00."""
    reserve = _gateway_planning_reserve_usd(env)
    if reserve <= 0.0:
        return True, None
    quota = fetch_gateway_quota(
        gw_url,
        gw_token=gw_token,
        timeout_seconds=timeout_seconds,
        env=env,
        opener=opener,
    )
    if not isinstance(quota, dict):
        return False, None
    raw_rem = quota.get("monthly_budget_remaining_usd")
    if raw_rem is None:
        return False, None
    try:
        rem_usd = float(raw_rem)
    except (TypeError, ValueError):
        return False, None
    return rem_usd >= reserve, rem_usd


def _encode_inline_image(
    image_path: Path,
    *,
    max_b64: int = MAX_INLINE_IMAGE_B64,
    compact_threshold: int = COMPACT_IMAGE_B64_THRESHOLD,
) -> tuple[str, str] | None:
    """Read and optionally JPEG-compress a large screenshot so full-viewport pages never get dropped."""
    try:
        raw_bytes = image_path.read_bytes()
    except OSError:
        return None
    if not raw_bytes:
        return None
    mime = _detect_image_mime(raw_bytes)
    image_b64 = base64.b64encode(raw_bytes).decode("ascii")
    if len(image_b64) <= compact_threshold:
        return mime, image_b64

    # Auto-compress large screenshots (e.g. 1366x900 Playwright PNGs) via Pillow in memory
    try:
        from io import BytesIO
        from PIL import Image

        with Image.open(BytesIO(raw_bytes)) as img:
            rgb = img.convert("RGB")
            for max_dim, quality in ((1280, 82), (1280, 68), (960, 60), (800, 50)):
                resized = rgb.copy()
                resized.thumbnail((max_dim, max_dim))
                buf = BytesIO()
                resized.save(buf, format="JPEG", quality=quality, optimize=True)
                cand_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
                if len(cand_b64) <= max_b64:
                    return "image/jpeg", cand_b64
    except Exception:
        pass

    if len(image_b64) <= max_b64:
        return mime, image_b64
    _log_diag("ai_gateway", f"image_too_large b64_len={len(image_b64)} max={max_b64}")
    return None


def _log_diag(tag: str, detail: str) -> None:
    """Emit sanitized, non-secret diagnostic telemetry to stderr."""
    try:
        print(f"[{tag}] {detail}", file=sys.stderr, flush=True)
    except Exception:
        pass


def _decode_http_json(resp: Any) -> Any:
    raw = resp.read()
    charset = "utf-8"
    try:
        headers = getattr(resp, "headers", None)
        if headers is not None and hasattr(headers, "get_content_charset"):
            charset = headers.get_content_charset() or "utf-8"
    except Exception:
        charset = "utf-8"
    try:
        text = raw.decode(charset, errors="replace")
    except LookupError:
        text = raw.decode("utf-8", errors="replace")
    return json.loads(text)


def _evict_oauth_access_token(env: Mapping[str, str] = os.environ) -> None:
    if str(env.get("AI_SERVICE_TOKEN") or env.get("PERSONAL_AI_SERVICE_TOKEN") or "").strip():
        return
    oauth_path = _oauth_store_path(env)
    if not oauth_path.is_file():
        return
    try:
        with file_lock(oauth_path):
            state = _load_oauth_state(oauth_path)
            if state.get("access_token"):
                state["access_token"] = ""
                state["expires_at"] = 0
                atomic_write_json(oauth_path, state, mode=0o600)
    except Exception:
        pass


def _evict_gateway_token_cache(env: Mapping[str, str] = os.environ) -> None:
    if str(env.get("AI_GATEWAY_TOKEN") or "").strip():
        return
    cache_path = _gateway_token_cache_path(env)
    if not cache_path.is_file():
        return
    try:
        with file_lock(cache_path):
            cache_path.unlink(missing_ok=True)
    except Exception:
        pass


def _detect_image_mime(raw: bytes) -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def _oauth_store_path(env: Mapping[str, str] = os.environ) -> Path:
    custom = str(env.get("AI_SERVICE_OAUTH_PATH") or "").strip()
    return Path(custom).expanduser() if custom else DEFAULT_OAUTH_PATH


def _resolve_base_url(env: Mapping[str, str] = os.environ) -> str:
    raw = str(env.get("AI_SERVICE_URL") or env.get("PERSONAL_AI_SERVICE_URL") or "").strip().rstrip("/")
    if not raw:
        return ""
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return ""
    return raw


def _load_oauth_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def resolve_bearer_token(
    base_url: str,
    *,
    env: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] | None = None,
    now_fn: Callable[[], float] = time.time,
) -> str:
    """Return a valid bearer token, automatically rotating OAuth refresh tokens when needed."""
    direct = str(env.get("AI_SERVICE_TOKEN") or env.get("PERSONAL_AI_SERVICE_TOKEN") or "").strip()
    if direct and "\r" not in direct and "\n" not in direct:
        return direct

    oauth_path = _oauth_store_path(env)
    oauth_path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(oauth_path):
        state = _load_oauth_state(oauth_path)
        client_id = str(state.get("client_id") or env.get("AI_SERVICE_CLIENT_ID") or "").strip()
        refresh_token = str(state.get("refresh_token") or env.get("AI_SERVICE_REFRESH_TOKEN") or "").strip()
        access_token = str(state.get("access_token") or "").strip()
        try:
            expires_at = float(state.get("expires_at") or 0.0)
        except (TypeError, ValueError):
            expires_at = 0.0

        now = float(now_fn())
        if access_token and expires_at > now + 120.0:
            return access_token

        if not client_id or not refresh_token:
            return ""

        resource = str(
            state.get("resource") or env.get("AI_SERVICE_RESOURCE") or f"{base_url}/v1/tasks"
        ).strip()
        form = urllib.parse.urlencode(
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
                "resource": resource,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}/oauth/token",
            data=form,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
            method="POST",
        )
        http_open = opener or urllib.request.urlopen
        try:
            with http_open(req, timeout=20) as resp:
                payload = _decode_http_json(resp)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return ""

        if not isinstance(payload, dict):
            return ""
        new_access = str(payload.get("access_token") or "").strip()
        if not new_access or "\r" in new_access or "\n" in new_access:
            return ""
        new_refresh = str(payload.get("refresh_token") or refresh_token).strip()
        try:
            expires_in = max(60.0, float(payload.get("expires_in") or 3600.0))
        except (TypeError, ValueError):
            expires_in = 3600.0

        updated = {
            "client_id": client_id,
            "resource": resource,
            "access_token": new_access,
            "refresh_token": new_refresh,
            "expires_at": int(now + expires_in),
            "updated_at": int(now),
        }
        atomic_write_json(oauth_path, updated, mode=0o600)
        return new_access


def _unwrap_result(record: Mapping[str, Any]) -> dict[str, Any] | None:
    for key in ("result", "output", "data"):
        val = record.get(key)
        if isinstance(val, dict):
            return val
        if isinstance(val, str) and val.strip().startswith("{"):
            try:
                parsed = json.loads(val)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
    return None


def _resolve_gateway_url(env: Mapping[str, str] = os.environ) -> str:
    raw = str(env.get("AI_GATEWAY_URL") or "").strip().rstrip("/")
    if not raw:
        return ""
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return ""
    return raw


def _gateway_token_cache_path(env: Mapping[str, str] = os.environ) -> Path:
    custom = str(env.get("AI_GATEWAY_TOKEN_CACHE_PATH") or "").strip()
    return Path(custom).expanduser() if custom else DEFAULT_GATEWAY_TOKEN_PATH


def _parse_iso_epoch(raw: str) -> float:
    text = (raw or "").strip()
    if not text:
        return 0.0
    try:
        import datetime as dt

        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return dt.datetime.fromisoformat(text).timestamp()
    except Exception:
        return 0.0


def _resolve_gateway_token(
    gw_url: str,
    *,
    env: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] | None = None,
    now_fn: Callable[[], float] = time.time,
) -> str:
    """Return a valid Gateway short-lived JWT, minting via `/v1/token/machine` when `AI_GATEWAY_SECRET` is set."""
    direct = str(env.get("AI_GATEWAY_TOKEN") or "").strip()
    if direct and "\r" not in direct and "\n" not in direct:
        return direct

    secret = str(env.get("AI_GATEWAY_SECRET") or "").strip()
    if not secret or "\r" in secret or "\n" in secret:
        return ""
    caller_id = str(env.get("AI_GATEWAY_CALLER_ID") or "legal-advisor-assistant").strip() or "legal-advisor-assistant"
    cache_path = _gateway_token_cache_path(env)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(cache_path):
        state = _load_oauth_state(cache_path)
        cached_tok = str(state.get("token") or "").strip()
        try:
            exp = float(state.get("expires_at") or 0.0)
        except (TypeError, ValueError):
            exp = 0.0
        now = float(now_fn())
        if cached_tok and state.get("caller_id") == caller_id and state.get("url") == gw_url and exp > now + 120.0:
            return cached_tok

        req = urllib.request.Request(
            f"{gw_url}/v1/token/machine",
            data=b"{}",
            headers={
                "Authorization": f"Bearer {secret}",
                "X-Caller-Id": caller_id,
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
            method="POST",
        )
        http_open = opener or urllib.request.urlopen
        try:
            with http_open(req, timeout=20) as resp:
                payload = _decode_http_json(resp)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return ""
        if not isinstance(payload, dict):
            return ""
        tok = str(payload.get("token") or "").strip()
        if not tok or "\r" in tok or "\n" in tok:
            return ""
        exp_ts = _parse_iso_epoch(str(payload.get("expires_at") or "")) or (now + 3300.0)
        atomic_write_json(
            cache_path,
            {
                "url": gw_url,
                "caller_id": caller_id,
                "token": tok,
                "expires_at": int(exp_ts),
                "updated_at": int(now),
            },
            mode=0o600,
        )
        return tok


def _call_gateway_chat_json(
    objective: str,
    output_schema: dict[str, Any],
    *,
    image_path: Path | None = None,
    scenario: str = "",
    cropped_captcha: bool | None = None,
    allow_text_fallback: bool = True,
    timeout_seconds: int = 30,
    env: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any] | None:
    """Call the centralized AI Gateway OpenAI-compatible endpoint (`POST /v1/chat/completions`)."""
    gw_url = _resolve_gateway_url(env)
    if not gw_url:
        return None
    gw_token = _resolve_gateway_token(gw_url, env=env, opener=opener)
    if not gw_token:
        return None

    has_image = image_path is not None and image_path.is_file()
    raw_scenario = scenario.strip()
    is_strict_image_ocr = _is_captcha_scenario(raw_scenario)
    can_use_free_captcha = (
        is_strict_image_ocr
        and has_image
        and _is_safe_cropped_captcha_image(image_path, cropped_hint=cropped_captcha, objective=objective)
    )
    if is_strict_image_ocr:
        model_scenario = "captcha" if can_use_free_captcha else "vision"
        if has_image and not can_use_free_captcha:
            _log_diag("ai_gateway", "captcha_crop_guard_rejected route=vision")
    else:
        model_scenario = ("vision" if has_image else "cheap_text") if not raw_scenario else raw_scenario

    total_budget = max(1.0, min(180.0, float(timeout_seconds)))
    deadline = time.monotonic() + total_budget

    # Reserve the final $1.00/month strictly for CAPTCHA recognition; planning skips gateway below reserve.
    if not is_strict_image_ocr:
        allowed, rem_usd = gateway_budget_allows_planning(
            gw_url,
            gw_token=gw_token,
            timeout_seconds=min(10.0, max(1.0, deadline - time.monotonic())),
            env=env,
            opener=opener,
        )
        if not allowed:
            rem_label = f"{rem_usd:.4f}" if rem_usd is not None else "unknown"
            _log_diag("ai_gateway", f"skip_low_budget scenario={model_scenario} remaining_usd={rem_label}")
            return None
        gw_token = _resolve_gateway_token(gw_url, env=env, opener=opener) or gw_token

    if has_image and image_path is not None:
        encoded = _encode_inline_image(image_path)
        if encoded is None:
            return None
        mime, image_b64 = encoded
        content: Any = [
            {"type": "text", "text": objective},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{image_b64}"}},
        ]
    else:
        content = objective

    # Closed object schemas can use strict json_schema; open/generic schemas use json_object
    use_strict = (
        isinstance(output_schema, dict)
        and output_schema.get("type") == "object"
        and output_schema.get("additionalProperties") is False
        and isinstance(output_schema.get("properties"), dict)
    )
    resp_format: dict[str, Any] = (
        {"type": "json_schema", "json_schema": {"name": "legal_advisor_result", "schema": output_schema, "strict": True}}
        if use_strict
        else {"type": "json_object"}
    )

    body = {
        "model": model_scenario,
        "messages": [{"role": "user", "content": content}],
        "max_tokens": 800,
        "response_format": resp_format,
        "stream": False,
    }
    http_open = opener or urllib.request.urlopen
    is_default_opener = (opener is None or opener is urllib.request.urlopen) and not hasattr(http_open, "_mock_name")
    scenarios = [model_scenario]
    if is_strict_image_ocr and model_scenario == "captcha":
        scenarios.append("vision")
    elif has_image and model_scenario == "vision" and allow_text_fallback and not is_strict_image_ocr:
        scenarios.append("cheap_text")

    data: Any = None
    used_scenario = model_scenario
    resp_headers_meta: dict[str, str] = {}
    for idx, cur_scenario in enumerate(scenarios):
        if time.monotonic() >= deadline - 0.1:
            break
        if is_default_opener and _QUOTA_EXHAUSTED_UNTIL.get((gw_url, cur_scenario), 0.0) > time.monotonic():
            if idx + 1 < len(scenarios):
                _log_diag("ai_gateway", f"skip_quota_exhausted scenario={cur_scenario}->{scenarios[idx + 1]}")
                continue
            return None
        cur_content = content if (has_image and cur_scenario in {"captcha", "vision"}) else objective
        cur_body = {
            **body,
            "model": cur_scenario,
            "messages": [{"role": "user", "content": cur_content}],
        }
        allow_fallback = False
        for attempt in range(3):
            remaining = deadline - time.monotonic()
            if remaining <= 0.1:
                allow_fallback = False
                break
            req_timeout = max(0.5, remaining)
            req = urllib.request.Request(
                f"{gw_url}/v1/chat/completions",
                data=json.dumps(cur_body).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {gw_token}",
                    "Content-Type": "application/json",
                    "User-Agent": USER_AGENT,
                },
                method="POST",
            )
            try:
                with http_open(req, timeout=req_timeout) as resp:
                    headers = getattr(resp, "headers", None)
                    if headers is not None and hasattr(headers, "get"):
                        resp_headers_meta = {
                            "vendor": str(headers.get("x-gateway-vendor") or "").strip(),
                            "model": str(headers.get("x-gateway-model") or "").strip(),
                            "fallback": str(headers.get("x-gateway-fallback") or "").strip(),
                        }
                    data = _decode_http_json(resp)
                    used_scenario = cur_scenario
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and attempt == 0 and not str(env.get("AI_GATEWAY_TOKEN") or "").strip():
                    if deadline - time.monotonic() <= 0.2:
                        break
                    _evict_gateway_token_cache(env)
                    gw_token = _resolve_gateway_token(gw_url, env=env, opener=opener)
                    if gw_token:
                        continue
                if exc.code == 403 and cur_scenario == "captcha" and idx + 1 < len(scenarios):
                    err_text = ""
                    try:
                        err_text = exc.read(2048).decode("utf-8", errors="ignore").lower()
                    except Exception:
                        err_text = ""
                    if not err_text or "policy_denied" in err_text or "not_found" in err_text or "unknown" in err_text:
                        allow_fallback = True
                        _log_diag("ai_gateway", "captcha_policy_denied fallback=vision")
                        break
                if exc.code in {429, 500, 502, 503, 504}:
                    allow_fallback = True
                    err_text = ""
                    if exc.code == 429:
                        try:
                            err_text = exc.read(2048).decode("utf-8", errors="ignore").lower()
                        except Exception:
                            err_text = ""
                    if "quota_exhausted" in err_text:
                        if is_default_opener:
                            _QUOTA_EXHAUSTED_UNTIL[(gw_url, cur_scenario)] = time.monotonic() + 600.0
                        _log_diag("ai_gateway", f"quota_exhausted scenario={cur_scenario}")
                        break
                    if attempt < 2:
                        delay = 0.01 if opener is not None else (1.2 if attempt == 0 else 2.5)
                        if opener is None and exc.headers is not None:
                            ra = str(exc.headers.get("Retry-After") or "").strip()
                            if ra.isdigit():
                                delay = max(0.5, min(4.0, float(ra)))
                        rem_after = deadline - time.monotonic()
                        if rem_after - delay <= 0.2:
                            break
                        time.sleep(delay)
                        continue
                _log_diag("ai_gateway", f"chat_failed scenario={cur_scenario} http={exc.code}")
                break
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
                allow_fallback = (deadline - time.monotonic()) > 0.2
                if attempt == 0 and isinstance(exc, (urllib.error.URLError, TimeoutError)):
                    delay = 0.01 if opener is not None else 1.0
                    if (deadline - time.monotonic()) - delay > 0.2:
                        time.sleep(delay)
                        continue
                _log_diag("ai_gateway", f"chat_failed scenario={cur_scenario} err={type(exc).__name__}")
                break
        if isinstance(data, dict) or not allow_fallback or time.monotonic() >= deadline - 0.1:
            break
        if idx + 1 < len(scenarios):
            _log_diag("ai_gateway", f"fallback scenario={cur_scenario}->{scenarios[idx + 1]}")
    if not isinstance(data, dict):
        return None
    gw_body_meta = data.get("gateway") if isinstance(data.get("gateway"), dict) else {}
    meta_record = {
        "scenario": used_scenario,
        "caller_scenario": raw_scenario or used_scenario,
        "vendor": resp_headers_meta.get("vendor") or str(gw_body_meta.get("vendor") or "").strip(),
        "model": resp_headers_meta.get("model") or str(gw_body_meta.get("model") or "").strip(),
        "fallback": resp_headers_meta.get("fallback") or str(gw_body_meta.get("fallback") if "fallback" in gw_body_meta else ""),
        "status": 200,
        "ts": int(time.time()),
    }
    _LAST_GATEWAY_META.clear()
    _LAST_GATEWAY_META.update(meta_record)
    _log_diag("ai_gateway", f"ok scenario={used_scenario} vendor={meta_record['vendor'] or '-'}")
    if is_default_opener:
        _record_gateway_usage(meta_record, env=env)
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    msg = choices[0].get("message") if isinstance(choices[0], dict) else None
    text = str((msg or {}).get("content") or "").strip() if isinstance(msg, dict) else ""
    if not text:
        return None
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        start, end = text.find("{"), text.rfind("}")
        if 0 <= start < end:
            try:
                parsed = json.loads(text[start : end + 1])
                return parsed if isinstance(parsed, dict) else None
            except Exception:
                return None
        return None


def call_task_json(
    objective: str,
    output_schema: dict[str, Any],
    *,
    image_path: Path | None = None,
    scenario: str = "",
    cropped_captcha: bool | None = None,
    allow_text_fallback: bool = True,
    complexity: str = "simple",
    timeout_seconds: int = 30,
    env: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] | None = None,
    _deadline: float | None = None,
) -> dict[str, Any] | None:
    """Call centralized AI Gateway first (`AI_GATEWAY_URL`), falling back to `/v1/tasks`."""
    total_budget = max(4, min(180, int(timeout_seconds)))
    shared_deadline = _deadline if _deadline is not None else (time.monotonic() + float(total_budget))
    gw_budget = max(4, int(shared_deadline - time.monotonic()))
    gw_res = _call_gateway_chat_json(
        objective,
        output_schema,
        image_path=image_path,
        scenario=scenario,
        cropped_captcha=cropped_captcha,
        allow_text_fallback=allow_text_fallback,
        timeout_seconds=gw_budget,
        env=env,
        opener=opener,
    )
    if gw_res is not None:
        return gw_res

    remaining = shared_deadline - time.monotonic()
    if remaining <= 1.0:
        return None

    base_url = _resolve_base_url(env)
    if not base_url:
        return None
    token = resolve_bearer_token(base_url, env=env, opener=opener)
    if not token:
        return None

    has_image = image_path is not None and image_path.is_file()
    materials: list[dict[str, Any]] = []
    if has_image and image_path is not None:
        encoded = _encode_inline_image(image_path)
        if encoded is None:
            return None
        mime, image_b64 = encoded
        materials.append({"type": "image", "mime_type": mime, "base64": image_b64})

    resolved_scenario = (
        scenario.strip()
        or (
            str(env.get("AI_SERVICE_VISION_SCENARIO") or env.get("AI_SERVICE_CAPTCHA_SCENARIO") or "").strip()
            if has_image
            else str(env.get("AI_SERVICE_TEXT_SCENARIO") or "").strip()
        )
    )
    resolved_complexity = str(complexity or "simple").strip().lower()
    if resolved_complexity not in {"simple", "standard", "complex"}:
        resolved_complexity = "simple"
    timeout_sec = max(5, min(180, int(shared_deadline - time.monotonic())))

    body: dict[str, Any] = {
        "mode": "api",
        "objective": objective,
        "materials": materials,
        "output_schema": output_schema,
        "timeout_seconds": timeout_sec,
    }
    if resolved_scenario:
        body["scenario"] = resolved_scenario
        body["complexity"] = resolved_complexity
    else:
        body["profile"] = str(env.get("AI_SERVICE_PROFILE") or "default").strip() or "default"
        model = str(env.get("AI_SERVICE_MODEL") or "").strip()
        if model:
            body["model"] = model

    http_open = opener or urllib.request.urlopen
    idem_key = f"la-{uuid.uuid4().hex}"
    record: Any = None
    for attempt in range(2):
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Idempotency-Key": idem_key,
            "User-Agent": USER_AGENT,
        }
        req = urllib.request.Request(
            f"{base_url}/v1/tasks",
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with http_open(req, timeout=timeout_sec) as resp:
                record = _decode_http_json(resp)
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and attempt == 0 and not str(env.get("AI_SERVICE_TOKEN") or env.get("PERSONAL_AI_SERVICE_TOKEN") or "").strip():
                _evict_oauth_access_token(env)
                token = resolve_bearer_token(base_url, env=env, opener=opener)
                if token:
                    continue
            return None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return None

    if not isinstance(record, dict):
        return None

    status = str(record.get("status") or "").strip().lower()
    task_id = str(record.get("id") or record.get("task_id") or "").strip()
    terminal_fail = {"failed", "cancelled", "invalid_output", "outcome_unknown"}
    if status == "completed":
        return _unwrap_result(record)
    if status in terminal_fail or not task_id:
        return None

    deadline = min(shared_deadline, time.monotonic() + float(timeout_sec))
    poll_headers = {"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT}
    while time.monotonic() < deadline:
        time.sleep(min(1.5, max(0.2, deadline - time.monotonic())))
        poll_req = urllib.request.Request(f"{base_url}/v1/tasks/{task_id}", headers=poll_headers, method="GET")
        try:
            with http_open(poll_req, timeout=min(15, max(2, int(deadline - time.monotonic())))) as resp:
                record = _decode_http_json(resp)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return None
        if not isinstance(record, dict):
            return None
        status = str(record.get("status") or "").strip().lower()
        if status == "completed":
            return _unwrap_result(record)
        if status in terminal_fail:
            return None
    return None


def call_gemini_direct_json(
    prompt: str,
    *,
    image_path: Path | None = None,
    model: str = "",
    endpoint: str = "",
    timeout_seconds: int = 30,
    env: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] | None = None,
    diag_tag: str = "ai_service_client",
) -> dict[str, Any] | None:
    """Direct Gemini REST JSON fallback reusing _encode_inline_image() and sanitized diagnostics."""
    key = str(env.get("GEMINI_API_KEY") or env.get("CAPTCHA_GEMINI_API_KEY") or "").strip()
    if not key:
        return None
    resolved_model = (
        str(model or "").strip()
        or str(env.get("CAPTCHA_GEMINI_MODEL") or "").strip()
        or DEFAULT_GEMINI_VISION_MODEL
    )
    resolved_endpoint = (
        str(endpoint or "").strip()
        or str(env.get("CAPTCHA_GEMINI_ENDPOINT") or "").strip()
        or f"https://generativelanguage.googleapis.com/v1beta/models/{resolved_model}:generateContent"
    )
    parsed_ep = urllib.parse.urlsplit(resolved_endpoint)
    if parsed_ep.scheme != "https" or not parsed_ep.hostname or parsed_ep.username or parsed_ep.password:
        _log_diag(diag_tag, "gemini_failed invalid_endpoint_scheme")
        return None
    parts: list[dict[str, Any]] = [{"text": prompt}]
    if image_path is not None and image_path.is_file():
        encoded = _encode_inline_image(image_path)
        if encoded is None:
            return None
        mime, image_b64 = encoded
        parts.append({"inline_data": {"mime_type": mime, "data": image_b64}})
    req = urllib.request.Request(
        resolved_endpoint,
        data=json.dumps({"contents": [{"parts": parts}]}).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": key},
        method="POST",
    )
    http_open = opener or urllib.request.urlopen
    try:
        with http_open(req, timeout=max(5, min(180, int(timeout_seconds)))) as resp:
            data = _decode_http_json(resp)
    except urllib.error.HTTPError as exc:
        _log_diag(diag_tag, f"gemini_failed model={resolved_model} http={exc.code}")
        return None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        _log_diag(diag_tag, f"gemini_failed model={resolved_model} err={type(exc).__name__}")
        return None

    chunks: list[str] = []
    for cand in (data.get("candidates") or []) if isinstance(data, dict) else []:
        content = cand.get("content") if isinstance(cand, dict) else None
        for part in (content.get("parts") or []) if isinstance(content, dict) else []:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                chunks.append(part["text"])
    raw = "".join(chunks).strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    start, end = raw.find("{"), raw.rfind("}")
    if 0 <= start < end:
        try:
            parsed = json.loads(raw[start : end + 1])
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None
    return None


def _resolve_agy_planner_model(requested: str, env: Mapping[str, str]) -> str:
    cand = str(requested or "").strip()
    if cand and not cand.startswith(("gemini-1.", "gemini-2.", "gemini-3.5-")) and cand not in {"vision", "cheap_text"}:
        return cand
    return str(env.get("AI_AGY_PLANNER_MODEL") or DEFAULT_AGY_PLANNER_MODEL).strip() or DEFAULT_AGY_PLANNER_MODEL


def _parse_json_dict_text(raw: str) -> dict[str, Any] | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            parsed = json.loads(text[start : end + 1])
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None
    return None


def call_agy_cli_json(
    prompt: str,
    *,
    image_path: Path | None = None,
    scenario: str = "",
    model: str = "",
    timeout_seconds: int = 35,
    env: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] | None = None,
    diag_tag: str = "ai_service_client",
) -> dict[str, Any] | None:
    """Sandboxed, zero-command/zero-write local `agy` CLI JSON fallback when AI Gateway & REST keys are unavailable."""
    if _is_captcha_scenario(scenario):
        return None
    if str(env.get("ADVISOR_BROKER_SOCKET") or "") == "/run/legal-broker/s":
        return None
    mode = str(env.get("AI_AGY_PLANNER") or env.get("AI_AGY_FALLBACK") or "auto").strip().lower()
    if mode in {"0", "false", "off", "no"}:
        return None
    http_open = opener or urllib.request.urlopen
    is_default_opener = (opener is None or opener is urllib.request.urlopen) and not hasattr(http_open, "_mock_name")
    if mode != "force":
        if str(env.get("GITHUB_ACTIONS") or os.environ.get("GITHUB_ACTIONS") or "").strip().lower() == "true":
            return None
        home = Path.home()
        if not is_default_opener or home.name.startswith("advisor-test-home-") or not (home / ".gemini").is_dir():
            return None

    import shutil
    import agent_launcher

    agy_bin = str(env.get("AGY_BIN") or "").strip()
    if not agy_bin:
        default_bin = Path.home() / ".local/bin/agy"
        agy_bin = shutil.which("agy") or (str(default_bin) if default_bin.is_file() else "")
    if not agy_bin or (mode != "force" and not (Path(agy_bin).is_file() or shutil.which(agy_bin))):
        return None

    resolved_model = _resolve_agy_planner_model(model, env)
    ws = Path(str(env.get("ADVISOR_WORKSPACE") or agent_launcher.workdir())).expanduser()
    staged_shot: Path | None = None
    allow_rules: list[str] = []
    full_prompt = (
        "【单步结构化JSON推理：严禁执行任何终端命令、严禁读写或修改工作区文件、严禁调用浏览器工具】\n"
        "请直接根据下方提供的网页控件清单与上下文推理，只输出一行合法 JSON（不要 Markdown 代码块）：\n"
        + prompt
    )
    try:
        if image_path is not None and image_path.is_file():
            encoded = _encode_inline_image(image_path)
            if encoded is not None:
                mime, b64_data = encoded
                ext = ".jpg" if "jpeg" in mime else ".png"
                stage_dir = ws / "outbound" / "ops" / "_planner"
                stage_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                staged_shot = stage_dir / f"som_{uuid.uuid4().hex}{ext}"
                staged_shot.write_bytes(base64.b64decode(b64_data))
                try:
                    os.chmod(staged_shot, 0o600)
                except OSError:
                    pass
                allow_rules.append(f"read_file({stage_dir})")
                full_prompt = (
                    "【单步结构化JSON推理：严禁执行任何命令或修改任何文件】\n"
                    f"优先直接根据下方 DOM 控件清单输出一行合法 JSON；仅当 DOM 控件不足以定位目标时才可调用 read_file 查看标注截图 {staged_shot}，随后立即只输出一行合法 JSON：\n"
                    + prompt
                )

        settings_json = json.dumps(
            {
                "permissions": {
                    "allow": allow_rules,
                    "deny": ["command(*)", "write_file(*)", "edit_file(*)", "mcp(*)"],
                }
            },
            ensure_ascii=False,
        )
        cmd = [
            agy_bin,
            "-p",
            full_prompt,
            "--output-format",
            "json",
            "--model",
            resolved_model,
            "--disable-slash-commands",
            "--settings",
            settings_json,
        ]
        budget = max(5, min(90, int(timeout_seconds)))
        rc, stdout, _ = agent_launcher.run(cmd, None, budget, reminder=True, background=True)
        if rc != 0 or not stdout:
            _log_diag(diag_tag, f"agy_fallback_failed model={resolved_model} rc={rc}")
            return None
        reply_text = ""
        for ln in reversed([line.strip() for line in stdout.splitlines() if line.strip()]):
            if ln.startswith("{") and ln.endswith("}"):
                try:
                    env_obj = json.loads(ln)
                    if isinstance(env_obj, dict) and "response" in env_obj:
                        reply_text = str(env_obj.get("response") or "")
                        break
                except Exception:
                    continue
        parsed = _parse_json_dict_text(reply_text or stdout)
        if parsed is None:
            _log_diag(diag_tag, f"agy_fallback_non_json model={resolved_model}")
        return parsed
    except Exception as exc:
        _log_diag(diag_tag, f"agy_fallback_err model={resolved_model} err={type(exc).__name__}")
        return None
    finally:
        if staged_shot is not None:
            try:
                staged_shot.unlink(missing_ok=True)
            except OSError:
                pass


def _agy_planner_budget(total_budget: int, *, has_fallback: bool) -> int:
    """Reserve a fallback slice for gateway/direct calls even on short (10-19s) planning budgets."""
    if not has_fallback:
        return max(5, min(90, int(total_budget)))
    reserve = min(10, max(4, int(total_budget) // 3))
    return max(5, min(90, int(total_budget) - reserve))


def call_unified_json(
    prompt: str,
    output_schema: dict[str, Any],
    *,
    image_path: Path | None = None,
    scenario: str = "",
    cropped_captcha: bool | None = None,
    complexity: str = "simple",
    gemini_model: str = "",
    gemini_endpoint: str = "",
    timeout_seconds: int = 30,
    env: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] | None = None,
    diag_tag: str = "ai_service_client",
) -> dict[str, Any] | None:
    """Canonical AI JSON chain: planning prefers local sandboxed `agy` then gateway (>= $1 reserve); `ocr_captcha` uses gateway only."""
    total_budget = max(10, min(180, int(timeout_seconds)))
    shared_deadline = time.monotonic() + float(total_budget)
    is_captcha = _is_captcha_scenario(scenario)

    if not is_captcha:
        has_fallback = bool(
            _resolve_gateway_url(env)
            or _resolve_base_url(env)
            or str(env.get("GEMINI_API_KEY") or env.get("CAPTCHA_GEMINI_API_KEY") or "").strip()
        )
        agy_budget = _agy_planner_budget(total_budget, has_fallback=has_fallback)
        planner = None
        try:
            import agent_runners  # noqa: PLC0415

            planner = agent_runners.resolve_planner_runner(env=env)
        except Exception:
            planner = None
        if planner is not None:
            planner_res = planner.run_json(
                prompt,
                image_path=image_path,
                timeout_seconds=agy_budget,
                model_override=gemini_model or None,
                opener=opener,
            )
            if isinstance(planner_res, dict):
                return planner_res
        else:
            agy_res = call_agy_cli_json(
                prompt,
                image_path=image_path,
                scenario=scenario,
                model=gemini_model,
                timeout_seconds=agy_budget,
                env=env,
                opener=opener,
                diag_tag=diag_tag,
            )
            if isinstance(agy_res, dict):
                return agy_res

    remaining = shared_deadline - time.monotonic()
    if remaining > 1.0:
        res = call_task_json(
            prompt,
            output_schema,
            image_path=image_path,
            scenario=scenario,
            cropped_captcha=cropped_captcha,
            allow_text_fallback=not is_captcha,
            complexity=complexity,
            timeout_seconds=max(5, int(remaining)),
            env=env,
            opener=opener,
            _deadline=shared_deadline,
        )
        if isinstance(res, dict):
            return res

    remaining = shared_deadline - time.monotonic()
    if remaining > 1.0:
        direct = call_gemini_direct_json(
            prompt,
            image_path=image_path,
            model=gemini_model,
            endpoint=gemini_endpoint,
            timeout_seconds=max(5, int(remaining)),
            env=env,
            opener=opener,
            diag_tag=diag_tag,
        )
        if isinstance(direct, dict):
            return direct
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Inspect AI Gateway OAuth client status (never prints tokens)")
    ap.add_argument("--status", action="store_true", help="Print non-sensitive configuration status")
    ap.add_argument("--usage", action="store_true", help="Print trailing 24h local gateway call counts")
    args = ap.parse_args(argv)
    if args.usage:
        print(json.dumps(summarize_gateway_usage(hours=24.0, env=os.environ), ensure_ascii=False))
        return 0
    if args.status:
        base_url = _resolve_base_url(os.environ)
        oauth_path = _oauth_store_path(os.environ)
        state = _load_oauth_state(oauth_path)
        has_direct = bool(str(os.environ.get("AI_SERVICE_TOKEN") or "").strip())
        has_refresh = bool(state.get("refresh_token") or os.environ.get("AI_SERVICE_REFRESH_TOKEN"))
        exp = float(state.get("expires_at") or 0.0)
        print(
            json.dumps(
                {
                    "configured": bool(base_url and (has_direct or has_refresh)),
                    "has_url": bool(base_url),
                    "auth_mode": "bearer_env" if has_direct else ("oauth_refresh" if has_refresh else "none"),
                    "access_token_valid": bool(state.get("access_token") and exp > time.time() + 120.0),
                },
                ensure_ascii=False,
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
