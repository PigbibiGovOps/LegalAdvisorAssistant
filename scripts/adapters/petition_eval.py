"""Helpers for petition satisfaction evaluation and petition review executors."""
from __future__ import annotations

import re
import time
from typing import Any, Callable
from urllib.parse import quote

import submission_evidence as receipts

_VALID_RATINGS = frozenset({"不满意", "基本满意", "满意"})
_QUOTA_STATUSES = frozenset({"SUBMITTED", "SUBMISSION_UNKNOWN"})
_EVAL_RECEIPT_KEYWORDS = ("评价成功", "评价已完成", "感谢您的评价", "满意度评价成功")
_EVAL_ACK_RE = re.compile(r"评价成功|已评价|评价已提交|评价已完成|感谢您[^。\n]{0,8}评价|满意度评价[^。\n]{0,8}成功")
_EVAL_POS_RESULT_RE = re.compile(r"(?:评价结果|已评价|满意度)\s*[:：]?\s*(?:基本)?满意")


def is_evaluate_payload(payload: dict[str, Any]) -> bool:
    """Return True when payload represents a petition_evaluate action."""
    return str(payload.get("action_class") or "").strip() == "petition_evaluate"


def is_review_payload(payload: dict[str, Any]) -> bool:
    """Return True when payload represents a petition_review action."""
    return str(payload.get("action_class") or "").strip() == "petition_review"


def petition_record_ref(payload: dict[str, Any]) -> str:
    """Return the bound original petition record identifier if present."""
    return str(payload.get("record_id") or payload.get("petition_no") or payload.get("query_code") or "").strip()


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
    payload: dict[str, Any], portal: dict[str, Any], organ: str, summary: str, error_cls: type[Exception],
) -> tuple[str, str, str, bool]:
    ref_no = petition_record_ref(payload)
    rating = str(payload.get("rating") or payload.get("evaluation") or "").strip()
    if not ref_no:
        raise error_cls("网上信访评价预填失败：缺少信访记录编号 record_id / petition_no / query_code")
    if rating not in _VALID_RATINGS:
        raise error_cls("网上信访评价预填失败：请明确评价等级（满意/基本满意/不满意）")
    eff_organ = organ or "原承办单位"
    eff_summary = summary or f"对信访记录 {ref_no} 提交「{rating}」评价"
    label = f"网上信访评价 · {portal['display_name']} → {eff_organ}（{ref_no} · {rating}）"
    return eff_organ, eff_summary, label, True


def _resolve_review_meta(
    payload: dict[str, Any], portal: dict[str, Any], organ: str, summary: str, error_cls: type[Exception],
) -> tuple[str, str, str, bool]:
    ref_no = petition_record_ref(payload)
    if not ref_no:
        raise error_cls("网上信访复查预填失败：缺少原信访记录编号 record_id / petition_no / query_code")
    if not organ:
        raise error_cls("网上信访复查预填失败：缺少复查受理机关 target_organ")
    if not summary:
        raise error_cls("网上信访复查预填失败：缺少复查核心摘要 summary")
    label = f"网上信访复查 · {portal['display_name']} → {organ}（原件 {ref_no}）"
    return organ, summary, label, False


def resolve_prepare_meta(
    payload: dict[str, Any], portal: dict[str, Any], error_cls: type[Exception],
) -> tuple[str, str, str, bool]:
    """Validate and resolve (organ, summary, target_label, is_evaluate) for PetitionAdapter.prepare."""
    organ = str(payload.get("target_organ") or payload.get("organ_name") or "").strip()
    summary = str(payload.get("summary") or "").strip()
    if is_evaluate_payload(payload):
        return _resolve_eval_meta(payload, portal, organ, summary, error_cls)
    if is_review_payload(payload):
        return _resolve_review_meta(payload, portal, organ, summary, error_cls)
    if not organ:
        raise error_cls("网上信访预填失败：缺少目标受理机关 target_organ")
    if not summary:
        raise error_cls("网上信访预填失败：缺少核心反映摘要 summary")
    label = f"网上信访 · {portal['display_name']}（每日1件稀缺配额） → {organ}"
    return organ, summary, label, False


