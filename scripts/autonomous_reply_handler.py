#!/usr/bin/env python3
"""Autonomous closed-loop dispatcher for newly arrived official emails, bounces, and portal replies.

Replaces passive mechanical notifications ("收到邮件《...》，请帮我核对实际签收日期") with:
  1. Outbound-supersession & historical-backfill suppression: skips replies that were already
     answered by a later outbound submission in ApprovalStore / 案件总台账.md, or >72h historical
     messages discovered when a new IMAP folder is scanned for the first time.
  2. Procedural transfer / acceptance / auto-receipt silence: marks pure internal transfers and
     routine receipts `auto_handled=True` so CaseStateStore records them silently without alerting.
  3. Immediate background AI Legal Advisor wakeup (`followup_store` `source="bot"` work task):
     downloads attachments, writes a private `0600` intake packet JSON, and wakes `followup_runner`
     within <=20s so `agy` reads the full letter + attachments, computes statutory deadlines from
     the arrival date, auto-executes Tier-2 counter-moves (rebuttal / redirected disclosure /
     procedural supplement), and notifies the owner ONLY on substantive outcomes or Tier-1 cards.
"""
from __future__ import annotations

import datetime as dt
import email.utils
import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import approval_store as aps
import autonomy_policy as autopol
import case_event_bus as ceb
import case_state as cs
import followup_store as fstore
import gate_check as gc
import legal_deadlines as ld
import trusted_files as files
import watch_progress as wp
from io_utils import atomic_write_json
from trusted_runtime import private_dir

_REPLY_PREFIX_RE = re.compile(r"^(?:\s*(?:Re|RE|Fw|FW|Fwd|回复|答复|转发)\s*[:：]\s*)+")
_EMAIL_ADDR_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24}")
_CJK_CHUNK_RE = re.compile(r"[\u4e00-\u9fff]{4,}")
_LEDGER_RECEIPT_ROW_RE = re.compile(
    r"^\|\s*(20\d{2}-\d{2}-\d{2})\s*\|\s*([A-Za-z0-9_.-]+)\s*\|\s*([^|]+)\|\s*([^|]+)\|"
)


def parse_mail_timestamp(raw_date: str) -> float | None:
    """Parse RFC-2822 or ISO-8601 email date string into epoch seconds."""
    s = str(raw_date or "").strip()
    if not s:
        return None
    cleaned = re.sub(r"\s*\([A-Za-z]{2,6}\)\s*$", "", s).strip()
    for candidate in (s, cleaned):
        try:
            parsed = email.utils.parsedate_to_datetime(candidate)
            if parsed is not None:
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=ld.TZ)
                return float(parsed.timestamp())
        except Exception:
            pass
    try:
        iso_norm = re.sub(r"^(\d{4})[./](\d{1,2})[./](\d{1,2})", r"\1-\2-\3", cleaned)
        parsed_iso = dt.datetime.fromisoformat(iso_norm)
        if parsed_iso.tzinfo is None:
            parsed_iso = parsed_iso.replace(tzinfo=ld.TZ)
        return float(parsed_iso.timestamp())
    except Exception:
        return None


def normalize_subject_core(subject: str) -> str:
    """Strip Re:/回复: prefixes, suffixes after em-dash, and whitespace for topic matching."""
    s = _REPLY_PREFIX_RE.sub("", str(subject or "").strip())
    s = s.split("——")[0].split("--")[0]
    return re.sub(r"[\s《》“”\"'（）()【】\[\]:：，,。；;、]+", "", s)


def _topics_match(in_core: str, out_core: str) -> bool:
    if not in_core or not out_core:
        return False
    if len(in_core) >= 6 and (in_core in out_core or out_core in in_core):
        return True
    in_chunks = [c for c in _CJK_CHUNK_RE.findall(in_core) if len(c) >= 6]
    return any(chunk in out_core for chunk in in_chunks)


def _collect_outbound_records(
    approval_store: aps.ApprovalStore | None,
    ledger_text: str = "",
) -> list[dict[str, Any]]:
    outbound: list[dict[str, Any]] = []
    if approval_store is not None:
        try:
            recs = approval_store.list_records()
        except Exception:
            recs = []
        for rec in recs:
            st = str(rec.get("status") or "")
            if st != "SUBMITTED":
                continue
            ts = float(rec.get("committed_at") or 0)
            if ts <= 0:
                continue
            payload = rec.get("payload") or {}
            subj = str(payload.get("subject") or payload.get("summary") or rec.get("summary") or "")
            rcpts = {
                m.lower()
                for m in _EMAIL_ADDR_RE.findall(
                    " ".join(
                        [
                            str(rec.get("target_label") or ""),
                            json.dumps(payload.get("to") or [], ensure_ascii=False),
                            json.dumps(payload.get("cc") or [], ensure_ascii=False),
                        ]
                    )
                )
            }
            outbound.append(
                {
                    "ts": ts,
                    "day": dt.datetime.fromtimestamp(ts, ld.TZ).date().isoformat() if ts > 0 else "",
                    "core": normalize_subject_core(subj),
                    "recipients": rcpts,
                }
            )
    if ledger_text:
        for line in ledger_text.splitlines():
            m = _LEDGER_RECEIPT_ROW_RE.match(line.strip())
            if not m:
                continue
            day_s, _ch, target_s, subj_s = m.groups()
            rcpts = {addr.lower() for addr in _EMAIL_ADDR_RE.findall(target_s)}
            try:
                end_of_day = dt.datetime.fromisoformat(f"{day_s}T23:59:59").replace(tzinfo=ld.TZ).timestamp()
            except ValueError:
                end_of_day = 0.0
            outbound.append(
                {
                    "ts": end_of_day,
                    "day": day_s,
                    "core": normalize_subject_core(subj_s),
                    "recipients": rcpts,
                }
            )
    return outbound


