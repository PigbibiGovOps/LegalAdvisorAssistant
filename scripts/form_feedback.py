"""Observe a form action without treating validation errors as page advances."""
from contextlib import contextmanager
import re
import time

import ai_page_helper as aph
import form_answers
import form_binding
import form_controls as dom
import form_picture

# Sample during the click as well as afterwards. Short-lived toasts can be gone
# by the time the browser's normal post-click wait finishes.
_ERRORS = r"""mode => {
    const read = () => {
        const found = [];
        for (const n of document.querySelectorAll('body *')) {
            const explicit=n.matches('[role=alert],[aria-live=assertive],.toast,[class*=toast],[class*=error],.el-message,.ant-message');
            if (!explicit && (n.children.length || !n.textContent.trim())) continue;
            const rgb = getComputedStyle(n).color.match(/\d+/g) || [];
            if (!explicit && !(+rgb[0]>150 && +rgb[0]>+rgb[1]*1.45 && +rgb[0]>+rgb[2]*1.45)) continue;
            const msg = n.innerText?.trim();
            if (msg?.length>1 && msg.length<240 && n.checkVisibility({checkVisibilityCSS:true,checkOpacity:true}))
                found.push(msg);
        }
        return [...new Set(found)];
    };
    const last=window.__formValidation;
    last?.observer.disconnect();
    if (mode==='start') {
        const prior=read(), messages=[];
        const observer=new MutationObserver(() => {
            for(const msg of read()) if(!prior.includes(msg) && !messages.includes(msg)) messages.push(msg);
        });
        observer.observe(document.body,{subtree:true,childList:true,characterData:true,attributes:true,
            attributeFilter:['class','style','hidden']});
        window.__formValidation={prior,messages,observer};
        return;
    }
    delete window.__formValidation;
    const fresh=read().filter(s=>!last?.prior.includes(s));
    return [...new Set([...(last?.messages || []), ...fresh])].join('，');
}"""

_PAGE = """() => [location.href,document.title,
    [...document.querySelectorAll('h1,h2,h3,[aria-current=step],.is-process,.ant-steps-item-process')]
        .filter(n=>n.getClientRects().length).map(n=>n.innerText),
    [...document.querySelectorAll('input:not([type=hidden]),select,textarea,[role=combobox]')]
        .filter(n=>n.getClientRects().length).map(n=>[n.type,n.name,n.id,n.placeholder,n.previousElementSibling?.matches('label') && n.previousElementSibling.innerText])]"""


def evaluate(page, script, *args):
    try:
        return page.evaluate(script, *args)
    except Exception:
        return None


def clean(text, limit=100):
    return aph.sanitize_text_for_ai(str(text or "").strip(), max_chars=limit)


@contextmanager
def validation(page, enabled):
    messages = []
    if not enabled:
        yield messages
        return

    def capture(dialog):
        messages.append(clean(dialog.message))
        try:
            dialog.dismiss()
        except Exception:
            pass

    listen = hasattr(page, "on") and hasattr(page, "remove_listener")
    if listen:
        page.on("dialog", capture)
    evaluate(page, _ERRORS, "start")
    try:
        yield messages
    finally:
        if listen:
            page.remove_listener("dialog", capture)
        message = evaluate(page, _ERRORS, "end")
        if isinstance(message, str) and message:
            messages.append(clean(message))


def question(text, options):
    if re.search("高风险|红线|需人工确认", text):
        return "这里需要你决定，下一步要怎么做？"
    if len(text) > 68 or re.search("控件|选择器|点击|弹窗|页面|会话", text):
        return "这里需要你选一下：" + "还是".join(options[:2]) + "？" if options else "这里需要你决定，下一步要怎么做？"
    return text.replace("您", "你")