def should_block_daily_quota(
    rec: dict[str, Any], payload: dict[str, Any], approvals: Any, approval_id: str, quota_used_fn: Callable[..., bool],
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


def _validate_review_inputs(payload: dict[str, Any], error_cls: type[Exception]) -> tuple[str, str, str, str, str, list[str]]:
    rid = str(payload.get("record_id") or "").strip()
    ref_no = petition_record_ref(payload)
    organ = str(payload.get("target_organ") or payload.get("organ_name") or "").strip()
    summary = str(payload.get("summary") or "").strip()
    body = str(payload.get("body_text") or payload.get("body") or summary).strip()
    atts = [str(p) for p in [*(payload.get("docs") or []), *(payload.get("attachments") or [])] if str(p).strip()]
    if not ref_no or not organ:
        raise error_cls("网上信访复查缺少原记录编号（record_id/petition_no/query_code）或复查受理机关（target_organ）")
    return rid, ref_no, organ, summary, body, atts


def _detail_target_url(adapter: Any, rid: str) -> str:
    if rid and adapter.is_guangdong_unified_portal:
        return adapter.portal_url.replace("/web/index", f"/web/detail?id={quote(rid, safe='')}")
    return adapter.portal_url


def _eval_fresh_ack(after_body: str, before_body: str, responses: list[dict[str, Any]]) -> str:
    verdict = receipts.classify_submit_response(responses, _EVAL_RECEIPT_KEYWORDS, before_body)
    if verdict.get("status") == "1":
        return verdict.get("evidence") or verdict.get("msg") or "portal_json:status=1"
    for match in _EVAL_ACK_RE.finditer(after_body):
        if match.group(0) not in before_body:
            return match.group(0)
    return ""


def _eval_clicked_submit(res: dict[str, Any]) -> bool:
    if res.get("confirmed"):
        return True
    return any(isinstance(s, dict) and s.get("is_final_submit") and s.get("ok") for s in (res.get("trajectory") or []))


def _verify_eval_outcome(
    page: Any,
    res: dict[str, Any],
    before_body: str,
    responses: list[dict[str, Any]],
    *,
    ref_no: str,
    rid: str,
    rating: str,
) -> dict[str, Any]:
    """Verify evaluation completion against target record and selected rating without requiring a new petition code."""
    if bool(res.get("not_submitted")):
        return res
    after_body = receipts.page_body(page) or ""
    after_url = str(getattr(page, "url", "") or "")
    bound = (ref_no in after_body) or (ref_no in after_url) or bool(rid and rid in after_url)
    rating_conflict = rating == "不满意" and bool(_EVAL_POS_RESULT_RE.search(after_body)) and ("不满意" not in after_body)
    fresh_ack = _eval_fresh_ack(after_body, before_body, responses)
    if _eval_clicked_submit(res) and bound and not rating_conflict and fresh_ack:
        return {
            **res,
            "confirmed": True,
            "status": "SUBMITTED",
            "receipt_no": str(res.get("receipt_no") or f"EVAL-{ref_no}"),
            "evidence": fresh_ack,
            "verified_by": "eval_outcome_check",
        }
    return {**res, "confirmed": False, "status": "SUBMISSION_UNKNOWN"}


def _format_eval_receipt(adapter: Any, res: dict[str, Any], ref_no: str, rating: str, target_url: str) -> dict[str, Any]:
    shot = str(res.get("receipt_screenshot") or res.get("screenshot") or "")
    if bool(res.get("not_submitted")):
        return {
            "confirmed": False, "not_submitted": True, "status": "NEEDS_USER_INPUT",
            "note": str(res.get("note") or "网上信访评价前校验未通过或未找到评价入口"),
            "receipt_screenshot": shot,
        }
    confirmed = bool(res.get("confirmed"))
    return {
        "confirmed": confirmed,
        "receipt_no": str(res.get("receipt_no") or (f"EVAL-{ref_no}" if confirmed else "")),
        "rating": rating,
        "record_id": ref_no,
        "evidence": str(res.get("evidence") or ""),
        "verified_by": str(res.get("verified_by") or ""),
        "channel": adapter.channel_id,
        "portal_key": adapter.portal_key,
        "portal_url": target_url,
        "receipt_screenshot": shot,
        "submitted_at": int(time.time()),
        "note": str(res.get("note") or ""),
    }


def _format_review_receipt(
    adapter: Any, res: dict[str, Any], ref_no: str, organ: str, target_url: str, final_url: str,
) -> dict[str, Any]:
    shot = str(res.get("receipt_screenshot") or res.get("screenshot") or "")
    if bool(res.get("not_submitted")):
        return {
            "confirmed": False, "not_submitted": True, "status": "NEEDS_USER_INPUT",
            "note": str(res.get("note") or "原信访详情页未找到复查申请入口或复查提交前校验未通过"),
            "receipt_screenshot": shot,
        }
    code = receipts.receipt_code(str(res.get("receipt_no") or ""))
    on_new_complaint = "/web/complaint" in final_url.lower()
    confirmed = bool(res.get("confirmed") and code and not on_new_complaint)
    return {
        "confirmed": confirmed,
        "receipt_no": code if confirmed else "",
        "original_record_id": ref_no,
        "target_organ": organ,
        "action_class": "petition_review",
        "channel": adapter.channel_id,
        "portal_key": adapter.portal_key,
        "portal_url": target_url,
        "receipt_screenshot": shot,
        "submitted_at": int(time.time()),
        "note": str(res.get("note") or ("复查路径误跳转普通投诉页，未确认" if on_new_complaint else "")),
    }


def _ensure_gd_session_ready(adapter: Any, error_cls: type[Exception]) -> None:
    if not adapter.is_guangdong_unified_portal:
        return
    cached_meta = adapter.sessions.read_metadata(adapter.session_key) or {}
    if cached_meta.get("status") != "AUTH_OK" and not adapter._attempt_autonomous_reauth():
        raise error_cls("广东省网上信访会话未就绪或已过期，自主静默续登未成功，请先完成统一认证登录")


def _load_playwright(error_cls: type[Exception], label: str) -> Any:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise error_cls(f"当前环境未安装 Playwright，无法执行{label}") from exc
    return sync_playwright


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
    sync_playwright = _load_playwright(error_cls, "网上信访评价")
    import web_agent_runner as war

    target_url = _detail_target_url(adapter, rid)
    guard_clause = "（严禁勾选「满意」或「基本满意」）" if rating == "不满意" else ""
    goal = (
        f"在网上信访平台打开编号「{ref_no}」对应信访详情页，找到满意度评价入口，"
        f"严格选择「{rating}」{guard_clause}，填写评价理由「{reason[:200]}」并提交评价，等待出现评价成功/已评价提示。"
    )
    runner = war.WebAgentRunner(
        session_mgr=adapter.sessions, channel=adapter.session_key,
        artifact_dir=adapter.sessions.artifacts_dir, challenge_store=adapter.challenges,
    )
    with browser_fn(adapter, sync_playwright, sm_mod) as (ctx, page):
        page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(1800)
        if not adapter._is_logged_in_page(page):
            raise error_cls("信访网站需要重新登录。")
        before_body = receipts.page_body(page) or ""
        submit_responses: list[dict[str, Any]] = []
        receipts.watch_submit_responses(ctx, submit_responses)
        raw_res = runner.run(
            page, goal=goal, portal_url=target_url,
            field_values={"rating": rating, "reason": reason, "record_id": ref_no},
            receipt_keywords=_EVAL_RECEIPT_KEYWORDS,
            allow_final_submit=True, approval_id=approval_id or "verified_petition_eval",
            max_steps=int(payload.get("max_steps") or 10), replay_distilled=False,
        )
        res = _verify_eval_outcome(page, raw_res, before_body, submit_responses, ref_no=ref_no, rid=rid, rating=rating)
        adapter.sessions.save_session_state(adapter.session_key, ctx, adapter.portal_url)
    return _format_eval_receipt(adapter, res, ref_no, rating, target_url)


def commit_live_petition_review(
    adapter: Any,
    payload: dict[str, Any],
    *,
    approval_id: str,
    browser_fn: Callable[..., Any],
    sm_mod: Any,
    error_cls: type[Exception],
) -> dict[str, Any]:
    """Submit a petition review strictly via the original petition's review entry (never /web/complaint)."""
    adapter._select_portal(payload)
    rid, ref_no, organ, summary, body, atts = _validate_review_inputs(payload, error_cls)
    _ensure_gd_session_ready(adapter, error_cls)
    sync_playwright = _load_playwright(error_cls, "网上信访复查")
    import web_agent_runner as war

    target_url = _detail_target_url(adapter, rid)
    goal = (
        f"在网上信访平台「我的信访」打开原信访编号「{ref_no}」的详情页，仅点击该记录下的「申请复查」或「复查申请」专用入口"
        f"（严禁进入「我要信访」「网上投诉」或 /web/complaint 新建普通信访），"
        f"填写复查受理机关「{organ}」及复查理由，上传复查附件并提交，等待页面返回明确复查受理编号或查询码；"
        "若该记录无复查入口则立即停止并报告未提交。"
    )
    runner = war.WebAgentRunner(
        session_mgr=adapter.sessions, channel=adapter.session_key, require_receipt=True,
        artifact_dir=adapter.sessions.artifacts_dir, challenge_store=adapter.challenges,
    )
    with browser_fn(adapter, sync_playwright, sm_mod) as (ctx, page):
        page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(1800)
        if not adapter._is_logged_in_page(page):
            raise error_cls("信访网站需要重新登录。")
        res = runner.run(
            page, goal=goal, portal_url=target_url,
            field_values={"record_id": ref_no, "target_organ": organ, "summary": summary, "body_text": body},
            upload_map={"附件": atts} if atts else {},
            allow_final_submit=True, approval_id=approval_id or "verified_petition_review",
            max_steps=int(payload.get("max_steps") or 12), replay_distilled=False,
        )
        final_url = str(getattr(page, "url", "") or "")
        adapter.sessions.save_session_state(adapter.session_key, ctx, adapter.portal_url)
    return _format_review_receipt(adapter, res, ref_no, organ, target_url, final_url)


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
    """Dispatch commit to evaluation, review-specific executor, or standard new-petition flow."""
    if is_evaluate_payload(payload):
        if submit_fn is not None:
            return submit_fn(payload=payload) or {}
        return commit_live_petition_evaluation(
            adapter, payload, approval_id=approval_id, browser_fn=browser_fn, sm_mod=sm_mod, error_cls=error_cls,
        )
    if is_review_payload(payload):
        if submit_fn is not None:
            return submit_fn(payload=payload) or {}
        return commit_live_petition_review(
            adapter, payload, approval_id=approval_id, browser_fn=browser_fn, sm_mod=sm_mod, error_cls=error_cls,
        )
    return adapter._verified_submission(payload, submit_fn)
