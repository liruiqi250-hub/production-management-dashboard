"""为采集器选中的本机微信视频登记直接引用。"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import re

from app.attachment_store import managed_path, sha256_file


VIDEO_SUFFIXES = frozenset({
    ".mp4", ".mov", ".mkv", ".avi", ".flv", ".wmv", ".webm", ".m4v", ".3gp",
    ".mpg", ".mpeg", ".m2ts", ".mts", ".3g2", ".ts",
})


def is_process_video(path: Path, source: Path | None = None) -> bool:
    ext = path.suffix.casefold()
    if ext != ".ts":
        return ext in VIDEO_SUFFIXES
    # .ts 也可能是 TypeScript 源码；MPEG-TS 每 188 字节有一个同步字节。
    try:
        with (source or path).open("rb") as stream:
            header = stream.read(600)
    except OSError:
        return False
    return len(header) >= 377 and header[0] == header[188] == header[376] == 0x47


def wechat_video_location(account: Path, source: Path) -> bool:
    """仅允许实际账号的文件/视频目录及微信会话视频目录，拒绝重解析跳转。"""
    try:
        source = managed_path(account, source)
    except (OSError, ValueError):
        return False
    if source.suffix.casefold() not in VIDEO_SUFFIXES:
        return False
    parts = tuple(s.casefold() for s in source.relative_to(account).parts[:-1])
    if (parts[:2] in {("msg", "video"), ("msg", "file"), ("filestorage", "file"), ("filestorage", "video")}
            or parts[:1] in {("video",), ("file",)}):
        return True
    if len(parts) >= 4 and re.fullmatch(r"[0-9a-f]{32}", parts[2]):
        if parts[:2] == ("msg", "attach"):
            return "video" in parts[3:] or "file" in parts[3:]
        if parts[:2] == ("filestorage", "msgattach"):
            return "video" in parts[3:] or "file" in parts[3:]
    return False


def trusted_wechat_video(account: Path, source: Path) -> bool:
    return wechat_video_location(account, source) and source.is_file() and is_process_video(source)


class _MediaFileOperations:
    def __init__(self, previous, project, media, account):
        self.previous = previous
        self.project = project
        self.media = media
        self.account = account

    def __getattr__(self, key):
        return getattr(self.previous, key)

    def copy2(self, src, dst, *args, **kwargs):
        source, target = Path(src), Path(dst)
        if target.parent not in {self.media / "videos", self.media / "files"} or not is_process_video(target, source):
            return self.previous.copy2(src, dst, *args, **kwargs)
        from app.attachment_references import register_reference
        if not trusted_wechat_video(self.account, source):
            raise OSError("微信原视频不在本次账号的可用视频或附件目录")
        try:
            register_reference(self.project, target, source, "wechat_video", sha256_file(source))
        except (OSError, ValueError) as exc:
            # 上游会把此条标成不可用并保存原因。其余消息继续处理。
            raise OSError("微信原视频已变化或引用无法登记") from exc
        return str(target)


@contextmanager
def reference_video_exports(core, project: Path, media: Path, account: Path):
    """仅替换当前采集子进程中导出模块的文件操作，不改 Python 全局的 shutil。"""
    previous = core.shutil
    core.shutil = _MediaFileOperations(previous, project, media, account)
    try:
        yield
    finally:
        core.shutil = previous
