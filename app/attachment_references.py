"""采集记录保留原始逻辑路径，通过本机登记的来源打开附件。"""
from __future__ import annotations

from contextlib import contextmanager
from functools import lru_cache
import html
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import time
from urllib.parse import quote

from app.attachment_store import (
    archive_key, intern_exported_attachment, managed_path, remove_archive_entry,
    replace_archive_entry, sha256_file,
)


def _db(project):
    return project / "private" / "attachment_references.sqlite3"


@contextmanager
def _connection(project, write=False):
    path = _db(project)
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=30)
    else:
        conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        if write:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS refs(logical TEXT PRIMARY KEY COLLATE NOCASE,
                    kind TEXT NOT NULL, target TEXT NOT NULL, object_key TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS object_names(object_key TEXT PRIMARY KEY, target TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS refs_by_object ON refs(object_key,kind);
                CREATE TABLE IF NOT EXISTS redirects(logical TEXT COLLATE NOCASE,old_target TEXT,
                    old_kind TEXT, PRIMARY KEY(logical,old_target));
            """)
        with conn:
            yield conn
    finally:
        conn.close()


def configured_roots(project: Path, kind: str):
    config = project / "private/attachment_reference_roots.json"
    settings = json.loads(config.read_text("utf-8-sig")) if config.exists() else {}
    roots = settings.get("wechat_roots" if kind == "wechat_video" else "formal_roots", [])
    if kind == "wechat_video" and not roots:
        binding = Path(os.environ.get("DINO_WECHAT_BINDING") or project / "private/wechat_binding.json")
        if binding.is_file():
            fields = json.loads(binding.read_text("utf-8-sig"))
            account = fields.get("account","")
            if account and Path(account).name == account and fields.get("db_dir"):
                roots = [str(Path(fields["db_dir"]) / account)]
    return tuple(Path(v).resolve() for v in roots if Path(v).is_absolute())


def _logical(project, path):
    if ".." in Path(path).parts:
        raise ValueError("附件逻辑路径不允许上级目录")
    return managed_path(project, project / path).relative_to(project).as_posix()


def _entry(project, path):
    name = _logical(project,path)
    parts = Path(name).parts
    if ("media" not in parts[:-1] and "cache_supplement" not in parts[:-1]
            and parts[:2] != ("private","production_order_sources")):
        raise ValueError("操作只适用于已导出的附件、任务补存或生产单归档")
    return name


def _record(project, logical):
    if not _db(project).exists():
        return None
    with _connection(project) as conn:
        return conn.execute("SELECT * FROM refs WHERE logical=?", (logical,)).fetchone()


def reference_kind(project: Path, logical: Path):
    row = _record(project, _logical(project, logical))
    return row["kind"] if row else None


def _allowed_target(project, source, kind):
    if kind == "order":
        return managed_path(project / "private/production_order_sources", source)
    if kind == "archive":
        return managed_path(project / "private/attachment_store/files", source)
    roots = configured_roots(project,kind)
    if kind == "wechat_video":
        from app.video_sources import wechat_video_location
        if any(wechat_video_location(root,source) for root in roots):
            return source
        raise ValueError("视频不在该微信账号的原文件目录内")
    elif kind != "formal":
        raise ValueError("未知的附件来源类型")
    for root in roots:
        if source.is_relative_to(root):
            return managed_path(root, source)
    raise ValueError("原件不在指定来源目录内")


def _target(project, row):
    return _allowed_target(project, project / row["target"], row["kind"])


def resolve_attachment(project: Path, logical: Path) -> Path:
    project = Path(project).absolute()
    name = _logical(project, logical)
    row = _record(project, name)
    if row is None:
        path = project / name
        if not path.is_file():
            raise FileNotFoundError("本地附件不存在")
        return path
    source = _target(project,row)
    if not source.is_file():
        raise FileNotFoundError("原件已移走或清理")
    if row["kind"] != "archive":
        digest = sha256_file(source)
        if archive_key(source,digest) != row["object_key"]:
            raise FileNotFoundError("原路径的内容已变化，历史版本不可用")
    return source


def _put(project, name, source, kind, key):
    stored = source.relative_to(project).as_posix() if kind in {"archive","order"} else str(source)
    with _connection(project, True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute("SELECT object_key FROM refs WHERE logical=?", (name,)).fetchone()
        if old and old[0] != key:
            raise ValueError("该历史入口已登记了不同版本")
        conn.execute("INSERT OR REPLACE INTO refs VALUES(?,?,?,?)",(name,kind,stored,key))


def register_reference(project: Path, logical_target: Path, source: Path, kind: str, expected_sha256: str) -> Path:
    project = Path(project).absolute()
    name = _entry(project,logical_target)
    source = _allowed_target(project,Path(source).absolute(),kind)
    if not re.fullmatch("[a-f0-9]{64}",expected_sha256) or sha256_file(source) != expected_sha256:
        raise ValueError("来源与预期的附件摘要不一致")
    key = archive_key(source,expected_sha256)
    old = project / name
    if old.is_file() and not old.samefile(source):
        if sha256_file(old) != expected_sha256 or archive_key(old,expected_sha256) != key:
            raise ValueError("已有附件的正文或附加信息与来源不同")
    _put(project,name,source,kind,key)
    if kind == "formal":
        promote_document(project,old,source,kind,key)
    return source


def promote_document(project: Path, logical: Path, source: Path, kind: str, key: str):
    """引用已有正式原件后，同步历史索引，再清除已无人引用的旧具名入口。可重试。"""
    project = Path(project).absolute()
    if not _db(project).exists() or kind not in {"order","formal"}:
        return
    source = _allowed_target(project,source,kind)
    if archive_key(source,sha256_file(source)) != key:
        raise ValueError("正式原件与历史档案不一致")
    stored = source.relative_to(project).as_posix() if kind == "order" else str(source)
    with _connection(project,True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("SELECT * FROM refs WHERE object_key=? AND kind IN ('archive','order')", (key,)).fetchall()
        for row in rows:
            if row["kind"] == kind and row["target"] == stored:
                continue
            conn.execute("INSERT OR IGNORE INTO redirects VALUES(?,?,?)",
                         (row["logical"],row["target"],row["kind"]))
            conn.execute("UPDATE refs SET kind=?,target=? WHERE logical=?",(kind,stored,row["logical"]))
        redirected = conn.execute("""SELECT d.logical,d.old_target,d.old_kind FROM redirects d
             JOIN refs r ON d.logical=r.logical WHERE r.object_key=?""", (key,)).fetchall()
    folders = {r["logical"].split("/media/",1)[0] for r in redirected if "/media/" in r["logical"]}
    for folder in folders:
        rewrite_export_links(project,project/folder)
    candidates = {r["old_target"] for r in redirected if r["old_kind"] == "archive"}
    for previous in candidates:
        with _connection(project) as conn:
            used = conn.execute("SELECT 1 FROM refs WHERE target=? LIMIT 1",(previous,)).fetchone()
        old = _allowed_target(project,project/previous,"archive")
        if not used and old.is_file() and archive_key(old,sha256_file(old)) == key:
            remove_archive_entry(old)


_FORMATS = {".xlsx",".xls",".pdf",".dwg",".dxf",".stp",".step"}


@lru_cache(maxsize=6)
def _formal_files(roots, period):
    by_size = {}
    for root in roots:
        for folder, dirs, files in os.walk(root,followlinks=False):
            dirs[:] = [n for n in dirs if not any(w in n.lower() for w in
                       ("草稿","作废","备份","cachedata","临时",".git")) and
                       not (getattr((Path(folder)/n).lstat(),"st_file_attributes",0) & 0x400)]
            for name in files:
                path = Path(folder)/name
                if path.suffix.lower() not in _FORMATS or name.startswith(("~",".")):
                    continue
                try:
                    info = path.lstat()
                    if stat.S_ISREG(info.st_mode) and not getattr(info,"st_file_attributes",0) & 0x400:
                        by_size.setdefault(info.st_size,[]).append(path)
                except OSError:
                    continue
    return by_size


def find_formal_source(project: Path, logical: Path, digest: str, key: str) -> Path | None:
    if logical.suffix.lower() not in _FORMATS or not logical.is_file():
        return None
    candidates = _formal_files(configured_roots(project,"formal"), int(time.time() // 120))
    for candidate in candidates.get(logical.stat().st_size, ()):
        if candidate.suffix.lower() != logical.suffix.lower():
            continue
        try:
            if sha256_file(candidate) == digest and archive_key(candidate,digest) == key:
                return candidate
        except OSError:
            continue
    return None


def _readable_copy(project, logical, obj, key):
    name = re.sub(r"^\d{10,16}_\d+_", "", logical.name)
    name = name or logical.name
    stem = Path(name).stem[:100].rstrip(" .") or "附件"
    if ".streams-" in key:
        stem += "（含附加信息）"
    root = project / "private/attachment_store/files"
    # 控制完整路径的长度，兼容资源管理器、WPS 和普通 Win32 文件对话框。
    folder = root / hashlib.sha256(key.encode("ascii")).hexdigest()[:32]
    suffix = logical.suffix[:16]
    available = max(1, 235 - len(str(folder)) - len(suffix) - 1)
    proposed = folder / (stem[:available].rstrip(" .") + suffix)
    with _connection(project,True) as conn:
        conn.execute("INSERT OR IGNORE INTO object_names VALUES (?,?)",
                     (key,proposed.relative_to(project).as_posix()))
        rel = conn.execute("SELECT target FROM object_names WHERE object_key=?", (key,)).fetchone()[0]
        if len(str(project/rel)) >= 250 and not (project/rel).exists():
            used = conn.execute("SELECT 1 FROM refs WHERE target=? LIMIT 1",(rel,)).fetchone()
            if not used:
                rel = proposed.relative_to(project).as_posix()
                conn.execute("UPDATE object_names SET target=? WHERE object_key=?",(rel,key))
    target = _allowed_target(project, project/rel, "archive")
    target.parent.mkdir(parents=True,exist_ok=True)
    try:
        os.link(obj,target)
    except FileExistsError:
        if not target.samefile(obj):
            raise ValueError("同名归档入口指向另一份数据")
    return target


def consolidate_attachment(project: Path, logical_target: Path, *, keep_logical=False) -> Path:
    project = Path(project).absolute()
    name = _entry(project,logical_target)
    logical = project / name
    prior = _record(project,name)
    if prior:
        source = resolve_attachment(project,logical)
        if logical.is_file() and not logical.samefile(source):
            if archive_key(logical,sha256_file(logical)) != prior["object_key"]:
                raise ValueError("已有登记与此次附件不同")
    else:
        digest = sha256_file(logical)
        key = archive_key(logical,digest)
        source = find_formal_source(project,logical,digest,key)
        kind = "formal"
        order = project / "private/production_order_sources" / (digest+".xlsx")
        if source is None and logical.suffix.lower() == ".xlsx" and order.is_file():
            if archive_key(order,sha256_file(order)) == key:
                source,kind = order,"order"
        if source is None:
            obj = intern_exported_attachment(project/"private",logical,expected_key=key)
            source = _readable_copy(project,logical,obj,key)
            kind = "archive"
        _put(project,name,source,kind,key)
        if kind == "formal":
            promote_document(project,logical,source,kind,key)
    if not keep_logical:
        retire_attachment(project,logical)
    return source


def retire_attachment(project: Path, logical: Path):
    """仅撤去已验证且可从已登记来源打开的本项目入口。源文件绝不删除。"""
    project = Path(project).absolute()
    name = _entry(project,logical)
    old = project / name
    row = _record(project,name)
    if row is None:
        raise ValueError("历史入口尚未登记")
    source = resolve_attachment(project,old)
    if old == source:
        return 0,0
    removed = freed = 0
    key = row["object_key"]
    obj = managed_path(project/"private",project/"private/attachment_store/sha256"/key[:2]/key)
    if old.exists():
        if not old.samefile(source):
            if archive_key(old,sha256_file(old)) != key:
                raise ValueError("保留已变更的原路径")
        remove_archive_entry(old)
        removed = 1
    if row["kind"] != "archive" and obj.is_file():
        st = obj.stat()
        if st.st_nlink == 1:
            if archive_key(obj,sha256_file(obj)) != key:
                raise ValueError("共享库旧对象校验失败")
            remove_archive_entry(obj)
            freed = st.st_size
        elif row["kind"] == "order" and st.st_nlink == 2 and obj.samefile(source):
            remove_archive_entry(obj)
    return removed,freed


def rewrite_export_links(project: Path, group_folder: Path) -> int:
    """保留带签名的原始 JSON，重写面向使用者的 Markdown/TXT 跳转。"""
    project = Path(project).absolute()
    group = project / _logical(project,group_folder)
    if not _db(project).exists():
        return 0
    prefix = group.relative_to(project).as_posix()+"/media/"
    with _connection(project) as conn:
        rows = conn.execute("SELECT * FROM refs WHERE logical>=? AND logical<?",
                            (prefix,prefix[:-1]+"0")).fetchall()
        old_targets = {}
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='redirects'").fetchone():
            for before in conn.execute("SELECT * FROM redirects WHERE logical>=? AND logical<?",
                                       (prefix,prefix[:-1]+"0")):
                old_targets.setdefault(before["logical"],[]).append(project/before["old_target"])
    mapping = []
    for row in rows:
        old = (project / row["logical"]).relative_to(group).as_posix()
        source = _target(project,row)
        internal = row["kind"] in {"order","archive"}
        plain = Path(os.path.relpath(source,group)).as_posix() if internal else str(source)
        uri = quote(plain,safe="/") if internal else source.as_uri().replace("(","%28").replace(")","%29")
        mapping.append((old,plain,uri))
        for previous in old_targets.get(row["logical"],[]):
            mapping.append((Path(os.path.relpath(previous,group)).as_posix(),plain,uri))
    changed = 0
    for filename in ("chat_full_for_llm.md","chat_full_for_llm.txt"):
        file = group / filename
        if not file.is_file() or not mapping:
            continue
        original = file.read_bytes().decode("utf-8")
        updated = original
        for raw,plain,uri in sorted(mapping,key=lambda m:-len(m[0])):
            encodings = {raw,html.escape(raw,quote=True),quote(raw,safe="/"), raw.replace(" ","%20")}
            if file.suffix==".md":
                for pat in encodings:
                    updated = updated.replace("]("+pat+")","]("+uri+")")
                    updated = updated.replace('src="'+pat+'"','src="'+uri+'"')
            else:
                updated = updated.replace(raw,plain)
        if updated == original:
            continue
        fd, temp = tempfile.mkstemp(dir=group,prefix=".references-")
        staged = Path(temp)
        try:
            with os.fdopen(fd,"wb") as writer:
                writer.write(updated.encode("utf-8"))
            replace_archive_entry(staged,file)
        finally:
            remove_archive_entry(staged)
        changed += 1
    return changed
