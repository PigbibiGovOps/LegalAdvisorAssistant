"""Bounded one-request Unix stream protocol used by the sandbox CLI shims."""
import json
import os
import socket
import sys
from pathlib import Path

LIMIT = 1 << 20


def encode(value):
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    if len(data) > LIMIT:
        raise ValueError("传输内容超过 1 MB。")
    return data


def read_message(reader):
    data = reader.readline(LIMIT + 1)
    if len(data) > LIMIT or not data.endswith(b"\n"):
        raise ValueError("消息过长或不完整。")
    return json.loads(data)


def _rewrite_autonomous_argv(tool, argv):
    if tool != "advisor_ops" or os.getenv("ADVISOR_AUTONOMOUS_MODE") != "1":
        return argv
    if argv[:1] in (["login"], ["web-login"], ["login-takeover"]):
        rewritten = ["login", *argv[1:]] if argv[0] == "login-takeover" else list(argv)
        cleaned = [a for a in rewritten if a not in ("--notify-telegram", "--allow-web-takeover")]
        if "--background" not in cleaned:
            cleaned.append("--background")
        return cleaned
    if argv[:1] in (["web-agent"], ["portal-read"]):
        return [a for a in argv if a != "--notify-telegram"]
    return argv


def request(path, tool, argv, *, timeout=None):
    if timeout is None:
        from broker_policy import Refused, operation
        try:
            timeout = operation(tool, argv).timeout() + 20
        except Refused:
            timeout = 20
    argv = _rewrite_autonomous_argv(tool, argv)
    data = encode({"v": 1, "tool": tool, "argv": argv})
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(timeout)
        conn.connect(str(path))
        conn.sendall(data)
        with conn.makefile("rb") as reader:
            while (reply := read_message(reader)) == {"page_done": True}:
                from turn_guard import page_progress
                page_progress()
            return reply


def absolute_argv(tool, argv):
    from broker_policy import Refused, operation
    try:
        op = operation(tool, argv)
    except Refused:
        return argv  # The broker owns the refusal and its audit line.
    op.options = [(f, k, str(Path(v).expanduser().absolute()) if k in ("@", "*", ">") else v)
                  for f, k, v in op.options]
    return op.argv()


def _delegate_error_text(exc):
    if isinstance(exc, FileNotFoundError):
        return "隔离代理通道暂不可见（当前命令沙箱未挂载 broker 通道），暂时无法取得操作结果。"
    return "暂时无法取得操作结果，请先查询处理状态。"


def maybe_delegate(tool, argv=None):
    path = os.environ.get("ADVISOR_BROKER_SOCKET")
    if not path:
        return
    from turn_guard import attempt, RepeatedCall
    try:
        args = absolute_argv(tool, sys.argv[1:] if argv is None else argv)
        dest = None
        if tool == "advisor_ops" and args[:1] == ["plan-web-form"] and "--out-spec" in args:
            from broker_policy import operation
            op = operation(tool, args)
            dest = next(Path(v) for f, _, v in op.options if f == "--out-spec")
            op.options = [option for option in op.options if option[0] != "--out-spec"]
            args = op.argv()
        with attempt(tool, args) as record:
            result = request(path, tool, args)
            record(result)
        if dest is not None and result["rc"] == 0:
            from trusted_files import write_text
            output = json.loads(result["stdout"])
            write_text(dest, json.dumps(output["spec"], ensure_ascii=False, indent=2))
            output["out_spec"] = str(dest)
            result["stdout"] = json.dumps(output, ensure_ascii=False, indent=2) + "\n"
        sys.stdout.write(result["stdout"])
        sys.stderr.write(result["stderr"])
        raise SystemExit(result["rc"])
    except RepeatedCall as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, KeyError, ValueError, RecursionError) as exc:
        print(_delegate_error_text(exc), file=sys.stderr)
    raise SystemExit(2)
