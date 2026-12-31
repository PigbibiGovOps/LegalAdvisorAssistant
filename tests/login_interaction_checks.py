import isolated_home  # noqa: F401
import os
from unittest.mock import MagicMock, patch

import login_controls
from login_feedback import Feedback
import login_loop
import login_observation as vision
import login_sms
from login_loop_pages import RULES, SIBLING, Scripted, URL, VALUES, answers, html, make_form, plan
import portal_login


def fields(check):
    def allowed(key, hint="", kind="text", **extra):
        meta = dict(editable=True, type=kind, login=True, near=RULES, wrapper=hint, **extra)
        return login_controls.field_allowed(meta, key)
    check("No placeholders needed for sibling and empty login fields",
          allowed("phone", SIBLING) and allowed("account", SIBLING)
          and all(allowed(key) for key in ("phone", "account", "picture_code", "sms_code")))
    check("Unlabelled field outside login form", not allowed("phone", in_form=False))
    check("Generic code can be either challenge", allowed("picture_code", "验证码") and allowed("sms_code", "验证码"))
    for key, hint in (("phone", "留言"), ("account", "搜索"), ("phone", "联系地址"),
                      ("phone", "验证码"), ("sms_code", "图形验证码"), ("picture_code", "短信验证码"),
                      ("sms_code", "手机号"), ("picture_code", "电子邮箱"), ("account", "请输入密码")):
        check("Conflicting hint " + key + hint, not allowed(key, hint)
              and not allowed(key, placeholder=hint) and not allowed(key, label=hint))
    check("Password and non-password fields never interchangeable",
          not allowed("password", "密码") and allowed("password", "登录密码", "password")
          and all(not allowed(k, "", "password") for k in ("phone", "account", "sms_code", "picture_code")))
    for hint in ("确认密码", "新密码", "再次输入密码", "重复密码", "new-password", "confirm password"):
        check("Refuse second password " + hint, not allowed("password", hint, "password"))


def messages(check):
    old = [RULES, "未注册", "验证码错误", "请求过于频繁"]
    for text, expected in (("请先注册", "register"), ("验证码已失效", "wrong"), ("操作频繁", "frequent")):
        f = Feedback()
        f.inspect(old, old + ["长"*90 + text])
        check("Ignore old and long lines " + expected, not f.problem())
        f.inspect(old, old[:-1] + [text])
        check("Changed line " + expected, f.problem() == expected)
        f.reset()
        dialog = MagicMock(message=text)
        f.capture(dialog)
        check("Ignore unsolicited dialog " + expected, not f.problem() and dialog.dismiss.called)
        f.before(MagicMock(), MagicMock(), MagicMock())
        f.capture(dialog)
        check("New native dialog " + expected, f.problem() == expected)
    case = Scripted("rules")
    check("Rules are never a login result", not case.form.problem() and not case.loop.problem)


def decisions(root, check):
    with patch.dict(os.environ, LEGAL_LEARNED_SELECTORS_PATH=str(root / "rejections")):
        case = Scripted("unusual")
        steps = [dict(action="click", target_id=0), plan("click", 42), plan("fill", 0, "bad"),
                 plan("click_at", x=-1, y=500), *list(answers("unusual"))[1:]]
        check("Three refusals keep only reasons and repeat constraints",
              case.run(steps) == "password" and "已重新观察" in case.prompts[4]
              and "changed" not in case.prompts[4] and "整数编号" in case.prompts[4]
              and "field_key 只能选" in case.prompts[4] and "0 到 1000" in case.prompts[4])
    with patch.dict(os.environ, LEGAL_LEARNED_SELECTORS_PATH=str(root / "hint")):
        case = Scripted("method")
        check("Arbitrary method discarded even from stored steps",
              case.run() == "password" and "unsupported" not in str(case.loop.history)
              and "unsupported" not in (root / "hint").read_text())
    case = Scripted("method")
    case.form.site.interactive = True
    obs, _ = vision.view(case.form)
    obs["elements"] = [dict(obs["elements"][0], text=text) for text in ("获取验证码", "忘记密码")]
    check("SMS controls override a permanent forgot-password hint", "phone" in case.loop.available(obs)[1])
    obs["elements"][1]["text"] = "密码登录"
    check("An actual password tab retains priority", case.loop.available(obs)[0] == "password")
    for n in (-1, 1001, float("nan"), True, None):
        check("Reject invalid point " + str(n), login_loop.rejection(plan("click_at", x=n, y=99), [], {}))
    with patch.dict(os.environ, LEGAL_LEARNED_SELECTORS_PATH=str(root / "feedback")):
        case = Scripted("rules")
        check("Static warning never sent back to planner", case.run() == "sms" and not case.loop.problem
              and "短信登录提示" not in str(case.prompts))
    with patch.dict(os.environ, LEGAL_LEARNED_SELECTORS_PATH=str(root / "denied")):
        case = Scripted("point_register")
        check("Point registration denied by normal guard", not case.run() and not case.events
              and "非登录操作" in case.prompts[-1])


