#!/usr/bin/env python3
"""B-level authority, prior-recipient checks and quota reservation.

The evening planner binds a checked model letter to a live matter during
dispatch. Standalone routine email still requires exact template equality.
All automatic sends go through ApprovalStore and the channel's hard gates.
"""
from __future__ import annotations

import datetime as dt
from email.utils import getaddresses
import json
import os
import re
import unicodedata
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Any, Callable

from approval_web_payload import preview_uploads
from business_content import DuplicateSubmission
from approval_store import ApprovalError
from approval_dispatch import start_dispatch
from io_utils import file_lock
from submission_content import addresses
from autonomy_submission import execution_review_reason, report_review_reason, recheck_matter, supervised_mail

DEFAULT_POLICY_PATH = Path(
    os.environ.get("AUTONOMY_POLICY_FILE", str(Path.home() / ".config/legal-advisor/autonomy.json"))
).expanduser()

ROUTINE_ACTIONS = {"routine_inquiry", "document_request", "blank_closure_inquiry"}
ESTABLISHED_CASE_TIER2_ACTIONS = {
    "info_disclosure_request",
    "deflection_rebuttal_email",
    "procedural_supplement",
}
TIER2_CASE_FOLLOWUP_ACTIONS = ROUTINE_ACTIONS | {"admin_supervision_email"} | ESTABLISHED_CASE_TIER2_ACTIONS
PLAN_A_ACTIONS = (
    {"admin_supervision_email", "samr_12315_report", "evening_petition_dispatch", "hotline_12345_complaint"}
    | ESTABLISHED_CASE_TIER2_ACTIONS
)
ALL_ALLOWED_B_ACTIONS = ROUTINE_ACTIONS | PLAN_A_ACTIONS

# Hard Tier-1 keywords that MUST NEVER be auto-approved under B-level autonomy
# (always require explicit owner review & typed confirmation).
TIER1_FORBIDDEN_KEYWORDS: tuple[str, ...] = (
    "起诉状",
    "答辩状",
    "反诉",
    "管辖权异议",
    "财产保全",
    "行为保全",
    "先予执行",
    "申请执行",
    "强制执行",
    "上诉状",
    "再审",
    "国家赔偿",
    "确认无效",
    "行政复议",
    "申请复议",
    "行政诉讼",
    "民事诉讼",
    "12309",
    "检察监督",
    "抗诉",
    "信访复查",
    "信访复核",
    "复查申请",
    "复核申请",
    "撤诉",
    "撤回起诉",
    "撤回申请",
    "撤回信访",
    "撤回举报",
    "撤回投诉",
    "不再追究",
    "和解协议",
    "调解协议",
    "放弃诉求",
)
LEGAL_TZ = ZoneInfo(os.environ.get("LEGAL_TZ", "Asia/Shanghai"))

BUILTIN_TEMPLATES: dict[str, dict[str, str]] = {
    "routine_inquiry": {
        "subject": "关于{case_ref}办理进度的查询",
        "body": (
            "您好：\n\n"
            "我是{case_ref}的申请人。现就贵单位承办的上述事项，查询当前办理进度、承办部门及预计办结时间。"
            "如已办结，请一并告知办理结果及查询码。请通过电子邮件书面告知。\n\n"
            "此致\n{signer}\n{contact}\n{date}"
        ),
    },
    "document_request": {
        "subject": "关于调取{case_ref}相关文书的申请",
        "body": (
            "您好：\n\n"
            "我是{case_ref}的申请人。请将贵单位已作出的{document_name}电子版发送至本邮箱，"
            "用于本人留存及后续依法维权。请通过电子邮件书面回复。\n\n"
            "此致\n{signer}\n{contact}\n{date}"
        ),
    },
    "blank_closure_inquiry": {
        "subject": "关于核实{case_ref}书面处理意见书的查询",
        "body": (
            "您好：\n\n"
            "我是{case_ref}的申请人。系统显示该事项已由承办单位标注办结，但平台告知内容为空且本人未收到书面处理意见书。"
            "现依法查询该事项是否已作出书面处理意见，请将《信访事项处理意见书》电子版及送达记录回复至本邮箱。\n\n"
            "此致\n{signer}\n{contact}\n{date}"
        ),
    },
}

