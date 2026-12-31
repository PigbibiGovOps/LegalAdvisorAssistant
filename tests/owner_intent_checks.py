import isolated_home  # noqa: F401
import json
import os
import time
from unittest.mock import Mock, patch

import approval_store
import followup_store as store
from followup_runner_checks import Fixture
from message_checks import msg, update
import owner_intents as intents
import telegram_agy_bridge as bridge
import telegram_inbox as inbox


class Chat:
    def __init__(self, root):
        self.root = root
        self.sent, self.cards = [], []
        self.state = {}
        self.ai = Mock(return_value=(0, "收到", ""))
        self.approvals = approval_store.ApprovalStore(root / "approvals")
        self.args = dict(allowed_chat_id="1", state=self.state, workspace=root, agy_bin="agy", model=None, mode=None,
                         extra_dirs=[], approval_store=self.approvals, send_text_fn=lambda _, text: self.sent.append(text),
                         send_card_fn=lambda _, text, kb: self.cards.append((text, kb)), exec_agy_fn=self.ai,
                         case_state_dir=root / "cases", ledger_path=root / "ledger", search_db_path=root / "search",
                         sessions_dir=root / "sessions")

    def say(self, text, **extra):
        bridge.handle_message_batch([dict(msg(text), **extra)], **self.args)

    def tap(self, button, sender=1):
        cb = {"message": msg(""), "id": "tap", "from": {"id": sender}, "data": button["callback_data"]}
        bridge.handle_callback_query(cb, allowed_chat_id="1", state=self.state, approval_store=self.approvals,
                                     send_text_fn=self.args["send_text_fn"])

    def enabled(self):
        return json.loads((self.root / "policy").read_text())["enabled"]

    def pending(self):
        return self.approvals.create(channel="womail", payload={}, target_label="示例", summary="示例材料",
                                     gate_report={"passed": True})


def recognition(check):
    groups = {
        "/auto off": ["先别自动提交了", "这几天什么都别自己发", "暂停自动提交", "把自动提交关掉", "请先别自动外发了。"],
        "/auto on": ["自动提交可以恢复了", "恢复自动提交", "现在可以继续自动提交了", "重新开启自动提交吧"],
        "/tasks off": ["先别跟进了", "先别帮我盯了", "暂停主动跟进"],
        "/tasks on": ["恢复跟进", "继续帮我盯着", "继续主动跟进吧"],
        "/tasks": ["你现在帮我盯着哪些事", "看看我的提醒", "你在跟进什么？", "有哪些提醒"],
        "/pending": ["有什么等我点头的", "有哪些需要我确认的？", "还有什么待确认的", "看看待确认的事项"],
        "/cases": ["有哪些近期期限", "最近有什么快到期的？", "看看我的案子", "在办案件", "有哪些案子快到期"],
        "/sessions": ["看看平台登录状态", "哪些平台还要登录", "登录情况"],
        "/status": ["在吗", "你还在吗？", "现在什么状态", "好了吗？"],
        "/tasks review off": ["别每天帮我看案子了", "不用每天翻案子了"],
        "/tasks review on": ["以后每天帮我看看案子"],
        "/new": ["开个新话题", "换个话题", "新话题"],
        "/model": ["现在用的是什么模型", "换模型", "你用的是哪个模型？"],
        "/model reset": ["恢复默认模型", "换回默认模型"],
        "/model sample-3": ["模型换成 sample-3", "切换模型到sample-3"],
        "/search 合同": ["搜一下合同", "搜索合同", "帮我搜下合同", "在案卷里搜合同"],
        "/stop": ["别写了", "不用查了", "停", "先别弄了", "先停一下！", "别再做了"],
    }
    groups[intents.TaskAction("cancel", "喝水", "")] = ["喝水那个取消吧", "取消喝水那个"]
    groups[intents.TaskAction("now", "回执", "work")] = ["回执那件事现在办", "现在就做回执那个"]
    for expected, samples in groups.items():
        misses = [s for s in samples if intents.recognize(s) != expected or not inbox.immediate(msg(s))
                  or not bridge.should_bypass_coalesce(msg(s))]
        check("TALK immediate " + str(expected), not misses, str(misses))


