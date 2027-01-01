#!/usr/bin/env python3
"""WoMail (沃邮箱) dual-mode adapter: SMTP/IMAP primary + persistent Webmail fallback."""
from __future__ import annotations

import email
import email.header
import email.message
import email.policy
import email.utils
import html
import imaplib
import mimetypes
import os
import re
import smtplib
import time
from pathlib import Path
from typing import Any

import mail_cursor
import ai_page_helper
from approval_files import execution_record, file_scope, prepared_files
from submission_content import addresses, mail_fields
from submission_evidence import mail_evidence, mail_verdict
import channel_login
import login_feedback
import captcha_solver
import login_forms
from quick_login import Incomplete
import private_trace as trace
import approval_store as aps
import session_manager as sm
import sms_relay as sr

from .base import (
    AdapterError, PreSubmissionError,
    BaseChannelAdapter,
    append_receipt_to_ledger,
)


class WoMailAdapter(BaseChannelAdapter):
    """WoMail (沃邮箱) adapter supporting SMTP/IMAP and Playwright Webmail modes."""

    channel_id = "womail"
    display_name = "沃邮箱"
    portal_url = "https://mail.wo.cn/"
    requires_call_brief = False

    def _is_logged_in_page(self, page: Any) -> bool:
        url = page.url.lower()
        return ("login" not in url and "signin" not in url) and (
            page.locator("text=写信").count() > 0 or page.locator("text=收件箱").count() > 0
        )

    def _prepare_login_page(self, page: Any) -> None:
        for label in ("扫码登录", "二维码登录", "微信登录"):
            tab = page.get_by_text(label)
            if tab.count() > 0 and tab.first.is_visible():
                tab.first.click()
                page.wait_for_timeout(2000)
                return

    def _smtp_config(self) -> dict[str, Any] | None:
        user = os.environ.get("WOMAIL_SMTP_USER", "").strip()
        auth_code = os.environ.get("WOMAIL_SMTP_AUTH_CODE", "").strip()
        if not user or not auth_code:
            return None
        return {
            "user": user,
            "auth_code": auth_code,
            "smtp_host": os.environ.get("WOMAIL_SMTP_HOST", "smtp.wo.cn").strip(),
            "smtp_port": int(os.environ.get("WOMAIL_SMTP_PORT", "465")),
            "imap_host": os.environ.get("WOMAIL_IMAP_HOST", "imap.wo.cn").strip(),
            "imap_port": int(os.environ.get("WOMAIL_IMAP_PORT", "993")),
        }

    def check_session(self) -> dict[str, Any]:
        smtp_cfg = self._smtp_config()
        send_mode = os.environ.get("WOMAIL_SEND_MODE", "auto").strip().lower() or "auto"
        smtp_ok = False
        if smtp_cfg is not None:
            try:
                with smtplib.SMTP_SSL(smtp_cfg["smtp_host"], smtp_cfg["smtp_port"], timeout=15) as srv:
                    srv.login(smtp_cfg["user"], smtp_cfg["auth_code"])
                smtp_ok = True
            except Exception as exc:
                return self.sessions.write_metadata(
                    self.channel_id,
                    status="AUTH_REQUIRED",
                    auth_method="smtp_auth_code",
                    note=f"SMTP 验证失败: {type(exc).__name__}",
                )
            if send_mode == "smtp":
                return self.sessions.write_metadata(
                    self.channel_id,
                    status="AUTH_OK",
                    auth_method="smtp_auth_code",
                    note="SMTP 授权码登录正常",
                )

        web_meta = self._check_webmail_session()
        if smtp_ok:
            if web_meta.get("status") == "AUTH_OK":
                meta = self.sessions.write_metadata(
                    self.channel_id,
                    status="AUTH_OK",
                    auth_method="smtp_and_webmail",
                    note="SMTP 授权码与沃邮箱网页会话均正常",
                )
                meta["smtp_ok"] = True
                meta["webmail_ok"] = True
                return meta
            if "未安装 Playwright" in str(web_meta.get("note") or ""):
                meta = self.sessions.write_metadata(
                    self.channel_id,
                    status="AUTH_OK",
                    auth_method="smtp_auth_code",
                    note="SMTP 授权码登录正常（当前环境未安装 Playwright，未校验网页会话）",
                )
                meta["smtp_ok"] = True
                meta["webmail_ok"] = False
                return meta
            if web_meta.get("status") == "SITE_DOWN":
                return {
                    **web_meta,
                    "smtp_ok": True,
                    "webmail_ok": False,
                }
            meta = self.sessions.write_metadata(
                self.channel_id,
                status="AUTH_REQUIRED",
                auth_method="webmail_expired_smtp_ok",
                note="SMTP 授权码正常，但沃邮箱网页发信会话已过期（外域 .gov.cn 邮件须走网页版）",
            )
            meta["smtp_ok"] = True
            meta["webmail_ok"] = False
            if web_meta.get("screenshot"):
                meta["screenshot"] = web_meta["screenshot"]
            return meta
        return web_meta

    def _check_webmail_session(self) -> dict[str, Any]:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return self.sessions.write_metadata(
                self.channel_id,
                status="AUTH_REQUIRED",
                auth_method="webmail",
                note="未配置 SMTP 授权码且当前环境未安装 Playwright",
            )
        chrome_bin = sm.resolve_chromium_bin()
        with self.sessions.profile_lock(self.channel_id) as profile, sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                executable_path=chrome_bin,
                user_agent=sm.DESKTOP_USER_AGENT,
                args=sm.DESKTOP_CHROMIUM_ARGS,
                headless=True,
                viewport={"width": 1280, "height": 860},
            )
            try:
                saved_url = self.sessions.restore_browser(ctx, self.channel_id)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                resp = page.goto(saved_url or self.portal_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2000)
                logged_in = self._is_logged_in_page(page)
                if logged_in:
                    self.sessions.save_session_state(self.channel_id, ctx, page.url)
                    return self.sessions.write_metadata(
                        self.channel_id, status="AUTH_OK", auth_method="webmail_profile", note="沃邮箱持久化网页会话有效"
                    )
                if login_feedback.page_site_down(page, resp):
                    return {
                        "channel": self.channel_id,
                        "status": "SITE_DOWN",
                        "reason": "site_down",
                        "auth_method": "site_down",
                        "note": "沃邮箱网页暂时打不开，稍后自动重试",
                        "last_checked_at": int(time.time()),
                    }

                # If SMS login is configured on the user's own silent PushPlus relay, note readiness without touching CAPTCHA
                sms_ready = sr.is_sms_relay_configured()
                qr_path = self.sessions.artifact_path(self.channel_id, "login_state")
                page.screenshot(path=str(qr_path), full_page=False)
                meta = self.sessions.write_metadata(
                    self.channel_id,
                    status="AUTH_REQUIRED",
                    auth_method="webmail_sms_or_1a" if sms_ready else "webmail_1a",
                    note="沃邮箱网页会话已过期，可走静默短信拦截续登或 1A 接管登录",
                )
                meta["screenshot"] = str(qr_path)
                meta["sms_relay_ready"] = sms_ready
                return meta
            finally:
                self.challenges.clear()
                ctx.close()

    authenticate_with_password = channel_login.login

    def _quick_login(self, run):
        if not (run.user and run.pwd):
            return self._quick_sms(run)
        page = run.page
        if run.visit("https://mail.wo.cn/#normalForm"):
            return "persistent_profile"
        try:
            body_txt = login_forms.body(page)
        except Exception:
            body_txt = ""
        if "会话已过期" in body_txt or "重新登录" in body_txt:
            try:
                ok_btn = page.locator("button:has-text('确定'):visible, a:has-text('确定'):visible").first
                if ok_btn.count() > 0:
                    ok_btn.click(timeout=3000)
                    page.wait_for_timeout(1000)
            except Exception:
                pass
        if "normalform" not in page.url.lower() or "会话已过期" in body_txt:
            page.goto("https://mail.wo.cn/#normalForm", wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(1500)

        pwd_tab = page.locator("a:has-text('账号登录'):visible").first
        if pwd_tab.count() > 0:
            try:
                pwd_tab.click()
                page.wait_for_timeout(1000)
            except Exception:
                pass
        user_input, pwd_input = self._password_inputs(page)
        run.password(user_input, pwd_input, typing_delay=10, click_wait=200)
        self._agreement(page)
        gcap_input = page.locator("input[name='verifyCode']:visible").first
        if gcap_input.count() > 0:
            gcap_img = ai_page_helper.find_nearby_captcha_image(
                page,
                gcap_input,
                extra_selectors=("img[alt='验证码']:visible", "img[src*='displayVerifyCode']:visible"),
                trigger_focus=False,
            )
            run.picture(gcap_input, gcap_img, captcha_solver.WOMAIL_SPEC)
        login_btn = page.locator("button.j-submit:visible, button:has-text('登录'):visible").first
        with run.lease() as since_ms:
            run.click(login_btn, "password")
            for _ in range(10):
                page.wait_for_timeout(400)
                run.inspect()
                if self._is_logged_in_page(page):
                    return "password"
                body_after = login_forms.body(page)
                if "二次验证" in body_after or "短信验证码已经发送" in body_after:
                    self._second_factor(run, since_ms, body_after)
                    return "password"
        raise Incomplete("timeout")

    def _password_inputs(self, page):
        user_sels = [
            "input#uid:visible",
            "input[name='uid']:visible",
            "input[placeholder*='邮箱']:visible",
            "input[placeholder*='账号']:visible",
            "input[placeholder*='手机']:visible",
        ]
        pwd_sels = [
            "input#fakePassword:visible",
            "input[type='password']:visible",
        ]
        user_input = page.locator(", ".join(user_sels)).first
        pwd_input = page.locator(", ".join(pwd_sels)).first
        if user_input.count() == 0 or pwd_input.count() == 0:
            try:
                import ai_page_helper as aph

                if user_input.count() == 0:
                    loc_u, _ = aph.smart_locate(
                        page,
                        channel=self.channel_id,
                        field_key="login_account",
                        description="沃邮箱账号登录页的手机号/邮箱账号输入框",
                        selectors=user_sels,
                    )
                    if loc_u is not None:
                        user_input = loc_u
                if pwd_input.count() == 0:
                    loc_p, _ = aph.smart_locate(
                        page,
                        channel=self.channel_id,
                        field_key="login_password",
                        description="沃邮箱账号登录页的密码输入框",
                        selectors=pwd_sels,
                    )
                    if loc_p is not None:
                        pwd_input = loc_p
            except Exception:
                pass
        return user_input, pwd_input

    @staticmethod
    def _agreement(page):
        page.evaluate(
            """() => {
                const el = document.getElementById("agreement");
                if (!el || el.checked) return;
                const lbl = document.querySelector("label[for=agreement]");
                if (lbl) lbl.click();
                if (!el.checked) el.click();
            }"""
        )

    @staticmethod
    def _second_factor(run, since_ms, body_after):
        page = run.page
        run.check()
        poll_since_ms = since_ms
        if re.search(r"重新发送\s*[（(]\s*\d+\s*s\s*[)）]", body_after):
            poll_since_ms = max(0, since_ms - 65000)
        otp_code = run.receive(poll_since_ms)
        page.evaluate(
            """() => {
                const direct = document.querySelector("input.j-authorize-device[type='checkbox']");
                if (direct) {
                    if (!direct.checked) {
                        const pLbl = direct.closest('label');
                        if (pLbl) pLbl.click();
                        if (!direct.checked) direct.click();
                    }
                    return;
                }
                const labels = Array.from(document.querySelectorAll('label, span, div'));
                for (const el of labels) {
                    const t = (el.innerText || '').trim();
                    if (t.includes('同设备') && t.length <= 24) {
                        const cb = el.querySelector("input[type='checkbox']") ||
                            (el.previousElementSibling && el.previousElementSibling.type === 'checkbox' ? el.previousElementSibling : null);
                        if (cb && !cb.checked) { cb.click(); return; }
                        el.click();
                        return;
                    }
                }
            }"""
        )
        sms_in = page.locator(
            "input[placeholder*='验证码']:visible, input[name*='code' i]:visible, input[type='text']:visible"
        ).first
        run.fill(sms_in, otp_code, "phone")
        ok_btn = page.locator(
            "input[type='button'][value='确定']:visible, input[type='button'][value*='确认']:visible, "
            "input.u-btn-primary:visible, input[type='submit']:visible, "
            "button:has-text('确认'):visible, button:has-text('确定'):visible, "
            "button:has-text('验证'):visible, button:has-text('登录'):visible, "
            "button.j-submit:visible, button[type='submit']:visible"
        ).first
        if ok_btn.count():
            run.click(ok_btn, "confirm")
        else:
            run.check()
            sms_in.press("Enter")
        page.wait_for_timeout(3500)

    def _quick_sms(self, run):
        page = run.page
        if run.visit("https://mail.wo.cn/#mobile"):
            return "persistent_profile"
        if "#mobile" not in page.url and "wo.cn" in page.url:
            page.goto("https://mail.wo.cn/#mobile", wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(1500)

        sms_tab = page.get_by_text("短信登录")
        if sms_tab.count() > 0 and sms_tab.first.is_visible():
            sms_tab.first.click()
            page.wait_for_timeout(500)

        phone_input = page.locator("input[placeholder='联通手机号码']:visible").first
        run.fill(phone_input, run.phone.split("@", 1)[0], "phone")
        self._agreement(page)
        send_btn = page.locator("button.j-send-code:visible, button:has-text('发送验证码'):visible").first
        gcap_input = page.locator("input[name='verifyCode']:visible").first
        gcap_img = page.locator("img[alt='验证码']:visible, img[src*='displayVerifyCode']:visible").first
        with run.lease() as since:
            if not run.leased:
                raise Incomplete("sms")
            # Coremail may reveal the picture field only after the initial request.
            visible = bool(gcap_input.count())
            if visible:
                run.picture(gcap_input, gcap_img, captcha_solver.WOMAIL_SPEC)
            run.click(send_btn, "send")
            page.wait_for_timeout(2000)
            run.inspect()
            text = send_btn.inner_text() or ""
            if not visible and gcap_input.count() and "重新" not in text and not re.search(r"\d", text):
                run.picture(gcap_input, gcap_img, captcha_solver.WOMAIL_SPEC)
                run.click(send_btn, "send")
            otp = run.receive(since)
        otp_input = page.locator("input[name='verifyCellCode'], input[placeholder*='短信验证码']").first
        run.fill(otp_input, otp, "phone")
        run.click(page.locator("button.j-submit, button:has-text('登录')").first, "confirm")
        page.wait_for_timeout(3500)
        return "sms"

    @prepared_files
    def prepare(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Validate email payload via gate_check and create a PENDING ApprovalStore record (NEVER sends)."""
        recipients = addresses(payload, "to")
        subject = str(payload.get("subject") or "").strip()
        body_text = str(payload.get("body") or "").strip()
        if not recipients:
            raise AdapterError("沃邮箱预填失败：缺少收件人 --to")
        if not subject:
            raise AdapterError("沃邮箱预填失败：缺少邮件主题 --subject")
        if not body_text and not payload.get("docs"):
            raise AdapterError("沃邮箱预填失败：缺少邮件正文或正文文件")

        # Gate the actual inline text even when supporting drafts were supplied.
        tmp_body_file: Path | None = None
        check_payload = dict(payload, to=recipients + addresses(payload, "cc") + addresses(payload, "bcc"))
        if body_text:
            tmp_body_file = self.sessions.artifact_path(self.channel_id, "draft_body", ext="txt")
            tmp_body_file.write_text(body_text, encoding="utf-8")
            check_payload["docs"] = [*(payload.get("docs") or []), str(tmp_body_file)]

        gate_report = self._run_gate_check(check_payload)
        if not gate_report["passed"]:
            raise AdapterError("硬门禁拦截，拒绝生成沃邮箱待批单：\n- " + "\n- ".join(gate_report["errors"]))

        # Keep synthetic gate-check draft_body.txt out of stored payload["docs"] so
        # pure-text B-level emails are not misclassified as carrying attachments.
        stored_payload = dict(payload)
        target_label = f"沃邮箱 → {', '.join(recipients)}"
        record = self.approvals.create(
            channel=self.channel_id,
            target_label=target_label,
            summary=subject,
            payload=stored_payload,
            gate_report=gate_report,
            preview_screenshot=str(payload.get("preview_screenshot") or ""),
            call_brief_card=str(payload.get("call_brief_card") or ""),
        )
        return aps.prepared_result(record)

    @channel_login.operation
    @file_scope
    def commit(self, approval_id: str, *, send_fn=None) -> dict[str, Any]:
        """Execute actual WoMail send ONLY after verifying ApprovalStore APPROVED + hash match."""
        rec = execution_record(self.approvals.verify_ready_for_commit, approval_id)
        payload = rec["payload"]
        recipients, cc_list, bcc, subject, body, attachments = mail_fields(payload)
        blind = {"bcc": bcc} if bcc else {}
        if not recipients:
            raise PreSubmissionError("沃邮箱发送中止（尚未发出）：缺少收件人")
        if send_fn is None:
            missing_atts = [str(att) for att in attachments if not att.is_file()]
            if missing_atts:
                raise PreSubmissionError(f"沃邮箱发送中止（尚未发出）：附件不存在或不可读：{', '.join(missing_atts)}")

        self.approvals.claim_for_commit(approval_id)
        try:
            if send_fn is not None:
                receipt = send_fn(recipients=recipients, cc=cc_list, subject=subject, body=body, attachments=attachments, **blind)
            else:
                smtp_cfg = self._smtp_config()
                send_mode = os.environ.get("WOMAIL_SEND_MODE", "auto").strip().lower() or "auto"
                has_external = _has_external_recipients(
                    smtp_cfg["user"] if smtp_cfg is not None else "",
                    recipients,
                    cc_list + bcc,
                )
                if send_mode == "webmail":
                    receipt = self._send_via_webmail(recipients, cc_list, subject, body, attachments, **blind)
                elif send_mode == "smtp":
                    if smtp_cfg is None:
                        raise PreSubmissionError("WOMAIL_SEND_MODE=smtp 但未配置 WOMAIL_SMTP_USER / WOMAIL_SMTP_AUTH_CODE")
                    receipt = self._send_via_smtp(smtp_cfg, recipients, cc_list, subject, body, attachments, **blind)
                elif smtp_cfg is not None and not has_external:
                    receipt = self._send_via_smtp(smtp_cfg, recipients, cc_list, subject, body, attachments, **blind)
                else:
                    # WoMail SMTP silently blackholes external-domain recipients despite returning 250 ok;
                    # route external emails through authenticated Coremail Webmail instead.
                    receipt = self._send_via_webmail(recipients, cc_list, subject, body, attachments, **blind)
        except PreSubmissionError:
            self.approvals.release_commit_claim(approval_id)
            raise
        except Exception as exc:
            # Uncertain network/SMTP result -> mark SUBMISSION_UNKNOWN, NEVER auto-retry
            self.approvals.mark_unknown(approval_id, f"发件过程发生异常，结果待人工查收件箱/已发送核实：{type(exc).__name__}: {exc}")
            return {
                "ok": False,
                "status": "SUBMISSION_UNKNOWN",
                "approval_id": approval_id,
                "detail": f"发件返回异常（{type(exc).__name__}），为防重复发送已锁定，请先核查沃邮箱“已发送”目录。",
            }

        self.approvals.mark_submitted(approval_id, receipt)
        try:
            append_receipt_to_ledger(rec, receipt)
        except Exception:
            pass
        return {"ok": True, "status": "SUBMITTED", "approval_id": approval_id, "receipt": receipt}

    def _send_via_webmail(
        self,
        recipients: list[str],
        cc_list: list[str],
        subject: str,
        body: str,
        attachments: list[Path], *, bcc=(),
    ) -> dict[str, Any]:
        """Fallback webmail send via persistent `mail.wo.cn` Coremail session when SMTP auth code is unset."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise PreSubmissionError("未配置 WOMAIL_SMTP_AUTH_CODE 且当前环境未安装 Playwright，无法发件") from exc

        chrome_bin = sm.resolve_chromium_bin()
        reauth_attempted = False
        while True:
            need_autonomous_reauth = False
            with self.sessions.profile_lock(self.channel_id) as profile, sync_playwright() as pw:
                ctx = pw.chromium.launch_persistent_context(
                    user_data_dir=str(profile),
                    executable_path=chrome_bin,
                    user_agent=sm.DESKTOP_USER_AGENT,
                    args=sm.DESKTOP_CHROMIUM_ARGS,
                    headless=True,
                    viewport={"width": 1280, "height": 860},
                )
                try:
                    saved_url = self.sessions.restore_browser(ctx, self.channel_id)
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    page.goto(saved_url or self.portal_url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(2500)
                    if not self._is_logged_in_page(page):
                        if not reauth_attempted:
                            need_autonomous_reauth = True
                        else:
                            raise PreSubmissionError(
                                "沃邮箱网页会话已失效（尚未发出；外域邮件须走沃邮箱网页版以避免 SMTP 静默吞信），请先说“帮我登沃邮箱”完成续登"
                            )
                    if not need_autonomous_reauth:
                        self.sessions.save_session_state(self.channel_id, ctx, page.url)

                        compose_btn = page.locator(
                            "button.btn-comp:visible, button:has-text('写 信'):visible, button:has-text('写信'):visible"
                        ).first
                        if compose_btn.count() == 0:
                            raise PreSubmissionError("未定位到沃邮箱网页版“写信”按钮，已中止发件（尚未发出）")
                        compose_btn.click()
                        page.wait_for_timeout(2000)

                        _fill_webmail_compose(
                            page,
                            recipients=recipients,
                            cc_list=cc_list, bcc=bcc, subject=subject,
                            body=body,
                            attachments=attachments,
                        )

                        send_btn = page.locator(
                            "span.j-tbl-send:visible, .j-tbl-send:visible, "
                            "button:has-text('发 送'):visible, span.u-btn:has-text('发 送'):visible, "
                            "button:has-text('发送'):visible"
                        ).first
                        if send_btn.count() == 0:
                            send_btn = page.get_by_text("发送", exact=True).first
                        if send_btn.count() == 0:
                            raise PreSubmissionError("未定位到沃邮箱网页版“发送”按钮，已中止发件（尚未发出）")
                        before = page.inner_text("body")
                        send_btn.click()
                        page.wait_for_timeout(4000)

                        body_after = page.inner_text("body")
                        receipt_shot = self.sessions.artifact_path(self.channel_id, "sent_receipt")
                        page.screenshot(path=str(receipt_shot))
                        _validate_webmail_send_outcome(body_after, before=before, screenshot_path=receipt_shot)
                        return {
                            "channel": self.channel_id,
                            "mode": "webmail",
                            "recipients": recipients + cc_list + list(bcc),
                            "subject": subject,
                            "attachments": [a.name for a in attachments],
                            "receipt_screenshot": str(receipt_shot),
                            "saved_to_sent": True,
                            "sent_at": int(time.time()),
                        }
                finally:
                    ctx.close()
            if need_autonomous_reauth:
                reauth_attempted = True
                try:
                    auth_res = self.authenticate_with_password(allow_human_fallback=False)
                except Exception:
                    auth_res = {}
                if isinstance(auth_res, dict) and auth_res.get("status") == "AUTH_OK":
                    continue
                raise PreSubmissionError(
                    "沃邮箱网页会话已失效且静默账密续登未成功（尚未发出；外域邮件须走沃邮箱网页版），请先说“帮我登沃邮箱”完成续登"
                )

    def _send_via_smtp(
        self,
        cfg: dict[str, Any],
        recipients: list[str],
        cc_list: list[str],
        subject: str,
        body: str,
        attachments: list[Path],
        *,
        bcc=(), smtp_cls: Any = None,
        imap_cls: Any = None,
        verify_timeout_seconds: float = 12.0,
        verify_poll_interval: float = 2.0,
        sleep_fn: Any = None,
    ) -> dict[str, Any]:
        missing_atts = [str(att) for att in attachments if not att.is_file()]
        if missing_atts:
            raise PreSubmissionError(f"沃邮箱发送中止（尚未发出）：附件不存在或不可读：{', '.join(missing_atts)}")

        msg, raw_bytes = _build_smtp_message(
            sender=cfg["user"],
            recipients=recipients,
            cc_list=cc_list,
            subject=subject,
            body=body,
            attachments=attachments,
        )
        message_id = str(msg.get("Message-ID") or "").strip()
        all_rcpts = recipients + cc_list + list(bcc)
        smtp_factory = smtp_cls or smtplib.SMTP_SSL
        smtp_data_reply = ""
        with smtp_factory(cfg["smtp_host"], cfg["smtp_port"], timeout=30) as srv:
            try:
                srv.login(cfg["user"], cfg["auth_code"])
            except smtplib.SMTPAuthenticationError as exc:
                raise PreSubmissionError(
                    f"沃邮箱 SMTP 登录认证失败（邮件尚未发出），请检查 WOMAIL_SMTP_AUTH_CODE 授权码：{exc}"
                ) from exc

            orig_data = getattr(srv, "data", None)
            if callable(orig_data):
                def _capture_data(msg_data: Any):
                    nonlocal smtp_data_reply
                    code, resp = orig_data(msg_data)
                    resp_txt = resp.decode("utf-8", errors="replace") if isinstance(resp, bytes) else str(resp)
                    smtp_data_reply = f"{code} {resp_txt}".strip()
                    return code, resp

                srv.data = _capture_data
            refused = srv.sendmail(cfg["user"], all_rcpts, raw_bytes)
        if refused:
            raise RuntimeError(f"部分收件人被拒收: {list(refused.keys())}")

        # Verify server-side Sent Items persistence via IMAP rather than trusting SMTP 250 alone
        # or faking a Sent copy with IMAP APPEND (WoMail eqmail silently blackholes external SMTP).
        verify_res = _verify_sent_in_imap(
            cfg,
            message_id,
            timeout_seconds=verify_timeout_seconds,
            poll_interval=verify_poll_interval,
            imap_cls=imap_cls,
            sleep_fn=sleep_fn,
        )
        if not verify_res.get("verified_in_sent"):
            detail = str(verify_res.get("error") or "服务端『已发送』未检出本次 Message-ID")
            raise RuntimeError(
                f"沃邮箱 SMTP 虽返回 250（{smtp_data_reply or 'ok'}），但未通过服务端『已发送』真实入库校验"
                f"（{detail}）；疑似被沃邮箱静默丢弃，请核查沃邮箱『发信查询』并改用网页版发送"
            )

        return {
            "channel": self.channel_id,
            "mode": "smtp",
            "recipients": all_rcpts,
            "subject": subject,
            "attachments": [a.name for a in attachments],
            "message_id": message_id,
            "receipt_id": message_id or "smtp",
            "smtp_reply": smtp_data_reply,
            "saved_to_sent": True,
            "verified_in_sent": True,
            "sent_folder": str(verify_res.get("sent_folder") or ""),
            "sent_at": int(time.time()),
        }

    def check_sent_messages(self, *, lookback_count: int = 10, imap_cls: Any = None) -> dict[str, Any]:
        """Read-only IMAP scan of the Sent folder to verify recently dispatched emails."""
        cfg = self._smtp_config()
        if cfg is None:
            return {"ok": False, "skipped": True, "reason": "womail_smtp_unconfigured", "sent_folder": "", "messages": []}
        imap_factory = imap_cls or imaplib.IMAP4_SSL
        try:
            with imap_factory(cfg["imap_host"], cfg["imap_port"], timeout=15) as box:
                box.login(cfg["user"], cfg["auth_code"])
                sent_folder, messages = _read_recent_sent_via_imap(box, lookback_count=lookback_count)
            return {
                "ok": True,
                "skipped": False,
                "mode": "imap",
                "sent_folder": sent_folder,
                "messages": messages,
            }
        except Exception as exc:
            return {
                "ok": False,
                "skipped": True,
                "reason": f"{type(exc).__name__}: {exc}",
                "sent_folder": "",
                "messages": [],
            }

    def check_inbox_updates(self, *, lookback_count: int = 15, include_sent: bool = False, cursor=None) -> dict[str, Any]:
        """Read-only inbox scan for bounce notices (550 / 退信) and recent official replies.

        Tries IMAP first when configured; falls back gracefully to persistent Webmail session
        if IMAP is unconfigured or temporarily rejected by carrier rate-limiting.
        """
        cfg = self._smtp_config()
        imap_err = ""
        if cfg is not None:
            try:
                sent_folder = ""
                recent_sent: list[dict[str, str]] = []
                with imaplib.IMAP4_SSL(cfg["imap_host"], cfg["imap_port"], timeout=15) as box:
                    box.login(cfg["user"], cfg["auth_code"])
                    triaged = mail_cursor.read_inbox(box, cursor, lookback_count, _fetch_imap_triage_item)
                    extra_folders = _discover_extra_incoming_folders(box)
                    if extra_folders:
                        prev_folders = (cursor or {}).get("folders") if isinstance(cursor, dict) else None
                        prev_map = prev_folders if isinstance(prev_folders, dict) else {}
                        next_folders: dict[str, Any] = dict(prev_map)
                        for raw_fname, disp_fname in extra_folders:
                            sub_cur = prev_map.get(raw_fname)
                            sub_lookback = min(lookback_count, 5) if (cursor and not sub_cur) else lookback_count
                            try:
                                sub_res = mail_cursor.read_inbox(
                                    box,
                                    sub_cur,
                                    sub_lookback,
                                    _fetch_imap_triage_item,
                                    mailbox=_quote_imap_mailbox(raw_fname),
                                    uid_prefix=f"{disp_fname}:",
                                )
                            except Exception:
                                continue
                            for row in sub_res.get("bounces") or []:
                                row.setdefault("folder", disp_fname)
                                triaged["bounces"].append(row)
                            for row in sub_res.get("replies") or []:
                                row.setdefault("folder", disp_fname)
                                triaged["replies"].append(row)
                            triaged["unreadable"].extend(sub_res.get("unreadable") or [])
                            triaged["triage_used_ai"] = bool(
                                triaged.get("triage_used_ai") or sub_res.get("triage_used_ai")
                            )
                            next_folders[raw_fname] = sub_res["mail_cursor"]
                        triaged["mail_cursor"]["folders"] = next_folders
                    sent_ok = True
                    sent_error = ""
                    if include_sent:
                        try:
                            sent_folder, recent_sent = _read_recent_sent_via_imap(box, lookback_count=lookback_count)
                        except Exception as sent_exc:
                            sent_ok = False
                            sent_error = f"{type(sent_exc).__name__}: {sent_exc}"
                out = {"ok": True, "skipped": False, "mode": "imap", **triaged}
                if include_sent:
                    out["sent_ok"] = sent_ok
                    out["sent_folder"] = sent_folder
                    out["recent_sent"] = recent_sent
                    if sent_error:
                        out["sent_error"] = sent_error
                return out
            except Exception as exc:
                imap_err = f"{type(exc).__name__}: {exc}"

        web_res = self._check_inbox_via_webmail(lookback_count=lookback_count)
        if web_res.get("ok"):
            if imap_err:
                web_res["imap_fallback_reason"] = imap_err[:120]
            return web_res
        return {
            "ok": False,
            "skipped": True,
            "reason": imap_err or web_res.get("reason") or "womail_inbox_unavailable",
            "bounces": [],
            "replies": [],
        }

    def download_reply_attachments(
        self,
        mail_uid: str,
        *,
        dest_dir: Path | None = None,
        imap_cls: Any = None,
    ) -> list[Path]:
        """Download and 0444-protect official reply attachments from INBOX or custom user folders."""
        parts = str(mail_uid or "").split(":")
        if len(parts) < 2 or not parts[-1].isdigit():
            return []
        uid_num = parts[-1]
        folder_disp = ":".join(parts[:-2]).strip() if len(parts) >= 3 else ""
        cfg = self._smtp_config()
        if cfg is None:
            return []
        allowed_exts = {".pdf", ".docx", ".doc", ".jpg", ".jpeg", ".png", ".xlsx", ".xls", ".txt"}
        out_root = dest_dir or Path(
            os.environ.get(
                "WOMAIL_ATTACHMENT_ARCHIVE_DIR",
                str(Path.home() / ".config/legal-advisor/inbox/womail_attachments"),
            )
        ).expanduser()
        imap_factory = imap_cls or imaplib.IMAP4_SSL
        saved_paths: list[Path] = []
        try:
            with imap_factory(cfg["imap_host"], cfg["imap_port"], timeout=20) as box:
                box.login(cfg["user"], cfg["auth_code"])
                target_box = "INBOX"
                if folder_disp:
                    for raw_fname, disp_fname in _discover_extra_incoming_folders(box):
                        if disp_fname == folder_disp or raw_fname == folder_disp:
                            target_box = _quote_imap_mailbox(raw_fname)
                            break
                if box.select(target_box, readonly=True)[0] != "OK":
                    return []
                status, raw = box.uid("FETCH", uid_num.encode("ascii"), "(BODY.PEEK[])")
                if status != "OK" or not raw or not isinstance(raw[0], tuple):
                    return []
                msg = email.message_from_bytes(raw[0][1], policy=email.policy.default)
                msg_dir = out_root / f"uid_{uid_num}"
                for part in msg.walk():
                    fname = part.get_filename()
                    if not fname:
                        continue
                    decoded = _decode_mime_header(str(fname))
                    safe_name = re.sub(r"[/\\\x00-\x1f]+", "_", decoded).strip(" .")
                    if not safe_name or Path(safe_name).suffix.lower() not in allowed_exts:
                        continue
                    data = part.get_payload(decode=True)
                    if not data or len(data) > 15 * 1024 * 1024:
                        continue
                    msg_dir.mkdir(parents=True, exist_ok=True)
                    dest = msg_dir / safe_name
                    if not dest.exists():
                        tmp_f = msg_dir / f".{safe_name}.{os.getpid()}.tmp"
                        tmp_f.write_bytes(data)
                        os.chmod(tmp_f, 0o444)
                        os.replace(tmp_f, dest)
                    saved_paths.append(dest)
        except Exception:
            return saved_paths
        return saved_paths

    @trace.reading("list")
    def _check_inbox_via_webmail(self, *, lookback_count: int = 15) -> dict[str, Any]:
        """Read-only Coremail Webmail inbox scan fallback using saved persistent session."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return {"ok": False, "reason": "playwright_missing", "bounces": [], "replies": []}
        if not self.sessions.state_path(self.channel_id).is_file():
            return {"ok": False, "reason": "womail_webmail_not_logged_in", "bounces": [], "replies": []}

        chrome_bin = sm.resolve_chromium_bin()
        rows: list[dict[str, str]] = []
        with self.sessions.profile_lock(self.channel_id) as profile, sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                executable_path=chrome_bin,
                user_agent=sm.DESKTOP_USER_AGENT,
                args=sm.DESKTOP_CHROMIUM_ARGS,
                headless=True,
                viewport={"width": 1366, "height": 900},
            )
            try:
                saved_url = self.sessions.restore_browser(ctx, self.channel_id)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(saved_url or self.portal_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2500)
                if not self._is_logged_in_page(page):
                    return {"ok": False, "reason": "womail_webmail_expired", "bounces": [], "replies": []}
                # Ensure we are on the Mail view (in case saved_url was Settings) before clicking Inbox
                inbox_btn = page.locator("#ztMail_1_a:visible, a[title='收件箱']:visible, div.cnt[title='收件箱']:visible").first
                if inbox_btn.count() == 0:
                    mail_nav = page.locator("[title='我的邮箱']:visible").first
                    if mail_nav.count() > 0:
                        mail_nav.click()
                        page.wait_for_timeout(1500)
                    inbox_btn = page.locator("#ztMail_1_a:visible, a[title='收件箱']:visible, div.cnt[title='收件箱']:visible").first
                if inbox_btn.count() != 1:
                    return trace.unreadable(self.channel_id)
                inbox_btn.click()
                page.wait_for_timeout(2500)
                rows = trace.read_table(page, {"from": "发件人", "subject": "主题"}, lookback_count)
                if not rows:
                    return trace.unreadable(self.channel_id)
                self.sessions.save_session_state(self.channel_id, ctx, page.url)
            except Exception:
                return trace.unreadable(self.channel_id)
            finally:
                self.challenges.clear()
                ctx.close()

        bounces: list[dict[str, str]] = []
        replies: list[dict[str, str]] = []
        seen: set[str] = set()
        for row in rows:
            subj = row["subject"]
            if subj in seen:
                continue
            seen.add(subj)
            low = (row["from"] + " " + subj).lower()
            if any(k in low for k in ("mailer-daemon", "postmaster", "退信", "undeliverable", "550", "delivery status")):
                bounces.append(row)
            elif ".gov.cn" in low or any(k in subj for k in ("答复", "受理", "补正", "告知", "立案", "复议", "核查")):
                replies.append(row)
        return {"ok": True, "skipped": False, "mode": "webmail", "bounces": bounces, "replies": replies}




def _decode_mime_header(raw: str) -> str:
    if not raw:
        return ""
    parts = email.header.decode_header(raw)
    out: list[str] = []
    for chunk, charset in parts:
        if isinstance(chunk, bytes):
            out.append(chunk.decode(charset or "utf-8", errors="ignore"))
        else:
            out.append(str(chunk))
    return "".join(out).strip()


_KNOWN_MIME_TYPES: dict[str, tuple[str, str]] = {
    ".pdf": ("application", "pdf"),
    ".docx": ("application", "vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ".doc": ("application", "msword"),
    ".xlsx": ("application", "vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    ".txt": ("text", "plain"),
    ".jpg": ("image", "jpeg"),
    ".jpeg": ("image", "jpeg"),
    ".png": ("image", "png"),
    ".zip": ("application", "zip"),
}


def _guess_attachment_mime(path: Path) -> tuple[str, str]:
    ext = path.suffix.lower()
    if ext in _KNOWN_MIME_TYPES:
        return _KNOWN_MIME_TYPES[ext]
    guessed, _ = mimetypes.guess_type(path.name)
    if guessed and "/" in guessed:
        maintype, subtype = guessed.split("/", 1)
        return maintype, subtype
    return "application", "octet-stream"


def _build_smtp_message(
    *,
    sender: str,
    recipients: list[str],
    cc_list: list[str],
    subject: str,
    body: str,
    attachments: list[Path],
) -> tuple[email.message.EmailMessage, bytes]:
    """Construct an RFC-compliant MIME email with Date, Message-ID, and RFC 2231 attachment headers."""
    msg = email.message.EmailMessage(policy=email.policy.SMTP)
    sender_domain = sender.split("@", 1)[1].strip() if "@" in sender else "wo.cn"
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    if cc_list:
        msg["Cc"] = ", ".join(cc_list)
    msg["Subject"] = subject
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg["Message-ID"] = email.utils.make_msgid(domain=sender_domain or "wo.cn")
    msg.set_content(body, subtype="plain", charset="utf-8")
    for att in attachments:
        maintype, subtype = _guess_attachment_mime(att)
        msg.add_attachment(att.read_bytes(), maintype=maintype, subtype=subtype, filename=att.name)
    return msg, msg.as_bytes(policy=email.policy.SMTP)


def _body_text_to_html(body: str) -> str:
    """Convert plain-text legal email body into safe HTML paragraphs for KindEditor."""
    lines = (body or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    parts: list[str] = []
    for ln in lines:
        if ln == "":
            parts.append("<div><br></div>")
        else:
            parts.append(f"<div>{html.escape(ln)}</div>")
    return "".join(parts)


def _fill_tag_editor_field(page: Any, field: str, addresses: list[str], *, label_cn: str) -> None:
    """Fill Coremail XT5 jQuery tag-editor recipient/CC list or fall back to standard text input."""
    cleaned = [str(a).strip() for a in addresses if str(a).strip()]
    if not cleaned:
        return

    tag_ul = page.locator(f".j-form-item-{field} ul.tag-editor:visible").first
    if tag_ul.count() == 0 and field in {"cc", "bcc"}:
        cc_toggle = page.locator(
            f":is(a, button, span):has-text('添加{label_cn}'):visible"
        ).first
        if cc_toggle.count() > 0:
            cc_toggle.click()
            page.wait_for_timeout(500)
            tag_ul = page.locator(f".j-form-item-{field} ul.tag-editor:visible").first

    if tag_ul.count() > 0:
        for addr in cleaned:
            tag_ul.click()
            page.wait_for_timeout(150)
            page.keyboard.type(addr, delay=15)
            page.keyboard.press("Enter")
            page.wait_for_timeout(250)
        return

    fallback_sel = (
        f"input[aria-label*='{label_cn}']:visible, input[placeholder*='{label_cn}']:visible, "
        f"textarea[placeholder*='{label_cn}']:visible"
    )
    box = page.locator(fallback_sel).first
    if box.count() == 0:
        try:
            import ai_page_helper as aph

            healed_box, _ = aph.smart_locate(
                page,
                channel="womail",
                field_key=f"compose_{field}",
                description=f"沃邮箱网页版写信页面的{label_cn}输入框",
                selectors=[fallback_sel],
            )
            if healed_box is not None:
                box = healed_box
        except Exception:
            pass
    if box.count() == 0:
        raise PreSubmissionError(f"未定位到沃邮箱网页版写信{label_cn}输入框，已中止发件（尚未发出）")
    box.fill(";".join(cleaned))


def _fill_webmail_compose(
    page: Any,
    *,
    recipients: list[str],
    cc_list: list[str],
    subject: str,
    body: str,
    attachments: list[Path], bcc=(),
) -> None:
    """Fill WoMail Coremail XT5 compose form (To, CC, Attachments, Subject, KindEditor Body)."""
    _fill_tag_editor_field(page, "to", recipients, label_cn="收件人")
    _fill_tag_editor_field(page, "cc", cc_list, label_cn="抄送")
    _fill_tag_editor_field(page, "bcc", bcc, label_cn="密送")

    # Upload attachments BEFORE filling Subject: Coremail XT5 auto-populates Subject from
    # the first uploaded attachment filename when uploading attachments.
    if attachments:
        file_input = page.locator("input[type='file']:visible").first
        if file_input.count() == 0:
            file_input = page.locator("input[type='file']").first
        if file_input.count() == 0:
            raise PreSubmissionError("未定位到沃邮箱网页版附件上传控件，已中止发件（尚未发出）")
        file_input.set_input_files([str(p) for p in attachments])
        deadline = time.monotonic() + 25.0
        expected_names = [p.name for p in attachments]
        while time.monotonic() < deadline:
            page.wait_for_timeout(800)
            page_txt = page.inner_text("body")
            uploading = any(kw in page_txt for kw in ("上传中", "正在上传", "等待上传"))
            all_present = all(name in page_txt for name in expected_names)
            if all_present and not uploading:
                break
        else:
            page_txt = page.inner_text("body")
            still_uploading = any(kw in page_txt for kw in ("上传中", "正在上传", "等待上传"))
            missing = [n for n in expected_names if n not in page_txt]
            if missing or still_uploading:
                detail = ", ".join(missing) if missing else "附件仍处于上传中状态"
                raise PreSubmissionError(f"沃邮箱网页版附件上传超时未确认完成（尚未发出）：{detail}")

    subj_box = page.locator(
        "input[name='subject']:visible, input[placeholder*='主题']:visible, input[aria-label*='主题']:visible"
    ).first
    if subj_box.count() == 0:
        raise PreSubmissionError("未定位到沃邮箱网页版邮件主题输入框，已中止发件（尚未发出）")
    subj_box.fill(subject)

    # Fill compose body: KindEditor iframe (designMode=on) first, then contenteditable/textarea fallbacks
    body_filled = False
    html_body = _body_text_to_html(body)
    for fr in page.frames:
        try:
            is_editor = fr.evaluate(
                "() => Boolean(document.body && (document.designMode === 'on' || document.body.isContentEditable || document.body.classList.contains('ke-content')))"
            )
            if is_editor:
                fr.evaluate(
                    "(htmlStr) => { document.body.innerHTML = htmlStr; document.body.dispatchEvent(new Event('input', {bubbles: true})); }",
                    html_body,
                )
                body_filled = True
                break
        except Exception:
            continue
    if not body_filled:
        for fr in page.frames:
            editable = fr.locator("body[contenteditable='true']")
            if editable.count() > 0:
                editable.first.click()
                editable.first.fill(body)
                body_filled = True
                break
    if not body_filled:
        ta = page.locator("textarea[name='ml-editor'], textarea:visible").last
        if ta.count() > 0:
            ta.fill(body)
            body_filled = True
    if not body_filled:
        raise PreSubmissionError("未定位到沃邮箱网页版正文编辑区，已中止发件（尚未发出）")


_WEBMAIL_SUCCESS_MARKERS = ("发送成功", "邮件已发送", "您的邮件已发送", "已成功发送")
_WEBMAIL_ERROR_MARKERS = ("发送失败", "收件人不能为空", "请输入收件人", "邮箱地址有误", "格式不正确", "主题不能为空")


def _validate_webmail_send_outcome(
    body_after: str,
    *,
    screenshot_path: Path | None = None,
    use_ai_fallback: bool = True, before: str = "",
) -> None:
    """Only accept fresh confirmation on the compose page."""
    text = body_after or ""
    for err_kw in _WEBMAIL_ERROR_MARKERS:
        if err_kw in text:
            raise RuntimeError(f"网页版发件返回错误提示：{err_kw}")
    if mail_evidence(text, before, _WEBMAIL_SUCCESS_MARKERS):
        return
    if use_ai_fallback:
        verdict = ai_page_helper.verify_submission_outcome_with_ai(
            text,
            channel="womail",
            action_desc="沃邮箱网页版点击发送邮件",
            screenshot_path=screenshot_path,
            success_markers=_WEBMAIL_SUCCESS_MARKERS,
            error_markers=_WEBMAIL_ERROR_MARKERS,
        )
        if mail_verdict(verdict, text, before):
            return
        if verdict.get("verdict") == "confirmed_not_submitted":
            raise RuntimeError(f"网页版发件未发出：{verdict.get('reason') or verdict.get('evidence')}")
    raise RuntimeError("点击发送后未检测到明确“发送成功/邮件已发送”回执文案")


def _html_to_plain_snippet(raw_html: str) -> str:
    import html as _html

    cleaned = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1>", " ", raw_html or "")
    cleaned = re.sub(r"(?i)<(?:br|p|div|tr|li|h[1-6])\b[^>]*>", "\n", cleaned)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = _html.unescape(cleaned).replace("\xa0", " ")
    return re.sub(r"[ \t]+", " ", re.sub(r"\n{2,}", "\n", cleaned)).strip()


def _extract_plain_snippet_and_attachments(raw_bytes: bytes) -> tuple[str, list[str]]:
    """Extract a bounded plain-text snippet (with HTML fallback) and attachment names from an RFC822 message."""
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    snippet = ""
    html_fallback = ""
    attachments: list[str] = []
    for part in msg.walk():
        disp = str(part.get_content_disposition() or "").lower()
        fname = part.get_filename()
        if fname:
            decoded_name = _decode_mime_header(str(fname))
            if decoded_name and decoded_name not in attachments:
                attachments.append(decoded_name)
        if disp == "attachment":
            continue
        ctype = part.get_content_type()
        if not snippet and ctype == "text/plain":
            try:
                payload = part.get_payload(decode=True)
                if payload:
                    cs = part.get_content_charset() or "utf-8"
                    snippet = payload.decode(cs, errors="replace").strip()[:262144]
            except Exception:
                pass
        elif not html_fallback and ctype == "text/html":
            try:
                payload = part.get_payload(decode=True)
                if payload:
                    cs = part.get_content_charset() or "utf-8"
                    html_fallback = _html_to_plain_snippet(payload.decode(cs, errors="replace"))[:262144]
            except Exception:
                pass
    final_text = snippet or html_fallback
    return final_text, attachments[:8]


def _fetch_imap_triage_item(box: Any, mid: bytes) -> dict[str, Any] | None:
    """Fetch headers plus bounded snippet/attachments across plain/HTML/PDF emails up to 8 MB."""
    status, raw_hdr = box.uid("FETCH", mid, "(RFC822.SIZE BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
    if status != "OK" or not raw_hdr or not isinstance(raw_hdr[0], tuple):
        return None
    meta_bytes, hdr_bytes = raw_hdr[0][0], raw_hdr[0][1]
    hdr = email.message_from_bytes(hdr_bytes)
    fields = {"date": str(hdr.get("Date", ""))}
    try:
        fields["from"] = _decode_mime_header(hdr.get("From", ""))
        fields["subject"] = _decode_mime_header(hdr.get("Subject", ""))
        size_m = re.search(rb"RFC822\.SIZE\s+(\d+)", meta_bytes if isinstance(meta_bytes, bytes) else b"")
        parse_full = size_m and 0 < int(size_m.group(1)) <= 8388608
        status, raw = box.uid("FETCH", mid, "(BODY.PEEK[])" if parse_full else "(BODY.PEEK[1]<0.4096>)")
        if status != "OK" or not raw or not isinstance(raw[0], tuple):
            raise ValueError("Missing message body")
        if parse_full:
            snippet, attachments = _extract_plain_snippet_and_attachments(raw[0][1])
        else:
            snippet = re.sub(r"\s+", " ", raw[0][1].decode("utf-8", errors="ignore")).strip()[:400]
            attachments = []
        return dict(fields, snippet=snippet[:500], body=snippet if parse_full else "", attachments=attachments)
    except Exception as exc:
        raise mail_cursor.MessageError(fields) from exc


_IMAP_LIST_RE = re.compile(r'^\((?P<flags>[^)]*)\)\s+(?:"(?P<delim>[^"]*)"|NIL)\s+(?P<name>.+)$')


def _parse_imap_list_line(raw_line: bytes | str) -> tuple[set[str], str]:
    line = raw_line.decode("utf-8", errors="replace").strip() if isinstance(raw_line, bytes) else str(raw_line).strip()
    m = _IMAP_LIST_RE.match(line)
    if not m:
        return set(), ""
    flags = {tok.strip().lower() for tok in m.group("flags").split() if tok.strip()}
    name = m.group("name").strip()
    if len(name) >= 2 and name[0] == '"' and name[-1] == '"':
        name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return flags, name


def _decode_imap_utf7(raw_name: str) -> str:
    """Decode IMAP Modified UTF-7 mailbox names (RFC 3501 section 5.1.3) into readable Unicode."""
    import base64 as _b64

    def _rep(m: re.Match[str]) -> str:
        chunk = m.group(1)
        if not chunk:
            return "&"
        b64 = chunk.replace(",", "/")
        pad = (-len(b64)) % 4
        try:
            return _b64.b64decode(b64 + ("=" * pad)).decode("utf-16-be", errors="replace")
        except Exception:
            return m.group(0)

    return re.sub(r"&([^-]*)-", _rep, str(raw_name or ""))


_SKIP_IMAP_FOLDER_FLAGS = {r"\sent", r"\drafts", r"\trash", r"\junk", r"\archive", r"\noselect", r"\all"}
_SKIP_IMAP_FOLDER_NAME_RE = re.compile(
    r"^(?:inbox|drafts?|sent(?: items| messages)?|trash|deleted(?: items| messages)?|"
    r"junk(?: e-?mail)?|spam|virus(?: items)?|archive|archived|outbox|"
    r"草稿.*|已发送.*|已删除.*|垃圾.*|病毒.*|广告.*|订阅.*|旧信.*|归档.*)$",
    re.I,
)


def _discover_extra_incoming_folders(box: Any) -> list[tuple[str, str]]:
    """Return custom incoming user folders (e.g. '法院政務') sorted deterministically, excluding system/archive boxes."""
    list_fn = getattr(box, "list", None)
    if not callable(list_fn):
        return []
    try:
        status, rows = list_fn()
    except Exception:
        return []
    if status != "OK" or not rows:
        return []
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for row in rows:
        if not row:
            continue
        flags, raw_name = _parse_imap_list_line(row)
        if not raw_name or raw_name in seen:
            continue
        seen.add(raw_name)
        if flags & _SKIP_IMAP_FOLDER_FLAGS:
            continue
        disp = _decode_imap_utf7(raw_name).strip()
        leaf = disp.split("/")[-1].strip()
        if _SKIP_IMAP_FOLDER_NAME_RE.match(disp) or _SKIP_IMAP_FOLDER_NAME_RE.match(leaf):
            continue
        found.append((raw_name, disp))
    return found


def _quote_imap_mailbox(name: str) -> str:
    s = str(name or "").strip()
    if not s:
        return '"Sent Items"'
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s
    if re.fullmatch(r"[A-Za-z0-9._/-]+", s):
        return s
    escaped = s.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _resolve_sent_folder(box: Any) -> str:
    """Discover the IMAP Sent mailbox via RFC 6154 \\Sent special-use flag, falling back to 'Sent Items'."""
    try:
        status, rows = box.list()
    except Exception:
        return "Sent Items"
    if status != "OK" or not rows:
        return "Sent Items"

    parsed: list[tuple[set[str], str]] = []
    for row in rows:
        if not row:
            continue
        flags, name = _parse_imap_list_line(row)
        if name:
            parsed.append((flags, name))

    for flags, name in parsed:
        if r"\sent" in flags:
            return name
    preferred_names = ("sent items", "sent", "sent messages", "已发送")
    for target in preferred_names:
        for _, name in parsed:
            if name.lower() == target:
                return name
    return "Sent Items"


def _decode_imap_resp(resp: Any) -> str:
    if not resp:
        return ""
    parts: list[str] = []
    for item in resp:
        if isinstance(item, bytes):
            parts.append(item.decode("utf-8", errors="replace"))
        elif item is not None:
            parts.append(str(item))
    return " ".join(p.strip() for p in parts if p and p.strip())


def _has_external_recipients(sender: str, recipients: list[str], cc_list: list[str]) -> bool:
    sender_domain = sender.split("@", 1)[1].strip().lower() if "@" in sender else "wo.cn"
    if not sender_domain:
        sender_domain = "wo.cn"
    for addr in list(recipients) + list(cc_list):
        cleaned = email.utils.parseaddr(str(addr or ""))[1].strip().lower()
        if "@" not in cleaned:
            return True
        if cleaned.split("@", 1)[1] != sender_domain:
            return True
    return False


def _verify_sent_in_imap(
    cfg: dict[str, Any],
    message_id: str,
    *,
    timeout_seconds: float = 12.0,
    poll_interval: float = 2.0,
    imap_cls: Any = None,
    sleep_fn: Any = None,
) -> dict[str, Any]:
    """Poll WoMail Sent folder via read-only IMAP to confirm server-side acceptance of message_id."""
    target_mid = str(message_id or "").strip().lower()
    if not target_mid:
        return {"verified_in_sent": False, "sent_folder": "", "error": "missing Message-ID"}

    imap_factory = imap_cls or imaplib.IMAP4_SSL
    sleeper = sleep_fn or time.sleep
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    last_folder = ""
    last_error = ""
    attempts = 0
    while True:
        attempts += 1
        try:
            with imap_factory(cfg["imap_host"], cfg["imap_port"], timeout=15) as box:
                box.login(cfg["user"], cfg["auth_code"])
                sent_folder, recent = _read_recent_sent_via_imap(box, lookback_count=10)
                last_folder = sent_folder
                for item in recent:
                    if str(item.get("message_id") or "").strip().lower() == target_mid:
                        return {
                            "verified_in_sent": True,
                            "sent_folder": sent_folder,
                            "attempts": attempts,
                            "error": "",
                        }
                last_error = f"Sent folder '{sent_folder}' does not contain Message-ID {message_id}"
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"

        if time.monotonic() >= deadline:
            break
        sleeper(min(max(0.0, float(poll_interval)), max(0.0, deadline - time.monotonic())))

    return {
        "verified_in_sent": False,
        "sent_folder": last_folder,
        "attempts": attempts,
        "error": last_error,
    }


def _read_recent_sent_via_imap(box: Any, *, lookback_count: int = 10) -> tuple[str, list[dict[str, str]]]:
    sent_folder = _resolve_sent_folder(box)
    status, sel_resp = box.select(_quote_imap_mailbox(sent_folder), readonly=True)
    if status != "OK":
        raise RuntimeError(f"IMAP SELECT {sent_folder} 返回 {status}: {_decode_imap_resp(sel_resp)}")
    s_status, data = box.search(None, "ALL")
    if s_status != "OK":
        raise RuntimeError(f"IMAP SEARCH {sent_folder} 返回 {s_status}: {_decode_imap_resp(data)}")
    ids = (data[0] or b"").split()[-max(1, lookback_count):]
    messages: list[dict[str, str]] = []
    for mid in reversed(ids):
        _, raw = box.fetch(mid, "(BODY.PEEK[HEADER.FIELDS (DATE TO CC SUBJECT MESSAGE-ID)])")
        if not raw or not isinstance(raw[0], tuple):
            continue
        hdr = email.message_from_bytes(raw[0][1])
        messages.append(
            {
                "date": str(hdr.get("Date", "")).strip(),
                "to": _decode_mime_header(hdr.get("To", "")),
                "cc": _decode_mime_header(hdr.get("Cc", "")),
                "subject": _decode_mime_header(hdr.get("Subject", "")),
                "message_id": str(hdr.get("Message-ID", "")).strip(),
            }
        )
    return sent_folder, messages


