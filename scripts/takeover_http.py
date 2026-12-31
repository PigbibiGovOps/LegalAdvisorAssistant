"""Single-use browser admission and a small, same-origin phone protocol."""
import hashlib
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler
import json
from pathlib import Path
import secrets
import threading
import time
from urllib.parse import urlsplit


class Admission:
    def __init__(self, server):
        self.server = server
        self.lock = threading.Lock()
        self.cookie = ""
        self.limit = 0

    def enter(self, query):
        s = self.server
        with self.lock:
            now = time.time()
            if self.cookie or now >= s.expires_at or not secrets.compare_digest(query, "token=" + s.token):
                return False
            self.cookie = secrets.token_urlsafe(32)
            s.expires_at = now + 900
            self.limit = now + 1800
            return True

    def accepts(self, headers, extend=False):
        jar = SimpleCookie()
        jar.load(headers.get("Cookie", ""))
        value = jar.get("__Host-phone")
        with self.lock:
            now = time.time()
            if not value or not self.cookie or now >= self.server.expires_at:
                return False
            if not secrets.compare_digest(self.cookie, value.value):
                return False
            if extend:
                self.server.expires_at = min(self.limit, now + 900)
            return True


def dispatch(s, path, data):
    if path in ("/click", "/down", "/move", "/up"):
        x, y = float(data["rx"]), float(data["ry"])
        if not (0 <= x <= 1 and 0 <= y <= 1):
            raise ValueError
        if path == "/click":
            s._click_fn(x, y)
        else:
            s.pointer_fn(path[1:], x, y)
    elif path == "/type" and isinstance(data.get("text"), str):
        s._type_fn(data["text"])
    elif path == "/key" and data.get("key") in ("Backspace", "Enter", "Delete"):
        s._key_fn(data["key"])
    elif path == "/scroll":
        s._scroll_fn(max(-1500, min(1500, int(data["dy"]))))
    elif path == "/finish":
        s._finish_fn()
    else:
        raise ValueError


class PhoneHandler(BaseHTTPRequestHandler):
    timeout = 8

    def log_message(self, *args):
        pass

    def send_error(self, *args):
        self.reply(403)

    def reply(self, status, data=b"", mime="text/plain; charset=utf-8", headers=None):
        self.send_response(status)
        self.send_header("Cache-Control", "no-store, private")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
                         "form-action 'none'; connect-src 'self'; img-src blob:; "
                         f"script-src 'nonce-{self.nonce}'; style-src 'nonce-{self.nonce}'")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        if status == 403:
            data = "这个页面已关闭或已在另一台设备打开。".encode()
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def setup(self):
        super().setup()
        self.nonce = secrets.token_urlsafe(18)
        self.s = self.server.owner

    def do_GET(self):
        if self.path.startswith("/?"):
            if not self.s.admission.enter(self.path[2:]):
                return self.reply(403)
            return self.document(True)
        if not self.s.admission.accepts(self.headers):
            return self.reply(403)
        if self.path == "/":
            return self.document(False)
        if self.path != "/frame":
            return self.reply(403)
        if self.s._is_authenticated_fn():
            self.s._authenticated = True
            self.reply(200, b'{"authenticated":true}', "application/json")
            self.s._done_event.set()
            return
        image = self.s._screenshot_fn()
        tag = '"' + hashlib.sha256(image).hexdigest() + '"'
        meta = json.dumps(self.s.frame_info(), ensure_ascii=True, separators=(",", ":"))
        headers = {"ETag": tag, "X-View": meta}
        if not image or self.headers.get("If-None-Match") == tag:
            return self.reply(204, headers=headers)
        self.reply(200, image, "image/jpeg", headers)

    def document(self, first):
        html = Path(__file__).with_name("takeover.html").read_text(encoding="utf-8")
        headers = {}
        if first:
            headers["Set-Cookie"] = ("__Host-phone=" + self.s.admission.cookie +
                                     "; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=1800")
        self.reply(200, html.replace("NONCE", self.nonce).encode(), "text/html; charset=utf-8", headers)

    def do_POST(self):
        url = urlsplit(self.s.url)
        if (self.headers.get("Origin") != f"{url.scheme}://{url.netloc}"
                or self.headers.get_content_type() != "application/json"
                or not self.s.admission.accepts(self.headers)
                or self.s._is_authenticated_fn()):
            return self.reply(403)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 16384:
                raise ValueError
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict) or not self.s.admission.accepts(self.headers, extend=True):
                raise ValueError
            dispatch(self.s, self.path, data)
        except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
            return self.reply(400)
        self.reply(200, b'{"ok":true}', "application/json")
