import isolated_home  # noqa: F401
import datetime as dt
import json
import os
from contextlib import contextmanager
from pathlib import Path
import sys
import tempfile
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import approval_store
import autonomy_policy as ap
import case_state
import channel_adapters
import law_check
import legal_deadlines as ld
import matter_autonomy as auto
import matter_conversation as chat
import matter_letters as letters
import matter_plan as plan
import matter_records as records
import owner_controls
import owner_intents
import petition_queue as pq
import watch_progress
from io_utils import atomic_write_json

NOW = dt.datetime(2026, 12, 1, 21, tzinfo=ld.TZ)
MAIL = "desk@sample.gov.cn"
POLICY = dict(ap.load_policy(ROOT / "config/autonomy.example.json"), enabled=True, trial_until="2027-12-31",
              max_per_day=8, actions=sorted(ap.ALL_ALLOWED_B_ACTIONS), verified_prior_recipients=[MAIL],
              check_womail_sent_items=False)
TOPICS = ["河堤照明", "公园坡道", "北街排水", "古桥护栏", "公交站台", "步道积水", "小区绿化", "村道修复",
          "车站标识", "广场噪声", "湖边护网", "路口盲道", "社区车棚", "学校围墙", "南街路灯", "广场座椅"]
TEXT = ("请核实河堤照明设施在晚间无法正常使用的情况，说明负责维护的单位、现场核查的处理结果以及后续修复安排，"
        "并将与此次维护有关的书面处理意见通过原申请渠道告知本人")


REQUESTS = [
    TEXT,
    "请核查公园东门通往儿童活动区的坡道在转弯位置被花箱挡住的情况，说明轮椅使用者能否正常通行以及管理单位准备如何恢复通道，并通过原渠道提供现场检查和处理情况的书面说明",
    "请核实北街排水沟堵塞的情况，提供最近一次清淤的书面记录",
    "请核查古桥南侧护栏出现松动的具体位置和影响范围，说明是否需要在修复前对通行区域采取保护措施，并将现场排查结果和后续维护的安排以书面形式告知本人",
    "请查明公交站台候车区雨棚漏水的原因以及维护职责的归属，说明对雨天候车安全的影响和现场检查的具体处理情况，并书面告知雨棚修复的安排和维护结果",
    "请核实沿湖步道雨后持续积水导致行人绕行的问题，说明排水口现场检查的结果以及是否需要增设排水设施，请将有关路段的维护安排和本次检查的处理意见通过平台书面告知本人",
    "请核查小区绿化修剪的作业范围，说明现场检查和处置情况",
    "请说明村道修复整改的范围和处理结果，并书面告知本人",
    "请核实车站出口指引标识与人行通道实际方向不一致的问题，查明相关标识属于哪家单位负责维护，并对标识内容是否需要更正以及更换安排作出明确的书面答复",
    "请就广场夜间噪声影响休息的情况核实管理时段并书面回复",
    "请核实湖边护网在亲水平台入口处出现缺口的情况，并就现场检查发现的安全风险、维护单位的处理意见和拟采取的防护措施，通过原申请渠道向本人提供书面说明",
    "请核查路口盲道被占用的情况并书面告知处理结果",
    "请说明社区车棚改造期间自行车临时停放区域的具体位置，核实临时停放区域是否占用消防通道，并书面告知有关车棚的现场管理安排和管理单位采取的处理措施",
    "请核实学校围墙靠近人行便道一侧出现裂缝的情况，说明是否已经安排安全检查以及需要采取哪些临时防护措施，将本次核实情况和后续维护的处理意见书面告知本人",
    "请核查南街路灯连续出现照明中断的原因，说明照明设施的维护责任单位、夜间巡查安排和故障维修的处理意见，并就该路段夜间行人通行安全问题书面回复本人",
    "请核实广场座椅靠背损坏和固定位置松动的情况，说明日常维护的责任单位以及对受损座椅拟采取的维修或更换措施，并将本次现场检查的结果和具体办理情况书面告知本人",
]


