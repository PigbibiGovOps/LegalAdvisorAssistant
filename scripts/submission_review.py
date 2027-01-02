#!/usr/bin/env python3
"""Mandatory pre-submit target and live-DOM review engine across all submission channels."""
from __future__ import annotations

import os
import re
import time
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any


def _ysqgk_cfg():
    from adapters import gd_ysqgk_config as cfg
    return cfg

_YSQGK_URL_UID_RE = re.compile(r"^https?://ysqgk\.gd\.gov\.cn/(\d{4,12})/", re.I)
_PETITION_DIST_URL_RE = re.compile(r"^https?://ts\.gdwsxf\.gd\.gov\.cn/(44\d{4})/", re.I)
_SALUTATION_RE = re.compile(r"^(?:致[：:]?|尊敬的[：:]?|受理机关[：:]|被申请人[：:])\s*([^\n，。；：:（）()]{2,26})")
_BANNER_ORGAN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"主办单位[：:]\s*([^\s|｜\n，。；]{2,32})"),
    re.compile(r"([^\s\n，。；：:]{2,32})\s*政府信息依申请公开系统"),
)
_SKIP_CHANNELS = {"submission_reconciliation"}
_ACTIVE_PRIOR_STATUSES = {"PENDING", "APPROVED", "COMMITTING", "SUBMITTED", "SUBMISSION_UNKNOWN"}
_PARENT_GOV_MARKERS = ("人民政府", "政府办公厅")
_SKIP_BANNER_VALUES = {"广东省", "欢迎使用广东省"}


def norm_text(text: Any) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(text or "")).strip())


def first_str(mapping: Any, *keys: str) -> str:
    if not isinstance(mapping, Mapping):
        return ""
    for key in keys:
        val = str(mapping.get(key) or "").strip()
        if val:
            return val
    return ""


def submap(mapping: Any, key: str) -> Mapping[str, Any]:
    val = mapping.get(key) if isinstance(mapping, Mapping) else None
    return val if isinstance(val, Mapping) else {}


def organ_from_payload(payload: Mapping[str, Any]) -> str:
    return first_str(payload, "target_organ", "organ", "organ_name") or first_str(submap(payload, "field_values"), "target_organ")


def match_unit_organ(text: str, unit_map: Sequence[tuple[str, str]]) -> tuple[str, str]:
    norm_txt = norm_text(text)
    if not norm_txt:
        return "", ""
    for kw, uid in unit_map:
        if norm_text(kw) in norm_txt:
            return kw, uid
    return "", ""


def organ_matches_expected(actual: str, expected_organ: str, expected_uid: str, unit_map: Sequence[tuple[str, str]]) -> bool:
    act, exp = norm_text(actual), norm_text(expected_organ)
    if not act or (exp and (exp in act or act in exp)):
        return True
    _, act_uid = match_unit_organ(actual, unit_map)
    _, exp_uid = match_unit_organ(expected_organ, unit_map)
    if act_uid and exp_uid:
        return act_uid == exp_uid
    return bool(expected_uid and act_uid == expected_uid and not exp)


def extract_page_organ(text: str) -> str:
    raw = str(text or "")
    for pat in _BANNER_ORGAN_PATTERNS:
        m = pat.search(raw)
        if m and m.group(1).strip() not in _SKIP_BANNER_VALUES:
            return m.group(1).strip()
    return ""


def ysqgk_url_uid(url: Any) -> str:
    m = _YSQGK_URL_UID_RE.match(str(url or "").strip())
    return m.group(1) if m else ""


def record_check(ok: bool, tag: str, err_msg: str, checks: list[str], mismatches: list[str]) -> None:
    if ok:
        checks.append(tag)
    else:
        mismatches.append(err_msg)


