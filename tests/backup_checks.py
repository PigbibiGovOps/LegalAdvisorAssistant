import isolated_home  # noqa: F401
from contextlib import redirect_stdout
from datetime import date, timedelta
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
from unittest.mock import patch

import state_backup as backup
import watchdog_check as wd


def seed():
    paths = backup.paths()
    for name, path in paths.items():
        path.parent.mkdir(exist_ok=True, parents=True)
        if name.endswith(".md"):
            path.write_text("记忆 " + name)
        else:
            path.write_text(json.dumps({"value": name}))
    paths["portal_playbooks.json"].write_text('[{"id": "learned"}]')
    paths["deadline_notify_state.json"].write_text('{"mail_cursor":{"last_uid":42}}')
    paths["followups.json"].write_text('{"enabled":false,"items":[]}')
    paths["petition_queue.json"].write_text('[{"queue_id":"example"}]')
    paths["daily_review.json"].write_text('{"enabled":true,"history":[]}')
    approval = backup.approvals()
    approval.mkdir()
    for prefix in ("apr_", "unit_apr_"):
        filename = prefix + "aaabbbcccddd.json"
        path = approval / filename
        path.write_text(json.dumps(dict(approval_id="apr_aaabbbcccddd", status="SUBMITTED", summary="保留",
                                        confirm_code="planted-current", retired_codes=["planted-retired"],
                                        payload={"token": "planted-token", "cookie": "planted-cookie"},
                                        receipt={"screenshot": "planted-shot", "receipt_no": "example"})))
        paths["approvals/" + filename] = path
    for name in ("bot.env", "tokens.json", "sessions/sample.session.json", "cookies.json", "browser-profile/data",
                 "post_login_resume.json", "auth_challenge.json", "screenshots/test.png", "sandbox-state/config.json",
                 "cache/data.json", "approvals/other.json", "bridge_state.json", "sessions/artifacts/auth.jpg"):
        p = backup.private_dir() / name
        p.parent.mkdir(exist_ok=True, parents=True)
        p.write_text("planted-" + name)
    return paths


def round_trip(root, check):
    paths = seed()
    archive = root / "backup.tar.gz"
    with patch.object(backup.files, "file_lock", wraps=backup.files.file_lock) as lock:
        backup.snapshot(archive)
    locked = {c.args[0] for c in lock.call_args_list}
    check("BACKUP locks every JSON and the batch store", set(paths.values()) <= locked
          and backup.approvals() / "units" in locked)
    with tarfile.open(archive) as tar:
        contents = {m.name: tar.extractfile(m).read().decode() for m in tar}
    check("BACKUP exact allowlist, no planted secrets in files or approval snapshots",
          set(contents) == set(paths) and "planted" not in str(contents)
          and "confirm_code" not in str(contents) and "retired_codes" not in str(contents)
          and "last_uid" in contents["deadline_notify_state.json"] and "保留" in str(contents))
    apply_snapshot(check, paths, contents, archive)
    unsafe(root, check, paths, contents)


def apply_snapshot(check, paths, contents, archive):
    for path in paths.values():
        path.write_text("before")
    paths["MEMORY_COMPACT.md"].unlink()
    output = io.StringIO()
    with redirect_stdout(output):
        backup.restore(archive)
    check("BACKUP preview only", "替换 MEMORY.md" in output.getvalue() and "新增 MEMORY_COMPACT.md" in output.getvalue()
          and paths["MEMORY.md"].read_text() == "before" and not paths["MEMORY_COMPACT.md"].exists())
    cmd = [sys.executable, "-I", backup.__file__, "restore", "--file", str(archive), "--apply"]
    with backup.bot_lock():
        blocked = subprocess.run(cmd, capture_output=True)
    check("BACKUP live bridge prevents restore", blocked.returncode != 0 and "正在运行" in blocked.stderr.decode()
          and paths["MEMORY.md"].read_text() == "before")
    subprocess.run(cmd, capture_output=True, check=True)
    copies = list(Path(backup.private_cwd()).glob("before-restore-*"))
    check("BACKUP CLI round trip with private original copies",
          all(p.read_text() == contents[n] and p.stat().st_mode & 0o777 == 0o600 for n, p in paths.items())
          and len(copies) == 1 and (copies[0] / "MEMORY.md").read_text() == "before"
          and (copies[0] / "approvals/apr_aaabbbcccddd.json").read_text() == "before")


def unsafe(root, check, paths, contents):
    bad = root / "bad.tar.gz"
    with tarfile.open(bad, "w:gz") as tar:
        tar.addfile(tarfile.TarInfo("MEMORY.md"))
        tar.addfile(tarfile.TarInfo("../bot.env"))
    try:
        backup.restore(bad, True)
    except ValueError:
        check("BACKUP rejects unsafe member before writing", paths["MEMORY.md"].read_text() == contents["MEMORY.md"])
    else:
        check("BACKUP rejects unsafe member", False)
    paths["MEMORY.md"].unlink()
    paths["MEMORY.md"].symlink_to(backup.private_dir() / "bot.env")
    try:
        backup.snapshot(root / "unsafe.tar.gz")
    except (ValueError, OSError):
        check("BACKUP never follows planted memory link", True)
    else:
        check("BACKUP never follows planted memory link", False)


