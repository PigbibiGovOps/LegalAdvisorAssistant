import isolated_home  # noqa: F401
from contextlib import ExitStack, nullcontext
from types import SimpleNamespace
from importlib.util import find_spec
import re
import io
import sys
import os
import json
from pathlib import Path
import pwd
from unittest.mock import patch, MagicMock

import agent_launcher
import broker_client
import broker_jobs
import broker_policy
import advisor_ops
import login_forms
import login_permissions as grants
import login_sites
import login_sms
import owner_intents
import owner_controls
import portal_login as portal
import quiet_code_checks
import session_manager as sm
import sms_relay
import telegram_agy_bridge as bridge
import telegram_inbox


OFFICIAL = "https://xzfy.moj.gov.cn"
UNKNOWN = "https://gov.cn.example.com"
FORM = """<!doctype html><meta charset=utf-8><title>全国行政复议服务平台</title>
<style>
.drag-verify { position:relative; width:340px; height:42px; border:1px solid gray; overflow:hidden; }
.drag-inner { position:relative; width:100%; height:100%; background:green; }
.drag-inner::after { content:""; position:absolute; left:100%; width:58px; height:100%; background:blue; }
.drag-verify.success::before { content:"验证通过"; }
</style>
<header><span class="item" onclick="dologin();"> 登录 </span>
<span onclick="dologin()">短信登录</span><span onclick="dologin()">获取验证码</span>
<div class="drag-verify"><div class="drag-inner"></div></div></header>
<main>
<div id="pwd"><input placeholder="账号"><input type=password>
<div id="accountBtn" class="loginbtn">
   登录
   </div></div>
<span>账号登录</span><div onclick="pwd.hidden=true;sms.hidden=false">
   短 信 登录
   </div>
<div hidden id=sms>
<input id=phone placeholder="请输入手机号">
<div class="drag-verify"><div class="drag-inner" style="transform: translateX(-101%);"></div></div>
<span onclick="console.log('preceding')">登录</span>
<input id=code placeholder="请输入验证码"><span id=codeBtn>
   获取验证码
   </span>
<div class="loginbtn login-sms" id="phoneBtn">
   登录
   </div>
立即注册 忘记密码 主办单位：示例事务局
<p>请勿频繁重复提交同一诉求。未注册用户请查看说明。验证码错误时请重试。</p>
</div></main><p id=tip></p>
<script>
const mode="SCENARIO";
function dologin(){ console.log("header"); location.assign("/login"); }
const track=document.querySelector("#sms .drag-verify"), inner=track.firstElementChild;
let start=null, sent=false;
track.hidden=mode!="before";
inner.onmousedown=e=>{start=e.pageX;console.log("pressed")};
document.onmousemove=e=>{
 if(start===null) return;
 const delta=e.pageX-start;
 if(delta>=inner.offsetWidth-10) {
   inner.style.transform="translateX(0)";
   track.classList.add("success");
   start=null;
   console.log("dragged");
   if(mode=="after") sent=true;
 } else inner.style.transform="translateX("+ (delta-inner.offsetWidth) +"px)";
};
document.onmouseup=()=>{
 if(start!==null) inner.style.transform="translateX(-101%)";
 start=null;
};
accountBtn.onclick=()=>console.log("account");
phone.oninput=()=>{tip.textContent="";console.log("phone")};
codeBtn.onclick=()=>{
 console.log("send");
 tip.textContent="";
 if(mode=="unregistered") tip.textContent="该手机号尚未注册";
 if(mode=="frequent") tip.textContent="请求过于频繁";
 if(mode=="after") track.hidden=false;
 else if(track.hidden || track.classList.contains("success")) sent=true;
};
phoneBtn.onclick=()=>{
 if(mode=="wrong") {tip.textContent="验证码错误";return;}
 console.log("submit");
 if(!sent || !code.value || !phone.value) return;
 document.cookie="ready=yes; Secure; Path=/";
 document.body.innerHTML="退出登录";
};
</script>"""