def _check_ysqgk_target_conflict(
    payload: Mapping[str, Any], unit_map: Sequence[tuple[str, str]], checks: list[str], mismatches: list[str],
) -> tuple[str, str]:
    organ = organ_from_payload(payload)
    explicit_uid = first_str(payload, "unit_id", "ysqgk_unit_id")
    url_uid = ysqgk_url_uid(payload.get("portal_url"))
    _, mapped_uid = match_unit_organ(organ, unit_map)
    pairs = (
        (explicit_uid, url_uid, f"请求中的单位编号（{explicit_uid}）与平台网址单位编号（{url_uid}）不一致。"),
        (mapped_uid, explicit_uid, f"目标受理机关「{organ}」对应单位编号为 {mapped_uid}，与显式指定的 {explicit_uid} 冲突。"),
        (mapped_uid, url_uid, f"目标受理机关「{organ}」对应单位编号为 {mapped_uid}，与平台网址中的 {url_uid} 冲突。"),
    )
    for left, right, msg in pairs:
        if left and right and left != right:
            mismatches.append(msg)
    chosen_uid = next((x for x in (explicit_uid, url_uid, mapped_uid) if x), "")
    if organ and chosen_uid:
        checks.append("ysqgk_organ_unit_consistent")
    return organ, chosen_uid


def _check_title_organ_swap(
    title: str, organ: str, expected_uid: str, unit_map: Sequence[tuple[str, str]], mismatches: list[str],
) -> None:
    norm_title = norm_text(title)
    if not norm_title or norm_text(organ) in norm_title or any(m in organ for m in _PARENT_GOV_MARKERS):
        return
    for kw, uid in unit_map:
        nkw = norm_text(kw)
        if nkw and norm_title.startswith(nkw):
            if not organ_matches_expected(kw, organ, expected_uid, unit_map):
                mismatches.append(f"标题开头指向「{kw}」（单位编号 {uid}），与目标受理机关「{organ}」不一致，疑似串案发错单位。")
            return


def _check_salutation_organ_swap(
    body: str, organ: str, expected_uid: str, unit_map: Sequence[tuple[str, str]], mismatches: list[str],
) -> None:
    first_line = next((ln.strip() for ln in str(body or "").splitlines() if ln.strip()), "")
    m_sal = _SALUTATION_RE.match(first_line)
    if not m_sal:
        return
    kw, uid = match_unit_organ(m_sal.group(1).strip(), unit_map)
    if kw and not organ_matches_expected(kw, organ, expected_uid, unit_map):
        mismatches.append(f"正文首行称谓指向「{kw}」（单位编号 {uid}），与目标受理机关「{organ}」不一致，疑似串案发错单位。")


def _check_text_organ_swap(
    payload: Mapping[str, Any], organ: str, expected_uid: str, unit_map: Sequence[tuple[str, str]],
    checks: list[str], mismatches: list[str],
) -> None:
    if not organ or not unit_map:
        return
    fv = submap(payload, "field_values")
    title = first_str(fv, "information_name") or first_str(payload, "information_name", "subject")
    body = first_str(fv, "description") or first_str(payload, "description", "body_text", "body")
    before = len(mismatches)
    _check_title_organ_swap(title, organ, expected_uid, unit_map, mismatches)
    _check_salutation_organ_swap(body, organ, expected_uid, unit_map, mismatches)
    if len(mismatches) == before:
        checks.append("title_and_salutation_consistent")


def _is_related_prior_ysqgk(rec: Mapping[str, Any], batch_id: str, case_id: str, cutoff: int) -> bool:
    if first_str(rec, "channel") != "gd_ysqgk" or first_str(rec, "status") not in _ACTIVE_PRIOR_STATUSES:
        return False
    prior_payload = submap(rec, "payload")
    prior_batch = first_str(rec, "batch_id") or first_str(prior_payload, "batch_id")
    if batch_id and prior_batch == batch_id:
        return True
    prior_case = first_str(prior_payload, "case_id", "case_state_id")
    rec_ts = int(rec.get("committed_at") or rec.get("created_at") or 0)
    return bool(case_id and prior_case == case_id and (not rec_ts or rec_ts >= cutoff))


