"""Scripted planner regression tests, plus the same pages in optional Chromium."""
from contextlib import redirect_stdout, redirect_stderr
from importlib.util import find_spec
from io import StringIO
import json
import os
from unittest.mock import patch

import ai_page_helper as aph
import login_controls as controls
import login_handover_checks as handover
import login_interaction_checks as interactions
import login_loop
import portal_result_checks
import signed_home_checks
import slow_login_checks
import login_observation
import portal_login
from login_loop_pages import PAGES, HOSTILE, VALUES, URL, METHOD, Scripted, answers, browser_run, plan


def scripted(root, check):
    for name in PAGES:
        store = root / name
        with patch.dict(os.environ, LEGAL_LEARNED_SELECTORS_PATH=str(store)):
            case = Scripted(name)
            output = StringIO()
            with redirect_stdout(output), redirect_stderr(output):
                result = case.run()
            unsafe = name in HOSTILE
            if name == "public":
                check("Public home after login cannot certify", not result and not store.exists())
                continue
            check("Login loop " + name, (not result and not case.events and not store.exists())
                  if unsafe else result == METHOD[name])
            data = store.read_text() if store.exists() else ""
            material = data + output.getvalue() + str(case.notes) + str(case.loop.history) + str(case.prompts)
            check("No credentials in model, history, notices or storage " + name,
                  case.prompts and not any(v in material for v in VALUES.values()))
            if unsafe:
                continue
            if name == "correct":
                check("Wrong control observed", "no change" in case.prompts[2] and "本人是自然人" in case.prompts[1])
            page_checks(name, case, check)
            second = Scripted(name)
            check("Verified replay " + name, second.run([]) == result and not second.prompts
                  and "*个人用户" not in second.events and store.stat().st_mode & 0o777 == 0o600)


def page_checks(name, case, check):
    if name == "retry":
        check("Refusal fed back, other way used", "refused" in case.prompts[1] and "注册" not in case.events)
    if name == "owner_retry":
        check("Ask planner again before owner", "try another control or method" in case.prompts[1])
    if name in ("slider", "auto_slider"):
        check("Visible slider before SMS " + name, case.events[:3] == ["phone", "slider", "发送验证码"]
              and '"role": "slider"' in case.prompts[0])
    if name == "home":
        check("Same browser context revisits home once", case.page.context.new_page.call_count == 1)
    if name == "loading":
        check("Transient error page reloaded", case.page.reload.call_count == 1)
    if name == "auto_register":
        check("Only one registration question", len(case.notes) == 1)


def changing(case):
    for i in range(16):
        obs, targets = login_observation.view(case.form)
        yield dict(obs, body_text=str(i)), targets


def limits(check):
    case = Scripted("unusual")
    check("Unverified done receives one correction", not case.run([plan("done")]*20) and len(case.prompts) == 2)
    case = Scripted("unusual")
    with patch.object(case.loop, "observe", side_effect=changing(case)):
        check("15-decision ceiling", not case.run([plan("scroll")]*20) and len(case.prompts) == 15)
    case = Scripted("unusual")
    case.form.site.loop_seconds = 0
    check("Deadline stops before model", not case.run() and not case.prompts)


