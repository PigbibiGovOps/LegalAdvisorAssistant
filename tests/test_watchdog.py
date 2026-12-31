#!/usr/bin/env python3
"""Deterministic unit tests for scripts/watchdog_check.py."""
from __future__ import annotations

import isolated_home  # noqa: F401  (must stay first)
import json
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import followup_health_checks
import watchdog_check as wd  # noqa: E402


def run_tests() -> None:
    results: list[tuple[str, bool, str]] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        results.append((name, cond, detail))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        followup_health_checks.run(tmp, check)
        state_file = tmp / "watchdog_state.json"

        sent: list[str] = []
        rc, rep = wd.run_watchdog(
            host="127.0.0.1", port=0, service="legal-advisor-bot.service",
            state_file=state_file, cooldown_sec=3600, dry_run=False, skip_systemd=False,
            dropbox_marker=None, dropbox_max_age_min=90, tg_token="", tg_chat_id="",
            probe_fn=lambda: (True, "heartbeat ok"),
            heal_fn=lambda: "unused",
            notify_fn=lambda m: sent.append(m) or True,
        )
        check("WD-1 健康状态保持绝对静音", rc == 0 and rep["event"] == "healthy_silent" and len(sent) == 0, str(rep))

        # 2. Unhealthy -> self-heal succeeds -> silent recovery
        calls = {"n": 0}
        def probe_flaky():
            calls["n"] += 1
            return (False, "down") if calls["n"] == 1 else (True, "up after restart")

        rc, rep = wd.run_watchdog(
            host="127.0.0.1", port=0, service="legal-advisor-bot.service",
            state_file=state_file, cooldown_sec=3600, dry_run=False, skip_systemd=False,
            dropbox_marker=None, dropbox_max_age_min=90, tg_token="", tg_chat_id="",
            probe_fn=probe_flaky,
            heal_fn=lambda: "restarted",
            notify_fn=lambda m: sent.append(m) or True,
        )
        check("WD-2 异常自愈成功且不打扰", rc == 0 and rep["event"] == "self_healed" and len(sent) == 0, str(rep))

        # 3. Unhealthy & self-heal fails -> alert sent ONCE
        rc, rep = wd.run_watchdog(
            host="127.0.0.1", port=0, service="legal-advisor-bot.service",
            state_file=state_file, cooldown_sec=3600, dry_run=False, skip_systemd=False,
            dropbox_marker=None, dropbox_max_age_min=90, tg_token="", tg_chat_id="",
            probe_fn=lambda: (False, "bot dead"),
            heal_fn=lambda: "restart failed",
            notify_fn=lambda m: sent.append(m) or True,
        )
        check("WD-3 首次自愈失败静默复查", rc == 1 and rep["event"] == "waiting_for_recheck" and not sent, str(rep))

        # 4. Immediate second failure within cooldown -> duplicate alert suppressed
        rc, rep = wd.run_watchdog(
            host="127.0.0.1", port=0, service="legal-advisor-bot.service",
            state_file=state_file, cooldown_sec=3600, dry_run=False, skip_systemd=False,
            dropbox_marker=None, dropbox_max_age_min=90, tg_token="", tg_chat_id="",
            probe_fn=lambda: (False, "bot still dead"),
            heal_fn=lambda: "restart failed",
            notify_fn=lambda m: sent.append(m) or True,
        )
        check("WD-4 持续异常只说影响和处理办法", rc == 1 and rep["event"] == "alert_sent" and len(sent) == 1
              and sent[0].startswith("从") and "回复" in sent[0] and "service" not in sent[0], str(rep))

        # 5. Service comes back healthy after outage -> sends 1 recovery notice
        rc, rep = wd.run_watchdog(
            host="127.0.0.1", port=0, service="legal-advisor-bot.service",
            state_file=state_file, cooldown_sec=3600, dry_run=False, skip_systemd=False,
            dropbox_marker=None, dropbox_max_age_min=90, tg_token="", tg_chat_id="",
            probe_fn=lambda: (True, "back online"),
            heal_fn=lambda: "unused",
            notify_fn=lambda m: sent.append(m) or True,
        )
        check("WD-5 故障恢复静默", rc == 0 and rep["event"] == "recovered" and len(sent) == 1, str(rep))

        # 6. Dropbox marker missing -> detected unhealthy cleanly
        ok_db, msg_db = wd.probe_dropbox_freshness(tmp / "nonexistent_marker", max_age_min=60)
        check("WD-6 Dropbox 同步失联检测", (not ok_db) and "missing" in msg_db, msg_db)

        # A failed sync needs an alert, but restarting the bot cannot repair it.
        restarts = []
        sync_alerts = []
        with patch.object(wd, "probe_systemd", return_value=(True, "service active")):
            rc_sync, rep_sync = wd.run_watchdog(
                host="127.0.0.1", port=0, service="legal-advisor-bot.service",
                state_file=tmp / "sync_state.json", cooldown_sec=3600, dry_run=False, skip_systemd=False,
                dropbox_marker=tmp / "nonexistent_marker", dropbox_max_age_min=90, tg_token="", tg_chat_id="",
                heal_fn=lambda: restarts.append(True) or "restarted",
                notify_fn=lambda m: sync_alerts.append(m) or True,
            )
        check("WD-6b 同步异常保留告警且不重启健康的 Bot",
              rc_sync == 1 and not restarts and not sync_alerts,
              str(rep_sync))

        # 7. Channel session state probe catches AUTH_REQUIRED and passes AUTH_OK
        sdir = tmp / "sessions"
        sdir.mkdir()
        (sdir / "womail.session.json").write_text(json.dumps({"channel": "womail", "status": "AUTH_OK"}), encoding="utf-8")
        ok_s1, msg_s1 = wd.probe_session_states(sdir)
        check("WD-7a 渠道会话正常探测通过", ok_s1 and "1 tracked" in msg_s1, msg_s1)

        (sdir / "court_online.session.json").write_text(json.dumps({"channel": "court_online", "status": "AUTH_REQUIRED"}), encoding="utf-8")
        ok_s2, msg_s2 = wd.probe_session_states(sdir)
        check("WD-7b 渠道会话过期准确告警", (not ok_s2) and "court_online=AUTH_REQUIRED" in msg_s2, msg_s2)

        # 8. Dead-man switch: the probe pings the Cloudflare worker, which alerts when the pings stop
        dm_pings: list[str] = []
        rc_dm, rep_dm = wd.run_watchdog(
            host="127.0.0.1", port=0, service="legal-advisor-bot.service",
            state_file=tmp / "wd_dm_state.json", cooldown_sec=3600, dry_run=False, skip_systemd=False,
            dropbox_marker=None, dropbox_max_age_min=90, tg_token="", tg_chat_id="",
            probe_fn=lambda: (True, "heartbeat ok"),
            heal_fn=lambda: "unused",
            notify_fn=lambda m: True,
            deadman_fn=lambda d: (dm_pings.append(d) is None, "http_200"),
        )
        check(
            "WD-9 健康巡检成功时主动向外部死人开关推送心跳",
            rc_dm == 0 and len(dm_pings) == 1 and rep_dm.get("deadman_ping", {}).get("note") == "http_200",
            str(rep_dm),
        )

        # WD-10: probe_bridge_in_flight detects long-stuck in_flight_batch while allowing active turns
        import time as _time
        bstate_idle = tmp / "bridge_idle.json"
        bstate_idle.write_text(json.dumps({"in_flight_batch": None}), encoding="utf-8")
        ok_idle, msg_idle = wd.probe_bridge_in_flight(bstate_idle, max_age_min=20)

        bstate_active = tmp / "bridge_active.json"
        bstate_active.write_text(
            json.dumps({"in_flight_batch": [{"text": "hi"}], "in_flight_started_at": int(_time.time()) - 120}),
            encoding="utf-8",
        )
        ok_active, msg_active = wd.probe_bridge_in_flight(bstate_active, max_age_min=20)

        bstate_stuck = tmp / "bridge_stuck.json"
        bstate_stuck.write_text(
            json.dumps({"in_flight_batch": [{"text": "hi"}], "in_flight_started_at": int(_time.time()) - 1800}),
            encoding="utf-8",
        )
        ok_stuck, msg_stuck = wd.probe_bridge_in_flight(bstate_stuck, max_age_min=20)
        check(
            "WD-10 Watchdog 检出长时间滞留的 in_flight_batch 且不误杀正常处理中的回合",
            ok_idle and ok_active and (not ok_stuck) and "stuck" in msg_stuck,
            f"idle=({ok_idle},{msg_idle}) active=({ok_active},{msg_active}) stuck=({ok_stuck},{msg_stuck})",
        )

        # WD-11: Failed oneshot timer units alert without restarting healthy bot and keep deadman ping alive
        class _FakeProc:
            def __init__(self, stdout: str, rc: int = 0) -> None:
                self.stdout = stdout
                self.stderr = ""
                self.returncode = rc

        def _fake_systemctl_oneshot(cmd, **_kw):
            unit = cmd[-1]
            if unit == "sms-daily-advisor.service":
                return _FakeProc("failed\n", 0)
            return _FakeProc("inactive\n", 1)

        with patch.object(wd.subprocess, "run", side_effect=_fake_systemctl_oneshot):
            os_ok, os_msg = wd.probe_failed_oneshot_units(["deadline-watch.service", "sms-daily-advisor.service"])

        check("WD-10b failed unit identified privately", not os_ok and "sms-daily-advisor.service=failed" in os_msg)
        check_oneshot(tmp, check)

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\nWATCHDOG SUMMARY: {passed}/{len(results)} tests passed")
    if passed != len(results):
        sys.exit(1)


