import isolated_home  # noqa: F401  (must stay first)
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import threading
import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from zipfile import ZipFile

import pymupdf
import approval_law
import approval_store as aps
import autonomy_policy as policy
import law_check as cli
import law_source as source

LAW = "《劳动合同法》"
RULE = "《示例投诉处理暂行办法》"
SAMPLES = json.loads(Path(__file__).with_name("law_samples.json").read_text(encoding="utf-8"))


def _docx(lines):
    body = "".join(f"<w:p><w:r><w:t>{v}</w:t></w:r></w:p>" for v in lines)
    data = io.BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr("word/document.xml", f'<w:document xmlns:w="urn:w">{body}</w:document>')
    return data.getvalue()


class Response(io.BytesIO):
    def __init__(self, url, body, status=200, location=None):
        super().__init__(body if isinstance(body, bytes) else json.dumps(body).encode())
        self.url = url
        self.status = status
        self.headers = {"Location": location}

    def geturl(self):
        return self.url


class Database:
    def __init__(self):
        self.calls = []
        self.rows = SAMPLES["rows"]
        self.docs = {**SAMPLES["texts"], "v1-2": ["第一条　测试用条文。"]}

    def open(self, request, timeout):
        self.calls.append(request)
        assert 0 < timeout <= 15
        url = request.full_url
        if url.endswith("search/list"):
            assert request.get_method() == "POST" and json.loads(request.data)["searchRange"] == 1
            return Response(url, {"code": 200, "rows": self.rows})
        if url.startswith(source.BASE + "download/pc?"):
            key = parse_qs(urlsplit(url).query)["bbbs"][0]
            assert "format=docx" in url and "fileId=" in url
            return Response(url, {"code": 200, "data": {
                "url": f"https://flkoss.obs-bj2.cucloud.cn/{key}/文件.docx?test=ok"}})
        assert url.endswith("/%E6%96%87%E4%BB%B6.docx?test=ok")
        return Response(url, _docx(self.docs[urlsplit(url).path.split("/")[1]]))


def _check_forms(check, db):
    forms = [
        "《中华人民共和国 劳动合同法》第１条、第三十八条、第四十六条",
        "《劳动合同法》适用于本案，依该法第38条，本法第1条和同法第四十六条。",
        "《劳动合同法》（以下简称《劳合》）\n《劳合》第三十八条第一款第（二）项",
        "《最高人民法院关于适用〈中华人民共和国民事诉讼法〉的解释》第一百二十条",
        "《民诉法解释》第120条",
        "《劳动合同法》（以下简称《劳法》）规定，劳法第三十八条第一款第二项适用。",
        "《行政复议法（2023年修订）》第一条",
    ]
    for i, text in enumerate(forms):
        results = cli.check_text(text)
        check(f"LAW 引用形式 {i}", len(results) == (3 if i < 2 else 1) and all(r["result"] == "ok" for r in results))
    check("LAW 指代不跨段落", not cli.check_text("《劳动合同法》\n该法第三条"))
    numerals = ["第一千二百三十四条　依照本法第九百条处理。", "第1条　测试。", "第十条之一　另行规定。"]
    index = source.parse_articles("\n".join(numerals))
    check("LAW 千位、阿拉伯数字、条之一、内文不建条", set(index) == {"1234", "1", "10之1"})
    aliases = {"民诉法": "民事诉讼法", "行诉法": "行政诉讼法", "刑诉法": "刑事诉讼法", "消法": "消费者权益保护法"}
    extra = list(cli.find_citations("《测试法》第十条之一、第一千零九条"))
    check("LAW 引用条之一和千位", [c.article for c in extra] == ["10之1", "1009"])
    check("LAW 显式简称表", all(source.normalize_title(k) == v for k, v in aliases.items()))
    before = len(db.calls)
    cases = cli.check_text("〔2099〕示例字123号及（2099）示例民初456号")
    check("LAW 案号只提示人工核实", len(cases) == 2 and len(db.calls) == before
          and all(r["result"] == "unverified" and "人工" in r["reason"] for r in cases))


