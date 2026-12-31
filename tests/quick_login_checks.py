import isolated_home  # noqa: F401
from contextlib import ExitStack, nullcontext, redirect_stdout
import io
import json
import os
import sys
from pathlib import Path
from unittest import mock

import advisor_ops
import channel_adapters as ca
import channel_login
from channel_login_checks import Scripted, Local, ENTER, HTML, sign_in
import login_feedback
import login_sites
import portal_login
import private_trace
import quick_login
import session_manager as sm
import sms_relay as sr

CONTROL = dict(active=True, text="登录", signals="登录", near="", targets=[])
EXPIRED = dict(status="AUTH_REQUIRED", ok=False)
OK = dict(status="AUTH_OK", ok=True, method="password")
ENV = {"GD_SSO_USER": "sample", "GD_SSO_PWD": "sample", "WOMAIL_USER": "sample",
       "WOMAIL_PWD": "sample", "P12315_USER": "sample", "P12315_PWD": "sample",
       "COURT_ONLINE_USER": "sample", "COURT_ONLINE_PWD": "sample", "GD_YSQGK_PHONE": "1" + "3" * 10}


def browser_locator(method):
    def locate(page, selector):
        loc = method(page, selector)
        for item in (loc, loc.first, getattr(loc, "last", loc)):
            item.element_handle = lambda item=item, **kw: item
            item.owner_frame = lambda: page
            item.is_enabled = lambda **kw: True
        return loc
    return locate


def gd_result(pet, page, lease):
    page.on = page.remove_listener = mock.Mock()
    with ExitStack() as stack:
        stack.enter_context(mock.patch.object(pet, "check_session", side_effect=[EXPIRED, OK]))
        stack.enter_context(mock.patch.object(pet.sessions, "open_persistent_context",
                                             return_value=nullcontext((mock.Mock(), page, ""))))
        stack.enter_context(mock.patch.object(sr, "is_sms_relay_configured", return_value=True))
        stack.enter_context(mock.patch.object(sr, "silent_sms_lease", side_effect=lease))
        stack.enter_context(mock.patch.object(sr, "poll_sms_otp", return_value="sample"))
        stack.enter_context(mock.patch.object(quick_login.login_controls, "probe", return_value=CONTROL))
        stack.enter_context(mock.patch.object(login_feedback.Feedback, "before"))
        stack.enter_context(mock.patch.object(portal_login, "_run_site", return_value=EXPIRED))
        return pet.authenticate_with_sms_or_telegram_captcha(allow_human_fallback=False)


def gd_page(_FakeLocator, events):
    class _FakeGdSsoPage:
        def __init__(self) -> None:
            self.url = "https://ts.gdwsxf.gd.gov.cn/web/index"
            self.modal_open = False
            self.sms_visible = False
            self.logged_in = False
            self.redirect_countdown = -1

        def goto(self, url: str, **kwargs) -> None:
            self.url = url

        def wait_for_timeout(self, ms: int) -> None:
            if self.redirect_countdown > 0:
                self.redirect_countdown -= 1
                if self.redirect_countdown == 0:
                    self.url = "https://ts.gdwsxf.gd.gov.cn/web/index"
                    self.logged_in = True

        def screenshot(self, path: str, **kwargs) -> None:
            Path(path).write_bytes(b"\x89PNG\r\n\x1a\nfake")

        @browser_locator
        def locator(self, sel: str):
            if "#loginy:visible" in sel:
                return _FakeLocator(count=1 if self.logged_in else 0)
            if "#loginw:visible" in sel:
                return _FakeLocator(
                    count=0 if (self.logged_in or self.modal_open) else 1,
                    on_click=lambda: setattr(self, "modal_open", True),
                )
            if "#login:visible" in sel and "统一认证登录" in sel:
                return _FakeLocator(
                    count=1 if self.modal_open else 0,
                    on_click=lambda: setattr(self, "url", "https://tyrz.gd.gov.cn/tif/sso/login"),
                )
            return self.login_controls(sel)

        def login_controls(self, sel):
            if "账密登录" in sel:
                return _FakeLocator(count=1)
            if "请输入账号" in sel or "请输入密码" in sel:
                return _FakeLocator(count=1)
            if "算式" in sel:
                return _FakeLocator(count=0)
            if "短信验证码" in sel and "input" in sel:
                return _FakeLocator(count=1 if self.sms_visible else 0)
            if "获取短信验证码" in sel:
                return _FakeLocator(count=1 if self.sms_visible else 0, on_click=lambda: events.append("sms_sent"))
            if "立即验证" in sel:
                bg_btn = _FakeLocator(count=1, on_click=lambda: events.append("wrong_bg_btn"))
                modal_btn = _FakeLocator(
                    count=1,
                    on_click=lambda: (events.append("modal_confirm"), setattr(self, "redirect_countdown", 3)),
                )
                return _FakeLocator(items=[bg_btn, modal_btn])
            if "button:has-text('登录')" in sel:
                return _FakeLocator(count=1, on_click=lambda: (events.append("password"), setattr(self, "sms_visible", True)))
            return _FakeLocator(count=0)

    return _FakeGdSsoPage()


