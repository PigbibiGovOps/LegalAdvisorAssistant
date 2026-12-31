"""Exercise the live click, upload and evidence boundaries in the web agent."""
from __future__ import annotations

import json
import os
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from PIL import Image

import ai_page_helper as aph
import portal_playbooks as pp
import session_manager as sm
import web_agent_runner as war
from browser_guard_checks import check_live_guard


def fake_page_snapshot(page, script):
    if script == war.form_review._VALIDATION:
        return ""
    if script == war._MASK_GEOMETRY:
        return {"size": [320, 200], "rects": [[40, 80, 240, 110]] if page.filled else []}
    if page.stage == "modal_address_confirm":
        page.overlay_detected = True
        return {
            "has_modal": True,
            "text": "送达地址确认书 版本号 20260101000000 签名",
            "buttons": ["引入签章", "更新签章"],
        }
    return None


class BoundControl:
    def element_handle(self, timeout: int) -> Any:
        return self

    def input_value(self, **kwargs):
        return self.page.filled.get(self._s, "")

    def evaluate(self, script: str) -> dict:
        if script == war.form_review._SLOT:
            return {"text":" ".join(Path(p).name for p in self.page.uploaded)}
        if script != war._CLICK_CONTEXT:
            raise ValueError("Unexpected probe")
        label = self._lb or ("提交" if self._s == "#btn_submit" else self._s)
        return {"text": label, "type": self.get_attribute("type"),
                "in_modal": self.page.stage == "modal_address_confirm"}


def _check_labels(gate, action, check):
    def decision(label: str, **attrs: Any) -> str:
        return gate.evaluate(action, target_el={"text": label, **attrs})["decision"]

    confirms = ["确定", "确认", "完成", "办理", "是", "OK"]
    check("G1 final verbs and contextual confirmations",
          all(decision(v) == "pre_submit_pause" for v in ("递交", "立即申报", "报送", "上报", "寄出", "发送"))
          and all(decision(v, type="submit") == decision(v, modal_text="现在提交申请？") == "pre_submit_pause"
                  for v in confirms)
          and all(decision(v, modal_text="选择日期") == "allow" for v in confirms)
          and all(decision(v) == "allow" for v in ("查看已提交", "提交记录", "暂存", "保存草稿", "引入签章"))
          and decision("确定", type="submit", login_or_search=True) == "allow"
          and decision("下一步", ancestor_labels=["递交材料"]) == "pre_submit_pause")

    consent = "我承诺所提交的材料真实有效"
    check("R1 checkbox, radio and associated labels keep RED checks",
          all(gate.evaluate({"action": act}, target_el={"type": t, "tag": tag, "ancestor_labels": [name]})["decision"] == want
              for act, tag in (("check", "input"), ("check", "label"), ("click", "input"), ("click", "label"))
              for t in ("checkbox", "radio") for name, want in ((consent, "allow"), ("同意撤回申请", "pause_ask_user"))))
    safe = ([{"text": name} for name in ("我要申报", "网上申报", "在线提交", "申报入口", "提交材料清单", "提交材料须知", "提交材料说明")]
            + [{"text": "递交申请", "navigation": True}, {"text": consent, "type": "checkbox"},
               {"text": "确定", "type": "button", "form_text": "确定 提交"},
               {"text": "引入签章", "modal_text": "确认后可提交立案"}, {"text": "关闭", "modal_text": "提交后不可修改"}])
    approved = war.ActionPolicyGate(allow_final_submit=True, approval_id="fixture")
    verdicts = []
    for ctx in [*safe, {"text": "确定", "type": "submit"}, {"text": "提交"}]:
        verdict = approved.evaluate(action, target_el=ctx)["decision"]
        verdicts.append(verdict)
        if verdict == "allow_final_submit":
            approved.mark_final_submit_executed()
    check("R2–R5 ordinary controls preserve approval for one real submission",
          verdicts == ["allow"] * len(safe) + ["allow_final_submit", "block_duplicate_submit"]
          and all(decision("确定", modal_text=text) == "pre_submit_pause"
                  for text in ("确认提交吗？", "提交后不可修改", "是否报送材料")))


def _runner(tmp, planner, **kw):
    return war.WebAgentRunner(channel="fixture", artifact_dir=tmp, playbook_store_path=tmp / "gates.json",
                              playbook_md_path=tmp / "gates.md", planner_fn=planner, **kw)


