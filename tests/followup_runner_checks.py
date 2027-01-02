import isolated_home  # noqa: F401
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import followup_controls as controls
import followup_runner as runner
import followup_schedule as schedule
import followup_store as store
import telegram_agy_bridge as bridge
from parallel_worker_pool import ParallelWorkerPool

NOON = store.parse_time("2027-02-03 12:00")


class Fixture:
    def __init__(self, root):
        self.now = NOON
        self.sent = []
        self.stdout = "[SILENT]"
        self.action = lambda: None
        self.prompts = []
        self.state = {}
        self.pending = False
        self.auth = None
        self.rc = 0
        self.stderr = ""
        self.delivery = lambda text: True
        self.args = dict(chat_id="owner", workspace=root, agy_bin="agy", model="sample", mode=None, extra_dirs=[],
                         send_text_fn=lambda _, text: self.sent.append((text, None)), exec_agy_fn=self.work,
                         challenge_store=SimpleNamespace(get_active=lambda: self.auth))
        self.pool = ParallelWorkerPool(max_workers=2, status_path=root / "parallel.json")
        self.runner = runner.Runner(self.pool, self.send, lambda: self.state, self.args,
                                    lambda: self.pending, lambda: self.now)

    def send(self, text, kb):
        if self.delivery(text):
            self.sent.append((text, kb))
            return True
        raise OSError("synthetic delivery error")

    def work(self, cmd, cwd):
        if "【只读检查" in str(cmd):
            return 0, "[]", ""  # The promise check reads the answer, it does no work.
        self.prompts.append(cmd)
        self.action()
        return self.rc, self.stdout, self.stderr

    def add(self, kind="work", goal="核对示例", **args):
        with patch.object(time, "time", return_value=self.now - 60):
            return store.execute("add", kind=kind, goal=goal, at=self.now, **args)

    def tick(self):
        with patch.object(time, "time", return_value=self.now):
            self.runner.tick()
            self.pool.wait_all()

    def first(self):
        return store.read()["items"][0]


def reminders(f, check):
    f.now -= 11 * 3600
    f.add(kind="remind")
    f.add(goal="稍后工作")
    f.delivery = lambda text: not text.startswith("到时间了")
    f.tick()
    check("FU night work suppressed, failed reminder retained", not f.prompts and f.first()["status"] == "active")
    f.delivery = lambda _: True
    f.tick()
    f.tick()
    check("FU one-time night reminder succeeds once without completion echo", len(f.sent) == 3
          and f.first()["status"] == "done" and f.sent[-1][0] == "到时间了：核对示例")
    f.add(kind="remind", goal="每三天", every_days=3)
    f.now += 10 * store.DAY + 120
    f.tick()
    f.tick()
    r = store.read()["items"][-1]
    check("FU repeating reminder skips missed slots", r["next_at"] == f.now + 2 * store.DAY - 120
          and sum(t.startswith("到时间了：每三天（原定") for t, _ in f.sent) == 1)


def failures(f, check):
    f.add(every_days=3)
    f.stdout = "unrecorded output"
    f.tick()
    check("FU unrecorded outcome backs off repeating work by one hour", f.first()["failures"] == 1
          and f.first()["next_at"] == f.now + 3600 and len(f.sent) == 1)
    f.rc, f.stderr = 1, "private failure"
    for _ in range(2):
        f.now += 3600
        f.tick()
    f.tick()
    r = f.first()
    check("FU third failure pauses and announces resume buttons", r["status"] == "stuck" and r["failures"] == 3
          and len(f.sent) == 2 and r["goal"] in f.sent[-1][0] and "再试一次" in f.sent[-1][0]
          and len(f.sent[-1][1]["inline_keyboard"][0]) == 2)
    controls.command(["now", "1"])
    f.rc = 0
    f.action = lambda: store.execute("update", 1, note="查过了")
    f.stdout = json.dumps({"response": "[SILENT]"})
    f.tick()
    f.tick()
    check("FU a run the owner asked for resets the failure and always gets one answer", f.first()["next_at"] == NOON + 3 * store.DAY
          and f.first()["failures"] == 0 and len(f.sent) == 3 and "还没有新变化" in f.sent[-1][0] and "asked" not in f.first())
    f.now = f.first()["next_at"]
    f.tick()
    check("FU a planned run without news stays silent", len(f.sent) == 3)


