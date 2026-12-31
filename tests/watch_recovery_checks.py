"""Watcher regression checks for daily cadence, damaged files and retry delivery."""
import isolated_home  # noqa: F401
import datetime as dt
import os
from unittest import mock

import case_event_bus as ceb
import case_state as cs
import deadline_watch as dw


def _check_next_day(check, tmp, cli, cli_ctx, routine_store, closure, today):
    class WatchClock(dt.datetime):
        current = dt.datetime.combine(today, dt.time(17, 30))

        @classmethod
        def now(cls, tz=None):
            return cls.current

    routine_state = tmp / "routine-state.json"
    with mock.patch.dict(os.environ, {"DEADLINE_NOTIFY_STATE_FILE": str(routine_state),
                         "PROACTIVE_CONTEXT_FILE": str(cli_ctx), "ADVISOR_WORKSPACE": str(tmp / "no-ws"),
                         "WEEKLY_REPORT_ENABLED": "off"}), mock.patch.object(dw.dt, "datetime", WatchClock), \
         mock.patch.object(dw, "fetch_petition_alerts", side_effect=[([dict(closure, case_ref="XF-SAMPLE-A"),
                           closure], 2, None), ([], 2, None), ([], 2, None)]), \
         mock.patch.object(dw, "run_plan_a_silent_autonomy", return_value=[]), \
         mock.patch.object(dw, "run_daily_autonomous_planner"), mock.patch.object(dw, "send_telegram", return_value=True) as send:
        cli("--check-petition")
        after_first = dw.load_notify_state(routine_state)
        silent = not send.called and len(after_first["triage"]) == 1 and after_first["triage"][0]["notified"]
        WatchClock.current = dt.datetime.combine(today + dt.timedelta(days=1), dt.time(9))
        cli("--check-petition")
        cli("--check-petition")
        check("CEB-20 周报关闭时精确空白办结静默，没对上案件的普通办结次日也不打扰",
              silent and not send.called
              and len(routine_store.get("routine")["events"]) == 2
              and dw.load_notify_state(routine_state)["triage"][0]["notified"])


def _check_unreadable_cases(check, cli, routine_store, recovery_state, env, exact, unknown):
    # Reproduce a truncated case and a cloud conflict copy alongside a readable case.
    damaged = routine_store.base_dir / "broken.json"
    conflict = routine_store.base_dir / "routine (1).json"
    damaged.write_bytes(b"{")
    conflict.write_bytes((routine_store.base_dir / "routine.json").read_bytes())
    with mock.patch.dict(os.environ, env), mock.patch.object(dw, "run_daily_autonomous_planner"), \
         mock.patch.object(dw, "run_plan_a_silent_autonomy", return_value=[]), \
         mock.patch.object(dw, "fetch_petition_alerts", side_effect=[([exact, unknown], 2, None)]), \
         mock.patch.object(dw, "send_telegram", return_value=True) as send, mock.patch.object(dw.time, "time") as clock:
        clock.return_value = 1000000
        cli("--check-petition")
        state = dw.load_notify_state(recovery_state)
        check("R1a 可读案件唯一命中时照常归卷，未命中的动态进入待认领",
              routine_store.get("routine")["events"][-1]["summary"].endswith("另一次办结")
              and len(state["triage"]) == 1 and state["triage"][0]["case_ref"] == "UNKNOWN"
              and not state["retry_case_events"])
        first_msg = send.call_args.args[2] if send.called else ""
        clock.return_value += 72 * 3600 - 1
        cli()
        early_count = send.call_count
        clock.return_value += 1
        cli()
        check("R1b 异常文件不向主人报错，保留本地记录",
              early_count == 0 and not send.called and not first_msg and damaged.exists() and conflict.exists())


