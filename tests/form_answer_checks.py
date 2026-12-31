import isolated_home  # noqa: F401
from types import SimpleNamespace
from unittest.mock import patch

import form_answers
import web_agent_runner as web
from form_job_checks import URL
from form_redraw_checks import FIELDS, Redraw, planner
from form_variant_checks import intercepted

QUOTE = "申请公开的内容为某项目的批准文件。"
FOUND = dict(answers=[dict(name="所需信息", value="某项目的批准文件", quote=QUOTE),
                      dict(name="获取方式", value="邮寄", quote="并无此句")])


def run_form(tmp, text, answer, *, question="请提供所需信息。", options=None, approved=False):
    fields = {k: v for k, v in FIELDS.items() if k != "所需信息"}

    def plan(**kw):
        if kw["history"] and "所需信息" not in kw["field_keys"]:
            return dict(action="ask_user", question=question, options=options or [])
        return planner(**kw)
    agent = web.WebAgentRunner(channel="fixture", artifact_dir=tmp, preferences={}, planner_fn=plan)
    page = Redraw(False, False)
    with patch.object(agent, "_ask_user_live", return_value=(False, "")) as ask, \
            patch.object(form_answers, "papers", return_value=text), \
            patch.object(form_answers.aph, "_call_gemini_json", return_value=answer) as model:
        result = agent.run(page, goal="填写", portal_url=URL, field_values=fields, max_steps=5,
                           allow_final_submit=approved, approval_id="fixture")
    return result, page, ask, model


def run(tmp, check):
    paper = tmp / "信息公开申请书.txt"
    paper.write_text("申请人电话13800138000。" + QUOTE)
    text = form_answers.papers({"材料": [str(paper)], "照片": [str(tmp / "a.png")]})
    check("Read the attached papers without private numbers", QUOTE in text and "13800138000" not in text)
    result, page, ask, model = run_form(tmp, text, FOUND)
    check("Answer from the application instead of asking", not ask.called and model.call_count == 1
          and result["status"] == "PRE_SUBMIT_READY" and page.values.get("what") == "某项目的批准文件"
          and result["found_fields"] == {"所需信息": "某项目的批准文件"})

    result, page, ask, _ = run_form(tmp, "没有相关内容。", FOUND)
    check("An answer without its source is dropped and the adviser looks further", not ask.called
          and result["status"] == "NEEDS_USER_INPUT" and result["note"].startswith("网页还需要：请提供所需信息。先从申请书")
          and "found_fields" not in result)

    for question, options in (("请提供收到的验证码。", None), ("请选择所需信息？", ["甲", "乙"])):
        _, _, ask, model = run_form(tmp, text, {}, question=question, options=options)
        check("A code or an open choice still reaches the owner: " + question, ask.called
              and model.called == bool(options))
    _, _, ask, model = run_form(tmp, text, FOUND, approved=True)
    check("An approved submission takes no new contents", ask.called and not model.called)

    sources(check)


def sources(check):
    ok = form_answers.grounded
    source = "申请人于2026年11月3日收到答复，请求确认违法并责令限期答复。"
    check("Dates and page options must follow the quoted sentence",
          ok("2026-11-03", "2026年11月3日收到答复", source, [])
          and not ok("2026-11-04", "2026年11月3日收到答复", source, [])
          and ok("确认行政行为违法", "请求确认违法", source, ["确认行政行为违法"])
          and not ok("撤销", "请求确认违法", source, ["确认行政行为违法"]) and not ok("违法", "", source, []))

    boxes = [dict(id=i, tag="label", type="radio", row="请求事项", text=t, checked=i == 0)
             for i, t in enumerate(("撤销决定", "责令履行"))]
    obs = dict(elements=[*boxes, dict(id=2, tag="span", type="checkbox", row="请求事项", text="责令履行")])
    job = SimpleNamespace(values={"请求事项": "责令履行"})
    plan = dict(action="page", fields=[dict(action="check", target_id=0, field_key="请求事项")], then=dict(action="observe"))
    check("The known answer picks the option, not the planner's guess",
          form_answers.settle(job, obs, plan) is None and plan["fields"][0]["target_id"] == 1)
    job.values["请求事项"] = "变更决定"
    check("No option is chosen when none carries the answer", form_answers.settle(job, obs, plan) is plan["fields"][0]
          and form_answers.open_rows(job, form_answers.fields(obs)).keys() == {"请求事项"})


