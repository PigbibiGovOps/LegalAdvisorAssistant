import isolated_home  # noqa: F401
from contextlib import redirect_stdout
import datetime as dt
import io
import json
import os
import re
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import case_state as cs
import court_feeds as feeds
import court_sms
import deadline_watch as dw
import followup_store as tasks
import login_feedback
import login_loop
import login_sites
import matter_checks as matters
import owner_outcomes as owner
import petition_closures as closures
import private_trace as trace
import quiet_messages as quiet
from parallel_worker_pool import worker_message
import watch_polling as polling

OLD = ("2026-12-10 · womail · 沃邮箱 → someone@example.com · 回执：smtp（建议复核截止 2026-12-25）｜在办，"
       "期限是 2026-12-25，已经过期，请尽快核对。",
       "2026-12-22 · some_portal_unseen · 某市医疗保障局 · 回执：AB2026000000（建议复核截止 2026-12-29）｜在办，"
       "期限是 2026-12-29，仅剩 2 天。",
       "某市律协投诉某律所某律师执业违规 · 某律协投诉受理跟进核查，期限是 2026-12-25，已经过期，请尽快核对。")
REPORT = ("下午好，临近傍晚帮你过了一遍今天的动态，有三个渠道暂时还没能完整查到最新记录，先如实跟你说一声："
          "法院的「文书送达」还是没能查全，我会再试。法院的「我的案件」还是没能查全，我会再试。"
          "信访记录还是没能查全，我会再试。如果这会儿方便，建议你也可以顺手自行查看一下这几个渠道…")
DAY = dt.date(2026, 12, 27)


def ledger():
    return "\n".join(f"| 2026-12-{i+1:02} | some_portal_unseen | 某市医疗保障局 | 门诊事项 | "
                     f"回执：AB2026000000（建议复核截止 2026-12-{i+1:02}） | 在办 |" for i in range(30))


def scan_checks(check, root):
    store = cs.CaseStateStore(root / "cases")
    store.create(case_id="alpha", title="门诊事项")
    for name in ("台账节点：建议复核截止", "投诉受理跟进核查", "查进度", "复核进展"):
        store.add_deadline("alpha", name=name, date="2026-12-25")
    path = root / "ledger.md"
    path.write_text(ledger())
    args = ["watch", "--force", "--ledger", str(path), "--case-state-dir", str(store.base_dir)]
    with patch.object(sys, "argv", args), patch.object(dw, "run_daily_autonomous_planner"), \
            patch.object(dw, "send_telegram", return_value=True) as send, \
            patch.object(dw.notice_voice.aph, "_call_gemini_json", return_value=dict(messages=[dict(n=1, text=REPORT)])):
        check("Thirty synthetic historical checks stay silent through main", dw.main() == 0 and not send.called)
        store.add_deadline("alpha", name="举证", date=dt.datetime.now(dw.TZ).date().isoformat())
        dw.main()
        check("Rejected rewrite never leaks a raw row", send.call_count == 1 and "的证据" in send.call_args.args[2]
              and quiet.valid(send.call_args.args[2]) and REPORT not in send.call_args.args[2])
    check("Check rows absent from owner deadlines", len(store.open_deadlines()) == 1)
    check("Free text alone is silent", not dw.parse_ledger_deadlines("| 事项 | 在办 | 期限 2026-12-29 |", DAY))
    check("Old and new labels stay private", not dw.parse_ledger_deadlines(ledger().replace("建议复核截止", "下次查看"), DAY))
    item = dict(summary="门诊事项 · 举证", date="2026-12-29", days_left=2, deadline_id="task-a")
    for key in ("2026-12-29|门诊事项", "2026-12-29|" + item["summary"], dw.deadline_key(item)):
        state_path = root / "legacy.json"
        state_path.write_text(json.dumps({"deadlines": {key: "soon"}}))
        state = dw.load_notify_state(state_path)
        check("Persisted old and current stages migrate silently",
              not dw.filter_new_urgent_deadlines([item], state) and dw.deadline_key(item) in state["deadlines"])


def schedule_checks(check, root):
    store = cs.CaseStateStore(root / "schedules")
    mail = ledger().splitlines()[0].replace("某市医疗保障局", "沃邮箱 → someone@example.com")
    mt, = matters.groups(store, mail)
    matching = {"from": "办公室 <someone@example.com>", "subject": "回复：Re: 门诊事项", "category": "official_reply"}
    different = dict(matching, **{"from": "other@example.com"})
    check("Mail reply requires both address and topic", list(matters.evidence(mt, [different, matching])) == [matching])
    extra = ledger().splitlines()[0].replace("AB2026000000", "XY123456")
    rows = matters.groups(store, ledger() + "\n" + extra)
    check("Same receipt and same target/subject form one group", len(rows) == 1)
    group, = rows
    state = {}
    for day in (DAY, DAY + dt.timedelta(days=1), DAY + dt.timedelta(days=2)):
        matters.schedule(store, rows, state, day, [], {})
    rec = state["checks"][group["key"]]
    check("Increasing private spacing", rec["attempts"] == 2 and rec["next"] == "2027-01-02")
    signal = {"receipt_no": "XY123456", "category": "official_reply"}
    matters.schedule(store, rows, state, DAY, [signal], {})
    check("Correlated reply recorded even between checks", rec["done"] and rec["important"])
    resolved = matters.groups(store, ledger() + "\n" + extra.replace("在办", "已收到答复"))
    check("Existing ledger result wins", resolved[0]["resolved"])
    state = {}
    group["limit"] = "2026-12-26"
    due = matters.schedule(store, rows, state, DAY, [], {})
    check("Only one final question", matters.question(due, state, DAY, 3) and not matters.question(due, state, DAY, 3)
          and not matters.schedule(store, rows, state, DAY + dt.timedelta(days=1), [], {}))
    post_closure_checks(check, root)


