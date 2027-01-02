#!/usr/bin/env python3
"""Native /apply?type=1 submission orchestration for gd_ysqgk."""
from __future__ import annotations

import os
import re
import tempfile
import time
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import login_feedback
import session_manager as sm
from submission_evidence import submission_text_evidence
import submission_audit
import submission_review

from .base import AdapterError
from .gd_ysqgk_auth import capture_captcha_api_response, dismiss_alert_modal
from .gd_ysqgk_config import (
    EMAIL_RE,
    IDCARD_RE,
    PHONE_RE,
    POSTCODE_RE,
    build_ysqgk_web_agent_inputs,
    load_ysqgk_form_values,
    prepare_ysqgk_upload_images,
    to_apply_form_url,
    validate_ysqgk_text_limits,
    ysqgk_limits,
)

_RECEIPT_KEYWORDS = ("查询编号", "受理编号", "申请编号", "查询码", "受理回执", "提交成功", "申请已提交", "您的申请已提交")


def _needs_input(note: str, **extra: Any) -> dict[str, Any]:
    return {
        "ok": False,
        "confirmed": False,
        "not_submitted": True,
        "status": "NEEDS_USER_INPUT",
        "note": note,
        **extra,
    }


def validate_applicant_form(form: Mapping[str, str], *, env: Mapping[str, str] = os.environ) -> dict[str, Any] | None:
    """Validate required real-name fields and character limits before touching the browser form."""
    checks = (
        (bool(form["name"]), "申请人姓名"),
        (bool(IDCARD_RE.fullmatch(form["idcard"])), "有效身份证号码"),
        (bool(POSTCODE_RE.fullmatch(form["postcode"])), "6位邮政编码"),
        (bool(form["address"]), "通信地址"),
        (bool(PHONE_RE.fullmatch(form["phone"])), "有效联系人手机号"),
        (bool(EMAIL_RE.fullmatch(form["email"])), "有效联系人邮箱"),
        (bool(form["information_name"]), "所需政府信息文件名称"),
    )
    missing = [label for ok, label in checks if not ok]
    if missing:
        return _needs_input("申请表必填实名信息或公开文件名称缺失/格式有误（确认尚未提交）：" + "、".join(missing))
    limit_errors = validate_ysqgk_text_limits(form, env=env)
    if limit_errors:
        return _needs_input(
            "申请内容超过平台字数上限（确认尚未提交）：" + "；".join(limit_errors) + "，请精简正文并重新确认后再提交。"
        )
    return None


def verify_page_target_unit(page: Any, target_url: str) -> dict[str, Any] | None:
    """Fail closed if the loaded page URL or hidden unit_id disagrees with the approved recipient."""
    m_uid = re.match(r"^https?://ysqgk\.gd\.gov\.cn/(\d{4,12})/", str(target_url or ""), re.I)
    if not m_uid:
        return None
    expected_uid = m_uid.group(1)
    cur_url = str(getattr(page, "url", "") or "")
    if cur_url and f"/{expected_uid}/" not in cur_url:
        return _needs_input(f"页面实际地址（{cur_url}）与目标单位编号（{expected_uid}）不一致，为防错发已确认尚未提交。")
    try:
        uid_loc = page.locator("input[name='unit_id']").first
        if uid_loc.count() > 0 and callable(getattr(uid_loc, "input_value", None)):
            page_uid = str(uid_loc.input_value(timeout=1000) or "").strip()
            if page_uid and page_uid != expected_uid:
                return _needs_input(
                    f"页面表单受理单位编号（{page_uid}）与目标单位编号（{expected_uid}）不一致，为防错发已确认尚未提交。"
                )
    except Exception:
        # Mock pages or pages without hidden unit_id still passed URL verification above.
        return None
    return None


