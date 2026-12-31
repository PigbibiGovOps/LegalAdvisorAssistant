import isolated_home  # noqa: F401
import json
import os
from pathlib import Path
from unittest.mock import Mock, patch

import daily_review as review
import followup_controls as controls
import followup_schedule as schedule
import followup_store as store
import telegram_agy_bridge as bridge
from followup_runner_checks import Fixture

MONDAY = store.parse_time("2027-03-01 09:30")


def history():
    with review.transaction() as state:
        return state["history"]


def proposal(label, *, done=False):
    text = f"{label}的材料还差一页。原件在你那儿吗？"
    if done:
        text = f"关于{label}，对方已经签收。签收记录我帮你存好了。"
    return dict(case="sample", idea="核对" + label, outcome="done" if done else "question", message=text)


def deliver(f, obj):
    f.stdout = json.dumps({"response": json.dumps(obj, ensure_ascii=False)}, ensure_ascii=False)
    f.tick()


def owner(f, text, chat="owner"):
    execute = Mock(side_effect=AssertionError("Unexpected agent turn"))
    bridge.handle_message_batch([{"chat": {"id": chat}, "text": text}], "owner", {}, f.args["workspace"],
                                "agy", None, None, lambda *_: None, exec_agy_fn=execute)
    return not execute.called


def window(f, check):
    for stamp in ("2027-03-01 09:29", "2027-03-01 11:00", "2027-02-28 10:00", "2026-02-17 10:00"):
        f.now = store.parse_time(stamp)
        f.tick()
    check("REVIEW outside window, weekend and holiday", not f.prompts)
    f.now = store.parse_time("2026-02-14 10:59")
    f.tick()
    f.tick()
    check("REVIEW makeup workday, silent and once across restart", len(f.prompts) == 1 and not f.sent
          and schedule.claim(f.now, 60, review=True) is None)
    f.now = MONDAY
    f.tick()
    check("REVIEW 09:30 Beijing inclusive, isolated", len(f.prompts) == 2
          and "--conversation" not in f.prompts[-1] and review.HEADER in f.prompts[-1][2])


def gates(f, check):
    f.pending = True
    f.tick()
    f.pending = False
    f.state.update(in_flight_batch=[{"text": "busy"}])
    f.tick()
    f.state.clear()
    f.state.update(quota_wait={"model": "sample", "reset_at": f.now + 1000})
    f.tick()
    f.state.clear()
    f.auth = {"status": "WAITING_USER_CODE"}
    f.tick()
    f.auth = None
    with patch.object(f.pool, "active_count", return_value=1):
        f.tick()
    controls.command(["off"])
    f.tick()
    controls.command(["on"])
    owner(f, "/tasks review off")
    owner(f, "/tasks review on", "foreign")
    f.tick()
    check("REVIEW skips busy, quota, login, global pause and owner-only switch", not f.prompts and store.read()["enabled"])
    owner(f, "/tasks review on")
    with patch.object(f.pool, "try_submit", return_value={"accepted": False}):
        f.tick()
    check("REVIEW worker admission race refunds", not store.read().get("review_runs"))
    f.rc, f.stderr = 1, "RESOURCE_EXHAUSTED Resets in 2h"
    f.tick()
    check("REVIEW quota response shares cooldown, no error text", len(f.prompts) == 1
          and f.runner.cooldown["reset_at"] == f.now + 7200 and not f.sent)


def budget(f, check):
    for i in range(4):
        f.add(goal=f"事项{i}")
    with store.transaction() as data:
        for row in data["items"]:
            row.update(runs=[f.now - 100] * 5, next_at=f.now + 100)
    f.tick()
    check("REVIEW respects shared twenty-run ceiling", not f.prompts)
    with store.transaction() as data:
        data["items"][0]["runs"].pop()
    f.tick()
    f.now += 120
    f.tick()
    check("REVIEW uses last slot, blocking ordinary work", len(f.prompts) == 1 and review.HEADER in f.prompts[0][2])
    f.now += store.DAY - 150
    f.tick()
    check("REVIEW due follow-up has priority when slots reopen", len(f.prompts) == 2
          and review.HEADER not in f.prompts[-1][2])


def material(f, check):
    workspace = f.args["workspace"]
    (workspace / "ACTIVE_CASES_DIGEST.md").write_text("案卷摘要")
    cases = Path(os.environ["LEGAL_CASE_STATE_DIR"])
    cases.mkdir()
    case = dict(case_id="sample", title="测试案件", stage="drafting",
                events=[dict(at="2027-02-28", summary="收到补正"), dict(at="2027-01-02", summary="过时动态")])
    (cases / "sample.json").write_text(json.dumps(case))
    watch = Path(os.environ["DEADLINE_NOTIFY_STATE_FILE"])
    watch.write_text(json.dumps(dict(triage=[dict(first_seen="2027-03-01", summary="新来信")])))
    f.add(goal="核对档案")
    with store.transaction() as data:
        data["items"][0]["next_at"] += 600
    cards = [dict(approval_id="apr_example", confirm_code="4829", summary="待批材料", payload={"private": "omitted"})]
    f.args.update(approval_store=Mock(list_records=Mock(return_value=cards)))
    obj = proposal("清单", done=True)
    deliver(f, obj)
    text = f.prompts[-1][2]
    check("REVIEW includes digest, current cases, recent notices, open work, safe pending summaries",
          all(v in text for v in ("案卷摘要", "测试案件", "收到补正", "新来信", "核对档案", "待批材料"))
          and all(v not in text for v in ("过时动态", "4829", "omitted")))
    check("REVIEW delivers finished result as plain text once", f.sent[-1] == (obj["message"], None)
          and history()[0]["outcome"] == "done" and history()[0]["date"] == "2027-03-01")
    f.now += store.DAY
    with store.transaction() as data:
        data["items"][0]["next_at"] += store.DAY
    deliver(f, proposal("档案"))
    check("REVIEW open goal suppressed, history included", "核对清单" in f.prompts[-1][2] and len(history()) == 1)


