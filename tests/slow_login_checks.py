import isolated_home  # noqa: F401
from contextlib import contextmanager, nullcontext, redirect_stdout
from io import StringIO
import json
import os
import sys
from unittest.mock import patch

import advisor_ops
import chat_login
import channel_login
import login_feedback
import login_forms
import login_loop
import login_sites
import login_sms
import ops_output
import portal_login
import private_trace
import sms_relay
from login_loop_pages import PAGES, Scripted, URL, VALUES, answers, make_form, plan


@contextmanager
def isolated(root, name):
    with patch.dict(os.environ, LEGAL_LEARNED_SELECTORS_PATH=str(root / name)):
        yield


def traced(case, steps):
    @private_trace.trace_login
    def run(channel, url):
        return dict(ok=bool(case.run(steps)))
    run("demo", URL)
    return private_trace.read("login")[-1]


def diagnostics(root, check):
    with isolated(root, "empty"):
        case = Scripted("unusual")
        case.page.inner_text.side_effect = lambda *a, **k: "请刷脸 private_marker"
        owner = plan("needs_owner", reason="绑定 private_marker")
        row = traced(case, [owner, None, None, None])
        check("Empty planner after owner request has three visible attempts",
              row.get("ended") == "planner_unavailable" and row.get("last_page") == "face"
              and [s["action"] for s in row["actions"]] == ["needs_owner"] + ["planner"] * 3
              and len(case.prompts) == 4)
        row = traced(Scripted("unusual"), [owner, owner])
        check("Owner stop is recorded without the model reason", row.get("ended") == "owner_needed"
              and row.get("last_host") == "fixture.gov.cn" and "private_marker" not in str(row))
        case = Scripted("unusual")
        with patch.object(case.loop, "choose", side_effect=[ValueError("private_marker"), None, None, None]):
            row = traced(case, [])
        check("Transient exception and empty turns leave only fixed diagnostics",
              len(row["actions"]) == 4 and row["actions"][0]["refused"] == "navigation")
        with patch.object(sys, "argv", ["advisor_ops", "--login-trace"]), redirect_stdout(StringIO()) as output:
            advisor_ops.main()
        check("Trace alias shows only local diagnostics", "private_marker" not in output.getvalue()
              and json.loads(output.getvalue())["traces"][-1] == row)
        case = Scripted("unusual")
        case.form.site.loop_seconds = 0
        check("No budget before the first turn", traced(case, []).get("ended") == "time")
        case = Scripted("unusual")
        check("Six invalid plans", traced(case, [plan("click", 90)] * 6).get("ended") == "rejected")
        case = Scripted("unusual")
        case.form.site.loop_steps = login_loop.LIMIT
        check("No extra turns", traced(case, []).get("ended") == "steps")


def retry(root, check):
    with isolated(root, "retry-empty"):
        case = Scripted("unusual")
        row = traced(case, [None, None, *answers("unusual")])
        check("Retry two empty answers and then finish", row.get("ended") == "signed"
              and len(case.prompts) == 6)
    with isolated(root, "retry-signed"):
        case = Scripted("unusual")
        def wait(ms):
            if case.prompts:
                case.stage = len(PAGES[case.name])
        case.page.wait_for_timeout.side_effect = wait
        row = traced(case, [None, plan("click", 0)])
        check("Check success before asking a second time", row.get("ended") == "signed"
              and len(case.prompts) == 1 and not case.events)
    with isolated(root, "retry-time"):
        case = Scripted("unusual")
        now = [0]
        case.form.site.loop_seconds = .1
        case.page.wait_for_timeout.side_effect = lambda ms: now.__setitem__(0, now[0] + ms / 1000)
        with patch.object(login_loop.time, "monotonic", lambda: now[0]):
            row = traced(case, [None] * 4)
        check("Retry pauses respect remaining time", len(case.prompts) == 1 and now == [.1]
              and row.get("ended") == "time")


def picture(root, check):
    case = Scripted("picture")
    f = case.form
    calls = []
    def submit(key):
        calls.append(key)
        if len(calls) == 1:
            f.feedback.inspect([], ["图形验证码错误"])
        else:
            case.stage = 1
    case.click = submit
    f.refresh_picture = lambda *a: True
    pair = [plan("fill", 0, "account"), plan("fill", 1, "password")]
    with isolated(root, "auto-picture"):
        row = traced(case, [*pair, plan("fill", 2, "picture_code"), plan("click", 3), *pair, plan("click", 3)])
    check("Guard fills the fresh picture before the same click", row.get("ended") == "signed"
          and len(case.prompts) == 7 and case.events == ["account", "password", "picture_code"] * 2
          and len(calls) == 2 and f.site.budget.passwords == 2)
    check("Automatic challenge fill is visible", [s.get("field") for s in row["actions"]].count("picture_code") == 2)


