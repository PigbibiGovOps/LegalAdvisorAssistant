import isolated_home  # noqa: F401
from http.client import HTTPConnection, HTTPResponse
from io import BytesIO
import json
import os
import socket
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import auth_challenge
import owner_controls
import session_manager as sm
import takeover_chat as chat
import takeover_jobs as jobs
import takeover_live as live


class LocalServer:
    """Use the real request handler on byte streams only where AF_INET is prohibited."""
    def __init__(self, address, handler):
        if address[0] != "127.0.0.1":
            raise OSError
        self.server_address = (address[0], 41234)
        self.handler = handler

    def serve_forever(self):
        pass

    def shutdown(self):
        pass

    def server_close(self):
        pass


class Stream:
    def __init__(self, raw):
        self.raw = raw
        self.output = bytearray()

    def settimeout(self, seconds):
        pass

    def makefile(self, *args):
        return BytesIO(self.raw)

    def sendall(self, data):
        self.output.extend(data)


def start(server):
    try:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
    except PermissionError:
        with patch.object(sm.socketserver, "ThreadingTCPServer", LocalServer):
            return server.start()
    return server.start()


def request(server, path, cookie="", body=None, origin=None, tag=""):
    u = urlsplit(server.url)
    headers = {"Host": u.netloc, "Cookie": cookie}
    if tag:
        headers["If-None-Match"] = tag
    method = "GET"
    if body is not None:
        method = "POST"
        body = json.dumps(body).encode()
        headers.update({"Content-Length": str(len(body)), "Content-Type": "application/json"})
        if origin is not None:
            headers["Origin"] = origin
    if isinstance(server._httpd, LocalServer):
        raw = f"{method} {path} HTTP/1.0\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        stream = Stream((raw+"\r\n").encode() + (body or b""))
        server._httpd.handler(stream, ("127.0.0.1", 0), server._httpd)
        response = HTTPResponse(Stream(bytes(stream.output)))
        response.begin()
    else:
        conn = HTTPConnection("127.0.0.1", server._port, timeout=4)
        conn.request(method, path, body, headers)
        response = conn.getresponse()
    return SimpleNamespace(status=response.status, data=response.read(), headers=response.headers)


def enter(server):
    return request(server, "/?" + urlsplit(server.url).query)


def cookie(response):
    return response.headers["Set-Cookie"].split(";")[0]


def protocol(check):
    actions = []
    server = sm.EphemeralTakeoverServer(channel="internal_channel", screenshot_fn=lambda: b"jpeg",
        is_authenticated_fn=lambda: False, type_fn=actions.append, click_fn=Mock(), use_quick_tunnel=False)
    url = start(server)
    base = url.split("/?")[0]
    try:
        check("Wrong token rejected", request(server, "/?token=no").status == 403)
        with patch.object(sm.time, "time", return_value=1000):
            doc = enter(server)
        check("First open gets fifteen minutes", server.expires_at == 1900)
        with patch.object(sm.time, "time", return_value=1800):
            key = cookie(doc)
            check("Cookie private and no secret in page", doc.status == 200 and server.token.encode() not in doc.data
                  and all(v in doc.headers["Set-Cookie"] for v in ("HttpOnly", "Secure", "SameSite=Strict"))
                  and "no-store" in doc.headers["Cache-Control"] and doc.headers["Referrer-Policy"] == "no-referrer"
                  and "frame-ancestors 'none'" in doc.headers["Content-Security-Policy"])
            import re as _re
            page_wo_nonce = _re.sub(r'\bnonce="[^"]*"', 'nonce=""', doc.data.decode())
            check("No jargon or channel label", all(t not in page_wo_nonce for t in
                  ("internal_channel", "接管", "会话", "渠道", "1A", "token")))
            check("Reused token and second browser refused", enter(server).status == 403
                  and request(server, "/frame").status == 403 and request(server, "/", key).status == 200)
            data = {"text": "春天"}
            check("POST requires cookie and exact origin", not any(
                request(server, "/type", k, data, o).status != 403 for k, o in
                [(key, None), ("", base), (key, base + ".example")]) and not actions)
            check("Old query POST rejected", request(server, "/type?"+urlsplit(url).query,
                  "", data, base).status == 403 and not actions)
            frame = request(server,"/frame",key)
            check("Frame polling never renews", frame.data == b"jpeg" and server.expires_at == 1900)
            same = request(server, "/frame", key, tag=frame.headers["ETag"])
            check("Unchanged JPEG is never resent", same.status == 204 and not same.data)
            request(server, "/type", key, data, base)
            check("Owner activity renews", actions == ["春天"] and server.expires_at == 2700)
        with patch.object(sm.time, "time", return_value=2600):
            request(server, "/type", key, data, base)
            check("Activity stops at thirty minutes", server.expires_at == 2800)
        check("Expired browser refused", request(server, "/frame", key).status == 403)
    finally:
        server.stop()


