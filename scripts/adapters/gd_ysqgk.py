#!/usr/bin/env python3
"""Guangdong Government Information Disclosure (广东省政府信息公开依申请系统 ysqgk.gd.gov.cn) adapter."""
from __future__ import annotations

import datetime as dt
import os
import re
import time
from typing import Any

from submission_evidence import adapter_receipt
from approval_files import execution_record, file_scope, prepared_files
import channel_login
import login_feedback
import private_trace as trace
import approval_store as aps
import legal_deadlines as ld
import session_manager as sm

from .base import (
    AdapterError,
    BaseChannelAdapter,
    append_receipt_to_ledger,
)

PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
DEFAULT_GD_YSQGK_PORTAL_URL = "https://ysqgk.gd.gov.cn/200001/query"
_UNIT_ID_RE = re.compile(r"^\d{4,12}$")


def resolve_gd_ysqgk_phone(phone: str = "", env: dict[str, str] | os._Environ[str] = os.environ) -> str:
    """Resolve the protected mobile phone number for ysqgk.gd.gov.cn SMS login."""
    candidates = (
        phone,
        env.get("GD_YSQGK_PHONE", ""),
        env.get("WOMAIL_PHONE", ""),
        env.get("PETITION_USER", ""),
        env.get("GD_SSO_USER", ""),
    )
    for raw in candidates:
        cleaned = str(raw or "").strip()
        if PHONE_RE.match(cleaned):
            return cleaned
    return ""


def _valid_list(received, rows):
    return received == {"list"} and all(_valid_application(row) for row in rows)


def _valid_application(row):
    def present(keys):
        value = next((row[k] for k in keys if row.get(k)), None)
        return type(value) in (str, int) and bool(str(value).strip())
    return isinstance(row, dict) and present(("applyNo", "sqbh", "code", "id")) and present(("statusName", "blzt", "status"))


