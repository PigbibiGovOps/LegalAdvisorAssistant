"""Dispatch boundaries and recovery for a frozen owner batch."""
from contextlib import ExitStack
import json
import os
import time

from business_content import refuse_unresolved
from approval_codes import CARD_SECONDS, ApprovalError, _generate_4digit_code
from io_utils import atomic_write_json, file_lock


def start_dispatch(store, aid):
    """Publish the dispatch boundary before giving the verified record to a submitter."""
    with file_lock(store.store_dir / "units"), file_lock(store._record_path(aid)):
        rec = store.get(aid)
        if rec["status"] != "APPROVED" or rec.get("dispatch_started") is not False:
            raise ApprovalError("该事项已处理或已过期，请重新核对")
        refuse_unresolved(store, rec)
        rec["dispatch_started"] = True
        store._write(rec)


def _replacement(store, snapshot, queued):
    transition = snapshot["approved_transition"]
    path = store._snapshot_path({"batch_unit": transition})
    if path.is_file():
        return json.loads(path.read_text())
    retired = sorted({snapshot["confirm_code"], *snapshot.get("retired_codes", []),
                      *(code for rec in queued for code in rec.get("retired_codes", []))})
    unavailable = store._unavailable_codes() | set(retired) | {r["approval_id"][-4:] for r in queued}
    replacement = {"batch_unit": transition, "confirm_code": _generate_4digit_code(unavailable),
                   "members": {r["approval_id"]: r["payload_hash"] for r in queued}, "retired_codes": retired}
    atomic_write_json(path, replacement)
    return replacement


def _restore_queued(store, snapshot, queued):
    replacement = _replacement(store, snapshot, queued)
    for rec in queued:
        rec.update(status="PENDING", approved_at=None, approved_by=None, card_needs_resend=True,
                   batch_unit=replacement["batch_unit"], confirm_code=replacement["confirm_code"],
                   retired_codes=replacement["retired_codes"], wrong_attempts=0,
                   expires_at=max(rec["expires_at"], int(time.time()) + CARD_SECONDS))
        for key in ("approval_transition", "batch_root", "dispatch_started"):
            rec.pop(key, None)
        store._write(rec)


def _recovery_status(store, rec, transition, queued):
    status = _recover_locked(store, rec)["status"]
    if not transition or rec.get("approval_transition") != transition or status not in {"APPROVED", "EXPIRED"}:
        return status
    if rec.get("dispatch_started") is False:
        queued.append(rec)
        return "PENDING"
    rec.update(status="SUBMISSION_UNKNOWN", committed_at=int(time.time()),
               receipt={"status": "SUBMISSION_UNKNOWN", "detail": "提交中断，请核对回执"})
    store._write(rec)
    return rec["status"]


def recover_batch_dispatch(store, root):
    """A legacy record without a dispatch boundary cannot prove that it was untouched."""
    with file_lock(store.store_dir / "units"), ExitStack() as locks:
        path = store._snapshot_path({"batch_unit": root})
        if not path.exists():
            return ""
        snapshot = json.loads(path.read_text())
        for aid in sorted(snapshot["members"]):
            locks.enter_context(file_lock(store._record_path(aid)))
        records = [store.get(aid) for aid in snapshot["members"]]
        queued = []
        lines = []
        for rec in records:
            status = _recovery_status(store, rec, snapshot.get("approved_transition"), queued)
            if status == "SUBMISSION_UNKNOWN" and not (rec.get("receipt") or {}).get("interrupted"):
                lines.append(check_notice(rec))
            elif status == "SUBMITTED":
                lines.append(f"《{rec['summary']}》已经提交了。")
            elif status == "PENDING":
                lines.append(f"《{rec['summary']}》还没发出，请看新的确认消息。")
        if queued:
            _restore_queued(store, snapshot, queued)
        return "\n".join(lines)


MAX_COMMITTING_SECONDS = 3600


