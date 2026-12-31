"""When a login code reaches the owner's chat."""
from contextlib import nullcontext
from functools import partial
import io
import json
from types import SimpleNamespace
from unittest.mock import patch
import urllib.error

import login_sms
import sms_relay


def run(check):
    """A code the program reads itself stays out of the owner's chat. Otherwise the relay is told to deliver it."""
    calls, inbox, notes = [], [], []
    def relay(req, timeout):
        body = json.loads(req.data) if req.data else {}
        if req.get_method() == "GET":
            return io.BytesIO(json.dumps(inbox).encode())
        calls.append((req.get_method(), body))
        if refuse:
            raise urllib.error.HTTPError(req.full_url, 400, "unsupported preset", {}, None)
        return io.BytesIO(b"{}")
    class Clock:
        now = 0.0
        def monotonic(self):
            return self.now
        def sleep(self, seconds):
            self.now += seconds
    def login(interactive, messages, env=None):
        calls.clear(), notes.clear()
        inbox[:] = messages
        clock = Clock()
        env = dict(PUSHPLUS_RELAY_INBOX_URL="https://relay.invalid/messages", PUSHPLUS_RELAY_INBOX_TOKEN="test", **(env or {}))
        site = SimpleNamespace(interactive=interactive, timeout=60, account="", channel="demo")
        poll = partial(sms_relay.poll_sms_otp, opener=relay, clock=clock.monotonic, sleep_fn=clock.sleep)
        with patch.object(sms_relay.manage_intercept_lease, "__kwdefaults__", dict(
                sms_relay.manage_intercept_lease.__kwdefaults__, opener=relay)), \
                patch.object(sms_relay, "poll_sms_otp", poll), \
                patch.object(login_sms, "time", SimpleNamespace(monotonic=clock.monotonic, sleep=clock.sleep)), \
                patch.object(login_sms, "challenge", lambda *a: nullcontext(lambda: None)):
            with login_sms.receiving(site, "示例平台", ("示例平台", "x"), env) as reply:
                if interactive:
                    return login_sms.wait(reply, 1, ("示例平台",), env, "示例平台",
                                          lambda text: notes.append(([c[0] for c in calls], text)), 60)
    code = [dict(timestampMs=2, content="示例平台验证码135790")]
    refuse = False
    check("A code read by the program is dropped", login(True, code) == "135790" and not notes and calls == [
        ("PUT", dict(ttlSeconds=180, words=["示例平台"])), ("DELETE", dict(codeRead=True))])
    check("A code not read is delivered before he is asked", not login(True, []) and len(notes) == 1
          and notes[0][0] == ["PUT", "DELETE"] and calls[1:] == [("DELETE", {})])
    login(False, [])
    check("In the background nothing is shown", calls[-1] == ("DELETE", dict(codeRead=True)))
    login(True, code, dict(SMS_SILENT_INTERCEPT="off"))
    check("The switch turns holding off", calls == [])
    refuse = True
    check("Without support in the relay it works as before", login(True, code) == "135790" and [c[0] for c in calls] == ["PUT"])
