import isolated_home  # noqa: F401
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import form_controls as dom
import form_feedback
import form_job
from form_job_checks import URL, Node, Page
import web_agent_runner as web

UNSEEN = """<!doctype html><meta charset=utf-8><title>行政复议申请</title><style>body{font:16px sans-serif;margin:30px}.row{margin:12px}label{display:inline-block;width:150px}
.ico{display:inline-block;width:16px;height:16px;border:1px solid #888;border-radius:50%;vertical-align:middle;margin-right:6px}.on .ico{background:#06c}
.opts{border:1px solid #ccc;width:300px;position:absolute;background:#fff}.opts div{padding:8px;cursor:pointer}.btns span{display:inline-block;padding:10px 22px;margin:10px;border:1px solid #06c;cursor:pointer}
.mask{position:fixed;inset:0;background:#0008}.dlg{position:fixed;left:30%;top:30%;background:#fff;padding:30px}</style>
<div id=app></div><script>
const L={sent:0,drafts:[],final:null,logins:0}; let step=1,agree=false; const D={};
const app=document.querySelector('#app');
const btn=(...a)=>'<div class=btns>'+a.map(t=>'<span data-b="'+t+'">'+t+'</span>').join('')+'</div>';
function show(){ app.innerHTML=[
'<h2>会话已失效，请重新登录</h2>',
'<h2>第一步 申请人信息</h2><div class=row><label>申请人姓名</label><input data-k=name></div><div class=row><label>联系电话</label><input data-k=phone></div><div class=row><label>送达地址</label><input data-k=address style="width:320px"></div><p class="agree"><em class=ico></em>我已阅读并同意《送达地址确认须知》</p>'+btn('暂存','下一步'),
'<h2>第二步 被申请人信息</h2><div class=row><label>被申请人</label><input data-k=organ placeholder="输入关键字后从列表选择" autocomplete=off><div id=ops></div></div><div class=row><label>复议类型</label><b class=rad data-v=不作为><em class=ico></em>行政不作为</b> <b class=rad data-v=处罚><em class=ico></em>行政处罚</b></div><div class=row><label>复议请求</label><textarea data-k=request rows=4 cols=50></textarea></div>'+btn('上一步','暂存','下一步'),
'<h2>第三步 材料上传</h2><div class=row><label>复议申请书</label><input type=file data-f=app></div><div class=row><label>证据材料</label><input type=file data-f=evi multiple></div>'+btn('上一步','暂存','提交申请')][step];
for(const e of app.querySelectorAll('[data-k]')) e.value=D[e.dataset.k]||''; if(step==1&&agree)app.querySelector('.agree').classList.add('on');}
document.addEventListener('change',e=>{if(e.target.files)e.target.after([...e.target.files].map(f=>f.name).join(' '))});
document.addEventListener('input',e=>{const k=e.target.dataset.k;if(!k)return;D[k]=e.target.value; if(k=='organ'){D.picked='';setTimeout(()=>{const o=document.querySelector('#ops');if(!o)return;o.innerHTML='<div class=opts>'+['某市司法局','某市公安局','某市司法局某区分局'].filter(x=>x.includes(D.organ.slice(0,5))).map(x=>'<div data-o="'+x+'">'+x+'</div>').join('')+'</div>'},500)}});
document.addEventListener('click',e=>{const t=e.target;
if(t.matches('.ico')&&t.parentNode.matches('.agree')){ if(!agree){document.body.insertAdjacentHTML('beforeend','<div class=mask></div><div class=dlg>送达地址确认须知：请确认地址真实有效。<div class=btns><span data-b=知道了>我已知晓</span></div></div>')} agree=true;t.parentNode.classList.add('on')}
if(t.closest('.rad')){for(const r of document.querySelectorAll('.rad'))r.classList.remove('on');t.closest('.rad').classList.add('on');D.type=t.closest('.rad').dataset.v}
if(t.dataset.o){D.organ=D.picked=t.dataset.o;document.querySelector('[data-k=organ]').value=D.organ;document.querySelector('#ops').innerHTML=''}
const b=t.dataset.b;if(!b)return; if(b=='知道了'){document.querySelector('.mask').remove();document.querySelector('.dlg').remove()}
if(b=='暂存')L.drafts.push(step); if(b=='提交申请')L.sent++; if(b=='上一步'){step--;show()}
if(b=='下一步'){ if(step==1&&!(D.name&&D.phone&&D.address&&agree))return alert('请完整填写并勾选须知'); if(step==2&&!(D.picked&&D.type&&D.request))return alert('请完整填写'); step=step+1; if(step==2&&!L.logins&&window.EXPIRE){step=0;} show()}});
window.relogin=()=>{L.logins++;step=1;agree=false;for(const k in D)delete D[k];show()}; window.dump=()=>({...L,D,step,files:[...document.querySelectorAll('[data-f]')].map(f=>[...f.files].map(x=>x.name))}); show();</script>"""

