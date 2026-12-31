"""Number reachable form controls and verify state changes on the bound nodes."""
import hashlib

import ai_page_helper as aph
import form_binding as binding
from login_permissions import origin
from web_agent_targets import _CLICK_CONTEXT, _LOGIN_DOM, _POINT_TARGET

DRAFT = {"暂存", "保存草稿", "存为草稿", "Save draft"}

_CHOICES = r"""
    const tick = 'input[type=checkbox],input[type=radio]';
    const custom = '[role=checkbox],[role=radio],uni-checkbox,uni-radio,.el-checkbox,.el-radio,.ant-checkbox-wrapper,.ant-radio-wrapper,[aria-checked]';
    const drawn = 'span,i,uni-view,.uni-checkbox-input,.uni-radio-input,.el-checkbox__inner,.el-radio__inner,.ant-checkbox-inner,.ant-radio-inner';
    function icon(n) {
        if (!n || n.nodeType !== 1 || n.matches('input,button,a,select,textarea,label')) return false;
        const r = n.getBoundingClientRect(), small = v => v >= 8 && v <= 32;
        const glyph = v => /^[\uE000-\uF8FF○●◉□■☐☑✓✔]$/u.test(v);
        if (small(r.width) && small(r.height)) {
            const s = getComputedStyle(n), text = n.textContent.trim();
            if (n.matches('svg,img') || glyph(text) || (text.length<=1 && /icon|symbol/i.test(s.fontFamily))) return true;
            if (!text && (parseFloat(s.borderWidth) || parseFloat(s.borderRadius) || s.backgroundImage !== 'none')) return true;
        }
        return ['::before','::after'].some(a => {
            const s=getComputedStyle(n,a);
            if (['none','normal'].includes(s.content)) return false;
            return small(parseFloat(s.width) || parseFloat(s.fontSize)) &&
                small(parseFloat(s.height) || parseFloat(s.fontSize)) &&
                (s.content.length>2 || parseFloat(s.borderWidth) || parseFloat(s.borderRadius) || s.backgroundImage!=='none');
        });
    }
    function shaped(el) {
        const n = el.closest('svg') || el;
        if (!icon(n) || n.closest('button,a,[role=button],option,[role=option],nav,header,[role=navigation],[role=menu],[role=menubar],[role=tablist],[class*=menu i],[class*=nav i],[class*=header i],[class*=section-header i],[class*=exit i],[class*=logout i],[class*=back i],[class*=message i]')) return {};
        const nCls = String(n.className?.baseVal ?? n.className ?? '');
        if ((n.textContent || '').trim() === '*' || /required|decoration|\bfd-icon\b|\bline\b|location|arrow|\barr\b|uniui-|close|exit|search/i.test(nCls)) return {};
        const row = parent(n);
        if (!row) return {};
        const r = n.getBoundingClientRect();
        const near = dir => {
            let t=n[dir];
            while (t && (t.nodeType===8 || (t.nodeType===3 && !t.data.trim()))) t=t[dir];
            if (!t || icon(t) || t.nodeType===1 && t.matches('button,a,input,select,textarea')) return '';
            const range=document.createRange();
            range.selectNodeContents(t);
            const b=range.getBoundingClientRect();
            if (b.bottom<=r.top || b.top>=r.bottom || Math.max(r.left-b.right,b.left-r.right)>40) return '';
            return (t.innerText || t.textContent || '').trim();
        };
        const own = n.innerText?.trim() || '';
        const caption = (own.length>1 && !n.matches('svg') ? own : '') || near('nextSibling') || near('previousSibling');
        if (!caption) return {};
        const pairs = Array.from(row.children).filter(icon);
        const grouped = pairs.length>1 || Array.from(row.parentElement?.children || [])
            .filter(x=>Array.from(x.children).some(icon)).length>1;
        return {box:n,picture:n,wrapper:row,caption,type:grouped?'radio':'checkbox'};
    }
    function parts(el) {
        let label = el.closest('label,uni-label,.checklist-box');
        let box = el.closest(custom + ',.checkbox__inner,.radio__inner,.el-checkbox__inner,.el-radio__inner,.ant-checkbox-inner,.ant-radio-inner') || label;
        if (el.matches('button,a,select,textarea,input:not(' + tick + ')')) return {};
        let input = el.matches(tick) ? el : label?.control || box?.querySelector(tick);
        if (!input && !box && el.matches(drawn + ',div,[onclick]')) {
            const holder = el.querySelector(tick) ? el : el.parentElement;
            if (holder && !holder.matches('body,form') && holder.querySelectorAll(tick).length === 1 &&
                !holder.querySelector('button,a,select,textarea,input:not(' + tick + ')')) {
                box = holder;
                input = box.querySelector(tick);
            }
        }
        if (!box && !input && el.matches(drawn) && /checkbox|radio/i.test(el.className)) box = el;
        if (input && !input.matches(tick)) return {};
        label ||= input?.labels?.[0];
        box ||= label || input;
        if (!input && box && box.matches('label,uni-label,.checklist-box') && box.parentElement?.querySelectorAll(tick).length === 1)
            input = box.parentElement.querySelector(tick);
        if (!box || (!input && !box.matches(custom + ',' + drawn) && !box.querySelector(drawn))) return shaped(el);
        let caption = (box.innerText || label?.innerText || box.getAttribute('aria-label') || '').trim();
        if (!caption && box.parentElement && !box.parentElement.matches('body,form') &&
            box.parentElement.querySelectorAll('.checkbox__inner,.radio__inner,.el-checkbox__inner,.el-radio__inner,' + tick).length <= 1) {
            caption = (box.parentElement.innerText || '').trim();
        }
        const type = input?.type || box.getAttribute('role') || (/radio/i.test(box.localName + box.className) ? 'radio' : 'checkbox');
        const candidates = [box,...box.querySelectorAll(drawn)].filter(n => reachable(n) && !n.matches(tick));
        const picture = candidates.find(n => /inner|input|icon|mark/.test(n.className) ||
            !['none','normal'].includes(getComputedStyle(n,'::before').content)) ||
            candidates.find(n => !n.innerText?.trim()) || candidates[0];
        return {input,label,box,picture,caption,type};
    }
    function state(el, remember=false) {
        const p = parts(el);
        if (!p.box) return null;
        const holder = p.box.parentElement;
        const wrapper = holder?.querySelectorAll(tick).length === 1 && !holder.matches('form,body') ? holder : null;
        const nodes = [...new Set([p.input,p.label,p.box,wrapper,p.wrapper,p.picture,
            ...p.box.querySelectorAll(drawn+',svg,svg *,use,path')].filter(Boolean))];
        const checked = nodes.some(n => n.checked || n.getAttribute('aria-checked') === 'true' ||
            n.getAttribute('aria-selected') === 'true' ||
            /(^|[\s_-])(checked|selected|active|on)($|\s)/i.test(n.className));
        const style = n => [null,'::before','::after'].map(a => {
            const s = getComputedStyle(n,a);
            return [s.content,s.color,s.backgroundImage,s.backgroundColor,s.borderColor,s.transform,s.opacity,s.fill,s.stroke,n.getAttribute("fill"),n.getAttribute("href"),n.getAttribute("d")];
        });
        const classes=nodes.map(n=>[n.getAttribute('class'),n.getAttribute('aria-checked'),n.getAttribute('aria-selected')]);
        const picture=nodes.map(style);
        // A purely graphical choice has no readable boolean. Remember its observed
        // selected appearance for this document only, until the style changes.
        const marks=window.__formMarks ||= new WeakMap();
        const appearance=JSON.stringify([classes,picture]);
        // An SVG row may be replaced again by the next radio in a different group.
        const svg=window.__formSvgMarks ||= new Map();
        const key=p.box.matches('svg') && JSON.stringify([location.pathname, p.type, p.caption,
            p.wrapper?.parentElement?.firstElementChild?.innerText]);
        if (remember) {
            marks.set(p.box,appearance);
            if (key) svg.set(key,appearance);
        }
        return {checked:checked || marks.get(p.box)===appearance || (key && svg.get(key)===appearance), caption:p.caption,
            type:p.type, live:el.isConnected, classes, picture};
    }
"""

