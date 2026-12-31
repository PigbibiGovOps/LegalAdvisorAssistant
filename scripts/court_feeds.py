"""Read independent paginated court lists and stage only verified signed documents."""
import hashlib
import court_lists as lists
import portal_lists as paging
import private_trace as trace
import re
from pathlib import Path
from urllib.parse import urlsplit

import trusted_files as files

MENUS = {"文书送达": "deliveries", "我的案件": "cases", "我的立案": "filings",
         "我的消息": "notices", "消息通知": "notices"}
LABELS = {"deliveries": "文书送达", "filings": "我的立案", "cases": "我的案件", "notices": "消息通知"}
FIELDS = {
    "filings": ("id", "ajmc"),
    "cases": ("cah", "cbh"),
    "deliveries": ("sdbh", "wsmc", "ah"),
    "notices": ("bt", "xxbt", "title", "xxnr", "content", "nr"),
}


def unavailable(state, host, notice, dry_run):
    from watch_polling import part_notice
    if state is not None and "court_online" not in state.get("configured_channels", []):
        return notice
    delayed = part_notice(state, "court_online", f"{host}/deliveries", True, "", dry_run)
    return notice or delayed


def unsigned_status(status):
    s = str(status or "").strip()
    return s in {"0", "1"} or any(word in s for word in ("未签", "待签", "未查", "待查", "未阅"))


def signed(status):
    s = str(status or "").strip()
    if unsigned_status(s):
        return False
    return s == "2" or any(word in s for word in ("已签", "签收成功", "已查阅", "已阅", "已收悉"))


def status_label(status):
    s = str(status or "").strip()
    return {"0": "待查阅", "1": "待查阅", "2": "已查阅"}.get(s, s)


def progress(status):
    return status if status and not status.isdigit() else "有了新进展，请登录查看"


def dataset(url):
    if re.search(r"/layy(?:/|$)", url) and "/count" not in url:
        return "filings"
    if re.search(r"/ajlist(?:/|$)", url):
        return "cases"
    if "/sdfw/" in url and "list" in url.lower():
        return "deliveries"
    if any(k in url.lower() for k in ("/xxzx/", "/message", "/notice", "/msglist", "/tzgg")):
        return "notices"
    return None


def _pagination(meta, page=1):
    total = lists.number(meta.get("total"))
    more = meta.get("hasNext") is True or meta.get("hasMore") is True
    pages = meta.get("pages", meta.get("totalPages"))
    if str(pages).isdigit():
        current = meta.get("current", meta.get("pageNum", page))
        more |= (int(current) if str(current).isdigit() else page) < int(pages)
    return total, more


_EMPTY = re.compile(r"^(?:暂无|没有|无|未查到|未查询到)(?:相关|更多|任何|符合条件的)?(?:数据|记录|内容|消息|通知|案件|文书|送达|立案|结果|列表|信息)+(?:[！。!])?$")
_MORE = re.compile(r"^\s*(?:点击)?(?:加载更多|显示更多|加载下一页)\s*$")
_NEXT = (".btn-next:visible:not(.is-disabled), .ant-pagination-next:visible:not(.ant-pagination-disabled), "
         "[aria-label='下一页']:visible:not([aria-disabled=true]), a[rel=next]:visible, "
         "button:visible:has-text('下一页'):not(.is-disabled), a:visible:has-text('下一页'):not(.disabled)")
_SCROLL = """() => {
    const visible = e => e.clientHeight && e.getClientRects().length;
    const lists = [...document.querySelectorAll('main *,main,section,div,ul,[role=list],uni-scroll-view')]
        .filter(e => visible(e) && e.scrollHeight > e.clientHeight &&
            /scroll|auto/.test(getComputedStyle(e).overflowY));
    lists.sort((a,b) => b.clientWidth*b.clientHeight-a.clientWidth*a.clientHeight);
    let moved = false;
    for (const el of [...lists, document.scrollingElement]) {
        const before = el.scrollTop;
        el.scrollTop = el.scrollHeight;
        if (el.scrollTop === before) el.dispatchEvent(new Event('scroll'));
        moved ||= el.scrollHeight > el.clientHeight;
    }
    return moved;
}"""


