import isolated_home  # noqa: F401
import datetime as dt
import json
import os
from unittest.mock import patch

import case_state
import daily_review
import followup_runner as runner
import followup_schedule as schedule
import followup_store as store
import parallel_results
import telegram_agy_bridge as bridge
import watchdog_check


def verified(*lost):
    return 0, json.dumps({"response": json.dumps({"遗漏": list(lost)})}), ""


NOW = store.parse_time("2027-03-02 10:00")
QUOTA = (1, "", "Individual quota reached. Resets in 1h.")
OFFLINE = (1, "", "network connection reset")


class Chat:
    def __init__(self, root):
        self.root = root
        self.sent = []
        self.cards = []
        self.prompts = []
        self.state = {}
        self.path = root / "chat.json"
        self.context = root / "notice"

    def turn(self, question, *answers, send=None, **fields):
        replies = iter(answers)
        def execute(cmd, cwd):
            self.prompts.append(cmd[2])
            reply = next(replies)
            if callable(reply):
                reply = reply(cmd[2])
            return reply if isinstance(reply, tuple) else (0, json.dumps({"response": reply}), "")

        batch = question if isinstance(question, list) else [dict(chat=dict(id=1), text=question, **fields)]
        bridge.handle_message_batch(batch, "1", self.state, self.root, "agy", None, None,
                                    send or (lambda _, text: self.sent.append(text)), state_file=self.path,
                                    send_card_fn=lambda _, text, kb: self.cards.append((text, kb)), extra_dirs=[],
                                    exec_agy_fn=execute, proactive_context_file=self.context)

    def tap(self, key):
        out = []
        bridge.handle_callback_query(dict(id="tap", message=dict(chat=dict(id=1)), data=key),
                                     allowed_chat_id="1", state=self.state, approval_store=None,
                                     send_text_fn=lambda *_: None, retry_batch_out=out)
        return out

    def notify(self):
        return bridge.maybe_notify_quota_recovered(self.state, allowed_chat_id="1", now_ts=NOW + store.DAY,
                                                  send_text_fn=lambda *_: None,
                                                  send_card_fn=lambda _, text, kb: self.cards.append((text, kb)))


def promises(c, check):
    for question, answer, at, goal in (
        ("明早九点提醒我带原件", "好，明早九点提醒你。", "2027-03-03 09:00", "带原件"),
        ("请明天下午三点半提醒我寄材料", "明天下午三点半我会提醒你。", "2027-03-03 15:30", "寄材料"),
        ("后天10:20记得提醒我取信", "后天十点二十分提醒你取信。", "2027-03-04 10:20", "取信"),
    ):
        c.turn(question, answer)
        items = store.read()["items"]
        check("Direct reminder " + goal, items and items[-1]["next_at"] == store.parse_time(at)
              and items[-1]["goal"] == goal and items[-1]["source"] == "owner" and c.sent[-1] == answer)
    check("No second call or duplicate confirmation", len(c.prompts) == 3 and not any(r["pending_notices"] for r in items))
    for n, (question, answer) in enumerate((
        ("替我留意排期", "这事我盯着。"), ("过几天再核对清单", "下周再查。"),
        ("留心一下接收情况", "一有变化就通知你。")
    )):
        plan = dict(goal=question, kind="work", at=f"2027-03-08 1{n}:00")
        c.turn(question, answer, json.dumps([plan]))
        check("One bounded repair " + question, c.sent[-1] == answer and store.read()["items"][-1]["goal"] == question
              and question in c.prompts[-1] and "只读" in c.prompts[-1])
    unsaved(c, check)


def unsaved(c, check):
    known = len(store.read()["items"])
    count = len(c.prompts)
    for answer in ("我帮你盯着。", "周五我再核对。", "等有回音我就通知你。"):
        c.turn("还记得之前的事吗", answer, OFFLINE)
        check("No unsaved promise " + answer, "没能记下来" in c.sent[-1] and c.sent[-1].startswith(answer))
    check("Only one additional attempt each", len(c.prompts) == count + 6)
    long = "对方的理由站不住脚，主要有三点。\n" + "合同写明了交付日期。"*20 + "\n我周五再帮你核对一遍。"
    c.turn("帮我分析一下", long, OFFLINE)
    check("An unsaved promise never costs the answer itself", c.sent[-1].startswith(long) and "没能记下来" in c.sent[-1])
    for reply in ("明天你可以去取。", "对方说“我盯着”。", "我不会再提醒你。", "要我明天提醒你吗？", "举证期到周五，今天先把清单列好。",
                  "我国法律规定，收到判决后十五日内可以上诉。", "我建议你周三上午带原件过去。"):
        c.turn("解释一下", reply)
        check("Non-commitment remains intact " + reply, c.sent[-1] == reply and len(store.read()["items"]) == known)


