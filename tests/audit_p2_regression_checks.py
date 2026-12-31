"""Regression checks for December 2026 P2 and P3 audit remediations."""
from __future__ import annotations

import datetime as dt
import io
import json
import os
import tempfile
import time
import urllib.error
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from adapters.base import PreSubmissionError
import ai_service_client as asc
import approval_dispatch as adisp
import approval_store as aps
import autonomy_policy as apol
import business_content as bc
import case_state as cs
import channel_adapters as ca
import gate_check as gc
import legal_lpr as lpr
import petition_closures as pclos
import quiet_messages as quiet
import session_manager as sm
import sync_ledger_to_case_state as slcs
import takeover_live as tlive
import watchdog_check as wd


def _make_docx_with_header(path: Path, body_text: str, header_text: str) -> None:
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{body_text}</w:t></w:r></w:p></w:body></w:document>"
    )
    hdr_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:p><w:r><w:t>{header_text}</w:t></w:r></w:p></w:hdr>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", doc_xml)
        zf.writestr("word/header1.xml", hdr_xml)


class _FakeHttpResp:
    def __init__(self, body_bytes: bytes, charset: str = "utf-8") -> None:
        self._buf = io.BytesIO(body_bytes)
        self.status = 200
        self.headers = SimpleNamespace(get_content_charset=lambda: charset)

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self) -> _FakeHttpResp:
        return self

    def __exit__(self, *_: object) -> None:
        return None


