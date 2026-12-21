from http.client import HTTPConnection, RemoteDisconnected
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import quote

from openpyxl import load_workbook

from app.production_documents import _sha
from app.quality_upload import pdf_slots
from app.server import DashboardServer, Handler
from app.store import Store
from tests.test_production_documents import template
from tests.test_production_order_intake import workbook


class QualityUploadTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="synthetic-quality-upload-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.server = DashboardServer(("127.0.0.1", 0), Store(self.root), "127.0.0.1")
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 2)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.headers = {"Content-Type": "application/octet-stream", "Origin": self.origin,
                        "X-Order-Filename": quote("合成生产单.xlsx"),
                        "X-Quality-Kinds": "labels,fitter,product"}

    def request(self, method, path, body=None, headers=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            connection.request(method, path, body, headers or {})
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def file(self, token, kind, extension="xlsx", origin=None):
        body = json.dumps({"token": token, "kind": kind, "format": extension})
        return self.request("POST", "/api/tools/quality-file", body,
                            {"Origin": origin or self.origin, "Content-Type": "application/json"})

    def test_no_account_upload_generates_three_printable_books_and_no_record(self):
        for kind in ("fitter", "product"):
            template(self.root, kind)
        templates = self.server.production_documents.templates
        before = self.server.production.snapshot()
        with patch("app.quality_upload.REVIEWED_TEMPLATES",
                   {kind: _sha(templates / (kind + ".xlsx")) for kind in ("fitter", "product")}):
            status, body = self.request("POST", "/api/tools/quality-upload", workbook(), self.headers)
        self.assertEqual(status, 200, body[:200])
        output = json.loads(body)
        self.assertEqual([item["kind"] for item in output["files"]], ["labels", "fitter", "product"])
        for kind in ("labels", "fitter", "product"):
            with self.subTest(kind=kind):
                status, xlsx = self.file(output["token"], kind)
                self.assertEqual(status, 200)
                book = load_workbook(BytesIO(xlsx))
                if kind == "labels":
                    self.assertIn("测试蘑菇", book.active["A1"].value)
                    self.assertEqual(book.active.max_row, 2)
                else:
                    self.assertEqual(len(book.sheetnames), 6)
                    self.assertIn("测试蘑菇", book.active["F2"].value)
                book.close()
        self.assertTrue(any("原单未填写跟单员" in value for value in output["warnings"]))
        self.assertEqual(self.file("A" * 43, "labels")[0], 404)
        with patch("app.server.quality_pdf", return_value=(b"%PDF-1.4\nsynthetic", 1)) as convert:
            status, body = self.file(output["token"], "labels", "pdf")
            self.assertEqual(status, 200)
            self.assertTrue(body.startswith(b"%PDF-"))
            self.assertTrue(convert.call_args.args[0].startswith(b"PK"))
            self.assertEqual(self.file(output["token"], "labels", "pdf"), (status, body))
            convert.assert_called_once()
        self.assertEqual(self.server.production.snapshot(), before)
        self.assertFalse(self.server.production_documents.base.exists())
        self.assertEqual(self.request("GET", "/api/after-sales")[0], 401)

    def test_requires_local_same_origin_and_rejects_broken_or_large_workbooks(self):
        path = "/api/tools/quality-upload"
        wrong = {**self.headers, "Origin": "https://example.test"}
        self.assertEqual(self.request("POST", path, workbook(), wrong)[0], 403)
        self.assertEqual(self.request("POST", path, b"not xlsx", self.headers)[0], 400)
        self.assertEqual(self.request("POST", path, workbook(products=[["1","合成","301","个"]]), self.headers)[0], 400)
        self.assertEqual(self.request("POST", path, headers={**self.headers, "Content-Length": "100000001"})[0], 413)
        with patch("app.server.Handler.gateway_origin", return_value="https://example.test"):
            status, body = self.request("GET", "/tools/quality-labels")
            self.assertEqual(status, 200)
            self.assertIn(b'100 MB', body)
            self.assertEqual(self.request("POST", path, workbook(), self.headers)[0], 403)
            remote = {**self.headers, "Origin": "https://example.test", "X-Quality-Kinds": "labels"}
            status, payload = self.request("POST", path, workbook(), remote)
            self.assertEqual(status, 200, payload[:200])
            token = json.loads(payload)["token"]
            self.assertEqual(self.file(token, "labels", origin="https://example.test")[0], 200)
            self.assertEqual(self.request("GET", "/api/after-sales")[0], 401)
        self.assertEqual(self.file(token, "labels")[0], 404)

    def test_chunk_retry_keeps_upload_intact_and_requires_completion(self):
        root = "/api/tools/quality-upload"
        raw = workbook()
        meta = {"Origin": self.origin, "Content-Type": "application/json"}
        with patch("app.quality_upload.UPLOAD_CHUNK", 512), patch("app.server.UPLOAD_CHUNK", 512):
            status, body = self.request("POST", root + "/start",
                                        json.dumps({"filename":"测试.xlsx","kinds":["labels"],"size":len(raw)}), meta)
            self.assertEqual(status, 200)
            token = json.loads(body)["token"]
            finish = json.dumps({"token": token})
            self.assertEqual(self.request("POST", root + "/finish", finish, meta)[0], 400)
            for offset in range(0, len(raw), 512):
                chunk = raw[offset:offset + 512]
                headers = {"Origin": self.origin, "Content-Type": "application/octet-stream",
                           "X-Upload-Token": token, "X-Upload-Offset": str(offset)}
                for _ in range(2 if offset == 0 else 1):
                    status, body = self.request("POST", root + "/chunk", chunk, headers)
                    self.assertEqual(status, 200)
                    self.assertEqual(json.loads(body)["received"], offset + len(chunk))
            status, body = self.request("POST", root + "/finish", finish, meta)
            self.assertEqual(status, 200)
            self.assertEqual(self.file(json.loads(body)["token"], "labels")[0], 200)

    def staged(self, raw, kinds=None):
        sessions = self.server.quality_upload_sessions
        token = sessions.begin(self.origin, "合成测试.xlsx", kinds or ["labels"], len(raw))
        from app.quality_upload import UPLOAD_CHUNK
        for offset in range(0, len(raw), UPLOAD_CHUNK):
            sessions.append(token, self.origin, offset, raw[offset:offset + UPLOAD_CHUNK])
        return token

    def stage_request(self, stage, token, origin=None):
        return self.request("POST", "/api/tools/quality-upload/" + stage,
                            json.dumps({"token": token}),
                            {"Origin": origin or self.origin, "Content-Type": "application/json"})

    def test_status_confirms_received_bytes_and_finished_upload_cannot_change(self):
        raw = workbook()
        token = self.staged(raw)
        status, body = self.stage_request("status", token)
        self.assertEqual(status, 200)
        progress = json.loads(body)
        self.assertEqual((progress["received"], progress["size"]), (len(raw), len(raw)))
        self.assertFalse(progress["complete"])
        self.assertEqual(self.stage_request("status", "A" * 43)[0], 404)
        with patch("app.server.Handler.gateway_origin", return_value="https://example.test"):
            self.assertEqual(self.stage_request("status", token, "https://example.test")[0], 404)
        status, body = self.stage_request("finish", token)
        self.assertEqual(status, 200, body)
        self.assertEqual(self.stage_request("finish", token), (status, body))
        self.assertTrue(json.loads(self.stage_request("status", token)[1])["complete"])
        with self.assertRaisesRegex(ValueError, "上传已结束"):
            self.server.quality_upload_sessions.append(token, self.origin, 0, raw)

    def test_finish_reply_disconnect_keeps_same_result_for_retry(self):
        token = self.staged(workbook())
        original_json = Handler.json
        dropped = []

        def json_response(handler, data, status=200, headers=None):
            if handler.path.endswith("/finish") and not dropped:
                dropped.append(data)
                raise ConnectionAbortedError("synthetic client disconnect")
            return original_json(handler, data, status, headers)

        with patch.object(Handler, "json", json_response), patch("app.server.generate_quality_upload",
                  return_value=({"labels": ("合成标签.xlsx", b"synthetic workbook")}, [])) as generate:
            with self.assertRaises(RemoteDisconnected):
                self.stage_request("finish", token)
            status, body = self.stage_request("finish", token)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), dropped[0])
            generate.assert_called_once()

    def test_concurrent_finish_has_one_generation_and_busy_request_can_retry(self):
        token = self.staged(workbook())
        entered, release = Event(), Event()
        answers = []

        def generate(*_args, **_kwargs):
            entered.set()
            if not release.wait(4):
                raise RuntimeError("synthetic generation timed out")
            return {"labels": ("合成标签.xlsx", b"synthetic workbook")}, []

        with patch("app.server.generate_quality_upload", side_effect=generate) as generated:
            first = Thread(target=lambda: answers.append(self.stage_request("finish", token)))
            first.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.stage_request("finish", token)[0], 429)
                progress = json.loads(self.stage_request("status", token)[1])
                self.assertTrue(progress["processing"])
            finally:
                release.set()
                first.join(5)
            self.assertFalse(first.is_alive())
            self.assertEqual(answers[0][0], 200)
            self.assertEqual(self.stage_request("finish", token), answers[0])
            generated.assert_called_once()

    def test_failed_generation_keeps_uploaded_source_for_retry(self):
        token = self.staged(workbook())
        with patch("app.server.generate_quality_upload", side_effect=ValueError("合成生成失败")):
            self.assertEqual(self.stage_request("finish", token)[0], 400)
        progress = json.loads(self.stage_request("status", token)[1])
        self.assertFalse(progress["processing"])
        self.assertEqual(progress["received"], progress["size"])
        self.assertEqual(self.stage_request("finish", token)[0], 200)

    def test_pdf_busy_does_not_invalidate_generated_workbook(self):
        token = self.server.quality_upload_results.put(self.origin, {"labels": ("合成标签.xlsx", b"PK synthetic")})
        self.assertTrue(pdf_slots.acquire(blocking=False))
        try:
            self.assertEqual(self.file(token, "labels", "pdf")[0], 429)
        finally:
            pdf_slots.release()
        self.assertEqual(self.file(token, "labels")[0], 200)
        with patch("app.server.quality_pdf", return_value=(b"%PDF-1.4\nsynthetic", 1)):
            self.assertEqual(self.file(token, "labels", "pdf")[0], 200)

    def test_completed_uploads_release_pending_capacity_and_keep_latest_result(self):
        sessions = self.server.quality_upload_sessions
        first = sessions.begin(self.origin, "合成.xlsx", ["labels"], 1)
        sessions.append(first, self.origin, 0, b"x")
        sessions.finish(first, self.origin)
        for index in range(25):
            token = sessions.begin(self.origin, "合成.xlsx", ["labels"], 1)
            sessions.append(token, self.origin, 0, b"x")
            sessions.finish(token, self.origin)
            sessions.complete(token, self.origin, {"token": str(index)})
        sessions.complete(first, self.origin, {"token": "first"})
        self.assertEqual(sessions.completed(first, self.origin), {"token": "first"})
        self.assertIsNone(sessions.entries[first]["received"])
        self.assertEqual(len(sessions.entries), 24)
