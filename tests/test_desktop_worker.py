"""对本机桌面协议做回归验证。打印机和整理任务均使用替身。"""
import json
import os
from pathlib import Path
import secrets
import socket
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from app import __version__
from app import desktop_worker as worker
from app.store import Store


class DesktopWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.tmp)
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": str(self.root / "profile")}))
        self.store = Store(self.root)
        with self.store.connect() as conn:
            conn.execute("UPDATE users SET must_change_password=0 WHERE username='liruiqi'")
        self.jobs, self.printing = Mock(), Mock()
        self.jobs.status.return_value = {"state": "idle"}
        self.jobs.start.return_value = {"state": "queued", "id": "synthetic"}
        self.printing.worker_active = True
        self.printing.status.return_value = {"available": True}
        self.actions = worker.DesktopActions(self.store, self.jobs, self.printing, 3)
        self.client = worker.DesktopWorkerClient(self.root)
        self.key = secrets.token_bytes(32)

    def start_server(self):
        self.server = worker._Server(self.key, self.actions)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.shutdown)
        self.client.directory.mkdir(parents=True)
        self.endpoint = self.client.directory / "endpoint.json"
        self.endpoint.write_text(json.dumps({"port": self.server.server_address[1], "key": self.key.hex()}), "utf-8")

    def test_offline_does_not_submit_or_present_ready_queue(self):
        self.assertFalse(self.client.status()["can_run"])
        self.assertFalse(self.client.printing_status()["available"])
        with self.assertRaisesRegex(worker.DesktopUnavailable, "登录 Windows"):
            self.client.start("liruiqi")
        self.jobs.start.assert_not_called()

    def test_desktop_only_owns_desktop_operations_and_retains_original_results(self):
        self.start_server()
        self.assertEqual(self.client.check()["session_id"], 3)
        self.assertEqual(self.client.check()["version"], __version__)
        self.assertEqual(self.client.status(), {"state": "idle"})
        self.assertEqual(self.client.printing_status(), {"available": True})
        self.assertEqual(self.client.start("liruiqi")["id"], "synthetic")
        self.jobs.start.assert_called_once_with("liruiqi")
        self.printing.start.assert_not_called()

    def test_printer_transition_does_not_disable_manual_job_status(self):
        self.printing.worker_active = False
        self.start_server()
        self.assertFalse(self.client.check()["printing_worker_active"])
        self.assertFalse(self.client.printing_status()["available"])
        self.assertEqual(self.client.status(), {"state": "idle"})
        self.printing.status.assert_not_called()

    def test_rejects_untrusted_fields_operation_and_unprivileged_actor(self):
        self.start_server()
        for op, fields in [("start", {"username": "test_editor"}), ("start", {"username": "liruiqi", "path": "test"}),
                           ("anything", {}), ("printing", {"arguments": []})]:
            with self.subTest(operation=op, fields=fields):
                with self.assertRaises(ValueError):
                    self.client._call(op, **fields)
        self.jobs.start.assert_not_called()
        self.printing.status.assert_not_called()
        self.assertEqual(self.client._call("start", username="zengyue")["state"], "queued")
        self.jobs.start.assert_called_once_with("zengyue")

    def test_captured_request_cannot_be_replayed_on_another_connection(self):
        self.start_server()
        body = worker._encoded({"nonce": secrets.token_hex(16), "operation": "start", "username": "liruiqi"})
        with socket.create_connection(self.server.server_address, timeout=2) as sock, sock.makefile("rb") as stream:
            challenge = worker._line(stream, 64)
            self.assertEqual(worker._line(stream, 64), worker._tag(self.key, b"challenge", challenge, b""))
            signature = worker._tag(self.key, b"request", challenge, body)
            frame = signature + b"\n" + body + b"\n"
            sock.sendall(frame)
            tag, reply = worker._line(stream, 64), worker._line(stream, 1024)
            self.assertEqual(tag, worker._tag(self.key, b"response", signature, reply))
            self.assertEqual(json.loads(reply)["result"]["state"], "queued")
        with socket.create_connection(self.server.server_address, timeout=2) as sock, sock.makefile("rb") as stream:
            self.assertNotEqual(worker._line(stream, 64), challenge)
            worker._line(stream, 64)
            sock.sendall(frame)
            self.assertEqual(stream.read(1), b"")
        self.jobs.start.assert_called_once_with("liruiqi")

    def test_stale_key_cannot_report_success_or_dispatch(self):
        self.start_server()
        self.endpoint.write_text(json.dumps({"port": self.server.server_address[1], "key": secrets.token_hex(32)}), "utf-8")
        with self.assertRaisesRegex(worker.DesktopUnavailable, "登录 Windows"):
            self.client.start("liruiqi")
        self.jobs.start.assert_not_called()
        self.assertFalse(self.client.printing_status()["available"])

    def test_service_session_will_not_start_a_desktop_worker(self):
        with patch.object(worker, "_session_id", return_value=0), self.assertRaisesRegex(RuntimeError, "登录会话"):
            worker.serve(self.root)
        self.assertFalse(self.client.directory.exists())


if __name__ == "__main__":
    unittest.main()
