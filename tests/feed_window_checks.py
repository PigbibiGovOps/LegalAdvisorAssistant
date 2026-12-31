import isolated_home  # noqa: F401
from contextlib import redirect_stdout
import datetime as dt
from io import StringIO
import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import court_feeds as court
import deadline_watch as watch
import petition_closures as closures
import petition_window as window
import private_trace as trace

TODAY = dt.datetime.now(watch.TZ).date()
BASE = "https://zxfw.court.gov.cn/yzw/"


def response(endpoint, data, page):
    request = SimpleNamespace(resource_type="fetch", frame=SimpleNamespace(page=page))
    return SimpleNamespace(url=BASE + endpoint, status=200, request=request, json=lambda: dict(code=200, data=data))


def court_lists(check):
    feed = court.CourtFeeds()
    page, other = MagicMock(url="home"), MagicMock(url="delivery")
    page.context.pages = [page]
    actions = []
    def send(target, route, rows, total):
        feed.observe(response(route, dict(list=rows, total=total), target))
    cases = "yzw-zxfw-ajfw/api/v1/ajlist"
    ticks = []
    def wait(ms):
        ticks.append(ms)
        if len(ticks) == 40:
            send(other, "sdfw/list", [{"sdbh": "first"}], 2)
    def click(label):
        actions.append(label)
        if label == "我的立案":
            send(page, "yzw-zxfw-lafw/api/v3/layy", [{"id": "demo"}], 1)
        if label == "我的案件":
            page.url = "cases"
            send(page, cases, [{"cah": "A"}], 2)
        if label == "文书送达":
            page.context.pages.append(other)
            page.wait_for_timeout.side_effect = wait
        if label == "我的消息":
            page.url = "empty"
    def menu(selector):
        loc = MagicMock()
        label = selector.split(" >>")[0][5:]
        loc.first.count.side_effect = lambda: int(label in court.MENUS and page.url == "home")
        loc.first.click.side_effect = lambda **kw: click(label)
        return loc
    def by_text(text, **kw):
        loc = MagicMock()
        loc.first.count.return_value = 0
        loc.first.is_visible.return_value = page.url == "empty"
        return loc
    page.get_by_text.side_effect = by_text
    page.locator.side_effect = menu
    page.goto.side_effect = lambda url, **kw: setattr(page, "url", url)
    page.evaluate.side_effect = lambda script: send(page, cases, [{"cah": "B"}], 2)
    other.locator.return_value.first.count.return_value = 0
    other.get_by_text.return_value.first.is_visible.return_value = False
    def more(text, **kw):
        loc = MagicMock()
        loc.first.count.return_value = int(text is court._MORE)
        loc.first.is_visible.return_value = bool(loc.first.count())
        loc.first.click.side_effect = lambda **kw: send(other, "sdfw/list", [{"sdbh": "second"}], 2)
        return loc
    other.get_by_text.side_effect = more
    feed.visit(page, lambda p: True)
    check("Context delivery after four seconds and load-more in new tab", len(feed.rows["deliveries"]) == 2)
    check("Scroll list, return home, preserve menu order", len(feed.rows["cases"]) == 2 and page.goto.called
          and actions == ["文书送达", "我的案件", "我的立案", "我的消息"] and page.evaluate.called)
    check("Empty notice menu counts as read", feed.complete() and "notices" in feed.verified_empty)


def diagnostics(check, root):
    page, button = MagicMock(url="home"), MagicMock()
    feed = court.CourtFeeds()
    page.context.pages = [page]
    page.get_by_text.return_value.first.is_visible.return_value = False
    button.click.side_effect = lambda **kw: feed.observe(response("other/alpha/P9/9?secret=private", {}, page))
    with patch.object(trace, "private_dir", return_value=root):
        with trace.scan():
            feed.open_menu(page, button, "文书送达", "deliveries")
        segments = trace.read("watch")[-1]["phases"][0]["segments"]
        check("Unmatched paths omit query, numeric and mixed segments",
              "alpha" not in segments and all(s.isalpha() for s in segments) and "private" not in str(segments))
        with patch.object(sys, "argv", ["deadline_watch", "--dry-run", "--keepalive-only"]), \
             patch.object(watch, "default_notify_state_path", return_value=root / "dry-state"), \
             patch.object(watch, "fetch_petition_alerts", return_value=([], 0, None)), \
             patch.object(watch, "fetch_court_alerts", return_value=([], 0, None)), redirect_stdout(StringIO()):
            result = watch.main()
        check("Dry run writes marked trace without committing notifications", result == 0
              and trace.read("watch")[-1].get("dry") is True and not (root / "dry-state").exists())


