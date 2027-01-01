#!/usr/bin/env python3
"""Atomic, locked, restricted-permission file I/O helpers shared across LegalAdvisorAssistant."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterator


_HELD_LOCKS = threading.local()


def _held_lock_depths() -> dict[str, int]:
    pid = os.getpid()
    if getattr(_HELD_LOCKS, "pid", None) != pid:
        _HELD_LOCKS.pid = pid
        _HELD_LOCKS.depths = {}
    return _HELD_LOCKS.depths


@contextlib.contextmanager
def file_lock(path: Path, *, mode: int = 0o600, timeout_seconds: float | None = None) -> Iterator[None]:
    """Acquire a re-entrant advisory cross-process exclusive lock for `path` via `<path>.lock`."""
    lock_path = path.parent / f".{path.name}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    key = os.path.realpath(lock_path)
    depths = _held_lock_depths()
    if depths.get(key, 0) > 0:
        depths[key] += 1
        try:
            yield
        finally:
            depths[key] -= 1
            if depths[key] <= 0:
                depths.pop(key, None)
        return
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0), mode)
    try:
        try:
            os.fchmod(fd, mode)
        except OSError:
            pass
        if timeout_seconds is None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        else:
            deadline = time.monotonic() + max(0.0, float(timeout_seconds))
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as exc:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"等待文件锁超时 ({timeout_seconds}s): {path.name}") from exc
                    time.sleep(0.1)
        depths[key] = 1
        try:
            yield
        finally:
            depths.pop(key, None)
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def atomic_write_text(path: Path, text: str, *, mode: int = 0o600, dir_mode: int | None = 0o700) -> None:
    """Atomically write UTF-8 text via a 0600 same-directory temp file + fsync + os.replace."""
    existed_parent = path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    if dir_mode is not None and not existed_parent:
        try:
            os.chmod(path.parent, dir_mode)
        except OSError:
            pass
    nonce = f"{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}"
    tmp = path.parent / f".{path.name}.{nonce}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        try:
            os.fchmod(fd, mode)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, data: Any, *, mode: int = 0o600, dir_mode: int | None = 0o700) -> None:
    """Atomically write formatted JSON with restricted file permissions."""
    atomic_write_text(
        path,
        json.dumps(data, ensure_ascii=False, indent=2),
        mode=mode,
        dir_mode=dir_mode,
    )


def append_proactive_context(
    path: Path,
    entry: str,
    *,
    max_chars: int = 3000,
    max_age_seconds: float = 64800.0,
    dedupe_key: str = "",
) -> None:
    """Merge a proactive handoff note into `path` under file_lock + atomic_write_text."""
    text = str(entry or "").strip()
    if not text:
        return
    needle = str(dedupe_key or text).strip()
    with file_lock(path):
        prev = ""
        if path.is_file():
            try:
                if (time.time() - path.stat().st_mtime) <= max_age_seconds:
                    prev = path.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                prev = ""
        if prev and needle and needle in prev:
            merged = prev[-max_chars:]
        elif prev:
            merged = (prev + "\n\n---\n\n" + text)[-max_chars:]
        else:
            merged = text[-max_chars:]
        atomic_write_text(path, merged, mode=0o600)


def load_dotenv_file(path: Path | str) -> dict[str, str]:
    """Safely parse a systemd-style KEY=VALUE env file without shell evaluation.

    Preserves shell metacharacters (&, #, ;, $, etc.) inside secrets verbatim instead of
    truncating or executing them as shell syntax.
    """
    p = Path(path).expanduser()
    if not p.is_file():
        return {}
    out: dict[str, str] = {}
    for raw_line in p.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        k = key.strip()
        if not k:
            continue
        v = val.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in {"'", '"'}:
            v = v[1:-1]
        out[k] = v
    return out
