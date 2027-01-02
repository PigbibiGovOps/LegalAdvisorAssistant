#!/usr/bin/env python3
"""Owner-first 20:30 matter selection and petition receipt reconciliation.

Queue priority never overrides eligibility, matter history or owner priority.
"""
from __future__ import annotations

from broker_client import maybe_delegate
import argparse
from contextlib import suppress
import datetime as dt
import json
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Any, Callable

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import approval_store as aps
import channel_login
import private_trace as trace
import petition_receipts as receipts  # noqa: E402
import autonomy_policy as ap  # noqa: E402
import channel_adapters as ca  # noqa: E402
import deadline_watch as dw  # noqa: E402
import tg_client as tg  # noqa: E402
from petition_closures import recheck_complaint
from io_utils import file_lock, atomic_write_json  # noqa: E402

DEFAULT_QUEUE_PATH = Path.home() / ".config/legal-advisor/petition_queue.json"
FAILURE_ALERT_THRESHOLD = 2
_HELP = {
    "login": "自动登录信访平台连续几次没通过，方便时点下方按钮登录后我会在下个窗口自动续报",
    "category": "请帮我核对问题类别和地区",
    "picture_code": "网站图形验证码连续几次没识别通过，我会在下一窗口自动重登再试，也可发「帮我登信访」提前刷新登录态",
    "page_changed": "我没能看清网页上的信息，请帮我核对一下",
    "form": "表单还没填完整，请帮我核对申请内容",
    "not_confirmed": "还没查到收件凭据，请先到“我的信访”核对，我不会重复提交",
}


def _reason(note):
    if "短信验证码" in note:
        return "login", "login"
    if any(word in note for word in ("图形", "图片", "验证码", "captcha")):
        return "form", "picture_code"
    if any(word in note for word in ("登录", "会话", "AUTH_REQUIRED", "认证")):
        return "login", "login"
    if any(word in note for word in ("类别", "分类", "类目", "category")):
        return "form", "category"
    if "列表" in note:
        return "list", "page_changed"
    if any(word in note for word in ("定位", "未找到", "页面", "超时", "Timeout", "按钮", "网页")):
        return "form", "page_changed"
    return "form", "form"


def _failed(item, now, phase, reason, notify):
    trace.dispatch(phase, reason)
    evening = now.date().isoformat()
    if item.get("failed_evening") != evening:
        item["consecutive_failures"] = int(item.get("consecutive_failures", 0)) + 1
    item.update(failed_evening=evening, last_failed_at=int(now.timestamp()), note=reason)
    if item["consecutive_failures"] < FAILURE_ALERT_THRESHOLD or item.get("last_alerted_at"):
        return False
    raw_sum = str(item.get("summary") or "").strip()
    short_sum = raw_sum[:16].rstrip("，。；：、 ")
    topic = f"（{short_sum}）" if short_sum and "TEST" not in short_sum.upper() else ""
    msg = f"给{item['target_organ']}的那件信访{topic}，{_HELP[reason]}。"
    with suppress(Exception):
        if notify is not None:
            sent = notify(msg)
        else:
            kb = None
            if reason == "login":
                reg = str(item.get("region") or "guangdong").strip().lower()
                kb = {"inline_keyboard": [[{"text": "去登录", "callback_data": f"login:petition:{reg}"}]]}
            sent = _default_notify_telegram(msg, reply_markup=kb)
        if sent:
            item["last_alerted_at"] = int(now.timestamp())
            return True
    return False


def _default_notify_telegram(text: str, *, reply_markup: dict[str, Any] | None = None) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return False
    if reply_markup:
        try:
            tg.tg_send_text(token, chat_id, text, reply_markup=reply_markup)
            return True
        except Exception:
            return False
    return tg.tg_send_text_id(token, chat_id, text) is not None


