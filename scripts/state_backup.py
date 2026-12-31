#!/usr/bin/env python3
"""Host-only snapshots of assistant state, separate from case synchronization."""
import argparse
from contextlib import contextmanager
from datetime import date, datetime
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile

if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import originals
import trusted_files as files
from trusted_runtime import private_dir, private_cwd
from followup_store import BEIJING, DAY, touch

# Archive names are stable even if a host moves individual files.
STATE = {
    "portal_playbooks.json": "PORTAL_PLAYBOOK_FILE",
    "followups.json": "FOLLOWUPS_FILE",
    "petition_queue.json": "PETITION_QUEUE_FILE",
    "deadline_notify_state.json": "DEADLINE_NOTIFY_STATE_FILE",  # Includes the IMAP checkpoint.
    "petition_cursor.json": "PETITION_WATCH_CURSOR_FILE",
    "court_cases_cursor.json": "COURT_WATCH_CURSOR_FILE",
    "12315_cursor.json": "",
    "sms_watch_cursor.json": "SMS_WATCH_CURSOR_FILE",
    "sms_daily_advisor_cursor.json": "SMS_DAILY_ADVISOR_CURSOR_FILE",
    "autonomy.json": "AUTONOMY_POLICY_FILE",
    "learned_routes.json": "LEARNED_ROUTES_FILE",  # Public gov routes only; the credential vault stays out.
    "preferences.json": "",
    "daily_review.json": "",
}
APPROVAL = re.compile(r"approvals/(?:apr_|unit_)[a-zA-Z0-9_-]+\.json")
ARCHIVE = re.compile(r"advisor-state-([0-9]{4}-[0-9]{2}-[0-9]{2})\.tar\.gz")
# Even an allowed record can carry transient delivery or login metadata.
PRIVATE_FIELD = re.compile(
    r"confirm_?code|confirmation_?code|retired_?codes|token|cookie|session|password|secret|"
    r"login|screenshot|browser_?profile|sms_?code|auth_?code|takeover_url|authorization|api_?key|(?:^|_)otp(?:_|$)", re.I
)


def configured(key, default):
    return Path(os.environ.get(key) or default).expanduser().absolute()


def paths():
    ws = files.workspace_dir()
    result = {name: configured(key, private_dir() / name) for name, key in STATE.items()}
    result.update({name: ws / name for name in ("MEMORY.md", "MEMORY_COMPACT.md")})
    pref = "config/portal_preferences.json"
    result[pref] = configured("PORTAL_PREFERENCES_FILE", ws / pref)
    return result


def approvals():
    return configured("APPROVAL_STORE_DIR", private_dir() / "approvals")


def clean(value):
    if isinstance(value, str):
        return re.sub(r"https?://[^\s]*[?&](?:access_token|token|otp)=[^\s]*", "[私密链接]", value, flags=re.I)
    if isinstance(value, list):
        return [clean(v) for v in value]
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items() if not PRIVATE_FIELD.search(k)}
    return value


def _restore_work(record):
    record.pop("review_until", None)
    for item in record.get("items", []):
        if not item.get("lease_until"):
            continue
        item.update(lease_until=0, lease_revision=0)
        if item["status"] == "active":
            item.update(status="waiting_owner", nudged=False,
                        question="恢复备份前正在跟进这件事，请核对进度后告诉我是否继续。")
            if "pending_notices" in item:
                touch(item, item["updated_at"], announce=True)


def _restore_state(name, record):
    if name == "autonomy.json" and record.get("enabled"):
        record["enabled"] = False
    elif name == "petition_queue.json":
        for row in record:
            if row.get("status") in ("QUEUED", "DISPATCHING"):
                row.update(status="NEEDS_REVIEW", note="restored_from_backup")
                row.pop("dispatch_pid", None)
    elif name == "followups.json":
        _restore_work(record)
    elif name.startswith("approvals/unit_"):
        record.pop("approved_transition", None)
        record.pop("approving_transition", None)
    elif name.startswith("approvals/apr_"):
        for field in ("approval_transition", "claiming_pid", "claiming_at", "dispatch_started"):
            record.pop(field, None)
        if record.get("status") == "PENDING":
            record.update(status="REVISION_REQUESTED", revision_note="从备份恢复，请重新核对材料并出卡。")
        elif record.get("status") in ("APPROVED", "COMMITTING"):
            record.update(status="SUBMISSION_UNKNOWN", interrupted_notice=True)


