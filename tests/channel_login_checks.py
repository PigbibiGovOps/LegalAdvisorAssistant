import isolated_home  # noqa: F401
import os
import sys
from contextlib import ExitStack, nullcontext
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import advisor_ops
import automatic_login_checks as fixtures
import channel_adapters as ca
import channel_login
import login_feedback
import login_sites
import portal_login
import session_manager as sm

CHANNELS = ("court_online", "womail", "12315", "petition", "hotline12345", "gd_ysqgk", "gdla_bar")
SIGNED = "退出登录 收件箱 个人中心"
HTML = """<meta charset=utf-8><title>示例机构</title><body>请先登录<input type=password>
<script>if(document.cookie.includes("sample=yes") && localStorage.localKey==="localValue"
           && sessionStorage.tabKey==="tabValue"){
 history.replaceState(null,"","/workspace"); document.body.innerText="退出登录 收件箱 个人中心";
}</script>"""
ENTER = """() => {
 document.cookie="sample=yes; Secure; Path=/";
 localStorage.localKey="localValue"; sessionStorage.tabKey="tabValue";
 history.replaceState(null,"","/workspace"); document.body.innerText="退出登录 收件箱 个人中心";
}"""


class Local(fixtures.Fixture):
    def route(self, route):
        route.fulfill(body=HTML, content_type="text/html; charset=utf-8")

    def install(self, stack):
        from playwright.sync_api import Page
        self.browser(stack)
        stack.enter_context(patch.object(Page, "wait_for_timeout", lambda *args: None))
        stack.enter_context(patch.object(sm, "resolve_chromium_bin", return_value=fixtures.browser_path()))


class Scripted(Local):
    def install(self, stack):
        browser = MagicMock()
        browser.chromium.launch_persistent_context.side_effect = self.launch
        api = SimpleNamespace(sync_playwright=lambda: nullcontext(browser))
        stack.enter_context(patch.dict(sys.modules, {"playwright.sync_api": api}))
        stack.enter_context(patch.object(sm, "resolve_chromium_bin", return_value="mock"))
        stack.enter_context(patch.object(portal_login, "load_requested", lambda page, url: page.goto(url)))
        stack.enter_context(patch.object(portal_login, "_inspect", lambda site, page, *_: (page, page, {})))

    def launch(self, user_data_dir, **kwargs):
        ctx, page = MagicMock(), MagicMock()
        ctx.pages, page.context = [page], ctx
        page.title.return_value = "示例机构"
        cookie = [{"name": "sample", "value": "yes"}]

        def visit(url, **kwargs):
            script = str(ctx.add_init_script.call_args)
            page.url = url
            if (ctx.add_cookies.called and ctx.add_cookies.call_args.args[0] == cookie
                    and all(x in script for x in ("localValue", "tabValue", login_sites.origin(url)))):
                evaluate(ENTER)

        def evaluate(code):
            if code == ENTER:
                page.url = login_sites.origin(page.url) + "/workspace"
                ctx.cookies.return_value = cookie
                page.inner_text.return_value = SIGNED
            return dict(origin=login_sites.origin(page.url), local={"localKey": "localValue"},
                        session={"tabKey": "tabValue"})

        def locate(selector):
            loc = MagicMock()
            loc.first = loc
            loc.count.return_value = int(page.inner_text.return_value == SIGNED and
                                         selector.startswith(("text=退出", "text=收件箱")))
            return loc

        page.goto.side_effect, page.evaluate.side_effect, page.locator.side_effect = visit, evaluate, locate
        return ctx


def sign_in(loop):
    loop.form.page.evaluate(ENTER)
    return "sms"