_LIST = "limit => {" + _LOGIN_DOM + _CHOICES + r"""
    const inModalList=[], main=[], seen=new Set();
    const uploadTile = '.fd-btn-add,.fd-upload-btn,.el-upload,.ant-upload';
    const controls = native + ',label,uni-button,uni-view[class*=btn],.uni-modal__btn,.selected-area,.uni-searchbar__box,' + uploadTile + ',[role=combobox],[role=option],.el-select,.ant-select,.el-select-dropdown__item,.ant-select-item-option,[onclick],[tabindex],[class*=btn]';
    const iconLeaf = el => !el.matches('html,body,form,main,section,article,header,footer,nav,iframe,dialog') &&
        labelOf(el).length > 0 && labelOf(el).length <= 40 && !/[\r\n]/.test(labelOf(el)) &&
        !el.querySelector(controls) && !Array.from(el.children).some(c => labelOf(c));
    const visit = root => {
        for (const el of root.querySelectorAll('*')) {
            if (el.shadowRoot) visit(el.shadowRoot);
            if (el.matches('html,body,script,style,:disabled,[aria-disabled=true],input[type=hidden]')) continue;
            if (!reachable(el) && !el.matches('input[type=file]')) continue;
            const p = parts(el);
            if (p.box) {
                const identity = p.input || p.box;
                if (seen.has(identity) || identity.disabled) continue;
                seen.add(identity);
            } else {
                if (closest(parent(el), native + ',' + uploadTile) || el.matches('label')) continue;
                if (el.matches('[class*=btn]') && el.children.length && !el.matches(native) && !el.matches(uploadTile) &&
                    (!single(el) || el.querySelector('[style*=cursor]') ||
                     Array.from(el.children).some(x=>(labelOf(x) || x.matches('[class*=btn]')) && getComputedStyle(x).cursor==='pointer'))) continue;
                if (!el.matches(controls) && !Array.from(el.childNodes).some(t=>t.nodeType===3 && /^(暂存|保存草稿|存为草稿|Save draft)$/.test(t.data.trim())) && !(el.onclick || ((leaf(el) || iconLeaf(el)) && (overlay(el) ||
                    getComputedStyle(el).cursor === 'pointer')))) continue;
            }
            (overlay(el) ? inModalList : main).push(el);
        }
    };
    visit(document);
    return inModalList.concat(main).slice(0,limit);
}"""