HTML = """<!doctype html><meta charset=utf-8><title>申请</title><style>.r{display:flex;margin:12px}.r>b{width:220px}
.o{display:flex;flex-direction:column}.c{position:absolute;background:#fff}.c i{display:inline-block;width:24px}</style>
<div class=r><b>*是否不作为：</b><div><label><input type=radio name=a>是</label><label><input type=radio name=a checked>否</label></div></div>
<div class=r><b>*知道日期：</b><input id=day readonly></div>
<div class=r><b>*请求事项：</b><div class=o><label><input type=radio name=q>撤销决定</label><label><input type=radio name=q>责令履行</label></div></div>
<button type=button onclick="window.sent=1">提交申请</button><script>
const N='一月 二月 三月 四月 五月 六月 七月 八月 九月 十月 十一月 十二月'.split(' '), f=document.querySelector('#day'); let m=11, d=0;
function show(){document.querySelector('.c')?.remove(); f.insertAdjacentHTML('afterend','<div class=c><div class=t><select id=m>'+
 N.map((n,i)=>'<option '+(i==m?'selected':'')+'>'+n+'</option>').join('')+'</select><select><option>2026</option></select><p><i class=off>30</i>'+
 [...Array(30).keys()].map(i=>'<i class=d>'+(i+1)+'</i>').join('')+'</p></div><p><button type=button id=ok>确定</button></p></div>');
 document.querySelector('.c').style.top=(f.getBoundingClientRect().bottom+2)+'px'; document.querySelector('.c').style.left=f.getBoundingClientRect().left+'px';
 document.querySelector('#m').onchange=e=>{m=e.target.selectedIndex;show()}; document.querySelectorAll('.d').forEach(n=>n.onclick=()=>d=+n.innerText);
 document.querySelector('#ok').onclick=()=>{f.value='2026-'+String(m+1).padStart(2,0)+'-'+String(d).padStart(2,0);document.querySelector('.c').remove()}}
f.onclick=show;</script>"""


def browser_checks(browser, tmp, check):
    page = intercepted(browser, HTML)
    text = "被申请人不履行法定职责。申请人于2026年10月30日得知。请求责令被申请人履行职责。"
    reply = dict(answers=[dict(name="是否不作为", value="是", quote="被申请人不履行法定职责"),
                          dict(name="知道日期", value="2026-10-30", quote="申请人于2026年10月30日得知"),
                          dict(name="请求事项", value="责令履行", quote="请求责令被申请人履行职责")])

    def plan(**kw):
        ids = {e.get("row"): e["id"] for e in reversed(kw["obs"]["elements"])}
        return dict(action="page", fields=[dict(action="fill", target_id=ids["知道日期"], field_key="知道日期"),
                    dict(action="check", target_id=ids["请求事项"], field_key="请求事项")], then=dict(action="pre_submit_pause"))
    agent = web.WebAgentRunner(channel="fixture", artifact_dir=tmp, preferences={}, planner_fn=plan)
    with patch.object(form_answers, "papers", return_value=text), \
            patch.object(form_answers.aph, "_call_gemini_json", return_value=reply) as model:
        result = agent.run(page, goal="填写", portal_url=URL, field_values={}, upload_map={"申请书": []}, max_steps=6)
    state = page.evaluate("[[...document.querySelectorAll('input[type=radio]')].map(n=>n.checked), day.value, window.sent||0]")
    check("Preselected and grouped options follow the application, month names and a confirming calendar",
          state == [[True, False, False, True], "2026-10-30", 0] and result["status"] == "PRE_SUBMIT_READY"
          and model.call_count == 1 and len(result["found_fields"]) == 3)
    page.close()
