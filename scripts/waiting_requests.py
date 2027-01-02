"""Keep owner requests separate from the model cooldown and from each other."""
import re
import secrets
import time

from owner_intents import quoted
from approval_codes import BARE_CODE
from quiet_messages import phrase


def sensitive(msg):
    if any(msg.get(k) for k in ("commit_target", "approval_action", "approval_batch_root", "request_code", "automatic")):
        return True
    return any(code_or_confirmation(str(msg.get(key) or "").strip()) for key in ("text", "caption"))


def code_or_confirmation(text):
    return bool(BARE_CODE.fullmatch(text) or re.fullmatch(r"[「“(（\s]*\d(?:[ -]?\d){3,7}[）)」”。!！\s]*", text)
                or re.search(r"\[确认码\]|确认(?:提交|发送)|批准提交|(?:确认码|验证码|动态码|校验码|口令|密码|\bOTP\b)"
                             r"(?:[是为:：# ]+\S|[a-z0-9])|\d{4,8}.*(?:确认码|验证码|动态码|校验码|口令|密码)", text, re.I)
                or re.search(r"^\s*(?:同意|确认|批准|提交吧|发吧|发送吧)(?:[吧了。！!\s]*$|\s*#?\d)", text)
                or re.search(r"\d{4,8}\s*(?:确认|批准|提交|发送)", text))


def interrupted_code(msg):
    # An explicitly conversational year is not a pending approval code.
    text = (msg.get("text") or msg.get("caption") or "").strip()
    if msg.get("conversation_number") and re.fullmatch(r"(19|20)\d{2}", text):
        return False
    return code_or_confirmation(text) and not msg.get("approval_action")


def transient(rc, stdout, stderr):
    return rc in (124, 429) or bool(re.search(
        r"network|connection|timed?\s*out|timeout|unavailable|socket|broken pipe|reset by peer|temporar|"
        r"\b(?:DNS|EOF|ECONN\w+|EAI_AGAIN|ETIMEDOUT|TLS|SSL|429|502|503|504)\b|quota|rate limit|网络|断网|连接|超时",
        (stderr + "\n" + stdout).lower(), re.I))


def waiting(state):
    rows = state.setdefault("waiting_requests", [])
    old = state.get("quota_wait") or {}
    batch = old.pop("pending_batch", None)
    if batch:
        old.pop("prompt_preview", None)
    if batch and not any(map(sensitive, batch)):
        rows.insert(0, dict(id=secrets.token_hex(8), batch=batch, legacy=True, notified=old.get("notified", False),
                            notify_at=old.get("notify_at") or 0, muted=not old.get("notify_enabled", True)))
    return rows


def buttons(row, head, *, offer=False, quiet_at=""):
    key = row["id"]
    def button(text, action):
        return dict(text=text, callback_data=f"quota:{action}:{key}")
    actions = [button("继续处理", "retry")] if head else []
    actions.append(button("取消这件事", "dismiss"))
    lines = [actions]
    if not offer and head:
        lines.append([button("不用提醒", "mute")])
        if quiet_at:
            lines[-1].insert(0, button(f"到{quiet_at}就提醒我", "immediate"))
    return {"inline_keyboard": lines}


def failure(state, batch, model, quota, now, notify_at, slow=False):
    rows = waiting(state)
    if quota:
        state["quota_wait"] = dict(model=model or "当前默认模型", exhausted_at=now,
                                   reset_at=quota.get("reset_at"), notify_at=notify_at)
    ref = batch[0].get("waiting_id")
    row = next((r for r in rows if r["id"] == ref), None)
    reason = "现在暂时用不了" if quota else "刚才用的时间太长，没做完" if slow else "刚才没连上"
    if any(map(sensitive, batch)):
        if row:
            row.update(retrying=False, notified=False, notify_at=notify_at)
        return reason + "，为稳妥起见，这次的消息不会自动重试。", None
    if not row:
        row = dict(id=secrets.token_hex(8))
        rows.append(row)
    row.update(batch=batch, retrying=False, notify_at=notify_at, notified=False, muted=False,
               reset_at=(quota or {}).get("reset_at"))
    estimate = (quota or {}).get("clock_zh")
    when = f"，预计{estimate}可以再试" if estimate else ""
    text = f"{reason}{when}。我记下了刚才的问题。"
    clock = quota["clock_zh"] if quota and quota.get("deferred_by_quiet") else ""
    return text, buttons(row, row is rows[0], quiet_at=clock)


