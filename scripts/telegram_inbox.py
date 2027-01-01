"""A single Telegram inbox. Only the live process has the unmasked originals."""
from collections import deque
from contextlib import contextmanager
import json
import re
import sys
import threading
import time

from approval_codes import BARE_CODE, confirmation_code
from owner_intents import message_intent, quoted
from io_utils import atomic_write_json


LOCK = threading.RLock()


def message(update):
    return update.get("message") or update.get("edited_message") or {}


def owner(update, chat):
    msg = message(update) or (update.get("callback_query") or {}).get("message") or {}
    return str((msg.get("chat") or {}).get("id", "")) == str(chat)


def unique(updates):
    return list({u["update_id"]: u for u in updates}.values())


def restore(state, restarting):
    with LOCK:
        items = unique(dict(u, update_id=u.get("update_id", -i))
                       for i, u in enumerate(state.get("pending_updates") or [], 1))
        if restarting:
            for item in items:
                if item.pop("parallel", False):
                    item["resend"] = True
        state["pending_updates"] = items
        if items:
            state["offset"] = max(int(state.get("offset", 0)), max(u["update_id"] for u in items) + 1)
        return [u for u in items if not u.get("parallel")]


class Inbox:
    def __init__(self, state, path, chat, sanitize):
        self.state = state
        self.path = path
        self.chat = chat
        self.sanitize = sanitize
        self.raw = {}
        self._seen_order = deque()
        self._seen_ids = set()
        self._regressed_sig = None
        self._regressed_hits = 0

    def _record_seen(self, uid):
        if uid in self._seen_ids:
            return
        self._seen_ids.add(uid)
        self._seen_order.append(uid)
        while len(self._seen_order) > 512:
            self._seen_ids.discard(self._seen_order.popleft())

    def pending(self):
        with LOCK:
            return [self.raw.get(u["update_id"], u) for u in self.state.get("pending_updates", [])
                    if not u.get("parallel")]

    def _commit(self, items, **changes):
        changes["pending_updates"] = items
        if self.path:
            atomic_write_json(self.path, {**self.state, **changes})
        self.state.update(changes)

    def _accept_fresh(self, fresh):
        if not fresh:
            return []
        accepted = [u for u in fresh if owner(u, self.chat)]
        saved = self.sanitize(accepted)
        with LOCK:
            items = unique([*self.state.get("pending_updates", []), *saved])
            self._commit(items, offset=max(u["update_id"] for u in fresh) + 1)
            self.raw.update((u["update_id"], u) for u in accepted)
            for u in fresh:
                self._record_seen(u["update_id"])
            self._regressed_sig = None
            self._regressed_hits = 0
        return accepted

    def receive(self, updates):
        """Checkpoint the whole poll, including the tail behind any control, before acknowledging it."""
        offset = int(self.state.get("offset", 0))
        fresh = unique(u for u in updates if u["update_id"] >= offset)
        return self._accept_fresh(fresh)

    def poll(self, fetch, timeout=0):
        offset = int(self.state.get("offset", 0))
        updates = fetch(offset, timeout) or []
        if not updates:
            with LOCK:
                self._regressed_sig = None
                self._regressed_hits = 0
            return []
        if any(u["update_id"] >= offset for u in updates):
            return self.receive(updates)
        # Telegram can regress update_id below a persisted offset; if two
        # consecutive polls return unseen updates all below offset, resync
        # offset to the returned batch so we acknowledge and process them.
        with LOCK:
            pending_ids = {u["update_id"] for u in self.state.get("pending_updates", [])}
            unseen = unique(
                u for u in updates
                if u["update_id"] not in self._seen_ids and u["update_id"] not in pending_ids
            )
            if not unseen:
                self._regressed_sig = None
                self._regressed_hits = 0
                return []
            min_id = min(u["update_id"] for u in unseen)
            sig = (offset, min_id)
            if self._regressed_sig == sig:
                self._regressed_hits += 1
            else:
                self._regressed_sig = sig
                self._regressed_hits = 1
            if self._regressed_hits < 2:
                return []
            print(
                f"[telegram_inbox] resyncing regressed offset {offset} -> {min_id} "
                f"({len(unseen)} unseen update(s))",
                file=sys.stderr,
                flush=True,
            )
        return self._accept_fresh(unseen)

    def remove(self, updates, **changes):
        ids = {u["update_id"] for u in updates}
        with LOCK:
            items = [u for u in self.state.get("pending_updates", []) if u["update_id"] not in ids]
            self._commit(items, **changes)
            for uid in ids:
                self.raw.pop(uid, None)

    def bind(self, update, key, resolve):
        """Nested controls belong to the queued update, never to the interrupted turn."""
        with LOCK:
            items = self.state.get("pending_updates", [])
            if update is not None:
                saved = next(u for u in items if u["update_id"] == update["update_id"])
                target = saved.get("callback_query") or message(saved)
            else:
                batch = self.state.get("in_flight_batch")
                if not batch:
                    return resolve()
                target = batch[0]
            if key not in target:
                target[key] = resolve()
                try:
                    self._commit(items)
                except Exception:
                    target.pop(key)
                    raise
            if update is not None:
                raw = update.get("callback_query") or message(update)
                raw[key] = target[key]
            return target[key]

    @contextmanager
    def processing(self, update, send):
        try:
            yield update
        except Exception:
            uid = update["update_id"]
            with LOCK:
                items = list(self.state["pending_updates"])
                saved = next((u for u in items if u["update_id"] == uid), None)
                if saved is None:
                    raise  # Already claimed: the in-flight retry budget applies.
                failures = saved.get("failures", 0) + 1
                if failures < 3:
                    self._commit([dict(u, failures=failures) if u is saved else u for u in items])
                    raise
                skipped = [*self.state.get("failed_updates", []), dict(saved, failures=failures)]
                self.remove([update], failed_updates=skipped[-20:])
            try:
                send("有一条消息连续三次没能处理，我已先放到一边，请核对后再发一次。")
            except Exception:
                pass

    def replace_callback(self, update, batch):
        uid = update["update_id"]
        with LOCK:
            self._commit([dict(update_id=uid, retry_batch=batch) if u["update_id"] == uid else u
                          for u in self.state["pending_updates"]])
            self.raw.pop(uid, None)

    def claim(self, updates, batch):
        self.remove(updates, in_flight_batch=batch,
                    in_flight_started_at=self.state.get("in_flight_started_at") or int(time.time()))

    def mark_worker(self, uid, active):
        with LOCK:
            items = list(self.state["pending_updates"])
            for i, item in enumerate(items):
                if item["update_id"] == uid:
                    items[i] = dict(item)
                    if active:
                        items[i]["parallel"] = True
                    else:
                        items[i].pop("parallel", None)
                    break
            self._commit(items)

    def finish_worker(self, uid, delivered):
        # A worker can finish while the main thread is preparing other state changes.
        # Modify only the last committed snapshot, never publish an unfinished turn.
        def settled(snapshot):
            items = []
            for item in snapshot["pending_updates"]:
                if item["update_id"] != uid:
                    items.append(item)
                elif isinstance(delivered, dict):
                    items.append(dict(item, parallel=False, worker_outage=delivered))
                elif not delivered:
                    items.append(dict(item, parallel=False, resend=True))
            return items

        with LOCK:
            if self.path:
                disk = json.loads(self.path.read_text())
                disk["pending_updates"] = settled(disk)
                atomic_write_json(self.path, disk)
            self.state["pending_updates"] = settled(self.state)
            self.raw.pop(uid, None)

    def submit(self, update, pool, **kwargs):
        uid = update["update_id"]
        self.mark_worker(uid, True)
        try:
            result = pool.try_submit(message(update), on_finished=lambda ok: self.finish_worker(uid, ok), **kwargs)
        except Exception:
            self.mark_worker(uid, False)
            raise
        if not result["accepted"]:
            self.mark_worker(uid, False)
        else:
            import owner_outcomes
            owner_outcomes.beside([message(update)], self.chat)
        return result["accepted"]


