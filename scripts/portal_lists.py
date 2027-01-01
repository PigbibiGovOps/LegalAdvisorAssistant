"""Fixed diagnostics for protected lists, including HTML returned by JSON endpoints."""
import re
from urllib.parse import urlsplit

import login_feedback
import private_trace as trace


class ListError(ValueError):
    pass


def problem(status, text):
    if re.search("维护中|系统维护|正在维护|暂停服务|服务暂停|升级维护|maintenance|service unavailable", text, re.I):
        return "maintenance"
    if str(status) in ("401", "403") or re.search(
            r"请(?:先|您|重新)?登录|未登录|登录.{0,4}(?:过期|失效)|重新登录|用户登录|登录系统|"
            r"会话.{0,3}(?:过期|失效)|type=['\"]password|\bsign[ -]?in\b|\blog[ -]?in\b", text, re.I):
        return "signed_out"
    if str(status) == "503":
        return "unavailable"


def payload(resp):
    try:
        data = resp.json()
    except Exception:
        try:
            text = resp.text()[:32000]
        except Exception:
            text = ""
        raise ListError(problem(resp.status, text) or "invalid") from None
    body = data if isinstance(data, dict) else {}
    message = " ".join(str(body.get(k, "")) for k in ("message", "msg", "error"))
    issue = problem(resp.status, message) or problem(body.get("code"), "")
    if issue or resp.status != 200:
        raise ListError(issue or "failed")
    return data


def page_problem(page, response=None):
    try:
        text = page.inner_text("body", timeout=1000)
    except Exception:
        text = ""
    issue = problem(getattr(response, "status", None), str(text))
    if issue:
        return issue
    if login_feedback.page_site_down(page, response):
        return "site_down"
    if re.search(r"/(?:login|signin)\b", str(page.url), re.I) or _password(page):
        return "signed_out"


def _password(page):
    return page.locator("input[type=password]:visible").first.is_visible() is True


def failure(adapter, page, seen, response=None):
    errors = seen - {"complaint", "report"}
    if seen & {"complaint", "report"}:
        errors -= {"missing_key"}  # Another answer of the page without a list is no failed list.
    issue = page_problem(page, response)
    if not issue and not errors and seen and adapter._is_logged_in_page(page):
        return None
    reason = issue or next((k for k in ("maintenance", "signed_out") if k in errors), None)
    reason = reason or (sorted(errors)[0] if errors else "missing_response")
    trace.note(adapter.channel_id, "list", reason, field="list")
    auth = reason == "signed_out"
    if auth:
        adapter.sessions.write_metadata(adapter.channel_id, status="AUTH_REQUIRED",
                                        auth_method="password_or_1a_takeover", note="请重新登录")
    return dict(ok=False, status="AUTH_REQUIRED" if auth else "INCOMPLETE", reason=reason,
                channel=adapter.channel_id, cases=[], incomplete=not auth)


def receive(response, kind, reader, captured, seen, domain, endpoint):
    url = urlsplit(response.url)
    if not ("." + (url.hostname or "")).endswith("." + domain) or endpoint not in url.path.lower():
        return
    try:
        rows = reader(response, kind)
        if rows is not None:
            captured.extend(rows)
            seen.add(kind)
    except ListError as exc:
        seen.add(str(exc))
    except Exception:
        seen.add("invalid")


def milliseconds(seconds):
    return max(1, int(1000 * min(seconds, max(.001, trace.left() - 2))))


_SIZE = re.compile(r"^\s*(?=每页|.*条\s*/\s*页)(?:每页\s*)?(\d+)\s*条(?:\s*/\s*页)?\s*$")


def _sizes(native, labels):
    sizes = [(int(m[1]), i) for i, label in enumerate(labels) if (m := _SIZE.fullmatch(label))]
    if sizes:
        return sizes
    hint = " ".join(str(native.get_attribute(k) or "") for k in ("aria-label", "name", "id", "class"))
    if re.search(r"每页|page[-_ ]?size|rows per page", hint, re.I):
        return [(int(label), i) for i, label in enumerate(labels) if label.strip().isdigit()]
    return []


def enlarge_page(page, current):
    """Select only explicit rows-per-page choices, including custom dropdowns."""
    for native in page.locator("select:visible").all():
        labels = native.locator("option").all_text_contents()
        sizes = _sizes(native, labels)
        if sizes and max(sizes)[0] > current:
            native.select_option(index=max(sizes)[1], timeout=1500)
            return True
    control = page.get_by_text(_SIZE).or_(page.locator("input[value*='条/页']"))
    visible = control.filter(visible=True).first
    if not visible.count():
        inputs = page.locator("input:visible")
        index = inputs.evaluate_all(r"""els => els.findIndex(el => /^\s*\d+\s*条\s*\/\s*页\s*$/.test(el.value))""")
        if not isinstance(index, int) or index < 0:
            return False
        visible = inputs.nth(index)
    visible.click(timeout=1500)
    choices = page.get_by_text(_SIZE).filter(visible=True)
    for _ in range(10):
        page.wait_for_timeout(100)
        if choices.count() > 1:
            break
    sizes = [(int(m[1]), i) for i, text in enumerate(choices.all_inner_texts()) if (m := _SIZE.fullmatch(text))]
    if sizes and max(sizes)[0] > current:
        choices.nth(max(sizes)[1]).click(timeout=1500)
        return True
    page.keyboard.press("Escape")
    return False


def jump_to_page(page, n):
    number = page.locator("[class*=pagin] input:not([readonly]):not([role=combobox]):visible").first
    if number.count():
        number.fill(str(n), timeout=1000)
        number.press("Enter", timeout=1000)
        return True
    button = page.locator("[class*=pagin], [class*=pager], nav, [role=navigation]").get_by_text(str(n), exact=True).first
    if button.count():
        button.click(timeout=1200)
        return True
    return False