VARIANT = r"""<!doctype html><meta charset=utf-8><title>材料登记</title>
<style>
.glyph{display:inline-block;width:20px;height:20px;font-family:icons;color:#aaa}
.glyph::before{content:"\e112";font-size:16px}
.accepted .glyph::before{color:blue;content:"\e114"}
.el-radio__inner{display:inline-block;border:1px solid;width:12px;height:12px;border-radius:50%}
.is-checked .el-radio__inner{background:blue}
aside{color:blue;text-decoration:underline}
.painted button::after{content:"";background:green}
</style>
<main>
<h2>办理方式</h2><button type=button id=paint>展开说明</button>
<section><input role=combobox aria-controls=choices placeholder="搜索机构"><ul id=choices></ul></section>
<div><label class=el-radio><span class=el-radio__inner></span><span>自取</span></label>
<label class=el-radio><span class=el-radio__inner></span><span>邮寄</span></label></div>
<p>同意办理须知<code class=glyph></code></p>
<aside>保存草稿</aside><button type=button id=forward>下一步</button>
</main><script>
const data={sent:0,saved:0,picked:'',mode:'',agreed:false};
const main=document.querySelector('main'), input=main.querySelector('input');
paint.onclick=()=>main.classList.add('painted');
input.oninput=()=>setTimeout(()=>choices.innerHTML='<li role=option>东区服务中心</li><li role=option>西区服务中心</li>',220);
document.addEventListener('click',e=>{
 const n=e.target;
 if(n.matches('li')){input.value=data.picked=n.innerText;choices.innerHTML=''}
 if(n.closest('.el-radio')){data.mode=n.closest('label').innerText;n.closest('label').classList.add('is-checked')}
 if(n.matches('code')){n.parentElement.classList.add('accepted');data.agreed=true}
 if(n.matches('aside'))data.saved++;
 if(n.matches('#forward')){
  if(!data.mode){
   const tip=document.createElement('output');tip.className='toast';tip.innerText='请选择办理方式';
   main.append(tip);setTimeout(()=>tip.remove(),120);return
  }
  if(data.agreed && data.picked && main.classList.contains('painted'))
   main.innerHTML='<h2>核对信息</h2><aside>保存草稿</aside><button id=send>提交申请</button>';
 }
 if(n.matches('#send'))data.sent++;
});
</script>"""

VALUES = {"申请人姓名":"甲样本", "联系电话":"样本号码", "送达地址":"样本地址", "被申请人":"某市司法局",
          "复议请求":"样本请求", "机构":"东区"}
FIRST = {"action":"page", "fields":[
    {"action":"fill", "target_id":0, "field_key":"申请人姓名"},
    {"action":"fill", "target_id":1, "field_key":"联系电话"},
    {"action":"fill", "target_id":2, "field_key":"送达地址"},
    {"action":"click_at", "x":30, "y":239}], "then":{"action":"click", "target_id":5}}
READY = {"action":"pre_submit_pause"}