def _click(control):
    if control.count() and control.is_visible() and control.is_enabled():
        control.click(timeout=1800)
        return True
    return False


def _actions(page, number, size):
    if number == 1:
        yield "size", lambda: paging.enlarge_page(page, size)
    yield "next", lambda: _click(page.locator(_NEXT).first)
    yield "number", lambda: paging.jump_to_page(page, number + 1)
    yield "more", lambda: _click(page.get_by_text(_MORE).first)
    yield "scroll", lambda: page.evaluate(_SCROLL)


def _empty(page):
    return page.get_by_text(_EMPTY).first.is_visible()


class CourtFeeds:
    def __init__(self):
        self.rows = {k: [] for k in FIELDS}
        self.pages = {}
        self.verified_empty = set()
        self.totals = {}
        self.counts = {}
        self.odd = set()
        self.more = {}
        self.failed = set()
        self.menus = set()
        self.rejected = set()
        self.auth_rejected = False
        self.paths = None
        self.unread = {}
        self.visible_list = False
        self.sources = {}

    def source(self, response):
        url = urlsplit(response.url)
        request = getattr(response, "request", None)
        if self.paths is not None and getattr(request, "resource_type", "xhr") in ("xhr", "fetch"):
            self.paths.update(s for s in url.path.split("/") if re.fullmatch("[A-Za-z]{1,32}", s))
        kind = dataset(url.path)
        if not kind or url.hostname != "zxfw.court.gov.cn" or not url.path.startswith("/yzw/"):
            return
        if request:
            try:
                self.sources[kind] = request.frame.page
            except Exception:
                pass
        return kind

    def observe(self, response):
        kind = self.source(response)
        if not kind:
            return
        try:
            if response.status in (401, 403):
                self.rejected.add(kind)
                raise ValueError("Request refused")
            try:
                body = response.json()
            except Exception:
                if kind != "deliveries" or response.status != 200:
                    raise
                body = {}
            if isinstance(body, dict) and body.get("code") in (401, 403, "401", "403"):
                self.rejected.add(kind)
                raise ValueError("Request refused")
            if response.status != 200:
                raise ValueError("Court request failed")
            rows, meta = lists.decode(body, kind, FIELDS[kind])
            self.accept(kind, rows, meta)
        except Exception:
            self.failed.add(kind)
            trace.note("court_online", kind, "failed", field="list")

    def accept(self, kind, rows, meta):
        total, more = _pagination(meta, self.pages.get(kind, 0) + 1)
        if total is not None:
            self.totals[kind] = max(total, self.totals.get(kind, 0))
        self.more[kind] = more
        before = len(self.rows[kind])
        self._append(kind, rows or [])
        bad_total = "total" in meta and total is None
        if rows is None or bad_total or (not rows and (more or total)):
            self.unread[kind] = (before, len(rows or []))
            trace.note("court_online", kind, "invalid", field="total" if bad_total else "list")
        elif not rows:
            self.verified_empty.add(kind)
        elif kind in self.odd:
            self.unread[kind] = (before, len(rows))

    def _append(self, kind, rows):
        self.pages[kind] = self.pages.get(kind, 0) + 1
        self.counts[kind] = self.counts.get(kind, 0) + len(rows)
        self.add_rows(kind, rows)

    def add_rows(self, kind, rows):
        for row in rows:
            if not isinstance(row, dict) or not any(
                lists.scalar(row.get(k)) for k in FIELDS[kind]
            ):
                self.odd.add(kind)
                trace.note("court_online", kind, "skipped", field=FIELDS[kind][0])
            elif self.unique(kind, row):
                self.rows[kind].append(row)

    def unique(self, kind, row):
        if kind == "cases":
            return all((r.get("cah") or r.get("cbh")) != (row.get("cah") or row.get("cbh"))
                       for r in self.rows[kind])
        if kind == "deliveries":
            return all(delivery_key(r) != delivery_key(row) for r in self.rows[kind])
        return row not in self.rows[kind]

    def visit(self, page, logged_in):
        start = page.url
        for label, kind in MENUS.items():
            if kind in self.menus and self.complete_list(kind):
                continue
            if trace.left() < 5:
                self.failed.add(kind)
                continue
            try:
                el = page.locator(f"text={label} >> visible=true").first
                if not el.count() and self.menus:
                    page.goto(start, wait_until="domcontentloaded", timeout=int(1000 * min(8, trace.left()-3)))
                    trace.await_page(page, el.count)
                if not el.count():
                    self.preloaded(page, kind, label)
                    continue
                self.menus.add(kind)
                self.open_menu(page, el, label, kind)
                if not logged_in(page) and self.signed_out(page, kind):
                    self.auth_rejected = True
                    break
            except Exception:
                self.failed.add(kind)
            finally:
                self.paths = None
        if self.rejected:
            self.auth_rejected = True

    def preloaded(self, page, kind, label):
        if kind in self.menus or kind not in self.pages or self.complete_list(kind):
            return
        self.menus.add(kind)
        self.read_pages(self.sources.get(kind) or page, label)

    def signed_out(self, page, kind):
        from portal_takeover import _state
        return kind in self.rejected or _state(page) in {"form", "login"}

    def open_menu(self, page, el, label, kind):
        previous = set(page.context.pages)
        was_empty = _empty(page)
        route = page.url
        before = self.pages.get(kind, 0)
        self.paths = set()
        el.click(timeout=3000)
        empty_ticks = 0
        for tick in range(81):
            target = next((p for p in page.context.pages if p not in previous), page)
            if self.pages.get(kind, 0) > before:
                self.read_pages(self.sources.get(kind) or target, label)
                return
            if kind in self.rejected or trace.left() < 3:
                break
            empty = _empty(target)
            if empty and (not was_empty or target.url != route):
                empty_ticks += 1
                if empty_ticks >= 4:
                    self._append(kind, [])
                    self.verified_empty.add(kind)
                    return
            elif not empty:
                empty_ticks = 0
                was_empty = False
            if tick < 80:
                page.wait_for_timeout(100)
        self.missing(target, label, kind, before)

    def missing(self, target, label, kind, before):
        trace.unmatched(kind, self.paths)
        if kind == "deliveries" and kind not in self.rejected:
            if not before:
                self.unread[kind] = (0, 0)
            self.read_pages(target, label)
        elif before and (not self.covered(kind) or kind in self.unread):
            self.read_pages(target, label)

    def recover(self, page, kind):
        if kind != "deliveries" or kind not in self.unread or kind in self.rejected:
            return
        before, expected = self.unread[kind]
        rows, total = lists.visible(page)
        if total is not None:
            self.totals[kind] = max(self.totals.get(kind, 0), total)
        if not rows:
            if not expected and not self.totals.get(kind) and not self.more.get(kind) and _empty(page):
                self.verified_empty.add(kind)
            else:
                return
        if not self.pages.get(kind):
            self.pages[kind] = 1
        self.odd.discard(kind)
        self.add_rows(kind, rows)
        if kind in self.odd or len(self.rows[kind]) - before < expected:
            return
        self.unread.pop(kind)
        self.visible_list = bool(rows)
        self.counts[kind] = len(self.rows[kind])
        trace.note("court_online", kind, "visible", self.pages[kind], self.counts[kind])

    def covered(self, kind):
        return len(self.rows[kind]) >= self.totals.get(kind, 0) and not self.more.get(kind)

    def read_pages(self, page, label):
        kind = MENUS[label]
        if kind == "cases" and self.case_tabs(page, label):
            return
        if kind == "deliveries" and self.delivery_tabs(page, label):
            return
        self.paginate(page, label)

    def delivery_tabs(self, page, label):
        tabs = lists.delivery_tabs(page)
        if not tabs:
            return False
        original = self.rows["deliveries"][:]
        first = {}
        complete = True
        for idx, tab in enumerate(tabs):
            if trace.left() < 5:
                complete = False
                break
            need_click = not (idx == 0 and self.pages.get("deliveries", 0) >= 1) and not lists.selected(tab)
            if need_click:
                self.rows["deliveries"].clear()
                for bucket in (self.totals, self.more, self.unread):
                    bucket.pop("deliveries", None)
                self.verified_empty.discard("deliveries")
                before = self.pages.get("deliveries", 0)
                tab.click(timeout=1800)
                trace.await_page(page, lambda: self.pages.get("deliveries", 0) > before)
                if self.pages.get("deliveries", 0) == before:
                    complete = False
                    break
            self.paginate(page, label)
            complete &= self.complete_list("deliveries")
            first.update((delivery_key(r), r) for r in self.rows["deliveries"])
        for row in original:
            first.setdefault(delivery_key(row), row)
        self.rows["deliveries"][:] = first.values()
        if first:
            self.verified_empty.discard("deliveries")
        else:
            self.verified_empty.add("deliveries")
        if not complete:
            self.failed.add("deliveries")
        return True

    def case_tabs(self, page, label):
        tabs = lists.case_tabs(page)
        if not tabs:
            return False
        original = self.rows["cases"][:]
        first = {}
        complete = True
        for tab in tabs:
            if trace.left() < 5:
                complete = False
                break
            if not lists.selected(tab):
                self.rows["cases"].clear()
                for bucket in (self.totals, self.more, self.unread):
                    bucket.pop("cases", None)
                self.verified_empty.discard("cases")
                before = self.pages.get("cases", 0)
                tab.click(timeout=1800)
                trace.await_page(page, lambda: self.pages.get("cases", 0) > before)
                if self.pages.get("cases", 0) == before:
                    complete = False
                    break
            self.paginate(page, label)
            complete &= self.complete_list("cases")
            first.update((r.get("cah") or r.get("cbh"), r) for r in self.rows["cases"])
        for row in original:
            first.setdefault(row.get("cah") or row.get("cbh"), row)
        self.rows["cases"][:] = first.values()
        if not complete:
            self.failed.add("cases")
        return True

    def advance(self, page, kind, number, tried):
        count = len(self.rows[kind])
        for method, act in _actions(page, number, count):
            if method in tried or trace.left() < 4:
                continue
            if method == "size":
                tried.add(method)
            try:
                performed = act()
            except Exception:
                performed = False
            if performed or method == "scroll":
                tried.add(method)
                trace.await_page(page, lambda: self.arrived(page, kind, count))
            if len(self.rows[kind]) > count:
                trace.note("court_online", kind, "advanced", via=method)
                return method
            if len(tried - {"size"}) >= 2:
                break
        return None

    def arrived(self, page, kind, count):
        if self.visible_list and kind == "deliveries" and kind not in self.unread and len(self.rows[kind]) == count:
            rows, total = lists.visible(page)
            if any(self.unique(kind, r) for r in rows):
                self.accept(kind, rows, {} if total is None else {"total": total})
        self.recover(page, kind)
        return len(self.rows[kind]) > count

    def paginate(self, page, menu):
        kind = MENUS[menu]
        if kind == "deliveries" and kind in self.unread:
            trace.await_page(page, lambda: self.recover(page, kind) or kind not in self.unread)
        number, tried = 1, set()
        while kind not in self.rejected:
            if self.covered(kind) and (kind in self.totals or kind in self.verified_empty):
                return
            if trace.left() < 5 or self.pages.get(kind, 0) >= 200:
                self.failed.add(kind)
                trace.note("court_online", kind, "timeout")
                return
            # The answer can arrive before the page has drawn it, so its controls get a second look.
            method = self.advance(page, kind, number, tried) or self.advance(page, kind, number, tried & {"size"})
            if not method:
                if tried - {"size", "scroll"} or not self.covered(kind):
                    trace.note("court_online", kind, "stalled")
                    self.failed.add(kind)
                return
            number += int(method != "size")
            tried.intersection_update({"size"})

    def complete_list(self, key):
        return (key in self.pages and key not in self.failed and self.covered(key)
                and key not in self.unread and key not in self.odd
                and (bool(self.rows[key]) or key in self.verified_empty))

    def readable(self):
        return bool(self.verified_empty or any(self.rows.values()))

    def complete(self):
        return self.readable() and not self.auth_rejected and not self.coverage()["incomplete"]

    def coverage(self):
        missing = set(FIELDS) - self.menus - self.pages.keys() - self.failed
        incomplete = [k for k in LABELS if not self.complete_list(k) and k not in missing]
        for kind in LABELS:
            reason = "missing" if kind in missing else "partial" if kind in incomplete else "ok"
            trace.note("court_online", kind, reason, self.pages.get(kind, 0), len(self.rows[kind]))
        result = dict(incomplete=incomplete, missing_menus=sorted(missing), skipped_rows=sorted(self.odd))
        if incomplete:
            result["detail"] = partial_note(incomplete)
        return result