def post_closure_checks(check, root):
    store = cs.CaseStateStore(root / "post-closure")
    store.create(case_id="exec-demo", title="示例执行案", stage="closed")
    closed_at = int(dt.datetime(2026, 12, 28, 11, 0, tzinfo=tasks.BEIJING).timestamp())
    case = store.get("exec-demo")
    case["created_at"] = "2026-12-28T11:00:00+08:00"
    case["updated_at"] = "2026-12-28T11:00:00+08:00"
    case["events"][-1]["at"] = "2026-12-28T11:00:00+08:00"
    store._path("exec-demo").write_text(json.dumps(case, ensure_ascii=False), encoding="utf-8")
    before_t = closed_at - 86400
    after_t = closed_at + 86400
    due_t = int(dt.datetime(2027, 1, 8, 9, 30, tzinfo=tasks.BEIJING).timestamp())
    with patch.dict(os.environ, {"FOLLOWUPS_FILE": str(root / "post-closure-followups.json")}):
        with tasks.transaction() as data:
            old_task = tasks.add(data, kind="work", goal="核查示例执行案进度", at=due_t, now=before_t,
                                 source="bot", case_id="exec-demo")
            new_task = tasks.add(data, kind="work", goal="复核示例执行案案款到账情况", at=due_t, now=after_t,
                                 source="bot", case_id="exec-demo")
        state = {}
        matters.schedule(store, matters.groups(store, ""), state, DAY + dt.timedelta(days=2), [], {})
        by_no = {r["number"]: r["status"] for r in tasks.read()["items"]}
        check("Closed case closes prior bot check but keeps follow-up created after closure",
              by_no[old_task["number"]] == "done" and by_no[new_task["number"]] == "active", by_no)
        # Also verify a signal-resolved open case does not close a bot follow-up added afterwards.
        store.create(case_id="reply-demo", title="示例监督件", stage="submitted")
        sig_t = int(dt.datetime(2026, 12, 29, 10, 0, tzinfo=tasks.BEIJING).timestamp())
        with tasks.transaction() as data:
            prior_sig = tasks.add(data, kind="work", goal="复核示例监督件回复", at=due_t, now=sig_t - 3600,
                                  source="bot", case_id="reply-demo")
        with patch.object(matters.time, "time", return_value=sig_t):
            matters.schedule(store, matters.groups(store, ""), state, DAY + dt.timedelta(days=2),
                             [{"case_id": "reply-demo", "category": "official_reply"}], {})
        with tasks.transaction() as data:
            later_sig = tasks.add(data, kind="work", goal="复核示例监督件退款到账", at=due_t, now=sig_t + 3600,
                                  source="bot", case_id="reply-demo")
        matters.schedule(store, matters.groups(store, ""), state, DAY + dt.timedelta(days=3), [], {})
        by_no = {r["number"]: r["status"] for r in tasks.read()["items"]}
        check("Signal resolution closes prior bot check but keeps follow-up created later",
              by_no[prior_sig["number"]] == "done" and by_no[later_sig["number"]] == "active", by_no)


def owner_checks(check, root):
    store = cs.CaseStateStore(root / "facts")
    store.create(case_id="beta", title="公园收费")
    for name in ("跟进核查", "上诉", "补正"):
        store.add_deadline("beta", name=name, date="2026-12-29")
    tasks.execute("add", source="bot", kind="work", goal="查进度", at=int(time.time()) + 120, case_id="beta")
    msg = {"chat": {"id": 7}, "from": {"id": 7}, "date": 10}
    def tell(text, kind, quote=None):
        msg["date"] += 1
        with patch.object(owner.matching, "_request", return_value=dict(index=0, kind=kind, quote=quote or text)) as ask:
            owner.live([dict(msg, text=text)], "7", store.base_dir, root / "absent")
            return ask.call_count
    def statuses():
        return [d["status"] for d in store.get("beta")["deadlines"]]
    check("No model on queries or negative statements", not tell("公园收费还没有结果", "result"))
    tell("公园收费有结果了", "result", "公园收费已经有结果了")
    check("Invented quotes cannot change dates", statuses() == ["open"] * 3)
    tell("公园收费有结果了", "result")
    check("Owner words close only bot checks", statuses() == ["done", "open", "open"]
          and store.get("beta")["events"][-1]["summary"] == "公园收费有结果了"
          and tasks.read()["items"][0]["status"] == "done")
    tell("那件事还没完", "reopen")
    check("Conversational undo restores linked work", statuses() == ["open"] * 3
          and tasks.read()["items"][0]["status"] == "active")
    tell("公园收费我已经上诉了", "done")
    check("Explicit action only", statuses() == ["done", "done", "open"])
    store.create(case_id="gamma", title="公园收费")
    tell("公园收费我已补正了", "done")
    check("Ambiguous title refused", statuses()[-1] == "open")
    text = "| 其他事项 | 类别 | 在办 | 2026-12-29 前必须补正 |"
    other = cs.CaseStateStore(root / "other")
    group = next(g for g in matters.groups(other, text) if g.get("ledger"))
    words = "其他事项我已补正了"
    with patch.object(owner.matching, "_request", return_value=dict(index=0, kind="done", quote=words)):
        owner.process(other, [group], [(40, words)], time.monotonic() + 2)
    check("Explicit action closes a ledger-only date", not dw.undismissed(dw.parse_ledger_deadlines(text, DAY), {}))