def source(index=0, **fields):
    title = TOPICS[index] if index < len(TOPICS) else f"示例片区{index}排水"
    row = dict(target_organ="示例市设施管理局", summary=title, request=REQUESTS[index] if index < len(REQUESTS) else "请核查" + title + "并答复",
               query_code=f"ROOT-{index:04}", record_id=f"PORTAL-{index:04}", status="办理中",
               submitted_at="2026-09-04", accepted_at="2026-09-10", official_email=MAIL)
    return dict(row, **fields)


def assess(row, *others, now=NOW):
    group, = records.clustered([records.portal_row(row), *others])
    return plan.choose(plan.assess(group, now.date()))


def article(self, citation, *, lookup=False):
    if citation.article not in ("20", "23", "27", "33", "34", "35", "40", "46"):
        return dict(result="wrong", citation=citation.label)
    return dict(result="ok", reason="已核对", text="本条为离线测试条文，仅用于验证核对流程。", citation=citation.label)


def compose(data, n=0):
    def get(k):
        return data[k][n % len(data[k])]
    record = "。".join(data["可选记录"][:2])
    return (f"{get('收件机关')}：\n{get('提交经过')}，原请求为“{get('原请求')}”。"
            + (record + "。" if record else "")
            + f"{get('期限')}。{get('现状')}。依据{get('依据')}的规定，为便于核对原申请的办理情况，"
              f"请贵单位{get('唯一请求')}。{get('答复方式')}。")


def writer(prompt, *args, **kwargs):
    data = json.loads(prompt.split("\n", 1)[1])
    if kwargs.get("diag_tag") == "matter_answer":
        return dict(kind=plan.compare(data["原请求"], data["答复"]))
    n = len(data["原请求"][0]) % 3
    body = compose(data, n)
    if n == 1:
        body = body.replace("本人于", "我曾在").replace("依据", "根据").replace("原请求为", "当时的请求是")
    if n == 2:
        body = body.replace("本人于", "作为申请人，本人于").replace("依据", "依照").replace("原请求为", "原申请的具体内容是")
    return dict(body=body)


@contextmanager
def sandbox(root, petitions, model=writer):
    root.mkdir(parents=True, exist_ok=True)
    store = approval_store.ApprovalStore(root / "approvals")
    cursor = root / "cursor"
    atomic_write_json(cursor, dict(petitions=petitions))
    env = dict(APPROVAL_STORE_DIR=str(store.store_dir), PETITION_QUEUE_FILE=str(root / "queue"),
               PETITION_WATCH_CURSOR_FILE=str(cursor), LEGAL_LEDGER_PATH=str(root / "ledger"),
               FOLLOWUPS_FILE=str(root / "followups"), LEGAL_CASES_DIR=str(root / "cases"))
    with patch.dict(os.environ, env), patch.object(case_state, "DEFAULT_BASE", root / "cases/state"), \
            patch.object(law_check.Checker, "check", article), \
            patch.object(letters.ai_service_client, "call_unified_json", side_effect=model) as calls, \
            patch("adapters.womail.append_receipt_to_ledger"), patch("adapters.petition.append_receipt_to_ledger"):
        yield Trial(store, cursor, calls)


class Trial:
    def __init__(self, store, cursor, calls):
        self.store, self.cursor, self.calls = store, cursor, calls
        self.sent, self.notes = [], []

    def factory(self, channel):
        if channel == "womail":
            adapter = channel_adapters.WoMailAdapter(approval_store=self.store)
            commit = adapter.commit
            adapter.commit = lambda aid: commit(aid, send_fn=lambda **kw: dict(mode="simulated"))
            return adapter
        adapter = channel_adapters.PetitionAdapter(approval_store=self.store, region="guangdong")
        adapter.fetch_petitions = Mock(return_value=dict(ok=True, list_verified=True, petitions=[]))
        adapter._commit_live_petition_submission = Mock(return_value=dict(confirmed=True, receipt_no="TEST-123"))
        return adapter

    def tick(self, instant, policy=POLICY):
        with patch("time.time", return_value=instant.timestamp()):
            result = pq.dispatch_evening_quota(now=instant, store=self.store, policy=policy,
                adapter_factory=self.factory, notify_fn=lambda m: self.notes.append(m) or True)
        if result.get("dispatched"):
            rec = self.store.get(result["approval_id"])
            assert rec["status"] == "SUBMITTED" and rec["approved_by"] == "autonomy:B"
            self.sent.append((instant.date().isoformat(), rec["channel"], rec["payload"]))
        return result

    def start(self):
        assert self.tick(NOW - dt.timedelta(days=1)).get("reason") == "baseline"