class GdYsqgkAdapter(BaseChannelAdapter):
    """广东省政府信息公开依申请系统 (`ysqgk.gd.gov.cn`) 短信验证码登录、查件与审批提交通道."""

    channel_id = "gd_ysqgk"
    display_name = "广东省政府信息公开依申请系统"
    portal_url = DEFAULT_GD_YSQGK_PORTAL_URL
    requires_call_brief = False

    def _resolve_portal_url(self, payload: dict[str, Any] | None = None) -> str:
        """Resolve a live unit-scoped URL (`ysqgk.gd.gov.cn/<unit_id>/query`) since the bare root returns 404/error."""
        data = payload if isinstance(payload, dict) else {}
        explicit = str(data.get("portal_url") or "").strip()
        if explicit.startswith(("https://", "http://")):
            return explicit
        unit_id = str(data.get("unit_id") or "").strip()
        if _UNIT_ID_RE.match(unit_id):
            suffix = "index" if str(data.get("portal_mode") or "").strip().lower() == "apply" else "query"
            return f"https://ysqgk.gd.gov.cn/{unit_id}/{suffix}"
        env_url = os.environ.get("GD_YSQGK_PORTAL_URL", "").strip()
        if env_url.startswith(("https://", "http://")):
            return env_url
        return self.portal_url

    @property
    def login_url(self) -> str:
        return self._resolve_portal_url()

    def _is_logged_in_page(self, page: Any) -> bool:
        url = page.url.lower()
        on_login_page = (
            "login" in url
            or page.locator(
                "#phone:visible, #captcha:visible, .vericode-frame:visible, "
                "input[placeholder*='短信验证码']:visible, input[placeholder*='手机验证码']:visible"
            ).count() > 0
            or page.locator("button:has-text('获取验证码'):visible").count() > 0
        )
        has_workspace_marker = (
            page.locator("text=退出登录 >> visible=true").count() > 0
            or page.locator("text=我的申请 >> visible=true").count() > 0
            or page.locator("text=申请记录 >> visible=true").count() > 0
            or page.locator("text=处理状态 >> visible=true").count() > 0
            or page.locator("text=个人中心 >> visible=true").count() > 0
        )
        return (not on_login_page) and has_workspace_marker

    def _prepare_login_page(self, page: Any) -> None:
        for sel in (
            "a:has-text('登录'):visible",
            "button:has-text('登录'):visible",
            "text=我想查看处理状态 >> visible=true",
            "text=处理状态查询 >> visible=true",
            "text=我的申请 >> visible=true",
        ):
            loc = page.locator(sel).first
            if loc.count() > 0:
                try:
                    loc.click()
                    page.wait_for_timeout(1500)
                    return
                except Exception:
                    pass

    authenticate_with_sms_code = channel_login.login

    def _quick_login(self, run):
        import ai_page_helper as aph
        import captcha_solver
        page = run.page
        mobile = resolve_gd_ysqgk_phone(run.phone, run.site.env)
        if run.visit(self._resolve_portal_url()):
            return "persistent_profile"
        self._prepare_login_page(page)
        for tab_txt in ("短信登录", "验证码登录", "手机验证码登录", "短信验证码登录"):
            tab = page.locator(f"text={tab_txt} >> visible=true").first
            if tab.count() > 0:
                try:
                    tab.click()
                    page.wait_for_timeout(600)
                    break
                except Exception:
                    pass

        phone_inp = page.locator(
            "#phone:visible, input[placeholder*='手机']:visible, input[type='tel']:visible, "
            "input[name*='phone']:visible, input[name*='mobile']:visible"
        ).first
        run.fill(phone_inp, mobile, "phone")
        # Optional graphic captcha before sending SMS
        cap_inp = page.locator(
            "#imageCaptcha:visible, input[placeholder*='图形']:visible, input[placeholder*='图片']:visible, "
            "input[name*='imageCaptcha']:visible, input[name*='picCode']:visible, input[name*='captcha']:visible"
        ).first
        if cap_inp.count():
            image = aph.find_nearby_captcha_image(page, cap_inp, trigger_focus=False)
            run.picture(cap_inp, image, captcha_solver.CaptchaSpec(label="广东依申请公开图形验证码"))
        send_btn = page.locator(
            ".vericode-frame:visible, button:has-text('获取验证码'):visible, button:has-text('发送验证码'):visible, "
            "a:has-text('获取验证码'):visible, span:has-text('获取验证码'):visible, "
            "button:has-text('发送短信'):visible"
        ).first
        preset = run.site.env.get("GD_YSQGK_SMS_PRESET") or "gd-ysqgk-login"
        otp = run.sms(send_btn, preset)
        otp_inp = page.locator(
            "input#captcha:visible, input[placeholder*='短信']:visible, "
            "input[name*='sms']:visible, input[name*='code']:visible, input[placeholder*='验证码']:visible"
        ).first
        if otp_inp.count() and cap_inp.count():
            # Avoid refilling #imageCaptcha if generic placeholder matched first
            try:
                if otp_inp.get_attribute("id") == "imageCaptcha":
                    otp_inp = page.locator("input#captcha:visible, input[placeholder*='短信']:visible, input[placeholder*='验证码']:visible").last
            except Exception:
                pass
        run.fill(otp_inp, otp, "phone")
        submit_btn = page.locator(
            ".okBtn:visible, button:has-text('登录'):visible, button:has-text('查询'):visible, "
            "button:has-text('确定'):visible, input[type='submit']:visible"
        ).first
        run.click(submit_btn, "confirm")
        run.wait(10)
        return "sms"

    def check_session(self) -> dict[str, Any]:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return self.sessions.write_metadata(
                self.channel_id,
                status="AUTH_REQUIRED",
                auth_method="playwright_missing",
                note="当前环境未安装 Playwright",
            )
        chrome_bin = sm.resolve_chromium_bin()
        with self.sessions.profile_lock(self.channel_id) as profile, sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                executable_path=chrome_bin,
                headless=True,
                viewport={"width": 1280, "height": 860},
                user_agent=sm.DESKTOP_USER_AGENT,
                args=sm.DESKTOP_CHROMIUM_ARGS,
            )
            try:
                self.sessions.restore_browser(ctx, self.channel_id)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                resp = page.goto(self._resolve_portal_url(), wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2000)
                if self._is_logged_in_page(page):
                    self.sessions.save_session_state(self.channel_id, ctx, page.url)
                    return self.sessions.write_metadata(
                        self.channel_id,
                        status="AUTH_OK",
                        auth_method="persistent_profile",
                        note=f"{self.display_name}持久会话有效",
                    )
                if login_feedback.page_site_down(page, resp):
                    return {
                        "channel": self.channel_id,
                        "status": "SITE_DOWN",
                        "reason": "site_down",
                        "auth_method": "site_down",
                        "note": f"{self.display_name}网站暂时打不开，稍后自动重试",
                        "last_checked_at": int(time.time()),
                    }
                return self.sessions.write_metadata(
                    self.channel_id,
                    status="AUTH_REQUIRED",
                    auth_method="sms_otp",
                    note=f"{self.display_name}需要手机短信验证码登录",
                )
            finally:
                ctx.close()

    @trace.reading("list")
    def fetch_applications(self, *, limit: int = 50) -> dict[str, Any]:
        """Read-only fetch of submitted Guangdong info disclosure applications & reply status."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise AdapterError("当前环境未安装 Playwright，无法查询广东政府信息公开申请记录") from exc

        chrome_bin = sm.resolve_chromium_bin()
        raw_rows: list[dict[str, Any]] = []
        received = set()

        with self.sessions.profile_lock(self.channel_id) as profile, sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                executable_path=chrome_bin,
                headless=True,
                viewport={"width": 1280, "height": 860},
                user_agent=sm.DESKTOP_USER_AGENT,
                args=sm.DESKTOP_CHROMIUM_ARGS,
            )
            try:
                self.sessions.restore_browser(ctx, self.channel_id)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()

                def _on_resp(resp: Any) -> None:
                    if resp.status != 200:
                        return
                    if not any(k in resp.url.lower() for k in ("apply", "ysq", "list", "query", "search")):
                        return
                    try:
                        body = resp.json()
                    except Exception:
                        return
                    data = body.get("data") if isinstance(body, dict) else body
                    if isinstance(data, dict):
                        data = next((data[k] for k in ("list", "records", "rows", "data")
                                     if isinstance(data.get(k), list)), None)
                    if isinstance(data, list):
                        received.add("list")
                        raw_rows.extend(data)
                    else:
                        received.add("invalid")

                page.on("response", _on_resp)
                resp = page.goto(self._resolve_portal_url(), wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2500)
                if not self._is_logged_in_page(page):
                    if login_feedback.page_site_down(page, resp):
                        return {
                            "ok": False,
                            "status": "SITE_DOWN",
                            "reason": "site_down",
                            "channel": self.channel_id,
                            "detail": f"{self.display_name}网站暂时打不开，稍后自动重试",
                            "applications": [],
                        }
                    return {
                        "ok": False,
                        "status": "AUTH_REQUIRED",
                        "channel": self.channel_id,
                        "detail": f"{self.display_name}未登录或会话已过期，请先短信验证码登录。",
                        "applications": [],
                    }
                for nav in ("我的申请", "申请记录", "处理状态"):
                    el = page.locator(f"text={nav} >> visible=true").first
                    if el.count() > 0:
                        try:
                            el.click()
                            page.wait_for_timeout(2000)
                            break
                        except Exception:
                            pass

                apps: list[dict[str, Any]] = []
                seen: set[str] = set()
                if not _valid_list(received, raw_rows):
                    return dict(trace.unreadable(self.channel_id), applications=[])
                for row in raw_rows:
                    aid = str(row.get("applyNo") or row.get("sqbh") or row.get("code") or row.get("id") or "").strip()
                    if aid in seen:
                        continue
                    seen.add(aid)
                    apps.append(
                        {
                            "apply_no": aid,
                            "organ": str(row.get("organName") or row.get("sljg") or row.get("deptName") or "").strip(),
                            "title": str(row.get("title") or row.get("sqnr") or row.get("content") or "").strip()[:100],
                            "status": str(row.get("statusName") or row.get("blzt") or row.get("status") or "").strip(),
                            "submitted_at": str(row.get("applyTime") or row.get("sqsj") or row.get("createTime") or "").strip()[:10],
                            "replied_at": str(row.get("replyTime") or row.get("dfsj") or "").strip()[:10],
                        }
                    )
                    if len(apps) >= limit:
                        break
                self.sessions.save_session_state(self.channel_id, ctx, page.url)
            finally:
                ctx.close()

        return {
            "ok": True,
            "status": "AUTH_OK",
            "channel": self.channel_id,
            "fetched_at": int(time.time()),
            "count": len(apps),
            "applications": apps,
        }

    @staticmethod
    def summarize_application_updates(
        snapshot: dict[str, Any],
        prev_snapshot: dict[str, Any] | None = None,
        *,
        today: dt.date | None = None,
    ) -> list[dict[str, str]]:
        """Detect new replies and 20-working-day statutory deadline alerts for Guangdong info disclosure."""
        ref_day = today or dt.datetime.now(ld.TZ).date()
        prev_map = {
            str(x.get("apply_no") or ""): str(x.get("status") or "")
            for x in ((prev_snapshot or {}).get("applications") or [])
        }
        prev_stage_map = {
            str(x.get("apply_no") or ""): str(x.get("deadline_alert_stage") or "")
            for x in ((prev_snapshot or {}).get("applications") or [])
            if x.get("apply_no")
        }
        alerts: list[dict[str, Any]] = []
        for item in snapshot.get("applications") or []:
            ano = str(item.get("apply_no") or "").strip()
            organ = str(item.get("organ") or "受理机关").strip()
            title = str(item.get("title") or "政府信息公开申请").strip()[:60]
            st = str(item.get("status") or "").strip()
            sub_at = str(item.get("submitted_at") or "").strip()
            rep_at = str(item.get("replied_at") or "").strip()
            replied = any(k in st for k in ("已答复", "已办结", "完成")) or bool(rep_at)
            base_meta = {
                "apply_no": ano,
                "case_ref": ano,
                "organ": organ,
                "title": title,
                "subject": f"{organ}：{title}",
                "date": (rep_at or sub_at)[:10],
            }

            if prev_snapshot is not None and ano and prev_map.get(ano) != st:
                tag = "信息公开收到答复" if replied else "信息公开进度变更"
                alerts.append({**base_meta, "tag": tag, "summary": f"{organ} · {ano}（{title} → {st or '更新'}）"})
                if replied:
                    continue

            if not replied and len(sub_at) >= 10:
                try:
                    dl = ld.deadline_for("info_disclosure", sub_at[:10])
                    due_day = dt.date.fromisoformat(ld.stored_dates(dl)["date"])
                    left = (due_day - ref_day).days
                    if left <= 3:
                        stage = "overdue" if left < 0 else "due_soon"
                        if ano:
                            item["deadline_alert_stage"] = stage
                        prev_stage = prev_stage_map.get(ano, "") if ano else ""
                        if prev_stage == stage or (prev_stage == "overdue" and stage == "due_soon"):
                            continue
                        tag = "信息公开超20工作日未答复" if left < 0 else "信息公开20工作日答复临期"
                        alerts.append(
                            {
                                **base_meta,
                                "tag": tag,
                                "due_date": due_day.isoformat(),
                                "deadline_hint": f"20工作日法定答复期至 {due_day.isoformat()}",
                                "summary": f"{organ} · {ano or title}（申请日 {sub_at[:10]}，20工作日法定答复期至 {due_day.isoformat()}）",
                            }
                        )
                except Exception:
                    pass
        return alerts

    @staticmethod
    def _default_ysqgk_agent_goal(organ: str, summary: str) -> str:
        return (
            f"在广东省政府信息公开申请平台选择目标受理机关「{organ}」，"
            f"核对或填写实名申请人信息与所需政府信息描述（{summary[:80]}），"
            "上传已过门禁的申请附件材料，确认无误后点击最终提交并获取受理查询编号回执。"
        )

    @prepared_files
    def prepare(self, payload: dict[str, Any]) -> dict[str, Any]:
        if channel_login.anonymous(payload):
            raise AdapterError("政府信息公开申请依法要求申请人实名身份信息，不支持匿名模式。")
        organ = str(payload.get("target_organ") or payload.get("organ") or "").strip()
        summary = str(payload.get("summary") or "").strip()
        if not organ:
            raise AdapterError("广东省政府信息公开预填失败：缺少目标受理机关 target_organ")
        if not summary:
            raise AdapterError("广东省政府信息公开预填失败：缺少公开内容摘要 summary")
        payload = dict(payload)
        if not payload.get("prefill_spec_json") and not str(payload.get("agent_goal") or "").strip():
            payload["agent_goal"] = self._default_ysqgk_agent_goal(organ, summary)
        if not payload.get("upload_map"):
            all_up = [str(p) for p in [*(payload.get("docs") or []), *(payload.get("attachments") or [])] if str(p).strip()]
            if all_up:
                payload["upload_map"] = {"attachment_files": all_up}
        gate_report = self._run_gate_check(payload)
        if not gate_report["passed"]:
            raise AdapterError("硬门禁拦截，拒绝生成信息公开待批单：\n- " + "\n- ".join(gate_report["errors"]))
        record = self.approvals.create(
            channel=self.channel_id,
            target_label=f"{self.display_name} → {organ}",
            summary=summary,
            payload=payload,
            gate_report=gate_report,
            preview_screenshot=str(payload.get("preview_screenshot") or ""),
            call_brief_card=str(payload.get("call_brief_card") or ""),
        )
        return aps.prepared_result(record)

    def _commit_live_ysqgk_submission(self, approval_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Execute live government information disclosure submission via Muse WebAgentRunner."""
        import auth_challenge as ac
        import web_agent_runner as war
        from playwright.sync_api import sync_playwright
        from submission_evidence import checked_execution

        organ = str(payload.get("target_organ") or payload.get("organ") or "").strip()
        summary = str(payload.get("summary") or "").strip()
        agent_goal = str(payload.get("agent_goal") or "").strip() or self._default_ysqgk_agent_goal(organ, summary)
        target_url = self._resolve_portal_url(payload)
        field_values = {str(k): str(v) for k, v in (payload.get("field_values") or {}).items()}
        if organ and "target_organ" not in field_values:
            field_values["target_organ"] = organ
        if summary and "summary" not in field_values:
            field_values["summary"] = summary
        upload_map = {
            str(k): [str(p) for p in v]
            for k, v in (payload.get("upload_map") or {}).items()
            if isinstance(v, list)
        }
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
        chrome_bin = sm.resolve_chromium_bin()
        with self.sessions.profile_lock(self.channel_id) as profile, sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                executable_path=chrome_bin,
                headless=True,
                viewport={"width": 1366, "height": 900},
            )
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.set_default_timeout(30000)
                self.sessions.restore_browser(ctx, self.channel_id)
                page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(1800)
                result = runner.run(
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
                return checked_execution({"channel": self.channel_id}, result)
            finally:
                ctx.close()

    @channel_login.operation
    @file_scope
    def commit(self, approval_id: str, *, submit_fn=None) -> dict[str, Any]:
        rec = execution_record(self.approvals.claim_for_commit, approval_id)
        payload = rec["payload"]
        if channel_login.anonymous(payload):
            self.approvals.release_commit_claim(approval_id, reason="anonymous_not_supported")
            raise AdapterError("安全红线：政府信息公开不支持匿名模式，已拦截提交。")
        try:
            if submit_fn is not None:
                receipt = submit_fn(payload=payload)
            else:
                receipt = self._commit_live_ysqgk_submission(approval_id, payload)
        except Exception as exc:
            self.approvals.mark_unknown(
                approval_id,
                f"政府信息公开提交过程中断或超时，结果待人工核实：{type(exc).__name__}: {exc}",
            )
            return {
                "ok": False,
                "status": "SUBMISSION_UNKNOWN",
                "approval_id": approval_id,
                "detail": "提交结果未获平台明确回执，已锁定防止重复提交，请先登录依申请公开平台核查。",
            }
        if isinstance(receipt, dict) and receipt.get("status") == "NEEDS_USER_INPUT":
            detail = str(receipt.get("note") or "提交前网站校验未通过或弹出待确认项（确认尚未提交）")
            self.approvals.mark_needs_input(approval_id, detail, receipt=receipt)
            return {"ok": False, "status": "NEEDS_USER_INPUT", "approval_id": approval_id, "detail": detail, "receipt": receipt}
        if not adapter_receipt(receipt, submit_fn):
            self.approvals.mark_unknown(approval_id, f"未检测到明确受理编号回执：{receipt}")
            return {"ok": False, "status": "SUBMISSION_UNKNOWN", "approval_id": approval_id}
        self.approvals.mark_submitted(approval_id, receipt)
        try:
            append_receipt_to_ledger(rec, receipt)
        except Exception:
            pass
        return {"ok": True, "status": "SUBMITTED", "approval_id": approval_id, "receipt": receipt}
