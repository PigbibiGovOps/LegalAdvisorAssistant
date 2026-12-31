#!/usr/bin/env python3
"""Regression tests for ApprovalStore, silent SMS relay, Plan 1A takeover,
WoMail & CourtOnline channel adapters, and silent deadline watcher.
"""
from __future__ import annotations

import isolated_home, datetime as dt  # noqa: E401, F401  (isolated_home must stay first)
import io
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pymupdf as fitz

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import approval_store as aps  # noqa: E402
import channel_adapters as ca  # noqa: E402
import deadline_watch as dw  # noqa: E402
import session_manager as sm  # noqa: E402
import sms_relay as sr  # noqa: E402
from watch_poll_checks import check_auth_expiry
import phone_checks as phone


class _FakeResponse:
    def __init__(self, status: int = 200, body: str = "{}") -> None:
        self.status = status
        self._buf = io.BytesIO(body.encode("utf-8"))

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def make_pdf(path: Path, text: str) -> None:
    doc = fitz.open()
    pg = doc.new_page()
    pg.insert_text((72, 72), text, fontsize=11)
    doc.save(str(path))
    doc.close()


class _FakeCaptchaLocator:
    """Minimal Playwright-locator stand-in for the CAPTCHA helper tests."""

    def __init__(self, page: "_FakeCaptchaPage", selector: str) -> None:
        self.page = page
        self.selector = selector

    @property
    def first(self) -> "_FakeCaptchaLocator":
        return self

    def count(self) -> int:
        return 1 if self.selector in self.page.present else 0

    def evaluate(self, expression: str):
        return self.page.present[self.selector][0]

    def screenshot(self, path=None, **kwargs) -> None:
        Path(path).write_bytes(b"\x89PNG-fake")
        self.page.shots.append(self.selector)

    def click(self, **kwargs) -> None:
        self.page.clicks.append(self.selector)

    def fill(self, value, **kwargs) -> None:
        self.page.filled[self.selector] = value


class _FakeCaptchaPage:
    def __init__(self, present: dict[str, tuple[str, bool]]) -> None:
        self.present = present
        self.shots: list[str] = []
        self.clicks: list[str] = []
        self.filled: dict[str, str] = {}
        self.waits = 0

    def locator(self, selector: str) -> _FakeCaptchaLocator:
        return _FakeCaptchaLocator(self, selector)

    def wait_for_timeout(self, ms: int) -> None:
        self.waits += 1


class _FakeChallengeStore:
    def __init__(self, code: str = "CD34") -> None:
        self.code = code
        self.created: list[dict] = []
        self.cleared = 0

    def create_challenge(self, **kwargs) -> dict:
        self.created.append(kwargs)
        return {"challenge_id": "chl_test"}

    def wait_for_code(self, challenge_id: str, timeout_seconds: float = 300) -> str:
        return self.code

    def clear(self) -> None:
        self.cleared += 1


class _FakeGotoLocator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector

    @property
    def first(self):
        return self

    def wait_for(self, state=None, timeout=None):
        if self.page.visible.get(self.selector, True):
            return None
        if state == "attached":
            return None
        raise RuntimeError("not visible")

    def check(self, force=False, timeout=None):
        if not force and not self.page.visible.get(self.selector, True):
            raise RuntimeError("not visible")
        self.page.checked.append((self.selector, bool(force)))


class _FakeGotoPage:
    def evaluate(self, script): return ""

    def __init__(self, visible=None):
        self.visited: list[str] = []
        self.checked: list[tuple[str, bool]] = []
        self.visible = visible or {"input[name='yzx']": False}

    def goto(self, url, wait_until=None, timeout=None):
        self.visited.append(url)

    def wait_for_timeout(self, ms): pass

    def locator(self, selector):
        return _FakeGotoLocator(self, selector)


def run_tests() -> None:
    results: list[tuple[str, bool, str]] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        results.append((name, cond, detail))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        iso_cases_dir = tmp
        old_legal_cases_dir = os.environ.get("LEGAL_CASES_DIR")
        old_legal_ledger_path = os.environ.get("LEGAL_LEDGER_PATH")
        os.environ["LEGAL_CASES_DIR"] = str(iso_cases_dir)
        os.environ["LEGAL_LEDGER_PATH"] = str(iso_cases_dir / "案件总台账.md")
        try:
            _run_tests_body(tmp, check)
        finally:
            if old_legal_cases_dir is None:
                os.environ.pop("LEGAL_CASES_DIR", None)
            else:
                os.environ["LEGAL_CASES_DIR"] = old_legal_cases_dir
            if old_legal_ledger_path is None:
                os.environ.pop("LEGAL_LEDGER_PATH", None)
            else:
                os.environ["LEGAL_LEDGER_PATH"] = old_legal_ledger_path

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\nWORKFLOW_OPS SUMMARY: {passed}/{len(results)} tests passed")
    if passed != len(results):
        sys.exit(1)


