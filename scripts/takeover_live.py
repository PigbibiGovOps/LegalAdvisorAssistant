"""Drive one existing page from the owning Playwright thread."""
from pathlib import Path
import queue
import re
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

from login_sites import origin, supports_builtin
import takeover_jobs as jobs

GUARD = Path(__file__).with_name("browser_submit_guard.js")
MOBILE = dict(width=390, height=720)
_LAYOUT = r"""() => {
    const shown = el => el.getClientRects().length && el.checkVisibility({checkOpacity:true});
    const nodes = Array.from(document.querySelectorAll('input,textarea,[contenteditable=true]')).filter(shown);
    const fields = nodes.filter(e=>!e.disabled && !e.readOnly &&
        !/^(button|reset|submit|checkbox|radio|file|image)$/.test(e.type)).map(e=>{
        const r=e.getBoundingClientRect();
        return [r.x,r.y,r.width,r.height,/^(number|tel)$/.test(e.type)?'numeric':'text'];
    });
    const slider = Array.from(document.querySelectorAll('[role=slider],.drag-verify,[class*=slider i],[class*=puzzle i]')).find(shown);
    const el = slider || nodes[0];
    const r = el?.getBoundingClientRect();
    return {fields,focus:r?[r.x+r.width/2,r.y,r.width]:null,slide:!!slider,wide:document.documentElement.scrollWidth};
}"""


def checker(url, channel=""):
    def validate(page):
        target = origin(page.url)
        if target and (target == origin(url) or supports_builtin(channel, page.url)):
            return target
        parts = urlsplit(page.url)
        if parts.scheme == "http" and parts.hostname == "127.0.0.1" and parts.netloc == urlsplit(url).netloc:
            return "http://" + parts.netloc
        raise ValueError("网址变了，我先停下了。")
    return validate


def prepare(page):
    old = page.viewport_size
    page.set_viewport_size(MOBILE)
    page.wait_for_timeout(180)
    layout = page.evaluate(_LAYOUT)
    if layout["wide"] > MOBILE["width"] + 36:
        page.set_viewport_size(old or dict(width=1280, height=860))
        page.wait_for_timeout(150)
    page.evaluate("""() => {
        const el = document.querySelector('[role=slider],.drag-verify,input:not([type=hidden]),textarea');
        if(el && el.getBoundingClientRect().top>innerHeight*.75)el.scrollIntoView({block:'center'});
    }""")


def layout(page):
    fields, focus, scene = [], None, "form"
    vp = page.viewport_size
    for frame in page.frames:
        data = frame.evaluate(_LAYOUT)
        box = {} if frame == page.main_frame else frame.frame_element().bounding_box()
        if box is None:
            continue
        dx, dy = box.get("x", 0), box.get("y", 0)
        for x, y, w, h, mode in data["fields"]:
            fields.append([(x+dx)/vp["width"], (y+dy)/vp["height"], w/vp["width"], h/vp["height"], mode])
        if data["focus"] and (not focus or data["slide"]):
            x, y, w = data["focus"]
            focus = [x+dx, y+dy, w]
            scene = "slider" if data["slide"] else "form"
    return dict(fields=fields, focus=focus, scene=scene)


def reveal_slider(page):
    """A puzzle often appears below the fold after another step. Bring it up for the owner."""
    for frame in page.frames:
        frame.evaluate("""() => {
            const el = Array.from(document.querySelectorAll(
                '[role=slider],.drag-verify,[class*=slider i],[class*=puzzle i]')).find(e => e.getClientRects().length);
            const r = el?.getBoundingClientRect();
            if (r && (r.bottom > innerHeight * .8 || r.top < 0)) el.scrollIntoView({block:'center'});
        }""")


def safe_shot(page, passwords, **kwargs):
    from login_observation import masks
    protected = masks(SimpleNamespace(page=page, secrets=passwords), owner=True)
    style = "input[type=password],[data-phone-secret]{-webkit-text-security:disc!important}"
    return page.screenshot(mask=protected, mask_color="#344946", style=style, timeout=3000, **kwargs)


