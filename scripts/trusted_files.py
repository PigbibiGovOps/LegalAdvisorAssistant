"""Descriptor-relative access to regular files in trusted delivery roots."""
from contextlib import ExitStack, contextmanager
from functools import lru_cache
import fcntl
import json
import secrets
import os
from pathlib import Path
import shutil
import stat
import tempfile

from trusted_runtime import private_cwd

REFUSED = "文件未发送：请使用收件箱、发件箱或案卷目录里的原文件。"
DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def cases_dir():
    return Path(os.environ.get("LEGAL_CASES_DIR", Path.home() / "LegalCases")).expanduser().absolute()


def workspace_dir():
    return Path(os.environ.get("ADVISOR_WORKSPACE", Path.home() / "legal-advisor")).expanduser().absolute()


@lru_cache(maxsize=16)
def _resolved_root(root):
    return root.resolve()


_IMMUTABLE_PREFIX_CACHE: dict[tuple[str, str], str] = {}


def _canonical_system_prefix(path: Path) -> Path:
    """Resolve root-owned, non-writable OS top-level directory symlinks (e.g. macOS /var -> /private/var)
    while leaving every user/tmp directory and file component below untouched for strict O_NOFOLLOW."""
    path = Path(path).expanduser().absolute()
    parts = path.parts
    if not parts or parts[0] != os.sep:
        return path
    cur_str = os.sep
    idx = 1
    while idx < len(parts):
        part = parts[idx]
        cached = _IMMUTABLE_PREFIX_CACHE.get((cur_str, part))
        if cached is not None:
            cur_str = cached
            idx += 1
            continue
        try:
            parent_st = os.lstat(cur_str)
        except OSError:
            break
        if parent_st.st_uid != 0 or (parent_st.st_mode & 0o022):
            break
        nxt_str = os.path.join(cur_str, part)
        try:
            st = os.lstat(nxt_str)
        except OSError:
            break
        if stat.S_ISLNK(st.st_mode):
            if st.st_uid != 0:
                break
            try:
                resolved = Path(nxt_str).resolve(strict=True)
            except OSError:
                break
            if not resolved.is_dir():
                break
            res_str = str(resolved)
            _IMMUTABLE_PREFIX_CACHE[(cur_str, part)] = res_str
            cur_str = res_str
            idx += 1
            continue
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or (st.st_mode & 0o022):
            break
        _IMMUTABLE_PREFIX_CACHE[(cur_str, part)] = nxt_str
        cur_str = nxt_str
        idx += 1
    return Path(cur_str).joinpath(*parts[idx:]) if idx < len(parts) else Path(cur_str)


def _alias_pairs(paths):
    pairs = []
    for p in paths:
        raw = Path(p).expanduser().absolute()
        canon = _canonical_system_prefix(raw)
        pairs.append((raw, canon))
        if canon != raw:
            pairs.append((canon, canon))
    return pairs


def case_roots():
    cases = cases_dir()
    real = _resolved_root(cases)
    roots = [(cases, real), (real, real)]
    dropbox = Path.home() / "Dropbox"
    if dropbox.is_symlink() and dropbox.resolve() == real:
        roots.append((dropbox, real))
    return roots


def case_subtree(path, roots):
    path = path.expanduser().absolute()
    if ".." in path.parts:
        return None
    for alias, base in roots:
        if path.is_relative_to(alias):
            candidate = base / path.relative_to(alias)
            # Only the configured root may be a link. Opening files will repeat
            # this walk using directory descriptors even if a directory moves.
            below = path.relative_to(alias)
            if any((base / parent).is_symlink() for parent in (below, *below.parents)):
                return None
            return candidate
    return None


def producer_roots(workspace):
    ws = (workspace or workspace_dir()).absolute()
    config = Path.home() / ".config/legal-advisor"
    artifacts = Path(os.environ.get("ADVISOR_SESSION_DIR", config / "sessions")).expanduser() / "artifacts"
    cursor = Path(os.environ.get("COURT_WATCH_CURSOR_FILE", config / "court_cases_cursor.json")).expanduser()
    outbound = Path(os.environ.get("ADVISOR_OUTBOUND_DIR") or ws / "outbound").expanduser()
    others = (outbound.absolute(), artifacts, config / "artifacts",
              cursor.absolute().parent / "court_deliveries_cache")
    return _alias_pairs(others)


def _roots(workspace):
    ws = (workspace or workspace_dir()).absolute()
    return case_roots() + _alias_pairs(ws / name for name in ("inbox", "outbound")) + producer_roots(ws)


def local_path(path):
    path = Path(path).expanduser().absolute()
    if ".." in path.parts:
        raise PermissionError(REFUSED)
    for alias, base in case_roots():
        if path.is_relative_to(alias):
            return _canonical_system_prefix(base / path.relative_to(alias))
    return _canonical_system_prefix(path)


