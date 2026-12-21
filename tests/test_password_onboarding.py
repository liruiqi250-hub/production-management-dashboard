"""仅使用临时库和虚构凭据，验证统一初始密码及首次登录改密隔离。"""

import http.client
import json
import secrets
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

from app.server import DashboardServer
from app.store import Store, password_hash
from tests.test_store_server import ResponseHeaders


class PasswordStoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="dino-password-onboarding-")
        self.addCleanup(self.directory.cleanup)
        self.store = Store(self.directory.name)
        self.password = "Synthetic-Current-123"
        # 模拟已经完成首次改密的既有用户；绝不读取真实账号文件或业务库。
        with self.store.connect() as connection:
            for row in connection.execute("SELECT username,salt FROM users").fetchall():
                connection.execute(
                    "UPDATE users SET password_hash=?,must_change_password=0 WHERE username=?",
                    (password_hash(self.password, row["salt"]), row["username"]),
                )

    def make_ready_user(self, username, role="editor"):
        created = self.store.create_user(username, "虚构测试人员", role)
        self.store.change_password(username, created["initial_password"], self.password)
        return username

    def test_fresh_bootstrap_has_no_password_file(self):
        with tempfile.TemporaryDirectory() as directory:
            fresh = Store(directory)
            self.assertEqual({u["username"] for u in fresh.users()}, {"liruiqi", "zengyue"})
            self.assertFalse(list(fresh.private.glob("初始账号*")))
            with fresh.connect() as conn:
                self.assertTrue(all(r[0] == "!" for r in conn.execute("SELECT password_hash FROM users")))

    def test_old_six_column_users_migrate_without_forcing_existing_users(self):
        with tempfile.TemporaryDirectory(prefix="dino-old-password-schema-") as directory:
            private = Path(directory) / "private"
            private.mkdir()
            old_path = private / "production_V0.2.0.sqlite3"
            salt = secrets.token_hex(16)
            with closing(sqlite3.connect(old_path)) as connection, connection:
                connection.execute("""CREATE TABLE users(
                    username TEXT PRIMARY KEY,display_name TEXT NOT NULL,role TEXT NOT NULL,
                    salt TEXT NOT NULL,password_hash TEXT NOT NULL,active INTEGER NOT NULL DEFAULT 1)""")
                connection.execute("INSERT INTO users VALUES(?,?,?,?,?,1)",
                                   ("legacy_user", "虚构旧用户", "viewer", salt, password_hash(self.password, salt)))
            migrated = Store(directory)
            users = migrated.users()
            self.assertEqual(len(users), 1)
            self.assertIs(users[0]["must_change_password"], False)
            result = migrated.login("legacy_user", self.password)
            self.assertIs(result["user"]["must_change_password"], False)
            # 第二次启动不能再次迁移或更改账号状态。
            self.assertIs(Store(directory).users()[0]["must_change_password"], False)

    def test_created_and_individually_reset_users_require_change(self):
        created = self.store.create_user("new_person", "虚构新人员", "editor")
        initial = created["initial_password"]
        login = self.store.login("new_person", initial)
        self.assertIs(login["user"]["must_change_password"], True)
        with self.assertRaises(ValueError):
            self.store.create_api_token("new_person", "不得提前创建", 7)
        self.store.change_password("new_person", initial, self.password)
        self.assertIs(self.store.login("new_person", self.password)["user"]["must_change_password"], False)
        ready_session = self.store.login("new_person", self.password)
        ready_token = self.store.create_api_token("new_person", "虚构旧令牌", 7)
        reset = self.store.reset_user_password("new_person")
        self.assertIsNone(self.store.authenticate(ready_session["token"]))
        self.assertIsNone(self.store.authenticate(ready_token["token"], api=True))
        self.assertIsNone(self.store.login("new_person", self.password))
        self.assertIs(self.store.login("new_person", reset["initial_password"])["user"]["must_change_password"], True)
        self.assertIs(next(u for u in self.store.users() if u["username"] == "new_person")["must_change_password"], True)

    def test_bulk_reset_preserves_roles_and_disabled_state_revokes_all_access(self):
        self.make_ready_user("test_editor")
        self.make_ready_user("test_disabled", "viewer")
        old_sessions, old_tokens = [], []
        for user in self.store.users():
            username = user["username"]
            old_sessions.append(self.store.login(username, self.password)["token"])
            old_tokens.append(self.store.create_api_token(username, "虚构重置前令牌", 7)["token"])
        self.store.disable_user("test_disabled")
        before = {u["username"]: (u["role"], u["active"]) for u in self.store.users()}
        with self.store.connect() as connection:
            previous_audit_id = connection.execute("SELECT coalesce(max(id),0) FROM audit").fetchone()[0]
        temporary_password = "Mock2468"  # 虚构8位临时密码；本人新密码仍需10至120位。
        reset_names = self.store.reset_all_passwords(temporary_password, actor="liruiqi")
        self.assertEqual(set(reset_names), set(before))
        after = self.store.users()
        self.assertEqual({u["username"]: (u["role"], u["active"]) for u in after}, before)
        self.assertTrue(all(u["must_change_password"] is True for u in after))
        for token in old_sessions:
            self.assertIsNone(self.store.authenticate(token))
        for token in old_tokens:
            self.assertIsNone(self.store.authenticate(token, api=True))
        with self.store.connect() as connection:
            users = connection.execute("SELECT salt,password_hash FROM users").fetchall()
            self.assertEqual(len({u["salt"] for u in users}), len(users))
            self.assertEqual(len({u["password_hash"] for u in users}), len(users))
            self.assertEqual(connection.execute("SELECT count(*) FROM sessions").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT count(*) FROM api_tokens WHERE revoked=0").fetchone()[0], 0)
            for user in users:
                self.assertEqual(user["password_hash"], password_hash(temporary_password, user["salt"]))
                self.assertNotEqual(user["password_hash"], temporary_password)
            audit = [dict(row) for row in connection.execute("SELECT * FROM audit WHERE id>?", (previous_audit_id,))]
        self.assertTrue(audit, "批量重置需留下可追溯审计")
        self.assertTrue(any(row["username"] == "liruiqi" for row in audit))
        serialized_audit = json.dumps(audit, ensure_ascii=False)
        for secret in (temporary_password, self.password, *old_sessions, *old_tokens):
            self.assertNotIn(secret, serialized_audit)
        for user in after:
            self.assertIsNone(self.store.login(user["username"], self.password))
            result = self.store.login(user["username"], temporary_password)
            if user["active"]:
                self.assertIs(result["user"]["must_change_password"], True)
            else:
                self.assertIsNone(result, "统一密码不能重新启用已停用的账号")

    def test_change_requires_different_valid_password_and_clears_flag(self):
        self.store.reset_all_passwords(self.password)
        session = self.store.login("liruiqi", self.password)
        for old, new in ((self.password, self.password), (self.password, "Short1234"),
                         (self.password, "X" * 121), ("Wrong-Original-123", "Synthetic-New-456")):
            with self.subTest(new_length=len(new), wrong_original=old != self.password):
                with self.assertRaises(ValueError):
                    self.store.change_password("liruiqi", old, new)
                self.assertIs(self.store.authenticate(session["token"])["must_change_password"], True)
        new_password = "Synthetic-New-456"
        self.store.change_password("liruiqi", self.password, new_password)
        self.assertIsNone(self.store.authenticate(session["token"]))
        self.assertIsNone(self.store.login("liruiqi", self.password))
        login = self.store.login("liruiqi", new_password)
        self.assertIs(login["user"]["must_change_password"], False)
        self.assertIs(next(u for u in self.store.users() if u["username"] == "liruiqi")["must_change_password"], False)
        token = self.store.create_api_token("liruiqi", "改密后允许只读", 7)
        self.assertIsNotNone(self.store.authenticate(token["token"], api=True))

    def test_existing_token_is_denied_if_owner_becomes_pending_change(self):
        session = self.store.login("liruiqi", self.password)
        token = self.store.create_api_token("liruiqi", "虚构有效令牌", 7)
        with self.store.connect() as connection:
            connection.execute("UPDATE users SET must_change_password=1 WHERE username='liruiqi'")
        # 即使令牌尚未被撤销，也必须检查账号当前待改密状态。
        self.assertIsNone(self.store.authenticate(token["token"], api=True))
        self.assertIs(self.store.authenticate(session["token"])["must_change_password"], True)
        with self.assertRaises(ValueError):
            self.store.create_api_token("liruiqi", "不得绕过待改密", 7)


class PasswordHttpTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="dino-password-http-")
        self.addCleanup(self.directory.cleanup)
        self.store = Store(self.directory.name)
        self.password = "Synthetic-Onboard-123"
        self.store.reset_all_passwords(self.password)
        self.server = DashboardServer(("127.0.0.1", 0), self.store, "192.168.10.237")
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def request(self, method, path, data=None, headers=None):
        headers = dict(headers or {})
        if data is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(data)
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(method, path, data, headers)
            response = connection.getresponse()
            return response.status, response.read(), ResponseHeaders(response.getheaders())
        finally:
            connection.close()

    def test_legacy_initial_password_cannot_sign_in(self):
        status, _, headers = self.request("POST", "/api/login", {"username": "liruiqi", "password": self.password})
        self.assertEqual(status, 410)
        self.assertNotIn("dino_session", headers.cookies)
        old = self.store.login("liruiqi", self.password)
        self.assertEqual(self.request("GET", "/api/me", headers={"Cookie": "dino_session=" + old["token"]})[0], 401)