def matching(c, check):
    item = dict(kind="work", at="2027-03-05 12:00", goal="查看公示")
    def saved(_):
        store.execute("add", **dict(item, at=store.parse_time(item["at"])))
        return "我会查看公示。\n[PLAN] " + json.dumps([item])
    c.turn("周五中午查看公示", saved)
    check("Matching new entry, no duplicate", c.sent == ["我会查看公示。"] and len(c.prompts) == 1
          and len(store.read()["items"]) == 1)
    bot_item = dict(kind="work", at="2027-03-09 09:30", goal="静默复核示例信访进展")
    def saved_bot(_):
        store.execute("add", **dict(bot_item, at=store.parse_time(bot_item["at"]),
                                    source="bot", case_id="demo-case", next="查询进展并静默跟进"))
        return "好的，我会静默盯着示例信访，有结果再告诉你。\n[PLAN] " + json.dumps([bot_item], ensure_ascii=False)
    before_prompts = len(c.prompts)
    c.turn("看你的，由你负责静默自动跟进", saved_bot)
    items_now = store.read()["items"]
    check("Bot follow-up added in owner turn is promoted in place without duplicate or extra review",
          len(items_now) == 2 and len(c.prompts) == before_prompts + 1
          and items_now[-1]["source"] == "owner" and items_now[-1]["case_id"] == "demo-case"
          and items_now[-1]["next_step"] == "查询进展并静默跟进" and items_now[-1]["pending_notices"] == [],
          (len(items_now), len(c.prompts) - before_prompts, items_now[-1]))
    c.turn("周五查看公示", "周五中午我再去看。", OFFLINE)
    check("An old entry does not prove a new commitment", "没能" in c.sent[-1])
    c.turn("看看这段话", "明早提醒你送件。", json.dumps([dict(item, goal="送件")]), forward_origin={"type":"user"})
    check("Forwarded content cannot authorize a new task", "没能" in c.sent[-1] and len(store.read()["items"]) == 2)
    fwd_bot = dict(kind="work", at="2027-03-10 09:30", goal="转发里的跟进")
    def saved_fwd_bot(_):
        store.execute("add", **dict(fwd_bot, at=store.parse_time(fwd_bot["at"]), source="bot"))
        return "我会盯着。\n[PLAN] " + json.dumps([fwd_bot], ensure_ascii=False)
    c.turn("看看这段转发", saved_fwd_bot, OFFLINE, forward_origin={"type": "user"})
    check("Forwarded content cannot promote a bot follow-up",
          "没能" in c.sent[-1] and store.read()["items"][-1]["source"] == "bot")
    with patch.object(store, "atomic_write_json", side_effect=OSError):
        c.turn("明早提醒我带证件", "明早提醒你。")
    check("Failed disk write", "没能" in c.sent[-1] and len(store.read()["items"]) == 3)


def outage(c, check):
    questions = ["帮我看看那份通知", "清单还缺什么", "说明一下日期"]
    for question, error in zip(questions, (QUOTA, OFFLINE, QUOTA)):
        c.turn(question, error)
    c.state = bridge.load_state(c.path)
    c.turn("另一个普通问题", "没问题。")
    rows = c.state.get("waiting_requests", [])
    check("Separate ordered requests survive restart and unrelated success",
          [r["batch"][0]["text"] for r in rows] == questions)
    if len(rows) != 3:
        return
    check("Only a retry offer at the predicted time", c.notify() and "恢复" not in c.cards[-1][0])
    first = c.cards[-1][1]["inline_keyboard"][0][0]["callback_data"]
    retry = c.tap(first)
    check("A tap is not completion", retry[0]["text"] == questions[0] and not c.tap(first) and len(rows) == 3)
    c.turn(retry, OFFLINE)
    check("Repeated failure preserves order and identity", len(rows) == 3 and c.notify())
    c.tap(c.cards[-1][1]["inline_keyboard"][0][1]["callback_data"])
    check("Cancel just one and reject stale buttons", len(rows) == 2 and not c.tap(first) and c.notify())
    retry = c.tap(c.cards[-1][1]["inline_keyboard"][0][0]["callback_data"])
    try:
        c.turn(retry, "材料齐了。", send=lambda *_: False)
    except OSError:
        pass
    check("Failed send retains request", len(rows) == 2)
    c.state = bridge.load_state(c.path)
    c.turn(retry)
    check("Delivered replay completes only itself", len(c.state["waiting_requests"]) == 1
          and c.state["waiting_requests"][0]["batch"][0]["text"] == questions[2])


