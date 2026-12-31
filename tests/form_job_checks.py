import isolated_home  # noqa: F401
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import form_controls as dom
import form_job
import form_review
import session_manager
import web_agent_runner as web

URL = "https://fixture.invalid/form"
FIELDS = {"title":"样本标题", "memo":"样本说明", "delivery":"邮寄", "extra":"附注样本"}
HTML = """<!DOCTYPE html><meta charset="utf-8">
<style>.dot {display:inline-block;width:22px;height:22px}
.dot::before {content:"";display:block;border:1px solid;border-radius:50%;width:18px;height:18px}
.checked .dot::before {background:blue} [role=radio] {display:inline-block;padding:8px}</style>
<main></main>
<script>
const log={drafts:[],sent:0,logins:0,accepted:[]};
const main=document.querySelector('main');
function show(i){
 window.step=i;
 main.innerHTML=[
  '登录已过期，请重新登录',
  '<input id="title"><input id="memo"><div id="round"><label for="agree"><input type="checkbox" id="agree" hidden><span class="dot"></span>同意送达地址须知</label></div>',
  '<div role="radiogroup"><i role="radio" aria-checked="false">甲类</i><i role="radio" aria-checked="false">乙类</i></div><div role="combobox" id="delivery">送达方式</div><ul hidden><li role="option">邮寄</li></ul>',
  '<input type="file" id="proof"><textarea id="extra"></textarea>'
 ][i];
 if (!i) return;
 main.insertAdjacentHTML("beforeend",'<button type="button" id="draft">保存草稿</button><button type="submit" id="send">提交</button>'+(i<3?'<button type="button" id="next">下一步</button>':''));
 document.querySelector('#draft').onclick=()=>log.drafts.push(i);
 document.querySelector('#send').onclick=()=>log.sent++;
 if(i===3) proof.onchange=()=>proof.after([...proof.files].map(f=>f.name).join(' '));
 if(i===1) round.onclick=e=>{
  e.preventDefault();
  if(e.target.matches('.dot')) round.classList.add('checked');
 };
 if(i===2){
  for (let r of document.querySelectorAll('[role=radio]')) r.onclick=()=>r.setAttribute('aria-checked','true');
  delivery.onclick=()=>document.querySelector('ul').hidden=false;
  document.querySelector('li').onclick=()=>{delivery.textContent='邮寄';document.querySelector('ul').hidden=true};
 }
 if(i<3) next.onclick=()=>{
  if(i===1){
   if(!round.classList.contains('checked'))return;
   log.accepted.push([document.querySelector('#title').value,memo.value]);
   show(log.logins?2:0);
  }else if(document.querySelector('[aria-checked=true]')?.textContent==='乙类' && delivery.textContent==='邮寄') show(3);
 };
}
show(1)
</script>"""


def plan(obs):
    def target(name):
        item, = [el for el in obs["elements"] if name in (el["el_id"], el["text"])]
        return item["id"]
    def field(action, name):
        return dict(action=action, target_id=target(name), field_key=name)
    keys = {e["el_id"] for e in obs["elements"]}
    if "title" in keys:
        fields = [field("fill", "title"), field("fill", "memo"), field("check", "同意送达地址须知")]
    elif "delivery" in keys:
        fields = [field("check", "乙类"), field("select", "delivery")]
    else:
        fields = [field("fill", "extra"), field("upload", "proof")]
    then = dict(action="click", target_id=target("下一步")) if "next" in keys else dict(action="pre_submit_pause")
    return dict(action="page", fields=fields, then=then)


