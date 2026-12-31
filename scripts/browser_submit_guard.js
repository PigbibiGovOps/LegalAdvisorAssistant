/* Generic browser safety net. Final submissions belong to the approved channel adapter. */
(() => {
  if (window.__DSH_SUBMIT_GUARD_INSTALLED__) return;
  window.__DSH_SUBMIT_GUARD_INSTALLED__ = true;

  const dispatch = /提交|递交|申报|报送|上报|寄出|发送|submit|\bsend\b/i;
  const explicitDispatch = /^(?:(?:确认|确定|立即|正式|最终)(?:提交|递交|申报|报送|上报|寄出|发送)|(?:提交|递交|申报|报送|上报|寄出|发送|submit|send)$)/i;
  const harmless = /^(?:(?:查看|查询)?提交(?:记录|历史|指南|(?:材料)?(?:清单|说明|须知))|查看已提交(?:的?申请)?|我要申报|网上申报|在线提交|申报入口|暂存|保存草稿)$/;
  const confirm = /^(?:确定|确认|完成|办理|是|OK)$/i;
  const risky = /缴费|支付|付款|撤诉|撤回起诉|撤回申请|和解|注销|删除|签收|放弃|作废|解除|同意撤|人脸识别|实人核验|刷脸|\bpay\b|payment|checkout|delete|\bconfirm\s+order\b/i;

  const native = 'button,input,a,select,textarea,label';
  const semantic = native + ',[role=button],[role=tab],[role=menuitem]';
  const custom = '[onclick],[tabindex],[class*=btn]';
  const dialog = 'dialog,[role=dialog],[aria-modal=true],.modal,.dialog,.popup,.el-dialog,.ant-modal,.layui-layer,[class$="-modal"],[class$="-dialog"]';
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

  function assertionHandoff(form, action) {
    if (form.method !== 'post' || !/(?:^|\/)(?:acs|AssertionConsumerService)(?:\.[a-z0-9]+)?\/?$/i.test(action))
      return false;
    const fields = Array.from(form.elements).filter(el => el.name && !el.disabled);
    return fields.some(el => el.name === 'SAMLResponse' && el.value) &&
      fields.every(el => el.type === 'hidden' && /^(?:SAMLResponse|RelayState)$/.test(el.name));
  }

  function loginOrSearch(form) {
    if (!form) return false;
    const action = (form.getAttribute("action") || "").split(/[?#]/)[0];
    const controls = Array.from(form.elements).filter(el => /^(?:submit|image)$/.test(el.type));
    const clearLabels = controls.length > 0 && controls.every(el =>
      ownLabels(el).some(v => /^(?:登录|登陆|搜索|查询|login|sign in|search)$/i.test(v)));
    return form.matches('[role=search]') || /(?:^|\/)(?:login|signin|search)(?:[./]|$)/i.test(action)
      || clearLabels || assertionHandoff(form, action);
  }

  function finalControl(el) {
    const linked = el.closest('button') || (el.matches('label') ? el.control : el);
    const names = [...ownLabels(el), ...ownLabels(linked)];
    const tick = /^(checkbox|radio)$/.test(linked?.type);
    if (tick) Array.from(linked.labels || []).forEach(label => names.push(...ownLabels(label, true)));
    if (names.some(v => risky.test(v))) return true;
    const form = linked?.form || el.closest('form');
    if (form && /^(submit|image)$/.test(linked?.type) && !loginOrSearch(form)) return true;
    const modal = nearestModal(el);
    if (tick) return false;
    if (names.some(v => explicitDispatch.test(v))) return true;
    if (isNavigation(el, modal)) return false;
    if (names.some(v => !harmless.test(v) && dispatch.test(v))) return true;
    const notice = /(?:(?:是否|即将|将要|一旦).{0,12}|(?:确认|确定)(?:要|现在|立即)?)(?:提交|递交|申报|报送|上报|寄出|发送)|(?:提交|递交|申报|报送|上报|寄出|发送)(?:后|.{0,12}(?:吗|么|[？?]))/;
    return names.some(v => confirm.test(v)) && notice.test(modalNotice(modal));
  }

  function block(kind, label, event) {
    window.__DSH_SUBMIT_BLOCKED__ = { kind, label, at: new Date().toISOString() };
    console.warn("[DSH] 已拦截提交操作，请通过审批后提交。");
    if (event) {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }

  function findGuardedControl(event) {
    const path = event.composedPath().filter(el => el instanceof Element);
    const target = path[0];
    return path.find(isControl) || (target?.matches('span,div,li') &&
      (target.innerText || '').trim().length <= 40 && !target.matches(custom + ',' + dialog) && !target.querySelector(semantic + ',' + custom) && target);
  }

  for (const evName of ["click", "pointerdown", "mousedown", "mouseup"]) {
    window.addEventListener(evName, event => {
      const control = findGuardedControl(event);
      if (control && finalControl(control)) block(evName, ownLabels(control)[0] || "", event);
    }, true);
  }

  window.addEventListener("keydown", event => {
    if (event.key === "Enter" || event.key === " " || event.key === "Spacebar") {
      const control = findGuardedControl(event);
      if (control && finalControl(control)) {
        block(event.key === "Enter" ? "enter" : "space", ownLabels(control)[0] || "", event);
        return;
      }
    }
    if (event.key !== "Enter") return;
    const el = event.composedPath()[0];
    const form = el.form || el.closest?.("form");
    if (form && !loginOrSearch(form) && !el.matches("textarea,[contenteditable=true]")) {
      block("enter", "", event);
    }
  }, true);

  window.addEventListener("submit", event => {
    if (!loginOrSearch(event.target)) block("form_submit", "", event);
  }, true);

  for (const name of ["submit", "requestSubmit"]) {
    const original = HTMLFormElement.prototype[name];
    if (!original) continue;
    HTMLFormElement.prototype[name] = function (...args) {
      if (!loginOrSearch(this)) return block(name, "");
      return original.apply(this, args);
    };
  }
})();