def second_case(mode, events):
    case = Scripted("method")
    f = case.form
    f.site.interactive = mode.startswith("owner")
    f.receive = login_forms.Form.receive.__get__(f)
    def body(*args, **kwargs):
        if case.stage == 0:
            return "用户登录"
        if case.stage == 2:
            return "退出登录"
        prefix = "短信已发送" if mode in {"sent", "missing", "owner_missing"} else ""
        return prefix + "请输入手机***收到的短信验证码"
    case.page.inner_text.side_effect = body
    def click(key):
        if key == "进入系统":
            events.append("password")
            case.entered.clear()
            case.stage = 1
        if key == "获取验证码":
            events.append("send")
        if key == "确认" and "sms_code" in case.entered:
            case.stage = 2
    case.click = click
    return case


def sms_attempt(root, mode, events):
    @contextmanager
    def lease(*args, **kw):
        events.append("owner" if mode.startswith("owner") else "lease")
        try:
            yield (lambda: None) if mode.startswith("owner") else {}
        finally:
            events.append("closed")
    def poll(channel, **kwargs):
        events.append("poll")
        assert kwargs["since_ms"] == 1000 and kwargs["extract"] == sms_relay.unique_login_code
        assert "示例平台" in kwargs["keywords"]
        messages = [dict(timestampMs=1001, content="其他单位验证码" + "4"*6),
                    dict(timestampMs=999, content="示例平台验证码" + "5"*6)]
        if "missing" not in mode and (mode not in {"request", "limit"} or "send" in events):
            messages.append(dict(timestampMs=1001, content="示例平台验证码" + VALUES["sms_code"]))
        code = kwargs["extract"](messages, since_ms=kwargs["since_ms"], keywords=kwargs["keywords"])
        if not code:
            raise sms_relay.SmsRelayError()
        return code
    case = second_case(mode, events)
    if mode == "limit":
        case.form.site.remaining_sms = 1
    case.form.site.timeout = .01
    plans = [*answers("method"), plan("click", 1)]
    if mode == "request":
        plans.append(plan("click", 1))
    plans.append(plan("click", 2))
    if mode == "abandon":
        plans = plans[:3]
    pages = [PAGES["method"][0], ["sms_code", "获取验证码", "确认"]]
    with isolated(root, "factor-" + mode), patch.dict(PAGES, method=pages), \
            patch.object(login_sites.LoginSite, "password_sms", True, create=True), \
            patch.object(login_sms.time, "time_ns", return_value=1000000000), \
            patch.object(login_sms, "WAIT_SECONDS", 0), patch.object(login_sms, "challenge", lease), \
            patch.object(sms_relay, "is_sms_relay_configured", return_value=True), \
            patch.object(sms_relay, "silent_sms_lease", lease), patch.object(sms_relay, "poll_sms_otp", poll), \
            patch("ai_service_client.call_unified_json", side_effect=plans + [None] * 3):
        row = private_trace.trace_login(lambda channel, url: dict(ok=bool(case.loop.run())))("demo", URL)
    return row["ok"], case, private_trace.read("login")[-1]


def second_factor(root, check):
    for mode in ("ready", "sent", "request", "missing", "owner", "owner_missing", "abandon", "limit"):
        events = []
        ok, case, row = sms_attempt(root, mode, events)
        expected = mode in {"ready", "sent", "request", "owner"}
        check("Password window lifecycle " + mode,
              events[:2] == ["owner" if mode.startswith("owner") else "lease", "password"]
              and events.count("closed") == 1 and ok == expected and not case.loop.pending)
        check("SMS budget and no duplicate " + mode,
              events.count("send") == int(mode == "request") and case.form.site.remaining_sms ==
              (0 if mode in {"request", "limit"} else 1))
        check("Only matched codes reach a field " + mode, case.events.count("sms_code") == int(expected)
              and VALUES["sms_code"] not in str(row) and len(case.notes) == int(mode == "owner_missing"))
        if mode == "missing":
            check("No forwarded code", row.get("last_page") == "second_factor" and row.get("ended") == "owner_needed")


