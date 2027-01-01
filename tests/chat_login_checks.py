import isolated_home  # noqa: F401
import datetime as dt
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import threading
import time
from unittest.mock import Mock, patch

import chat_activity
import chat_login
import followup_runner
import login_feedback
import login_router
import one_go_checks
import ops_output
import parallel_worker_pool
import telegram_agy_bridge as br
import turn_guard

NAME = "全国行政复议服务平台"
ASK = "帮我登录" + NAME
SUCCESS = ["好，我来登录" + NAME + "。", NAME + "登好了。"]
WEB = "web:demo|https://xzfy.moj.gov.cn/"
WORDY = ("好的，马上为您拉起全国行政复议服务平台的登录流程。\n\n\n\n[LOGIN_BUTTON: " + WEB +
         "]\n\n稍等几秒，系统会先检查现有登录态并优先尝试自动登录；如果平台弹出滑块验证、扫码或短信核验，"
         "这里会直接发提示或安全操作链接给您配合完成。\n\n我还能帮您预填示例申请和五份附件。")


class Chat:
    def __init__(self, root):
        self.root = root
        self.now = 18 * 3600 + 32 * 60
        self.sent, self.agent, self.logins, self.cards, self.times = [], [], [], [], []
        self.answer = WORDY
        self.result = (0, '{"ok":true,"status":"AUTH_OK"}', "")
        self.during = lambda: None
        self.args = dict(workspace=root, model=None, mode=None, agy_bin="agy", extra_dirs=[],
                         exec_agy_fn=self.execute, send_text_fn=self.send, send_card_fn=self.card)

    def send(self, chat, text):
        self.sent.append(text)
        self.times.append(self.now)

    def card(self, chat, text, kb):
        self.cards.append(kb)
        self.send(chat, text)

    def execute(self, cmd, cwd):
        if "-p" in cmd:
            self.agent.append(cmd)
            self.now += 120
            return 0, json.dumps(dict(response=self.answer, conversation_id="temporary")), ""
        self.logins.append(cmd)
        self.during()
        self.now += 4
        return self.result

    def ask(self, text=ASK, *, worker=False, age=0, **extra):
        msg = dict(chat={"id": 1}, text=text, date=self.now-age, **extra)
        with patch("time.time", side_effect=lambda: self.now):
            if worker:
                pool = parallel_worker_pool.ParallelWorkerPool(status_path=self.root / "workers")
                pool.try_submit(msg, chat_id="1", **self.args)
                pool.wait_all()
            else:
                br.handle_message_batch([msg], "1", {}, now_fn=lambda: self.now, **self.args)


def direct(root, check):
    for worker in (False, True):
        chat = Chat(root)
        t0 = chat.now
        chat.ask(worker=worker)
        check(f"Login transcript, no agent or continuation, worker={worker}",
              chat.sent == SUCCESS and not chat.cards and len(chat.logins) == 1 and not chat.agent
              and chat.times[0] - t0 < 2 and "web-login" in chat.logins[0] and not br._post_login_resume_path().exists())
        chat = Chat(root)
        chat.ask("帮我登录示例新站", worker=worker)
        check(f"Unknown goes to agent, slow button reply starts now, worker={worker}",
              chat.sent == SUCCESS and not chat.cards and len(chat.agent) == len(chat.logins) == 1
              and not br._post_login_resume_path().exists())


def variants(root, check):
    for text in ("登一下行政复议", NAME + "登录一下", "重新登录xzfy.moj.gov.cn", "登录行政复议试试"):
        chat = Chat(root)
        chat.ask(text)
        check("Direct lookup " + text, chat.sent == SUCCESS and not chat.agent
              and br.should_bypass_coalesce(dict(text=text)))
    chat = Chat(root)
    chat.ask("登录12315")
    check("Configured adapter route", "12315" in chat.logins[0] and "login" in chat.logins[0])
    for key in ("womail", "gd_ysqgk"):
        chat = Chat(root)
        chat.ask("登录" + br._login_channel_label(key))
        check("Recognize the bridge's own name for " + key, not chat.agent and key in chat.logins[0])
    chat = Chat(root)
    chat.ask(age=7200)
    check("Stale delivery waits for a tap", not chat.logins and len(chat.cards) == 1)
    chat = Chat(root)
    chat.ask(forward_origin={"type": "user"})
    check("Forward has no login authority", not chat.logins and not chat.cards)
    chat = Chat(root)
    chat.answer = "我还没找到官网，请告诉我网址。"
    chat.ask("登录未知站点")
    check("Unknown site can be researched", len(chat.agent) == 1 and not chat.logins and chat.sent == [chat.answer])


