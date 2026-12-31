"""Host-only inspection and policy for pinned login controls."""
import re
import unicodedata
from urllib.parse import unquote, urlsplit

import modal_resolver
from login_permissions import origin, permitted
import slider_solver
from web_agent_targets import _LOGIN_DOM

SLIDERS = ",".join([".drag-verify", "[role=slider]", *[s.removesuffix(":visible") for s in slider_solver.DEFAULT_SLIDER_SELECTORS]])
EXTRA = "[onclick],[tabindex],img[alt]," + SLIDERS

# No field values, hrefs, handlers or selectors are passed through to the planner.
POINT = "([x,y]) => {" + _LOGIN_DOM + """
    const el = resolve(hitAt(x,y));
    return el && reachable(el) ? el : null;
}"""

PROBE = "el => {" + _LOGIN_DOM + r"""
    const rect = el.getBoundingClientRect();
    const control = closest(el,native) || el;
    const tag = el.localName, type = el.type || "";
    const icon = el.querySelector("img,svg,i,span");
    const description = [el.title,icon?.getAttribute("title"),icon?.getAttribute("aria-label"),
        icon?.getAttribute("alt")].filter(Boolean).join(" ");
    const hint = [description,el.getAttribute("class"),icon?.getAttribute("class")].filter(Boolean).join(" ");
    const label = Array.from(el.labels || [], l => l.innerText).join(" ");
    const aria = el.getAttribute("aria-label") || "";
    const alt = el.alt || el.querySelector("img")?.alt || "";
    const caption = el.matches("button,input[type=button],input[type=submit]") ? el.value : "";
    const text = (el.innerText || "").trim() || aria || alt || el.title || caption || label;
    const form = el.form || control.form || el.closest("form");
    const modal = overlay(el) || el.closest(`dialog,.popup,[class*="modal"],[class*="dialog"],""" + modal_resolver.MODAL_CONTAINER_CSS + r"""`);
    const fields = 'input:not([type=hidden]):not([type=checkbox]):not([type=submit]):not([type=button])';
    let group = form || el.closest('[role=form],fieldset,section,main,article') || el.parentElement;
    while (group && !group.matches("body,html") && !group.querySelector(fields) && !form)
        group = group.parentElement;
    const scope = modal || group || parent(el);
    const near = [scope.innerText,scope.getAttribute("aria-label"),form?.getAttribute("aria-label"),
        el.closest("label")?.innerText].join(" ");
    const link = closest(el,"a[href]");
    const submit = ["submit","image"].includes(control.type);
    const action = submit && control.hasAttribute("formaction") ? control.formAction : form?.action;
    const targets = link && link.getAttribute("href") && link.href !== location.href ?
        [link.getAttribute("href").startsWith("#") ? link.getAttribute("href") : link.href] : [];
    const handlers = Array.from(new Set([el,control,link,closest(el,"[onclick]"),submit && form].filter(Boolean))).map(n => {
        const attr = n === form ? "onsubmit" : "onclick";
        return n.getAttribute(attr) || (typeof n[attr] === "function" ? n[attr].name : "");
    }).join(" ");
    const login = !!scope.querySelector('input[type=password],input[autocomplete=username],input[autocomplete=one-time-code]') ||
        /登录|登陆|sign in|log in|短信|验证码/i.test([near, text, ...Array.from(scope.querySelectorAll("input"),
            n => n.placeholder)].join(" "));
    const in_form = login && (!!form || (!!group && !!group.querySelector(fields) &&
        !el.closest("header,nav,footer,[role=navigation]") &&
        (!group.matches("html,body") || !group.querySelector("form,[role=form]"))));
    const path = [];
    for (let n = el; n && parent(n); n = parent(n)) {
        path.unshift((n.parentElement ? "" : "shadow/") + "*:nth-child(" + (Array.from(n.parentNode.children).indexOf(n)+1) + ")");
    }
    const checkbox = el.matches("input[type=checkbox],[role=checkbox]");
    const slider = el.matches('""" + SLIDERS + r"""');
    const editable = tag === "input" && /^(text|tel|email|number|password)$/.test(type);
    let wrapper = "";
    if (editable) {
        for (let n=el.parentElement; n && !n.matches("form,body,main,[role=form]"); n=n.parentElement) {
            if (n.querySelectorAll(fields).length !== 1 || n.querySelector("button,a,[role=button]")) break;
            const hint = n.innerText?.trim();
            if (!hint) continue;
            if (hint.length <= 48 && n.children.length <= 5) wrapper = hint;
            break;
        }
    }
    const labelled = (el.getAttribute("aria-labelledby") || "").split(/\s+/)
        .map(id=>id && el.getRootNode().getElementById(id)?.innerText).join(" ");
    const autocomplete = /^(on|off)$/.test(el.autocomplete) ? "" : el.autocomplete;
    const own = [el.placeholder,aria,label,labelled,el.title,autocomplete,wrapper].filter(Boolean).join(" ");
    return {tag, type, text, own, wrapper, aria, hint, alt, title:el.title || "", login, in_form, submit, document_id:performance.timeOrigin,
        form_target:action || "", handlers, placeholder:el.placeholder || "", label,
        role:slider ? "slider" : checkbox ? "checkbox" : el.getAttribute("role") ||
            (editable ? "textbox" : tag === "a" ? "link" : "button"),
        rect:{x:Math.round(rect.x),y:Math.round(rect.y),w:Math.round(rect.width),h:Math.round(rect.height)},
        selector:"html>"+path.join(">"), near, targets, slider, editable, checkbox, in_modal:!!modal,
        signals:[text,aria,alt,description,caption,label,el.placeholder,editable && el.name,editable && el.id,el.autocomplete,
            control.innerText,control.title,control.getAttribute("aria-label"),handlers].join(" "),
        filled:editable && !!el.value, checked:!!el.checked || el.getAttribute("aria-checked")==="true",
        active:el.isConnected && reachable(el) && single(el) && !el.matches(":disabled,[aria-disabled=true]") &&
            !el.readOnly && getComputedStyle(el).visibility==="visible" && el.checkVisibility({checkOpacity:true}),
        nav:!!el.closest("header,nav,footer,[role=navigation],[role=banner]"),
        password:Array.from(scope.querySelectorAll('input[type=password]')).some(n=>n.value && n.getClientRects().length)};
}"""

