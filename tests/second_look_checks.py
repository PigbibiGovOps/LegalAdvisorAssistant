"""The second reading before an answer goes out. Synthetic data, the model is replaced by fixed answers."""
import json
import os
from unittest.mock import patch

import followup_store as store
import parallel_results
import private_trace
import second_look
import telegram_agy_bridge as bridge

ANSWER = "寄给示例市甲局就行。申请书和清单我已经排好版，你把合同发给我，我再一起整理成一份寄出的材料。"
BETTER = "合同在案卷里找到了，已经和申请书、清单放进同一份材料，寄给示例市甲局。\n[PLAN] []"


def said(text, rc=0):
    return rc, json.dumps(dict(response=text, conversation_id="c1"), ensure_ascii=False), ""


class Turn:
    def __init__(self, root):
        self.root, self.sent, self.looks, self.runs, self.state = root, [], [], [], {}

    def ask(self, first, look, again=None, *, arrives=False, **fields):
        """One turn as on the host: the answer, the second reading, and at most one repair."""
        self.runs.clear()
        self.looks.clear()
        replies = iter([first, again])
        news = [dict(update_id=900 + len(self.sent), message=dict(chat=dict(id=1), text="还有一件事"))] if arrives else []

        def run(cmd, cwd, *_, interrupt_check_fn=None, **__):
            self.runs.append(cmd[2])
            if len(self.runs) == 2 and interrupt_check_fn and interrupt_check_fn():
                return bridge.INTERRUPTED_RC, "", ""
            return said(next(replies))

        def read(cmd, cwd, timeout, **_):
            self.looks.append(cmd)
            return look if isinstance(look, tuple) else said(look)

        waiting = []
        with patch.object(bridge, "_run_with_keepalive", run), patch.object(second_look.agent_launcher, "run", read):
            bridge.handle_message_batch(
                [dict(chat=dict(id=1), text="把示例案的材料整理好寄出去", **fields)], "1", self.state, self.root, "agy", None, None,
                lambda _, text: self.sent.append(text), state_file=self.root / "state.json", extra_dirs=[],
                proactive_context_file=self.root / "notice", interrupt_updates_out=waiting,
                interrupt_poll_fn=lambda offset, _: news if len(self.runs) == 2 else [])
        return self.sent[-1], waiting


def answers(turn, check):
    said_, _ = turn.ask(ANSWER, '{"remark":"","handled":[]}')
    check("LOOK a good answer goes out unchanged", said_ == ANSWER and len(turn.runs) == 1 and len(turn.looks) == 1)
    look = turn.looks[0]
    check("LOOK the reader knows the talk and may not act", look[look.index("--conversation") + 1] == "c1"
          and "只读检查" in look[2] and ANSWER in look[2] and "整理好寄出去" in look[2])
    said_, _ = turn.ask(ANSWER, '```json\n{"remark":"合同他早就发过，先在案卷里找。","handled":[]}\n```', BETTER)
    check("LOOK a remark is worked off before he reads anything", said_ == BETTER.partition("\n")[0]
          and len(turn.sent) == 2 and "合同他早就发过" in turn.runs[1] and "正式提交仍须审批" in turn.runs[1])
    for name, look, again in (("reader fails", said("", 1), None), ("no JSON", "看起来不错", None), ("not an object", "[]", None),
                              ("repair is empty", '{"remark":"漏了证据"}', ""), ("repair is silent", '{"remark":"漏了证据"}', "[SILENT]")):
        check("LOOK the first answer stays: " + name, turn.ask(ANSWER, look, again)[0] == ANSWER)
    said_, waiting = turn.ask(ANSWER, '{"remark":"漏了证据"}', BETTER, arrives=True)
    check("LOOK a new message goes first and is not lost", said_ == ANSWER and [u["message"]["text"] for u in waiting] == ["还有一件事"])
    turn.ask("好，记下了。", "[]")
    check("LOOK a short confirmation needs no second reading", not turn.looks)
    turn.ask("好的，示例区那两件暂不处理的事项已经记妥，台账和提醒也都同步停掉了，以后想重启再告诉我。", "[]")
    check("LOOK a lightweight status reply without risk triggers skips second reading", not turn.looks)
    turn.ask(ANSWER + "\n[START_LOGIN: womail]", "[]")
    check("LOOK a login goes on at once", not turn.looks)
    rows = private_trace.read("look")
    check("LOOK the local trace has counts, never content", rows and {k for r in rows for k in r} == {
        "read", "remark", "changed", "seconds", "at"} and any(r["changed"] for r in rows))