def discovery(root, check):
    cases = root / "cases"
    cases.mkdir()
    sessions = root / "sessions"
    (sessions / "states").mkdir(parents=True)
    (sessions / "states" / "local.state.json").write_text(json.dumps({"landing_url": "https://used.example.org/user?q=a"}))
    (root / "learned").write_text(json.dumps([dict(channel="example", portal_url="https://first.example.org/path",
                                                  display_name="示例甲平台", short_name="示例")]))
    for i, stage in enumerate(("active", "closed")):
        (cases / f"sample{i}.json").write_text(json.dumps(dict(case_id=f"sample{i}", stage=stage,
            case_refs=dict(portal_name="示例乙平台", short_name="示例", portal_url=f"https://second{i}.example.org/"))))
    with patch.dict(os.environ, ADVISOR_SESSION_DIR=str(sessions), PORTAL_PLAYBOOK_FILE=str(root / "learned")):
        chat = Chat(root)
        chat.args.update(case_state_dir=cases)
        chat.ask("登录示例")
        check("Two matching sites ask exactly once", chat.sent == ["你想登录示例甲平台还是示例乙平台？"]
              and not chat.agent and not chat.logins)
        for name, host in (("示例甲", "first"), ("示例乙", "second0"), ("used.example.org", "used")):
            rows = login_router.resolve(name, sessions, cases)
            check("Learned, open matter and previous site " + name,
                  len(rows) == 1 and rows[0]["spec"].endswith(f"https://{host}.example.org/"))


def more(root, check):
    for text in (ASK + "然后提交申请", "查一下行政复议的进度"):
        chat = Chat(root)
        chat.answer = WORDY.replace("LOGIN_BUTTON", "START_LOGIN")
        chat.ask(text)
        rec = br.consume_ready_post_login_resume()
        check("One continuation only without permanent login chatter " + text, chat.sent == [] and len(chat.agent) == 1
              and rec and rec["user_prompt"] == text and not br.consume_ready_post_login_resume())
        msg = chat_login.continuation(rec, "1")
        state = {"conversation_id": "unrelated"}
        context = root / "notice"
        context.write_text("不要查的另一案")
        chat.answer = "查到结果了。"
        br.handle_message_batch([msg], "1", state, proactive_context_file=context, **chat.args)
        cmd = chat.agent[-1]
        scope = turn_guard.scope_env(msg)["ADVISOR_SCOPE"]
        check("Isolated agent gets only original request", text in cmd[2] and "禁止打开其他" in cmd[2]
              and "另一案" not in cmd[2] and "--conversation" not in cmd and state["conversation_id"] == "unrelated"
              and context.exists() and chat.sent == [chat.answer]
              and not turn_guard.permitted("advisor_ops", ["check-cases", "--channel", "petition"], scope))
    # Live mid-task login sends one ephemeral progress message, edits in place if slow, and deletes it on finish.
    live_sent = []
    live_reply = chat_login.Reply(WEB, NAME, "查一下行政复议的进度", live_sent.append, None)
    live_reply.destination = ("mock", "chat")
    live_reply.progress_id = 31
    live_proc = Mock(returncode=0)
    live_proc.poll.return_value = None
    live_proc.communicate.side_effect = [subprocess.TimeoutExpired("login", 40), ('{"ok":true,"status":"AUTH_OK"}', "")]
    with patch("tg_client.tg_edit_text") as edit_msg, patch("tg_client.tg_delete_message") as del_msg, \
            patch("chat_login.ready", return_value=True):
        live_reply.watch(live_proc, ExitStack(), None)
    check("Live mid-task login edits ephemeral progress in place and deletes without permanent chatter",
          edit_msg.call_count == 1 and edit_msg.call_args.args[2] == 31
          and del_msg.call_count == 1 and del_msg.call_args.args[-1] == 31 and live_sent == [])
    br._post_login_resume_path().write_text(json.dumps(dict(user_prompt=ASK, status="LOGIN_OK", expires_at=1e12)))
    check("Discard old login-only continuation", br.consume_ready_post_login_resume() is None)


