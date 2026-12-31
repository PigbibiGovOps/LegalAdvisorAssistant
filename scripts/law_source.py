"""Exact-title national law database client and article index."""
import hashlib
import html
import io
import json
import os
import re
import threading
import time
import unicodedata
from http.client import HTTPException
from pathlib import Path
from urllib.parse import quote, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import BadZipFile
from xml.etree.ElementTree import ParseError

import law_rules
import law_word
from gate_check import extract_docx_text
from io_utils import atomic_write_json, file_lock

BASE = "https://flk.npc.gov.cn/law-search/"
HOSTS = {"flk.npc.gov.cn", "flkoss.obs-bj2.cucloud.cn"}
LIMIT = 20 * 1024 * 1024
ALIASES = {
    "民诉法": "民事诉讼法", "行诉法": "行政诉讼法", "刑诉法": "刑事诉讼法",
    "消法": "消费者权益保护法", "消保法": "消费者权益保护法",
    "劳动合同法": "劳动合同法", "民诉法解释": "最高人民法院关于适用《中华人民共和国民事诉讼法》的解释",
    "行复法": "行政复议法", "消保法实施条例": "消费者权益保护法实施条例",
}
VERSION = r"\(\s*(\d{4})\s*年?\s*(?:修订|修正|修改|版|施行|颁布)?\s*\)"
NUM = r"[零〇一二两三四五六七八九十百千\d]+"
ARTICLE = rf"第\s*({NUM})\s*条(?:\s*之\s*({NUM}))?"
HEADER = re.compile(ARTICLE + rf"(?!之|{NUM}|第|规定|所称|所列|[、，。；])")
SECTION = re.compile(rf"(?:第{NUM}[编章节]|{NUM}、)")
ITEM = re.compile(rf"[（(]({NUM})[）)]")
_lock = threading.Lock()
_last_request = float("-inf")


class SourceError(Exception):
    """The official source could not be read reliably."""


def clean_title(value):
    return html.unescape(re.sub(r"</?em\b[^>]*>", "", value, flags=re.I)).strip()


def normalize_title(value):
    name = "".join(unicodedata.normalize("NFKC", value).split()).replace("〈", "《").replace("〉", "》")
    name = re.sub(VERSION + "$", "", name)
    if name.startswith("《") and name.endswith("》"):
        name = re.sub(VERSION + "$", "", name[1:-1])
    name = name.removeprefix("中华人民共和国")
    return ALIASES.get(name, name).replace("《中华人民共和国", "《")


def number(token):
    if token.isdecimal():
        return int(token)
    digits = "零一二三四五六七八九"
    total = pending = 0
    for char in token.replace("〇", "零").replace("两", "二"):
        if char in digits:
            pending = pending * 10 + digits.index(char)
        elif char.isdecimal():
            pending = pending * 10 + int(char)
        else:
            total += (pending or 1) * {"十": 10, "百": 100, "千": 1000}[char]
            pending = 0
    return total + pending


def article_key(main, extra=None):
    return str(number(main)) + ("之" + str(number(extra)) if extra else "")


def _heading(line, articles, last):
    match = HEADER.match(line)
    if not match or article_key(*match.groups()) in articles:
        return None
    tail = line[match.end():]
    if re.match(r"\s*(?:至|到|及|与|和|、)\s*第", tail):
        return None
    # Fragments may skip articles. Without heading whitespace, require
    # consecutive numbering to distinguish a body reference from a title.
    if last and tail and not tail[0].isspace():
        expected = last if match[2] else last + 1
        if number(match[1]) != expected:
            return None
    return match


def parse_articles(text):
    """Index article bodies as paragraphs. Enumerated items belong to the preceding paragraph."""
    articles = {}
    paragraphs = None
    last = 0
    for raw in text.splitlines():
        line = raw.strip()
        header = _heading(line, articles, last)
        if header:
            last = number(header[1])
            paragraphs = articles[article_key(*header.groups())] = []
            line = line[header.end():].strip()
        elif SECTION.match(line):
            paragraphs = None
        if paragraphs is None or not line:
            continue
        if paragraphs and ITEM.match(line):
            paragraphs[-1] += "\n" + line
        else:
            paragraphs.append(line)
    return {k: v for k, v in articles.items() if v}


def select_text(paragraphs, paragraph=None, item=None):
    if paragraph is not None:
        if not 1 <= paragraph <= len(paragraphs):
            return None
        paragraphs = [paragraphs[paragraph - 1]]
    if item is None:
        return "\n".join(paragraphs) or None
    for block in paragraphs:
        markers = list(re.finditer(rf"(?:^|(?<=[：:；;]))\s*{ITEM.pattern}", block, re.M))
        for index, match in enumerate(markers):
            if number(match[1]) == item:
                end = markers[index + 1].start() if index + 1 < len(markers) else len(block)
                return block[match.start():end].strip()
    return None