def successful_call(state, model):
    waiting(state)
    cooldown = state.get("quota_wait") or {}
    if cooldown.get("model") == (model or "当前默认模型"):
        state["quota_wait"] = None


def finish(state, delivery):
    ref = delivery.get("waiting_id")
    if not ref:
        return
    rows = waiting(state)
    if rows and rows[0]["id"] == ref:
        if delivery["reply"].strip() in ("", "[SILENT]"):
            rows[0].update(retrying=False, notified=False)
        else:
            rows.pop(0)


def subject_of(msg):
    if quoted(msg):
        return ""
    raw = str(msg.get("text") or msg.get("caption") or msg.get("voice_text") or "").strip()
    picked = phrase(raw, "").rstrip("？。！")
    if picked:
        return picked
    if raw and not code_or_confirmation(raw):
        try:
            import turn_guard
            qual = turn_guard.extract_task_qualifier(raw, max_len=24).rstrip("？。！")
            if qual and len(qual) >= 2 and not re.search(r"https?://|apr_[0-9a-f]+", qual, re.I):
                return qual
        except (ImportError, ValueError, TypeError):
            # Qualifier extraction is optional fallback; returning empty string preserves generic notice.
            pass
    return ""


def notify(state, *, allowed_chat_id, send_text_fn, send_card_fn=None, now_ts=None):
    rows = waiting(state)
    now = time.time() if now_ts is None else now_ts
    if not rows:
        return False
    row = rows[0]
    if row.get("muted") or row.get("notified") or row["notify_at"] > now or row.get("retrying"):
        return False
    if any(map(sensitive, row["batch"])):
        return False
    msg = row["batch"][0]
    subject = subject_of(msg)
    text = f"之前你问的「{subject}」，现在要再试一次吗？" if subject else "之前没答完的问题，现在要再试一次吗？"
    if send_card_fn:
        result = send_card_fn(allowed_chat_id, text, buttons(row, True, offer=True))
    else:
        result = send_text_fn(allowed_chat_id, text)
    if result is False or isinstance(result, dict) and not result.get("ok"):
        return False
    row["notified"] = True
    return True


def callback(state, data, out):
    rows = waiting(state)
    _, action, key = (data + ":").split(":")[:3]
    row = next((r for r in rows if r["id"] == key or not key and r.get("legacy")), None)
    if not row or row.get("retrying"):
        return "这条消息已经处理过了。"
    if action == "dismiss":
        rows.remove(row)
        return "好，这件事就不继续了。"
    if action == "mute":
        row["muted"] = True
        return "好，这次就不提醒了。"
    if action == "immediate" and row.get("reset_at"):
        row.update(notify_at=row["reset_at"] + 30, muted=False)
        return "好，到预计的时间就提醒你。"
    if action != "retry" or out is None or row is not rows[0] or any(map(sensitive, row["batch"])):
        return "这条消息暂时不能重试。"
    row.update(retrying=True, notified=False, muted=False)
    out.extend(dict(msg, waiting_id=row["id"]) for msg in row["batch"])
    return "好，我再试一次。"


def release(state, batch):
    for row in waiting(state):
        if row["id"] == batch[0].get("waiting_id"):
            row.update(retrying=False, notified=False)


def invoke(run, cmd, cwd):
    try:
        return run(cmd, cwd)
    except (ConnectionError, TimeoutError):
        return 1, "", "network error"
    except OSError as exc:
        if transient(1, "", str(exc)):
            return 1, "", "network error"
        raise


def blocked_retry(update):
    batch = update.get("retry_batch")
    return batch and any(map(sensitive, batch))


def worker_failure(queue, update, send, model, notify_time):
    failure_info = update.get("worker_outage")
    if not failure_info:
        return False
    from telegram_inbox import message
    quota, now = failure_info["outage"], failure_info["at"]
    note, markup = failure(queue.state, [message(update)], queue.state.get("model_override") or model,
                           quota, now, quota.get("notify_at") or notify_time(now + 3600))
    queue.remove([update])
    send(note, reply_markup=markup)
    return True
