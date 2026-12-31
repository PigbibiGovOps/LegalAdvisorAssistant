"""Track one web-agent submission and verify evidence across clicks and handoffs."""
from __future__ import annotations

import re
import time
from typing import Any

import modal_resolver as mr
import submission_evidence as receipts
from web_agent_submit_policy import SUBMIT_NOTICE_RE, is_submit_confirmation


class _MutatingRequests:
    """A context listener includes child frames and the first request of new popups."""

    def __init__(self, context: Any) -> None:
        self.count: int | None = 0
        context.on("request", self.record)

    def record(self, request: Any) -> None:
        try:
            if (self.count is not None and request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}
                    and receipts._submit_endpoint_kind(request.url) != "excluded"):
                self.count += 1
        except Exception:
            self.count = None


class FinalClickWindow:
    """One observation per dispatch, shared across the prefill-to-agent handoff."""

    def __init__(self, page: Any, dialog_text: dict | None = None) -> None:
        self.other_pages = set(getattr(getattr(page, "context", None), "pages", [])) - {page}
        self.dialog_text = dialog_text if dialog_text is not None else {}
        self.counter: _MutatingRequests | None = None
        self.start_count = 0
        self.before_modals: dict = {}
        self.pending = False
        self.resets = 0
        self.question_modal = ""
        self.confirmation_used = False

    @property
    def requests(self) -> int | None:
        if self.counter is None or self.counter.count is None:
            return None
        return self.counter.count - self.start_count

    def pages(self, page: Any) -> list:
        pages = getattr(getattr(page, "context", None), "pages", None) or [page]
        return [p for p in pages if p not in self.other_pages]

    def body(self, page: Any) -> str | None:
        texts = [receipts.page_body(p) for p in self.pages(page)]
        if not texts or any(text is None for text in texts):
            return None
        return "\n".join([*texts, self.dialog_text.get("message", "")])

    def begin(self, page: Any) -> None:
        self.before_modals = {p: mr.visible_container_ids(p) for p in self.pages(page)}
        self.question_modal = ""
        self.pending = True
        try:
            context = page.context
            # Keep one counter per browser context. Each click samples its own offset.
            if not hasattr(context, "_advisor_mutating_requests"):
                context._advisor_mutating_requests = _MutatingRequests(context)
            self.counter = context._advisor_mutating_requests
            self.start_count = self.counter.count
        except Exception:
            self.counter = None

    def _is_new_modal(self, page: Any, obs: dict) -> bool:
        before = self.before_modals.get(page, set())
        modal_id = obs.get("modal_id")
        return obs.get("has_modal") and modal_id and before is not None and modal_id not in before

    def observe(self, page: Any, obs: dict, kind: str, *, baseline_known: bool) -> bool:
        if not self.pending:
            return False
        self.pending = False
        if self.requests is None or kind == "submitted" or not baseline_known:
            return False
        new_modal = self._is_new_modal(page, obs)
        if self.resets < 3 and self.requests == 0 and (
            (new_modal and _blocking_step(obs, kind))
            or (kind == "not_submitted" and not obs.get("has_modal"))
        ):
            self.resets += 1
            return True
        if new_modal and self.requests and SUBMIT_NOTICE_RE.search(obs.get("modal_text", "")):
            self.question_modal = obs.get("modal_id") or ""
        return False


def _blocking_step(obs, kind):
    text = obs.get("modal_text", "")
    buttons = obs.get("modal_buttons", ())
    if kind == "not_submitted":
        return True
    if SUBMIT_NOTICE_RE.search(text) and any(is_submit_confirmation(b) for b in buttons):
        return True
    return any(re.fullmatch(r"(?:引入|添加|填写|导入)(?:签章|签名)", b) for b in buttons)


