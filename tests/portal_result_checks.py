import isolated_home  # noqa: F401
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import captcha_solver as cs
import login_forms
import login_loop
import portal_login
import portal_takeover
from login_loop_pages import Scripted, plan, make_form, URL, HOME


def specifications(check):
    field = MagicMock()
    def spec(hint="", near="", maximum=-1):
        field.evaluate.return_value = dict(own=hint, near=near, max=maximum)
        return login_forms.picture_spec(field, "test")
    for clue in ("算式", "计算", "结果", "等于", "加减"):
        check("Nearby arithmetic " + clue, spec("图形验证", clue, 4).kind == "arithmetic")
    code = spec("请输入图中算式的计算结果")
    check("Signed arithmetic counts digits", all(cs.normalize_captcha(x, code) == y for x, y in
          [("2-2", "0"), ("1-101", "-100"), ("CAPTCHA=-7", "-7"), ("1000", None), ("123", "123")]))
    check("Five characters and range", spec("五位字母数字").min_length == 5 and
          spec(maximum=5).max_length == 5 and spec("4至6位").max_length == 6)
    auto = spec("验证码")
    check("Image decides when hint is ambiguous", auto.kind == "auto" and "SUM" in cs._build_prompt("x", auto)
          and cs.normalize_captcha("CAPTCHA=SUM:-3", auto) == "-3"
          and cs.normalize_captcha("2+3=?", auto) == "5" and cs.normalize_captcha("A3B45C", auto) == "A3B45C"
          and cs.normalize_captcha("3", auto) is None)


def arithmetic(root, check):
    case = Scripted("picture")
    form = case.form
    form.graphic, form.mgr = portal_login._solve_graphic, MagicMock()
    form.mgr.artifact_path.return_value = root / "test.png"
    image = MagicMock()
    image.element_handle.return_value = image
    image.evaluate.return_value = dict(active=True, signals="", text="", targets=[], near="")
    pixels = [b"2+3"]
    image.screenshot.side_effect = lambda **kw: pixels[0]
    image.click.side_effect = lambda **kw: pixels.__setitem__(0, b"1-3")
    old = case.meta
    def meta(i, key):
        result = old(i, key)
        if key == "picture_code":
            result.update(own="请输入图中算式的计算结果", placeholder="请输入图中算式的计算结果")
        return result
    case.meta = meta
    case.fill = lambda key, value: case.entered.update({key: value})
    def click(key):
        case.events.append(case.entered["picture_code"])
        if len(case.events) == 2:
            case.stage = 1
    case.click = click
    case.body = lambda: ("用户登录" if not case.stage else "退出") + ("\n计算结果错误" if case.events else "")
    case.page.inner_text.side_effect = lambda *a, **kw: case.body()
    def solve(path, spec, **kw):
        return cs.CaptchaResult(cs.normalize_captcha("6" if not case.events else pixels[0].decode(), spec), "test", spec)
    pair = [plan("fill", 2, "picture_code"), plan("click", 3)]
    with patch.object(portal_login.aph, "find_nearby_captcha_image", return_value=image), \
         patch.object(cs.CaptchaPolicy, "load", return_value=cs.CaptchaPolicy(enabled=True)), \
         patch.object(cs, "solve_captcha", side_effect=solve), \
         patch.object(login_loop.vision, "fingerprint", return_value="masked"):
        result = case.run([plan("fill", 0, "account"), plan("fill", 1, "password"), *pair, *pair])
        check("Wrong arithmetic followed by fresh image, unchanged toast and identical masked form",
              result == "password" and case.events == ["6", "-2"] and image.click.call_count == 1
              and form.site.budget.passwords == 2 and not case.loop.problem)
        pixels[0] = b"4-4"
        check("Automatic refresh avoids redundant click", form.picture(case.node(2, "picture_code"), "password") == "0"
              and image.click.call_count == 1)


def evidence(check):
    case = Scripted("home")
    page, form = case.page, case.form
    page.context.cookies.return_value = []
    page.locator.return_value.first.count.return_value = 0
    page.inner_text.side_effect = None
    page.inner_text.return_value = "工作台"
    proof = portal_takeover.Submission(page, "password")
    page.url = HOME
    check("Changed route alone cannot certify login", not proof.proven(form))
    page.context.cookies.return_value = [dict(name="session", value="sample")]
    check("Changed session and route", proof.proven(form))
    page.url = URL
    check("New cookie alone cannot certify login", not proof.proven(form))
    page.url = HOME
    page.inner_text.return_value = "登录 工作台"
    check("Sign-in entry outweighs session change", not proof.proven(form))
    page.inner_text.return_value = "工作台"
    proof = portal_takeover.Submission(page, "password")
    avatar = page.locator.return_value.first
    avatar.count.return_value = 1
    avatar.hover.side_effect = lambda **kw: setattr(page.inner_text, "return_value", "工作台 退出")
    check("Hover once reveals sign out", proof.proven(form) and proof.proven(form) and avatar.hover.call_count == 1)
    page.inner_text.return_value = "工作台"
    form.site.adapter = MagicMock()
    form.site.adapter._is_logged_in_page.return_value = True
    check("Native page proof", proof.proven(form) and form.site.adapter._is_logged_in_page.called)
    case = Scripted("home")
    case.form.before_submission("password")
    case.form.site.submitted_password()
    case.loop.method = "password"
    check("One correction after done, no switch to SMS",
          not case.run([plan("done")]*6) and len(case.prompts) == 2 and case.loop.method == "password"
          and "尚未核实" in case.prompts[-1])


