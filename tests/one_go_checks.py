"""A request is worked on until it is done."""
import os
from unittest.mock import patch

import turn_guard


def run(root, check):
    """A request is worked on until it is done, also after a login. The owner is not told about the parts."""
    clock = [0]
    after_login = turn_guard.Turn(dict(automatic=True, scope="web", original="填好申请表", text="[系统自动续跑] 填好申请表"),
                                  root, lambda: clock[0])
    clock[0] = 1499
    after_login.advance("step")
    working = not after_login.expired()
    clock[0] = 1500
    check("After a login the request keeps its full time", working and after_login.expired())
    with patch("private_trace.private_dir", return_value=root), patch.dict(os.environ, FOLLOWUPS_FILE=str(root / "one-go")):
        import followup_store as store
        for cid, results in (("same", 1), ("", 1), ("same", 9)):
            clock[0] = 0
            turn = turn_guard.Turn(dict(text="填好申请表"), root, lambda: clock[0])
            commands = []
            def execute(cmd):
                commands.append(cmd)
                turn.cid = cid
                turn.active = clock[0] + 1
                clock[0] += 900
                return (-124, "", turn.continue_later()) if len(commands) <= results else (0, "办好了", "")
            rc, out, err = turn_guard.finish(execute, ["agy", "-p", "提示", "--conversation", "old", "--mode", "x"], turn)
            if results == 1:
                again = commands[1]
                check("A stopped request goes on at once " + (cid or "without a conversation"),
                      (rc, out) == (0, "办好了") and not store.read()["items"] and again[-2:] == ["--mode", "x"]
                      and (again[3:5] == ["--conversation", "same"] and "old" not in again if cid else again[2].endswith("提示")))
            else:
                check("It gives up after three parts and says so", len(commands) == 3 and rc == -124 and "还没填完" in err)
        clock[0] = 0
        turn = turn_guard.Turn(dict(text="填好申请表"), root, lambda: clock[0])
        parts = []
        def slow(cmd):
            parts.append(cmd)
            turn.active = clock[0] + 1
            clock[0] = min(clock[0] + 1500, turn.end)
            return -124, "", turn.continue_later()
        turn_guard.finish(slow, ["agy", "-p", "提示"], turn)
        check("All parts together stay below the watchdog limit", len(parts) == 2 and clock[0] < 50 * 60)
        end, started = turn.end, turn.started
        turn_guard.finish(lambda cmd: (0, "好", ""), ["agy", "-p", "更正"], turn)
        check("A correction within the turn gets no new total time", started > 0 and turn.end == end and turn.rounds == 1)
    own_conversation(root, check)


def own_conversation(root, check):
    """The log of the CLI may shorten a long request. The mark at its start still names the right conversation."""
    import json
    brain = root / "brain"
    turn = turn_guard.Turn(dict(text="准备邮寄材料"), brain)
    cmd = ["agy", "-p", "很长的说明" * 900, "--mode", "x"]
    turn.observe(cmd)
    sent = turn.marked(cmd)
    for name, prompt in (("other", "[turn 000000000000]" + cmd[2]), ("own", sent[2])):
        log = brain / name / ".system_generated/logs/transcript.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text(json.dumps(dict(type="USER_INPUT", content="<USER_REQUEST>" + prompt[:300] + "...")) + "\n")
    turn.discover()
    check("A shortened request finds its own conversation", turn.cid == "own" and turn.near == 2)
    check("A known conversation gets no mark", turn.marked(cmd) == cmd and sent[3:] == cmd[3:] and sent[2].endswith(cmd[2]))
    clock = [0]
    lost = turn_guard.Turn(dict(text="准备邮寄材料"), brain, lambda: clock[0])
    lost.observe(cmd)
    lost.rounds = 2
    clock[0] = 1
    lost.discover()
    alive = lost.active == 1 and not lost.cid
    clock[0] = 1400
    check("A log that is not recognised does not end the work after 15 minutes", alive and not lost.expired())
    clock[0] = 1500
    check("Work with a growing log goes on", lost.expired() and lost.continue_later() == turn_guard.AGAIN)
    rest, planned = (turn_guard.Turn(dict(text="准备邮寄材料", scheduled=True, unfinished=flag), brain, lambda: clock[0])
                     for flag in (True, False))
    clock[0] += 1000
    check("Left over work gets the time of a request, a planned check stays short", not rest.expired() and planned.expired())