def fill_native_apply_fields(page: Any, form: Mapping[str, str]) -> None:
    """Fill applicant identity, disclosure request fields, and delivery radio controls."""
    field_map = (
        ("#name", form["name"]),
        ("#company", form["company"]),
        ("#idcard", form["idcard"]),
        ("#postcode", form["postcode"]),
        ("#address", form["address"]),
        ("#phone", form["phone"]),
        ("#email", form["email"]),
        ("#information_name", form["information_name"]),
        ("#business_license", form["doc_no"]),
        ("#content", form["description"]),
    )
    for sel, value in field_map:
        if not value:
            continue
        loc = page.locator(sel).first
        if loc.count() > 0:
            loc.fill(value)
    try:
        phone_loc = page.locator("#phone").first
        phone_loc.dispatch_event("input")
        phone_loc.dispatch_event("blur")
    except Exception:
        # Phone change listeners are optional; fill() already updated DOM value.
        pass
    for radio_name, want in (
        ("way_of_providing", form["way_of_providing"]),
        ("way_of_retrieving", form["way_of_retrieving"]),
    ):
        radio = page.locator(f"input[name='{radio_name}'][value='{want}']").first
        if radio.count() > 0:
            try:
                radio.check(timeout=2000)
            except Exception:
                # Default radio selection remains valid if custom radio refuses check().
                pass


def upload_native_attachments(
    page: Any,
    payload: Mapping[str, Any],
    tmp_dir: Path,
    *,
    env: Mapping[str, str] = os.environ,
) -> dict[str, Any] | None:
    """Prepare approved images, upload to #attachments, and verify the page accepted them."""
    image_paths, img_err = prepare_ysqgk_upload_images(payload, tmp_dir, max_files=ysqgk_limits(env)["max_images"])
    if img_err:
        return _needs_input(f"附件校验未通过（确认尚未提交）：{img_err}")
    if not image_paths:
        return _needs_input("审批单中未包含可上传的身份证明图片附件（确认尚未提交），请先重新预填确认后再提交。")
    file_inp = page.locator("#attachments, input[type='file']").first
    if file_inp.count() <= 0:
        return _needs_input("申请页面缺少身份证明上传控件（确认尚未提交）。")
    file_inp.set_input_files(image_paths)
    page.wait_for_timeout(800)
    try:
        alert_vis = page.locator("#alert-modal:visible").count() > 0
    except Exception:
        # Treat missing alert modal locator as not visible.
        alert_vis = False
    if alert_vis:
        alert_txt = ""
        try:
            alert_txt = page.locator("#alert-modal:visible .text").first.inner_text(timeout=1000).strip()
        except Exception:
            # Fall back to generic message if modal text cannot be read.
            alert_txt = ""
        return _needs_input(f"身份证明附件上传被网站拦截（确认尚未提交）：{alert_txt or '文件格式或大小不符'}")
    try:
        uploaded_cnt = page.locator(".file-msg:visible").count()
    except Exception:
        # Mock pages without .file-msg list do not block verified set_input_files.
        uploaded_cnt = 1
    if uploaded_cnt <= 0:
        return _needs_input("身份证明附件未成功挂载到页面列表（确认尚未提交）。")
    return None


def _acquire_sms_lease(stack: ExitStack, channel_id: str, words: tuple[str, ...], env: dict[str, str]) -> bool:
    import sms_relay as sr

    preset = str(env.get("GD_YSQGK_SMS_PRESET") or "guangdong-sso-auth").strip()
    try:
        info = stack.enter_context(
            sr.silent_sms_lease(channel_id, preset=preset, ttl_seconds=60, autonomous=True, env=env, keywords=words)
        )
        return not (info or {}).get("skipped")
    except sr.SmsRelayError:
        hold = sr.Hold(words, env=env)
        if hold.lease:
            stack.callback(hold.end, True)
            return True
        return False


def _await_sms_dispatch(page: Any, sms_send_state: dict[str, Any]) -> None:
    for _ in range(12):
        if sms_send_state["done"]:
            return
        try:
            if page.locator("#vericode-loading:visible").count() > 0:
                sms_send_state.update(done=True, ok=True, error="")
                return
        except Exception:
            # Loading indicator check is best-effort while awaiting XHR response.
            pass
        page.wait_for_timeout(500)


