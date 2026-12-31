"""A portal home that keeps login links and a search box after signing in."""
import os
from unittest.mock import patch

import login_loop
import portal_login
import portal_takeover
import sms_relay
from login_loop_pages import HOME, URL, make_form, plan

LOGIN = """<title>示例平台</title><form onsubmit="return false"><input placeholder="账号">
  <input type="password" placeholder="密码"><button type="submit" onclick="go()">登录</button></form>
  <script>function go(){document.cookie='sid=good; path=/'; location.href='/home'}</script>"""
NEWS = "<p>" + "办事指南与通知公告。" * 30 + "</p>"
SERVICES = "<ul><li><a href='#a'>企业服务</a> <a href='#b'>短信登录</a></li><li><a href='#c'>扫码登录</a></li></ul>"
SEARCH = "<input placeholder='搜索事项或账号服务'>"


def home(kind, cookie):
    signed = "sid=good" in cookie
    entry = "<header><a href='/login'>登录</a></header>"
    if signed and kind == "late":
        entry = "<header id=h></header><script>setTimeout(()=>h.innerHTML='<a>登录</a>',900)</script>"
    elif signed and kind != "ignored":
        entry = "<header><a href='#me'>示*户</a></header>"
    body = "" if signed and kind == "broken" else SERVICES + NEWS
    if signed and kind == "code":
        body += "<iframe srcdoc=\"<input placeholder='请输入短信验证码'>\"></iframe>"
    return "<title>示例平台</title>" + entry + SEARCH + body


def serve(ctx, kind):
    def reply(route):
        path = route.request.url.split("fixture.gov.cn", 1)[-1]
        cookie = route.request.all_headers().get("cookie", "")
        body = LOGIN if path == "/login" else home(kind, cookie)
        route.fulfill(body=body, content_type="text/html;charset=utf-8")
    ctx.route("**/*", reply)
    return ctx


def visitors(browser, kind):
    """The visitor's window is a new context, so it needs the same invented site."""
    create = browser.new_context
    return patch.object(browser, "new_context", side_effect=lambda **kw: serve(create(**kw), kind))


def sign_in(page):
    form = make_form(page, "method", {}, [])
    form.site.requested_url = HOME
    with patch.object(sms_relay, "is_sms_relay_configured", return_value=False), \
            patch.object(login_loop.vision, "decide", side_effect=[plan("done")] * 4):
        return portal_login._run_forms(form)


def browser_checks(browser, root, check):
    with patch.dict(os.environ, LEGAL_LEARNED_SELECTORS_PATH=str(root / "signed-home")), \
            visitors(browser, "portal"), browser.new_context(service_workers="block") as ctx:
        page = ctx.new_page()
        page.goto(URL)
        check("Home with remaining login links counts as signed in", sign_in(page) not in ("", "stop"))
        page.goto(HOME)
        check("The next visit needs no new login, a first visit proves nothing",
              portal_takeover._is_generic_logged_in(page, revisited=True)
              and not portal_takeover._is_generic_logged_in(page))
        ctx.clear_cookies()
        page.goto(HOME)
        check("Expired session on the same home is noticed",
              not portal_takeover._is_generic_logged_in(page, revisited=True) and len(ctx.pages) == 1)
    for kind, reason in (("ignored", "entries"), ("late", "entries"), ("broken", "content"),
                         ("code", "fields")):
        with visitors(browser, kind), browser.new_context(service_workers="block") as ctx:
            ctx.add_cookies([dict(name="sid", value="good", url=HOME)])
            page = ctx.new_page()
            page.goto(HOME)
            check("Home without proof of a session stays signed out, " + kind,
                  portal_takeover.confirm_session(page, HOME) == reason)
