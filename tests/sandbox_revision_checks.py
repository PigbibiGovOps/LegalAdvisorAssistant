"""Regression checks for the owner-confirmed sandbox review decisions."""
import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import agent_launcher as launcher
from approval_store import ApprovalStore
import broker_client as client
import broker_jobs as jobs
from broker_notice import resolve_and_notify
from broker_policy import Refused, operation
from broker_files import Snapshot
import sandbox_check
import telegram_agy_bridge as bridge


def check_workspace_access(home, ws, check):
    import case_state
    import portal_playbooks
    import deadline_watch
    import tg_client
    source = home / "sample.md"
    source.write_text("sample")
    # Only real workspace entries may act as inputs. Published outputs can replace links.
    for mode in ("on", "off"):
        folder = ws / mode
        folder.mkdir()
        compact = folder / "MEMORY_COMPACT.md"
        compact.write_text("previous")
        backup = folder / "MEMORY_COMPACT.md.bak"
        backup.symlink_to(source)
        transcript = folder / "cid/.system_generated/logs/transcript.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.symlink_to(source)
        with patch.dict(os.environ, ADVISOR_AGENT_SANDBOX=mode):
            bridge.compact_memory_silently({"conversation_id": "cid"}, workspace=folder, agy_bin="agy",
                                          model=None, mode=None, exec_agy_fn=lambda *_: (1, "", ""))
            check(f"R2 compact backup and transcripts {mode}", source.read_text() == "sample"
                  and backup.read_text() == "previous" and not backup.is_symlink()
                  and bridge._transcript_size_bytes("cid", brain_root=folder) == 0)
            store = case_state.CaseStateStore(folder / "cases")
            record = store.create(case_id="demo", title="示例")
            (store.base_dir / "another.json").symlink_to(store.base_dir / "demo.json")
            digest = folder / "ACTIVE_CASES_DIGEST.md"
            playbook = folder / "PORTAL_PLAYBOOKS.md"
            for dest in (digest, playbook):
                dest.symlink_to(source)
            store.write_digest(digest)
            portal_playbooks.sync_playbooks_markdown(store_path=folder / "book.json", md_path=playbook)
            try:
                store.get("another")
            except case_state.CaseStateError:
                refused = True
            else:
                refused = False
            check(f"R2 case state, digest and playbook {mode}", record["case_id"] == "demo" and refused
                  and not digest.is_symlink() and not playbook.is_symlink() and source.read_text() == "sample")
            ledger = folder / "ledger.md"
            ledger.symlink_to(source)
            with patch.object(deadline_watch, "parse_ledger_deadlines", return_value=[]) as parse:
                bridge._collect_upcoming_cases_and_deadlines(case_state_dir=store.base_dir, ledger_path=ledger)
            check(f"R2 overview ignores linked ledger {mode}", not parse.called)
            with patch.object(tg_client, "tg_call", return_value={"result": {"file_path": "doc.txt"}}), \
                 patch.object(tg_client.urllib.request, "urlopen", return_value=io.BytesIO(b"file")), \
                 patch.object(tg_client.time, "time", return_value=1):
                inbox = folder / "inbox"
                inbox.mkdir()
                link = inbox / "1000_file_doc.txt"
                link.symlink_to(source)
                saved = tg_client.tg_download_file("sample", "file", inbox, "unused")
                check(f"R2 inbox atomic download {mode}", saved == link and not saved.is_symlink()
                      and saved.read_bytes() == b"file" and source.read_text() == "sample")


def check_seed_and_sync(home, ws, check):
    from trusted_files import seed_memory
    source = home / "seed.md"
    source.write_text("seed")
    memory = ws / "MEMORY.md"
    memory.unlink(missing_ok=True)  # an earlier real bwrap run writes this file
    seed_memory(memory, source)
    source.write_text("updated")
    seed_memory(memory, source)
    check("R2 deployment preserves existing memory", memory.read_text() == "seed")
    check_confined_sync(home, check)