def pictures(root, check):
    for mode in ("owner", "silent", "refreshed"):
        case = Scripted("picture")
        f = case.form
        f.site.interactive = mode != "silent"
        f.graphic = portal_login._solve_graphic
        f.mgr = MagicMock()
        f.mgr.artifact_path.return_value = root / "synthetic.png"
        f.photo = MagicMock()
        image = MagicMock()
        image.element_handle.return_value = image
        image.evaluate.return_value = dict(active=True, signals="", targets=[], near="", text="")
        last = MagicMock(code=VALUES["picture_code"]) if mode == "refreshed" else None
        policy = MagicMock(enabled=True, max_auto_attempts=1)
        with patch.object(portal_login.aph, "find_nearby_captcha_image", return_value=image), \
                patch.object(portal_login.cs.CaptchaPolicy, "load", return_value=policy), \
                patch.object(portal_login.cs, "solve_captcha", side_effect=[None, last]) as solve, \
                patch.object(portal_login.ac, "AuthChallengeStore") as store:
            store.return_value.wait_for_code.return_value = VALUES["picture_code"]
            value = case.loop.value("picture_code", case.node(2, "picture_code"))
            check("Refresh exactly once " + mode, solve.call_count == 2 and image.click.call_count == 1
                  and not case.loop.value("picture_code", case.node(2, "picture_code")))
            check("Photo only after two misses in interactive mode " + mode,
                  f.photo.call_count == store.return_value.wait_for_code.call_count == int(mode == "owner")
                  and value == ("" if mode == "silent" else VALUES["picture_code"]))


def browser_checks(browser, check):
    with browser.new_context(service_workers="block") as ctx:
        ctx.route("**/*", lambda route: route.fulfill(body=html("delegated"), content_type="text/html"))
        page = ctx.new_page()
        page.goto(URL)
        f = make_form(page, "delegated", {}, [])
        obs, _ = vision.view(f)
        check("Only modal leaves above fixed cover", [e["text"] for e in obs["elements"]] == ["体验新版", "下次再说"])
        page.set_content('<div id="host"></div><script>host.attachShadow({mode:"open"}).innerHTML='
                         '"<button><span>进入</span></button><button>注册</button>"</script>')
        obs, targets = vision.view(f)
        check("Open shadow root leaves", [e["text"] for e in obs["elements"]] == ["进入", "注册"])
        for i in (0, 1):
            rect = obs["elements"][i]["rect"]
            w, h = page.evaluate("() => [innerWidth,innerHeight]")
            step = plan("click_at", x=1000*(rect["x"]+rect["w"]/2)/w, y=1000*(rect["y"]+rect["h"]/2)/h)
            vision.pin_point(f, step, targets)
            check("Pin nearest shadow control " + str(i), step["target_id"] == i)
        unnumbered(page, f, check)
        browser_messages(page, f, check)
        browser_picture(page, f, check)
        page.set_default_timeout(3000)
        for buttons, closed in (("<a>OK</a>", True), ("<a>确定</a><a>取消</a>", False), ("<a>OK</a><a>Cancel</a>", False)):
            sent_notice(page, buttons, closed, check)