def gd_checks(root, check, _FakeLocator):
    # 5. Petition GD SSO QR detection supports canvas / non-.qrcode elements and re-enters #loginw -> #login
    class _FakeCanvasPage:
        url = "https://tyrz.gd.gov.cn/tif/sso/login"

        def locator(self, sel: str):
            if sel == "canvas:visible":
                return _FakeLocator(count=1, box={"width": 220, "height": 220}, tag="canvas")
            return _FakeLocator(count=0)

    qr_found = ca.PetitionAdapter._find_guangdong_qr_locator(_FakeCanvasPage())
    check(
        "AUTH-5 粤信签二维码定位支持canvas画布与非img.qrcode改版结构",
        qr_found is not None and qr_found._tag == "canvas",
        str(getattr(qr_found, "_tag", None)),
    )

    events: list[str] = []
    pet = ca.PetitionAdapter(region="天河区", session_mgr=sm.SessionManager(root / "gd"))
    fake_page = gd_page(_FakeLocator, events)
    def lease(*a, **kw):
        events.append("lease")
        return nullcontext({})
    res_sms = gd_result(pet, fake_page, lease)
    check(
        "AUTH-6 广东统一认证二次短信精准点击弹窗确认按钮并完成18秒回跳闭环",
        res_sms.get("status") == "AUTH_OK"
        and "sms_sent" in events
        and "modal_confirm" in events
        and "wrong_bg_btn" not in events,
        f"status={res_sms.get('status')} events={events}",
    )
    check("AUTH-14 Guangdong lease precedes password click", events[:2] == ["lease", "password"])
    # 9. Petition login page AI L2 self-healing fallback clicks recovered selector when fixed ones fail
    healed_clicks: list[str] = []

    class _FakeHealedPage:
        def locator(self, sel: str):
            if sel == "#new-sso-tab":
                return _FakeLocator(count=1, on_click=lambda: healed_clicks.append(sel))
            return _FakeLocator(count=0)

    import ai_page_helper as aph

    with mock.patch.object(
        aph,
        "locate_control_with_ai",
        autospec=True,
        return_value={"ok": True, "tier": "L2", "selector": "#new-sso-tab", "reason": "self-healed"},
    ):
        clicked_ok = pet._click_with_ai_fallback(
            _FakeHealedPage(),
            field_key="gd_sso_pwd_tab",
            selectors=["text=不存在的旧按钮 >> visible=true"],
            goal_desc="账密登录切换标签",
        )
    check(
        "AUTH-9 登录页固定选择器失效时自动触发ai_page_helper L2自愈定位并点击",
        clicked_ok is True and healed_clicks == ["#new-sso-tab"],
        f"clicked_ok={clicked_ok} healed_clicks={healed_clicks}",
    )



