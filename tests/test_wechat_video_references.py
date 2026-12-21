"""在模拟的微信文件目录验证直接引用，不访问真实微信账号。"""
import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import types
import unittest

from app.attachment_references import reference_kind, resolve_attachment
from app.attachment_store import sha256_file
from app.cache_supplement import supplement_attachment
from app.video_sources import is_process_video, reference_video_exports


snapshot_path = Path(__file__).resolve().parents[1] / "scripts/prepare_daily_snapshot_V0.2.0.py"
spec = importlib.util.spec_from_file_location("video_snapshot", snapshot_path)
snapshot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(snapshot)


class WechatVideoReferencesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.project = base / "看板"
        self.account = base / "微信文件"
        self.group = self.project / "private/jobs" / ("a"*32) / "production/production_01/群"
        self.media = self.group / "media"
        self.media.mkdir(parents=True)
        (self.project / "private/attachment_reference_roots.json").write_text(
            json.dumps({"wechat_roots": [str(self.account)], "formal_roots": []}),encoding="utf-8")
        self.source = self.account / "msg/video/2026-11/原视频.mp4"
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b"local video bytes")
        self.target = self.media / "videos/101_1.mp4"
        self.target.parent.mkdir()

    def test_export_returns_reference_for_video_and_video_sent_as_file(self):
        original = self.source.stat()
        core = types.SimpleNamespace(shutil=shutil)
        second = self.media / "files/102_2_视频.mp4"
        second.parent.mkdir()
        with reference_video_exports(core, self.project, self.media, self.account):
            for target in (self.target,second):
                core.shutil.copy2(self.source,target)
                self.assertFalse(target.exists())
                self.assertEqual(reference_kind(self.project,target),"wechat_video")
                self.assertEqual(resolve_attachment(self.project,target),self.source)
            with self.assertRaises(OSError):
                core.shutil.copy2(self.account.parent / "其他目录.mp4", self.target)
        self.assertIs(core.shutil,shutil)
        after = self.source.stat()
        self.assertEqual((original.st_ino,original.st_nlink,original.st_mode,original.st_mtime_ns),
                         (after.st_ino,after.st_nlink,after.st_mode,after.st_mtime_ns))
        self.assertFalse((self.project / "private/attachment_store/sha256").exists())
        media = {"path":"media/videos/101_1.mp4","kind":"video","available":True}
        self.assertTrue(snapshot._media_file(media,self.group,"sample",self.project)["available"])
        self.source.unlink()
        self.assertFalse(snapshot._media_file(media,self.group,"sample",self.project)["available"])

    def test_supplement_requires_wechat_source_and_keeps_zero_video_copies(self):
        other = self.project.parent / "临时.mp4"
        other.write_bytes(self.source.read_bytes())
        digest = sha256_file(self.source)
        with self.assertRaises(ValueError):
            supplement_attachment(self.project,other,self.target,digest)
        for _ in range(2):
            self.assertEqual(supplement_attachment(self.project,self.source,self.target,digest),self.source)
        self.assertFalse(self.target.exists())
        self.source.write_bytes(b"different bytes at the original path")
        with self.assertRaises(FileNotFoundError):
            resolve_attachment(self.project,self.target)

    def test_transport_video_and_typescript_have_different_file_signatures(self):
        source = self.source.with_suffix(".ts")
        source.write_text("export const data: string = 'test';", encoding="utf-8")
        self.assertFalse(is_process_video(self.target.with_suffix(".ts"),source))
        source.write_bytes((b"\x47"+bytes(187))*3)
        self.assertTrue(is_process_video(self.target.with_suffix(".ts"),source))

    def test_daily_snapshot_records_disappeared_wechat_video_and_continues(self):
        supplement_attachment(self.project,self.source,self.target,sha256_file(self.source))
        period = "2026-11-30"
        results = []
        manifest = self.group.parents[1] / "collection_manifest_V0.1.3.json"
        for number,(sid,group) in enumerate(snapshot.SOURCE_GROUPS.items()):
            count = int(number == 0)
            stats = dict.fromkeys(snapshot.MEDIA_FIELDS,0)
            result = dict(source_id=sid, group=group, exact_match_count=1, binding_verified=True,
                          message_count=count, status="verified_empty_range", media_stats=stats,
                          query_audit={"sql_date_filter":True,"selected_count":count})
            if count:
                stats["videos_requested"] = stats["videos_exported"] = 1
                parsed = self.group / "chat_full_parsed.json"
                media = {"kind":"video","available":True,"path":"media/videos/101_1.mp4"}
                msg = dict(local_id=1, source_db="message/message_0.db", time=period+" 10:30:00", media=media)
                parsed.write_text(json.dumps(dict(chat_name=group,message_count=1,messages=[msg],media_stats=stats)),
                                  encoding="utf-8")
                result.update(source_json=str(parsed),source_sha256=sha256_file(parsed),status="exported")
            results.append(result)
        manifest.write_text(json.dumps(dict(status="exported",phase="export",timezone="Asia/Shanghai",
                          queried_group_messages=True,start_inclusive=period+"T00:00:00+08:00",
                          end_exclusive=period+"T12:00:00+08:00",export_results=results)),encoding="utf-8")
        self.source.unlink()
        _,delta=snapshot.build_daily_snapshot(manifest,self.project)
        self.assertEqual(delta["verification"]["missing_media_count"],1)
        self.assertEqual(delta["verification"]["available_media_paths_hashed"],0)
        self.assertFalse(delta["groups"][0]["messages"][0]["media"]["available"])
