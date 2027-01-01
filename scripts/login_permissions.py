"""Host-side, single-use Telegram decisions for exact HTTPS origins."""
import json
import os
from pathlib import Path
import re
import secrets
import time
from urllib.parse import urlsplit

from io_utils import atomic_write_json, file_lock
from trusted_runtime import private_dir
from tg_client import best_effort, clear_buttons, tg_send_text


def origin(url):
    try:
        if re.search(r"[\x00-\x20\\\x7f]", url):
            return ""
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.scheme != "https" or parts.username is not None or not host or len(host) > 253:
            return ""
        if not all(re.fullmatch("[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split(".")):
            return ""
        if parts.port == 0 or parts.netloc.endswith(":"):
            return ""
        return "https://" + host + (f":{parts.port}" if parts.port not in (None, 443) else "")
    except ValueError:
        return ""


def official(value):
    return bool(value) and value == origin(value) and (value == "https://gov.cn" or value.endswith(".gov.cn"))


def _path():
    return private_dir() / "login-permissions.json"


def _read():
    try:
        return json.loads(_path().read_text())
    except FileNotFoundError:
        return {"grants": {}, "questions": {}}


def granted(value, account=""):
    accounts = _read()["grants"].get(value)
    return accounts is not None and (not account or account in accounts)


def permitted(value, account="", *, bound=False):
    if official(value) or bound:
        return value not in _read().get("revoked", [])
    return granted(value, account)


def revoke(host):
    value = origin("https://" + host)
    with file_lock(_path()):
        state = _read()
        state["questions"] = {k: q for k, q in state["questions"].items() if q["origin"] != value}
        state["grants"].pop(value, None)
        if value and value not in state.setdefault("revoked", []):
            state["revoked"].append(value)
        atomic_write_json(_path(), state)
    return f"好，以后登录 {host} 前我会先问你。"


def _owner_choice(cb, chat):
    sender = (cb.get("from") or {}).get("id", cb.get("sender"))
    configured = os.getenv("TELEGRAM_CHAT_ID", "")
    message_chat = ((cb.get("message") or {}).get("chat") or {}).get("id")
    if configured and all(str(actual) == configured for actual in (chat, sender, message_chat)):
        return re.fullmatch(r"control:site:(yes|no):([a-f0-9]{32})", cb.get("data", ""))
    return None


def _take_choice(ref, allow):
    with file_lock(_path()):
        state = _read()
        q = state["questions"].pop(ref, None)
        if not q:
            return None
        if q["expires"] <= time.time():
            q = None
        if q and allow:
            if q["origin"] in state.get("revoked", []):
                state["revoked"].remove(q["origin"])
            accounts = state["grants"].setdefault(q["origin"], [])
            if q["account"] and q["account"] not in accounts:
                accounts.append(q["account"])
        atomic_write_json(_path(), state)
        return q


def _waiting(q):
    if not q.get("pid"):
        return False
    try:
        os.kill(q["pid"], 0)
        return True
    except ProcessLookupError:
        return False


def callback(cb, chat, answer, clear, launch=None):
    match = _owner_choice(cb, chat)
    if not match:
        if answer and cb.get("id"):
            best_effort(answer, cb["id"], "这个按钮已失效。")
        return
    allow = match[1] == "yes"
    q = _take_choice(match[2], allow)
    message = "我接着办。" if allow else "这次先不登录。"
    if cb.get("id"):
        best_effort(answer, cb["id"], message if q else "这个按钮已经失效了。")
    if q and allow and launch and q.get("spec") and not _waiting(q):
        launch(q["spec"], q["followup"], q["prompt"])
    clear_buttons(clear, chat, cb["message"].get("message_id"))


DEFAULT_POST_LOGIN_RESUME_FILE = Path.home() / ".config/legal-advisor/post_login_resume.json"


def _post_login_resume_path(resume_file: Path | None = None) -> Path:
    if resume_file is not None:
        return resume_file
    raw = os.environ.get("POST_LOGIN_RESUME_FILE", "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_POST_LOGIN_RESUME_FILE


def _pending_prompt(spec):
    """Retain only the matching request when the bridge's short resume window ends."""
    try:
        record = json.loads(_post_login_resume_path().read_text())
    except (OSError, ValueError):
        return ""
    if (record.get("status") == "WAITING_LOGIN" and record.get("expires_at", 0) > time.time()
            and spec == f"web:{record.get('channel')}|{record.get('region')}"):
        return record["user_prompt"]
    return ""


def _wait_for_choice(ref, timeout, value, account):
    deadline = time.monotonic() + min(timeout, 240)
    while time.monotonic() < deadline:
        if ref not in _read()["questions"]:
            return granted(value, account)
        time.sleep(.25)
    # Hand off under the callback's lock so a boundary tap has exactly one consumer.
    with file_lock(_path()):
        state = _read()
        q = state["questions"].get(ref)
        if not q:
            return granted(value, account)
        q.pop("pid")
        if not q["prompt"] and not q["followup"]:
            q["prompt"] = _pending_prompt(q["spec"])
        atomic_write_json(_path(), state)
    return False


def request(value, account, name, timeout, spec=""):
    """Wait briefly in-process and keep the one-use decision on the host for one day."""
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat or not value or origin(value) != value:
        return False
    ref = secrets.token_hex(16)
    spec = spec or f"web:{account or 'web_portal'}|{value}"
    followup = os.getenv("FOLLOWUP_LOGIN_REF", "")
    prompt = "" if followup else _pending_prompt(spec)
    with file_lock(_path()):
        state = _read()
        state["questions"] = {k: q for k, q in state["questions"].items()
                              if q["expires"] > time.time() and (q["origin"], q["account"]) != (value, account)}
        state["questions"][ref] = dict(origin=value, account=account, expires=time.time() + 86400,
                                       spec=spec, pid=os.getpid(), prompt=prompt, followup=followup)
        atomic_write_json(_path(), state)
    buttons = [{"text": label, "callback_data": f"control:site:{key}:{ref}"}
               for key, label in (("yes", "允许"), ("no", "暂时不要"))]
    method = f"你保存的{name}账号和手机号" if account else "你的手机号"
    tg_send_text(token, chat, f"可以用{method}登录 {value[8:]} 吗？",
                 reply_markup={"inline_keyboard": [buttons]}, parse_mode=None)
    import chat_login
    allowed = _wait_for_choice(ref, timeout, value, account)
    if not allowed and chat_login.managed():
        chat_login.asked()
    return allowed
