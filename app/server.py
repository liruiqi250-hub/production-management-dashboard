"""内网生产看板：会话账号、只读AI令牌、报表和静态网页。"""
from __future__ import annotations

import argparse
from collections import deque
import gzip
import hashlib
import hmac
import ipaddress
import json
import os
import re
import socket
import sys
import threading
from datetime import datetime
from io import BytesIO
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qs, quote, unquote, urlparse

from app import __version__
from app.store import ConflictError, Store, TZ
from app.dingtalk_login import HANDOFF_COOKIE, HANDOFF_COOKIE_CLEAR, HANDOFF_SECONDS
from app.permissions import permission_profile, ItemPermissionError
from app.quality_upload import (QualityUploadResults, QualityUploadSessions, UPLOAD_CHUNK, UPLOAD_LIMIT,
                                generate_quality_upload, pdf_slots, quality_pdf, upload_slots)

ROOT = Path(__file__).resolve().parents[1]
COOKIE = "dino_session"
JSON_GZIP_MIN_BYTES = 8192


def accepts_gzip(value):
    """仅选择客户端允许的 gzip；显式 gzip;q=0 优先于通配符。"""
    qualities = {}
    for entry in value.split(","):
        coding, *parameters = [part.strip().lower() for part in entry.split(";")]
        if coding not in {"gzip", "*"}:
            continue
        weights = [part.split("=", 1)[1].strip() for part in parameters
                   if part.split("=", 1)[0].strip() == "q" and "=" in part]
        weight = weights[0] if len(weights) == 1 else "1" if not weights else "invalid"
        quality = float(weight) if re.fullmatch(r"(?:0(?:\.\d{0,3})?|1(?:\.0{0,3})?)", weight) else 0
        qualities[coding] = quality
    return qualities.get("gzip", qualities.get("*", 0)) > 0


def quality_event(stage, started, size, outcome):
    """只记录阶段、大小和耗时，不记录生产单内容或取件凭据。"""
    elapsed = round((monotonic() - started) * 1000)
    print(f"quality stage={stage} bytes={size} elapsed_ms={elapsed} outcome={outcome}",
          file=sys.stderr, flush=True)


def local_private_ipv4s():
    """枚举本机当前生效的私网IPv4地址，用于适应内网DHCP变化而不放开外域Host。"""
    found = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = info[4][0]
            parsed = ipaddress.ip_address(addr)
            if parsed.is_private and not parsed.is_loopback and addr not in found:
                found.append(addr)
    except OSError:
        pass
    return tuple(found)


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, store, lan_ip, *, desktop_worker=False):
        self.store = store
        self.desktop_worker = desktop_worker
        from app.after_sales import AfterSales
        from app.jobs import Jobs
        from app.production import Production
        self.after_sales = AfterSales(store)
        self.production = Production(store)
        from app.production_order_intake import ProductionOrderIntake
        from app.production_documents import ProductionDocuments
        self.production_intake = ProductionOrderIntake(store)
        self.production_documents = ProductionDocuments(store)
        self.quality_upload_results = QualityUploadResults()
        self.quality_upload_sessions = QualityUploadSessions()
        from app.production_printing import ProductionPrinting
        if desktop_worker:
            from app.desktop_worker import DesktopWorkerClient
            self.jobs = DesktopWorkerClient(store.workspace)
            self.production_printing = ProductionPrinting(
                store, self.production_documents, status_provider=self.jobs.printing_status)
        else:
            self.jobs = Jobs(store.workspace)
            self.production_printing = ProductionPrinting(store, self.production_documents)
        self.production_documents.protected_output_ids = self.production_printing.active_output_ids
        from app.remote_access import RemoteGateway
        self.gateway = RemoteGateway(store)
        from app.dingtalk_login import DingTalkLogin
        self.dingtalk = DingTalkLogin(store, public_origin=self.gateway.origin)
        self.lan_ip = lan_ip
        self.network = ipaddress.ip_network(lan_ip + "/24", strict=False)
        self._wildcard_bind = address[0] in {"0.0.0.0", "::", ""}
        self._lan_ips_cache = (0.0, ())
        self._lan_ips_lock = threading.Lock()
        self._oauth_hits = {}
        self._oauth_lock = threading.Lock()
        self._snapshot_cache_lock = threading.RLock()
        self._snapshot_epoch = 0
        self._snapshot_cache = {}
        super().__init__(address, Handler)
        self.allowed_hosts = {f"127.0.0.1:{self.server_port}", f"localhost:{self.server_port}", f"{lan_ip}:{self.server_port}"}
        self.production_printing.start()
        self.production_documents.start_maintenance()

    def active_hosts_and_networks(self):
        hosts = set(self.allowed_hosts)
        networks = [self.network]
        if not self._wildcard_bind:
            return hosts, networks
        now_tick = monotonic()
        with self._lan_ips_lock:
            cached_at, ips = self._lan_ips_cache
            if now_tick - cached_at >= 10.0:
                ips = local_private_ipv4s()
                self._lan_ips_cache = (now_tick, ips)
        for ip in ips:
            hosts.add(f"{ip}:{self.server_port}")
            net = ipaddress.ip_network(f"{ip}/24", strict=False)
            if net not in networks:
                networks.append(net)
        return hosts, networks

    def allow_oauth_start(self, client_key, limit=25, window=60.0):
        now_tick = monotonic()
        with self._oauth_lock:
            if len(self._oauth_hits) > 512:
                stale = [k for k, q in self._oauth_hits.items() if not q or now_tick - q[-1] > window]
                for k in stale:
                    del self._oauth_hits[k]
            hits = self._oauth_hits.setdefault(client_key, deque())
            while hits and now_tick - hits[0] > window:
                hits.popleft()
            if len(hits) >= limit:
                return False
            hits.append(now_tick)
            return True

    def bump_snapshot_epoch(self):
        with self._snapshot_cache_lock:
            self._snapshot_epoch += 1
            self._snapshot_cache.clear()

    def snapshot_version_key(self):
        def stat_sig(path):
            try:
                st = os.stat(path)
                return (st.st_mtime_ns, st.st_size)
            except OSError:
                return (0, 0)

        db_path = self.store.path
        private_dir = self.store.workspace / "private"
        db_sig = None
        try:
            with self.store.connect() as conn:
                snap_row = conn.execute("SELECT value_json FROM metadata WHERE key='snapshot'").fetchone()
                audit_max = conn.execute("SELECT coalesce(max(id),0) FROM audit").fetchone()[0]
                as_sig = conn.execute("SELECT count(*), coalesce(sum(length(base_json)+length(override_json)),0) FROM after_sales").fetchone()
                db_sig = (audit_max, len(snap_row[0]) if snap_row else 0, snap_row[0][-64:] if snap_row else "", tuple(as_sig) if as_sig else ())
        except Exception:
            db_sig = None
        with self._snapshot_cache_lock:
            epoch = self._snapshot_epoch
        return (
            epoch,
            datetime.now(TZ).strftime("%Y-%m-%d %H:%M"),
            stat_sig(db_path),
            stat_sig(str(db_path) + "-wal"),
            stat_sig(private_dir / "work_completions.json"),
            stat_sig(private_dir / "office_staff.json"),
            stat_sig(private_dir / "stage_closures_V0.2.0.json"),
            db_sig,
        )

    def cached_snapshot_payload(self, kind, builder):
        version_key = self.snapshot_version_key()
        with self._snapshot_cache_lock:
            entry = self._snapshot_cache.get(kind)
            if entry and entry["version_key"] == version_key:
                return entry
        data = builder()
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        zipped = gzip.compress(raw, compresslevel=5, mtime=0) if len(raw) >= JSON_GZIP_MIN_BYTES else None
        if zipped is not None and len(zipped) >= len(raw):
            zipped = None
        etag = '"' + hashlib.sha256(raw).hexdigest()[:16] + '"'
        entry = {"version_key": version_key, "data": data, "raw": raw, "gzip": zipped, "etag": etag}
        with self._snapshot_cache_lock:
            if self.snapshot_version_key() == version_key:
                if len(self._snapshot_cache) > 8:
                    self._snapshot_cache.clear()
                self._snapshot_cache[kind] = entry
        return entry

    def server_close(self):
        try:
            if hasattr(self, "production_printing"):
                self.production_printing.stop()
            if hasattr(self, "production_documents"):
                self.production_documents.stop_maintenance()
        finally:
            super().server_close()