def resolve_queue_path(path: Path | None = None) -> Path:
    if path is not None:
        return path
    return Path(os.environ.get("PETITION_QUEUE_FILE", str(DEFAULT_QUEUE_PATH))).expanduser()


def _load_queue(path: Path, *, strict=False) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("Invalid petition queue")
        return [x for x in data if isinstance(x, dict)]
    except FileNotFoundError:
        return []
    except (ValueError, OSError):
        if strict:
            raise
        return []


def _save_queue(path: Path, items: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, items, mode=0o600)


def enqueue_petition(
    *,
    region: str,
    target_organ: str,
    summary: str,
    payload: dict[str, Any],
    priority: int = 50,
    queue_path: Path | None = None,
) -> dict[str, Any]:
    """Record a proposed petition for reassessment in the evening."""
    probe_rec = {"summary": summary, "target_label": target_organ, "payload": payload}
    tier1_hit = ap._contains_tier1_keyword(probe_rec)
    if tier1_hit:
        raise ValueError(f"命中一档核心材料关键词「{tier1_hit}」，不得加入晚间自动信访队列，必须由委托人审阅确认")

    qpath = resolve_queue_path(queue_path)
    clean_payload = dict(payload)
    clean_payload["action_class"] = "evening_petition_dispatch"
    clean_payload.setdefault("target_organ", target_organ)
    clean_payload.setdefault("summary", summary)
    if clean_payload.get("body") and not clean_payload.get("body_text"):
        clean_payload["body_text"] = clean_payload["body"]
    item = {
        "queue_id": f"pq_{secrets.token_hex(5)}",
        "status": "QUEUED",
        "priority": int(priority),
        "region": region.strip() or "guangdong",
        "target_organ": target_organ.strip(),
        "summary": summary.strip(),
        "payload": clean_payload,
        "created_at": int(time.time()),
        "dispatched_at": None,
        "approval_id": "",
        "receipt_no": "",
        "note": "",
    }
    with file_lock(qpath):
        items = _load_queue(qpath, strict=True)
        items.append(item)
        _save_queue(qpath, items)
    return item


def list_queue(*, status: str = "", queue_path: Path | None = None, strict=False) -> list[dict[str, Any]]:
    items = _load_queue(resolve_queue_path(queue_path), strict=strict)
    if status:
        items = [x for x in items if x.get("status") == status]
    return sorted(items, key=lambda x: (int(x.get("priority", 50)), int(x.get("created_at", 0))))


def _add_to_digest(path, tag, summary):
    path = path or dw.default_notify_state_path()
    with file_lock(path.with_suffix(".watch")):
        state = dw.load_notify_state(path)
        if tag == "信访答复":
            state.setdefault("pending_owner_notes", []).append(summary)
        else:
            state.setdefault("petition_weekly_digest", []).append({"tag": tag, "summary": summary})
        dw.save_notify_state(path, state)


def _notify_duplicate(item, notify_fn, state_path):
    notice = f"给{item['target_organ']}的信访已有相同记录，我已撤下这次安排，避免重复提交。"
    with suppress(Exception):
        if (notify_fn or _default_notify_telegram)(notice):
            return
    _add_to_digest(state_path, "晚间信访待核对", notice)


