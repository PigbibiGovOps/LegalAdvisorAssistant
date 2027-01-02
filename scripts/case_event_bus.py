#!/usr/bin/env python3
"""Event-driven case progression bus: CaseEvent -> CaseStateStore -> ActionProposal.

Unifies external watch signals (WoMail official replies/bounces, Guangdong online
petitions, 12315 progress updates, and legal SMS) into deduplicated structured
CaseStateStore events, deterministic statutory deadlines (via legal_deadlines.py),
next_actions, and actionable proposals for the advisor bridge.
"""
from __future__ import annotations

import datetime as dt
import email.utils
import hashlib
import re
from typing import Any

from petition_closures import owner_summary, verified_blank
import case_state as cs
import legal_deadlines as ld
import watch_matching
import submission_index
import watch_progress as progress
from law_source import number
from case_event_matching import _QUERY_CODE_RE, match_case as _match_case

# Require explicit prospective deadline suffix and reject elapsed-duration phrases
_DEADLINE_HINT_RE = re.compile(r"(?<!\d)(\d{1,3}|[一二三四五六七八九十百零两]{1,6})\s*个?(工作日|自然日|日|天|月|年)内([^\s，。；,;、]{0,12})")
_ELAPSED_DURATION_RE = re.compile(r"(?:已|超过|满|逾)\s*\d{1,3}\s*个?(?:工作日|自然日|日|天)")
TRIAGE_LIMIT = 300
_PETITION_POST_CLOSURE_DL_MARKERS = (
    "复查",
    "复核申请",
    "信访复核",
    "行政复议",
    "行政诉讼",
    "起诉",
    "上诉",
    "再审",
    "补发",
    "督办",
    "空白办结",
)
_PETITION_PRE_CLOSURE_DL_MARKERS = (
    "在办",
    "受理跟进",
    "待受理",
    "待办结",
    "建议复核",
    "跟进复核",
    "答复期限",
    "办理期限",
    "已提交",
)


def _parse_event_date(raw: str) -> dt.date | None:
    from zoneinfo import ZoneInfo
    text = str(raw or "").strip()
    try:
        stamp = dt.datetime.fromisoformat(re.sub(r"^(\d{4})[./](\d\d)[./]", r"\1-\2-", text))
    except ValueError:
        try:
            stamp = email.utils.parsedate_to_datetime(text)
        except (TypeError, ValueError, OverflowError):
            return None
    return (stamp.astimezone(ZoneInfo("Asia/Shanghai")) if stamp.tzinfo else stamp).date()


def _event_fingerprint(source: str, event_type: str, key_text: str) -> str:
    raw = f"{source}|{event_type}|{re.sub(r'\\s+', ' ', key_text).strip()[:160]}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _clause(match):
    return re.split(r"[，。；,;！!？?\n]", match.string[:match.start()])[-1]


def _period_context(match, context):
    # Only a unique matching clause can supply a subject or a missing unit.
    clause, unit = _clause(match), match[2]
    relevant = [m for m in _DEADLINE_HINT_RE.finditer(context)
                if number(m[1]) == number(match[1]) and (m[3].startswith(match[3]) or match[3].startswith(m[3]))]
    if len(relevant) == 1:
        other = relevant[0]
        if not clause.strip("请在于应须"):
            clause = _clause(other)
        if unit in ("天", "日") and other[2] in ("自然日", "工作日"):
            unit = other[2]
    actors = re.findall(r"(?<![向给致])(?:您|你|申请人|当事人|我局|本机关|该单位|复议机关)", clause)
    organ = actors and all(actor in ("我局", "本机关", "该单位", "复议机关") for actor in actors)
    span_txt = clause + (match[3] or "")
    ctx_txt = f"{context} {match.string} {span_txt}"
    judicial_rev = bool(
        re.search(r"法院|本院|(?:民事|执行|行政|保全)裁定|执行异议|罚款决定|拘留决定", ctx_txt)
        and not re.search(r"行政复议|复议机关", span_txt)
    )
    review = unit in ("日", "天") and ("复议" in span_txt and not judicial_rev)
    return unit, "organ" if organ else "owner", review


