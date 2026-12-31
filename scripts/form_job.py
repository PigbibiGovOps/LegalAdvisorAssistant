"""One browser job. The replay journal and field values live only for this run."""
import re
import time

import form_calendar
import form_review
import form_controls as dom
from form_binding import bind, exact, field_item, normalized, rebind
import turn_guard
from form_feedback import Feedback, question
from login_permissions import origin
from web_agent_targets import observed_target, _resolve_click

FIELDS = {"fill", "check", "select", "upload"}
NEXT = {"下一步", "下一页", "继续填写", "保存并下一步", "继续", "Next"}
DRAFT = dom.DRAFT
_LOGIN = re.compile(r"请先登[录陆]|请重新登[录陆]|(?:登录|会话|身份验证)(?:状态|信息)?(?:已)?(?:过期|超时|失效)|登录已退出|session expired", re.I)
_KEEP = """() => {
    if (!window.__formPulse) window.__formPulse = setInterval(() => {
        if (document.visibilityState === 'visible')
            fetch('/', {method:'HEAD',credentials:'same-origin',redirect:'error',cache:'no-store'}).catch(()=>{});
    }, 60000);
}"""


def signed_out(obs):
    if _LOGIN.search(obs.get("body_text", "") + obs.get("modal_text", "")):
        return True
    login = re.search(r"登[录陆]|sign in|log in", obs.get("body_text", ""), re.I)
    return bool(login and (re.search(r"/(?:login|signin|sso)\b", obs.get("url", ""), re.I) or any(
        el.get("type") == "password" or "验证码" in el.get("placeholder", "") for el in obs["elements"])))


def authenticate(runner, page, url):
    import portal_login as login
    if login.channel_login.disabled.get():
        return False
    env = dict(runner.env)
    interactive = bool(runner.notify_text_fn) and not login.sr.is_autonomous_mode(env)
    send = runner.notify_text_fn or (lambda *_a, **_k: None)
    photo = runner.notify_photo_fn or (lambda *_a, **_k: None)
    result = login.smart_login_url(runner.channel, url, current=page, env=env,
                                   session_mgr=getattr(runner, "session_mgr", None),
                                   allow_human_fallback=interactive, allow_web_takeover=False,
                                   notify_text_fn=send, notify_photo_fn=photo)
    return result.get("status") == "AUTH_OK"


def label(item):
    return (item.get("text") or item.get("aria") or item.get("placeholder") or "").strip()


def ready(obs):
    return [e for e in obs["elements"] if not obs["has_modal"] or e.get("in_modal")]


def still_next(handle, policy):
    try:
        return dom.live(handle) and dom.context(handle).get("text") in NEXT and dom.safe(handle, policy)
    except Exception:
        return False


def draft(page, obs, policy):
    candidates = [e for e in ready(obs) if label(e) in DRAFT]
    if len(candidates) != 1:
        return
    el = candidates[0]
    node, ctx, _ = _resolve_click(page, el, {})
    if not node or ctx.get("text") not in DRAFT or ctx.get("type") in ("submit", "image"):
        return
    if any(s not in DRAFT for s in ctx.get("ancestor_labels", [])):
        return
    if not dom.safe(node, policy):
        return
    node.click(timeout=1800)
    page.wait_for_timeout(300)


def field(page, policy, item, plan, values, uploads):
    import web_agent_runner as web
    if not item or plan.get("action") not in FIELDS:
        return False
    node = item.get("_node")
    if not node:
        node = web._resolve_target_locator(page, item, plan)
    if node is None:
        return False
    target = item
    if item.get("_node"):
        if plan["action"] == "upload" and item.get("type") != "file":
            cls_txt = f"{item.get('cls') or ''} {item.get('text') or ''} {item.get('aria') or ''}".lower()
            is_upload_trigger = item.get("tag") in {"button", "uni-view", "uni-button", "div", "span", "a"} and any(
                tok in cls_txt for tok in ("upload", "file", "add", "picker", "上传", "添加", "选择文件", "附件")
            )
            if not is_upload_trigger:
                return False
        if not dom.live(node) and plan["action"] != "check":
            return False
        target = dict(item, **dom.context(node))
    gate = policy.evaluate(plan, target_el=target, upload_map=uploads)
    if gate["decision"] != "allow":
        raise PermissionError(gate["reason"])
    return operate(web, page, policy, item, target, plan, node, values, uploads)


