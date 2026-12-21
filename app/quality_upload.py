"""独立生成标签与质检表。只处理本次上传，不使用看板数据库。"""
from collections import OrderedDict
from io import BytesIO
from pathlib import Path
import re
from secrets import token_urlsafe
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore, Lock
from time import monotonic
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from app.lantern_documents import check_zip_xml_safety, safe_zip
from app.production_documents import KINDS, ProductionWorkbookRenderer, _convert_pdf, _expanded, _sha
from app.production_order_intake import parse_order

UPLOAD_LIMIT = 100_000_000
UPLOAD_CHUNK = 1_000_000
PENDING_UPLOAD_LIMIT = 2 * UPLOAD_LIMIT
XML_LIMIT = 48 * 1024 * 1024
MAX_PRINTABLE = 300
upload_slots = BoundedSemaphore(2)
pdf_slots = BoundedSemaphore(1)
RESULT_TTL = 20 * 60
RESULT_LIMIT = 48 * 1024 * 1024
REVIEWED_TEMPLATES = {
    "fitter": "901a0983dc7656fb355335b941db2404f0874170b023483ff8934f7066272484",
    "product": "d28e748d0fdea09b4e07786a383a1c089a77f53e18c68f7dea7c6afe710bebe7",
}


class QualityUploadRenderer(ProductionWorkbookRenderer):
    def __init__(self, templates, *, public=False):
        super().__init__(templates)
        self.public = public

    def _template(self, kind):
        source = super()._template(kind)
        if _sha(source) != REVIEWED_TEMPLATES[kind]:
            raise ValueError("独立工具的质检模板需要重新核对，请联系管理员。")
        return source

    def _load_inspection_template(self, kind):
        workbook = super()._load_inspection_template(kind)
        if self.public:
            workbook.properties.creator = None
            workbook.properties.lastModifiedBy = None
            workbook.custom_doc_props = type(workbook.custom_doc_props)()
            if kind == "fitter":
                note = workbook.active["A18"]
                if isinstance(note.value, str):
                    note.value = re.sub(r"抽检人员为[^；。\r\n]+", "抽检人员以公司安排为准", note.value)
        return workbook


def validate_quality_source(filename, kinds, size):
    if (not isinstance(filename, str) or len(filename) > 200 or
            Path(filename).suffix.lower() != ".xlsx" or re.search(r'[/\\\x00-\x1f\x7f]', filename)):
        raise ValueError("请选择 .xlsx 格式的生产单。")
    if (not isinstance(kinds, list) or not kinds or any(not isinstance(kind, str) or kind not in KINDS for kind in kinds)
            or len(set(kinds)) != len(kinds)):
        raise ValueError("请选择要生成的资料。")
    if type(size) is not int or not 1 <= size <= UPLOAD_LIMIT:
        raise ValueError("每次可上传一份不超过 100 MB 的生产单。")


def generate_quality_upload(filename, raw, kinds, templates, *, public=False):
    validate_quality_source(filename, kinds, len(raw))
    try:
        with safe_zip(raw) as package:
            check_zip_xml_safety(package, XML_LIMIT)
        order = parse_order(filename, raw)
    except (BadZipFile, KeyError, IndexError, OverflowError, ParseError, NotImplementedError, RuntimeError) as error:
        raise ValueError("无法读取此工作簿，请用 Excel 另存为 .xlsx 后重试。") from error

    if sum(p["quantity"] or 0 for p in order["products"]) > MAX_PRINTABLE:
        raise ValueError(f"一次最多生成 {MAX_PRINTABLE} 份，请将大单分开上传。")
    pieces, warnings = _expanded(order)
    if not pieces:
        raise ValueError("没有可生成的产品。请确认生产单填写了有效的产品数量。")
    warnings = [check["message"] for check in order["checks"]] + warnings
    renderer = QualityUploadRenderer(templates, public=public)
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", Path(filename).stem).strip(" .")[:80] or "生产单"
    files = {}
    for kind in kinds:
        workbook = BytesIO()
        if kind == "labels":
            renderer._labels(order, pieces, workbook)
        else:
            warnings.extend(renderer._inspection(kind, order, pieces, workbook))
        files[kind] = (f"{stem}_{KINDS[kind]}.xlsx", workbook.getvalue())
    return files, list(dict.fromkeys(warnings))