def run(root, check):
    specifications(check)
    with patch.dict(os.environ, LEGAL_LEARNED_SELECTORS_PATH=str(root / "math")):
        arithmetic(root, check)
    with patch.dict(os.environ, LEGAL_LEARNED_SELECTORS_PATH=str(root / "proof")):
        evidence(check)


def browser_checks(browser, root, check):
    with browser.new_context(service_workers="block") as ctx:
        ctx.route("**/*", lambda route: route.fulfill(body="<body>登录</body>", content_type="text/html"))
        page = ctx.new_page()
        page.goto(URL)
        page.set_content("""<form>用户登录<input placeholder="账号"><input type=password placeholder="密码">
          <input placeholder="请输入图中算式的计算结果"><canvas id="captcha" width="100" height="40"
          onclick="draw('1-3')"></canvas><button type=button onclick="enter()">登录</button><p id="msg"></p></form>
          <script>function draw(s){const c=captcha.getContext("2d"); c.clearRect(0,0,100,40);
          c.font='24px sans-serif'; c.fillText(s,5,30)} draw('2+3');
          function enter(){if(document.querySelectorAll('input')[2].value!='-2')msg.innerText='计算结果错误';
          else document.body.innerHTML='<span class="avatar" onmouseenter="this.innerText=String.fromCharCode(36864,20986)">用户</span>'}
          </script>""")
        form = make_form(page, "picture", {}, [])
        form.graphic, form.mgr = portal_login._solve_graphic, MagicMock()
        form.mgr.artifact_path.return_value = root / "synthetic.png"
        with patch.object(cs.CaptchaPolicy, "load", return_value=cs.CaptchaPolicy(enabled=True)), \
             patch.object(cs, "solve_captcha", side_effect=[MagicMock(code="6"), MagicMock(code="-2")]):
            check("Browser arithmetic retry and hidden menu", form.password() == "ok"
                  and form.site.budget.passwords == 2 and "退出" in page.inner_text("body"))
        silent_refusals(ctx, root, check)
        incidental_links(ctx, check)


def silent_refusals(ctx, root, check):
    """The portal takes the picture code back without a word. One more try, and never two for an unchanged form."""
    for name, reaction, sent in (("emptied code", "c.value=''", 2), ("new picture", "draw('9-4')", 2),
                                 ("unchanged form", "", 1)):
        page = ctx.new_page()
        page.goto(URL)
        page.set_content("""<form>用户登录<input placeholder="账号"><input type=password placeholder="密码">
          <input id=c placeholder="请输入验证码"><canvas id="captcha" width="100" height="40"
          onclick="draw('1-3')"></canvas><button type=button onclick="enter()">登录</button></form>
          <script>window.sent=0; function draw(s){const g=captcha.getContext("2d"); g.clearRect(0,0,100,40);
          g.font='24px sans-serif'; g.fillText(s,5,30)} draw('2+3');
          function enter(){sent++; if(sent==1){REACTION}
          else document.body.innerHTML='<h1>个人中心</h1><a href="/out">退出登录</a>'}</script>""".replace("REACTION", reaction))
        form = make_form(page, "picture", {}, [])
        form.graphic, form.mgr = portal_login._solve_graphic, MagicMock()
        form.mgr.artifact_path.return_value = root / "synthetic.png"
        with patch.object(cs.CaptchaPolicy, "load", return_value=cs.CaptchaPolicy(enabled=True)), \
             patch.object(cs, "solve_captcha", return_value=MagicMock(code="5")):
            result = form.password()
        check("Silent refusal, " + name, form.site.budget.passwords == sent and (result == "ok") == (sent == 2))
        page.close()


def incidental_links(ctx, check):
    """A finished sign-in is not held back by the usual links of a home page, a real question is."""
    import login_feedback
    page = ctx.new_page()
    page.goto(URL)
    home = "<h1>政务服务</h1><p>欢迎回来</p><a>修改密码</a><footer>隐私政策 用户协议 扫码下载手机版</footer>"
    for name, body, kind in (("home with footer links", home, "home_unclear"),
                             ("home with app advice", home + "<p>" + "办事指南。"*90 + "扫码关注我们</p>", "home_unclear"),
                             ("terms to accept", "<p>请阅读并同意用户服务协议</p><button>同意</button>", "terms"),
                             ("expired password", "<p>密码已过期，请修改密码</p><button>去修改</button>", "change_password"),
                             ("face check", "<p>请完成人脸验证</p>", "face"),
                             ("identity", "<h2>请选择登录身份</h2><a>个人用户</a><a>法人用户</a>", "identity_choice")):
        page.set_content(body)
        check("Page after sign-in, " + name, login_feedback.snapshot(SimpleNamespace(frame=page)) == kind)
    page.close()
    case = Scripted("home")
    case.page.inner_text.side_effect = lambda *a, **k: "欢迎回来 隐私政策"
    check("Footer link does not hide the proof", login_feedback.snapshot(case.form) not in login_feedback.CHALLENGE_KINDS)
