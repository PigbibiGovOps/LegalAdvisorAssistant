"""Case matching, replay and triage checks run by the case event bus suite."""
import isolated_home  # noqa: F401
import contextlib
import datetime as dt
import io
import json
import os
import sys
from unittest import mock

import case_event_bus as ceb
import case_state as cs
import deadline_watch as dw
from notice_checks import blank_alert, run_notice_checks
from watch_poll_checks import check_polling
from watch_recovery_checks import check_recovery


def _check_matching(check, store, closure, today):
    state = {}
    ceb.ingest_watch_events(store, petition_alerts=[closure], today=today, notify_state=state)
    entry, = ceb.list_triage(state)
    still_open = store.get("sample-a")
    check("CEB-6 同机关及较长查询码仅供认领，旧期限、下一步和忽略记录均保持原样",
          entry["suggested_case_id"] == "sample-a" and entry["event_date"] == "2026-12-20"
          and entry["notified"] and entry["first_seen"] == today.isoformat()
          and not state.get("dismissed_deadlines") and len(still_open["events"]) == 1
          and not still_open["next_actions"] and still_open["deadlines"][0]["status"] == "open")
    embedded = ["XF-SAMPLE-A7", "LONG-XF-SAMPLE-A", "XF-SAMPLE-A-extra",
                "XF-SAMPLE-A.2", "XF-SAMPLE-A/2", "示例公共管理事项"]
    check("CEB-7a 长编号和共享分类不会精确匹配唯一候选",
          all(ceb.match_case_id(store, text_blob=t)[1] != "exact" for t in embedded))
    store.create(case_id="sample-b", title="独立事项", case_refs={"petition_no": "XF-SAMPLE-A"})
    check("CEB-7b 重复编号不提供候选案件",
          ceb.match_case_id(store, case_ref="XF-SAMPLE-A", text_blob="示例事务管理局信访") == (None, None))

    tomorrow = today + dt.timedelta(days=1)
    asked = [dict(entry, notified=False, summary=text) for text in ("材料不齐，已退回", "请于近日提供合同", "不予受理")]
    routine = [dict(entry, notified=False, summary=text) for text in ("已登记", "已转送", "已受理")]
    check("CEB-8 普通进度当天和次日都不打扰主人，退回、补材料和不予受理当天就问",
          not ceb.due_triage_entries([entry], tomorrow) and not ceb.due_triage_entries(routine, tomorrow)
          and all(e["notified"] for e in routine) and ceb.due_triage_entries(asked, today) == asked)
    ceb.resolve_triage(store, state, entry["event_key"][:8], case_id="sample-a")
    check("CEB-9 人工归卷后重复投递不会再建待办",
          store.get("sample-a")["deadlines"][0]["status"] == "done" and bool(state["dismissed_deadlines"])
          and not ceb.list_triage(state)
          and ceb.ingest_watch_events(store, petition_alerts=[closure], notify_state=state)["events_seen"] == 1
          and len(store.get("sample-a")["next_actions"]) == 1)
    return entry


def _check_write_replay(check, store, ns_path, closure):
    store.update("sample-b", case_refs={"case_no": "TEST-UNIQUE-B"})
    receipt = {"subject": "TEST-UNIQUE-B", "date": "2026-12-20", "deadline_hint": "7日内补正", "body": "7日内补正", "service_date": "2026-12-20"}
    state = {}
    with mock.patch.object(store, "_write", side_effect=OSError("disk full")):
        failed = ceb.ingest_watch_events(store, replies=[receipt], notify_state=state)
    dw.save_notify_state(ns_path, state)
    restored = dw.load_notify_state(ns_path)
    retried = ceb.ingest_watch_events(store, notify_state=restored)
    # Simulate losing notify_state after writing the case, even if the owner has since completed the action.
    store.complete_action("sample-b", 0)
    replay = ceb.ingest_watch_events(store, replies=[receipt], notify_state={})
    applied = store.get("sample-b")
    check("CEB-10 写失败不记已处理，源无新数据也能重试，丢失通知状态后不会重开已完成动作",
          failed["retry_count"] == 1 and not state["ingested_case_event_keys"]
          and retried["ingested_count"] == 1 and not restored["retry_case_events"]
          and replay["ingested_count"] == 0 and len(applied["events"]) == 2
          and bool(applied["events"][-1]["event_key"]) and len(applied["deadlines"]) == 1
          and len(applied["next_actions"]) == 1 and applied["next_actions"][0]["status"] == "done")
    # A replay of a closure must also restore the cross-store dismissal after a send failure.
    fresh = {}
    closure_b = dict(closure, case_ref="TEST-UNIQUE-B")
    store.add_deadline("sample-b", name="信访答复期限", date="2027-03-01")
    ceb.ingest_watch_events(store, petition_alerts=[closure_b], notify_state={})
    replay_b = ceb.ingest_watch_events(store, petition_alerts=[closure_b], notify_state=fresh)
    check("CEB-11 发送失败重跑恢复已关闭期限的忽略记录", bool(fresh.get("dismissed_deadlines"))
          and replay_b["deadlines_closed"] == 0 and not ceb.list_triage(fresh))


