import isolated_home  # noqa: F401
import os
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import form_binding
import form_calendar as calendar
import form_controls as dom
import form_job
from form_job_checks import URL, Node, Page
from form_variant_checks import intercepted
import web_agent_runner as web

HTML='''<!doctype html><meta charset=utf-8><title>信息公开申请</title><style>body{font:15px sans-serif;margin:20px}.it{display:flex;margin:14px 0}.lb{width:130px}
.sel{width:200px;border:1px solid #bbb;padding:7px;cursor:pointer}.pop{position:absolute;z-index:20;background:#fff;border:1px solid #999;width:200px;max-height:180px;overflow:auto}.pop li{list-style:none;padding:7px}
.pop{margin:0;padding:0}.img{display:inline-flex;align-items:center;margin-right:20px}.img svg{width:18px;height:18px;margin-right:5px}.toast{position:fixed;top:40px;left:40%;background:#333;color:#fff;padding:12px;z-index:50}
.cal{position:absolute;z-index:20;background:#fff;border:1px solid #999;padding:8px}.cal i{display:inline-block;width:26px;text-align:center;padding:4px;font-style:normal}.foot{margin-top:30px}.foot a{padding:9px 20px;margin-right:14px;border:1px solid #07c;color:#07c}</style>
<div id=app></div><script>
const L={sent:0,drafts:[],logins:0}; let step=1; const D={};
const app=document.querySelector('#app'), C='<svg viewBox="0 0 20 20"><circle cx="10" cy="10" r="8" fill="FILL" stroke="#777"/></svg>';
const R={'某省':{'甲市':['东区','西区'],'乙市':['南区']},'他省':{'丙市':['北区']}};
const it=(l,h)=>'<div class=it><div class=lb>'+l+'</div>'+h+'</div>', sel=(k,p)=>'<div class=sel data-s="'+k+'">'+(D[k]||p)+'</div>', im=(k,v)=>'<div class=img data-i="'+k+'|'+v+'">'+C.replace('FILL',D[k]==v?'#07c':'#fff')+v+'</div>';
const F=(...a)=>'<div class=foot>'+a.map(t=>'<a data-b="'+t+'">'+t+'</a>').join('')+'</div>';
function show(){app.innerHTML=[ '<p>登录信息已失效，请重新登录</p>',
'<h3>申请人</h3>'+it('姓名','<input data-k=name>')+it('所在省',sel('p','请选择'))+it('所在市',sel('c','请选择'))+it('所在区',sel('d','请选择'))+it('出生日期','<input readonly data-cal placeholder="请选择日期" value="'+(D.date||'')+'">')+F('取消','保存草稿','保存并下一步'),
'<h3>申请内容</h3>'+it('所需信息','<textarea data-k=what rows=3 cols=50></textarea>')+it('获取方式',im('way','邮寄')+im('way','电子邮件')+im('way','当面领取'))+it('是否减免费用',im('free','是')+im('free','否'))+'<div class=img data-i="ok|我已阅读申请须知并承诺信息真实">'+C.replace('FILL',D.ok?'#07c':'#fff')+'我已阅读申请须知并承诺信息真实</div>'+F('上一步','保存草稿','确认并提交')][step];
for(const e of app.querySelectorAll('[data-k]'))e.value=D[e.dataset.k]||'';}
const close=()=>document.querySelectorAll('.pop,.cal').forEach(e=>e.remove()); const toast=t=>{document.body.insertAdjacentHTML('beforeend','<div class=toast>'+t+'</div>');setTimeout(()=>document.querySelector('.toast')?.remove(),2500)};
document.addEventListener('input',e=>{if(e.target.dataset.k)D[e.target.dataset.k]=e.target.value});
document.addEventListener('mousedown',e=>{const t=e.target; const s=t.dataset.s; if(s){close();const o=s=='p'?Object.keys(R):s=='c'?Object.keys(R[D.p]||{}):((R[D.p]||{})[D.c]||[]);const r=t.getBoundingClientRect();document.body.insertAdjacentHTML('beforeend','<ul class=pop style="left:'+r.left+'px;top:'+(r.bottom+scrollY)+'px">'+(o.length?o.map(x=>'<li data-o="'+s+'|'+x+'">'+x+'</li>').join(''):'<li>暂无数据</li>')+'</ul>');return}
if(t.dataset.o){const [k,v]=t.dataset.o.split('|');D[k]=v;if(k=='p'){delete D.c;delete D.d}if(k=='c')delete D.d;close();show();return}
if(t.matches('[data-cal]')){close();let y=1990,m=5;const r=t.getBoundingClientRect();const w=()=>{document.querySelector('.cal')?.remove();document.body.insertAdjacentHTML('beforeend','<div class=cal style="left:'+r.left+'px;top:'+r.bottom+'px"><i data-m=-12>«</i><i data-m=-1>‹</i> '+y+' 年 '+m+' 月 <i data-m=1>›</i><i data-m=12>»</i><br>'+[...Array(30).keys()].map(d=>'<i data-d="'+y+'-'+String(m).padStart(2,0)+'-'+String(d+1).padStart(2,0)+'">'+(d+1)+'</i>'+(d%7==6?'<br>':'')).join('')+'</div>');};w();window.mv=n=>{m+=n;while(m>12){m-=12;y++}while(m<1){m+=12;y--}w()};return}
if(t.dataset.m){mv(+t.dataset.m);return} if(t.dataset.d){D.date=t.dataset.d;close();show();return}
const g=t.closest('.img');if(g){const [k,v]=g.dataset.i.split('|');D[k]=k=='ok'?!D.ok:v;show();return}});
document.addEventListener('click',e=>{const b=e.target.dataset.b;if(!b)return;close();if(b=='保存草稿'){L.drafts.push(step);toast('草稿已保存')} if(b=='确认并提交')L.sent++;if(b=='上一步'){step=1;show()}
if(b=='保存并下一步'){if(!D.name)return toast('请填写姓名');if(!D.d)return toast('请选择完整的所在地区');if(!D.date)return toast('请选择出生日期');step=2;if(window.EXPIRE&&!L.logins)step=0;show()}});
window.relogin=()=>{L.logins++;step=1;for(const k in D)delete D[k];show()}; window.dump=()=>({...L,D,step}); show();</script>'''

