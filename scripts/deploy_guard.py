"""Serialize preflight, switch, acceptance and recovery on the destination host."""
import fcntl
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

if __name__ == "__main__" and sys.argv[1:2] in (["--recover"], ["--retry"]):
    os.environ["ADVISOR_WORKSPACE"] = (Path.home() / ".config/legal-advisor/deployment/workspace").read_text()

import deploy_files as files
import deploy_settings as settings
from deploy_files import CURRENT, PENDING, PRIVATE, ROOT, STORE, WORK, BRIDGE, WAITING, read
from deploy_trial import compare
from io_utils import atomic_write_text, atomic_write_json

BOT = "legal-advisor-bot.service"
BROKER = "legal-advisor-broker.service"
HOST = ROOT / "scripts/deploy_host.sh"


class Failure(Exception):
    """Only fixed diagnostics may reach the job."""


class Waiting(Exception):
    """Retry after an active turn, scheduled job or state change."""


class Budget:
    def __init__(self):
        self.start = time.monotonic()
        self.end = self.start + 300
        self.recovering = self.notified = False

    def run(self, reason, *args, limit=10, env=None, cwd=None, required=True):
        remaining = min(limit, self.end - time.monotonic())
        if remaining <= 0:
            raise Failure("deployment time limit")
        try:
            p = subprocess.run(args, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               stdin=subprocess.DEVNULL, timeout=remaining)
        except subprocess.TimeoutExpired:
            raise Failure(reason + " timeout") from None
        if required and p.returncode:
            raise Failure(reason)
        return p

    def ctl(self, *args, **kw):
        return self.run("systemctl " + args[0], "systemctl", "--user", *args, **kw)


def interpreter():
    python = WORK / ".venv/bin/python3"
    return python if os.access(python, os.X_OK) else sys.executable


def report_error(result):
    if result.get("reason") == "import":
        name = result["module"]
        return "import " + (name if re.fullmatch("[A-Za-z0-9_.]+", name) else "module")
    if result.get("reason") == "conversation":
        return "owner message mismatch in replay row " + str(int(result["row"]))
    if result.get("reason") == "error" and re.fullmatch(r"[\w.]+:\d+ \w+", result["where"]):
        return result["where"]
    return "probe failed"


def probe(budget, root, mode, now, snapshot=None):
    with tempfile.TemporaryDirectory(dir=PRIVATE, prefix="deploy-trial-") as scratch:
        home = Path(scratch)
        if snapshot:
            shutil.copytree(snapshot, home, dirs_exist_ok=True)
        (home / ".probe-home").touch()
        report = home / "report"
        workspace = home / "legal-advisor"
        workspace.mkdir()
        for directory in ("scripts", "config"):
            (workspace / directory).symlink_to(root / directory)
        env = dict(HOME=scratch, PATH="/usr/bin:/bin", TMPDIR=scratch, ADVISOR_WORKSPACE=str(workspace),
                   OPENBLAS_NUM_THREADS="1", LANG="C.UTF-8")
        if "TZ" in os.environ:
            env["TZ"] = os.environ["TZ"]
        p = budget.run(mode, interpreter(), "-I", "-B", ROOT / "scripts/deploy_probe.py",
                       root / "scripts", mode, report, str(now), cwd=home, env=env, required=False, limit=35)
        result = read(report) if report.exists() else {}
        if p.returncode or not result.get("ok"):
            raise Failure(mode + " " + report_error(result))
        return result


def verify(budget, stage, previous):
    now = int(time.time())
    probe(budget, stage, "preflight", now)
    print("deployment imports and conversations passed", flush=True)
    with tempfile.TemporaryDirectory(dir=PRIVATE, prefix="deploy-trial-") as temp:
        snapshot = Path(temp)
        hashes = files.capture(snapshot)
        old = dict(keys=[], seen=[], grouped=0)
        if BRIDGE in previous["files"]:
            try:
                old = probe(budget, WORK, "live trial", now, snapshot)
            except Failure as exc:
                # A broken live version must not keep its own repair out.
                print("no live comparison:", exc, flush=True)
                old = None
        new = probe(budget, stage, "candidate trial", now, snapshot)
        if reason := compare(old, new):
            raise Failure(reason)
    return hashes


def timers(version):
    cloud = (files.HOME / ".config/rclone/rclone.conf").is_file()
    return [Path(p).name for p in version["files"] if p.endswith(".timer")
            and (cloud or "dropbox" not in p)]


