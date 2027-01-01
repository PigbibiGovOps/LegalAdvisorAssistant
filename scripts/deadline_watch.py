#!/usr/bin/env python3
"""Low-frequency, silent-when-calm legal deadline, WoMail & legal SMS watcher.

Enforces the anti-disturbance cadence defined in advisor/AGENTS.md:
  - Daily check: 100% silent unless an upcoming legal deadline is within <= 3 days,
    OR a new email bounce / official reply is detected,
    OR a new non-OTP legal / Tianyi call-assistant SMS alert arrives.
  - Weekly brief (Sunday or --weekly): emits one concise 30-second overview of active
    deadlines (next 14 days) and recent inbox/SMS status.
  - Deadlines come from the Markdown ledger and from open entries in the durable
    case-state store (`~/LegalCases/案件状态/`), deduplicated by date+summary.
"""
from __future__ import annotations

from broker_client import maybe_delegate
import argparse
from petition_form_fields import followup_payload
import datetime as dt
import hashlib
import inspect
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import trusted_files as files
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from legal_deadlines import reminder, stored_dates, TZ
import watch_progress as progress
from submission_index import petition_fields
import case_event_bus as ceb  # noqa: E402
import case_state as cs  # noqa: E402
import channel_adapters as ca  # noqa: E402
import court_feeds
import notice_voice
import quiet_messages as quiet
import rollout_limit
import channel_login
import private_trace as trace
import owner_outcomes
import court_service
import petition_closures as closures
import sms_backlog
import sms_relay as sr  # noqa: E402
import tg_client as tg  # noqa: E402
from watch_notices import clean_notice, covers_notices, append_watch_notices, case_scan_notices
from watch_polling import (
    REAUTH_CIRCUIT_OPEN_SECONDS, REAUTH_FIRST_BACKOFF_SECONDS, REAUTH_MAX_CONSECUTIVE_FAILURES,
    _CHANNEL_INFO, _poll_channel, _poll_result, _record_auto_reauth_result, _should_attempt_auto_reauth,
    court_notices,
)
from watch_state import (
    _record_cursor, load_notify_state, read_cursor, recover_ingestion, resolve_triage_command, save_notify_state,
    save_matching_attempts,
)
from io_utils import atomic_write_text, file_lock  # noqa: E402

DATE_RE = re.compile(r"\b(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})\b")
CASE_NO_RE = re.compile(
    r"(?:[（(]20\d{2}[）)][\u4e00-\u9fff0-9A-Za-z]{2,14}\d+号|[\u4e00-\u9fff]{2,12}[〔\[]20\d{2}[〕\]]\d+号)"
)
QUERY_CODE_RE = re.compile(r"\b(?:WT|GD|XF)[A-Za-z0-9_-]{6,26}\b", re.I)
CLOSED_MARKERS = ("已结案", "已撤回", "已完成", "已办结", "已关闭", "归档")
_POST_CLOSURE_STATUTORY_MARKERS: tuple[str, ...] = (
    "信访复查",
    "申请复查",
    "30日内复查",
    "复查期限",
    "复查截止",
    "信访复核",
    "复核申请",
    "行政复议",
    "行政诉讼",
    "起诉",
    "上诉",
    "再审",
    "补发",
    "督办",
    "空白办结",
)
_PRE_CLOSURE_PETITION_MARKERS: tuple[str, ...] = (
    "在办",
    "已提交",
    "待受理",
    "待办结",
    "建议复核",
    "受理跟进",
    "跟进复核",
    "网上信访",
    "信访",
)
ANONYMOUS_ISOLATED_MARKERS = ("| hotline12345 |", "hotline12345", "匿名反映")
TEST_POLLUTION_MARKERS = (
    "回执：test",
    "示例科技有限公司",
    "示例星河酒店有限公司",
    "某餐饮门店",
    "广东省某厅",
)


def _strip_md(text: str) -> str:
    """Strip inline Markdown markers (backticks, bold/italic asterisks) and normalize spaces."""
    s = str(text or "")
    s = re.sub(r"`([^`]*)`", r"\1", s)
    s = s.replace("`", "")
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = s.replace("**", "")
    return re.sub(r"\s+", " ", s).strip()


def _smart_trim(text: str, limit: int) -> str:
    """Trim only when exceeding limit, preferring semantic punctuation boundaries and adding ellipsis."""
    s = _strip_md(text)
    if len(s) <= limit:
        return s
    head = s[: max(1, limit - 1)]
    for sep in ("；", "。", "）", ")", "，", " "):
        pos = head.rfind(sep)
        if pos >= int(limit * 0.65):
            return head[: pos + (0 if sep == " " else 1)].rstrip("，； ") + "…"
    return head.rstrip("，；-—《「（( ") + "…"


def _extract_case_identity(text: str) -> str:
    """Extract a normalized case identity (court/arb case no. or normalized title) for cross-source dedupe."""
    cleaned = _strip_md(text)
    m = CASE_NO_RE.search(cleaned)
    if m:
        return (
            m.group(0)
            .replace("(", "（")
            .replace(")", "）")
            .replace("[", "〔")
            .replace("]", "〕")
        )
    # Remove leading track/category/index prefixes and take the primary title segment
    parts = [p.strip() for p in re.split(r"\s*·\s*", cleaned) if p.strip()]
    filtered: list[str] = []
    for p in parts:
        if re.fullmatch(r"\d{1,3}", p):
            continue
        if p in {"行政诉讼", "民事诉讼", "行政复议", "劳动仲裁", "法律援助", "再审监督", "非诉监督", "信访监督"}:
            continue
        if "/" in p and not p.startswith("http"):
            p = p.rsplit("/", 1)[-1].strip()
        if p.startswith("台账节点"):
            continue
        # Strip leading 2-6 CJK region prefix (e.g. city/district + underscore) so folder names match CaseStateStore titles
        p = re.sub(r"^[\u4e00-\u9fff]{2,6}_", "", p)
        filtered.append(p)
    core = filtered[0] if filtered else cleaned
    core = re.sub(r"^[\u4e00-\u9fff]{2,6}_", "", core)
    core = re.sub(r"[（(].*?[）)]", "", core)
    core = re.sub(r"[\s·\-_/\\:：，,。；;、]+", "", core)
    return core[:24].lower()


def _identities_match(left: str, right: str) -> bool:
    """Return True when two normalized case identities refer to the same case."""
    a = (left or "").strip().lower()
    b = (right or "").strip().lower()
    if not a or not b:
        return False
    if a == b:
        return True
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    return len(shorter) >= 8 and shorter in longer


def _format_ledger_row_summary(line: str) -> str:
    """Format a Markdown ledger row cleanly without truncating the deadline action."""
    if "|" not in line:
        return _smart_trim(line, 260)
    raw_cells = [_strip_md(c) for c in line.strip("| ").split("|")]
    cells = [c for c in raw_cells if c and not re.fullmatch(r"\d{1,3}", c)]
    if not cells:
        return _smart_trim(line, 260)

    # Collapse redundant directory path prefixes to their trailing case label
    norm_cells: list[str] = []
    for idx, c in enumerate(cells):
        if "/" in c and not c.startswith("http") and idx <= 2:
            tail = c.rsplit("/", 1)[-1].strip()
            if tail:
                c = tail
        if c not in norm_cells:
            norm_cells.append(c)

    if len(norm_cells) >= 4:
        # Typical ledger columns: [category, dir/case_no, subject, status, next_action]
        category = norm_cells[0]
        case_ref = norm_cells[1]
        action = norm_cells[-1]
        status = norm_cells[-2] if len(norm_cells) >= 5 else ""
        subject = norm_cells[2] if len(norm_cells) >= 5 else (norm_cells[2] if norm_cells[2] != action else "")
        head_bits = [category, case_ref]
        if subject and subject not in case_ref:
            head_bits.append(_smart_trim(subject, 55))
        if status and status != action:
            head_bits.append(_smart_trim(status, 45))
        head = " · ".join(b for b in head_bits if b)
        return f"{head}｜{_smart_trim(action, 160)}"

    return _smart_trim(" · ".join(norm_cells), 260)


