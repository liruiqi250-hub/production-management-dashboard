"""V0.3.58 免绑定直接钉钉登录、李睿琪/曾悦双管理员与下线账号管理回归测试（全隔离合成数据）。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from app.desktop_worker import DesktopActions
from app.dingtalk_login import LoginError
from app.jobs import Jobs
from app.permissions import permission_profile
from app.production_printing import ProductionPrinting
from app.store import Store
import tests.test_dingtalk_login as ding_mod
import tests.test_store_server as store_mod


class DirectDingTalkUnitTests(unittest.TestCase):
    def setUp(self):
        class _HttpHarness(ding_mod.DingTalkHttpTests):
            def runTest(self):
                pass

        self._harness = _HttpHarness("runTest")
        self._harness.setUp()
        self.addCleanup(self._harness.doCleanups)
        self.store = self._harness.store
        self.ding = self._harness.ding
        self.config = self._harness.config
        self.server = self._harness.server
        self.store.create_user("yinxiaoqin", "银小芹", "editor", passwordless=True, actor="liruiqi")
        self.store.create_user("zhangying", "张英", "editor", passwordless=True, actor="liruiqi")

    def request(self, method, path, data=None, cookie="", csrf=""):
        return self._harness.request(method, path, data, cookie, csrf)

    @staticmethod
    def cookies(headers):
        return ding_mod.DingTalkHttpTests.cookies(headers)

    def save_config(self):
        self._harness.save_config()

    def test_bootstrap_and_existing_db_migration_set_both_admins(self):
        with self.store.connect() as conn:
            conn.execute("UPDATE users SET role='editor' WHERE username='zengyue'")
            conn.execute("INSERT INTO items VALUES('item-keep','{}','{}')")
        reloaded = Store(self.store.workspace)
        by_name = {u["username"]: u for u in reloaded.users()}
        self.assertEqual(by_name["liruiqi"]["role"], "admin")
        self.assertEqual(by_name["zengyue"]["role"], "admin")
        self.assertEqual(by_name["zhangying"]["role"], "editor")
        with reloaded.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM items WHERE id='item-keep'").fetchone()[0], 1)

    def test_oauth_unknown_colleague_signs_in_directly_as_viewer_and_ignores_spoofed_nick(self):
        for idx, spoof in enumerate(("普通同事", "李睿琪", "曾悦", "张英", "银小芹"), start=1):
            subject = f"new-oauth-subject-{idx}"
            status, headers, _ = self.request("GET", "/auth/dingtalk/start")
            self.assertEqual(status, 303)
            state = parse_qs(urlsplit(dict(headers)["Location"]).query)["state"][0]
            oauth_cookie = self.cookies(headers)["dino_ding_oauth"].value
            with patch.object(
                self.ding,
                "exchange",
                return_value={"subject": subject, "display_name": spoof, "verified_name": ""},
            ):
                status, headers, _ = self.request(
                    "GET",
                    f"/auth/dingtalk/callback?state={state}&authCode=code-{idx}",
                    cookie="dino_ding_oauth=" + oauth_cookie,
                )
            self.assertEqual(status, 303)
            self.assertEqual(dict(headers)["Location"], "/?dingtalk=ok")
            jar = self.cookies(headers)
            session_token = jar["dino_session"].value
            self.assertTrue(session_token.startswith("ding."))
            self.assertEqual(jar["dino_ding_binding"].value, "")

            _, _, me_body = self.request("GET", "/api/me?summary=1", cookie="dino_session=" + session_token)
            me = json.loads(me_body)
            self.assertEqual(me["user"]["role"], "viewer")
            self.assertEqual(me["user"]["permissions"]["manage_all"], False)
            self.assertEqual(me["user"]["permissions"]["can_write"], False)
            self.assertIsNone(me["user"]["permissions"]["office_name"])
            self.assertIsNone(me["summary"]["mine_open"])
            self.assertTrue(me["user"]["username"].startswith("dd_"))

    def test_workbench_auto_links_unbound_office_editor_and_upgrades_preexisting_oauth_viewer(self):
        url, cookie = self.ding.start()
        state = parse_qs(urlsplit(url).query)["state"][0]
        with patch.object(
            self.ding,
            "exchange",
            return_value={"subject": "yin-union-1", "display_name": "银小芹", "verified_name": ""},
        ):
            first = self.ding.callback(state, cookie, "oauth-first")
        temp_user = first["session"]["user"]
        self.assertEqual(temp_user["role"], "viewer")
        self.assertTrue(temp_user["username"].startswith("dd_"))
        token_secret = self.store.create_api_token(temp_user["username"], "个人只读", 7, dingtalk=True)["token"]

        nonce_pub, wb_cookie = self.ding.workbench_start()
        with patch.object(
            self.ding,
            "_api",
            side_effect=[
                {"access_token": "corp-app-token", "expires_in": 7200},
                {"errcode": 0, "result": {"unionid": "yin-union-1", "userid": "uid-yin", "name": "银小芹"}},
            ],
        ):
            upgraded = self.ding.workbench_login(nonce_pub["nonce"], wb_cookie, "native-code")
        self.assertEqual(upgraded["session"]["user"]["username"], "yinxiaoqin")
        self.assertEqual(upgraded["session"]["user"]["role"], "editor")
        prof = permission_profile(upgraded["session"]["user"], self.store.workspace)
        self.assertEqual(prof["office_name"], "银小芹")
        self.assertTrue(prof["can_write"])
        self.assertFalse(prof["manage_all"])
        migrated_auth = self.store.authenticate(token_secret, api=True, dingtalk=True)
        self.assertEqual(migrated_auth["username"], "yinxiaoqin")

    def test_workbench_never_auto_claims_admin_account_by_name(self):
        nonce_pub, wb_cookie = self.ding.workbench_start()
        with patch.object(
            self.ding,
            "exchange_workbench",
            return_value={"subject": "fake-admin-subject", "display_name": "李睿琪", "verified_name": "李睿琪"},
        ):
            res = self.ding.workbench_login(nonce_pub["nonce"], wb_cookie, "native-code")
        user = res["session"]["user"]
        self.assertNotEqual(user["username"], "liruiqi")
        self.assertEqual(user["role"], "viewer")
        self.assertFalse(permission_profile(user, self.store.workspace)["manage_all"])

    def test_disabled_colleague_is_blocked_and_concurrent_first_login_is_atomic(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(
                    lambda _: self.ding.finish_identity(
                        {"subject": "concurrent-sub", "display_name": "并发同事", "verified_name": "并发同事"}
                    ),
                    range(2),
                )
            )
        usernames = {r["session"]["user"]["username"] for r in results}
        self.assertEqual(len(usernames), 1)
        uid = next(iter(usernames))
        with self.store.connect() as conn:
            conn.execute("UPDATE users SET active=0 WHERE username=?", (uid,))
        with self.assertRaises(LoginError):
            self.ding.finish_identity({"subject": "concurrent-sub", "display_name": "并发同事", "verified_name": "并发同事"})


class DualAdminAndRetiredRoutesHttpTests(unittest.TestCase):
    setUp = store_mod.StoreServerTests.setUp
    close_server = store_mod.StoreServerTests.close_server
    request = store_mod.StoreServerTests.request
    login = store_mod.StoreServerTests.login

    def test_liruiqi_and_zengyue_share_identical_full_admin_capabilities(self):
        for name in ("liruiqi", "zengyue"):
            headers = self.login(name)
            me = json.loads(self.request("GET", "/api/me", headers=headers)[1])
            self.assertEqual(me["user"]["role"], "admin", name)
            self.assertTrue(me["user"]["permissions"]["manage_all"], name)
            self.assertTrue(me["user"]["permissions"]["can_write"], name)
            self.assertEqual(
                self.request("POST", "/api/items", {"title": f"{name}管理员新建事项"}, headers)[0],
                201,
            )
            status_order, body_order, _ = self.request(
                "POST",
                "/api/production/orders",
                {"title": f"{name}管理员建档生产单"},
                headers,
            )
            self.assertEqual(status_order, 201)
            order_id = json.loads(body_order)["id"]
            self.assertEqual(
                self.request(
                    "POST",
                    "/api/production/pieces",
                    {"order_id": order_id, "piece_label": "1号", "product_name": "霸王龙"},
                    headers,
                )[0],
                201,
            )
            with patch.object(self.server.jobs, "start", return_value={"state": "queued"}):
                self.assertEqual(self.request("POST", "/api/jobs", {}, headers)[0], 202)

        actions = DesktopActions(self.store, Jobs(self.store.workspace), ProductionPrinting(self.store, self.server.production_documents), 1)
        with patch.object(actions.jobs, "start", return_value={"state": "queued"}):
            self.assertEqual(actions.execute({"operation": "start", "nonce": "a" * 32, "username": "zengyue"})["state"], "queued")
        with self.assertRaises(ValueError):
            actions.execute({"operation": "start", "nonce": "b" * 32, "username": "test_editor"})

    def test_retired_account_management_and_binding_routes_return_410_and_require_auth(self):
        self.assertEqual(self.request("GET", "/api/users")[0], 401)
        self.assertEqual(self.request("POST", "/api/auth/dingtalk/approve", {"username": "x", "code": "0" * 12})[0], 401)
        for actor_name in ("liruiqi", "zengyue", "test_editor", "test_viewer"):
            headers = self.login(actor_name)
            self.assertEqual(self.request("GET", "/api/users", headers=headers)[0], 410)
            self.assertEqual(
                self.request("POST", "/api/users", {"username": "x", "display_name": "甲", "role": "viewer"}, headers)[0],
                410,
            )
            self.assertEqual(
                self.request("PATCH", "/api/users/test_editor", {"active": False}, headers)[0],
                410,
            )
            self.assertEqual(
                self.request("POST", "/api/auth/dingtalk/approve", {"username": "x", "code": "0" * 12}, headers)[0],
                410,
            )

    def test_ui_removed_user_management_and_binding_and_kept_readonly_tokens(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "web/index.html").read_text("utf-8")
        app_js = (root / "web/app.js").read_text("utf-8")
        for forbidden in ("user-management", "user-form", "user-list", "dingtalk-binding", "dingtalk-approval-code", "关联钉钉", "/api/users", "/api/auth/dingtalk/approve"):
            self.assertNotIn(forbidden, html)
            self.assertNotIn(forbidden, app_js)
        for kept in ("token-form", "token-list", "codex-instructions", "只读接口与说明"):
            self.assertIn(kept, html)


if __name__ == "__main__":
    unittest.main()
