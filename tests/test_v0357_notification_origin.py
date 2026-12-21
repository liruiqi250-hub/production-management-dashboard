"""V0.3.57 通知与卡片入口切至公司正式域名回归测试（全部使用隔离临时目录与合成数据）。"""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from app.dingtalk_notifications import Notifications, main as notifications_main
from app.notification_cards import check_failure, operator_config
from app.remote_access import RemoteGateway
from app.store import TZ
from tests.test_dingtalk_login import DingTalkFixture
from tests.test_dingtalk_notifications import FakeClient
from tests.test_store_server import synthetic_snapshot

SECRET = "S" * 48
UPSTREAM = "https://kanban.1800813.xyz"
COMPANY = "https://kanban.oceanart.top"
AT = datetime(2026, 12, 21, 16, 10, tzinfo=TZ)


def _install_company_gateway(workspace: Path, *, with_token: bool = True) -> None:
    gw = workspace / "automation" / "company-gateway" / "gateway.mjs"
    gw.parent.mkdir(parents=True, exist_ok=True)
    gw.write_text(
        f"const company = '{COMPANY}';\nconst upstream = '{UPSTREAM}';\n",
        encoding="utf-8",
    )
    if with_token:
        tok = workspace / "private" / "remote_access" / "company" / "connector.token"
        tok.parent.mkdir(parents=True, exist_ok=True)
        tok.write_text("synthetic-token", encoding="utf-8")