def boundaries(root, check):
    store = root / "policy"
    with patch.dict(os.environ, LEGAL_LEARNED_SELECTORS_PATH=str(store)):
        case = Scripted("correct")
        steps = [plan("done"), plan("click", True), plan("click", 0, value="unsafe"),
                 plan("click", 0), plan("click", 0), plan("wait"), *list(answers("correct"))[1:]]
        check("Invalid and repeated plans are inert, done cannot certify", case.run(steps) == "password"
              and case.events.count("*个人用户") == 1 and "choose another way" in str(case.prompts))
        key, field = login_loop.cache_key(login_loop.origin(URL)), login_loop.CACHE
        aph.save_learned_selector(key, field, json.dumps([dict(plan("click"), selector="absent")]))
        for i in (1, 2):
            case = Scripted("correct")
            case.run([])
            check("Stale learned step miss " + str(i), bool(aph.load_learned_selector(key, field)) == (i == 1)
                  and len(case.prompts) == 3)
        limits(check)
        case = Scripted("account")
        case.form.site.password_attempted = True
        check("Password attempt carried over from patterns", not case.run() and not case.events)
        case = Scripted("sms")
        case.form.site.remaining_sms = 0
        check("No third request", not case.run() and case.events == ["phone"])
        case = Scripted("account")
        check("Secret cannot fill text control", not case.run([plan("fill", 0, "password")]) and not case.events)
        case = Scripted("account")
        check("No SMS before password", not case.run([plan("fill", 0, "phone", "sms")]) and not case.events)
        case = Scripted("unusual")
        case.form.site.interactive = True
        case.form.password = case.form.sms = lambda: ""
        case.form.qr = lambda: "ok"
        check("Outage goes to QR without a warning", case.run([], via_portal=True) == "qr" and not case.notes)
        check("Unsupported owner reason not echoed", case.run([plan("needs_owner", reason="人脸识别")],
              via_portal=True) == "qr" and not case.notes)
        case.form.site.interactive = False
        case.form.qr = lambda: 1/0
        case.page.inner_text.side_effect = lambda *a, **kw: "请刷脸"
        check("Background never asks", not case.run([plan("needs_owner", reason="刷脸")], via_portal=True)
              and not case.notes)
        case.form.site.interactive = True
        case.form.qr = lambda: ""
        case.run([plan("needs_owner", reason="刷脸")]*2, via_portal=True)
        check("Owner reason grounded in page", len(case.notes) == 1 and "请刷脸" in case.notes[0])


def continuation(root, check):
    with patch.dict(os.environ, LEGAL_LEARNED_SELECTORS_PATH=str(root / "continuation")):
        case = Scripted("account")
        def fast():
            case.form.method = "password"
            account = case.node(0, "account")
            account.element_handle.return_value = account
            case.form.fill(account, VALUES["account"], "account")
            return ""
        case.form.password = fast
        case.form.sms = lambda: ""
        result = case.run(list(answers("account"))[1:], via_portal=True)
        check("Continue after fast path fill", result == "password" and case.events.count("account") == 1
              and "fast path" in case.prompts[0] and VALUES["account"] not in str(case.prompts))
        second = Scripted("account")
        check("Learned prefix includes fast path", second.run([]) == result and not second.prompts)
    with patch.dict(os.environ, LEGAL_LEARNED_SELECTORS_PATH=str(root / "clock")):
        case = Scripted("split")
        clock = [0]
        def wait(*args):
            clock[0] += 300
            return VALUES["sms_code"]
        case.form.receive = wait
        with patch.object(login_loop.time, "monotonic", lambda: clock[0]):
            check("Five minutes waiting for SMS excluded", case.run() == "sms" and clock[0] == 300)
    with patch.dict(os.environ, LEGAL_LEARNED_SELECTORS_PATH=str(root / "expired")):
        case = Scripted("unusual")
        def late():
            clock[0] += 181
            yield plan("click", 0)
        with patch.object(login_loop.time, "monotonic", lambda: clock[0]):
            check("No action on late model result", not case.run(late()) and not case.events)
        case = Scripted("unusual")
        def switch():
            case.page.url = "https://untrusted.invalid/login"
            yield plan("click", 0)
        try:
            case.run(switch())
            denied = False
        except login_loop.ac.AuthChallengeError:
            denied = True
        check("Origin changed while planning", denied and not case.events and not case.notes)
        case = Scripted("account")
        case.form.site.entries = case.form.site.fills = ()
        check("Bound account cannot move to another origin", not case.run() and not case.events)


def policy(check):
    case = Scripted("unusual")
    meta = case.meta(0, "下一步")
    def blocked(filled=(), **kw):
        try:
            controls.guard(dict(meta, **kw), login_loop.origin(URL), filled)
            return False
        except controls.Unsafe:
            return True
    for label in ("注册", "修改密码", "换绑手机", "支付", "提交申请", "签署文件", "删除", "付款"):
        check("Refuse only direct risk " + label, blocked(signals=label) and not blocked(near=label)
              and not blocked({"account"}, near=label) and blocked({"account"}, near="点击下一步将" + label))
    for path in ("register", "reset-password", "rebind", "pay", "%73ubmit", "sign", "delete"):
        check("Refuse form destination " + path, blocked(targets=[URL + "/" + path]))
    unusual = dict(meta, text="开启旅程", signals="开启旅程", sole_submit=True, password=True)
    check("Unfamiliar unique submit on explicit login form",
          controls.click_kind(unusual, "password", {"password"}) == "advance")
    obs, targets = login_observation.view(case.form)
    targets[0][1]["signals"] = "注册"
    check("Revalidate pinned element", not case.loop.step(plan("click", 0), obs, targets) and not case.events)
    case.page.url = "https://fixture.gov.cn/public"
    check("A public redirect cannot certify", not portal_login._is_generic_logged_in(case.page, URL))
    case.page.url = "https://fixture.gov.cn/protected"
    check("Path alone cannot certify", not portal_login._is_generic_logged_in(case.page, URL))