def idle(budget, previous):
    if BRIDGE in previous["files"]:
        import wait_bridge_idle
        env = files.env()
        state = Path(env.get("BRIDGE_STATE_FILE", PRIVATE / "bridge_state.json")).expanduser()
        base = Path(env.get("AUTH_CHALLENGE_DIR", PRIVATE / "auth_challenges"))
        challenge = Path(env.get("AUTH_CHALLENGE_FILE", base / "active.json")).expanduser()
        workers = Path(env.get("PARALLEL_WORKERS_STATUS_FILE", PRIVATE / "parallel_workers.json")).expanduser()
        resume = Path(env.get("POST_LOGIN_RESUME_FILE", state.parent / "post_login_resume.json")).expanduser()
        if wait_bridge_idle.is_bridge_busy(state_file=state, challenge_file=challenge,
                                           resume_file=resume, workers_file=workers)[0]:
            raise Waiting("bridge busy")
    jobs = [name.replace(".timer", ".service") for name in timers(previous)]
    if jobs:
        states = budget.ctl("show", "-p", "ActiveState", "--value", *jobs).stdout.split()
        if not states or any(state not in (b"inactive", b"failed") for state in states):
            raise Waiting("scheduled work in progress")


def pause(budget, previous, hashes):
    units = timers(previous)
    if units:
        budget.ctl("stop", *units)
    idle(budget, previous)
    if BRIDGE in previous["files"]:
        budget.ctl("stop", BOT)
        if files.env().get("ADVISOR_AGENT_SANDBOX") == "on":
            budget.ctl("stop", BROKER)
    if hashes is not None and hashes != files.capture():
        raise Waiting("state changed during trial")


def network(budget, mode, root=WORK, *config):
    budget.run(mode, interpreter(), "-I", "-B", ROOT / "scripts/deploy_health.py", mode, root / "scripts",
               *config, cwd=PRIVATE, limit=20 if mode == "gateway" else 8)


def gateway(budget, fallback):
    try:
        network(budget, "gateway")
        return
    except Failure:
        if not fallback:
            print("gateway unavailable, no other release to compare", flush=True)
            return
    # Compare against the actual pre-switch code AND its original environment.
    try:
        network(budget, "gateway", STORE / fallback, settings.SETTINGS / fallback / "before/bot.env")
    except Failure:
        print("gateway unavailable for both versions, continuing", flush=True)
        return
    raise Failure("gateway failed only on candidate")


def check_bridge(budget, version):
    heartbeat = Path(files.env().get("BRIDGE_HEARTBEAT_FILE", PRIVATE / "heartbeat")).expanduser()
    nonce = uuid.uuid4().hex
    atomic_write_text(STORE / "challenge", nonce)
    legacy = "scripts/deploy_health.py" not in version["files"]
    start = time.time_ns()
    budget.ctl("enable", BOT)
    budget.ctl("restart", BOT)
    until = min(time.monotonic() + 12, budget.end)
    while time.monotonic() < until:
        budget.ctl("is-active", "--quiet", BOT)
        answer = STORE / "answer"
        if heartbeat.exists() and heartbeat.stat().st_mtime_ns >= start:
            if legacy:
                probe(budget, WORK, "internal", int(time.time()))
                return
            if answer.exists() and answer.read_text() == nonce:
                return
        time.sleep(.3)
    raise Failure("fresh heartbeat or internal bridge reply missing")


def activate(budget, version, fallback=None):
    budget.ctl("daemon-reload")
    if BRIDGE not in version["files"]:
        return
    budget.ctl("reset-failed", "deadline-watch.service",
               "sms-daily-advisor.service", required=False)
    budget.run("sandbox recheck", "bash", HOST, "--broker", "--direct", limit=46)
    check_bridge(budget, version)
    gateway(budget, fallback)
    later = None
    if files.env().get("ADVISOR_AGENT_SANDBOX") == "on":
        stamp = str(read(PRIVATE / "sandbox-check.json")["time_ns"])
        if budget.recovering or budget.end - time.monotonic() < 200:
            later = stamp
        else:
            print("sandbox agy round before acceptance (170s)", flush=True)
            budget.run("sandbox agy recheck", "bash", HOST, "--agy", stamp, "0", limit=185)
    active_timers = timers(version)
    if active_timers:
        budget.ctl("enable", "--now", *active_timers)
        states = budget.ctl("is-active", *active_timers).stdout.decode(errors="replace").splitlines()
        if len(states) != len(active_timers) or any(s.strip() != "active" for s in states):
            raise Failure("systemctl is-active")
    budget.ctl("is-active", "--quiet", BOT)
    return later


