"""Focused unit tests for gd_ysqgk silent SMS fallback, config overlays, and native /apply submission."""
from __future__ import annotations

import json
import os
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

_SAMPLE_JPG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


def _sample_apply_payload(img_path: Path, *, description: str | None = None) -> dict:
    return {
        "target_organ": "广州市公安局",
        "summary": "申请公开承办12345工单留痕归档工作规范",
        "field_values": {
            "name": "张三",
            "idcard": "44010119900101001X",
            "postcode": "510000",
            "address": "广东省广州市越秀区示例路1号",
            "phone": "13800138000",
            "email": "sample@example.com",
            "information_name": "广州市公安局承办12345工单留痕归档工作规范",
            "description": description if description is not None else "申请公开现行有效的工单答复留痕与证明材料归档规范文件。",
        },
        "upload_map": {"attachment_files": [str(img_path)]},
    }


def _make_native_fake_page(after_url: str, after_body: str, server_errs: list[str] | None = None):
    listeners: dict = {}
    filled: dict = {}
    uploaded: list = []
    clicked: list = []
    state = {"confirm_open": False, "submitted": False}
    fake_page = MagicMock()
    fake_page.url = "https://ysqgk.gd.gov.cn/200019/apply?type=1"

    class _Loc:
        def __init__(self, sel: str):
            self.sel = sel
            self.first = self

        def count(self):
            if "#alert-modal:visible" in self.sel:
                return 1 if (state["submitted"] and server_errs) else 0
            if "#confirm-modal:visible" in self.sel:
                return 1 if (state["confirm_open"] and not state["submitted"]) else 0
            return 0 if "#vericode-loading:visible" in self.sel else 1

        def fill(self, val):
            filled[self.sel] = val

        def dispatch_event(self, _ev):
            pass

        def check(self, **_kw):
            pass

        def set_input_files(self, paths):
            uploaded.extend(paths)

        def screenshot(self, path):
            Path(path).write_bytes(b"\x89PNG\r\n\x1a\n")

        def inner_text(self, **_kw):
            return (server_errs or [""])[0]

        def click(self, **_kw):
            clicked.append(self.sel)
            if "#vericode-frame" in self.sel and listeners.get("response"):
                listeners["response"](SimpleNamespace(
                    status=200,
                    url="https://ysqgk.gd.gov.cn/api/wechat/captcha",
                    json=lambda: {"errcode": 0, "errmessage": ""},
                ))
            elif "#submit-btn" in self.sel:
                state["confirm_open"] = True
            elif "#confirm-modal" in self.sel:
                state["submitted"] = True
                fake_page.url = after_url

    fake_page.locator.side_effect = lambda sel: _Loc(sel)
    fake_page.on.side_effect = lambda ev, fn: listeners.__setitem__(ev, fn)
    fake_page.remove_listener.side_effect = lambda ev, fn: listeners.pop(ev, None)
    fake_page.inner_text.side_effect = lambda _sel="body": after_body if state["submitted"] else "政府信息公开申请表"
    fake_page.evaluate.side_effect = lambda _script: list(server_errs or [])
    fake_page.expect_navigation.side_effect = lambda **_kw: nullcontext()
    fake_page.screenshot.side_effect = lambda path, **_kw: Path(path).write_bytes(b"\x89PNG\r\n\x1a\n")
    return fake_page, filled, uploaded, clicked