def lease_failure(root, check):
    pet_degrade = ca.PetitionAdapter(region="guangdong", session_mgr=sm.SessionManager(root / "degraded"))
    sub_clicked: list[bool] = []
    class _FakeLoc:
        def __init__(self, sel: str, owner: "_FakeGdPage") -> None:
            self._sel = sel
            self._owner = owner

        @property
        def first(self) -> "_FakeLoc":
            return self

        def count(self) -> int:
            if "统一认证登录" in self._sel or "#login:visible" in self._sel:
                return 1
            if "请输入账号" in self._sel or "请输入密码" in self._sel:
                return 1
            if "button:has-text('登录')" in self._sel:
                return 1
            if "#loginy:visible" in self._sel:
                return 1 if self._owner.logged_in else 0
            return 0

        def click(self, **kwargs: object) -> None:
            if "#login:visible" in self._sel or "统一认证登录" in self._sel:
                self._owner.url = "https://tyrz.gd.gov.cn/pscp/sso/static/"
            elif "button:has-text('登录')" in self._sel:
                sub_clicked.append(True)
                self._owner.url = "https://ts.gdwsxf.gd.gov.cn/web/index"
                self._owner.logged_in = True

        def fill(self, val: str) -> None:
            return None

    class _FakeGdPage:
        def __init__(self) -> None:
            self.url = "https://ts.gdwsxf.gd.gov.cn/web/index"
            self.logged_in = False

        def wait_for_timeout(self, ms: int) -> None:
            return None

        @browser_locator
        def locator(self, sel: str) -> _FakeLoc:
            return _FakeLoc(sel, self)

    def broken(*a, **kw):
        raise sr.SmsRelayError("unavailable")
    with mock.patch.object(pet_degrade, "_goto_with_retry"), mock.patch.object(
            pet_degrade, "_prepare_login_page"), mock.patch.object(pet_degrade, "_click_with_ai_fallback"):
        deg_res = gd_result(pet_degrade, _FakeGdPage(), broken)
    check(
        "AUTH-35 短信租约acquire异常降级不阻断广东统一认证账密点击登录",
        sub_clicked == [True] and deg_res.get("status") == "AUTH_OK",
        f"sub_clicked={sub_clicked} res={deg_res}",
    )


def scripted_page(adapter, events, issue=""):
    page = mock.MagicMock()
    page.goto.side_effect = lambda url, **kw: setattr(page, "url", url)
    page.inner_text.return_value = ""
    page.signed = False
    feedback = page.evaluate_handle.return_value
    feedback.evaluate.side_effect = lambda js: [issue] if issue and "read()" in js and events else []

    def click(selector):
        if selector in ("短信登录", "a:has-text('登录'):visible", "button:has-text('登录'):visible") or selector.startswith("text="):
            return
        if selector.startswith(".button-text"):
            page.url = "https://tyrz.gd.gov.cn/tif/sso/login"
        elif "获取验证码" in selector or "j-send-code" in selector:
            events.append("send")
        elif "登录" in selector or "#loginSubmit" in selector:
            events.append("login")
            if not issue:
                page.signed = True
                page.url = adapter.portal_url

    def locate(selector, **kw):
        loc = mock.MagicMock()
        loc.first = loc.last = loc.element_handle.return_value = loc.nth.return_value = loc
        loc.owner_frame.return_value = page
        loc.evaluate_handle.return_value.as_element.return_value = loc
        loc.evaluate.return_value = True
        loc.inner_text.return_value = "重新发送"
        loc.click.side_effect = lambda **kw: click(selector)
        loc.count.return_value = int(any(name in selector for name in (
            "#uid", "#fakePassword", "j-submit", "联通手机号码", "j-send-code", "verifyCellCode",
            "userCode", "passwd", "#loginSubmit", ".button-text", "请输入账号", "请输入密码",
            "input[name*='mobile']", "input[name*='sms']", "发送短信", "button:has-text('登录')", "登录"
        )) and "密码登录" not in selector and "账号登录" not in selector and "账密登录" not in selector)
        if "uni-input" in selector:
            loc.count.return_value = 3
        return loc
    page.locator.side_effect = page.get_by_text.side_effect = locate
    return page


