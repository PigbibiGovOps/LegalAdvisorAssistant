"""One silent native attempt on the same profile and allowance as adaptive login."""
from contextlib import contextmanager, ExitStack
import time

import auth_challenge
import channel_login
import login_controls
import login_feedback
import login_forms
import login_sms
import login_permissions
from login_sites import fill_builtin, origin, supports_builtin
import private_trace
import session_manager
import sms_relay as sr


class Incomplete(Exception):
    """A fixed diagnostic code, never the site's text."""


def failure(exc):
    if isinstance(exc, Incomplete):
        return exc.args[0]
    if isinstance(exc, auth_challenge.AuthChallengeError):
        return "attempt_limit"
    if isinstance(exc, TimeoutError) or type(exc).__name__ == "TimeoutError":
        return "timeout"
    if isinstance(exc, login_controls.Unsafe):
        return "page_changed"
    return "exception"


@contextmanager
def browser(adapter, site, current):
    if current is not None:
        yield current.context, current
        return
    with adapter.sessions.open_persistent_context(site.channel, restore_state=not site.fresh,
                                                 viewport={"width": 1280, "height": 860}) as (ctx, page, _):
        if site.fresh:
            with ctx.browser.new_context(user_agent=session_manager.DESKTOP_USER_AGENT) as clean:
                yield clean, clean.new_page()
        else:
            yield ctx, page


def attempt(adapter, site, current):
    run = Quick(adapter, site)
    if not (run.user and run.pwd or run.phone):
        raise Incomplete("unavailable")
    with browser(adapter, site, current) as (ctx, page):
        run.page = page
        page.on("dialog", run.feedback.capture)
        try:
            method = adapter._quick_login(run)
            run.inspect()
            if method not in ("password", "sms", "persistent_profile") or not adapter._is_logged_in_page(page):
                raise Incomplete("auth_required")
            run.check()
            if site.fresh and method == "persistent_profile":
                raise Incomplete("unverified")
            return channel_login.save(adapter.sessions, ctx, page, site.channel, method)
        finally:
            try:
                run.inspect()
            finally:
                run.feedback.reset()
                page.remove_listener("dialog", run.feedback.capture)