def _detect_receipt_or_error(
    body_text: str,
    receipt_keywords: tuple[str, ...],
    error_keywords: tuple[str, ...],
    submit_responses: list[dict[str, str]] | None = None,
    *,
    before: str | None = None,
) -> tuple[str, str]:
    """Classify fresh local evidence within the caller's final-click window."""
    verdict = receipts.classify_submit_response(submit_responses or [], receipt_keywords, before)
    if verdict.get("status") == "1":
        return "submitted", verdict.get("evidence") or "portal_json:status=1"
    if verdict.get("status") == "0":
        return "not_submitted", verdict["msg"] or "portal_json:status=0"
    evidence, _ = receipts.submission_text_evidence(body_text, before, receipt_keywords)
    if evidence:
        return "submitted", evidence
    if before is not None:
        for err in error_keywords:
            if err and err in body_text and err not in before:
                return "not_submitted", err
    return "", ""


class SubmissionAttempt:
    """The response offset, timestamp and text baseline must move together at dispatch."""

    def __init__(self, page, window, *, attempted, watch, responses, before, offset, clicked_at,
                 receipt_keywords, error_keywords):
        self.window = window
        self.attempted = attempted
        self.before = before
        self.receipt_keywords = receipt_keywords
        self.error_keywords = error_keywords
        if responses is None:
            responses = []
            if watch and hasattr(page, "on"):
                try:
                    receipts.watch_submit_responses(getattr(page, "context", page), responses,
                                                    ignore_pages=window.other_pages)
                except Exception:
                    pass
        self.responses = responses
        self.offset = len(responses) if offset is None else offset
        self.clicked_at = time.time() if clicked_at is None else clicked_at

    def evidence(self, body):
        if not self.attempted:
            return "", ""
        return _detect_receipt_or_error(
            body, self.receipt_keywords, self.error_keywords,
            receipts.responses_since(self.responses, self.offset, self.clicked_at), before=self.before,
        )

    def network_summary(self):
        if not self.attempted:
            return ""
        return receipts.summarize_submit_responses(
            receipts.responses_since(self.responses, self.offset, self.clicked_at)
        )

    def observe(self, page, obs, policy):
        current_body = self.window.body(page)
        body = current_body or ""
        kind, evidence = self.evidence(body)
        if self.window.observe(page, obs, kind, baseline_known=self.before is not None and current_body is not None):
            policy.reset_final_submit_on_confirmed_not_submitted()
        return body, kind, evidence

    def receipt_number(self, body, evidence):
        return (receipts.submission_text_evidence(body, self.before, self.receipt_keywords)[1]
                or receipts.submission_text_evidence(evidence, "", self.receipt_keywords)[1])

    def before_dispatch(self, page, act, decision, gate, policy, target, plan):
        """Return a receipt that arrived before dispatch, or reserve the approved click."""
        final = decision == "allow_final_submit"
        if final:
            self.window.begin(page)
        if act in {"click", "check"}:
            current_body = self.window.body(page) if self.attempted or final else None
            kind, evidence = self.evidence(current_body or "")
            if kind == "submitted":
                return self.receipt_number(current_body or "", evidence), evidence
        if final:
            self.reserve(current_body, gate.get("confirmation"))
            policy.mark_final_submit_executed(str((target or {}).get("text") or plan.get("target_label") or ""))
        return None

    def reserve(self, current_body, confirmation):
        if self.attempted:
            self.before = (self.before + "\n" + current_body
                           if self.before is not None and current_body is not None else None)
        else:
            self.before = current_body
        self.attempted = True
        if confirmation:
            self.window.confirmation_used = True
        self.offset = len(self.responses)
        self.clicked_at = time.time()

    def verified_outcome(self, ver, body, evidence, code):
        quote = str(ver.get("evidence") or "").strip()
        if quote and quote in body and self.before is not None and quote not in self.before:
            if ver.get("verdict") == "confirmed_submitted":
                evidence, code = receipts.verified_receipt(quote, body, self.before)
                if evidence:
                    return "submitted", evidence, code
            elif ver.get("verdict") == "confirmed_not_submitted":
                if any(err in quote and err not in self.before for err in self.error_keywords):
                    return "not_submitted", evidence, code
        return "", evidence, code
