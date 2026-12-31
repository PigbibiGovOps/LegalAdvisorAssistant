#!/usr/bin/env python3
"""Offline incremental SQLite FTS5 full-text & contact index for ~/LegalCases.

Indexes PDF, DOCX, Markdown, TXT, and CSV files under ~/LegalCases so contact
lookups, case-number searches, and cross-case text queries resolve in <1s
without spending LLM tokens scanning hundreds of files.
"""
from __future__ import annotations

from broker_client import maybe_delegate
import argparse
import document_pages as pages
import json
import os
import re
import sqlite3
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from trusted_files import case_roots, case_subtree, open_below
from pathlib import Path
from typing import Any

INDEXABLE_EXTS = frozenset(pages.PAGED | {".docx", ".md", ".txt", ".csv"})
SKIP_DIRS = frozenset({".git", "__pycache__", "mcp-browser", "node_modules", ".venv", ".Trash"})

MOBILE_RE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")
LANDLINE_RE = re.compile(r"(?<!\d)(0\d{2,3}-\d{7,8})(?!\d)")
CASE_NO_RE = re.compile(r"[（(]\d{4}[）)][\u4e00-\u9fff0-9A-Za-z]{1,14}\d+号")


def default_cases_root() -> Path:
    return Path(os.environ.get("LEGAL_CASES_DIR", str(Path.home() / "LegalCases"))).expanduser()


def default_db_path() -> Path:
    return Path(
        os.environ.get("CASE_SEARCH_DB", str(Path.home() / ".config/legal-advisor/case_search.db"))
    ).expanduser()


def _has_pymupdf() -> bool:
    try:
        import pymupdf  # noqa: F401, PLC0415
        return True
    except ImportError:
        return False


def _extract_file_text(path: Path, stream, *, max_pdf_pages: int = 60, max_chars: int = 120000) -> str:
    """Extract searchable plain text from PDF, DOCX, or UTF-8 text files."""
    ext = path.suffix.lower()
    try:
        if ext in {".md", ".txt", ".csv"}:
            return stream.read(max_chars * 4).decode("utf-8", errors="ignore")[:max_chars]
        if ext == ".docx":
            with zipfile.ZipFile(stream) as zf:
                xml_bytes = zf.read("word/document.xml")
            root = ET.fromstring(xml_bytes)
            chunks = [el.text for el in root.iter() if el.text]
            return "".join(chunks)[:max_chars]
        if ext in pages.PAGED:
            return pages.extract(stream.read(), ext, max_pdf_pages, {})
    except Exception:
        return ""
    return ""


def extract_file_text(path: Path, **kwargs) -> str:
    with open_below(path) as stream:
        return _extract_file_text(path, stream, **kwargs)


def _index_input(fp, roots, previous, max_bytes, coverage, max_pdf_pages, until=None):
    ext = fp.suffix.lower()
    path = str(fp)
    try:
        with open_below(fp, roots=roots) as stream:
            st = os.fstat(stream.fileno())
            if not 0 < st.st_size <= max_bytes:
                coverage[path] = {"complete": False}
                return None, None
            unchanged = previous == (st.st_mtime, st.st_size)
            if ext == ".pdf" and not _has_pymupdf():
                coverage[path] = {"complete": False}
                return st, None
            if ext in pages.PAGED:
                prior = coverage.get(path, {})
                if unchanged and prior.get("complete") and prior.get("mtime_ns") == st.st_mtime_ns:
                    return st, None
                coverage[path] = {"mtime_ns": st.st_mtime_ns}
                return st, pages.extract(stream.read(), ext, max_pdf_pages, coverage[path], until)
            coverage.pop(path, None)
            if unchanged:
                return st, None
            return st, _extract_file_text(fp, stream)
    except OSError:
        coverage[path] = {"complete": False}
        return None, None