def exercise(fixture, check):
    mgr = fixture.manager
    with ExitStack() as stack:
        fixture.install(stack)
        stack.enter_context(patch.object(portal_login.login_forms.Form, "password", side_effect=TimeoutError))
        stack.enter_context(patch.object(portal_login.login_forms.Form, "sms", return_value=""))
        adaptive = stack.enter_context(patch.object(portal_login.login_loop.LoginLoop, "run",
                                                    autospec=True, side_effect=sign_in))
        locks = stack.enter_context(patch.object(mgr, "profile_lock", wraps=mgr.profile_lock))
        for channel in CHANNELS:
            adapter = ca.get_adapter(channel, region="guangdong", session_mgr=mgr)
            key = getattr(adapter, "session_key", channel)
            locks.reset_mock()
            adaptive.reset_mock()
            result = channel_login.login(adapter, allow_human_fallback=False)
            verified = adapter.check_session()
            saved = channel_login.login(adapter, allow_human_fallback=False)
            check(f"{fixture.mode} {channel} restores cookies and both stores in native browser",
                  result.get("status") == verified.get("status") == saved.get("status") == "AUTH_OK"
                  and saved.get("method") == "persistent_profile" and adaptive.call_count == 1
                  and mgr.state_path(key).exists() and mgr.storage_path(key).exists()
                  and len(locks.call_args_list) >= 3 and all(c.args == (key,) for c in locks.call_args_list),
                  str((result.get("status"), verified.get("status"), adaptive.call_count)))


def check_chat(root, check):
    for channel in CHANNELS:
        adapter = ca.get_adapter(channel, session_mgr=sm.SessionManager(root / "chat"))
        probe = "_check_webmail_session" if channel == "womail" else "check_session"
        with patch.object(adapter, probe, side_effect=[TimeoutError(), {"status": "AUTH_OK"}]), \
                patch.object(portal_login, "smart_login_url", return_value={"status": "AUTH_OK"}) as login, \
                patch.object(advisor_ops, "print_result"), patch.object(advisor_ops, "_mark_ready", lambda _, rc: rc):
            rc = advisor_ops._run_smart_login(channel, adapter, ttl=120, notify_telegram=False, allow_web_takeover=True)
            check(f"Chat {channel} recovers from session probe exception", rc == 0 and login.call_count == 1
                  and login.call_args.kwargs["session_mgr"] is adapter.sessions)


def limits(check):
    def make():
        return login_sites.LoginSite("12315", ca.get_adapter("12315").login_url, ((), (), ()), {}, None)

    with channel_login.scope():
        a = make()
        a.submitted_password()
        a.remaining_sms -= 1
        b = make()
        again = b.retry_password("wrong")
        b.submitted_password()
        b.remaining_sms -= 1
        check("Budget survives method and site object changes", again and not b.retry_password("wrong")
              and make().password_attempted and make().remaining_sms == 0)
    for msg in ("密码错误", "账户已锁定", "Wrong password", "Account locked"):
        with channel_login.scope():
            site = make()
            site.submitted_password()
            issue = login_feedback.outcome(msg)
            check(f"Terminal feedback {msg}", issue == "account" and not site.retry_password(issue)
                  and make().password_attempted and not make().retry_password("wrong"))


def run(root, check):
    with patch.dict(os.environ, {"HOME": str(root)}, clear=True), patch.object(login_sites.permissions, "granted", return_value=True):
        check_chat(root, check)
        limits(check)
        check_readers(root, check)
        check_recovery(root, check)
        check_gaps(check)
        exercise(Scripted(root, "scripted-reopen"), check)
        if find_spec("playwright") and fixtures.browser_path():
            try:
                exercise(Local(root, "chromium-reopen"), check)
                import quick_login_checks
                quick_login_checks.chromium(root, check)
            except Exception as exc:
                if not any(x in str(exc) for x in ("shutdown: Operation not permitted", "error while loading shared libraries")):
                    raise
                print("SKIP channel Chromium fixtures: sandbox or missing libraries")
        else:
            print("SKIP channel Chromium fixtures: no local browser")


