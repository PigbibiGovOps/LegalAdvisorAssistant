import isolated_home  # noqa: F401
import compileall
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import json
import os
from pathlib import Path
import py_compile
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

import deploy_health
import deploy_trial
import rollout_limit

ROOT = Path(__file__).resolve().parents[1]

SYSTEMCTL = """#!/bin/bash
set -eu
echo "$*" >> "$HOME/calls"
case "$2" in
  show) if [ -f "$HOME/job" ]; then echo active; else echo inactive; fi ;;
  stop)
    if [[ "$3" == legal-advisor-bot.service && -e "$HOME/mutate" ]]; then
      rm "$HOME/mutate"
      echo '{}' > "$HOME/.config/legal-advisor/deadline_notify_state.json"
    fi ;;
  is-enabled) exit 1 ;;
  is-active)
    shift 2
    [ "${1:-}" = "--quiet" ] && exit 0
    for _u in "$@"; do echo active; done ;;
  daemon-reload)
    if [ -f "$HOME/interrupt" ] && [ -f "$HOME/.config/legal-advisor/deployment/unfinished.json" ]; then
      rm "$HOME/interrupt"
      kill -KILL "$PPID"
    fi ;;
  restart)
    if [ "$3" = legal-advisor-bot.service ]; then
      if [ -f "$HOME/fail" ]; then
        rm "$HOME/fail"
        exit 1
      fi
      if ! test -f "$HOME/.config/legal-advisor/deployment/unfinished.json"; then exit 0; fi
      cd "$HOME/legal-advisor/scripts"
      python3 - <<'PYTHON'
from unittest.mock import patch
import os
from pathlib import Path
from io_utils import load_dotenv_file
os.environ.update(load_dotenv_file(Path.home() / ".config/legal-advisor/bot.env"))
import telegram_agy_bridge as bridge
with patch.object(bridge, "tg_set_my_commands", side_effect=SystemExit(1)), patch.object(
        bridge.time, "sleep", side_effect=SystemExit(0)):
    raise SystemExit(bridge.main())
PYTHON
    fi ;;
esac
"""

GATEWAY = '''
def _call_gateway_chat_json(*a, **kw):
    from pathlib import Path
    (Path.home() / "gateway").open("a").write("x")
    if (Path.home() / "quota").exists() or kw["env"].get("ADVISOR_MODEL") == "broken":
        return None
    return {"ok": True}
'''

TELEGRAM = '''
def tg_send_text(token, chat, text, **kw):
    from pathlib import Path
    with (Path.home() / "notices").open("a") as log:
        print(text, file=log)
'''