def near_misses(c, check):
    samples = [
        "不要暂停自动提交", "如果暂停自动提交会怎样", "对方说先别提交", "帮我写一句先别自动提交",
        "别恢复自动提交", "不要恢复自动提交", "先不要暂停跟进", "你能恢复自动提交吗", "暂停自动提交？",
        "恢复自动提交吗", "自动提交可以恢复了吗", "要是恢复自动提交呢", "等我说恢复自动提交再恢复",
        "对方说先别自动提交了", "“恢复自动提交”", "「别写了」", "邮件里写着自动提交可以恢复了",
        "暂停跟进然后查下进度", "暂停自动提交，同时看看有哪些案件", "恢复自动提交再帮我发邮件",
        "别写了，换个角度分析", "不用查了再写份材料", "先别弄了等我回来再办", "停一下说说理由",
        "我没说停", "不要停", "别取消喝水提醒", "如果喝水那个不用提醒了", "喝水那个不用提醒了吗",
        "取消喝水提醒并告诉我结果", "帮我搜合同再发给我", "搜索合同并总结", "先别自动提交\n顺便查一下",
        "切换到PDF", "如果你愿意就取消喝水提醒", "帮我搜合同再写封信", "模型换成 sample-3 然后写信", "新话题我想说的是合同", "把在吗翻译成英文", "先别自动提交" + "了" * 50,
    ]
    for sample in samples:
        c.say(sample)
    check("TALK conditional, quoted, compound and negative text reaches the model",
          c.ai.call_count == len(samples) and not any(inbox.immediate(msg(s)) for s in samples)
          and not any(bridge.is_stop_command(msg(s)) for s in samples) and not c.cards)
    c.ai.reset_mock()
    for extra in (dict(document={"file_id": "doc"}), dict(photo=[{"file_id": "pic"}]), dict(quote={"text": "引文"}),
                  dict(forward_origin={"type": "user"}), dict(entities=[{"type": "blockquote"}]), dict(video={"id": 1}),
                  dict(voice={"file_id": "raw"})):
        c.say("恢复自动提交", **extra)
    c.say("恢复自动提交", chat={"id": 2})
    replay = bridge._resume_message(dict(msg("恢复自动提交"), quote={"text": "引文"}), [])
    check("TALK attachments, forwards, quotes and other chats cannot resume", c.ai.call_count == 6 and "没听清" in c.sent[-1]
          and not c.enabled() and not inbox.immediate(replay))


def direct(c, check):
    c.say("恢复自动提交")
    check("TALK owner alone can resume in words", c.enabled() and "诉讼" in c.cards[-1][0])
    c.say("", voice={"file_id": "voice", "transcript": "先别自动提交了。"})
    check("TALK voice transcript takes the direct path", not c.enabled() and "全部等你确认" in c.cards[-1][0])
    c.say("暂停主动跟进")
    paused = not store.read()["enabled"]
    c.say("继续帮我盯着")
    c.say("模型换成 sample-3")
    switched = c.state["model_override"]
    c.say("恢复默认模型")
    for text in ("在吗", "新话题", "登录状态", "搜一下合同", "有什么等我点头的", "最近有哪些期限", "帮助", "自动提交状态"):
        c.say(text)
    replies = "".join(c.sent + [text for text, _ in c.cards])
    check("TALK fixed replies are conversational", paused and store.read()["enabled"] and switched == "sample-3"
          and c.state["model_override"] is None and not c.ai.called and "搜" in replies
          and not any(t in replies for t in ("/", "方案", "B 级", "一档", "AUTH_OK", "womail", "本周期", "额度消耗")))


def follow_talk(c, check):
    c.ai.reset_mock()
    for text in ("进展怎么样", "怎么样了？", "算了", "取消"):
        c.say(text)
    check("TALK progress and refusal words continue the conversation when idle", c.ai.call_count == 4)
    c.sent.clear()
    c.say("在吗")
    check("TALK a plain status question needs no model", c.ai.call_count == 4 and "我在" in c.sent[-1])


