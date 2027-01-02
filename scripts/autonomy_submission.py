"""Bind B-level web submissions to reviewed business fields."""
from contextvars import ContextVar

from lead_12315_router import classify_report_payload, is_local_lead_reported, report_facts


MATTER_RECHECK = ContextVar("matter_recheck", default=None)
_FILE_REVIEW = "提交正文来自文件，请委托人核对后提交"


def remember_submission(record, result):
    if result.get("ok") and result.get("status") == "SUBMITTED":
        from submission_index import record_submission
        record_submission(dict(record, status="SUBMITTED", receipt=result))


def report_submission(rec, portal_url):
    payload = rec["payload"]
    approval_id = rec["approval_id"]
    if rec.get("approved_by") != "autonomy:B":
        return payload
    if payload.get("body_file"):
        from adapters.base import PreSubmissionError

        raise PreSubmissionError(_FILE_REVIEW)
    return {
        "portal_url": portal_url,
        "approval_id": approval_id,
        "replay_distilled": False,
        "agent_goal": "按已核对的企业、事实和证据提交实名市场监管举报并核对回执",
        "field_values": {
            "target_enterprise": payload["target_enterprise"],
            "summary": payload["summary"],
            "fact_content": report_facts(payload),
            "enterprise_address": payload.get("enterprise_address", ""),
        },
        "upload_map": {"附件": list(payload.get("attachments") or [])},
    }


DEFAULT_OFFICIAL_PORTAL_URLS = {
    "12309": "https://www.12309.gov.cn/",
    "12388": "https://www.12388.gov.cn/",
    "12389": "https://12389.mps.gov.cn/",
    "petition_national": "https://wsxf.gjxfj.gov.cn/",
}

GOV_PORTAL_TIER2_ACTIONS = {
    "routine_inquiry",
    "document_request",
    "blank_closure_inquiry",
    "admin_supervision_email",
    "info_disclosure_request",
    "deflection_rebuttal_email",
    "procedural_supplement",
    "procuratorate_procedural_supervision",
    "discipline_supervision",
    "police_supervision",
    "petition_review",
}


def is_gov_portal_business_payload(payload, channel=""):
    """True when payload carries reviewed Tier-2 business fields targeting an official https://*.gov.cn portal."""
    if not isinstance(payload, dict):
        return False
    from login_permissions import official, origin
    ch = str(channel or payload.get("channel") or "").strip()
    url = str(payload.get("portal_url") or DEFAULT_OFFICIAL_PORTAL_URLS.get(ch, "")).strip()
    action = str(payload.get("action_class") or "").strip()
    organ = str(payload.get("target_organ") or payload.get("organ_name") or "").strip()
    summ = str(payload.get("summary") or payload.get("subject") or "").strip()
    return bool(official(origin(url)) and action in GOV_PORTAL_TIER2_ACTIONS and organ and summ)


def _gov_portal_goal_and_atts(channel: str, action: str, organ: str, atts: list[str]) -> tuple[str, list[str]]:
    if channel == "12309":
        return (
            f"在 12309 中国检察网向「{organ}」按已核对的实名程序违法监督/补充材料内容完成填报、上传分槽材料并核验提交回执"
            "（仅限程序性监督或补充材料，绝不勾选或改提交抗诉/再审申请）",
            atts,
        )
    if channel == "12388":
        return f"在 12388 纪检监察平台向「{organ}」按已核对的实名线索正文与图片材料完成填报提交并核验查询码回执", atts
    if channel == "12389":
        return f"在 12389 公安督察平台向「{organ}」按已核对的实名文字内容完成填报提交并核验举报回执编号", []
    if action == "petition_review":
        return f"在官方信访平台向「{organ}」按已核对的实名复查申请内容与附件完成填报提交并核验受理编号或查询码回执", atts
    return f"在官方政务平台（{organ}）按已核对的实名申请事项、正文与附件完成填报提交并核验受理编号或回执", atts


def _gov_portal_fields(payload: dict, channel: str) -> tuple[str, str, str, dict[str, str], list[str]]:
    portal_url = str(payload.get("portal_url") or DEFAULT_OFFICIAL_PORTAL_URLS.get(channel, "")).strip()
    organ = str(payload.get("target_organ") or payload.get("organ_name") or "").strip()
    summary = str(payload.get("summary") or payload.get("subject") or "").strip()
    body = str(payload.get("body_text") or payload.get("body") or summary).strip()
    atts = [str(x) for x in [*(payload.get("docs") or []), *(payload.get("attachments") or [])] if str(x).strip()]
    field_values = {"target_organ": organ, "summary": summary, "body_text": body}
    if payload.get("case_no"):
        field_values["case_no"] = str(payload["case_no"]).strip()
    return portal_url, organ, str(payload.get("action_class") or "").strip(), field_values, atts