def slow(root, check):
    for name in ("busy", "empty", "redirect", "forever"):
        case = Scripted("method")
        now = [0]
        def wait(ms):
            now[0] += ms / 1000
        def body(*args, **kw):
            if not case.stage:
                return "用户登录"
            if name != "forever" and now[0] >= 12:
                return "退出登录"
            return {"empty": "", "redirect": "正在跳转，请稍候"}.get(name, "登录中")
        case.page.inner_text.side_effect = body
        case.page.wait_for_timeout.side_effect = wait
        with isolated(root, "slow-" + name), patch.object(login_loop.time, "monotonic", lambda: now[0]):
            row = traced(case, list(answers("method")))
        check("No planning while waiting " + name,
              (row.get("ended") == "signed" and len(case.prompts) == 3 and 12 <= now[0] < 12.3)
              if name != "forever" else 20 <= now[0] < 22 and row.get("last_page") == "loading")
        check("Never reload a callback " + name, not case.page.reload.called)


def handover(root, check):
    case = Scripted("method")
    f, page = case.form, case.page
    f.site.phone_view = False
    f.site.fresh = False
    moved = "https://landing.fixture.gov.cn/return?private_marker"
    def redirect():
        f.before_submission("password")
        f.submitted = True
        page.url = moved
        case.stage = 1
        f.check()
    f.password = redirect
    with isolated(root, "fast-redirect"), patch.object(login_forms, "Form", return_value=f), \
            patch.object(portal_login, "_inspect", return_value=(page, page, {})) as starts, \
            patch.object(portal_login, "_save_generic_auth_ok", return_value=dict(ok=True)):
        result = portal_login._run_site(f.site, URL, None, {}, None, None, page)
    check("A fast-path check after submission cannot restart the browser", result["ok"]
          and starts.call_count == 1 and f.value == login_sites.origin(moved))


def failed_login(case, plans):
    site, page = case.form.site, case.page
    site.phone_view = False
    case.form.password = case.form.sms = lambda: ""
    with patch.object(login_forms, "Form", return_value=case.form), \
            patch.object(portal_login, "_inspect", return_value=(page, page, {})), \
            patch.object(login_loop.vision, "decide", side_effect=plans):
        return portal_login._run_site(site, URL, None, {}, None, None, page)


def failures(root, check):
    with isolated(root, "origin-stop"):
        case = Scripted("unusual")
        def leave():
            case.page.url = "https://private.invalid/untrusted"
            yield plan("click", 0)
        result = failed_login(case, leave())
        check("Refused origin has a fixed reason and cannot restart", result.get("reason") == "origin"
              and not case.events and not case.notes)
    with isolated(root, "password-stop"):
        case = Scripted("method")
        case.form.site.remaining_sms = 0
        with patch.object(login_sites.LoginSite, "password_sms", True, create=True):
            result = failed_login(case, answers("method"))
        check("Shared limit stops before submission", result.get("reason") == "password_limit"
              and case.events == ["account", "password"])
        case.form.site.stop_password()
        result = channel_login.run(case.form.site, None, object(), None, lambda: None)
        check("Adapter retains password stop", result.get("reason") == "password_limit")
    with isolated(root, "face-stop"):
        case = Scripted("unusual")
        case.page.inner_text.side_effect = lambda *a, **kw: "请完成人脸核验"
        result = failed_login(case, [plan("needs_owner", reason="图形码")] * 2)
        check("Background failure returns the page key silently", result.get("reason") == "face"
              and not case.notes)


def reasons(root, check):
    examples = dict(form="用户登录", second_factor="短信验证码", identity_choice="请选择登录身份",
                    face="请完成人脸核验", qr="请扫码", bind="请绑定手机", change_password="请修改密码",
                    terms="请同意用户协议", captcha="请填写图形验证码", error="登录失败", loading="正在跳转",
                    home_signed_out="首页 登录", home_unclear="欢迎回来")
    for key, text in examples.items():
        check("Visible page classification " + key, login_feedback.page_kind(text) == key)
        case = Scripted("unusual")
        case.page.inner_text.side_effect = lambda *a, **kw: text
        with isolated(root, "reason-" + key), patch.dict(os.environ, CHAT_LOGIN="1"), \
                patch.object(chat_login, "_site_reason", ""), patch.object(chat_login, "_asked", False):
            result = ops_output.auth_status(failed_login(case, [None] * 3))
            reply = chat_login.Reply("example", "示例", "", case.notes.append, None)
            reply.finish(2, json.dumps(result))
        check("One specific sentence " + key, result.get("reason") == key and len(case.notes) == 1
              and "网站还没有确认登录成功" not in case.notes[0] and key not in case.notes[0])


