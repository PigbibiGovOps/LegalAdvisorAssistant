"""Plan A execution and shared daily reservation checks."""
import os
from adapters.base import PreSubmissionError
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from autonomy_final_checks import check_final_autonomy
from autonomy_review_checks import check_review_quota
import approval_store as aps
import autonomy_policy as ap
import channel_adapters as ca


def check_authorized_execution(ev_policy, ev_time, base_payload, tmp, check):
    test_policy = {**ev_policy, "channels": ["womail", "12315", "petition", "hotline12345"],
                   "actions": sorted(ap.ALL_ALLOWED_B_ACTIONS), "allowed_recipient_domains": ["gov.cn"],
                   "require_prior_recipient": True, "verified_prior_recipients": ["test@example.gov.cn"]}
    automatic = aps.ApprovalStore(tmp / "checked_execution")
    checked_payloads = {
        "womail": ap.render_payload({**base_payload, "to": ["test@example.gov.cn"]}, test_policy),
        "petition": {"action_class": "evening_petition_dispatch", "target_organ": "示例单位",
                     "summary": "查询办理进度", "body_text": "请告知进度"},
        "hotline12345": {"action_class": "hotline_12345_complaint", "target_subject": "示例单位",
                         "summary": "办理进度", "body_text": "请告知办理进度", "identity_mode": "real_name"},
        "12315": {"action_class": "samr_12315_report", "kind": "report", "target_enterprise": "示例企业",
                  "summary": "举报价格欺诈", "fact_content": "示例商户未明码标价",
                  "enforce_samr_jurisdiction": True, "samr_jurisdiction": {"samr_eligible": False}},
    }
    for channel, payload in checked_payloads.items():
        adapter = ca.get_adapter(channel, approval_store=automatic)
        prepared = adapter.prepare(payload)
        aid = prepared["approval_id"]
        record = automatic.get(aid)
        blocked = []
        for key in ("agent_goal", "field_values", "upload_map", "spec", "prefill_spec", "prefill_spec_json",
                    "steps", "replay_distilled"):
            custom = {**record, "payload": {**record["payload"], key: "custom"}}
            blocked.append(not ap.evaluate(custom, automatic, test_policy, now=ev_time)[0])
        if channel != "womail":
            anonymous = {**record, "payload": {**record["payload"], "identity_mode": "anonymous"}}
            blocked.append(not ap.evaluate(anonymous, automatic, test_policy, now=ev_time)[0])
        seen = []
        def receipt(*args, **kwargs):
            seen.append(kwargs or args[0])
            return {"confirmed": True, "receipt_no": "TEST-100"}

        if channel == "womail":
            commit = lambda aid: adapter.commit(aid, send_fn=receipt)
            method = "_smtp_config"
        elif channel == "petition":
            commit = adapter.commit
            method = "_commit_live_petition_submission"
        else:
            commit = adapter.commit
            method = "_commit_via_web_agent"
        with patch("petition_receipts.baseline", return_value=set()), patch.object(adapter, method, side_effect=receipt), patch.object(
            adapter, "check_session", return_value={"status": "AUTH_OK"}
        ), patch.dict(os.environ, {"LEGAL_LEDGER_PATH": str(tmp / "test_ledger.md")}):
            outcome = ap.maybe_auto_commit(aid, automatic, commit, policy=test_policy, now=ev_time)
        conforms = _matches_business_fields(channel, seen[0], payload, adapter, aid)
        check(f"AUTO-30 {channel}按已核对业务字段提交，自定义执行材料转人工",
              all(blocked) and outcome["ok"] and conforms and automatic.get(aid)["status"] == "SUBMITTED")

    wrong_channel = {**record, "payload": checked_payloads["womail"], "channel": "12315"}
    check("AUTO-31 固定模板限定沃邮箱", not ap.evaluate(wrong_channel, automatic, test_policy, now=ev_time)[0])
    check_quota(tmp, test_policy, checked_payloads, check)
    check_review_quota(tmp, test_policy, checked_payloads, check)
    check_final_autonomy(tmp, test_policy, checked_payloads, check)


def check_quota(tmp, test_policy, checked_payloads, check):
    quota = aps.ApprovalStore(tmp / "quota_race")
    other = aps.ApprovalStore(quota.store_dir)
    one_slot = {**test_policy, "max_per_day": 1}
    def quota_record():
        return quota.create(channel="womail", target_label="例行查询", summary="例行查询",
                            payload=checked_payloads["womail"], gate_report={"passed": True})["approval_id"]
    first, second = quota_record(), quota_record()
    claimed, finish = Event(), Event()
    def interrupted_commit(aid):
        quota.claim_for_commit(aid)
        claimed.set()
        assert finish.wait(5)
        raise RuntimeError("receipt unavailable")

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(ap.maybe_auto_commit, first, quota, interrupted_commit, policy=one_slot)
        try:
            assert claimed.wait(5)
            denied = ap.maybe_auto_commit(second, other, lambda _: {}, policy=one_slot)
        finally:
            finish.set()
        uncertain = pending.result()
    denied_after = ap.maybe_auto_commit(second, other, lambda _: {}, policy=one_slot)
    quota.resolve_unknown(first, outcome="not_submitted")
    released = ap.maybe_auto_commit(second, other, lambda _: {"ok": True}, policy=one_slot)
    check("AUTO-32 并发和结果未知均占用同一日配额，核实未提交后才释放",
          not denied["attempted"] and uncertain["status"] == "SUBMISSION_UNKNOWN"
          and not denied_after["attempted"] and released["allowed"])
    check_reservation(tmp, one_slot, checked_payloads, check)


