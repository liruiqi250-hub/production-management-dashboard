import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import unquote

from app.attachment_references import (
    consolidate_attachment, promote_document, reference_kind, register_reference, resolve_attachment,
    retire_attachment, rewrite_export_links,
)
from app.attachment_store import archive_key, copy_archive_file, sha256_file


class ReferenceTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "project"
        self.chat = self.root / "private/jobs/1/群"
        self.media = self.chat/"media/files"
        self.media.mkdir(parents=True)
        self.account = self.root.parent/"微信"
        self.formal = self.root.parent/"定稿"
        self.formal.mkdir()
        (self.account/"msg/video").mkdir(parents=True)
        cfg = {"formal_roots":[str(self.formal)],"wechat_roots":[str(self.account)]}
        (self.root/"private/attachment_reference_roots.json").write_text(json.dumps(cfg),"utf-8")

    def test_wechat_remains_independent_and_disappears_without_fallback(self):
        orig = self.account / "msg/video/文件(1).mp4"
        orig.write_bytes(b"movie")
        old = self.media/"movie.mp4"
        old.write_bytes(orig.read_bytes())
        before = orig.stat()
        register_reference(self.root,old,orig,"wechat_video",sha256_file(orig))
        retire_attachment(self.root,old)
        self.assertFalse(old.exists())
        self.assertEqual(resolve_attachment(self.root,old),orig)
        self.assertEqual(orig.stat().st_nlink,before.st_nlink)
        self.assertEqual(orig.stat().st_mode,before.st_mode)
        orig.write_bytes(b"new movie")
        with self.assertRaises(FileNotFoundError):
            resolve_attachment(self.root,old)
        orig.unlink()
        with self.assertRaises(FileNotFoundError):
            resolve_attachment(self.root,old)

    def test_document_lookup_and_human_links(self):
        old = self.media/"1234567890123_14_定稿(1).pdf"
        old.write_bytes(b"PDF")
        official = self.formal/"正式(1).pdf"
        official.write_bytes(old.read_bytes())
        rel = old.relative_to(self.chat).as_posix()
        md = self.chat/"chat_full_for_llm.md"
        md.write_text(f"[打开]({rel})",encoding="utf-8")
        txt = self.chat/"chat_full_for_llm.txt"
        txt.write_text(f"文件：{rel}",encoding="utf-8")
        self.assertEqual(consolidate_attachment(self.root,old),official)
        self.assertEqual(rewrite_export_links(self.root,self.chat),2)
        self.assertIn("file:",md.read_text("utf-8"))
        self.assertIn("正式(1).pdf",unquote(md.read_text("utf-8")))
        self.assertIn(str(official),txt.read_text("utf-8"))
        self.assertFalse(old.exists())

    def test_internal_only_one_searchable_file_and_idempotent_reference(self):
        targets=[]
        for a in ("1234567890000_1_", "1234567890001_1_"):
            name=self.media/(a+"剑龙.pdf")
            name.write_bytes(b"one")
            targets.append(consolidate_attachment(self.root,name))
            self.assertEqual(reference_kind(self.root,name),"archive")
            self.assertEqual(resolve_attachment(self.root,name),targets[-1])
            self.assertFalse(name.exists())
        self.assertEqual(targets[0],targets[1])
        self.assertEqual(list(self.root.rglob("*剑龙.pdf")),targets[:1])

    def test_promote_already_rewritten_history_to_formal_order(self):
        old = self.media/"生产单.xlsx"
        old.write_bytes(b"workbook")
        digest = sha256_file(old)
        md = self.chat/"chat_full_for_llm.md"
        md.write_text("[原件](media/files/生产单.xlsx)","utf-8")
        named = consolidate_attachment(self.root,old)
        rewrite_export_links(self.root,self.chat)
        order = self.root/"private/production_order_sources"/(digest+".xlsx")
        order.parent.mkdir()
        os.link(named,order)
        promote_document(self.root,order,order,"order",digest)
        self.assertEqual(resolve_attachment(self.root,old),order)
        self.assertIn("production_order_sources",md.read_text("utf-8"))
        self.assertFalse(named.exists())
        official = self.formal/"审核单.xlsx"
        official.write_bytes(b"workbook")
        register_reference(self.root,order,official,"formal",digest)
        retire_attachment(self.root,order)
        self.assertFalse(order.exists())
        self.assertEqual(resolve_attachment(self.root,old),official)
        self.assertIn("审核单.xlsx",unquote(md.read_text("utf-8")))

    @unittest.skipUnless(os.name == "nt", "Windows 命名数据流")
    def test_wps_stream_over_win32_path_limit(self):
        long_folder = self.media / ("x" * 38)
        long_folder.mkdir()
        target = long_folder / ("y" * (251 - len(str(long_folder)) - 5) + ".pdf")
        target.write_bytes(b"document")
        Path("\\\\?\\" + str(target) + ":WPSSyncID").write_bytes(b"wps marker")
        short = self.media / "short.pdf"
        short.touch()
        copy_archive_file(target,short)
        self.assertEqual(archive_key(target,sha256_file(target)), archive_key(short,sha256_file(short)))
        self.assertEqual(Path(str(short)+":WPSSyncID").read_bytes(), b"wps marker")