def named(c, check):
    now = int(time.time())
    def add(kind, goal):
        store.execute("add", kind=kind, goal=goal, at=now + 3600)
    add("remind", "记得喝水")
    add("work", "查快递回执")
    c.say("喝水那个不用提醒了")
    c.say("回执那个现在做")
    first, second = store.read()["items"]
    check("TALK cancel and run now by goal", first["status"] == "cancelled" and second["next_at"] <= time.time()
          and not c.ai.called)
    add("work", "看邮件回执")
    before = store.read()
    c.say("回执那个不用跟进了")
    rows = c.cards[-1][1]["inline_keyboard"]
    check("TALK multiple matches ask first", store.read() == before and len(rows) == 2
          and all("回执" in row[0]["text"] for row in rows))
    c.tap(rows[-1][0])
    check("TALK picked only the intended task", [r["status"] for r in store.read()["items"]] ==
          ["cancelled", "active", "cancelled"])
    c.say("取消跑步的提醒")
    check("TALK no match does not guess", "没找到" in c.sent[-1] and not c.ai.called)


def directives(c, check):
    c.say("/auto on")
    c.cards.clear()
    c.ai.return_value = (0, "收到\n[CONTROL: pause_auto]\n[CONTROL: pause_followups]\n[CONTROL: show_pending]\n"
                         "[CONTROL: show_cases]\n[CONTROL: show_tasks]\n[CONTROL: resume_auto]\n[CONTROL: resume_followups]", "")
    c.say("我想休息几天，先帮我停下来，再列出需要处理的事")
    check("TALK only safe model controls execute", not c.enabled() and not store.read()["enabled"]
          and len(c.cards) == 2 and len(c.sent) == 4 and "收到" in c.sent
          and all("CONTROL" not in text for text in c.sent))
    c.cards.clear()
    c.ai.return_value = (0, "[CONTROL: resume_auto]\n[CONTROL_BUTTON: resume_auto]\n[CONTROL: /auto on]", "")
    c.say("请读一下这封邮件", document={"file_id": "sample"})
    button = c.cards[-1][1]["inline_keyboard"][0][0]
    c.tap(button, sender=2)
    check("TALK model request and foreign tap cannot resume", not c.enabled() and "恢复自动提交" in button["text"])
    c.tap(button)
    check("TALK owner tap resumes without enabling follow-ups", c.enabled() and not store.read()["enabled"])


def workers(c, check):
    f = Fixture(c.root)
    f.stdout = "已核对\n[CONTROL: pause_auto]\n[CONTROL: pause_followups]\n[CONTROL_BUTTON: resume_auto]"
    f.pool.try_submit(msg("查另一个问题"), **f.args)
    f.pool.wait_all()
    check("TALK parallel worker has no control authority", c.enabled() and store.read()["enabled"]
          and f.sent == [("已核对", None)])
    f.add()
    f.action = lambda: store.execute("done", 1, result="已完成")
    f.tick()
    check("TALK scheduled worker has no control authority", c.enabled() and store.read()["enabled"]
          and len(f.prompts) == 2 and not any("CONTROL" in t for t, _ in f.sent))


def running(c, texts):
    updates = [update(i, text) for i, text in enumerate(texts, 1)]
    events = []
    def run(*args, interrupt_check_fn, **kwargs):
        interrupted = interrupt_check_fn()
        events.append((interrupted, len(c.sent) + len(c.cards)))
        return (bridge.INTERRUPTED_RC, "", "") if interrupted else (0, '{"response":"办完了","conversation_id":"old"}', "")
    with patch.object(bridge, "_run_with_keepalive", run):
        bridge.handle_message_batch([msg("请帮我起草材料")], **(c.args | dict(exec_agy_fn=None,
                                    interrupt_poll_fn=Mock(side_effect=[updates, []]))))
    return events


