"""用临时库验证没有桌面执行器时，同事仍可登录、读数据及使用质检工具。"""
from http.client import HTTPConnection
from http.cookies import SimpleCookie
from http import HTTPStatus
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import quote

from tests.dingtalk_fixture import member_session
from app.server import DashboardServer
from app.store import Store
from tests.test_production_order_intake import workbook
from tests.test_store_server import synthetic_snapshot


class PreloginWebTests(TestCase):
    def test_web_is_independent_of_desktop_login(self):
        with TemporaryDirectory() as folder, patch.dict("os.environ", {"LOCALAPPDATA": folder}):
            store = Store(Path(folder))
            store.import_snapshot(synthetic_snapshot())
            account = "boot_viewer"
            temporary = store.create_user(account, "测试同事", "viewer")
            password = "Test-Only-Prelogin-2026"
            store.change_password(account, temporary["initial_password"], password)
            with DashboardServer(("127.0.0.1", 0), store, "127.0.0.1", desktop_worker=True) as server:
                thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
                thread.start()
                try:
                    origin = f"http://127.0.0.1:{server.server_port}"

                    def request(method, path, body=None, headers=None):
                        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                        try:
                            conn.request(method, path, body, headers or {})
                            response = conn.getresponse()
                            return response.status, response.read(), response.getheaders()
                        finally:
                            conn.close()

                    self.assertTrue(json.loads(request("GET", "/health")[1])["desktop_worker"])
                    self.assertEqual(request("GET", "/api/dashboard")[0], HTTPStatus.UNAUTHORIZED)
                    auth = {"Cookie": "dino_session=" + member_session(server, account)["token"]}
                    status, body, _ = request("GET", "/api/dashboard", headers=auth)
                    self.assertEqual(status, HTTPStatus.OK)
                    self.assertEqual(json.loads(body)["items"][0]["id"], "SYNTHETIC-001")
                    for path in ("/api/after-sales", "/api/production"):
                        self.assertEqual(request("GET", path, headers=auth)[0], HTTPStatus.OK)
                    status, body, _ = request("GET", "/api/jobs/current", headers=auth)
                    self.assertEqual(status, HTTPStatus.OK)
                    self.assertFalse(json.loads(body)["can_run"])
                    status, body, _ = request("GET", "/api/production/printing", headers=auth)
                    self.assertEqual(status, HTTPStatus.OK)
                    self.assertFalse(json.loads(body)["available"])
                    status, body, _ = request(
                        "POST", "/api/tools/quality-upload", workbook(),
                        {"Origin": origin, "Content-Type": "application/octet-stream",
                         "X-Order-Filename": quote("合成测试.xlsx"), "X-Quality-Kinds": "labels"})
                    self.assertEqual(status, HTTPStatus.OK, body[:200])
                    self.assertEqual(json.loads(body)["files"][0]["kind"], "labels")
                finally:
                    server.shutdown()
                    thread.join(timeout=2)