def asked(f, check):
    f.add(every_days=7)
    f.tick()
    check("FU a watched matter needs no buttons", f.sent[0][1] is None and "我盯着" in f.sent[0][0])
    def now():
        with patch.object(time, "time", return_value=f.now):
            return controls.command(["now", "1"])
    f.sent.clear()
    f.now += 3600
    now()
    f.rc, f.stderr = 1, "private failure"
    f.tick()
    f.now += 3600
    f.tick()
    check("FU a failed asked run is said once", len(f.sent) == 1 and "没看成" in f.sent[0][0] and "private" not in f.sent[0][0])
    f.now += 3600
    f.rc, f.stderr, f.stdout = 0, "", json.dumps({"response": "还在审理中，没有新的开庭安排。"})
    f.action = lambda: store.execute("update", 1, note="看过了")
    now()
    f.tick()
    check("FU the worker's own answer is not doubled", [t for t, _ in f.sent[1:]] == ["还在审理中，没有新的开庭安排。"]
          and "正等着答复" in str(f.prompts[-1]))
    with store.transaction() as data:
        data["items"][0]["runs"] = [f.now] * 20
    now()
    f.tick()
    check("FU the daily limit never swallows a request", len(f.sent) == 3)
    f.action = lambda: store.execute("done", 1, result="判决出来了。")
    f.stdout = "正在查示例平台，完成后继续处理。\n[SILENT]"
    now()
    f.tick()
    f.tick()
    check("FU a finished asked run is told once", len(f.sent) == 4 and "判决出来了" in f.sent[-1][0])


def working_notes(f, check):
    from parallel_worker_pool import own_reply
    check("FU working notes stay out, news before the silent mark is kept",
          own_reply(0, "正在查甲。\n正在查乙，完成后继续处理。\n[SILENT]") == "[SILENT]"
          and own_reply(0, "正在查甲。\n受理了。\n[SILENT]") == "受理了。" and own_reply(0, "正在审理中。") == "正在审理中。")


def own_words(f, check):
    """The result of an owner's request comes without a copy of the request, also by its own time."""
    asked = "改为邮寄示例市甲局。先核对回复盖的谁的章，不一致先告诉我。把申请书和清单准备好给我看，先不要寄。"
    row = dict(goal=asked, kind="work", status="done", result="挂号信（RX123456789CN，3月2日签收）已核对。", question="", source="owner")
    long = runner.notice(row)
    check("FU a long request is named by its start", long.startswith("「改为邮寄示例市甲局」办好了") and "先核对" not in long)
    row["source"] = "continuation"
    check("FU leftover work answers without repeating the request", runner.quiet.followup(row, runner.notice(row)) ==
          "挂号信（3月2日签收）已核对。" and runner.notice(dict(row, status="waiting_owner", question="寄给谁？")) == "寄给谁？")
    f.add()
    with store.transaction() as data:
        data["items"][0]["source"] = "continuation"
    spans = [schedule.claim(f.now, 900)["lease_until"] - f.now]
    with store.transaction() as data:
        data["items"][0].update(source="owner", lease_until=0)
    spans.append(schedule.claim(f.now, 900)["lease_until"] - f.now)
    check("FU leftover work holds its place for the time of a request", spans == [3100, 1200])


def quota(f, check):
    f.add()
    f.rc, f.stderr = 1, "RESOURCE_EXHAUSTED Resets in 2h"
    f.tick()
    check("FU quota reset time without failed-run error delivery", f.first()["failures"] == 0
          and f.first()["next_at"] == f.now + 7200 and len(f.sent) == 1)
    f.now += 7200
    f.stderr = "RESOURCE_EXHAUSTED"
    f.tick()
    check("FU unknown quota reset retries in one hour", f.first()["next_at"] == f.now + 3600
          and f.first()["failures"] == 0 and len(f.sent) == 1)