class NotificationOriginTests(DingTalkFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.remote_path = self.store.private / "remote_access" / (self.store.path.stem + ".json")
        self.remote_path.parent.mkdir(parents=True, exist_ok=True)
        self.remote_path.write_text(
            json.dumps({"enabled": True, "public_origin": UPSTREAM, "gateway_secret": SECRET}),
            encoding="utf-8",
        )

    def test_gateway_preserves_upstream_origin_and_switches_notification_origin(self):
        _install_company_gateway(self.store.workspace, with_token=True)
        gw = RemoteGateway(self.store)
        self.assertEqual(gw.origin, UPSTREAM)
        self.assertEqual(
            gw.verify("127.0.0.1", {"X-Dino-Gateway-Key": SECRET, "X-Dino-Public-Origin": UPSTREAM}),
            UPSTREAM,
        )
        self.assertEqual(gw.notification_origin, COMPANY)

    def test_explicit_override_fallback_and_invalid_notification_origin_fail_closed(self):
        # 既无 company/connector.token 也无显式覆盖时回退为 gateway.origin
        gw_plain = RemoteGateway(self.store)
        self.assertEqual(gw_plain.notification_origin, UPSTREAM)

        # 显式 notification_origin 优先生效
        self.remote_path.write_text(
            json.dumps({
                "enabled": True,
                "public_origin": UPSTREAM,
                "gateway_secret": SECRET,
                "notification_origin": "https://portal.example.com",
            }),
            encoding="utf-8",
        )
        self.assertEqual(RemoteGateway(self.store).notification_origin, "https://portal.example.com")

        # 非法显式 notification_origin 严格拒绝（fail closed）
        for bad in ("http://portal.example.com", "https://127.0.0.1", "https://portal.example.com/path", ""):
            self.remote_path.write_text(
                json.dumps({
                    "enabled": True,
                    "public_origin": UPSTREAM,
                    "gateway_secret": SECRET,
                    "notification_origin": bad,
                }),
                encoding="utf-8",
            )
            self.assertIsNone(RemoteGateway(self.store).notification_origin, repr(bad))

        # 禁用远端网关时两个入口均不可用
        self.remote_path.write_text(
            json.dumps({"enabled": False, "public_origin": UPSTREAM, "gateway_secret": SECRET}),
            encoding="utf-8",
        )
        gw_off = RemoteGateway(self.store)
        self.assertIsNone(gw_off.origin)
        self.assertIsNone(gw_off.notification_origin)

    def _setup_notifications(self, *, operator_alerts: bool = False):
        _install_company_gateway(self.store.workspace, with_token=True)
        with self.store.connect() as conn:
            conn.execute(
                "INSERT INTO dingtalk_identities VALUES(?,?,?,?)",
                (self.config["corp_id"], "hash-liruiqi", "liruiqi", "2026-10-01T00:00:00+08:00"),
            )
            conn.execute(
                "INSERT INTO dingtalk_identities VALUES(?,?,?,?)",
                (self.config["corp_id"], "hash-zengyue", "zengyue", "2026-10-01T00:00:00+08:00"),
            )
        (self.store.private / "dingtalk" / "notification_sender.json").write_text(
            json.dumps({
                "schema": 1,
                "verified": True,
                "credentials": {"corp_id": self.config["corp_id"], "client_id": self.config["client_id"], "client_secret": "sec"},
                "routes": {
                    "liruiqi": {
                        "username": "liruiqi", "name": "李睿琪", "corp_id": self.config["corp_id"],
                        "subject_hash": "hash-liruiqi", "user_id": "uid-liruiqi",
                        "verified": True, "verified_at": "2026-10-18T10:00:00+08:00",
                    },
                    "zengyue": {
                        "username": "zengyue", "name": "曾悦", "corp_id": self.config["corp_id"],
                        "subject_hash": "hash-zengyue", "user_id": "uid-zengyue",
                        "verified": True, "verified_at": "2026-10-18T10:00:00+08:00",
                    },
                },
            }),
            encoding="utf-8",
        )
        cfg = {
            "enabled": True,
            "sender_profile": "independent",
            "robot_code": self.config["client_id"],
            "cards_approved": True,
            "presentation": "card",
            "group": {"name": "办公群", "verified": True, "enabled": True, "corp_id": self.config["corp_id"], "open_conversation_id": "cid-group"},
            "leader": {"username": "zengyue", "enabled": True},
            "operator_daily": {"username": "liruiqi", "enabled": True},
        }
        if operator_alerts:
            cfg["operator_alerts_enabled"] = True
        (self.store.private / "dingtalk" / "notifications.json").write_text(
            json.dumps(cfg),
            encoding="utf-8",
        )
        client = FakeClient()
        notif = Notifications(self.store, client=client)
        snap = synthetic_snapshot()
        snap.update(imported_at=AT.isoformat(), office_staff=["张英", "银小芹"])
        snap["items"] = []
        snap["after_sales"] = {"cases": []}
        return client, notif, snap

    def test_notifications_and_cards_emit_company_origin_urls(self):
        client, notif, snap = self._setup_notifications(operator_alerts=True)
        self.assertEqual(notif.config()[2], COMPANY)
        self.assertEqual(operator_config(self.store)[2], COMPANY)

        with patch("app.pdf_export.render_report_pdf", return_value=b"%PDF-1.4"):
            notif.deliver(snap, "job-v0357", at=AT)

        self.assertEqual(len(client.calls), 3)
        for _ch, _target, body in client.calls:
            params = json.loads(body)["notification_card"]["msgParam"]
            self.assertEqual(params["actionURL1"], COMPANY + "/")
            self.assertTrue(params["actionURL2"].startswith(COMPANY + "/?report="))
            self.assertNotIn("1800813", body)

        client.calls.clear()
        check_failure(
            self.store,
            {"id": "job-fail", "started_at": AT.replace(hour=15, minute=45).isoformat(), "state": "failed"},
            at=AT.replace(hour=16, minute=35),
            deadline=True,
            service=notif,
        )
        self.assertEqual(len(client.calls), 1)
        self.assertIn(COMPANY + "/", client.calls[0][2])
        self.assertNotIn("1800813", client.calls[0][2])

    def test_revision_resend_respects_new_idempotence_scope_and_rejects_invalid_inputs(self):
        client, notif, snap = self._setup_notifications()

        with patch("app.pdf_export.render_report_pdf", return_value=b"%PDF-1.4"):
            notif.deliver(snap, "job-v0357", at=AT)
            self.assertEqual(len(client.calls), 3)
            client.calls.clear()

            # 普通重跑仍保持当日幂等，不重复发送
            notif.deliver(snap, "job-v0357", at=AT)
            self.assertEqual(len(client.calls), 0)

            # 带修订标识 --resend 补发时允许按新幂等域发送一次，并携带公司正式域名
            notif.deliver(snap, "job-v0357", at=AT, revision="v0.3.57")
            self.assertEqual(len(client.calls), 3)
            for _ch, _target, body in client.calls:
                params = json.loads(body)["notification_card"]["msgParam"]
                self.assertEqual(params["actionURL1"], COMPANY + "/")
                self.assertTrue(params["actionURL2"].startswith(COMPANY + "/?report="))
                self.assertNotIn("1800813", body)
            client.calls.clear()

            # 同修订标识二次调用依然幂等去重
            notif.deliver(snap, "job-v0357", at=AT, revision="v0.3.57")
            self.assertEqual(len(client.calls), 0)

        for bad_rev in ("", "   ", "bad/rev", "a" * 41):
            with self.assertRaises(ValueError):
                notif.deliver(snap, "job-v0357", at=AT, revision=bad_rev)
        with self.assertRaises(ValueError):
            notif.deliver(snap, "job-v0357", at=AT, test=True, revision="v0.3.57")
        with self.assertRaises(ValueError):
            notif.deliver(snap, "job-v0357", at=AT, retry_failed=True, revision="v0.3.57")

        for conflict_flag in ("--test", "--preview", "--retry-failed"):
            with patch.object(sys, "argv", ["app.dingtalk_notifications", "--resend", "v0.3.57", conflict_flag]):
                with self.assertRaises(SystemExit):
                    notifications_main()


if __name__ == "__main__":
    unittest.main()
