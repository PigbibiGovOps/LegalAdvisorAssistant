"""Bring back a dated state and its originals, or rehearse that in a private folder."""
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import tempfile

import originals
import trusted_files as files
from legal_deadlines import TZ
from trusted_runtime import private_cwd, private_dir


def latest(backup, folder):
    rows = json.loads(backup.rclone("lsjson", folder, "--files-only", "--max-depth", "1"))
    dates = [(backup.dated(row["Path"]), len(row["Path"]), row["Path"]) for row in rows if backup.dated(row["Path"])]
    day, _, name = max(dates)
    if day > datetime.now(TZ).date():
        raise ValueError("Backup is in the future")
    return folder + "/" + name


def destination(key, roots):
    prefix, sep, name = key.partition("/")
    rel = Path(name)
    if not sep or not originals.allowed(rel) or str(rel) != name or ".." in rel.parts:
        raise ValueError("Invalid inventory path")
    return roots[prefix] / rel


def download(run, remote, folder, target, key, row):
    source = folder + "/originals/" + row["sha256"]
    if row.get("cloud"):
        source = remote.rstrip("/") + ("" if remote.endswith(":") else "/") + key[6:]
    run("copyto", source, str(target))
    if originals.digest(target)[0] != row["sha256"]:
        raise ValueError("Original did not verify")


def place(source, path, row):
    if files.is_file(path):
        if originals.digest(path)[0] != row["sha256"]:
            raise ValueError("A different file is already there")
        return
    with files.open_local(source) as src, files.atomic_output(path, replace=False) as dst:
        shutil.copyfileobj(src, dst)
        if row["protected"]:
            os.fchmod(dst.fileno(), 0o400)


def fetch(run, remote, folder, temp, manifest, apply):
    """One file at a time. Anything that fails is named and never stops the others."""
    bases = originals.roots()
    failed = [key for key in (*manifest["skipped"], *manifest["pending"]) if key not in manifest["entries"]]
    for key, row in manifest["entries"].items():
        # The synchronized folder is the owner's own copy, only the extra objects need a rehearsal.
        if not apply and row.get("cloud"):
            continue
        target = temp / "original"
        try:
            download(run, remote, folder, target, key, row)
            if apply:
                place(target, destination(key, bases), row)
        except originals.ERRORS:
            failed.append(key)
        target.unlink(missing_ok=True)
    return failed


def rehearse(run, remote, folder, temp, manifest):
    # Files that were never uploaded have their own notice.
    known = {*manifest["skipped"], *manifest["pending"]}
    failed = [key for key in fetch(run, remote, folder, temp, manifest, False) if key not in known]
    originals.forget(manifest["entries"][key]["sha256"] for key in failed)
    files.write_json(private_dir() / "restore_status.json", {"missing": failed})
    return 0


def recover(backup, remote, apply=False):
    folder = backup.destination(remote)
    files.write_json(private_dir() / "restore_status.json", {"missing": []})
    with tempfile.TemporaryDirectory(dir=private_cwd()) as name:
        temp = Path(name)
        archive = temp / "state.tar.gz"
        backup.rclone("copyto", latest(backup, folder), str(archive))
        manifest = {}
        backup.read_archive(archive, manifest)
        manifest = manifest or dict(entries={}, pending=[], skipped=[], roots={})
        if not apply:
            return rehearse(backup.rclone, remote, folder, temp, manifest)
        if manifest["roots"] and manifest["roots"] != {k: str(v) for k, v in originals.roots().items()}:
            raise ValueError("Use the original installation paths")
        backup.restore(archive, True)
        failed = fetch(backup.rclone, remote, folder, temp, manifest, True)
    if not manifest["roots"]:
        print("已恢复记录，这份旧备份没有包含原件。")
    if failed:
        print("已恢复记录和能核对的原件，以下文件没能恢复。")
        print("\n".join(sorted(failed)))
    return 3 if failed else 0
