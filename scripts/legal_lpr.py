"""China Money LPR snapshots with explicit inclusive coverage and no extrapolation."""
import datetime as dt
from decimal import Decimal, InvalidOperation
from http.client import HTTPException
import json
import os
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler

from io_utils import atomic_write_json
from legal_deadlines import Calendar, TZ

FIRST = dt.date(2019, 8, 20)
URL = "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-currency/LprHis?"
SOURCE = "https://www.chinamoney.com.cn/chinese/bklpr/"


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _request(start, end):
    params = urlencode(dict(lang="CN", strStartDate=start, strEndDate=end))
    request = Request(URL + params, method="POST", data=b"", headers={"Referer": SOURCE})
    with build_opener(_NoRedirect()).open(request, timeout=10) as response:
        return json.loads(response.read(65536), parse_float=str)


def _quote_day(year: int, month: int) -> dt.date:
    day = dt.date(year, month, 20)
    try:
        cal = Calendar.load()
        if day.year in cal.covered_years:
            while not cal.is_working_day(day):
                day += dt.timedelta(days=1)
            return day
    except Exception:
        pass
    while day.weekday() >= 5:
        day += dt.timedelta(days=1)
    return day


def _rates(records, start, end, required):
    if not isinstance(records, list):
        raise ValueError
    rows = {}
    for row in records:
        date = dt.date.fromisoformat(row["showDateCN"])
        if not start <= date <= end or date in rows:
            raise ValueError
        values = {k: Decimal(row[k]) for k in ("1Y", "5Y")}
        if not all(v.is_finite() and 0 < v < 100 for v in values.values()):
            raise ValueError
        rows[date] = values
    # Require one publication per completed month. A partial final month
    # before publication can only be used with a confirmed through-date.
    months = [d.month for d in rows]
    if len(set(months)) != len(months) or not set(range(start.month, end.month)) <= set(months):
        raise ValueError
    if end.month not in months and (end.day >= 28 or required >= _quote_day(end.year, end.month)):
        raise ValueError
    return rows


def _decode(raw, start, required, today):
    meta = raw["data"]
    end = dt.date.fromisoformat(meta["endDateCN"])
    if str(raw["head"]["rep_code"]) != "200" or meta["startDateCN"] != str(start) or meta.get("message"):
        raise ValueError
    if not required <= end <= min(today, dt.date(start.year, 12, 31)):
        raise ValueError
    return _rates(raw["records"], start, end, required)


def _year(required, today):
    start = max(FIRST, dt.date(required.year, 1, 1))
    end = min(today, dt.date(required.year, 12, 31))
    cache = Path(os.getenv("LPR_CACHE_DIR") or "~/.cache/legal-advisor/lpr").expanduser()
    path = cache / f"{required.year}.json"
    errors = (OSError, HTTPException, ValueError, KeyError, TypeError, InvalidOperation)
    try:
        return _decode(json.loads(path.read_bytes(), parse_float=str), start, required, today)
    except errors:
        pass
    try:
        raw = _request(start, end)
        rows = _decode(raw, start, required, today)
    except errors as exc:
        raise ValueError(f"官方 LPR 和缓存未能完整覆盖至 {required}，无法可靠计算。") from exc
    try:
        atomic_write_json(path, raw)
    except OSError:
        pass
    return rows


def history(start, last, tenor):
    """Return the applicable opening quote and every subsequent publication."""
    today = dt.datetime.now(TZ).date()
    if start < FIRST:
        raise ValueError("2019-08-20 之前没有此口径的 LPR，这部分不能计算。")
    if last > today:
        raise ValueError("未来的 LPR 尚未公布，不能推算。")
    rows = {}
    for year in range(start.year, last.year + 1):
        rows.update(_year(min(last, dt.date(year, 12, 31)), today))
    if not any(d <= start for d in rows) and start.month == 1:
        rows.update(_year(dt.date(start.year - 1, 12, 31), today))
    initial = max((d for d in rows if d <= start), default=None)
    if initial is None:
        raise ValueError("缺少起算日适用的官方 LPR，无法计算。")
    return [(d, rows[d][tenor]) for d in sorted(rows) if initial <= d <= last]
