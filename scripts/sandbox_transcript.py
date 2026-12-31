"""Read only bounded, regular transcript data from the isolated agent's brain."""
import json
import os
from pathlib import Path

from agent_launcher import enabled
from sandbox_gemini import gemini_copy
from broker_files import open_confined_local

MAX_STATS = 16 << 20


def brain_path():
    if enabled():
        return gemini_copy() / "antigravity-cli/brain"
    return Path(os.getenv("AGY_BRAIN_ROOT", os.getenv("AGY_BRAIN_DIR", Path.home() / ".gemini/antigravity-cli/brain"))).expanduser()


def read(cid, root, mode, offset=0):
    if not cid or Path(cid).name != cid or cid in (".", ".."):
        return None
    if enabled():
        base = root or gemini_copy() / "antigravity-cli/brain"
    else:
        env = "AGY_BRAIN_DIR" if mode == "stats" else "AGY_BRAIN_ROOT"
        base = root or Path(os.getenv(env, Path.home() / ".gemini/antigravity-cli/brain")).expanduser()
    rel = Path(cid) / ".system_generated/logs/transcript.jsonl"
    with open_confined_local(base, rel) as src:
        st = os.fstat(src.fileno())
        if mode == "owner":
            src.seek(max(0, st.st_size - MAX_STATS))
            return st.st_mtime, src.read(MAX_STATS).splitlines()
        known = dict(size=st.st_size, changed=st.st_mtime)
        if mode in known:
            return known[mode]
        if mode == "head":
            src.seek(0)
            raw = src.read(65536)
            n = raw.rfind(b"\n") + 1
            return (raw[:n] if n else raw).decode(errors="replace")
        if mode == "events":
            src.seek(max(offset, st.st_size - (1 << 20)))
            raw = src.read(1 << 20)
            n = raw.rfind(b"\n") + 1
            return src.tell() - len(raw) + n, raw[:n].decode(errors="replace")
        if mode == "tail":
            src.seek(max(offset, st.st_size - 24576, 0))
            return src.read(24576).decode(errors="replace")
        if not enabled():
            return stats(src, st, skip_invalid=True)
        if st.st_size > MAX_STATS:
            return None
        raw = src.read(MAX_STATS + 1)
        if len(raw) > MAX_STATS:
            return None
        return stats(raw.splitlines(), st)


def stats(lines, st, *, skip_invalid=False):
    calls = 0
    last = 0
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            if skip_invalid:
                continue
            raise
        if entry.get("type") == "PLANNER_RESPONSE":
            calls += 1
            tokens = int(entry.get("input_tokens") or 0) + int(entry.get("cache_read_tokens") or 0)
            if tokens > 0:
                last = tokens
    return dict(last_context_tokens=last, planner_calls=calls, file_bytes=st.st_size, mtime=st.st_mtime)


def bounded(cid, root, mode, offset=0):
    try:
        return read(cid, root, mode, offset)
    except (OSError, AttributeError, TypeError, ValueError, OverflowError, RecursionError):
        return None


def _transcript_tail(conversation_id, brain_root, since_offset):
    return bounded(conversation_id, brain_root, "tail", since_offset or 0) or ""
