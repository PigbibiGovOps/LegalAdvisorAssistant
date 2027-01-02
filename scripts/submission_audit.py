#!/usr/bin/env python3
"""Post-submit receipt reconciliation, fail-loud alert formatting, and read-only audit CLI."""
from __future__ import annotations

import os
import re
import time
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

from submission_content import addresses
from submission_review import (
    _ysqgk_cfg,
    extract_page_organ,
    first_str,
    organ_from_payload,
    organ_matches_expected,
    record_check,
    review_pre_submit_target,
    submap,
    ysqgk_url_uid,
)


def _check_ysqgk_live_row(
    receipt_no: str, expected_organ: str, expected_uid: str,
    live_rows: Sequence[Mapping[str, Any]] | None, unit_map: Sequence[tuple[str, str]],
    checks: list[str], mismatches: list[str],
) -> str:
    if live_rows is None or not receipt_no:
        return ""
    matched = next((r for r in live_rows if first_str(r, "apply_no") == receipt_no), None)
    live_organ = first_str(matched, "organ")
    if live_organ and expected_organ:
        record_check(
            organ_matches_expected(live_organ, expected_organ, expected_uid, unit_map),
            "portal_live_readback_match",
            f"平台实时回查显示受理机关为「{live_organ}」，与目标机关「{expected_organ}」不一致。",
            checks, mismatches,
        )
    return live_organ


def _review_ysqgk_receipt(
    payload: Mapping[str, Any], receipt: Mapping[str, Any], page_text: str,
    live_rows: Sequence[Mapping[str, Any]] | None, env: Mapping[str, str],
    checks: list[str], mismatches: list[str],
) -> dict[str, str]:
    cfg = _ysqgk_cfg()
    unit_map = cfg.ysqgk_unit_id_map(env)
    expected_organ = organ_from_payload(payload)
    _, _, expected_uid = cfg.resolve_apply_target(payload, env=env)
    receipt_no = first_str(receipt, "receipt_no")
    actual_uid = ysqgk_url_uid(receipt.get("portal_url"))
    actual_organ = extract_page_organ(page_text)
    if expected_uid and re.fullmatch(r"\d{12,24}", receipt_no):
        record_check(
            receipt_no.startswith(expected_uid), "receipt_unit_prefix_match",
            f"回执编号「{receipt_no}」单位前缀（{receipt_no[:len(expected_uid)]}）与目标单位编号（{expected_uid}）不一致。",
            checks, mismatches,
        )
    if expected_uid and actual_uid:
        record_check(
            actual_uid == expected_uid, "receipt_url_unit_match",
            f"回执页单位编号（{actual_uid}）与目标单位编号（{expected_uid}）不一致。",
            checks, mismatches,
        )
    if actual_organ and expected_organ:
        record_check(
            organ_matches_expected(actual_organ, expected_organ, expected_uid, unit_map),
            "receipt_page_organ_match",
            f"回执页显示受理机关「{actual_organ}」，与目标机关「{expected_organ}」不一致。",
            checks, mismatches,
        )
    live_organ = _check_ysqgk_live_row(receipt_no, expected_organ, expected_uid, live_rows, unit_map, checks, mismatches)
    return {
        "expected_organ": expected_organ, "expected_unit_id": expected_uid,
        "actual_unit_id": actual_uid, "actual_organ": live_organ or actual_organ,
    }


def _review_womail_receipt(
    payload: Mapping[str, Any], receipt: Mapping[str, Any], checks: list[str], mismatches: list[str],
) -> None:
    if receipt.get("to"):
        expected = {addr.lower() for addr in addresses(payload, "to")}
        actual = {addr.lower() for addr in addresses({"to": receipt.get("to")}, "to")}
    else:
        expected = {addr.lower() for field in ("to", "cc", "bcc") for addr in addresses(payload, field)}
        actual = {addr.lower() for addr in addresses({"to": receipt.get("recipients") or []}, "to")}
    if expected and actual:
        record_check(
            actual == expected, "womail_recipients_match",
            f"实际收件人（{sorted(actual)}）与已批收件人（{sorted(expected)}）不一致。",
            checks, mismatches,
        )
    verified = receipt.get("verified_in_sent")
    if isinstance(verified, bool):
        record_check(verified, "womail_imap_sent_verified", "邮箱服务端「已发送」未检出本次发信记录。", checks, mismatches)