def period_checks(check):
    for rule in ("petition_decide", "info_disclosure", "organ_performance"):
        row = source(deadline_rule=rule)
        period = ld.deadline_for(rule, row["accepted_at"])
        last = dt.datetime.fromisoformat(period["due"]).replace(hour=23, tzinfo=ld.TZ)
        check("No early action " + rule, assess(row, now=last)["reason"] == "within_period"
              and assess(row, now=last + dt.timedelta(days=1))["means"] == "progress")
    unknown = source(accepted_at="", submitted_at="2026-09-04")
    latest = dt.date(2026, 9, 4) + dt.timedelta(days=75)
    check("Unknown acceptance waits for the latest possible end", assess(unknown, now=dt.datetime.combine(
        latest, dt.time(21), ld.TZ))["reason"] == "within_period" and assess(unknown)["means"] == "progress")
    info = assess(unknown)
    data = letters.material(info, "测试条文")
    check("An estimated end is not stated as a due date", not data["期限"] and "届满" not in compose(dict(data, 期限=[""])))
    for days, sends in ((40, True), (170, True), (200, False)):
        due = dt.datetime.fromisoformat(assess(source())["period"]["due"]).replace(hour=21, tzinfo=ld.TZ)
        check(f"Still worth asking {days} days after the end", bool(assess(source(), now=due + dt.timedelta(days=days))["score"]) == sends)
    for action in ("等我核对", "提交补充说明", "缴纳诉讼费"):
        check("Open owner step " + action, assess(source(next_actions=[dict(action=action, status="open",
              owner="owner")]))["reason"] == "owner_step")
    for word in ("行政复议", "上诉状", "信访复查"):
        check("Owner only " + word, assess(source(request=word + TEXT))["reason"] == "owner_only")
    check("Advisor research is not an owner step", assess(source(next_actions=[
        dict(action="查验申请原文", status="open", owner="advisor")]))["means"] == "progress")
    check("Date normalized at China midnight", records.day("2026-09-01T17:00:00Z") == "2026-09-02")


def outcomes(check):
    for answer in ("已转交有关单位，请耐心等待。", "已按程序处理。", "已收悉，请另行反映。"):
        check("Evasive " + answer, assess(source(notice_text=answer))["reason"] == "evasive")
    for answer in ("重复信访，不再受理。", "同一事项已处理。", "对相同诉求不予受理。"):
        info = assess(source(notice_text=answer, disclosure_email=MAIL))
        check("No petition after refusal " + answer, info["means"] == "disclosure" and info["channel"] == "womail")
    for answer in ("河堤照明已修复。", "河堤照明设施已完成整改。", "河堤照明维护记录已公开。"):
        check("Useful " + answer, assess(source(notice_text=answer))["reason"] == "answered")
    for answer in ("办理时间延期", "延长办理期限", "正在征求第三方意见"):
        check("Wait for extension " + answer, assess(source(notice_text=answer))["reason"] == "extension")
    for answer, kind, expected in (
            ("您的事项已转工伤科，待其作出决定后支付费用。", "evasive", "evasive"),
            ("您目前轮候序号为312号，预计明年二季度配租。", "useful", "answered"),
            ("相关意见已经告知，今后同类来信将不另行回复。", "repeat", "repeat")):
        row = source(notice_text=answer)
        group, = records.clustered([records.portal_row(row)])
        group["verdicts"] = {plan.answer_key(row["request"], answer): kind}
        check("The model's reading decides " + answer, plan.choose(plan.assess(group, NOW.date()))["outcome"] == plan.outcome(
            plan.assess(group, NOW.date())) and plan.assess(group, NOW.date())["reason"] == expected)