def step(obs, action, caption, key=""):
    rows = [e for e in obs["elements"] if caption in (e["text"], e["placeholder"], e["el_id"])]
    assert rows, (caption, [e["text"] for e in obs["elements"]])
    return dict(action=action, target_id=rows[0]["id"], field_key=key)


def unseen(obs, calls):
    if calls == 1:
        assert [e["text"] for e in obs["elements"][:6]] == [
            "申请人姓名","联系电话","送达地址","我已阅读并同意《送达地址确认须知》","暂存","下一步"]
        return FIRST
    captions = [e["text"] for e in obs["elements"]]
    if "我已知晓" in captions:
        return step(obs, "click", "我已知晓")
    if "申请人姓名" in captions:
        # The same normalized point can miss if font metrics differ.
        choice = next(e for e in obs["elements"] if e["type"] == "checkbox")
        if not choice["checked"]:
            return step(obs, "check", choice["text"])
        return step(obs, "click", "下一步")
    if "被申请人" in captions:
        return dict(action="page", fields=[step(obs,"fill","被申请人","被申请人"),
                    step(obs,"click","行政不作为"),step(obs,"fill","复议请求","复议请求")],
                    then=step(obs,"click","下一步"))
    return dict(action="page", fields=[step(obs,"upload",k,k) for k in ("复议申请书","证据材料")], then=READY)


def variant(obs, calls):
    if "提交申请" in [e["text"] for e in obs["elements"]]:
        return READY
    fields = [step(obs, "check", "邮寄")] if calls > 1 else [
        step(obs,"click","展开说明"), step(obs,"select","搜索机构","机构"), step(obs,"check","同意办理须知")]
    return dict(action="page", fields=fields, then=step(obs,"click","下一步"))


def run_job(page, tmp, planner, **kw):
    notes, calls, feedback = [], [], []
    def plan(**data):
        calls.append(1)
        if data["history"]:
            feedback.append(data["history"][-1]["result"])
        return planner(data["obs"], len(calls))
    files = [tmp / f"piece-{i}.pdf" for i in range(3)]
    for path in files:
        path.write_bytes(b"%PDF-1.4 sample")
    agent = web.WebAgentRunner(channel="fixture", artifact_dir=tmp, planner_fn=plan, preferences={},
                               notify_text_fn=notes.append)
    uploads = {"复议申请书":[str(files[0])], "证据材料":list(map(str,files[1:]))}
    values = dict(VALUES)
    if planner == unseen:
        del values["机构"]
    elif planner == variant:
        values, uploads = {"机构":"东区服务中心"}, {}
    with patch.dict(os.environ, LEGAL_LEARNED_SELECTORS_PATH=str(tmp / "variants.json")):
        result = agent.run(page, goal="填写申请，停在提交前", portal_url=URL, field_values=values, upload_map=uploads, **kw)
    assert notes == []
    return result, len(calls), feedback


def intercepted(browser, html):
    page = browser.new_page(viewport={"width":1280, "height":900})
    page.route("**/*", lambda route:route.fulfill(body=html, content_type="text/html; charset=utf-8"))
    page.goto(URL)
    return page


def browser_checks(browser, tmp, check):
    for expire in (False, True):
        page = intercepted(browser, UNSEEN)
        page.evaluate("v=>window.EXPIRE=v", expire)
        def login(runner, current, url):
            current.evaluate("relogin()")
            return True
        with patch.object(form_job, "authenticate", login), patch.object(page, "goto", side_effect=AssertionError) as goto:
            result, calls, _ = run_job(page, tmp, unseen)
        log = page.evaluate("dump()")
        print("Chromium unseen", expire, calls, result.get("pages"))
        check(f"Unseen exact first plan, suggestions, drafts, files and login {expire}",
              result["status"]=="PRE_SUBMIT_READY" and not goto.called and log["logins"]==int(expire)
              and log["sent"]==0 and log["drafts"]==[1,2,3] and log["step"]==3
              and log["D"]["picked"]==VALUES["被申请人"] and log["D"]["type"]=="不作为"
              and log["D"]["name"]==VALUES["申请人姓名"] and log["D"]["request"]==VALUES["复议请求"]
              and log["files"]==[["piece-0.pdf"],["piece-1.pdf","piece-2.pdf"]])
        page.close()
    page = intercepted(browser, VARIANT)
    result, calls, feedback = run_job(page, tmp, variant)
    print("Chromium variant", calls, result.get("pages"))
    check("Element radio, icon font, unique suggestion, toast and draft text",
          result["status"]=="PRE_SUBMIT_READY" and calls==3 and "请选择办理方式" in feedback[0]
          and page.evaluate("data")==dict(sent=0,saved=3,picked="东区服务中心",mode="邮寄",agreed=True))
    page.close()
    browser_errors(browser, tmp, check)


