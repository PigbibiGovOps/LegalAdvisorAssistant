#!/usr/bin/env python3
"""Code-enforced pre-submission ApprovalStore for LegalAdvisorAssistant.

Guarantees that no outbound email or portal submission can execute `commit()`
without an explicit, unexpired, unconsumed human approval bound to the exact
SHA-256 `payload_hash` that passed `gate_check.py`.
"""
from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

from business_content import business_key, pending_copy, refuse_duplicate, refuse_unresolved
from submission_content import dispatch_key
from approval_files import stored_inputs, within_file_scope
from approval_cards import (
    format_batch_telegram_card,
    format_matter_ref,
    format_telegram_card,
    group_records_by_batch,
    prepared_result,
    preview_documents,
)
from approval_codes import (
    APPROVED_SECONDS, CARD_SECONDS, ApprovalError, _generate_4digit_code, _normalize_batch_id, batch_sort_key, confirmation_code, mask_codes,
)
import approval_reconciliation as reconciliation
from approval_units import ApprovalUnits, BatchChanged
from approval_web_payload import approval_hashes, compute_payload_hash, validate_spec_host
from io_utils import atomic_write_json, file_lock


IDENTITY_MODES = {"real_name", "anonymous"}

class ApprovalStore(ApprovalUnits):
    def __init__(self, store_dir: Path | None = None) -> None:
        base = store_dir or Path(
            os.environ.get("APPROVAL_STORE_DIR", str(Path.home() / ".config/legal-advisor/approvals"))
        ).expanduser()
        self.store_dir = base
        self.store_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.store_dir, 0o700)
        except OSError:
            pass

    def _record_path(self, approval_id: str) -> Path:
        if not approval_id or "/" in approval_id or "\\" in approval_id or ".." in approval_id:
            raise ApprovalError(f"非法 approval_id: {approval_id!r}")
        return self.store_dir / f"{approval_id}.json"

    def _write(self, record: dict[str, Any]) -> None:
        p = self._record_path(record["approval_id"])
        atomic_write_json(p, record, mode=0o600)
        if record["status"] == "SUBMITTED":
            from submission_index import record_submission
            record_submission(record)

    def get(self, approval_id: str) -> dict[str, Any]:
        p = self._record_path(approval_id)
        if not p.is_file():
            raise ApprovalError(f"未找到待批单：{approval_id}")
        rec = self._visible_approval(json.loads(p.read_text(encoding="utf-8")))
        if rec.get("status") in {"PENDING", "APPROVED"} and time.time() > float(rec.get("expires_at", 0)):
            rec["status"] = "EXPIRED"
        return rec

    def list_records(self, status: str | None = None, limit: int | None = None) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for p in sorted(self.store_dir.glob("apr_*.json"), key=lambda fp: fp.stat().st_mtime, reverse=True):
            try:
                rec = self.get(p.stem)
            except Exception:
                continue
            if status is None or rec.get("status") == status:
                records.append(rec)
                if limit is not None and len(records) >= max(0, int(limit)):
                    break
        return records

    def has_pending(self, *, within: float = float("inf")) -> bool:
        """Whether a card waits for the owner, optionally only one that was made in the last seconds."""
        return any(time.time() - r["created_at"] < within for r in self.list_records(status="PENDING"))

    def list_batch_records(self, batch_id: str, *, status: str | None = "PENDING") -> list[dict[str, Any]]:
        """List approval records sharing the same normalized batch_id in chronological order."""
        clean_batch_id = _normalize_batch_id(batch_id)
        if not clean_batch_id:
            return []
        matched = [
            r
            for r in self.list_records(status=status)
            if _normalize_batch_id(r.get("batch_id")) == clean_batch_id
        ]
        matched.sort(key=batch_sort_key)
        return matched

    def count_same_payload_attempts(
        self,
        channel: str,
        *,
        hours: int = 24,
        exclude: str = "",
    ) -> int:
        """Count recent submitted/unknown attempts for the same case (duplicate guard).

        Matches on channel + target label + summary: the payload hash covers attachment bytes
        and can differ between re-created approvals, while these three fields identify the
        "same thing being submitted again".
        """
        cutoff = int(time.time()) - max(1, int(hours)) * 3600
        target = self.get(exclude) if exclude else None
        if target is None:
            raise ApprovalError("重复提交判定需要当前批准单作为基准")
        label = str(target.get("target_label") or "").strip()
        summary = str(target.get("summary") or "").strip()
        target_hash = str(target.get("payload_hash") or "")
        count = 0
        for rec in self.list_records():
            if exclude and rec.get("approval_id") == exclude:
                continue
            if str(rec.get("channel") or "") != channel:
                continue
            if not label and not summary:
                if not target_hash or str(rec.get("payload_hash") or "") != target_hash:
                    continue
            else:
                if label and str(rec.get("target_label") or "").strip() != label:
                    continue
                if str(rec.get("summary") or "").strip() != summary:
                    continue
            if str(rec.get("status") or "") not in {"SUBMITTED", "SUBMISSION_UNKNOWN"}:
                continue
            ts = int(rec.get("committed_at") or rec.get("created_at") or 0)
            if ts and ts >= cutoff:
                count += 1
        return count

    def _new_unit(self, clean_batch_id, records, excluded=()):
        pending_records = [r for r in records if r["status"] == "PENDING"]
        active_codes = {confirmation_code(r) for r in pending_records}
        approval_id = f"apr_{secrets.token_hex(6)}"
        while approval_id[-4:] in active_codes:
            approval_id = f"apr_{secrets.token_hex(6)}"
        open_unit = next((
            r for r in pending_records
            if clean_batch_id and r.get("batch_id") == clean_batch_id
            and r.get("batch_unit") and not r.get("card_needs_resend") and not self.batch_is_frozen(r)
        ), None)
        used = self._unavailable_codes(pending_records) | {confirmation_code(r) for r in records
                               if clean_batch_id and r.get("batch_id") == clean_batch_id}
        used.update(excluded)
        used.add(approval_id[-4:])
        confirm_code = confirmation_code(open_unit) if open_unit else _generate_4digit_code(used)
        unit = (open_unit or {}).get("batch_unit", approval_id) if clean_batch_id else ""
        return approval_id, unit, confirm_code

    @within_file_scope
    def create(
        self,
        *,
        channel: str,
        target_label: str,
        summary: str,
        payload: dict[str, Any],
        gate_report: dict[str, Any],
        preview_screenshot: str | None = None,
        call_brief_card: str | None = None,
        ttl_seconds: int = CARD_SECONDS,
        batch_id: str = "",
    ) -> dict[str, Any]:
        if not gate_report.get("passed"):
            raise ApprovalError("硬门禁未通过，拒绝创建提交待批单")
        identity_mode = str(payload.get("identity_mode") or "real_name").strip()
        if identity_mode not in IDENTITY_MODES:
            raise ApprovalError(f"非法 identity_mode：{identity_mode}（只能是 real_name 或 anonymous）")
        clean_batch_id = _normalize_batch_id(batch_id or payload.get("batch_id"))
        payload, preview_screenshot = stored_inputs(payload, preview_screenshot)
        validate_spec_host(payload, channel)
        payload_hash, file_hashes = approval_hashes(channel, payload)
        import proof_review
        proof_review.approval(dict(channel=channel, payload=payload))
        from approval_law import approval_check  # noqa: PLC0415
        review = approval_check(channel, payload)
        now = time.time()
        with file_lock(self.store_dir / "units"):
            records = self.list_records()
            import submission_review
            submission_review.assert_pre_submit_target(channel, payload, prior_records=records)
            excluded = reconciliation.prior_codes(records, payload) if channel == reconciliation.CHANNEL else ()
            approval_id, unit, confirm_code = self._new_unit(clean_batch_id, records, excluded)
            record: dict[str, Any] = {
                **({"resolution_notice_pending": True} if channel == reconciliation.CHANNEL else {}),
                **review,
                "approval_id": approval_id,
                "confirm_code": confirm_code,
                "batch_id": clean_batch_id,
                "batch_unit": unit,
                "channel": channel,
                "target_label": target_label,
                "summary": summary,
                "payload": payload,
                "payload_hash": payload_hash,
                "payload_hash_version": 2,
                "business_key": business_key(channel, payload, target_label, summary, file_hashes),
                "gate_report": gate_report,
                "preview_screenshot": preview_screenshot or "",
                "call_brief_card": (call_brief_card or "").strip(),
                "status": "PENDING",
                "action_class": str(payload.get("action_class") or ""),
                "identity_mode": identity_mode,
                "created_at": int(now),
                "created_at_ns": time.time_ns(),
                "expires_at": int(now + max(120, int(ttl_seconds))),
                "approved_at": None,
                "approved_by": None,
                "committed_at": None,
                "revision_note": "",
                "receipt": None,
            }
            record["dispatch_key"] = dispatch_key(record)
            prior = pending_copy(self, records, record)
            if prior:
                return prior
            self._write(record)
            return record

    def auto_approve(self, approval_id: str, *, policy: str = "autonomy:B", reserved_day: str = "") -> dict[str, Any]:
        """Approve a PENDING record under a narrow standing authorization (B-level)."""
        with file_lock(self.store_dir / "units"), file_lock(self._record_path(approval_id)):
            rec = self.get(approval_id)
            if self.batch_is_frozen(rec):
                raise ApprovalError("这批材料已出卡，请等待委托人确认")
            if rec["status"] == "EXPIRED":
                raise ApprovalError("该待批单已过期，请重新预填核验")
            if rec["status"] != "PENDING":
                raise ApprovalError(f"当前状态为 {rec['status']}，不可自动批准")
            live_hash = compute_payload_hash(rec["channel"], rec["payload"])
            if live_hash != rec["payload_hash"]:
                rec["status"] = "CANCELLED"
                self._write(rec)
                raise ApprovalError("检测到附件或提交内容在预填后发生变更，已自动作废")
            refuse_duplicate(self, rec, time.time())
            refuse_unresolved(self, rec)
            rec["status"] = "APPROVED"
            rec["approved_at"] = int(time.time())
            rec["expires_at"] = rec["approved_at"] + APPROVED_SECONDS
            rec["approved_by"] = policy
            if reserved_day:
                rec["dispatch_started"] = False
            rec["autonomy"] = {"policy": policy, "auto": True, "reserved_day": reserved_day}
            self._write(rec)
            return rec

    def request_revision(self, approval_id: str, note: str = "") -> dict[str, Any]:
        with file_lock(self._record_path(approval_id)):
            rec = self.get(approval_id)
            if rec["status"] in {"SUBMITTED", "SUBMISSION_UNKNOWN", "COMMITTING"}:
                raise ApprovalError(f"当前状态为 {rec['status']}，无法退回修改")
            rec["status"] = "REVISION_REQUESTED"
            rec["revision_note"] = note.strip()
            self._write(rec)
            return rec

    def cancel(self, approval_id: str, reason: str = "") -> dict[str, Any]:
        with file_lock(self._record_path(approval_id)):
            rec = self.get(approval_id)
            if rec["status"] in {"SUBMITTED", "SUBMISSION_UNKNOWN", "COMMITTING"}:
                raise ApprovalError(f"当前状态为 {rec['status']}，无法取消")
            rec["status"] = "CANCELLED"
            if reason and str(reason).strip():
                rec["cancel_reason"] = str(reason).strip()[:200]
            self._write(rec)
            return rec

    def resolve_unknown(
        self,
        approval_id: str,
        *,
        outcome: str,
        note: str = "",
        receipt_no: str = "",
        notify: bool = False,
        confirmation_id: str = "",
    ) -> dict[str, Any]:
        """Reconcile a SUBMISSION_UNKNOWN record after human verification."""
        with file_lock(self._record_path(approval_id)):
            rec = self.get(approval_id)
            previous = rec.get("receipt")
            merged = dict(previous) if isinstance(previous, dict) else {}
            if confirmation_id and merged.get("confirmation_id") == confirmation_id:
                return rec
            if rec.get("status") != "SUBMISSION_UNKNOWN":
                raise ApprovalError(f"仅支持核销 SUBMISSION_UNKNOWN 状态记录（当前为 {rec.get('status')}）")
            out_norm = str(outcome or "").strip().lower()
            if out_norm not in {"submitted", "not_submitted"}:
                raise ApprovalError("outcome 必须是 submitted 或 not_submitted")
            rec["status"] = reconciliation.record_outcome(merged, out_norm, note, receipt_no, confirmation_id)
            if notify:
                rec["resolution_notice_pending"] = True
            rec["receipt"] = merged
            self._write(rec)
            return rec

    def verify_ready_for_commit(self, approval_id: str, *, allow_committing: bool = False) -> dict[str, Any]:
        rec = self.get(approval_id)
        allowed = {"APPROVED", "COMMITTING"} if allow_committing else {"APPROVED"}
        if rec.get("dispatch_started") is False or rec["status"] not in allowed or rec.get("approved_by") not in {"owner", "autonomy:B"}:
            raise ApprovalError(f"硬审批闸门拦截：状态为 {rec['status']}（必须经委托人明确批准）")
        if rec["channel"] == "womail" and "dispatch_key" not in rec and rec["payload"].get("bcc"):
            raise ApprovalError("这封邮件原来没有核对过密送人，请重新准备后再确认。")
        live_hash = compute_payload_hash(rec["channel"], rec["payload"])
        if live_hash != rec["payload_hash"]:
            raise ApprovalError("硬审批闸门拦截：提交载荷与已批准版本不一致，拒绝执行")
        return rec

    def claim_for_commit(self, approval_id: str) -> dict[str, Any]:
        """Atomically transition APPROVED -> COMMITTING under an exclusive file lock to block double-submit races."""
        p = self._record_path(approval_id)
        with file_lock(self.store_dir / "units"), file_lock(p):
            rec = self.verify_ready_for_commit(approval_id, allow_committing=False)
            refuse_unresolved(self, rec)
            rec["status"] = "COMMITTING"
            rec["claiming_at"] = int(time.time())
            rec["claiming_pid"] = os.getpid()
            self._write(rec)
            return rec

    def release_commit_claim(self, approval_id: str, *, reason: str = "") -> dict[str, Any]:
        """Revert COMMITTING -> APPROVED only when a pre-submit guard fails before touching the portal submit action."""
        p = self._record_path(approval_id)
        with file_lock(p):
            rec = self.get(approval_id)
            if rec.get("status") == "COMMITTING":
                rec["status"] = "APPROVED"
                rec.pop("claiming_at", None)
                rec.pop("claiming_pid", None)
                if reason:
                    rec["last_release_reason"] = str(reason)[:200]
                self._write(rec)
            return rec

    def mark_submitted(self, approval_id: str, receipt: dict[str, Any]) -> dict[str, Any]:
        p = self._record_path(approval_id)
        with file_lock(p):
            rec = self.get(approval_id)
            if rec.get("status") in {"CANCELLED", "REVISION_REQUESTED"}:
                raise ApprovalError(f"待批单已处于终止状态 {rec.get('status')}，拒绝覆盖写入提交状态")
            rec["status"] = "SUBMITTED"
            rec["committed_at"] = int(time.time())
            rec["receipt"] = receipt
            rec.pop("claiming_at", None)
            rec.pop("claiming_pid", None)
            self._write(rec)
            return rec

    def mark_unknown(self, approval_id: str, detail: str, *, receipt: dict[str, Any] | None = None) -> dict[str, Any]:
        p = self._record_path(approval_id)
        with file_lock(p):
            rec = self.get(approval_id)
            if rec.get("status") in {"CANCELLED", "REVISION_REQUESTED"}:
                raise ApprovalError(f"待批单已处于终止状态 {rec.get('status')}，拒绝覆盖写入未知状态")
            rec["status"] = "SUBMISSION_UNKNOWN"
            rec["committed_at"] = int(time.time())
            merged = dict(receipt or {})
            merged.update({"status": "SUBMISSION_UNKNOWN", "detail": detail})
            rec["receipt"] = merged
            rec.pop("claiming_at", None)
            rec.pop("claiming_pid", None)
            self._write(rec)
            return rec

    def mark_needs_input(
        self,
        approval_id: str,
        detail: str,
        *,
        receipt: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record a confirmed pre-submit stall (e.g. SMS OTP / missing field) without mislabeling as unknown."""
        p = self._record_path(approval_id)
        with file_lock(p):
            rec = self.get(approval_id)
            rec["status"] = "NEEDS_USER_INPUT"
            rec["committed_at"] = int(time.time())
            merged = dict(receipt or {})
            merged.update({"status": "NEEDS_USER_INPUT", "detail": detail, "not_submitted": True})
            rec["receipt"] = merged
            rec.pop("claiming_at", None)
            rec.pop("claiming_pid", None)
            self._write(rec)
            return rec

    def reopen_confirmed_unsubmitted(
        self,
        approval_id: str,
        reason: str = "",
        *,
        extend_ttl_seconds: int = CARD_SECONDS,
    ) -> dict[str, Any]:
        """Re-arm a strictly proven unsubmitted record back to PENDING for one-step re-confirmation."""
        with file_lock(self.store_dir / "units"), file_lock(self._record_path(approval_id)):
            rec = self.get(approval_id)
            st = rec.get("status")
            receipt = rec.get("receipt") if isinstance(rec.get("receipt"), dict) else {}
            safe_approved = st == "APPROVED" and rec.get("committed_at") is None and not rec.get("receipt")
            safe_needs_input = st == "NEEDS_USER_INPUT" and bool(receipt.get("not_submitted"))
            if not (safe_approved or safe_needs_input):
                raise ApprovalError(f"无法重新打开待批单：当前状态 {st} 不能排除已提交风险")
            live_hash = compute_payload_hash(rec["channel"], rec["payload"])
            if live_hash != rec["payload_hash"]:
                raise ApprovalError("载荷或附件已变化，无法重新打开原待批单，请重新预填")
            used = self._unavailable_codes()
            used.update((confirmation_code(rec), approval_id[-4:]))
            rec.update(confirm_code=_generate_4digit_code(used), batch_id="", batch_unit="", wrong_attempts=0)
            rec.pop("approval_transition", None)
            rec.pop("batch_root", None)
            rec.pop("retired_codes", None)
            rec.pop("autonomy", None)
            rec.pop("dispatch_started", None)
            rec["status"] = "PENDING"
            rec["approved_at"] = None
            rec["approved_by"] = None
            rec["committed_at"] = None
            rec["expires_at"] = max(int(rec.get("expires_at") or 0), int(time.time()) + int(extend_ttl_seconds))
            if reason:
                rec["reopened_reason"] = reason[:200]
            self._write(rec)
            return rec