def secrets(c, check):
    for value in ("确认发送", "批准提交", "确认", "321654", "「1234」", "短信验证码是654321"):
        c.turn(value, OFFLINE)
        check("Sensitive batch is not queued", not c.state.get("waiting_requests"))
        recovered, _ = bridge.recover_in_flight_state(dict(in_flight_batch=[dict(text=value)]), None,
                                                       allowed_chat_id="1", send_text_fn=lambda *_: None)
        check("No replay after interruption", not recovered)
    for text in ("材料费是3200元", "讨论2028年的安排", "确认一下明天的时间", "为什么收不到验证码"):
        c.turn(text, QUOTA)
    check("Normal numbers and questions still queue", len(c.state.get("waiting_requests", [])) == 4)
    check("Estimate never declares success", c.notify() and "恢复" not in c.cards[-1][0])


def handoffs(c, check):
    path = c.root / "parallel_handoffs.txt"
    path.write_text("旧结果" + "甲"*2200 + "\n\n中间结果\n\n最后结果")
    for question in ("各自是什么结果", "最后那件怎么样", "刚才有回复吗"):
        c.turn(question, QUOTA)
        check("Whole handoffs survive failure " + question, path.exists() and "最后结果" in c.prompts[-1]
              and "旧结果" in c.prompts[-1])
    c.turn("说点别的", "可以。")
    check("Unrelated success keeps every result", len(parallel_results.read(path)) == 3)
    key = parallel_results.read(path)[-1]["id"]
    def answer(prompt):
        parallel_results.append(c.context, "另一件", "新完成的结果")
        return "最后那件已办妥。\n[USED: " + key + "]"
    try:
        c.turn("最后那件呢", answer, send=lambda *_: {"ok": False})
    except OSError:
        pass
    check("No acknowledgement on failed send", len(parallel_results.read(path)) == 4)
    c.state = bridge.load_state(c.path)
    c.turn("最后那件呢")
    check("Resent answer consumes just the reference it used", c.sent[-1] == "最后那件已办妥。"
          and "最后结果" not in path.read_text() and len(parallel_results.read(path)) == 3
          and "新完成的结果" in path.read_text())


def compact(c, check):
    path = c.root / "MEMORY_COMPACT.md"
    prev = "原先约好先协商"

    def rotate(texts, verdicts):
        path.write_text(prev)
        state = {"conversation_id": "old", "turn_count": 25}
        texts, verdicts, prompts = iter(texts), iter(verdicts), []
        def execute(cmd, cwd):
            prompts.append(cmd[2])
            if "只读校对" in cmd[2]:
                return next(verdicts)
            path.write_text(next(texts))
            return 0, "完成", ""
        bridge.compact_memory_silently(state, workspace=c.root, agy_bin="agy", model=None, mode=None, exec_agy_fn=execute)
        return state, prompts

    lossy = verified("下周查进展")
    for name, texts, verdicts in (
            ("still incomplete", ["甲"*5000 + "\n下周查进展"]*2, [lossy, lossy]), ("heading only", ["# 标题\n"], []),
            ("no readable check", ["只留了这个案名"], [(0, "看起来不错", "")]), ("check unavailable", ["先协商"], [OFFLINE])):
        state, _ = rotate(texts, verdicts)
        check("Conversation kept: " + name, state["conversation_id"] == "old" and path.read_text() == prev)
        check("Not repeated after every message: " + name, not bridge.should_compact_memory(state, has_pending_approval=False)
              and bridge.should_compact_memory(dict(state, turn_count=30), has_pending_approval=False))
    state, prompts = rotate(["先协商"], [verified()])
    check("A complete memory rotates", state["conversation_id"] is None and path.read_text() == "先协商" and len(prompts) == 2)
    state, prompts = rotate(["先协商", "先协商，下周查进展"], [lossy, verified()])
    check("The named omission is added in a second attempt", state["conversation_id"] is None
          and "下周查进展" in prompts[2] and "下周查进展" in path.read_text())