def backfill_checks(check, root):
    brain = root / "brain" / "demo" / ".system_generated/logs"
    brain.mkdir(parents=True)
    msg = {"chat": {"id": 7}, "from": {"id": 7}, "text": "绿地事项有结果了", "date": 30}
    state = dict(in_flight_batch=[msg, dict(msg, forward_date=6), dict(msg, **{"from": {"id": 8}})])
    (root / "bridge").write_text(json.dumps(state))
    raw = [dict(type="USER_INPUT", source="owner", content=f"河道办理有结果了{i}", timestamp=i) for i in range(10)]
    raw += [dict(type="PLANNER_RESPONSE", content="我办好了"), dict(type="USER_INPUT", role="tool", content="已完成"),
            dict(type="USER_INPUT", content="【以下为网页】我办好了")]
    (brain / "transcript.jsonl").write_text("\n".join(map(json.dumps, raw)))
    end = time.monotonic() + 5
    rows = owner.history(end)
    check("Only owner input newest first", len(rows) == 11 and rows[0] == (30, msg["text"]) and rows[1][0] == 9)
    groups = [{"key": "demo", "title": "河道办理"}]
    with patch.object(owner.matching, "_request", return_value={"index": -1}) as model:
        owner.process(None, groups, rows, end, backfill=True)
        check("At most eight history calls", model.call_count == 8)
        owner.process(None, groups, rows, end, backfill=True)
        calls = model.call_count
        owner.process(None, groups, rows, end, backfill=True)
        owner.process(None, groups, [(90, "新的事情有结果了")], 0, backfill=True)
        check("Backfill resumes once and respects time", calls == model.call_count == 11)


def gate_checks(check):
    import telegram_agy_bridge as bridge
    check("Owner's three examples and unsolicited failure report rejected", not any(map(quiet.valid, (*OLD, REPORT))))
    check("No internal identifiers", not any(map(quiet.valid, ("状态：403", "收到 AB2026000000", "登录 portal_hidden", "a@b.cn"))))
    check("At most three matters", quiet.batch(["第一件", "第二件", "第三件", "第四件"]).count("\n") == 2)
    stage = bridge._infer_initial_stage_from_prompt("帮我登录全国行政复议服务平台")
    text = bridge._format_live_progress_text(bridge._infer_live_progress_stage(None, fallback_stage=stage), 60)
    check("Login request never reported as drafting", "登录" in text and "起草" not in text)
    state = {}
    with patch.object(polling.time, "time", side_effect=[1, 86400, 86401, 300000]):
        warnings = [polling.part_notice(state, "court_online", "demo/deliveries", True, REPORT, False) for _ in range(4)]
    sentence, keyboard = quiet.finish(None, state, [], DAY)
    check("Unread deliveries after a day give one sentence without an unwarranted login",
          list(map(bool, warnings)) == [False, False, True, False] and sentence.count("。") == 1
          and "期限" in sentence and not keyboard and not quiet.finish(None, state, [], DAY)[0])


def lists(check):
    court = feeds.CourtFeeds()
    court._append("cases", [{"cah": "a"}, {}, {"cah": "b"}])
    court._append("cases", [{"cah": "b"}])
    court.totals["cases"] = 4
    court._append("deliveries", [{"sdbh": "z"}])
    check("Short overlapping pages and missing optional fields", not court.complete_list("cases") and court.complete_list("deliveries"))
    feed = closures.PetitionList()
    response = SimpleNamespace(url="getTsjyxxList", status=200,
                               json=lambda: {"code": 200, "data": {"tsjyxxList": [{"xfjbh": "a", "blzt": "1"}, {}]}})
    feed.observe(response)
    feed.check_coverage(100)
    check("Keep readable siblings, never certify a malformed feed", feed.failed and feed.skipped and len(feed.rows) == 1)
    response.status = 500
    feed.observe(response)
    check("Failed page stays incomplete", feed.failed)
    with trace.scan(True), patch.dict(trace.BUDGET, petition=0.01):
        value = trace.bounded("petition", lambda: time.sleep(0.04), "defer")
        check("Slow channel independent of next", value == "defer" and trace.bounded("womail", lambda: 1, 0) == 1)
    rows_empty, _ = feeds.lists.decode({"code": 200, "data": {"list": [], "records": []}}, "deliveries", feeds.FIELDS["deliveries"])
    check("Court list envelope with multiple empty list fields decodes as empty", rows_empty == [], rows_empty)
    detail_url = "https://example.gov.cn/web/detail?id=demo1"
    detail_page = Mock(url=detail_url)
    detail_page.goto.return_value = SimpleNamespace(ok=True)
    detail_page.wait_for_function.side_effect = [TimeoutError("slow spa"), None]
    detail_page.inner_text.return_value = "办理进度：\n办理时间：已办结\n告知内容：已答复\n办理相关附件：\n"
    with patch.object(trace, "left", return_value=30.0):
        lines = closures.load_detail(detail_page, detail_url)
    check("Petition detail retries once after a transient SPA timeout",
          detail_page.goto.call_count == 2 and "办理相关附件：" in lines, detail_page.goto.call_count)


