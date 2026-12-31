import isolated_home  # noqa: F401
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from unittest.mock import Mock, patch

import case_state
import followup_store
from legal_deadlines import TZ
from message_checks import msg
from owner_intent_checks import Chat
import owner_outcomes
import parallel_worker_pool
import phone_messages as phone
import telegram_agy_bridge as bridge


def reply(value):
    return 0, json.dumps(dict(response=value), ensure_ascii=False), ""


def prompt(c):
    return c.ai.call_args.args[0][2]


def download(fid, directory, name):
    directory.mkdir(exist_ok=True)
    path = directory / (fid + "_" + name)
    path.write_bytes(b"synthetic fixture")
    return path


def sources(c, check):
    record = c.pending()
    code = record["confirm_code"]
    examples = [dict(forward_origin=dict(type="hidden_user", sender_user_name="来信人")),
                dict(forward_from_chat=dict(title="资料室")), dict(entities=[{"type": "blockquote"}]),
                {"from": {"id": 2}}, {"via_bot": {"is_bot": True}}, {"sender_chat": {"id": 3}}]
    for fields in examples:
        attempts = []
        for text in (code, "取消提交" + code, "修改" + code + " 内容", "/done 1", "先别跟进了"):
            item = dict(msg(text), **fields)
            saved = bridge._resume_message(item, [record])
            attempts.append(any(k in saved for k in ("commit_target", "approval_action")))
            c.ai.reset_mock()
            c.say(text, **fields)
            attempts.append(not c.ai.called or code in prompt(c))
        check("References cannot confirm, cancel, revise or close " + next(iter(fields)),
              not any(attempts) and c.approvals.get(record["approval_id"])["status"] == "PENDING")
        for text in ("演示事宜已经结束", "演示事宜不用跟进了", "演示事宜办好了"):
            item = dict(msg(text), **fields)
            c.say(text, **fields)
            entry = dict(type="USER_INPUT", content=prompt(c))
            check("Reference remains visible, never an owner assertion", text in entry["content"]
                  and not owner_outcomes.owner_text(item, "1") and not owner_outcomes.from_input(entry))
    challenge = Mock()
    challenge.get_active.return_value = dict(status="WAITING_USER_CODE", kind="sms", challenge_id="sample")
    for word in ("取消", "改扫码", "123456"):
        check("Reference cannot answer a challenge", not bridge.intake.relay(
            dict(msg(word), **examples[0]), challenge, lambda *_: word, Mock()))
    check("No forwarded challenge side effects", not challenge.submit_code.called and not challenge.cancel_active.called)
    check("Unattributed historical text cannot close a matter",
          not owner_outcomes.from_input(dict(type="USER_INPUT", content="演示事宜已经结束")))
    for sender in ({"id": 2}, {"id": 1, "is_bot": True}):
        cb = dict(message=msg(""), data="apr:cancel:" + record["approval_id"], **{"from": sender})
        bridge.handle_callback_query(cb, state={}, allowed_chat_id="1", approval_store=c.approvals, send_text_fn=Mock())
        check("Another sender cannot use a saved button", c.approvals.get(record["approval_id"])["status"] == "PENDING")
    c.approvals.cancel(record["approval_id"])


def relationships(c, check):
    c.args.update(download_fn=download)
    origin = dict(type="user", sender_user=dict(first_name="来信人"))
    batch = [dict(msg("请看看这个"), message_id=1), dict(msg(""), message_id=2, caption="第一件事",
             photo=[dict(file_id="a")]), dict(msg(""), message_id=3, caption="另一件事",
             document=dict(file_id="b", file_name="notice.pdf"), forward_origin=origin)]
    batch.append(dict(msg("演示事宜已经办结"), message_id=4, forward_origin=origin))
    for reply_text in ("按第二个方案来", "把最后一段改短些", "帮我看看这个"):
        item = dict(msg(reply_text), message_id=5, reply_to_message=dict(message_id=7, text="先读或先整理" + "甲"*600),
                    quote={"text": "先整理"})
        original = [*batch, item]
        queue = bridge._inbox({}, None, "1", c.approvals, None)
        queue.receive([dict(update_id=i, message=m) for i, m in enumerate(original, 1)])
        saved = [u["message"] for u in json.loads(json.dumps(queue.state))["pending_updates"]]
        with patch.object(owner_outcomes, "beside"):
            bridge.handle_message_batch(saved, **c.args)
        rows = json.loads(prompt(c).removeprefix(phone.HEADER))["messages"]
        check("Ordered media relationships survive queue and retry",
              [r["message_id"] for r in rows] == list(range(1, 6))
              and rows[1]["caption"] == "第一件事" and "a_photo" in rows[1]["attachment"]
              and rows[2]["caption"] == "另一件事" and "b_notice" in rows[2]["attachment"]
              and rows[2]["sender"] == "来信人" and rows[3]["source"] == "转发资料")
        check("Quoted alternative stays on the main thread",
              not parallel_worker_pool.can_dispatch_in_parallel(item, state={})
              and rows[4]["reply_to_message"]["message_id"] == 7 and rows[4]["quote"]["text"] == "先整理"
              and 5 < len(rows[4]["reply_to_message"]["text"]) <= 400)
    c.say("看看这个\n事情已经结束", entities=[dict(type="blockquote", offset=5, length=6)])
    parts = json.loads(prompt(c).removeprefix(phone.HEADER))["messages"][0]["parts"]
    check("Inline quote stays usable without attributing its words to the owner",
          parts == [{"本人": "看看这个\n"}, {"引用资料": "事情已经结束"}])
    left = [dict(msg(""), photo=[dict(file_id=str(i))], caption="这个" if i == 1 else "") for i in range(2)]
    right = [dict(m, caption="" if m["caption"] else "这个") for m in left]
    check("Moving a caption changes the combined request",
          bridge.coalesce_messages(left, download_fn=download, inbox=c.root) !=
          bridge.coalesce_messages(right, download_fn=download, inbox=c.root))
    records = [dict(msg("演示事宜办好了"), date=9), batch[-1], dict(msg("另一件事办好了"), date=10)]
    check("Mixed history includes only direct words in order",
          list(owner_outcomes.assertions(dict(type="USER_INPUT", content="[turn 0123456789ab]（程序对照用）\n" + phone.render(records)))) ==
          [(9, "演示事宜办好了"), (10, "另一件事办好了")])


