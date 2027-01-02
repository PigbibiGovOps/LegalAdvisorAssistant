#!/usr/bin/env python3
"""Offline regression tests for portal authentication flows (password -> SMS -> QR) and secret wiring."""
from __future__ import annotations

import isolated_home, contextlib  # noqa: E401, F401  (isolated_home must stay first)
import os
import re
import sys
import tempfile
from pathlib import Path
from unittest import mock
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import auth_challenge as ac  # noqa: E402
import channel_adapters as ca  # noqa: E402
import portal_login as pl  # noqa: E402
import session_manager as sm  # noqa: E402
import sms_relay as sr  # noqa: E402
import telegram_agy_bridge as bridge  # noqa: E402
import automatic_login_checks, sms_fallback_checks
from submission_content import petition_form
from trusted_boundary_checks import browser_locator
from approval_interface_checks import check_prepare_cli, rejects_interactive

class _FakeLocator:
    def __init__(
        self,
        *,
        count: int = 1,
        box: dict | None = None,
        tag: str = "img",
        loaded: bool = True,
        on_click=None,
        on_fill=None,
        items: list["_FakeLocator"] | None = None,
    ) -> None:
        self._items = items
        self._count = len(items) if items is not None else count
        self._box = box or {"width": 200, "height": 200}
        self._tag = tag
        self._loaded = loaded
        self._on_click = on_click
        self._on_fill = on_fill
        self.clicks = 0
        self.filled: list[str] = []

    def count(self) -> int:
        return self._count

    @property
    def first(self) -> "_FakeLocator":
        if self._items:
            return self._items[0]
        return self

    @property
    def last(self) -> "_FakeLocator":
        if self._items:
            return self._items[-1]
        return self

    def nth(self, idx: int) -> "_FakeLocator":
        if self._items:
            return self._items[idx]
        return self

    def bounding_box(self) -> dict:
        return dict(self._box)

    def evaluate(self, script: str):
        if "tagName" in script:
            return self._tag
        if "naturalWidth" in script:
            return self._loaded
        return True

    def screenshot(self, path: str, **kwargs) -> None:
        Path(path).write_bytes(b"\x89PNG\r\n\x1a\nfake")

    def click(self, **kwargs) -> None:
        self.clicks += 1
        if self._on_click:
            self._on_click()

    def fill(self, value: str, **kwargs) -> None:
        self.filled.append(value)
        if self._on_fill:
            self._on_fill(value)