def live(c, check):
    store.execute("add", kind="remind", goal="喝水", at=int(time.time()) + 3600)
    texts = ["先别自动提交了", "恢复自动提交", "暂停跟进", "继续跟进", "你在盯哪些事", "喝水那个不用提醒了",
             "看看我的案子", "有什么等我点头的", "看看平台登录状态", "你还在吗", "开个新话题", "模型换成 sample-3", "搜合同"]
    c.state["conversation_id"] = "old"
    events = running(c, texts)
    check("TALK all controls answer during a turn without killing it or reviving old topic",
          events == [(False, len(texts))] and c.sent[-1] == "办完了" and c.state["conversation_id"] is None
          and c.state["model_override"] == "sample-3" and not c.state["pending_updates"]
          and store.read()["items"][0]["status"] == "cancelled", str(events))
    for text in ("停", "别写了", "不用查了", "先别弄了"):
        c.state.clear()
        events = running(c, [text])
        check("TALK immediate stop " + text, events[-1][0] and "已停下" in c.sent[-1] and not c.state["pending_updates"])


def priority(c, check):
    challenges = Mock()
    challenges.get_active.return_value = {"status": "WAITING_USER_CODE", "kind": "sms"}
    c.args["challenge_store"] = challenges
    c.say("取消")
    check("TALK cancel still reaches an active login without approvals", challenges.cancel_active.call_count == 1)
    rec = c.pending()
    events = running(c, ["取消"])
    c.args.pop("challenge_store")
    check("TALK approval cancellation takes precedence over stopping", not events[0][0]
          and c.approvals.get(rec["approval_id"])["status"] == "CANCELLED" and c.sent[-1] == "办完了"
          and challenges.cancel_active.call_count == 1)
    c.pending()
    c.say("修改 先别自动提交了")
    check("TALK revision stays a revision", c.ai.called and c.enabled() and not c.approvals.has_pending())
    rec = c.pending()
    commit = Mock(return_value={"ok": True, "receipt": {}})
    c.args["commit_fn"] = commit
    c.say(rec["confirm_code"])
    check("TALK four digits still route to approval", commit.call_count == 1 and c.ai.call_count == 1)


def help_examples(check):
    import re
    text = bridge.format_help_message()
    phrases = re.findall(r"“([^”]+)”", text)
    unmatched = [p for p in phrases if intents.recognize(p) is None]
    check("TALK help card examples are legal-focused and every quoted phrase maps to a local command",
          "喝水" not in text
          and "最近自动办了哪些事？" in text
          and "自动提交开着吗？" in text
          and len(phrases) >= 12
          and not unmatched,
          dict(unmatched=unmatched, count=len(phrases)))


