"""Bounded login actions for the existing web agent. All values stay on the host."""
import hashlib
import json
import re
import time

import ai_page_helper as aph
import auth_challenge as ac
import login_controls as controls
from login_controls import TARGETED, Unsafe, rejection
import login_forms
import login_observation as vision
from login_observation import explain
from login_sites import UntrustedRedirect, origin
import login_sms
import private_trace
from portal_takeover import unavailable
import slider_solver
import sms_relay

CACHE = "login_steps"
LIMIT = 15


def cache_key(value):
    return "login_" + hashlib.sha256(value.encode()).hexdigest()


def learned(value):
    if not isinstance(value, str):
        return []
    try:
        steps = json.loads(aph.load_learned_selector(cache_key(value), CACHE) or "[]")
        return steps[:LIMIT] if isinstance(steps, list) else []
    except ValueError:
        return []


def replay(step, targets):
    if not isinstance(step, dict):
        return None
    for idx, (_, meta) in targets.items():
        if meta["selector"] == step.get("selector"):
            return dict({k: v for k, v in step.items() if k != "selector"}, target_id=idx)
    return None


class LoginLoop:
    def __init__(self, form):
        self.form = form
        self.site = form.site
        self.deadline = time.monotonic() + self.site.loop_seconds
        self.empty = 0
        self.ended = ""
        self.history = [dict(action=s["action"], field_key=s.get("field_key", ""), result="fast path")
                        for s in form.steps]
        self.seen = set()
        form.on_picture_change = self.seen.clear
        self.done_once = False
        self.stalls = 0
        self.route = [(form.value, s) for s in form.steps]
        self.cached = learned(form.value)
        self.back = []
        self.method = form.method
        if not getattr(form, "submission", None):
            form.feedback.reset()
        self.problem = self.note = ""
        self.rejections = []
        self.retry = self.owner_retried = self.slider_checked = False
        self.reloaded = getattr(self.site, "reloaded", False)

    @property
    def pending(self):
        return self.form.sms_window.pending

    def available(self, obs):
        f = self.form
        if f.submission and vision.kind(obs) == "second_factor":
            return "sms", login_sms.with_picture(f, "sms", ("sms_code",)) if self.pending or f.code else []
        has_password = f.user and f.pwd and not self.site.password_attempted
        hints = " ".join(str(e["text"]) + e["placeholder"] + e.get("wrapper", "") for e in obs["elements"])
        password_visible = any(e["type"] == "password" or re.search(r"(?:密码|账密)登录", controls.compact(e["text"]))
                               for e in obs["elements"])
        only_sms = not password_visible and re.search(r"短信|动态码|(?:发送|获取)(?:手机)?验证码", hints)
        if f.submission and (self.done_once or not only_sms):
            return f.submission.method, []
        if has_password and self.method != "sms" and not only_sms:
            return "password", ["account", "password", *login_sms.with_picture(f, "password")]
        return "sms", self.sms_keys(only_sms)

    def sms_keys(self, only_sms):
        f = self.form
        keys = login_sms.with_picture(f, "sms")
        if self.site.interactive or sms_relay.is_sms_relay_configured(f.env):
            if f.phone:
                keys.append("phone")
            if f.user and (not self.site.password_attempted or only_sms or self.pending):
                keys.append("account")
            if self.pending or f.code:
                keys.append("sms_code")
        return keys

    def receive(self):
        if self.pending:
            now = time.monotonic()
            try:
                code = self.form.receive(*self.pending)
            except sms_relay.SmsRelayError:
                code = None
            finally:
                self.deadline += time.monotonic() - now
                self.form.sms_window.close()
            if not code or code == "__SWITCH_QR__":
                if self.site.last_page == "second_factor":
                    self.ended = "owner_needed"
                    self.problem = "second_factor"
                self.form.switch_qr = True
                return ""
            self.form.secrets.add(code)
            self.form.code = code
        return self.form.code

    def value(self, key, handle):
        f = self.form
        if key == "sms_code":
            return self.receive()
        if key != "picture_code":
            return {"account": f.user, "password": f.pwd, "phone": f.phone}[key]
        return f.picture(handle, self.method, pause=self.pause)

    def pause(self, seconds):
        self.deadline += seconds

    def verify(self, handle, meta, key=""):
        f = self.form
        f.check()
        owner = handle.owner_frame()
        if owner != getattr(f.frame, "main_frame", f.frame) or self.site.check_page(owner) != f.value:
            raise Unsafe("登录页面已切换")
        if not vision.frame_visible(f, handle):
            raise Unsafe("登录区域已被遮挡")
        current = handle.evaluate(controls.PROBE)
        f.sync_document(current)
        controls.guard(current, f.value, f.filled, key)
        # A ticking counter or layout shift elsewhere in the form must not stale the pinned control.
        stable = set(meta) - {"near", "rect"}
        if any(controls.steady(k, current.get(k)) != controls.steady(k, meta[k]) for k in stable) or time.monotonic() >= self.deadline:
            raise Unsafe("控件已变化，请重新选择")

    def fill(self, handle, meta, key):
        f = self.form
        value = self.value(key, handle)
        if not value:
            raise Unsafe("没有可用的验证码，请换一种方式")
        f.secrets.add(value)
        self.verify(handle, meta, key)
        self.site.fill_element(f.page, handle, value, checked=self.site.check_page(f.page),
                               password=key in ("password", "account"), expected=f.value)
        f.filled.add(key)
        if key == "picture_code":
            f.picture_field = handle
        self.seen.clear()
        if key in ("phone", "sms_code"):
            self.method = "sms"
        elif key == "password":
            self.method = "password"

    def classify(self, meta):
        kind = controls.click_kind(meta, self.method, self.form.filled)
        return self.advance_kind(meta) if kind == "advance" else kind

    def click(self, handle, meta):
        f = self.form
        kind = self.classify(meta)
        if kind in ("password", "send", "submit"):
            f.anchor = handle
            if f.slider():
                self.verify(handle, meta)
                if self.classify(meta) != kind:
                    raise Unsafe("滑块验证后页面已变化")
        if kind == "password":
            if self.method != "password" or self.site.password_attempted:
                self.ended = "password_limit"
                raise Unsafe("密码登录已尝试")
            if self.site.need_picture and "picture_code" not in f.filled:
                raise Unsafe("请先填写新的图形码")
        elif kind == "send":
            if "password" in f.filled:
                raise Unsafe("请先切换短信方式")
            if self.site.need_picture and "picture_code" not in f.filled:
                raise Unsafe("请先填写新的图形码")
            f.sms_window.request(f, lambda: self.verify(handle, meta))
        try:
            self.follow(handle, kind, meta)
        except Exception:
            f.feedback.reset()
            if kind in ("send", "password"):
                self.form.sms_window.close()
            raise
        self.clicked(kind, meta)

    def clicked(self, kind, meta):
        if kind == "send" or (kind == "switch" and re.search("短信|手机|验证码", meta["text"])):
            self.method = "sms"
        elif kind == "switch" and re.search("密码|账密", meta["text"]):
            self.method = "password"
        if kind in ("password", "submit"):
            self.form.submitted = True

    def advance_kind(self, meta):
        f = self.form
        if meta["password"] or ("password" in f.filled and self.method == "password"):
            return "password"
        if self.method == "sms" and f.filled.intersection({"phone", "account"}) and "sms_code" not in f.filled:
            if self.pending or f.code:
                raise Unsafe("请先填写已请求的短信验证码")
            return "send"
        return "submit" if "sms_code" in f.filled else "entry"

    def follow(self, handle, kind, meta):
        f = self.form
        before = len(f.page.context.pages)
        previous = f.page.url
        if kind in ("send", "password", "submit"):
            f.feedback.before(f.page, f.frame, handle)
        else:
            f.feedback.reset()
        if kind in ("password", "submit"):
            f.start_submission(self.method, lambda: self.verify(handle, meta))
        handle.click(timeout=3000)
        f.page.wait_for_timeout(250 if kind in ("password", "submit") else 400)
        if len(f.page.context.pages) > before:
            f.page = f.page.context.pages[-1]
            f.entered = None
            f.page.on("dialog", f.capture)
            f.page.wait_for_load_state("domcontentloaded", timeout=4000)
            self.back.clear()
        elif previous != f.page.url and origin(previous) == origin(f.page.url):
            self.back.append(previous)

    def act(self, plan, targets):
        f = self.form
        act = plan["action"]
        f.check()
        if act == "wait":
            f.page.wait_for_timeout(900)
        elif act == "scroll":
            f.frame.evaluate("() => window.scrollBy(0, innerHeight * .75)")
        elif act == "back":
            if not self.back or origin(self.back.pop()) != f.value:
                raise Unsafe("没有可返回的同站登录页面")
            f.page.go_back(wait_until="domcontentloaded", timeout=3500)
        elif act in TARGETED:
            handle, meta = targets[plan["target_id"]]
            self.verify(handle, meta, plan.get("field_key", ""))
            if act == "click":
                self.click(handle, meta)
            elif act == "fill":
                self.fill(handle, meta, plan["field_key"])
            elif meta["slider"]:
                self.slider_checked = True
                slider_solver.solve_pinned(f.frame, handle, f.mgr, self.site.channel, f.env, f.check)
            else:
                raise Unsafe("请选择滑块控件")
        if not f.submitted:
            f.page.wait_for_timeout(250)

    def refresh(self):
        f = self.form
        if f.rebind():
            self.method = f.submission.method if f.submission else ""
            self.cached = learned(f.value)
            self.back.clear()

    def miss(self):
        if self.cached:
            self.note = ""
            key = cache_key(self.form.value)
            steps = learned(self.form.value)
            prefix = steps[:-len(self.cached)]
            if aph.record_learned_selector_miss(key, CACHE) and prefix:
                aph.save_learned_selector(key, CACHE, json.dumps(prefix))
            self.cached.clear()

    def choose(self, obs, targets):
        method, keys = self.available(obs)
        if self.cached:
            plan = replay(self.cached[0], targets)
            if not rejection(plan, keys, targets):
                return plan
            self.miss()
        return vision.decide(self.form, obs, self.history, method, keys,
                             self.deadline - time.monotonic(), self.stalls >= 2, self.retry)

    def challenge_plan(self, reason, obs, targets):
        for idx, (_, meta) in targets.items():
            if meta["slider"] and meta["active"] and not self.tried(obs, "drag", idx):
                return dict(action="drag", method=self.method, target_id=idx)
            if ((not meta["filled"] or self.site.need_picture) and controls.field_allowed(meta, "picture_code")
                    and login_sms.can_picture(self.form, self.method or "sms")
                    and re.search("图形|图片|图中|算式|计算|结果|等于|加减|看不清|captcha", meta.get("own", meta["signals"]) or reason, re.I)
                    and not self.tried(obs, "fill", idx, "picture_code")):
                return dict(action="fill", method=self.method, target_id=idx, field_key="picture_code")

    def owner_plan(self, plan, obs, targets):
        reason = plan["reason"]
        if alternative := self.challenge_plan(reason, obs, targets):
            return alternative
        if re.search("滑块|拖动|slider", reason, re.I) and not self.slider_checked:
            self.slider_checked = True
            try:
                if self.form.slider():
                    self.history.append({"result": "滑块已通过，请继续登录"})
                    return None
            except (UntrustedRedirect, ac.AuthChallengeError):
                raise
            except Exception:
                pass
        if re.search("选|身份|用户类型|个人|自然人|法人", reason) and re.search(
                "个人|自然人", reason + obs["body_text"] + "".join(e["text"] for e in obs["elements"])):
            self.history.append({"result": "本人是自然人，直接选个人、自然人或个人用户。无效时试另一个。"})
            return None
        if not self.owner_retried:
            self.history.append({"result": "try another control or method，换个控件或方法再试。"})
            self.owner_retried = True
        else:
            self.note = explain(reason, obs)
        return None

    def tried(self, obs, action, idx, key=None):
        return (vision.fingerprint(obs), action, idx, key) in self.seen

    def complete(self, plan, obs, targets):
        f = self.form
        if not (self.site.need_picture or f.submission):
            return
        if plan["action"] not in ("click", "fill"):
            return
        handle, meta = targets[plan["target_id"]]
        if plan["action"] == "click":
            self.verify(handle, meta)
            kind = self.classify(meta)
            if kind in ("password", "send") and self.site.need_picture and "picture_code" not in f.filled:
                self.fill_picture(targets)
            if kind != "send":
                return
        elif plan["field_key"] != "sms_code":
            return
        else:
            self.verify(handle, meta, "sms_code")
        if f.submission and self.site.last_page == "second_factor":
            login_sms.factor_plan(f, plan, obs, targets)

    def fill_picture(self, targets):
        matches = [(h, m) for h, m in targets.values() if controls.field_allowed(m, "picture_code")
                   and re.search("验证|校验|图形|图片|图中|算式|计算|结果|captcha|code", m["signals"], re.I)]
        if len(matches) > 1:
            matches = [(h, m) for h, m in matches if re.search("图形|图片|图中|算式|计算|结果|image|pic", m["signals"], re.I)]
        if len(matches) != 1:
            raise Unsafe("请先填写新的图形码")
        handle, meta = matches[0]
        self.verify(handle, meta, "picture_code")
        private_trace.login("fill", self.method, "picture_code")
        self.fill(handle, meta, "picture_code")
        self.route.append((self.form.value, dict(action="fill", method=self.method,
                                                selector=meta["selector"], field_key="picture_code")))

    def step(self, plan, obs, targets):
        method, keys = self.available(obs)
        if reason := rejection(plan, keys, targets):
            private_trace.login(plan.get("action") if isinstance(plan, dict) else "", method, refused="invalid_plan")
            self.history.append({"result": reason})
            return False
        plan["method"] = self.method = method
        action = plan["action"]
        if action == "done":
            private_trace.login(action, method, refused="unverified")
            if self.done_once:
                self.problem = "unverified"
            else:
                self.form.verify_done()
            self.done_once = True
            self.history.append({"result": "尚未核实登录。请确认登录入口已消失，并指出个人菜单或退出入口，不要再提交或切换短信。"})
            return False
        if action == "needs_owner":
            private_trace.login(action, method)
            alternative = self.owner_plan(plan, obs, targets)
            if not alternative:
                return False
            plan.clear()
            plan.update(alternative)
            action = plan["action"]
        signature = None
        try:
            if "x" in plan:
                self.form.check()
                vision.pin_point(self.form, plan, targets)
            self.complete(plan, obs, targets)
            signature = (vision.fingerprint(obs), plan["action"], plan.get("target_id"), plan.get("field_key"))
            if signature in self.seen or (self.stalls >= 2 and action == "wait"):
                raise Unsafe("操作重复或无变化，choose another way")
            self.seen.add(signature)
            meta = targets.get(plan.get("target_id"), (None, {}))[1]
            private_trace.login(plan["action"], method, plan.get("field_key"), meta.get("text"))
            self.act(plan, targets)
            plan["method"] = self.method
            return True
        except Unsafe as exc:
            private_trace.login(action, method, refused="duplicate" if "重复" in str(exc) else "guard")
            self.history.append({"result": "refused: " + str(exc)})
        except (UntrustedRedirect, ac.AuthChallengeError):
            self.seen.discard(signature)
            raise
        except Exception:
            self.seen.discard(signature)
            private_trace.login(action, method, refused="unavailable")
            self.history.append({"result": "failed，控件不可操作，请换一个或稍后重试"})
        return False

    def record(self, plan, targets, changed, value):
        self.history.append(dict(plan, result="changed" if changed else "no change"))
        self.stalls = 0 if changed else self.stalls + 1
        if not changed and not (self.pending and plan["action"] == "click"):
            self.miss()
            return
        if self.cached and value == self.form.value:
            self.cached.pop(0)
        if plan["action"] in TARGETED:
            meta = targets[plan["target_id"]][1]
            saved = dict(plan, selector=meta["selector"])
            del saved["target_id"]
            self.route.append((value, saved))

    def save(self):
        for value in {v for v, _ in self.route}:
            steps = [s for v, s in self.route if v == value]
            try:
                aph.save_learned_selector(cache_key(value), CACHE, json.dumps(steps))
            except OSError:
                pass

    def password_feedback(self, issue):
        f = self.form
        if not issue or not self.site.password_attempted:
            return
        if self.site.retry_password(issue):
            f.filled.discard("picture_code")
            self.history.append({"result": "请重新填写新的图形码后再登录"})
        else:
            self.history.append({"result": "请停止密码登录，换一种方式"})

    def outcome(self):
        result = self.form.result(.25, deadline=self.deadline)
        if result == "ok":
            return True
        if not result:
            return False
        self.seen.clear()
        if self.method == "password":
            self.password_feedback(result)
        else:
            login_sms.retry_sms_picture(self, result)
        return False

    def feedback(self, acted):
        self.retry = False
        if acted:
            self.rejections.clear()
            return
        self.site.loop_rejected += 1
        self.rejections.append({"result": self.history[-1]["result"]})
        if len(self.rejections) == 3:
            self.history = self.rejections
            self.rejections = []
            self.retry = True

    def cycle(self, plan, obs, targets):
        f = self.form
        value = f.value
        acted = self.step(plan, obs, targets)
        self.feedback(acted)
        if not acted:
            self.miss()
            if self.note or self.ended or self.problem == "unverified":
                return "", None
        self.refresh()
        if self.outcome():
            if acted:
                self.record(plan, targets, True, value)
            self.save()
            return self.method or "persistent_profile", None
        new, nodes = self.observe()
        if acted:
            self.record(plan, targets, plan["action"] == "fill" or vision.fingerprint(obs) != vision.fingerprint(new), value)
        return "", (new, nodes)

    def observe(self):
        f = self.form
        obs, targets = vision.view(f)
        if f.submission or self.reloaded or not unavailable(obs["body_text"]):
            return obs, targets
        if targets and not obs["body_text"].strip():
            return obs, targets
        f.page.wait_for_timeout(1200)
        self.refresh()
        obs, targets = vision.view(f)
        if unavailable(obs["body_text"]) and (obs["body_text"].strip() or not targets):
            self.reloaded = True
            f.page.reload(wait_until="domcontentloaded", timeout=10000)
            f.page.wait_for_timeout(750)
            self.refresh()
            return vision.view(f)
        return obs, targets

    def limit(self):
        if time.monotonic() >= self.deadline:
            return "time"
        if self.empty >= 3:
            return "planner_unavailable"
        if self.site.loop_rejected >= 6:
            return "rejected"
        if self.site.loop_steps >= LIMIT:
            return "steps"
        return self.ended

    def turn(self, obs, targets):
        f = self.form
        kind = vision.kind(obs)
        private_trace.login_page(self.site, kind, f.frame.url)
        if f.submission and kind == "second_factor":
            f.filled.difference_update({"account", "password", "picture_code"})
        self.site.loop_steps += 1
        plan = self.choose(obs, targets)
        if time.monotonic() >= self.deadline:
            private_trace.login("planner", refused="unavailable")
            return "", None
        if plan is None:
            self.empty += 1
            private_trace.login("planner", refused="unavailable")
            if self.limit():
                return "", None
            f.page.wait_for_timeout(min(350, max(0, int((self.deadline - time.monotonic()) * 1000))))
            return "", None
        self.empty = 0
        return self.cycle(plan, obs, targets)

    def drive(self):
        following = None
        while not self.limit():
            try:
                if following is None:
                    self.refresh()
                if self.outcome():
                    self.save()
                    return self.method or "persistent_profile"
                if following is None:
                    following = self.observe()
                if self.limit():
                    break
                method, following = self.turn(*following)
                if method:
                    return method
                if self.note or self.problem == "unverified":
                    self.ended = "owner_needed" if self.note else "rejected"
                    break
            except ac.AuthChallengeError:
                raise
            except Exception:
                private_trace.login("wait", refused="navigation")
                self.history.append({"result": "页面正在变化，请重新选择"})
                self.miss()
                self.form.page.wait_for_timeout(500)
                following = None
                self.site.loop_rejected += 1
        return ""

    def run(self):
        f = self.form
        self.deadline = time.monotonic() + self.site.loop_seconds
        try:
            method = self.drive()
            self.ended = "signed" if method else self.limit()
            return method
        except ac.AuthChallengeError:
            self.ended = self.site.ended or "owner_needed"
            private_trace.login("wait", refused="challenge")
            raise
        except Exception:
            private_trace.login("wait", refused="unavailable")
            raise
        finally:
            self.site.loop_seconds = max(0, self.deadline - time.monotonic())
            private_trace.login_end(self.site, self.ended or "rejected")
            f.sms_window.close()
