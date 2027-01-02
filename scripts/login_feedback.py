"""Observe short, visible login messages during a single host click."""
from collections import Counter
import re
import time

from login_controls import compact
import private_trace

AUTO_REGISTER = re.compile(
    r"(?:未注册|尚未注册|首次登录|登录|验证|短信|手机号|用户).{0,24}?(?:自动注册|(?:将|自动|(?<!立)即|同时)(?:会|为您|为你|自动){0,3}(?:注册|创建(?:新)?(?:账号|账户)))"
    r"|(?:自动注册|自动创建(?:新)?(?:账号|账户))")


def outcome(text):
    text = AUTO_REGISTER.sub("", compact(text))
    if re.search(r"(?:账号|帐号|账户|帐户|用户|密码).{0,8}(?:锁定|被锁|冻结|停用|禁用)|"
                 r"(?:wrong|invalid|incorrect)password|password(?:is)?(?:wrong|incorrect)|account(?:is)?locked", text, re.I):
        return "account"
    if re.search(r"(?:密码|口令)(?:输入|填写|验证)?(?:错误|不正确|有误|不匹配|不对)", text):
        return "account"
    if len(text) > 80:
        return ""
    if re.search("未注册|尚未注册|没有注册|账号不存在|用户不存在|手机号不存在|请先注册", text):
        return "register"
    if re.search("频繁|次数过多|稍后再试|超过.{0,5}上限|次数已达", text):
        return "frequent"
    error = r"错误|不正确|失效|过期|有误|无效|重新输入|不对|失败|不匹配"
    if re.search(error, text):
        if re.search("密码|口令|(?:账[户号]|帐[户号]|用户名)(?:错误|不正确|有误|不匹配|不对)", text):
            return "account"
        if re.search("验证码|短信码|图形码|图片码|校验码|计算结果|算式|运算结果", text):
            return "wrong"
        return "ambiguous"
    return ""


# Keep the previous visible snapshot in the browser. A short-lived toast can
# disappear before the first Playwright wait finishes.
_WATCH = r"""button => {
    const alerts = 'dialog,[role=alert],[role=status],[role=dialog],[role=alertdialog],[aria-live],'+
        '[class*=toast i],[class*=alert i],[class*=message i],[class*=dialog i],.popup,.modal';
    const form = button?.form || button && button.closest('form,[role=form],fieldset') || button?.parentElement;
    const anchor = button && button.getBoundingClientRect();
    const near = el => {
        if (el.closest(alerts)) return true;
        if (button === false) return !!el.closest('form,[role=form]');
        if (!button || el.closest('nav,header,footer,aside,[role=navigation]')) return false;
        if (form && !form.matches('body,html') && form.contains(el)) return true;
        const r = el.getBoundingClientRect();
        return r.top < anchor.bottom+140 && r.bottom > anchor.top-140 &&
               r.left < anchor.right+240 && r.right > anchor.left-240;
    };
    const read = () => {
        const lines = [];
        const visit = root => {
            for (const el of root.querySelectorAll('*')) {
                if (el.shadowRoot) visit(el.shadowRoot);
                if (!Array.from(el.childNodes).some(n=>n.nodeType===3 && n.data.trim())) continue;
                if (!el.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}) || !near(el)) continue;
                const r = el.getBoundingClientRect();
                if (r.bottom<=0 || r.right<=0 || r.left>=innerWidth || r.top>=innerHeight) continue;
                const text = el.children.length ? Array.from(el.childNodes)
                    .filter(n=>n.nodeType===3).map(n=>n.data).join('\n') : el.innerText;
                for (const line of (text || '').split(/\n/)) {
                    const s = line.replace(/\s+/g,'');
                    if (s && s.length<=80) lines.push(s);
                }
            }
        };
        visit(document);
        return lines;
    };
    const before = read();
    if (button === false) return before;
    const transient = new Set(), present = new Set(before);
    const observer = new MutationObserver(records => {
        if (!records.some(r => r.target.nodeType === 1 ? near(r.target) || r.addedNodes.length :
            r.target.parentElement && near(r.target.parentElement))) return;
        const current = new Set(read());
        for (const line of current) if (!present.has(line) && transient.size<64) transient.add(line);
        present.clear();
        for (const line of current) present.add(line);
    });
    const options = {childList:true,subtree:true,characterData:true,attributes:true,
                     attributeFilter:['style','class','hidden','open']};
    observer.observe(document,options);
    if (button && button.getRootNode() !== document) observer.observe(button.getRootNode(),options);
    setTimeout(()=>observer.disconnect(),10000);
    return {before, read:()=>read().concat([...transient]), stop:()=>observer.disconnect()};
}"""