def gov_portal_submission(rec):
    """Synthesize a bounded WebAgentRunner execution spec from reviewed business fields on *.gov.cn."""
    payload = rec["payload"]
    approval_id = rec["approval_id"]
    channel = str(rec.get("channel") or payload.get("channel") or "").strip()
    if rec.get("approved_by") != "autonomy:B" and (payload.get("agent_goal") or payload.get("prefill_spec")):
        return payload
    if payload.get("body_file"):
        from adapters.base import PreSubmissionError
        raise PreSubmissionError(_FILE_REVIEW)
    portal_url, organ, action, field_values, atts = _gov_portal_fields(payload, channel)
    goal, atts = _gov_portal_goal_and_atts(channel, action, organ, atts)
    return {
        "portal_url": portal_url,
        "approval_id": approval_id,
        "replay_distilled": True,
        "agent_goal": goal,
        "field_values": field_values,
        "upload_map": {"附件": atts} if atts else {},
    }


def hotline_submission(rec, portal_url):
    payload = rec["payload"]
    approval_id = rec["approval_id"]
    if rec.get("approved_by") != "autonomy:B":
        return payload
    if payload.get("body_file"):
        from adapters.base import PreSubmissionError

        raise PreSubmissionError(_FILE_REVIEW)
    return {
        "portal_url": portal_url,
        "approval_id": approval_id,
        "replay_distilled": False,
        "agent_goal": "按已核对的对象、诉求和正文提交实名热线投诉并核对工单号",
        "field_values": {
            "target_subject": payload.get("target_subject") or payload.get("target_organ"),
            "summary": payload["summary"],
            "body_text": payload.get("body_text") or payload.get("body") or payload["summary"],
        },
        "upload_map": {"附件": list(payload.get("attachments") or [])},
    }


def execution_review_reason(action, payload, law_check=None):
    if payload.get("matter_means") and not verified_citations(law_check):
        return "还未核实引用的条文，请先核对原文。"
    if law_check and law_check.get("wrong"):
        return "里面引的法条有不对的地方，等你看过再交"
    execution_fields = {
        "spec", "prefill_spec", "prefill_spec_json", "spec_json", "agent_goal",
        "field_values", "upload_map", "steps", "submit", "sms_submit", "submit_selector",
        "max_steps", "replay_distilled", "session_key", "approval_id", "allow_final_submit",
        "actions", "submit_steps", "selectors", "fields_json", "uploads_json",
    }
    if action in {"hotline_12345_complaint", "samr_12315_report"} and payload.get("body_file"):
        return _FILE_REVIEW
    if execution_fields.intersection(payload):
        return "自定义网页操作需由委托人核对确认"

    if action in {
        "evening_petition_dispatch",
        "samr_12315_report",
        "hotline_12345_complaint",
        "info_disclosure_request",
        "deflection_rebuttal_email",
        "procedural_supplement",
        "procuratorate_procedural_supervision",
        "discipline_supervision",
        "police_supervision",
        "dossier_reading_request",
        "petition_evaluate",
        "petition_review",
    }:
        if payload.get("anonymous") or str(payload.get("identity_mode") or "real_name") != "real_name":
            return "匿名事项需要单独确认，不能按实名授权提交"

    return ""


def _lead_key(payload):
    repo = str(payload.get("source_repo") or "").strip().casefold()
    number = str(payload.get("source_issue_number") or "").strip()
    return f"{repo}#{int(number)}" if repo and number.isascii() and number.isdigit() else ""


def _lead_already_reserved(key, store):
    if is_local_lead_reported(key):
        return True
    for rec in store.list_records():
        if rec["channel"] != "12315" or _lead_key(rec["payload"]) != key:
            continue
        if rec["status"] in {"APPROVED", "COMMITTING", "SUBMITTED", "SUBMISSION_UNKNOWN"}:
            return True
        if rec.get("autonomy") and not (rec.get("receipt") or {}).get("not_submitted"):
            return True
    return False


def report_review_reason(channel, record, payload, store):
    if channel != "12315":
        return "samr_12315_report 仅限 12315 渠道"
    if not (record.get("gate_report") or {}).get("passed"):
        return "未通过硬门禁校验"
    if payload.get("kind") != "report":
        return "12315 自动提交仅限举报"
    samr_info = classify_report_payload(payload)
    if not samr_info.get("samr_eligible"):
        return "未通过市场监管法定管辖硬门禁，拒绝自动提交 12315"
    key = _lead_key(payload)
    if key and _lead_already_reserved(key, store):
        return "这条线索已提交或正在办理，请先核对原记录"
    return ""


def verified_citations(review):
    details = (review or {}).get("details") or []
    return bool(details) and all(row.get("result") == "ok" for row in details)


def supervised_mail(action, payload):
    if action in {
        "admin_supervision_email",
        "info_disclosure_request",
        "deflection_rebuttal_email",
        "procedural_supplement",
        "petition_review",
    }:
        return True
    return bool(payload.get("matter_means") and MATTER_RECHECK.get())


def recheck_matter(record):
    check = MATTER_RECHECK.get()
    if check is None:
        return not record["payload"].get("matter_means")
    return check(record)
