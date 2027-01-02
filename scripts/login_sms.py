"""Read fresh site-specific messages. The owner sees a code only when he has to pass it on."""
from contextlib import ExitStack, contextmanager
import os
import re
import time

import auth_challenge as ac
from login_sites import _config, configured, official
import private_trace
import sms_relay as relay
from web_agent_targets import _LOGIN_DOM

WAIT_SECONDS = 40


def keywords(value, title, body):
    names = set(_config()["known_hosts"].get(value[8:], {}).get("keywords", []))
    names.update(relay.CHANNEL_SMS_DEFAULTS.get(configured(value), {}).get("keywords", ()))
    if official(value):
        names.update(("政务服务", "政务短信", "统一身份认证", "政府服务"))
    if title == value[8:]:
        title = ""
        names.add(value[8:])
    for word in re.findall(r"[一-龥A-Za-z0-9]{3,35}", title):
        if word not in ("用户登录", "账号登录", "短信登录", "登录注册", "验证码", "个人中心"):
            names.add(word)
    names.update(re.findall(r"(?:主办(?:单位)?|运营(?:单位)?|技术支持|版权所有)[：:\s]*([一-龥A-Za-z0-9]{3,30})", body))
    return tuple(names)


@contextmanager
def challenge(label, ttl):
    """A private FIFO transports the reply through kernel memory without persisting the code."""
    store = ac.AuthChallengeStore()
    path = store.base_dir / os.urandom(12).hex()
    os.mkfifo(path, mode=0o600)
    try:
        with open(path, "rb", buffering=0, opener=_nonblocking) as reader:
            item = store.create_challenge(channel=label, kind="sms", initial_status="POLLING_SMS",
                                          ttl_seconds=ttl, pipe_name=path.name)
            def reply():
                active = store.get_active()
                if not active or active["challenge_id"] != item["challenge_id"]:
                    raise ac.AuthChallengeError("已结束登录。")
                data = reader.read(64)
                return data.decode().splitlines()[0] if data else None
            reply.promote = lambda: store.promote_to_waiting_user(item["challenge_id"])
            yield reply
    finally:
        path.unlink(missing_ok=True)
        if (store.get_active() or {}).get("pipe_name") == path.name:
            store.clear()


@contextmanager
def receiving(site, label, words, env):
    """Expect one code: from the relay and, in a chat, also from the owner."""
    hold = relay.Hold(words, env)
    if site.interactive:
        try:
            with challenge(label, site.timeout) as reply:
                reply.hold = hold
                yield reply
        finally:
            hold.end(read=False)
    elif hold.lease:
        try:
            yield None
        finally:
            hold.end(read=True)  # Nobody asks him for this one.
    else:
        with relay.silent_sms_lease(site.account or site.channel, env=env, autonomous=True) as lease:
            yield lease


def settle(reply, read):
    if hold := getattr(reply, "hold", None):
        hold.end(read=read)


def _nonblocking(path, flags):
    return os.open(path, flags | os.O_NONBLOCK)


def wait(reply, since, words, env, label, notify, timeout):
    code = _wait(reply, since, words, env, label, notify, timeout)
    settle(reply, read=bool(code))
    return code


def _wait(reply, since, words, env, label, notify, timeout):
    start = time.monotonic()
    inbox = words and relay.is_sms_relay_configured(env, for_intercept=False)
    asked = False

    def check_reply():
        nonlocal asked
        if code := reply():
            return code
        if not asked and time.monotonic() - start >= WAIT_SECONDS:
            settle(reply, read=False)
            if promote := getattr(reply, "promote", None):
                promote()
            notify(f"{label}的短信验证码我没读到，请把它回给我。")
            asked = True
        return None

    if inbox:
        if early := reply():
            return early
        try:
            code = relay.poll_sms_otp("interactive", since_ms=since, keywords=words, env=env,
                                      timeout_seconds=timeout, override_code_fn=check_reply,
                                      extract=relay.unique_login_code)
            return reply() or code
        except relay.SmsRelayError:
            pass
    while time.monotonic() - start < timeout:
        if code := check_reply():
            return code
        time.sleep(.25)
    return None


