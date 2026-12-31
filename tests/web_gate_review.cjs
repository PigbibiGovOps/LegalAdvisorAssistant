// Exercise the guard's registered listeners and the agent's live target probe.
module.exports = function review({node, probe, listeners, modalId}) {
  const delegated = node('a', '确认提交');
  delegated.attrs.href = '/next';
  delegated.protocol = 'https:';
  function blocked(el) {
    delete window.__DSH_SUBMIT_BLOCKED__;
    listeners.click({composedPath: () => [el], preventDefault() {}, stopImmediatePropagation() {}});
    return !!window.__DSH_SUBMIT_BLOCKED__;
  }

  const form = new HTMLFormElement('form');
  form.attrs.action = '/saml/acs';
  form.method = 'post';
  const assertion = node('input', '', form);
  Object.assign(assertion, {name: 'SAMLResponse', type: 'hidden', value: 'fixture'});
  form.elements = [assertion];
  function formPasses() {
    delete window.__DSH_SUBMIT_BLOCKED__;
    form.submit();
    form.requestSubmit();
    listeners.submit({target: form, preventDefault() {}, stopImmediatePropagation() {}});
    return !window.__DSH_SUBMIT_BLOCKED__;
  }
  const sso = formPasses() && form.calls === 2;
  form.elements = [];
  const bareAcsBlocked = !formPasses() && form.calls === 2;

  const outer = node('div', '', null, ['.ant-modal']);
  const inner = node('div', '', outer, ['.ant-modal-content']);
  const target = probe(node('button', '继续', inner));
  const longText = '我已认真阅读并知悉上述全部内容和相应的法律责任，现自愿确认以上信息真实无误并向受理机关正式提交本次申请材料';
  const long = [node('button', longText), node('div', longText, null, ['[role=button]'])];
  const longLink = node('a', longText);
  return {long: long.map(blocked), longTargets: long.map(probe), longLink: blocked(longLink), delegated: blocked(delegated), delegatedTarget: probe(delegated),
          order: blocked(node('button', 'Confirm order')), sso: sso && bareAcsBlocked,
          modalTarget: target, snapshotId: modalId(inner)};
};