def checked_control(handle, value):
    import login_controls as controls
    from web_agent_runner import ActionPolicyGate
    from web_agent_targets import _CLICK_CONTEXT
    if not handle:
        raise controls.Unsafe()
    meta = handle.evaluate(controls.PROBE)
    controls.guard(meta, value, {"account"})
    target = handle.evaluate(_CLICK_CONTEXT)
    if ActionPolicyGate().evaluate({"action": "click"}, target_el=target)["decision"] != "allow":
        raise controls.Unsafe()
    if meta["type"] in ("file", "reset") or re.search("显示密码|查看密码|show password", meta["signals"], re.I):
        raise controls.Unsafe()
    return meta


def hit(page, x, y, validate):
    import login_controls as controls
    from login_observation import _EMBEDDED, _FRAME
    frame = page.main_frame
    while (el := frame.evaluate_handle(_EMBEDDED, [x, y]).as_element()):
        left, top = el.evaluate(_FRAME)
        x, y = x-left, y-top
        frame = el.content_frame()
        validate(frame)
    script = "([x,y])=>{" + controls._LOGIN_DOM + """
        const hit=hitAt(x,y);
        return resolve(hit) || closest(hit,'""" + controls.SLIDERS + """,[class*=slider i],[class*=drag i]');

    }"""
    handle = frame.evaluate_handle(script, [x, y]).as_element()
    meta = checked_control(handle, validate(frame))
    return handle, meta