def launch_check(budget, stamp):
    print("accepted on direct round, launching sandbox agy transient unit", flush=True)
    budget.run("launch sandbox agy", "bash", HOST, "--agy", stamp, "1")


def accept(budget, version, later):
    if later and not budget.recovering:
        # Launched while the update can still be undone. The check itself re-arms the undo if it fails.
        atomic_write_json(files.UNCONFIRMED, dict(stamp=int(later), marker=read(files.JOURNAL)))
        launch_check(budget, later)
    atomic_write_json(CURRENT, version)
    atomic_write_text(STORE / "started", str(time.time()))
    if WAITING.exists():
        cancel_wait(budget)
    files.disarm()
    if later and budget.recovering:
        launch_check(budget, later)
    files.prune()


def resume(budget, previous):
    if files.env().get("ADVISOR_AGENT_SANDBOX") == "on":
        budget.ctl("start", BROKER)
    prev_timers = timers(previous)
    if prev_timers:
        budget.ctl("start", *prev_timers)
    if BRIDGE in previous["files"]:
        budget.ctl("start", BOT)


def marker_or_resume(budget):
    try:
        marker = read(PENDING)
        if marker["phase"] not in ("drain", "switch") or not marker["backup"]:
            raise ValueError
        return marker
    except (ValueError, KeyError, TypeError):
        print("broken deployment marker, recovering live services", flush=True)
        if files.JOURNAL.exists():
            marker = read(files.JOURNAL)
            atomic_write_json(PENDING, marker)
            return marker
        # No transaction to undo. Release any bridge waiting on the damaged trigger.
        PENDING.replace(STORE / "broken-marker")
        previous = read(CURRENT) if CURRENT.exists() else dict(files=[BRIDGE])
        resume(budget, previous)


def restore(budget):
    budget.end = budget.start + 426
    budget.recovering = True
    marker = marker_or_resume(budget)
    if not marker:
        return
    source = STORE / marker["backup"]
    previous = read(source / "version.json")
    if marker["phase"] == "drain":
        resume(budget, previous)
        files.disarm()
        files.prune()
        return
    units = timers(marker["target"])
    if units:
        budget.ctl("stop", *units, required=False)
    budget.ctl("stop", BOT, required=False)
    budget.ctl("stop", BROKER, required=False)
    files.install(source, previous, marker["target"])
    settings.restore(marker["backup"])
    later = activate(budget, previous)
    accept(budget, previous, later)
    if BRIDGE in previous["files"]:
        budget.notified = True
        network(budget, "notice")


def prepare_settings(budget, key, mode, previous, inputs):
    folder = settings.save(key)
    if mode == "--apply":
        budget.run("configure", "bash", ROOT / "scripts/apply_secrets.sh", "--configure", folder / "after",
                   env=inputs)
    if mode == "--rollback":
        settings.prepare_rollback(folder, previous["history"][0])
    return folder


def switch(budget, mode, source, target, previous, hashes, inputs=None):
    idle(budget, previous)
    key = files.snapshot(previous)
    if mode != "--rollback":
        history = [key] if BRIDGE in previous["files"] else []
        target["history"] = (history + previous["history"])[:2]
    marker = dict(backup=key, phase="drain", target=target)
    files.UNCONFIRMED.unlink(missing_ok=True)
    files.mark(marker)
    try:
        pause(budget, previous, hashes)
        folder = prepare_settings(budget, key, mode, previous, inputs)
        files.mark(dict(marker, phase="switch"))
        files.install(source, target, previous)
        settings.publish(folder)
        if mode != "--rollback":
            budget.run("host setup", "bash", HOST, "--setup", limit=12)
        later = activate(budget, target, key if BRIDGE in previous["files"] else None)
        accept(budget, target, later)
    except Exception as exc:
        if not isinstance(exc, Waiting):
            print("deployment failed:", safe(exc), flush=True)
        if PENDING.exists():
            restore(budget)
        raise
    if mode == "--rollback":
        budget.notified = True
        network(budget, "notice")


def cancel_wait(budget):
    if WAITING.exists():
        WAITING.unlink()
        budget.ctl("disable", "--now", files.RETRY, required=False)
    (STORE / "inputs.json").unlink(missing_ok=True)
    for path in STORE.glob("stage-*"):
        shutil.rmtree(path)


