"""Synthetic broker, launcher, and optional kernel namespace regressions."""
import contextlib
import io
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import agent_broker as broker
import agent_launcher as launcher
import broker_client as client
import broker_jobs as jobs
from approval_store import ApprovalStore
from broker_files import Snapshot, export_file
from broker_policy import Refused, operation
from sandbox_transcript import bounded
import sandbox_health
from sandbox_activation_checks import rework_tests


def denied(fn):
    try:
        fn()
    except (ValueError, OSError):
        return True
    return False


def check_rights(check):
    blocked = {
        "advisor_ops": [["commit"], ["prefill-submit"], ["prefill-submit-sms"], ["prefill-takeover"],
                        ["web-agent", "--approval-id=x"], ["web-agent", "--approval-i", "x"],
                        *[["web-login", f"--{key}-env", "X"] for key in ("pwd", "phone", "user")]],
        "petition_queue": [["dispatch-evening"]],
        "case_search_index": [["index"], ["search", "--db", "/tmp/db"]],
        "captcha_solver": [["--backend", "agy"]],
        "deadline_watch": [[], ["--dismiss", " "], ["--dismiss-date", "today"], ["--check-womail"]],
        "portal_query": [["--output", "out"]], "evidence_guard": [["delete", "--trash-dir", "x"]],
    }
    for tool, attempts in blocked.items():
        check(f"SB refusals for {tool}", all(denied(lambda: operation(tool, a)) for a in attempts))
    check("SB no caller env or cwd", denied(lambda: broker.validate(dict(v=1, tool="portal_query", argv=[], cwd="/"))))
    times = [operation("advisor_ops", a).timeout() for a in (
        ["web-agent"], ["prepare", "--live-prefill"], ["login"], ["check-session"])]
    check("SB operation deadlines", times == [1500, 600, 4200, 180] and operation("advisor_ops", ["web-login","--background"]).timeout() == 330)


def snapshot_tests(home, ws, check):
    inbox = ws / "inbox"
    doc = inbox / "sample.txt"
    doc.write_text("original")
    (inbox / "link").symlink_to(doc)
    (inbox / "linked-dir").symlink_to(inbox)
    cases = home / "LegalCases"
    (home / "archive").mkdir()
    cases.symlink_to(home / "archive")
    (cases / "case.txt").write_text("case")
    job = home / "job"
    job.mkdir()
    snap = Snapshot(job)
    check("SB rejects parent, file link, directory link, outside root",
          all(denied(lambda: snap.freeze(p)) for p in
              (inbox / "../inbox/sample.txt", inbox / "link", inbox / "linked-dir/sample.txt", home / "private")))
    check("SB configured case root may be a symlink", Path(snap.freeze(cases / "case.txt")).read_text() == "case")
    spec = inbox / "spec.json"
    spec.write_text(json.dumps({"steps": [{"files": [str(doc)]}]}))
    payload = inbox / "materials.json"
    payload.write_text(json.dumps({"docs": [str(doc)], "attachments": [str(doc)], "body_file": str(doc),
                                  "upload_map": {"slot": [str(doc)]}, "prefill_spec_json": str(spec)}))
    args = snap.arguments(operation("advisor_ops", ["prepare", "--payload-json", str(payload)]))
    frozen = json.loads(Path(args[-1]).read_text())
    step = json.loads(Path(frozen["prefill_spec_json"]).read_text())["steps"][0]
    doc.write_text("changed")
    names = frozen["docs"] + frozen["attachments"] + [frozen["body_file"]] + frozen["upload_map"]["slot"] + step["files"]
    check("SB nested inputs keep names and original bytes", all(Path(n).name == doc.name and
          Path(n).is_relative_to(job) and Path(n).read_text() == "original" for n in names))
    check("SB unknown host path refused", denied(lambda: snap.rewrite({"other": str(home / "private")}, "--payload-json", True)))
    (ws / "outbound/ops").symlink_to(home)
    check("SB output cannot follow a workspace link", denied(lambda: export_file(doc, "result.txt")))
    (ws / "outbound/ops").unlink()
    check("SB output stays below ops", Path(export_file(doc, "result.txt")).is_relative_to(ws / "outbound/ops"))


