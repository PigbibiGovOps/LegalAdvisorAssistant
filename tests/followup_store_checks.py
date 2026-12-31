import isolated_home  # noqa: F401
import json
import os
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import agent_broker
import agent_launcher
import broker_client
import followup_runner_checks
import followup_store as store

CLI = Path(store.__file__).with_name("followup.py")


def rejected(call, *args, **kwargs):
    try:
        call(*args, **kwargs)
    except (ValueError, OSError):
        return True
    return False


def cli(*args, env=None):
    proc = subprocess.run([sys.executable, str(CLI), *args], capture_output=True, text=True, env=env, timeout=15)
    return proc.returncode, json.loads(proc.stdout)


def dates(check):
    at = "2027-02-03 10:00"
    code = f"from followup_store import parse_time,local_time; print(parse_time('{at}'),local_time(parse_time('{at}')))"
    for zone in ("UTC", "Asia/Tokyo"):
        env = dict(os.environ, TZ=zone)
        result = subprocess.check_output([sys.executable, "-c", code], cwd=CLI.parent, env=env, text=True)
        check("FU Beijing clock under " + zone, result.strip() == f"1801620000 {at} 北京时间")


def two_processes(check):
    at = store.local_time(time.time() + 7200).split(" 北京")[0]
    args = [sys.executable, str(CLI), "add", "--kind", "work", "--at", at, "--goal"]
    workers = [subprocess.Popen(args + [f"示例 {i}"], stdout=subprocess.PIPE, text=True) for i in range(8)]
    numbers = [json.loads(p.communicate(timeout=15)[0])["number"] for p in workers]
    items = cli("list")[1]["items"]
    check("FU concurrent writers, durable IDs, mode 0600", sorted(numbers) == list(range(1, 9))
          and len(items) == 8 and stat.S_IMODE(store.path().stat().st_mode) == 0o600)
    again = cli("add", "--kind", "work", "--at", at, "--goal", "示例 0")[1]
    cli("cancel", "--number", str(again["number"]))
    new = cli("add", "--kind", "work", "--at", at, "--goal", "示例 0")[1]
    check("FU idempotent open add, no reuse after cancel", again["number"] == numbers[0] and new["number"] == 9
          and len(cli("list", "--all")[1]["items"]) == 9 and len(cli("list")[1]["items"]) == 8)


def limits(check):
    now = int(time.time())
    args = dict(kind="work", goal="示例", at=now + 600)
    for override in (dict(goal="字" * 501), dict(next="字" * 501), dict(at=now + 59),
                     dict(at=now + 367 * store.DAY), dict(every_days=0), dict(every_days=91), dict(until=now + 367 * store.DAY)):
        check("FU refuse invalid " + next(iter(override)), rejected(store.execute, "add", **(args | override)))
    for i in range(30):
        store.execute("add", **(args | dict(goal=str(i))))
    check("FU refuse 31st open item", rejected(store.execute, "add", **args))
    for i in range(6):
        store.execute("update", 1, note=str(i))
    check("FU bounded notes and texts", store.read()["items"][0]["notes"] == list("12345")
          and rejected(store.execute, "update", 1, note="x" * 201)
          and rejected(store.execute, "wait", 1, question="x" * 501)
          and rejected(store.execute, "done", 1, result="x" * 501))


def corruption(check):
    for raw in ("{", "[]", '{"items":[]}', '{"enabled":true,"items":[{}]}'):
        store.path().write_text(raw)
        rc, result = cli("add", "--kind", "work", "--goal", "示例", "--at", "2027-01-01 10:00")
        check("FU refuses invalid store without overwriting", rc != 0 and not result["ok"]
              and store.path().read_text() == raw)


def supports_peer_check():
    if not hasattr(socket, "SO_PEERCRED"):
        return False
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    except (PermissionError, OSError):
        return False
    return True


