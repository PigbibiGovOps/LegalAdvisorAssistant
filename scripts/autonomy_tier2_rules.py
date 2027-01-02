"""Focused Tier-2 autonomy rules and brokered auto-commit helpers."""
from __future__ import annotations

import datetime as dt
import json
import re
import unicodedata
from pathlib import Path
from typing import Any, Callable

SCOPED_TIER2_KEYWORD_EXEMPTIONS: dict[tuple[str, str], frozenset[str]] = {
    ("12309", "procuratorate_procedural_supervision"): frozenset({"12309", "检察监督", "民事诉讼", "行政诉讼", "再审"}),
    ("12309", "procedural_supplement"): frozenset({"12309", "检察监督", "民事诉讼", "行政诉讼", "再审"}),
    ("12309", "blank_closure_inquiry"): frozenset({"12309", "检察监督", "民事诉讼", "行政诉讼", "再审"}),
    ("court_online", "dossier_reading_request"): frozenset({"民事诉讼", "行政诉讼"}),
    ("petition", "petition_review"): frozenset({"信访复查", "复查申请"}),
    ("petition_national", "petition_review"): frozenset({"信访复查", "复查申请"}),
    ("web_portal", "petition_review"): frozenset({"信访复查", "复查申请"}),
    ("womail", "petition_review"): frozenset({"信访复查", "复查申请"}),
}

PROCURATORATE_DISPOSITIVE_RE = re.compile(
    r"(?:提请)?抗诉|申请再审|再审申请|请求再审|撤销原判|依法改判|撤回申诉|撤回监督"
)
COURT_DOSSIER_FORBIDDEN_RE = re.compile(
    r"立案|起诉|上诉|再审|撤诉|撤回|缴费|交费|诉讼费|保全|执行|和解|调解|抗诉|复议"
)

_PROCURATORATE_ACTIONS = frozenset(
    {"procuratorate_procedural_supervision", "procedural_supplement", "blank_closure_inquiry"}
)
_DISCIPLINE_ACTIONS = frozenset({"discipline_supervision", "procedural_supplement", "blank_closure_inquiry"})
_POLICE_ACTIONS = frozenset({"police_supervision", "procedural_supplement", "blank_closure_inquiry"})
_BUSY_PETITION_STATUSES = frozenset({"PENDING", "APPROVED", "COMMITTING", "SUBMITTED", "SUBMISSION_UNKNOWN"})


def scoped_exempt_for(channel: str, action: str, active_case: Any) -> frozenset[str]:
    """Return narrow keyword exemptions only when bound to an established active real-name case."""
    if active_case is None:
        return frozenset()
    return SCOPED_TIER2_KEYWORD_EXEMPTIONS.get((channel, action), frozenset())


def route_discovered_gov_email(
    case_obj: dict[str, Any] | None,
    payload: dict[str, Any],
    target: str,
    domain_ok_fn: Callable[[str, list[str]], bool],
) -> bool:
    """Return True strictly for official @*.gov.cn mailboxes verified in route_discovery."""
    if not isinstance(case_obj, dict):
        return False
    want = target.strip().lower()
    if not domain_ok_fn(want, ["gov.cn"]):
        return False
    cid = str(case_obj.get("case_id") or payload.get("case_id") or payload.get("case_state_id") or "").strip()
    organ = str(payload.get("target_organ") or payload.get("organ_name") or "").strip()
    try:
        import route_discovery as rd  # noqa: PLC0415

        routes = rd.find_routes(case_id=cid, organ=organ)
    except (ImportError, OSError, ValueError, RuntimeError):
        return False
    for item in routes:
        if isinstance(item, dict) and item.get("kind") == "email" and item.get("verified"):
            if str(item.get("email") or "").strip().lower() == want:
                return True
    return False


def case_or_route_mailbox_ok(
    policy: dict[str, Any],
    case_obj: dict[str, Any] | None,
    payload: dict[str, Any],
    target: str,
    *,
    case_verified_fn: Callable[[dict[str, Any] | None, str], bool],
    domain_ok_fn: Callable[[str, list[str]], bool],
) -> bool:
    """Return True when a domain-matched recipient is verified in case state or route_discovery."""
    if case_obj is None:
        return False
    if bool(policy.get("allow_case_verified_mailboxes", False)) and case_verified_fn(case_obj, target):
        return True
    if bool(policy.get("allow_route_discovered_gov_mailboxes", False)):
        return route_discovered_gov_email(case_obj, payload, target, domain_ok_fn)
    return False