def partial_note(kinds):
    labels = "、".join(LABELS[k] for k in LABELS if k in kinds)
    return f"这次没能查全法院的「{labels}」，先把查到的内容给你。"


class LoginPage(ValueError):
    pass


def valid_pdf(content):
    if not content or not content.startswith(b"%PDF-") or b"%%EOF" not in content[-1024:]:
        return False
    import pymupdf
    try:
        with pymupdf.open(stream=content, filetype="pdf") as doc:
            return doc.is_pdf and len(doc) > 0 and all(doc[i] for i in range(len(doc)))
    except Exception:
        return False


def check_pdf(path):
    with files.open_local(path) as source:
        return valid_pdf(source.read())


def announce_delivery(row, new, unsigned, previous, status):
    # The signed-file intake produces its own notice, including any urgent review.
    if not unsigned and row.get("is_signed") and row.get("archived_file"):
        return False
    return new or (unsigned and sign_status(previous) != status)


def delivery_key(row):
    return str(row.get("sdbh") or row.get("id") or f"{row.get('ah') or ''}|{row.get('wsmc') or ''}|{row.get('fssj') or ''}")


def stage_pdf(request, url, directory, row, archives=None, attempts=None):
    key = delivery_key(row)
    archive = (archives or {}).get(key)
    if archive and files.is_file(archive["path"]):
        with files.open_local(archive["path"]) as src:
            content = src.read()
        if hashlib.sha256(content).hexdigest() == archive["sha256"] and valid_pdf(content):
            return archive["path"]
    stem = "".join(ch if ch.isalnum() else "_" for ch in str(row.get("wsmc") or "法院文书"))[:36]
    dest = Path(directory) / f"{stem}_{hashlib.sha256(key.encode()).hexdigest()[:10]}.pdf"
    if files.is_file(dest) and check_pdf(dest):
        return str(dest)
    if attempts is not None:
        attempts.append(key)
    response = request.get(url, timeout=int(min(20, max(1, trace.left() - 2)) * 1000))
    body = response.body()
    if _login_page(body):
        raise LoginPage("Login required")
    if not response.ok or not valid_pdf(body):
        raise ValueError("Invalid court PDF")
    with files.atomic_output(dest) as output:
        output.write(body)
    return str(dest)