def is_reply_superseded_by_outbound(
    reply: dict[str, Any],
    *,
    outbound_records: list[dict[str, Any]],
) -> bool:
    """Return True if an outbound submission on the same matter already happened after this reply arrived."""
    in_core = normalize_subject_core(str(reply.get("subject") or ""))
    if len(in_core) < 5:
        return False
    in_ts = parse_mail_timestamp(str(reply.get("date") or ""))
    in_day = (
        dt.datetime.fromtimestamp(in_ts, ld.TZ).date().isoformat()
        if in_ts is not None
        else str(reply.get("date") or "")[:10]
    )
    sender_addrs = {m.lower() for m in _EMAIL_ADDR_RE.findall(str(reply.get("from") or ""))}

    for out in outbound_records:
        topic_ok = _topics_match(in_core, out["core"])
        sender_ok = bool(sender_addrs and sender_addrs.intersection(out["recipients"]) and _topics_match(in_core[:10], out["core"]))
        if not (topic_ok or sender_ok):
            continue
        out_ts = float(out.get("ts") or 0.0)
        out_day = str(out.get("day") or "")
        if in_ts is not None and out_ts > 0:
            # Exact ApprovalStore timestamps must strictly postdate the email; date-only ledger rows require a strictly later day or explicit Re: rebuttal.
            if out_ts > in_ts + 30 and (out_day > in_day or out_ts < in_ts + 86300 or "澄清" in out["core"]):
                return True
        elif in_day and out_day and out_day > in_day:
            return True
    return False


def is_historical_backfill(
    reply: dict[str, Any],
    *,
    now_ts: float | None = None,
    max_age_hours: float = 72.0,
) -> bool:
    """Return True when a newly scanned email is older than `max_age_hours` and not a court delivery."""
    if str(reply.get("category") or "") == "court_delivery" or wp.court_sms(reply):
        return False
    in_ts = parse_mail_timestamp(str(reply.get("date") or ""))
    if in_ts is None:
        return False
    cur = time.time() if now_ts is None else float(now_ts)
    return (cur - in_ts) > (max_age_hours * 3600.0)


def _packet_dir() -> Path:
    d = private_dir() / "auto_reply_packets"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _extract_attachment_previews(paths: list[Path]) -> list[dict[str, str]]:
    previews: list[dict[str, str]] = []
    for p in paths[:4]:
        txt = ""
        try:
            if p.suffix.lower() in {".txt", ".md", ".csv", ".json"}:
                txt = p.read_text(encoding="utf-8", errors="ignore")[:3000]
            else:
                txt = str(gc.extract_text(p) or "")[:3000]
        except Exception:
            txt = ""
        previews.append({"name": p.name, "path": str(p), "text_excerpt": txt.strip()})
    return previews


