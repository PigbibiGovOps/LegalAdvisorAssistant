"""Decode list envelopes and read visible service records without opening a document."""
import re

# Normalize punctuation and casing only. A send time never establishes service.
_ALIASES = {
    "sdbh": "deliveryId deliveryNo deliveryNumber serviceNo serviceId sendId sdid 送达编号 送达单号",
    "wsmc": "documentName docName fileName documentTitle docTitle wsName wjmc wsbt sdwsmc 文书名称 文书标题 送达文书 文件名称",
    "ah": "cah caseNo caseNumber ajah 案号 案件编号",
    "fymc": "court courtName 送达法院 法院名称 法院",
    "fssj": "sentAt sendTime sentTime 发送时间 发出时间",
    "sdsj": "servedAt serviceTime 送达时间 送达日期",
    "ddsj": "arrivedAt deliveredAt arrivalTime 到达时间 送达系统时间",
    "qdsj": "signedAt signTime 签收时间",
    "qdzt": "qszt signStatus receiptStatus 签收状态 签收情况",
    "sdzt": "deliveryStatus serviceStatus 送达状态",
    "cyjzsj": "readDeadline 查阅截止时间",
}


def token(key):
    return re.sub(r"[\s_-]", "", str(key)).casefold()


_KEYS = {token(label): field for field, labels in _ALIASES.items() for label in [field, *labels.split()]}
_LISTS = {"data", "list", "items", "records", "rows", "content", "results", "result", "deliveries", "documents"}
_TOTALS = {"total", "totalcount", "totalrecords", "totalelements", "recordcount", "totalrows"}
_SUCCESS = (None, 0, 200, "0", "200", "0000", "000000")


def scalar(value):
    return type(value) in (str, int) and bool(str(value).strip())


def opinion(text):
    """One readable sentence from the court's own remark, cut only between its parts."""
    text = re.sub(r"[。！？!?;；\s]+", "，", text.strip()).strip("，")
    if len(text) > 60:
        text = text[:60].rpartition("，")[0] or text[:60]
    if text.count("《") > text.count("》"):
        text = text.rpartition("《")[0].rpartition("，")[0]
    return f"法院说：{text}。" if text else ""


def delivery(row):
    if not isinstance(row, dict):
        return row
    result = dict(row)
    for key, value in row.items():
        field = _KEYS.get(token(key))
        if field and scalar(value) and not scalar(result.get(field)):
            result[field] = str(value).strip()
    if scalar(row.get("id")) and scalar(row.get("title")):
        result.setdefault("wsmc", row["title"])
    if any(scalar(result.get(k)) for k in ("sdbh", "ah", "fssj", "qdzt", "sdzt", "sdsj", "wsmc")):
        if not scalar(result.get("wsmc")):
            for name in ("title", "name", "标题"):
                if scalar(row.get(name)):
                    result["wsmc"] = row[name]
                    break
        if not scalar(result.get("sdbh")) and scalar(result.get("id")):
            result["sdbh"] = row["id"]
    return result


def _containers(value, depth=0):
    if isinstance(value, dict) and depth < 6:
        yield value
        for nested in value.values():
            yield from _containers(nested, depth + 1)


def _meta(body):
    meta = {}
    totals = []
    for obj in _containers(body):
        for key, value in obj.items():
            if token(key) in _TOTALS:
                totals.append(value)
            elif key in ("hasNext", "hasMore", "pages", "totalPages", "current", "pageNum"):
                meta[key] = value
    if totals:
        invalid = next((v for v in totals if number(v) is None), None)
        if invalid is not None:
            meta["total"] = invalid
        else:
            meta["total"] = max(totals, key=number)
    return meta


def _matches(row, fields):
    return isinstance(row, dict) and any(scalar(row.get(key)) for key in fields)


def _candidates(body, kind, fields):
    for obj in _containers(body):
        for key, value in obj.items():
            if not isinstance(value, list):
                continue
            rows = list(map(delivery, value)) if kind == "deliveries" else value
            named = token(key) in _LISTS or token(key) in {"sdlist", "wslist", "deliverylist", "documentlist"}
            matched = any(_matches(r, fields) for r in rows)
            if named or matched:
                yield (2 if matched else 1 if rows else 0), rows