def queue(budget, mode, stage, target, previous):
    if mode == "--apply":
        budget.run("save private inputs", "bash", ROOT / "scripts/apply_secrets.sh",
                   "--save-inputs", STORE / "inputs.json")
    data = dict(mode=mode, stage=stage.name, target=target, previous=previous,
                expires=time.time()+43200, digest=files.fingerprint(stage, target))
    atomic_write_json(WAITING, data)
    try:
        budget.ctl("enable", "--now", files.RETRY)
    except Exception:
        cancel_wait(budget)
        raise


def expired(budget, job):
    if time.time() < job["expires"]:
        return False
    cancel_wait(budget)
    budget.notified = True
    network(budget, "expired")
    return True


def retry(budget):
    if not WAITING.exists():
        budget.ctl("disable", "--now", files.RETRY, required=False)
        return
    try:
        job = read(WAITING)
        if expired(budget, job):
            return
        stage, previous = STORE / job["stage"], job["previous"]
        idle(budget, previous)
        if files.fingerprint(stage, job["target"]) != job["digest"]:
            raise Failure("waiting stage changed")
        hashes = verify(budget, stage, previous) if job["mode"] != "--rollback" else None
        if expired(budget, job):
            return
        inputs = None
        if job["mode"] == "--apply":
            inputs = dict(os.environ, **read(STORE / "inputs.json"))
        switch(budget, job["mode"], stage, job["target"], previous, hashes, inputs)
    except Waiting as exc:
        print("waiting for a quiet moment:", exc, flush=True)
        return
    except Exception:
        cancel_wait(budget)
        if not budget.notified:
            network(budget, "failed")
        raise
    cancel_wait(budget)
    print("deployment verified")


def deploy(budget, mode, names):
    files.prune()
    for path in [*PRIVATE.glob("deploy-trial-*"), *STORE.glob("candidate-*")]:
        shutil.rmtree(path)
    previous = read(CURRENT) if CURRENT.exists() else files.legacy(names)
    if mode == "--rollback":
        if not previous["history"]:
            raise Failure("no earlier version")
        stage = STORE / previous["history"][0]
        target = read(stage / "version.json")
        target["history"] = previous["history"][1:]
        hashes = None
    elif mode in ("--apply", "--deploy"):
        stage = Path(tempfile.mkdtemp(dir=STORE, prefix="candidate-"))
        try:
            target = files.stage(stage, names)
            if BRIDGE not in previous["files"]:
                budget.run("runtime provision", "bash", HOST, "--provision", limit=35)
            hashes = verify(budget, stage, previous)
        except Exception:
            shutil.rmtree(stage)
            raise
    else:
        raise Failure("unknown deployment mode")
    cancel_wait(budget)
    if mode != "--rollback":
        stage = stage.rename(STORE / ("stage-" + stage.name.split("-")[1]))
    files.arm_recovery()
    budget.ctl("daemon-reload")
    budget.ctl("reset-failed", files.RECOVERY, "legal-advisor-recovery.service", required=False)
    budget.ctl("enable", files.RECOVERY)
    budget.ctl("restart", files.RECOVERY)
    try:
        switch(budget, mode, stage, target, previous, hashes)
    except Waiting as exc:
        budget.end = budget.start + 300
        queue(budget, mode, stage, target, previous)
        print("waiting for a quiet moment:", exc, flush=True)
        return
    finally:
        if mode != "--rollback" and not WAITING.exists():
            shutil.rmtree(stage, ignore_errors=True)
    print("deployment verified")


def safe(exc):
    return str(exc) if isinstance(exc, Failure) else type(exc).__name__


def main():
    os.umask(0o077)
    STORE.mkdir(parents=True, exist_ok=True)
    PRIVATE.chmod(0o700)
    STORE.chmod(0o700)
    mode = sys.argv[1]
    with (STORE / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if mode == "--recover" else fcntl.LOCK_NB))
        except BlockingIOError:
            if mode == "--retry":
                return
            raise
        budget = Budget()
        if PENDING.exists():
            restore(budget)
            if mode not in ("--recover", "--retry"):
                raise Failure("interrupted deployment repaired")
        elif mode == "--retry":
            retry(budget)
        elif mode != "--recover":
            deploy(budget, mode, files.manifest(sys.argv[2:]))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("deployment stopped:", safe(exc), file=sys.stderr)
        sys.exit(1)