def court_names(check):
    """Every court message names its own matter, whatever the court wrote."""
    from adapters.court_online import CourtOnlineAdapter
    filing = dict(court="示例市甲区人民法院", title="某甲诉某乙公司等合同纠纷一案", status="审核不通过")
    said = {
        "short": "材料不全。",
        "several": "无法确认关联性。请补充材料。另案已由他院受理！请核实；谢谢。",
        "number": "（2026）示0101民初12345号案已受理，请补充材料后重新提交。",
        "long": "根据现有材料无法确认原告与被告之间存在关联，" * 8,
        "none": "",
    }
    lines = {}
    for key, opinion in said.items():
        rows = CourtOnlineAdapter.summarize_court_updates(
            dict(filings=[dict(filing, review_opinion=opinion)]), dict(filings=[dict(filing, status="审核中")]))
        lines[key] = list(quiet.notices("court", rows))
    check("Each court message names its matter and ends once", all(
        len(v) == 1 and filing["title"] in v[0] and "没有通过" in v[0] and "。。" not in v[0] and "这件事" not in v[0]
        for v in lines.values()))
    check("A quoted case number still leaves the demand", "补充材料" in lines["number"][0] and "12345" not in lines["number"][0])
    check("An unnamed notice says so", "没写明" in quiet.update(dict(summary="x" * 200), "court", "请补充材料" + "x" * 200))


def court_old_news(check):
    """What the site showed all along is not news when a longer list is read for the first time."""
    from adapters.court_online import CourtOnlineAdapter
    import court_news
    now = dt.datetime(2027, 3, 20, 10, tzinfo=dt.timezone(dt.timedelta(hours=8)))

    def filing(key, submitted="", updated="", status="审核不通过"):
        return dict(id=key, court="示例市甲区人民法院", title=f"某{key}诉某公司合同纠纷", status=status,
                    submitted_at=submitted, updated_at=updated)

    def said(rows, known=(), kind="filings"):
        found = CourtOnlineAdapter.summarize_court_updates({kind: rows}, {kind: list(known)}, now=now)
        return " ".join(row["summary"] for row in found)
    old = filing("甲", "2026-09-01 09:00:00", "2026-09-10 09:00:00")
    millis = filing("乙", "1788224400000", "1789002000000")
    late = filing("丙", "2026-09-01", "2027-03-18 09:00:00")
    copied = filing("丁", "2027-03-05", "2027-03-05")
    undated = filing("戊")
    text = said([old, millis, late, copied, undated])
    check("An old filing seen for the first time stays silent", "某甲" not in text and "某乙" not in text, text)
    check("A recent, copied or missing date is still announced", all(f"某{k}" in text for k in "丙丁戊"), text)
    check("A real change of an old filing is always announced", "某甲" in said([old], [dict(old, status="审核中")]))
    case = dict(case_no="示1号", court="示例法院", title="某案", filed_date="2026-06-01")
    check("An old case stays silent and a new one is announced", not said([case], kind="cases")
          and "分配了案号" in said([dict(case, filed_date="2027-03-10")], kind="cases"))
    lines = [f"示例市甲区人民法院的《{row['title']}》没有通过。" for row in (old, late, copied)] + ["邮箱有一封新回信。"]
    state = dict(pending_lines=list(lines))
    court_news.forget(state, dict(filings=[old, late, copied]), now)
    kept = state["pending_lines"]
    state["pending_lines"] = list(lines)
    court_news.forget(state, dict(filings=[old]), now)
    check("Queued old filings leave once and nothing else does", kept == lines[1:] and state["pending_lines"] == lines, kept)
    twin = dict(pending_lines=lines[:1])
    court_news.forget(twin, dict(filings=[old, dict(late, title=old["title"])]), now)
    check("A title with a recent filing keeps its line", twin["pending_lines"] == lines[:1])
    check("A cut reason never ends inside a title", feeds.lists.opinion("请补充材料，" + "并说明关联" * 9 + "，见《情况说明" + "甲" * 30)
          .count("《") == 0)


def spoken_news(check):
    """The model chooses the words. Facts, duties and the owner's own knowledge are checked by code."""
    import notice_voice as voice
    line = "示例市甲区人民法院的《某甲诉某乙公司合同纠纷》立案没有通过。法院说：缺少订单，请补充。"
    title = "《某甲诉某乙公司合同纠纷》"

    def told(text, source=line, detail="", quote="", notes="", **more):
        reply = dict(messages=[dict(n=1, text=text, known=quote)])
        return voice.say(source, details={source: detail}, notes=notes, ask=lambda *a, **k: reply, **more)
    good = f"示例市甲区人民法院的{title}立案没通过，还差订单。要我来写补充说明吗？"
    check("Grounded wording is used", told(good) == good)
    bad = dict(polarity=good.replace("没通过", "通过了"), court=good.replace("甲区", "乙区"), title=good.replace("某乙", "某丙"),
               date=good.replace("还差", "3月9日前还差"), count=good.replace("订单", "三份订单"),
               right=good.replace("还差订单", "可以上诉"), claim=good.replace("还差订单", "我已经写好说明"), long=good * 4, empty="")
    check("Invented or lost facts keep the plain line", all(told(text) == line for text in bad.values()),
          [key for key, text in bad.items() if told(text) != line])
    letter, answer = "收到邮件《关于来信的答复》。", "经查，已责令经营者在5个工作日内退费。示例市市场监督管理局"
    check("A letter is told by its content", told("示例市市场监督管理局回信了，已责令经营者退费。", letter, answer).startswith("示例市")
          and told("示例市市场监督管理局回信了，会在9个工作日内退费。", letter, answer) == letter)
    same = "某甲诉某乙公司合同纠纷：甲区法院立案没有通过，他知道了"
    plain = line.partition("法院说")[0]
    check("Known news stays silent only with proof", told("", plain, quote=same, notes="- " + same) == ""
          and told("", plain, quote=same) == plain and told("", line, quote=same, notes=same) == line
          and told("", plain, quote=same.replace("没有通过", "已经受理"), notes=same.replace("没有通过", "已经受理")) == plain)
    passed, before = f"示例市甲区人民法院的{title}已经立案。", "某甲诉某乙公司合同纠纷：立案还在审核中，他知道了"
    dated = f"示例市甲区人民法院的{title}开庭日期是2026-12-30。"
    check("An earlier status hides no new result, and a year stays", told("", passed, quote=before, notes=before) == passed
          and told(dated.replace("2026", "2027"), dated) == dated)
    broken = [voice.say(line, ask=reply) for reply in (lambda *a, **k: None, lambda *a, **k: 1 / 0, lambda *a, **k: dict(messages=[1]))]
    check("No model, no loss", broken == [line] * 3 and voice.say(line, timeout=3, ask=lambda *a, **k: 1 / 0) == line)
    check("A duty is never handed to the model", told("算了吧，不用管它了。", fixed=(line,)) == line)