def sms_captcha_and_verified(root, check):
    case = Scripted("picture")
    f = case.form
    f.site.password_attempted = True
    f.user = f.pwd = ""
    f.phone = "13800138000"
    f.pictures[(f.value, "sms")] = 2
    obs, _ = login_loop.vision.view(f)
    _, keys_exhausted = case.loop.available(obs)
    check("Exhausted picture_code budget is omitted from SMS available keys", "picture_code" not in keys_exhausted)

    f.pictures.clear()
    f.filled.add("phone")
    f.filled.add("picture_code")
    f.picture_field = case.node(2, "picture_code")
    case.loop.method = "sms"
    login_sms.retry_sms_picture(case.loop, "wrong")
    check(
        "SMS pre-OTP wrong graphic captcha discards picture_code and requests refresh without stopping",
        "picture_code" not in f.filled and f.site.need_picture is True and case.loop.problem == "",
        (f.filled, f.site.need_picture, case.loop.problem),
    )

    f.site.adapter = type("_Ad", (), {"_is_logged_in_page": lambda self, p: True})()
    f.submitted = True
    f.success = lambda *a, **k: False
    check("Form.verified honors built-in adapter._is_logged_in_page on same-origin second_factor page",
          f.verified("second_factor") is True)

    def _unimplemented(self, p):
        raise NotImplementedError
    f.site.adapter = type("_StubAd", (), {"_is_logged_in_page": _unimplemented})()
    f.success = lambda *a, **k: True
    check("Form.verified falls back to generic verification when adapter probe raises NotImplementedError",
          f.verified("home_unclear") is True)


def run(root, check):
    diagnostics(root, check)
    retry(root, check)
    picture(root, check)
    second_factor(root, check)
    slow(root, check)
    handover(root, check)
    failures(root, check)
    reasons(root, check)
    sms_captcha_and_verified(root, check)


def browser_checks(browser, root, check):
    landing = "https://landing.fixture.gov.cn/home"
    for mode in ("redirect", "second"):
        with browser.new_context(service_workers="block") as ctx, isolated(root, "chromium-" + mode):
            form = """<title>示例平台</title><form onsubmit="return false">
                <input placeholder="账号"><input type="password" placeholder="密码">
                <button type="submit" onclick="go()">登录</button></form>
                <script>function go() { %s }</script>"""
            callback = """<p>正在跳转，请稍候</p>
                <script>setTimeout(()=>document.body.innerHTML='退出登录',600)</script>"""
            second = """<p>请输入手机***收到的短信验证码</p><input placeholder="短信验证码">
                <button onclick="window.duplicate=true">获取验证码</button>
                <button onclick="if(document.querySelector('input').value)document.body.innerHTML='退出登录'">确认</button>"""
            script = f"location.href={json.dumps(URL + '/second')}"
            if mode == "redirect":
                script = f"document.querySelector('button').disabled=true; setTimeout(()=>location.href='{landing}',6100)"
            pages = {URL: form % script, landing: callback, URL + "/second": second}
            ctx.route("**/*", lambda r: r.fulfill(body=pages[r.request.url], content_type="text/html;charset=utf-8")
                      if r.request.url in pages else r.abort())
            page = ctx.new_page()
            page.goto(URL)
            f = make_form(page, "method", {}, [])
            with patch.object(login_sites.LoginSite, "password_sms", True), \
                    patch.object(sms_relay, "is_sms_relay_configured", return_value=True), \
                    patch.object(sms_relay, "silent_sms_lease", return_value=nullcontext({})), \
                    patch.object(sms_relay, "poll_sms_otp", return_value=VALUES["sms_code"]), \
                    patch.object(login_loop.vision, "decide", side_effect=[plan("fill", 0, "sms_code"),
                                                                         plan("click", 2)]) as decide:
                result = portal_login._run_forms(f)
            if mode == "redirect":
                check("Browser disabled button and cross-host callback stay in one context",
                      result == "password" and page.url == landing and not decide.called)
            else:
                check("Browser fast password passes pending window to planner",
                      result == "sms" and not page.evaluate("!!window.duplicate") and f.site.remaining_sms == 1
                      and "sms_code" in decide.call_args_list[0].args[4] and not f.sms_window.pending)