_REQUIRED_VARS = {
    "routine_inquiry": ("case_ref", "signer", "contact"),
    "document_request": ("case_ref", "document_name", "signer", "contact"),
    "blank_closure_inquiry": ("case_ref", "signer", "contact"),
}


def _now(now: dt.datetime | None = None) -> dt.datetime:
    if now is not None:
        return now.astimezone(LEGAL_TZ) if now.tzinfo else now.replace(tzinfo=LEGAL_TZ)
    return dt.datetime.now(LEGAL_TZ)


def _today(now: dt.datetime | None = None) -> dt.date:
    return _now(now).date()


def _clean_var(value: Any, *, max_len: int = 200) -> str:
    text = re.sub(r"[\r\n]+", " ", str(value or "")).strip()
    return text[:max_len]


def _load_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_policy(path: Path | str | None = None) -> dict[str, Any]:
    policy_path = Path(path) if path else DEFAULT_POLICY_PATH
    if path is None or os.environ.get("LEGAL_ADVISOR_PROFILE_DIR", "").strip():
        try:
            import personal_profile  # noqa: PLC0415

            raw = personal_profile.load_merged_config("autonomy", policy_path)
        except Exception:
            raw = _load_json(policy_path)
    else:
        raw = _load_json(policy_path)
    merged: dict[str, Any] = {
        "version": 1,
        "enabled": False,
        "trial_until": "",
        "channels": ["womail"],
        "actions": sorted(ROUTINE_ACTIONS),
        "allowed_recipient_domains": ["gov.cn"],
        "require_prior_recipient": True,
        "max_per_day": 3,
        "allow_attachments": False,
        "allow_cc_bcc": False,
        "allow_case_verified_mailboxes": False,
        "allow_brokered_tier2": False,
        "templates": {},
    }
    merged.update(raw)
    # Normalize list fields.
    for key in ("channels", "actions", "allowed_recipient_domains"):
        value = merged.get(key)
        if isinstance(value, str):
            merged[key] = [x.strip() for x in value.split(",") if x.strip()]
        elif isinstance(value, (list, tuple)):
            merged[key] = [str(x).strip() for x in value if str(x).strip()]
        else:
            merged[key] = []
    try:
        merged["max_per_day"] = max(0, min(20, int(merged.get("max_per_day", 3))))
    except (TypeError, ValueError):
        merged["max_per_day"] = 3
    return merged


def _templates(policy: dict[str, Any]) -> dict[str, dict[str, str]]:
    configured = policy.get("templates") if isinstance(policy.get("templates"), dict) else {}
    out = dict(BUILTIN_TEMPLATES)
    for action, spec in configured.items():
        if action in ROUTINE_ACTIONS and isinstance(spec, dict) and spec.get("subject") and spec.get("body"):
            out[action] = {"subject": str(spec["subject"]), "body": str(spec["body"])}
    return out


def render_payload(payload: dict[str, Any], policy: dict[str, Any] | None = None) -> dict[str, Any]:
    """Render the fixed B-level body; any caller-supplied subject/body is ignored."""
    policy = policy or load_policy()
    action = str(payload.get("action_class") or "").strip()
    if action not in ROUTINE_ACTIONS:
        return payload
    template = _templates(policy)[action]
    values = {
        "case_ref": _clean_var(payload.get("case_ref")),
        "document_name": _clean_var(payload.get("document_name")),
        "signer": _clean_var(payload.get("signer")),
        "contact": _clean_var(payload.get("contact")),
        "date": _clean_var(payload.get("date")) or _today().isoformat(),
    }
    for key in _REQUIRED_VARS[action]:
        if not values.get(key):
            raise ValueError(f"B 级动作缺少必填字段：{key}")
    try:
        subject = template["subject"].format(**values)
        body = template["body"].format(**values)
    except KeyError as exc:
        raise ValueError(f"B 级模板缺少变量：{exc}") from exc
    rendered = dict(payload)
    rendered["subject"] = subject
    rendered["body"] = body
    rendered["autonomy_template"] = action
    return rendered