def guards(f, check):
    f.add()
    f.auth = {"status": "CODE_SUBMITTED"}
    f.tick()
    f.auth = None
    f.state.update(quota_wait={"model": "sample", "reset_at": f.now + 100})
    f.tick()
    f.state.update(model_override="alternate")
    f.pending = True
    f.tick()
    f.pending = False
    with patch.object(f.pool, "active_count", return_value=1):
        f.tick()
    check("FU gates include auth, effective quota, owner queue, active parallel worker", not f.prompts)
    with patch.object(f.pool, "try_submit", return_value={"accepted": False}):
        f.tick()
    check("FU concurrent owner admission refunds claim", f.first()["runs"] == [] and f.first()["lease_until"] == 0)
    f.action = lambda: store.execute("done", 1, result="已办结")
    f.tick()
    f.tick()
    check("FU different model may run and completion result announced", "alternate" in f.prompts[0]
          and "已办结" in f.sent[-1][0])
    check("FU Beijing working hours edge minutes", [schedule.work_hours(store.parse_time("2027-01-02 " + t))
          for t in ("08:29", "08:30", "21:59", "22:00")] == [False, True, True, False])


def leases(f, check):
    f.add()
    claim = schedule.claim(f.now, 120)
    check("FU lock records lease and quota before execution", claim["lease_until"] == f.now + 420
          and f.first()["runs"] == [f.now] and schedule.claim(f.now, 120) is None)
    schedule.maintain(f.now + 421)
    recovered = schedule.claim(f.now + 421, 120)
    check("FU expired lease retried once, stale finish ignored", recovered["failures"] == 1
          and not schedule.settle(claim, 1, f.now + 430) and f.first()["lease_until"] == recovered["lease_until"])
    store.execute("cancel", 1)
    check("FU owner cancellation wins against late callback", not schedule.settle(recovered, 1, f.now + 430)
          and f.first()["status"] == "cancelled")


def budget(f, check):
    for goal in ("one", "two", "three", "four"):
        f.add(goal=goal)
    with store.transaction() as data:
        for r, count in zip(data["items"], (6, 6, 6, 2)):
            r["runs"] = [f.now - 1] * count
    f.tick()
    check("FU global daily limit counts all items", not f.prompts)
    with store.transaction() as data:
        data["items"][0]["runs"][0] = f.now - store.DAY
    f.tick()
    check("FU aged-out run frees one slot", len(f.prompts) == 1 and len(f.first()["runs"]) == 6)
    with store.transaction() as data:
        data["items"][3]["runs"] = []
    claim = schedule.claim(f.now, 120)
    check("FU per-item limit skips other due items", claim["number"] == 4)


def changes(f, check):
    f.add()
    def revise(text):
        store.execute("wait", 1, question="收到回复了吗？")
        return True

    f.delivery = revise
    f.tick()
    check("FU send/mark race preserves newer revision", f.first()["announced_revision"] < f.first()["revision"])
    f.delivery = lambda _: False
    f.tick()
    check("FU failed Telegram announcement remains pending", len(f.sent) == 1 and f.first()["announced_revision"] < f.first()["revision"])
    f.delivery = lambda _: True
    f.tick()
    check("FU a question is answered in words", f.first()["question"] in f.sent[-1][0] and f.sent[-1][1] is None)
    f.now += 3 * store.DAY
    f.tick()
    f.tick()
    check("FU single waiting nudge at three days", len(f.sent) == 3 and f.first()["nudged"])
    store.execute("update", 1, next="继续查")
    check("FU owner answer can reactivate", f.first()["status"] == "active" and not controls.waiting_prompt(None))
    f.now = f.first()["until"] + 1
    f.tick()
    check("FU until ends work and explains completion", f.first()["status"] == "done"
          and "到约定的日子了" in f.sent[-1][0])


