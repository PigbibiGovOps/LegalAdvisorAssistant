#!/usr/bin/env python3
"""Offline unit & integration tests for universal visual WebAgentRunner, modal resolver,
true playbook learning, live pause-resume, and seamless L0->L2 fallback.
"""
from __future__ import annotations

import isolated_home, os  # noqa: E401, F401  (isolated_home must stay first)
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import ai_page_helper as aph  # noqa: E402
import approval_store as aps  # noqa: E402
import auth_challenge as ac  # noqa: E402
import modal_resolver as mr  # noqa: E402
import portal_playbooks as pp  # noqa: E402
import session_manager as sm  # noqa: E402
import telegram_agy_bridge as br  # noqa: E402
import web_agent_runner as war  # noqa: E402
from adapters.web_portal import WebPortalAdapter  # noqa: E402
from web_agent_boundary_checks import (
    BoundControl, check_submit_boundaries, check_viewport_and_opaque_click, fake_page_snapshot,
)
from web_agent_handoff_checks import check_intercepted_submit
from web_gate_review_checks import check_review
import form_job_checks

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(cond), detail))
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {name}" + (f" :: {detail}" if detail else ""))


class _StatefulFakePage:
    """Simulated multi-step Playwright page with custom overlay modals, form fields, and receipt state."""

    def __init__(self, *, url: str = "https://zxfw.court.gov.cn/zxfw/#/case") -> None:
        self.url = url
        self.stage = "modal_address_confirm"  # -> ready_to_submit -> submitted
        self.clicked: list[str] = []
        self.filled: dict[str, str] = {}
        self.uploaded: list[str] = []
        self.wait_calls: int = 0
        self.overlay_detected: bool = False

    def wait_for_timeout(self, ms: int) -> None:
        self.wait_calls += 1

    def screenshot(self, *, path: str | None = None, full_page: bool = False, scale: str = "css") -> bytes:
        # Write a tiny valid PNG using Pillow if available, else minimal PNG header bytes
        png_bytes = b"\x89PNG\r\n\x1a\n"
        try:
            from io import BytesIO
            from PIL import Image

            buf = BytesIO()
            Image.new("RGB", (320, 200), (245, 247, 250)).save(buf, format="PNG")
            png_bytes = buf.getvalue()
        except Exception:
            pass
        if path:
            Path(path).write_bytes(png_bytes)
        return png_bytes

    def inner_text(self, sel: str) -> str:
        if self.stage == "modal_address_confirm":
            return "送达地址确认书 版本号 20260101000000 引入签章 更新签章"
        if self.stage == "ready_to_submit":
            return "在线立案 填写案情摘要 提交申请"
        if self.stage == "submitted":
            return "立案申请已提交，受理编号 ZX20261221001"
        if self.stage == "ambiguous":
            return "系统处理中，请稍候查看列表"
        return "未知状态"

    def evaluate(self, script: str, *args: Any) -> Any:
        if script in (war.form_review._VALIDATION, war._MASK_GEOMETRY) or "top.querySelectorAll" in script:
            return fake_page_snapshot(self, script)
        # 2) web_agent_runner.extract_page_elements_with_modal
        if "inModalList" in script:
            if self.stage == "modal_address_confirm":
                return [
                    {
                        "id": 0,
                        "tag": "span",
                        "role": "button",
                        "type": "",
                        "name": "",
                        "el_id": "",
                        "cls": "u-btn-primary",
                        "placeholder": "",
                        "aria": "",
                        "text": "引入签章",
                        "in_modal": True,
                        "in_footer": False,
                        "rect": {"x": 200, "y": 40, "w": 68, "h": 28},
                    },
                    {
                        "id": 1,
                        "tag": "span",
                        "role": "button",
                        "type": "",
                        "name": "",
                        "el_id": "",
                        "cls": "u-btn-default",
                        "placeholder": "",
                        "aria": "",
                        "text": "更新签章",
                        "in_modal": True,
                        "in_footer": False,
                        "rect": {"x": 272, "y": 40, "w": 68, "h": 28},
                    },
                ]
            if self.stage == "ready_to_submit":
                return [
                    {
                        "id": 0,
                        "tag": "input",
                        "role": "textbox",
                        "type": "text",
                        "name": "contact_phone",
                        "el_id": "contact_phone",
                        "cls": "uni-input",
                        "placeholder": "请输入联系电话",
                        "aria": "",
                        "text": "",
                        "in_modal": False,
                        "in_footer": False,
                        "rect": {"x": 40, "y": 80, "w": 200, "h": 30},
                    },
                    {
                        "id": 1,
                        "tag": "button",
                        "role": "button",
                        "type": "submit",
                        "name": "",
                        "el_id": "btn_submit",
                        "cls": "primary-submit",
                        "placeholder": "",
                        "aria": "",
                        "text": "提交",
                        "in_modal": False,
                        "in_footer": False,
                        "rect": {"x": 120, "y": 140, "w": 80, "h": 32},
                    },
                    {
                        "id": 2,
                        "tag": "input",
                        "role": "",
                        "type": "file",
                        "name": "evidence_file",
                        "el_id": "evidence_file",
                        "cls": "",
                        "placeholder": "",
                        "aria": "上传证据",
                        "text": "",
                        "in_modal": False,
                        "in_footer": False,
                        "rect": {"x": 40, "y": 115, "w": 160, "h": 24},
                    },
                ]
            return []
        return None

    def _make_loc(self, selector: str = "", label: str = "") -> Any:
        page = self

        class _Loc(BoundControl):
            def __init__(self, s: str, lb: str) -> None:
                self.page = page
                self._s = s
                self._lb = lb
                self.first = self
                self.last = self

            def count(self) -> int:
                # Deliberately miss standard .el-dialog selectors so generic overlay detector is exercised!
                if any(k in self._s for k in (".el-dialog", ".ant-modal", ".uni-popup", ".modal", ".dialog", "aria-modal")):
                    return 0
                if self._s == "#contact_phone" or self._s == "input[name='contact_phone']:visible":
                    return 1 if page.stage == "ready_to_submit" else 0
                if self._s == "#evidence_file" or "type='file'" in self._s:
                    return 1 if page.stage == "ready_to_submit" else 0
                if self._s == "#btn_submit" or self._lb == "提交" or self._s == "text=提交":
                    return 1 if page.stage == "ready_to_submit" else 0
                if self._lb in {"引入签章", "更新签章"} or self._s in {"text=引入签章", "text=更新签章"}:
                    return 1 if page.stage == "modal_address_confirm" else 0
                return 0

            def wait_for(self, state: str = "visible", timeout: int = 5000) -> None:
                if self.count() <= 0:
                    raise RuntimeError(f"Timeout waiting for {self._s or self._lb}")

            def inner_text(self, timeout: int = 1000) -> str:
                return self._lb

            def get_attribute(self, attr: str, timeout: int = 800) -> str:
                if attr == "type" and (self._s == "#btn_submit" or self._lb == "提交"):
                    return "submit"
                return ""

            def locator(self, sub: str) -> Any:
                return _Loc(sub, "")

            def get_by_role(self, role: str, name: str = "", exact: bool = False) -> Any:
                return _Loc("", name)

            def get_by_text(self, text: str, exact: bool = True) -> Any:
                return _Loc("", text)

            def click(self, timeout: int = 5000) -> None:
                target = self._lb or self._s
                page.clicked.append(target)
                if "引入签章" in target:
                    page.stage = "ready_to_submit"
                elif target in {"#btn_submit", "提交", "text=提交"}:
                    page.stage = "submitted"

            def fill(self, value: str, timeout: int = 5000) -> None:
                page.filled[self._s or self._lb] = value

            def set_input_files(self, files: list[str], timeout: int = 15000) -> None:
                page.uploaded.extend(files)

        return _Loc(selector, label)

    def locator(self, sel: str) -> Any:
        return self._make_loc(selector=sel)

    def get_by_role(self, role: str, name: str = "", exact: bool = False) -> Any:
        return self._make_loc(label=name)

    def get_by_text(self, text: str, exact: bool = True) -> Any:
        return self._make_loc(label=text)


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        form_job_checks.run(tmp, check)

        check_submit_boundaries(tmp, _StatefulFakePage, check)
        check_intercepted_submit(tmp, _StatefulFakePage, check)
        check_review(tmp, _StatefulFakePage, check)

        # WA-1: modal_resolver generic overlay detection + unified AI Gateway routing + sub_workflow_step
        page1 = _StatefulFakePage()
        snap = mr.extract_visible_modal_snapshot(page1)
        shot1 = tmp / "court_modal.png"
        page1.screenshot(path=str(shot1))

        # Verify classify_modal_with_vision routes through aph._call_gemini_json (unified Gateway)
        gw_called: list[str] = []
        orig_gemini = aph._call_gemini_json

        def _fake_gw(prompt: str, **kwargs: Any) -> dict[str, Any]:
            gw_called.append(prompt[:40])
            return {
                "category": "sub_workflow_step",
                "modal_title": "送达地址确认书",
                "button_text": "引入签章",
                "requires_user_confirm": True,
                "confirmed_not_submitted": True,
                "summary": "法院弹出送达地址确认书，需要点击引入签章后继续",
            }

        aph._call_gemini_json = _fake_gw
        try:
            sub_res = mr.resolve_post_submit_modal(
                page1,
                channel="court_online",
                screenshot_path=shot1,
                playbook_store_path=tmp / "pb1.json",
            )
        finally:
            aph._call_gemini_json = orig_gemini

        check(
            "WA-1 通用浮层探测捕获自定义法院弹窗且modal_resolver统一走AI Gateway识别sub_workflow_step",
            snap["has_modal"] is True
            and page1.overlay_detected is True
            and "引入签章" in snap["buttons"]
            and len(gw_called) == 1
            and sub_res["action"] == "sub_workflow"
            and sub_res["confirmed_not_submitted"] is True
            and sub_res["modal_title"] == "送达地址确认书",
            f"snap={snap['buttons']} res={sub_res}",
        )

        # WA-2: portal_playbooks rejects boilerplate pollution, uses visual diagnosis, caches safe L0 preferences, blocks high-risk caching
        pb_store = tmp / "pb2.json"
        pb_md = tmp / "PORTAL_PLAYBOOKS.md"
        generic_diag = pp.diagnose_commit_failure(
            "court_online",
            {"ok": False, "status": "SUBMISSION_UNKNOWN", "detail": "页面未出现明确的提交成功/受理编号提示，已按防重红线记为待核实"},
        )
        skipped_rec = pp.record_portal_learning(
            "court_online",
            symptom=generic_diag["symptom"],
            required_action=generic_diag["required_action"],
            store_path=pb_store,
            md_path=pb_md,
        )
        vis_diag = pp.diagnose_commit_failure(
            "court_online",
            {
                "ok": False,
                "status": "SUBMISSION_UNKNOWN",
                "receipt": {"receipt_screenshot": str(shot1)},
            },
            vision_diagnose_fn=lambda p, ch: {
                "site_prompt": "送达地址确认书弹窗（可选按钮：引入签章、更新签章）",
                "confirmed_not_submitted": True,
                "required_action": "点引入签章后继续提交",
            },
        )
        pref_ok = pp.record_user_modal_preference(
            "court_online",
            modal_marker="送达地址确认书",
            button_text="引入签章",
            portal_url="https://zxfw.court.gov.cn/",
            store_path=pb_store,
            md_path=pb_md,
        )
        pref_blocked = pp.record_user_modal_preference(
            "court_online",
            modal_marker="电子送达",
            button_text="确认签收",
            store_path=pb_store,
            md_path=pb_md,
        )
        l0_hit = pp.match_learned_modal_action(
            "court_online",
            "送达地址确认书 版本号 20260101000000",
            ["引入签章", "更新签章"],
            store_path=pb_store,
        )
        check(
            "WA-2 portal_playbooks拒写兜底套话、自然提示无内部术语外泄、视觉诊断准确识别未提交弹窗且高危按钮禁缓存",
            generic_diag["should_learn"] is False
            and "PORTAL_PLAYBOOKS.md" not in generic_diag["user_message"]
            and "SUBMISSION_UNKNOWN" not in generic_diag["user_message"]
            and skipped_rec.get("skipped") is True
            and vis_diag["confirmed_not_submitted"] is True
            and vis_diag["should_learn"] is True
            and "送达地址确认书" in vis_diag["site_prompt"]
            and not pref_ok.get("skipped")
            and pref_blocked.get("skipped") is True
            and bool(l0_hit and l0_hit["button_text"] == "引入签章"),
            f"skipped={skipped_rec} l0={l0_hit}",
        )

        # WA-3: ActionPolicyGate Red / Yellow / Green enforcement
        gate_pre = war.ActionPolicyGate(allow_final_submit=False, allowed_upload_files={str(shot1)})
        gate_app = war.ActionPolicyGate(allow_final_submit=True, approval_id="apr_001", allowed_upload_files={str(shot1)})
        d_green = gate_pre.evaluate({"action": "click"}, target_el={"text": "引入签章"})
        d_yellow_block = gate_pre.evaluate({"action": "click"}, target_el={"text": "提交申请"})
        d_yellow_plain_btn = gate_pre.evaluate(
            {"action": "click", "target_label": "提交", "is_final_submit": False},
            target_el={"text": "提交", "type": "button", "el_id": "btn_1", "in_modal": False},
        )
        d_yellow_ok = gate_app.evaluate({"action": "click", "target_label": "提交申请"})
        gate_app.mark_final_submit_executed("提交申请")
        d_dup_block = gate_app.evaluate({"action": "click", "target_label": "提交申请"})
        d_red_sign = gate_app.evaluate({"action": "click", "target_label": "确认签收"})
        d_red_modal = gate_app.evaluate(
            {"action": "click", "target_label": "确定"},
            target_el={"text": "确定", "in_modal": True},
            modal_text="请确认缴纳诉讼费 50 元并立即支付",
        )
        d_up_ok = gate_pre.evaluate({"action": "upload", "field_key": "attachment"}, upload_map={"attachment": [str(shot1)]})
        d_up_deny = gate_pre.evaluate({"action": "upload", "field_key": "attachment"}, upload_map={"attachment": [str(tmp / "unapproved.pdf")]})
        check(
            "WA-3 ActionPolicyGate严格执行绿灯放行、黄灯未批拦截/获批单次防重、红灯永不自动点与上传白名单",
            d_green["decision"] == "allow"
            and d_yellow_block["decision"] == "pre_submit_pause"
            and d_yellow_plain_btn["decision"] == "pre_submit_pause"
            and d_yellow_ok["decision"] == "allow_final_submit"
            and d_dup_block["decision"] == "block_duplicate_submit"
            and d_red_sign["decision"] == "pause_ask_user"
            and d_red_modal["decision"] == "pause_ask_user"
            and d_up_ok["decision"] == "allow"
            and d_up_deny["decision"] == "deny",
            f"pre={d_yellow_block['decision']} dup={d_dup_block['decision']} red={d_red_modal['decision']}",
        )

        # WA-4: End-to-end WebAgentRunner reproducing screenshot flow + PII isolation + trajectory distillation + SoM
        page4 = _StatefulFakePage()
        pb4 = tmp / "pb4.json"
        md4 = tmp / "PORTAL_PLAYBOOKS_4.md"
        seen_field_keys: list[list[str]] = []
        som_paths: list[bool] = []
        secret_phone = "13800138000"

        def _planner_e2e(**kw: Any) -> dict[str, Any]:
            seen_field_keys.append(list(kw.get("field_keys") or []))
            if kw.get("som_screenshot"):
                som_paths.append(Path(kw["som_screenshot"]).is_file())
            obs = kw["obs"]
            if obs.get("has_modal"):
                return {
                    "action": "click",
                    "target_id": 0,
                    "target_label": "引入签章",
                    "modal_title": "送达地址确认书",
                    "reason": "点击引入签章关闭送达地址确认书弹窗",
                }
            if "#contact_phone" not in page4.filled:
                return {
                    "action": "fill",
                    "target_id": 0,
                    "field_key": "phone",
                    "target_label": "联系电话",
                    "reason": "使用本地 field_key 填入联系电话",
                }
            if not page4.uploaded:
                return {
                    "action": "upload",
                    "target_id": 2,
                    "field_key": "evidence_slot",
                    "target_label": "上传证据",
                    "reason": "按语义槽位 field_key 上传已授权文件",
                }
            return {
                "action": "click",
                "target_id": 1,
                "target_label": "提交",
                "is_final_submit": True,
                "reason": "已获批执行最终提交",
            }

        runner4 = war.WebAgentRunner(
            channel="court_online",
            artifact_dir=tmp / "art4",
            playbook_store_path=pb4,
            playbook_md_path=md4,
            planner_fn=_planner_e2e,
        )
        res4 = runner4.run(
            page4,
            goal="完成成都高新区法院立案提交",
            portal_url="https://zxfw.court.gov.cn/zxfw/#/case",
            field_values={"phone": secret_phone},
            upload_map={"evidence_slot": [str(shot1)]},
            allow_final_submit=True,
            approval_id="apr_court_4",
            max_steps=8,
        )
        distilled4 = pp.get_distilled_playbook("court_online", portal_url="https://zxfw.court.gov.cn/zxfw/#/case", store_path=pb4)
        md4_txt = md4.read_text(encoding="utf-8") if md4.is_file() else ""
        check(
            "WA-4 WebAgentRunner端到端处理送达地址确认书->本地安全填表->语义槽位上传->获批提交->自动蒸馏轨迹且零PII落盘",
            res4["ok"] is True
            and res4["status"] == "SUBMITTED"
            and res4["learned_playbook"] is True
            and page4.filled.get("#contact_phone") == secret_phone
            and page4.uploaded == [str(shot1)]
            and secret_phone not in md4_txt
            and secret_phone not in pb4.read_text(encoding="utf-8")
            and len(distilled4["distilled_steps"]) >= 3
            and any(ma.get("button_text") == "引入签章" for ma in distilled4["modal_actions"])
            and som_paths and all(som_paths),
            f"status={res4['status']} steps={len(distilled4['distilled_steps'])} uploaded={page4.uploaded}",
        )

        # WA-5: Live in-place Pause-Resume via AuthChallengeStore(kind="user_choice") + telegram_agy_bridge + L0 second-run hit
        page5 = _StatefulFakePage()
        pb5 = tmp / "pb5.json"
        md5 = tmp / "PORTAL_PLAYBOOKS_5.md"
        chl_store = ac.AuthChallengeStore(base_dir=tmp / "chl5")
        tg_texts: list[str] = []
        tg_photos: list[Path] = []

        def _planner_pause(**kw: Any) -> dict[str, Any]:
            obs = kw["obs"]
            uinst = kw.get("user_instructions") or []
            if obs.get("has_modal") and not uinst:
                return {
                    "action": "ask_user",
                    "modal_title": "送达地址确认书",
                    "question": "法院弹出《送达地址确认书》，是否点击「引入签章」并继续？",
                    "options": ["引入签章", "更新签章"],
                    "reason": "首次遇到送达地址确认书弹窗，原地请示委托人",
                }
            if obs.get("has_modal") and uinst:
                return {
                    "action": "click",
                    "target_id": 0,
                    "target_label": "引入签章",
                    "modal_title": "送达地址确认书",
                    "reason": f"按委托人现场指示：{uinst[-1]}",
                }
            return {
                "action": "click",
                "target_id": 1,
                "target_label": "提交",
                "is_final_submit": True,
                "reason": "继续最终提交",
            }

        bridge_reply_texts: list[str] = []
        bypass_checked: list[bool] = []

        def _simulate_user_telegram_reply() -> None:
            for _ in range(80):
                act = chl_store.get_active()
                if act and act.get("kind") == "user_choice":
                    user_msg = {"chat": {"id": 999}, "text": "点引入签章继续"}
                    bypass_checked.append(br.should_bypass_coalesce(user_msg, challenge_store=chl_store))
                    br.handle_message(
                        msg=user_msg,
                        allowed_chat_id="999",
                        state=br.load_state(tmp / "st5.json"),
                        workspace=tmp,
                        agy_bin="agy",
                        model="gemini-4-neon",
                        mode=None,
                        send_text_fn=lambda c, t: bridge_reply_texts.append(t),
                        exec_agy_fn=lambda c, cwd: (_ for _ in ()).throw(AssertionError("user_choice must not call agy")),
                        challenge_store=chl_store,
                    )
                    return
                time.sleep(0.05)

        t_user = threading.Thread(target=_simulate_user_telegram_reply, daemon=True)
        t_user.start()

        runner5 = war.WebAgentRunner(
            channel="court_online",
            artifact_dir=tmp / "art5",
            playbook_store_path=pb5,
            playbook_md_path=md5,
            challenge_store=chl_store,
            notify_photo_fn=lambda p, c: tg_photos.append(p),
            notify_text_fn=lambda m: tg_texts.append(m),
            planner_fn=_planner_pause,
        )
        res5 = runner5.run(
            page5,
            goal="现场暂停续跑并学习弹窗偏好",
            portal_url="https://zxfw.court.gov.cn/zxfw/#/case",
            allow_final_submit=True,
            approval_id="apr_court_5",
            ask_user_timeout=15.0,
        )
        t_user.join(timeout=5)

        page5b = _StatefulFakePage()
        modal_seen_by_l2: list[bool] = []

        def _planner_second_run(**kw: Any) -> dict[str, Any]:
            modal_seen_by_l2.append(bool(kw["obs"].get("has_modal")))
            return {"action": "click", "target_id": 1, "target_label": "提交", "is_final_submit": True, "reason": "提交"}

        runner5b = war.WebAgentRunner(
            channel="court_online",
            artifact_dir=tmp / "art5b",
            playbook_store_path=pb5,
            playbook_md_path=md5,
            planner_fn=_planner_second_run,
        )
        res5b = runner5b.run(
            page5b,
            goal="二次复跑验证L0零token自动处理已学弹窗",
            portal_url="https://zxfw.court.gov.cn/zxfw/#/case",
            allow_final_submit=True,
            approval_id="apr_court_5b",
        )
        check(
            "WA-5 现场挂起简短询问->Telegram自然语言回复原地续跑->沉淀L0偏好->二次复跑零token自动点引入签章",
            res5["ok"] is True
            and not tg_photos and tg_texts == ["这里需要你选一下：引入签章还是更新签章？"]
            and bypass_checked == [True]
            and not bridge_reply_texts
            and res5b["ok"] is True
            and modal_seen_by_l2 == [False]
            and any(m.get("tier") == "L0" and m.get("button_text") == "引入签章" for m in res5b["modals_handled"]),
            f"res5={res5['status']} modal_l2={modal_seen_by_l2} modals5b={res5b['modals_handled']}",
        )

        # WA-6: Never mislabel pre-submit stall as SUBMISSION_UNKNOWN; fail closed ONLY after actual submit ambiguity
        page6a = _StatefulFakePage()
        runner6a = war.WebAgentRunner(
            channel="court_online",
            artifact_dir=tmp / "art6a",
            playbook_store_path=tmp / "pb6.json",
            planner_fn=lambda **kw: None,  # Vision unavailable before any submit
        )
        res6a = runner6a.run(page6a, goal="未点提交即中断", allow_final_submit=True, approval_id="apr_6a", max_steps=2)

        page6b = _StatefulFakePage()
        page6b.stage = "ambiguous"
        runner6b = war.WebAgentRunner(
            channel="court_online",
            artifact_dir=tmp / "art6b",
            playbook_store_path=tmp / "pb6.json",
            planner_fn=lambda **kw: None,
            verify_fn=lambda: {"verdict": "unknown", "tier": "L2", "reason": "页面无明确回执"},
        )
        res6b = runner6b.run(
            page6b,
            goal="已点提交但回执模糊",
            allow_final_submit=True,
            approval_id="apr_6b",
            already_clicked_final_submit=True,
            max_steps=1,
        )
        check(
            "WA-6 未触及最终提交一律标NEEDS_USER_INPUT(绝不误锁)，真已提交且回执模糊严格fail-closed锁SUBMISSION_UNKNOWN",
            res6a["status"] == "NEEDS_USER_INPUT"
            and res6a["not_submitted"] is True
            and res6b["status"] == "SUBMISSION_UNKNOWN"
            and res6b["not_submitted"] is False,
            f"pre={res6a['status']} post={res6b['status']}",
        )

        page7 = _StatefulFakePage()
        rec_runner = war.WebAgentRunner(
            channel="court_online",
            artifact_dir=tmp / "art7",
            playbook_store_path=tmp / "pb7.json",
            planner_fn=lambda **kw: (
                {"action": "click", "target_id": 0, "target_label": "引入签章", "reason": "清遮挡弹窗"}
                if kw["obs"].get("has_modal")
                else {"action": "pre_submit_pause", "reason": "弹窗已清除"}
            ),
        )
        prefill_res = sm.execute_prefill_steps(
            page7,
            [{"action": "fill", "selector": "#contact_phone", "value": "13900001234"}],
            channel="court_online",
            ai_fallback_runner=rec_runner,
        )

        store7 = aps.ApprovalStore(store_dir=tmp / "apr7")
        adapter7 = WebPortalAdapter(channel_id="sz_medicare_unseen", approval_store=store7)
        prep7 = adapter7.prepare(
            {
                "target_organ": "示例市医疗保障局",
                "portal_url": "https://medicare.example.gov.cn/hspms/",
                "summary": "异地门诊零星报销",
                "agent_goal": "填报异地门诊零星报销并提交",
                "field_values": {"invoice_date": "2026-12-01"},
            }
        )
        aid7 = prep7["approval_id"]
        store7.approve(aid7, confirm_code=store7.get(aid7)["confirm_code"])
        commit_ok = adapter7.commit(
            aid7,
            agent_runner_fn=lambda **kw: {
                "ok": True,
                "status": "SUBMITTED",
                "confirmed": True,
                "receipt_no": "YB2026122199",
                "receipt_screenshot": str(shot1),
                "learned_playbook": True,
            },
        )
        prep7b = adapter7.prepare(
            {
                "target_organ": "示例市医疗保障局",
                "portal_url": "https://medicare.example.gov.cn/hspms/",
                "summary": "缺字段测试",
                "agent_goal": "提交报销",
            }
        )
        aid7b = prep7b["approval_id"]
        store7.approve(aid7b, confirm_code=store7.get(aid7b)["confirm_code"])
        commit_need = adapter7.commit(
            aid7b,
            agent_runner_fn=lambda **kw: {
                "ok": False,
                "status": "NEEDS_USER_INPUT",
                "not_submitted": True,
                "modal_text": "请补充开户行支行名称",
                "note": "表单校验未通过，确认尚未提交",
                "receipt_screenshot": str(shot1),
            },
        )
        check(
            "WA-7 静态预填卡弹窗自动切L2清障重试，WebPortalAdapter支持零代码agent_goal提交且准确区分SUBMITTED与NEEDS_USER_INPUT",
            prefill_res["ok"] is True
            and page7.filled.get("#contact_phone") == "13900001234"
            and bool(prefill_res.get("ai_recoveries"))
            and commit_ok["ok"] is True
            and commit_ok["status"] == "SUBMITTED"
            and commit_ok["receipt"]["receipt_no"] == "YB2026122199"
            and commit_need["status"] == "NEEDS_USER_INPUT"
            and store7.get(aid7b)["status"] == "NEEDS_USER_INPUT",
            f"rec={prefill_res.get('ai_recoveries')} ok={commit_ok['status']} need={commit_need['status']}",
        )

        # WA-8: advisor_ops web-agent strictly binds --approval-id to approved channel/URL/goal/fields
        import subprocess

        store8 = aps.ApprovalStore(store_dir=tmp / "apr8")
        rec8 = store8.create(
            channel="web_portal",
            target_label="示例政务站",
            summary="已批报销提交",
            payload={
                "portal_url": "https://approved.example.gov.cn/form",
                "agent_goal": "提交已审批表单",
                "field_values": {"title": "已批标题"},
            },
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        aid8 = rec8["approval_id"]
        store8.approve(aid8, confirm_code=store8.get(aid8)["confirm_code"])
        env8 = {**os.environ, "APPROVAL_STORE_DIR": str(store8.store_dir)}
        proc_bad_url = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "advisor_ops.py"),
                "web-agent",
                "--channel",
                "web_portal",
                "--url",
                "https://different.example.gov.cn/other",
                "--goal",
                "提交已审批表单",
                "--approval-id",
                aid8,
            ],
            capture_output=True,
            text=True,
            env=env8,
            timeout=15,
        )
        check(
            "WA-8 advisor_ops web-agent强绑定--approval-id审批单目标URL与载荷，拒绝错配篡改且不消费审批单",
            proc_bad_url.returncode != 0
            and "硬审批闸门拦截" in (proc_bad_url.stdout + proc_bad_url.stderr)
            and store8.get(aid8)["status"] == "APPROVED",
            f"rc={proc_bad_url.returncode} st={store8.get(aid8)['status']}",
        )

        # WA-9: Evening petition dispatch self-verifies SUBMISSION_UNKNOWN against live petition list
        import datetime as dt
        import autonomy_policy as ap_mod
        import petition_queue as pq_mod

        pq9_file = tmp / "pq9.json"
        pq9_store = aps.ApprovalStore(tmp / "pq9_apr")
        pq9_policy = ap_mod.load_policy(ROOT / "config" / "autonomy.example.json")
        pq9_policy["enabled"] = True
        pq9_policy["max_per_day"] = 8
        pq9_policy["trial_until"] = "2027-12-31"
        pq9_policy["actions"] = list(ap_mod.ALL_ALLOWED_B_ACTIONS)
        pq9_alerts: list[str] = []
        pq_mod.enqueue_petition(
            region="guangdong",
            target_organ="示例市政务服务和数据管理局",
            summary="反映示例市12345工单未核查口径矛盾",
            payload={
                "target_organ": "示例市政务服务和数据管理局",
                "summary": "反映示例市12345工单未核查口径矛盾",
                "body": "请求核查回复口径矛盾。",
            },
            queue_path=pq9_file,
        )

        class _SelfVerifyPetitionAdapter:
            def prepare(self, payload: dict[str, Any]) -> dict[str, Any]:
                rec = pq9_store.create(
                    channel="petition",
                    target_label="网上信访 → 示例市政务服务和数据管理局",
                    summary=str(payload.get("summary") or "x"),
                    payload=payload,
                    gate_report={"passed": True, "errors": []},
                )
                return {"ok": True, "approval_id": rec["approval_id"], "status": "PENDING"}

            def commit(self, approval_id: str) -> dict[str, Any]:
                pq9_store.mark_unknown(approval_id, "post response timeout")
                return {"ok": False, "status": "SUBMISSION_UNKNOWN", "detail": "待核实"}

            def fetch_live_cases(self, *, within_days: int = 2) -> dict[str, Any]:
                if not pq9_store.list_records(status="SUBMISSION_UNKNOWN"):
                    return {"ok": True, "list_verified": True, "cases": []}
                return {"ok": True, "list_verified": True, "cases": [
                        {
                            "summary": "反映示例市12345工单未核查口径矛盾",
                            "target_organ": "示例市政务服务和数据管理局",
                            "created_at": "2026-12-21 21:32:00",
                            "query_code": "GD202612219988",
                        }
                    ],
                }

        d9 = pq_mod._dispatch_prepared(
            store=pq9_store,
            policy=pq9_policy,
            queue_path=pq9_file,
            notify_state_path=tmp / "pq9_notify.json",
            adapter_factory=lambda _r: _SelfVerifyPetitionAdapter(),
            notify_fn=lambda m: pq9_alerts.append(m) or True,
            now=dt.datetime(2026, 12, 21, 21, 32, tzinfo=ap_mod.LEGAL_TZ),
        )
        q9_after = pq_mod.list_queue(queue_path=pq9_file)
        check(
            "WA-9 晚间信访遇SUBMISSION_UNKNOWN自动核查我的信访并自愈入账DISPATCHED，零打扰告警",
            d9["ok"] is True
            and d9.get("reconciled_from_list") is True
            and d9.get("receipt_no") == "GD202612219988"
            and len(pq9_alerts) == 0
            and q9_after[0]["status"] == "DISPATCHED"
            and pq9_store.get(d9["approval_id"])["status"] == "SUBMITTED",
            f"d9_ok={d9['ok']} rcpt={d9.get('receipt_no')} alerts={len(pq9_alerts)}",
        )

        check_viewport_and_opaque_click(tmp, gate_pre, check)

        # WA-11: Distilled playbook preserves non-PII select values & click_xy while redacting PII, and replay_distilled defaults True
        pb11_store = tmp / "pb11.json"
        pb11_md = tmp / "PB11.md"
        pp.record_successful_trajectory(
            "court_online",
            goal="提交送达地址确认书",
            portal_url="https://zxfw.court.gov.cn/case",
            steps=[
                {"action": "select", "selector": "#docType", "target_label": "文书类型", "value": "送达地址确认书"},
                {"action": "select", "selector": "#phone", "target_label": "手机号", "value": "13800138000"},
                {"action": "click", "target_label": "引入签章", "click_xy": [0.75, 0.25]},
            ],
            store_path=pb11_store,
            md_path=pb11_md,
        )
        dist11 = pp.get_distilled_playbook("court_online", store_path=pb11_store).get("distilled_steps") or []
        import inspect

        replay_default = inspect.signature(war.WebAgentRunner.run).parameters["replay_distilled"].default
        check(
            "WA-11 轨迹蒸馏保留安全下拉常量与click_xy坐标、拦截手机号PII，且recovery/post-submit默认不盲目重放起始步",
            len(dist11) == 3
            and dist11[0].get("value") == "送达地址确认书"
            and "value" not in dist11[1]
            and dist11[2].get("click_xy") == [0.75, 0.25]
            and replay_default is False,
            f"dist={dist11} replay_default={replay_default}",
        )

        # WA-12: ai_inbox_triage routes through unified AI Gateway (ai_service_client) even without direct GEMINI_API_KEY
        import ai_inbox_triage as ait
        import json as _json

        gw_triage_urls: list[str] = []

        class _FakeGwResp:
            def __init__(self, payload_obj: dict[str, Any]) -> None:
                self._raw = _json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")

            def read(self, n: int = -1) -> bytes:
                return self._raw if n < 0 else self._raw[:n]

            def __enter__(self) -> "_FakeGwResp":
                return self

            def __exit__(self, *args: Any) -> bool:
                return False

        def _fake_gw_opener(req: Any, timeout: int = 25) -> _FakeGwResp:
            url = str(req.full_url)
            gw_triage_urls.append(url)
            if url.endswith("/v1/quota"):
                return _FakeGwResp({"monthly_budget_remaining_usd": 4.5, "daily_requests_remaining": 200, "sufficient": True})
            return _FakeGwResp(
                {
                    "choices": [
                        {
                            "message": {
                                "content": _json.dumps(
                                    {
                                        "items": [
                                            {
                                                "idx": 0,
                                                "category": "official_reply",
                                                "requires_action": True,
                                                "summary": "街道办正式书面答复",
                                                "deadline_hint": "15日内复议",
                                            }
                                        ]
                                    },
                                    ensure_ascii=False,
                                )
                            }
                        }
                    ]
                }
            )

        triage_res = ait.triage_inbox_messages(
            [{"from": "office@example.gov.cn", "subject": "关于投诉事项的答复", "date": "2026-12-22", "snippet": "已受理"}],
            env={"AI_GATEWAY_URL": "https://gw.example.invalid", "AI_GATEWAY_TOKEN": "tok-test"},
            opener=_fake_gw_opener,
        )
        check(
            "WA-12 ai_inbox_triage在无直连GEMINI_API_KEY时走统一AI Gateway完成收件箱语义分诊",
            triage_res.get("used_ai") is True
            and len(triage_res.get("replies") or []) == 1
            and any("gw.example.invalid" in u for u in gw_triage_urls),
            f"res={triage_res} urls={gw_triage_urls}",
        )

        # WA-13: SubmissionAttempt exposes sanitized network_summary and web_agent_runner surfaces it on SUBMISSION_UNKNOWN
        import web_agent_submission as was_mod

        att_win = type("Win", (), {"other_pages": set()})()
        att_resps = [
            {
                "url": "https://portal.example.gov.cn/api/submit?token=secret",
                "method": "POST",
                "http_status": 504,
                "body": '{"msg":"gateway timeout"}',
                "captured_at": 1005.0,
            }
        ]
        att13 = was_mod.SubmissionAttempt(
            page=None,
            window=att_win,
            attempted=True,
            watch=False,
            responses=att_resps,
            before="before",
            offset=0,
            clicked_at=1000.0,
            receipt_keywords=war.DEFAULT_RECEIPT_KEYWORDS,
            error_keywords=war.DEFAULT_ERROR_KEYWORDS,
        )
        ns13 = att13.network_summary()
        war_src13 = (ROOT / "scripts/web_agent_runner.py").read_text(encoding="utf-8")
        ops_src13 = (ROOT / "scripts/advisor_ops.py").read_text(encoding="utf-8")
        check(
            "WA-13 SubmissionAttempt输出脱敏后台接口实况并接入web_agent_runner且prefill-submit失败提示去重",
            "HTTP 504" in ns13
            and "secret" not in ns13
            and "submit_network_summary" in war_src13
            and "attempt.network_summary()" in war_src13
            and "diag_msg" in ops_src13,
            f"ns={ns13}",
        )

        # WA-14: Multi-tab popup auto-switch + dynamic FileChooser upload on custom non-input tiles
        import form_review as fr_mod

        class _FakeTabCtx:
            def __init__(self) -> None:
                self.pages: list[Any] = []

        class _FakePopupPage:
            def __init__(self, url: str, ctx: _FakeTabCtx) -> None:
                self.url = url
                self.context = ctx
                self.closed = False
                self.body_str = ""

            def is_closed(self) -> bool:
                return self.closed

            def wait_for_load_state(self, *_a: Any, **_kw: Any) -> None:
                return None

            def wait_for_timeout(self, _ms: int) -> None:
                return None

            def inner_text(self, _sel: str) -> str:
                return self.body_str

            def expect_file_chooser(self, **_kw: Any):
                page_ref = self

                class _Chooser:
                    def set_files(self, files: list[str]) -> None:
                        page_ref.body_str = "已上传：" + " ".join(Path(f).name for f in files)

                class _CM:
                    def __init__(self) -> None:
                        self.value = _Chooser()

                    def __enter__(self):
                        return self

                    def __exit__(self, *_e: Any) -> bool:
                        return False

                return _CM()

        tab_ctx = _FakeTabCtx()
        tab1 = _FakePopupPage("https://zxfw.court.gov.cn/zxfw/#/pick", tab_ctx)
        tab_ctx.pages.append(tab1)
        init_set = set(tab_ctx.pages)
        assert war._sync_foreground_page(tab1, init_set) is tab1
        tab2 = _FakePopupPage("https://zxfw.court.gov.cn/zxfw/index.html#/wsla", tab_ctx)
        tab_ctx.pages.append(tab2)
        switched = war._sync_foreground_page(tab1, init_set)
        tab2.closed = True
        fell_back = war._sync_foreground_page(switched, init_set)

        class _FakeCustomTile:
            def evaluate(self, _js: str, *_a: Any) -> bool:
                return False

            def locator(self, _sel: str):
                return type("EmptyLoc", (), {"count": lambda self: 0})()

            def click(self, **_kw: Any) -> None:
                return None

        up_ok14, up_msg14 = fr_mod.upload(tab1, _FakeCustomTile(), [str(tmp / "行政上诉状.pdf")])
        check(
            "WA-14 Muse多标签页新窗口自动切换与无input[type=file]动态文件选择器上传闭环",
            switched is tab2
            and fell_back is tab1
            and up_ok14 is True
            and "行政上诉状.pdf" in tab1.body_str,
            f"switched={switched} fell_back={fell_back} up=({up_ok14},{up_msg14})",
        )

        # WA-15: CourtOnline wizard step-bar submit-success false-baseline immunity & RMFY100000 JSON receipt
        import submission_evidence as se_mod

        wizard_before = "选择受理法院 | 阅读须知 | 上传诉讼材料 | 完善案件信息 | 预览和提交 | 提交成功"
        wizard_after = wizard_before + "\n您的立案申请已提交，请耐心等待法院审核！"
        ev15, _ = se_mod.submission_text_evidence(wizard_after, wizard_before, war.DEFAULT_RECEIPT_KEYWORDS)
        rmfy_verdict = se_mod.classify_submit_response(
            [
                {
                    "url": "https://zxfw.court.gov.cn/yzw/yzw-zxfw-lafw/api/v3/layy/submitLayy",
                    "method": "POST",
                    "http_status": 200,
                    "body": '{"code":200,"message":"操作成功","errorCode":"RMFY100000"}',
                }
            ],
            war.DEFAULT_RECEIPT_KEYWORDS,
            wizard_before,
        )
        check(
            "WA-15 法院向导步骤条预置『提交成功』不遮蔽真实提交后『等待法院审核』且识别RMFY100000成功接口",
            bool(ev15) and rmfy_verdict.get("status") == "1",
            f"ev15={ev15} rmfy={rmfy_verdict}",
        )

        # WA-16: allow_sign_only permits read/sign strictly in controlled delivery signing while blocking pay/delete/withdraw
        assert aph._blocked_by_risk_policy("确认签收", allow_high_risk=False, allow_sign_only=False) is True
        assert aph._blocked_by_risk_policy("确认签收", allow_high_risk=False, allow_sign_only=True) is False
        assert aph._blocked_by_risk_policy("立即支付诉讼费", allow_high_risk=False, allow_sign_only=True) is True
        assert aph._blocked_by_risk_policy("撤回起诉", allow_high_risk=False, allow_sign_only=True) is True
        assert aph._blocked_by_risk_policy("删除案件", allow_high_risk=False, allow_sign_only=True) is True
        check("WA-16 受控签收自愈定位仅放行签收查阅并继续硬拦截缴费/撤诉/删除", True)

        # WA-17: CourtOnline & GdYsqgk auto-bind Muse agent_goal + post-commit closes deadlines, next_actions, and followups
        import approval_store as aps_mod
        import case_state as cs_mod
        import channel_adapters as ca_mod
        import followup_store as fs_mod
        import advisor_ops as aops_mod

        st_dir17 = tmp / "cs17"
        ap_dir17 = tmp / "ap17"
        fu_path17 = tmp / "fu17.json"
        doc17 = tmp / "行政上诉状.pdf"
        import pymupdf as _fitz17

        _d17 = _fitz17.open()
        _p17 = _d17.new_page()
        _p17.insert_text((72, 72), "行政上诉状\n上诉人：张三\n上诉请求：撤销原审裁定。\n此致\n示例铁路运输中级法院", fontname="china-s", fontsize=12)
        _d17.save(str(doc17))
        _d17.close()

        ap_store17 = aps_mod.ApprovalStore(ap_dir17)
        court_ad17 = ca_mod.CourtOnlineAdapter(approval_store=ap_store17)
        ysq_ad17 = ca_mod.GdYsqgkAdapter(approval_store=ap_store17)
        old_cases_env = os.environ.get("LEGAL_CASES_DIR")
        old_cs_env = os.environ.get("LEGAL_CASE_STATE_DIR")
        old_fu_env = os.environ.get("FOLLOWUPS_FILE")
        os.environ["LEGAL_CASES_DIR"] = str(tmp)
        os.environ["LEGAL_CASE_STATE_DIR"] = str(st_dir17)
        os.environ["FOLLOWUPS_FILE"] = str(fu_path17)
        try:
            prep_c17 = court_ad17.prepare(
                {
                    "court_name": "示例铁路运输中级法院",
                    "first_instance_case_no": "（2026）示0000行初9号",
                    "summary": "就（2026）示0000行初9号行政裁定书提起行政二审上诉",
                    "docs": [str(doc17)],
                }
            )
            rec_c17 = ap_store17.get(prep_c17["approval_id"])
            prep_y17 = ysq_ad17.prepare(
                {
                    "target_organ": "示例省司法厅",
                    "summary": "申请公开行政规范性文件备案审查目录",
                    "docs": [str(doc17)],
                }
            )
            rec_y17 = ap_store17.get(prep_y17["approval_id"])

            cstore17 = cs_mod.CaseStateStore(st_dir17)
            cstore17.create(
                case_id="court-appeal-17",
                title="示例法院（2026）示0000行初9号",
                track="judicial",
                case_refs={"case_no": "（2026）示0000行初9号"},
            )
            cstore17.add_deadline("court-appeal-17", name="裁定上诉期", date="2027-01-11", source="court_online")
            cstore17.set_next_action("court-appeal-17", action="就行政裁定书在 2027-01-11 前决定并起草上诉文书 [送达闭环:0001]", owner="owner", due="2027-01-11")
            with fs_mod.transaction() as fud17:
                r17 = fs_mod.add(fud17, kind="work", goal="起草上诉状 [送达闭环:0001]", next="等待确认", at=1800000000, case_id="court-appeal-17", source="bot", now=1798600000)
                fs_mod.change(fud17, "wait", r17["number"], 1798600000, question="是否上诉？", told=True)

            aops_mod._record_completion_and_close_deadlines(
                ap_store17,
                prep_c17["approval_id"],
                {"ok": True, "receipt": {"receipt_no": "LA20261230001"}},
            )
            after_c17 = cstore17.get("court-appeal-17")
            after_fu17 = fs_mod.read()
        finally:
            if old_cases_env is None:
                os.environ.pop("LEGAL_CASES_DIR", None)
            else:
                os.environ["LEGAL_CASES_DIR"] = old_cases_env
            if old_cs_env is None:
                os.environ.pop("LEGAL_CASE_STATE_DIR", None)
            else:
                os.environ["LEGAL_CASE_STATE_DIR"] = old_cs_env
            if old_fu_env is None:
                os.environ.pop("FOLLOWUPS_FILE", None)
            else:
                os.environ["FOLLOWUPS_FILE"] = old_fu_env

        from adapters.gd_ysqgk_config import build_ysqgk_web_agent_inputs
        y17_goal = ysq_ad17._default_ysqgk_agent_goal("示例省司法厅", "申请公开行政规范性文件备案审查目录")
        y17_f, y17_u = build_ysqgk_web_agent_inputs(rec_y17["payload"], "示例省司法厅", "申请公开行政规范性文件备案审查目录", {})
        check(
            "WA-17 CourtOnline自动绑定Muse与依申请公开保持纯净业务字段并按需合成回退goal，且commit成功后核销期限与待办",
            "我的立案" in str(rec_c17["payload"].get("agent_goal") or "") and bool(rec_c17["payload"].get("upload_map"))
            and not any(k in rec_y17["payload"] for k in ("agent_goal", "upload_map", "field_values"))
            and "示例省司法厅" in y17_goal and bool(y17_f) and bool(y17_u)
            and after_c17["deadlines"][0]["status"] == "done" and after_c17["next_actions"][0]["status"] == "done" and after_fu17["items"][0]["status"] == "done",
            f"c17={rec_c17['payload']} y17={rec_y17['payload']} after_c17={after_c17} fu17={after_fu17}",
        )

        # WA-18: Portal category-hyphenated filenames and multi-step draft upload verification across wizard pages
        import form_review as fr_mod
        from form_job import Job as _FormJob

        cjk_pref_ok = fr_mod.file_status(
            {"text": "诉讼材料：上诉状-行政上诉状.pdf 当事人身份证明-上诉人身份证明材料.pdf"},
            ["行政上诉状.pdf", "上诉人身份证明材料.pdf"],
        )
        ascii_slug_reject = fr_mod.file_status({"text": "my-doc.pdf"}, ["doc.pdf"])

        class _WizardDraftPage:
            def __init__(self, body_str: str):
                self._body = body_str

            def inner_text(self, sel: str = "body") -> str:
                return self._body

            def evaluate(self, script: str, arg=None):
                return ""

            def wait_for_timeout(self, ms: int) -> None:
                return None

        class _DummyRunner18:
            pass

        step3_long_body = ("原审案件与当事人摘要\n" * 160) + "\n已上传：上诉状-行政上诉状.pdf\n"
        wiz_page = _WizardDraftPage(step3_long_body)
        pol18 = war.ActionPolicyGate(allow_final_submit=True, approval_id="apr_18")
        job18 = _FormJob(_DummyRunner18(), wiz_page, "https://zxfw.court.gov.cn", pol18, {}, {"main_pleading": [str(doc17)]})
        job18.view = lambda: {"elements": [], "body_text": step3_long_body[:1200], "modal_text": "", "url": "https://zxfw.court.gov.cn"}
        fr_mod.first_seen(job18)
        # Advance to Step 5 preview page where attachment list is collapsed
        wiz_page._body = "预览和提交\n立案法院：示例铁路运输中级法院\n上诉人：张三"
        job18.history.append(([], {"text": "下一步"}))
        ready_after_step3 = fr_mod.ready(job18, [])

        # Missing upload that was never seen on Step 3 or Step 5 must still block ready()
        wiz_missing_page = _WizardDraftPage("预览和提交\n未上传任何诉讼材料")
        job18_missing = _FormJob(_DummyRunner18(), wiz_missing_page, "https://zxfw.court.gov.cn", pol18, {}, {"main_pleading": [str(doc17)]})
        job18_missing.view = lambda: {"elements": [], "body_text": wiz_missing_page._body, "modal_text": "", "url": "https://zxfw.court.gov.cn"}
        fr_mod.first_seen(job18_missing)
        blocked_when_missing = not fr_mod.ready(job18_missing, [])

        check(
            "WA-18 识别『目录名-文件名.pdf』且跨向导页记住草稿已上传附件，同时继续拦截真实漏传附件",
            cjk_pref_ok == ("", "")
            and ascii_slug_reject == ("doc.pdf", "")
            and ready_after_step3 is True
            and blocked_when_missing is True,
            f"cjk={cjk_pref_ok} slug={ascii_slug_reject} ready={ready_after_step3} blocked={blocked_when_missing}",
        )

        # WA-19: XHR packet observer, Gateway 429->cheap_text fallback, Shenzhen SSO static banner, court tribunal guard & brokered card dedup
        import io
        import json
        import urllib.error
        from unittest.mock import patch
        import advisor_ops as aops
        import ai_service_client as asc
        import approval_cards as acards
        import broker_policy
        import channel_adapters as ca_mod
        import portal_packet_observer as ppo
        import telegram_agy_bridge as tg_bridge

        obs19 = ppo.PortalPacketObserver()
        obs19.ingest_json_packet(
            url="https://zxfw.court.gov.cn/yzw/yzw-zxfw-ajfw/api/v1/isMakeSddzqrs",
            method="POST",
            status=200,
            data={"code": "RMFY109905", "msg": "您在该案件未发送送达地址确认书，请立即制作并发送！", "data": 0, "token": "secret_tok"},
        )
        obs19.ingest_json_packet(
            url="https://zhxf.sz.gov.cn/dc/mh/service/petition/myList",
            method="GET",
            status=200,
            data={
                "code": "000000",
                "data": {
                    "rows": [
                        {
                            "petitionNo": "DEMO20260101001",
                            "recordId": "rec_demo_1",
                            "handleOrgName": "示例市医保分局",
                            "statusName": "已办结",
                            "createTime": "2026-10-10",
                            "title": "关于医保待遇核定事项",
                            "replyContent": "经核查，现就您反映的事项书面答复如下……",
                            "sjhm": "13800138000",
                        }
                    ]
                },
            },
        )
        hints19 = obs19.recent_planner_hints()
        err19 = obs19.latest_error_or_prompt()
        rows19 = obs19.extract_petition_rows()
        snips19 = obs19.reply_snippets()
        obs19_many = ppo.PortalPacketObserver()
        obs19_many.ingest_json_packet(
            url="https://zhxf.sz.gov.cn/dc/mh/service/petition/myList",
            method="GET",
            status=200,
            data={
                "code": "000000",
                "data": {
                    "total": 65,
                    "rows": [
                        {"petitionNo": f"DEMO20260101{i:03d}", "handleOrgName": "示例市医保分局", "title": f"事项{i}"}
                        for i in range(50)
                    ],
                },
            },
        )
        rows19_50 = obs19_many.extract_petition_rows(limit=50)
        has_more19 = obs19_many.has_more_petition_rows(len(rows19_50))

        # Gateway 429 on vision -> automatic fallback to cheap_text
        gw_models: list[str] = []

        class _FakeResp19:
            def __init__(self, payload: dict[str, Any]):
                self._raw = json.dumps(payload).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_opener19(req, timeout=30):
            if str(req.full_url).endswith("/v1/quota"):
                return _FakeResp19({"monthly_budget_remaining_usd": 4.5, "daily_requests_remaining": 200, "sufficient": True})
            body = json.loads(req.data.decode("utf-8"))
            gw_models.append(body.get("model", ""))
            if body.get("model") == "vision":
                raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b"rate limit"))
            return _FakeResp19({"choices": [{"message": {"content": '{"action":"pre_submit_pause","reason":"ok"}'}}]})

        gw_res19 = asc._call_gateway_chat_json(
            "测试目标",
            {"type": "object", "additionalProperties": True},
            image_path=shot1,
            env={"AI_GATEWAY_URL": "https://gw.example.test", "AI_GATEWAY_TOKEN": "tok_test"},
            opener=_fake_opener19,
        )

        # Court matter-application goal + tribunal addressing rejection + nav dump filtering
        c_adapter19 = ca_mod.CourtOnlineAdapter(approval_store=aps.ApprovalStore(tmp / "apr19"))
        matter_goal19 = c_adapter19._default_court_agent_goal(
            {"case_no": "（2026）示0006民初00001号"},
            "示例市第一区人民法院",
            "提交免交诉讼费用申请书及调查取证申请书",
        )
        tribunal_rejected19 = False
        try:
            c_adapter19.prepare(
                {
                    "court_name": "示例市第一区人民法院",
                    "case_no": "（2026）示0006民初00001号",
                    "summary": "申请免交诉讼费",
                    "field_values": {"matter_description": "恳请示例人民法庭依法审查并准予免交诉讼费"},
                }
            )
        except ca_mod.AdapterError as exc19:
            tribunal_rejected19 = "人民法庭" in str(exc19)

        diag19 = pp.diagnose_commit_failure(
            "court_online",
            {
                "status": "NEEDS_USER_INPUT",
                "detail": "服务指引还没填完。",
                "receipt": {
                    "modal_text": "广东省 当事人 适老服务 用户须知 服务指引 我要调解 我要执行 公开服务 中国裁判文书网",
                    "api_message": "您在该案件未发送送达地址确认书，请立即制作并发送！",
                    "not_submitted": True,
                },
            },
        )

        # Plain-text approval card formatting + brokered mid-turn card deferral + superseded code notice
        store19 = aps.ApprovalStore(tmp / "apr19_cards")
        rec19_old = store19.create(
            channel="court_online",
            target_label="人民法院在线服务 → 示例市第一区人民法院",
            summary="（2026）示0006民初00001号提交《免交诉讼费用申请书》",
            payload={
                "court_name": "示例市第一区人民法院",
                "field_values": {
                    "applicant": "当事人甲",
                    "matter_title": "免交诉讼费用申请",
                    "matter_description": "恳请贵院依法准予免交本案诉讼费用",
                    "search_keyword": "00001",
                },
            },
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        old_code19 = aps.confirmation_code(rec19_old)
        with patch.dict(os.environ, {"ADVISOR_BROKERED": "1", "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1"}), patch(
            "tg_client.tg_send_text"
        ) as mock_tg19:
            aops._prepare_output(store19, rec19_old, notify=True)
            mid_turn_sent19 = mock_tg19.call_count
        store19.cancel(rec19_old["approval_id"], reason="重试预填")
        rec19_new = store19.create(
            channel="court_online",
            target_label="人民法院在线服务 → 示例市第一区人民法院",
            summary="（2026）示0006民初00001号提交《免交诉讼费用申请书》",
            payload=rec19_old["payload"],
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        new_code19 = aps.confirmation_code(rec19_new)
        card_txt19 = acards.format_telegram_card(rec19_new)
        stale_replies19: list[str] = []
        tg_bridge.handle_message_batch(
            [{"chat": {"id": "1"}, "text": old_code19}],
            allowed_chat_id="1",
            state={},
            workspace=tmp,
            agy_bin="agy",
            model=None,
            mode=None,
            send_text_fn=lambda _c, t: stale_replies19.append(t),
            approval_store=store19,
        )
        bg_op19 = broker_policy.operation("advisor_ops", ["login", "--channel", "petition", "--region", "shenzhen", "--background"])

        check(
            "WA-19 XHR抓包脱敏摘要、Vision 429自动回退cheap_text、派出法庭校验、防中途旧卡漏发与旧确认码清晰提示",
            "未发送送达地址确认书" in err19
            and "secret_tok" not in "\n".join(snips19)
            and len(rows19) == 1
            and len(rows19_50) == 50
            and has_more19 is True
            and rows19[0]["target_organ"] == "示例市医保分局"
            and len(hints19) == 2
            and gw_res19 == {"action": "pre_submit_pause", "reason": "ok"}
            and gw_models == ["vision", "vision", "vision", "cheap_text"]
            and "我的案件" in matter_goal19
            and "事项申请" in matter_goal19
            and tribunal_rejected19
            and diag19["site_prompt"] == "您在该案件未发送送达地址确认书，请立即制作并发送！"
            and diag19["should_learn"] is False
            and mid_turn_sent19 == 0
            and "**" not in card_txt19
            and "补充项" not in card_txt19
            and "• 申请人：当事人甲" in card_txt19
            and "• 申请事项：免交诉讼费用申请" in card_txt19
            and "search_keyword" not in card_txt19
            and len(stale_replies19) == 1
            and old_code19 in stale_replies19[0]
            and new_code19 in stale_replies19[0]
            and bg_op19.timeout() == 330,
            f"err19={err19} gw={gw_models} goal={matter_goal19} trib={tribunal_rejected19} diag={diag19} card={card_txt19} stale={stale_replies19}",
        )

        # WA-20: quota_exhausted fast-path (no 3x retry, ocr_captcha skips text-only cheap_text), Shenzhen SSO attempt budget, uni-app form controls
        import channel_login as clogin_mod
        import form_controls as fctrl_mod

        gw_quota_models: list[str] = []
        gw_ocr_models: list[str] = []

        def _fake_quota_opener(target_list: list[str]):
            def _op(req, timeout=30):
                if str(req.full_url).endswith("/v1/quota"):
                    return _FakeResp19({"monthly_budget_remaining_usd": 4.5, "daily_requests_remaining": 200, "sufficient": True})
                body = json.loads(req.data.decode("utf-8"))
                target_list.append(body.get("model", ""))
                if body.get("model") == "vision":
                    raise urllib.error.HTTPError(
                        req.full_url,
                        429,
                        "Too Many Requests",
                        {},
                        io.BytesIO(b'{"error":{"type":"quota_exhausted","scope":"monthly_cost"}}'),
                    )
                return _FakeResp19({"choices": [{"message": {"content": '{"action":"click","reason":"fast"}'}}]})

            return _op

        gw_fast20 = asc._call_gateway_chat_json(
            "规划下一步",
            {"type": "object", "additionalProperties": True},
            image_path=shot1,
            env={"AI_GATEWAY_URL": "https://gw.example.test", "AI_GATEWAY_TOKEN": "tok_test"},
            opener=_fake_quota_opener(gw_quota_models),
        )
        gw_ocr20 = asc._call_gateway_chat_json(
            "识别算式验证码",
            {"type": "object", "additionalProperties": True},
            image_path=shot1,
            scenario="ocr_captcha",
            env={"AI_GATEWAY_URL": "https://gw.example.test", "AI_GATEWAY_TOKEN": "tok_test"},
            opener=_fake_quota_opener(gw_ocr_models),
        )
        sz_attempts20 = clogin_mod.attempts("petition_shenzhen", False).limit
        fc_src20 = (ROOT / "scripts/form_controls.py").read_text(encoding="utf-8")
        ql_src20 = (ROOT / "scripts/quick_login.py").read_text(encoding="utf-8")
        import approval_cards as acards_mod
        import channel_adapters as ca_mod

        yj_goal20 = ca_mod.CourtOnlineAdapter._default_court_agent_goal(
            {"case_no": "（2025）示0003民初00001号"},
            "示例市第二区人民法院",
            "申请在线阅卷调取（2025）示0003民初00001号全案卷宗",
        )
        ap_goal20 = ca_mod.CourtOnlineAdapter._default_court_agent_goal(
            {"first_instance_case_no": "（2026）示0001行初00002号", "filing_type": "行政二审"},
            "示例铁路运输中级法院",
            "就（2026）示0001行初00002号向示例铁路运输中级法院提起行政上诉",
        )

        check(
            "WA-20 quota_exhausted单次快速降级、ocr_captcha禁用纯文本幻觉回退、在线阅卷/多上诉草稿防串与字段中文标签映射",
            gw_fast20 == {"action": "click", "reason": "fast"}
            and gw_quota_models == ["vision", "cheap_text"]
            and gw_ocr20 is None
            and gw_ocr_models == ["vision"]
            and sz_attempts20 == 2
            and ".fd-btn-add" in fc_src20
            and ".fd-sccl-item" in fc_src20
            and "[class*=placeholder i]" in fc_src20
            and "[class*=menu i]" in fc_src20
            and "find_nearby_captcha_image" in ql_src20
            and "在线阅卷" in yj_goal20
            and "搜索关键词" in yj_goal20
            and "不同被上诉人" in ap_goal20
            and acards_mod._clean_field_label("application_type") == "申请类型"
            and acards_mod._clean_field_label("request_item") == "申请类别"
            and acards_mod._clean_field_label("inspect_content") == "需查阅内容",
            f"fast={gw_fast20} q_models={gw_quota_models} yj={yj_goal20} ap={ap_goal20}",
        )

        # WA-21: Sandboxed local agy planner fallback when AI Gateway hits 429 quota_exhausted and GEMINI_API_KEY is unset
        from unittest import mock as _umock21

        def _all_quota_exhausted_opener(req, timeout=30):
            raise urllib.error.HTTPError(
                req.full_url,
                429,
                "Too Many Requests",
                {},
                io.BytesIO(b'{"error":{"type":"quota_exhausted","scope":"monthly_cost"}}'),
            )

        agy_calls21: list[tuple[list[str], int]] = []

        def _fake_launcher_run21(cmd, cwd, timeout, *, reminder=False, background=False):
            agy_calls21.append((list(cmd), int(timeout)))
            return 0, json.dumps({"response": '{"action":"click","mark":3,"reason":"fallback_ok"}'}), ""

        auto_isolated21 = aph._call_gemini_json(
            "规划下一步",
            screenshot_path=shot1,
            env={"AI_GATEWAY_URL": "https://gw.example.test", "AI_GATEWAY_TOKEN": "tok_test"},
            opener=_all_quota_exhausted_opener,
        )
        with _umock21.patch("agent_launcher.run", side_effect=_fake_launcher_run21):
            forced_env21 = {
                "AI_GATEWAY_URL": "https://gw.example.test",
                "AI_GATEWAY_TOKEN": "tok_test",
                "AI_AGY_FALLBACK": "force",
                "AGY_BIN": "/usr/local/bin/agy",
                "ADVISOR_WORKSPACE": str(tmp),
            }
            ocr_blocked21 = asc.call_unified_json(
                "识别验证码",
                {"type": "object", "additionalProperties": True},
                image_path=shot1,
                scenario="ocr_captcha",
                env=forced_env21,
                opener=_all_quota_exhausted_opener,
            )
            nested_blocked21 = asc.call_agy_cli_json(
                "规划下一步",
                env={**forced_env21, "ADVISOR_BROKER_SOCKET": "/run/legal-broker/s"},
                opener=_all_quota_exhausted_opener,
            )
            fallback_ok21 = aph._call_gemini_json(
                "规划下一步",
                screenshot_path=shot1,
                env=forced_env21,
                opener=_all_quota_exhausted_opener,
            )

        cmd21 = agy_calls21[0][0] if agy_calls21 else []
        settings_idx21 = cmd21.index("--settings") + 1 if "--settings" in cmd21 else -1
        settings_obj21 = json.loads(cmd21[settings_idx21]) if 0 < settings_idx21 < len(cmd21) else {}
        deny_list21 = ((settings_obj21.get("permissions") or {}).get("deny") or [])
        staged_leftovers21 = list((tmp / "outbound" / "ops" / "_planner").glob("som_*")) if (tmp / "outbound" / "ops" / "_planner").exists() else []
        check(
            "WA-21 Gateway月度配额耗尽且无GEMINI_API_KEY时回退只读沙箱agy规划器，硬禁ocr_captcha与命令写入且自动清理截图",
            auto_isolated21 is None
            and ocr_blocked21 is None
            and nested_blocked21 is None
            and len(agy_calls21) == 1
            and fallback_ok21 == {"action": "click", "mark": 3, "reason": "fallback_ok"}
            and "command(*)" in deny_list21
            and "write_file(*)" in deny_list21
            and "edit_file(*)" in deny_list21
            and "mcp(*)" in deny_list21
            and not staged_leftovers21,
            f"auto={auto_isolated21} ocr={ocr_blocked21} calls={len(agy_calls21)} fb={fallback_ok21} deny={deny_list21} left={staged_leftovers21}",
        )

        # WA-22: click_at accepts click_xy=[x,y], iconLeaf indexes icon+text court tiles, and uni-searchbar safely expands inner input
        import form_binding as fb_mod22
        import form_job as fj_mod22

        norm_xy22 = fb_mod22.normalized({"action": "click_at", "target_label": "行政二审", "click_xy": [484, 555]})
        norm_ab22 = fb_mod22.normalized({"action": "click_at", "x": 120, "y": 340})
        norm_bad22 = fb_mod22.normalized({"action": "click_at", "click_xy": [1200, -5]})
        fc_src22 = (ROOT / "scripts/form_controls.py").read_text(encoding="utf-8")
        wat_src22 = (ROOT / "scripts/web_agent_targets.py").read_text(encoding="utf-8")
        fj_src22 = (ROOT / "scripts/form_job.py").read_text(encoding="utf-8")

        class _FakeNode22:
            def __init__(self):
                self.clicked = False

            def evaluate(self, script, *args):
                return False

            def query_selector(self, sel):
                return None

            def click(self, timeout=2000):
                self.clicked = True

        fake_submit_node22 = _FakeNode22()
        blocked_fill22 = fj_mod22.operate(
            war,
            page1,
            war.ActionPolicyGate(allow_final_submit=False),
            {"_node": fake_submit_node22, "tag": "button", "cls": "primary-btn", "text": "提交申请"},
            {"tag": "button", "cls": "primary-btn", "text": "提交申请"},
            {"action": "fill", "field_key": "q"},
            fake_submit_node22,
            {"q": "abc"},
            {},
        )
        check(
            "WA-22 click_at兼容click_xy归一化坐标、iconLeaf编号带图标案件类型卡片且仅允许已鉴权searchbar展开填表",
            norm_xy22.get("action") == "click"
            and norm_xy22.get("click_xy") == [484, 555]
            and norm_ab22.get("click_xy") == [120, 340]
            and norm_bad22 == {"action": "invalid"}
            and blocked_fill22 is False
            and fake_submit_node22.clicked is False
            and "iconLeaf" in fc_src22
            and "\\bfd-icon\\b" in fc_src22
            and "uni-view,uni-text" in wat_src22
            and 'query_selector("input, textarea")' in fj_src22,
            f"xy={norm_xy22} ab={norm_ab22} bad={norm_bad22} blocked={blocked_fill22} clicked={fake_submit_node22.clicked}",
        )

        # WA-23: Planning tries local sandboxed agy first, falls back to gateway only if budget >= $1, and captcha always uses gateway
        import struct as _struct23

        def _png_stub23(w: int, h: int) -> bytes:
            return b"\x89PNG\r\n\x1a\n" + _struct23.pack(">I", 13) + b"IHDR" + _struct23.pack(">II", w, h) + b"\x08\x02\x00\x00\x00\x00\x00\x00\x00"

        crop_cap23 = tmp / "cap_small.png"
        crop_cap23.write_bytes(_png_stub23(140, 48))
        full_shot23 = tmp / "viewport.png"
        full_shot23.write_bytes(_png_stub23(1280, 720))

        gw_hits23: list[tuple[str, str]] = []
        agy_hits23: list[list[str]] = []

        def _make_gw_opener23(remaining_usd: float, *, deny_captcha: bool = False):
            def _op(req, timeout=30):
                url = str(req.full_url)
                if url.endswith("/v1/quota"):
                    gw_hits23.append(("GET", "/v1/quota"))
                    return _FakeResp19({"monthly_budget_remaining_usd": remaining_usd, "daily_requests_remaining": 120, "sufficient": True})
                body = json.loads(req.data.decode("utf-8"))
                model_name = str(body.get("model") or "")
                gw_hits23.append(("POST", model_name))
                if deny_captcha and model_name == "captcha":
                    raise urllib.error.HTTPError(url, 403, "Forbidden", {}, io.BytesIO(b'{"error":{"type":"policy_denied"}}'))
                return _FakeResp19({"choices": [{"message": {"content": f'{{"source":"gw","model":"{model_name}"}}'}}]})

            return _op

        env23 = {
            "AI_GATEWAY_URL": "https://gw.example.test",
            "AI_GATEWAY_TOKEN": "tok_23",
            "AI_AGY_PLANNER": "force",
            "AGY_BIN": "/usr/local/bin/agy",
            "ADVISOR_WORKSPACE": str(tmp),
        }

        # 1) Planning prefers agy first (0 gateway calls) while keeping deny restrictions
        with _umock21.patch(
            "agent_launcher.run",
            side_effect=lambda cmd, cwd, timeout, **kw: agy_hits23.append(list(cmd)) or (0, json.dumps({"response": '{"action":"click","source":"agy"}'}), ""),
        ):
            plan_agy23 = aph._call_gemini_json("规划页面步骤", screenshot_path=full_shot23, env=env23, opener=_make_gw_opener23(4.5))
            unified_agy23 = asc.call_unified_json("规划页面步骤", {"type": "object"}, image_path=full_shot23, env=env23, opener=_make_gw_opener23(4.5))
        gw_after_agy_ok23 = list(gw_hits23)

        # 2) When agy fails and budget >= $1, planning falls back to gateway (including short 15s budgets reserving fallback time)
        gw_hits23.clear()
        short_agy_timeouts23: list[int] = []
        with _umock21.patch(
            "agent_launcher.run",
            side_effect=lambda cmd, cwd, timeout, **kw: short_agy_timeouts23.append(int(timeout)) or (1, "", "agy failed"),
        ):
            plan_fb_ok23 = aph._call_gemini_json("规划页面步骤", screenshot_path=full_shot23, timeout=15, env=env23, opener=_make_gw_opener23(2.5))
            unified_fb_ok23 = asc.call_unified_json("规划页面步骤", {"type": "object"}, image_path=full_shot23, timeout_seconds=15, env=env23, opener=_make_gw_opener23(2.5))
        gw_after_fb_ok23 = list(gw_hits23)

        # 3) When agy fails and budget < $1, planning skips gateway completely
        gw_hits23.clear()
        with _umock21.patch("agent_launcher.run", return_value=(1, "", "agy failed")):
            plan_low_budget23 = aph._call_gemini_json("规划页面步骤", screenshot_path=full_shot23, env=env23, opener=_make_gw_opener23(0.95))
            unified_low_budget23 = asc.call_unified_json("规划页面步骤", {"type": "object"}, image_path=full_shot23, env=env23, opener=_make_gw_opener23(0.95))
        gw_after_low_budget23 = list(gw_hits23)

        # 4) Even when budget < $1, ocr_captcha still uses gateway (cropped -> captcha -> 403 -> vision; uncropped/full/PII -> vision only; never agy)
        gw_hits23.clear()
        agy_before_cap23 = len(agy_hits23)
        with _umock21.patch(
            "agent_launcher.run",
            side_effect=lambda cmd, cwd, timeout, **kw: agy_hits23.append(list(cmd)) or (0, json.dumps({"response": '{"code":"BAD"}'}), ""),
        ):
            cap_low_ok23 = asc.call_unified_json(
                "识别验证码",
                {"type": "object"},
                image_path=crop_cap23,
                scenario="ocr_captcha",
                cropped_captcha=True,
                env=env23,
                opener=_make_gw_opener23(0.20, deny_captcha=True),
            )
            uncropped_cap_ok23 = asc.call_unified_json(
                "识别验证码",
                {"type": "object"},
                image_path=crop_cap23,
                scenario="ocr_captcha",
                env=env23,
                opener=_make_gw_opener23(0.20),
            )
            full_cap_ok23 = asc.call_unified_json(
                "识别验证码",
                {"type": "object"},
                image_path=full_shot23,
                scenario="ocr_captcha",
                cropped_captcha=True,
                env=env23,
                opener=_make_gw_opener23(0.20),
            )
            pii_cap_ok23 = asc.call_unified_json(
                "识别（2026）示0001行初00001号案件验证码",
                {"type": "object"},
                image_path=crop_cap23,
                scenario="ocr_captcha",
                cropped_captcha=True,
                env=env23,
                opener=_make_gw_opener23(0.20),
            )
        gw_after_cap23 = list(gw_hits23)
        agy_deny_ok23 = False
        if agy_hits23 and "--settings" in agy_hits23[0]:
            s_idx = agy_hits23[0].index("--settings")
            s_obj = json.loads(agy_hits23[0][s_idx + 1])
            deny_set = set((s_obj.get("permissions") or {}).get("deny") or [])
            agy_deny_ok23 = {"command(*)", "write_file(*)", "edit_file(*)", "mcp(*)"}.issubset(deny_set)

        check(
            "WA-23 网页规划优先本机agy零网关消耗、失败且余额>=1美元才退回网关、<1美元禁规划仅留验证码且整页/敏感图不进captcha",
            plan_agy23 == {"action": "click", "source": "agy"}
            and unified_agy23 == {"action": "click", "source": "agy"}
            and agy_deny_ok23
            and gw_after_agy_ok23 == []
            and plan_fb_ok23 == {"source": "gw", "model": "vision"}
            and unified_fb_ok23 == {"source": "gw", "model": "vision"}
            and short_agy_timeouts23 == [10, 10]
            and gw_after_fb_ok23 == [("GET", "/v1/quota"), ("POST", "vision"), ("GET", "/v1/quota"), ("POST", "vision")]
            and plan_low_budget23 is None
            and unified_low_budget23 is None
            and gw_after_low_budget23 == [("GET", "/v1/quota"), ("GET", "/v1/quota")]
            and cap_low_ok23 == {"source": "gw", "model": "vision"}
            and uncropped_cap_ok23 == {"source": "gw", "model": "vision"}
            and full_cap_ok23 == {"source": "gw", "model": "vision"}
            and pii_cap_ok23 == {"source": "gw", "model": "vision"}
            and gw_after_cap23 == [("POST", "captcha"), ("POST", "vision"), ("POST", "vision"), ("POST", "vision"), ("POST", "vision")]
            and len(agy_hits23) == agy_before_cap23,
            f"deny={agy_deny_ok23} agy_gw={gw_after_agy_ok23} fb={gw_after_fb_ok23} low={gw_after_low_budget23} cap={gw_after_cap23}",
        )

        # WA-24: Scroll moves mouse to viewport center + inner container fallback; mcp(*) deny skips Playwright MCP mount;
        # PushPlus envelope cleaned for quiet triage; ad-hoc court signing persists seen IDs & recognizes existing appeal draft.
        import agent_launcher as _al24
        import court_service as _cs24
        import quiet_messages as _qm24
        import watch_progress as _wp24

        class _FakeMouse24:
            def __init__(self):
                self.moved = []
                self.wheeled = []

            def move(self, x, y):
                self.moved.append((x, y))

            def wheel(self, dx, dy):
                self.wheeled.append((dx, dy))

        class _FakeScrollPage24:
            viewport_size = {"width": 1200, "height": 800}

            def __init__(self):
                self.mouse = _FakeMouse24()
                self.eval_calls = []

            def wait_for_timeout(self, _ms):
                pass

            def evaluate(self, script, arg=None):
                self.eval_calls.append((script, arg))
                if arg is not None:
                    return True
                return [0]

        class _FakeStuckScrollPage24(_FakeScrollPage24):
            def evaluate(self, script, arg=None):
                self.eval_calls.append((script, arg))
                if arg is not None:
                    return False
                return [0]

        sp24 = _FakeScrollPage24()
        ok_sc24, _ = war._execute_atomic_action(sp24, {"action": "scroll", "delta_y": 600}, None, field_values={}, upload_map={})
        ok_stuck24, msg_stuck24 = war._execute_atomic_action(
            _FakeStuckScrollPage24(), {"action": "scroll", "delta_y": 600}, None, field_values={}, upload_map={}
        )
        scroll_ok24 = (
            ok_sc24
            and (not ok_stuck24 and "未发生滚动" in msg_stuck24)
            and sp24.mouse.moved == [(600, 400)]
            and sp24.mouse.wheeled == [(0, 600)]
            and len(sp24.eval_calls) == 3
            and sp24.eval_calls[2][1] == 600
        )

        mcp_deny_cmd24 = ["agy", "-p", "hi", "--settings", json.dumps({"permissions": {"deny": ["mcp(*)"]}})]
        mcp_allow_cmd24 = ["agy", "-p", "hi"]
        mcp_flag_ok24 = _al24._mcp_denied_in_cmd(mcp_deny_cmd24) and not _al24._mcp_denied_in_cmd(mcp_allow_cmd24)

        raw_pp24 = (
            "12368：短信转发 标题：短信转发 链接：https://www.pushplus.plus/shortMessage/demo000000000002 "
            "【示例市中级人民法院】当事人，（2026）示0000执0001号执行通知已发出"
        )
        cleaned24 = _wp24.clean(raw_pp24)
        q24 = _wp24.question([{"source": "sms", "summary": raw_pp24}])
        triage_ok24 = (
            "示例市中级人民法院" in cleaned24
            and "短信转发" not in cleaned24
            and "http" not in cleaned24
            and "【" not in cleaned24
            and _qm24.valid(q24)
        )

        state_file24 = tmp / "notify_state_24.json"
        added24 = _cs24.record_signed_deliveries_seen(
            [{"ok": True, "delivery_id": "deliv_demo_01", "signed_at": "2026-12-31 12:00:00"}],
            notify_state_path=state_file24,
        )
        st24 = json.loads(state_file24.read_text(encoding="utf-8"))
        seen_ok24 = (
            added24 == 1
            and st24.get("court_service_seen", {}).get("deliv_demo_01") == "2026-12-31 12:00:00"
            and "deliv_demo_01" in (st24.get("court_intaked") or [])
        )

        draft_dir24 = tmp / "case_draft_24"
        archive_sub24 = draft_dir24 / "法院送达文书"
        archive_sub24.mkdir(parents=True, exist_ok=True)
        (draft_dir24 / "行政上诉状.pdf").write_bytes(b"%PDF-1.4\n")
        plan24 = _cs24.plan_post_sign_action(
            delivery={"court": "示例铁路运输法院", "case_no": "（2026）示0000行初0001号", "doc_name": "行政裁定书"},
            intake_res={
                "ok": True,
                "archive_dir": str(archive_sub24),
                "archived_files": [str(archive_sub24 / "行政裁定书.pdf")],
                "doc_label": "行政裁定书",
                "doc_type": "ruling",
                "service_date": "2026-12-31",
                "deadline": {"duty": "appeal", "label": "上诉", "due": "2027-01-11"},
            },
            text="裁定驳回起诉。如不服本裁定，可在裁定书送达之日起十日内上诉于示例铁路运输中级人民法院。",
        )
        draft_ok24 = (
            "已有《行政上诉状》定稿" in plan24["watch_line"]
            and "要我现在起草" not in plan24["watch_line"]
            and _qm24.valid(plan24["watch_line"])
        )

        import approval_cards as _ac24

        card_rec24 = {
            "approval_id": "apr_demo24",
            "channel": "court_online",
            "target_label": "人民法院在线服务 → 示例市中级法院",
            "summary": "提起（2026）示0000行初1234号案行政二审上诉（示例机关）",
            "confirm_code": "1234",
            "status": "PENDING",
            "payload": {
                "field_values": {
                    "标的金额": "0",
                    "标的额": "0",
                    "原审案号": "（2026）示0000行初1234号",
                    "原审案号简称": "1234",
                    "原审裁判日期": "2026-12-30",
                    "原审裁定日期": "2026-12-30",
                    "裁判日期": "2026-12-30",
                    "送达日期": "2026-12-31",
                    "住所": "示例省示例市1号",
                    "上诉人住所": "示例省示例市1号",
                    "被上诉人一类型": "行政机关",
                    "被上诉人一住所": "示例区府前路1号",
                    "被上诉人一住所地": "示例区府前路1号",
                    "被上诉人二类型": "行政机关",
                },
            },
        }
        card_txt24 = _ac24.format_telegram_card(card_rec24)
        card_dedup_ok24 = (
            "• 标的金额：0" in card_txt24
            and "• 标的额：" not in card_txt24
            and "原审案号简称" not in card_txt24
            and "• 原审裁判日期：2026-12-30" in card_txt24
            and "• 原审裁定日期：" not in card_txt24
            and "• 裁判日期：" not in card_txt24
            and "• 送达日期：2026-12-31" in card_txt24
            and "• 上诉人住所：示例省示例市1号" in card_txt24
            and "• 住所：" not in card_txt24
            and "• 被上诉人一类型：行政机关" in card_txt24
            and "• 被上诉人二类型：行政机关" in card_txt24
            and "• 被上诉人一住所地：" not in card_txt24
            and "「提起（2026）" in card_txt24
        )
        check(
            "WA-24 滚动容器兜底、禁MCP空配置检测、PushPlus短信去壳保真、代签收去重/已起草识别与确认卡同义字段去重",
            scroll_ok24 and mcp_flag_ok24 and triage_ok24 and seen_ok24 and draft_ok24 and card_dedup_ok24,
            f"scroll={scroll_ok24} mcp={mcp_flag_ok24} triage={triage_ok24}({cleaned24!r}) seen={seen_ok24} draft={draft_ok24} card={card_dedup_ok24}",
        )

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\nWEB_AGENT SUMMARY: {passed}/{total} tests passed")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
