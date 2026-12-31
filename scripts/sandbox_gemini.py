"""Seed the isolated Gemini home from explicitly named host login/config files."""
import os
import secrets
import shutil
import stat
from pathlib import Path

from broker_files import directory_fd
from trusted_files import open_below
from trusted_runtime import private_dir

LOGIN = {"antigravity-oauth-token", "google_accounts.json", "oauth_creds.json"}
# Static CLI preferences/installation identity. Never import sessions, MCP servers or permissions.
CONFIG = {"installation_id", "config.json", "user_settings.json", "preferences.json"}
CONFIG_DIRS = {Path("."), Path("config"), Path("antigravity-cli")}
SKIP = {"brain", "conversations", "history", "logs", "log", "cache", "tmp"}
CONFIG_LIMIT = 64 * 1024


def gemini_copy():
    return private_dir() / "sandbox-state/gemini"


def seed_file(source, parent, name, staging, login):
    info = os.fstat(source.fileno())
    if not login and info.st_size > CONFIG_LIMIT:
        return
    try:
        existing = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if stat.S_ISREG(existing.st_mode) and existing.st_mtime_ns >= info.st_mtime_ns:
            return
    except FileNotFoundError:
        pass
    # Stage outside the writable mount, so even a concurrent sandbox cannot substitute the temp file.
    temp = ".seed-" + secrets.token_hex(16)
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=staging)
    try:
        with os.fdopen(fd, "wb") as out:
            if login:
                shutil.copyfileobj(source, out)
            else:
                data = source.read(CONFIG_LIMIT + 1)
                if len(data) > CONFIG_LIMIT:
                    return
                out.write(data)
            out.flush()
            os.fchmod(out.fileno(), 0o600)
            os.utime(out.fileno(), ns=(info.st_atime_ns, info.st_mtime_ns))
        os.replace(temp, name, src_dir_fd=staging, dst_dir_fd=parent)
    finally:
        try:
            os.unlink(temp, dir_fd=staging)
        except FileNotFoundError:
            pass


def seed_tree(host, dest, staging):
    with directory_fd(host, ()) as root:
        for path, dirs, names, parent in os.fwalk(".", dir_fd=root, follow_symlinks=False):
            dirs[:] = [d for d in dirs if d.casefold() not in SKIP]
            rel = Path(path)
            permitted = LOGIN | CONFIG if rel in CONFIG_DIRS else LOGIN
            for name in permitted.intersection(names):
                if not stat.S_ISREG(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode):
                    continue
                with open_below(host / rel / name, roots=[(host, host)]) as src:
                    with directory_fd(dest, rel.parts, create=True) as target:
                        seed_file(src, target, name, staging, name in LOGIN)


def overlay_target(dest, rel):
    with directory_fd(dest, rel.parts[:-1], create=True) as parent:
        try:
            info = os.stat(rel.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return  # bubblewrap creates the file mount point.
        if not stat.S_ISREG(info.st_mode):
            raise OSError("Invalid Gemini configuration mount point")


def seed(overlays=()):
    dest = gemini_copy()
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    host = Path.home() / ".gemini"
    with directory_fd(dest.parent, ("gemini",), create=True) as root:
        os.fchmod(root, 0o700)
    if host.exists():
        with directory_fd(dest.parent, ()) as staging:
            seed_tree(host, dest, staging)
    for rel in overlays:
        overlay_target(dest, rel)
    return dest
