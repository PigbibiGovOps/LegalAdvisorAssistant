#!/usr/bin/env python3
"""Universal web portal adapter for unseen or custom government/service portals.

Supports two verified commit modes after owner 4-digit ApprovalStore confirmation:
  1. Spec-backed submit with seamless L2 self-healing: when `payload` carries a `prefill_spec`
     (dict) or `prefill_spec_json` (file path), executes via `session_manager.run_prefill_auto_submit`
     with `approval_verified=True` and automatic `WebAgentRunner` fallback on unexpected modals.
  2. Goal-driven universal visual Web Agent: when `payload` carries `agent_goal` (zero hardcoded
     CSS selectors required!), runs `WebAgentRunner` with `allow_final_submit=True` bound to the
     verified `approval_id`, supporting live Telegram pause-resume and automatic playbook distillation.
"""
from __future__ import annotations

from submission_evidence import confirmed_execution, execution_receipt
from approval_web_payload import bound_spec, has_submit, validate_spec_host
import os
import time
from pathlib import Path
from typing import Any, Callable

from approval_files import execution_record, file_scope, prepared_files
import approval_store as aps
import auth_challenge as ac
import session_manager as sm

from .base import AdapterError, BaseChannelAdapter, append_receipt_to_ledger


def _confirmed_execution(result, spec, channel=""):
    submitted = (result.get("confirmed") or result.get("submitted")
                 or result.get("status") in {"SUBMITTED", "SUBMITTED_VIA_SMS"})
    return bool(submitted and confirmed_execution(result, spec, channel=channel))


def _make_optional_tg_notifiers() -> tuple[Callable[[Path, str], None] | None, Callable[[str], None] | None]:
    tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    cid = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not tok or not cid:
        return None, None
    try:
        import tg_client as tg

        def _photo(path: Path, caption: str) -> None:
            tg.tg_send_photo(tok, cid, path, caption)

        def _text(msg: str) -> None:
            tg.tg_send_text(tok, cid, msg)

        return _photo, _text
    except Exception:
        return None, None


