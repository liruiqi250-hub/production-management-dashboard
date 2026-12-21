"""按内容保存本机采集档案。每个旧文件名仍是可直接打开的目录项。"""
from __future__ import annotations

import ctypes
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import uuid


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
        return digest.hexdigest()


def _stream_path(path: Path, stream="") -> str:
    name = str(path.absolute())
    if name.startswith("\\\\?\\"):
        return name + stream
    if name.startswith("\\\\"):
        return "\\\\?\\UNC\\" + name[2:] + stream
    return "\\\\?\\" + name + stream


@lru_cache(maxsize=1)
def _stream_api():
    from ctypes import wintypes as wt

    class StreamInfo(ctypes.Structure):
        _fields_ = [("size", ctypes.c_longlong), ("name", wt.WCHAR * 296)]

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    first = api.FindFirstStreamW
    first.argtypes = [wt.LPCWSTR, wt.DWORD, ctypes.POINTER(StreamInfo), wt.DWORD]
    first.restype = wt.HANDLE
    following = api.FindNextStreamW
    following.argtypes = [wt.HANDLE, ctypes.POINTER(StreamInfo)]
    following.restype = wt.BOOL
    api.FindClose.argtypes = [wt.HANDLE]
    return StreamInfo, first, following, api.FindClose


def _stream_hashes(path: Path):
    """主数据相同而 WPS 等附加属性不同的文件保留各自的命名流。"""
    if os.name != "nt":
        return {}
    StreamInfo, first, following, close = _stream_api()
    data = StreamInfo()
    handle = first(_stream_path(path), 0, ctypes.byref(data), 0)
    if handle == ctypes.c_void_p(-1).value:
        error = ctypes.get_last_error()
        if error == 38:
            return {}
        raise ctypes.WinError(error)
    result = {}
    try:
        while True:
            if data.name and data.name != "::$DATA":
                result[data.name] = sha256_file(Path(_stream_path(path,data.name)))
            if not following(handle, ctypes.byref(data)):
                error = ctypes.get_last_error()
                if error != 38:
                    raise ctypes.WinError(error)
                return result
    finally:
        close(handle)


def _storage_key(digest, streams):
    if not streams:
        return digest
    descriptor = json.dumps(streams, sort_keys=True, ensure_ascii=True).encode("ascii")
    return digest + ".streams-" + hashlib.sha256(descriptor).hexdigest()


def archive_key(path: Path, digest: str) -> str:
    return _storage_key(digest, _stream_hashes(path))