def wording(f, check):
    hour = 3600
    say = [store.spoken_time(NOON + offset, NOON) for offset in
           (0, 9 * hour + 300, 22 * hour, 2 * store.DAY - 10 * hour, 5 * store.DAY, 9 * store.DAY, 365 * store.DAY)]
    check("FU times read like speech", say == ["今天中午12点", "今天晚上9点05分", "明天上午10点", "后天凌晨2点",
                                              "周一（2月8日）中午12点", "2月12日中午12点", "2028年2月3日中午12点"])
    night = {"kind": "work", "next_at": NOON + 14 * hour}
    check("FU night work is announced for the morning, a night reminder is not moved",
          [store.spoken_time(schedule.start_time(r), NOON) for r in
           (night, dict(night, next_at=NOON + 11 * hour), dict(night, kind="remind"))]
          == ["明天上午8点30分", "明天上午8点30分", "明天凌晨2点"])
    f.add(goal="查看示例案件", every_days=3)
    f.add(kind="remind", goal="寄材料", every_days=1)
    f.tick()
    texts = [text for text, _ in f.sent]
    check("FU notices are plain sentences without numbers", texts[0].startswith("好，「查看示例案件」我盯着，今天中午12点去看，之后每3天看一次")
          and texts[1].startswith("好，今天中午12点提醒你「寄材料」，之后每天一次") and not any("#" in t for t in texts))
    long_cond = "在示例政府信息公开平台恢复后，围绕示例1001号、1002号案重新提交政府信息公开申请"
    t_cond = runner.title(long_cond)
    check("FU title strips leading wait preamble without ugly truncation",
          t_cond == "围绕示例1001号、1002号案重新提交政府信息公开申请" and "…" not in t_cond, t_cond)
    jargon_goal = "在示例平台恢复后，围绕示例5536号和5537号案以二级静默方式新提对案涉制度文件公开申请（向示例市甲局和乙局）"
    t_jargon = runner.title(jargon_goal)
    check("FU title strips internal autonomy jargon and verbose parentheticals without mid-word clipping",
          t_jargon == "围绕示例5536号和5537号案新提对案涉制度文件公开申请"
          and "二级" not in t_jargon and "静默" not in t_jargon and "…" not in t_jargon, t_jargon)
    login_wait_row = {
        "goal": jargon_goal,
        "kind": "work",
        "status": "waiting_owner",
        "lease_until": 0,
        "revision": 2,
        "until": f.now + 3600,
        "question": "需要你点下方按钮完成一次短信登录。",
        "result": "",
        "source": "owner",
        "login_buttons": {"abc123": {"spec": "gd_ysqgk", "revision": 2, "on_notice": True}},
    }
    plain_wait_row = dict(login_wait_row, login_buttons={}, question="这份申请是否继续提交？")
    n_login = runner.notice(login_wait_row)
    n_plain = runner.notice(plain_wait_row)
    check("FU login-button waiting notice drops text-reply prompt and awkward wrapper while plain question keeps it",
          "直接回我就行" not in n_login and "这件事要问你一句" not in n_login and "完成一次短信登录" in n_login
          and "直接回我就行" in n_plain and "需要确认一下" in n_plain and "这件事要问你一句" not in n_plain,
          (n_login, n_plain))


def rapid_changes(f, check):
    f.add()
    store.execute("wait", 1, question="示例问题")
    store.execute("done", 1, result="示例结果")
    f.tick()
    f.tick()
    check("FU durable transitions survive multiple changes between ticks", len(f.sent) == 3
          and "我盯着" in f.sent[0][0] and "示例问题" in f.sent[1][0] and "示例结果" in f.sent[2][0])