def run_tests() -> None:
    results: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        results.append((name, bool(ok), detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))

    # 1. Secret wiring audit: every login secret must be managed by apply_secrets.sh
    apply_text = (REPO_ROOT / "scripts/apply_secrets.sh").read_text(encoding="utf-8")
    required_auth_keys = {
        "COURT_ONLINE_USER",
        "COURT_ONLINE_PWD",
        "P12315_USER",
        "P12315_PWD",
        "P12309_USER",
        "P12309_PWD",
        "P12309_PHONE",
        "WOMAIL_PHONE",
        "WOMAIL_USER",
        "WOMAIL_PWD",
        "WOMAIL_SMTP_USER",
        "WOMAIL_SMTP_AUTH_CODE",
        "GD_SSO_USER",
        "GD_SSO_PWD",
        "PETITION_USER",
        "PETITION_PWD",
        "AI_GATEWAY_URL",
        "AI_GATEWAY_TOKEN",
        "AI_GATEWAY_SECRET",
        "AI_GATEWAY_CALLER_ID",
        "AI_SERVICE_URL",
        "AI_SERVICE_TOKEN",
        "AI_SERVICE_CLIENT_ID",
        "AI_SERVICE_REFRESH_TOKEN",
        "SMS_SILENT_INTERCEPT",
    }
    apply_keys = set(re.findall(r'^\s+"([A-Z0-9_]+)",$', apply_text, re.M))
    missing_apply = sorted(required_auth_keys - apply_keys)
    check(
        "AUTH-1 全部渠道密码/短信/AIService密钥在apply_secrets.sh受控管理",
        not missing_apply,
        f"missing_apply={missing_apply}",
    )

    # 2. PushPlus silent SMS interception is OFF by default (owner forwards SMS), read-only check still works
    relay_env = {
        "PUSHPLUS_RELAY_INBOX_URL": "https://relay.example.test/messages",
        "PUSHPLUS_RELAY_INBOX_TOKEN": "tok-synthetic",
    }
    check(
        "AUTH-2 短信静默拦截默认关闭(不截断手机短信)，只读巡检与显式开启仍可用",
        sr.is_sms_relay_configured(relay_env) is False
        and sr.is_sms_relay_configured(relay_env, for_intercept=False) is True
        and sr.is_sms_relay_configured({**relay_env, "SMS_SILENT_INTERCEPT": "on"}) is True,
        "",
    )

    # 3. Portal login priority strictly enforces password -> sms -> qr
    check(
        "AUTH-3 通用登录优先级强制为 密码 -> 短信 -> 扫码",
        pl.order_auth_modes(["qr", "sms", "password"]) == ["password", "sms", "qr"],
        str(pl.order_auth_modes(["qr", "sms", "password"])),
    )

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        ch_store = ac.AuthChallengeStore(tmp / "challenges")
        sessions = sm.SessionManager(base_dir=tmp / "sessions")

        # 4. Telegram bridge handles QR switch shortcut, SMS extraction, and cancel cleanly
        sent_msgs: list[str] = []
        chl1 = ch_store.create_challenge(channel="petition", kind="sms", ttl_seconds=120)
        bridge.handle_message(
            msg={"chat": {"id": 1001}, "text": "扫码"},
            allowed_chat_id="1001",
            state={"offset": 0},
            workspace=tmp,
            agy_bin="agy",
            model=None,
            mode=None,
            send_text_fn=lambda cid, txt: sent_msgs.append(txt),
            challenge_store=ch_store,
        )
        got_qr_switch = ch_store.try_consume_code(chl1["challenge_id"])

        chl2 = ch_store.create_challenge(channel="petition", kind="sms", ttl_seconds=120)
        bridge.handle_message(
            msg={"chat": {"id": 1001}, "text": "【广东政务服务】本次短信验证码为 654321，5分钟内有效。"},
            allowed_chat_id="1001",
            state={"offset": 0},
            workspace=tmp,
            agy_bin="agy",
            model=None,
            mode=None,
            send_text_fn=lambda cid, txt: sent_msgs.append(txt),
            challenge_store=ch_store,
        )
        got_sms = ch_store.try_consume_code(chl2["challenge_id"])
        check(
            "AUTH-4 Telegram桥接支持回复「扫码」秒切二维码与整条短信提取验证码",
            got_qr_switch == "__SWITCH_QR__" and got_sms == "654321",
            f"qr_switch={got_qr_switch!r} sms={got_sms!r}",
        )

        # 7. portal_login _solve_graphic falls back to Telegram human reply when auto-solve returns None
        class _Fake12309Page:
            def locator(self, sel: str):
                if "data:image" in sel:
                    return _FakeLocator(count=1, box={"width": 160, "height": 60})
                return _FakeLocator(count=0)

        photos_12309: list[tuple[Path, str]] = []
        with mock.patch.object(pl.cs, "solve_captcha", return_value=None), mock.patch.object(
            pl, "_notify_photo", side_effect=lambda p, c: photos_12309.append((p, c))
        ), mock.patch.object(pl.ac, "AuthChallengeStore", return_value=ch_store), mock.patch.object(
            ch_store, "wait_for_code", return_value="K7P9"
        ):
            code_12309 = pl._solve_graphic(
                _Fake12309Page(),
                sessions,
                site="12309",
                site_label="12309 中国检察网",
                allow_human_fallback=True,
                attempt=1,
            )
        check(
            "AUTH-7 12309图形验证码自动识码失败时发图回落Telegram人工回码",
            code_12309 == "K7P9" and len(photos_12309) == 1,
            f"code={code_12309!r} photos={len(photos_12309)}",
        )

        # 8. Post-login auto-resume persists context, flips on AUTH_OK, and consumes once
        resume_file = tmp / "post_login_resume.json"
        bridge.save_post_login_resume("petition:天河区", "请帮我预填天河区网上信访并出确认卡", resume_file=resume_file)
        before_ready = bridge.consume_ready_post_login_resume(resume_file=resume_file)
        marked_wrong = bridge.mark_post_login_ready("womail", resume_file=resume_file)
        marked_ok = bridge.mark_post_login_ready("petition", resume_file=resume_file)
        consumed = bridge.consume_ready_post_login_resume(resume_file=resume_file)
        consumed_again = bridge.consume_ready_post_login_resume(resume_file=resume_file)
        check(
            "AUTH-8 登录后自动续跑闭环(等待中不触发->登录成功翻转->消费一次即销毁防重跑)",
            before_ready is None
            and marked_wrong is False
            and marked_ok is True
            and consumed is not None
            and consumed.get("channel") == "petition"
            and consumed.get("region") == "天河区"
            and "天河区网上信访" in str(consumed.get("user_prompt"))
            and consumed_again is None,
            f"marked_ok={marked_ok} consumed={bool(consumed)} again={consumed_again}",
        )

        import ai_page_helper as aph
        # 10. smart_locate auto-evicts stale L0 selectors after repeated misses and falls back to L1
        sel_store = tmp / "learned_selectors.json"
        aph.save_learned_selector("petition", "submit_btn", "#stale-old-btn", store_path=sel_store)

        class _FakeEvictPage:
            def locator(self, sel: str):
                if sel == "#current-btn":
                    return _FakeLocator(count=1)
                return _FakeLocator(count=0)

        loc1, info1 = aph.smart_locate(
            _FakeEvictPage(),
            channel="petition",
            field_key="submit_btn",
            description="提交按钮",
            selectors=["#current-btn"],
            store_path=sel_store,
        )
        still_present_after_1 = aph.load_learned_selector("petition", "submit_btn", store_path=sel_store)
        loc2, info2 = aph.smart_locate(
            _FakeEvictPage(),
            channel="petition",
            field_key="submit_btn",
            description="提交按钮",
            selectors=["#current-btn"],
            store_path=sel_store,
        )
        evicted_after_2 = aph.load_learned_selector("petition", "submit_btn", store_path=sel_store)
        check(
            "AUTH-10 smart_locate连续2次未命中自动淘汰失效L0选择器并平滑回退L1",
            loc1 is not None
            and info1.get("tier") == "L1"
            and still_present_after_1 == "#stale-old-btn"
            and loc2 is not None
            and info2.get("tier") == "L1"
            and evicted_after_2 == "",
            f"after1={still_present_after_1!r} after2={evicted_after_2!r}",
        )

        # 11. Runtime playbook hints + semantic form planner (L2 generation -> high-risk block -> L0 cache hit)
        import portal_playbooks as pp

        gdla_hints = pp.get_runtime_hints("gdla_bar", store_path=tmp / "pb.json")
        tpl_store = tmp / "learned_form_specs.json"

        class _FakeFormPage:
            def locator(self, sel: str):
                if sel in {"#title-input", "#pay-now-btn"}:
                    return _FakeLocator(count=1)
                return _FakeLocator(count=0)

            def evaluate(self, script: str, arg: int = 40):
                return [
                    {"idx": 0, "tag": "input", "type": "text", "id": "title-input", "text": "", "aria": "标题"},
                    {"idx": 1, "tag": "button", "type": "button", "id": "pay-now-btn", "text": "确认支付", "aria": "确认支付"},
                ]

        l2_calls = {"n": 0}

        def _fake_ai_json(*args, **kwargs):
            l2_calls["n"] += 1
            return {"mappings": {"summary": "#title-input", "danger": "#pay-now-btn"}}

        with mock.patch.object(aph, "_call_gemini_json", side_effect=_fake_ai_json), mock.patch.object(
            aph, "_selector_target_risk_text", side_effect=lambda p, s: "确认支付" if s == "#pay-now-btn" else "标题"
        ):
            plan_l2 = aph.plan_semantic_prefill_spec(
                _FakeFormPage(),
                channel="petition",
                portal_url="https://example.gov.cn/form",
                field_values={"summary": "履职监督反映", "danger": "ignored"},
                template_store_path=tpl_store,
            )
            plan_l0 = aph.plan_semantic_prefill_spec(
                _FakeFormPage(),
                channel="petition",
                portal_url="https://example.gov.cn/form",
                field_values={"summary": "第二次复用零token"},
                template_store_path=tpl_store,
            )
        check(
            "AUTH-11 可执行playbook运行时提示与语义表单规划器(L2过滤高危控件并沉淀L0零token复用)",
            "sms_otp" in (gdla_hints.get("post_submit_steps") or [])
            and plan_l2.get("ok") is True
            and plan_l2.get("tier") == "L2"
            and len(plan_l2["spec"]["fields"]) == 1
            and plan_l2["spec"]["fields"][0]["selector"] == "#title-input"
            and plan_l0.get("ok") is True
            and plan_l0.get("tier") == "L0"
            and l2_calls["n"] == 1,
            f"hints={gdla_hints} l2={plan_l2.get('tier')} l0={plan_l0.get('tier')} calls={l2_calls['n']}",
        )

        # 12. Stale Chromium SingletonLock cleanup removes dead-PID locks while preserving live-PID locks
        dead_prof = tmp / "prof_dead"
        dead_prof.mkdir()
        (dead_prof / "SingletonLock").symlink_to("host-999999")
        (dead_prof / "SingletonCookie").write_text("stale", encoding="utf-8")
        removed_dead = sm.cleanup_stale_profile_locks(dead_prof)

        live_prof = tmp / "prof_live"
        live_prof.mkdir()
        (live_prof / "SingletonLock").symlink_to(f"host-{os.getpid()}")
        removed_live = sm.cleanup_stale_profile_locks(live_prof)
        check(
            "AUTH-12 孤儿Chromium锁(死PID)自动清理且保留活跃进程锁，防止超时后下次启动报错",
            "SingletonLock" in removed_dead
            and "SingletonCookie" in removed_dead
            and not (dead_prof / "SingletonLock").is_symlink()
            and removed_live == []
            and (live_prof / "SingletonLock").is_symlink(),
            f"dead={removed_dead} live={removed_live}",
        )

        # 13. Plan C SMS lease policy: interactive=0 intercept, autonomous=short <=60s (KV min) lease, explicit off still wins
        base_sms_env = {
            "PUSHPLUS_RELAY_INBOX_URL": "https://relay.example.test/messages",
            "PUSHPLUS_RELAY_INBOX_TOKEN": "tok-synthetic",
        }
        interactive_on = sr.is_sms_relay_configured(base_sms_env, for_intercept=True)
        auto_env = {**base_sms_env, "ADVISOR_AUTONOMOUS_MODE": "1"}
        auto_on = sr.is_sms_relay_configured(auto_env, for_intercept=True)
        auto_force_off = sr.is_sms_relay_configured({**auto_env, "SMS_SILENT_INTERCEPT": "off"}, for_intercept=True)

        lease_ttls: list[int] = []

        def _fake_manage(action: str, preset: str, **kwargs):
            if action == "acquire":
                lease_ttls.append(int(kwargs.get("ttl_seconds", 0)))
                return {"skipped": False, "lease_id": "lid-1"}
            return {"skipped": False}

        with mock.patch.object(sr, "manage_intercept_lease", side_effect=_fake_manage):
            with sr.silent_sms_lease("petition", ttl_seconds=300, env=auto_env):
                pass
        check(
            "AUTH-13 方案C短信分流(交互零拦截/后台自动跟进<=60s极短租约/显式off硬关闭)",
            (interactive_on is False)
            and (auto_on is True)
            and (auto_force_off is False)
            and lease_ttls == [60],
            f"interactive={interactive_on} auto={auto_on} force_off={auto_force_off} ttls={lease_ttls}",
        )

        repo_root = Path(__file__).resolve().parent.parent
        import channel_login_checks
        channel_login_checks.run(tmp, check)
        import quick_login_checks
        quick_login_checks.run(tmp, check, _FakeLocator)

        # 15. Clean store ships no personal seeds; learned web_portal runtime_hints persist and reload cleanly
        pb15_path = tmp / "web_portal_playbooks.json"
        empty_hints = pp.get_runtime_hints("web_portal", store_path=pb15_path)
        pp.record_portal_learning(
            "web_portal",
            portal_url="https://portal.example.gov.cn/service",
            symptom="提交前触发隐私二次确认弹窗且附件需按三槽位分别上传",
            required_action="完成弹窗确认后按槽位上传申请表、身份证明与证据材料",
            runtime_hints={
                "known_modals": ["用户隐私二次确认"],
                "field_hints": {
                    "entry_label": "示例政务材料预审",
                    "upload_slots": ["申请表", "有效身份证件", "证据材料"],
                },
            },
            entry_id="web_portal:demo_runtime_hints",
            store_path=pb15_path,
            md_path=tmp / "WEB_PORTAL_PLAYBOOKS.md",
        )
        learned_hints = pp.get_runtime_hints("web_portal", store_path=pb15_path)
        learned_fields = learned_hints.get("field_hints") or {}
        check(
            "AUTH-15 默认playbook不预埋个人站点规则，自学习web_portal规则可完整沉淀并读取runtime_hints",
            not (empty_hints.get("known_modals") or [])
            and not (empty_hints.get("field_hints") or {})
            and "用户隐私二次确认" in (learned_hints.get("known_modals") or [])
            and learned_fields.get("entry_label") == "示例政务材料预审"
            and learned_fields.get("upload_slots") == ["申请表", "有效身份证件", "证据材料"],
            f"empty={empty_hints} modals={learned_hints.get('known_modals')} entry={learned_fields.get('entry_label')}",
        )

        # 16. WebPortalAdapter is registered and hands off interactive approvals cleanly without SUBMISSION_UNKNOWN
        import approval_store as aps

        wp_store = aps.ApprovalStore(tmp / "wp_approvals")
        check_prepare_cli(wp_store, tmp, check)

        # 17. Every online channel in config/channels.json (all except offline 'print') must be registered
        import json

        cfg_chs = set((json.loads((repo_root / "config/channels.json").read_text(encoding="utf-8")).get("channels") or {}).keys())
        missing_online = sorted((cfg_chs - {"print"}) - set(ca.ADAPTER_REGISTRY.keys()))
        ad_12309 = ca.get_adapter("12309", approval_store=wp_store)
        check(
            "AUTH-17 config/channels.json中除print外全部线上渠道均已注册适配器(防漏注册)",
            missing_online == [] and ad_12309.channel_id == "12309",
            f"missing={missing_online} ch_12309={ad_12309.channel_id}",
        )

        # 18. Muse-style universal fallback: unseen online channel names inherit web_portal rules & WebPortalAdapter
        unseen_ad = ca.get_adapter("sz_medicare_unseen", approval_store=wp_store)
        unseen_refused = rejects_interactive(unseen_ad)
        bad_rejected = False
        try:
            ca.get_adapter("../evil", approval_store=wp_store)
        except ca.AdapterError:
            bad_rejected = True
        print_rejected = False
        try:
            ca.get_adapter("print", approval_store=wp_store)
        except ca.AdapterError:
            print_rejected = True
        check(
            "AUTH-18 未知新线上渠道零改代码自动兜底WebPortalAdapter与web_portal硬门禁，且非法名/print仍硬拦截",
            unseen_ad.channel_id == "sz_medicare_unseen"
            and unseen_refused
            and bad_rejected is True
            and print_rejected is True,
            f"ch={unseen_ad.channel_id} refused={unseen_refused} bad={bad_rejected} print={print_rejected}",
        )

        # 19. 12315 lazy-loaded captcha (#cimg via #code focus) & strict rejection of footer gov emblem (data:image/png)
        class _Fake12315Elem(_FakeLocator):
            def __init__(self, *, meta: dict | None = None, on_focus=None, **kwargs) -> None:
                super().__init__(**kwargs)
                self._meta = meta or {}
                self._on_focus = on_focus
                self.focused = 0

            def focus(self, **kwargs) -> None:
                self.focused += 1
                if self._on_focus:
                    self._on_focus()

            def evaluate(self, script: str):
                if "in_footer" in script:
                    return dict(self._meta)
                return super().evaluate(script)

        class _Fake12315LoginPage:
            def __init__(self, *, emit_cimg_on_focus: bool = True) -> None:
                self.emit_cimg_on_focus = emit_cimg_on_focus
                self.cimg_loaded = False
                self.code_input = _Fake12315Elem(
                    box={"x": 420, "y": 320, "width": 160, "height": 38},
                    on_focus=self._trigger_cimg,
                )
                self.footer_badge = _Fake12315Elem(
                    box={"x": 920, "y": 820, "width": 61, "height": 65},
                    meta={
                        "tag": "img",
                        "src": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAD0AAABB",
                        "alt": "",
                        "title": "",
                        "id": "",
                        "cls": "",
                        "parent_cls": "card card-code",
                        "in_footer": True,
                        "complete": True,
                    },
                )
                self.real_cimg = _Fake12315Elem(
                    box={"x": 590, "y": 320, "width": 110, "height": 38},
                    meta={
                        "tag": "img",
                        "src": "/cuser/password/image?d=0.12345",
                        "alt": "",
                        "title": "",
                        "id": "cimg",
                        "cls": "",
                        "parent_cls": "code fn-pa",
                        "in_footer": False,
                        "complete": True,
                    },
                )

            def _trigger_cimg(self) -> None:
                if self.emit_cimg_on_focus:
                    self.cimg_loaded = True

            def wait_for_timeout(self, ms: int) -> None:
                return

            def locator(self, sel: str):
                if "#cimg" in sel or "/cuser/password/image" in sel or "a.code img" in sel:
                    return self.real_cimg if self.cimg_loaded else _FakeLocator(count=0)
                if "data:image" in sel or sel == "img:visible":
                    return self.footer_badge
                return _FakeLocator(count=0)

        p12315_ok = _Fake12315LoginPage(emit_cimg_on_focus=True)
        found_cimg = ca.Consumer12315Adapter._locate_captcha_image(p12315_ok, p12315_ok.code_input)
        p12315_only_badge = _Fake12315LoginPage(emit_cimg_on_focus=False)
        found_when_no_cimg = ca.Consumer12315Adapter._locate_captcha_image(p12315_only_badge, p12315_only_badge.code_input)
        check(
            "AUTH-19 12315自动聚焦#code触发懒加载#cimg且严格排除页脚data:image党政机关红标",
            p12315_ok.code_input.focused == 1
            and found_cimg is p12315_ok.real_cimg
            and found_when_no_cimg is None,
            f"focused={p12315_ok.code_input.focused} got_cimg={found_cimg is p12315_ok.real_cimg} badge_rejected={found_when_no_cimg is None}",
        )

        # 20. 12315 takeover navigates directly to /cuser/ login URL & module imports Path/json/time cleanly
        takeover_urls: list[str] = []
        ad_12315 = ca.Consumer12315Adapter(session_mgr=sessions, challenge_store=ch_store)
        with mock.patch.object(
            sm,
            "run_playwright_takeover",
            side_effect=lambda **kw: (takeover_urls.append(kw["portal_url"]), {"status": "AUTH_OK"})[1],
        ):
            tk_res = ad_12315.login_takeover(ttl_seconds=60)
        import adapters.consumer12315 as mod_12315

        check(
            "AUTH-20 12315接管窗口直达/cuser/登录页而非首页且模块导入完整无NameError",
            tk_res.get("status") == "AUTH_OK"
            and takeover_urls == ["https://www.12315.cn/cuser/"]
            and hasattr(mod_12315, "Path")
            and hasattr(mod_12315, "json")
            and hasattr(mod_12315, "time"),
            f"urls={takeover_urls}",
        )

        # 21. Muse-style unseen portal login page recon: L1 heuristic, L2 vision/DOM self-heal + high-risk block -> L0 cache
        login_sel_store = tmp / "login_learned_selectors.json"

        class _FakeUnseenPortalPage:
            def __init__(self, *, url: str, body: str, usable: set[str]) -> None:
                self.url = url
                self._body = body
                self._usable = usable

            def inner_text(self, sel: str = "body") -> str:
                return self._body

            def locator(self, sel: str):
                return _FakeLocator(count=1 if sel in self._usable else 0)

            def evaluate(self, script: str, arg: int = 40):
                return [
                    {"idx": 0, "tag": "input", "type": "text", "id": "custom_uid", "text": "", "aria": "登录账号"},
                    {"idx": 1, "tag": "input", "type": "password", "id": "custom_secret", "text": "", "aria": "密码"},
                    {"idx": 2, "tag": "button", "type": "button", "id": "custom_go", "text": "进入系统", "aria": "进入系统"},
                    {"idx": 3, "tag": "button", "type": "button", "id": "danger_pay", "text": "立即支付", "aria": "立即支付"},
                ]

        # L1 SSO redirect detection
        sso_page = _FakeUnseenPortalPage(
            url="https://newgov.example.cn/home",
            body="欢迎访问示例政务服务大厅，请先统一身份认证登录。",
            usable={"a:has-text('统一身份认证'):visible"},
        )
        recon_sso = aph.inspect_login_page_with_ai(sso_page, channel="newgov_sso", store_path=login_sel_store)

        # L2 unseen non-standard login page -> blocks high-risk button & persists valid selectors for L0 reuse
        weird_page = _FakeUnseenPortalPage(
            url="https://unseen.example.cn/auth",
            body="请输入证件号码与口令进入",
            usable={"#custom_uid", "#custom_secret", "#custom_go", "#danger_pay"},
        )
        l2_login_calls = {"n": 0}

        def _fake_login_ai(*args, **kwargs):
            l2_login_calls["n"] += 1
            return {
                "state": "login_form",
                "supported_modes": ["password"],
                "selectors": {
                    "account_input": "#custom_uid",
                    "password_input": "#custom_secret",
                    "submit_btn": "#custom_go",
                    "sso_entry": "#danger_pay",
                },
                "reason": "识别到非标准账号口令登录页",
            }

        with mock.patch.object(aph, "_call_gemini_json", side_effect=_fake_login_ai), mock.patch.object(
            aph, "_selector_target_risk_text", side_effect=lambda p, s: "立即支付" if s == "#danger_pay" else "进入系统"
        ):
            recon_l2 = aph.inspect_login_page_with_ai(weird_page, channel="unseen_portal", store_path=login_sel_store)
            recon_l0 = aph.inspect_login_page_with_ai(weird_page, channel="unseen_portal", store_path=login_sel_store)

        check(
            "AUTH-21 Muse未知网站登录侦察(L1识别SSO跳转/L2自愈非标准登录并拦高危按钮/二次L0零token命中)",
            recon_sso.get("state") == "sso_redirect"
            and recon_l2.get("tier") == "L2"
            and recon_l2.get("state") == "login_form"
            and recon_l2["selectors"].get("account_input") == "#custom_uid"
            and "sso_entry" not in recon_l2["selectors"]
            and recon_l0.get("tier") == "L0"
            and l2_login_calls["n"] == 1,
            f"sso={recon_sso.get('state')} l2={recon_l2.get('tier')} l0={recon_l0.get('tier')} calls={l2_login_calls['n']}",
        )

        # 22. [START_LOGIN: web:<channel>|<url>] preserves URL case, rejects unsafe specs, launches web-login & resumes
        raw_reply = (
            "正在为您打开深圳医保智能登录。\n"
            "[START_LOGIN: web:sz_medicare|https://sipub.sz.gov.cn/hspms/LoginPage]\n"
            "[START_LOGIN: web:../bad|https://evil.test/x]\n"
            "[START_LOGIN: web:ok_ch|javascript:alert(1)]"
        )
        clean_web, _, _, _, web_logins = bridge.extract_and_strip_directives(raw_reply, tmp)
        launched_web_cmds: list[list[str]] = []
        for spec in web_logins:
            bridge._launch_login_takeover(spec, tmp, exec_fn=lambda cmd, cwd: launched_web_cmds.append(cmd))
        web_resume_file = tmp / "web_post_login_resume.json"
        bridge.save_post_login_resume(web_logins[0], "继续查询深圳医保门诊报销进度", resume_file=web_resume_file)
        web_marked = bridge.mark_post_login_ready("sz_medicare", url=web_logins[0].split("|", 1)[1], resume_file=web_resume_file)
        web_resumed = bridge.consume_ready_post_login_resume(resume_file=web_resume_file)
        check(
            "AUTH-22 未知网站[START_LOGIN: web:ch|url]保留URL大小写、拦截非法指令、拉起web-login并完成后自动续跑",
            web_logins == ["web:sz_medicare|https://sipub.sz.gov.cn/hspms/LoginPage"]
            and "START_LOGIN" not in clean_web
            and len(launched_web_cmds) == 1
            and "web-login" in launched_web_cmds[0]
            and "https://sipub.sz.gov.cn/hspms/LoginPage" in launched_web_cmds[0]
            and "--allow-web-takeover" in launched_web_cmds[0]
            and web_marked is True
            and web_resumed is not None
            and web_resumed.get("channel") == "sz_medicare",
            f"logins={web_logins} cmds={launched_web_cmds} resumed={web_resumed}",
        )

        # 23. Portal landing page with search bar + footer QR + top login link classifies as sso_redirect (not fake qr login)
        class _FakePortalHomePage:
            url = "https://www.gdzwfw.gov.cn/"

            def inner_text(self, sel: str = "body") -> str:
                return "广东政务服务网 首页 公告：系统已升级支持统一身份认证密码登录 关注微信公众号"

            def locator(self, sel: str):
                if sel == "a:text-is('登录'):visible":
                    return _FakeLocator(count=1)
                if "qr" in sel.lower():
                    return _Fake12315Elem(
                        box={"x": 980, "y": 860, "width": 100, "height": 100},
                        meta={
                            "tag": "img",
                            "src": "/static/footer-qr-wechat.png",
                            "alt": "关注公众号",
                            "title": "",
                            "id": "",
                            "cls": "qr-footer",
                            "parent_cls": "footer",
                            "in_footer": True,
                            "complete": True,
                        },
                    )
                if sel == "input[type='text']:visible":
                    return _FakeLocator(count=1)
                return _FakeLocator(count=0)

        recon_home = aph.inspect_login_page_with_ai(_FakePortalHomePage(), channel="gd_zwfw_home", store_path=login_sel_store)
        check(
            "AUTH-23 门户首页含搜索框/页脚二维码/公告文案时精准识别为sso_redirect不误判扫码表单",
            recon_home.get("state") == "sso_redirect"
            and recon_home["selectors"].get("sso_entry") == "a:text-is('登录'):visible"
            and "account_input" not in recon_home["selectors"],
            f"state={recon_home.get('state')} sels={recon_home.get('selectors')}",
        )

        # 24. SSO click auto-dismisses blocking promo overlay and switches to newly opened target=_blank tab
        class _FakeSsoTab:
            def __init__(self, url: str) -> None:
                self.url = url
                self.waited = False

            def wait_for_load_state(self, state: str, timeout: int = 10000) -> None:
                self.waited = True

            def wait_for_timeout(self, ms: int) -> None:
                return

        class _FakeBlockedHome:
            def __init__(self, ctx_ref) -> None:
                self.url = "https://www.gdzwfw.gov.cn/"
                self.ctx = ctx_ref
                self.overlay_open = True
                self.overlay_closed = False

            def wait_for_timeout(self, ms: int) -> None:
                return

            def locator(self, sel: str):
                if ".activity-modal-wrap .close:visible" == sel:
                    def _close():
                        self.overlay_open = False
                        self.overlay_closed = True

                    return _FakeLocator(count=1 if self.overlay_open else 0, on_click=_close)
                if sel == "a:has-text('登录账号'):visible":
                    def _click_entry():
                        if self.overlay_open:
                            raise RuntimeError("activity-modal-wrap intercepts pointer events")
                        self.ctx.pages.append(_FakeSsoTab("https://tyrz.gd.gov.cn/tif/sso/login"))

                    return _FakeLocator(count=1, on_click=_click_entry)
                return _FakeLocator(count=0)

        class _FakeTabCtx:
            def __init__(self) -> None:
                self.pages: list = []

        tctx = _FakeTabCtx()
        home_tab = _FakeBlockedHome(tctx)
        tctx.pages.append(home_tab)
        followed_page = pl._click_sso_entry_and_follow(tctx, home_tab, "a:has-text('登录账号'):visible")
        check(
            "AUTH-24 点击SSO登录入口被宣传弹窗遮挡时自动关窗重试，并自动切换到target=_blank新标签页",
            home_tab.overlay_closed is True
            and followed_page is not home_tab
            and followed_page.url == "https://tyrz.gd.gov.cn/tif/sso/login",
            f"closed={home_tab.overlay_closed} url={getattr(followed_page, 'url', '')}",
        )

        # 25. Every registered adapter's login_takeover accepts allow_web_takeover (prevents PetitionAdapter TypeError)
        import inspect

        bad_takeover_sigs: list[str] = []
        for ch_key in ("womail", "court_online", "petition", "12315", "gd_ysqgk", "web_portal"):
            ad_obj = ca.get_adapter(ch_key, approval_store=wp_store)
            sig = inspect.signature(ad_obj.login_takeover)
            if "allow_web_takeover" not in sig.parameters:
                bad_takeover_sigs.append(ch_key)
        check(
            "AUTH-25 全部渠道适配器login_takeover签名统一支持allow_web_takeover参数(防信访TypeError)",
            bad_takeover_sigs == [],
            f"missing={bad_takeover_sigs}",
        )

        # 26. Static hygiene: adapters use profile_lock & no raw data:image first-match captcha traps remain
        lock_violations: list[str] = []
        for rel in (
            "scripts/adapters/petition.py",
            "scripts/adapters/gd_ysqgk.py",
            "scripts/adapters/womail.py",
            "scripts/adapters/consumer12315.py",
            "scripts/portal_query.py",
        ):
            src_txt = (repo_root / rel).read_text(encoding="utf-8")
            lpc_cnt = src_txt.count("launch_persistent_context(")
            plk_cnt = src_txt.count("profile_lock(")
            if lpc_cnt > plk_cnt:
                lock_violations.append(f"{rel}:{plk_cnt}/{lpc_cnt}")
        raw_cap_violations: list[str] = []
        for rel in (
            "scripts/adapters/gd_ysqgk.py",
            "scripts/adapters/womail.py",
            "scripts/adapters/consumer12315.py",
            "scripts/adapters/court_online.py",
        ):
            src_txt = (repo_root / rel).read_text(encoding="utf-8")
            if 'locator("img[src^=\'data:image/\']:visible").first' in src_txt or "img[src^='data:image/']:visible, img[src*='captcha'" in src_txt:
                raw_cap_violations.append(rel)
        check(
            "AUTH-26 全渠道Chromium启动均受profile_lock保护且已消除裸data:image验证码误抓隐患",
            lock_violations == [] and raw_cap_violations == [],
            f"lock={lock_violations} raw_cap={raw_cap_violations}",
        )

        # 27. wait_bridge_idle drains WAITING_LOGIN resume & web-login; load_dotenv_file preserves shell metachars
        import io_utils
        import wait_bridge_idle as wbi

        wbi_state = tmp / "wbi_state.json"
        wbi_chl = tmp / "wbi_chl.json"
        wbi_resume = tmp / "wbi_resume.json"
        bridge.save_post_login_resume("web:sz_medicare|https://sipub.sz.gov.cn/hspms/", "查报销", resume_file=wbi_resume)
        busy_resume, busy_reason = wbi.is_bridge_busy(
            state_file=wbi_state,
            challenge_file=wbi_chl,
            resume_file=wbi_resume,
            check_commit_proc=False,
        )
        wbi_src = (repo_root / "scripts/wait_bridge_idle.py").read_text(encoding="utf-8")
        dotenv_p = tmp / "test.env"
        dotenv_p.write_text("SAFE_KEY=abc&def#123;xyz\nQUOTED='val#2'\n# comment\n", encoding="utf-8")
        parsed_env = io_utils.load_dotenv_file(dotenv_p)
        check(
            "AUTH-27 wait_bridge_idle覆盖WAITING_LOGIN与web-login排空，且load_dotenv_file完整保留特殊字符密码",
            busy_resume is True
            and "waiting_login_resume:sz_medicare" in busy_reason
            and "web-login" in wbi_src
            and parsed_env.get("SAFE_KEY") == "abc&def#123;xyz"
            and parsed_env.get("QUOTED") == "val#2",
            f"busy=({busy_resume},{busy_reason}) env={parsed_env}",
        )

        # 28. _launch_login_takeover blocks concurrent second login while an AuthChallenge is active
        chl_guard = ac.AuthChallengeStore(tmp / "chl_guard")
        chl_guard.create_challenge(channel="12315", kind="captcha", ttl_seconds=120)
        guard_cmds: list[list[str]] = []
        guard_notices: list[str] = []
        blocked_res = bridge._launch_login_takeover(
            "court_online",
            tmp,
            exec_fn=lambda cmd, cwd: guard_cmds.append(cmd),
            challenge_store=chl_guard,
            notify_fn=lambda m: guard_notices.append(m),
        )
        chl_guard.clear()
        allowed_res = bridge._launch_login_takeover(
            "court_online",
            tmp,
            exec_fn=lambda cmd, cwd: guard_cmds.append(cmd),
            challenge_store=chl_guard,
            notify_fn=lambda m: guard_notices.append(m),
        )
        check(
            "AUTH-28 存在活跃登录验证时_launch_login_takeover防并发重入不覆盖active.json，清除后正常放行",
            blocked_res is False
            and allowed_res is True
            and len(guard_cmds) == 1
            and any("12315" in m for m in guard_notices),
            f"blocked={blocked_res} allowed={allowed_res} cmds={len(guard_cmds)} notices={guard_notices}",
        )

        # 29. deadline_watch.fetch_12315_alerts detects status changes silently, persists cursor & renders notification
        import deadline_watch as dw

        c15_cursor = tmp / "c15_cursor.json"
        c15_state: dict = {"auth_expired": {}, "reauth_backoff": {}}

        class _Fake12315WatchAdapter:
            def __init__(self, cases: list[dict]) -> None:
                self._cases = cases

            def fetch_cases(self, *, limit: int = 30) -> dict:
                return {"ok": True, "status": "AUTH_OK", "channel": "12315", "count": len(self._cases), "cases": self._cases}

        dw.fetch_12315_alerts(
            cursor_file=c15_cursor,
            dry_run=False,
            adapter=_Fake12315WatchAdapter(
                [{"case_no": "DEMO123150000001", "kind": "report", "enterprise": "示例酒店A", "status": "核查中"}]
            ),
            notify_state=c15_state,
        )
        c15_alerts, c15_cnt, _ = dw.fetch_12315_alerts(
            cursor_file=c15_cursor,
            dry_run=False,
            adapter=_Fake12315WatchAdapter(
                [{"case_no": "DEMO123150000001", "kind": "report", "enterprise": "示例酒店A", "status": "已立案", "reply_summary": "已决定立案调查"}]
            ),
            notify_state=c15_state,
        )
        c15_dup, _, _ = dw.fetch_12315_alerts(
            cursor_file=c15_cursor,
            dry_run=False,
            adapter=_Fake12315WatchAdapter(
                [{"case_no": "DEMO123150000001", "kind": "report", "enterprise": "示例酒店A", "status": "已立案", "reply_summary": "已决定立案调查"}]
            ),
            notify_state=c15_state,
        )
        c15_msg = dw.build_notification(
            deadlines=[],
            bounces=[],
            replies=[],
            consumer12315_alerts=c15_alerts,
            weekly=False,
        )
        check(
            "AUTH-29 deadline_watch接入12315静音定时盯办(捕获已立案变更/二次去重静音/生成通知段落)",
            c15_cnt == 1
            and len(c15_alerts) == 1
            and c15_dup == []
            and c15_msg is not None
            and "12315" not in c15_msg
            and "已立案" in c15_msg,
            f"alerts={c15_alerts} dup={c15_dup}",
        )

        # 30. portal_smoke_check evaluates public DOM contracts & catches footer-badge regression
        import portal_smoke_check as psc

        smoke_ok = psc.evaluate_site_contract(
            "12315",
            {
                "state": "login_form",
                "selectors": {"account_input": "a", "password_input": "p", "captcha_input": "c", "submit_btn": "s"},
                "cimg_found": True,
                "cimg_meta": {"id": "cimg", "in_footer": False},
            },
        )
        smoke_bad = psc.evaluate_site_contract(
            "12315",
            {
                "state": "login_form",
                "selectors": {"account_input": "a", "password_input": "p", "captcha_input": "c", "submit_btn": "s"},
                "cimg_found": True,
                "cimg_meta": {"id": "", "in_footer": True},
            },
        )
        deploy_sh_txt = (repo_root / "scripts/deploy_workspace.sh").read_text(encoding="utf-8")
        check(
            "AUTH-30 portal_smoke_check公开DOM契约验收放行正常12315、拦截页脚红标回归并已接入deploy_workspace.sh",
            smoke_ok.get("ok") is True
            and smoke_bad.get("ok") is False
            and "cimg_matched_footer_badge" in (smoke_bad.get("errors") or [])
            and "portal_smoke_check.py" in deploy_sh_txt,
            f"ok={smoke_ok.get('ok')} bad_errs={smoke_bad.get('errors')}",
        )

        # 31. deadline-watch runs in autonomous SMS lease mode and fetch_12315_alerts auto-reauth has no NameError
        dw_svc_txt = (repo_root / "deploy/deadline-watch.service").read_text(encoding="utf-8")

        class _Fake12315AuthRequiredAdapter:
            def __init__(self) -> None:
                self.reauth_calls = 0

            def fetch_cases(self, limit: int = 30) -> dict[str, object]:
                return {"ok": False, "status": "AUTH_REQUIRED", "cases": []}

            def authenticate_with_password(self, allow_human_fallback: bool = False) -> dict[str, object]:
                self.reauth_calls += 1
                return {"status": "AUTH_REQUIRED"}

        fake_12315_auth = _Fake12315AuthRequiredAdapter()
        with mock.patch.dict(os.environ, P12315_USER="demo", P12315_PWD="demo"):
            dw_notify_state: dict[str, object] = {}
            dw.fetch_12315_alerts(
                cursor_file=tmp / "12315_reauth_cursor.json",
                dry_run=False,
                adapter=fake_12315_auth,  # type: ignore[arg-type]
                notify_state=dw_notify_state,
                auto_reauth=True,
            )
            dw.fetch_12315_alerts(
                cursor_file=tmp / "12315_reauth_cursor.json",
                dry_run=False,
                adapter=fake_12315_auth,  # type: ignore[arg-type]
                notify_state=dw_notify_state,
                auto_reauth=True,
            )

        check(
            "AUTH-31 deadline-watch开启后台自主短信租约且12315自动重登遵守退避无NameError",
            "Environment=ADVISOR_AUTONOMOUS_MODE=1" in dw_svc_txt
            and fake_12315_auth.reauth_calls == 1,
            f"reauth_calls={fake_12315_auth.reauth_calls}",
        )

        # 32. Petition autonomous commit auto-reauths expired session & GD SSO passes autonomous=auto_flag to silent_sms_lease
        pet_src = (repo_root / "scripts/adapters/petition.py").read_text(encoding="utf-8")
        dw_svc_txt32 = (repo_root / "deploy/deadline-watch.service").read_text(encoding="utf-8")
        pet_reauth_adapter = ca.PetitionAdapter(
            approval_store=aps.ApprovalStore(tmp / "pet_reauth_approvals"),
            session_mgr=sm.SessionManager(tmp / "pet_reauth_sessions"),
            challenge_store=ac.AuthChallengeStore(tmp / "pet_reauth_challenges"),
            region="guangdong",
        )
        pet_reauth_adapter.sessions.write_metadata(
            pet_reauth_adapter.session_key,
            status="AUTH_REQUIRED",
            auth_method="expired",
            note="expired",
        )
        reauth_events: list[str] = []
        fill_calls: list[dict[str, object]] = []

        def _fake_pet_reauth() -> bool:
            reauth_events.append("reauth")
            pet_reauth_adapter.sessions.write_metadata(
                pet_reauth_adapter.session_key,
                status="AUTH_OK",
                auth_method="autonomous_sms",
                note="ok",
            )
            return True

        def _fake_fill(payload: dict[str, object], do_submit: bool = False) -> dict[str, object]:
            fill_calls.append({"do_submit": do_submit, "has_body": bool(payload.get("body_text") or payload.get("body"))})
            return {"confirmed": True, "receipt_no": "GD-AUTO-20261221"}

        with mock.patch.dict(os.environ, {"ADVISOR_AUTONOMOUS_MODE": "1"}, clear=False):
            with mock.patch.object(pet_reauth_adapter, "_attempt_autonomous_reauth", side_effect=_fake_pet_reauth):
                with mock.patch.object(pet_reauth_adapter, "_fill_guangdong_petition_form", side_effect=_fake_fill):
                    pet_commit_rcpt = pet_reauth_adapter._commit_live_petition_submission(
                        {"region": "guangdong", "target_organ": "广东省信访局", "summary": "监督", "body": "正文内容"}
                    )
        check(
            "AUTH-32 广东信访自主提交遇过期先静默续登并向silent_sms_lease透传autonomous且兼容body字段",
            "Environment=ADVISOR_AUTONOMOUS_MODE=1" in dw_svc_txt32
            and petition_form({"body": "正文内容"})["body"] == "正文内容"
            and reauth_events == ["reauth"]
            and len(fill_calls) == 1
            and pet_commit_rcpt.get("receipt_no") == "GD-AUTO-20261221",
            f"reauth={reauth_events} rcpt={pet_commit_rcpt}",
        )

        # 33. Consumer12315Adapter autonomous commit attempts silent password re-auth when session expired
        c12315_reauth_adapter = ca.Consumer12315Adapter(
            approval_store=aps.ApprovalStore(tmp / "c12315_reauth_approvals"),
            session_mgr=sm.SessionManager(tmp / "c12315_reauth_sessions"),
            challenge_store=ac.AuthChallengeStore(tmp / "c12315_reauth_challenges"),
        )
        c12315_reauth_calls: list[bool] = []
        spec_12315 = tmp / "spec_12315.json"
        spec_12315.write_text(json.dumps({"url": "https://www.12315.cn/"}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"ADVISOR_AUTONOMOUS_MODE": "1", "P12315_USER": "demo", "P12315_PWD": "demo"}, clear=False):
            with mock.patch.object(c12315_reauth_adapter, "check_session", return_value={"status": "AUTH_REQUIRED"}):
                with mock.patch.object(
                    c12315_reauth_adapter,
                    "authenticate_with_password",
                    side_effect=lambda allow_human_fallback=False: c12315_reauth_calls.append(allow_human_fallback) or {"status": "AUTH_OK"},
                ):
                    with mock.patch.object(
                        sm,
                        "run_prefill_auto_submit",
                        return_value={"ok": True, "completed_by": "receipt_keyword:12315-AUTO-01", "final_url": "https://www.12315.cn/done"},
                    ):
                        c12315_rcpt = c12315_reauth_adapter._commit_live_12315_submission(
                            {"prefill_spec_json": str(spec_12315)}
                        )
        check(
            "AUTH-33 12315自主提交遇会话过期先静默账密续登再提交",
            c12315_reauth_calls == [False]
            and c12315_rcpt.get("confirmed") is True
            and c12315_rcpt.get("receipt_no") == "12315-AUTO-01",
            f"calls={c12315_reauth_calls} rcpt={c12315_rcpt}",
        )

        # 34. 12315 uses real /cuser/portal/ SPA shell and parses listCase pageSet/CLZT/MDSENAME fields
        from adapters.consumer12315 import DEFAULT_12315_MY_CASES_URL, parse_12315_list_case_payload

        parsed_12315 = parse_12315_list_case_payload(
            {
                "maxCount": 2,
                "pageSet": [
                    {
                        "ID": "DEMO123150000001",
                        "MDSENAME": "示例无证含早酒店",
                        "CLZT": "0",
                        "TSRQ": "2026-12-20",
                        "INVOPT": "正在核查",
                    },
                    {
                        "ID": "DEMO123150000002",
                        "MDSENAME": "示例立案商户",
                        "CLZT": "4",
                        "TSRQ": "2026-12-19",
                        "INVOPT": "已决定立案调查",
                    },
                ],
            },
            default_kind="report",
            resp_url="https://www.12315.cn/cuser/portal/listCase",
        )
        check(
            "AUTH-34 12315使用真实/cuser/portal/入口并精准解析listCase的pageSet与CLZT状态码",
            DEFAULT_12315_MY_CASES_URL == "https://www.12315.cn/cuser/portal/"
            and len(parsed_12315) == 2
            and parsed_12315[0]["kind"] == "report"
            and parsed_12315[0]["status"] == "处理中"
            and parsed_12315[1]["status"] == "已立案"
            and parsed_12315[1]["enterprise"] == "示例立案商户",
            f"url={DEFAULT_12315_MY_CASES_URL} parsed={parsed_12315}",
        )

        # 36. Hotline12345Adapter autonomous silent GD SSO reauth (real_name only; anonymous strictly blocked)
        h12345 = ca.Hotline12345Adapter(
            approval_store=aps.ApprovalStore(tmp / "h12345_approvals"),
            session_mgr=sm.SessionManager(tmp / "h12345_sessions"),
            challenge_store=ac.AuthChallengeStore(tmp / "h12345_challenges"),
            region="guangdong",
        )
        h12345_calls: list[bool] = []

        def _fake_h12345_sso(*args: object, allow_human_fallback: bool = True, **kwargs: object) -> dict[str, object]:
            h12345_calls.append(allow_human_fallback)
            return h12345.sessions.write_metadata(
                h12345.session_key,
                status="AUTH_OK",
                auth_method="guangdong_unified_sso",
                note="ok",
            )

        with mock.patch.dict(
            os.environ,
            {"ADVISOR_AUTONOMOUS_MODE": "1", "GD_SSO_USER": "demo", "GD_SSO_PWD": "demo"},
            clear=False,
        ):
            with mock.patch.object(h12345, "authenticate_with_guangdong_sso", side_effect=_fake_h12345_sso):
                anon_reauth = h12345._attempt_autonomous_reauth({"anonymous": True, "identity_mode": "anonymous"})
                real_reauth = h12345._attempt_autonomous_reauth({"anonymous": False, "identity_mode": "real_name"})
        h_sms_cfg = sr.CHANNEL_SMS_DEFAULTS.get("hotline12345") or {}
        check(
            "AUTH-36 12345实名自主模式静默续登复用guangdong-sso-auth且匿名模式严禁续登",
            anon_reauth is False
            and real_reauth is True
            and h12345_calls == [False]
            and h_sms_cfg.get("preset") == "guangdong-sso-auth",
            f"anon={anon_reauth} real={real_reauth} calls={h12345_calls} cfg={h_sms_cfg}",
        )

        # 37. 12315 silent mode allows 2 captcha attempts & every silent_sms_lease call site has SmsRelayError/Exception fallback
        import channel_login
        lease_files = [
            repo_root / "scripts/quick_login.py",
            repo_root / "scripts/adapters/petition.py",
            repo_root / "scripts/adapters/womail.py",
            repo_root / "scripts/adapters/gd_ysqgk.py",
            repo_root / "scripts/adapters/hotline12345.py",
            repo_root / "scripts/portal_login.py",
        ]
        unguarded_leases: list[str] = []
        for lf in lease_files:
            txt = lf.read_text(encoding="utf-8")
            for idx, line in enumerate(txt.splitlines(), 1):
                if "sr.silent_sms_lease(" in line:
                    window = "\n".join(txt.splitlines()[max(0, idx - 6) : idx + 12])
                    if "SmsRelayError" not in window and "except Exception" not in window:
                        unguarded_leases.append(f"{lf.name}:{idx}")
        check(
            "AUTH-37 12315静默模式允许2次图形码重试且全仓所有silent_sms_lease均具备异常降级保护",
            channel_login.attempts("12315", False).limit == 2 and unguarded_leases == [],
            f"unguarded={unguarded_leases}",
        )

        # 38. 12315 listCase repairs WHATWG windows-1252/ISO-8859-1 decoded UTF-8 mojibake losslessly
        from adapters.consumer12315 import repair_windows1252_utf8_mojibake

        def _make_win1252_mojibake(s: str) -> str:
            raw = s.encode("utf-8")
            return "".join(chr(b) if b in (0x81, 0x8D, 0x8F, 0x90, 0x9D) else bytes([b]).decode("cp1252") for b in raw)

        orig_ent = "示例酒店自助餐饮服务（住宿）"
        orig_rep = "经核查，证据不足，依法决定不予立案。"
        garbled_ent = _make_win1252_mojibake(orig_ent)
        garbled_rep = _make_win1252_mojibake(orig_rep)
        parsed_moji = parse_12315_list_case_payload(
            {
                "pageSet": [
                    {
                        "ID": "DEMO123150000099",
                        "MDSENAME": garbled_ent,
                        "CLZT": "9",
                        "TSRQ": "2026-12-24",
                        "INVOPT": garbled_rep,
                    }
                ]
            },
            default_kind="report",
            resp_url="https://www.12315.cn/cuser/portal/listCase",
        )
        check(
            "AUTH-38 12315自动无损还原WHATWG windows-1252乱码为标准中文且对正常文本幂等",
            len(parsed_moji) == 1
            and parsed_moji[0]["enterprise"] == orig_ent
            and parsed_moji[0]["reply_summary"] == orig_rep
            and repair_windows1252_utf8_mojibake("正常中文ABC123") == "正常中文ABC123"
            and repair_windows1252_utf8_mojibake("Plain ASCII 123") == "Plain ASCII 123",
            f"parsed={parsed_moji}",
        )

        # 39. WoMail check_session exposes expired Webmail even when SMTP passes, clears womail backoff on AUTH_OK, and uses auto_flag=True + finally clear
        wm39_sessions = sm.SessionManager(tmp / "sessions_39")
        wm39_ad = ca.WoMailAdapter(session_mgr=wm39_sessions)

        class _FakeSmtpOk:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def login(self, u, p):
                return (235, b"ok")

        ns39_path = tmp / "notify_state_39.json"
        ns39_path.write_text(
            json.dumps({"reauth_backoff": {"womail": {"consecutive_failures": 1, "cooldown_until": 9999999999}}}),
            encoding="utf-8",
        )
        with mock.patch.dict(
            os.environ,
            {
                "WOMAIL_SMTP_USER": "demo@wo.cn",
                "WOMAIL_SMTP_AUTH_CODE": "auth-demo",
                "WOMAIL_SEND_MODE": "auto",
                "DEADLINE_NOTIFY_STATE_FILE": str(ns39_path),
            },
            clear=False,
        ):
            with mock.patch("smtplib.SMTP_SSL", _FakeSmtpOk):
                with mock.patch.object(
                    wm39_ad,
                    "_check_webmail_session",
                    return_value={"channel": "womail", "status": "AUTH_REQUIRED", "note": "expired"},
                ):
                    st39_exp = wm39_ad.check_session()
                with mock.patch.object(
                    wm39_ad,
                    "_check_webmail_session",
                    return_value={"channel": "womail", "status": "AUTH_OK", "note": "ok"},
                ):
                    st39_ok = wm39_ad.check_session()
        ns39_after = json.loads(ns39_path.read_text(encoding="utf-8"))
        wo_src39 = (repo_root / "scripts/adapters/womail.py").read_text(encoding="utf-8")
        dw_src39 = (repo_root / "scripts/deadline_watch.py").read_text(encoding="utf-8")
        check(
            "AUTH-39 沃邮箱check_session不再被SMTP假绿掩盖网页过期、AUTH_OK清零backoff且账密/短信登录启用短租约自动读码与finally清挑战",
            st39_exp.get("status") == "AUTH_REQUIRED"
            and st39_exp.get("auth_method") == "webmail_expired_smtp_ok"
            and st39_exp.get("smtp_ok") is True
            and st39_exp.get("webmail_ok") is False
            and st39_ok.get("status") == "AUTH_OK"
            and st39_ok.get("auth_method") == "smtp_and_webmail"
            and "womail" not in (ns39_after.get("reauth_backoff") or {})
            and wo_src39.count("self.challenges.clear()") >= 2
            and "wm_adapter.authenticate_with_password(allow_human_fallback=False)" in dw_src39,
            f"exp={st39_exp} ok={st39_ok} ns={ns39_after}",
        )

        # 40. WoMail 2FA confirm button supports Coremail input[type=button].u-btn-primary & direct j-authorize-device checkbox
        wo_src40 = (repo_root / "scripts/adapters/womail.py").read_text(encoding="utf-8")
        check(
            "AUTH-40 沃邮箱Coremail二次验证支持<input type=button value=确定>提交、直勾j-authorize-device免验证与倒计时窗口回溯",
            "input[type='button'][value='确定']:visible" in wo_src40
            and "input.u-btn-primary:visible" in wo_src40
            and "input.j-authorize-device[type='checkbox']" in wo_src40
            and "poll_since_ms = max(0, since_ms - 65000)" in wo_src40,
            "womail-2fa-dom-selectors",
        )
        sms_fallback_checks.run(repo_root, check)
        automatic_login_checks.run(tmp, check)

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\nAUTH_FLOWS SUMMARY: {passed}/{len(results)} tests passed")
    if passed != len(results):
        sys.exit(1)


if __name__ == "__main__":
    run_tests()