def content(name, text, *, restoring=False):
    if name.endswith(".md"):
        return text
    record = clean(json.loads(text))
    if restoring:
        _restore_state(name, record)
    return json.dumps(record, ensure_ascii=False, indent=2)


def optional_text(path):
    try:
        return files.read_text(path)
    except FileNotFoundError:
        return None


def add(archive, name, path):
    if not files.is_file(path):
        if path.exists() or path.is_symlink():
            raise ValueError("Unsafe backup source")
        return
    with files.file_lock(path):
        raw = content(name, files.read_text(path)).encode()
    info = tarfile.TarInfo(name)
    info.size, info.mode = len(raw), 0o600
    archive.addfile(info, io.BytesIO(raw))


def watch_lock():
    # Snapshot notification fingerprints and all source cursors at the same poll boundary.
    return files.file_lock(paths()["deadline_notify_state.json"].with_suffix(".watch"))


def snapshot(target, manifest=None):
    with watch_lock(), tarfile.open(target, "w:gz") as archive:
        for name, source in paths().items():
            add(archive, name, source)
        root = approvals()
        if root.exists():
            with files.file_lock(root / "units"):
                for filename in sorted(files.directory_names(root)):
                    name = "approvals/" + filename
                    if APPROVAL.fullmatch(name):
                        add(archive, name, root / filename)
        if manifest is not None:
            raw = json.dumps(manifest, ensure_ascii=False).encode()
            info = tarfile.TarInfo(originals.MANIFEST)
            info.size, info.mode = len(raw), 0o600
            archive.addfile(info, io.BytesIO(raw))
        if "MEMORY.md" not in archive.getnames():
            raise ValueError("Missing workspace memory")


@contextmanager
def bot_lock():
    """Held for the bridge lifetime, including startup, and across a restore."""
    path = Path(private_cwd()) / "bridge.lock"
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("机器人或恢复程序正在运行，请先停止再试。") from None
        yield


def read_archive(source, manifest=None):
    destinations = paths()
    plan = {}
    with tarfile.open(source, "r:gz") as archive:
        for member in archive:
            name = member.name
            if not member.isfile() or name in plan:
                raise ValueError("Invalid archive member")
            if name == originals.MANIFEST:
                if manifest is not None:
                    manifest.update(json.load(archive.extractfile(member)))
                continue
            if APPROVAL.fullmatch(name):
                destinations[name] = approvals() / Path(name).name
            if name not in destinations:
                raise ValueError("Unknown archive member")
            raw = archive.extractfile(member).read().decode()
            plan[name] = destinations[name], content(name, raw, restoring=True)
    if "MEMORY.md" not in plan:
        raise ValueError("Missing workspace memory")
    return plan


def restore(source, apply=False):
    with bot_lock(), watch_lock(), files.file_lock(approvals() / "units"):
        plan = read_archive(source)
        changes = {}
        for name, (path, text) in plan.items():
            with files.file_lock(path):
                current = optional_text(path)
            if current != text:
                changes[name] = current
                print(("新增 " if current is None else "替换 ") + name)
        if not changes:
            print("没有变化。")
        elif not apply:
            print("只预览了变化。加 --apply 才会恢复。")
        else:
            saved = Path(tempfile.mkdtemp(prefix="before-restore-", dir=private_cwd()))
            for name, current in changes.items():
                if current is not None:
                    files.write_text(saved / name, current)
            print("原文件副本保存在", saved)
            # Hold one file descriptor at a time, even with years of approvals.
            for name, original in changes.items():
                path, text = plan[name]
                with files.file_lock(path):
                    if optional_text(path) != original:
                        raise RuntimeError("恢复时有文件被其他程序更新，请检查原文件副本。")
                    files.write_text(path, text)


