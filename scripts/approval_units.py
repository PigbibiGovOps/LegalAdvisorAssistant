"""Frozen approval membership and owner confirmation transitions."""
from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import secrets
import time
from typing import Any

import approval_reconciliation as reconciliation
from business_content import distinct_members
from approval_codes import APPROVED_SECONDS, ApprovalError, _generate_4digit_code, confirmation_code
from approval_web_payload import compute_payload_hash, migrate_upload_digest, needs_upload_migration
from io_utils import atomic_write_json, file_lock


class BatchChanged(ApprovalError):
    """A retired owner code now locates a replacement card."""


def _needs_code(rec):
    return not confirmation_code(rec) or (rec.get("batch_id") and not rec.get("batch_unit"))


def _awaits_delivery(rec):
    return bool(rec.get("card_needs_resend") or rec.get("pending_previews"))


class ApprovalUnits:
    def _snapshot_path(self, record: dict[str, Any]) -> Path:
        return self.store_dir / f"unit_{record.get('batch_root') or record['batch_unit']}.json"

    def batch_is_frozen(self, rec: dict[str, Any]) -> bool:
        return bool(rec.get("batch_unit") and self._snapshot_path(rec).is_file())

    def migrate_pending_codes(self) -> list[str]:
        """Return cards awaiting delivery, including interrupted migration deliveries."""
        with file_lock(self.store_dir / "units"):
            pending = self.list_records(status="PENDING")
            used = self._unavailable_codes(pending)
            migrated_units: dict[tuple[str, str], tuple[str, str]] = {}
            resend = []
            for rec in pending:
                if _needs_code(rec) or needs_upload_migration(rec) or _awaits_delivery(rec):
                    aid = rec["approval_id"]
                    with file_lock(self._record_path(aid)):
                        if self._migrate_card(self.get(aid), used, migrated_units):
                            resend.append(aid)
            return resend

    def _migrate_card(self, rec, used, migrated_units):
        if rec["status"] != "PENDING":
            return False
        if self.batch_is_frozen(rec):
            return _awaits_delivery(rec) or needs_upload_migration(rec)
        check_digest = needs_upload_migration(rec)
        rebound = check_digest and self._migrate_upload(rec)
        if rec["status"] != "PENDING":
            return False
        if rebound or _needs_code(rec):
            aid = rec["approval_id"]
            old = str(rec.get("confirm_code") or "")
            key = (rec.get("batch_id") or aid, old)
            if key not in migrated_units:
                code = _generate_4digit_code(used | {old})
                used.add(code)
                migrated_units[key] = (aid, code)
            unit, rec["confirm_code"] = migrated_units[key]
            rec["batch_unit"] = unit if rec.get("batch_id") else ""
            if old:
                rec.setdefault("retired_codes", []).append(old)
            rec["card_needs_resend"] = True
            self._write(rec)
        elif check_digest and rec.get("payload_hash_version"):
            self._write(rec)
        return _awaits_delivery(rec)

    def _migrate_upload(self, rec):
        try:
            return migrate_upload_digest(rec)
        except (ApprovalError, OSError):
            rec.update(status="REVISION_REQUESTED", revision_note="待批材料无法读取，请重新准备。")
            self._write(rec)
            return False

    def set_pending_previews(self, aid, previews):
        with file_lock(self._record_path(aid)):
            rec = self.get(aid)
            rec["pending_previews"] = previews
            self._write(rec)

    def mark_card_for_resend(self, aid: str) -> None:
        with file_lock(self._record_path(aid)):
            rec = self.get(aid)
            rec["card_needs_resend"] = True
            self._write(rec)

    def mark_card_resent(self, aid: str) -> None:
        with file_lock(self._record_path(aid)):
            rec = self.get(aid)
            rec.pop("card_needs_resend", None)
            self._write(rec)

    def _pending_unit(self, rec):
        if not rec.get("batch_id"):
            return [rec]
        if not rec.get("batch_unit"):
            raise ApprovalError("这份需要重新准备")
        return [r for r in self.list_batch_records(rec["batch_id"]) if r.get("batch_unit") == rec["batch_unit"]]

    @contextmanager
    def _locked_group(self, approval_id, *, freeze=False):
        if needs_upload_migration(self.get(approval_id)):
            self.migrate_pending_codes()
        with file_lock(self.store_dir / "units"), ExitStack() as locks:
            rec = self.get(approval_id)
            frozen = self.batch_is_frozen(rec)
            snapshot = json.loads(self._snapshot_path(rec).read_text()) if frozen else {}
            ids = list(snapshot["members"]) if frozen else [r["approval_id"] for r in self._pending_unit(rec)]
            for aid in sorted(ids):
                locks.enter_context(file_lock(self._record_path(aid)))
            group = [self.get(aid) for aid in ids]
            if frozen:
                group = self._refresh_snapshot(rec, snapshot, group)
            else:
                group = [r for r in group if r["status"] == "PENDING"]
                if approval_id not in {r["approval_id"] for r in group} or not confirmation_code(rec):
                    raise ApprovalError("这份需要重新准备")
                if freeze and rec.get("batch_id"):
                    atomic_write_json(self._snapshot_path(rec), {
                        "confirm_code": confirmation_code(rec),
                        "members": {r["approval_id"]: r["payload_hash"] for r in group},
                    })
            yield group, frozen

    def _upgrade_frozen_uploads(self, rec, snapshot, group):
        old_hashes = {}
        for item in group:
            if item["status"] != "PENDING" or not needs_upload_migration(item):
                continue
            aid = item["approval_id"]
            if item["payload_hash"] != snapshot["members"][aid]:
                continue
            if self._migrate_upload(item):
                old_hashes[aid] = snapshot["members"][aid]
                snapshot["members"][aid] = item["payload_hash"]
            elif item.get("payload_hash_version"):
                self._write(item)
        if old_hashes:
            retired = [*snapshot.get("retired_codes", []), snapshot["confirm_code"]]
            snapshot.update(previous_hashes=old_hashes, retired_codes=retired, batch_unit=secrets.token_hex(12),
                            confirm_code=_generate_4digit_code(self._unavailable_codes() | set(retired)))
            atomic_write_json(self._snapshot_path(rec), snapshot)
        # Finish member writes from the durable snapshot, including after interruption.
        for item in group:
            aid = item["approval_id"]
            if item["payload_hash"] == snapshot.get("previous_hashes", {}).get(aid):
                item.update(payload_hash=snapshot["members"][aid], payload_hash_version=2)

    def _refresh_snapshot(self, rec, snapshot, members):
        self._upgrade_frozen_uploads(rec, snapshot, members)
        pending = []
        for item in members:
            if item["status"] in {"CANCELLED", "REVISION_REQUESTED", "EXPIRED"}:
                continue
            if item["status"] != "PENDING" or item["payload_hash"] != snapshot["members"][item["approval_id"]]:
                raise ApprovalError("这批材料已变更，请重新准备后确认")
            if confirmation_code(item) != snapshot["confirm_code"]:
                if confirmation_code(item) not in snapshot.get("retired_codes", []):
                    raise ApprovalError("这批材料已变更，请重新准备后确认")
            pending.append(item)
        if not pending:
            raise ApprovalError("该待批单已过期或已处理，请重新核对")
        if len(pending) != len(members):
            self._verify_payloads(pending)
            retired = [*snapshot.get("retired_codes", []), snapshot["confirm_code"]]
            snapshot = {
                "batch_unit": secrets.token_hex(12),
                "confirm_code": _generate_4digit_code(self._unavailable_codes() | set(retired)),
                "members": {r["approval_id"]: r["payload_hash"] for r in pending},
                "retired_codes": retired,
            }
            # Publish the replacement first. A retry can finish updating member records after interruption.
            atomic_write_json(self._snapshot_path(rec), snapshot)
        for item in pending:
            if item["confirm_code"] != snapshot["confirm_code"]:
                item.update(batch_root=rec.get("batch_root") or rec["batch_unit"], batch_unit=snapshot["batch_unit"],
                            confirm_code=snapshot["confirm_code"], retired_codes=snapshot["retired_codes"],
                            wrong_attempts=0)
                self._write(item)
        return pending

    def _unavailable_codes(self, records=None):
        if records is None:
            records = self.list_records(status="PENDING")
        codes = {r["approval_id"][-4:] for r in records}
        snapshots = set()
        for r in records:
            codes.add(confirmation_code(r))
            codes.update(r.get("retired_codes", []))
            if self.batch_is_frozen(r):
                snapshots.add(self._snapshot_path(r))
        # A rotation may have been interrupted after publishing the snapshot.
        for path in snapshots:
            snapshot = json.loads(path.read_text())
            codes.add(snapshot["confirm_code"])
            codes.update(snapshot.get("retired_codes", []))
        return codes

    def card_records(self, approval_id: str, *, freeze: bool = True) -> list[dict[str, Any]]:
        """Freeze the exact ordered membership before exposing a batch code."""
        with self._locked_group(approval_id, freeze=freeze) as (group, _):
            return group

    def approve(self, approval_id: str, *, confirm_code: str) -> dict[str, Any]:
        group = self.approve_unit(approval_id, confirm_code=confirm_code)
        return next(r for r in group if r["approval_id"] == approval_id)

    def _verify_payloads(self, group):
        if any(compute_payload_hash(r["channel"], r["payload"]) != r["payload_hash"] for r in group):
            for r in group:
                r.update(status="CANCELLED", cancel_reason="材料在预填后发生变更")
                self._write(r)
            raise ApprovalError("检测到附件或提交内容在预填后发生变更，已自动作废，请重新预填确认")

    def _reject_code(self, group):
        reason = "确认码不符，请核对卡片后再试"
        for item in group:
            attempts = int(item.get("wrong_attempts", 0)) + 1
            item["wrong_attempts"] = attempts
            if attempts >= 5:
                reason = "确认码已连续输错五次，这份待批单已取消，请重新准备"
                item.update(status="CANCELLED", cancel_reason=reason)
            self._write(item)
        raise ApprovalError(reason)

    def approve_unit(self, approval_id: str, *, confirm_code: str, queue_dispatch: bool = False) -> list[dict[str, Any]]:
        with self._locked_group(approval_id) as (group, frozen):
            if approval_id not in {r["approval_id"] for r in group}:
                raise ApprovalError("该待批单已过期或已处理，请重新核对")
            if confirm_code in group[0].get("retired_codes", []):
                raise BatchChanged("本批待办已变更，请核对新卡。")
            for r in group:
                expected = confirmation_code(r)
                if not expected or not secrets.compare_digest(expected.encode(), str(confirm_code).encode()):
                    self._reject_code(group)
            if group[0].get("batch_id") and not frozen:
                raise ApprovalError("请先核对完整的批量确认卡")
            self._verify_payloads(group)
            distinct_members(group)
            if any(r.get("pending_previews") for r in group):
                raise ApprovalError("有材料还没送达，请等收到并核对后再确认。")
            if group[0]["channel"] == reconciliation.CHANNEL:
                reconciliation.apply_confirmation(self, group[0])
            else:
                self._publish_approval(group, frozen, queue_dispatch)
            return group

    def _publish_approval(self, group, frozen, queue_dispatch):
        if frozen:
            path = self._snapshot_path(group[0])
            snapshot = json.loads(path.read_text())
            transition = snapshot.setdefault("approving_transition", secrets.token_hex(12))
            atomic_write_json(path, snapshot)
        approved_at = int(time.time())
        for rec in group:
            if frozen:
                rec["approval_transition"] = transition
            if queue_dispatch:
                rec["dispatch_started"] = False
            rec.update(status="APPROVED", approved_at=approved_at, approved_by="owner",
                       expires_at=approved_at + APPROVED_SECONDS)
            self._write(rec)
        if frozen:
            snapshot["approved_transition"] = snapshot.pop("approving_transition")
            atomic_write_json(path, snapshot)

    def _visible_approval(self, rec):
        transition = rec.get("approval_transition")
        if transition and rec["status"] == "APPROVED":
            snapshot = json.loads(self._snapshot_path(rec).read_text())
            if snapshot.get("approved_transition") != transition:
                rec.update(status="PENDING", approved_at=None, approved_by=None)
                rec.pop("approval_transition")
                rec.pop("dispatch_started", None)
        return rec
