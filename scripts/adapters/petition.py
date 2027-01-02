#!/usr/bin/env python3
"""Online petition adapter: regional/hierarchical routing, Guangdong Unified SSO, detail fetch, and gated submit."""
from __future__ import annotations

import datetime as dt
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from petition_window import today_in_china, date as _parse_date_ymd, STATUS, expired
from petition_closures import baseline_row, closed, PetitionList, browser, load_detail, session
from approval_web_payload import petition_uses_web_plan
from .web_portal import WebPortalAdapter
from petition_form_fields import _infer_gd_petition_category, _normalize_gd_category_token, fill_category, fill_location, matches_choices
from approval_files import execution_record, file_scope, prepared_files
import channel_login
import login_feedback
from quick_login import Incomplete
import private_trace as trace
from submission_index import petition_fields, list_fields
from watch_progress import overdue
import approval_store as aps
import petition_receipts as receipts
from submission_content import petition_form
import auth_challenge as ac
import session_manager as sm
import sms_relay as sr

from .base import (
    AdapterError, PreSubmissionError,
    BaseChannelAdapter,
    append_receipt_to_ledger,
    resolve_petition_portal,
)


DEFAULT_PETITION_WINDOW_DAYS = 180
_CHINA_TZ = dt.timezone(dt.timedelta(hours=8))


def _petition_quota_used_today(store: aps.ApprovalStore, *, exclude_id: str = "") -> bool:
    today_cn = dt.datetime.fromtimestamp(time.time(), _CHINA_TZ).date()
    try:
        records = store.list_records()
    except Exception:
        return False
    for rec in records:
        if str(rec.get("channel") or "") != "petition":
            continue
        if exclude_id and str(rec.get("approval_id") or "") == exclude_id:
            continue
        if str(rec.get("status") or "") not in {"SUBMITTED", "SUBMISSION_UNKNOWN"}:
            continue
        ts_raw = rec.get("committed_at") or rec.get("created_at") or 0
        try:
            ts = float(ts_raw)
        except (TypeError, ValueError):
            continue
        if ts > 0 and dt.datetime.fromtimestamp(ts, _CHINA_TZ).date() == today_cn:
            return True
    return False


