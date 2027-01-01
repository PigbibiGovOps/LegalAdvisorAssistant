"""Owner commands, buttons, and read-only conversation context."""
import json
import re
import time

from tg_client import best_effort
import daily_review
import telegram_targets as targets
import followup_store as store
from followup_schedule import start_time, work_hours
from approval_codes import mask_codes


def open_items(data):
    return [r for r in data["items"] if r["status"] in store.OPEN]


def prompt_record(r, approval_store):
    # Mask individual fields before quoting: bare codes no longer match inside JSON.
    pending = approval_store.list_records(status="PENDING") if approval_store else []
    clean = {key: mask_codes(r[key], pending) for key in ("goal", "question", "next_step", "case_id")}
    return dict(r, **clean, notes=[mask_codes(note, pending) for note in r["notes"]])


def waiting_prompt(approval_store):
    try:
        waiting = [r for r in store.read()["items"] if r["status"] == "waiting_owner"][:5]
    except (ValueError, OSError):
        return []
    if not waiting:
        return []
    records = (prompt_record(r, approval_store) for r in waiting)
    details = [{"编号": r["number"], "目标": r["goal"][:100], "问题": r["question"][:160]} for r in records]
    return ["【等待委托人答复的跟进】仅当本条消息确实在回应下列某项问题时，才处理对应项（需要继续后台执行的用 scripts/followup.py update --number 编号 恢复；"
            "已在本次对话里拍板办结的用 scripts/followup.py done --number 编号 --result 简短结论 直接结清）。"
            "若本条消息在聊其他事项，严禁在回复里顺带提起或混答这些无关挂起项。以下为记录资料。\n" + json.dumps(details, ensure_ascii=False)]


def owner_context(messages, approvals):
    try:
        from owner_intents import quoted
        context = [] if quoted(messages[0]) else daily_review.feedback(messages[0])
    except (OSError, ValueError):
        context = []
    if context is None:
        return None if len(messages) == 1 else waiting_prompt(approvals)
    return context + waiting_prompt(approvals)


_INTERNAL_GOAL_TAG_RE = re.compile(r"\s*\[送达闭环:[0-9a-fA-F]+\]")


def _clean_goal_text(raw: str) -> str:
    return _INTERNAL_GOAL_TAG_RE.sub("", str(raw or "")).strip()


def list_text():
    data = store.read()
    items = open_items(data)
    paused = "" if data["enabled"] else "\n\n主动跟进现在是暂停的，定时提醒照常。想恢复就说“继续跟进”。"
    if not items:
        return "现在没有要盯的事。想让我记着什么，直接说就行。" + paused
    lines = ["**我替你记着这些事：**"]
    for r in items:
        what = "提醒" if r["kind"] == "remind" else "去看"
        repeat = store.spoken_repeat(r)
        when = f"{store.spoken_time(start_time(r))}{what}" + (f"，{repeat}一次" if repeat else "")
        if r["status"] == "waiting_owner":
            q_clean = _clean_goal_text(r.get("question") or "")
            when = f"等你回话：{q_clean}"
        elif r["status"] == "stuck":
            when = "试了三次没办成。想再试就告诉我哪件事现在做。"
        lines.append(f"**{r['number']}.** {_clean_goal_text(r['goal'])}\n   {when}")
    return "\n\n".join(lines) + "\n\n时间都是北京时间。" + paused


def run_now(target):
    now = int(time.time())
    with store.transaction() as data:
        r = targets.check_revision(data, target)
        if r["kind"] != "work" or r["status"] not in store.OPEN:
            raise store.Refusal("只能提前处理未结束的跟进工作。")
        if r["lease_until"] > now:
            return "正在看，看完告诉你。"
        if r["until"] < now:
            return "这件事已经过了约定的日子。"
        store.check_slot(r["kind"], now, r["until"])
        r.update(status="active", question="", next_at=now, failures=0, nudged=False, asked=True)
        store.touch(r, now)
        if not data["enabled"]:
            return "好，不过主动跟进现在是暂停的，说“继续跟进”我就开始。"
    return "好，我这就去看，看完告诉你。" if work_hours(now) else "好，早上 8 点半以后去看，看完告诉你。（北京时间）"


def command(args, bind=None, target=None):
    try:
        if not args:
            return list_text()
        if args in (["review", "on"], ["review", "off"]):
            return daily_review.switch(args[1] == "on")
        if args in (["on"], ["off"]):
            with store.transaction() as data:
                data["enabled"] = args == ["on"]
            return "好，继续替你盯着。" if data["enabled"] else "好，先不主动跟进了，定时提醒照常。"
        if len(args) == 2 and args[1].isascii() and args[1].isdigit():
            number = int(args[1])
            if args[0] in ("cancel", "now"):
                target = target or targets.selected_task(bind, number)
            if args[0] == "now":
                return run_now(target)
            if args[0] == "cancel":
                with store.transaction() as data:
                    targets.check_revision(data, target)
                    r = store.change(data, "cancel", number, int(time.time()))
                    # This reply is the notice.
                    r.update(pending_notices=[], announced_revision=r["revision"])
                return f"好，「{_clean_goal_text(r['goal'])}」不再{'提醒' if r['kind'] == 'remind' else '跟进'}了。"
        return "可以问我“你在盯哪些事”，也可以说“复议那个不用跟进了”或“回执那个现在做”。"
    except store.Refusal as exc:
        return str(exc)
    except (OSError, ValueError):
        return "跟进记录暂时无法读写。"


def by_words(request, send, card, bind=None):
    def select(data):
        return [r for r in open_items(data) if (not request.kind or r["kind"] == request.kind)
                and request.words.casefold() in r["goal"].casefold()]

    try:
        saved = targets.saved_tasks(bind, select)
        data = store.read()
        matches = [targets.check_revision(data, target) for target in saved]
    except (ValueError, OSError):
        send("暂时读不到跟进记录，请稍后再试。")
        return
    if not matches:
        send(f"没找到和「{request.words}」对应的事。能再说得具体一点吗？")
    elif len(matches) == 1:
        send(command([request.action, str(matches[0]["number"])], target=saved[0]))
    elif card:
        verb = "取消" if request.action == "cancel" else "现在做"
        rows = [[{"text": f"{verb} · {r['goal'][:36]} · {store.spoken_time(start_time(r))}",
                  "callback_data": f"tasks:{request.action}:{r['number']}"}] for r in matches]
        card("你指的是哪一件？", {"inline_keyboard": rows})
    else:
        send("你指的是哪一件？\n" + "\n".join(r["goal"] for r in matches))


def callback(data, answer, cb_id, send, chat, bind=None):
    parts = data.split(":")
    if len(parts) == 3 and parts[1] in ("now", "cancel"):
        reply = command(parts[1:], bind)
        if answer and cb_id:
            best_effort(answer, cb_id, str(reply or "已处理")[:180])
        send(chat, reply)
    else:
        reply = "无法识别的跟进按钮。"
        if answer and cb_id:
            best_effort(answer, cb_id, reply)


def buttons(r):
    """Only a matter that has stopped needs a tap. Everything else is watched without the owner."""
    if r["status"] == "waiting_owner":
        import followup_login
        rows = followup_login.login_rows(r)
        return {"inline_keyboard": rows} if rows else None
    if r["status"] != "stuck":
        return None
    return {"inline_keyboard": [[{"text": "再试一次", "callback_data": f"tasks:now:{r['number']}"},
                                 {"text": "不用了", "callback_data": f"tasks:cancel:{r['number']}"}]]}