def buttons(check):
    send, launch, answer = Mock(), Mock(), Mock()
    delivery = jobs.Delivery("示例网站", send, spec="web:demo|https://example.test")
    page = Mock()
    page.is_closed.return_value = True
    ref = delivery.offer("完成登录", {})
    button = send.call_args.kwargs["reply_markup"]["inline_keyboard"][0][0]
    check("Initial message has one callback and no address", "url" not in button
          and "https://" not in send.call_args.args[0] and jobs.current(ref)["expires"]-jobs.current(ref)["created"] == 86400)
    cb = dict(id="a", data=button["callback_data"], sender="owner", message={"chat":{"id":"owner"}})
    check("Closed login page releases warm worker", jobs.wait(page, ref, Mock()) == "waiting"
          and jobs.current(ref)["pid"] == 0)
    with patch.dict(os.environ, TELEGRAM_CHAT_ID="owner"):
        owner_controls.callback(dict(cb, sender="stranger"), "owner", send, answer, None, launch)
        check("Another sender cannot open", not launch.called and not answer.called)
        owner_controls.callback(cb, "owner", send, answer, None, launch)
        check("Late tap answers and launches replay", answer.called and launch.call_args.kwargs["phone"] == ref)
        jobs.finish(ref)
        owner_controls.callback(cb, "owner", send, answer, None, launch)
        check("Completed job cannot relaunch", launch.call_count == 1 and "结束" in answer.call_args.args[1])
        ref = delivery.offer("完成登录", {})
        jobs.cancel()
        check("Cancelled job cannot relaunch", not jobs.claim(ref)[0])
    delivery("https://example.test/")
    check("Page address only in URL button", "https" not in send.call_args.args[0]
          and send.call_args.kwargs["reply_markup"]["inline_keyboard"][0][0]["url"] == "https://example.test/")


def chat_checks(check):
    store = auth_challenge.AuthChallengeStore()
    def send(text):
        item = store.get_active()
        store.submit_reply(item["challenge_id"], "示例")
    delivery = jobs.Delivery("示例平台", send, lambda p, text:send(text))
    for kind in ("sms", "captcha", "user_choice"):
        reply = chat.question(store, delivery, kind, "请回复", image=Mock() if kind == "captcha" else None)
        check("In-place reply via challenge store " + kind, reply == "示例" and not store.get_active())
    store.clear()


def warm(check):
    page = Mock(frames=[])
    page.is_closed.return_value = False
    page.wait_for_timeout.side_effect = lambda _: jobs.claim(next(iter(jobs.read())))
    view = live.View(page, Mock(), lambda:"", jobs.Delivery("示例网站", Mock()))
    with patch.object(view, "serve", return_value="phone") as serve:
        check("Warm tap continues same page", view.run() == "phone" and view.page is page and not page.goto.called
              and serve.call_count == 1 and not jobs.read())
    view = live.View(page, Mock(), lambda:"phone", jobs.Delivery("示例网站", Mock()))
    with patch.object(view,"serve") as serve:
        check("Completion while waiting needs no browser server", view.run() == "phone" and not serve.called)
    view = live.View(page, Mock(), lambda:"", jobs.Delivery("示例网站", Mock()))
    view.act("finish", None)
    check("Finish rechecks evidence", not view.check_result() and "登录" in view.message)
    try:
        live.checker("https://example.test")(SimpleNamespace(url="https://unrelated.test"))
        refused = False
    except ValueError:
        refused = True
    check("Foreign origin refused", refused)


def run(check):
    protocol(check)
    buttons(check)
    chat_checks(check)
    warm(check)
    replay_checks(check)
    controls(check)
    one_missing(check)
    import phone_chromium
    phone_chromium.run(check)