def _attempt_queued(item, adapter, st, pol, now_dt, dry_run):
    payload = dict(item.get("payload") or {})
    payload["action_class"] = "evening_petition_dispatch"
    if payload.get("body") and not payload.get("body_text"):
        payload["body_text"] = payload["body"]

    prev_auto_env = os.environ.get("ADVISOR_AUTONOMOUS_MODE")
    os.environ["ADVISOR_AUTONOMOUS_MODE"] = "1"
    try:
        try:
            prep = adapter.prepare(payload)
        except (ca.AdapterError, aps.ApprovalError) as exc:
            return "", dict(ok=False, allowed=True, phase="prepare", error=str(exc), status="NOT_STARTED")
        aid = str(prep["approval_id"])
        if dry_run:
            allowed, reason = ap.evaluate(st.get(aid), st, pol, now=now_dt)
            st.cancel(aid)
            return aid, {"ok": allowed, "dispatched": False, "dry_run": True, "queue_id": item["queue_id"], "reason": reason}

        before = None

        def commit_with_baseline(key):
            nonlocal before
            if not isinstance(adapter, ca.PetitionAdapter):
                before = receipts.baseline(adapter, st)
            item["approval_id"] = key
            return adapter.commit(key)

        auto_res = ap.maybe_auto_commit(
            aid,
            st,
            commit_with_baseline,
            policy=pol,
            now=now_dt,
        )
    finally:
        if prev_auto_env is None:
            os.environ.pop("ADVISOR_AUTONOMOUS_MODE", None)
        else:
            os.environ["ADVISOR_AUTONOMOUS_MODE"] = prev_auto_env
    if auto_res.get("status") == "SUBMISSION_UNKNOWN":
        auto_res["before"] = before
    return aid, auto_res


def _busy(rows, path, dry_run):
    for row in rows:
        if row["status"] != "DISPATCHING":
            continue
        try:
            os.kill(row["dispatch_pid"], 0)
            return True
        except ProcessLookupError:
            # Never replay an interrupted submission with an unknown outcome.
            if not dry_run:
                row.update(status="NEEDS_REVIEW", note="interrupted_dispatch")
                row.pop("dispatch_pid")
                _save_queue(path, rows)
            return True
    return False


def _claim(path, dry_run, only=None):
    with file_lock(path):
        rows = _load_queue(path, strict=True)
        if _busy(rows, path, dry_run):
            return None
        item = min((r for r in rows if r["status"] == "QUEUED" and (not only or only == r["queue_id"])),
                   key=lambda r: (r.get("priority", 50), r.get("created_at", 0)), default=None)
        if item and not dry_run:
            item.update(status="DISPATCHING", dispatch_pid=os.getpid())
            _save_queue(path, rows)
            item["status"] = "QUEUED"
            item.pop("dispatch_pid")
        return item


def _finish(path, item):
    with file_lock(path):
        rows = _load_queue(path, strict=True)
        row, = [r for r in rows if r["queue_id"] == item["queue_id"] and r["status"] == "DISPATCHING"]
        row.update(item)
        row.pop("dispatch_pid")
        _save_queue(path, rows)
    if item["status"] == "DISPATCHED":
        receipts.record_submission(item)


def _hold_complaint(path, item, outcome, dry_run):
    if not dry_run:
        if outcome == "reply":
            item.update(status="DROPPED", note="reply_found")
        _finish(path, item)
    return {"ok": outcome == "reply", "dispatched": False, "reason": outcome}


def _failure_info(aid, result, store):
    if result.get("ok") or result.get("dry_run") or not result.get("allowed"):
        return None
    status = result.get("status")
    if status == "NOT_STARTED" and not aid:
        return "prepare", _reason(result["error"])[1]
    if status == "NEEDS_USER_INPUT":
        record = store.get(aid)
        receipt = record.get("receipt") or {}
        if record["status"] == status and receipt.get("not_submitted") is True:
            return _reason(str(receipt.get("detail") or receipt.get("note") or result.get("error") or ""))
    return "submit", "not_confirmed"


def _try_item(item, adapter, store, policy, now, dry_run):
    for attempt in range(2):
        outcome = recheck_complaint(item, adapter)
        if outcome == "reply":
            return "", {}, outcome
        if outcome:
            aid, result = "", dict(ok=False, allowed=True, status="NOT_STARTED")
            failure = ("detail", "page_changed")
        else:
            aid, result = _attempt_queued(item, adapter, store, policy, now, dry_run)
            failure = _failure_info(aid, result, store)
        if not failure or dry_run:
            return aid, result, outcome
        result.update(phase=failure[0], reason_code=failure[1])
        renew = getattr(adapter, "authenticate_with_sms_or_telegram_captcha", None)
        if attempt or failure[1] == "not_confirmed" or not renew:
            break
        trace.dispatch(*failure)
        if renew(allow_human_fallback=False, fresh=True).get("status") != "AUTH_OK":
            result.update(phase="login", reason_code="login")
            break
    return aid, result, ""


