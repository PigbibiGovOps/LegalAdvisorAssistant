"""Manual login handoff and completion detection for adaptive portal sessions."""
from collections import Counter
from contextlib import suppress
import re
from typing import Any
from urllib.parse import urlsplit

from login_permissions import origin

import takeover_jobs as jobs
import takeover_live as live


# Include plain text and icon links. A login link can be a span with a JS listener.
_FIELDS = ("input[type=password]:visible,input[type=tel]:visible,input[autocomplete=one-time-code]:visible,"
           "input[placeholder*='验证码']:visible,input[placeholder*='手机']:visible,"
           "input[placeholder*='账号']:visible,input[autocomplete=username]:visible")
_ENTRIES = r"""() => {
    const labels = [];
    for (const el of document.querySelectorAll("a,button,input[type=submit],input[type=button],[role=button],[onclick],span,li,div,img")) {
        if (!el.getClientRects().length || !el.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})) continue;
        const text = el.matches("input") ? el.value : el.innerText;
        for (const value of [text,el.getAttribute("aria-label"),el.title,el.alt]) {
            const label = (value || "").replace(/\s+/g,"");
            if (label && label.length <= 16 && /登[录陆]|退出|个人中心|sign|log/i.test(label)) labels.push(label);
        }
    }
    return labels;
}"""
_ENTRY = re.compile(r"(?:(?:请先|请|立即|去|快速|个人|用户|统一|账号|密码|短信|手机|验证码|扫码|重新|会员)*登[录陆](?:/注册|注册)?|signin|login)", re.I)
_EXIT = re.compile(r"(?:退出(?:登录)?|安全退出|注销登录|登录成功|logout|signout)[!！。]?", re.I)
_ERROR = re.compile(r"登录失败|登录异常|登录出错|登录超时|登录已失效|账号不存在|用户不存在|请先注册|"
                    r"(?:密码|账号|验证码|短信码).{0,8}(?:错误|不正确|失效|过期|有误|无效)|请求过于频繁|invalid (?:password|code)", re.I)
_BAD_PAGE = re.compile(r"^(?:正在加载|加载中|请稍候|loading)[.。…！!\s]*$|"
                       r"^(?:[45]\d\d\b|error\b|bad gateway|service unavailable|无法访问|页面加载失败|系统异常|网络错误|服务器错误|网页无法打开)", re.I)
_LOGIN_PATH = re.compile(r"(?:^|[/#])(?:login|signin|sign-in)(?:$|[/?#.])", re.I)


def unavailable(text):
    return not text.strip() or bool(_BAD_PAGE.search(text.strip()))


def retry_requested(page, target):
    import private_trace
    private_trace.login("reload", issue="navigation")
    try:
        page.goto(target, wait_until="domcontentloaded", timeout=15000)
        page.wait_for_timeout(750)
    except Exception:
        if not str(page.url).startswith(("chrome-error://", "about:blank")):
            from login_sites import NavigationFailure
            raise NavigationFailure() from None
    return True


def load_requested(page, target):
    try:
        response = page.goto(target, wait_until="domcontentloaded", timeout=30000)
    except Exception:
        page.wait_for_timeout(1200)
        return retry_requested(page, target)
    page.wait_for_timeout(750)
    if _ready(page, response):
        return False
    page.wait_for_timeout(1500)
    if not _ready(page, response):
        if str(page.url).startswith(("chrome-error://", "about:blank")):
            return retry_requested(page, target)
        else:
            page.reload(wait_until="domcontentloaded", timeout=15000)
        page.wait_for_timeout(750)
        return True
    return False


def _ready(page, response):
    if str(getattr(page, "url", "")).startswith(("chrome-error://", "about:blank")) or response and response.ok is False:
        return False
    try:
        text = page.inner_text("body", timeout=1000)
        return not unavailable(text) or (not text.strip() and bool(page.locator("input:visible,button:visible,iframe:visible").count()))
    except Exception:
        return False


def _signals(frame):
    body = str(frame.inner_text("body", timeout=1200) or "")
    labels = frame.evaluate(_ENTRIES)
    words = re.split(r"[\s|｜，,]+", re.sub(r"登\s+录", "登录", body))
    if isinstance(labels, list):
        words.extend(labels)
    entry = any(_ENTRY.fullmatch(word) for word in words)
    exit_seen = any(_EXIT.fullmatch(word) for word in words)
    centre = any(word in ("个人中心", "我的办件", "我的申请") for word in words)
    return bool(frame.locator(_FIELDS).count()), entry, exit_seen or centre, body


