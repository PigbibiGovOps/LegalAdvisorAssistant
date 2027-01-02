import isolated_home  # noqa: F401
import copy
import json
import os
from contextlib import nullcontext
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import court_feeds as feeds
import deadline_watch as watch
import petition_window
import private_trace as trace
import watch_polling as polling
from adapters.consumer12315 import Consumer12315Adapter

ROOT = "https://zxfw.court.gov.cn/yzw/"
SERVICE = "sdfw/list"
CASES = "yzw-zxfw-ajfw/api/v1/ajlist"
FILINGS = "yzw-zxfw-lafw/api/v3/layy"
AUTH = dict(ok=False, status="AUTH_REQUIRED")


def response(route, body):
    return SimpleNamespace(url=ROOT + route, status=200, json=lambda: body)


def control(click=None):
    loc = MagicMock()
    loc.first = loc
    loc.count.return_value = int(click is not None)
    loc.is_visible.return_value = click is not None
    loc.is_enabled.return_value = True
    loc.all.return_value = []
    if click:
        loc.click.side_effect = lambda **kw: click()
    return loc


class Court:
    def __init__(self, methods=()):
        self.methods = methods
        self.actions = []
        self.page = MagicMock(url="synthetic")
        self.page.context.pages = [self.page]
        self.page.locator.side_effect = self.locate
        self.page.get_by_text.side_effect = self.text
        self.page.evaluate.side_effect = self.evaluate
        self.view = dict(tables=[], text="")
        self.feed = feeds.CourtFeeds()

    def text(self, pattern, **options):
        loc = control()
        loc.get_by_text.return_value.first.count.return_value = 0
        if pattern is feeds._MORE and "more" in self.methods:
            return control(lambda: self.turn("more"))
        loc.or_.return_value.filter.return_value.first.count.return_value = 0
        return loc

    def locate(self, selector):
        loc = control()
        loc.get_by_text.return_value.first.count.return_value = 0
        if selector == feeds._NEXT and "next" in self.methods:
            return control(lambda: self.turn("next"))
        if "pagin" in selector and "number" in self.methods:
            loc.get_by_text.side_effect = lambda text, **kw: control(lambda: self.turn("number", int(text)))
        if selector == "select:visible" and "size" in self.methods:
            select = MagicMock()
            select.locator.return_value.all_text_contents.return_value = ["10条/页", "50条/页", "20条/页"]
            select.select_option.side_effect = lambda index, **kw: self.turn("size", index)
            loc.all.return_value = [select]
        return loc

    def evaluate(self, script):
        if "scrollHeight" in script:
            if "scroll" in self.methods:
                self.turn("scroll")
                return True
            return False
        return self.view

    def send(self, endpoint, rows, total):
        self.feed.observe(response(endpoint, dict(data=dict(list=rows, total=total))))

    def turn(self, method, number=2):
        self.actions.append((method, number))
        if method != self.methods[-1]:
            return
        self.send(CASES, [dict(cah=str(i)) for i in range(20)], 20)

    def read(self, signed_in):
        if not signed_in:
            self.feed.menus.add("filings")
            def visit():
                self.feed.observe(response("api/layy", dict(code=401)))
            self.feed.open_menu(self.page, control(visit), "我的立案", "filings")
            return dict(AUTH, **self.feed.coverage())
        self.feed = feeds.CourtFeeds()
        self.send(SERVICE, [], 1)
        self.send(FILINGS, [dict(id=str(n)) for n in range(10)], 10)
        self.send(CASES, [dict(cah=str(n)) for n in range(10)], 20)
        self.feed.paginate(self.page, "我的案件")
        return dict(ok=True, **self.feed.coverage())


def poll(channel, read, login, state, dry=False, adapter=None):
    return polling._poll_channel(channel, adapter or SimpleNamespace(), read, login, credentials=True,
                                 prior_poll=True, state=state, dry_run=dry)[0]


def expired():
    feed = petition_window.PetitionList()
    feed.check_coverage(100)
    return AUTH


def replay(root):
    court = Court(("next", "never"))
    signed = []
    def login():
        signed.append(True)
        return dict(status="AUTH_OK")

    def late():
        time.sleep(.08)
        (root / "late").touch()
        return trace.unreadable("12315")

    with patch.object(trace, "private_dir", return_value=root), patch.dict(trace.BUDGET, {"12315": .03}):
        with trace.scan():
            poll("court_online", lambda: court.read(signed), login, {})
            for channel in ("womail", "sms", "leads"):
                trace.bounded(channel, lambda: dict(ok=True), None)
            poll("petition", expired, lambda: dict(AUTH, reason="timeout"), {})
            trace.bounded("12315", late, None)
            time.sleep(.10)
        return trace.read("watch")[-1]["phases"]


def history(check, root):
    rows = replay(root)
    keys = [(r["phase"], r["reason"], r.get("pages"), r.get("rows")) for r in rows]
    check("Scan replay: court authentication and coverage are independent",
          ("filings", "partial", 0, 0) in keys and ("login", "ok", 0, 0) in keys
          and ("cases", "stalled", 0, 0) in keys and ("cases", "partial", 1, 10) in keys
          and ("deliveries", "partial", 1, 0) in keys and ("filings", "ok", 1, 10) in keys
          and ("poll", "partial", 0, 0) in keys and any(r.get("segments") == ["api", "layy", "yzw"] for r in rows))
    check("Scan replay: independent reads, expired petition and no post-timeout callback",
          [(r["channel"], r["reason"]) for r in rows if r["phase"] == "poll"] ==
          [("court_online", "partial"), ("womail", "ok"), ("sms", "ok"), ("leads", "ok"),
           ("petition", "auth"), ("12315", "timeout")]
          and ("list", "partial", 0, 0) in keys and ("login", "timeout", 0, 0) in keys
          and not (root / "late").exists())


def service(check):
    row = dict(documentName="合成文书", caseNo="demo", sendTime="earlier", serviceTime="later",
               signStatus="待签收", deliveryId="sample")
    for body in ([row], {"records": [row]}, {"data": {"odd": [row]}},
                 {"result": {"page": {"custom": [row], "totalCount": 1}}}):
        f = feeds.CourtFeeds()
        f.observe(response(SERVICE, body))
        items = f.rows["deliveries"]
        check("Delivery semantics survive wrapper and field changes",
              f.complete_list("deliveries") and len(items) == 1 and items[0]["wsmc"] == "合成文书"
              and items[0]["ah"] == "demo" and items[0]["sdsj"] == "later"
              and items[0]["fssj"] == "earlier" and not feeds.downloadable(items[0]))
    for data in ({"list": [dict(unrecognized="private")]}, {"total": 1}, {"list": [], "total": 1},
                 {"list": [], "total": "unknown"}, {"items": None}, {"list": [], "hasMore": True}):
        portal = Court()
        f = portal.feed
        f.observe(response(SERVICE, {"data": data}))
        check("Unproven delivery emptiness never clears the streak", not f.complete_list("deliveries"))
        portal.view = dict(text="共 1 条", tables=[[["案号", "文书名称", "签收状态"], ["demo", "样本", "待签收"]]])
        f.read_pages(portal.page, "文书送达")
        check("Visible delivery recovered, explicit continuation still needs another page",
              len(f.rows["deliveries"]) == 1 and f.complete_list("deliveries") != bool(data.get("hasMore")))
    portal = Court()
    portal.feed.observe(response(SERVICE, {"data": {"total": 1}}))
    portal.view["text"] = "案号：demo\n文书名称：样本\n签收状态：未签收"
    portal.feed.read_pages(portal.page, "文书送达")
    check("Visible labelled delivery without table", portal.feed.complete_list("deliveries"))
    for body in ({"data": []}, {"data": {"records": [], "total": "0"}}, {"rows": [], "total": 0}):
        f = feeds.CourtFeeds()
        f.observe(response(SERVICE, body))
        check("Explicit empty delivery list is complete", f.complete_list("deliveries"))