def _exited(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OSError:
        pass
    return False


def _claim_stale(rec, now=None):
    if _exited(rec.get("claiming_pid")):
        return True
    claimed_at = rec.get("claiming_at")
    if isinstance(claimed_at, (int, float)) and claimed_at > 0:
        ref_now = time.time() if now is None else float(now)
        if ref_now - float(claimed_at) >= MAX_COMMITTING_SECONDS:
            return True
    return False


def check_notice(record):
    where = {"court_online": "人民法院在线服务的“我的案件”和提交回执",
             "womail": "沃邮箱的“已发送”和发信查询",
             "petition": "“我的信访”里的办理记录",
             "12315": "“我的投诉”和“我的举报”里的记录",
             "hotline12345": "“我的工单”里的记录"}.get(record["channel"], "平台的办理记录和回执")
    subject = record.get("summary") or record.get("target_label") or "这份材料"
    return f"提交《{subject}》时中断了，我还不能确定是否送达，也不会重发。请帮我看一下{where}。"


def recover_claim(store, aid):
    """Only the dead claimant's still-outstanding transition can be recovered."""
    with file_lock(store._record_path(aid)):
        return _recover_locked(store, store.get(aid))


def _recover_locked(store, rec):
    if rec["status"] == "COMMITTING" and _claim_stale(rec):
        claim_ts = rec.get("claiming_at")
        now_ts = int(time.time())
        rec.update(
            status="SUBMISSION_UNKNOWN",
            committed_at=now_ts,
            last_claim_at=int(claim_ts) if claim_ts else now_ts,
            interrupted_notice=True,
            receipt={"status": "SUBMISSION_UNKNOWN", "interrupted": True, "detail": check_notice(rec)},
        )
        rec.pop("claiming_at", None)
        rec.pop("claiming_pid", None)
        store._write(rec)
    return rec


def _parse_mail_ts(date_str):
    import email.utils
    if not date_str:
        return None
    cleaned = str(date_str).split(" (")[0].strip()
    try:
        dt_obj = email.utils.parsedate_to_datetime(cleaned)
        return float(dt_obj.timestamp()) if dt_obj is not None else None
    except Exception:
        return None


def _used_womail_message_ids(store, exclude_aid):
    used = set()
    for item in store.list_records():
        if item.get("approval_id") == exclude_aid or item.get("status") != "SUBMITTED":
            continue
        rcpt = item.get("receipt") or {}
        if isinstance(rcpt, dict):
            for key in ("receipt_no", "message_id"):
                val = str(rcpt.get(key) or "").strip()
                if val and val != "womail_imap_verified":
                    used.add(val)
    return used


def _snippet_consistent(body_text, snippet_text):
    import re
    norm_snip = re.sub(r"\s+", "", str(snippet_text or ""))
    if len(norm_snip) < 8:
        return True
    norm_body = re.sub(r"\s+", "", str(body_text or ""))
    if not norm_body:
        return True
    probe = norm_snip[:24]
    return probe in norm_body


def _auto_reconcile_interrupted_womail(store, rec, *, sent_checker=None, now=None):
    """Verify WoMail IMAP Sent Items while preserving SUBMISSION_UNKNOWN on scan misses."""
    if rec.get("channel") != "womail" or rec.get("status") != "SUBMISSION_UNKNOWN":
        return None
    if sent_checker is None:
        if not (os.environ.get("WOMAIL_SMTP_USER", "").strip() and os.environ.get("WOMAIL_SMTP_AUTH_CODE", "").strip()):
            return None
        try:
            import channel_adapters as ca
            sent_checker = lambda: ca.WoMailAdapter().check_sent_messages(lookback_count=50)
        except Exception:
            return None
    try:
        res = sent_checker() or {}
    except Exception:
        return None
    if not res.get("ok"):
        return None

    payload = rec.get("payload") or {}
    want_subj = str(payload.get("subject") or rec.get("summary") or "").strip()
    if not want_subj:
        return None
    from email.utils import getaddresses
    raw_to = payload.get("to") or []
    to_list = [raw_to] if isinstance(raw_to, str) else list(raw_to)
    want_rcpts = {addr.lower() for _, addr in getaddresses([", ".join(str(x) for x in to_list)]) if addr}
    if not want_rcpts:
        return None
    claim_base = float(rec.get("last_claim_at") or rec.get("claiming_at") or rec.get("approved_at") or 0)
    if claim_base <= 0:
        return None
    floor_ts = claim_base - 2.0
    aid = rec["approval_id"]
    used_ids = _used_womail_message_ids(store, aid)
    want_body = str(payload.get("body") or "")

    for msg in (res.get("messages") or []):
        msg_subj = str(msg.get("subject") or "").strip()
        if msg_subj != want_subj:
            continue
        msg_id = str(msg.get("message_id") or "").strip()
        if not msg_id or msg_id in used_ids:
            continue
        msg_rcpts = {addr.lower() for _, addr in getaddresses([str(msg.get("to") or "")]) if addr}
        if not want_rcpts.issubset(msg_rcpts):
            continue
        msg_ts = _parse_mail_ts(msg.get("date"))
        if msg_ts is None or msg_ts < floor_ts:
            continue
        if not _snippet_consistent(want_body, msg.get("snippet")):
            continue
        store.resolve_unknown(
            aid,
            outcome="submitted",
            note="已自动核对沃邮箱『已发送』确认送达",
            receipt_no=msg_id,
            notify=False,
        )
        msg = f"《{want_subj}》发件连接中断后，我已自动核对沃邮箱“已发送”确认送达。"
        with file_lock(store._record_path(aid)):
            cur = store.get(aid)
            cur["interrupted_notice"] = True
            cur["interrupted_notice_message"] = msg
            store._write(cur)
        return ("submitted", msg)

    ref_now = time.time() if now is None else float(now)
    committed_ts = float(rec.get("committed_at") or 0)
    if committed_ts > 0 and (ref_now - committed_ts) < 30.0:
        return ("pending_recheck", "")
    is_bg = _is_background_autonomy(rec)
    with file_lock(store._record_path(aid)):
        cur = store.get(aid)
        rcpt = dict(cur.get("receipt") or {})
        rcpt["imap_checked_absent"] = True
        rcpt["imap_checked_at"] = int(ref_now)
        cur["receipt"] = rcpt
        if is_bg:
            cur.pop("interrupted_notice", None)
            cur.pop("interrupted_notice_message", None)
        store._write(cur)
    if is_bg:
        return ("unknown_retained_silent", "")
    msg = f"提交《{want_subj}》时连接中断了，我已自动核对沃邮箱“已发送”暂未看到这封邮件，为防重复已暂停重发；如需重发跟我说一声。"
    return ("unknown_retained_notified", msg)


def _quiet_hours_active(now=None):
    if os.environ.get("ADVISOR_QUIET_HOURS", "on").strip().lower() in {"off", "0", "false", "no"}:
        return False
    try:
        import followup_store as fs
        ref = int(time.time() if now is None else float(now))
        return not fs.work_hours(ref)
    except Exception:
        return False


def _is_background_autonomy(rec):
    approved_by = str((rec or {}).get("approved_by") or "").strip().lower()
    if approved_by.startswith("autonomy"):
        return True
    autonomy_meta = (rec or {}).get("autonomy")
    return isinstance(autonomy_meta, dict) and autonomy_meta.get("decision") == "allow"


def recover_claims(store, send, *, sent_checker=None, now=None):
    if store is None:
        return
    quiet_now = _quiet_hours_active(now)
    for rec in store.list_records():
        aid = rec["approval_id"]
        if rec["status"] == "COMMITTING":
            rec = recover_claim(store, aid)
        if not rec.get("interrupted_notice"):
            continue
        is_bg = _is_background_autonomy(rec)
        if rec["status"] == "SUBMITTED" and rec.get("interrupted_notice_message"):
            if quiet_now and is_bg:
                continue
            try:
                if send(rec["interrupted_notice_message"]) is False:
                    continue
            except Exception:
                continue
            with file_lock(store._record_path(aid)):
                current = store.get(aid)
                current.pop("interrupted_notice", None)
                current.pop("interrupted_notice_message", None)
                store._write(current)
            continue
        if rec["status"] != "SUBMISSION_UNKNOWN":
            continue
        auto_res = _auto_reconcile_interrupted_womail(store, rec, sent_checker=sent_checker, now=now)
        if auto_res is not None:
            outcome, msg_text = auto_res
            if outcome in {"submitted", "unknown_retained_notified"} and msg_text:
                if quiet_now and is_bg:
                    continue
                try:
                    if send(msg_text) is False:
                        continue
                except Exception:
                    continue
                with file_lock(store._record_path(aid)):
                    current = store.get(aid)
                    current.pop("interrupted_notice", None)
                    current.pop("interrupted_notice_message", None)
                    store._write(current)
            continue
        if quiet_now and is_bg:
            continue
        try:
            if send(check_notice(rec)) is False:
                continue
        except Exception:
            continue
        with file_lock(store._record_path(aid)):
            current = store.get(aid)
            current.pop("interrupted_notice", None)
            current.pop("interrupted_notice_message", None)
            store._write(current)


def dispatch_owner(store, aid, commit, send):
    start_dispatch(store, aid)
    try:
        result = commit(aid)
    except Exception:
        if not recover_claim(store, aid).get("interrupted_notice"):
            raise
    else:
        if not recover_claim(store, aid).get("interrupted_notice"):
            return result
    recover_claims(store, send)
    return None