def action_scope(check):
    case = Scripted("unusual")
    meta = case.meta(0, "登录")
    value = login_loop.origin(URL)

    def allowed(filled=(), key="", **kwargs):
        node = dict(meta, **kwargs)
        try:
            controls.guard(node, value, filled, key)
            if not key:
                controls.click_kind(node, "password", filled)
            return True
        except controls.Unsafe:
            return False

    for url in ("", "#", "#login", URL, "javascript:void(0);", "https://id.gov.cn/login"):
        check("Harmless or permitted destination " + url, allowed(targets=[url]))
    for url in ("https://other.invalid/login", "http://id.gov.cn/login", "javascript:register()",
                "javascript:location.href='https://other.invalid'"):
        check("Unsafe destination " + url, not allowed(targets=[url]))
    check("Foreign password destination even with permitted SSO", not allowed(key="password",
          form_target="https://id.gov.cn/login"))
    check("Own handlers are checked", allowed(handlers="showPopup()") and not allowed(handlers="registerUser()")
          and not allowed(handlers="submitMatter()") and not allowed(handlers="location.assign('https://other.invalid')"))
    filled = {"phone"}
    check("Scope changes after filling", allowed(nav=True, in_form=False) and not allowed(filled, nav=True, in_form=False)
          and not allowed(filled, in_form=False) and allowed(filled, in_form=True))
    check("Modal and method switching after filling",
          allowed(filled, in_form=False, text="确   定", in_modal=True)
          and allowed(filled, in_form=False, text="切换登录方式"))
    check("No submission through a disguised form button", not allowed(filled, near="点击“登录”后将提交申请")
          and allowed(filled, near="忘记密码？点击找回。未注册的手机号将自动注册。"))
    check("Only first-party terms after filling", allowed(filled, checkbox=True, text="同意本站用户协议")
          and not allowed(filled, checkbox=True, text="同意第三方服务条款"))


def registration(check):
    case = Scripted("auto_register")
    forms = login_loop.login_forms
    check("Standalone register links do not request registration consent",
          not forms.AUTO_REGISTER.search("短信登录获取验证码登录立即注册忘记密码"))
    check("Automatic registration variants are warnings",
          all(forms.AUTO_REGISTER.search(t) and not forms.outcome(t)
              for t in ("登录即注册", "登录后将创建新账号", "未注册的用户将自动为您注册")))
    check("Registration warning is not a missing account error", not case.form.problem())
    with patch.object(login_loop.ac, "AuthChallengeStore") as store:
        store.return_value.wait_for_code.return_value = "同意注册"
        case.form.confirm_registration()
        case.form.confirm_registration()
        check("Explicit approval once per origin", len(case.notes) == 1
              and store.return_value.wait_for_code.call_count == 1 and "自动注册" in case.notes[0])
    for interactive in (True, False):
        case = Scripted("auto_register")
        case.form.site.interactive = interactive
        with patch.object(login_loop.ac, "AuthChallengeStore") as store:
            store.return_value.wait_for_code.return_value = "不同意"
            try:
                case.form.confirm_registration()
                denied = False
            except login_loop.ac.AuthChallengeError:
                denied = True
            check("No SMS without approval " + str(interactive), denied and not case.events
                  and len(case.notes) == int(interactive) and case.form.site.remaining_sms == 2)