def _store_doc(conn, root, fp, st, text, now):
    rel = str(fp.relative_to(root))
    case_dir = "/".join(Path(rel).parts[:2])
    phones, case_nos = extract_entities(text)
    conn.execute("""INSERT OR REPLACE INTO docs
        (path, rel_path, case_dir, filename, ext, mtime, size, text, phones, case_nos, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (str(fp), rel, case_dir, fp.name, fp.suffix.lower(), st.st_mtime, st.st_size, text,
         json.dumps(phones, ensure_ascii=False), json.dumps(case_nos, ensure_ascii=False), now))
    conn.execute("DELETE FROM docs_fts WHERE path = ?", (str(fp),))
    conn.execute("INSERT INTO docs_fts (path, rel_path, filename, text) VALUES (?, ?, ?, ?)",
                 (str(fp), rel, fp.name, text))


def extract_entities(text: str) -> tuple[list[str], list[str]]:
    """Extract deduplicated phone numbers and Chinese legal case numbers from text."""
    phones: list[str] = []
    seen_p: set[str] = set()
    for pat in (MOBILE_RE, LANDLINE_RE):
        for m in pat.findall(text):
            if m not in seen_p:
                seen_p.add(m)
                phones.append(m)
            if len(phones) >= 30:
                break
    case_nos: list[str] = []
    seen_c: set[str] = set()
    for m in CASE_NO_RE.findall(text):
        norm = m.replace("(", "（").replace(")", "）")
        if norm not in seen_c:
            seen_c.add(norm)
            case_nos.append(norm)
        if len(case_nos) >= 20:
            break
    return phones, case_nos


def _init_db(conn: sqlite3.Connection) -> bool:
    """Initialize schema and return True if FTS5 trigram tokenizer is active."""
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS docs (
            path TEXT PRIMARY KEY,
            rel_path TEXT NOT NULL,
            case_dir TEXT NOT NULL,
            filename TEXT NOT NULL,
            ext TEXT NOT NULL,
            mtime REAL NOT NULL,
            size INTEGER NOT NULL,
            text TEXT NOT NULL,
            phones TEXT NOT NULL,
            case_nos TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        )
        """
    )
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    row = conn.execute("SELECT value FROM meta WHERE key='fts_mode'").fetchone()
    if row:
        return row[0] == "trigram"
    try:
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(path UNINDEXED, rel_path, filename, text, tokenize='trigram')"
        )
        mode = "trigram"
    except sqlite3.OperationalError:
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(path UNINDEXED, rel_path, filename, text)"
        )
        mode = "unicode61"
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('fts_mode', ?)", (mode,))
    conn.commit()
    return mode == "trigram"


