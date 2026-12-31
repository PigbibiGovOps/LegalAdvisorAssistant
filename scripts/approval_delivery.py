"""Deliver complete approval cards and keep owner replies out of saved context."""
from contextlib import suppress
from functools import partial
import os
from pathlib import Path
from typing import Any

import approval_reconciliation as reconciliation
from trusted_files import send_file
from approval_web_payload import needs_upload_migration, petition_uses_web_plan
import approval_store as aps
import channel_adapters as ca


def owner_card_records(store: aps.ApprovalStore, aid: str) -> list[dict[str, Any]]:
    group = store.card_records(aid)
    valid = []
    for member in group:
        adapter = ca.ADAPTER_REGISTRY.get(member["channel"], ca.WebPortalAdapter)
        if member["channel"] != reconciliation.CHANNEL and (adapter is ca.WebPortalAdapter or petition_uses_web_plan(member["channel"], member["payload"])):
            try:
                ca.WebPortalAdapter.validate_submission(member["payload"])
            except ca.AdapterError:
                store.cancel(member["approval_id"], reason="这份需要重新准备")
                continue
        valid.append(member)
    if not valid:
        raise aps.ApprovalError("这份需要重新准备")
    if len(valid) != len(group):
        return store.card_records(valid[0]["approval_id"])
    return group


def card_or_notice(store, aid, notify):
    try:
        return owner_card_records(store, aid)
    except aps.ApprovalError as exc:
        notify(str(exc))
        return []


def resend_chat_cards(store, chat, text, doc, photo):
    resend_legacy_cards(store, partial(text, chat), partial(doc, chat) if doc else None,
                        partial(photo, chat) if photo else None)


def resend_legacy_cards(store, send_card, send_doc=None, send_photo=None):
    delivered = set()
    for aid in store.migrate_pending_codes():
        record = store.get(aid)
        if aid in delivered or record["status"] != "PENDING":
            continue
        try:
            group = owner_card_records(store, aid)
        except aps.ApprovalError as exc:
            send_card(str(exc))
            continue
        try:
            for member in group:
                if member.get("pending_previews"):
                    _retry_previews(store, member, send_card, send_doc, send_photo)
                elif member.get("card_needs_resend"):
                    deliver_previews(store, [member], send_card, send_doc, send_photo)
            if needs_upload_migration(record) or any(member.get("card_needs_resend") for member in group):
                send_card(aps.format_batch_telegram_card(group))
        except Exception:
            continue
        for member in group:
            delivered.add(member["approval_id"])
            if member.get("card_needs_resend"):
                store.mark_card_resent(member["approval_id"])


def write_recovery_context(proactive_context_file, notice, approval_store):
    pctx = proactive_context_file or Path(
        os.environ.get(
            "PROACTIVE_CONTEXT_FILE",
            str(Path.home() / ".config/legal-advisor/pending_proactive_context.txt"),
        )
    ).expanduser()
    try:
        pctx.parent.mkdir(parents=True, exist_ok=True)
        pctx.write_text(aps.mask_codes(notice, approval_store.list_records(status="PENDING")), encoding="utf-8")
    except OSError:
        pass


def pending_overview_lines(approval_store, grouped, previews=None):
    lines = []
    for grp in grouped[:6]:
        try:
            grp = owner_card_records(approval_store, grp[0]["approval_id"])
        except aps.ApprovalError as exc:
            lines.append(str(exc))
            continue
        if previews:
            previews(grp)
        lines.append(aps.format_batch_telegram_card(grp))
    return lines


def mask_pending(text, store):
    return aps.mask_codes(text, store.list_records(status="PENDING")) if store else text


def send_preview(send, chat, path, caption, notify, workspace=None):
    send_file(lambda p, cap: send(chat, p, cap), path, caption, lambda msg: notify(chat, msg), workspace=workspace)


def _deliver_previews(previews, notify, send_doc, send_photo, *, workspace=None):
    failed = []
    for kind, raw in previews:
        path = Path(raw)
        sender = send_photo if kind == "photo" else send_doc
        if sender is None:
            failed.append((kind, raw))
            continue
        try:
            if send_file(sender, path, "", notify, workspace=workspace):
                continue
        except Exception:
            pass
        failed.append((kind, raw))
        with suppress(Exception):
            notify(f"《{path.name}》没能发过去。我会再发一次，请看完再确认。")
    return failed


def _retry_previews(store, rec, notify, send_doc, send_photo):
    pending = rec.get("pending_previews")
    if pending:
        failed = _deliver_previews(pending, notify, send_doc, send_photo)
        store.set_pending_previews(rec["approval_id"], failed)


def deliver_previews(store, group, notify, send_doc, send_photo, *, workspace=None, delivered=None):
    delivered = set() if delivered is None else delivered
    for rec in group:
        previews = [("doc", str(path)) for path in aps.preview_documents(rec, on_refused=notify)]
        if send_photo and rec.get("preview_screenshot"):
            previews.append(("photo", rec["preview_screenshot"]))
        pending = [item for item in previews if item not in delivered]
        failed = _deliver_previews(pending, notify, send_doc, send_photo, workspace=workspace)
        delivered.update(set(pending) - set(failed))
        if failed or rec.get("pending_previews"):
            store.set_pending_previews(rec["approval_id"], failed)


def chat_previews(store, group, chat, text, doc, photo, **kwargs):
    deliver_previews(store, group, partial(text, chat), partial(doc, chat) if doc else None,
                     partial(photo, chat) if photo else None, **kwargs)


def send_worker_cards(approval_ids, approval_store, chat_id, send_text_fn, send_doc_fn, send_photo_fn, send_card_fn):
    shown = set()
    for aid in approval_ids:
        if approval_store is None or aid in shown:
            continue
        try:
            group = owner_card_records(approval_store, aid)
        except aps.ApprovalError as exc:
            send_text_fn(chat_id, str(exc))
            continue
        try:
            chat_previews(approval_store, group, chat_id, send_text_fn, send_doc_fn, send_photo_fn)
            card_txt = aps.format_batch_telegram_card(group)
            if send_card_fn is not None:
                send_card_fn(chat_id, card_txt, {})
            else:
                send_text_fn(chat_id, card_txt)
        except Exception:
            for rec in group:
                approval_store.mark_card_for_resend(rec["approval_id"])
            continue
        for rec in group:
            shown.add(rec["approval_id"])
            if rec.get("card_needs_resend"):
                approval_store.mark_card_resent(rec["approval_id"])