def operate(web, page, policy, item, target, plan, node, values, uploads):
    action = plan["action"]
    value = str(values.get(plan.get("field_key"), plan.get("value", "")))
    if target.get("choice"):
        if action == "select" and item.get("text") != value:
            return False
        return action in ("select", "check") and dom.choose(page, node, policy, item)
    handled = special_field(page, node, item, value, policy, action)
    if handled is not None:
        return handled
    if action == "select" and item.get("tag") != "select":
        return dom.select(page, node, value, policy, item)
    if action == "fill" and item.get("_node") and item.get("tag") not in {"input", "textarea"} and hasattr(node, "query_selector"):
        inner = node.query_selector("input, textarea")
        if inner is None:
            cls_probe = f"{item.get('cls') or ''} {target.get('cls') or ''}".lower()
            is_searchbar = "searchbar" in cls_probe or "search-bar" in cls_probe
            if not is_searchbar or target.get("type") in {"submit", "image"}:
                return False
            click_gate = policy.evaluate(
                {"action": "click", "target_label": label(target)},
                target_el=target,
                upload_map=uploads,
            )
            if click_gate["decision"] != "allow" or not dom.safe(node, policy):
                return False
            node.click(timeout=2000)
            page.wait_for_timeout(150)
            inner = node.query_selector("input, textarea")
        if inner is None:
            return False
        node = inner
    if action == "fill" and item.get("_node") and hasattr(node, "input_value"):
        try:
            if node.input_value() == value:
                return True
        except Exception:
            pass
    ok, _ = web._execute_atomic_action(page, plan, target, click_handle=node, field_values=values, upload_map=uploads)
    if ok and action == "fill" and item.get("_node") and hasattr(node, "input_value"):
        try:
            return bool(node.input_value().strip())
        except Exception:
            return False
    return ok


def special_field(page, node, item, value, policy, action):
    if action not in ("fill", "select") or not item.get("_node"):
        return None
    if item.get("readonly"):
        if form_calendar.parse(value):
            return form_calendar.pick(page, item, value, policy)
        if action == "fill":
            return False
    if node.evaluate(dom._SEARCH) is not True:
        return None
    if not value:
        return False
    node.fill(value, timeout=3000)
    return dom.suggest(page, node, value, policy)


def needs_login(job, obs):
    job.message = obs.get("modal_text") or obs.get("body_text", "")[:80]
    job.control = job.control or "登录"
    return dict(ok=False, status="AUTH_REQUIRED", confirmed=False, not_submitted=True,
                note="登录还没成功，申请表还没填完。", **job.details())


