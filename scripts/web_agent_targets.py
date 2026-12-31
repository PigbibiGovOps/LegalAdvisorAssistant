"""Resolve browser click targets and read their live control context."""
from __future__ import annotations

import json
from typing import Any

import modal_resolver as mr


def _exact_label_locator(scope: Any, label: str) -> Any | None:
    for role in ("button", "link"):
        loc = scope.get_by_role(role, name=label, exact=True)
        if loc.count() == 1:
            return loc
    loc = scope.get_by_text(label, exact=True)
    if loc.count() == 1:
        return loc
    return None


def _resolve_target_locator(page: Any, target_el: dict[str, Any] | None, action: dict[str, Any]) -> Any | None:
    """Use an observed selector or exact accessible label, never a planner selector."""
    selector = str((target_el or {}).get("selector") or "")
    label = str((target_el or {}).get("text") or action.get("target_label") or "").strip()
    for scope in mr._iter_page_frames(page):
        try:
            if scope is not page and not scope.evaluate("() => !!window.top.document"):
                continue
            if selector and not selector.startswith("text="):
                loc = scope.locator(selector)
                if loc.count() == 1:
                    return loc
            if label:
                loc = _exact_label_locator(scope, label)
                if loc is not None:
                    return loc
        except Exception:
            continue
    return None


# Both hit-testing and redaction use CSS viewport coordinates. Complex frame transforms
# need a coordinate mapping we cannot verify. Leave them opaque to the click policy.
_FRAME_OFFSET = """function frameOffset(el) {
    const view = el.ownerDocument.defaultView;
    const style = view.getComputedStyle(el);
    if (parseFloat(style.paddingLeft) || parseFloat(style.paddingTop)) return null;
    for (let node = el; node; node = node.parentElement || node.getRootNode().host) {
        const s = view.getComputedStyle(node);
        if (s.transform !== "none" || s.rotate !== "none" || s.scale !== "none" || s.perspective !== "none" ||
            (s.zoom && s.zoom !== "normal" && Number(s.zoom) !== 1)) return null;
    }
    const r = el.getBoundingClientRect();
    return [r.left + el.clientLeft, r.top + el.clientTop];
}"""

_POINT_TARGET = """([x, y]) => {
""" + _FRAME_OFFSET + """
    let doc = document;
    for (;;) {
        let el = doc.elementFromPoint(x, y);
        while (el?.shadowRoot) {
            const inner = el.shadowRoot.elementFromPoint(x, y);
            if (!inner || inner === el) break;
            el = inner;
        }
        if (!el?.matches("iframe,frame") || !el.contentDocument) return el;
        const offset = frameOffset(el);
        if (!offset) return el;
        x -= offset[0];
        y -= offset[1];
        doc = el.contentDocument;
    }
}"""

