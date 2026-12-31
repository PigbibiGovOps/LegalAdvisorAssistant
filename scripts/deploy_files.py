"""Release manifests contain code only. Runtime state never enters the release history."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import uuid

from io_utils import atomic_write_json, load_dotenv_file

ROOT = Path(__file__).resolve().parents[1]
HOME = Path.home()
PRIVATE = HOME / ".config/legal-advisor"
WORK = Path(os.getenv("ADVISOR_WORKSPACE") or HOME / "legal-advisor").absolute()
UNITS = HOME / ".config/systemd/user"
STORE = PRIVATE / "deployment"
PENDING = STORE / "unfinished.json"
WAITING = STORE / "waiting.json"
JOURNAL = STORE / "journal.json"
RETRY = "legal-advisor-retry.timer"
RECOVERY = "legal-advisor-recovery.path"
CURRENT = STORE / "current.json"
UNCONFIRMED = STORE / "unconfirmed.json"
BRIDGE = "scripts/telegram_agy_bridge.py"
ROOTS = {"scripts": WORK / "scripts", "config": WORK / "config", "advisor": WORK,
         "deploy": UNITS, "skills": HOME / ".agents/skills"}


def read(path):
    return json.loads(path.read_text())


def env():
    return load_dotenv_file(PRIVATE / "bot.env")


def revision():
    sha = os.getenv("GITHUB_SHA", "")
    if not sha:
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, timeout=4, text=True).strip()
    if not re.fullmatch("[a-f0-9]{40,64}", sha):
        raise ValueError("invalid revision")
    return sha


def manifest(scripts):
    paths = [f"scripts/{name}" for name in scripts]
    paths.extend(f"advisor/{name}.md" for name in ("SOUL", "TOOLS", "AGENTS"))
    for pattern in ("config/*.json", "deploy/*.service", "deploy/*.timer",
                    "skills/legal-advisor/**/*.md", "scripts/adapters/*.py"):
        paths.extend(str(path.relative_to(ROOT)) for path in sorted(ROOT.glob(pattern)))
    return paths


def live(name):
    top, tail = name.split("/", 1)
    dest = ROOTS[top] / tail
    if ".." in dest.parts or not dest.is_relative_to(ROOTS[top]) or dest.is_symlink():
        raise ValueError("unsafe release member")
    if dest.parent.resolve() != dest.parent:
        raise ValueError("symlinked installation")
    return dest


def copy(source, dest):
    if not source.is_file() or source.is_symlink():
        raise ValueError("missing release member")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, dest)
    dest.chmod(0o700 if source.suffix in (".py", ".sh") else 0o600)


def stage(target, names):
    for name in names:
        copy(ROOT / name, target / name)
    return dict(commit=revision(), files=names)


def legacy(names):
    # Pre-guard installations have no revision stamp. Never label old files with the incoming SHA.
    present = [name for name in names if live(name).is_file()]
    sha = "unrecorded"
    event = os.getenv("GITHUB_EVENT_PATH")
    if event and Path(event).is_file():
        before = read(Path(event)).get("before", "")
        if re.fullmatch("[a-f0-9]{40}", before) and int(before, 16):
            sha = before
    if present and all(live(p).read_bytes() == (ROOT / p).read_bytes() for p in present):
        sha = revision()
    return dict(files=present, commit=sha, history=[])


def snapshot(previous):
    key = uuid.uuid4().hex
    dest = STORE / key
    dest.mkdir()
    for name in previous["files"]:
        copy(live(name), dest / name)
    atomic_write_json(dest / "version.json", previous)
    return key


def prune():
    keep = read(CURRENT)["history"] if CURRENT.exists() else []
    if UNCONFIRMED.exists():
        keep = [*keep, read(UNCONFIRMED)["marker"]["backup"]]
    for folder in (STORE, STORE / "settings"):
        for path in folder.glob("*"):
            if path.is_dir() and re.fullmatch("[a-f0-9]{32}", path.name) and path.name not in keep:
                shutil.rmtree(path)


def replace(source, name):
    path = live(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(".deploy-" + path.name)
    temp.unlink(missing_ok=True)
    copy(source / name, temp)
    os.replace(temp, path)
    if path.suffix == ".py":
        for cache in (path.parent / "__pycache__").glob(path.stem + ".*.pyc"):
            cache.unlink(missing_ok=True)


def install(source, version, other):
    # All readers are stopped. Every replacement is atomic within its own filesystem.
    for name in version["files"]:
        replace(source, name)
    for name in set(other["files"]) - set(version["files"]):
        path = live(name)
        path.with_name(".deploy-" + path.name).unlink(missing_ok=True)
        path.unlink(missing_ok=True)


def state_files():
    settings = env()

    def setting(name, default):
        return Path(settings.get(name) or os.getenv(name) or default).expanduser()

    cases = setting("LEGAL_CASES_DIR", HOME / "LegalCases")
    directory = setting("LEGAL_CASE_STATE_DIR", cases / "案件状态")
    ledger = cases / "案件总台账.md"
    if not ledger.is_file():
        ledger = HOME / "Dropbox/案件总台账.md"
    yield setting("LEGAL_LEDGER_PATH", ledger), "LegalCases/案件总台账.md"
    for path in directory.glob("*.json"):
        yield path, "LegalCases/案件状态/" + path.name
    for name, key in (("deadline_notify_state", "DEADLINE_NOTIFY_STATE_FILE"), ("followups", "FOLLOWUPS_FILE"),
                      ("daily_review", ""), ("owner-outcomes", ""), ("petition_cursor", "PETITION_WATCH_CURSOR_FILE")):
        filename = name + ".json"
        yield setting(key, PRIVATE / filename), ".config/legal-advisor/" + filename


def capture(dest=None):
    hashes = {}
    for path, name in state_files():
        if path.is_symlink():
            raise ValueError("unsafe state")
        if not path.exists():
            continue
        raw = path.read_bytes()
        if name.endswith(".json"):
            json.loads(raw)
        hashes[name] = hashlib.sha256(raw).digest()
        if dest:
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            target.chmod(0o400)
    return hashes


def fingerprint(stage, target):
    h = hashlib.sha256()
    for name in target["files"]:
        h.update(hashlib.sha256((stage / name).read_bytes()).digest())
    return h.hexdigest()


def mark(marker):
    # The independent journal survives truncation of the path unit's trigger.
    atomic_write_json(JOURNAL, marker)
    atomic_write_json(PENDING, marker)


def disarm():
    PENDING.unlink()
    JOURNAL.unlink(missing_ok=True)
    (STORE / "challenge").unlink(missing_ok=True)


def confirm(stamp, passed):
    """A late failed check puts the update which launched it back into recovery."""
    if not UNCONFIRMED.exists():
        return
    with (STORE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        late = read(UNCONFIRMED) if UNCONFIRMED.exists() else {}
        if late.get("stamp") == stamp:
            if not passed:
                mark(late["marker"])
            UNCONFIRMED.unlink()


def arm_recovery():
    """Refresh the independent controller and units on every verified deployment."""
    from io_utils import atomic_write_text
    helper = STORE / "recovery/scripts"
    sources = ("deploy_guard.py", "deploy_settings.py", "deploy_files.py", "deploy_trial.py", "deploy_probe.py",
               "deploy_health.py", "deploy_host.sh", "sandbox_mode.sh", "sandbox_health.py", "sandbox_check.py",
               "wait_bridge_idle.py", "trusted_runtime.py", "trusted_files.py", "io_utils.py", "apply_secrets.sh", "setup_playwright_mcp.sh")
    for name in sources:
        atomic_write_text(helper / name, (ROOT / "scripts" / name).read_text())
    for name in ("advisor/MEMORY.md", "config/autonomy.example.json"):
        atomic_write_text(STORE / "recovery" / name, (ROOT / name).read_text())
    atomic_write_text(STORE / "workspace", str(WORK))
    root = "%h/.config/legal-advisor/deployment"
    limits = "[Unit]\nStartLimitIntervalSec=600\nStartLimitBurst=3\n"
    atomic_write_text(UNITS / RECOVERY, f"""{limits}
[Path]
PathExists={root}/unfinished.json
TriggerLimitIntervalSec=600
TriggerLimitBurst=3

[Install]
WantedBy=default.target
""")
    atomic_write_text(UNITS / RETRY, """[Timer]
OnActiveSec=2min
OnUnitActiveSec=2min
AccuracySec=1s

[Install]
WantedBy=timers.target
""")
    for unit, mode, seconds in ((RECOVERY, "recover", 570), (RETRY, "retry", 428)):
        header = limits if mode == "recover" else ""
        atomic_write_text(UNITS / Path(unit).with_suffix(".service"), f"""{header}
[Service]
Type=oneshot
UMask=0077
TimeoutStartSec={seconds}
TimeoutStopSec=2
ExecStart=/usr/bin/python3 -I -B {root}/recovery/scripts/deploy_guard.py --{mode}
""")
