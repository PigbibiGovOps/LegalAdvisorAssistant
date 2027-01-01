#!/usr/bin/env python3
"""Owner-side, bounded Unix socket broker. Each connection carries exactly one operation."""
import json
import os
import socket
import socketserver
import struct
import threading
import time

from broker_client import encode, read_message
from broker_jobs import progress, execute, prune, result, state_dir
from broker_policy import Refused, operation


def validate(message):
    if not isinstance(message, dict) or set(message) - {"v", "tool", "argv", "stdin"}:
        raise Refused("请求包含未开放的字段。")
    if type(message.get("v")) is not int or message["v"] != 1 or not isinstance(message.get("stdin", ""), str):
        raise Refused("请求版本或输入格式无效。")
    return operation(message.get("tool"), message.get("argv"))


_SO_PEERCRED = getattr(socket, "SO_PEERCRED", None)
_LOCAL_PEERCRED = getattr(socket, "LOCAL_PEERCRED", 1)


def _peer_uid(req) -> int:
    if _SO_PEERCRED is not None or not isinstance(req, socket.socket):
        opt = _SO_PEERCRED if _SO_PEERCRED is not None else 17
        return struct.unpack("3i", req.getsockopt(socket.SOL_SOCKET, opt, 12))[1]
    raw = req.getsockopt(0, _LOCAL_PEERCRED, 76)
    return struct.unpack("Ii", raw[:8])[1]


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        uid = op = None
        try:
            uid = _peer_uid(self.request)
            if uid != os.getuid():
                raise Refused("连接身份无权执行操作。")
            self.request.settimeout(5)
            message = read_message(self.rfile)
            op = validate(message)
            token = progress.set(lambda: self.wfile.write(encode({"page_done": True}))) if op.verb == "web-agent" else None
            try:
                reply = self.server.execute(op, message.get("stdin", ""))
            finally:
                if token:
                    progress.reset(token)
            data = encode(reply)
        except Refused as exc:
            reply = result(2, stderr=str(exc) + "\n")
            data = encode(reply)
        except (ValueError, RecursionError, TypeError):
            reply = result(2, stderr="请求、材料清单或输出格式无效，或已超过大小限制。\n")
            data = encode(reply)
        except OSError:
            reply = result(2, stderr="无法安全打开文件或连接，请检查路径和服务状态。\n")
            data = encode(reply)
        except Exception:
            reply = result(1, stderr="操作结果未能确认，请先查询处理状态。\n")
            data = encode(reply)
        self.server.audit(uid, op, reply["rc"])
        try:
            self.wfile.write(data)
        except OSError:
            pass


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = False
    execute = staticmethod(execute)

    def __init__(self, path):
        self.slots = threading.BoundedSemaphore(4)
        self.last_prune = 0
        super().__init__(str(path), Handler)

    def serve_forever(self, poll_interval=0.05):
        return super().serve_forever(poll_interval)

    def process_request(self, request, address):
        self.slots.acquire()
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()

    def audit(self, uid, op, rc):
        # Only names from the parsed table may enter the journal.
        print(json.dumps(dict(time=int(time.time()), uid=uid, tool=op.tool if op else None,
                              verb=op.verb if op else None, rc=rc)), flush=True)

    def service_actions(self):
        now = time.time()
        if now - self.last_prune >= 3600:
            self.last_prune = now
            try:
                prune(now)
            except (OSError, ValueError, KeyError, RuntimeError):
                pass  # Keep snapshots if the approval store is unavailable.


def ready():
    address = os.environ.get("NOTIFY_SOCKET")
    if address:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as conn:
            conn.sendto(b"READY=1", address.replace("@", "\0", 1) if address.startswith("@") else address)


def main():
    if os.environ.get("ADVISOR_AGENT_SANDBOX") != "on":
        return 0
    os.umask(0o077)
    directory = state_dir() / "broker-socket"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "s"
    path.unlink(missing_ok=True)
    with Server(path) as server:
        ready()
        server.serve_forever()


if __name__ == "__main__":
    raise SystemExit(main())