class QualityUploadSessions:
    """大文件分段接收。完整上传前只在进程内暂存。"""

    def __init__(self):
        self.lock = Lock()
        self.entries = {}

    def _expire(self):
        now = monotonic()
        for token, entry in list(self.entries.items()):
            if entry["deadline"] <= now and not entry["processing"]:
                del self.entries[token]

    def _lookup(self, token, origin):
        self._expire()
        entry = self.entries.get(token)
        if not entry or entry["origin"] != origin:
            raise KeyError("上传已过期，请重新选择文件。")
        return entry

    def begin(self, origin, filename, kinds, size):
        validate_quality_source(filename, kinds, size)
        token = token_urlsafe(32)
        with self.lock:
            self._expire()
            pending = [entry for entry in self.entries.values() if entry["result"] is None]
            reserved = sum(entry["size"] for entry in pending)
            if reserved + size > PENDING_UPLOAD_LIMIT or len(pending) >= 8:
                raise BlockingIOError("正在接收其他大文件，请稍后重试。")
            self.entries[token] = {"origin": origin, "filename": filename, "kinds": kinds,
                                   "size": size, "received": BytesIO(), "deadline": monotonic() + RESULT_TTL,
                                   "processing": False, "result": None}
        return token

    def status(self, token, origin):
        with self.lock:
            entry = self._lookup(token, origin)
            received = entry["size"] if entry["received"] is None else entry["received"].tell()
            if entry["result"] is None:
                entry["deadline"] = monotonic() + RESULT_TTL
            return {"received": received, "size": entry["size"],
                    "processing": entry["processing"], "complete": entry["result"] is not None}

    def completed(self, token, origin):
        with self.lock:
            return self._lookup(token, origin)["result"]

    def append(self, token, origin, offset, data):
        with self.lock:
            entry = self._lookup(token, origin)
            if entry["processing"] or entry["result"] is not None:
                raise ValueError("上传已结束，请取得生成结果或重新上传。")
            stream = entry["received"]
            received = stream.tell()
            if offset == received and len(data) == min(UPLOAD_CHUNK, entry["size"] - offset) and data:
                stream.write(data)
            elif data and offset < received and offset + len(data) <= received:
                # 上一段收到但响应丢失时，允许重发相同的字节。
                stream.seek(offset)
                equal = stream.read(len(data)) == data
                stream.seek(received)
                if not equal:
                    raise ValueError("上传分段与已收到的内容不一致，请重新上传。")
            else:
                raise ValueError("上传分段不完整，请重新上传。")
            entry["deadline"] = monotonic() + RESULT_TTL
            return stream.tell()

    def finish(self, token, origin):
        """认领生成操作；已完成时返回 None，由调用者取回原结果。"""
        with self.lock:
            entry = self._lookup(token, origin)
            if entry["result"] is not None:
                return None
            if entry["processing"]:
                raise BlockingIOError("正在生成这份生产单，请稍后取得结果。")
            if entry["received"].tell() != entry["size"]:
                raise ValueError("上传尚未完成，请重新上传。")
            entry["processing"] = True
            return entry["filename"], entry["received"].getvalue(), entry["kinds"]

    def complete(self, token, origin, result):
        with self.lock:
            entry = self._lookup(token, origin)
            entry["result"] = result
            entry["processing"] = False
            entry["received"] = None
            entry["deadline"] = monotonic() + RESULT_TTL
            completed = [key for key, value in self.entries.items()
                         if key != token and value["result"] is not None]
            for old in completed[:max(0, len(completed) - 23)]:
                del self.entries[old]

    def failed(self, token, origin):
        with self.lock:
            entry = self._lookup(token, origin)
            entry["processing"] = False
            entry["deadline"] = monotonic() + RESULT_TTL


class QualityUploadResults:
    """暂存本次生成的工作簿，随机凭据用于取件，不写入业务数据。"""

    def __init__(self):
        self.entries = OrderedDict()
        self.lock = Lock()
        self.size = 0

    def _remove(self, token):
        _, _, _, size = self.entries.pop(token)
        self.size -= size

    def _expire(self):
        now = monotonic()
        for token, (deadline, _, _, _) in list(self.entries.items()):
            if deadline <= now:
                self._remove(token)

    def put(self, origin, files):
        size = sum(len(data) for _, data in files.values())
        if size > RESULT_LIMIT:
            raise ValueError("生成的文件过大，请分批生成。")
        token = token_urlsafe(32)
        with self.lock:
            self._expire()
            while self.size + size > RESULT_LIMIT or len(self.entries) >= 24:
                self._remove(next(iter(self.entries)))
            workbooks = {(kind, "xlsx"): file for kind, file in files.items()}
            self.entries[token] = (monotonic() + RESULT_TTL, origin, workbooks, size)
            self.size += size
        return token

    def get(self, token, origin, kind, format="xlsx"):
        with self.lock:
            self._expire()
            entry = self.entries.get(token)
            return entry[2].get((kind, format)) if entry and entry[1] == origin else None

    def save_pdf(self, token, origin, kind, pdf, pages):
        with self.lock:
            self._expire()
            entry = self.entries.get(token)
            if not entry or entry[1] != origin or entry[3] + len(pdf) > RESULT_LIMIT:
                return False
            while self.size + len(pdf) > RESULT_LIMIT:
                oldest_other = next(key for key in self.entries if key != token)
                self._remove(oldest_other)
            deadline, _, files, size = entry
            files[(kind, "pdf")] = (pdf, pages)
            self.entries[token] = (deadline, origin, files, size + len(pdf))
            self.size += len(pdf)
            return True


def quality_pdf(workbook):
    with TemporaryDirectory(prefix="quality-preview-") as directory:
        source = Path(directory) / "quality.xlsx"
        destination = source.with_suffix(".pdf")
        source.write_bytes(workbook)
        pages = _convert_pdf(source, destination, timeout=85)
        return destination.read_bytes(), pages