def check_confined_sync(home, check):
    """A planted link must not carry cloud content out of, or private files into, the case folder."""
    import rclone_confined
    if not shutil.which("bwrap", path="/usr/bin:/bin"):
        print("[SKIP] R2 confined sync: bubblewrap is not installed")
        return
    root = home / "confined"
    cases, outbox, conf, victim = (root / name for name in ("cases", "outbox", "rclone", "victim"))
    for path in (cases, outbox, conf, victim):
        path.mkdir(parents=True)
    (conf / "rclone.conf").write_text("sample")
    (victim / "secret").write_text("private")
    (cases / "planted").symlink_to(victim)
    (cases / "ledger.md").symlink_to(victim / "secret")
    tool = root / "tool"
    tool.write_text("#!/bin/sh\ncd " + shlex.quote(str(cases)) + "\necho written > planted/new\ncat ledger.md\n"
                    "echo ok > normal.md\ncat \"$2\" > /dev/null && echo config-ok\n")
    tool.chmod(0o755)
    with patch.dict(os.environ, RCLONE_CONFIG=str(conf / "rclone.conf")):
        cmd = rclone_confined.command(str(tool), str(cases), str(outbox), ["copy"])
    if subprocess.run([cmd[0], "--unshare-user", "--ro-bind", "/", "/", "--", "true"], capture_output=True).returncode:
        print("[SKIP] R2 confined sync: user namespaces unavailable")
        return
    proc = subprocess.run(cmd, capture_output=True, text=True)
    check("R2 confined sync cannot follow links out of the case folder",
          not (victim / "new").exists() and "private" not in proc.stdout and "config-ok" in proc.stdout
          and (cases / "normal.md").read_text() == "ok\n", proc.stderr[:200])


def check_code_independence(home, check):
    with patch.dict(os.environ, APPROVAL_STORE_DIR=str(home / "code-view"), ADVISOR_BROKERED="1"):
        store = ApprovalStore()
        rec = store.create(channel="womail", target_label="示例", summary="示例", payload={}, gate_report={"passed": True})
        summary = "确认码：" + rec["confirm_code"]
        rec["summary"] = summary
        store._write(rec)
        cmd = [sys.executable, str(Path(bridge.__file__).with_name("advisor_ops.py")), "list-approvals"]
        direct = json.loads(subprocess.check_output(cmd))
        reply = jobs.execute(operation("advisor_ops", ["list-approvals"]), "")
        check("R4 broker and CLI preserve caller numbers without owner fields",
              json.loads(reply["stdout"]) == direct and direct[0]["summary"] == summary and "confirm_code" not in direct[0])


def check_reconciliation(home, ws, check):
    store = ApprovalStore(home / "resolution")
    rec = store.create(channel="womail", target_label="示例", summary="示例核实", payload={}, gate_report={"passed": True})
    aid = rec["approval_id"]
    store.mark_unknown(aid, "示例")
    args = SimpleNamespace(approval_id=aid, outcome="not_submitted", note="已核查", receipt_no="演示")
    with patch.dict(os.environ, ADVISOR_BROKERED="1", TELEGRAM_BOT_TOKEN="demo", TELEGRAM_CHAT_ID="demo"), \
         patch("broker_notice.tg_send_text") as sent:
        card = resolve_and_notify(store, args)
        check("R5 new owner card retains duplicate protection", card["status"] == "PENDING"
              and card["confirm_code"] in sent.call_args.args[-1] and card["confirm_code"] != rec["confirm_code"]
              and store.get(aid)["status"] == "SUBMISSION_UNKNOWN")
    if card["status"] != "PENDING":
        return
    calls = Mock()
    def reply(chat, text):
        bridge.handle_message_batch([{"chat": {"id": chat}, "text": text}], allowed_chat_id="111", state={},
                                    workspace=ws, agy_bin="agy", model=None, mode=None, send_text_fn=calls,
                                    approval_store=store, exec_agy_fn=Mock(side_effect=AssertionError),
                                    commit_fn=Mock(side_effect=AssertionError))
    reply(222, card["confirm_code"])
    reply(111, "0000")
    check("R5 only the owner code applies", store.get(aid)["status"] == "SUBMISSION_UNKNOWN")
    reply(111, card["confirm_code"])
    check("R5 owner reply reconciles without submitting", store.get(aid)["receipt"].get("not_submitted")
          and store.get(card["approval_id"])["status"] == "SUBMITTED" and "确认未提交" in calls.call_args.args[-1])