def control(msg):
    intent = message_intent(msg)
    if intent:
        return intent
    text = (msg.get("text") or "").strip()
    if not text.startswith("/") or is_media(msg) or quoted(msg):
        return None
    if text in {"/cases", "/sessions", "/pending", "/status", "/help", "/tutorial", "/start", "/new", "/stop", "/cancel"}:
        return text
    if text.split()[0] == "/tasks":
        return " ".join(text.split())
    if text.partition(" ")[0] in {"/auto", "/model", "/search"}:
        return text
    return None


def immediate(msg):
    return bool(control(msg))


def approval_cancel(msg):
    return (msg.get("text") or "").strip().rstrip("。！!") in {"取消", "算了"}


def notify_interrupted(update, send):
    if update.get("request_code"):
        send("刚才验证时中断了。如果还需要验证，请重新发一下验证码。")
        return True
    if not update.get("resend"):
        return False
    preview = message(update).get("text", "")[:36]
    send(f"刚才处理「{preview}」时中断了。如果还没收到结果，请把这条消息再发给我。")
    return True


def is_media(msg):
    return any(msg.get(k) for k in ("photo", "document", "voice", "audio", "video", "media_group_id"))


def challenge_text(msg, challenges):
    if not challenges or is_media(msg):
        return "", None
    text = (msg.get("text") or msg.get("caption") or "").strip()
    if not text or text.startswith("/"):
        return "", None
    if quoted(msg) and not BARE_CODE.fullmatch(text):
        return "", None
    active = challenges.get_active()
    if not active:
        return "", None
    status = active.get("status")
    if status == "WAITING_USER_CODE":
        return text, active
    if status == "POLLING_SMS":
        if (
            _login_quote(msg.get("reply_to_message"), active)
            or text.lower() in {"取消", "算了", "中止", "不用了", "cancel", "扫码", "换扫码", "改扫码", "二维码", "qr"}
            or re.search(r"验证码|校验码|动态码|授权码", text)
            or re.fullmatch(r"\d{6,8}", text)
        ):
            return text, active
    return "", None