def is_petition_quota_record(rec: dict[str, Any], current_approval_id: str) -> bool:
    """Return True when a stored record counts toward the daily 1-new-petition quota."""
    if str(rec.get("channel") or "") != "petition":
        return False
    if str(rec.get("approval_id") or "") == current_approval_id:
        return False
    if str((rec.get("payload") or {}).get("action_class") or "") == "petition_evaluate":
        return False
    return str(rec.get("status") or "") in _BUSY_PETITION_STATUSES


def _collect_record_files(
    channel: str,
    payload: dict[str, Any],
    preview_uploads_fn: Callable[[str, dict[str, Any]], list[Any]],
) -> list[str]:
    candidates: list[str] = []
    for list_key in ("docs", "attachments"):
        items = payload.get(list_key)
        if isinstance(items, list):
            candidates.extend(str(fp) for fp in items if str(fp).strip())
    try:
        candidates.extend(str(fp) for fp in preview_uploads_fn(channel, payload) if str(fp).strip())
    except (OSError, ValueError, RuntimeError, TypeError, AttributeError):
        # Malformed upload_map or preview lookup is best-effort; explicit docs/attachments are still scanned.
        pass
    return list(dict.fromkeys(candidates))


def record_text_blob(
    record: dict[str, Any],
    *,
    extract_file_fn: Callable[[str], str],
    strip_boilerplate_fn: Callable[[str], str],
    preview_uploads_fn: Callable[[str, dict[str, Any]], list[Any]],
) -> tuple[str, str]:
    """Return (NFKC normalized text, whitespace-stripped compact text) for keyword inspection."""
    channel = str(record.get("channel") or "web_portal")
    payload = record.get("payload") or {}
    filtered = {k: v for k, v in payload.items() if k != "samr_jurisdiction"}
    parts = [str(record.get("summary") or ""), str(record.get("target_label") or ""), json.dumps(filtered, ensure_ascii=False)]
    if payload.get("body_file"):
        parts.append(extract_file_fn(str(payload["body_file"])))
    raw_docs = payload.get("docs")
    docs_set = {str(fp) for fp in raw_docs if str(fp).strip()} if isinstance(raw_docs, list) else set()
    for fp in _collect_record_files(channel, payload, preview_uploads_fn):
        parts.append(Path(fp).name)
        extracted = extract_file_fn(fp)
        parts.append(extracted if fp in docs_set else strip_boilerplate_fn(extracted))
    norm_blob = unicodedata.normalize("NFKC", "\n".join(parts))
    return norm_blob, re.sub(r"\s+", "", norm_blob)


def _eval_petition_evaluate(record: dict[str, Any], payload: dict[str, Any], channel: str, active_case: Any) -> tuple[bool, str]:
    if channel != "petition":
        return False, "petition_evaluate 仅限 petition 渠道"
    if active_case is None:
        return False, "信访不满意评价仅允许用于已建档在办实名案件"
    if not (record.get("gate_report") or {}).get("passed"):
        return False, "未通过硬门禁校验"
    rating = str(payload.get("rating") or payload.get("evaluation") or "").strip()
    if rating != "不满意":
        return False, "信访静默评价仅允许对空白/敷衍办结提交「不满意」，绝不允许静默评价「满意」或「基本满意」"
    ref_id = str(payload.get("record_id") or payload.get("petition_no") or payload.get("query_code") or "").strip()
    if not ref_id:
        return False, "信访评价须明确对应记录编号（record_id/petition_no/query_code）"
    return True, ""


def _eval_petition_review_portal(
    record: dict[str, Any],
    payload: dict[str, Any],
    policy: dict[str, Any],
    store: Any,
    active_case: Any,
    now_dt: dt.datetime,
    today: dt.date,
    parse_hhmm: Callable[[str], tuple[int, int]],
    slot_busy_fn: Callable[[Any, str, dt.date], bool],
) -> tuple[bool, str]:
    if active_case is None:
        return False, "信访复查仅允许用于已建档在办实名案件，未建档事项须由委托人确认"
    if not (record.get("gate_report") or {}).get("passed"):
        return False, "未通过硬门禁校验"
    if not str(payload.get("target_organ") or payload.get("organ_name") or "").strip():
        return False, "信访复查须明确原处理机关的上一级复查机关"
    if not str(payload.get("record_id") or payload.get("petition_no") or payload.get("query_code") or "").strip():
        return False, "网上信访平台复查须明确原信访记录编号（record_id/petition_no/query_code）"
    hh, mm = parse_hhmm(str(policy.get("petition_evening_after") or "20:30"))
    if (now_dt.hour, now_dt.minute) < (hh, mm):
        return False, f"晚间配额投放仅在 {hh:02d}:{mm:02d} 后允许，白天保留给委托人优先使用"
    if slot_busy_fn(store, str(record.get("approval_id") or ""), today):
        return False, "今日已有委托人待批或已提交信访，遵守委托人优先与每日1件配额红线"
    return True, ""


