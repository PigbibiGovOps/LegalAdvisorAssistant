import isolated_home  # noqa: F401

from form_job_checks import Page, Node, URL
import form_review
import session_manager
import web_agent_runner as web


class Form(Page):
    problem = ""
    acknowledgement = ""
    busy = False
    hint = None

    def __init__(self):
        super().__init__()
        self.stage = "editing"

    def evaluate(self, script, *args):
        if script == web._MASK_GEOMETRY:
            return dict(size=[320,200], rects=[])
        if script == form_review._VALIDATION:
            return self.problem
        return super().evaluate(script, *args)

    def screenshot(self, **kwargs):
        from io import BytesIO
        from PIL import Image
        buf = BytesIO()
        Image.new("RGB",(320,200),"white").save(buf,format="PNG")
        return buf.getvalue()

    def nodes(self):
        return [Control(self,"说明"), Control(self,"材料","","file"),
                Control(self,"send","提交","submit","button")]


class Control(Node):
    def evaluate(self, script, *args):
        if script == form_review._SLOT:
            return dict(text=self.page.acknowledgement, busy=self.page.busy, **(self.page.hint or {}))
        return super().evaluate(script, *args)


def run(tmp, check):
    file = tmp / "proof-one.pdf"
    file.write_bytes(b"fixture")
    values, uploads = {"说明":"样本"}, {"材料":[str(file)]}
    pause = dict(action="pre_submit_pause")
    click = dict(action="click", target_id=2, is_final_submit=True)
    def attempt(page, plan, approved=False):
        runner = web.WebAgentRunner(channel="fixture", artifact_dir=tmp, preferences={}, planner_fn=lambda **_:plan)
        return runner.run(page, goal="核对", portal_url=URL, field_values=values, upload_map=uploads, max_steps=1,
                          approval_id="fixture" if approved else "", allow_final_submit=approved)
    for plan, approved in [(pause,False), (click,False), (click,True)]:
        page = Form()
        result = attempt(page, plan, approved)
        check("Untouched form cannot advance " + plan["action"], not result["ok"] and "说明" in result["note"]
              and result["status"]=="NEEDS_USER_INPUT" and not page.sent)
    page = Form()
    page.values.update(values)
    for ack in ("", "wrong-proof-one.pdf", "other.pdf 上传完成", "proof-one.pdf 上传失败"):
        page.acknowledgement = ack
        result = attempt(page, pause)
        check("No file acceptance " + ack, not result["ok"] and file.name in result["note"])
    page.acknowledgement = file.name
    for problem in ["必填的地址","申请日期格式错误"]:
        page.problem = problem
        result = attempt(page, pause)
        check("Required or invalid field " + problem, not result["ok"] and problem in result["note"])
    page.problem = ""
    for state, wanted in ((dict(held=[file.name], native=True), ("", "")), (dict(held=[file.name]), ("", file.name)),
                          (dict(held=[], native=True), (file.name, "")),
                          (dict(held=[file.name], native=True, rejected=True), (file.name, ""))):
        check("The browser's own file control " + str(state), form_review.file_status(state, [str(file)]) == wanted)
    page.values["说明"] = "被覆盖"
    edited = attempt(page,pause)
    check("Unconfirmed value named in preview", edited["ok"] and "说明" in edited["note"])
    page.values.update(values)
    check("Visible acceptance", attempt(page,pause)["status"]=="PRE_SUBMIT_READY")
    page.acknowledgement = "上传完成"
    check("Slot finished", attempt(page,pause)["status"]=="PRE_SUBMIT_READY")
    uploads["材料"].append(str(tmp/"other.pdf"))
    check("One finish cannot cover two files", not attempt(page,pause)["ok"])
    static_checks(check, file)
    uncertain(check, tmp, file)


def uncertain(check, tmp, file):
    for hint in ({"icon":True}, {"thumbnail":True}, {"count":1}, {"changed":True},
                 {"busy":True}, {}):
        page, calls = Form(), []
        page.hint = hint
        page.acknowledgement = "" if hint else "附件（1）"
        page.values["说明"] = "12****89"
        def planner(**kwargs):
            calls.append(kwargs["som_screenshot"].is_file())
            return dict(action="pre_submit_pause")
        runner = web.WebAgentRunner(channel="fixture",artifact_dir=tmp,preferences={},planner_fn=planner)
        result = runner.run(page,goal="预览",portal_url=URL,field_values={"说明":"123456789"},
                            upload_map={"材料":[str(file)]},max_steps=3)
        check("One renewed screenshot " + str(hint), result["status"]=="PRE_SUBMIT_READY"
              and calls==[True,True] and not page.sent and "说明" in result["note"] and file.name in result["note"])
    for actual, expected in [("123 456 789","123456789"), ("2026年3月2日","2026-03-02")]:
        page.values["说明"] = actual
        check("Reformatted field " + actual, form_review.field_status(dict(tag="input"),page.nodes()[0],
              expected,"说明")==("",""))
    page.acknowledgement = "重新上传"
    report = session_manager.execute_prefill_steps(page,[dict(action="upload",target_id=1,files=[str(file)])])
    check("Static preview names uncertain upload", report["ok"] and file.name in report["warnings"][0]
          and not report["verified_uploads"])


def static_checks(check, file):
    page = Form()
    steps = [dict(action="upload", target_id=1, files=[str(file)])]
    try:
        session_manager.execute_prefill_steps(page, steps)
    except ValueError as exc:
        check("File selection alone is insufficient", file.name in str(exc) and page.files == [str(file)])
    else:
        check("File selection alone is insufficient", False)
    page.acknowledgement = file.name
    check("Static acceptance", session_manager.execute_prefill_steps(page, steps)["verified_uploads"] == [file.name])
    page.problem = "地址"
    try:
        session_manager.execute_prefill_steps(page, [dict(action="fill", target_id=0, value="样本")])
    except ValueError as exc:
        check("Static required field", "地址" in str(exc))
    else:
        check("Static required field", False)