FIELDS = dict(姓名="样本甲", 所在省="某省", 所在市="甲市", 所在区="西区", 出生日期="1990-03-12",
              所需信息="某项目的批准文件", 获取方式="电子邮件", 是否减免费用="否")
CONSENT = "我已阅读申请须知并承诺信息真实"
FIRST = dict(action="page", fields=[
    dict(action="fill", target_id=0, field_key="姓名"),
    dict(action="select", target_id=1, field_key="所在省"),
    dict(action="select", target_id=2, field_key="所在市"),
    dict(action="select", target_id=3, field_key="所在区"),
    dict(action="fill", target_id=4, field_key="出生日期")
], then=dict(action="click", target_id=7))


def planner(**kw):
    elements = kw["obs"]["elements"]
    if not kw["history"]:
        return FIRST
    choices = {e["text"]: e["id"] for e in elements if e["type"] in ("radio", "checkbox")}
    if CONSENT not in choices:
        return dict(action="wait", ms=200)
    assert {"邮寄", "电子邮件", "当面领取", "是", "否", CONSENT} == set(choices)
    return dict(action="page", fields=[
        dict(action="fill", target_id=next(e["id"] for e in elements if e["tag"]=="textarea"), field_key="所需信息"),
        dict(action="select", target_id=choices["邮寄"], field_key="获取方式"),
        dict(action="check", target_id=choices["否"]), dict(action="check", target_id=choices[CONSENT])
    ], then=dict(action="pre_submit_pause"))


