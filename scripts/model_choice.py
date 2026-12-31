"""Keep the bot answering when its model disappears from agy."""
import json
import os
import re
import subprocess
import time

import agent_launcher
import select_best_model as selector
import trusted_files as files
from trusted_runtime import private_dir

DEFAULT = "gemini-4-neon-high"
HOUR = 3600
GONE = re.compile(r"model.{0,80}(?:not.found|unknown|invalid|does not exist|unsupported|not available)"
                  r"|(?:unknown|invalid|unsupported) model", re.I)


def path():
    return private_dir() / "model_choice.json"


def read():
    try:
        data = json.loads(files.read_text(path()))
        if isinstance(data["routes"], dict):
            return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return dict(routes={})


def current(requested):
    return read()["routes"].get(requested, requested)


def routed(cmd):
    """Every agent call passes here, so no caller has to know about a replacement."""
    if "--model" not in cmd or "-p" not in cmd:
        return cmd
    index = cmd.index("--model") + 1
    return [*cmd[:index], current(cmd[index]), *cmd[index + 1:]]


def listed(binary):
    try:
        return selector.fetch_agy_models(binary)
    except Exception:
        return []


def gone(binary, model):
    """Names in use may be aliases that the list does not print, so ask the model itself."""
    cmd = [binary, "-p", "只回复一个字：好", "--output-format", "json", "--model", model]
    try:
        rc, output, error = agent_launcher.run(cmd, agent_launcher.workdir(), 60, reminder=True)
    except (OSError, subprocess.SubprocessError):
        return False  # No answer in time says nothing about the model.
    return bool(rc and GONE.search(error + "\n" + output))


def check(binary, requested, data):
    models = listed(binary)
    best = selector.select_best(models)
    if not best:
        return False
    used = data["routes"].get(requested, requested)
    if requested in models:
        data["routes"].pop(requested, None)
    elif used not in models and not 0 <= time.time() - data.get("asked", 0) < HOUR:
        data["asked"] = time.time()
        if gone(binary, used):
            data["routes"][requested] = best
            data["notice"] = f"原来的模型用不了了，我已经换成 {best}，可以继续帮你办事。"
    return True


def monitor(binary, bridge, notify):
    try:
        state = json.loads(files.read_text(bridge)) if bridge and bridge.exists() else {}
        requested = state.get("model_override") or os.getenv("ADVISOR_MODEL") or DEFAULT
        data = read()
        before = json.dumps(data)
        ok = check(binary, requested, data)
        if data.get("notice") and notify(data["notice"]):
            data.pop("notice")
        if json.dumps(data) != before:
            files.write_json(path(), data)
        return ok
    except (OSError, ValueError):
        return False