def pagination(check):
    for methods in (("next",), ("number",), ("more",), ("scroll",), ("size",),
                    ("next", "number"), ("next", "scroll"), ("next", "more")):
        court = Court(methods)
        court.read(True)
        check("Court page two by " + "/".join(methods), court.feed.complete_list("cases")
              and len(court.feed.rows["cases"]) == 20 and len(court.actions) == len(methods)
              and court.actions[-1][1] == (1 if methods[-1] == "size" else 2))
    court = Court(("next",))
    court.turn = lambda method, number=2, turn=court.turn: turn(method, number) if court.actions else court.actions.append(method)
    court.read(True)
    check("A control that was not ready gets a second look", court.feed.complete_list("cases"))
    court = Court(("next", "number", "never"))
    court.read(True)
    check("Two different stalled actions preserve incomplete first ten",
          not court.feed.complete_list("cases") and court.actions == [("next", 2), ("number", 2)] * 2)


def renewal(check, root):
    state = {}
    with patch.object(trace, "private_dir", return_value=root), patch.object(trace, "LOGIN_BUDGET", .03):
        with trace.scan():
            snap = poll("petition", expired, lambda: time.sleep(.10), state)
        check("Interrupted renewal has priority but does not increment refusals",
              snap.get("renewal") == "timeout" and state.get("renew_first") == "petition"
              and not state.get("reauth_backoff"))
        path = root / "gap-state"
        watch.save_notify_state(path, state)
        state = watch.load_notify_state(path)
        order = []
        def reject():
            order.append("login")
            return AUTH
        with patch.object(trace, "_save"):
            failed = poll("petition", lambda: order.append("read") or AUTH, reject, state)
            blocked = poll("petition", expired, reject, state)
        check("Resume login first, distinguish refusal from backoff",
              order == ["login"] and failed["renewal"] == "refused" and blocked["renewal"] == "backoff"
              and state["reauth_backoff"]["petition"]["consecutive_failures"] == 1)
    with patch.object(trace, "LOGIN_BUDGET", .5), patch.dict(trace.BUDGET, petition=.08), trace.scan():
        sequence = iter([AUTH, dict(ok=True)])
        def read():
            time.sleep(.02)
            return dict(next(sequence), left=trace.left())
        retry = poll("petition", read, lambda: time.sleep(.09) or dict(status="AUTH_OK"), {})
        check("Login can exceed the full reading budget and the retry has its own clock",
              retry["ok"] and retry["left"] > .02)


def preview(check, root):
    import session_manager
    mgr = session_manager.SessionManager(root / "session")
    mgr.state_path("petition").write_text("{}")
    state = dict(reauth_backoff={"petition": dict(consecutive_failures=1)}, auth_expired={"petition": {}})
    path = root / "protected"
    watch.save_notify_state(path, state)
    original, before = copy.deepcopy(state), path.read_bytes()
    from auth_challenge import AuthChallengeStore
    adapter = SimpleNamespace(sessions=mgr, challenges=AuthChallengeStore(root / "challenges"))
    adapter.challenges.active_file.write_text("protected")
    def read():
        adapter.challenges.clear()
        adapter.sessions.write_metadata("petition", status="AUTH_OK")
        adapter.sessions.state_path("petition").write_text("changed")
        return AUTH
    with patch.dict(os.environ, DEADLINE_NOTIFY_STATE_FILE=str(path)), patch.object(trace, "private_dir", return_value=root):
        with trace.scan(dry=True):
            poll("petition", read, lambda: (root / "login").touch(), state, True, adapter)
        entry = trace.read("watch")[-1]
    check("Preview preserves session exports, notification state and backoff, traces no login",
          state == original and before == path.read_bytes() and mgr.state_path("petition").read_text() == "{}"
          and adapter.challenges.active_file.read_text() == "protected"
          and not mgr.metadata_path("petition").exists() and not (root / "login").exists() and entry["dry"]
          and any(r.get("attempted") is False for r in entry["phases"]))


def run(check, root):
    root = root / "synthetic-scan"
    root.mkdir()
    history(check, root)
    service(check)
    pagination(check)
    renewal(check, root)
    preview(check, root)
    consumer(check, root)
    unknown_lists(check, root)
    page_reader(check, root)
    news(check)
    waiting(check)
    open_first(check)
    delayed(check, root)
    cli(check, root)
    carry(check, root)
    site_down_checks(check, root)


def _consumer(root, body, page_text, slow=False, signed=False):
    import session_manager
    mgr = session_manager.SessionManager(root / "consumer")
    adapter = Consumer12315Adapter(session_mgr=mgr)
    ctx = MagicMock()
    ctx.cookies.return_value = []
    page = ctx.pages[0]
    page.url = "https://example.test/list"
    page.inner_text.return_value = page_text
    button = control(lambda: emit())
    page.locator.side_effect = lambda selector: control() if "password" in selector else button
    def emit(*args, **kwargs):
        if slow:
            time.sleep(.15)
            (root / "late-page").touch()
        resp = SimpleNamespace(status=200, json=lambda: body, url="https://www.12315.cn/cuser/portal/listCase")
        page.on.call_args.args[1](resp)
    page.goto.side_effect = emit
    ctx.close.side_effect = lambda: (root / "closed").touch()
    pw = MagicMock()
    pw.chromium.launch_persistent_context.return_value = ctx
    api = SimpleNamespace(sync_playwright=lambda: nullcontext(pw))
    with patch.dict(sys.modules, {"playwright.sync_api": api}), patch.object(session_manager, "resolve_chromium_bin"), \
         patch.object(adapter, "_is_logged_in_page", return_value=signed or not page_text):
        return trace.bounded("12315", adapter.fetch_cases, None)


def waiting(check):
    from petition_window import PetitionList
    feed = PetitionList.__new__(PetitionList)
    feed.pages, feed.failed, feed.reserve = 1, False, 3
    ticks = []
    def tick(_):
        ticks.append(1)
        feed.pages += len(ticks) == 100
    page = SimpleNamespace(wait_for_timeout=tick)
    check("A petition page that needs ten seconds is still read", feed.wait(page, 1) and len(ticks) == 100)
    check("A mailbox refresh without a verdict is no failure",
          trace._outcome({"next_poll": 5}) == "ok" and trace._outcome({"ok": False}) == "failed")


def consumer(check, root):
    cases = [
        ({"unrecognized": "secret"}, "", "missing_key"),
        ({"rows": [{"ID": "secret"}]}, "", "invalid_row"),
        ({"code": 401}, "", "signed_out"),
        ({}, "请先登录", "signed_out"),
        ({}, "系统维护中", "maintenance"),
        ({"message": "系统维护中"}, "", "maintenance"),
    ]
    with patch.object(trace, "private_dir", return_value=root):
        for body, page, reason in cases:
            with trace.scan():
                snap = _consumer(root, body, page)
            phases = trace.read("watch")[-1]["phases"]
            check("Consumer list reason " + reason,
                  snap and snap.get("reason") == reason and (snap["status"] == "AUTH_REQUIRED") == (reason == "signed_out")
                  and phases[-2]["reason"] == reason and "secret" not in str(phases))
        with trace.scan():
            ok = _consumer(root, {"rows": []}, "")
        check("Two verified consumer tabs succeed", ok and ok["ok"])
        slow = root / "slow"
        with trace.scan(), patch.dict(trace.BUDGET, {"12315": .05}):
            answer = _consumer(slow, {}, "", True)
        time.sleep(.18)
        check("Timed-out adapter closes the browser and cannot save a session or late diagnostic",
              answer is None and (slow / "closed").exists() and not (slow / "late-page").exists()
              and not list((slow / "consumer").rglob("*.json"))
              and [r["reason"] for r in trace.read("watch")[-1]["phases"]] == ["timeout"])