class Machine:
    def __init__(self, home):
        self.home = home
        self.checkout = home / "checkout"
        self.private = home / ".config/legal-advisor"
        self.live = home / "legal-advisor"
        self.store = self.private / "deployment"
        self.private.mkdir(parents=True)
        for folder in ("scripts", "advisor", "skills/legal-advisor", "config", "deploy"):
            shutil.copytree(ROOT / folder, self.checkout / folder, ignore=shutil.ignore_patterns("__pycache__"))
        self.scripts = self.checkout / "scripts"
        for file, stub in (("ai_service_client.py", GATEWAY), ("tg_client.py", TELEGRAM)):
            with (self.scripts / file).open("a") as output:
                output.write(stub)
        compileall.compile_dir(
            self.scripts,
            quiet=1,
            invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH,
        )
        binary = home / ".local/bin"
        binary.mkdir(parents=True)
        (binary / "systemctl").write_text(SYSTEMCTL)
        # A relocated Python finds its own packages only with the library path the test itself was started with.
        libraries = shlex.quote(os.getenv("LD_LIBRARY_PATH", ""))
        python = f"#!/bin/sh\nexport LD_LIBRARY_PATH={libraries}\nexec {shlex.quote(sys.executable)} \"$@\"\n"
        self.python = self.live / ".venv/bin/python3"
        self.python.parent.mkdir(parents=True)
        for wrapper in (binary / "python3", self.python):
            wrapper.write_text(python)
            wrapper.chmod(0o700)
        (binary / "systemctl").chmod(0o700)
        self.env = dict(HOME=str(home), PATH=f"{binary}:/usr/bin:/bin",
                        SKIP_VENV_SETUP="1", TELEGRAM_BOT_TOKEN="dummy", TELEGRAM_CHAT_ID="1")
        (self.scripts / "setup_playwright_mcp.sh").write_text("exit 0\n")
        (self.private / "bot.env").write_text("ADVISOR_AGENT_SANDBOX=off\n")

    def call(self, version, *, rollback=False):
        cmd = [self.scripts / "deploy_workspace.sh", "--rollback"] if rollback else [self.scripts / "apply_secrets.sh"]
        (self.checkout / "advisor/SOUL.md").write_text(version)
        p = subprocess.run(["bash", *cmd], env=dict(self.env, GITHUB_SHA=version*40), cwd=self.checkout,
                           capture_output=True, text=True, timeout=75)
        self.log = p.stdout + p.stderr
        return p.returncode

    def unit(self, mode="--retry"):
        p = subprocess.run([self.python, "-I", "-B", self.store / "recovery/scripts/deploy_guard.py", mode],
                           env={k: self.env[k] for k in ("HOME", "PATH")}, cwd=self.home,
                           capture_output=True, text=True, timeout=75)
        self.log = p.stdout + p.stderr
        return p.returncode

    def notices(self):
        p = self.home / "notices"
        return p.read_text().splitlines() if p.exists() else []

    def version(self):
        return (self.live / "SOUL.md").read_text()

    def change(self, file, extra):
        path = self.scripts / file
        old = path.read_text()
        try:
            path.write_text(old + "\n" + extra)
            return self.call("b")
        finally:
            path.write_text(old)


def rejected(machine, check):
    check("Deploy fails a missing host module before the switch",
          machine.change("ai_page_helper.py", "import missing_advisor_package") != 0
          and "preflight import" in machine.log and machine.version() == "a", machine.log)
    check("Deploy rejects an extra owner message",
          machine.change("telegram_agy_bridge.py", "def _idle_notices(store,state,path,send): send('extra')") != 0
          and "replay row" in machine.log and machine.version() == "a", machine.log)
    hook = """
_finish = finish
def finish(text, state, questions, today):
    if state.get("sample"):
        import os
        os.environ["DEADLINE_WATCH_AI_POLISH"] = "off"
        return '\\n'.join('青禾' + c + '的材料请收好。' for c in '甲乙丙丁'), None
    return _finish(text, state, questions, today)
"""
    watch = machine.private / "deadline_notify_state.json"
    watch.write_text('{"sample": true}')
    check("Deploy trial rejects four new matters without exposing text or changing state",
          machine.change("quiet_messages.py", hook) != 0 and "too many" in machine.log
          and "青禾" not in machine.log and watch.read_text() == '{"sample": true}'
          and not machine.notices() and machine.version() == "a", machine.log)


def repair(m, check):
    broken = m.live / "scripts/deadline_watch.py"
    good = broken.read_text()
    broken.write_text(good.replace("def main() -> int:\n", "def main() -> int:\n    raise KeyError('青禾')\n"))
    done = not m.call("a")
    check("A live scan that crashes on real data does not keep its repair out", done
          and "KeyError" in m.log and "青禾" not in m.log and broken.read_text() == good, m.log)
    state = m.private / "deadline_notify_state.json"
    state.write_text('{"sample": true}')
    failed = m.change("quiet_messages.py", """
_checked = finish
def finish(text, state, questions, today):
    if state.get("sample"):
        raise KeyError('青禾')
    return _checked(text, state, questions, today)
""")
    state.unlink()
    check("A candidate that crashes on real data is stopped and names the place only", failed != 0
          and "KeyError" in m.log and "青禾" not in m.log and broken.read_text() == good, m.log)