def commands(f, check):
    f.add()
    f.add(kind="remind", goal="<b>示例</b>")
    regular, plain = [], []
    def message(text, chat="owner"):
        bridge.handle_message_batch([{"chat": {"id": chat}, "text": text}], "owner", {}, f.args["workspace"],
                                    "agy", None, None, lambda _, t: regular.append(t),
                                    send_plain_fn=lambda _, t: plain.append(t),
                                    exec_agy_fn=Mock(side_effect=AssertionError("unexpected AI turn")))

    message("/tasks")
    message("/status")
    check("FU plain-text owner list and brief status", "<b>示例</b>" in plain[-1] and "北京时间" in plain[-1]
          and "我在" in regular[-1] and "2 件" not in regular[-1])
    message("/tasks off", "foreign")
    check("FU foreign command ignored", store.read()["enabled"])
    message("/tasks off")
    f.tick()
    check("FU persisted off blocks work only", not store.read()["enabled"] and not f.prompts
          and store.read()["items"][1]["status"] == "done")
    message("/tasks on")
    message("/tasks now 1")
    for chat, action in (("foreign", "cancel"), ("owner", "now"), ("owner", "cancel")):
        bridge.handle_callback_query({"id": "cb", "message": {"chat": {"id": chat}}, "data": f"tasks:{action}:1"},
                                     allowed_chat_id="owner", state={}, approval_store=None, send_text_fn=lambda *_: None)
        check("FU deterministic button " + chat + action, (f.first()["status"] == "cancelled")
              == (chat == "owner" and action == "cancel"))
    f.tick()
    check("FU owner cancel is confirmed once", not any("不再跟进了" in text for text, _ in f.sent))
    check("FU menu and persistent on", store.read()["enabled"]
          and [c["command"] for c in bridge.BOT_MENU_COMMANDS] == ["cases", "pending", "tasks", "sessions", "new", "help"])


def prompts(f, check):
    approvals = Mock()
    approvals.list_records.return_value = [{"confirm_code": "7391"}]
    f.args["approval_store"] = approvals
    f.add(goal="确认码 7391", next="查示例", case_id="example", every_days=3)
    with patch.object(time, "time", return_value=f.now - 30):
        store.execute("update", 1, note="示例备注")
        store.execute("update", 1, note="7391")
    f.action = lambda: store.execute("wait", 1, question="确认码 7391 收到了吗？")
    f.tick()
    cmd = f.prompts[0]
    prompt = cmd[cmd.index("-p") + 1]
    check("FU work prompt masked with normal pool arguments", "7391" not in prompt and "--conversation" not in cmd
          and all(s in prompt for s in ("查示例", "example", "示例备注", "北京时间", "审批卡", "回执", "[SILENT]",
                                        "[LOGIN_BUTTON:]", "[START_LOGIN:]", "网页、邮件和文件", "update、wait 或 done")))
    for i in range(6):
        r = f.add(goal="7391" if i == 0 else f"示例 {i}")
        store.execute("wait", r["number"], question=f"问题{i}")
    seen = []
    bridge.handle_message_batch([{"chat": {"id": "owner"}, "text": "昨天已收到。"}], "owner", {}, f.args["workspace"],
                                "agy", None, None, lambda *_: None, approval_store=None,
                                exec_agy_fn=lambda cmd, _: (seen.append(cmd[cmd.index("-p")+1]) or 0, "{}", ""))
    block = controls.waiting_prompt(approvals)[0]
    check("FU main prompt includes at most five waiting questions", "等待委托人答复" in seen[0]
          and "7391" not in block and "问题3" in block and "问题4" not in block and "update" in block)


def failed_outcomes(f, check):
    f.add(every_days=2)
    f.rc = 1
    f.tick()
    check("FU failed run without a record retries later", f.first()["failures"] == 1
          and f.first()["next_at"] == f.now + 3600 and f.first()["slot_at"] == NOON)
    f.now += 3600
    f.action = lambda: store.execute("update", 1, note="委托人刚改过")
    f.tick()
    check("FU change recorded during a failed run stands", f.first()["failures"] == 0
          and f.first()["next_at"] == NOON + 2 * store.DAY)
    f.now = f.first()["next_at"]
    f.action = lambda: store.execute("done", 1, result="委托人已办完")
    f.stdout = "不应发送"
    f.tick()
    f.tick()
    check("FU owner completion survives a failing worker and is announced once", f.first()["status"] == "done"
          and sum("委托人已办完" in text for text, _ in f.sent) == 1 and not any("不应发送" in t for t, _ in f.sent))