def destination(remote):
    label, sep, folder = remote.partition(":")
    parts = folder.strip("/").split("/")
    backup = "法律顾问备份"
    if not sep or not re.fullmatch(r"[\w.-]+", label) or label.startswith("-"):
        raise ValueError("Invalid case remote")
    if backup in parts or any(p in (".", "..") for p in parts):
        raise ValueError("Overlapping case remote")
    # A legacy root sync explicitly excludes this directory.
    return label + ":" + "/".join([*parts[:-1], backup])


def dated(name):
    match = ARCHIVE.fullmatch(name)
    if match:
        try:
            return date.fromisoformat(match[1])
        except ValueError:
            pass


def expired(rows):
    candidates = {row["Path"] for row in rows if not row["IsDir"] and dated(row["Path"])}
    ordered = sorted(candidates, reverse=True)
    months = set()
    for name in ordered[14:]:
        day = dated(name)
        month = day.year, day.month
        if len(months) < 6 and month not in months:
            months.add(month)
        else:
            yield name


def rclone(*args):
    binary = os.getenv("RCLONE_BIN") or str(Path.home() / ".local/bin/rclone")
    return subprocess.run([binary, *args], cwd=private_cwd(), capture_output=True, check=True, timeout=600).stdout


def upload(local, folder):
    remote = folder + "/" + local.name
    rclone("copyto", str(local), remote, "--ignore-times")
    # Read back even on remotes without a common rclone hash algorithm.
    data = rclone("cat", remote)
    with local.open("rb") as src:
        if len(data) != local.stat().st_size or hashlib.sha256(data).digest() != hashlib.file_digest(src, "sha256").digest():
            raise ValueError("Backup verification failed")


def marker():
    return private_dir() / "state_backup_last_good"


def backup(remote):
    folder = destination(remote)
    with files.file_lock(marker()):
        today = datetime.now(BEIJING).date()
        done = marker().exists() and datetime.fromtimestamp(marker().stat().st_mtime, BEIJING).date() == today
        if done and not originals.outstanding():
            return
        if not files.is_file(paths()["MEMORY.md"]):
            raise ValueError("Missing workspace memory")
        with tempfile.TemporaryDirectory(dir=private_cwd()) as temp:
            manifest = originals.inventory(remote, folder, Path(temp), rclone, upload)
            # A resumed run saves its complete list with the state, or a restore would miss those files.
            if done and originals.outstanding():
                return
            local = Path(temp) / f"advisor-state-{today}.tar.gz"
            snapshot(local, manifest)
            upload(local, folder)
            files.write_text(marker(), local.name)
        for name in expired(json.loads(rclone("lsjson", folder, "--files-only", "--max-depth", "1"))):
            rclone("deletefile", folder + "/" + name)


def check_age(notify, now):
    """One independent notification per outage, with a grace period on first install."""
    status = private_dir() / "backup_watch.json"
    with files.file_lock(status):
        state = json.loads(optional_text(status) or "{}")
        good = marker().stat().st_mtime if marker().exists() else state.get("since", now)
        if state.get("since") != good:
            state = {"since": good}
            files.write_json(status, state)
        if now - good > 3 * DAY and not state.get("alerted"):
            if notify("已经三天多没能备份我的记忆和跟进记录了，请检查云盘和同步服务。"):
                files.write_json(status, dict(state, alerted=True))


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("backup").add_argument("--remote", required=True)
    newest = sub.add_parser("recover")
    newest.add_argument("--remote", required=True)
    newest.add_argument("--apply", action="store_true")
    recover = sub.add_parser("restore")
    recover.add_argument("--file", type=Path, required=True)
    recover.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if os.getenv("ADVISOR_BROKER_SOCKET") or os.getenv("ADVISOR_BROKERED"):
        return 2
    try:
        if args.command == "backup":
            backup(args.remote)
        elif args.command == "recover":
            import restore_check
            return restore_check.recover(sys.modules[__name__], args.remote, args.apply)
        else:
            restore(args.file, args.apply)
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 1
    except (OSError, EOFError, ValueError, KeyError, tarfile.TarError, subprocess.SubprocessError) as exc:
        print(f"State {args.command} failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
