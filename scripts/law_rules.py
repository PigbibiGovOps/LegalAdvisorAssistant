"""Read the public State Council rules library in an isolated Chromium page."""
from pathlib import Path
import time
from urllib.parse import urlsplit

INDEX = "https://www.gov.cn/zhengce/xxgk/gjgzk/index.htm"
ROWS = """es => es.map(e => ({
    title: e.querySelector('h5')?.innerText,
    url: e.querySelector('a[docurl]')?.getAttribute('docurl'),
    text: e.querySelector('.content-t')?.innerText,
    by: e.querySelector('.de_part')?.innerText
}))"""


def official_url(value):
    url = urlsplit(value or "")
    if url.scheme in ("http", "https") and url.netloc == "www.gov.cn":
        return url._replace(scheme="https").geturl()
    return ""


def _navigate(route):
    request = route.request
    if not request.is_navigation_request():
        return route.continue_()
    if not official_url(request.url) or request.method != "GET":
        return route.abort()
    # Playwright normally follows redirects before invoking another route.
    response = route.fetch(max_redirects=0, timeout=6000)
    if response.status != 200:
        return route.abort()
    route.fulfill(response=response)


def _search(page, title, timeout):
    page.context.route("**/*", _navigate)
    page.goto(INDEX, wait_until="networkidle", timeout=timeout())
    box = page.locator("#search_in_ID")
    box.fill(title, timeout=timeout())
    # Without the answer the page still shows its newest rules, which would look like "not found".
    with page.expect_response(lambda r: "/athena/forward/" in r.url and r.ok, timeout=timeout()):
        box.press("Enter", timeout=timeout())
    page.wait_for_timeout(min(1500, timeout()))
    if not official_url(page.url):
        return []
    return page.eval_on_selector_all(".depart_m", ROWS)


def lookup(title, deadline):
    from playwright.sync_api import sync_playwright

    end = min(deadline, time.monotonic() + 20)

    def timeout():
        remaining = int((end - time.monotonic()) * 1000)
        if remaining <= 0:
            raise TimeoutError
        return remaining

    chrome = Path.home() / ".local/bin/chromium"
    with sync_playwright() as api:
        browser = api.chromium.launch(executable_path=str(chrome) if chrome.is_file() else None,
                                      headless=True, timeout=timeout())
        try:
            return _search(browser.new_page(service_workers="block"), title, timeout)
        finally:
            browser.close()