def failures(root, check):
    with patch.dict(os.environ, CHAT_LOGIN="1"), patch.object(chat_login, "_site_reason", ""):
        login_feedback.Feedback().inspect([], ["账号或密码错误，敏感文字"])
        result = ops_output.auth_status(dict(ok=False, status="AUTH_REQUIRED"))
    chat = Chat(root)
    chat.result = 2, json.dumps(result), ""
    chat.ask()
    check("One failure in site words", chat.sent == SUCCESS[:1] + [NAME + "提示“账号或密码错误”。"] and len(chat.cards) == 1)
    data = chat.cards[0]["inline_keyboard"][0][0]["callback_data"]
    chat.result = 0, '{"status":"AUTH_OK"}', ""
    br.handle_callback_query(dict(data=data, message=dict(chat=dict(id=1))), allowed_chat_id="1", state={},
                             send_text_fn=chat.send, approval_store=None, exec_login_fn=chat.execute)
    check("Private retry works without resuming", chat.sent[-2:] == SUCCESS and len(chat.logins) == 2
          and "|" not in data and br.consume_ready_post_login_resume() is None)
    reply = chat_login.Reply(WEB, NAME, "", chat.sent.append, None)
    proc = Mock(returncode=0)
    proc.poll.return_value = None
    proc.communicate.side_effect = [subprocess.TimeoutExpired("login", 40), (chat.result[1], "")]
    with chat_activity.foreground():
        lease = ExitStack()
        lease.enter_context(chat_activity.foreground())
        reply.watch(proc, lease, None)
    check("Slow login only one update", chat.sent[-2:] == [f"还在登录{NAME}，暂时没收到网站的确认。", f"{NAME}登好了。"]
          and proc.communicate.call_args_list[0].kwargs["timeout"] == 40)
    reply.destination = ("mock", "chat")
    proc.communicate.side_effect = [subprocess.TimeoutExpired("login", 40), (chat.result[1], "")]
    with patch("tg_client.tg_send_text_id", return_value=17) as show, patch("tg_client.tg_delete_message") as clear:
        reply.watch(proc, ExitStack(), None)
        check("Clear slow login progress after answer", show.call_count == 1 and clear.call_args.args[-1] == 17
              and chat.sent[-1] == f"{NAME}登好了。")
    raw = "第一段\n[APPROVAL_CARD: sample]\n\n[LOGIN_BUTTON: womail]\n\n\n[START_LOGIN: womail]\n\n最后一段"
    clean = br.extract_and_strip_directives(raw, root)[0]
    check("Strip whole directive line", br.extract_and_strip_login_buttons("甲\n[LOGIN_BUTTON: womail]\n乙")[0] == "甲\n乙")
    check("No empty tag gaps", br.extract_and_strip_login_buttons(clean)[0] == "第一段\n\n最后一段")


def unsolicited(root, check):
    chat = Chat(root)
    arrived = threading.Event()
    def send_later():
        arrived.set()
        followup_runner.delivered(lambda text, kb: chat.sent.append(text), "明天开庭。")
    thread = threading.Thread(target=send_later)
    def during():
        thread.start()
        arrived.wait(1)
        check("Unasked message waits inside login", chat_activity.busy() and chat.sent == SUCCESS[:1])
    chat.during = during
    chat.ask()
    thread.join(2)
    today = dt.date(2026, 12, 27)
    check("Unasked message follows answer", chat.sent == SUCCESS + ["明天开庭。"])
    due = dict(name="提交证据", who="owner", date=today.isoformat())
    check("Only real due-today dates bypass", chat_activity.due_today(due, today)
          and not chat_activity.due_today(dict(due, provisional=True), today)
          and not chat_activity.due_today(dict(due, name="跟进核查"), today))