def _login_page(content):
    if content.startswith(b"%PDF"):
        return False
    text = content[:65536].decode("utf-8", "ignore").lower()
    return bool(re.search(r"<(?:html|!doctype html|form)\b", text)
                and re.search(r"登录|\blog[ -]?in\b|\bsign[ -]?in\b|type=['\"]password", text))


def downloadable(row):
    status = str(row.get("qdzt") or row.get("sdzt") or "")
    return signed(status) and not unsigned_status(status)


def _existing_verified_archive(key, archives):
    archive = (archives or {}).get(key)
    if archive and files.is_file(archive.get("path", "")):
        try:
            with files.open_local(archive["path"]) as src:
                content = src.read()
            if hashlib.sha256(content).hexdigest() == archive.get("sha256") and valid_pdf(content):
                return str(archive["path"])
        except Exception:
            return ""
    return ""


def downloads(request, directory, rows, archives, *, resolve_url=None):
    staged, failed, attempts, logins = {}, set(), [], []
    if directory is None:
        return staged, failed, False
    for row in sorted(rows, key=lambda r: str(r.get("fssj") or ""), reverse=True):
        if not downloadable(row):
            continue
        key = delivery_key(row)
        if key in staged:
            continue
        cached_archive = _existing_verified_archive(key, archives)
        if cached_archive:
            staged[key] = cached_archive
            continue
        url = str(row.get("wsurl") or row.get("wjdz") or row.get("downloadUrl") or "").strip()
        if trace.left() < 4:
            failed.add(key)
            trace.note("court_online", "download", "timeout")
            continue
        if not url.startswith(("https://", "http://")) and callable(resolve_url):
            try:
                url = str(resolve_url(row) or "").strip()
            except Exception:
                url = ""
        if not url.startswith(("https://", "http://")):
            failed.add(key)
            continue
        try:
            directory.mkdir(parents=True, exist_ok=True)
            staged[key] = stage_pdf(request, url, directory, row, archives, attempts)
            failed.discard(key)
        except LoginPage:
            failed.add(key)
            logins.append(key)
        except Exception:
            failed.add(key)
    return staged, failed, bool(logins and logins == attempts)


