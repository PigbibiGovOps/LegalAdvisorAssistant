#!/usr/bin/env python3
"""Guarded evidence protection and deletion.

Evidence originals can be made read-only. Deletion is only allowed with an
APPROVED ApprovalStore record whose action_class is `evidence_delete` and whose
file hashes still match the evidence index; this is the code-side gate for the
"never delete originals automatically" red line.
"""
from __future__ import annotations

from broker_client import maybe_delegate
import argparse
import hashlib
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
import broker_evidence
import approval_store as aps  # noqa: E402
import evidence_index as ei  # noqa: E402
from io_utils import atomic_write_json, file_lock  # noqa: E402


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def protect(paths: list[Path]) -> list[str]:
    if os.getenv("ADVISOR_BROKERED") == "1":
        return broker_evidence.protect(paths)
    protected: list[str] = []
    for path in paths:
        if not path.is_file():
            continue
        os.chmod(path, 0o444)
        protected.append(str(path.resolve()))
    return protected


def _approved_manifest(store, approval_id, rec, *, purge: bool = False, brokered: bool = False):
    payload = rec.get("payload") or {}
    if str(payload.get("action_class") or "") != "evidence_delete":
        store.release_commit_claim(approval_id, reason="invalid_action_class")
        raise aps.ApprovalError("证据删除被硬闸门拒绝：action_class 必须为 evidence_delete")
    if purge and not bool(payload.get("allow_purge")):
        store.release_commit_claim(approval_id, reason="purge_not_approved")
        raise aps.ApprovalError("证据彻底销毁(--purge)被硬闸门拒绝：批准载荷未显式授权 allow_purge=true")
    approved_entries = [x for x in (payload.get("evidence") or []) if isinstance(x, dict)]
    approved_hashes = {str(x.get("sha256") or "").strip() for x in approved_entries if str(x.get("sha256") or "").strip()}
    approved_pairs: dict[str, str] = {}
    for x in approved_entries:
        raw_p = str(x.get("path") or "").strip()
        raw_h = str(x.get("sha256") or "").strip()
        if raw_p:
            res_p = str(Path(raw_p).expanduser().resolve())
            approved_pairs[res_p] = raw_h
    approved_paths = set(approved_pairs.keys())
    if not approved_hashes:
        store.release_commit_claim(approval_id, reason="empty_evidence_hashes")
        raise aps.ApprovalError("证据删除被硬闸门拒绝：批准载荷中缺少明确的证据 SHA-256 清单")
    if brokered and len(approved_pairs) < len(approved_entries):
        store.release_commit_claim(approval_id, reason="missing_evidence_paths")
        raise aps.ApprovalError("证据删除被硬闸门拒绝：隔离模式必须逐件绑定证据路径与 SHA-256")
    return approved_paths, approved_hashes, approved_pairs


def delete_with_approval(
    paths: list[Path],
    *,
    approval_id: str,
    store: aps.ApprovalStore,
    index_path: Path | None = None,
    trash_dir: Path | None = None,
    purge: bool = False,
) -> dict[str, Any]:
    brokered = os.getenv("ADVISOR_BROKERED") == "1"
    rec = store.claim_for_commit(approval_id)
    approved_paths, approved_hashes, approved_pairs = _approved_manifest(
        store, approval_id, rec, purge=purge, brokered=brokered
    )
    if brokered:
        return broker_evidence.remove(
            paths, approval_id, store, approved_paths, approved_hashes, purge, approved_pairs=approved_pairs
        )

    # Pre-validate every requested path before modifying any file on disk.
    validated_targets: list[Path] = []
    for path in paths:
        if not path.is_file():
            continue
        resolved = str(path.resolve())
        if approved_paths and resolved not in approved_paths:
            store.release_commit_claim(approval_id, reason="path_not_approved")
            raise aps.ApprovalError(f"证据删除被硬闸门拒绝：{path.name} 不在已批准路径清单内")
        digest = sha256_file(path)
        expected_pair_hash = approved_pairs.get(resolved)
        if digest not in approved_hashes or (expected_pair_hash and digest != expected_pair_hash):
            store.release_commit_claim(approval_id, reason="sha256_mismatch")
            raise aps.ApprovalError(f"证据删除被硬闸门拒绝：{path.name} 的 SHA-256 与批准版本不一致")
        validated_targets.append(path)

    deleted: list[str] = []
    removed_originals: set[str] = set()
    for path in validated_targets:
        orig_resolved = str(path.resolve())
        os.chmod(path, 0o600)
        if purge:
            path.unlink()
            deleted.append(orig_resolved)
        else:
            base = Path(trash_dir).expanduser() if trash_dir else (
                Path(os.environ.get("LEGAL_EVIDENCE_TRASH_DIR", str(Path.home() / "LegalCases" / "_证据回收站"))).expanduser()
            )
            base.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(base, 0o700)
            except OSError:
                pass
            dest = base / f"{time.strftime('%Y%m%d%H%M%S')}_{path.name}"
            suffix = 1
            while dest.exists():
                dest = base / f"{time.strftime('%Y%m%d%H%M%S')}_{suffix}_{path.name}"
                suffix += 1
            shutil.move(str(path), str(dest))
            deleted.append(str(dest.resolve()))
        removed_originals.add(orig_resolved)

    if index_path and index_path.is_file() and removed_originals:
        try:
            with file_lock(index_path):
                data = json.loads(index_path.read_text(encoding="utf-8"))
                entries = data.get("entries") if isinstance(data, dict) else []
                data["entries"] = [
                    e for e in entries
                    if str(Path(str(e.get("path") or "")).expanduser().resolve()) not in removed_originals
                    and str(e.get("path") or "") not in removed_originals
                ]
                atomic_write_json(index_path, data, mode=0o600)
        except Exception:
            pass

    result = {
        "ok": True,
        "approval_id": approval_id,
        "deleted": deleted,
        "removed_originals": sorted(removed_originals),
        "purged": purge,
    }
    store.mark_submitted(approval_id, {"status": "SUBMITTED", **result})
    return result


def main() -> int:
    maybe_delegate("evidence_guard")
    ap = argparse.ArgumentParser(description="Protect or guarded-delete evidence originals")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("protect"); p.add_argument("--path", action="append", required=True)
    p = sub.add_parser("delete"); p.add_argument("--approval-id", required=True); p.add_argument("--path", action="append", required=True); p.add_argument("--index", default=""); p.add_argument("--trash-dir", default=""); p.add_argument("--purge", action="store_true")
    args = ap.parse_args()
    try:
        if args.cmd == "protect":
            print(json.dumps({"ok": True, "protected": protect([Path(x) for x in args.path])}, ensure_ascii=False, indent=2))
            return 0
        out = delete_with_approval(
            [Path(x) for x in args.path],
            approval_id=args.approval_id,
            store=aps.ApprovalStore(),
            index_path=Path(args.index) if args.index else None,
            trash_dir=Path(args.trash_dir) if args.trash_dir else None,
            purge=args.purge,
        )
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except (aps.ApprovalError, OSError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
