"""V0.3.55 升级回归验证：非Codex整理流、2027工作日历、电子表格门禁、并发回写与安全加固。"""
from __future__ import annotations

import hashlib
from http import HTTPStatus
from http.client import HTTPConnection
import io
import json
from pathlib import Path
from types import SimpleNamespace
import socket
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
import zipfile

from app.after_sales import AfterSales
from app.cache_gate import audit_manifest_media, compact_previous
from app.jobs import Jobs, check_manifest, finalize_job, run_job, verify_candidates, write_json
from app.normalize import SOURCE_GROUPS
from app.production import Production
from app.production_documents import ProductionDocuments
from app.production_order_intake import ProductionOrderIntake
from app.quality_upload import XML_LIMIT, generate_quality_upload
from app.reports import build_report, render_report_csv, render_report_html
from app.server import DashboardServer
from app.store import ConflictError, Store, TZ
from app.workdays import is_workday, priority
from datetime import datetime
from tests.dingtalk_fixture import member_session
from tests.test_production_order_intake import workbook
from tests.test_store_server import synthetic_snapshot


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Workday2027Tests(unittest.TestCase):
    def test_2027_official_holidays_and_cross_year_priority(self):
        self.assertFalse(is_workday(datetime(2027, 1, 1).date()))
        self.assertFalse(is_workday(datetime(2027, 1, 3).date()))
        self.assertFalse(is_workday(datetime(2027, 2, 5).date()))
        self.assertFalse(is_workday(datetime(2027, 2, 13).date()))
        self.assertFalse(is_workday(datetime(2027, 10, 1).date()))
        self.assertTrue(is_workday(datetime(2027, 1, 4).date()))
        self.assertTrue(is_workday(datetime(2027, 1, 31).date()))
        # 2026-12-30 10:00 -> 2027-01-05 10:00 扣除 01-01~01-03 恰为 3 个工厂工作日 (12-31, 01-04, 01-05)
        item = {"status": "待处理", "first_seen": "2026-12-30T10:00:00+08:00"}
        res = priority(item, datetime(2027, 1, 5, 10, 0, tzinfo=TZ))
        self.assertEqual(res["workdays"], 3)
        self.assertTrue(res["urgent"])