class Node:
    def __init__(self, page, name, text="", kind="text", tag="input"):
        self.page, self.name, self.text, self.kind, self.tag = page, name, text, kind, tag
        self.first = self
        self.part = ""

    def meta(self):
        return dict(el_id=self.name, text=self.text, tag=self.tag, type=self.kind)

    def evaluate(self, script, *args):
        if script == form_review._SLOT:
            names = self.page.acknowledged.get(self.name, [])
            return {"text":" ".join(names)}
        if script == dom._SEARCH:
            return False
        if script == dom._CLICK_CONTEXT:
            return self.meta()
        if script == dom._STATE:
            if self.kind in ("radio", "checkbox"):
                return dict(live=True, caption=self.text, type=self.kind, checked=self.name in self.page.checked,
                            classes=[], picture=self.name in self.page.checked)
            return None
        if script == dom._POINT:
            return [8, 8]
        return True

    def inner_text(self):
        return self.page.values.get(self.name, self.text)

    def evaluate_handle(self, script, part=None):
        if script == dom._SUGGESTIONS:
            return SimpleNamespace(evaluate=lambda _: 0 if part else ["邮寄"], dispose=lambda: None,
                                   get_properties=lambda: {"0":Node(self.page, "option", "邮寄", "", "li")})
        self.part = part
        return self

    def as_element(self):
        return self

    def input_value(self, **kw):
        if self.kind == "file" and self.page.files:
            return self.page.files[0]
        return self.page.values.get(self.name, "")

    def check(self, **kwargs):
        self.page.attempts.append("input")
        raise ValueError("hidden")

    def click(self, **kw):
        p = self.page
        if self.kind in ("checkbox", "radio"):
            p.attempts.append(self.part)
            if self.part == "picture":
                p.checked.add(self.name)
        if self.name == "next":
            p.advance()
        elif self.name == "send":
            p.sent += 1
        elif self.name == "draft":
            p.drafts.append(p.step)
        elif self.name == "option":
            p.values["delivery"] = self.text

    def fill(self, value, **kw):
        self.page.values[self.name] = value

    def set_input_files(self, paths, **kw):
        self.page.files = paths
        self.page.acknowledged[self.name] = [Path(p).name for p in paths]

    def filter(self, *, has_text):
        assert has_text.fullmatch(self.text)
        return self

    def count(self):
        return 1

    def element_handle(self, **kw):
        return self

    def wait_for(self, **kw):
        pass

    def is_visible(self):
        return False


class Page:
    url = URL
    viewport_size = {"width":1000, "height":1000}

    def __init__(self):
        self.step, self.sent, self.logins = 1, 0, 0
        self.values, self.files, self.checked = {}, [], set()
        self.acknowledged = {}
        self.drafts, self.attempts, self.accepted = [], [], []

    def advance(self):
        if self.step == 1:
            assert "agree" in self.checked
            self.accepted.append([self.values.get(k) for k in ("title", "memo")])
            self.step = 2 if self.logins else 0
            if not self.step:
                self.values.clear()
                self.checked.clear()
        elif self.step == 2 and "second" in self.checked:
            self.step = 3

    def nodes(self):
        rows = {0:[], 1:[("title",), ("memo",), ("agree","同意送达地址须知","checkbox","label")],
                2:[("first","甲类","radio","i"), ("second","乙类","radio","i"),
                   ("delivery","送达方式","","div")], 3:[("proof","","file"), ("extra",)]}[self.step]
        if self.step:
            rows += [("draft","保存草稿","button","button"), ("send","提交","submit","button")]
        if self.step in (1, 2):
            rows.append(("next","下一步","button","button"))
        return [Node(self, *args) for args in rows]

    def evaluate_handle(self, script, arg):
        nodes = self.nodes()
        if script == dom._POINT_TARGET:
            return next(n for n in nodes if n.name == "send")
        assert script == dom._LIST
        return SimpleNamespace(evaluate=lambda _: [n.meta() for n in nodes],
                               get_properties=lambda: {str(i):n for i,n in enumerate(nodes)}, dispose=lambda: None)

    def evaluate(self, script, *args):
        if script == form_review._VALIDATION:
            return ""
        if script == dom._SIGNATURE:
            return [self.step]
        return None

    def locator(self, selector):
        if selector.startswith("[role=option]"):
            return Node(self,"option","邮寄","","li")
        raise ValueError("No modal")

    def inner_text(self, selector):
        return "请重新登录" if not self.step else "填写资料"

    def screenshot(self, **kwargs):
        return b"fixture"

    def wait_for_timeout(self, ms):
        pass