def paired_request(argv):
    # Restricted test hosts permit local socket pairs but not SO_PEERCRED.
    # Only the peer identity is simulated. Use real Unix streams in both directions.
    handler = object.__new__(agent_broker.Handler)
    handler.server = SimpleNamespace(execute=agent_broker.execute, audit=lambda *_: None)
    handler.request = SimpleNamespace(getsockopt=lambda *_: struct.pack("3i", 0, os.getuid(), 0),
                                      settimeout=lambda _: None)
    client, server = socket.socketpair()
    with client, server, os.fdopen(client.fileno(), "r+b", buffering=0, closefd=False) as peer, \
            os.fdopen(server.fileno(), "r+b", buffering=0, closefd=False) as stream:
        peer.write(broker_client.encode(dict(v=1, tool="followup", argv=argv)))
        handler.rfile = handler.wfile = stream
        handler.handle()
        return broker_client.read_message(peer)


def wire_checks(root, check, request):
    at = store.local_time(time.time() + 7200).split(" 北京")[0]
    reply = request(["add", "--kind", "work", "--goal", "示例", "--at", at])
    created = json.loads(reply["stdout"])
    listed = json.loads(request(["list"])["stdout"])
    check("FU broker writes host store", reply["rc"] == 0 and created["number"] == 1
          and listed["items"][0]["goal"] == store.read()["items"][0]["goal"])
    for argv in (["submit"], ["now"], ["off"], ["list", "--file", "sample"], ["add", "--user-env", "X"],
                 ["update", "--approval-id", "a"], ["cancel", "--result", "x"]):
        check("FU broker rejects " + " ".join(argv), request(argv)["rc"] == 2)
    request(["add", "--kind", "work", "--goal", "示例二", "--at", at])
    record = request(["done", "--number", "2", "--result", "委托人已确认改为邮寄。"])
    left = len(store.read()["items"][1]["pending_notices"])
    done = request(["done", "--number", "2", "--result", "你已经确认改为邮寄。"])
    item = store.read()["items"][1]
    check("FU a record is not written to him as a message, and what the talk closed is not announced again",
          record["rc"] == 2 and "直接对他说" in record["stdout"] and done["rc"] == 0 and item["status"] == "done"
          and len(item["pending_notices"]) == left)
    check("FU sandbox env only exposes existing broker", "FOLLOWUPS_FILE" not in agent_launcher.sandbox_env(root)
          and agent_launcher.sandbox_env(root)["ADVISOR_BROKER_SOCKET"] == agent_launcher.INSIDE_SOCKET)


def wire(root, check):
    # Exercise the deployed CLI shim and real peer-credential check, including the broker's child CLI.
    if not supports_peer_check():
        print("[INFO] FU Unix socketpair with simulated peer identity (SO_PEERCRED unavailable)")
        wire_checks(root, check, paired_request)
        return
    path = root / "broker.sock"
    with agent_broker.Server(path) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            wire_checks(root, check, lambda argv: broker_client.request(path, "followup", argv))
            env = dict(os.environ, ADVISOR_BROKER_SOCKET=str(path))
            check("FU CLI delegates over real socket", cli("list", env=env)[1]["items"][0]["goal"] == "示例")
        finally:
            server.shutdown()
            worker.join(5)


def sandbox_paths(root, check):
    with patch.dict(os.environ, ADVISOR_AGENT_SANDBOX="on", ADVISOR_WORKSPACE=str(root),
                    FOLLOWUPS_FILE=str(root / "shared.json")):
        check("FU store cannot be redirected into the sandbox", rejected(store.read))
    with patch.dict(os.environ, ADVISOR_BROKER_SOCKET=str(root / "not-running.sock")):
        proc = subprocess.run([sys.executable, str(CLI), "list"], text=True, capture_output=True, timeout=5)
        check("FU missing broker cannot fall back to host storage", proc.returncode == 2 and not proc.stdout)


def run(root, check):
    dates(check)
    sandbox_paths(root, check)
    for test in (two_processes, limits, corruption):
        with patch.dict(os.environ, FOLLOWUPS_FILE=str(root / (test.__name__ + ".json"))):
            test(check)
    with patch.dict(os.environ, FOLLOWUPS_FILE=str(root / "wire.json")):
        wire(root, check)
    followup_runner_checks.run(root, check)
