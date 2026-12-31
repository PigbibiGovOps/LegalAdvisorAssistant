"""Exercise two-step forms, ambiguous clicks and prefill handoffs."""
from __future__ import annotations

import isolated_home  # noqa: F401
import sys
from contextlib import nullcontext
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock, patch

import session_manager as sm
import web_agent_runner as war


def _form_type(page_type):
    class Form(page_type):
        def __init__(self, modal="确认提交吗？", *, write="", receipt=True, tracking=True):
            super().__init__(url="https://example.invalid/form")
            self.stage = "ready_to_submit"
            self.modal = modal
            self.write = write
            self.receipt = receipt
            self.real_submits = 0
            self.hooks = {}
            self.context = SimpleNamespace(pages=[self], on=self.on_context, close=lambda: None)
            self.tracking = tracking
            self.set_default_timeout = self.goto = lambda *args, **kwargs: None

        def on(self, name, cb):
            self.hooks.setdefault(("page", name), []).append(cb)

        def on_context(self, name, cb):
            if name == "request" and not self.tracking:
                raise RuntimeError("fixture has no request events")
            self.hooks.setdefault(name, []).append(cb)

        def request(self, method, url):
            # No response follows. The event can originate in a frame or a popup.
            for cb in self.hooks.get("request", []):
                cb(SimpleNamespace(method=method, url=url))

        def inner_text(self, sel):
            if self.stage == "modal":
                return self.modal
            if self.stage == "submitted" and self.receipt:
                return "提交成功，受理编号：FIX-123456"
            return "旧记录 受理编号：OLD-654321"

        def evaluate(self, script, *args):
            if "checkVisibility" in script and "inModalList" not in script:
                return [f"dialog-{len(self.clicked)}"] if self.stage == "modal" else []
            if self.stage == "modal":
                label = self.modal_button
                if "top.querySelectorAll" in script:
                    return {"has_modal": True, "text": self.modal, "buttons": [label], "modal_id": f"dialog-{len(self.clicked)}"}
                if "inModalList" in script:
                    return [{"id": 0, "el_id": "choice", "text": label, "type": "button",
                             "tag": "button", "in_modal": True}]
            return super().evaluate(script, *args)

        @property
        def modal_button(self):
            return "确定" if self.modal == "确认提交吗？" else "引入签章"

        def _make_loc(self, selector="", label=""):
            loc = super()._make_loc(selector, label)
            if selector == "#choice" or label == self.modal_button or selector == "text=" + self.modal_button:
                loc.count = lambda: int(self.stage == "modal")
                loc.evaluate = lambda _: {"text": self.modal_button, "type": "button", "in_modal": True,
                                          "modal_id": f"dialog-{len(self.clicked)}", "modal_text": self.modal}
                loc.click = lambda **_: self.click(self.modal_button)
            elif selector == "#btn_submit" or label == "提交":
                loc.click = lambda **_: self.click("提交")
            return loc

        def click(self, label):
            self.clicked.append(label)
            if label == "提交" and self.modal and len(self.clicked) == 1:
                self.stage = "modal"
                if self.write:
                    self.request("DELETE", self.write)
            elif label == "引入签章":
                self.request("PATCH", "/sign")
                self.stage = "ready_to_submit"
            else:
                self.request("POST", "/submit")
                self.real_submits += 1
                self.stage = "submitted" if self.receipt or self.modal else "ready_to_submit"
    return Form


def _planner(**kw):
    if kw["obs"]["has_modal"]:
        return {"action": "click", "target_id": 0}
    return {"action": "click", "target_id": 1}


def _runner(tmp, page):
    return war.WebAgentRunner(channel="fixture", preferences={}, artifact_dir=tmp,
                              playbook_store_path=tmp / f"flow-{id(page)}.json",
                              playbook_md_path=tmp / "flow.md", planner_fn=_planner, verify_fn=lambda: {})


def _run(runner, page, *, approved=True, replies=(), steps=3):
    agent = runner(page)
    answers = iter(replies)
    ask = Mock(side_effect=lambda **kw: next(answers, (False, "")))
    with patch.object(agent, "_ask_user_live", ask):
        result = agent.run(page, goal="办理", allow_final_submit=approved, approval_id="fixture", max_steps=steps)
    return result, ask.call_count


def _check_confirmations(Form, run, check):
    for receipt in (True, False):
        page = Form(receipt=receipt)
        result, asks = run(page, steps=2)
        check(f"Two-step submission, receipt={receipt}",
              page.clicked == ["提交", "确定"] and page.real_submits == 1 and not asks
              and result["status"] == ("SUBMITTED" if receipt else "SUBMISSION_UNKNOWN")
              and result.get("receipt_no", "") == ("FIX-123456" if receipt else ""))

    page = Form()
    result, _ = run(page, approved=False)
    check("Unapproved two-step form sends nothing", result["status"] == "PRE_SUBMIT_READY" and not page.clicked)

    page = Form(modal="", receipt=False)
    result, asks = run(page)
    check("Plain final click cannot be repeated silently", result["status"] == "SUBMISSION_UNKNOWN"
          and page.real_submits == 1 and page.clicked == ["提交"] and asks == 1)