class Feedback:
    def __init__(self):
        self.watches = []
        self.issue = ""

    def reset(self):
        for _, handle, _ in self.watches:
            try:
                handle.evaluate("w=>w.stop()")
                handle.dispose()
            except Exception:
                pass  # The previous document may have navigated.
        self.watches.clear()
        self.issue = ""

    def before(self, page, frame, button):
        self.reset()
        frames = [(frame, button)]
        if frame != page:
            frames.append((page, None))
        for context, anchor in frames:
            handle = context.evaluate_handle(_WATCH, anchor)
            self.watches.append((context, handle, handle.evaluate("w=>w.before")))

    def capture(self, dialog):
        if self.watches:
            self.inspect([], dialog.message.splitlines())
        dialog.dismiss()

    def inspect(self, before, after):
        delta = Counter(map(compact, after)) - Counter(map(compact, before))
        import chat_login
        for line in delta:
            if outcome(line):
                chat_login.observe(line)
        found = {outcome(line) for line in delta} | {self.issue}
        self.issue = next((kind for kind in ("account", "frequent", "register", "ambiguous", "wrong")
                           if kind in found), "")

    def problem(self):
        for context, handle, before in self.watches:
            if self.issue == "account":
                break
            try:
                after = handle.evaluate("w=>w.read()")
            except Exception:
                # A successful navigation destroys the handle. Keep the old
                # snapshot and limit the new document to forms and alerts.
                try:
                    after = context.evaluate(_WATCH, False)
                except Exception:
                    continue
            self.inspect(before, after)
        return self.issue


_LOADING = re.compile(r"正在(?:跳转|重定向|登录|加载|验证|处理)|(?:登录|验证|加载|处理|跳转)中|请稍[候等]|redirecting|^loading", re.I)
_CHALLENGES = (
    ("change_password", r"(?:修改|重置|更换|设置|更新)(?:登录)?密码|新密码|密码已过期"),
    ("bind", r"(?:绑定|换绑)(?:账号|账户|手机|身份|邮箱)|请.{0,6}绑定"),
    ("face", r"人脸|刷脸|实人核验|面部识别"),
    ("identity_choice", r"选择.{0,8}(?:身份|用户类型|登录角色)|个人用户.{0,16}法人用户"),
    ("second_factor", r"短信(?:验证码|码|校验码|验证)|手机验证码|动态码|获取验证码|发送验证码|验证码已发送"),
    ("qr", r"二维码|扫码|扫一扫"),
    ("terms", r"(?:阅读|同意|勾选|确认).{0,16}(?:协议|条款|政策)|(?:协议|条款|政策).{0,12}(?:同意|勾选|确认)"),
    ("captcha", r"图形码|图片码|验证码|校验码|滑块|算式|captcha"),
)
CHALLENGE_KINDS = {kind for kind, _ in _CHALLENGES}


_SITE_DOWN = re.compile(
    r"出错了|找不到(?:此|该|您要的)?页面|页面不存在|页面未找到|网页无法访问|系统(?:正在)?(?:升级|维护)|维护升级|维护中|服务(?:不可用|暂停)"
    r"|暂停服务|badgateway|serviceunavailable|notfound|gatewaytimeout|^[45]\d\d(?!\d)")


def site_down(title, body, fields=0, status=0):
    """A server error page has nothing to sign in to; asking the owner cannot help."""
    if fields:
        return False
    if status >= 500:
        return True
    head, words = compact(title or ""), compact(body or "")
    if status == 404 and len(words) <= 400:
        return True
    return bool(_SITE_DOWN.search(head) or (len(words) <= 500 and _SITE_DOWN.search(words)))


def page_site_down(page, response=None):
    try:
        raw_status = getattr(response, "status", 0)
        status = raw_status if isinstance(raw_status, int) else 0
        raw_fields = page.locator("input:visible").count()
        fields = raw_fields if isinstance(raw_fields, int) else 0
        title = page.title()
        body = page.inner_text("body", timeout=1500)
        return site_down(title if isinstance(title, str) else "", body if isinstance(body, str) else "", fields, status)
    except Exception:
        return False