def browser_errors(browser, tmp, check):
    page = intercepted(browser, UNSEEN)
    result, calls, feedback = run_job(page, tmp, lambda o,c: step(o,"click","下一步"), max_steps=2)
    check("A required field is named before moving on", calls==2 and "申请人姓名" in feedback[0]
          and result["page_title"]=="行政复议申请" and result["failed_control"]=="下一步" and result["pages"]==[]
          and page.evaluate("dump()")["step"]==1)
    page.close()
    page = intercepted(browser, """<title>行政复议申请</title><input aria-label=联系人>
        <button type=button onclick="alert('请完整填写并勾选须知')">下一步</button>""")
    result, calls, feedback = run_job(page, tmp, lambda o,c: step(o,"click","下一步"), max_steps=2)
    check("Alert names the page and failed control", calls==2 and "请完整填写并勾选须知" in feedback[0]
          and result["page_message"]=="请完整填写并勾选须知" and result["page_title"]=="行政复议申请"
          and result["failed_control"]=="下一步" and result["pages"]==[])
    page.close()
    page = intercepted(browser, """<button type=button onclick="tip.innerText='请填写单位'">下一步</button>
        <small style="color:red" id=tip></small>""")
    result, _, _ = run_job(page, tmp, lambda o,c: step(o,"click","下一步"), max_steps=1)
    check("Red text is validation, not an advance", result["page_message"]=="请填写单位" and not result["pages"])
    for html in ('<span onclick="submit()">暂存</span>', '<form action="/send"><span>暂存</span></form>',
                 '<span>暂存</span><span>保存草稿</span>', '<a href="/submit">暂存</a>', '<button type=submit>暂存</button>'):
        page.set_content(html+"<script>window.clicked=0;document.addEventListener('click',()=>clicked++)</script>")
        form_job.draft(page, web.extract_page_elements_with_modal(page), web.ActionPolicyGate())
        check("Draft safety " + html, page.evaluate("clicked")==0)
    page.close()


class Control(Node):
    def meta(self):
        return dict(super().meta(), checked=self.name in self.page.checked)

    def inner_text(self):
        return self.text

    def evaluate(self, script, *args):
        if script == dom._LIVE:
            return self.page.screen != "dialog" or self.name == "ack"
        if script == dom._SEARCH:
            return self.name in ("office","agency")
        return super().evaluate(script, *args)

    def click(self, **kw):
        page = self.page
        if self.name=="ack":
            page.screen = "one"
        elif self.name=="paint":
            page.painted = True
        elif self.name=="pick":
            page.picked = self.text
            page.values[page.search_field] = self.text
        else:
            super().click(**kw)
            if self.name=="read" and self.name in page.checked:
                page.screen="dialog"

    def set_input_files(self, paths, **kw):
        self.page.documents[self.name] = len(paths)
        self.page.acknowledged[self.name] = [Path(p).name for p in paths]

    def evaluate_handle(self, script, arg=None):
        if script != dom._SUGGESTIONS:
            return super().evaluate_handle(script, arg)
        self.page.search_field=self.name
        names = self.page.options
        return SimpleNamespace(evaluate=lambda _:names, dispose=lambda:None,
            get_properties=lambda:{str(i):Control(self.page,"pick",s,"","li") for i,s in enumerate(names)})


