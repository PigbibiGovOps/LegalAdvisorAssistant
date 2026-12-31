"""Newest-first petition reads and bounded continuation of the owner's current window."""
import datetime as dt
import legal_deadlines as ld
import re

import private_trace as trace
from portal_lists import enlarge_page, jump_to_page

STATUS = {0: "待受理", 1: "办理中", 2: "已办结/已答复", 3: "不予受理"}
_NEXT = (".btn-next:not([disabled]):not(.is-disabled), button:has-text('下一页'):not([disabled]), "
         "a:has-text('下一页'):not(.disabled), [aria-label='下一页']:not([aria-disabled=true])")


def today_in_china():
    return dt.datetime.now(ld.TZ).date()


def date(raw):
    m = re.search(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", str(raw or ""))
    if m:
        try:
            return dt.date(*map(int, m.groups()))
        except ValueError:
            pass


def expired(row, today=None, days=180):
    submitted = date(row.get("submitted_at") or row.get("xfrqDisplay"))
    age = ((today or today_in_china()) - submitted).days if submitted else row.get("days_since_submit")
    return isinstance(age, int) and age > min(180, days if days > 0 else 180)


def prune(state):
    for key in ("petition_weekly_digest", "triage", "retry_case_events"):
        state[key] = [r for r in state.get(key, []) if not isinstance(r, dict) or
                      not (key == "petition_weekly_digest" or r.get("source") == "petition") or not expired(r)]


def refs(row):
    return {str(row[k]) for k in ("record_id", "recordid", "petition_no", "xfjbh", "query_code",
                                   "searchCode", "searchcode", "petition_code", "blank_case_ref",
                                   "blank_record_id", "case_ref") if row.get(k)}


def work(store=None, ledger=()):
    from petition_queue import list_queue
    from quiet_messages import owner_date
    from case_state import CaseStateStore
    from deadline_watch import _extract_query_codes
    groups = []
    for item in list_queue(status="QUEUED"):
        payload = item.get("payload") or {}
        keys = refs(payload) | refs(item)
        if item.get("summary", "").startswith("空白办结程序违规督办："):
            keys.add(item["summary"].split("：", 1)[1].strip())
        if keys:
            groups.append((keys, payload.get("blank_record_id") or payload.get("record_id")))
    groups.extend(periods(store or CaseStateStore()))
    for period in filter(owner_date, ledger):
        if keys := _extract_query_codes(period.get("summary", "")):
            groups.extend(({key}, None) for key in keys)
    return groups


def periods(store):
    from quiet_messages import open_owner_date
    for case in store.iter_cases():
        if case.get("stage") == "closed":
            continue
        links = case.get("case_refs") or {}
        for period in filter(open_owner_date, case.get("deadlines") or []):
            keys = refs(links) | refs(period)
            if keys:
                yield keys, period.get("record_id") or links.get("record_id")


class PetitionList:
    def __init__(self, today=None, days=180, scan=None):
        self.today = today or today_in_china()
        self.days = days
        self.scan = scan or {}
        self.previous = self.scan.get("previous") or {}
        old = self.previous.get("petitions", [])
        self.known = {key: row for row in old if isinstance(row, dict) and not expired(row, self.today)
                      for key in refs(row)}
        self.busy = self.scan.get("busy", set())
        self.reserve = .4 * trace.BUDGET["petition"] if scan else 0
        last = date(self.previous.get("last_sweep")) or self.today
        self.sweep = bool(self.previous.get("sweeping")) or not self.known or (self.today - last).days >= 7
        self.cursor = {"last_sweep": last.isoformat()} if scan else {}
        self.rows = []
        self.batch = []
        self.pages = self.count = self.total = self.number = self.stable = 0
        self.failed = self.skipped = self.received = self.more = self.boundary = False
        self.seen = set()

    def observe(self, response):
        if "getTsjyxxList" not in response.url:
            return
        try:
            body = response.json()
            data = body["data"]
            rows = data["tsjyxxList"]
            if str(body.get("code")) != "200" or body.get("success", True) is not True:
                raise ValueError("Petition feed error")
            if response.status != 200 or not isinstance(rows, list):
                raise ValueError("Missing petition list")
            self.received = True
            self.pages += 1
            self.more = data.get("hasNext") is True or data.get("hasMore") is True
            total = data.get("total") or data.get("totalCount") or body.get("total") or 0
            self.total = max(self.total, int(total) if str(total).isdigit() else 0)
            self.accept(rows)
        except Exception:
            self.failed = True

    def accept(self, rows):
        self.number += 1
        self.count += len(rows)
        self.batch = rows
        current = [r for r in rows if not isinstance(r, dict) or not expired(r, self.today, self.days)]
        self.boundary = bool(rows) and not current
        stable = bool(current)
        for row in current:
            if not self.valid(row):
                self.skipped = True
                stable = False
                field = "recordid" if not isinstance(row, dict) or not row.get("recordid") else "blzt"
                trace.note("petition", "list", "skipped", field=field)
                continue
            stable &= self.unchanged(row)
            key = str(row.get("recordid") or row["xfjbh"])
            if key not in self.seen:
                self.rows.append(row)
                self.seen.add(key)
        self.stable = self.stable + 1 if stable else 0

    def unchanged(self, row):
        old = self.known.get(str(row.get("recordid") or "")) or self.known.get(str(row.get("xfjbh") or ""))
        if not old or old.get("status") != STATUS[int(row["blzt"])]:
            return False
        if row.get("bjsjDisplay") and row["bjsjDisplay"] != old.get("closed_at"):
            return False
        return int(row["blzt"]) == 2 or not (old.get("detail_pending") or refs(old) & self.busy)

    @staticmethod
    def valid(row):
        return (isinstance(row, dict) and isinstance(row.get("recordid") or row.get("xfjbh"), (str, int))
                and str(row.get("recordid") or row.get("xfjbh")).strip() and str(row.get("blzt")) in ("0", "1", "2", "3"))

    def open(self, page, url, navigate):
        if not self.scan:
            navigate(page, url)
        else:
            remaining = trace.left() - self.reserve - 1
            if remaining <= 0:
                raise TimeoutError
            page.goto(url, wait_until="domcontentloaded", timeout=int(1000 * min(30, remaining)))
        self.wait(page, 0)

    def wait(self, page, before):
        # The portal can need ten seconds for a page. Giving up early loses the rest of the list.
        for _ in range(150):
            if self.pages != before or trace.left() <= self.reserve + .2 or self.failed:
                break
            page.wait_for_timeout(100)
        return self.pages > before

    def enlarge(self, page):
        size, before, first = len(self.batch), self.pages, self.batch
        try:
            if not enlarge_page(page, size):
                return
            if not self.wait(page, before):
                trace.note("petition", "list", "stalled", self.pages, size)
                return
        except Exception:
            return
        if len(self.batch) <= size:
            trace.note("petition", "list", "stalled", self.pages, len(self.batch))
        if first and self.batch and refs(first[0]) & refs(self.batch[0]):
            self.number, self.count = 1, len(self.batch)
            self.stable = min(self.stable, 1)
        else:
            self.failed = True

    def advance(self, page, resume, size):
        before, prior = self.pages, len(self.seen)
        if resume > self.number + 1 and jump_to_page(page, resume):
            if not self.wait(page, before) or not (self.boundary or len(self.seen) > prior):
                self.failed = True
                return False
            self.number, self.count = resume, (resume - 1) * size + len(self.batch)
            self.stable = int(bool(self.stable))
            return True
        button = page.locator(_NEXT).first
        if not button.count() or not button.is_visible() or not button.is_enabled():
            self.failed |= self.more or self.count < self.total
            self.stable = 0
            return False
        button.click(timeout=1800)
        if not self.wait(page, before) or not (self.boundary or len(self.seen) > prior):
            self.failed = True
            return False
        return True

    def end(self):
        return self.boundary or (self.total and self.count >= self.total and not self.more)

    def read(self, page, url, navigate, limit):
        page.on("response", self.observe)
        try:
            self.open(page, url, navigate)
            self.paginate(page, limit)
        finally:
            page.remove_listener("response", self.observe)

    def paginate(self, page, limit):
        try:
            self.walk(page, limit)
        except Exception:
            self.failed = True
        self.check_coverage(limit)

    def check_coverage(self, limit):
        if not self.boundary and not self.cursor.get("incremental") and len(self.rows) < limit:
            self.failed |= self.count < self.total or self.more
        self.failed |= self.skipped or not self.received
        trace.note("petition", "list", "partial" if self.failed else "ok", self.pages, len(self.rows))

    def exhausted(self):
        return self.failed or self.pages >= 200 or trace.left() < self.reserve + 3

    def continuing(self, limit):
        return not self.end() and len(self.rows) < limit and (self.batch or self.total or self.more)

    def walk(self, page, limit):
        if not self.end() and self.batch and trace.left() > self.reserve + 6:
            self.enlarge(page)
        size = len(self.batch)
        resume = self.previous.get("next_page", 1) if self.previous.get("page_size") == size else 1
        if self.sweep and not self.previous.get("sweeping"):
            resume = 1
        while self.continuing(limit):
            if self.exhausted():
                self.failed = True
                break
            if not self.sweep and self.stable >= 2 and self.number >= resume:
                break
            if not self.advance(page, resume, size):
                break
        if self.scan:
            self.save_position(size, resume)

    def save_position(self, size, resume):
        self.cursor["incremental"] = resume > 1
        if self.failed or self.skipped or (not self.end() and self.stable >= 2 and not self.sweep):
            self.cursor.update(next_page=max(resume, self.number + 1), page_size=size,
                               sweeping=self.sweep, incremental=True)
        elif self.sweep:
            self.cursor["last_sweep"] = self.today.isoformat()


def current(rows):
    return [row for row in rows if isinstance(row, dict) and not expired(row)]


def search_result(page):
    feed = PetitionList()
    requests = set()

    def sent(request):
        if "getTsjyxxList" in request.url:
            requests.add(request)

    def received(response):
        if response.request in requests:
            feed.observe(response)

    page.on("request", sent)
    page.on("response", received)
    try:
        page.get_by_role("button", name=re.compile(r"^查\s*询$|^搜\s*索$")).click(timeout=1500)
        feed.wait(page, 0)
        return feed
    finally:
        page.remove_listener("response", received)
        page.remove_listener("request", sent)


def search(adapter, code):
    """Use the existing read-only query screen. Require one exact, verified result."""
    from playwright.sync_api import sync_playwright
    from petition_closures import browser
    import session_manager as sm
    if not code or not adapter.is_guangdong_unified_portal:
        raise ValueError("Missing lookup code")
    with browser(adapter, sync_playwright, sm) as (_, page):
        url = adapter.portal_url.replace("/web/index", "/web/handlequery")
        page.goto(url, wait_until="domcontentloaded", timeout=5000)
        field = page.locator("input:is([placeholder*='查询码'],[placeholder*='信访编号'],[placeholder*='查询编号']):visible")
        field.wait_for(timeout=2000)
        if not adapter._is_logged_in_page(page) or page.url != url:
            raise ValueError("Query unavailable")
        field.fill(code, timeout=1200)
        feed = search_result(page)
        if feed.failed or feed.more or feed.total > 1 or not adapter._is_logged_in_page(page):
            raise ValueError("Unverified result")
        row, = feed.batch
        if not feed.valid(row) or code not in refs(row) or not row.get("recordid"):
            raise ValueError("Unexpected record")
        return str(row["recordid"]), STATUS[int(row["blzt"])]