def _login_quote(quote, active):
    if not quote:
        return False
    if active.get("message_id"):
        return quote.get("message_id") == active["message_id"]
    prompt = quote.get("text") or quote.get("caption") or ""
    return bool(prompt and (prompt == active.get("prompt") or
                re.search(r"验证码|登录验证|登录.*短信|图形码", prompt)))


def _quoted_destination(quote, active):
    if _login_quote(quote, active):
        return "login"
    if quote and re.search("确认码|提交|待批", quote.get("text") or quote.get("caption") or ""):
        return "approval"
    return ""


def _code_destination(quote, code, active, pending):
    if route := _quoted_destination(quote, active):
        return route
    matches = [r for r in pending if confirmation_code(r) == code]
    if matches:
        # When an active 4-digit graphic CAPTCHA challenge and a matching PENDING approval card coexist
        # without an explicit reply quote disambiguating the target, never auto-commit.
        if quote or (active and active.get("kind") == "captcha"):
            return "ask"
        units = {r.get("batch_unit") or r.get("batch_id") or r["approval_id"] for r in matches}
        return "approval" if len(units) == 1 else "ask"
    if any(code in r.get("retired_codes", []) or code == r["approval_id"][-4:] for r in pending):
        return "ask"
    return "login"


def destination(msg, text, active, pending):
    if msg.get("approval_action") or msg.get("commit_target"):
        return "approval"
    if bare := BARE_CODE.fullmatch(text):
        return _code_destination(msg.get("reply_to_message"), bare[1], active, pending)
    if re.match(r"^(?:确认提交|批准提交|确认发送|取消提交|取消发送|暂缓|作废|不发了|先不发|不用发了|修改|改一下|"
                r"(?:取消|确认|批准|算了)\s*#?\d)", text):
        return "approval"
    if pending and approval_cancel(msg):
        if active and active.get("status") == "WAITING_USER_CODE":
            return _quoted_destination(msg.get("reply_to_message"), active) or "login"
        return "approval"
    if pending and re.fullmatch(r"#?[1-9]\d{0,2}", text) and active.get("kind") in ("captcha", "user_choice"):
        if int(text.lstrip("#")) <= len(pending):
            return _quoted_destination(msg.get("reply_to_message"), active) or "ask"
    return "login"


def relay(msg, challenges, extract, send, store=None):
    text, active = challenge_text(msg, challenges)
    if not active:
        return False
    pending = store.list_records(status="PENDING") if store else []
    route = destination(msg, text, active, pending)
    if route == "approval":
        return False
    if route == "ask":
        send("这是登录验证码还是提交确认码？请直接回复登录提示或待确认的卡片。")
        return True
    return _deliver_challenge(challenges, active, text, extract, send)


def _deliver_challenge(challenges, active, text, extract, send):
    kind = str(active.get("kind") or "captcha").lower()
    bare = BARE_CODE.fullmatch(text)
    if text in {"取消", "算了", "中止", "不用了", "cancel"}:
        challenges.cancel_active()
        reply = "好，已经取消了。"
    elif kind == "user_choice":
        challenges.submit_reply(active["challenge_id"], text[:200])
        return True
    elif text.lower() in {"扫码", "换扫码", "改扫码", "二维码", "qr"} and kind in {"sms", "captcha"}:
        challenges.submit_code(active["challenge_id"], "__SWITCH_QR__")
        reply = "好，我来换成扫码登录。"
    elif code := extract(bare[1] if bare else text, kind):
        challenges.submit_code(active["challenge_id"], code)
        if active.get("pipe_name"):
            return True
        reply = "收到验证码了，我接着办。"
    else:
        return False
    # The challenge store has already accepted this input, even if Telegram is down.
    try:
        send(reply)
    except Exception:
        pass
    return True