class Quick:
    def __init__(self, adapter, site):
        self.adapter, self.site, self.key = adapter, site, site.channel
        self.user, self.pwd, self.phone = site.saved
        self.feedback = login_feedback.Feedback()
        self.page = None
        self.sms_sent = False
        self.leased = False

    def check(self):
        value = origin(self.page.url)
        account = self.site.account if self.user and self.pwd else ""
        if not supports_builtin(self.key, self.page.url) or not login_permissions.permitted(
                value, account, bound=bool(account and self.site.bound(value))):
            raise Incomplete("origin")

    def visit(self, url, wait=2000):
        response = self.page.goto(url, wait_until="domcontentloaded", timeout=30000)
        self.page.wait_for_timeout(wait)
        self.check()
        if login_feedback.page_site_down(self.page, response):
            raise Incomplete("site_down")
        return self.adapter._is_logged_in_page(self.page)

    def require(self, field):
        if field is None or not field.count():
            raise Incomplete("page_changed")
        return field

    def fill(self, field, value, kind="user", **options):
        self.check()
        if not value:
            raise Incomplete("unavailable")
        fill_builtin(self.key, self.page, self.require(field), value, kind, **options)

    def password(self, account, field, **options):
        if self.site.password_attempted:
            raise Incomplete("attempt_limit")
        self.fill(account, self.user)
        self.fill(field, self.pwd, "pwd", **options)

    def picture(self, field, image, spec):
        from adapters.base import resolve_captcha_code, AdapterError
        self.check()
        if image is None or not image.count():
            raise Incomplete("picture_code")
        shot = self.adapter.sessions.artifact_path(self.key, "captcha")
        image.screenshot(path=str(shot))
        try:
            code, _ = resolve_captcha_code(
                challenges=self.adapter.challenges, image_path=shot, spec=spec, channel=self.key,
                attempt=1, first_caption="", retry_caption="", allow_human_fallback=False)
        except AdapterError:
            raise Incomplete("picture_code") from None
        self.check()
        field.fill(code)

    def inspect(self):
        issue = self.feedback.problem()
        if issue == "account":
            self.site.stop_password()
            private_trace.login("click", issue=issue)
            raise Incomplete("account")
        if issue == "wrong":
            raise Incomplete("sms" if self.sms_sent else "picture_code")
        if issue:
            raise Incomplete(issue)

    def click(self, button, action, timeout=5000):
        self.inspect()
        self.check()
        target = self.require(button).element_handle(timeout=3000)
        meta = login_controls.probe(target)
        if not isinstance(meta, dict):
            raise Incomplete("page_changed")
        login_controls.guard(meta, origin(self.page.url), {"password"} if action == "password" else {"phone"})
        if login_feedback.AUTO_REGISTER.search(login_controls.compact(login_forms.body(self.page))):
            raise Incomplete("challenge")
        self.feedback.before(self.page, self.page, target)
        self.check()
        if action == "password":
            self.site.submitted_password(quick=True)
        elif action == "send":
            self.site.request_sms()
            self.sms_sent = True
        private_trace.login("click", "password" if action == "password" else "sms")
        target.click(timeout=timeout)

    def wait(self, count, delay=1000):
        for _ in range(count):
            self.page.wait_for_timeout(delay)
            self.inspect()
            if self.adapter._is_logged_in_page(self.page):
                return
        raise Incomplete("timeout")

    @contextmanager
    def lease(self, preset=None):
        channel, env = self.adapter.channel_id, self.site.env
        self.leased = False
        with ExitStack() as stack:
            if sr.is_sms_relay_configured(env, autonomous=True):
                try:
                    info = stack.enter_context(sr.silent_sms_lease(
                        channel, preset=preset, ttl_seconds=60, autonomous=True, env=env))
                    self.leased = not (info or {}).get("skipped")
                except sr.SmsRelayError:
                    # Fall back to keyword-scoped login-code hold if the relay rejects the named preset.
                    words = sr.CHANNEL_SMS_DEFAULTS.get(channel, {}).get("keywords") or ()
                    if not words and self.page is not None:
                        try:
                            words = login_sms.keywords(origin(self.page.url), self.adapter.display_name, "")
                        except Exception:
                            words = ()
                    hold = sr.Hold(words, env=env)
                    if hold.lease:
                        stack.callback(hold.end, True)
                        self.leased = True
            yield int(time.time() * 1000) - 2000

    def receive(self, since):
        if not self.leased:
            raise Incomplete("sms")
        self.inspect()
        words = sr.CHANNEL_SMS_DEFAULTS.get(self.adapter.channel_id, {}).get("keywords")
        if not words:
            words = login_sms.keywords(origin(self.page.url), self.adapter.display_name, "")
        try:
            code = sr.poll_sms_otp(self.adapter.channel_id, since_ms=since, env=self.site.env,
                                   keywords=words, timeout_seconds=min(self.site.timeout, 58),
                                   extract=sr.unique_login_code)
        except sr.SmsRelayError:
            raise Incomplete("sms") from None
        if not code:
            raise Incomplete("sms")
        return code

    def sms(self, button, preset=None):
        with self.lease(preset) as since:
            if not self.leased:
                raise Incomplete("sms")
            self.click(button, "send")
            return self.receive(since)

    def guangdong_sso(self, preset):
        import ai_page_helper as aph
        page = self.page
        if origin(page.url) != "https://tyrz.gd.gov.cn":
            raise Incomplete("origin")
        u_inp = page.locator("input[placeholder*='请输入账号']:visible").first
        p_inp = page.locator("input[placeholder*='请输入密码']:visible").first
        self.password(u_inp, p_inp)
        cap_inp = page.locator("input[placeholder*='算式']:visible, input[placeholder*='验证码']:visible").first
        cap_img = aph.find_nearby_captcha_image(page, cap_inp, trigger_focus=False) if cap_inp.count() else None
        if cap_img is None:
            inp_box = {}
            if cap_inp.count():
                try:
                    inp_box = cap_inp.bounding_box() or {}
                except Exception:
                    inp_box = {}
            inp_cy = float(inp_box.get("y") or 0) + float(inp_box.get("height") or 0) / 2.0
            for cap_sel in (
                ".captcha-body img:visible",
                ".captcha img:visible",
                "[title*='点击刷新'] img:visible",
                "img[src^='data:image/jpeg']:visible",
                "img[src^='data:image/png']:not(.rz-logo):not(.qrcode):not(.input-icon):not(.icon-phone):visible",
            ):
                cands = page.locator(cap_sel)
                for idx in range(cands.count()):
                    cand = cands.nth(idx)
                    try:
                        box = cand.bounding_box() or {}
                    except Exception:
                        box = {}
                    w = float(box.get("width") or 0)
                    h = float(box.get("height") or 0)
                    cy = float(box.get("y") or 0) + h / 2.0
                    if 60 <= w <= 210 and h >= 24 and (not inp_box or abs(cy - inp_cy) <= 90):
                        cap_img = cand
                        break
                if cap_img is not None:
                    break
        if cap_inp.count():
            self.picture(cap_inp, cap_img, login_forms.picture_spec(cap_inp, "登录验证码"))
        with self.lease(preset) as since:
            sub_btn = page.locator("button:has-text('登录'):visible, a:has-text('登录'):visible").first
            self.click(sub_btn, "password")
            for _ in range(22):
                page.wait_for_timeout(1000)
                self.inspect()
                if origin(page.url) != "https://tyrz.gd.gov.cn":
                    if self.adapter._is_logged_in_page(page):
                        return
                    continue
                sms_inp = page.locator(
                    "input[placeholder*='短信验证码']:visible, input[placeholder*='手机验证码']:visible"
                ).first
                if sms_inp.count():
                    self._confirm_guangdong(sms_inp, since)
                    self.wait(22)
                    return
        raise Incomplete("timeout")

    def _confirm_guangdong(self, sms_inp, since):
        page = self.page
        send_sms_btn = page.locator(
            "button:has-text('获取短信验证码'):visible, a:has-text('获取短信验证码'):visible, "
            "span:has-text('获取短信验证码'):visible, button:has-text('发送短信验证码'):visible, "
            "button:has-text('获取验证码'):visible, a:has-text('获取验证码'):visible, "
            "span:has-text('获取验证码'):visible, button:has-text('发送验证码'):visible"
        ).first
        if send_sms_btn.count() == 0:
            send_sms_btn = page.locator(
                "text=获取短信验证码 >> visible=true, text=获取验证码 >> visible=true"
            ).last
        if not self.leased:
            raise Incomplete("sms")
        if send_sms_btn.count() and send_sms_btn.is_enabled(timeout=1000):
            self.click(send_sms_btn, "send", timeout=2500)
        otp = self.receive(since)
        sms_inp.click()
        self.fill(sms_inp, otp, "phone")
        page.wait_for_timeout(300)
        confirm_btn = page.locator(
            "button:has-text('确认'):visible, a:has-text('确认'):visible, "
            "button:has-text('确定'):visible, button:has-text('提交'):visible, "
            "button:has-text('立即验证'):visible, button:has-text('验证'):visible, "
            "button:has-text('下一步'):visible, a:has-text('确定'):visible, "
            "button:has-text('登录'):visible, a:has-text('登录'):visible"
        ).last
        self.click(confirm_btn, "confirm")
