"""Helpers for petition satisfaction evaluation (non-quota Tier-2 action)."""
from __future__ import annotations

import time
from typing import Any, Callable
from urllib.parse import quote

_VALID_RATINGS = frozenset({"不满意", "基本满意", "满意"})
_QUOTA_STATUSES = frozenset({"SUBMITTED", "SUBMISSION_UNKNOWN"})


def is_evaluate_payload(payload: dict[str, Any]) -> bool:
    """Return True when payload represents a petition_evaluate action."""
    return str(payload.get("action_class") or "").strip() == "petition_evaluate"


def is_quota_record(rec: dict[str, Any], exclude_id: str = "") -> bool:
    """Return True if a stored record consumes the daily 1-new-petition quota."""
    if str(rec.get("channel") or "") != "petition":
        return False
    if exclude_id and str(rec.get("approval_id") or "") == exclude_id:
        return False
    if is_evaluate_payload(rec.get("payload") or {}):
        return False
    return str(rec.get("status") or "") in _QUOTA_STATUSES


def _resolve_eval_meta(
    payload: dict[str, Any],
    portal: dict[str, Any],
    organ: str,
    summary: str,
    error_cls: type[Exception],
) -> tuple[str, str, str, bool]:
    ref_no = str(payload.get("record_id") or payload.get("petition_no") or payload.get("query_code") or "").strip()
    rating = str(payload.get("rating") or payload.get("evaluation") or "").strip()
    if not ref_no:
        raise error_cls("网上信访评价预填失败：缺少信访记录编号 record_id / petition_no / query_code")
    if rating not in _VALID_RATINGS:
        raise error_cls("网上信访评价预填失败：请明确评价等级（满意/基本满意/不满意）")
    eff_organ = organ or "原承办单位"
    eff_summary = summary or f"对信访记录 {ref_no} 提交「{rating}」评价"
    label = f"网上信访评价 · {portal['display_name']} → {eff_organ}（{ref_no} · {rating}）"
    return eff_organ, eff_summary, label, True


def resolve_prepare_meta(
    payload: dict[str, Any],
    portal: dict[str, Any],
    error_cls: type[Exception],
) -> tuple[str, str, str, bool]:
    """Validate and resolve (organ, summary, target_label, is_evaluate) for PetitionAdapter.prepare."""
    organ = str(payload.get("target_organ") or payload.get("organ_name") or "").strip()
    summary = str(payload.get("summary") or "").strip()
    if is_evaluate_payload(payload):
        return _resolve_eval_meta(payload, portal, organ, summary, error_cls)
    if not organ:
        raise error_cls("网上信访预填失败：缺少目标受理机关 target_organ")
    if not summary:
        raise error_cls("网上信访预填失败：缺少核心反映摘要 summary")
    label = f"网上信访 · {portal['display_name']}（每日1件稀缺配额） → {organ}"
    return organ, summary, label, False


def should_block_daily_quota(
    rec: dict[str, Any],
    payload: dict[str, Any],
    approvals: Any,
    approval_id: str,
    quota_used_fn: Callable[..., bool],
) -> bool:
    """Return True when a non-evaluation non-owner commit must be blocked by the daily quota."""
    if is_evaluate_payload(payload) or rec.get("approved_by") == "owner" or payload.get("allow_daily_quota_override"):
        return False
    return bool(quota_used_fn(approvals, exclude_id=approval_id))


def uses_web_plan(channel_id: str, payload: dict[str, Any], web_plan_fn: Callable[[str, dict[str, Any]], bool]) -> bool:
    """Return True when a non-evaluation petition commit uses a web plan."""
    return (not is_evaluate_payload(payload)) and bool(web_plan_fn(channel_id, payload))


def _validate_eval_inputs(payload: dict[str, Any], error_cls: type[Exception]) -> tuple[str, str, str, str]:
    rating = str(payload.get("rating") or payload.get("evaluation") or "").strip()
    rid = str(payload.get("record_id") or "").strip()
    ref_no = str(payload.get("petition_no") or payload.get("query_code") or rid).strip()
    reason = str(payload.get("reason") or payload.get("body") or payload.get("summary") or "").strip()
    if not ref_no:
        raise error_cls("网上信访评价缺少记录编号（record_id / petition_no / query_code）")
    if rating not in _VALID_RATINGS:
        raise error_cls(f"网上信访评价等级无效：{rating}")
    return rating, rid, ref_no, reason