_OWNER = r"""
    function owner(list) {
        if (!list) return null;
        const root=list.getRootNode(), r=list.getBoundingClientRect();
        const controls=root.querySelectorAll('input,[role=combobox],.el-select,.ant-select,div,span');
        let best=56, match=null;
        for (const c of controls) {
            if (c.contains(list) || list.contains(c)) continue;
            if (list.id && [c.getAttribute('aria-controls'),c.getAttribute('aria-owns')].includes(list.id)) return c;
            if (!c.matches('input,[role=combobox],.el-select,.ant-select') &&
                !(leaf(c) && getComputedStyle(c).cursor==='pointer')) continue;
            const b=c.getBoundingClientRect();
            if (!b.width || !b.height || b.right<=r.left || b.left>=r.right) continue;
            const gap=Math.min(Math.abs(r.top-b.bottom),Math.abs(r.bottom-b.top));
            if (gap<best) {best=gap;match=c;}
            else if (gap===best) match=null;
        }
        return match;
    }
"""

_META = "nodes => {" + _LOGIN_DOM + _CHOICES + _OWNER + r"""
    const owners=new Map();
    const cleanRow = s => (s || '').trim().replace(/^[*＊\s]+|[:：*＊\s]+$/g,'').trim();
    return nodes.map((el,id)=>{
        const r=el.getBoundingClientRect(), p=parts(el), item=p.input || el;
        const type=p.type || el.type || '';
        let field=p.wrapper || p.box || el, first=field.parentElement?.firstElementChild;
        // The options of one question can stand in a box of their own, beside its caption.
        for (let i=0; i<4 && p.type==='radio' && first && !field.parentElement.matches('body,form') &&
             (first===field || first.querySelector(tick) || parts(first).box); i++) {
            field=field.parentElement; first=field.parentElement?.firstElementChild;
        }
        const area=field.getBoundingClientRect();
        const isPhNode = first && first !== field && first.matches('[class*=placeholder i]');
        const uniPh = isPhNode ? cleanRow(first.innerText) : '';
        let row=first && field!==first && !isPhNode && !first.querySelector('button,a,input,textarea,select,svg,[class*=btn]') &&
            !first.matches('button,a,input,textarea,select,h1,h2,h3,[role=option],[class*=btn],[onclick]') &&
            getComputedStyle(first).cursor!=='pointer' &&
            first.getBoundingClientRect().bottom>area.top && first.getBoundingClientRect().top<area.bottom
            ? cleanRow(first.innerText) : '';
        if (!row || (/^(请输入|请选择|请填写)$/.test(row) && row.length <= 4)) {
            const formItem = el.closest('.fd-sccl-item,.fd-com-form,.uni-forms-item,.el-form-item,.ant-form-item,.form-item');
            const lblNode = formItem?.querySelector('.fd-sccl-title,.fd-cl-title,.uni-forms-item__label,.el-form-item__label,.ant-form-item-label,label') ||
                (formItem?.matches('.fd-sccl-item') ? formItem.firstElementChild : null);
            if (lblNode && !lblNode.contains(el)) {
                const lblTxt = cleanRow(lblNode.innerText);
                if (lblTxt) row = lblTxt;
            }
        }
        if (!row && uniPh && !/^(请输入|请选择|请填写)$/.test(uniPh)) row = uniPh;
        if (!row && !p.box && !el.matches('input,textarea,select')) {
            const card = el.closest('.fd-case-item,[class*=case-item],[class*=card-item],[class*=list-item],tr,.el-card,.ant-card');
            if (card) {
                const cText = (card.innerText || '').replace(/\s+/g, ' ').trim();
                const cno = (cText.match(/[（(]20\d{2}[）)][^\s]{2,24}号/) || [])[0] || '';
                row = cleanRow(cno ? (cno + ' ' + cText.slice(0, 48)) : cText.slice(0, 56));
            }
        }
        const isUploadBtn = el.matches('.fd-btn-add,.fd-upload-btn,.el-upload,.ant-upload');
        const picker=el.matches('[role=combobox],.el-select,.ant-select,.selected-area') ||
            (el.matches('div,span,uni-view') && !isUploadBtn && !!(row || el.id || el.hasAttribute('name')) && getComputedStyle(el).cursor==='pointer' && !el.matches('[class*=btn]'));
        const caption=p.caption || (el.matches('textarea,select') ? '' : el.innerText) ||
            (isUploadBtn ? '上传文件' : '') ||
            (['button','submit'].includes(type) && el.value) || Array.from(item.labels||[],n=>n.innerText).join(' ') ||
            (el.matches('input,textarea,select') && el.previousElementSibling?.matches('label') && el.previousElementSibling.innerText);
        const list=el.matches('input,textarea,select') ? null : el.closest('[role=listbox],ul,ol');
        if (list && !owners.has(list)) owners.set(list,nodes.indexOf(owner(list)));
        return {id,row,picker,list_owner:owners.get(list),readonly:!!item.readOnly,tag:el.localName,type,name:item.name || item.getAttribute("name"),el_id:item.id,role:el.getAttribute('role'),
            cls:String(el.className).slice(0,80),text:(caption||'').trim(),placeholder:el.placeholder || uniPh,
            aria:el.getAttribute('aria-label') || el.title, checked:p.box && state(el).checked,
            in_modal:!!overlay(el),in_footer:!!el.closest('footer'),rect:{x:r.x,y:r.y,w:r.width,h:r.height}};
    });
}"""
_STATE = "el => {" + _LOGIN_DOM + _CHOICES + "return state(el)}"
_MARK = "el => {" + _LOGIN_DOM + _CHOICES + "state(el,true)}"
_PART = "(el,key) => {" + _LOGIN_DOM + _CHOICES + "return parts(el)[key] || null}"
_LIVE = "el => {" + _LOGIN_DOM + "return el.isConnected && (reachable(el) || el.matches('input[type=file]'))}"
_POINT = """el => {const r=el.getBoundingClientRect(); return [r.x+r.width/2,r.y+r.height/2]}"""
_VISUAL = """
    function paint(n) {
        const read = pseudo => {
            const s=getComputedStyle(n,pseudo);
            return [s.content,s.color,s.backgroundColor,s.backgroundImage,s.borderColor,s.opacity,
                s.transform,s.fill,s.stroke,s.visibility,s.display];
        };
        return [n.getAttribute('class'),n.getAttribute('src'),n.getAttribute('href'),n.getAttribute('d'),
            n.getAttribute('aria-expanded'),n.getAttribute('aria-checked'),n.getAttribute('aria-selected'),
            read(null),read('::before'),read('::after')];
    }
"""
_SIGNATURE = """el => {
    const nearby=[];
    for(let n=el; n && !n.matches('body,html'); n=n.parentElement || n.getRootNode().host) {
        nearby.push(paint(n));
        if (n.matches('p,li,tr,[role=row],.row,.form-item,.el-form-item') || nearby.length>=5) break;
    }
    if (el) nearby.push(...Array.from(el.querySelectorAll('i,svg,use,path,img,span')).slice(0,10).map(paint));
    const floating=[], scroll=[];
    for(const n of document.querySelectorAll('body *')) {
        if (n.scrollTop || n.scrollLeft) scroll.push([n.scrollLeft,n.scrollTop]);
        if (n.matches('dialog[open],[role=dialog],[role=listbox],[aria-modal=true],:popover-open') ||
            ['fixed','absolute'].includes(getComputedStyle(n).position)) {
            if (n.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})) floating.push(paint(n));
        }
    }
    return [location.href, document.body.innerText.slice(0,6000), scrollY, scroll, nearby, floating,
        Array.from(document.querySelectorAll('input,textarea,select,[aria-expanded],[aria-checked]'),
        n=>[n.checked, !!n.value, n.getAttribute('aria-expanded'), n.getAttribute('aria-checked')])];
""" + _VISUAL + "}"