def _dispatch_apply_sms(adapter: Any, page: Any, sms_send_state: dict[str, Any]) -> tuple[bool, int, str]:
    import captcha_solver
    from adapters.base import resolve_captcha_code

    since_ms = int(time.time() * 1000) - 2000
    last_err = ""
    for attempt in range(1, 4):
        cap_img = page.locator("#with-captcha-image:visible").first
        cap_inp = page.locator("#image-code:visible").first
        send_btn = page.locator("#vericode-frame:visible").first
        if cap_img.count() <= 0 or cap_inp.count() <= 0 or send_btn.count() <= 0:
            return False, since_ms, "提交页缺少图形验证码或获取验证码控件"
        shot = adapter.sessions.artifact_path(adapter.channel_id, "apply_captcha")
        cap_img.screenshot(path=str(shot))
        try:
            cap_code, _ = resolve_captcha_code(
                challenges=adapter.challenges,
                image_path=shot,
                spec=captcha_solver.CaptchaSpec(label="广东依申请公开提交图形验证码"),
                channel=adapter.channel_id,
                attempt=attempt,
                first_caption="",
                retry_caption="",
                allow_human_fallback=False,
            )
        except AdapterError as exc:
            last_err = str(exc)
            try:
                cap_img.click(timeout=2000)
                page.wait_for_timeout(700)
            except Exception:
                # Captcha image refresh click is best-effort before next OCR attempt.
                pass
            continue
        cap_inp.fill(cap_code)
        sms_send_state.update(done=False, ok=False, error="")
        since_ms = int(time.time() * 1000) - 2000
        send_btn.click(timeout=5000)
        _await_sms_dispatch(page, sms_send_state)
        if sms_send_state["ok"]:
            return True, since_ms, ""
        last_err = sms_send_state["error"] or "图形验证码未通过"
        dismiss_alert_modal(page)
        page.wait_for_timeout(800)
    return False, since_ms, last_err


def verify_apply_sms_code(adapter: Any, page: Any, *, env: Mapping[str, str] = os.environ) -> dict[str, Any] | None:
    """Solve pre-submit graphic captcha, trigger SMS OTP via relay, and fill #code."""
    import sms_relay as sr

    env_dict = dict(env)
    if not sr.is_sms_relay_configured(env_dict, autonomous=True):
        return _needs_input("当前环境未配置静默短信中继，无法自动完成提交前短信验证（确认尚未提交）。")
    sms_send_state: dict[str, Any] = {"done": False, "ok": False, "error": ""}
    words = sr.CHANNEL_SMS_DEFAULTS.get(adapter.channel_id, {}).get("keywords") or ("政务短信平台", "信息公开")
    listener = lambda resp: capture_captcha_api_response(resp, sms_send_state)
    page.on("response", listener)
    try:
        with ExitStack() as stack:
            if not _acquire_sms_lease(stack, adapter.channel_id, words, env_dict):
                return _needs_input("静默短信拦截租约申请失败，未能进入提交验证（确认尚未提交）。")
            ok_sent, since_ms, last_err = _dispatch_apply_sms(adapter, page, sms_send_state)
            if not ok_sent:
                return _needs_input(f"提交前发送短信验证码失败（确认尚未提交）：{last_err}")
            try:
                otp = sr.poll_sms_otp(
                    adapter.channel_id,
                    since_ms=since_ms,
                    keywords=words,
                    timeout_seconds=58.0,
                    env=env_dict,
                    extract=sr.unique_login_code,
                )
            except sr.SmsRelayError as exc:
                return _needs_input(f"未能在规定时间内收到短信验证码（确认尚未提交）：{exc}")
            if not otp:
                return _needs_input("未读到有效的提交短信验证码（确认尚未提交）。")
            code_loc = page.locator("#code").first
            if code_loc.count() > 0:
                code_loc.fill(otp)
    finally:
        try:
            page.remove_listener("response", listener)
        except Exception:
            # Listener teardown is best-effort on closed pages.
            pass
    return None


