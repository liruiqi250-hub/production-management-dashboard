from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import stat
import tempfile
import unittest

from app.attachment_store import intern_exported_attachment, remove_archive_entry, replace_archive_entry


class AttachmentStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.private = Path(tmp.name).resolve() / "private"
        self.private.mkdir()

    def export(self, name, value=b"same bytes"):
        target = self.private / name
        target.write_bytes(value)
        return target

    def intern(self, path):
        return intern_exported_attachment(self.private, path)

    def test_concurrent_publication_and_source_isolation(self):
        source = self.export("source")
        files = [self.export(str(n), source.read_bytes()) for n in range(8)]
        with ThreadPoolExecutor(4) as pool:
            objects = list(pool.map(self.intern, files))
        self.assertEqual(len(set(objects)), 1)
        self.assertTrue(all(p.samefile(objects[0]) for p in files))
        self.assertFalse(source.samefile(objects[0]))
        self.assertEqual(self.intern(files[0]), objects[0])
        self.assertFalse(files[0].stat().st_mode & stat.S_IWRITE)
        remove_archive_entry(files[0])
        source.write_bytes(b"updated")
        self.assertEqual(files[1].read_bytes(), b"same bytes")

    def test_replace_readonly_name_preserves_other_history(self):
        first = self.export("旧记录 一")
        second = self.export("旧记录 二")
        self.intern(first)
        self.intern(second)
        staged = self.export("new", b"new version")
        replace_archive_entry(staged, second)
        self.assertEqual(second.read_bytes(), b"new version")
        self.assertFalse(staged.exists())
        self.assertEqual(first.read_bytes(), b"same bytes")
        self.assertTrue(all(not p.name.startswith(".attachment-") for p in self.private.iterdir()))

    def test_corrupt_object_does_not_replace_new_input(self):
        obj = self.intern(self.export("one"))
        obj.chmod(stat.S_IREAD | stat.S_IWRITE)
        obj.write_bytes(b"corrupt")
        new = self.export("two")
        with self.assertRaises(ValueError):
            self.intern(new)
        self.assertEqual(new.read_bytes(), b"same bytes")

    @unittest.skipUnless(os.name == "nt", "NTFS 具名数据流")
    def test_wps_streams_remain_distinct(self):
        a,b,c,d = [self.export(s) for s in "abcd"]
        for path, value in ((a,b"wps1"), (b,b"wps2"), (c,b"wps1")):
            Path(str(path) + ":WPSSyncID").write_bytes(value)
        objects = [self.intern(path) for path in (a,b,c,d)]
        self.assertEqual(len(set(objects)), 3)
        self.assertTrue(a.samefile(c))
        self.assertEqual(Path(str(b) + ":WPSSyncID").read_bytes(), b"wps2")