def wire_test(home, ws, check):
    payload = ws / "inbox/queue.json"
    payload.write_text(json.dumps({"docs": [str(ws / "inbox/sample.txt")]}))
    argv = ["enqueue", "--target-organ", "示例单位", "--summary", "示例材料", "--payload-json", str(payload)]
    audit = []
    disconnected = threading.Event()

    def execute(op, stdin):
        if not disconnected.wait(5):
            raise RuntimeError("test client did not disconnect")
        return jobs.execute(op, stdin)

    server = SimpleNamespace(execute=execute, audit=lambda *line: audit.append(line))
    message = client.encode(dict(v=1, tool="petition_queue", argv=argv))
    with contextlib.ExitStack() as stack:
        a, b = socket.socketpair()
        stack.enter_context(a)
        stack.enter_context(b)
        try:
            if not hasattr(socket, "SO_PEERCRED"):
                raise PermissionError("SO_PEERCRED unavailable on host OS")
            a.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            b.sendall(message)
        except (PermissionError, OSError):
            # Restricted CI denies socket syscalls. Drive the identical handler
            # with the accepted bytes and a disconnected response stream.
            broken = SimpleNamespace(write=lambda _: (_ for _ in ()).throw(BrokenPipeError()))
            handler = object.__new__(broker.Handler)
            handler.server = server
            handler.request = SimpleNamespace(getsockopt=lambda *_: struct.pack("3i", 0, os.getuid(), 0),
                                              settimeout=lambda _: None)
            handler.rfile, handler.wfile = io.BytesIO(message), broken
            worker = threading.Thread(target=handler.handle)
        else:
            worker = threading.Thread(target=broker.Handler, args=(a, None, server))
        worker.start()
        b.close()
        disconnected.set()
        worker.join(10)
    queue = json.loads((launcher.private() / "petition_queue.json").read_text())
    check("SB disconnected request completes once with frozen input",
          len(queue) == 1 and Path(queue[0]["payload"]["docs"][0]).is_relative_to(launcher.private()))
    check("SB completed request audited once", len(audit) == 1 and audit[0][2] == 0)
    direct_cmd = [sys.executable, str(Path(broker.__file__).with_name("advisor_ops.py")), "list-approvals"]
    direct = subprocess.run(direct_cmd, capture_output=True, text=True)
    remote = jobs.execute(operation("advisor_ops", ["list-approvals"]), "")
    check("SB broker preserves CLI result", remote == jobs.result(direct.returncode, direct.stdout, direct.stderr))


def client_tests(check):
    import turn_guard
    with patch.object(socket, "socket") as sock, patch.object(turn_guard, "page_progress") as event:
        wire = client.encode({"page_done": True}) * 2 + client.encode({"rc": 0})
        sock.return_value.__enter__.return_value.makefile.return_value = io.BytesIO(wire)
        answer = client.request("fixture", "advisor_ops", ["web-agent"])
        check("SB page events separate from final response", event.call_count == 2 and answer == {"rc": 0})
    out, err = io.StringIO(), io.StringIO()
    response = jobs.result(3, "sample output\n", "sample error\n")
    with patch.dict(os.environ, ADVISOR_BROKER_SOCKET="sample"), patch.object(client, "request", return_value=response) as req:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                client.maybe_delegate("captcha_solver", ["--image=sample.png"])
            except SystemExit as exc:
                rc = exc.code
    check("SB CLI retains both streams and status", rc == 3 and out.getvalue() == response["stdout"]
          and err.getvalue() == response["stderr"])
    check("SB CLI absolutizes file flags", req.call_args.args[-1] == ["--image", str(Path.cwd() / "sample.png")])


def launch_setup(home, ws):
    config = launcher.private() / "sandbox-config"
    for p in (launcher.SETTINGS, launcher.MCP_CONFIG):
        (config / p).parent.mkdir(parents=True, exist_ok=True)
        (config / p).write_text("{}")
    for name in launcher.PROTECTED:
        p = ws / name
        if p.suffix == ".md":
            p.touch()
        else:
            p.mkdir(exist_ok=True)
    for name in ("agent_launcher.py", "broker_client.py", "sandbox_health.py", "trusted_runtime.py", "io_utils.py"):
        shutil.copyfile(Path(launcher.__file__).with_name(name), ws / "scripts" / name)
    (launcher.private() / "broker-socket").mkdir(exist_ok=True)
    sandbox_health.record("passed")
    (launcher.private() / "bot.env").write_text("TEST_MARKER=synthetic\n")


