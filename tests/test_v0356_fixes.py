"""V0.3.56 全面体检 10 项实质问题修复回归测试（全部使用合成隔离数据）。"""
from __future__ import annotations

from datetime import datetime
from http import HTTPStatus
from http.client import HTTPConnection
import io
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
import zipfile

from app import __version__, jobs as jobs_mod
from app.after_sales import AfterSales
from app.cache_gate import audit_manifest_media
from app.jobs import Jobs, check_local_health, check_manifest, finalize_job, run_job, write_json
from app.normalize import SOURCE_GROUPS
from app.production import Production
from app.production_documents import ProductionDocuments
from app.production_order_intake import ProductionOrderIntake, parse_order
from app.quality_upload import XML_LIMIT
from app.server import DashboardServer
from app.store import Store, TZ
from tests.dingtalk_fixture import member_session
from tests.test_production_documents import SyntheticStore, fake_pdf
from tests.test_production_order_intake import workbook
from tests.test_store_server import synthetic_snapshot


def _sha256_bytes(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


class CacheGateEffectiveIsolationTests(unittest.TestCase):
    def test_multigroup_same_filenames_and_same_group_new_xlsx_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            Store(root)
            order_a = workbook("ORD-A-01", products=[["1", "霸王龙", "2", "只", "高3米", "点头", "底座", "硅胶"]])
            order_b = workbook("ORD-B-02", products=[["1", "三角龙", "1", "台", "长4米", "摆尾", "钢架", "玻璃钢"]])
            order_new = workbook("ORD-NEW-03", products=[["1", "迅猛龙", "3", "只", "长2米", "张嘴", "海绵", "硅胶"]])

            # 历史任务（供 production_01 与 production_06 复用丢失的原件）
            old_job = root / "private" / "jobs" / ("1" * 32)
            old_prod = old_job / "production"
            (old_prod / "media" / "files").mkdir(parents=True)
            p_old_a = old_prod / "media" / "files" / "生产单.xlsx"
            p_old_b = old_prod / "media" / "files" / "同名单_b.xlsx"
            p_old_a.write_bytes(order_a)
            p_old_b.write_bytes(order_b)

            old_msg_01 = old_prod / "p01.json"
            write_json(old_msg_01, {
                "chat_name": SOURCE_GROUPS["production_01"],
                "messages": [{
                    "source_db": "db_hist_1.db", "local_id": 10, "server_id": "S-OLD-1",
                    "time": "2026-10-10T09:00:00+08:00", "sender": "张英", "type": "文件",
                    "content": "[文件] 生产单.xlsx",
                    "media": {"kind": "file", "name": "生产单.xlsx", "available": True, "path": "media/files/生产单.xlsx"},
                }],
            })
            old_msg_06 = old_prod / "p06.json"
            write_json(old_msg_06, {
                "chat_name": SOURCE_GROUPS["production_06"],
                "messages": [{
                    "source_db": "db_hist_6.db", "local_id": 20, "server_id": "S-OLD-6",
                    "time": "2026-10-10T09:05:00+08:00", "sender": "张英", "type": "文件",
                    "content": "[文件] 生产单.xlsx",
                    "media": {"kind": "file", "name": "生产单.xlsx", "available": True, "path": "media/files/同名单_b.xlsx"},
                }],
            })
            old_rows = []
            for sid, gname in SOURCE_GROUPS.items():
                if sid == "production_01":
                    old_rows.append({"source_id": sid, "group": gname, "status": "exported", "message_count": 1,
                                     "exact_match_count": 1, "binding_verified": True,
                                     "source_json": str(old_msg_01), "source_sha256": _sha256_bytes(old_msg_01.read_bytes())})
                elif sid == "production_06":
                    old_rows.append({"source_id": sid, "group": gname, "status": "exported", "message_count": 1,
                                     "exact_match_count": 1, "binding_verified": True,
                                     "source_json": str(old_msg_06), "source_sha256": _sha256_bytes(old_msg_06.read_bytes())})
                else:
                    old_rows.append({"source_id": sid, "group": gname, "status": "verified_empty_range",
                                     "message_count": 0, "exact_match_count": 1, "binding_verified": True})
            write_json(old_prod / "collection_manifest_V0.1.3.json", {
                "status": "exported", "sensitive_cache_cleanup": True,
                "start_inclusive": "2026-10-10T00:00:00+08:00", "end_exclusive": "2026-10-11T00:00:00+08:00",
                "export_results": old_rows,
            })

            # 本轮任务：两群故意使用相同 source_json 文件名 messages.json；production_01 (生产资料群) 同时有历史缺口表+当日可用新表
            cur_job = root / "private" / "jobs" / ("2" * 32)
            cur_prod = cur_job / "production"
            (cur_prod / "group_1" / "media" / "files").mkdir(parents=True)
            (cur_prod / "group_1" / "media" / "files" / "当日新增订单.xlsx").write_bytes(order_new)
            (cur_prod / "group_6").mkdir(parents=True)

            cur_msg_01 = cur_prod / "group_1" / "messages.json"
            write_json(cur_msg_01, {
                "chat_name": SOURCE_GROUPS["production_01"],
                "messages": [
                    {
                        "source_db": "db_hist_1.db", "local_id": 10, "server_id": "S-OLD-1",
                        "time": "2026-10-10T09:00:00+08:00", "sender": "张英", "type": "文件",
                        "content": "[文件] 生产单.xlsx",
                        "media": {"kind": "file", "name": "生产单.xlsx", "available": False, "reason": "待复用"},
                    },
                    {
                        "source_db": "db_today_1.db", "local_id": 11, "server_id": "S-NEW-1",
                        "time": "2026-10-12T11:00:00+08:00", "sender": "张英", "type": "文件",
                        "content": "[文件] 当日新增订单.xlsx",
                        "media": {"kind": "file", "name": "当日新增订单.xlsx", "available": True, "path": "media/files/当日新增订单.xlsx"},
                    },
                ],
            })
            cur_msg_06 = cur_prod / "group_6" / "messages.json"
            write_json(cur_msg_06, {
                "chat_name": SOURCE_GROUPS["production_06"],
                "messages": [{
                    "source_db": "db_hist_6.db", "local_id": 20, "server_id": "S-OLD-6",
                    "time": "2026-10-10T09:05:00+08:00", "sender": "张英", "type": "文件",
                    "content": "[文件] 生产单.xlsx",
                    "media": {"kind": "file", "name": "生产单.xlsx", "available": False, "reason": "待复用"},
                }],
            })
            cur_rows = []
            for sid, gname in SOURCE_GROUPS.items():
                if sid == "production_01":
                    cur_rows.append({"source_id": sid, "group": gname, "status": "exported", "message_count": 2,
                                     "exact_match_count": 1, "binding_verified": True,
                                     "source_json": str(cur_msg_01), "source_sha256": _sha256_bytes(cur_msg_01.read_bytes())})
                elif sid == "production_06":
                    cur_rows.append({"source_id": sid, "group": gname, "status": "exported", "message_count": 1,
                                     "exact_match_count": 1, "binding_verified": True,
                                     "source_json": str(cur_msg_06), "source_sha256": _sha256_bytes(cur_msg_06.read_bytes())})
                else:
                    cur_rows.append({"source_id": sid, "group": gname, "status": "verified_empty_range",
                                     "message_count": 0, "exact_match_count": 1, "binding_verified": True})
            m_path = cur_prod / "collection_manifest_V0.1.3.json"
            prod_manifest = {
                "status": "exported", "sensitive_cache_cleanup": True,
                "start_inclusive": "2026-10-12T00:00:00+08:00", "end_exclusive": "2026-10-13T00:00:00+08:00",
                "export_results": cur_rows,
            }
            write_json(m_path, prod_manifest)
            loaded = check_manifest(m_path, set(SOURCE_GROUPS))

            receipt = audit_manifest_media(root, {"production": (m_path, loaded)}, cur_job, check_manifest)
            self.assertEqual(receipt["reused_count"], 2)

            p01_eff = cur_prod / "effective" / "production_01" / "messages.json"
            p06_eff = cur_prod / "effective" / "production_06" / "messages.json"
            self.assertTrue(p01_eff.is_file())
            self.assertTrue(p06_eff.is_file())
            self.assertEqual(json.loads(p01_eff.read_text("utf-8"))["chat_name"], SOURCE_GROUPS["production_01"])
            self.assertEqual(json.loads(p06_eff.read_text("utf-8"))["chat_name"], SOURCE_GROUPS["production_06"])
            self.assertTrue((cur_prod / "effective" / "production_01" / "media" / "files" / "当日新增订单.xlsx").is_file())

            intake_summary = ProductionOrderIntake(Store(root)).ingest_manifest(loaded)
            self.assertEqual(intake_summary["errors"], [])
            self.assertEqual(intake_summary["created"], 2)


class AfterSalesStatusSyncTests(unittest.TestCase):
    def test_daibingan_syncs_include_in_total_and_pending_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            sales = AfterSales(store)
            sales.import_ledger({
                "version": "V1.0.0",
                "period": "2026-10",
                "cases": [{
                    "id": "SYN-AS-1", "company": "大洋", "include_in_total": True, "status": "待检查",
                    "owner": "张英", "owner_basis": {"kind": "assigned", "reason": "人工指派", "locators": []},
                    "observed": "遥控器失灵", "next_action": "换电池测试",
                    "evidence": [{"source_id": "dayang", "source_ref": "msg.db:1"}],
                }],
            }, "0" * 64)
            case_id = "2026-10:大洋:SYN-AS-1"
            self.assertEqual(store.pending_summary("张英")["after_sales_open"], 1)
            self.assertEqual(store.pending_summary("张英")["mine_open"], 1)

            actor = {"username": "liruiqi", "display_name": "李睿琪", "role": "admin"}
            merged = sales.update(case_id, {"status": "待并案"}, actor)
            self.assertFalse(merged["include_in_total"])
            self.assertEqual(store.pending_summary("张英")["after_sales_open"], 0)
            self.assertEqual(store.pending_summary("张英")["mine_open"], 0)
            self.assertEqual(sales.snapshot()["counted"], 0)

            reopened = sales.update(case_id, {"status": "待检查"}, actor)
            self.assertTrue(reopened["include_in_total"])
            self.assertEqual(store.pending_summary("张英")["after_sales_open"], 1)
            self.assertEqual(store.pending_summary("张英")["mine_open"], 1)
            self.assertEqual(sales.snapshot()["counted"], 1)


class RateLimitJobsCliAndXmlSafetyTests(unittest.TestCase):
    def test_gateway_cf_connecting_ip_isolates_rate_limit_buckets(self):
        gateway_text = (Path(__file__).resolve().parents[1] / "automation" / "company-gateway" / "gateway.mjs").read_text("utf-8")
        self.assertIn("'cf-connecting-ip'", gateway_text)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root)
            secret = "G" * 48
            write_json(store.private / "remote_access" / (store.path.stem + ".json"), {
                "enabled": True,
                "public_origin": "https://kanban.example.test",
                "gateway_secret": secret,
            })
            server = DashboardServer(("127.0.0.1", 0), store, "127.0.0.1")
            t = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            t.start()
            try:
                def hit(ip: str) -> int:
                    conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    conn.request("GET", "/api/auth/dingtalk/workbench/start", headers={
                        "X-Dino-Gateway-Key": secret,
                        "X-Dino-Public-Origin": "https://kanban.example.test",
                        "CF-Connecting-IP": ip,
                    })
                    status = conn.getresponse().status
                    conn.close()
                    return status

                statuses_ip1 = [hit("198.51.100.1") for _ in range(26)]
                self.assertEqual(statuses_ip1[-1], 429)
                self.assertNotEqual(hit("198.51.100.2"), 429)
            finally:
                server.shutdown()
                server.server_close()

    def test_jobs_cli_finalize_latest_and_health_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root)
            job_id = "e" * 32
            job_dir = root / "private" / "jobs" / job_id
            job_dir.mkdir(parents=True)
            write_json(root / "private" / "jobs" / "current.json", {"id": job_id, "state": "awaiting_analysis"})

            with patch.object(jobs_mod, "__file__", str(root / "app" / "jobs.py")), \
                 patch("sys.argv", ["app.jobs", "--finalize"]):
                with self.assertRaisesRegex(ValueError, "无待定稿"):
                    jobs_mod.main()

            write_json(job_dir / "analysis.json", {"items": [], "after_sales_cases": [], "limitations": []})
            with patch.object(jobs_mod, "__file__", str(root / "app" / "jobs.py")), \
                 patch("app.jobs.finalize_job", return_value=0) as mock_fin, \
                 patch("sys.argv", ["app.jobs", "--finalize"]):
                code = jobs_mod.main()
            self.assertEqual(code, 0)
            mock_fin.assert_called_once_with(root.resolve(), job_id)

            server = DashboardServer(("127.0.0.1", 0), store, "127.0.0.1")
            t = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            t.start()
            try:
                health = check_local_health(root, port=server.server_port)
                self.assertEqual(health["app_version"], __version__)
                self.assertEqual(health["service_health"]["status"], "ready")
            finally:
                server.shutdown()
                server.server_close()

    def test_production_intake_rejects_doctype_entity_and_xml_bomb(self):
        xxe = io.BytesIO()
        with zipfile.ZipFile(xxe, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("xl/workbook.xml", b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "bar">]><workbook/>')
        with self.assertRaisesRegex(ValueError, "自定义 XML 声明|DOCTYPE|实体"):
            parse_order("xxe.xlsx", xxe.getvalue())

        bomb = io.BytesIO()
        with zipfile.ZipFile(bomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("xl/sharedStrings.xml", b"<sst>" + b"A" * (XML_LIMIT + 65536) + b"</sst>")
        with self.assertRaisesRegex(ValueError, "表格内容过大"):
            parse_order("bomb.xlsx", bomb.getvalue())


class CacheDocumentsConcurrencyAndBriefsTests(unittest.TestCase):
    def test_snapshot_version_key_invalidates_across_minute_rollover(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            server = DashboardServer(("127.0.0.1", 0), store, "127.0.0.1")
            try:
                with patch("app.server.datetime") as mock_dt:
                    mock_dt.now.return_value = datetime(2026, 12, 15, 23, 59, 50, tzinfo=TZ)
                    k1 = server.snapshot_version_key()
                    mock_dt.now.return_value = datetime(2026, 12, 16, 0, 0, 1, tzinfo=TZ)
                    k2 = server.snapshot_version_key()
                self.assertNotEqual(k1, k2)
            finally:
                server.server_close()

    def test_production_documents_preserves_pdf_if_post_pdf_step_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SyntheticStore(tmp)
            docs = ProductionDocuments(store)
            record = {
                "id": "doc-1", "order_id": "ORDER-1", "filename": "合成单.xlsx", "sha256": "hash-1",
                "fields": {"buyer": "买方", "order_no": "SYN-1", "business_contact": "业务",
                           "followup": "", "voltage": "220V", "plug": "", "startup": ""},
                "products": [{"sequence": "1", "name": "霸王龙", "quantity": 1, "unit": "只",
                              "specification": "高2米", "piece_specifications": ["高2米"],
                              "motions": "", "source_ref": "Sheet1!A1"}],
                "checks": [],
            }
            orig_render = docs.render_pdf

            def fail_right_after_render(output_id):
                orig_render(output_id)
                raise RuntimeError("模拟PDF渲染后意外中断")

            with patch.object(docs, "_intake", return_value={"documents": [record], "latest": record}), \
                 patch("app.production_documents._convert_pdf", side_effect=fake_pdf), \
                 patch.object(docs, "render_pdf", side_effect=fail_right_after_render):
                with self.assertRaisesRegex(RuntimeError, "模拟PDF渲染后意外中断"):
                    docs.generate("ORDER-1", "labels", "admin")

            with store.connect() as conn:
                saved = json.loads(conn.execute("SELECT data_json FROM documents_generated").fetchone()[0])
            self.assertEqual(saved["status"], "failed")
            self.assertIn("xlsx", saved["files"])
            self.assertIn("pdf", saved["files"])

    def test_production_order_and_piece_optimistic_concurrency_http_409(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            prod = Production(store)
            order = prod.add_order({"title": "订单并发", "order_no": "ORD-CONC-1"}, "liruiqi")
            piece = prod.add_piece({"order_id": order["id"], "piece_label": "01", "product_name": "三角龙"}, "liruiqi")

            server = DashboardServer(("127.0.0.1", 0), store, "127.0.0.1")
            t = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            t.start()
            try:
                sess = member_session(server, "liruiqi")
                headers = {
                    "Cookie": "dino_session=" + sess["token"],
                    "X-CSRF-Token": sess["csrf"],
                    "Content-Type": "application/json",
                }

                def patch_req(path: str, payload: dict) -> tuple[int, dict]:
                    conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    conn.request("PATCH", path, json.dumps(payload), headers)
                    resp = conn.getresponse()
                    data = json.loads(resp.read())
                    conn.close()
                    return resp.status, data

                s1, _ = patch_req(f"/api/production/orders/{order['id']}", {
                    "title": "订单并发-首次", "expected_updated_at": order.get("updated_at") or "",
                })
                self.assertEqual(s1, HTTPStatus.OK)
                s_stale, err = patch_req(f"/api/production/orders/{order['id']}", {
                    "title": "订单并发-旧覆盖", "expected_updated_at": order.get("updated_at") or "",
                })
                self.assertEqual(s_stale, HTTPStatus.CONFLICT)
                self.assertEqual(err["code"], "conflict")

                p1, _ = patch_req(f"/api/production/pieces/{piece['id']}", {
                    "piece_label": "01", "product_name": "三角龙-已改", "expected_updated_at": piece.get("updated_at") or "",
                })
                self.assertEqual(p1, HTTPStatus.OK)
                p_stale, err_p = patch_req(f"/api/production/pieces/{piece['id']}", {
                    "piece_label": "01", "product_name": "三角龙-旧覆盖", "expected_updated_at": piece.get("updated_at") or "",
                })
                self.assertEqual(p_stale, HTTPStatus.CONFLICT)
                self.assertEqual(err_p["code"], "conflict")
            finally:
                server.shutdown()
                server.server_close()

    def test_finalize_skips_whitespace_list_summary_without_partial(self):
        snap = synthetic_snapshot()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            Store(root)
            jobs = Jobs(root)
            job_id = "f" * 32
            folder = jobs.path.parent / job_id
            folder.mkdir(parents=True)
            write_json(jobs.path, {"id": job_id, "state": "queued", "started_at": "2026-10-12T15:45:00+08:00"})

            def fake_collect(args, **kwargs):
                scope = args[args.index("--scope") + 1]
                out = Path(args[args.index("--out") + 1])
                rows = []
                ids = SOURCE_GROUPS if scope == "production" else {"dayang": "大洋", "yunyi": "云艺", "jinnai": "金耐"}
                for sid, gname in ids.items():
                    if scope == "production" and sid == "production_01":
                        src = out / f"{sid}.json"
                        write_json(src, {"chat_name": gname, "messages": [{
                            "source_db": "message\\message_1.db", "local_id": 1, "server_id": "S1",
                            "time": "2026-10-12T10:00:00+08:00", "sender": "张英", "type": "文本", "content": "问题待跟进",
                        }]})
                        rows.append({"source_id": sid, "group": gname, "status": "exported", "message_count": 1,
                                     "exact_match_count": 1, "binding_verified": True,
                                     "source_json": str(src), "source_sha256": _sha256_bytes(src.read_bytes())})
                    else:
                        rows.append({"source_id": sid, "group": gname, "status": "verified_empty_range",
                                     "message_count": 0, "exact_match_count": 1, "binding_verified": True})
                write_json(out / "collection_manifest_V0.1.3.json", {
                    "status": "exported", "sensitive_cache_cleanup": True,
                    "start_inclusive": snap["period"]["start"], "end_exclusive": snap["period"]["end"],
                    "export_results": rows,
                })
                return SimpleNamespace(returncode=0)

            with patch("app.jobs.subprocess.run", side_effect=fake_collect):
                self.assertEqual(run_job(root, job_id, prepare_only=True), 0)

            write_json(folder / "analysis.json", {
                "items": [{
                    "id": "SYN-BLANK-SUM", "title": "空白清单摘要容错", "category": "问题", "status": "待处理",
                    "first_seen": "2026-10-12T10:00:00+08:00", "last_seen": "2026-10-12T10:00:00+08:00",
                    "summary": "正文描述", "next_step": "跟进", "source_id": "production_01",
                    "group": SOURCE_GROUPS["production_01"], "closure_scope": "尚未闭环", "review_state": "自动候选",
                    "list_summary": "   ", "owner": None, "deadline": None, "closed_at": None,
                    "progress_at": None, "progress_locator": None, "progress_note": None,
                    "owner_basis": {"kind": "unassigned", "reason": "无", "locators": []},
                    "stage_confirmation": None, "work_completion": None, "stage_resolution": None,
                    "evidence": [{"locator": "production_01|message\\message_1.db:1", "time": "2026-10-12T10:00:00+08:00", "sender": "张英", "text": "问题待跟进"}],
                }],
                "after_sales_cases": [],
                "limitations": [],
            })
            self.assertEqual(finalize_job(root, job_id), 0, jobs.status())
            self.assertEqual(jobs.status()["state"], "completed")


if __name__ == "__main__":
    unittest.main()