def _recipient_domain_ok(recipient: str, allowed_domains: list[str]) -> bool:
    addr = (recipient or "").strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", addr):
        return False
    domain = addr.rsplit("@", 1)[1]
    return any(domain == d.lower().lstrip(".") or domain.endswith("." + d.lower().lstrip(".")) for d in allowed_domains)


def _womail_sent_items_has_recipient(target: str) -> bool:
    """Check WoMail Sent Items via read-only IMAP for earlier official sends outside ApprovalStore."""
    if not (os.environ.get("WOMAIL_SMTP_USER", "").strip() and os.environ.get("WOMAIL_SMTP_AUTH_CODE", "").strip()):
        return False
    try:
        import channel_adapters as ca  # noqa: PLC0415

        res = ca.WoMailAdapter().check_sent_messages(lookback_count=80)
        if not res.get("ok"):
            return False
        for msg in res.get("messages") or []:
            to_field = str(msg.get("to") or "").lower()
            if any(addr == target for _, addr in getaddresses([to_field])):
                return True
    except Exception:
        return False
    return False


def _prior_recipient(
    recipient: str,
    store: Any,
    policy: dict[str, Any] | None = None,
) -> bool:
    target = recipient.strip().lower()
    if policy:
        for allowed in policy.get("verified_prior_recipients") or []:
            if str(allowed).strip().lower() == target:
                return True
    try:
        records = store.list_records()
    except Exception:
        records = []
    for rec in records:
        if (rec.get("channel"), rec.get("status")) != ("womail", "SUBMITTED"):
            continue
        payload = rec.get("payload") or {}
        for item in addresses(payload, "to"):
            if str(item).strip().lower() == target:
                return True
    if not policy or policy.get("check_womail_sent_items", True):
        if _womail_sent_items_has_recipient(target):
            return True
    return False


_EMAIL_TOKEN_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24}")