def exercise(page, tmp, check, real, stale, expire):
    notes = []
    def login(runner, current, url):
        if real:
            current.evaluate("relogin()")
        else:
            current.logins += 1
            current.step = 1
            current.values.clear()
        return True
    agent = web.WebAgentRunner(channel="fixture", artifact_dir=tmp, planner_fn=planner, preferences={},
                               notify_text_fn=notes.append)
    with patch.dict(os.environ, LEGAL_LEARNED_SELECTORS_PATH=str(tmp/"redraw.json")), patch.object(
            form_job, "authenticate", login):
        result = agent.run(page, goal="填写申请，停在提交前", portal_url=URL, field_values=FIELDS, max_steps=3)
    log = page.evaluate("dump()") if real else dict(vars(page), D=page.values)
    title = f"Redraw browser={real} stale={stale} expire={expire}"
    print(title, result.get("pages"))
    check(title+" one plan per page", result["status"]=="PRE_SUBMIT_READY" and
          [m["calls"] for m in result["pages"]]==[1,1] and log["step"]==2 and log["logins"]==int(expire))
    check(title+" restored, calendar and SVG choices", log["D"]==dict(name="样本甲",p="某省",c="甲市",d="西区",
          date="1990-03-12", what="某项目的批准文件",way="电子邮件",free="否",ok=True))
    check(title+" draft anchors only", log["sent"]==0 and log["drafts"]==[1,2] and notes==[])


def browser_checks(browser, tmp, check):
    for stale, expire in ((False,False),(True, True)):
        page = intercepted(browser, HTML)
        if stale:
            page.evaluate("""() => {
                window.EXPIRE=true;
                document.addEventListener('mousedown', e=>{
                    if (e.target.closest('li,.img') || e.target.matches('[data-d]'))
                        app.insertAdjacentHTML('afterbegin','<button type=button>其他操作</button>');
                });
            }""")
        exercise(page, tmp, check, True, stale, expire)
        choices = web.extract_page_elements_with_modal(page)["elements"]
        check("SVG state survives further redraws", {e["text"] for e in choices if e.get("checked")} ==
              {"电子邮件", "否", CONSENT})
        page.close()
    for target in (-1, 0):
        page = intercepted(browser, HTML)
        page.locator(".sel").first.click()
        page.evaluate("""() => {
            const ul=document.querySelector('ul'), options=ul.innerHTML;
            ul.innerHTML='<li>暂无数据</li>';
            setTimeout(()=>ul.innerHTML='<li>某省分部</li>'+options,350);
            document.addEventListener('mousedown',e=>{if(e.target.matches('.sel')) window.reopened=true});
        }""")
        agent = web.WebAgentRunner(channel="fixture", artifact_dir=tmp, preferences={},
            planner_fn=lambda **kw:dict(action="select", target_id=target, field_key="所在省"))
        agent.run(page, goal="填写", portal_url=URL, field_values=FIELDS, max_steps=1)
        check("Delayed already-open list "+str(target), page.evaluate("!window.reopened && D.p==='某省'"))
        page.close()
    browser_calendar(browser, check)


def browser_calendar(browser, check):
    page = intercepted(browser, HTML)
    page.locator("input[readonly]").click()
    page.evaluate("""() => {
        const p=document.querySelector('.cal');
        p.innerHTML='<select><option>1990</option><option>2001</option></select>'+
          '<select>'+Array.from({length:12},(_,i)=>'<option>'+(i+1)+'月</option>').join('')+'</select><br>'+
          Array.from({length:31},(_,i)=>'<i>'+(i+1)+'</i>'+(i%7===6?'<br>':'')).join('');
        p.onclick=e=>{
            if(e.target.localName==='i'){
                const [y,m]=p.querySelectorAll('select');
                D.date=y.value+'年'+m.value+e.target.innerText+'日';close();show();
            }
        };
    }""")
    obs = web.extract_page_elements_with_modal(page)
    item = next(e for e in obs["elements"] if e.get("readonly"))
    check("Calendar lists select years and months", form_job.field(page,web.ActionPolicyGate(),item,
          dict(action="select",field_key="日期"),{"日期":"2001-06-08"},{}) and page.evaluate("D.date==='2001年6月8日'"))
    page.close()


