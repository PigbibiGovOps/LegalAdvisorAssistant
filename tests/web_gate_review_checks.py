"""Regression cases for final click classification, handoff and receipt evidence."""
from contextlib import nullcontext
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import modal_resolver as mr
import session_manager as sm
import web_agent_runner as war
from web_agent_handoff_checks import _form_type, _runner


def _check_browser(check):
    if not shutil.which("node"):
        return
    fixture = Path(__file__).with_name("browser_submit_guard.cjs")
    result = subprocess.run(["node", str(fixture), "review", mr.MODAL_ID_JS],
                            input=war._CLICK_CONTEXT, capture_output=True, text=True, check=True)
    cases = json.loads(result.stdout)
    gate = war.ActionPolicyGate()
    action = {"action": "click"}
    check("delegated_final_link", cases["delegated"] and
          gate.evaluate(action, target_el=cases["delegatedTarget"])["decision"] == "pre_submit_pause")
    check("long_button_label", cases["long"] == [True, True] and not cases["longLink"] and all(
        gate.evaluate(action, target_el=target)["decision"] == "pre_submit_pause" for target in cases["longTargets"]))
    check("confirm_order_button", cases["order"])
    check("saml_assertion_handoff", cases["sso"])
    plan = {"target_label": "继续"}
    check("modal_instruction_identity", war.matches_instruction(cases["modalTarget"], plan,
          {"modal_id": cases["snapshotId"]}) and not war.matches_instruction(cases["modalTarget"], plan,
          {"modal_id": "different"}))


def _check_receipts(check):
    action = {"action": "click"}
    approved = war.ActionPolicyGate(allow_final_submit=True, approval_id="fixture")
    otp = approved.evaluate(action, target_el={"text": "发送验证码", "type": "button"})
    page = SimpleNamespace(inner_text=lambda _: "短信发送成功")
    check("otp_request_and_delivery", otp["decision"] == "allow"
          and approved.evaluate(action, target_el={"text": "发送"})["decision"] == "allow_final_submit"
          and not sm._receipt_text(page, {}, ["发送成功"], "填写材料")
          and not sm.submission_text_evidence("短信已成功发送", "", ["短信已成功发送"])[0]
          and not sm.submission_text_evidence("已成功发送验证码", "")[0])
    rejection = [{"url": "/submit", "body": '{"status":0,"msg":"重复提交"}'}]
    check("rejection_before_receipt", war._detect_receipt_or_error(
        "历史受理编号：ABC12345", (), (), rejection, before="") == ("not_submitted", "重复提交"))
    check("completion_in_context", sm.submission_text_evidence("提交成功", "提交成功后可查询进度")
          == ("提交成功", "") and not sm.submission_text_evidence("提交成功", "昨日提交成功")[0])
    check("whole_receipt_token", sm.submission_text_evidence("受理编号：AB1234_5678", "")[1] == "AB1234_5678"
          and not sm.submission_text_evidence("受理编号：AB1234_", "")[0])


def _check_window(Form, check):
    page = Form()
    window = war.FinalClickWindow(page)
    window.begin(page)
    progress = {"has_modal": True, "modal_id": "pending", "modal_text": "正在检查必填项，请稍候", "modal_buttons": ["关闭"]}
    released = window.observe(page, progress, "", baseline_known=True)
    page.request("POST", "/submit")
    check("progress_keeps_submit_lock", not released and window.requests == 1)

    window.begin(page)
    responses = []
    sm.watch_submit_responses(page.context, responses)
    url = "/case/submit?otp=fixture"
    page.request("POST", url)
    page.hooks["response"][0](SimpleNamespace(url=url, text=lambda: '{"status":1}', status=200,
                             request=SimpleNamespace(method="POST", timing={"startTime": 5000})))
    check("submit_with_otp_parameter", window.requests == 1
          and sm.classify_submit_response(responses).get("status") == "1"
          and sm._submit_endpoint_kind("/api?op=query") == "excluded")


def _prefill(tmp, page, agent):
    pw = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=lambda **_: page.context))
    api = SimpleNamespace(sync_playwright=lambda: nullcontext(pw))
    spec = {"portal_url": page.url, "channel": "fixture", "submit": {"submit_button_selector": "#btn_submit"}}
    with patch.dict(sys.modules, {"playwright.sync_api": api}), patch.object(war, "WebAgentRunner", return_value=agent):
        return sm.run_prefill_auto_submit(session_mgr=sm.SessionManager(tmp / "review"), spec=spec,
                                          approval_verified=True, env={})


def _check_handoffs(tmp, Form, check):
    page = Form("请填写材料")
    live = _runner(tmp, page)
    live.planner_fn = lambda **_: {"action": "pre_submit_pause"}
    agent = Mock(wraps=live)
    result = _prefill(tmp, page, agent)
    check("prefill_requires_submission", result["prefill_report"]["web_agent_handoff"]["status"] == "PRE_SUBMIT_READY"
          and not result["ok"] and result["not_submitted"]
          and result["status"] == "NEEDS_USER_INPUT")

    class Rejected(Form):
        def click(self, label):
            super().click(label)
            request = SimpleNamespace(method="POST", timing={"startTime": time.time() * 1000})
            for capture in self.hooks["response"]:
                capture(SimpleNamespace(url="/submit", request=request, status=200,
                                        text=lambda: '{"status":0,"msg":"重复提交"}'))

    agent.reset_mock()
    result = _prefill(tmp, Rejected("请检查表单"), agent)
    check("prefill_rejection_before_modal", not agent.run.called and result["status"] == "NEEDS_USER_INPUT"
          and result["not_submitted"] and "重复提交" in result["note"])


def check_review(tmp, page_type, check):
    Form = _form_type(page_type)
    _check_browser(check)
    _check_receipts(check)
    _check_window(Form, check)
    _check_handoffs(tmp, Form, check)