def voice(c, check):
    c.args["download_fn"] = download
    clip = {"file_id": "note"}
    samples = [("款项改为三百元", "三百元"), ("日期改成下月初五", "下月初五"), ("收件人改为示例甲", "示例甲")]
    for words, fact in samples:
        c.ai.reset_mock()
        c.ai.side_effect = [reply(dict(transcript=words, facts=[fact, "捏造"])), reply("我按你说的改。")]
        c.say("", voice=clip)
        check("Isolated voice decoding then main answer " + fact, c.ai.call_count == 2
              and "--conversation" not in c.ai.call_args_list[0].args[0] and words in prompt(c)
              and "note_voice" in prompt(c) and fact in c.sent[-1] and "捏造" not in c.sent[-1])
    for bad in ((1, "", ""), reply("我听到了"), reply(dict(transcript=""))):
        c.ai.reset_mock()
        c.ai.side_effect = [bad]
        c.say("", voice=clip)
        check("Missing transcript has one clear failure", c.sent[-1] == phone.MISSED and c.ai.call_count == 1)
    rec = c.pending()
    for words in ("验证码是六五四三二一", "确认提交", rec["confirm_code"], "批准提交" + rec["confirm_code"]):
        c.ai.reset_mock()
        c.ai.side_effect = [reply(dict(transcript=words))]
        c.say("", voice=clip)
        check("A spoken code or final consent requires typing", c.ai.call_count == 1 and c.sent[-1] == phone.TYPE
              and c.approvals.get(rec["approval_id"])["status"] == "PENDING")
    c.approvals.cancel(rec["approval_id"])
    c.ai.side_effect = [reply(dict(transcript="请解释这份通知")), (429, "", "network")]
    c.say("", voice=clip)
    saved = c.state["waiting_requests"][-1]["batch"]
    c.ai.reset_mock()
    c.ai.side_effect = [reply("这是一份通知。")]
    bridge.handle_message_batch(saved, **c.args)
    check("Voice retries reuse words and audio", c.ai.call_count == 1 and "请解释这份通知" in prompt(c)
          and "note_voice" in prompt(c))
    c.ai.side_effect = None


def long_text(c, check):
    for letter, count in (("甲", 11), ("乙", 17), ("a", 40)):
        observed = []
        batch = [dict(msg(letter*4096), message_id=i) for i in range(count)]
        def run(cmd, cwd):
            path = next((Path(cwd) / ".phone-input").glob("*.txt"))
            rows = json.loads(path.read_text().removeprefix(phone.HEADER))["messages"]
            observed.append((path, path.stat().st_mode & 0o777, rows, len(cmd[2].encode())))
            subprocess.run([shutil.which("true") or "/usr/bin/true", *cmd[1:]], check=True)
            return reply("读完了。")
        bridge.handle_message_batch(batch, **dict(c.args, exec_agy_fn=run))
        path, mode, rows, size = observed[0]
        check("Long paste is complete, private and disposable", size < 1000 and mode == 0o600 and not path.exists()
              and len(rows) == count and all(r["text"] == letter*4096 for r in rows))