def row_key(kind, row):
    if kind == "deliveries":
        return str(row.get("delivery_id") or f"{row.get('case_no') or ''}|{row.get('doc_name') or ''}|{row.get('sent_at') or ''}")
    if kind == "cases":
        return row.get("case_no")
    if kind == "filings":
        return row.get("id") or (row.get("court"), row.get("title"), row.get("submitted_at"))
    return row.get("id") or (row.get("title") or row.get("content"), row.get("sent_at"))


def prepare(snapshot, previous, host):
    """An empty legacy list does not prove that an optional menu was ever available."""
    result = dict(snapshot)
    failed = set(result.get("incomplete") or []) & FIELDS.keys()
    absent = set(result.get("missing_menus") or []) & FIELDS.keys()
    expected = dict(previous.get("expected_lists", {}))
    known = set(expected.get(host, []))
    if not expected:
        known.update({k for k in FIELDS if previous.get(k)} - set(previous.get("incomplete", [])))
    for kind in FIELDS:
        if not isinstance(result.get(kind), list):
            failed.add(kind)
            result[kind] = []
        else:
            result[kind], invalid = clean_rows(kind, result[kind])
            if invalid:
                result["skipped_rows"] = sorted(set(result.get("skipped_rows", [])) | {kind})
                failed.add(kind)
            if kind not in failed and kind not in absent:
                known.add(kind)
    expected[host] = sorted(known)
    failed.update(absent & (known | {"deliveries"}))
    result.update(expected_lists=expected, incomplete=sorted(failed), missing_menus=sorted(absent))
    return result, [k for k in LABELS if k in failed and (k in known or k == "deliveries" or (k != "notices" and k not in absent))]


