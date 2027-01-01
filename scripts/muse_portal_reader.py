#!/usr/bin/env python3
"""Universal Muse-style visual/DOM read-only portal query, reply extractor, and legal advisor engine.

Provides an abstract, site-agnostic closed-loop capability mirroring `WebAgentRunner` (`L0 -> L1 -> L2`):
  1. Signal Gate & Intent Routing:
     - Drops external anonymous 12345 hotline notices so `LegalAdvisorAssistant` focuses
       strictly on real-name matters.
     - Cross-checks `CaseStateStore` before nagging about unread regional court mini-program notices
       whose rulings were already archived and closed.
     - Turns any official reply/decision notice (SMS, email, or user query) into a structured
       `PortalReadTask` bound to a verified official HTTPS origin.
  2. `ReadOnlyPolicyGate` + `MusePortalReader`:
     - Reuses `SessionManager` persistent profiles and adaptive silent login (`portal_login.smart_login_url`).
     - Enforces a hard read-only safety gate: blocks satisfaction ratings (`评价`/`满意`), submissions,
       withdrawals, deletions, payments, and unguarded electronic sign-offs.
     - Replays distilled L0 read trajectories (`<profile>:read`) at zero token cost; on unseen or
       redesigned portals, runs L2 Set-of-Mark Vision+DOM navigation, passively captures JSON API
       responses and `0444` downloadable attachments, extracts substantive reply text, and distills
       verified trajectories back into `portal_playbooks.json`.
     - If a portal session requires human QR/OTP scan, saves a `post_login_resume` continuation and
       delivers a 1-tap Telegram inline login button alongside pre-calculated statutory deadlines.
  3. Substantive Legal Advisor Synthesis:
     - Archives extracted replies into `CaseStateStore` / `matter_autonomy`, computes deterministic
       statutory deadlines via `legal_deadlines.py`, classifies evasive/blank deflections via
       `matter_plan.compare`, and delivers concrete legal advisor recommendations.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any, Callable, Mapping

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import ai_page_helper as aph  # noqa: E402
import ai_service_client as asc  # noqa: E402
import case_event_bus as ceb  # noqa: E402
import case_state as cs  # noqa: E402
import court_sms  # noqa: E402
from form_job import signed_out  # noqa: E402
import legal_deadlines as ld  # noqa: E402
import login_permissions as lp  # noqa: E402
import login_sites as ls  # noqa: E402
import matter_plan as mp  # noqa: E402
import modal_resolver as mr  # noqa: E402
import portal_playbooks as pp  # noqa: E402
import session_manager as sm  # noqa: E402
import submission_index  # noqa: E402
from trusted_runtime import install_public_url_guard, validate_public_portal_url  # noqa: E402
import web_agent_runner as war  # noqa: E402
from web_agent_targets import _resolve_click, modal_button_plan  # noqa: E402

_HOTLINE_12345_HINT_RE = re.compile(
    r"(?<!\d)12345(?!\d)|广州政务|深圳政务|佛山政务|东莞政务|粤省心|政务服务便民热线|自助下单-我的事项|(?:编号|工单|事项编号|诉求编号)[：:\s]*01\d{12,}"
)
_NON_HOTLINE_CHANNEL_RE = re.compile(r"天翼通信助理|代接留言|漏话|人民法院|人民检察院|(?<!\d)12368(?!\d)|(?<!\d)12309(?!\d)|仲裁委")
_REALNAME_SALUTATION_RE = re.compile(
    r"(?:^|[】\s：:])(?!您好|你好|市民|群众|网友|先生|女士|同志)([\u4e00-\u9fff]{2,4})\s*(?:先生|女士|同志)"
)
_GENERIC_ANON_GREETING_RE = re.compile(r"(?:^|[】\s])(?:尊敬的)?(?:您好|你好|市民您好|群众您好|匿名)[，,：:\s]")

_COURT_UNREAD_NAG_RE = re.compile(r"未查看|超\d+小时未查看|及时登录查看|温馨提醒")
_COURT_MINIPROGRAM_RE = re.compile(r"“([^”]{2,14})”小程序|「([^」]{2,14})」小程序|(深圳数字法庭|粤公正|移动微法院|微法院)")
_RULING_OR_DOC_RE = re.compile(r"裁定书|判决书|调解书|决定书|通知书|传票")

_PORTAL_REPLY_SIGNAL_RE = re.compile(
    r"作出处理意见|已作出.{0,8}(?:意见|答复|决定)|处理意见书|答复意见书|复查意见|复核意见|"
    r"已答复|已有答复|已办结|办理结果|查询办理情况|查看处理意见|查看答复|审核通过|不予受理|决定书"
)
_HTTPS_URL_RE = re.compile(r"https://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+")
_TRAILING_PUNCT = ".,;:!?)>]}，。；：！？）》】”’'\""
_SUBMITTED_DATE_CN_RE = re.compile(r"(20\d{2})年(\d{1,2})月(\d{1,2})日")
_SUBMITTED_DATE_ISO_RE = re.compile(r"\b(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})\b")
_ORGAN_IN_SIGNAL_RE = re.compile(
    r"(?:【[^】]+】)?(?:[\u4e00-\u9fff]{2,4}(?:先生|女士|同志)[：:，,\s]*)?"
    r"([\u4e00-\u9fff]{3,24}?(?:人民政府|委员会|管理局|保障局|监督管理局|司法局|公安局|民政局|人社局|住建局|卫健局|信访局|税务局|分局|街道办事处|办事处))"
    r"(?:已经|已|于|对您|对你)"
)

READONLY_FORBIDDEN_CONTROL_RE = re.compile(
    r"(满意度|评价|提交评价|我要评价|非常满意|基本满意|不满意|打分|评星|"
    r"提交诉求|提交申请|确认提交|立即提交|重新提交|发送邮件|"
    r"撤回|撤诉|放弃|删除|注销|作废|解除|和解|"
    r"支付|缴费|付款|签收|确认签收|电子送达签收|人脸识别|实人核验|刷脸)"
)
READONLY_SAFE_FILL_HINT_RE = re.compile(
    r"(查询|搜索|检索|编号|查询码|信访号|案号|关键字|关键词|验证码|校验码|search|query|code|keyword|captcha)",
    re.I,
)
_SAFE_DOWNLOAD_EXTS = {".pdf", ".doc", ".docx", ".jpg", ".jpeg", ".png"}


def extract_official_https_urls(text: str) -> list[str]:
    """Extract verified official government/judicial HTTPS URLs from free text."""
    urls: list[str] = []
    for m in _HTTPS_URL_RE.finditer(str(text or "")):
        cand = m.group(0).rstrip(_TRAILING_PUNCT)
        if not cand:
            continue
        orig = ls.origin(cand)
        if orig and lp.official(orig) and cand not in urls:
            urls.append(cand)
    return urls


def _text_matches_realname_case(
    text: str,
    *,
    receipts: dict[str, Any] | None = None,
    case_store: cs.CaseStateStore | None = None,
) -> bool:
    compact = re.sub(r"\s+", " ", str(text or "")).strip()
    if not compact:
        return False
    idx = receipts if receipts is not None else submission_index.watch_index(preview=True)
    if idx and submission_index.lookup(idx, {"text": compact}):
        return True
    store = case_store
    if store is None:
        try:
            store = cs.CaseStateStore()
        except Exception:
            store = None
    if store is None:
        return False
    codes = set(re.findall(r"\b01\d{12,22}\b|\b[A-Za-z]{1,4}\d{8,24}\b", compact))
    docket = court_sms.details(compact).get("docket", "")
    for st in store.iter_cases():
        if str(st.get("identity_mode") or "real_name").lower() == "anonymous":
            continue
        blob = json.dumps(
            {
                "title": st.get("title"),
                "case_refs": st.get("case_refs"),
                "events": (st.get("events") or [])[-8:],
            },
            ensure_ascii=False,
        )
        if docket and docket in blob:
            return True
        if any(code in blob for code in codes):
            return True
    return False


def is_anonymous_12345_signal(
    sender: str,
    text: str,
    *,
    receipts: dict[str, Any] | None = None,
    case_store: cs.CaseStateStore | None = None,
) -> bool:
    """Return True when an SMS/notice belongs to an anonymous 12345 filing outside real-name cases."""
    body = str(text or "").strip()
    blob = f"{sender} {body}"
    if not body:
        return False
    if _NON_HOTLINE_CHANNEL_RE.search(blob):
        return False
    if "匿名" in body and (re.search(r"(?<!\d)12345(?!\d)", blob) or "政务" in blob or "热线" in blob):
        return True
    if not _HOTLINE_12345_HINT_RE.search(blob):
        return False
    if _REALNAME_SALUTATION_RE.search(body):
        return False
    if _text_matches_realname_case(body, receipts=receipts, case_store=case_store):
        return False
    if _GENERIC_ANON_GREETING_RE.search(body) or re.search(r"(?:编号|工单)[：:\s]*01\d{12,}", body):
        return True
    return bool(re.search(r"(?<!\d)12345(?!\d)", blob) or "广州政务" in blob)


def _find_case_by_docket(docket: str, case_store: cs.CaseStateStore | None = None) -> dict[str, Any] | None:
    norm = str(docket or "").strip()
    if not norm:
        return None
    variants = {norm, norm.replace("（", "(").replace("）", ")")}
    store = case_store
    if store is None:
        try:
            store = cs.CaseStateStore()
        except Exception:
            return None
    for st in store.iter_cases():
        title = str(st.get("title") or "")
        refs = json.dumps(st.get("case_refs") or {}, ensure_ascii=False)
        if any(v in title or v in refs for v in variants):
            return st
    return None


_ARCHIVE_FULL_DATE_RE = re.compile(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})")
_ARCHIVE_COMPACT_DATE_RE = re.compile(r"(?<!\d)(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)")
_ARCHIVE_MD_DATE_RE = re.compile(r"(?<!\d)(1[0-2]|0?[1-9])月([12]\d|3[01]|0?[1-9])日")
_ARCHIVE_EVENT_KEYWORDS = ("归档", "签收", "送达", "已收", "裁定", "判决", "决定", "通知书", "调解书")


def _parse_archive_date(value: Any) -> dt.date | None:
    if isinstance(value, dt.datetime):
        return value.astimezone(ld.TZ).date() if value.tzinfo is not None else value.date()
    if isinstance(value, dt.date):
        return value
    if isinstance(value, (int, float)) and value > 1_000_000_000:
        sec = value / 1000.0 if value > 10_000_000_000 else float(value)
        try:
            return dt.datetime.fromtimestamp(sec, ld.TZ).date()
        except Exception:
            return None
    text = str(value or "").strip()
    if not text:
        return None
    # Convert timezone-aware ISO timestamps (e.g. UTC received_at) to local legal TZ first.
    if "T" in text or " " in text:
        iso_cand = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        try:
            parsed_dt = dt.datetime.fromisoformat(iso_cand)
            if parsed_dt.tzinfo is not None:
                return parsed_dt.astimezone(ld.TZ).date()
            return parsed_dt.date()
        except ValueError:
            pass
    m = _ARCHIVE_FULL_DATE_RE.search(text)
    if m:
        try:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m2 = _ARCHIVE_COMPACT_DATE_RE.search(text)
    if m2:
        try:
            return dt.date(int(m2.group(1)), int(m2.group(2)), int(m2.group(3)))
        except ValueError:
            return None
    return None


def _latest_archive_date_in_text(value: Any) -> dt.date | None:
    text = str(value or "").strip()
    if not text:
        return None
    found: list[dt.date] = []
    for m in _ARCHIVE_FULL_DATE_RE.finditer(text):
        try:
            found.append(dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:
            continue
    for m2 in _ARCHIVE_COMPACT_DATE_RE.finditer(text):
        try:
            found.append(dt.date(int(m2.group(1)), int(m2.group(2)), int(m2.group(3))))
        except ValueError:
            continue
    return max(found) if found else None


def _extract_sms_mentioned_date(raw: str, ref_day: dt.date) -> dt.date | None:
    cleaned = re.sub(r"[（(〔\[]20\d\d[）)〕\]]", " ", str(raw or ""))
    full = _parse_archive_date(cleaned)
    if full is not None:
        return full
    m = _ARCHIVE_MD_DATE_RE.search(cleaned)
    if not m:
        return None
    month, day = int(m.group(1)), int(m.group(2))
    try:
        cand = dt.date(ref_day.year, month, day)
    except ValueError:
        return None
    if cand > ref_day + dt.timedelta(days=30):
        try:
            cand = dt.date(ref_day.year - 1, month, day)
        except ValueError:
            return None
    return cand


def _has_recent_archived_doc(
    matched_case: dict[str, Any],
    doc_stem: str,
    raw: str,
    *,
    reference_date: Any = None,
) -> bool:
    """Verify an active case actually archived this specific recent delivery (not an earlier ruling)."""
    if not doc_stem:
        return False
    ref_day = _parse_archive_date(reference_date) or dt.datetime.now(ld.TZ).date()
    sms_doc_day = _extract_sms_mentioned_date(raw, ref_day)
    min_day = sms_doc_day if sms_doc_day is not None else (ref_day - dt.timedelta(days=7))
    max_day = ref_day + dt.timedelta(days=7)

    for ev in matched_case.get("events") or []:
        if not isinstance(ev, dict):
            continue
        blob = json.dumps(ev, ensure_ascii=False)
        if doc_stem not in blob:
            continue
        ev_type = str(ev.get("type") or ev.get("event_type") or "")
        ev_summary = str(ev.get("summary") or "")
        if ev_type not in {"court_delivery", "official_doc", "official_doc_received", "document_archived", "ruling"} and not any(
            kw in f"{ev_type} {ev_summary}" for kw in _ARCHIVE_EVENT_KEYWORDS
        ):
            continue
        ev_day = _parse_archive_date(
            ev.get("at")
            or ev.get("event_date")
            or ev.get("date")
            or ev.get("ts")
            or ev.get("recorded_at")
            or ev.get("received_at")
            or ev.get("service_date")
        )
        if ev_day is not None and min_day <= ev_day <= max_day:
            return True

    for evd in matched_case.get("evidence") or []:
        if not isinstance(evd, dict):
            continue
        blob = json.dumps(evd, ensure_ascii=False)
        if doc_stem not in blob:
            continue
        evd_path = str(evd.get("path") or "").strip()
        service_days: list[dt.date] = []
        d_evd_svc = _parse_archive_date(evd.get("service_date"))
        if d_evd_svc is not None:
            service_days.append(d_evd_svc)
        for acq in evd.get("acquisitions") or []:
            if isinstance(acq, dict):
                d_acq_svc = _parse_archive_date(acq.get("service_date"))
                if d_acq_svc is not None:
                    service_days.append(d_acq_svc)
                svc = acq.get("service")
                if isinstance(svc, dict):
                    for sfield in ("timestamp", "date", "received_at", "service_date"):
                        d = _parse_archive_date(svc.get(sfield))
                        if d is not None:
                            service_days.append(d)
        if service_days:
            if any(min_day <= d <= max_day for d in service_days):
                return True
            continue
        file_name = Path(evd_path).name if evd_path else ""
        explicit_doc_day = _latest_archive_date_in_text(evd.get("label")) or _latest_archive_date_in_text(file_name)
        if explicit_doc_day is not None:
            if min_day <= explicit_doc_day <= max_day:
                return True
            continue
        cand_days: list[dt.date] = []
        for field in ("received_at", "added_at", "recorded_at", "acquired_at", "at", "date", "ts"):
            d = _parse_archive_date(evd.get(field))
            if d is not None:
                cand_days.append(d)
        for acq in evd.get("acquisitions") or []:
            if isinstance(acq, dict):
                for field in ("received_at", "at", "acquired_at", "recorded_at", "date", "ts"):
                    d = _parse_archive_date(acq.get(field))
                    if d is not None:
                        cand_days.append(d)
        if not cand_days and evd_path:
            try:
                p = Path(evd_path).expanduser()
                if p.is_file():
                    cand_days.append(dt.datetime.fromtimestamp(p.stat().st_mtime, ld.TZ).date())
            except Exception:
                pass
        if any(min_day <= d <= max_day for d in cand_days):
            return True
    return False


def check_local_court_archive(
    text: str,
    *,
    case_store: cs.CaseStateStore | None = None,
    reference_date: Any = None,
) -> dict[str, Any]:
    """Cross-check a court SMS against local `CaseStateStore` before triggering redundant nags."""
    raw = str(text or "").strip()
    info = court_sms.details(raw)
    docket = str(info.get("docket") or "").strip()
    court_name = str(info.get("court") or info.get("sms_sender") or "法院").strip()
    doc_match = _RULING_OR_DOC_RE.search(raw)
    doc_kind = doc_match.group(0) if doc_match else "文书"
    mp_match = _COURT_MINIPROGRAM_RE.search(raw)
    mp_name = next((g for g in (mp_match.groups() if mp_match else ()) if g), "")
    has_official_url = bool(extract_official_https_urls(raw))

    matched_case = _find_case_by_docket(docket, case_store=case_store) if docket else None
    case_title = ""
    if matched_case:
        raw_title = str(matched_case.get("title") or "").strip()
        parts = [p.strip() for p in raw_title.split("·") if p.strip()]
        case_title = parts[-1] if parts else raw_title
        evidence_blob = json.dumps(
            {
                "evidence": matched_case.get("evidence") or [],
                "events": (matched_case.get("events") or [])[-8:],
            },
            ensure_ascii=False,
        )
        doc_stem = doc_kind.removesuffix("书")
        is_closed = str(matched_case.get("stage") or "").lower() == "closed"
        has_archived_doc = (
            bool(doc_stem and doc_stem in evidence_blob)
            if is_closed
            else _has_recent_archived_doc(matched_case, doc_stem, raw, reference_date=reference_date)
        )
        if _COURT_UNREAD_NAG_RE.search(raw) and has_archived_doc:
            return {
                "status": "ALREADY_ARCHIVED_CLOSED" if is_closed else "ALREADY_ARCHIVED",
                "case_id": str(matched_case.get("case_id") or ""),
                "court": court_name,
                "docket": docket,
                "case_title": case_title,
            }

    if not has_official_url and (mp_name or "小程序" in raw):
        mp_label = f"「{mp_name}」小程序" if mp_name else "法院小程序"
        case_clause = f"（{docket} · {case_title[:36]}）" if (docket and case_title) else (f"（{docket}）" if docket else "")
        msg = (
            f"**{court_name}文书提醒**{case_clause}\n"
            f"• 渠道实况：该通知来自{mp_label}，全国「人民法院在线服务」网页端未同步该小程序专有待签收件。\n"
            f"• 下一步：请从{mp_label}打开对应{doc_kind}并转发 PDF 给我，我立即为你归档入卷并核算救济期限。"
        )
        return {
            "status": "MINIPROGRAM_ONLY_NEEDS_EXPORT",
            "court": court_name,
            "docket": docket,
            "case_title": case_title,
            "miniprogram": mp_name or "小程序",
            "message": msg,
        }

    return {
        "status": "NEEDS_PORTAL_CHECK",
        "court": court_name,
        "docket": docket,
        "case_title": case_title,
    }


def plan_portal_read_task(
    sender: str,
    text: str,
    *,
    case_store: cs.CaseStateStore | None = None,
) -> dict[str, Any] | None:
    """Turn an official reply/decision notice into a universal `PortalReadTask` when applicable."""
    body = str(text or "").strip()
    if not body or is_anonymous_12345_signal(sender, body, case_store=case_store):
        return None
    if court_sms.details(body).get("docket") or "人民法院" in body or "12368" in f"{sender} {body}":
        return None
    if not _PORTAL_REPLY_SIGNAL_RE.search(body):
        return None

    urls = extract_official_https_urls(body)
    organ_m = _ORGAN_IN_SIGNAL_RE.search(body)
    organ = organ_m.group(1) if organ_m else ""
    if not organ:
        hdr = re.search(r"【([\u4e00-\u9fff]{3,20})】", body)
        if hdr:
            organ = hdr.group(1)

    submitted_date = ""
    m_cn = _SUBMITTED_DATE_CN_RE.search(body)
    if m_cn:
        submitted_date = f"{int(m_cn[1]):04d}-{int(m_cn[2]):02d}-{int(m_cn[3]):02d}"
    else:
        m_iso = _SUBMITTED_DATE_ISO_RE.search(body)
        if m_iso:
            submitted_date = f"{int(m_iso[1]):04d}-{int(m_iso[2]):02d}-{int(m_iso[3]):02d}"

    qcode_m = re.search(r"\b(?:WT|GD|XF|YSQ)[A-Za-z0-9_-]{6,28}\b", body, re.I)
    query_code = qcode_m.group(0) if qcode_m else ""

    target_url = urls[0] if urls else ""
    kind = "official_reply"
    if "信访" in f"{sender} {body}" or "zhxf." in target_url or "wsxf" in target_url:
        kind = "petition_reply"
        if not target_url:
            from adapters.base import resolve_petition_portal

            pinfo = resolve_petition_portal(region=organ or body[:40], target_organ=organ)
            target_url = str(pinfo.get("portal_url") or "")
    elif "12315" in f"{sender} {body}" or ("市场监督" in body and not target_url):
        kind = "12315_reply"
        target_url = target_url or "https://www.12315.cn/"
    elif "信息公开" in body or "依申请公开" in body or "ysqgk" in target_url:
        kind = "info_disclosure_reply"
        target_url = target_url or "https://ysqgk.gd.gov.cn/200001/query"
    elif "12309" in f"{sender} {body}" or ("检察" in body and not target_url):
        kind = "procuratorate_reply"
        target_url = target_url or "https://www.12309.gov.cn/"

    if not target_url or not lp.official(ls.origin(target_url)):
        return None

    profile_key = ls.profile(target_url)
    portal_label = ls.site_name(target_url)
    hints = [x for x in (organ, submitted_date, query_code) if x]
    hint_str = " / ".join(hints) if hints else "最新已答复事项"
    goal = (
        f"在平台只读进入『我的诉求/我的信访/办理查询/申请记录/消息中心』，定位（{hint_str}）对应的已答复/已办结记录，"
        "点击查看详情或处理意见书，完整提取机关答复正文、文号与落款日期；严禁点击满意度评价或提交新表单。"
    )
    return {
        "kind": kind,
        "target_url": target_url,
        "profile_key": profile_key,
        "portal_label": portal_label,
        "target_organ": organ,
        "submitted_date": submitted_date,
        "query_code": query_code,
        "raw_signal": aph.sanitize_text_for_ai(body, max_chars=360),
        "goal": goal,
    }


class ReadOnlyPolicyGate:
    """Code-enforced read-only safety gate for autonomous Muse portal inspection."""

    def evaluate(
        self,
        action: dict[str, Any],
        *,
        target_el: dict[str, Any] | None = None,
        modal_text: str = "",
    ) -> dict[str, Any]:
        act = str(action.get("action") or "").strip().lower()
        if act in {"wait", "scroll", "back"}:
            return {"decision": "allow", "tier": "GREEN", "reason": "read_only_navigation"}
        if act in {"upload", "check"}:
            return {"decision": "deny", "tier": "RED", "reason": "只读查件模式禁止勾选协议或上传文件"}

        candidates = war._element_probe_candidates(target_el, action)
        probe = " ".join(candidates).strip()
        target = target_el or {}
        ctx_modal = str(target.get("modal_text") or modal_text or "")

        if any(READONLY_FORBIDDEN_CONTROL_RE.search(c) for c in candidates) or READONLY_FORBIDDEN_CONTROL_RE.search(probe):
            return {
                "decision": "deny",
                "tier": "RED",
                "reason": f"只读安全红线：禁止点击评价/提交/处分控件「{probe[:32]}」",
            }
        if ctx_modal and READONLY_FORBIDDEN_CONTROL_RE.search(ctx_modal):
            if any(re.search(r"(确定|确认|提交|同意|是)", c) for c in candidates):
                return {
                    "decision": "deny",
                    "tier": "RED",
                    "reason": f"只读安全红线：禁止确认高风险或评价弹窗「{probe[:32]}」",
                }

        if act in {"fill", "select"}:
            if not READONLY_SAFE_FILL_HINT_RE.search(f"{probe} {action.get('field_key', '')}"):
                return {
                    "decision": "deny",
                    "tier": "RED",
                    "reason": f"只读模式仅允许填写查询检索框，拒绝写入表单字段「{probe[:32]}」",
                }
            return {"decision": "allow", "tier": "GREEN", "reason": "read_only_search_filter"}

        if act in {"click", "click_at"}:
            if target.get("type") == "submit" and not READONLY_SAFE_FILL_HINT_RE.search(probe):
                return {"decision": "deny", "tier": "RED", "reason": "只读模式禁止触发表单 submit 按钮"}
            return {"decision": "allow", "tier": "GREEN", "reason": f"read_only_click:{probe[:32]}"}

        return {"decision": "deny", "tier": "RED", "reason": f"不支持的只读动作：{act}"}


def _looks_signed_out(obs: dict[str, Any], url: str) -> bool:
    low_url = str(url or "").lower()
    if any(k in low_url for k in ("tyrz.gd.gov.cn", "/login", "/signin", "passport", "/sso")):
        return True
    if signed_out(obs):
        return True
    body = str(obs.get("body_text") or "")
    if ("欢迎您登录平台" in body or "登录/注册" in body) and "退出" not in body:
        return True
    return False


def _default_read_planner(
    *,
    channel: str,
    goal: str,
    obs: dict[str, Any],
    som_screenshot: Path | None,
    query_fields: dict[str, str],
    history: list[dict[str, Any]],
    api_snippets: list[str],
    playbook_hints: dict[str, Any],
    env: Mapping[str, str] = os.environ,
    timeout: int = 30,
) -> dict[str, Any] | None:
    """Muse Vision+DOM read-only planner: navigates list -> detail and extracts official reply text."""
    compact_elements = [
        {
            "id": e["id"],
            "tag": e["tag"],
            "type": e["type"],
            "text": e["text"],
            "row": e.get("row"),
            "placeholder": e["placeholder"],
            "aria": e["aria"],
            "in_modal": e["in_modal"],
        }
        for e in (obs.get("elements") or [])[:45]
        if not e.get("in_footer")
    ]
    prompt = (
        "你是通用的中国政务/司法网页只读查件与答复提取智能代理（Muse 视觉闭环只读模式）。\n"
        "请结合当前标注编号截图、交互控件清单、页面正文与后台捕获的接口片段，推进查询并提取目标答复详情，"
        "只返回一行合法 JSON（不要 markdown 代码块）：\n"
        '{"action":"click|fill|scroll|wait|done_extracted|auth_required|not_found",'
        '"target_id":整数或-1,'
        '"target_label":"目标控件可读文字",'
        '"field_key":"fill时选 query_code 或 keyword，否则空字符串",'
        '"value":"fill且无field_key时的检索词或空字符串",'
        '"organ":"done_extracted时填答复机关全称",'
        '"doc_no":"done_extracted时填文号或查询编号（无则空字符串）",'
        '"reply_date":"done_extracted时填答复/办结日期YYYY-MM-DD（无则空字符串）",'
        '"matter_summary":"done_extracted时填信访/申请事项一句话概括",'
        '"reply_content":"done_extracted时完整摘录页面或接口里的处理意见/答复正文（不超过900字，保留关键结论与救济告知）",'
        '"reason":"不超过50字的中文判断依据"}\n'
        "只读安全与提取准则：\n"
        "1. 绝对禁止点击『满意度评价/满意/不满意/提交诉求/撤回/删除/签收/支付』；遇到公告提示框点关闭/我知道了；\n"
        "2. 若当前在首页，优先点击『我的诉求/我的信访/个人中心/办理查询/申请记录』；在列表页定位目标机关/提交日期/编号对应记录点『查看/详情/处理意见』；\n"
        "3. 若页面正文或后台接口片段已经清晰展示目标事项的处理意见/答复正文，立即返回 action='done_extracted' 并完整填入 reply_content；\n"
        "4. 若页面明确要求先登录且无法看到个人记录，返回 action='auth_required'；若已翻查个人列表确认无此记录，返回 action='not_found'。\n"
        f"渠道：{channel}\n"
        f"只读目标：{aph.sanitize_text_for_ai(goal, max_chars=240)}\n"
        f"可用检索字段：{json.dumps({k: aph.sanitize_text_for_ai(v, max_chars=40) for k, v in query_fields.items() if v}, ensure_ascii=False)}\n"
        f"已学导航提示：{json.dumps(playbook_hints, ensure_ascii=False)[:400]}\n"
        f"当前 URL：{obs.get('url', '')}\n"
        f"弹窗状态：{obs.get('has_modal', False)} | {aph.sanitize_text_for_ai(str(obs.get('modal_text') or ''), max_chars=300)}\n"
        f"页面正文：{aph.sanitize_text_for_ai(str(obs.get('body_text') or ''), max_chars=1400)}\n"
        f"后台接口捕获片段：{json.dumps([aph.sanitize_text_for_ai(s, max_chars=600) for s in api_snippets[-3:]], ensure_ascii=False)}\n"
        f"最近步骤：{json.dumps(history[-6:], ensure_ascii=False)}\n"
        f"可见交互控件：{json.dumps(compact_elements, ensure_ascii=False)}"
    )
    return asc.call_unified_json(
        prompt,
        {"type": "object", "properties": {"action": {"type": "string"}}, "required": ["action"]},
        image_path=som_screenshot if (som_screenshot and som_screenshot.is_file()) else None,
        complexity="standard",
        env=env,
        timeout_seconds=timeout,
        diag_tag="muse_portal_read",
    )


class MusePortalReader:
    """Universal Muse visual/DOM read-only browser agent with L0 trajectory distillation."""

    def __init__(
        self,
        *,
        profile_key: str,
        session_mgr: sm.SessionManager | None = None,
        artifact_dir: Path | None = None,
        download_dir: Path | None = None,
        playbook_store_path: Path | None = None,
        playbook_md_path: Path | None = None,
        planner_fn: Callable[..., dict[str, Any] | None] | None = None,
        login_fn: Callable[[str, str], dict[str, Any]] | None = None,
        env: Mapping[str, str] = os.environ,
    ) -> None:
        self.profile_key = str(profile_key or "web_portal").strip()
        self.read_playbook_key = f"{self.profile_key}:read"
        self.sessions = session_mgr or sm.SessionManager()
        self.artifact_dir = artifact_dir or self.sessions.artifacts_dir
        self.download_dir = download_dir or (
            Path(env.get("LEGAL_CASES_DIR", str(Path.home() / "LegalCases"))).expanduser()
            / "来件归档"
            / "网页自动提取"
        )
        self.playbook_store_path = playbook_store_path
        self.playbook_md_path = playbook_md_path
        self.planner_fn = planner_fn
        self.login_fn = login_fn
        self.env = env
        self.preferences = mr.load_portal_preferences()

    def _try_silent_login(self, portal_url: str) -> dict[str, Any]:
        if self.login_fn is not None:
            return self.login_fn(self.profile_key, portal_url)
        builtin_adapters: dict[str, tuple[str, str]] = {
            "petition_guangdong": ("petition", "guangdong"),
            "petition_shenzhen": ("petition", "shenzhen"),
            "petition_national": ("petition", "national"),
            "12315": ("12315", ""),
            "gd_ysqgk": ("gd_ysqgk", ""),
            "court_online": ("court_online", ""),
            "womail": ("womail", ""),
        }
        if self.profile_key in builtin_adapters:
            try:
                import channel_adapters as ca
                import channel_login

                ch_name, reg_name = builtin_adapters[self.profile_key]
                adapter = ca.get_adapter(ch_name, region=reg_name, session_mgr=self.sessions)
                res = channel_login.login(
                    adapter,
                    allow_human_fallback=False,
                    allow_web_takeover=False,
                )
                if res.get("status") == "AUTH_OK" or res.get("ok"):
                    return {**res, "ok": True, "status": "AUTH_OK"}
            except Exception:
                pass
        import portal_login as pl

        run_env = dict(self.env)
        run_env["ADVISOR_AUTONOMOUS_MODE"] = "1"
        return pl.smart_login_url(
            self.profile_key,
            portal_url,
            session_mgr=self.sessions,
            timeout=90,
            env=run_env,
            allow_human_fallback=False,
            allow_web_takeover=False,
        )

    def _try_replay_distilled_read_steps(
        self,
        page: Any,
        *,
        portal_url: str,
        policy: ReadOnlyPolicyGate,
        query_fields: Mapping[str, str],
    ) -> list[dict[str, Any]]:
        pb = pp.get_distilled_playbook(
            self.read_playbook_key,
            portal_url=portal_url,
            store_path=self.playbook_store_path,
        )
        replayed: list[dict[str, Any]] = []
        for step in pb.get("distilled_steps") or []:
            if not isinstance(step, dict) or step.get("in_modal"):
                break
            observed = {"selector": step.get("selector")}
            handle = None
            if str(step.get("action")).lower() == "click":
                handle, observed, _ = _resolve_click(page, observed, step)
            verdict = policy.evaluate(step, target_el=observed)
            if verdict["decision"] != "allow":
                break
            ok, msg = war._execute_atomic_action(
                page,
                step,
                observed,
                click_handle=handle,
                field_values=query_fields,
                upload_map={},
            )
            if not ok:
                break
            replayed.append({**step, "tier": "L0_REPLAY", "result": msg})
        return replayed

    def run_on_page(
        self,
        page: Any,
        *,
        portal_url: str,
        goal: str,
        query_fields: Mapping[str, str] | None = None,
        max_steps: int = 12,
        replay_distilled: bool = True,
        packet_observer: Any | None = None,
    ) -> dict[str, Any]:
        """Execute the Muse read-only loop on an open Playwright page."""
        import portal_packet_observer as ppo

        policy = ReadOnlyPolicyGate()
        qfields = {str(k): str(v) for k, v in (query_fields or {}).items() if str(v or "").strip()}
        trajectory: list[dict[str, Any]] = []
        modals_handled: list[dict[str, Any]] = []
        pkt_obs = packet_observer or ppo.PortalPacketObserver(page)
        pkt_obs.attach(page)
        api_snippets: list[str] = list(pkt_obs.reply_snippets(limit=5))
        downloaded_files: list[str] = []
        playbook_hints = pp.get_runtime_hints(self.read_playbook_key, store_path=self.playbook_store_path)

        raw_ctx_pages = getattr(getattr(page, "context", None), "pages", None)
        initial_pages = set(raw_ctx_pages) if isinstance(raw_ctx_pages, (list, tuple)) and raw_ctx_pages else {page}

        def _on_response(resp: Any) -> None:
            try:
                if resp.status != 200:
                    return
                ct = str((resp.headers or {}).get("content-type") or "").lower()
                if "json" not in ct:
                    return
                data = resp.json()
                raw_s = json.dumps(data, ensure_ascii=False)
                if len(raw_s) >= 80 and any(
                    kw in raw_s
                    for kw in ("处理意见", "答复", "办结", "意见书", "reply", "opinion", "result", "content", "诉求")
                ):
                    api_snippets.append(raw_s[:1500])
            except Exception:
                pass

        def _on_download(dl: Any) -> None:
            try:
                raw_name = Path(str(dl.suggested_filename or "portal_reply.pdf")).name
                clean_name = re.sub(r"[^\w.\u4e00-\u9fff()（）〔〕-]", "_", raw_name).strip("._") or "portal_reply.pdf"
                if Path(clean_name).suffix.lower() not in _SAFE_DOWNLOAD_EXTS:
                    return
                self.download_dir.mkdir(parents=True, exist_ok=True)
                dest = self.download_dir / f"{int(time.time())}_{clean_name}"
                dl.save_as(str(dest))
                if dest.is_file() and dest.stat().st_size > 0:
                    os.chmod(dest, 0o444)
                    downloaded_files.append(str(dest))
            except Exception:
                pass

        try:
            page.on("response", _on_response)
            page.on("download", _on_download)
        except Exception:
            pass

        obs0 = war.extract_page_elements_with_modal(page)
        if _looks_signed_out(obs0, getattr(page, "url", portal_url)):
            return {
                "ok": False,
                "status": "AUTH_REQUIRED",
                "profile_key": self.profile_key,
                "portal_url": portal_url,
                "login_spec": f"web:{self.profile_key}|{portal_url}",
            }

        if replay_distilled:
            trajectory.extend(
                self._try_replay_distilled_read_steps(
                    page,
                    portal_url=portal_url,
                    policy=policy,
                    query_fields=qfields,
                )
            )

        last_shot = self.artifact_dir / f"{self.profile_key}_read_none.png"
        planner = self.planner_fn or _default_read_planner

        for step_idx in range(1, max(2, min(25, int(max_steps))) + 1):
            next_page = war._sync_foreground_page(page, initial_pages)
            if next_page is not page:
                page = next_page
                pkt_obs.attach(page)
                try:
                    page.on("response", _on_response)
                    page.on("download", _on_download)
                except Exception:
                    pass
            for snip in pkt_obs.reply_snippets(limit=5):
                if snip not in api_snippets:
                    api_snippets.append(snip)
            obs = war.extract_page_elements_with_modal(page)
            if _looks_signed_out(obs, getattr(page, "url", portal_url)):
                return {
                    "ok": False,
                    "status": "AUTH_REQUIRED",
                    "profile_key": self.profile_key,
                    "portal_url": portal_url,
                    "login_spec": f"web:{self.profile_key}|{portal_url}",
                }
            last_shot = war._capture_step_screenshot(page, self.artifact_dir, self.profile_key, f"read_s{step_idx}")

            # Zero-token safe modal dismissal fast-path
            fast_modal = None
            if obs.get("has_modal") and obs.get("modal_text"):
                l0 = pp.match_learned_modal_action(
                    self.read_playbook_key,
                    str(obs["modal_text"]),
                    list(obs.get("modal_buttons") or []),
                    store_path=self.playbook_store_path,
                )
                if l0 and not READONLY_FORBIDDEN_CONTROL_RE.search(l0["button_text"]):
                    fast_modal = l0["button_text"]
                else:
                    l1 = mr.match_l1_modal_rule(
                        self.profile_key,
                        str(obs["modal_text"]),
                        list(obs.get("modal_buttons") or []),
                        self.preferences,
                    )
                    if l1 and not READONLY_FORBIDDEN_CONTROL_RE.search(l1["button_text"]):
                        fast_modal = l1["button_text"]

            if fast_modal:
                plan = modal_button_plan(obs, fast_modal)
            else:
                with tempfile.TemporaryDirectory() as img_dir:
                    som_shot = war._model_screenshot(page, obs.get("elements") or [], Path(img_dir) / "read_som.png")
                    plan = planner(
                        channel=self.profile_key,
                        goal=goal,
                        obs=obs,
                        som_screenshot=som_shot,
                        query_fields=qfields,
                        history=trajectory,
                        api_snippets=api_snippets,
                        playbook_hints=playbook_hints,
                        env=self.env,
                    )

            if not isinstance(plan, dict):
                break
            act = str(plan.get("action") or "").strip().lower()
            if act == "auth_required":
                return {
                    "ok": False,
                    "status": "AUTH_REQUIRED",
                    "profile_key": self.profile_key,
                    "portal_url": portal_url,
                    "login_spec": f"web:{self.profile_key}|{portal_url}",
                }
            if act == "not_found":
                return {
                    "ok": False,
                    "status": "NOT_FOUND",
                    "profile_key": self.profile_key,
                    "portal_url": portal_url,
                    "note": str(plan.get("reason") or "未在当前平台列表查到匹配答复记录"),
                    "screenshot": str(last_shot),
                }
            if act == "done_extracted":
                reply_content = str(plan.get("reply_content") or "").strip()
                if len(reply_content) < 8 and api_snippets:
                    reply_content = api_snippets[-1][:900]
                if len(reply_content) >= 8 or downloaded_files:
                    learned = False
                    if trajectory:
                        try:
                            res_pb = pp.record_successful_trajectory(
                                self.read_playbook_key,
                                portal_url=portal_url,
                                goal=goal,
                                steps=trajectory,
                                modals_handled=modals_handled,
                                store_path=self.playbook_store_path,
                                md_path=self.playbook_md_path,
                            )
                            learned = not bool(res_pb.get("skipped"))
                        except Exception:
                            learned = False
                    return {
                        "ok": True,
                        "status": "EXTRACTED",
                        "profile_key": self.profile_key,
                        "portal_url": portal_url,
                        "organ": str(plan.get("organ") or "").strip(),
                        "doc_no": str(plan.get("doc_no") or "").strip(),
                        "reply_date": str(plan.get("reply_date") or "").strip()[:10],
                        "matter_summary": str(plan.get("matter_summary") or "").strip(),
                        "reply_content": reply_content[:1200],
                        "downloaded_files": downloaded_files,
                        "screenshot": str(last_shot),
                        "trajectory": trajectory,
                        "learned_playbook": learned,
                    }
                trajectory.append({"step": step_idx, "action": "done_extracted_rejected", "result": "答复正文为空，继续展开详情"})
                continue

            target_el, observed_selector, handle, point = war._step_target(page, obs, plan, act)
            verdict = policy.evaluate(plan, target_el=target_el, modal_text=str(obs.get("modal_text") or ""))
            if verdict["decision"] != "allow":
                trajectory.append(
                    {
                        "step": step_idx,
                        "action": act,
                        "target_label": str(plan.get("target_label") or ""),
                        "ok": False,
                        "result": verdict["reason"],
                    }
                )
                continue

            ok, exec_msg = war._execute_atomic_action(
                page,
                plan,
                target_el,
                click_handle=handle,
                opaque_point=point,
                field_values=qfields,
                upload_map={},
            )
            try:
                page.wait_for_timeout(900)
            except Exception:
                pass
            lbl = str((target_el or {}).get("text") or plan.get("target_label") or "").strip()
            in_modal = bool((target_el or {}).get("in_modal") or obs.get("has_modal"))
            trajectory.append(
                {
                    "step": step_idx,
                    "action": act,
                    "selector": observed_selector,
                    "target_label": lbl,
                    "field_key": str(plan.get("field_key") or ""),
                    "in_modal": in_modal,
                    "is_final_submit": False,
                    "ok": ok,
                    "result": exec_msg,
                }
            )
            if ok and in_modal and act == "click" and lbl:
                modals_handled.append(
                    {"modal_marker": str(obs.get("modal_text") or "")[:36], "button_text": lbl, "tier": "L2"}
                )

        return {
            "ok": False,
            "status": "INCOMPLETE",
            "profile_key": self.profile_key,
            "portal_url": portal_url,
            "downloaded_files": downloaded_files,
            "screenshot": str(last_shot),
            "trajectory": trajectory,
        }

    def fetch_and_extract(
        self,
        *,
        portal_url: str,
        goal: str,
        query_fields: Mapping[str, str] | None = None,
        max_steps: int = 12,
        auto_login: bool = True,
    ) -> dict[str, Any]:
        """Open persistent browser context, run silent adaptive login if needed, and extract reply."""
        validate_public_portal_url(portal_url)
        from playwright.sync_api import sync_playwright

        def _attempt_once() -> dict[str, Any]:
            chrome_bin = sm.resolve_chromium_bin()
            with self.sessions.profile_lock(self.profile_key) as prof, sync_playwright() as pw:
                ctx = pw.chromium.launch_persistent_context(
                    user_data_dir=str(prof),
                    executable_path=chrome_bin,
                    user_agent=sm.DESKTOP_USER_AGENT,
                    args=sm.DESKTOP_CHROMIUM_ARGS,
                    headless=True,
                    accept_downloads=True,
                    viewport={"width": 1366, "height": 920},
                )
                try:
                    import portal_packet_observer as ppo

                    install_public_url_guard(ctx)
                    pkt_obs = ppo.PortalPacketObserver(ctx)
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    page.set_default_timeout(30000)
                    self.sessions.restore_browser(ctx, self.profile_key)
                    page.goto(portal_url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(2000)
                    res = self.run_on_page(
                        page,
                        portal_url=portal_url,
                        goal=goal,
                        query_fields=query_fields,
                        max_steps=max_steps,
                        packet_observer=pkt_obs,
                    )
                    if res.get("ok"):
                        self.sessions.save_session_state(self.profile_key, ctx, page.url)
                    return res
                finally:
                    ctx.close()

        first = _attempt_once()
        if first.get("status") == "AUTH_REQUIRED" and auto_login:
            login_res = self._try_silent_login(portal_url)
            if login_res.get("status") == "AUTH_OK":
                return _attempt_once()
        return first


def _compute_remedy_deadlines(kind: str, base_date_str: str, today: dt.date) -> list[str]:
    start = base_date_str if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", str(base_date_str or "")) else today.isoformat()
    notes: list[str] = []
    if kind == "petition_reply":
        try:
            dl30 = ld.deadline_for("petition_review", start)
            due30 = ld.stored_dates(dl30)["due"]
            notes.append(f"信访复查 30 日截止 {due30}（自收到书面意见起算）")
        except Exception:
            pass
    try:
        dl60 = ld.custom_deadline(dt.date.fromisoformat(start), 60, "natural", who="owner", reconsideration=True)
        due60 = ld.stored_dates(dl60)["due"]
        notes.append(f"如涉具体行政行为不服，行政复议 60 日参考截止 {due60}")
    except Exception:
        pass
    return notes


def _generate_substantive_advice(
    task: Mapping[str, Any],
    extracted: Mapping[str, Any],
    posture: str,
    deadline_notes: list[str],
    *,
    env: Mapping[str, str] = os.environ,
) -> str:
    reply_text = str(extracted.get("reply_content") or "").strip()
    organ = str(extracted.get("organ") or task.get("target_organ") or "答复机关").strip()
    matter = str(extracted.get("matter_summary") or task.get("raw_signal") or "").strip()

    ai_off = str(env.get("AI_SMS_TRIAGE", "on")).strip().lower() in {"0", "false", "off", "no"}
    if not ai_off and reply_text:
        prompt = (
            "你是当事人的实名私人法律顾问。我们刚通过 Muse 网页代理自动拉取到行政机关的线上答复原文，"
            "请直接给出简明、犀利、可执行的法律研判（只返回 JSON）：\n"
            '{"conclusion_digest":"不超过85字概括对方实质结论与是否存在偷换概念/推诿/漏答",'
            '"next_step_advice":"1到2句具体下一步行动建议（如申请信访复查、提行政复议、补调证据或结案归档，并直接问委托人是否现在起草）"}\n'
            f"答复机关：{aph.sanitize_text_for_ai(organ, max_chars=50)}\n"
            f"事项线索：{aph.sanitize_text_for_ai(matter, max_chars=160)}\n"
            f"初筛姿态：{posture}\n"
            f"救济期限：{'; '.join(deadline_notes)}\n"
            f"答复原文：{aph.sanitize_text_for_ai(reply_text, max_chars=1000)}"
        )
        parsed = asc.call_unified_json(
            prompt,
            {"type": "object", "properties": {"conclusion_digest": {"type": "string"}, "next_step_advice": {"type": "string"}}},
            complexity="standard",
            env=env,
            timeout_seconds=25,
            diag_tag="muse_portal_advise",
        )
        if isinstance(parsed, dict) and str(parsed.get("next_step_advice") or "").strip():
            digest = str(parsed.get("conclusion_digest") or "").strip() or reply_text[:95]
            adv = str(parsed.get("next_step_advice") or "").strip()
            return f"• 答复要点：{digest}\n• 顾问建议：{adv}"

    short_reply = re.sub(r"\s+", " ", reply_text)[:110]
    if posture == "blank":
        adv = "平台显示办结但未见实质书面理由，切勿点满意度评价；建议立即向同级信访督查或上一级机关提空白办结督办/复查，需要我现在起草吗？"
    elif posture == "evasive":
        adv = "对方答复存在推诿改投或偷换诉求倾向，切勿点满意度评价；建议针对遗漏核心诉求在期限内提复查或行政复议，需要我现在起草吗？"
    else:
        adv = "核对完毕前请勿点击满意度评价；如对认定事实或处理结论不服，我可以直接按上述救济期限为你起草复查或行政复议申请书。"
    return f"• 答复要点：{short_reply}\n• 顾问建议：{adv}"


def execute_closed_loop_portal_intake(
    task: Mapping[str, Any],
    *,
    reader: MusePortalReader | None = None,
    case_store: cs.CaseStateStore | None = None,
    bridge_state: dict[str, Any] | None = None,
    resume_file: Path | None = None,
    today: dt.date | None = None,
    env: Mapping[str, str] = os.environ,
) -> dict[str, Any]:
    """Run end-to-end Muse portal read -> archive -> statutory deadline -> advisor card (or 1-tap login resume)."""
    ref_day = today or dt.datetime.now(ld.TZ).date()
    portal_url = str(task.get("target_url") or "").strip()
    profile_key = str(task.get("profile_key") or ls.profile(portal_url)).strip()
    portal_label = str(task.get("portal_label") or ls.site_name(portal_url)).strip()
    organ = str(task.get("target_organ") or portal_label).strip()
    sub_date = str(task.get("submitted_date") or "").strip()
    qcode = str(task.get("query_code") or "").strip()
    goal = str(task.get("goal") or "").strip()
    kind = str(task.get("kind") or "official_reply").strip()

    eff_reader = reader or MusePortalReader(profile_key=profile_key, env=env)
    read_res = eff_reader.fetch_and_extract(
        portal_url=portal_url,
        goal=goal,
        query_fields={"query_code": qcode, "keyword": organ},
    )

    if read_res.get("status") == "EXTRACTED":
        eff_organ = str(read_res.get("organ") or organ).strip()
        reply_date = str(read_res.get("reply_date") or "").strip()
        reply_content = str(read_res.get("reply_content") or "").strip()
        matter = str(read_res.get("matter_summary") or (f"{sub_date} 提交事项" if sub_date else "线上反映事项")).strip()
        posture = mp.compare(matter, reply_content) if reply_content else "blank"
        dl_notes = _compute_remedy_deadlines(kind, reply_date or ref_day.isoformat(), ref_day)
        advice_block = _generate_substantive_advice(task, read_res, posture, dl_notes, env=env)

        store = case_store
        if store is None:
            try:
                store = cs.CaseStateStore()
            except Exception:
                store = None
        if store is not None:
            try:
                ceb.ingest_watch_events(
                    store,
                    replies=[
                        {
                            "from": eff_organ,
                            "subject": f"{eff_organ}处理意见（{matter[:40]}）",
                            "summary": reply_content[:240],
                            "date": reply_date or ref_day.isoformat(),
                            "case_ref": qcode or str(read_res.get("doc_no") or ""),
                        }
                    ],
                    bounces=[],
                    petition_alerts=[],
                    consumer12315_alerts=[],
                    sms_alerts=[],
                    today=ref_day,
                    dry_run=False,
                )
            except Exception:
                pass

        lines = [
            f"**已自动查收平台答复 · {eff_organ}**",
            f"• 事项：{matter[:72]}" + (f"（{read_res['doc_no']}）" if read_res.get("doc_no") else ""),
            advice_block,
        ]
        if dl_notes:
            lines.append(f"• 法定期限：{'；'.join(dl_notes)}")
        return {
            "ok": True,
            "status": "EXTRACTED",
            "advisor_card": "\n".join(lines),
            "downloaded_files": list(read_res.get("downloaded_files") or []),
            "reply_markup": None,
            "extracted": read_res,
        }

    if read_res.get("status") == "AUTH_REQUIRED":
        dl_notes = _compute_remedy_deadlines(kind, ref_day.isoformat(), ref_day)
        login_spec = f"web:{profile_key}|{portal_url}"
        builtin_login_channels = {
            "petition_guangdong": "petition:guangdong",
            "petition_shenzhen": "petition:shenzhen",
            "petition_national": "petition:national",
            "12315": "12315",
            "gd_ysqgk": "gd_ysqgk",
            "court_online": "court_online",
            "womail": "womail",
        }
        btn_spec = builtin_login_channels.get(profile_key, login_spec)
        reply_markup = None
        try:
            import telegram_agy_bridge as bridge

            resume_prompt = (
                f"请使用 python3 scripts/advisor_ops.py portal-read --channel \"{profile_key}\" --url \"{portal_url}\" "
                f"--organ \"{organ}\" --date-hint \"{sub_date}\" "
                + (f"--query-code \"{qcode}\" " if qcode else "")
                + f"--goal \"{goal}\" 自动读取{organ}的最新答复原文、归档入卷并给出法律顾问建议。"
            )
            bridge.save_post_login_resume(btn_spec, resume_prompt, resume_file=resume_file)
            kb = bridge.build_login_inline_keyboard(btn_spec, state=bridge_state)
            if not kb.get("inline_keyboard"):
                import chat_login as _cl

                kb = _cl.retry(btn_spec, resume_prompt, portal_label)
                if kb.get("inline_keyboard"):
                    kb["inline_keyboard"][0][0]["text"] = f"🔐 点我开始登录（{portal_label}）"
            if kb.get("inline_keyboard"):
                reply_markup = kb
        except Exception:
            reply_markup = None

        matter_desc = f"{sub_date} 反映的事项" if sub_date else "你反映的事项"
        lines = [
            f"收到答复通知 · {organ}",
            f"• 动态：{organ}已对{matter_desc}出具处理意见（平台：{portal_label}）。",
        ]
        if dl_notes:
            lines.append(f"• 救济期限预估：{'；'.join(dl_notes)}")
        if reply_markup:
            lines.append(
                "• 顾问把关：核对意见书全文前请勿点击「满意度评价」。该平台登录态已过期，点下方按钮扫一次粤信签，我会自动打开平台读取处理意见原文、入卷算期并给出下一步建议。"
            )
        else:
            lines.append(
                f"• 顾问把关：核对意见书全文前请勿点击「满意度评价」。该平台登录态已过期，直接回复「登录{portal_label}」我来打开扫码登录页，登好后会自动读取处理意见原文、入卷算期并给出下一步建议。"
            )
        return {
            "ok": False,
            "status": "AUTH_REQUIRED",
            "advisor_card": "\n".join(lines),
            "downloaded_files": [],
            "reply_markup": reply_markup,
            "login_spec": btn_spec,
        }

    return {
        "ok": False,
        "status": str(read_res.get("status") or "INCOMPLETE"),
        "advisor_card": "",
        "downloaded_files": list(read_res.get("downloaded_files") or []),
        "reply_markup": None,
        "extracted": read_res,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Universal Muse read-only portal query & reply extractor")
    ap.add_argument("--url", required=True, help="Official HTTPS portal URL")
    ap.add_argument("--channel", default="", help="Optional profile/channel override")
    ap.add_argument("--goal", default="", help="Read-only extraction goal")
    ap.add_argument("--organ", default="", help="Target answering organ hint")
    ap.add_argument("--query-code", default="", help="Optional receipt / query code")
    ap.add_argument("--date-hint", default="", help="Optional YYYY-MM-DD submission date hint")
    ap.add_argument("--max-steps", type=int, default=12)
    args = ap.parse_args(argv)

    prof = args.channel.strip() or ls.profile(args.url)
    hints = [x for x in (args.organ.strip(), args.date_hint.strip(), args.query_code.strip()) if x]
    eff_goal = args.goal.strip() or (
        f"在平台只读进入个人诉求/信访/申请记录列表，定位（{' / '.join(hints) or '最新已答复记录'}）详情并完整提取答复正文；严禁点击评价或提交。"
    )
    reader = MusePortalReader(profile_key=prof)
    res = reader.fetch_and_extract(
        portal_url=args.url.strip(),
        goal=eff_goal,
        query_fields={"query_code": args.query_code.strip(), "keyword": args.organ.strip()},
        max_steps=max(2, min(25, int(args.max_steps))),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