def speed(c, check):
    def elapsed(item):
        ticks = [0]
        def poll(offset, wait):
            ticks[0] += wait
            return []
        bridge.drain_coalesce_updates(item, [], state={}, allowed_chat_id="1", debounce_seconds=3.5,
                                      poll_fn=poll, now_fn=lambda: ticks[0])
        return ticks[0]
    for text in ("我发的附件能看清吗？", "材料整理好了吗？", "把这段话改短一些", "明天需要带什么。",
                 "帮我看一下这份文件", "请整理所有附件", "请解释这张截图"):
        check("No debounce for a standalone sentence", elapsed(msg(text)) < 1)
    for text in ("等一下，我发张照片", "我马上上传文件", "还有一张截图"):
        check("Wait for announced files", elapsed(msg(text)) >= 6)
    check("Album still waits", elapsed(dict(msg(""), media_group_id="sample")) >= 3.5)
    started, release = threading.Event(), threading.Event()
    start = time.monotonic()
    phone.typing(lambda: (started.set(), release.wait(2)))
    check("Typing does not block", started.wait(.8) and time.monotonic() - start < 1)
    release.set()
    state = dict(conversation_id="old", turn_count=15)
    queue = bridge._inbox(state, None, "1", c.approvals, None)
    path = c.root / "MEMORY_COMPACT.md"
    path.write_text("原来的记忆")
    def changed(cmd, cwd):
        state.update(conversation_id="next")
        path.write_text("过期整理")
        return reply("整理完了")
    bridge.compact_idle(state, queue, None, c.approvals, c.root, "agy", None, None, changed, {})
    check("Stale idle compaction cannot rotate or overwrite new conversation",
          state["conversation_id"] == "next" and path.read_text() == "原来的记忆")


def seed(c):
    now = int(time.time())
    store = case_state.CaseStateStore(c.args["case_state_dir"])
    store.create(case_id="example", title="青松事项", stage="awaiting_reply")
    store.add_event("example", event_type="notice", summary="材料已经签收")
    store.add_deadline("example", name="提交证据", date=(dt.datetime.now(TZ).date()+dt.timedelta(days=1)).isoformat())
    session = c.args["sessions_dir"] / "sample.session.json"
    session.parent.mkdir(exist_ok=True)
    session.write_text(json.dumps(dict(channel="sample", display_name="示例平台", status="AUTH_OK", last_checked_at=now)))
    with followup_store.transaction() as data:
        followup_store.add(data, kind="work", goal="留意青松事项", at=now+86400, now=now)
    submitted = c.pending()
    c.approvals.mark_submitted(submitted["approval_id"], {})
    return store, session


def direct(c, check):
    store, session = seed(c)
    examples = {
        "证据": ["明天有什么到期的", "最近有哪些期限？", "有什么快到期的", "接下来哪些事要截止"],
        "签收": ["最近有什么新消息", "有什么新的？", "有什么新进展"],
        "青松事项": ["青松事项的进度怎么样", "青松事项怎么样了", "青松事项到哪一步了"],
        "示例材料": ["最近交了什么", "你提交了哪些材料？", "你替我递交了什么"],
        "留意青松事项": ["你还在盯什么", "你在跟进哪些事", "目前关注哪些事项"],
        "登录成功": ["登录成功了吗", "登上了没", "示例平台登录好了没有"],
    }
    c.ai.reset_mock()
    for fact, texts in examples.items():
        for text in texts:
            c.say(text)
            check("Record answer " + text, not c.ai.called and fact in c.sent[-1] and c.sent[-1].count("。") == 2)
            c.ai.reset_mock()
    for status in ("waiting_owner", "stuck"):
        with followup_store.transaction() as data:
            data["items"][-1].update(status=status, question="选哪一天？")
        c.say("你在跟进哪些事")
        check("A blocked follow-up is not shown as scheduled, " + status, "最早安排" not in c.sent[-1])
        c.ai.reset_mock()
    store.create(case_id="other", title="青松事项")
    session.with_name("second.session.json").write_text(session.read_text())
    for text in ("青松事项怎么样了", "登录成功了吗", "交了什么费用", "提交什么材料", "明天要交什么", "最近该关注什么", "最近有什么要办的事", "这些期限怎么算", "有新消息就告诉我",
                 "先帮我登录看看", "帮我看看这个", "如果明天到期怎么办", "这份材料什么时候交"):
        c.say(text)
        check("Unclear or compound request uses the agent " + text, c.ai.called)
        c.ai.reset_mock()
    for name in ("资料室", "来信人", "示例单位"):
        c.say("最近交了什么", forward_sender_name=name)
        check("Forwarded question is material", c.ai.called and name in prompt(c))
        c.ai.reset_mock()


def outdated(c, check):
    store = case_state.CaseStateStore(c.args["case_state_dir"])
    store.create(case_id="stale", title="绿树事项")
    stamp = dt.datetime.now(TZ) - dt.timedelta(hours=51)
    store.add_event("stale", event_type="notice", summary="待受理", at=stamp.isoformat())
    for text in ("绿树事项进展如何", "绿树事项怎么样了", "绿树事项有结果了吗"):
        c.ai.reset_mock()
        c.say(text)
        check("Outdated record goes to the agent " + text, c.ai.called)


def run(root, check):
    base = root / "phone-input"
    base.mkdir()
    with patch.dict(os.environ, HOME=str(base), FOLLOWUPS_FILE=str(base / "followups.json"),
                    LEGAL_CASES_DIR=str(base), ADVISOR_WORKSPACE=str(base), PROACTIVE_CONTEXT_FILE=str(base / "context")):
        for test in (sources, relationships, voice, long_text, speed, direct, outdated):
            folder = base / test.__name__
            folder.mkdir()
            test(Chat(folder), check)