class JobsNonCodexAndCacheGateTests(unittest.TestCase):
    def _empty_manifest(self, folder: Path, scope: str, period: dict, extra_msgs=None) -> Path:
        ids = SOURCE_GROUPS if scope == "production" else {"dayang": "虚构售后1", "yunyi": "虚构售后2", "jinnai": "虚构售后3"}
        rows = []
        for sid, group_name in ids.items():
            row = {"source_id": sid, "group": group_name, "status": "verified_empty_range",
                   "message_count": 0, "exact_match_count": 1, "binding_verified": True}
            if extra_msgs and sid in extra_msgs:
                src = folder / f"{sid}.json"
                msgs = extra_msgs[sid]
                write_json(src, {"chat_name": group_name, "messages": msgs})
                row.update(status="exported", message_count=len(msgs),
                           source_json=str(src), source_sha256=_sha_bytes(src.read_bytes()))
            rows.append(row)
        m_path = folder / "collection_manifest_V0.1.3.json"
        write_json(m_path, {
            "status": "exported",
            "sensitive_cache_cleanup": True,
            "start_inclusive": period["start"],
            "end_exclusive": period["end"],
            "export_results": rows,
        })
        return m_path

    def test_start_succeeds_without_codex_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            Store(root)
            (root / "private/wechat_binding.json").write_text("{}", "utf-8")
            py = root / "vendor/wechat/python/python.exe"
            py.parent.mkdir(parents=True)
            py.write_bytes(b"")
            jobs = Jobs(root)
            self.assertTrue(jobs.status()["can_run"])
            with patch("app.jobs.codex_executable", return_value=None), patch("app.jobs.subprocess.Popen") as popen:
                status = jobs.start("liruiqi", prepare_only=True)
            self.assertEqual(status["state"], "queued")
            self.assertEqual(status["analysis_mode"], "antigravity")
            self.assertFalse(status["can_run"])
            self.assertIn("--prepare-only", popen.call_args.args[0])

    def test_spreadsheet_gate_blocks_missing_sheet_and_excludes_missing_media(self):
        snap = synthetic_snapshot()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            Store(root)
            job_id = "a" * 32
            jobs = Jobs(root)
            folder = jobs.path.parent / job_id
            folder.mkdir(parents=True)
            write_json(jobs.path, {"id": job_id, "state": "queued", "started_at": "2026-10-12T15:45:00+08:00"})

            def fake_collect_with_missing_sheet(args, **kwargs):
                scope = args[args.index("--scope") + 1]
                out = Path(args[args.index("--out") + 1])
                extra = None
                if scope == "production":
                    extra = {"production_01": [{
                        "source_db": "message\\message_1.db", "local_id": 10, "server_id": "S10",
                        "time": "2026-10-12T10:00:00+08:00", "sender": "张英", "type": "文件",
                        "content": "[文件] 缺失订单.xlsx",
                        "media": {"kind": "file", "name": "缺失订单.xlsx", "available": False, "reason": "本机未找到文件"},
                    }]}
                self._empty_manifest(out, scope, snap["period"], extra)
                return SimpleNamespace(returncode=0)

            with patch("app.jobs.subprocess.run", side_effect=fake_collect_with_missing_sheet):
                code = run_job(root, job_id, prepare_only=True)
            self.assertEqual(code, 2)
            self.assertEqual(jobs.status()["state"], "blocked_missing_spreadsheet")
            self.assertTrue((folder / "missing_spreadsheets.json").is_file())

            # 再测试缺少图片时的降级排除（不阻断，但禁止AI候选引用）
            job2 = "b" * 32
            folder2 = jobs.path.parent / job2
            folder2.mkdir(parents=True)
            write_json(jobs.path, {"id": job2, "state": "queued", "started_at": "2026-10-12T15:45:00+08:00"})

            def fake_collect_with_missing_img(args, **kwargs):
                scope = args[args.index("--scope") + 1]
                out = Path(args[args.index("--out") + 1])
                extra = None
                if scope == "production":
                    extra = {"production_02": [
                        {"source_db": "message\\message_1.db", "local_id": 20, "server_id": "S20",
                         "time": "2026-10-12T10:00:00+08:00", "sender": "张英", "type": "文本",
                         "content": "需要核对图号"},
                        {"source_db": "message\\message_1.db", "local_id": 21, "server_id": "S21",
                         "time": "2026-10-12T10:01:00+08:00", "sender": "张英", "type": "图片",
                         "content": "[图片]", "media": {"kind": "image", "available": False, "reason": "缩略图未下载"}},
                    ]}
                self._empty_manifest(out, scope, snap["period"], extra)
                return SimpleNamespace(returncode=0)

            with patch("app.jobs.subprocess.run", side_effect=fake_collect_with_missing_img):
                code2 = run_job(root, job2, prepare_only=True)
            self.assertEqual(code2, 0)
            self.assertEqual(jobs.status()["state"], "awaiting_analysis")
            inp = json.loads((folder2 / "analysis_input.json").read_text("utf-8"))
            p02_msgs = [g for g in inp["production"] if g["source_id"] == "production_02"][0]["messages"]
            self.assertEqual(len(p02_msgs), 1)
            self.assertEqual(p02_msgs[0]["source_ref"], "message\\message_1.db:20")
            # 试图引用被排除图片定位必须在定稿时被拒绝
            bad_candidate = {
                "items": [{
                    "id": "SYN-BAD-IMG", "title": "测试禁用缺失媒体", "category": "问题", "status": "待处理",
                    "first_seen": "2026-10-12T10:01:00+08:00", "last_seen": "2026-10-12T10:01:00+08:00",
                    "summary": "引用了缺失图片", "next_step": "等待补存", "source_id": "production_02",
                    "group": SOURCE_GROUPS["production_02"], "closure_scope": "尚未闭环", "review_state": "自动候选",
                    "list_summary": "测试引用缺失图片应被门禁阻断", "owner": None, "deadline": None, "closed_at": None,
                    "progress_at": None, "progress_locator": None, "progress_note": None,
                    "owner_basis": {"kind": "unassigned", "reason": "无", "locators": []},
                    "stage_confirmation": None, "work_completion": None, "stage_resolution": None,
                    "evidence": [{"locator": "production_02|message\\message_1.db:21", "time": "2026-10-12T10:01:00+08:00", "sender": "张英", "text": "[图片]"}],
                }],
                "after_sales_cases": [],
                "limitations": [],
            }
            write_json(folder2 / "analysis.json", bad_candidate)
            with patch("app.notification_cards.notify_failure"):
                self.assertEqual(finalize_job(root, job2), 1)
            self.assertIn("缺少可读内容的媒体定位", jobs.status()["message"])

    def test_lossless_compaction_and_gemini_provider(self):
        snap = synthetic_snapshot()
        item1 = dict(snap["items"][0], context_review={"reviewed": True}, priority={"urgent": False})
        item2 = dict(snap["items"][0], id="SYNTHETIC-002", context_review=None, deadline=None)
        prev = {"production": {"items": [item1, item2]}, "after_sales": {"cases": [{"id": "AS-1", "priority": {"urgent": True}}]}}
        compacted, shared, receipt = compact_previous(prev)
        self.assertTrue(receipt["round_trip_equal"])
        self.assertEqual(receipt["shared_evidence"], 1)
        self.assertNotIn("context_review", compacted["production"]["items"][0])
        self.assertNotIn("priority", compacted["after_sales"]["cases"][0])
        self.assertIn("H1", shared)

        # 验证 private/ai_provider.json (gemini) 无 Codex 全自动完成
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            Store(root)
            write_json(root / "private/ai_provider.json", {"provider": "gemini", "api_key": "fake-key-test", "model": "gemini-2.5-flash"})
            jobs = Jobs(root)
            job_id = "c" * 32
            (jobs.path.parent / job_id).mkdir(parents=True)
            write_json(jobs.path, {"id": job_id, "state": "queued", "started_at": snap["period"]["end"]})

            def fake_collect(args, **kwargs):
                scope = args[args.index("--scope") + 1]
                self._empty_manifest(Path(args[args.index("--out") + 1]), scope, snap["period"])
                return SimpleNamespace(returncode=0)

            class FakeResp:
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def read(self):
                    return json.dumps({"candidates": [{"content": {"parts": [{"text": json.dumps({"items": [], "after_sales_cases": [], "limitations": ["Gemini REST 完成"]})}]}}]}).encode("utf-8")

            with patch("app.jobs.subprocess.run", side_effect=fake_collect), patch("app.jobs.urllib.request.urlopen", return_value=FakeResp()) as mock_url:
                code = run_job(root, job_id)
            self.assertEqual(code, 0)
            self.assertEqual(jobs.status()["state"], "completed")
            req_obj = mock_url.call_args.args[0]
            self.assertEqual(req_obj.get_header("X-goog-api-key"), "fake-key-test")