def recovery(m, check):
    bot = m.private / "bot.env"
    cloud = m.home / ".config/rclone/rclone.conf"
    cloud.parent.mkdir(parents=True)
    cloud.write_text("[dropbox]\ntype = dropbox\n")
    original = bot.read_bytes(), cloud.read_bytes()
    m.env.update(ADVISOR_MODEL="changed", RCLONE_DROPBOX_TOKEN="synthetic")
    (m.home / "fail").touch()
    (m.home / "gateway").write_text("")
    check("Failed start restores code, rechecks and sends one rollback notice",
          m.call("b") != 0 and m.version() == "a" and m.notices() == [deploy_health.NOTICE]
          and len((m.home / "gateway").read_text()) == 1, m.log)
    check("Automatic rollback restores both private configurations",
          (bot.read_bytes(), cloud.read_bytes()) == original and bot.stat().st_mode & 0o777 == 0o600)
    (m.home / "interrupt").touch()
    check("Crash after renames leaves a durable marker", m.call("b") != 0
          and (m.store / "unfinished.json").exists(), m.log)
    (m.store / "unfinished.json").write_text('{"phase":')
    bot.write_text(bot.read_text() + "OWNER_EDIT=keep\n")
    check("Next start repairs before deployment", m.call("c") != 0 and m.version() == "a"
          and not (m.store / "unfinished.json").exists() and m.notices() == [deploy_health.NOTICE]*2, m.log)
    check("Damaged trigger is rebuilt from the switch journal before the restart", "broken deployment marker" in m.log)
    check("Interrupted rollback preserves owner changes and restores untouched file",
          "OWNER_EDIT=keep" in bot.read_text() and cloud.read_bytes() == original[1])
    manual(m, check)


def manual(m, check):
    m.env.update(ADVISOR_MODEL="first")
    first = m.call("b")
    m.env.update(ADVISOR_MODEL="second")
    check("Two healthy deployments", not first and not m.call("c"), m.log)
    history = json.loads((m.store / "current.json").read_text())["history"]
    check("Private code history excludes memory, local extensions and state", len(history) == 2
          and m.store.stat().st_mode & 0o777 == 0o700
          and all(not any(p.name in {"MEMORY.md", "bot.env", "private.py", "deadline_notify_state.json"}
                          for p in (m.store / key).rglob("*")) for key in history))
    check("Manual rollback steps back one version", not m.call("c", rollback=True) and m.version() == "b", m.log)
    check("Manual rollback restores the corresponding configuration",
          "ADVISOR_MODEL=first" in (m.private / "bot.env").read_text())
    check("Second rollback cannot redeploy the rejected version",
          not m.call("c", rollback=True) and m.version() == "a" and m.notices() == [deploy_health.NOTICE]*4
          and (m.live / "MEMORY.md").read_text() == "keep" and (m.live / "scripts/adapters/local/private.py").exists(),
          m.log)
    check("Exhausted history cannot roll forward", m.call("c", rollback=True) != 0 and m.version() == "a")


def limits(check):
    now = dt.date.today()
    rows = [dict(who="owner", name="举证", date=(now + dt.timedelta(days=i)).isoformat(), days_left=i)
            for i in [0, 0, 1, 2, 3]]
    with patch.object(rollout_limit, "active", return_value=True):
        send = rollout_limit.Tick(lambda *_: True)
        check("First day holds the fourth notice and exempts genuine imminent duties",
              [send("提醒") for _ in range(4)] == [True, True, True, False]
              and rollout_limit.partition(rows, now) == (rows[:4], rows[4:]))
    old = dict(keys=[], seen=["known"], grouped=0)
    new = dict(keys=["known"], seen=[], invalid=0, messages=1, grouped=0, followups=0, reviews=0)
    check("Trial blocks repeated milestones and invalid output",
          "announced" in deploy_trial.compare(old, new)
          and "gate" in deploy_trial.compare(old, dict(new, invalid=1)))
    check("A fault the live version shares does not block the update",
          not deploy_trial.compare(dict(old, keys=["known"], invalid=1), dict(new, invalid=1))
          and "announced" in deploy_trial.compare(dict(old, keys=["known"]), dict(new, keys=["known", "known"])))
    many = dict(new, keys=list("abcde"))
    check("A crashed live scan has no count to compare with, repeats still stop the update",
          not deploy_trial.compare(None, many) and deploy_trial.compare(old, many) == "too many new matters"
          and "announced" in deploy_trial.compare(None, dict(many, seen=["a"])))