class Pages:
    def __init__(self, total=400, recent=400, prev=None, enlarge=False, ignore=False):
        self.total, self.recent = total, recent
        self.feed = window.PetitionList(TODAY, 180, dict(previous=prev))
        self.page = MagicMock()
        self.size = 4
        self.visited = []
        self.page.locator.side_effect = self.locator
        self.opened = False
        self.ignore = ignore
        self.enlarge = enlarge
        self.page.get_by_text.side_effect = self.choices
        self.read(1)

    def choices(self, pattern):
        loc = MagicMock()
        loc.or_.return_value = loc
        loc.filter.return_value = loc
        loc.first.count.return_value = int(self.enlarge)
        loc.first.click.side_effect = lambda **kw: setattr(self, "opened", True)
        loc.all_inner_texts.return_value = ["4条/页", "10 条/页", "50条/页", "20条/页"] if self.opened else []
        loc.count.return_value = len(loc.all_inner_texts.return_value)
        loc.nth.return_value.click.side_effect = lambda **kw: self.resize(loc.nth.call_args.args[0])
        return loc

    def resize(self, index):
        if not self.ignore:
            self.size = [4, 10, 50, 20][index]
        self.read(1)

    def locator(self, selector):
        loc = MagicMock()
        loc.all.return_value = []
        if selector == window._NEXT:
            loc.first.count.return_value = int(self.n * self.size < self.total)
            loc.first.click.side_effect = lambda **kw: self.read(self.n + 1)
        elif "pagin" in selector:
            loc.first.press.side_effect = lambda *a, **kw: self.read(int(loc.first.fill.call_args.args[0]))
        return loc

    def read(self, n):
        self.n = n
        self.visited.append((n, self.size))
        rows = [dict(recordid=str(i), blzt=2, xfrqDisplay=(TODAY - dt.timedelta(days=30 if i < self.recent else 181)).isoformat(),
                     bjsjDisplay=TODAY.isoformat()) for i in range((n-1)*self.size, min(n*self.size, self.total))]
        self.feed.observe(response("getTsjyxxList", dict(total=self.total, tsjyxxList=rows), self.page))

    def run(self):
        self.feed.paginate(self.page, sys.maxsize)
        return self.feed


def pages(check):
    known = [dict(record_id=str(i), status=window.STATUS[2], closed_at=TODAY.isoformat()) for i in range(400)]
    prev = dict(petitions=known, last_sweep=TODAY.isoformat())
    first = Pages(prev=prev)
    feed = first.run()
    check("Two unchanged pages stop a hundred page scan", not feed.failed and feed.pages == 2
          and feed.cursor.get("next_page") == 3)
    second = Pages(prev={**prev, **feed.cursor})
    second.run()
    check("Read newest then continue from saved page", second.visited == [(1, 4), (3, 4), (4, 4)])
    stale = dict(prev, last_sweep=(TODAY - dt.timedelta(days=7)).isoformat())
    full = Pages(prev=stale).run()
    check("Weekly sweep reads all 100 relevant pages", full.pages == 100 and full.cursor["last_sweep"] == TODAY.isoformat())
    expanded = Pages(328, 60, stale, True)
    answer = expanded.run()
    check("328 records, 60 recent, first wholly old page, no recent-closure exception",
          not answer.failed and len(answer.rows) == 60 and expanded.visited == [(1, 4), (1, 50), (2, 50), (3, 50)])
    ignored = Pages(328, 60, stale, True, True).run()
    check("Ignored resize retains four-row page accounting", len(ignored.rows) == 60 and ignored.number == 16)
    timed = Pages()
    with patch.object(trace, "left", side_effect=lambda: 55 - 2 * timed.n):
        answer = timed.run()
        check("At least 40 percent reserved for details", answer.failed and trace.left() >= 22
              and answer.cursor.get("next_page") == timed.n+1)