def unknown_lists(check, root):
    with patch.object(trace, "private_dir", return_value=root):
        case = dict(ID="A1", statusName="办理中", entName="secret")
        listed = [
            ("Cases under another name one level deeper are read", {"data": {"page": {"caseItems": [case]}}}, True),
            ("An empty list does not hide the filled one", {"data": [], "result": {"rows": [case]}}, True),
            ("A zero total is an account without cases", {"data": {"total": 0, "rows": None}}, False),
        ]
        for name, body, filled in listed:
            with trace.scan():
                snap = _consumer(root, body, "")
            check(name, snap and snap["ok"] and bool(snap["cases"]) == filled)
        with trace.scan():
            snap = _consumer(root, {"data": {"total": 3, "tabs": [{"13800138000": "secret", "label": "secret"}]}}, "")
        shapes = [p["shape"] for p in trace.read("watch")[-1]["phases"] if "shape" in p]
        check("An unknown answer leaves its field names and no value",
              snap["reason"] == "missing_key" and "data.tabs[].label:str" in shapes[0]
              and "secret" not in str(shapes) and "138" not in str(shapes))


def page_reader(check, root):
    """The visible page replaces an unknown data format, but never with a value the page does not show."""
    import page_lists
    shown = ("我的投诉 登记编号 被投诉企业 状态 提交时间 AB20261201 示例甲公司 已受理 2026-12-01 "
             "AB20261120 示例乙公司 终止调解 2026-11-20 共 2 条")
    rows = [dict(case_no="AB20261201", enterprise="示例甲公司", status="已受理", created_at="2026-12-01"),
            dict(case_no="AB20261120", enterprise="示例乙公司", status="终止调解", created_at="2026-11-20")]
    def answer(rows, **more):
        return "好的：" + json.dumps(dict(rows=rows, **more), ensure_ascii=False)
    good = page_lists.checked(answer(rows, total=2), shown)
    check("A visible list is read completely", good["rows"] == rows and not good["partial"])
    check("More cases than the page shows is a part", page_lists.checked(answer(rows, total=12), shown)["partial"])
    swapped = [dict(rows[0], status="终止调解"), dict(rows[1], status="已受理")]
    invented = [dict(rows[0], status="已办结"), rows[1]]
    bad = [answer(swapped), answer(invented), answer([dict(rows[0], case_no="AB999999")]), answer(None), answer([], empty=""),
           answer([], empty="暂无记录"), answer([rows[0], rows[0]]), "看不到", answer(["x"])]
    check("Swapped, invented, doubled or missing values are refused", all(page_lists.checked(a, shown) is None for a in bad))
    check("An empty account needs the page's own words",
          page_lists.checked(answer([], empty="暂无记录"), "我的投诉 暂无记录") == dict(rows=[], partial=False))
    unknown = {"payload": "x"}
    with patch.object(trace, "private_dir", return_value=root), patch.object(page_lists, "ask", return_value=answer(rows, total=9)):
        with trace.scan():
            snap = _consumer(root, unknown, shown, signed=True)
    check("An unknown format is read from the page", snap["ok"] and snap["partial"] and len(snap["cases"]) == 2
          and snap["cases"][0]["kind"] == "complaint")


def news(check):
    import consumer_lists
    today = consumer_lists.dt.date.today()
    day = lambda n: (today - consumer_lists.dt.timedelta(days=n)).isoformat()
    row = lambda no, name, status, age: dict(case_no=no, enterprise=name, status=status, created_at=day(age), kind="complaint")
    tell = Consumer12315Adapter.summarize_12315_updates
    old, fresh = row("1", "甲", "终止调解", 200), row("2", "乙", "不予受理", 5)
    check("The first complete read does not dig out old cases", [a["case_no"] for a in tell(dict(cases=[old, fresh]), None)] == ["2"]
          and not tell(dict(cases=[old]), dict(cases=[])))
    before = dict(cases=[row("id-1", "甲", "已受理", 90), row("id-2", "乙", "已受理", 60)])
    part = dict(cases=[row("AB1", "甲", "已办结", 90)], partial=True)
    check("Another numbering still finds the known case, a partial list keeps the rest",
          [a["case_no"] for a in tell(part, before)] == ["AB1"] and [c["enterprise"] for c in part["cases"]] == ["甲", "乙"])
    check("Dates in words count too", consumer_lists.stale(dict(created_at="2026年1月2日 10:00"), consumer_lists.dt.date(2026, 12, 1))
          and not consumer_lists.stale(dict(created_at="昨天")))
    check("The same state in another numbering is no news", not tell(dict(cases=[row("AB1", "甲", "已受理", 90)]), before))
    import portal_lists
    captured, seen, shapes = [], set(), []
    scalar_resp = SimpleNamespace(url="https://www.12315.cn/cuser/portal/listCaseCount", status=200, json=lambda: 1)
    list_resp = SimpleNamespace(
        url="https://www.12315.cn/cuser/portal/listCase", status=200,
        json=lambda: dict(maxCount=1, pageSet=[dict(ID="16530000000001", MDSENAME="示例商铺", CLZT="4", TSRQ="2026-12-20")]),
    )
    with patch.object(trace, "shape", side_effect=lambda *a, **k: shapes.append(a)):
        portal_lists.receive(scalar_resp, "report", Consumer12315Adapter._read_list, captured, seen, "12315.cn", "listcase")
        portal_lists.receive(list_resp, "report", Consumer12315Adapter._read_list, captured, seen, "12315.cn", "listcase")
    check("12315 scalar count endpoint does not log false missing_key",
          "missing_key" not in seen and not shapes and seen == {"report"} and len(captured) == 1,
          (seen, shapes, captured))


def open_first(check):
    import court_lists
    from adapters.court_online import is_court_case_closed
    check("Open status must not match a closed substring",
          not is_court_case_closed("未结案") and is_court_case_closed("已结案"))
    court = Court()
    court.send(CASES, [dict(cah="closed")], 1)
    tabs = []
    def display(key):
        tabs.append(key)
        court.send(CASES, [dict(cah=key)], 1)
    controls = [control(lambda: display("open")), control(lambda: display("closed"))]
    with patch.object(court_lists, "case_tabs", return_value=controls), patch.object(court_lists, "selected", return_value=False), \
         patch.object(trace, "left", side_effect=lambda: 10 if not tabs else 3):
        court.feed.read_pages(court.page, "我的案件")
    check("Limited time goes to open cases first", tabs == ["open"] and court.feed.rows["cases"][0]["cah"] == "open"
          and not court.feed.complete_list("cases"))


