"""将操作人已核对的本地附件补入看板历史任务。"""
from __future__ import annotations

import argparse
import ntpath
import os
from pathlib import Path, PureWindowsPath
import re
import tempfile

from app.attachment_store import (
    archive_key, copy_archive_file, managed_path, remove_archive_entry, sha256_file,
)
from app.attachment_references import (
    configured_roots, consolidate_attachment, reference_kind, register_reference, resolve_attachment, retire_attachment,
    rewrite_export_links,
)
from app.video_sources import is_process_video, trusted_wechat_video


def _target_path(project: Path, target: Path) -> Path:
    if ".." in target.parts:
        raise ValueError("补存路径不能含上级目录")
    path = managed_path(project, project / target)
    parts = path.relative_to(project).parts
    is_reserved = getattr(ntpath, "isreserved", lambda name: PureWindowsPath(name).is_reserved())
    if any(":" in p or p.rstrip(" .") != p or is_reserved(p) for p in parts):
        raise ValueError("补存路径含无效文件名")
    job = len(parts) >= 5 and parts[:2] == ("private", "jobs") and re.fullmatch(r"[0-9a-f]{32}", parts[2])
    if job and not (project / "private" / "jobs" / parts[2]).is_dir():
        raise ValueError("指定任务不存在")
    collection = job or parts[:1] == ("acquisition",) or (
        len(parts) >= 2 and parts[0] == "private" and parts[1].startswith("review_"))
    supplement = job and parts[3] == "cache_supplement"
    media = collection and len(parts) >= 4 and parts[-3] == "media" and parts[-2] in {
        "files", "images", "videos", "voices"}
    if not (supplement or media):
        raise ValueError("目标仅限历史任务的 cache_supplement 或采集资料的 media 附件目录")
    return path


def _verify_existing(target: Path, digest: str, key: str) -> None:
    if not target.is_file() or sha256_file(target) != digest or archive_key(target, digest) != key:
        raise ValueError("目标已有不同的内容或 WPS 等附加信息，已保留原件")


def supplement_attachment(project: Path, source: Path, target: Path, expected_sha256: str) -> Path:
    """核对已知摘要，补入历史任务并返回目前可直接打开的文件。"""
    if not re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha256):
        raise ValueError("必须提供已核验的 64 位 SHA-256")
    expected_sha256 = expected_sha256.lower()
    project = Path(os.path.abspath(project))
    source = Path(os.path.abspath(source))
    managed_path(Path(project.anchor), project)
    target = _target_path(project, target)
    if not source.is_file():
        raise ValueError("已核对的本地来源文件不可读")
    if sha256_file(source) != expected_sha256:
        raise ValueError("来源内容与已核验的 SHA-256 不符")
    expected_key = archive_key(source, expected_sha256)
    if is_process_video(target, source):
        if not any(trusted_wechat_video(root, source) for root in configured_roots(project, "wechat_video")):
            raise ValueError("补存过程视频需要可读的微信视频原件")
        if target.exists():
            _verify_existing(target, expected_sha256, expected_key)
        register_reference(project, target, source, "wechat_video", expected_sha256)
        if target.exists():
            retire_attachment(project, target)
        if target.parent.parent.name == "media":
            rewrite_export_links(project, target.parent.parent.parent)
        return resolve_attachment(project, target)
    if reference_kind(project, target):
        existing = resolve_attachment(project, target)
        _verify_existing(existing, expected_sha256, expected_key)
        return existing
    if target.exists():
        _verify_existing(target, expected_sha256, expected_key)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".supplement-", dir=target.parent)
    os.close(fd)
    staged = Path(name)
    try:
        copy_archive_file(source, staged)
        if sha256_file(staged) != expected_sha256:
            raise ValueError("来源内容与已核验的 SHA-256 不符")
        try:
            # 仅在目标缺失时发布，两个并发补存不会相互覆盖。
            os.link(staged, target)
        except FileExistsError:
            _target_path(project, target)
            _verify_existing(resolve_attachment(project, target), expected_sha256, expected_key)
        consolidate_attachment(project, target)
        if target.parent.parent.name == "media":
            rewrite_export_links(project, target.parent.parent.parent)
        return resolve_attachment(project, target)
    finally:
        remove_archive_entry(staged)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="已核验的本地文件")
    parser.add_argument("--target", type=Path, required=True, help="任务内附件的绝对路径或项目相对路径")
    parser.add_argument("--sha256", required=True, help="该条消息已核验的来源 SHA-256")
    args = parser.parse_args()
    try:
        path = supplement_attachment(Path(__file__).resolve().parents[1], args.source, args.target, args.sha256)
    except (OSError, ValueError) as exc:
        parser.exit(1, str(exc) + "\n")
    print(path)


if __name__ == "__main__":
    main()