def _check_batch_unit_collision(
    payload: Mapping[str, Any], organ: str, expected_uid: str,
    prior_records: Sequence[Mapping[str, Any]], unit_map: Sequence[tuple[str, str]],
    env: Mapping[str, str], checks: list[str], mismatches: list[str],
) -> None:
    batch_id = first_str(payload, "batch_id")
    case_id = first_str(payload, "case_id", "case_state_id")
    if not (expected_uid and organ and (batch_id or case_id)):
        return
    cutoff = int(time.time()) - 86400
    for rec in prior_records:
        if not _is_related_prior_ysqgk(rec, batch_id, case_id, cutoff):
            continue
        prior_payload = submap(rec, "payload")
        prior_organ = organ_from_payload(prior_payload)
        _, _, prior_uid = _ysqgk_cfg().resolve_apply_target(prior_payload, env=env)
        if prior_organ and prior_uid == expected_uid and not organ_matches_expected(prior_organ, organ, expected_uid, unit_map):
            mismatches.append(
                f"同批/同案已有另一受理机关「{prior_organ}」解析为同一单位编号 {expected_uid}，"
                f"与当前「{organ}」冲突，已拦截以防全部错发至同一单位。"
            )
            return
    checks.append("batch_unit_distinct")


def _check_petition_target_conflict(payload: Mapping[str, Any], checks: list[str], mismatches: list[str]) -> None:
    m_dist = _PETITION_DIST_URL_RE.match(first_str(payload, "portal_url"))
    if not m_dist:
        return
    url_code = m_dist.group(1)
    for key in ("region", "portal_key"):
        raw = first_str(payload, key).lower().removeprefix("gd_")
        if re.fullmatch(r"44\d{4}", raw) and raw != url_code:
            mismatches.append(f"信访区县参数（{raw}）与提交网址区县编号（{url_code}）不一致。")
            return
    checks.append("petition_region_url_consistent")


def review_pre_submit_target(
    channel: str, payload: Mapping[str, Any], *,
    prior_records: Sequence[Mapping[str, Any]] = (), env: Mapping[str, str] = os.environ,
) -> dict[str, Any]:
    """Verify target organ, unit_id, portal_url, title/salutation, and batch isolation before approval/commit."""
    ch = str(channel or "").strip()
    if ch in _SKIP_CHANNELS or first_str(payload, "action_class") == "evidence_delete":
        return {"passed": True, "channel": ch, "checks": ["skipped_internal"], "mismatches": []}
    checks: list[str] = []
    mismatches: list[str] = []
    unit_map = _ysqgk_cfg().ysqgk_unit_id_map(env)
    organ, expected_uid = organ_from_payload(payload), ""
    if ch == "gd_ysqgk":
        organ, expected_uid = _check_ysqgk_target_conflict(payload, unit_map, checks, mismatches)
        _check_batch_unit_collision(payload, organ, expected_uid, prior_records, unit_map, env, checks, mismatches)
    elif ch == "petition":
        _check_petition_target_conflict(payload, checks, mismatches)
    _check_text_organ_swap(payload, organ, expected_uid, unit_map, checks, mismatches)
    return {
        "passed": not mismatches, "checked_at": int(time.time()), "channel": ch,
        "expected_organ": organ, "expected_unit_id": expected_uid, "checks": checks, "mismatches": mismatches,
    }


def assert_pre_submit_target(
    channel: str, payload: Mapping[str, Any], *,
    prior_records: Sequence[Mapping[str, Any]] = (), env: Mapping[str, str] = os.environ,
) -> dict[str, Any]:
    """Raise ApprovalError when pre-submission target review detects any conflict."""
    report = review_pre_submit_target(channel, payload, prior_records=prior_records, env=env)
    if not report["passed"]:
        from approval_codes import ApprovalError
        raise ApprovalError("提交前复核拦截：" + "；".join(report["mismatches"]))
    return report


