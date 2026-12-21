"""钉钉授权码登录；仅本机私有配置，绑定既有账号，不按昵称赋权。"""
from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode, urlsplit

from app.store import TZ, digest, now

OAUTH_COOKIE = "dino_ding_oauth"
BIND_COOKIE = "dino_ding_binding"
HANDOFF_COOKIE = "dino_ding_handoff"
HANDOFF_COOKIE_CLEAR = HANDOFF_COOKIE + "=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"
HANDOFF_SECONDS = 90
_HANDOFF_DOMAIN = b"dayang.dingtalk.oauth-handoff.v1\0"
SCOPE = "openid corpid Contact.User.Read"


class LoginError(ValueError):
    def __init__(self, message, diagnostic="login_rejected"):
        super().__init__(message)
        self.diagnostic = diagnostic


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


class DingTalkLogin:
    def __init__(self, store, *, public_origin=None):
        self.store = store
        self.config = None
        self._app_token = None
        self._token_lock = threading.Lock()
        # 仅用于本进程内OAuth回调到前端的短期交接，不能作为新身份或会话。
        self._handoff_key = secrets.token_bytes(32)
        self._handoff_lock = threading.Lock()
        self._handoff_consumed = {}
        self.public_origin = public_origin
        config_path = store.private / "dingtalk" / (store.path.stem + ".json")
        if not config_path.exists():
            return
        try:
            value = json.loads(config_path.read_text("utf-8-sig"))
            if value.get("enabled") is not True:
                return
            for key in ("client_id", "corp_id"):
                if not re.fullmatch(r"[A-Za-z0-9_-]{6,128}", value.get(key, "")):
                    raise ValueError()
            secret = value.get("client_secret")
            if (not isinstance(secret, str) or not 12 <= len(secret) <= 256
                    or "*" in secret or any(c.isspace() or ord(c) < 32 for c in secret)):
                raise ValueError()
            parsed = urlsplit(value.get("redirect_uri", ""))
            address = ipaddress.ip_address(parsed.hostname or "")
            if (parsed.scheme != "http" or not (address.is_loopback or address.is_private)
                    or parsed.username or parsed.password or not parsed.port
                    or parsed.path != "/auth/dingtalk/callback" or parsed.query or parsed.fragment):
                raise ValueError()
            self.config = {k: value[k] for k in ("client_id", "client_secret", "corp_id", "redirect_uri")}
            self.origin = f"{parsed.scheme}://{parsed.netloc}"
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            # 配置无效时关闭钉钉登录，不向匿名调用者泄露字段或密钥。
            return
        with store.connect() as conn:
            conn.executescript("""
              CREATE TABLE IF NOT EXISTS dingtalk_states(
                state_hash TEXT PRIMARY KEY,cookie_hash TEXT NOT NULL,expires TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS dingtalk_pending(
                token_hash TEXT PRIMARY KEY,corp_id TEXT NOT NULL,subject_hash TEXT NOT NULL,expires TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS dingtalk_identities(
                corp_id TEXT NOT NULL,subject_hash TEXT NOT NULL,username TEXT NOT NULL,created_at TEXT NOT NULL,
                PRIMARY KEY(corp_id,subject_hash),UNIQUE(corp_id,username));
              CREATE TABLE IF NOT EXISTS dingtalk_workbench_states(
                nonce_hash TEXT PRIMARY KEY,cookie_hash TEXT NOT NULL,expires TEXT NOT NULL);
            """)

    @property
    def enabled(self):
        return self.config is not None

    def status(self, pending="", username=None):
        result = {"enabled": self.enabled, "binding_pending": False, "bound": False}
        if not self.enabled:
            return result
        result["login_url"] = self.origin + "/auth/dingtalk/start"
        with self.store.connect() as conn:
            result["binding_pending"] = bool(pending and conn.execute(
                "SELECT 1 FROM dingtalk_pending WHERE token_hash=? AND expires>? AND corp_id=?",
                (digest(pending), now(), self.config["corp_id"])).fetchone())
            if result["binding_pending"]:
                result["approval_code"] = digest(pending)[:12].upper()
            if username:
                result["bound"] = bool(conn.execute(
                    "SELECT 1 FROM dingtalk_identities WHERE corp_id=? AND username=?",
                    (self.config["corp_id"], username)).fetchone())
        return result

    def issue_oauth_handoff(self, kind, credential):
        if (not self.enabled or kind not in {"session", "binding"}
                or not isinstance(credential, str) or not 1 <= len(credential) <= 4096):
            raise LoginError("本次钉钉登录交接已失效，请重新登录")
        payload = f"v1.{int(time.time())}.{kind}.{digest(credential)}"
        signature = hmac.new(self._handoff_key, _HANDOFF_DOMAIN + payload.encode("ascii"), hashlib.sha256).hexdigest()
        return payload + "." + signature

    def consume_oauth_handoff(self, ticket, *, session="", pending=""):
        """仅认可本进程刚完成的OAuth结果，并重新检查对应凭据仍然有效。"""
        if not self.enabled or not isinstance(ticket, str) or not 1 <= len(ticket) <= 256:
            return ""
        match = re.fullmatch(r"(v1\.([0-9]{1,12})\.(session|binding)\.([0-9a-f]{64}))\.([0-9a-f]{64})", ticket)
        if not match:
            return ""
        payload, timestamp, kind, credential_hash, signature = match.groups()
        current = int(time.time())
        issued = int(timestamp)
        if not 0 <= current - issued <= HANDOFF_SECONDS:
            return ""
        expected = hmac.new(self._handoff_key, _HANDOFF_DOMAIN + payload.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            return ""
        credential = session if kind == "session" else pending
        if (not isinstance(credential, str) or not 1 <= len(credential) <= 4096
                or not hmac.compare_digest(digest(credential), credential_hash)):
            return ""
        if kind == "session":
            if not self.authenticate_session(credential):
                return ""
        elif not self.status(credential)["binding_pending"]:
            return ""
        with self._handoff_lock:
            self._handoff_consumed = {key: expiry for key, expiry in self._handoff_consumed.items() if expiry >= current}
            if signature in self._handoff_consumed or len(self._handoff_consumed) >= 1000:
                return ""
            self._handoff_consumed[signature] = issued + HANDOFF_SECONDS
        return kind

    def start(self, *, public=False):
        if not self.enabled:
            raise LoginError("钉钉登录尚未配置，请联系管理员")
        state, cookie = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        expires = (datetime.now(TZ) + timedelta(minutes=10)).isoformat(timespec="seconds")
        with self.store.connect() as conn:
            conn.execute("DELETE FROM dingtalk_states WHERE expires<?", (now(),))
            conn.execute("DELETE FROM dingtalk_pending WHERE expires<?", (now(),))
            if conn.execute("SELECT count(*) FROM dingtalk_states").fetchone()[0] >= 500:
                raise LoginError("登录请求较多，请稍后重试")
            conn.execute("INSERT INTO dingtalk_states VALUES(?,?,?)", (digest(state), digest(cookie), expires))
        return "https://login.dingtalk.com/oauth2/auth?" + urlencode({
            "client_id": self.config["client_id"], "redirect_uri": (self.public_origin + '/auth/dingtalk/callback') if public and self.public_origin else self.config["redirect_uri"],
            "response_type": "code", "state": state, "prompt": "consent", "scope": SCOPE,
            "corpId": self.config["corp_id"],
        }), cookie

    def callback(self, state, cookie, code):
        if not self.enabled or not all(isinstance(x, str) and 1 <= len(x) <= 4096 for x in (state, cookie, code)):
            raise LoginError("本次钉钉登录已失效，请重新点击钉钉登录")
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM dingtalk_states WHERE state_hash=? AND cookie_hash=? AND expires>?",
                               (digest(state), digest(cookie), now())).fetchone()
            if not row:
                raise LoginError("本次钉钉登录已失效，请重新点击钉钉登录")
            conn.execute("DELETE FROM dingtalk_states WHERE state_hash=?", (digest(state),))
        # 在网络交换前消费state；回调重放或并发请求均不能再次交换授权码。
        subject = self.exchange(code)
        return self.finish_identity(subject)

    def workbench_start(self):
        if not self.enabled:
            raise LoginError("钉钉登录尚未配置，请联系管理员")
        nonce, cookie = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        expiry = (datetime.now(TZ) + timedelta(minutes=5)).isoformat(timespec="seconds")
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM dingtalk_workbench_states WHERE expires<?", (now(),))
            if conn.execute("SELECT count(*) FROM dingtalk_workbench_states").fetchone()[0] >= 500:
                raise LoginError("登录请求较多，请稍后重试")
            conn.execute("INSERT INTO dingtalk_workbench_states VALUES(?,?,?)", (digest(nonce), digest(cookie), expiry))
        return {"nonce": nonce, "corpId": self.config["corp_id"]}, cookie

    def workbench_login(self, nonce, cookie, code):
        if not self.enabled or not all(isinstance(x, str) and 1 <= len(x) <= 4096 for x in (nonce, cookie, code)):
            raise LoginError("本次钉钉识别已失效，请重新打开工作台应用")
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT 1 FROM dingtalk_workbench_states WHERE nonce_hash=? AND cookie_hash=? AND expires>?",
                               (digest(nonce), digest(cookie), now())).fetchone()
            if not row:
                raise LoginError("本次钉钉识别已失效，请重新打开工作台应用")
            conn.execute("DELETE FROM dingtalk_workbench_states WHERE nonce_hash=?", (digest(nonce),))
        return self.finish_identity(self.exchange_workbench(code))

    def exchange_workbench(self, code):
        # 固定企业应用凭据换取固定企业token，不接受客户端传来的企业或用户身份。
        with self._token_lock:
            if not self._app_token or self._app_token[1] <= time.monotonic():
                token = self._api("https://api.dingtalk.com/v1.0/oauth2/" + self.config["corp_id"] + "/token", {
                    "client_id": self.config["client_id"], "client_secret": self.config["client_secret"],
                    "grant_type": "client_credentials"})
                access = token.get("access_token", "")
                if not isinstance(access, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]{8,4096}", access):
                    raise LoginError("钉钉应用身份校验失败，请联系管理员", "workbench_app_token_invalid")
                duration = token.get("expires_in", 0)
                if not isinstance(duration, (int, float)) or not 120 <= duration <= 86400:
                    raise LoginError("钉钉应用身份校验失败，请联系管理员", "workbench_token_expiry_invalid")
                self._app_token = (access, time.monotonic() + min(duration - 60, 3600))
            access = self._app_token[0]
        profile = self._api("https://oapi.dingtalk.com/topapi/v2/user/getuserinfo?" + urlencode({"access_token": access}), {"code": code})
        if profile.get("errcode") != 0:
            if profile.get("errcode") in (40014, 42001):
                with self._token_lock:
                    self._app_token = None
            raise LoginError("钉钉身份识别未完成，请重新打开工作台应用", "workbench_identity_rejected")
        result = profile.get("result")
        subject = result.get("unionid") if isinstance(result, dict) else None
        if not isinstance(subject, str) or not 1 <= len(subject) <= 256 or any(ord(c) < 32 for c in subject):
            raise LoginError("钉钉未返回有效身份，请联系管理员", "workbench_subject_invalid")
        try:
            from app.dingtalk_notifications import record_leader_route
            record_leader_route(self.store, self.config['corp_id'], subject, result.get('userid'))
        except (OSError, ValueError, TypeError, KeyError):
            # 通知路由配置异常不能影响原有免登；身份和权限仍由finish_identity校验。
            pass
        return subject

    def finish_identity(self, subject):
        subject_hash = digest(subject)
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            binding = conn.execute("SELECT username FROM dingtalk_identities WHERE corp_id=? AND subject_hash=?",
                                   (self.config["corp_id"], subject_hash)).fetchone()
            if binding:
                user = conn.execute("SELECT * FROM users WHERE username=? AND active=1", (binding["username"],)).fetchone()
                if not user:
                    raise LoginError("看板账号已停用，请联系李睿琪")
                return {"session": self._session(conn, user)}
            pending = secrets.token_urlsafe(32)
            expires = (datetime.now(TZ) + timedelta(minutes=10)).isoformat(timespec="seconds")
            conn.execute("INSERT INTO dingtalk_pending VALUES(?,?,?,?)",
                         (digest(pending), self.config["corp_id"], subject_hash, expires))
            return {"pending": pending}

    def exchange(self, code):
        token = self._api("https://api.dingtalk.com/v1.0/oauth2/userAccessToken", {
            "clientId": self.config["client_id"], "clientSecret": self.config["client_secret"],
            "code": code, "grantType": "authorization_code",
        })
        if token.get("corpId") != self.config["corp_id"]:
            raise LoginError("请选择公司钉钉组织后重新登录", "enterprise_mismatch")
        access = token.get("accessToken", "")
        if not isinstance(access, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]{8,4096}", access):
            raise LoginError("钉钉授权未完成，请重试")
        profile = self._api("https://api.dingtalk.com/v1.0/contact/users/me", access=access)
        subject = profile.get("unionId")
        if not isinstance(subject, str) or not 1 <= len(subject) <= 256 or any(ord(c) < 32 for c in subject):
            raise LoginError("钉钉未返回有效身份，请重试")
        return subject

    @staticmethod
    def _api(url, payload=None, access=None):
        headers = {"Content-Type": "application/json"}
        if access:
            headers["x-acs-dingtalk-access-token"] = access
        request = urllib.request.Request(url, headers=headers, data=(
            json.dumps(payload).encode() if payload is not None else None))
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
            with opener.open(request, timeout=12) as response:
                value = json.loads(response.read(65536))
            if not isinstance(value, dict):
                raise ValueError()
            return value
        except urllib.error.HTTPError as error:
            # 仅保存接口阶段、状态码及受限错误标识，绝不记录授权码、令牌或响应原文。
            provider_code = "unknown"
            try:
                candidate = json.loads(error.read(65536)).get("code", "")
                if isinstance(candidate, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]{0,79}", candidate):
                    provider_code = candidate
            except (OSError, ValueError, AttributeError):
                pass
            phase = "identity" if access else "token"
            raise LoginError("暂时无法完成钉钉授权，请稍后重试",
                             f"{phase}_http_{error.code}_{provider_code}") from None
        except (OSError, ValueError, urllib.error.URLError):
            raise LoginError("暂时无法完成钉钉授权，请稍后重试", "api_unavailable") from None

    def record_failure(self, error):
        """覆盖单条本机诊断；只含代码中的固定原因或受限接口错误标识。"""
        diagnostic = getattr(error, "diagnostic", "invalid_callback")
        if not isinstance(diagnostic, str) or not re.fullmatch(r"[A-Za-z0-9_.]{1,120}", diagnostic):
            diagnostic = "login_rejected"
        try:
            path = self.store.private / "dingtalk" / (self.store.path.stem + ".last_failure.json")
            path.write_text(json.dumps({"time": now(), "reason": diagnostic}), "utf-8")
        except OSError:
            pass

    def bound_members(self):
        if not self.enabled:
            return set()
        with self.store.connect() as conn:
            return {row[0] for row in conn.execute("SELECT username FROM dingtalk_identities WHERE corp_id=?",
                                                   (self.config["corp_id"],))}

    def approve_member(self, username, code, actor):
        """操作人须先通过管理员验证，核对员工本人从公司钉钉发来的申请码。"""
        if not self.enabled or not isinstance(code, str) or not re.fullmatch(r"[a-fA-F0-9]{12}", code):
            raise LoginError("请输入员工本人提供的12位申请码")
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            matches = conn.execute(
                "SELECT subject_hash FROM dingtalk_pending WHERE corp_id=? AND expires>? AND substr(token_hash,1,12)=?",
                (self.config["corp_id"], now(), code.lower())).fetchall()
            member = conn.execute("SELECT role FROM users WHERE username=? AND active=1", (username,)).fetchone()
            if len(matches) != 1 or not member:
                raise LoginError("申请已过期或人员未启用，请核对后重试")
            if member["role"] == "admin" and actor != "local-bootstrap":
                raise LoginError("首次管理员身份须在服务器本机确认")
            subject = matches[0]["subject_hash"]
            try:
                conn.execute("INSERT INTO dingtalk_identities VALUES(?,?,?,?)",
                             (self.config["corp_id"], subject, username, now()))
            except sqlite3.IntegrityError:
                raise LoginError("人员或钉钉身份已有绑定，请核对原记录") from None
            conn.execute("DELETE FROM dingtalk_pending WHERE corp_id=? AND subject_hash=?", (self.config["corp_id"], subject))
            conn.execute("INSERT INTO audit(time,username,action,details_json) VALUES(?,?,?,?)",
                         (now(), actor, "approve_dingtalk", json.dumps({"member": username})))

    def authenticate_session(self, token):
        # 旧版本的密码与钉钉会话格式相同，升级时均须重新验证。完整令牌的哈希参与数据库校验。
        if self.enabled and token.startswith("ding."):
            return self.store.authenticate(token, dingtalk=True)
        return None

    def cancel_pending(self, pending):
        if self.enabled and pending:
            with self.store.connect() as conn:
                conn.execute("DELETE FROM dingtalk_pending WHERE token_hash=?", (digest(pending),))

    def unbind(self, username):
        if not self.enabled:
            raise LoginError("钉钉登录未启用")
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM dingtalk_identities WHERE corp_id=? AND username=?",
                         (self.config["corp_id"], username))
            # 解绑后吊销此账号全部会话，需要重新登录；只读API令牌保持既有规则。
            conn.execute("DELETE FROM sessions WHERE username=?", (username,))
            conn.execute("INSERT INTO audit(time,username,action,details_json) VALUES(?,?,?,?)",
                         (now(), username, "unbind_dingtalk", "{}"))

    @staticmethod
    def _session(conn, user):
        token, csrf = "ding." + secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        expiry = (datetime.now(TZ) + timedelta(hours=12)).isoformat(timespec="seconds")
        conn.execute("DELETE FROM sessions WHERE expires<?", (now(),))
        conn.execute("INSERT INTO sessions VALUES(?,?,?,?)", (digest(token), user["username"], csrf, expiry))
        return {"token": token, "csrf": csrf, "user": {key: user[key] for key in
                ("username", "display_name", "role")} | {"must_change_password": False}}

if __name__ == "__main__":
    import argparse
    from pathlib import Path
    from app.store import Store

    parser = argparse.ArgumentParser(description="在服务器本机确认首次管理员的公司钉钉身份")
    parser.add_argument("--first-admin", action="store_true", required=True)
    parser.parse_args()
    ding = DingTalkLogin(Store(Path(__file__).resolve().parents[1]))
    try:
        ding.approve_member("liruiqi", input("核对李睿琪本人后输入其钉钉申请码：").strip(), "local-bootstrap")
    except LoginError as error:
        parser.exit(1, str(error) + "\n")
    print("已关联管理员身份，请重新使用钉钉登录。")