def feedback(root, check):
    with patch.dict(os.environ, LEGAL_LEARNED_SELECTORS_PATH=str(root / "failure")):
        case = Scripted("unusual")
        click = case.click
        attempts = []
        def fail_once(key):
            attempts.append(key)
            if len(attempts) == 1:
                raise RuntimeError(VALUES["password"])
            click(key)
        case.click = fail_once
        check("Failed click retries without raw exception", case.run([plan("click", 0), *answers("unusual")])
              == "password" and "failed" in case.prompts[1] and VALUES["password"] not in str(case.prompts))
    with patch.dict(os.environ, LEGAL_LEARNED_SELECTORS_PATH=str(root / "choice")):
        case = Scripted("correct")
        owner = plan("needs_owner", reason="选择用户类型")
        check("Do not refer a natural person choice back to owner",
              case.run([owner, owner, *answers("correct")]) == "password" and not case.loop.note)
    case = Scripted("unusual")
    obs, _ = login_observation.view(case.form)
    obs["elements"] = [dict(obs["elements"][0], text=t) for t in ("证书认证", "设备认证")]
    note = login_loop.explain("请选择身份" + VALUES["password"], obs)
    check("Owner sees redacted page choices only", all(t in note for t in ("证书认证", "设备认证"))
          and VALUES["password"] not in note)
    case.page.evaluate.side_effect = None
    case.page.evaluate.return_value = [
        ["body", False, VALUES["password"], ""], ["body>:nth-child(1)", False, "", ""],
        ["body>:nth-child(2)", True, "", ""], ["body>:nth-child(3)", False, VALUES["password"], VALUES["password"]]]
    login_observation.masks(case.form)
    selector = case.page.locator.call_args.args[0]
    check("Mask only populated fields and reflected secrets", selector == "body>:nth-child(2),body>:nth-child(3)"
          and VALUES["password"] not in str(case.page.evaluate.call_args))


def signed_in(check):
    case = Scripted("home")
    page = case.page
    page.url = URL.replace("login", "home")
    verify = portal_login._is_generic_logged_in
    for marker in ("退出", "退出登录", "安全退出", "注销登录", "个人中心"):
        page.inner_text.side_effect = None
        page.inner_text.return_value = "示例用户 " + marker
        check("Positive evidence " + marker, verify(page))
    for text in ("登录 个人中心", "欢迎 登录", "登录失败", "密码错误", "", "503 Service Unavailable"):
        page.inner_text.return_value = text
        check("No session evidence " + text, not verify(page, URL, submitted=True)
              and not page.context.new_page.called)
    page.inner_text.return_value = "欢迎回来"
    check("No fresh visit before submission", not verify(page, URL) and not page.context.new_page.called)
    probe = page.context.new_page.return_value
    check("Submitted login checked on original URL", verify(page, URL, submitted=True) and probe.close.called
          and probe.goto.call_args.args == (URL,) and verify(page, revisited=True))
    probe.url = URL
    check("Revisit redirected to login", not verify(page, URL, submitted=True))
    probe.url = page.url
    probe.inner_text.return_value = "首页 登录"
    check("Revisit shows login link", not verify(page, URL, submitted=True))
    page.inner_text.side_effect = ["", "已加载"]
    portal_login.load_requested(page, URL)
    check("Wait for a slow page before reloading", not page.reload.called)
    page.inner_text.side_effect = ["", ""]
    portal_login.load_requested(page, URL)
    check("Reload an empty page once", page.reload.call_count == 1)


def browsers(root, check, executable):
    if not find_spec("playwright") or not executable:
        print("SKIP login loop Chromium unavailable")
        return
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(headless=True, executable_path=executable,
                                         args=["--host-resolver-rules=MAP * ~NOTFOUND"])
        except Exception as exc:
            print("SKIP login loop Chromium startup", type(exc).__name__)
            return
        with browser:
            import feed_window_checks
            feed_window_checks.browser_checks(browser, check)
            portal_result_checks.browser_checks(browser, root, check)
            slow_login_checks.browser_checks(browser, root, check)
            signed_home_checks.browser_checks(browser, root, check)
            interactions.browser_checks(browser, check)
            handover.browser_checks(browser, check)
            for name in PAGES:
                steps, result, notes = browser_run(browser, name, root / ("browser-" + name))
                expected = "" if name in HOSTILE or name == "public" else METHOD[name]
                check("Chromium login loop " + name, result == expected and 0 < steps <= 15 and len(notes) == int(name == "auto_register"))


def run(root, check, executable):
    root = root / "loop"
    root.mkdir()
    portal_result_checks.run(root, check)
    slow_login_checks.run(root, check)
    interactions.run(root, check)
    handover.run(root, check)
    scripted(root, check)
    boundaries(root, check)
    continuation(root, check)
    policy(check)
    action_scope(check)
    registration(check)
    feedback(root, check)
    signed_in(check)
    browsers(root, check, executable)