def controls(page, limit, metadata):
    nodes = page.evaluate_handle(_LIST, limit)
    try:
        raw = nodes.evaluate(_META)
        refs = nodes.get_properties()
        return binding.numbered([dict(metadata(item, i), _node=refs[str(i)].as_element(), checked=item.get("checked"),
                                      row=aph.sanitize_text_for_ai(item.get("row") or "", max_chars=60),
                                      picker=item.get("picker"), readonly=item.get("readonly"), list_owner=item.get("list_owner"))
                                 for i, item in enumerate(raw)])
    finally:
        nodes.dispose()


def live(handle):
    return handle.evaluate(_LIVE)


def signature(page, handle=None):
    try:
        return page.evaluate(_SIGNATURE, handle)
    except Exception:
        return None


def is_choice(item):
    return bool(item and (item.get("choice") or item.get("tag") in ("input", "label")
                          and item.get("type") in ("checkbox", "radio")))


def context(handle):
    ctx = handle.evaluate(_CLICK_CONTEXT)
    if ctx.get("type") in ("submit", "image") or ctx.get("unresolved"):
        return ctx
    try:
        state = handle.evaluate(_STATE)
    except Exception:
        return ctx
    if not ctx.get("text") and not state:
        own = handle.evaluate("n => n.innerText?.trim()")
        if isinstance(own, str) and len(own) <= 40:
            ctx["text"] = own
    if ctx.get("text") in DRAFT and not handle.evaluate(_DRAFT_SAFE, sorted(DRAFT)):
        ctx["unavailable"] = True
    if state:
        ctx["choice"] = True
        ctx["text"] = ctx.get("text") or state["caption"]
        ctx["ancestor_labels"] = [*ctx.get("ancestor_labels", []), state["caption"]]
    return ctx