def _format_eval_receipt(
    adapter: Any,
    res: dict[str, Any],
    ref_no: str,
    rating: str,
    target_url: str,
) -> dict[str, Any]:
    shot = str(res.get("receipt_screenshot") or res.get("screenshot") or "")
    if bool(res.get("not_submitted")):
        return {
            "confirmed": False,
            "not_submitted": True,
            "status": "NEEDS_USER_INPUT",
            "note": str(res.get("note") or "网上信访评价前校验未通过或未找到评价入口"),
            "receipt_screenshot": shot,
        }
    confirmed = bool(res.get("confirmed") or res.get("submitted") or res.get("status") == "SUBMITTED")
    return {
        "confirmed": confirmed,
        "receipt_no": str(res.get("receipt_no") or f"EVAL-{ref_no}"),
        "rating": rating,
        "record_id": ref_no,
        "channel": adapter.channel_id,
        "portal_key": adapter.portal_key,
        "portal_url": target_url,
        "receipt_screenshot": shot,
        "submitted_at": int(time.time()),
        "note": str(res.get("note") or ""),
    }


def _ensure_gd_session_ready(adapter: Any, error_cls: type[Exception]) -> None:
    if not adapter.is_guangdong_unified_portal:
        return
    cached_meta = adapter.sessions.read_metadata(adapter.session_key) or {}
    if cached_meta.get("status") != "AUTH_OK" and not adapter._attempt_autonomous_reauth():
        raise error_cls("广东省网上信访会话未就绪或已过期，自主静默续登未成功，请先完成统一认证登录")


def commit_live_petition_evaluation(
    adapter: Any,
    payload: dict[str, Any],
    *,
    approval_id: str,
    browser_fn: Callable[..., Any],
    sm_mod: Any,
    error_cls: type[Exception],
) -> dict[str, Any]:
    """Submit a verified petition evaluation without consuming the daily new-petition quota."""
    adapter._select_portal(payload)
    rating, rid, ref_no, reason = _validate_eval_inputs(payload, error_cls)
    _ensure_gd_session_ready(adapter, error_cls)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise error_cls("当前环境未安装 Playwright，无法执行网上信访评价") from exc
    import web_agent_runner as war

    target_url = (
        adapter.portal_url.replace("/web/index", f"/web/detail?id={quote(rid, safe='')}")
        if (rid and adapter.is_guangdong_unified_portal)
        else adapter.portal_url
    )
    guard_clause = "（严禁勾选「满意」或「基本满意」）" if rating == "不满意" else ""
    goal = (
        f"在网上信访平台打开编号「{ref_no}」对应信访详情页，找到满意度评价入口，"
        f"严格选择「{rating}」{guard_clause}，填写评价理由「{reason[:200]}」并提交评价，等待出现评价成功/已评价提示。"
    )
    runner = war.WebAgentRunner(
        session_mgr=adapter.sessions,
        channel=adapter.session_key,
        artifact_dir=adapter.sessions.artifacts_dir,
        challenge_store=adapter.challenges,
    )
    with browser_fn(adapter, sync_playwright, sm_mod) as (ctx, page):
        page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(1800)
        if not adapter._is_logged_in_page(page):
            raise error_cls("信访网站需要重新登录。")
        res = runner.run(
            page,
            goal=goal,
            portal_url=target_url,
            field_values={"rating": rating, "reason": reason, "record_id": ref_no},
            allow_final_submit=True,
            approval_id=approval_id or "verified_petition_eval",
            max_steps=int(payload.get("max_steps") or 10),
            replay_distilled=False,
        )
        adapter.sessions.save_session_state(adapter.session_key, ctx, adapter.portal_url)
    return _format_eval_receipt(adapter, res, ref_no, rating, target_url)


def dispatch_petition_commit(
    adapter: Any,
    payload: dict[str, Any],
    submit_fn: Callable[..., dict[str, Any]] | None,
    *,
    approval_id: str,
    browser_fn: Callable[..., Any],
    sm_mod: Any,
    error_cls: type[Exception],
) -> dict[str, Any]:
    """Dispatch commit either to evaluation flow or standard verified submission."""
    if not is_evaluate_payload(payload):
        return adapter._verified_submission(payload, submit_fn)
    if submit_fn is not None:
        return submit_fn(payload=payload) or {}
    return commit_live_petition_evaluation(
        adapter,
        payload,
        approval_id=approval_id,
        browser_fn=browser_fn,
        sm_mod=sm_mod,
        error_cls=error_cls,
    )