class PetitionAdapter(BaseChannelAdapter):
    """网上信访平台（按所属级别与地域直达：省/市/区/国家级；广东省支持省级主入口统一身份认证后省市区通用）."""

    channel_id = "petition"
    display_name = "网上信访平台（稀缺配额）"
    GD_PROVINCIAL_HUB_URL = "https://ts.gdwsxf.gd.gov.cn/web/index"
    requires_call_brief = False

    def __init__(
        self,
        *,
        approval_store: aps.ApprovalStore | None = None,
        session_mgr: sm.SessionManager | None = None,
        challenge_store: ac.AuthChallengeStore | None = None,
        region: str = "",
        level: str = "",
    ) -> None:
        super().__init__(
            approval_store=approval_store,
            session_mgr=session_mgr,
            challenge_store=challenge_store,
        )
        self.region = region.strip()
        self.level = level.strip()
        self.portal_info = resolve_petition_portal(region=self.region, level=self.level)
        self.portal_key = str(self.portal_info.get("portal_key") or "national")
        self.display_name = str(self.portal_info.get("display_name") or self.display_name)
        self.session_key = str(self.portal_info.get("session_group") or f"petition_{self.portal_key}")

    @property
    def is_guangdong_unified_portal(self) -> bool:
        return self.session_key == "petition_guangdong"

    @property
    def login_origin_url(self) -> str:
        """Guangdong unified SSO MUST start at the provincial hub before visiting city/district URLs."""
        if self.is_guangdong_unified_portal:
            return self.GD_PROVINCIAL_HUB_URL
        return self.portal_url

    @property
    def portal_url(self) -> str:  # type: ignore[override]
        return str(self.portal_info.get("portal_url") or "https://wsxf.gjxfj.gov.cn/")

    def _goto_with_retry(self, page: Any, url: str) -> Any:
        last_exc: Exception | None = None
        for attempt in range(4):
            try:
                response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
                if "/web/detail?" in url and (not response or not response.ok or page.url != url):
                    raise AdapterError("信访详情页未能完整读取")
                page.wait_for_timeout(1200)
                if not page.url.startswith("chrome-error"):
                    try:
                        body_head = (page.inner_text("body") or "")[:300]
                    except Exception:
                        body_head = ""
                    if "ERR_EMPTY_RESPONSE" not in body_head and "didn’t send any data" not in body_head:
                        return response
                last_exc = RuntimeError(f"页面返回空响应（ERR_EMPTY_RESPONSE）：{url}")
            except Exception as exc:
                last_exc = exc
            if attempt < 3:
                page.wait_for_timeout(1500)
        if last_exc is not None:
            raise last_exc

    def login_takeover(
        self,
        *,
        ttl_seconds: int = 300,
        on_ready_fn=None,
        on_qr_fn=None,
        allow_web_takeover: bool = True,
    ) -> dict[str, Any]:
        return sm.run_playwright_takeover(
            session_mgr=self.sessions,
            channel=self.session_key,
            portal_url=self.login_origin_url,
            is_logged_in_fn=self._is_logged_in_page,
            before_capture_fn=self._prepare_login_page,
            on_ready_fn=on_ready_fn,
            on_qr_fn=on_qr_fn,
            ttl_seconds=ttl_seconds,
            allow_web_takeover=allow_web_takeover,
        )

    def _prepare_login_page(self, page: Any) -> None:
        if "zhxf.sz.gov.cn" in page.url.lower() and page.locator("text=登录/注册 >> visible=true").count() == 0:
            try:
                page.evaluate(
                    "() => { try { localStorage.clear(); sessionStorage.clear();"
                    " sessionStorage.setItem('__advisor_restored', '1'); } catch (e) {} }"
                )
                page.context.clear_cookies()
                page.reload(wait_until="domcontentloaded")
                for _ in range(10):
                    page.wait_for_timeout(500)
                    if page.locator("text=登录/注册 >> visible=true").count() > 0:
                        break
            except Exception:
                pass
        sz_login = page.locator("text=登录/注册 >> visible=true").first
        if sz_login.count() > 0:
            try:
                try:
                    sz_login.scroll_into_view_if_needed(timeout=3000)
                except Exception:
                    pass
                sz_login.click()
                page.wait_for_timeout(1200)
                dlg = page.locator(".el-dialog:visible, [role=dialog]:visible").last
                if dlg.count() > 0:
                    cb = dlg.locator(".el-checkbox, input[type=checkbox]").first
                    if cb.count() > 0:
                        try:
                            cb.scroll_into_view_if_needed(timeout=3000)
                        except Exception:
                            pass
                        cb.click()
                        page.wait_for_timeout(400)
                    go = dlg.locator(".dialog-footer-sure:visible, button:has-text('去登录'):visible, a:has-text('去登录'):visible").first
                    if go.count() == 0:
                        go = dlg.locator("text=去登录 >> visible=true").first
                    if go.count() == 0:
                        go = dlg.get_by_text("去登录", exact=True).first
                    if go.count() > 0:
                        try:
                            go.scroll_into_view_if_needed(timeout=3000)
                        except Exception:
                            pass
                        go.click()
                        for _ in range(18):
                            page.wait_for_timeout(800)
                            if "tyrz.gd.gov.cn" in page.url.lower():
                                break
                return
            except Exception:
                pass
        # Guangdong petition (`ts.gdwsxf.gd.gov.cn`) uses `#loginw` to open the layui login modal
        for sel in ("#loginw:visible", "a:has-text('登录'):visible"):
            loc = page.locator(sel)
            if loc.count() > 0:
                try:
                    loc.first.click()
                    page.wait_for_timeout(1500)
                    return
                except Exception:
                    pass

    @staticmethod
    def _is_shenzhen_logged_in(page: Any, url: str) -> bool:
        if "code=" in url or page.locator("text=登录/注册 >> visible=true").count() > 0:
            return False
        try:
            has_auth = bool(page.evaluate("() => Boolean(localStorage.getItem('gzpc_token') && localStorage.getItem('gzpc_userInfo'))"))
        except Exception:
            # Treat inaccessible localStorage as unauthenticated on Shenzhen portal.
            return False
        return has_auth and page.locator("text=退出登录 >> visible=true").count() > 0

    def _is_logged_in_page(self, page: Any) -> bool:
        url = page.url.lower()
        on_sso_or_pwd = (
            "login" in url
            or "signin" in url
            or "passport" in url
            or "sso" in url
            or "tyrz.gd.gov.cn" in url
            or page.locator("#loginw:visible").count() > 0
            or page.locator("#B_sjhm:visible").count() > 0
            or page.locator("input[type='password']:visible").count() > 0
        )
        if on_sso_or_pwd:
            return False
        if "zhxf.sz.gov.cn" in url:
            return self._is_shenzhen_logged_in(page, url)
        if page.locator("text=登录/注册 >> visible=true").count() > 0:
            return False
        has_workspace_marker = (
            page.locator("#loginy:visible").count() > 0
            or page.locator("a[onclick*='loginOut']:visible").count() > 0
            or page.locator("text=退出登录 >> visible=true").count() > 0
            or page.locator("text=我的信访 >> visible=true").count() > 0
            or page.locator("text=我的诉求 >> visible=true").count() > 0
            or page.locator("text=投诉请求 >> visible=true").count() > 0
            or page.locator("text=个人中心 >> visible=true").count() > 0
        )
        return bool(has_workspace_marker)

    authenticate_with_sms_or_telegram_captcha = channel_login.login

    def _click_with_ai_fallback(
        self,
        page: Any,
        *,
        field_key: str,
        selectors: list[str],
        goal_desc: str,
    ) -> bool:
        """Try deterministic/L0 selectors first, then fall back to ai_page_helper L2 self-healing."""
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0:
                    loc.click()
                    return True
            except Exception:
                continue
        try:
            import ai_page_helper

            loc, res = ai_page_helper.smart_locate(
                page,
                channel=self.session_key,
                field_key=field_key,
                description=goal_desc,
                selectors=selectors,
            )
            if loc is not None and res.get("ok"):
                loc.click()
                return True
        except Exception:
            return False
        return False

    @staticmethod
    def _find_guangdong_qr_locator(page: Any) -> Any | None:
        """Locate the rendered 粤信签 / 统一认证 QR element across img/canvas/layout variants."""
        specific_selectors = (
            "img.qrcode:visible",
            "img[class*='qr' i]:visible",
            "img[alt*='二维码']:visible",
            "img[src*='qr' i]:visible",
            "img[src*='yxq' i]:visible",
            "canvas[class*='qr' i]:visible",
            ".qrcode canvas:visible",
            ".qr-code canvas:visible",
            "canvas:visible",
        )
        for sel in specific_selectors:
            locs = page.locator(sel)
            for idx in range(locs.count()):
                loc = locs.nth(idx)
                try:
                    box = loc.bounding_box() or {}
                    w = float(box.get("width") or 0)
                    h = float(box.get("height") or 0)
                    if w < 120 or h < 120:
                        continue
                    ratio = w / h if h > 0 else 0
                    if not (0.7 <= ratio <= 1.4):
                        continue
                    tag = str(loc.evaluate("el => el.tagName.toLowerCase()") or "")
                    if tag == "img":
                        loaded = bool(loc.evaluate("el => Boolean(el.complete && el.naturalWidth > 0)"))
                        if not loaded:
                            continue
                    return loc
                except Exception:
                    continue

        # Generic fallback: largest loaded near-square visible image (>=140x140)
        imgs = page.locator("img:visible")
        best_loc = None
        best_area = 0.0
        for idx in range(imgs.count()):
            loc = imgs.nth(idx)
            try:
                box = loc.bounding_box() or {}
                w = float(box.get("width") or 0)
                h = float(box.get("height") or 0)
                if w < 140 or h < 140:
                    continue
                ratio = w / h if h > 0 else 0
                if not (0.75 <= ratio <= 1.35):
                    continue
                loaded = bool(loc.evaluate("el => Boolean(el.complete && el.naturalWidth > 0)"))
                if not loaded:
                    continue
                area = w * h
                if area > best_area:
                    best_area = area
                    best_loc = loc
            except Exception:
                continue
        return best_loc

    def _quick_login(self, run):
        page = run.page
        resp = self._goto_with_retry(page, self.login_origin_url)
        page.wait_for_timeout(2500)
        run.check()
        if login_feedback.page_site_down(page, resp):
            raise Incomplete("site_down")
        if self._is_logged_in_page(page):
            return "persistent_profile"
        self._prepare_login_page(page)
        if "tyrz.gd.gov.cn" in page.url.lower():
            page.wait_for_timeout(1200)
            run.check()
            if self._click_with_ai_fallback(
                page,
                field_key="gd_sso_pwd_tab",
                selectors=["text=账密登录 >> visible=true", "text=账号密码登录 >> visible=true"],
                goal_desc="广东省统一身份认证页的「账密登录」切换标签",
            ):
                page.wait_for_timeout(800)
            run.guangdong_sso(self.portal_info.get("sms_preset") or "guangdong-sso-auth")
            page.wait_for_timeout(1000)
            return "password"
        if "zhxf.sz.gov.cn" in page.url.lower():
            raise Incomplete("page_changed")
        if not self.is_guangdong_unified_portal:
            return self._regional_login(run)
        if run.site.env.get("GD_SSO_PREFER_PASSWORD", "1").lower() in {"0", "false", "off", "no"}:
            raise Incomplete("unavailable")
        return self._authenticate_guangdong_unified_sso(run)

    def _authenticate_guangdong_unified_sso(self, run):
        page = run.page
        sso_btn = page.locator("#login:visible, a:has-text('统一认证登录'):visible, button:has-text('统一认证登录'):visible").first
        run.require(sso_btn).click()
        for _ in range(15):
            page.wait_for_timeout(1000)
            if "tyrz.gd.gov.cn" in page.url.lower():
                break
        else:
            raise Incomplete("timeout")
        page.wait_for_timeout(1500)
        run.check()
        if self._click_with_ai_fallback(
            page,
            field_key="gd_sso_pwd_tab",
            selectors=["text=账密登录 >> visible=true", "text=账号密码登录 >> visible=true"],
            goal_desc="广东省统一身份认证页的「账密登录」切换标签",
        ):
            page.wait_for_timeout(800)
        run.guangdong_sso(self.portal_info.get("sms_preset") or "guangdong-sso-auth")
        page.wait_for_timeout(1000)
        return "password"

    def _regional_login(self, run):
        import ai_page_helper
        import captcha_solver
        page, pwd = run.page, run.pwd
        if not pwd:
            for tab_txt in ("短信登录", "验证码登录", "手机验证码登录"):
                tab = page.get_by_text(tab_txt)
                if tab.count() > 0 and tab.first.is_visible():
                    tab.first.click()
                    page.wait_for_timeout(800)
                    break

        # Fill account / phone number
        user_input = page.locator(
            "#B_sjhm:visible, #A_zjhm:visible, "
            "input[placeholder*='手机']:visible, input[placeholder*='账号']:visible, "
            "input[placeholder*='身份证']:visible, input[type='tel']:visible, input[type='text']:visible"
        ).first
        run.fill(user_input, run.user or run.phone, "account_or_phone")
        pwd_input = page.locator("#A_mm:visible, input[type='password']:visible").first
        password = bool(pwd and pwd_input.count())
        if password:
            run.fill(pwd_input, pwd, "pwd")
        cap_input = page.locator(
            "#B_picyzm:visible, #A_picyzm:visible, "
            "input[placeholder*='图形']:visible, input[placeholder*='图片']:visible, "
            "input[name*='pic_yzm']:visible, input[name*='captcha']:visible, input[name*='verifyCode']:visible"
        ).first
        cap_img = (
            ai_page_helper.find_nearby_captcha_image(
                page,
                cap_input,
                extra_selectors=(
                    "img.picyzm-sms:visible",
                    ".layui-layer img[src*='verifyImage']:visible",
                    "#picyzm:visible",
                    "img[src*='verifyImage']:visible",
                ),
                trigger_focus=False,
            )
            if cap_input.count() > 0
            else None
        )
        if cap_input.count():
            run.picture(cap_input, cap_img, captcha_solver.CaptchaSpec(label="网上信访图形验证码"))
        send_btn = page.locator(
            "#smsBtn:visible, button:has-text('发送短信'):visible, "
            "button:has-text('获取验证码'):visible, button:has-text('发送验证码'):visible, "
            "a:has-text('获取验证码'):visible, span:has-text('获取验证码'):visible"
        ).first
        if send_btn.count() > 0:
            otp = run.sms(send_btn, self.portal_info.get("sms_preset") or "guangdong-sso-auth")
            otp_input = page.locator(
                "#B_yzm:visible, input[placeholder*='短信']:visible, "
                "input[name*='sms']:visible, input[name*='code']:visible"
            ).first
            run.fill(otp_input, otp, "phone")
        elif not password:
            raise Incomplete("page_changed")
        login_btn = page.locator(
            "#phoneLogin:visible, #normalLogin:visible, "
            "button.denglu-button:visible, button:has-text('登录'):visible, "
            "button:has-text('登 录'):visible, input[type='submit']:visible"
        ).first
        run.click(login_btn, "password" if password else "confirm")
        run.wait(8)
        page.wait_for_timeout(800)
        return "password" if password else "sms"

    def check_session(self) -> dict[str, Any]:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return self.sessions.write_metadata(
                self.session_key,
                status="AUTH_REQUIRED",
                auth_method="playwright_missing",
                note="当前环境未安装 Playwright，无法探测网上信访平台会话",
            )
        chrome_bin = sm.resolve_chromium_bin()
        with self.sessions.profile_lock(self.session_key) as profile, sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                executable_path=chrome_bin,
                headless=True,
                viewport={"width": 1280, "height": 860},
                user_agent=sm.DESKTOP_USER_AGENT,
                args=sm.DESKTOP_CHROMIUM_ARGS,
            )
            try:
                self.sessions.restore_browser(ctx, self.session_key)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                sz_expired = [False]
                page.on("response", lambda r: sz_expired.__setitem__(0, True) if "user/user/info" in str(getattr(r, "url", "")) and getattr(r, "status", 0) == 401 else None)
                resp = self._goto_with_retry(page, self.portal_url)
                page.wait_for_timeout(2500)
                if not sz_expired[0] and self._is_logged_in_page(page):
                    self.sessions.persist_authenticated_context(self.session_key, ctx, page)
                    return self.sessions.write_metadata(
                        self.session_key,
                        status="AUTH_OK",
                        auth_method="persistent_profile",
                        note=f"{self.display_name}持久化会话有效",
                    )
                if login_feedback.page_site_down(page, resp):
                    return {
                        "channel": self.session_key,
                        "status": "SITE_DOWN",
                        "reason": "site_down",
                        "auth_method": "site_down",
                        "portal_key": self.portal_key,
                        "portal_url": self.portal_url,
                        "note": f"{self.display_name}网站暂时打不开，稍后自动重试",
                        "last_checked_at": int(time.time()),
                    }
                shot = self.sessions.artifact_path(self.session_key, "login_page")
                page.screenshot(path=str(shot), full_page=False)
                meta = self.sessions.write_metadata(
                    self.session_key,
                    status="AUTH_REQUIRED",
                    auth_method="guangdong_unified_sso" if self.is_guangdong_unified_portal else "sms_or_takeover",
                    note=f"{self.display_name}需要登录验证",
                )
                meta["portal_key"] = self.portal_key
                meta["portal_url"] = self.portal_url
                meta["screenshot"] = str(shot)
                meta["sms_relay_ready"] = sr.is_sms_relay_configured()
                return meta
            finally:
                ctx.close()

    @staticmethod
    def _regional_rows(page, limit, packet_observer=None):
        import portal_packet_observer as ppo

        obs = packet_observer or ppo.PortalPacketObserver(page)
        for label in ("办理查询", "我的信访", "个人中心", "投诉记录"):
            loc = page.locator(f"text={label} >> visible=true").first
            if loc.count():
                try:
                    loc.click(timeout=6000)
                    page.wait_for_timeout(2500)
                except Exception:
                    return obs.extract_petition_rows(limit=limit)
                break
        dom_rows = trace.read_table(page, {"petition_no": "信访编号", "summary": "标题"}, limit)
        if dom_rows:
            return dom_rows
        return obs.extract_petition_rows(limit=limit)

    @trace.reading("list")
    def fetch_petitions(
        self,
        *,
        limit: int = 100,
        within_days: int = DEFAULT_PETITION_WINDOW_DAYS,
        today: dt.date | None = None,
    ) -> dict[str, Any]:
        """Read-only fetch of submitted petitions & reply progress within `within_days` (default 180 days / 6 months).

        For Guangdong (`petition_guangdong`), opens `/web/handlequery`, paginates across
        pages until older than `within_days`, and captures `complaintapi/getTsjyxxList`
        while stripping personal identity/phone/address fields.
        """
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise AdapterError("当前环境未安装 Playwright，无法查询网上信访办理进度") from exc

        ref_day = today or today_in_china()
        items: list[dict[str, Any]] = []
        within_days = min(180, within_days) if within_days > 0 else 180
        collection = PetitionList(ref_day, within_days, session(self))
        raw_gd_items = collection.rows

        with browser(self, sync_playwright, sm) as (ctx, page):
            import portal_packet_observer as ppo

            pkt_obs = None if self.is_guangdong_unified_portal else ppo.PortalPacketObserver(ctx)
            resp = None
            if self.is_guangdong_unified_portal:
                query_url = self.portal_url.replace("/web/index", "/web/handlequery")
                collection.read(page, query_url, self._goto_with_retry, limit)
            else:
                resp = self._goto_with_retry(page, self.portal_url)
                page.wait_for_timeout(2500)
            if not self._is_logged_in_page(page):
                if login_feedback.page_site_down(page, resp):
                    return {
                        "ok": False,
                        "status": "SITE_DOWN",
                        "reason": "site_down",
                        "channel": self.channel_id,
                        "portal_key": self.portal_key,
                        "portal_url": self.portal_url,
                        "detail": f"{self.display_name}网站暂时打不开，稍后自动重试",
                        "petitions": [],
                    }
                self.sessions.write_metadata(
                    self.session_key,
                    status="AUTH_REQUIRED",
                    auth_method="session_expired",
                    note=f"{self.display_name}会话未登录或已过期，需先登录验证",
                )
                return {
                    "ok": False,
                    "status": "AUTH_REQUIRED",
                    "channel": self.channel_id,
                    "portal_key": self.portal_key,
                    "portal_url": self.portal_url,
                    "detail": f"{self.display_name}尚未登录或会话已过期，请先触发登录。",
                    "petitions": [],
                }
            if self.is_guangdong_unified_portal and not collection.received:
                return dict(trace.unreadable(self.channel_id), petitions=[])
            if self.is_guangdong_unified_portal:
                seen_ids: set[str] = set()
                for row in raw_gd_items:
                    rid = str(row.get("xfjbh") or row.get("recordid") or "")
                    if rid and rid in seen_ids:
                        continue
                    if rid:
                        seen_ids.add(rid)
                    raw_blzt = int(row["blzt"])
                    status_txt = STATUS[raw_blzt]
                    tsnr = str(row.get("tsnr") or "").strip()
                    first_line = next((ln.strip() for ln in tsnr.splitlines() if ln.strip()), "")
                    sub_s = str(row.get("xfrqDisplay") or "")
                    cls_s = str(row.get("bjsjDisplay") or "")
                    sub_dt = _parse_date_ymd(sub_s)
                    cls_dt = _parse_date_ymd(cls_s)
                    days_sub = (ref_day - sub_dt).days if sub_dt is not None else None
                    days_cls = (ref_day - cls_dt).days if cls_dt is not None else None
                    items.append(
                        {
                            "record_id": str(row.get("recordid") or ""),
                            **list_fields(row),
                            "status": status_txt,
                            "purpose": str(row.get("xfmd") or ""),
                            "category": str(row.get("nrfl") or ""),
                            "location": str(row.get("sfd") or ""),
                            "target_organ": str(row.get("bfyrhdw") or ""),
                            "submitted_at": sub_s,
                            "closed_at": cls_s,
                            "days_since_submit": days_sub,
                            "days_since_close": days_cls,
                            "summary": first_line[:90],
                        }
                    )
                    if len(items) >= limit:
                        break
            else:
                items = self._regional_rows(page, limit, packet_observer=pkt_obs)
                if not items:
                    return dict(trace.unreadable(self.channel_id), petitions=[])
                if pkt_obs is not None and pkt_obs.has_more_petition_rows(len(items)):
                    collection.failed = True
            self.sessions.save_session_state(self.session_key, ctx, self.portal_url)
            self.sessions.write_metadata(
                self.session_key,
                status="AUTH_OK",
                auth_method="persistent_profile",
                note=f"{self.display_name}持久化会话有效（已拉取近 {within_days} 天信访 {len(items)} 条）",
            )

        return {
            "ok": True,
            "status": "AUTH_OK",
            "channel": self.channel_id,
            "portal_key": self.portal_key,
            "portal_url": self.portal_url,
            "window_days": within_days, **collection.cursor,
            "list_verified": collection.received and not collection.failed,
            "fetched_at": int(time.time()),
            "count": len(items),
            "petitions": items,
            "incomplete": collection.failed, "skipped_rows": collection.skipped,
            **({"detail": "这次没能查全信访记录，先把查到的内容给你。"} if collection.failed else {}),
        }

    @staticmethod
    def parse_gd_detail_lines(lines: list[str]) -> dict[str, Any]:
        """Parse sanitized Guangdong petition detail lines and detect procedural blank closures."""
        from petition_closures import parse_detail

        return parse_detail(lines)

    @trace.reading("detail")
    def fetch_petition_detail(self, record_id: str) -> dict[str, Any]:
        """Read-only fetch of handling timeline & official reply notices for a Guangdong petition record."""
        rid = record_id.strip()
        if not rid:
            raise AdapterError("查询信访详情失败：缺少 record_id")
        if not self.is_guangdong_unified_portal:
            raise AdapterError("当前仅支持广东省网上信访平台的详情抓取")
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise AdapterError("当前环境未安装 Playwright，无法查询信访详情") from exc

        from urllib.parse import quote
        detail_url = self.portal_url.replace("/web/index", f"/web/detail?id={quote(rid, safe='')}")
        with browser(self, sync_playwright, sm) as (ctx, page):
            lines = load_detail(page, detail_url)
            if not self._is_logged_in_page(page):
                return {"ok": False, "status": "AUTH_REQUIRED", "record_id": rid}
            parsed = self.parse_gd_detail_lines(lines)
            if parsed.get("incomplete"):
                return dict(trace.unreadable(self.channel_id, "detail", "status"), record_id=rid)
            if not session(self):
                self.sessions.save_session_state(self.session_key, ctx, self.portal_url)
            return dict(ok=True, status="AUTH_OK", record_id=rid, detail_url=detail_url, **parsed)

    @staticmethod
    def summarize_petition_updates(
        snapshot: dict[str, Any],
        prev_snapshot: dict[str, Any] | None = None,
        *,
        today: dt.date | None = None,
        within_days: int = DEFAULT_PETITION_WINDOW_DAYS,
        notify_state: dict[str, Any] | None = None,
    ) -> list[dict[str, str]]:
        """Detect actionable petition status changes and 6-month statutory deadline alerts."""
        ref_day = today or today_in_china()
        alerts: list[dict[str, str]] = []
        seen_milestones: list[str] = notify_state.setdefault("petitions", []) if notify_state is not None else []
        seen_set = set(seen_milestones)

        def _emit_milestone(mkey: str, tag: str, summary: str) -> None:
            if notify_state is not None and mkey in seen_set:
                return
            if not baseline:
                alerts.append(dict(petition_fields(item), tag=tag, summary=summary, case_ref=pid, overdue=True, notify_immediate=True))
            if notify_state is not None:
                seen_milestones.append(mkey)
                seen_set.add(mkey)
                if len(seen_milestones) > 400:
                    del seen_milestones[:-400]

        prev_map = {str(x.get("petition_no") or x.get("record_id") or ""): str(x.get("status") or "")
                    for x in ((prev_snapshot or {}).get("petitions") or [])}
        for item in snapshot.get("petitions") or []:
            pid = str(item.get("petition_no") or item.get("record_id") or "")
            st = str(item.get("status") or "")
            summ = str(item.get("target_organ") or "承办单位")[:50]
            sub_s = str(item.get("submitted_at") or "")
            closed_at = str(item.get("closed_at") or "")
            sub_dt = _parse_date_ymd(sub_s)
            cls_dt = _parse_date_ymd(closed_at)
            days_cls = (ref_day - cls_dt).days if cls_dt is not None else item.get("days_since_close")

            if expired(item, ref_day, within_days):
                continue

            baseline = baseline_row(prev_snapshot, prev_map, pid, sub_dt, cls_dt)
            if baseline:
                item["historical"] = True
            elif pid and prev_map.get(pid) != st:
                extra = f"（{closed_at}）" if closed_at else ""
                tag = "信访状态更新"
                if closed(st):
                    tag = "信访已办结/需核查是否实质答复"
                elif "不予" in st:
                    tag = "信访不予受理"
                alerts.append(dict(petition_fields(item), tag=tag, petition_no=pid, summary=f"{summ}的信访有了进展，{st}{extra}。"))

            if not pid:
                continue

            # Statutory supervision milestones within 6 months (Petition Regulation Art. 23/34/35)
            if milestone := overdue(item, st, sub_dt, ref_day):
                key, tag, detail = milestone
                _emit_milestone(f"{pid}|{key}", tag, f"给{summ}的信访，{detail}。")
            elif closed(st) and isinstance(days_cls, int) and 25 <= days_cls <= 30:
                _emit_milestone(
                    f"{pid}|review30",
                    "信访30日复查期临近",
                    f"{summ}在 {closed_at} 办结了这件信访。请尽快核对收到答复的日期，看看是否需要复查。",
                )
        return alerts

    def _fill_guangdong_petition_form(
        self,
        payload: dict[str, Any],
        *,
        do_submit: bool = False,
    ) -> dict[str, Any]:
        """Prefill Guangdong Online Petition (`/web/xfmd` -> `/web/complaint`) and capture full-page preview.

        When `do_submit=False`: strictly stops BEFORE clicking `提交` and returns preview screenshot path.
        When `do_submit=True`: ONLY invoked from `commit()` after `verify_ready_for_commit`, clicks `提交`,
        and requires explicit `saveTsjyxx` `code == '200'` + `searchCode` receipt.
        """
        try:
            from playwright.sync_api import Error as BrowserError, sync_playwright
        except ImportError as exc:
            raise AdapterError("当前环境未安装 Playwright，无法操作广东省网上信访表单") from exc

        summary = str(payload.get("summary") or "").strip()
        form = petition_form(payload)
        body_text = form["body"]
        if not body_text:
            raise PreSubmissionError("广东信访表单预填失败：缺少正文 body_text 或 body_file")
        xfmd_val = form["purpose"]
        occurred_date = form["date"]
        city_name, district_name, address_detail = form["city"], form["district"], form["address"]
        cat_path = form["categories"]
        attachments = [Path(p).expanduser().resolve() for p in (payload.get("attachments") or [])]
        for att in attachments:
            if not att.is_file():
                raise PreSubmissionError(f"附件不存在：{att}")

        chrome_bin = sm.resolve_chromium_bin()
        xfmd_url = self.portal_url.replace("/web/index", "/web/xfmd")

        with self.sessions.profile_lock(self.session_key) as profile, sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                executable_path=chrome_bin,
                headless=True,
                viewport={"width": 1280, "height": 960},
                user_agent=sm.DESKTOP_USER_AGENT,
                args=sm.DESKTOP_CHROMIUM_ARGS,
            )
            started = False
            try:
                self.sessions.restore_browser(ctx, self.session_key)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                self._goto_with_retry(page, xfmd_url)
                page.wait_for_timeout(1500)
                if not self._is_logged_in_page(page):
                    raise PreSubmissionError("广东省网上信访会话未就绪或已过期，请先完成统一认证登录")

                # Step 1: Select purpose & four 'No' radios, then advance to /web/complaint
                page.evaluate(
                    """(xfmdVal) => {
                        const pairs = [["xfmd", xfmdVal], ["fhyj", "0"], ["xzfy", "0"], ["zccj", "0"], ["fysl", "0"]];
                        for (const [name, val] of pairs) {
                            const inp = document.querySelector("input[name='" + name + "'][value='" + val + "']");
                            if (inp && inp.nextElementSibling) inp.nextElementSibling.click();
                        }
                    }""",
                    xfmd_val,
                )
                page.wait_for_timeout(400)
                next_btn = page.locator("button:has-text('下一步')").first
                if next_btn.count() == 0:
                    raise PreSubmissionError("未在广东信访目的引导页定位到「下一步」按钮")
                next_btn.click()
                page.wait_for_timeout(3000)
                if "/complaint" not in page.url:
                    raise PreSubmissionError(f"未成功进入广东信访填报页（当前页：{page.url}）")

                # Step 2a-0: Respondent unit (required when purpose code is 04 / report)
                resp_unit = form["respondent"]
                if resp_unit:
                    resp_el = page.locator("input[name='bfyrhdw']:visible").first
                    if resp_el.count() > 0:
                        resp_el.fill(resp_unit)
                        page.wait_for_timeout(200)

                # Step 2a: Date
                if occurred_date:
                    page.evaluate(
                        """(d) => { const el = document.getElementById("beginTime"); if (el) el.value = d; }""",
                        occurred_date,
                    )

                fill_location(page, city_name, district_name, address_detail)

                fill_category(page, cat_path)
                if do_submit and not matches_choices(page, form):
                    raise PreSubmissionError("网页选中的地区或问题类别与确认时不一致，请重新核对。")

                # Step 2d: Public disclosure radio (required by complaint.js; default 'No' for privacy)
                allow_pub = form["public"]
                pub_title = "是" if allow_pub else "否"
                pub_val = "1" if allow_pub else "0"
                page.evaluate(
                    """([t, v]) => {
                        const inp = document.querySelector("input[name='sfgk'][title='" + t + "']")
                            || document.querySelector("input[name='sfgk'][value='" + v + "']")
                            || document.querySelector("input[name='sfgk'][value='" + t + "']");
                        if (inp && inp.nextElementSibling) inp.nextElementSibling.click();
                    }""",
                    [pub_title, pub_val],
                )
                page.wait_for_timeout(250)

                # Step 2e: Body text
                nr = page.locator("#nr").first
                if nr.count() == 0:
                    raise PreSubmissionError("未定位到广东信访投诉内容输入框 (#nr)")
                nr.fill(body_text)
                page.wait_for_timeout(400)

                # Step 2e: Sequential attachment upload via WebUploader
                uploaded_count = 0
                for att in attachments:
                    before_n = page.locator(".file-style").count()
                    file_inp = page.locator("input[type='file'][name='file']").first
                    if file_inp.count() == 0:
                        raise PreSubmissionError("未定位到广东信访附件上传控件")
                    file_inp.set_input_files(str(att))
                    ok_up = False
                    for _ in range(25):
                        page.wait_for_timeout(600)
                        if page.locator(".file-style").count() > before_n:
                            ok_up = True
                            break
                    if not ok_up:
                        raise PreSubmissionError(f"附件上传超时或未显示成功：{att.name}")
                    uploaded_count += 1

                page.wait_for_timeout(800)
                preview_shot = self.sessions.artifact_path(self.session_key, "prefill_preview")
                page.screenshot(path=str(preview_shot), full_page=True)

                if not do_submit:
                    self.sessions.save_session_state(self.session_key, ctx, self.portal_url)
                    return {
                        "ok": True,
                        "preview_screenshot": str(preview_shot),
                        "uploaded_count": uploaded_count,
                        "form_url": page.url,
                    }

                # Approved commit ONLY: listen for saveTsjyxx JSON receipt and click Submit
                submit_res: dict[str, Any] = {}

                def _on_save_resp(resp: Any) -> None:
                    if "complaintapi/saveTsjyxx" in resp.url and resp.status == 200 and resp.request.method == "POST":
                        try:
                            d = resp.json()
                            if isinstance(d, dict):
                                submit_res.update(d)
                        except Exception:
                            pass

                sub_selectors = [
                    "button[lay-filter='complaintForm']:visible",
                    "button[lay-submit]:visible",
                    "button:has-text('提交'):visible",
                ]
                sub_btn = page.locator(", ".join(sub_selectors)).first
                if sub_btn.count() == 0:
                    raise PreSubmissionError("未定位到广东信访表单提交按钮")
                before = sm.page_body(page)
                prior_text = page.url + (before or "")
                page.on("response", _on_save_resp)
                started = True
                sub_btn.click()

                search_code = ""
                for _ in range(20):
                    page.wait_for_timeout(1000)
                    search_code = receipts.saved_code(submit_res, page.url, prior_text)
                    if search_code or submit_res:
                        break

                if not search_code:
                    # Resolve any post-submit confirmation/validation modal before final verdict.
                    modal_outcome: dict[str, Any] = {}
                    try:
                        import modal_resolver

                        modal_shot = self.sessions.artifact_path(self.session_key, "submit_modal")
                        try:
                            page.screenshot(path=str(modal_shot), full_page=False)
                        except Exception:
                            pass
                        modal_outcome = modal_resolver.resolve_post_submit_modal(
                            page,
                            channel=self.session_key,
                            screenshot_path=modal_shot,
                        )
                        if modal_outcome.get("action") == "clicked":
                            page.wait_for_timeout(2500)
                        elif (
                            modal_outcome.get("action") in {"sub_workflow", "ask_user"}
                            or (modal_outcome.get("action") == "none" and modal_outcome.get("has_modal"))
                        ) and os.environ.get("WEB_AGENT_FALLBACK", "on").strip().lower() not in {"0", "false", "off", "no"}:
                            import web_agent_runner as war

                            agent = war.WebAgentRunner(
                                session_mgr=self.sessions, channel=self.session_key,
                                artifact_dir=self.sessions.artifacts_dir,
                            )
                            agent_res = agent.run(
                                page,
                                goal=f"处理广东省网上信访提交后弹窗并核验回执（{summary[:30]}）",
                                portal_url=self.portal_url,
                                allow_final_submit=True,
                                approval_id="verified_petition_commit",
                                already_clicked_final_submit=(modal_outcome.get("action") != "sub_workflow"),
                                pre_click_body=before, max_steps=5,
                            )
                            if agent_res.get("ok") and agent_res.get("confirmed"):
                                search_code = receipts.receipt_number(agent_res)
                            elif agent_res.get("not_submitted"):
                                modal_outcome = {
                                    "action": "needs_user_input",
                                    "confirmed_not_submitted": True,
                                    "summary": str(agent_res.get("note") or ""),
                                    "modal_text": str(agent_res.get("modal_text") or ""),
                                }
                        search_code = search_code or receipts.saved_code(submit_res, page.url, prior_text)
                    except Exception as exc:
                        print(f"[petition] post-submit modal_resolver skipped: {exc}", file=sys.stderr, flush=True)

                    if modal_outcome.get("confirmed_not_submitted") and not search_code:
                        fail_shot = self.sessions.artifact_path(self.session_key, "submit_blocked")
                        try:
                            page.screenshot(path=str(fail_shot), full_page=True)
                        except Exception:
                            pass
                        return {
                            "confirmed": False,
                            "not_submitted": True,
                            "status": "NEEDS_USER_INPUT",
                            "note": str(modal_outcome.get("summary") or "网站弹窗提示尚未提交"),
                            "modal_text": str(modal_outcome.get("modal_text") or "")[:200],
                            "api_response": submit_res,
                            "final_url": page.url,
                            "receipt_screenshot": str(fail_shot),
                        }

                receipt_shot = self.sessions.artifact_path(self.session_key, "sent_receipt")
                page.screenshot(path=str(receipt_shot), full_page=True)
                self.sessions.save_session_state(self.session_key, ctx, self.portal_url)

                if not search_code:
                    search_code = sm.submission_text_evidence(sm.page_body(page) or "", before)[1]
                return {
                    "confirmed": bool(sm.receipt_code(search_code)),
                    "receipt_no": search_code,
                    "channel": self.channel_id,
                    "portal_key": self.portal_key,
                    "portal_url": self.portal_url,
                    "uploaded_count": uploaded_count,
                    "receipt_screenshot": str(receipt_shot),
                    "submitted_at": int(time.time()),
                }
            except BrowserError as exc:
                if started:
                    raise
                raise PreSubmissionError("填表页面未能读取。") from exc
            finally:
                ctx.close()

    @prepared_files
    def prepare(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Run strict petition gates (<=19-char filename, no underscore/digit prefix, <=2000-char body) and route by region/level."""
        if channel_login.anonymous(payload):
            raise AdapterError("网上信访依法须通过统一身份认证实名提交，不支持匿名模式（防止以实名账号误交匿名件）；如需匿名反映请改用 12345 渠道。")
        organ = str(payload.get("target_organ") or payload.get("organ_name") or "").strip()
        summary = str(payload.get("summary") or "").strip()
        if not organ:
            raise AdapterError("网上信访预填失败：缺少目标受理机关 target_organ")
        if not summary:
            raise AdapterError("网上信访预填失败：缺少核心反映摘要 summary")

        portal = resolve_petition_portal(
            region=str(payload.get("region") or self.region),
            level=str(payload.get("level") or self.level),
            target_organ=organ,
        )
        enriched_payload = dict(payload)
        enriched_payload["portal_key"] = portal["portal_key"]
        enriched_payload["portal_url"] = portal["portal_url"]
        enriched_payload["portal_level"] = portal.get("level", "")

        gate_report = self._run_gate_check(enriched_payload)
        if not gate_report["passed"]:
            raise AdapterError("网上信访硬门禁拦截，拒绝生成待批单：\n- " + "\n- ".join(gate_report["errors"]))
        if _petition_quota_used_today(self.approvals):
            gate_report.setdefault("warnings", []).append(
                "今日已有网上信访提交或待核实记录（每日1件稀缺配额），确认提交前请先核实今日额度"
            )

        preview_shot = str(payload.get("preview_screenshot") or "")
        if payload.get("live_prefill") and self.is_guangdong_unified_portal:
            pre_res = self._fill_guangdong_petition_form(enriched_payload, do_submit=False)
            preview_shot = str(pre_res.get("preview_screenshot") or preview_shot)

        record = self.approvals.create(
            channel=self.channel_id,
            target_label=f"网上信访 · {portal['display_name']}（每日1件稀缺配额） → {organ}",
            summary=summary,
            payload=enriched_payload,
            gate_report=gate_report,
            preview_screenshot=preview_shot,
            call_brief_card=str(payload.get("call_brief_card") or ""),
        )
        return aps.prepared_result(record, portal_key=portal["portal_key"], portal_url=portal["portal_url"])

    def _commit_web_plan(self, approval_id, payload):
        region = str(payload.get("portal_key") or payload.get("region") or self.region)
        portal = resolve_petition_portal(region=region.removeprefix("gd_"), level=payload.get("level") or self.level,
                                         target_organ=payload.get("target_organ") or "")
        web = WebPortalAdapter(channel_id=self.channel_id, session_key=portal["session_group"],
                               approval_store=self.approvals, session_mgr=self.sessions)
        web.validate_submission(payload)
        return web.commit(approval_id)

    @channel_login.operation
    @file_scope
    def commit(self, approval_id: str, *, submit_fn=None) -> dict[str, Any]:
        """Submit online petition ONLY after verified human approval; lock SUBMISSION_UNKNOWN on uncertainty to protect daily scarce quota."""
        rec = execution_record(self.approvals.verify_ready_for_commit, approval_id)
        payload = rec["payload"]
        if channel_login.anonymous(payload):
            raise PreSubmissionError("安全红线：网上信访不支持匿名模式，已拦截实名账号递交。")
        if (
            rec.get("approved_by") != "owner"
            and not payload.get("allow_daily_quota_override")
            and _petition_quota_used_today(self.approvals, exclude_id=approval_id)
        ):
            raise PreSubmissionError("安全红线：今日已有网上信访提交或待核实记录，为保护每日1件稀缺配额已拦截自动提交。")
        if petition_uses_web_plan(self.channel_id, payload):
            return self._commit_web_plan(approval_id, payload)
        self.approvals.claim_for_commit(approval_id)
        try:
            receipt = self._verified_submission(payload, submit_fn)
        except PreSubmissionError:
            self.approvals.release_commit_claim(approval_id)
            raise
        except Exception as exc:
            self.approvals.mark_unknown(
                approval_id,
                f"网上信访提交过程中断或超时，结果待人工核实：{type(exc).__name__}: {exc}",
            )
            return {
                "ok": False,
                "status": "SUBMISSION_UNKNOWN",
                "approval_id": approval_id,
                "detail": "网上信访未获明确提交成功与查询码回执，已锁定防止误耗每日稀缺配额，请先登录核查“我的信访”。",
            }

        if isinstance(receipt, dict) and bool(receipt.get("not_submitted")):
            detail = str(receipt.get("note") or "网上信访提交前校验未通过或弹出待处理提示（确认尚未提交）")
            self.approvals.mark_needs_input(approval_id, detail, receipt=receipt)
            return {
                "ok": False,
                "status": "NEEDS_USER_INPUT",
                "approval_id": approval_id,
                "detail": detail,
                "receipt": receipt,
            }

        if not receipt or not receipt.get("confirmed"):
            self.approvals.mark_unknown(
                approval_id,
                f"未检测到明确信访受理/查询码回执：{receipt}",
                receipt=receipt if isinstance(receipt, dict) else None,
            )
            return {
                "ok": False,
                "status": "SUBMISSION_UNKNOWN",
                "approval_id": approval_id,
                "detail": "页面未出现明确的信访提交成功与查询码回执，已锁定防重提，请先人工核实。",
                "receipt": receipt if isinstance(receipt, dict) else {},
            }

        self.approvals.mark_submitted(approval_id, receipt)
        try:
            append_receipt_to_ledger(rec, receipt)
        except Exception:
            pass
        return {"ok": True, "status": "SUBMITTED", "approval_id": approval_id, "receipt": receipt}

    def _attempt_autonomous_reauth(self) -> bool:
        try:
            auth_res = self.authenticate_with_sms_or_telegram_captcha(allow_human_fallback=False)
            return isinstance(auth_res, dict) and auth_res.get("status") == "AUTH_OK"
        except Exception:
            return False

    def _verified_submission(self, payload, submit_fn):
        if submit_fn is not None:
            return receipts.verified_result(self, None, payload, submit_fn(payload=payload) or {})
        self._select_portal(payload)
        try:
            before = receipts.baseline(self, self.approvals, renew=True)
        except receipts.LoginRequired as exc:
            raise PreSubmissionError("信访网站需要重新登录。") from exc
        if before is None:
            trace.unreadable(self.channel_id)
            raise PreSubmissionError("信访列表未能核对，已暂停提交。")
        try:
            result = self._commit_live_petition_submission(payload)
        except PreSubmissionError:
            raise
        except Exception:
            result = {}
        return receipts.verified_result(self, before, payload, result or {})

    def _select_portal(self, payload):
        req_region = str(payload.get("portal_key") or payload.get("region") or "").strip()
        if req_region and req_region != self.portal_key:
            self.portal_info = resolve_petition_portal(
                region=req_region.removeprefix("gd_"),
                level=str(payload.get("portal_level") or payload.get("level") or ""),
                target_organ=str(payload.get("target_organ") or ""),
            )
            self.portal_key = str(self.portal_info.get("portal_key") or self.portal_key)
            self.display_name = str(self.portal_info.get("display_name") or self.display_name)
            self.session_key = str(self.portal_info.get("session_group") or f"petition_{self.portal_key}")
        if payload.get("portal_url") and self.portal_url != payload["portal_url"]:
            raise PreSubmissionError("信访网站与确认时不一致，请重新核对。")

    def _commit_live_petition_submission(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.is_guangdong_unified_portal:
            cached_meta = self.sessions.read_metadata(self.session_key) or {}
            reauth_tried = False
            if cached_meta.get("status") != "AUTH_OK":
                reauth_tried = True
                if not self._attempt_autonomous_reauth():
                    raise PreSubmissionError("广东省网上信访会话未就绪或已过期，自主静默续登未成功，请先完成统一认证登录")
            try:
                return self._fill_guangdong_petition_form(payload, do_submit=True)
            except PreSubmissionError as exc:
                msg = str(exc)
                if (
                    not reauth_tried
                    and ("会话未就绪" in msg or "已过期" in msg)
                    and self._attempt_autonomous_reauth()
                ):
                    return self._fill_guangdong_petition_form(payload, do_submit=True)
                raise
        meta = self.check_session()
        if meta.get("status") != "AUTH_OK":
            if self._attempt_autonomous_reauth():
                meta = self.check_session()
        if meta.get("status") != "AUTH_OK":
            raise PreSubmissionError(f"网上信访会话未就绪（{meta.get('status')}），请先完成登录后再提交")
        raise PreSubmissionError(
            "当前仅广东省网上信访已打通实时表单自动提交；其他地区平台请通过受控 Playwright 会话预填后提交。"
        )


