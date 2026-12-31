"""Save files that exist only on this computer next to the state backup, a few minutes per run."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time

import chat_activity
import trusted_files as files
from trusted_runtime import private_dir

LIMIT = 64 * 1024 * 1024
BUDGET = 240
SUFFIXES = frozenset((".pdf .doc .docx .xls .xlsx .ppt .pptx .odt .ods .rtf .ofd .csv .txt .md .eml .msg "
                      ".jpg .jpeg .png .gif .bmp .webp .heif .heic .tif .tiff .mp3 .m4a .ogg .oga .opus .wav "
                      ".amr .aac .flac .mp4 .mov .avi .mkv .webm .zip .rar .7z .bin .json").split())
PRIVATE = re.compile(r"(?:^|[._ -])(?:tokens?|cookies?|sessions?|secrets?|credentials?|passwords?|otp|"
                     r"auth|login|screenshot[s]?|browser[-_]profile|mcp-browser|cache)(?:[._ -]|$)", re.I)
MANIFEST = "originals.json"
ERRORS = (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError)


def roots():
    cases = files.cases_dir()
    ws = files.workspace_dir()
    paths = dict(cases=cases, inbox=Path(os.getenv("ADVISOR_INBOX_DIR") or ws / "inbox"),
                 outbound=Path(os.getenv("ADVISOR_OUTBOUND_DIR") or ws / "outbound"),
                 records=Path(os.getenv("LEGAL_CASE_STATE_DIR") or cases / "案件状态"))
    return {name: path.expanduser().absolute() for name, path in paths.items()}


def allowed(rel):
    return (not rel.is_absolute() and rel.suffix.lower() in SUFFIXES
            and all(not part.startswith((".", "~")) and not PRIVATE.search(part) for part in rel.parts))


def walk(root, relative=Path()):
    try:
        names = sorted(files.directory_names(root / relative))
    except OSError:
        return
    for name in names:
        rel = relative / name
        if name.startswith((".", "~")) or PRIVATE.search(name):
            continue
        if files.is_dir(root / rel):
            yield from walk(root, rel)
        elif allowed(rel) and files.is_file(root / rel):
            yield rel


def sources():
    seen = set()
    for key, root in roots().items():
        root = files.local_path(root)
        for rel in walk(root):
            if root / rel not in seen:
                seen.add(root / rel)
                yield key + "/" + str(rel), root / rel


def cached(path):
    try:
        data = json.loads(files.read_text(path))
        return data if isinstance(data, dict) else {}
    except ERRORS:
        return {}


def digest(path, copy=None):
    sha, md5 = hashlib.sha256(), hashlib.md5(usedforsecurity=False)
    with files.open_local(path) as src:
        while block := src.read(1024 * 1024):
            sha.update(block)
            md5.update(block)
            if copy:
                copy.write(block)
    return sha.hexdigest(), md5.hexdigest()


def describe(path, previous):
    info = files.file_stat(path)
    row = dict(stamp=[info.st_size, info.st_mtime_ns, info.st_ino], size=info.st_size,
               protected=not info.st_mode & 0o222)
    if previous.get("stamp") == row["stamp"] and "sha256" in previous:
        return dict(row, sha256=previous["sha256"], md5=previous["md5"])
    row["sha256"], row["md5"] = digest(path)
    return row


def in_cloud(remote, run):
    """Hashes of the synchronized folder, or None when nobody could say."""
    try:
        rows = json.loads(run("lsjson", remote, "--recursive", "--files-only", "--hash",
                              "--exclude", "/法律顾问备份/**"))
        return {row["Path"]: (row.get("Hashes") or {}).get("md5") for row in rows}
    except ERRORS:
        return None


def save(path, row, temp, folder, upload):
    # Upload a private copy, the source may change meanwhile.
    target = temp / row["sha256"]
    try:
        with target.open("wb") as copy:
            if digest(path, copy)[0] != row["sha256"]:
                raise ValueError("Source changed")
        upload(target, folder + "/originals")
    finally:
        target.unlink(missing_ok=True)


def time_left(end):
    while chat_activity.busy() and time.monotonic() < end:
        time.sleep(1)
    return time.monotonic() < end


def place(key, path, row, known, saved, transfer):
    """Name the list this file belongs to, or nothing when a loss of this computer is covered."""
    # Case records change in place, so each day's version is kept.
    synced = key.startswith("cases/") and not key.startswith("cases/案件状态/")
    if row["sha256"] in saved:
        return ""
    if synced and known is None:
        return "pending"
    if synced and known.get(key[6:]) == row["md5"]:
        row["cloud"] = True
        return ""
    if row["size"] > LIMIT:
        return "skipped"
    transfer(path, row)
    saved.add(row["sha256"])
    return ""


def record(lists):
    path = private_dir() / "originals_status.json"
    with files.file_lock(path):
        since = cached(path).get("pending", {})
        now = time.time()
        pending = {key: since.get(key, now) for key in lists["pending"]}
        overdue = [key for key, start in pending.items() if now - start > 3 * 86400]
        files.write_json(path, dict(pending=pending, skipped=lists["skipped"], overdue=overdue))


def outstanding():
    return bool(cached(private_dir() / "originals_status.json").get("pending"))


def cache():
    return private_dir() / "originals_cache.json"


def inventory(remote, folder, temp, run, upload):
    end = time.monotonic() + BUDGET
    previous = cached(cache())
    hashes, entries = previous.get("files", {}), {}
    saved = set(previous.get("saved", []))
    known = in_cloud(remote, run)
    lists = dict(pending=[], skipped=[])
    for key, path in sources():
        try:
            if not time_left(end):
                raise TimeoutError
            entries[key] = row = describe(path, hashes.get(key, {}))
            place_in = place(key, path, row, known, saved, lambda p, r: save(p, r, temp, folder, upload))
        except ERRORS:
            place_in = "pending"
        if place_in:
            lists[place_in].append(key)
    cache_path = cache()
    with files.file_lock(cache_path):
        latest = cached(cache_path)
        merged_hashes = {**latest.get("files", {}), **hashes, **entries}
        merged_saved = sorted(set(latest.get("saved", [])) | saved)
        files.write_json(cache_path, dict(files=merged_hashes, saved=merged_saved))
    record(lists)
    return dict(version=1, roots={k: str(v) for k, v in roots().items()}, entries=entries, **lists)


def forget(digests):
    """Objects that a rehearsal could not find are uploaded again."""
    cache_path = cache()
    with files.file_lock(cache_path):
        data = cached(cache_path)
        data["saved"] = sorted(set(data.get("saved", [])) - set(digests))
        files.write_json(cache_path, data)