def enqueue_autonomous_mail_tasks(
    bounces: list[dict[str, Any]],
    replies: list[dict[str, Any]],
    *,
    adapter: Any = None,
    case_store: cs.CaseStateStore | None = None,
    approval_store: aps.ApprovalStore | None = None,
    ledger_text: str = "",
    now_ts: float | None = None,
    autonomy_enabled: bool | None = None,
) -> dict[str, Any]:
    """Filter historical/procedural mail and enqueue immediate AI closed-loop tasks for actionable items."""
    cur_ts = time.time() if now_ts is None else float(now_ts)
    apr_store = approval_store or aps.ApprovalStore()
    auto_on = bool(autopol.load_policy().get("enabled")) if autonomy_enabled is None else bool(autonomy_enabled)
    c_store = case_store
    if c_store is None:
        try:
            c_store = cs.CaseStateStore()
        except Exception:
            c_store = None
    if not ledger_text:
        default_ledger = Path(os.environ.get("LEGAL_LEDGER_PATH", str(Path.home() / "LegalCases/案件总台账.md"))).expanduser()
        if files.is_file(default_ledger):
            try:
                ledger_text = files.read_text(default_ledger, errors="ignore")
            except Exception:
                ledger_text = ""

    outbound = _collect_outbound_records(apr_store, ledger_text)
    superseded_count = 0
    procedural_count = 0
    enqueued_numbers: list[int] = []

    try:
        fu_enabled = bool(fstore.read().get("enabled", True))
    except Exception:
        fu_enabled = False

    for kind, items in (("bounce", bounces or []), ("reply", replies or [])):
        for row in items:
            if not isinstance(row, dict):
                continue
            subj = str(row.get("subject") or "").strip()
            summ = str(row.get("summary") or "").strip()
            sender = str(row.get("from") or "").strip()

            if kind == "reply":
                if row.get("acknowledgement") or (
                    wp.is_procedural_non_substantive_notice(f"{subj} {summ}")
                    and not row.get("verified_duties")
                ):
                    row["auto_handled"] = True
                    row["procedural_silent"] = True
                    procedural_count += 1
                    continue
                if is_reply_superseded_by_outbound(row, outbound_records=outbound) or is_historical_backfill(
                    row, now_ts=cur_ts
                ):
                    row["auto_handled"] = True
                    row["superseded_or_historical"] = True
                    superseded_count += 1
                    continue

            if not (fu_enabled and auto_on):
                continue

            att_paths: list[Path] = []
            muid = str(row.get("mail_uid") or "").strip()
            if kind == "reply" and adapter is not None and muid:
                try:
                    att_paths = list(adapter.download_reply_attachments(muid) or [])
                    row["_downloaded_attachments"] = [str(p) for p in att_paths]
                except Exception:
                    att_paths = []

            matched_cid = ""
            if c_store is not None:
                try:
                    cid_hit, _ = ceb.match_case_id(
                        c_store,
                        case_ref=str(row.get("case_ref") or row.get("case_no") or ""),
                        text_blob=f"{sender} {subj} {summ}",
                    )
                    matched_cid = str(cid_hit or "")
                except Exception:
                    matched_cid = ""

            seed = f"{kind}|{muid or sender}|{subj}|{row.get('date', '')}"
            pkt_id = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
            pkt_path = _packet_dir() / f"mail_{pkt_id}.json"
            att_previews = _extract_attachment_previews(att_paths)
            body_snip = str(
                row.get("body")
                or row.get("reply_text")
                or row.get("original_text")
                or row.get("snippet")
                or ""
            )[:4000]
            discovered_routes: list[dict[str, Any]] = []
            try:
                import route_discovery
                att_excerpts = " ".join(str(a.get("text_excerpt") or "") for a in att_previews)
                discovered_routes = route_discovery.discover_routes_from_text(
                    f"{subj}\n{summ}\n{body_snip}\n{att_excerpts}",
                    organ=sender.split("<")[0].strip(" \"'"),
                    case_id=matched_cid,
                )
            except Exception:
                discovered_routes = []

            packet = {
                "packet_id": pkt_id,
                "kind": kind,
                "arrived_at": str(row.get("date") or ""),
                "from": sender,
                "subject": subj,
                "triage_summary": summ,
                "category": str(row.get("category") or kind),
                "requires_action": bool(row.get("requires_action", True)),
                "verified_duties": row.get("verified_duties") or [],
                "body_snippet": body_snip,
                "attachments": att_previews,
                "matched_case_id": matched_cid,
                "discovered_gov_routes": discovered_routes,
            }
            atomic_write_json(pkt_path, packet)

            sender_label = sender.split("<")[0].strip(" \"'")[:20] or sender[:24] or "对方机关"
            short_subj = (subj or summ or "政务来信")[:34]
            goal = f"【新来件自动闭环】处理{sender_label}《{short_subj}》[{pkt_id[:8]}]"
            next_step = (
                f"读取来件数据包 {pkt_path}，核对关联案卷与已发件记录后自主完成归档算期、"
                "二级静默跟进重投或实质结果同步，最后调用 followup.py done 结项。"
            )
            try:
                now_int = int(cur_ts)
                tag_marker = f"[{pkt_id[:8]}]"
                with fstore.transaction() as data:
                    if not data.get("enabled", True):
                        continue
                    existing_open = next(
                        (
                            r
                            for r in (data.get("items") or [])
                            if r.get("status") in fstore.OPEN and tag_marker in str(r.get("goal") or "")
                        ),
                        None,
                    )
                    if existing_open is not None:
                        saved_num = int(existing_open["number"])
                    else:
                        saved = fstore.add(
                            data,
                            source="bot",
                            kind="work",
                            goal=goal,
                            next=next_step,
                            case_id=matched_cid,
                            at=now_int + 60,
                            now=now_int,
                        )
                        saved.update(
                            next_at=now_int,
                            slot_at=now_int,
                            pending_notices=[],
                            announced_revision=saved["revision"],
                        )
                        saved_num = int(saved["number"])
                    enqueued_numbers.append(saved_num)
                row["auto_handled"] = True
                row["enqueued_followup"] = saved_num
            except Exception:
                continue

    return {
        "superseded_or_historical": superseded_count,
        "procedural_silent": procedural_count,
        "enqueued_followups": enqueued_numbers,
    }