@contextmanager
def directory_fd(path, parts=(), *, create=False, _canonical=False):
    base_path = path if _canonical else Path(path).absolute()
    if ".." in base_path.parts or any(p == ".." for p in parts):
        raise PermissionError(REFUSED)
    path = (base_path if _canonical else _canonical_system_prefix(base_path)).joinpath(*parts)
    if ".." in path.parts:
        raise PermissionError(REFUSED)
    fd = os.open(path.anchor, DIR)
    try:
        for name in path.parts[1:]:
            try:
                child = os.open(name, DIR, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(name, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(name, DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _open_regular(path, flags, *, create_parent=False, _canonical=False):
    with directory_fd(path.parent, create=create_parent, _canonical=_canonical) as parent:
        fd = os.open(path.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        os.close(fd)
        raise PermissionError(REFUSED)
    return fd


def open_local(path):
    return os.fdopen(_open_regular(local_path(path), os.O_RDONLY, _canonical=True), "rb")


def read_text(path, *, errors="strict"):
    with open_local(path) as src:
        return src.read().decode("utf-8", errors=errors)


def file_stat(path):
    with open_local(path) as src:
        return os.fstat(src.fileno())


def is_file(path):
    try:
        file_stat(path)
        return True
    except OSError:
        return False


def is_dir(path):
    try:
        with directory_fd(local_path(path), _canonical=True):
            return True
    except OSError:
        return False


def directory_names(path):
    with directory_fd(local_path(path), _canonical=True) as parent:
        return os.listdir(parent)


def ensure_directory(path):
    with directory_fd(local_path(path), create=True, _canonical=True) as parent:
        os.fchmod(parent, 0o700)


@contextmanager
def atomic_output(path, *, replace=True):
    path = local_path(path)
    with directory_fd(path.parent, create=True, _canonical=True) as parent:
        name = ".write-" + secrets.token_hex(16)
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as dst:
                yield dst
                dst.flush()
                os.fsync(dst.fileno())
            if replace:
                os.replace(name, path.name, src_dir_fd=parent, dst_dir_fd=parent)
            else:
                os.link(name, path.name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
        finally:
            try:
                os.unlink(name, dir_fd=parent)
            except FileNotFoundError:
                pass


def write_text(path, text):
    with atomic_output(path) as out:
        out.write(text.encode("utf-8"))


def write_json(path, value):
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2))


def seed_memory(path, source):
    try:
        with open_local(source) as src, atomic_output(path, replace=False) as dst:
            shutil.copyfileobj(src, dst)
    except FileExistsError:
        pass


@contextmanager
def file_lock(path):
    path = local_path(path)
    with os.fdopen(_open_regular(path.with_name("." + path.name + ".lock"), os.O_CREAT | os.O_RDWR, create_parent=True, _canonical=True), "rb+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def open_below(path, *, workspace=None, roots=None, append=False):
    path = Path(path).expanduser().absolute()
    if ".." in path.parts:
        raise PermissionError(REFUSED)
    for alias, base in _roots(workspace) if roots is None else roots:
        if path != alias and path.is_relative_to(alias):
            flags = os.O_RDWR | os.O_APPEND if append else os.O_RDONLY
            fd = _open_regular(_canonical_system_prefix(base) / path.relative_to(alias), flags)
            return os.fdopen(fd, "a+b" if append else "rb")
    raise PermissionError(REFUSED)


@contextmanager
def delivery_copy(path, workspace=None):
    with open_below(path, workspace=workspace) as src, tempfile.TemporaryDirectory(dir=private_cwd()) as directory:
        copy = Path(directory) / Path(path).name
        with copy.open("wb") as dst:
            shutil.copyfileobj(src, dst)
        yield copy


def send_file(send, path, caption, notify, *, workspace=None):
    with ExitStack() as stack:
        try:
            copy = stack.enter_context(delivery_copy(path, workspace))
        except (OSError, ValueError):
            notify(REFUSED)
            return False
        send(copy, caption)
    for number in range(2, 5):  # A long form is photographed in readable pieces.
        part = Path(path).with_name(f"{Path(path).stem}.part{number}.png")
        if not part.is_file():
            break
        send_file(send, part, "", notify, workspace=workspace)
    return True


def directive_path(raw, workspace, bucket):
    path = workspace / Path(raw.strip().strip("\"'")).expanduser()
    try:
        with open_below(path, workspace=workspace):
            bucket.append(path)
        return ""
    except (OSError, ValueError):
        return REFUSED


def _open_ledger(path):
    path = Path(path).expanduser().absolute()
    configured = os.environ.get("LEGAL_LEDGER_PATH", "").strip()
    roots = case_roots()
    if configured:
        ledger = Path(configured).expanduser().absolute()
        if path != ledger:
            alias = case_subtree(path, roots)
            if alias is None or alias != case_subtree(ledger, roots):
                raise PermissionError(REFUSED)
        if ".." in path.parts:
            raise PermissionError(REFUSED)
        if not any(path.is_relative_to(alias) for alias, _ in roots):
            return os.fdopen(_open_regular(path, os.O_RDWR | os.O_APPEND), "a+b")
    return open_below(path, roots=roots, append=True)


def append_ledger(path, row):
    marker = "## 自动化提交回执流水"
    try:
        with _open_ledger(path) as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            stream.seek(0)
            header = marker.encode() not in stream.read()
            block = ("\n\n" + marker + "\n\n| 提交日期 | 渠道 | 目标机关/对象 | 核心事项 | 回执与法定跟进期限 | 状态 |\n"
                     "| :--- | :--- | :--- | :--- | :--- | :--- |\n") if header else "\n"
            stream.write((block + row + "\n").encode())
            stream.flush()
        return True
    except OSError:
        return False
