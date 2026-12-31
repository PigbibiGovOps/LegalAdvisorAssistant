#!/usr/bin/env python3
"""Minimal durable case state store for the legal advisor.

One JSON file per case under `LEGAL_CASE_STATE_DIR` (default
`~/LegalCases/案件状态/`), containing stage, parties, references, deadlines,
events, evidence index entries, and next actions. The store is local/private,
not committed to the repository.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
from case_watch_updates import choose_deadline, identify_deadlines, locked_change, update_deadlines_and_action
import court_service
import evidence_index
import trusted_files as files
import quiet_messages as quiet
import legal_deadlines as ld  # noqa: E402

TZ = ZoneInfo(os.environ.get("LEGAL_TZ", "Asia/Shanghai"))
DEFAULT_BASE = Path(
    os.environ.get("LEGAL_CASE_STATE_DIR", str(Path.home() / "LegalCases" / "案件状态"))
).expanduser()
CASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
TRACKS = {"judicial", "regulatory", "supervision", "negotiation", "mixed"}
STAGES = {"intake", "evidence", "drafting", "submitted", "awaiting_reply", "review", "closed"}
IDENTITY_MODES = {"real_name", "anonymous"}


class CaseStateError(RuntimeError):
    """Raised when a case state transition is invalid."""


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def _clean(value: Any, *, max_len: int = 500) -> str:
    return re.sub(r"[\r\n]+", " ", str(value or "")).strip()[:max_len]


def _validate_case_id(case_id: str) -> str:
    value = (case_id or "").strip()
    if not CASE_ID_RE.fullmatch(value):
        raise CaseStateError("case_id 只能包含字母、数字、点、下划线、连字符，且不超过 80 字符")
    return value


SIDECAR_JSON_FILES: frozenset[str] = frozenset({"来件归档.json"})


class CaseStateStore:
    def __init__(self, base_dir: Path | None = None) -> None:
        if base_dir is not None:
            self.base_dir = Path(base_dir)
        else:
            env_dir = os.environ.get("LEGAL_CASE_STATE_DIR", "").strip()
            self.base_dir = Path(env_dir).expanduser() if env_dir else DEFAULT_BASE
        files.ensure_directory(self.base_dir)

    def _path(self, case_id: str) -> Path:
        return self.base_dir / f"{_validate_case_id(case_id)}.json"

    def _load(self, case_id: str) -> dict[str, Any]:
        path = self._path(case_id)
        try:
            data = json.loads(files.read_text(path))
        except FileNotFoundError as exc:
            raise CaseStateError(f"未找到案件：{case_id}") from exc
        except Exception as exc:
            raise CaseStateError(f"案件状态文件无法读取：{case_id}") from exc
        if not isinstance(data, dict):
            raise CaseStateError(f"案件状态格式无效：{case_id}")
        return court_service.restore_deadlines(identify_deadlines(evidence_index.tidy(data)))

    def _write(self, data: dict[str, Any]) -> dict[str, Any]:
        data.pop("_rechecked", None)
        data["updated_at"] = now_iso()
        data["schema_version"] = 1
        files.write_json(self._path(str(data["case_id"])), identify_deadlines(data))
        return data

    @locked_change
    def create(
        self,
        *,
        case_id: str,
        title: str,
        track: str = "judicial",
        stage: str = "intake",
        identity_mode: str = "real_name",
        parties: dict[str, str] | None = None,
        case_refs: dict[str, str] | None = None,
        silent_autonomy: bool = False,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        cid = _validate_case_id(case_id)
        if track not in TRACKS:
            raise CaseStateError(f"未知轨道：{track}")
        if stage not in STAGES:
            raise CaseStateError(f"未知阶段：{stage}")
        if identity_mode not in IDENTITY_MODES:
            raise CaseStateError(f"未知 identity_mode：{identity_mode}")
        path = self._path(cid)
        if files.is_file(path) and not overwrite:
            raise CaseStateError(f"案件已存在：{cid}（如需覆盖请显式 overwrite）")
        data = {
            "case_id": cid,
            "title": _clean(title, max_len=200),
            "track": track,
            "stage": stage,
            "identity_mode": identity_mode,
            "silent_autonomy": bool(silent_autonomy),
            "parties": {k: _clean(v, max_len=120) for k, v in (parties or {}).items()},
            "case_refs": {k: _clean(v, max_len=120) for k, v in (case_refs or {}).items()},
            "deadlines": [],
            "events": [
                {"at": now_iso(), "type": "case_created", "summary": "案件建档", "source": "case_state"}
            ],
            "evidence": [],
            "next_actions": [],
            "created_at": now_iso(),
        }
        return self._write(data)

    def get(self, case_id: str) -> dict[str, Any]:
        return self._load(case_id)

    def iter_cases(self, unreadable: list[str] | None = None) -> Iterator[dict[str, Any]]:
        """Yield readable cases and optionally collect the basenames skipped by this scan."""
        for name in files.directory_names(self.base_dir):
            path = self.base_dir / name
            if not path.name.endswith(".json") or path.name in SIDECAR_JSON_FILES:
                continue
            try:
                if not CASE_ID_RE.fullmatch(path.stem):
                    raise CaseStateError("Invalid case filename")
                case = self.get(path.stem)
                if case.get("case_id") != path.stem:
                    raise CaseStateError("Case ID differs from filename")
                for key in ("case_refs", "parties"):
                    if not isinstance(case.get(key, {}), dict):
                        raise CaseStateError(f"Invalid {key}")
                for key in ("events", "deadlines", "next_actions"):
                    rows = case.get(key, [])
                    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                        raise CaseStateError(f"Invalid {key}")
            except (CaseStateError, OSError):
                if unreadable is not None:
                    unreadable.append(path.name)
                continue
            yield case

    def list(self) -> list[dict[str, Any]]:
        entries = []
        for data in self.iter_cases():
            try:
                mtime = files.file_stat(self._path(data["case_id"])).st_mtime
            except OSError:
                continue
            meta = {
                "case_id": data.get("case_id"),
                "title": data.get("title"),
                "track": data.get("track"),
                "stage": data.get("stage"),
                "silent_autonomy": bool(data.get("silent_autonomy")),
                "updated_at": data.get("updated_at"),
                "open_actions": sum(1 for a in data.get("next_actions") or [] if a.get("status") == "open"),
            }
            entries.append((mtime, meta))
        entries.sort(key=lambda entry: entry[0], reverse=True)
        return [meta for _, meta in entries]

    @locked_change
    def update(self, case_id: str, **fields: Any) -> dict[str, Any]:
        data = self._load(case_id)
        if "stage" in fields and fields["stage"] not in STAGES:
            raise CaseStateError(f"未知阶段：{fields['stage']}")
        if "track" in fields and fields["track"] not in TRACKS:
            raise CaseStateError(f"未知轨道：{fields['track']}")
        for key in ("title", "track", "stage"):
            if key in fields:
                data[key] = _clean(fields[key], max_len=200)
        if "silent_autonomy" in fields:
            data["silent_autonomy"] = bool(fields["silent_autonomy"])
        if "parties" in fields and isinstance(fields["parties"], dict):
            data["parties"] = {k: _clean(v, max_len=120) for k, v in fields["parties"].items()}
            court_service.refresh_parties(data)
        if "case_refs" in fields and isinstance(fields["case_refs"], dict):
            data["case_refs"] = {k: _clean(v, max_len=120) for k, v in fields["case_refs"].items()}
        if "deadlines" in fields and isinstance(fields["deadlines"], list):
            cleaned_deadlines: list[dict[str, Any]] = []
            for item in fields["deadlines"]:
                if isinstance(item, dict):
                    row = dict(item)
                    if "name" in row:
                        row["name"] = _clean(row["name"], max_len=240)
                    cleaned_deadlines.append(row)
            data["deadlines"] = cleaned_deadlines
        return self._write(data)

    @locked_change
    def add_event(
        self,
        case_id: str,
        *,
        event_type: str,
        summary: str,
        source: str = "",
        at: str | None = None,
    ) -> dict[str, Any]:
        data = self._load(case_id)
        data["events"].append({
            "at": _clean(at, max_len=40) or now_iso(),
            "type": _clean(event_type, max_len=80),
            "summary": _clean(summary),
            "source": _clean(source, max_len=80),
        })
        return self._write(data)

    def apply_watch_event(
        self, case_id: str, *, event: dict[str, Any], deadline: dict[str, str] | None,
        proposal: dict[str, Any], should_close: Callable[[dict, dict], bool], closure_note: str,
    ) -> tuple[dict, int, int, int, int]:
        """Commit a watch event and its dependent changes in one atomic case write."""
        with files.file_lock(self._path(case_id)):
            data = self.get(case_id)
            for stored in data["events"]:
                if stored.get("event_key") == event["event_key"]:
                    return stored, 0, 0, 0, 0
            stamp = now_iso()
            automatic = bool(event.get("matched_automatically"))
            closed, add_deadline, add_action = update_deadlines_and_action(
                data, deadline, proposal, should_close, closure_note, stamp, automatic=automatic, event=event
            )
            stored = {
                "event_key": event["event_key"], "type": event["event_type"], "at": stamp,
                "summary": _clean(event["summary"], max_len=300), "source": event["source"],
                "event_date": event["event_date"], "due_date": proposal["due"],
            }
            if automatic:
                stored.update(type="automatic_match", matched_automatically=True)
            if closed:
                stored["dismiss_ref"] = event.get("case_ref") or ""
                stored["dismiss_dates"] = sorted(set(closed))
            data["events"].append(stored)
            self._write(data)
            return stored, 1, int(add_deadline), len(closed), int(add_action)

    @locked_change
    def add_deadline(
        self,
        case_id: str,
        *,
        name: str,
        date: str = "",
        kind: str = "natural",
        source: str = "",
        computed: dict | None = None,
    ) -> dict[str, Any]:
        if kind not in {"natural", "working"}:
            raise CaseStateError("deadline kind 只能是 natural 或 working")
        dates = ld.stored_dates(computed) if computed else {"date": _clean(date, max_len=20)}
        if not dates["date"]:
            raise CaseStateError("请提供期限日期")
        data = self._load(case_id)
        data["deadlines"].append({
            "name": _clean(name, max_len=120),
            **dates,
            "kind": kind,
            "source": _clean(source, max_len=120),
            "status": "open",
        })
        return self._write(data)

    @locked_change
    def close_deadline(
        self,
        case_id: str,
        *,
        name: str = "",
        date: str = "",
        index: int = -1,
        deadline_id: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        """Mark an open deadline as done so watchers stop alerting (submit/ack completed)."""
        data = self._load(case_id)
        open_items = [d for d in data.get("deadlines") or [] if d.get("status") == "open"]
        target = choose_deadline(open_items, deadline_id=deadline_id, index=index, name=name, date=date)
        if target is None:
            raise CaseStateError("未找到匹配的开放期限（可用 --index 指定序号）")
        target["status"] = "done"
        target["closed_at"] = now_iso()
        if note:
            target["note"] = _clean(note, max_len=200)
        return self._write(data)

    @locked_change
    def close_deadlines_matching(
        self,
        case_id: str,
        keywords: list[str],
        *,
        note: str = "",
    ) -> list[str]:
        """Close open deadlines whose name contains any keyword (submission done, no repeat alerts)."""
        data = self._load(case_id)
        closed: list[str] = []
        for item in data.get("deadlines") or []:
            if item.get("status") == "done":
                continue
            name = str(item.get("name") or "")
            if any(str(k).strip() and str(k) in name for k in keywords):
                item["status"] = "done"
                item["closed_at"] = now_iso()
                if note:
                    item["note"] = _clean(note, max_len=200)
                closed.append(name)
        if closed:
            self._write(data)
        return closed

    @locked_change
    def add_evidence(
        self,
        case_id: str,
        *,
        evidence_id: str,
        path: str,
        sha256: str,
        size: int,
        kind: str,
        label: str = "",
        acquisitions=None,
    ) -> dict[str, Any]:
        data = self._load(case_id)
        evidence_index.record_case(data["evidence"], {
            "id": _clean(evidence_id, max_len=80),
            "path": _clean(path, max_len=500),
            "sha256": _clean(sha256, max_len=64),
            "size": int(size),
            "kind": _clean(kind, max_len=40),
            "label": _clean(label, max_len=160),
        }, acquisitions)
        return self._write(data)

    @locked_change
    def set_next_action(
        self,
        case_id: str,
        *,
        action: str,
        owner: str = "advisor",
        due: str = "",
    ) -> dict[str, Any]:
        if owner not in {"advisor", "owner"}:
            raise CaseStateError("owner 只能是 advisor 或 owner")
        data = self._load(case_id)
        data["next_actions"].append({
            "action": _clean(action, max_len=300),
            "owner": owner,
            "due": _clean(due, max_len=20),
            "status": "open",
            "created_at": now_iso(),
        })
        return self._write(data)

    @locked_change
    def complete_action(self, case_id: str, index: int) -> dict[str, Any]:
        data = self._load(case_id)
        actions = data.get("next_actions") or []
        if index < 0 or index >= len(actions):
            raise CaseStateError(f"next action 序号无效：{index}")
        actions[index]["status"] = "done"
        actions[index]["closed_at"] = now_iso()
        return self._write(data)

    def open_deadlines(self, today: Any | None = None) -> list[dict[str, Any]]:
        """Return all open deadlines with days_left, for the daily watcher."""
        from datetime import date as _date

        base_day = today or datetime.now(TZ).date()
        if isinstance(base_day, str):
            base_day = _date.fromisoformat(base_day)
        out: list[dict[str, Any]] = []
        for meta in self.list():
            try:
                data = self.get(str(meta["case_id"]))
            except Exception:
                continue
            for item in data.get("deadlines") or []:
                if item.get("status") != "open" or data.get("stage") == "closed" or quiet.checking(item.get("name")):
                    continue
                try:
                    due = _date.fromisoformat(str(ld.watch_date(item, base_day)))
                except ValueError:
                    continue
                out.append({
                    **item, "date": due.isoformat(),
                    "days_left": (due - base_day).days,
                    "summary": f"{data.get('title') or data.get('case_id')} · {item.get('name') or '期限'}",
                    "case_id": data.get("case_id"),
                    "deadline_id": item["deadline_id"], "name": item.get("name", ""),
                    "provisional": item.get("provisional", False),
                    "source": item.get("source") or "case_state",
                })
        return sorted(out, key=lambda x: x["days_left"])

    def closed_deadlines(self) -> list[dict[str, Any]]:
        """Return closed/done deadlines and deadlines under closed cases so ledger stale rows stay suppressed."""
        out: list[dict[str, Any]] = []
        for meta in self.list():
            try:
                data = self.get(str(meta["case_id"]))
            except Exception:
                continue
            case_closed = str(data.get("stage") or "").strip().lower() == "closed"
            title = str(data.get("title") or data.get("case_id") or "")
            case_refs = data.get("case_refs") or {}
            case_no = str(case_refs.get("case_no") or "").strip() if isinstance(case_refs, dict) else ""
            petition_ref = (
                str(case_refs.get("query_code") or case_refs.get("petition_no") or "").strip()
                if isinstance(case_refs, dict)
                else ""
            )
            ref_blob = " ".join(x for x in (case_no, petition_ref) if x not in title)
            if case_closed:
                out.append({
                    "date": "",
                    "summary": f"{title} {ref_blob}".strip(),
                    "case_id": data.get("case_id"),
                    "case_closed": True,
                })
            for item in data.get("deadlines") or []:
                if item.get("status") not in ("done", "superseded") and not case_closed:
                    continue
                dates = ld.stored_dates(item)
                if not dates["date"]:
                    continue
                out.append({
                    **dates, "deadline_id": item["deadline_id"], "name": item.get("name", ""),
                    "summary": f"{title} {ref_blob} · {item.get('name') or '期限'}".strip(),
                    "case_id": data.get("case_id"),
                    "case_closed": case_closed,
                })
        return out

    def summary(self, case_id: str) -> dict[str, Any]:
        data = self._load(case_id)
        return {
            "case_id": data.get("case_id"),
            "title": data.get("title"),
            "track": data.get("track"),
            "stage": data.get("stage"),
            "identity_mode": data.get("identity_mode", "real_name"),
            "open_deadlines": [] if data.get("stage") == "closed" else list(filter(quiet.open_owner_date, data.get("deadlines") or [])),
            "open_actions": [a for a in data.get("next_actions") or [] if a.get("status") == "open"],
            "evidence_count": len(data.get("evidence") or []),
            "last_event": (data.get("events") or [{}])[-1] if data.get("events") else {},
            "updated_at": data.get("updated_at"),
        }

    def render_digest_markdown(
        self,
        *,
        horizon_days: int = 14,
        max_active: int = 12,
        today: Any | None = None,
    ) -> str:
        """Render a compact, read-only Markdown index of upcoming deadlines & active cases."""
        lines: list[str] = [
            f"# 活跃案件与近期红线只读索引（自动生成：{now_iso()}）",
            "",
            "> 本文件由 `scripts/case_state.py digest` 自动生成，只读勿手改；如需某案详情请按 `case_id` 调用 `case_state.py get`。",
            "",
            f"## 近期红线（含已超期及未来 {horizon_days} 天）",
        ]
        upcoming = quiet.priority([
            d for d in filter(quiet.owner_date, self.open_deadlines(today=today))
            if int(d.get("days_left", 9999)) <= horizon_days
        ])[:15]
        if upcoming:
            for item in upcoming:
                lines.append(f"- `{item['case_id']}` {ld.reminder(item)}")
        else:
            lines.append("- （未来两周内无开放红线）")

        lines.extend(["", f"## 活跃在办案件指针（按优先度与最近更新，最多 {max_active} 件）"])
        paused_re = re.compile(r"暂不处理|暂时不处理|不用跟进|已暂停跟进|不再跟进")
        ranked: list[tuple[int, str, dict[str, Any]]] = []
        for meta in self.list():
            stage = str(meta.get("stage") or "").lower()
            if stage in {"closed", "paused"}:
                continue
            cid = str(meta["case_id"])
            try:
                s = self.summary(cid)
            except Exception:
                continue
            last_ev = _clean((s.get("last_event") or {}).get("summary") or "", max_len=70)
            open_dls = s.get("open_deadlines") or []
            open_acts = s.get("open_actions") or []
            if not open_dls and paused_re.search(last_ev):
                continue
            if open_dls or open_acts:
                bucket = 2
            elif not cid.startswith("filing-"):
                bucket = 1
            else:
                bucket = 0
            ranked.append((bucket, str(s.get("updated_at") or meta.get("updated_at") or ""), s))
        ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
        if ranked:
            for _, _, s in ranked[:max_active]:
                cid = str(s["case_id"])
                last_ev = _clean((s.get("last_event") or {}).get("summary") or "", max_len=70)
                ev_suffix = f"；最近：{last_ev}" if last_ev else ""
                lines.append(
                    f"- `{cid}`｜{_clean(s.get('title'), max_len=60)}"
                    f"（{s.get('track')}/{s.get('stage')}，待办 {len(s.get('open_actions') or [])} 项{ev_suffix}）"
                )
            if len(ranked) > max_active:
                lines.append(f"- … 另有 {len(ranked) - max_active} 件活跃案件，按需用 `case_state.py list` 查询")
        else:
            lines.append("- （当前无在办案件记录）")
        return "\n".join(lines).rstrip() + "\n"

    def write_digest(
        self,
        output_path: Path,
        *,
        horizon_days: int = 14,
        max_active: int = 12,
        today: Any | None = None,
    ) -> Path:
        content = self.render_digest_markdown(horizon_days=horizon_days, max_active=max_active, today=today)
        output_path = Path(output_path)
        with files.file_lock(output_path):
            files.write_text(output_path, content)
        return output_path


def main() -> int:
    ap = argparse.ArgumentParser(description="Legal advisor durable case state CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("create")
    p.add_argument("--case-id", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--track", default="judicial", choices=sorted(TRACKS))
    p.add_argument("--stage", default="intake", choices=sorted(STAGES))
    p.add_argument("--identity-mode", default="real_name", choices=sorted(IDENTITY_MODES))
    p.add_argument("--overwrite", action="store_true")

    p = sub.add_parser("get")
    p.add_argument("case_id_pos", nargs="?", default="", help="Optional positional case_id")
    p.add_argument("--case-id", dest="case_id_opt", default="")
    sub.add_parser("list")
    p = sub.add_parser("update"); p.add_argument("--case-id", required=True); p.add_argument("--stage", default=""); p.add_argument("--title", default="")
    p = sub.add_parser("event"); p.add_argument("--case-id", required=True); p.add_argument("--type", required=True); p.add_argument("--summary", required=True); p.add_argument("--source", default="")
    p = sub.add_parser("deadline"); p.add_argument("--case-id", required=True); p.add_argument("--name", required=True); p.add_argument("--date", required=True); p.add_argument("--kind", default="natural", choices=["natural", "working"]); p.add_argument("--source", default="")
    p = sub.add_parser("evidence"); p.add_argument("--case-id", required=True); p.add_argument("--id", required=True); p.add_argument("--path", required=True); p.add_argument("--sha256", required=True); p.add_argument("--size", type=int, required=True); p.add_argument("--kind", required=True); p.add_argument("--label", default="")
    p = sub.add_parser("deadline-rule"); p.add_argument("--case-id", required=True); p.add_argument("--rule", required=True, choices=sorted(ld.RULES)); p.add_argument("--start", required=True); p.add_argument("--name", default="")
    p = sub.add_parser("next"); p.add_argument("--case-id", required=True); p.add_argument("--action", required=True); p.add_argument("--owner", default="advisor", choices=["advisor", "owner"]); p.add_argument("--due", default="")
    p = sub.add_parser("done"); p.add_argument("--case-id", required=True); p.add_argument("--index", type=int, required=True)
    p = sub.add_parser("done-deadline", aliases=["close-deadline"]); p.add_argument("--case-id", required=True); p.add_argument("--name", default=""); p.add_argument("--date", default=""); p.add_argument("--index", type=int, default=-1); p.add_argument("--note", default="")
    p = sub.add_parser("set-silent"); p.add_argument("case_id_pos", nargs="?", default=""); p.add_argument("--case-id", dest="case_id_opt", default=""); p.add_argument("--off", action="store_true")
    p = sub.add_parser("digest"); p.add_argument("--output", default=""); p.add_argument("--horizon-days", type=int, default=14); p.add_argument("--max-active", type=int, default=12)

    args = ap.parse_args()
    store = CaseStateStore()
    try:
        if args.cmd == "create":
            out = store.create(case_id=args.case_id, title=args.title, track=args.track, stage=args.stage, identity_mode=args.identity_mode, overwrite=args.overwrite)
        elif args.cmd == "get":
            target_id = (args.case_id_opt or args.case_id_pos or "").strip()
            if not target_id:
                raise CaseStateError("缺少 case_id（支持 case_state.py get <id> 或 --case-id <id>）")
            out = store.get(target_id)
        elif args.cmd == "list":
            out = store.list()
        elif args.cmd == "update":
            fields = {k: v for k, v in {"stage": args.stage, "title": args.title}.items() if v}
            out = store.update(args.case_id, **fields)
        elif args.cmd == "event":
            out = store.add_event(args.case_id, event_type=args.type, summary=args.summary, source=args.source)
        elif args.cmd == "deadline":
            out = store.add_deadline(args.case_id, name=args.name, date=args.date, kind=args.kind, source=args.source)
        elif args.cmd in {"done-deadline", "close-deadline"}:
            out = store.close_deadline(args.case_id, name=args.name, date=args.date, index=args.index, note=args.note)
        elif args.cmd == "evidence":
            out = store.add_evidence(args.case_id, evidence_id=args.id, path=args.path, sha256=args.sha256, size=args.size, kind=args.kind, label=args.label)
        elif args.cmd == "deadline-rule":
            dl = ld.deadline_for(args.rule, args.start)
            out = store.add_deadline(
                args.case_id,
                name=args.name or str(dl["label"]),
                computed=dl,
                kind=str(dl["kind"]) if dl["kind"] in {"natural", "working"} else "natural",
                source=f"rule:{args.rule}",
            )
            out["computed_deadline"] = dl
        elif args.cmd == "next":
            out = store.set_next_action(args.case_id, action=args.action, owner=args.owner, due=args.due)
        elif args.cmd == "done":
            out = store.complete_action(args.case_id, args.index)
        elif args.cmd == "set-silent":
            target_id = (args.case_id_opt or args.case_id_pos or "").strip()
            if not target_id:
                raise CaseStateError("缺少 case_id（支持 case_state.py set-silent <id> [--off]）")
            out = store.update(target_id, silent_autonomy=not bool(args.off))
        elif args.cmd == "digest":
            if args.output:
                dest = store.write_digest(Path(args.output), horizon_days=args.horizon_days, max_active=args.max_active)
                out = {"ok": True, "output": str(dest), "bytes": files.file_stat(dest).st_size}
            else:
                print(store.render_digest_markdown(horizon_days=args.horizon_days, max_active=args.max_active))
                return 0
        else:
            raise CaseStateError("未知命令")
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except CaseStateError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