def _check_results(check):
    base = LAW + "第三十八条"
    item = base + "第一款第（二）项"
    cases = [
        (LAW + "第九百条", "wrong", "不存在"),
        (base + "第三款", "wrong", "不存在"),
        (base + "第一款第（七）项", "wrong", "不存在"),
        (base + "第二款第二项", "wrong", "不存在"),
        (base + "第二款", "ok", "已核对"),
        (item + "规定：“未及时，足额 支付劳动报酬的。”", "ok", "已核对"),
        (item + "：“应在当日支付。”", "wrong", "未及时足额支付劳动报酬的"),
        ("“劳动者可以解除劳动合同”（" + base + "）", "ok", "已核对"),
        (item + "：“未依法为劳动者缴纳社会保险费的”", "wrong", "引文不符"),
        ("《合同法》第一条", "wrong", "废止"),
        ("《广东省信访条例》第一条", "wrong", "废止"),
        ("《行政复议法实施条例》第1条", "ok", "已核对"),
        ("《行政复议法实施条例》（2007年修订）第1条", "unverified", "2026"),
        ("2017年《行政复议法》第一条", "unverified", "旧版"),
        (RULE + "第1条", "unverified", "数据库未收录，可能是部门规章"),
        ("《广东信访条例》第一条", "unverified", "未收录"),
    ]
    for text, expected, reason in cases:
        result = cli.check_text(text)
        check("LAW " + text, len(result) == 1 and result[0]["result"] == expected and reason in result[0]["reason"])
    versions = source.search("行政复议法实施条例")
    check("LAW 现行版优先且保留旧版", [r["gbrq"][:4] for r in versions] == ["2026", "2007"])
    db = Database()
    db.rows = [dict(db.rows[0], sxx=i, title=f"测试{i}法") for i in (4, 99)]
    results = cli.check_text("《测试4法》第1条及《测试99法》第1条", cli.Checker(source.LawSource(db)))
    check("LAW 未施行和未知效力不当作现行", [r["result"] for r in results] == ["unverified"] * 2)


def _check_version_and_pacing(check, tmp):
    db = Database()
    db.rows = [*db.rows, dict(title="测试条例", bbbs="changed", sxx=2, gbrq="2010-01-01"),
               dict(title="民法典", bbbs="successor", sxx=3)]
    db.docs["successor"] = ["第一条　测试数据。本法自2099年2月3日起施行。《合同法》同时废止。"]
    with patch.dict(os.environ, LAW_CACHE_DIR=str(tmp / "versions")):
        with patch.object(source, "_pace"):
            results = cli.check_text("《测试条例》第1条和《合同法》第十条", cli.Checker(source.LawSource(db)))
        check("LAW 仅有已修订版本", results[0]["result"] == "wrong" and "2010-01-01" in results[0]["reason"])
        check("LAW 从现行条文提取废止日期", "2099-02-03" in results[1]["reason"] and "民法典" in results[1]["reason"])
    with patch.dict(os.environ, LAW_CACHE_DIR=str(tmp / "clock")), \
         patch.object(source, "_last_request", 8), patch.object(source, "time") as clock:
        clock.monotonic.return_value = 8.25
        source._pace(20)
        check("LAW 请求间隔至少一秒", clock.sleep.call_args.args == (0.75,))


def _main(*args):
    out = io.StringIO()
    with redirect_stdout(out):
        rc = cli.main(args)
    return rc, out.getvalue()


def _check_cli(check, tmp):
    args = ["lookup", "--law", "劳动合同法", "--article", "38"]
    rc, out = _main(*args)
    check("LAW lookup 显示全文、效力、日期、来源", rc == 0 and all(v in out for v in (
        "中华人民共和国劳动合同法", "现行有效", "2012-12-28", "2013-07-01", "不需事先告知", source.BASE)))
    rc, out = _main(*args, "--json")
    check("LAW lookup JSON", rc == 0 and "劳动报酬" in json.loads(out)["text"])
    rc_pos, out_pos = _main("lookup", "劳动合同法", "38", "--json")
    check("LAW lookup positional law and article", rc_pos == 0 and "劳动报酬" in json.loads(out_pos)["text"])
    txt, md, docx, pdf = [tmp / ("law." + ext) for ext in ("txt", "md", "docx", "pdf")]
    txt.write_text(LAW + "第三十八条", encoding="utf-8")
    md.write_text(LAW + "第900条", encoding="utf-8")
    docx.write_bytes(_docx([LAW + "第46条"]))
    with pymupdf.open() as doc:
        doc.new_page().insert_text((72, 72), LAW + "第一条", fontname="china-s")
        doc.save(pdf)
    rc, out = _main("check", "--doc", str(txt), str(md), str(docx), str(pdf), "--json")
    check("LAW doc 多文件四种格式，发现错误返回 1", rc == 1
          and [r["result"] for r in json.loads(out)] == ["ok", "wrong", "ok", "ok"])
    txt.write_text(RULE + "第2条", encoding="utf-8")
    rc, out = _main("check", "--text-file", str(txt))
    check("LAW 未收录返回 0", rc == 0 and "未收录" in out)


