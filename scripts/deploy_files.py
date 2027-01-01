"""Release manifests contain code only. Runtime state never enters the release history."""
import fcntl
import hashlib
import importlib.util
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


def live(name, _checked_parents=None):
    top, tail = name.split("/", 1)
    dest = ROOTS[top] / tail
    if ".." in dest.parts or not dest.is_relative_to(ROOTS[top]) or dest.is_symlink():
        raise ValueError("unsafe release member")
    parent = dest.parent
    if _checked_parents is None or parent not in _checked_parents:
        if parent.resolve() != parent:
            raise ValueError("symlinked installation")
        if _checked_parents is not None:
            _checked_parents.add(parent)
    return dest


def _write_mode(dest, raw, mode):
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as out:
            out.write(raw)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _copy_pyc(source, dest, src_bytes=None, *, atomic=True, _made_dirs=None):
    """Preserve a verified CHECKED_HASH bytecode cache whose hash matches the exact source bytes."""
    if source.suffix != ".py":
        return
    try:
        pyc = Path(importlib.util.cache_from_source(str(source)))
        if not pyc.is_file() or pyc.is_symlink():
            return
        with pyc.open("rb") as fh:
            header = fh.read(16)
            if (
                len(header) < 16
                or header[:4] != importlib.util.MAGIC_NUMBER
                or int.from_bytes(header[4:8], "little") != 3
            ):
                return
            raw_src = source.read_bytes() if src_bytes is None else src_bytes
            if header[8:16] != importlib.util.source_hash(raw_src):
                return
            pyc_raw = header + fh.read()
        dest_dir = dest.parent / "__pycache__"
        if _made_dirs is None or dest_dir not in _made_dirs:
            dest_dir.mkdir(parents=True, exist_ok=True)
            if _made_dirs is not None:
                _made_dirs.add(dest_dir)
        dest_pyc = dest_dir / pyc.name
        if atomic:
            temp_pyc = dest_pyc.with_name(".deploy-" + pyc.name)
            temp_pyc.unlink(missing_ok=True)
            _write_mode(temp_pyc, pyc_raw, 0o600)
            os.replace(temp_pyc, dest_pyc)
        else:
            _write_mode(dest_pyc, pyc_raw, 0o600)
    except OSError:
        return


def copy(source, dest, _made_dirs=None):
    if not source.is_file() or source.is_symlink():
        raise ValueError("missing release member")
    parent = dest.parent
    if _made_dirs is None or parent not in _made_dirs:
        parent.mkdir(parents=True, exist_ok=True)
        if _made_dirs is not None:
            _made_dirs.add(parent)
    raw = source.read_bytes()
    mode = 0o700 if source.suffix in (".py", ".sh") else 0o600
    _write_mode(dest, raw, mode)
    return raw


def stage(target, names):
    made_dirs = set()
    for name in names:
        src, dst = ROOT / name, target / name
        raw = copy(src, dst, made_dirs)
        _copy_pyc(src, dst, raw, atomic=False, _made_dirs=made_dirs)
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
    checked_parents, made_dirs = set(), set()
    for name in previous["files"]:
        src, dst = live(name, checked_parents), dest / name
        raw = copy(src, dst, made_dirs)
        _copy_pyc(src, dst, raw, atomic=False, _made_dirs=made_dirs)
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


def replace(source, name, _checked_parents=None, _made_dirs=None, _pycache_map=None):
    path = live(name, _checked_parents)
    parent = path.parent
    if _made_dirs is None or parent not in _made_dirs:
        parent.mkdir(parents=True, exist_ok=True)
        if _made_dirs is not None:
            _made_dirs.add(parent)
    temp = path.with_name(".deploy-" + path.name)
    temp.unlink(missing_ok=True)
    src = source / name
    raw = copy(src, temp, _made_dirs)
    os.replace(temp, path)
    if path.suffix == ".py":
        cache_dir = parent / "__pycache__"
        if _pycache_map is not None:
            if cache_dir not in _pycache_map:
                by_stem = {}
                if cache_dir.is_dir():
                    with os.scandir(cache_dir) as it:
                        for entry in it:
                            if entry.name.endswith(".pyc"):
                                by_stem.setdefault(entry.name.partition(".")[0], []).append(Path(entry.path))
                _pycache_map[cache_dir] = by_stem
            for cache in _pycache_map[cache_dir].pop(path.stem, ()):
                cache.unlink(missing_ok=True)
        else:
            for cache in cache_dir.glob(path.stem + ".*.pyc"):
                cache.unlink(missing_ok=True)
        _copy_pyc(src, path, raw, atomic=True, _made_dirs=_made_dirs)


def install(source, version, other):
    # All readers are stopped. Every replacement is atomic within its own filesystem.
    checked_parents, made_dirs, pycache_map = set(), set(), {}
    for name in version["files"]:
        replace(source, name, checked_parents, made_dirs, pycache_map)
    for name in set(other["files"]) - set(version["files"]):
        path = live(name, checked_parents)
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
        src = ROOT / "scripts" / name
        dst = helper / name
        atomic_write_text(dst, src.read_text())
        _copy_pyc(src, dst)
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