def limits(root, check):
    log = root / "conv" / ".system_generated" / "logs" / "transcript.jsonl"
    log.parent.mkdir(parents=True)
    clock = [0]
    call = dict(type="PLANNER_RESPONSE", tool_calls=[dict(name="run_command", args={"cmd":"advisor_ops.py check-cases"})])
    result = dict(type="TOOL_RESULT", content=dict(ok=True, count=3))
    error = dict(type="TOOL_RESULT", error="网站错误")
    def write(*rows):
        with log.open("a") as f:
            for row in rows:
                f.write(json.dumps(row) + "\n")
    budget = turn_guard.Turn(dict(text="查一下进度"), root, lambda: clock[0])
    cmd = ["agy", "--conversation", "conv"]
    budget.observe(cmd)
    write(call, result, call, error)
    check("First failure allowed", not budget.stop())
    write(call, error)
    check("Two failures allow recovery", not budget.stop() and "3条记录" in budget.partial())
    write(*[call, error] * 4)
    check("Five of six repeated failures stop", budget.stop())
    with patch.dict(os.environ, ADVISOR_TURN_DIR=str(root)):
        ran = []
        for i in range(3):
            try:
                with turn_guard.attempt("advisor_ops", ["check-cases"]) as record:
                    ran.append(i)
                    record(dict(rc=1, stderr="unavailable"))
            except ValueError:
                pass
        check("Third identical CLI never executes", ran == [0, 1])
        ran = []
        def failed():
            ran.append(1)
            print(json.dumps(dict(ok=False, error="unavailable")))
            return 0
        with patch("sys.stdout"):
            for _ in range(3):
                turn_guard.run_local(failed, "advisor_ops", ["check-inbox"])
        check("Logical CLI failure counted even with zero exit", len(ran) == 2)
    for auto in (True, False):
        clock[0] = 0
        turn = turn_guard.Turn(dict(text="查一下进度", automatic=auto), root, lambda: clock[0])
        turn.observe(cmd)
        write(call, result, dict(type="TOOL_RESULT", content="登录信访", tool_calls=[dict(name="login")]))
        clock[0] = 299
        check("No tool-output label", not turn.stop() and turn.stage() == "正在帮你查询，已经 4 分钟")
        clock[0] = 300
        check("Work after a login is not cut at five minutes " + str(auto), not turn.stop() and "3条记录" in turn.partial())
        clock[0] = 599
        check("No new results for five minutes", turn.stop())
    clock[0] = 0
    turn = turn_guard.Turn(dict(text="你好"), root, lambda: clock[0])
    clock[0] = 119
    early = turn.stage()
    turn.again(cmd)
    clock[0] = 200
    check("A long wait shows its minutes, also after a fresh start", early == turn_guard.NEUTRAL
          and br._format_live_progress_text(turn.stage(), 0) == "我还在处理，已经 3 分钟，好了告诉你。")
    check("Stop still works", br.is_stop_command({"text":"停"}))


def progress(root, check):
    now = [0]
    proc = Mock(stdout=None, stderr=None, returncode=0)
    proc.poll.side_effect = lambda: None if now[0] < 300 else 0
    events = []
    with patch.object(br.subprocess, "Popen", return_value=proc), patch.object(br.launcher, "enabled", return_value=False), \
            patch("time.monotonic", side_effect=lambda: now[0]), patch("time.sleep", side_effect=lambda s: now.__setitem__(0, now[0]+1)):
        br._run_with_keepalive(["agy"], str(root), None, stage_fn=lambda: "正在帮你查询" if now[0] < 50 else "正在帮你登录",
            progress_start_fn=lambda s: events.append((now[0], s)) or 17,
            progress_edit_fn=lambda n, s: events.append((now[0], n, s)), progress_clear_fn=lambda n: events.append(("del", n)))
    check("One edited line after 45 seconds, no elapsed or hints, then deleted",
          events[0] == (45, "正在帮你查询，好了告诉你。") and events[-1] == ("del", 17)
          and any(e[1:] == (17, "正在帮你登录，好了告诉你。") for e in events)
          and not any(any(k in str(e[-1]) for k in ("秒", "并行", "「停」")) for e in events))
    # Short Q&A turns (<45s) rely on Telegram typing indicator with zero placeholder bubbles.
    now_short = [0]
    proc_short = Mock(stdout=None, stderr=None, returncode=0)
    proc_short.poll.side_effect = lambda: None if now_short[0] < 30 else 0
    short_events = []
    with patch.object(br.subprocess, "Popen", return_value=proc_short), patch.object(br.launcher, "enabled", return_value=False), \
            patch("time.monotonic", side_effect=lambda: now_short[0]), patch("time.sleep", side_effect=lambda s: now_short.__setitem__(0, now_short[0]+1)):
        br._run_with_keepalive(["agy"], str(root), None, stage_fn=lambda: "正在结合案卷和法规核对",
            progress_start_fn=lambda s: short_events.append(s) or 19,
            progress_edit_fn=lambda n, s: short_events.append((n, s)), progress_clear_fn=lambda n: short_events.append(("del", n)))
    check("Short turn (<45s) emits zero progress chatter", short_events == []
          and br._infer_initial_stage_from_prompt("分项和兜底也看不出来咨询吧") == "正在结合案卷和法规核对")