DANGER = re.compile(
    r"注册|开户|开通(?:账户|账号)|创建(?:账号|账户)|改密|(?:重设|找回|忘记|重置|修改|变更|设置|更换)(?:登录)?(?:密码|手机)|新密码|绑定|解绑|换绑|"
    r"支付|缴费|付款|扣款|转账|充值|购买|下单|提交(?!登录|验证码)|报送|签[字名署约收章发订]|盖章|报案|上诉|立案|投诉|举报|发送密码|发邮件|删除|注销|撤回|申请|"
    r"授权|委托|register|signup|createaccount|reset|forgot|changepass|newpass|"
    r"recover|bind|pay|purchase|checkout|(?<!login)submit(?!login|signin|sms|code|otp)|sendmail|(?<!as)sign(?!in|on)|delete|withdraw|logout|authorize", re.I)
LOGIN = re.compile(r"登录|登陆|身份认证|验证身份|进入系统|signin|login|authenticate", re.I)
TERMS = re.compile(r"用户协议|服务协议|服务条款|隐私政策|隐私条款|隐私声明|使用条款|使用协议|登录协议|terms|privacy", re.I)
CODE = re.compile(r"验证码|动态码|校验码|口令|短信码|安全码|otp|code|captcha", re.I)
SEND = re.compile(r"(?:重新)?(?:发送|获取|索取|接收|请求|下发)(?:手机|短信)?(?:验证码|校验码|动态码|短信码|短信|安全码|口令)|重新发送|(?:re)?send(?:sms|code|otp)", re.I)


class Unsafe(ValueError):
    pass


def probe(element):
    """Inspect a control found by selector. It may still be below the fold or in a scrolled frame."""
    element.scroll_into_view_if_needed(timeout=3000)
    return element.evaluate(PROBE)


def steady(key, value):
    """The caption beside a code field can hold the seconds until the next message."""
    return re.sub(r"\d+", "#", value) if key in ("own", "wrapper") and isinstance(value, str) else value