def install(stack, adapter, page, events, probes):
    def lease(*a, **kw):
        events.append("lease")
        return nullcontext({})
    def locate(page, **kw):
        return page.locator(kw["selectors"][0]), {}
    probe = "_check_webmail_session" if adapter.channel_id == "womail" else "check_session"
    patch = lambda *a, **kw: stack.enter_context(mock.patch.object(*a, **kw))
    patch(adapter, probe, side_effect=probes)
    patch(adapter, "_is_logged_in_page", side_effect=lambda p: p.signed)
    patch(adapter.sessions, "open_persistent_context", return_value=nullcontext((page.context, page, "")))
    patch(quick_login.login_controls, "probe", return_value=CONTROL)
    patch(portal_login.aph, "smart_locate", side_effect=locate)
    patch(portal_login.login_forms.slider_solver, "solve_slider", return_value={"status": "no_slider"})
    patch(quick_login.Quick, "picture")
    patch(sr, "is_sms_relay_configured", return_value=True)
    patch(sr, "silent_sms_lease", side_effect=lease)
    patch(sr, "poll_sms_otp", return_value="sample")
    save = patch(adapter.sessions, "persist_authenticated_context")
    general = patch(portal_login, "_run_site", return_value=OK)
    return save, general


def quick_cases(root, check):
    for name in ("court_online", "womail", "12315", "hotline12345", "gd_ysqgk", "mail_sms"):
        channel = "womail" if name == "mail_sms" else name
        adapter = ca.get_adapter(channel, session_mgr=sm.SessionManager(root / name))
        events = []
        page = scripted_page(adapter, events)
        send = mock.Mock()
        with ExitStack() as stack:
            if name == "mail_sms":
                stack.enter_context(mock.patch.dict(os.environ, WOMAIL_PWD=""))
                stack.enter_context(mock.patch.object(login_sites.permissions, "granted", return_value=True))
            save, general = install(stack, adapter, page, events, [EXPIRED, OK, OK])
            result = channel_login.login(adapter, notify_text_fn=send, notify_photo_fn=send)
            trace = private_trace.read("login")[-1]
            key = getattr(adapter, "session_key", channel)
            check("Quick native sign-in and common save " + name,
                  result.get("ok") and not general.called and not send.called and trace.get("way") == "quick"
                  and save.call_count == 1 and save.call_args.args == (key, page.context, page),
                  str((events, trace.get("quick"))))
            if name in ("womail", "hotline12345", "gd_ysqgk", "mail_sms"):
                check("AUTH-41 automatic lease before click " + name, events[0:1] == ["lease"])
            again = channel_login.login(adapter)
            check("Saved session precedes both routes " + name,
                  again.get("method") == "persistent_profile" and save.call_count == 1 and not general.called)


def recovery(root, check):
    errors = [("exception", RuntimeError("private-text")), ("timeout", TimeoutError()),
              ("page_changed", quick_login.Incomplete("page_changed")),
              ("picture_code", quick_login.Incomplete("picture_code")), ("auth_required", None)]
    for reason, exc in errors:
        fixture = Scripted(root, "handoff-" + reason)
        adapter = ca.get_adapter("12315", session_mgr=fixture.manager)
        with ExitStack() as stack:
            fixture.install(stack)
            stack.enter_context(mock.patch.object(adapter, "_quick_login", side_effect=exc, return_value=None))
            stack.enter_context(mock.patch.object(portal_login.login_forms.Form, "password", return_value=""))
            stack.enter_context(mock.patch.object(portal_login.login_forms.Form, "sms", return_value=""))
            loop = stack.enter_context(mock.patch.object(portal_login.login_loop.LoginLoop, "run",
                                                         autospec=True, side_effect=sign_in))
            locks = stack.enter_context(mock.patch.object(fixture.manager, "profile_lock",
                                                          wraps=fixture.manager.profile_lock))
            result = channel_login.login(adapter, allow_human_fallback=False)
            row = private_trace.read("login")[-1]
            check("Quick handoff, planner, native reopen " + reason, result["ok"] and loop.call_count == 1
                  and row.get("quick") == reason and row.get("way") == "general" and "private-text" not in str(row)
                  and len(locks.call_args_list) >= 4 and all(c.args == ("12315",) for c in locks.call_args_list),
                  str((row.get("quick"), row.get("way"))))