def sent_notice(page, buttons, closed, check):
    """A site covers its form with "code sent" and counts down beside the code field."""
    page.goto(URL)
    page.set_content('<style>#cover{position:fixed;inset:0;z-index:20;background:#0005}#box{position:fixed;z-index:21;'
                     'left:30vw;top:20vh;width:300px;background:#fff}a,.go{display:block;cursor:pointer}</style>'
                     '<div class="login"><input id="phone" placeholder="请输入手机号"><div><input id="code" placeholder="请输入验证码">'
                     '<span class="go" id="codeBtn">获取验证码</span></div><div class="go" id="enter">登录</div></div>'
                     f'<div id="cover" hidden></div><div id="box" hidden><p>短信验证码发送成功！</p>{buttons}</div>'
                     '<script>const at=id=>document.getElementById(id); let left=60;'
                     'const show=on=>{at("cover").hidden=at("box").hidden=!on}; at("codeBtn").onclick=()=>{show(true);'
                     'setInterval(()=>at("codeBtn").innerText=--left,60)};'
                     'document.querySelectorAll("a").forEach(b=>b.onclick=()=>{document.body.dataset.pressed=b.innerText;show(false)});'
                     'at("enter").onclick=()=>{document.body.dataset.code=at("code").value}</script>')
    form = make_form(page, "sms", {}, [])
    page.locator("#codeBtn").click()
    field = page.locator("#code")
    check("Only a notice without a choice is closed " + buttons, login_sms.close_notice(form, field) is closed
          and (page.locator("body").get_attribute("data-pressed") is not None) is closed)
    if not closed:
        return
    check("A free code field needs no closing", not login_sms.close_notice(form, field))
    loop, handle = login_loop.LoginLoop(form), field.element_handle()
    meta = login_controls.probe(handle)
    page.wait_for_timeout(200)
    changed = login_controls.probe(handle)["wrapper"] != meta["wrapper"]
    form.code = VALUES["sms_code"]
    loop.fill(handle, meta, "sms_code")
    check("A countdown beside the code field does not stop the fill",
          changed and field.input_value() == VALUES["sms_code"])


def unnumbered(page, f, check):
    page.set_content('<style>main div{position:absolute;top:10vh;width:20vw;height:20vh}</style>'
                     '<main><div style="left:10vw">继续</div><div style="left:50vw">注册</div></main>'
                     '<script>document.querySelector("main").addEventListener("click",'
                     'e=>document.body.dataset.chosen=e.target.textContent)</script>')
    loop = login_loop.LoginLoop(f)
    obs, targets = vision.view(f)
    check("Delegated controls without numbers", not targets)
    check("Click plain text at a point", loop.step(plan("click_at", x=200, y=200), obs, targets)
          and page.locator("body").get_attribute("data-chosen") == "继续")
    check("Block adjacent plain registration at a point",
          not loop.step(plan("click_at", x=600, y=200), obs, targets)
          and page.locator("body").get_attribute("data-chosen") == "继续")


def browser_picture(page, f, check):
    page.set_content('<form>登录<input placeholder="图形验证码"><canvas id="captcha" width="95" height="32" '
                     'onclick="this.width += 1"></canvas></form>')
    attempts = []
    def graphic(*args, **kw):
        attempts.append((page.locator("canvas").evaluate("el=>el.width"), kw["allow_human_fallback"]))
        if kw["allow_human_fallback"]:
            kw["notify_photo_fn"]("synthetic", "请查看图片")
            return VALUES["picture_code"]
    f.graphic, f.photo, f.site.interactive = graphic, MagicMock(), True
    field = page.locator("input").element_handle()
    check("Real picture refreshed before interactive handoff",
          f.picture(field, "password") == VALUES["picture_code"] and f.photo.call_count == 1
          and attempts == [(95, False), (96, True)])


def browser_messages(page, f, check):
    page.set_content(f'<form>{RULES}<button type="button">获取验证码</button><p id="tip">准备就绪</p></form>'
                     '<footer id="other"></footer><div class="toast" hidden>请求频繁</div>')
    button = page.locator("button").element_handle()
    actions = [("other.innerText='验证码错误'", ""),
               ("tip.innerText='验证码错误'", "wrong"),
               ("const t=document.querySelector('.toast'); t.hidden=false; setTimeout(()=>t.hidden=true,30)", "frequent"),
               ("alert('手机号未注册')", "register")]
    for code, expected in actions:
        button.evaluate("(b, code)=>b.setAttribute('onclick',code)", code)
        f.feedback.before(page, page, button)
        button.click()
        page.wait_for_timeout(100)
        check("Only new local feedback " + (expected or "ignore"), f.problem() == expected)


def run(root, check):
    fields(check)
    messages(check)
    decisions(root, check)
    pictures(root, check)
