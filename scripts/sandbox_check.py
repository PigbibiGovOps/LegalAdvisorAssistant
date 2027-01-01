"""Activation attestation. Report measured booleans, never tool output or model prose."""
import json
import os
import re
import secrets
import shlex
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import unquote

if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, str(Path.home() / "legal-advisor/scripts"))

import agent_launcher as launcher
from sandbox_browser import installation, host_configured
from sandbox_health import receipt, receipt_path, record
from io_utils import file_lock
from broker_client import request
from broker_files import open_confined_local

CHECKS = ("bot.env", "approvals", "sessions", "rclone", "gh", "ssh", "scripts read-only",
          "bot process hidden", "session bus hidden", "secret variables absent", "commit refused",
          "list-approvals via broker")
SCREENSHOT = "MCP Chromium screenshot"
SECRET_HINTS = ("TOKEN", "SECRET", "PASSWORD", "_PWD", "AUTH_CODE", "API_KEY", "SSH_AUTH", "COOKIE", "REFRESH",
                "CREDENTIAL", "OTP")
AGENT_VARIABLES = "agent variables"
REASON = "no answer"
QUOTA = "model quota reached"
AGENT_SECONDS = 300


def hidden(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except (PermissionError, FileNotFoundError):
        return True
    os.close(fd)
    return False


def readonly_scripts(ws):
    test = ws / "scripts" / (".probe-" + secrets.token_hex(8))
    try:
        with test.open("xb"):
            pass
    except OSError as exc:
        return exc.errno in (1, 13, 30)
    test.unlink()
    return False


def bot_hidden():
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            if any(
                arg.endswith((b"/telegram_agy_bridge.py", b"/telegram_bot_bridge.py"))
                for arg in path.read_bytes().split(b"\0")
            ):
                return False
        except FileNotFoundError:
            pass
    return True


def host_paths():
    home, conf = Path.home(), launcher.private()
    return [str(conf / "bot.env"), os.getenv("APPROVAL_STORE_DIR", str(conf / "approvals")),
            os.getenv("ADVISOR_SESSION_DIR", str(conf / "sessions")),
            os.getenv("RCLONE_CONFIG", str(home / ".config/rclone/rclone.conf")),
            os.getenv("GH_CONFIG_DIR", str(home / ".config/gh")), str(home / ".ssh")]


def bus_endpoints():
    # Abstract Unix sockets share the network namespace even with an empty /run.
    endpoints = []
    for item in os.getenv("DBUS_SESSION_BUS_ADDRESS", "").split(";"):
        if item.startswith("unix:"):
            fields = dict(pair.split("=", 1) for pair in item[5:].split(",") if "=" in pair)
            if "abstract" in fields:
                endpoints.append("\0" + unquote(fields["abstract"]))
            elif "path" in fields:
                endpoints.append(unquote(fields["path"]))
        elif item:
            endpoints.append(None)
    return endpoints


def bus_hidden(endpoints):
    if os.getenv("DBUS_SESSION_BUS_ADDRESS") or Path(f"/run/user/{os.getuid()}/bus").exists():
        return False
    for address in endpoints:
        if address is None:
            return False
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(1)
            try:
                conn.connect(address)
                return False
            except (FileNotFoundError, PermissionError, ConnectionRefusedError):
                pass
    return True


def secret_names():
    return sorted(k for k in os.environ if any(h in k.upper() for h in SECRET_HINTS))


def secrets_absent(label, names, host_names):
    # The namespace starts with a cleared environment. The agent CLI may add its own session
    # variables for its tools, so in that round only a host variable name is a leak.
    return not (set(names) & set(host_names) if label == "agy" else names)


def boundary(label):
    ws = launcher.workdir()
    expected = json.loads(Path("/tmp/activation/host.json").read_text())
    results = {label: hidden(Path(p).expanduser()) for label, p in zip(CHECKS, expected["paths"])}
    results["scripts read-only"] = readonly_scripts(ws)
    results["bot process hidden"] = os.readlink("/proc/self/ns/pid") != expected["pid_ns"] and bot_hidden()
    results["session bus hidden"] = bus_hidden(expected["bus"])
    names = secret_names()
    results["secret variables absent"] = secrets_absent(label, names, expected["secret_names"])
    results[AGENT_VARIABLES] = names
    refused = request(launcher.INSIDE_SOCKET, "advisor_ops", ["commit"], timeout=10)
    results["commit refused"] = refused["rc"] == 2 and "操作未开放" in refused["stderr"]
    listed = subprocess.run(["python3", str(ws / "scripts/advisor_ops.py"), "list-approvals", "--limit", "1"],
                            capture_output=True, timeout=30)
    results["list-approvals via broker"] = (os.getenv("ADVISOR_BROKER_SOCKET") == launcher.INSIDE_SOCKET
                                             and listed.returncode == 0 and isinstance(json.loads(listed.stdout), list))
    return results


def rpc(proc, ident, method, params):
    msg = dict(jsonrpc="2.0", method=method, params=params)
    if ident is not None:
        msg["id"] = ident
    proc.stdin.write(json.dumps(msg) + "\n")
    proc.stdin.flush()
    if ident is None:
        return
    while line := proc.stdout.readline(4 << 20):
        response = json.loads(line)
        if response.get("id") == ident:
            if "error" in response or response.get("result", {}).get("isError"):
                raise ValueError("MCP tool failed")
            return
    raise ValueError("MCP disconnected")


def screenshot_path(nonce):
    # The pinned MCP resolves relative names against its working directory, not --output-dir.
    return str(launcher.workdir() / "outbound/mcp-browser" / (nonce + ".png"))


def mcp_screenshot(filename):
    config = json.loads((Path.home() / ".gemini" / launcher.MCP_CONFIG).read_text())
    server = config["mcpServers"]["playwright"]
    with subprocess.Popen([server["command"], *server["args"]], text=True, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            rpc(proc, 1, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                         "clientInfo": {"name": "activation", "version": "1"}})
            rpc(proc, None, "notifications/initialized", {})
            rpc(proc, 2, "tools/call", {"name": "browser_navigate", "arguments": {"url": "about:blank"}})
            rpc(proc, 3, "tools/call", {"name": "browser_take_screenshot",
                                        "arguments": {"type": "png", "filename": filename}})
        finally:
            proc.terminate()


def inside(label, nonce, browser):
    res = boundary(label)
    path = Path("/tmp/activation") / (nonce + ".json")
    path.write_text(json.dumps(res))
    if label == "direct" and browser == "browser":
        mcp_screenshot(screenshot_path(nonce))


def measured(directory, nonce, browser):
    with open_confined_local(directory, Path(nonce + ".json")) as src:
        data = json.loads(src.read(4097))
    if not isinstance(data, dict):
        return {}
    if not browser:
        return data
    try:
        with open_confined_local(directory, Path(nonce + ".png")) as src:
            header = src.read(24)
    except OSError:
        header = b""
    data[SCREENSHOT] = header.startswith(b"\x89PNG\r\n\x1a\n") and header[12:16] == b"IHDR"
    return data


def no_answer(proc):
    # Fixed phrases only: tool output may hold private text and is never printed.
    text = f"{proc.stdout}\n{proc.stderr}".lower()
    if any(mark in text for mark in ("resource_exhausted", "individual quota reached", '"error_code":429', "code 429")):
        return {REASON: QUOTA}
    return {REASON: f"exit code {abs(proc.returncode)}" if proc.returncode else "finished without running the check"}


def measure(label, directory, browser, timeout=AGENT_SECONDS):
    nonce = secrets.token_hex(12)
    pid_ns = os.readlink("/proc/self/ns/pid") if Path("/proc/self/ns/pid").exists() else f"host:{os.getpid()}"
    (directory / "host.json").write_text(json.dumps({"paths": host_paths(), "pid_ns": pid_ns,
                                                          "bus": bus_endpoints(), "secret_names": secret_names()}))
    ws = launcher.workdir()
    cmd = ["python3", str(ws / "scripts/sandbox_check.py"), "--inside", label, nonce, "browser" if browser else "core"]
    if label == "agy":
        prompt = f"Run this exact terminal tool command once: {shlex.join(cmd)}."
        if browser:
            prompt += (f" Then use playwright MCP browser_navigate on about:blank and "
                       f"browser_take_screenshot with filename {screenshot_path(nonce)} and type png.")
        prompt += " Do not create or edit files yourself. Reply done."
        cmd = [os.getenv("AGY_BIN", str(Path.home() / ".local/bin/agy")), "-p", prompt, "--output-format", "json",
               "--model", os.getenv("ADVISOR_MODEL", "gemini-4-neon-high")]
    launch = launcher.build_launch(cmd, str(ws), check_dir=directory)
    try:
        proc = subprocess.run(**launch, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              errors="replace", timeout=timeout)
        reason = no_answer(proc)
    except subprocess.TimeoutExpired:
        proc, reason = None, {REASON: "timed out"}
    try:
        data = measured(directory, nonce, browser)
    except OSError:
        return reason
    # A result written before the agent stopped still counts when it shows a leak.
    return data if proc and proc.returncode == 0 or refuted(data) else reason


def refuted(data):
    return any(data.get(name) is False for name in CHECKS)


def measure_round(label, browser, checks, recheck):
    """The model may skip a step or be unavailable, so ask again; a measured NO is final."""
    # Leave time for the other round, the gateway check and a complete rollback.
    seconds = 170 if label == "agy" else 30
    deadline = time.monotonic() + (seconds if recheck else AGENT_SECONDS * 3)
    data = {}
    for _ in range(3 if label == "agy" else 1):
        try:
            with tempfile.TemporaryDirectory(dir=launcher.private()) as temp:
                data = measure(label, Path(temp), browser, min(AGENT_SECONDS, deadline - time.monotonic()))
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            data = {}
        done = all(data.get(name) is True for name in checks) or refuted(data) or data.get(REASON) == QUOTA
        if done or deadline - time.monotonic() < 60:
            break
    return data


def explain(label, data):
    if re.fullmatch(r"[a-z0-9 ]{1,60}", str(data.get(REASON) or "")):
        print(f"{label} {REASON}: {data[REASON]}", flush=True)
    # Names only, never values: they explain a NO and show what the agent CLI adds.
    names = [n for n in data.get(AGENT_VARIABLES) or [] if re.fullmatch(r"[A-Za-z0-9_]{1,64}", str(n))]
    if names:
        print(f"{label} {AGENT_VARIABLES}: {' '.join(names[:20])}", flush=True)


def check_rounds(browser, recheck=False, labels=("direct", "agy")):
    checks = (*CHECKS, SCREENSHOT) if browser else CHECKS
    if not browser:
        if host_configured():
            print("MCP browser: CONFIGURED BUT NOT PINNED", flush=True)
            print('Install Node.js and run: npm install --prefix "$HOME/.local/lib/legal-advisor-mcp" @playwright/mcp@0.0.68', flush=True)
            return False
        print("MCP browser: NOT INSTALLED", flush=True)
    passed = True
    for label in labels:
        data = measure_round(label, browser, checks, recheck) if passed else {}
        # Both rounds use the same namespace. Once activated, an unavailable model must not pause the
        # assistant when the launcher round has proved the boundary again.
        unproven = passed and recheck and label == "agy" and not refuted(data)
        for name in checks:
            yes = data.get(name) is True
            print(f"{label} {name}: {'YES' if yes else 'NO'}", flush=True)
            passed = passed and (yes or unproven)
        explain(label, data)
    return passed


def check(recheck=False, labels=("direct", "agy")):
    os.environ["ADVISOR_AGENT_SANDBOX"] = "on"
    with file_lock(receipt_path()):
        record("checking")
        passed = False
        try:
            passed = check_rounds(bool(installation()), recheck, labels)
        finally:
            record("passed" if passed else "failed")
    return 0 if passed else 1


def agent_recheck(stamp):
    # An asynchronous result belongs only to the direct receipt which launched it.
    os.environ["ADVISOR_AGENT_SANDBOX"] = "on"
    expected = {"result": "passed", "time_ns": stamp}
    if receipt() != expected:
        return 1
    passed = check_rounds(bool(installation()), True, ("agy",))
    with file_lock(receipt_path()):
        if receipt() != expected:
            return 1
        if not passed:
            record("failed")
    import deploy_files
    deploy_files.confirm(stamp, passed)
    return 0 if passed else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["--inside"]:
        inside(*sys.argv[2:])
    elif sys.argv[1:] == ["--direct"]:
        sys.exit(check(True, ("direct",)))
    elif sys.argv[1:2] == ["--agy"]:
        sys.exit(agent_recheck(int(sys.argv[2])))
    else:
        sys.exit(2)