def delayed(check, root):
    state, path = {}, root / "delayed"
    def poll(failed):
        return polling.part_notice(state, "court_online", "synthetic/deliveries", failed, "", False)
    with patch.object(polling.time, "time", return_value=100) as clock:
        poll(True)
        clock.return_value += 86400
        poll(True)
        full = "今天要开庭。\n今天要举证。\n今天要上诉。"
        first = watch.quiet.finish(full, state, [], None)
        watch.save_notify_state(path, state)
        state = watch.load_notify_state(path)
        line, button = watch.quiet.finish(None, state, [], None)
        state = watch.load_notify_state(path)
        retry = watch.quiet.finish(None, state, [], None)[0]
        watch.save_notify_state(path, state)
        state = watch.load_notify_state(path)
        clock.return_value += 400000
        poll(True)
        repeated = watch.quiet.finish(None, state, [], None)
        poll(False)
        poll(True)
        clock.return_value += 86400
        poll(True)
        again = watch.quiet.finish(None, state, [], None)[0]
    check("Gap waits for room, replays after failed send, resets only on recovery",
          first == (full, None) and line == retry == again and "送达" in line and not button
          and repeated == (None, None) and watch.quiet.valid(line))


def cli(check, root):
    from contextlib import ExitStack, redirect_stdout
    from io import StringIO
    import gh_auth_cli
    state = root / "cli-state"
    args = ["deadline_watch", "--dry-run", "--force", "--no-ai-polish", "--case-state-dir", str(root / "cases"),
            "--ledger", str(root / "absent"), "--check-womail", "--check-sms", "--check-court", "--check-petition",
            "--check-12315", "--check-leads"]
    with ExitStack() as stack:
        enter = stack.enter_context
        enter(redirect_stdout(StringIO()))
        enter(patch.object(sys, "argv", args))
        enter(patch.dict(os.environ, DEADLINE_NOTIFY_STATE_FILE=str(state)))
        enter(patch.object(watch, "maybe_delegate"))
        enter(patch.object(watch, "run_daily_autonomous_planner"))
        enter(patch.object(watch, "default_petition_cursor_path", return_value=root / "petition-history"))
        enter(patch.object(watch, "_court_cursor", return_value=root / "court-history"))
        enter(patch.object(watch.sr, "is_sms_relay_configured", return_value=True))
        enter(patch.object(watch.sms_backlog, "fetch", return_value=[]))
        enter(patch.object(gh_auth_cli, "load_local_leads", return_value=([], "")))
        enter(patch.object(trace, "private_dir", return_value=root))
        enter(patch.object(watch.channel_login, "can_renew", return_value=True))
        enter(patch.object(watch.ca.CourtOnlineAdapter, "fetch_cases", return_value=AUTH))
        enter(patch.object(watch.ca.WoMailAdapter, "check_inbox_updates", return_value=dict(ok=True)))
        enter(patch.object(watch.ca.PetitionAdapter, "fetch_petitions", return_value=AUTH))
        enter(patch.object(Consumer12315Adapter, "fetch_cases", return_value=dict(ok=True, cases=[])))
        for resume in (None, "petition"):
            watch.save_notify_state(state, dict(renew_first=resume, reauth_backoff={"petition": {"cooldown_until": 1}}))
            before = state.read_bytes()
            code = watch.main()
            phases = trace.read("watch")[-1]["phases"]
            order = [r["channel"] for r in phases if r["phase"] == "poll"]
            attempts = [r["attempted"] for r in phases if r["phase"] == "login"]
            check("Six-source preview, court first unless a renewal is pending",
                  code == 0 and state.read_bytes() == before and order[0] == (resume or "court_online")
                  and sorted(order) == sorted(trace.BUDGET) and attempts == [False] * 4)


def carry(check, root):
    path = root / "carry"
    watch.save_notify_state(path, {})
    state = watch.load_notify_state(path)
    state.update(renew_first="petition", reauth_backoff={"court_online": {"consecutive_failures": 1}})
    state["poll_failures"]["petition"] = {"alerted": True}
    watch.save_matching_attempts(path, state, False)
    pending = watch.load_notify_state(path)
    check("Failed delivery retains renewal scheduling without acknowledging the warning",
          pending["renew_first"] == "petition" and pending["reauth_backoff"] == state["reauth_backoff"]
          and not pending["poll_failures"])