def tap(data, sender="42", chat="42", answer=None, execute=None):
    cb = {"from": {"id": sender}, "data": data, "id": "tap", "message": {"chat": {"id": chat}, "message_id": 1}}
    bridge.handle_callback_query(cb, allowed_chat_id="42", state={}, approval_store=None,
                                 send_text_fn=lambda *a: None, answer_cb_fn=answer or (lambda *a: None),
                                 exec_login_fn=execute)


def permissions(check):
    shown = []
    def deliver(token, chat, text, **kw):
        buttons, = kw["reply_markup"]["inline_keyboard"]
        data = buttons[0]["callback_data"]
        shown.append((text, data))
        tap(data, "99")
        tap(data, chat="99")
        check("Grant requires owner and configured chat", not grants.granted(UNKNOWN))
        execute = MagicMock()
        tap(data, execute=execute)
        check("Live login receives grant without launching twice", not execute.called)
    with patch.object(grants, "tg_send_text", deliver):
        site = login_sites.LoginSite("womail", UNKNOWN, ([], [], []),
                                     {"WOMAIL_USER": "user", "WOMAIL_PWD": "test"}, None, interactive=True)
    text, data = shown[0]
    check("Exact account permission and private grant", "沃邮箱" in text and UNKNOWN[8:] in text
          and UNKNOWN[8:] not in data and site.values[:2] == ("user", "test")
          and not grants.granted(UNKNOWN, "12315") and not grants.granted(UNKNOWN + ":444")
          and grants._path().stat().st_mode & 0o777 == 0o600)
    cmd = owner_intents.recognize("以后不要再登录 gov.cn.example.com")
    owner_controls.dispatch(cmd, send=None, plain=lambda text: None, card=None, cases=None, pending=None)
    tap(data)
    check("Revocation and spent reference", not grants.granted(UNKNOWN))
    grants.revoke("example.gov.cn")
    check("Owner can opt out for one official host", not grants.permitted("https://example.gov.cn")
          and grants.permitted("https://other.gov.cn"))


def browser_path():
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    return next((str(p) for p in (home / ".cache/ms-playwright").glob("chromium_headless_shell-*/*/*shell")
                 if p.is_file() and os.access(p, os.X_OK)), sm.resolve_chromium_bin())


class Fixture:
    def __init__(self, root, mode):
        self.mode = mode
        self.events = []
        self.notes = []
        self.manager = sm.SessionManager(root / mode)

    def route(self, route):
        url = route.request.url
        html = FORM.replace("SCENARIO", self.mode)
        if "ready=yes" in route.request.all_headers().get("cookie", ""):
            html = "退出登录"
        elif url == OFFICIAL + "/":
            html = '<a href="/login" target="_blank">登录</a>'
        elif url == OFFICIAL + "/login":
            if self.mode == "redirect":
                html = f'<script>location.replace("{UNKNOWN}/form")</script>'
            if self.mode == "frame":
                html = '<iframe src="https://auth.gov.cn/form"></iframe>'
        route.fulfill(body=html, content_type="text/html; charset=utf-8")

    def poll(self, channel, **kw):
        assert kw["extract"] == sms_relay.unique_login_code and any("行政复议" in w for w in kw["keywords"])
        if self.mode == "manual":
            raise sms_relay.SmsRelayError()
        return sms_relay.unique_login_code(
            [{"timestampMs": kw["since_ms"] + 1, "content": "【全国行政复议服务平台】登录验证码" + "6"*6}],
            keywords=kw["keywords"], since_ms=kw["since_ms"])

    def notice(self, text):
        self.notes.append(text)
        if self.mode != "manual":
            return
        store = portal.ac.AuthChallengeStore()
        assert telegram_inbox.relay({"text": "6"*6}, store, bridge.extract_user_auth_code, self.notes.append)
        assert "6"*6 not in store.active_file.read_text()

    def card(self, token, chat, text, **kw):
        self.notes.append(text)
        assert "phone" not in self.events and UNKNOWN[8:] in text
        tap(kw["reply_markup"]["inline_keyboard"][0][int(self.mode == "decline")]["callback_data"])

    def browser(self, stack):
        from playwright.sync_api import BrowserType
        launch = BrowserType.launch_persistent_context
        def routed(browser, **kwargs):
            kwargs["args"] = [*kwargs.get("args", []), "--host-resolver-rules=MAP * ~NOTFOUND"]
            context = launch(browser, **kwargs, service_workers="block")
            context.route("**/*", self.route)
            context.on("console", lambda m: self.events.append(m.text))
            return context
        stack.enter_context(patch.object(BrowserType, "launch_persistent_context", routed))

    def login(self, url=OFFICIAL, channel="sample"):
        env = {"PETITION_USER": "1"+"3"*10, "PUSHPLUS_RELAY_INBOX_URL": "https://relay.invalid",
               "PUSHPLUS_RELAY_INBOX_TOKEN": "test", "SLIDER_AUTO_SOLVE": "1", "CAPTCHA_AUTO_SOLVE": "1"}
        with ExitStack() as stack:
            self.browser(stack)
            stack.enter_context(patch.object(sm, "resolve_chromium_bin", return_value=browser_path()))
            stack.enter_context(patch.object(grants, "tg_send_text", self.card))
            stack.enter_context(patch.object(sms_relay, "poll_sms_otp", self.poll))
            stack.enter_context(patch.object(login_sms, "WAIT_SECONDS", 0))
            return portal.smart_login_url(channel, url, env=env, timeout=4, allow_web_takeover=False,
                                          notify_text_fn=self.notice, session_mgr=self.manager)