def _check_cache(check, tmp):
    db = Database()
    client = source.LawSource(db)
    cache = tmp / "cache-test"
    with patch.dict(os.environ, LAW_CACHE_DIR=str(cache)):
        client.search("劳动合同法")
        client.text("v0-0")
        stamp = time.time() - 8 * 86400
        for path in cache.glob("*.json"):
            os.utime(path, (stamp, stamp))
        client.search("中华人民共和国劳动合同法")
        client.text("v0-0")
        check("LAW 检索七天过期、正文长期缓存", len(db.calls) == 4)
        for path in cache.glob("*.json"):
            path.write_text('{"bad":1}')
        client.search("劳动合同法")
        client.text("v0-0")
        check("LAW 缓存损坏后重新下载", len(db.calls) == 7)
    file = tmp / "not-a-dir"
    file.touch()
    with patch.dict(os.environ, LAW_CACHE_DIR=str(file)):
        check("LAW 无法写缓存仍可用", client.search("劳动合同法") and "劳动者" in client.text("v0-0"))


def _check_network(check, tmp, db):
    with patch.dict(os.environ, LAW_CACHE_DIR=str(tmp / "network")):
        with patch.object(db, "open", side_effect=TimeoutError) as request:
            rc, out = _main("lookup", "--law", "劳动合同法", "--article", "38", "--json")
            check("LAW 断网重试一次，返回 3", rc == 3 and request.call_count == 2
                  and json.loads(out)["result"] == "unverified")
        for response in (Response(source.BASE, b"", 302, "https://other.invalid/law"),
                         Response("https://other.invalid/", b"{}"), Response("http://flk.npc.gov.cn/", b"{}")):
            with patch.object(db, "open", return_value=response) as request:
                result = cli.check_text(LAW + "第一条")
                check("LAW 拒绝跨域或降级跳转", request.call_count == 1 and result[0]["result"] == "unverified")
        with patch.object(source, "LIMIT", 20):
            check("LAW 限制响应大小", cli.check_text(LAW + "第一条")[0]["result"] == "unverified")


def _create(store, payload, channel="hotline12345"):
    return store.create(channel=channel, target_label="示例", summary="测试",
                        payload=payload, gate_report={"passed": True})


def _check_cards(check, tmp, db):
    from advisor_ops import _prepare_output

    store = aps.ApprovalStore(tmp / "cards")
    before = len(db.calls)
    plain = _create(store, {"body": "普通正文"})
    check("LAW 无引用不发请求、不出提示", before == len(db.calls) and "law_check" not in plain)
    good = _create(store, {"fact_content": LAW + "第38条"}, "12315")
    check("LAW 全部核对无误时卡片不多说", good["law_check"]["details"][0]["result"] == "ok"
          and good["law_check"]["summary"] == "" and "《劳动合同法》" not in aps.format_telegram_card(dict(good, payload={})))
    payload = {"body_text": LAW + "第1条", "attachments": [str(tmp / "law.md")],
               "docs": [str(tmp / "law.docx")]}
    record = _create(store, payload)
    view = _prepare_output(store, aps.prepared_result(record), notify=False)
    summary = "《劳动合同法》第900条在官方文本里查不到，提交前最好改一下。"
    check("LAW 卡片、合并卡片、代理详情", summary in view["card_text"] and len(view["law_check"]["details"]) == 3
          and summary in aps.format_batch_telegram_card([good, record]) and "先别发确认卡" in view["law_hint"])
    check("LAW 载荷及哈希不变", record["payload"] == payload
          and record["payload_hash"] == aps.compute_payload_hash("hotline12345", payload))
    web = _create(store, {"field_values": {"正文": RULE + "第2条"}, "prefill_spec": {
        "steps": [{"action": "fill", "value": RULE + "第3条"}]}}, "web_portal")
    check("LAW 网页字段未收录", "在官方法规库里我没查到原文" in aps.format_telegram_card(web)
          and "另外" not in web["law_check"]["summary"])
    _check_sentences(check)
    with patch.object(cli.Checker, "check", side_effect=RuntimeError):
        record = _create(store, payload)
        check("LAW 核验异常不影响准备", record["status"] == "PENDING" and not record["law_check"]["wrong"])


def _check_sentences(check):
    from approval_law import _summary

    base = {"citation": "《合同法》第六十条", "title": "中华人民共和国合同法"}
    repealed = dict(base, result="wrong", status="已废止", reason="已废止", current={"title": "中华人民共和国民法典"})
    quote = dict(base, result="wrong", status="现行有效", reason="引文不符", quote="甲")
    old = dict(base, result="unverified", status="现行有效", reason="旧版", year="2007", published="2019-04-03")
    quiet = [dict(result="unverified", citation="(2024)示例1号", reason="案号", case_number=True),
             dict(base, result="unverified", reason="数据库查询失败", source_error=True)]
    say = [_summary([r])["summary"] for r in (repealed, quote, old)]
    check("LAW 每种问题一句大白话", "已经废止了，现在用的是《中华人民共和国民法典》" in say[0] and "对不上" in say[1]
          and "2007年的版本，现行的是2019年公布的" in say[2] and not any("处" in s or "核验：" in s for s in say))
    check("LAW 案号单独处理，查询失败提醒核对", "没核对完" in _summary(quiet)["summary"] and not _summary(quiet[:1])["summary"])
    check("LAW 多个问题先说最要紧的", _summary([old, repealed])["summary"]
          == say[0] + "还有别的引用需要核对，我可以一起帮你看。")
    text = "当事人一方不履行合同义务或者履行合同义务不符合约定的，应当承担违约责任。"
    words = cli.normalized_words(text)
    check("LAW 省略号引文按顺序核对", cli._quoted("当事人一方不履行合同义务……应当承担违约责任", words)
          and not cli._quoted("应当承担违约责任……当事人一方", words) and not cli._quoted("……", words))


