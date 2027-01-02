"""Locate a live login form and drive only its authentication controls."""
import hashlib
import re
import time

import captcha_solver as cs

import ai_page_helper as aph
from login_sites import origin, site_name, UntrustedRedirect
import private_trace
import login_controls
import login_feedback
from login_feedback import AUTO_REGISTER, Feedback, outcome
import login_sms
import slider_solver
import sms_relay


_PICTURE = ("input:is([placeholder*='图形'],[placeholder*='图片'],[placeholder*='算式'],"
            "[placeholder*='计算'],[placeholder*='等于'],[placeholder*='加减'],[placeholder*='结果']):visible")
_CODE = _PICTURE + ",input:is([placeholder*='验证码'],[placeholder*='校验码']):not([placeholder*='短信']):visible"


def graphic_field(page):
    fields = page.locator(_CODE)
    return fields.first if fields.count() else None


def picture_spec(field, label):
    try:
        data = field.evaluate("""el => ({
            own: [el.placeholder, el.title, el.getAttribute('aria-label'), el.getAttribute('data-hint'),
                  ...Array.from(el.labels || [], x=>x.innerText),
                  ...Array.from((el.getAttribute('aria-describedby') || '').split(' '),
                                id=>document.getElementById(id)?.innerText)].filter(Boolean).join(' '),
            near: (el.parentElement?.innerText || el.parentElement?.parentElement?.innerText || '').slice(0,100),
            max: el.maxLength
        })""")
    except Exception:
        data = {}
    data = data if isinstance(data, dict) else {}
    hint = str(data.get("own") or data.get("placeholder") or "")
    if not re.search("字母|[4-6]位", hint):
        hint += " " + str(data.get("near") or "")
    if re.search("算式|计算|结果|等于|加减|运算", hint):
        return cs.arithmetic_spec(label)
    maximum = str(data.get("max", ""))
    hi = int(maximum) if maximum in ("4", "5", "6") else 6
    digits = hint.translate(str.maketrans("四五六", "456"))
    size = re.search(r"(?<!\d)([456])\s*位?(?:\s*[-到至~]\s*([456]))?\s*(?:位|个|字符)", digits)
    if size:
        hi = min(hi, int(size[2] or size[1]))
    kind = "alnum" if size or re.search("字母|数字组合", hint) else "auto"
    return cs.CaptchaSpec(kind, min(int(size[1]), hi) if size else 4, hi, label=label)


def pixels(image):
    data = image.screenshot(timeout=2000)
    return hashlib.sha256(data).digest() if isinstance(data, bytes) else None


def form_frame(page):
    for frame in page.frames:
        if frame == page.main_frame:
            continue
        if frame.locator("input[type=password]:visible, input[placeholder*='手机']:visible, "
                         + aph.login_text("短信登录", "账号登录")).count():
            return frame
    return page


def body(frame):
    try:
        return str(frame.inner_text("body", timeout=1000))
    except Exception:
        return ""


_NAVIGATION = "header, nav, [role=banner], [role=navigation], .header, .nav, .navbar, #header, #nav"
_SMS_FIELD = ("#code:visible, input[placeholder*='短信']:visible, input[autocomplete=one-time-code]:visible, "
              "input[placeholder='请输入验证码']:visible")
_RANK = """(nodes, [field, navigation]) => {
    const scores = [];
    nodes.forEach((el, index) => {
        if (el.closest(navigation) || !el.getClientRects().length ||
            getComputedStyle(el).visibility !== 'visible') return;
        let distance = 0;
        for (let parent = field; parent && !parent.contains(el); parent = parent.parentElement)
            distance++;
        const follows = !field || (field.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING);
        scores.push([distance, follows ? 0 : 1, index]);
    });
    return scores;
}"""


def control(locator, *, sms=False, in_form=False):
    """Pin the inspected login button so a page change cannot retarget a click."""
    el = locator.element_handle(timeout=3000)
    label = el.evaluate("""(el, navigation) => navigation && el.closest(navigation) ? '' :
                        el.innerText || el.value || el.getAttribute('aria-label') || ''""",
                        _NAVIGATION if in_form else None)
    label = re.sub(r"\s+", "", label)
    pattern = (r"(?:重新)?(?:获取|发送)(?:短信|手机)?验证码|重新发送" if sms else
               r"(?:立即|去|快速|个人|用户|统一|账号|密码|账号密码|短信|手机|验证码|扫码|二维码|账密|政务服务网)?登录(?:账号)?|统一身份认证|粤省事扫码|Signin|Login")
    if not re.fullmatch(pattern, label, re.I):
        private_trace.login("click", refused="guard")
        raise ValueError("请核对登录按钮。")
    return el