def interrupted(root, check):
    for auto in (False, True):
        now = [0]
        proc = Mock(stdout=None, stderr=None, returncode=0)
        proc.poll.return_value = None
        def stop(*_):
            proc.poll.return_value = -15
        sent = []
        msg = dict(text="查一下示例平台的进度", chat={"id": 1}, automatic=auto)
        with patch.object(br.subprocess, "Popen", return_value=proc), patch.object(br.launcher, "enabled", return_value=False), \
                patch("time.monotonic", side_effect=lambda: now[0]), patch.object(br, "_kill_process_group", side_effect=stop), \
                patch("time.sleep", side_effect=lambda s: now.__setitem__(0, now[0]+5)):
            br.handle_message_batch([msg], "1", {}, root, "agy", None, None, lambda _, t: sent.append(t),
                                    now_fn=lambda: now[0], extra_dirs=[])
        # Without a transcript the silence of an owner's turn proves nothing for a longer time.
        check("A cutoff sends one answer " + str(auto), now[0] == 1500
              and sent == ["你说的「查一下示例平台的进度」，结果还没确认，已排入后台 2 分钟内自动续跑，不用重发。"] and proc.wait.called)
    chat = Chat(root)
    chat.answer = "[SILENT]"
    chat.ask("帮我查进度")
    check("No silent agent result", len(chat.sent) == 1 and "没能" in chat.sent[0])


def urgent(root, check):
    import quiet_messages
    today = dt.date(2026, 12, 27)
    item = dict(name="提交证据", summary="示例", days_left=0, date=today.isoformat(), who="owner")
    first = quiet_messages.deadline(item)
    raw = first + "\n明天还有事。"
    sent = []
    send = lambda s, reply_markup: sent.append((s, reply_markup)) or True
    with patch.object(chat_activity, "recent", return_value=True), \
            patch.object(chat_activity, "hold", side_effect=lambda text, markup=None: sent.append(("held", text, markup)) or True):
        chat_activity.watch_delivery(send, raw, raw, [item], today, "button")
    check("Only today's deadline can interrupt", sent == [(first, None), ("held", "明天还有事。", "button")])


    rows = [dict(item, title=f"合同案{i}") for i in range(5)]
    rows += [dict(item, days_left=1, date="2026-12-28", title="租赁案")]
    raw = "\n".join(quiet_messages.duty_lines(rows))
    sent.clear()
    with patch.object(chat_activity, "recent", return_value=True), \
            patch.object(chat_activity, "hold", side_effect=lambda text, markup=None: sent.append(("held", text, markup)) or True):
        chat_activity.watch_delivery(send, raw, raw, rows, today, None)
    check("Every duty today can interrupt", sent == [("\n".join(quiet_messages.duty_lines(rows[:-1])), None),
          ("held", "租赁案的证据明天（12 月 28 日）截止，要尽快交。", None)])