class View:
    def __init__(self, page, check, done, delivery, *, before=None, passwords=(), advance=None):
        self.page, self.validate, self.done = page, check, done
        self.delivery, self.before, self.advance = delivery, before, advance
        self.passwords = set(passwords)
        self.login = before is None
        self.actions = queue.SimpleQueue()
        self.frame, self.info = b"", {}
        self.message = ""
        self.closed = False
        self.active = None
        self.down = None
        self.last_state = 0
        self.changed = self.last_frame = self.last_check = 0
        self.navigation = []
        self.manual_click = self.dragged = False
        self.requested = False

    def navigated(self, frame):
        self.navigation.append(frame.url)

    def verify(self):
        for url in self.navigation:
            if url != "about:blank":
                self.validate(SimpleNamespace(url=url))
        self.navigation.clear()
        self.validate(self.page)
        for frame in self.page.frames:
            if frame.url != "about:blank" and frame != self.page.main_frame:
                self.validate(frame)

    def popup(self, page):
        self.navigation.append(page.url)
        page.on("framenavigated", self.navigated)

    def protect(self):
        self.verify()
        self.page.on("framenavigated", self.navigated)
        self.page.on("popup", self.popup)
        if self.login:
            self.page.context.add_init_script(path=GUARD)
            for frame in self.page.frames:
                frame.evaluate(GUARD.read_text())

    def snapshot(self):
        self.verify()
        info = layout(self.page)
        if info["scene"] == "slider" and self.info.get("scene") != "slider":
            reveal_slider(self.page)
            info = layout(self.page)
        info["title"] = "完成登录" if self.login else "核对表单"
        image = safe_shot(self.page, self.passwords, type="jpeg", quality=78, scale="css")
        self.verify()
        self.info, self.frame = info, image

    def pointer(self, kind, pos):
        vp = self.page.viewport_size
        x, y = pos[0]*vp["width"], pos[1]*vp["height"]
        mouse = self.page.mouse
        if kind in ("click", "down"):
            self.active = None
            if self.login:
                el, meta = hit(self.page, x, y, self.validate)
                if meta["editable"]:
                    self.active = el
            else:
                self.before(self.page)
            self.verify()
            if kind == "click":
                mouse.click(x, y)
            else:
                mouse.move(x, y)
                mouse.down()
                self.down = time.monotonic()
        elif self.down is not None:
            mouse.move(x, y)
            self.down = time.monotonic()
            if kind == "up":
                self.dragged = True
                mouse.up()
                self.down = None

    def input(self, kind, val):
        if self.login:
            el = self.active
            if not el or not el.evaluate("e=>e.isConnected && e.matches(':focus')"):
                raise ValueError
            meta = checked_control(el, self.validate(el.owner_frame()))
            if not meta["editable"]:
                raise ValueError
            if kind == "key" and val == "Enter":
                return self.enter(el)
        elif kind == "key":
            self.before(self.page)
        if kind == "type":
            self.page.keyboard.insert_text(val)
        else:
            self.page.keyboard.press(val)

    def enter(self, el):
        button = el.evaluate_handle("""e=>Array.from(e.form?.elements || [])
            .find(n=>['submit','image'].includes(n.type)) || null""").as_element()
        if button:
            checked_control(button, self.validate(button.owner_frame()))
        self.page.keyboard.press("Enter")

    def act(self, kind, val):
        self.verify()
        self.manual_click |= kind in ("click", "key")
        self.changed = time.monotonic()
        self.message = ""
        try:
            if kind == "finish":
                self.requested = True
            elif kind == "scroll":
                self.page.mouse.wheel(0, val)
            elif kind in ("type", "key"):
                self.input(kind, val)
            else:
                self.pointer(kind, val)
        except ValueError:
            self.message = "这里只能登录，请核对要点的位置。"

    def server(self):
        from session_manager import EphemeralTakeoverServer
        put = self.actions.put
        return EphemeralTakeoverServer(
            channel="", screenshot_fn=lambda: self.frame, is_authenticated_fn=lambda: self.closed,
            frame_info=lambda: dict(self.info, message=self.message),
            click_fn=lambda x, y: put(("click", (x, y))),
            pointer_fn=lambda kind, x, y: put((kind, (x, y))),
            type_fn=lambda text: put(("type", text)), key_fn=lambda key: put(("key", key)),
            scroll_fn=lambda dy: put(("scroll", dy)), finish_fn=lambda: put(("finish", None)),
        )

    def missing(self):
        if self.info.get("scene") == "slider":
            return "滑块还没通过，请再拖一次。"
        if self.page.locator("input[placeholder*='验证码']:visible:placeholder-shown").count() == 1:
            return "还需要填写验证码。"
        if self.login:
            return "还没登录成功，请核对账号和页面上的提示。"
        return "还没看到提交回执，请先核对办理结果。"

    def check_result(self):
        self.verify()
        result = self.done()
        if not result and self.advance and self.changed:
            result = self.advance()
        self.verify()
        if self.requested and not result:
            self.requested = False
            self.message = self.missing()
            if self.delivery.send:
                self.delivery.send(self.message)
        return result

    def tick(self):
        for _ in range(24):
            if self.actions.empty():
                break
            self.act(*self.actions.get())
            if self.requested:
                break
        now = time.monotonic()
        if self.down and now - self.down > 6:
            self.page.mouse.up()
            self.down = None
        active = now-self.changed < 3
        if not self.down and (self.requested or now-self.last_check > (.35 if active else 1)):
            self.last_check = now
            if result := self.check_result():
                return result
        if now-self.last_frame > (.14 if active else 1):
            self.last_frame = now
            self.refresh()
        return ""

    def refresh(self):
        try:
            self.snapshot()
        except Exception as exc:
            # A document can disappear between reading geometry and capturing it.
            self.verify()
            if "context was destroyed" not in str(exc) and "frame was detached" not in str(exc).lower():
                raise

    def serve(self, ref):
        prepare(self.page)
        self.snapshot()
        server = self.server()
        try:
            url = server.start()
            if self.delivery(url) is False:
                return "unavailable"
            while time.time() < server.expires_at:
                if time.monotonic() - self.last_state >= .3:
                    self.last_state = time.monotonic()
                    if not (job := jobs.current(ref)) or not jobs.available(job):
                        return "cancelled"
                self.verify()
                if result := self.tick():
                    self.closed = True
                    server._done_event.wait(1.6)
                    return result
                self.page.wait_for_timeout(18 if time.monotonic()-self.changed < 3 else 65)
            return "expired"
        finally:
            server.stop()

    def run(self, route=None):
        ref = jobs.replay()
        if ref and not jobs.saved():
            return "cancelled"
        keep = False
        self.protect()
        try:
            if not ref:
                action = "完成登录" if self.login else "核对表单并完成验证"
                ref = self.delivery.offer(action, route or {})
                if not ref:
                    return "unavailable"
            state = "open" if jobs.replay() else jobs.wait(self.page, ref, self.check_result)
            keep = state == "waiting"
            if state != "open":
                return state
            return self.serve(ref) if jobs.current(ref) else "cancelled"
        except jobs.ParkForm:
            keep = True
            raise
        finally:
            self.page.remove_listener("framenavigated", self.navigated)
            self.page.remove_listener("popup", self.popup)
            if not keep:
                jobs.finish(ref)