class Job(Feedback):
    def __init__(self, runner, page, url, policy, values, uploads):
        super().__init__(page)
        self.runner, self.page, self.policy = runner, page, policy
        self.url = url or getattr(page, "url", "")
        self.values, self.uploads = values, uploads
        self.history, self.current = [], []
        self.step_limit = self.retries = 0
        self.metrics = []
        self.start = time.monotonic()
        self.calls = 0
        self.saved = False
        self.advance = None
        self.observed = {"elements":[]}

    def view(self):
        from web_agent_runner import extract_page_elements_with_modal
        return extract_page_elements_with_modal(self.page)

    def recover(self, obs):
        if not signed_out(obs):
            return obs
        if self.retries >= 2 or not self.runner:
            return None
        self.retries += 1
        try:
            if not authenticate(self.runner, self.page, self.url):
                return None
            obs = self.view()
            journal = self.history + [(self.current, None)]
            if not self.resume_point(obs, journal) and not self.has_form(obs):
                self.page.goto(self.url, wait_until="domcontentloaded", timeout=20000)
                self.page.wait_for_timeout(400)
                obs = self.view()
        except Exception:
            return None
        try:
            restored = self.restore(obs, journal)
        except Exception:
            restored = None
        if restored is not None:
            return restored
        # A newly visible dialog or changed step needs a new plan, not another login.
        current = self.view()
        return current if self.has_form(current) else None

    def has_form(self, obs):
        if signed_out(obs) or origin(obs["url"]) != origin(self.url):
            return False
        return any(e.get("tag") in ("input","textarea","select") or e.get("type") in ("checkbox","radio")
                   or label(e) in NEXT | DRAFT for e in obs["elements"]) or obs.get("has_modal")

    def resume_point(self, obs, journal):
        if signed_out(obs) or origin(obs["url"]) != origin(self.url):
            return None
        for i, (entries, advance) in reversed(list(enumerate(journal))):
            if entries and all(exact(obs, key) for key, _ in entries):
                return (i, entries)
            if not entries and advance and exact(obs, advance):
                return (i, entries)
        return None

    def restore(self, obs, journal):
        start = self.resume_point(obs, journal)
        if not start:
            return None if signed_out(obs) or origin(obs["url"]) != origin(self.url) else obs
        for i, (entries, advance) in enumerate(journal[start[0]:], start[0]):
            for key, plan in entries:
                if not self.remaining() or not field(self.page, self.policy, exact(obs, key), plan, self.values, self.uploads):
                    return None
                obs = self.view()
                if signed_out(obs) or origin(obs["url"]) != origin(self.url):
                    return None
            if advance:
                if not form_review.replayed(self, obs, entries) or not self.forward(exact(obs, advance)):
                    # A restored consent can reopen a notice. Replan on that page
                    # without saving the identical draft or counting it twice.
                    self.current, self.history = entries, self.history[:i]
                    self.saved = True
                    self.calls = self.metrics[i]["calls"]
                    self.metrics = self.metrics[:i]
                    return self.view()
                obs = self.view()
                if signed_out(obs) or origin(obs["url"]) != origin(self.url):
                    return None
        return obs

    def forward(self, target):
        if not target or label(target) not in NEXT or not self.remaining():
            return False
        handle, ctx, _ = _resolve_click(self.page, target, {})
        if not handle or ctx["text"] not in NEXT or not dom.safe(handle, self.policy):
            return False

        def click():
            handle.click(timeout=2500)
            self.page.wait_for_timeout(400)
            return True, ""
        ok, _, progressed = self.changed(handle, True, click)
        return ok and progressed

    def start_page(self, obs, *, planner=True):
        form_review.first_seen(self)
        if origin(self.url) and origin(obs["url"]) == origin(self.url) and any(e.get("_node") for e in obs["elements"]):
            self.page.evaluate(_KEEP)
        self.calls += int(planner)
        self.stalled_calls += int(planner)
        self.total_calls += int(planner)

    def save(self, obs):
        if not self.saved:
            try:
                draft(self.page, obs, self.policy)
            except Exception:
                # The draft is optional. Never retry the click on another target.
                pass
            self.saved = True

    def complete(self, obs, advance=None):
        if obs:
            self.save(obs)
        self.control = self.message = self.reason = ""
        self.fast_seen.clear()
        turn_guard.page_progress()
        self.metrics.append(dict(calls=self.calls, seconds=round(time.monotonic()-self.start, 3)))
        self.start, self.calls, self.stalled_calls = time.monotonic(), 0, 0
        if advance or obs is None:
            self.history.append((self.current, bind(advance) if advance else None))
            self.current = []
            self.saved = False

    def apply(self, obs, plan, trajectory):
        item = field_item(obs, plan, self.values)
        reason = "未生效，请重新观察并换一种方法"
        try:
            ok = field(self.page, self.policy, item, plan, self.values, self.uploads)
        except (PermissionError, dom.SuggestionError) as exc:
            ok, reason = False, str(exc)
        except Exception:
            ok = False
        if not ok:
            self.fail(trajectory, plan, reason, form_review.failure(self, item, plan))
            return False
        trajectory.append(dict(action=plan["action"], field_key=plan.get("field_key", ""),
                               ok=True, selector=item.get("selector", ""), target_label="", result="已填写"))
        self.current.append((bind(item), dict(plan)))
        self.saved = False
        return True

    def inline(self, obs, step, trajectory):
        import web_agent_runner as web
        if not isinstance(step, dict) or not isinstance(step.get("action"), str):
            return self.fail(trajectory, step, "步骤格式不正确")
        plan = normalized(step)
        act = plan["action"]
        if act in FIELDS:
            return None if self.apply(obs, plan, trajectory) else {"action":"observe"}
        if act not in ("click", "wait", "scroll"):
            return self.fail(trajectory, step, "请更正这一步的操作")
        target, selector, handle, point = web._step_target(self.page, obs, plan, act)
        gate = self.policy.evaluate(plan, target_el=target, upload_map=self.uploads)
        if gate["decision"] != "allow":
            return self.fail(trajectory, plan, gate["reason"], observed_target(obs, plan) or target)
        self.advance = None
        completed = len(self.metrics)
        ok, note = self.execute(web._execute_atomic_action, act, "allow", self.page, plan, target,
                                field_values=self.values, upload_map=self.uploads, click_handle=handle, opaque_point=point)
        if not ok:
            return self.fail(trajectory, plan, note, observed_target(obs, plan) or target)
        trajectory.append(dict(action=act, ok=True, result=note, selector=selector, target_label=label(target or {})))
        if len(self.metrics) != completed:
            return {"action":"observe"}

    def prepare(self, obs, plan, trajectory):
        self.advance = None
        self.observed = obs
        if self.calls and any(e.get("_node") for e in obs["elements"]) and signed_out(self.view()):
            return self.fail(trajectory, plan, "需要重新登录")
        if plan.get("action") != "page":
            return self.single(obs, normalized(plan), trajectory)
        return self.batch(obs, plan, trajectory)

    def batch(self, obs, plan, trajectory):
        fields = plan.get("fields")
        if not isinstance(fields, list) or len(fields) > 80:
            return self.fail(trajectory, plan, "请提供本页的步骤列表")
        original = obs.copy()
        for step in fields:
            if not self.remaining():
                return {"action":"observe"}
            bound = rebind(original, obs, step)
            if bound is None:
                return self.fail(trajectory, step, "控件已变化，请重新观察", observed_target(original, step or {}))
            stop = self.inline(obs, bound, trajectory)
            if stop:
                return stop
            obs.update(self.view())
            if signed_out(obs) or origin(obs["url"]) != origin(original["url"]):
                return self.fail(trajectory, step, "页面已变化，请重新观察")
        plan = rebind(original, obs, plan.get("then", {"action":"observe"}))
        if not isinstance(plan, dict) or not isinstance(plan.get("action"), str):
            return self.fail(trajectory, plan, "请更正本页的后续操作")
        if not self.remaining():
            return {"action":"observe"}
        return self.single(obs, normalized(plan), trajectory)

    def other_fields(self, obs, plan, trajectory):
        for key in self.values:
            if not self.remaining() or signed_out(obs) or origin(obs["url"]) != origin(self.url):
                return
            if key == plan.get("field_key"):
                continue
            matches = [e for e in ready(obs) if key and key in (e.get("name"), e.get("el_id"))]
            if len(matches) != 1:
                continue
            item = matches[0]
            if item.get("tag") == "textarea" or item.get("tag") == "input" and item.get("type") == "text":
                if not self.apply(obs, dict(action="fill", field_key=key, target_id=item["id"]), trajectory):
                    return
                obs = self.view()

    def single(self, obs, plan, trajectory):
        action = plan.get("action")
        target = field_item(obs, plan, self.values) or {}
        if action in FIELDS and (target.get("_node") or action == "select" and not target):
            if self.apply(obs, plan, trajectory) and action == "fill":
                self.other_fields(self.view(), plan, trajectory)
            return {"action":"observe"}
        if action == "click" and target.get("type") in ("checkbox", "radio") and target.get("_node"):
            self.apply(obs, dict(plan, action="check"), trajectory)
            return {"action":"observe"}
        if action == "pre_submit_pause":
            self.save(self.view())
            if signed_out(self.view()) or not form_review.ready(self, trajectory):
                self.saved = False
                return {"action":"observe"}
            self.complete(obs)
        return plan

    def execute(self, execute, act, decision, page, plan, target, **kwargs):
        try:
            def perform():
                return execute(page, plan, target, **kwargs)
            if decision != "allow" or self.policy.final_submit_clicked or act not in ("click","wait","scroll"):
                return perform()
            return self.interact(perform, act, plan, target or {}, kwargs.get("click_handle"))
        except Exception:
            return False, "操作未生效，请重新观察"

    def interact(self, perform, act, plan, target, handle):
        self.advance = None
        if act == "click" and target.get("choice"):
            caption = handle.evaluate(dom._STATE)["caption"]
            ok = dom.choose(self.page, handle, self.policy, observed_target(self.observed, plan))
            if ok:
                self.record_choice(caption)
            return ok, "选项已确认" if ok else "没有选中，请换一种方式"
        if act == "click" and label(target) in NEXT:
            self.advance = observed_target(self.observed, plan) or target
            self.save(self.view())
            if not form_review.ready(self, [], final=False):
                return False, self.note()
            if not still_next(handle, self.policy):
                self.saved = False
                return False, "按钮已变化，请重新观察"
        ok, message, progressed = self.changed(handle, bool(self.advance), perform)
        if progressed:
            self.complete(None, self.advance)
        elif self.advance:
            self.advance = None
        return ok, message

    def record_choice(self, caption):
        choices = [e for e in self.observed["elements"] if label(e)==caption and e["type"] in ("checkbox","radio")]
        if len(choices)==1:
            self.current.append((bind(choices[0]), dict(action="check")))
        self.saved = False

    def preview(self, path, obs):
        if self.current and not self.saved:
            self.complete(obs)
        if self.metrics:
            from web_agent_runner import _capture_step_screenshot
            return self.picture(_capture_step_screenshot(self.page, self.runner.artifact_dir, self.runner.channel, "preview"))
        return path


