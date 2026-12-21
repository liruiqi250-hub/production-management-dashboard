"""登录桌面中的打印与整理执行器。网页端只发送固定的本机请求。"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import socket
import socketserver
import threading

from app import __version__
from app.jobs import Jobs, file_lock
from app.production_printing import MAX_SHEETS, PRINTER_NAME, SUBMITTED_MESSAGE, ProductionPrinting


ROOT = Path(__file__).resolve().parents[1]
OFFLINE = "请先在服务电脑登录 Windows，等待桌面执行器就绪。"
UNKNOWN = "桌面执行器的回复中断，请先查看整理状态，再决定是否重试。"


class DesktopUnavailable(ValueError):
    """未能在已登录的桌面中确认请求结果。"""


def _directory(workspace):
    # 默认用户 LocalAppData 的 ACL 限当前账户、SYSTEM 及管理员。
    identity = hashlib.sha256(str(Path(workspace).resolve()).casefold().encode("utf-8")).hexdigest()
    local_app_data = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    return local_app_data / "ProductionDashboard" / "desktop-worker" / identity


def _session_id():
    import ctypes
    identifier = ctypes.c_ulong()
    if os.name != "nt" or not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(identifier)):
        raise RuntimeError("无法核验 Windows 桌面会话。")
    return identifier.value


def _encoded(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def _line(stream, maximum):
    data = stream.readline(maximum + 2)
    if not data.endswith(b"\n") or len(data) > maximum + 1:
        raise ValueError("本机执行器消息无效。")
    return data[:-1]


def _tag(key, purpose, challenge, body):
    return hmac.digest(key, purpose + b":" + challenge + b":" + body, "sha256").hex().encode("ascii")


def _printing_unavailable(reason):
    return {"enabled": False, "available": False, "printer_name": PRINTER_NAME,
            "reason": reason, "copies_max": 5, "total_sheets_max": MAX_SHEETS,
            "notice": SUBMITTED_MESSAGE}


class DesktopWorkerClient:
    def __init__(self, workspace):
        self.directory = _directory(workspace)

    def _call(self, operation, **fields):
        dispatched = False
        try:
            endpoint = json.loads((self.directory / "endpoint.json").read_text("utf-8"))
            port, key = endpoint["port"], bytes.fromhex(endpoint["key"])
            if type(port) is not int or not 0 < port < 65536 or len(key) != 32:
                raise ValueError("invalid endpoint")
            with socket.create_connection(("127.0.0.1", port), timeout=2) as sock, sock.makefile("rb") as stream:
                sock.settimeout(25)
                challenge = _line(stream, 64)
                if not re.fullmatch(rb"[0-9a-f]{64}", challenge):
                    raise ValueError("invalid challenge")
                if not hmac.compare_digest(_line(stream, 64), _tag(key, b"challenge", challenge, b"")):
                    raise ValueError("invalid desktop identity")
                # 每条连接独立挑战；回复还必须证明掌握密钥并绑定本次具体请求。
                body = _encoded({"operation": operation, "nonce": secrets.token_hex(16), **fields})
                signature = _tag(key, b"request", challenge, body)
                dispatched = True
                sock.sendall(signature + b"\n" + body + b"\n")
                response_tag = _line(stream, 64)
                response = _line(stream, 4 * 1024 * 1024)
                if not hmac.compare_digest(response_tag, _tag(key, b"response", signature, response)):
                    raise ValueError("invalid response authentication")
                result = json.loads(response)
                if not isinstance(result, dict):
                    raise ValueError("invalid response")
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise DesktopUnavailable(UNKNOWN if dispatched and operation == "start" else OFFLINE) from exc
        if "error" in result:
            raise ValueError(result["error"])
        return result["result"]

    def check(self):
        return self._call("check")

    def status(self):
        try:
            return self._call("status")
        except DesktopUnavailable:
            return {"state": "offline", "can_run": False, "message": OFFLINE}

    def start(self, username):
        return self._call("start", username=username)

    def printing_status(self):
        try:
            return self._call("printing")
        except DesktopUnavailable:
            return _printing_unavailable(OFFLINE)


class DesktopActions:
    def __init__(self, store, jobs, printing, session):
        self.store, self.jobs, self.printing, self.session = store, jobs, printing, session

    def execute(self, data):
        operation = data.get("operation")
        fields = {"operation", "nonce", "username"} if operation == "start" else {"operation", "nonce"}
        if set(data) != fields or not re.fullmatch(r"[0-9a-f]{32}", str(data.get("nonce"))):
            raise ValueError("桌面请求格式无效。")
        if operation == "check":
            return {"version": __version__, "session_id": self.session, "pid": os.getpid(),
                    "printing_worker_active": self.printing.worker_active}
        if operation == "status":
            return self.jobs.status()
        if operation == "printing":
            if not self.printing.worker_active:
                return _printing_unavailable("桌面执行器正在等待本机打印队列就绪，请稍后再试。")
            return self.printing.status()
        if operation != "start":
            raise ValueError("不支持该桌面操作。")
        username = data["username"]
        if not isinstance(username, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{3,32}", username):
            raise ValueError("整理账号无效。")
        with self.store.connect() as conn:
            actor = conn.execute("SELECT role,active,must_change_password FROM users WHERE username=?", (username,)).fetchone()
        if not actor or actor["role"] != "admin" or not actor["active"] or actor["must_change_password"]:
            raise ValueError("当前账号不能启动整理。")
        return self.jobs.start(username)


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            self.connection.settimeout(3)
            challenge = secrets.token_hex(32).encode("ascii")
            self.wfile.write(challenge + b"\n" + _tag(self.server.key, b"challenge", challenge, b"") + b"\n")
            tag = _line(self.rfile, 64)
            body = _line(self.rfile, 2048)
            if not hmac.compare_digest(tag, _tag(self.server.key, b"request", challenge, body)):
                return
            try:
                data = json.loads(body)
                if not isinstance(data, dict):
                    raise ValueError("桌面请求格式无效。")
                reply = {"result": self.server.actions.execute(data)}
            except ValueError as exc:
                reply = {"error": str(exc)}
            except Exception:
                reply = {"error": "桌面操作返回异常，请查看整理状态或本机运行日志。"}
            payload = _encoded(reply)
            self.wfile.write(_tag(self.server.key, b"response", tag, payload) + b"\n" + payload + b"\n")
        except (ValueError, OSError):
            return


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, key, actions):
        self.key, self.actions = key, actions
        self.slots = threading.BoundedSemaphore(12)
        super().__init__(("127.0.0.1", 0), _Handler)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()


def serve(workspace):
    from app.production_documents import ProductionDocuments
    from app.store import Store

    session = _session_id()
    if session == 0:
        raise RuntimeError("桌面执行器需要 Windows 登录会话。")
    directory = _directory(workspace)
    directory.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        try:
            stack.enter_context(file_lock(directory / "worker.lock"))
        except ValueError:
            return 0
        store = Store(workspace)
        printing = ProductionPrinting(store, ProductionDocuments(store))
        actions = DesktopActions(store, Jobs(workspace), printing, session)
        key = secrets.token_bytes(32)
        server = stack.enter_context(_Server(key, actions))
        printing.start()
        stack.callback(printing.stop)
        endpoint = directory / "endpoint.json"
        temporary = directory / "endpoint.tmp"
        temporary.write_text(json.dumps({"port": server.server_address[1], "key": key.hex()}), encoding="utf-8")
        temporary.replace(endpoint)
        stack.callback(endpoint.unlink, missing_ok=True)
        server.serve_forever()
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="核验当前工作区的桌面执行器")
    args = parser.parse_args()
    if not args.check:
        return serve(ROOT)
    try:
        result = DesktopWorkerClient(ROOT).check()
        print(json.dumps(result))
        return 0 if result["version"] == __version__ and result["session_id"] > 0 else 1
    except ValueError:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
