"""生产与售后采集缓存核验（2026-11-17电子表格强门禁）与历史台账无损压缩。"""
from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
import csv
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import zipfile

from app.attachment_references import resolve_attachment
from app.store import TZ, now

SPREADSHEET_EXTENSIONS = {
    ".xlsx", ".xlsm", ".xltx", ".xltm", ".xlsb", ".xls", ".ods", ".csv", ".tsv", ".et",
}
KIND_LABELS = {"image": "图片", "video": "视频", "voice": "语音", "file": "其他附件"}


class MissingSpreadsheetError(ValueError):
    """当本轮消息中的电子表格缺少可读本机缓存且无法从已核验历史复用时抛出。"""


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def attachment_filename(message: dict, media: dict) -> str:
    name = str(media.get("name") or "").strip()
    if name:
        return name
    content = str(message.get("content") or "").strip()
    if content.startswith("[文件] "):
        return content[5:].strip()
    return content


def readable_spreadsheet(path: Path, extension: str) -> bool:
    ext = extension.casefold()
    try:
        if ext in {".xlsx", ".xlsm", ".xltx", ".xltm", ".xlsb", ".ods"}:
            key = {".ods": "content.xml", ".xlsb": "xl/workbook.bin"}.get(ext, "xl/workbook.xml")
            with zipfile.ZipFile(path) as archive:
                return key in archive.namelist() and archive.testzip() is None
        if ext in {".csv", ".tsv"}:
            data = path.read_bytes()
            for encoding in ("utf-8-sig", "gb18030", "utf-16"):
                try:
                    text = data.decode(encoding)
                    if text.strip() and "\x00" not in text:
                        return True
                except UnicodeError:
                    continue
            return False
        with path.open("rb") as handle:
            return handle.read(8) == bytes.fromhex("D0CF11E0A1B11AE1") and path.stat().st_size >= 512
    except (OSError, zipfile.BadZipFile, RuntimeError):
        return False


def _media_identity(row: dict) -> tuple:
    media = row.get("media") or {}
    return (
        row.get("source_id"),
        row.get("group_id_sha256"),
        row.get("source_ref"),
        row.get("server_id"),
        row.get("time"),
        row.get("kind") or media.get("kind"),
    )