def readings(root, check):
    answer = "我局已依法处理，感谢您的监督。"
    for verdict, sends in ((dict(kind="useful"), False), (dict(kind="evasive"), True), (None, False), (dict(kind="?"), False)):
        def model(prompt, *args, verdict=verdict, **kwargs):
            return verdict if kwargs.get("diag_tag") == "matter_answer" else writer(prompt, *args, **kwargs)
        with sandbox(root / f"read-{sends}-{verdict}", [source(notice_text=answer)], model) as run:
            run.start()
            check(f"Nothing is read or sent on the first day {verdict}", not run.calls.called)
            run.tick(NOW)
            check(f"Read before sending {verdict}", bool(run.sent) == sends)
    with patch.object(law_check.Checker, "check", article):
        for request in ("请查处沿街的违法建筑并书面告知处理结果", "对方威胁邻居，请核实并书面答复", "请核实培训机构材料造假的情况并书面答复"):
            info = assess(source(request=request, notice_text=answer))
            data = letters.material(info, "测试条文")
            text = compose(data)
            check("The request keeps its own words " + request, not letters.validate(text, info, data, law_check.Checker()))
            check("The letter does not accuse " + request, bool(letters.validate(text + "贵单位违法失职。", info, data, law_check.Checker())))


def drafts(check):
    with patch.object(law_check.Checker, "check", article):
        for n in range(3):
            info = assess(source((0, 1, 3)[n]))
            data = letters.material(info, "测试条文")
            text = compose(data, n)
            def error(body):
                return letters.validate(body, info, data, law_check.Checker())
            check(f"Grounded letter {n}", not error(text), error(text))
            for addition in ["对方承诺明天返还款项", "曾到场检查", "接到电话催促撤回", "未出示执法证件", "编号为FAKE-987", "外地市公安局"]:
                check(f"Reject unsupported clause {n}", bool(error(text + addition)))
            check(f"Reject wrong date {n}", bool(error(text.replace("2026", "2025"))))
            check(f"Reject other valid article {n}", bool(error(text.replace("34条", "33条"))))
            check(f"The reason names the unsupported words {n}", "曾到场检查" in error(text + "曾到场检查"))
            check(f"A request without asking is refused {n}", "唯一请求" in error(text.replace("请贵单位", "")))
            check(f"Reject threats {n}", bool(error(text + "否则将曝光")))
            check(f"Reject size {n}", bool(error(text[:120])) and bool(error(text * 5)))
            info["bodies"] = [info["request"]]
            check(f"Quoting a short original request is allowed {n}", not error(text))
            info["bodies"] = [text.replace("本人", "我").replace("书面", "正式")]
            check(f"Reject close paraphrase {n}", "相似" in error(text))
        bad = dict(body=text + "工作组承诺赔偿")
        with patch.object(letters.ai_service_client, "call_unified_json", side_effect=[bad, writer(letters.prompt(data, ""))]) as model:
            body, reason = letters.draft(dict(info, bodies=[]))
            check("One rewrite with the reason", body and not reason and model.call_count == 2
                  and "上次未通过" in model.call_args.args[0])


def refusals(root, check):
    for mode, model, count in (("offline", lambda *a, **k: None, 1), ("invalid", lambda *a, **k: dict(body="无依据"), 3)):
        with sandbox(root / mode, [source()], model) as run:
            run.start()
            for offset in range(3):
                run.tick(NOW + dt.timedelta(days=offset))
            check("Defer through Sunday " + mode, not run.sent and run.calls.call_count == count)
    with sandbox(root / "early", [source(accepted_at="2026-11-15")]) as run:
        pq.enqueue_petition(region="guangdong", target_organ=source()["target_organ"], summary="空白办结程序违规督办：ROOT-0000",
                            payload=dict(blank_case_ref="ROOT-0000", body="旧文"))
        run.start()
        run.tick(NOW)
        row, = pq.list_queue()
        check("Drop ineligible queue silently", row["status"] == "DROPPED" and row["note"] == "within_period"
              and not run.notes and not run.sent and not run.calls.called)
        questions(run, check)


