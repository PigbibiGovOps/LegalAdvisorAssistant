"""A single POSIX poll owns its browser and sends only completed results to the watcher."""
from multiprocessing import get_context
import os
import signal
import subprocess
import time

# The child owns one pipe. Browser event callbacks may run in another greenlet
# without the context variables of the calling Python code.
_sender = None


class Cancelled(BaseException):
    """Unwind adapter finally blocks even through broad Exception handlers."""


def _cancel(*_):
    raise Cancelled


def send(kind, value):
    if _sender is None:
        return False
    _sender.send((kind, value))
    return True


def _run(pipe, fn):
    global _sender
    os.setsid()
    signal.signal(signal.SIGTERM, _cancel)
    _sender = pipe
    try:
        send("result", fn())
    except Cancelled:
        pass
    except Exception:
        send("failed", None)
    finally:
        pipe.close()


def _descendants(pid):
    # Playwright may launch Chromium in a separate process group.
    try:
        lines = subprocess.check_output(["ps", "-axo", "pid=,ppid="], timeout=.3).splitlines()
        pairs = [tuple(map(int, line.split())) for line in lines]
    except (OSError, ValueError, subprocess.SubprocessError):
        return set()
    family = {pid}
    while more := {p for p, parent in pairs if parent in family} - family:
        family.update(more)
    return family - {pid}


def _stop(worker):
    try:
        os.kill(worker.pid, signal.SIGSTOP)
    except ProcessLookupError:
        return
    children = _descendants(worker.pid)
    worker.terminate()
    try:
        os.kill(worker.pid, signal.SIGCONT)
    except ProcessLookupError:
        pass
    worker.join(.5)
    if worker.is_alive():
        children.update(_descendants(worker.pid))
        worker.kill()
    for pid in children:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    worker.join()


def run(fn, deadline, log):
    # The CLI serializes browser access. Fork carries local callables and the active
    # operation budget, without serializing credentials or handles to disk.
    ctx = get_context("fork")
    receiver, sender = ctx.Pipe(duplex=False)
    worker = ctx.Process(target=_run, args=(sender, fn))
    worker.start()
    sender.close()
    phase = "poll"
    try:
        with receiver:
            while receiver.poll(max(0, deadline - time.monotonic())):
                kind, value = receiver.recv()
                if kind == "phase":
                    phase, deadline = value
                elif kind == "trace":
                    if value not in log:
                        log.append(value)
                else:
                    worker.join(.3)
                    return kind, value
            return "timeout", phase
    except (EOFError, OSError):
        return "failed", None
    finally:
        if worker.is_alive():
            _stop(worker)
        worker.join()
        worker.close()