def detail_checks(check, root):
    from notice_checks import blank_alert
    old = dict(record_id="old", status="已办结", detail_pending="new",
               submitted_at=(TODAY - dt.timedelta(days=181)).isoformat(), closed_at=TODAY.isoformat())
    current = dict(old, record_id="recent", submitted_at=(TODAY - dt.timedelta(days=180)).isoformat())
    snap = closures.prepare(dict(petitions=[old, current], incomplete=True), dict(petitions=[old]))
    check("Day 180 retained, day 181 pruned from pending details", snap["petitions"] == [current])
    path = root / "expired-state"
    event = dict(old, source="petition")
    path.write_text(json.dumps(dict(retry_case_events=[event], triage=[event], petition_weekly_digest=[event])))
    state = watch.load_notify_state(path)
    check("No expired matching or digest", not any(state[k] for k in ("triage", "retry_case_events", "petition_weekly_digest")))
    pet = MagicMock()
    item = dict(payload=dict(blank_case_ref="demo", blank_record_id="one"), summary="example")
    pet.fetch_petition_detail.side_effect = [blank_alert("one"), dict(blank_alert("one"), notice_text="答复"),
                                             TimeoutError(), blank_alert("different"), blank_alert("one", "办理中")]
    check("Single record confirms blank, withdraws reply, defers uncertainty",
          [closures.recheck_complaint(item, pet) for _ in range(5)] == [None, "reply", "pending", "pending", "pending"]
          and not pet.fetch_petitions.called)
    pet.fetch_petition_detail.side_effect = lambda rid: dict(ok=True, record_id=rid, notice_text="已答复")
    pet.fetch_petition_detail.reset_mock()
    rows = [dict(record_id=key, status="已办结") for key in ("stable", "changed", "queued")]
    prev = dict(petitions=[old, dict(rows[1], status="办理中"), rows[0], rows[2]])
    pet.fetch_petitions.return_value = dict(ok=True, petitions=[old, *rows])
    refs = [({"queued"}, "queued"), ({"period"}, "period")]
    with patch.object(closures, "work", return_value=refs), closures.scan_session(pet, prev):
        watch._petition_poll(pet, prev, 180, {})
    order = [c.args[0] for c in pet.fetch_petition_detail.call_args_list]
    check("Direct exception, queued and changed details before baseline, old omitted",
          order == ["period", "queued", "changed", "stable"])


def run(check, root):
    court_lists(check)
    diagnostics(check, root)
    pages(check)
    detail_checks(check, root)
    direct_checks(check, root)


def browser_checks(browser, check):
    """Local Playwright responses only, including requests from window.open."""
    home = """<button onclick="loadCases()">我的案件</button>
              <button onclick="window.open('delivery')">文书送达</button>
              <button onclick="document.body.innerHTML='暂无消息'">我的消息</button>
              <script>function loadCases(){
                history.pushState({},'', 'cases');
                document.body.innerHTML='<div id="rows" style="overflow:auto;height:60px"><div style="height:300px">清单</div></div>';
                rows.addEventListener('scroll',()=>fetch('yzw-zxfw-ajfw/api/v1/ajlist?page=2'),{once:true});
                fetch('yzw-zxfw-ajfw/api/v1/ajlist?page=1')
              }</script>"""
    delivery = """<button onclick="fetch('sdfw/list?page=2')">加载更多</button>
                  <script>fetch('sdfw/list?page=1')</script>"""
    def route_local(route):
        path = route.request.url.removeprefix(BASE)
        if path in ("home", "delivery"):
            return route.fulfill(body="<meta charset=utf-8>" + (home if path == "home" else delivery),
                                 content_type="text/html")
        if "?page=" in path:
            key = "sdbh" if path.startswith("sdfw") else "cah"
            return route.fulfill(json={"data": dict(total=2, list=[{key: path[-1]}])})
        route.abort()
    with browser.new_context(service_workers="block") as ctx:
        ctx.route("**/*", route_local)
        page = ctx.new_page()
        feed = court.CourtFeeds()
        ctx.on("response", feed.observe)
        page.goto(BASE + "home")
        feed.visit(page, lambda p: True)
        check("Browser observes tab, scroll container and empty list", feed.complete() and len(ctx.pages) == 2
              and len(feed.rows["deliveries"]) == len(feed.rows["cases"]) == 2 and "notices" in feed.verified_empty)
    browser_petitions(browser, check)