def update_index(
    root_dir: Path | None = None,
    db_path: Path | None = None,
    *,
    max_file_mb: float = 25.0,
    max_pdf_pages: int = 60,
) -> dict[str, Any]:
    """Incrementally index changed documents under root_dir and prune deleted paths."""
    root = (root_dir or default_cases_root()).expanduser()
    db = (db_path or default_db_path()).expanduser()
    db.parent.mkdir(parents=True, exist_ok=True)
    roots = case_roots()
    subtree = case_subtree(root, roots)
    if subtree is None or not subtree.is_dir():
        return {"ok": False, "error": "请选择案卷目录或其下的原始文件夹。", "indexed": 0, "skipped": 0, "pruned": 0}

    max_bytes = int(max_file_mb * 1024 * 1024)
    conn = sqlite3.connect(str(db), timeout=30.0)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        _init_db(conn)
        existing: dict[str, tuple[float, int]] = {
            r[0]: (float(r[1]), int(r[2]))
            for r in conn.execute("SELECT path, mtime, size FROM docs").fetchall()
        }
        prior = conn.execute("SELECT value FROM meta WHERE key='page_coverage'").fetchone()
        coverage = json.loads(prior[0]) if prior else {}
        discovered = set()
        # A large archive is read over several runs. Finished pages are kept.
        until = time.monotonic() + 600
        seen_paths: set[str] = set()
        indexed = 0
        skipped = 0
        now_i = int(time.time())

        for dirpath, dirnames, filenames in os.walk(subtree):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
            for fn in filenames:
                if fn.startswith((".", "~$")):
                    continue
                fp = root / Path(dirpath).relative_to(subtree) / fn
                ext = fp.suffix.lower()
                if ext not in INDEXABLE_EXTS:
                    continue
                p_str = str(fp)
                discovered.add(p_str)
                st, text = _index_input(fp, roots, existing.get(p_str), max_bytes, coverage, max_pdf_pages, until)
                if st is None:
                    skipped += 1
                    continue
                seen_paths.add(p_str)
                if text is None:
                    skipped += 1
                    continue
                _store_doc(conn, root, fp, st, text, now_i)
                indexed += 1

        stale = [p for p in existing if p not in seen_paths]
        for sp in stale:
            conn.execute("DELETE FROM docs WHERE path = ?", (sp,))
            conn.execute("DELETE FROM docs_fts WHERE path = ?", (sp,))

        coverage = {p: report for p, report in coverage.items() if p in discovered}
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('page_coverage', ?)", (json.dumps(coverage),))
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('last_indexed_at', ?)", (str(now_i),))
        conn.commit()
        total = conn.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
    finally:
        conn.close()
    try:
        os.chmod(db, 0o600)
    except OSError:
        pass
    return {
        "ok": True,
        "db": str(db),
        "root": str(root),
        "indexed": indexed,
        "skipped": skipped,
        "pruned": len(stale),
        "total_docs": int(total),
        "coverage": coverage,
        "complete": all(row["complete"] for row in coverage.values()),
    }


def _make_snippet(text: str, tokens: list[str], radius: int = 70) -> str:
    compact = re.sub(r"\s+", " ", text or "").strip()
    if not compact:
        return ""
    low = compact.lower()
    pos = -1
    for tok in tokens:
        idx = low.find(tok.lower())
        if idx >= 0:
            pos = idx
            break
    if pos < 0:
        return compact[: radius * 2]
    start = max(0, pos - radius)
    end = min(len(compact), pos + radius + 30)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(compact) else ""
    return f"{prefix}{compact[start:end]}{suffix}"


def _extract_nearby_phones(text: str, tokens: list[str], window: int = 160) -> list[str]:
    compact = re.sub(r"\s+", " ", text or "")
    low = compact.lower()
    found: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        t_low = tok.lower()
        start = 0
        while True:
            idx = low.find(t_low, start)
            if idx < 0:
                break
            chunk = compact[max(0, idx - window) : min(len(compact), idx + len(tok) + window)]
            for pat in (MOBILE_RE, LANDLINE_RE):
                for ph in pat.findall(chunk):
                    if ph not in seen:
                        seen.add(ph)
                        found.append(ph)
            start = idx + len(tok)
            if len(found) >= 8:
                return found
    return found