class Scripted(Fixture):
    """Run the same login decisions on hosts that cannot launch a browser."""
    ready = False

    def browser(self, stack):
        self.drag = self.mode == "before"
        self.passed = False
        self.tip = ""
        self.page = MagicMock(frames=[])
        self.page.page = self.page
        self.page.evaluate_handle.side_effect = self.watch
        self.page.title.return_value = "全国行政复议服务平台"
        self.page.goto.side_effect = self.navigate
        self.page.inner_text.side_effect = lambda *a, **kw: "退出登录" if self.ready else self.tip
        self.page.locator.side_effect = self.locator
        self.page.mouse.up.side_effect = self.dragged
        browser = MagicMock()
        browser.chromium.launch_persistent_context.return_value.pages = [self.page]
        api = SimpleNamespace(sync_playwright=lambda: nullcontext(browser))
        stack.enter_context(patch.dict(sys.modules, {"playwright.sync_api": api}))
        stack.enter_context(patch.object(portal.aph, "inspect_login_page_with_ai",
                                         return_value={"selectors": {"sms_tab": "#tab"}}))
        stack.enter_context(patch.object(sm, "capture_qr_code", return_value=None))

    def watch(self, *args):
        before = self.tip
        rules = "请勿频繁重复提交同一诉求。忘记密码，未注册，验证码错误"
        result = MagicMock()
        result.evaluate.side_effect = lambda script: [rules, before if "before" in script else self.tip]
        return result

    def navigate(self, url, **kwargs):
        self.page.url = {"redirect": UNKNOWN, "frame": "https://auth.gov.cn"}.get(self.mode, url) + "/login"

    def dragged(self):
        moves = self.page.mouse.move.call_args_list
        start, end = moves[0].args[0], moves[-1].args[0]
        self.events.append("pressed")
        if 10 < start < 64 and end - start >= 330:
            self.events.append("dragged")
            self.passed = True

    def click(self, name):
        if name == "获取验证码":
            self.events.append("send")
            self.drag |= self.mode == "after"
            self.tip = {"frequent": "请求过于频繁", "unregistered": "该手机号尚未注册"}.get(self.mode, "")
        elif name == "登录":
            self.events.append("submit")
            if self.mode == "wrong":
                self.tip = "验证码错误"
            else:
                self.ready = (not self.drag or self.passed) and "code" in self.events

    def locator(self, selector):
        controls = {"#tab": "短信登录", "#phone:": "phone", "#codeBtn:": "获取验证码", "#code:": "code",
                    "input[type=submit]": "登录"}
        if self.drag:
            controls.update({".drag-verify:": "track", ".drag-inner:": "handle"})
        name = next((v for k, v in controls.items() if selector.startswith(k)), "")
        loc = MagicMock()
        loc.first = loc
        loc.count.return_value = int(bool(name))
        loc.evaluate_all.return_value = [[1, 0, 0]] if name else []
        if name in ("短信登录", "获取验证码", "登录", "track"):
            # Navigation, a distant match, a preceding sibling and two following siblings.
            loc.first = MagicMock()
            loc.first.element_handle.return_value.evaluate.return_value = name
            loc.first.click.side_effect = lambda **kw: self.events.append("header")
            loc.first.element_handle.return_value.click.side_effect = loc.first.click.side_effect
            loc.count.return_value = 5
            loc.evaluate_all.return_value = [[3, 0, 1], [1, 1, 2], [1, 0, 3], [1, 0, 4]]
            loc.nth.side_effect = lambda i: loc if i == 3 else loc.first
        loc.locator.side_effect = self.locator
        loc.bounding_box.return_value = dict(x=10, y=0, height=44, width=342)
        if name == "handle":
            loc.bounding_box.return_value = dict(x=11 if self.passed else -332.4, y=1, height=42, width=340)
        loc.element_handle.return_value = loc
        loc.evaluate_handle.return_value.as_element.return_value = None  # no notice
        loc.evaluate.return_value = (self.passed, "") if name == "track" else name
        loc.owner_frame.return_value = self.page
        loc.click.side_effect = lambda **kw: self.click(name)
        def fill(value, **kw):
            if name == "phone":
                self.tip = ""
            self.events.append(name)
        loc.fill.side_effect = fill
        return loc


