"""Checks for sign-in entries inside embedded pages and hand-overs between official hosts."""
import isolated_home  # noqa: F401
from unittest.mock import MagicMock, patch

import ai_page_helper as aph
import login_controls
import login_loop
import login_observation as vision
import login_sites
from login_loop_pages import Scripted, URL, answers, make_form, plan
import portal_login

PORTAL = "https://portal.gov.cn"


def accounts(check):
    host = "https://tyrz.gd.gov.cn"
    env = dict(GD_SSO_USER="sample", GD_SSO_PWD="test")
    site = login_sites.LoginSite("custom", PORTAL, ([], [], []), env, None)
    before = site.values[:2]
    check("A portal adopts the account saved for its sign-in host only there",
          before == ("", "") and site.credentials(host)[:2] == ("sample", "test")
          and site.credentials(PORTAL)[:2] == ("", ""))


def sections(check):
    def refused(label, filled=(), **extra):
        meta = dict(active=True, signals=label, text=label, near="", targets=[], **extra)
        try:
            login_controls.guard(meta, PORTAL, filled)
            return False
        except login_controls.Unsafe:
            return True
    check("Opening a section is allowed until something is filled",
          not refused("我要投诉") and not refused("网上立案") and refused("我要投诉", {"phone"})
          and refused("我要投诉", submit=True) and refused("提交投诉") and refused("注册") and refused("缴费"))


def sessions(check):
    site = login_sites.profile
    check("A built-in channel keeps one session under every name",
          site("https://zxfw.court.gov.cn/zxfw/", "custom") == site("https://zxfw.court.gov.cn", "court_online")
          == "court_online" and site("https://wsxf.gjxfj.gov.cn", "petition") == "petition_national"
          and site("https://pay.court.gov.cn", "court_online") == "court_online")
    check("Every other site has its own session whatever the name",
          site(PORTAL, "court_online") == site(PORTAL) != site("https://other.gov.cn")
          and site(PORTAL).startswith("site_"))


def modes(check):
    form = MagicMock()
    form.password.return_value = form.sms.return_value = form.qr.return_value = ""
    portal_login._run_forms(form, mode="qr")
    check("An explicit login mode uses no other method",
          form.qr.called and not form.password.called and not form.sms.called)
    page = MagicMock(url=PORTAL)
    ctx = MagicMock(pages=[page])
    site = MagicMock(mode="takeover", channel="demo", phone_view=True)
    with patch.object(portal_login, "_run_generic_takeover", return_value="phone") as manual, \
         patch.object(portal_login, "_run_forms") as forms, patch.object(portal_login, "load_requested"), \
         patch.object(portal_login.login_forms, "Form"), patch.object(portal_login, "_save_generic_auth_ok"), \
         patch.object(portal_login, "_inspect", return_value=(page, page, {})):
        portal_login._try_login(ctx, site, MagicMock(), PORTAL, {}, None, None)
    check("Manual mode opens the page at once", manual.called and not forms.called)


def redirects(root, check):
    case = Scripted("unusual")
    moved = []

    def steps():
        yield from list(answers("unusual"))[:1]
        moved.append(1)
        raise login_loop.UntrustedRedirect("https://sso.gov.cn")
    with patch.object(vision, "decide", side_effect=steps()), \
         patch.dict("os.environ", LEGAL_LEARNED_SELECTORS_PATH=str(root / "moved")):
        result = case.loop.run()
    check("A redirect between official hosts is looked at again", moved and result == "")


def browser_checks(browser, check):
    page = browser.new_page()
    pages = {URL: '<iframe src="/user" width="600" height="60"></iframe>',
             URL.replace("/login", "/user"): '<a href="/form" target="_top">登录</a>'}
    page.route("**/*", lambda r: r.fulfill(body=pages.get(r.request.url, "用户登录<input type=password>"),
                                           content_type="text/html;charset=utf-8"))
    page.goto(URL)
    form = make_form(page, "account", {}, [])
    try:
        vision.pin_point(form, plan("click_at", x=40, y=40), {})
        entered = False
    except login_controls.Unsafe:
        entered = form.current_frame().url.endswith("/user")
    form.frame = form.current_frame()
    targets = vision.view(form)[1]
    check("Embedded login entry is listed after entering it", entered
          and [m["text"] for _, m in targets.values()] == ["登录"])
    targets[0][0].click()
    page.wait_for_url("**/form")
    check("Leaving the embedded page returns to the main one", form.current_frame() == page)
    page.set_content('<div><input placeholder="图片验证码"><span style="display:inline-block;width:80px;height:30px;'
                     'background-image:url(data:image/gif;base64,R0lGODlhAQABAAAAACw=)"></span></div>')
    image = aph.find_nearby_captcha_image(page, input_locator=page.locator("input"), trigger_focus=False)
    check("Picture code drawn as a background", image is not None)
    page.set_content('<div style="height:2000px"></div><button>登录</button>')
    check("A control below the fold is inspected in view",
          login_controls.probe(page.locator("button").element_handle())["active"])
    page.close()


def run(root, check):
    accounts(check)
    sections(check)
    sessions(check)
    modes(check)
    redirects(root, check)
