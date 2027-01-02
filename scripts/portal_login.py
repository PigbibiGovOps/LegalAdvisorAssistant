#!/usr/bin/env python3
"""Layered portal login: password -> SMS code -> QR fallback.

Credentials come only from protected env vars; codes are read from the silent SMS relay when
configured, otherwise relayed through Telegram. QR mode sends the image to Telegram and waits
for the scan. It never prints or stores credentials/codes.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ai_page_helper as aph  # noqa: E402
from login_sites import LoginSite, NavigationFailure, UntrustedRedirect, fill_builtin, site_name, origin
import channel_login
import chat_login
from channel_login import save as _save_generic_auth_ok
import login_controls
import login_forms
import portal_takeover
import takeover_jobs
import login_loop
import private_trace
import auth_challenge as ac  # noqa: E402
import captcha_solver as cs  # noqa: E402
from portal_takeover import _is_generic_logged_in, _run_generic_takeover, load_requested
import session_manager as sm  # noqa: E402
import sms_relay as sr  # noqa: E402
import tg_client as tg  # noqa: E402
CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "portal_logins.json"


def load_site(site: str, path: Path | str | None = None) -> dict[str, Any]:
    data = json.loads(Path(path or CONFIG_PATH).read_text(encoding="utf-8"))
    cfg = (data.get("sites") or {}).get(site)
    if not isinstance(cfg, dict):
        raise RuntimeError(f"未配置的登录站点：{site}")
    return cfg


def _notify(message: str, **kwargs):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if token and chat:
        try:
            tg.tg_send_text(token, chat, message, **kwargs)
            return True
        except Exception:
            pass
    return False


import portal_sms_helpers as psh


def _use_background_lease(interactive, env=None):
    target_env = os.environ if env is None else env
    auto_flag = True if not interactive else None
    return (not interactive or sr.is_autonomous_mode(target_env)) and sr.is_sms_relay_configured(
        target_env, autonomous=auto_flag
    )


def _wait_sms_code(
    site: str,
    preset: str,
    since_ms: int,
    timeout_seconds: float,
    *,
    allow_human_fallback: bool = True,
    site_label: str = "",
    use_relay: bool = True,
    env: dict[str, str] | os._Environ[str] | None = None,
    keywords: tuple[str, ...] | None = None,
    hold: Any = None,
) -> str | None:
    """Wait for SMS OTP via silent PushPlus intercept first; only ask Telegram when human fallback is allowed."""
    return psh.wait_sms_code(
        site, since_ms, timeout_seconds,
        allow_human_fallback=allow_human_fallback, site_label=site_label, use_relay=use_relay,
        env=env, keywords=keywords, hold=hold, sr_mod=sr, notify_fn=_notify,
    )


def _notify_photo(photo_path: Path, caption: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if token and chat and photo_path.is_file():
        try:
            tg.tg_send_photo(token, chat, photo_path, caption)
        except Exception:
            pass


def _solve_graphic(
    page,
    mgr: sm.SessionManager,
    *,
    site: str = "12309",
    site_label: str = "12309",
    allow_human_fallback: bool = False,
    attempt: int = 1,
    timeout_seconds: float = 240.0,
    input_locator: Any = None,
    extra_image_selectors: tuple[str, ...] | list[str] = (),
    notify_photo_fn: Any = None,
    fresh_image: bool | None = None,
    pause: Any = None,
    remember_image=None,
) -> str | None:
    policy = cs.CaptchaPolicy.load()
    loc = aph.find_nearby_captcha_image(
        page, input_locator=input_locator,
        extra_selectors=extra_image_selectors, trigger_focus=input_locator is not None)
    if loc is None:
        return None
    shot = mgr.artifact_path(site, f"login_captcha_{attempt}")
    pixels = loc.screenshot(path=str(shot))
    if remember_image and isinstance(pixels, bytes):
        remember_image(pixels)
    auto = attempt <= max(1, policy.max_auto_attempts) if fresh_image is None else fresh_image
    if policy.enabled and auto:
        result = cs.solve_captcha(shot, login_forms.picture_spec(input_locator, site_label), policy=policy)
        if result is not None:
            return result.code
    if not allow_human_fallback:
        return None
    store = ac.AuthChallengeStore()
    chl = store.create_challenge(channel=site, kind="captcha", ttl_seconds=int(timeout_seconds))
    caption = f"请把{site_label}这张图里的验证码回给我。"
    if notify_photo_fn is not None:
        notify_photo_fn(shot, caption)
    else:
        _notify_photo(shot, caption)
    started = time.monotonic()
    try:
        return store.wait_for_code(str(chl["challenge_id"]), timeout_seconds=timeout_seconds)
    except ac.AuthChallengeError:
        if fresh_image is not None:
            raise
        return None
    except Exception:
        return None
    finally:
        if pause:
            pause(time.monotonic() - started)


def _logged_in(page, success_text: str) -> bool:
    if "login" in page.url.lower():
        return False
    try:
        return page.locator(f"text={success_text}").count() > 0 or page.locator("text=个人中心").count() > 0
    except Exception:
        return True


AUTH_MODE_PRIORITY: tuple[str, ...] = ("password", "sms", "qr")


def order_auth_modes(modes: list[str] | tuple[str, ...] | None) -> list[str]:
    """Enforce universal UX auth priority: silent password > SMS > QR scan."""
    raw = [str(m).strip().lower() for m in (modes or AUTH_MODE_PRIORITY) if str(m).strip()]
    rank = {m: idx for idx, m in enumerate(AUTH_MODE_PRIORITY)}
    deduped: list[str] = []
    for m in raw:
        if m in rank and m not in deduped:
            deduped.append(m)
    if not deduped:
        return list(AUTH_MODE_PRIORITY)
    deduped.sort(key=lambda m: rank[m])
    return deduped


def _configured_login(cfg, mode, env, allow_human_fallback):
    user, pwd, phone = (next((env[k].strip() for k in cfg.get(field, ()) if env.get(k, "").strip()), "")
                        for field in ("user_env", "pwd_env", "phone_env"))
    modes = [mode] if mode in {"password", "sms", "qr"} else order_auth_modes(list(cfg.get("modes") or AUTH_MODE_PRIORITY))
    if not allow_human_fallback:
        modes = [m for m in modes if m != "qr"]
    return user, pwd, phone, modes


def login(
    site: str,
    *,
    mode: str = "auto",
    timeout: int = 240,
    env: dict[str, str] | None = None,
    allow_human_fallback: bool = True,
) -> dict[str, Any]:
    env = dict(os.environ if env is None else env)
    cfg = load_site(site)
    if site == "court_online":
        return smart_login_url(site, cfg["login_url"], mode=mode, env=env, timeout=timeout, allow_web_takeover=False,
                               allow_human_fallback=allow_human_fallback)
    site_label = str(cfg.get("display_name") or site)
    from playwright.sync_api import sync_playwright

    mgr = sm.SessionManager()
    user, pwd, phone, modes = _configured_login(cfg, mode, env, allow_human_fallback)
    headed = str(env.get("PORTAL_LOGIN_HEADED", "")).strip().lower() in {"1", "true", "yes"}
    with mgr.profile_lock(site) as locked_prof, sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(locked_prof),
            executable_path=sm.resolve_chromium_bin(),
            headless=not headed,
            user_agent=sm.DESKTOP_USER_AGENT,
            args=sm.DESKTOP_CHROMIUM_ARGS,
            viewport={"width": 1440, "height": 1000},
        )
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            mgr.apply_browser_storage(ctx, site)
            page.goto(cfg["login_url"], wait_until="load", timeout=30000)
            page.wait_for_timeout(2000)
            if _logged_in(page, str(cfg.get("success_text") or "")):
                return {"ok": True, "status": "AUTH_OK", "method": "persistent_profile"}
            errors: list[str] = []
            for current in modes:
                try:
                    if current == "password":
                        if not (user and pwd):
                            errors.append("password: 未配置账号/密码")
                            continue
                        link = page.get_by_text(str(cfg.get("account_link_text") or ""), exact=False)
                        if link.count() > 0:
                            link.first.click()
                            page.wait_for_timeout(1200)
                        max_pwd_attempts = 2 if allow_human_fallback else 1
                        for pwd_attempt in range(1, max_pwd_attempts + 1):
                            import ai_page_helper as aph

                            acc_sel = str(cfg.get("account_selector") or "")
                            acc_loc, _ = aph.smart_locate(
                                page,
                                channel=site,
                                field_key="login_account",
                                description=f"{site_label} 账号/手机号/身份证号输入框",
                                selectors=[acc_sel] if acc_sel else [],
                            )
                            acc = acc_loc if acc_loc is not None else page.locator(acc_sel).first
                            fill_builtin(site, page, acc, user, typing_delay=30)

                            pwd_sel = str(cfg.get("password_selector") or "")
                            pwd_loc, _ = aph.smart_locate(
                                page,
                                channel=site,
                                field_key="login_password",
                                description=f"{site_label} 登录密码输入框",
                                selectors=[pwd_sel] if pwd_sel else [],
                            )
                            pwd_in = pwd_loc if pwd_loc is not None else page.locator(pwd_sel).first
                            fill_builtin(site, page, pwd_in, pwd, "pwd", typing_delay=30)

                            code_raw_sel = str(cfg.get("graphic_code_selector") or "input[placeholder='验证码']")
                            code_sel = page.locator(code_raw_sel)
                            if code_sel.count() > 0:
                                code = _solve_graphic(
                                    page,
                                    mgr,
                                    site=site, site_label=site_label, input_locator=code_sel.first,
                                    allow_human_fallback=allow_human_fallback,
                                    attempt=pwd_attempt,
                                    timeout_seconds=float(min(timeout, 240)),
                                )
                                if not code:
                                    break
                                code_sel.first.fill(code)
                            login_text = str(cfg.get("login_text") or "登录")
                            login_btn = page.get_by_text(login_text, exact=True)
                            if login_btn.count() > 0:
                                login_btn.last.click()
                            else:
                                healed_btn, _ = aph.smart_locate(
                                    page,
                                    channel=site,
                                    field_key="login_submit_btn",
                                    description=f"{site_label} 账号密码登录提交按钮",
                                    selectors=[f"button:has-text('{login_text}'):visible", "button[type='submit']:visible"],
                                )
                                if healed_btn is not None:
                                    healed_btn.click()
                                else:
                                    raise RuntimeError(f"未找到{site_label}登录按钮")
                            page.wait_for_timeout(3000)
                            if _logged_in(page, str(cfg.get("success_text") or "")):
                                mgr.save_browser_storage(ctx, page, site)
                                return {"ok": True, "status": "AUTH_OK", "method": "password"}
                            if pwd_attempt < max_pwd_attempts:
                                img = aph.find_nearby_captcha_image(page, trigger_focus=False)
                                if img is not None:
                                    try:
                                        img.click()
                                        page.wait_for_timeout(800)
                                    except Exception:
                                        pass
                        errors.append("password: 登录后仍未进入个人中心")
                    elif current == "sms":
                        if not phone:
                            errors.append("sms: 未配置手机号")
                            continue
                        phone_in = psh.ensure_sms_phone_input(page, cfg)
                        phone_in.wait_for(state="visible", timeout=15000)
                        fill_builtin(site, page, phone_in, phone, "phone", typing_delay=40)
                        page.wait_for_timeout(500)
                        if str(phone_in.input_value() or "").strip() != phone:
                            errors.append("sms: 手机号输入未生效")
                            continue
                        since, sent, otp = int(time.time() * 1000), False, None
                        sms_preset = str(cfg.get("sms_preset") or "").strip() or None
                        lease_acquired, lease_info, interactive_hold = False, None, None
                        sms_kw = psh.portal_sms_keywords(site, sr)
                        with contextlib.ExitStack() as lease_stack:
                            if _use_background_lease(allow_human_fallback, env=env):
                                try:
                                    lease_info = lease_stack.enter_context(sr.silent_sms_lease(site, **psh.lease_kwargs(sms_preset, env, allow_human_fallback, sms_kw)))
                                    lease_acquired = not bool((lease_info or {}).get("skipped"))
                                except sr.SmsRelayError as lease_exc:
                                    print(f"[portal_login] silent_sms_lease skipped ({site}): {type(lease_exc).__name__}: {lease_exc}", file=sys.stderr, flush=True)
                            else:
                                interactive_hold = psh.setup_interactive_hold(allow_human_fallback, sms_kw, env, lease_stack, sr)
                            for attempt in range(1, 3):
                                code = _solve_graphic(
                                    page,
                                    mgr,
                                    site=site, site_label=site_label,
                                    input_locator=login_forms.graphic_field(page),
                                    allow_human_fallback=(allow_human_fallback and attempt >= 2),
                                    attempt=attempt,
                                    timeout_seconds=float(min(timeout, 240)),
                                )
                                if code:
                                    code_inputs = page.locator("input[placeholder*='验证码']:visible")
                                    for idx in range(code_inputs.count()):
                                        cand = code_inputs.nth(idx)
                                        ph_text = str(cand.get_attribute("placeholder") or "")
                                        if "短信" not in ph_text:
                                            cand.fill(code)
                                            break
                                get_btn = page.locator("button.el-button--primary").filter(has_text="获取验证码").first
                                get_btn.wait_for(state="visible", timeout=20000)
                                since = time.time_ns() // 1000000
                                get_btn.click(timeout=10000)
                                page.wait_for_timeout(1500)
                                body = page.inner_text("body") or ""
                                if any(token in body for token in ("秒后", "重新发送", "已发送")):
                                    sent = True
                                    break
                                img = aph.find_nearby_captcha_image(page, trigger_focus=False)
                                if img is not None:
                                    try:
                                        img.click()
                                    except Exception:
                                        pass
                                page.wait_for_timeout(800)
                            if sent:
                                use_relay = psh.resolve_use_relay(lease_acquired, allow_human_fallback, env, sr)
                                otp = _wait_sms_code(
                                    site, str(sms_preset or ""), since, float(min(timeout, 180)),
                                    allow_human_fallback=allow_human_fallback, site_label=site_label,
                                    use_relay=use_relay, env=env, keywords=sms_kw, hold=interactive_hold,
                                )
                                psh.mark_portal_sms_read(sr, lease_info, otp, allow_human_fallback)
                        if not sent:
                            errors.append("sms: 获取验证码未成功（图形码或被拒）")
                            continue
                        if not otp:
                            errors.append("sms: 未收到短信验证码")
                            continue
                        fill_builtin(site, page, page.locator(str(cfg.get("sms_code_selector") or "input[placeholder*='短信验证码']")).first, otp, "phone", timeout=8000)
                        login_btn = page.locator(".el-button--primary").filter(has_text="登录").last
                        login_btn.click(timeout=10000)
                        page.wait_for_timeout(3000)
                        if _logged_in(page, str(cfg.get("success_text") or "")):
                            mgr.save_browser_storage(ctx, page, site)
                            return {"ok": True, "status": "AUTH_OK", "method": "sms"}
                        errors.append("sms: 登录后仍未进入个人中心")
                    elif current == "qr":
                        tab = page.get_by_text(str(cfg.get("qr_tab_text") or "扫码登录"), exact=False)
                        if tab.count() > 0:
                            tab.first.click()
                            page.wait_for_timeout(1200)
                        for _ in range(30):
                            ready = page.evaluate(
                                """() => Array.from(document.querySelectorAll("img")).some(i =>
                                     i.offsetWidth >= 150 && i.offsetHeight >= 150 && i.complete && i.naturalWidth > 0)"""
                            )
                            if ready:
                                break
                            page.wait_for_timeout(500)
                        pg_wait = page.wait_for_timeout(800)
                        shot = mgr.artifact_path(site, "login_qr")
                        target = None
                        for sel in ("canvas:visible", "img[src*='qr' i]:visible", ".qrcode:visible", "img[src*='yzw' i]:visible"):
                            loc = page.locator(sel).first
                            if loc.count() > 0:
                                box = loc.bounding_box() or {}
                                if box.get("width", 0) >= 150 and box.get("height", 0) >= 150:
                                    target = loc
                                    break
                        if target is None:
                            imgs = page.locator("img:visible")
                            best_area = 0
                            for idx in range(imgs.count()):
                                box = imgs.nth(idx).bounding_box() or {}
                                w, h = box.get("width", 0), box.get("height", 0)
                                if w >= 150 and h >= 150 and w * h > best_area:
                                    target = imgs.nth(idx)
                                    best_area = w * h
                        if target is not None:
                            target.screenshot(path=str(shot))
                        else:
                            page.screenshot(path=str(shot), full_page=False)
                        _notify(f"{site_label} 登录：请用手机扫码完成登录（扫完自动保存，无需打开网页）。")
                        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
                        chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
                        if token and chat and shot.is_file():
                            try:
                                tg.tg_send_photo(token, chat, shot, f"请用手机扫码登录 {site_label}")
                            except Exception:
                                pass
                        deadline = time.time() + min(timeout, 180)
                        while time.time() < deadline:
                            page.wait_for_timeout(1500)
                            if _logged_in(page, str(cfg.get("success_text") or "")):
                                mgr.save_browser_storage(ctx, page, site)
                                return {"ok": True, "status": "AUTH_OK", "method": "qr", "screenshot": str(shot)}
                        errors.append("qr: 扫码超时")
                except Exception as exc:
                    errors.append(f"{current}: {type(exc).__name__}: {exc}")
            return {"ok": False, "status": "AUTH_REQUIRED", "errors": errors}
        finally:
            ctx.close()


def capture(site: str, profile_dir: str, *, timeout: int = 30) -> dict[str, Any]:
    """Export an already-logged-in browser profile (e.g. the MCP browser) into the site session."""
    cfg = load_site(site)
    from playwright.sync_api import sync_playwright

    mgr = sm.SessionManager()
    profile = Path(profile_dir).expanduser()
    if not profile.is_dir():
        return {"ok": False, "status": "PROFILE_MISSING", "profile": str(profile)}
    import io_utils

    lock_sec = max(15.0, float(timeout))
    with io_utils.file_lock(profile.parent / f".{profile.name}.capture", timeout_seconds=lock_sec), mgr.profile_lock(site, timeout_seconds=lock_sec), sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(profile),
            executable_path=sm.resolve_chromium_bin(),
            headless=True,
            user_agent=sm.DESKTOP_USER_AGENT,
            args=sm.DESKTOP_CHROMIUM_ARGS,
            viewport={"width": 1440, "height": 1000},
        )
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(cfg["login_url"], wait_until="load", timeout=30000)
            page.wait_for_timeout(2500)
            if not _logged_in(page, str(cfg.get("success_text") or "")):
                return {"ok": False, "status": "AUTH_REQUIRED", "profile": str(profile)}
            path = mgr.save_browser_storage(ctx, page, site)
            return {"ok": True, "status": "CAPTURED", "storage": str(path)}
        finally:
            ctx.close()


def _dismiss_harmless_overlays(page: Any) -> bool:
    """Close harmless landing-page promo/notice overlays that intercept clicks (never clicks business submit buttons)."""
    dismissed = False
    close_selectors = (
        ".activity-modal-wrap .close:visible",
        ".activity-modal-wrap [class*='close' i]:visible",
        ".el-dialog__headerbtn:visible",
        ".ant-modal-close:visible",
        ".layui-layer-close:visible",
        "[aria-label='Close']:visible",
        "[aria-label='关闭']:visible",
        "button:text-is('我知道了'):visible",
        "button:text-is('关闭'):visible",
        "a:text-is('关闭'):visible",
    )
    for sel in close_selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() > 0:
                loc.click(timeout=1500)
                page.wait_for_timeout(400)
                dismissed = True
        except Exception:
            continue
    if not dismissed:
        try:
            page.keyboard.press("Escape")
            page.wait_for_timeout(300)
        except Exception:
            pass
    return dismissed


def _click_sso_entry_and_follow(ctx: Any, page: Any, entry_sel: str, *, checked=None) -> Any:
    """Click an SSO/login entry, dismissing blocking promo overlays and switching to any newly opened tab."""
    before_pages = len(getattr(ctx, "pages", []) or [])
    target = checked or page.locator(entry_sel).first
    try:
        target.click(timeout=5000)
    except Exception:
        if checked is not None:
            raise
        _dismiss_harmless_overlays(page)
        try:
            target.click(timeout=5000)
        except Exception:
            target.click(timeout=5000, force=True)
    page.wait_for_timeout(800)
    pages = getattr(ctx, "pages", None) or []
    if len(pages) > before_pages:
        new_page = pages[-1]
        try:
            new_page.wait_for_load_state("domcontentloaded", timeout=15000)
        except Exception:
            pass
        try:
            new_page.wait_for_timeout(400)
        except Exception:
            pass
        return new_page
    return page


def _inspect(site, page, env, revisited=False):
    for hop in range(4):
        site.check_page(page)
        frame = login_forms.form_frame(page)
        site.check_page(frame)
        if portal_takeover._is_generic_logged_in(page, revisited=revisited and hop == 0):
            return page, frame, {"state": "already_logged_in"}
        recon = login_forms.inspect_patterns(frame, site, env)
        site.check_page(frame)
        if recon.get("state") == "already_logged_in" and not _is_generic_logged_in(page):
            recon["state"] = "unknown"
        if login_loop.learned(origin(frame.url)) and recon.get("state") not in ("already_logged_in", "sso_redirect"):
            return page, frame, dict(recon, replay=True)
        entry = (recon.get("selectors") or {}).get("sso_entry")
        if recon.get("state") != "sso_redirect" or not entry or hop == 3:
            break
        try:
            checked = login_forms.control(frame.locator(entry).first)
            meta = login_controls.probe(checked)
            if isinstance(meta, dict):
                login_controls.guard(meta, origin(frame.url))
            opened = _click_sso_entry_and_follow(page.context, frame, entry, checked=checked)
        except Exception:
            site.check_page(frame)
            break
        if opened != frame:
            page = opened
    return page, frame, recon


def _adaptive(form):
    loop = login_loop.LoginLoop(form)
    try:
        method = loop.run()
        if not method and getattr(form.site, "phone_view", False) is True:
            form.steps = [step for value, step in loop.route if value == form.value]
            form.method = loop.method or form.method
    except (UntrustedRedirect, ac.AuthChallengeError):
        raise
    except Exception:
        form.check()
        method = ""
    return method, loop.problem, loop.note


def _try_method(form, name):
    try:
        result = getattr(form, name)()
        if result == "ok":
            form.site.check_page(form.page)
        return result
    except (UntrustedRedirect, ac.AuthChallengeError):
        raise
    except Exception:
        form.check()
        return ""


def _before_qr(form, replay):
    if replay:
        method, problem, note = _adaptive(form)
        if any((method, problem, note, form.submission)):
            return method, problem, note
    for current in AUTH_MODE_PRIORITY[:2]:
        if current == "sms" and isinstance(getattr(form, "submission", None), portal_takeover.Submission):
            return _adaptive(form)
        result = _try_method(form, current)
        if result == "ok":
            if form.steps and not replay:
                login_loop.LoginLoop(form).save()
            return current, "", ""
    if replay or result == "register" or form.switch_qr is True:
        return "", result, ""
    method, issue, note = _adaptive(form)
    return method, issue or result, note


def _run_forms(form, replay=False, mode="auto"):
    if mode in AUTH_MODE_PRIORITY:
        return mode if _try_method(form, mode) == "ok" else ""
    method, problem, note = _before_qr(form, replay)
    if method:
        return method
    if form.site.interactive and problem not in ("register", "unverified"):
        phone = getattr(form.site, "phone_view", False) is True
        if phone and not problem:
            if answer := portal_takeover.remaining(form):
                return _run_forms_after_choice(form) if answer == "choice" else answer
        elif note and not problem and not chat_login.managed():
            form.send(note)
        scanned = portal_takeover.try_qr(form, _try_method) if phone else _try_method(form, "qr") == "ok"
        if scanned:
            return "qr"
    return login_forms.stopped(form, problem)


def _run_forms_after_choice(form):
    method, issue, _ = _before_qr(form, False)
    if method:
        return method
    if issue:
        return "stop"
    return "qr" if portal_takeover.try_qr(form, _try_method) else ""


def _try_login(ctx, site, mgr, target, env, send, photo, current=None):
    page, revisited = channel_login.start_page(ctx, site, mgr, target, current, load_requested)
    page, frame, recon = _inspect(site, page, env, revisited)
    site.check_page(page)
    method = "persistent_profile"
    if recon.get("state") == "already_logged_in" and getattr(site, "fresh", False):
        return login_forms.login_feedback.failure(site)
    if recon.get("state") != "already_logged_in":
        form = login_forms.Form(site, mgr, page, frame, recon.get("selectors") or {}, env, send,
                                photo, _solve_graphic, _is_generic_logged_in)
        manual = site.mode == "takeover" or takeover_jobs.replay()
        method = "" if manual else login_forms.run_checked(form, _run_forms, recon.get("replay"), site.mode, _adaptive)
        if not method and site.phone_view:
            method = _run_generic_takeover(form)
        page = form.page
        if not method or method == "stop":
            return login_forms.login_feedback.failure(site)
    site.check_page(page)
    return _save_generic_auth_ok(mgr, ctx, page, site.channel, method)


def _attempt(site, target, mgr, env, send, photo):
    from playwright.sync_api import sync_playwright

    headed = str(env.get("PORTAL_LOGIN_HEADED", "")).strip().lower() in {"1", "true", "yes"}
    with mgr.profile_lock(site.channel) as prof, sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(prof), executable_path=sm.resolve_chromium_bin(),
            headless=not headed, user_agent=sm.DESKTOP_USER_AGENT, args=sm.DESKTOP_CHROMIUM_ARGS,
            viewport={"width": 1440, "height": 1000},
        )
        try:
            if getattr(site, "fresh", False) is True:
                with ctx.browser.new_context(user_agent=sm.DESKTOP_USER_AGENT) as clean:
                    return _try_login(clean, site, mgr, target, env, send, photo)
            return _try_login(ctx, site, mgr, target, env, send, photo)
        finally:
            ctx.close()


@takeover_jobs.resumable
@private_trace.trace_login
def smart_login_url(
    channel: str,
    url: str,
    *,
    display_name: str = "",
    user_env: list[str] | tuple[str, ...] = (),
    pwd_env: list[str] | tuple[str, ...] = (),
    phone_env: list[str] | tuple[str, ...] = (),
    mode: str = "auto",
    timeout: int = 240,
    env: dict[str, str] | None = None,
    allow_human_fallback: bool = True,
    allow_web_takeover: bool = True,
    notify_photo_fn: Any = None,
    notify_text_fn: Any = None,
    session_mgr: sm.SessionManager | None = None, adapter=None, current=None, max_attempts=3, fresh=False,
) -> dict[str, Any]:
    """Adapt login to the live page within the credential set’s trusted origins."""
    ch = sm._safe_channel(channel)
    target = str(url or "").strip()
    resolved = dict(os.environ if env is None else env)
    interactive = allow_human_fallback and not sr.is_autonomous_mode(resolved)
    send, photo = notify_text_fn or _notify, notify_photo_fn or _notify_photo
    mgr = session_mgr or sm.SessionManager()
    failure = {"ok": False, "status": "AUTH_REQUIRED", "reason": "origin"}
    if not origin(target):
        return failure
    site = LoginSite(ch, target, (user_env, pwd_env, phone_env), resolved, send,
                     interactive=interactive, timeout=timeout)
    site.phone_view = interactive and allow_web_takeover and getattr(site, "channel", ch) != "court_online"
    if not site.trusted:
        private_trace.login("click", refused="origin")
        return failure
    channel_login.configure(site, adapter, ch, mode, max_attempts, fresh)
    return channel_login.run(site, mgr, adapter, current, lambda: _run_site(
        site, target, mgr, resolved, send, photo, current))


def _run_site(site, target, mgr, resolved, send, photo, current):
    for _ in range(4):
        try:
            if current is not None:
                return _try_login(current.context, site, mgr, target, resolved, send, photo, current=current)
            return _attempt(site, target, mgr, resolved, send, photo)
        except UntrustedRedirect as exc:
            if not site.authorize(origin(str(exc))):
                break
        except NavigationFailure:
            private_trace.login("reload", refused="navigation")
            break
        except ac.AuthChallengeError:
            private_trace.login("click", refused="challenge")
            break
    return login_forms.login_feedback.failure(site)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Layered portal login (configured site or arbitrary unseen URL)")
    ap.add_argument("--site", default="", help="Configured site key in config/portal_logins.json")
    ap.add_argument("--url", default="", help="Arbitrary unseen portal URL for Muse-style adaptive login")
    ap.add_argument("--channel", default="", help="Session channel key when using --url")
    ap.add_argument("--display-name", default="", help="Human-readable portal name when using --url")
    ap.add_argument("--user-env", action="append", default=[], help="Protected env var name(s) for account/username")
    ap.add_argument("--pwd-env", action="append", default=[], help="Protected env var name(s) for password")
    ap.add_argument("--phone-env", action="append", default=[], help="Protected env var name(s) for phone number")
    ap.add_argument("--mode", default="auto", choices=["auto", "password", "sms", "qr", "capture", "takeover"])
    ap.add_argument("--profile", default="", help="With --mode capture: logged-in browser profile dir")
    ap.add_argument("--timeout", type=int, default=240)
    ap.add_argument("--silent", action="store_true", help="Disable Telegram human fallback & QR scan (password + silent SMS only)")
    ap.add_argument("--no-web-takeover", action="store_true", help="Disable Plan 1A live takeover fallback for --url")
    args = ap.parse_args(argv)
    if args.url:
        ch = (args.channel or args.site or "web_portal").strip()
        res = smart_login_url(
            ch,
            args.url,
            display_name=args.display_name or ch,
            user_env=args.user_env,
            pwd_env=args.pwd_env,
            phone_env=args.phone_env,
            mode=args.mode,
            timeout=args.timeout,
            allow_human_fallback=not args.silent,
            allow_web_takeover=not args.no_web_takeover,
        )
    elif args.site:
        if args.mode == "capture":
            if not args.profile:
                ap.error("--mode capture requires --profile")
            res = capture(args.site, args.profile, timeout=args.timeout)
        else:
            res = login(args.site, mode=args.mode, timeout=args.timeout, allow_human_fallback=not args.silent)
    else:
        ap.error("Either --site or --url is required")
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())
