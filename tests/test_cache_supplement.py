"""补存文件按已验证摘要安装。所有样本均位于临时目录。"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.cache_supplement import supplement_attachment
from app.attachment_references import resolve_attachment


class CacheSupplementTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.project = base / "看板"
        self.job = self.project / "private/jobs" / ("1" * 32)
        self.job.mkdir(parents=True)
        self.source = base / "微信样本.xlsx"
        self.content = b"verified workbook"
        self.source.write_bytes(self.content)
        self.sha = hashlib.sha256(self.content).hexdigest()
        self.target = self.job / "production/production_01/群/media/files/原单.xlsx"

    def supplement(self, target):
        return supplement_attachment(self.project, self.source, target, self.sha)

    def test_complete_paths_survive_concurrent_retries_and_source_changes(self):
        supplement = self.job / "cache_supplement/targeted_media/原单.xlsx"
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(self.content)
        with ThreadPoolExecutor(max_workers=3) as pool:
            paths = list(pool.map(self.supplement, [self.target, supplement, supplement]))
        actual = resolve_attachment(self.project, self.target)
        self.assertTrue(all(actual.samefile(path) for path in paths))
        self.assertFalse(self.source.samefile(actual))
        self.assertEqual(self.supplement(self.target.relative_to(self.project)), actual)
        self.source.write_bytes(b"source edited")
        self.assertEqual(resolve_attachment(self.project, supplement).read_bytes(), self.content)
        self.assertFalse(list(self.project.rglob(".supplement-*")))

    def test_conflict_or_bad_digest_keeps_files_and_declines_install(self):
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(b"previous attachment")
        with self.assertRaises(ValueError):
            self.supplement(self.target)
        self.assertEqual(self.target.read_bytes(), b"previous attachment")
        empty_target = self.target.with_name("另外.xlsx")
        for bad in ["not a digest", "0" * 64]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                supplement_attachment(self.project, self.source, empty_target, bad)
        self.assertFalse(empty_target.exists())
        self.assertFalse(list(self.project.rglob(".supplement-*")))

    def test_only_collection_destinations_in_existing_jobs(self):
        for wrong in (self.source, self.job / "status.json", self.job / "cache_supplement/../current.json",
                      self.project / "web/media/files/订单.xlsx",
                      self.project / "private/jobs" / ("2" * 32) / "cache_supplement/订单.xlsx",
                      self.target.with_name("单据:流")):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                self.supplement(wrong)

    @unittest.skipUnless(os.name == "nt", "Windows NTFS 具名流")
    def test_same_workbook_with_different_wps_id_keeps_target_untouched(self):
        def wps(path):
            return Path(str(path) + ":WPS.CloudID")

        wps(self.source).write_bytes(b"source-id")
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(self.content)
        wps(self.target).write_bytes(b"different-id")
        previous = self.target.stat()
        with self.assertRaisesRegex(ValueError, "WPS"):
            self.supplement(self.target)
        self.assertEqual(self.target.stat().st_ino, previous.st_ino)
        self.assertEqual(self.target.stat().st_mode, previous.st_mode)
        self.assertEqual(wps(self.target).read_bytes(), b"different-id")
        self.assertFalse((self.project / "private/attachment_store").exists())

        archived = self.target.with_name("新位置.xlsx")
        # 模拟只复制主流的运行环境，补存仍要完整复制 WPS 同步身份。
        with patch("app.attachment_store.shutil.copy2", side_effect=lambda a, b: b.write_bytes(a.read_bytes())):
            saved = self.supplement(archived)
        self.assertEqual(wps(saved).read_bytes(), b"source-id")
        self.assertFalse(saved.samefile(self.source))
        self.assertFalse(saved.samefile(self.target))
        self.assertEqual(self.supplement(archived), saved)