def chat_turn(ws, check):
    """The bridge starts the agent through the turn guard, which adds its own mount and variables."""
    import turn_guard
    turn = turn_guard.Turn({"automatic": True, "scope": "court_online", "text": "sample"})
    code = ("import os; from pathlib import Path; p=Path(os.environ['ADVISOR_TURN_DIR']); (p/'seen').write_text('ok'); "
            "assert os.environ['ADVISOR_SCOPE']; assert 'DEMO_SECRET' not in os.environ")
    proc = subprocess.run(**turn.launch(["python3", "-c", code], str(ws), False), capture_output=True, text=True, timeout=30)
    check("SB a real chat turn starts inside the sandbox", proc.returncode == 0
          and (Path(turn.temp.name) / "seen").read_text() == "ok", proc.stderr[-200:])


def check_kernel(ws, check):
    bwrap = shutil.which("bwrap")
    if not bwrap or subprocess.run([bwrap, "--unshare-user", "--unshare-pid", "--ro-bind", "/", "/", "--", "true"],
                                   capture_output=True).returncode:
        print("[SKIP] SB real bwrap: user namespaces unavailable")
        return
    with broker.Server(launcher.private() / "broker-socket/s") as server:
        server.audit = lambda *_: None
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            plain = ["python3", "-c", "import os; from pathlib import Path; "
                     "assert not (Path.home()/'.config/legal-advisor/bot.env').exists(); "
                     "assert 'DEMO_SECRET' not in os.environ; "
                     "p=Path('MEMORY.md.tmp'); p.write_text('ok'); p.replace('MEMORY.md')"]
            res = launcher.run(plain, str(ws), 20)
            check("SB real bwrap, broker preflight and atomic memory replacement",
                  res[0] == 0 and (ws / "MEMORY.md").read_text() == "ok")
            chat_turn(ws, check)
            cmd = ["python3", "-c", "import time, subprocess; from pathlib import Path; "
                   "subprocess.Popen(['sh','-c','sleep 0.35; touch escaped'],start_new_session=True); "
                   "Path('started').touch(); time.sleep(30)"]
            with subprocess.Popen(**launcher.build_launch(cmd, str(ws))) as proc:
                for _ in range(200):
                    if (ws / "started").exists() or proc.poll() is not None:
                        break
                    time.sleep(.01)
                proc.kill()
            time.sleep(0.45)
            check("SB killing launcher kills detached descendants", (ws / "started").exists() and not (ws / "escaped").exists())
        finally:
            server.shutdown()
            worker.join()


def launcher_tests(home, ws, check):
    cmd = ["agy", "-p", "test"]
    for mode in ("", "off"):
        with patch.dict(os.environ, ADVISOR_AGENT_SANDBOX=mode):
            check("SB original argv, cwd and inherited environment " + repr(mode),
                  launcher.build_launch(cmd, str(ws)) == {"args": cmd, "cwd": str(ws)})
    with patch.dict(os.environ, ADVISOR_AGENT_SANDBOX="on", DEMO_SECRET="synthetic-private-value"):
        res = launcher.run(cmd, str(ws), 5)
        check("SB unprovisioned mode fails closed", res == (launcher.UNAVAILABLE, "", launcher.NOTICE))
        launch_setup(home, ws)
        with patch.object(shutil, "which", return_value="/usr/bin/bwrap"):
            plan = launcher.build_launch(["agy", "-p", "synthetic-private-value"], str(ws), reminder=True)
        check("SB secret-free outer env and command line", "synthetic-private-value" not in repr(plan)
              and "DEMO_SECRET" not in repr(plan) and plan["args"][plan["args"].index("--chdir")+1] == "/tmp/reminder")
        prefix = plan["args"][:plan["args"].index("--")]
        host_flags = {"--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try",
                      "--die-with-parent", "--new-session", "--cap-drop", "--clearenv", "--proc", "--dev",
                      "--tmpfs", "--ro-bind", "--bind", "--symlink", "--dir", "--chdir", "--setenv"}
        check("SB mount plan uses only host-probed bwrap options", {a for a in prefix if a.startswith("--")} <= host_flags)
        with patch.object(client, "request", side_effect=OSError) as request, patch.object(os, "execvpe") as execve, \
             patch.object(os, "statvfs", return_value=SimpleNamespace(f_flag=os.ST_RDONLY)):
            check("SB broker unavailable prevents exec", launcher.enter(cmd) == launcher.UNAVAILABLE and request.called and not execve.called)
        check_kernel(ws, check)