def search_index(
    query: str,
    *,
    db_path: Path | None = None,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Query the offline case index using FTS5 trigram with LIKE fallback for short CJK tokens."""
    db = (db_path or default_db_path()).expanduser()
    tokens = [t.strip() for t in re.split(r"\s+", str(query or "").strip()) if t.strip()]
    if not tokens or not db.is_file():
        return []

    conn = sqlite3.connect(str(db))
    try:
        fts_row = conn.execute("SELECT value FROM meta WHERE key='fts_mode'").fetchone()
        use_trigram = bool(fts_row and fts_row[0] == "trigram" and all(len(t) >= 3 for t in tokens))
        rows: list[tuple[Any, ...]] = []
        if use_trigram:
            match_expr = " AND ".join('"' + t.replace('"', '""') + '"' for t in tokens)
            try:
                rows = conn.execute(
                    """
                    SELECT d.rel_path, d.case_dir, d.filename, d.text, d.phones, d.case_nos
                    FROM docs_fts f
                    JOIN docs d ON d.path = f.path
                    WHERE docs_fts MATCH ?
                    ORDER BY bm25(docs_fts), d.mtime DESC
                    LIMIT ?
                    """,
                    (match_expr, max(1, int(limit))),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []

        if not rows:
            where_parts = ["(rel_path LIKE ? OR filename LIKE ? OR text LIKE ?)" for _ in tokens]
            params: list[Any] = []
            for t in tokens:
                like = f"%{t}%"
                params.extend([like, like, like])
            params.append(max(1, int(limit)))
            rows = conn.execute(
                f"""
                SELECT rel_path, case_dir, filename, text, phones, case_nos
                FROM docs
                WHERE {' AND '.join(where_parts)}
                ORDER BY mtime DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
    finally:
        conn.close()

    hits: list[dict[str, Any]] = []
    for rel_path, case_dir, filename, text, phones_json, case_nos_json in rows:
        try:
            doc_phones = json.loads(phones_json or "[]")
        except Exception:
            doc_phones = []
        try:
            doc_cases = json.loads(case_nos_json or "[]")
        except Exception:
            doc_cases = []
        near_phones = _extract_nearby_phones(text, tokens)
        hits.append(
            {
                "rel_path": rel_path,
                "case_dir": case_dir,
                "filename": filename,
                "snippet": _make_snippet(text, tokens),
                "nearby_phones": near_phones,
                "doc_phones": doc_phones[:6],
                "case_nos": doc_cases[:4],
            }
        )
    return hits


def format_telegram_search_results(query: str, hits: list[dict[str, Any]], db_path=None) -> str:
    """Render concise mobile-friendly Telegram output for /search."""
    note = "" if pages.index_status(db_path or default_db_path()) else "有些材料还没读全，可能有遗漏。"
    if not hits:
        return f"案卷里没搜到「{query}」。" + note
    first = hits[0]
    names = "》、《".join(dict.fromkeys(Path(h["rel_path"]).stem for h in hits[:4]))
    where = f"在《{names}》{'等材料' if len(hits) > 4 else ''}里找到了「{query}」"
    excerpt = re.sub(r"[。！？!?]+", "，", first.get("snippet", "")).strip("，")
    if excerpt:
        where += f"，其中《{Path(first['rel_path']).stem}》里写着“{excerpt}”"
    phones = first.get("nearby_phones") or first.get("doc_phones") or []
    missing = [n for n in phones[:2] if n not in excerpt]
    if missing:
        where += "，这份材料里还留有电话" + "、".join(missing)
    return where + "。" + note


def main() -> int:
    maybe_delegate("case_search_index")
    ap = argparse.ArgumentParser(description="Incremental SQLite FTS5 search index for ~/LegalCases")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_idx = sub.add_parser("index", help="Build or incrementally update the local case search index")
    p_idx.add_argument("--root", default=str(default_cases_root()))
    p_idx.add_argument("--db", default=str(default_db_path()))
    p_idx.add_argument("--max-file-mb", type=float, default=25.0)
    p_idx.add_argument("--json", action="store_true", dest="as_json")

    p_q = sub.add_parser("search", help="Search the local case index")
    p_q.add_argument("--query", "-q", required=True)
    p_q.add_argument("--db", default=str(default_db_path()))
    p_q.add_argument("--limit", type=int, default=8)
    p_q.add_argument("--json", action="store_true", dest="as_json")

    args = ap.parse_args()
    if args.cmd == "index":
        res = update_index(Path(args.root), Path(args.db), max_file_mb=args.max_file_mb)
        if args.as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(
                f"[case_search_index] total={res.get('total_docs', 0)} "
                f"complete={res.get('complete', False)} indexed={res.get('indexed', 0)} skipped={res.get('skipped', 0)} pruned={res.get('pruned', 0)}"
            )
        return 0 if res.get("ok") else 1

    hits = search_index(args.query, db_path=Path(args.db), limit=args.limit)
    if args.as_json:
        print(json.dumps({"complete": pages.index_status(Path(args.db)), "query": args.query, "count": len(hits), "hits": hits}, ensure_ascii=False, indent=2))
    else:
        print(format_telegram_search_results(args.query, hits, Path(args.db)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
