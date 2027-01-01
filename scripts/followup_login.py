"""Bind a scheduled login button to one waiting revision and its login process."""
import secrets
import time

import followup_store as store


def notice_will_deliver(r):
    import quiet_messages as quiet
    from followup_runner import notice
    return r.get("notice_sending_revision") != r["revision"] and any(
        e.get("status") == "waiting_owner"
        and e.get("revision") == r["revision"]
        and bool(quiet.followup(dict(r, **e), notice(dict(r, **e))))
        for e in r.get("pending_notices", [])
    )


def register_on_record(r, spec, *, on_notice=None):
    for ref, button in (r.get("login_buttons") or {}).items():
        if button.get("revision") == r["revision"] and button.get("spec") == spec:
            return ref, bool(button.get("on_notice"))
    if on_notice is None:
        on_notice = notice_will_deliver(r)
    ref = secrets.token_hex(12)
    r.setdefault("login_buttons", {})[ref] = {"spec": spec, "revision": r["revision"], "on_notice": bool(on_notice)}
    return ref, bool(on_notice)


def keyboard_with_notice_state(claimed, spec):
    with store.transaction() as data:
        r = store.find(data, claimed["number"])
        if not waiting(r, claimed["revision"] + 1):
            return None, False
        ref, on_notice = register_on_record(r, spec)
    return {"inline_keyboard": [[{"text": "去登录", "callback_data": "followup-login:" + ref}]]}, on_notice


def keyboard(claimed, spec):
    kb, _ = keyboard_with_notice_state(claimed, spec)
    return kb


def login_rows(r):
    rows = []
    for ref, button in (r.get("login_buttons") or {}).items():
        if button.get("revision") == r["revision"] and waiting(r, r["revision"]):
            rows.append([{"text": "去登录", "callback_data": "followup-login:" + ref}])
    return rows[:3]


def waiting(r, revision):
    return (r["kind"] == "work" and r["status"] == "waiting_owner" and not r["lease_until"]
            and r["revision"] == revision and r["until"] >= time.time())


def lookup(data, ref):
    for r in data["items"]:
        button = r.get("login_buttons", {}).get(ref)
        if button and waiting(r, button["revision"]):
            return r, button
    return None, None


def click(ref, launch, answer, clear=None):
    _, button = lookup(store.read(), ref)
    if not button:
        answer("这件事有了变化，这个按钮已经不能用了。")
        if clear:
            clear()
        return
    if launch(button["spec"], ref) is not False:
        answer("我来打开登录页面。")
    else:
        answer("暂时没能打开登录页面，请稍后再试。")
        if clear:
            clear()


def resume(ref, channel, url):
    """Only the child launched by this button may wake the original scheduled work."""
    with store.transaction() as data:
        r, button = lookup(data, ref)
        if not button:
            return False
        spec = button["spec"]
        if url:
            if spec != f"web:{channel}|{url}":
                return False
        elif spec.startswith("web:") or spec.split(":", 1)[0] != channel:
            return False
        now = int(time.time())
        r["pending_notices"] = [event for event in r["pending_notices"] if event["revision"] != r["revision"]]
        r.update(status="active", question="", next_at=now, nudged=False)
        store.touch(r, now)
        return True
