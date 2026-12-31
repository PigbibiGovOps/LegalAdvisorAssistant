import isolated_home  # noqa: F401
import io
import json
import os
import threading
import urllib.error
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import advisor_ops
import approval_store
import followup_store as store
import followup_schedule as schedule
import followup_runner as runner
from followup_runner_checks import Fixture
from parallel_worker_pool import ParallelWorkerPool
import telegram_agy_bridge as bridge
import tg_client


def msg(text):
    return {"chat": {"id": 1}, "text": text}


def update(uid, text):
    return dict(update_id=uid, message=msg(text))


def recover(path):
    return bridge.recover_in_flight_state(bridge.load_state(path), path, allowed_chat_id="1",
                                          send_text_fn=lambda *_: None, notify_retry=False)


def coalescing(root, check):
    state = {"offset": 2}
    path = root / "burst"
    first = msg("起草诉状，附件马上发")
    bridge.begin_in_flight_turn(state, path, [first], [])
    fetch = Mock(side_effect=[[update(2, "新增证据")], KeyboardInterrupt()])
    try:
        bridge.drain_coalesce_updates(first, [], allowed_chat_id="1", state=state, state_file=path, poll_fn=fetch)
    except KeyboardInterrupt:
        pass
    batch, tail = recover(path)
    check("MSG-11 interrupted coalescing retains the expanded batch", bridge.load_state(path)["offset"] == 3
          and batch == [first, msg("新增证据")] and tail == [])
    queue = [update(3, "/tasks"), update(4, "补充说明")]
    bridge.begin_in_flight_turn(state, path, [], queue + queue)
    recover(path)
    check("MSG-11 repeated restarts retain one copy of the tail", recover(path)[1] == queue)


def run_main(root, path, poll, agy, sent):
    env = dict(TELEGRAM_BOT_TOKEN="fake", TELEGRAM_CHAT_ID="1", ADVISOR_WORKSPACE=str(root),
               BRIDGE_STATE_FILE=str(path), BRIDGE_HEARTBEAT_FILE=str(root / "heartbeat"),
               BRIDGE_DEBOUNCE_SECONDS="0", PARALLEL_WORKERS="off",
               POST_LOGIN_RESUME_FILE=str(root / "no_resume"), APPROVAL_STORE_DIR=str(root / "empty_store"))
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, **env))
        stack.enter_context(patch.object(bridge.signal, "signal"))
        stack.enter_context(patch.object(runner, "start"))
        stack.enter_context(patch.object(bridge.time, "sleep", side_effect=KeyboardInterrupt))
        stack.enter_context(patch.multiple(bridge, tg_poll_updates=poll, _run_with_keepalive=agy,
                                          tg_set_my_commands=Mock(), tg_call=Mock(),
                                          tg_send_text=lambda _, chat, text, **kw: sent.append(text)))
        bridge.main()


def first_write(root, check):
    path = root / "first_write"
    burst = [update(1, "开头"), update(2, "/help"), update(3, "后文")]
    replace = os.replace

    def crash(src, dest):
        replace(src, dest)
        if dest == path and bridge.load_state(path)["offset"]:
            raise KeyboardInterrupt

    with patch.object(os, "replace", crash):
        run_main(root, path, Mock(side_effect=[burst, KeyboardInterrupt]), Mock(), [])
    state = bridge.load_state(path)
    check("MSG-11 first offset checkpoint already covers every accepted message",
          state["offset"] == 4 and state["pending_updates"] == burst)


def control_tail(root, check):
    path = root / "control_tail"
    burst = [update(1, "原来的工作"), update(2, "/tasks"), update(3, "后面的消息")]
    sent, prompts = [], []

    def poll(token, offset, wait, **kwargs):
        if not offset:
            return burst
        if wait:
            raise KeyboardInterrupt
        return [item for item in burst if item["update_id"] >= offset]

    def run(cmd, *args, interrupt_check_fn=None, **kwargs):
        prompts.append(cmd[2])
        if interrupt_check_fn and interrupt_check_fn():
            return bridge.INTERRUPTED_RC, "", ""
        return 0, "办好了", ""

    run_main(root, path, poll, run, sent)
    check("MSG-12 buffered tail follows a control exactly once", len(prompts) == 2
          and sum("后面的消息" in p for p in prompts) == 1 and sent.count("办好了") == 2
          and len(sent) == 3 and not bridge.load_state(path)["pending_updates"])