def same_control(ref, node, action):
    if ref.evaluate("(n,h) => n === h", node):
        return True
    if action != "check":
        return False
    native = ref.evaluate_handle(dom._PART, "input").as_element()
    return native and native.evaluate("(n,h) => n === h", node)


def locate(page, obs, step):
    selector = step.get("selector")
    if selector:
        loc = page.locator(selector)
        if loc.count() == 1:
            node = loc.element_handle(timeout=1000)
            for item in obs["elements"]:
                ref = item.get("_node")
                if ref and same_control(ref, node, step["action"]):
                    return item
            if step["action"] == "check":
                state = node.evaluate(dom._STATE)
                if state:
                    return dict(_node=node, type=state["type"], text=state["caption"], tag="input")
            node.scroll_into_view_if_needed(timeout=1000)
            if dom.live(node):
                from web_agent_runner import _element_metadata
                raw = page.evaluate(dom._META, [node])[0]
                return dict(_element_metadata(raw, 0), _node=node)
    if "target_id" in step:
        return observed_target(obs, step)
    hint = step.get("text") or step.get("field_key") or step.get("target_label")
    if hint:
        candidates = [el for el in ready(obs) if hint in (label(el), el.get("name"), el.get("el_id"))]
        if len(candidates) == 1:
            return candidates[0]
    return None