def _check_live_targets(tmp, page_type, runner, gate, action, check):
    class PointPage(page_type):
        viewport_size = {"width": 320, "height": 200}
        point = None

        def evaluate_handle(self, script: str, point: tuple) -> Any:
            if script != war.form_controls._POINT_TARGET:
                raise ValueError("Not a coordinate probe")
            self.point = point
            return self

        def as_element(self) -> Any:
            return self._make_loc(selector="#btn_submit")

    page = PointPage()
    page.stage = "ready_to_submit"
    xy = {**action, "target_id": -1, "selector": "#contact_phone", "click_xy": [500, 900]}
    result = runner(lambda **_: xy).run(page, goal="检查", max_steps=1)
    mouse_hits = []
    page.mouse = SimpleNamespace(click=lambda *pos: mouse_hits.append(pos))
    with patch.object(type(page), "as_element", side_effect=RuntimeError("unavailable")):
        unknown = runner(lambda **_: xy).run(page, goal="检查", max_steps=1)
    check("G2 coordinate target is probed before approval", result["status"] == "PRE_SUBMIT_READY"
          and page.point == (160, 180) and not page.clicked and not mouse_hits
          and unknown["status"] == "NEEDS_USER_INPUT")
    check("G2 planner selector and partial labels cannot redirect a click",
          war._resolve_target_locator(page, None, {**action, "selector": "#btn_submit"}) is None
          and war._resolve_target_locator(page, None, {"target_label": "提"}) is None)
    _check_uploads(page, tmp, gate, check)
    _check_bound_click(page, xy, mouse_hits, runner, gate, action, check)


def _check_uploads(page, tmp, gate, check):
    allowed_file = str(tmp / "approved.txt")
    plan = {"action": "upload", "field_key": "attachment", "files": [str(tmp / "planner.txt")]}
    slots = {"attachment": [allowed_file]}
    uploads = war.ActionPolicyGate(allowed_upload_files={allowed_file})
    def execute_upload(mapping: dict) -> bool:
        return war._execute_atomic_action(page, plan, {"selector": "#evidence_file"}, field_values={}, upload_map=mapping)[0]
    check("R6 gate and execution use the authorized slot only",
          gate.evaluate(plan, upload_map=slots)["decision"] == "deny"
          and uploads.evaluate({**plan, "files": [allowed_file]})["decision"] == "deny"
          and uploads.evaluate(plan, upload_map=slots)["decision"] == "allow"
          and not execute_upload({}) and execute_upload(slots) and page.uploaded == [allowed_file])


def _check_bound_click(page, xy, mouse_hits, runner, gate, action, check):
    handle = SimpleNamespace(click=lambda **_: (_ for _ in ()).throw(RuntimeError("detached")))
    with patch.object(war, "_resolve_click", return_value=(handle, {"text": "引入签章"}, (160, 180))):
        runner(lambda **_: xy).run(page, goal="检查", max_steps=1)
    check("G2 failed bound click never falls back to mouse", not mouse_hits and not page.clicked)

    for tier in ("L0", "L1"):
        fast = {"tier": tier, "modal_marker": "选择", "button_text": "下一步"}
        with patch.object(war.WebAgentRunner, "_try_l0_l1_modal_fastpath", return_value=fast), \
                patch.object(war, "_resolve_click", return_value=(handle, {"title": "报送"}, None)):
            result = runner(lambda **_: {}).run(page, goal="检查", max_steps=1)
        check(f"G2 {tier} modal rule uses the live control", result["status"] == "PRE_SUBMIT_READY")
    with patch.object(pp, "get_distilled_playbook", return_value={"distilled_steps": [
        {**action, "selector": "#btn_submit"}]}):
        replay, _ = runner(lambda **_: {})._try_replay_distilled_steps(
            page, portal_url="", policy=gate, field_values={}, upload_map={})
    check("G2 replay stops at live submit control", not replay and not page.clicked)


def _check_page_receipts(page, check):
    before = "查询码：SAMPLE01 提交成功 请填写"
    stale = sm.submission_text_evidence(before + " 请凭查询码查询办理进度", before)
    body = before + " 新的受理编号：TEST-2345"
    check("E1 receipt needs a new phrase or a labelled code",
          stale == ("", "") and sm.submission_text_evidence(body, before)[1] == "TEST-2345"
          and sm.submission_text_evidence("受理成功", "") == ("受理成功", "")
          and sm.submission_text_evidence("查询码 ABCDEF 流水号 12345", "") == ("", "")
          and not sm.submission_text_evidence("查看已提交", "")[0]
          and not sm.verified_receipt("提交成功", "请在提交成功后保存编号", "")[0]
          and not sm._receipt_text(page, {"message": "请凭查询码查询办理进度"}, ["查询码"], before))
    negative = war._detect_receipt_or_error
    check("E1 stale negative evidence keeps the submit lock",
          negative("请填写", (), ("请填写",), before="请填写") == ("", "")
          and negative("提交失败", (), ("提交失败",), before="")[0] == "not_submitted")


