"""Regression checks for the host-probed isolation and deployment paths."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import agent_launcher as launcher
from broker_files import Snapshot
from broker_policy import operation
import sandbox_browser
import sandbox_check
import sandbox_gemini as gemini
import sandbox_health as health
import telegram_agy_bridge as bridge


def rejected(action):
    try:
        action()
    except (ValueError, OSError):
        return True
    return False


def seed_checks(home, check):
    host = home / ".gemini"
    login = Path("deep/account/oauth_creds.json")
    (host / login.parent).mkdir(parents=True)
    (host / login).write_bytes(b"first")
    for name in ("antigravity-oauth-token", "google_accounts.json", "installation_id",
                 "unrelated", "config.json", "history/log.json", "cache/config.json"):
        (host / name).parent.mkdir(parents=True, exist_ok=True)
        (host / name).write_text("x")
    (host / "config.json").write_bytes(b"c" * (1 + gemini.CONFIG_LIMIT))
    (host / "linked").symlink_to(host / login.parent)
    (host / "user_settings.json").symlink_to(host / "installation_id")
    shutil.rmtree(gemini.gemini_copy(), ignore_errors=True)  # an earlier real bwrap run leaves mount points
    dest = gemini.seed()
    actual = {p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()}
    expected = {"antigravity-oauth-token", "google_accounts.json", "installation_id", login.as_posix()}
    check("SB private copy contains only bounded config and real login files",
          actual == expected and dest.stat().st_mode & 0o777 == 0o700
          and all((dest / n).stat().st_mode & 0o777 == 0o600 for n in expected))
    token = dest / login
    token.write_bytes(b"rotated")
    gemini.seed()
    check("SB sandbox refresh survives and never syncs to host",
          token.read_bytes() == b"rotated" and (host / login).read_bytes() == b"first")
    old_inode = token.stat().st_ino
    (host / login).write_text("second")
    newer = token.stat().st_mtime_ns + 1000000000
    os.utime(host / login, ns=(newer, newer))
    gemini.seed()
    check("SB newer host login atomically replaces old inode",
          token.stat().st_ino != old_inode and token.read_bytes() == b"second" and token.stat().st_mtime_ns == newer)
    victim = home / "private-sentinel"
    victim.write_text("original")
    token.unlink()
    token.symlink_to(victim)
    gemini.seed()
    check("SB leaf symlink replaced without touching its target",
          not token.is_symlink() and victim.read_text() == "original")
    token.parent.rename(dest / "saved")
    token.parent.symlink_to(home)
    check("SB hostile destination directory is refused", rejected(gemini.seed) and not (home / login.name).exists())
    token.parent.unlink()
    (dest / "saved").rename(token.parent)
    mounts = launcher.gemini_mounts()
    expected_mounts = ["--bind", str(dest), str(host)]
    for rel in (launcher.SETTINGS, launcher.MCP_CONFIG):
        expected_mounts += ["--ro-bind", str(launcher.private() / "sandbox-config" / rel), str(host / rel)]
    check("SB only the replica and two private overlays are mounted", mounts == expected_mounts)
    (dest / launcher.SETTINGS).unlink(missing_ok=True)  # an earlier real bwrap run leaves its mount point
    (dest / launcher.SETTINGS).symlink_to(victim)
    check("SB refuses hostile overlay destination", rejected(launcher.gemini_mounts))
    (dest / launcher.SETTINGS).unlink()


def transcript_checks(home, check):
    rel = Path("antigravity-cli/brain/demo/.system_generated/logs/transcript.jsonl")
    data = {"type": "PLANNER_RESPONSE", "input_tokens": 71, "tool_calls": [{"name": "build_pleading"}]}
    copy = gemini.gemini_copy() / rel
    copy.parent.mkdir(parents=True)
    copy.write_text(json.dumps(data))
    live = home / ".gemini" / rel
    live.parent.mkdir(parents=True)
    live.write_text(json.dumps(dict(data, input_tokens=2)))
    with patch.dict(os.environ, ADVISOR_AGENT_SANDBOX="on"):
        check("SB isolated progress, transcript size and context use replica",
              bridge._transcript_size_bytes("demo") == copy.stat().st_size and
              bridge.read_transcript_context_stats("demo")["last_context_tokens"] == 71 and
              "排版" in bridge._infer_live_progress_stage("demo"))
        brain = gemini.gemini_copy() / "antigravity-cli/brain"
        brain.rename(brain.with_name("saved"))
        brain.symlink_to(home / ".gemini/antigravity-cli/brain")
        check("SB transcript cannot follow a hostile brain root",
              bridge._transcript_size_bytes("demo") == 0 and not bridge.should_compact_memory(
                  {"conversation_id": "demo"}, has_pending_approval=False, hard_context_tokens=1))
    state_file = launcher.private() / "switch.json"
    state = {"conversation_id": "host", "offset": 42, "turn_count": 3, "approx_chars": 12}
    for mode in ("on", "off"):
        with patch.dict(os.environ, ADVISOR_AGENT_SANDBOX=mode):
            health.switch_conversation(state, state_file)
            check(f"SB switch {mode} persists fresh conversation and retains update offset",
                  state["conversation_id"] is None and state["turn_count"] == state["approx_chars"] == 0
                  and bridge.load_state(state_file)["offset"] == 42)
            state["conversation_id"] = mode
            check(f"SB restart in {mode} retains current conversation",
                  health.switch_conversation(state, state_file)["conversation_id"] == mode)


def activation_checks(home, check):
    ok = dict.fromkeys(sandbox_check.CHECKS, True)
    with patch.dict(os.environ), patch.object(sandbox_check, "installation", return_value=None):
        output = io.StringIO()
        with patch.object(sandbox_check, "measure", return_value=ok) as runs, contextlib.redirect_stdout(output):
            rc = sandbox_check.check()
        check("SB missing MCP skips only screenshot, still proves agy tool call",
              rc == 0 and [c.args[0] for c in runs.call_args_list] == ["direct", "agy"]
              and "MCP browser: NOT INSTALLED" in output.getvalue().splitlines()
              and "NO" not in [s.split()[-1] for s in output.getvalue().splitlines()])
        with patch.object(sandbox_check, "installation", return_value=True), \
             patch.object(sandbox_check, "measure", return_value=ok), contextlib.redirect_stdout(io.StringIO()):
            rc = sandbox_check.check()
        check("SB installed MCP requires screenshot", rc == 1 and health.receipt()["result"] == "failed")
        check("SB screenshot target is absolute inside the mounted browser output",
              sandbox_check.screenshot_path("n") == str(launcher.workdir() / "outbound/mcp-browser/n.png")
              and launcher.workdir().is_absolute())
        absent = sandbox_check.secrets_absent
        check("SB launcher round rejects any secret-looking variable, agent round rejects host names",
              absent("direct", [], ["BOT_TOKEN"]) and not absent("direct", ["CLI_CSRF_TOKEN"], [])
              and absent("agy", ["CLI_CSRF_TOKEN"], ["BOT_TOKEN"]) and not absent("agy", ["BOT_TOKEN"], ["BOT_TOKEN"]))
        output = io.StringIO()
        named = {**ok, "secret variables absent": False, sandbox_check.AGENT_VARIABLES: ["BOT_TOKEN", "bad name\n"]}
        with patch.object(sandbox_check, "measure", return_value=named), contextlib.redirect_stdout(output):
            rc = sandbox_check.check()
        check("SB failed variable check names the variable only",
              rc == 1 and "direct agent variables: BOT_TOKEN" in output.getvalue().splitlines())
        check("SB failed recheck revokes prior pass", rejected(lambda: launcher.build_launch(["agy"], None)))
    env_file = launcher.private() / "bot.env"
    env_file.write_text("ADVISOR_AGENT_SANDBOX=on\nDEMO_SECRET=synthetic\n")
    cmd = [sys.executable, launcher.__file__, "--status"]
    out = subprocess.check_output(cmd, text=True)
    check("SB one-line status reads deployment switch and dated failure",
          len(out.splitlines()) == 1 and "on" in out and "失败" in out and "UTC" in out and "synthetic" not in out)
    env_file.write_text("ADVISOR_AGENT_SANDBOX=off\n")
    check("SB status keeps last result after rollback", "off｜最近检查 失败" in subprocess.check_output(cmd, text=True))
    state_file = launcher.private() / "notify.json"
    send = Mock(side_effect=[OSError(), None])
    state = {}
    with patch.dict(os.environ, ADVISOR_AGENT_SANDBOX="on"):
        health.notify_failure(state, state_file, send)
        health.notify_failure(state, state_file, send)
        health.notify_failure(bridge.load_state(state_file), state_file, send)
        check("SB failure notice retried on transport error, sent once across restarts",
              send.call_count == 2 and send.call_args.args == (health.FAILED_NOTICE,))


def agent_round(check):
    ok = dict.fromkeys(sandbox_check.CHECKS, True)
    silent = {sandbox_check.REASON: "timed out"}
    quota = {sandbox_check.REASON: sandbox_check.QUOTA}
    leak = {**ok, "ssh": False}
    cases = [("a silent agent is asked again", [ok, silent, ok], False, 0, 3),
             ("a measured NO is final", [ok, leak], False, 1, 2),
             ("a measured NO is final after activation too", [ok, leak], True, 1, 2),
             ("activation needs the agent round", [ok, quota], False, 1, 2),
             ("a deployment tolerates a missing model answer", [ok, quota], True, 0, 2),
             ("a deployment still needs the launcher round", [silent], True, 1, 1)]
    for title, answers, recheck, expected, calls in cases:
        output = io.StringIO()
        with patch.dict(os.environ), patch.object(sandbox_check, "installation", return_value=None), \
             patch.object(sandbox_check, "measure", side_effect=answers) as runs, contextlib.redirect_stdout(output):
            rc = sandbox_check.check(recheck)
        check("SB " + title, rc == expected and runs.call_count == calls)
    late = subprocess.TimeoutExpired("agy", 1)
    stopped = {"side_effect": late}, {"return_value": Mock(returncode=1, stdout="", stderr="")}
    for run in stopped:
        results = []
        for written in (leak, ok):
            with patch.object(launcher, "build_launch", return_value={"args": ["agy"]}), \
                 patch.object(sandbox_check.subprocess, "run", **run), \
                 patch.object(sandbox_check, "measured", return_value=written):
                results.append(sandbox_check.measure("agy", launcher.private(), False))
        check("SB leak recorded before the agent stopped is final",
              results[0] == leak and list(results[1]) == [sandbox_check.REASON])
    (launcher.private() / "host.json").unlink()
    proc = Mock(returncode=0, stdout='{"error":"RESOURCE_EXHAUSTED private text"}', stderr="")
    other = Mock(returncode=3, stdout="private text", stderr="")
    check("SB missing answer is reported as a fixed phrase", sandbox_check.no_answer(proc) == quota
          and sandbox_check.no_answer(other) == {sandbox_check.REASON: "exit code 3"})


def optional_browser(home, ws, check):
    node = home / "alternate/node"
    bin_dir = home / "path-bin"
    bin_dir.mkdir()
    (bin_dir / "node").symlink_to(node)
    shell = Path(shutil.which("bash"))
    (bin_dir / "python3").symlink_to(sys.executable)
    (bin_dir / "dirname").symlink_to(shutil.which("dirname"))
    package = home / ".local/lib/legal-advisor-mcp/node_modules/@playwright/mcp"
    (package / "package.json").write_text('{"version":"0.0.68"}')
    with patch.dict(os.environ, PATH=str(bin_dir)):
        check("SB discovers node on service PATH", sandbox_browser.installation() == (node, package / "cli.js"))
        (bin_dir / "node").unlink()
        cmd = [str(shell), str(Path(launcher.__file__).with_name("setup_playwright_mcp.sh")), "--sandbox"]
        p = subprocess.run(cmd, capture_output=True)
        config = launcher.private() / "sandbox-config" / launcher.MCP_CONFIG
        check("SB absent node produces empty MCP registry", p.returncode == 0
              and json.loads(config.read_text()) == {"mcpServers": {}})


def producer_inputs(home, ws, check):
    art = launcher.private() / "artifacts/generated.txt"
    art.parent.mkdir(exist_ok=True)
    art.write_text("generated")
    payload = ws / "inbox/producer.json"
    payload.write_text(json.dumps({"attachments": [str(art)]}))
    job = home / "producer-job"
    job.mkdir()
    args = Snapshot(job).arguments(operation("advisor_ops", ["prepare", "--payload-json", str(payload)]))
    copy = Path(json.loads(Path(args[-1]).read_text())["attachments"][0])
    check("SB approval freezes trusted producer attachment", copy.read_text() == "generated" and copy.is_relative_to(job))
    other = home / "query-job"
    other.mkdir()
    snap = Snapshot(other)
    check("SB producer root unavailable to other operations",
          rejected(lambda: snap.arguments(operation("captcha_solver", ["--image", str(art)]))))
    manifest = art.with_suffix(".json")
    manifest.write_text("{}")
    check("SB request envelope stays within agent-visible roots",
          rejected(lambda: snap.arguments(operation("advisor_ops", ["prepare", "--payload-json", str(manifest)]))))
    for unknown in ({"other": str(art)}, {"metadata": {"attachments": [str(art)]}}):
        payload.write_text(json.dumps(unknown))
        check("SB unrecognized approval field cannot import producer artifact",
              rejected(lambda: snap.arguments(operation("advisor_ops", ["prepare", "--payload-json", str(payload)]))))


def deploy_failure(home, check):
    # Run the deploy control flow against synthetic commands instead of the host's service manager.
    scripts = Path(launcher.__file__).parent
    fake_repo = home / "checkout/scripts"
    fake_repo.mkdir(parents=True)
    for name in ("deploy_host.sh", "sandbox_mode.sh", "sandbox_health.py"):
        (fake_repo / name).symlink_to(scripts / name)
    bin_dir = home / ".local/bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name, body in {
        "systemctl": 'echo "$*" >> "$HOME/services"\n',
        "systemd-run": 'echo "$*" >> "$HOME/services"\nexit 1\n',
        "sleep": "exit 0\n",
    }.items():
        (bin_dir / name).write_text("#!/bin/sh\n" + body)
        (bin_dir / name).chmod(0o700)
    (launcher.private() / "bot.env").write_text("ADVISOR_AGENT_SANDBOX=on\n")
    health.record("passed")
    proc = subprocess.run(["bash", str(fake_repo / "deploy_host.sh"), "--broker"], capture_output=True)
    calls = (home / "services").read_text().splitlines()
    checked = next(i for i, call in enumerate(calls) if call.endswith("agent_launcher.py --recheck"))
    check("SB failed broker check revokes receipt before returning control to rollback",
          proc.returncode == 1 and health.receipt()["result"] == "failed" and
          calls.index("--user restart legal-advisor-broker.service") < checked and
          "--user restart legal-advisor-bot.service" not in calls)
    subprocess.run(["bash", str(fake_repo / "deploy_host.sh"), "--agy", "42", "1"], capture_output=True)
    async_call = (home / "services").read_text().splitlines()[-1]
    check("SB deferred agy uses a bounded transient user unit without waiting",
          "--no-block" in async_call and "--wait" not in async_call and "RuntimeMaxSec=180" in async_call
          and async_call.endswith("sandbox_check.py --agy 42"))
    for path in ("systemctl", "systemd-run", "sleep"):
        (bin_dir / path).unlink()


def rework_tests(home, ws, check):
    seed_checks(home, check)
    transcript_checks(home, check)
    optional_browser(home, ws, check)
    activation_checks(home, check)
    agent_round(check)
    deployment_rounds(check)
    producer_inputs(home, ws, check)
    deploy_failure(home, check)


def deployment_rounds(check):
    ok = dict.fromkeys(sandbox_check.CHECKS, True)
    with patch.dict(os.environ), patch.object(sandbox_check, "installation", return_value=None), \
            patch.object(sandbox_check, "measure", return_value=ok) as measure, contextlib.redirect_stdout(io.StringIO()):
        direct = sandbox_check.check(True, ("direct",))
        stamp = health.receipt()["time_ns"]
        passed = sandbox_check.agent_recheck(stamp)
        elapsed = measure.call_args.args[-1]
        labels = [call.args[0] for call in measure.call_args_list]
        measure.return_value = {sandbox_check.REASON: sandbox_check.QUOTA}
        quota = sandbox_check.agent_recheck(stamp)
        measure.return_value = {**ok, "ssh": False}
        rejected = sandbox_check.agent_recheck(stamp)
        revoked = health.receipt()["result"]
        health.record("passed")
        stale = sandbox_check.agent_recheck(stamp)
    check("SB split rounds allow 170 seconds for agy without replaying direct",
          not direct and not passed and labels == ["direct", "agy"] and 169 < elapsed <= 170)
    check("SB async quota retains receipt, measured NO revokes only that release",
          not quota and rejected == 1 and revoked == "failed" and stale == 1 and health.receipt()["result"] == "passed")