def static_click(job, obs, item, plan):
    from session_manager import _contains_forbidden_click_kw
    handle, ctx, point = _resolve_click(job.page, item, plan)
    names = [ctx.get("text", ""), *ctx.get("ancestor_labels", [])]
    if not handle or _contains_forbidden_click_kw(" ".join(names)) or not dom.safe(handle, job.policy):
        raise RuntimeError("安全红线：无法核对按钮，已停在提交前。")
    if ctx.get("choice"):
        if not dom.choose(job.page, handle, job.policy, item):
            raise ValueError("选项未生效")
        if item:
            job.current.append((bind(item), dict(plan, action="check")))
        return
    advance = item and label(item) in NEXT
    if advance:
        job.save(obs)
        form_review.static_review(job, job.view(), final=False)
        if not still_next(handle, job.policy):
            raise RuntimeError("安全红线：按钮已变化。")
    def click():
        dom.click_bound(job.page, handle, point, 2500)
        job.page.wait_for_timeout(350)
        return True, ""
    ok, message, progressed = job.changed(handle, bool(advance), click)
    if not ok:
        raise ValueError(message)
    if advance and progressed:
        job.complete(obs, item)


def static_step(job, step, idx):
    if step["action"] not in FIELDS | {"click", "click_at"} or not callable(getattr(job.page, "evaluate_handle", None)):
        return False
    obs = job.recover(job.view())
    if obs is None:
        raise RuntimeError("登录还没成功。")
    if not job.current:
        job.start_page(obs, planner=False)
    plan = normalized(step)
    item = locate(job.page, obs, step) if step["action"] != "click_at" else None
    if not item and not plan.get("click_xy"):
        raise ValueError("请重新定位")
    if plan["action"] == "click":
        static_click(job, obs, item, plan)
        return True
    plan = dict(plan, value=step.get("label", step.get("value", "")), field_key=str(idx))
    if not field(job.page, job.policy, item, plan, {}, job.uploads):
        failed = form_review.failure(job, item, plan)
        name = failed.get("row") or label(item) or plan.get("selector", "")
        raise ValueError(f"网页还没有确认「{name}」。")
    if plan["action"] == "upload":
        job.upload_node = item["_node"]
    job.current.append((bind(item), plan))
    job.saved = False
    return True


