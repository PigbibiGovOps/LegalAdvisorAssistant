import isolated_home  # noqa: F401
import json
import os
import threading
import time
from pathlib import Path
from unittest.mock import patch

import followup_runner
import followup_store as store
import wait_bridge_idle as drain
import watchdog_check as watchdog
from parallel_worker_pool import ParallelWorkerPool


def check_alerts(root, check):
    sent = []
    now = int(time.time())
    target = store.path()

    def probe(at):
        with patch.object(time, "time", return_value=at):
            return watchdog.run_watchdog(
                host="", port=0, service="", state_file=root / "health.json", cooldown_sec=3600,
                dry_run=False, skip_systemd=False, dropbox_marker=None, dropbox_max_age_min=30,
                tg_token="", tg_chat_id="", probe_fn=lambda: (True, "ok"),
                heal_fn=lambda: check("FU healthy service should never restart", False),
                notify_fn=lambda msg: sent.append(msg) or True,
            )

    check("FU missing store stays absent and quiet", probe(now)[0] == 0 and not target.exists())
    with patch.object(time, "time", return_value=now):
        store.execute("add", kind="work", goal="synthetic work", at=now + 60)
        store.execute("add", kind="remind", goal="synthetic goal", at=now + 90)
    check("FU watchdog ignores work and exactly 15 minutes", probe(now + 990)[0] == 0 and not sent)
    rc, report = probe(now + 991)
    check("FU late reminder alerts without contents", rc == 1 and not report["notified"]
          and probe(now + 992)[1]["notified"] and "提醒" in sent[-1] and "synthetic" not in sent[-1])
    check("FU cooldown reused", probe(now + 992)[1]["event"] == "alert_suppressed_cooldown")
    store.execute("cancel", 2)
    check("FU closed reminder clears alert", probe(now + 993)[1]["event"] == "recovered")
    target.write_text("{")
    check("FU unreadable store alerts without repair", probe(now + 994)[0] == 1 and probe(now + 995)[1]["notified"]
          and "读取" in sent[-1] and target.read_text() == "{")


def check_drain(root, check):
    now = store.parse_time("2027-03-02 12:00")
    with patch.object(time, "time", return_value=now - 100):
        store.execute("add", kind="work", goal="synthetic", at=now)
    entered = threading.Event()
    release = threading.Event()

    def run(cmd, cwd):
        entered.set()
        release.wait(timeout=5)
        return 0, "[SILENT]", ""

    status = root / "workers.json"
    pool = ParallelWorkerPool(max_workers=1, status_path=status)
    args = dict(chat_id="owner", workspace=root, agy_bin="agy", mode=None, model=None,
                extra_dirs=[], send_text_fn=lambda *_: None, exec_agy_fn=run,
                challenge_store=type("Challenges", (), {"get_active": lambda self: None})())
    runner = followup_runner.Runner(pool, lambda *_: None, dict, args, clock=lambda: now)
    paths = dict(state_file=root / "state", challenge_file=root / "auth", check_commit_proc=False)
    with patch.dict(os.environ, PARALLEL_WORKERS_STATUS_FILE=str(status)):
        try:
            runner.tick()
            check("FU active follow-up blocks restart", entered.wait(2) and drain.is_bridge_busy(**paths)[0])
            check("FU drain respects timeout", not drain.wait_until_idle(**paths, timeout_seconds=0))
        finally:
            release.set()
            pool.wait_all()
        check("FU drain sees worker exit", drain.wait_until_idle(**paths, timeout_seconds=0))
        status.write_text(json.dumps({"active": 1, "updated_at": time.time() - 3100}))
        check("FU stale worker status ignored", not drain.is_bridge_busy(**paths)[0])
        status.write_text(json.dumps({"active": 1, "updated_at": time.time()}))
        ParallelWorkerPool(max_workers=1, status_path=status)
        check("FU restart clears workers of the previous process", not drain.is_bridge_busy(**paths)[0])


def run(root: Path, check):
    import backup_checks
    backup_checks.run(root, check)
    import host_health_checks
    host_health_checks.run(root, check)
    for test in (check_alerts, check_drain):
        with patch.dict(os.environ, FOLLOWUPS_FILE=str(root / (test.__name__ + ".json"))):
            test(root, check)