def blocked_origins(root, check, fixture):
    rejected = fixture(root / fixture.__name__, "decline")
    result = rejected.login(UNKNOWN)
    check(fixture.__name__ + " look-alike refused before navigation", not result["ok"]
          and not rejected.events and len(rejected.notes) == 1 and not grants.granted(UNKNOWN))
    check(fixture.__name__ + " HTTP blocked", not rejected.login("http://gov.cn")["ok"]
          and not rejected.events and len(rejected.notes) == 1)


def exercise(root, check, fixture):
    blocked_origins(root, check, fixture)
    for mode in ("before", "after", "frame", "manual", "unregistered", "wrong", "frequent", "redirect"):
        fake = fixture(root / fixture.__name__, mode)
        result = fake.login()
        count = 2 if mode in {"wrong", "frequent"} else 1
        ok = mode not in {"wrong", "frequent", "unregistered"}
        notes = int(mode in {"manual", "redirect"} or not ok)
        check(fixture.__name__ + " " + mode, result["ok"] == ok and len(fake.notes) == notes
              and fake.events.count("send") == count and "account" not in fake.events and "header" not in fake.events
              and (mode != "unregistered" or "注册" in fake.notes[0]), str((fake.events, result.get("method"))))
        if mode in {"before", "after"}:
            check(fixture.__name__ + " visible knob and visible submit only",
                  fake.events.count("pressed") == fake.events.count("dragged") == fake.events.count("submit") == 1)
        if mode == "before":
            second = fake.login(channel="court_online")
            check("Same profile on next visit", second.get("method") == "persistent_profile"
                  and second["channel"] == login_sites.profile(OFFICIAL) == result.get("channel")
                  and fake.events.count("send") == 1)


