import isolated_home  # noqa: F401
import datetime as dt
import json
import os
import time
from unittest.mock import Mock, patch

import case_state
import daily_review
import followup_store as tasks
from message_checks import msg, update, run_main
from owner_intent_checks import Chat, running
import owner_intents
import telegram_agy_bridge as bridge


def buttons(c, check):
    queue = bridge._inbox(c.state, c.root / "queue", "1", c.approvals, None)
    cb = dict(message=msg(""), id="sample", data="control:pause_auto")
    item = dict(update_id=1, callback_query=cb)
    queue.receive([item, update(2, "/help")])
    try:
        bridge._callback(item, queue, c.approvals, c.args["send_text_fn"], c.root, None,
                         dict(answer_cb_fn=Mock(side_effect=ValueError("expired"))))
    except ValueError:
        pass
    check("R01 expired callback does not repeat", not c.enabled() and len(c.sent) == 1
          and queue.pending() == [update(2, "/help")])
    path = c.root / "poison"
    poll = Mock(side_effect=[[item, update(2, "/status")], KeyboardInterrupt])
    with patch.object(bridge, "handle_callback_query", side_effect=ValueError("bad")) as bad:
        for _ in range(3):
            try:
                run_main(c.root, path, poll, Mock(), c.sent)
            except KeyboardInterrupt:
                pass
    check("R01 poison update isolated across retries with one notice", bad.call_count == 3
          and not bridge.load_state(path)["pending_updates"] and len(c.sent) == 3 and "我在" in c.sent[-1])


def delivery(c, check):
    state = dict(in_flight_batch=[msg("消息")], reply_delivery={"reply": "结果"})
    for attempt in range(3):
        batch, _ = bridge.recover_in_flight_state(state, None, allowed_chat_id="1", send_text_fn=c.args["send_text_fn"])
    check("R01 repeated delivery failure releases inbox", not batch and not state.get("reply_delivery")
          and len(c.sent) == 1 and state.get("failed_batches"))


def replay(c, text, interrupt=lambda: None):
    path = c.root / "state"
    first = msg(text)
    bridge.begin_in_flight_turn(c.state, path, [first], approval_store=c.approvals)
    c.args["state_file"] = path
    c.say(text)
    interrupt()
    state = bridge.load_state(path)
    batch, _ = bridge.recover_in_flight_state(state, path, allowed_chat_id="1", approval_store=c.approvals,
                                               send_text_fn=lambda *_: None)
    if batch:
        bridge.handle_message_batch(batch, **(c.args | dict(state=state)))


def deadlines(c, check):
    store = case_state.CaseStateStore(c.root / "cases")
    store.create(case_id="sample", title="示例案")
    for name in ("申请", "举证"):
        store.add_deadline("sample", name=name, date=dt.datetime.now(bridge.TZ).date().isoformat())
    replay(c, "/done 1")
    check("R02 replay closes only the saved deadline", [r["status"] for r in store.get("sample")["deadlines"]]
          == ["done", "open"])


def task_replay(c, check):
    def add():
        tasks.execute("add", kind="work", goal=f"查看回执{len(tasks.read()['items'])}", at=int(time.time()) + 3600)
    add()
    replay(c, "回执那个不用跟进了", add)
    check("R02 replay cannot cancel a new match", [r["status"] for r in tasks.read()["items"]]
          == ["cancelled", "active"])
    add()
    replay(c, "/tasks now 3")
    check("R02 run now does not reset a newer revision", tasks.read()["items"][2]["revision"] == 2)
    replay(c, "/tasks cancel 4", add)
    check("R02 absent numbered task stays absent on retry", tasks.read()["items"][3]["status"] == "active")


def approval_replay(c, check):
    c.pending()
    replay(c, "取消 1", c.pending)
    check("R02 cancellation cannot jump to another approval", c.approvals.has_pending())
    replay(c, "修改 1", c.pending)
    check("R02 revision cannot jump to another approval", c.approvals.has_pending())