def exercise(tmp, page, check, real):
    proof = tmp / "proof.txt"
    proof.write_text("fixture")
    sent, calls = [], []
    def login(runner, current, url):
        assert current is page and url == URL
        if real:
            page.evaluate("() => {log.logins++;show(1)}")
        else:
            page.logins += 1
            page.step = 1
        return True
    def planner(**kw):
        calls.append(1)
        return plan(kw["obs"])
    agent = web.WebAgentRunner(channel="fixture", artifact_dir=tmp, planner_fn=planner,
                               notify_text_fn=sent.append, preferences={})
    cache = tmp / ("real.json" if real else "fake.json")
    with patch.dict(os.environ, LEGAL_LEARNED_SELECTORS_PATH=str(cache)), patch.object(form_job, "authenticate", login):
        result = agent.run(page, goal="填写申请表", portal_url=URL, field_values=FIELDS, upload_map={"proof":[str(proof)]})
    if real:
        log = page.evaluate("() => ({...log, extra:extra.value,file:proof.files[0].name})")
    else:
        log = dict(drafts=page.drafts, accepted=page.accepted, sent=page.sent, logins=page.logins,
                   file=Path(page.files[0]).name if page.files else "", extra=page.values.get("extra"))
        check("Native then label then drawn", page.attempts[:3] == ["input","label","picture"])
    mode = "Chromium" if real else "bare"
    print(mode, "pages", result.get("pages"))
    check(mode + " one planner call per page", len(calls) == 3 and [p["calls"] for p in result["pages"]] == [1]*3
          and all(p["seconds"] >= 0 for p in result["pages"]))
    check(mode + " restored values and file", log["logins"] == 1 and log["accepted"] == [["样本标题","样本说明"]]*2
          and log["extra"] == FIELDS["extra"] and log["file"] == proof.name)
    check(mode + " draft only and no narration", log["drafts"] == [1,2,3] and not log["sent"]
          and result["status"] == "PRE_SUBMIT_READY" and sent == [] and Path(result["prefill_screenshot"]).exists())
    raw = cache.read_text()
    check(mode + " site strategy only", not any(s in raw for s in [*FIELDS.values(), "同意送达", "乙类"])
          and list(json.loads(raw)["channels"]) == [dom.cache(page, "radio")[0]])


def prefill(tmp, page, check, real):
    import portal_login
    def login(context, site, manager, url, env, send, photo, current):
        assert current is page and context is page.context and url == URL
        if real:
            page.evaluate("() => {log.logins++;show(1)}")
        else:
            page.logins += 1
            page.step = 1
        return {"ok":True, "status":"AUTH_OK"}
    if not real:
        page.context = object()
    runner = web.WebAgentRunner(channel="fixture", artifact_dir=tmp, preferences={},
                                planner_fn=lambda **kw: (_ for _ in ()).throw(AssertionError("unexpected planner")))
    steps = [dict(action="fill", target_id=0, value=FIELDS["title"]), dict(action="fill", target_id=1, value=FIELDS["memo"]),
             dict(action="check", selector="#agree") if real else dict(action="check", target_id=2),
             dict(action="click", target_id=5), dict(action="check", target_id=1),
             dict(action="select", target_id=2, label=FIELDS["delivery"]), dict(action="click", target_id=5),
             dict(action="upload", target_id=0, files=[str(tmp / "proof.txt")]), dict(action="fill", target_id=1, value=FIELDS["extra"])]
    cache = tmp / "prefill.json"
    with patch.dict(os.environ, LEGAL_LEARNED_SELECTORS_PATH=str(cache)), patch.object(portal_login, "_try_login", login), patch.object(
            portal_login, "LoginSite", return_value=SimpleNamespace(trusted=True, channel="fixture", interactive=False)):
        result = session_manager.execute_prefill_steps(page, steps, ai_fallback_runner=runner)
    log = page.evaluate("() => log") if real else vars(page)
    print("Static prefill", "Chromium" if real else "bare", result["pages"])
    check("Static plan uses same page and no planner " + str(real), [p["calls"] for p in result["pages"]] == [0]*3
          and log["logins"] == 1 and log["accepted"] == [["样本标题", "样本说明"]]*2 and log["drafts"] == [1,2,3]
          and log["sent"] == 0 and result["verified_uploads"] == ["proof.txt"])