def controls(root, check):
    texts = ["/tasks", "/help", "/status", "/pending", "/cases", "/sessions", "/model", "/tutorial"]
    updates = [update(i, t) for i, t in enumerate(texts, 1)]
    updates += [dict(update_id=9, callback_query=dict(id="tap", data="quota:mute", message=msg("按钮"))),
                update(10, "另一个独立问题"), update(10, "另一个独立问题")]
    sent, tail, hits = [], [], []

    def running(*args, interrupt_check_fn, **kwargs):
        hits.append((interrupt_check_fn(), len(sent)))
        return (bridge.INTERRUPTED_RC, "", "") if hits[-1][0] else (0, "原来的工作办好了", "")

    with patch.object(bridge, "_run_with_keepalive", running):
        bridge.handle_message_batch([msg("帮我整理")], "1", {}, root, "agy", None, None,
                                    lambda _, text: sent.append(text), extra_dirs=[], interrupt_updates_out=tail,
                                    interrupt_poll_fn=Mock(side_effect=[updates, []]), debounce_seconds=0)
    check("MSG-13 inline commands and buttons leave the original process alive",
          hits == [(False, len(texts) + 1)] and sent[-1] == "原来的工作办好了" and tail == [updates[-1]])


def interrupted(root, check):
    approvals = approval_store.ApprovalStore(root / "masked")
    rec = approvals.create(channel="womail", payload={}, target_label="材料", summary="测试", gate_report={"passed": True})
    code = rec["confirm_code"]
    path, state = root / "interrupt", {}
    first = msg("原来的消息")
    bridge.begin_in_flight_turn(state, path, [first], [])
    updates = [update(1, "另一个问题"), update(2, "不对，改一下"), update(3, code)]
    updates[0]["message"]["reply_to_message"] = msg(code)

    def running(*args, interrupt_check_fn, **kwargs):
        interrupt_check_fn()
        raise KeyboardInterrupt

    with patch.object(bridge, "_run_with_keepalive", running):
        try:
            bridge.handle_message_batch([first], "1", state, root, "agy", None, None, lambda *_: None,
                                        state_file=path, approval_store=approvals, extra_dirs=[],
                                        interrupt_poll_fn=lambda *_: updates)
        except KeyboardInterrupt:
            pass
    batch, tail = recover(path)
    check("MSG-11 correction, deferred text and masked confirmation survive interruption",
          batch == [first, msg("不对，改一下")] and [u["update_id"] for u in tail] == [1, 3]
          and code not in json.dumps(tail, ensure_ascii=False) and tail[-1]["message"]["text"] == "确认提交")


def parallel(root, check):
    path, state = root / "parallel_state", {}
    gate = threading.Event()
    pool = ParallelWorkerPool(max_workers=1, status_path=root / "workers")
    first = msg("起草诉状")
    bridge.begin_in_flight_turn(state, path, [first], [])
    sent = []

    def running(*args, interrupt_check_fn, **kwargs):
        interrupt_check_fn()
        return 0, "原件已整理好", ""

    with patch.object(bridge, "_run_with_keepalive", running), patch("parallel_worker_pool._run_isolated_agy",
            side_effect=lambda *_: (gate.wait(5) and 0, "另件已办好", "")):
        try:
            bridge.handle_message_batch([first], "1", state, root, "agy", None, None, lambda _, t: sent.append(t),
                                        state_file=path, extra_dirs=[], parallel_pool=pool, parallel_dispatch_seconds=0,
                                        interrupt_poll_fn=lambda *_: [update(1, "帮我核对另一个文件"), update(2, "以后再看")])
            saved = root / "crash"
            saved.write_bytes(path.read_bytes())
        finally:
            gate.set()
            pool.wait_all()
    notices = []
    run_main(root, saved, Mock(side_effect=KeyboardInterrupt), Mock(return_value=(0, "接着办", "")), notices)
    check("MSG-11 restart asks for just the unfinished job and keeps rejected work",
          sum("帮我核对" in t and "再发" in t for t in notices) == 1 and notices.count("接着办") == 1)
    check("MSG-11 delivered worker removed without dropping the main queue",
          bridge.load_state(path)["pending_updates"] == [update(2, "以后再看")] and sent.count("另件已办好") == 1)


def reminders(root, check):
    now = 1801620000
    args = dict(kind="remind", goal="交费", at=now + 60, case_id="A", until=now + store.DAY + 60)
    with patch("time.time", return_value=now):
        for change in ({}, dict(case_id="B"), dict(next="查看回执"), dict(every_days=1), dict(until=now + 61)):
            store.execute("add", **(args | change))
        same = store.execute("add", **args)
    check("MSG-14 only exact duplicates report an existing reminder",
          len(store.read()["items"]) == 5 and same.get("existing") and same["number"] == 1)
    sent = []
    for ok in (False, True, True):
        for r in schedule.maintain(now + store.DAY + 61):
            runner.remind(r, now + store.DAY + 61, lambda text, kb: sent.append(text) or ok)
    check("MSG-15 due final slots retry until delivered then close once", len(sent) == 10
          and all(r["status"] == "done" and r["result"] == "已发送提醒" for r in store.read()["items"]))


