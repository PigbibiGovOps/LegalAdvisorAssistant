"""A new deployment shares one allowance across all notifications in a runner tick."""
import datetime as dt
import logging
import time

from trusted_runtime import private_dir


def active():
    try:
        started = float((private_dir() / "deployment/started").read_text())
    except (FileNotFoundError, ValueError):
        return False
    return started <= time.time() < started + 86400


def deferred(count):
    if count and active():
        logging.warning("Post-update scan deferred %d matters", count)


def urgent(row, today):
    import quiet_messages as quiet
    if row.get("provisional") or not quiet.owner_date(row):
        return False
    # Use the action date rendered by duty_lines, including any earlier act-by date.
    due = dt.date.fromisoformat(row["date"])
    return 0 <= (due - today).days <= 2


def partition(rows, today):
    import quiet_messages as quiet
    chosen, waiting = quiet.partition(rows)
    if active():
        # Classify on the actual due date, including holiday adjustments.
        exempt = [r for r in rows if urgent(r, today)]
        rest = [r for r in quiet.priority(rows) if not urgent(r, today)]
        slots = max(0, 3 - len(exempt))
        chosen, waiting = exempt + rest[:slots], rest[slots:]
        deferred(len(waiting))
    return chosen, waiting


class Tick:
    def __init__(self, send):
        self.send = send
        self.limited = active()
        self.count = self.waiting = 0

    def __call__(self, text, markup=None):
        if self.full():
            self.waiting += 1
            return False
        result = self.send(text, markup)
        if result is not False:
            self.count += 1
        return result

    def full(self):
        return self.limited and self.count >= 3
