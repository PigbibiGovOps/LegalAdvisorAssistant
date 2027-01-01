"""Originals next to the state backup, against a fake rclone."""
import isolated_home  # noqa: F401
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from types import SimpleNamespace
from unittest.mock import patch

import host_health
import originals
import state_backup as backup
import trusted_files as files

REMOTE = "gdrive:private/cases"
FAKE = '''
import hashlib, json, os, shutil, sys
from pathlib import Path
cmd, *args = sys.argv[1:]
home = Path.home()
def path(name):
    return home / "cloud" / name.split(":", 1)[1] if name.startswith("gdrive:") else Path(name)
with (home / "log").open("a") as log:
    print(cmd, *args, file=log)
if cmd == "listremotes":
    print("gdrive:")
elif cmd == "lsjson" and "--recursive" in args and (home / "unlisted").exists():
    sys.exit(5)
elif cmd == "lsjson":
    base = path(args[0])
    paths = base.rglob("*") if "--recursive" in args else base.glob("*")
    print(json.dumps([dict(Path=str(p.relative_to(base)), IsDir=False,
                           Hashes={"md5": hashlib.md5(p.read_bytes()).hexdigest()}) for p in paths if p.is_file()]))
elif cmd == "cat":
    sys.stdout.buffer.write(path(args[0]).read_bytes())
elif cmd == "copyto":
    if (home / "refuse").exists() and "originals" in args[1]:
        sys.exit(1)
    src, dest = map(path, args[:2])
    dest.parent.mkdir(exist_ok=True, parents=True)
    shutil.copyfile(src, dest)
elif cmd == "deletefile":
    path(args[0]).unlink()
else:
    sys.exit(2)
'''


def cli(*args):
    return subprocess.run([sys.executable, "-I", backup.__file__, *args, "--remote", REMOTE], capture_output=True, text=True)


def _fake_rclone(*argv):
    cmd, *args = argv
    home = Path.home()
    def path(name):
        return home / "cloud" / name.split(":", 1)[1] if name.startswith("gdrive:") else Path(name)
    with (home / "log").open("a") as log:
        print(cmd, *args, file=log)
    if cmd == "listremotes":
        return b"gdrive:\n"
    if cmd == "lsjson" and "--recursive" in args and (home / "unlisted").exists():
        raise subprocess.CalledProcessError(5, ["rclone", *argv])
    if cmd == "lsjson":
        base = path(args[0])
        paths = base.rglob("*") if "--recursive" in args else base.glob("*")
        rows = [
            dict(
                Path=str(p.relative_to(base)),
                IsDir=False,
                Hashes={"md5": hashlib.md5(p.read_bytes()).hexdigest()},
            )
            for p in paths
            if p.is_file()
        ]
        return (json.dumps(rows) + "\n").encode()
    if cmd == "cat":
        return path(args[0]).read_bytes()
    if cmd == "copyto":
        if (home / "refuse").exists() and "originals" in args[1]:
            raise subprocess.CalledProcessError(1, ["rclone", *argv])
        src, dest = map(path, args[:2])
        dest.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(src, dest)
        return b""
    if cmd == "deletefile":
        path(args[0]).unlink()
        return b""
    raise subprocess.CalledProcessError(2, ["rclone", *argv])


def run_cli(*args):
    out, err = io.StringIO(), io.StringIO()
    with patch.object(backup, "rclone", side_effect=_fake_rclone), \
         patch.object(sys, "argv", [backup.__file__, *args, "--remote", REMOTE]), \
         redirect_stdout(out), redirect_stderr(err):
        rc = backup.main()
    return SimpleNamespace(returncode=int(rc or 0), stdout=out.getvalue(), stderr=err.getvalue())


def next_day():
    os.utime(backup.marker(), (1, 1))


def lists():
    return originals.cached(backup.private_dir() / "originals_status.json")


