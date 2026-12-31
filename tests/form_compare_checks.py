"""An earlier pick, the site's own decision and the picture of a long form."""
import struct
from pathlib import Path
from unittest.mock import patch

import form_answers
import form_picture
import trusted_files
import web_agent_runner as web
from form_job_checks import URL
from form_variant_checks import intercepted

PAPER = "被申请人至今没有答复，不履行法定职责。请求责令被申请人履行职责。此致 示例市甲局。"
NOTICE = "系统推荐的受理机关为：示例区管委会"
# Two options that differ only at the end of a long caption.
LONG = "责令履行法定职责，" + "并就申请人提出的全部事项逐项作出书面答复，" * 3
ORDER = LONG + "六十日内完成"
SAY = "网站自动定的受理机关是示例区管委会，你的申请书写的是示例市甲局。"
HTML = """<!doctype html><meta charset=utf-8><title>申请</title><style>body{margin:0;font:14px sans-serif}
.r{display:flex;margin:14px 300px}.r>b{width:200px}</style><header style="height:80px"><input placeholder="站内搜索"></header>
<div id=f><div class=r><b>*是否不作为：</b><div><label><input type=radio name=a value=1>是</label>
<label><input type=radio name=a value=0 checked>否</label></div></div>
<div class=r><b>*请求事项：</b><div id=q></div></div>
<div class=r><b>*理由：</b><textarea style="width:480px;height:1500px">某项理由</textarea></div>
<div class=r><b>*补充说明：</b><input id=more></div></div>
<p style="color:red;margin-left:300px">""" + NOTICE + """，如不符请联系受理机关。</p><footer style="height:300px">网站标识</footer>
<script>const show=()=>{const own=document.querySelector('[name=a]:checked').value==='1';
q.innerHTML=(own?['""" + ORDER + """','""" + LONG + """三十日内完成']:['撤销决定','确认违法']).map(t=>'<label><input type=radio name=q>'+t+'</label><br>').join('')};
document.querySelectorAll('[name=a]').forEach(n=>n.onchange=show);show();</script>"""


def run(browser, tmp, check):
    page = intercepted(browser, HTML)
    replies = [dict(answers=[dict(name="是否不作为", value="是", quote="不履行法定职责")],
                    differs=[dict(page=NOTICE, paper="此致 示例市甲局", say=SAY),
                             dict(page="网页上没有这句话", paper="此致 示例市甲局", say="这句没有依据，不应当说。")]),
               dict(answers=[dict(name="请求事项", value=ORDER, quote="请求责令被申请人履行职责")])]
    agent = web.WebAgentRunner(channel="fixture", artifact_dir=tmp, preferences={},
                               planner_fn=lambda **kw: dict(action="pre_submit_pause"))
    with patch.object(form_answers, "papers", return_value=PAPER), \
            patch.object(form_answers.aph, "_call_gemini_json", side_effect=[*replies, *[{}] * 6]) as model:
        result = agent.run(page, goal="填写", portal_url=URL, field_values={"是否不作为": "否", "请求事项": "撤销决定"},
                           upload_map={"申请书": []}, max_steps=6)
    picked = page.evaluate("[...document.querySelectorAll('input:checked')].map(n=>n.parentElement.innerText)")
    check("A wrong earlier pick follows the application, also when the options change with it",
          picked == ["是", ORDER] and result["found_fields"] == {"是否不作为": "是", "请求事项": ORDER}
          and "'given': '否'" in model.call_args_list[0].args[0] and NOTICE in model.call_args_list[0].args[0])
    check("What the site decided against the application is told first, and only with both sentences",
          result["status"] == "PRE_SUBMIT_READY" and result["differs"] == [SAY] and result["note"].startswith(SAY))

    shot = Path(result["prefill_screenshot"])
    parts = [shot, *sorted(shot.parent.glob(shot.stem + ".part*.png"))]
    sizes = [struct.unpack(">II", p.read_bytes()[16:24]) for p in parts]
    check("A long form comes in readable pieces without the rest of the page",
          len(parts) == 3 and all(w < 1150 and h <= w * 1.15 for w, h in sizes))
    sent = []
    with patch.object(trusted_files, "delivery_copy", side_effect=lambda path, _: open(path, "rb")):
        trusted_files.send_file(lambda copy, _: sent.append(copy.name), shot, "", None)
    check("All pieces are sent in order", sent == list(map(str, parts)))

    alone = tmp / "one.png"
    alone.write_bytes(b"old")
    form_picture.shoot(page, alone, "补充说明")
    area = page.evaluate(form_picture._AREA, "补充说明")
    left, top, width, height = form_picture.slices(area)[0]
    check("An open field is shown with its surroundings in one picture", alone.read_bytes()[:4] == b"\x89PNG"
          and not list(tmp.glob("one.part*")) and top < area["at"] < top + height)
    page.close()