def merge_cursor(snapshot, previous):
    for kind in set(snapshot["incomplete"]) | set(snapshot.get("missing_menus", [])) | set(snapshot.get("skipped_rows", [])):
        snapshot[kind] = merge_rows(kind, previous.get(kind), snapshot[kind])
    snapshot["archives"] = {**previous.get("archives", {}), **snapshot.get("archives", {})}
    return snapshot


def notice_id(row):
    title = next((row.get(k) for k in FIELDS["notices"] if row.get(k)), "")
    return str(row.get("id") or row.get("xxid") or f"{title}|{row.get('fssj') or row.get('createTime')}")


def sign_status(row):
    return str(row.get("sign_status") or row.get("delivery_status") or "")


def clean_rows(kind, rows):
    identity = {"cases": ("case_no",), "filings": ("id", "title"), "deliveries": ("delivery_id", "doc_name", "case_no"),
                "notices": ("id", "title", "content")}
    valid = [dict(r) for r in rows if isinstance(r, dict) and any(r.get(k) for k in identity[kind])
             and all(isinstance(v, (int, str, type(None))) for v in (r.get(k) for k in identity[kind]))]
    return valid, len(valid) != len(rows)


def merge_rows(kind, old, new):
    rows = {row_key(kind, row): row for row in (old or []) if isinstance(row, dict)}
    rows.update((row_key(kind, row), row) for row in new)
    return list(rows.values())


def after_relogin(first, retry):
    """An authentication retry may reach fewer lists than the original pass."""
    if not any(first.get(k) for k in FIELDS):
        return retry
    if not retry.get("ok") and not any(retry.get(k) for k in FIELDS):
        return first
    result = dict(retry)
    failed = set(result.get("incomplete", []))
    for kind in FIELDS:
        if not isinstance(retry.get(kind), list):
            failed.add(kind)
        result[kind] = merge_rows(kind, first.get(kind), retry.get(kind) or [])
    result["incomplete"] = sorted(failed)
    return result