def _check_confirmation_requests(Form, run, check):
    for endpoint in ("/prepare", "/api/validate"):
        page = Form(write=endpoint)
        result, asks = run(page)
        check(f"Confirmation follows a request without a response ({endpoint})", result["status"] == "SUBMITTED"
              and result["receipt_no"] == "FIX-123456" and page.real_submits == 1 and not asks)


def _check_owner_instructions(Form, run, check):
    for replies in ([], [(True, "点引入签章继续")], [(True, "不要点引入签章")]):
        page = Form("送达地址确认书", write="/prepare")
        result, asks = run(page, replies=replies)
        accepted = replies == [(True, "点引入签章继续")]
        check(f"Unclear dialog needs one fresh owner instruction ({replies})",
              page.clicked == (["提交", "引入签章"] if accepted else ["提交"])
              and asks == (2 if accepted else 1) and result["status"] == "SUBMISSION_UNKNOWN")

    class RepeatedDialog(Form):
        def click(self, label):
            self.clicked.append(label)
            self.stage = "modal"
            if self.write:
                self.request("PUT", self.write)

    for write, expected in (("/prepare", 2), ("", 4)):
        page = RepeatedDialog(write=write)
        result, asks = run(page, steps=7)
        check(f"Repeated dialogs stop after {expected} permitted clicks",
              len(page.clicked) == expected and asks == 1 and result["status"] == "SUBMISSION_UNKNOWN")


def _check_observation(Form, check):
    page = Form()
    window = war.FinalClickWindow(page)
    page.stage = "modal"
    window.begin(page)
    page.modal = "送达地址确认书"
    snap = war.extract_page_elements_with_modal(page)
    check("Editing an already open modal cannot reset the final click",
          not window.observe(page, snap, "", baseline_known=True))
    window.begin(page)
    for method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        page.request(method, "/prepare")
        page.request(method, "/validate")
    check("Context counts all four write methods without a response and excludes validation",
          window.requests == 4)


def _check_receipt_during_reply(Form, runner, check):
    page = Form("送达地址确认书", write="/prepare")
    agent = runner(page)
    def reply_after_receipt(**kwargs):
        page.stage = "submitted"
        return True, "点引入签章继续"
    with patch.object(agent, "_ask_user_live", side_effect=reply_after_receipt):
        result = agent.run(page, goal="办理", allow_final_submit=True, approval_id="fixture")
    check("Receipt arriving while the owner answers prevents the next click",
          result["status"] == "SUBMITTED" and result["receipt_no"] == "FIX-123456" and page.clicked == ["提交"])


def _check_handoff(tmp, Form, runner, check):
    page = Form("送达地址确认书")
    agent = runner(page)
    pw = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=lambda **_: page.context))
    sync_api = SimpleNamespace(sync_playwright=lambda: nullcontext(pw))
    spec = {"portal_url": page.url, "channel": "fixture", "submit": {"submit_button_selector": "#btn_submit"}}
    with patch.dict(sys.modules, {"playwright.sync_api": sync_api}), patch.object(war, "WebAgentRunner", return_value=agent):
        result = sm.run_prefill_auto_submit(session_mgr=sm.SessionManager(tmp / "session"), spec=spec,
                                            approval_verified=True, env={})
    check("Prefill handoff observes before the signature step starts its own request",
          page.clicked == ["提交", "引入签章", "提交"] and page.real_submits == 1
          and result["status"] == "SUBMITTED" and result["receipt_no"] == "FIX-123456")


def _repeat_failure(tmp, page_type, check):
    page = page_type()
    page.stage = "ambiguous"
    runner = war.WebAgentRunner(channel="demo", artifact_dir=tmp / "repeat",
                                planner_fn=lambda **kw: {"action": "scroll", "delta_y": 100})
    with patch.object(war, "_execute_atomic_action", return_value=(False, "unavailable")) as execute:
        result = runner.run(page, goal="查进度", max_steps=6)
    check("Identical failed actions replan to the requested budget", execute.call_count == 6
          and result["status"] == "NEEDS_USER_INPUT")


def check_intercepted_submit(tmp, page_type, check):
    _repeat_failure(tmp, page_type, check)
    Form = _form_type(page_type)
    runner = partial(_runner, tmp)
    run = partial(_run, runner)
    _check_confirmations(Form, run, check)
    _check_confirmation_requests(Form, run, check)
    _check_owner_instructions(Form, run, check)
    _check_observation(Form, check)
    _check_receipt_during_reply(Form, runner, check)
    page = Form(tracking=False)
    result, asks = run(page, replies=[(True, "确定")])
    check("Missing context listener keeps the lock", result["status"] == "SUBMISSION_UNKNOWN"
          and page.clicked == ["提交"] and page.real_submits == 0)
    _check_handoff(tmp, Form, runner, check)