def run(check):
    timing(check)
    limits(check)
    retention(check)
    milestone_trial(check)
    if os.getenv("GITHUB_WORKFLOW", "").startswith("Deploy"):
        # The pull request already rehearsed whole installations. The deployment needs its ten minutes itself.
        return

    def _run_branch_a():
        recorded = []
        rec = lambda name, ok, detail="": recorded.append((name, ok, detail))
        with tempfile.TemporaryDirectory() as temp:
            m = Machine(Path(temp))
            if m.call("a"):
                rec("Normal deploy", False, m.log)
                return recorded
            rec("Normal deploy is silent", m.version() == "a" and not m.notices(), m.log)
            (m.live / "MEMORY.md").write_text("keep")
            (m.live / "scripts/adapters/local/private.py").touch()
            repair(m, rec)
            rejected(m, rec)
            recovery(m, rec)
        return recorded

    def _run_branch_b():
        recorded = []
        rec = lambda name, ok, detail="": recorded.append((name, ok, detail))
        with tempfile.TemporaryDirectory() as temp:
            m = Machine(Path(temp))
            if m.call("a"):
                rec("Queue and faults baseline deploy", False, m.log)
                return recorded
            queued(m, rec)
            faults(m, rec)
        return recorded

    with ThreadPoolExecutor(max_workers=2) as pool:
        fa = pool.submit(_run_branch_a)
        fb = pool.submit(_run_branch_b)
        for name, ok, detail in fa.result() + fb.result():
            check(name, ok, detail)


def retention(check):
    import followup_runner as runner
    import followup_store as store
    with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, HOME=temp):
        now = int(time.time())
        start = Path(temp) / ".config/legal-advisor/deployment/started"
        start.parent.mkdir(parents=True)
        start.write_text(str(now))
        with store.transaction() as data:
            for name in "甲乙丙丁":
                record = store.add(data, source="bot", kind="work", goal="后台复查"+name, at=now+300, now=now)
                store.change(data, "done", record["number"], now, result=name+"的材料需要补正。")
            for name in "戊己庚辛":
                record = store.add(data, kind="work", goal=name, at=now+300, now=now)
                store.change(data, "done", record["number"], now, result="已经办妥。")
        sent = []
        active = runner.Runner(None, lambda m, kb: sent.append(m), None, {}, lambda: True)
        active.tick()
        pending = [r for r in store.read()["items"] if r["pending_notices"]]
        check("Fourth unasked item stays pending without acknowledgement", len(pending) == 1
              and pending[0]["goal"] == "后台复查丁")
        check("Requested follow-up answers bypass even a full tick", sum("办妥" in msg for msg in sent) == 4)
        active.tick()
        start.write_text(str(now - 86401))
        check("Next scan sends remainder once and limit expires", len(set(sent)) == len(sent) == 12
              and not rollout_limit.active())


def milestone_trial(check):
    import case_state
    import deadline_watch as watch
    import legal_deadlines
    with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, HOME=temp):
        home = Path(temp)
        private = home / ".config/legal-advisor"
        private.mkdir(parents=True)
        store = case_state.CaseStateStore(home / "LegalCases/案件状态")
        store.create(case_id="sample", title="青禾材料")
        today = dt.datetime.now(legal_deadlines.TZ).date()
        store.add_deadline("sample", name="举证", date=today.isoformat())
        record = store.open_deadlines(today)[0]
        state = private / "deadline_notify_state.json"
        state.write_text(json.dumps({"deadlines": {watch.deadline_key(record): "today"}}))
        now = int(time.time())
        with patch.object(case_state, "DEFAULT_BASE", store.base_dir):
            old = deploy_trial.trial(now)
            with patch.object(watch, "deadline_key", return_value="changed"):
                new = deploy_trial.trial(now)
        check("Changing a seen deadline key cannot replay an announced duty",
              bool(old["seen"]) and "announced" in deploy_trial.compare(old, new))