def _windows_file_update(path, info_class, data):
    """对单个目录项操作；保留其他硬链接共有的只读属性。"""
    from ctypes import wintypes as wt
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    create = api.CreateFileW
    create.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE]
    create.restype = wt.HANDLE
    update = api.SetFileInformationByHandle
    update.argtypes = [wt.HANDLE, ctypes.c_int, wt.LPVOID, wt.DWORD]
    update.restype = wt.BOOL
    close = api.CloseHandle
    close.argtypes = [wt.HANDLE]
    close.restype = wt.BOOL
    handle = create(str(path), 0x10000, 7, None, 3, 0x00200000, None)
    if handle == wt.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not update(handle, info_class, ctypes.byref(data), ctypes.sizeof(data)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        close(handle)


def remove_archive_entry(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except PermissionError:
        if os.name != "nt":
            raise
        # FileDispositionInfoEx: delete this name and ignore the read-only bit.
        _windows_file_update(path, 21, ctypes.c_uint32(0x01 | 0x02 | 0x10))


def replace_archive_entry(staged: Path, target: Path) -> None:
    try:
        os.replace(staged, target)
    except PermissionError:
        if os.name != "nt":
            raise
        from ctypes import wintypes as wt
        name = str(target.absolute())
        if name.startswith("\\\\?\\"):
            name = name[4:]
        elif name.startswith("\\\\"):
            name = "UNC\\" + name.lstrip("\\")
        encoded_name = ("\\??\\" + name).encode("utf-16-le")

        class RenameInfo(ctypes.Structure):
            _fields_ = [("Flags", wt.DWORD), ("RootDirectory", wt.HANDLE),
                        ("FileNameLength", wt.DWORD), ("FileName", ctypes.c_byte * (len(encoded_name) + 2))]

        info = RenameInfo()
        info.Flags = 0x01 | 0x02 | 0x40  # replace, POSIX semantics, ignore read-only target
        info.FileNameLength = len(encoded_name)
        ctypes.memmove(ctypes.addressof(info) + RenameInfo.FileName.offset, encoded_name, len(encoded_name))
        _windows_file_update(staged, 22, info)


def managed_path(root: Path, path: Path) -> Path:
    path = Path(os.path.abspath(path))
    if not path.is_relative_to(root):
        raise ValueError("附件路径越出项目")
    item = path
    while True:
        try:
            info = item.lstat()
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise ValueError("附件路径经过重定向")
        if item == root:
            break
        item = item.parent
    return path


def _identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _validate_object(obj: Path, digest: str, streams) -> None:
    info = obj.lstat()
    if not stat.S_ISREG(info.st_mode) or sha256_file(obj) != digest or _stream_hashes(obj) != streams:
        raise ValueError(f"共享附件校验失败，已保留现有数据：{digest}")


def copy_archive_file(source: Path, staged: Path, streams=None) -> None:
    """复制到新建的独立临时文件，并核对包含 WPS 身份在内的具名数据流。"""
    if streams is None:
        streams = _stream_hashes(source)
    shutil.copy2(source, staged)
    copied = _stream_hashes(staged)
    if copied != streams:
        staged.chmod(staged.stat().st_mode | stat.S_IWRITE)
        for name, digest in streams.items():
            if copied.get(name) != digest:
                shutil.copyfile(_stream_path(source,name), _stream_path(staged,name))
        if _stream_hashes(staged) != streams:
            raise ValueError("附件的具名数据流校验失败，已保留原文件")


def _publish_object(source: Path, obj: Path, digest: str, streams) -> None:
    obj.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(prefix=".incoming-", dir=obj.parent)
    os.close(handle)
    staged = Path(temp_name)
    try:
        copy_archive_file(source, staged, streams)
        if sha256_file(staged) != digest:
            raise ValueError("归档期间附件内容发生变化，请重试")
        staged.chmod(staged.stat().st_mode & ~0o222)
        try:
            # link atomically publishes only a complete object. Never link the input file.
            os.link(staged, obj)
        except FileExistsError:
            _validate_object(obj, digest, streams)
    finally:
        remove_archive_entry(staged)


def intern_exported_attachment(private_root: Path, path: Path, *, expected_key: str | None = None) -> Path:
    """归并一份已经独立导出的本机附件，保留原路径。可重试、可并行。"""
    private_root = Path(private_root).absolute()
    project = private_root.parent
    managed_path(Path(private_root.anchor), private_root)
    path = managed_path(project, path)
    store = private_root / "attachment_store" / "sha256"
    if path.is_relative_to(store):
        raise ValueError("共享库对象不能作为采集输入")
    initial = path.lstat()
    if not stat.S_ISREG(initial.st_mode):
        raise ValueError("只可归档普通文件")
    digest = sha256_file(path)
    streams = _stream_hashes(path)
    key = _storage_key(digest, streams)
    if expected_key is not None and key != expected_key:
        raise ValueError("附件正文或具名数据流已改变，已保留原件")
    obj = managed_path(private_root, store / digest[:2] / key)
    if obj.exists():
        _validate_object(obj, digest, streams)
    else:
        _publish_object(path, obj, digest, streams)
    if path.samefile(obj):
        return obj
    link = path.with_name(".attachment-" + uuid.uuid4().hex)
    try:
        os.link(obj, link)
        if _identity(path.stat()) != _identity(initial):
            if path.samefile(obj):
                return obj
            raise ValueError("归档期间原路径已更新，已保留当前版本")
        replace_archive_entry(link, path)
    finally:
        remove_archive_entry(link)
    return obj