def one_topic(root, check):
    """A notice about another matter never lands inside a conversation."""
    home = root / "one-topic"
    home.mkdir()
    sent = []
    send = lambda text, reply_markup=None: sent.append((text, reply_markup)) or True
    with patch.object(chat_activity, "private_dir", return_value=home):
        chat_activity.watch_delivery(send, "甲案有新通知。", "甲案有新通知。", [], dt.date(2026, 12, 27), None)
        check("A notice goes out at once when nobody is talking", sent == [("甲案有新通知。", None)])
        with chat_activity.foreground():
            pass
        for _ in range(2):
            chat_activity.watch_delivery(send, "乙案有新通知。", "乙案有新通知。", [], dt.date(2026, 12, 27), "button")
        chat_activity.release(send)
        check("Right after an answer it waits", len(sent) == 1)
        now = time.time()
        with patch.object(chat_activity.time, "time", return_value=now + 601):
            chat_activity.release(lambda *_: False)
            chat_activity.release(send)
            chat_activity.release(send)
        check("Ten quiet minutes later it arrives once with its button", sent[1:] == [("乙案有新通知。", "button")])
        chat_activity.hold("丙案有新通知。")
        with patch.object(chat_activity.time, "time", return_value=now + 2800):
            os.utime(home / "owner-reply.lock", (now + 2790, now + 2790))
            with chat_activity.foreground():
                chat_activity.release(send)
            held = len(sent) == 2
            os.utime(home / "owner-reply.lock", (now + 2790, now + 2790))
            chat_activity.release(send)
        check("A long conversation delays it by 45 minutes at most, never into a running answer",
              held and sent[2:] == [("丙案有新通知。", None)])


def saved_wish(root, check):
    import followup_store as store
    wish = "等甲市案件出结果去乙市起诉"
    def ask(text, goal=None, **more):
        with patch.dict(os.environ, FOLLOWUPS_FILE=str(root / f"wish-{time.monotonic_ns()}")), \
                patch.object(turn_guard, "schedule_work", return_value=True) as again:
            turn = turn_guard.Turn(dict(text=text), root, lambda: 0)
            if goal:
                now = int(time.time())
                store.execute("add", kind="work", goal=goal, at=now + 86400, every_days=7, **more)
            return turn.continue_later(), again.called
    goal = "跟进甲市案件结果，之后准备向乙市法院起诉"
    check("A saved wish ends a stalled turn without a second run", ask(wish, goal) == ("好，记下了。", False))
    check("Without a saved follow-up the work continues", ask(wish)[1])
    check("Another matter or an internal look is no answer", ask(wish, "盯着丙公司退款")[1] and ask(wish, goal, source="bot")[1])
    check("Work to do now continues", all(ask(text, goal)[1] for text in (
        "先查一下甲市案件，再盯着结果", "写好起诉状，等甲市案件结果", "盯着甲市案件结果和丙公司退款", "盯着甲市案件，现在到哪一步了？")))


def long_work(root, check):
    """A turn that works is never cut for being slow, whatever the CLI calls its steps."""
    log = root / "work" / ".system_generated" / "logs" / "transcript.jsonl"
    log.parent.mkdir(parents=True)
    clock = [0]
    def step(**row):
        with log.open("a") as out:
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
    text = "接着办甲市的行政复议申请。填好、传好材料，把预览和确认码发给我。"
    step(type="USER_INPUT", content="<USER_REQUEST>\n提示 " + text + "\n</USER_REQUEST>")
    turn = turn_guard.Turn(dict(text=text), root, lambda: clock[0])
    turn.observe(["agy", "-p", "提示 " + text])
    cut = False
    for n in range(8):
        clock[0] += 170
        step(type="PLANNER_RESPONSE", tool_calls=[dict(name="view_file", args=dict(path=f"附件{n}"))])
        step(type="VIEW_FILE", content=f"第{n}份材料")
        cut |= turn.stop()
    check("Reading many files with one tool is progress", turn.cid == "work" and not cut)
    step(type="PLANNER_RESPONSE", tool_calls=[dict(name="run_command", args=dict(CommandLine="long"))])
    turn.started = clock[0]
    turn.stop()
    clock[0] += 599
    waited = not turn.stop()
    clock[0] += 1
    check("A running tool gets ten minutes", waited and turn.stop())
    again = turn_guard.Turn(dict(text=text), root, lambda: clock[0])
    again.observe(["agy", "--conversation", "work"])
    for _ in range(6):
        step(type="PLANNER_RESPONSE", tool_calls=[dict(name="view_file", args=dict(path="同一份"))])
        step(type="VIEW_FILE", content="同样内容")
        clock[0] += 70
        stopped = again.stop()
    check("Repeating the same step is no progress", stopped)
    with patch.dict(os.environ, FOLLOWUPS_FILE=str(root / "long-work")), patch("private_trace.private_dir", return_value=root):
        said = turn.continue_later()
        import followup_store as store
        saved = store.read()["items"]
        shown = (root / "turn-trace.json").read_text()
    check("A request that mentions a code still continues with qualifier",
          "甲市的行政复议申请" in said and said.endswith("已排入后台 2 分钟内自动续跑，不用重发。") and len(saved) == 1)
    check("The trace has names and times only", "VIEW_FILE" in shown and "材料" not in shown and "附件" not in shown)
    check("Codes themselves are never stored", all(turn_guard.secret(t) for t in ("1234", "确认码 8841", "验证码是384756", "密码：Abc123", "登录密码是a!b@c#，帮我处理待办"))
          and not any(turn_guard.secret(t) for t in (text, "收到验证码告诉我", "2026年的案子怎么样了")))
    with patch.object(turn_guard, "schedule_work", return_value=False):
        check("If it cannot continue by itself it says how", "回我「继续」" in turn.continue_later())