def _check_quick_lease_fallback(check, mgr):
    import quick_login
    import sms_relay
    from adapters.gd_ysqgk import GdYsqgkAdapter

    ysq = GdYsqgkAdapter(session_mgr=mgr)
    ql_site = SimpleNamespace(
        channel="gd_ysqgk",
        env={"PUSHPLUS_RELAY_INBOX_URL": "https://relay.example.invalid/inbox", "PUSHPLUS_RELAY_INBOX_TOKEN": "tok"},
        saved=("", "", "13800138000"),
    )
    ql_run = quick_login.Quick(ysq, ql_site)
    hold_events = []

    class _FakeHold:
        def __init__(self, words, env=None):
            hold_events.append(("acquire", tuple(words)))
            self.lease = "hold-1"

        def end(self, read):
            hold_events.append(("release", read))

    with patch.object(sms_relay, "is_sms_relay_configured", return_value=True), \
         patch.object(sms_relay, "silent_sms_lease", side_effect=sms_relay.SmsRelayError("HTTP 400")), \
         patch.object(sms_relay, "Hold", _FakeHold):
        with ql_run.lease("unsupported-preset"):
            leased_during = ql_run.leased
    check(
        "Quick.lease falls back to Hold(words) when named preset fails with SmsRelayError",
        leased_during and len(hold_events) == 2 and hold_events[0][0] == "acquire"
        and "信息公开" in hold_events[0][1] and hold_events[1] == ("release", True),
        (leased_during, hold_events),
    )


def _check_native_apply_outcomes(check, root: Path, mgr):
    import sms_relay
    from adapters.gd_ysqgk import GdYsqgkAdapter

    ysq = GdYsqgkAdapter(session_mgr=mgr)
    sample_jpg = root / "id_proof_sample.jpg"
    sample_jpg.write_bytes(_SAMPLE_JPG_BYTES)

    def _run_case(after_url: str, after_body: str, server_errs: list[str] | None = None):
        fake_page, filled, uploaded, clicked = _make_native_fake_page(after_url, after_body, server_errs)
        env = {"PUSHPLUS_RELAY_INBOX_URL": "https://relay.example.invalid/inbox", "PUSHPLUS_RELAY_INBOX_TOKEN": "tok"}
        with patch.object(sms_relay, "is_sms_relay_configured", return_value=True), \
             patch.object(sms_relay, "silent_sms_lease", return_value=nullcontext({"skipped": False})), \
             patch.object(sms_relay, "poll_sms_otp", return_value="889900"), \
             patch("adapters.base.resolve_captcha_code", return_value=("AB12", "ocr")):
            res = ysq._submit_native_ysqgk_apply_form(
                fake_page,
                approval_id="apr_test_ysqgk",
                payload=_sample_apply_payload(sample_jpg),
                target_url="https://ysqgk.gd.gov.cn/200019/apply?type=1",
                env=env,
            )
        return res, filled, uploaded, clicked

    res_ok, filled_ok, uploaded_ok, clicked_ok = _run_case(
        "https://ysqgk.gd.gov.cn/200019/success",
        "申请提交成功！您的查询编号：YSQ202701020001",
    )
    res_err, _, _, _ = _run_case(
        "https://ysqgk.gd.gov.cn/200019/apply?type=1",
        "政府信息公开申请表 短信验证码错误",
        server_errs=["短信验证码错误"],
    )
    res_unk, _, _, _ = _run_case("https://ysqgk.gd.gov.cn/200019/done", "系统页面加载中")
    check(
        "gd_ysqgk native apply verifies receipt, rejects server error as NEEDS_USER_INPUT, and fails closed on ambiguous page",
        res_ok.get("ok") and res_ok.get("confirmed") and res_ok.get("receipt_no") == "YSQ202701020001"
        and filled_ok.get("#code") == "889900" and len(uploaded_ok) == 1
        and any("#confirm-modal" in c for c in clicked_ok)
        and res_err.get("status") == "NEEDS_USER_INPUT" and res_err.get("not_submitted") is True
        and res_unk.get("status") == "SUBMISSION_UNKNOWN" and not res_unk.get("confirmed"),
        (res_ok, res_err, res_unk),
    )


def _expect_adapter_error(fn) -> str:
    from adapters.base import AdapterError

    try:
        fn()
    except AdapterError as exc:
        return str(exc)
    return ""