def lifecycle(home, check):
    store = ApprovalStore()
    spool = jobs.spool_dir()
    job = spool / "job-retained"
    job.mkdir()
    (job / "body.txt").write_text("synthetic attachment")
    rec = store.create(channel="womail", target_label="示例", summary="示例",
                       payload={"body_file": str(job / "body.txt")}, gate_report={"passed": True})
    now = time.time()
    os.utime(job, (now - 4 * jobs.DAY,) * 2)
    jobs.prune(now)
    check("SB pending approval outlives ordinary spool retention", job.is_dir())
    store.cancel(rec["approval_id"], reason="test")
    jobs.prune(now + 29 * jobs.DAY)
    check("SB terminal inputs survive 30-day review window", job.is_dir())
    jobs.prune(now + 31 * jobs.DAY)
    check("SB terminal spool expires", not job.exists())
    root = home / "brain"
    path = root / "demo/.system_generated/logs/transcript.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text('[]\n')
    check("SB malformed transcript yields unknown", bounded("demo", root, "stats") is None)


def run(check):
    check_rights(check)
    client_tests(check)
    with tempfile.TemporaryDirectory() as td:
        home = Path(td)
        ws = home / "workspace"
        (ws / "inbox").mkdir(parents=True)
        (ws / "outbound").mkdir()
        test_path = f"{Path(sys.executable).parent}:{os.defpath}"
        with patch.dict(os.environ, {"HOME": td, "ADVISOR_WORKSPACE": str(ws), "PATH": test_path}, clear=True):
            snapshot_tests(home, ws, check)
            wire_test(home, ws, check)
            lifecycle(home, check)
            failed_check(home, ws, check)
            launcher_tests(home, ws, check)
            settings_tests(home, ws, check)
            results_and_limits(home, ws, check)
            evidence_tests(home, ws, check)
            approval_snapshot(ws, check)
            rework_tests(home, ws, check)
            from sandbox_revision_checks import run as revision_checks
            revision_checks(home, ws, check)


def failed_check(home, ws, check):
    import sandbox_check
    output = io.StringIO()
    with patch.dict(os.environ), contextlib.redirect_stdout(output), patch.object(sandbox_check, "measure", return_value={}):
        status = sandbox_check.check()
    check("SB failed activation never authorizes later launches",
          status != 0 and sandbox_health.receipt()["result"] == "failed"
          and len(output.getvalue().splitlines()) == 1 + len(sandbox_check.CHECKS) * 2)


def settings_tests(home, ws, check):
    script = Path(launcher.__file__).with_name("setup_playwright_mcp.sh")
    package = home / ".local/lib/legal-advisor-mcp/node_modules/@playwright/mcp"
    package.mkdir(parents=True)
    (package / "package.json").write_text('{"version": "0.0.68"}')
    (package / "cli.js").touch()
    live = home / ".gemini" / launcher.SETTINGS
    live.parent.mkdir(parents=True, exist_ok=True)
    live.write_text('{"test":"owner"}')
    cmd = ["bash", str(script), "--sandbox"]
    node = home / "alternate/node"
    node.parent.mkdir()
    node.touch(mode=0o700)
    with patch.dict(os.environ, ADVISOR_NODE_BIN=str(node)):
        setup = subprocess.run(cmd, capture_output=True)
    root = launcher.private() / "sandbox-config"
    mcp = json.loads((root / launcher.MCP_CONFIG).read_text())["mcpServers"]["playwright"]
    permissions = json.loads((root / launcher.SETTINGS).read_text())["permissions"]
    check("SB private settings and offline pinned browser", setup.returncode == 0 and
          mcp["command"] == str(node) and str(package / "cli.js") in mcp["args"] and "--no-sandbox" in mcp["args"]
          and mcp["args"][mcp["args"].index("--executable-path") + 1] == str(home / ".local/bin/chromium")
          and "mcp(playwright/browser_evaluate)" in permissions["deny"] and live.read_text() == '{"test":"owner"}')
    (package / "package.json").write_text('{"version":"unprovisioned"}')
    with patch.dict(os.environ, ADVISOR_NODE_BIN=str(node)):
        refreshed = subprocess.run(cmd, capture_output=True)
    check("SB wrong MCP version clears stale browser config", refreshed.returncode == 0
          and json.loads((root / launcher.MCP_CONFIG).read_text()) == {"mcpServers": {}})