def judged_news(check):
    """The model decides about news the fixed words pass over. Code keeps its facts and never loses an item."""
    import notice_voice as voice
    body = "示例市城管局：关于《河边步道照明》，路灯将于下周更换，施工期间步道封闭。"
    quiet_row = dict(tag="状态更新", summary=body)
    rows = [quiet_row, dict(quiet_row, summary="待受理"), dict(quiet_row, auto_handled=True),
            dict(tag="状态更新", summary="你的来信已退回，请补正。")]
    state = {}
    unsure = quiet.leave_to_model(state, petition=rows)
    check("Only undecided news goes to the model", unsure == [body] and quiet.leave_to_model(state, petition=rows) == [body], unsure)

    def judge(text, raw="", n=1, sources=(body,), **more):
        left = list(sources)
        return voice.say(raw, unsure=left, ask=lambda *a, **k: dict(messages=[dict(n=n, text=text, **more)])), left
    told = "示例市城管局说《河边步道照明》下周换路灯，施工时步道会封闭。"
    check("The model may tell it or stay silent", judge(told) == (told, []) and judge("") == ("", []))
    wrong = [told.replace("城管局", "公安局").replace("《河边步道照明》", "那边"), told.replace("下周", "3月9日"), "下周要换路灯，步道会封闭。",
             told.replace("施工时步道会封闭", "你可以起诉")]
    check("Picked news states no new facts and names its matter", all(judge(text) == ("", []) for text in wrong), [judge(t) for t in wrong])
    left = [body]
    check("Without an answer it waits", voice.say(None, unsure=left, ask=lambda *a, **k: 1 / 0) == "" and left == [body])
    full = "甲事有变。\n乙事有变。\n丙事有变。"
    check("Without room it waits", judge(told, full, 4) == (full, [body]))
    line = "示例市甲区人民法院的《某甲诉某乙公司合同纠纷》已分配承办人。"
    check("A line without legal weight may be skipped", judge("", line, sources=(), skip=True)[0] == "")
    serious = [line.replace("已分配承办人", text) for text in ("定于3月9日开庭", "立案没有通过", "判决已经作出", "立案审核通过了")]
    check("A line with legal weight is never skipped", all(judge("", text, sources=(), skip=True)[0] == text for text in serious))
    old_lines(check)
    ask = dict(idea="补充说明", outcome="question")
    natural = "上次快递没能送到，2027年3月9日提交过的那份要不要我重新寄？"
    check("The adviser's own morning words are kept", quiet.review(dict(ask, message=natural)) == natural
          and "补充说明" in quiet.review(dict(ask, message="状态码 40312345 要处理吗？")))


def old_lines(check):
    """What waited in the queue is told with its source, or not at all."""
    import notice_voice as voice
    empty = ["关于这件事，法院有新通知，请留意是否需要签收。", "关于这件事，请留意补交的要求。",
             "示例市甲区人民法院已经给这件案子分配了案号。"]
    named = "示例市城管局的《河边步道照明》，对方有了答复。"
    state = dict(pending_lines=[*empty, named])
    first = quiet.assemble([], [], None, state)
    unsure = quiet.leave_to_model(state)
    check("Old empty sentences are dropped, the rest is judged by the model",
          first is None and unsure == [named] and state["pending_lines"] == [], state)
    rows = [dict(subject=f"示例事项{k}", body=f"原文{k}") for k in "甲乙丙丁"]
    state = {}
    lines = list(quiet.collect("mail", rows, state))
    quiet.assemble([], lines, None, state)
    saved = state["pending_details"]
    state.pop("_details")
    later = quiet.assemble([], [], None, state)
    check("A line that had to wait keeps its source", list(saved) == lines[3:] and later == lines[3]
          and "原文丁" in state["_details"][later] and not quiet.leave_to_model(state) and not state["pending_lines"], state)
    source = "示例市甲区人民法院：您有一份材料需要补正，请查看。"
    line = "有一条新通知没写明是哪件事，里面提到补正，要看一下原文。"
    better, vague = "示例市甲区人民法院说有一份材料需要补正，要我起草吗？", "有一份材料要看一下，要我帮忙吗？"
    said = [voice.say(line, details={line: source}, ask=lambda *a, **k: dict(messages=[dict(n=1, text=text)])) for text in (better, vague)]
    check("An unnamed notice is named from its source, never made vaguer", said == [better, line], said)