def routing(root, check):
    argv = ["web-login", "--url", OFFICIAL, "--channel", "custom"]
    with patch.dict(os.environ, ADVISOR_AUTONOMOUS_MODE="1", PETITION_PWD="fixture"):
        with patch.object(agent_launcher, "enabled", return_value=False):
            direct = agent_launcher.build_launch(["test"], root, background=True)
        sandbox = agent_launcher.sandbox_env(root)
        with patch.object(broker_client.socket, "socket") as raw:
            conn = raw.return_value.__enter__.return_value
            conn.makefile.return_value.__enter__.return_value.readline.return_value = b'{}\n'
            broker_client.request("offline", "advisor_ops", argv)
            sent = json.loads(conn.sendall.call_args.args[0])
        op = broker_policy.operation(sent["tool"], sent["argv"])
        reply = broker_jobs.finish(op, broker_jobs.result(2, "private"), root)
        check("Background flags through host and broker, no secrets returned",
              direct["env"]["ADVISOR_AUTONOMOUS_MODE"] == "1" and "PETITION_PWD" not in sandbox
              and "--background" in op.argv() and "wait" in reply["stdout"] and "private" not in reply["stdout"])
    try:
        broker_policy.operation("advisor_ops", argv + ["--grant"])
        refused = False
    except broker_policy.Refused:
        refused = True
    check("No grant switch in broker", refused)
    channel = login_sites.profile(OFFICIAL)
    check("Web agent, prefill and prepare share origin key", channel == sm.web_profile(OFFICIAL + "/form")
          == advisor_ops.web_profile(OFFICIAL + ":443/start") and channel.startswith("site_")
          and channel != login_sites.profile("https://www.gov.cn") and channel not in login_sites._config()["credential_sites"])
    name = bridge._login_channel_label("web:custom|" + OFFICIAL)
    check("Plain progress names the site", name == "全国行政复议服务平台" and "custom" not in name)
    button = MagicMock()
    button.element_handle.return_value.evaluate.return_value = "确认提交"
    try:
        login_forms.control(button)
        blocked = False
    except ValueError:
        blocked = True
    check("Authentication cannot click a submission selector", blocked and not button.click.called)


def fallback(check):
    form = MagicMock()
    form.site.interactive = True
    calls = []
    for name in ("password", "sms", "qr"):
        getattr(form, name).side_effect = lambda name=name: calls.append(name) or ""
    check("All methods before handoff", not portal._run_forms(form) and calls == ["password", "sms", "qr"])
    with patch.object(login_sms.time, "monotonic", side_effect=[0, 10, 10, 40, 40, 41]), patch.object(login_sms.time, "sleep"):
        notes = []
        code = login_sms.wait(lambda: "reply" if notes else None, 1, (), {}, "测试平台", notes.append, 90)
        check("Wait about 40 seconds before asking once", code == "reply" and len(notes) == 1 and "测试平台" in notes[0])
    with patch.object(sms_relay, "poll_sms_otp") as inbox:
        env = {"PUSHPLUS_RELAY_INBOX_URL": "https://relay.invalid", "PUSHPLUS_RELAY_INBOX_TOKEN": "test"}
        code = login_sms.wait(lambda: "early", 0, ("示例局",), env, "示例局", notes.append, 60)
        check("An early owner reply wins before inbox polling", code == "early" and not inbox.called)
    terms = login_sms.keywords(OFFICIAL, "示例平台", "主办单位：示例事务局")
    check("Operator, title, known site and government terms", all(
        word in terms for word in ("示例事务局", "示例平台", "司法部", "政务短信")))
    with patch.object(grants, "tg_send_text") as ask:
        site = login_sites.LoginSite("womail", OFFICIAL, ([], [], []),
                                     {"WOMAIL_USER": "sample", "WOMAIL_PWD": "test", "PETITION_USER": "1"+"3"*10},
                                     None, interactive=True)
        check("Official SMS does not transfer a saved password", site.values[:2] == ("", "")
              and bool(site.values[2]) and not ask.called)


def plain_checks(check):
    for mode in ("reset", "gone", "end", "passed", "text", "stale", "fill"):
        page = MagicMock()
        page.page = page
        track = page.locator.return_value.first
        track.count.side_effect = [1, int(mode != "gone")]
        handle = MagicMock()
        images = MagicMock()
        images.count.return_value = 0
        track.locator.side_effect = lambda selector: handle if "drag-inner" in selector else images
        handle.first = handle
        handle.count.return_value = 1
        before = "滑动后验证通过" if mode == "stale" else ""
        track.evaluate.side_effect = [(mode == "passed", before), (False, "验证成功" if mode == "text" else before)]
        track.bounding_box.return_value = dict(x=10, y=0, width=342, height=44)
        width = 340 if mode == "fill" else 32
        handle.bounding_box.side_effect = lambda: dict(
            x=352-width if page.mouse.up.called and mode in ("end", "fill") else 10,
            y=0, width=width, height=42)
        status = login_forms.slider_solver.plain_slider(page)["status"]
        check("Plain slider " + mode, (status == "solved") == (mode in ("gone", "end", "passed", "text"))
              and page.mouse.down.call_count == int(mode != "passed"))
    for selector, text in ((portal.aph.LOGIN_BUTTON, "\n   登录\n   "),
                           (portal.aph.LOGIN_BUTTON, " 立 即 登\t录 "),
                           (portal.aph.SMS_BUTTON, "\n 发 送 短 信 验证 码\n")):
        pattern = selector.split("'")[1].replace("\\\\", "\\")
        check("Complete whitespace-tolerant visible button", selector.endswith(":visible")
              and re.fullmatch(pattern, text) and not re.fullmatch(pattern, "退出登录"))


