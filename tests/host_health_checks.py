import isolated_home  # noqa: F401
import datetime as dt
import os
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import deadline_watch
import telegram_agy_bridge
import host_health
import sms_daily_advisor
import watchdog_check as wd


def rounds(root, check):
    notices = []
    heal = Mock()
    def run(name, **kw):
        return wd.run_watchdog("", 0, "", root / name, 3600, False, False, None, 90, "", "",
                               probe_fn=lambda: (True, "ok"), heal_fn=heal,
                               notify_fn=lambda m: notices.append(m) or True, **kw)
    for i, response in enumerate([subprocess.TimeoutExpired("systemctl", 10), FileNotFoundError(),
                                  SimpleNamespace(returncode=1, stdout="unknown", stderr="")]):
        notices.clear()
        def poll():
            return run(f"probe{i}", oneshot_units=["deadline-watch.service"])
        with patch.object(wd.subprocess, "run", side_effect=[response, response, response]):
            first = poll()
            silent = not notices
            later = poll()
            poll()
        check("HEALTH repeated probe failure " + str(i), first[0] == later[0] == 1 and not later[1]["ok"]
              and first[1]["event"] != "healthy_silent" and silent and len(notices) == 1
              and "查不到" in notices[0] and notices[0].count("。") == 1 and not heal.called)
    with patch.object(wd.subprocess, "run", return_value=SimpleNamespace(stdout="inactive", returncode=1)):
        check("HEALTH ordinary idle unit and quiet recovery", poll()[0] == 0 and len(notices) == 1)
    for name, clock, space, expected in [("time", "no", 2**34, "校时"), ("low", "yes", 1024, "空间")]:
        notices.clear()
        with patch.object(host_health.shutil, "disk_usage", return_value=SimpleNamespace(free=space)), \
                patch.object(wd.subprocess, "run", return_value=SimpleNamespace(stdout=clock, returncode=0)):
            first = run(name, check_host=True)
            later = run(name, check_host=True)
            check("HEALTH host recheck " + name, first[0] == later[0] == 1 and not first[1]["notified"]
                  and len(notices) == 1 and expected in notices[0] and not heal.called)
    with patch.object(host_health.shutil, "disk_usage", return_value=SimpleNamespace(free=2**34)), \
            patch.object(wd.subprocess, "run", return_value=SimpleNamespace(stdout="yes", returncode=0)):
        check("HEALTH ordinary host", run("good", check_host=True)[0] == 0)


def file_lists(root, check):
    notices = []
    state = {}
    status = host_health.private_dir() / host_health.LISTS["originals"][0]
    for step, names in enumerate((["a/一.zip"], ["a/一.zip"], ["a/一.zip", "b/二.zip"], ["b/二.zip"], ["b/二.zip"])):
        host_health.files.write_json(status, dict(skipped=names))
        for again in range(2):
            wd._alerts(state, dict(originals=1), lambda m: notices.append(m) or True, 10**6 * (step + 1) + again, 60, False)
    status.unlink()
    check("HEALTH each file is named once, a new one is not lost", len(notices) == 2 and "一.zip" in notices[0]
          and "二.zip" in notices[1] and "一.zip" not in notices[1])


def clocks(root, check):
    now = time.time()
    target = root / "future"
    target.touch()
    os.utime(target, (now + 3600, now + 3600))
    check("HEALTH future sync and heartbeat rejected", not wd.probe_dropbox_freshness(target, 90)[0]
          and not wd.probe_dropbox_freshness(target, 5, "bot heartbeat")[0])
    when = dt.datetime(2027, 1, 2, 0, 20, tzinfo=wd.TZ)
    stamp = when.timestamp()
    for tz in ("UTC", "America/New_York", "Pacific/Auckland"):
        try:
            with patch.dict(os.environ, TZ=tz):
                time.tzset()
                clock = telegram_agy_bridge._format_reset_clock_zh(stamp, now_ts=stamp - 3600)
                start = sms_daily_advisor._today_start_ms(when.astimezone(dt.timezone.utc))
                check("HEALTH Beijing midnight in " + tz, "明" in clock and "00:20" in clock
                      and start == (stamp - 1200) * 1000 and "00点20分" in wd._message("bot", stamp))
        finally:
            time.tzset()


def deployment(check):
    root = Path(wd.__file__).resolve().parents[1]
    watchdog = (root / "deploy/legal-advisor-watchdog.service").read_text()
    check("HEALTH monthly timer and model probe deployed", "--check-host" in watchdog and "--check-agy-auth" in watchdog
          and "dropbox-restore-check.service" in watchdog
          and "*-*-01" in (root / "deploy/dropbox-restore-check.timer").read_text()
          and all("Asia/Shanghai" in line for timer in (root / "deploy").glob("*.timer")
                  for line in timer.read_text().splitlines() if line.startswith("OnCalendar=")))
    check("HEALTH retire unreachable builders and bulk intake",
          not hasattr(deadline_watch, "format_active_summary")
          and not hasattr(deadline_watch, "maybe_build_queued_petition_auth_alert")
          and not (root / "scripts/intake_inbox.py").exists()
          and "intake_inbox.py" not in (root / "scripts/deploy_workspace.sh").read_text())


def run(root, check):
    rounds(root, check)
    clocks(root, check)
    file_lists(root, check)
    deployment(check)
