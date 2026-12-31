"""Private configuration undo records, separate from the code snapshots."""
import hashlib
import shutil

from deploy_files import HOME, PRIVATE, STORE, read
from io_utils import atomic_write_json, atomic_write_text

SETTINGS = STORE / "settings"
PATHS = (PRIVATE / "bot.env", HOME / ".config/rclone/rclone.conf")


def digest(path):
    if path.is_symlink():
        raise ValueError("symlinked configuration")
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def save(key):
    folder = SETTINGS / key
    for path in PATHS:
        if digest(path) is not None:
            atomic_write_text(folder / "before" / path.name, path.read_bytes().decode())
    before = folder / "before"
    before.mkdir(parents=True, exist_ok=True)
    shutil.copytree(before, folder / "after")
    return folder


def matches(path, expected):
    if digest(path) == expected:
        return True
    print("preserving subsequent configuration edit", flush=True)
    return False


def write(path, source):
    if source.exists():
        atomic_write_text(path, source.read_bytes().decode())
    else:
        path.unlink(missing_ok=True)


def prepare_rollback(folder, old_key):
    old = SETTINGS / old_key
    if (old / "expected.json").exists():
        for name, expected in read(old / "expected.json").items():
            path = folder / "after" / name
            if matches(path, expected):
                write(path, old / "before" / name)


def publish(folder):
    # Journal both expected contents before the first rename, including absent files.
    expected = {p.name: digest(folder / "after" / p.name) for p in PATHS
                if digest(folder / "after" / p.name) != digest(folder / "before" / p.name)}
    atomic_write_json(folder / "expected.json", expected)
    for path in PATHS:
        if path.name in expected and matches(path, digest(folder / "before" / path.name)):
            write(path, folder / "after" / path.name)
    shutil.rmtree(folder / "after")


def restore(key):
    folder = SETTINGS / key
    if (folder / "expected.json").exists():
        expected = read(folder / "expected.json")
        for path in PATHS:
            if path.name in expected and matches(path, expected[path.name]):
                write(path, folder / "before" / path.name)