def _review_portal_host(payload: Mapping[str, Any], receipt_url: str, checks: list[str], mismatches: list[str]) -> None:
    exp_url = first_str(payload, "portal_url")
    exp_host = (urlsplit(exp_url).hostname or "").lower()
    act_host = (urlsplit(receipt_url).hostname or "").lower()
    if exp_host and act_host:
        record_check(
            exp_host == act_host, "receipt_portal_host_match",
            f"回执域名（{act_host}）与目标网站域名（{exp_host}）不一致。",
            checks, mismatches,
        )
    exp_uid, act_uid = ysqgk_url_uid(exp_url), ysqgk_url_uid(receipt_url)
    if exp_uid and act_uid:
        record_check(
            exp_uid == act_uid, "receipt_url_unit_match",
            f"回执页单位编号（{act_uid}）与目标单位编号（{exp_uid}）不一致。",
            checks, mismatches,
        )


def review_post_submit_receipt(
    record: Mapping[str, Any], receipt: Mapping[str, Any], *,
    page_text: str = "", live_rows: Sequence[Mapping[str, Any]] | None = None,
    env: Mapping[str, str] = os.environ,
) -> dict[str, Any]:
    """Reconcile a returned submission receipt against the approved record."""
    channel = first_str(record, "channel")
    payload = submap(record, "payload")
    checks: list[str] = []
    mismatches: list[str] = []
    receipt_no = first_str(receipt, "receipt_no", "query_code", "case_no")
    receipt_url = first_str(receipt, "portal_url")
    meta = {"expected_organ": organ_from_payload(payload), "expected_unit_id": "", "actual_unit_id": "", "actual_organ": ""}
    if channel == "gd_ysqgk":
        meta = _review_ysqgk_receipt(payload, receipt, page_text, live_rows, env, checks, mismatches)
    elif channel == "womail":
        _review_womail_receipt(payload, receipt, checks, mismatches)
    else:
        _review_portal_host(payload, receipt_url, checks, mismatches)
    if receipt_no:
        checks.append("receipt_code_present")
    return {
        "passed": not mismatches, "checked_at": int(time.time()), "channel": channel,
        **meta, "receipt_no": receipt_no, "portal_url": receipt_url, "checks": checks, "mismatches": mismatches,
    }


def attach_post_submit_review(
    record: Mapping[str, Any], receipt: dict[str, Any] | None, *,
    page_text: str = "", live_rows: Sequence[Mapping[str, Any]] | None = None,
    env: Mapping[str, str] = os.environ,
) -> dict[str, Any] | None:
    """Attach a post_submit_review summary onto receipt and flag review_warning on mismatch."""
    if not isinstance(receipt, dict):
        return None
    existing = receipt.get("post_submit_review")
    if isinstance(existing, dict) and not page_text and live_rows is None and "passed" in existing:
        return existing
    review = review_post_submit_receipt(record, receipt, page_text=page_text, live_rows=live_rows, env=env)
    receipt["post_submit_review"] = review
    if not review["passed"]:
        receipt["review_warning"] = "；".join(review["mismatches"])
    return review


def review_mismatch_summary(res: Mapping[str, Any]) -> str:
    """Extract human-readable post-submit mismatch warning if present on result or receipt."""
    for holder in (res, submap(res, "receipt")):
        rev = submap(holder, "post_submit_review")
        if rev.get("passed") is False:
            return "；".join(str(x) for x in (rev.get("mismatches") or []) if str(x).strip()) or "提交后复核发现异常"
    return ""


def review_event_suffix(receipt: Mapping[str, Any]) -> str:
    """Format concise case-event suffix reflecting post-submit review outcome."""
    rev = submap(receipt, "post_submit_review")
    if "passed" not in rev:
        return ""
    if rev["passed"]:
        organ = first_str(rev, "actual_organ", "expected_organ")
        return f"（复核通过：{organ}）" if organ else "（复核通过）"
    return "【复核异常：" + "；".join(str(x) for x in (rev.get("mismatches") or []))[:160] + "】"


def event_review_details(record: Mapping[str, Any], result: Mapping[str, Any]) -> tuple[str, str]:
    """Attach post-submit review onto nested receipt or top-level result; return (receipt_no, review_suffix)."""
    nested = result.get("receipt") if isinstance(result, Mapping) else None
    target = nested if isinstance(nested, dict) else (result if isinstance(result, dict) else {})
    attach_post_submit_review(record, target)
    receipt_no = first_str(target, "receipt_no", "query_code", "case_no") or first_str(result, "completed_by")
    return receipt_no, review_event_suffix(target)