def safe(handle, policy, label="", *, choice=False):
    ctx = context(handle)
    if choice and not ctx.get("choice"):
        return False
    return policy.evaluate({"action":"click", "target_label":label}, target_el=ctx)["decision"] == "allow"


def point_click(page, handle, policy, *, choice=False):
    point = handle.evaluate(_POINT)
    hit = page.evaluate_handle(_POINT_TARGET, point).as_element()
    if not hit or not handle.evaluate("(n,h)=>n===h || n.contains(h)", hit):
        return False
    if not safe(handle, policy, choice=choice) or not safe(hit, policy, choice=choice):
        return False
    page.mouse.click(*point)
    return True


def cache(page, kind):
    value = origin(page.url)
    if not value:
        return "", ""
    return "form_" + hashlib.sha256(value.encode()).hexdigest(), kind


def dispatch(page, handle, target, point):
    if point is not None and (target or {}).get("unresolved"):
        page.mouse.click(*point)
    elif handle is not None:
        click_bound(page, handle, point, 8000)
    else:
        raise ValueError("无法定位需要点击的控件")


def click_bound(page, handle, point, timeout):
    if not point:
        handle.click(timeout=timeout)
        return
    hit = page.evaluate_handle(_POINT_TARGET, point).as_element()
    if not hit or not handle.evaluate("(n,h)=>n===h", hit):
        raise ValueError("目标已变化")
    page.mouse.click(*point)