def settled(turn, check):
    now = int(store.time.time())
    with store.transaction() as data:
        for goal, extra in (("整理示例案材料", dict(source="continuation")), ("示例案邮寄还是网上交", {}), ("每周看一次示例案", dict(every_days=7)),
                            ("提醒带原件", dict(kind="remind"))):
            store.add(data, **{**dict(kind="work", goal=goal, at=now + 86400, now=now), **extra})
    store.execute("wait", 2, question="邮寄还是网上交？")
    turn.ask(ANSWER, '{"remark":"","handled":[1,2,3,4,99,"2"]}')
    status = {r["number"]: r["status"] for r in store.read()["items"]}
    check("LOOK what the talk settled is not asked again, reminders and repeated checks stay",
          status == {1: "done", 2: "done", 3: "active", 4: "active"}
          and not any(r["pending_notices"] for r in store.read()["items"] if r["status"] == "done"))
    check("LOOK only open left-overs are shown to the reader", "每周看一次" not in turn.looks[0][2] and "邮寄还是网上交" in turn.looks[0][2])
    def edit_followup(cmd, cwd, *_, **__):
        turn.runs.append(cmd[2])
        if len(turn.runs) == 1:
            store.execute("add", kind="work", goal="核查示例信访进展", at=now + 86400, every_days=7)
            return said("好的，示例信访件已经归档留痕并记入静默跟进，平时不会定期打扰你，等有实质进展或答复再告诉你。\n[PLAN] []")
        return said("好的，示例信访已经安排每周定期查看，有进展再告诉你。\n[PLAN] []")
    turn.runs.clear()
    turn.looks.clear()
    with patch.object(bridge, "_run_with_keepalive", edit_followup), \
            patch.object(second_look.agent_launcher, "run",
                         lambda cmd, *a, **k: (turn.looks.append(cmd) or said('{"remark":"","handled":[]}'))):
        bridge.handle_message_batch(
            [dict(chat=dict(id=1), text="示例信访交给你静默盯")], "1", turn.state, turn.root, "agy", None, None,
            lambda _, text: turn.sent.append(text), state_file=turn.root / "state.json", extra_dirs=[],
            proactive_context_file=turn.root / "notice")
    check("LOOK sees follow-ups changed during this turn so contradictions can be caught",
          turn.looks and "核查示例信访进展" in turn.looks[0][2] and "本轮改动跟进" in turn.looks[0][2],
          turn.looks[0][2] if turn.looks else "")


def laws(turn, check):
    import law_check
    with patch.object(law_check, "check_text", return_value=[dict(citation="《示例办法》第三条", reason="已于2026-04-15废止", result="wrong"),
                                                            dict(citation="《示例法》第一条", reason="已核对", result="ok")]):
        turn.ask("依据《示例办法》第三条，对方应当在七个工作日内答复你，现在已经超过这个期限，可以要求它说明理由。", '{"remark":""}')
    check("LOOK a repealed rule is shown to the reader", "已于2026-04-15废止" in turn.looks[0][2] and "已核对" not in turn.looks[0][2])
    called = []
    with patch.object(law_check, "check_text", side_effect=lambda *a, **k: (called.append(a[0]) or [])):
        turn.ask("这份《示例裁定书》已帮你归档，你需要我把电子版再发一遍吗？", '{"remark":"","handled":[]}')
    check("LOOK skips online law lookup when reply only names a document title without articles", not called, called)