class WritebackConcurrencyAndAuditTests(unittest.TestCase):
    def test_store_closed_at_preserve_reopen_clear_conflict_and_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            store.import_snapshot(synthetic_snapshot())
            with patch("app.store.now", return_value="2026-10-12T10:00:00+08:00"):
                closed = store.update_item("SYNTHETIC-001", {"status": "已解决", "closure_scope": "仅阶段A", "closure_note": "阶段A实际完成"}, "liruiqi")
            self.assertEqual(closed["closed_at"], "2026-10-12T10:00:00+08:00")
            # 已解决状态下仅补充说明（不更改状态和范围）必须保留原有 closed_at
            with patch("app.store.now", return_value="2026-10-12T11:00:00+08:00"):
                noted = store.update_item("SYNTHETIC-001", {"status": "已解决", "closure_scope": "仅阶段A", "closure_note": "补充现场照片说明"}, "liruiqi")
            self.assertEqual(noted["closed_at"], "2026-10-12T10:00:00+08:00")
            # 乐观并发控制拦截过时预期时间
            with self.assertRaises(ConflictError):
                store.update_item("SYNTHETIC-001", {"deadline": "明天", "expected_updated_at": "2026-10-12T10:00:00+08:00"}, "liruiqi")
            # 重新打开时清理旧 closure_scope 与 completion_source
            reopened = store.update_item("SYNTHETIC-001", {"status": "待处理", "expected_updated_at": noted["manual_updated_at"]}, "liruiqi")
            self.assertIsNone(reopened["closed_at"])
            self.assertIsNone(reopened.get("closure_scope"))
            self.assertIsNone(reopened.get("completion_source"))

            # 账号/令牌审计验证
            created = store.create_user("alice_test", "测试甲", "viewer", passwordless=True, actor="liruiqi")
            store.manage_user("alice_test", {"role": "editor"}, actor="liruiqi")
            with store.connect() as conn:
                conn.execute("UPDATE users SET must_change_password=0 WHERE username='liruiqi'")
            tok = store.create_api_token("liruiqi", "测试令牌", 7, dingtalk=True)
            self.assertTrue(store.revoke_api_token("liruiqi", tok["id"]))
            with store.connect() as conn:
                actions = [r[0] for r in conn.execute("SELECT action FROM audit ORDER BY id")]
            self.assertIn("create_user", actions)
            self.assertIn("manage_user", actions)
            self.assertIn("create_api_token", actions)
            self.assertIn("revoke_api_token", actions)

    def test_after_sales_duplicate_merge_rejected_and_manual_updates_in_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            sales = AfterSales(store)
            base_case = {
                "id": "SYN-1", "company": "大洋", "include_in_total": True, "status": "已给建议",
                "observed": "虚构现象", "handling": "初步处理", "next_action": "继续跟进",
                "customer": "甲客户", "product": "恐龙", "category": "电控", "nature": "故障",
                "owner": "张英", "owner_basis": {"kind": "assigned", "reason": "人工指派", "locators": []},
                "evidence": [{"source_id": "dayang", "source_ref": "message\\message_1.db:1"}],
            }
            sales.import_ledger({"version": "V1.0.0", "period": "2026-09", "cases": [base_case]}, "0" * 64)
            dup_batch = {"version": "V1.0.0", "period": "2026-10", "cases": [
                {**base_case, "id": "SYN-NEW-1", "historical_case_id": "2026-09:大洋:SYN-1", "evidence": [{"source_id": "dayang", "source_ref": "message\\message_1.db:2"}]},
                {**base_case, "id": "SYN-NEW-2", "historical_case_id": "2026-09:大洋:SYN-1", "evidence": [{"source_id": "dayang", "source_ref": "message\\message_1.db:3"}]},
            ]}
            with self.assertRaisesRegex(ValueError, "不可重复并入同一历史售后事项"):
                sales.import_ledger(dup_batch, "1" * 64)

            actor = {"username": "liruiqi", "display_name": "李睿琪", "role": "admin"}
            updated = sales.update("2026-09:大洋:SYN-1", {"status": "当次恢复", "progress_note": "客户已换线试机正常"}, actor)
            with self.assertRaises(ConflictError):
                sales.update("2026-09:大洋:SYN-1", {"status": "已给建议", "expected_updated_at": ""}, actor)

            snap = store.snapshot()
            snap["after_sales"] = sales.snapshot()
            rep = build_report(snap, "daily", "2026-10-12")
            html = render_report_html(rep)
            csv_text = render_report_csv(rep)
            self.assertIn("客户已换线试机正常", html)
            self.assertIn("员工跟进记录", html)
            self.assertIn("dayang | message\\message_1.db:1", csv_text)
            self.assertNotIn("{'source_id':", csv_text)

    def test_production_conflict_and_intake_backfill_and_failed_doc_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root)
            prod = Production(store)
            order = prod.add_order({"title": "冲突测试订单", "order_no": "SYN-ORD-1"}, "liruiqi")
            piece = prod.add_piece({"order_id": order["id"], "piece_label": "01", "product_name": "霸王龙"}, "liruiqi")
            prod.update_stage(piece["id"], {"stage": "海绵（造型）", "state": "进行中", "basis": "人工核对", "note": "已起架"}, "liruiqi")
            with self.assertRaises(ConflictError):
                prod.update_stage(piece["id"], {"stage": "海绵（造型）", "state": "进行中", "basis": "人工核对", "note": "旧窗口提交", "expected_updated_at": ""}, "liruiqi")

            # 原单建档安全补齐空白字段且不覆盖既有值
            intake = ProductionOrderIntake(store)
            blank_order = prod.add_order({"title": "空白编号旧单", "order_no": "", "business_contact": "", "received_on": ""}, "liruiqi")
            xlsx_path = root / "test_order.xlsx"
            xlsx_path.write_bytes(workbook())
            res = intake.import_file(xlsx_path, order_id=blank_order["id"])
            self.assertFalse(res["created"])
            saved_order = next(o for o in prod.snapshot()["orders"] if o["id"] == blank_order["id"])
            self.assertTrue(saved_order["business_contact"] or saved_order["order_no"] or saved_order["received_on"])

            # 文档生成在写 xlsx 前失败应清理空白批次文件夹（使用已有xlsx文档的 blank_order）
            docs = ProductionDocuments(store)
            with patch.object(docs, "_labels", side_effect=RuntimeError("synthetic write crash")):
                with self.assertRaises(RuntimeError):
                    docs.generate(blank_order["id"], "labels", "liruiqi")
            gen_dirs = [p for p in docs.base.iterdir() if p.is_dir()]
            self.assertEqual(gen_dirs, [])