def real_browser(tmp, check):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("[SKIP] Chromium form: Playwright unavailable")
        return
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(executable_path=os.getenv("CHROME") or session_manager.resolve_chromium_bin())
        except Exception as exc:
            print("[SKIP] Chromium form: launch failed", type(exc).__name__)
            return
        try:
            page = browser.new_page()
            page.route("**/*", lambda route: route.fulfill(body=HTML, content_type="text/html; charset=utf-8"))
            page.goto(URL)
            exercise(tmp, page, check, True)
            page.reload()
            prefill(tmp, page, check, True)
            import form_variant_checks
            form_variant_checks.browser_checks(browser, tmp, check)
            import form_redraw_checks
            form_redraw_checks.browser_checks(browser, tmp, check)
            import form_answer_checks
            form_answer_checks.browser_checks(browser, tmp, check)
            import form_compare_checks
            form_compare_checks.run(browser, tmp, check)
        finally:
            browser.close()


def neighbours(check):
    import form_binding
    rows = [dict(id=i, tag="span", type="", text=t, row="上一步", picker=True) for i, t in enumerate(("暂存", "下一步"))]
    obs = dict(elements=rows)
    check("Two text buttons in one row stay two controls",
          form_binding.rebind(obs, dict(elements=rows), dict(action="click", target_id=1)) == dict(action="click", target_id=1))
    chosen = dict(elements=[dict(id=0, tag="div", type="", text="某省", row="所在省", picker=True)])
    prompt = dict(elements=[dict(chosen["elements"][0], text="请选择")])
    check("A list that now shows its choice is still the same field",
          form_binding.rebind(prompt, chosen, dict(action="select", target_id=0))["target_id"] == 0)


def run(tmp, check):
    import form_readiness_checks
    form_readiness_checks.run(tmp, check)
    neighbours(check)
    exercise(tmp, Page(), check, False)
    prefill(tmp, Page(), check, False)
    page = Page()
    runner = web.WebAgentRunner(channel="fixture", artifact_dir=tmp, preferences={},
                                planner_fn=lambda **_: dict(action="click_at", x=1, y=1, target_label="继续"))
    result = runner.run(page, goal="填写")
    check("Point cannot disguise submit", page.sent == 0 and result["status"] == "PRE_SUBMIT_READY")
    session_manager.execute_prefill_steps(page, [dict(action="check", target_id=2)])
    check("Static prefill shares drawn consent", page.checked == {"agree"} and page.drafts == [1])
    with patch.dict(os.environ, LEGAL_LEARNED_SELECTORS_PATH=str(tmp / "centre.json")):
        alternative(tmp, check)
    import form_variant_checks
    form_variant_checks.run(tmp, check)
    import form_redraw_checks
    form_redraw_checks.run(tmp, check)
    import form_answer_checks
    form_answer_checks.run(tmp, check)
    real_browser(tmp, check)


def alternative(tmp, check):
    page = Page()
    node = page.nodes()[2]
    node.click = lambda **kw: page.attempts.append(node.part)
    page.evaluate_handle = lambda script, arg: node
    page.mouse = SimpleNamespace(click=lambda *xy: page.checked.add("agree"))
    policy = web.ActionPolicyGate()
    check("Centre verified after three misses", dom.choose(page, node, policy)
          and page.attempts == ["input", "label", "picture"] and page.checked == {"agree"})
    page.checked.clear()
    page.mouse = SimpleNamespace(click=lambda *xy: None)
    check("An unchanged choice is not accepted", not dom.choose(page, node, policy))
    node.text = "同意撤回申请"
    page.attempts.clear()
    check("High risk blocked across all methods", not dom.choose(page, node, policy) and not page.attempts)
    page = Page()
    page.advance = lambda: None
    steps = [dict(action="click", target_id=5)]
    with patch.object(form_job.turn_guard, "page_progress") as progress:
        try:
            session_manager.execute_prefill_steps(page, steps)
        except ValueError:
            check("No progress on unchanged page", not progress.called)
        else:
            check("No progress on unchanged page", False)


if __name__ == "__main__":
    import tempfile
    def require(name, value):
        if not value:
            raise AssertionError(name)
    with tempfile.TemporaryDirectory() as folder:
        run(Path(folder), require)