def patience(check):
    import subprocess
    import chat_login
    from unittest.mock import MagicMock, patch
    reply = chat_login.Reply("web:demo|https://portal.gov.cn/", "示例平台", "", MagicMock(), None)
    late = subprocess.TimeoutExpired("login", 1)
    proc = MagicMock()
    proc.communicate.side_effect = [late] * 30 + [("{}", "")]
    with patch.object(reply, "pending", return_value=True):
        check("A login waits while the owner still works on the phone page", reply.outlast(proc, None) == "{}")
    proc.communicate.side_effect = [late] * 3
    try:
        with patch.object(reply, "pending", return_value=False):
            reply.outlast(proc, None)
        ended = False
    except subprocess.TimeoutExpired:
        ended = proc.communicate.call_count == 32
    check("Without the owner the first limit ends it", ended)
    check("The same site under another name counts as pending",
          chat_login.same_site("web:x|https://portal.gov.cn/login", reply.spec)
          and not chat_login.same_site("court_online", reply.spec) and not chat_login.same_site("", ""))


def run(root, check):
    patience(check)
    one_topic(root, check)
    path = root / "chat_login"
    path.mkdir()
    with patch("time.time", return_value=66720), patch.dict(os.environ, POST_LOGIN_RESUME_FILE=str(path / "resume"), FOLLOWUPS_FILE=str(path / "followups")):
        for fn in (routing, long_turn, beside, form_words, direct, variants, discovery, more, failures, unsolicited, limits, progress, interrupted, urgent, saved_wish, long_work, one_go_checks.run):
            fn(path, check)


def routing(root, check):
    with patch.object(login_router.private_trace, "read", return_value=[]) as logs, patch.dict(os.environ, {"HOME": str(root)}, clear=True):
        matches = login_router.resolve("信访", root / "empty", root / "none")
        gd = next(row for row in matches if row["spec"] == "petition:guangdong")
        check("All possible regional portals in one question", "广东" in login_router.question(matches)
              and all(row["spec"].startswith("petition:") for row in matches))
        logs.return_value = [dict(host=gd["host"], reason="ok")]
        check("Recent use wins", login_router.resolve("信访", root / "empty", root / "none")[0]["spec"] == gd["spec"]
              and len(login_router.resolve("信访", root / "empty", root / "none")) == 1)
        logs.return_value = []
        account = login_router.login_sites.configured("https://" + gd["host"])
        with patch.dict(os.environ, {account.upper()+"_USER":"example", account.upper()+"_PWD":"sample"}):
            check("Saved account wins a tie", [r["spec"] for r in login_router.resolve("信访", root / "empty", root / "none")]
                  == [gd["spec"]])