def compact(text):
    return re.sub(r"[\s_\-\u200b-\u200f\ufeff]+", "", unicodedata.normalize("NFKC", text)).lower()


# Before anything of the owner's is on the page, these only open a section of the site.
SECTIONS = re.compile("立案|投诉|举报|上诉|报案|申请|委托", re.I)


def risky(text, opening=False):
    text = compact(unquote(unquote(text)))
    if opening:
        text = SECTIONS.sub("", text)
    return bool(modal_resolver.is_high_risk_button(text) or DANGER.search(text))


def direct_warning(meta):
    label = compact(meta["text"])
    if not label:
        return False
    reference = rf"(?:点击|按下|选择)[「『“\"【《]?(?:{re.escape(label)}|此按钮|本按钮|该按钮)|(?:本|该|此)按钮"
    for clause in re.split(r"[。！？；\n]", meta["near"]):
        clause = compact(clause)
        match = re.search(reference, clause)
        if match:
            tail = clause[match.end():].lstrip("」』”\"】》按钮，,")
            effect = re.sub(r"^(?:后|会|将|即|直接|立即|自动|同时|并|为您|代表|表示|视为|确认)+", "", tail)
            if "自动注册" not in tail[:12] and DANGER.match(effect):
                return True
    return False


def guard(meta, value, filled=(), key=""):
    if not meta["active"]:
        raise Unsafe("控件不可用")
    if key and not field_allowed(meta, key):
        raise Unsafe("输入框用途与字段不符，密码只能填入当前密码框")
    opening = not filled and not key and not meta.get("submit") and not meta.get("in_modal")
    if risky(meta["signals"], opening) or risky(meta.get("handlers", ""), opening):
        raise Unsafe("控件自身涉及非登录操作")
    if filled and not key and direct_warning(meta):
        raise Unsafe("页面提示此按钮会执行高风险操作")
    guard_targets(meta, value, filled, key)


def guard_targets(meta, value, filled=(), key=""):
    form = meta.get("form_target")
    targets = list(meta["targets"])
    if form and (key or filled or meta.get("submit") or LOGIN.search(meta["text"])):
        targets.append(form)
    for url in targets:
        guard_url(url, value, meta["text"], bool(key == "password" or (url == form and "password" in filled)))
    if foreign_handler(meta.get("handlers", ""), value):
        raise Unsafe("控件指向外站")


def guard_url(url, value, label, password):
    if not url or url == "#":
        return
    if url.startswith("#"):
        if risky(url):
            raise Unsafe("目标涉及非登录操作")
        return
    if url.lower().startswith("javascript:"):
        if risky(url) or foreign_handler(url, value):
            raise Unsafe("链接脚本涉及非登录操作")
        return
    destination = origin(url)
    path = urlsplit(url)
    if risky(path.path + "?" + path.query + "#" + path.fragment):
        raise Unsafe("目标涉及非登录操作")
    if destination != value:
        if password or not (destination and permitted(destination) and LOGIN.search(label + url)):
            raise Unsafe("目标超出允许的登录范围")


def foreign_handler(script, value):
    for url in re.findall(r"""(?:https?:)?//[^\s'"<>\)]+""", script, re.I):
        target = origin("https:" + url if url.startswith("//") else url)
        if target != value and not (target and permitted(target) and LOGIN.search(url)):
            return True
    return False


def field_allowed(meta, key):
    if not meta.get("editable") or key not in ("password", "account", "phone", "sms_code", "picture_code"):
        return False
    if (meta["type"] == "password") != (key == "password"):
        return False
    hints = " ".join(meta.get(k) or "" for k in ("placeholder", "label", "wrapper", "aria", "title"))
    hint = compact(meta.get("own") or hints.strip() or ("" if "own" in meta else meta.get("signals", "")))
    if not hint:
        return bool(meta.get("in_form", meta.get("login")))
    if re.search(r"搜索|查询|留言|消息|内容|备注|(?<!邮箱)地址|search|message|comment|address|url", hint):
        return False
    if re.search(r"(?:新|确认|重复(?:输入)?|二次)(?:登录)?密码|再次输入|再输一次|第二次|密码确认|"
                 r"支付密码|交易密码|newpass|confirmpass|repeatpass", hint):
        return False
    return not contradicts(hint, key)