def stops_and_limits(root, check):
    for issue in ("密码错误", "账户已锁定", "Wrong password", "Account locked"):
        adapter = ca.get_adapter("womail", session_mgr=sm.SessionManager(root / "stop"))
        events = []
        page = scripted_page(adapter, events, issue)
        with ExitStack() as stack, channel_login.scope():
            save, general = install(stack, adapter, page, events, [EXPIRED, EXPIRED])
            first = channel_login.login(adapter)
            second = channel_login.login(adapter)
            check("Terminal native feedback " + issue, not first["ok"] and not second["ok"]
                  and not general.called and not save.called and events.count("login") == 1
                  and private_trace.read("login")[-2].get("quick") == "account", str(events))
    for name in ("12315", "womail", "gd_ysqgk"):
        adapter = ca.get_adapter(name, session_mgr=sm.SessionManager(root / "limits"))
        events = []
        page = scripted_page(adapter, events, "图形验证码错误")
        before, blocked = [], []
        def try_more(site, *args):
            before.append((site.budget.passwords, site.remaining_sms))
            while not site.password_attempted:
                site.submitted_password()
            while site.remaining_sms:
                site.request_sms()
            for submit in (site.request_sms, site.submitted_password):
                try:
                    submit()
                except quick_login.auth_challenge.AuthChallengeError:
                    blocked.append(True)
            return OK
        with ExitStack() as stack:
            _, general = install(stack, adapter, page, events, [EXPIRED, OK])
            general.side_effect = try_more
            result = channel_login.login(adapter)
            check("Password and SMS shared across native and adaptive " + name, result.get("ok")
                  and before == [(int(name != "gd_ysqgk"), 2 if name == "12315" else 1)]
                  and len(blocked) == 2, str(before))


def history(root, check):
    with mock.patch.object(private_trace, "private_dir", return_value=root), \
            mock.patch.object(sys, "argv", ["advisor_ops", "login-trace"]), redirect_stdout(io.StringIO()) as out:
        for i in range(63):
            private_trace.login_way("womail", "quick" if i < 60 else "general", "ok")
        private_trace.login_way("12315", "quick", "private-text")
        private_trace.login_way("private-text", "general", "ok")
        advisor_ops.main()
        data = json.loads(out.getvalue())
        mode = private_trace.path("login-ways").stat().st_mode & 0o777
    check("Private 60-entry journal and per-route counts", mode == 0o600 and len(data["entries"]) == 60
          and data["successes"]["womail"] == {"quick": 56, "general": 3} and "private-text" not in str(data)
          and set(data["entries"][-1]) == {"channel", "way", "day", "result"})


def run(root, check, locator):
    with mock.patch.dict(os.environ, dict(ENV, HOME=str(root)), clear=True):
        gd_checks(root, check, locator)
        lease_failure(root, check)
        quick_cases(root, check)
        recovery(root, check)
        stops_and_limits(root, check)
        history(root, check)
        failed_reopen(root, check)
        live_page(root, check)
        fresh(root, check)
        changed_control(root, check)


