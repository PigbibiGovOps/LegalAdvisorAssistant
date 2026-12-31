"""Automatic dispatch boundary and file-backed report regressions."""
import datetime as dt

import approval_store as aps
import autonomy_policy as ap


def check_final_autonomy(tmp, policy, payloads, check):
    store = aps.ApprovalStore(tmp / "file_report")
    body = tmp / "report-body.txt"
    body.write_text("详细举报事实")
    payload = {**payloads["12315"], "body_file": str(body)}
    payload.pop("fact_content")
    rec = store.create(channel="12315", target_label="示例企业", summary=payload["summary"],
                       payload=payload, gate_report={"passed": True})
    result = ap.maybe_auto_commit(rec["approval_id"], store, lambda _: {"ok": True}, policy=policy)
    check("FINAL-1 文件举报正文须由委托人核对", not result["attempted"]
          and store.get(rec["approval_id"])["status"] == "PENDING")

    today = dt.datetime.now(ap.LEGAL_TZ).date()
    day = (today - dt.timedelta(days=1)).isoformat()
    released = []
    for end in ("cancel", "expire"):
        quota = aps.ApprovalStore(tmp / ("unused_reservation_" + end))
        aid = quota.create(channel="womail", target_label="查询", summary="查询", payload=payloads["womail"],
                           gate_report={"passed": True})["approval_id"]
        quota.auto_approve(aid, reserved_day=day)
        if end == "cancel":
            quota.cancel(aid)
        else:
            quota._write({**quota.get(aid), "expires_at": 0})
        released.append(ap._sent_today(quota, ap.ALL_ALLOWED_B_ACTIONS, today) == 0)
    check("FINAL-8 未调度的配额在取消和到期后释放", all(released))
