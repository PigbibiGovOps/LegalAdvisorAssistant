#!/usr/bin/env python3
"""Look up a statutory provision or check citations in local drafts."""
import argparse
import json
from pathlib import Path
import re
import sys

from gate_check import extract_text
from law_citations import Citation, find_citations, lookup_citation, normalized_words
from law_source import LawSource, SourceError, normalize_title, parse_articles, select_text, source_url

STATUS = {"1": "已废止", "2": "已被修订", "3": "现行有效", "4": "尚未施行（推定）"}
# The rules library keeps replaced rules for months, so a hit proves the text, not that it is in force.
RULE_STATUS = "国家规章库收录，更新可能滞后，是否仍有效请再核对"
REPLACED_RULES = {
    "市场监督管理投诉举报处理暂行办法": ("2026-04-15", "市场监督管理投诉举报处理办法",
        "https://www.samr.gov.cn/zw/zfxxgk/fdzdgknr/fgs/art/2026/art_e4d03a20c0fd49769e408c7bf3791ff5.html"),
}
MISSING = "数据库未收录，可能是部门规章"


def _metadata(row):
    if row.get("rule_url"):
        return dict(title=row["title"], status=RULE_STATUS, source=row["rule_url"],
                    issuer=row["issuer"], published=None, effective=None)
    return {"title": row["title"], "status": STATUS.get(str(row.get("sxx")), "效力未知"),
            "published": row.get("gbrq"), "effective": row.get("sxrq"), "source": source_url(row["bbbs"])}


def _version_issue(citation, row, versions):
    status = str(row.get("sxx"))
    if status == "1":
        date = row.get("fzrq")
        return "wrong", f"已于{date}废止" if date else "已废止（数据库未标明废止日期）"
    if status == "2":
        if citation.year:
            return "unverified", f"所引{citation.year}年版本已被修订，未查到同名现行版本"
        return "wrong", f"{row.get('gbrq') or '所引'}版本已被修订，未查到同名现行版本"
    if status != "3":
        return "unverified", STATUS.get(status, "效力未知")
    if citation.year and not any(str(row.get(k)).startswith(citation.year) for k in ("gbrq", "sxrq")):
        old = any(str(v.get("gbrq")).startswith(citation.year) for v in versions[1:])
        kind = "旧版" if old or citation.year < str(row.get("gbrq") or "")[:4] else "版本未确认"
        return "unverified", f"所引{citation.year}年{kind}，现行版本公布于{row.get('gbrq') or '未知日期'}"
    return None


def _quoted(quote, official):
    """Parts around an ellipsis must appear in the official order."""
    pos = found = 0
    for part in filter(None, map(normalized_words, re.split(r"…+|\.{3,}|。{3,}", quote))):
        pos = official.find(part, pos)
        if pos < 0:
            return False
        pos += len(part)
        found = 1
    return bool(found)


def _article_result(citation, articles, lookup):
    paragraphs = articles.get(citation.article, [])
    official = select_text(paragraphs, citation.paragraph, citation.item)
    if not official:
        return {"result": "wrong", "reason": "不存在"}
    if citation.quote is not None:
        if not _quoted(citation.quote, normalized_words(official)):
            excerpt = " ".join(official.split())[:100]
            return {"result": "wrong", "reason": f"引文不符，原文为“{excerpt}”",
                    "quote": citation.quote[:100], "official": excerpt}
    return {"result": "ok", "reason": "已核对", **({"text": official} if lookup else {})}