def _check_config_overlays(check, root: Path, mgr):
    from adapters import gd_ysqgk
    from adapters.gd_ysqgk import GdYsqgkAdapter

    ysq = GdYsqgkAdapter(session_mgr=mgr)
    custom_dir = root / "ysqgk_custom_overlay"
    custom_dir.mkdir(parents=True, exist_ok=True)
    (custom_dir / "channels.local.json").write_text(
        json.dumps({"channels": {"gd_ysqgk": {"unit_ids": {"深圳市政务服务和数据管理局": "755001"}}}}, ensure_ascii=False),
        encoding="utf-8",
    )
    env_overlay = {
        "LEGAL_ADVISOR_CUSTOM_DIR": str(custom_dir),
        "GD_YSQGK_UNIT_MAP_JSON": json.dumps({"佛山市公安局": "757019"}, ensure_ascii=False),
    }
    with patch.dict(os.environ, env_overlay):
        u_overlay = ysq._resolve_portal_url({"portal_mode": "apply", "target_organ": "深圳市政务服务和数据管理局"})
        u_env_map = ysq._resolve_portal_url({"portal_mode": "apply", "target_organ": "佛山市公安局"})
    form_url = gd_ysqgk._to_apply_form_url("https://ysqgk.gd.gov.cn/200019/index")
    check(
        "gd_ysqgk supports config overlays, env JSON unit_ids, and /apply?type=1 URL resolution",
        u_overlay == "https://ysqgk.gd.gov.cn/755001/index"
        and u_env_map == "https://ysqgk.gd.gov.cn/757019/index"
        and form_url == "https://ysqgk.gd.gov.cn/200019/apply?type=1",
        (u_overlay, u_env_map, form_url),
    )


