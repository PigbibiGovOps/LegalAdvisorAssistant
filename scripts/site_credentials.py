#!/usr/bin/env python3
"""Encrypted 0600 local credential vault for auto-registered official *.gov.cn portals.

Invariants:
  1. Only exact HTTPS `*.gov.cn` origins (`login_permissions.official`) may store or
     auto-generate credentials here; non-government domains are hard-refused.
  2. Generated passwords are staged (`status='staged'`) to disk with 0600 permissions
     and Fernet encryption BEFORE clicking any registration submit button, preventing
     credential loss if the browser or network drops right after submission.
  3. Plaintext passwords never appear in logs, exceptions, or unencrypted JSON fields.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import string
import time
from pathlib import Path
from typing import Any

import login_permissions as permissions
from io_utils import atomic_write_json, atomic_write_text, file_lock
from trusted_runtime import private_dir

try:
    from cryptography.fernet import Fernet, InvalidToken
except ImportError:  # pragma: no cover
    Fernet = None  # type: ignore[assignment]
    InvalidToken = Exception  # type: ignore[assignment]


def _vault_path() -> Path:
    custom = os.environ.get("SITE_CREDENTIALS_FILE", "").strip()
    return Path(custom).expanduser() if custom else (private_dir() / "site_credentials.json")


def _key_path() -> Path:
    custom = os.environ.get("SITE_CREDENTIALS_KEY_FILE", "").strip()
    return Path(custom).expanduser() if custom else (private_dir() / "site_credentials.key")


def _ensure_key() -> bytes:
    kp = _key_path()
    kp.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(kp):
        if kp.is_file():
            raw = kp.read_text(encoding="ascii").strip().encode("ascii")
            if raw:
                return raw
        key_bytes = Fernet.generate_key() if Fernet is not None else base64.urlsafe_b64encode(secrets.token_bytes(32))
        atomic_write_text(kp, key_bytes.decode("ascii"))
        try:
            os.chmod(kp, 0o600)
        except OSError:
            pass
        return key_bytes


def _encrypt(plaintext: str) -> str:
    key = _ensure_key()
    data = plaintext.encode("utf-8")
    if Fernet is not None:
        return "fernet:" + Fernet(key).encrypt(data).decode("ascii")
    nonce = secrets.token_bytes(16)
    stream = hashlib.pbkdf2_hmac("sha256", key, nonce, 100_000, dklen=len(data))
    cipher = bytes(a ^ b for a, b in zip(data, stream))
    mac = hmac.new(key, nonce + cipher, hashlib.sha256).digest()
    return "pbkdf2:" + base64.urlsafe_b64encode(nonce + mac + cipher).decode("ascii")


def _decrypt(token: str) -> str:
    if not token:
        return ""
    key = _ensure_key()
    if token.startswith("fernet:") and Fernet is not None:
        try:
            return Fernet(key).decrypt(token[len("fernet:"):].encode("ascii")).decode("utf-8")
        except InvalidToken:
            return ""
    if token.startswith("pbkdf2:"):
        try:
            blob = base64.urlsafe_b64decode(token[len("pbkdf2:"):].encode("ascii"))
            nonce, mac, cipher = blob[:16], blob[16:48], blob[48:]
            expected = hmac.new(key, nonce + cipher, hashlib.sha256).digest()
            if not hmac.compare_digest(mac, expected):
                return ""
            stream = hashlib.pbkdf2_hmac("sha256", key, nonce, 100_000, dklen=len(cipher))
            return bytes(a ^ b for a, b in zip(cipher, stream)).decode("utf-8")
        except Exception:
            return ""
    return ""


def _read_store() -> dict[str, Any]:
    vp = _vault_path()
    if not vp.is_file():
        return {"version": 1, "sites": {}}
    try:
        data = json.loads(vp.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("sites"), dict):
            return data
    except Exception:
        pass
    return {"version": 1, "sites": {}}


def _write_store(data: dict[str, Any]) -> None:
    vp = _vault_path()
    vp.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(vp, data)
    try:
        os.chmod(vp, 0o600)
    except OSError:
        pass


def require_official_gov_origin(url_or_origin: str) -> str:
    orig = permissions.origin(str(url_or_origin or "").strip())
    if not permissions.official(orig):
        raise ValueError("仅允许为官方 https://*.gov.cn 政务站点托管账号凭据")
    return orig


def generate_gov_password(length: int = 14) -> str:
    """Generate a strong password satisfying standard *.gov.cn complexity checks."""
    length = max(12, min(20, int(length)))
    upper = string.ascii_uppercase.replace("I", "").replace("O", "")
    lower = string.ascii_lowercase.replace("l", "").replace("o", "")
    digits = "23456789"
    symbols = "@#"
    chars = [
        secrets.choice(upper),
        secrets.choice(upper),
        secrets.choice(lower),
        secrets.choice(lower),
        secrets.choice(digits),
        secrets.choice(digits),
        secrets.choice(symbols),
    ]
    pool = upper + lower + digits
    while len(chars) < length:
        chars.append(secrets.choice(pool))
    sys_rng = secrets.SystemRandom()
    sys_rng.shuffle(chars)
    # Many legacy portals require starting with an ASCII letter.
    if chars[0] not in (upper + lower):
        for idx, ch in enumerate(chars):
            if ch in (upper + lower):
                chars[0], chars[idx] = chars[idx], chars[0]
                break
    return "".join(chars)


def stage_credentials(
    url_or_origin: str,
    *,
    account: str,
    password: str,
    phone: str = "",
    site_name: str = "",
) -> dict[str, Any]:
    """Encrypt and atomically persist credentials BEFORE clicking Register."""
    orig = require_official_gov_origin(url_or_origin)
    acc = str(account or "").strip()
    pwd = str(password or "")
    ph = str(phone or "").strip()
    if not acc or not pwd:
        raise ValueError("托管凭据缺少账号或密码")
    now = int(time.time())
    vp = _vault_path()
    vp.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(vp):
        store = _read_store()
        existing = store["sites"].get(orig) or {}
        entry: dict[str, Any] = dict(existing)
        entry.update(
            {
                "origin": orig,
                "site_name": str(site_name or existing.get("site_name") or orig[8:])[:80],
                "staged_account": acc,
                "staged_password_enc": _encrypt(pwd),
                "staged_phone": ph or str(existing.get("phone") or ""),
                "staged_at": now,
                "updated_at": now,
            }
        )
        if not entry.get("status"):
            entry["status"] = "staged"
        store["sites"][orig] = entry
        _write_store(store)
    return {"origin": orig, "status": entry["status"], "staged_at": now}


def activate_credentials(url_or_origin: str, *, account: str = "") -> dict[str, Any]:
    """Promote staged registration credentials to active after portal confirmation."""
    orig = require_official_gov_origin(url_or_origin)
    now = int(time.time())
    vp = _vault_path()
    vp.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(vp):
        store = _read_store()
        entry = store["sites"].get(orig)
        if not isinstance(entry, dict):
            raise ValueError("未找到该站点的预托管注册凭据")
        final_acc = str(account or entry.get("staged_account") or entry.get("account") or "").strip()
        enc_pwd = str(entry.get("staged_password_enc") or entry.get("password_enc") or "")
        if not final_acc or not enc_pwd:
            raise ValueError("预托管凭据不完整，无法激活")
        entry["account"] = final_acc
        entry["password_enc"] = enc_pwd
        entry["phone"] = str(entry.get("staged_phone") or entry.get("phone") or "")
        entry["status"] = "active"
        entry["activated_at"] = now
        entry["updated_at"] = now
        entry.pop("staged_account", None)
        entry.pop("staged_password_enc", None)
        entry.pop("staged_phone", None)
        store["sites"][orig] = entry
        _write_store(store)
    return {"origin": orig, "status": "active", "activated_at": now}


def get_active_credentials(url_or_origin: str, *, include_recent_staged: bool = True) -> tuple[str, str, str]:
    """Return (account, password, phone) for a verified *.gov.cn origin if stored."""
    orig = permissions.origin(str(url_or_origin or "").strip())
    if not permissions.official(orig):
        return ("", "", "")
    store = _read_store()
    entry = (store.get("sites") or {}).get(orig)
    if not isinstance(entry, dict):
        return ("", "", "")
    if entry.get("status") == "active" and entry.get("account") and entry.get("password_enc"):
        pwd = _decrypt(str(entry["password_enc"]))
        if pwd:
            return (str(entry["account"]), pwd, str(entry.get("phone") or ""))
    if include_recent_staged and entry.get("staged_account") and entry.get("staged_password_enc"):
        staged_at = int(entry.get("staged_at") or 0)
        if time.time() - staged_at <= 86400:
            pwd = _decrypt(str(entry["staged_password_enc"]))
            if pwd:
                return (str(entry["staged_account"]), pwd, str(entry.get("staged_phone") or ""))
    return ("", "", "")


def has_saved_credentials(url_or_origin: str) -> bool:
    u, p, _ = get_active_credentials(url_or_origin)
    return bool(u and p)