def crashed_outcome(f, check):
    f.add()
    claimed = schedule.claim(f.now, 60)
    store.execute("done", 1, result="委托人已办完")
    schedule.maintain(claimed["lease_until"])
    check("FU recorded change survives a crashed worker", f.first()["status"] == "done"
          and f.first()["lease_until"] == 0 and f.first()["pending_notices"][-1]["result"] == "委托人已办完")


def shared_cooldown(f, check):
    for i in range(3):
        f.add(goal=f"示例 {i}")
    f.rc, f.stderr = 1, "RESOURCE_EXHAUSTED Resets in 2h"
    for _ in range(4):
        f.tick()
        f.now += 20
    check("FU quota of one model pauses all its items", len(f.prompts) == 1)
    f.now += 7200
    f.tick()
    check("FU work resumes after the quota reset", len(f.prompts) == 2)
    f.now += 20
    f.state.update(model_override="alternate")
    f.tick()
    check("FU quota of one model does not block another", len(f.prompts) == 3)


def private_pool(f, check):
    with patch.object(runner.threading, "Thread") as thread, patch.object(runner, "tg_send_text") as send:
        runner.start(None, dict, lambda: False, "test", "owner", f.args["workspace"], "agy",
                     None, None, None, f.args["challenge_store"])
        background = thread.call_args.kwargs["target"].__self__
        check("FU disabled pool gets one private worker and a daemon timer",
              background.pool.max_workers == 1 and thread.call_args.kwargs["daemon"] and thread.return_value.start.called)
        background.send("<b>示例</b>", None)
        check("FU announcements sent in plain text", send.call_args.kwargs["parse_mode"] is None)
    with patch.object(f.runner, "tick", side_effect=[RuntimeError("sensitive"), None]) as tick, \
            patch.object(runner.time, "sleep", side_effect=[None, StopIteration]), \
            patch.object(runner.logging, "warning") as warning:
        try:
            f.runner.run()
        except StopIteration:
            pass
        check("FU timer survives exception without private logs", tick.call_count == 2
              and warning.called and "sensitive" not in str(warning.call_args_list))


def scheduled_directives(f, check):
    f.add()
    f.action = lambda: store.execute("wait", 1, question="请登录")
    f.stdout = "有新消息\n[START_LOGIN: womail]\n[APPROVAL_CARD: example]"
    f.args.update(send_card_fn=Mock(), proactive_context_file=f.args["workspace"] / "proactive.txt")
    with patch.object(bridge, "_launch_login_takeover") as login, patch.object(bridge, "save_post_login_resume"), \
            patch("parallel_worker_pool.send_worker_cards") as cards:
        f.tick()
        f.tick()
    on_question = any(kb and "followup-login:" in str(kb) for _, kb in f.sent)
    check("FU no unattended login, keeps cards and handoff", not login.called
          and (f.args["send_card_fn"].called or on_question)
          and cards.call_args.args[0] == ["example"]
          and "有新消息" in (f.args["workspace"] / "parallel_handoffs.txt").read_text())


def run(root, check):
    import daily_review_checks
    daily_review_checks.run(root, check)
    for test in (reminders, failures, asked, working_notes, own_words, quota, crashed_outcome, shared_cooldown, guards, leases, budget, changes, wording, rapid_changes, commands, prompts,
                 failed_outcomes, private_pool, scheduled_directives):
        with patch.dict(os.environ, FOLLOWUPS_FILE=str(root / (test.__name__ + ".json"))):
            f = Fixture(root)
            with patch.object(time, "time", side_effect=lambda: f.now):
                test(f, check)