def feedback(f, check):
    obj = proposal("收据")
    deliver(f, obj)
    owner(f, "不用", "foreign")
    check("REVIEW foreign reply ignored", history()[0]["outcome"] == "question")
    with patch.object(review.time, "time", return_value=f.now):
        check("REVIEW owner decline bypasses agent", owner(f, "不用") and history()[0]["outcome"] == "declined")
    f.now += store.DAY
    deliver(f, dict(obj, idea="核对 收据！", message="还差收据。你能找一下吗？"))
    check("REVIEW declined idea never repeated", len(f.sent) == 1 and "declined" in f.prompts[-1][2])
    f.now += store.DAY
    deliver(f, proposal("进度"))
    with patch.object(review.time, "time", return_value=f.now):
        controls.owner_context([{"text": "查一下别的案子"}], None)
        check("REVIEW unrelated turn does not count", history()[-1]["outcome"] == "question")
        context = controls.owner_context([{"text": "在我这儿"}], None)
    check("REVIEW owner response ties into main turn", history()[-1]["outcome"] == "answered"
          and f.sent[-1][0] in context[0])


def existing(f, check):
    card = {"approval_id": "apr_sample", "summary": "核对收据", "confirm_code": "4817"}
    cards = [card]
    f.args.update(approval_store=Mock(list_records=Mock(return_value=cards)))
    deliver(f, proposal("收据"))
    check("REVIEW pending card suppresses overlapping idea", not f.sent)
    f.now += store.DAY
    deliver(f, dict(proposal("材料"), message="确认码是4817。要用吗？"))
    check("REVIEW no confirmation codes sent or retained", not history() and not f.sent)
    f.now += store.DAY
    f.action = lambda: cards.append({"approval_id": "apr_new", "summary": "核对签收"})
    with patch.object(f.runner, "show_cards") as shown:
        deliver(f, proposal("签收", done=True))
    check("REVIEW result of newly prepared work delivered with its card", len(f.sent) == 1
          and shown.call_args.args == (["apr_new"],))
    f.now += store.DAY
    deliver(f, proposal("报告"))
    review.feedback({"text": "不用", "reply_to_message": {"text": f.sent[0][0]}})
    check("REVIEW quoted refusal targets earlier idea", [r["outcome"] for r in history()] == ["declined", "question"])


def silence(f, check):
    obj = proposal("资料")
    bad = ("早上好。你在吗？", "一、进度。二、结果。", "你有吗？发我吗？", "好。[START_LOGIN: foo]可以吗？", "一。二。三。四？")
    check("REVIEW rejects greetings, lists, multiple questions, directives and long reports",
          not any(review.parse(json.dumps(dict(obj, message=t))) for t in bad))
    for item in ([obj, obj], {"text": "raw agent response"}, dict(obj, message=bad[3])):
        deliver(f, item)
        f.now += store.DAY
    check("REVIEW no raw worker replies or side effects", not f.sent and not history())
    f.action = lambda: controls.command(["review", "off"])
    deliver(f, obj)
    check("REVIEW pause in flight suppresses delivery", not f.sent)


def weekly(f, check):
    for day in range(5):
        f.now = MONDAY + day * store.DAY
        deliver(f, proposal(str(day), done=True))
        if day == 1:
            review.feedback({"text": "收到", "reply_to_message": {"text": f.sent[-1][0]}})
    check("REVIEW three messages per rolling week", len(f.sent) == 3)
    f.now = MONDAY + 7 * store.DAY
    deliver(f, proposal("新进度", done=True))
    check("REVIEW weekly budget reopens", len(f.sent) == 4)


def ignored(f, check):
    for day in range(4):
        f.now = MONDAY + day * store.DAY
        deliver(f, proposal(str(day), done=day == 1))
    with review.transaction() as state:
        until = state.get("paused_until")
    check("REVIEW three ignored ideas pause silently", len(f.sent) == 3 and len(f.prompts) == 3
          and until == f.now + 14 * store.DAY and all(r["outcome"] == "ignored" for r in history()))
    f.now += 13 * store.DAY
    f.tick()
    check("REVIEW still paused", len(f.prompts) == 3)
    f.now += store.DAY
    deliver(f, proposal("新事项"))
    check("REVIEW automatic resume without resetting history", len(f.sent) == 4 and len(history()) == 4)


def run(root, check):
    for test in (window, gates, budget, material, feedback, existing, silence, weekly, ignored):
        home = root / ("review-" + test.__name__)
        home.mkdir()
        with patch.dict(os.environ, HOME=str(home), FOLLOWUPS_FILE=str(home / "followups.json"),
                        LEGAL_CASE_STATE_DIR=str(home / "states"), DEADLINE_NOTIFY_STATE_FILE=str(home / "watch.json")):
            f = Fixture(home)
            f.now = MONDAY
            test(f, check)
