// Synthetic click paths. Each element lists the CSS selectors it matches in the fixture.
const fs = require('node:fs');
const listeners = {};
const view = {getComputedStyle: () => ({})};
global.window = {addEventListener: (name, handler) => { listeners[name] = handler; }};
global.document = {defaultView: view};
global.Element = class {
  constructor(tag, text = '', parent = null, selectors = []) {
    this.nodeType = 1;
    this.localName = tag;
    this.text = text;
    this.parentElement = parent;
    this.selectors = [tag, ...selectors];
    this.children = [];
    this.attrs = {};
    this.ownerDocument = document;
    parent?.children.push(this);
  }
  get innerText() { return this.text + this.children.map(el => el.innerText).join(' '); }
  matches(css) { return css.split(',').some(sel => this.selectors.includes(sel)); }
  closest(css) { return this.matches(css) ? this : this.parentElement?.closest(css); }
  getAttribute(key) { return this.attrs[key] ?? null; }
  hasAttribute(key) { return key in this.attrs; }
  getRootNode() { return document; }
  querySelector(css) { return this.children.find(el => el.matches(css) || el.querySelector(css)); }
  get childNodes() { return [{nodeType: 3, data: this.text}, ...this.children]; }
};
global.HTMLFormElement = class extends Element {
  calls = 0;
  submit() { this.calls++; }
  requestSubmit() { this.calls++; }
};
require('../scripts/browser_submit_guard.js');
const probe = eval(fs.readFileSync(0, 'utf8'));
const form = new HTMLFormElement('form');
const node = (...args) => new Element(...args);
const control = (tag, text, parent) => node(tag, text, parent, ['[onclick]']);
const nav = node('nav');
const link = node('a', '递交申请');
link.attrs.href = '/apply';
link.protocol = 'https:';
const label = node('label', '我承诺所提交的材料真实有效', form);
const tick = node('input', '', label);
tick.type = 'checkbox';
tick.labels = [label];
label.control = tick;
const date = node('button', '确定', form);
date.type = 'button';
const submit = node('button', '确定', form);
submit.type = 'submit';
form.elements = [submit, date];
const group = node('div', '', form, ['[class*=btn]']);
const cancel = control('div', '取消', group);
const dispatch = control('div', '提交', group);
const modal = node('div', '', null, ['.modal', '[tabindex]', '[tabindex="-1"]']);
const notice = node('p', '送达地址确认书，确认后可提交立案', modal);
const sign = control('span', '引入签章', modal);
const close = node('button', '关闭', modal);
const ok = node('button', '确定', modal);
node('button', '确认提交', modal);

const results = [];
function click(el, expected = 'allow') {
  const path = [];
  for (let n = el; n; n = n.parentElement) path.push(n);
  delete window.__DSH_SUBMIT_BLOCKED__;
  listeners.click({composedPath: () => path, preventDefault() {}, stopImmediatePropagation() {}});
  results.push({label: el.innerText, expected, blocked: !!window.__DSH_SUBMIT_BLOCKED__, context: probe(el)});
}
for (const el of [label, tick, link, control('li', '递交申请', nav), date, cancel, sign, close, ok]) click(el);
click(node('span', '确定', submit, ['[class*=btn]']), 'pre_submit_pause');
click(node('span', '递交材料', link, ['[class*=btn]']));
click(group);
click(modal);
const groupWithButtons = node('div', '', form, ['[class*=btn]']);
const nestedClose = control('span', '关闭', groupWithButtons);
control('span', '撤回申请', groupWithButtons);
click(nestedClose);
click(groupWithButtons);
const longWrapper = node('div', '提交'.repeat(30), form, ['[tabindex]']);
click(node('span', '取消', longWrapper));
tick.type = 'radio';
click(tick);
click(label);
for (const role of ['tab', 'menuitem']) click(node('div', '递交申请', null, ['[role=' + role + ']']));
for (const name of ['我要申报', '网上申报', '在线提交', '申报入口', '提交材料清单', '提交材料说明', '提交材料须知'])
  click(control('li', name));
for (const el of [dispatch, submit, control('div', '确认报送', form)]) click(el, 'pre_submit_pause');
for (const href of ['#', 'javascript:void(0)', '/apply']) {
  link.attrs.href = href;
  link.protocol = href.startsWith('javascript') ? 'javascript:' : 'https:';
  if (href === '/apply') link.attrs.onclick = 'handler()';
  click(link, 'pre_submit_pause');
}
for (const text of ['确认提交吗？', '提交后不可修改', '是否报送材料？']) {
  notice.text = text;
  click(ok, 'pre_submit_pause');
}
label.text = '同意撤回申请';
tick.type = 'radio';
click(label, 'pause_ask_user');
click(tick, 'pause_ask_user');
listeners.keydown({key: 'Enter', composedPath: () => [date], preventDefault() {}, stopImmediatePropagation() {}});
if (window.__DSH_SUBMIT_BLOCKED__.kind !== 'enter') throw Error('unguarded Enter');
form.submit();
form.requestSubmit();
if (form.calls) throw Error('unguarded form dispatch');
const output = process.argv[2] === 'review'
  ? require('./web_gate_review.cjs')({node, probe, listeners, modalId: eval(process.argv[3])})
  : results;
process.stdout.write(JSON.stringify(output));
