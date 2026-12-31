"""Trusted activation receipt, owner status and bridge startup state."""
from datetime import datetime, timezone
import json
import os
import sys
import time

from trusted_runtime import private_dir as private
from io_utils import atomic_write_json, load_dotenv_file

FAILED_NOTICE = "隔离检查未通过，智能助手已暂停，期限提醒仍会照常发送。"


def enabled():
    return os.environ.get("ADVISOR_AGENT_SANDBOX") == "on"


def receipt_path():
    return private() / "sandbox-check.json"


def record(result):
    atomic_write_json(receipt_path(), {"result": result, "time_ns": time.time_ns()})


def receipt():
    try:
        data = json.loads(receipt_path().read_text())
        if data["result"] in {"passed", "failed", "checking"} and type(data["time_ns"]) is int:
            return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {"result": "unknown", "time_ns": 0}


def status():
    mode = os.environ.get("ADVISOR_AGENT_SANDBOX")
    if mode is None:
        mode = load_dotenv_file(private() / "bot.env").get("ADVISOR_AGENT_SANDBOX")
    data = receipt()
    labels = {"passed": "通过", "failed": "失败", "checking": "进行中", "unknown": "无记录"}
    when = datetime.fromtimestamp(data["time_ns"] / 1e9, timezone.utc) if data["time_ns"] else None
    print(f"隔离模式 {'on' if mode == 'on' else 'off'}｜最近检查 {labels[data['result']]}｜"
          f"时间 {when.strftime('%Y-%m-%d %H:%M:%S UTC') if when else '无记录'}")
    return 0


def switch_conversation(state, state_file):
    mode = enabled()
    if state.get("sandbox_conversation", False) != mode:
        state.update(sandbox_conversation=mode, conversation_id=None, approx_chars=0, turn_count=0)
        atomic_write_json(state_file, state)
    return state


def notify_failure(state, state_file, send):
    if not enabled():
        return
    data = receipt()
    if data["result"] != "failed" or state.get("sandbox_notice_sent") == data["time_ns"]:
        return
    try:
        send(FAILED_NOTICE)
    except Exception:
        return  # The bridge retries on its next polling cycle.
    state["sandbox_notice_sent"] = data["time_ns"]
    atomic_write_json(state_file, state)


if __name__ == "__main__" and sys.argv[1:] == ["--deploy-failed"]:
    # Deployment could not start the broker or the checker service.
    if receipt()["result"] != "failed":
        record("failed")