def solved_check(page):
    import login_controls
    import slider_solver
    sliders = page.locator(login_controls.SLIDERS).filter(visible=True)
    if not sliders.count():
        return None
    track = sliders.first

    def passed():
        if not track.is_visible():
            return False
        success, text = slider_solver._plain_state(track)
        return success or any(t in text for t in ("验证通过", "验证成功"))
    return None if passed() else passed


def login_advance(page, check):
    import takeover_chat
    passed = solved_check(page)

    def advance():
        nonlocal passed
        if passed and passed():
            passed = None
            takeover_chat.login_button(page, check)
    return advance


def login(page, channel, url, mgr, signed, delivery, *, qr=None, ttl=300, check=None, passwords=()):
    """Shared last step for registered adapters, including a page already in password mode."""
    import takeover_chat
    from login_sites import poll_login
    check = check or checker(url, channel)

    def done():
        check(page)
        return "phone" if poll_login(signed, page) else ""

    def record(method):
        ok = method in ("phone", "qr_scan", "persistent_profile", "chat")
        if ok:
            check(page)
            mgr.persist_authenticated_context(channel, page.context, page)
        return mgr.write_metadata(channel, status="AUTH_OK" if ok else "AUTH_REQUIRED",
                                  auth_method=method, note="已登录。" if ok else "还没登录成功。")

    if done():
        return record("persistent_profile")
    if not jobs.replay():
        if delivery:
            reply = takeover_chat.single(page, delivery, check, secrets=passwords)
            if reply == "code":
                takeover_chat.login_button(page, check)
            if reply in ("code", "choice"):
                page.wait_for_timeout(800)
                if done():
                    return record("chat")
            if reply in ("stop", "code"):
                return record("incomplete")
        if qr:
            result = scan(page, channel, mgr, qr, ttl, done)
            if result == "qr_scan" or not delivery:
                return record(result)
    if not delivery:
        return record("web_takeover_disabled")
    return record(View(page, check, done, delivery, passwords=passwords, advance=login_advance(page, check)).run())


def scan(page, channel, mgr, send, ttl, done):
    from session_manager import capture_qr_code
    path = capture_qr_code(page, channel=channel, session_mgr=mgr)
    if not path:
        return "qr_capture_failed"
    send(path)
    deadline = time.monotonic() + max(60, ttl)
    while time.monotonic() < deadline:
        if done():
            return "qr_scan"
        page.wait_for_timeout(600)
    return "qr_scan_timeout"


def form(page, delivery, mgr, norm, channel, shot, report, *, begin=None, detect=None, reason=""):
    from submission_evidence import handover_result, page_body, submission_text_evidence
    from takeover_chat import single
    check = checker(norm["portal_url"], channel)
    before = None
    marker = ""
    metadata = dict(channel=channel, display_name=norm["display_name"], prefill_screenshot=str(shot),
                    prefill_report=report, fallback_reason=reason)
    if not delivery:
        return dict(metadata, ok=False, status="NEEDS_USER_INPUT", note="请先完成网页上的验证。")
    check(page)
    if not jobs.replay() and not begin:
        if single(page, delivery, check) == "stop":
            return dict(metadata, ok=False, status="NEEDS_USER_INPUT", note="还需要核对表单里的选项。")

    def baseline(p):
        nonlocal before
        before = page_body(p)
        if begin:
            begin(p)

    def done():
        nonlocal marker
        if before is not None:
            marker = detect(page) if detect else submission_text_evidence(
                page_body(page) or "", before, norm["receipt_keywords"])[0]
        return "receipt" if marker else ""

    view = View(page, check, done, delivery, before=baseline)
    passed = solved_check(page) if begin else None
    if passed:
        view.advance = lambda: "verified" if passed() and not view.manual_click and view.dragged else ""
    try:
        state = view.run()
    except ValueError:
        # An origin change after an interaction cannot release a submission claim.
        if before is None:
            raise
        state = "unknown"
    if state == "verified":
        return None
    if state != "receipt":
        return dict(metadata, ok=False, status="SUBMISSION_UNKNOWN" if before is not None else "HANDOVER_TIMEOUT",
                    note="还没看到提交回执，请先核对办理结果。")
    receipt = mgr.artifact_path(channel, "takeover_receipt")
    receipt.write_bytes(safe_shot(page, (), full_page=True))
    return dict(metadata, **handover_result(marker, before, norm["receipt_keywords"]),
                receipt_screenshot=str(receipt))
