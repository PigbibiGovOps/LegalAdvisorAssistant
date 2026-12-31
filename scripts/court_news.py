"""Which court entries are news, and which stood on the site all along."""
import datetime as dt
import re

_CHINA = dt.timezone(dt.timedelta(hours=8))


def _date(value):
    value = str(value or "").strip()
    if re.fullmatch(r"1\d{12}", value):
        return dt.datetime.fromtimestamp(int(value) / 1000, _CHINA).date()
    match = re.search(r"(20\d{2})\D(\d{1,2})\D(\d{1,2})", value)
    try:
        return dt.date(*map(int, match.groups())) if match else None
    except ValueError:
        return None


def _last_change(row):
    """The site's own date of the last change. A copy of the submission date does not count."""
    day = _date(row.get("updated_at"))
    return day if day != _date(row.get("submitted_at") or row.get("filed_date")) else None


def old(row, now):
    """A week after its last change, or a month after submission if no change is dated."""
    last = _last_change(row)
    day = last or _date(row.get("submitted_at") or row.get("filed_date"))
    return day is not None and (now.date() - day).days > (7 if last else 30)


def changed(row, status, known, key, now):
    """A page that is read for the first time shows old entries: they are recorded, not announced."""
    return known[key] != status if key in known else not old(row, now)


def forget(state, snap, now=None):
    """Once: drop queued lines about filings whose last change is long past. Later ones never get in."""
    if state is None or state.get("old_court_news_dropped") or not snap.get("filings"):
        return
    now = now or dt.datetime.now(_CHINA)
    ages = {}
    for row in snap["filings"]:
        if row.get("title"):
            ages.setdefault(f"《{row['title']}》", []).append(bool(_last_change(row)) and old(row, now))
    gone = [title for title, rows in ages.items() if all(rows)]
    state["pending_lines"] = [line for line in state.get("pending_lines") or []
                              if not any(title in line for title in gone)]
    state["old_court_news_dropped"] = True


def filing_progress(status):
    """What a filing status means for him, not only its name."""
    import court_feeds as feeds
    if re.search("不通过|退回|驳回|不予", status):
        return "立案没有通过"
    if re.search("补正|补充材料", status):
        return "立案还要补材料"
    return {"审核通过": "立案审核通过了，接下来等法院的通知", "已立案": "已经立案了", "已撤回": "立案申请已经撤回"}.get(status) or feeds.progress(status)