def changed(before, after):
    if not after or not after["live"]:
        return False
    return after["checked"] or any(before[k] != after[k] for k in ("classes", "picture"))


_STEP = """() => [location.origin, location.pathname,
    document.querySelector('[aria-current=step],.is-process,.ant-steps-item-process')?.innerText,
    Array.from(document.querySelectorAll('input:not([type=hidden]),textarea,select,[role=combobox]'),
        n=>[n.localName,n.type,n.name,n.id])]"""


def replacement(page, key):
    from web_agent_runner import extract_page_elements_with_modal
    return (binding.exact(extract_page_elements_with_modal(page), key) or {}).get("_node")


def verified(page, handle, before, step, key=None):
    try:
        after = handle.evaluate(_STATE)
        if key and not (after and after["live"]) and page.evaluate(_STEP) == step:
            handle = replacement(page, key)
            after = handle and handle.evaluate(_STATE)
        if after and after["live"]:
            if not changed(before, after):
                return False
            if not after["checked"]:
                handle.evaluate(_MARK)
            return True
    except Exception:
        pass
    return auto_advanced(page, step)


def auto_advanced(page, step):
    # Auto-advance controls can replace the whole document, losing the original node.
    if not step:
        return False
    current = page.evaluate(_STEP)
    return bool(current and current[0] == step[0] and current[1:3] != step[1:3] and current[3]
                and current[3] != step[3] and not any(row[1] == "password" for row in current[3]))


def choose(page, handle, policy, item=None):
    first = handle.evaluate(_STATE)
    if not first or not first["live"]:
        return False
    if first["checked"]:
        return True
    step = page.evaluate(_STEP)
    key = cache(page, "radio" if first["type"] == "radio" else "checkbox")
    previous = aph.load_learned_selector(*key)
    order = ("input", "label", "picture", "centre")
    learned = order.index(previous) if previous in order else 0
    for index, method in enumerate(order):
        try:
            if not try_part(page, handle, policy, first["caption"], method, index < learned):
                continue
        except Exception:
            pass
        page.wait_for_timeout(140)
        if verified(page, handle, first, step, binding.bind(item) if item else None):
            remember(key, previous, method)
            return True
    return False