def _collect_validation_tips(page: Any) -> str:
    tips: list[str] = []
    try:
        err_locs = page.locator(".error-tip:visible")
        for idx in range(min(err_locs.count(), 5)):
            t = err_locs.nth(idx).inner_text(timeout=500).strip()
            if t:
                tips.append(t)
    except Exception:
        # Optional inline tip inspection; fall through to alert modal text.
        pass
    try:
        m_txt = page.locator("#alert-modal:visible .text").first.inner_text(timeout=500).strip()
        if m_txt:
            tips.append(m_txt)
    except Exception:
        # Optional modal text inspection.
        pass
    return "；".join(dict.fromkeys(tips)) or "未弹出确认提交窗口"


def await_confirm_modal(page: Any) -> dict[str, Any] | None:
    """Click #submit-btn and ensure #confirm-modal opens without client-side errors."""
    page.locator("#submit-btn:visible").first.click(timeout=5000)
    for _ in range(10):
        try:
            if page.locator("#confirm-modal:visible").count() > 0:
                return None
            if page.locator("#alert-modal:visible").count() > 0:
                return _needs_input("表单前端校验未通过（确认尚未提交）：" + _collect_validation_tips(page))
        except Exception:
            # Poll again until either modal renders or attempts exhaust.
            pass
        page.wait_for_timeout(300)
    return _needs_input("表单前端校验未通过（确认尚未提交）：" + _collect_validation_tips(page))


def trigger_final_submit(page: Any) -> None:
    """Single-shot click inside #confirm-modal and await POST navigation."""
    expect_nav = getattr(page, "expect_navigation", None)
    confirm_btn = page.locator("#confirm-modal:visible .okBtn").first
    if callable(expect_nav):
        try:
            with expect_nav(wait_until="domcontentloaded", timeout=30000):
                confirm_btn.click(timeout=5000)
        except Exception:
            # Some responses stay on page via XHR or timeout after POST; inspect page below.
            pass
    else:
        confirm_btn.click(timeout=5000)
        try:
            page.wait_for_load_state("domcontentloaded", timeout=20000)
        except Exception:
            # Load-state wait is best-effort for synthetic pages.
            pass
    page.wait_for_timeout(2000)


def collect_server_errors(page: Any, after_url: str) -> list[str]:
    """Read server-side validation rejections when submission remains on /apply."""
    server_errors: list[str] = []
    try:
        raw_cfg_errs = page.evaluate(
            "() => (window._CONFIG && window._CONFIG.errors) ? Object.values(window._CONFIG.errors).flat() : []"
        )
        if isinstance(raw_cfg_errs, list):
            server_errors.extend(str(x).strip() for x in raw_cfg_errs if str(x).strip())
    except Exception:
        # window._CONFIG is absent on success pages or mock pages.
        pass
    if "/apply" in after_url.lower():
        try:
            if page.locator("#alert-modal:visible").count() > 0:
                txt = page.locator("#alert-modal:visible .text").first.inner_text(timeout=1000).strip()
                if txt:
                    server_errors.append(txt)
        except Exception:
            # Alert modal check is best-effort after POST.
            pass
    return server_errors