def extract_deadline_from_hint(
    hint_text: str,
    *,
    start_date: dt.date | None,
    context: str = "",
) -> dict[str, str] | None:
    """Parse an explicit prospective statutory deadline hint (e.g. '15日内上诉', '7个工作日内补正')."""
    text = str(hint_text or "").strip()
    if not text or start_date is None:
        return None
    if _ELAPSED_DURATION_RE.search(text) and not _DEADLINE_HINT_RE.search(text):
        return None
    m = _DEADLINE_HINT_RE.search(text)
    if not m:
        return None
    prefix = text[max(0, m.start() - 4) : m.start()]
    if any(ch in prefix for ch in ("已", "满", "超", "逾")):
        return None
    days = number(m.group(1))
    if days <= 0 or days > 365:
        return None
    unit, who, review = _period_context(m, context)
    action_tail = re.sub(r"^[的之起]", "", (m.group(3) or "").strip())
    kind = {"工作日": "working", "月": "months", "年": "years"}.get(unit, "natural")
    try:
        result = ld.custom_deadline(start_date, days, kind, who=who, reconsideration=review)
    except (ld.DeadlineError, OverflowError, ValueError):
        return None
    label_action = action_tail or ("补正/办理" if kind == "working" else "救济/跟进")
    return {
        "name": f"{days}{unit}内{label_action}",
        **ld.stored_dates(result),
        "kind": result["kind"],
        "source": f"event_hint:{text[:48]}",
    }


def match_case_id(
    case_store: cs.CaseStateStore,
    *,
    case_ref: str = "",
    text_blob: str = "",
    event_key: str = "",
) -> tuple[str | None, str | None]:
    """Return the case and match basis. Shared identifiers are ambiguous."""
    return _match_case(list(case_store.iter_cases()), case_ref, text_blob, event_key)


def _sms_event(s: dict) -> dict:
    tag = str(s.get("tag") or "").strip()
    summary = str(s.get("summary") or s.get("preview") or "").strip()
    full_text = str(s.get("text") or s.get("raw_text") or summary).strip()
    case_ref = str(s.get("case_ref") or s.get("case_no") or s.get("docket") or "").strip()
    event_date = str(s.get("date") or s.get("received_at") or "").strip()
    ev_type = "court_delivery" if progress.court_sms(s) else "legal_sms"
    body_fp = hashlib.sha256(full_text.encode("utf-8")).hexdigest()[:16] if full_text else ""
    return {
        **progress.context_fields(s), "source": "sms",
        "event_type": ev_type,
        "case_ref": case_ref,
        "event_date": event_date,
        "summary": f"{tag}：{summary}" if tag and summary else (tag or summary),
        "text_blob": " ".join(filter(None, (tag, case_ref, full_text))),
        "deadline_hint": s.get("deadline_hint", ""),
        "event_key": _event_fingerprint("sms", ev_type, f"{tag}|{case_ref}|{event_date}|{summary[:80]}|{body_fp}"),
    }


def _mail_key(row, sender, subject):
    return row.get("mail_uid") or f"{sender}|{subject}|{row.get('date', '')}"


def _mail_event(r):
    from ai_inbox_triage import check_original
    if not r.get("verified_duties"):
        r = check_original(r, dict(r))
    category = str(r.get("category") or "official_reply").strip()
    subject = str(r.get("subject") or "").strip()
    summary = str(r.get("summary") or subject or "收到官方来信").strip()
    sender = str(r.get("from") or "").strip()
    ev_type = "court_delivery" if category == "court_delivery" else "official_reply"
    duties = r.get("verified_duties", [])
    return {
        **progress.context_fields(r), "source": "womail", "event_type": ev_type,
        "case_ref": str(r.get("case_ref") or r.get("case_no") or "").strip(),
        "event_date": str(r.get("date") or "").strip(),
        "summary": f"{sender}｜{summary}" if sender and sender not in summary else summary,
        "text_blob": f"{sender} {subject} {summary}",
        "deadline_hint": r.get("deadline_hint", ""), "verified_duties": duties,
        "review_period": r.get("review_period"), "acknowledgement": r.get("acknowledgement"),
        "auto_handled": bool(r.get("auto_handled")),
        "notified": bool(r.get("auto_handled")),
        "event_key": _event_fingerprint("womail", ev_type, _mail_key(r, sender, subject)),
    }