def _eval_procuratorate(
    record: dict[str, Any],
    payload: dict[str, Any],
    active_case: Any,
    record_blob_fn: Callable[[dict[str, Any]], tuple[str, str]],
) -> tuple[bool, str]:
    if active_case is None:
        return False, "12309 检察程序监督仅允许用于已建档在办实名案件，未建档新事项须由委托人确认"
    if not (record.get("gate_report") or {}).get("passed"):
        return False, "未通过硬门禁校验"
    organ = str(payload.get("target_organ") or payload.get("organ_name") or "").strip()
    if not organ or "检察" not in organ:
        return False, "12309 检察监督须明确具体受理检察机关"
    norm_blob, compact_blob = record_blob_fn(record)
    m_disp = PROCURATORATE_DISPOSITIVE_RE.search(norm_blob) or PROCURATORATE_DISPOSITIVE_RE.search(compact_blob)
    if m_disp:
        return False, f"命中一档核心检察处分关键词「{m_disp.group(0)}」（抗诉/再审申请/撤回），必须由委托人审阅确认"
    return True, ""


def _eval_supervision_portal(channel: str, record: dict[str, Any], payload: dict[str, Any], active_case: Any) -> tuple[bool, str]:
    label, organ_hint = (
        ("12388 纪检监察二级跟进", "12388 纪检监督须明确受理纪检监察机关")
        if channel == "12388"
        else ("12389 警务督察二级跟进", "12389 警务督察须明确受理公安督察机关")
    )
    if active_case is None:
        return False, f"{label}仅允许用于已建档在办实名案件，首次新举报须由委托人确认"
    if not (record.get("gate_report") or {}).get("passed"):
        return False, "未通过硬门禁校验"
    if not str(payload.get("target_organ") or payload.get("organ_name") or "").strip():
        return False, organ_hint
    return True, ""


def _eval_court_dossier(record: dict[str, Any], payload: dict[str, Any], active_case: Any) -> tuple[bool, str]:
    if active_case is None:
        return False, "法院在线阅卷二级静默仅允许用于已建档在办实名案件"
    if not (record.get("gate_report") or {}).get("passed"):
        return False, "未通过硬门禁校验"
    court_name = str(payload.get("court_name") or payload.get("target_organ") or "").strip()
    case_no = str(payload.get("case_no") or "").strip()
    if not court_name or not case_no:
        return False, "法院在线阅卷申请须明确受案法院（court_name）与具体案号（case_no）"
    summary_and_type = f"{record.get('summary') or ''} {payload.get('summary') or ''} {payload.get('filing_type') or ''}"
    if "阅卷" not in summary_and_type:
        return False, "court_online 二级静默仅限只读在线阅卷申请（须明确标明阅卷事项）"
    m_bad = COURT_DOSSIER_FORBIDDEN_RE.search(summary_and_type)
    if m_bad:
        return False, f"命中一档法院处分/立案/涉费关键词「{m_bad.group(0)}」，必须由委托人审阅确认"
    return True, ""


def _eval_evening_petition(
    record: dict[str, Any],
    payload: dict[str, Any],
    channel: str,
    policy: dict[str, Any],
    store: Any,
    now_dt: dt.datetime,
    today: dt.date,
    parse_hhmm: Callable[[str], tuple[int, int]],
    slot_busy_fn: Callable[[Any, str, dt.date], bool],
) -> tuple[bool, str]:
    if channel != "petition":
        return False, "evening_petition_dispatch 仅限 petition 渠道"
    if not (record.get("gate_report") or {}).get("passed"):
        return False, "未通过硬门禁校验"
    if not str(payload.get("target_organ") or payload.get("organ_name") or "").strip():
        return False, "晚间信访须明确受理机关"
    hh, mm = parse_hhmm(str(policy.get("petition_evening_after") or "20:30"))
    if (now_dt.hour, now_dt.minute) < (hh, mm):
        return False, f"晚间配额投放仅在 {hh:02d}:{mm:02d} 后允许，白天保留给委托人优先使用"
    if slot_busy_fn(store, str(record.get("approval_id") or ""), today):
        return False, "今日已有委托人待批或已提交信访，遵守委托人优先与每日1件配额红线"
    return True, ""