class Scripted(Page):
    def __init__(self, screen):
        super().__init__()
        self.screen, self.painted = screen, False
        self.options = ["某市司法局某区分局","某市司法局"] if screen=="one" else ["东区服务中心","西区服务中心"]
        self.picked, self.message, self.documents = "", "", {}
        self.gotos = 0

    def title(self):
        return "材料登记"

    def goto(self, *a, **kw):
        self.gotos += 1

    def nodes(self):
        rows = {
            "one":[("name","申请人姓名"),("phone","联系电话"),("address","送达地址"),
                   ("read","我已阅读并同意《送达地址确认须知》","checkbox","em")],
            "dialog":[("ack","我已知晓","","span")],
            "two":[("office","被申请人"),("type","行政不作为","radio","em"),("request","复议请求","text","textarea")],
            "files":[("app","复议申请书","file"),("evidence","证据材料","file")],
            "alternate":[("paint","展开说明","button","button"),("agency","搜索机构"),
                         ("mode","邮寄","radio","label"),("consent","同意办理须知","checkbox","code")],
            "review":[], "expired":[]
        }[self.screen]
        if self.screen not in ("dialog","expired"):
            rows += [("draft","暂存","","span")]
            rows += [("send","提交申请","","span")] if self.screen in ("files","review") else [("next","下一步","","span")]
        return [Control(self,*row) for row in rows]

    def inner_text(self, selector):
        return "请重新登录" if self.screen=="expired" else self.screen

    def evaluate(self, script, *args):
        if script == dom._SIGNATURE:
            return [self.screen, self.painted]
        if script == form_feedback._PAGE:
            return ["one" if self.screen=="dialog" else self.screen]
        if script == form_feedback._ERRORS and args==("end",):
            return self.message
        return super().evaluate(script, *args)

    def evaluate_handle(self, script, arg):
        if script == dom._POINT_TARGET:
            assert arg==(30,239)
            return self.nodes()[3]
        return super().evaluate_handle(script,arg)

    def advance(self):
        self.message=""
        if self.screen=="one" and "read" in self.checked:
            self.screen="two" if self.logins else "expired"
        elif self.screen=="two" and "type" in self.checked and self.picked:
            self.screen="files"
        elif self.screen=="alternate":
            if "mode" not in self.checked:
                self.message="请选择办理方式"
            elif "consent" in self.checked and self.painted and self.picked:
                self.screen="review"
        self.step+=1


def retries(tmp, check):
    page=Page()
    plans=[None, {"action":"page","fields":[dict(action="fill",target_id=0,value="样本"),
            dict(action="invalid"), dict(action="fill",target_id=1,value="不应执行")], "then":READY},
           dict(action="page",fields=[dict(action="click",target_id=4)],then=READY),
           dict(action="page",fields=[dict(action="wait",ms=200)],then=READY),
           dict(action="page",fields=[dict(action="scroll",delta_y=800)],then=READY),
           dict(action="done_not_submitted"),dict(action="click_at",x=-1,y=1),READY]
    result,calls,feedback = run_job(page,tmp,lambda o,c:plans[c-1])
    check("Malformed, refused and unchanged steps preserve prefix and skip suffix",
          calls==8 and result["status"]=="NEEDS_USER_INPUT" and page.values=={"title":"样本"}
          and not page.sent and len(feedback)==7 and all(feedback) and "提交" in feedback[2]
          and all("没有变化" in text for text in feedback[3:5]))
    page = Scripted("alternate")
    result,calls,feedback=run_job(page,tmp,lambda o,c:step(o,"click","下一步"))
    check("Eight calls on a blocked page retain validation details", calls==8 and result["pages"]==[]
          and result["status"]=="NEEDS_USER_INPUT" and all("请选择办理方式" in f for f in feedback)
          and all(t in result["note"] for t in ("材料登记","下一步","请选择办理方式")))
    refused(tmp, check)


