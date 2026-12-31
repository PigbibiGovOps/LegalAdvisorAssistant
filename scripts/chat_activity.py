"""Hold unsolicited Telegram delivery until all active owner replies are out."""
from contextlib import contextmanager
import fcntl
import json
import os
import time

from io_utils import atomic_write_json, file_lock
from trusted_runtime import private_dir

QUIET = 600  # A message about another matter right after an answer reads like its continuation.
LATEST = 2700


@contextmanager
def foreground():
    # Shared leases work across the bridge, its workers and separate timer processes.
    # The kernel drops them on crash. Waiting senders never block a new owner turn.
    path = private_dir() / "owner-reply.lock"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        yield
    finally:
        os.utime(fd)
        os.close(fd)


def busy():
    try:
        with (private_dir() / "owner-reply.lock").open("rb") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except FileNotFoundError:
        pass
    except BlockingIOError:
        return True
    return False


def recent():
    """The owner is talking with the bot, or did so within the last minutes."""
    if busy():
        return True
    try:
        return 0 <= time.time() - (private_dir() / "owner-reply.lock").stat().st_mtime < QUIET
    except OSError:
        return False


def hold(text, markup=None):
    """Leave a notice about another matter to the bridge, which sends it after the conversation."""
    path = private_dir() / "held-notices.json"
    with file_lock(path):
        rows = _held(path)
        if text not in [row["text"] for row in rows]:
            atomic_write_json(path, rows + [dict(text=text, markup=markup, at=time.time())], mode=0o600)
    return True


def sender(send):
    return hold if recent() else send


def _held(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return []


def release(send):
    path = private_dir() / "held-notices.json"
    rows = _held(path)
    if not rows or busy() or recent() and time.time() - rows[0]["at"] < LATEST:
        return
    for row in rows:
        reply = send(row["text"], row["markup"])
        if reply is False or isinstance(reply, dict) and reply.get("ok") is False:
            return
        with file_lock(path):
            atomic_write_json(path, [r for r in _held(path) if r != row], mode=0o600)


def wait(urgent=False):
    if not urgent:
        while busy():
            time.sleep(.2)


def due_today(row, today):
    import quiet_messages
    return (not row.get("provisional") and quiet_messages.owner_date(row)
            and (row.get("due") or row.get("date")) == today.isoformat()
            and row.get("source") not in ("manual", "owner_set", "user", "owner"))

def watch_delivery(send, text, raw, rows, today, markup, dry=False):
    """Keep other notices and their keyboard behind a due-today exception."""
    import quiet_messages
    if dry or not recent():
        return send(text, reply_markup=markup)
    duties = quiet_messages.duty_lines(rows)
    if len(duties) > 3 and raw.splitlines()[:4] == duties:
        return split_duties(send, rows, today, markup)
    urgent = {quiet_messages.deadline(r) for r in rows if due_today(r, today)}
    now = [line for line in raw.splitlines() if line in urgent]
    later = [line for line in raw.splitlines() if line not in urgent]
    if now and not send("\n".join(now), reply_markup=None):
        return False
    if not later:
        return True
    return hold("\n".join(later) if now else text, markup)


def split_duties(send, rows, today, markup):
    import quiet_messages
    urgent = [r for r in rows if due_today(r, today)]
    later = [r for r in rows if not due_today(r, today)]
    if urgent and not send("\n".join(quiet_messages.duty_lines(urgent)), reply_markup=None):
        return False
    if not later:
        return True
    return hold("\n".join(quiet_messages.duty_lines(later)), markup)