def _check_response_window(success, keywords, check):
    unrelated = [{**success, "url": u} for u in ("/captcha", "/upload/submit", "/login", "/query", "/generic")]
    check("E1 response needs a fresh submission request",
          not sm.classify_submit_response(unrelated)
          and not sm.responses_since([success, {**success, "started": 1}], 1, 2)
          and sm.classify_submit_response(sm.responses_since([success, success], 1, 2))["status"] == "1")
    check("R7 site receipt phrases must be explicit and fresh",
          all(sm.submission_text_evidence(text, "", keywords) == (text, "")
              and sm.submission_text_evidence(text, text, keywords) == ("", "") for text in keywords[:2])
          and not sm.submission_text_evidence("请凭查询码或业务单号查询", "", keywords)[0]
          and not sm.submission_text_evidence("操作成功后请返回", "", keywords)[0])


def _check_captured_responses(keywords, check):
    captures = []
    hooks = {}
    sm.watch_submit_responses(SimpleNamespace(on=lambda name, cb: hooks.update({name: cb})), captures)
    def capture(url: str, message: str, **attrs: Any) -> dict:
        body = json.dumps({"success": True, "message": message, **attrs})
        hooks["response"](SimpleNamespace(url=url, text=lambda: body, status=200,
                                          request=SimpleNamespace(method="POST", timing={"startTime": 5000})))
        return {"url": url, "body": body}
    unknowns = [capture("/api/process", msg) for msg in ("操作成功", "提交成功", "受理编号 TEST-12345")]
    excluded = [capture(url, "提交成功") for url in ("/upload/submit", "/captcha", "/login", "/api?op=query")]
    weak = [capture("/api/process", "查询码"), capture("/api/process", "", hint="提交成功"),
            capture("/api/process", "提交成功", success=False)]
    check("R7 unknown write responses need their own receipt, excluded and pre-click requests never count",
          len(captures) == len(unknowns + weak)
          and all(sm.classify_submit_response([r], keywords).get("status") == "1" for r in unknowns)
          and sm.classify_submit_response(unknowns[-1:], keywords).get("receipt_no") == "TEST-12345"
          and not sm.classify_submit_response(excluded + weak, keywords)
          and not sm.responses_since(captures, 0, 6))
    return unknowns[-1]


def _check_verifier(post, done, runner, check):
    claims = []
    def verify() -> dict:
        claims.append(True)
        return {"verdict": "confirmed_submitted", "evidence": "受理成功"}
    post.stage = "ready_to_submit"
    plans = iter([{"action": "click", "target_id": 1}, done])
    result = runner(lambda **_: next(plans), verify_fn=verify).run(
        post, goal="检查", approval_id="fixture", allow_final_submit=True)
    check("E2 planner claim goes to independent verification and invented quote fails",
          result["status"] == "SUBMISSION_UNKNOWN" and not result.get("receipt_no") and claims == [True])
    check("E2 verifier needs a fresh quote from the actual page",
          sm.verified_receipt("本机关已收妥您的材料", "本机关已收妥您的材料。", "") == ("本机关已收妥您的材料", "")
          and not sm.verified_receipt("受理成功", "处理中", "")[0]
          and not sm.verified_receipt("请凭查询码查询办理进度", post.inner_text("body"), "")[0])


def _check_response_receipts(outcome_page, runner, success, fresh_receipt, check):
    # Drive response capture through the last iteration and final verification, including an
    # unrelated success, an earlier real submission, and a fresh response to the current one.
    for endpoint, expected in (("/api/upload", "SUBMISSION_UNKNOWN"), ("/api/submit", "SUBMITTED")):
        response_page = outcome_page()
        response_page.stage = "ready_to_submit"
        responses = [success]
        response_page.wait_for_timeout = lambda ms: responses.append({**success, "url": endpoint})
        result = runner(lambda **_: {"action": "click", "target_id": 1}, verify_fn=lambda: {}).run(
            response_page, goal="检查", approval_id="fixture", allow_final_submit=True,
            submit_responses=responses, max_steps=1)
        check(f"E1 final click response window {endpoint}", result["status"] == expected and not result.get("receipt_no"))

    for steps in (1, 2):
        response_page = outcome_page()
        response_page.stage = "ready_to_submit"
        fresh = []
        response_page.wait_for_timeout = lambda ms: fresh.append(fresh_receipt)
        result = runner(lambda **_: {"action": "click", "target_id": 1}, verify_fn=lambda: {}).run(
            response_page, goal="检查", approval_id="fixture", allow_final_submit=True,
            submit_responses=fresh, max_steps=steps)
        check(f"R7 response-only labelled code reaches the final receipt ({steps} steps)",
              result["status"] == "SUBMITTED" and result.get("receipt_no") == "TEST-12345")