def merge_and_dedupe_deadlines(
    ledger_items: list[dict[str, Any]],
    case_state_items: list[dict[str, Any]],
    closed_items: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Keep every case obligation, merging only a unique matching ledger action."""
    merged = [dict(item) for item in case_state_items]
    closed = closed_items or []
    seen = set()
    for row in ledger_items:
        key = deadline_key(row)
        if key in seen:
            continue
        seen.add(key)
        ident = _extract_case_identity(row["summary"])
        if any(c.get("case_closed") and _identities_match(ident, _extract_case_identity(c["summary"])) for c in closed):
            continue
        matches = [d for d in case_state_items + closed if _same_action(row, d, ident)]
        if len(matches) != 1:
            merged.append(dict(row))
        elif matches[0] in case_state_items:
            target = merged[case_state_items.index(matches[0])]
            if len(row["summary"]) > len(target["summary"]):
                target["summary"] = row["summary"]
    return sorted(merged, key=lambda x: (int(x.get("days_left", 0)), str(x.get("date") or "")))


def _same_action(row, candidate, ident):
    dates = stored_dates(candidate)
    if row.get("deadline_id") and row["deadline_id"] != candidate.get("deadline_id"):
        return False
    if row["date"] not in (dates["date"], dates.get("due"), dates.get("nominal")):
        return False
    if not _identities_match(ident, _extract_case_identity(candidate["summary"])):
        return False
    def action(item):
        raw = item.get("name") or item["summary"].split("｜")[-1].split(" · ")[-1]
        text = re.sub(r"[《》\s]", "", raw.removeprefix("台账节点：")).split("；关联")[0]
        return re.sub(r"^(?:.*?：)?(?:20\d{2}-\d{2}-\d{2}前|\d+个?工作日内|一审|二审)?(?:提交|物流)?", "", text)
    a, b = action(row), action(candidate)
    return bool(a and b) and (a == b or ("台账节点：" in candidate["summary"] and a.startswith(b)))


def deadline_key(item):
    identity = item.get("deadline_id") or hashlib.sha256(item["summary"].encode()).hexdigest()
    return f"{item['date']}|id:{identity}"


def select_deadline(items, arg, date=""):
    if arg.isdigit():
        return items[int(arg) - 1] if 0 < int(arg) <= len(items) else None
    found = [d for d in items if (not date or d["date"] == date)
             and arg.lower() in (d["summary"] + " " + d.get("name", "")).lower()]
    return found[0] if len(found) == 1 else None


def _extract_query_codes(text: str) -> set[str]:
    return {m.upper() for m in QUERY_CODE_RE.findall(str(text or ""))}


def _is_organ_mentioned(organ: str, summary: str) -> bool:
    org = re.sub(r"\s+", "", str(organ or "")).strip()
    if len(org) < 4:
        return False
    summ = re.sub(r"\s+", "", str(summary or ""))
    if org in summ:
        return True
    # Also allow core organ name without trailing department suffix noise
    for suf in ("维权部", "信访办", "办公室", "综合处", "投诉科"):
        if org.endswith(suf) and len(org) - len(suf) >= 4 and org[: -len(suf)] in summ:
            return True
    return False


def default_petition_cursor_path() -> Path:
    return Path(os.environ.get(
        "PETITION_WATCH_CURSOR_FILE", str(Path.home() / ".config/legal-advisor/petition_cursor.json")
    )).expanduser()


def suppress_closed_petition_deadlines(
    deadlines: list[dict[str, Any]],
    *,
    petition_snapshot: dict[str, Any] | None = None,
    petition_cursor_path: Path | None = None,
    case_store: cs.CaseStateStore | None = None,
) -> list[dict[str, Any]]:
    """Suppress stale pre-closure 'in-progress' petition deadlines already closed in portal snapshot or CaseStateStore.

    Never suppresses genuine post-closure statutory deadlines (e.g. 30-day review/reconsideration/litigation).
    """
    if not deadlines:
        return []

    snap = petition_snapshot
    if snap is None:
        snap = read_cursor(petition_cursor_path or default_petition_cursor_path())

    closed_codes: set[str] = set()
    closed_organ_dates: list[tuple[str, str]] = []
    for row in closures.current((snap or {}).get("petitions") or []):
        st = str(row.get("status") or "")
        if not any((closures.closed(st), "不予受理" in st)):
            continue
        for k in ("petition_no", "query_code"):
            val = str(row.get(k) or "").strip().upper()
            if val:
                closed_codes.add(val)
        organ = str(row.get("target_organ") or "").strip()
        sub_ymd = _extract_ymd(str(row.get("submitted_at") or ""))
        if organ and sub_ymd:
            closed_organ_dates.append((organ, sub_ymd))

    closed_case_ids: set[str] = set()
    if case_store is not None:
        try:
            for meta in case_store.list():
                cid = str(meta.get("case_id") or "")
                if not cid:
                    continue
                try:
                    full = case_store.get(cid)
                except Exception:
                    continue
                evs = progress.verified_events(full)
                has_pet_closure = any(
                    str(e.get("type") or "") in {"petition_blank_closure", "petition_substantive_reply"}
                    for e in evs
                    if isinstance(e, dict)
                )
                if not has_pet_closure:
                    continue
                closed_case_ids.add(cid)
                refs = full.get("case_refs") or {}
                if isinstance(refs, dict):
                    for rk in ("query_code", "petition_no"):
                        rv = str(refs.get(rk) or "").strip().upper()
                        if rv:
                            closed_codes.add(rv)
                for e in evs:
                    if isinstance(e, dict):
                        closed_codes.update(_extract_query_codes(str(e.get("summary") or "")))
        except Exception:
            pass

    if not closed_codes and not closed_organ_dates and not closed_case_ids:
        return list(deadlines)

    kept: list[dict[str, Any]] = []
    for item in deadlines:
        summary = str(item.get("summary") or "")
        # Never suppress genuine post-closure statutory deadlines (review/reconsideration/litigation/supervision)
        if any(mk in summary for mk in _POST_CLOSURE_STATUTORY_MARKERS):
            kept.append(item)
            continue
        if not any(mk in summary for mk in _PRE_CLOSURE_PETITION_MARKERS):
            kept.append(item)
            continue

        item_codes = _extract_query_codes(summary)
        if item_codes & closed_codes:
            continue
        item_cid = str(item.get("case_id") or "").strip()
        if item_cid and item_cid not in closed_case_ids:
            kept.append(item)
            continue
        if item_cid and item_cid in closed_case_ids and str(item.get("source") or "") in {"ledger_md", "", "case_state"}:
            continue
        if any(_is_organ_mentioned(org, summary) and sub_d in summary for org, sub_d in closed_organ_dates):
            continue
        kept.append(item)
    return kept

LEGAL_SMS_KEYWORDS = (
    "12368", "12309", "检察院", "检察机关", "送达", "判决", "裁定", "应诉", "举证", "调解书",
    "人民法院",
    "法院",
    "开庭",
    "传票",
    "补正",
    "立案",
    "诉讼费",
    "退费",
    "行政复议",
    "复议决定",
    "12345",
    "12388",
    "12389",
    "12315",
    "信访",
    "天翼通信助理",
    "智能应答",
    "代接",
)
OTP_EXCLUDE_KEYWORDS = ("验证码", "动态码", "校验码", "短信码")


def default_ledger_path() -> Path:
    primary = Path(os.environ.get("LEGAL_CASES_DIR", str(Path.home() / "LegalCases"))).expanduser() / "案件总台账.md"
    if files.is_file(primary):
        return primary
    legacy = Path.home() / "Dropbox" / "案件总台账.md"
    return legacy if files.is_file(legacy) else primary


def parse_ledger_deadlines(ledger_text: str, today: dt.date) -> list[dict[str, Any]]:
    """Extract upcoming or overdue deadline entries from a Markdown case ledger."""
    items: list[dict[str, Any]] = []
    for raw_line in ledger_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or set(line) <= {"|", "-", ":", " "}:
            continue
        if any(m in line for m in CLOSED_MARKERS):
            continue
        if any(m in line for m in ANONYMOUS_ISOLATED_MARKERS):
            continue
        if any(m in line for m in TEST_POLLUTION_MARKERS):
            continue
        action = quiet.ledger_action(line)
        if not action:
            continue
        dates: list[dt.date] = []
        for y, m, d in re.findall(r"(?<!\d)(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)", action):
            try:
                dates.append(dt.date(int(y), int(m), int(d)))
            except ValueError:
                continue
        if not dates:
            continue
        target_date = max(dates)
        days_left = (target_date - today).days
        if days_left < -30:
            continue
        clean_desc = _format_ledger_row_summary(line)
        items.append(
            {
                "date": target_date.isoformat(),
                "days_left": days_left,
                "summary": clean_desc, "subject": quiet.ledger_matter(line), "action": action, "ledger_key": owner_outcomes.matters.digest(line),
            }
        )
    items.sort(key=lambda x: x["days_left"])
    return items


SMS_ROUTINE_NOISE_PHRASES = (
    "您收到新邮件",
    "申请延期处理",
    "因情况复杂需进一步调处",
    "需进一步调处，现延期到",
    "满意度评价",
    "请在5天内评价",
)


def filter_legal_sms_messages(messages: list[dict[str, Any]], *, since_ms: int) -> tuple[list[dict[str, str]], int]:
    """Filter non-OTP real-name legal/official & Tianyi assistant notices and advance cursor safely."""
    import muse_portal_reader as mpr

    alerts: list[dict[str, str]] = []
    max_ts = since_ms
    for item in messages:
        ts = sr._received_at_ms(item) or 0
        if ts and ts <= since_ms:
            continue
        if ts > max_ts:
            max_ts = ts
        text = sr._message_text(item)
        if not text:
            continue
        if any(otp_kw in text for otp_kw in OTP_EXCLUDE_KEYWORDS):
            continue
        if any(phrase in text for phrase in SMS_ROUTINE_NOISE_PHRASES):
            continue
        source = str(item.get("sender") or item.get("from") or "")
        if mpr.is_anonymous_12345_signal(source, text):
            continue
        matched = [kw for kw in LEGAL_SMS_KEYWORDS if kw in text or kw == source]
        if not matched:
            continue
        if progress.is_non_substantive_court_reminder(text):
            continue
        if (
            ("人民法院" in text or "12368" in f"{source} {text}")
            and mpr.check_local_court_archive(text, reference_date=ts or None).get("status") in {"ALREADY_ARCHIVED_CLOSED", "ALREADY_ARCHIVED"}
        ):
            continue
        clean_body = quiet.court_sms.strip_forward_envelope(text)
        compact = re.sub(r"\s+", " ", clean_body or text).strip()
        details = quiet.court_sms.details(text)
        sender_tag = str(details.get("sms_sender") or "").strip()
        tag = (sender_tag if sender_tag and sender_tag != "短信转发"
               else min(matched, key=lambda kw: compact.find(kw) if kw in compact else len(compact)))
        alert = {"tag": tag, "preview": compact[:120], "text": compact[:500], **details}
        if ts:
            alert["received_at"] = dt.datetime.fromtimestamp(ts / 1000, TZ).date().isoformat()
        alerts.append(alert)
    return alerts, max_ts


def fetch_legal_sms_alerts(
    *,
    cursor_file: Path | None = None,
    pending_cursors: dict | None = None,
    dry_run: bool = False,
    env: dict[str, str] | os._Environ[str] = os.environ,
    opener=urllib.request.urlopen,
    notices=None, notify_state=None,
) -> list[dict[str, str]]:
    """Read-only poll of PushPlus protected inbox for new legal/Tianyi notices (skips OTPs)."""
    if not sr.is_sms_relay_configured(env, for_intercept=False):
        return []
    cpath = cursor_file or Path(
        os.environ.get("SMS_WATCH_CURSOR_FILE", str(Path.home() / ".config/legal-advisor/sms_watch_cursor.json"))
    ).expanduser()
    cursor = read_cursor(cpath) or {}
    if not isinstance(cursor.get("last_ts_ms"), int):
        cursor = {"last_ts_ms": int((time.time() - 86400) * 1000)}
    if cursor_file is None and not os.environ.get("SMS_WATCH_CURSOR_FILE"):
        rt_cpath = Path(
            os.environ.get(
                "SMS_DAILY_ADVISOR_CURSOR_FILE",
                str(Path.home() / ".config/legal-advisor/sms_daily_advisor_cursor.json"),
            )
        ).expanduser()
        rt_cur = read_cursor(rt_cpath) or {}
        rt_ts = rt_cur.get("last_ts_ms")
        if isinstance(rt_ts, int) and rt_ts > cursor["last_ts_ms"]:
            cursor = dict(cursor, last_ts_ms=rt_ts)
    since_ms = cursor["last_ts_ms"]
    def classify(page):
        return {i: alerts[0] for i, row in enumerate(page)
                if (alerts := filter_legal_sms_messages([row], since_ms=since_ms)[0])}

    def read():
        rows = sms_backlog.fetch(since_ms=since_ms, env=env, opener=opener)
        return sms_backlog.batch(rows, cursor, env, opener, classify)

    try:
        result = trace.bounded("sms", read, None)
    except Exception:
        result = None
    _, alerts, checkpoint, note = result or ([], [], cursor, "")
    _poll_result("sms", "error" if not result or checkpoint.get("gap") else "ok", notify_state, dry_run=dry_run)
    if note and notices is not None:
        notices.append(note)
    if not dry_run and checkpoint != cursor:
        _record_cursor(cpath, checkpoint, pending_cursors)
    return alerts


def _extract_ymd(raw: str) -> str:
    m = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", str(raw or ""))
    if not m:
        return ""
    return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"


_DOCKET_YEAR_RE = re.compile(r"[（(〔\[]((?:19|20)\d{2})[）)〕\]]")
_TERMINAL_FILING_STATUSES: frozenset[str] = frozenset({"已立案", "已撤回", "审核通过"})
_HISTORICAL_DOCKET_GRACE_DAYS = 90


def _extract_docket_year(text: str) -> int | None:
    m = _DOCKET_YEAR_RE.search(str(text or ""))
    return int(m.group(1)) if m else None


def _is_historical_docket_year(
    docket_year: int | None,
    ref_day: dt.date,
    *,
    grace_days: int = _HISTORICAL_DOCKET_GRACE_DAYS,
) -> bool:
    """Return True only when a prior docket year is past the post-year-end grace window."""
    if docket_year is None or docket_year >= ref_day.year:
        return False
    return (ref_day - dt.date(docket_year, 12, 31)).days > grace_days


def _days_since_ymd(ymd: str, today: dt.date) -> int | None:
    if not ymd:
        return None
    try:
        return (today - dt.date.fromisoformat(ymd)).days
    except ValueError:
        return None


def _has_open_work(case_data: dict[str, Any]) -> bool:
    has_dl = any(str(d.get("status") or "") == "open" for d in (case_data.get("deadlines") or []))
    has_act = any(str(a.get("status") or "") == "open" for a in (case_data.get("next_actions") or []))
    return has_dl or has_act


def reconcile_stale_case_states(
    store: cs.CaseStateStore,
    *,
    today: dt.date | None = None,
) -> dict[str, int]:
    """Close historical court-* cases (prior docket years past the 90-day grace window with no open deadlines/actions) and terminal/stale filing-* records."""
    ref_day = today or dt.datetime.now(TZ).date()
    closed_court = 0
    closed_filing = 0
    for data in list(store.iter_cases()):
        cid = str(data.get("case_id") or "")
        if str(data.get("stage") or "") == "closed":
            continue
        refs = data.get("case_refs") or {}
        if cid.startswith("court-"):
            if _has_open_work(data):
                continue
            docket_year = _extract_docket_year(str(refs.get("case_no") or data.get("title") or ""))
            if _is_historical_docket_year(docket_year, ref_day):
                store.update(cid, stage="closed")
                store.add_event(
                    cid,
                    event_type="case_closed",
                    summary=f"{docket_year}年历史案件无未结期限，已自动归档",
                    source="reconcile",
                )
                closed_court += 1
        elif cid.startswith("filing-"):
            st = str(refs.get("filing_status") or "").strip()
            updated_ymd = _extract_ymd(str(data.get("updated_at") or data.get("created_at") or ""))
            age = _days_since_ymd(updated_ymd, ref_day)
            is_terminal = st in _TERMINAL_FILING_STATUSES
            is_stale_reject = any(k in st for k in ("不通过", "退回")) and (age is None or age > 30)
            if (is_terminal or is_stale_reject) and not _has_open_work(data):
                store.update(cid, stage="closed")
                store.add_event(
                    cid,
                    event_type="case_closed",
                    summary=f"网上立案状态为「{st or '已终结'}」，已自动归档",
                    source="reconcile",
                )
                closed_filing += 1
    return {"closed_court": closed_court, "closed_filing": closed_filing}


def sync_unclosed_court_cases_to_case_state(
    snapshot: dict[str, Any],
    store: cs.CaseStateStore,
    *,
    today: dt.date | None = None,
) -> dict[str, int]:
    """Ensure every genuinely active court case and live pre-docket filing is tracked in CaseStateStore without reopening historical archives."""
    ref_day = today or dt.datetime.now(TZ).date()
    today_ymd = ref_day.isoformat()
    created = 0
    updated = 0
    closed_synced = 0

    # Sync docketed cases
    for item in snapshot.get("cases") or []:
        cno = str(item.get("case_no") or "").strip()
        if not cno:
            continue
        court = str(item.get("court") or "").strip()
        title = str(item.get("title") or "").strip()
        full_title = f"{court} {cno} {title}".strip()
        cid = f"court-{hashlib.sha1(cno.encode('utf-8')).hexdigest()[:10]}"
        is_closed = bool(item.get("is_closed"))
        target_stage = "closed" if is_closed else "awaiting_reply"
        hearing_ymd = _extract_ymd(str(item.get("hearing_time") or ""))
        future_hearing_ymd = hearing_ymd if (hearing_ymd and hearing_ymd >= today_ymd and not is_closed) else ""
        docket_year = _extract_docket_year(cno)
        item_upd_ymd = _extract_ymd(str(item.get("updated_at") or item.get("filed_date") or ""))
        upd_age = _days_since_ymd(item_upd_ymd, ref_day)
        is_historical_dormant = (
            _is_historical_docket_year(docket_year, ref_day)
            and not future_hearing_ymd
            and (upd_age is None or upd_age > 90)
        )

        try:
            existing = store.get(cid)
        except cs.CaseStateError:
            existing = None

        if existing is None:
            if is_closed or is_historical_dormant:
                continue
            store.create(
                case_id=cid,
                title=full_title,
                track="judicial",
                stage=target_stage,
                case_refs={"case_no": cno, "court": court, "source": "court_online"},
            )
            if future_hearing_ymd:
                court_service.feed_hearing(store, cid, future_hearing_ymd, item)
            created += 1
        else:
            changed = False
            if is_closed and existing.get("stage") != "closed":
                store.update(cid, stage="closed")
                store.add_event(cid, event_type="case_closed", summary="法院平台显示已结案/归档", source="court_online")
                closed_synced += 1
                changed = True
            elif is_historical_dormant and existing.get("stage") != "closed" and not _has_open_work(existing):
                store.update(cid, stage="closed")
                store.add_event(
                    cid,
                    event_type="case_closed",
                    summary=f"{docket_year}年历史案件长期无新进展，自动归档",
                    source="court_online",
                )
                closed_synced += 1
                changed = True
            elif not is_closed and existing.get("stage") == "closed":
                has_fresh_activity = bool(future_hearing_ymd) or (
                    upd_age is not None
                    and upd_age <= 30
                )
                if has_fresh_activity:
                    store.update(cid, stage="awaiting_reply")
                    changed = True
            if future_hearing_ymd:
                known_dl = {(d.get("name"), d.get("date")) for d in existing.get("deadlines") or []}
                if ("开庭时间", future_hearing_ymd) not in known_dl:
                    court_service.feed_hearing(store, cid, future_hearing_ymd, item)
                    changed = True
            if changed:
                updated += 1

    # Sync active pre-docket filings (pending review / needs supplement)
    for item in snapshot.get("filings") or []:
        fid = str(item.get("id") or "").strip()
        if not fid:
            continue
        st = str(item.get("status") or "").strip()
        cid = f"filing-{hashlib.sha1(fid.encode('utf-8')).hexdigest()[:10]}"
        f_ymd = _extract_ymd(str(item.get("updated_at") or item.get("submitted_at") or ""))
        f_age = _days_since_ymd(f_ymd, ref_day)
        is_stale_reject = any(k in st for k in ("不通过", "退回")) and (f_age is not None and f_age > 30)
        is_terminal = (not item.get("is_active", True)) or (st in _TERMINAL_FILING_STATUSES) or is_stale_reject
        try:
            existing = store.get(cid)
        except cs.CaseStateError:
            existing = None
        if is_terminal:
            if existing is not None and existing.get("stage") != "closed":
                store.update(cid, stage="closed")
                store.add_event(
                    cid,
                    event_type="case_closed",
                    summary=f"网上立案状态已更新为「{st or '已终结'}」",
                    source="court_online",
                )
                closed_synced += 1
                updated += 1
            continue
        court = str(item.get("court") or "").strip()
        title = str(item.get("title") or item.get("cause") or "网上立案").strip()
        stage = "review" if any(k in st for k in ("补正", "补充", "不通过", "退回")) else "submitted"
        if existing is None:
            store.create(
                case_id=cid,
                title=f"{court} {title}（网上立案）".strip(),
                track="judicial",
                stage=stage,
                case_refs={"filing_id": fid, "court": court, "filing_status": st, "source": "court_online"},
            )
            created += 1
        elif existing.get("stage") != stage:
            store.update(cid, stage=stage)
            updated += 1

    return {"created": created, "updated": updated, "closed_synced": closed_synced}


COURT_SMS_TRIGGER_KEYWORDS = ("12368", "人民法院", "电子送达", "传票", "补正", "裁定书", "判决书", "开庭")


def has_court_delivery_sms(sms_alerts: list[dict[str, str]]) -> bool:
    """Return True when newly received legal SMS alerts indicate a court delivery/notice."""
    for item in sms_alerts or []:
        hay = f"{item.get('tag') or ''} {item.get('preview') or ''}"
        if any(kw in hay for kw in COURT_SMS_TRIGGER_KEYWORDS):
            return True
    return False


def _court_cursor():
    return Path(os.environ.get("COURT_WATCH_CURSOR_FILE",
                               str(Path.home() / ".config/legal-advisor/court_cases_cursor.json"))).expanduser()


def _auto_proxy_sign_enabled() -> bool:
    return os.environ.get("COURT_AUTO_SIGN_DELIVERIES", "on").strip().lower() not in {"0", "false", "off", "no", "disabled"}


def extract_official_court_delivery_urls(sms_alerts: list[dict[str, Any]]) -> list[str]:
    """Extract strictly public HTTPS .court.gov.cn electronic delivery links from 12368 SMS alerts."""
    urls: list[str] = []
    for item in sms_alerts or []:
        blob = " ".join(str(item.get(k) or "") for k in ("summary", "preview", "raw_text", "text"))
        for match in re.findall(r"https://[A-Za-z0-9.-]*court\.gov\.cn/[^\s\"'<>，。；）)]+", blob):
            clean = match.rstrip(".,;:!?)）]")
            try:
                ca.CourtOnlineAdapter.validate_official_court_delivery_url(clean)
            except Exception:
                continue
            if clean not in urls:
                urls.append(clean)
    return urls


def _apply_closed_loop_proxy_sign(
    court: Any,
    snap: dict[str, Any],
    case_store: cs.CaseStateStore,
    state: dict[str, Any],
    *,
    delivery_url: str = "",
) -> list[dict[str, Any]]:
    """Proxy-sign pending unsigned court deliveries and return mandatory closed-loop alerts."""
    sign_fn = getattr(court, "sign_and_intake_deliveries", None)
    if not callable(sign_fn) or not _auto_proxy_sign_enabled():
        return []
    deliveries = snap.get("deliveries") or []
    has_unsigned = any(
        not d.get("is_signed") and court_feeds.unsigned_status(court_feeds.sign_status(d))
        for d in deliveries
    )
    if not has_unsigned and not delivery_url:
        return []

    res = sign_fn(
        delivery_url=delivery_url,
        state_dir=case_store.base_dir,
        create_followup=True,
        followup_source="bot",
        notify_telegram=False,
        send_files_telegram=True,
    )
    seen = state.setdefault("court_service_seen", {})
    intaked = state.setdefault("court_intaked", [])
    by_id = {str(d.get("delivery_id") or ""): d for d in deliveries if d.get("delivery_id")}
    alerts: list[dict[str, Any]] = []
    for item in res.get("items") or []:
        did = str(item.get("delivery_id") or "")
        dkey = str(item.get("delivery_key") or did)
        if did in by_id and item.get("signed_on_server"):
            target_d = by_id[did]
            target_d.update(
                is_signed=True,
                sign_status="已查阅",
                delivery_status="已查阅",
                signed_at=item.get("signed_at") or target_d.get("signed_at", ""),
                signed_at_source="signed_at",
                proxy_signed_closed_loop=True,
            )
            if item.get("archived_files"):
                target_d["archived_file"] = item["archived_files"][0]
                target_d["local_file"] = item["archived_files"][0]
        if item.get("ok") and dkey:
            seen[dkey] = str(item.get("signed_at") or "signed")
            if dkey not in intaked:
                intaked.append(dkey)
        plan = item.get("plan") or {}
        watch_line = str(plan.get("watch_line") or plan.get("summary") or "").strip()
        if watch_line:
            dl = item.get("deadline")
            alerts.append(
                {
                    "tag": "法院文书",
                    "case_id": str(item.get("case_id") or ""),
                    "title": str(plan.get("doc_label") or item.get("doc_name") or "法院文书"),
                    "summary": watch_line,
                    "detail": str(plan.get("summary") or ""),
                    "review_message": watch_line if plan.get("mode") == "ask_owner" else "",
                    "service_duties": list(item.get("deadlines") or []),
                    "service_deadline": (
                        dict(dl, date=stored_dates(dl)["date"], provisional=False)
                        if isinstance(dl, dict)
                        else None
                    ),
                }
            )
    return alerts


def court_result_note(adapter, result):
    host = urllib.parse.urlsplit(adapter.portal_url).hostname
    snap, _ = court_feeds.prepare(result, read_cursor(_court_cursor()) or {}, host)
    if snap["incomplete"]:
        result.update(incomplete=snap["incomplete"], detail=court_feeds.partial_note(snap["incomplete"]))


def fetch_court_alerts(
    *,
    cursor_file: Path | None = None,
    pending_cursors: dict | None = None,
    dry_run: bool = False,
    adapter: ca.CourtOnlineAdapter | None = None,
    case_store: cs.CaseStateStore | None = None,
    notify_state: dict[str, Any] | None = None,
    auto_reauth: bool = True,
) -> tuple[list[dict[str, str]], int, str | None]:
    """Read-only poll of CourtOnline (all unclosed cases/filings/deliveries/notices) and sync active cases.

    When the ~2h server token expires and protected credentials are present, attempts a
    silent headless re-login using local auto-CAPTCHA only (zero Telegram interruption)
    before reporting expiry.
    """
    cpath = cursor_file or _court_cursor()
    prev = read_cursor(cpath)
    court = adapter or ca.CourtOnlineAdapter()
    host = urllib.parse.urlsplit(str(getattr(court, "portal_url", ""))).hostname or "zxfw.court.gov.cn"
    dl_dir = None if dry_run else (cpath.parent / "court_deliveries_cache")
    def _poll_court():
        options = {"download_signed_dir": dl_dir, "auto_relogin": False,
                   "archives": (prev or {}).get("archives", {})}
        if adapter is not None:
            params = inspect.signature(court.fetch_cases).parameters
            if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                options = {key: value for key, value in options.items() if key in params}
        return court.fetch_cases(limit=sys.maxsize, **options)

    snap, notice = _poll_channel(
        "court_online", court, _poll_court,
        (lambda: court.authenticate_with_password_and_telegram_captcha(max_attempts=2, allow_human_fallback=False))
        if auto_reauth else None,
        credentials=channel_login.can_renew("court_online"),
        prior_poll=prev is not None, state=notify_state, dry_run=dry_run,
    )
    if not snap.get("ok") and "incomplete" not in snap:
        return [], 0, court_feeds.unavailable(notify_state, host, notice, dry_run)
    snap, failed = court_feeds.prepare(snap, prev or {}, host)
    if not snap.get("ok") and not any(snap[k] for k in court_feeds.FIELDS):
        warning = court_notices(notify_state, snap, host, failed, dry_run)
        return [], 0, warning or notice
    active_count = len(snap.get("active_cases") or [c for c in snap["cases"] if not c.get("is_closed")])
    alerts = []
    if not dry_run and case_store is not None:
        snap["sync_failed"] = court_service.sync_rows(snap, case_store, sync_unclosed_court_cases_to_case_state)
        state = notify_state if notify_state is not None else {}
        try:
            alerts.extend(_apply_closed_loop_proxy_sign(court, snap, case_store, state))
        except Exception as exc:
            print(f"[deadline_watch] court proxy-sign deferred: {type(exc).__name__}: {exc}", file=sys.stderr)
        alerts.extend(court_service.intake_notifications(court, case_store, snap["deliveries"], state))
        snap["archives"] = court_service.finish_staging(snap["deliveries"], dl_dir)
    alerts.extend(ca.CourtOnlineAdapter.summarize_court_updates(snap, prev))
    warning = court_notices(notify_state, snap, host, failed, dry_run)
    if not dry_run:
        _record_cursor(cpath, court_feeds.merge_cursor(snap, prev or {}), pending_cursors)
    return alerts, active_count, "\n".join(filter(None, [notice, warning])) or None


def _substantive_reply_alert(al, row, pid, det, notice_part):
    return {
        "tag": "信访收到单位实质答复（请确认有无异议）",
        **petition_fields(row), "closure": "reply", "notice_text": det.get("notice_text") or notice_part,
        "summary": f"{row.get('target_organ') or '承办单位'}有了答复，{notice_part.rstrip('。')}。请看看有无异议，需要复查/复核的话告诉我。",
        "case_ref": str(row.get("query_code") or pid),
        "reply_date": str(det.get("reply_date") or row.get("closed_at") or ""),
        "notify_immediate": True,
    }


def _procedural_notice_alert(row, pid, det, notice_part):
    return {
        "tag": "信访假办结（仅程序性告知，后台静默跟进）",
        **petition_fields(row), "closure": "pseudo_closure", "notice_text": det.get("notice_text") or notice_part,
        "summary": f"{row.get('target_organ') or '承办单位'}把事项标为已办结，但只写了：{notice_part.rstrip('。')}。没有处理结果，我会在后台申请公开办理记录并督办。",
        "case_ref": str(row.get("query_code") or pid),
        "reply_date": str(det.get("reply_date") or row.get("closed_at") or ""),
        "notify_immediate": False,
    }


def _enrich_blank_closure_alerts(pet, snap, alerts):
    by_pid = {x.get("petition_no") or x.get("record_id"): x for x in snap["petitions"]}
    enriched = []
    for al in alerts:
        if al.get("tag") not in ("信访已办结", "信访已办结/需核查是否实质答复"):
            enriched.append(al)
            continue
        pid = al.get("petition_no") or al["summary"].split(" · ", 1)[0].strip()
        row = by_pid[pid]
        if not closures.closed(row["status"]):
            raise ValueError("Not closed")
        rid = row["record_id"]
        detail = pet.fetch_petition_detail(rid) if rid else {}
        outcome = closures.classification(detail)
        if not outcome or detail.get("record_id", rid) != rid:
            raise ValueError("Incomplete petition detail")
        row.update(closure=outcome, verified_blank=outcome == "blank", notice_text=detail.get("notice_text", ""),
                   reply_date=detail.get("reply_date") or row.get("closed_at", ""))
        if detail.get("official_email"):
            row["official_email"] = detail["official_email"]
        if outcome == "reply":
            nature = closures.reply_nature(detail, row)
            if nature == "procedural":
                # Closed with only acceptance or transfer wording: treat as a pseudo closure.
                row["closure"] = "pseudo_closure"
                enriched.append(_procedural_notice_alert(row, pid, detail, closures.reply_preview(detail)))
            else:
                alert = _substantive_reply_alert(al, row, pid, detail, closures.reply_preview(detail))
                if nature == "unclear":
                    alert["review_period"] = True
                enriched.append(alert)
        else:
            enriched.append(_blank_alert(row, detail, pid))
    return enriched


def _blank_alert(row, detail, pid):
    organ = str(row.get("target_organ") or "").strip()
    probe = organ + " ".join(step["step"] for step in detail["timeline"])
    judicial = any(k in probe for k in ("法院", "检察院", "政法委", "仲裁", "律协", "律师协会"))
    return {
        **petition_fields(row), "closure": "blank", "record_id": row["record_id"], "ok": True, "blank_closure": True,
        "timeline": detail["timeline"], "notice_text": "", "reply_attachments": [],
        "tag": "信访承办单位空白办结（后台静默归档）",
        "summary": f"{organ or '承办单位'}已办结这件信访，详情里没看到书面答复或附件。",
        "case_ref": str(row.get("query_code") or pid), "organ": organ,
        "closed_at": str(row.get("closed_at") or ""),
        "official_email": str(detail.get("official_email") or row.get("official_email") or "").strip(),
        "is_judicial_litigation": judicial, "notify_immediate": False,
    }


def _petition_poll(pet, prev, within_days, state):
    snap = pet.fetch_petitions(limit=sys.maxsize, within_days=within_days)
    if not snap.get("ok"):
        return snap, []
    if not isinstance(snap.get("petitions"), list):
        raise ValueError("Missing petition list")
    snap = closures.prepare(snap, prev or {})
    staged = {"petitions": list((state or {}).get("petitions", []))}
    alerts = ca.PetitionAdapter.summarize_petition_updates(snap, prev, within_days=within_days, notify_state=staged)
    closures.pending_closures(snap["petitions"], prev or {}, alerts)
    enriched, snap["detail_failed"] = closures.collect_details(
        pet, snap, alerts, (state or {}).get("partial_closures", {}), _enrich_blank_closure_alerts
    )
    if state is not None:
        state.update(staged)
        state["partial_closures"] = {}
    return snap, enriched


def fetch_petition_alerts(
    *,
    region: str = "guangdong",
    within_days: int = 180,
    cursor_file: Path | None = None,
    pending_cursors: dict | None = None,
    dry_run: bool = False,
    case_store=None,
    ledger=(),
    adapter: ca.PetitionAdapter | None = None,
    notify_state: dict[str, Any] | None = None,
    auto_reauth: bool = True,
) -> tuple[list[dict[str, str]], int, str | None]:
    cpath = cursor_file or default_petition_cursor_path()
    prev = read_cursor(cpath)
    pet = adapter or ca.PetitionAdapter(region=region)
    staged = {k: (notify_state or {}).get(k) for k in ("petitions", "partial_closures") if k in (notify_state or {})}
    def poll():
        with closures.scan_session(pet, prev, case_store, ledger):
            snap, alerts = _petition_poll(pet, prev, within_days, None if dry_run else staged)
            return dict(snap, alerts=alerts, _staged=staged)

    snap, notice = _poll_channel(
        "petition", pet, poll,
        (lambda: pet.authenticate_with_sms_or_telegram_captcha(allow_human_fallback=False)) if auto_reauth else None,
        credentials=channel_login.can_renew("petition_guangdong"),
        prior_poll=prev is not None, state=notify_state, dry_run=dry_run,
    )
    if not snap.get("ok"):
        return snap.get("alerts", []), 0, notice
    closures.commit(snap.pop("_staged"), notify_state, dry_run)
    in_window_count = len(snap.get("petitions") or [])
    alerts = snap.pop("alerts")
    if not dry_run:
        _record_cursor(cpath, snap, pending_cursors)
    return alerts, in_window_count, notice


def fetch_12315_alerts(
    *,
    cursor_file: Path | None = None,
    pending_cursors: dict | None = None,
    dry_run: bool = False,
    adapter: ca.Consumer12315Adapter | None = None,
    notify_state: dict[str, Any] | None = None,
    auto_reauth: bool = True,
) -> tuple[list[dict[str, str]], int, str | None]:
    """Read-only poll of national 12315 complaints & reports with silent backoff re-auth."""
    cpath = cursor_file or (Path.home() / ".config/legal-advisor/12315_cursor.json")
    prev = read_cursor(cpath)
    c12315 = adapter or ca.Consumer12315Adapter()
    snap, notice = _poll_channel(
        "12315", c12315, lambda: c12315.fetch_cases(limit=sys.maxsize),
        (lambda: c12315.authenticate_with_password(allow_human_fallback=False)) if auto_reauth else None,
        credentials=channel_login.can_renew("12315"), prior_poll=bool(prev and prev.get("ok")),
        state=notify_state, dry_run=dry_run,
    )
    if not snap.get("ok"):
        return [], 0, notice
    total_count = len(snap.get("cases") or [])
    alerts = ca.Consumer12315Adapter.summarize_12315_updates(snap, prev) + progress.complaint_alerts(snap, prev)
    if not dry_run:
        _record_cursor(cpath, snap, pending_cursors)
    return alerts, total_count, None


def fetch_ysqgk_alerts(
    *,
    cursor_file: Path | None = None,
    pending_cursors: dict | None = None,
    dry_run: bool = False,
    adapter: ca.GdYsqgkAdapter | None = None,
    notify_state: dict[str, Any] | None = None,
    auto_reauth: bool = True,
    today: dt.date | None = None,
) -> tuple[list[dict[str, str]], int, str | None]:
    """Read-only poll of Guangdong government information disclosure applications & 20-working-day deadlines."""
    cpath = cursor_file or (Path.home() / ".config/legal-advisor/gd_ysqgk_cursor.json")
    prev = read_cursor(cpath)
    ysq = adapter or ca.GdYsqgkAdapter()
    snap, notice = _poll_channel(
        "gd_ysqgk",
        ysq,
        lambda: ysq.fetch_applications(limit=50),
        (lambda: ysq.authenticate_with_sms_code(allow_human_fallback=False)) if auto_reauth else None,
        credentials=channel_login.can_renew("gd_ysqgk"),
        prior_poll=bool(prev and prev.get("ok")),
        state=notify_state,
        dry_run=dry_run,
    )
    if not snap.get("ok"):
        return [], 0, notice
    total_count = len(snap.get("applications") or [])
    alerts = ca.GdYsqgkAdapter.summarize_application_updates(snap, prev, today=today)
    if not dry_run:
        _record_cursor(cpath, snap, pending_cursors)
    return alerts, total_count, None


def keep_webmail_ready(wm_adapter, state) -> None:
    """Keep Webmail ready independently of IMAP backoff."""
    key = "womail_webmail"
    ok = False
    try:
        probed = channel_login.probe_session(wm_adapter._check_webmail_session)
        if probed.get("status") == "SITE_DOWN" or probed.get("reason") == "site_down":
            return
        ok = probed.get("status") == "AUTH_OK"
        if not ok:
            if not _should_attempt_auto_reauth(key, state):
                return
            ok = wm_adapter.authenticate_with_password(allow_human_fallback=False).get("status") == "AUTH_OK"
    except Exception as exc:
        print(f"[deadline_watch] womail webmail silent reauth error (continuing): {exc}", file=sys.stderr, flush=True)
    _record_auto_reauth_result(key, succeeded=ok, notify_state=state)


@channel_login.operation
def fetch_womail_alerts(state, *, dry_run=False, adapter=None):
    mail = adapter or ca.WoMailAdapter()
    def poll():
        from mail_cursor import WATCH_REPLIES
        token = WATCH_REPLIES.set(True)
        try:
            result = mail.check_inbox_updates(cursor=state.get("mail_cursor", {}))
        finally:
            WATCH_REPLIES.reset(token)
        reason = str(result.get("reason") or "").lower()
        if (reason in {"womail_webmail_expired", "womail_webmail_not_logged_in"}
                or any(marker in reason for marker in ("authenticationfailed", "invalid credentials", "login failed"))):
            result["status"] = "AUTH_REQUIRED"
        return result

    password = channel_login.can_renew("womail")
    inbox, notice = _poll_channel(
        "womail", mail, poll, (lambda: mail.authenticate_with_password(allow_human_fallback=False)) if password else None,
        credentials=password or (os.environ.get("WOMAIL_SMTP_USER", "").strip() and os.environ.get("WOMAIL_SMTP_AUTH_CODE", "").strip()),
        prior_poll=bool(state.get("bounces") or state.get("replies")), state=state, dry_run=dry_run,
    )
    if password and not dry_run and inbox.get("status") != "AUTH_REQUIRED":
        def refresh():
            keep_webmail_ready(mail, state)
            return state.get("reauth_backoff", {})
        state["reauth_backoff"] = trace.bounded("womail", refresh, state.get("reauth_backoff", {}))
    if not inbox.get("ok"):
        return [], [], notice
    state = {k: list(state.get(k, [])) for k in ("bounces", "replies")} if dry_run else state
    new = [filter_new_email_items(inbox.get(bucket) or [], bucket, state) for bucket in ("bounces", "replies")]
    if not dry_run and inbox.get("mail_cursor"):
        state["mail_cursor"] = inbox["mail_cursor"]
    return new[0], new[1], "\n".join(inbox.get("unreadable", [])) or notice


def default_notify_state_path() -> Path:
    return Path(
        os.environ.get("DEADLINE_NOTIFY_STATE_FILE", str(Path.home() / ".config/legal-advisor/deadline_notify_state.json"))
    ).expanduser()


def default_proactive_context_path() -> Path:
    return Path(
        os.environ.get("PROACTIVE_CONTEXT_FILE", str(Path.home() / ".config/legal-advisor/pending_proactive_context.txt"))
    ).expanduser()


def dismiss_deadline(state: dict[str, Any], keyword: str, *, date: str = "", deadline_id: str = "") -> str:
    if not date:
        return ""
    token = deadline_key({"date": date, "summary": keyword, "deadline_id": deadline_id})
    dismissed: list[str] = state.setdefault("dismissed_deadlines", [])
    if token not in dismissed:
        dismissed.append(token)
    return token


def undismissed(items, state):
    """Bind legacy case/date tokens only when one obligation can account for them."""
    aliases = {}
    structured = set()
    for item in items:
        old = f"{item['date']}|{_extract_case_identity(item['summary'])}"
        aliases.setdefault(old, []).append(deadline_key(item))
        if item.get("deadline_id"):
            structured.add(old)
    seen = state.setdefault("deadlines", {})
    migrate_seen(items, seen)
    dismissed = state.setdefault("dismissed_deadlines", [])
    for old, keys in aliases.items():
        if len(keys) == 1 and old in seen:
            seen.setdefault(keys[0], seen.pop(old))
        if old in dismissed:
            dismissed.remove(old)
            if len(keys) == 1 and old not in structured:
                dismissed.append(keys[0])
            else:
                state.setdefault("retired_wildcards", []).append(old)
    completed = owner_outcomes.completed_ledger()
    return [d for d in items if d.get("ledger_key") not in completed and not _is_deadline_dismissed(d, state)]


def _dismissal_matches(i_part, item, summary):
    if i_part.startswith("case:"):
        case_id, _, name = i_part[5:].partition("|")
        return case_id == item.get("case_id") and summary.endswith(f" · {name}")
    if i_part.startswith("ref:"):
        pattern = rf"(?<![A-Za-z0-9_./-]){re.escape(i_part[4:])}(?![A-Za-z0-9_-]|[./][A-Za-z0-9])"
        return (not item.get("case_id") and re.search(pattern, summary, re.I)
                and any(m in summary for m in _PRE_CLOSURE_PETITION_MARKERS)
                and not any(m in summary for m in _POST_CLOSURE_STATUTORY_MARKERS))
    if i_part.startswith("id:"):
        return deadline_key(item).partition("|")[2] == i_part
    return not item.get("deadline_id") and i_part == summary


def _is_deadline_dismissed(item: dict[str, Any], state: dict[str, Any]) -> bool:
    dismissed = state.get("dismissed_deadlines") or []
    if not dismissed:
        return False
    dt_s = str(item.get("date") or "").strip()
    summary = str(item.get("summary") or "")
    for raw in dismissed:
        tok = str(raw or "").strip()
        if not tok:
            continue
        d_part, _, i_part = tok.partition("|")
        if not d_part or d_part == "*" or d_part != dt_s:
            continue
        if not i_part:
            continue
        if _dismissal_matches(i_part, item, summary):
            return True
    return False


def migrate_seen(items, seen):
    """Resolve old case/date and short-summary milestones before consuming any shared alias."""
    aliases = {}
    for item in items:
        summary = item["summary"]
        names = {_extract_case_identity(summary), summary[:60]}
        for name in names:
            for date in {item["date"], item.get("due"), item.get("nominal")} - {None, ""}:
                aliases.setdefault(f"{date}|{name}", set()).add(deadline_key(item))
    for old, keys in aliases.items():
        if old in seen and old not in keys:
            stage = seen.pop(old)
            for key in keys:
                seen.setdefault(key, stage)


def filter_new_urgent_deadlines(
    deadlines: list[dict[str, Any]],
    state: dict[str, Any],
    *,
    urgent_days: int = 3,
) -> list[dict[str, Any]]:
    """Keep separate milestones for suggested action, legal expiry and hearings."""
    seen: dict[str, str] = state.setdefault("deadlines", {})
    migrate_seen(deadlines, seen)
    fresh: list[dict[str, Any]] = []
    for item in deadlines:
        if _is_deadline_dismissed(item, state) or not quiet.owner_date(item):
            continue
        stage = quiet.milestone(item, urgent_days)
        if not stage:
            continue
        date_s = str(item.get("date", ""))
        summary_s = str(item.get("summary", ""))
        norm_key = deadline_key(item)
        prev_stage = seen.get(norm_key)
        if not item.get("deadline_id"):
            prev_stage = prev_stage or seen.get(f"{date_s}|{summary_s[:60]}")
        # The earlier version stored general names for hearings it had already announced.
        if prev_stage not in (stage, {"hearing_3": "soon", "hearing_today": "today"}.get(stage, stage)):
            fresh.append(item)
        seen[norm_key] = stage
    return fresh


def _mail_seen(seen, uid, fp, key):
    if key in seen or fp in seen:
        return True
    prefix = f"uid:{uid.split(':')[0]}:" if uid else ""
    return any(s.endswith("|" + fp) and (not prefix or not s.startswith(prefix)) for s in seen)


def filter_new_email_items(
    items: list[dict[str, str]],
    bucket: str,
    state: dict[str, Any],
) -> list[dict[str, str]]:
    """Deduplicate WoMail bounces and official replies so old notices never repeat."""
    seen_list: list[str] = state.setdefault(bucket, [])
    seen_set = set(seen_list)
    fresh: list[dict[str, str]] = []
    for it in items:
        fp = f"{it.get('from', '')}|{it.get('subject', '')}|{it.get('date', '')}"
        uid = it.get("mail_uid")
        key = f"uid:{uid}|{fp}" if uid else fp
        if uid and fp in seen_set:
            seen_list[seen_list.index(fp)] = key
            seen_set.remove(fp)
            seen_set.add(key)
            continue
        if _mail_seen(seen_set, uid, fp, key):
            continue
        seen_set.add(key)
        seen_list.append(key)
        fresh.append(it)
    return fresh


def filter_strong_travel_leads(raw_issues: list[dict[str, Any]], state: dict[str, Any]) -> list[dict[str, str]]:
    """Keep only new genuine compliance leads from external compliance-leads repo (excludes ops/watchdog noise)."""
    seen_list: list[str] = state.setdefault("leads", [])
    seen_set = set(seen_list)
    fresh: list[dict[str, str]] = []
    for item in raw_issues:
        if not isinstance(item, dict):
            continue
        num = str(item.get("number") or "")
        title = str(item.get("title") or "").strip()
        labels = [
            str(lb.get("name") if isinstance(lb, dict) else lb).lower()
            for lb in (item.get("labels") or [])
        ]
        if any(k in labels for k in ("ops-alert", "compliance-watchdog", "ops", "watchdog")) or "运维告警" in title:
            continue
        if not num or num in seen_set:
            continue
        seen_set.add(num)
        seen_list.append(num)
        fresh.append({"number": num, "title": title[:90], "url": str(item.get("url") or "")})
    return fresh


def enqueue_non_tier1_followup(
    *,
    region: str,
    target_organ: str,
    summary: str,
    payload: dict[str, Any],
    priority: int = 50,
    queue_path: Path | None = None,
) -> dict[str, Any]:
    """Enqueue an eligible non-Tier-1 follow-up into the 20:30 evening petition queue."""
    import autonomy_policy as autopol
    import petition_queue as pq

    probe = f"{target_organ} {summary} {payload.get('body') or ''} {payload.get('subject') or ''}"
    for kw in autopol.TIER1_FORBIDDEN_KEYWORDS:
        if kw in probe:
            return {"ok": False, "blocked": True, "reason": f"命中一档关键词「{kw}」，禁止自动入队"}
    item = pq.enqueue_petition(
        region=region,
        target_organ=target_organ,
        summary=summary,
        payload={**payload, "action_class": "evening_petition_dispatch"},
        priority=priority,
        queue_path=queue_path,
    )
    return {"ok": True, "blocked": False, "item": item}


def run_plan_a_silent_autonomy(
    petition_alerts: list[dict[str, Any]],
    notify_state: dict[str, Any],
    *,
    dry_run: bool = False,
    store: Any = None,
    adapter_factory: Any = None,
    policy_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Classify only. A new event by itself never authorizes a filing."""
    if not dry_run:
        list(closures.worth_chasing(petition_alerts))
    return []


def run_daily_autonomous_planner(deadlines, notify_state, *, dry_run=False, queue_path=None,
                                 policy_path=None, alerts=(), replies=(), today=None, **inputs):
    """Capture matter evidence independently of the filtered owner reminder list."""
    import matter_autonomy
    if not dry_run:
        matter_autonomy.observe(alerts, replies, today or dt.datetime.now(TZ).date(), queue_path=queue_path, **inputs)
    return dict(ok=True, enqueued=False, reason="observation_only")


def fetch_travel_lead_alerts(state: dict[str, Any]) -> list[dict[str, str]] | None:
    """Read-only poll of external compliance-leads repo open strong leads (local JSON first, then GitHub App token)."""
    import gh_auth_cli as ghc

    local_res = ghc.load_local_leads(limit=15)
    if local_res is not None:
        raw, _ = local_res
        return filter_strong_travel_leads(raw, state)
    repo = os.environ.get("TRAVEL_LEADS_REPO", "").strip()
    try:
        proc = ghc.run_gh_command(
            ["issue", "list", "--repo", repo, "--state", "open", "--limit", "15", "--json", "number,title,url,labels"],
            timeout=15,
        )
        raw = json.loads(proc.stdout) if proc.returncode == 0 else None
        return filter_strong_travel_leads(raw, state) if isinstance(raw, list) else None
    except Exception:
        return None


def _is_travel_leads_configured() -> bool:
    import gh_auth_cli as ghc

    if ghc.resolve_local_leads_file() is not None:
        return True
    role = (os.environ.get("GH_TOKEN_HELPER_ROLE") or "builder").strip()
    if ghc.has_token_helper_configured(role):
        return True
    return bool(os.environ.get("GH_TOKEN", "").strip() or os.environ.get("GITHUB_TOKEN", "").strip())


def _leads(state, dry):
    def read():
        alerts = fetch_travel_lead_alerts(state)
        if alerts is None:
            raise ValueError("Unavailable leads")
        return alerts, state["leads"]
    result = trace.bounded("leads", read, None)
    configured = bool(result) or _is_travel_leads_configured()
    if not configured and state is not None and not dry:
        (state.get("poll_failures") or {}).pop("leads", None)
    _poll_result("leads", "ok" if result else "error", state, configured=configured, dry_run=dry)
    if result and not dry:
        state["leads"] = result[1]
    return result[0] if result else []


def build_notification(
    *,
    deadlines: list[dict[str, Any]],
    bounces: list[dict[str, str]],
    replies: list[dict[str, str]],
    sms_alerts: list[dict[str, str]] | None = None,
    court_alerts: list[dict[str, str]] | None = None,
    petition_alerts: list[dict[str, str]] | None = None,
    consumer12315_alerts: list[dict[str, str]] | None = None,
    ysqgk_alerts: list[dict[str, str]] | None = None,
    lead_alerts: list[dict[str, str]] | None = None,
    channel_notices: list[str] | None = None,
    session_notices: list[str] | None = None,
    triage_entries: list[dict] | None = None,
    active_summary: str = "",
    weekly: bool,
    urgent_days: int = 3,
    weekly_horizon_days: int = 14,
    state=None,
) -> str | None:
    horizon = weekly_horizon_days if weekly else urgent_days
    lines = quiet.duty_lines(row for row in deadlines if progress.show_deadline(row, horizon))
    events = []
    for kind, rows in (("court", court_alerts), ("sms", sms_alerts), ("bounce", bounces), ("mail", replies),
                       ("petition", petition_alerts), ("consumer", consumer12315_alerts), ("ysqgk", ysqgk_alerts)):
        events.extend(quiet.collect(kind, rows, state))
    return quiet.assemble(lines, events, triage_entries, state if state is not None else {})


_BTN_LEADING_COURT_RE = re.compile(
    r"^[\u4e00-\u9fff]{2,20}(?:高级|中级|基层|铁路运输|互联网|知识产权|海事|金融)?人民法院[\s·\-—:：]+"
)
_BTN_LEADING_TRACK_RE = re.compile(
    r"^(?:民事诉讼|行政诉讼|刑事诉讼|民事执行|行政复议|信访监督|政府信息公开)\s*[·\-—:：]\s*"
)


def _format_triage_button_title(raw_title: str, limit: int = 24) -> str:
    """Keep the distinguishing matter/docket core instead of spending the button budget on a long court name."""
    text = re.sub(r"\s+", " ", str(raw_title or "")).strip()
    if not text:
        return ""
    for pattern in (_BTN_LEADING_TRACK_RE, _BTN_LEADING_COURT_RE):
        cand = pattern.sub("", text).strip(" ·-—:：")
        if len(cand) >= 6:
            text = cand
    trimmed_tail = re.sub(r"(?:一案)?(?:[（(](?:网上立案|在线立案)[）)])?$", "", text).strip(" ·-—:：")
    if len(trimmed_tail) >= 6:
        text = trimmed_tail
    return _smart_trim(text, limit)


def build_triage_inline_keyboard(triage_sent: list[dict[str, Any]], case_store: cs.CaseStateStore | None) -> dict[str, Any] | None:
    """Build 1-tap Telegram buttons to assign an active suggested case or ignore a single unmatched triage item."""
    if len(triage_sent) != 1:
        return None
    entry = triage_sent[0]
    prefix = str(entry.get("event_key") or "").strip()[:8]
    if len(prefix) < 6:
        return None
    rows: list[list[dict[str, str]]] = []
    suggested_cid = str(entry.get("suggested_case_id") or "").strip()
    if suggested_cid and case_store is not None:
        cb_assign = f"triage:assign:{prefix}:{suggested_cid}"
        if len(cb_assign.encode("utf-8")) <= 64:
            try:
                cand = case_store.get(suggested_cid)
                if str(cand.get("stage") or "").lower() != "closed":
                    title = _format_triage_button_title(str(cand.get("title") or suggested_cid), 24)
                    rows.append([{"text": f"📁 归入：{title}", "callback_data": cb_assign}])
            except Exception:
                pass
    rows.append([{"text": "🙈 不用管这条", "callback_data": f"triage:drop:{prefix}"}])
    return {"inline_keyboard": rows}


def polish_notification_with_agy(raw, *, deadlines, details=None, unsure=None):
    """The deployment trial of the installed version replaces this name to stay offline. Keep it."""
    text = notice_voice.say(raw, quiet.duty_lines(deadlines), details, notice_voice.memory(), min(40, trace.remaining() - 8), unsure=unsure)
    return text, dict(used_ai=text != raw)


def send_telegram(
    token: str,
    chat_id: str,
    text: str,
    dry_run: bool,
    *,
    disable_notification: bool = False,
    reply_markup: dict[str, Any] | None = None,
) -> bool:
    if dry_run:
        print(f"[DEADLINE_WATCH DRY-RUN]\n{text}")
        return True
    if not token or not chat_id:
        return False
    tg.tg_send_text(
        token,
        chat_id,
        text,
        disable_notification=disable_notification, parse_mode=None,
        reply_markup=reply_markup,
    )
    return True


def _parse_args():
    ap = argparse.ArgumentParser(description="Silent-when-calm legal deadline, WoMail & legal SMS watcher")
    ap.add_argument("--ledger", default=str(default_ledger_path()))
    ap.add_argument("--case-state-dir", default="", help="Optional case-state directory (default ~/LegalCases/案件状态)")
    ap.add_argument("--urgent-days", type=int, default=3)
    ap.add_argument("--weekly", action="store_true", help="Force weekly 30-second brief")
    ap.add_argument("--check-womail", action="store_true", help="Also run read-only WoMail IMAP bounce/reply check")
    ap.add_argument("--check-sms", action="store_true", help="Also scan protected PushPlus SMS inbox for legal/Tianyi notices")
    ap.add_argument("--check-court", action="store_true", help="Also poll CourtOnline (我的立案/我的案件/文书送达) for changes")
    ap.add_argument("--check-petition", action="store_true", help="Also poll Guangdong Online Petition for status updates")
    ap.add_argument("--check-12315", action="store_true", help="Also poll national 12315 complaints & reports for status updates")
    ap.add_argument("--check-ysqgk", action="store_true", help="Also poll Guangdong Government Info Disclosure (ysqgk.gd.gov.cn)")
    ap.add_argument("--check-leads", action="store_true", help="Also check external compliance-leads repo for new genuine strong leads")
    ap.add_argument("--keepalive-only", action="store_true", help="Silently refresh sliding sessions with zero Telegram notifications")
    ap.add_argument("--dismiss", default="", help="Silence a single unambiguous reminder")
    ap.add_argument("--dismiss-date", default="", help="Optional YYYY-MM-DD date scope for --dismiss")
    ap.add_argument("--force", action="store_true", help="Bypass quiet-hours suppression (22:00-08:29)")
    ap.add_argument("--no-ai-polish", action="store_true", help="Disable agy AI polishing and emit deterministic template")
    ap.add_argument("--dry-run", action="store_true")
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--triage-list", action="store_true")
    group.add_argument("--triage-assign", metavar="KEY_PREFIX")
    group.add_argument("--triage-drop", metavar="KEY_PREFIX")
    ap.add_argument("--case-id")
    ap.add_argument("--diagnose", action="store_true")
    args = ap.parse_args()
    if (args.triage_assign is not None) != bool(args.case_id):
        ap.error("--triage-assign requires --case-id")
    return args


def _dismiss_selected(args, today, path):
    state = load_notify_state(path, dry_run=args.dry_run)
    store = cs.CaseStateStore(Path(args.case_state_dir).expanduser() if args.case_state_dir else None)
    ledger = Path(args.ledger).expanduser()
    rows = parse_ledger_deadlines(files.read_text(ledger), today) if files.is_file(ledger) else []
    items = merge_and_dedupe_deadlines(rows, store.open_deadlines(today), store.closed_deadlines())
    chosen = select_deadline(undismissed(items, state),
                             args.dismiss.strip(), args.dismiss_date.strip())
    if not chosen:
        print(json.dumps({"ok": False, "detail": "你想停掉哪件事的提醒？请告诉我案名和要办的事。"}, ensure_ascii=False))
        return 1
    token = dismiss_deadline(state, chosen["summary"], date=chosen["date"], deadline_id=chosen.get("deadline_id"))
    if not args.dry_run:
        save_notify_state(path, state)
    print(json.dumps({"ok": True, "event": "deadline_dismissed", "token": token}, ensure_ascii=False))
    return 0


def _keepalive(args, notify_state_path):
    notify_state = load_notify_state(notify_state_path, dry_run=args.dry_run)
    res_ka: dict[str, Any] = {"ok": True, "event": "keepalive_silent", "channels": {}}
    for ch_name, fn in (
        ("court_online", lambda: fetch_court_alerts(dry_run=True, notify_state=notify_state, auto_reauth=True)),
        ("petition", lambda: fetch_petition_alerts(dry_run=True, notify_state=notify_state, auto_reauth=True)),
    ):
        try:
            _al, cnt, _nt = fn()
            res_ka["channels"][ch_name] = {
                "active": notify_state.get("_poll_ok", {}).get(ch_name, False),
                "count": cnt,
            }
        except Exception as exc:
            res_ka["channels"][ch_name] = {"active": False, "error": str(exc)[:120]}
    if not args.dry_run:
        save_notify_state(notify_state_path, notify_state)
    print(json.dumps(res_ka, ensure_ascii=False))
    return 0


def _wake_case_followups(
    event_bus_summary: dict[str, Any] | None,
    court_alerts: list[dict[str, Any]] | None = None,
    *,
    dry_run: bool = False,
) -> list[int]:
    if dry_run:
        return []
    affected: set[str] = set()
    if isinstance(event_bus_summary, dict):
        affected.update(str(c).strip() for c in (event_bus_summary.get("affected_case_ids") or ()) if str(c or "").strip())
    for alert in court_alerts or ():
        if isinstance(alert, dict) and alert.get("case_id"):
            affected.add(str(alert["case_id"]).strip())
    if not affected:
        return []
    import followup_store
    return followup_store.wake_for_cases(affected, reason="巡检发现关联案件新动态，提前核查")


def main() -> int:
    maybe_delegate("deadline_watch")
    args = _parse_args()
    if args.diagnose:
        return trace.show("watch")
    notify_state_path = default_notify_state_path()
    with file_lock(notify_state_path.with_suffix(".watch")), trace.scan(dry=args.dry_run, keepalive=args.keepalive_only):
        if args.triage_list or args.triage_assign is not None or args.triage_drop is not None:
            return resolve_triage_command(args, notify_state_path)
        os.environ.setdefault("ADVISOR_AUTONOMOUS_MODE", "1")

        now = dt.datetime.now(TZ)
        today = now.date()
        if args.dismiss.strip():
            return _dismiss_selected(args, today, notify_state_path)
        if args.keepalive_only:
            return _keepalive(args, notify_state_path)
        weekly_enabled = os.environ.get("WEEKLY_REPORT_ENABLED", "off").strip().lower() in {"1", "true", "on", "yes"}
        is_weekly = args.weekly or (weekly_enabled and today.weekday() == 6 and now.hour == 10)
        if not args.dry_run and not args.force and not is_weekly:
            if now.hour >= 22 or now.hour < 8 or (now.hour == 8 and now.minute < 30):
                print(json.dumps({"ok": True, "event": "quiet_hours_silent", "hour": now.hour}, ensure_ascii=False))
                return 0

        notify_state = load_notify_state(notify_state_path, dry_run=args.dry_run)
        pending_cursors = {}
        def checkpoint():
            if not args.dry_run:
                save_notify_state(notify_state_path, notify_state)
                for path, snapshot in pending_cursors.items():
                    _record_cursor(path, snapshot, None)

        ledger_path = Path(args.ledger).expanduser()
        ledger = files.read_text(ledger_path, errors="ignore") if files.is_file(ledger_path) else ""
        all_deadlines = parse_ledger_deadlines(ledger, today)

        channel_notices: list[str] = []
        session_notices: list[str] = []
        if notify_state.get("notify_state_recovered"):
            session_notices.append("上次的通知记录没能读取，这次已按初始设置核对期限。")
        try:
            case_store = cs.CaseStateStore(Path(args.case_state_dir).expanduser() if args.case_state_dir else None)
        except Exception:
            case_store = None
            session_notices.append("案件库没能打开，这次无法核对案卷里的期限和动态。")
        # These source deduplication lists must replay alongside the poll cursors if ingestion fails.
        prior_poll_keys = {key: list(notify_state[key]) for key in ("petitions", "bounces", "replies")}
        prior_poll_keys["mail_cursor"] = notify_state.get("mail_cursor", {})
        prior_poll_keys["partial_closures"] = notify_state.get("partial_closures", {})
        def petition_read():
            return fetch_petition_alerts(pending_cursors=pending_cursors, within_days=180, case_store=case_store,
                                         ledger=all_deadlines, dry_run=args.dry_run, notify_state=notify_state)

        def court_read():
            return fetch_court_alerts(pending_cursors=pending_cursors, dry_run=args.dry_run,
                                      case_store=case_store, notify_state=notify_state)

        resume = args.check_petition and notify_state.get("renew_first") == "petition"
        resumed = petition_read() if resume else None
        court_alerts, active_court_count, c_notice = court_read() if args.check_court else ([], 0, None)
        sms_alerts = fetch_legal_sms_alerts(
            dry_run=args.dry_run, pending_cursors=pending_cursors, notices=channel_notices, notify_state=notify_state
        ) if args.check_sms else []
        if not args.check_court and has_court_delivery_sms(sms_alerts):
            court_alerts, active_court_count, c_notice = court_read()
        if not args.dry_run and case_store is not None and not court_alerts and sms_alerts:
            for sms_durl in extract_official_court_delivery_urls(sms_alerts):
                try:
                    court_alerts.extend(
                        _apply_closed_loop_proxy_sign(
                            ca.CourtOnlineAdapter(),
                            {"deliveries": []},
                            case_store,
                            notify_state,
                            delivery_url=sms_durl,
                        )
                    )
                except Exception as exc:
                    print(f"[deadline_watch] 12368 SMS link sign deferred: {type(exc).__name__}", file=sys.stderr)
        if c_notice:
            channel_notices.append(c_notice)

        bounces: list[dict[str, str]] = []
        replies: list[dict[str, str]] = []
        if args.check_womail:
            bounces, replies, notice = fetch_womail_alerts(notify_state, dry_run=args.dry_run)
            if notice:
                channel_notices.append(notice)
            if not args.dry_run and (bounces or replies):
                try:
                    import autonomous_reply_handler as arh

                    arh.enqueue_autonomous_mail_tasks(
                        bounces,
                        replies,
                        case_store=case_store,
                        ledger_text=ledger,
                    )
                except Exception as exc:
                    print(f"[deadline_watch] autonomous mail handler deferred: {exc}", file=sys.stderr)

        petition_alerts: list[dict[str, Any]] = []
        petition_immediate = [dict(summary=note, notify_immediate=True) for note in notify_state.get("pending_owner_notes", [])]
        petition_6m_count = 0
        if args.check_petition:
            petition_alerts, petition_6m_count, p_notice = resumed or petition_read()
            if p_notice:
                channel_notices.append(p_notice)
            if petition_alerts:
                run_plan_a_silent_autonomy(petition_alerts, notify_state, dry_run=args.dry_run)
                digest = notify_state.setdefault("petition_weekly_digest", [])
                seen_d = {(x.get("tag"), x.get("summary")) for x in digest if isinstance(x, dict)}
                for pa in petition_alerts:
                    if pa.get("auto_handled"):
                        continue
                    if progress.immediate(pa):
                        petition_immediate.append(pa)
                        continue
                    key = (pa.get("tag"), pa.get("summary"))
                    if key not in seen_d:
                        digest.append(pa)
                        seen_d.add(key)

        petition_for_msg = (
            (petition_immediate + list(notify_state.get("petition_weekly_digest") or []))
            if is_weekly
            else petition_immediate
        )

        consumer12315_alerts: list[dict[str, str]] = []
        if args.check_12315:
            consumer12315_alerts, _, notice = fetch_12315_alerts(
                pending_cursors=pending_cursors,
                dry_run=args.dry_run,
                notify_state=notify_state,
            )
            if notice:
                session_notices.append(notice)

        ysqgk_alerts: list[dict[str, Any]] = []
        if args.check_ysqgk:
            ysqgk_alerts, _, y_notice = fetch_ysqgk_alerts(
                pending_cursors=pending_cursors,
                dry_run=args.dry_run,
                notify_state=notify_state,
                today=today,
            )
            if y_notice:
                session_notices.append(y_notice)

        lead_alerts: list[dict[str, str]] = []
        if args.check_leads:
            lead_alerts = _leads(notify_state, args.dry_run)

        # Event-driven auto-progression: ingest WoMail/petition/12315/ysqgk/SMS signals into CaseStateStore
        event_bus_summary = None
        if case_store is not None:
            try:
                event_bus_summary = ceb.ingest_watch_events(
                    case_store,
                    replies=replies,
                    bounces=bounces,
                    petition_alerts=petition_alerts,
                    consumer12315_alerts=consumer12315_alerts,
                    ysqgk_alerts=ysqgk_alerts,
                    sms_alerts=sms_alerts,
                    today=today,
                    notify_state=notify_state,
                    dry_run=args.dry_run,
                )
            except Exception:
                session_notices.append("这次没能处理案件动态，下次巡检会再试。")
        petition_snapshot = pending_cursors.get(default_petition_cursor_path())
        if event_bus_summary is None:
            event_bus_summary = recover_ingestion(notify_state, prior_poll_keys, pending_cursors, today)
        elif event_bus_summary["retry_count"]:
            print(f"[deadline_watch] {event_bus_summary['retry_count']} case events pending retry", file=sys.stderr)
        session_notices.extend(case_scan_notices(event_bus_summary, notify_state))
        if not args.dry_run and (
            event_bus_summary.get("ingested_count")
            or event_bus_summary.get("deadlines_added")
            or event_bus_summary.get("deadlines_closed")
            or event_bus_summary.get("actions_added")
        ):
            advisor_ws = Path(os.environ.get("ADVISOR_WORKSPACE", str(Path.home() / "legal-advisor"))).expanduser()
            if advisor_ws.is_dir():
                try:
                    case_store.write_digest(advisor_ws / "ACTIVE_CASES_DIGEST.md", today=today)
                except Exception as exc:
                    print(f"[deadline_watch] digest write failed (continuing): {exc}", file=sys.stderr, flush=True)

        questions = []
        if not args.dry_run:
            try:
                questions = owner_outcomes.scan(case_store, ledger, notify_state, today, pending_cursors, replies,
                                                petition_alerts + consumer12315_alerts + ysqgk_alerts)
            except Exception:
                print("[deadline_watch] check schedule deferred", file=sys.stderr)
        if case_store is not None:
            try:
                court_alerts.extend(court_service.scheduled_notices(case_store, notify_state, today, args.dry_run))
                all_deadlines = merge_and_dedupe_deadlines(
                    all_deadlines, case_store.open_deadlines(today),
                    closed_items=case_store.closed_deadlines(),
                )
            except Exception:
                pass
        try:
            _wake_case_followups(event_bus_summary, court_alerts, dry_run=args.dry_run)
        except Exception as exc:
            print(f"[deadline_watch] followup wake deferred: {exc}", file=sys.stderr)
        all_deadlines = suppress_closed_petition_deadlines(
            all_deadlines, case_store=case_store, petition_snapshot=petition_snapshot
        )
        all_deadlines = [r for r in undismissed(all_deadlines, notify_state) if quiet.owner_date(r)]
        prior_seen = dict(notify_state["deadlines"])
        fresh = filter_new_urgent_deadlines(all_deadlines, notify_state, urgent_days=14 if is_weekly else args.urgent_days)
        deadlines_for_msg, deferred = rollout_limit.partition(fresh, today)
        for row in deferred:
            key = deadline_key(row)
            if key in prior_seen:
                notify_state["deadlines"][key] = prior_seen[key]
            else:
                notify_state["deadlines"].pop(key, None)

        try:
            run_daily_autonomous_planner(all_deadlines, notify_state, dry_run=args.dry_run, today=today,
                                         alerts=petition_alerts, replies=replies, cases=case_store,
                                         ledger=ledger, snapshot=petition_snapshot)
        except Exception:
            print("[deadline_watch] matter assessment deferred", file=sys.stderr)

        triage_due = owner_outcomes.unresolved(event_bus_summary["triage_due"], notify_state)
        bounces_for_msg = [b for b in bounces if not b.get("auto_handled")]
        raw_msg = build_notification(
            triage_entries=triage_due,
            deadlines=deadlines_for_msg,
            bounces=bounces_for_msg,
            replies=progress.display_alerts(replies, notify_state, "womail"),
            sms_alerts=progress.display_alerts(sms_alerts, notify_state, "sms"),
            court_alerts=court_alerts,
            petition_alerts=progress.display_alerts(petition_for_msg, notify_state, "petition"),
            consumer12315_alerts=progress.display_alerts(consumer12315_alerts, notify_state, "12315"),
            ysqgk_alerts=progress.display_alerts(ysqgk_alerts, notify_state, "gd_ysqgk"),
            lead_alerts=lead_alerts,
            session_notices=session_notices,
            channel_notices=channel_notices,
            state=notify_state,
            weekly=is_weekly,
            urgent_days=args.urgent_days,
        )
        raw_msg, petition_queue_login_kb = quiet.finish(raw_msg, notify_state, questions, today)
        triage_due = notify_state.get("_triage_sent", [])
        if triage_due and not petition_queue_login_kb:
            petition_queue_login_kb = build_triage_inline_keyboard(triage_due, case_store)
        unsure = quiet.leave_to_model(notify_state, court=court_alerts, sms=sms_alerts, petition=petition_alerts, consumer=consumer12315_alerts, ysqgk=ysqgk_alerts)
        msg = raw_msg
        if notice_voice.allowed(args):
            msg, _ = polish_notification_with_agy(raw_msg, deadlines=deadlines_for_msg,
                                                  details=notify_state.pop("_details", {}), unsure=unsure)
        raw_msg = raw_msg or msg
        if not raw_msg:
            checkpoint()
            print(json.dumps({"ok": True, "event": "silent_no_alerts", "deadlines_scanned": len(all_deadlines)}, ensure_ascii=False))
            return 0

        save_matching_attempts(notify_state_path, notify_state, args.dry_run)
        import chat_activity
        from functools import partial
        has_primary_urgent = bool(deadlines_for_msg or bounces or replies or sms_alerts or court_alerts or petition_for_msg)
        deliver = partial(send_telegram,
            os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(), os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
            dry_run=args.dry_run, disable_notification=is_weekly or not has_primary_urgent)
        sent = not msg or chat_activity.watch_delivery(deliver, msg, raw_msg, deadlines_for_msg, today, petition_queue_login_kb, args.dry_run)
        if sent and not args.dry_run:
            if is_weekly:
                notify_state["petition_weekly_digest"] = []
            ceb.acknowledge_triage(notify_state, triage_due, today)
            notify_state["notify_state_recovered"] = False
            notify_state["pending_owner_notes"] = []
            checkpoint()
            try:
                pctx_path = default_proactive_context_path()
                prop_block = ceb.format_proposals_for_context(event_bus_summary.get("proposals") or [])
                ctx_entry = msg if msg == raw_msg else f"{msg or '（他已经知道，没有再发）'}\n\n[原始消息]\n{raw_msg}"
                if prop_block:
                    ctx_entry = f"{ctx_entry}\n\n{prop_block}"
                if triage_due:
                    ctx_entry += (
                        "\n委托人口头指定案件或要求忽略时，先用 deadline_watch.py --triage-list 核对编号，"
                        "再用 --triage-assign <编号前缀> --case-id <案件ID> 归卷，或用 --triage-drop <编号前缀> 忽略。"
                    )
                from io_utils import append_proactive_context
                append_proactive_context(
                    pctx_path,
                    ctx_entry,
                    max_chars=3000,
                    max_age_seconds=64800.0,
                    dedupe_key=ctx_entry,
                )
            except OSError:
                pass
        print(
            json.dumps(
                {
                    "ok": sent,
                    "event": "weekly_brief" if is_weekly else "urgent_alert",
                    "deadlines": len(deadlines_for_msg),
                    "bounces": len(bounces),
                    "replies": len(replies),
                    "sms_alerts": len(sms_alerts),
                    "court_alerts": len(court_alerts),
                    "petition_alerts": len(petition_alerts),
                    "lead_alerts": len(lead_alerts),
                    "ai_polished": msg != raw_msg,
                },
                ensure_ascii=False,
            )
        )
        return 0 if sent else 1


if __name__ == "__main__":
    sys.exit(main())