def check_readers(root, check):
    from adapters import gd_ysqgk
    from petition_closures import classification, parse_detail
    import private_trace as trace
    consumer = ca.get_adapter("12315")
    for row in [{"ID": "x"}, {"status": "done"}, {"ID": {}, "status": "done"}, {"ID": "x", "CLZT": "unknown"}]:
        response = SimpleNamespace(url="listCase", status=200, json=lambda: {"rows": [row]})
        try:
            consumer._read_list(response, "complaint")
        except ValueError:
            rejected = True
        else:
            rejected = False
        check("Missing or changed case fields rejected", rejected)
    check("Disclosure list requires an identified row and status",
          not gd_ysqgk._valid_list({"list"}, [{"applyNo": "sample", "renamed": "done"}])
          and gd_ysqgk._valid_list({"list"}, [{"applyNo": "sample", "statusName": "done"}]))
    detail = parse_detail(["办理进度：", "办理时间：已办结", "新字段：示例", "办理相关附件："])
    check("Unexpected timeline field cannot prove either reply or blank", not classification(dict(detail, ok=True)))
    page = MagicMock()
    page.evaluate.return_value = [[["标题", "发件人"], ["答复", "示例"]]]
    check("Unrecognized headings cannot become inbox contents", not trace.read_table(page, {"subject": "主题"}, 2))
    with ExitStack() as stack:
        fixture = Scripted(root, "unreadable")
        fixture.install(stack)
        for channel, method in (("12315", "fetch_cases"), ("gd_ysqgk", "fetch_applications"),
                                ("petition", "fetch_petitions"), ("womail", "_check_inbox_via_webmail")):
            adapter = ca.get_adapter(channel, session_mgr=fixture.manager, region="guangdong")
            fixture.manager.state_path(channel).write_text("{}")
            with patch.object(adapter, "_is_logged_in_page", return_value=True):
                snapshot = getattr(adapter, method)()
            note = trace.read("watch")[-1]["phases"][-1]
            check(f"{channel} missing list stays incomplete and private",
                  snapshot.get("incomplete") and not snapshot["ok"] and note["channel"] == channel
                  and note["reason"] == ("missing_response" if channel == "12315" else "invalid") and "示例" not in str(note))


def check_recovery(root, check):
    import form_job
    import deadline_watch
    mgr = sm.SessionManager(root / "recovery")
    adapter = ca.get_adapter("12315", session_mgr=mgr)
    expired = dict(ok=False, status="AUTH_REQUIRED")
    valid = dict(ok=True, status="AUTH_OK", cases=[])
    with patch.dict(os.environ, P12315_USER="sample", P12315_PWD="sample"), \
            patch.object(adapter, "fetch_cases", side_effect=[expired, valid]), \
            patch.object(adapter, "check_session", side_effect=[expired, valid]), \
            patch.object(portal_login, "smart_login_url", return_value=valid) as login:
        deadline_watch.fetch_12315_alerts(adapter=adapter, cursor_file=root / "scan", notify_state={})
        check("Silent rescan through the adaptive login", adapter.fetch_cases.call_count == 2
              and login.call_count == 1 and not login.call_args.kwargs["allow_human_fallback"])
    runner = SimpleNamespace(channel="12315", env={}, notify_text_fn=None, notify_photo_fn=None, session_mgr=mgr)
    page = MagicMock()
    with patch.object(portal_login, "smart_login_url", return_value=valid) as login:
        with channel_login.without_login():
            denied = not form_job.authenticate(runner, page, adapter.portal_url)
        check("Web recovery uses the live page and manager, respecting anonymous actions", denied
              and form_job.authenticate(runner, page, adapter.portal_url) and login.call_count == 1
              and login.call_args.kwargs["current"] is page and login.call_args.kwargs["session_mgr"] is mgr)
    with patch.object(adapter, "check_session", return_value=expired), \
            patch.object(portal_login, "_run_site", return_value=valid):
        check("Generic success rejected if the native probe fails",
              not channel_login.login(adapter, allow_human_fallback=False)["ok"]
              and mgr.read_metadata("12315")["status"] == "AUTH_REQUIRED")


def check_gaps(check):
    import deadline_watch
    from adapters import court_online
    from adapters.base import AdapterError
    for cards in ([], [{"status": "待提交", "court": "示例法院"}]):
        try:
            court_online._read_draft_cards(cards)
        except AdapterError:
            rejected = True
        else:
            rejected = False
        check("Missing draft controls or fields stop cleanup", rejected)
    mail = ca.get_adapter("womail")
    with patch.object(mail, "_check_webmail_session", side_effect=TimeoutError), \
            patch.object(mail, "authenticate_with_password", return_value={"status": "AUTH_OK"}) as renew:
        deadline_watch.keep_webmail_ready(mail, {})
        check("A timed-out mail probe still attempts silent recovery", renew.call_count == 1
              and not renew.call_args.kwargs["allow_human_fallback"])
