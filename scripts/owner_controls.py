"""Bridge-only controls and the restricted subset available in main-turn replies."""
import os
from pathlib import Path
import re
import time

import autonomy_policy
import followup_controls as tasks
from io_utils import atomic_write_json
from owner_intents import TaskAction
from tg_client import best_effort, clear_buttons


_TAG = re.compile(r"\[(CONTROL(?:_BUTTON)?)\s*:\s*([^\]\n]*)\]", re.I)
_SAFE = {"pause_auto": "/auto off", "pause_followups": "/tasks off", "show_tasks": "/tasks",
         "show_pending": "/pending", "show_cases": "/cases"}
_BUTTONS = {"resume_auto": "恢复自动提交", "pause_auto": "暂停自动提交",
            "pause_followups": "暂停主动跟进", "resume_followups": "恢复主动跟进"}
_RESUME = "已恢复自动提交，我可以按约定发查询邮件、市场监管举报、实名热线投诉和晚间信访，诉讼、复议、撤诉、付款等其他事项仍等你确认。"


def acknowledger(answer):
    return (lambda *args: best_effort(answer, *args)) if answer else None


def owner_turn(message):
    return not (message.get("automatic") or message.get("forward_origin") or message.get("forward_date")
                or str(message.get("text", "")).startswith("[系统自动续跑]"))


def _literal_end(line):
    if fence := re.match(r"^(`{3,}|~{3,})", line):
        return fence[1]
    for start, end in (("“", "”"), ("「", "」"), ("『", "』"), ("‘", "’"), ('"', '"'), ("`", "`")):
        unclosed = line.count(start) % 2 if start == end else line.rfind(start) > line.rfind(end)
        if unclosed:
            return end
    return ""


def lines(reply):
    """Only a full plain line can carry a directive. Leave literal examples visible."""
    end = ""
    explaining = False
    for raw in reply.splitlines(keepends=True):
        line = raw.strip()
        if end:
            if end in line:
                end = ""
            yield raw, False
            continue
        end = _literal_end(line)
        plain = not end and not explaining and not raw.startswith(("    ", "\t", ">"))
        yield raw, plain
        if line and not _TAG.fullmatch(line):
            explaining = bool(re.search(r"(示例|例如|解释|比如|引用|原文|标签|指令|举例).*?(?:[:：]|如下|是)$", line))


def strip_tags(reply):
    return "".join(raw for raw, plain in lines(reply) if not (plain and _TAG.fullmatch(raw.strip()))).strip()


def _tags(reply):
    for line, plain in lines(reply):
        if plain and (match := _TAG.fullmatch(line.strip())):
            yield match.groups()


def auto(arg):
    path = Path(os.getenv("AUTONOMY_POLICY_FILE", "~/.config/legal-advisor/autonomy.json")).expanduser()
    policy = autonomy_policy.load_policy(path)
    if arg in {"off", "stop", "pause", "0"}:
        policy["enabled"] = False
        reply = "好，从现在起什么都不会自动提交，全部等你确认。想恢复时跟我说一声就行。"
    elif arg in {"on", "start", "resume", "1"}:
        policy["enabled"] = True
        reply = _RESUME
    else:
        return ("自动提交开着。" if policy["enabled"] else "自动提交已暂停，全部等你确认。"), policy["enabled"]
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, policy, mode=0o600)
    return reply, policy["enabled"]


def offer(text, action, send, card):
    if card:
        button = {"text": _BUTTONS[action], "callback_data": "control:" + action}
        card(text, {"inline_keyboard": [[button]]})
    else:
        send(text)


def callback(cb, chat, send, answer, clear, launch=None, store=None):
    if cb["data"].startswith("control:phone:"):
        import takeover_jobs
        return takeover_jobs.callback(cb, chat, send, answer, launch)
    if cb["data"].startswith("control:site:"):
        from login_permissions import callback as decide
        return decide(cb, chat, answer, clear, launch)
    sender = (cb.get("from") or {}).get("id", cb.get("sender"))
    action = cb["data"].removeprefix("control:")
    if str(sender) == chat and re.fullmatch("draft:[a-f0-9]{32}", action):
        if answer and cb.get("id"):
            best_effort(answer, cb["id"], "请核对草稿")
        from matter_conversation import answer as draft
        send(chat, draft("draft", store, key=action[6:]))
        clear_buttons(clear, chat, cb["message"].get("message_id"))
        return
    if action not in _BUTTONS or (sender is not None and str(sender) != chat):
        if answer and cb.get("id"):
            best_effort(answer, cb["id"], "这个按钮已失效。")
        return
    if answer and cb.get("id"):
        best_effort(answer, cb["id"], "已处理")
    arg = "on" if action.startswith("resume_") else "off"
    send(chat, auto(arg)[0] if action.endswith("_auto") else tasks.command([arg]))
    clear_buttons(clear, chat, cb["message"].get("message_id"))