def _safe_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _read_dom_input(page: Any, selector: str) -> str | None:
    try:
        loc = page.locator(selector).first
        if loc.count() <= 0:
            return None
        fn = getattr(loc, "input_value", None)
        val = fn(timeout=1000) if callable(fn) else None
        return val if isinstance(val, str) else None
    except Exception:
        # Mock or detached DOM locators fall back to URL/banner checks.
        return None


def _check_dom_url_and_unit(page: Any, expected_uid: str, checks: list[str], mismatches: list[str]) -> None:
    if not expected_uid:
        return
    cur_url = _safe_str(getattr(page, "url", ""))
    record_check(
        not cur_url or f"/{expected_uid}/" in cur_url,
        "dom_url_unit_match",
        f"提交前页面地址（{cur_url}）已偏离目标单位编号（{expected_uid}）。",
        checks, mismatches,
    )
    page_uid = (_read_dom_input(page, "input[name='unit_id']") or "").strip()
    if page_uid:
        record_check(
            page_uid == expected_uid,
            "dom_hidden_unit_match",
            f"表单隐藏单位编号（{page_uid}）与目标单位编号（{expected_uid}）不一致。",
            checks, mismatches,
        )


def _check_dom_banner(
    page: Any, organ: str, expected_uid: str, unit_map: Sequence[tuple[str, str]],
    checks: list[str], mismatches: list[str],
) -> str:
    chunks: list[str] = []
    for reader in (lambda: page.title(), lambda: page.inner_text("body")):
        try:
            txt = _safe_str(reader())
            if txt:
                chunks.append(txt[:1200])
        except Exception:
            # Optional DOM text read on synthetic or navigating pages.
            continue
    page_organ = extract_page_organ("\n".join(chunks))
    if page_organ and organ:
        record_check(
            organ_matches_expected(page_organ, organ, expected_uid, unit_map),
            "dom_banner_organ_match",
            f"页面顶部/页脚受理机关显示为「{page_organ}」，与目标机关「{organ}」不一致。",
            checks, mismatches,
        )
    return page_organ


def _check_dom_fields(page: Any, form: Mapping[str, str], checks: list[str], mismatches: list[str]) -> list[str]:
    checked: list[str] = []
    before = len(mismatches)
    for sel, key, label in (
        ("#information_name", "information_name", "所需政府信息文件名称"),
        ("#content", "description", "所需政府信息内容描述"),
        ("#name", "name", "申请人姓名"),
    ):
        expected_val = first_str(form, key)
        actual_val = _read_dom_input(page, sel) if expected_val else None
        if actual_val is None:
            continue
        checked.append(key)
        if norm_text(actual_val) != norm_text(expected_val):
            mismatches.append(f"提交前表单回读发现「{label}」内容与审批正文不一致（可能被截断或串页）。")
    if checked and len(mismatches) == before:
        checks.append("dom_fields_readback_match")
    return checked


def verify_ysqgk_dom_before_submit(
    page: Any, payload: Mapping[str, Any], form: Mapping[str, str], target_url: str, *,
    env: Mapping[str, str] = os.environ,
) -> dict[str, Any]:
    """Read back live page organ banner, unit_id, and form fields right before final submit."""
    unit_map = _ysqgk_cfg().ysqgk_unit_id_map(env)
    organ, expected_uid = organ_from_payload(payload), ysqgk_url_uid(target_url)
    checks: list[str] = []
    mismatches: list[str] = []
    _check_dom_url_and_unit(page, expected_uid, checks, mismatches)
    page_organ = _check_dom_banner(page, organ, expected_uid, unit_map, checks, mismatches)
    checked_fields = _check_dom_fields(page, form, checks, mismatches)
    return {
        "passed": not mismatches, "checked_at": int(time.time()),
        "expected_unit_id": expected_uid, "expected_organ": organ, "page_organ": page_organ,
        "checked_fields": checked_fields, "checks": checks, "mismatches": mismatches,
    }