def _safe(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc.lower() not in HOSTS:
        raise SourceError("非官方地址")
    return url


class _ManualRedirect(HTTPRedirectHandler):
    """Keep redirects subject to the same host, time and size limits."""

    def http_error_302(self, req, fp, code, msg, headers):
        return fp

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise SourceError("核验超时")
    return left


def _cache_dir():
    return Path(os.getenv("LAW_CACHE_DIR") or "~/.cache/legal-advisor/law").expanduser()


def _wait_for_slot(deadline, previous):
    global _last_request
    wait = max(previous, _last_request) + 1 - time.monotonic()
    if wait >= _remaining(deadline):
        raise SourceError("核验超时")
    if wait > 0:
        time.sleep(wait)
    _last_request = time.monotonic()


def _pace(deadline):
    """Share the request clock across CLI processes when the cache is writable."""
    stamp = _cache_dir() / "last-request"
    with _lock:
        try:
            with file_lock(stamp):
                try:
                    previous = float(stamp.read_text())
                except (OSError, ValueError):
                    previous = 0
                _wait_for_slot(deadline, min(previous, time.monotonic()))
                atomic_write_json(stamp, _last_request)
        except OSError:
            _wait_for_slot(deadline, 0)


def _read(opener, url, data, deadline):
    for _ in range(6):
        req = Request(_safe(url), data=data, headers={"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"})
        _pace(deadline)
        with opener.open(req, timeout=min(15, _remaining(deadline))) as response:
            _safe(response.geturl())
            if getattr(response, "status", 200) in (301, 302, 303, 307, 308):
                url = _safe(urljoin(url, response.headers["Location"]))
                if response.status not in (307, 308):
                    data = None
                continue
            raw = response.read(LIMIT + 1)
            if len(raw) > LIMIT:
                raise SourceError("响应过大")
            return raw
    raise SourceError("重定向次数过多")


def _json(raw):
    result = json.loads(raw)
    if not isinstance(result, dict) or str(result.get("code", 200)) != "200":
        raise ValueError("unexpected source response")
    return result


def _rows(data):
    rows = _json(data)["rows"]
    if not isinstance(rows, list):
        raise ValueError("invalid result list")
    for row in rows:
        if not isinstance(row, dict) or not row.get("bbbs") or not isinstance(row.get("title"), str):
            raise ValueError("invalid law metadata")
    return rows


def _document(data):
    text = law_word.read_doc(data) if data.startswith(law_word.MAGIC) else extract_docx_text(io.BytesIO(data))
    if not parse_articles(text):
        raise ValueError("no article text")
    return text


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _cached(key, fetch, ttl=None):
    path = _cache_dir() / (key + ".json")
    try:
        if ttl is None or time.time() - path.stat().st_mtime < ttl:
            record = json.loads(path.read_bytes())
            value = record["value"]
            if record["digest"] == _digest([key, value]):
                return value
    except (OSError, ValueError, TypeError, KeyError):
        pass
    value = fetch()
    try:
        atomic_write_json(path, {"value": value, "digest": _digest([key, value])})
    except OSError:
        pass
    return value


def _query(title):
    return {
        "searchRange": 1, "sxrq": [], "gbrq": [], "searchType": 2, "sxx": [],
        "gbrqYear": [], "flfgCodeId": [], "zdjgCodeId": [], "searchContent": title,
        "orderByParam": {"order": "-1", "sort": ""}, "pageNum": 1, "pageSize": 50,
    }


def source_url(bbbs):
    return BASE + "search/flfgDetails?" + urlencode({"bbbs": bbbs})


def _rule_row(target, results):
    for row in results:
        if normalize_title(row.get("title") or "") != target:
            continue
        url = law_rules.official_url(row.get("url"))
        text = row.get("text") or ""
        if not url or not text:
            continue
        text = re.sub(rf"\s+(?=第{NUM}条(?:之{NUM})?\s|{ITEM.pattern}|第{NUM}[章节]\s)", "\n", text)
        if "1" in parse_articles(text):
            return dict(title=row["title"], bbbs="rule-" + _digest(target), sxx=3,
                        rule_url=url, issuer=row.get("by"), text=text)
    raise SourceError("未查到规章原文")


class LawSource:
    def __init__(self, opener=None, deadline=float("inf")):
        self.opener = opener or build_opener(_ManualRedirect())
        self.deadline = deadline
        self.rules = {}
        self.rule_attempts = 0

    def _fetch(self, url, decode, body=None):
        data = json.dumps(body).encode() if body else None
        for attempt in range(2):
            try:
                return decode(_read(self.opener, url, data, self.deadline))
            except (OSError, HTTPException, ValueError, KeyError, TypeError, BadZipFile, ParseError) as exc:
                if attempt:
                    raise SourceError("数据库查询失败") from exc

    def search(self, title):
        target = normalize_title(title)
        query = ALIASES["民诉法解释"] if target == normalize_title("民诉法解释") else target

        def fetch():
            rows = self._fetch(BASE + "search/list", _rows, _query(query))
            exact = [dict(row, title=clean_title(row["title"])) for row in rows
                     if normalize_title(clean_title(row["title"])) == target]
            return sorted(exact, key=lambda r: (str(r.get("sxx")) == "3", r.get("gbrq") or ""), reverse=True)

        national = _cached("search-" + _digest(target), fetch, ttl=7 * 86400)
        return national or self._rules(target)

    def _rules(self, target):
        if self.deadline != float("inf") and self.rule_attempts >= 2:
            return []

        def fetch():
            _remaining(self.deadline)
            self.rule_attempts += 1
            return _rule_row(target, law_rules.lookup(target, self.deadline))

        try:
            row = _cached("rule-" + _digest(target), fetch, ttl=30 * 86400)
        except Exception:
            # Optional browser or exact text unavailable. Never cache this as a hit.
            return []
        self.rules[row["bbbs"]] = row["text"]
        return [row]

    def text(self, bbbs):
        if bbbs in self.rules:
            return self.rules[bbbs]

        def fetch():
            params = urlencode({"format": "docx", "bbbs": bbbs, "fileId": ""})
            url = self._fetch(BASE + "download/pc?" + params, lambda data: _json(data)["data"]["url"])
            return self._fetch(quote(_safe(url), safe=":/?&=%"), _document)

        return _cached("text-" + _digest(bbbs), fetch)


def search(title):
    return LawSource().search(title)