def try_part(page, handle, policy, caption, method, fast):
    part = "picture" if method == "centre" else method
    node = handle.evaluate_handle(_PART, part).as_element()
    if node is None or not safe(node, policy, caption, choice=True):
        return False
    if method == "input":
        node.check(timeout=180 if fast else 500)
    elif method == "centre":
        return point_click(page, node, policy, choice=True)
    else:
        node.click(timeout=250 if fast else 700)
    return True


def remember(key, previous, method):
    if key[0] and previous != method:
        try:
            aph.save_learned_selector(*key, method)
        except OSError:
            pass


def select(page, node, value, policy, item):
    if not value or not safe(node, policy):
        return False
    probe = node.evaluate_handle(_SUGGESTIONS, True)
    try:
        opened = probe.evaluate("a=>a.length")
    finally:
        probe.dispose()
    if not opened:
        node.click(timeout=1500)
    return suggest(page, node, value, policy, item)


_SEARCH = r"""n => {
    const hint=[n.placeholder,n.getAttribute('aria-label'),n.getAttribute('title'),
        n.parentElement?.querySelector('small,.hint,.help')?.innerText].join(' ');
    return n.matches('input:not([readonly]):not([type=file]):not([type=search])') && (!!n.closest('[role=combobox],[aria-autocomplete],[aria-controls],.el-select,.ant-select,.el-autocomplete') ||
        /列表.{0,4}选|输入.*选择|type to select/i.test(hint));
}"""
_SUGGESTIONS = """async (n,probe=false) => {""" + _LOGIN_DOM + _OWNER + r"""
    const stop=performance.now()+2000;
    const find = () => {
        const field=n.getBoundingClientRect();
        const root=n.getRootNode();
        const ids=[n.getAttribute('aria-controls'),n.getAttribute('aria-owns')].filter(Boolean);
        const lists = new Map();
        let best = Infinity;
        for (const tree of new Set([root,document])) {
            for (const el of tree.querySelectorAll('[role=listbox],ul,ol,datalist,div,section,uni-view')) {
                if (el.contains(n) || !el.children.length || el.closest('nav,footer,header,button,a')) continue;
                const r=el.getBoundingClientRect();
                const linked = ids.some(id=>root.getElementById(id)?.contains(el));
                const gap = Math.min(Math.abs(r.top-field.bottom),Math.abs(r.bottom-field.top));
                if (!r.width || !r.height || (!linked && (r.right<=field.left || r.left>=field.right || gap>55))) continue;
                if (!linked && ids.some(id=>root.getElementById(id))) continue;
                const semantic=el.matches('[role=listbox],ul,ol,[class*=dropdown],[class*=suggest],[class*=options],[class*=tree-dialog],[class*=selector]') ||
                    ['fixed','absolute'].includes(getComputedStyle(el).position) || ids.includes(el.id);
                const children=Array.from(el.children);
                if (!semantic && !children.every(c=>c.matches('[role=option],li') || getComputedStyle(c).cursor==='pointer')) continue;
                const items = Array.from(el.querySelectorAll('[role=option],li,.el-select-dropdown__item,.ant-select-item-option,.uni-select__selector-item,.uni-combox__selector-item,.item-text'));
                const anchor = !linked && el.matches('ul,ol,[role=listbox]') && owner(el);
                if (anchor && anchor!==n && !anchor.contains(n) && !n.contains(anchor)) continue;
                const distance = linked ? -1 : gap;
                if (distance>best || (!items.length && !semantic && !el.parentElement?.contains(n))) continue;
                if (!linked && !el.parentElement?.contains(n) && !items.length && !children.every(c=>getComputedStyle(c).cursor==='pointer')) continue;
                for (const c of items.length ? items : children) {
                    if (c.matches('button,a,input,textarea,select,[role=button],[aria-disabled=true],:disabled') ||
                        c.querySelector('button,a,input,textarea,select,[role=button]') || !c.innerText?.trim() || !reachable(c)) continue;
                    if (!probe && /^(暂无(数据|选项|结果)|无数据|加载中|请选择|loading|no (data|results))[.。… ]*$/i.test(c.innerText.trim())) continue;
                    lists.set(c,distance);
                    best=distance;
                }
            }
        }
        const near=[...lists.keys()].filter(c=>lists.get(c)===best);
        return near.filter(c=>!near.some(other=>other!==c && c.contains(other)));
    };
    do {
        const items=find();
        if(probe || items.length) return items;
        await new Promise(resolve=>setTimeout(resolve,60));
    } while(n.isConnected && performance.now()<stop);
    return [];
}"""