def check_reservation(tmp, one_slot, checked_payloads, check):
    # Pause the first caller between evaluation and reservation. Another store instance
    # must not be able to evaluate the same last slot in that interval.
    race = aps.ApprovalStore(tmp / "quota_critical_section")
    peer = aps.ApprovalStore(race.store_dir)
    pair = [race.create(channel="womail", target_label="查询", summary="查询",
                        payload=checked_payloads["womail"], gate_report={"passed": True}) for _ in range(2)]
    ready, peer_started, peer_finished = Event(), Event(), Event()
    reserve = race.auto_approve
    def pause_before_reservation(*args, **kwargs):
        ready.set()
        assert peer_started.wait(5)
        peer_finished.wait(0.2)
        return reserve(*args, **kwargs)

    def compete():
        peer_started.set()
        try:
            return ap.maybe_auto_commit(pair[1]["approval_id"], peer, lambda _: {"ok": True}, policy=one_slot)
        finally:
            peer_finished.set()

    with patch.object(race, "auto_approve", side_effect=pause_before_reservation), ThreadPoolExecutor(2) as pool:
        first_call = pool.submit(ap.maybe_auto_commit, pair[0]["approval_id"], race, lambda _: {"ok": True}, policy=one_slot)
        assert ready.wait(5)
        second_call = pool.submit(compete)
        check("AUTO-33 评估与预占配额共用跨调用方临界区",
              first_call.result()["allowed"] and not second_call.result()["allowed"])


def pre_submit_failure(seen, _aid):
    seen.append(os.environ.get("ADVISOR_AUTONOMOUS_MODE"))
    raise PreSubmissionError("session expired before submit")


def _matches_business_fields(channel, sent, payload, adapter, aid):
    if channel == "womail":
        conforms = sent["body"] == payload["body"] and sent["recipients"] == payload["to"]
    elif channel == "petition":
        conforms = sent["body_text"] == payload["body_text"] and sent["target_organ"] == payload["target_organ"]
    else:
        key = "fact_content" if channel == "12315" else "body_text"
        conforms = (sent["field_values"][key] == payload[key] and sent["portal_url"] == adapter.portal_url
                    and sent["approval_id"] == aid)
    return conforms


def check_petition_categories(pet_mod, non_jud_queued, check):
    # 30. Guangdong petition category inference & legacy alias mapping match live ts.gdwsxf.gd.gov.cn options
    live_s1_set = {
        "农村农业", "自然资源", "城乡建设", "劳动和社会保障", "卫生健康", "教育",
        "经济管理", "市场监管", "交通运输", "民政与应急", "政法", "军队事务",
        "科技与信息产业", "生态环境", "文体旅游", "党务政务", "组织人事", "纪检监察", "其他",
    }
    inferred_samples = [
        pet_mod._infer_gd_petition_category("广东省信访局", "空白办结程序违规督办", "请求补发书面处理意见书"),
        pet_mod._infer_gd_petition_category("医保局", "医保门诊报销", "请求核查报销"),
        pet_mod._infer_gd_petition_category("市场监管局", "12315消费纠纷", "虚假宣传"),
        pet_mod._infer_gd_petition_category("人社局", "劳动欠薪", "未签劳动合同"),
        pet_mod._infer_gd_petition_category("公安局", "警务督察", "派出所不出警"),
        pet_mod._infer_gd_petition_category("市民政局", "社会救助申请", "审批"),
        pet_mod._infer_gd_petition_category("省委网信办", "网络安全与政务数据", "信息公开"),
    ]
    all_real_s1 = all(c and c[0] in live_s1_set for c in inferred_samples)
    legacy_mapped = pet_mod._normalize_gd_category_token("政务与组织人事") == "党务政务"
    q29_pay = non_jud_queued[0]["payload"]
    check(
        "AUTO-30 广东信访问题类别推理与旧队列别名映射严格对齐真实官网一级项，空白办结自动入队补全真实类别且不硬编码个人区县",
        all_real_s1
        and legacy_mapped
        and q29_pay.get("district") == ""
        and (q29_pay.get("category_path") or [""])[0] == "党务政务",
        f"samples={inferred_samples} q29_pay={{k: q29_pay.get(k) for k in ('city','district','category_path')}}",
    )