def questions(run, check):
    for text in ("最近自动办了什么", "这周自动提交了哪些材料？", "你最近自动做了啥"):
        reply = []
        command = owner_intents.recognize(text)
        check("Direct report " + text, command == "/auto-report" and owner_controls.dispatch(
            command, send=None, plain=reply.append, card=None, cases=None, pending=None, store=run.store)
            and len(reply) == 1 and "自动提交" in reply[0])
    for text in ("为什么没催河堤", "怎么还没催办河堤？", "河堤为何没催"):
        command = owner_intents.recognize(text)
        check("Direct reason " + text, command == "/auto-report 河堤" and "办理期" in chat.answer("河堤", run.store))
    for text in ("暂停自动提交", "不要自动发送", "先停止自动外发"):
        check("Pause " + text, owner_intents.recognize(text) == "/auto off")
    check("No model for questions", not run.calls.called)


def history(root, check):
    with sandbox(root / "history", [source(i) for i in range(300)]) as run:
        queue = [dict(queue_id=f"old-{i}", status="DISPATCHED", dispatched_at=NOW.timestamp() - 12 * 86400,
                      target_organ=source(i)["target_organ"], receipt_no=f"CHILD-{i:04}",
                      summary=f"空白办结程序违规督办：ROOT-{i:04}", payload={}) for i in range(300)]
        atomic_write_json(pq.resolve_queue_path(), queue)
        run.start()
        state = chat.read(run.store)
        check("Silent grouped history", len(state["history"]) == len(state["plans"]) == 300 and not run.notes)
        run.tick(NOW)
        history = [x for x in chat.read(run.store)["log"] if x["result"] == "sent"]
        check("No historical replay", len(history) == 300 and not run.sent and not run.calls.called)


def loop(root, check):
    original = source(official_email="", petition_office="示例市信访局", city="示例市", district="示例区",
                      category_path=["党务政务", "政务服务"])
    with sandbox(root / "loop", [original]) as run:
        run.start()
        result = run.tick(NOW)
        child = source(1, query_code="TEST-123", closure="blank", verified_blank=True, closed_at="2026-12-02",
                       accepted_at="2026-12-01", submitted_at="2026-12-01")
        atomic_write_json(run.cursor, dict(petitions=[original, child]))
        for days in (1, 29, 31, 60, 95):
            run.tick(NOW + dt.timedelta(days=days))
        check("No recursive petition", len(run.sent) == 1 and run.sent[0][1] == "petition", str(result.get("reason")))


def history_step(n, when, means, **kwargs):
    row = dict(status="SUBMITTED", approval_id=f"fake-{n}", approved_by="autonomy:B", committed_at=when,
               channel="womail", receipt=dict(receipt_no=f"AUTO-{n}"),
               payload=dict(case_ref="ROOT-0000", matter_means=means, subject="上次的申请", target_organ="示例市设施管理局"))
    return records.filing(dict(row, **kwargs))


def ladder(check):
    root = source(superior_organ="示例省设施管理厅", supervision_email=MAIL, disclosure_email=MAIL)
    progress = history_step(1, "2026-09-18", "progress")
    supervise = history_step(2, "2026-11-23", "supervision")
    request = history_step(3, "2027-02-01", "disclosure")
    check("After progress, supervision only", assess(root, progress)["means"] == "supervision")
    check("No repeat while supervisor has time", assess(root, progress, supervise)["reason"] == "cooldown"
          and assess(root, progress, supervise, now=NOW + dt.timedelta(days=40))["reason"] == "within_period")
    check("Proceed to handling records only after wait", assess(root, progress, supervise,
          now=NOW.replace(year=2027, month=2))["means"] == "disclosure")
    later = NOW.replace(year=2027, month=4)
    end = assess(root, progress, supervise, request, now=later)
    check("Exhausted automatic ladder ends at owner", end["reason"] == "owner_only" and not end["score"])
    child = records.portal_row(source(1, query_code="AUTO-1", closure="blank", verified_blank=True))
    check("No automatic escalation on a child's blank", assess(root, progress, child)["reason"] == "child")
    for n in (1, 2, 3):
        root = source(official_email="", higher_organ=source()["target_organ"], city="示例市",
                      district="示例区", category_path=["示例"], summary=TOPICS[n])
        check(f"No duplicate organ {n}", not assess(root)["score"])