def _prepare(*args):
    import advisor_ops

    out = io.StringIO()
    with patch.object(sys, "argv", ["advisor_ops.py", *args]), redirect_stdout(out):
        rc = advisor_ops.main()
    return rc, json.loads(out.getvalue())


def _check_entry_points(check, tmp):
    import advisor_ops as ops

    path = tmp / "submission.json"
    cases = [
        ("prepare", "womail", {"to": ["test@example.gov.cn"], "subject": "示例", "body": LAW + "第1条"}),
        ("prepare-web", "web_portal", {"agent_goal": "测试", "field_values": {"正文": LAW + "第1条"}}),
    ]
    for command, channel, payload in cases:
        path.write_text(json.dumps(payload))
        rc, view = _prepare(command, "--channel", channel, "--payload-json", str(path))
        check("LAW " + command, rc == 0 and view["law_check"]["details"][0]["result"] == "ok")
    issue = {"number": 11, "title": "示例商户价格欺诈", "body": "企业名称：示例商户\n核心事实：未明码标价，依据《劳动合同法》第九百条。"}
    config = {"enabled": True, "trial_until": "2099-01-01", "channels": ["12315"],
              "actions": ["samr_12315_report"], "max_per_day": 5}
    with patch.object(ops.l12315, "fetch_travel_issue", return_value=issue), \
         patch.object(policy, "load_policy", return_value=config), \
         patch.object(ops.ca.Consumer12315Adapter, "commit") as submit:
        rc, view = _prepare("prepare-lead-12315", "--issue", "11")
        check("LAW 线索正文与草稿只算一次，有误不自动提交", rc == 0 and view["status"] == "PENDING"
              and view["law_check"]["wrong"] == 1 and "法条" in view["autonomy"]["reason"] and not submit.called)


def _check_autonomy(check, tmp):
    store = aps.ApprovalStore(tmp / "auto")
    payload = {"action_class": "hotline_12345_complaint", "summary": "示例事项", "body_text": LAW + "第900条"}
    config = {"enabled": True, "trial_until": "2099-01-01", "channels": ["hotline12345"],
              "actions": [payload["action_class"]], "max_per_day": 5}
    calls = []
    wrong = _create(store, payload)
    aid = wrong["approval_id"]
    result = policy.maybe_auto_commit(aid, store, calls.append, policy=config)
    check("LAW B 级有误保留待批", not calls and not result["attempted"] and "法条" in result["reason"]
          and store.get(aid)["status"] == "PENDING")
    unknown = _create(store, dict(payload, body_text=RULE + "第3条"))
    check("LAW B 级仅未核对仍可提交", policy.evaluate(unknown, store, config)[0])
    release = threading.Event()
    original = cli.Checker.check

    def delayed(self, citation):
        if citation.article == "1":
            release.wait(2)
        return original(self, citation)

    with patch.object(approval_law, "BUDGET", 0.15), patch.object(cli.Checker, "check", delayed):
        started = time.monotonic()
        partial = _create(store, dict(payload, body_text=LAW + "第900条、第一条"))
        release.set()
        check("LAW 总时限保留已知错误，其余未核对", time.monotonic() - started < 1
              and [r["result"] for r in partial["law_check"]["details"]] == ["wrong", "unverified"])


def run_law_checks(check, tmp):
    db = Database()
    _check_version_and_pacing(check, tmp)
    with patch.dict(os.environ, LAW_CACHE_DIR=str(tmp / "law"), LEGAL_CASES_DIR=str(tmp)), \
         patch.object(source.law_rules, "lookup", side_effect=ImportError), \
         patch.object(source, "build_opener", return_value=db), patch.object(source, "_pace"):
        import law_review_checks
        law_review_checks.run(check, tmp, _main)
        _check_forms(check, db)
        _check_results(check)
        _check_cli(check, tmp)
        _check_cache(check, tmp)
        _check_network(check, tmp, db)
        _check_cards(check, tmp, db)
        _check_entry_points(check, tmp)
        _check_autonomy(check, tmp)