def _check_full_triage(check, store):
    with mock.patch.object(ceb, "TRIAGE_LIMIT", 1):
        state = {}
        ceb.ingest_watch_events(store, replies=[{"subject": "甲"}, {"subject": "乙"}], notify_state=state)
        first, = state["triage"]
        queued, = state["retry_case_events"]
        pending_safe = not first["notified"] and queued["event_key"] not in state["ingested_case_event_keys"]
        first["notified"] = True
        ceb.ingest_watch_events(store, notify_state=state)
        check("CEB-12 待认领达到上限时保留未通知记录，发送后再接纳暂缓记录",
              pending_safe and len(state["triage"]) == 1 and state["triage"][0]["event_key"] == queued["event_key"])


def _make_cli(tmp, store):
    cli_args = ["deadline_watch.py", "--force", "--no-ai-polish", "--ledger", str(tmp / "no-ledger"),
                "--case-state-dir", str(store.base_dir)]

    def cli(*args):
        with mock.patch.object(sys, "argv", cli_args + list(args)), contextlib.redirect_stdout(io.StringIO()) as buf:
            return dw.main(), buf.getvalue()

    return cli


def _check_delivery(check, tmp, cli, store, cli_ctx):
    # Exercise the normal CLI from poll to failed delivery, replay, acknowledgment and resolution.
    cli_state = tmp / "cli-state.json"
    cli_cursor = tmp / "poll-cursor.json"
    cli_receipt = {"case_ref": "TEST-UNIQUE-B", "tag": "信访收到单位实质答复", "reply_date": "2026-12-21",
                   "summary": "示例回函", "notify_immediate": True}
    pending = dict(cli_receipt, case_ref="UNKNOWN-REF", summary="另件回函")

    def poll(**kwargs):
        if cli_cursor.exists():
            return [], 2, None
        kwargs["pending_cursors"][cli_cursor] = {"ok": True}
        return [cli_receipt, pending], 2, None

    with mock.patch.dict(os.environ, {"DEADLINE_NOTIFY_STATE_FILE": str(cli_state),
                         "PROACTIVE_CONTEXT_FILE": str(cli_ctx), "ADVISOR_WORKSPACE": str(tmp / "no-ws")}), \
         mock.patch.object(dw, "fetch_petition_alerts", side_effect=poll), \
         mock.patch.object(dw, "run_plan_a_silent_autonomy", return_value=[]), mock.patch.object(dw, "run_daily_autonomous_planner"), \
         mock.patch.object(dw, "send_telegram", side_effect=[False, True]) as send:
        attempt, _ = cli("--check-petition")
        before_replay = store.get("sample-b")
        not_committed = not cli_state.exists() and not cli_cursor.exists()
        success, _ = cli("--check-petition")
        quiet, _ = cli("--check-petition")
        entries = json.loads(cli("--triage-list")[1])
        key = entries[0]["event_key"]
        assigned, _ = cli("--triage-assign", key[:7], "--case-id", "sample-a")
        check("CEB-13 Telegram 失败不推进游标，重跑只通知一次并向顾问提供认领命令",
              attempt == 1 and not_committed and success == quiet == assigned == 0
              and before_replay == store.get("sample-b") and cli_cursor.exists() and send.call_count == 2
              and entries[0]["notified"] and "还没对上是哪件案子" in send.call_args.args[2]
              and entries[0]["due_date"] in send.call_args.args[2] and "--triage-assign" in cli_ctx.read_text()
              and not json.loads(cli("--triage-list")[1]) and store.get("sample-a")["events"][-1]["event_key"] == key)
        extra = dw.load_notify_state(cli_state)
        ceb.ingest_watch_events(store, replies=[{"subject": "另外一件测试来信"}], notify_state=extra)
        dw.save_notify_state(cli_state, extra)
        drop_key = extra["triage"][0]["event_key"]
        check("CEB-14 命令行忽略待认领项", cli("--triage-drop", drop_key[:8])[0] == 0
              and not json.loads(cli("--triage-list")[1]))
    return entries


def _check_notice_protection(check, tmp, entry, entries):
    protected = dw.build_notification(deadlines=[], bounces=[], replies=[], weekly=False,
                                      triage_entries=[dict(entries[0], suggested_case_id="sample-b")] * 6,
                                      session_notices=["示例渠道未能查询"])
    import notice_voice
    reply = dict(messages=[dict(n=1, text="没什么事。", known="")])
    check("CEB-15 待认领提问不交给模型改写", notice_voice.say(protected, ask=lambda *a, **k: reply) == protected
          and protected.count(entries[0]["summary"]) == 1 and protected.count("？") == 1 and "sample-b" not in protected)


def run_watch_checks(check, tmp, today, ns_path):
    # Same bureau and title tokens must never close another petition's deadline.
    store = cs.CaseStateStore(tmp / "triage_cases")
    store.create(case_id="sample-a", title="示例事务管理局信访", track="supervision",
                 case_refs={"query_code": "XF-SAMPLE-A", "category": "示例公共管理事项"})
    store.add_deadline("sample-a", name="信访答复期限", date="2027-02-01")
    closure = {**blank_alert(), "case_ref": "XF-SAMPLE-AB", "tag": "空白办结", "summary": "示例事务管理局信访",
               "closed_at": "2026-12-20"}
    entry = _check_matching(check, store, closure, today)
    _check_write_replay(check, store, ns_path, closure)
    _check_full_triage(check, store)
    cli = _make_cli(tmp, store)
    cli_ctx = tmp / "proactive.txt"
    entries = _check_delivery(check, tmp, cli, store, cli_ctx)
    _check_notice_protection(check, tmp, entry, entries)
    check_polling(check, tmp, cli, cli_ctx)
    check_recovery(check, tmp, _make_cli, cli_ctx, closure, today)
    run_notice_checks(check, tmp)
