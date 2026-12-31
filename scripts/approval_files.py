"""Pin approval input bytes through validation, preview and submission."""
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from functools import wraps
import json
from pathlib import Path
import shutil
import tempfile

from approval_codes import ApprovalError
from trusted_runtime import private_cwd
from trusted_files import open_below, workspace_dir

_scope = ContextVar("approval_file_scope", default=None)
REFUSED = "无法读取待批材料，请使用收件箱、发件箱或案卷目录里的原文件。"


def source_path(raw):
    path = Path(raw).expanduser()
    if Path.cwd() == Path.home() / ".config/legal-advisor/ops":
        return workspace_dir() / path
    return path.absolute()


class Snapshot:
    def __init__(self, stack):
        self.stack = stack
        self.directory = None
        self.copies = {}
        self.originals = {}

    def copy(self, raw):
        path = source_path(raw)
        if path in self.originals:
            return str(path)
        if path not in self.copies:
            dest = self.destination(path)
            with opened(path) as src, dest.open("wb") as out:
                shutil.copyfileobj(src, out)
            self.copies[path] = dest
        return str(self.copies[path])

    def destination(self, path):
        if self.directory is None:
            self.directory = self.stack.enter_context(tempfile.TemporaryDirectory(dir=private_cwd()))
        dest = Path(tempfile.mkdtemp(dir=self.directory)) / path.name
        self.originals[dest] = path
        return dest

    def source(self, raw):
        path = Path(raw)
        return str(self.originals.get(path, source_path(path)))

    def spec_file(self, raw, base):
        original = source_path(raw)
        copy = Path(self.copy(raw))
        data = json.loads(copy.read_text(encoding="utf-8"))
        bound = map_spec(data, lambda p: self.copy(from_base(p, base)))
        if bound == data:
            return str(copy)
        result = self.destination(original)
        result.write_text(json.dumps(bound, ensure_ascii=False), encoding="utf-8")
        return str(result)


@contextmanager
def opened(path):
    try:
        stream = open_below(path)
    except (OSError, ValueError) as exc:
        raise ApprovalError(REFUSED) from exc
    with stream:
        yield stream


def in_scope():
    return _scope.get() is not None


def original_input(raw):
    scope = _scope.get()
    return Path(scope.source(raw)) if scope else source_path(raw)


def read_input(raw):
    """Read the exact copy used by the current operation, or open below the roots."""
    scope = _scope.get()
    if scope:
        return Path(scope.copy(raw)).open("rb")
    return opened(source_path(raw))


def from_base(raw, base):
    path = Path(raw).expanduser()
    return str(Path(base) / path) if base else str(path)


def map_spec(spec, transform):
    result = deepcopy(spec)
    for step in result.get("steps") or []:
        if isinstance(step, dict) and (
            str(step.get("action", "")).strip().lower() == "upload" or step.get("files")
        ):
            files = step.get("files", [])
            step["files"] = transform(files) if isinstance(files, str) else [transform(p) for p in files]
    return result


def map_payload(payload, transform, spec_file):
    out = dict(payload)
    for key in ("docs", "attachments"):
        if out.get(key):
            out[key] = [transform(p) for p in out[key]]
    for key in ("body_file", "preview_screenshot"):
        if out.get(key):
            out[key] = transform(out[key])
    if out.get("upload_map"):
        out["upload_map"] = {k: [transform(p) for p in v] for k, v in out["upload_map"].items()}
    for key in ("spec", "prefill_spec"):
        if isinstance(out.get(key), dict):
            out[key] = map_spec(out[key], transform)
    if out.get("prefill_spec_json"):
        out["prefill_spec_json"] = spec_file(out["prefill_spec_json"])
    return out


def stored_inputs(payload, preview):
    scope = _scope.get()
    source = scope.source if scope else lambda raw: str(source_path(raw))
    if preview:
        with read_input(preview):
            pass
    stored = map_payload(payload, source, source)
    if stored.get("prefill_spec_json"):
        stored["prefill_upload_base"] = str(source_path("."))
    return stored, source(preview) if preview else ""


def execution_payload(payload, *, preparing=False):
    if not preparing and "preview_screenshot" in payload:
        payload = dict(payload)
        del payload["preview_screenshot"]
    scope = _scope.get()
    return map_payload(payload, scope.copy, lambda p: scope.spec_file(p, payload.get("prefill_upload_base")))


def file_scope(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with ExitStack() as stack:
            token = _scope.set(Snapshot(stack))
            try:
                return fn(*args, **kwargs)
            finally:
                _scope.reset(token)
    return wrapped


def prepare_payload(payload):
    if payload.get("prefill_spec_json"):
        return dict(payload, prefill_upload_base=str(source_path(".")))
    return payload


def prepared_files(fn):
    @file_scope
    @wraps(fn)
    def wrapped(adapter, payload, **kwargs):
        return fn(adapter, execution_payload(prepare_payload(payload), preparing=True), **kwargs)
    return wrapped


def execution_record(verify, aid):
    rec = verify(aid)
    return dict(rec, payload=execution_payload(rec["payload"]))


def within_file_scope(fn):
    scoped = file_scope(fn)

    @wraps(fn)
    def wrapped(*args, **kwargs):
        return (fn if _scope.get() else scoped)(*args, **kwargs)
    return wrapped