def decisions(root, check):
    for rule, expected in (("petition_review", "review"), ("admin_reconsideration", "reconsider"),
                           ("admin_litigation", "action")):
        row = source(review_organ="示例省设施管理厅", review_email=MAIL,
                     deadlines=[dict(rule=rule, status="open", who="owner", due="2027-03-12")])
        with sandbox(root / expected, [row]) as r:
            r.start()
            r.tick(NOW)
            r.tick(NOW + dt.timedelta(days=1))
            state = chat.read(r.store)
            key, = state["proposals"]
            check("One offer, no send " + rule, len(r.notes) == 1 and "最晚2027年3月12日" in r.notes[0]
                  and state["proposals"][key]["means"] == expected and not r.sent and not r.store.list_records())
            if expected == "review":
                with patch.object(chat, "ld", Mock(TZ=ld.TZ)), patch.object(chat, "dt") as clock:
                    clock.datetime.now.return_value = NOW
                    response = chat.answer("draft", r.store, key=key)
                check("Opt-in creates only pending owner card", len(r.store.list_records(status="PENDING")) == 1
                      and "提交" in response and not r.sent)


def response(root, check):
    with sandbox(root / "responses", [source()]) as r:
        r.start()
        r.tick(NOW)
        subject = r.sent[0][2]["subject"]
        notify_state = {}
        for text, expected in [("已转办，请耐心等待", False), ("河堤照明已修复。", True)]:
            mail = dict(subject="回复：" + subject, reply_text=text, category="official_reply", date="2026-12-02",
                        **{"from": MAIL})
            auto.observe([], [mail], NOW.date() + dt.timedelta(days=1), store=r.store)
            shown = watch_progress.display_alerts([mail], notify_state, "womail")
            check("Automatic result compared " + text, bool(shown) == expected and "matter_reply" in mail)
            if shown:
                check("One sentence once", shown[0]["review_message"].count("。") == 1 and "已修复" in shown[0]["review_message"]
                      and not watch_progress.display_alerts([mail], notify_state, "womail"))
        state = chat.read(r.store)
        check("Linked private replies", len(state["answers"]) == 2 and "原请求" in chat.answer("", r.store))
        mail = {k: v for k, v in mail.items() if k != "matter_reply"} | dict(reply_text="河堤护栏已修复。", date="2026-12-03")
        with patch.object(auto.letters, "judge", return_value=False):
            auto.observe([], [mail], NOW.date() + dt.timedelta(days=2), store=r.store)
        check("An answer that the model could not read still reaches the owner",
              "matter_reply" not in mail and watch_progress.display_alerts([mail], notify_state, "womail"))


def recheck(root, check):
    with sandbox(root / "nothing", []) as r:
        r.start()
        check("Evenings without any matter end quietly", r.tick(NOW).get("ok") and not r.sent)
    with sandbox(root / "change", [source()]) as r:
        r.start()
        def changed(*args, **kwargs):
            atomic_write_json(r.cursor, dict(petitions=[source(next_actions=[dict(action="补正", status="open", owner="owner")])]))
            return writer(*args, **kwargs)
        r.calls.side_effect = changed
        check("Late owner step after drafting", r.tick(NOW).get("reason") == "stale" and not r.sent)
    with sandbox(root / "before", [source()]) as r:
        r.start()
        r.tick(NOW.replace(hour=20, minute=29))
        r.tick(NOW, dict(POLICY, enabled=False))
        r.tick(NOW, dict(POLICY, max_per_day=0))
        r.tick(NOW, dict(POLICY, actions=["admin_supervision_email"]))
        r.tick(NOW, dict(POLICY, verified_prior_recipients=[]))
        r.tick(NOW, dict(POLICY, trial_until="2026-11-30"))
        check("Time, pause, quota, prior recipient and trial", not r.sent and not r.calls.called)