def evaluate_tier2_extension(
    channel: str,
    action: str,
    record: dict[str, Any],
    payload: dict[str, Any],
    policy: dict[str, Any],
    store: Any,
    active_case: Any,
    now_dt: dt.datetime,
    today: dt.date,
    *,
    parse_hhmm: Callable[[str], tuple[int, int]],
    slot_busy_fn: Callable[[Any, str, dt.date], bool],
    record_blob_fn: Callable[[dict[str, Any]], tuple[str, str]],
) -> tuple[bool, str] | None:
    """Evaluate extended Tier-2 channel+action branches; return None if caller should continue."""
    if action == "evening_petition_dispatch":
        return _eval_evening_petition(record, payload, channel, policy, store, now_dt, today, parse_hhmm, slot_busy_fn)
    if action == "petition_evaluate":
        return _eval_petition_evaluate(record, payload, channel, active_case)
    if action == "petition_review" and channel == "petition":
        return _eval_petition_review_portal(record, payload, policy, store, active_case, now_dt, today, parse_hhmm, slot_busy_fn)
    if channel == "12309" and action in _PROCURATORATE_ACTIONS:
        return _eval_procuratorate(record, payload, active_case, record_blob_fn)
    if (channel == "12388" and action in _DISCIPLINE_ACTIONS) or (channel == "12389" and action in _POLICE_ACTIONS):
        return _eval_supervision_portal(channel, record, payload, active_case)
    if channel == "court_online" and action == "dossier_reading_request":
        return _eval_court_dossier(record, payload, active_case)
    return None


def brokered_tier2_allowed(
    channel: str,
    payload: dict[str, Any],
    pol: dict[str, Any],
    *,
    all_allowed_actions: Any,
    active_case_fn: Callable[[dict[str, Any]], Any],
) -> bool:
    """Return True when brokered mode permits Tier-2 auto-commit evaluation for this channel/action."""
    if not (bool(pol.get("allow_brokered_tier2", False)) and bool(pol.get("enabled", False))):
        return False
    if channel not in (pol.get("channels") or []):
        return False
    action = str(payload.get("action_class") or "").strip()
    if action not in all_allowed_actions or action not in (pol.get("actions") or []):
        return False
    return True if action == "samr_12315_report" else (active_case_fn(payload) is not None)


def assert_brokered_court_cleanup(args: Any, error_cls: type[Exception]) -> None:
    """Enforce scoped --court and --keep >= 1 when brokered court-drafts cleanup omits --dry-run."""
    if getattr(args, "dry_run", False):
        return
    scoped_court = str(getattr(args, "court", "") or "").strip()
    scoped_keep = int(args.keep) if getattr(args, "keep", None) is not None else 0
    if not scoped_court or scoped_keep < 1:
        raise error_cls(
            "隔离模式下清理法院立案草稿须同时明确 --court <法院名称> 与 --keep >= 1（或改用 --dry-run 预览）"
        )


def run_tier2_auto_commit(
    res: dict[str, Any],
    payload: dict[str, Any],
    channel: str,
    store: Any,
    pol: dict[str, Any],
    *,
    brokered: bool,
    tier2_allowed: bool,
    autopol_mod: Any,
    commit_fn: Callable[[str], dict[str, Any]],
    on_ok_fn: Callable[[Any, str, dict[str, Any]], Any],
    notify_fn: Callable[..., Any],
    notify_telegram: bool,
) -> dict[str, Any]:
    """Run shared Tier-2 auto-commit evaluation, completion bookkeeping, and notification."""
    out = dict(res)
    eligible = (
        (not brokered or tier2_allowed)
        and bool(out.get("approval_id"))
        and str(payload.get("action_class") or "") in autopol_mod.ALL_ALLOWED_B_ACTIONS
    )
    if eligible:
        auto = autopol_mod.maybe_auto_commit(str(out["approval_id"]), store, commit_fn, policy=pol)
        out["autonomy"] = auto
        if auto.get("attempted"):
            out["auto_sent"] = True
            out["silent_autonomy"] = True
            out["status"] = auto.get("status") or "AUTO_SEND_FAILED"
            out["ok"] = bool(auto.get("ok"))
            result = auto.get("result") or {}
            out["receipt"] = result.get("receipt") or result
            if out["ok"]:
                on_ok_fn(store, str(out["approval_id"]), result)
    if out.get("auto_sent"):
        notify_fn(out, payload, channel, notify_telegram=notify_telegram)
    return out