def leftovers(turn, check):
    context = turn.root / "notice"
    for text in ("[SILENT]", "正在核查目录。\n[SILENT]", '{"case":"a","idea":"b"}', "```json\n[1]\n```",
                 "你说的「等示例案出结果」，还没办完，我稍后接着办。",
                 "你要的文书，还没写完。回我「继续」，我就接着办。",
                 "这次没能拿到结果，请再试一次。"):
        parallel_results.append(context, "后台", text)
    path = turn.root / "parallel_handoffs.txt"
    check("LOOK silence, incomplete fallbacks and program data are no results", not path.exists())
    parallel_results.append(context, "甲", "甲案已查到。")
    dirty = json.dumps(dict(id="1" * 16, text="[并行任务已完成] 委托人问：甲\n已回复：正在核查。\n[SILENT]", at=int(store.time.time())), ensure_ascii=False)
    fallback = json.dumps(dict(id="2" * 16, text="[并行任务已完成] 委托人问：乙\n已回复：你说的「乙」，还没办完，我稍后接着办。", at=int(store.time.time())), ensure_ascii=False)
    path.write_text("\n".join([json.dumps(dict(id="0" * 16, text="上周的旧结果")), dirty, fallback, path.read_text()]))
    parts = []
    parallel_results.include(context, parts, False)
    check("LOOK stale and dirty handoffs no longer enter the talk",
          "甲案已查到" in parts[0] and "旧结果" not in parts[0] and "[SILENT]" not in parts[0] and "稍后接着办" not in parts[0],
          parts)
    context.write_text("关于这件事，法院有新通知，请留意是否需要签收。\n关于这件事，请留意补交的要求。\n示例法院案有新送达文书，请核对。\n", encoding="utf-8")
    turn.ask("好，记下了。", "[]")
    check("LOOK nameless proactive lines are stripped before entering the prompt",
          "关于这件事" not in turn.runs[0] and "示例法院案有新送达文书" in turn.runs[0],
          turn.runs[0] if turn.runs else "")


def parallel_owner(turn, check):
    import parallel_worker_pool as pool_mod
    pool = pool_mod.ParallelWorkerPool(max_workers=1, status_path=turn.root / "pw.json")
    replies = iter([said(ANSWER), said(BETTER)])
    runs, looks, sent = [], [], []

    def fake_isolated(cmd, cwd, timeout_seconds, background=False, msg=None, progress=None):
        runs.append(cmd)
        return next(replies)

    def fake_look(cmd, cwd, timeout, **_):
        looks.append(cmd)
        return said('{"remark":"合同他早就发过，先在案卷里找。","handled":[]}')

    with patch.object(pool_mod, "_run_isolated_agy", fake_isolated), \
            patch.object(second_look.agent_launcher, "run", fake_look):
        res = pool.try_submit(
            dict(chat=dict(id=1), text="把示例案的材料整理好寄出去"),
            chat_id="1", workspace=turn.root, agy_bin="agy", model=None, mode=None, extra_dirs=[],
            send_text_fn=lambda _, text: sent.append(text),
            proactive_context_file=turn.root / "notice",
        )
        pool.wait_all(timeout=5)
    check("LOOK parallel owner reply gets second reading with its conversation id and repairs before delivery",
          res.get("accepted") and len(looks) == 1 and looks[0][looks[0].index("--conversation") + 1] == "c1"
          and len(runs) == 2 and sent == [BETTER.partition("\n")[0]],
          (len(looks), len(runs), sent))
    # Scheduled background workers (on_complete set) must NOT trigger second_look.
    looks.clear()
    runs.clear()
    sent.clear()
    with patch.object(pool_mod, "_run_isolated_agy", lambda *a, **k: (runs.append(a[0]) or said(ANSWER))), \
            patch.object(second_look.agent_launcher, "run", fake_look):
        pool.try_submit(
            dict(chat=dict(id=1), text="定期核查示例案"),
            chat_id="1", workspace=turn.root, agy_bin="agy", model=None, mode=None, extra_dirs=[],
            send_text_fn=lambda _, text: sent.append(text),
            proactive_context_file=turn.root / "notice",
            on_complete=lambda rc, out, err: True,
        )
        pool.wait_all(timeout=5)
    check("LOOK scheduled background worker skips second reading", not looks and len(runs) == 1, (len(looks), len(runs)))


def run(ws, check):
    for test in (answers, settled, laws, leftovers, parallel_owner):
        root = ws / ("look_" + test.__name__)
        root.mkdir()
        with patch.dict(os.environ, FOLLOWUPS_FILE=str(root / "followups.json")), \
                patch.object(private_trace, "private_dir", return_value=root):
            test(Turn(root), check)