def static_finish(job):
    if job.current:
        obs = job.recover(job.view())
        if obs is None:
            raise RuntimeError("登录还没成功。")
        job.complete(obs)
    form_review.static_review(job, job.view())


def legacy_check(loc):
    from session_manager import _contains_forbidden_click_kw
    names = [loc.inner_text(timeout=1500)]
    attrs = [loc.get_attribute(k, timeout=800) or "" for k in ("value", "aria-label", "title", "type")]
    if attrs[-1].lower() == "submit" or _contains_forbidden_click_kw(" ".join(names + attrs)):
        raise RuntimeError("安全红线：不能点击提交按钮。")


def stop_static(exc, runner):
    return runner is None or isinstance(exc, RuntimeError) and str(exc).startswith(("安全红线", "登录还没成功"))


def semantic_fields(page):
    """Use the same observed, numbered fields when preparing a reusable spec."""
    import ai_page_helper as aph
    import web_agent_runner as web
    if not callable(getattr(page, "evaluate_handle", None)):
        return aph.extract_interactive_elements(page, limit=50)
    obs = web.extract_page_elements_with_modal(page)
    keys = ("id", "type", "tag", "role", "placeholder", "aria", "text", "selector")
    return [{key: el.get(key) for key in keys} for el in ready(obs) if reusable(el)]


def reusable(el):
    if not el.get("selector") or el["selector"].startswith("text="):
        return False
    if el.get("type") in ("submit", "image", "button", "password", "file", "hidden"):
        return False
    return (el.get("tag") in ("input", "textarea", "select") or el.get("role") == "combobox"
            or el.get("type") in ("checkbox", "radio"))


def semantic_selector(elements, value):
    if any("selector" in el for el in elements):
        found = [el["selector"] for el in elements if str(value) in (str(el["id"]), el["selector"])]
        return found[0] if len(found) == 1 else ""
    return str(value or "").strip()


def semantic_step(page, row):
    action = "fill"
    if callable(getattr(page, "evaluate_handle", None)):
        node = page.locator(row["selector"]).first
        kind = node.evaluate("n => n.getAttribute('role') || n.type || n.localName")
        if kind in ("checkbox", "radio"):
            action = "check"
        elif kind in ("select", "combobox", "select-one", "select-multiple"):
            action = "select"
    return dict(row, action=action)


def semantic_ok(page, elements, selector, value):
    import ai_page_helper as aph
    if not elements or not selector or not aph._selector_is_usable(page, selector):
        return False
    if callable(getattr(page, "evaluate_handle", None)):
        rows = [el for el in elements if el["selector"] == selector]
        if len(rows) != 1:
            return False
        if rows[0]["type"] in ("checkbox", "radio") and str(value).lower() not in ("true", "1", "是", "同意", rows[0]["text"]):
            return False
    return not aph.is_high_risk_button(f"{selector} {aph._selector_target_risk_text(page, selector)}")


def semantic_spec(page, channel, url, fields):
    return dict(channel=channel, url=url, portal_url=url, fields=fields, auto_submit=False,
                steps=[semantic_step(page, row) for row in fields])