def queued(m, check):
    waiting = m.store / "waiting.json"
    state = m.private / "bridge_state.json"
    state.write_text(json.dumps({"in_flight_batch": [1], "in_flight_started_at": time.time()}))
    unit = m.home / ".config/systemd/user/legal-advisor-recovery.service"
    unit.write_text("stale")
    before = m.notices()
    m.env.update(ADVISOR_MODEL="queued")
    check("Verified update waits without disturbing a turn", not m.call("d") and waiting.exists()
          and m.version() == "a" and "waiting for a quiet moment" in m.log, m.log)
    stage = m.store / json.loads(waiting.read_text())["stage"]
    check("Recovery units refreshed and rate limited, retries every two minutes",
          "StartLimitBurst=" in unit.read_text() and "TriggerLimitBurst=" in unit.with_suffix(".path").read_text()
          and "OnUnitActiveSec=2min" in unit.with_name("legal-advisor-retry.timer").read_text())
    m.env.update(ADVISOR_MODEL="newer")
    check("New deploy replaces the waiting candidate", not m.call("e") and not stage.exists()
          and json.loads(waiting.read_text())["target"]["commit"] == "e"*40, m.log)
    moved = m.checkout.rename(m.home / "away")
    check("Three busy timer rounds leave the verified stage and live version alone",
          all(not m.unit() and "waiting for a quiet moment" in m.log for _ in range(3))
          and m.version() == "a" and m.notices() == before, m.log)
    state.unlink()
    finish_queue(m, check, waiting, before)
    moved.rename(m.checkout)


def finish_queue(m, check, waiting, before):
    challenge = m.private / "auth_challenges/active.json"
    challenge.parent.mkdir(exist_ok=True)
    challenge.write_text(json.dumps({"status": "POLLING_SMS", "expires_at": time.time()+600}))
    check("Login also delays activation", not m.unit() and waiting.exists() and "bridge busy" in m.log, m.log)
    challenge.unlink()
    (m.home / "job").touch()
    check("Scheduled work waits", not m.unit() and "scheduled work in progress" in m.log, m.log)
    (m.home / "job").unlink()
    (m.home / "mutate").touch()
    check("State changed during drain resumes the live release and waits",
          not m.unit() and "state changed during trial" in m.log and m.version() == "a"
          and waiting.exists() and not (m.store / "unfinished.json").exists(), m.log)
    (m.home / "quota").touch()
    check("Quiet retry repeats trial without checkout and tolerates shared quota outage",
          not m.unit() and m.version() == "e" and m.notices() == before and not waiting.exists()
          and "trial live=" in m.log and "both versions" in m.log and not (m.store / "inputs.json").exists()
          and "ADVISOR_MODEL=newer" in (m.private / "bot.env").read_text(), m.log)
    (m.home / "quota").unlink()


def faults(m, check):
    marker = m.store / "unfinished.json"
    marker.write_text('{"backup":')
    check("Truncated marker releases the live bot once without a restart loop",
          not m.unit("--recover") and not marker.exists() and len(m.log.splitlines()) == 1
          and (m.home / "calls").read_text().endswith("start legal-advisor-bot.service\n")
          and not m.unit("--recover") and not m.log, m.log)
    before = m.notices()
    (m.home / "job").touch()
    waiting = m.store / "waiting.json"
    check("Scheduled work queues a new deploy", not m.call("f") and waiting.exists(), m.log)
    job = json.loads(waiting.read_text())
    check("Waiting time is bounded to twelve hours", 43100 < job["expires"] - time.time() <= 43200)
    waiting.write_text(json.dumps(dict(job, expires=time.time()-1)))
    check("Expiry removes timer and notifies once", not m.unit() and not waiting.exists() and not m.unit()
          and m.notices() == before + [deploy_health.EXPIRED], m.log)
    rejected_retry(m, check, before, waiting)
    late_check(m, check, marker)
    escape(m, check, marker)