def _find_reusable_spreadsheets(root: Path, current_folder: Path, gaps: list[dict]) -> dict[tuple[str, str], dict]:
    needed = {_media_identity(g): g for g in gaps if g.get("is_spreadsheet")}
    if not needed:
        return {}
    candidates = defaultdict(list)
    jobs_dir = root / "private" / "jobs"
    if not jobs_dir.is_dir():
        return {}

    # 优先检查当前任务自己的 cache_supplement，再按最新时间倒序扫描既往已核验任务
    search_folders = [current_folder] + sorted(
        (p for p in jobs_dir.iterdir() if p.is_dir() and p != current_folder),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for job_dir in search_folders[:40]:
        for audit_rel in ("cache_supplement/verification.json", "cache_reuse_verification.json"):
            audit_path = job_dir / audit_rel
            if not audit_path.is_file():
                continue
            try:
                audit = json.loads(audit_path.read_text("utf-8-sig"))
            except (OSError, ValueError):
                continue
            for entry in audit.get("files") or []:
                key = _media_identity(entry)
                if key in needed and entry.get("path"):
                    candidates[key].append((job_dir, Path(entry["path"]), entry.get("sha256"), audit_rel))
        for scope in ("production", "after_sales"):
            m_path = job_dir / scope / "collection_manifest_V0.1.3.json"
            if not m_path.is_file():
                continue
            try:
                manifest = json.loads(m_path.read_text("utf-8-sig"))
            except (OSError, ValueError):
                continue
            for group in manifest.get("export_results") or []:
                src = group.get("source_json")
                if not src or group.get("binding_verified") is False:
                    continue
                src_path = Path(src)
                if not src_path.is_file() or _sha256(src_path) != group.get("source_sha256"):
                    continue
                try:
                    msgs = json.loads(src_path.read_text("utf-8-sig")).get("messages") or []
                except (OSError, ValueError):
                    continue
                for msg in msgs:
                    media = msg.get("media") or {}
                    if not (media.get("available") and media.get("path")):
                        continue
                    row = {
                        "source_id": group["source_id"],
                        "group_id_sha256": group.get("group_id_sha256"),
                        "source_ref": f"{msg.get('source_db')}:{msg.get('local_id')}",
                        "server_id": msg.get("server_id"),
                        "time": msg.get("time"),
                        "kind": media.get("kind"),
                    }
                    key = _media_identity(row)
                    if key in needed:
                        candidates[key].append(
                            (job_dir, src_path.parent / media["path"], None, "verified_job_manifest")
                        )

    restored: dict[tuple[str, str], dict] = {}
    for gap in gaps:
        if not gap.get("is_spreadsheet"):
            continue
        key = _media_identity(gap)
        ext = Path(gap.get("filename") or "").suffix.casefold()
        for job_dir, raw_path, expected_sha, origin in candidates.get(key, []):
            try:
                logical = raw_path.resolve()
                if job_dir.resolve() not in logical.parents:
                    continue
                resolved = resolve_attachment(root, logical)
            except (OSError, ValueError):
                continue
            if not resolved.is_file() or not resolved.stat().st_size:
                continue
            digest = _sha256(resolved)
            if expected_sha and digest != expected_sha:
                continue
            if not readable_spreadsheet(resolved, ext):
                continue
            restored[(gap["source_id"], gap["source_ref"])] = {
                **gap,
                "kind": "file",
                "path": str(resolved),
                "sha256": digest,
                "size": resolved.stat().st_size,
                "verified_from": origin,
                "previous_job": job_dir.name,
            }
            break
    return restored


def _copy_or_link(source_path: Path, dest_path: Path) -> None:
    import shutil
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if dest_path.exists():
        return
    try:
        os.link(source_path, dest_path)
    except OSError:
        shutil.copy2(source_path, dest_path)


def _build_effective_manifest(root: Path, folder: Path, scope: str, restored: dict[tuple[str, str], dict],
                              original_manifest_path: Path, check_manifest_fn) -> Path:
    scope_dir = folder / scope
    manifest_parent = original_manifest_path.parent.resolve()
    manifest = json.loads(original_manifest_path.read_text("utf-8-sig"))
    expected = {r["source_id"] for r in manifest.get("export_results", [])}
    for group in manifest.get("export_results", []):
        src = group.get("source_json")
        if not src:
            continue
        sid = group["source_id"]
        src_path = Path(src)
        data = json.loads(src_path.read_text("utf-8-sig"))
        has_reuse = any(
            (sid, f"{msg.get('source_db')}:{msg.get('local_id')}") in restored
            for msg in data.get("messages", [])
        )
        if not has_reuse:
            continue
        group_dir = scope_dir / "effective" / sid
        group_files_dir = group_dir / "media" / "files"
        group_files_dir.mkdir(parents=True, exist_ok=True)
        reused_in_group = 0
        for msg in data.get("messages", []):
            key = (sid, f"{msg.get('source_db')}:{msg.get('local_id')}")
            match = restored.get(key)
            if match:
                db_tag = re.sub(r"[^A-Za-z0-9]+", "", Path(str(msg.get("source_db") or "db")).stem)[:16] or "db"
                raw_name = Path(match.get("filename") or Path(match["path"]).name).name
                safe_name = "".join("_" if c in '\\/:*?"<>|' else c for c in raw_name) or "spreadsheet.xlsx"
                dest_file = group_files_dir / f"{db_tag}_{msg.get('local_id', '0')}_{safe_name}"
                _copy_or_link(Path(match["path"]), dest_file)
                rel = f"media/files/{dest_file.name}"
                msg["media"] = {**(msg.get("media") or {}), "name": raw_name, "available": True, "path": rel, "reused_from": match["previous_job"]}
                reused_in_group += 1
                continue
            media = msg.get("media") or {}
            rel_path = media.get("path")
            if media.get("available") and isinstance(rel_path, str) and rel_path:
                parts = PurePosixPath(rel_path.replace("\\", "/")).parts
                if not parts or parts[0].startswith("/") or ".." in parts or ":" in rel_path:
                    continue
                orig_logical = (src_path.parent / Path(*parts)).resolve()
                if manifest_parent not in orig_logical.parents and orig_logical.parent != manifest_parent:
                    continue
                try:
                    actual = resolve_attachment(root, orig_logical)
                except (OSError, ValueError):
                    continue
                if actual.is_file():
                    dest_existing = (group_dir / Path(*parts)).resolve()
                    if group_dir.resolve() in dest_existing.parents:
                        _copy_or_link(actual, dest_existing)
        dest_json = group_dir / src_path.name
        _write_json(dest_json, data)
        group["source_json"] = str(dest_json)
        group["source_sha256"] = _sha256(dest_json)
        group["reused_spreadsheet_count"] = group.get("reused_spreadsheet_count", 0) + reused_in_group
    out_manifest = scope_dir / "collection_manifest_effective.json"
    _write_json(out_manifest, manifest)
    check_manifest_fn(out_manifest, expected)
    return out_manifest


def audit_manifest_media(root: Path, manifests_by_scope: dict[str, tuple[Path, dict]],
                         folder: Path, check_manifest_fn) -> dict:
    """内置 2026-11-17 电子表格缓存门禁：表格缺失即阻断，非表格缺失降级排除。"""
    gaps: list[dict] = []
    checks: dict[str, str] = {}
    for scope, (manifest_path, manifest) in manifests_by_scope.items():
        checks[scope] = _sha256(manifest_path)
        for row in manifest.get("export_results") or []:
            if row.get("exact_match_count") is not None and row.get("exact_match_count") != 1:
                raise ValueError("授权群唯一绑定核验未通过")
            if row.get("binding_verified") is False:
                raise ValueError("授权群身份核验未通过")
            if not row.get("source_json"):
                continue
            msg_path = Path(row["source_json"])
            messages = json.loads(msg_path.read_text("utf-8-sig")).get("messages") or []
            for message in messages:
                media = message.get("media") or {}
                kind = media.get("kind")
                if kind not in KIND_LABELS:
                    continue
                name = attachment_filename(message, media) if kind == "file" else ""
                ext = Path(name).suffix.casefold()
                is_sheet = kind == "file" and ext in SPREADSHEET_EXTENSIONS
                relative = media.get("path")
                logical = (msg_path.parent / relative).resolve() if relative else None
                asset = None
                if logical and manifest_path.parent.resolve() in logical.parents:
                    try:
                        asset = resolve_attachment(root, logical)
                    except (OSError, ValueError):
                        asset = None
                exists = bool(asset and asset.is_file() and asset.stat().st_size)
                if media.get("available") and exists and (not is_sheet or readable_spreadsheet(asset, ext)):
                    continue
                gaps.append({
                    "scope": scope,
                    "source_id": row["source_id"],
                    "group": row["group"],
                    "group_id_sha256": row.get("group_id_sha256"),
                    "is_spreadsheet": is_sheet,
                    "filename": name,
                    "source_ref": f"{message.get('source_db')}:{message.get('local_id')}",
                    "local_id": message.get("local_id"),
                    "server_id": message.get("server_id"),
                    "time": message.get("time"),
                    "content": message.get("content"),
                    "media": {**media, "reason": media.get("reason") or "导出文件未通过本机可读性核验"},
                })

    _write_json(folder / "cache_gate_verification.json", {
        "checked_at": now(),
        "job_id": folder.name,
        "guard": "spreadsheet_only_builtin_V0.3.55",
        "original_manifest_sha256": checks,
        "gaps": gaps,
        "gap_count": len(gaps),
        "counts": dict(Counter(g["media"]["kind"] for g in gaps)),
    })

    restored = _find_reusable_spreadsheets(root, folder, gaps) if any(g["is_spreadsheet"] for g in gaps) else {}
    pending_sheets = [g for g in gaps if g["is_spreadsheet"] and (g["source_id"], g["source_ref"]) not in restored]
    excluded_media = [g for g in gaps if not g["is_spreadsheet"]]

    _write_json(folder / "cache_final_verification.json", {
        "checked_at": now(),
        "job_id": folder.name,
        "initial_gaps": len(gaps),
        "reused_spreadsheets": len(restored),
        "pending_spreadsheets": pending_sheets,
        "nonspreadsheet_gaps": excluded_media,
        "original_manifest_sha256": checks,
    })

    if pending_sheets:
        _write_json(folder / "missing_spreadsheets.json", pending_sheets)
        output_dir = root / "outputs"
        output_dir.mkdir(parents=True, exist_ok=True)
        day_label = datetime.now(TZ).date().isoformat()
        with (output_dir / f"{day_label}_待补存电子表格.csv").open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.writer(handle)
            writer.writerow(["群名", "消息时间", "文件名", "原消息定位", "缺口原因"])
            for g in pending_sheets:
                writer.writerow([g["group"], g.get("time") or "", g.get("filename") or "", g["source_ref"], g["media"].get("reason") or ""])
        raise MissingSpreadsheetError(
            f"有 {len(pending_sheets)} 份电子表格缺少可读本机缓存，本轮暂停在建档前，等待按原消息补存"
        )

    effective_manifests: dict[str, str] = {}
    if restored:
        for scope, (manifest_path, target) in manifests_by_scope.items():
            eff_path = _build_effective_manifest(root, folder, scope, restored, manifest_path, check_manifest_fn)
            loaded = check_manifest_fn(eff_path, {r["source_id"] for r in target.get("export_results", [])})
            target.clear()
            target.update(loaded)
            effective_manifests[scope] = str(eff_path)
        _write_json(folder / "cache_reuse_verification.json", {
            "checked_at": now(),
            "job_id": folder.name,
            "files": list(restored.values()),
            "reused_count": len(restored),
            "remaining_count": 0,
            "original_manifest_sha256": checks,
            "effective_manifests": effective_manifests,
        })

    counts = Counter(g["media"]["kind"] for g in excluded_media)
    excluded_locators = sorted(f"{g['source_id']}|{g['source_ref']}" for g in excluded_media)
    limitation = ""
    if counts:
        details = "、".join(f"{counts[k]}条{label}" for k, label in KIND_LABELS.items() if counts[k])
        limitation = f"本轮本机缺少{details}缓存，原消息定位已保留，相关内容未参与阶段或售后判断。"
    _write_json(folder / "analysis_exclusion_receipt.json", {
        "checked_at": now(),
        "removed": excluded_locators,
        "limitation": limitation,
    })
    return {
        "excluded_locators": excluded_locators,
        "limitation": limitation,
        "reused_count": len(restored),
        "effective_manifests": effective_manifests,
        "original_manifest_sha256": checks,
    }


def candidate_locators(value) -> set[str]:
    found: set[str] = set()
    if isinstance(value, dict):
        if value.get("source_id") and value.get("source_ref"):
            found.add(f"{value['source_id']}|{value['source_ref']}")
        for child in value.values():
            found |= candidate_locators(child)
    elif isinstance(value, list):
        for child in value:
            found |= candidate_locators(child)
    elif isinstance(value, str):
        found.add(value)
    return found


def compact_previous(previous: dict) -> tuple[dict, dict, dict]:
    """无损压缩历史台账（去重重复 evidence / 省略 null 与派生 priority），降低上下文体积。"""
    compacted = deepcopy(previous or {"production": {"items": []}, "after_sales": {"cases": []}})
    items = compacted.get("production", {}).get("items", [])
    cases = compacted.get("after_sales", {}).get("cases", [])

    removed_reviews = 0
    dedup_owner_ev = 0
    for item in items:
        if item.pop("context_review", None):
            removed_reviews += 1
        item.pop("priority", None)
        item.pop("stage_resolution", None)
        basis = item.get("owner_basis") or {}
        rows = basis.get("evidence") or []
        if rows and all(row in (item.get("evidence") or []) for row in rows):
            dedup_owner_ev += 1
            basis.pop("evidence", None)
    for case in cases:
        case.pop("priority", None)

    before = deepcopy(compacted)
    counts = Counter(
        json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for item in items
        for row in item.get("evidence", [])
    )
    repeated = {key: f"H{idx + 1}" for idx, (key, count) in enumerate(counts.items()) if count > 1}
    shared = {ref: json.loads(key) for key, ref in repeated.items()}
    omitted_nulls = []
    for item in items:
        nulls = [k for k, v in item.items() if v is None]
        omitted_nulls.append(nulls)
        for k in nulls:
            del item[k]
        item["evidence"] = [
            ({"$ref": repeated[k]} if k in repeated else row)
            for row in item.get("evidence", [])
            for k in [json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))]
        ]

    # 回环校验保证仅作无损压缩，不丢失任意既有台账信息
    restored = deepcopy(compacted)
    for item, nulls in zip(restored.get("production", {}).get("items", []), omitted_nulls):
        item.update({k: None for k in nulls})
        item["evidence"] = [
            deepcopy(shared[row["$ref"]]) if isinstance(row, dict) and set(row) == {"$ref"} else row
            for row in item.get("evidence", [])
        ]
    if restored != before:
        raise ValueError("历史台账无损压缩校验失败")

    receipt = {
        "checked_at": now(),
        "omitted_context_review": removed_reviews,
        "deduplicated_owner_basis_evidence": dedup_owner_ev,
        "omitted_null_fields": sum(len(x) for x in omitted_nulls),
        "shared_evidence": len(shared),
        "round_trip_equal": True,
    }
    return compacted, shared, receipt


def export_analysis_chunks(folder: Path, data: dict) -> dict:
    """将完整输入拆分为共享上下文 + 按群消息切片，方便 Antigravity 或外部模型分片读取。"""
    chunks_dir = folder / "analysis_chunks"
    chunks_dir.mkdir(parents=True, exist_ok=True)
    context_data = {k: v for k, v in data.items() if k not in {"production", "after_sales"}}
    context_path = chunks_dir / "context.json"
    _write_json(context_path, context_data)
    group_files: list[dict] = []
    for scope in ("production", "after_sales"):
        for group in data.get(scope, []):
            msgs = group.get("messages") or []
            entry = {
                "scope": scope,
                "source_id": group["source_id"],
                "group": group["group"],
                "status": group.get("status"),
                "message_count": len(msgs),
                "file": None,
            }
            if msgs:
                fname = f"{scope}_{group['source_id']}.json"
                _write_json(chunks_dir / fname, group)
                entry["file"] = fname
            group_files.append(entry)
    index = {"context": "context.json", "groups": group_files}
    index_path = chunks_dir / "index.json"
    _write_json(index_path, index)
    return index