_CLICK_CONTEXT = r"""el => {
  const native = 'button,input,a,select,textarea,label';
  const semantic = native + ',[role=button],[role=tab],[role=menuitem]';
  const custom = '[onclick],[tabindex],[class*=btn]';
  const dialog = """ + json.dumps(mr.MODAL_CONTAINER_CSS) + r""" + ',dialog,.popup,.ant-modal,[class$="-modal"],[class$="-dialog"]';
  const navigation = 'nav,menu,[role=navigation],[role=menu],[role=menubar],[role=tablist],.nav,.menu,.tabs,.tab-list,.navbar,.el-menu,.el-tabs__nav';

  function isControl(el) {
    if (el === el.ownerDocument.body || el === el.ownerDocument.documentElement) return false;
    if (el.matches(native)) return true;
    if (el.closest(native) && !el.matches(semantic + ',[onclick]') && typeof el.onclick !== 'function') return false;
    if (el.matches('[tabindex="-1"]') || el.matches(dialog)) return false;
    if (el.matches('[class*=btn]') && Array.from(el.children).filter(child => child.innerText?.trim()).length > 1) return false;
    return (el.matches(semantic) || el.matches(custom) || typeof el.onclick === 'function') &&
      (el.matches('[role=button]') || (el.innerText || '').trim().length <= 40) &&
      !el.querySelector(semantic + ',' + custom + ',[role=checkbox],[role=radio]') &&
      !el.matches('[class*=btn-group],[class*=btn_group]');
  }

  function cleanCjkSpaces(s) {
    return s.trim().replace(/(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])/g, '');
  }

  function ownLabels(el, tickLabel = false) {
    if (!el) return [];
    // A button is one control whatever its label length; long links and wrappers are usually content.
    const whole = tickLabel || el.matches('button,input,[role=button]');
    return [el.innerText, el.getAttribute('aria-label'), el.title,
      el.matches('button,input[type=submit],input[type=image],input[type=button]') && el.value]
      .filter(v => typeof v === 'string').map(cleanCjkSpaces).filter(v => v && (whole || v.length <= 40));
  }

  function nearestModal(el) {
    for (let node = el; node; node = node.parentElement || node.getRootNode().host || node.ownerDocument.defaultView.frameElement) {
      if (node.matches(dialog)) return node;
      const style = node.ownerDocument.defaultView.getComputedStyle(node);
      if (['fixed', 'absolute'].includes(style.position) && Number(style.zIndex) >= 10 && !isControl(node)) return node;
    }
    return null;
  }

  function modalNotice(modal) {
    function noticeText(node) {
      if (node.nodeType === 3) return node.data;
      if (node.nodeType !== 1 || node.matches('script,style,[hidden],[aria-hidden=true]')) return '';
      if (node !== modal && (isControl(node) || node.matches(dialog))) return '';
      const style = node.ownerDocument.defaultView.getComputedStyle(node);
      if (style.display === 'none' || style.visibility === 'hidden') return '';
      return Array.from(node.childNodes, noticeText).join('');
    }
    return modal ? cleanCjkSpaces(noticeText(modal)) : '';
  }

  function isNavigation(el, modal) {
    const href = el.getAttribute('href')?.trim();
    if (!modal && el.matches('a') && href && href !== '#' && /^https?:$/.test(el.protocol) &&
        !el.hasAttribute('onclick') && typeof el.onclick !== 'function') return true;
    return el.matches('[role=tab],[role=menuitem]') || !!el.closest(navigation);
  }

    let control = null;
    for (let node = el; node; node = node.parentElement || node.getRootNode().host) {
        if (isControl(node)) { control = node; break; }
    }
    if (!control && el.matches('span,div,li,uni-view,uni-text') && (el.innerText || '').trim().length <= 40 &&
        !el.matches(custom + ',' + dialog) && !el.querySelector(semantic + ',' + custom)) control = el;
    const linked = control?.closest('button') || (control?.matches('label') ? control.control : control);
    const form = linked?.form || control?.closest('form');
    const modal = nearestModal(control);
    const action = (form?.getAttribute('action') || '').split(/[?#]/)[0];
    const buttons = Array.from(form?.elements || []).filter(b => /^(submit|image)$/.test(b.type));
    const clearLabels = buttons.length && buttons.every(b => [b.innerText, b.value, b.getAttribute('aria-label'), b.title]
        .some(v => /^(登录|登陆|搜索|查询|login|sign in|search)$/i.test((v || '').trim())));
    const loginOrSearch = !!form && (form.matches('[role=search]') ||
        /(?:^|\/)(?:login|signin|search)(?:[./]|$)/i.test(action) || clearLabels);
    const names = ownLabels(control);
    if (linked !== control) names.push(...ownLabels(linked));
    if (/^(checkbox|radio)$/.test(linked?.type))
        Array.from(linked.labels || []).forEach(label => names.push(...ownLabels(label, true)));
    return {text: names[0] || '', ancestor_labels: names.slice(1), tag: el.localName,
            type: !form && /^(submit|image)$/.test(linked?.type) ? 'button' : linked?.type || '',
            navigation: !!control && isNavigation(control, modal),
            login_or_search: loginOrSearch, in_modal: !!modal, modal_text: modalNotice(modal),
            modal_id: (""" + mr.MODAL_ID_JS + r""")(modal),
            unresolved: el.matches('canvas,iframe,frame,object,embed')};
}"""


def _resolve_click(page: Any, observed: dict[str, Any] | None, action: dict[str, Any]) -> tuple[Any, dict, Any]:
    """Bind one handle and its live context. Only an opaque pixel target needs a mouse point."""
    point = None
    try:
        xy = action.get("click_xy")
        if xy is None and (observed or {}).get("_node"):
            import form_controls
            node = observed["_node"]
            if not form_controls.live(node):
                return None, {"unresolved": True}, None
            return node, form_controls.context(node), None
        if xy is None:
            loc = _resolve_target_locator(page, observed, action)
            if loc is not None:
                handle = loc.element_handle(timeout=1500)
                return handle, handle.evaluate(_CLICK_CONTEXT), None
            rect = (observed or {}).get("rect")
            if rect:
                point = (rect["x"] + rect["w"] / 2, rect["y"] + rect["h"] / 2)
        else:
            x, y = map(float, xy)
            vp = getattr(page, "viewport_size", None) or page.evaluate("() => ({width: innerWidth, height: innerHeight})")
            point = (x * vp["width"] / 1000, y * vp["height"] / 1000) if max(x, y) <= 1000 else (x, y)
        if point is not None:
            handle = page.evaluate_handle(_POINT_TARGET, point).as_element()
            if handle is not None:
                import form_controls
                return handle, form_controls.context(handle), point
    except Exception:
        pass
    return None, {"unresolved": True}, point


def observed_target(obs: dict, plan: dict) -> dict | None:
    try:
        tid = int(plan.get("target_id", -1))
        for e in obs.get("elements") or []:
            if e["id"] == tid:
                return e
    except (TypeError, ValueError):
        pass
    return None