def _capture_receipt_and_parse(
    adapter: Any,
    page: Any,
    *,
    approval_id: str,
    target_url: str,
    before_body: str,
    payload: Mapping[str, Any] | None = None,
    pre_review: dict[str, Any] | None = None,
    env: Mapping[str, str] = os.environ,
) -> dict[str, Any]:
    from submission_evidence import checked_execution

    shot = adapter.sessions.artifact_path(adapter.channel_id, "submit_receipt")
    try:
        page.screenshot(path=str(shot), full_page=True)
        os.chmod(shot, 0o600)
    except Exception:
        # Receipt screenshot is best-effort; receipt verification relies on DOM evidence.
        pass
    shot_str = str(shot) if shot.is_file() else ""
    after_url = str(getattr(page, "url", "") or target_url)
    try:
        after_body = page.inner_text("body")
    except Exception:
        # Fallback to empty text so missing evidence fails closed to SUBMISSION_UNKNOWN.
        after_body = ""
    server_errors = collect_server_errors(page, after_url)
    if server_errors and "/apply" in after_url.lower():
        return _needs_input(
            "平台服务端校验驳回（确认尚未提交）：" + "；".join(dict.fromkeys(server_errors))[:220],
            portal_url=after_url,
            screenshot=shot_str,
        )
    evidence, code = submission_text_evidence(after_body, before_body, _RECEIPT_KEYWORDS)
    if evidence or code:
        res = {
            "ok": True,
            "confirmed": True,
            "status": "SUBMITTED",
            "approval_id": approval_id,
            "receipt_no": code,
            "completed_by": f"receipt_keyword:{evidence or code}",
            "portal_url": after_url,
            "screenshot": shot_str,
            "detail": evidence or code,
        }
        if pre_review is not None:
            res["pre_submit_review"] = pre_review
        submission_audit.attach_post_submit_review({"channel": adapter.channel_id, "payload": payload or {}}, res, page_text=after_body, env=env)
        return checked_execution({"channel": adapter.channel_id}, res)
    return {
        "ok": False,
        "confirmed": False,
        "status": "SUBMISSION_UNKNOWN",
        "approval_id": approval_id,
        "portal_url": after_url,
        "screenshot": shot_str,
        "detail": "表单提交后未检测到明确受理编号或成功回执，已锁定防重。",
    }


def submit_native_ysqgk_apply_form(
    adapter: Any,
    page: Any,
    *,
    approval_id: str,
    payload: Mapping[str, Any],
    target_url: str,
    env: Mapping[str, str] = os.environ,
) -> dict[str, Any]:
    """Deterministically fill, verify via captcha+SMS, and submit ysqgk.gd.gov.cn/<unit_id>/apply?type=1."""
    form = load_ysqgk_form_values(payload, env=env)
    if err := validate_applicant_form(form, env=env):
        return err
    if err := verify_page_target_unit(page, target_url):
        return err
    fill_native_apply_fields(page, form)
    with tempfile.TemporaryDirectory(prefix="ysqgk_img_") as tmp_name:
        tmp_dir = Path(tmp_name)
        try:
            os.chmod(tmp_dir, 0o700)
        except OSError:
            pass  # Best-effort tightening of temp directory permissions.
        if err := upload_native_attachments(page, payload, tmp_dir, env=env):
            return err
        if err := verify_apply_sms_code(adapter, page, env=env):
            return err
        pre_review = submission_review.verify_ysqgk_dom_before_submit(page, payload, form, target_url, env=env)
        if not pre_review["passed"]:
            return _needs_input("提交前页面复核未通过（确认尚未提交）：" + "；".join(pre_review["mismatches"]), pre_submit_review=pre_review)
        try:
            before_body = page.inner_text("body")
        except Exception:
            # Default to empty before_body when synthetic page lacks inner_text.
            before_body = ""
        if err := await_confirm_modal(page):
            return err
        trigger_final_submit(page)
        return _capture_receipt_and_parse(
            adapter, page, approval_id=approval_id, target_url=target_url,
            before_body=before_body, payload=payload, pre_review=pre_review, env=env,
        )


def _optional_tg_notifiers(env: Mapping[str, str]) -> tuple[Any, Any]:
    tg_tok = str(env.get("TELEGRAM_BOT_TOKEN") or "").strip()
    tg_cid = str(env.get("TELEGRAM_CHAT_ID") or "").strip()
    if not (tg_tok and tg_cid):
        return None, None
    try:
        import tg_client as _tg

        return (
            lambda p, cap: _tg.tg_send_photo(tg_tok, tg_cid, p, cap),
            lambda m: _tg.tg_send_text(tg_tok, tg_cid, m),
        )
    except ImportError:
        return None, None