def _active_real_name_case(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Resolve an active real-name case from CaseStateStore when case_id is provided."""
    cid = str(payload.get("case_id") or payload.get("case_state_id") or "").strip()
    if not cid:
        return None
    try:
        import case_state as cs

        case = cs.CaseStateStore().get(cid)
    except Exception:
        return None
    if not isinstance(case, dict):
        return None
    if str(case.get("stage") or "").lower() in {"closed", "paused"}:
        return None
    if str(case.get("identity_mode") or "real_name") != "real_name":
        return None
    return case


def _case_has_verified_email(case_obj: dict[str, Any] | None, target: str) -> bool:
    if not isinstance(case_obj, dict):
        return False
    want = target.strip().lower()
    blobs: list[str] = []
    for v in (case_obj.get("case_refs") or {}).values():
        blobs.append(str(v or ""))
    for ev in case_obj.get("events") or []:
        if isinstance(ev, dict):
            blobs.append(str(ev.get("summary") or ""))
    found = {m.lower() for m in _EMAIL_TOKEN_RE.findall("\n".join(blobs))}
    return want in found


def _recipient_authorized(
    recipient: str,
    payload: dict[str, Any],
    store: Any,
    policy: dict[str, Any],
    *,
    active_case: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    target = (recipient or "").strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", target):
        return False, "收件人邮箱格式无效"
    domain_ok = _recipient_domain_ok(target, policy.get("allowed_recipient_domains", []))
    case_verified_enabled = bool(policy.get("allow_case_verified_mailboxes", False))
    case_obj = active_case if active_case is not None else (_active_real_name_case(payload) if case_verified_enabled else None)
    if domain_ok:
        if not policy.get("require_prior_recipient"):
            return True, ""
        if _prior_recipient(target, store, policy):
            return True, ""
        if case_verified_enabled and case_obj is not None and _case_has_verified_email(case_obj, target):
            return True, ""
        return False, "该收件人尚未有成功发送记录，需先人工确认一次"
    if case_verified_enabled and case_obj is not None:
        if _prior_recipient(target, store, policy) or _case_has_verified_email(case_obj, target):
            return True, ""
    return False, "收件人不是授权的官方域名"


def _reserved_on(rec, reserved: str, today: dt.date) -> bool:
    if rec.get("dispatch_started") is False and rec["status"] in {"CANCELLED", "EXPIRED", "REVISION_REQUESTED"}:
        return False
    receipt = rec.get("receipt") or {}
    if rec["status"] in {"CANCELLED", "NEEDS_USER_INPUT"} and receipt.get("not_submitted") is True:
        return False
    if rec["status"] in {"SUBMITTED", "SUBMISSION_UNKNOWN"} and rec.get("committed_at"):
        sent_at = receipt.get("submitted_at")
        timestamp = sent_at if isinstance(sent_at, (int, float)) and sent_at > 0 else rec["committed_at"]
        return dt.datetime.fromtimestamp(timestamp, LEGAL_TZ).date() == today
    # An unresolved dispatch can still finish today, even if its approval TTL has elapsed.
    return reserved <= today.isoformat()


def _sent_today(store: Any, actions: set[str], today: dt.date | None = None) -> int:
    today = today or _today()
    count = 0
    for rec in store.list_records():
        if rec.get("approved_by") == "owner":
            continue
        reserved = (rec.get("autonomy") or {}).get("reserved_day")
        if reserved:
            count += _reserved_on(rec, reserved, today)
        elif rec.get("approved_by") == "autonomy:B" and rec.get("action_class") in actions:
            if rec["status"] in {"SUBMITTED", "SUBMISSION_UNKNOWN"}:
                ts = float(rec.get("committed_at") or 0)
            elif rec["status"] in {"APPROVED", "COMMITTING"}:
                ts = float(rec.get("approved_at") or 0)
            else:
                continue
            count += bool(ts and dt.datetime.fromtimestamp(ts, LEGAL_TZ).date() == today)
    return count


def _extract_file_text_safe(path_str: str) -> str:
    from trusted_files import delivery_copy
    import gate_check as gc

    try:
        with delivery_copy(Path(path_str)) as copy:
            if copy.suffix.lower() in {".txt", ".md", ".json", ".csv"}:
                return copy.read_text(encoding="utf-8", errors="ignore")
            try:
                return str(gc.extract_text(copy) or "")
            except Exception:
                return ""
    except OSError as exc:
        raise ApprovalError("待批材料无法安全读取，请核对原文件。") from exc



_AGENCY_REMEDY_BOILERPLATE_RE = re.compile(
    r"如(?:对|不服|有异议)[^。；\n]{0,60}(?:可|可以|有权)[^。；\n]{0,100}"
    r"(?:行政复议|行政诉讼|民事诉讼|信访复查|信访复核|复查申请|复核申请)[^。；\n]*"
)


def strip_agency_remedy_boilerplate(text: str) -> str:
    """Strip standard statutory remedy-notice footers found in official reply letters."""
    return _AGENCY_REMEDY_BOILERPLATE_RE.sub("", str(text or ""))


def _contains_tier1_keyword(record: dict[str, Any]) -> str | None:
    channel = str(record.get("channel") or "web_portal")
    payload = record.get("payload") or {}
    parts = [str(record.get("summary") or ""), str(record.get("target_label") or ""),
             json.dumps({k: v for k, v in payload.items() if k != "samr_jurisdiction"}, ensure_ascii=False)]
    if payload.get("body_file"):
        parts.append(_extract_file_text_safe(str(payload["body_file"])))
    docs_set: set[str] = {str(fp) for fp in (payload.get("docs") or []) if str(fp).strip()} if isinstance(payload.get("docs"), list) else set()
    seen_files: set[str] = set()
    file_candidates: list[str] = []
    for list_key in ("docs", "attachments"):
        items = payload.get(list_key) or []
        if isinstance(items, list):
            file_candidates.extend(str(fp) for fp in items if str(fp).strip())
    try:
        file_candidates.extend(str(fp) for fp in preview_uploads(channel, payload) if str(fp).strip())
    except Exception:
        pass
    for fp in file_candidates:
        if fp in seen_files:
            continue
        seen_files.add(fp)
        parts.append(Path(fp).name)
        extracted = _extract_file_text_safe(fp)
        if fp not in docs_set:
            extracted = strip_agency_remedy_boilerplate(extracted)
        parts.append(extracted)
    norm_blob = unicodedata.normalize("NFKC", "\n".join(parts))
    compact_blob = re.sub(r"\s+", "", norm_blob)
    for kw in TIER1_FORBIDDEN_KEYWORDS:
        if kw in norm_blob or kw in compact_blob:
            return kw
    return None


def _petition_slot_busy_today(store: Any, current_approval_id: str, today: dt.date) -> bool:
    """Return True if any other petition was already submitted, approved, or pending today (owner priority)."""
    try:
        records = store.list_records()
    except Exception:
        return True
    for rec in records:
        if str(rec.get("channel") or "") != "petition":
            continue
        if str(rec.get("approval_id") or "") == current_approval_id:
            continue
        st = str(rec.get("status") or "")
        if st not in {"PENDING", "APPROVED", "COMMITTING", "SUBMITTED", "SUBMISSION_UNKNOWN"}:
            continue
        ts_raw = rec.get("committed_at") or rec.get("approved_at") or rec.get("created_at") or 0
        try:
            ts = float(ts_raw)
        except (TypeError, ValueError):
            continue
        if ts and dt.datetime.fromtimestamp(ts, LEGAL_TZ).date() == today:
            return True
    return False


def _parse_hhmm(value: str, default: tuple[int, int] = (20, 30)) -> tuple[int, int]:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(value or ""))
    if not m:
        return default
    hh, mm = int(m.group(1)), int(m.group(2))
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return hh, mm
    return default


def evaluate(
    record: dict[str, Any],
    store: Any,
    policy: dict[str, Any] | None = None,
    *,
    now: dt.datetime | None = None,
) -> tuple[bool, str]:
    """Evaluate channel policy. The exact live matter is rechecked under the quota lock."""
    policy = policy or load_policy()
    now_dt = _now(now)
    today = now_dt.date()
    if not policy.get("enabled"):
        return False, "B 级授权未启用"
    trial_until = str(policy.get("trial_until") or "").strip()
    if not trial_until:
        return False, "B 级授权缺少试用截止日"
    try:
        if today > dt.date.fromisoformat(trial_until):
            return False, "B 级试用期已结束"
    except ValueError:
        return False, "B 级试用截止日格式无效"

    channel = str(record.get("channel") or "")
    if channel not in policy.get("channels", []):
        return False, f"渠道 {channel} 不在 B 级授权范围"

    tier1_hit = _contains_tier1_keyword(record)
    if tier1_hit:
        return False, f"命中一档核心司法/复议/复查关键词「{tier1_hit}」，必须由委托人审阅确认"

    payload = record.get("payload") or {}
    action = str(payload.get("action_class") or "")
    if action not in ALL_ALLOWED_B_ACTIONS or action not in policy.get("actions", []):
        return False, "动作类型不在 B 级授权范围"

    review = execution_review_reason(action, payload, record.get("law_check"))
    if review:
        return False, review
    active_case = _active_real_name_case(payload)
    if action in ESTABLISHED_CASE_TIER2_ACTIONS and active_case is None:
        return False, "首次投诉举报信访或未建档新事项须由委托人确认，仅已建档在办实名案件允许二级静默处理"

    if action == "evening_petition_dispatch":
        if channel != "petition":
            return False, "evening_petition_dispatch 仅限 petition 渠道"
        if not (record.get("gate_report") or {}).get("passed"):
            return False, "未通过硬门禁校验"
        if not str(payload.get("target_organ") or payload.get("organ_name") or "").strip():
            return False, "晚间信访须明确受理机关"
        hh, mm = _parse_hhmm(str(policy.get("petition_evening_after") or "20:30"))
        if (now_dt.hour, now_dt.minute) < (hh, mm):
            return False, f"晚间配额投放仅在 {hh:02d}:{mm:02d} 后允许，白天保留给委托人优先使用"
        if _petition_slot_busy_today(store, str(record.get("approval_id") or ""), today):
            return False, "今日已有委托人待批或已提交信访，遵守委托人优先与每日1件配额红线"
    elif action == "hotline_12345_complaint":
        if channel != "hotline12345":
            return False, "hotline_12345_complaint 仅限 hotline12345 渠道"
        if not (record.get("gate_report") or {}).get("passed"):
            return False, "未通过硬门禁校验"
    elif action == "samr_12315_report":
        reason = report_review_reason(channel, record, payload, store)
        if reason:
            return False, reason
    elif channel == "gd_ysqgk" and action in {"info_disclosure_request", "procedural_supplement"}:
        if not (record.get("gate_report") or {}).get("passed"):
            return False, "未通过硬门禁校验"
        if not str(payload.get("target_organ") or payload.get("organ_name") or "").strip():
            return False, "政府信息公开申请须明确受理行政机关"
    elif channel in {"web_portal", "petition_national"} and action in (TIER2_CASE_FOLLOWUP_ACTIONS | {"evening_petition_dispatch"}):
        from login_permissions import official, origin
        if bool(payload.get("anonymous")) or str(payload.get("identity_mode") or "real_name").strip().lower() != "real_name":
            return False, "政务网站实名扩展途径禁止用于匿名请求，须按实名身份授权提交"
        if active_case is None:
            return False, "新政务网站扩展途径仅允许用于已建档在办实名案件的二级跟进，首次新事项须由委托人确认"
        if not (record.get("gate_report") or {}).get("passed"):
            return False, "未通过硬门禁校验"
        portal_url = str(payload.get("portal_url") or ("https://wsxf.gjxfj.gov.cn/" if channel == "petition_national" else "")).strip()
        if not official(origin(portal_url)):
            return False, "自学习网页扩展途径仅限官方 https://*.gov.cn 政务域名"
        if not str(payload.get("target_organ") or payload.get("organ_name") or "").strip():
            return False, "政务网站提交须明确受理行政机关"
        if action == "evening_petition_dispatch":
            hh, mm = _parse_hhmm(str(policy.get("petition_evening_after") or "20:30"))
            if (now_dt.hour, now_dt.minute) < (hh, mm):
                return False, f"晚间配额投放仅在 {hh:02d}:{mm:02d} 后允许，白天保留给委托人优先使用"
    elif supervised_mail(action, payload):
        if channel != "womail":
            return False, f"{action} 仅限 womail 渠道"
        if not (record.get("gate_report") or {}).get("passed"):
            return False, "未通过硬门禁校验"
        if payload.get("bcc"):
            return False, "B 级邮件不得抄送/密送"
        allow_case_cc = bool(policy.get("allow_cc_bcc", False)) and active_case is not None
        allow_case_att = bool(policy.get("allow_attachments", False)) and active_case is not None
        cc_addrs = addresses(payload, "cc")
        if (payload.get("cc") or cc_addrs) and not allow_case_cc:
            return False, "B 级邮件不得抄送/密送"
        if len(cc_addrs) > 2:
            return False, "B 级邮件抄送机关不得超过 2 个"
        if not allow_case_att and ((payload.get("attachments") or []) or (payload.get("docs") or [])):
            return False, "B 级邮件不得携带附件"
        recipients = addresses(payload, "to")
        max_to = 2 if allow_case_cc else 1
        if not recipients or len(recipients) > max_to:
            return False, "B 级邮件只能有一个收件人" if max_to == 1 else "B 级邮件主送机关不得超过 2 个"
        for addr in [*recipients, *cc_addrs]:
            ok_addr, why_addr = _recipient_authorized(addr, payload, store, policy, active_case=active_case)
            if not ok_addr:
                return False, why_addr
    else:
        if channel != "womail":
            return False, "固定模板仅限沃邮箱"
        if payload.get("autonomy_template") != action:
            return False, "B 级邮件必须使用固定模板"
        if payload.get("cc") or payload.get("bcc"):
            return False, "B 级邮件不得抄送/密送"
        if (payload.get("attachments") or []) or (payload.get("docs") or []):
            return False, "B 级邮件不得携带附件"
        recipients = addresses(payload, "to")
        if len(recipients) != 1:
            return False, "B 级邮件只能有一个收件人"
        if not _recipient_domain_ok(recipients[0], policy.get("allowed_recipient_domains", [])):
            return False, "收件人不是授权的官方域名"
        if policy.get("require_prior_recipient") and not _prior_recipient(recipients[0], store, policy):
            return False, "该收件人尚未有成功发送记录，需先人工确认一次"
        try:
            expected = render_payload(payload, policy)
        except ValueError as exc:
            return False, str(exc)
        if payload.get("subject") != expected.get("subject") or payload.get("body") != expected.get("body"):
            return False, "B 级邮件正文/主题与固定模板不一致"

    limit = int(policy.get("max_per_day") or 0)
    if limit <= 0 or _sent_today(store, ALL_ALLOWED_B_ACTIONS, today) >= limit:
        return False, "已达到 B 级每日自动发送上限"
    return True, "符合 B 级授权范围"


def maybe_auto_commit(
    approval_id: str,
    store: Any,
    commit_fn: Callable[[str], dict[str, Any]],
    *,
    policy: dict[str, Any] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Auto-approve and commit only if the narrow B policy allows this exact record."""
    with file_lock(store.store_dir / "autonomy_quota"):
        rec = store.get(approval_id)
        if rec["status"] != "PENDING":
            return {"attempted": False, "allowed": False, "reason": "该待批单已处理"}
        now = _now(now)
        try:
            allowed, reason = evaluate(rec, store, policy, now=now)
            if not allowed or not recheck_matter(rec):
                return {"attempted": False, "allowed": False, "reason": reason if not allowed else "办理记录有变化，先不提交。"}
            store.auto_approve(approval_id, policy="autonomy:B", reserved_day=now.date().isoformat())
            start_dispatch(store, approval_id)
        except ApprovalError as exc:
            return {"attempted": False, "allowed": False, "duplicate": isinstance(exc, DuplicateSubmission), "reason": str(exc)}
    prev_auto_env = os.environ.get("ADVISOR_AUTONOMOUS_MODE")
    os.environ["ADVISOR_AUTONOMOUS_MODE"] = "1"
    try:
        result = commit_fn(approval_id)
    except Exception as exc:
        from adapters.base import PreSubmissionError

        cur = store.get(approval_id)
        if cur["status"] in {"APPROVED", "COMMITTING"}:
            if isinstance(exc, PreSubmissionError):
                cur = store.mark_needs_input(approval_id, str(exc))
            else:
                cur = store.mark_unknown(approval_id, str(exc))
        return {"attempted": True, "allowed": True, "ok": False, "status": cur["status"],
                "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    finally:
        if prev_auto_env is None:
            os.environ.pop("ADVISOR_AUTONOMOUS_MODE", None)
        else:
            os.environ["ADVISOR_AUTONOMOUS_MODE"] = prev_auto_env
    from autonomy_submission import remember_submission
    remember_submission(rec, result)
    return {
        "attempted": True,
        "allowed": True,
        "ok": bool(result.get("ok")),
        "status": result.get("status", ""),
        "result": result,
    }