def _check_retry_notice(check, tmp, cli, env, closure):
    retry_state = tmp / "retry-state.json"
    updates = [dict(closure, case_ref="TEST-UNIQUE-B", summary=f"写入失败样例 {n}") for n in range(4)]
    with mock.patch.dict(os.environ, dict(env, DEADLINE_NOTIFY_STATE_FILE=str(retry_state))), \
         mock.patch.object(dw, "run_daily_autonomous_planner"), \
         mock.patch.object(dw, "run_plan_a_silent_autonomy", return_value=[]), \
         mock.patch.object(cs.CaseStateStore, "_write", side_effect=OSError("disk full")), \
         mock.patch.object(dw, "fetch_petition_alerts", return_value=(updates, 4, None)), \
         mock.patch.object(dw, "send_telegram", return_value=True) as send, mock.patch.object(dw.time, "time") as clock:
        clock.return_value = 1000000
        cli("--check-petition")
        first_count = send.call_count
        cli()
        second_msg = send.call_args.args[2] if send.called else ""
        clock.return_value += 72 * 3600 - 1
        cli()
        early_count = send.call_count
        clock.return_value += 1
        cli()
        check("R2 归卷失败静默重试，保留全部待处理事件",
              first_count == early_count == send.call_count == 0 and not second_msg
              and len(dw.load_notify_state(retry_state)["retry_case_events"]) == 4)


def _check_post_closure_deadlines(check):
    open_item = {"case_id": "sample-a", "source": "case_state",
                 "summary": "示例事务管理局 2026-12-10 提交，在办中"}
    coded_item = dict(open_item, summary=open_item["summary"] + " WT12345678")
    review_item = dict(coded_item, summary=coded_item["summary"] + " 30日内复查")
    snapshot = {"petitions": [{"status": "已办结", "target_organ": "示例事务管理局",
                               "submitted_at": "2026-12-10", "query_code": "WT12345678"}]}
    check("R3 未结案件按办结查询码隐藏旧期限，同机关同日和复查期限仍保留",
          dw.suppress_closed_petition_deadlines([coded_item, open_item, review_item],
                                               petition_snapshot=snapshot) == [open_item, review_item])


def _check_corrupt_state(check, tmp, cli, env, ledger, due_date):
    corrupt = tmp / "corrupt-state.json"
    corrupt.write_bytes(b'{"deadlines":')
    with mock.patch.dict(os.environ, dict(env, DEADLINE_NOTIFY_STATE_FILE=str(corrupt))), \
         mock.patch.object(dw, "run_daily_autonomous_planner"), \
         mock.patch.object(dw, "send_telegram", side_effect=[False, True]) as send:
        failed, _ = cli("--ledger", str(ledger))
        sent, _ = cli("--ledger", str(ledger))
        cli("--ledger", str(ledger))
        check("R4a 通知记录损坏时保留原件，照发期限，发送失败后补发一次且不汇报巡检",
              failed == 1 and sent == 0 and send.call_count == 2
              and any(p.read_bytes() == b'{"deadlines":' for p in tmp.glob("*.corrupt"))
              and all(dw.quiet.day(dict(date=due_date, days_left=0)) in call.args[2] and "通知记录" not in call.args[2]
                      for call in send.call_args_list))


def _check_degraded_scan(check, tmp, cli, env, ledger, due_date, unknown):
    for target, attr in ((cs, "CaseStateStore"), (ceb, "ingest_watch_events"), (ceb, "due_triage_entries")):
        degraded_state = tmp / f"{attr}-state.json"
        cursor_path = tmp / f"{attr}-cursor.json"

        def read_updates(**kwargs):
            if cursor_path.exists():
                return [], 0, None
            kwargs["pending_cursors"][cursor_path] = {"ok": True}
            return [unknown], 1, None

        with mock.patch.dict(os.environ, dict(env, DEADLINE_NOTIFY_STATE_FILE=str(degraded_state))), \
             mock.patch.object(dw, "fetch_petition_alerts", side_effect=read_updates), \
             mock.patch.object(dw, "run_plan_a_silent_autonomy", return_value=[]), \
             mock.patch.object(dw, "run_daily_autonomous_planner"), \
             mock.patch.object(dw, "send_telegram", return_value=True) as send:
            with mock.patch.object(target, attr, side_effect=OSError("unavailable")):
                result, _ = cli("--ledger", str(ledger), "--check-petition")
            msg = send.call_args.args[2]
            cli("--ledger", str(ledger), "--check-petition")
            check("R4b 发送台账期限且不汇报故障，恢复后仍可处理本轮动态 " + attr,
                  result == 0 and dw.quiet.day(dict(date=due_date, days_left=0)) in msg and "巡检" not in msg
                  and len(dw.load_notify_state(degraded_state)["triage"]) == 1 and cursor_path.is_file())


