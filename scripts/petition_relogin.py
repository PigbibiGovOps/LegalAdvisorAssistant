"""One silent relogin for interactive petition reads."""
import channel_login
import sys
import time
from pathlib import Path

from trusted_runtime import private_cwd

RETRY_AFTER_SECONDS = 1800


def read_with_relogin(adapter, read, label):
    """Retry a read once after a silent login. Each login may send an SMS, so failures pause retries."""
    res = read()
    if res.get("ok") or res.get("status") != "AUTH_REQUIRED":
        return res
    key = "petition_guangdong" if adapter.is_guangdong_unified_portal else adapter.session_key
    if not channel_login.can_renew(key):
        return res
    failed = Path(private_cwd()) / ("petition-relogin-failed" if key == "petition_guangdong" else key + "-relogin-failed")
    if failed.exists() and time.time() - failed.stat().st_mtime < RETRY_AFTER_SECONDS:
        return res
    try:
        if adapter.authenticate_with_sms_or_telegram_captcha(allow_human_fallback=False).get("status") == "AUTH_OK":
            failed.unlink(missing_ok=True)
            return read()
    except Exception as exc:
        print(f"[advisor_ops] {label} silent relogin failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
    failed.touch()
    return res