def boundaries(check):
    outcomes = []
    for status in ("PENDING", "APPROVED", "COMMITTING"):
        text = backup.content("approvals/apr_sample.json", json.dumps({"status": status}), restoring=True)
        outcomes.append(json.loads(text)["status"])
    check("BACKUP restored history cannot authorize dispatch",
          outcomes == ["REVISION_REQUESTED", "SUBMISSION_UNKNOWN", "SUBMISSION_UNKNOWN"])
    with patch.dict(os.environ, ADVISOR_BROKERED="1"), patch.object(backup, "backup") as upload, \
            patch.object(sys, "argv", ["state_backup.py", "backup", "--remote", "gdrive:cases"]):
        check("BACKUP brokered invocation refused", backup.main() != 0 and not upload.called)
    try:
        backup.destination("gdrive:private/法律顾问备份")
    except ValueError:
        check("BACKUP refuses overlap with nested case folder", True)
    else:
        check("BACKUP refuses overlap with nested case folder", False)


def retention(check):
    latest = date(2027, 4, 29)
    names = [f"advisor-state-{latest - timedelta(days=i)}.tar.gz" for i in range(365)]
    unrelated = ["advisor-state-2025-02-31.tar.gz", "other.tar.gz", "sub/" + names[-1], names[-1] + ".bak"]
    rows = [dict(Path=n, IsDir=False) for n in names + unrelated]
    rows.append(dict(Path="advisor-state-2000-01-01.tar.gz", IsDir=True))
    removed = set(backup.expired(rows))
    keep = [n for n in names if n not in removed]
    check("BACKUP keeps newest three, fourteen daily and six monthly, exact direct names only",
          len(keep) == 20 and keep[:14] == names[:14] and len({n[:21] for n in keep[14:]}) == 6
          and removed <= set(names) and not list(backup.expired(rows[:3])))


def cloud(root, check):
    seed()
    log, fake = root / "log", root / "rclone"
    fake.write_text("""#!/bin/bash
echo "$*" >> "$HOME/log"
case "$1" in
 listremotes) echo 'gdrive:' ;;
 copy) exit "${FAIL_SYNC:-0}" ;;
 copyto) cp "$2" "$HOME/upload" ;;
 cat) cat "$HOME/upload" ;;
 lsjson) echo '[]' ;;
esac
""")
    fake.chmod(0o700)
    cmd = ["bash", str(Path(backup.__file__).with_name("sync_dropbox.sh"))]
    with patch.dict(os.environ, RCLONE_BIN=str(fake), CLOUD_REMOTE="gdrive:private/cases"):
        failed = subprocess.run(cmd, env=dict(os.environ, FAIL_SYNC="1"), capture_output=True)
        check("BACKUP no upload on failed sync", failed.returncode and "copyto" not in log.read_text())
        for _ in range(2):
            subprocess.run(cmd, check=True, capture_output=True)
    calls = log.read_text()
    check("BACKUP two successful syncs, one verified upload to sibling", calls.count("copyto ") == 1
          and "cat gdrive:private/法律顾问备份/advisor-state-" in calls and backup.marker().exists()
          and "--exclude /法律顾问备份/**" in calls and backup.destination("dropbox:") == "dropbox:法律顾问备份")
    for size in ("short", "same"):
        os.utime(backup.marker(), (1, 1))
        def fail(*args):
            if args[0] == "cat":
                return b"" if size == "short" else bytes(len(data[0]))
            data.append(Path(args[1]).read_bytes())
        data = []
        with patch.object(backup, "rclone", side_effect=fail) as remote:
            try:
                backup.backup("gdrive:cases")
            except ValueError:
                pass
            check("BACKUP rejects corrupt upload before pruning " + size, remote.call_count == 3
                  and backup.marker().stat().st_mtime == 1)


def age(root, check):
    messages = []
    def probe(now):
        with patch.object(wd.time, "time", return_value=now):
            wd.run_watchdog("", 0, "", root / "watchdog.json", 1, False, True, None, 90, "", "",
                            probe_fn=lambda: (True, "healthy"), notify_fn=lambda m: messages.append(m) or True)
    start = 1000
    probe(start)
    probe(start + 3 * backup.DAY)
    check("BACKUP fresh installation grace", not messages)
    probe(start + 4 * backup.DAY)
    probe(start + 6 * backup.DAY)
    backup.marker().touch()
    now = backup.marker().stat().st_mtime
    probe(now)
    check("BACKUP one stale alert without recovery chatter", len(messages) == 1 and "备份" in messages[0])
    probe(now + 3 * backup.DAY + 1)
    check("BACKUP next outage re-arms", len(messages) == 2)


def run(root, check):
    import recovery_checks
    recovery_checks.run(root, check)
    retention(check)
    boundaries(check)
    for test in (round_trip, cloud, age):
        home = root / test.__name__
        home.mkdir()
        with patch.dict(os.environ, {"HOME": str(home), "PATH": os.environ["PATH"]}, clear=True):
            test(home, check)