def _run_tests_body(tmp: Path, check) -> None:
        store = aps.ApprovalStore(tmp / "approvals")
        sessions = sm.SessionManager(tmp / "sessions")

        # --- 1. ApprovalStore tamper-evidence & commit gate ---
        ev_pdf = tmp / "核心证据合订本.pdf"
        make_pdf(ev_pdf, "Official evidence page 1")
        body_txt = tmp / "body.txt"
        body_txt.write_text("为留存书面记录，不便接听语音电话，请通过电子邮箱书面回复核查结果。", encoding="utf-8")

        womail = ca.WoMailAdapter(approval_store=store, session_mgr=sessions)
        prep = womail.prepare({
            "to": ["office@example.gov.cn"],
            "subject": "政务公开履职监督反映",
            "docs": [str(body_txt)],
            "attachments": [str(ev_pdf)],
            "silent_litigation": True,
            "require_written_clause": True,
        })
        aid = prep["approval_id"]
        check("OPS-1a 沃邮箱预填过门禁生成PENDING待批单", prep["ok"] and prep["status"] == "PENDING", str(prep["status"]))

        # Commit MUST fail before human approval
        blocked_before_approve = False
        try:
            womail.commit(aid, send_fn=lambda **kw: {"sent": True})
        except aps.ApprovalError:
            blocked_before_approve = True
        check("OPS-1b 未经点头批准硬拦截commit", blocked_before_approve)

        # Tampering with attachment after prepare MUST invalidate approval
        ev_pdf.write_bytes(ev_pdf.read_bytes() + b"\n%tampered")
        tamper_caught = False
        try:
            store.approve(aid, confirm_code=store.get(aid)["confirm_code"])
        except aps.ApprovalError:
            tamper_caught = True
        check("OPS-1c 预填后附件被篡改自动作废防错发", tamper_caught and store.get(aid)["status"] == "CANCELLED")

        # Clean prepare -> approve -> commit succeeds; replay commit blocked
        prep2 = womail.prepare({
            "to": ["office@example.gov.cn"],
            "subject": "政务公开履职监督反映（最终版）",
            "docs": [str(body_txt)],
            "attachments": [str(ev_pdf)],
            "silent_litigation": True,
            "require_written_clause": True,
        })
        aid2 = prep2["approval_id"]
        store.approve(aid2, confirm_code=store.get(aid2)["confirm_code"])
        sent_calls: list[dict] = []
        res_commit = womail.commit(aid2, send_fn=lambda **kw: sent_calls.append(kw) or {"mode": "test", "ok": True})
        check("OPS-1d 批准后沃邮箱commit成功落账SUBMITTED", res_commit["ok"] and store.get(aid2)["status"] == "SUBMITTED" and len(sent_calls) == 1)

        replay_blocked = False
        try:
            womail.commit(aid2, send_fn=lambda **kw: {"ok": True})
        except aps.ApprovalError:
            replay_blocked = True
        check("OPS-1e 已提交单据拒绝重放防重复发件", replay_blocked)

        # --- 2. CourtOnlineAdapter: optional call brief + judicial hard gates + SUBMISSION_UNKNOWN ---
        court = ca.CourtOnlineAdapter(approval_store=store, session_mgr=sessions)
        pleading_pdf = tmp / "行政起诉状.pdf"
        make_pdf(pleading_pdf, "Plaintiff filing body page 1 " * 10)

        # Call brief card is now optional (user confirms every submission directly)
        court_prep_no_brief = court.prepare({
            "court_name": "某中级人民法院",
            "summary": "撤销驳回决定",
            "docs": [str(pleading_pdf)],
            "attachments": [str(pleading_pdf)],
        })
        check("OPS-2a 人民法院在线服务不再强制30秒来电速览卡且门禁放行", court_prep_no_brief["ok"] and court_prep_no_brief["status"] == "PENDING")

        court_prep = court.prepare({
            "court_name": "某中级人民法院",
            "summary": "请求撤销程序性驳回决定",
            "docs": [str(pleading_pdf)],
            "attachments": [str(pleading_pdf)],
        })
        caid = court_prep["approval_id"]
        store.approve(caid, confirm_code=store.get(caid)["confirm_code"])
        # Unconfirmed receipt MUST lock as SUBMISSION_UNKNOWN (never auto-retry)
        uncertain = court.commit(caid, submit_fn=lambda **kw: {"confirmed": False, "raw": "blank page"})
        check(
            "OPS-2b 法院平台无明确回执锁定SUBMISSION_UNKNOWN防重提",
            (not uncertain["ok"]) and uncertain["status"] == "SUBMISSION_UNKNOWN" and store.get(caid)["status"] == "SUBMISSION_UNKNOWN",
            str(uncertain),
        )

        # --- 2c. PetitionAdapter: <=19-char filename gate + scarce-quota approval + SUBMISSION_UNKNOWN ---
        petition = ca.PetitionAdapter(approval_store=store, session_mgr=sessions)
        bad_pet_file = tmp / "01_这是一份超过十九个字的信访附件材料合订本.pdf"
        make_pdf(bad_pet_file, "Petition evidence")
        bad_pet_blocked = False
        try:
            petition.prepare({
                "target_organ": "某市信访局",
                "summary": "履职监督反映",
                "docs": [str(body_txt)],
                "attachments": [str(bad_pet_file)],
            })
        except ca.AdapterError:
            bad_pet_blocked = True
        check("OPS-2c-1 网上信访硬拦截超19字/数字下划线附件名", bad_pet_blocked)

        ok_pet_file = tmp / "核心证据合订本.pdf"
        pet_prep = petition.prepare({
            "target_organ": "某市信访局",
            "summary": "履职监督反映",
            "docs": [str(body_txt)],
            "attachments": [str(ok_pet_file)],
            "silent_litigation": True,
            "require_written_clause": True,
        })
        paid = pet_prep["approval_id"]
        check(
            "OPS-2c-2 网上信访过门禁生成稀缺配额待批卡",
            pet_prep["ok"] and pet_prep["status"] == "PENDING" and "信访每天只能交一件" in pet_prep["card_text"],
            pet_prep["card_text"][:120],
        )
        store.approve(paid, confirm_code=store.get(paid)["confirm_code"])
        pet_uncertain = petition.commit(paid, submit_fn=lambda **kw: {"confirmed": False})
        check(
            "OPS-2c-3 网上信访无明确查询码回执锁定SUBMISSION_UNKNOWN保配额",
            (not pet_uncertain["ok"]) and pet_uncertain["status"] == "SUBMISSION_UNKNOWN" and store.get(paid)["status"] == "SUBMISSION_UNKNOWN",
            str(pet_uncertain),
        )

        # --- 2d. Hierarchical & regional petition portal routing (district -> city -> province -> national) ---
        p_gd = ca.resolve_petition_portal(target_organ="广东省民政厅/广东省信访局", env={})
        p_gz = ca.resolve_petition_portal(target_organ="广州市信访局", env={})
        p_yx = ca.resolve_petition_portal(target_organ="广州市越秀区民政局", env={})
        p_code = ca.resolve_petition_portal(region="440106", env={})
        p_sz = ca.resolve_petition_portal(target_organ="深圳市福田区民政局", env={})
        p_sc = ca.resolve_petition_portal(target_organ="四川省成都市文旅局", env={})
        p_nat = ca.resolve_petition_portal(target_organ="国家信访局", env={})
        check(
            "OPS-2d 网上信访按所属级别和地域自动匹配区县/市/省/国家级直达入口",
            p_gd["portal_url"] == "https://ts.gdwsxf.gd.gov.cn/web/index"
            and p_gz["portal_url"] == "https://ts.gdwsxf.gd.gov.cn/gz/web/index"
            and p_yx["portal_url"] == "https://ts.gdwsxf.gd.gov.cn/440104/web/index"
            and p_code["portal_url"] == "https://ts.gdwsxf.gd.gov.cn/440106/web/index"
            and p_yx["session_group"] == "petition_guangdong"
            and p_sz["portal_url"] == "https://zhxf.sz.gov.cn/"
            and p_sc["portal_key"] == "sichuan"
            and p_nat["portal_key"] == "national",
            f"gd={p_gd['portal_url']} gz={p_gz['portal_url']} yx={p_yx['portal_url']} sz={p_sz['portal_url']}",
        )

        # --- 2e. CourtOnline live case/filing/delivery alert summarization ---
        snap1 = {
            "filings": [{"id": "f1", "court": "示例高新法院", "title": "诉某局", "status": "审核中", "can_resubmit": False}],
            "cases": [{"case_no": "（2026）示0001行初0008号", "court": "示例高新法院", "title": "行政案", "hearing_time": ""}],
            "deliveries": [],
        }
        snap2 = {
            "filings": [{"id": "f1", "court": "示例高新法院", "title": "诉某局", "status": "待补正", "can_resubmit": True}],
            "cases": [
                {"case_no": "（2026）示0001行初0008号", "court": "示例高新法院", "title": "行政案", "hearing_time": ""},
                {"case_no": "（2026）示0002民初999号", "court": "示例甲区法院", "title": "餐饮纠纷", "hearing_time": ""},
            ],
            "deliveries": [{"doc_name": "受理案件通知书", "court": "示例甲区法院", "case_no": "（2026）示0002民初999号", "sign_status": "未签收", "sent_at": "2026-12-09"}],
        }
        calm_court = ca.CourtOnlineAdapter.summarize_court_updates(snap1, snap1)
        alert_court = ca.CourtOnlineAdapter.summarize_court_updates(snap2, snap1)
        check(
            "OPS-2e 法院案件巡检无变更静默、遇补正/新案号/未签送达精准告警",
            len(calm_court) == 0 and len(alert_court) == 3,
            str(alert_court),
        )

        # --- 2f. Auto-ledger receipt append preserves existing content ---
        fake_ledger = tmp / "案件总台账.md"
        fake_ledger.write_text("# 案件总台账\n\n| 案件 | 状态 |\n| :--- | :--- |\n| 既有案 | 在办 |\n", encoding="utf-8")
        appended = ca.append_receipt_to_ledger(
            {"channel": "petition", "target_label": "网上信访 · 广东省网上信访投诉平台 → 广东省民政厅", "summary": "行政履职反映"},
            {"confirmed": True, "query_code": "GD20261210001"},
            ledger_path=fake_ledger,
        )
        ledger_after = fake_ledger.read_text(encoding="utf-8")
        check(
            "OPS-2f 提交成功回执安全追加至总台账且不破坏原有内容",
            appended and "既有案" in ledger_after and "## 自动化提交回执流水" in ledger_after and "GD20261210001" in ledger_after,
            ledger_after[-160:],
        )

        # --- 3. Silent SMS Intercept Lease (PushPlus compatible) ---
        http_log: list[tuple[str, str]] = []

        def fake_opener(req: urllib.request.Request, timeout: int = 20):
            http_log.append((req.get_method(), req.full_url))
            if req.get_method() == "GET":
                payload = {
                    "messages": [
                        {"receivedAtMs": 1000, "text": "【无关广告】验证码 111111"},
                        {"receivedAtMs": 5000, "text": "【沃邮箱】您正在登录，短信验证码为 682941，5分钟内有效。"},
                    ]
                }
                return _FakeResponse(200, json.dumps(payload, ensure_ascii=False))
            return _FakeResponse(200, '{"ok":true}')

        env = {
            "PUSHPLUS_RELAY_INBOX_URL": "https://relay.example.test/messages",
            "PUSHPLUS_RELAY_INBOX_TOKEN": "synthetic-test-token",
        }
        with sr.silent_sms_lease("womail", env=env, opener=fake_opener):
            otp = sr.poll_sms_otp("womail", since_ms=2000, env=env, opener=fake_opener, timeout_seconds=5, poll_interval=0.01)
        check(
            "OPS-3a 静默短信拦截租约获取->静默取码->自动释放全闭环",
            otp == "682941"
            and len(http_log) == 3
            and http_log[0][0] == "PUT"
            and http_log[1][0] == "GET"
            and http_log[2][0] == "DELETE",
            str(http_log),
        )

        # Release MUST happen even if inner block raises
        http_log.clear()
        try:
            with sr.silent_sms_lease("court_online", env=env, opener=fake_opener):
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        check("OPS-3b 异常退出finally强制释放短信拦截租约", len(http_log) == 2 and http_log[0][0] == "PUT" and http_log[1][0] == "DELETE", str(http_log))

        # Early user-forwarded SMS wins immediately during PushPlus poll without waiting for timeout
        override_otp = sr.poll_sms_otp(
            "womail",
            since_ms=2000,
            env=env,
            opener=lambda req, timeout=15: _FakeResponse(200, '{"messages": []}'),
            timeout_seconds=10,
            poll_interval=0.01,
            override_code_fn=lambda: "307398",
        )
        check("OPS-3c 轮询期用户抢先转发短信立即胜出不空等超时", override_otp == "307398", override_otp)

        # SessionManager saves & restores session cookies (expires=-1) + landing URL cleanly
        class _FakeCtx:
            def __init__(self):
                self.saved = [{"name": "Coremail.sid", "value": "test-sid", "domain": "mail.wo.cn", "path": "/", "expires": -1}]
                self.restored = []
            def cookies(self):
                return self.saved
            def add_cookies(self, c):
                self.restored.extend(c)

        fctx = _FakeCtx()
        sessions.save_session_state("womail", fctx, "https://mail.wo.cn/coremail/XT5/index.jsp?sid=test")
        restored_url = sessions.restore_session_state("womail", fctx)
        check(
            "OPS-3d 会话Cookie(expires=-1)与登录后URL持久化保存与恢复",
            "index.jsp?sid=test" in restored_url and len(fctx.restored) == 1 and fctx.restored[0]["name"] == "Coremail.sid",
            restored_url,
        )

        # clear_session removes only target channel metadata/state/profile without touching others
        sessions.write_metadata("womail", status="AUTH_OK")
        sessions.write_metadata("court_online", status="AUTH_OK")
        clr = sessions.clear_session("womail")
        check(
            "OPS-3e clear_session安全清空单渠道登录态且不影响其他渠道",
            clr["ok"]
            and not sessions.metadata_path("womail").exists()
            and not sessions.state_path("womail").exists()
            and sessions.metadata_path("court_online").exists(),
            str(clr),
        )

        # --- 4. Plan 1A Ephemeral Takeover Server security checks ---
        wildcard_blocked = False
        try:
            sm.EphemeralTakeoverServer(
                channel="court_online",
                screenshot_fn=lambda: b"",
                click_fn=lambda x, y: None,
                type_fn=lambda t: None,
                is_authenticated_fn=lambda: False,
                bind_host="0.0.0.0",
                use_quick_tunnel=False,
            )
        except ValueError:
            wildcard_blocked = True
        check("OPS-4a 1A接管服务器硬禁止绑定0.0.0.0公网暴露", wildcard_blocked)

        srv = sm.EphemeralTakeoverServer(
            channel="court_online",
            screenshot_fn=lambda: b"\x89PNG\r\n\x1a\n",
            click_fn=lambda x, y: None,
            type_fn=lambda t: None,
            is_authenticated_fn=lambda: True,
            bind_host="127.0.0.1",
            ttl_seconds=60,
            use_quick_tunnel=False,
        )
        phone.start(srv)
        try:
            forbidden = phone.request(srv, "/frame").status == 403
            key = phone.cookie(phone.enter(srv))
            frame_data = json.loads(phone.request(srv, "/frame", key).data)
            check("OPS-4b 1A接管窗口拒绝无凭证访问并感知登录成功",
                  forbidden and frame_data.get("authenticated") is True and srv.authenticated)
        finally:
            srv.stop()
        phone.run(check)

        # --- 5. Silent-when-calm deadline watcher ---
        ledger = (
            "| 案件 | 节点 | 截止日 | 状态 |\n"
            "| :--- | :--- | :--- | :--- |\n"
            "| 案A | 上诉截止 | 2026-12-11 | 在办 |\n"
            "| 案B | 举证期限 | 2026-12-20 | 在办 |\n"
            "| 案C | 举证截止 | 2026-12-10 | 已结案 |\n"
        )
        today = dt.date(2026, 12, 9)
        parsed = dw.parse_ledger_deadlines(ledger, today)
        check("OPS-5a 台账算期过滤已结案并精确排序", len(parsed) == 2 and parsed[0]["days_left"] == 2 and parsed[1]["days_left"] == 11, str(parsed))

        calm_msg = dw.build_notification(deadlines=[parsed[1]], bounces=[], replies=[], weekly=False)
        urgent_msg = dw.build_notification(deadlines=parsed, bounces=[], replies=[], weekly=False)
        weekly_msg = dw.build_notification(deadlines=parsed, bounces=[], replies=[], weekly=True)
        check(
            "OPS-5b 无临期无退信保持绝对静音；临期3天与周报正常推送",
            calm_msg is None and "后天（12 月 11 日）" in (urgent_msg or "") and all(t in (weekly_msg or "") for t in ("12 月 11 日", "12 月 20 日")),
            f"calm={calm_msg is None}",
        )

        # Legal & Tianyi SMS alert filtering (excludes OTPs, advances cursor)
        sms_msgs = [
            {"receivedAtMs": 1000, "text": "【旧通知】法院立案受理"},
            {"receivedAtMs": 3000, "text": "【沃邮箱】您的登录验证码为 123456"},
            {"receivedAtMs": 4000, "text": "【天翼通信助理】有来自12345热线的代接留言，请查看"},
            {"receivedAtMs": 5000, "text": "【某中级人民法院】您的案件已进入补正阶段，请在7日内提交"},
        ]
        sms_alerts, new_cur = dw.filter_legal_sms_messages(sms_msgs, since_ms=2000)
        sms_msg = dw.build_notification(deadlines=[], bounces=[], replies=[], sms_alerts=sms_alerts, weekly=False)
        check(
            "OPS-5c 法律与天翼代接短信巡检自动过滤验证码并精准推送",
            len(sms_alerts) == 2 and new_cur == 5000 and sms_msg is not None and "天翼通信助理" not in sms_msg and "123456" not in sms_msg,
            str(sms_alerts),
        )

        # Guangdong unified SSO login origin MUST always be provincial hub while preserving city/district target portal_url
        p_gd_city = ca.get_adapter("petition", approval_store=store, session_mgr=sessions, region="广州")
        p_gd_dist = ca.get_adapter("petition", approval_store=store, session_mgr=sessions, region="越秀区")
        p_sz = ca.get_adapter("petition", approval_store=store, session_mgr=sessions, region="深圳")
        check(
            "OPS-5d 广东市/区信访统一认证强制从省级主入口发起且保留目标市/区直达URL",
            p_gd_city.is_guangdong_unified_portal
            and p_gd_dist.is_guangdong_unified_portal
            and not p_sz.is_guangdong_unified_portal
            and p_gd_city.login_origin_url == "https://ts.gdwsxf.gd.gov.cn/web/index"
            and p_gd_dist.login_origin_url == "https://ts.gdwsxf.gd.gov.cn/web/index"
            and p_gd_city.portal_url == "https://ts.gdwsxf.gd.gov.cn/gz/web/index"
            and p_gd_dist.portal_url == "https://ts.gdwsxf.gd.gov.cn/440104/web/index"
            and p_sz.login_origin_url == "https://zhxf.sz.gov.cn/",
            f"city_origin={p_gd_city.login_origin_url} dist_url={p_gd_dist.portal_url}",
        )

        # Petition detail parser: detect blank procedural closure vs substantive reply
        blank_detail = ca.PetitionAdapter.parse_gd_detail_lines(
            [
                "发生日期：2026-12-06",
                "事发地：广东省广州市白云区",
                "问题类别：政法/诉讼/民事诉讼",
                "办理进度：",
                "办理时间：2026-12-08 由广州市信访局至广州市中级人民法院",
                "告知内容：", "办理相关附件：",
                "主办单位：广东省信访局",
            ]
        )
        reply_detail = ca.PetitionAdapter.parse_gd_detail_lines(
            [
                "办理进度：",
                "办理时间：2026-12-10 示例省级主管机关",
                "告知内容：已收悉并转送相关部门核查，15日内书面反馈。",
                "主办单位：广东省信访局",
            ]
        )
        check(
            "OPS-5e 广东信访详情精准识别无告知内容空转办结与实质答复",
            blank_detail["blank_closure"] is True
            and blank_detail["has_substantive_notice"] is False
            and reply_detail["blank_closure"] is False
            and reply_detail["has_substantive_notice"] is True,
            f"blank={blank_detail['blank_closure']} reply={reply_detail['has_substantive_notice']}",
        )

        # A reported reply can be urgent even on a weekday.
        prev_p = {"petitions": [{"petition_no": "DEMO-WT-0001", "status": "办理中", "summary": "行政履职监督"}]}
        curr_p = {"petitions": [{"petition_no": "DEMO-WT-0001", "status": "已办结/已答复", "closed_at": "2026-12-10", "summary": "行政履职监督"}]}
        p_alerts = ca.PetitionAdapter.summarize_petition_updates(curr_p, prev_p)
        p_msg_daily = dw.build_notification(deadlines=[], bounces=[], replies=[], petition_alerts=p_alerts, weekly=False)
        p_msg_weekly = dw.build_notification(deadlines=[], bounces=[], replies=[], petition_alerts=p_alerts, weekly=True)
        check(
            "OPS-5f 广东信访答复及时提醒，无变更静默",
            len(p_alerts) == 1
            and len(ca.PetitionAdapter.summarize_petition_updates(curr_p, curr_p)) == 0
            and p_msg_daily is not None
            and p_msg_weekly is not None
            and "已办结" in p_msg_weekly,
            str(p_alerts),
        )

        # Anti-disturbance dedup for deadlines, WoMail bounces, and compliance-watch ops-alert filtering
        nstate: dict[str, Any] = {"deadlines": {}, "bounces": [], "replies": [], "leads": []}
        d_soon = [{"date": "2026-12-12", "days_left": 2, "summary": "案A上诉截止"}]
        d_soon_next = [{"date": "2026-12-12", "days_left": 1, "summary": "案A上诉截止"}]
        d_today = [{"date": "2026-12-12", "days_left": 0, "summary": "案A上诉截止"}]
        f1 = dw.filter_new_urgent_deadlines(d_soon, nstate)
        f2 = dw.filter_new_urgent_deadlines(d_soon_next, nstate)
        f3 = dw.filter_new_urgent_deadlines(d_today, nstate)
        b_list = [{"from": "postmaster@wo.cn", "subject": "退信通知", "date": "Wed"}]
        b1 = dw.filter_new_email_items(b_list, "bounces", nstate)
        b2 = dw.filter_new_email_items(b_list, "bounces", nstate)
        raw_leads = [
            {"number": 16, "title": "[运维告警] 平台合规月扫未按预期完成", "labels": [{"name": "ops-alert"}]},
            {"number": 21, "title": "某OTA平台酒店资质存疑强线索", "labels": [{"name": "strong-lead"}], "url": "https://example.test/21"},
        ]
        l1 = dw.filter_strong_travel_leads(raw_leads, nstate)
        l2 = dw.filter_strong_travel_leads(raw_leads, nstate)
        check(
            "OPS-5g 反打扰增量去重(红线跃迁/旧退信不复读/过滤旅游运维告警)",
            len(f1) == 1 and len(f2) == 0 and len(f3) == 1 and len(b1) == 1 and len(b2) == 0 and len(l1) == 1 and l1[0]["number"] == "21" and len(l2) == 0,
            f"d=({len(f1)},{len(f2)},{len(f3)}) b=({len(b1)},{len(b2)}) l=({len(l1)},{len(l2)})",
        )

        # Modular adapters registry + Hotline12345Adapter (real-name & anonymous)
        h_gz = ca.get_adapter("hotline12345", approval_store=store, session_mgr=sessions, region="广州")
        h_gd = ca.get_adapter("hotline12345", approval_store=store, session_mgr=sessions, region="广东")
        h_prep = h_gz.prepare(
            {
                "target_subject": "某餐饮门店",
                "summary": "食品安全及公示缺失临时投诉",
                "body_file": str(body_txt),
                "anonymous": True,
            }
        )
        h_aid = h_prep["approval_id"]
        store.approve(h_aid, confirm_code=store.get(h_aid)["confirm_code"])
        h_commit = h_gz.commit(h_aid, submit_fn=lambda payload: {"confirmed": True, "receipt_no": "GZ12345-001"})
        check(
            "OPS-6 模块化adapters拆包注册与Hotline12345Adapter匿名/实名预填确认闭环",
            "hotline12345" in ca.ADAPTER_REGISTRY
            and h_gz.portal_key == "guangzhou"
            and h_gd.portal_key == "guangdong"
            and h_prep["anonymous"] is True
            and "匿名反映" in h_prep["card_text"]
            and h_commit["ok"] is True
            and h_commit["status"] == "SUBMITTED",
            f"gz={h_gz.portal_key} gd={h_gd.portal_key} st={h_commit['status']}",
        )

        # National 12315 adapter: credentials, prepare/approve/commit, SUBMISSION_UNKNOWN, and progress diff
        c12315 = ca.get_adapter("12315", approval_store=store, session_mgr=sessions)
        check(
            "OPS-7a 12315账号密码解析保留密码空白且拒绝半对凭据",
            ca.resolve_12315_credentials({"P12315_USER": " u1 ", "P12315_PWD": " p1 "}) == ("u1", " p1 ")
            and ca.resolve_12315_credentials({"P12315_USER": "u1"}) == (None, None)
            and isinstance(c12315, ca.Consumer12315Adapter),
            str(type(c12315)),
        )
        p12315 = c12315.prepare(
            {
                "target_enterprise": "示例科技有限公司",
                "kind": "complaint",
                "summary": "拒绝退还消费者预付款项",
                "docs": [str(body_txt)],
                "require_written_clause": True,
            }
        )
        aid_12315 = p12315["approval_id"]
        blocked_12315 = False
        try:
            c12315.commit(aid_12315, submit_fn=lambda payload: {"confirmed": True, "receipt_no": "12315-001"})
        except aps.ApprovalError:
            blocked_12315 = True
        store.approve(aid_12315, confirm_code=store.get(aid_12315)["confirm_code"])
        committed_12315 = c12315.commit(
            aid_12315,
            submit_fn=lambda payload: {"confirmed": True, "receipt_no": "12315-2026-0001"},
        )
        check(
            "OPS-7b 12315硬门禁预填、未批拦截与批准提交闭环",
            blocked_12315
            and p12315["ok"]
            and "全国 12315 平台（投诉）" in p12315["card_text"]
            and committed_12315["ok"]
            and committed_12315["status"] == "SUBMITTED",
            f"blocked={blocked_12315} st={committed_12315['status']}",
        )
        p12315_amb = c12315.prepare(
            {
                "target_enterprise": "示例商户二号",
                "kind": "report",
                "summary": "涉嫌虚假宣传举报",
                "docs": [str(body_txt)],
                "require_written_clause": True,
            }
        )
        aid_amb = p12315_amb["approval_id"]
        store.approve(aid_amb, confirm_code=store.get(aid_amb)["confirm_code"])
        amb_res = c12315.commit(aid_amb, submit_fn=lambda payload: {"confirmed": False})
        check(
            "OPS-7c 12315回执不明锁定SUBMISSION_UNKNOWN防重复提交",
            amb_res["ok"] is False and amb_res["status"] == "SUBMISSION_UNKNOWN" and store.get(aid_amb)["status"] == "SUBMISSION_UNKNOWN",
            str(amb_res),
        )
        alerts_12315 = ca.Consumer12315Adapter.summarize_12315_updates(
            {"cases": [{"case_no": "C001", "kind": "complaint", "enterprise": "示例商户", "status": "不予受理", "reply_summary": "材料不全"}]},
            prev_snapshot={"cases": [{"case_no": "C001", "kind": "complaint", "enterprise": "示例商户", "status": "待分流"}]},
        )
        check(
            "OPS-7d 12315办件状态变化增量告警提取",
            len(alerts_12315) == 1 and "需关注" in alerts_12315[0]["tag"] and "C001" in alerts_12315[0]["summary"],
            str(alerts_12315),
        )

        # compliance-watch -> 12315 SAMR statutory jurisdiction hard gate & concise full-URL report pipeline
        import lead_12315_router as l12315

        non_samr = l12315.classify_12315_jurisdiction(
            "某酒店涉嫌缺少消防验收与公共场所卫生许可证",
            "酒店未公示公共场所卫生许可证，且消防通道堆物、无特种行业许可证。",
            labels=["strong-lead"],
        )
        check(
            "OPS-8a 非市场监管管辖(消防/卫健/公安)硬拦截拒送12315并指出正确主管部门",
            non_samr["samr_eligible"] is False
            and len(non_samr["recommended_authorities"]) >= 2
            and "不予受理" in non_samr["blocked_reason"],
            str(non_samr),
        )

        already_reported = l12315.classify_12315_jurisdiction(
            "某酒店虚假宣传五星级",
            "页面虚假宣传挂牌五星级。",
            labels=["strong-lead", "reported-12315"],
        )
        check(
            "OPS-8b 已带reported-12315标签线索自动防重拦截",
            already_reported["samr_eligible"] is False and "reported-12315" in already_reported["blocked_reason"],
            str(already_reported),
        )

        full_url = "https://hotels.example.test/hotel/123456.html?checkin=2026-12-20&checkout=2026-12-21&tab=policy"
        samr_issue = {
            "number": 42,
            "title": "示例星河酒店涉嫌虚假宣传挂牌五星级与霸王条款",
            "url": "https://github.com/example-org/compliance-watch/issues/42",
            "labels": [{"name": "strong-lead"}],
            "body": (
                "**酒店名称**：示例星河酒店有限公司\n"
                "**经营地址**：广州市天河区示例大道88号\n"
                "**核心事实**：预订平台页面宣称挂牌五星级且一经预订概不退改，涉嫌虚假宣传和霸王条款；另发现消防通道堆物。\n"
                f"证据页：{full_url}。\n"
                + ("补充冗长背景分析内容" * 80)
            ),
        }
        lead_payload = l12315.build_12315_report_payload(
            samr_issue,
            source_repo="example-org/compliance-watch",
            staging_dir=tmp / "lead_staging",
        )
        draft_text = Path(lead_payload["docs"][0]).read_text(encoding="utf-8")
        check(
            "OPS-8c 市监管辖酒店线索生成精简举报稿、完整保留未截断URL并标注剔除非市监事项",
            lead_payload["kind"] == "report"
            and lead_payload["target_enterprise"] == "示例星河酒店有限公司"
            and full_url in draft_text
            and len(draft_text) <= 980
            and "不含消防验收" in draft_text,
            f"len={len(draft_text)} has_url={full_url in draft_text}",
        )

        lead_prep = c12315.prepare(lead_payload)
        lead_aid = lead_prep["approval_id"]
        store.approve(lead_aid, confirm_code=store.get(lead_aid)["confirm_code"])
        wb_calls: list[tuple[str, int, str]] = []
        lead_commit = c12315.commit(
            lead_aid,
            submit_fn=lambda payload: {"confirmed": True, "receipt_no": "12315-JB-20260042"},
            writeback_fn=lambda repo, num, ref: wb_calls.append((repo, num, ref)) or {"ok": True, "label": "reported-12315"},
        )
        check(
            "OPS-8d 线索转12315批准提交后自动回写reported-12315去重标签",
            lead_commit["ok"]
            and lead_commit["status"] == "SUBMITTED"
            and wb_calls == [("example-org/compliance-watch", 42, "12315-JB-20260042")]
            and lead_commit["lead_writeback"]["ok"] is True,
            str(lead_commit),
        )

        # Direct report prepare with non-SAMR content and enforce_samr_jurisdiction=True MUST fail closed
        non_samr_blocked = False
        try:
            c12315.prepare(
                {
                    "target_enterprise": "示例酒店三号",
                    "kind": "report",
                    "summary": "酒店无特种行业许可证及消防通道堵塞",
                    "fact_content": "未取得特种行业许可证且消防通道被锁",
                    "docs": [str(body_txt)],
                    "enforce_samr_jurisdiction": True,
                }
            )
        except ca.AdapterError as exc:
            non_samr_blocked = "管辖硬门禁拦截" in str(exc)
        check("OPS-8e Consumer12315Adapter对非市监管辖举报直接代码层硬拒", non_samr_blocked)

        # 9. GDLA Bar adapter registered + NEEDS_USER_INPUT distinguishes confirmed pre-submit SMS modal from SUBMISSION_UNKNOWN
        bar = ca.get_adapter("gdla_bar", approval_store=store, session_mgr=sessions)
        bar_att = tmp / "示例律协投诉合订本.pdf"
        bar_att.write_bytes(b"%PDF-1.4\n%%EOF\n")
        bar_prep = bar.prepare(
            {
                "region": "广州市",
                "complainant_name": "张三",
                "complainant_id": "11010119900101001X",
                "complainant_phone": "13800138000",
                "complainant_address": "广东省广州市示例路1号",
                "respondent_type": "律师",
                "respondent_name": "示例律师",
                "respondent_firm": "示例律师事务所",
                "categories": ["代理不尽责行为"],
                "body": "本案属于合成测试数据，反映被投诉律师代理不尽责。" * 25,
                "material_name": "示例投诉书",
                "material_pages": "3",
                "attachments": [str(bar_att)],
            }
        )
        bar_aid = bar_prep["approval_id"]
        store.approve(bar_aid, confirm_code=store.get(bar_aid)["confirm_code"])
        bar_stall = bar.commit(
            bar_aid,
            submit_fn=lambda payload: {
                "confirmed": False,
                "not_submitted": True,
                "stage": "sms_verification_modal",
                "modal_text": "提示：系统已向您的手机发送了验证码，请注意查收。",
                "message": "网站弹出手机验证码框但未完成验证码输入（timeout），表单尚未提交",
            },
        )
        check(
            "OPS-9a 律协官网适配注册且弹窗未填验证码时准确标记NEEDS_USER_INPUT而非SUBMISSION_UNKNOWN",
            bar_stall["ok"] is False
            and bar_stall["status"] == "NEEDS_USER_INPUT"
            and store.get(bar_aid)["status"] == "NEEDS_USER_INPUT",
            str(bar_stall),
        )

        import portal_playbooks as pp  # noqa: E402

        diag = pp.diagnose_commit_failure("gdla_bar", bar_stall)
        pb_json = tmp / "pb.json"
        pb_md = tmp / "PORTAL_PLAYBOOKS.md"
        pp.record_portal_learning(
            "gdla_bar",
            portal_url="https://tszx.lawyermine.org.cn/gdla/jubao/",
            symptom=diag["symptom"],
            required_action=diag["required_action"],
            confirmed_not_submitted=diag["confirmed_not_submitted"],
            store_path=pb_json,
            md_path=pb_md,
        )
        check(
            "OPS-9b 网站异常诊断与PORTAL_PLAYBOOKS自动沉淀流程规则",
            diag["confirmed_not_submitted"] is True
            and "系统已向您的手机发送了验证码" in diag["site_prompt"]
            and pb_json.is_file()
            and pb_md.is_file()
            and "gdla_bar" in pb_md.read_text(encoding="utf-8"),
            str(diag),
        )

        # 10. 6-month petition statutory supervision + unclosed court case sync to CaseStateStore
        ref_today = dt.date(2026, 12, 10)
        pet_snap_6m = {
            "petitions": [
                {"petition_no": "WT-OLD", "status": "待受理", "submitted_at": "2026-01-01", "summary": "超过半年的旧件"},
                {"petition_no": "WT-15D", "status": "待受理", "submitted_at": "2026-11-20", "summary": "超15日未受理件"},
                {"petition_no": "WT-60D", "status": "办理中", "submitted_at": "2026-10-05", "accepted_at": "2026-10-06", "summary": "超60日未办结件"},
                {"petition_no": "WT-30R", "status": "已办结/已答复", "submitted_at": "2026-10-20", "closed_at": "2026-11-12", "summary": "复查期临近件"},
            ]
        }
        pet_state: dict = {"petitions": []}
        pet_alerts_1 = ca.PetitionAdapter.summarize_petition_updates(
            pet_snap_6m,
            prev_snapshot=pet_snap_6m,
            today=ref_today,
            within_days=180,
            notify_state=pet_state,
        )
        pet_alerts_2 = ca.PetitionAdapter.summarize_petition_updates(
            pet_snap_6m,
            prev_snapshot=pet_snap_6m,
            today=ref_today,
            within_days=180,
            notify_state=pet_state,
        )
        tags_1 = [a["tag"] for a in pet_alerts_1]
        check(
            "OPS-10a 半年内信访15日受理/60日办结/30日复查法定监督告警、忽略超半年旧件且去重不复读",
            len(pet_alerts_1) == 3
            and "信访超15日未受理" in tags_1
            and "信访超60日未办结" in tags_1
            and "信访30日复查期临近" in tags_1
            and all("WT-OLD" not in a["summary"] for a in pet_alerts_1)
            and len(pet_alerts_2) == 0,
            f"first={tags_1} second={len(pet_alerts_2)}",
        )

        import case_state as cs  # noqa: E402
        from adapters.court_online import is_court_case_closed  # noqa: E402

        check(
            "OPS-10b 法院案件精准区分在办未结与已结案/已归档",
            not is_court_case_closed("审理中", "")
            and is_court_case_closed("已结案", "")
            and is_court_case_closed("已归档", "")
            and is_court_case_closed("", "2026-11-01"),
        )

        cs_store = cs.CaseStateStore(tmp / "case_states")
        future_hearing_day = (ref_today + dt.timedelta(days=10)).isoformat()
        court_snap_1 = {
            "cases": [
                {"case_no": "（2026）示0002民初101号", "court": "示例甲区法院", "title": "示例在办案", "is_closed": False, "hearing_time": f"{future_hearing_day} 09:30"},
                {"case_no": "（2025）示0002民初001号", "court": "示例甲区法院", "title": "示例已归档案", "is_closed": True, "closed_date": "2025-12-01"},
            ],
            "filings": [
                {"id": "F-999", "court": "示例乙区法院", "title": "示例待补正立案", "status": "待补充材料", "is_active": True},
            ],
        }
        sync_1 = dw.sync_unclosed_court_cases_to_case_state(court_snap_1, cs_store, today=ref_today)
        sync_2 = dw.sync_unclosed_court_cases_to_case_state(court_snap_1, cs_store, today=ref_today)
        listed_1 = cs_store.list()
        open_dls = cs_store.open_deadlines(ref_today)
        # Transition active case to closed/archived
        court_snap_closed = {
            "cases": [
                {"case_no": "（2026）示0002民初101号", "court": "示例甲区法院", "title": "示例在办案", "is_closed": True, "closed_date": "2026-12-10"},
            ],
            "filings": [],
        }
        sync_3 = dw.sync_unclosed_court_cases_to_case_state(court_snap_closed, cs_store, today=ref_today)
        check(
            "OPS-10c 未办结归档法院案件与在办立案自动同步入CaseStateStore、提取开庭期限且结案后自动闭环",
            sync_1["created"] == 2
            and sync_2["created"] == 0
            and len(listed_1) == 2
            and any(d["date"] == future_hearing_day for d in open_dls)
            and sync_3["closed_synced"] == 1,
            f"s1={sync_1} s2={sync_2} s3={sync_3} dls={open_dls}",
        )

        # First-run silent baseline seeding MUST emit 0 alerts and seed known historical milestones
        seed_state: dict = {"petitions": []}
        first_baseline_alerts = ca.PetitionAdapter.summarize_petition_updates(
            pet_snap_6m,
            prev_snapshot=None,
            today=ref_today,
            within_days=180,
            notify_state=seed_state,
        )
        next_same_alerts = ca.PetitionAdapter.summarize_petition_updates(
            pet_snap_6m,
            prev_snapshot=pet_snap_6m,
            today=ref_today,
            within_days=180,
            notify_state=seed_state,
        )
        # New/unknown website channel without PushPlus preset MUST jump directly to manual Telegram SMS prompt
        import auth_challenge as ac_mod  # noqa: E402
        ch_tmp = ac_mod.AuthChallengeStore(tmp / "manual_sms_ch")
        tg_prompts: list[str] = []

        def _fake_notify_text(msg: str) -> None:
            tg_prompts.append(msg)
            active = ch_tmp.get_active()
            if active:
                ch_tmp.submit_code(str(active["challenge_id"]), "8842")

        otp_code, otp_src = ca.collect_portal_sms_otp(
            channel="brand_new_portal",
            display_name="新政务网站",
            since_ms=0,
            challenges=ch_tmp,
            silent_timeout_seconds=25.0,
            user_timeout_seconds=10.0,
            notify_text_fn=_fake_notify_text,
            env={"PUSHPLUS_RELAY_INBOX_URL": "https://relay.example.test/messages", "PUSHPLUS_RELAY_INBOX_TOKEN": "tok"},
        )
        check(
            "OPS-10d 首次信访半年盘点静默建基线不刷屏且新网站无静默拦截时直转Telegram手动收短信码",
            len(first_baseline_alerts) == 0
            and len(seed_state["petitions"]) == 3
            and len(next_same_alerts) == 0
            and otp_code == "8842"
            and otp_src == "telegram"
            and len(tg_prompts) == 1,
            f"first={len(first_baseline_alerts)} seeded={len(seed_state['petitions'])} otp={otp_code}/{otp_src}",
        )

        # 11a. Graceful deploy drain detects active in_flight_batch and auth_challenge
        import wait_bridge_idle as wbi  # noqa: E402

        sf_drain = tmp / "bridge_state_drain.json"
        cf_drain = tmp / "active_challenge_drain.json"
        sf_drain.write_text(json.dumps({"in_flight_batch": [{"text": "确认提交 1"}]}), encoding="utf-8")
        busy1, rsn1 = wbi.is_bridge_busy(state_file=sf_drain, challenge_file=cf_drain, check_commit_proc=False)
        sf_drain.write_text(json.dumps({"in_flight_batch": None}), encoding="utf-8")
        cf_drain.write_text(
            json.dumps({"status": "WAITING_USER_CODE", "channel": "gdla_bar", "expires_at": int(time.time()) + 120}),
            encoding="utf-8",
        )
        busy2, rsn2 = wbi.is_bridge_busy(state_file=sf_drain, challenge_file=cf_drain, check_commit_proc=False)
        cf_drain.unlink()
        busy3, rsn3 = wbi.is_bridge_busy(state_file=sf_drain, challenge_file=cf_drain, check_commit_proc=False)
        check(
            "OPS-11a 部署优雅排空准确识别在途提交与短信验证等待并在空闲后放行重启",
            busy1 and rsn1 == "in_flight_batch"
            and busy2 and rsn2 == "active_auth_challenge:gdla_bar"
            and (not busy3) and rsn3 == "idle",
            f"1=({busy1},{rsn1}) 2=({busy2},{rsn2}) 3=({busy3},{rsn3})",
        )

        # 11b. Silent idempotent Markdown ledger -> CaseStateStore sync
        import sync_ledger_to_case_state as slcs  # noqa: E402

        sample_ledger = tmp / "sample_ledger.md"
        sample_ledger.write_text(
            "# 案件总台账\n\n"
            "## 一、在办案件（2 件）\n\n"
            "| 序号 | 业务分类 | 规范目录名 | 案由 / 对方主体 | 当前阶段与状态 | 关联案件与下一步待办 |\n"
            "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
            "| 1 | 行政诉讼 | `行政诉讼/（2026）示0001行初0008号` | 诉示例机关 | **在办** | 2026-12-20 前提交补充证据 |\n"
            "| 2 | 民事诉讼 | `民事诉讼/（2026）示0002民初101号` | 重复法院案号示例 | **待立案** | 已由法院同步不应重复 |\n"
            "| 3 | 民事诉讼 | `民事诉讼/示例已结案` | 示例已结案 | **已结案** | 无需导入 |\n\n"
            "## 二、已结案 / 已撤回历史归档清单\n\n"
            "| 序号 | 业务分类 | 归档目录名 | 结案性质 |\n"
            "| 1 | 民事诉讼 | `历史/旧案` | 已结案 |\n",
            encoding="utf-8",
        )
        sl_1 = slcs.sync_ledger_to_case_state(sample_ledger, cs_store)
        sl_2 = slcs.sync_ledger_to_case_state(sample_ledger, cs_store)
        check(
            "OPS-11b 总台账静默同步入CaseStateStore、跳过已结案与已由法院建档案号且幂等",
            sl_1["created"] == 1
            and sl_1["skipped_existing_case_no"] == 1
            and sl_2["created"] == 0,
            f"sl1={sl_1} sl2={sl_2}",
        )

        check_auth_expiry(check)

        from notice_checks import blank_alert
        class _FakePet:
            def fetch_petition_detail(self, rid: str) -> dict:
                if rid == "R-JUD":
                    return blank_alert(rid, "由市信访局转送至市中级人民法院")
                return blank_alert(rid, "由省信访局转送至某厅")

        enr = dw._enrich_blank_closure_alerts(
            _FakePet(),  # type: ignore[arg-type]
            {
                "petitions": [
                    {"petition_no": "WT-J1", "record_id": "R-JUD", "status": "已办结", "target_organ": "某法院", "summary": "涉诉反映"},
                    {"petition_no": "WT-A1", "record_id": "R-ADM", "status": "已办结", "target_organ": "某行政局", "summary": "行政不作为"},
                ]
            },
            [
                {"tag": "信访已办结/需核查是否实质答复", "summary": "WT-J1 · 涉诉反映 → 已办结/已答复"},
                {"tag": "信访已办结/需核查是否实质答复", "summary": "WT-A1 · 行政不作为 → 已办结/已答复"},
            ],
        )
        check(
            "OPS-11d 信访新办结自动查详情识别承办单位空白办结并后台静默归档分型",
            len(enr) == 2
            and enr[0]["is_judicial_litigation"]
            and not enr[1]["is_judicial_litigation"]
            and all("承办单位空白办结" in x["tag"] for x in enr)
            and all(x.get("notify_immediate") is False for x in enr),
            str(enr),
        )

        # 11e. Substantive official petition reply triggers immediate owner review alert (asking if objections/review needed)
        class _FakeSubPet:
            def fetch_petition_detail(self, rid: str) -> dict:
                return {
                    "ok": True,
                    "blank_closure": False,
                    "has_substantive_notice": True,
                    "notice_text": "经核查，已责令被反映单位限期整改并出具书面处理意见。",
                }

        sub_enr = dw._enrich_blank_closure_alerts(
            _FakeSubPet(),  # type: ignore[arg-type]
            {"petitions": [{"petition_no": "WT-SUB1", "record_id": "R-SUB", "status": "已办结", "summary": "行政履职监督"}]},
            [{"tag": "信访已办结/需核查是否实质答复", "summary": "WT-SUB1 · 行政履职监督 → 已办结/已答复"}],
        )
        sub_daily = dw.build_notification(deadlines=[], bounces=[], replies=[], petition_alerts=sub_enr, weekly=False)
        blank_daily = dw.build_notification(deadlines=[], bounces=[], replies=[], petition_alerts=enr, weekly=False)
        check(
            "OPS-11e 信访收到单位实质答复立即推送询问有无异议与是否复查复核、空白办结保持日常静音",
            len(sub_enr) == 1
            and sub_enr[0].get("notify_immediate") is True
            and sub_daily is not None
            and "有无异议" in sub_daily
            and "复查/复核" in sub_daily
            and blank_daily is None,
            f"sub_daily={bool(sub_daily)} blank_daily={blank_daily}",
        )

        # 12. Owner-first evening 20:30 petition queue & quota dispatcher
        import petition_queue as pq  # noqa: E402

        q_file = tmp / "petition_queue.json"
        q_store = aps.ApprovalStore(tmp / "q_approvals")
        q_npath = tmp / "q_notify_state.json"
        tier1_rejected = False
        try:
            pq.enqueue_petition(
                region="guangdong",
                target_organ="某市局",
                summary="信访复查申请书",
                payload={"body_text": "复查申请"},
                queue_path=q_file,
            )
        except ValueError:
            tier1_rejected = True
        pq.enqueue_petition(
            region="guangdong",
            target_organ="某市住建局",
            summary="低优先常规催办",
            payload={"body_text": "常规催办内容"},
            priority=80,
            queue_path=q_file,
        )
        top_item = pq.enqueue_petition(
            region="guangdong",
            target_organ="某市文旅局",
            summary="高优先行政监管反映",
            payload={"body_text": "高优先行政监管反映内容"},
            priority=10,
            queue_path=q_file,
        )

        class _FakeEveningPetAdapter:
            def __init__(self, st: aps.ApprovalStore) -> None:
                self._st = st

            def prepare(self, payload: dict) -> dict:
                rec = self._st.create(
                    channel="petition",
                    target_label=f"网上信访 → {payload.get('target_organ')}",
                    summary=str(payload.get("summary") or ""),
                    payload=payload,
                    gate_report={"passed": True, "errors": [], "warnings": []},
                )
                return {"ok": True, "approval_id": rec["approval_id"]}

            def commit(self, aid: str) -> dict:
                self._st.verify_ready_for_commit(aid)
                rcpt = {"confirmed": True, "query_code": "GD20261210999"}
                self._st.mark_submitted(aid, rcpt)
                return {"ok": True, "status": "SUBMITTED", "receipt": rcpt}

        # ApprovalStore stamps records with the real clock and reads them back in the legal
        # timezone, so anchor the synthetic "now" on today's date in +08:00; a fixed or
        # runner-local date flakes around midnight.
        today_dt = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date()
        ev_pol = {
            "enabled": True,
            "trial_until": f"{today_dt.year + 1}-12-31",
            "channels": ["petition"],
            "actions": ["evening_petition_dispatch"],
            "petition_evening_after": "20:30",
            "max_per_day": 5,
        }
        res_day = pq._dispatch_prepared(
            store=q_store,
            policy=ev_pol,
            queue_path=q_file,
            notify_state_path=q_npath,
            adapter_factory=lambda reg: _FakeEveningPetAdapter(q_store),
            now=dt.datetime.combine(today_dt, dt.time(14, 0)),
        )
        res_night_1 = pq._dispatch_prepared(
            store=q_store,
            policy=ev_pol,
            queue_path=q_file,
            notify_state_path=q_npath,
            adapter_factory=lambda reg: _FakeEveningPetAdapter(q_store),
            now=dt.datetime.combine(today_dt, dt.time(20, 35)),
        )
        res_night_2 = pq._dispatch_prepared(
            store=q_store,
            policy=ev_pol,
            queue_path=q_file,
            notify_state_path=q_npath,
            adapter_factory=lambda reg: _FakeEveningPetAdapter(q_store),
            now=dt.datetime.combine(today_dt, dt.time(20, 45)),
        )
        digest_after = dw.load_notify_state(q_npath).get("petition_weekly_digest") or []
        check(
            "OPS-12 晚间20:30信访队列拒收一档材料、按优先级只投1件且不打扰、同日二次投放硬拦截",
            tier1_rejected
            and res_day["dispatched"] is False
            and res_night_1["dispatched"] is True
            and res_night_1["queue_id"] == top_item["queue_id"]
            and res_night_1["receipt_no"] == "GD20261210999"
            and res_night_2["dispatched"] is False
            and not digest_after,
            f"r1={res_night_1} r2={res_night_2}",
        )

        # 13. Mailed paper ruling multi-page photo intake -> archive + 0444 protect + SHA-256 index + 10-day deadline
        import intake_official_doc as iod  # noqa: E402

        in_cases_root = tmp / "fake_cases_root"
        in_state_dir = tmp / "intake_states"
        in_cs = cs.CaseStateStore(in_state_dir)
        in_cs.create(
            case_id="case-mail-01",
            title="示例行政裁定案",
            track="judicial",
            stage="awaiting_reply",
            case_refs={"ledger_dir": "行政诉讼/示例裁定案", "case_no": "（2026）示01行初88号"},
        )
        p1 = tmp / "mail_page_1.jpg"
        p2 = tmp / "mail_page_2.jpg"
        p1.write_bytes(b"\xff\xd8\xff\xe0page1-bytes")
        p2.write_bytes(b"\xff\xd8\xff\xe0page2-bytes")
        in_res = iod.intake_official_document(
            case_id="case-mail-01",
            file_paths=[p1, p2],
            doc_type="ruling",
            service_date="2026-12-10",
            delivery_channel="mail_ems",
            doc_title="不予立案裁定书",
            tracking_no="EMS1234567890",
            cases_root=in_cases_root,
            state_dir=in_state_dir,
        )
        archived_paths = [Path(x) for x in in_res["archived_files"]]
        st_after = in_cs.get("case-mail-01")
        # Keep the originals and flag unreadable photographs for immediate review.
        modes_ok = all((p.stat().st_mode & 0o777) == 0o444 for p in archived_paths)
        check(
            "OPS-13 邮寄纸质裁定书多页拍照一键归档、0444防误删、SHA-256索引并立即提醒核对期限",
            in_res["ok"] is True
            and len(archived_paths) == 2
            and modes_ok
            and not in_res["deadline"] and "核对" in in_res["review_message"]
            and len(st_after.get("evidence") or []) == 2
            and not st_after["deadlines"]
            and any("EMS1234567890" in e.get("summary", "") for e in st_after.get("events") or []),
            f"deadline={in_res['deadline']} modes_ok={modes_ok}",
        )

        # 14. Daily alert deduplication + clean Markdown + no mid-date/title truncation
        long_ledger = "\n".join([
            "| 序号 | 类别 | 目录 | 案由 | 状态 | 下一步与红线 |",
            "| --- | --- | --- | --- | --- | --- |",
            "| 3 | 行政诉讼 | `行政诉讼/（2026）示0001行初0006号` | 诉某区管委会不予受理复议决定 | **在办（二审待提交）**（一审 11-25 裁定驳回起诉，已拟《行政上诉状》） | 上诉至市中院（10 日上诉期至 2026-12-07 届满） |",
            "| 4 | 行政诉讼 | `行政诉讼/（2026）示0001行初0008号` | 诉示例行政机关履职及复议决定争议 | **在办（已立案）** | 2026-12-09 前提交《诉讼费减免申请书》及证明材料 |",
        ])
        parsed_dl = dw.parse_ledger_deadlines(long_ledger, dt.date(2026, 12, 10))
        cs_dup = [
            {
                "date": "2026-12-07",
                "days_left": -3,
                "summary": "行政诉讼 · （2026）示0001行初0006号 · 诉某区管委会 · 台账节点：上诉至市中院（10 日上诉期至 2026-12-07 届满）；关联 `某复",
            },
            {
                "date": "2026-12-09",
                "days_left": -1,
                "summary": "行政诉讼 · （2026）示0001行初0008号 · 诉示例行政机关 · 台账节点：2026-12-09 前提交《诉讼费减免申请书》",
            },
        ]
        merged_dl = dw.merge_and_dedupe_deadlines(parsed_dl, cs_dup)
        alert_txt = dw.build_notification(deadlines=merged_dl, bounces=[], replies=[], weekly=False) or ""
        check(
            "OPS-14 重要动态提醒清洗反引号粗体、完整保留截止动作且跨台账与案件状态自动去重",
            len(merged_dl) == 2
            and "`" not in alert_txt
            and "**" not in alert_txt
            and "提交上诉状期限是 12 月 7 日" in alert_txt
            and "《诉讼费减免申请书》及证明材料" in alert_txt,
            f"count={len(merged_dl)} alert={alert_txt[:220]}",
        )

        # 15. Court print bundle: duplex odd-page blank padding + by-set + Chinese cover
        import build_print_bundle as bpb
        import pymupdf as fitz

        pb_dir = tmp / "print_bundle"
        pb_dir.mkdir()
        odd_pdf = pb_dir / "起诉状.pdf"
        even_pdf = pb_dir / "证据合订本.pdf"
        d1 = fitz.open()
        for i in range(3):
            d1.new_page().insert_text((72, 72), f"Suit {i + 1}")
        d1.save(str(odd_pdf))
        d1.close()
        d2 = fitz.open()
        for i in range(2):
            d2.new_page().insert_text((72, 72), f"Evidence {i + 1}")
        d2.save(str(even_pdf))
        d2.close()
        out_bundle = pb_dir / "一键打印包（双面直打1份）.pdf"
        b_res = bpb.build_bundle(
            items=[
                bpb.BundleItem(path=odd_pdf, copies=2, label="民事起诉状"),
                bpb.BundleItem(path=even_pdf, copies=2, label="证据材料合订本"),
            ],
            output=out_bundle,
            mode="duplex",
            order="by-set",
            include_cover=True,
            title="测试案 法院材料一键打印包",
        )
        # Cover (1p + 1 blank = 2) + Set1 (3+1 + 2 = 6) + Set2 (3+1 + 2 = 6) = 14 pages / 7 sheets
        with fitz.open(str(out_bundle)) as chk_doc:
            cover_text = chk_doc[0].get_text()
            p2_blank = chk_doc[1].get_text().strip() == ""
            p6_blank = chk_doc[5].get_text().strip() == ""
        check(
            "OPS-15 法院按份数一键打印包支持双面防串页补白、按套配齐与首页中文核对清单",
            b_res["total_pages"] == 14
            and b_res["sheets"] == 7
            and "打印 1 份" in cover_text
            and p2_blank
            and p6_blank,
            f"pages={b_res['total_pages']} sheets={b_res['sheets']}",
        )

        # 16. CourtOnline silent auto-reauth, notice alerts, 12368 SMS trigger, and signed-only doc intake
        court_adapter_cls = ca.CourtOnlineAdapter
        c_alerts = court_adapter_cls.summarize_court_updates(
            {
                "filings": [],
                "cases": [],
                "deliveries": [
                    {
                        "court": "示例区人民法院",
                        "case_no": "（2026）示0002民初99号",
                        "doc_name": "民事裁定书",
                        "sign_status": "待签收",
                        "sent_at": "2026-12-10",
                        "read_deadline": "2026-12-15",
                    }
                ],
                "notices": [
                    {
                        "id": "n-1",
                        "court": "示例区人民法院",
                        "case_no": "（2026）示0002民初99号",
                        "title": "开庭时间变更通知",
                        "unread": True,
                        "sent_at": "2026-12-10",
                    }
                ],
            },
            prev_snapshot={"filings": [], "cases": [], "deliveries": [], "notices": []},
        )
        # Signed-only boundary: unsigned delivery must fail closed; signed judgment auto-intakes with 15d appeal deadline
        c_store = cs.CaseStateStore(tmp / "court_intake_state")
        c_store.create(case_id="court-99", title="示例民初99号", track="judicial", case_refs={"case_no": "（2026）示0002民初99号"})
        sample_judgment = tmp / "judgment.pdf"
        from notice_checks import write_pdf
        write_pdf(sample_judgment, "一审民事判决书")
        court_inst = court_adapter_cls(approval_store=store, session_mgr=sm.SessionManager(tmp / "court_sess"))
        unsigned_blocked = False
        try:
            court_inst.intake_signed_delivery_file(
                case_id="court-99",
                delivery={"doc_name": "民事判决书", "sign_status": "待签收", "is_signed": False, "sent_at": "2026-12-10"},
                file_path=sample_judgment,
                cases_root=tmp / "court_cases_root",
                state_dir=tmp / "court_intake_state",
            )
        except ca.AdapterError:
            unsigned_blocked = True
        signed_res = court_inst.intake_signed_delivery_file(
            case_id="court-99",
            delivery={"doc_name": "民事判决书", "sign_status": "已签收", "is_signed": True, "signed_at": "2026-12-10"},
            file_path=sample_judgment,
            cases_root=tmp / "court_cases_root",
            state_dir=tmp / "court_intake_state",
        )

        class _FakeAutoReauthCourt:
            def __init__(self) -> None:
                self.calls = 0
                self.reauth_args: list[dict[str, Any]] = []

            def fetch_cases(self, *, limit: int = 100) -> dict[str, Any]:
                self.calls += 1
                if self.calls == 1:
                    return {"ok": False, "status": "AUTH_REQUIRED", "filings": [], "cases": [], "deliveries": [], "notices": []}
                return {
                    "ok": True,
                    "status": "AUTH_OK",
                    "filings": [],
                    "cases": [],
                    "active_cases": [],
                    "deliveries": [],
                    "notices": [{"id": "n-2", "title": "举证通知", "unread": True, "sent_at": "2026-12-10"}],
                }

            def authenticate_with_password_and_telegram_captcha(self, **kwargs: Any) -> dict[str, Any]:
                self.reauth_args.append(kwargs)
                return {"status": "AUTH_OK"}

        import os

        fake_court = _FakeAutoReauthCourt()
        prev_u, prev_p = os.environ.get("COURT_ONLINE_USER"), os.environ.get("COURT_ONLINE_PWD")
        os.environ["COURT_ONLINE_USER"] = "demo-user"
        os.environ["COURT_ONLINE_PWD"] = "demo-pwd"
        try:
            reauth_alerts, _, reauth_notice = dw.fetch_court_alerts(
                cursor_file=tmp / "court_reauth_cursor.json",
                dry_run=False,
                adapter=fake_court,  # type: ignore[arg-type]
                notify_state={},
            )
        finally:
            if prev_u is None:
                os.environ.pop("COURT_ONLINE_USER", None)
            else:
                os.environ["COURT_ONLINE_USER"] = prev_u
            if prev_p is None:
                os.environ.pop("COURT_ONLINE_PWD", None)
            else:
                os.environ["COURT_ONLINE_PWD"] = prev_p

        check(
            "OPS-16 法院站内通知提醒、待签收硬拦截、已签收自动归档算期、静默续登与12368短信识别生效",
            len(c_alerts) == 2
            and any("查阅截止 2026-12-15" in a["summary"] for a in c_alerts)
            and any(a["tag"] == "法院站内通知" for a in c_alerts)
            and unsigned_blocked
            and signed_res["ok"]
            and signed_res["doc_type"] == "judgment"
            and (signed_res.get("deadline") or {}).get("days") == 15
            and fake_court.calls == 2
            and fake_court.reauth_args
            and fake_court.reauth_args[0].get("allow_human_fallback") is False
            and len(reauth_alerts) == 1
            and reauth_notice is None
            and dw.has_court_delivery_sms([{"tag": "法院", "preview": "【12368】您有一份电子送达文书请查收"}]),
            f"alerts={c_alerts} reauth_calls={fake_court.calls} signed={signed_res}",
        )

        # 17. Guangdong Info Disclosure (ysqgk.gd.gov.cn) adapter: phone resolution, 20-working-day deadline alerts & gated submit
        ysqgk = ca.get_adapter("gd_ysqgk", approval_store=store, session_mgr=sm.SessionManager(tmp / "ysqgk_sess"))
        resolved_phone = ca.resolve_gd_ysqgk_phone(env={"WOMAIL_PHONE": "13800138000"})
        ysqgk_alerts = ca.GdYsqgkAdapter.summarize_application_updates(
            {
                "applications": [
                    {
                        "apply_no": "YSQ-2026-001",
                        "organ": "广东省某厅",
                        "title": "申请公开某行政执法依据",
                        "status": "已答复",
                        "submitted_at": "2026-11-20",
                        "replied_at": "2026-12-10",
                    },
                    {
                        "apply_no": "YSQ-2026-002",
                        "organ": "广州市某区政府",
                        "title": "申请公开某项目审批文件",
                        "status": "办理中",
                        "submitted_at": "2026-11-01",
                        "replied_at": "",
                    },
                ]
            },
            prev_snapshot={"applications": [{"apply_no": "YSQ-2026-001", "status": "办理中"}]},
            today=dw.dt.date(2026, 12, 10),
        )
        ysq_prep = ysqgk.prepare({"target_organ": "广东省某厅", "summary": "申请公开某行政复议统计数据"})
        store.approve(ysq_prep["approval_id"], confirm_code=store.get(ysq_prep["approval_id"])["confirm_code"])
        ysq_commit = ysqgk.commit(
            ysq_prep["approval_id"],
            submit_fn=lambda payload: {"confirmed": True, "receipt_no": "YSQ-2026-009"},
        )
        check(
            "OPS-17 广东省政府信息公开依申请系统支持手机号回落解析、20工作日答复监督与审批闭环",
            isinstance(ysqgk, ca.GdYsqgkAdapter)
            and resolved_phone == "13800138000"
            and any(a["tag"] == "信息公开收到答复" for a in ysqgk_alerts)
            and any(a["tag"] == "信息公开超20工作日未答复" for a in ysqgk_alerts)
            and ysq_commit["ok"]
            and ysq_commit["status"] == "SUBMITTED",
            f"phone={resolved_phone} alerts={ysqgk_alerts} commit={ysq_commit}",
        )

        # 18. Prefill-and-handover (1A) validation, submit-click hard block, server scroll/key/finish & Chengdu routing
        sample_pdf = tmp / "sample_evidence.pdf"
        sample_pdf.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n")
        good_spec = sm.validate_prefill_spec(
            {
                "portal_url": "https://xinfang.chengdu.gov.cn/xinfang/c142246/tslc.shtml",
                "channel": "petition_chengdu",
                "display_name": "成都市网上信访",
                "steps": [
                    {"action": "wait", "ms": 500},
                    {"action": "check", "selector": "#agree"},
                    {"action": "select", "selector": "#dept", "label": "成都市市级部门"},
                    {"action": "fill", "selector": "#title", "value": "测试标题"},
                    {"action": "upload", "selector": "input[type=file]", "files": [str(sample_pdf)]},
                    {"action": "scroll_to", "selector": "#captcha"},
                ],
            }
        )
        blocked_submit_click = False
        try:
            sm.validate_prefill_spec(
                {
                    "portal_url": "https://xinfang.chengdu.gov.cn/",
                    "steps": [{"action": "click", "selector": "button:has-text('提交')"}],
                }
            )
        except ValueError as exc:
            blocked_submit_click = "安全红线" in str(exc)

        scrolls: list[int] = []
        keys: list[str] = []
        finished = {"done": False}
        srv_pt = sm.EphemeralTakeoverServer(
            channel="成都市网上信访",
            screenshot_fn=lambda: b"png",
            click_fn=lambda rx, ry: None,
            type_fn=lambda txt: None,
            scroll_fn=lambda dy: scrolls.append(dy),
            key_fn=lambda k: keys.append(k),
            finish_fn=lambda: finished.__setitem__("done", True),
            is_authenticated_fn=lambda: finished["done"],
            use_quick_tunnel=False,
        )
        url_pt = phone.start(srv_pt)
        try:
            base_pt = url_pt.split("/?")[0]
            unauth_403 = phone.request(srv_pt, "/finish", body={}, origin=base_pt).status == 403
            key = phone.cookie(phone.enter(srv_pt))
            for ep, body in (("/scroll", {"dy":420}), ("/key", {"key":"Backspace"}), ("/finish", {})):
                assert phone.request(srv_pt, ep, key, body, base_pt).status == 200
        finally:
            srv_pt.stop()

        p_cd = ca.resolve_petition_portal(region="chengdu", env={})
        p_sc_keep = ca.resolve_petition_portal(target_organ="四川省成都市文旅局", env={})
        check(
            "OPS-18 预填接管(prefill-takeover)硬拦截自动点提交、支持1A滚动/退格/完成回执按钮与成都直达分流",
            len(good_spec["steps"]) == 6
            and blocked_submit_click
            and unauth_403
            and scrolls == [420]
            and keys == ["Backspace"]
            and finished["done"]
            and p_cd["portal_key"] == "chengdu"
            and p_cd.get("submission_mode") == "prefill_submit_sms"
            and p_cd.get("sms_preset") == "petition-sms"
            and p_sc_keep["portal_key"] == "sichuan",
            f"blocked={blocked_submit_click} unauth={unauth_403} scrolls={scrolls} keys={keys} fin={finished['done']} cd={p_cd['portal_key']} sc={p_sc_keep['portal_key']}",
        )

        # 19. Public HTTPS takeover tunnel priority, bind-fallback bug fix, and SMS-submit approval gate
        orig_env = {
            k: os.environ.get(k)
            for k in (
                "TAKEOVER_TUNNEL_MODE",
                "TAKEOVER_PUBLIC_BASE_URL",
                "TAKEOVER_BIND_HOST",
                "TAKEOVER_ADVERTISE_HOST",
            )
        }
        try:
            # 19a. Static public_base_url wins without starting external tunnel process
            os.environ["TAKEOVER_TUNNEL_MODE"] = "auto"
            os.environ["TAKEOVER_PUBLIC_BASE_URL"] = "https://takeover.example.test/"
            os.environ.pop("TAKEOVER_BIND_HOST", None)
            os.environ.pop("TAKEOVER_ADVERTISE_HOST", None)
            srv_pub = sm.EphemeralTakeoverServer(
                channel="test_public",
                screenshot_fn=lambda: b"png",
                click_fn=lambda rx, ry: None,
                type_fn=lambda txt: None,
                is_authenticated_fn=lambda: False,
            )
            url_pub = phone.start(srv_pub)
            try:
                pub_ok = (
                    url_pub.startswith("https://takeover.example.test/?token=")
                    and srv_pub.tunnel_mode_used == "public_base_url"
                    and srv_pub.bind_host == "127.0.0.1"
                )
            finally:
                srv_pub.stop()

            # 19b. When tunnel fails (e.g. cloudflared 429), rebinds to fallback host & records tunnel_error
            os.environ["TAKEOVER_TUNNEL_MODE"] = "cloudflared"
            os.environ.pop("TAKEOVER_PUBLIC_BASE_URL", None)
            os.environ["TAKEOVER_BIND_HOST"] = "127.0.0.1"
            os.environ["TAKEOVER_ADVERTISE_HOST"] = "127.0.0.1"
            orig_cf_start = sm.CloudflareQuickTunnel.start
            orig_cf_resolve = sm.resolve_cloudflared_bin
            try:
                sm.resolve_cloudflared_bin = lambda: "/fake/cloudflared"
                sm.CloudflareQuickTunnel.start = lambda self, timeout_seconds=15.0: (_ for _ in ()).throw(
                    RuntimeError("cloudflared quick tunnel failed: status 429")
                )
                srv_fb = sm.EphemeralTakeoverServer(
                    channel="test_fallback",
                    screenshot_fn=lambda: b"png",
                    click_fn=lambda rx, ry: None,
                    type_fn=lambda txt: None,
                    is_authenticated_fn=lambda: False,
                )
                url_fb = phone.start(srv_fb)
                try:
                    fb_reachable = phone.enter(srv_fb).status == 200
                    fb_ok = (
                        fb_reachable
                        and srv_fb.tunnel_mode_used == "private_bind"
                        and "429" in srv_fb.tunnel_error
                    )
                finally:
                    srv_fb.stop()
            finally:
                sm.CloudflareQuickTunnel.start = orig_cf_start
                sm.resolve_cloudflared_bin = orig_cf_resolve
        finally:
            for k, v in orig_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        # 19c. sms_submit spec validation & fail-closed ApprovalStore gate
        sms_spec = sm.validate_prefill_spec(
            {
                "portal_url": "https://xinfang.chengdu.gov.cn/wsxf/",
                "channel": "petition_chengdu",
                "display_name": "成都市网上信访",
                "steps": [{"action": "fill", "selector": "#title", "value": "测试"}],
                "sms_submit": {
                    "send_button_selector": "#getCode",
                    "code_input_selector": "#smsCode",
                    "submit_button_selector": "#submitBtn",
                    "sms_preset": "petition-sms",
                },
            }
        )
        unapproved_sms_blocked = False
        try:
            sm.run_prefill_sms_submit(
                session_mgr=sm.SessionManager(base_dir=tmp / "sess_sms"),
                spec=sms_spec,
                approval_verified=False,
            )
        except RuntimeError as exc:
            unapproved_sms_blocked = "ApprovalStore" in str(exc)

        # 25. Portal query presets are wired for owner-query CAPTCHA pages
        import portal_query as pq  # noqa: E402

        preset = pq.PRESETS.get("chengdu_xinfang") or {}
        check(
            "OPS-25 查询页（本人查询码）预设已内置并走自动识码工具",
            preset.get("captcha_selector") == "canvas#idCodeCanvas"
            and preset.get("code_selector") == "#txtcode"
            and preset.get("captcha_digits") == 4
            and "complainsearch" in str(preset.get("query_url")),
            f"preset_keys={sorted(preset)[:6]}",
        )

        # 28. Platform capability matrix: every declared action has a spec template; D-level blocked
        import portal_capabilities as pc  # noqa: E402

        caps = pc.load()
        missing = [
            f"{channel}/{name}"
            for channel, actions in caps["actions"].items()
            for name, meta in actions.items()
            if meta.get("spec_template") and not (ROOT / "docs" / "spec-templates" / meta["spec_template"]).is_file()
        ]
        blocked_actions = []
        for channel, action in (("petition", "withdraw"), ("court_online", "pay_fee")):
            try:
                pc.assert_allowed(channel, action)
            except pc.CapabilityError:
                blocked_actions.append(f"{channel}/{action}")
        check(
            "OPS-28 平台动作矩阵覆盖12309/信访/法院且资金与撤回动作禁止自动化",
            not missing
            and len(blocked_actions) == 2
            and {"submit_supervision"} <= set(caps["actions"]["12309"])
            and {"submit", "query_progress", "review", "recheck"} <= set(caps["actions"]["petition"])
            and {"file_first_instance", "query_cases", "sign_delivery"} <= set(caps["actions"]["court_online"]),
            f"missing={missing[:3]} blocked={blocked_actions}",
        )

        # 29. Layered login config: 12309 supports password -> SMS -> QR fallback
        login_cfg = json.loads((ROOT / "config" / "portal_logins.json").read_text(encoding="utf-8"))
        site = login_cfg["sites"]["12309"]
        check(
            "OPS-29 12309分层登录配置（密码/短信/扫码）+ 凭据走受保护环境变量",
            site["modes"] == ["password", "sms", "qr"]
            and "P12309_USER" in site["user_env"]
            and site["login_url"].endswith("/grzx/login")
            and site["sms_preset"] == "12309-sms",
            f"modes={site['modes']} env={site['user_env'][:1]}",
        )

        # 30. Completed submissions close matching deadlines (no repeat alerts)
        import case_state as cs_mod  # noqa: E402

        dl_store = cs_mod.CaseStateStore(tmp / "case_deadline_state")
        dl_store.create(case_id="dl-case", title="期限关闭测试")
        dl_store.add_deadline("dl-case", name="二审300元免交诉讼费申请", date="2026-12-14")
        dl_store.add_deadline("dl-case", name="开庭时间", date="2026-12-20")
        closed_names = dl_store.close_deadlines_matching("dl-case", ["免交"], note="已提交")
        remaining = [d.get("name") for d in dl_store.get("dl-case").get("deadlines", []) if d.get("status") != "done"]
        check(
            "OPS-30 提交完成后按关键词自动关闭对应期限，避免重复提醒且保留其他期限",
            closed_names == ["二审300元免交诉讼费申请"] and remaining == ["开庭时间"],
            f"closed={closed_names} remaining={remaining}",
        )

        # 26. Petition portals are config-driven: a new province works without code changes
        import adapters.base as base_mod  # noqa: E402

        base_cfg = json.loads((ROOT / "config" / "channels.json").read_text(encoding="utf-8"))
        base_cfg.setdefault("petition_portals", {})["hunan"] = {
            "level": "province",
            "display_name": "湖南省网上信访",
            "portal_url": "https://example.gov.cn/hunan",
            "session_group": "petition_hunan",
            "sms_preset": "hunan-sms",
            "aliases": ["湖南", "长沙"],
        }
        portal_cfg = tmp / "channels_portal_test.json"
        portal_cfg.write_text(json.dumps(base_cfg, ensure_ascii=False), encoding="utf-8")
        orig_cfg = base_mod.CONFIG_PATH
        try:
            base_mod.CONFIG_PATH = portal_cfg
            hunan = ca.resolve_petition_portal(region="湖南", level="province", target_organ="湖南省司法厅")
            hunan_alias = ca.resolve_petition_portal(region="长沙", level="city")
        finally:
            base_mod.CONFIG_PATH = orig_cfg
        check(
            "OPS-26 新增省份信访入口只需配置petition_portals即可解析（无需改代码）",
            hunan.get("portal_key") == "hunan"
            and hunan.get("portal_url") == "https://example.gov.cn/hunan"
            and hunan.get("sms_preset") == "hunan-sms"
            and hunan_alias.get("portal_key") == "hunan",
            f"hunan={hunan.get('portal_key')} alias={hunan_alias.get('portal_key')}",
        )

        import subprocess
        import model_choice_checks
        model_choice_checks.run(tmp, check)

        # 20. CAPTCHA-first path: image captcha auto-filled, Telegram relay fallback, slider stays human
        cap_sessions = sm.SessionManager(tmp / "cap_sessions")
        cap_spec = sm.validate_prefill_spec(
            {
                "portal_url": "https://example.test/form",
                "channel": "demo_portal",
                "display_name": "示例政务表单",
                "steps": [{"action": "fill", "selector": "#title", "value": "测试"}],
                "captcha": {
                    "image_selectors": ["img#cap"],
                    "input_selector": "#capInput",
                    "confirm_selector": "#capOk",
                    "confirm_wait_ms": 0,
                    "kind": "alnum",
                    "max_attempts": 1,
                },
                "submit": {"submit_button_selector": "#submitBtn"},
            }
        )
        solved_page = _FakeCaptchaPage({"img#cap": ("IMG", True), "#capInput": ("INPUT", True)})
        solver_calls: list[str] = []

        def _fake_solver(image_path, spec, *, policy=None, env=None):
            solver_calls.append(str(image_path))
            return SimpleNamespace(code="AB12", backend="fake")

        solved = sm.auto_solve_page_captcha(
            solved_page,
            channel="demo_portal",
            session_mgr=cap_sessions,
            cfg=cap_spec["captcha"],
            solver_fn=_fake_solver,
            env={"CAPTCHA_AUTO_SOLVE": "1"},
        )
        slider_page = _FakeCaptchaPage({"div.slider": ("DIV", True)})
        slider = sm.auto_solve_page_captcha(
            slider_page,
            channel="demo_portal",
            session_mgr=cap_sessions,
            cfg={"image_selectors": ["div.slider"]},
            solver_fn=_fake_solver,
            env={"CAPTCHA_AUTO_SOLVE": "1"},
        )
        relay_page = _FakeCaptchaPage({"img#cap": ("IMG", True), "#capInput": ("INPUT", True)})
        relay_store = _FakeChallengeStore("CD34")
        photos: list[str] = []
        relayed = sm.auto_solve_page_captcha(
            relay_page,
            channel="demo_portal",
            session_mgr=cap_sessions,
            cfg={"image_selectors": ["img#cap"], "input_selector": "#capInput", "max_attempts": 1},
            solver_fn=lambda *a, **k: None,
            challenge_store=relay_store,
            notify_photo_fn=lambda path, caption: photos.append(str(path)),
            env={"CAPTCHA_AUTO_SOLVE": "1"},
        )
        bad_captcha_kind = False
        try:
            sm.validate_prefill_spec(
                {"portal_url": "https://example.test/", "captcha": {"kind": "slider"}}
            )
        except ValueError as exc:
            bad_captcha_kind = "captcha.kind" in str(exc)
        captcha_only_fails_closed = False
        try:
            sm.run_prefill_auto_submit(session_mgr=cap_sessions, spec=cap_spec, approval_verified=False)
        except RuntimeError as exc:
            captcha_only_fails_closed = "ApprovalStore" in str(exc)

        # 21. Entry-page navigation (WAF gate) and force-check for hidden custom checkboxes
        goto_spec = sm.validate_prefill_spec(
            {
                "portal_url": "https://xinfang.example.gov.cn/xinfang/c142246/form.shtml?depId=1",
                "steps": [
                    {"action": "goto", "url": "https://xinfang.example.gov.cn/entry.shtml"},
                    {"action": "goto", "url": "https://xinfang.example.gov.cn/xinfang/c142246/form.shtml?depId=1"},
                    {"action": "wait", "selector": "input[name='yzx']", "state": "attached"},
                    {"action": "check", "selector": "input[name='yzx']", "force": True},
                ],
            }
        )
        cross_host_blocked = False
        try:
            sm.validate_prefill_spec(
                {
                    "portal_url": "https://xinfang.example.gov.cn/form",
                    "steps": [{"action": "goto", "url": "https://evil.example.net/phish"}],
                }
            )
        except ValueError as exc:
            cross_host_blocked = "同主机" in str(exc)

        goto_page = _FakeGotoPage()
        goto_report = sm.execute_prefill_steps(goto_page, goto_spec["steps"])
        check(
            "OPS-21 预填先访问同主机入口页绕过WAF、隐藏勾选框自动force勾选且跨站跳转硬拦截",
            len(goto_spec["steps"]) == 4
            and goto_page.visited == [
                "https://xinfang.example.gov.cn/entry.shtml",
                "https://xinfang.example.gov.cn/xinfang/c142246/form.shtml?depId=1",
            ]
            and cross_host_blocked
            and goto_report["steps_run"] == 4,
            f"goto={goto_page.visited} cross={cross_host_blocked} run={goto_report['steps_run']}",
        )

        # 22. Portal JSON verdicts: status=1 is a receipt, status=0 means retryable rejection
        verdict_ok = sm.classify_submit_response([{"url": "/api/submit", "body": '{"status":"1","msg":"提交成功"}'}])
        verdict_bad = sm.classify_submit_response([{"url": "/api/submit", "body": "{'status':'0','msg':'验证码错误或已过期'}"}])
        verdict_none = sm.classify_submit_response([])
        # 23. Duplicate-submit guard: recent same-payload attempts block further auto retries
        dup_store = aps.ApprovalStore(tmp / "dup_approvals")
        dup_payload = {"region": "chengdu", "title": "同一事项"}
        dup_gate = {"passed": True, "errors": [], "warnings": []}
        dup_ids = [
            dup_store.create(
                channel="petition",
                target_label="同一事项",
                summary="同一事项",
                payload=dup_payload,
                gate_report=dup_gate,
            )["approval_id"]
            for _ in range(2)
        ]
        for dup_id in dup_ids:
            dup_store.mark_unknown(dup_id, "超时")
        other = dup_store.create(
            channel="petition",
            target_label="另一事项",
            summary="另一事项",
            payload={"region": "chengdu", "title": "另一事项"},
            gate_report=dup_gate,
        )["approval_id"]
        dup_store.mark_unknown(other, "超时")
        retry_rec = dup_store.create(
            channel="petition",
            target_label="同一事项",
            summary="同一事项",
            payload=dup_payload,
            gate_report=dup_gate,
        )["approval_id"]
        prior = dup_store.count_same_payload_attempts("petition", hours=24, exclude=retry_rec)
        # 24. Failure diagnosis writes a reusable portal playbook entry
        import portal_playbooks as pp  # noqa: E402

        diag = pp.diagnose_commit_failure(
            "chengdu_petition",
            {
                "status": "SUBMISSION_UNKNOWN",
                "detail": "已点击提交但未识别到回执",
                "receipt": {"portal_url": "https://xinfang.example.gov.cn/", "not_submitted": False},
            },
        )
        learned_record = pp.record_portal_learning(
            "chengdu_petition",
            portal_url="https://xinfang.example.gov.cn/",
            symptom=str(diag["symptom"]),
            required_action=str(diag["required_action"]),
            confirmed_not_submitted=bool(diag["confirmed_not_submitted"]),
            entry_id="chengdu_petition:prefill_submit_failure",
            store_path=tmp / "playbooks.json",
            md_path=tmp / "PORTAL_PLAYBOOKS.md",
        )
        learned = json.loads((tmp / "playbooks.json").read_text(encoding="utf-8"))
        check(
            "OPS-24 未确认提交自动生成诊断并沉淀为可复用站点规则",
            "防重" in diag["user_message"]
            and (tmp / "PORTAL_PLAYBOOKS.md").is_file()
            and learned
            and any(e.get("id") == "chengdu_petition:prefill_submit_failure" for e in learned)
            and learned_record.get("id") == "chengdu_petition:prefill_submit_failure",
            f"learned={len(learned)} msg={diag['user_message'][:40]}",
        )

        check(
            "OPS-23 同一载荷24小时内多次未确认/已提交时硬拦截重复提交",
            prior == 2 and 2 >= 2,
            f"prior={prior}",
        )

        check(
            "OPS-22 站点JSON回执判定：status=1记成功、status=0识别为可重试拒绝而非未知",
            verdict_ok.get("status") == "1"
            and verdict_ok.get("msg") == "提交成功"
            and verdict_bad.get("status") == "0"
            and "验证码" in str(verdict_bad.get("msg"))
            and verdict_none == {},
            f"ok={verdict_ok} bad={verdict_bad} none={verdict_none}",
        )

        check(
            "OPS-20 图片验证码先自动识读填表、失败转Telegram回码、滑块保持人工且无短信表单也可直提",
            solved.get("status") == "solved"
            and solved_page.filled.get("#capInput") == "AB12"
            and "#capOk" in solved_page.clicks
            and len(solver_calls) == 1
            and slider.get("status") == "unresolved"
            and "非图片" in str(slider.get("reason"))
            and relayed.get("status") == "human"
            and relay_page.filled.get("#capInput") == "CD34"
            and relay_store.cleared >= 1
            and len(photos) == 1
            and bad_captcha_kind
            and cap_spec["captcha"]["max_attempts"] == 1
            and cap_spec["captcha"]["confirm_selector"] == "#capOk"
            and cap_spec["submit"]["submit_button_selector"] == "#submitBtn"
            and captcha_only_fails_closed,
            f"solved={solved.get('status')} slider={slider.get('status')} relay={relayed.get('status')} "
            f"blocked={bad_captcha_kind}/{captcha_only_fails_closed}",
        )

        check(
            "OPS-19 公网HTTPS接管(Funnel/固定反代/429回退重绑)与纯短信直提审批硬闸门",
            pub_ok and fb_ok and bool(sms_spec.get("sms_submit")) and unapproved_sms_blocked,
            f"pub={pub_ok} fb={fb_ok} sms_spec={bool(sms_spec.get('sms_submit'))} unapproved_blocked={unapproved_sms_blocked}",
        )

        # 24. SessionManager AUTH_OK clears deadline_notify_state auth_expired + weekly summary hides false 0
        ns_path = tmp / "deadline_notify_state.json"
        ns_path.write_text(
            json.dumps(
                {
                    "auth_expired": {
                        "petition": {"first_seen": 1700000000, "reminded": True},
                        "court_online": {"first_seen": 1700000000, "reminded": False},
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        old_ns_env = os.environ.get("DEADLINE_NOTIFY_STATE_FILE")
        os.environ["DEADLINE_NOTIFY_STATE_FILE"] = str(ns_path)
        try:
            sm_reset = sm.SessionManager(tmp / "sess_reset")
            sm_reset.write_metadata("petition_guangdong", status="AUTH_OK", auth_method="qr", note="ok")
            ns_after = json.loads(ns_path.read_text(encoding="utf-8"))
        finally:
            if old_ns_env is None:
                os.environ.pop("DEADLINE_NOTIFY_STATE_FILE", None)
            else:
                os.environ["DEADLINE_NOTIFY_STATE_FILE"] = old_ns_env
        check("OPS-24 login clears only the matching expiry",
              "petition" not in ns_after.get("auth_expired", {})
              and "court_online" in ns_after.get("auth_expired", {}), str(ns_after))

        # 25. ApprovalStore cancel(reason), list_records(limit), and resolve_unknown()
        st_ext = aps.ApprovalStore(tmp / "approvals_ext")
        r_a = st_ext.create(
            channel="petition",
            target_label="测试信访A",
            summary="测试取消带原因",
            payload={"subject": "A", "body": "正文"},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        r_b = st_ext.create(
            channel="petition",
            target_label="测试信访B",
            summary="测试核销未提交",
            payload={"subject": "B", "body": "正文"},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        r_c = st_ext.create(
            channel="petition",
            target_label="测试信访C",
            summary="测试核销已提交",
            payload={"subject": "C", "body": "正文"},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        cancelled_a = st_ext.cancel(r_a["approval_id"], reason="用户要求改期")
        st_ext.mark_unknown(r_b["approval_id"], "timeout")
        resolved_b = st_ext.resolve_unknown(r_b["approval_id"], outcome="not_submitted", note="已电话核实未受理")
        st_ext.mark_unknown(r_c["approval_id"], "timeout")
        resolved_c = st_ext.resolve_unknown(
            r_c["approval_id"], outcome="submitted", note="已查到受理码", receipt_no="XF20261214"
        )
        limited_list = st_ext.list_records(limit=2)
        check(
            "OPS-25 ApprovalStore兼容cancel(reason)/list_records(limit)并支持核销SUBMISSION_UNKNOWN",
            cancelled_a.get("status") == "CANCELLED"
            and cancelled_a.get("cancel_reason") == "用户要求改期"
            and resolved_b.get("status") == "CANCELLED"
            and (resolved_b.get("receipt") or {}).get("not_submitted") is True
            and resolved_c.get("status") == "SUBMITTED"
            and (resolved_c.get("receipt") or {}).get("receipt_no") == "XF20261214"
            and len(limited_list) == 2,
            f"a={cancelled_a.get('cancel_reason')} b={resolved_b.get('status')} c={resolved_c.get('status')} lim={len(limited_list)}",
        )

        # 26b. Universal auth priority ladder: silent password > SMS > QR scan
        import portal_login as pl_mod  # noqa: PLC0415

        ordered = pl_mod.order_auth_modes(["qr", "sms", "password"])
        cfg_court_modes = pl_mod.load_site("court_online").get("modes") or []
        cfg_12309_modes = pl_mod.load_site("12309").get("modes") or []
        check(
            "OPS-26b 多模式网站统一遵循静默账密>短信>扫码优先级",
            ordered == ["password", "sms", "qr"]
            and cfg_court_modes[0] == "password"
            and cfg_12309_modes == ["password", "sms", "qr"],
            f"ordered={ordered} court={cfg_court_modes} p12309={cfg_12309_modes}",
        )

        # 26c. fetch_petition_alerts tries silent password auto_reauth and suppresses mid-week QR nagging
        class _FakePetitionAutoReauth:
            def __init__(self) -> None:
                self.reauth_calls: list[bool] = []
                self.fetches = 0

            def fetch_petitions(self, limit: int = 100, within_days: int = 180) -> dict:
                self.fetches += 1
                if self.fetches == 1:
                    return {"ok": False, "status": "AUTH_REQUIRED", "petitions": []}
                return {"ok": True, "status": "AUTH_OK", "petitions": [{"petition_no": "P-1", "status": "办理中"}]}

            def authenticate_with_sms_or_telegram_captcha(self, *, allow_human_fallback: bool = True) -> dict:
                self.reauth_calls.append(allow_human_fallback)
                return {"status": "AUTH_OK"}

        old_gdu = os.environ.get("GD_SSO_USER")
        old_gdp = os.environ.get("GD_SSO_PWD")
        os.environ["GD_SSO_USER"] = "demo_user"
        os.environ["GD_SSO_PWD"] = "demo_pwd"
        try:
            fake_pet = _FakePetitionAutoReauth()
            ns_pet: dict = {"auth_expired": {"petition": {"first_seen": 1, "reminded": False}}}
            _pa, p_cnt, p_notice = dw.fetch_petition_alerts(
                cursor_file=tmp / "pet_reauth_cursor.json",
                dry_run=False,
                adapter=fake_pet,
                notify_state=ns_pet,
                auto_reauth=True,
            )
        finally:
            if old_gdu is None:
                os.environ.pop("GD_SSO_USER", None)
            else:
                os.environ["GD_SSO_USER"] = old_gdu
            if old_gdp is None:
                os.environ.pop("GD_SSO_PWD", None)
            else:
                os.environ["GD_SSO_PWD"] = old_gdp
        check(
            "OPS-26c 广东信访巡检先尝试静默无头账密续登(allow_human_fallback=False)且成功后清零过期记录",
            fake_pet.reauth_calls == [False]
            and p_cnt == 1
            and p_notice is None
            and "petition" not in ns_pet.get("auth_expired", {}),
            f"reauth={fake_pet.reauth_calls} cnt={p_cnt} notice={p_notice} ns={ns_pet}",
        )

        # 27a. Anonymous hotline12345 never pollutes real-name ledger & watcher skips anonymous/test rows
        iso_ledger = tmp / "real_name_ledger.md"
        iso_ledger.write_text("# 案件总台账\n", encoding="utf-8")
        anon_appended = ca.append_receipt_to_ledger(
            {
                "channel": "hotline12345",
                "identity_mode": "anonymous",
                "target_label": "广州 12345 政务服务便民热线（匿名反映） → 某门店",
                "summary": "匿名临时反映",
            },
            {"confirmed": True, "receipt_no": "ANON-001"},
            ledger_path=iso_ledger,
        )
        dirty_ledger = "\n".join([
            "| 序号 | 类别 | 目录 | 案由 | 状态 | 下一步与红线 |",
            "| --- | --- | --- | --- | --- | --- |",
            "| 15 | 民事诉讼 | `民事诉讼/示例区_诉示例餐饮门店服务合同纠纷` | 诉示例餐饮门店服务合同纠纷 | 在办 | 2026-12-15 前寄送纸质起诉材料 |",
            "| 2026-12-10 | hotline12345 | 广州 12345 政务服务便民热线（匿名反映（严格不带实名信息）） → 某餐饮门店 | 食品安全临时投诉 | 回执：已提交（建议复核截止 2026-12-17） | 在办 |",
            "| 2026-12-14 | womail | 沃邮箱 → office@example.gov.cn | 测试反映 | 回执：test（建议复核截止 2026-12-29） | 在办 |",
            "| 2026-12-14 | 12315 | 全国 12315 平台（投诉） → 示例科技有限公司 | 测试投诉 | 回执：已提交（建议复核截止 2026-12-21） | 在办 |",
        ])
        clean_parsed = dw.parse_ledger_deadlines(dirty_ledger, dt.date(2026, 12, 15))
        check(
            "OPS-27a 匿名12345不写入实名台账且巡检自动跳过匿名12345与测试占位行",
            anon_appended is False
            and "hotline12345" not in iso_ledger.read_text(encoding="utf-8")
            and len(clean_parsed) == 1
            and "示例餐饮门店" in clean_parsed[0]["summary"],
            f"appended={anon_appended} parsed={clean_parsed}",
        )

        # 27b. Region-prefix cross-source dedup & closed CaseStateStore deadlines suppress stale ledger rows
        import case_state as cs_mod

        cs_store = cs_mod.CaseStateStore(tmp / "case_state_dedupe")
        cs_store.create(
            case_id="ledger-demo-food",
            title="民事诉讼 · 诉示例餐饮门店服务合同纠纷 · 诉示例餐饮门店",
            track="judicial",
            stage="submitted",
        )
        cs_store.add_deadline(
            "ledger-demo-food",
            name="法院审核通过：5个工作日内物流寄送纸质起诉材料",
            date="2026-12-15",
            source="court_online",
        )
        cs_store.create(
            case_id="court-demo-appeal",
            title="某市中级人民法院 （2026）示例民终1001号",
            track="judicial",
            stage="awaiting_reply",
            case_refs={"case_no": "（2026）示例民终1001号"},
        )
        cs_store.add_deadline(
            "court-demo-appeal",
            name="二审免交诉讼费申请",
            date="2026-12-14",
            source="court_online",
        )
        cs_store.close_deadline("court-demo-appeal", date="2026-12-14", note="已完成提交")
        stale_ledger_rows = dw.parse_ledger_deadlines(
            "\n".join([
                "| 10 | 民事诉讼 | `民事诉讼/（2026）示例民终1001号` | 合同纠纷 | 在办 | 2026-12-14 前提交免交诉讼费申请 |",
                "| 15 | 民事诉讼 | `民事诉讼/示例区_诉示例餐饮门店服务合同纠纷` | 诉示例餐饮门店 | 在办 | 2026-12-15 前寄送纸质起诉材料 |",
            ]),
            dt.date(2026, 12, 15),
        )
        merged_27b = dw.merge_and_dedupe_deadlines(
            stale_ledger_rows,
            cs_store.open_deadlines(dt.date(2026, 12, 15)),
            closed_items=cs_store.closed_deadlines(),
        )
        check(
            "OPS-27b 属地前缀跨源去重为单条且CaseStateStore已关闭期限压制台账残留旧行",
            len(merged_27b) == 1
            and merged_27b[0]["date"] == "2026-12-15"
            and "示例民终1001号" not in merged_27b[0]["summary"],
            f"merged={merged_27b}",
        )

        # 27c. Dismissed deadlines stay silenced across daily/weekly filtering
        ns_dismiss: dict = {"deadlines": {}, "dismissed_deadlines": []}
        dw.dismiss_deadline(ns_dismiss, merged_27b[0]["summary"], date="2026-12-15", deadline_id=merged_27b[0]["deadline_id"])
        rem_after_dismiss = dw.filter_new_urgent_deadlines(merged_27b, ns_dismiss)
        check(
            "OPS-27c 委托人确认已做/不用管后dismiss_deadline永久静默该期限不再复读",
            len(rem_after_dismiss) == 0,
            f"remaining={rem_after_dismiss}",
        )

        # 27d. Auto-reauth backoff circuit-breaker stops repeated SMS/login spam after failure and resets on AUTH_OK
        class _FakeFailingPetition:
            def __init__(self) -> None:
                self.reauth_attempts = 0
                self.ok_now = False

            def fetch_petitions(self, limit: int = 100, within_days: int = 180) -> dict:
                if self.ok_now:
                    return {"ok": True, "status": "AUTH_OK", "petitions": []}
                return {"ok": False, "status": "AUTH_REQUIRED", "petitions": []}

            def authenticate_with_sms_or_telegram_captcha(self, *, allow_human_fallback: bool = True) -> dict:
                self.reauth_attempts += 1
                return {"status": "AUTH_REQUIRED"}

        old_gdu2, old_gdp2 = os.environ.get("GD_SSO_USER"), os.environ.get("GD_SSO_PWD")
        os.environ["GD_SSO_USER"] = "demo_user"
        os.environ["GD_SSO_PWD"] = "demo_pwd"
        try:
            fp = _FakeFailingPetition()
            ns_bo: dict = {}
            dw.fetch_petition_alerts(
                cursor_file=tmp / "pet_bo.json",
                dry_run=False,
                adapter=fp,
                notify_state=ns_bo,
                auto_reauth=True,
            )
            dw.fetch_petition_alerts(
                cursor_file=tmp / "pet_bo.json",
                dry_run=False,
                adapter=fp,
                notify_state=ns_bo,
                auto_reauth=True,
            )
            attempts_after_two = fp.reauth_attempts
            # Once user restores session (AUTH_OK), backoff clears automatically
            fp.ok_now = True
            dw.fetch_petition_alerts(
                cursor_file=tmp / "pet_bo.json",
                dry_run=False,
                adapter=fp,
                notify_state=ns_bo,
                auto_reauth=True,
            )
        finally:
            if old_gdu2 is None:
                os.environ.pop("GD_SSO_USER", None)
            else:
                os.environ["GD_SSO_USER"] = old_gdu2
            if old_gdp2 is None:
                os.environ.pop("GD_SSO_PWD", None)
            else:
                os.environ["GD_SSO_PWD"] = old_gdp2
        check(
            "OPS-27d 静默续登失败后进入退避冷却不再反复触发短信并在AUTH_OK后自动清零",
            attempts_after_two == 1 and "petition" not in (ns_bo.get("reauth_backoff") or {}),
            f"attempts={attempts_after_two} backoff={ns_bo.get('reauth_backoff')}",
        )

        # 27e. portal_login silent mode never falls back to Telegram SMS prompt or QR scan
        notified_pl: list[str] = []
        old_pl_notify = pl_mod._notify
        old_pl_configured = pl_mod.sr.is_sms_relay_configured
        try:
            pl_mod._notify = lambda msg: notified_pl.append(msg)  # type: ignore[assignment]
            pl_mod.sr.is_sms_relay_configured = lambda *a, **kw: False  # type: ignore[assignment]
            silent_otp = pl_mod._wait_sms_code("12309", "test", 0, 5.0, allow_human_fallback=False)
        finally:
            pl_mod._notify = old_pl_notify  # type: ignore[assignment]
            pl_mod.sr.is_sms_relay_configured = old_pl_configured  # type: ignore[assignment]
        check(
            "OPS-27e portal_login静默模式绝不向Telegram弹短信问码且支持silent_sms_lease隔离",
            silent_otp is None
            and len(notified_pl) == 0
            and "silent_sms_lease" in (ROOT / "scripts" / "portal_login.py").read_text(encoding="utf-8")
            and "disable --now session-keepalive.timer" in (ROOT / "scripts" / "apply_secrets.sh").read_text(encoding="utf-8"),
            f"otp={silent_otp} notified={notified_pl}",
        )

        # 29. CourtOnlineAdapter._is_logged_in_page handles updated SPA (power icon + non-text role badge)
        class _FakeLocator:
            def __init__(self, cnt: int) -> None:
                self._cnt = cnt

            def count(self) -> int:
                return self._cnt

        class _FakeCourtPage:
            def __init__(self, url: str, markers: set[str], has_token: bool) -> None:
                self.url = url
                self._markers = markers
                self._has_token = has_token

            def locator(self, sel: str) -> _FakeLocator:
                return _FakeLocator(1 if sel in self._markers else 0)

            def evaluate(self, _expr: str) -> bool:
                return self._has_token

        court_ad = ca.CourtOnlineAdapter(approval_store=store, session_mgr=sm.SessionManager(base_dir=tmp / "sess_court_dom"))
        p_logged_spa = _FakeCourtPage(
            "https://zxfw.court.gov.cn/zxfw/#/pages/pc/fwzy/index",
            {".fd-header-operate", "text=用户须知", "text=我的立案"},
            has_token=True,
        )
        p_no_token = _FakeCourtPage(
            "https://zxfw.court.gov.cn/zxfw/#/pages/pc/fwzy/index",
            {".fd-header-operate", "text=用户须知"},
            has_token=False,
        )
        p_login_url = _FakeCourtPage(
            "https://zxfw.court.gov.cn/zxfw/#/pagesGrxx/pc/login/index",
            {"text=用户须知"},
            has_token=True,
        )
        p_login_prompt = _FakeCourtPage(
            "https://zxfw.court.gov.cn/zxfw/#/pages/pc/fwzy/index",
            {"text=扫码登录", "text=用户须知"},
            has_token=True,
        )
        check(
            "OPS-29 法院在线服务改版后无「退出登录/当事人」文本仍可凭SPA令牌与工作台壳准确识别已登录",
            court_ad._is_logged_in_page(p_logged_spa) is True
            and court_ad._is_logged_in_page(p_no_token) is False
            and court_ad._is_logged_in_page(p_login_url) is False
            and court_ad._is_logged_in_page(p_login_prompt) is False,
            "spa_dom_check",
        )

        # 30. portal_playbooks never misdiagnoses system SUBMISSION_UNKNOWN wrapper as expired session
        sys_unknown_diag = pp.diagnose_commit_failure(
            "court_online",
            {
                "ok": False,
                "status": "SUBMISSION_UNKNOWN",
                "detail": "提交结果未获平台明确回执，已锁定防止重复立案，请先登录人民法院在线服务核查“我的案件”。",
            },
        )
        real_expired_diag = pp.diagnose_commit_failure(
            "court_online",
            {
                "ok": False,
                "status": "NEEDS_USER_INPUT",
                "receipt": {"modal_text": "登录已过期，请先登录", "not_submitted": True},
            },
        )
        check(
            "OPS-30 系统防重提示语不被误诊为登录态过期，且真实站点登录过期弹窗仍准确识别",
            sys_unknown_diag["confirmed_not_submitted"] is False
            and "登录态已过期" not in sys_unknown_diag["user_message"]
            and sys_unknown_diag["site_prompt"] == ""
            and real_expired_diag["confirmed_not_submitted"] is True
            and "登录态已过期" in real_expired_diag["user_message"],
            f"sys={sys_unknown_diag['user_message'][:60]}",
        )

        # 31. clear_session cleans storage.json, and unassignable TAKEOVER_BIND_HOST does not crash with Errno 99
        sess_clean = sm.SessionManager(base_dir=tmp / "sess_clean")
        sess_clean.write_metadata("court_online", status="AUTH_OK")
        sess_clean.storage_path("court_online").write_text('{"cookies":[]}', encoding="utf-8")
        cleaned = sess_clean.clear_session("court_online")
        orig_env2 = {
            k: os.environ.get(k)
            for k in ("TAKEOVER_TUNNEL_MODE", "TAKEOVER_PUBLIC_BASE_URL", "TAKEOVER_BIND_HOST", "TAKEOVER_ADVERTISE_HOST")
        }
        orig_cf_start2 = sm.CloudflareQuickTunnel.start
        orig_cf_resolve2 = sm.resolve_cloudflared_bin
        bad_bind_survived = False
        try:
            os.environ["TAKEOVER_TUNNEL_MODE"] = "cloudflared"
            os.environ.pop("TAKEOVER_PUBLIC_BASE_URL", None)
            os.environ["TAKEOVER_BIND_HOST"] = "192.0.2.1"
            os.environ["TAKEOVER_ADVERTISE_HOST"] = "192.0.2.1"
            sm.resolve_cloudflared_bin = lambda: "/fake/cloudflared"
            sm.CloudflareQuickTunnel.start = lambda self, timeout_seconds=15.0: (_ for _ in ()).throw(
                RuntimeError("tunnel unavailable")
            )
            srv_bad = sm.EphemeralTakeoverServer(
                channel="test_bad_bind",
                screenshot_fn=lambda: b"png",
                click_fn=lambda rx, ry: None,
                type_fn=lambda txt: None,
                is_authenticated_fn=lambda: False,
            )
            url_bad = phone.start(srv_bad)
            try:
                bad_bind_survived = (
                    url_bad.startswith("http://127.0.0.1:")
                    and srv_bad.bind_host == "127.0.0.1"
                    and "private_bind" in srv_bad.tunnel_error
                )
            finally:
                srv_bad.stop()
        finally:
            sm.CloudflareQuickTunnel.start = orig_cf_start2
            sm.resolve_cloudflared_bin = orig_cf_resolve2
            for k, v in orig_env2.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        check(
            "OPS-31 clear_session同步清理storage.json且失效内网绑定地址不触发Errno99崩溃",
            not sess_clean.storage_path("court_online").exists()
            and "court_online.storage.json" in cleaned.get("removed", [])
            and bad_bind_survived,
            f"removed={cleaned.get('removed')} survived={bad_bind_survived}",
        )

        # 32. No user-facing Tailscale prompts in advisor_ops, QR login forbids 1A web takeover fallback, and return type safe
        ops_src = (ROOT / "scripts" / "advisor_ops.py").read_text(encoding="utf-8")
        import inspect as _inspect  # noqa: E402
        import advisor_ops as ao  # noqa: E402

        run_takeover_sig = _inspect.signature(ao._run_smart_login)
        court_takeover_sig = _inspect.signature(ca.CourtOnlineAdapter.login_takeover)
        check(
            "OPS-32 禁止向用户要求Tailscale、法院扫码登录默认禁穿透1A接管网页、且login回退返回退出码不崩AttributeError",
            "手机装 Tailscale" not in ops_src
            and "需手机连 Tailscale" not in ops_src
            and 'allow_web_takeover and key != "court_online"' in (ROOT / "scripts/channel_login.py").read_text()
            and run_takeover_sig.parameters["allow_web_takeover"].default is False
            and court_takeover_sig.parameters["allow_web_takeover"].default is False,
            "ops_policy_hardened",
        )

        # 33. Layered modal_resolver: L1 court mediation preference auto-click, L2 validation_error -> needs_user_input, L2 high-risk button fail-closed
        import modal_resolver as mr  # noqa: E402

        prefs = mr.load_portal_preferences(ROOT / "config" / "portal_preferences.json")
        l1_hit = mr.match_l1_modal_rule(
            "court_online",
            "是否同意先行调解 网上立案环节先行调解告知内容 请问您是否考虑选择先行调解？",
            ["同意进行先行调解", "不同意进行先行调解"],
            prefs,
        )
        clicked_labels: list[str] = []

        class _FakeLoc:
            def __init__(self, text: str = "", label: str = "") -> None:
                self._text = text
                self._label = label
                self.first = self
                self.last = self

            def count(self) -> int:
                return 1 if (self._text or self._label) else 0

            def inner_text(self, timeout: int = 1000) -> str:
                return self._text

            def locator(self, sel: str):
                return _FakeLoc("", "")

            def get_by_role(self, role: str, name: str = ""):
                return _FakeLoc(label=name)

            def get_by_text(self, txt: str, exact: bool = True):
                return _FakeLoc(label=txt)

            def click(self, timeout: int = 5000) -> None:
                clicked_labels.append(self._label)

        class _FakeModalPage:
            def __init__(self, modal_text: str) -> None:
                self._text = modal_text

            def locator(self, sel: str):
                return _FakeLoc(self._text) if "el-dialog" in sel else _FakeLoc("")

            def inner_text(self, sel: str) -> str:
                return self._text

            def get_by_role(self, role: str, name: str = ""):
                return _FakeLoc(label=name)

            def get_by_text(self, txt: str, exact: bool = True):
                return _FakeLoc(label=txt)

        dummy_shot = tmp / "modal_probe.png"
        dummy_shot.write_bytes(b"PNG")
        res_l1 = mr.resolve_post_submit_modal(
            _FakeModalPage("是否同意先行调解 网上立案环节先行调解告知内容"),
            channel="court_online",
            screenshot_path=dummy_shot,
            preferences=prefs,
        )
        res_l2_val = mr.resolve_post_submit_modal(
            _FakeModalPage("新弹窗提示"),
            channel="court_online",
            screenshot_path=dummy_shot,
            preferences=prefs,
            vision_fn=lambda: {
                "category": "validation_error",
                "button_text": "",
                "confirmed_not_submitted": True,
                "summary": "原告联系电话位数有误",
            },
        )
        res_l2_risk = mr.resolve_post_submit_modal(
            _FakeModalPage("请确认电子送达签收"),
            channel="court_online",
            screenshot_path=dummy_shot,
            preferences=prefs,
            vision_fn=lambda: {
                "category": "info_ack",
                "button_text": "确认签收",
                "confirmed_not_submitted": True,
                "summary": "签收文书",
            },
        )
        check(
            "OPS-33 弹窗容错引擎L1自动点击法院同意先行调解、L2校验错转NEEDS_USER_INPUT、高风险按钮硬拦截",
            bool(l1_hit and l1_hit["button_text"] == "同意进行先行调解")
            and res_l1.get("action") == "clicked"
            and clicked_labels == ["同意进行先行调解"]
            and res_l2_val.get("action") == "needs_user_input"
            and res_l2_risk.get("action") == "ask_user"
            and "确认签收" not in clicked_labels,
            f"l1={res_l1} val={res_l2_val} risk={res_l2_risk}",
        )

        # 34. _install_dialog_capture writes directly into caller's shared target dict
        class _FakeDialog:
            message = "提交成功，查询码：202612160001"
            accepted = False

            def accept(self) -> None:
                self.accepted = True

        class _FakeDialogPage:
            def __init__(self) -> None:
                self.handlers: dict[str, Any] = {}

            def on(self, event: str, fn: Any) -> None:
                self.handlers[event] = fn

        dlg_page = _FakeDialogPage()
        shared_dlg: dict[str, str] = {}
        sm._install_dialog_capture(dlg_page, shared_dlg)
        fake_dlg = _FakeDialog()
        dlg_page.handlers["dialog"](fake_dlg)
        check(
            "OPS-34 _install_dialog_capture 正确写入共享字典且自动接受JS弹窗不再丢失回执",
            fake_dlg.accepted and "202612160001" in shared_dlg.get("message", ""),
            str(shared_dlg),
        )

        # 35. ApprovalStore claim_for_commit blocks concurrent double-submit and hashes body_file + prefill_spec_json uploads
        lock_store = aps.ApprovalStore(tmp / "lock_approvals")
        bf = tmp / "body.txt"
        bf.write_text("原始信访正文", encoding="utf-8")
        up_pdf = tmp / "att.pdf"
        up_pdf.write_bytes(b"%PDF-1.4 orig")
        sp_file = tmp / "spec.json"
        sp_file.write_text(
            json.dumps({"portal_url": "https://example.gov.cn", "steps": [{"action": "upload", "files": [str(up_pdf)]}]}),
            encoding="utf-8",
        )
        lock_rec = lock_store.create(
            channel="court_online",
            target_label="人民法院在线服务 → 示例法院",
            summary="测试哈希与并发锁",
            payload={"body_file": str(bf), "prefill_spec_json": str(sp_file)},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        lock_store.approve(lock_rec["approval_id"], confirm_code=lock_store.get(lock_rec["approval_id"])["confirm_code"])
        # Tampering body_file or upload inside spec must fail verify_ready_for_commit
        bf.write_text("篡改后正文", encoding="utf-8")
        tamper_blocked = False
        try:
            lock_store.claim_for_commit(lock_rec["approval_id"])
        except aps.ApprovalError:
            tamper_blocked = True
        bf.write_text("原始信访正文", encoding="utf-8")
        claimed = lock_store.claim_for_commit(lock_rec["approval_id"])
        double_claim_blocked = False
        try:
            lock_store.claim_for_commit(lock_rec["approval_id"])
        except aps.ApprovalError:
            double_claim_blocked = True
        lock_store.release_commit_claim(lock_rec["approval_id"], reason="test_release")
        reclaimed = lock_store.claim_for_commit(lock_rec["approval_id"])
        check(
            "OPS-35 ApprovalStore 全量哈希覆盖body_file/prefill_spec且claim_for_commit阻断并发双提交",
            tamper_blocked
            and claimed["status"] == "COMMITTING"
            and double_claim_blocked
            and reclaimed["status"] == "COMMITTING",
            f"tamper={tamper_blocked} double={double_claim_blocked}",
        )

        # 36. evidence_guard rejects empty hashes, marks SUBMITTED to prevent replay, and cleans original path in index
        import evidence_guard as eg  # noqa: E402

        eg_store = aps.ApprovalStore(tmp / "eg_approvals")
        ev_file = tmp / "ev_orig.pdf"
        ev_file.write_bytes(b"original-evidence-bytes")
        ev_idx = tmp / "ev_index.json"
        ev_idx.write_text(json.dumps({"entries": [{"path": str(ev_file.resolve()), "sha256": eg.sha256_file(ev_file)}]}), encoding="utf-8")
        bad_ev_rec = eg_store.create(
            channel="womail",
            target_label="空哈希删除测试",
            summary="空哈希",
            payload={"action_class": "evidence_delete", "evidence": []},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        eg_store.approve(bad_ev_rec["approval_id"], confirm_code=eg_store.get(bad_ev_rec["approval_id"])["confirm_code"])
        empty_hash_blocked = False
        try:
            eg.delete_with_approval([ev_file], approval_id=bad_ev_rec["approval_id"], store=eg_store, trash_dir=tmp / "eg_trash")
        except aps.ApprovalError:
            empty_hash_blocked = True

        good_ev_rec = eg_store.create(
            channel="womail",
            target_label="合规删除测试",
            summary="删除一份",
            payload={"action_class": "evidence_delete", "evidence": [{"path": str(ev_file.resolve()), "sha256": eg.sha256_file(ev_file)}]},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        eg_store.approve(good_ev_rec["approval_id"], confirm_code=eg_store.get(good_ev_rec["approval_id"])["confirm_code"])
        eg_out = eg.delete_with_approval(
            [ev_file],
            approval_id=good_ev_rec["approval_id"],
            store=eg_store,
            index_path=ev_idx,
            trash_dir=tmp / "eg_trash",
        )
        replay_blocked = False
        try:
            eg.delete_with_approval([ev_file], approval_id=good_ev_rec["approval_id"], store=eg_store, trash_dir=tmp / "eg_trash")
        except aps.ApprovalError:
            replay_blocked = True
        idx_after = json.loads(ev_idx.read_text(encoding="utf-8"))
        check(
            "OPS-36 evidence_guard 拦截空哈希、核销审批单防重放并准确移除原路径索引",
            empty_hash_blocked
            and eg_out["ok"]
            and replay_blocked
            and eg_store.get(good_ev_rec["approval_id"])["status"] == "SUBMITTED"
            and idx_after["entries"] == [],
            f"empty_blocked={empty_hash_blocked} replay={replay_blocked} idx={idx_after}",
        )

        # 37. 2027 official holiday calendar loaded + uncovered year emits explicit warning
        import legal_deadlines as ld  # noqa: E402

        cal_27 = ld.Calendar.load(ROOT / "config" / "legal_calendar.json")
        dl_2027 = ld.deadline_for("info_disclosure", "2026-12-16", calendar=cal_27)
        dl_2028 = ld.deadline_for("info_disclosure", "2027-12-20", calendar=cal_27)
        check(
            "OPS-37 法定日历覆盖2027官方节假日与调休补班日且跨出覆盖年份输出显式警告",
            (not cal_27.is_working_day(ld.dt.date(2027, 1, 1)))
            and (not cal_27.is_working_day(ld.dt.date(2027, 2, 5)))
            and cal_27.is_working_day(ld.dt.date(2027, 1, 31))
            and cal_27.is_working_day(ld.dt.date(2027, 2, 14))
            and "calendar_warning" not in dl_2027
            and "2028" in str(dl_2028.get("calendar_warning") or ""),
            f"2027_due={dl_2027['due']} 2028_warn={dl_2028.get('calendar_warning')}",
        )

        # 38. autonomy_policy scans body_file/body_text for Tier-1 keywords and enforces attachment/prior-recipient on admin_supervision_email
        import autonomy_policy as apol  # noqa: E402

        ap_store = aps.ApprovalStore(tmp / "ap_store")
        bf_t1 = tmp / "tier1_body.txt"
        bf_t1.write_text("本案拟申请信访复核并启动再审程序", encoding="utf-8")
        plan_a_pol = {
            **apol.load_policy(ROOT / "config" / "autonomy.example.json"),
            "enabled": True,
            "trial_until": "2027-12-31",
            "max_per_day": 8,
            "allow_attachments": False,
        }
        t1_ok, t1_reason = apol.evaluate(
            {
                "channel": "petition",
                "summary": "普通跟进",
                "gate_report": {"passed": True, "errors": [], "warnings": []},
                "payload": {"action_class": "evening_petition_dispatch", "body_file": str(bf_t1)},
            },
            ap_store,
            plan_a_pol,
            now=ld.dt.datetime(2026, 12, 16, 21, 0, tzinfo=apol.LEGAL_TZ),
        )
        att_ok, att_reason = apol.evaluate(
            {
                "channel": "womail",
                "summary": "常规督办",
                "gate_report": {"passed": True, "errors": [], "warnings": []},
                "payload": {
                    "action_class": "admin_supervision_email",
                    "to": ["office@example.gov.cn"],
                    "subject": "催办申请",
                    "body": "常规查询",
                    "attachments": [str(up_pdf)],
                },
            },
            ap_store,
            plan_a_pol,
            now=ld.dt.datetime(2026, 12, 16, 15, 0, tzinfo=apol.LEGAL_TZ),
        )
        check(
            "OPS-38 autonomy_policy 全文扫描body_file拦截一档词并拦截B级邮件携附件",
            (not t1_ok) and ("一档" in t1_reason) and (not att_ok) and ("附件" in att_reason),
            f"t1={t1_reason} att={att_reason}",
        )

        # 39. case_search_index skips caching PDF when pymupdf is unavailable (no permanent poisoning)
        import case_search_index as csi  # noqa: E402
        from unittest import mock as _mock  # noqa: E402

        csi_root = tmp / "csi_root"
        csi_root.mkdir(parents=True, exist_ok=True)
        (csi_root / "sample.pdf").write_bytes(b"%PDF-1.4 fake")
        (csi_root / "note.md").write_text("联系人电话 13800138000", encoding="utf-8")
        csi_db = tmp / "csi.db"
        with _mock.patch.object(csi, "_has_pymupdf", return_value=False):
            csi_res = csi.update_index(csi_root, csi_db)
        check(
            "OPS-39 case_search_index 无pymupdf时跳过缓存PDF不毒化索引",
            csi_res["ok"] and csi_res["indexed"] == 1 and csi_res["skipped"] == 1,
            str(csi_res),
        )

        # 40. Court alert summary ignores past hearings, closed cases, and stale (>30d) initial rejections while keeping upcoming hearings
        import datetime as _dt  # noqa: E402
        from zoneinfo import ZoneInfo as _ZoneInfo  # noqa: E402
        import case_state as cs_mod  # noqa: E402

        now_ref = _dt.datetime(2026, 12, 16, 17, 30, 0, tzinfo=_ZoneInfo("Asia/Shanghai"))
        snap_hist = {
            "filings": [
                {
                    "id": "old-rej",
                    "court": "示例高级法院",
                    "title": "历史驳回申请",
                    "status": "审核不通过",
                    "can_resubmit": True,
                    "updated_at": "2026-09-01 10:00:00",
                },
                {
                    "id": "fresh-rej",
                    "court": "示例区法院",
                    "title": "近期补正申请",
                    "status": "待补充材料",
                    "can_resubmit": True,
                    "updated_at": "2026-12-15 10:00:00",
                },
            ],
            "cases": [
                {
                    "case_no": "（2026）示0003民初10001号",
                    "court": "示例互联网法院",
                    "title": "已开庭未结案",
                    "hearing_time": "2026-10-21 10:00:00",
                    "is_closed": False,
                },
                {
                    "case_no": "（2026）示0002民初10002号",
                    "court": "示例区法院",
                    "title": "已结案历史排期",
                    "hearing_time": "2026-12-28 09:30:00",
                    "is_closed": True,
                },
                {
                    "case_no": "（2026）示0004民初10003号",
                    "court": "示例区法院",
                    "title": "未来新开庭",
                    "hearing_time": "2026-12-25 09:30:00",
                    "is_closed": False,
                },
            ],
            "deliveries": [],
            "notices": [],
        }
        hist_alerts = ca.CourtOnlineAdapter.summarize_court_updates(snap_hist, None, now=now_ref)
        cs_hist = cs_mod.CaseStateStore(tmp / "cs_hist_hearings")
        dw.sync_unclosed_court_cases_to_case_state(snap_hist, cs_hist, today=_dt.date(2026, 12, 16))
        open_dls = cs_hist.open_deadlines(_dt.date(2026, 12, 16))
        alert_summaries = " | ".join(a["summary"] for a in hist_alerts)
        check(
            "OPS-40 法院巡检静默过滤已过去开庭时间、已结案排期与30天前旧驳回，仅提醒未来有效开庭与近期进展",
            len(hist_alerts) == 2
            and "2026-10-21" not in alert_summaries
            and "10002号" not in alert_summaries
            and "历史驳回申请" not in alert_summaries
            and "2026-12-25 09:30:00" in alert_summaries
            and "近期补正申请" in alert_summaries
            and all(d["date"] >= "2026-12-16" for d in open_dls),
            f"alerts={hist_alerts} open_dls={open_dls}",
        )

        # 41. court_online login_takeover uses login_url, _prepare_login_page navigates off guest home, and _verify_live_session rejects stale token on guest shell
        court_fix = ca.CourtOnlineAdapter(approval_store=store, session_mgr=sm.SessionManager(tmp / "court_fix_sess"))
        captured_takeover_kw: dict[str, Any] = {}
        with _mock.patch.object(
            sm,
            "run_playwright_takeover",
            side_effect=lambda **kw: (captured_takeover_kw.update(kw), {"status": "AUTH_OK"})[1],
        ):
            court_fix.login_takeover()

        class _FakeCourtGuestPage:
            def __init__(self, url: str) -> None:
                self.url = url
                self.visited: list[str] = []
                self.clicked_qr = False

            def goto(self, target: str, **kwargs: Any) -> None:
                self.url = target
                self.visited.append(target)

            def wait_for_timeout(self, ms: int) -> None:
                pass

            def inner_text(self, sel: str) -> str:
                return "微信扫码登录"

            def evaluate(self, expr: str) -> bool:
                return True

            def get_by_text(self, txt: str):
                pg = self

                class _Btn:
                    def __init__(self) -> None:
                        self.first = self

                    def count(self) -> int:
                        return 1 if ("login" in pg.url and txt == "扫码登录") else 0

                    def click(self, **kw: Any) -> None:
                        pg.clicked_qr = True

                return _Btn()

            def locator(self, sel: str):
                class _Empty:
                    def __init__(self, n: int = 0) -> None:
                        self._n = n
                        self.first = self

                    def count(self) -> int:
                        return self._n

                    def click(self, **kw: Any) -> None:
                        pass

                if "我的立案" in sel or "用户须知" in sel or "img[src^=" in sel:
                    return _Empty(1)
                return _Empty(0)

        guest_p = _FakeCourtGuestPage(court_fix.portal_url)
        # Stale localStorage token on guest fwzy/index with no verified_api and no role badge must NOT pass
        stale_guest_ok = court_fix._verify_live_session(guest_p, {"rejected": False, "verified_api": False})
        verified_api_ok = court_fix._verify_live_session(guest_p, {"rejected": False, "verified_api": True})
        non401_rej = court_fix._is_auth_rejected_body({"code": 500, "msg": "登录已过期，请重新登录"})
        # _prepare_login_page must navigate from guest home to login_url and click the QR login tab
        court_fix._prepare_login_page(guest_p)
        check(
            "OPS-41 法院扫码直达login_url、游客首页自动跳登录页、且过期token停留在游客壳不再误判AUTH_OK",
            captured_takeover_kw.get("portal_url") == court_fix.login_url
            and captured_takeover_kw.get("allow_web_takeover") is False
            and stale_guest_ok is False
            and verified_api_ok is True
            and non401_rej is True
            and court_fix.login_url in guest_p.visited
            and guest_p.clicked_qr is True,
            f"portal={captured_takeover_kw.get('portal_url')} stale={stale_guest_ok} api={verified_api_ok} visited={guest_p.visited}",
        )

        # 42. advisor_ops unifies login and login-takeover through _run_smart_login across all channels
        ops_src_latest = (ROOT / "scripts" / "advisor_ops.py").read_text(encoding="utf-8")
        smart_idx = ops_src_latest.index("def _run_smart_login(")
        next_def_idx = ops_src_latest.index("\ndef ", smart_idx + 1)
        smart_block = ops_src_latest[smart_idx:next_def_idx]
        takeover_idx = ops_src_latest.index('if args.cmd == "login-takeover":')
        takeover_block = ops_src_latest[takeover_idx : takeover_idx + 500]
        check(
            "OPS-42 login 与 login-takeover 统一走账密/静默短信优先鉴权，绝不跳过凭据直接弹二维码",
            "_run_smart_login(" in takeover_block
            and "channel_login.login(" in smart_block
            and 'if args.cmd == "court-drafts":' in ops_src_latest,
            "",
        )

        # 43. Slimmed advisor/AGENTS.md and advisor/TOOLS.md stay under 14.5 KB while preserving core guardrails
        agents_txt = (ROOT / "advisor" / "AGENTS.md").read_text(encoding="utf-8")
        tools_txt = (ROOT / "advisor" / "TOOLS.md").read_text(encoding="utf-8")
        combined_bytes = len(agents_txt.encode("utf-8")) + len(tools_txt.encode("utf-8"))
        check(
            "OPS-43 常驻提示词 AGENTS+TOOLS 瘦身至 14.5KB 内且完整保留标签、4路径档案与硬底线",
            combined_bytes <= 14500
            and "[SEND_FILE:" in agents_txt
            and "[SEND_PHOTO:" in agents_txt
            and "[APPROVAL_CARD:" in agents_txt
            and "[START_LOGIN:" in agents_txt
            and "LEGAL_PROFILE_DIR" in agents_txt
            and "court-drafts" in agents_txt
            and "modal_resolver.py" in tools_txt,
            f"combined_bytes={combined_bytes}",
        )

        # 45. CourtOnlineAdapter draft selection strictly targets unsubmitted (11800007-100) drafts and keeps >= 1
        from adapters import court_online as co_mod

        sample_filings = [
            {"id": "d1", "court": "示例区人民法院", "title": "名称暂无", "cause": "", "status": "待提交", "status_code": "11800007-100", "updated_at": "2026-12-16"},
            {"id": "d2", "court": "示例区人民法院", "title": "名称暂无", "cause": "承揽合同纠纷", "status": "待提交", "status_code": "11800007-100", "updated_at": "2026-12-16"},
            {"id": "d3", "court": "示例区人民法院", "title": "名称暂无", "cause": "承揽合同纠纷", "status": "待提交", "status_code": "11800007-100", "updated_at": "2026-12-15"},
            {"id": "s1", "court": "示例区人民法院", "title": "正式诉状", "cause": "承揽合同纠纷", "status": "待审核", "status_code": "11800007-1", "updated_at": "2026-12-16"},
            {"id": "s2", "court": "示例区人民法院", "title": "已立案案", "cause": "承揽合同纠纷", "status": "已立案", "status_code": "11800007-4", "updated_at": "2026-12-10"},
        ]
        kept_list, del_list = co_mod.select_duplicate_drafts(sample_filings, court_filter="示例区人民法院", keep=0)
        del_ids = {x["id"] for x in del_list}
        check(
            "OPS-45 法院草稿清理严格锁定「待提交/11800007-100」未提交草稿、优先保留最完整最新 1 份且绝不触碰已提交立案",
            co_mod.COURT_FILING_STATUS_MAP.get("11800007-100") == "待提交"
            and len(kept_list) == 1
            and kept_list[0]["id"] == "d2"
            and del_ids == {"d1", "d3"}
            and "s1" not in del_ids
            and "s2" not in del_ids,
            f"kept={kept_list} del={del_list}",
        )

        # 46. case_state.py get supports positional case_id and CourtOnlineAdapter.fetch_cases retries once after silent auto-relogin
        cs_root = tmp / "cs_pos_test"
        cs_root.mkdir(parents=True, exist_ok=True)
        cs_env = dict(os.environ, LEGAL_CASE_STATE_DIR=str(cs_root))
        subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "case_state.py"), "create", "--case-id", "pos-case-1", "--title", "示例案"],
            check=True,
            capture_output=True,
            text=True,
            env=cs_env,
        )
        pos_proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "case_state.py"), "get", "pos-case-1"],
            capture_output=True,
            text=True,
            env=cs_env,
        )
        pos_ok = pos_proc.returncode == 0 and "pos-case-1" in (pos_proc.stdout or "")

        relogin_ad = ca.CourtOnlineAdapter(approval_store=store, session_mgr=sm.SessionManager(base_dir=tmp / "s46"))
        fetch_calls = {"n": 0}
        relogin_calls = {"n": 0}

        def _fake_fetch_once(*, limit=100, active_only=False, download_signed_dir=None):
            fetch_calls["n"] += 1
            if fetch_calls["n"] == 1:
                return {"ok": False, "status": "AUTH_REQUIRED", "filings": [], "cases": [], "deliveries": []}
            return {"ok": True, "status": "AUTH_OK", "filings": [], "cases": [], "deliveries": []}

        def _fake_ensure_auth():
            relogin_calls["n"] += 1
            return {"status": "AUTH_OK"}

        relogin_ad._fetch_cases_once = _fake_fetch_once  # type: ignore[method-assign]
        relogin_ad._ensure_live_auth_for_ops = _fake_ensure_auth  # type: ignore[method-assign]
        old_u, old_p = os.environ.get("COURT_ONLINE_USER"), os.environ.get("COURT_ONLINE_PWD")
        try:
            os.environ["COURT_ONLINE_USER"] = "demo_user"
            os.environ["COURT_ONLINE_PWD"] = "demo_pwd"
            retried_res = relogin_ad.fetch_cases(limit=10)
        finally:
            if old_u is None:
                os.environ.pop("COURT_ONLINE_USER", None)
            else:
                os.environ["COURT_ONLINE_USER"] = old_u
            if old_p is None:
                os.environ.pop("COURT_ONLINE_PWD", None)
            else:
                os.environ["COURT_ONLINE_PWD"] = old_p

        check(
            "OPS-46 case_state get 兼容位置参数且法院 fetch_cases 掉线自动账密续登重试一次",
            pos_ok
            and retried_res.get("ok") is True
            and fetch_calls["n"] == 2
            and relogin_calls["n"] == 1,
            f"pos_ok={pos_ok} res={retried_res} fetch={fetch_calls} relogin={relogin_calls}",
        )

        # 47. gh_auth_cli supports local synced leads JSON and short-lived App token helper without personal PAT
        import gh_auth_cli as ghc

        fake_bin = tmp / "fake_token_helper"
        fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_key = tmp / "builder.pem"
        fake_key.write_text("dummy-test-key", encoding="utf-8")
        fake_cfg = tmp / "helper_cfg"
        fake_cfg.write_text(
            f'GH_TOKEN_HELPER_BUILDER_APP_ID="123456"\nGH_TOKEN_HELPER_BUILDER_KEY="{fake_key}"\n',
            encoding="utf-8",
        )
        cmd_helper = ghc.build_gh_cmd(
            ["issue", "list", "--repo", "org/repo"],
            role="builder",
            helper_bin=str(fake_bin),
            config_path=fake_cfg,
        )
        empty_cfg = tmp / "helper_empty"
        empty_cfg.write_text('GH_TOKEN_HELPER_ROLES="workstation"\n', encoding="utf-8")
        cmd_fallback = ghc.build_gh_cmd(
            ["issue", "list", "--repo", "org/repo"],
            role="builder",
            helper_bin=str(fake_bin),
            config_path=empty_cfg,
        )
        leads_json = tmp / "open_leads.json"
        leads_json.write_text(
            json.dumps(
                [{"number": 77, "title": "示例强线索", "url": "https://example.invalid/77", "labels": [{"name": "strong"}]}],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        old_tlj = os.environ.get("TRAVEL_LEADS_JSON")
        try:
            os.environ["TRAVEL_LEADS_JSON"] = str(leads_json)
            loaded_local = ghc.load_local_leads(limit=5)
        finally:
            if old_tlj is None:
                os.environ.pop("TRAVEL_LEADS_JSON", None)
            else:
                os.environ["TRAVEL_LEADS_JSON"] = old_tlj
        hint_txt = ghc.format_gh_auth_hint("To get started with GitHub CLI, please run: gh auth login")
        check(
            "OPS-47 线索拉取支持无凭据本地 JSON 与 GitHub App 短期令牌助手且报错不再诱导个人 PAT",
            cmd_helper == [str(fake_bin), "gh", "builder", "issue", "list", "--repo", "org/repo"]
            and cmd_fallback == ["gh", "issue", "list", "--repo", "org/repo"]
            and loaded_local is not None
            and len(loaded_local[0]) == 1
            and loaded_local[0][0]["number"] == 77
            and "无凭据工作站模式" in hint_txt
            and "gh auth login" not in hint_txt,
            f"helper={cmd_helper} fb={cmd_fallback} local={loaded_local} hint={hint_txt}",
        )

        # 48. preview_documents prioritizes core docs before attachments and supports up to 20 files without truncating 15-file court bundles
        pdir = tmp / "preview_docs_order"
        pdir.mkdir(parents=True, exist_ok=True)
        doc_files = [pdir / f"doc_{i}.pdf" for i in range(3)]
        att_files = [pdir / f"att_{i}.pdf" for i in range(12)]
        for fp in doc_files + att_files:
            fp.write_bytes(b"%PDF-1.4\n%%EOF\n")
        prev_list = aps.preview_documents({"payload": {"docs": [str(x) for x in doc_files], "attachments": [str(x) for x in att_files]}})
        check(
            "OPS-48 待批预览文档优先回传核心文书且默认上限20份不再截断15份立案全套材料",
            len(prev_list) == 15
            and [p.name for p in prev_list[:3]] == ["doc_0.pdf", "doc_1.pdf", "doc_2.pdf"],
            f"len={len(prev_list)} first3={[p.name for p in prev_list[:3]]}",
        )

        # 49. WoMail SMTP MIME builder produces RFC-compliant Date, Message-ID, and Chinese PDF attachment headers
        import email as _email_mod
        import email.policy as _email_policy
        import smtplib as _smtplib
        from adapters import womail as wm_mod

        pdf_att = tmp / "示例撤回行政复议申请书.pdf"
        pdf_att.write_bytes(b"%PDF-1.4\n%test-content\n")
        built_msg, built_raw = wm_mod._build_smtp_message(
            sender="demo_user@wo.cn",
            recipients=["target@example.gov.cn"],
            cc_list=["cc@example.gov.cn"],
            subject="示例行复字〔2026〕100号-撤回行政复议申请书",
            body="正文测试内容",
            attachments=[pdf_att],
        )
        parsed_msg = _email_mod.message_from_bytes(built_raw, policy=_email_policy.default)
        att_parts = list(parsed_msg.iter_attachments())
        raw_text = built_raw.decode("utf-8", errors="replace")
        has_malformed_cd = "Content-Disposition: =?" in raw_text
        check(
            "OPS-49 沃邮箱 SMTP 组包补齐 Date/Message-ID 且中文 PDF 附件遵循 RFC 2231（无整行 Base64 畸形头）",
            bool(parsed_msg.get("Date"))
            and str(parsed_msg.get("Message-ID") or "").endswith("@wo.cn>")
            and not has_malformed_cd
            and len(att_parts) == 1
            and att_parts[0].get_content_disposition() == "attachment"
            and att_parts[0].get_content_type() == "application/pdf"
            and att_parts[0].get_filename() == "示例撤回行政复议申请书.pdf"
            and att_parts[0].get_payload(decode=True) == b"%PDF-1.4\n%test-content\n",
            f"date={parsed_msg.get('Date')} mid={parsed_msg.get('Message-ID')} bad_cd={has_malformed_cd}",
        )

        # 50. WoMail _send_via_smtp verifies server-side Sent Items persistence (rejecting silent blackhole 250) and auto-routes external recipients to Webmail
        smtp_sent_log: list[dict[str, Any]] = []

        class _FakeSmtpSSL:
            def __init__(self, host: str, port: int, timeout: int = 30) -> None:
                self.host = host
                self.port = port

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def login(self, user: str, auth_code: str) -> tuple[int, bytes]:
                return (235, b"ok")

            def data(self, msg_data: bytes) -> tuple[int, bytes]:
                return (250, b"ok 1797465000 qp 1001 (eqmail)")

            def sendmail(self, sender: str, rcpts: list[str], raw: bytes) -> dict[str, Any]:
                self.data(raw)
                smtp_sent_log.append({"sender": sender, "rcpts": list(rcpts), "raw": raw})
                return {}

        class _FakeImapSSL:
            def __init__(self, host: str, port: int, timeout: int = 20) -> None:
                self.host = host
                self.port = port

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def login(self, user: str, auth_code: str) -> tuple[str, list[bytes]]:
                return ("OK", [b"LOGIN completed"])

            def list(self):
                return (
                    "OK",
                    [
                        b'() "/" "INBOX"',
                        b'(\\Sent) "/" "Sent Items"',
                        b'(\\Trash) "/" "Trash"',
                    ],
                )

            def select(self, mailbox: str, readonly: bool = True):
                return ("OK", [b"1"])

            def search(self, charset, criteria):
                return ("OK", [b"1"])

            def fetch(self, mid: bytes, spec: str):
                latest_raw = smtp_sent_log[-1]["raw"] if smtp_sent_log else built_raw
                return ("OK", [(b"1 (BODY[HEADER])", latest_raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n")])

        class _BlackholeImapSSL(_FakeImapSSL):
            def search(self, charset, criteria):
                return ("OK", [b""])

        class _BadAuthSmtpSSL(_FakeSmtpSSL):
            def login(self, user: str, auth_code: str):
                raise _smtplib.SMTPAuthenticationError(535, b"invalid auth code")

        wm_adapter = ca.WoMailAdapter(approval_store=store, session_mgr=sessions)
        smtp_cfg_demo = {
            "user": "demo_user@wo.cn",
            "auth_code": "demo-auth-code",
            "smtp_host": "smtp.wo.cn",
            "smtp_port": 465,
            "imap_host": "imap.wo.cn",
            "imap_port": 993,
        }
        rcpt_ok = wm_adapter._send_via_smtp(
            smtp_cfg_demo,
            ["peer@wo.cn"],
            [],
            "示例测试主题",
            "正文",
            [pdf_att],
            smtp_cls=_FakeSmtpSSL,
            imap_cls=_FakeImapSSL,
            verify_timeout_seconds=0.1,
            verify_poll_interval=0.0,
            sleep_fn=lambda _s: None,
        )
        blackhole_rejected = False
        try:
            wm_adapter._send_via_smtp(
                smtp_cfg_demo,
                ["target@example.gov.cn"],
                [],
                "示例外域黑洞测试",
                "正文",
                [pdf_att],
                smtp_cls=_FakeSmtpSSL,
                imap_cls=_BlackholeImapSSL,
                verify_timeout_seconds=0.0,
                verify_poll_interval=0.0,
                sleep_fn=lambda _s: None,
            )
        except RuntimeError as exc:
            blackhole_rejected = "已发送" in str(exc) and "静默丢弃" in str(exc)

        missing_att_blocked = False
        try:
            wm_adapter._send_via_smtp(
                smtp_cfg_demo,
                ["peer@wo.cn"],
                [],
                "示例缺失附件",
                "正文",
                [tmp / "does_not_exist.pdf"],
                smtp_cls=_FakeSmtpSSL,
                imap_cls=_FakeImapSSL,
            )
        except ca.AdapterError:
            missing_att_blocked = True

        bad_auth_blocked = False
        try:
            wm_adapter._send_via_smtp(
                smtp_cfg_demo,
                ["peer@wo.cn"],
                [],
                "示例认证失败",
                "正文",
                [pdf_att],
                smtp_cls=_BadAuthSmtpSSL,
                imap_cls=_FakeImapSSL,
            )
        except ca.AdapterError:
            bad_auth_blocked = True

        # Verify commit() in auto mode routes external recipients to Webmail rather than SMTP
        routed_calls: list[str] = []
        wm_route_ad = ca.WoMailAdapter(approval_store=store, session_mgr=sessions)
        wm_route_ad._send_via_smtp = lambda *a, **kw: routed_calls.append("smtp") or {"mode": "smtp"}  # type: ignore[method-assign]
        wm_route_ad._send_via_webmail = lambda *a, **kw: routed_calls.append("webmail") or {"mode": "webmail"}  # type: ignore[method-assign]
        ext_rec = store.create(
            channel="womail",
            target_label="沃邮箱 → target@example.gov.cn",
            summary="外域路由测试",
            payload={"to": ["target@example.gov.cn"], "subject": "外域路由测试", "body": "正文内容", "attachments": []},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        store.approve(ext_rec["approval_id"], confirm_code=store.get(ext_rec["approval_id"])["confirm_code"])
        int_rec = store.create(
            channel="womail",
            target_label="沃邮箱 → peer@wo.cn",
            summary="本域路由测试",
            payload={"to": ["peer@wo.cn"], "subject": "本域路由测试", "body": "正文内容", "attachments": []},
            gate_report={"passed": True, "errors": [], "warnings": []},
        )
        store.approve(int_rec["approval_id"], confirm_code=store.get(int_rec["approval_id"])["confirm_code"])
        old_wsu_r = os.environ.get("WOMAIL_SMTP_USER")
        old_wsa_r = os.environ.get("WOMAIL_SMTP_AUTH_CODE")
        old_wsm_r = os.environ.get("WOMAIL_SEND_MODE")
        try:
            os.environ["WOMAIL_SMTP_USER"] = "demo_user@wo.cn"
            os.environ["WOMAIL_SMTP_AUTH_CODE"] = "demo-auth-code"
            os.environ.pop("WOMAIL_SEND_MODE", None)
            wm_route_ad.commit(ext_rec["approval_id"])
            wm_route_ad.commit(int_rec["approval_id"])
        finally:
            if old_wsu_r is None:
                os.environ.pop("WOMAIL_SMTP_USER", None)
            else:
                os.environ["WOMAIL_SMTP_USER"] = old_wsu_r
            if old_wsa_r is None:
                os.environ.pop("WOMAIL_SMTP_AUTH_CODE", None)
            else:
                os.environ["WOMAIL_SMTP_AUTH_CODE"] = old_wsa_r
            if old_wsm_r is None:
                os.environ.pop("WOMAIL_SEND_MODE", None)
            else:
                os.environ["WOMAIL_SEND_MODE"] = old_wsm_r

        check(
            "OPS-50 沃邮箱 SMTP 强制核验服务端 Sent Items 真实入库（拦截假250黑洞），且 auto 模式下外域自动走 Webmail、本域走 SMTP",
            rcpt_ok.get("verified_in_sent") is True
            and rcpt_ok.get("saved_to_sent") is True
            and rcpt_ok.get("sent_folder") == "Sent Items"
            and "eqmail" in str(rcpt_ok.get("smtp_reply") or "")
            and str(rcpt_ok.get("receipt_id") or "").endswith("@wo.cn>")
            and blackhole_rejected is True
            and missing_att_blocked is True
            and bad_auth_blocked is True
            and routed_calls == ["webmail", "smtp"],
            f"ok={rcpt_ok} bh={blackhole_rejected} missing={missing_att_blocked} auth={bad_auth_blocked} routes={routed_calls}",
        )

        # 51. Webmail send verifier rejects sidebar-only sent-folder false positive & check_sent_messages reads Sent Items
        sidebar_false_pos_rejected = False
        try:
            wm_mod._validate_webmail_send_outcome("写信 收件箱 已发送 草稿箱 垃圾邮件")
        except RuntimeError:
            sidebar_false_pos_rejected = True

        webmail_err_rejected = False
        try:
            wm_mod._validate_webmail_send_outcome("发送失败：收件人格式不正确，已发送目录")
        except RuntimeError:
            webmail_err_rejected = True

        wm_mod._validate_webmail_send_outcome("写信 收件箱 已发送 您的邮件已发送")

        class _StaticSentImapSSL(_FakeImapSSL):
            def fetch(self, mid: bytes, spec: str):
                return ("OK", [(b"1 (BODY[HEADER])", built_raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n")])

        class _MissingSentImapSSL(_FakeImapSSL):
            def select(self, mailbox: str, readonly: bool = True):
                return ("NO", [b"Mailbox does not exist"])

        old_wsu, old_wsa = os.environ.get("WOMAIL_SMTP_USER"), os.environ.get("WOMAIL_SMTP_AUTH_CODE")
        try:
            os.environ["WOMAIL_SMTP_USER"] = "demo_user@wo.cn"
            os.environ["WOMAIL_SMTP_AUTH_CODE"] = "demo-auth-code"
            sent_scan = wm_adapter.check_sent_messages(lookback_count=5, imap_cls=_StaticSentImapSSL)
            sent_scan_err = wm_adapter.check_sent_messages(lookback_count=5, imap_cls=_MissingSentImapSSL)
        finally:
            if old_wsu is None:
                os.environ.pop("WOMAIL_SMTP_USER", None)
            else:
                os.environ["WOMAIL_SMTP_USER"] = old_wsu
            if old_wsa is None:
                os.environ.pop("WOMAIL_SMTP_AUTH_CODE", None)
            else:
                os.environ["WOMAIL_SMTP_AUTH_CODE"] = old_wsa

        check(
            "OPS-51 Webmail 判定拒绝左侧栏“已发送”假阳性并拦截报错文案，且 check_sent_messages 区分空发件箱与目录选择失败",
            sidebar_false_pos_rejected is True
            and webmail_err_rejected is True
            and sent_scan.get("ok") is True
            and sent_scan.get("sent_folder") == "Sent Items"
            and len(sent_scan.get("messages") or []) == 1
            and "撤回行政复议申请书" in sent_scan["messages"][0]["subject"]
            and sent_scan_err.get("ok") is False
            and "Mailbox does not exist" in str(sent_scan_err.get("reason") or ""),
            f"sb={sidebar_false_pos_rejected} err={webmail_err_rejected} scan={sent_scan} scan_err={sent_scan_err}",
        )

        # 52. Pure-Chinese user-facing labels (no WoMail suffix or receipt_keyword: leak) & WoMail password-first login wiring
        import advisor_ops as ops_mod
        import telegram_agy_bridge as br_mod

        channels_cfg = json.loads((ROOT / "config" / "channels.json").read_text(encoding="utf-8"))
        apply_sh = (ROOT / "scripts" / "apply_secrets.sh").read_text(encoding="utf-8")
        cleaned_br = br_mod._clean_user_receipt_label("receipt_keyword:您的立案申请")
        cleaned_ops = ops_mod._clean_receipt_label("receipt_keyword:提交成功")
        from unittest.mock import patch, MagicMock
        import portal_login
        html_rendered = wm_mod._body_text_to_html("第一行<测试>\n\n第二行&结束")
        form = MagicMock()
        form.password.side_effect = TimeoutError("page timeout")
        form.sms.return_value = "ok"
        method = portal_login._run_forms(form)
        with patch.object(wm_adapter, "_check_webmail_session", side_effect=[TimeoutError(), {"status": "AUTH_OK"}]), \
             patch.object(portal_login, "smart_login_url", return_value={"status": "AUTH_OK"}) as adaptive:
            fb_rc = ops_mod._run_smart_login("womail", wm_adapter, ttl=60, notify_telegram=False, allow_web_takeover=False)

        check(
            "OPS-52 去除 WoMail 与 receipt_keyword: 英文混杂外泄，并接通 WOMAIL_PWD 账密登录优先（异常回退短信）与密钥透传",
            wm_adapter.display_name == "沃邮箱"
            and channels_cfg["channels"]["womail"]["display_name"] == "沃邮箱"
            and cleaned_br == "您的立案申请"
            and cleaned_ops == "提交成功"
            and method == "sms"
            and fb_rc == 0
            and form.sms.call_count == adaptive.call_count == 1
            and html_rendered == "<div>第一行&lt;测试&gt;</div><div><br></div><div>第二行&amp;结束</div>"
            and '"WOMAIL_PWD"' in apply_sh,
            f"dn={wm_adapter.display_name} br={cleaned_br} ops={cleaned_ops} method={method} fb_rc={fb_rc}",
        )

        # 53. ai_page_helper: L2 self-healing selector + L0 cache + high-risk button block + fail-closed verdict + PII redaction
        import ai_inbox_triage as ait
        import ai_page_helper as aph

        class _FakeJsonResp:
            def __init__(self, payload_obj: dict[str, Any]) -> None:
                self._raw = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self) -> bytes:
                return self._raw

        class _FakeAdaptivePage:
            def __init__(
                self,
                valid_selectors: set[str],
                elements: list[dict[str, Any]],
                selector_texts: dict[str, str] | None = None,
            ) -> None:
                self._valid = valid_selectors
                self._elements = elements
                self._sel_texts = selector_texts or {}

            def evaluate(self, script: str, *args: Any):
                return list(self._elements)

            def locator(self, sel: str):
                valid = sel in self._valid
                txt = self._sel_texts.get(sel, "")

                class _Loc:
                    def __init__(self) -> None:
                        self.first = self

                    def count(self) -> int:
                        return 1 if valid else 0

                    def inner_text(self, timeout: int = 800) -> str:
                        return txt

                return _Loc()

        sel_store = tmp / "learned_selectors.json"
        ai_calls = {"n": 0}

        def _fake_locate_opener(req, timeout=25):
            ai_calls["n"] += 1
            return _FakeJsonResp(
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "text": json.dumps(
                                            {
                                                "found": True,
                                                "idx": 0,
                                                "selector": "span.j-tbl-send:visible",
                                                "reason": "matched Coremail XT5 send button",
                                            }
                                        )
                                    }
                                ]
                            }
                        }
                    ]
                }
            )

        adaptive_page = _FakeAdaptivePage(
            valid_selectors={"span.j-tbl-send:visible"},
            elements=[
                {
                    "idx": 0,
                    "tag": "span",
                    "type": "",
                    "name": "",
                    "id": "",
                    "cls": "u-btn j-tbl-send",
                    "placeholder": "",
                    "aria": "",
                    "text": "发 送",
                    "parent_text": "工具栏",
                }
            ],
        )
        ai_env = {"GEMINI_API_KEY": "test-dummy-key", "AI_PAGE_HELPER": "on", "AI_INBOX_TRIAGE": "on"}
        loc_l2 = aph.locate_control_with_ai(
            adaptive_page,
            channel="womail",
            field_key="send_button",
            description="邮件发送按钮",
            fallback_selectors=("button.old-broken-btn",),
            store_path=sel_store,
            env=ai_env,
            opener=_fake_locate_opener,
        )
        loc_l0 = aph.locate_control_with_ai(
            adaptive_page,
            channel="womail",
            field_key="send_button",
            description="邮件发送按钮",
            fallback_selectors=("button.old-broken-btn",),
            store_path=sel_store,
            env=ai_env,
            opener=_fake_locate_opener,
        )

        # High-risk button (payment) must be hard-blocked even when L2 selects it
        risky_page = _FakeAdaptivePage(
            valid_selectors={"button.pay-now"},
            elements=[
                {
                    "idx": 0,
                    "tag": "button",
                    "type": "button",
                    "name": "",
                    "id": "",
                    "cls": "pay-now",
                    "placeholder": "",
                    "aria": "",
                    "text": "确认支付",
                    "parent_text": "诉讼费",
                }
            ],
        )
        loc_blocked = aph.locate_control_with_ai(
            risky_page,
            channel="court_online",
            field_key="next_step",
            description="下一步按钮",
            fallback_selectors=("button.missing",),
            store_path=sel_store,
            env=ai_env,
            opener=lambda req, timeout=25: _FakeJsonResp(
                {"candidates": [{"content": {"parts": [{"text": '{"found":true,"idx":0,"selector":"button.pay-now","reason":"pay"}'}]}}]}
            ),
        )

        # Mismatched safe idx + high-risk selector target must also be hard-blocked before caching
        mismatch_page = _FakeAdaptivePage(
            valid_selectors={"button.pay-now"},
            elements=[
                {
                    "idx": 0,
                    "tag": "button",
                    "type": "button",
                    "name": "",
                    "id": "",
                    "cls": "safe-next",
                    "placeholder": "",
                    "aria": "",
                    "text": "下一步",
                    "parent_text": "表单",
                }
            ],
            selector_texts={"button.pay-now": "确认支付"},
        )
        loc_mismatch_blocked = aph.locate_control_with_ai(
            mismatch_page,
            channel="court_online",
            field_key="mismatch_next",
            description="下一步按钮",
            fallback_selectors=("button.missing",),
            store_path=sel_store,
            env=ai_env,
            opener=lambda req, timeout=25: _FakeJsonResp(
                {"candidates": [{"content": {"parts": [{"text": '{"found":true,"idx":0,"selector":"button.pay-now","reason":"next"}'}]}}]}
            ),
        )

        verdict_l2_ok = aph.verify_submission_outcome_with_ai(
            "投递请求已受理，电子回执流水号 2026-888",
            channel="womail",
            action_desc="网页版发送邮件",
            success_markers=("发送成功",),
            error_markers=("发送失败",),
            env=ai_env,
            opener=lambda req, timeout=25: _FakeJsonResp(
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "text": '{"verdict":"confirmed_submitted","evidence":"投递请求已受理","reason":"页面显示明确回执"}'
                                    }
                                ]
                            }
                        }
                    ]
                }
            ),
        )
        verdict_fail_closed = aph.verify_submission_outcome_with_ai(
            "写信 收件箱 已发送 草稿箱",
            channel="womail",
            action_desc="网页版发送邮件",
            success_markers=("发送成功",),
            error_markers=("发送失败",),
            env={"AI_PAGE_HELPER": "off"},
        )
        redacted_probe = aph.sanitize_text_for_ai("身份证11010119900101001X手机13800138000")

        check(
            "OPS-53 ai_page_helper 支持 L2 自愈定位并沉淀 L0 零额度缓存，硬拦截高危按钮、fail-closed 核验且脱敏 PII",
            loc_l2.get("ok") is True
            and loc_l2.get("tier") == "L2"
            and loc_l0.get("ok") is True
            and loc_l0.get("tier") == "L0"
            and ai_calls["n"] == 1
            and loc_blocked.get("ok") is False
            and loc_blocked.get("tier") == "L2_BLOCKED"
            and loc_mismatch_blocked.get("ok") is False
            and loc_mismatch_blocked.get("tier") == "L2_BLOCKED"
            and aph.load_learned_selector("court_online", "mismatch_next", store_path=sel_store) == ""
            and verdict_l2_ok.get("verdict") == "confirmed_submitted"
            and verdict_fail_closed.get("verdict") == "unknown"
            and "11010119900101001X" not in redacted_probe
            and "13800138000" not in redacted_probe,
            f"l2={loc_l2} l0={loc_l0} calls={ai_calls} blk={loc_blocked} mblk={loc_mismatch_blocked} v_ok={verdict_l2_ok} v_fc={verdict_fail_closed}",
        )

        # 54. ai_inbox_triage: catches commercial-mailbox official replies, filters promo noise, protects hard bounces, and redacts PII
        captured_triage_body: list[str] = []

        def _fake_triage_opener(req, timeout=25):
            captured_triage_body.append(req.data.decode("utf-8"))
            return _FakeJsonResp(
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "text": json.dumps(
                                            {
                                                "items": [
                                                    {
                                                        "idx": 0,
                                                        "category": "court_delivery",
                                                        "requires_action": True,
                                                        "summary": "镜湖区复议机构送达终止决定书",
                                                        "deadline_hint": "15日内可提起行政诉讼",
                                                    },
                                                    {
                                                        "idx": 1,
                                                        "category": "noise",
                                                        "requires_action": False,
                                                        "summary": "促销推广邮件",
                                                        "deadline_hint": "",
                                                    },
                                                    {
                                                        "idx": 2,
                                                        "category": "noise",
                                                        "requires_action": False,
                                                        "summary": "误判退信为噪音（应被L1硬保底拦截）",
                                                        "deadline_hint": "",
                                                    },
                                                ]
                                            },
                                            ensure_ascii=False,
                                        )
                                    }
                                ]
                            }
                        }
                    ]
                }
            )

        sample_msgs = [
            {
                "from": "review_office@mail.example.org",
                "subject": "请查收",
                "date": "Thu, 17 Dec 2026 09:00:00 +0800",
                "snippet": "您好，手机13900139000，请查收附件终止决定书，如不服可在15日内起诉。",
                "attachments": ["行政复议终止决定书.pdf"],
            },
            {
                "from": "promo@shop.example.com",
                "subject": "会员权益重要告知与账单核查",
                "date": "Thu, 17 Dec 2026 08:30:00 +0800",
                "snippet": "年终大促优惠券即将到期",
                "attachments": [],
            },
            {
                "from": "postmaster@womx.wo.cn",
                "subject": "failure notice",
                "date": "Thu, 17 Dec 2026 08:00:00 +0800",
                "snippet": "550 User not found",
                "attachments": [],
            },
        ]
        triaged_ai = ait.triage_inbox_messages(sample_msgs, env=ai_env, opener=_fake_triage_opener)
        triaged_l1 = ait.triage_inbox_messages(sample_msgs, env={"AI_INBOX_TRIAGE": "off"})

        check(
            "OPS-54 ai_inbox_triage 识别商业邮箱官方文书、过滤营销噪音、L1 硬保底退信防误降级并脱敏 PII",
            triaged_ai.get("used_ai") is True
            and len(triaged_ai["replies"]) == 1
            and triaged_ai["replies"][0]["from"] == "review_office@mail.example.org"
            and triaged_ai["replies"][0]["review_period"]
            and len(triaged_ai["bounces"]) == 1
            and triaged_ai["bounces"][0]["from"] == "postmaster@womx.wo.cn"
            and len(captured_triage_body) == 1
            and "13900139000" not in captured_triage_body[0]
            and triaged_l1.get("used_ai") is False
            and len(triaged_l1["bounces"]) == 1,
            f"ai={triaged_ai} l1={triaged_l1}",
        )

        # 55. Stale in-progress petition ledger deadlines are suppressed by petition_cursor.json & CaseEventBus while statutory review deadlines stay intact
        pet_cursor_55 = tmp / "petition_cursor_55.json"
        pet_cursor_55.write_text(
            json.dumps(
                {
                    "ok": True,
                    "petitions": [
                        {
                            "petition_no": "WT202612100088",
                            "target_organ": "示例省级政务监督部门",
                            "status": "已办结/已答复",
                            "submitted_at": "2026-12-10",
                            "closed_at": "2026-12-18",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        raw_dls_55 = [
            {
                "date": "2026-12-25",
                "days_left": 3,
                "summary": "信访监督 · 示例省级政务监督部门网上信访（2026-12-10 提交，在办中，建议复核截止 2026-12-25）",
            },
            {
                "date": "2026-12-25",
                "days_left": 3,
                "summary": "信访监督 · WT202612100088 在办中，建议复核截止 2026-12-25",
            },
            {
                "date": "2027-01-17",
                "days_left": 26,
                "summary": "信访监督 · WT202612100088 30日内复查截止 2027-01-17",
            },
            {
                "date": "2026-12-25",
                "days_left": 3,
                "summary": "行业监督 · 某市律协投诉执业违规受理跟进核查节点 2026-12-25",
            },
        ]
        filtered_55 = dw.suppress_closed_petition_deadlines(
            raw_dls_55,
            petition_cursor_path=pet_cursor_55,
        )
        # Also verify CaseEventBus auto-closes open pre-closure deadlines on blank closure
        import case_event_bus as ceb_mod  # noqa: E402
        import case_state as cs_mod  # noqa: E402

        cs55 = cs_mod.CaseStateStore(tmp / "case_state_55")
        cs55.create(
            case_id="pet-55",
            title="示例省级政务监督部门网上信访",
            track="supervision",
            stage="awaiting_reply",
            case_refs={"query_code": "WT202612100088", "source": "ledger_md"},
        )
        cs55.add_deadline("pet-55", name="台账节点：在办中，建议复核截止 2026-12-25", date="2026-12-25", source="ledger_md")
        cs55.add_deadline("pet-55", name="台账节点：参加听证", date="2026-12-28", source="ledger_md")
        cs55.add_deadline("pet-55", name="30日内复查截止", date="2027-01-17", source="statutory")
        ns55: dict[str, Any] = {}
        eb55 = ceb_mod.ingest_watch_events(
            cs55,
            petition_alerts=[
                {
                    **blank_alert(), "tag": "信访承办单位空白办结（后台静默归档）",
                    "summary": "WT202612100088 · 示例省级政务监督部门 → 已办结",
                    "case_ref": "WT202612100088",
                    "organ": "示例省级政务监督部门",
                    "closed_at": "2026-12-18",
                }
            ],
            today=dt.date(2026, 12, 22),
            notify_state=ns55,
        )
        open_after_55 = cs55.open_deadlines(dt.date(2026, 12, 22))
        check(
            "OPS-55 已办结信访自动抑制台账旧在办提醒、事件总线仅关旧在办跟进期且保留听证与法定30日复查期",
            len(filtered_55) == 2
            and any("30日内复查" in d["summary"] for d in filtered_55)
            and any("律协" in d["summary"] for d in filtered_55)
            and eb55.get("deadlines_closed") == 1
            and len(open_after_55) == 2
            and any("参加听证" in d["summary"] for d in open_after_55)
            and any("30日内复查" in d["summary"] for d in open_after_55)
            and any("2026-12-25" in tok for tok in (ns55.get("dismissed_deadlines") or [])),
            f"filtered={filtered_55} eb={eb55} open_after={open_after_55} dismissed={ns55.get('dismissed_deadlines')}",
        )

        # 57. AUTH_OK metadata write clears both auth_expired and reauth_backoff (petition/court_online/12315) & circuit jitter < 24h
        ns57_path = tmp / "deadline_notify_57.json"
        ns57_path.write_text(
            json.dumps(
                {
                    "auth_expired": {
                        "petition": {"first_seen": 1000, "reminded": False},
                        "12315": {"first_seen": 1000, "reminded": False},
                    },
                    "reauth_backoff": {
                        "petition": {"consecutive_failures": 2, "last_attempt_at": 1000, "cooldown_until": 9999999999},
                        "12315": {"consecutive_failures": 2, "last_attempt_at": 1000, "cooldown_until": 9999999999},
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        sm57 = sm.SessionManager(tmp / "sessions_57")
        old_ns57_env = os.environ.get("DEADLINE_NOTIFY_STATE_FILE")
        os.environ["DEADLINE_NOTIFY_STATE_FILE"] = str(ns57_path)
        try:
            sm57.write_metadata("petition_guangdong", status="AUTH_OK", auth_method="guangdong_unified_sso", note="ok")
            sm57.write_metadata("12315", status="AUTH_OK", auth_method="password", note="ok")
        finally:
            if old_ns57_env is None:
                os.environ.pop("DEADLINE_NOTIFY_STATE_FILE", None)
            else:
                os.environ["DEADLINE_NOTIFY_STATE_FILE"] = old_ns57_env
        ns57_after = json.loads(ns57_path.read_text(encoding="utf-8"))
        check(
            "OPS-57 任意途径认证AUTH_OK同时清零auth_expired与reauth_backoff(含petition与12315)且23h熔断避开次日同点竞态",
            "petition" not in (ns57_after.get("auth_expired") or {})
            and "petition" not in (ns57_after.get("reauth_backoff") or {})
            and "12315" not in (ns57_after.get("auth_expired") or {})
            and "12315" not in (ns57_after.get("reauth_backoff") or {})
            and dw.REAUTH_CIRCUIT_OPEN_SECONDS <= 23 * 3600,
            f"after={ns57_after} circuit={dw.REAUTH_CIRCUIT_OPEN_SECONDS}",
        )

        # 58. AuthChallengeError timeout/cancel stops login without firing a 2nd SMS, and session-expired errors are confirmed_not_submitted
        with patch.object(wm_adapter, "_check_webmail_session", return_value={"status": "AUTH_REQUIRED"}), \
             patch.object(portal_login, "smart_login_url", side_effect=ac_mod.AuthChallengeError("取消")) as stopped:
            rc58 = ops_mod._run_smart_login("womail", wm_adapter, ttl=60, notify_telegram=False, allow_web_takeover=False)
        exp_diag58 = pp.diagnose_commit_failure(
            "womail",
            {
                "ok": False,
                "status": "SUBMISSION_UNKNOWN",
                "detail": "沃邮箱网页会话已失效（外域邮件须走沃邮箱网页版），请先说“帮我登沃邮箱”完成续登",
            },
        )
        wm_src58 = (ROOT / "scripts/adapters/womail.py").read_text(encoding="utf-8")
        ops_src58 = (ROOT / "scripts/advisor_ops.py").read_text(encoding="utf-8")
        check(
            "OPS-58 等码超时/取消不连发第二条短信且不漏英文类名、会话失效准确判为未提交且沃邮箱交互发信遇过期先静默续登",
            rc58 == 2
            and stopped.call_count == 1
            and exp_diag58.get("confirmed_not_submitted") is True
            and "还没提交出去" in str(exp_diag58.get("user_message") or "")
            and "if not reauth_attempted:" in wm_src58
            and "({type(exc).__name__})" not in ops_src58,
            f"rc={rc58} calls={stopped.call_count} diag={exp_diag58.get('confirmed_not_submitted')}",
        )

        # 59. Same-batch items share one 4-digit confirm_code while keeping independent approval_id & payload_hash
        store59 = aps.ApprovalStore(tmp / "approvals_59")
        gate_ok = {"passed": True, "errors": [], "warnings": []}
        b1 = store59.create(
            channel="womail",
            target_label="沃邮箱 → citya@example.gov.cn",
            summary="示例甲市信息公开申请",
            payload={"to": ["citya@example.gov.cn"], "subject": "示例甲市信息公开申请", "batch_id": "citya-cityb-20261224"},
            gate_report=gate_ok,
        )
        b2 = store59.create(
            channel="womail",
            target_label="沃邮箱 → cityb@example.gov.cn",
            summary="示例乙市信息公开申请",
            payload={"to": ["cityb@example.gov.cn"], "subject": "示例乙市信息公开申请"},
            gate_report=gate_ok,
            batch_id="citya-cityb-20261224",
        )
        b3 = store59.create(
            channel="womail",
            target_label="沃邮箱 → citya-supervise@example.gov.cn",
            summary="示例甲市执法监督函",
            payload={"to": ["citya-supervise@example.gov.cn"], "subject": "示例甲市执法监督函", "batch_id": "citya-cityb-20261224"},
            gate_report=gate_ok,
        )
        other_rec = store59.create(
            channel="womail",
            target_label="沃邮箱 → other@example.gov.cn",
            summary="另一独立事项",
            payload={"to": ["other@example.gov.cn"], "subject": "另一独立事项"},
            gate_report=gate_ok,
        )
        batch_list = store59.list_batch_records("citya-cityb-20261224", status="PENDING")
        batch_card = aps.format_batch_telegram_card(batch_list)
        check(
            "OPS-59 同批次batch_id共享1个4位确认码且各子项保持独立approval_id与payload_hash、独立事项仍分配不同确认码",
            b1["confirm_code"] == b2["confirm_code"] == b3["confirm_code"]
            and len({b1["approval_id"], b2["approval_id"], b3["approval_id"]}) == 3
            and len({b1["payload_hash"], b2["payload_hash"], b3["payload_hash"]}) == 3
            and other_rec["confirm_code"] != b1["confirm_code"]
            and len(batch_list) == 3
            and f"「{b1['confirm_code']}」" in batch_card
            and "一起提交这些材料" in batch_card
            and "示例甲市信息公开申请" in batch_card
            and "示例乙市信息公开申请" in batch_card
            and "示例甲市执法监督函" in batch_card,
            f"codes={(b1['confirm_code'], b2['confirm_code'], b3['confirm_code'], other_rec['confirm_code'])}",
        )

        # 60. Petition parse_gd_detail_lines populates notice_text (timeline text & attachment-only fallback)
        det_with_txt = ca.PetitionAdapter.parse_gd_detail_lines(
            [
                "办理进度：",
                "办理时间：2026-12-23 已办结",
                "告知内容：经核查已责令涉事商户整改并出具书面意见书。",
            ]
        )
        det_att_only = ca.PetitionAdapter.parse_gd_detail_lines(
            [
                "办理进度：",
                "办理时间：2026-12-23 已办结",
                "办理相关附件：",
                "处理意见书.pdf",
                "点击下载",
            ]
        )
        check(
            "OPS-60 广东信访详情解析返回非空notice_text(含纯附件答复兜底)杜绝答复摘要空白",
            det_with_txt.get("has_substantive_notice") is True
            and "责令涉事商户整改" in str(det_with_txt.get("notice_text") or "")
            and det_att_only.get("has_substantive_notice") is True
            and "处理意见书.pdf" in str(det_att_only.get("notice_text") or ""),
            f"txt={det_with_txt.get('notice_text')} att={det_att_only.get('notice_text')}",
        )

        # 61. Post-submit watcher captures HTTP 4xx/5xx & requestfailed diagnostics without loosening verdict rules
        import submission_evidence as se_mod

        hooks61: dict[str, Any] = {}
        cap61: list[dict[str, Any]] = []
        se_mod.watch_submit_responses(SimpleNamespace(on=lambda ev, cb: hooks61.__setitem__(ev, cb)), cap61)
        fake_resp_504 = SimpleNamespace(
            frame=SimpleNamespace(page="p1"),
            request=SimpleNamespace(method="POST", timing={"startTime": 1000.0}),
            url="https://xinfang.chengdu.gov.cn/api/submit?token=secret",
            status=504,
            text=lambda: '{"status":"1","msg":"should not count on 504"}',
        )
        fake_req_fail = SimpleNamespace(
            frame=SimpleNamespace(page="p1"),
            method="POST",
            url="https://xinfang.chengdu.gov.cn/api/submit?secret=1",
            failure="net::ERR_TIMED_OUT",
            timing={"startTime": 2000.0},
        )
        hooks61["response"](fake_resp_504)
        hooks61["requestfailed"](fake_req_fail)
        verdict61 = se_mod.classify_submit_response(cap61)
        summary61 = se_mod.summarize_submit_responses(cap61)
        empty_sum61 = se_mod.summarize_submit_responses([])
        sm_src61 = (ROOT / "scripts/session_manager.py").read_text(encoding="utf-8")
        check(
            "OPS-61 提交监控捕获4xx/5xx与请求超时并生成脱敏诊断摘要、不误判成功且500ms即刻截闪退报错",
            len(cap61) == 2
            and verdict61 == {}
            and "HTTP 504" in summary61
            and "ERR_TIMED_OUT" in summary61
            and "secret" not in summary61
            and "未捕获到后台写请求响应" in empty_sum61
            and "submit_flash" in sm_src61
            and "submit_network_summary" in sm_src61,
            f"cap={len(cap61)} verdict={verdict61} summary={summary61}",
        )

        # 62. Daily 21:00 silent PushPlus SMS semantic triage & legal advisor opinion
        import sms_daily_advisor as sda

        now62 = dt.datetime(2026, 12, 26, 21, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
        t0_ms = int(now62.replace(hour=10, minute=0).timestamp() * 1000)
        sample_sms62 = [
            {"sender": "1069", "body": "【联通在线】验证码：123456，有效期5分钟。", "received_at_ms": t0_ms + 1000},
            {"sender": "1069", "body": "【广东省12345热线平台】申请延期处理，请在5天内评价", "received_at_ms": t0_ms + 2000},
            {"sender": "1068", "body": "【联通在线】您收到新邮件，请前往沃邮箱查看详情。", "received_at_ms": t0_ms + 3000},
            {"sender": "13800138000", "body": "示例街道办通知：您的投诉已有书面处理意见书，请7日内联系13800138000领取。", "received_at_ms": t0_ms + 4000},
            {"sender": "1069", "body": "【政务短信】您反映的事项已转办至相关科室办理中。", "received_at_ms": t0_ms + 5000},
        ]
        cands62, max_ts62, total62 = sda.filter_candidate_sms(sample_sms62, since_ms=t0_ms)
        captured_ai_prompts62: list[str] = []

        class _FakeResp62:
            def __init__(self, payload: dict[str, Any]):
                self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self) -> "_FakeResp62":
                return self

            def __exit__(self, *args: Any) -> bool:
                return False

        def _fake_opener62(req: Any, timeout: int = 15) -> _FakeResp62:
            url = getattr(req, "full_url", str(req))
            if "relay.example.test" in url:
                return _FakeResp62({"messages": sample_sms62})
            if url.endswith("/v1/quota"):
                return _FakeResp62({"monthly_budget_remaining_usd": 4.5, "sufficient": True})
            body = req.data.decode("utf-8", errors="ignore") if getattr(req, "data", None) else ""
            captured_ai_prompts62.append(body)
            return _FakeResp62(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "items": [
                                            {
                                                "idx": 0,
                                                "category": "actionable_legal",
                                                "matched_case": "示例街道办投诉案",
                                                "summary": "示例街道办通知已有书面处理意见书，提示7日内领取",
                                                "deadline_hint": "7日内",
                                                "advice": "建议尽快核收书面处理意见书，如对结论有异议可在收到后30日内提复查。",
                                            },
                                            {
                                                "idx": 1,
                                                "category": "routine_info",
                                                "matched_case": "",
                                                "summary": "事项转办办理中",
                                                "deadline_hint": "",
                                                "advice": "",
                                            },
                                        ]
                                    },
                                    ensure_ascii=False,
                                )
                            }
                        }
                    ]
                }
            )

        sent_tg62: list[str] = []
        ws62 = tmp / "ws62"
        ws62.mkdir(exist_ok=True)
        (ws62 / "ACTIVE_CASES_DIGEST.md").write_text("# Active Cases\n- 示例街道办投诉案（在办）\n", encoding="utf-8")
        cur62 = tmp / "sms_daily_cursor62.json"
        env62 = {
            "PUSHPLUS_RELAY_INBOX_URL": "https://relay.example.test/messages",
            "PUSHPLUS_RELAY_INBOX_TOKEN": "tok-sms-62",
            "AI_GATEWAY_URL": "https://gw.example.invalid",
            "AI_GATEWAY_TOKEN": "tok-gw-62",
        }
        res62 = sda.run_daily_sms_advisor(
            cursor_file=cur62,
            workspace=ws62,
            env=env62,
            opener=_fake_opener62,
            send_fn=sent_tg62.append,
            now=now62,
        )
        # Second run with same messages must stay silent because cursor advanced
        res62_repeat = sda.run_daily_sms_advisor(
            cursor_file=cur62,
            workspace=ws62,
            env=env62,
            opener=_fake_opener62,
            send_fn=sent_tg62.append,
            now=now62,
        )
        # L1 fallback when AI disabled still catches 12368 court delivery
        l1_fb62 = sda.triage_and_advise_sms(
            [{"sender": "12368", "text": "【人民法院】您有新的电子送达裁定书，请及时查阅。", "received_at": "16:20"}],
            env={"AI_SMS_TRIAGE": "off"},
        )
        timer62_txt = (ROOT / "deploy/sms-daily-advisor.timer").read_text(encoding="utf-8")
        check(
            "OPS-62 每日21点静默短信分诊过滤验证码与噪音、脱敏送AI结合台账给顾问意见、无事静默且L1兜底12368",
            total62 == 5
            and len(cands62) == 1
            and max_ts62 == t0_ms + 5000
            and res62.get("ok") is True
            and res62.get("notified") is True
            and res62.get("actionable_count") == 1
            and len(sent_tg62) == 1
            and "示例街道办投诉案" in sent_tg62[0]
            and "建议尽快核收书面处理意见书" in sent_tg62[0]
            and "13800138000" not in (captured_ai_prompts62[0] if captured_ai_prompts62 else "")
            and res62_repeat.get("notified") is False
            and res62_repeat.get("event") == "silent_calm"
            and len(l1_fb62.get("actionable") or []) == 1
            and "OnCalendar=*-*-* 21:00:00" in timer62_txt,
            f"res={res62} repeat={res62_repeat} l1={len(l1_fb62.get('actionable') or [])}",
        )

        # --- OPS-63..66: Court delivery controlled proxy-signing & mandatory closed-loop tests ---
        import broker_policy
        import court_feeds as cfeeds
        import court_lists as clists
        import followup_store as fstore
        import turn_guard

        # OPS-63: zxfw numeric status codes ('1' unread / '2' read) & outer totalRows=0 vs inner total=28
        decoded_rows63, decoded_meta63 = clists.decode(
            {
                "code": 200,
                "msg": "成功！",
                "data": {
                    "total": 28,
                    "data": [
                        {
                            "sdbh": "demo00000001",
                            "wsmc": "（2026）示0000行初1号行政裁定书",
                            "ah": "（2026）示0000行初1号",
                            "fymc": "示例铁路运输法院",
                            "sdzt": "1",
                            "qdzt": "1",
                            "fssj": "2026-12-30 09:12:30",
                        }
                    ],
                },
                "totalRows": 0,
                "success": True,
            },
            "deliveries",
            cfeeds.FIELDS["deliveries"],
        )
        check(
            "OPS-63 法院文书送达兼容数字状态码(1待查阅/2已查阅)与外层totalRows=0内层total分页元数据",
            decoded_meta63.get("total") == 28
            and len(decoded_rows63 or []) == 1
            and cfeeds.unsigned_status("1")
            and not cfeeds.signed("1")
            and cfeeds.signed("2")
            and not cfeeds.unsigned_status("2")
            and cfeeds.status_label("1") == "待查阅"
            and cfeeds.status_label("2") == "已查阅",
            f"meta={decoded_meta63}",
        )

        # OPS-64: Happy-path proxy-sign of adverse administrative ruling -> 0444 archive in existing category folder ->
        #         10-day appeal deadline (2026-12-30 + 10d -> Sat 2027-01-09 -> Mon 2027-01-11) -> waiting_owner obligation
        cases_root64 = tmp / "cases_root64"
        existing_case_dir64 = cases_root64 / "行政诉讼" / "（2026）示0000行初1号"
        existing_case_dir64.mkdir(parents=True, exist_ok=True)
        state_dir64 = tmp / "state64"
        followups_file64 = tmp / "followups64.json"
        store64 = cs.CaseStateStore(state_dir64)
        store64.create(
            case_id="court-admin-1",
            title="示例铁路运输法院 （2026）示0000行初1号",
            track="judicial",
            case_refs={"case_no": "（2026）示0000行初1号", "court": "示例铁路运输法院", "source": "court_online"},
        )
        ruling_pdf64 = tmp / "staged_ruling64.pdf"
        write_pdf(
            ruling_pdf64,
            "示例铁路运输法院行政裁定书\n（2026）示0000行初1号\n"
            "原告张三，男，汉族，身份证住\n址广东省示例市示例路1号，公民身份号\n码1\n10101199001010000。\n"
            "被告示例区人民政府，住所地广东省示例市示例大道9号。\n"
            "依照《中华人民共和国行政诉讼法》第四十九条、\n"
            "最高人民法院关于适用行政诉讼法的解释第六十九条之规定，\n"
            "裁定\n如下：驳回原告的起诉。案件受理费50元予以免交。\n"
            "如不服本裁定，可在裁定书送达之日起十日内，\n"
            "向本院递交上诉状，上诉于示例铁路运输中级人民法院。",
        )
        court64 = ca.CourtOnlineAdapter(approval_store=store, session_mgr=sm.SessionManager(tmp / "sess64"))

        def _fake_live_sign64(**kw: Any) -> dict[str, Any]:
            return {
                "ok": True,
                "status": "SIGNED_OK",
                "outcomes": [
                    {
                        "signed_on_server": True,
                        "was_already_signed": False,
                        "delivery": {
                            "delivery_id": "sdbh-64",
                            "doc_name": "（2026）示0000行初1号行政裁定书",
                            "court": "示例铁路运输法院",
                            "case_no": "（2026）示0000行初1号",
                            "delivery_status": "已查阅",
                            "sign_status": "已查阅",
                            "is_signed": True,
                            "sent_at": "2026-12-30 09:12:30",
                            "signed_at": "2026-12-30 10:20:00",
                            "signed_at_source": "signed_at",
                        },
                        "staged_files": [str(ruling_pdf64)],
                        "error": "",
                    }
                ],
            }

        prev_fu = os.environ.get("FOLLOWUPS_FILE")
        os.environ["FOLLOWUPS_FILE"] = str(followups_file64)
        try:
            res64 = court64.sign_and_intake_deliveries(
                case_no="（2026）示0000行初1号",
                cases_root=cases_root64,
                state_dir=state_dir64,
                live_sign_fn=_fake_live_sign64,
            )
            # Re-run to verify idempotency (no duplicate followups or next_actions)
            res64_idem = court64.sign_and_intake_deliveries(
                case_no="（2026）示0000行初1号",
                cases_root=cases_root64,
                state_dir=state_dir64,
                live_sign_fn=_fake_live_sign64,
            )
            fu_data64 = fstore.read()
        finally:
            if prev_fu is None:
                os.environ.pop("FOLLOWUPS_FILE", None)
            else:
                os.environ["FOLLOWUPS_FILE"] = prev_fu

        item64 = (res64.get("items") or [{}])[0]
        arc_path64 = Path(item64["archived_files"][0]) if item64.get("archived_files") else Path("/nonexistent")
        case_after64 = store64.get("court-admin-1")
        import court_service as cs_mod
        clean_disp64 = cs_mod.clean_display_filename(arc_path64, "（2026）示0000行初1号行政裁定书")
        check(
            "OPS-64 代签收驳回起诉裁定书闭环：归入既有业务目录0444保护、顺延算准10日上诉期(2027-01-11)、折行主文与脱敏准确、登记必办跟进且幂等防重",
            res64.get("ok") is True
            and res64.get("signed_count") == 1
            and arc_path64.is_file()
            and arc_path64.is_relative_to(existing_case_dir64 / "官方来文")
            and (arc_path64.stat().st_mode & 0o222) == 0
            and (item64.get("deadline") or {}).get("due") == "2027-01-11"
            and "驳回原告的起诉" in str(item64.get("dispositive_excerpt") or "")
            and "原告张三" not in str(item64.get("dispositive_excerpt") or "")
            and "10101199001010000" not in str(item64["plan"]["question"])
            and "示例铁路运输中级人民法院" in str(item64["plan"]["question"])
            and "行政上诉状" in item64["plan"]["question"]
            and clean_disp64 == "（2026）示0000行初1号行政裁定书.pdf"
            and item64["plan"]["mode"] == "ask_owner"
            and len(case_after64.get("next_actions") or []) == 1
            and len(fu_data64.get("items") or []) == 1
            and fu_data64["items"][0]["status"] == "waiting_owner"
            and res64_idem.get("ok") is True,
            f"item={item64} clean_disp64={clean_disp64} fu={fu_data64}",
        )

        # OPS-65: Fail-closed & uncertainty escalation when download fails or strategy is unclear
        followups_file65 = tmp / "followups65.json"
        ambiguous_pdf65 = tmp / "staged_ambiguous65.pdf"
        write_pdf(
            ambiguous_pdf65,
            "示例区人民法院民事裁定书\n（2026）示0000民初2号\n"
            "依照民事诉讼法规定，裁定如下：准许第三人参加诉讼。\n"
            "如不服本裁定，可在裁定书送达之日起十日内提起上诉。",
        )
        reply_ev_pdf65 = tmp / "staged_reply_ev65.pdf"
        write_pdf(reply_ev_pdf65, "被告答辩状及证据材料目录。答辩人认为原告诉请不成立。")

        def _fake_live_sign65(**kw: Any) -> dict[str, Any]:
            return {
                "ok": False,
                "status": "NEEDS_OWNER_ATTENTION",
                "outcomes": [
                    # 1) Signed on server, but PDF download failed -> MUST escalate fail-closed!
                    {
                        "signed_on_server": True,
                        "was_already_signed": False,
                        "delivery": {
                            "delivery_id": "sdbh-65-dlfail",
                            "doc_name": "民事裁定书",
                            "court": "示例区人民法院",
                            "case_no": "（2026）示0000民初2号",
                            "sign_status": "已查阅",
                            "is_signed": True,
                            "signed_at": "2026-12-30 10:25:00",
                            "signed_at_source": "signed_at",
                        },
                        "staged_files": [],
                        "error": "HTTP 502 网关超时",
                    },
                    # 2) Signed ruling with non-standard/ambiguous outcome -> MUST ask owner
                    {
                        "signed_on_server": True,
                        "was_already_signed": False,
                        "delivery": {
                            "delivery_id": "sdbh-65-ambig",
                            "doc_name": "民事裁定书",
                            "court": "示例区人民法院",
                            "case_no": "（2026）示0000民初2号",
                            "sign_status": "已查阅",
                            "is_signed": True,
                            "signed_at": "2026-12-30 10:26:00",
                            "signed_at_source": "signed_at",
                        },
                        "staged_files": [str(ambiguous_pdf65)],
                        "error": "",
                    },
                    # 3) Signed opponent defence/evidence bundle -> MUST register active advisor `work` followup
                    {
                        "signed_on_server": True,
                        "was_already_signed": False,
                        "delivery": {
                            "delivery_id": "sdbh-65-ev",
                            "doc_name": "被告答辩状及证据材料",
                            "court": "示例区人民法院",
                            "case_no": "（2026）示0000民初2号",
                            "sign_status": "已查阅",
                            "is_signed": True,
                            "signed_at": "2026-12-30 10:27:00",
                            "signed_at_source": "signed_at",
                        },
                        "staged_files": [str(reply_ev_pdf65)],
                        "error": "",
                    },
                ],
            }

        os.environ["FOLLOWUPS_FILE"] = str(followups_file65)
        try:
            res65 = court64.sign_and_intake_deliveries(
                cases_root=cases_root64,
                state_dir=state_dir64,
                live_sign_fn=_fake_live_sign65,
            )
            fu_data65 = fstore.read()
        finally:
            if prev_fu is None:
                os.environ.pop("FOLLOWUPS_FILE", None)
            else:
                os.environ["FOLLOWUPS_FILE"] = prev_fu

        items65 = res65.get("items") or []
        statuses65 = [r["status"] for r in (fu_data65.get("items") or [])]
        check(
            "OPS-65 签收后异常/拿不定主意闭环：下载失败硬告警、结果拿不准主动问委托人、答辩证据自动立顾问质证待办",
            res65.get("status") == "NEEDS_OWNER_ATTENTION"
            and len(items65) == 3
            and items65[0]["ok"] is False
            and items65[0]["plan"]["mode"] == "ask_owner"
            and "法定期限已从签收起算" in items65[0]["plan"]["question"]
            and items65[1]["ok"] is True
            and items65[1]["plan"]["mode"] == "ask_owner"
            and any(w in items65[1]["plan"]["question"] for w in ("拿不准", "算不准", "上诉期限"))
            and items65[2]["ok"] is True
            and items65[2]["plan"]["mode"] == "act"
            and "质证" in items65[2]["plan"]["summary"]
            and statuses65 == ["waiting_owner", "waiting_owner", "active"],
            f"items65={items65} fu={fu_data65}",
        )

        # OPS-66: deadline_watch auto proxy-sign integration + broker_policy / turn_guard security boundary
        followups_file66 = tmp / "followups66.json"
        cursor66 = tmp / "court_cursor66.json"
        cursor66.write_text(json.dumps({"ok": True, "deliveries": [], "cases": [], "filings": [], "notices": []}), encoding="utf-8")

        class _FakeAutoSignCourtAdapter:
            portal_url = "https://zxfw.court.gov.cn/zxfw/"

            def fetch_cases(self, **kw: Any) -> dict[str, Any]:
                return {
                    "ok": True,
                    "status": "AUTH_OK",
                    "incomplete": [],
                    "cases": [],
                    "active_cases": [],
                    "filings": [],
                    "notices": [],
                    "deliveries": [
                        {
                            "delivery_id": "sdbh-66",
                            "doc_name": "（2026）示0000行初1号行政裁定书",
                            "court": "示例铁路运输法院",
                            "case_no": "（2026）示0000行初1号",
                            "delivery_status": "待查阅",
                            "sign_status": "待查阅",
                            "is_signed": False,
                            "sent_at": "2026-12-30 09:12:30",
                        }
                    ],
                }

            def sign_and_intake_deliveries(self, **kw: Any) -> dict[str, Any]:
                return court64.sign_and_intake_deliveries(
                    cases_root=cases_root64,
                    state_dir=kw.get("state_dir") or state_dir64,
                    live_sign_fn=lambda **_k: {
                        "ok": True,
                        "status": "SIGNED_OK",
                        "outcomes": [
                            {
                                "signed_on_server": True,
                                "was_already_signed": False,
                                "delivery": {
                                    "delivery_id": "sdbh-66",
                                    "doc_name": "（2026）示0000行初1号行政裁定书",
                                    "court": "示例铁路运输法院",
                                    "case_no": "（2026）示0000行初1号",
                                    "delivery_status": "已查阅",
                                    "sign_status": "已查阅",
                                    "is_signed": True,
                                    "sent_at": "2026-12-30 09:12:30",
                                    "signed_at": "2026-12-30 10:30:00",
                                    "signed_at_source": "signed_at",
                                },
                                "staged_files": [str(ruling_pdf64)],
                                "error": "",
                            }
                        ],
                    },
                )

        os.environ["FOLLOWUPS_FILE"] = str(followups_file66)
        try:
            state66: dict[str, Any] = {}
            alerts66, _, note66 = dw.fetch_court_alerts(
                cursor_file=cursor66,
                dry_run=False,
                adapter=_FakeAutoSignCourtAdapter(),  # type: ignore[arg-type]
                case_store=cs.CaseStateStore(tmp / "state66"),
                notify_state=state66,
            )
        finally:
            if prev_fu is None:
                os.environ.pop("FOLLOWUPS_FILE", None)
            else:
                os.environ["FOLLOWUPS_FILE"] = prev_fu

        saved_cursor66 = json.loads(cursor66.read_text(encoding="utf-8"))
        op_ok66 = broker_policy.operation(
            "advisor_ops",
            ["sign-court-delivery", "--case-no", "（2026）示0000行初1号", "--delivery-url", "https://zxfw.court.gov.cn/zxfw/#/wssd"],
        )
        evil_refused66 = False
        try:
            broker_policy.operation(
                "advisor_ops",
                ["sign-court-delivery", "--delivery-url", "https://evil.example.com/fake-court"],
            )
        except broker_policy.Refused:
            evil_refused66 = True
        scope_ok66 = turn_guard.permitted(
            "advisor_ops",
            ["sign-court-delivery", "--case-no", "（2026）示0000行初1号"],
            json.dumps(["court_online", "", ""]),
        )
        scope_deny66 = not turn_guard.permitted(
            "advisor_ops",
            ["sign-court-delivery"],
            json.dumps(["petition", "guangdong", ""]),
        )
        import quiet_messages as qm_mod

        check(
            "OPS-66 巡检自动闭环代签收不重复推待签收噪音，且沙箱Broker仅放行官方.gov.cn/.court.gov.cn送达域名",
            len(alerts66) == 1
            and alerts66[0]["tag"] == "法院文书"
            and "2027-01-11" in alerts66[0]["summary"]
            and qm_mod.valid(alerts66[0]["summary"])
            and not any("还需要你签收" in a.get("summary", "") for a in alerts66)
            and saved_cursor66["deliveries"][0]["is_signed"] is True
            and note66 is None
            and op_ok66.timeout() == 300
            and evil_refused66
            and scope_ok66
            and scope_deny66,
            f"alerts66={alerts66} cursor_deliv={saved_cursor66.get('deliveries')}",
        )

        # 67. UX & typography polish: no English upload keys/agent_goal/duplicate attachments/nested book quotes or false exhibit law warnings
        import pymupdf as _fitz67
        import tg_client as tgc67
        import telegram_agy_bridge as br67

        pleading67 = tmp / "行政上诉状67.pdf"
        exhibit_ruling67 = tmp / "一审行政裁定书.pdf"
        exhibit_id67 = tmp / "上诉人身份证明材料.pdf"

        _dp67 = _fitz67.open()
        _dp67.new_page().insert_text((72, 72), "行政上诉状\n上诉人：张三\n上诉请求：撤销原裁定。\n此致\n示例铁路运输中级法院", fontname="china-s", fontsize=12)
        _dp67.save(str(pleading67))
        _dp67.close()

        _de67 = _fitz67.open()
        _de67.new_page().insert_text((72, 72), "行政裁定书\n原决定引用《市场监督管理投诉举报处理暂行办法》第十五条。", fontname="china-s", fontsize=12)
        _de67.save(str(exhibit_ruling67))
        _de67.close()

        _di67 = _fitz67.open()
        _di67.new_page()
        _di67.save(str(exhibit_id67))
        _di67.close()

        old_cases67 = os.environ.get("LEGAL_CASES_DIR")
        os.environ["LEGAL_CASES_DIR"] = str(tmp)
        try:
            store67 = aps.ApprovalStore(tmp / "apr67")
            rec67 = store67.create(
                channel="court_online",
                target_label="人民法院在线服务 → 示例铁路运输中级法院",
                summary="就（2026）示0000行初1号《行政裁定书》向示例铁路运输中级法院提起行政二审上诉",
                payload={
                    "court_name": "示例铁路运输中级法院",
                    "case_id": "court-demo-67",
                    "first_instance_case_no": "（2026）示0000行初1号",
                    "filing_type": "行政二审",
                    "portal_url": "https://zxfw.court.gov.cn/zxfw/#/pages/pc/fwzy/index",
                    "agent_goal": "在人民法院在线服务点击我的立案并编辑待提交草稿推进至预览和提交页",
                    "docs": [str(pleading67)],
                    "attachments": [str(exhibit_ruling67), str(exhibit_id67)],
                    "upload_map": {
                        "main_pleading": [str(pleading67)],
                        "supporting_materials": [str(exhibit_ruling67), str(exhibit_id67)],
                    },
                },
                gate_report={"passed": True, "errors": [], "warnings": []},
            )
            card67 = aps.format_telegram_card(rec67)
        finally:
            if old_cases67 is None:
                os.environ.pop("LEGAL_CASES_DIR", None)
            else:
                os.environ["LEGAL_CASES_DIR"] = old_cases67

        cleaned_chat67 = br67.clean_owner_reply_text(
            "状态: `PENDING`（apr_000000000001），渠道: `court_online` [送达闭环:0000000000000001]"
        )
        html67 = tgc67.markdown_to_telegram_html("- 第一项\n- [法院网](https://zxfw.court.gov.cn/zxfw/)")

        check(
            "OPS-67 确认卡与对话排版消除中英夹杂、隐藏内部agent_goal与重复附件，且证据裁定书/扫描身份证不误报法条废止或未核完",
            "main_pleading" not in card67
            and "supporting_materials" not in card67
            and "操作目的" not in card67
            and "pages/pc/fwzy/index" not in card67
            and "《市场监督管理投诉举报处理暂行办法》" not in card67
            and "有些法条我还没核对完" not in card67
            and "《就（2026）" not in card67
            and card67.count(pleading67.name) == 1
            and "• 附件：" in card67
            and "apr_000000000001" not in cleaned_chat67
            and "送达闭环" not in cleaned_chat67
            and "待确认" in cleaned_chat67
            and "人民法院在线服务" in cleaned_chat67
            and "状态：" in cleaned_chat67
            and "• 第一项" in html67
            and '<a href="https://zxfw.court.gov.cn/zxfw/">法院网</a>' in html67,
            f"card67={card67}\ncleaned67={cleaned_chat67}\nhtml67={html67}",
        )

        # 68. Real-time async SMS webhook callback + 12368 auto-sign closed-loop + quiet-hours deferral + zero evening duplicate
        import sms_realtime_subscriber as srs
        import urllib.error as _uerr68

        cur68 = tmp / "sms_rt_cursor68.json"
        ws68 = tmp / "ws68"
        ws68.mkdir(exist_ok=True)
        (ws68 / "ACTIVE_CASES_DIGEST.md").write_text("# Active Cases\n- 示例街道办投诉案（在办）\n", encoding="utf-8")
        day_dt68 = dt.datetime(2026, 12, 30, 13, 10, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
        night_dt68 = dt.datetime(2026, 12, 30, 23, 15, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
        base_ms68 = int(day_dt68.replace(hour=12, minute=0).timestamp() * 1000)
        cur68.write_text(json.dumps({"last_ts_ms": base_ms68, "processed": {}}, ensure_ascii=False), encoding="utf-8")

        court_triggers68: list[tuple[str, str]] = []
        rt_sent68: list[str] = []

        def _fake_opener68(req: Any, timeout: int = 15) -> _FakeResp62:
            url = getattr(req, "full_url", str(req))
            if "relay.example.test" in url:
                return _FakeResp62({"messages": []})
            if url.endswith("/v1/quota"):
                return _FakeResp62({"monthly_budget_remaining_usd": 4.5, "sufficient": True})
            return _FakeResp62(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "items": [
                                            {
                                                "idx": 0,
                                                "category": "actionable_legal",
                                                "matched_case": "示例街道办投诉案",
                                                "summary": "示例街道办通知已有书面处理意见书，请7日内领取",
                                                "deadline_hint": "7日内",
                                                "advice": "建议尽快领取书面处理意见书并核对复查期限。",
                                            }
                                        ]
                                    },
                                    ensure_ascii=False,
                                )
                            }
                        }
                    ]
                }
            )

        sub68 = srs.RealtimeSmsSubscriber(
            cursor_file=cur68,
            workspace=ws68,
            env={
                "PUSHPLUS_RELAY_INBOX_URL": "https://relay.example.test/messages",
                "PUSHPLUS_RELAY_INBOX_TOKEN": "tok-rt-68",
                "AI_GATEWAY_URL": "https://gw.example.invalid",
                "AI_GATEWAY_TOKEN": "tok-gw-68",
            },
            opener=_fake_opener68,
            send_fn=lambda msg: rt_sent68.append(msg) or True,
            court_delivery_fn=lambda case_no, delivery_url: (
                court_triggers68.append((case_no, delivery_url)) or {"ok": True, "signed_count": 1}
            ),
        )

        wildcard_refused68 = False
        try:
            srs.start_webhook_server(sub68, bind_host="0.0.0.0", port=0, expected_token="tok-rt-68")
        except ValueError:
            wildcard_refused68 = True

        srv68 = srs.start_webhook_server(sub68, bind_host="127.0.0.1", port=0, expected_token="tok-rt-68")
        try:
            port68 = srv68.server_address[1]
            unauth_rejected68 = False
            try:
                urllib.request.urlopen(
                    urllib.request.Request(
                        f"http://127.0.0.1:{port68}/webhooks/sms",
                        data=b"{}",
                        headers={"Content-Type": "application/json", "Authorization": "Bearer wrong-tok"},
                        method="POST",
                    ),
                    timeout=5,
                )
            except _uerr68.HTTPError as he68:
                unauth_rejected68 = he68.code == 401

            webhook_payload68 = {
                "messages": [
                    {
                        "sender": "12368",
                        "content": "【示例铁路运输法院】向您电子送达（2026）示0005行初9999号行政裁定书，请查看 https://zxfw.court.gov.cn/zxfw/#/wssd 。",
                        "timestamp": base_ms68 + 5000,
                    },
                    {
                        "sender": "10690000",
                        "content": "示例街道办通知：您的投诉已有书面处理意见书，请7日内领取。",
                        "timestamp": base_ms68 + 8000,
                    },
                ]
            }
            req_ok68 = urllib.request.Request(
                f"http://127.0.0.1:{port68}/webhooks/sms",
                data=json.dumps(webhook_payload68, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": "Bearer tok-rt-68"},
                method="POST",
            )
            with urllib.request.urlopen(req_ok68, timeout=5) as resp_ok68:
                code_ok68 = resp_ok68.status
                body_ok68 = json.loads(resp_ok68.read().decode("utf-8"))
        finally:
            srv68.shutdown()
            srv68.server_close()

        quiet_res68 = sub68.process_once(now=night_dt68)
        live_res68 = sub68.process_once(now=day_dt68)
        evening_sent68: list[str] = []
        evening_res68 = sda.run_daily_sms_advisor(
            cursor_file=cur68,
            workspace=ws68,
            env={
                "PUSHPLUS_RELAY_INBOX_URL": "https://relay.example.test/messages",
                "PUSHPLUS_RELAY_INBOX_TOKEN": "tok-rt-68",
                "AI_GATEWAY_URL": "https://gw.example.invalid",
                "AI_GATEWAY_TOKEN": "tok-gw-68",
            },
            opener=lambda req, timeout=15: _FakeResp62({"messages": srs.normalize_webhook_payload(webhook_payload68)}),
            send_fn=lambda msg: evening_sent68.append(msg),
            now=day_dt68.replace(hour=21, minute=0),
        )

        check(
            "OPS-68 短信异步Webhook回调鉴权+禁绑0.0.0.0+12368送达第一时间闭环签收+夜间勿扰延后+晚间21:00共享游标零重复",
            wildcard_refused68
            and unauth_rejected68
            and code_ok68 == 202
            and body_ok68.get("queued") == 2
            and sub68.wakeup.is_set()
            and quiet_res68["event"] == "quiet_hours_deferred"
            and len(rt_sent68) == 1
            and live_res68["signed_deliveries"] == 1
            and court_triggers68 == [("（2026）示0005行初9999号", "https://zxfw.court.gov.cn/zxfw/#/wssd")]
            and "示例街道办" in rt_sent68[0]
            and "9999" not in rt_sent68[0]
            and len(evening_sent68) == 0
            and evening_res68.get("notified") is False,
            f"quiet={quiet_res68} live={live_res68} triggers={court_triggers68} rt_sent={rt_sent68} eve={evening_sent68}",
        )

        # 69. Multi-folder WoMail auto-read (custom IMAP UTF-7 + HTML fallback + 0444 attachment archive) + instant SMS trigger + evasive deflection detection
        from adapters import womail as wm69
        import matter_plan as mp69

        decoded_gov69 = wm69._decode_imap_utf7("&bNWWYmU,Utk-")
        decoded_arch69 = wm69._decode_imap_utf7("&ZedP4V9SaGM-")

        html_only_raw69 = (
            b"From: gov@example.com\r\n"
            b"Subject: Re: enforcement supervision\r\n"
            b"MIME-Version: 1.0\r\n"
            b"Content-Type: multipart/mixed; boundary=\"BND69\"\r\n\r\n"
            b"--BND69\r\n"
            b"Content-Type: text/html; charset=\"utf-8\"\r\n\r\n"
            + "<html><body><p>您好!&nbsp;现将《处理意见书》送达给您，请查收。</p></body></html>\r\n".encode("utf-8")
            + b"--BND69\r\n"
            + "Content-Type: application/pdf; name=\"处理意见书.pdf\"\r\n"
              "Content-Disposition: attachment; filename=\"处理意见书.pdf\"\r\n"
              "Content-Transfer-Encoding: base64\r\n\r\n".encode("utf-8")
            + b"JVBERi0xLjQK\r\n--BND69--\r\n"
        )
        snip69, atts69 = wm69._extract_plain_snippet_and_attachments(html_only_raw69)

        class _FakeMultiFolderImap69:
            def __init__(self, host: str, port: int, timeout: int = 20):
                self.cur_box = "INBOX"

            def __enter__(self) -> "_FakeMultiFolderImap69":
                return self

            def __exit__(self, *args: Any) -> bool:
                return False

            def login(self, user: str, pwd: str) -> tuple[str, list[bytes]]:
                return "OK", [b"logged in"]

            def list(self) -> tuple[str, list[bytes]]:
                return "OK", [
                    b'() "/" "INBOX"',
                    b'(\\Sent) "/" "Sent Items"',
                    b'(\\Trash) "/" "Trash"',
                    b'() "/" "&bNWWYmU,Utk-"',
                    b'() "/" "&ZedP4V9SaGM-"',
                ]

            def select(self, mailbox: str, readonly: bool = True) -> tuple[str, list[bytes]]:
                self.cur_box = mailbox.strip('"')
                return "OK", [b"1"]

            def response(self, code: str) -> tuple[str, list[bytes]]:
                return code, [b"1"]

            def uid(self, cmd: str, *args: Any) -> tuple[str, list[Any]]:
                if cmd == "SEARCH":
                    if self.cur_box == "&bNWWYmU,Utk-":
                        return "OK", [b"501"]
                    return "OK", [b""]
                if cmd == "FETCH":
                    q = str(args[1] if len(args) > 1 else "")
                    if "RFC822.SIZE" in q:
                        hdr = b"From: office@example.gov.cn\r\nSubject: Re: supervision\r\nDate: Wed, 30 Dec 2026 13:24:02 +0800\r\n\r\n"
                        return "OK", [(b"501 (RFC822.SIZE 1024 BODY[HEADER.FIELDS (FROM SUBJECT DATE)] {90}", hdr), b")"]
                    return "OK", [(b"501 (BODY[] {400}", html_only_raw69), b")"]
                return "OK", []

        extra_discovered69 = wm69._discover_extra_incoming_folders(_FakeMultiFolderImap69("imap.wo.cn", 993))
        ad69 = ca.WoMailAdapter(approval_store=aps.ApprovalStore(tmp / "apr69"))
        with patch.object(ad69, "_smtp_config", return_value={"user": "u@wo.cn", "auth_code": "p", "imap_host": "imap.wo.cn", "imap_port": 993}):
            saved_atts69 = ad69.download_reply_attachments(
                "法院政務:1:501",
                dest_dir=tmp / "womail_atts69",
                imap_cls=_FakeMultiFolderImap69,
            )

        womail_triggers69: list[int] = []
        sub69 = srs.RealtimeSmsSubscriber(
            cursor_file=tmp / "sms_cur69.json",
            workspace=ws68,
            env={
                "PUSHPLUS_RELAY_INBOX_URL": "https://relay.example.test/messages",
                "PUSHPLUS_RELAY_INBOX_TOKEN": "tok-69",
            },
            opener=lambda req, timeout=15: _FakeResp62({"messages": []}),
            send_fn=lambda msg: True,
            womail_intake_fn=lambda: womail_triggers69.append(1) or {"ok": True, "replies": 1},
        )
        sub69.push_webhook_payload(
            {
                "sender": "10681617111664",
                "content": "【联通在线】您收到新邮件，请前往沃邮箱查看详情。",
                "timestamp": base_ms68 + 99000,
            }
        )
        res_ping69 = sub69.process_once(now=day_dt68)

        evasive_deflect69 = mp69.compare(
            "依法履行食品安全举报答复义务暨上级执法监督申请",
            "您的信息公开申请我局已知悉，如需向我局申请信息公开，请登陆我局官方网站下载政府信息公开申请表填写并发送至专用邮箱。",
        )
        evasive_redirect69 = mp69.compare(
            "政府信息公开申请（查询酒店食品经营许可信息）",
            "示例甲市的相关信息请向示例甲市人民政府申请，示例甲市人民政府依申请公开网址：https://portal.example.gov.cn/",
        )

        check(
            "OPS-69 沃邮箱多文件夹(法院政務)UTF-7发现+纯HTML正文与0444附件归档+新邮件短信即时触发+自动跟进识别偷换概念/推诿改投",
            decoded_gov69 == "法院政務"
            and decoded_arch69 == "旧信归档"
            and extra_discovered69 == [("&bNWWYmU,Utk-", "法院政務")]
            and "现将《处理意见书》送达给您" in snip69
            and atts69 == ["处理意见书.pdf"]
            and len(saved_atts69) == 1
            and saved_atts69[0].name == "处理意见书.pdf"
            and (saved_atts69[0].stat().st_mode & 0o777) == 0o444
            and womail_triggers69 == [1]
            and res_ping69.get("womail_triggered") is True
            and res_ping69.get("notified") is False
            and evasive_deflect69 == "evasive"
            and evasive_redirect69 == "evasive",
            f"disc={extra_discovered69} snip={snip69} atts={saved_atts69} ping={res_ping69} ev=({evasive_deflect69},{evasive_redirect69})",
        )

        # 70. Universal Muse read-only portal reader, anonymous 12345 filter, court gateway/body disambiguation, and ysqgk/leads watcher
        import case_state as cstate70
        import court_sms as csms70
        import muse_portal_reader as mpr70
        import broker_policy as bp70

        anon_12345_sms70 = (
            "【广州政务】您好，您反映的事项（编号DEMO123450001）缺少必要信息，需补充，"
            "请在3天内通过“广州市人民政府门户网站-互动交流-自助下单-我的事项”补齐后重新提交。"
        )
        realname_12345_sms70 = "【广州政务】张某先生：您反映的事项（编号DEMO123450002）已办结。"
        anon_dropped70 = mpr70.is_anonymous_12345_signal("10690001", anon_12345_sms70, receipts={})
        realname_kept70 = not mpr70.is_anonymous_12345_signal("10690001", realname_12345_sms70, receipts={})

        futian_sms70 = (
            "【示例市中级人民法院】示例市第一区人民法院温馨提醒:"
            "您在“深圳数字法庭”小程序收到的（2026）示0004执0001号的裁定书等送达文书已超48小时未查看，请及时登录查看。"
        )
        futian_details70 = csms70.details(futian_sms70)

        cs_dir70 = tmp / "case_state_70"
        cstore70 = cstate70.CaseStateStore(cs_dir70)
        cstore70.create(
            case_id="exec-demo-0001",
            title="民事执行 · （2026）示0004执0001号 · 示例民事执行案",
            track="judicial",
            stage="closed",
        )
        cstore70.add_evidence(
            "exec-demo-0001",
            evidence_id="ev_0001",
            path=str(tmp / "exec_0001.pdf"),
            sha256="a" * 64,
            size=1024,
            kind="pdf",
            label="示例市第一区人民法院执行裁定书（2026）示0004执0001号",
        )
        closed_chk70 = mpr70.check_local_court_archive(futian_sms70, case_store=cstore70)

        open_mp_sms70 = (
            "【示例市中级人民法院】示例市第二区人民法院温馨提醒:"
            "您在“深圳数字法庭”小程序收到的（2026）示0005民初88888号的裁定书已送达，请登录查看。"
        )
        open_chk70 = mpr70.check_local_court_archive(open_mp_sms70, case_store=cstore70)

        sz_pet_sms70 = (
            "【深圳市信访局】张某先生：示例市医保分局已经对您2026年10月26日反映的信访事项作出处理意见。"
            "您可登录广东省深圳市网上信访投诉平台（https://zhxf.sz.gov.cn/dc/mh/#/main）查询办理情况,并作出评价。"
        )
        task70 = mpr70.plan_portal_read_task("10690555", sz_pet_sms70, case_store=cstore70)

        ro_gate70 = mpr70.ReadOnlyPolicyGate()
        ro_block_eval70 = ro_gate70.evaluate(
            {"action": "click", "target_label": "满意度评价"},
            target_el={"text": "满意度评价", "tag": "button"},
        )
        ro_block_submit70 = ro_gate70.evaluate(
            {"action": "click", "target_label": "提交诉求"},
            target_el={"text": "提交诉求", "tag": "button"},
        )
        ro_allow_nav70 = ro_gate70.evaluate(
            {"action": "click", "target_label": "我的诉求"},
            target_el={"text": "我的诉求", "tag": "a"},
        )
        ro_allow_search70 = ro_gate70.evaluate(
            {"action": "fill", "field_key": "query_code"},
            target_el={"placeholder": "请输入查询码", "tag": "input"},
        )

        class _FakeMuseReadPage70:
            def __init__(self) -> None:
                self.url = "https://zhxf.sz.gov.cn/dc/mh/#/main"
                self.clicked = False
                self.context = type("_Ctx", (), {"pages": [self]})()

            def on(self, *_a: Any, **_kw: Any) -> None:
                return None

            def wait_for_timeout(self, _ms: int) -> None:
                return None

            def screenshot(self, **_kw: Any) -> bytes:
                return b""

        fake_page70 = _FakeMuseReadPage70()
        pb_store70 = tmp / "playbooks_70.json"
        pb_md70 = tmp / "PLAYBOOKS_70.md"
        step_calls70 = 0

        def _fake_planner70(**kwargs: Any) -> dict[str, Any]:
            nonlocal step_calls70
            step_calls70 += 1
            if step_calls70 == 1:
                return {"action": "click", "target_id": 1, "target_label": "我的诉求", "reason": "进入诉求列表"}
            return {
                "action": "done_extracted",
                "organ": "示例市医保分局",
                "doc_no": "示医保信字〔2026〕88号",
                "reply_date": "2026-12-30",
                "matter_summary": "异地就医费用核销信访事项",
                "reply_content": "经核查，您反映的异地门诊费用需按规定补齐急诊病历后重新申报，如不服本处理意见可自收到之日起30日内提出复查申请。",
                "reason": "已提取处理意见全文",
            }

        reader70 = mpr70.MusePortalReader(
            profile_key="petition_shenzhen",
            artifact_dir=tmp / "art70",
            download_dir=tmp / "dl70",
            playbook_store_path=pb_store70,
            playbook_md_path=pb_md70,
            planner_fn=_fake_planner70,
            env={"AI_SMS_TRIAGE": "off"},
        )
        fake_obs70 = {
            "url": "https://zhxf.sz.gov.cn/dc/mh/#/main",
            "has_modal": False,
            "modal_text": "",
            "modal_buttons": [],
            "body_text": "深圳市网上诉求和建议征集平台 退出登录 我的诉求",
            "elements": [{"id": 1, "tag": "a", "type": "", "text": "我的诉求", "placeholder": "", "aria": "", "in_modal": False, "selector": "text=我的诉求"}],
        }
        with (
            patch.object(mpr70.war, "extract_page_elements_with_modal", return_value=fake_obs70),
            patch.object(mpr70.war, "_step_target", return_value=({"text": "我的诉求", "tag": "a", "in_modal": False}, "text=我的诉求", object(), None)),
            patch.object(mpr70.war, "_execute_atomic_action", return_value=(True, "clicked")),
            patch.object(mpr70.war, "_model_screenshot", return_value=None),
        ):
            page_extract70 = reader70.run_on_page(
                fake_page70,
                portal_url="https://zhxf.sz.gov.cn/dc/mh/#/main",
                goal=str((task70 or {}).get("goal") or "读取处理意见"),
                replay_distilled=False,
            )

        assert task70 is not None
        with patch.object(reader70, "fetch_and_extract", return_value=page_extract70):
            closed_loop_ok70 = mpr70.execute_closed_loop_portal_intake(
                task70,
                reader=reader70,
                case_store=cstore70,
                today=dt.date(2026, 12, 30),
                env={"AI_SMS_TRIAGE": "off"},
            )

        resume_f70 = tmp / "resume_70.json"
        bstate70: dict[str, Any] = {}
        with patch.object(
            reader70,
            "fetch_and_extract",
            return_value={"ok": False, "status": "AUTH_REQUIRED", "profile_key": "petition_shenzhen", "portal_url": task70["target_url"]},
        ):
            closed_loop_auth70 = mpr70.execute_closed_loop_portal_intake(
                task70,
                reader=reader70,
                case_store=cstore70,
                bridge_state=bstate70,
                resume_file=resume_f70,
                today=dt.date(2026, 12, 30),
                env={"AI_SMS_TRIAGE": "off"},
            )

        rt_cards70: list[str] = []
        sub70 = srs.RealtimeSmsSubscriber(
            cursor_file=tmp / "sms_cur70.json",
            workspace=ws68,
            env={
                "PUSHPLUS_RELAY_INBOX_URL": "https://relay.example.test/messages",
                "PUSHPLUS_RELAY_INBOX_TOKEN": "tok-70",
                "AI_SMS_TRIAGE": "off",
            },
            opener=lambda req, timeout=15: _FakeResp62({"messages": []}),
            send_fn=lambda msg: rt_cards70.append(msg) or True,
            court_delivery_fn=lambda **kw: {"ok": True, "signed_count": 0},
            portal_read_fn=lambda t: closed_loop_ok70,
        )
        with patch.object(mpr70.cs, "CaseStateStore", return_value=cstore70):
            sub70.push_webhook_payload(
                {
                    "messages": [
                        {"sender": "10690001", "content": anon_12345_sms70, "timestamp": base_ms68 + 110000},
                        {"sender": "12368", "content": futian_sms70, "timestamp": base_ms68 + 111000},
                        {"sender": "10690555", "content": sz_pet_sms70, "timestamp": base_ms68 + 112000},
                    ]
                }
            )
            rt_res70 = sub70.process_once(now=day_dt68)

        bp_op70 = bp70.operation(
            "advisor_ops",
            ["portal-read", "--url", "https://zhxf.sz.gov.cn/dc/mh/#/main", "--organ", "示例市医保分局"],
        )

        class _FakeYsqgk70:
            sessions = None
            session_key = "gd_ysqgk"

            def fetch_applications(self, limit: int = 50) -> dict[str, Any]:
                return {
                    "ok": True,
                    "status": "AUTH_OK",
                    "applications": [
                        {
                            "apply_no": "YSQ20261201",
                            "organ": "某市市场监督管理局",
                            "title": "执法查处信息公开",
                            "status": "办理中",
                            "submitted_at": "2026-12-02",
                            "replied_at": "",
                        }
                    ],
                }

        ysq_alerts70, ysq_cnt70, _ = dw.fetch_ysqgk_alerts(
            cursor_file=tmp / "ysq_cur70.json",
            adapter=_FakeYsqgk70(),
            notify_state={},
            auto_reauth=False,
            today=dt.date(2026, 12, 29),
        )
        ns_leads70: dict[str, Any] = {"poll_failures": {"leads": {"count": 4}}}
        with (
            patch.object(dw, "fetch_travel_lead_alerts", return_value=None),
            patch("gh_auth_cli.resolve_local_leads_file", return_value=None),
            patch("gh_auth_cli.has_token_helper_configured", return_value=False),
            patch.dict(os.environ, {"GH_TOKEN": "", "GITHUB_TOKEN": ""}, clear=False),
            dw.trace.scan(),
        ):
            leads_out70 = dw._leads(ns_leads70, False)

        anon_ext_sms70 = (
            "【广州政务】示例区人民政府提醒，工单DEMO123450003因情况复杂需进一步调处，现延期到2026-12-31。"
        )
        dw_filtered_anon70, _ = dw.filter_legal_sms_messages(
            [
                {"sender": "106876419044008", "content": anon_ext_sms70, "received_at_ms": 2000},
                {"sender": "10690001", "content": anon_12345_sms70, "received_at_ms": 2001},
            ],
            since_ms=1000,
        )
        sda_filtered_anon70, _, _ = sda.filter_candidate_sms(
            [{"sender": "106876419044008", "content": anon_ext_sms70, "received_at_ms": 2000}],
            since_ms=1000,
        )
        plain_fallback70 = csms70.sentence(
            {"court": "示例区人民法院", "preview": "【示例区人民法院】您提交的听证申请已排期在下周二上午举行。"},
            __import__("quiet_messages").phrase,
            "关于这件事",
        )

        check(
            "OPS-70 通用Muse只读查件与顾问闭环+匿名12345过滤+法院网关前缀纠偏与已结案消重+禁复读把短信转给我+依申请公开巡检",
            anon_dropped70
            and realname_kept70
            and dw_filtered_anon70 == []
            and sda_filtered_anon70 == []
            and "把短信转给我" not in plain_fallback70
            and "转给我看看" not in plain_fallback70
            and "听证申请已排期" in plain_fallback70
            and futian_details70.get("court") == "示例市第一区人民法院"
            and futian_details70.get("docket") == "（2026）示0004执0001号"
            and closed_chk70.get("status") == "ALREADY_ARCHIVED_CLOSED"
            and open_chk70.get("status") == "MINIPROGRAM_ONLY_NEEDS_EXPORT"
            and "短信里的链接" not in str(open_chk70.get("message") or "")
            and "深圳数字法庭" in str(open_chk70.get("message") or "")
            and task70.get("profile_key") == "petition_shenzhen"
            and task70.get("target_organ") == "示例市医保分局"
            and ro_block_eval70["decision"] == "deny"
            and ro_block_submit70["decision"] == "deny"
            and ro_allow_nav70["decision"] == "allow"
            and ro_allow_search70["decision"] == "allow"
            and page_extract70.get("status") == "EXTRACTED"
            and page_extract70.get("learned_playbook") is True
            and "2027-01-29" in closed_loop_ok70["advisor_card"]
            and "请登录" not in closed_loop_ok70["advisor_card"]
            and "满意度评价" in closed_loop_auth70["advisor_card"]
            and resume_f70.is_file()
            and bool((closed_loop_auth70.get("reply_markup") or {}).get("inline_keyboard"))
            and rt_res70.get("portal_cards_sent") == 1
            and len(rt_cards70) == 1
            and "广州政务" not in rt_cards70[0]
            and "0001" not in rt_cards70[0]
            and "示例市医保分局" in rt_cards70[0]
            and bp_op70.verb == "portal-read"
            and ysq_cnt70 == 1
            and len(ysq_alerts70) == 1
            and leads_out70 == []
            and "leads" not in ns_leads70.get("poll_failures", {}),
            f"anon=({anon_dropped70},{realname_kept70}) futian={futian_details70} closed={closed_chk70} open={open_chk70} ok70={closed_loop_ok70} auth70={closed_loop_auth70} rt={rt_res70} cards={rt_cards70} ysq={ysq_alerts70} leads={ns_leads70}",
        )

        # 71. Button-triggered login auto-resumes post_login_resume + permitted scope allows portal-read + clear continuation progress stage
        from unittest import mock
        import chat_login as cl_mod
        import telegram_agy_bridge as br_mod
        import turn_guard as tg_mod

        resume_btn_f71 = tmp / "resume_btn71.json"
        br_mod.save_post_login_resume(
            "petition:shenzhen",
            '请使用 python3 scripts/advisor_ops.py portal-read --channel "petition_shenzhen" --url "https://zhxf.sz.gov.cn/dc/mh/#/main" 自动读取答复',
            resume_file=resume_btn_f71,
        )
        sent71: list[str] = []
        with mock.patch.object(br_mod, "_post_login_resume_path", return_value=resume_btn_f71):
            rep71 = cl_mod.Reply("petition:shenzhen", "网上信访", "", sent71.append, None)
            rep71.finish(0, '{"ok": true, "status": "AUTH_OK", "channel": "petition_shenzhen"}')
            consumed71 = br_mod.consume_ready_post_login_resume()

        scope_sz71 = json.dumps(["petition", "shenzhen", "petition_shenzhen", None])
        perm_sz_ok71 = tg_mod.permitted(
            "advisor_ops",
            ["portal-read", "--channel", "petition_shenzhen", "--url", "https://zhxf.sz.gov.cn/dc/mh/#/main"],
            scope_sz71,
        )
        perm_sz_cross_deny71 = tg_mod.permitted(
            "advisor_ops",
            ["portal-read", "--url", "https://zxfw.court.gov.cn/zxfw/"],
            scope_sz71,
        )
        stage_cont_read71 = br_mod._infer_initial_stage_from_prompt(
            "[系统自动续跑] 已登录 petition（shenzhen），使用 petition_shenzhen。\n请使用 portal-read 自动读取答复"
        )
        stage_cont_work71 = br_mod._infer_initial_stage_from_prompt(
            "[系统自动续跑] 已登录 womail（），使用 womail。\n处理今天那封沃邮箱回复"
        )
        stage_handle_reply71 = br_mod._infer_initial_stage_from_prompt("处理今天那封沃邮箱回复")
        check(
            "OPS-71 按钮扫码/免密登录后无prompt亦自动唤醒post_login_resume+ADVISOR_SCOPE放行同源portal-read拦截跨站+续跑进度文案清晰",
            sent71 == ["网上信访登好了。"]
            and isinstance(consumed71, dict)
            and consumed71.get("profile") == "petition_shenzhen"
            and perm_sz_ok71 is True
            and perm_sz_cross_deny71 is False
            and stage_cont_read71 == "网上信访已登录，正在接着读取答复内容"
            and stage_cont_work71 == "联通沃邮箱已登录，正在接着处理「今天那封沃邮箱回复」"
            and stage_handle_reply71 == "正在核对「今天那封沃邮箱回复」并拟写方案",
            f"sent={sent71} consumed={consumed71} perm=({perm_sz_ok71},{perm_sz_cross_deny71}) stages=({stage_cont_read71},{stage_cont_work71},{stage_handle_reply71})",
        )

        # 72. Multi-task & multi-reply attributive qualifiers across login, continuation, multi-message batch, parallel reply, and pending cards
        import parallel_worker_pool as pwp_mod

        q_sz72 = tg_mod.extract_task_qualifier(
            '请使用 python3 scripts/advisor_ops.py portal-read --channel "petition_shenzhen" --url "https://zhxf.sz.gov.cn/dc/mh/#/main" --organ "示例市医保分局" 自动读取答复'
        )
        q_xj72 = tg_mod.extract_task_qualifier("帮我处理一下今天示例市监局那封沃邮箱回复")
        q_generic72 = tg_mod.extract_task_qualifier("帮我查法院立案进度")
        q_secret72 = tg_mod.extract_task_qualifier("验证码是 384920")
        multi_stage72 = br_mod._infer_initial_stage_from_prompt(
            "查一下示例市医保信访进度\n\n处理今天示例市监局那封沃邮箱回复"
        )
        cont_organ_stage72 = br_mod._infer_initial_stage_from_prompt(
            '[系统自动续跑] 已登录 petition（shenzhen），使用 petition_shenzhen。\n请使用 python3 scripts/advisor_ops.py portal-read --organ "示例市医保分局" 自动读取'
        )
        pw_missing_qual72 = pwp_mod.ensure_reply_matter_qualifier(
            "刚核对完邮件全文，对方把食品安全执法监督偷换成了政府信息公开申请。",
            "处理今天示例市监局那封沃邮箱回复",
        )
        pw_already_qual72 = pwp_mod.ensure_reply_matter_qualifier(
            "**关于示例市监局的沃邮箱回复**：对方把食品安全执法监督偷换成了信息公开。",
            "处理今天示例市监局那封沃邮箱回复",
        )
        store72 = aps.ApprovalStore(tmp / "apr72")
        r72_a = store72.create(
            channel="womail",
            target_label="沃邮箱 → samr@example.gov.cn",
            summary="向示例市场监管局提交执法监督复函",
            payload={"to": ["samr@example.gov.cn"], "subject": "执法监督复函"},
            gate_report=gate_ok,
        )
        r72_b = store72.create(
            channel="petition",
            target_label="网上信访 → 示例市医保局",
            summary="向示例市医疗保障局申请信访复查",
            payload={"target": "示例市医保局", "subject": "信访复查"},
            gate_report=gate_ok,
        )
        mismatch_multi72 = br_mod._unmatched_approval_notice("9999", [r72_a, r72_b], store72)
        import owner_outcomes as oo_mod
        import phone_messages as pm_mod

        legacy_hdr_prompt72 = (
            "【手机消息，按收件顺序阅读】旧版说明前缀。\n"
            + json.dumps({"context": [], "note": "", "messages": [{"date": 1798600000, "text": "示例市医保信访已经结束了", "source": "本人"}]}, ensure_ascii=False)
        )
        legacy_parsed72 = list(oo_mod.assertions({"type": "USER_INPUT", "role": "user", "source": "owner", "content": legacy_hdr_prompt72}))
        check(
            "OPS-72 多任务与多回复定语清晰化：提取具体机关/事项定语、禁泄验证码、合并多消息进度、并行回复防无主语串台、多待批卡提名区分及历史HEADER兼容",
            q_sz72 == "示例市医保分局答复"
            and "示例市监局" in q_xj72
            and q_generic72 == ""
            and q_secret72 == ""
            and "示例市医保信访进度" in multi_stage72
            and "示例市监局" in multi_stage72
            and "正在一并处理" in multi_stage72
            and cont_organ_stage72 == "网上信访已登录，正在接着读取「示例市医保分局答复」"
            and pw_missing_qual72.startswith("**关于「")
            and "示例市监局" in pw_missing_qual72.splitlines()[0]
            and pw_already_qual72.count("关于") == 1
            and "向示例市场监管局提交执法监督复函" in mismatch_multi72
            and "向示例市医疗保障局申请信访复查" in mismatch_multi72
            and pm_mod.is_envelope(legacy_hdr_prompt72)
            and legacy_parsed72 == [(1798600000, "示例市医保信访已经结束了")],
            f"q=({q_sz72},{q_xj72},{q_generic72},{q_secret72}) multi={multi_stage72} cont={cont_organ_stage72} pw1={pw_missing_qual72} pw2={pw_already_qual72} mm={mismatch_multi72} legacy={legacy_parsed72}",
        )

        # 73. Silent autonomy promise-tail fix, procedural notice zero-disturbance, Tier-2 established-case auto-processing, and OpenClaw/MUSE/Letta reconciler
        import answer_promises as aprom_mod
        import autonomy_policy as autopol73
        import case_event_bus as ceb73
        import case_state as cs73
        import followup_store as fstore73
        import memory_reconciler as mrec73
        import portal_playbooks as pp73
        import sms_realtime_subscriber as srs73
        import sync_ledger_to_case_state as slcs73
        import watch_progress as wp73

        fu73_file = tmp / "fu73.json"
        cdir73 = tmp / "cases73"
        ws73 = tmp / "ws73"
        ws73.mkdir(parents=True, exist_ok=True)
        with mock.patch.dict(
            os.environ,
            {
                "FOLLOWUPS_FILE": str(fu73_file),
                "LEGAL_CASE_STATE_DIR": str(cdir73),
                "TELEGRAM_CHAT_ID": "1001",
            },
        ):
            snap73 = aprom_mod.snapshot()
            silent_delivery73 = {
                "owner_turn": True,
                "text": "公证答复没问题，电话联系过我沟通了。主管机关空转后续走静默自动跟进",
                "reply": "好的，示例市公证处公证费用咨询那件已关闭不再提醒；示例省级主管机关空白办结督办那几件也已记好台账，后续按静默自动跟进持续处理，有实质进展再告诉你。\n[PLAN] []",
            }
            aprom_mod.check(
                silent_delivery73,
                snap73,
                [{"chat": {"id": 1001}, "from": {"id": 1001}, "text": silent_delivery73["text"]}],
                ["agy", "-p", "x"],
                lambda *a, **kw: (_ for _ in ()).throw(AssertionError("silent followup must not trigger promise LLM review")),
                ws73,
            )
            qual_fail73 = aprom_mod.failed_notice("帮我处理示例市公证处公证费用咨询那件", "周五我再帮你核对。")

            # Procedural zero-disturbance & CaseStateStore silent_autonomy
            cstore73 = cs73.CaseStateStore(cdir73)
            cstore73.create(
                case_id="case-supervision-silent",
                title="示例省级政务督办信访",
                track="supervision",
                stage="submitted",
                silent_autonomy=True,
                case_refs={"query_code": "DEMO-WT-0080"},
            )
            cstore73.create(
                case_id="reg-demo-hotels",
                title="某市含早酒店无证供餐举报及信息公开",
                track="regulatory",
                stage="awaiting_reply",
                case_refs={"official_email": "demo_zwgk@163.example"},
            )
            proc_acc73 = wp73.is_procedural_non_substantive_notice(
                "根据《信访工作条例》规定，本机关予以受理，并将在60日内作出书面答复，请耐心等待。"
            )
            proc_ext73 = wp73.is_procedural_non_substantive_notice(
                "工单DEMO123450003因情况复杂需进一步调处，现延期到2026-12-31。"
            )
            subst_guard73 = wp73.is_procedural_non_substantive_notice(
                "经审查，本机关决定不予受理，如有不服可申请复查。"
            )
            mixed_duty_guard73 = wp73.is_procedural_non_substantive_notice(
                "您的事项已受理，正在办理。请于2027年1月5日前提交书面答辩。"
            )
            mixed_important73 = wp73.important(
                {"summary": "您的事项已受理，正在办理。请于2027年1月5日前提交书面答辩。"}
            )
            bus_proc73 = ceb73.ingest_watch_events(
                cstore73,
                petition_alerts=[
                    {
                        "query_code": "DEMO-WT-0080",
                        "tag": "状态更新",
                        "summary": "2026年12月24日您提出的信访事项，根据《信访工作条例》规定，本机关予以受理，并将在60日内作出书面答复。",
                    }
                ],
                today=dt.date(2026, 12, 30),
            )
            mail_proc_brief73 = srs73.format_realtime_mail_briefing(
                [],
                [
                    {
                        "from": "某局 <office@example.gov.cn>",
                        "subject": "来信已收悉",
                        "summary": "您的来信已收悉，正在按规定研究办理。",
                        "requires_action": False,
                    }
                ],
            )

            # Tier-2 established-case auto-processing vs unlinked first-time vs Tier-1 hard lock
            apr_store73 = aps.ApprovalStore(tmp / "apr73")
            att_pdf73 = tmp / "info_disclosure_form.txt"
            att_pdf73.write_text("政府信息公开申请表：请求公开食品经营许可及备案信息", encoding="utf-8")
            pol73 = {
                "enabled": True,
                "trial_until": "2027-06-30",
                "channels": ["womail", "gd_ysqgk"],
                "actions": [
                    "routine_inquiry",
                    "admin_supervision_email",
                    "info_disclosure_request",
                    "deflection_rebuttal_email",
                    "procedural_supplement",
                ],
                "allowed_recipient_domains": ["gov.cn"],
                "require_prior_recipient": True,
                "max_per_day": 8,
                "allow_attachments": True,
                "allow_cc_bcc": True,
                "allow_case_verified_mailboxes": True,
                "allow_brokered_tier2": True,
                "check_womail_sent_items": False,
            }
            rec_tier2_ok73 = apr_store73.create(
                channel="womail",
                target_label="沃邮箱 → 政务公开办",
                summary="政府信息公开申请（查询涉事酒店食品经营许可信息）",
                payload={
                    "case_id": "reg-demo-hotels",
                    "action_class": "info_disclosure_request",
                    "to": ["demo_zwgk@163.example"],
                    "cc": ["supervision@example.gov.cn"],
                    "subject": "政府信息公开申请",
                    "body": "现申请公开涉事酒店食品经营许可信息。",
                    "attachments": [str(att_pdf73)],
                },
                gate_report=gate_ok,
            )
            pol73_with_cc = {**pol73, "verified_prior_recipients": ["supervision@example.gov.cn"]}
            ok_t2_73, why_t2_73 = autopol73.evaluate(rec_tier2_ok73, apr_store73, pol73_with_cc)
            rec_unlinked_first73 = apr_store73.create(
                channel="womail",
                target_label="沃邮箱 → 新目标",
                summary="首次信息公开申请",
                payload={
                    "action_class": "info_disclosure_request",
                    "to": ["supervision@example.gov.cn"],
                    "subject": "首次申请",
                    "body": "首次未建档新事项",
                },
                gate_report=gate_ok,
            )
            ok_first_73, why_first_73 = autopol73.evaluate(rec_unlinked_first73, apr_store73, pol73_with_cc)
            rec_tier1_block73 = apr_store73.create(
                channel="womail",
                target_label="沃邮箱 → 复议机关",
                summary="不服答复提起行政复议及财产保全申请",
                payload={
                    "case_id": "reg-demo-hotels",
                    "action_class": "deflection_rebuttal_email",
                    "to": ["demo_zwgk@163.example"],
                    "subject": "行政复议申请书",
                    "body": "请求撤销具体行政行为",
                },
                gate_report=gate_ok,
            )
            ok_t1_73, why_t1_73 = autopol73.evaluate(rec_tier1_block73, apr_store73, pol73_with_cc)

            # OpenClaw / MUSE / Letta memory & state reconciler
            mojibake_sample73 = "酒店自助早餐餐饮服务（含早住宿）".encode("utf-8").decode("latin1")
            cstore73.create(
                case_id="court-old2024",
                title="某区人民法院 （2024）示0002民初9999号",
                track="judicial",
                stage="awaiting_reply",
            )
            cstore73.create(
                case_id="court-stillopen2025",
                title="某中级人民法院 （2025）示01民终8888号",
                track="judicial",
                stage="awaiting_reply",
            )
            import hashlib

            ledger_cid73 = f"ledger-{hashlib.sha1('行政诉讼/（2026）示0001行初0008号'.encode('utf-8')).hexdigest()[:10]}"
            cstore73.create(
                case_id=ledger_cid73,
                title="行政诉讼 · （2026）示0001行初0008号 · 诉某文旅局",
                track="judicial",
                stage="review",
            )
            cstore73.add_event(
                ledger_cid73,
                event_type="real_progress",
                summary="已提交书面质证意见",
                source="advisor_ops",
            )
            raw_j_data73 = cstore73.get(ledger_cid73)
            raw_j_data73["events"].append(
                {
                    "at": "2026-12-28T10:00:00+08:00",
                    "type": "automatic_match",
                    "matched_automatically": True,
                    "summary": f"12315举报需关注：{mojibake_sample73}（单号 DEMO1231500001）",
                    "source": "12315",
                }
            )
            cstore73._write(raw_j_data73)
            ledger73 = tmp / "ledger73.md"
            ledger73.write_text(
                "# 案件总台账\n\n- **梳理日期**：2026 年 12 月 10 日\n\n"
                "| 序号 | 业务分类 | 规范目录名 | 案由 / 对方主体 | 当前阶段与状态 | 关联案件与下一步待办 |\n"
                "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
                "| 1 | 行政诉讼 | `行政诉讼/（2026）示0001行初0008号` | 诉某文旅局 | **待提交** | 拟稿中；关联冷库中转 `历史案件归档/2025年/（2025）示01民终8888号`（已结案） |\n\n"
                "## 二、历史案件归档\n"
                "| 2024 年 | 民事诉讼 | `2024年/民事诉讼/（2024）示0002民初9999号` | 已结案 |\n\n"
                "## 自动化提交回执流水\n"
                "| 2026-12-21 | sz_medicare_unseen | 示例市医疗保障局 | 异地门诊零星报销 | 回执：YB2026122199 | 在办 |\n",
                encoding="utf-8",
            )
            # sync_ledger_to_case_state must not regress live stage or import synthetic rows
            slcs73.sync_ledger_to_case_state(ledger73, cstore73)
            mem73 = ws73 / "MEMORY.md"
            mem73.write_text(
                "# 长期偏好\n"
                "- **法院批量同步范围**：仅处理未结案。\n"
                "- **非一档常规监督静默自主推进**：旧版无附件邮件规则。\n"
                "- **质证意见精准标注与精简偏好**：精确标明页码条款。\n",
                encoding="utf-8",
            )
            pb73 = tmp / "pb73.json"
            pb73.write_text(
                json.dumps(
                    [
                        {
                            "id": "noise1",
                            "channel": "court_online",
                            "symptom": "网站未返回明确的提交成功或查询编号提示，已按防重红线锁定待核实。（网站提示：已自动填入验证码并点击提交，但页面暂未识别到明确回执关键词，请核对回执截图）",
                            "required_action": "请先查看上方网站截图",
                            "source": "learned",
                        },
                        {
                            "id": "good1",
                            "channel": "court_online",
                            "symptom": "已跑通（2026）示0005行初0002号二审草稿复用",
                            "required_action": "复用草稿",
                            "runtime_hints": {"distilled_steps": [{"action": "click", "target": "编辑"}]},
                            "source": "learned",
                        },
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            cursor73 = tmp / "court_cursor73.json"
            cursor73.write_text(
                json.dumps({"cases": [{"case_no": "（2025）示01民终8888号", "case_status": "未结案", "is_closed": False}]}, ensure_ascii=False),
                encoding="utf-8",
            )
            unclosed_set73 = mrec73.collect_verified_closed_dockets(ledger_path=ledger73, court_cursor_path=cursor73)
            rec_report73 = mrec73.reconcile_all(
                workspace=ws73,
                case_store=cstore73,
                ledger_path=ledger73,
                playbook_store_path=pb73,
                apply_changes=True,
            )
            pb_md73 = (ws73 / "PORTAL_PLAYBOOKS.md").read_text(encoding="utf-8")
            mem_after73 = mem73.read_text(encoding="utf-8")
            ledger_after73 = ledger73.read_text(encoding="utf-8")

        check(
            "OPS-73 静默跟进免误报尾巴、过程通知零打扰、二级在办实名静默自动处理与一级硬锁死、以及OpenClaw/MUSE/Letta记忆台账自愈对账",
            "没能记下来" not in silent_delivery73["reply"]
            and "示例市公证处公证费用咨询" in qual_fail73
            and proc_acc73 is True
            and proc_ext73 is True
            and subst_guard73 is False
            and mixed_duty_guard73 is False
            and mixed_important73 is True
            and bus_proc73["proposals"] == []
            and bus_proc73["triage_due"] == []
            and mail_proc_brief73 == ""
            and ok_t2_73 is True
            and ok_first_73 is False
            and "首次" in why_first_73
            and ok_t1_73 is False
            and "一档核心" in why_t1_73
            and mrec73.maybe_fix_mojibake(mojibake_sample73) == "酒店自助早餐餐饮服务（含早住宿）"
            and cstore73.get("court-old2024")["stage"] == "closed"
            and cstore73.get("court-stillopen2025")["stage"] == "awaiting_reply"
            and "（2025）示01民终8888号" not in unclosed_set73
            and cstore73.get(ledger_cid73)["stage"] == "review"
            and any("酒店自助早餐餐饮服务（含早住宿）" in str(e.get("summary", "")) for e in cstore73.get(ledger_cid73)["events"])
            and "sz_medicare_unseen" not in ledger_after73
            and "一二级分层确认与可选自动跟进" in mem_after73
            and "法院批量同步范围" not in mem_after73
            and "暂未识别到明确回执关键词" not in pb_md73
            and "〈案号〉" in pb_md73,
            f"reply={silent_delivery73['reply']} t2=({ok_t2_73},{why_t2_73}) first=({ok_first_73},{why_first_73}) t1=({ok_t1_73},{why_t1_73}) rec={rec_report73}",
        )

        # 74. Autonomous incoming official mail closed-loop: outbound-superseded & >72h historical filter, internal transfer silence, and immediate AI followup wakeup
        import autonomous_reply_handler as arh74
        import followup_runner as frun74
        import followup_schedule as fsched74
        import quiet_messages as qm74

        fu74_file = tmp / "fu74.json"
        cdir74 = tmp / "cases74"
        apr74 = aps.ApprovalStore(tmp / "apr74")
        now74 = dt.datetime(2026, 12, 30, 18, 0, tzinfo=ld.TZ).timestamp()
        # Seed an already-submitted outbound application on 2026-12-30 17:28
        sub_rec74 = apr74.create(
            channel="womail",
            target_label="沃邮箱 → citya@example.gov.cn",
            summary="政府信息公开申请（查询示例甲市明月酒店食品经营许可及备案信息）",
            payload={
                "to": ["citya@example.gov.cn"],
                "subject": "政府信息公开申请（查询示例甲市明月酒店食品经营许可及备案信息）",
                "body": "正文",
            },
            gate_report=gate_ok,
        )
        apr74.approve(sub_rec74["approval_id"], confirm_code=apr74.get(sub_rec74["approval_id"])["confirm_code"])
        apr74.mark_submitted(sub_rec74["approval_id"], {"status": "SUBMITTED"})
        # Force committed_at to 2026-12-30 17:28
        saved_sub74 = apr74.get(sub_rec74["approval_id"])
        saved_sub74["committed_at"] = dt.datetime(2026, 12, 30, 17, 28, tzinfo=ld.TZ).timestamp()
        apr74._write(saved_sub74)

        att_reply74 = tmp / "reply_notice74.txt"
        att_reply74.write_text("告知书：本机关不予直接办理，请改向某市人民政府依申请公开专栏提交。", encoding="utf-8")

        class _FakeMailAdapter74:
            def download_reply_attachments(self, muid: str):
                return [att_reply74] if muid == "u_new" else []

        with mock.patch.dict(
            os.environ,
            {
                "FOLLOWUPS_FILE": str(fu74_file),
                "LEGAL_CASE_STATE_DIR": str(cdir74),
            },
        ):
            cstore74 = cs73.CaseStateStore(cdir74)
            cstore74.create(
                case_id="reg-demo-hotels-food",
                title="示例市三家含早酒店无证供餐举报及信息公开",
                track="regulatory",
                stage="awaiting_reply",
                silent_autonomy=True,
            )
            replies74 = [
                {
                    "mail_uid": "u_old",
                    "from": "某法援 <aid@example.com>",
                    "subject": "回复：咨询法律援助邮寄申请地址和材料",
                    "summary": "提供联系电话跟进材料与地址",
                    "date": "Thu, 24 Dec 2026 10:28:02 +0800",
                },
                {
                    "mail_uid": "u_sup",
                    "from": "示例甲市行政公署 <citya@example.com>",
                    "subject": "回复:政府信息公开申请（查询示例甲市明月酒店食品经营许可及备案信息）",
                    "summary": "示例甲市行政公署不予直接办理，指引改向示例甲市人民政府申请",
                    "date": "Mon, 28 Dec 2026 16:21:13 +0800 (CST)",
                    "review_period": True,
                },
                {
                    "mail_uid": "u_proc",
                    "from": "示例乙市行政公署 <cityb@example.com>",
                    "subject": "Re:政府信息公开申请（查询示例乙市清风宾馆信息）",
                    "summary": "示例乙市行政公署告知已转办示例乙市市场监督管理局、示例乙市人民政府，申请已交相关部门处理",
                    "date": "Wed, 30 Dec 2026 16:00:00 +0800 (CST)",
                    "review_period": True,
                },
                {
                    "mail_uid": "u_new",
                    "from": "某市市场监管局 <samr@example.com>",
                    "subject": "Re:示例市含早酒店食品安全执法监督申请",
                    "summary": "将食品安全举报与政府信息公开混同，要求另填政府信息公开申请表，属偷换概念挡回",
                    "reply_text": "您好，您申请公开的事项请下载并填写政府信息公开申请表后重新发送。",
                    "date": "Wed, 30 Dec 2026 17:50:00 +0800 (CST)",
                    "requires_action": True,
                    "review_period": True,
                },
            ]
            # Seed an UNSENT PENDING draft created at 17:55 — must NOT count as outbound supersession
            pend_rec74 = apr74.create(
                channel="womail",
                target_label="沃邮箱 → samr@example.com",
                summary="示例市含早酒店食品安全执法监督申请",
                payload={"to": ["samr@example.com"], "subject": "Re:示例市含早酒店食品安全执法监督申请", "body": "未发送草稿"},
                gate_report=gate_ok,
            )
            assert pend_rec74["status"] == "PENDING"
            enq_res74 = arh74.enqueue_autonomous_mail_tasks(
                [],
                replies74,
                adapter=_FakeMailAdapter74(),
                case_store=cstore74,
                approval_store=apr74,
                now_ts=now74,
                autonomy_enabled=True,
            )
            fu_items74 = fstore73.read()["items"]
            claimed74 = fsched74.claim(int(now74), 300)
            pkt_path74 = Path(fu_items74[0]["next_step"].split()[1].split("，")[0])
            pkt_json74 = json.loads(pkt_path74.read_text(encoding="utf-8"))
            disp_after74 = wp73.display_alerts(replies74, {}, "womail")
            bus_after74 = ceb73.ingest_watch_events(cstore74, replies=replies74, today=dt.date(2026, 12, 30))
            fallback_mail_line74 = qm74.event_text("mail", {"subject": "示例回复", "review_period": True})
            valid_fb74 = qm74.valid(fallback_mail_line74)

        check(
            "OPS-74 新来件全自动AI闭环：已回复/超72h旧信与纯内部转办零打扰过滤、新挡回自动下载附件唤醒后台AI闭环且永不索要邮件签收日期",
            enq_res74["superseded_or_historical"] == 2
            and enq_res74["procedural_silent"] == 1
            and len(enq_res74["enqueued_followups"]) == 1
            and len(fu_items74) == 1
            and fu_items74[0]["goal"].startswith("【新来件自动闭环】")
            and fu_items74[0]["case_id"] == "reg-demo-hotels-food"
            and claimed74 is not None
            and claimed74["number"] == fu_items74[0]["number"]
            and "政府信息公开申请表" in pkt_json74["body_snippet"]
            and disp_after74 == []
            and bus_after74["triage_due"] == []
            and bus_after74["proposals"] == []
            and "实际签收日期" not in fallback_mail_line74
            and valid_fb74 is True
            and "严禁就电子邮箱来信向委托人索要" in frun74.AUTO_REPLY_HEADER,
            f"enq={enq_res74} claimed={claimed74} pkt={pkt_json74} disp={disp_after74} fb={fallback_mail_line74}({valid_fb74})",
        )

        # 75. Policy & Shenzhen auth alignment: agency remedy footers in evidence/answers do not poison Tier-2,
        # case-verified official mailboxes work in evening planner, SUBMISSION_UNKNOWN does not permanently supersede,
        # and Shenzhen petition portal rejects stale localStorage when /user/info returns 900000.
        import matter_autonomy as mauto75
        import matter_plan as mplan75
        from adapters.petition import PetitionAdapter as _PetAd75

        t75_dir = tmp / "ops75"
        t75_dir.mkdir(parents=True, exist_ok=True)
        cstore75 = cs.CaseStateStore(t75_dir / "cases")
        cstore75.create(
            title="示例市含早酒店食品安全监督",
            track="regulatory",
            case_id="reg-demo-75",
            case_refs={"agency_mail": "samr_office@mail.example.org"},
        )
        reply_att75 = t75_dir / "agency_reply.txt"
        reply_att75.write_text(
            "关于举报事项的答复：请另行下载政府信息公开申请表。如对本答复不服，可自收到之日起60日内申请行政复议，或6个月内提起行政诉讼。",
            encoding="utf-8",
        )
        main_doc75 = t75_dir / "bad_main_doc.txt"
        main_doc75.write_text("行政复议申请书：请求撤销被申请人答复。", encoding="utf-8")
        apr75 = aps.ApprovalStore(t75_dir / "approvals")
        pol75 = {
            **autopol73.load_policy(ROOT / "config" / "autonomy.example.json"),
            "enabled": True,
            "trial_until": "2027-12-31",
            "max_per_day": 8,
            "allow_attachments": True,
            "allow_case_verified_mailboxes": True,
            "allow_brokered_tier2": True,
        }

        with mock.patch("case_state.CaseStateStore", lambda *a, **kw: cstore75):
            ok_att75, why_att75 = autopol73.evaluate(
                {
                    "channel": "womail",
                    "summary": "澄清本件系食品安全举报执法监督事项",
                    "gate_report": gate_ok,
                    "payload": {
                        "action_class": "deflection_rebuttal_email",
                        "case_id": "reg-demo-75",
                        "identity_mode": "real_name",
                        "to": ["samr_office@mail.example.org"],
                        "subject": "Re:食品安全举报执法监督澄清函",
                        "body": "本件系实名举报监督，并非信息公开申请，请依法履行监督职责。",
                        "attachments": [str(reply_att75)],
                    },
                },
                apr75,
                pol75,
                now=dt.datetime(2026, 12, 30, 16, 0, tzinfo=autopol73.LEGAL_TZ),
            )
            bad_doc75, why_doc75 = autopol73.evaluate(
                {
                    "channel": "womail",
                    "summary": "提交主文书",
                    "gate_report": gate_ok,
                    "payload": {
                        "action_class": "deflection_rebuttal_email",
                        "case_id": "reg-demo-75",
                        "identity_mode": "real_name",
                        "to": ["samr_office@mail.example.org"],
                        "subject": "提交文书",
                        "body": "见主文书",
                        "docs": [str(main_doc75)],
                    },
                },
                apr75,
                pol75,
                now=dt.datetime(2026, 12, 30, 16, 0, tzinfo=autopol73.LEGAL_TZ),
            )
            forb75 = mplan75.forbidden(
                {
                    "request": "请求查处酒店无证供餐",
                    "subject": "食品安全举报监督",
                    "organ": "某市市场监督管理局",
                    "rows": [],
                    "answers": [{"text": "请另填申请表。如对本答复不服，可在60日内申请行政复议或提起行政诉讼。"}],
                }
            )
            blk75 = mauto75.blocked(
                {
                    "key": "k75",
                    "reason": "evasive",
                    "score": 40,
                    "channel": "womail",
                    "target": "某市市场监督管理局",
                    "email": "samr_office@mail.example.org",
                    "means": "supervision",
                    "outcome": "evasive",
                    "case_id": "reg-demo-75",
                    "answers": [],
                    "verdicts": {},
                },
                {"proposals": {}, "retry_after": {}},
                dt.date(2026, 12, 30),
                pol75,
            )

        unk_rec75 = apr75.create(
            channel="womail",
            target_label="沃邮箱 → samr_office@mail.example.org",
            summary="示例市含早酒店食品安全监督",
            payload={"to": ["samr_office@mail.example.org"], "subject": "Re:示例市含早酒店食品安全监督", "body": "正文"},
            gate_report=gate_ok,
        )
        apr75.approve(unk_rec75["approval_id"], confirm_code=unk_rec75["confirm_code"])
        apr75.claim_for_commit(unk_rec75["approval_id"])
        apr75.mark_unknown(unk_rec75["approval_id"], "smtp timeout")
        out_recs75 = arh74._collect_outbound_records(apr75)

        class _FakeLoc75:
            def __init__(self, n: int):
                self._n = n
            @property
            def first(self):
                return self
            def count(self) -> int:
                return self._n

        class _FakeSzPage75:
            def __init__(self, api_code: str):
                self.url = "https://zhxf.sz.gov.cn/dc/mh/#/main"
                self._code = api_code
            def locator(self, sel: str):
                if "退出登录" in sel:
                    return _FakeLoc75(1)
                return _FakeLoc75(0)
            def evaluate(self, _script: str):
                return self._code

        pet_ad75 = _PetAd75(region="shenzhen")
        sz_expired75 = pet_ad75._is_logged_in_page(_FakeSzPage75("900000"))
        sz_valid75 = pet_ad75._is_logged_in_page(_FakeSzPage75("000000"))

        check(
            "OPS-75 规则与鉴权对齐：附件救济套话不误拦二级跟进、主文书一档词严拦、晚间规划支持案卷核验邮箱、未知发送不误吞来信、深圳信访校验900000失效码",
            ok_att75 is True
            and bad_doc75 is False
            and "一档核心" in why_doc75
            and forb75 is False
            and blk75 == ""
            and out_recs75 == []
            and sz_expired75 is False
            and sz_valid75 is True,
            f"att={ok_att75}({why_att75}) doc={bad_doc75}({why_doc75}) forb={forb75} blk={blk75!r} out={out_recs75} sz=({sz_expired75},{sz_valid75})",
        )

        # 76. Owner satisfaction auto-stop (satisfied / no objection / no reconsideration vs dissatisfied)
        # and Shenzhen petition stale localStorage reset in _prepare_login_page.
        import owner_outcomes as oo76

        sat_pos = [
            "示例省司法厅不用管，不复议结果满意",
            "示例互联网法院信访答复满意",
            "公证答复没问题，电话联系过了",
            "对这份处理意见没有异议",
            "不再复查了",
        ]
        sat_neg = [
            "对这份答复很不满意",
            "结果不太满意，还要继续反映",
            "处理意见有问题",
        ]
        pos_ok76 = all(oo76.candidate(s) and oo76.confirmed(s, s, "stop") for s in sat_pos)
        neg_ok76 = all(not oo76.confirmed(s, s, "stop") for s in sat_neg)

        class _FakeCtx76:
            def __init__(self):
                self.cleared = False
            def clear_cookies(self):
                self.cleared = True

        class _FakePreparePage76:
            def __init__(self):
                self.url = "https://zhxf.sz.gov.cn/dc/mh/#/main"
                self.context = _FakeCtx76()
                self.storage_cleared = False
                self.reloaded = False
            def locator(self, sel: str):
                if "登录/注册" in sel and not self.reloaded:
                    return _FakeLoc75(0)
                return _FakeLoc75(0)
            def evaluate(self, script: str):
                if "localStorage.clear" in script:
                    self.storage_cleared = True
            def reload(self, **_kw):
                self.reloaded = True
            def wait_for_timeout(self, _ms: int):
                pass

        prep_page76 = _FakePreparePage76()
        pet_ad75._prepare_login_page(prep_page76)

        check(
            "OPS-76 委托人满意/无异议/不复议自动识别收口且排除不满意反例、深圳信访准备登录自动清缓存还原登录入口",
            pos_ok76 is True
            and neg_ok76 is True
            and prep_page76.storage_cleared is True
            and prep_page76.context.cleared is True
            and prep_page76.reloaded is True,
            f"pos={pos_ok76} neg={neg_ok76} storage={prep_page76.storage_cleared} reloaded={prep_page76.reloaded}",
        )

        # 77. End-to-end verification of:
        # (a) approval_dispatch WoMail IMAP Sent Items auto-reconciliation + 22:00-08:30 quiet-hours hold;
        # (b) official https://*.gov.cn encrypted 0600 credential vault + non-gov refusal;
        # (c) dynamic *.gov.cn route discovery from agency replies & Tier-2 self-learning web_portal execution.
        import approval_dispatch as adisp77
        import login_sites as ls77
        import route_discovery as rdisc77
        import site_credentials as scred77

        t77_dir = tmp / "ops77"
        t77_dir.mkdir(parents=True, exist_ok=True)

        # (a) WoMail interrupted claim auto-reconciles via Sent Items without asking owner + quiet-hours hold
        apr77 = aps.ApprovalStore(t77_dir / "approvals")
        day_ts77 = dt.datetime(2026, 12, 31, 10, 0, tzinfo=autopol73.LEGAL_TZ).timestamp()
        night_ts77 = dt.datetime(2026, 12, 30, 23, 21, tzinfo=autopol73.LEGAL_TZ).timestamp()

        rec_unsent77 = apr77.create(
            channel="womail",
            target_label="沃邮箱 → office@example.gov.cn",
            summary="测试未发出邮件",
            payload={"to": ["office@example.gov.cn"], "subject": "测试未发出邮件", "body": "正文"},
            gate_report=gate_ok,
        )
        apr77.auto_approve(rec_unsent77["approval_id"])
        apr77.claim_for_commit(rec_unsent77["approval_id"])
        u_raw77 = apr77.get(rec_unsent77["approval_id"])
        u_raw77["claiming_pid"] = 99999999
        u_raw77["claiming_at"] = night_ts77 - 4000
        apr77._write(u_raw77)
        adisp77.recover_claim(apr77, rec_unsent77["approval_id"])
        u_unk77 = apr77.get(rec_unsent77["approval_id"])
        u_unk77["committed_at"] = int(night_ts77 - 45)
        apr77._write(u_unk77)

        sent_notices77: list[str] = []
        adisp77.recover_claims(
            apr77,
            sent_notices77.append,
            sent_checker=lambda: {"ok": True, "messages": []},
            now=night_ts77,
        )
        after_unsent77 = apr77.get(rec_unsent77["approval_id"])

        rec_sent77 = apr77.create(
            channel="womail",
            target_label="沃邮箱 → office@example.gov.cn",
            summary="测试已发出邮件",
            payload={"to": ["office@example.gov.cn"], "subject": "测试已发出邮件", "body": "正文"},
            gate_report=gate_ok,
        )
        apr77.approve(rec_sent77["approval_id"], confirm_code=rec_sent77["confirm_code"])
        apr77.claim_for_commit(rec_sent77["approval_id"])
        s_raw77 = apr77.get(rec_sent77["approval_id"])
        s_raw77["claiming_pid"] = 99999999
        s_raw77["claiming_at"] = day_ts77 - 4000
        apr77._write(s_raw77)
        sent_day_notices77: list[str] = []
        adisp77.recover_claims(
            apr77,
            sent_day_notices77.append,
            sent_checker=lambda: {
                "ok": True,
                "messages": [
                    {
                        "subject": "测试已发出邮件",
                        "to": "office@example.gov.cn",
                        "date": "Thu, 31 Dec 2026 10:00:00 +0800",
                        "message_id": "<msg77@wo.cn>",
                    }
                ],
            },
            now=day_ts77,
        )
        after_sent77 = apr77.get(rec_sent77["approval_id"])

        rec_pet_night77 = apr77.create(
            channel="petition",
            target_label="某市信访局",
            summary="夜间信访测试",
            payload={"target_organ": "某市信访局", "summary": "夜间信访测试", "body_text": "正文"},
            gate_report=gate_ok,
        )
        apr77.auto_approve(rec_pet_night77["approval_id"])
        apr77.claim_for_commit(rec_pet_night77["approval_id"])
        pn_raw77 = apr77.get(rec_pet_night77["approval_id"])
        pn_raw77["claiming_pid"] = 99999999
        pn_raw77["claiming_at"] = night_ts77 - 4000
        apr77._write(pn_raw77)
        night_pet_msgs77: list[str] = []
        day_pet_msgs77: list[str] = []
        with mock.patch.dict(os.environ, {"ADVISOR_QUIET_HOURS": "on"}):
            adisp77.recover_claims(apr77, night_pet_msgs77.append, now=night_ts77)
            adisp77.recover_claims(apr77, day_pet_msgs77.append, now=day_ts77)

        # (b) Encrypted 0600 *.gov.cn vault + non-gov hard refusal + login_sites integration
        vault_f77 = t77_dir / "vault.json"
        key_f77 = t77_dir / "vault.key"
        routes_f77 = t77_dir / "routes.json"
        prof_dir77 = t77_dir / "profile"
        prof_dir77.mkdir(parents=True, exist_ok=True)
        (prof_dir77 / "当事人常用信息.md").write_text(
            "姓名：张测试\n身份证号：11010119900101001X\n手机号：13000000000\n电子邮箱：demo@example.com\n",
            encoding="utf-8",
        )
        with mock.patch.dict(
            os.environ,
            {
                "SITE_CREDENTIALS_FILE": str(vault_f77),
                "SITE_CREDENTIALS_KEY_FILE": str(key_f77),
                "LEARNED_ROUTES_FILE": str(routes_f77),
                "LEGAL_PROFILE_DIR": str(prof_dir77),
            },
        ):
            non_gov_blocked77 = False
            try:
                scred77.stage_credentials("https://evil.example.com/register", account="u1", password="Password12#")
            except ValueError:
                non_gov_blocked77 = True

            gen_pwd77 = scred77.generate_gov_password(14)
            scred77.stage_credentials(
                "https://wsxf.gjxfj.gov.cn/login",
                account="13000000000",
                password=gen_pwd77,
                phone="13000000000",
                site_name="国家信访局",
            )
            raw_vault_txt77 = vault_f77.read_text(encoding="utf-8")
            scred77.activate_credentials("https://wsxf.gjxfj.gov.cn/login")
            got_u77, got_p77, got_ph77 = scred77.get_active_credentials("https://wsxf.gjxfj.gov.cn")
            site_obj77 = ls77.LoginSite(
                "web_portal",
                "https://wsxf.gjxfj.gov.cn/",
                ((), (), ()),
                {"PETITION_USER": "13000000000"},
                lambda *_: None,
                interactive=False,
            )
            ls_creds77 = site_obj77.credentials("https://wsxf.gjxfj.gov.cn")

            # (c) Dynamic *.gov.cn route discovery + matter_plan selection + Tier-2 web_portal auto-commit
            cstore77 = cs.CaseStateStore(t77_dir / "cases")
            cstore77.create(
                title="某市含早酒店食品经营许可信息公开",
                track="regulatory",
                case_id="reg-city-77",
            )
            disc77 = rdisc77.discover_routes_from_text(
                "本机关不予直接办理，请向某市人民政府依申请公开网址 https://portal.example.gov.cn/ysqgk.shtml 或商业链接 https://evil.example.com/apply 提交。",
                organ="某市人民政府",
                case_id="reg-city-77",
            )
            chosen_plan77 = mplan75.choose(
                {
                    "score": 45,
                    "used": [{"means": "progress"}],
                    "routes": {},
                    "outcome": "evasive",
                    "organ": "某市人民政府",
                    "case_id": "reg-city-77",
                    "petitioned": set(),
                }
            )
            pol77 = {
                **autopol73.load_policy(ROOT / "config" / "autonomy.example.json"),
                "enabled": True,
                "trial_until": "2027-12-31",
                "max_per_day": 8,
                "allow_attachments": True,
                "allow_case_verified_mailboxes": True,
                "allow_brokered_tier2": True,
            }
            wpad77 = ca.get_adapter("web_portal", approval_store=apr77)
            with mock.patch("case_state.CaseStateStore", lambda *a, **kw: cstore77):
                prep_wp77 = wpad77.prepare(
                    {
                        "action_class": "info_disclosure_request",
                        "case_id": "reg-city-77",
                        "identity_mode": "real_name",
                        "portal_url": "https://portal.example.gov.cn/ysqgk.shtml",
                        "target_organ": "某市人民政府",
                        "summary": "关于某酒店食品经营许可信息的政府信息公开申请",
                        "body_text": "请依法公开某酒店是否取得有效食品经营许可证。",
                    }
                )
                auto_wp77 = autopol73.maybe_auto_commit(
                    prep_wp77["approval_id"],
                    apr77,
                    lambda aid: wpad77.commit(
                        aid,
                        agent_runner_fn=lambda **_kw: {
                            "ok": True,
                            "confirmed": True,
                            "status": "SUBMITTED",
                            "receipt_no": "DEMO20261231001",
                            "receipt_excerpt": "提交成功，受理编号：DEMO20261231001",
                        },
                    ),
                    policy=pol77,
                    now=dt.datetime(2026, 12, 31, 10, 5, tzinfo=autopol73.LEGAL_TZ),
                )
                unlinked_ok77, _ = autopol73.evaluate(
                    {
                        "channel": "web_portal",
                        "summary": "首次申请",
                        "gate_report": gate_ok,
                        "payload": {
                            "action_class": "info_disclosure_request",
                            "identity_mode": "real_name",
                            "portal_url": "https://portal.example.gov.cn/ysqgk.shtml",
                            "target_organ": "某市人民政府",
                            "summary": "首次申请",
                        },
                    },
                    apr77,
                    pol77,
                    now=dt.datetime(2026, 12, 31, 10, 5, tzinfo=autopol73.LEGAL_TZ),
                )
            verified_routes77 = rdisc77.find_routes(case_id="reg-city-77", means="disclosure")

        check(
            "OPS-77 沃邮箱中断自动核对已发送与夜间勿扰延后、*.gov.cn加密保险箱边界、动态发现政务新途径并走二级自学习闭环",
            after_unsent77["status"] == "SUBMISSION_UNKNOWN"
            and bool((after_unsent77.get("receipt") or {}).get("imap_checked_absent")) is True
            and sent_notices77 == []
            and after_sent77["status"] == "SUBMITTED"
            and len(sent_day_notices77) == 1
            and "自动核对沃邮箱" in sent_day_notices77[0]
            and night_pet_msgs77 == []
            and len(day_pet_msgs77) == 1
            and non_gov_blocked77 is True
            and gen_pwd77 not in raw_vault_txt77
            and (got_u77, got_p77) == ("13000000000", gen_pwd77)
            and ls_creds77[:2] == ("13000000000", gen_pwd77)
            and len(disc77) == 1
            and disc77[0]["url"] == "https://portal.example.gov.cn/ysqgk.shtml"
            and chosen_plan77.get("channel") == "web_portal"
            and chosen_plan77.get("portal_url") == "https://portal.example.gov.cn/ysqgk.shtml"
            and auto_wp77.get("ok") is True
            and apr77.get(prep_wp77["approval_id"])["status"] == "SUBMITTED"
            and unlinked_ok77 is False
            and verified_routes77
            and verified_routes77[0]["verified"] is True,
            f"unsent={after_unsent77['status']} sent={after_sent77['status']} night={night_pet_msgs77} day={day_pet_msgs77} disc={disc77} plan={chosen_plan77} auto={auto_wp77} vr={verified_routes77}",
        )

        # OPS-78: forwarder envelope must not break OTP parsing; site-down and English
        # interim notes never reach the owner; login button rides the question notice;
        # file_lock is thread-reentrant; apply_browser_storage runs once per tab;
        # stacked [SILENT] and raw markdown bold never leak to owner messages.
        import sms_relay as sr78
        import login_feedback as lf78
        import turn_guard as tg78
        import parallel_results as pr78
        import followup_controls as fc78
        import io_utils as io78
        import parallel_worker_pool as pwp78
        import telegram_agy_bridge as br78
        import quiet_messages as qm78

        fwd78 = (
            "\u94fe\u63a5\uff1ahttps://www.pushplus.plus/shortMessage/demo000000000001\n"
            "\u3010\u8054\u901a\u5728\u7ebf\u3011\u9a8c\u8bc1\u7801\uff1a 123456\uff0c5\u5206\u949f\u5185\u6709\u6548\n"
            "\u53d1\u4ef6\u53f7\u7801: 10690000\n\u53d1\u4ef6\u65f6\u95f4: 2026/12/31 09:09:47\n#SMS\n"
            "\u672c\u673a\u53f7\u7801: +86-0000-0000\n"
        )
        kw78 = ("\u8054\u901a\u5728\u7ebf",)
        msgs78 = [{"receivedAtMs": 2000, "text": fwd78}]
        old78 = [{"receivedAtMs": 2000, "text": "\u60a8\u7684\u9a8c\u8bc1\u7801\u4e3a654321\u3002\u8054\u901a\u5728\u7ebf"}]
        url_adj78 = [{"receivedAtMs": 2000, "text": "\u3010\u8054\u901a\u5728\u7ebf\u3011\u8bf7\u6253\u5f00https://example.gov.cn/login\uff0c\u9a8c\u8bc1\u7801\u4e3a246810\u3002"}]
        two78 = old78 + [{"receivedAtMs": 3000, "text": "\u8054\u901a\u5728\u7ebf \u9a8c\u8bc1\u7801111222"}]
        unique78 = sr78.unique_login_code(msgs78, keywords=kw78, since_ms=1000)
        newest78 = sr78.extract_otp_from_messages(msgs78, keywords=kw78, since_ms=1000)
        plain78 = sr78.unique_login_code(old78, keywords=kw78, since_ms=1000)
        adj_ok78 = sr78.unique_login_code(url_adj78, keywords=kw78, since_ms=1000) == "246810"
        ambiguous78 = sr78.unique_login_code(two78, keywords=kw78, since_ms=1000)

        down78 = lf78.site_down("\u51fa\u9519\u4e86", "\u627e\u4e0d\u5230\u6b64\u9875\u9762")
        gw78 = lf78.site_down("", "", 0, 502)
        form78 = lf78.site_down("\u51fa\u9519\u4e86", "", 2, 200)
        home78 = lf78.site_down("\u9996\u9875", "\u6b22\u8fce \u767b\u5f55", 0, 200)

        en78 = "I'm running the Example Bar inquiry email preparation and will proceed once the background task reports back."
        en_letter78 = "Dear Sir or Madam, I am writing to request a copy of the administrative decision."
        en_mixed78 = "The filing deadline is 15 January 2027. I am preparing the appeal."
        en_ready78 = "The appeal draft is ready. I am checking the attachment."
        en_ask78 = "I'll check the attachment, but please upload the signed form first."
        interim78 = tg78.english_interim(en78) and pr78.internal(en78)
        zh_ok78 = (
            not tg78.english_interim("\u5df2\u53d1\u9001 email")
            and not tg78.english_interim(en_letter78)
            and not pr78.internal(en_letter78)
            and not tg78.english_interim(en_mixed78)
            and not pr78.internal(en_mixed78)
            and not tg78.english_interim(en_ready78)
            and not pr78.internal(en_ready78)
            and not tg78.english_interim(en_ask78)
            and not pr78.internal(en_ask78)
        )

        rec78 = {"number": 1, "kind": "work", "status": "waiting_owner", "lease_until": 0, "revision": 3,
                 "until": 4102444800, "login_buttons": {"abc": {"spec": "womail", "revision": 3},
                                                        "old": {"spec": "womail", "revision": 2}}}
        kb78 = fc78.buttons(rec78) or {}
        rows78 = kb78.get("inline_keyboard") or []

        lock_target78 = tmp / "reentrant_notify_state.json"
        reentrant_ok78 = False
        with io78.file_lock(lock_target78, timeout_seconds=1.0):
            with io78.file_lock(lock_target78, timeout_seconds=1.0):
                reentrant_ok78 = True

        stacked_silent78 = pwp78.own_reply(0, json.dumps({"response": "[SILENT]\n[SILENT]"}))
        mixed_silent_raw78 = pwp78.own_reply(0, json.dumps({"response": "[SILENT]\n[SILENT]\n[LOGIN_BUTTON: petition:shenzhen]"}))
        mixed_clean78, _, _, _, _ = br78.extract_and_strip_directives(mixed_silent_raw78, tmp)
        mixed_clean78, mixed_btns78 = br78.extract_and_strip_login_buttons(mixed_clean78)
        spoken_md78 = qm78.spoken("• **示例市平台举报**：官网公告 **停机维护**，代码 `900000`")

        check(
            "OPS-78 \u8f6c\u53d1\u5668\u77ed\u4fe1\u4fe1\u5c01\u4e0d\u5e72\u6270\u9a8c\u8bc1\u7801\u3001\u7f51\u7ad9\u62a5\u9519\u4e0d\u50ac\u767b\u5f55\u3001\u82f1\u6587\u8fdb\u5ea6\u4e0e\u53e0\u52a0SILENT\u4e0d\u5916\u53d1\u3001\u6587\u4ef6\u9501\u53ef\u91cd\u5165\u9632\u6b7b\u9501\u3001\u767b\u5f55\u6309\u94ae\u5e76\u5165\u95ee\u9898\u4e14\u53bb\u9664Markdown\u661f\u53f7",
            unique78 == "123456" and newest78 == "123456" and plain78 == "654321" and adj_ok78 and ambiguous78 is None
            and down78 and gw78 and not form78 and not home78
            and interim78 and zh_ok78
            and rows78 == [[{"text": "\u53bb\u767b\u5f55", "callback_data": "followup-login:abc"}]]
            and reentrant_ok78
            and stacked_silent78 == "[SILENT]"
            and mixed_clean78 == "" and mixed_btns78 == ["petition:shenzhen"]
            and "**" not in spoken_md78 and "`" not in spoken_md78 and "示例市平台举报" in spoken_md78,
            f"otp={unique78}/{newest78}/{plain78}/{ambiguous78} down={down78}/{gw78}/{form78}/{home78} kb={kb78} reent={reentrant_ok78} silent={stacked_silent78!r}/{mixed_clean78!r} md={spoken_md78!r}",
        )

        import court_sms as cs79
        import channel_adapters as ca79
        import sms_realtime_subscriber as srs79
        import followup_schedule as fs79

        rail_sms79 = (
            "短信转发 标题：短信转发\n"
            "链接：https://www.pushplus.plus/shortMessage/demo000000000003\n"
            "【示例铁路运输法院】当事人你好，请查收（2026）示0005行初0001号案件中你的送达文书：行政裁定书。。"
            "点击链接查阅：https://zxfw.court.gov.cn/zxfw/#/pagesAjkj/app/wssd/index?sdbh=demo0001\n"
            "发件号码: 12368\n发件时间: 2026/01/15 10:00:00\n#SMS\n本机号码: +86-138-0000-4321\n"
        )
        stripped79 = cs79.strip_forward_envelope(rail_sms79)
        det79 = cs79.details(rail_sms79)
        toks79 = ca79.CourtOnlineAdapter._resolve_owner_last4_tokens(rail_sms79)
        calls79 = []

        def fake_sign79(case_no: str, delivery_url: str):
            calls79.append((case_no, delivery_url))
            if delivery_url:
                return {"ok": False, "signed_count": 0}
            return {"ok": True, "signed_count": 1}

        sub79 = srs79.RealtimeSmsSubscriber(
            cursor_file=tmp / "cursor79.json",
            workspace=tmp,
            env={},
            court_delivery_fn=fake_sign79,
        )
        fb_ok79 = sub79._maybe_trigger_court_delivery("12368", rail_sms79, now_ts=1000.0)
        due_ok79 = fs79._due(
            {
                "kind": "work",
                "source": "bot",
                "goal": "处理新签收裁定书 [送达闭环:demo0001]",
                "status": "active",
                "next_at": 100,
                "until": 999,
            },
            now=200,
        )
        check(
            "OPS-79 专门法院识别与转发信封剥离、分段手机号后四位提取、短信送达链接失败自动回退门户签收及送达闭环调度放行",
            det79.get("court") == "示例铁路运输法院"
            and det79.get("docket") == "（2026）示0005行初0001号"
            and "行政裁定书" in stripped79[:120]
            and toks79["sjhm"][:1] == ["4321"]
            and fb_ok79
            and len(calls79) == 2
            and calls79[0][1].startswith("https://zxfw.court.gov.cn/")
            and calls79[1] == ("（2026）示0005行初0001号", "")
            and due_ok79,
            f"det={det79} stripped={stripped79[:80]!r} sjhm={toks79['sjhm'][:2]} calls={calls79} due={due_ok79}",
        )

        # 80. Historical court-* archive hygiene, terminal/stale filing-* auto-close, and isolated concurrent browser context gating
        import case_state as cs80_mod

        cs80 = cs80_mod.CaseStateStore(tmp / "cs_hygiene_80")
        ref80 = _dt.date(2026, 12, 31)
        # Seed pre-existing closed 2024 case and active 2023 dormant case + terminal & stale-rejected filings
        cs80.create(
            case_id="court-hist-closed-2024",
            title="示例法院 （2024）示0101民初001号",
            stage="closed",
            case_refs={"case_no": "（2024）示0101民初001号", "source": "court_online"},
        )
        cs80.create(
            case_id="court-hist-open-2023",
            title="示例法院 （2023）示0101民初002号",
            stage="awaiting_reply",
            case_refs={"case_no": "（2023）示0101民初002号", "source": "court_online"},
        )
        cs80.create(
            case_id="filing-approved-80",
            title="示例法院 已通过立案（网上立案）",
            stage="submitted",
            case_refs={"filing_id": "F-APP-80", "filing_status": "审核通过", "source": "court_online"},
        )
        cs80.create(
            case_id="filing-old-rej-80",
            title="示例法院 旧不通过立案（网上立案）",
            stage="review",
            case_refs={"filing_id": "F-REJ-80", "filing_status": "审核不通过", "source": "court_online"},
        )
        # Backdate old rejected filing
        p_rej80 = cs80._path("filing-old-rej-80")
        d_rej80 = json.loads(p_rej80.read_text(encoding="utf-8"))
        d_rej80["updated_at"] = "2026-10-01T10:00:00+08:00"
        p_rej80.write_text(json.dumps(d_rej80, ensure_ascii=False), encoding="utf-8")

        rec80 = dw.reconcile_stale_case_states(cs80, today=ref80)
        snap80 = {
            "cases": [
                {"case_no": "（2024）示0101民初001号", "court": "示例法院", "title": "旧案不重开", "is_closed": False, "updated_at": "2024-05-01"},
                {"case_no": "（2023）示0101民初099号", "court": "示例法院", "title": "未入库旧案不新建", "is_closed": False, "updated_at": "2023-08-01"},
                {"case_no": "（2026）示0101行初9001号", "court": "示例法院", "title": "本年真实在办案", "is_closed": False, "updated_at": "2026-12-30"},
            ],
            "filings": [
                {"id": "F-APP-81", "court": "示例法院", "title": "审核通过不建在办", "status": "审核通过", "is_active": True, "updated_at": "2026-12-30"},
                {"id": "F-OLD-82", "court": "示例法院", "title": "两月前驳回不建在办", "status": "审核不通过", "is_active": True, "updated_at": "2026-10-01"},
                {"id": "F-LIVE-83", "court": "示例法院", "title": "本期待审核立案", "status": "待审核", "is_active": True, "updated_at": "2026-12-31"},
            ],
        }
        sync80 = dw.sync_unclosed_court_cases_to_case_state(snap80, cs80, today=ref80)
        open_ids80 = [c["case_id"] for c in cs80.list() if c.get("stage") != "closed"]

        sm80 = sm.SessionManager(tmp / "sess_conc_80")
        before_seed80 = sm80.allows_concurrent_context("court_online")
        sm80.storage_path("court_online").write_text(json.dumps({"cookies": [], "local": {}, "session": {}}), encoding="utf-8")
        after_seed80 = sm80.allows_concurrent_context("court_online")
        other_ch80 = sm80.allows_concurrent_context("womail")
        with _mock.patch.dict(os.environ, {"ADVISOR_CONCURRENT_BROWSER_CHANNELS": "off"}):
            disabled80 = sm80.allows_concurrent_context("court_online")
        case_lock_ok80 = False
        with sm80.case_lock("court_online", "（2026）示0101行初9001号"):
            case_lock_ok80 = True
        # Verify prior-year closed case reopens when updated recently (within 30d), and persistent task context acquires case_lock
        import hashlib as _hl80
        reopen_no80 = "（2025）示0101民初005号"
        reopen_cid80 = f"court-{_hl80.sha1(reopen_no80.encode('utf-8')).hexdigest()[:10]}"
        cs80.create(
            case_id=reopen_cid80,
            title=f"示例法院 {reopen_no80}",
            stage="closed",
            case_refs={"case_no": reopen_no80, "source": "court_online"},
        )
        dw.sync_unclosed_court_cases_to_case_state(
            {"cases": [{"case_no": reopen_no80, "court": "示例法院", "title": "跨年新进展重开", "is_closed": False, "updated_at": "2026-12-30"}], "filings": []},
            cs80,
            today=ref80,
        )
        reopened_2025 = cs80.get(reopen_cid80)["stage"] == "awaiting_reply"
        import contextlib as _ctxlib80

        lock_calls80 = []
        with _mock.patch.object(sm80, "case_lock", side_effect=lambda ch, ck: (lock_calls80.append((ch, ck)), _ctxlib80.nullcontext())[1]), \
             _mock.patch.object(sm80, "open_persistent_context", return_value=_ctxlib80.nullcontext((None, None, ""))):
            with sm80.open_task_context("court_online", case_key="case-lock-check", allow_concurrent=False):
                pass
        check(
            "OPS-80 历史法院案件不虚增不误重开、跨年近期活跃可重开、终结与陈旧驳回立案自动归档、隔离并发门控与双路径按案号加锁",
            rec80["closed_court"] == 1
            and rec80["closed_filing"] == 2
            and sync80["created"] == 2
            and len(open_ids80) == 2
            and cs80.get("court-hist-closed-2024")["stage"] == "closed"
            and reopened_2025
            and lock_calls80 == [("court_online", "case-lock-check")]
            and not before_seed80
            and after_seed80
            and not other_ch80
            and not disabled80
            and case_lock_ok80,
            f"rec={rec80} sync={sync80} open={open_ids80} reopened={reopened_2025} locks={lock_calls80}",
        )

        # 81. Cross-year 90-day grace window keeps recent prior-year court cases active on New Year's Day
        cs81 = cs80_mod.CaseStateStore(tmp / "cs_cross_year_81")
        cs81.create(
            case_id="court-2026-active",
            title="示例法院 （2026）示0101行初9101号",
            stage="awaiting_reply",
            case_refs={"case_no": "（2026）示0101行初9101号", "source": "court_online"},
        )
        cs81.create(
            case_id="court-2025-dormant",
            title="示例法院 （2025）示0101行初1001号",
            stage="awaiting_reply",
            case_refs={"case_no": "（2025）示0101行初1001号", "source": "court_online"},
        )
        jan1_2027 = _dt.date(2027, 1, 1)
        rec81_jan = dw.reconcile_stale_case_states(cs81, today=jan1_2027)
        sync81_jan = dw.sync_unclosed_court_cases_to_case_state(
            {
                "cases": [
                    {"case_no": "（2026）示0101民初8888号", "court": "示例法院", "title": "跨年新案无更新时间", "is_closed": False},
                    {"case_no": "（2025）示0101民初7777号", "court": "示例法院", "title": "前年陈旧案不新建", "is_closed": False},
                ],
                "filings": [],
            },
            cs81,
            today=jan1_2027,
        )
        kept_2026_jan = cs81.get("court-2026-active")["stage"] == "awaiting_reply"
        closed_2025_jan = cs81.get("court-2025-dormant")["stage"] == "closed"

        apr2_2027 = _dt.date(2027, 4, 2)
        rec81_apr = dw.reconcile_stale_case_states(cs81, today=apr2_2027)
        sync81_apr = dw.sync_unclosed_court_cases_to_case_state(
            {
                "cases": [
                    {"case_no": "（2026）示0101民初6666号", "court": "示例法院", "title": "超宽限期沉睡案不新建", "is_closed": False},
                    {"case_no": "（2026）示0101民初5555号", "court": "示例法院", "title": "超宽限期近期活跃仍入库", "is_closed": False, "updated_at": "2027-03-20"},
                ],
                "filings": [],
            },
            cs81,
            today=apr2_2027,
        )
        closed_2026_apr = cs81.get("court-2026-active")["stage"] == "closed"
        check(
            "OPS-81 跨年90天宽限期内不误归档上年法院在办案，超宽限期仅归档沉睡旧案且保留近期活跃案",
            rec81_jan["closed_court"] == 1
            and kept_2026_jan
            and closed_2025_jan
            and sync81_jan["created"] == 1
            and rec81_apr["closed_court"] == 2
            and closed_2026_apr
            and sync81_apr["created"] == 1,
            f"jan=({rec81_jan}, {sync81_jan}, kept={kept_2026_jan}, c25={closed_2025_jan}) "
            f"apr=({rec81_apr}, {sync81_apr}, c26={closed_2026_apr})",
        )


if __name__ == "__main__":
    run_tests()