def court_messages(check, root):
    """A ruling by text message says who sent it and, if the court list knows it, which case it is."""
    number = "（2026）示0101民初1234号"
    store = cs.CaseStateStore(root / "sms-cases")
    court = "示例市中心区人民法院"
    dw.sync_unclosed_court_cases_to_case_state(
        dict(cases=[dict(case_no=number, court=court, title="张三与某旅行网合同纠纷")]),
        store,
        today=dt.date(2026, 12, 22),
    )

    def said(text):
        rows, _ = dw.filter_legal_sms_messages([dict(content=text, received_at_ms=2000)], since_ms=1000)
        return [line for line in quiet.notices("sms", rows)]
    link = "，请点击 https://example.gov.cn/a?b=12345678 签收"
    with patch.object(cs, "CaseStateStore", lambda: store):
        known = said(f"【{court}】您的{number.replace('（', '(').replace('）', ')')}案件裁定书已送达{link}")
        other = said(f"【12368】您好，{court}向您送达裁定书{link}")
        plain = said(f"【{court}】您有新的诉讼通知{link}")
        prosecutor = said(f"【12309】示例市人民检察院的决定书已送达{link}")
        silent = said(f"【某平台】法院送达，编号 AB20261234567{link}")
    check("A ruling names the court and the parties", len(known) == 1 and court + "发来裁定书" in known[0]
          and "张三与某旅行网合同纠纷" in known[0] and "https" not in known[0], known)
    check("A ruling without a known case still names the court", len(other) == 1
          and other[0].startswith(court + "发来裁定书") and "是“" not in other[0], other)
    check("A plain court message names the court", len(plain) == 1 and plain[0].startswith(court + "发来短信"), plain)
    check("An unnamed delivery still says what to do", len(silent) == 1 and "把文书转给我" in silent[0] and "法院发来" not in silent[0], silent)
    check("A message of the prosecutor is not from a court", len(prosecutor) == 1
          and prosecutor[0].startswith("示例市人民检察院发来决定书"), prosecutor)
    cdpf_sms = "【示例区政务短信】(区政务办)您反映的信访事项不予受理，如有异议请向有关人民法院、人民检察院提出。"
    cdpf_rows, _ = dw.filter_legal_sms_messages([dict(content=cdpf_sms, received_at_ms=2000)], since_ms=1000)
    check("SMS tag uses actual sender signature instead of body mention of prosecutor",
          len(cdpf_rows) == 1 and cdpf_rows[0]["tag"] == "示例区政务短信", cdpf_rows)
    import sms_daily_advisor as daily
    orig_cand = dict(position=0, received_at="16:28", text=f"【示例区政务短信】(区政务办)您于2026年12月15日提出（编号：DEMO-WT-0001）要求区政务办向人民法院发函协助的信访事项不予受理。")
    triaged = daily._actionable([dict(
        idx=0, category="actionable_legal", matched_case="",
        summary="示例区政务办对编号DEMO-WT-0001信访事项答复不予受理",
        deadline_hint="",
        advice="区级部门答复不予受理后较难推动。建议聚焦法院与上级监督主线，不必继续消耗区级信访配额。",
    )], [orig_cand])
    digest = daily.format_daily_sms_digest(triaged["actionable"])
    check("Daily SMS digest preserves sender and substance instead of nameless forward request",
          "没写明是哪件事" not in digest and "把短信转给我" not in digest and "不予受理" in digest
          and "示例区政务短信发来短信" in digest and "要求区政务办向人民法院" not in digest,
          digest)


def login_checks(check):
    origin = "https://login.example.org"
    config = dict(credential_sites={"demo": {"origins": [origin]}}, account_names={}, sites={}, owner_phone_env=[])
    with patch.object(login_sites, "_config", return_value=config):
        site = login_sites.LoginSite("demo", origin, ((), (), ()), dict(DEMO_USER="sample", DEMO_PWD="sample"), None)
        check("Bound background origin only", site.trusted and not site.authorize("https://extra.example.org"))
        page = Mock(url="chrome-error://test")
        page.goto.side_effect = lambda url, **kwargs: setattr(page, "url", url)
        check("Recover original navigation once", site.check_page(page) == origin and page.goto.call_count == 1)
        login_sites.permissions.revoke("login.example.org")
        check("Revocation has priority", not site.authorize(origin))
    form = SimpleNamespace(site=site, steps=[], value=origin, method="password", feedback=Mock(), filled={"picture_code"})
    loop = login_loop.LoginLoop(form)
    attempts = []
    for _ in range(3):
        site.submitted_password()
        loop.password_feedback("wrong")
        attempts.append(site.password_attempted)
    check("Fresh code allowed only twice", attempts == [False, False, True] and not form.filled)
    site.budget.passwords = 1
    check("Mixed password error stops and ambiguous failure retries once",
          site.retry_password("ambiguous") and not site.retry_password("ambiguous")
          and not site.retry_password("account") and site.password_attempted)
    check("Arithmetic and picture language", all(login_feedback.outcome(a + b) == "wrong"
          for a in ("计算结果", "算式", "图形码", "校验码") for b in ("错误", "不正确", "有误", "失效", "过期", "请重新输入"))
          and login_feedback.outcome("账号密码或验证码错误") == "account")


def diagnostics(check):
    @trace.trace_login
    def login(channel, url):
        trace.login("fill", "password", "account", label="sample-hidden")
        trace.login("click", label="登录", refused="origin")
        return {"ok": False}
    for _ in range(21):
        login("demo", "https://login.example.org/hidden")
        with trace.scan(True):
            trace.note("petition", "list", "missing", 2, 8, "hidden")
    import advisor_ops
    for name, main, arg in (("login", advisor_ops.main, "login-trace"), ("watch", dw.main, "--diagnose")):
        output = io.StringIO()
        with patch.object(sys, "argv", ["script", arg]), redirect_stdout(output):
            main()
        data = output.getvalue()
        rows = json.loads(data)
        check("Private bounded diagnostic " + name, len(rows["traces"] if name == "login" else rows) == 20 and "hidden" not in data
              and trace.path(name).stat().st_mode & 0o777 == 0o600)
    check("Refused actions retain cause", trace.read("login")[-1]["actions"][-1]["refused"] == "origin")