def password_checks(check):
    for message, attempts in (("密码错误", 1), ("账号不存在", 1), ("请求过于频繁", 1), ("图形验证码错误", 3)):
        page = MagicMock(url=OFFICIAL)
        page.inner_text.return_value = message
        page.locator.return_value.evaluate_all.return_value = [[1, 0, 0]]
        site = MagicMock(interactive=True, channel="sample", timeout=5)
        site.credentials.return_value = ("user", "test", "")
        site.check_page.return_value = OFFICIAL
        calls = []
        def graphic(*args, **kw):
            calls.append(kw["attempt"])
            return "test"
        form = login_forms.Form(site, None, page, page, {}, {}, MagicMock(), None, graphic, lambda *a: False)
        def submit(btn):
            calls.append("submit")
            form.feedback.inspect([], [message])
        form.click = submit
        def sms():
            calls.append("sms")
            form.feedback.reset()
            return form.problem() or "ok"
        form.sms = sms
        image = MagicMock()
        image.element_handle.return_value = image
        image.evaluate.return_value = dict(active=True, signals="", text="", targets=[], near="")
        image.click.side_effect = lambda **kw: calls.append("refresh")
        with patch.object(portal.aph, "find_nearby_captcha_image", return_value=image):
            try:
                method = portal._run_forms(form)
            except portal.ac.AuthChallengeError:
                method = "stop"
        if message == "密码错误":
            check("Clear rejection stops login", method == "stop" and calls == [1, "submit"] and not form.send.called)
            continue
        expected = [1, "submit"] + (["refresh", 2, "submit", "refresh", 3, "submit"] if attempts == 3 else []) + ["sms"]
        check("Silent password fallback " + message, method == "sms" and not form.send.called and calls == expected)
    for problem in ("wrong", "frequent"):
        form = MagicMock()
        form.site.interactive = True
        form.password.return_value = ""
        form.sms.return_value = problem
        form.qr.return_value = "ok"
        check("QR after SMS " + problem, portal._run_forms(form) == "qr" and not form.send.called)