def check_oneshot(tmp, check):
    os_restarts: list[bool] = []
    os_alerts: list[str] = []
    os_dm: list[str] = []
    args = dict(
        host="127.0.0.1", port=0, service="legal-advisor-bot.service",
        state_file=tmp / "oneshot_wd_state.json", cooldown_sec=3600, dry_run=False, skip_systemd=False,
        dropbox_marker=None, dropbox_max_age_min=90, tg_token="", tg_chat_id="",
        probe_fn=lambda: (True, "bot healthy"),
        heal_fn=lambda: os_restarts.append(True) or "restarted",
        notify_fn=lambda m: os_alerts.append(m) or True,
        deadman_fn=lambda d: (os_dm.append(d) is None, "http_200"),
        oneshot_units=["deadline-watch.service", "sms-daily-advisor.service"],
        oneshot_probe_fn=lambda: (False, "oneshot units failed: sms-daily-advisor.service=failed"),
    )
    wd_svc_txt = (ROOT / "deploy/legal-advisor-watchdog.service").read_text(encoding="utf-8")
    with patch.object(wd, "_run_id", side_effect=["1", "1", "2", "2"]), patch.object(wd, "_retry", return_value="queued") as retry:
        first, repeat = wd.run_watchdog(**args), wd.run_watchdog(**args)
        check("WD-11 retry once and distinguish polling from another run",
              first[0] == repeat[0] == 0 and not os_alerts and not os_restarts
              and retry.call_count == 1 and len(os_dm) == 2 and repeat[1]["deadman_ping"]["ok"]
              and "--watch-oneshot-units deadline-watch.service,sms-daily-advisor.service" in wd_svc_txt)
        failed, stale = wd.run_watchdog(**args), wd.run_watchdog(**args)
        check("WD-12 only a second failed invocation alerts, once",
              failed[0] == 1 and len(os_alerts) == 1 and "整理短信" in os_alerts[0]
              and "service" not in os_alerts[0] and os_alerts[0].count("。") == 1
              and stale[1]["event"] == "alert_suppressed_oneshot_dedup")
    args["oneshot_probe_fn"] = lambda: (True, "inactive")
    check("WD-13 recovery clears failure silently", wd.run_watchdog(**args)[0] == 0 and len(os_alerts) == 1)
    check_unstarted(args, os_alerts, check)


def check_unstarted(args, os_alerts, check):
    args["oneshot_probe_fn"] = lambda: (False, "oneshot units failed: sms-daily-advisor.service=failed")
    with patch.object(wd, "_run_id", return_value="7"), patch.object(wd, "_retry", return_value="start failed (1)"):
        first, again = wd.run_watchdog(**args), wd.run_watchdog(**args)
    check("WD-14 a retry that cannot start is reported at the next probe", first[0] == 0 and again[0] == 1
          and len(os_alerts) == 2)
    item = dict(since=1000, stamp="7", retry="queued")
    check("WD-15 a queued retry that never ran is reported after an hour",
          not wd._failed_again(item, "7", 1600) and wd._failed_again(item, "7", 4600))


if __name__ == "__main__":
    run_tests()