def stopped(form, problem):
    notices = {"register": "提示这个手机号还没注册，要我帮你注册吗？",
               "frequent": "提示获取验证码太频繁了，稍后再试吧。",
               "wrong": "提示验证码不对，我先停下了。"}
    if problem not in notices:
        return ""
    if form.site.interactive:
        form.send(form.label + notices[problem])
    return "stop"


class Form:
    def __init__(self, site, mgr, page, frame, selectors, env, send, photo, graphic, success):
        self.site, self.mgr, self.page, self.frame = site, mgr, page, frame
        self.entered = None
        self.selectors, self.env = selectors, env
        self.send, self.photo, self.graphic, self.success = send, photo, graphic, success
        self.submitted = self.confirmed = False
        self.document_id = None
        self.value = site.check_page(frame)
        self.secrets = {v for v in (*site.saved, site.phone) if v}
        self.label = self.safe_label()
        self.steps = []
        self.method = ""
        self.code = ""
        self.filled = set()
        self.switch_qr = False
        self.anchor = None
        self.feedback = Feedback()
        self.sms_window = login_sms.Window()
        self.settle_until = self.submitted_at = 0
        self.picture_field = None
        self.pictures = {}
        self.last_picture = {}
        self.on_picture_change = None
        self.submission = None
        page.on("dialog", self.capture)
        self.user, self.pwd, self.phone = site.credentials(self.value)
        if not re.fullmatch(r"1[3-9][0-9]{9}", self.phone):
            self.phone = site.phone

    def safe_label(self):
        title = self.frame.title() or self.page.title()
        if any(str(value) in title for value in self.secrets):
            title = ""
        return site_name(self.frame.url, title)

    def current_frame(self):
        """The frame that holds the login fields, else the embedded area the planner chose."""
        frame = form_frame(self.page)
        if frame == self.page and self.entered and not self.entered.is_detached():
            return self.entered
        return frame

    def sync_document(self, meta):
        current = meta.get("document_id")
        if current != self.document_id:
            self.document_id = current
            self.filled.clear()

    def remember(self, element, key=""):
        # Fast-path fills may already have completed part of the eventual successful route.
        meta = login_controls.probe(element)
        if not isinstance(meta, dict):
            return
        self.sync_document(meta)
        login_controls.guard(meta, self.value, self.filled, key)
        if not key:
            login_controls.click_kind(meta, self.method, self.filled)
        step = dict(method=self.method, action="fill" if key else "click", selector=meta["selector"])
        if key:
            step["field_key"] = key
        private_trace.login(step["action"], self.method, key, meta.get("text", ""))
        self.steps.append(step)

    def capture(self, dialog):
        self.feedback.capture(dialog)

    def problem(self):
        issue = self.feedback.problem()
        if issue:
            private_trace.login("click", self.method, issue=issue)
        if issue == "account":
            self.site.stop_password()
            self.site.ended = "password_limit"
            raise login_sms.ac.AuthChallengeError("本次登录已结束。")
        return issue

    def check(self):
        self.site.check_page(self.page)
        if self.site.check_page(self.frame) != self.value:
            raise UntrustedRedirect(self.frame.url)

    def near(self, selector, extra=None):
        matches = self.frame.locator(selector)
        if extra and extra != selector:
            matches = matches.or_(self.frame.locator(extra))
        if not matches.count():
            return None
        scores = matches.evaluate_all(_RANK, [self.anchor, _NAVIGATION])
        return matches.nth(min(scores)[2]) if scores else None

    def tab(self, name):
        if sel := self.selectors.get(name + "_tab"):
            self.check()
            fields = self.frame.locator("input[type=password]:visible" if name == "password" else _SMS_FIELD)
            if not fields.count():
                fields = self.frame.locator("input[type=password]:visible, input[type=tel]:visible, "
                                            "input[placeholder*='手机']:visible, #phone:visible")
            self.anchor = fields.first.element_handle(timeout=3000) if fields.count() else None
            tab = self.near(sel)
            if tab is None:
                return
            button = control(tab, in_form=True)
            self.remember(button)
            button.click(timeout=3000)
            self.page.wait_for_timeout(350)

    def locate(self, key, fallback):
        self.check()
        for selector in (fallback, self.selectors.get(key)):
            if selector and (loc := self.frame.locator(selector).first).count():
                return loc
        if key in {"account_input", "password_input"}:
            return aph.smart_locate(self.frame, channel=self.site.channel, field_key="login_" + key,
                                    description="登录输入框", selectors=[fallback], env=dict(self.env, AI_PAGE_HELPER="off"))[0]
        return None

    def fill(self, loc, value, key):
        self.check()
        self.secrets.add(value)
        element = loc.element_handle(timeout=3000)
        self.remember(element, key)
        self.site.fill_element(self.page, element, value, checked=self.site.check_page(self.page),
                               password=key in ("account", "password"), expected=self.value)
        self.filled.add(key)
        if key == "picture_code":
            self.picture_field = element

    def slider(self):
        self.check()
        return slider_solver.solve_slider(self.frame, session_mgr=self.mgr, channel=self.site.channel,
                                          env=self.env, near=self.near)["status"] == "solved"

    def confirm_registration(self):
        if not AUTO_REGISTER.search(login_controls.compact(body(self.frame))):
            return
        choices = self.site.registration_choices
        if self.value not in choices and self.site.interactive:
            choices[self.value] = False
            store = login_sms.ac.AuthChallengeStore()
            question = f"{self.label}提示未注册的手机号登录时会自动注册。允许继续发送验证码并登录吗？请回复“同意注册”或“取消”。"
            item = store.create_challenge(channel=self.site.channel, kind="user_choice", prompt=question,
                                          ttl_seconds=self.site.timeout)
            self.send(question)
            reply = store.wait_for_code(item["challenge_id"], timeout_seconds=self.site.timeout)
            choices[self.value] = reply.strip() == "同意注册"
        if not choices.get(self.value):
            raise login_sms.ac.AuthChallengeError("未获自动注册许可。")
        self.check()

    def click(self, button, *, sending=False):
        self.slider()
        self.check()
        button = control(button, sms=sending, in_form=True)
        self.remember(button)
        self.check()
        if sending:
            self.site.request_sms()
        self.feedback.before(self.page, self.frame, button)
        if not sending and self.filled.intersection({"password", "sms_code"}):
            self.start_submission("password" if "password" in self.filled else "sms", self.check)
        since = time.time_ns() // 1000000
        button.click(timeout=4000)
        self.submitted = not sending and bool(self.filled.intersection({"password", "sms_code"}))
        self.page.wait_for_timeout(250 if self.submitted else 500)
        if origin(self.frame.url) == self.value:
            self.slider()
        if sending:
            self.page.wait_for_timeout(500)
        return since

    def verify_done(self):
        # Only a real submission allows a fresh-page probe or a storage comparison.
        import portal_takeover
        if self.submission:
            self.submitted = True
            unproven = portal_takeover.confirm_session(self.page, self.site.requested_url)
            self.confirmed = not unproven
            private_trace.login("wait", self.method, issue=unproven)
        elif portal_takeover._state(self.page, landing=True) == "clear":
            portal_takeover.reveal_menu(self.page)
            self.check()

    def before_submission(self, method=None):
        import portal_takeover
        self.submission = portal_takeover.Submission(self.page, method or self.method)
        self.submitted_at, self.confirmed = time.monotonic(), False
        self.settle_until = self.submitted_at + 20

    def start_submission(self, method, verify):
        if method == "password":
            self.site.submitted_password()
            if self.site.password_sms:
                self.sms_window.open(self, body(self.frame), password=True)
        verify()
        self.before_submission(method)
        if method == "password":
            self.sms_window.mark_submission()

    def rebind(self):
        self.site.check_page(self.page)
        frame = self.current_frame()
        value = self.site.check_page(frame)
        changed = frame != self.frame or value != self.value
        if changed:
            same_account = self.site.bound(self.value) and self.site.bound(value)
            self.frame, self.value = frame, value
            self.label = self.safe_label()
            self.user, self.pwd, self.phone = self.site.credentials(value)
            self.filled.clear()
            self.code = ""
            self.selectors = {}
            if not same_account or not self.submission:
                self.sms_window.close()
        self.check()
        return changed

    def consume_submission(self):
        self.submitted = False

    def result(self, seconds=5, *, qr=False, deadline=float("inf")):
        ticks = int(seconds * 4)
        for _ in range(max(ticks, 81)):
            self.site.check_page(self.page)
            if self.frame == self.page or not self.frame.is_detached():
                self.site.check_page(self.frame)
            state = self.examine(qr)
            if state not in ("", "loading"):
                return "" if state == "second_factor" else state
            if state == "loading":
                left = min(deadline, self.settle_until) - time.monotonic()
                if left <= 0:
                    break
                self.page.wait_for_timeout(min(250, left * 1000))
                continue
            if ticks <= 1:
                break
            ticks -= 1
            self.page.wait_for_timeout(250)
        return ""

    def examine(self, qr):
        if not qr and (problem := self.problem()):
            return self.refused(problem)
        kind = self.inspect_submission() if self.submission else ""
        if self.verified(kind):
            self.sms_window.close()
            return "ok"
        if qr or kind == "second_factor":
            return "" if qr else kind
        quiet = login_feedback.silent(self, kind)
        if quiet == "silent":
            private_trace.login("click", self.method, issue=quiet)
            return self.refused(quiet)
        return "loading" if "loading" in (kind, quiet) else ""

    def refused(self, problem):
        self.submitted = False
        self.submission = None
        self.sms_window.close()
        self.feedback.reset()
        return problem

    def inspect_submission(self):
        kind = login_feedback.snapshot(self)
        private_trace.login_page(self.site, kind, self.frame.url)
        return kind

    def verified(self, kind):
        if self.confirmed:
            return True
        adapter = getattr(self.site, "adapter", None)
        if ((self.submitted or self.submission) and origin(self.page.url) == origin(self.site.requested_url)
                and callable(getattr(adapter, "_is_logged_in_page", None)) and adapter._is_logged_in_page(self.page) is True):
            return True
        if kind in login_feedback.CHALLENGE_KINDS or kind == "loading":
            return self.success(self.page)
        if not self.submitted and self.success(self.page):
            return True
        if self.submission and self.submission.proven(self):
            return True
        return self.submitted and self.success(self.page, self.site.requested_url, submitted=True,
                                               check_page=self.site.check_page, on_probe=self.consume_submission)

    def submit(self, field):
        self.check()
        self.anchor = field.element_handle(timeout=3000)
        btn = self.near("input[type=submit][value*='登录']:visible, " + aph.LOGIN_BUTTON,
                        self.selectors.get("submit_btn"))
        if btn is not None:
            self.click(btn)
        return self.result()

    def captcha(self, sms=False, attempt=1):
        selector = _PICTURE if sms else self.selectors.get("captcha_input", _CODE)
        loc = self.frame.locator(selector).first
        if not loc.count():
            return attempt == 1 or self.site.ambiguous_retry is True
        code = self.picture(loc, self.method)
        if code:
            self.fill(loc, code, "picture_code")
        return bool(code)

    def refresh_picture(self, field, key):
        image = aph.find_nearby_captcha_image(self.frame, input_locator=field, trigger_focus=False)
        if image is None:
            return False
        self.check()
        previous = self.last_picture.get(key)
        if previous:
            self.page.wait_for_timeout(300)
            if pixels(image) != previous:
                return True
        target = image.element_handle(timeout=3000)
        login_controls.guard(login_controls.probe(target), self.value, self.filled)
        target.click(timeout=3000)
        for _ in range(10):
            self.page.wait_for_timeout(200)
            self.check()
            if not previous or pixels(image) != previous:
                return True
        return False

    def picture(self, field, method, *, pause=None):
        key = (self.value, method)
        while self.pictures.get(key, 0) < (3 if method == "password" else 2):
            self.check()
            attempt = self.pictures.get(key, 0) + 1
            fresh = attempt == 1 or self.refresh_picture(field, key)
            self.pictures[key] = attempt
            interactive = self.site.interactive and attempt == 2
            if not fresh:
                return ""
            if attempt > 1 and self.on_picture_change:
                self.on_picture_change()
            code = self.graphic(self.frame, self.mgr, site=self.site.channel, site_label=self.label,
                                input_locator=field, attempt=attempt, fresh_image=True,
                                allow_human_fallback=interactive, notify_photo_fn=self.photo,
                                timeout_seconds=self.site.timeout, pause=pause,
                                remember_image=lambda pixels: self.last_picture.update({key: hashlib.sha256(pixels).digest()}))
            if code:
                return code
        return ""

    def password(self):
        if self.site.password_attempted is True or not (self.user and self.pwd):
            return ""
        self.feedback.reset()
        self.method = "password"
        self.tab("password")
        account = self.locate("account_input", "input[placeholder*='账号']:visible, input[placeholder*='用户名']:visible")
        password = self.locate("password_input", "input[type='password']:visible")
        if account is None or password is None:
            return ""
        result = ""
        for attempt in (1, 2, 3):
            self.fill(account, self.user, "account")
            self.fill(password, self.pwd, "password")
            if not self.captcha(attempt=attempt):
                break
            result = self.submit(password)
            if result not in ("wrong", "ambiguous", "silent") or not self.site.retry_password(result):
                break
            self.filled.discard("picture_code")
        return result

    def receive(self, reply, since, words):
        if callable(reply):
            return login_sms.wait(reply, since, words, self.env, self.label, self.send, self.site.timeout)
        if words and sms_relay.is_sms_relay_configured(self.env, autonomous=True):
            return sms_relay.poll_sms_otp(self.site.account, since_ms=since, keywords=words,
                                          timeout_seconds=min(self.site.timeout, 58), env=self.env,
                                          extract=sms_relay.unique_login_code)
        return None

    def sms_once(self, phone):
        if self.method != "sms":
            self.steps.clear()
            self.method = "sms"
        self.filled.discard("password")
        self.fill(phone, self.phone, "phone")
        field = self.frame.locator(_SMS_FIELD)
        self.anchor = (field.first if field.count() else phone).element_handle(timeout=3000)
        send = self.near("#codeBtn:visible, " + aph.SMS_BUTTON, self.selectors.get("sms_send_btn"))
        if send is None:
            return ""
        if not self.captcha(sms=True):
            return ""
        self.confirm_registration()
        words = login_sms.keywords(self.value, self.label, body(self.frame))
        with login_sms.receiving(self.site, self.label, words, self.env) as reply:
            since = self.click(send, sending=True)
            self.check()
            if problem := self.problem():
                return problem
            code = self.receive(reply, since, words)
        self.switch_qr = code == "__SWITCH_QR__"
        if not code or self.switch_qr:
            return ""
        self.secrets.add(code)
        self.code = code
        field = self.locate("sms_input", _SMS_FIELD)
        if field is None:
            return ""
        login_sms.close_notice(self, field)
        self.fill(field, code, "sms_code")
        result = self.submit(field)
        if result in {"wrong", "frequent", "register"}:
            self.label = self.safe_label()
        self.steps, self.method, self.code = [], "", ""
        return result

    def sms(self):
        if not self.site.interactive and not sms_relay.is_sms_relay_configured(self.env):
            return ""
        if not self.phone or not self.site.remaining_sms:
            return ""
        if self.selectors.get("sms_tab"):
            self.method = "sms"
            self.steps.clear()
        self.feedback.reset()
        self.tab("sms")
        for attempt in range(2):
            phone = self.locate("phone_input", "#phone:visible, input[type=tel]:visible, input[placeholder*='手机']:visible")
            if phone is None:
                return ""
            result = self.sms_once(phone)
            if result not in {"frequent", "wrong"} or attempt:
                return result
            self.filled.discard("picture_code")
            self.feedback.reset()
            self.page.wait_for_timeout(1200)

    def qr(self):
        import session_manager
        self.tab("qr")
        self.check()
        shot = session_manager.capture_qr_code(self.frame, channel=self.site.channel, session_mgr=self.mgr)
        if not shot and self.site.channel == "petition_guangdong":
            from adapters.petition import PetitionAdapter
            self.check()
            target = PetitionAdapter._find_guangdong_qr_locator(self.frame)
            if target is not None:
                shot = self.mgr.artifact_path(self.site.channel, "qr_login")
                target.screenshot(path=str(shot))
        if shot:
            self.check()
            self.photo(shot, f"请扫码登录{self.label}，我会接着办。")
            return self.result(min(180, self.site.timeout), qr=True)
        return ""


def inspect_patterns(frame, site, env):
    """Leave the live page available to the planner if pattern inspection fails."""
    try:
        return aph.inspect_login_page_with_ai(frame, channel=site.channel, portal_url=frame.url,
                                              env=dict(env, AI_PAGE_HELPER="off")) or {}
    except UntrustedRedirect:
        raise
    except Exception:
        private_trace.login("wait", refused="unavailable")
        return {}


def run_checked(form, run, replay, mode, adaptive):
    """A permitted callback must finish in the same context as its submission."""
    try:
        try:
            return run(form, replay, mode)
        except UntrustedRedirect:
            if not form.submission:
                raise
            form.rebind()
            if form.result(.25) == "ok":
                return form.submission.method
            return adaptive(form)[0] if mode == "auto" else ""
    finally:
        form.sms_window.close()