def saving(home, objects, check):
    roots = originals.roots()
    files.write_text(backup.paths()["MEMORY.md"], "记忆")
    files.write_text(roots["cases"] / "甲/同步.pdf", "cloud")
    remote = home / "cloud/private/cases/甲"
    remote.mkdir(parents=True)
    (remote / "同步.pdf").write_text("cloud")
    ruling = roots["cases"] / "乙/决定书.pdf"
    files.write_text(ruling, "issued")
    ruling.chmod(0o444)
    files.write_text(roots["inbox"] / "照片 1.jpg", "photo")
    files.write_text(roots["records"] / "yi.json", "{}")
    for name in ("cookies.json", "bot.env", "sessions/a.jpg", ".private.pdf"):
        files.write_text(roots["inbox"] / name, "excluded")
    (roots["cases"] / "alias.pdf").symlink_to(roots["inbox"] / "bot.env")
    (home / "unlisted").touch()
    check("ORIGINALS state is saved although the cloud list fails", cli("backup").returncode == 0
          and backup.marker().exists() and set(lists()["pending"]) == {"cases/甲/同步.pdf", "cases/乙/决定书.pdf"})
    (home / "unlisted").unlink()
    run_cli("backup")
    texts = {p.read_text() for p in objects.iterdir()}
    check("ORIGINALS only local files are copied, no private files or links",
          texts == {"issued", "photo", "{}"} and not lists()["pending"])
    (home / "log").unlink()
    run_cli("backup")
    check("ORIGINALS a finished day is quiet", not (home / "log").exists())
    files.write_text(roots["inbox"] / "新.txt", "new")
    next_day()
    with patch.object(originals, "digest", wraps=originals.digest) as read, patch.object(originals, "BUDGET", -1), \
         patch.object(backup, "rclone", side_effect=_fake_rclone):
        backup.backup(REMOTE)
        check("ORIGINALS without time the state is saved anyway", not read.called and backup.marker().stat().st_mtime > 1
              and len(lists()["pending"]) == 5)
    with patch.object(originals, "digest", wraps=originals.digest) as read, patch.object(originals, "LIMIT", 2), \
         patch.object(backup, "rclone", side_effect=_fake_rclone):
        backup.backup(REMOTE)
        check("ORIGINALS unchanged files are not read again and large ones are named",
              read.call_count == 1 and lists()["skipped"] == ["inbox/新.txt"] and "新.txt" in host_health.file_notice("originals"))
    archive = max((home / "cloud/private/法律顾问备份").glob("*.tar.gz"))
    with tarfile.open(archive) as tar:
        saved = json.load(tar.extractfile(originals.MANIFEST))
    check("ORIGINALS the resumed run of a day saves its complete list", len(saved["entries"]) == 5 and not saved["pending"])
    (home / "refuse").touch()
    next_day()
    run_cli("backup")
    check("ORIGINALS one failing upload does not stop the state", list(lists()["pending"]) == ["inbox/新.txt"])
    (home / "refuse").unlink()
    run_cli("backup")
    next_day()
    run_cli("backup")


def restoring(home, objects, check):
    result = cli("recover")
    check("RESTORE rehearsal is silent", (result.returncode, result.stdout, host_health.named("restore")) == (0, "", []))
    ruling = next(p for p in objects.iterdir() if p.read_text() == "issued")
    ruling.write_text("broken")
    run_cli("recover")
    check("RESTORE rehearsal names a damaged file", "决定书.pdf" in host_health.file_notice("restore"))
    next_day()
    run_cli("backup")
    check("RESTORE the damaged copy is replaced", ruling.read_text() == "issued" and not run_cli("recover").returncode
          and not host_health.named("restore"))
    next(p for p in objects.iterdir() if p.read_text() == "photo").unlink()
    for folder in ("LegalCases", "legal-advisor", ".config"):
        shutil.rmtree(home / folder)
    result = cli("recover", "--apply")
    roots = originals.roots()
    path = roots["cases"] / "乙/决定书.pdf"
    check("RESTORE a lost computer gets everything intact back and the rest is named",
          result.returncode == 3 and "照片 1.jpg" in result.stdout and path.read_text() == "issued"
          and not path.stat().st_mode & 0o222 and (roots["cases"] / "甲/同步.pdf").read_text() == "cloud"
          and backup.paths()["MEMORY.md"].read_text() == "记忆")
    other = roots["inbox"] / "新.txt"
    other.write_text("different")
    check("RESTORE a different local file is kept and named", "新.txt" in run_cli("recover", "--apply").stdout
          and other.read_text() == "different")
    archive = max((home / "cloud/private/法律顾问备份").glob("*.tar.gz"))
    backup.snapshot(archive)
    check("RESTORE archive from before this version", not run_cli("recover").returncode
          and "没有包含原件" in run_cli("recover", "--apply").stdout)
    archive.write_bytes(b"broken")
    check("RESTORE broken archive fails", cli("recover").returncode == 1)


def run(root, check):
    home = root / "recovery"
    home.mkdir()
    fake = home / "rclone"
    fake.write_text("#!" + sys.executable + "\n" + FAKE)
    fake.chmod(0o700)
    env = dict(HOME=str(home), RCLONE_BIN=str(fake), PATH=os.environ["PATH"])
    with patch.dict(os.environ, env, clear=True):
        objects = home / "cloud/private/法律顾问备份/originals"
        saving(home, objects, check)
        restoring(home, objects, check)