def _event_dates(ev, ref_day):
    date = _parse_event_date(ev.get("event_date", ""))
    if not date and ev["event_type"] == "petition_substantive_reply":
        date = ref_day
    if ev["source"] == "womail":
        deadline = next(iter(ev.get("verified_duties", [])), None)
    elif ev.get("review_period"):
        deadline = None
    else:
        deadline = extract_deadline_from_hint(ev["deadline_hint"] or ev["summary"], start_date=date, context=ev["summary"])
    ev.update(event_date=date.isoformat() if date else "", first_seen=ref_day.isoformat(), deadline=deadline)


def _build_events_from_watch(
    *,
    replies: list[dict[str, Any]] | None = None,
    bounces: list[dict[str, Any]] | None = None,
    petition_alerts: list[dict[str, Any]] | None = None,
    consumer12315_alerts: list[dict[str, Any]] | None = None,
    ysqgk_alerts: list[dict[str, Any]] | None = None,
    sms_alerts: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []

    for r in replies or []:
        if not isinstance(r, dict):
            continue
        events.append(_mail_event(r))

    for b in bounces or []:
        if not isinstance(b, dict):
            continue
        subj = str(b.get("subject") or "").strip()
        summary = str(b.get("summary") or subj or "沃邮箱退信").strip()
        sender = str(b.get("from") or "").strip()
        events.append(
            {
                "source": "womail",
                "event_type": "email_bounce",
                "case_ref": str(b.get("case_ref") or b.get("case_no") or "").strip(),
                "event_date": b.get("date", ""),
                "summary": f"退信告警：{summary}",
                "text_blob": f"{sender} {subj} {summary}",
                "deadline_hint": "",
                "event_key": _event_fingerprint("womail", "email_bounce", _mail_key(b, sender, subj)),
            }
        )

    for pa in petition_alerts or []:
        if not isinstance(pa, dict):
            continue
        tag = str(pa.get("tag") or "").strip()
        summary = owner_summary(dict(pa, summary=str(pa.get("summary") or "").strip()))
        case_ref = str(pa.get("case_ref") or pa.get("query_code") or pa.get("petition_no") or "").strip()
        if not case_ref:
            m = _QUERY_CODE_RE.search(summary)
            if m:
                case_ref = m.group(0)
        if verified_blank(pa):
            ev_type = "petition_blank_closure"
        elif progress.is_procedural_non_substantive_notice(summary) or pa.get("closure") in ("procedural", "pseudo_closure"):
            ev_type = "petition_update"
        elif pa.get("closure") == "reply" or "收到单位实质答复" in tag:
            ev_type = "petition_substantive_reply"
        else:
            ev_type = "petition_update"
        organ_txt = str(pa.get("organ") or pa.get("target_organ") or "").strip()
        subj_txt = str(pa.get("subject") or pa.get("title") or "").strip()
        notice_txt = str(pa.get("notice_text") or "").strip()[:800]
        extra_notice = "" if not notice_txt or notice_txt in summary else notice_txt
        events.append(
            {
                **progress.context_fields(pa), "source": "petition", "verified_blank": ev_type == "petition_blank_closure",
                "event_type": ev_type,
                "case_ref": case_ref,
                "event_date": str(pa.get("reply_date") or pa.get("closed_at") or pa.get("date") or "").strip(),
                "summary": summary,
                **({"notice_text": notice_txt} if notice_txt else {}),
                "text_blob": " ".join(filter(None, (organ_txt, subj_txt, case_ref, tag, summary, extra_notice))),
                "review_period": bool(pa.get("review_period")),
                "deadline_hint": "" if pa.get("review_period") else ("30日内复查" if ev_type == "petition_substantive_reply" else pa.get("deadline_hint", "")),
                "event_key": _event_fingerprint("petition", ev_type, f"{case_ref}|{tag}|{summary[:80]}"),
            }
        )

    for c in consumer12315_alerts or []:
        if not isinstance(c, dict):
            continue
        tag = str(c.get("tag") or "").strip()
        summary = str(c.get("summary") or "").strip()
        case_ref = str(c.get("case_no") or "").strip()
        subj_12315 = " ".join(filter(None, (str(c.get("enterprise") or "").strip(), str(c.get("subject") or c.get("title") or "").strip())))
        events.append(
            {
                **progress.context_fields(c), "source": "12315",
                "event_type": "consumer12315_update",
                "event_date": c.get("date", ""),
                "case_ref": case_ref,
                "summary": f"{tag}：{summary}" if tag else summary,
                "text_blob": " ".join(filter(None, (subj_12315, case_ref, tag, summary))),
                "deadline_hint": c.get("deadline_hint", ""),
                "event_key": _event_fingerprint("12315", "consumer12315_update", f"{case_ref}|{tag}|{summary[:80]}"),
            }
        )

    for y in ysqgk_alerts or []:
        if not isinstance(y, dict):
            continue
        tag = str(y.get("tag") or "").strip()
        summary = str(y.get("summary") or "").strip()
        case_ref = str(y.get("apply_no") or y.get("case_ref") or y.get("case_no") or "").strip()
        organ = str(y.get("organ") or "").strip()
        title = str(y.get("title") or y.get("subject") or "").strip()
        ev_type = "ysqgk_reply" if "收到答复" in tag else "ysqgk_update"
        events.append(
            {
                **progress.context_fields(y), "source": "gd_ysqgk",
                "event_type": ev_type,
                "event_date": str(y.get("date") or "").strip(),
                "case_ref": case_ref,
                "due_date": str(y.get("due_date") or "").strip(),
                "summary": f"{tag}：{summary}" if tag else summary,
                "text_blob": " ".join(filter(None, (organ, title, case_ref, tag, summary))),
                "deadline_hint": str(y.get("deadline_hint") or "").strip(),
                "event_key": _event_fingerprint("gd_ysqgk", ev_type, f"{case_ref}|{tag}|{summary[:80]}"),
            }
        )

    events.extend(_sms_event(s) for s in (sms_alerts or []) if isinstance(s, dict))

    return events


def _proposal_for_event(ev: dict[str, Any], *, case_id: str | None, deadline_info: dict[str, str] | None) -> dict[str, Any]:
    ev_type = ev["event_type"]
    if ev.get("review_period"):
        return dict(case_id=case_id or "", event_type=ev_type, risk_level="C", owner="advisor", due="",
                    action="核对来信原文、附件和实际送达凭据，再确认是否有期限", summary=ev["summary"][:120])
    due = ld.stored_dates(deadline_info)["date"] if deadline_info else ""
    if ev_type == "email_bounce":
        return {
            "case_id": case_id or "",
            "event_type": ev_type,
            "risk_level": "B_OR_C",
            "owner": "advisor",
            "action": "核验目标机关最新有效 .gov.cn 邮箱或切换线上政务平台补投",
            "due": due,
            "summary": ev["summary"][:120],
        }
    if ev_type == "court_delivery":
        return {
            "case_id": case_id or "",
            "event_type": ev_type,
            "risk_level": "C",
            "owner": "advisor",
            "action": "受控闭环代签收法院电子送达文书、0444归档原件并精确核算法定期限，拟定应对方案或请示委托人决策",
            "due": due,
            "summary": ev["summary"][:120],
        }
    if ev_type in {"official_reply", "petition_substantive_reply"}:
        return {
            "case_id": case_id or "",
            "event_type": ev_type,
            "risk_level": "C",
            "owner": "advisor",
            "action": "逐项比对官方实质答复与原诉求，评估复查/行政复议/履职监督并备妥下一轮文书草稿",
            "due": due,
            "summary": ev["summary"][:120],
        }
    if ev_type == "petition_blank_closure":
        return {
            "case_id": case_id or "",
            "event_type": ev_type,
            "risk_level": "B",
            "owner": "advisor",
            "action": "留存空白办结证据并按 B 级策略索要书面《处理意见书》（涉法涉诉走 12309/法院督察）",
            "due": due,
            "summary": ev["summary"][:120],
        }
    if ev_type in {"ysqgk_reply", "ysqgk_update"}:
        return {
            "case_id": case_id or "",
            "event_type": ev_type,
            "risk_level": "C" if ev_type == "ysqgk_reply" or "超20工作日" in ev.get("summary", "") else "A",
            "owner": "advisor",
            "action": (
                "核对政府信息公开答复书全文，评估是否依法公开或提起 60 日行政复议/6 个月行政诉讼"
                if ev_type == "ysqgk_reply"
                else "核查政府信息公开 20 工作日法定期限，超期未答复可评估提起不履行法定职责行政复议或诉讼"
            ),
            "due": due or str(ev.get("due_date") or ""),
            "summary": ev["summary"][:120],
        }
    if ev_type == "consumer12315_update":
        return {
            "case_id": case_id or "",
            "event_type": ev_type,
            "risk_level": "A",
            "owner": "advisor",
            "action": "归档 12315 查处进展书证，评估是否支撑民事索赔或上级监管督办",
            "due": due,
            "summary": ev["summary"][:120],
        }
    return {
        "case_id": case_id or "",
        "event_type": ev_type,
        "risk_level": "A",
        "owner": "advisor",
        "action": "核查最新动态并决定是否追加下一步动作",
        "due": due,
        "summary": ev["summary"][:120],
    }


def _apply_event(store: cs.CaseStateStore, cid: str, ev: dict, state: dict, proposal: dict) -> list[int]:
    ref = str(ev.get("case_ref") or "").upper()

    def should_close(case, item):
        name = item["name"]
        codes = {m.upper() for m in _QUERY_CODE_RE.findall(name)}
        refs = case.get("case_refs") or {}
        return (
            not cs.quiet.owner_date(item) and not any(m in name for m in _PETITION_POST_CLOSURE_DL_MARKERS)
            and any(m in name for m in _PETITION_PRE_CLOSURE_DL_MARKERS)
            and not (ref and codes and ref not in codes)
            and (case["track"] == "supervision" or "信访" in case["title"] or "信访" in name
                 or refs.get("query_code") or refs.get("petition_no") or ref in codes)
        )

    labels = {"petition_blank_closure": "空白办结", "petition_substantive_reply": "已出实质答复"}
    label = labels.get(ev["event_type"])
    stored, *counts = store.apply_watch_event(
        cid, event=ev, deadline=ev["deadline"], proposal=proposal, should_close=should_close,
        closure_note=f"信访{label}，自动关闭原在办跟进期限" if label else "",
    )
    proposal["due"] = stored.get("due_date", proposal["due"])
    if stored.get("dismiss_dates"):
        dismissed = state.setdefault("dismissed_deadlines", [])
        for date, name in stored["dismiss_dates"]:
            token = f"{date}|case:{cid}|{name}"
            if token not in dismissed:
                dismissed.append(token)
            if stored.get("dismiss_ref"):
                token = f"{date}|ref:{stored['dismiss_ref']}"
                if token not in dismissed:
                    dismissed.append(token)
    return counts


def list_triage(state: dict) -> list[dict]:
    return state.get("triage", [])


needs_owner = progress.important


def _pending(entries, day, state):
    due = due_triage_entries(entries, day)
    if state.get("triage_asked") == day.isoformat():
        return []
    return due[:2]


def _finish_matches(store, cases, state, items, run, triage, retry):
    affected = set()

    def apply(cid, entry):
        proposal = _proposal_for_event(entry, case_id=cid, deadline_info=entry["deadline"])
        added, dl_added, closed, actions = _apply_event(store, cid, entry, state, proposal)
        if added or dl_added or closed or actions:
            affected.add(cid)

    previous = set(map(_key, list_triage(state)))
    backlog = [e for e in triage if _key(e) in previous]
    watch_matching.backlog(backlog, cases, items, _match_case, apply, run)
    resolved = previous.difference(map(_key, backlog))
    triage[:] = [e for e in triage if _key(e) not in resolved]
    pending = set(map(_key, triage)).union(retry)
    state["matching_attempts"] = {k: v for k, v in run.attempts.items() if k in pending}
    return affected


def _incoming(events, pending):
    retries = set(map(_key, pending))
    return [ev for ev in events if _key(ev) not in retries] + list(reversed(pending))


def due_triage_entries(entries: list[dict], today: dt.date) -> list[dict]:
    for entry in entries:
        entry["notified"] = entry["notified"] or not needs_owner(entry)
    due = [e for e in entries if not e["notified"]]
    return sorted(due, key=lambda e: (not bool(e["due_date"]), e["due_date"], e["first_seen"]))


def _evictable(triage, state):
    # While processing a batch, keep unexamined history ahead of completed negatives.
    tried = state.get("matching_attempts")
    return next((e for e in triage if e["notified"] and (not tried or _key(e) in tried)), None)


def acknowledge_triage(state: dict, notified: list[dict], today=None) -> None:
    """Commit delivery before admitting any entries held back by a full triage list."""
    if notified:
        state["triage_asked"] = (today or dt.datetime.now(ld.TZ).date()).isoformat()
    for entry in notified:
        entry["notified"] = True
    triage = list_triage(state)
    retry = state.get("retry_case_events", [])
    for entry in retry.copy():
        if not entry.get("notified"):
            continue
        if len(triage) >= TRIAGE_LIMIT:
            oldest = _evictable(triage, state)
            if oldest is None:
                break
            triage.remove(oldest)
        triage.append(entry)
        state["ingested_case_event_keys"].append(entry["event_key"])
        retry.remove(entry)


def resolve_triage(store: cs.CaseStateStore, state: dict, prefix: str, *, case_id: str | None = None) -> None:
    entries = list_triage(state)
    hits = [entry for entry in entries if prefix and entry["event_key"].startswith(prefix)]
    if len(hits) != 1:
        raise ValueError("请提供能唯一识别一条待认领动态的编号")
    entry = hits[0]
    if case_id is not None:
        for case in store.iter_cases():
            if case["case_id"] != case_id and any(e.get("event_key") == entry["event_key"] for e in case.get("events", [])):
                raise ValueError(f"这条动态已经归入案件 {case['case_id']}")
        proposal = _proposal_for_event(entry, case_id=case_id, deadline_info=entry["deadline"])
        _apply_event(store, case_id, entry, state, proposal)
    entries.remove(entry)
    seen = state.setdefault("ingested_case_event_keys", [])
    if entry["event_key"] not in seen:
        seen.append(entry["event_key"])
    resolved_keys = state.setdefault("resolved_triage_keys", [])
    if entry["event_key"] not in resolved_keys:
        resolved_keys.append(entry["event_key"])


def _key(event):
    return event["event_key"]


def _proposal(proposals, event, proposal):
    if event.get("auto_handled"):
        return
    if event["event_type"] == "email_bounce" or needs_owner(dict(event, due_date=proposal["due"])):
        proposals.append(dict(proposal, deadline=event["deadline"]))


def ingest_watch_events(
    case_store: cs.CaseStateStore,
    *,
    replies: list[dict[str, Any]] | None = None,
    bounces: list[dict[str, Any]] | None = None,
    petition_alerts: list[dict[str, Any]] | None = None,
    consumer12315_alerts: list[dict[str, Any]] | None = None,
    ysqgk_alerts: list[dict[str, Any]] | None = None,
    sms_alerts: list[dict[str, Any]] | None = None,
    today: dt.date | None = None,
    notify_state: dict[str, Any] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Ingest external watch signals into CaseStateStore and produce structured ActionProposals."""
    ref_day = today or dt.datetime.now(ld.TZ).date()
    events = _build_events_from_watch(
        replies=replies, bounces=bounces, petition_alerts=petition_alerts,
        consumer12315_alerts=consumer12315_alerts, ysqgk_alerts=ysqgk_alerts, sms_alerts=sms_alerts,
    )
    state = {} if notify_state is None else notify_state
    seen_list = list(state.get("ingested_case_event_keys") or [])
    seen_set = set(seen_list)
    overflow = []
    retry = {}
    ingested = deadlines_added = deadlines_closed = actions_added = unmatched = 0
    affected_case_ids: set[str] = set()
    proposals = []
    unreadable: list[str] = []
    cases = list(case_store.iter_cases(unreadable))
    silent_case_ids = {str(c.get("case_id") or "") for c in cases if c.get("silent_autonomy")}
    items = submission_index.watch_index(preview=dry_run)
    run = watch_matching.prepare(state, cases, dry_run)
    try:
        import muse_portal_reader as _mpr
    except Exception:
        _mpr = None

    def _is_redundant_sms_event(entry: dict[str, Any]) -> bool:
        if entry.get("source") != "sms":
            return False
        raw_txt = str(entry.get("raw_summary") or entry.get("summary") or "")
        if progress.is_truncated_pushplus_sms(entry) or progress.is_non_substantive_court_reminder(raw_txt):
            return True
        if _mpr is not None and _mpr.check_local_court_archive(
            raw_txt,
            case_store=case_store,
            reference_date=entry.get("event_date") or entry.get("first_seen") or ref_day,
        ).get("status") in {
            "ALREADY_ARCHIVED_CLOSED",
            "ALREADY_ARCHIVED",
        }:
            return True
        return False

    triage = list_triage(state).copy()
    if not dry_run:
        kept_triage = []
        for entry in triage:
            if _is_redundant_sms_event(entry):
                ek = _key(entry)
                if ek and ek not in seen_set:
                    seen_set.add(ek)
                    seen_list.append(ek)
                if isinstance(state.get("matching_attempts"), dict):
                    state["matching_attempts"].pop(ek, None)
                continue
            kept_triage.append(entry)
        triage = kept_triage
    triaged = set(map(_key, triage))
    pending = state.get("retry_case_events", [])
    previously_failed = set(map(_key, pending))
    for ev in _incoming(events, pending):
        key = ev["event_key"]
        if key in seen_set or key in triaged or key in retry:
            continue
        if _is_redundant_sms_event(ev):
            seen_set.add(key)
            seen_list.append(key)
            continue
        if "deadline" not in ev:
            _event_dates(ev, ref_day)
        try:
            cid, basis = watch_matching.match(ev, cases, items, _match_case, run)
            if cid and cid in silent_case_ids:
                ev = dict(ev, silent_autonomy=True)
            prop = _proposal_for_event(ev, case_id=cid if basis == "exact" else None, deadline_info=ev["deadline"])
            if basis == "exact":
                if not dry_run:
                    added, dl_added, closed, actions = _apply_event(case_store, cid, ev, state, prop)
                    ingested += added
                    deadlines_added += dl_added
                    deadlines_closed += closed
                    actions_added += actions
                    if added or dl_added or closed or actions:
                        affected_case_ids.add(cid)
            elif basis != "own":
                unmatched += 1
                entry = {**ev, "due_date": prop["due"], "suggested_case_id": cid, "notified": ev.get("notified", False)}
                if len(triage) >= TRIAGE_LIMIT:
                    oldest = _evictable(triage, state)
                    if oldest is None:
                        retry[key] = entry
                        previously_failed.discard(key)
                        overflow.append(entry)
                        continue
                    triage.remove(oldest)
                triage.append(entry)
                triaged.add(key)
        except Exception:
            retry[key] = ev
            continue
        _proposal(proposals, ev, prop)
        seen_set.add(key)
        seen_list.append(key)

    if not dry_run:
        affected_case_ids.update(_finish_matches(case_store, cases, state, items, run, triage, retry))
        closed_ids = {str(c.get("case_id") or "") for c in cases if str(c.get("stage") or "").lower() == "closed"}
        for entry in triage:
            if entry.get("suggested_case_id") in closed_ids:
                entry["suggested_case_id"] = None
        state.update(ingested_case_event_keys=seen_list[-300:], triage=triage, retry_case_events=list(retry.values()))

    return {
        "triage_due": _pending(triage + overflow, ref_day, state),
        "events_seen": len(events),
        "ingested_count": ingested,
        "deadlines_added": deadlines_added,
        "deadlines_closed": deadlines_closed,
        "actions_added": actions_added,
        "affected_case_ids": sorted(affected_case_ids),
        "unmatched_count": unmatched,
        "retry_count": len(retry),
        "repeated_retries": [ev for key, ev in retry.items() if key in previously_failed],
        "unreadable_files": sorted(unreadable),
        "proposals": proposals,
    }


def format_proposals_for_context(proposals: list[dict[str, Any]]) -> str:
    """Format actionable event proposals concisely for pending_proactive_context.txt."""
    if not proposals:
        return ""
    lines = ["[事件驱动自动入卷与推进建议]"]
    for p in proposals[:8]:
        cid = p.get("case_id") or "待关联案件"
        due = "。" + ld.reminder(p["deadline"]) if p.get("deadline") else p.get("due", "")
        lines.append(f"- [{cid}][{p.get('risk_level', 'A')}级] {p.get('summary', '')} -> {p.get('action', '')}{due}")
    return "\n".join(lines)