def check_notice_retry(home, check):
    store = ApprovalStore(home / "retry")
    rec = store.create(channel="womail", target_label="示例", summary="示例核实", payload={}, gate_report={"passed": True})
    aid = rec["approval_id"]
    store.mark_unknown(aid, "示例")
    args = SimpleNamespace(approval_id=aid, outcome="submitted", note="已核实", receipt_no="示例回执")
    with patch.dict(os.environ, ADVISOR_BROKERED="1", TELEGRAM_BOT_TOKEN="demo", TELEGRAM_CHAT_ID="demo"), \
         patch("broker_notice.tg_send_text", side_effect=OSError):
        resolve_and_notify(store, args)
    import approval_reconciliation
    sent = Mock()
    restarted = ApprovalStore(store.store_dir)
    approval_reconciliation.retry_notices(restarted, sent)
    approval_reconciliation.retry_notices(restarted, sent)
    check("R7 completed reconciliation retries only the pending notice", sent.call_count == 1
          and args.receipt_no in sent.call_args.args[0] and restarted.get(aid)["status"] == "SUBMITTED")


def check_state_mount(home, ws, check):
    state = home / "separate-state"
    with patch.dict(os.environ, LEGAL_CASE_STATE_DIR=str(state)):
        mounts = launcher.user_mounts(ws, Path("/usr/bin/python3"))
        check("R6 intake and reminder share configured state", launcher.sandbox_env(ws).get("LEGAL_CASE_STATE_DIR") == str(state)
              and any(mounts[i:i+3] == ["--bind", str(state), str(state)] for i in range(len(mounts))))
    with patch.dict(os.environ, LEGAL_CASE_STATE_DIR=str(ws / "state")):
        check("R6 nested state uses workspace mount", str(ws / "state") not in launcher.user_mounts(ws, Path("/usr/bin/python3")))


def check_queued_job(home, ws, check):
    inbox = ws / "inbox"
    doc = inbox / "petition.txt"
    doc.write_text("sample")
    payload = inbox / "petition.json"
    payload.write_text(json.dumps({"attachments": [str(doc)]}))
    queue = home / "queue-retention.json"
    with patch.dict(os.environ, PETITION_QUEUE_FILE=str(queue)):
        op = operation("petition_queue", ["enqueue", "--target-organ", "示例", "--summary", "示例", "--payload-json", str(payload)])
        reply = jobs.execute(op, "")
        item = json.loads(reply["stdout"])["item"]
        frozen = Path(item["payload"]["attachments"][0])
        job = frozen.parents[1]
        os.utime(job, (time.time() - jobs.DAY * 3,) * 2)
        jobs.prune(time.time())
        check("R8 queued petition keeps frozen attachment", frozen.is_file())
        item["status"] = "CANCELLED"
        queue.write_text(json.dumps([item]))
        jobs.prune(time.time())
        check("R8 cancellation releases unreferenced job", not job.exists())


def check_search_option(check):
    query = operation("case_search_index", ["search", "-q", "示例"])
    check("R9 documented short search option", query.argv() == ["search", "--query", "示例"])


def check_captcha_option(check):
    captcha = operation("captcha_solver", ["--image", "/sample.png", "--show-code"])
    check("R10 image answer option", "--show-code" in captcha.argv())