def delivery(root, check):
    calls = []
    raw = "<示例>" * 900

    def send(token, method, payload, **kw):
        calls.append(payload)
        if payload.get("parse_mode"):
            raise ValueError("markup")
        return {"ok": True}

    with patch.object(tg_client, "tg_call", send):
        try:
            tg_client.tg_send_text("", "1", raw)
        except ValueError:
            pass
        tg_client.tg_send_text("", "1", "**正文**", reply_markup={"inline_keyboard": []}, disable_notification=True)
    check("MSG-21 expanded HTML sent plain and rejected HTML falls back with markup intact",
          calls[0] == {"chat_id": "1", "text": raw} and len(calls) == 3 and "parse_mode" not in calls[-1]
          and calls[-1]["disable_notification"] == "true" and "reply_markup" in calls[-1])
    log = io.StringIO()
    for reason in ("message is not modified", "message text is empty"):
        refused = urllib.error.HTTPError("https://example.org", 400, "Bad Request", {},
                                         io.BytesIO(json.dumps({"description": reason}).encode()))
        with patch.object(tg_client.urllib.request, "urlopen", side_effect=refused), patch("sys.stderr", log):
            try:
                tg_client.tg_call("sample-token", "sendMessage", {"text": "正文"}, retries=1)
            except urllib.error.HTTPError:
                pass
    check("MSG-25 the log says why Telegram refused, without the message or the token",
          log.getvalue() == "[telegram] sendMessage refused: HTTP 400 message text is empty\n")
    path, state = root / "delivery", {}
    first = [msg("把全文发来")]
    bridge.begin_in_flight_turn(state, path, first, [])
    agy = Mock(return_value=(0, "甲" * 3900 + raw, ""))
    calls.clear()

    def unreliable(token, method, payload, **kwargs):
        calls.append(payload["text"])
        if payload["text"] == raw and calls.count(raw) == 1:
            raise OSError("offline")
        return {"ok": True}

    def attempt(batch, current):
        bridge.handle_message_batch(batch, "1", current, root, "agy", None, None,
                                    lambda chat, text: tg_client.tg_send_text("", chat, text), exec_agy_fn=agy,
                                    state_file=path, extra_dirs=[])

    with patch.object(tg_client, "tg_call", unreliable):
        try:
            attempt(first, state)
        except OSError:
            pass
        batch, _ = recover(path)
        if batch:
            attempt(batch, bridge.load_state(path))
    check("MSG-21 restart continues at failed part without rerunning the agent",
          calls == ["甲" * 3900, raw, raw] and agy.call_count == 1 and not bridge.load_state(path)["in_flight_batch"])


def login(root, check):
    f = Fixture(root)
    f.add()
    f.action = lambda: store.execute("wait", 1, question="方便登录吗？")
    f.stdout = "[LOGIN_BUTTON: womail]"
    cards = []
    f.args["send_card_fn"] = lambda chat, text, kb: cards.append(kb)
    f.tick()
    f.tick()
    # The login button rides the question notice instead of a separate card.
    cards += [kb for _, kb in f.sent if kb and "followup-login:" in str(kb)]
    check("MSG login button sent once with the question", len(cards) == 1)
    data = cards[0]["inline_keyboard"][0][0]["callback_data"]
    callback = dict(id="tap", message=msg("登录"), data=data)
    with patch("time.time", return_value=f.now), patch.object(
            bridge, "_has_running_login_subprocess", return_value=False), patch.object(
            bridge.subprocess, "Popen") as launch:
        launch.return_value.communicate.return_value = ('{"asked":true}', "")
        launch.return_value.returncode = 2
        bridge.handle_callback_query(callback, allowed_chat_id="1", state={}, workspace=root, approval_store=None,
                                     send_text_fn=lambda *_: None, answer_cb_fn=lambda *_: None)
    env = launch.call_args.kwargs["env"]
    with patch.dict(os.environ, env), patch("time.time", return_value=f.now):
        with patch.dict(os.environ, TELEGRAM_BOT_TOKEN="fake", TELEGRAM_CHAT_ID="1"), patch.object(
                tg_client, "tg_send_text") as retry:
            advisor_ops.chat_login.followup_reply("womail", env["FOLLOWUP_LOGIN_REF"], None).finish(2, "")
            button = retry.call_args.kwargs["reply_markup"]["inline_keyboard"][0][0]
            check("MSG failed login retry button retains the scheduled reference",
                  button["callback_data"] == data and data.startswith("followup-login:"))
        wrong = bridge.mark_post_login_ready("petition")
        reply = advisor_ops.chat_login.followup_reply("womail", env["FOLLOWUP_LOGIN_REF"], lambda *_: None)
        reply.finish(0, '{"status":"AUTH_OK"}')
        ok = f.first()["status"] == "active"
        again = bridge.followup_login.resume(env["FOLLOWUP_LOGIN_REF"], "womail", "")
    f.action = lambda: store.execute("done", 1, result="已核对")
    f.stdout = "[SILENT]"
    f.pending = True
    f.tick()
    paused = len(f.prompts) == 1
    f.pending = False
    f.tick()
    check("MSG login resumes only its waiting work once through the scheduler",
          not wrong and ok and not again and paused and len(f.prompts) == 2 and f.first()["status"] == "done"
          and runner.HEADER in f.prompts[-1][2])