class Redraw(Page):
    def __init__(self, stale, expire):
        super().__init__()
        self.stale, self.expire, self.generation = stale, expire, 0
        self.opened, self.calendar = "", False
        self.moves = []
        self.year, self.month = 1991, 5

    def nodes(self):
        if not self.step:
            return []
        rows = [("name","姓名"),("p","所在省","div"),("c","所在市","div"),("d","所在区","div"),
                ("date","出生日期")] if self.step==1 else [
                ("what","所需信息","textarea"),("way","获取方式","svg","邮寄"),("way","获取方式","svg","电子邮件"),
                ("way","获取方式","svg","当面领取"),("free","是否减免费用","svg","是"),
                ("free","是否减免费用","svg","否"),("ok","","svg",CONSENT)]
        rows += [("back","","a","取消"),("draft","","a","保存草稿"),
                 ("next","","a","保存并下一步") if self.step==1 else ("send","","a","确认并提交")]
        if self.stale and self.generation and self.step==1 and "p" in self.values:
            rows.insert(0, ("send","","a","确认并提交"))
        if self.opened:
            rows.insert(0, ("option","","li","某省分部"))
        return [Field(self,*row) for row in rows]

    def advance(self):
        if all(k in self.values for k in ("name","p","c","d","date")):
            self.step = 0 if self.expire and not self.logins else 2
            self.generation += 1

    def options(self):
        return {"p":["某省分部","某省"], "c":["甲市"] if self.values.get("p")=="某省" else [],
                "d":["东区","西区"] if self.values.get("c")=="甲市" else []}.get(self.opened, [])


class Field(Node):
    def __init__(self, page, name, row="", tag="input", text=""):
        kind = "checkbox" if name=="ok" else "radio" if tag=="svg" else "text" if tag=="input" else ""
        super().__init__(page, name, page.values.get(name,"请选择") if tag=="div" else text, kind, tag)
        self.row, self.generation = row, page.generation

    def meta(self):
        return dict(super().meta(), el_id="", row=self.row, picker=self.tag=="div", readonly=self.name=="date")

    def evaluate(self, script, *args):
        if script == dom._LIVE:
            return self.generation == self.page.generation
        if script == dom._STATE and self.tag=="svg":
            if self.generation != self.page.generation:
                return None
            return dict(live=True, caption=self.text, type=self.kind, checked=self.page.values.get(self.name) in (self.text, True), classes=[],
                        picture=self.page.values.get(self.name) in (self.text, True))
        return super().evaluate(script,*args)

    def evaluate_handle(self, script, part=None):
        if script == dom._SUGGESTIONS:
            names = self.page.options()
            return SimpleNamespace(evaluate=lambda _:len(names) if part else names, dispose=lambda:None,
                get_properties=lambda:{str(i):Field(self.page,"option","","li",t) for i,t in enumerate(names)})
        if script == calendar._PANEL:
            return SimpleNamespace(get_properties=self.panel, dispose=lambda:None)
        if script == dom._PART and part in ("input","label"):
            return SimpleNamespace(as_element=lambda:None)
        return super().evaluate_handle(script,part)

    def panel(self):
        p = self.page
        if not p.calendar:
            return {}
        return dict(year=SimpleNamespace(json_value=lambda:p.year), month=SimpleNamespace(json_value=lambda:p.month),
                    **{k:Field(p,k,"","i",k) for k in ("py","pm","d12")})

    def fill(self, value, **kw):
        assert self.name!="date" and self.generation==self.page.generation
        super().fill(value,**kw)

    def click(self, **kw):
        p = self.page
        assert self.generation==p.generation
        if self.tag=="div":
            p.opened = "" if p.opened else self.name
        elif self.tag=="li":
            p.values[p.opened] = self.text
            p.opened = ""
            p.generation += 1
        elif self.name=="date":
            p.calendar = True
        elif self.tag=="i":
            p.moves.append(self.name)
            p.year -= int(self.name=="py")
            p.month -= int(self.name=="pm")
            if self.name=="d12":
                p.calendar = False
                p.values["date"] = date(p.year,p.month,12).isoformat()
                p.generation += 1
        elif self.tag=="svg":
            p.values[self.name] = True if self.name=="ok" else self.text
            p.generation += 1
        else:
            super().click(**kw)