def _complete(item, adapter, store, aid, result, now, notify):
    receipt = (result.get("result") or {}).get("receipt") or {}
    number = str(receipt.get("receipt_no") or receipt.get("query_code") or "").strip()
    verified = bool(receipt.get("list_verified"))
    ok = bool(result.get("ok"))
    if not ok and result.get("status") == "SUBMISSION_UNKNOWN":
        entry = receipts.new_entry(adapter, result.pop("before", None), item, now.date().isoformat(), capture=item)
        if entry:
            store.resolve_unknown(aid, outcome="submitted", note="已核对我的信访新增记录", receipt_no=entry)
            ok, number, verified = True, entry, True
    item.update(approval_id=aid, attempts=int(item.get("attempts") or 0) + 1)
    notified = False
    if ok:
        item.update(status="DISPATCHED", dispatched_at=int(now.timestamp()), receipt_no=number,
                    consecutive_failures=0, note="")
    else:
        if result["reason_code"] == "not_confirmed":
            item["status"] = "NEEDS_REVIEW"
        notified = _failed(item, now, result["phase"], result["reason_code"], notify)
    return dict(ok=ok, dispatched=ok, queue_id=item["queue_id"], approval_id=aid, receipt_no=number,
                reconciled_from_list=verified, notified_failure=notified, auto=result)


def _pending_review(path, store, now, notify):
    """A later evening can check an unresolved receipt, never send the petition again."""
    with file_lock(path):
        rows = _load_queue(path, strict=True)
        for item in rows:
            if item["status"] != "NEEDS_REVIEW" or item.get("note") != "not_confirmed" or item.get("last_alerted_at"):
                continue
            if item.get("failed_evening") == now.date().isoformat():
                continue
            if store.get(item["approval_id"])["status"] == "SUBMISSION_UNKNOWN":
                _failed(item, now, "submit", "not_confirmed", notify)
                _save_queue(path, rows)