def _check_model_images(post, done, runner, check):
    post.filled["example"] = "fixture"
    model_pixels = []
    def read_pixels(path: Path) -> None:
        with Image.open(path) as im:
            model_pixels.append((im.getpixel((100, 90)), im.getpixel((15, 15))))
    def planner(**kwargs: Any) -> dict:
        read_pixels(kwargs["som_screenshot"])
        return done
    def verifier(*args: Any, **kwargs: Any) -> dict:
        read_pixels(kwargs["screenshot_path"])
        return {"verdict": "unknown"}
    with patch.object(aph, "verify_submission_outcome_with_ai", side_effect=verifier):
        result = runner(planner).run(post, goal="检查", already_clicked_final_submit=True, max_steps=1)
    with Image.open(result["receipt_screenshot"]) as original:
        original_pixel = original.getpixel((100, 90))
    check("P1 both external images mask filled rectangles and preserve surrounding pixels",
          model_pixels == [((0, 0, 0), original_pixel)] * 2 and original_pixel != (0, 0, 0))
    paths = []
    with patch.object(post, "evaluate", return_value=None), patch.object(
        aph, "verify_submission_outcome_with_ai", side_effect=lambda *a, **kw: paths.append(kw["screenshot_path"]) or {}
    ):
        runner(lambda **kw: paths.append(kw["som_screenshot"]) or done).run(
            post, goal="检查", already_clicked_final_submit=True, max_steps=1)
    check("P1 missing geometry forces text only for planning and verification", paths == [None, None])


def check_submit_boundaries(tmp, page_type, check):
    gate = war.ActionPolicyGate()
    action = {"action": "click", "target_label": "下一步"}
    runner = partial(_runner, tmp)
    _check_labels(gate, action, check)
    check_live_guard(gate, action, war._CLICK_CONTEXT, check)
    _check_live_targets(tmp, page_type, runner, gate, action, check)
    _check_page_receipts(page_type(), check)
    success = {"url": "/case/submit", "body": '{"success":true}'}
    keywords = ("操作成功", "感谢您的反映", "查询码", "业务单号")
    _check_response_window(success, keywords, check)
    fresh_receipt = _check_captured_responses(keywords, check)

    class OutcomePage(page_type):
        def inner_text(self, sel: str) -> str:
            return "请填写 请凭查询码查询办理进度"

    done = {"action": "done_submitted", "reason": "模型判断成功", "receipt_no": "未经核验的回执"}
    post = OutcomePage()
    _check_verifier(post, done, runner, check)
    _check_response_receipts(OutcomePage, runner, success, fresh_receipt, check)
    _check_model_images(post, done, runner, check)


def check_viewport_and_opaque_click(tmp, gate_pre, check):
    # WA-10: Large 1366x900 PNG auto-compresses to compact JPEG for Vision Gateway + coordinate click fallback
    import ai_service_client as asc

    big_png = tmp / "full_viewport.png"
    # Create a 1366x900 noisy image whose raw PNG base64 far exceeds 300KB
    raw_rgb = os.urandom(1366 * 900 * 3)
    Image.frombytes("RGB", (1366, 900), raw_rgb).save(big_png, format="PNG")
    raw_b64_len = len(big_png.read_bytes()) * 4 // 3
    encoded = asc._encode_inline_image(big_png)

    coord_clicks: list[tuple[float, float]] = []

    class _MouseOnlyPage:
        viewport_size = {"width": 1000, "height": 800}

        class _Mouse:
            def click(self, x: float, y: float) -> None:
                coord_clicks.append((x, y))

        mouse = _Mouse()

        def wait_for_timeout(self, ms: int) -> None:
            pass

    opaque_page = _MouseOnlyPage()
    xy_action = {"action": "click", "target_label": "引入签章", "click_xy": [750, 250]}
    _, opaque, point = war._resolve_click(opaque_page, None, xy_action)
    opaque_pre = gate_pre.evaluate(xy_action, target_el=opaque)
    opaque_approved = war.ActionPolicyGate(allow_final_submit=True, approval_id="fixture")
    opaque_ok = opaque_approved.evaluate(xy_action, target_el=opaque)
    check(
        "WA-10 全屏大图PNG自动压缩为紧凑JPEG不再被AI Gateway静默丢弃，且支持视觉归一化坐标兜底点击",
        raw_b64_len > 300_000
        and encoded is not None
        and encoded[0] == "image/jpeg"
        and len(encoded[1]) <= asc.MAX_INLINE_IMAGE_B64
        and point == (750, 200) and not coord_clicks
        and opaque_pre["decision"] == "pause_ask_user"
        and opaque_ok["decision"] == "allow_final_submit",
        f"raw_b64={raw_b64_len} comp_mime={encoded[0] if encoded else None} comp_b64={len(encoded[1]) if encoded else 0} xy={coord_clicks}",
    )
