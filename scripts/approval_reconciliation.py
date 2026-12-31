"""Owner confirmation and durable Telegram delivery for uncertain submissions."""
import time

from approval_codes import ApprovalError, confirmation_code
from io_utils import file_lock

CHANNEL = "submission_reconciliation"


def prior_codes(records, payload):
    target = payload["original_id"]
    return {confirmation_code(r) for r in records if r["approval_id"] == target or
            (r["channel"] == CHANNEL and r["payload"].get("original_id") == target)}


def card_text(rec, owner=True):
    payload = rec["payload"]
    is_sub = payload.get("outcome") == "submitted"
    header = "【请核实是否已提交】" if is_sub else "【请核实是否未提交】"
    effect = "确认后会将原事项记为已提交。" if is_sub else "确认后会将原事项记为未提交，并解除防重复提交保护。"
    prompt_word = "确已提交" if is_sub else "确未提交"
    text = (f"{header}\n事项：{rec['summary']}\n对象：{rec['target_label']}\n"
            f"备注：{payload['note'] or '无'}\n回执号：{payload['receipt_no'] or '无'}\n"
            f"{effect}")
    if owner:
        text += f"\n核实{prompt_word}后，请回复四位确认码「{confirmation_code(rec)}」。"
    return text


def request_card(store, args):
    outcome = str(getattr(args, "outcome", "not_submitted") or "not_submitted").strip().lower()
    payload = dict(original_id=args.approval_id, note=args.note, receipt_no=args.receipt_no)
    if outcome == "submitted":
        payload["outcome"] = "submitted"
    with file_lock(store.store_dir / "reconciliation-requests"):
        original = store.get(args.approval_id)
        if original["status"] != "SUBMISSION_UNKNOWN":
            raise ApprovalError("只有结果待核实的事项可以申请确认。")
        for existing in store.list_records(status="PENDING"):
            if existing["channel"] == CHANNEL and existing["payload"]["original_id"] == args.approval_id:
                if existing["payload"] != payload:
                    raise ApprovalError("已有待核实卡。如需修改备注，请先取消原卡。")
                return existing
        return store.create(channel=CHANNEL, payload=payload, summary=original["summary"],
                            target_label=original["target_label"], gate_report={"passed": True})


def record_outcome(receipt, outcome, note, number, confirmation_id):
    receipt.update(resolved_from="SUBMISSION_UNKNOWN", resolved_at=int(time.time()))
    if note and note.strip():
        receipt["resolution_note"] = note.strip()[:300]
    if number and number.strip() and (confirmation_id or outcome == "submitted"):
        receipt["receipt_no"] = number.strip()
    if confirmation_id:
        receipt["confirmation_id"] = confirmation_id
    if outcome == "submitted":
        receipt["status"] = "SUBMITTED"
        return "SUBMITTED"
    receipt.update(status="CONFIRMED_NOT_SUBMITTED", not_submitted=True)
    return "CANCELLED"


def apply_confirmation(store, card):
    """Called under the card lock after approve_unit verifies the owner's code and hash."""
    payload = card["payload"]
    target_outcome = "submitted" if payload.get("outcome") == "submitted" else "not_submitted"
    store.resolve_unknown(payload["original_id"], outcome=target_outcome, note=payload["note"],
                          receipt_no=payload["receipt_no"], confirmation_id=card["approval_id"], notify=True)
    card.update(status="SUBMITTED", approved_by="owner")
    card.pop("resolution_notice_pending", None)
    store._write(card)


def deliver(store, aid, send):
    with file_lock(store._record_path(aid)):
        rec = store.get(aid)
        if not rec.get("resolution_notice_pending"):
            return
        if rec["channel"] == CHANNEL:
            if rec["status"] == "PENDING":
                send(card_text(rec))
        else:
            receipt = rec["receipt"]
            outcome = "确认未提交" if receipt.get("not_submitted") else "已提交"
            send(f"已将「{rec['summary']}」的核实结果记为{outcome}。\n"
                 f"备注：{receipt.get('resolution_note') or '无'}\n回执号：{receipt.get('receipt_no') or '无'}")
        rec.pop("resolution_notice_pending", None)
        store._write(rec)


def retry_notices(store, send):
    for rec in store.list_records():
        if rec.get("resolution_notice_pending"):
            try:
                deliver(store, rec["approval_id"], send)
            except Exception:
                continue
