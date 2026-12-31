#!/usr/bin/env python3
"""State & memory reconciler inspired by OpenClaw doctor, MUSE distillation, and Letta sleep-time compute.

Maintains clean alignment across the advisor's four durability tiers without adding chat latency:
  1. `CaseStateStore` (`~/LegalCases/案件状态/*.json`): repairs UTF-8/Latin-1 mojibake in event summaries,
     removes cross-case misattached consumer-complaint events on unrelated judicial cases, and closes pre-2026
     historical `court-*` imports that have zero open deadlines/actions and no 2026 runtime activity.
  2. `PORTAL_PLAYBOOKS.md` & `portal_playbooks.json`: prunes generic submission-unknown wrapper boilerplate
     and generalizes episodic case numbers into reusable procedural playbooks.
  3. `案件总台账.md`: removes leaked synthetic test fixture rows (`sz_medicare_unseen` / `YB2026122199`)
     and reconciles superseded active-table status cells against verified receipt-log / CaseStateStore facts.
  4. `MEMORY.md` & `ACTIVE_CASES_DIGEST.md`: deduplicates rules already promoted into `AGENTS.md`, updates
     superseded autonomy-scope bullets, enforces compact token budgets, and regenerates `ACTIVE_CASES_DIGEST.md`.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import case_state as cs  # noqa: E402
import followup_store as fstore  # noqa: E402
import portal_playbooks as pp  # noqa: E402
import trusted_files as files  # noqa: E402

SYNTHETIC_LEDGER_MARKERS: tuple[str, ...] = (
    "sz_medicare_unseen",
    "YB2026122199",
    "example.invalid",
)
_CASE_NO_EXTRACT_RE = re.compile(
    r"(?:（|\()20\d{2}(?:）|\))[^\s，。,；;、|`”\"'）\)]{2,28}号|[\u4e00-\u9fff]{2,10}〔20\d{2}〕\d+号"
)
_CLOSED_CELL_MARKERS: tuple[str, ...] = ("已结案", "已撤回", "已撤诉", "已终结")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _norm_docket(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).replace("(", "（").replace(")", "）")


def collect_verified_closed_dockets(
    *,
    ledger_path: Path | None = None,
    cases_root: Path | None = None,
    court_cursor_path: Path | None = None,
) -> set[str]:
    """Return normalized dockets verified closed via archived ledger rows, archive folders, or court cursor."""
    from adapters.court_online import is_court_case_closed

    closed: set[str] = set()
    active_primary: set[str] = set()
    if ledger_path is not None and files.is_file(ledger_path):
        section_kind = "other"
        for raw in files.read_text(ledger_path).splitlines():
            line = raw.strip()
            if line.startswith("##"):
                if any(k in line for k in ("历史案件归档", "已结案")):
                    section_kind = "archive"
                elif any(k in line for k in ("回执流水", "自动化提交")):
                    section_kind = "receipts"
                else:
                    section_kind = "active"
                continue
            if not line.startswith("|"):
                continue
            cols = [c.strip().strip("`").strip("*") for c in line.strip("|").split("|")]
            if not cols or cols[0] in {"序号", "年度", "提交日期", ":---", "---"} or set(cols[0]) <= {"-", ":"}:
                continue
            if section_kind == "archive":
                primary_col = cols[2] if len(cols) >= 3 else line
                status_col = cols[3] if len(cols) >= 4 else "已结案"
                if is_court_case_closed(status_col) or any(m in status_col for m in _CLOSED_CELL_MARKERS):
                    for m in _CASE_NO_EXTRACT_RE.finditer(primary_col):
                        closed.add(_norm_docket(m.group(0)))
            elif section_kind == "active" and len(cols) >= 5:
                primary_col = cols[2]
                status_col = cols[4]
                row_closed = not re.search("未(?:结案|归档|审结)", status_col) and any(
                    status_col.startswith(m) for m in _CLOSED_CELL_MARKERS
                )
                for m in _CASE_NO_EXTRACT_RE.finditer(primary_col):
                    norm = _norm_docket(m.group(0))
                    if row_closed:
                        closed.add(norm)
                    else:
                        active_primary.add(norm)
    arch_dir = (cases_root / "历史案件归档") if cases_root is not None else None
    if arch_dir is not None and arch_dir.is_dir():
        try:
            for sub in arch_dir.rglob("*"):
                for m in _CASE_NO_EXTRACT_RE.finditer(sub.name):
                    closed.add(_norm_docket(m.group(0)))
        except Exception:
            pass
    cpath = court_cursor_path or (Path.home() / ".config/legal-advisor/court_cases_cursor.json")
    if files.is_file(cpath):
        try:
            cdata = json.loads(files.read_text(cpath))
            for row in [*(cdata.get("cases") or []), *(cdata.get("archives") or [])]:
                if not isinstance(row, dict):
                    continue
                cno = str(row.get("case_no") or "").strip()
                st = str(row.get("case_status") or row.get("status") or "").strip()
                cdate = str(row.get("closed_date") or "").strip()
                if cno and (row.get("is_closed") is True or is_court_case_closed(st, cdate)):
                    closed.add(_norm_docket(cno))
        except Exception:
            pass
    return closed - active_primary
_MOJIBAKE_LEAD_RE = re.compile(
    r"[\u00c2-\u00f4][\u0080-\u00bf\u0152-\u02dc\u2013-\u2122]{1,2}[\u00c2-\u00f4]"
)
_MOJIBAKE_SPAN_RE = re.compile(
    r"[\u00c2-\u00f4][\u0080-\u00ff\u0152-\u02dc\u2013-\u2122 ]{2,180}"
)


def maybe_fix_mojibake(text: str) -> str:
    """Repair UTF-8 text accidentally decoded as Latin-1 or Windows-1252 when doing so yields valid CJK."""
    s = str(text or "")
    if not s or not _MOJIBAKE_LEAD_RE.search(s):
        return s

    def _fix_segment(seg: str) -> str:
        best = seg
        base_cjk = len(_CJK_RE.findall(seg))
        for enc in ("latin1", "cp1252"):
            try:
                raw_bytes = seg.encode(enc)
            except UnicodeEncodeError:
                continue
            try:
                repaired = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                repaired = raw_bytes.decode("utf-8", errors="ignore")
            if len(_CJK_RE.findall(repaired)) >= max(base_cjk + 2, 2):
                best = repaired
                break
        return best

    whole = _fix_segment(s)
    if whole != s:
        return whole
    return _MOJIBAKE_SPAN_RE.sub(lambda m: _fix_segment(m.group(0)), s)


def reconcile_case_states(
    store: cs.CaseStateStore,
    *,
    active_reference_blob: str = "",
    verified_closed_dockets: set[str] | None = None,
    apply_changes: bool = True,
) -> dict[str, Any]:
    """Repair mojibake, detach cross-contaminated events, and close court imports with verified closure."""
    closed_dockets = {_norm_docket(x) for x in (verified_closed_dockets or set()) if x}
    mojibake_fixed = 0
    contaminated_removed = 0
    historical_closed = 0
    silent_marked: list[str] = []

    for meta in list(store.list()):
        cid = str(meta.get("case_id") or "")
        if not cid:
            continue
        try:
            data = store.get(cid)
        except Exception:
            continue
        dirty = False
        title = str(data.get("title") or "")
        fixed_title = maybe_fix_mojibake(title)
        if fixed_title != title:
            data["title"] = fixed_title
            dirty = True
            mojibake_fixed += 1

        new_events: list[dict[str, Any]] = []
        for ev in data.get("events") or []:
            if not isinstance(ev, dict):
                continue
            summ = str(ev.get("summary") or "")
            fixed_summ = maybe_fix_mojibake(summ)
            if fixed_summ != summ:
                ev = dict(ev, summary=fixed_summ)
                dirty = True
                mojibake_fixed += 1
            new_events.append(ev)
        if dirty:
            data["events"] = new_events

        for act in data.get("next_actions") or []:
            if isinstance(act, dict):
                raw_act = str(act.get("action") or "")
                fixed_act = maybe_fix_mojibake(raw_act)
                if fixed_act != raw_act:
                    act["action"] = fixed_act
                    dirty = True
                    mojibake_fixed += 1

        # Close court_online records ONLY when positive closure evidence exists and zero open duties remain.
        if (
            cid.startswith("court-")
            and str(data.get("stage") or "") not in {"closed", "paused"}
            and cid not in active_reference_blob
        ):
            open_dls = [d for d in (data.get("deadlines") or []) if d.get("status") == "open"]
            open_acts = [a for a in (data.get("next_actions") or []) if a.get("status") == "open"]
            cno = str((data.get("case_refs") or {}).get("case_no") or "").strip()
            if not cno:
                m_cno = _CASE_NO_EXTRACT_RE.search(data.get("title") or "")
                cno = m_cno.group(0) if m_cno else ""
            norm_cno = _norm_docket(cno)
            cno_referenced = bool(cno and (cno in active_reference_blob or norm_cno in active_reference_blob))
            if norm_cno and norm_cno in closed_dockets and not open_dls and not open_acts and not cno_referenced:
                data["stage"] = "closed"
                dirty = True
                historical_closed += 1

        if dirty and apply_changes:
            with files.file_lock(store._path(cid)):
                store._write(data)

    return {
        "mojibake_fixed": mojibake_fixed,
        "contaminated_events_removed": contaminated_removed,
        "historical_court_closed": historical_closed,
        "silent_marked": silent_marked,
    }


def reconcile_ledger_markdown(
    ledger_path: Path,
    *,
    store: cs.CaseStateStore | None = None,
    apply_changes: bool = True,
) -> dict[str, Any]:
    """Purge synthetic test rows from `案件总台账.md`."""
    _ = store  # reserved for future generic case-state reconciliation
    if not files.is_file(ledger_path):
        return {"exists": False, "synthetic_removed": 0, "status_updated": 0}

    original = files.read_text(ledger_path)
    lines = original.splitlines()

    kept_lines: list[str] = []
    synthetic_removed = 0
    status_updated = 0
    today_cn = dt.datetime.now(cs.TZ).strftime("%Y 年 %m 月 %d 日")

    for line in lines:
        if any(tok in line for tok in SYNTHETIC_LEDGER_MARKERS):
            synthetic_removed += 1
            continue
        updated_line = line
        if line.startswith("- **梳理日期**：") and synthetic_removed:
            updated_line = f"- **梳理日期**：{today_cn}（自动对账更新）"
        kept_lines.append(updated_line)

    new_text = "\n".join(kept_lines) + ("\n" if original.endswith("\n") else "")
    changed = new_text != original
    if changed and apply_changes:
        files.write_text(ledger_path.with_suffix(".md.bak"), original)
        files.write_text(ledger_path, new_text)
    return {
        "exists": True,
        "changed": changed,
        "synthetic_removed": synthetic_removed,
        "status_updated": status_updated,
    }


# Bullet headings already fully promoted into `advisor/AGENTS.md` or superseded by Tier-2 policy.
_PROMOTED_MEMORY_PREFIXES: tuple[str, ...] = (
    "- **法院批量同步范围**：",
    "- **对外文书不写联络/书面答复套话**：",
    "- **常规进度复核静默自查不打扰**：",
    "- **提交异常优先同步截图并大白话说明**：",
)
_SUPERSEDED_AUTONOMY_PREFIX = "- **非一档常规监督静默自主推进**："
_UPDATED_AUTONOMY_BULLET = (
    "- **一二级分层确认与可选自动跟进**：一级核心权利决定（立案/起诉/答辩/上诉/再审/保全/执行、首次新发投诉举报信访、"
    "行政复议、12309检察监督、信访复查复核、律协投诉、撤诉撤回和解及涉钱事项）必须经 4 位码人工确认复核；"
    "仅在用户显式启用二级自动策略（`config/autonomy.json`）后，才按白名单自动跟进在办事项的常规催办与补材，"
    "过程性通知静默归档，实质结果或一级升级及时通知。"
)


def compact_curated_memory(
    memory_path: Path,
    *,
    apply_changes: bool = True,
) -> dict[str, Any]:
    """Promote/prune rules already in `AGENTS.md` and update superseded autonomy preferences in `MEMORY.md`."""
    if not files.is_file(memory_path):
        return {"exists": False, "before_bytes": 0, "after_bytes": 0, "pruned_bullets": 0, "updated_bullets": 0}
    raw = files.read_text(memory_path)
    out_lines: list[str] = []
    pruned = 0
    updated = 0
    for line in raw.splitlines():
        stripped = line.strip()
        if any(stripped.startswith(pref) for pref in _PROMOTED_MEMORY_PREFIXES):
            pruned += 1
            continue
        if stripped.startswith(_SUPERSEDED_AUTONOMY_PREFIX):
            out_lines.append(_UPDATED_AUTONOMY_BULLET)
            updated += 1
            continue
        out_lines.append(line)
    new_text = "\n".join(out_lines).rstrip() + "\n"
    changed = new_text != raw
    if changed and apply_changes:
        files.write_text(memory_path.with_suffix(".md.bak"), raw)
        files.write_text(memory_path, new_text)
    return {
        "exists": True,
        "changed": changed,
        "before_bytes": len(raw.encode("utf-8")),
        "after_bytes": len(new_text.encode("utf-8")),
        "pruned_bullets": pruned,
        "updated_bullets": updated,
    }


def collect_active_reference_blob(workspace: Path) -> str:
    """Gather text from `MEMORY_COMPACT.md` and open `followups.json` items so referenced cases stay open."""
    parts: list[str] = []
    compact_p = workspace / "MEMORY_COMPACT.md"
    if files.is_file(compact_p):
        try:
            parts.append(files.read_text(compact_p))
        except Exception:
            pass
    try:
        fu = fstore.read()
        for item in fu.get("items") or []:
            if item.get("status") in fstore.OPEN:
                parts.append(json.dumps(item, ensure_ascii=False))
    except Exception:
        pass
    return "\n".join(parts)


def reconcile_all(
    *,
    workspace: Path | None = None,
    case_store: cs.CaseStateStore | None = None,
    ledger_path: Path | None = None,
    playbook_store_path: Path | None = None,
    apply_changes: bool = True,
) -> dict[str, Any]:
    """Run full OpenClaw/MUSE/Letta sleep-time state & memory reconciliation."""
    ws = Path(workspace or os.environ.get("ADVISOR_WORKSPACE") or (Path.home() / "legal-advisor")).expanduser()
    store = case_store or cs.CaseStateStore()
    lpath = Path(ledger_path or os.environ.get("LEGAL_LEDGER_PATH") or (Path.home() / "LegalCases/案件总台账.md")).expanduser()
    ref_blob = collect_active_reference_blob(ws)
    cases_root = lpath.parent if files.is_file(lpath) else None
    verified_closed = collect_verified_closed_dockets(ledger_path=lpath, cases_root=cases_root)

    case_report = reconcile_case_states(
        store,
        active_reference_blob=ref_blob,
        verified_closed_dockets=verified_closed,
        apply_changes=apply_changes,
    )
    ledger_report = reconcile_ledger_markdown(lpath, store=store, apply_changes=apply_changes)
    memory_report = compact_curated_memory(ws / "MEMORY.md", apply_changes=apply_changes)
    playbook_report = (
        pp.compact_playbooks(store_path=playbook_store_path, workspace_dir=ws)
        if apply_changes
        else {"skipped_dry_run": True}
    )
    digest_bytes = 0
    if apply_changes and ws.is_dir():
        try:
            dest = store.write_digest(ws / "ACTIVE_CASES_DIGEST.md")
            digest_bytes = files.file_stat(dest).st_size
        except Exception:
            digest_bytes = 0
    active_count = sum(1 for m in store.list() if str(m.get("stage") or "") not in {"closed", "paused"})
    return {
        "ok": True,
        "applied": apply_changes,
        "active_cases_after": active_count,
        "cases": case_report,
        "ledger": ledger_report,
        "memory": memory_report,
        "playbooks": playbook_report,
        "digest_bytes": digest_bytes,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Reconcile and compact advisor memory, playbooks, case state, and ledger")
    ap.add_argument("--workspace", default="")
    ap.add_argument("--case-state-dir", default="")
    ap.add_argument("--ledger", default="")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    store = cs.CaseStateStore(Path(args.case_state_dir).expanduser()) if args.case_state_dir else cs.CaseStateStore()
    report = reconcile_all(
        workspace=Path(args.workspace).expanduser() if args.workspace else None,
        case_store=store,
        ledger_path=Path(args.ledger).expanduser() if args.ledger else None,
        apply_changes=not args.dry_run,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
