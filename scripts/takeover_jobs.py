"""Bridge buttons carry an opaque reference only. No browser URL is ever persisted."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import json
import os
import re
import secrets
import time

from io_utils import atomic_write_json, file_lock
from login_permissions import _post_login_resume_path
from trusted_runtime import private_dir
from tg_client import best_effort

WARM = 600
DAY = 86400
_FORM = ContextVar("waiting_form", default=None)


@contextmanager
def transaction():
    path = private_dir() / "phone-requests.json"
    with file_lock(path):
        jobs = read()
        yield jobs
        atomic_write_json(path, jobs)


def read():
    try:
        data = json.loads((private_dir() / "phone-requests.json").read_text())
    except FileNotFoundError:
        return {}
    return {k: v for k, v in data.items() if v["expires"] > time.time()}


def current(ref):
    return read().get(ref, {})


def finish(ref):
    if ref:
        with transaction() as jobs:
            jobs.pop(ref, None)


def complete(channel, url):
    """A different successful login may have made a cold button obsolete."""
    spec = f"web:{channel}|{url}" if url else channel
    if any(job["spec"] == spec for job in read().values()):
        with transaction() as jobs:
            for ref in list(jobs):
                if jobs[ref]["spec"] == spec and not jobs[ref].get("claimed"):
                    del jobs[ref]


def cancel():
    if not read():
        return "现在没有正在办的事。"
    with transaction() as jobs:
        if jobs:
            jobs.pop(max(jobs, key=lambda k: jobs[k]["created"]))
    return "好，这次先停下。"


def resume_prompt(spec):
    try:
        data = json.loads(_post_login_resume_path().read_text())
    except (OSError, ValueError):
        return ""
    channel, region = data.get("channel", ""), data.get("region", "")
    key = f"web:{channel}|{region}" if spec.startswith("web:") else channel + (":" + region if region else "")
    if key == spec and data["status"] == "WAITING_LOGIN" and data["expires_at"] > time.time():
        return data["user_prompt"]
    return ""


def available(job):
    if ref := job.get("followup"):
        import followup_login
        return bool(followup_login.lookup(followup_login.store.read(), ref)[1])
    return True


def alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def claim(ref):
    with transaction() as jobs:
        job = jobs.get(ref)
        if not job or not available(job):
            return None, "这件事已经结束或取消了。"
        if job.get("claimed"):
            return None, "你已经点过了，请看聊天里的提示。"
        if not alive(job.get("pid")):
            if not job["spec"]:
                return None, "这件事已经结束或取消了。"
            job["pid"] = 0
        job.update(claimed=True, expires=time.time() + 3600)
        return job, "我正在为你打开页面。"


def callback(cb, chat, send, answer, launch):
    sender = (cb.get("from") or {}).get("id", cb.get("sender"))
    match = re.fullmatch("control:phone:([a-f0-9]{32})", cb.get("data", ""))
    if not match or str(sender) != chat or chat != os.getenv("TELEGRAM_CHAT_ID"):
        return
    ref = match[1]
    job, message = claim(ref)
    if answer and cb.get("id"):
        best_effort(answer, cb["id"], message)
    else:
        send(chat, message)
    if job and not job["pid"]:
        if not launch(job["spec"], job["followup"], job["prompt"], phone=ref):
            with transaction() as jobs:
                if ref in jobs:
                    jobs[ref].update(claimed=False, expires=job["created"] + DAY)
            send(chat, "暂时没能打开页面，请稍后再点一次。")


def replay():
    return _FORM.get() or os.getenv("PHONE_LOGIN_REF", "")


def saved():
    job = current(replay()) if replay() else {}
    return job if job.get("claimed") else {}


class Delivery:
    def __init__(self, label, send, photo=None, *, spec="", recheck=None):
        self.recheck = recheck
        self.label, self.send, self.photo, self.spec = label, send, photo, spec

    def qr(self, path):
        self.photo(path, f"请扫码登录{self.label}，我会接着办。")

    def button(self, text, title, **target):
        if not self.send:
            return False
        markup = {"inline_keyboard": [[dict(text=title, **target)]]}
        return self.send(text, reply_markup=markup) is not False

    def __call__(self, url, *unused):
        if url.startswith("https://"):
            return self.button(f"请在{self.label}完成这一步，我会接着办。", "打开页面", url=url)
        self.send(f"暂时打不开{self.label}，请稍后再试。")
        return False

    def offer(self, action, route):
        ref = secrets.token_hex(16)
        now = time.time()
        followup = os.getenv("FOLLOWUP_LOGIN_REF", "")
        job = dict(spec=self.spec, followup=followup, route=route, created=now, expires=now + DAY,
                   pid=os.getpid(), prompt=resume_prompt(self.spec) if self.spec and not followup else "")
        with transaction() as jobs:
            for key in list(jobs):
                if self.spec and jobs[key]["spec"] == self.spec and not jobs[key].get("claimed"):
                    del jobs[key]
            jobs[ref] = job
        try:
            if self.button(f"请在{self.label}{action}。", "我来操作", callback_data="control:phone:" + ref):
                return ref
        except Exception:
            finish(ref)
            raise
        finish(ref)
        return ""


class ParkForm(Exception):
    pass


def wait(page, ref, done):
    until = time.monotonic() + WARM
    while time.monotonic() < until and not page.is_closed():
        job = current(ref)
        if not job or not available(job):
            return "cancelled"
        try:
            if result := done():
                return result
            if job.get("claimed"):
                return "open"
            page.wait_for_timeout(350)
        except Exception:
            if not page.is_closed():
                raise
            break
    with transaction() as jobs:
        if not (job := jobs.get(ref)):
            return "cancelled"
        if job["spec"] and not job.get("claimed"):
            job["pid"] = 0
            return "waiting"
    # The tap raced profile release. Replay locally with the already claimed request.
    raise ParkForm(ref)


def resumable(fn):
    """Unwind the browser, relay lease and profile lock before waiting for a late form tap."""
    @wraps(fn)
    def run(*args, **kwargs):
        try:
            if kwargs.get("live_page") is None and (ref := replay()):
                try:
                    return fn(*args, **kwargs)
                finally:
                    finish(ref)
            return fn(*args, **kwargs)
        except ParkForm as parked:
            if kwargs.get("live_page") is not None:
                raise
            ref = parked.args[0]
        while (job := current(ref)) and not job.get("claimed"):
            time.sleep(.5)
        if not job:
            return dict(ok=False, status="HANDOVER_TIMEOUT", note="这次已取消或过期。")
        token = _FORM.set(ref)
        try:
            delivery = kwargs.get("on_takeover_ready_fn")
            if delivery and delivery.recheck:
                delivery.recheck()
            return fn(*args, **kwargs)
        finally:
            _FORM.reset(token)
            finish(ref)
    return run


def ack(update, answer, answers):
    """Answer every callback immediately (best-effort) so Telegram's ~10s callback window never expires behind blocking I/O."""
    if not answer:
        return None
    return lambda *args: best_effort(answer, *args)
