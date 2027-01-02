#!/usr/bin/env python3
"""Quick-login SMS and graphic-captcha helpers for gd_ysqgk."""
from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit


def is_ysqgk_list_url(url: str) -> bool:
    """Return True only when the URL path (never hostname) points to a ysqgk list/query endpoint."""
    path = urlsplit(str(url or "")).path.lower()
    if any(skip in path for skip in ("/img_captcha", "/captcha", "/getuserinfo")):
        return False
    if "api/wechat/businesses" in path or "/businesses" in path:
        return True
    return any(k in path for k in ("apply", "ysq", "list", "query", "search"))


def capture_captcha_api_response(resp: Any, captcha_api: dict[str, Any]) -> bool:
    """Inspect ysqgk api/wechat/captcha responses and update captcha_api in place."""
    url = str(getattr(resp, "url", "") or "").lower()
    if "api/wechat/captcha" not in url or getattr(resp, "status", 0) not in (200, 400, 422):
        return False
    try:
        body = resp.json()
    except (ValueError, RuntimeError, TypeError):
        return False
    if isinstance(body, dict) and "errcode" in body:
        captcha_api["done"] = True
        captcha_api["ok"] = body.get("errcode") in (0, "0")
        captcha_api["error"] = str(body.get("errmessage") or body.get("msg") or "")
        return True
    return False


def click_sms_tab(page: Any) -> None:
    """Select an explicit SMS login tab when the portal exposes multiple auth tabs."""
    for tab_txt in ("短信登录", "验证码登录", "手机验证码登录", "短信验证码登录"):
        tab = page.locator(f"text={tab_txt} >> visible=true").first
        if tab.count() > 0:
            try:
                tab.click()
                page.wait_for_timeout(600)
                return
            except Exception:
                # Optional tab click may fail if already active or hidden; try next label.
                continue


def solve_query_picture(page: Any, run: Any, cap_inp: Any) -> str:
    """Solve the query-page graphic captcha if present and return the filled code."""
    import ai_page_helper as aph
    import captcha_solver

    if not cap_inp.count():
        return ""
    image = aph.find_nearby_captcha_image(
        page,
        cap_inp,
        extra_selectors=(".with-captcha-image:visible",),
        trigger_focus=False,
    )
    run.picture(cap_inp, image, captcha_solver.CaptchaSpec(label="广东依申请公开图形验证码"))
    try:
        val = cap_inp.input_value(timeout=1000)
        return val.strip() if isinstance(val, str) else ""
    except Exception:
        # Reading back the filled input is best-effort for sessionStorage replay.
        return ""


def dismiss_alert_modal(page: Any) -> None:
    """Dismiss #alert-modal if visible after a rejected captcha attempt."""
    try:
        ok_btn = page.locator("#alert-modal:visible .okBtn").first
        if ok_btn.count() > 0:
            ok_btn.click(timeout=2000)
    except Exception:
        # Modal may auto-close before click; proceed to next retry step.
        pass


def request_sms_with_retry(
    page: Any,
    run: Any,
    cap_inp: Any,
    send_btn: Any,
    captcha_api: dict[str, Any],
    cap_code: str,
) -> str:
    """Click send_btn and retry once with a refreshed graphic captcha when api/wechat/captcha rejects."""
    from quick_login import Incomplete

    max_attempts = 2 if cap_inp.count() else 1
    for attempt in range(max_attempts):
        if attempt > 0:
            if getattr(run.site, "remaining_sms", 0) <= 0:
                raise Incomplete("picture_code")
            dismiss_alert_modal(page)
            page.wait_for_timeout(700)
            run.feedback.reset()
            cap_code = solve_query_picture(page, run, cap_inp)
        captcha_api.update(done=False, ok=False, error="")
        run.click(send_btn, "send")
        for _ in range(6):
            if captcha_api["done"]:
                break
            page.wait_for_timeout(400)
        if not captcha_api["done"] or captcha_api["ok"]:
            return cap_code
        if attempt + 1 >= max_attempts:
            run.feedback.reset()
            raise Incomplete("picture_code")
    return cap_code


def locate_otp_input(page: Any, cap_inp: Any) -> Any:
    """Locate the SMS OTP field without accidentally matching #imageCaptcha."""
    otp_inp = page.locator(
        "input#captcha:visible, input[placeholder*='短信']:visible, "
        "input[name*='sms']:visible, input[name*='code']:visible, input[placeholder*='验证码']:visible"
    ).first
    if otp_inp.count() and cap_inp.count():
        try:
            if otp_inp.get_attribute("id") == "imageCaptcha":
                return page.locator(
                    "input#captcha:visible, input[placeholder*='短信']:visible, input[placeholder*='验证码']:visible"
                ).last
        except Exception:
            # Attribute inspection is best-effort on mock or detached locators.
            pass
    return otp_inp


def persist_query_session_args(page: Any, mobile: str, otp: str, cap_code: str) -> None:
    """Persist query-args in sessionStorage so check_session replays live when total == 0."""
    try:
        page.evaluate(
            """(args) => {
                try {
                    if (!sessionStorage.getItem('query-args')) {
                        sessionStorage.setItem('query-args', JSON.stringify(args));
                    }
                } catch (e) {}
            }""",
            {"phone": mobile, "captcha": otp, "imageCode": cap_code},
        )
    except Exception:
        # SessionStorage persistence is best-effort and must not fail a verified login.
        pass


def await_query_login_outcome(
    adapter: Any,
    page: Any,
    run: Any,
    api_state: dict[str, Any],
    mobile: str,
    otp: str,
    cap_code: str,
) -> str:
    """Poll after submitting the query-page SMS OTP until verified, rejected, or timed out."""
    from quick_login import Incomplete

    for _ in range(24):
        page.wait_for_timeout(500)
        if api_state["ok"]:
            adapter._verified_query_page = page
            run.feedback.reset()
            persist_query_session_args(page, mobile, otp, cap_code)
            return "sms"
        if api_state["error"]:
            run.feedback.reset()
            raise Incomplete("sms")
        if adapter._is_logged_in_page(page):
            run.feedback.reset()
            return "sms"
        run.inspect()
    raise Incomplete("timeout")