def suggestion_index(texts, value):
    matches = [i for i, text in enumerate(texts) if text == value]
    if not matches:
        matches = [i for i, text in enumerate(texts) if value in text]
    return matches[0] if len(matches) == 1 else None


class SuggestionError(ValueError):
    pass


def options_message(names):
    return "可见选项：" + "、".join(aph.sanitize_text_for_ai(s, max_chars=24) for s in names[:8]) if names else "没有可用选项"


def accepted(page, node, option, name, item):
    selected = option.is_visible() and option.get_attribute("aria-selected") == "true"
    if option.is_visible() and not selected:
        return False
    if not item:
        return node.input_value().strip() == name
    if not live(node):
        node = replacement(page, binding.bind(item))
    if not node:
        return False
    text = (node.input_value() if item["tag"] == "input" else node.inner_text()).strip()
    return selected or text == name or (item["tag"] != "input" and name in text)


def suggest(page, node, value, policy, item=None):
    items = node.evaluate_handle(_SUGGESTIONS)
    names = []
    try:
        names = items.evaluate("a=>a.map(n=>n.innerText.trim())")
        index = suggestion_index(names, value)
        if index is None:
            raise SuggestionError("候选列表没有唯一匹配项")
        option = items.get_properties()[str(index)].as_element()
        if not live(option) or not safe(option, policy, names[index]) or option.inner_text().strip() != names[index]:
            raise SuggestionError("候选项已变化或不允许点击")
        option.click(timeout=1300)
        page.wait_for_timeout(150)
        if not accepted(page, node, option, names[index], item):
            raise SuggestionError("候选项未选中，请重新观察")
        return True
    except SuggestionError as exc:
        raise SuggestionError(f"{exc}。{options_message(names)}") from None
    except Exception:
        raise SuggestionError("候选项未生效。" + options_message(names)) from None
    finally:
        items.dispose()


_DRAFT_SAFE = """(n,words) => {""" + _LOGIN_DOM + r"""
    const named = el => {
        if (el.matches('input[type=button]')) return words.includes(el.value);
        const own=Array.from(el.childNodes).filter(c=>c.nodeType===3).map(c=>c.data).join('').trim();
        return words.includes(own) && el.innerText?.trim()===own;
    };
    if (!named(n) || !reachable(n)) return false;
    const duplicate = root => Array.from(root.querySelectorAll('*')).some(el =>
        (el!==n && named(el) && reachable(el)) || (el.shadowRoot && duplicate(el.shadowRoot)));
    if (duplicate(document)) return false;
    const risk=/submit|send|dispatch|payment|提交|递交|申报|报送|上报|寄出|发送|支付|缴费|签收|撤回|放弃|删除/i;
    const form=n.form || n.closest('form');
    if (form?.hasAttribute('action') || form?.onsubmit) return false;
    for(let b=n; b && !b.matches('body,html'); b=b.parentElement || b.getRootNode().host) {
        if (b.matches('[formaction],[type=submit],[type=image],:disabled,[aria-disabled=true]') ||
            b.matches('a[href]') && !['','#'].includes(b.getAttribute('href').trim()) ||
            b.type==='submit' || b.type==='image') return false;
        if (risk.test([b.id,b.name,b.getAttribute('aria-label'),b.title,b.getAttribute('onclick'),b.onclick,
            b.getAttribute('data-action'),b.getAttribute('data-command')].join(' '))) return false;
    }
    return true;
}"""
