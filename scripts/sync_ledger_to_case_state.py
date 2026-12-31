#!/usr/bin/env python3
"""Idempotent silent importer from Markdown `案件总台账.md` into structured `CaseStateStore`.

Keeps `~/LegalCases/案件状态/*.json` as the single structured source of truth for
programs/watchdogs while leaving `案件总台账.md` intact as the human-readable overview.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import trusted_files as files
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import case_state as cs  # noqa: E402

CLOSED_MARKERS = ("已结案", "已撤回", "已归档", "已关闭", "已终结")
SYNTHETIC_TEST_MARKERS = ("sz_medicare_unseen", "YB2026122199", "example.invalid")
CASE_NO_RE = re.compile(r"(?:（|\()20\d{2}(?:）|\))[^\s，。,；;、|]{2,28}号|[\u4e00-\u9fff]{2,10}〔20\d{2}〕\d+号")
DATE_RE = re.compile(r"\b(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})\b")


def _infer_track(category: str, text: str) -> str:
    combined = f"{category} {text}"
    if any(k in combined for k in ("民事诉讼", "行政诉讼", "再审", "行政复议", "劳动仲裁", "法律援助", "法院", "检察")):
        return "judicial"
    if any(k in combined for k in ("12315", "市场监管", "医保", "文旅", "卫健", "行政查处")):
        return "regulatory"
    if any(k in combined for k in ("信访", "督察", "纪检", "12388", "12389", "律协", "监督")):
        return "supervision"
    return "mixed"


def _infer_stage(status_text: str) -> str:
    s = status_text.strip()
    if any(k in s for k in ("待提交", "待起草", "拟稿", "准备")):
        return "drafting"
    if any(k in s for k in ("待立案", "已提交", "审核中")):
        return "submitted"
    if any(k in s for k in ("补正", "复查", "核查", "监督", "再审", "上诉")):
        return "review"
    if any(k in s for k in ("在办", "审理中", "等待", "办理中", "已受理")):
        return "awaiting_reply"
    return "intake"


def parse_active_ledger_rows(md_text: str) -> list[dict[str, Any]]:
    """Parse active case rows from Section 1 of `案件总台账.md` (stopping at archived/receipt sections)."""
    rows: list[dict[str, Any]] = []
    in_archive_or_tail = False
    for raw in md_text.splitlines():
        line = raw.strip()
        if line.startswith("##"):
            if any(k in line for k in ("已结案", "历史归档", "回执流水", "自动化提交")):
                in_archive_or_tail = True
            else:
                in_archive_or_tail = False
            continue
        if in_archive_or_tail or not line.startswith("|"):
            continue
        cols = [c.strip().strip("`").strip("*") for c in line.strip("|").split("|")]
        if len(cols) < 5:
            continue
        if cols[0] in {"序号", ":---", "---"} or set(cols[0]) <= {"-", ":"}:
            continue
        if not re.fullmatch(r"\d{1,4}", cols[0]):
            continue
        category = cols[1]
        dir_name = cols[2]
        subject = cols[3]
        status_txt = cols[4]
        next_txt = cols[5] if len(cols) > 5 else ""
        if any(m in status_txt for m in CLOSED_MARKERS):
            continue
        combined = f"{dir_name} {subject} {status_txt} {next_txt}"
        if any(tok in combined for tok in SYNTHETIC_TEST_MARKERS):
            continue
        cno_m = CASE_NO_RE.search(combined)
        case_no = cno_m.group(0) if cno_m else ""
        dates = [f"{int(y):04d}-{int(m):02d}-{int(d):02d}" for y, m, d in DATE_RE.findall(next_txt)]
        rows.append(
            {
                "seq": cols[0],
                "category": category,
                "dir_name": dir_name,
                "subject": subject,
                "status_text": status_txt,
                "next_text": next_txt,
                "case_no": case_no,
                "track": _infer_track(category, combined),
                "stage": _infer_stage(status_txt),
                "dates": dates,
            }
        )
    return rows


def sync_ledger_to_case_state(
    ledger_path: Path,
    store: cs.CaseStateStore,
) -> dict[str, int]:
    """Silently import/sync all active rows from `案件总台账.md` into `CaseStateStore`."""
    if not files.is_file(ledger_path):
        return {"scanned": 0, "created": 0, "updated": 0, "skipped_existing_case_no": 0}

    md_text = files.read_text(ledger_path, errors="ignore")
    rows = parse_active_ledger_rows(md_text)

    # Index existing cases by case_no so we do not duplicate court_online-synced records
    existing_by_cno: dict[str, str] = {}
    for entry in store.list():
        cid = str(entry.get("case_id") or "")
        if not cid:
            continue
        try:
            full = store.get(cid)
            cno = str((full.get("case_refs") or {}).get("case_no") or "").strip()
            if cno:
                existing_by_cno[cno] = cid
        except Exception:
            continue

    created = 0
    updated = 0
    skipped_cno = 0
    for row in rows:
        cno = row["case_no"]
        dir_key = row["dir_name"] or row["subject"]
        if cno and cno in existing_by_cno and not existing_by_cno[cno].startswith("ledger-"):
            skipped_cno += 1
            continue
        cid = f"ledger-{hashlib.sha1(dir_key.encode('utf-8')).hexdigest()[:10]}"
        clean_subject = re.sub(r"[`*]+", "", row["subject"]).strip()
        clean_next = re.sub(r"[`*]+", "", row["next_text"]).strip()
        subj_short = clean_subject if len(clean_subject) <= 100 else clean_subject[:99].rstrip("，； ") + "…"
        next_short = clean_next if len(clean_next) <= 180 else clean_next[:179].rstrip("，； ") + "…"
        title = f"{row['category']} · {cno or Path(dir_key).name} · {subj_short}".strip()
        refs = {"ledger_dir": dir_key, "category": row["category"], "source": "ledger_md"}
        if cno:
            refs["case_no"] = cno

        try:
            existing = store.get(cid)
        except cs.CaseStateError:
            existing = None

        if existing is None:
            store.create(
                case_id=cid,
                title=title,
                track=row["track"],
                stage=row["stage"],
                case_refs=refs,
            )
            for dt_s in row["dates"][:2]:
                store.add_deadline(cid, name=f"台账节点：{next_short}", date=dt_s, source="ledger_md")
            if clean_next:
                store.set_next_action(cid, action=clean_next[:240], owner="advisor")
            created += 1
        else:
            changed = False
            has_live_events = any(
                isinstance(ev, dict) and ev.get("type") not in {"", "case_created"}
                for ev in (existing.get("events") or [])
            )
            if (
                not has_live_events
                and existing.get("stage") != row["stage"]
                and existing.get("stage") not in {"closed", "paused"}
            ):
                store.update(cid, stage=row["stage"])
                changed = True
            existing_deadlines = existing.get("deadlines") or []
            known_dates = {str(d.get("date") or "") for d in existing_deadlines}
            # Upgrade previously 40-char truncated ledger deadline labels in-place
            upgraded_dl = False
            for dl in existing_deadlines:
                old_name = str(dl.get("name") or "")
                if dl.get("source") == "ledger_md" and old_name.startswith("台账节点："):
                    new_name = f"台账节点：{next_short}"
                    if old_name != new_name and len(new_name) > len(old_name):
                        dl["name"] = new_name
                        upgraded_dl = True
            if upgraded_dl:
                store.update(cid, deadlines=existing_deadlines)
                changed = True
            for dt_s in row["dates"][:2]:
                if dt_s not in known_dates:
                    store.add_deadline(cid, name=f"台账节点：{next_short}", date=dt_s, source="ledger_md")
                    changed = True
            if changed:
                updated += 1

    return {
        "scanned": len(rows),
        "created": created,
        "updated": updated,
        "skipped_existing_case_no": skipped_cno,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Idempotent silent sync from 案件总台账.md to CaseStateStore")
    ap.add_argument("--ledger", default=str(Path.home() / "LegalCases/案件总台账.md"))
    ap.add_argument("--case-state-dir", default="")
    args = ap.parse_args()
    store = cs.CaseStateStore(Path(args.case_state_dir).expanduser()) if args.case_state_dir else cs.CaseStateStore()
    stats = sync_ledger_to_case_state(Path(args.ledger).expanduser(), store)
    print(json.dumps({"ok": True, **stats, "total_cases_in_store": len(store.list())}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