class WebPortalAdapter(BaseChannelAdapter):
    """Universal adapter for arbitrary web portals (`web_portal`, `12309`, `12388`, `12389`, `judicial`, `regulatory`, or any unseen channel)."""

    channel_id = "web_portal"
    display_name = "通用政务与服务网站"

    _DISPLAY_NAMES: dict[str, str] = {
        "web_portal": "通用政务与服务网站",
        "12309": "12309中国检察网",
        "12388": "12388纪检监察举报",
        "12389": "12389公安督察举报",
        "judicial": "司法行政与行政复议网申",
        "regulatory": "行业监管线上平台",
    }

    def __init__(
        self,
        *,
        channel_id: str = "web_portal",
        session_key: str = "",
        approval_store: aps.ApprovalStore | None = None,
        session_mgr: sm.SessionManager | None = None,
    ) -> None:
        super().__init__(approval_store=approval_store, session_mgr=session_mgr)
        self.channel_id = channel_id or "web_portal"
        self.session_key = session_key or self.channel_id
        self.display_name = self._DISPLAY_NAMES.get(self.channel_id, self.display_name)

    def check_session(self) -> dict[str, Any]:
        return {
            "channel": self.channel_id,
            "status": "AUTH_OK",
            "auth_method": "browser_mcp_or_profile",
            "note": "通用网页渠道由浏览器持久会话或 Playwright MCP 按站点实时维持登录态",
            "last_checked_at": int(time.time()),
        }

    @staticmethod
    def _bound_spec(payload: dict[str, Any]) -> Any:
        try:
            return bound_spec(payload, strict=True)
        except aps.ApprovalError as exc:
            raise AdapterError(str(exc)) from exc

    _has_submit = staticmethod(has_submit)

    @classmethod
    def validate_submission(cls, payload: dict[str, Any], *, channel: str = "") -> None:
        from autonomy_submission import is_gov_portal_business_payload
        try:
            validate_spec_host(payload)
        except aps.ApprovalError as exc:
            raise AdapterError(str(exc)) from exc
        eff_channel = str(channel or cls.channel_id or "").strip()
        if (
            not cls._has_submit(cls._bound_spec(payload))
            and not str(payload.get("agent_goal") or "").strip()
            and not is_gov_portal_business_payload(payload, channel=eff_channel)
        ):
            raise AdapterError("请提供 agent_goal 或绑定含提交步骤的预填方案")

    @prepared_files
    def prepare(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.validate_submission(payload, channel=self.channel_id)
        report = self._run_gate_check(payload)
        if not report["passed"]:
            raise AdapterError("硬门禁未通过：\n- " + "\n- ".join(report["errors"]))

        target_label = str(payload.get("target_organ") or payload.get("portal_url") or self.display_name)
        summary = str(payload.get("summary") or f"通用网页提交：{target_label}")
        record = self.approvals.create(
            channel=self.channel_id,
            target_label=target_label,
            summary=summary,
            payload=payload,
            gate_report=report,
            preview_screenshot=str(payload.get("preview_screenshot") or ""),
            call_brief_card=str(payload.get("call_brief_card") or ""),
        )
        return aps.prepared_result(record)

    def _run_goal_agent_commit(
        self,
        *,
        approval_id: str,
        payload: dict[str, Any],
        portal_url: str,
        agent_runner_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Drive an unseen portal end-to-end using visual WebAgentRunner with verified approval token."""
        import web_agent_runner as war

        session_key = str(payload.get("session_key") or self.session_key)
        if portal_url and self.channel_id == "web_portal":
            from login_sites import profile
            session_key = profile(portal_url, session_key)
        goal = str(payload.get("agent_goal") or payload.get("summary") or f"完成 {self.display_name} 表单提交并核验回执")
        field_values = {str(k): str(v) for k, v in (payload.get("field_values") or {}).items()}
        upload_map = {
            str(k): [str(p) for p in v]
            for k, v in (payload.get("upload_map") or {}).items()
            if isinstance(v, list)
        }
        send_photo, send_text = _make_optional_tg_notifiers()
        if agent_runner_fn is not None:
            return agent_runner_fn(
                channel=session_key,
                portal_url=portal_url,
                goal=goal,
                field_values=field_values,
                upload_map=upload_map,
                approval_id=approval_id,
            )

        from playwright.sync_api import sync_playwright

        if not portal_url:
            raise AdapterError("缺少登录地址。")
        from trusted_runtime import install_public_url_guard, validate_public_portal_url
        try:
            validate_public_portal_url(portal_url)
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        runner = war.WebAgentRunner(
            session_mgr=self.sessions, channel=session_key, require_receipt=self.channel_id == "petition",
            artifact_dir=self.sessions.artifacts_dir,
            challenge_store=ac.AuthChallengeStore(),
            notify_photo_fn=send_photo,
            notify_text_fn=send_text,
        )
        chrome_bin = sm.resolve_chromium_bin()
        with self.sessions.profile_lock(session_key) as profile, sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                executable_path=chrome_bin,
                headless=True,
                user_agent=sm.DESKTOP_USER_AGENT,
                args=sm.DESKTOP_CHROMIUM_ARGS,
                viewport={"width": 1366, "height": 900},
            )
            try:
                install_public_url_guard(ctx)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.set_default_timeout(30000)
                self.sessions.restore_browser(ctx, session_key)
                if portal_url:
                    page.goto(portal_url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(1500)
                    from login_permissions import official, origin
                    if official(origin(portal_url)):
                        try:
                            import channel_login
                            channel_login.ensure_page(self, page, portal_url)
                        except Exception:
                            pass
                return runner.run(
                    page,
                    goal=goal,
                    portal_url=portal_url,
                    field_values=field_values,
                    upload_map=upload_map,
                    allow_final_submit=True,
                    approval_id=approval_id,
                    max_steps=int(payload.get("max_steps") or 14),
                    replay_distilled=bool(payload.get("replay_distilled", True)),
                )
            finally:
                ctx.close()

    def _resolve_commit_target(self, rec: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None, str, bool]:
        from autonomy_submission import DEFAULT_OFFICIAL_PORTAL_URLS, gov_portal_submission, is_gov_portal_business_payload
        payload = rec.get("payload") or {}
        if rec.get("approved_by") == "autonomy:B" or (
            is_gov_portal_business_payload(payload, channel=self.channel_id)
            and not self._has_submit(self._bound_spec(payload))
            and not str(payload.get("agent_goal") or "").strip()
        ):
            payload = gov_portal_submission(rec)
        spec = self._bound_spec(payload)
        portal_url = str(
            payload.get("portal_url")
            or (spec.get("portal_url") or spec.get("url") if isinstance(spec, dict) else "")
            or DEFAULT_OFFICIAL_PORTAL_URLS.get(self.channel_id, "")
            or ""
        )
        return payload, spec, portal_url, self._has_submit(spec)

    @file_scope
    def commit(
        self,
        approval_id: str,
        *,
        agent_runner_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        rec = execution_record(self.approvals.verify_ready_for_commit, approval_id)
        payload, spec, portal_url, has_spec_submit = self._resolve_commit_target(rec)
        if not has_spec_submit and not str(payload.get("agent_goal") or "").strip():
            self.approvals.cancel(approval_id, reason="这份需要重新准备")
            raise AdapterError("这份需要重新准备")

        rec = execution_record(self.approvals.claim_for_commit, approval_id)
        try:
            if has_spec_submit and isinstance(spec, dict):
                # Path A: declarative prefill_spec + automatic L2 WebAgentRunner self-healing
                norm_spec = dict(spec, petition_receipt_required=self.channel_id == "petition")
                if not norm_spec.get("portal_url") and norm_spec.get("url"):
                    norm_spec["portal_url"] = norm_spec["url"]
                if not norm_spec.get("channel"):
                    norm_spec["channel"] = str(payload.get("session_key") or self.session_key)
                if not norm_spec.get("submit") and not norm_spec.get("sms_submit") and norm_spec.get("submit_selector"):
                    norm_spec["submit"] = {"submit_button_selector": str(norm_spec["submit_selector"])}
                send_photo, send_text = _make_optional_tg_notifiers()
                exec_res = sm.run_prefill_auto_submit(
                    session_mgr=self.sessions,
                    spec=norm_spec,
                    approval_verified=True,
                    notify_photo_fn=send_photo,
                    notify_text_fn=send_text,
                    challenge_store=ac.AuthChallengeStore(),
                )
            else:
                # Path C: universal goal-driven visual WebAgentRunner
                exec_res = self._run_goal_agent_commit(
                    approval_id=approval_id,
                    payload=payload,
                    portal_url=portal_url,
                    agent_runner_fn=agent_runner_fn,
                )
        except Exception as exc:
            self.approvals.mark_unknown(approval_id, f"通用网页提交异常：{exc}")
            return {
                "ok": False,
                "status": "SUBMISSION_UNKNOWN",
                "approval_id": approval_id,
                "error": str(exc),
                "portal_url": portal_url,
            }

        if _confirmed_execution(exec_res, spec, self.channel_id):
            receipt = {
                "channel": self.channel_id,
                "portal_url": portal_url,
                "receipt_no": execution_receipt(exec_res),
                "receipt_screenshot": str(exec_res.get("receipt_screenshot") or exec_res.get("screenshot") or ""),
                "receipt_excerpt": str(exec_res.get("receipt_excerpt") or ""),
                "learned_playbook": bool(exec_res.get("learned_playbook", False)),
                "submitted_at": int(time.time()),
            }
            self.approvals.mark_submitted(approval_id, receipt)
            try:
                import route_discovery
                raw_p = rec.get("payload") or {}
                route_discovery.mark_route_verified(
                    portal_url,
                    organ=str(raw_p.get("target_organ") or ""),
                    case_id=str(raw_p.get("case_id") or ""),
                )
            except Exception:
                pass
            try:
                append_receipt_to_ledger(rec, receipt)
            except Exception:
                pass
            return {"ok": True, "status": "SUBMITTED", "approval_id": approval_id, "receipt": receipt}

        if bool(exec_res.get("not_submitted")):
            note = str(exec_res.get("note") or exec_res.get("error") or "提交前网站校验未通过或弹出待确认选项（确认尚未提交）")
            receipt = {
                "channel": self.channel_id,
                "portal_url": portal_url,
                "not_submitted": True,
                "modal_text": str(exec_res.get("modal_text") or "")[:200],
                "receipt_screenshot": str(exec_res.get("receipt_screenshot") or exec_res.get("screenshot") or ""),
                "buttons": exec_res.get("buttons") or [],
            }
            self.approvals.mark_needs_input(approval_id, note, receipt=receipt)
            return {
                "ok": False,
                "status": "NEEDS_USER_INPUT",
                "approval_id": approval_id,
                "detail": note,
                "receipt": receipt,
            }

        err_msg = str(exec_res.get("note") or exec_res.get("error") or "通用网页未能确认提交回执")
        receipt = {
            "channel": self.channel_id,
            "portal_url": portal_url,
            "receipt_screenshot": str(exec_res.get("receipt_screenshot") or exec_res.get("screenshot") or ""),
            "modal_text": str(exec_res.get("modal_text") or "")[:200],
        }
        self.approvals.mark_unknown(approval_id, err_msg, receipt=receipt)
        return {
            "ok": False,
            "status": "SUBMISSION_UNKNOWN",
            "approval_id": approval_id,
            "detail": err_msg,
            "error": err_msg,
            "screenshot": receipt["receipt_screenshot"],
            "portal_url": portal_url,
            "receipt": receipt,
        }