def check_handoff_refusal(check):
    try:
        operation("advisor_ops", ["prefill-takeover"])
    except Refused as exc:
        message = str(exc)
    else:
        message = ""
    check("R11 refused handoff names available alternatives", all(word in message for word in ("prepare-web", "确认卡", "login", "扫码")))


def check_login_timeout(check):
    login = operation("advisor_ops", ["login-takeover", "--ttl=600"])
    connection = Mock()
    with patch.object(client.socket, "socket", return_value=contextlib.nullcontext(connection)), \
         patch.object(connection, "makefile", return_value=io.BytesIO(b'{}\n')):
        client.request("sample", "advisor_ops", login.argv())
    check("R12 broker and socket cover owner TTL", login.timeout() > 600
          and connection.settimeout.call_args.args[0] > login.timeout())


def check_spec_round_trip(home, ws, check):
    document = ws / "inbox/slot.txt"
    document.write_text("sample")
    spec = {"steps": [{"action": "upload", "selector": "//input[@type='file']", "files": [str(document)]},
                      {"action": "fill", "selector": "//input", "value": "/plain/text"}]}
    requested = ws / "outbound/planned.json"
    requested.write_text("old")
    with patch.dict(os.environ, ADVISOR_BROKER_SOCKET="sample"), \
         patch.object(client, "request", return_value=jobs.result(0, json.dumps({"ok": True, "spec": spec}))), \
         contextlib.redirect_stdout(io.StringIO()) as out:
        try:
            client.maybe_delegate("advisor_ops", ["plan-web-form", "--out-spec", str(requested)])
        except SystemExit as exc:
            rc = exc.code
    check("R14 client publishes at requested path", rc == 0 and json.loads(out.getvalue()).get("out_spec") == str(requested)
          and json.loads(requested.read_text()) == spec)
    check_frozen_spec(home, requested, document, spec, check)


def check_frozen_spec(home, requested, document, spec, check):
    with tempfile.TemporaryDirectory(dir=home) as job:
        snapshot = Snapshot(Path(job))
        argv = snapshot.arguments(operation("advisor_ops", ["prepare-web", "--spec-json", str(requested)]))
        steps = json.loads(Path(argv[-1]).read_text())["steps"]
        copied = Path(steps[0]["files"][0])
        check("R13 XPath and literal fields survive freezing", steps[0]["selector"] == spec["steps"][0]["selector"]
              and steps[1] == spec["steps"][1] and copied.is_relative_to(job) and copied.read_bytes() == document.read_bytes())


def check_configured_browser(home, check):
    config = home / ".gemini/config/mcp_config.json"
    config.parent.mkdir(exist_ok=True, parents=True)
    config.write_text(json.dumps({"mcpServers": {"playwright": {"command": "npx", "args": ["@playwright/mcp"]}}}))
    with patch.object(sandbox_check, "installation", return_value=None), \
         patch.object(sandbox_check, "measure", return_value=dict.fromkeys(sandbox_check.CHECKS, True)), \
         contextlib.redirect_stdout(io.StringIO()) as out:
        rc = sandbox_check.check()
    check("R15 configured browser requires pinned install", rc != 0 and "MCP browser: CONFIGURED BUT NOT PINNED" in out.getvalue().splitlines() and any(
        "npm install" in line and "@playwright/mcp@0.0.68" in line
        for line in out.getvalue().splitlines()))


def run(home, ws, check):
    check_workspace_access(home, ws, check)
    check_seed_and_sync(home, ws, check)
    check_code_independence(home, check)
    check_reconciliation(home, ws, check)
    check_notice_retry(home, check)
    check_state_mount(home, ws, check)
    check_queued_job(home, ws, check)
    check_search_option(check)
    check_captcha_option(check)
    check_handoff_refusal(check)
    check_login_timeout(check)
    check_spec_round_trip(home, ws, check)
    check_configured_browser(home, check)
