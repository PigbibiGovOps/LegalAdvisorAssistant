#!/usr/bin/env python3
"""Regression tests for case state, legal deadline arithmetic, and evidence indexing."""
from __future__ import annotations

import isolated_home  # noqa: F401  (must stay first)
import datetime as dt
import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import case_state as cs  # noqa: E402
import evidence_index as ei  # noqa: E402
import legal_deadlines as ld  # noqa: E402


def run_tests() -> None:
    results: list[tuple[str, bool, str]] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        results.append((name, cond, detail))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        store = cs.CaseStateStore(tmp / "cases")

        rec = store.create(case_id="case-2026-001", title="测试案件", track="judicial", stage="intake")
        check("CASE-1 建档写入阶段/轨道/初始事件", rec["stage"] == "intake" and len(rec["events"]) == 1, str(rec["case_id"]))
        try:
            store.create(case_id="case-2026-001", title="重复")
        except cs.CaseStateError:
            dup_ok = True
        else:
            dup_ok = False
        check("CASE-2 默认拒绝重复建档", dup_ok, "")
        try:
            store.create(case_id="../escape", title="x")
        except cs.CaseStateError:
            id_ok = True
        else:
            id_ok = False
        check("CASE-3 拒绝路径穿越式 case_id", id_ok, "")

        store.update("case-2026-001", stage="drafting", title="测试案件（更新）")
        store.add_event("case-2026-001", event_type="official_reply", summary="收到补正通知", source="court_online")
        store.add_deadline("case-2026-001", name="补正截止", date="2026-12-20", kind="natural", source="court_online")
        store.add_evidence("case-2026-001", evidence_id="ev_test", path="/tmp/a.pdf", sha256="a" * 64, size=10, kind="pdf", label="证据1")
        store.set_next_action("case-2026-001", action="起草补正说明", owner="advisor", due="2026-12-18")
        summary = store.summary("case-2026-001")
        check(
            "CASE-4 事件/期限/证据/下一步可增量更新",
            summary["stage"] == "drafting"
            and summary["evidence_count"] == 1
            and len(summary["open_deadlines"]) == 1
            and len(summary["open_actions"]) == 1
            and summary["last_event"]["type"] == "official_reply",
            json.dumps(summary, ensure_ascii=False)[:200],
        )
        store.complete_action("case-2026-001", 0)
        check("CASE-5 完成下一步动作", store.summary("case-2026-001")["open_actions"] == [], "")
        check("CASE-6 list 返回案件摘要", len(store.list()) == 1 and store.list()[0]["case_id"] == "case-2026-001", "")
        open_dl = store.open_deadlines(dt.date(2026, 12, 10))
        check(
            "CASE-7 开放期限供巡检消费且带 days_left",
            len(open_dl) == 1 and open_dl[0]["days_left"] == 10 and "测试案件" in open_dl[0]["summary"],
            str(open_dl),
        )

        civil = ld.deadline_for("civil_appeal", "2026-12-10")
        ruling = ld.deadline_for("ruling_appeal", "2026-12-10")
        check("DL-1 民事上诉15日/裁定上诉10日", civil["due"] == "2026-12-25" and (ruling["due"], ruling["nominal"]) == ("2026-12-21", "2026-12-20"), f"{civil['due']} {ruling['due']}")
        check("DL-2 工作日跳过周末", ld.add_working_days(dt.date(2026, 12, 11), 1).isoformat() == "2026-12-14", "")
        cal = ld.Calendar(holidays=frozenset({dt.date(2026, 12, 14)}))
        check("DL-3 法定节假日顺延", ld.add_working_days(dt.date(2026, 12, 11), 1, cal).isoformat() == "2026-12-15", "")
        check("DL-4 月末月份顺延不溢出", ld.add_months(dt.date(2026, 1, 31), 6).isoformat() == "2026-07-31" and ld.add_months(dt.date(2026, 8, 31), 6).isoformat() == "2027-02-28", "")
        official = ld.Calendar.load(ROOT / "config" / "legal_calendar.json")
        check(
            "DL-6 2026官方节假日/调休补班生效",
            not official.is_working_day(dt.date(2026, 2, 17))
            and official.is_working_day(dt.date(2026, 2, 14))
            and official.is_working_day(dt.date(2026, 2, 28))
            and official.is_working_day(dt.date(2026, 1, 4))
            and ld.add_working_days(dt.date(2026, 4, 3), 1, official).isoformat() == "2026-04-07",
            "",
        )
        try:
            ld.parse_date("2026-13-01")
        except ld.DeadlineError:
            bad_date = True
        else:
            bad_date = False
        check("DL-5 非法日期拒绝", bad_date, "")

        # Evidence index
        a = tmp / "证据1.pdf"
        a.write_bytes(b"same-content")
        b = tmp / "证据1副本.pdf"
        b.write_bytes(b"same-content")
        c = tmp / "录音.m4a"
        c.write_bytes(b"audio-content")
        idx_path = tmp / "evidence" / "case-2026-001.json"
        idx_path.parent.mkdir(parents=True)
        first = ei.index_paths([a, b, c], index_path=idx_path)
        second = ei.index_paths([a], index_path=idx_path)
        entries = json.loads(idx_path.read_text(encoding="utf-8"))["entries"]
        check(
            "EV-1 同内容文件按SHA去重并分类",
            first["added"] == 2
            and first["duplicates"] == 1
            and second["added"] == 0
            and second["duplicates"] == 1
            and len(entries) == 2
            and {e["kind"] for e in entries} == {"pdf", "audio"},
            f"first={first['added']}/{first['duplicates']} second={second['added']}/{second['duplicates']}",
        )
        check(
            "EV-2 复本标记 duplicate_of，原文件保留路径",
            any(e.get("duplicate_of") for e in first["entries"]) and all(e["sha256"] for e in entries),
            "",
        )

        # Digest generation: includes active case & upcoming deadline, excludes closed case
        cs_store = cs.CaseStateStore(tmp / "digest_cases")
        cs_store.create(case_id="active-001", title="广州示例在办案", track="judicial", stage="drafting")
        cs_store.add_deadline("active-001", name="举证期", date="2026-12-15")
        cs_store.create(case_id="closed-002", title="已结案示例", track="supervision", stage="closed")
        digest_path = cs_store.write_digest(tmp / "ACTIVE_CASES_DIGEST.md", horizon_days=14, today=dt.date(2026, 12, 10))
        digest_txt = digest_path.read_text(encoding="utf-8")
        check(
            "CS-DIGEST 自动生成活跃案件与14天红线只读索引且排除已结案",
            "active-001" in digest_txt and "2026-12-15" in digest_txt and "closed-002" not in digest_txt,
            digest_txt[:160],
        )

        # Cloud sync push-back for ledger and case-state store (copy --update only, never delete)
        sync_home = tmp / "sync_home"
        sync_home.mkdir()
        local_cases = sync_home / "LegalCases"
        state_dir = local_cases / "案件状态"
        state_dir.mkdir(parents=True)
        (local_cases / "案件总台账.md").write_text("# 案件总台账\n", encoding="utf-8")
        (state_dir / "case-001.json").write_text('{"case_id":"case-001"}\n', encoding="utf-8")
        rclone_log = tmp / "rclone.log"
        fake_rclone = tmp / "fake_rclone.sh"
        fake_rclone.write_text(
            "#!/usr/bin/env bash\n"
            "if [ \"${1:-}\" = \"listremotes\" ]; then\n"
            "  printf '%s\\n' \"${FAKE_REMOTE:-gdrive:}\"\n"
            "  exit 0\n"
            "fi\n"
            "printf '%s\\n' \"$*\" >> \"$RCLONE_LOG\"\n",
            encoding="utf-8",
        )
        fake_rclone.chmod(fake_rclone.stat().st_mode | stat.S_IXUSR)

        env = os.environ.copy()
        env.update(
            {
                "HOME": str(sync_home),
                "RCLONE_BIN": str(fake_rclone),
                "RCLONE_LOG": str(rclone_log),
                "LEGAL_CASES_DIR": str(local_cases),
                "ADVISOR_WORKSPACE": str(tmp / "no_ws"),
                "ADVISOR_OUTBOUND_DIR": str(tmp / "no_outbound"),
                "ADVISOR_INBOX_DIR": str(tmp / "no_inbox"),
                "DROPBOX_SYNC_MARKER": str(tmp / "marker"),
                "FAKE_REMOTE": "gdrive:",
            }
        )
        proc = subprocess.run(
            ["bash", str(ROOT / "scripts" / "sync_dropbox.sh")],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        calls = rclone_log.read_text(encoding="utf-8").splitlines() if rclone_log.exists() else []
        check(
            "SYNC-1 pull 模式先拉云端再安全 copy --update 回写台账与案件状态且永不 delete",
            proc.returncode == 0
            and len(calls) == 3
            and calls[0].startswith(f"copy gdrive:法律案件 {local_cases} --update")
            and calls[1].startswith(f"copy {local_cases}/案件总台账.md gdrive:法律案件 --update")
            and calls[2].startswith(f"copy {state_dir} gdrive:法律案件/案件状态 --update")
            and all("--delete" not in c and "sync " not in c for c in calls),
            f"rc={proc.returncode} calls={calls} stderr={proc.stderr.strip()}",
        )

        # Empty ledger must be skipped; dropbox: remote must avoid leading slash mismatch
        (local_cases / "案件总台账.md").write_text("", encoding="utf-8")
        rclone_log.unlink()
        env["FAKE_REMOTE"] = "dropbox:"
        proc2 = subprocess.run(
            ["bash", str(ROOT / "scripts" / "sync_dropbox.sh")],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        calls2 = rclone_log.read_text(encoding="utf-8").splitlines() if rclone_log.exists() else []
        check(
            "SYNC-2 空台账跳过回写且 dropbox: 根路径拼接无多余斜杠",
            proc2.returncode == 0
            and len(calls2) == 2
            and calls2[0].startswith(f"copy dropbox: {local_cases} --update")
            and calls2[1].startswith(f"copy {state_dir} dropbox:案件状态 --update"),
            f"rc={proc2.returncode} calls={calls2} stderr={proc2.stderr.strip()}",
        )

        # Sidecar JSON index written by received_files.py must not be reported as an unreadable case
        (state_dir / "来件归档.json").write_text(json.dumps({"sample_sha": {"case_id": "case-a"}}), encoding="utf-8")
        unreadable_sidecar: list[str] = []
        iterated = list(store.iter_cases(unreadable_sidecar))
        check(
            "CS-SIDECAR 来件归档.json 索引与案件状态同目录共存且不触发 unreadable 误报",
            not unreadable_sidecar and len(iterated) >= 1,
            f"unreadable={unreadable_sidecar}",
        )

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\nCASE_OPS SUMMARY: {passed}/{len(results)} tests passed")
    if passed != len(results):
        sys.exit(1)


if __name__ == "__main__":
    run_tests()