class Feedback:
    def __init__(self, page):
        self.page = page
        self.deadline = time.monotonic() + 480
        self.calls = self.total_calls = self.stalled_calls = 0
        self.control = self.message = self.reason = ""
        self.fast_seen = set()
        self.retried = set()
        self.asked, self.found, self.views, self.differs = [], {}, set(), {}

    def remaining(self):
        return max(0, self.deadline - time.monotonic())

    def turns(self, limit):
        i = 0
        while self.remaining() and self.stalled_calls < 8 and self.total_calls < max(1, int(limit)):
            i += 1
            yield i

    def fast(self, modal, obs):
        if modal:
            key = (obs.get("modal_text"), modal["button_text"])
            if key not in self.fast_seen:
                self.fast_seen.add(key)
                return modal

    def failure_hint(self, plan, key, reason):
        if plan.get("action") in ("select", "fill", "click", "check") and "可见选项" not in reason:
            options = [e["text"] for e in self.view()["elements"] if e.get("text") and
                       (e.get("list_owner") is not None or e.get("role") == "option")]
            if options:
                reason = f"{reason}。{dom.options_message(options)}"
        if key and key in self.values:
            reason = "本机已有该字段的值，请换方法，不要询问。" + reason
        return reason

    def fail(self, history, plan, reason, item=None):
        plan = plan if isinstance(plan, dict) else {}
        item = item or {}
        key = str(plan.get("field_key") or "")
        reason = self.failure_hint(plan, key, clean(reason))
        own = item.get("text") if str(plan.get("action")).startswith("click") else ""  # buttons share a row
        name = own or item.get("row") or key or item.get("text") or item.get("aria") or item.get("placeholder")
        name = name or plan.get("target_label") or item.get("name") or item.get("el_id")
        self.control = clean(name, 50) or self.control
        self.reason = clean(reason)
        history.append(dict(action=clean(plan.get("action") or "invalid", 20), ok=False, result=self.reason,
                            field_key=clean(plan.get("field_key"), 50), target_label=self.control))
        return {"action":"observe"}

    def details(self):
        try:
            title = clean(self.page.title(), 60)
        except Exception:
            title = ""
        heading = evaluate(self.page, "()=>document.querySelector('h2,h1,[aria-current=step]')?.innerText")
        return dict(self.told(), page_title=title, page_heading=clean(heading, 50) if isinstance(heading, str) else "",
                    failed_control=self.control, page_message=self.message, reason=self.reason)

    def told(self):
        """What the owner has to hear besides the result itself."""
        found = dict(found_fields=self.found) if self.found else {}
        return dict(found, differs=list(self.differs)) if self.differs else found

    def note(self):
        info = self.details()
        title = info["page_title"] or "申请表"
        name = f"的「{self.control}」" if self.control else ""
        differs = "".join(self.differs)
        if self.message:
            return f"{differs}{title}{name}没通过，网站提示“{self.message}”。"
        return f"{differs}{title}{name}还没填完。"

    def picture(self, path):
        return form_picture.shoot(self.page, path, self.control)

    def changed(self, handle, advance, execute):
        page = self.page
        before = dom.signature(page, handle)
        step = evaluate(page, _PAGE)
        with validation(page, advance) as messages:
            ok, note = execute()
        if messages:
            self.message = messages[0]
            return False, "网站提示：" + self.message, False
        if not ok or before is None:
            return ok, note, False
        after = dom.signature(page, handle)
        if after == before:
            return False, "页面没有变化，请换一个控件或用 click_at", False
        current = evaluate(page, _PAGE)
        if not step or not current:
            return True, note, advance
        # Inline disclosures and overlays can add inputs without moving to another page.
        progress = step != current and (advance or step[:3] != current[:3])
        return True, note, progress

    def ready_answers(self, kwargs):
        try:
            changed = form_answers.prepare(self, kwargs["obs"], kwargs["history"])
        except Exception:
            changed = False
        kwargs["field_keys"] = list(self.values)
        return changed

    def plan(self, planner, **kwargs):
        if not self.remaining():
            return None
        if self.ready_answers(kwargs):
            return {"action":"observe"}
        if self.runner.planner_fn is None:
            kwargs["planner_timeout"] = max(1, min(45, int(self.remaining())))
        try:
            return planner(**kwargs)
        except (TimeoutError, ValueError, TypeError, OSError):
            return None

    def review(self, obs, plan, trajectory, attempted):
        try:
            if not isinstance(plan, dict) or not isinstance(plan.get("action"), str):
                return self.fail(trajectory, plan, "计划格式不正确，请给出下一步")
            plan = dict(plan, action=plan["action"].strip().lower())
            wrong = form_answers.settle(self, obs, plan)
            if wrong:
                return self.fail(trajectory, wrong, "这一项的选项和已有的答案对不上，不要猜，请先核对选项。")
            if not attempted:
                plan = self.prepare(obs, plan, trajectory)
            if plan["action"].strip().lower() == "ask_user":
                return self.ask(obs, plan, trajectory, attempted)
            if plan.get("options") and not isinstance(plan["options"], list):
                return self.fail(trajectory, plan, "请用列表提供选项")
            return plan
        except (ValueError, TypeError, KeyError, OverflowError):
            return self.fail(trajectory, plan, "操作参数无效，请重新观察")

    def ask(self, obs, plan, trajectory, attempted):
        if not owner_question(plan) or (plan.get("options") and not isinstance(plan["options"], list)):
            return self.fail(trajectory, plan, "请继续操作，确需本人决定时给出具体问题")
        key = known_key(obs, plan, self.values)
        if not key and self.control in self.values and re.search(r"这个|该字段|这一项|选哪个|选哪一个", plan["question"]):
            key = self.control
        if not key:
            return plan if attempted else form_answers.answer(self, obs, plan, trajectory)
        item = form_binding.by_key(obs, key, self.values[key])
        if item and not attempted and (len(self.metrics), key) not in self.retried:
            self.retried.add((len(self.metrics), key))
            action = "fill" if item["tag"] in ("input", "textarea") and not item.get("readonly") else "select"
            self.apply(obs, dict(action=action, field_key=key, target_id=item["id"]), trajectory)
            return {"action":"observe"}
        return self.fail(trajectory, dict(plan, field_key=key), "请核对本页可选项。", item)


def known_key(obs, plan, values):
    text = re.sub(r"\s+|的", "", plan["question"]).casefold()
    for key in sorted(values, key=len, reverse=True):
        if not key or values[key] in (None, ""):
            continue
        item = form_binding.by_key(obs, key, values[key]) or {}
        labels = (key, item.get("row"), item.get("aria"), item.get("placeholder"), item.get("text") if item.get("tag")=="input" else "")
        if key == plan.get("field_key") or any(s and re.sub(r"\s+|的", "", s).casefold() in text for s in labels):
            return key
    return None


def owner_question(plan):
    text = plan.get("question")
    return isinstance(text, str) and bool(text.strip()) and any(
        word in text for word in ("？", "?", "请", "需要", "缺少", "告诉", "选择", "是否", "哪", "什么", "多少", "吗"))
