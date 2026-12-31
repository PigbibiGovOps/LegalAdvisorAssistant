"""Deliver broker-side reconciliation to the owner after the store records it."""
import os
from pathlib import Path

import approval_reconciliation as reconciliation
from tg_client import tg_send_text


def resolve_and_notify(store, args):
    brokered = os.getenv("ADVISOR_BROKERED") == "1"
    has_receipt = bool(str(getattr(args, "receipt_no", "") or "").strip())
    if args.outcome == "not_submitted" or (brokered and args.outcome == "submitted" and not has_receipt):
        rec = reconciliation.request_card(store, args)
    else:
        rec = store.resolve_unknown(args.approval_id, outcome=args.outcome, note=args.note,
                                    receipt_no=args.receipt_no, notify=brokered)
    try:
        reconciliation.deliver(store, rec["approval_id"], lambda text: tg_send_text(
            os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"], text))
    except Exception:
        pass  # The transition and its pending notice share one durable record.
    return rec


SHARED_ARTIFACTS = {"prefill_preview", "sent_receipt", "submit_receipt", "draft_body", "plan_form"}


def generated_artifacts(default, kind):
    return agent_artifacts(default) if kind in SHARED_ARTIFACTS else default


def agent_artifacts(default):
    if os.environ.get("ADVISOR_BROKERED") == "1":
        return Path(os.environ["ADVISOR_OUTBOUND_DIR"])
    return default