def run(tmp, check):
    for stale, expire in ((False,False),(True,True)):
        page = Redraw(stale, expire)
        exercise(page,tmp,check,False,stale,expire)
        check("Year before months, no script writes", page.moves[:4]==["py","pm","pm","d12"])
    for target in (-1, 0):
        page = Redraw(False,False)
        page.opened = "p"
        agent = web.WebAgentRunner(channel="fixture", artifact_dir=tmp, preferences={},
            planner_fn=lambda **kw:dict(action="select", target_id=target, field_key="所在省"))
        agent.run(page, goal="填写", portal_url=URL, field_values=FIELDS, max_steps=1)
        check("Use already-open list, exact first "+str(target), page.values=={"p":"某省"})
    questions(tmp, check)
    boundaries(tmp, check)


def questions(tmp, check):
    page = Redraw(False,False)
    agent = web.WebAgentRunner(channel="fixture",artifact_dir=tmp,preferences={},
        planner_fn=lambda **kw:dict(action="ask_user",question="请提供出生日期？"))
    with patch.object(agent,"_ask_user_live") as ask:
        agent.run(page,goal="填写",portal_url=URL,field_values=FIELDS,max_steps=1)
    check("Known question uses the host calendar without asking", not ask.called and page.values.get("date")==FIELDS["出生日期"])
    page = Redraw(False,False)
    page.options = lambda:["另一个省","某地"]
    def plan(**kw):
        if not kw["history"]:
            return FIRST
        return dict(action="ask_user",question="请选择所在省？")
    agent.planner_fn = plan
    with patch.object(agent,"_ask_user_live") as ask:
        result = agent.run(page,goal="填写",portal_url=URL,field_values=FIELDS,max_steps=3)
    failure = result["trajectory"][1]["result"]
    check("Visible options without hidden value, only the label on failure", not ask.called and "某省" not in failure
          and "另一个省、某地" in failure and "本机已有" in failure and "「所在省」" in result["note"])


def boundaries(tmp, check):
    pair = [dict(tag="input", type="text", placeholder="必填", id=i) for i in range(2)]
    old = dict(elements=form_binding.numbered([dict(e) for e in pair]))
    fresh = dict(elements=form_binding.numbered([dict(e, id=e["id"]+3) for e in pair]))
    plan = dict(action="fill", target_id=1)
    check("Ordinal only for unchanged peer count", form_binding.rebind(old, fresh, plan)["target_id"]==4
          and not form_binding.rebind(old, dict(elements=pair[:1]), plan))
    option = dict(tag="li", list_owner=3, id=0)
    fresh["elements"].append(option)
    select = dict(action="select", target_id=-1, value="示例")
    check("No key, one visible list owner", form_binding.field_item(fresh, select, {})["id"]==3)
    fresh["elements"].append(dict(option, id=1, list_owner=4))
    check("Refuse ambiguous open lists", form_binding.field_item(fresh, select, {}) is None)
    page = Redraw(False, False)
    item = next(e for e in web.extract_page_elements_with_modal(page)["elements"] if e.get("readonly"))
    with patch.object(calendar, "activate", return_value=True) as activate:
        ok = calendar.pick(page, item, FIELDS["出生日期"], web.ActionPolicyGate())
    check("Stuck calendar stops at one move", not ok and activate.call_count==1 and not page.values)
    page.year, page.month = 1990, 3
    with patch.object(calendar, "activate", return_value=True):
        check("Day click needs a displayed date", not calendar.pick(page,item,FIELDS["出生日期"],web.ActionPolicyGate()))
    check("Usual date notations", all(calendar.displays(SimpleNamespace(input_value=lambda:s), date(1990,3,12))
          for s in ("1990年3月12日","1990/3/12","1990.03.12","12/03/1990","03/12/1990")))
    agent = web.WebAgentRunner(channel="fixture",artifact_dir=tmp,preferences={},
        planner_fn=lambda **kw:dict(action="ask_user",question="请提供邮政编码？"))
    with patch.object(agent,"_ask_user_live",return_value=(False,"")) as ask:
        agent.run(page,goal="填写",portal_url=URL,field_values=FIELDS,max_steps=1)
    check("Missing field goes back to the adviser first", not ask.called)