class Window:
    """Keep one receive window across the pattern and planner paths."""
    def __init__(self):
        self.stack = ExitStack()
        self.pending = None
        self.requested = False

    def close(self):
        self.pending = None
        self.requested = False
        self.stack.close()

    def open(self, form, text, *, password=False):
        self.close()
        site = form.site
        if not site.interactive and not relay.is_sms_relay_configured(form.env, autonomous=True):
            return
        words = keywords(form.value, form.label, text)
        try:
            reply = self.stack.enter_context(receiving(site, form.label, words, form.env))
        except relay.SmsRelayError:
            if password:
                return
            raise
        self.pending = reply, 0, words
        self.requested = not password
        form.code = ""
        form.filled.discard("sms_code")

    def mark_submission(self):
        if self.pending:
            reply, _, words = self.pending
            self.pending = reply, time.time_ns() // 1000000, words

    def request(self, form, verify):
        from login_controls import Unsafe
        from login_forms import body
        site = form.site
        second = form.submission and site.last_page == "second_factor"
        if second:
            if not self.pending or self.requested or form.code:
                raise Unsafe("请先填写已请求的短信验证码")
        elif self.pending or not form.filled.intersection({"phone", "account"}):
            raise Unsafe("请先填写手机号或账号，且不能重复请求短信")
        if not site.remaining_sms:
            raise Unsafe("不能重复请求短信")
        form.confirm_registration()
        if not second:
            self.open(form, body(form.frame))
        if not self.pending:
            raise Unsafe("当前无法接收短信")
        verify()
        site.request_sms()
        if not second:
            self.mark_submission()
        self.requested = True

    def arrived(self, form):
        """Check the original window before considering an explicit send."""
        reply, since, words = self.pending
        code = reply() if callable(reply) else None
        if not code and words and relay.is_sms_relay_configured(form.env, for_intercept=False):
            try:
                code = relay.poll_sms_otp(form.site.account, since_ms=since, keywords=words,
                                          env=form.env, extract=relay.unique_login_code,
                                          timeout_seconds=1, poll_interval=1)
            except relay.SmsRelayError:
                pass
        if code:
            settle(reply, read=True)
        if code == "__SWITCH_QR__":
            form.switch_qr = True
            self.close()
            return True
        if code:
            form.secrets.add(code)
            form.code = code
            self.close()
        return bool(code)


# A notice only informs: a few words, one button, nothing to fill in and nothing to choose.
_NOTICE = "field => {" + _LOGIN_DOM + r"""
    field.scrollIntoView({block:'center'});
    if (reachable(field)) return null;
    const found = Array.from(document.querySelectorAll('button,a,input[type=button],[role=button],span,div')).filter(el => {
        const label = (labelOf(el) || el.value || '').replace(/\s/g,'');
        if (!/^(确定|确认|好|好的|我?知道了|关闭|ok)$/i.test(label) || !reachable(el) || !single(el)) return false;
        const box = overlay(el);
        return box && !box.contains(field) && box.innerText.length <= 120 && !/取消|拒绝|不同意|暂不|cancel|decline|not now/i.test(box.innerText) &&
            !box.querySelector('input:not([type=hidden]):not([type=button]):not([type=submit]),select,textarea');
    });
    const inner = found.filter(el => !found.some(other => other !== el && el.contains(other)));
    return inner.length === 1 ? inner[0] : null;
}"""


def close_notice(form, field):
    """Some sites cover the form with "the code was sent". Close that before the code goes in."""
    import login_controls as controls
    button = field.element_handle(timeout=3000).evaluate_handle(_NOTICE).as_element()
    if button is None:
        return False
    form.check()
    meta = controls.probe(button)
    controls.guard(meta, form.value, form.filled)
    if controls.risky(meta["near"]):
        return False
    private_trace.login("click", "sms", label=meta["text"])
    button.click(timeout=3000)
    form.page.wait_for_timeout(300)
    return True


def explicit_send(form, obs, targets):
    """Only one unambiguous, active request control can justify another SMS."""
    import login_controls as controls
    window = form.sms_window
    if not window.pending or window.requested or form.code or not form.site.remaining_sms:
        return None
    text = controls.compact(obs["body_text"] + obs.get("modal_text", ""))
    if re.search(r"已(?:经)?(?:发送|下发|发出|向|给)|已发至|已收到|请查收|重新(?:获取|发送)|\d+秒", text):
        return None
    buttons = [i for i, (_, m) in targets.items() if m["active"] and not m["editable"]
               and controls.SEND.fullmatch(controls.compact(m["text"]))]
    if len(buttons) != 1 or window.arrived(form):
        return None
    return buttons[0]


def factor_plan(form, plan, obs, targets):
    from login_controls import Unsafe, field_allowed
    button = explicit_send(form, obs, targets)
    if button is not None:
        plan.pop("field_key", None)
        plan.update(action="click", target_id=button)
    elif plan["action"] == "click":
        fields = [i for i, (_, m) in targets.items() if field_allowed(m, "sms_code")]
        if len(fields) != 1 or "sms_code" in form.filled or not (form.sms_window.pending or form.code):
            raise Unsafe("不能重复请求短信")
        plan.update(action="fill", target_id=fields[0], field_key="sms_code")


def can_picture(form, method):
    """Return True while graphic-captcha attempts for the current origin and method remain."""
    return form.pictures.get((form.value, method), 0) < (3 if method == "password" else 2)


def with_picture(form, method, keys=()):
    """Prepend picture_code to keys only while graphic-captcha attempts remain."""
    return (["picture_code"] if can_picture(form, method) else []) + list(keys)


def retry_sms_picture(loop, issue):
    """Handle an SMS-mode error, retrying with a fresh graphic captcha if wrong occurred before OTP."""
    f = loop.form
    f.code = ""
    f.sms_window.close()
    if (issue == "wrong" and "sms_code" not in f.filled and f.picture_field is not None
            and loop.site.remaining_sms > 0 and can_picture(f, "sms")):
        f.filled.discard("picture_code")
        loop.site.need_picture = True
        loop.history.append({"result": "图形验证码不对，请重新填写新的图形码后再获取短信验证码"})
        return
    loop.problem = issue
    loop.history.append({"result": "短信登录提示 " + issue + "，请尝试其他方式"})
