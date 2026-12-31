"""Apply an authorized evidence mutation to originals using anchored directory descriptors."""
import contextlib
import hashlib
import os
import secrets
import shutil
import stat
from pathlib import Path

from approval_codes import ApprovalError
from broker_files import directory_fd, location
from trusted_files import cases_dir as cases


@contextlib.contextmanager
def target(path):
    root, rel = location(path)
    with directory_fd(root, rel.parts[:-1]) as parent:
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        with os.fdopen(os.open(rel.name, flags, dir_fd=parent), "rb") as src:
            if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
                raise ApprovalError("证据必须为普通文件。")
            yield root / rel, parent, src


def protect(paths):
    protected = []
    for path in paths:
        with target(path) as (name, _, src):
            os.fchmod(src.fileno(), 0o444)
            protected.append(str(name))
    return protected


def digest(src):
    src.seek(0)
    return hashlib.file_digest(src, "sha256").hexdigest()


def check_target(name, parent, src):
    # Never dereference a replacement link when removing the directory entry.
    if not os.path.samestat(os.fstat(src.fileno()), os.stat(name.name, dir_fd=parent, follow_symlinks=False)):
        raise ApprovalError("证据已被替换，请重新核对。")


def archive(name, src, expected):
    trash = Path(os.environ.get("LEGAL_EVIDENCE_TRASH_DIR", cases() / "_证据回收站")).expanduser()
    base = cases() if cases() in trash.parents else Path(trash.anchor)
    with directory_fd(base.resolve(), trash.relative_to(base).parts, create=True) as parent:
        dest = f"{secrets.token_hex(8)}_{name.name}"
        fd = os.open(dest, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "w+b") as out:
                src.seek(0)
                shutil.copyfileobj(src, out)
                out.flush()
                if digest(out) != expected:
                    raise ApprovalError("证据在移入回收站时发生变化，请重新核对。")
        except BaseException:
            os.unlink(dest, dir_fd=parent)
            raise
    return str(trash / dest)


def remove(paths, aid, store, approved_paths, hashes, purge, *, approved_pairs=None):
    removed = []
    deleted = []
    pairs = approved_pairs or {}
    try:
        with contextlib.ExitStack() as handles:
            verified = []
            for path in dict.fromkeys(paths):
                name, parent, src = handles.enter_context(target(path))
                checksum = digest(src)
                resolved_name = str(name.resolve())
                paired_hash = pairs.get(resolved_name) or pairs.get(str(name))
                if (
                    checksum not in hashes
                    or (paired_hash and checksum != paired_hash)
                    or (approved_paths and str(name) not in approved_paths and resolved_name not in approved_paths)
                ):
                    raise ApprovalError("文件路径或内容与获批证据清单不符。")
                verified.append((name, parent, src, checksum))
            for name, parent, src, checksum in verified:
                check_target(name, parent, src)
                destination = str(name) if purge else archive(name, src, checksum)
                check_target(name, parent, src)
                os.unlink(name.name, dir_fd=parent)
                removed.append(str(name))
                deleted.append(destination)
    except (ValueError, OSError, ApprovalError):
        if removed:
            store.mark_unknown(aid, "部分证据已移除，请先核对处理结果。")
        else:
            store.release_commit_claim(aid, reason="evidence_verification_failed")
        raise
    result = dict(ok=True, approval_id=aid, deleted=deleted, removed_originals=removed, purged=purge)
    store.mark_submitted(aid, {"status": "SUBMITTED", **result})
    return result
