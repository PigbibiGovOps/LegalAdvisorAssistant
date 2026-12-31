#!/usr/bin/env python3
"""Deterministic evidence index: SHA-256, size, kind, duplicates, case linkage.

Indexes files by content hash without copying them. The index is stored under
`LEGAL_EVIDENCE_INDEX_DIR` (default `~/LegalCases/案件状态/证据索引/`), private
and never committed. Optional `--case-id` records each entry into `case_state`.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
import trusted_files as files

DEFAULT_INDEX_DIR = Path(
    os.environ.get("LEGAL_EVIDENCE_INDEX_DIR", str(Path.home() / "LegalCases" / "案件状态" / "证据索引"))
).expanduser()

KIND_BY_EXT = {
    ".pdf": "pdf",
    ".doc": "doc",
    ".docx": "doc",
    ".xls": "spreadsheet",
    ".xlsx": "spreadsheet",
    ".jpg": "image",
    ".jpeg": "image",
    ".png": "image",
    ".gif": "image",
    ".webp": "image",
    ".mp3": "audio",
    ".m4a": "audio",
    ".wav": "audio",
    ".ogg": "audio",
    ".mp4": "video",
    ".mov": "video",
    ".zip": "archive",
    ".rar": "archive",
    ".7z": "archive",
    ".txt": "text",
    ".md": "text",
    ".json": "text",
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with files.open_local(path) as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def classify(path: Path) -> str:
    return KIND_BY_EXT.get(path.suffix.lower(), "other")


def build_entries(paths: list[Path]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    seen: dict[str, str] = {}
    for raw in paths:
        path = Path(raw).expanduser()
        try:
            with files.open_local(path) as src:
                digest = hashlib.file_digest(src, "sha256").hexdigest()
                size = os.fstat(src.fileno()).st_size
        except OSError:
            continue
        entry = {
            "id": f"ev_{digest[:12]}",
            "name": path.name,
            "path": str(files.local_path(path)),
            "size": size,
            "sha256": digest,
            "kind": classify(path),
            "duplicate_of": seen.get(digest, ""),
        }
        if digest not in seen:
            seen[digest] = entry["id"]
        entries.append(entry)
    return entries


def load_index(path: Path) -> list[dict[str, Any]]:
    if not files.is_file(path):
        return []
    try:
        data = json.loads(files.read_text(path))
        items = data.get("entries") if isinstance(data, dict) else data
        return items if isinstance(items, list) else []
    except Exception:
        return []


def acquisition(entry, **details):
    return {
        "source": "local", "received_at": datetime.now(timezone.utc).isoformat(),
        "original_name": entry.get("name") or Path(entry["path"]).name,
        "archive_path": entry["path"], "service": {}, **details,
    }


def copy_info(path):
    if Path(path).suffix.lower() == ".pdf":
        try:
            import pymupdf
            with files.open_local(path) as stream, pymupdf.open(stream=stream.read(), filetype="pdf") as doc:
                words = (doc.metadata.get("keywords") or "").split()
                if words[:1] == ["evidence-copy"]:
                    return {"is_copy": True, "source_hashes": words[1:]}
        except (ImportError, OSError, ValueError, RuntimeError):
            pass
    return {}


def append_receipts(entry, incoming):
    if "acquisitions" not in entry:
        entry["acquisitions"] = [acquisition(entry, source="legacy", received_at="")]
    for receipt in incoming:
        if receipt not in entry["acquisitions"]:
            entry["acquisitions"].append(receipt)


def tidy(case):
    """Older records name a file in plain words or lack a field. Every reader gets rows of one form."""
    rows = case.get("evidence") or []
    rows = [rows] if isinstance(rows, str) else rows.values() if isinstance(rows, dict) else rows
    clean = []
    for number, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            row = dict(path=str(row) if "/" in str(row) else "", label=Path(str(row)).name)
        blank = dict(id=f"old-{number}", path="", sha256="")
        clean.append({**row, **{key: row.get(key) or value for key, value in blank.items()}})
    case["evidence"] = clean
    return case


def record_case(entries, entry, receipts):
    previous = next((e for e in entries if entry["sha256"] and e["sha256"] == entry["sha256"]), None)
    if not previous:
        if any(e["id"] == entry["id"] for e in entries):
            raise ValueError("证据编号已用于另一份材料，请核对。")
        previous = dict(entry, acquisitions=[], **copy_info(entry["path"]))
        entries.append(previous)
    append_receipts(previous, receipts or [acquisition(entry)])


def index_paths(paths: list[Path], *, index_path: Path, receipts=None) -> dict[str, Any]:
    with files.file_lock(index_path):
        return _index(paths, index_path, receipts or {})


def _index(paths, index_path, receipts):
    existing = load_index(index_path)
    by_sha = {str(e.get("sha256")): e for e in existing if e.get("sha256")}
    new_entries = build_entries(paths)
    added = 0
    duplicates = 0
    for entry in new_entries:
        digest = entry["sha256"]
        entry.update(copy_info(entry["path"]))
        receipt = acquisition(entry, **receipts.get(entry["path"], {}))
        entry["acquisitions"] = [receipt]
        if digest in by_sha:
            append_receipts(by_sha[digest], [receipt])
            duplicates += 1
            continue
        by_sha[digest] = dict(entry, acquisitions=[receipt])
        added += 1
    merged = sorted(by_sha.values(), key=lambda e: str(e.get("name") or ""))
    files.write_json(index_path, {"version": 1, "entries": merged})
    return {
        "ok": True,
        "index": str(index_path),
        "added": added,
        "duplicates": duplicates,
        "total": len(merged),
        "entries": new_entries,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Index evidence files by SHA-256")
    ap.add_argument("--case-id", default="", help="Optional case id to record into case_state")
    ap.add_argument("--path", action="append", required=True, help="File to index (repeatable)")
    ap.add_argument("--index-dir", default="", help="Override evidence index directory")
    ap.add_argument("--record-case", action="store_true", help="Also record entries into case_state")
    ap.add_argument("--protect", action="store_true", help="chmod new originals to 0444 and mark them protected")
    args = ap.parse_args()

    base = Path(args.index_dir).expanduser() if args.index_dir else DEFAULT_INDEX_DIR
    files.ensure_directory(base)
    case_key = args.case_id or "_adhoc"
    index_path = base / f"{case_key}.json"
    result = index_paths([Path(p) for p in args.path], index_path=index_path)

    if args.protect:
        protected = set()
        for entry in result["entries"]:
            path = Path(str(entry.get("path") or ""))
            if files.is_file(path):
                try:
                    with files.open_local(path) as src:
                        os.fchmod(src.fileno(), 0o444)
                    protected.add(str(entry.get("sha256") or ""))
                except OSError:
                    pass
        if protected:
            try:
                with files.file_lock(index_path):
                    data = json.loads(files.read_text(index_path))
                    for entry in data.get("entries") or []:
                        if str(entry.get("sha256") or "") in protected:
                            entry["protected"] = True
                    files.write_json(index_path, data)
            except Exception:
                pass
        result["protected_count"] = len(protected)

    if args.record_case and args.case_id:
        try:
            import case_state as cs  # noqa: PLC0415
            store = cs.CaseStateStore()
            for entry in result["entries"]:
                store.add_evidence(
                    args.case_id,
                    evidence_id=str(entry["id"]),
                    path=str(entry["path"]),
                    sha256=str(entry["sha256"]),
                    size=int(entry["size"]),
                    kind=str(entry["kind"]),
                    label=str(entry["name"]), acquisitions=entry["acquisitions"],
                )
            result["recorded_case"] = args.case_id
        except Exception as exc:
            result["recorded_case_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