def long_turn(root, check):
    import followup_store
    from types import SimpleNamespace
    clock = [0]
    msg = {"text":"帮我起草申请书"}
    job = turn_guard.Turn(msg, root, lambda: clock[0])
    job.observe(["agy"])
    job.temp = SimpleNamespace(name=str(root))
    for n in range(1, 6):
        clock[0] = n * 250
        if n == 1:
            job.record(dict(tool_calls=[dict(name="search")]))
        elif n == 2:
            job.record(dict(type="TOOL_RESULT", content="新结果"))
        elif n == 3:
            job.record(dict(type="FILE_WRITTEN", path="draft"))
        else:
            with patch.dict(os.environ, ADVISOR_TURN_DIR=str(root)):
                turn_guard.page_progress()
        check(f"Owner work progresses at {clock[0]}", not job.stop())
    clock[0] = 1500
    check("Owner hard cap despite progress", job.stop())
    with patch.dict(os.environ, FOLLOWUPS_FILE=str(root / "long")):
        answer = job.continue_later()
        r, = followup_store.read()["items"]
        check("Durable continuation without duplicate announcement", r["goal"] == msg["text"]
              and "已填好部分内容" in r["next_step"] and not r["pending_notices"]
              and answer == "你要填的表，已填好部分内容，还没填完，已排入后台 2 分钟内自动续跑，不用重发。")
    q_multi = turn_guard.extract_task_qualifier("统一网关部署好了。（2026）示0000行初1234号案的上诉状请预填。", max_len=20)
    check("Multi-sentence prompt extracts specific case qualifier", "1234号" in q_multi)
    named_pause = turn_guard.partial_text(
        {"text": "请把（2026）示0000行初1234号行政二审上诉表填好"}, ["已填好部分内容"], True, True
    )
    check("Named form pause includes case qualifier and auto-resume hint",
          "1234号" in named_pause and "已排入后台 2 分钟内自动续跑，不用重发。" in named_pause)
    clock[0] = 0
    turn = turn_guard.Turn(dict(text="登录示例站"), root, lambda: clock[0])
    clock[0] = 299
    turn.advance("step")
    clock[0] = 300
    check("Login stays capped", turn.expired())
    turn = turn_guard.Turn(msg, root, lambda: clock[0])
    for _ in range(4):
        for event in (dict(tool_calls=[dict(name="search", args={"q": 1})]), dict(type="TOOL_RESULT", content="同一个结果")):
            turn.alive(event)
            turn.record(event)
        clock[0] += 110
    check("Repeated identical result is not progress", turn.expired())


def beside(root, check):
    chat = Chat(root)
    entered, answered, ended = threading.Event(), threading.Event(), threading.Event()
    order = []
    def live(*args):
        entered.set()
        answered.wait(2)
        order.append("outcome")
        ended.set()
    def execute(*args):
        entered.wait(2)
        order.append("turn")
        answered.set()
        return 0, '{"response":"记下了。"}', ""
    chat.args["exec_agy_fn"] = execute
    with patch.object(br.owner_outcomes, "live", side_effect=live):
        chat.ask("示例事情办结了")
        ended.wait(2)
    check("Outcome model runs beside the owner turn", order == ["turn", "outcome"] and chat.sent == ["记下了。"])


def form_words(root, check):
    for worker in (False, True):
        chat = Chat(root)
        explanation = "平台页面强制绑定了另一个机关，超过15分钟会自动退出，官方入口在 https://example.gov.cn/apply，建议改为邮寄。还没有提交。"
        chat.answer = explanation
        chat.ask("帮我填申请表", worker=worker)
        check("Substantive form explanation stays intact without regex stripping " + str(worker),
              chat.sent == [explanation], chat.sent)
        import approval_delivery
        chat = Chat(root)
        chat.args["approval_store"] = br.aps.ApprovalStore(root / "cards")
        chat.answer = "已填好草稿，请核对。\n[APPROVAL_CARD: apr_fixture]"
        with ExitStack() as patches:
            for module in (br, approval_delivery):
                patches.enter_context(patch.object(module, "owner_card_records", return_value=[{"approval_id":"apr_fixture"}]))
                patches.enter_context(patch.object(module, "chat_previews", side_effect=lambda *a, **k: chat.sent.append("申请表预览")))
            patches.enter_context(patch.object(br.aps, "format_batch_telegram_card", return_value="请确认申请表。"))
            chat.ask("帮我填申请表", worker=worker)
        check("Only preview and card " + str(worker), chat.sent == ["申请表预览", "请确认申请表。"])
