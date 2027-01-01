#!/usr/bin/env python3
"""National 12315 (全国 12315 平台) channel adapter.

Responsibilities:
  - Protected username/password authentication via `P12315_USER` / `P12315_PWD`
    (from chmod-600 `bot.env`; never logged, printed, or persisted in plaintext).
  - Persistent Playwright profile + cookie state reuse across runs.
  - Strict human-verification boundary: if the portal presents a slider, CAPTCHA,
    or SMS verification challenge, pauses cleanly and hands off to Plan 1A live
    takeover (`session_manager.py`) rather than attempting to bypass bot checks.
  - Read-only progress fetching for 「我的投诉」/「我的举报」 with delta alerts.
  - Hard pre-submit gate (`gate_check` + `ApprovalStore` numbered confirmation)
    and anti-duplicate `SUBMISSION_UNKNOWN` locking on ambiguous outcomes.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Mapping

from approval_web_payload import goal_fields
from submission_evidence import adapter_receipt, confirmed_execution, execution_receipt
from approval_files import execution_record, file_scope, prepared_files
import channel_login
import login_feedback
import ai_page_helper as aph
import captcha_solver
import slider_solver
from quick_login import Incomplete
import private_trace as trace
import page_lists
import portal_lists
import consumer_lists
from consumer_lists import list_rows, parse_12315_list_case_payload, repair_windows1252_utf8_mojibake
import approval_store as aps
import auth_challenge as ac
from autonomy_submission import report_submission
import lead_12315_router as l12315
import session_manager as sm

from .base import (
    PreSubmissionError,
    AdapterError,
    BaseChannelAdapter,
    append_receipt_to_ledger,
)

DEFAULT_12315_PORTAL_URL = "https://www.12315.cn/"
DEFAULT_12315_LOGIN_URL = "https://www.12315.cn/cuser/"
DEFAULT_12315_MY_CASES_URL = "https://www.12315.cn/cuser/portal/"
DEFAULT_12315_MY_REPORTS_URL = "https://www.12315.cn/cuser/portal/"


def resolve_12315_credentials(
    env: Mapping[str, str] = os.environ,
) -> tuple[str | None, str | None]:
    """Return (username, password) from P12315_USER / P12315_PWD only when both are non-empty.

    Username is stripped; password is preserved verbatim to support edge whitespace.
    """
    user = (env.get("P12315_USER") or "").strip()
    pwd = env.get("P12315_PWD") or ""
    if user and pwd:
        return user, pwd
    return None, None


class Consumer12315Adapter(BaseChannelAdapter):
    """全国 12315 平台 (`www.12315.cn`) persistent-profile, progress-check & gated-submit adapter."""

    channel_id = "12315"
    display_name = "全国 12315 平台"
    portal_url = DEFAULT_12315_PORTAL_URL
    login_url = DEFAULT_12315_LOGIN_URL
    my_cases_url = DEFAULT_12315_MY_CASES_URL
    my_reports_url = DEFAULT_12315_MY_REPORTS_URL
    requires_call_brief = False

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        custom_url = os.environ.get("P12315_PORTAL_URL", "").strip()
        if custom_url:
            self.portal_url = custom_url

    def login_takeover(
        self,
        *,
        ttl_seconds: int = 300,
        on_ready_fn=None,
        on_qr_fn=None,
        allow_web_takeover: bool = True,
    ) -> dict[str, Any]:
        """Open the 12315 login page directly (not the public homepage) during Plan 1A takeover."""
        return sm.run_playwright_takeover(
            session_mgr=self.sessions,
            channel=self.channel_id,
            portal_url=self.login_url,
            is_logged_in_fn=self._is_logged_in_page,
            before_capture_fn=self._prepare_login_page,
            on_ready_fn=on_ready_fn,
            on_qr_fn=on_qr_fn,
            ttl_seconds=ttl_seconds,
            allow_web_takeover=allow_web_takeover,
        )

    def _is_logged_in_page(self, page: Any) -> bool:
        url = (getattr(page, "url", "") or "").lower()
        on_login = (
            "/login" in url
            or "signin" in url
            or page.locator("input[type='password'] >> visible=true").count() > 0
        )
        has_user_marker = (
            page.locator("text=退出").count() > 0
            or page.locator("text=我的投诉").count() > 0
            or page.locator("text=我的举报").count() > 0
            or page.locator("text=个人中心").count() > 0
            or page.locator("text=我的办件").count() > 0
        )
        return (not on_login) and has_user_marker

    @staticmethod
    def summarize_12315_updates(
        snapshot: dict[str, Any],
        prev_snapshot: dict[str, Any] | None = None,
    ) -> list[dict[str, str]]:
        """Identify actionable 12315 complaint/report status changes without noisy duplicates."""
        alerts: list[dict[str, str]] = []
        previous = consumer_lists.merge(snapshot, prev_snapshot)
        action_keywords = ("不予受理", "不予立案", "补正", "补充", "终止调解", "调解失败", "已办结", "结案", "已立案", "已受理", "反馈")
        for item in snapshot.get("cases") or []:
            cid = str(item.get("case_no") or item.get("id") or "")
            st = repair_windows1252_utf8_mojibake(str(item.get("status") or "").strip())
            ent = repair_windows1252_utf8_mojibake(str(item.get("enterprise") or item.get("title") or "被投诉企业").strip())
            kind_label = "举报" if str(item.get("kind") or "") == "report" else "投诉"
            reply = repair_windows1252_utf8_mojibake(str(item.get("reply_summary") or "").strip())
            old = previous(item)
            changed = (prev_snapshot is not None) and old != st
            urgent = any(k in st for k in ("不予受理", "不予立案", "补正", "补充", "终止调解", "调解失败"))
            notable = any(k in st for k in action_keywords)
            if (old is None and consumer_lists.stale(item)) or not notable:
                continue
            if changed or (prev_snapshot is None and urgent):
                tag = f"12315{kind_label}需关注" if urgent else f"12315{kind_label}进度更新"
                extra = f" · 反馈：{reply[:60]}" if reply else ""
                ref = f"（单号 {cid}）" if cid else ""
                alerts.append({"tag": tag, "case_no": cid, "subject": ent, "summary": f"{ent}{ref} 状态：{st or '更新'}{extra}"})
        return alerts

    def check_session(self) -> dict[str, Any]:
        """Probe persistent 12315 login state without mutating credentials or submitting forms."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return self.sessions.write_metadata(
                self.channel_id,
                status="AUTH_REQUIRED",
                auth_method="password_or_1a_takeover",
                note="当前环境未安装 Playwright，无法探测全国 12315 会话状态",
            )

        chrome_bin = sm.resolve_chromium_bin()
        with self.sessions.profile_lock(self.channel_id) as profile, sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                executable_path=chrome_bin,
                headless=True,
                viewport={"width": 1366, "height": 900},
                user_agent=sm.DESKTOP_USER_AGENT,
                args=sm.DESKTOP_CHROMIUM_ARGS,
            )
            try:
                landing = self.sessions.restore_browser(ctx, self.channel_id)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                resp = page.goto(landing or self.my_cases_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2500)
                if self._is_logged_in_page(page):
                    self.sessions.save_session_state(self.channel_id, ctx, page.url)
                    try:
                        self.sessions.save_browser_storage(ctx, page, self.channel_id)
                    except Exception:
                        pass
                    return self.sessions.write_metadata(
                        self.channel_id,
                        status="AUTH_OK",
                        auth_method="persistent_profile",
                        note="全国 12315 持久化会话有效",
                    )
                if login_feedback.page_site_down(page, resp):
                    return {
                        "channel": self.channel_id,
                        "status": "SITE_DOWN",
                        "reason": "site_down",
                        "auth_method": "site_down",
                        "note": "全国 12315 网站暂时打不开，稍后自动重试",
                        "last_checked_at": int(time.time()),
                    }
                shot = self.sessions.artifact_path(self.channel_id, "login_required")
                page.screenshot(path=str(shot), full_page=False)
                meta = self.sessions.write_metadata(
                    self.channel_id,
                    status="AUTH_REQUIRED",
                    auth_method="password_or_1a_takeover",
                    note="全国 12315 需要账号密码登录（若遇滑块/人机校验自动转 1A 接管）",
                )
                meta["screenshot"] = str(shot)
                return meta
            finally:
                ctx.close()

    authenticate_with_password = channel_login.login

    @staticmethod
    def _locate_captcha_image(page: Any, cap_inp: Any) -> Any | None:
        """Focus `#code` to trigger 12315 lazy-loaded `#cimg` and reject footer `data:image/` badges."""
        explicit = (
            "#cimg:visible",
            "a.code img:visible",
            "img[src*='/cuser/password/image' i]:visible",
        )
        loc = aph.find_nearby_captcha_image(
            page,
            cap_inp,
            extra_selectors=explicit,
            trigger_focus=True,
            wait_ms=600,
        )
        if loc is not None:
            return loc
        # Retry briefly in case `/cuser/password/image` finishes loading slightly after focus
        for _ in range(3):
            try:
                page.wait_for_timeout(500)
            except Exception:
                break
            loc = aph.find_nearby_captcha_image(
                page,
                cap_inp,
                extra_selectors=explicit,
                trigger_focus=False,
                wait_ms=0,
            )
            if loc is not None:
                return loc
        return None

    @staticmethod
    def _detect_human_challenge(page: Any) -> bool:
        """Detect slider, graphic verification, or SMS challenge requiring Plan 1A human takeover."""
        markers = (
            "text=拖动滑块",
            "text=请完成安全验证",
            "text=滑动验证",
            "text=图形验证码",
            "text=短信验证码",
            "text=获取验证码",
            "text=向右滑动",
            ".nc_iconfont",
            ".geetest_holder",
            ".yidun_slider",
        )
        for sel in markers:
            try:
                if page.locator(sel).count() > 0:
                    return True
            except Exception:
                continue
        return False

    @staticmethod
    def _password_tab(page):
        # Switch to password login tab if present
        for tab_sel in ("#wechat_backNormalLogin:visible", "text=密码登录", "text=账号密码登录", "text=用户名登录"):
            tab = page.locator(tab_sel).first
            if tab.count() > 0:
                try:
                    tab.click(timeout=2000)
                    page.wait_for_timeout(500)
                    break
                except Exception:
                    pass

    def _quick_login(self, run):
        page = run.page
        if run.visit(self.login_url):
            return "persistent_profile"
        self._password_tab(page)
        user_input, _ = aph.smart_locate(
            page,
            channel=self.channel_id,
            field_key="login_account",
            description="全国 12315 用户名或手机号输入框",
            selectors=[
                "input[name='userCode']:visible",
                "input[placeholder*='用户名']:visible",
                "input[placeholder*='手机']:visible",
                "input[placeholder*='账号']:visible",
                "input[name*='user']:visible",
            ],
        )
        pwd_input, _ = aph.smart_locate(
            page,
            channel=self.channel_id,
            field_key="login_password",
            description="全国 12315 登录密码输入框",
            selectors=[
                "input[name='passwd']:visible",
                "input[type='password']:visible",
            ],
        )
        run.password(user_input, pwd_input)
        # Trigger lazy-loaded `#cimg` via `#code` focus and reject footer badges
        cap_inp = page.locator(
            "#code:visible, input[placeholder*='验证码']:visible, "
            "input[name*='captcha' i]:visible, input[name*='verify' i]:visible"
        ).first
        if cap_inp.count():
            run.picture(cap_inp, self._locate_captcha_image(page, cap_inp),
                        captcha_solver.CaptchaSpec(label="全国 12315 登录图形验证码"))
        slider = slider_solver.solve_slider(page, session_mgr=self.sessions, channel=self.channel_id)
        if slider.get("status") not in {"no_slider", "solved"} and self._detect_human_challenge(page):
            raise Incomplete("challenge")
        login_btn, _ = aph.smart_locate(
            page,
            channel=self.channel_id,
            field_key="login_submit_btn",
            description="全国 12315 登录提交按钮",
            selectors=[
                "#loginSubmit:visible",
                "a.btn:has-text('登录'):visible",
                "button:has-text('登录'):visible",
                "input[type='submit']:visible",
            ],
        )
        run.click(login_btn, "password")
        run.wait(10, 500)
        return "password"

    def _unread(self, page, received, response, kind, captured):
        failure = portal_lists.failure(self, page, received - {"partial"}, response)
        return failure and page_lists.rescue(self, page, kind, failure, captured, received)

    @staticmethod
    def _read_list(resp, kind):
        body = portal_lists.payload(resp)
        if not isinstance(body, (dict, list)):
            # Companion count/flag endpoints (e.g. returning plain JSON `1`) are not case lists.
            return None
        rows = list_rows(body)
        parsed = parse_12315_list_case_payload(body, default_kind=kind, resp_url=resp.url)
        if rows is None:
            trace.shape("12315", "missing_key", body)
            raise portal_lists.ListError("missing_key")
        if len(rows) != len(parsed) or any(not r["case_no"] or not r["status"] for r in parsed):
            trace.shape("12315", "invalid_row", body)
            raise portal_lists.ListError("invalid_row")
        return parsed

    @trace.reading("list")
    def fetch_cases(self, *, limit: int = 20) -> dict[str, Any]:
        """Read-only fetch of 12315 「我的投诉」 & 「我的举报」 using the authenticated persistent profile."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise AdapterError("当前环境未安装 Playwright，无法查询全国 12315 办件进度") from exc

        chrome_bin = sm.resolve_chromium_bin()
        captured: list[dict[str, Any]] = []
        with self.sessions.profile_lock(self.channel_id) as profile, sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                executable_path=chrome_bin,
                headless=True,
                viewport={"width": 1366, "height": 900},
                user_agent=sm.DESKTOP_USER_AGENT,
                args=sm.DESKTOP_CHROMIUM_ARGS,
            )
            try:
                self.sessions.restore_browser(ctx, self.channel_id)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()

                active_kind = ["complaint"]

                received = set()
                def _on_resp(resp: Any) -> None:
                    portal_lists.receive(resp, active_kind[0], self._read_list, captured, received, "12315.cn", "listcase")

                page.on("response", _on_resp)
                response = page.goto(self.my_cases_url, wait_until="domcontentloaded",
                                     timeout=portal_lists.milliseconds(30))
                trace.await_page(page, lambda: bool(received - {"missing_key"}), ticks=60)
                if failure := self._unread(page, received, response, "complaint", captured):
                    return failure

                # Also inspect the reports tab inside /cuser/portal/ so report cases are always fetched
                reports_nav = page.locator(
                    "a[href*='jbxx']:visible, a:has-text('我的举报'):visible, li:has-text('我的举报'):visible"
                ).first
                active_kind[0] = "report"
                try:
                    if reports_nav.count() > 0:
                        reports_nav.click(timeout=portal_lists.milliseconds(5))
                    elif self.my_reports_url != self.my_cases_url:
                        response = page.goto(self.my_reports_url, wait_until="domcontentloaded",
                                             timeout=portal_lists.milliseconds(20))
                    trace.await_page(page, lambda: bool(received - {"complaint", "missing_key", "partial"}), ticks=60)
                except Exception as exc:
                    received.add("timeout" if type(exc).__name__ == "TimeoutError" else "navigation")
                if received <= {"complaint", "missing_key", "partial"}:
                    received.add("missing_response")
                if failure := self._unread(page, received, response, "report", captured):
                    return failure

                self.sessions.save_session_state(self.channel_id, ctx, page.url)
                try:
                    self.sessions.save_browser_storage(ctx, page, self.channel_id)
                except Exception:
                    pass
                deduped = consumer_lists.unique(captured)[:limit]
                self.sessions.write_metadata(
                    self.channel_id,
                    status="AUTH_OK",
                    auth_method="persistent_profile",
                    note=f"全国 12315 持久化会话有效（已拉取投诉/举报 {len(deduped)} 件）",
                )
                return {
                    "ok": True,
                    "status": "AUTH_OK",
                    "channel": self.channel_id,
                    "count": len(deduped),
                    "cases": deduped,
                    "partial": "partial" in received,
                }
            finally:
                ctx.close()

    @prepared_files
    def prepare(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Validate 12315 complaint/report payload via gate_check and create a PENDING approval card."""
        enterprise = str(
            payload.get("target_enterprise") or payload.get("target_subject") or payload.get("target_organ") or ""
        ).strip()
        summary = str(payload.get("summary") or "").strip()
        kind_raw = str(payload.get("kind") or "complaint").strip().lower()
        kind = "report" if kind_raw in {"report", "举报", "jubao"} else "complaint"
        kind_label = "举报" if kind == "report" else "投诉"

        if not enterprise:
            raise AdapterError("12315 预填失败：缺少被投诉/举报企业名称 target_enterprise")
        if not summary:
            raise AdapterError("12315 预填失败：缺少核心事实与诉求摘要 summary")

        enriched = dict(payload)
        enriched["kind"] = kind
        enriched["target_enterprise"] = enterprise
        enriched["portal_url"] = self.portal_url

        if kind == "report" and bool(payload.get("enforce_samr_jurisdiction", False)):
            cls = l12315.classify_report_payload(enriched)
            if not cls.get("samr_eligible"):
                raise AdapterError(f"12315 管辖硬门禁拦截：{cls.get('blocked_reason') or '不属于市场监督管理部门法定管辖范围'}")
            enriched["samr_jurisdiction"] = cls

        gate_report = self._run_gate_check(enriched)
        if not gate_report["passed"]:
            raise AdapterError("12315 硬门禁拦截，拒绝生成待批单：\n- " + "\n- ".join(gate_report["errors"]))

        record = self.approvals.create(
            channel=self.channel_id,
            target_label=f"{self.display_name}（{kind_label}） → {enterprise}",
            summary=summary,
            payload=enriched,
            gate_report=gate_report,
            preview_screenshot=str(payload.get("preview_screenshot") or ""),
            call_brief_card=str(payload.get("call_brief_card") or ""),
        )
        return aps.prepared_result(record, kind=kind, portal_url=self.portal_url)

    @channel_login.operation
    @file_scope
    def commit(self, approval_id: str, *, submit_fn=None, writeback_fn=None) -> dict[str, Any]:
        """Submit 12315 complaint/report ONLY after verified approval; lock SUBMISSION_UNKNOWN on ambiguity."""
        rec = execution_record(self.approvals.verify_ready_for_commit, approval_id)
        payload = rec["payload"]
        submission = report_submission(rec, self.portal_url)
        self.approvals.claim_for_commit(approval_id)
        try:
            if submit_fn is not None:
                receipt = submit_fn(payload=submission)
            else:
                receipt = self._commit_live_12315_submission(submission)
        except PreSubmissionError:
            self.approvals.release_commit_claim(approval_id)
            raise
        except Exception as exc:
            self.approvals.mark_unknown(
                approval_id,
                f"12315 提交过程中断或超时，结果待人工核实：{type(exc).__name__}: {exc}",
            )
            return {
                "ok": False,
                "status": "SUBMISSION_UNKNOWN",
                "approval_id": approval_id,
                "detail": "12315 未获明确受理单号回执，已锁定防止重复提交，请先核查「我的投诉/我的举报」。",
            }

        if not adapter_receipt(receipt, submit_fn):
            self.approvals.mark_unknown(approval_id, f"未检测到明确 12315 受理单号回执：{receipt}")
            return {
                "ok": False,
                "status": "SUBMISSION_UNKNOWN",
                "approval_id": approval_id,
                "detail": "未检测到明确 12315 受理单号回执，已锁定防止重复提交。",
            }

        self.approvals.mark_submitted(approval_id, receipt)
        try:
            append_receipt_to_ledger(rec, receipt)
        except Exception:
            pass

        lead_writeback: dict[str, Any] | None = None
        src_repo = str(payload.get("source_repo") or "").strip()
        src_issue = payload.get("source_issue_number")
        if src_repo and src_issue is not None:
            ref_no = str(receipt.get("receipt_no") or receipt.get("case_no") or receipt.get("query_code") or "已提交")
            try:
                l12315.record_local_reported_lead(f"{src_repo}#{int(src_issue)}", ref_no)
            except Exception:
                pass
            allow_ext_writeback = os.environ.get("TRAVEL_LEAD_WRITEBACK", "").strip().lower() in {
                "1", "true", "on", "yes"
            }
            if writeback_fn is not None or allow_ext_writeback:
                wb = writeback_fn or l12315.writeback_reported_lead
                try:
                    lead_writeback = wb(src_repo, int(src_issue), ref_no)
                except Exception as exc:
                    lead_writeback = {"ok": False, "error": str(exc)}
            else:
                lead_writeback = {
                    "ok": True,
                    "mode": "local_only",
                    "lead_key": f"{src_repo}#{int(src_issue)}",
                    "receipt_ref": ref_no,
                }

        out: dict[str, Any] = {"ok": True, "status": "SUBMITTED", "approval_id": approval_id, "receipt": receipt}
        if lead_writeback is not None:
            out["lead_writeback"] = lead_writeback
        return out

    def _commit_live_12315_submission(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Execute controlled 12315 submission via bound prefill_spec_json or fail closed."""
        meta = channel_login.check(self)
        if meta.get("status") != "AUTH_OK":
            try:
                auth_res = self.authenticate_with_password(allow_human_fallback=False)
                if isinstance(auth_res, dict) and auth_res.get("status") == "AUTH_OK":
                    meta = auth_res
            except Exception:
                pass
        if meta.get("status") != "AUTH_OK":
            raise PreSubmissionError(f"全国 12315 会话未就绪（{meta.get('status')}），请先完成登录验证后再提交")
        spec_raw = str(payload.get("prefill_spec_json") or "").strip()
        agent_goal = str(payload.get("agent_goal") or "").strip()
        if not spec_raw and agent_goal:
            return self._commit_via_web_agent(payload, agent_goal)
        if not spec_raw:
            raise PreSubmissionError(
                "全国 12315 实时表单提交需先绑定预填 prefill_spec_json 或显式提供 agent_goal（完成企业主体定位与管辖校验）后再执行受控提交。"
            )
        spec_path = Path(spec_raw).expanduser()
        if not spec_path.is_file():
            raise PreSubmissionError(f"12315 预填 spec 不存在：{spec_path}")
        import auth_challenge as ac
        import session_manager as sm

        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        res = sm.run_prefill_auto_submit(
            session_mgr=self.sessions,
            spec=spec,
            approval_verified=True,
            challenge_store=ac.AuthChallengeStore(),
        )
        if confirmed_execution(res, spec):
            clean_receipt = execution_receipt(res)
            return {
                "confirmed": True,
                "receipt_no": clean_receipt,
                "final_url": res.get("final_url") or "",
                "receipt_screenshot": res.get("after_screenshot") or "",
                "submitted_at": int(time.time()),
            }
        return {
            "confirmed": False,
            "note": str(res.get("note") or "12315 提交后未检测到明确受理回执"),
            "final_url": res.get("final_url") or "",
            "receipt_screenshot": res.get("after_screenshot") or "",
        }

    def _commit_via_web_agent(self, payload: dict[str, Any], agent_goal: str) -> dict[str, Any]:
        """Run controlled visual WebAgentRunner commit on 12315 when agent_goal is provided."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise AdapterError("当前环境未安装 Playwright，无法执行 12315 视觉代理提交") from exc
        import auth_challenge as ac
        import session_manager as sm
        import web_agent_runner as war

        portal_url = str(payload.get("portal_url") or self.portal_url or "").strip()
        field_values = goal_fields(self.channel_id, payload)
        upload_map = dict(payload.get("upload_map") or {})
        chrome_bin = sm.resolve_chromium_bin()
        with self.sessions.profile_lock(self.channel_id) as profile, sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                executable_path=chrome_bin,
                headless=True,
                viewport={"width": 1280, "height": 960},
                user_agent=sm.DESKTOP_USER_AGENT,
                args=sm.DESKTOP_CHROMIUM_ARGS,
            )
            try:
                self.sessions.restore_browser(ctx, self.channel_id)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                if portal_url:
                    page.goto(portal_url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(1500)
                runner = war.WebAgentRunner(
                    session_mgr=self.sessions, channel=self.channel_id,
                    artifact_dir=self.sessions.artifacts_dir,
                    challenge_store=ac.AuthChallengeStore(),
                )
                res = runner.run(
                    page,
                    goal=agent_goal,
                    portal_url=portal_url,
                    field_values=field_values,
                    upload_map=upload_map,
                    allow_final_submit=True,
                    approval_id=str(payload.get("approval_id") or "verified_12315_commit"),
                    max_steps=int(payload.get("max_steps") or 14),
                    replay_distilled=bool(payload.get("replay_distilled", True)),
                )
                self.sessions.save_session_state(self.channel_id, ctx, page.url)
            finally:
                ctx.close()
        if confirmed_execution(res) and res.get("confirmed"):
            return {
                "confirmed": True,
                "receipt_no": execution_receipt(res),
                "final_url": str(res.get("final_url") or ""),
                "receipt_screenshot": str(res.get("screenshot") or ""),
                "submitted_at": int(time.time()),
            }
        return {
            "confirmed": False,
            "not_submitted": bool(res.get("not_submitted")),
            "note": str(res.get("note") or "12315 视觉代理未检测到明确受理回执"),
            "modal_text": str(res.get("modal_text") or ""),
            "final_url": str(res.get("final_url") or ""),
            "receipt_screenshot": str(res.get("screenshot") or ""),
        }