def login(c, check):
    challenge = Mock()
    active = dict(status="WAITING_USER_CODE", kind="sms", challenge_id="login")
    challenge.get_active.return_value = active
    commit = Mock(return_value={"ok": True, "receipt": {}})
    c.args.update(challenge_store=challenge, commit_fn=commit)
    code = c.pending()["confirm_code"]
    c.say(code, reply_to_message={"caption": "登录时请回复短信验证码"})
    check("R08 direct login quote", challenge.submit_code.call_count == 1 and not commit.called)
    c.say(code)
    check("R08 bare current approval beats login", commit.call_count == 1 and challenge.submit_code.call_count == 1)
    code = c.pending()["confirm_code"]
    before = len(c.sent)
    c.say(code, reply_to_message={"text": "请核对"})
    check("R08 ambiguous quote asks once", len(c.sent) == before + 1 and "登录" in c.sent[-1]
          and challenge.submit_code.call_count == 1 and commit.call_count == 1)
    c.say("0000" if c.approvals.list_records(status="PENDING")[0]["approval_id"][-4:] != "0000" else "1111")
    check("R08 unrelated code reaches login", challenge.submit_code.call_count == 2)
    active["kind"] = "user_choice"
    c.say("确认提交 " + code)
    check("R08 explicit approval cannot answer site question", not challenge.submit_reply.called and commit.call_count == 2)
    c.pending()
    c.say("取消 1")
    check("R08 numbered approval sentence cannot answer site question", not challenge.submit_reply.called
          and not c.approvals.has_pending())
    active["kind"] = "sms"
    code = c.pending()["confirm_code"]
    running(c, [code])
    check("R08 active turn preserves masked approval for main loop", challenge.submit_code.call_count == 2
          and bool(c.state["pending_updates"]) and code not in str(c.state["pending_updates"]))


def auto(c, check):
    for text in ("自动提交恢复了。", "恢复自动提交了。", "自动提交恢复了吗", "自动提交恢复"):
        check("R09 no permission " + text, owner_intents.recognize(text) is None)
    for text in ("恢复自动提交", "可以自动提交了", "把自动提交打开"):
        check("R09 permission " + text, owner_intents.recognize(text) == "/auto on")


def feedback(c, check):
    path = c.root / "review"
    with patch.object(daily_review, "path", return_value=path):
        for outcome, age in (("answered", 0), ("done", 0), ("question", 20 * tasks.DAY)):
            row = dict(case="案", idea="回执", message="收到吗？", outcome=outcome, sent_at=time.time() - age)
            path.write_text(json.dumps({"history": [row]}))
            responses = [daily_review.feedback(msg(t)) for t in ("好", "不用了")]
            check("R13 unrelated reply " + outcome, responses == [[], []] and
                  json.loads(path.read_text())["history"] == [row])


def directives(c, check):
    tag = "[CONTROL: pause_followups]"
    for text in ("说明 " + tag, "`" + tag + "`", "~~~\n" + tag + "\n~~~", "> " + tag, "“" + tag + "”",
                 "举个例子：“\n" + tag + "\n”", "指令示例：\n" + tag, "```text\n" + tag + "\n```"):
        c.ai.return_value = (0, text, "")
        c.say("解释这个指令")
        check("R14 literal directive " + text.splitlines()[0], tasks.read()["enabled"] and tag in c.sent[-1])
        bridge.controls.tasks.command(["on"])
    c.ai.return_value = (0, "收到\n" + tag, "")
    c.say("[系统自动续跑] 接着办")
    check("R14 automatic continuation has no authority", tasks.read()["enabled"])
    c.say("这几天让我休息一下，先停下跟进")
    check("R14 standalone directive on owner turn", not tasks.read()["enabled"])


def run(root, check):
    for test in (buttons, delivery, deadlines, task_replay, approval_replay, login, auto, feedback, directives):
        folder = root / ("regression-" + test.__name__)
        folder.mkdir()
        policy = folder / "policy"
        policy.write_text('{"enabled":true}')
        with patch.dict(os.environ, AUTONOMY_POLICY_FILE=str(policy), FOLLOWUPS_FILE=str(folder / "tasks"),
                        DEADLINE_NOTIFY_STATE_FILE=str(folder / "notify")):
            test(Chat(folder), check)
