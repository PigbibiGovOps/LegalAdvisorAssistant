"""Local startup handshake and restricted post-switch network probes."""
import json
from pathlib import Path
import sys
import time

if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, sys.argv[2])

from io_utils import atomic_write_text, load_dotenv_file
from trusted_runtime import private_dir

NOTICE = "刚才的更新有问题，我已经自动退回上一版，不影响使用。"


EXPIRED = "这次更新等了十二个小时也没等到空闲，暂时不更新了。"
FAILED = "这次更新没能完成，请抽空检查一下。"


def internal():
    from telegram_agy_bridge import handle_message_batch, format_help_message
    replies = []
    handle_message_batch([dict(chat={"id": 1}, text="/help")], "1", {}, Path.home(), "", None, None,
                         lambda chat, text: replies.append(text), exec_agy_fn=lambda *_: (1, "", ""))
    if replies != [format_help_message()] or not replies[0]:
        raise RuntimeError("internal message failed")


def startup():
    folder = private_dir() / "deployment"
    pending = folder / "unfinished.json"
    try:
        if json.loads(pending.read_text())["phase"] == "drain":
            return
    except FileNotFoundError:
        return
    except (ValueError, KeyError, TypeError):
        while pending.exists():
            time.sleep(.25)
        return
    challenge = folder / "challenge"
    if not challenge.exists():
        raise RuntimeError("unfinished deployment")
    nonce = challenge.read_text()
    internal()
    atomic_write_text(folder / "answer", nonce)
    # Do not start polling, retry pending messages or run scheduled work until accepted.
    while pending.exists():
        time.sleep(.25)


def network(mode):
    values = load_dotenv_file(Path(sys.argv[3]) if len(sys.argv) > 3 else private_dir() / "bot.env")
    if mode == "gateway":
        from ai_service_client import _call_gateway_chat_json
        result = _call_gateway_chat_json('Return only this JSON object: {"ok":true}', {"type": "object"},
                                         timeout_seconds=15, env=values)
        return bool(result and result.get("ok") is True)
    notices = {"notice": NOTICE, "expired": EXPIRED, "failed": FAILED}
    if mode in notices:
        from tg_client import tg_send_text
        tg_send_text(values["TELEGRAM_BOT_TOKEN"], values["TELEGRAM_CHAT_ID"], notices[mode], retries=1, parse_mode=None)
        return True
    return False


if __name__ == "__main__":
    sys.exit(0 if network(sys.argv[1]) else 1)
