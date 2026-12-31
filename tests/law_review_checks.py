import isolated_home  # noqa: F401  (must stay first)
import json
import os
from struct import pack_into
import time
from unittest.mock import MagicMock, Mock, patch

from approval_files import file_scope
import approval_law
import law_check as cli
import law_source as source
import pymupdf


def _ole():
    # One FAT sector, one directory sector and two regular streams.
    data = bytearray(19 * 512)
    data[:8] = bytes.fromhex("d0cf11e0a1b11ae1")
    pack_into("<5H", data, 24, 62, 3, 0xfffe, 9, 6)
    end = 0xfffffffe
    pack_into("<9I", data, 40, 0, 1, 1, 0, 4096, end, 0, end, 0)
    pack_into("<109I", data, 76, 0, *([0xffffffff] * 108))
    pack_into("<18I", data, 512, 0xfffffffd, end, *range(3, 10), end, *range(11, 18), end)
    for i, name in enumerate(("Root Entry", "WordDocument", "1Table")):
        offset = 1024 + 128 * i
        value = name.encode("utf-16le")
        data[offset:offset + len(value)] = value
        pack_into("<HB", data, offset + 64, len(value) + 2, 2 if i else 5)
        pack_into("<IQ", data, offset + 116, (end, 2, 10)[i], 4096 if i else 0)
    word = 1536
    first = "第一条 示例。\r第二十五条 "
    pack_into("<HH", data, word, 0xa5ec, 0xc1)
    pack_into("<H", data, word + 10, 0x200)
    pack_into("<I", data, word + 76, len(first) + 3)
    pack_into("<II", data, word + 418, 100, 33)
    data[word + 1200:word + 1200 + len(first) * 2] = first.encode("utf-16le")
    data[word + 1100:word + 1103] = b"LPR"
    table = word + 4096 + 100
    pack_into("<BIIII", data, table, 2, 28, 0, len(first), len(first) + 3)
    pack_into("<I", data, table + 19, 1200)
    pack_into("<I", data, table + 27, 0x40000000 + 2200)
    return bytes(data)


def _word(check):
    try:
        index = source.parse_articles(source._document(_ole()))
    except Exception:
        index = {}
    check("LAW OLE mixed piece order", index == {"1": ["示例。"], "25": ["LPR"]})
    index = source.parse_articles("第一条 甲\n第二条 乙\n第三条 丙\n第一条至第二条适用于本条。\n第四条 丁")
    check("LAW range stays in body", index.get("1") == ["甲"] and index.get("3") == ["丙", "第一条至第二条适用于本条。"])


def _wrapped(check, tmp, main):
    law = "《劳动合同法》"
    for text in ["《劳动合\n同法》第九百条", law + "第\n九百条", law + "\n第九百条", law + "第九\n百条",
                 law + "第一条规定：\n“错误\n引文”", law + "第38条\n第一款第（二）项规定：\n“错”"]:
        results = cli.check_text(text)
        check("LAW soft wrap " + repr(text), len(results) == 1 and results[0]["result"] == "wrong")
    check("LAW true boundary", not list(cli.find_citations(law + "\n\n第一条")))
    text = law + "第三十八条第一款第（二）项、\n第（七）项"
    results = cli.check_text(text)
    check("LAW list inherits article and paragraph", [r["result"] for r in results] == ["ok", "wrong"]
          and "第1款" in results[-1]["citation"])
    path = tmp / "line-break.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), law + "第\n九百条", fontname="china-s")
        pdf.save(path)
    rc, out = main("check", "--doc", str(path), "--json")
    check("LAW PDF CLI", rc == 1 and json.loads(out)[0]["reason"] == "不存在")
    review = file_scope(approval_law.approval_check)("womail", {"body": text, "attachments": [str(path)]})
    check("LAW PDF approval", review.get("law_check", {}).get("wrong") == 2)


def _row(name):
    return {"title": name, "url": "http://www.gov.cn/zhengce/example.htm", "by": "示例部门",
            "text": name + " 第一条　甲。 第二条 乙。 第三条　丙。 第十四条　七个工作日内决定。 第十五条　丁。"}


def _rules(check, tmp, main):
    rules = source.law_rules
    name = "示例办理办法"
    row = _row(name)
    with patch.dict(os.environ, LAW_CACHE_DIR=str(tmp / "rule-cache")), \
         patch.object(rules, "lookup", return_value=[_row(name + "草案"), row]) as lookup:
        rc, out = main("lookup", "--law", name, "--article", "14", "--json")
        data = json.loads(out)
        check("RULE exact lookup", rc == 0 and data["text"] == "七个工作日内决定。" and "请再核对" in data["status"]
              and data["issuer"] == row["by"] and data["source"].startswith("https://www.gov.cn/"))
        check("RULE quote check", cli.check_text("《示例办理办法》第十四条规定：“三日”")[0]["result"] == "wrong")
        result = approval_law.approval_check("womail", {"body": "《示例办理办法》第九十九条"})
        check("RULE approval cached", result["law_check"]["wrong"] == 1 and lookup.call_count == 1)
        for path in (tmp / "rule-cache").glob("rule-*.json"):
            stamp = time.time() - 31 * 86400
            os.utime(path, (stamp, stamp))
        lookup.return_value = [_row(name + "草案"), dict(row, url="https://www.gov.cn.invalid/")]
        check("RULE expiry and no near match", cli.check_text("《示例办理办法》第1条")[0]["result"] == "unverified"
              and lookup.call_count == 2)
        lookup.reset_mock()
        lookup.side_effect = ImportError
        payload = {"body": "《示例甲办法》第1条《示例乙办法》第1条《示例丙办法》第1条"}
        result = approval_law.approval_check("womail", payload)["law_check"]
        check("RULE at most two missing browser attempts", lookup.call_count == 2
              and [r["result"] for r in result["details"]] == ["unverified"] * 3)
    _browser(check, rules, name)


def _browser(check, rules, name):
    page = MagicMock(url=rules.INDEX)
    rules._search(page, name, lambda: 5000)
    check("RULE enter and read", page.locator.call_args.args == ("#search_in_ID",)
          and page.locator().fill.call_args.args == (name,) and page.locator().press.call_args.args == ("Enter",)
          and page.eval_on_selector_all.call_args.args[0] == ".depart_m")
    answered = page.expect_response.call_args.args[0]
    check("RULE waits for the search answer", answered(Mock(url="https://sousuoht.www.gov.cn/athena/forward/1", ok=True))
          and not answered(Mock(url="https://www.gov.cn/index.js", ok=True)))
    old = cli.check_text("《市场监督管理投诉举报处理暂行办法》第十四条")[0]
    check("RULE known replaced rule names the current one", old["result"] == "wrong"
          and "2026-04-15" in old["reason"] and old["current"]["title"] == "市场监督管理投诉举报处理办法")
    route = Mock()
    route.request.url = "https://other.invalid"
    route.request.method = "GET"
    rules._navigate(route)
    check("RULE reject foreign navigation", route.abort.called and not route.fetch.called)


def run(check, tmp, main):
    _word(check)
    _wrapped(check, tmp, main)
    _rules(check, tmp, main)