@channel_login.operation
def dispatch_evening_quota(
    *,
    store: aps.ApprovalStore | None = None,
    policy: dict[str, Any] | None = None,
    queue_path: Path | None = None,
    notify_state_path: Path | None = None,
    adapter_factory: Callable[[str], Any] | None = None,
    notify_fn: Callable[[str], bool] | None = None,
    now: dt.datetime | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Reassess all matters and queued work before selecting any evening transport."""
    import matter_autonomy
    pol = policy if policy is not None else ap.load_policy()
    current = ap._now(now)
    if (current.hour, current.minute) < max((20, 30), ap._parse_hhmm(str(pol.get("petition_evening_after")))):
        return dict(ok=True, dispatched=False, reason="before_evening_window")
    return matter_autonomy.evening(store or aps.ApprovalStore(), pol, resolve_queue_path(queue_path), current,
                                   adapter_factory, notify_fn or _default_notify_telegram, dry_run, policy is None)


def _transport_context(policy, store, now):
    return policy or ap.load_policy(), store or aps.ApprovalStore(), ap._now(now)


def _prepare_item(item, adapter_factory, region, st, pol, now_dt, dry_run, qpath):
    try:
        adapter = adapter_factory(region) if adapter_factory else ca.get_adapter("petition", approval_store=st, region=region)
        aid, auto_res, outcome = _try_item(item, adapter, st, pol, now_dt, dry_run)
        return adapter, aid, auto_res, outcome
    except Exception:
        if not dry_run:
            if item.get("approval_id"):
                item.update(status="NEEDS_REVIEW", note="interrupted_dispatch")
            _finish(qpath, item)
        raise


def _dispatch_prepared(*, store=None, policy=None, queue_path=None, notify_state_path=None, adapter_factory=None,
                       notify_fn=None, now=None, dry_run=False, only=None):
    """Handle the chosen petition's claim, login, receipt reconciliation and failure state."""
    pol, st, now_dt = _transport_context(policy, store, now)
    hh, mm = ap._parse_hhmm(str(pol.get("petition_evening_after") or "20:30"))
    if (now_dt.hour, now_dt.minute) < (hh, mm):
        return {"ok": True, "dispatched": False, "reason": f"before_evening_window ({hh:02d}:{mm:02d})"}

    qpath = resolve_queue_path(queue_path)
    if not dry_run:
        _pending_review(qpath, st, now_dt, notify_fn)
    if ap._petition_slot_busy_today(st, "", now_dt.date()):
        return {"ok": True, "dispatched": False, "reason": "owner_quota_already_used_or_pending_today"}

    while item := _claim(qpath, dry_run, only):
        region = str(item.get("region") or "guangdong")
        if not dry_run and item.get("failed_evening") == now_dt.date().isoformat():
            _finish(qpath, item)
            return dict(ok=False, dispatched=False, notified_failure=False, reason="already_attempted")
        adapter, aid, auto_res, outcome = _prepare_item(item, adapter_factory, region, st, pol, now_dt, dry_run, qpath)
        if outcome:
            return _hold_complaint(qpath, item, outcome, dry_run)
        if dry_run:
            return auto_res
        if auto_res.get("allowed"):
            break
        st.cancel(aid)
        if only:
            item.update(status="DROPPED", note="approval_denied")
            _finish(qpath, item)
            return dict(ok=True, dispatched=False, reason="approval_denied")
        if not auto_res.get("duplicate"):
            _finish(qpath, item)
            return {"ok": True, "dispatched": False, "queue_id": item["queue_id"], "reason": auto_res.get("reason")}
        item.update(status="NEEDS_REVIEW", approval_id=aid, note=auto_res["reason"])
        _finish(qpath, item)
        _notify_duplicate(item, notify_fn, notify_state_path)
    else:
        return {"ok": True, "dispatched": False, "reason": "queue_empty"}

    result = _complete(item, adapter, st, aid, auto_res, now_dt, notify_fn)
    _finish(qpath, item)
    return result


def main() -> int:
    from ops_output import broker_view
    maybe_delegate("petition_queue")
    parser = argparse.ArgumentParser(description="Owner-first evening petition quota queue & 20:30 dispatcher")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_enq = sub.add_parser("enqueue", help="Enqueue a background low-ROI petition for 20:30 unused quota")
    p_enq.add_argument("--region", default="guangdong")
    p_enq.add_argument("--target-organ", required=True)
    p_enq.add_argument("--summary", required=True)
    p_enq.add_argument("--payload-json", required=True)
    p_enq.add_argument("--priority", type=int, default=50)

    p_ls = sub.add_parser("list", help="List queued/dispatched evening petitions")
    p_ls.add_argument("--status", default="")

    p_run = sub.add_parser("dispatch-evening", help="Dispatch at most 1 queued petition after 20:30 if quota unused")
    p_run.add_argument("--dry-run", action="store_true")

    args = parser.parse_args()
    if args.cmd == "enqueue":
        payload = json.loads(Path(args.payload_json).read_text(encoding="utf-8"))
        rec = enqueue_petition(
            region=args.region,
            target_organ=args.target_organ,
            summary=args.summary,
            payload=payload,
            priority=args.priority,
        )
        print(json.dumps({"ok": True, "item": broker_view(rec)}, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "list":
        print(json.dumps({"ok": True, "items": broker_view(list_queue(status=args.status))}, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "dispatch-evening":
        res = dispatch_evening_quota(dry_run=args.dry_run)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