def ux_polish_checks(root, check):
    import answer_promises as promises_mod
    import case_state as cs_mod
    import deadline_watch as dw_mod
    import second_look as sl_mod
    import tg_client as tgc_mod

    # 1. Strip leading intermediate tool-loop chatter and local file:/// links
    noisy = (
        "正在全国行政复议服务平台核查记录并填写申请表，稍后把预览发给你核对。\n"
        "正在查看全国行政复议服务平台的办理记录和草稿箱。\n"
        "已查实平台无草稿和已提交记录，正在填写向示例市司法局申请的行政复议表并上传材料，填好后把预览发给你核对。\n"
        "---\n"
        "查过了，平台没有草稿，最新《申请书》已准备好：[行政复议申请书.pdf](file:///home/user/LegalCases/申请书.pdf)"
    )
    cleaned = bridge.clean_owner_reply_text(noisy)
    html_out = tgc_mod.markdown_to_telegram_html("请核对 [证据目录.pdf](file:///tmp/a.pdf) 与 **重点结论**")
    check(
        "UX-P1 剥离多步工具轮前置“正在…”废话并清理本地 file:/// 路径",
        "正在全国行政复议" not in cleaned
        and "正在查看" not in cleaned
        and "file:///" not in cleaned
        and "《行政复议申请书.pdf》" in cleaned
        and "file:///" not in html_out
        and "《证据目录.pdf》" in html_out
        and "<b>重点结论</b>" in html_out,
        (cleaned, html_out),
    )

    # 2. second_look skips unrelated long commentary even when another case has waiting_owner work
    ux_folder = root / "ux-polish"
    ux_folder.mkdir()
    fu_file = ux_folder / "tasks.json"
    pol_file = ux_folder / "policy.json"
    pol_file.write_text(json.dumps({"enabled": True}), encoding="utf-8")
    ns_file = ux_folder / "notify.json"
    cdir = ux_folder / "cases"
    cstore = cs_mod.CaseStateStore(cdir)
    cstore.create(case_id="case-demo", title="示例市中院审判监督案", track="supervision")
    ns_file.write_text(
        json.dumps(
            {
                "triage": [
                    {
                        "event_key": "0000000000000001",
                        "source": "petition",
                        "event_type": "petition_substantive_reply",
                        "event_date": "2026-12-30",
                        "summary": "承办单位已出具书面答复",
                        "deadline": None,
                        "due_date": "",
                        "first_seen": "2026-12-30",
                        "notified": True,
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with patch.dict(
        os.environ,
        {
            "FOLLOWUPS_FILE": str(fu_file),
            "AUTONOMY_POLICY_FILE": str(pol_file),
            "DEADLINE_NOTIFY_STATE_FILE": str(ns_file),
            "LEGAL_CASE_STATE_DIR": str(cdir),
        },
    ):
        now = int(time.time())
        store.execute("add", kind="work", goal="接着办示例市司法局行政复议申请", at=now + 3600)
        store.execute("wait", 1, question="示例市司法局复议是改邮寄还是在线申请？")
        unrelated_delivery = {
            "owner_turn": True,
            "automatic": False,
            "text": "📩 转发短信：【示例区政务短信】您提出的区级协助信访事项不予受理，特此告知。" + "详情" * 20,
            "reply": "这是示例区政务部门对你信访件的不予受理答复，理由是群团组织不得干预个案审理。这类区级件继续申诉意义不大，精力放在主线即可。\n[PLAN] []",
        }
        worth_unrelated = sl_mod.worth(unrelated_delivery)

        # 3. Complete structured [PLAN] persists directly without spawning an extra LLM review round
        plan_delivery = {
            "owner_turn": True,
            "automatic": False,
            "text": "看你的，由你负责静默自动跟进",
            "reply": '好的，我会每周静默盯着示例省级部门督办进展。\n[PLAN] [{"kind":"work","goal":"查看示例省级部门督办进展","at":"2027-01-06 09:30","every_days":7}]',
        }
        snap_before = promises_mod.snapshot()
        promises_mod.check(
            plan_delivery,
            snap_before,
            [msg("看你的，由你负责静默自动跟进")],
            ["agy", "-p", "x"],
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("complete [PLAN] must not call review LLM")),
            ux_folder,
        )
        saved_goals = [r["goal"] for r in store.read()["items"]]

        # 4. /start dashboard + menu:* and triage:* callbacks work with zero LLM calls
        c = Chat(ux_folder)
        c.say("/start")
        start_card_text, start_kb = c.cards[-1]
        menu_btns = [b["callback_data"] for row in start_kb["inline_keyboard"] for b in row]
        c.tap({"callback_data": "menu:help"})
        c.tap({"callback_data": "triage:assign:00000000:case-demo"})
        reloaded_ns = dw_mod.load_notify_state(ns_file)
        check(
            "UX-P1/P2 无关长评跳过二次复审、完整[PLAN]零LLM直存、/start实时状态看板与一键认领回调",
            not worth_unrelated
            and "查看示例省级部门督办进展" in saved_goals
            and "在办案件：1 件" in start_card_text
            and "menu:cases" in menu_btns
            and "menu:pending" in menu_btns
            and "搜一下" in c.sent[-2]
            and "已归入《示例市中院审判监督案》" in c.sent[-1]
            and not reloaded_ns["triage"]
            and not c.ai.called,
            (worth_unrelated, saved_goals, start_card_text, c.sent[-2:]),
        )


def run(root, check):
    recognition(check)
    help_examples(check)
    ux_polish_checks(root, check)
    for test in (direct, near_misses, follow_talk, named, directives, workers, live, priority):
        folder = root / ("talk-" + test.__name__)
        folder.mkdir()
        policy = folder / "policy"
        policy.write_text(json.dumps({"enabled": test in (workers, priority)}))
        with patch.dict(os.environ, AUTONOMY_POLICY_FILE=str(policy), FOLLOWUPS_FILE=str(folder / "tasks")):
            test(Chat(folder), check)
