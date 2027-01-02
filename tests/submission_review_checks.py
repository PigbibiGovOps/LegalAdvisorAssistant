"""Unit checks for mandatory pre-submit, live-DOM, and post-submit submission review."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock


def _fake_dom_page(*, url: str, banner: str, hidden_uid: str, fields: dict[str, str]):
    page = MagicMock()
    page.url = url
    page.title.return_value = banner
    page.inner_text.return_value = banner
    vals = {"input[name='unit_id']": hidden_uid, **fields}

    def _loc(selector: str):
        val = vals.get(selector)
        loc = SimpleNamespace(
            count=lambda: 1 if val is not None else 0,
            input_value=lambda timeout=1000: val,
        )
        return SimpleNamespace(first=loc, count=loc.count)

    page.locator.side_effect = _loc
    return page


def _check_pre_submit_target_guards(check, root: Path) -> None:
    import approval_store as aps
    from submission_review import review_pre_submit_target

    bad_uid = review_pre_submit_target(
        "gd_ysqgk",
        {
            "target_organ": "广州市公安局",
            "unit_id": "200043",
            "portal_url": "https://ysqgk.gd.gov.cn/200019/choice",
        },
    )
    bad_url = review_pre_submit_target(
        "gd_ysqgk",
        {
            "target_organ": "广州市公安局",
            "portal_url": "https://ysqgk.gd.gov.cn/200043/choice",
        },
    )
    good = review_pre_submit_target(
        "gd_ysqgk",
        {
            "target_organ": "广州市公安局",
            "unit_id": "200019",
            "portal_url": "https://ysqgk.gd.gov.cn/200019/choice",
            "information_name": "广州市公安局承办12345工单留痕规范",
            "description": "请依法公开广州市公安局承办12345热线工单答复留痕与归档规范。",
        },
    )
    bad_pet = review_pre_submit_target(
        "petition",
        {"region": "440106", "portal_url": "https://ts.gdwsxf.gd.gov.cn/440104/index.html"},
    )
    store = aps.ApprovalStore(root / "review_store_pre")
    blocked_create = False
    try:
        store.create(
            channel="gd_ysqgk",
            target_label="广州市公安局",
            summary="错误单位编号测试",
            payload={"target_organ": "广州市公安局", "unit_id": "200043"},
            gate_report={"passed": True},
        )
    except aps.ApprovalError:
        blocked_create = True
    check(
        "SR-1 pre-submit blocks unit_id/portal_url/petition conflict and blocks ApprovalStore.create",
        not bad_uid["passed"] and not bad_url["passed"] and good["passed"]
        and not bad_pet["passed"] and blocked_create,
        (bad_uid, bad_url, good, bad_pet, blocked_create),
    )


def _check_batch_and_text_swap(check) -> None:
    from submission_review import review_pre_submit_target

    prior = [
        {
            "approval_id": "apr_prior_1",
            "channel": "gd_ysqgk",
            "status": "SUBMITTED",
            "batch_id": "batch_demo_1",
            "payload": {
                "batch_id": "batch_demo_1",
                "case_id": "case_demo_1",
                "target_organ": "广州市政务服务和数据管理局",
            },
        }
    ]
    collision = review_pre_submit_target(
        "gd_ysqgk",
        {
            "batch_id": "batch_demo_1",
            "target_organ": "测试异名机关",
            "unit_id": "200043",
        },
        prior_records=prior,
    )
    same_organ_alias = review_pre_submit_target(
        "gd_ysqgk",
        {
            "batch_id": "batch_demo_1",
            "target_organ": "广州市政数局",
            "unit_id": "200043",
        },
        prior_records=prior,
    )
    distinct_organ = review_pre_submit_target(
        "gd_ysqgk",
        {
            "batch_id": "batch_demo_1",
            "target_organ": "广州市公安局",
            "unit_id": "200019",
        },
        prior_records=prior,
    )
    title_swap = review_pre_submit_target(
        "gd_ysqgk",
        {
            "target_organ": "广州市政务服务和数据管理局",
            "information_name": "广州市公安局承办12345热线工单归档规范",
            "description": "请公开相关制度。",
        },
    )
    salutation_swap = review_pre_submit_target(
        "womail",
        {
            "target_organ": "广州市政务服务和数据管理局",
            "subject": "制度公开",
            "body_text": "致：广州市公安局\n请公开相关文件。",
        },
    )
    parent_gov_ok = review_pre_submit_target(
        "gd_ysqgk",
        {
            "target_organ": "广州市人民政府",
            "information_name": "广州市公安局某项规范性文件备案情况",
            "description": "向市政府申请查阅备案情况，文中提及广州市公安局。",
        },
    )
    check(
        "SR-2 batch same-unit collision and title/salutation organ swap blocked without false positives",
        not collision["passed"] and same_organ_alias["passed"] and distinct_organ["passed"]
        and not title_swap["passed"] and not salutation_swap["passed"] and parent_gov_ok["passed"],
        (collision, same_organ_alias, distinct_organ, title_swap, salutation_swap, parent_gov_ok),
    )


def _check_dom_before_submit(check) -> None:
    from submission_review import verify_ysqgk_dom_before_submit

    payload = {"target_organ": "广州市公安局"}
    form = {
        "information_name": "广州市公安局12345留痕规范",
        "description": "申请公开现行工单答复留痕归档制度。",
        "name": "示例申请人",
    }
    target_url = "https://ysqgk.gd.gov.cn/200019/apply?type=1"
    ok_page = _fake_dom_page(
        url=target_url,
        banner="广州市公安局政府信息依申请公开系统 主办单位：广州市公安局",
        hidden_uid="200019",
        fields={
            "#information_name": form["information_name"],
            "#content": form["description"],
            "#name": form["name"],
        },
    )
    bad_banner_page = _fake_dom_page(
        url=target_url,
        banner="广州市政务服务和数据管理局政府信息依申请公开系统 主办单位：广州市政务服务和数据管理局",
        hidden_uid="200019",
        fields={
            "#information_name": form["information_name"],
            "#content": form["description"],
        },
    )
    truncated_page = _fake_dom_page(
        url=target_url,
        banner="主办单位：广州市公安局",
        hidden_uid="200019",
        fields={
            "#information_name": form["information_name"],
            "#content": "申请公开现行",
        },
    )
    ok_res = verify_ysqgk_dom_before_submit(ok_page, payload, form, target_url)
    bad_banner = verify_ysqgk_dom_before_submit(bad_banner_page, payload, form, target_url)
    bad_field = verify_ysqgk_dom_before_submit(truncated_page, payload, form, target_url)
    from adapters.gd_ysqgk_apply import commit_live_ysqgk_submission

    adapter = SimpleNamespace(
        channel_id="gd_ysqgk",
        _resolve_apply_target=lambda p: ("https://ysqgk.gd.gov.cn/200019/choice", True, "200019"),
    )
    live_blocked = commit_live_ysqgk_submission(
        adapter, "apr_live_check", {"target_organ": "广州市公安局", "unit_id": "200043"},
    )
    check(
        "SR-3 live DOM read-back and live commit gate abort banner, field, or unit drift",
        ok_res["passed"] and "dom_banner_organ_match" in ok_res["checks"]
        and "dom_fields_readback_match" in ok_res["checks"]
        and not bad_banner["passed"] and "广州市政务服务和数据管理局" in str(bad_banner["mismatches"])
        and not bad_field["passed"] and "所需政府信息内容描述" in str(bad_field["mismatches"])
        and live_blocked.get("status") == "NEEDS_USER_INPUT" and live_blocked.get("not_submitted") is True,
        (ok_res, bad_banner, bad_field, live_blocked),
    )


def _check_post_submit_and_alerts(check) -> None:
    import advisor_ops as ao
    from submission_audit import attach_post_submit_review, review_post_submit_receipt

    rec_ga = {"channel": "gd_ysqgk", "payload": {"target_organ": "广州市公安局"}}
    ok_receipt = {
        "ok": True,
        "status": "SUBMITTED",
        "receipt_no": "200019202700000002",
        "portal_url": "https://ysqgk.gd.gov.cn/200019/choice",
    }
    ok_rev = review_post_submit_receipt(
        rec_ga, ok_receipt,
        page_text="主办单位：广州市公安局 申请编号为：200019202700000002",
        live_rows=[{"apply_no": "200019202700000002", "organ": "广州市公安局"}],
    )
    bad_receipt = {
        "ok": True,
        "status": "SUBMITTED",
        "receipt_no": "200043202700000002",
        "portal_url": "https://ysqgk.gd.gov.cn/200043/choice",
    }
    attach_post_submit_review(
        rec_ga, bad_receipt,
        page_text="主办单位：广州市政务服务和数据管理局",
        live_rows=[{"apply_no": "200043202700000002", "organ": "广州市政务服务和数据管理局"}],
    )
    bad_mail = review_post_submit_receipt(
        {"channel": "womail", "payload": {"to": ["a@example.gov.cn"]}},
        {"to": ["b@example.gov.cn"], "verified_in_sent": False},
    )
    ok_cc_mail = review_post_submit_receipt(
        {"channel": "womail", "payload": {"to": ["a@example.gov.cn"], "cc": ["cc@example.gov.cn"]}},
        {"recipients": ["a@example.gov.cn", "cc@example.gov.cn"], "verified_in_sent": True},
    )
    sent_alerts: list[str] = []
    out_bad = ao._handle_auto_sent_notification(
        {"ok": True, "status": "SUBMITTED", "receipt": bad_receipt},
        "gd_ysqgk",
        rec_ga["payload"],
        notify_telegram=True,
        send_text_fn=sent_alerts.append,
    )
    sent_ok: list[str] = []
    out_ok = ao._handle_auto_sent_notification(
        {"ok": True, "status": "SUBMITTED", "receipt": {**ok_receipt, "post_submit_review": ok_rev}},
        "gd_ysqgk",
        rec_ga["payload"],
        notify_telegram=True,
        send_text_fn=sent_ok.append,
    )
    check(
        "SR-4 post-submit receipt checks detect unit/organ/womail drift and trigger urgent alert",
        ok_rev["passed"] and "portal_live_readback_match" in ok_rev["checks"]
        and bad_receipt["post_submit_review"]["passed"] is False and bool(bad_receipt.get("review_warning"))
        and not bad_mail["passed"] and len(bad_mail["mismatches"]) == 2
        and ok_cc_mail["passed"] and "womail_recipients_match" in ok_cc_mail["checks"]
        and out_bad.get("review_alert") is True and out_bad.get("notified_telegram") is True
        and len(sent_alerts) == 1 and "提交后复核发现异常" in sent_alerts[0]
        and not out_ok.get("review_alert") and not sent_ok,
        (ok_rev, bad_receipt, bad_mail, out_bad, sent_alerts),
    )


def _check_verify_cli_and_broker(check, root: Path) -> None:
    import approval_store as aps
    from broker_policy import operation
    from submission_audit import verify_stored_submissions

    store = aps.ApprovalStore(root / "review_store_audit")
    r1 = store.create(
        channel="gd_ysqgk",
        target_label="广州市政务服务和数据管理局",
        summary="12345办结核验规范",
        payload={"case_id": "case_audit_1", "target_organ": "广州市政务服务和数据管理局"},
        gate_report={"passed": True},
    )
    store.approve(r1["approval_id"], confirm_code=store.get(r1["approval_id"])["confirm_code"])
    store.mark_submitted(r1["approval_id"], {
        "receipt_no": "200043202700000001",
        "portal_url": "https://ysqgk.gd.gov.cn/200043/choice",
    })
    r2 = store.create(
        channel="gd_ysqgk",
        target_label="广州市公安局",
        summary="市公安局12345留痕规范",
        payload={"case_id": "case_audit_1", "target_organ": "广州市公安局"},
        gate_report={"passed": True},
    )
    store.approve(r2["approval_id"], confirm_code=store.get(r2["approval_id"])["confirm_code"])
    store.mark_submitted(r2["approval_id"], {
        "receipt_no": "200019202700000002",
        "portal_url": "https://ysqgk.gd.gov.cn/200019/choice",
    })
    ok_audit = verify_stored_submissions(store, recent=5)
    store.mark_submitted(r2["approval_id"], {
        "receipt_no": "200019202700000002",
        "portal_url": "https://ysqgk.gd.gov.cn/200019/choice",
        "post_submit_review": {
            "passed": False,
            "actual_organ": "示例错误机关",
            "mismatches": ["回执页显示受理机关「示例错误机关」，与目标机关「广州市公安局」不一致。"],
        },
    })
    preserved_audit = verify_stored_submissions(store, recent=5)
    store.mark_submitted(r2["approval_id"], {
        "receipt_no": "200043202700000002",
        "portal_url": "https://ysqgk.gd.gov.cn/200043/choice",
    })
    bad_audit = verify_stored_submissions(store, recent=5)
    op = operation("advisor_ops", ["verify-submission", "--recent", "5"])
    check(
        "SR-5 verify-submission audits stored records, preserves stored anomalies, and is broker-allowed",
        ok_audit["ok"] is True and ok_audit["passed_count"] == 2
        and preserved_audit["ok"] is False and preserved_audit["failed_count"] == 1
        and bad_audit["ok"] is False and bad_audit["failed_count"] == 1
        and op.tool == "advisor_ops" and op.argv()[:1] == ["verify-submission"],
        (ok_audit, preserved_audit, bad_audit, op),
    )


def run(check, root: Path) -> None:
    _check_pre_submit_target_guards(check, root)
    _check_batch_and_text_swap(check)
    _check_dom_before_submit(check)
    _check_post_submit_and_alerts(check)
    _check_verify_cli_and_broker(check, root)
