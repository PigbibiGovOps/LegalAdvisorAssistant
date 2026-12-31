"""Execute typed operations independently of the socket, and retain their private inputs."""
from contextvars import ContextVar
import json
import os
import re
import shutil
import selectors
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from agent_launcher import secret_values
from approval_store import ApprovalStore
from broker_client import LIMIT
from broker_files import Snapshot, export_file
from broker_policy import LOGIN
from trusted_runtime import child_env, private_cwd

DAY = 86400
TERMINAL = {"EXPIRED", "CANCELLED", "SUBMITTED", "REVISION_REQUESTED"}
SCRIPT_DIR = Path(__file__).resolve().parent


def state_dir():
    return Path.home() / ".config/legal-advisor"


def spool_dir():
    sessions = Path(os.environ.get("ADVISOR_SESSION_DIR", state_dir() / "sessions")).expanduser()
    return sessions / "artifacts/broker-spool"


def result(rc, stdout="", stderr=""):
    return {"rc": rc, "stdout": stdout, "stderr": stderr}


def safe_environment(outputs):
    env = child_env(ADVISOR_OUTBOUND_DIR=str(outputs))
    env.pop("ADVISOR_BROKER_SOCKET", None)
    env.pop("PYTHONPATH", None)
    env.pop("NOTIFY_SOCKET", None)
    env.update(ADVISOR_BROKERED="1",
               PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
    return env


progress = ContextVar("form_progress", default=None)


def notify_page(path, sent):
    try:
        size = path.stat().st_size
        if size > sent:
            progress.get()()
            return size
    except OSError:
        pass
    return sent


def collect(proc, buffers, deadline, pages=None):
    sent = 0
    with selectors.DefaultSelector() as pipes:
        for pipe, buf in zip((proc.stdout, proc.stderr), buffers):
            pipes.register(pipe, selectors.EVENT_READ, buf)
        while pipes.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(proc.args, 0)
            if pages and progress.get():
                sent = notify_page(pages, sent)
            events = pipes.select(min(remaining, 0.2))
            if not events and proc.poll() is not None:
                break
            for key, _ in events:
                data = os.read(key.fd, 65536)
                if data:
                    key.data.extend(data[:max(0, LIMIT + 1 - len(key.data))])
                else:
                    pipes.unregister(key.fd)
    return proc.wait(timeout=max(0, deadline - time.monotonic()))


def run_child(cmd, job, env, stdin, timeout):
    # The socket never participates in the lifetime of the approval operation.
    buffers = [bytearray(), bytearray()]
    with tempfile.TemporaryFile(dir=job) as input_stream:
        input_stream.write(stdin.encode())
        input_stream.seek(0)
        with subprocess.Popen(cmd, cwd=private_cwd(), env=env, stdin=input_stream, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, start_new_session=True) as proc:
            try:
                rc = collect(proc, buffers, time.monotonic() + timeout, job / "pages" if progress.get() else None)
            except subprocess.TimeoutExpired:
                rc = 124
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
    if rc == 124:
        return result(rc, stderr="操作已超时，请先查询处理状态。\n")
    if sum(map(len, buffers)) > LIMIT:
        return result(2, stderr="输出超过 1 MB，请缩小查询范围。\n")
    return result(rc, *(b.decode(errors="replace") for b in buffers))


def redact_text(text, secrets):
    for value in secrets:
        text = text.replace(value, "[已隐藏]")
    text = re.sub(r"https?://[^\s\"<>]*[?&](?:access_token|token|otp)=[^\s\"<>]*", "[私密链接]", text, flags=re.I)
    return re.sub(r"((?:验证码|动态码|verification code|one.time password)[：:为是\s-]{0,10})[0-9]{4,8}\b",
                  r"\1[验证码]", text, flags=re.I)


def scrub(value, secrets):
    if isinstance(value, list):
        return [scrub(item, secrets) for item in value]
    if isinstance(value, dict):
        return {redact_text(k, secrets): scrub(v, secrets) for k, v in value.items()
                if k.lower() not in {"otp", "confirm_code", "retired_codes", "access_token", "takeover_url",
                                     "qr_screenshot", "auth_screenshot", "password", "sms_code"}}
    if isinstance(value, str):
        return redact_text(value, secrets)
    return value


def redact(text, secrets):
    try:
        original = json.loads(text)
    except ValueError:
        return redact_text(text, secrets)
    cleaned = scrub(original, secrets)
    if cleaned == original:
        return text
    return json.dumps(cleaned, ensure_ascii=False, indent=2) + "\n"


def publish_outputs(reply, outputs):
    for path in outputs.iterdir():
        escaped = json.dumps(str(path), ensure_ascii=False)[1:-1]
        if path.is_file() and not path.is_symlink() and escaped in reply["stdout"]:
            published = export_file(path, path.name)
            reply["stdout"] = reply["stdout"].replace(escaped, json.dumps(published, ensure_ascii=False)[1:-1])


def finish(op, reply, job):
    if op.verb in LOGIN:
        status = {"ok": reply["rc"] == 0}
        if not status["ok"] and "--background" in op.argv():
            status["next"] = "请用 wait 等待委托人登录，并附上登录按钮。"
        return result(reply["rc"], json.dumps(status) + "\n")
    if op.verb.startswith("prepare"):
        try:
            aid = json.loads(reply["stdout"])["approval_id"]
            ApprovalStore().get(aid)
            (job / "approval").write_text(aid)
        except (ValueError, KeyError, TypeError, RuntimeError):
            pass  # Retention also follows references in the actual approval records.
    publish_outputs(reply, job / "outputs")
    secrets = secret_values()
    for key in ("stdout", "stderr"):
        reply[key] = redact(reply[key], secrets)
    return reply


def execute(op, stdin):
    spool = spool_dir()
    spool.mkdir(mode=0o700, parents=True, exist_ok=True)
    job = Path(tempfile.mkdtemp(prefix="job-", dir=spool))
    snapshot = Snapshot(job)
    args = snapshot.arguments(op)
    if op.verb in LOGIN and "--background" not in args and "--notify-telegram" not in args:
        args.append("--notify-telegram")
    cmd = [sys.executable, str(SCRIPT_DIR / (op.tool + ".py")), *args]
    env = safe_environment(snapshot.outputs)
    if op.verb == "web-agent":
        env["ADVISOR_TURN_DIR"] = str(job)
    reply = run_child(cmd, job, env, stdin, op.timeout())
    return finish(op, reply, job)


def referenced_jobs(value, spool):
    if isinstance(value, dict):
        for child in value.values():
            yield from referenced_jobs(child, spool)
    elif isinstance(value, list):
        for child in value:
            yield from referenced_jobs(child, spool)
    elif isinstance(value, str) and value.startswith(str(spool) + "/"):
        yield value[len(str(spool)) + 1:].split("/", 1)[0]


def approval_deadlines(store, spool):
    deadlines = {}
    for path in store.store_dir.glob("apr_*.json"):
        rec = store.get(path.stem)
        expiry = float("inf")
        if rec["status"] in TERMINAL:
            changed = path.stat().st_mtime
            if rec["status"] == "EXPIRED":
                changed = max(changed, float(rec["expires_at"]))
            expiry = changed + 30 * DAY
        deadlines[path.stem] = expiry
        for name in referenced_jobs(rec, spool):
            deadlines[name] = max(expiry, deadlines.get(name, 0))
    return deadlines


def prune(now):
    spool = spool_dir()
    old = [p for p in spool.glob("job-*") if now - p.stat().st_mtime >= 2 * DAY]
    if not old:
        return
    from petition_queue import list_queue
    queued = set(referenced_jobs(list_queue(status="QUEUED", strict=True), spool))
    limits = approval_deadlines(ApprovalStore(), spool)
    for path in old:
        if path.name in queued:
            continue
        marker = path / "approval"
        aid = marker.read_text() if marker.exists() else ""
        if now >= max(limits.get(path.name, 0), limits.get(aid, float("inf") if aid else 0)):
            shutil.rmtree(path)