def _run_web_agent_fallback(
    adapter: Any,
    page: Any,
    approval_id: str,
    payload: Mapping[str, Any],
    target_url: str,
    env: Mapping[str, str],
) -> dict[str, Any]:
    import auth_challenge as ac
    import web_agent_runner as war
    from submission_evidence import checked_execution

    organ = str(payload.get("target_organ") or payload.get("organ") or "").strip()
    summary = str(payload.get("summary") or "").strip()
    field_values, upload_map = build_ysqgk_web_agent_inputs(payload, organ, summary, env)
    send_photo, send_text = _optional_tg_notifiers(env)
    runner = war.WebAgentRunner(
        session_mgr=adapter.sessions,
        channel=adapter.channel_id,
        artifact_dir=adapter.sessions.artifacts_dir,
        challenge_store=ac.AuthChallengeStore(),
        notify_photo_fn=send_photo,
        notify_text_fn=send_text,
    )
    agent_goal = str(payload.get("agent_goal") or "").strip() or adapter._default_ysqgk_agent_goal(organ, summary)
    result = runner.run(
        page,
        goal=agent_goal,
        portal_url=target_url,
        field_values=field_values,
        upload_map=upload_map,
        allow_final_submit=True,
        approval_id=approval_id,
        max_steps=int(payload.get("max_steps") or 18),
        replay_distilled=bool(payload.get("replay_distilled", True)),
    )
    return checked_execution({"channel": adapter.channel_id}, result)


def commit_live_ysqgk_submission(
    adapter: Any,
    approval_id: str,
    payload: Mapping[str, Any],
    *,
    env: Mapping[str, str] = os.environ,
) -> dict[str, Any]:
    """Execute live government information disclosure submission (native apply?type=1 with WebAgent fallback)."""
    organ = str(payload.get("target_organ") or payload.get("organ") or "").strip()
    target_review = submission_review.review_pre_submit_target(adapter.channel_id, payload, env=env)
    if not target_review["passed"]:
        return _needs_input("提交前目标复核未通过（确认尚未提交）：" + "；".join(target_review["mismatches"]), pre_submit_review=target_review)
    resolved_entry, recipient_verified, _ = adapter._resolve_apply_target(payload)
    if not recipient_verified:
        return _needs_input(
            f"未找到受理机关「{organ or '未指定'}」对应的广东政府信息公开平台单位编号（unit_id），"
            "为防止错发至默认受理机关已确认尚未提交；请在请求中补充 unit_id / portal_url，"
            "或在 channels.local.json / GD_YSQGK_UNIT_MAP_JSON 中配置该机关映射后重试。"
        )
    from playwright.sync_api import sync_playwright

    target_url = to_apply_form_url(resolved_entry)
    with adapter.sessions.profile_lock(adapter.channel_id) as profile, sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(profile),
            executable_path=sm.resolve_chromium_bin(),
            headless=True,
            viewport={"width": 1366, "height": 900},
            user_agent=sm.DESKTOP_USER_AGENT,
            args=sm.DESKTOP_CHROMIUM_ARGS,
        )
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.set_default_timeout(30000)
            adapter.sessions.restore_browser(ctx, adapter.channel_id)
            resp = page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(1800)
            if login_feedback.page_site_down(page, resp):
                return _needs_input(f"{adapter.display_name}网站暂时打不开或正在维护，已确认尚未提交，请稍后重试。")
            if page.locator("#apply-form").count() > 0 and page.locator("#submit-btn").count() > 0:
                return adapter._submit_native_ysqgk_apply_form(
                    page,
                    approval_id=approval_id,
                    payload=dict(payload),
                    target_url=target_url,
                )
            return _run_web_agent_fallback(adapter, page, approval_id, payload, target_url, env)
        finally:
            ctx.close()