class Handler(BaseHTTPRequestHandler):
    server_version = "DinoProduction/" + __version__

    def log_message(self, *_):
        pass

    def common_headers(self, content_type, *, private_preview=False):
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer" if private_preview else "same-origin")
        policy = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; object-src 'none'; frame-ancestors 'self'; base-uri 'self'; form-action 'self'"
        self.send_header("Content-Security-Policy", policy)
        if self.gateway_origin():
            self.send_header("Strict-Transport-Security", "max-age=15552000")

    def gateway_origin(self):
        gateway = getattr(self.server, 'gateway', None)
        return gateway.verify(self.client_address[0], self.headers) if gateway else None

    def cookie_header(self, value):
        return value + "; Secure" if self.gateway_origin() else value

    def cached_json(self, kind, builder):
        entry = self.server.cached_snapshot_payload(kind, builder)
        etag = entry["etag"]
        validators = [item.strip().lstrip("W/") for item in (self.headers.get("If-None-Match") or "").split(",") if item.strip()]
        if "*" in validators or etag in validators:
            self.send_response(304)
            self.common_headers("application/json; charset=utf-8")
            self.send_header("Vary", "Accept-Encoding")
            self.send_header("ETag", etag)
            self.end_headers()
            return
        use_gzip = entry["gzip"] is not None and accepts_gzip(self.headers.get("Accept-Encoding", ""))
        body = entry["gzip"] if use_gzip else entry["raw"]
        self.send_response(200)
        self.common_headers("application/json; charset=utf-8")
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("ETag", etag)
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def json(self, data, status=200, headers=None):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        compressed = False
        # 在进入 VPC 隧道前压缩大资料；边缘压缩无法节省来源上传流量。
        if len(body) >= JSON_GZIP_MIN_BYTES and accepts_gzip(self.headers.get("Accept-Encoding", "")):
            zipped = gzip.compress(body, compresslevel=5, mtime=0)
            if len(zipped) < len(body):
                body, compressed = zipped, True
        self.send_response(status)
        self.common_headers("application/json; charset=utf-8")
        self.send_header("Vary", "Accept-Encoding")
        if compressed:
            self.send_header("Content-Encoding", "gzip")
        for key, value in (headers or {}).items():
            for item in value if isinstance(value, list) else [value]:
                self.send_header(key, self.cookie_header(item) if key.lower() == "set-cookie" else item)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def cookie_value(self, name):
        try:
            cookies = SimpleCookie()
            cookies.load(self.headers.get("Cookie", ""))
            return cookies[name].value if name in cookies else ""
        except Exception:
            return ""

    def document_file(self, target, filename, mime, *, inline=False):
        body = target.read_bytes()
        self.send_response(200)
        self.common_headers(mime)
        disposition = "inline" if inline else "attachment"
        suffix = Path(filename).suffix
        ascii_filename = "production-document" + (suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,10}", suffix) else "")
        self.send_header("Content-Disposition", f'{disposition}; filename="{ascii_filename}"; filename*=UTF-8\'\'' + quote(filename, safe=""))
        self.send_header("Content-Length", str(len(body)))
        # 下载客户端兼容：此文件响应明确结束连接，不改全局 HTTP 协议。
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def auth_redirect(self, location, cookies=()):
        self.send_response(303)
        self.common_headers("text/plain; charset=utf-8")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Location", location)
        for cookie in cookies:
            self.send_header("Set-Cookie", self.cookie_header(cookie))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _hosts_and_networks(self):
        resolver = getattr(self.server, "active_hosts_and_networks", None)
        if resolver:
            return resolver()
        return self.server.allowed_hosts, [self.server.network]

    def _allow_oauth_start(self):
        limiter = getattr(self.server, "allow_oauth_start", None)
        return limiter(self.rate_limit_key()) if limiter else True

    def access(self):
        try:
            client = ipaddress.ip_address(self.client_address[0])
            client = getattr(client, "ipv4_mapped", None) or client
        except ValueError:
            return False
        if self.headers.get('X-Dino-Gateway-Key') or self.headers.get('X-Dino-Public-Origin'):
            if not self.gateway_origin():
                return False
        hosts, networks = self._hosts_and_networks()
        return (client.is_loopback or any(client in net for net in networks)) and self.headers.get("Host", "") in hosts

    def rate_limit_key(self):
        if self.gateway_origin():
            forwarded = (self.headers.get("CF-Connecting-IP") or "").strip()
            if forwarded:
                return "gw:" + forwarded
        return self.client_address[0]

    def identity(self):
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return self.server.store.authenticate(auth[7:], api=True, dingtalk=True)
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
        except Exception:
            return None
        token = cookies.get(COOKIE)
        self.session_token = token.value if token else ""
        return self.server.dingtalk.authenticate_session(self.session_token) if token else None

    def require(self, write=False, admin=False, allow_password_change=False):
        user = self.identity()
        if not user:
            self.json({"error": "请先登录，或提供有效的个人只读令牌"}, 401)
            return None
        if user["must_change_password"] and not allow_password_change:
            self.json({"error": "请先修改本人初始密码，再进入看板", "code": "password_change_required"}, 403)
            return None
        if write:
            if user["auth_type"] != "session":
                self.json({"error": "只读令牌仅可读取，不能修改数据"}, 403)
                return None
            if not self.valid_origin() or not hmac.compare_digest(self.headers.get("X-CSRF-Token", ""), user["csrf"]):
                self.json({"error": "请求验证失败，请重新登录"}, 403)
                return None
        if admin and user["role"] != "admin":
            self.json({"error": "只有李睿琪管理账号可以执行此操作"}, 403)
            return None
        return user

    def valid_origin(self):
        origin = self.headers.get("Origin")
        remote = self.gateway_origin()
        if remote:
            return origin == remote
        hosts, _ = self._hosts_and_networks()
        return not origin or origin in {"http://" + h for h in hosts}

    def body(self):
        media_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            raise ValueError("请求需使用JSON格式")
        length = self.headers.get("Content-Length", "").strip()
        if not re.fullmatch(r"[1-9][0-9]{0,6}", length):
            raise ValueError("请求大小无效")
        size = int(length)
        if size <= 0 or size > 1024 * 1024:
            raise ValueError("请求大小无效")
        self.connection.settimeout(20)
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise ValueError("请求内容未完整传输")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("请求需为JSON对象")
        return value

    def do_GET(self):
        if not self.access():
            return self.json({"error": "仅允许本机及已配置的公司内网访问"}, 403)
        parsed = urlparse(self.path)
        path = parsed.path
        preview_match = re.fullmatch(r"/api/tools/quality-preview/([A-Za-z0-9_-]{43})/(labels|fitter|product)/([1-9][0-9]{0,3})\.png", path)
        print_match = re.fullmatch(r"/tools/quality-print/([A-Za-z0-9_-]{43})/(labels|fitter|product)", path)
        if preview_match or print_match:
            return self.quality_preview(preview_match, print_match, parse_qs(parsed.query))
        tool_assets = {
            "/tools/quality-labels": "quality-upload.html",
            "/tools/quality-labels/": "quality-upload.html",
            "/quality-upload.js": "quality-upload.js",
            "/quality-upload-package.js": "quality-upload-package.js",
            "/quality-upload.css": "quality-upload.css",
            "/document-print-range.js": "document-print-range.js",
        }
        if path in tool_assets:
            file = ROOT / "web" / tool_assets[path]
            body = file.read_bytes()
            mime = {".html": "text/html", ".js": "text/javascript", ".css": "text/css"}[file.suffix]
            self.send_response(200)
            self.common_headers(mime + "; charset=utf-8", private_preview=file.suffix == ".html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        if path == "/health":
            return self.json({"status": "ready", "version": __version__,
                              "workspace_id": getattr(self.server, "workspace_id", ""),
                              "desktop_worker": self.server.desktop_worker})
        if path == "/api/auth/dingtalk":
            user = self.identity()
            info = self.server.dingtalk.status(self.cookie_value("dino_ding_binding"), user["username"] if user else None)
            info["oauth_handoff"] = self.server.dingtalk.consume_oauth_handoff(
                self.cookie_value(HANDOFF_COOKIE), session=self.cookie_value(COOKIE), pending=self.cookie_value("dino_ding_binding"))
            if info['enabled'] and self.gateway_origin():
                info['login_url'] = self.gateway_origin() + '/auth/dingtalk/start'
            return self.json(info, headers={"Set-Cookie": HANDOFF_COOKIE_CLEAR})
        if path == "/api/auth/dingtalk/workbench/start":
            if not self._allow_oauth_start():
                return self.json({"error": "登录请求过于频繁，请1分钟后重试"}, 429, headers={"Retry-After": "60", "Set-Cookie": HANDOFF_COOKIE_CLEAR})
            from app.dingtalk_login import LoginError
            try:
                self.server.dingtalk.cancel_pending(self.cookie_value("dino_ding_binding"))
                public, cookie = self.server.dingtalk.workbench_start()
                return self.json(public, headers={"Set-Cookie": ["dino_ding_workbench=" + cookie + "; Path=/api/auth/dingtalk/workbench; HttpOnly; SameSite=Strict; Max-Age=300",
                                                               "dino_ding_binding=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0", HANDOFF_COOKIE_CLEAR]})
            except LoginError:
                return self.json({"error": "钉钉工作台暂不可用，请重试钉钉授权登录"}, 400, headers={"Set-Cookie": HANDOFF_COOKIE_CLEAR})
        if path == "/auth/dingtalk/start":
            if not self._allow_oauth_start():
                return self.auth_redirect("/?dingtalk=rate_limited", [HANDOFF_COOKIE_CLEAR])
            from app.dingtalk_login import LoginError
            ding = self.server.dingtalk
            if not ding.enabled:
                return self.auth_redirect("/?dingtalk=disabled", [HANDOFF_COOKIE_CLEAR])
            target_origin = self.gateway_origin() or ding.origin
            actual_origin = self.gateway_origin() or 'http://' + self.headers.get('Host','')
            if actual_origin != target_origin:
                return self.auth_redirect(target_origin + path, [HANDOFF_COOKIE_CLEAR])
            try:
                ding.cancel_pending(self.cookie_value("dino_ding_binding"))
                target, cookie = ding.start(public=bool(self.gateway_origin()))
                return self.auth_redirect(target, [f"dino_ding_oauth={cookie}; Path=/auth/dingtalk; HttpOnly; SameSite=Lax; Max-Age=600",
                                                  "dino_ding_binding=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0", HANDOFF_COOKIE_CLEAR])
            except LoginError:
                return self.auth_redirect("/?dingtalk=failed", [HANDOFF_COOKIE_CLEAR])
        if path == "/auth/dingtalk/callback":
            from app.dingtalk_login import LoginError
            cookies = ["dino_ding_oauth=; Path=/auth/dingtalk; HttpOnly; SameSite=Lax; Max-Age=0"]
            try:
                query = parse_qs(parsed.query, max_num_fields=12)
                if any(len(query.get(key, [])) != 1 for key in ("state", "authCode")) or "error" in query:
                    raise LoginError("授权未完成")
                result = self.server.dingtalk.callback(query["state"][0], self.cookie_value("dino_ding_oauth"), query["authCode"][0])
                if "pending" in result:
                    cookies.append(f"{COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0")
                    cookies.append(f"dino_ding_binding={result['pending']}; Path=/; HttpOnly; SameSite=Strict; Max-Age=600")
                    ticket = self.server.dingtalk.issue_oauth_handoff("binding", result["pending"])
                    cookies.append(f"{HANDOFF_COOKIE}={ticket}; Path=/; HttpOnly; SameSite=Strict; Max-Age={HANDOFF_SECONDS}")
                    return self.auth_redirect("/?dingtalk=bind", cookies)
                token = result["session"]["token"]
                cookies.extend([f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=43200",
                                "dino_ding_binding=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"])
                ticket = self.server.dingtalk.issue_oauth_handoff("session", token)
                cookies.append(f"{HANDOFF_COOKIE}={ticket}; Path=/; HttpOnly; SameSite=Strict; Max-Age={HANDOFF_SECONDS}")
                return self.auth_redirect("/?dingtalk=ok", cookies)
            except (LoginError, ValueError) as error:
                self.server.dingtalk.record_failure(error)
                cookies.append(HANDOFF_COOKIE_CLEAR)
                return self.auth_redirect("/?dingtalk=failed", cookies)
        if path == "/vendor/dingtalk-workbench.js":
            target = ROOT / "web/vendor/dingtalk-workbench.js"
            if not target.is_file():
                return self.json({"error": "钉钉组件尚未安装完整"}, 503)
            body = target.read_bytes()
            self.send_response(200)
            self.common_headers("text/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        if path in {"/", "/index.html", "/quality-labels", "/quality-labels/", "/after-sales", "/after-sales/", "/app.js", "/drafts.js", "/draft-forms.js", "/production.js", "/production-documents.js", "/document-print.js", "/document-print.css", "/styles.css"}:
            name = "index.html" if path.rstrip("/") in {"", "/quality-labels", "/after-sales"} else path.lstrip("/")
            target = ROOT / "web" / name
            if not target.is_file():
                return self.json({"error": "页面文件未就绪"}, 503)
            body = target.read_bytes()
            self.send_response(200)
            self.common_headers("text/html; charset=utf-8" if name == "index.html" else "text/css; charset=utf-8" if name.endswith(".css") else "text/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        user = self.require(allow_password_change=path in {"/api/me", "/api/bootstrap"})
        if not user:
            return
        def build_full_dashboard():
            snapshot = self.server.store.snapshot()
            snapshot["after_sales"] = self.server.after_sales.snapshot()
            return snapshot

        def slim_dashboard_items(items):
            lite_items = []
            for item in items:
                slim = {k: v for k, v in item.items() if k not in {"evidence", "context_review", "stage_resolution"}}
                slim["evidence"] = []
                slim["evidence_count"] = len(item.get("evidence") or [])
                slim["lite"] = True
                basis = item.get("owner_basis")
                if isinstance(basis, dict):
                    slim["owner_basis"] = {"label": basis.get("label")}
                lite_items.append(slim)
            return lite_items

        def slim_after_sales(after_sales):
            if not isinstance(after_sales, dict):
                return after_sales
            slim_cases = []
            for case in after_sales.get("cases") or []:
                c = dict(case)
                if isinstance(c.get("evidence"), list):
                    c["evidence"] = [{"source_id": e.get("source_id", ""), "source_ref": e.get("source_ref", "")} for e in c["evidence"] if isinstance(e, dict)]
                slim_cases.append(c)
            return {**after_sales, "cases": slim_cases}

        def build_lite_dashboard():
            full = self.server.cached_snapshot_payload("dashboard_full", build_full_dashboard)["data"]
            all_items = full.get("items", [])
            return {
                **full,
                "items": slim_dashboard_items(all_items),
                "after_sales": slim_after_sales(full.get("after_sales")),
                "stats": {
                    "total": len(all_items),
                    "closed": sum(1 for i in all_items if i.get("status") == "已解决"),
                    "confirmed": sum(1 for i in all_items if i.get("stage_confirmation")),
                    "has_manual": any(i.get("source_id") == "manual" for i in all_items),
                },
                "partial_history": False,
            }

        if path == "/api/bootstrap":
            public_user = {k: v for k, v in user.items() if k not in {"csrf", "auth_type"}}
            public_user["permissions"] = permission_profile(user, self.server.store.workspace)
            profile = {"user": public_user, "csrf": user["csrf"], "version": __version__,
                       "lan_url": self.gateway_origin() or f"http://{self.server.lan_ip}:{self.server.server_port}"}
            if user["must_change_password"]:
                return self.json({"me": profile})

            def build_bootstrap_bundle():
                lite = self.server.cached_snapshot_payload("dashboard_lite", build_lite_dashboard)["data"]
                prod = self.server.cached_snapshot_payload("production", lambda: self.server.production.snapshot(include_search=True))["data"]
                linked_ids = {
                    link.get("item_id")
                    for order in prod.get("orders") or []
                    for piece in order.get("pieces") or []
                    for link in piece.get("links") or []
                    if link.get("item_type") == "production"
                }
                all_lite = lite.get("items") or []
                latest_date = max(((i.get("last_seen") or "")[:10] for i in all_lite), default="")
                cutoff = ""
                if len(latest_date) == 10:
                    from datetime import date, timedelta
                    try:
                        cutoff = (date.fromisoformat(latest_date) - timedelta(days=7)).isoformat()
                    except ValueError:
                        cutoff = ""
                hot_items = [
                    i for i in all_lite
                    if i.get("status") != "已解决"
                    or i.get("id") in linked_ids
                    or (cutoff and (i.get("last_seen") or "")[:10] >= cutoff)
                    or (cutoff and ((i.get("stage_confirmation") or {}).get("time") or "")[:10] >= cutoff)
                    or (cutoff and ((i.get("work_completion") or {}).get("time") or "")[:10] >= cutoff)
                ]
                hot_dashboard = {
                    **lite,
                    "items": hot_items,
                    "partial_history": len(hot_items) < len(all_lite),
                }
                return {"dashboard": hot_dashboard, "production": prod}

            bundle = self.server.cached_snapshot_payload("bootstrap_bundle", build_bootstrap_bundle)["data"]
            return self.json({"me": profile, "dashboard": bundle["dashboard"], "production": bundle["production"]})
        if path == "/api/me":
            public_user = {k: v for k, v in user.items() if k not in {"csrf", "auth_type"}}
            public_user['permissions'] = permission_profile(user, self.server.store.workspace)
            profile = {"user": public_user, "csrf": user["csrf"], "version": __version__,
                       "lan_url": self.gateway_origin() or f"http://{self.server.lan_ip}:{self.server.server_port}"}
            if not user['must_change_password'] and parse_qs(parsed.query).get('summary') == ['1']:
                summary = self.server.store.pending_summary(public_user['permissions']['office_name'])
                if summary is not None:
                    profile['summary'] = summary
            return self.json(profile)
        if path in {"/api/dashboard", "/api/v1/overview", "/api/v1/items"}:
            if path == "/api/v1/items":
                snapshot = self.server.cached_snapshot_payload("dashboard_full", build_full_dashboard)["data"]
                return self.json({"items": snapshot["items"], "office_staff": snapshot.get("office_staff", []), "period": snapshot.get("period"), "generated_at": snapshot.get("generated_at")})
            if path == "/api/dashboard" and self.headers.get("X-Dashboard-View", "").strip().lower() == "lite":
                return self.cached_json("dashboard_lite", build_lite_dashboard)
            return self.cached_json("dashboard_full", build_full_dashboard)
        if path.startswith("/api/items/"):
            item_id = unquote(path[len("/api/items/"):])
            snapshot = self.server.store.snapshot()
            item = next((candidate for candidate in snapshot.get("items", []) if candidate.get("id") == item_id), None)
            if not item:
                return self.json({"error": "事项不存在"}, 404)
            return self.json({"item": item})
        if path in {"/api/after-sales", "/api/v1/after-sales"}:
            return self.json(self.server.after_sales.snapshot())
        if path in {"/api/production", "/api/v1/production"}:
            return self.cached_json("production", lambda: self.server.production.snapshot(include_search=True))
        if path == "/api/production/printing":
            return self.json(self.server.production_printing.status())
        print_job_match = re.fullmatch(r"/api/production/print-jobs/([a-f0-9]{32})", path)
        if print_job_match:
            try:
                return self.json(self.server.production_printing.get(print_job_match.group(1), user))
            except PermissionError as exc:
                return self.json({"error": str(exc)}, 403)
            except (KeyError, ValueError) as exc:
                return self.json({"error": str(exc)}, 404)
        document_match = re.fullmatch(r"/api/production/orders/([^/]+)/documents", path)
        if document_match:
            try:
                order_id = unquote(document_match.group(1))
                with self.server.store.connect() as connection:
                    if not connection.execute("SELECT 1 FROM production_orders WHERE id=?", (order_id,)).fetchone():
                        return self.json({"error": "生产单不存在"}, 404)
                detail = self.server.production_intake.details(order_id)
                detail.update(self.server.production_documents.status(order_id))
                return self.json(detail)
            except ValueError as exc:
                return self.json({"error": str(exc)}, 400)
        file_match = re.fullmatch(r"/api/production/document-files/([^/]+)", path)
        page_match = re.fullmatch(r"/api/production/document-files/([^/]+)/pages/([1-9]\d*)\.png", path)
        print_match = re.fullmatch(r"/api/production/document-files/([^/]+)/print", path)
        if file_match or page_match or print_match:
            from app.production_documents import ArtifactsExpired
            try:
                query = parse_qs(parsed.query)
                output_id = unquote((file_match or page_match or print_match).group(1))
                with self.server.production_documents.hold(output_id):
                    if page_match:
                        page = int(page_match.group(2))
                        if query.get("quality", [""])[0] == "print":
                            target = self.server.production_documents.preview_page(output_id, page, print_quality=True)
                        else:
                            target = self.server.production_documents.preview_page(output_id, page)
                        return self.document_file(target, f"preview-{page}.png", "image/png", inline=True)
                    if print_match:
                        from app.production_print_views import render_print_page
                        target, _, _ = self.server.production_documents.file(output_id, "pdf")
                        body = render_print_page(self.server.production_documents._get(output_id), target, query.get("pages", [""])[0])
                        self.send_response(200)
                        self.common_headers("text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        return self.wfile.write(body)
                    target, filename, mime = self.server.production_documents.file(output_id, query.get("format", ["xlsx"])[0])
                    return self.document_file(target, filename, mime, inline=query.get("inline", [""])[0] == "1")
            except ArtifactsExpired as exc:
                return self.json({"error": str(exc), "code": exc.code}, 410)
            except (ValueError, KeyError, FileNotFoundError) as exc:
                return self.json({"error": str(exc)}, 404)
            except RuntimeError as exc:
                return self.json({"error": str(exc)}, 503)
        if path == "/api/jobs/current":
            return self.json(self.server.jobs.status())
        if path == "/api/users":
            if user["role"] != "admin":
                return self.json({"error": "仅李睿琪可以管理授权账号"}, 403)
            users = self.server.store.users()
            bound = self.server.dingtalk.bound_members()
            return self.json({"users": [dict(member, bound=member["username"] in bound) for member in users]})
        if path == "/api/tokens":
            if user["auth_type"] == "api":
                return self.json({"error": "请在网页登录后管理令牌"}, 403)
            return self.json({"tokens": self.server.store.api_tokens(user["username"])})
        if path == '/api/notification-report':
            from app.notification_cards import load_report
            from app.reports import render_report_brief_html
            from app.pdf_export import render_report_pdf
            try:
                report = load_report(self.server.store, parse_qs(parsed.query).get('id', [''])[0])
                body = render_report_pdf(render_report_brief_html(report), ROOT)
            except ValueError as error:
                return self.json({'error': str(error)}, 404)
            except RuntimeError as error:
                return self.json({'error': str(error)}, 503)
            self.send_response(200)
            self.send_header('Content-Type', 'application/pdf')
            self.send_header('Content-Disposition', 'attachment; filename="production_daily.pdf"')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', "default-src 'none'")
            if self.gateway_origin():
                self.send_header('Strict-Transport-Security', 'max-age=15552000')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        if path in {"/api/reports", "/api/v1/reports"}:
            try:
                from app.reports import build_report, render_report_csv, render_report_html, render_report_brief_html
                query = parse_qs(parsed.query)
                kind = query.get("kind", ["daily"])[0]
                end = query.get("end", [""])[0]
                fmt = query.get("format", ["html"])[0]
                view = query.get("view", ["report"])[0]
                if view not in {"report", "completed"} or (view == "completed" and kind != "daily"):
                    raise ValueError("导出视图无效")
                if fmt not in {"html", "csv", "json", "pdf"}:
                    raise ValueError("导出格式无效")
                snapshot = self.server.store.snapshot()
                snapshot["after_sales"] = self.server.after_sales.snapshot()
                report = build_report(snapshot, kind, end)
                report["version"] = __version__
                if fmt == "json":
                    return self.json(report)
                if fmt == "pdf":
                    from app.pdf_export import render_report_pdf
                    body = render_report_pdf(render_report_brief_html(report, completed_only=view == "completed"), ROOT)
                else:
                    content = render_report_csv(report, completed_only=view == "completed") if fmt == "csv" else (render_report_brief_html(report, completed_only=True) if view == "completed" else render_report_html(report))
                    body = content.encode("utf-8-sig" if fmt == "csv" else "utf-8")
                filename = f"生产管理_{'当日完成' if view == 'completed' else ('日报' if kind == 'daily' else '周报')}_{end}_V{__version__}.{fmt}"
                self.send_response(200)
                # 离线报表有自包含打印样式，作为下载附件交付。
                self.send_header("Content-Type", {"csv": "text/csv; charset=utf-8", "pdf": "application/pdf", "html": "text/html; charset=utf-8"}[fmt])
                ascii_filename = f"production_{'completed' if view == 'completed' else kind}_{end}_V{__version__}.{fmt}"
                self.send_header("Content-Disposition", f'attachment; filename="{ascii_filename}"; filename*=UTF-8\'\'' + quote(filename))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                if fmt == "html":
                    self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; object-src 'none'; base-uri 'none'")
                elif fmt == "pdf":
                    self.send_header("Content-Security-Policy", "default-src 'none'")
                if self.gateway_origin():
                    self.send_header("Strict-Transport-Security", "max-age=15552000")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
            except (ValueError, KeyError) as exc:
                return self.json({"error": str(exc)}, 400)
            except RuntimeError as exc:
                return self.json({"error": str(exc)}, 503)
        return self.json({"error": "接口不存在"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/tools/quality-upload":
            return self.quality_upload()
        if path in ("/api/tools/quality-upload/start", "/api/tools/quality-upload/chunk",
                    "/api/tools/quality-upload/status", "/api/tools/quality-upload/finish"):
            return self.quality_upload_stage(path.rsplit("/", 1)[1])
        if path == "/api/tools/quality-file":
            return self.quality_file()
        return self.mutate("POST")

    def quality_origin(self):
        expected = self.gateway_origin() or "http://" + self.headers.get("Host", "")
        if self.access() and self.headers.get("Origin") == expected:
            return expected
        return None

    def quality_json(self, data, status=200, headers=None):
        try:
            return self.json(data, status, headers)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            quality_event("response", monotonic(), 0, "client_disconnected")

    def quality_write(self, body):
        try:
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            quality_event("response", monotonic(), len(body), "client_disconnected")

    def quality_upload(self):
        origin = self.quality_origin()
        if not origin:
            return self.quality_json({"error": "请打开质检与标签页面后上传生产单。"}, 403)
        if self.headers.get("Content-Type") != "application/octet-stream":
            return self.quality_json({"error": "请用工具页面上传 .xlsx 生产单。"}, 415)
        length = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[1-9][0-9]{0,8}", length) or int(length) > UPLOAD_LIMIT:
            return self.quality_json({"error": "请上传一份不超过 100 MB 的 .xlsx 生产单。"}, 413)
        if not upload_slots.acquire(blocking=False):
            return self.quality_json({"error": "正在处理其他生产单，请稍后重试。"}, 429,
                                     {"Retry-After": "2"})
        started = monotonic()
        outcome = "failed"
        try:
            self.connection.settimeout(45)
            body = self.rfile.read(int(length))
            if len(body) != int(length):
                return self.quality_json({"error": "上传没有完成，请重试。"}, 400)
            filename = unquote(self.headers.get("X-Order-Filename", ""), errors="strict")
            kinds = self.headers.get("X-Quality-Kinds", "").split(",")
            result = self.quality_generated(origin, filename, body, kinds)
            outcome = "ok"
            return self.quality_json(result)
        except (UnicodeError, ValueError) as error:
            return self.quality_json({"error": str(error)}, 400)
        except TimeoutError:
            return self.quality_json({"error": "上传超时，请检查连接后重试。"}, 408)
        finally:
            upload_slots.release()
            quality_event("upload", started, int(length), outcome)

    def quality_generated(self, origin, filename, body, kinds):
        started = monotonic()
        outcome = "failed"
        try:
            files, warnings = generate_quality_upload(
                filename, body, kinds, self.server.production_documents.templates,
                public=origin.startswith("https://")
            )
            token = self.server.quality_upload_results.put(origin, files)
            outcome = "ok"
            return {"token": token, "files": [
                {"kind": kind, "name": name} for kind, (name, _) in files.items()
            ], "warnings": warnings}
        finally:
            quality_event("generate", started, len(body), outcome)

    def quality_upload_stage(self, stage):
        origin = self.quality_origin()
        if not origin:
            return self.quality_json({"error": "请打开质检与标签页面后上传生产单。"}, 403)
        length = self.headers.get("Content-Length", "")
        limit = UPLOAD_CHUNK if stage == "chunk" else 2048
        if not re.fullmatch(r"[1-9][0-9]{0,6}", length) or int(length) > limit:
            return self.quality_json({"error": "上传分段长度无效，请重新上传。"}, 413)
        sessions = self.server.quality_upload_sessions
        started = monotonic()
        outcome = "failed"
        try:
            self.connection.settimeout(45)
            if stage == "chunk":
                token = self.headers.get("X-Upload-Token", "")
                offset = self.headers.get("X-Upload-Offset", "")
                if (not re.fullmatch(r"[A-Za-z0-9_-]{43}", token) or not re.fullmatch(r"0|[1-9][0-9]{0,8}", offset)
                        or self.headers.get("Content-Type") != "application/octet-stream"):
                    raise ValueError("上传分段无效，请重新上传。")
                size = int(length)
                data = self.rfile.read(size)
                if len(data) != size:
                    raise ValueError("上传分段不完整，请重新上传。")
                received = sessions.append(token, origin, int(offset), data)
                outcome = "ok"
                return self.quality_json({"received": received})
            values = self.body()
            if stage == "start":
                token = sessions.begin(origin, values.get("filename"), values.get("kinds"), values.get("size"))
                outcome = "ok"
                return self.quality_json({"token": token, "chunkSize": UPLOAD_CHUNK})
            token = values.get("token")
            if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
                raise ValueError("上传凭据无效，请重新上传。")
            if stage == "status":
                progress = sessions.status(token, origin)
                outcome = "ok"
                return self.quality_json(progress)
            completed = sessions.completed(token, origin)
            if completed is not None:
                outcome = "cached"
                return self.quality_json(completed)
            if not upload_slots.acquire(blocking=False):
                outcome = "busy"
                return self.quality_json({"error": "正在处理其他生产单，请稍后重试。"}, 429,
                                         {"Retry-After": "2"})
            try:
                source = sessions.finish(token, origin)
                if source is None:
                    outcome = "cached"
                    return self.quality_json(sessions.completed(token, origin))
                filename, data, kinds = source
                try:
                    completed = self.quality_generated(origin, filename, data, kinds)
                except Exception:
                    sessions.failed(token, origin)
                    raise
                sessions.complete(token, origin, completed)
                outcome = "ok"
                return self.quality_json(completed)
            finally:
                upload_slots.release()
        except KeyError:
            return self.quality_json({"error": "上传已过期，请重新选择文件。"}, 404)
        except BlockingIOError as error:
            outcome = "busy"
            return self.quality_json({"error": str(error)}, 429, {"Retry-After": "2"})
        except TimeoutError:
            return self.quality_json({"error": "上传分段超时，请重试。"}, 408)
        except ValueError as error:
            return self.quality_json({"error": str(error)}, 400)
        finally:
            quality_event(stage, started, int(length), outcome)

    def quality_file(self):
        origin = self.quality_origin()
        if not origin:
            return self.quality_json({"error": "请在质检与标签页面打开生成结果。"}, 403)
        length = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[1-9][0-9]{0,2}", length) or int(length) > 512:
            return self.quality_json({"error": "取件请求无效。"}, 400)
        try:
            self.connection.settimeout(10)
            values = self.body()
        except (ValueError, TimeoutError):
            return self.quality_json({"error": "取件请求无效。"}, 400)
        token, kind, extension = (values.get(key) for key in ("token", "kind", "format"))
        if (not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
                or kind not in ("labels", "fitter", "product") or extension not in ("xlsx", "pdf")):
            return self.quality_json({"error": "取件请求无效。"}, 400)
        file = self.server.quality_upload_results.get(token, origin, kind)
        if file is None:
            return self.quality_json({"error": "生成结果已过期，请重新生成。"}, 404)
        filename, data = file
        mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        if extension == "pdf":
            cached = self.server.quality_upload_results.get(token, origin, kind, "pdf")
            if cached is None:
                if not pdf_slots.acquire(blocking=False):
                    return self.quality_json({"error": "正在准备其他打印预览，请稍后再试。"}, 429,
                                             {"Retry-After": "2"})
                started = monotonic()
                outcome = "failed"
                try:
                    cached = self.server.quality_upload_results.get(token, origin, kind, "pdf")
                    if cached is None:
                        cached = quality_pdf(data)
                        if not self.server.quality_upload_results.save_pdf(token, origin, kind, *cached):
                            return self.quality_json({"error": "结果已过期或预览过大，请分批重新生成。"}, 410)
                    outcome = "ok"
                except (OSError, RuntimeError, ValueError):
                    return self.quality_json({"error": "暂时无法生成 PDF，请稍后重试或下载 Excel 打印。"}, 503)
                finally:
                    pdf_slots.release()
                    quality_event("pdf", started, len(data), outcome)
            data, pages = cached
            filename = Path(filename).with_suffix(".pdf").name
            mime = "application/pdf"
        self.send_response(200)
        self.common_headers(mime)
        if extension == "pdf":
            self.send_header("X-Quality-Pages", str(pages))
        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(filename, safe=""))
        self.send_header("Content-Length", str(len(data)))
        self.quality_write(data)

    def quality_preview(self, preview_match, print_match, query):
        from app.production_documents import render_pdf_page
        from app.production_print_views import render_print_page

        token, kind = (preview_match or print_match).group(1, 2)
        origin = self.gateway_origin() or "http://" + self.headers.get("Host", "")
        results = self.server.quality_upload_results
        workbook = results.get(token, origin, kind)
        pdf = results.get(token, origin, kind, "pdf")
        if not workbook or not pdf:
            return self.quality_json({"error": "打印预览已过期，请返回质检与标签重新生成。"}, 404)
        data, pages = pdf
        try:
            if preview_match:
                page = int(preview_match.group(3))
                if page > pages:
                    return self.quality_json({"error": "页码超出预览范围。"}, 400)
                image = BytesIO()
                render_pdf_page(data, page, image, print_quality=query.get("quality") == ["print"])
                body = image.getvalue()
                mime = "image/png"
            else:
                base = f"/api/tools/quality-preview/{token}/{kind}"
                body = render_print_page(
                    {"filename": workbook[0]}, data, query.get("pages", [""])[0],
                    page_url=lambda page: f"{base}/{page}.png?quality=print",
                    return_url="/tools/quality-labels", return_label="返回质检与标签",
                )
                mime = "text/html; charset=utf-8"
        except ValueError as error:
            return self.quality_json({"error": str(error)}, 400)
        self.send_response(200)
        self.common_headers(mime, private_preview=True)
        self.send_header("Content-Length", str(len(body)))
        self.quality_write(body)

    def do_PATCH(self):
        return self.mutate("PATCH")

    def mutate(self, method):
        if not self.access() or not self.valid_origin():
            return self.json({"error": "请求来源不被允许"}, 403)
        path = urlparse(self.path).path
        try:
            data = self.body()
            if path == "/api/auth/dingtalk/workbench/login" and method == "POST":
                # 匿名身份交换也必须严格同源；UA和前端参数不能赋权。
                hosts, _ = self._hosts_and_networks()
                expected_origins = {self.gateway_origin()} if self.gateway_origin() else {"http://" + h for h in hosts}
                if self.headers.get("Origin") not in expected_origins:
                    return self.json({"error": "登录请求来源不被允许"}, 403)
                cookies = ["dino_ding_workbench=; Path=/api/auth/dingtalk/workbench; HttpOnly; SameSite=Strict; Max-Age=0", HANDOFF_COOKIE_CLEAR]
                from app.dingtalk_login import LoginError
                try:
                    result = self.server.dingtalk.workbench_login(data.get("nonce"), self.cookie_value("dino_ding_workbench"), data.get("code"))
                except LoginError as error:
                    self.server.dingtalk.record_failure(error)
                    return self.json({"error": str(error)}, 400, headers={"Set-Cookie": cookies})
                if "pending" in result:
                    cookies.extend([f"{COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0",
                                    f"dino_ding_binding={result['pending']}; Path=/; HttpOnly; SameSite=Strict; Max-Age=600"])
                    return self.json({"binding_pending": True}, headers={"Set-Cookie": cookies})
                cookies.extend([f"{COOKIE}={result['session']['token']}; Path=/; HttpOnly; SameSite=Strict; Max-Age=43200",
                                "dino_ding_binding=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"])
                return self.json({"binding_pending": False}, headers={"Set-Cookie": cookies})
            if path == "/api/login" and method == "POST":
                return self.json({"error": "请使用钉钉登录生产看板"}, 410)
            user = self.require(write=True)
            if not user:
                return
            if path == "/api/production/print-jobs" and method == "POST":
                if set(data) - {"output_id", "pages", "copies", "request_id"}:
                    raise ValueError("打印入口仅接受生成资料、页码、份数和请求标识。")
                from app.production_documents import ArtifactsExpired
                try:
                    return self.json(self.server.production_printing.submit(data.get("output_id"), user, pages=data.get("pages", ""), copies=data.get("copies", 1), request_id=data.get("request_id")), 202)
                except ArtifactsExpired as exc:
                    return self.json({"error": str(exc), "code": exc.code}, 410)
            if path == "/api/auth/dingtalk/approve" and method == "POST":
                if user["role"] != "admin":
                    return self.json({"error": "仅管理员可确认人员身份"}, 403)
                self.server.dingtalk.approve_member(str(data.get("username", "")), data.get("code"), user["username"])
                return self.json({"ok": True})
            if path == "/api/jobs" and method == "POST":
                if user["role"] != "admin":
                    return self.json({"error": "仅李睿琪可启动整理，其他账号可查看运行结果"}, 403)
                if data:
                    raise ValueError("整理入口不接受自定义命令、路径或提示词")
                return self.json(self.server.jobs.start(user["username"]), 202)
            generate_match = re.fullmatch(r"/api/production/orders/([^/]+)/documents/generate", path)
            if generate_match and method == "POST":
                if set(data) - {"kind"}:
                    raise ValueError("生成入口只接受资料类型")
                if not isinstance(data.get("kind"), str) or data["kind"] not in {"labels", "fitter", "product"}:
                    raise ValueError("资料类型无效")
                with self.server.store.connect() as connection:
                    if not connection.execute("SELECT 1 FROM production_orders WHERE id=?", (unquote(generate_match.group(1)),)).fetchone():
                        return self.json({"error": "生产单不存在"}, 404)
                return self.json(self.server.production_documents.generate(unquote(generate_match.group(1)), data.get("kind"), user["username"]), 201)
            if path.startswith("/api/after-sales/") and method == "PATCH":
                if not permission_profile(user, self.server.store.workspace)['can_write']:
                    return self.json({"error": "该账号仅有查看权限"}, 403)
                return self.json({"case": self.server.after_sales.update(unquote(path[len('/api/after-sales/'):]), data, user)})
            if path == "/api/logout" and method == "POST":
                self.server.store.logout(self.session_token)
                return self.json({"ok": True}, headers={"Set-Cookie": [f"{COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0", HANDOFF_COOKIE_CLEAR]})
            if path == "/api/items" and method == "POST":
                if user["role"] != "admin":
                    return self.json({"error": "手工登记事项由李睿琪管理账号执行"}, 403)
                if any(not isinstance(v, (str, type(None))) for v in data.values()):
                    raise ValueError("事项字段需为文字")
                return self.json({"item": self.server.store.add_item(data, user["username"])}, 201)
            if path == "/api/production/orders" and method == "POST":
                if user["role"] != "admin":
                    return self.json({"error": "生产单建档仅管理账号可操作"}, 403)
                return self.json(self.server.production.add_order(data, user["username"]), 201)
            if path == "/api/production/pieces" and method == "POST":
                if user["role"] != "admin":
                    return self.json({"error": "单件产品建档仅管理账号可操作"}, 403)
                return self.json(self.server.production.add_piece(data, user["username"]), 201)
            if path.startswith("/api/production/orders/") and method == "PATCH":
                if user["role"] != "admin":
                    return self.json({"error": "生产单资料仅管理账号可修改"}, 403)
                order_id = unquote(path[len("/api/production/orders/"):])
                return self.json(self.server.production.update_order(order_id, data, user["username"]))
            if path.startswith("/api/production/pieces/") and method == "PATCH":
                if not permission_profile(user, self.server.store.workspace)['can_write']:
                    return self.json({"error": "该账号仅有查看权限"}, 403)
                suffix = unquote(path[len("/api/production/pieces/"):])
                if suffix.endswith("/stage"):
                    return self.json(self.server.production.update_stage(suffix[:-6], data, user["username"]))
                if suffix.endswith("/delivery"):
                    return self.json(self.server.production.update_delivery(suffix[:-9], data, user["username"]))
                if suffix.endswith("/link"):
                    after_sales_ids = {case["id"] for case in self.server.after_sales.snapshot()["cases"]}
                    return self.json(self.server.production.link(suffix[:-5], data, user["username"], after_sales_ids))
                if suffix.endswith("/unlink"):
                    return self.json(self.server.production.unlink(suffix[:-7], data, user["username"]))
                if user["role"] != "admin":
                    return self.json({"error": "单件资料仅管理账号可修改"}, 403)
                return self.json(self.server.production.update_piece(suffix, data, user["username"]))
            if path.startswith("/api/items/") and method == "PATCH":
                if not permission_profile(user, self.server.store.workspace)['can_write']:
                    return self.json({"error": "该账号仅有查看权限"}, 403)
                item_id = unquote(path[len("/api/items/"):])
                return self.json({"item": self.server.store.update_item(item_id, data, user["username"])})
            if path == "/api/users" and method == "POST":
                if user["role"] != "admin":
                    return self.json({"error": "仅李睿琪可以新增账号"}, 403)
                return self.json(self.server.store.create_user(str(data.get("username", "")), str(data.get("display_name", "")), str(data.get("role", "viewer")), passwordless=True, actor=user["username"]), 201)
            if path.startswith("/api/users/") and method == "PATCH":
                if user["role"] != "admin":
                    return self.json({"error": "仅李睿琪可以停用账号"}, 403)
                self.server.store.manage_user(unquote(path[len("/api/users/"):]), data, actor=user["username"])
                return self.json({"ok": True})
            if path == "/api/tokens" and method == "POST":
                return self.json(self.server.store.create_api_token(user["username"], str(data.get("label", "")), int(data.get("days", 30)), dingtalk=True), 201)
            if path.startswith("/api/tokens/") and method == "PATCH":
                token_id = unquote(path[len("/api/tokens/"):])
                if not re.fullmatch(r"[a-f0-9]{32}", token_id) or data != {"revoked": True}:
                    raise ValueError("吊销令牌请求参数无效")
                if not self.server.store.revoke_api_token(user["username"], token_id):
                    raise KeyError("令牌不存在")
                return self.json({"ok": True})
            return self.json({"error": "接口不存在"}, 404)
        except ConflictError as exc:
            return self.json({"error": str(exc), "code": "conflict"}, 409)
        except (ItemPermissionError, PermissionError) as exc:
            return self.json({"error": str(exc)}, 403)
        except (ValueError, KeyError, TypeError) as exc:
            return self.json({"error": str(exc)}, 400)
        except Exception:
            return self.json({"error": "服务暂时处理失败；原有数据已保留，请查看本机运行日志"}, 500)
        finally:
            self.server.bump_snapshot_epoch()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8769)
    parser.add_argument("--lan-ip", default="192.168.10.237")
    parser.add_argument("--desktop-worker", action="store_true",
                        help="由已登录的桌面处理微信整理和本机打印")
    parser.add_argument("--workspace-id", default=hashlib.sha256(str(ROOT.resolve()).casefold().encode("utf-8")).hexdigest())
    args = parser.parse_args()
    store = Store(ROOT)
    server = DashboardServer((args.host, args.port), store, args.lan_ip, desktop_worker=args.desktop_worker)
    server.workspace_id = args.workspace_id
    print(f"生产管理看板 V{__version__} http://{args.lan_ip}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