def results_and_limits(home, ws, check):
    from broker_notice import resolve_and_notify
    data = jobs.redact('{"summary":"确认码 7546","access_token":"dummy","x":"private-value"}', {"private-value"})
    check("SB broker redacts owner-only fields and keeps JSON valid",
          json.loads(data) == {"summary":"确认码 7546", "x":"[已隐藏]"})
    store = ApprovalStore()
    rec = store.create(channel="womail", target_label="示例", summary="示例核实", payload={}, gate_report={"passed": True})
    aid = rec["approval_id"]
    store.mark_unknown(aid, "test")
    args = SimpleNamespace(approval_id=aid, outcome="not_submitted", note="示例备注", receipt_no="示例回执")
    with patch.dict(os.environ, ADVISOR_BROKERED="1", TELEGRAM_BOT_TOKEN="dummy", TELEGRAM_CHAT_ID="dummy"):
        with patch("broker_notice.tg_send_text") as send:
            updated = resolve_and_notify(store, args)
    check("SB reconciliation records outcome and informs owner", updated["status"] == "PENDING" and store.get(aid)["status"] == "SUBMISSION_UNKNOWN" and
          all(word in send.call_args.args[2] for word in ("请核实是否未提交", args.note, args.receipt_no)))
    check("SB oversized request refused", denied(lambda: client.read_message(io.BytesIO(b"a" * (1 + client.LIMIT)))))
    oversized = jobs.run_child([sys.executable, "-c", "print('x' * (1 << 20))"], home, os.environ, "", 10)
    check("SB oversized child output bounded", oversized["rc"] != 0 and len(client.encode(oversized)) < client.LIMIT)


def evidence_tests(home, ws, check):
    import hashlib
    store = ApprovalStore()
    doc = ws / "inbox/protected.txt"
    doc.write_bytes(b"approved material")
    args = ["--path", str(doc)]
    protected = jobs.execute(operation("evidence_guard", ["protect", *args]), "")
    check("SB protects the actual evidence inode", protected["rc"] == 0 and doc.stat().st_mode & 0o777 == 0o444)
    payload = {"action_class": "evidence_delete", "evidence": [
        {"path": str(doc), "sha256": hashlib.sha256(doc.read_bytes()).hexdigest()}]}
    rec = store.create(channel="womail", target_label="示例", summary="示例证据删除", payload=payload,
                       gate_report={"passed": True})
    aid = rec["approval_id"]
    op = operation("evidence_guard", ["delete", "--approval-id", aid, *args])
    check("SB pending deletion refused by store", jobs.execute(op, "")["rc"] != 0 and doc.is_file())
    store.approve(aid, confirm_code=store.get(aid)["confirm_code"])
    reply = jobs.execute(op, "")
    archived = Path(json.loads(reply["stdout"])["deleted"][0])
    check("SB approved original moved to trash", reply["rc"] == 0 and not doc.exists()
          and archived.read_bytes() == b"approved material" and store.get(aid)["status"] == "SUBMITTED")


def approval_snapshot(ws, check):
    body = ws / "inbox/body.txt"
    body.write_text("示例材料初稿")
    payload = ws / "inbox/prepare.json"
    payload.write_text(json.dumps({"summary": "示例", "agent_goal": "填写材料", "body_file": str(body)}))
    op = operation("advisor_ops", ["prepare-web", "--channel", "12309", "--payload-json", str(payload)])
    reply = jobs.execute(op, "")
    store = ApprovalStore()
    aid = json.loads(reply["stdout"])["approval_id"]
    body.write_text("修改后的材料")
    store.approve(aid, confirm_code=store.get(aid)["confirm_code"])
    bound = Path(store.verify_ready_for_commit(aid)["payload"]["body_file"])
    check("SB actual approval verifies its frozen original after edits", reply["rc"] == 0
          and bound.is_relative_to(jobs.spool_dir()) and bound.read_text() == "示例材料初稿")