def auto_sent_alert_text(res: Mapping[str, Any], payload: Mapping[str, Any]) -> str:
    """Build an urgent Telegram alert when an autonomous submission failed or failed post-submit review."""
    target = first_str(payload, "target_organ") or first_str(res, "target_label") or "对方"
    subject = first_str(payload, "subject") or first_str(res, "summary") or "这份材料"
    mismatch = review_mismatch_summary(res)
    if mismatch:
        return f"给{target}的《{subject}》提交后复核发现异常：{mismatch} 请立即核对！"
    if not res.get("ok") or res.get("status") == "SUBMISSION_UNKNOWN":
        return f"给{target}的《{subject}》还没确认送达，能帮我核对一下吗？"
    return ""


def _audit_one_record(
    rec: Mapping[str, Any], all_submitted: Sequence[Mapping[str, Any]],
    live_rows_by_channel: Mapping[str, Sequence[Mapping[str, Any]]] | None, env: Mapping[str, str],
) -> dict[str, Any]:
    aid, ch = first_str(rec, "approval_id"), first_str(rec, "channel")
    payload, receipt = submap(rec, "payload"), submap(rec, "receipt")
    others = [r for r in all_submitted if first_str(r, "approval_id") != aid]
    pre = review_pre_submit_target(ch, payload, prior_records=others, env=env)
    post = review_post_submit_receipt(rec, receipt, live_rows=(live_rows_by_channel or {}).get(ch), env=env)
    stored_post = submap(receipt, "post_submit_review")
    mismatches = list(dict.fromkeys([
        *pre.get("mismatches", []), *post.get("mismatches", []), *(stored_post.get("mismatches") or []),
    ]))
    checks = list(dict.fromkeys([
        *pre.get("checks", []), *post.get("checks", []), *(stored_post.get("checks") or []),
    ]))
    return {
        "approval_id": aid, "channel": ch, "status": first_str(rec, "status"),
        "target_organ": first_str(post, "expected_organ") or first_str(rec, "target_label"),
        "expected_unit_id": first_str(post, "expected_unit_id"),
        "actual_unit_id": first_str(post, "actual_unit_id"),
        "actual_organ": first_str(post, "actual_organ") or first_str(stored_post, "actual_organ"),
        "receipt_no": first_str(post, "receipt_no"), "portal_url": first_str(post, "portal_url"),
        "summary": first_str(rec, "summary")[:80], "passed": not mismatches,
        "checks": checks, "mismatches": mismatches,
    }


def verify_stored_submissions(
    store: Any, *, approval_id: str = "", recent: int = 5,
    live_rows_by_channel: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    env: Mapping[str, str] = os.environ,
) -> dict[str, Any]:
    """Audit one or recent SUBMITTED records with pre-target and post-receipt reconciliation."""
    all_submitted = store.list_records(status="SUBMITTED")
    targets = [store.get(approval_id)] if approval_id else all_submitted[: max(1, min(30, int(recent)))]
    items = [_audit_one_record(rec, all_submitted, live_rows_by_channel, env) for rec in targets]
    passed_cnt = sum(1 for it in items if it["passed"])
    return {
        "ok": passed_cnt == len(items), "checked_count": len(items),
        "passed_count": passed_cnt, "failed_count": len(items) - passed_cnt, "items": items,
    }


def add_verify_parser(sub: Any) -> None:
    """Register the read-only verify-submission CLI subcommand."""
    p_vs = sub.add_parser("verify-submission", help="Audit submitted approvals for target organ and receipt consistency")
    p_vs.add_argument("--approval-id", default="", help="Specific approval_id to audit")
    p_vs.add_argument("--recent", type=int, default=5, help="Number of recent SUBMITTED records to audit (default 5)")
    p_vs.add_argument("--live", action="store_true", help="Also cross-check live portal list when session is valid")


def run_verify_submission(store: Any, args: Any) -> dict[str, Any]:
    """Execute verify-submission CLI with optional read-only live portal cross-check."""
    live_map: dict[str, list[dict[str, Any]]] = {}
    if getattr(args, "live", False):
        try:
            import channel_adapters as ca
            snap = ca.get_adapter("gd_ysqgk", approval_store=store).fetch_applications(limit=20)
            if snap.get("ok") and isinstance(snap.get("applications"), list):
                live_map["gd_ysqgk"] = snap["applications"]
        except Exception:
            # Live portal cross-check is optional; local receipt reconciliation still runs.
            live_map = {}
    return verify_stored_submissions(
        store, approval_id=str(getattr(args, "approval_id", "") or "").strip(),
        recent=int(getattr(args, "recent", 5) or 5), live_rows_by_channel=live_map or None,
    )
