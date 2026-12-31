"""A model that disappears is replaced, one that still works never is."""
import isolated_home  # noqa: F401
import json
import os
import subprocess
from unittest.mock import patch

import agent_launcher
import model_choice as choice

OLD, BEST, LOW = "gemini-4-neon-high", "gemini-5-neon-high", "gemini-4-neon-low"
GONE = (1, "", "Error: model not found: x")


def run(root, check):
    cases = [
        ("listed model stays without a question", [OLD, BEST], None, OLD, True),
        ("alias that answers stays", [BEST, LOW], (0, "好", ""), OLD, True),
        ("quota error is no reason", [BEST, LOW], (1, "", "quota exceeded"), OLD, True),
        ("network error is no reason", [BEST, LOW], (1, "", "connection refused"), OLD, True),
        ("silence is no reason", [BEST, LOW], subprocess.TimeoutExpired("agy", 60), OLD, True),
        ("missing model is replaced", [BEST, LOW], GONE, BEST, True),
        ("empty list is a problem, no change", [], GONE, OLD, False),
    ]
    for index, (name, models, reply, expected, healthy) in enumerate(cases):
        home = root / f"model{index}"
        home.mkdir()
        sent = []
        with patch.dict(os.environ, HOME=str(home), ADVISOR_MODEL=OLD), patch.object(choice, "listed", return_value=models), \
                patch.object(agent_launcher, "run", side_effect=[reply] * 3) as ask:
            poll = lambda ok=True: choice.monitor("agy", None, lambda text: sent.append(text) or ok)
            result = poll(False), poll(), poll()
            args = agent_launcher.build_launch(["agy", "-p", "你好", "--model", OLD], None)["args"]
            check("MODEL " + name, set(result) == {healthy} and args[-1] == expected and ask.call_count <= 1
                  and len(sent) == (2 if expected != OLD else 0))
            if expected != OLD:
                with patch.object(choice, "listed", return_value=[OLD, BEST]):
                    poll()
                check("MODEL returning model is used again", choice.current(OLD) == OLD)
    bridge = root / "chosen.json"
    bridge.write_text(json.dumps(dict(model_override=LOW)))
    with patch.dict(os.environ, HOME=str(root)), patch.object(choice, "listed", return_value=[BEST]), \
            patch.object(agent_launcher, "run", return_value=GONE):
        choice.monitor("agy", bridge, lambda text: True)
        check("MODEL the owner's own choice is covered", choice.current(LOW) == BEST)
