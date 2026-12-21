"""已关闭的群附件可共享，重跑不会用导出器覆写既有历史附件。"""
import importlib.util
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
from app.attachment_references import resolve_attachment


script = Path(__file__).resolve().parents[1] / "scripts/collect_scoped_wechat_V0.1.3.py"
spec = importlib.util.spec_from_file_location("attachment_collector", script)
collector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collector)


class CollectorAttachmentTests(unittest.TestCase):
    def test_jobs_and_daily_export_share_attachment_without_touching_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            original = root / "微信缓存.pdf"
            original.write_bytes(b"original file")
            aliases = []
            folders = [root / "private/jobs/test/production/production_01",
                       root / "acquisition/V0.2.0/daily/test/production_01"]
            with patch.object(collector, "WORKSPACE", root):
                for group in folders:
                    group.parent.mkdir(parents=True)
                    with collector.group_export_directory(group, "群", True):
                        attachment = group / "群/media/files/001_文件.pdf"
                        attachment.parent.mkdir(parents=True)
                        shutil.copyfile(original, attachment)
                    aliases.append(resolve_attachment(root, attachment))
                    self.assertFalse(attachment.exists())
                self.assertTrue(aliases[0].samefile(aliases[1]))
                self.assertFalse(original.samefile(aliases[0]))
                original.write_bytes(b"changed after export")
                self.assertEqual(aliases[0].read_bytes(), b"original file")
                with self.assertRaises(FileExistsError):
                    with collector.group_export_directory(folders[0], "群", True):
                        self.fail("导出器不得写入既有群目录")

    def test_partial_group_preserves_and_interns_completed_attachment(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            group = root / "private/jobs/sample/after_sales/dayang"
            group.parent.mkdir(parents=True)
            with patch.object(collector, "WORKSPACE", root), self.assertRaises(ValueError):
                with collector.group_export_directory(group, "群", True):
                    voice = group / "群/media/voices/sample.wav"
                    voice.parent.mkdir(parents=True)
                    voice.write_bytes(b"sample voice")
                    raise ValueError("模拟中断")
            self.assertEqual(resolve_attachment(root, voice).read_bytes(), b"sample voice")
            self.assertFalse(voice.exists())
