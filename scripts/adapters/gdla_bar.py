#!/usr/bin/env python3
"""Guangdong Lawyers Association Complaint Center (`tszx.lawyermine.org.cn/gdla/`) adapter.

Routes complaints directly to the respondent's municipal Bar Association (e.g. Guangzhou
Lawyers Association when region="广州市") without requiring login/password.

Hard architectural invariants:
  - `prepare()` ALWAYS runs deterministic `gate_check` and NEVER clicks Submit.
  - `commit(approval_id)` ALWAYS calls `ApprovalStore.verify_ready_for_commit()` first.
  - Any ambiguous/timeout submission outcome records `SUBMISSION_UNKNOWN` and NEVER auto-retries.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

from submission_evidence import adapter_receipt
from approval_files import execution_record, file_scope, prepared_files
import approval_store as aps
from approval_web_payload import GDLA_FORM_URL
import session_manager as sm
import channel_login

from .base import (
    AdapterError,
    PreSubmissionError,
    BaseChannelAdapter,
    append_receipt_to_ledger,
    collect_portal_sms_otp,
)

GDLA_HOME_URL = "https://tszx.lawyermine.org.cn/gdla/"

VALID_REGIONS = {
    "广州市", "韶关市", "深圳市", "珠海市", "汕头市", "佛山市", "江门市",
    "湛江市", "茂名市", "肇庆市", "惠州市", "梅州市", "汕尾市", "河源市",
    "阳江市", "清远市", "东莞市", "中山市", "潮州市", "揭阳市", "云浮市",
}

VALID_CATEGORIES = {
    "利益冲突行为",
    "代理不尽责行为",
    "泄露秘密或隐私行为",
    "违规收案、收费行为",
    "妨碍司法公正行为",
    "以不正当方式影响依法办理案件行为",
    "违反司法行政管理或行业管理行为",
    "不正当竞争行为",
    "其他",
}


def _extract_receipt_info(body_text: str, before="") -> dict[str, Any]:
    """Parse explicit submission confirmation and query/receipt number from portal response text."""
    text = (body_text or "").strip()
    if not text:
        return {"confirmed": False, "query_code": "", "message": ""}

    # Reject explicit error modals
    if "操作出错" in text or "提交失败" in text:
        return {"confirmed": False, "query_code": "", "message": text[:300]}

    evidence, code = sm.submission_text_evidence(text, before, ("投诉编号", "投诉成功", "感谢您的投诉"))
    return {
        "confirmed": bool(evidence),
        "query_code": code,
        "message": re.sub(r"\s+", " ", text)[:300],
    }


class GuangdongBarAdapter(BaseChannelAdapter):
    """Guangdong Lawyers Association online complaint portal adapter (`gdla_bar`)."""

    channel_id = "gdla_bar"
    display_name = "广东省律师协会投诉受理查处中心"
    portal_url = GDLA_HOME_URL
    requires_call_brief = False

    def check_session(self) -> dict[str, Any]:
        if self.sessions.storage_path(self.channel_id).is_file():
            from portal_login import _is_generic_logged_in
            with self.sessions.open_persistent_context(self.channel_id) as (_, page, landing):
                page.goto(landing or self.portal_url, wait_until="domcontentloaded", timeout=30000)
                status = "AUTH_OK" if _is_generic_logged_in(page) else "AUTH_REQUIRED"
                return self.sessions.write_metadata(self.channel_id, status=status,
                                                    auth_method="persistent_profile", note=self.display_name)
        return self.sessions.write_metadata(
            self.channel_id,
            status="AUTH_OK",
            auth_method="public_form_no_login",
            note="广东省律师协会投诉受理查处中心无需登录账号，可直接预填并经确认后提交",
        )

    def _validate_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        region = str(payload.get("region") or "广州市").strip()
        if region not in VALID_REGIONS:
            raise AdapterError(f"律协官网所属地区无效：{region}（须为广东省 21 地市标准全称，如 广州市）")

        complainant_name = str(payload.get("complainant_name") or "").strip()
        complainant_id = str(payload.get("complainant_id") or "").strip()
        complainant_phone = str(payload.get("complainant_phone") or "").strip()
        complainant_address = str(payload.get("complainant_address") or "").strip()
        if not all([complainant_name, complainant_id, complainant_phone, complainant_address]):
            raise AdapterError("律协官网预填失败：缺少投诉人必填项（complainant_name/id/phone/address）")

        respondent_type = str(payload.get("respondent_type") or "律师").strip()
        if respondent_type not in {"律师", "律师事务所"}:
            raise AdapterError(f"律协官网被投诉人类别无效：{respondent_type}（仅支持 律师 或 律师事务所）")
        respondent_name = str(payload.get("respondent_name") or "").strip()
        if not respondent_name:
            raise AdapterError("律协官网预填失败：缺少被投诉人名称 respondent_name")

        raw_cats = payload.get("categories") or ["代理不尽责行为"]
        if isinstance(raw_cats, str):
            raw_cats = [raw_cats]
        categories = [str(c).strip() for c in raw_cats if str(c).strip()]
        invalid_cats = [c for c in categories if c not in VALID_CATEGORIES]
        if not categories or invalid_cats:
            raise AdapterError(f"律协官网投诉类别无效：{invalid_cats or '为空'}")

        body = str(payload.get("body") or "").strip()
        if len(body) < 500 or len(body) > 2000:
            raise AdapterError(f"律协官网投诉内容字数须在 500~2000 字内（当前 {len(body)} 字）")

        material_name = str(payload.get("material_name") or "").strip()
        material_pages = str(payload.get("material_pages") or "").strip()
        attachments = [str(p).strip() for p in (payload.get("attachments") or []) if str(p).strip()]
        if not material_name or not material_pages:
            raise AdapterError("律协官网预填失败：缺少证据材料名称 material_name 或页数 material_pages")
        if not attachments:
            raise AdapterError("律协官网预填失败：至少需提供 1 份证据材料附件 attachments")
        for att in attachments:
            if not Path(att).is_file():
                raise AdapterError(f"律协官网证据附件不存在：{att}")

        enriched = dict(payload)
        enriched["region"] = region
        enriched["complainant_name"] = complainant_name
        enriched["complainant_id"] = complainant_id
        enriched["complainant_phone"] = complainant_phone
        enriched["complainant_address"] = complainant_address
        enriched["respondent_type"] = respondent_type
        enriched["respondent_name"] = respondent_name
        enriched["respondent_firm"] = str(payload.get("respondent_firm") or "").strip()
        enriched["respondent_license"] = str(payload.get("respondent_license") or "").strip()
        enriched["respondent_phone"] = str(payload.get("respondent_phone") or "").strip()
        enriched["other_respondent_name"] = str(payload.get("other_respondent_name") or "").strip()
        enriched["other_respondent_phone"] = str(payload.get("other_respondent_phone") or "").strip()
        enriched["categories"] = categories
        enriched["body"] = body
        enriched["material_name"] = material_name
        enriched["material_pages"] = material_pages
        enriched["attachments"] = attachments
        return enriched

    def _fill_portal_form(self, page: Any, payload: dict[str, Any]) -> None:
        """Open GDLA home -> jubao notice -> form, fill all fields, and upload attachment."""
        page.goto(GDLA_HOME_URL, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(1200)
        page.goto(GDLA_FORM_URL, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(1200)

        channel_login.ensure_page(self, page, GDLA_FORM_URL)
        agree_btn = page.get_by_text("我已仔细阅读并理解上方全部内容且同意《须知》，下一步>>")
        if agree_btn.count() > 0:
            agree_btn.last.click()
            page.wait_for_timeout(1500)

        # 1. Select region FIRST to prevent the portal's missing-region warning modal
        region_btn = page.locator("button[data-id='region']").first
        region_btn.click()
        page.wait_for_timeout(400)
        page.locator("ul.dropdown-menu a").filter(has_text=payload["region"]).first.click()
        page.wait_for_timeout(500)

        # 2. Select respondent type (lawyer or law firm)
        type_btn = page.locator("#group button.dropdown-toggle").first
        type_btn.click()
        page.wait_for_timeout(400)
        page.locator("#group ul.dropdown-menu a").filter(
            has_text=re.compile(rf"^\s*{re.escape(payload['respondent_type'])}\s*$")
        ).first.click()
        page.wait_for_timeout(500)

        # 3. Select complaint categories (multi-select bootstrap-select)
        cat_btn = page.locator("button.dropdown-toggle").filter(has_text="请选择").last
        cat_btn.click()
        page.wait_for_timeout(400)
        for cat in payload["categories"]:
            page.locator("ul.dropdown-menu a").filter(has_text=cat).first.click()
            page.wait_for_timeout(250)
        # Close category dropdown cleanly
        page.locator("h3").filter(has_text="投诉内容正文").first.click()
        page.wait_for_timeout(300)

        # 4. Fill all textboxes
        page.get_by_role("textbox", name="投诉人姓名", exact=True).fill(payload["complainant_name"])
        page.get_by_role("textbox", name="投诉人身份证号").fill(payload["complainant_id"])
        page.get_by_role("textbox", name="请填写手机号码").fill(payload["complainant_phone"])
        page.get_by_role("textbox", name="详细通讯地址").fill(payload["complainant_address"])
        page.get_by_role("textbox", name="执业律师或律师事务所名称").fill(payload["respondent_name"])
        if payload["respondent_firm"]:
            page.get_by_role("textbox", name="所属律所名称").fill(payload["respondent_firm"])
        if payload["respondent_license"]:
            page.get_by_role("textbox", name="被投诉人的执业证号").fill(payload["respondent_license"])
        if payload["respondent_phone"]:
            page.get_by_role("textbox", name="被投诉人手机号码").fill(payload["respondent_phone"])
        if payload["other_respondent_name"]:
            page.get_by_role("textbox", name="其他被投诉人姓名").fill(payload["other_respondent_name"])
        if payload["other_respondent_phone"]:
            page.get_by_role("textbox", name="其他被投诉人手机号码").fill(payload["other_respondent_phone"])

        page.get_by_role("textbox", name="* 投诉内容").fill(payload["body"])
        page.get_by_role("textbox", name="* 材料名称").fill(payload["material_name"])
        page.get_by_role("textbox", name="* 页数").fill(payload["material_pages"])

        # 5. Upload primary evidence bundle via Dropzone file chooser
        att_path = str(Path(payload["attachments"][0]).resolve())
        dropzone = page.get_by_text("将文件拖拽至此以上传为附件").first
        with page.expect_file_chooser(timeout=15000) as fc_info:
            dropzone.click()
        fc_info.value.set_files(att_path)

        # Wait for Dropzone upload confirmation modal and dismiss it
        page.wait_for_selector(".sweet-alert.visible", timeout=25000)
        modal_text = (page.locator(".sweet-alert.visible").first.inner_text() or "").strip()
        if "操作出错" in modal_text or "失败" in modal_text:
            raise AdapterError(f"律协官网附件上传失败：{modal_text}")
        confirm_ok = page.locator(".sweet-alert.visible button.confirm").first
        if confirm_ok.count() > 0:
            confirm_ok.click()
            page.wait_for_timeout(800)

    def _prefill_live_and_screenshot(self, payload: dict[str, Any]) -> Path:
        shot_path = self.sessions.artifact_path(self.channel_id, "prefill_preview")
        with self.sessions.open_persistent_context(self.channel_id) as (_, page, _landing):
            self._fill_portal_form(page, payload)
            page.screenshot(path=str(shot_path), full_page=True)
            return shot_path

    @prepared_files
    def prepare(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Run deterministic hard gates, optional live prefill (stopping BEFORE submit), and create approval card."""
        enriched = self._validate_payload(payload)

        # Write body text to a temp file for gate_check body-length / anti-markdown checks
        tmp_body = self.sessions.artifact_path(self.channel_id, "draft_body", ext="txt")
        tmp_body.write_text(enriched["body"], encoding="utf-8")
        check_payload = dict(enriched)
        check_payload["docs"] = [str(tmp_body)]

        gate_report = self._run_gate_check(check_payload)
        if not gate_report["passed"]:
            raise AdapterError("律协官网硬门禁拦截，拒绝生成待批单：\n- " + "\n- ".join(gate_report["errors"]))

        preview_shot = str(enriched.get("preview_screenshot") or "")
        if enriched.get("live_prefill"):
            preview_shot = str(self._prefill_live_and_screenshot(enriched))

        summary = str(enriched.get("summary") or "").strip() or (
            f"实名投诉{enriched['respondent_firm']}{enriched['respondent_name']}（{', '.join(enriched['categories'])}）"
        )
        target_label = f"{self.display_name}（直转{enriched['region']}律协） → {enriched['respondent_name']}"

        record = self.approvals.create(
            channel=self.channel_id,
            target_label=target_label,
            summary=summary,
            payload=enriched,
            gate_report=gate_report,
            preview_screenshot=preview_shot,
            call_brief_card=str(enriched.get("call_brief_card") or ""),
        )
        return aps.prepared_result(record, portal_url=GDLA_HOME_URL)

    def _filled_form(self, page, payload):
        """Everything up to the final button is still before the submission."""
        try:
            self._fill_portal_form(page, payload)
        except Exception as exc:
            raise PreSubmissionError("律协官网表单没有填完，尚未提交") from exc
        button = page.get_by_role("button", name=re.compile("确认提交")).first
        if button.count() == 0:
            raise PreSubmissionError("未找到律协官网「确认提交」按钮")
        return button

    def _commit_live(self, payload: dict[str, Any]) -> dict[str, Any]:
        receipt_shot = self.sessions.artifact_path(self.channel_id, "submit_receipt")
        with self.sessions.open_persistent_context(self.channel_id) as (_, page, _landing):
            submit_btn = self._filled_form(page, payload)
            since_ms = int(time.time() * 1000) - 5000
            before = sm.page_body(page)
            submit_btn.click()

            # Wait briefly for either the post-submit SMS OTP modal or confirmation alert
            page.wait_for_timeout(3000)

            sms_input = page.locator("input[placeholder*='手机验证码'], input[placeholder*='验证码']").first
            body_after_click = (page.inner_text("body") or "").strip()
            has_sms_modal = (
                (sms_input.count() > 0 and sms_input.is_visible())
                or "系统已向您的手机发送了验证码" in body_after_click
                or "请输入手机验证码" in body_after_click
            )

            sms_source = ""
            if has_sms_modal:
                modal_shot = self.sessions.artifact_path(self.channel_id, "submit_sms_modal")
                page.screenshot(path=str(modal_shot), full_page=True)
                otp_code, sms_source = collect_portal_sms_otp(
                    channel=self.channel_id,
                    display_name=self.display_name,
                    since_ms=since_ms,
                    modal_screenshot=modal_shot,
                )
                if not otp_code:
                    return {
                        "channel": self.channel_id,
                        "mode": "gdla_web_form",
                        "portal_url": page.url,
                        "region": payload["region"],
                        "respondent": payload["respondent_name"],
                        "confirmed": False,
                        "not_submitted": True,
                        "stage": "sms_verification_modal",
                        "query_code": "",
                        "modal_text": "提示：系统已向您的手机发送了验证码，请注意查收。",
                        "message": f"网站弹出手机验证码框但未完成验证码输入（{sms_source}），表单尚未提交",
                        "action_required": "请重新确认提交并在收到弹窗提示时回复/转发短信验证码，表单确认尚未提交（无重复风险）。",
                        "receipt_screenshot": str(modal_shot),
                        "submitted_at": int(time.time()),
                    }
                sms_input.fill(otp_code)
                page.wait_for_timeout(300)
                modal_submit = page.get_by_role("button", name=re.compile(r"^\s*提交\s*$")).first
                if modal_submit.count() == 0:
                    modal_submit = page.locator("button:has-text('提交'), input[type='button'][value='提交']").first
                if modal_submit.count() == 0:
                    raise AdapterError("律协官网验证码弹窗未找到「提交」按钮")
                before = sm.page_body(page)
                modal_submit.click()
                page.wait_for_timeout(3500)

            try:
                page.wait_for_selector(".sweet-alert.visible", timeout=10000)
            except Exception:
                pass
            page.wait_for_timeout(1500)
            page.screenshot(path=str(receipt_shot), full_page=True)

            modal = page.locator(".sweet-alert.visible")
            modal_txt = (modal.first.inner_text() or "").strip() if modal.count() else ""
            combined = f"{modal_txt}\n{page.inner_text('body') or ''}".strip()
            parsed = _extract_receipt_info(combined, before)
            explicit_code_err = any(
                kw in combined and (not before or kw not in before)
                for kw in ("验证码错误", "验证码不正确", "验证码已失效", "验证码过期", "校验未通过")
            )
            not_submitted = bool(not parsed["confirmed"] and explicit_code_err)
            return {
                "channel": self.channel_id,
                "mode": "gdla_web_form",
                "portal_url": page.url,
                "region": payload["region"],
                "respondent": payload["respondent_name"],
                "confirmed": parsed["confirmed"],
                "not_submitted": not_submitted,
                "sms_verified_via": sms_source,
                "query_code": parsed["query_code"],
                "modal_text": modal_txt[:220],
                "message": parsed["message"],
                "receipt_screenshot": str(receipt_shot),
                "submitted_at": int(time.time()),
            }

    def _commit_via_web_agent(self, payload: dict[str, Any], approval_id: str) -> dict[str, Any]:
        """Self-healing Muse WebAgentRunner fallback when GDLA portal layout changes."""
        import auth_challenge as ac
        import web_agent_runner as war
        from submission_evidence import checked_execution

        agent_goal = str(payload.get("agent_goal") or "").strip() or (
            f"在广东律协投诉中心选择所属律协（{payload.get('region') or '广州市'}），"
            f"填写被投诉律师/律所（{payload.get('respondent_name') or ''}）及投诉事实理由，"
            "上传已过门禁的证据附件，点击确认提交并完成短信验证码弹窗校验以获取查询编号回执。"
        )
        field_values = {str(k): str(v) for k, v in (payload.get("field_values") or {}).items()}
        for k in ("respondent_name", "law_firm", "summary", "content", "region"):
            if payload.get(k) and k not in field_values:
                field_values[k] = str(payload[k])
        upload_map = {
            str(k): [str(p) for p in v]
            for k, v in (payload.get("upload_map") or {}).items()
            if isinstance(v, list)
        }
        if not upload_map:
            all_up = [str(p) for p in [*(payload.get("docs") or []), *(payload.get("attachments") or [])] if str(p).strip()]
            if all_up:
                upload_map = {"evidence_files": all_up}
        send_photo = None
        send_text = None
        tg_tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        tg_cid = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        if tg_tok and tg_cid:
            try:
                import tg_client as _tg

                send_photo = lambda p, cap: _tg.tg_send_photo(tg_tok, tg_cid, p, cap)
                send_text = lambda m: _tg.tg_send_text(tg_tok, tg_cid, m)
            except Exception:
                send_photo, send_text = None, None
        runner = war.WebAgentRunner(
            session_mgr=self.sessions,
            channel=self.channel_id,
            artifact_dir=self.sessions.artifacts_dir,
            challenge_store=ac.AuthChallengeStore(),
            notify_photo_fn=send_photo,
            notify_text_fn=send_text,
        )
        with self.sessions.open_persistent_context(self.channel_id) as (_, page, _landing):
            target_url = str(payload.get("portal_url") or self.portal_url)
            page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(1500)
            res = runner.run(
                page,
                goal=agent_goal,
                portal_url=target_url,
                field_values=field_values,
                upload_map=upload_map,
                allow_final_submit=True,
                approval_id=approval_id,
                max_steps=int(payload.get("max_steps") or 18),
                replay_distilled=bool(payload.get("replay_distilled", True)),
            )
            checked = checked_execution({"channel": self.channel_id}, res)
            if checked.get("status") == "NEEDS_USER_INPUT":
                checked["not_submitted"] = True
                checked["message"] = str(checked.get("note") or "")
            return checked

    @file_scope
    def commit(self, approval_id: str, *, submit_fn=None) -> dict[str, Any]:
        """Submit GDLA online complaint ONLY after verified typed approval; lock SUBMISSION_UNKNOWN on ambiguity."""
        rec = execution_record(self.approvals.verify_ready_for_commit, approval_id)
        payload = rec["payload"]
        self.approvals.claim_for_commit(approval_id)
        try:
            if submit_fn is not None:
                receipt = submit_fn(payload=payload)
            elif str(payload.get("agent_goal") or "").strip():
                receipt = self._commit_via_web_agent(payload, approval_id)
            else:
                try:
                    receipt = self._commit_live(payload)
                except PreSubmissionError:
                    if str(os.environ.get("AI_PAGE_HELPER", "on")).strip().lower() in {"0", "false", "off", "no"}:
                        raise
                    receipt = self._commit_via_web_agent(payload, approval_id)
        except PreSubmissionError:
            self.approvals.release_commit_claim(approval_id)
            raise
        except Exception as exc:
            self.approvals.mark_unknown(
                approval_id,
                f"律协官网提交过程中断或超时，结果待人工查进度核实：{type(exc).__name__}: {exc}",
            )
            return {
                "ok": False,
                "status": "SUBMISSION_UNKNOWN",
                "approval_id": approval_id,
                "detail": "律协官网未返回明确提交回执，已锁定防止重复提交，请先在进度查询页核实。",
            }

        if not adapter_receipt(receipt, submit_fn):
            if isinstance(receipt, dict) and receipt.get("not_submitted"):
                detail = str(receipt.get("message") or "律协官网停留在验证码/校验弹窗，表单尚未提交（无重复风险）。")
                self.approvals.mark_needs_input(approval_id, detail, receipt=receipt)
                return {
                    "ok": False,
                    "status": "NEEDS_USER_INPUT",
                    "approval_id": approval_id,
                    "receipt": receipt,
                    "detail": detail,
                }
            self.approvals.mark_unknown(
                approval_id,
                f"律协官网未检测到明确提交成功回执文案：{receipt}",
            )
            return {
                "ok": False,
                "status": "SUBMISSION_UNKNOWN",
                "approval_id": approval_id,
                "receipt": receipt,
                "detail": "律协官网未出现明确的提交成功/查询编号提示，已按防重红线记为待核实，绝不自动重试。",
            }

        self.approvals.mark_submitted(approval_id, receipt)
        try:
            append_receipt_to_ledger(rec, receipt)
        except Exception:
            pass
        return {"ok": True, "status": "SUBMITTED", "approval_id": approval_id, "receipt": receipt}