def browser_petitions(browser, check):
    from contextlib import nullcontext
    home = """<meta charset=utf-8>
      <button onclick="opts.hidden=false">4条/页</button>
      <div id=opts hidden><button onclick="read(10)">10条/页</button>
      <button onclick="read(50)">50条/页</button><button onclick="read(20)">20条/页</button></div>
      <button onclick="read(size,n+1)">下一页</button>
      <input placeholder="查询码"><button onclick="fetch('getTsjyxxList?code=one')">查询</button>
      <script>let n=1,size=4;
      function read(s,p=1){size=s;n=p;opts.hidden=true;fetch('getTsjyxxList?size='+s+'&n='+n)}
      read(4)</script>"""
    def route_local(route):
        from urllib.parse import parse_qs, urlsplit
        url = urlsplit(route.request.url)
        if url.path.endswith("/handlequery"):
            return route.fulfill(body=home, content_type="text/html")
        if not url.path.endswith("/getTsjyxxList"):
            return route.abort()
        query = parse_qs(url.query)
        if "code" in query:
            data = dict(total=1, tsjyxxList=[dict(recordid="one", searchCode="demo", blzt=2)])
        else:
            n, size = int(query["n"][0]), int(query["size"][0])
            data = dict(total=400, tsjyxxList=[dict(recordid=str(i), blzt=2, xfrqDisplay=(
                TODAY - dt.timedelta(days=10 if i < 60 else 181)).isoformat()) for i in range((n-1)*size, n*size)])
        route.fulfill(json=dict(code=200, data=data))
    with browser.new_context(service_workers="block") as ctx:
        ctx.route("**/*", route_local)
        page = ctx.new_page()
        feed = window.PetitionList(scan=dict(previous=None))
        feed.read(page, "https://fixture.invalid/web/handlequery", None, 500)
        check("Browser confirms largest drawn select", len(feed.rows) == 60 and feed.pages == 4 and not feed.failed)
        pet = MagicMock(portal_url="https://fixture.invalid/web/index")
        pet.fetch_petition_detail.return_value = dict(ok=True, record_id="one", notice_text="答复")
        with patch.object(closures, "browser", return_value=nullcontext((ctx, page))):
            check("Browser lookup by query code", closures.lookup(pet, None, "demo") == "reply")


def direct_checks(check, root):
    import case_state
    from notice_checks import blank_alert
    pet = MagicMock()
    item = dict(payload=dict(blank_case_ref="demo", blank_record_id="one"), summary="example")
    pet.fetch_petition_detail.return_value = blank_alert("one", TODAY.isoformat())
    with patch.object(closures, "search", side_effect=[("one", "已办结"), ("one", "办理中"), ("other", "已办结")]):
        check("If the timeline lacks status, only an exact closed search result proves blank",
              [closures.recheck_complaint(item, pet) for _ in range(3)] == [None, "pending", "pending"]
              and not pet.fetch_petitions.called)
    store = case_state.CaseStateStore(root / "periods")
    store.create(case_id="period", title="事项", case_refs={"query_code": "sample-ref", "record_id": "period-row"})
    store.add_deadline("period", name="申请复查", date=TODAY.isoformat())
    with patch("petition_queue.list_queue", return_value=[item]):
        groups = window.work(store)
    check("Only explicit queue and active owner period references",
          {rid for _, rid in groups} == {"one", "period-row"})