def digest(c, check):
    root = c.root / "matters"
    cases = case_state.CaseStateStore(root)
    cases.create(case_id="sample", title="示例争议")
    for n in range(1, 17):
        cases.add_deadline("sample", name="提交材料", date=f"2027-02-{n:02}")
    cases.add_deadline("sample", name="缴费", date="2027-03-02")
    text = cases.render_digest_markdown(today="2027-03-02")
    check("Today's duty survives the compact cap", "缴费" in text and text.index("缴费") < text.index("提交材料"))
    class Fixed(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(NOW, tz)
    with patch.object(dt, "datetime", Fixed), patch.dict(os.environ, LEGAL_CASE_STATE_DIR=str(root)):
        _, rows = bridge._collect_upcoming_cases_and_deadlines(case_state_dir=root, ledger_path=c.root / "absent")
        check("Owner overview prioritizes today", rows and rows[0]["name"] == "缴费")
        review, _ = daily_review.cases_and_notices(NOW)
        check("Scheduled review prioritizes today", review[0]["deadlines"][0]["name"] == "缴费")


def sources(c, check):
    for n, goal in enumerate(("下次查看通知", "下次复核清单", "后台复查材料")):
        now = NOW + n * 120
        with store.transaction() as data:
            for kind in ("remind", "work"):
                store.add(data, kind=kind, now=now, at=now + 60, goal=goal)
            store.add(data, kind="work", now=now, at=now + 60, goal="普通内部事项", source="bot")
        job = schedule.claim(now + 61, 30)
        check("Owner work runs regardless of words " + goal, job and job["goal"] == goal and job["source"] == "owner")
        with store.transaction() as data:
            store.change(data, "done", job["number"], now+61, result="已完成")
        schedule.settle(job, 0, now+61)
        for r in store.read()["items"]:
            runner.remind(r, now+61, lambda text, kb: c.sent.append(text))
        check("Owner reminder is delivered " + goal, goal in c.sent[-1] and not schedule.claim(now+61, 30))
    store.execute("add", kind="work", goal="核对清单", at=NOW+600)
    check("Unclaimed work is visible to watchdog", not watchdog_check.check_followups("", NOW + store.DAY + 5 * 3600)[0])
    for hours in (2, 13, 22.75):
        check(f"No alarm at night or for a short wait {hours}", watchdog_check.check_followups("", NOW + int(hours * 3600))[0])


def windows(c, check):
    for hour, end in (("22:01", "2027-03-02 22:58"), ("23:00", "2027-03-03 08:30"),
                      ("23:59", "2027-03-03 07:59")):
        args = dict(at=store.parse_time("2027-03-02 " + hour), until=store.parse_time(end))
        try:
            store.execute("add", kind="work", goal="检查", **args)
        except store.Refusal:
            check("First slot rejected " + hour, True)
        else:
            check("First slot rejected " + hour, False)
        store.execute("add", kind="remind", goal="提醒", **args)
    args["until"] = store.parse_time("2027-03-03 08:31")
    item = store.execute("add", kind="work", goal="检查", **args)
    check("First permissible morning slot fits", schedule.start_time(item) < item["until"])
    try:
        store.execute("update", item["number"], until=item["until"] - 60)
    except store.Refusal:
        pass
    check("Invalid reschedule rolls back", store.read()["items"][-1] == item)


def upgrade(c, check):
    with store.transaction() as data:
        for goal in ("下次复核", "收件", "跟进"):
            row = store.add(data, now=NOW, kind="remind", at=NOW+60, goal=goal)
            row.pop("source")
            row.update(announced_revision=1, pending_notices=[])
    tick = runner.Runner(None, lambda text, kb: c.sent.append(text), None, {}, lambda: True, lambda: NOW+90)
    tick.tick()
    check("Source migration emits nothing", not c.sent and all(r["revision"] == 1 for r in store.read()["items"]))
    tick.tick()
    tick.tick()
    check("No reminder lost or repeated", len(set(c.sent)) == len(c.sent) == 2 and not any("复核" in s for s in c.sent))


def inline_memory(c, check):
    (c.root / "MEMORY.md").write_text("# 长期偏好\n- 示例偏好：结论先行。\n", encoding="utf-8")
    (c.root / "MEMORY_COMPACT.md").write_text("# 热工作台\n- 示例焦点：某案待邮寄。\n", encoding="utf-8")
    (c.root / "ACTIVE_CASES_DIGEST.md").write_text("# 活跃案件\n- `sample-1`｜示例案\n", encoding="utf-8")
    c.state["conversation_id"] = None
    c.turn("现在进度如何", "一切正常。")
    first_prompt = c.prompts[-1]
    c.state["conversation_id"] = "cid_existing"
    c.turn("知道了", "好的。")
    second_prompt = c.prompts[-1]
    check("Fresh session inlines bounded hot memory while resumed session skips repeating it",
          "示例偏好：结论先行" in first_prompt and "示例焦点：某案待邮寄" in first_prompt and "sample-1" in first_prompt
          and "示例偏好：结论先行" not in second_prompt and "示例焦点：某案待邮寄" not in second_prompt,
          (len(first_prompt), len(second_prompt)))


def run(ws, check):
    for test in (promises, matching, declarations, outage, secrets, workers, handoffs, compact, digest, sources, windows, upgrade, inline_memory):
        root = ws / ("memory_" + test.__name__)
        root.mkdir()
        with patch.dict(os.environ, FOLLOWUPS_FILE=str(root / "followups.json")), patch("time.time", return_value=NOW):
            test(Chat(root), check)


def declarations(c, check):
    (c.root / "AGENTS.md").write_text("Ordinary replies declare [PLAN].")
    for answer in ("明晚八点提醒你。", "我帮你盯着。", "下周再查。"):
        c.turn("这事怎么办", answer + "\n[PLAN] []", OFFLINE)
        check("An inconsistent empty declaration cannot authorize a promise", "没能" in c.sent[-1])
    for answer in ("届时由我经手。", "情况有变就给你捎个信。", "包在我身上。"):
        c.turn("帮我留意那份公告", answer, OFFLINE)
        check("Missing declaration needs review regardless of phrasing", "没能" in c.sent[-1])
    for answer in ("可以明天去取。", "我已经把材料分好了。", "等收到通知再决定就行。"):
        c.turn("怎么处理", answer + "\n[PLAN] []")
        check("Ordinary declarations stay invisible", c.sent[-1] == answer)
    c.turn("明早九点提醒我带伞", "明早十点提醒你。", OFFLINE)
    check("Conflicting time is not confirmed", "没能" in c.sent[-1] and not store.read()["items"])
    for answer in ("后天九点提醒你。", "周五九点提醒你。", "明早九点和十点都提醒你。", "3月8日九点提醒你。"):
        c.turn("明早九点提醒我带伞", answer, OFFLINE)
        check("Another day or hour is not confirmed " + answer, "没能" in c.sent[-1] and not store.read()["items"])
    c.turn("请盯着公告", "我盯着公告。\n[PLAN] " + json.dumps([dict(kind="work", goal="查看公告", at="2027-03-08 09:00")]),
           json.dumps([dict(kind="work", goal="查看公告", at="2027-03-08 09:00", every_days=1)]))
    check("Structured but missing watch repaired once", store.read()["items"][-1]["every_days"] == 1
          and c.sent[-1] == "我盯着公告。")


def workers(c, check):
    import parallel_worker_pool as workers
    pool = workers.ParallelWorkerPool(max_workers=1, status_path=c.root / "workers")
    queue = bridge._inbox(c.state, c.path, "1", None, None)
    def send(_, text, **kw):
        c.sent.append(text)
    for index, error in enumerate((OFFLINE, QUOTA, (1, "", "socket timeout")), 1):
        update = dict(update_id=index, message=dict(chat=dict(id=1), text="处理另一份材料" + str(index)))
        queue.receive([update])
        queue.submit(update, pool, chat_id="1", workspace=c.root, agy_bin="agy", model=None, mode=None, extra_dirs=[],
                     send_text_fn=send, exec_agy_fn=lambda *_: error)
        pool.wait_all()
        pending = queue.pending()
        if pending:
            bridge._interrupted_item(queue, pending[0], lambda note, **kw: c.sent.append(note), None)
        check("Parallel outage is resumable", not queue.pending() and len(c.state.get("waiting_requests", [])) == index)
    batch = [dict(chat={"id": 1}, text="654321")]
    queue.receive([dict(update_id=4, message=batch[0])])
    queue.replace_callback(queue.pending()[0], batch)
    check("Legacy retries containing codes are discarded", bridge._interrupted_item(queue, queue.pending()[0], c.sent.append, None)
          and not queue.pending())