def month(root):
    rows = [source(i, accepted_at=(dt.date(2026, 10, 1) + dt.timedelta(days=i*2)).isoformat()) for i in range(40)]
    for i in (2, 6, 11):
        rows[i]["next_actions"] = [dict(action="补交现场材料", owner="owner", status="open")]
    rows[3].update(notice_text="已转办，请耐心等待。")
    rows[4].update(notice_text="同一事项已办理，不再受理。", disclosure_email=MAIL)
    rows[5].update(closure="blank", verified_blank=True, closed_at="2026-11-21")
    rows[7].update(notice_text="村道修复已完成整改。")
    rows[8].update(official_email="", petition_office="示例市信访局", city="示例市", district="示例区",
                   category_path=["党务政务", "政务服务"])
    rows[9].update(notice_text="已告知延长办理期限。")
    with sandbox(root / "month", rows) as run:
        run.start()
        for d in range(31):
            now = NOW + dt.timedelta(days=d)
            run.tick(now)
            run.tick(now + dt.timedelta(minutes=15))
        return run.sent


def early_closures(check):
    blank = source(status="已办结", closure="blank", verified_blank=True, closed_at="2026-11-21", accepted_at="2026-11-01")
    info = assess(blank)
    data = letters.material(info, "测试条文")
    check("Early blank closure is chased before the statutory end", info["reason"] == "blank" and info["means"] == "progress"
          and info["early_closure"] and NOW.date().isoformat() < info["period"]["due"] and not data["期限"])
    waiting = source(notice_text="已转交有关单位，请耐心等待。", accepted_at="2026-11-01")
    check("Open matter with a transfer note still waits", assess(waiting)["reason"] == "within_period")
    pseudo = source(status="已办结", closure="pseudo_closure", accepted_at="2026-11-01", closed_at="2026-11-20",
                    notice_text="本机关予以受理，并将在60日内作出书面答复，特此告知。")
    info = assess(pseudo)
    check("Pseudo closure counts as evasive and starts counter play", info["outcome"] == "evasive"
          and info["early_closure"] and "程序性" in letters.observations(info)[0])
    old = dict(rows=[dict(closure="blank", verified_blank=True, closed_at="2026-11-02", status="已办结")],
               answers=[dict(date="2026-11-02", kind="blank", text=""), dict(date="2026-12-03", kind="evasive", text="已转办")],
               used=[dict(submitted_at="2026-11-02")], closed_early=True)
    newer = dict(old, answers=old["answers"][:1], used=[dict(submitted_at="2026-11-05")])
    late = dict(old, rows=[dict(closure="pseudo_closure", closed_at="2026-12-30", status="已办结")],
                answers=[dict(date="2026-12-30", kind="evasive", text="已转办")], used=[dict(submitted_at="2026-12-01")])
    check("A fresh closure stays actionable after the original due date", plan.closed_early(late) and plan.fresh_closure(late))
    check("An old closure does not hurry a newer open reply or follow-up",
          not plan.closed_early(old) and plan.closed_early(newer) and not plan.fresh_closure(newer))
    for row, rule in (
            (dict(channel="womail", subject="政府信息公开申请（查询示例许可）"), "info_disclosure"),
            (dict(channel="womail", subject="关于示例门店违法行为的履职监督申请"), "organ_performance"),
            (dict(channel="12315", subject="示例商品投诉"), "organ_performance"),
            (dict(channel="womail", subject="示例咨询"), None),
            (dict(channel="womail", subject="示例信息公开申请", organ="示例市中级人民法院"), None),
            (dict(channel="court_online", subject="信息公开申请"), None)):
        period = plan.initial_period(dict(row, submitted_at="2026-12-01"))
        check(f"Default period {row['channel']} {row['subject']}", (period or {}).get("rule") == rule)


def run(tmp, check):
    period_checks(check)
    early_closures(check)
    ladder(check)
    decisions(tmp, check)
    response(tmp, check)
    recheck(tmp, check)
    outcomes(check)
    readings(tmp, check)
    drafts(check)
    refusals(tmp, check)
    history(tmp, check)
    loop(tmp, check)
    sent = month(tmp)
    check("Month over forty matters", len(set(day for day, _, _ in sent)) == len(sent) == 11
          and len({p["matter_subject"] for _, _, p in sent}) == len(sent)
          and all(200 <= len(p.get("body") or p.get("body_text")) <= 600 for _, _, p in sent), str(len(sent)))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as root:
        for day, channel, p in month(Path(root)):
            print(day, channel, p["matter_means"], p["matter_subject"], p["target_organ"])
            print(p.get("body") or p.get("body_text"))