def site_down_checks(check, root):
    """Error/maintenance pages never downgrade sessions to AUTH_REQUIRED or trigger login buttons."""
    import channel_login
    import session_manager
    from adapters.court_online import CourtOnlineAdapter
    from adapters.gd_ysqgk import GdYsqgkAdapter
    from adapters.petition import PetitionAdapter

    def _error_browser(title, body, status=200):
        ctx = MagicMock()
        ctx.cookies.return_value = []
        page = MagicMock()
        page.url = "https://ysqgk.gd.gov.cn/"
        page.title.return_value = title
        page.inner_text.return_value = body
        empty_loc = control()
        page.locator.return_value = empty_loc
        page.goto.return_value = SimpleNamespace(status=status, ok=(200 <= status < 400))
        ctx.pages = [page]
        pw = MagicMock()
        pw.chromium.launch_persistent_context.return_value = ctx
        return SimpleNamespace(sync_playwright=lambda: nullcontext(pw))

    mgr = session_manager.SessionManager(root / "site-down-sess")
    mgr.write_metadata("gd_ysqgk", status="AUTH_OK", auth_method="persistent_profile", note="ok")
    ysq = GdYsqgkAdapter(session_mgr=mgr)
    err_api = _error_browser("出错了", "错误原因：找不到此页面", status=200)
    with patch.dict(sys.modules, {"playwright.sync_api": err_api}), \
            patch.object(session_manager, "resolve_chromium_bin", return_value="/usr/bin/chromium"):
        chk = ysq.check_session()
        fetched = ysq.fetch_applications(limit=10)
    saved_meta = mgr.read_metadata("gd_ysqgk")
    check("gd_ysqgk error page returns SITE_DOWN and preserves existing AUTH_OK metadata",
          chk.get("status") == "SITE_DOWN" and chk.get("reason") == "site_down"
          and fetched.get("ok") is False and fetched.get("status") == "SITE_DOWN"
          and fetched.get("reason") == "site_down" and saved_meta.get("status") == "AUTH_OK",
          (chk, fetched, saved_meta))

    # Sibling adapters (petition & court_online) also return SITE_DOWN without clobbering AUTH_OK.
    mgr.write_metadata("petition_guangdong", status="AUTH_OK", auth_method="persistent_profile", note="ok")
    mgr.write_metadata("court_online", status="AUTH_OK", auth_method="persistent_profile", note="ok")
    pet = PetitionAdapter(region="guangdong", session_mgr=mgr)
    crt = CourtOnlineAdapter(session_mgr=mgr)
    gw_api = _error_browser("502 Bad Gateway", "502 Bad Gateway", status=502)
    with patch.dict(sys.modules, {"playwright.sync_api": gw_api}), \
            patch.object(session_manager, "resolve_chromium_bin", return_value="/usr/bin/chromium"):
        pet_chk = pet.check_session()
        crt_chk = crt.check_session()
    check("Sibling petition and court_online check_session return SITE_DOWN on 502 without clobbering metadata",
          pet_chk.get("status") == "SITE_DOWN" and crt_chk.get("status") == "SITE_DOWN"
          and mgr.read_metadata("petition_guangdong").get("status") == "AUTH_OK"
          and mgr.read_metadata("court_online").get("status") == "AUTH_OK",
          (pet_chk, crt_chk))

    # Official maintenance notices with zero input fields are recognized as SITE_DOWN, not AUTH_REQUIRED.
    maint_api = _error_browser(
        "维护公告",
        "系统正在维护升级，预计恢复时间：2027年1月3日 18:00 前，期间暂停访问，敬请谅解。",
        status=200,
    )
    with patch.dict(sys.modules, {"playwright.sync_api": maint_api}), \
            patch.object(session_manager, "resolve_chromium_bin", return_value="/usr/bin/chromium"):
        maint_chk = pet.check_session()
    check("Official maintenance notice ('系统正在维护升级') returns SITE_DOWN and keeps AUTH_OK",
          maint_chk.get("status") == "SITE_DOWN" and maint_chk.get("reason") == "site_down"
          and mgr.read_metadata("petition_guangdong").get("status") == "AUTH_OK",
          maint_chk)

    # gd_ysqgk defaults to live unit query URL (/200001/query) and supports per-organ unit_id/env overrides.
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("GD_YSQGK_PORTAL_URL", None)
        u_default = ysq._resolve_portal_url()
        u_unit = ysq._resolve_portal_url({"unit_id": "200019"})
        u_apply = ysq._resolve_portal_url({"unit_id": "200019", "portal_mode": "apply"})
    with patch.dict(os.environ, {"GD_YSQGK_PORTAL_URL": "https://ysqgk.gd.gov.cn/200002/query"}):
        u_env = ysq._resolve_portal_url()
        u_login = ysq.login_url
        with patch("portal_login.smart_login_url", return_value={"ok": True, "status": "AUTH_OK"}) as smart_u:
            channel_login.login(ysq, allow_human_fallback=False, fresh=True)
        u_adaptive = smart_u.call_args[0][1] if smart_u.called else ""
    check("gd_ysqgk resolves live unit query URLs instead of bare error root",
          u_default == "https://ysqgk.gd.gov.cn/200001/query"
          and u_unit == "https://ysqgk.gd.gov.cn/200019/query"
          and u_apply == "https://ysqgk.gd.gov.cn/200019/index"
          and u_env == "https://ysqgk.gd.gov.cn/200002/query"
          and u_login == "https://ysqgk.gd.gov.cn/200002/query"
          and u_adaptive == "https://ysqgk.gd.gov.cn/200002/query",
          (u_default, u_unit, u_apply, u_env, u_login, u_adaptive))

    # PetitionAdapter._quick_login detects maintenance pages immediately as site_down, and Shenzhen scrolls dialog controls.
    from quick_login import Incomplete
    maint_page = MagicMock()
    maint_page.url = "https://ts.gdwsxf.gd.gov.cn/web/index"
    maint_page.title.return_value = "维护公告"
    maint_page.inner_text.return_value = "系统正在维护升级，预计恢复时间：2027年1月3日 18:00 前。"
    maint_page.locator.return_value = control()
    maint_page.goto.return_value = SimpleNamespace(status=200, ok=True)
    fake_run = SimpleNamespace(page=maint_page, check=lambda: None)
    got_quick_reason = ""
    try:
        pet._quick_login(fake_run)
    except Incomplete as exc:
        got_quick_reason = str(exc.args[0]) if exc.args else ""
    sz_pet = PetitionAdapter(region="shenzhen", session_mgr=mgr)
    scrolled = []
    sz_page = MagicMock()
    sz_page.url = "https://zhxf.sz.gov.cn/"
    sz_btn = MagicMock()
    sz_btn.count.return_value = 1
    sz_btn.first = sz_btn
    sz_btn.scroll_into_view_if_needed.side_effect = lambda **_: scrolled.append("login_btn")
    cb_loc = MagicMock()
    cb_loc.count.return_value = 1
    cb_loc.first = cb_loc
    cb_loc.scroll_into_view_if_needed.side_effect = lambda **_: scrolled.append("cb")
    go_loc = MagicMock()
    go_loc.count.return_value = 1
    go_loc.first = go_loc
    go_loc.scroll_into_view_if_needed.side_effect = lambda **_: scrolled.append("go")
    def _click_go():
        sz_page.url = "https://tyrz.gd.gov.cn/pscp/sso/static/"
    go_loc.click.side_effect = _click_go
    dlg_loc = MagicMock()
    dlg_loc.count.return_value = 1
    dlg_loc.last = dlg_loc
    def _dlg_locator(sel):
        if "," in sel and ("text=" in sel or ">>" in sel):
            raise RuntimeError(f"invalid mixed Playwright selector: {sel}")
        return cb_loc if "checkbox" in sel else go_loc
    dlg_loc.locator.side_effect = _dlg_locator
    sz_page.locator.side_effect = lambda sel: sz_btn if "登录/注册" in sel else dlg_loc
    sz_pet._prepare_login_page(sz_page)
    check("Petition _quick_login raises site_down on maintenance and Shenzhen dialog scrolls checkbox/go into view",
          got_quick_reason == "site_down" and scrolled == ["login_btn", "cb", "go"]
          and "tyrz.gd.gov.cn" in sz_page.url,
          (got_quick_reason, scrolled, sz_page.url))

    # channel_login.login short-circuits on SITE_DOWN without launching adaptive login.
    with patch.object(ysq, "check_session", return_value=dict(status="SITE_DOWN", reason="site_down")), \
            patch("portal_login.smart_login_url") as smart:
        res_login = channel_login.login(ysq, allow_human_fallback=False)
    check("channel_login.login stops on SITE_DOWN without launching adaptive login",
          res_login.get("status") == "SITE_DOWN" and res_login.get("reason") == "site_down" and not smart.called,
          res_login)

    # watch_polling clears stale auth_expired on direct SITE_DOWN and never emits a login button even after 48h+.
    reauth_calls = []
    state_direct = {"auth_expired": {"gd_ysqgk": {"first_seen": 10}}}
    with patch.object(polling.time, "time", return_value=100) as clk, \
            patch.object(trace, "private_dir", return_value=root):
        with trace.scan():
            snap_d, _ = polling._poll_channel(
                "gd_ysqgk", ysq,
                lambda: dict(ok=False, status="SITE_DOWN", reason="site_down", applications=[]),
                lambda: reauth_calls.append(1) or AUTH,
                credentials=True, prior_poll=True, state=state_direct, dry_run=False,
            )
            clk.return_value = 100 + 200000
            polling._poll_result("gd_ysqgk", snap_d["status"], state_direct, configured=True)
        lines_d = []
        kb_d = polling.due_gaps(state_direct, lines_d, 3)
        watch_phases = trace.read("watch")[-1]["phases"]
    check("Direct SITE_DOWN skips reauth, clears stale auth_expired, suppresses login button, traces site_down",
          not reauth_calls and snap_d.get("status") == "SITE_DOWN"
          and "gd_ysqgk" not in state_direct.get("auth_expired", {})
          and kb_d is None and all("登录已过期" not in ln for ln in lines_d)
          and any(p.get("channel") == "gd_ysqgk" and p.get("reason") == "site_down" for p in watch_phases),
          (reauth_calls, state_direct, lines_d, kb_d, watch_phases))

    # When read() returns AUTH_REQUIRED and reauth() hits site_down, watch_polling downgrades to SITE_DOWN + backoff.
    state_reauth = {"renew_first": "gd_ysqgk"}
    with patch.object(polling.time, "time", return_value=500) as clk, \
            patch.object(trace, "private_dir", return_value=root):
        with trace.scan():
            snap_r, _ = polling._poll_channel(
                "gd_ysqgk", ysq,
                lambda: dict(AUTH),
                lambda: dict(ok=False, status="AUTH_REQUIRED", reason="site_down"),
                credentials=True, prior_poll=True, state=state_reauth, dry_run=False,
            )
            clk.return_value = 500 + 200000
            polling._poll_result("gd_ysqgk", snap_r["status"], state_reauth, configured=True)
        lines_r = []
        kb_r = polling.due_gaps(state_reauth, lines_r, 3)
        trace.login_way("gd_ysqgk", "quick", "site_down")
        way_entries = trace.read("login-ways", 5)
    check("Reauth site_down converts status to SITE_DOWN, records backoff, suppresses login button & keeps trace",
          snap_r.get("status") == "SITE_DOWN" and snap_r.get("renewal") == "site_down"
          and "renew_first" not in state_reauth
          and state_reauth.get("reauth_backoff", {}).get("gd_ysqgk", {}).get("consecutive_failures") == 1
          and "gd_ysqgk" not in state_reauth.get("auth_expired", {})
          and kb_r is None and all("登录已过期" not in ln for ln in lines_r)
          and way_entries and way_entries[-1]["result"] == "site_down"
          and trace._outcome({"ok": False, "status": "SITE_DOWN", "reason": "site_down"}) == "site_down",
          (snap_r, state_reauth, lines_r, kb_r, way_entries))

    # gd_ysqgk SMS defaults, apply-mode organ unit mapping, and live api/wechat/businesses parsing.
    import sms_relay
    from adapters import gd_ysqgk
    ysq_sms = sms_relay.CHANNEL_SMS_DEFAULTS.get("gd_ysqgk") or {}
    with patch.dict(os.environ, {"GD_YSQGK_PORTAL_URL": "https://ysqgk.gd.gov.cn/200002/query"}):
        u_psb = ysq._resolve_portal_url({"target_organ": "广州市公安局", "portal_mode": "apply"})
        u_gov = ysq._resolve_portal_url({"target_organ": "广州市政务服务和数据管理局", "portal_mode": "apply"})
        u_other = ysq._resolve_portal_url({"target_organ": "示例市市场监督管理局", "portal_mode": "apply"})
        u_explicit = ysq._resolve_portal_url({
            "portal_url": "https://ysqgk.gd.gov.cn/200099/query",
            "target_organ": "示例市市场监督管理局",
            "portal_mode": "apply",
        })
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("GD_YSQGK_PORTAL_URL", None)
        u_fallback = ysq._resolve_portal_url({"target_organ": "示例市市场监督管理局", "portal_mode": "apply"})
    check("gd_ysqgk registers SMS relay defaults, maps known organs, and preserves custom unit IDs when converting /query to /index",
          ysq_sms.get("preset") == "guangdong-sso-auth" and "信息公开" in (ysq_sms.get("keywords") or ())
          and u_psb == "https://ysqgk.gd.gov.cn/200019/index"
          and u_gov == "https://ysqgk.gd.gov.cn/200043/index"
          and u_other == "https://ysqgk.gd.gov.cn/200002/index"
          and u_explicit == "https://ysqgk.gd.gov.cn/200099/index"
          and u_fallback == "https://ysqgk.gd.gov.cn/200001/index"
          and gd_ysqgk._to_apply_form_url(u_psb) == "https://ysqgk.gd.gov.cn/200019/apply?type=1"
          and gd_ysqgk._to_apply_form_url(u_gov) == "https://ysqgk.gd.gov.cn/200043/apply?type=1",
          (ysq_sms, u_psb, u_gov, u_other, u_explicit, u_fallback))

    # _collect_ysqgk_response handles total>0, total==0, errcode!=0, full_status, and unix applied_at.
    rec_ok, rows_ok, st_ok = set(), [], {"ok": False, "error": "", "count": 0}
    gd_ysqgk._collect_ysqgk_response(
        SimpleNamespace(
            status=200,
            url="https://ysqgk.gd.gov.cn/api/wechat/businesses/?phone=13800138000&captcha=123456",
            json=lambda: {
                "errcode": 0,
                "errmessage": "",
                "data": {
                    "total": 1,
                    "data": [{
                        "id": 9001,
                        "unit_id": 200019,
                        "unit_name": "示例市公安局",
                        "applied_at": 1767225600,
                        "full_status": "已答复",
                    }],
                },
            },
        ),
        received=rec_ok,
        raw_rows=rows_ok,
        api_state=st_ok,
    )
    rec_zero, rows_zero, st_zero = set(), [], {"ok": False, "error": "", "count": 0}
    gd_ysqgk._collect_ysqgk_response(
        SimpleNamespace(
            status=200,
            url="https://ysqgk.gd.gov.cn/api/wechat/businesses/?phone=13800138000&captcha=123456",
            json=lambda: {"errcode": 0, "errmessage": "", "data": {"total": 0, "data": []}},
        ),
        received=rec_zero,
        raw_rows=rows_zero,
        api_state=st_zero,
    )
    rec_err, rows_err, st_err = set(), [], {"ok": False, "error": "", "count": 0}
    gd_ysqgk._collect_ysqgk_response(
        SimpleNamespace(
            status=200,
            url="https://ysqgk.gd.gov.cn/api/wechat/businesses/?phone=13800138000&captcha=000000",
            json=lambda: {"errcode": 1, "errmessage": "短信验证码已过期"},
        ),
        received=rec_err,
        raw_rows=rows_err,
        api_state=st_err,
    )
    check("gd_ysqgk parses businesses JSON for non-empty, empty total==0, and non-zero errcode",
          st_ok["ok"] and gd_ysqgk._valid_list(rec_ok, rows_ok)
          and gd_ysqgk._format_ysqgk_date(1767225600) == "2026-01-01"
          and st_zero["ok"] and gd_ysqgk._valid_list(rec_zero, rows_zero) and rows_zero == []
          and (not st_err["ok"]) and "过期" in st_err["error"],
          (st_ok, rows_ok, st_zero, st_err))

    # _quick_login handles query.js total==0 modal by resetting login_feedback and storing query-args.
    q_listeners = {}
    q_evals = []
    q_page = MagicMock()
    q_page.url = "https://ysqgk.gd.gov.cn/200001/query"
    q_page.on.side_effect = lambda ev, fn: q_listeners.__setitem__(ev, fn)
    q_page.remove_listener.side_effect = lambda ev, fn: q_listeners.pop(ev, None)
    q_page.evaluate.side_effect = lambda script, arg=None: q_evals.append((script, arg))

    def _q_locator(sel):
        loc = MagicMock()
        loc.first = loc
        loc.last = loc
        if "#phone" in sel or "#vericode-frame" in sel or "input#captcha" in sel or "#submit" in sel:
            loc.count.return_value = 1
        else:
            loc.count.return_value = 0
        loc.get_attribute.return_value = "captcha"
        return loc

    q_page.locator.side_effect = _q_locator
    q_feedback = MagicMock()
    q_feedback.problem.return_value = "ambiguous"

    def _q_click(btn, action):
        cb = q_listeners.get("response")
        if cb and action == "confirm":
            cb(SimpleNamespace(
                status=200,
                url="https://ysqgk.gd.gov.cn/api/wechat/businesses/?phone=13800138000&captcha=654321",
                json=lambda: {"errcode": 0, "errmessage": "", "data": {"total": 0, "data": []}},
            ))

    q_run = SimpleNamespace(
        page=q_page,
        phone="13800138000",
        site=SimpleNamespace(env={}, remaining_sms=2),
        feedback=q_feedback,
        leased=True,
        lease=lambda _preset: nullcontext(0),
        receive=lambda _since: "654321",
        visit=lambda _url: False,
        fill=lambda *_a, **_kw: None,
        click=_q_click,
        inspect=lambda: (_ for _ in ()).throw(AssertionError("inspect must not fire on empty-result errcode=0")),
    )
    ysq_q = GdYsqgkAdapter(session_mgr=mgr)
    q_method = ysq_q._quick_login(q_run)
    q_logged_in = ysq_q._is_logged_in_page(q_page)
    check("gd_ysqgk _quick_login accepts total==0 errcode=0, resets error-modal feedback, and persists query-args",
          q_method == "sms" and q_logged_in and q_feedback.reset.called
          and any(isinstance(arg, dict) and arg.get("captcha") == "654321" for _, arg in q_evals),
          (q_method, q_logged_in, q_feedback.reset.call_count, q_evals))

    # Quick.lease falls back to keyword-scoped Hold when named preset is rejected by the relay.
    import quick_login
    ql_site = SimpleNamespace(channel="gd_ysqgk", env={"PUSHPLUS_RELAY_INBOX_URL": "https://relay.example.invalid/inbox", "PUSHPLUS_RELAY_INBOX_TOKEN": "tok"}, saved=("", "", "13800138000"))
    ql_run = quick_login.Quick(ysq_q, ql_site)
    hold_events = []

    class _FakeHold:
        def __init__(self, words, env=None):
            hold_events.append(("acquire", tuple(words)))
            self.lease = "hold-1"

        def end(self, read):
            hold_events.append(("release", read))

    with patch.object(sms_relay, "is_sms_relay_configured", return_value=True), \
         patch.object(sms_relay, "silent_sms_lease", side_effect=sms_relay.SmsRelayError("HTTP 400")), \
         patch.object(sms_relay, "Hold", _FakeHold):
        with ql_run.lease("unsupported-preset"):
            leased_during = ql_run.leased
    check("Quick.lease falls back to Hold(words) when named preset fails with SmsRelayError",
          leased_during and len(hold_events) == 2 and hold_events[0][0] == "acquire"
          and "信息公开" in hold_events[0][1] and hold_events[1] == ("release", True),
          (leased_during, hold_events))

    # _submit_native_ysqgk_apply_form submits with captcha+SMS+confirm and parses receipt; server errors return NEEDS_USER_INPUT.
    sample_jpg = root / "id_proof_sample.jpg"
    sample_jpg.write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9")

    def _run_native_submit(after_url: str, after_body: str, server_errs: list[str] | None = None):
        listeners = {}
        filled = {}
        uploaded = []
        clicked = []
        state = {"confirm_open": False, "submitted": False}

        class _Loc:
            def __init__(self, sel: str):
                self.sel = sel
                self.first = self

            def count(self):
                if "#alert-modal:visible" in self.sel:
                    return 1 if (state["submitted"] and server_errs) else 0
                if "#confirm-modal:visible" in self.sel:
                    return 1 if (state["confirm_open"] and not state["submitted"]) else 0
                if "#vericode-loading:visible" in self.sel:
                    return 0
                return 1

            def fill(self, val):
                filled[self.sel] = val

            def dispatch_event(self, _ev):
                pass

            def check(self, **_kw):
                pass

            def set_input_files(self, paths):
                uploaded.extend(paths)

            def screenshot(self, path):
                Path(path).write_bytes(b"\x89PNG\r\n\x1a\n")

            def inner_text(self, **_kw):
                return (server_errs or [""])[0]

            def click(self, **_kw):
                clicked.append(self.sel)
                if "#vericode-frame" in self.sel:
                    cb = listeners.get("response")
                    if cb:
                        cb(SimpleNamespace(
                            status=200,
                            url="https://ysqgk.gd.gov.cn/api/wechat/captcha",
                            json=lambda: {"errcode": 0, "errmessage": ""},
                        ))
                elif "#submit-btn" in self.sel:
                    state["confirm_open"] = True
                elif "#confirm-modal" in self.sel:
                    state["submitted"] = True
                    fake_page.url = after_url

        fake_page = MagicMock()
        fake_page.url = "https://ysqgk.gd.gov.cn/200019/apply?type=1"
        fake_page.locator.side_effect = lambda sel: _Loc(sel)
        fake_page.on.side_effect = lambda ev, fn: listeners.__setitem__(ev, fn)
        fake_page.remove_listener.side_effect = lambda ev, fn: listeners.pop(ev, None)
        fake_page.inner_text.side_effect = lambda _sel="body": after_body if state["submitted"] else "政府信息公开申请表"
        fake_page.evaluate.side_effect = lambda _script: list(server_errs or [])
        fake_page.expect_navigation.side_effect = lambda **_kw: nullcontext()
        fake_page.screenshot.side_effect = lambda path, **_kw: Path(path).write_bytes(b"\x89PNG\r\n\x1a\n")

        payload = {
            "target_organ": "广州市公安局",
            "summary": "申请公开承办12345工单留痕归档工作规范",
            "field_values": {
                "name": "张三",
                "idcard": "44010119900101001X",
                "postcode": "510000",
                "address": "广东省广州市越秀区示例路1号",
                "phone": "13800138000",
                "email": "sample@example.com",
                "information_name": "广州市公安局承办12345工单留痕归档工作规范",
                "description": "申请公开现行有效的工单答复留痕与证明材料归档规范文件。",
            },
            "upload_map": {"attachment_files": [str(sample_jpg)]},
        }
        with patch.object(sms_relay, "is_sms_relay_configured", return_value=True), \
             patch.object(sms_relay, "silent_sms_lease", return_value=nullcontext({"skipped": False})), \
             patch.object(sms_relay, "poll_sms_otp", return_value="889900"), \
             patch("adapters.base.resolve_captcha_code", return_value=("AB12", "ocr")):
            res = ysq_q._submit_native_ysqgk_apply_form(
                fake_page,
                approval_id="apr_test_ysqgk",
                payload=payload,
                target_url="https://ysqgk.gd.gov.cn/200019/apply?type=1",
                env={"PUSHPLUS_RELAY_INBOX_URL": "https://relay.example.invalid/inbox", "PUSHPLUS_RELAY_INBOX_TOKEN": "tok"},
            )
        return res, filled, uploaded, clicked

    res_ok, filled_ok, uploaded_ok, clicked_ok = _run_native_submit(
        "https://ysqgk.gd.gov.cn/200019/success",
        "申请提交成功！您的查询编号：YSQ202701020001",
    )
    res_err, _, _, _ = _run_native_submit(
        "https://ysqgk.gd.gov.cn/200019/apply?type=1",
        "政府信息公开申请表 短信验证码错误",
        server_errs=["短信验证码错误"],
    )
    res_unk, _, _, _ = _run_native_submit(
        "https://ysqgk.gd.gov.cn/200019/done",
        "系统页面加载中",
    )
    check("gd_ysqgk native apply submission verifies receipt, rejects server error as NEEDS_USER_INPUT, and fails closed on ambiguous page",
          res_ok.get("ok") and res_ok.get("confirmed") and res_ok.get("receipt_no") == "YSQ202701020001"
          and filled_ok.get("#code") == "889900" and len(uploaded_ok) == 1
          and any("#confirm-modal" in c for c in clicked_ok)
          and res_err.get("status") == "NEEDS_USER_INPUT" and res_err.get("not_submitted") is True
          and res_unk.get("status") == "SUBMISSION_UNKNOWN" and not res_unk.get("confirmed"),
          (res_ok, res_err, res_unk))

    # Config-driven unit_ids (personal overlay + env JSON), prepare()-pinned ID proof (never added during commit),
    # and strict pre-submit rejection of >5 images or >4000-char body (zero silent truncation).
    import approval_store as aps_mod
    from adapters.base import AdapterError as _AdErr

    custom_dir = root / "ysqgk_custom_overlay"
    custom_dir.mkdir(parents=True, exist_ok=True)
    (custom_dir / "channels.local.json").write_text(
        json.dumps({"channels": {"gd_ysqgk": {"unit_ids": {"深圳市政务服务和数据管理局": "755001"}}}}, ensure_ascii=False),
        encoding="utf-8",
    )
    with patch.dict(os.environ, {"LEGAL_ADVISOR_CUSTOM_DIR": str(custom_dir), "GD_YSQGK_UNIT_MAP_JSON": json.dumps({"佛山市公安局": "757019"}, ensure_ascii=False)}):
        u_overlay = ysq_q._resolve_portal_url({"portal_mode": "apply", "target_organ": "深圳市政务服务和数据管理局"})
        u_env_map = ysq_q._resolve_portal_url({"portal_mode": "apply", "target_organ": "佛山市公安局"})

    cases_tmp = root / "ysqgk_cases"
    tpl_dir = cases_tmp / "通用模板"
    tpl_dir.mkdir(parents=True, exist_ok=True)
    id_img = tpl_dir / "申请人身份证明材料.jpg"
    id_img.write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9")
    app_imgs = []
    for idx in range(6):
        p = cases_tmp / f"attach_{idx}.jpg"
        p.write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9")
        app_imgs.append(p)
    ap_store = aps_mod.ApprovalStore(root / "ysqgk_approvals")
    ysq_prep = GdYsqgkAdapter(approval_store=ap_store, session_mgr=mgr)
    with patch.dict(os.environ, {"LEGAL_CASES_DIR": str(cases_tmp)}):
        prep_ok = ysq_prep.prepare({
            "target_organ": "广州市公安局",
            "summary": "申请公开现行有效工作规范",
            "docs": [str(app_imgs[0])],
        })
        rec_prep = ap_store.get(prep_ok["approval_id"])
        prep_umap = (rec_prep.get("payload") or {}).get("upload_map") or {}
        commit_imgs, commit_err = gd_ysqgk._prepare_ysqgk_upload_images(
            {"upload_map": {"attachment_files": [str(app_imgs[0])]}},
            root / "ysqgk_tmp_out",
            max_files=5,
        )
        over_imgs, over_err = gd_ysqgk._prepare_ysqgk_upload_images(
            {"upload_map": {"attachment_files": [str(p) for p in app_imgs]}},
            root / "ysqgk_tmp_out",
            max_files=5,
        )
        prep_over_imgs_err = ""
        try:
            ysq_prep.prepare({
                "target_organ": "广州市公安局",
                "summary": "申请公开现行有效工作规范",
                "docs": [str(p) for p in app_imgs[:5]],
            })
        except _AdErr as exc:
            prep_over_imgs_err = str(exc)
        prep_long_body_err = ""
        try:
            ysq_prep.prepare({
                "target_organ": "广州市公安局",
                "summary": "申请公开现行有效工作规范",
                "description": "规" * 4001,
                "docs": [str(app_imgs[0])],
            })
        except _AdErr as exc:
            prep_long_body_err = str(exc)
        prep_forbid_phone_err = ""
        try:
            ysq_prep.prepare({
                "target_organ": "广州市公安局",
                "summary": "申请公开现行有效工作规范",
                "description": "请勿致电 13800138000，请书面答复。",
                "forbid_phones": ["13800138000"],
                "docs": [str(app_imgs[0])],
            })
        except _AdErr as exc:
            prep_forbid_phone_err = str(exc)

    res_long_body = ysq_q._submit_native_ysqgk_apply_form(
        MagicMock(),
        approval_id="apr_long_body",
        payload={
            "target_organ": "广州市公安局",
            "summary": "申请公开现行有效工作规范",
            "field_values": {
                "name": "张三",
                "idcard": "44010119900101001X",
                "postcode": "510000",
                "address": "广东省广州市越秀区示例路1号",
                "phone": "13800138000",
                "email": "sample@example.com",
                "information_name": "工作规范",
                "description": "规" * 4001,
            },
            "upload_map": {"attachment_files": [str(sample_jpg)]},
        },
        target_url="https://ysqgk.gd.gov.cn/200019/apply?type=1",
    )
    check("gd_ysqgk supports config-driven unit_ids, pins default ID proof in prepare() only, and rejects excess images or >4000-char body",
          u_overlay == "https://ysqgk.gd.gov.cn/755001/index"
          and u_env_map == "https://ysqgk.gd.gov.cn/757019/index"
          and [Path(x).name for x in prep_umap.get("identity_proof", [])] == ["申请人身份证明材料.jpg"]
          and commit_err == "" and commit_imgs == [str(app_imgs[0])]
          and over_imgs == [] and "超过平台上限" in over_err
          and "超过平台上限" in prep_over_imgs_err
          and "超过平台上限" in prep_long_body_err
          and "硬门禁拦截" in prep_forbid_phone_err
          and res_long_body.get("status") == "NEEDS_USER_INPUT" and res_long_body.get("not_submitted") is True
          and "超过平台字数上限" in str(res_long_body.get("note") or ""),
          (u_overlay, u_env_map, prep_umap, commit_imgs, over_err, prep_over_imgs_err, prep_long_body_err, prep_forbid_phone_err, res_long_body))

    # Unmapped target_organ refuses native fallback to 200001, and mismatched hidden unit_id aborts pre-submit.
    res_unmapped = ysq_q._commit_live_ysqgk_submission(
        "apr_unmapped_organ",
        {"target_organ": "深圳市教育局", "summary": "申请公开校历规范"},
    )
    bad_uid_page = MagicMock()
    bad_uid_page.url = "https://ysqgk.gd.gov.cn/200019/apply?type=1"
    bad_uid_loc = MagicMock()
    bad_uid_loc.first = bad_uid_loc
    bad_uid_loc.count.return_value = 1
    bad_uid_loc.input_value.return_value = "200001"
    bad_uid_page.locator.return_value = bad_uid_loc
    res_bad_uid = ysq_q._submit_native_ysqgk_apply_form(
        bad_uid_page,
        approval_id="apr_bad_uid",
        payload={
            "target_organ": "广州市公安局",
            "summary": "申请公开工作规范",
            "field_values": {
                "name": "张三",
                "idcard": "44010119900101001X",
                "postcode": "510000",
                "address": "广东省广州市越秀区示例路1号",
                "phone": "13800138000",
                "email": "sample@example.com",
                "information_name": "工作规范",
                "description": "申请公开工作规范。",
            },
            "upload_map": {"attachment_files": [str(sample_jpg)]},
        },
        target_url="https://ysqgk.gd.gov.cn/200019/apply?type=1",
    )
    check("gd_ysqgk refuses unverified fallback recipient and aborts on mismatched form unit_id",
          res_unmapped.get("status") == "NEEDS_USER_INPUT" and res_unmapped.get("not_submitted") is True
          and "单位编号" in str(res_unmapped.get("note") or "")
          and res_bad_uid.get("status") == "NEEDS_USER_INPUT" and res_bad_uid.get("not_submitted") is True
          and "200001" in str(res_bad_uid.get("note") or "") and "200019" in str(res_bad_uid.get("note") or ""),
          (res_unmapped, res_bad_uid))