def stale_login(root, check):
    f = Fixture(root)
    f.add()
    url = "https://example.invalid/" + "a" * 80
    f.stdout = f"[LOGIN_BUTTON: web:sample|{url}]"
    f.action = lambda: store.execute("wait", 1, question="方便登录吗？")
    cards = []
    f.args["send_card_fn"] = lambda chat, text, kb: cards.append(kb)
    f.tick()
    f.tick()
    cards += [kb for _, kb in f.sent if kb and "followup-login:" in str(kb)]
    ref = cards[0]["inline_keyboard"][0][0]["callback_data"] if cards else ""
    with patch.dict(os.environ, FOLLOWUP_LOGIN_REF=ref.split(":")[-1]), patch("time.time", return_value=f.now):
        wrong = bridge.mark_post_login_ready("sample", url=url + "other")
        store.execute("cancel", 1)
        stale = bridge.mark_post_login_ready("sample", url=url)
    check("MSG scheduled web login fits in a button and cannot revive cancelled work",
          0 < len(ref.encode()) <= 64 and not wrong and not stale and f.first()["status"] == "cancelled")
    with patch.dict(os.environ, FOLLOWUPS_FILE=str(root / "bot_login.json")):
        fb = Fixture(root)
        fb.add(goal="【新来件自动闭环】处理来信", source="bot")
        fb.action = lambda: store.execute("wait", 1, question="请登录沃邮箱")
        fb.stdout = "[LOGIN_BUTTON: womail]"
        bot_cards = []
        fb.args["send_card_fn"] = lambda chat, text, kb: bot_cards.append(kb)
        fb.tick()
        fb.tick()
    check("MSG bot-origin follow-up retains standalone login card when notice is suppressed",
          len(bot_cards) == 1 and "followup-login:" in str(bot_cards[0]))


def browser(root, check):
    repo = Path(bridge.__file__).resolve().parents[1]
    docs = [repo / name for name in ("advisor/TOOLS.md", "skills/legal-advisor/references/browser-playbooks.md")]
    check("MSG-24 sandbox login documentation uses host tools",
          all("~/.config/legal-advisor/mcp-browser" not in path.read_text() and "web-login" in path.read_text()
              and "web-agent" in path.read_text() for path in docs))
    tools = (repo / "advisor/TOOLS.md").read_text(encoding="utf-8")
    agents = (repo / "advisor/AGENTS.md").read_text(encoding="utf-8")
    needed = ("build_pleading.py --input", "case_state.py event --case-id", "intake_official_doc.py --case-id",
              "petition_queue.py list", "law_check.py lookup", "deadline_watch.py --dismiss", "modal_resolver.py")
    check("MSG-25 TOOLS.md documents direct CLI flags within 14.5KB prompt budget",
          len(tools.encode()) + len(agents.encode()) <= 14500 and all(tok in tools for tok in needed),
          (len(tools.encode()) + len(agents.encode()), [t for t in needed if t not in tools]))


def run(ws, check):
    root = ws / "message_checks"
    root.mkdir()
    for test in (coalescing, first_write, control_tail, controls, interrupted, parallel, reminders, delivery, login, stale_login, browser):
        with patch.dict(os.environ, FOLLOWUPS_FILE=str(root / (test.__name__ + ".json")),
                        POST_LOGIN_RESUME_FILE=str(root / "resume"), PROACTIVE_CONTEXT_FILE=str(root / "context")):
            test(root, check)