def _check_prepare_guards(check, root: Path, mgr):
    import approval_store as aps_mod
    from adapters import gd_ysqgk
    from adapters.gd_ysqgk import GdYsqgkAdapter

    cases_tmp = root / "ysqgk_cases"
    tpl_dir = cases_tmp / "通用模板"
    tpl_dir.mkdir(parents=True, exist_ok=True)
    (tpl_dir / "申请人身份证明材料.jpg").write_bytes(_SAMPLE_JPG_BYTES)
    app_imgs = []
    for idx in range(6):
        p = cases_tmp / f"attach_{idx}.jpg"
        p.write_bytes(_SAMPLE_JPG_BYTES)
        app_imgs.append(p)
    ap_store = aps_mod.ApprovalStore(root / "ysqgk_approvals")
    ysq_prep = GdYsqgkAdapter(approval_store=ap_store, session_mgr=mgr)
    with patch.dict(os.environ, {"LEGAL_CASES_DIR": str(cases_tmp)}):
        prep_ok = ysq_prep.prepare({
            "target_organ": "广州市公安局",
            "summary": "申请公开工作规范",
            "description": "依据《中华人民共和国政府信息公开条例》第十条请求公开现行规范。",
            "docs": [str(app_imgs[0])],
        })
        prep_rec = ap_store.get(prep_ok["approval_id"])
        prep_payload = prep_rec.get("payload") or {}
        prep_atts = [Path(x).name for x in (prep_payload.get("attachments") or [])]
        import approval_law as law_mod
        law_bodies = list(law_mod._bodies("gd_ysqgk", prep_payload))
        prep_custom = ysq_prep.prepare(
            {"target_organ": "广州市公安局", "summary": "申请公开现行有效工作规范", "upload_map": {"attachment_files": [str(app_imgs[0])]}}
        )
        custom_umap = (ap_store.get(prep_custom["approval_id"]).get("payload") or {}).get("upload_map") or {}
        commit_imgs, commit_err = gd_ysqgk._prepare_ysqgk_upload_images({"upload_map": {"attachment_files": [str(app_imgs[0])]}}, root / "ysqgk_tmp_out", max_files=5)
        over_imgs, over_err = gd_ysqgk._prepare_ysqgk_upload_images({"upload_map": {"attachment_files": [str(p) for p in app_imgs]}}, root / "ysqgk_tmp_out", max_files=5)
        prep_over_err = _expect_adapter_error(lambda: ysq_prep.prepare({"target_organ": "广州市公安局", "summary": "申请公开现行有效工作规范", "docs": [str(p) for p in app_imgs[:5]]}))
        prep_long_err = _expect_adapter_error(lambda: ysq_prep.prepare({"target_organ": "广州市公安局", "summary": "申请公开现行有效工作规范", "description": "规" * 4001, "docs": [str(app_imgs[0])]}))
        prep_phone_err = _expect_adapter_error(lambda: ysq_prep.prepare({"target_organ": "广州市公安局", "summary": "申请公开现行有效工作规范", "description": "请勿致电 13800138000，请书面答复。", "forbid_phones": ["13800138000"], "docs": [str(app_imgs[0])]}))
        import autonomy_policy as autopol
        pol_t2 = {"enabled": True, "trial_until": "2027-12-31", "channels": ["gd_ysqgk"], "actions": ["info_disclosure_request"], "max_per_day": 8, "allow_brokered_tier2": True}
        rec_bus = dict(prep_rec, payload={**prep_payload, "case_id": "case-demo-1", "action_class": "info_disclosure_request", "identity_mode": "real_name"})
        rec_cust = dict(ap_store.get(prep_custom["approval_id"]), payload={**(ap_store.get(prep_custom["approval_id"]).get("payload") or {}), "case_id": "case-demo-1", "action_class": "info_disclosure_request", "identity_mode": "real_name"})
        with patch.object(autopol, "_active_real_name_case", return_value={"id": "case-demo-1"}):
            ok_bus, why_bus = autopol.evaluate(rec_bus, ap_store, pol_t2)
            ok_cust, why_cust = autopol.evaluate(rec_cust, ap_store, pol_t2)

    res_long = ysq_prep._submit_native_ysqgk_apply_form(
        MagicMock(),
        approval_id="apr_long_body",
        payload=_sample_apply_payload(app_imgs[0], description="规" * 4001),
        target_url="https://ysqgk.gd.gov.cn/200019/apply?type=1",
    )
    ok_checks = [
        prep_atts == ["申请人身份证明材料.jpg"],
        not any(k in prep_payload for k in ("agent_goal", "upload_map", "field_values")),
        any("政府信息公开条例" in b for b in law_bodies),
        [Path(x).name for x in custom_umap.get("identity_proof", [])] == ["申请人身份证明材料.jpg"],
        ok_bus is True,
        ok_cust is False and "自定义网页操作" in why_cust,
        commit_err == "",
        commit_imgs == [str(app_imgs[0])],
        over_imgs == [],
        "超过平台上限" in over_err,
        "超过平台上限" in prep_over_err,
        "超过平台上限" in prep_long_err,
        "硬门禁拦截" in prep_phone_err,
        res_long.get("status") == "NEEDS_USER_INPUT",
        res_long.get("not_submitted") is True,
    ]
    check(
        "gd_ysqgk pins default ID proof cleanly for Tier-2 business payloads while blocking custom execution_fields and invalid inputs",
        all(ok_checks),
        (prep_atts, prep_payload, custom_umap, ok_bus, why_bus, ok_cust, why_cust, commit_imgs, over_err, prep_over_err, prep_long_err, prep_phone_err, res_long),
    )


def _check_recipient_guards(check, root: Path, mgr):
    from adapters.gd_ysqgk import GdYsqgkAdapter

    ysq = GdYsqgkAdapter(session_mgr=mgr)
    sample_jpg = root / "id_proof_guard.jpg"
    sample_jpg.write_bytes(_SAMPLE_JPG_BYTES)
    res_unmapped = ysq._commit_live_ysqgk_submission(
        "apr_unmapped_organ",
        {"target_organ": "深圳市教育局", "summary": "申请公开校历规范"},
    )
    bad_page = MagicMock()
    bad_page.url = "https://ysqgk.gd.gov.cn/200019/apply?type=1"
    bad_loc = MagicMock()
    bad_loc.first = bad_loc
    bad_loc.count.return_value = 1
    bad_loc.input_value.return_value = "200001"
    bad_page.locator.return_value = bad_loc
    res_bad_uid = ysq._submit_native_ysqgk_apply_form(
        bad_page,
        approval_id="apr_bad_uid",
        payload=_sample_apply_payload(sample_jpg),
        target_url="https://ysqgk.gd.gov.cn/200019/apply?type=1",
    )
    check(
        "gd_ysqgk refuses unverified fallback recipient and aborts on mismatched form unit_id",
        res_unmapped.get("status") == "NEEDS_USER_INPUT" and res_unmapped.get("not_submitted") is True
        and "单位编号" in str(res_unmapped.get("note") or "")
        and res_bad_uid.get("status") == "NEEDS_USER_INPUT" and res_bad_uid.get("not_submitted") is True
        and "200001" in str(res_bad_uid.get("note") or "") and "200019" in str(res_bad_uid.get("note") or ""),
        (res_unmapped, res_bad_uid),
    )