def decode(body, kind, fields):
    if isinstance(body, list):
        body = {"data": body}
    if not isinstance(body, dict) or body.get("success") is False or body.get("code") not in _SUCCESS:
        raise ValueError("Feed error")
    candidates = list(_candidates(body, kind, fields))
    best = max((score for score, _ in candidates), default=-1)
    lists = [rows for score, rows in candidates if score == best]
    if len(lists) == 1 or (lists and all(not rows for rows in lists)):
        return lists[0], _meta(body)
    return None, _meta(body)


def number(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)", value.strip()):
        return int(value.replace(",", ""))
    return None


_VISIBLE = """() => {
    const visible = e => e.getClientRects().length && getComputedStyle(e).visibility === 'visible';
    return {
        tables: [...document.querySelectorAll('table,[role=table],[role=grid]')].filter(visible)
            .map(t => [...t.querySelectorAll('tr,[role=row]')].filter(visible)
            .map(r => [...r.querySelectorAll('td,th,[role=columnheader],[role=cell],[role=gridcell]')]
                .filter(visible).map(c => c.innerText.trim()))),
        text: document.body.innerText
    };
}"""


def _table(table):
    if not table:
        return []
    fields = [_KEYS.get(token(key)) for key in table[0]]
    known = [k for k in fields if k]
    if len(known) != len(set(known)) or not {"sdbh", "wsmc"}.intersection(known):
        return []
    return [{field: value for field, value in zip(fields, row) if field} if len(row) == len(fields) else {}
            for row in table[1:]]


def _cards(text):
    rows, row = [], {}
    text = re.sub(r"(?m)^([^：:\t\n]{1,12})[：:]?[ \t]*\n(?=\S)",
                  lambda m: m[1] + "：" if token(m[1]) in _KEYS else m[0], text)
    for line in text.splitlines():
        match = re.fullmatch(r"\s*([^：:\t]{1,16})\s*[：:\t]\s*(.+)", line)
        if not match or not (field := _KEYS.get(token(match[1]))):
            continue
        if field in row:
            rows.append(row)
            row = {}
        row[field] = match[2].strip()
    if row:
        rows.append(row)
    return rows if any("wsmc" in r or "sdbh" in r for r in rows) else []


def visible(page):
    try:
        view = page.evaluate(_VISIBLE)
        if not isinstance(view, dict) or not isinstance(view.get("text"), str):
            view = dict(text=page.inner_text("body", timeout=900), tables=[])
        text = view["text"]
        tables = [rows for table in view["tables"] if (rows := _table(table))]
        total = re.search(r"共\s*(\d+)\s*(?:条|份)", text)
        if len(tables) > 1:
            return [], None
        rows = tables[0] if tables else _cards(text)
        return rows, int(total[1]) if total else None
    except Exception:
        return [], None


def case_tabs(page):
    try:
        controls = page.locator("[role=tab]:visible, [class*=tab] button:visible, [class*=tab] li:visible")
        tabs = [controls.filter(has_text=re.compile(r"^\s*(?:" + words + r")(?:案件)?\s*(?:[（(]\d+[）)])?\s*$"))
                for words in ("未结|未结案|在办|审理中|进行中", "已结|已结案|已办结|已归档")]
        return [tab.first for tab in tabs] if all(tab.count() == 1 for tab in tabs) else []
    except Exception:
        return []


def delivery_tabs(page):
    try:
        controls = page.locator(
            "[role=tab]:visible, [class*=tab] button:visible, [class*=tab] li:visible, "
            ".uni-segmented-control__item:visible"
        )
        tabs = [
            controls.filter(has_text=re.compile(r"^\s*(?:" + words + r")(?:文书)?\s*(?:[（(]\d+[）)])?\s*$"))
            for words in ("待查阅|待签收|未查阅|未签收", "已查阅|已签收")
        ]
        return [tab.first for tab in tabs] if all(tab.count() == 1 for tab in tabs) else []
    except Exception:
        return []


def selected(tab):
    cls = str(tab.get_attribute("class") or "")
    return (
        tab.get_attribute("aria-selected") == "true"
        or bool({"active", "is-active", "selected"} & set(cls.split()))
        or "--active" in cls
    )
