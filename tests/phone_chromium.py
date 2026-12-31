import isolated_home  # noqa: F401
from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec
import os
from pathlib import Path
import pwd
from queue import Queue
import socket
import sys
import threading
from unittest.mock import patch, Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import takeover_jobs as jobs
import takeover_live as live

PORTAL = "https://portal.example.test/login"
FORM = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
*{box-sizing:border-box}body{margin:0;background:#f5f8fc;font:16px system-ui;color:#203553;height:1300px}
header{background:#183d6c;color:white;padding:22px;font-size:18px;font-weight:bold}
section{padding:22px;margin:20px 14px;background:white;border-radius:16px;box-shadow:0 3px 14px #10284e12}
b,label{display:block;margin:0 0 10px}b{font-size:22px;margin-bottom:20px}
input,button{font:inherit;display:block;width:100%;padding:12px;border:1px solid #dae3ee;
border-radius:9px;margin:0 0 18px;height:48px}
button{background:#2263ac;color:white;font-weight:600;border:none}#final{color:#194d83;background:#edf3fa}
#track{height:50px;background:#eef3f8;border-radius:9px;text-align:center;line-height:50px;position:relative}
#thumb{width:50px;color:white;background:#2263ac;border-radius:9px;position:absolute;top:0;cursor:grab}
#puzzle{height:142px;background:linear-gradient(140deg,#afdfef,#518bbb);border-radius:12px;
position:relative;margin-bottom:14px;overflow:hidden}
#puzzle:before{content:"";position:absolute;inset:10% -15% -45%;background:#267e79;
clip-path:polygon(0 80%,36% 12%,57% 52%,74% 25%,100% 70%,100% 100%,0 100%)}
#piece,#gap{position:absolute;left:3px;top:48px;width:42px;height:42px;border-radius:8px;
background:#f0c165;border:2px solid white}#gap{left:210px;background:#244862aa;border-style:dashed}
</style>
<header>示例服务中心</header><section><b>账号登录</b>
<label>账号</label><input id="user" placeholder="账号"><label>密码</label><input type=password>
<button id="go">登录</button><button id="final">确认提交申请</button>
<div id="test" hidden><b>拖动滑块完成拼图</b>
<div id="puzzle"><div id="gap"></div><div id="piece"></div></div>
<div id="track">向右拖动<div id="thumb" role="slider">➜</div></div></div></section>
<script>
window.sent=false; window.typed=''; window.moves=0;window.entered=false;
user.onkeydown=e=>{if(e.key==='Enter')window.entered=true};
document.querySelector('#final').onclick=()=>window.sent=true;
go.onclick=()=>{window.typed=user.value;go.hidden=true;document.querySelector('#final').hidden=true;test.hidden=false};
let start=null,x=0;
thumb.onmousedown=e=>{start=e.clientX};
document.onmousemove=e=>{
 if(start===null||!e.buttons)return;
 window.moves++;x=e.clientX-start;piece.style.left=(3+x)+'px';thumb.style.left=x+'px';
};
document.onmouseup=()=>{
 if(start===null)return;
 start=null;
 if(Math.abs(x-207)<12&&window.moves>=2)document.body.innerHTML='<h1>登录成功</h1>';
};
</script>"""


def executable():
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    return next((str(p) for p in (home / ".cache/ms-playwright").glob("chromium_headless_shell-*/*/*shell")
                 if p.is_file() and os.access(p, os.X_OK)), None)


class LocalDelivery(jobs.Delivery):
    def __init__(self, addresses):
        super().__init__("示例网站", None)
        self.addresses = addresses

    def button(self, text, title, **target):
        jobs.claim(target["callback_data"].split(":")[-1])
        return True

    def __call__(self, url):
        self.addresses.put(url)
        return True


def cold_page(browser, check):
    import portal_takeover
    import login_forms
    from types import SimpleNamespace

    page = browser.new_page()
    page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=FORM))
    page.goto(PORTAL)
    validate = live.checker(PORTAL)
    def fill(page, element, text, **kwargs):
        validate(page)
        element.fill(text)
    site = SimpleNamespace(check_page=validate, saved=(), phone="", fill_element=fill,
                           credentials=lambda value: ("示例", "", ""))
    def make():
        return login_forms.Form(site, None, page, page, {}, {}, None, None, None, None)
    form = make()
    form.method = "password"
    form.fill(page.locator("#user"), form.user, "account")
    delivery = jobs.Delivery("示例网站", Mock(), spec="web:demo|"+PORTAL)
    ref = delivery.offer("完成登录", portal_takeover.route_for(form))
    page.close()
    assert jobs.wait(page, ref, Mock()) == "waiting"
    late, _ = jobs.claim(ref)
    page = browser.new_page()
    page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=FORM))
    page.goto(PORTAL)
    portal_takeover.restore(make(), late["route"])
    check("Late tap after page loss replays account", page.input_value("#user") == "示例")
    jobs.finish(ref)
    check("Spent button refuses a late tap", jobs.claim(ref)[0] is None)
    page.close()


def expiry(browser, check):
    import session_manager as sm
    server = sm.EphemeralTakeoverServer(channel="", screenshot_fn=lambda:b"", click_fn=Mock(), type_fn=Mock(),
                                        is_authenticated_fn=lambda:False, use_quick_tunnel=False)
    page = browser.new_page()
    try:
        address = server.start()
        page.goto(address)
        server.expires_at = 0
        check("Chromium expired cookie refused", page.request.get(address.split("?")[0]+"frame").status == 403)
    finally:
        page.close()
        server.stop()


def host(binary, addresses, stop, positions):
    from playwright.sync_api import sync_playwright
    class ObservedView(live.View):
        def tick(self):
            if stop.is_set():
                return "stop"
            if not positions.empty():
                op, reply = positions.get()
                reply.put(self.page.evaluate(op))
            return super().tick()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=binary)
        page = browser.new_page()
        page.route("**/*", lambda route:route.fulfill(content_type="text/html", body=FORM))
        page.goto(PORTAL)
        page.fill("#user", "示例")
        page.fill("[type=password]", "sample")
        view = ObservedView(page, live.checker(PORTAL), lambda:"phone" if page.locator("h1").count() else "",
                            LocalDelivery(addresses), passwords=("sample",))
        try:
            view.run()
            return page.evaluate("() => [window.sent,window.typed,window.moves,window.entered]")
        finally:
            browser.close()


def gesture(cdp, phone, start, delta):
    x,y = start
    def touch(kind, points):
        cdp.send("Input.dispatchTouchEvent", dict(type="touch"+kind, touchPoints=points))
    touch("Start",[dict(x=x,y=y)])
    for i in range(1,13):
        touch("Move",[dict(x=x+delta[0]*i/12,y=y+delta[1]*i/12)])
        phone.wait_for_timeout(36)
    touch("End",[])


def exercise(phone, browser, address, query, output, check):
    def center(selector):
        rect = query("()=>document.querySelector('"+selector+"').getBoundingClientRect().toJSON()")
        r = phone.locator("#view").bounding_box()
        return (r["x"]+rect["x"]+rect["width"]/2,r["y"]+rect["y"]+rect["height"]/2)
    phone.set_default_timeout(6500)
    other = browser.new_page()
    check("Chromium wrong token", other.goto(address.split("?")[0]+"?token=bad").status == 403)
    phone.goto(address)
    phone.locator("#view").wait_for(state="visible")
    check("Chromium second device refused", other.goto(address).status == 403
          and other.goto(address.split("?")[0]).status == 403)
    check("Chromium query removed", "?" not in phone.url and not phone.evaluate("document.cookie"))
    check("Login page state preserved", query("()=>user.value") == "示例")
    if output:
        phone.screenshot(path=output/"takeover-1.png")
    phone.touchscreen.tap(*center("#final"))
    phone.wait_for_timeout(350)
    check("Final submit refused", not query("()=>window.sent"))
    phone.touchscreen.tap(*center("#user"))
    phone.keyboard.press("End")
    ime = phone.context.new_cdp_session(phone)
    ime.send("Input.imeSetComposition", dict(text="zhong", selectionStart=5, selectionEnd=5))
    ime.send("Input.insertText", dict(text="中文甲"))
    phone.keyboard.press("Backspace")
    phone.keyboard.press("Enter")
    phone.wait_for_timeout(450)
    check("Direct Chinese input and delete", query("()=>user.value") == "示例中文")
    phone.context.set_offline(True)
    phone.wait_for_function("()=>document.querySelector('#state').textContent.includes('重新连接')")
    phone.context.set_offline(False)
    phone.wait_for_function("()=>!document.querySelector('#state').classList.contains('warn')")
    check("Reconnect with original browser", phone.locator("#view").is_visible())
    cdp = phone.context.new_cdp_session(phone)
    gesture(cdp,phone,(285,590),(0,-210))
    phone.wait_for_timeout(350)
    check("Swipe scrolls", query("()=>scrollY")>0)
    gesture(cdp,phone,(200,270),(0,300))
    phone.wait_for_timeout(400)
    phone.touchscreen.tap(*center("#go"))
    phone.wait_for_timeout(1000)
    if output:
        phone.screenshot(path=output/"takeover-2.png")
    phone.wait_for_function("()=>window.visualViewport.scale===1")
    gesture(cdp,phone,center("#thumb"),(207,0))
    phone.locator("#end").wait_for(state="visible")
    check("Automatic close", "已经好了" in phone.locator("#end").inner_text())


def run(check, output=None):
    binary = executable()
    if not binary or not find_spec("playwright"):
        if output:
            raise RuntimeError("Playwright or the headless shell is missing")
        print("SKIP phone Chromium requires Playwright and a local shell")
        return
    try:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0))
    except PermissionError:
        if output:
            raise
        print("SKIP phone Chromium requires a loopback listener")
        return
    from playwright.sync_api import sync_playwright
    env = dict(TAKEOVER_TUNNEL_MODE="private", TAKEOVER_BIND_HOST="127.0.0.1", TAKEOVER_ADVERTISE_HOST="127.0.0.1")
    addresses, positions, stop = Queue(), Queue(), threading.Event()
    def query(op):
        reply = Queue()
        positions.put((op,reply))
        return reply.get(timeout=5)
    with patch.dict(os.environ, **env), sync_playwright() as pw, ThreadPoolExecutor(1) as pool:
        try:
            browser = pw.chromium.launch(executable_path=binary)
        except Exception as exc:
            if output or not any(x in str(exc) for x in ("Operation not permitted","error while loading shared libraries")):
                raise
            print("SKIP phone Chromium cannot launch on this host")
            return
        cold_page(browser, check)
        expiry(browser, check)
        phone = browser.new_page(viewport=dict(width=390,height=844),is_mobile=True,has_touch=True,device_scale_factor=2)
        worker = pool.submit(host,binary,addresses,stop,positions)
        try:
            exercise(phone,browser,addresses.get(timeout=20),query,output,check)
        finally:
            stop.set()
            browser.close()
            sent, typed, moves, entered = worker.result(timeout=12)
        check("Real-time puzzle drag and Enter", not sent and typed=="示例中文" and moves>=2 and entered)


if __name__ == "__main__":
    def require(name, passed):
        if not passed:
            raise AssertionError(name)
        print("PASS", name)
    run(require, ROOT.parent)