def more_checks(check, root):
    import broker_policy
    import portal_takeover
    import sms_daily_advisor
    for tool, arg in (("deadline_watch", "--diagnose"), ("advisor_ops", "login-trace")):
        refused = False
        try:
            broker_policy.operation(tool, [arg])
        except broker_policy.Refused:
            refused = True
        check("Host diagnostics refused by broker " + tool, refused)
    row = dict(idea="核对材料", outcome="question", message=REPORT)
    check("No work reports in daily review or SMS", not quiet.review(row)
          and not sms_daily_advisor.format_daily_sms_digest([dict(summary=REPORT)]))
    check("Report cannot replace an action", dw.notice_voice.say(
        "请在今天举证。", ask=lambda *a, **k: dict(messages=[dict(n=1, text=REPORT)])) == "请在今天举证。")
    title = "公园收费"
    fake = dict(name="上诉", status="open", date="2026-12-29")
    check("Ambiguous owner actions retained", not matters.completed_dates([fake, dict(fake, date="2026-12-30")],
                                                                       title + "我已上诉了"))
    check("Do not close on mention of time period", not matters.completion("上诉", title + "上诉期已经过了"))
    msg = dict(source="bot", kind="remind", goal="建议复核截止", status="active")
    check("Silent reminder and outcome", not quiet.followup(msg, OLD[1]) and not quiet.followup(
        dict(msg, status="done", result="没有新消息"), REPORT))
    asked = dict(msg, source="owner", goal="每天查一下公园收费的进度")
    long = "公园收费有新进展。" * 12 + "回执号：AB20261234567，见 a@example.com"
    check("What the owner asked for is always said, without machine text",
          quiet.followup(asked, "到时间了：每天查一下公园收费的进度") == "到时间了：每天查一下公园收费的进度"
          and worker_message(long, asked).startswith("公园收费有新进展。" * 12)
          and not {"AB20261234567", "@"} & set(re.findall(r"AB\d+|@", worker_message(long, asked))))
    check("Asked-for checks are due like any other work", not quiet.internal(asked) and quiet.internal(msg))
    check("Closed and verified cases stay quiet", matters.resolved({"stage": "closed"})
          and matters.resolved({"events": [{"type": "official_reply"}]}))
    target = "https://login.example.org"
    page = Mock(url="about:blank")
    page.goto.side_effect = lambda url, **opts: None
    portal_takeover.load_requested(page, target)
    check("Blank reload retries target exactly once", page.goto.call_count == 2 and not page.reload.called)
    site = login_sites.LoginSite('sample', target, ((), (), ()), {}, None)
    site.navigation_retry = True
    site.authorize = lambda value: value == target
    page.go_back.side_effect = lambda **opts: setattr(page, "url", target)
    check("Persistent blank falls back on a checked page", site.check_page(page) == target and site.password_attempted)
    before = dict(id="a", status="new")
    with trace.scan(True), patch.object(trace, "left", return_value=3.01):
        try:
            closures.detail(None, before, {}, lambda *args: time.sleep(.05))
        except TimeoutError:
            pass
    check("Timed out individual details do not corrupt the list", before.get("detail_failures") == 1
          and before["status"] == "new")
    case = cs.CaseStateStore(root / "finished")
    case.create(case_id="once", title="河道办理")
    case.add_deadline("once", name="查进度", date=DAY.isoformat())
    groups = matters.groups(case, "")
    with patch.object(owner, "journal_path", return_value=root / "once-outcomes"), \
            patch.object(owner, "history", return_value=[(83, "河道办理办结了")]) as history, \
            patch.object(owner.matching, "_request", return_value=dict(index=0, kind="finished", quote="河道办理办结了")):
        owner.backfill(case, groups, time.monotonic() + 1)
        owner.backfill(case, groups, time.monotonic() + 1)
    check("Exhausted history not rescanned", history.call_count == 1 and case.get("once")["deadlines"][0]["status"] == "done")


def run(check, tmp):
    root = tmp / "quiet"
    root.mkdir()
    with patch.dict(os.environ, HOME=str(root), FOLLOWUPS_FILE=str(root / "tasks"), TELEGRAM_CHAT_ID="7",
                    AGY_BRAIN_ROOT=str(root / "brain"), BRIDGE_STATE_FILE=str(root / "bridge"),
                    AI_INBOX_TRIAGE="on", DEADLINE_WATCH_AI_POLISH="on", DEADLINE_NOTIFY_STATE_FILE=str(root / "state"),
                    PROACTIVE_CONTEXT_FILE=str(root / "context")):
        scan_checks(check, root)
        duties(check, root)
        shared_browser(check)
        schedule_checks(check, root)
        owner_checks(check, root)
        backfill_checks(check, root)
        gate_checks(check)
        lists(check)
        court_names(check)
        court_old_news(check)
        spoken_news(check)
        judged_news(check)
        court_messages(check, root)
        login_checks(check)
        diagnostics(check)
        more_checks(check, root)


