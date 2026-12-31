"""Resolve a single visible question without exposing a remote browser."""
from pathlib import Path
import re
from tempfile import TemporaryDirectory

import auth_challenge as ac
import login_controls as controls
from login_forms import body, control, form_frame
from login_observation import redact
from takeover_live import checked_control


def question(store, delivery, kind, prompt, options=(), image=None):
    if store.get_active():
        raise ac.AuthChallengeError("还有一个问题等你回复。")
    item = store.create_challenge(channel=delivery.label, kind=kind, prompt=prompt,
                                  options=list(options), ttl_seconds=300)
    try:
        if image:
            with TemporaryDirectory() as tmp:
                path = Path(tmp) / "code.png"
                image.screenshot(path=str(path), timeout=3000)
                delivery.photo(path, prompt)
        else:
            delivery.send(prompt)
        reply = store.wait_for_code(item["challenge_id"], timeout_seconds=300)
        if reply == "__SWITCH_QR__":
            return ""
        return reply.strip()
    finally:
        if (store.get_active() or {}).get("challenge_id") == item["challenge_id"]:
            store.clear()


def classify(meta, has_image):
    hint = controls.compact(meta["own"] + " " + meta["signals"])
    if not meta["editable"] or meta["filled"]:
        return ""
    if not controls.CODE.search(hint) and not re.search("图形码|图片码|图中", hint):
        return "other"
    if re.search("短信|动态码|onetimecode|sms|otp", hint):
        return "sms"
    return "captcha" if has_image else "sms" if "验证码" in hint and "图" not in hint else "other"


def code(frame, field, meta, image, store, delivery, check, kind):
    if kind == "captcha":
        if not image or not delivery.photo:
            return "stop"
        prompt = f"请把{delivery.label}这张图里的验证码回给我。"
    else:
        prompt = f"请把{delivery.label}发来的短信验证码回给我。"
        image = None
    reply = question(store, delivery, kind, prompt, image=image)
    if not reply:
        return "qr"
    now = checked_control(field, check(frame))
    key = "sms_code" if kind == "sms" else "picture_code"
    if now["filled"] or now["own"] != meta["own"] or not controls.field_allowed(now, key):
        raise ac.AuthChallengeError("页面变了，请重新验证。")
    field.fill(reply, timeout=3000)
    return "code"


def choices(frame, delivery, check, store, secrets):
    if not re.search("选|身份|类型|方式", body(frame)):
        return ""
    options = {}
    for el in frame.locator("button:visible,[role=radio]:visible,[role=tab]:visible,"
                            "[role=button]:visible,input[type=radio]:visible,a:visible").element_handles():
        meta = el.evaluate(controls.PROBE)
        label = meta["text"].strip()
        if not label or len(label) > 24 or re.search("协议|返回|帮助|登[录陆]$|取消|关闭|提交|确认|接管|会话|渠道|1A|token", label, re.I):
            continue
        if not meta["active"] or redact(label, secrets) != label or controls.risky(meta["signals"]):
            continue
        if label in options:
            return ""
        options[label] = el
    if not 2 <= len(options) <= 6:
        return ""
    prompt = f"{delivery.label}要选哪一项，" + "还是".join(f"「{k}」" for k in options) + "？"
    reply = question(store, delivery, "user_choice", prompt, options)
    if re.fullmatch("[1-6]", reply) and int(reply) <= len(options):
        reply = list(options)[int(reply)-1]
    el = options.get(reply)
    if el is None or checked_control(el, check(frame))["text"].strip() != reply:
        return "stop"
    el.click(timeout=3000)
    return "choice"


def single(page, delivery, check, *, store=None, secrets=()):
    if not delivery or not delivery.send:
        return ""
    frame = form_frame(page)
    check(page)
    check(frame)
    if frame.locator(controls.SLIDERS).filter(visible=True).count():
        return ""
    images = frame.locator("img[src*=captcha i]:visible,img[id*=captcha i]:visible,"
                           "img[alt*=验证码]:visible,img[src*=yzm i]:visible,canvas[id*=captcha i]:visible")
    image = images.first if images.count() == 1 else None
    missing = []
    for el in frame.locator("input:visible").element_handles():
        meta = el.evaluate(controls.PROBE)
        if meta["active"] and (kind := classify(meta, image is not None)):
            missing.append((el, meta, kind))
    store = store or ac.AuthChallengeStore()

    def verify(target):
        check(page)
        return check(target)

    if not missing:
        return choices(frame, delivery, verify, store, secrets)
    if len(missing) != 1 or missing[0][2] == "other":
        return ""
    field, meta, kind = missing[0]
    checked_control(field, verify(frame))
    return code(frame, field, meta, image, store, delivery, verify, kind)


def login_button(page, check):
    """After a reply or a verified slider, only press an unambiguous login control."""
    frame = form_frame(page)
    buttons = frame.locator("button:visible,input[type=submit]:visible,[role=button]:visible")
    candidates = []
    for el in buttons.element_handles():
        meta = el.evaluate(controls.PROBE)
        if meta["active"] and re.fullmatch(r"(立即)?(登录|登陆|login|signin)", controls.compact(meta["text"])):
            candidates.append(el)
    if len(candidates) == 1:
        el = control(candidates[0], in_form=True)
        check(page)
        checked_control(el, check(frame))
        el.click(timeout=3000)
        page.wait_for_timeout(500)
        check(page)
        return True
    return False