def _state(page, *, landing=False):
    frames = [page] + [f for f in getattr(page, "frames", ()) if f != page.main_frame]
    try:
        signals = [_signals(f) for f in frames]
    except Exception:
        return "unknown"
    if any(fields for fields, _, _, _ in signals):
        return "form"
    if any(entry for _, entry, _, _ in signals):
        return "login"
    if any(positive for _, _, positive, _ in signals):
        return "signed"
    body = signals[0][-1]
    if unavailable(body) or _ERROR.search(body):
        return "unknown"
    if not landing and _LOGIN_PATH.search(str(page.url).split("?")[0]):
        return "unknown"
    return "clear"


# A password or code field that still waits for input, also inside a frame.
_UNFINISHED = ("input[type=password]:visible,input[autocomplete=one-time-code]:visible,"
               "input:is([placeholder*='验证码'],[placeholder*='校验码'],[placeholder*='动态码']):visible")


def _glance(page):
    """Login labels and amount of text, read once the labels stop changing."""
    with suppress(Exception):
        page.wait_for_load_state("networkidle", timeout=6000)
    last, same = None, 0
    for _ in range(10):
        labels = Counter(x for x in page.evaluate(_ENTRIES) if _ENTRY.fullmatch(x))
        same = same + 1 if labels == last else 0
        last = labels
        if same == 2:
            break
        page.wait_for_timeout(700)
    return last, len(page.inner_text("body", timeout=2000).strip())


def differs_from_visitor(page):
    """Compare this page with what a visitor without a session sees at the same address.

    A portal home keeps a search box and login links for other services after signing in,
    so only the entries that a visitor sees and this session does not are evidence.
    Returns "" for a session, otherwise the reason that it is unproven.
    """
    try:
        if any(frame.locator(_UNFINISHED).count() for frame in page.frames):
            return "fields"
        with page.context.browser.new_context(user_agent=page.evaluate("navigator.userAgent"),
                                              viewport=page.viewport_size) as clean:
            visitor = clean.new_page()
            load_requested(visitor, page.url)
            # A second visit no longer shows a first-visit notice.
            load_requested(visitor, page.url)
            if urlsplit(visitor.url)[:3] != urlsplit(page.url)[:3]:
                return "address"
            theirs, size = _glance(visitor)
        ours, length = _glance(page)
    except Exception:
        return "unavailable"
    if length < size * .7:
        return "content"
    return "" if theirs - ours and not ours - theirs else "entries"


def confirm_session(page, target):
    """Check a claimed login on a fresh visit to the requested page."""
    probe = page.context.new_page()
    try:
        load_requested(probe, target)
        return differs_from_visitor(probe) if origin(probe.url) == origin(target) else "address"
    except Exception:
        return "unavailable"
    finally:
        probe.close()


def _is_generic_logged_in(page: Any, initial_login_url: str = "", *, submitted=False,
                          check_page=None, revisited=False, on_probe=None) -> bool:
    """A clean destination only counts on a fresh visit following a real login."""
    state = _state(page, landing=submitted)
    if state == "signed":
        return True
    if state != "clear":
        return revisited and state != "unknown" and not differs_from_visitor(page)
    if revisited:
        return True
    if not submitted or not initial_login_url:
        return False
    if on_probe:
        on_probe()
    probe = page.context.new_page()
    try:
        load_requested(probe, initial_login_url)
        if check_page:
            check_page(probe)
        return _state(probe) in {"signed", "clear"}
    finally:
        probe.close()


def delivery(form):
    return jobs.Delivery(form.label, form.send, form.photo, spec=form.site.login_spec)


def remaining(form):
    """One chat reply may reveal the normal automatic login path."""
    import takeover_chat
    form.check()
    reply = takeover_chat.single(form.page, delivery(form), form.site.check_page, secrets=form.secrets)
    if reply == "code":
        form.submitted = takeover_chat.login_button(form.page, form.site.check_page)
        if form.result() == "ok":
            return "chat"
        form.send(f"{form.label}还没登录成功，请核对验证码是否已过期。")
        return "stop"
    if reply == "choice":
        form.page.wait_for_timeout(400)
        form.frame = form.current_frame()
        form.value = form.site.check_page(form.frame)
        form.user, form.pwd, form.phone = form.site.credentials(form.value)
        return "chat" if form.result(.5) == "ok" else "choice"
    return "stop" if reply == "stop" else ""