def _check_digest_failure(check, tmp, env, closure):
    """A failed derived index and a ~ path must not cost the owner a deadline reminder."""
    home = tmp / "digest-home"
    (home / "ws").mkdir(parents=True)
    store = cs.CaseStateStore(home / "cases")
    store.create(case_id="digest", title="示例信访", track="supervision", case_refs={"query_code": "TEST-DIGEST-1"})
    store.add_deadline("digest", name="上诉期限", date=dt.datetime.now(dw.TZ).date().isoformat())
    env = {**env, "HOME": str(home), "ADVISOR_WORKSPACE": str(home / "ws"),
           "DEADLINE_NOTIFY_STATE_FILE": str(home / "state.json")}
    argv = ["deadline_watch.py", "--force", "--no-ai-polish", "--check-petition", "--case-state-dir", "~/cases",
            "--ledger", str(home / "none.md")]
    alert = dict(closure, case_ref="TEST-DIGEST-1")
    with mock.patch.dict(os.environ, env), mock.patch("sys.argv", argv), \
         mock.patch.object(dw, "fetch_petition_alerts", return_value=([alert], 1, None)), \
         mock.patch.object(dw, "run_plan_a_silent_autonomy", return_value=[]), \
         mock.patch.object(dw, "run_daily_autonomous_planner"), \
         mock.patch.object(cs.CaseStateStore, "write_digest", side_effect=OSError("disk")) as digest, \
         mock.patch.object(dw, "send_telegram", return_value=True) as send:
        dw.main()
    check("WATCH-DIGEST 案件摘要写入失败且目录使用 ~ 时仍发送当天期限",
          digest.called and send.call_count == 1 and "提交上诉状" in send.call_args.args[2])


def check_recovery(check, tmp, make_cli, cli_ctx, closure, today):
    routine_store = cs.CaseStateStore(tmp / "routine-cases")
    routine_store.create(case_id="routine", title="示例事务管理局信访", case_refs={"query_code": "XF-SAMPLE-A"})
    cli = make_cli(tmp, routine_store)
    _check_next_day(check, tmp, cli, cli_ctx, routine_store, closure, today)
    recovery_state = tmp / "recovery-state.json"
    env = {"DEADLINE_NOTIFY_STATE_FILE": str(recovery_state), "PROACTIVE_CONTEXT_FILE": str(cli_ctx),
           "ADVISOR_WORKSPACE": str(tmp / "no-ws"), "WEEKLY_REPORT_ENABLED": "off"}
    exact = dict(closure, case_ref="XF-SAMPLE-A", summary="另一次办结")
    unknown = dict(closure, case_ref="UNKNOWN", summary="另一事项")
    _check_unreadable_cases(check, cli, routine_store, recovery_state, env, exact, unknown)
    retry_store = cs.CaseStateStore(tmp / "retry-cases")
    retry_store.create(case_id="sample-b", title="写入示例", case_refs={"query_code": "TEST-UNIQUE-B"})
    cli = make_cli(tmp, retry_store)
    _check_retry_notice(check, tmp, cli, env, closure)
    _check_post_closure_deadlines(check)
    ledger = tmp / "ledger.md"
    due_date = dt.datetime.now(dw.TZ).date().isoformat()
    ledger.write_text(f"材料提交期限 {due_date}", encoding="utf-8")
    _check_corrupt_state(check, tmp, cli, env, ledger, due_date)
    _check_degraded_scan(check, tmp, cli, env, ledger, due_date, unknown)
    _check_digest_failure(check, tmp, env, closure)