def run(check) -> None:
    root = Path(__file__).resolve().parent.parent

    # P2-1: NFKC + whitespace-stripped Tier-1 keyword detection & string recipient normalization
    hit_spaced = apol._contains_tier1_keyword(
        {"channel": "womail", "summary": "常规查询", "payload": {"body": "拟提交 撤 回 起 诉 申请"}}
    )
    hit_fw = apol._contains_tier1_keyword(
        {"channel": "womail", "summary": "常规查询", "payload": {"body": "转交１２３０９平台核查"}}
    )
    bf_str = bc.business_fields("womail", {"to": "a@example.gov.cn, B@example.gov.cn", "subject": "s", "body": "b"}, "", "s")
    bf_lst = bc.business_fields("womail", {"to": ["b@example.gov.cn", "a@example.gov.cn"], "subject": "s", "body": "b"}, "", "s")
    check(
        "AUDIT-P2-1 B级一档词拦截支持NFKC与空白折叠且womail字符串收件人归一化",
        hit_spaced == "撤回起诉" and hit_fw == "12309" and bf_str == bf_lst,
        f"hit_spaced={hit_spaced} hit_fw={hit_fw} bf_eq={bf_str == bf_lst}",
    )

    # P2-2: gate_check scans .docx headers, normalizes fullwidth digits, and blocks single-digit prefixes
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        hdr_docx = tmp / "补充说明.docx"
        _make_docx_with_header(hdr_docx, "正文合规无涉诉词。", "页眉含行政诉讼案号说明")
        ok_hdr, errs_hdr, _ = gc.evaluate_gates(channel="12389", docs=[hdr_docx], silent_litigation=True)

        fw_phone = "".join(chr(ord(c) + 0xFEE0) for c in ("138" + "0" * 8))
        anon_doc = tmp / "anon.txt"
        anon_doc.write_text(f"匿名举报内容，联系方式：{fw_phone}", encoding="utf-8")
        ok_fw, errs_fw, _ = gc.evaluate_gates(channel="12315", docs=[anon_doc], identity_mode="anonymous")

        single_digit_att = tmp / "1-证据材料.txt"
        single_digit_att.write_text("evidence", encoding="utf-8")
        ok_pre, errs_pre, _ = gc.evaluate_gates(channel="petition", attachments=[single_digit_att])
        check(
            "AUDIT-P2-2 gate_check覆盖docx页眉页脚、全角NFKC归一化及单数字前缀命名拦截",
            (not ok_hdr)
            and any("静默隔离" in e for e in errs_hdr)
            and (not ok_fw)
            and any("匿名模式拦截" in e for e in errs_fw)
            and (not ok_pre)
            and any("命名规范" in e for e in errs_pre)
            and {".js", ".service", ".toml"} <= gc.AUDIT_SCAN_SUFFIXES,
            f"errs_hdr={errs_hdr} errs_fw={errs_fw} errs_pre={errs_pre}",
        )

    # P2-3: Stale COMMITTING claim recovery, empty-summary isolation, and terminal cancel protection
    with tempfile.TemporaryDirectory() as td:
        store = aps.ApprovalStore(Path(td) / "apr")
        r1 = store.create(channel="womail", target_label="机关甲", summary="", payload={"body": "A"}, gate_report={"passed": True})
        store.mark_submitted(r1["approval_id"], {"ok": True})
        r2 = store.create(channel="womail", target_label="机关甲", summary="独立事项B", payload={"body": "B"}, gate_report={"passed": True})
        r3 = store.create(channel="womail", target_label="机关甲", summary="", payload={"body": "C"}, gate_report={"passed": True})
        cnt_r2 = store.count_same_payload_attempts("womail", exclude=r2["approval_id"])
        cnt_r3 = store.count_same_payload_attempts("womail", exclude=r3["approval_id"])

        rcancel = store.create(channel="womail", target_label="机关乙", summary="待取消", payload={"body": "X"}, gate_report={"passed": True})
        store.cancel(rcancel["approval_id"], "owner cancelled")
        cancel_guarded = False
        try:
            store.mark_submitted(rcancel["approval_id"], {"ok": True})
        except aps.ApprovalError:
            cancel_guarded = True

        rstale = store.create(channel="womail", target_label="机关丙", summary="超时占用", payload={"body": "Y"}, gate_report={"passed": True})
        store.approve(rstale["approval_id"], confirm_code=rstale["confirm_code"])
        store.claim_for_commit(rstale["approval_id"])
        rec_raw = json.loads(store._record_path(rstale["approval_id"]).read_text(encoding="utf-8"))
        rec_raw["claiming_pid"] = os.getpid()
        rec_raw["claiming_at"] = int(time.time()) - adisp.MAX_COMMITTING_SECONDS - 10
        store._write(rec_raw)
        recovered = adisp.recover_claim(store, rstale["approval_id"])
        check(
            "AUDIT-P2-3 超时COMMITTING自动恢复、空摘要不再通配误拦且已取消待批单拒覆写",
            cnt_r2 == 0 and cnt_r3 == 1 and cancel_guarded and recovered["status"] == "SUBMISSION_UNKNOWN",
            f"cnt_r2={cnt_r2} cnt_r3={cnt_r3} cancel_guarded={cancel_guarded} st={recovered['status']}",
        )

    # P2-4: AI client rejects non-HTTPS Gemini endpoint, decodes charset, and retries Gateway 401 once
    with tempfile.TemporaryDirectory() as td:
        cache_p = Path(td) / "gw_tok.json"
        cache_p.write_text(
            json.dumps(
                {
                    "url": "https://gw.example.invalid",
                    "caller_id": "legal-advisor-assistant",
                    "token": "stale_jwt",
                    "expires_at": int(time.time()) + 1800,
                }
            ),
            encoding="utf-8",
        )
        seen_auth: list[str] = []

        def _fake_open(req, timeout=15):
            url = req.full_url
            auth = req.headers.get("Authorization", "")
            if url.endswith("/v1/token/machine"):
                return _FakeHttpResp(json.dumps({"token": "fresh_jwt"}).encode("utf-8"))
            if url.endswith("/v1/quota"):
                return _FakeHttpResp(json.dumps({"monthly_budget_remaining_usd": 4.5, "sufficient": True}).encode("utf-8"))
            seen_auth.append(auth)
            if auth == "Bearer stale_jwt":
                raise urllib.error.HTTPError(url, 401, "Unauthorized", None, None)
            payload = {"choices": [{"message": {"content": '{"verdict":"ok"}'}}]}
            return _FakeHttpResp(json.dumps(payload).encode("gbk"), charset="gbk")

        gw_out = asc._call_gateway_chat_json(
            "check",
            {"type": "object"},
            env={
                "AI_GATEWAY_URL": "https://gw.example.invalid",
                "AI_GATEWAY_SECRET": "machine_secret",
                "AI_GATEWAY_TOKEN_CACHE_PATH": str(cache_p),
            },
            opener=_fake_open,
        )
        insecure_gemini = asc.call_gemini_direct_json(
            "hi",
            endpoint="http://insecure.example.invalid/v1",
            env={"GEMINI_API_KEY": "dummy_key"},
            opener=lambda *_a, **_k: _FakeHttpResp(b"{}"),
        )
        check(
            "AUDIT-P2-4 AI客户端401自动清缓存重签重试、遵循响应charset且硬拒HTTP明文Gemini端点",
            gw_out == {"verdict": "ok"}
            and seen_auth == ["Bearer stale_jwt", "Bearer fresh_jwt"]
            and insecure_gemini is None,
            f"gw_out={gw_out} seen_auth={seen_auth} insecure={insecure_gemini}",
        )

    # P2-6 & P2-7: 4th+ second_reader duty keeps valid_extra & petition blocks second commit on same day
    rows_4 = [
        {
            "status": "open",
            "who": "owner",
            "name": f"提交证据{i}",
            "title": f"示例案件{i}",
            "date": "2026-12-31",
            "due": "2026-12-31",
            "days_left": 1,
            "second_reader": True,
            "quote": "收到通知之日起3日内提交证据",
            "label": "提交证据",
        }
        for i in range(1, 5)
    ]
    batched_4 = quiet.batch(quiet.duty_lines(rows_4))
    parsed_empty_att = pclos.parse_detail(
        ["办理进度：", "办理时间：2026-12-29 已办结", "告知内容：", "办理相关附件：", "暂无附件", "点击下载"]
    )
    with tempfile.TemporaryDirectory() as td:
        pstore = aps.ApprovalStore(Path(td) / "pet")
        pad = ca.PetitionAdapter(approval_store=pstore)
        first = pstore.create(channel="petition", target_label="信访A", summary="A", payload={"target_organ": "甲局", "body_text": "正文"}, gate_report={"passed": True})
        pstore.mark_submitted(first["approval_id"], {"confirmed": True, "receipt_no": "XF2026123001"})
        prep_warned = pad.prepare({"target_organ": "乙局", "summary": "二次准备预警", "body_text": "依法反映某单位逾期未履行法定职责，请书面答复。"})
        has_prep_quota_warn = any("每日1件稀缺配额" in w for w in (pstore.get(prep_warned["approval_id"]).get("gate_report") or {}).get("warnings", []))
        second = pstore.create(channel="petition", target_label="信访B", summary="B", payload={"target_organ": "丙局", "body_text": "正文B"}, gate_report={"passed": True})
        pstore.auto_approve(second["approval_id"], policy="autonomy:B")
        quota_blocked = False
        try:
            pad.commit(second["approval_id"], submit_fn=lambda **_k: {"confirmed": True, "receipt_no": "XF2026123002"})
        except PreSubmissionError:
            quota_blocked = True
        check(
            "AUDIT-P2-6/7 第4条合并期限保留还有行、信访附件占位词过滤为blank_closure且同日二次预填告警/B级拦截",
            "还有" in batched_4
            and parsed_empty_att["blank_closure"] is True
            and not parsed_empty_att["reply_attachments"]
            and has_prep_quota_warn
            and quota_blocked,
            f"batched_4={batched_4!r} blank={parsed_empty_att['blank_closure']} warn={has_prep_quota_warn} quota_blocked={quota_blocked}",
        )

    # P2-9, P2-11, P2-12, P3-3, P2-13: LPR holiday quote rollover, multi-issue watchdog, ledger deadline upgrade, takeover TTL & CI/docs parity
    feb_2026_quote = lpr._quote_day(2026, 2)
    rates_before_holiday_quote = lpr._rates(
        [{"showDateCN": "2026-01-20", "1Y": "3.10", "5Y": "3.60"}],
        dt.date(2026, 1, 1),
        dt.date(2026, 2, 23),
        dt.date(2026, 2, 21),
    )
    multi_keys = wd._data_issues("ok；有提醒已迟发超过 15 分钟。; dropbox sync stale (120m > 90m)")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        with patch.dict(os.environ, {"LEGAL_CASES_DIR": str(tmp)}):
            cstore = cs.CaseStateStore(tmp / "cases")
            ledger_md = tmp / "案件总台账.md"
            ledger_md.write_text(
                "| 序号 | 类别 | 目录 | 事项摘要 | 状态 | 下一步 |\n"
                "| --- | --- | --- | --- | --- | --- |\n"
                "| 1 | 行政监督 | `测试目录` | 示例事项 | 在办 | 2027-01-15 前递交材料 |\n",
                encoding="utf-8",
            )
            slcs.sync_ledger_to_case_state(ledger_md, cstore)
            ledger_md.write_text(
                "| 序号 | 类别 | 目录 | 事项摘要 | 状态 | 下一步 |\n"
                "| --- | --- | --- | --- | --- | --- |\n"
                "| 1 | 行政监督 | `测试目录` | 示例事项 | 在办 | 2027-01-15 前补充递交完整书面核查材料并核对复函 |\n",
                encoding="utf-8",
            )
            slcs.sync_ledger_to_case_state(ledger_md, cstore)
            cid0 = cstore.list()[0]["case_id"]
            upgraded_name = cstore.get(cid0)["deadlines"][0]["name"]

    srv_custom_ttl = sm.EphemeralTakeoverServer(
        channel="test_ch",
        screenshot_fn=lambda: b"",
        click_fn=lambda *_: None,
        type_fn=lambda *_: None,
        is_authenticated_fn=lambda: False,
        ttl_seconds=45,
        use_quick_tunnel=False,
    )
    gd_chk = tlive.checker("https://ts.gdwsxf.gd.gov.cn/web/index", "petition_guangdong")
    gd_sso_allowed = gd_chk(SimpleNamespace(url="https://tyrz.gd.gov.cn/tif/sso/static/")) == "https://tyrz.gd.gov.cn"
    advisor_agents = (root / "advisor" / "AGENTS.md").read_text(encoding="utf-8")
    unit_wf = (root / ".github" / "workflows" / "unit-tests.yml").read_text(encoding="utf-8")
    deadman_js = (root / "cloudflare" / "deadman-worker" / "src" / "index.js").read_text(encoding="utf-8")
    check(
        "AUDIT-P2-9..13 LPR春节顺延报价日、Watchdog多故障并存、台账期限升级落盘、接管TTL/SSO校验及CI文档对齐",
        feb_2026_quote == dt.date(2026, 2, 24)
        and dt.date(2026, 1, 20) in rates_before_holiday_quote
        and set(multi_keys) == {"reminders", "sync"}
        and "补充递交完整书面核查材料" in upgraded_name
        and srv_custom_ttl.ttl_seconds == 45
        and gd_sso_allowed
        and "BypassSandbox" not in advisor_agents
        and "test_case_event_bus.py" in unit_wf
        and "sent ? true" in deadman_js,
        f"quote={feb_2026_quote} keys={multi_keys} dl={upgraded_name}",
    )