def _check_response_url_filter(check):
    from adapters.gd_ysqgk import _collect_ysqgk_response, _valid_list
    from adapters.gd_ysqgk_auth import is_ysqgk_list_url

    received: set[str] = set()
    raw_rows: list[dict] = []
    api_state = {"ok": False, "error": "", "count": 0}
    img_cap_resp = SimpleNamespace(
        status=200,
        url="https://ysqgk.gd.gov.cn/api/wechat/img_captcha",
        json=lambda: {"errcode": 0, "data": {"captcha_key": "k1", "captcha_image_content": "abc"}},
    )
    biz_resp = SimpleNamespace(
        status=200,
        url="https://ysqgk.gd.gov.cn/api/wechat/businesses/?phone=13800138000",
        json=lambda: {"errcode": 0, "data": {"total": 1, "data": [{"code": "YSQ202701020001", "full_status": "处理中"}]}},
    )
    _collect_ysqgk_response(img_cap_resp, received=received, raw_rows=raw_rows, api_state=api_state)
    after_cap = (set(received), len(raw_rows))
    _collect_ysqgk_response(biz_resp, received=received, raw_rows=raw_rows, api_state=api_state)
    check(
        "gd_ysqgk ignores img_captcha on ysqgk hostname and validates live businesses list",
        not is_ysqgk_list_url("https://ysqgk.gd.gov.cn/api/wechat/img_captcha")
        and is_ysqgk_list_url("https://ysqgk.gd.gov.cn/api/wechat/businesses/")
        and after_cap == (set(), 0)
        and _valid_list(received, raw_rows)
        and api_state["ok"] is True and api_state["count"] == 1,
        (after_cap, received, raw_rows, api_state),
    )

    from adapters.petition import PetitionAdapter

    def _sz_page(url: str, *, has_auth: bool, show_login: bool = False):
        p = MagicMock()
        p.url = url
        p.evaluate.return_value = has_auth
        p.locator.side_effect = lambda sel: SimpleNamespace(
            count=lambda: 1 if (("登录/注册" in sel and show_login) or ("退出登录" in sel and not show_login)) else 0
        )
        return p

    sz = PetitionAdapter(region="shenzhen")
    check(
        "petition_shenzhen waits out OAuth code callback and validates localStorage + logout marker",
        sz._is_logged_in_page(_sz_page("https://zhxf.sz.gov.cn/dc/mh/?code=abc#/main", has_auth=True)) is False
        and sz._is_logged_in_page(_sz_page("https://zhxf.sz.gov.cn/dc/mh/#/main", has_auth=False)) is False
        and sz._is_logged_in_page(_sz_page("https://zhxf.sz.gov.cn/dc/mh/#/main", has_auth=True, show_login=True)) is False
        and sz._is_logged_in_page(_sz_page("https://zhxf.sz.gov.cn/dc/mh/#/main", has_auth=True)) is True,
    )


def run(check, root):
    import session_manager as sm

    mgr = sm.SessionManager(root / "gd_ysqgk_sessions")
    _check_quick_lease_fallback(check, mgr)
    _check_native_apply_outcomes(check, root, mgr)
    _check_config_overlays(check, root, mgr)
    _check_prepare_guards(check, root, mgr)
    _check_recipient_guards(check, root, mgr)
    _check_response_url_filter(check)
    from submission_review_checks import run as run_submission_review_checks

    run_submission_review_checks(check, root)