def late_check(m, check, marker):
    m.env.update(ADVISOR_MODEL="late")
    check("Update accepted before its late check", not m.call("f") and m.version() == "f", m.log)
    current = json.loads((m.store / "current.json").read_text())
    unconfirmed = m.store / "unconfirmed.json"
    before = m.notices()

    def finish(stamp, passed):
        unconfirmed.write_text(json.dumps(dict(stamp=42, marker=dict(
            backup=current["history"][0], phase="switch", target=current))))
        subprocess.run([m.python, "-c", f"import deploy_files; deploy_files.confirm({stamp}, {passed})"],
                       env=m.env, cwd=m.store / "recovery/scripts", check=True)
        return marker.exists(), unconfirmed.exists()

    check("A passed late check leaves the update alone", finish(42, True) == (False, False))
    check("A result of another check changes nothing", finish(41, False) == (False, True))
    check("A failed late check returns to the version before with one notice", finish(42, False) == (True, False)
          and not m.unit("--recover") and m.version() == "e" and not marker.exists()
          and m.notices() == before + [deploy_health.NOTICE], m.log)


def rejected_retry(m, check, before, waiting):
    m.env.update(ADVISOR_MODEL="broken")
    check("A second waiting deployment starts with a new deadline", not m.call("f") and waiting.exists(), m.log)
    (m.home / "job").unlink()
    check("Candidate-only gateway failure rolls back on retry with one notice",
          m.unit() != 0 and "only on candidate" in m.log and m.version() == "e"
          and not waiting.exists() and m.notices() == before + [deploy_health.EXPIRED, deploy_health.NOTICE], m.log)


def escape(m, check, marker):
    bot = m.private / "bot.env"
    bot.write_text(bot.read_text() + 'DEPLOY_GUARD=on\nDEPLOY_GUARD="off"\n')
    (m.scripts / "deploy_guard.py").write_text("raise AssertionError\n")
    marker.write_text("{")
    check("Host guard off copies and restarts independently of the broken controller",
          not m.call("f") and "plain copy and restart" in m.log and m.version() == "f"
          and not marker.exists() and "guarded deployment" not in m.log, m.log)

def timing(check):
    import deploy_guard as guard
    from unittest.mock import Mock
    version = dict(files=[guard.BRIDGE])
    with patch.object(guard.files, "env", return_value={"ADVISOR_AGENT_SANDBOX": "on"}), \
            patch.object(guard, "check_bridge"), patch.object(guard, "gateway"), \
            patch.object(guard, "read", return_value={"time_ns": 42}), \
            patch.object(guard, "atomic_write_json") as write, patch.object(guard, "atomic_write_text"), \
            patch.object(guard.files, "disarm") as disarm, patch.object(guard.files, "prune"):
        budget = guard.Budget()
        budget.ctl, budget.run = Mock(), Mock()
        later = guard.activate(budget, version)
        check("Ample forward budget runs the long sandbox round inline",
              abs((budget.end - budget.start) - 300) < 1e-6 and later is None and budget.run.call_args.args[-3:] == ("--agy", "42", "0"))
        budget.end = time.monotonic()+100
        budget.run.reset_mock()
        later = guard.activate(budget, version)
        check("Short budget first proves direct only", later == "42" and budget.run.call_args.args[-1] == "--direct")
        budget.run.side_effect = lambda *args: check(
            "Background unit launches while the update can still be undone", not disarm.called
            and args[-3:] == ("--agy", "42", "1") and write.call_args.args[0] == guard.files.UNCONFIRMED
            and write.call_args.args[1]["stamp"] == 42)
        guard.accept(budget, version, later)
        check("The late check is launched once and the update accepted", budget.run.call_count == 2 and disarm.called)
        # Batched `systemctl is-active` returns exit 0 if ANY unit is active; verify ALL timers must be active.
        t_version = dict(files=[guard.BRIDGE, "deploy/systemd/a.timer", "deploy/systemd/b.timer"])
        t_budget = guard.Budget()
        t_budget.run = Mock()
        t_budget.ctl = Mock(return_value=subprocess.CompletedProcess(["systemctl"], 0, stdout=b"active\ninactive\n"))
        partial_failed = False
        try:
            guard.activate(t_budget, t_version)
        except guard.Failure as exc:
            partial_failed = "is-active" in str(exc)
        t_budget.ctl = Mock(return_value=subprocess.CompletedProcess(["systemctl"], 0, stdout=b"active\nactive\n"))
        all_ok = True
        try:
            guard.activate(t_budget, t_version)
        except guard.Failure:
            all_ok = False
        check("Batched timer activation requires every timer active, not just one", partial_failed and all_ok)