def dispatch(command, *, send, plain, card, cases, pending, bind=None, store=None):
    if isinstance(command, TaskAction):
        tasks.by_words(command, plain, card, bind)
        return True
    name, _, arg = command.partition(" ")
    if name == "/auto-report":
        from matter_conversation import answer
        plain(answer(arg, store))
    elif name == "/revoke-login":
        from login_permissions import revoke
        plain(revoke(arg))
    elif name == "/auto":
        reply, enabled = auto(arg.strip().lower())
        offer(reply, "pause_auto" if enabled else "resume_auto", send, card)
    elif name == "/tasks":
        reply = tasks.command(arg.split(), bind)
        if arg in {"on", "off"}:
            offer(reply, "pause_followups" if arg == "on" else "resume_followups", plain, card)
        else:
            plain(reply)
    elif command == "/cases":
        send(cases())
    elif command == "/pending":
        plain(pending())
    else:
        return False
    return True


def directives(reply, delivery, dispatch_control, send, card):
    """Never pass a model-supplied argument to a command handler."""
    done = delivery.setdefault("controls_sent", [])
    if not delivery.get("owner_turn"):
        return
    for tag, raw in _tags(reply):
        action = raw.strip()
        if action in done:
            continue
        if tag.upper() == "CONTROL" and action in _SAFE:
            dispatch_control(_SAFE[action])
        elif tag.upper() == "CONTROL_BUTTON" and action == "resume_auto":
            offer("要恢复自动提交吗？等你确认后我再开启。", action, send, card)
        else:
            continue
        done.append(action)


def model_choice(arg, state, default):
    if not arg:
        current = state.get("model_override") or default
        return (f"现在用的是 {current}。" if current else "现在用的是默认模型。") + "想换的话，告诉我“模型换成”加上名字就行。"
    if arg.lower() in {"reset", "default", "clear"}:
        state["model_override"] = None
        return "已恢复默认模型。"
    if not re.fullmatch(r"[A-Za-z0-9._:-]{3,80}", arg):
        return "我没认出这个模型名。请核对一下，也可以说“恢复默认模型”。"
    state["model_override"] = arg
    return f"好，接下来用 {arg}。想换回来就说“恢复默认模型”。"


def status(state, clock):
    wait = state.get("quota_wait") or {}
    reset = wait.get("reset_at") if isinstance(wait, dict) else None
    if reset and float(reset) > time.time():
        return f"我在。模型的额度预计{clock(float(reset))}恢复，现在可以查案卷和提醒。"
    try:
        import json as _json
        import parallel_worker_pool as _pwp
        import turn_guard as _tg
        sp = _pwp.default_parallel_status_path()
        if sp.is_file():
            pdata = _json.loads(sp.read_text(encoding="utf-8"))
            tasks_list = pdata.get("tasks") if isinstance(pdata, dict) else None
            if isinstance(tasks_list, list) and tasks_list and (time.time() - float(pdata.get("updated_at") or 0)) < 1800:
                quals = []
                for item in tasks_list[:3]:
                    pv = str((item or {}).get("preview") or "").strip()
                    q = _tg.extract_task_qualifier(pv) or pv[:16]
                    if q and q not in quals:
                        quals.append(q)
                if len(quals) >= 2:
                    joined = "、".join(f"「{x}」" for x in quals)
                    return f"还在帮你办这 {len(quals)} 件事：{joined}，哪件先出结果我就先发你。"
                if len(quals) == 1:
                    return f"还在帮你办「{quals[0]}」，有结果我就告诉你。"
    except Exception:
        pass
    return "我在，有什么要我办的？"
