"""Regression checks for local duplicate reservations, file bodies and midnight rollover."""
import datetime as dt
from unittest.mock import patch

import approval_store as aps
import autonomy_policy as ap
import lead_12315_router as router


def check_review_quota(tmp, policy, payloads, check):
    store = aps.ApprovalStore(tmp / "review_quota")
    def create(channel, extra=None):
        return store.create(channel=channel, target_label="材料", summary="查询",
                            payload={**payloads[channel], **(extra or {})}, gate_report={"passed": True})
    def attempt(rec):
        return ap.maybe_auto_commit(rec["approval_id"], store, lambda _: {"ok": True}, policy=policy)

    lead = {"source_repo": "example/leads", "source_issue_number": 7}
    local = tmp / "review_reported.json"
    with patch.object(router, "DEFAULT_REPORTED_LEADS_PATH", local):
        router.record_local_reported_lead("example/leads#7", "test", path=local)
        denied = attempt(create("12315", lead))
        another = {**lead, "source_issue_number": 8}
        reserved = create("12315", another)
        first = attempt(reserved)
        concurrent = attempt(create("12315", {**another, "source_repo": "Example/Leads"}))
        store.mark_unknown(reserved["approval_id"], "unknown")
        unknown = attempt(create("12315", another))
        store.resolve_unknown(reserved["approval_id"], outcome="not_submitted")
        released = attempt(create("12315", another))
    check("REV-2 本地回执、同一线索预占与结果未知阻止重复举报",
          not denied["attempted"] and first["allowed"] and not concurrent["attempted"]
          and not unknown["attempted"] and released["allowed"])

    path = tmp / "hotline-body.txt"
    path.write_text("完整投诉正文")
    rec = create("hotline12345", {"body_text": "", "body_file": str(path)})
    result = attempt(rec)
    check("REV-3 文件正文投诉留给委托人核对", not result["attempted"]
          and store.get(rec["approval_id"])["status"] == "PENDING")

    yesterday = dt.datetime.now(ap.LEGAL_TZ).date() - dt.timedelta(days=1)
    today = yesterday + dt.timedelta(days=1)
    isolated = aps.ApprovalStore(tmp / "review_midnight")
    mail = dict(channel="womail", target_label="查询", summary="查询", payload=payloads["womail"],
                gate_report={"passed": True})
    aid = isolated.create(**mail)["approval_id"]
    isolated.auto_approve(aid, reserved_day=yesterday.isoformat())
    ap.start_dispatch(isolated, aid)
    pending = isolated.create(**mail)
    one = {**policy, "max_per_day": 1}
    now = dt.datetime.combine(today, dt.time(0, 1), ap.LEGAL_TZ)
    busy = not ap.evaluate(pending, isolated, one, now=now)[0]
    isolated._write({**isolated.get(aid), "expires_at": 0})
    expired_in_flight = not ap.evaluate(pending, isolated, one, now=now)[0]
    with patch("approval_store.time.time", return_value=now.timestamp()):
        isolated.mark_submitted(aid, {"confirmed": True})
    check("REV-5 跨日未决与次日回执均占用次日配额", busy and expired_in_flight
          and not ap.evaluate(pending, isolated, one, now=now)[0])