def matches_instruction(target: dict | None, plan: dict, obs: dict) -> bool:
    return bool(target and target.get("text") == plan.get("target_label")
                and obs.get("modal_id") and target.get("modal_id") == obs["modal_id"])


def modal_button_plan(obs: dict, label: str) -> dict:
    target_id = next((e["id"] for e in obs["elements"] if e["in_modal"] and e["text"] == label), -1)
    return {"action": "click", "target_label": label, "target_id": target_id}


# Shared by listing, point resolution and revalidation of pinned login controls.
_LOGIN_DOM = r"""
    const parent = n => n.parentElement || n.getRootNode().host;
    const closest = (n, selector) => {
        for (; n; n=parent(n)) if (n.matches(selector)) return n;
    };
    const hitAt = (x,y) => {
        let n = document.elementFromPoint(x,y);
        while (n?.shadowRoot) {
            const child = n.shadowRoot.elementFromPoint(x,y);
            if (!child || child === n) break;
            n = child;
        }
        return n;
    };
    const reachable = el => {
        const r = el.getBoundingClientRect();
        if (!r.width || !r.height || !el.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})) return false;
        const hit = hitAt(r.x+r.width/2,r.y+r.height/2);
        if (hit?.matches('label') && hit.control === el) return true;
        for (let n=hit; n; n=parent(n)) if (n === el) return true;
        return false;
    };
    const dialogSel = 'dialog,[aria-modal=true],[role=alertdialog],[role=dialog],uni-modal,.uni-modal,.fd-com-layer-content,.el-dialog,.el-message-box,.ant-modal,.modal,.popup,.dialog';
    const overlay = el => {
        const dlg = closest(el, dialogSel);
        if (dlg) return dlg;
        for (let n=el; n && !n.matches('body,html'); n=parent(n)) {
            const style = getComputedStyle(n);
            if (n.matches('nav,header,footer,[role=navigation],[role=banner],[class*=header i],[class*=navbar i],[class*=topbar i],[class*=sidebar i],[class*=tabbar i],[class*=footer i]')) return;
            if (style.position === 'fixed' || (style.position === 'absolute' && +style.zIndex >= 10)) {
                const br = n.getBoundingClientRect();
                if (br.top <= 4 && br.width >= innerWidth * 0.85 && br.height <= 96) return;
                return n;
            }
        }
    };
    const native = 'button,input,select,textarea,a,[role=button],[role=tab],[role=checkbox],[role=radio],[role=slider]';
    const labelOf = n => (n.innerText || n.getAttribute('aria-label') || n.title || n.alt || '').trim();
    const single = el => {
        if (el.matches('input,select,textarea,[role=slider]')) return true;
        if (el.querySelector(native)) return false;
        const labels = Array.from(el.children).filter(n => labelOf(n) && n.getClientRects().length);
        return labels.length < 2 && !/[\r\n]/.test(labelOf(el));
    };
    const leaf = el => !el.matches('html,body,form,main,section,article,header,footer,nav,iframe,dialog') &&
        !el.children.length && labelOf(el).length > 0 && labelOf(el).length <= 40;
    const resolve = hit => {
        if (!hit) return null;
        const control = closest(hit,native);
        if (control) return single(control) ? control : null;
        for (let n=hit; n && !n.matches('body,html,form'); n=parent(n)) {
            if (!single(n)) break;
            if (n.matches('label') && n.control) return n.control;
            if (n.matches('[onclick],[tabindex]') || typeof n.onclick === 'function' ||
                getComputedStyle(n).cursor === 'pointer') return n;
        }
        return leaf(hit) ? hit : null;
    };
"""

_LOGIN_LIST = _LOGIN_DOM + r"""
    const front = [], rest = [];
    const visit = root => {
        for (const el of root.querySelectorAll('*')) {
            if (el.shadowRoot) visit(el.shadowRoot);
            if (el.matches('html,body,script,style,template,input[type=hidden],:disabled,[aria-disabled=true]')) continue;
            if (closest(parent(el),native)) continue;
            const explicit = el.matches(sels + ',' + extra);
            if (!explicit && !el.matches('div,span,li,i,img,uni-view,uni-text') && !el.onclick) continue;
            if (!reachable(el) || !single(el)) continue;
            const modal = overlay(el);
            if (!explicit && !(modal && leaf(el)) && resolve(el) !== el) continue;
            if (!explicit && !modal && !el.onclick && getComputedStyle(el).cursor !== 'pointer') continue;
            (modal ? front : rest).push(el);
        }
    };
    visit(document);
    return front.concat(rest).slice(0,maxItems);
"""

_CONTROL_HEAD = """([maxItems, extra]) => {
    const sels = "input, textarea, select, button, a, [role='button'], [role='textbox'], [role='tab'], [role='checkbox'], [role='radio'], span[class*='btn'], div[class*='btn'], .el-button, .ant-btn, .uni-button";
"""
_PINNED_CONTROLS = _CONTROL_HEAD + _LOGIN_LIST + "}"