def duties(check, root):
    ledger_text = """
| 1 | 民事 | 示例劳动争议 | 一审已判决 | 2026-12-29前向示例中院提交上诉状 |
| 2 | 行政 | 政府信息公开 | 待答复 | 2026-12-30 某局答复期限届满 |
| 3 | 民事 | 合同纠纷 | 已受理 | 举证期限 2026-12-28 |
| 4 | 行政复议 | 某市司法局法律援助不履职 | 准备中 | 行政复议申请期限 2026-12-28 截止 |
| 5 | 民事 | 合同纠纷二案 | 已受理 | 2026-12-28 09:30 第三法庭开庭 |
| 6 | 民事 | 房屋租赁纠纷 | 已立案 | 诉讼费缴纳截止 2026-12-28 |
| 7 | 电子邮件 | 某局 | 监督 | 回执：smtp（建议复核截止 2026-12-25） | 在办 |
某律协投诉某律所某律师执业违规 | 律协投诉受理跟进核查 期限 2026-12-25
2026-12-28 前补正材料寄送到某法院（截止）
"""
    store = cs.CaseStateStore(root / "duties")
    for i, (title, kind, date) in enumerate([("劳动争议二审","二审举证期限","28"), ("某局信息公开","建议复核截止","25"),
                                              ("法律援助复议","行政复议申请期限","27")]):
        store.create(case_id=f"case{i}", title=title)
        store.add_deadline(f"case{i}", name=kind, date="2026-12-" + date)
    rows = dw.merge_and_dedupe_deadlines(store.open_deadlines(DAY), dw.parse_ledger_deadlines(ledger_text, DAY))
    state = {}
    fresh = dw.filter_new_urgent_deadlines(rows, state)
    def message(items):
        return dw.build_notification(deadlines=items, bounces=[], replies=[], weekly=False)
    expected = ("法律援助复议今天（12 月 27 日）截止，记得递交行政复议申请。\n"
                "合同纠纷的证据明天（12 月 28 日）截止，要尽快交。\n"
                "某市司法局法律援助不履职明天（12 月 28 日）截止，记得递交行政复议申请。\n"
                "还有合同纠纷二案明天上午 9:30 在第三法庭开庭，房屋租赁纠纷明天要交诉讼费，某法院明天要补交材料，"
                "劳动争议二审明天要提交证据，示例劳动争议后天要提交上诉状。")
    raw, _ = quiet.finish(message(fresh), {}, [], DAY)
    check("Every imminent duty survives final gate and rejected rewrite", len(fresh) == 8 and raw == expected and
          dw.notice_voice.say(raw, quiet.duty_lines(fresh), ask=lambda *a, **k: 1 / 0) == expected and not dw.filter_new_urgent_deadlines(rows, state))
    check("Hearing time and room", message(fresh[3:4]) == "合同纠纷二案明天上午 9:30 在第三法庭开庭。")
    base = dict(date="2026-12-29", days_left=2, court="示例法院", title="在办")
    check("Hearing without time and organ limit", message([dict(base, name="开庭"), dict(base, name="提交", who="organ")])
          == "示例法院后天开庭，请按通知出庭。")
    check("Appeal and provisional", message([dict(base, name="上诉期限"), dict(base, name="上诉", provisional=True)])
          == "示例法院后天（12 月 29 日）截止，记得提交上诉状。\n按发出日估算，示例法院要提交上诉状。为免耽误，请先留意 2026-12-29，并告诉我实际送达日期。")
    later = [dict(base, name="补正", title=f"事项{i}", date="2026-12-30", days_left=3) for i in range(5)]
    check("Three for all other matters", message(later) == "\n".join(f"事项{i}12 月 30 日截止，记得补交材料。" for i in range(3)))
    dstore = cs.CaseStateStore(root / "digest-rank")
    dstore.create(case_id="ledger-active", title="真实在办核心案", stage="awaiting_reply")
    dstore.set_next_action("ledger-active", action="等待宣判并准备下一阶段")
    dstore.create(case_id="filing-mirror", title="空壳网上立案镜像", stage="review")
    dstore.create(case_id="filing-paused", title="已暂停网上立案", stage="review")
    dstore.add_event("filing-paused", event_type="note", summary="委托人明确表示本案暂时不处理，关闭跟进提醒", source="owner_chat")
    digest_md = dstore.render_digest_markdown(max_active=2, today=DAY)
    check("Digest hides owner-paused cases and ranks real active cases ahead of empty filing mirrors",
          "filing-paused" not in digest_md
          and digest_md.index("ledger-active") < digest_md.index("filing-mirror"),
          digest_md)


def shared_browser(check):
    from contextlib import nullcontext
    import threading
    manager, pw, adapter = Mock(), Mock(), Mock()
    adapter.sessions.profile_lock.return_value = nullcontext("profile")
    context = pw.chromium.launch_persistent_context.return_value
    page = Mock()
    context.pages = [page]
    clock, seen = [0], []
    identity = threading.get_ident()
    def read(rid):
        with closures.browser(adapter, lambda: nullcontext(pw), manager) as (_, current):
            assert current is page and threading.get_ident() == identity
            seen.append(int(rid))
            clock[0] += 1
            return dict(ok=True, notice_text="答复", record_id=rid)
    adapter.fetch_petition_detail.side_effect = read
    rows = [dict(record_id=str(i), status="已办结", closed_at=(DAY - dt.timedelta(days=80-i)).isoformat())
            for i in range(80)]
    alerts = []
    closures.pending_closures(rows, {}, alerts)
    with closures.scan_session(adapter), patch.object(trace,"left",side_effect=lambda:55-clock[0]):
        with closures.browser(adapter, lambda: nullcontext(pw), manager):
            clock[0] += 1
        closures.collect_details(adapter, dict(petitions=rows), alerts, {}, dw._enrich_blank_closure_alerts)
    print("Petition details with a one-second list and one second per detail:",len(seen),"in",clock[0],"seconds")
    check("One browser, one restore, newest first with pending tail", pw.chromium.launch_persistent_context.call_count == 1
          and adapter.sessions.restore_browser.call_count == context.close.call_count == 1
          and seen == list(range(79,32,-1)) and all(r.get("detail_pending") for r in rows[:33]))
