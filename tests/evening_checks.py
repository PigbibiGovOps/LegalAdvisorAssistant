import isolated_home  # noqa: F401
import datetime as dt
import io
import sys
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

import petition_queue as queue
from adapters.base import PreSubmissionError


def scenario(root, name, policy, now, outcomes):
    store = queue.aps.ApprovalStore(root / (name + "-store"))
    path = root / (name + "-queue")
    queue.enqueue_petition(region="guangdong", target_organ="示例机关", summary="查询办理进度",
                           payload={"body": "请告知进度"}, queue_path=path)
    adapter = queue.ca.PetitionAdapter(approval_store=store, region="guangdong")
    adapter.fetch_petitions = Mock(return_value=dict(ok=True, list_verified=True, petitions=[]))
    adapter._commit_live_petition_submission = Mock(side_effect=outcomes)
    adapter.authenticate_with_sms_or_telegram_captcha = Mock(return_value={"status": "AUTH_OK"})
    notes = []

    def run(day=0):
        result = queue._dispatch_prepared(store=store, policy=policy, queue_path=path,
            adapter_factory=lambda _: adapter, now=now + dt.timedelta(days=day),
            notify_fn=lambda text: notes.append(text) or True)
        return result, queue.list_queue(queue_path=path)[0]

    return run, adapter, notes


def run(root, check, policy, now):
    fail = PreSubmissionError("问题类别无法核对")
    success = dict(confirmed=True, receipt_no="TEST-123")
    dispatch, adapter, notes = scenario(root, "retry", policy, now, [fail, success])
    result, row = dispatch()
    renew = adapter.authenticate_with_sms_or_telegram_captcha
    check("Evening retries with fresh login through approval store", result["ok"] and row["status"] == "DISPATCHED"
          and adapter._commit_live_petition_submission.call_count == 2 and not notes and renew.call_count == 1
          and renew.call_args.kwargs == dict(allow_human_fallback=False, fresh=True), str(row["note"]))

    check_repeated(root, check, policy, now, fail)
    check_uncertain(root, check, policy, now, success)
    check_exit(check)


def check_repeated(root, check, policy, now, fail):
    dispatch, adapter, notes = scenario(root, "repeat", policy, now, [fail] * 6)
    result, row = dispatch()
    dispatch()
    check("One failed evening retains queue without notice", not result["ok"] and row["status"] == "QUEUED"
          and row["note"] == "category" and not notes and adapter._commit_live_petition_submission.call_count == 2)
    dispatch(1)
    dispatch(2)
    check("Second distinct evening sends one explanation", len(notes) == 1 and "类别" in notes[0]
          and notes[0].count("。") == 1 and "TEST" not in notes[0])
    last = queue.trace.read("petition")[-1]
    check("Dispatch trace contains fixed fields only", set(last) == {"at", "phase", "reason"}
          and last["phase"] == "form" and last["reason"] == "category")


def check_uncertain(root, check, policy, now, success):
    dispatch, adapter, notes = scenario(root, "uncertain", policy, now, [TimeoutError()])
    result, row = dispatch()
    check("Uncertain delivery cannot be retried", not result["ok"] and row["status"] == "NEEDS_REVIEW"
          and row["note"] == "not_confirmed" and not notes and not adapter.authenticate_with_sms_or_telegram_captcha.called)
    dispatch(1)
    check("No replay on later evening", adapter._commit_live_petition_submission.call_count == 1
          and len(notes) == 1 and "核对" in notes[0])
    dispatch, adapter, notes = scenario(root, "list", policy, now, [success])
    adapter.fetch_petitions.return_value = dict(ok=True, list_verified=False, skipped_rows=True, petitions=[])
    _, row = dispatch()
    check("Changed list prevents submitting", not adapter._commit_live_petition_submission.called
          and row["status"] == "QUEUED" and row["note"] == "page_changed")


def check_exit(check):
    check("Failure vocabulary", [queue._reason(x)[1] for x in ("会话过期", "正文", "图形验证码", "未定位到按钮")]
          == ["login", "form", "picture_code", "page_changed"])
    with patch.object(queue, "maybe_delegate"), patch.object(sys, "argv", ["queue", "dispatch-evening"]), \
            patch.object(queue, "dispatch_evening_quota", side_effect=[dict(ok=False), RuntimeError()]), \
            redirect_stdout(io.StringIO()):
        code = queue.main()
        try:
            queue.main()
        except RuntimeError:
            crash = True
        else:
            crash = False
    check("Handled failure exits zero and exceptions escape", code == 0 and crash)