class ServerSecurityHardeningTests(unittest.TestCase):
    def test_wildcard_dynamic_lan_ip_allowed_and_untrusted_host_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            store.import_snapshot(synthetic_snapshot())
            # 模拟本机DHCP变化为 192.168.55.88
            with patch("app.server.local_private_ipv4s", return_value=("192.168.55.88",)):
                server = DashboardServer(("0.0.0.0", 0), store, "192.168.10.237")
                thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
                thread.start()
                try:
                    # 来自伪造 Host 的请求必须被阻断 403
                    conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    conn.request("GET", "/health", headers={"Host": "evil.example:" + str(server.server_port)})
                    self.assertEqual(conn.getresponse().status, 403)
                    conn.close()

                    # 来自当前本机网卡动态 IPv4 Host 应被允许
                    conn2 = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    conn2.request("GET", "/health", headers={"Host": f"192.168.55.88:{server.server_port}"})
                    self.assertEqual(conn2.getresponse().status, 200)
                    conn2.close()
                finally:
                    server.shutdown()
                    server.server_close()

    def test_cross_process_cache_invalidation_409_security_headers_and_oauth_rate_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root)
            store.import_snapshot(synthetic_snapshot())
            server = DashboardServer(("127.0.0.1", 0), store, "127.0.0.1")
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                sess = member_session(server, "liruiqi")
                headers = {"Cookie": "dino_session=" + sess["token"], "X-CSRF-Token": sess["csrf"]}

                def req(method, path, body=None, extra_headers=None):
                    conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    hdrs = dict(headers)
                    if extra_headers:
                        hdrs.update(extra_headers)
                    payload = None
                    if body is not None:
                        hdrs.setdefault("Content-Type", "application/json")
                        payload = body if isinstance(body, (bytes, str)) else json.dumps(body)
                    conn.request(method, path, payload, hdrs)
                    resp = conn.getresponse()
                    data = resp.read()
                    resp_headers = dict(resp.getheaders())
                    conn.close()
                    return resp.status, resp_headers, data

                # 1. 跨实例直接修改数据库（不经过当前 Server API），缓存 ETag 必须立即失效
                s1, h1, _ = req("GET", "/api/dashboard")
                self.assertEqual(s1, 200)
                other_store = Store(root)
                other_store.update_item("SYNTHETIC-001", {"deadline": "后天交付"}, "liruiqi")
                s2, h2, body2 = req("GET", "/api/dashboard", extra_headers={"If-None-Match": h1["ETag"]})
                self.assertEqual(s2, 200)
                self.assertIn("后天交付", body2.decode("utf-8"))

                # 2. HTTP 409 冲突响应与错误 Content-Type 拒绝
                s_conflict, _, b_conflict = req("PATCH", "/api/items/SYNTHETIC-001", {"deadline": "改错版本", "expected_updated_at": ""})
                self.assertEqual(s_conflict, HTTPStatus.CONFLICT)
                self.assertEqual(json.loads(b_conflict)["code"], "conflict")

                s_bad_ct, _, _ = req("PATCH", "/api/items/SYNTHETIC-001", '{"deadline":"x"}', extra_headers={"Content-Type": "application/json-evil"})
                self.assertEqual(s_bad_ct, 400)

                # 3. 报表下载带 CSP / Referrer-Policy
                s_rep, h_rep, _ = req("GET", "/api/reports?kind=daily&end=2026-10-12&format=html")
                self.assertEqual(s_rep, 200)
                self.assertEqual(h_rep.get("Referrer-Policy"), "no-referrer")
                self.assertIn("default-src 'none'", h_rep.get("Content-Security-Policy", ""))

                # 4. 匿名 OAuth start 速率限制
                statuses = [req("GET", "/api/auth/dingtalk/workbench/start")[0] for _ in range(26)]
                self.assertEqual(statuses[-1], 429)
            finally:
                server.shutdown()
                server.server_close()

    def test_zip_bomb_streaming_xml_limit(self):
        # 构造伪造的 ZIP（扩展声明超过 XML_LIMIT，确保流式拦截不会一次性解压耗尽内存）
        buf = io.BytesIO()
        big_xml = b"<root>" + b"A" * (XML_LIMIT + 100_000) + b"</root>"
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("xl/sharedStrings.xml", big_xml)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "表格内容过大"):
                generate_quality_upload("bomb.xlsx", buf.getvalue(), ["labels"], Path(tmp))


if __name__ == "__main__":
    unittest.main()