def contradicts(hint, key):
    picture = re.search(r"图形|图片|图像|图中|算式|计算结果|加减|captcha|imagecode", hint)
    sms = re.search(r"短信|动态码|sms|otp|onetimecode|手机验证码", hint)
    code = CODE.search(hint) or picture or sms
    phone = re.search(r"手机|电话|mobile|phone|tel", hint)
    account = re.search(r"账号|帐号|账户|用户名|登录名|证件|身份证|邮箱|user|account|email", hint)
    if key in ("picture_code", "sms_code"):
        if re.search(r"邮箱验证码|邮件验证码|emailcode|密码|password", hint):
            return True
        if not code:
            return bool(phone or account)
        return bool(sms if key == "picture_code" else picture)
    if code:
        return True
    if key == "password":
        return bool((phone or account) and not re.search(r"密码|pass", hint))
    if re.search(r"密码|password", hint):
        return True
    return key == "phone" and bool(account and not phone)


def click_kind(meta, method, filled):
    """Only classify actions for scope, challenge handling and attempt accounting."""
    label = compact(meta["text"])
    if meta["type"] in ("file", "reset"):
        raise Unsafe("不能上传或重置")
    if kind := auxiliary(meta, label, filled):
        return kind
    if filled and not meta.get("in_form", meta["login"] and not meta["nav"]):
        raise Unsafe("已填写信息，请在登录表单或弹窗中操作")
    if meta["editable"] or meta["checkbox"] or re.search("显示密码|隐藏密码|查看密码|刷新验证码", label):
        return "focus"
    if SEND.search(label) or SEND.search(compact(meta.get("handlers", ""))):
        return "send"
    if not filled:
        return "entry"
    return "advance"


def consent(meta, label, filled):
    if meta["checkbox"] or TERMS.search(label):
        terms = label or meta["near"]
        if re.search("第三方|营销|推送|推广", terms) and filled:
            raise Unsafe("不是本站登录协议")
        if TERMS.search(terms):
            return "consent"
        if filled:
            raise Unsafe("请核对勾选项")


def auxiliary(meta, label, filled):
    if kind := consent(meta, label, filled):
        return kind
    if (meta["role"] == "tab" and meta["login"]) or re.search(r"切换(?:登录|账号|方式)|其他登录方式|^(?:个人用户|自然人|个人|(?:短信|手机|验证码|账号|密码|账密|扫码|账号密码)登录)$", label):
        if not meta.get("submit"):
            return "switch"
    if meta["in_modal"] and not (LOGIN.search(label) or SEND.search(label) or (meta.get("submit") and meta["password"])):
        return "dismiss"


TARGETED = ("fill", "click", "drag")
ACTIONS = (*TARGETED, "click_at", "fill_at", "scroll", "wait", "back", "done", "needs_owner")


def valid_reason(reason):
    return isinstance(reason, str) and 0 < len(reason.strip()) <= 80


def valid_point(plan):
    return all(type(n) in (int, float) and 0 <= n <= 1000 for n in (plan.get("x"), plan.get("y")))


def rejection(plan, keys, targets):
    if not isinstance(plan, dict) or plan.get("action") not in ACTIONS:
        return "请只返回一步 JSON，action 必须是列出的操作"
    act = plan["action"]
    required = {"action"}
    if act.endswith("_at") or (act == "fill" and "target_id" not in plan):
        required.update(("x", "y"))
        if not valid_point(plan):
            return "请给出截图中 0 到 1000 的 x 和 y 坐标"
    elif act in TARGETED:
        required.add("target_id")
        if type(plan.get("target_id")) is not int or plan["target_id"] not in targets:
            return "target_id 必须是当前可见的整数编号，无编号请用坐标"
    if act in ("fill", "fill_at"):
        required.add("field_key")
        if plan.get("field_key") not in keys:
            return "field_key 只能选 " + "、".join(keys)
    if act == "needs_owner":
        required.add("reason")
        if not valid_reason(plan.get("reason")):
            return "请用 1 到 80 字的 reason 说明需要帮助的原因"
    if plan.keys() - {"method"} != required:
        return "本步只需 " + "、".join(sorted(required)) + "，不要返回额外字段"
    return ""