def restore(form, route):
    """Replay the selected tab and non-secret identifiers through the existing fill policy."""
    form.check()
    if route.get("origin") != form.value:
        return
    method = route.get("method")
    if method in ("password", "sms"):
        form.method = method
        form.tab(method)
    for key, selector in route.get("fields", {}).items():
        if key not in ("phone", "account"):
            continue
        value = form.phone if key == "phone" else form.user
        loc = form.frame.locator(selector)
        if not loc.count() or not loc.first.is_visible():
            loc = form.locate(key + "_input", "input[type=tel]:visible" if key == "phone" else
                              "input[autocomplete=username]:visible,input[placeholder*='账号']:visible")
        if loc and value and loc.count() == 1 and loc.is_visible() and not loc.input_value():
            form.fill(loc, value, key)


def route_for(form):
    fields = {step["field_key"]: step["selector"] for step in form.steps
              if step.get("field_key") in ("phone", "account")}
    method = form.method or ("sms" if "phone" in fields else "password" if "account" in fields else "")
    return dict(origin=form.value, method=method, fields=fields)


def try_qr(form, attempt):
    """Return to the filled tab if the QR tab was unavailable or expired."""
    route = route_for(form)
    if attempt(form, "qr") == "ok":
        return True
    if form.selectors.get("qr_tab") and route["method"]:
        restore(form, route)
    return False


def _run_generic_takeover(form):
    """Keep Playwright and the login proof in the original context."""
    site = form.site
    if jobs.replay():
        request = jobs.saved()
        if request.get("spec") != site.login_spec:
            return "stop"
        restore(form, request["route"])
    saw_form = False

    def consume():
        nonlocal saw_form
        saw_form = False

    def done():
        nonlocal saw_form
        page = form.page
        if _state(page) == "form":
            saw_form = True
            return ""
        if _is_generic_logged_in(page, site.requested_url, submitted=saw_form,
                                 check_page=site.check_page, on_probe=consume):
            return "phone"
        return ""

    view = live.View(form.page, site.check_page, done, delivery(form), passwords=[form.pwd])
    view.advance = live.login_advance(form.page, site.check_page)
    result = view.run(route_for(form))
    return result if result == "phone" else "stop"


_AVATAR = ('[class*="avatar" i]:visible,[class*="user-name" i]:visible,[class*="username" i]:visible,'
           '[class*="user-icon" i]:visible,[aria-label*="头像"]:visible,[alt*="头像"]:visible,'
           '[aria-label*="用户"]:visible,[title*="个人菜单"]:visible,[class*="user-menu" i]:visible')
_SESSION = re.compile(r"session|token|^(?:sid|auth)$", re.I)


def _markers(page):
    """Compare only fingerprints within this attempt. Never pass storage to the planner."""
    from hashlib import sha256
    markers = set()
    try:
        cookies = page.context.cookies([page.url])
        entries = [("cookie", c["name"], c["value"]) for c in cookies]
        entries.extend(page.evaluate("""() => ['localStorage','sessionStorage'].flatMap(k =>
            Object.keys(window[k]).filter(n => /session|token|^(sid|auth)$/i.test(n))
            .map(n => [k,n,window[k].getItem(n)]))"""))
        for source, key, value in entries:
            if value and _SESSION.search(key) and not re.search("csrf|xsrf|captcha", key, re.I):
                markers.add((source, key, sha256(value.encode()).digest()))
    except Exception:
        return None
    return markers


class Submission:
    def __init__(self, page, method):
        self.method = method
        self.start = urlsplit(page.url)
        self.before = _markers(page)
        self.hovered = False

    def proven(self, form):
        page = form.page
        state = _state(page, landing=True)
        if state != "clear":
            return state == "signed"
        if self.changed(page):
            return True
        probe = getattr(getattr(form.site, "adapter", None), "_is_logged_in_page", None)
        if probe and origin(page.url) == origin(form.site.requested_url):
            try:
                if probe(page) is True:
                    return True
            except Exception:
                pass
        if not self.hovered:
            self.hovered = reveal_menu(page)
        form.site.check_page(page)
        return _state(page) == "signed"

    def changed(self, page):
        old, new = self.start, urlsplit(page.url)
        if self.before is None or origin(old.geturl()) != origin(page.url):
            return False
        if (old.path, old.fragment) == (new.path, new.fragment):
            return False
        return bool((_markers(page) or set()) - self.before)


def reveal_menu(page):
    avatar = page.locator(_AVATAR).first
    if not avatar.count():
        return False
    try:
        avatar.hover(timeout=1200)
        page.wait_for_timeout(350)
    except Exception:
        pass
    return True