def failed_reopen(root, check):
    adapter = ca.get_adapter("womail", session_mgr=sm.SessionManager(root / "unverified"))
    events = []
    page = scripted_page(adapter, events)
    with ExitStack() as stack:
        save, general = install(stack, adapter, page, events, [EXPIRED, EXPIRED, OK])
        result = channel_login.login(adapter, allow_human_fallback=False)
        row = private_trace.read("login")[-1]
        check("Native probe rejects a false quick success before counting", result.get("ok")
              and save.called and general.called and row.get("quick") == "unverified"
              and row.get("way") == "general" and general.call_args.args[0].password_attempted)


def live_page(root, check):
    import form_job
    from types import SimpleNamespace
    mgr = sm.SessionManager(root / "live")
    adapter = ca.get_adapter("12315", session_mgr=mgr)
    runner = SimpleNamespace(channel="12315", session_mgr=mgr, env=ENV, notify_text_fn=None, notify_photo_fn=None)
    events = []
    page = scripted_page(adapter, events)
    with ExitStack() as stack:
        _, general = install(stack, adapter, page, events, [])
        stack.enter_context(mock.patch.object(ca, "get_adapter", return_value=adapter))
        stack.enter_context(mock.patch.object(adapter, "_quick_login", side_effect=TimeoutError))
        ok = form_job.authenticate(runner, page, adapter.portal_url)
        check("Live web recovery keeps the locked page on timeout", ok and adapter._quick_login.called
              and adapter._quick_login.call_args.args[0].page is page and general.call_args.args[-1] is page
              and not mgr.open_persistent_context.called and not adapter.check_session.called)


def fresh(root, check):
    mgr = sm.SessionManager(root / "fresh")
    adapter = ca.get_adapter("12315", session_mgr=mgr)
    events = []
    page = scripted_page(adapter, events)
    with ExitStack() as stack:
        save, general = install(stack, adapter, page, events, [OK])
        clean = page.context.browser.new_context.return_value.__enter__.return_value
        clean.new_page.return_value = page
        result = channel_login.login(adapter, fresh=True)
        check("Fresh renewal uses a clean context under the original profile", result.get("ok")
              and not mgr.open_persistent_context.call_args.kwargs["restore_state"] and not general.called
              and save.call_args.args == ("12315", clean, page) and adapter.check_session.call_count == 1)


class LocalMail(Local):
    def route(self, route):
        fields = """<form><input id="uid"><input id="fakePassword" type="password">
        <button type="button" class="j-submit">登录</button></form>"""
        body = HTML.replace("<input type=password>", fields)
        body += "<script>const b=document.querySelector('button'); if(b)b.onclick=" + ENTER + ";</script>"
        route.fulfill(body=body, content_type="text/html; charset=utf-8")


def chromium(root, check):
    fixture = LocalMail(root, "quick-mail")
    adapter = ca.get_adapter("womail", session_mgr=fixture.manager)
    with ExitStack() as stack:
        fixture.install(stack)
        stack.enter_context(mock.patch.dict(os.environ, ENV))
        general = stack.enter_context(mock.patch.object(portal_login, "_run_site", return_value=EXPIRED))
        result = channel_login.login(adapter, allow_human_fallback=False)
        check("Chromium quick password, native reopen and shared storage", result["ok"]
              and result["method"] == "password" and not general.called and channel_login.verified(adapter))


def changed_control(root, check):
    adapter = ca.get_adapter("12315", session_mgr=sm.SessionManager(root / "changed-control"))
    events = []
    page = scripted_page(adapter, events)
    with ExitStack() as stack:
        save, general = install(stack, adapter, page, events, [EXPIRED, OK])
        quick_login.login_controls.probe.return_value = dict(CONTROL, signals="提交投诉")
        result = channel_login.login(adapter, allow_human_fallback=False)
        row = private_trace.read("login")[-1]
        check("Changed login button never submits a complaint", result.get("ok") and not events
              and not save.called and general.called and row.get("quick") == "page_changed"
              and general.call_args.args[0].budget.passwords == 0)