class Checker:
    """Share searches, failures and article indexes across one set of documents."""

    def __init__(self, source=None):
        self.source = source or LawSource()
        self.versions = {}
        self.articles = {}

    @staticmethod
    def _cached(cache, key, load):
        if key not in cache:
            cache[key] = None
            cache[key] = load(key)
        if cache[key] is None:
            raise SourceError("数据库查询失败")
        return cache[key]

    def _index(self, bbbs):
        return parse_articles(self.source.text(bbbs))

    def _replacement(self, title):
        """Report a successor only when its own text expressly repeals this law."""
        if title != "合同法":
            return {}
        try:
            rows = self._cached(self.versions, "民法典", self.source.search)
            if not rows or str(rows[0].get("sxx")) != "3":
                return {}
            current = rows[0]
            index = self._cached(self.articles, current["bbbs"], self._index)
            for paragraphs in index.values():
                text = "".join("".join(paragraphs).split())
                match = re.search(r"本法自(\d{4})年(\d{1,2})月(\d{1,2})日起施行", text)
                if match and re.search(r"《(?:中华人民共和国)?合同法》[^。]*同时废止", text):
                    date = f"{match[1]}-{int(match[2]):02}-{int(match[3]):02}"
                    return {"reason": f"已于{date}废止，现行《{current['title']}》", "current": _metadata(current)}
        except (SourceError, OSError, ValueError, TypeError, KeyError):
            pass
        return {}

    def add_replacement(self, result):
        if result.get("status") == STATUS["1"]:
            return dict(result, **self._replacement(normalize_title(result["title"])))
        return result

    def check(self, citation: Citation, *, lookup=False):
        info = {"citation": citation.label}
        if not citation.title:
            return dict(info, result="unverified", reason="案号须人工核实", case_number=True)
        if citation.year:
            info["year"] = citation.year
        try:
            title = normalize_title(citation.title)
            if title in REPLACED_RULES:
                date, name, source = REPLACED_RULES[title]
                current = {"title": name, "status": STATUS["3"], "source": source}
                return dict(info, title=title, status=STATUS["1"], result="wrong", source=source, published=None,
                            effective=None, current=current, reason=f"已于{date}废止，现行《{name}》")
            versions = self._cached(self.versions, title, self.source.search)
            if not versions:
                return dict(info, result="unverified", reason=MISSING)
            row = versions[0]
            info.update(_metadata(row))
            issue = _version_issue(citation, row, versions)
            if issue:
                return dict(info, result=issue[0], reason=issue[1])
            index = self._cached(self.articles, row["bbbs"], self._index)
            return dict(info, **_article_result(citation, index, lookup))
        except (SourceError, OSError, ValueError, TypeError, KeyError):
            return dict(info, result="unverified", reason="数据库查询失败", source_error=True)


def check_text(text, checker=None):
    checker = checker or Checker()
    return [checker.add_replacement(checker.check(c)) for c in find_citations(text)]


def _exit_code(results):
    if any(r["result"] == "wrong" for r in results):
        return 1
    queries = [r for r in results if not r.get("case_number")]
    if queries and all(r.get("source_error") for r in queries):
        return 3
    return 0


def _print_result(result):
    print(result["citation"], result["reason"])
    if result.get("source"):
        print(result["title"], result["status"], result.get("issuer") or "", "公布", result["published"] or "未知",
              "施行", result["effective"] or "未知")
        if result.get("text"):
            print(result["text"])
        print(result["source"])
        if result.get("current"):
            print(result["current"]["source"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    lookup = commands.add_parser("lookup")
    lookup.add_argument("--law", dest="law_opt")
    lookup.add_argument("--article", dest="article_opt")
    lookup.add_argument("law_pos", nargs="?")
    lookup.add_argument("article_pos", nargs="?")
    check = commands.add_parser("check")
    files = check.add_mutually_exclusive_group(required=True)
    files.add_argument("--doc", nargs="+", type=Path)
    files.add_argument("--text-file", type=Path)
    for command in (lookup, check):
        command.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    checker = Checker()
    if args.command == "lookup":
        law = args.law_opt or args.law_pos
        article = args.article_opt or args.article_pos
        if not law or not article:
            parser.error("lookup requires --law and --article (or positional law and article)")
        try:
            citation = lookup_citation(law, article)
        except ValueError as exc:
            parser.error(str(exc))
        results = [checker.add_replacement(checker.check(citation, lookup=True))]
    else:
        results = []
        for path in args.doc or [args.text_file]:
            try:
                text = extract_text(path) if args.doc else path.read_text(encoding="utf-8")
            except Exception:
                parser.error(f"无法读取文件 {path.name}")
            results.extend(dict(r, document=path.name) for r in check_text(text, checker))
    if args.json:
        print(json.dumps(results[0] if args.command == "lookup" else results, ensure_ascii=False))
    elif not results:
        print("未发现法条引用或案号")
    else:
        for result in results:
            _print_result(result)
    return _exit_code(results)


if __name__ == "__main__":
    sys.exit(main())