def replay_checks(check):
    import portal_takeover
    from contextlib import contextmanager
    form = Mock(value="https://example.test", phone="sample", method="sms")
    form.steps = [dict(selector="#mobile", field_key="phone"), dict(selector="#secret", field_key="password")]
    route = portal_takeover.route_for(form)
    field = form.frame.locator.return_value
    field.count.return_value = 1
    field.input_value.return_value = ""
    portal_takeover.restore(form, route)
    check("Replay opens last tab and restores only the phone field", form.tab.call_args.args == ("sms",)
          and form.fill.call_args.args == (field, form.phone, "phone") and "sample" not in str(route)
          and "password" not in str(route))
    events = []
    @contextmanager
    def browser():
        events.append("open")
        try:
            yield
        finally:
            events.append("close")
    @jobs.resumable
    def flow():
        with browser():
            events.append("prefill")
            if jobs.saved():
                return "shown"
            ref = jobs.Delivery("示例", Mock()).offer("核对表单", {})
            jobs.wait(Mock(is_closed=lambda:True), ref, Mock())
    def tap(_):
        events.append("tap")
        jobs.claim(next(iter(jobs.read())))
    with patch.object(jobs.time, "sleep", tap):
        check("Late form tap replays prefill outside original lock", flow() == "shown" and not jobs.read()
              and events == ["open","prefill","close","tap","open","prefill","close"])


def controls(check):
    page = Mock(frames=[], viewport_size=dict(width=390, height=720))
    approved = live.View(page, Mock(), lambda:"", jobs.Delivery("示例", Mock()), before=Mock())
    approved.act("down", (.1, .25))
    approved.act("move", (.4, .25))
    approved.act("up", (.8, .25))
    check("Ordered drag with form baseline", approved.before.called and page.mouse.move.call_count == 3
          and page.mouse.down.called and page.mouse.up.called)
    login = live.View(page, Mock(), lambda:"", jobs.Delivery("示例", Mock()))
    with patch.object(live,"hit",side_effect=ValueError):
        login.act("click", (.5,.5))
        login.act("key", "Enter")
    check("Login refuses unknown controls and unfocused Enter", not page.mouse.click.called
          and not page.keyboard.press.called)
    login.active = Mock()
    with patch.object(live,"checked_control",return_value={"editable":True}):
        login.act("type","春天")
        login.act("key","Backspace")
    login.act("scroll",220)
    check("Chinese input uses insert_text and login supports delete and swipe",
          page.keyboard.insert_text.call_args.args == ("春天",) and page.keyboard.press.call_args.args == ("Backspace",)
          and page.mouse.wheel.call_args.args == (0,220))


def one_missing(check):
    field = Mock()
    image = Mock()
    def visible(selector):
        loc = Mock()
        loc.filter.return_value.count.return_value = 0
        loc.count.return_value = int("img" in selector)
        loc.first = image
        loc.element_handles.return_value = [field]
        return loc
    page = Mock(frames=[], locator=visible)
    store = auth_challenge.AuthChallengeStore()
    replies = []
    def send(text):
        item = store.get_active()
        replies.append(item["kind"])
        store.submit_reply(item["challenge_id"], "sample")
    delivery = jobs.Delivery("示例", send, lambda p,text:send(text))
    for label, kind in (("图形验证码", "captcha"),("短信验证码","sms")):
        meta = dict(own=label, editable=True, active=True, filled=False, signals="", type="text")
        field.evaluate.return_value = meta
        with patch.object(chat,"checked_control",return_value=meta):
            action = chat.single(page, delivery, Mock(), store=store)
        check("One missing " + kind + " filled without browser", action == "code"
              and replies[-1] == kind and field.fill.called and not jobs.read())
    first, second = Mock(), Mock()
    first.evaluate.return_value = dict(text="证书认证", active=True, signals="")
    second.evaluate.return_value = dict(text="设备认证", active=True, signals="")
    page.locator = Mock()
    page.locator.return_value.element_handles.return_value = [first,second]
    page.inner_text.return_value = "请选择登录方式"
    def choose(text):
        item = store.get_active()
        store.submit_reply(item["challenge_id"], item["options"][1])
    with patch.object(chat,"checked_control",return_value=second.evaluate.return_value):
        action = chat.choices(page, jobs.Delivery("示例",choose), Mock(), store, ())
    check("Chat choice uses pinned visible option", action == "choice" and second.click.called and not first.click.called)
    store.clear()
