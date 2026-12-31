"""Owner-private authentication data must not enter the advisor CLI output."""
import json
import os
from pathlib import Path
import re

from login_sites import REFUSAL

_LINK = re.compile(r"""https?://[^\s"'<>]*?/\?token=[^\s"'<>]+""")
_PRIVATE_KEYS = {"takeover_url", "takeover_link", "qr_path", "auth_screenshot", "captcha_screenshot"}


def auth_status(result):
    public = {key: result[key] for key in ("ok", "status", "channel", "method", "auth_method",
                                           "confirmed", "receipt_no", "not_submitted") if key in result}
    if REFUSAL in (result.get("errors") or ()):
        public["notice"] = REFUSAL
    import chat_login
    return public | chat_login.outcome(result)


def public_error(cmd, exc):
    if cmd in {"login", "login-takeover", "web-login", "prefill-takeover", "prefill-submit", "prefill-submit-sms"}:
        return "验证或提交未完成，请核对待办和登录状态。"
    return str(exc)


def _public(value, auth=False):
    if isinstance(value, list):
        return [_public(item, auth) for item in value]
    if isinstance(value, str):
        return _LINK.sub("（接管链接已隐藏）", value)
    if not isinstance(value, dict):
        return value
    auth = auth or "auth_method" in value or str(value.get("status", "")).startswith("AUTH_")
    result = {}
    for key, item in value.items():
        private = auth or key.startswith(("auth", "captcha", "qr", "sms", "takeover"))
        if "screenshot" in key and isinstance(item, str):
            private = private or bool(re.search(r"(?:^|_)(?:captcha|login|qr|sms|sso|takeover_start)(?:_|\.)",
                                                Path(item).name, re.I))
        if key in _PRIVATE_KEYS or (private and ("screenshot" in key or key in {"url", "path"})):
            continue
        result[key] = _public(item, private)
    return result


def broker_view(value):
    return _without_codes(value) if os.getenv("ADVISOR_BROKERED") == "1" else value


def _without_codes(value):
    if isinstance(value, dict):
        private = {"confirm_code", "retired_codes", "card_text", "batch_card_text", "otp", "sms_code"}
        return {k: _without_codes(v) for k, v in value.items() if k not in private}
    if isinstance(value, list):
        return [_without_codes(v) for v in value]
    return value


def print_result(value, *, review_screenshot=False):
    result = _public(broker_view(value))
    if review_screenshot and value.get("screenshot"):
        result["screenshot"] = _public(value["screenshot"])
    print(json.dumps(result, ensure_ascii=False, indent=2))