def page_kind(text, elements=()):
    """Classify visible content locally. Planner reasons are never evidence."""
    words = compact(text)
    fields = [e for e in elements if e.get("role") == "textbox" or e.get("tag") == "input"]
    hints = words + "".join(compact(e.get("placeholder", "")) for e in fields)
    if _LOADING.search(words) or re.match("^(?:正在|请稍候|跳转|重定向)", words):
        return "loading"
    if re.search("验证码错误|图形码错误|计算结果错误", words):
        return "captcha"
    if re.search(r"登录失败|系统异常|网络错误|密码错误|频繁|出错|^error|^[45]\d\d", words) or (
            not fields and site_down("", words)):
        return "error"
    if any(e.get("type") == "password" for e in fields) and not re.search("新密码|密码已过期", hints):
        return "form"
    for kind, pattern in _CHALLENGES:
        if re.search(pattern, hints, re.I):
            return kind
    if fields or re.search("账号登录|密码登录|用户登录|请输入密码", hints):
        return "form"
    if not words.strip(".。…"):
        return "loading"
    return "home_signed_out" if re.search(r"(?<!退出)登录|signin|login", words) else "home_unclear"


_PROGRESS = """() => {
    const visible = n => n.getClientRects().length && n.checkVisibility({checkVisibilityCSS:true});
    const buttons = [...document.querySelectorAll('button,input[type=submit],[role=button]')];
    const busy = buttons.some(n => {
        const t = (n.innerText || n.value || '').trim();
        return visible(n) && (n.type === 'submit' || /登录|^验证|^确认|正在|稍候/.test(t)) &&
            (n.matches(':disabled,[aria-disabled=true]') || /中|正在|稍候/.test(t));
    });
    const fields = [...document.querySelectorAll('input')].filter(visible)
        .map(n=>({tag:'input',type:n.type,placeholder:n.placeholder}));
    // A signed-in home page links to its privacy policy, app download and password settings.
    const aside = 'a,footer,nav,header,aside,[role=navigation],[role=menu],[role=contentinfo],script,style';
    const walk = document.createTreeWalker(document.body || document.documentElement, NodeFilter.SHOW_TEXT);
    let main = '';
    while (walk.nextNode()) {
        const parent = walk.currentNode.parentElement;
        if (parent && !parent.closest(aside) && parent.checkVisibility({checkVisibilityCSS:true}))
            main += walk.currentNode.data + ' ';
    }
    return {busy:busy || document.readyState === 'loading', text:document.body?.innerText || '', fields, main};
}"""


def pending(kind, data):
    """Incidental links and advice on a home page are not a challenge that waits for an answer."""
    if kind in ("identity_choice", "second_factor") or data["fields"]:
        return True
    main = compact(data.get("main", data["text"]))
    return len(main) <= 400 and page_kind(main) in CHALLENGE_KINDS


def snapshot(form):
    """Never reload a callback or run a planner while the browser is working."""
    try:
        data = form.frame.evaluate(_PROGRESS)
        if not isinstance(data, dict):
            data = {"text": str(form.frame.inner_text("body", timeout=250)), "fields": []}
        kind = page_kind(data["text"], data["fields"])
        if kind in CHALLENGE_KINDS:
            return kind if pending(kind, data) else "home_unclear"
        return "loading" if data.get("busy") else kind
    except Exception:
        # The execution context can be destroyed between two redirects.
        return "loading"


def silent(form, kind):
    """Many portals refuse a picture code without a word: the form is back with an empty code or a new picture."""
    if kind != "form" or not form.submission or "picture_code" not in form.filled or not form.picture_field:
        return ""
    if time.monotonic() - form.submitted_at < 2.5:
        return "loading"
    try:
        return "silent" if not form.picture_field.input_value(timeout=300) or new_picture(form) else ""
    except Exception:
        return ""  # The page moved on or rebuilt its form. The planner looks again.


def new_picture(form):
    import ai_page_helper
    from login_forms import pixels
    last = form.last_picture.get((form.value, form.method))
    image = last and ai_page_helper.find_nearby_captcha_image(
        form.frame, input_locator=form.picture_field, trigger_focus=False)
    return bool(image) and pixels(image) != last


def adapter_verified(site, page, submitted):
    """Honor an adapter's own logged-in probe when implemented; fall back if unimplemented."""
    if not submitted:
        return False
    probe = getattr(getattr(site, "adapter", None), "_is_logged_in_page", None)
    if not callable(probe):
        return False
    try:
        return probe(page) is True
    except NotImplementedError:
        return False


def failure(site):
    ended = site.ended if site.ended in private_trace.LOGIN_ENDS - {"signed"} else "rejected"
    private_trace.login_end(site, ended)
    reason = site.last_page if site.last_page in private_trace.LOGIN_PAGES else ended
    if ended in ("origin", "password_limit", "time"):
        reason = ended
    return dict(ok=False, status="AUTH_REQUIRED", reason=reason)
