#!/usr/bin/env python3
"""Ad-hoc 12345 Hotline adapter (Guangzhou 12345 / Guangdong 12345 Yue Sheng Xin).

Design boundary:
  - Handles ONLY explicit, one-off user-requested complaints from the Legal Advisor single window.
  - NEVER reads or writes external anonymous-hotline batch queues or deduplication SQLite databases.
  - NEVER rewrites or backfills existing 12345 records: anonymous reports may legitimately
    carry responsible-person phone/email leads, and historical real-name records stay as-is.
  - Supports explicit `anonymous` vs real-name mode per complaint and enforces full ApprovalStore
    material preview + anti-misclick typed confirmation before any submission.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from approval_web_payload import goal_fields
from submission_evidence import adapter_receipt, confirmed_execution, execution_receipt
from approval_files import execution_record, file_scope, prepared_files
import channel_login
import login_feedback
import ai_page_helper as aph
from quick_login import Incomplete
import approval_store as aps
import auth_challenge as ac
import session_manager as sm
from autonomy_submission import hotline_submission
from .base import PreSubmissionError, AdapterError, BaseChannelAdapter, append_receipt_to_ledger

HOTLINE_PORTALS: dict[str, dict[str, str]] = {
    "guangzhou": {
        "portal_key": "guangzhou",
        "display_name": "广州 12345 政务服务便民热线",
        "portal_url": "https://gz12345.gz.gov.cn/",
        "session_group": "hotline12345_guangzhou",
    },
    "guangdong": {
        "portal_key": "guangdong",
        "display_name": "广东 12345（粤省心）便民热线",
        "portal_url": "https://ysx.gdzwfw.gov.cn/",
        "session_group": "hotline12345_guangdong",
    },
}


class Hotline12345Adapter(BaseChannelAdapter):
    """Ad-hoc 12345 complaint pre-check, preview card, and gated commit adapter."""

    channel_id = "hotline12345"
    display_name = "12345 政务服务便民热线"
    requires_call_brief = False

    def __init__(
        self,
        *,
        approval_store: aps.ApprovalStore | None = None,
        session_mgr: sm.SessionManager | None = None,
        challenge_store: ac.AuthChallengeStore | None = None,
        region: str = "guangzhou",
    ) -> None:
        super().__init__(
            approval_store=approval_store,
            session_mgr=session_mgr,
            challenge_store=challenge_store,
        )
        key = "guangdong" if any(k in region.lower() for k in ("guangdong", "gd", "广东", "省", "粤省心")) else "guangzhou"
        info = HOTLINE_PORTALS[key]
        self.portal_key = info["portal_key"]
        self.display_name = info["display_name"]
        self.session_key = info["session_group"]
        self._portal_url = info["portal_url"]

    @property
    def portal_url(self) -> str:  # type: ignore[override]
        return self._portal_url

    def check_session(self) -> dict[str, Any]:
        with self.sessions.open_persistent_context(self.session_key) as (_, page, _landing):
            resp = page.goto(self.portal_url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(1500)
            if self._is_logged_in_page(page):
                return self.sessions.write_metadata(self.session_key, status="AUTH_OK", auth_method="persistent_profile",
                                                    note=self.display_name)
            if login_feedback.page_site_down(page, resp):
                return {
                    "channel": self.session_key,
                    "status": "SITE_DOWN",
                    "reason": "site_down",
                    "auth_method": "site_down",
                    "note": f"{self.display_name}网站暂时打不开，稍后自动重试",
                    "last_checked_at": int(time.time()),
                }
            return self.sessions.write_metadata(self.session_key, status="AUTH_REQUIRED", auth_method="persistent_profile",
                                                note=self.display_name)

    def _is_logged_in_page(self, page: Any) -> bool:
        url = (getattr(page, "url", "") or "").lower()
        if any(tok in url for tok in ("tyrz.gd.gov.cn", "login", "signin", "passport", "sso")):
            return False
        if page.locator("input[type='password']:visible").count() > 0:
            return False
        if (
            page.locator("text=登录注册 >> visible=true").count() > 0
            or page.locator(".button-text:has-text('登录'):visible").count() > 0
            or page.locator("a:text-is('登录'):visible, button:text-is('登录'):visible").count() > 0
        ):
            return False
        return (
            page.locator("text=退出登录 >> visible=true").count() > 0
            or page.locator("text=退出 >> visible=true").count() > 0
            or page.locator("text=我的诉求 >> visible=true").count() > 0
            or page.locator("text=我的工单 >> visible=true").count() > 0
            or page.locator("text=个人中心 >> visible=true").count() > 0
            or "/personal-center" in url
        )

    authenticate_with_guangdong_sso = channel_login.login

    def _enter_guangdong_sso(self, page: Any) -> bool:
        """Click the 12345 portal login entry until redirected to tyrz.gd.gov.cn."""
        if "tyrz.gd.gov.cn" in (getattr(page, "url", "") or "").lower():
            return True
        selectors = [
            ".button-text:has-text('登录'):visible",
            "button:has-text('登录'):visible",
            "a:has-text('登录'):visible",
            "text=登录注册 >> visible=true",
            ".menu-grzx:visible",
            "text=个人中心 >> visible=true",
        ]
        clicked = False
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0:
                    loc.click(timeout=5000)
                    clicked = True
                    break
            except Exception:
                continue
        if not clicked:
            try:
                loc, res = aph.smart_locate(
                    page,
                    channel=self.session_key,
                    field_key="hotline12345_sso_entry_btn",
                    description=f"{self.display_name}页面的登录或个人中心入口按钮",
                    selectors=selectors,
                )
                if loc is not None and res.get("ok"):
                    loc.click(timeout=5000)
                    clicked = True
            except Exception:
                return False
        if not clicked:
            return False
        for _ in range(15):
            page.wait_for_timeout(1000)
            if "tyrz.gd.gov.cn" in (getattr(page, "url", "") or "").lower():
                page.wait_for_timeout(1200)
                return True
        return "tyrz.gd.gov.cn" in (getattr(page, "url", "") or "").lower()

    def _quick_login(self, run):
        page = run.page
        if run.visit(self.portal_url):
            return "persistent_profile"
        if not self._enter_guangdong_sso(page):
            raise Incomplete("page_changed")
        run.check()
        for tab_sel in ("text=账密登录 >> visible=true", "text=账号密码登录 >> visible=true"):
            tab = page.locator(tab_sel).first
            if tab.count() > 0:
                tab.click()
                page.wait_for_timeout(800)
                break
        run.guangdong_sso("guangdong-sso-auth")
        page.wait_for_timeout(800)
        return "password"

    def _attempt_autonomous_reauth(self, payload: dict[str, Any] | None = None) -> bool:
        pl = payload if isinstance(payload, dict) else {}
        if bool(pl.get("anonymous")) or str(pl.get("identity_mode") or "").strip().lower() == "anonymous":
            return False
        try:
            auth_res = self.authenticate_with_guangdong_sso(allow_human_fallback=False)
            return isinstance(auth_res, dict) and auth_res.get("status") == "AUTH_OK"
        except Exception:
            return False

    @prepared_files
    def prepare(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Validate 12345 complaint text & attachments and create a PENDING anti-misclick approval card."""
        subject = str(payload.get("target_subject") or payload.get("target_organ") or "").strip()
        summary = str(payload.get("summary") or "").strip()
        if not subject:
            raise AdapterError("12345 投诉预填失败：缺少被反映对象 target_subject")
        if not summary:
            raise AdapterError("12345 投诉预填失败：缺少核心诉求 summary")

        anonymous = bool(channel_login.anonymous(payload))
        mode_tag = "匿名反映（严格不带实名信息）" if anonymous else "实名反映"
        enriched = dict(payload)
        enriched["portal_key"] = self.portal_key
        enriched["portal_url"] = self.portal_url
        enriched["anonymous"] = anonymous
        enriched["identity_mode"] = "anonymous" if anonymous else str(payload.get("identity_mode") or "real_name")

        # Reuse regulatory hard gate (anti-markdown, written-reply clause, zero accidental litigation leak)
        gate_report = self._run_gate_check(enriched)
        if not gate_report["passed"]:
            raise AdapterError("12345 投诉硬门禁拦截，拒绝生成待批单：\n- " + "\n- ".join(gate_report["errors"]))

        record = self.approvals.create(
            channel=self.channel_id,
            target_label=f"{self.display_name}（{mode_tag}） → {subject}",
            summary=summary,
            payload=enriched,
            gate_report=gate_report,
            preview_screenshot=str(payload.get("preview_screenshot") or ""),
            call_brief_card=str(payload.get("call_brief_card") or ""),
        )
        return aps.prepared_result(record, portal_key=self.portal_key, portal_url=self.portal_url, anonymous=anonymous)

    @channel_login.operation
    @file_scope
    def commit(self, approval_id: str, *, submit_fn=None) -> dict[str, Any]:
        """Submit ad-hoc 12345 complaint ONLY after verified typed confirmation; lock SUBMISSION_UNKNOWN on ambiguity."""
        rec = execution_record(self.approvals.verify_ready_for_commit, approval_id)
        submission = hotline_submission(rec, self.portal_url)
        self.approvals.claim_for_commit(approval_id)
        try:
            if submit_fn is not None:
                receipt = submit_fn(payload=submission)
            else:
                receipt = self._commit_live_12345_submission(submission)
        except PreSubmissionError:
            self.approvals.release_commit_claim(approval_id)
            raise
        except Exception as exc:
            self.approvals.mark_unknown(
                approval_id,
                f"12345 提交过程中断或超时，待人工核实：{type(exc).__name__}: {exc}",
            )
            return {
                "ok": False,
                "status": "SUBMISSION_UNKNOWN",
                "approval_id": approval_id,
                "detail": "12345 未获明确工单号回执，已锁定防止重复提交，请先核查我的工单。",
            }

        if not adapter_receipt(receipt, submit_fn):
            self.approvals.mark_unknown(approval_id, f"未检测到明确 12345 工单号回执：{receipt}")
            return {
                "ok": False,
                "status": "SUBMISSION_UNKNOWN",
                "approval_id": approval_id,
                "detail": "未检测到明确 12345 工单号回执，已锁定防止重复提交。",
            }

        self.approvals.mark_submitted(approval_id, receipt)
        try:
            append_receipt_to_ledger(rec, receipt)
        except Exception:
            pass
        return {"ok": True, "status": "SUBMITTED", "approval_id": approval_id, "receipt": receipt}

    def _commit_live_12345_submission(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Execute controlled 12345 submission via bound prefill_spec_json or fail closed."""
        if channel_login.anonymous(payload):
            with channel_login.without_login():
                return self._submit_form(payload)
        if channel_login.check(self).get("status") != "AUTH_OK" and not self._attempt_autonomous_reauth(payload):
            raise PreSubmissionError("请先登录再提交。")
        return self._submit_form(payload)

    @staticmethod
    def _enforce_anonymous_page_state(page: Any) -> None:
        """Fail closed if an anonymous 12345 submission lands on mandatory real-name SSO or leaves an anonymous toggle unchecked."""
        cur_url = str(getattr(page, "url", "") or "").lower()
        if "tyrz.gd.gov.cn" in cur_url or "/sso/" in cur_url:
            raise PreSubmissionError("安全红线：当前 12345 页面跳转至广东省统一实名身份认证，为防匿名身份暴露已中止提交。")
        try:
            checked_ok = page.evaluate(
                """() => {
                    const kw = /(匿名|个人信息保密|不公开个人信息|对被投诉人保密|保密反映)/;
                    const labels = Array.from(document.querySelectorAll('label, .el-checkbox, .el-radio, .ant-checkbox-wrapper, .ant-radio-wrapper'));
                    let found = 0;
                    let ticked = 0;
                    for (const lb of labels) {
                        const txt = (lb.innerText || lb.textContent || '').trim();
                        if (!kw.test(txt) || txt.length > 36) continue;
                        const inp = lb.querySelector('input[type=checkbox], input[type=radio]') || (lb.htmlFor ? document.getElementById(lb.htmlFor) : null);
                        if (!inp || inp.disabled) continue;
                        found += 1;
                        if (!inp.checked) {
                            inp.click();
                        }
                        if (inp.checked) {
                            ticked += 1;
                        }
                    }
                    return { found, ticked };
                }"""
            )
            if isinstance(checked_ok, dict) and int(checked_ok.get("found") or 0) > 0 and int(checked_ok.get("ticked") or 0) == 0:
                raise PreSubmissionError("安全红线：检测到 12345 页面存在匿名/保密选项但未能成功勾选，已中止提交。")
        except PreSubmissionError:
            raise
        except Exception:
            pass

    def _submit_form(self, payload):
        is_anon = bool(channel_login.anonymous(payload))
        spec_raw = str(payload.get("prefill_spec_json") or "").strip()
        agent_goal = str(payload.get("agent_goal") or "").strip()
        if not spec_raw and agent_goal:
            return self._commit_via_web_agent(payload, agent_goal)
        if not spec_raw:
            raise PreSubmissionError(
                f"{self.display_name}实时自动提交需先绑定预填 prefill_spec_json（可用 plan-web-form 生成并缓存 L0 模板）或显式提供 agent_goal 后再执行受控递交。"
            )
        spec_path = Path(spec_raw).expanduser()
        if not spec_path.is_file():
            raise PreSubmissionError(f"12345 预填 spec 不存在：{spec_path}")
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        res = sm.run_prefill_auto_submit(
            session_mgr=self.sessions,
            spec=spec,
            approval_verified=True,
            challenge_store=self.challenges,
            isolated_session=is_anon,
            pre_submit_hook=self._enforce_anonymous_page_state if is_anon else None,
        )
        if confirmed_execution(res, spec):
            clean_receipt = execution_receipt(res)
            return {
                "confirmed": True,
                "receipt_no": clean_receipt,
                "portal_key": self.portal_key,
                "portal_url": self.portal_url,
                "final_url": res.get("final_url") or "",
                "receipt_screenshot": res.get("after_screenshot") or "",
                "submitted_at": int(time.time()),
            }
        return {
            "confirmed": False,
            "note": str(res.get("note") or "12345 提交后未检测到明确工单号回执"),
            "final_url": res.get("final_url") or "",
            "receipt_screenshot": res.get("after_screenshot") or "",
        }

    def _commit_via_web_agent(self, payload: dict[str, Any], agent_goal: str) -> dict[str, Any]:
        """Run controlled visual WebAgentRunner commit on 12345 when agent_goal is provided."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise AdapterError("当前环境未安装 Playwright，无法执行 12345 视觉代理提交") from exc
        import web_agent_runner as war

        import tempfile
        from trusted_runtime import install_public_url_guard
        is_anon = bool(channel_login.anonymous(payload))
        portal_url = str(payload.get("portal_url") or self.portal_url or "").strip()
        field_values = goal_fields(self.channel_id, payload)
        upload_map = dict(payload.get("upload_map") or {})
        chrome_bin = sm.resolve_chromium_bin()
        with self.sessions.profile_lock(self.session_key) as profile, tempfile.TemporaryDirectory(prefix="12345-anon-") as anon_dir, sync_playwright() as pw:
            eff_profile = Path(anon_dir) if is_anon else profile
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(eff_profile),
                executable_path=chrome_bin,
                headless=True,
                viewport={"width": 1280, "height": 960},
                user_agent=sm.DESKTOP_USER_AGENT,
                args=sm.DESKTOP_CHROMIUM_ARGS,
            )
            try:
                install_public_url_guard(ctx)
                if not is_anon:
                    self.sessions.restore_browser(ctx, self.session_key)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                if portal_url:
                    page.goto(portal_url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(1500)
                if is_anon:
                    self._enforce_anonymous_page_state(page)
                runner = war.WebAgentRunner(
                    session_mgr=self.sessions, channel=f"{self.session_key}_anon" if is_anon else self.session_key,
                    artifact_dir=self.sessions.artifacts_dir,
                    challenge_store=self.challenges,
                )
                res = runner.run(
                    page,
                    goal=agent_goal,
                    portal_url=portal_url,
                    field_values=field_values,
                    upload_map=upload_map,
                    allow_final_submit=True,
                    approval_id=str(payload.get("approval_id") or "verified_12345_commit"),
                    max_steps=int(payload.get("max_steps") or 14),
                    replay_distilled=bool(payload.get("replay_distilled", True)),
                )
                if not is_anon:
                    self.sessions.save_session_state(self.session_key, ctx, page.url)
            finally:
                ctx.close()
        if confirmed_execution(res) and res.get("confirmed"):
            return {
                "confirmed": True,
                "receipt_no": execution_receipt(res),
                "portal_key": self.portal_key,
                "portal_url": portal_url,
                "final_url": str(res.get("final_url") or ""),
                "receipt_screenshot": str(res.get("screenshot") or ""),
                "submitted_at": int(time.time()),
            }
        return {
            "confirmed": False,
            "not_submitted": bool(res.get("not_submitted")),
            "note": str(res.get("note") or "12345 视觉代理未检测到明确工单号回执"),
            "modal_text": str(res.get("modal_text") or ""),
            "final_url": str(res.get("final_url") or ""),
            "receipt_screenshot": str(res.get("screenshot") or ""),
        }