def late_permission(root, check):
    url = OFFICIAL + "/start"
    spec = "web:sample|" + url
    answers, commands = [], []
    def answer(cb_id, text):
        answers.append(text)
    def execute(cmd, cwd):
        assert len(answers) == 1 and grants.granted(UNKNOWN)
        commands.append(cmd)
        assert bridge.mark_post_login_ready("sample", url=url)
    with patch.dict(os.environ, POST_LOGIN_RESUME_FILE=str(root / "late.json"), FOLLOWUP_LOGIN_REF=""), \
         patch.object(grants, "tg_send_text") as send, patch.object(grants.time, "time", return_value=10000) as now:
        bridge.save_post_login_resume(spec, "请继续原来的事")
        site = login_sites.LoginSite("sample", url, ([], [], []), {}, None, interactive=True, timeout=0)
        def question():
            assert not site.authorize(UNKNOWN)
            return send.call_args.kwargs["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        markup = advisor_ops.chat_login.retry(spec, "", "示例平台")
        check("Web retry never embeds a short URL in callback data", url not in str(markup))
        data = question()
        now.return_value += 86399
        bridge.consume_ready_post_login_resume()
        tap(data, answer=answer, execute=execute)
        record = bridge.consume_ready_post_login_resume() or {}
        check("Late redirect tap resumes original request after 23h59m", len(commands) == 1
              and "web-login" in commands[0] and url in commands[0] and "sample" in commands[0]
              and record.get("user_prompt") == "请继续原来的事" and UNKNOWN[8:] not in data and url not in data)
        grants.revoke(UNKNOWN[8:])
        tap(data, answer=answer, execute=execute)
        outdated = question()
        now.return_value += 86400
        tap(outdated, answer=answer, execute=execute)
        check("Expired and spent buttons answer once each without relaunch", len(answers) == 3
              and all("失效" in a and len(a) < 20 for a in answers[1:])
              and not grants.granted(UNKNOWN) and len(commands) == 1)


def slow_sms(check):
    env = {"PUSHPLUS_RELAY_INBOX_URL": "https://relay.invalid", "PUSHPLUS_RELAY_INBOX_TOKEN": "test"}
    poll = sms_relay.poll_sms_otp
    notes = []
    with patch.object(login_sms.time, "monotonic", return_value=0) as clock:
        def sleep(seconds):
            clock.return_value += seconds
        def inbox(req, **kw):
            data = [{"timestampMs": 2, "content": "示例局验证码" + "6"*6}] if clock() >= 46 else []
            return io.BytesIO(json.dumps(data).encode())
        def read(*args, **kw):
            return poll(*args, clock=clock, sleep_fn=sleep, opener=inbox, **kw)
        with patch.object(sms_relay, "poll_sms_otp", read), patch.object(login_sms.time, "sleep", sleep):
            code = login_sms.wait(lambda: None, 1, ("示例局",), env, "测试平台", lambda text: notes.append(clock()), 60)
        check("Inbox still read after asking once", code == "6"*6 and notes == [40] and clock() == 46)


def guidance(check):
    advisor = Path(__file__).resolve().parents[1] / "advisor"
    rules = (advisor / "AGENTS.md").read_text()
    check("Owner login order and SMS handling fit the advisor budget",
          "受保护账密、短信验证码、扫码，最后" in rules and "默认通过 Telegram 人工回码" in rules and len(rules.encode()) + (advisor / "TOOLS.md").stat().st_size <= 14500)


def run(root, check):
    import login_loop_checks
    login_loop_checks.run(root, check, browser_path())
    guidance(check)
    check("Host and protocol", all(grants.official(grants.origin(u)) for u in (OFFICIAL, "https://court.gov.cn:443"))
          and not any(grants.official(grants.origin(u)) for u in (UNKNOWN, "https://u@gov.cn", "http://gov.cn",
                                                                  "https://gov.cn:444", "https://evilgov.cn")))
    messages = [{"timestampMs": 10, "content": "示例事务局验证码" + str(n)*6} for n in (1, 2)]
    options = dict(keywords=("示例事务局",), since_ms=9)
    extract = sms_relay.unique_login_code
    check("Only one fresh site code", not extract(messages, **options)
          and not extract(messages[:1], keywords=("其他平台",), since_ms=9)
          and not extract(messages[:1], keywords=options["keywords"], since_ms=10)
          and not extract([{"content": messages[0]["content"]}], **options))
    with patch.dict(os.environ, TELEGRAM_CHAT_ID="42", TELEGRAM_BOT_TOKEN="test", AUTH_CHALLENGE_DIR=str(Path.home() / "sms")):
        permissions(check)
        late_permission(root, check)
        password_checks(check)
        plain_checks(check)
        slow_sms(check)
        quiet_code_checks.run(check)
        routing(root, check)
        fallback(check)
        with patch.object(grants, "request") as ask:
            check("Background stays quiet and HTTP never opens", not portal.smart_login_url(
                "sample", UNKNOWN, env={"ADVISOR_AUTONOMOUS_MODE": "1"})["ok"]
                and not portal.smart_login_url("womail", "http://gov.cn")["ok"] and not ask.called)
        exercise(root, check, Scripted)
        grants.revoke(UNKNOWN[8:])
        if find_spec("playwright") and browser_path():
            try:
                exercise(root, check, Fixture)
            except Exception as exc:
                if "shutdown: Operation not permitted" not in str(exc) and "error while loading shared libraries" not in str(exc):
                    raise
                print("SKIP Chromium failed to start due to host sandbox or missing system libraries")
        else:
            print("SKIP Chromium fixture requires Playwright and a local browser")