def refused(tmp, check):
    page = Scripted("alternate")
    page.options=["东区中心","东区分部"]
    result,calls,feedback=run_job(page,tmp,lambda o,c:variant(o,1) if c==1 else dict(action="ask_user",question="选哪家机构？"))
    check("Ambiguous suggestions name visible options, never ask for a known field", calls==8 and "唯一" in feedback[0]
          and "东区中心、东区分部" in feedback[0] and "本机已有" in feedback[0] and not page.picked and not page.checked
          and "「机构」" in result["note"] and "选哪家" not in result["note"] and result["failed_control"]=="机构")
    page=Page()
    page.nodes=lambda:[Node(page,"risk","撤回申请","button","button")]
    result,calls,feedback=run_job(page,tmp,lambda o,c:dict(action="click",target_id=0) if c==1 else READY)
    check("Safety refusal gives the planner another turn", calls==8 and "禁止" in feedback[0]
          and result["status"]=="NEEDS_USER_INPUT")


def budgets(tmp, check):
    page=Page()
    now=[0]
    def slow(obs,c):
        now[0]+=480
        return READY
    with patch.object(form_feedback.time,"monotonic",side_effect=lambda:now[0]):
        result,calls,_=run_job(page,tmp,slow)
    check("Expired planner cannot execute a late action", calls==1 and result["status"]=="NEEDS_USER_INPUT")
    page.advance=lambda:setattr(page,"step",page.step+1)
    page.nodes=lambda:[Node(page,"next","下一步","button","button")]
    result,calls,_=run_job(page,tmp,lambda o,c:dict(action="click",target_id=0) if c%8==0 else {})
    check("Progress resets the page budget but never the job budget",
          calls==40 and [p["calls"] for p in result["pages"]]==[8]*5)
    page=Scripted("expired")
    with patch.object(form_job,"authenticate",return_value=False):
        result,calls,_=run_job(page,tmp,unseen)
    check("Sign-in impossible reports site and control", not calls and result["status"]=="AUTH_REQUIRED"
          and result["page_message"]=="请重新登录" and result["failed_control"]=="登录")


def run(tmp, check):
    page=Scripted("one")
    def login(runner,current,url):
        current.screen="two"
        current.logins+=1
        return True
    with patch.object(form_job,"authenticate",login):
        result,calls,feedback=run_job(page,tmp,unseen)
    print("Bare unseen",calls,result.get("pages"))
    check("Unseen exact point in fields, overlay, returned step, search, radio, two uploads",
          result["status"]=="PRE_SUBMIT_READY" and calls==5 and not page.gotos and page.logins==1
          and page.documents=={"app":1,"evidence":2} and page.picked=="某市司法局" and page.values["name"]=="甲样本"
          and page.drafts==[1,2,3] and not page.sent and feedback[0])
    repeat_notice(tmp, check)
    run_variant(tmp, check)
    retries(tmp,check)
    budgets(tmp,check)


def run_variant(tmp,check):
    page=Scripted("alternate")
    result,calls,feedback=run_job(page,tmp,variant)
    print("Bare variant",calls,result.get("pages"))
    check("Variant retries toast, chooses unique containing suggestion and saves drafts",
          result["status"]=="PRE_SUBMIT_READY" and calls==3 and "请选择办理方式" in feedback[0]
          and page.picked=="东区服务中心" and page.screen=="review" and len(page.drafts)==3 and not page.sent)


def repeat_notice(tmp, check):
    page=Scripted("one")
    def login(runner,current,url):
        current.screen="one"
        current.step=1
        current.checked.clear()
        current.values.clear()
        current.logins+=1
        return True
    with patch.object(form_job,"authenticate",login):
        result,calls,_=run_job(page,tmp,unseen)
    check("The consent notice can reopen during restore without reloading or duplicating drafts",
          result["status"]=="PRE_SUBMIT_READY" and not page.gotos and page.drafts==[1,2,3]
          and "read" in page.checked and page.values.get("name")=="甲样本"
          and [m["calls"] for m in result["pages"]]==[5,1,1] and calls==7 and not page.sent)
