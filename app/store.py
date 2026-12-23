"""本机业务存储：原始证据、人工修改与账号权限分别保存。"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import uuid
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic

TZ = timezone(timedelta(hours=8))
STATUSES = {"待确认", "待处理", "处理中", "待验证", "已解决"}


class ConflictError(ValueError):
    """乐观并发检查发现记录已被其他人更新时抛出。"""


def _parse_iso(value):
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo else dt.replace(tzinfo=TZ)
    except ValueError:
        return None


def later_time(first, second):
    """按实际时间瞬间比较两个ISO时间字符串，返回较晚者的原串。"""
    dt1, dt2 = _parse_iso(first), _parse_iso(second)
    if dt1 and dt2:
        return first if dt1 >= dt2 else second
    if dt1:
        return first
    if dt2:
        return second
    return (first or "") >= (second or "") and first or second


def now():
    return datetime.now(TZ).isoformat(timespec="seconds")


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def password_hash(password, salt):
    return hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt), n=16384, r=8, p=1).hex()


class Store:
    def __init__(self, workspace, *, database_name="production_V0.2.0.sqlite3"):
        self.workspace = Path(workspace)
        self.private = self.workspace / "private"
        self.private.mkdir(parents=True, exist_ok=True)
        self.path = self.private / database_name
        with self.connect() as conn:
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS users(
              username TEXT PRIMARY KEY,display_name TEXT NOT NULL,role TEXT NOT NULL,
              salt TEXT NOT NULL,password_hash TEXT NOT NULL,active INTEGER NOT NULL DEFAULT 1);
            CREATE TABLE IF NOT EXISTS sessions(
              token_hash TEXT PRIMARY KEY,username TEXT NOT NULL,csrf TEXT NOT NULL,expires TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS api_tokens(
              id TEXT PRIMARY KEY,token_hash TEXT UNIQUE NOT NULL,username TEXT NOT NULL,
              label TEXT NOT NULL,created_at TEXT NOT NULL,expires TEXT NOT NULL,revoked INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS items(
              id TEXT PRIMARY KEY,base_json TEXT NOT NULL,override_json TEXT NOT NULL DEFAULT '{}');
            CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,value_json TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS audit(
              id INTEGER PRIMARY KEY AUTOINCREMENT,time TEXT NOT NULL,username TEXT NOT NULL,
              action TEXT NOT NULL,item_id TEXT,details_json TEXT NOT NULL);
            """)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
            if "must_change_password" not in columns:
                conn.execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("UPDATE users SET role='admin' WHERE username='zengyue' AND role!='admin'")
        self.bootstrap_users()

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=20)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def bootstrap_users(self):
        with self.connect() as conn:
            if conn.execute("SELECT count(*) FROM users").fetchone()[0]:
                return
            for username, display, role in [("liruiqi", "李睿琪", "admin"), ("zengyue", "曾悦", "admin")]:
                conn.execute("INSERT INTO users(username,display_name,role,salt,password_hash,active,must_change_password) "
                             "VALUES(?,?,?,?,?,1,0)", (username, display, role, secrets.token_hex(16), "!"))

    def login(self, username, password):
        with self.connect() as conn:
            user = conn.execute("SELECT * FROM users WHERE username=? AND active=1", (username,)).fetchone()
            salt = user["salt"] if user else "0" * 32
            value = password_hash(password, salt)
            if not user or not hmac.compare_digest(value, user["password_hash"]):
                return None
            token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
            expiry = (datetime.now(TZ) + timedelta(hours=12)).isoformat(timespec="seconds")
            conn.execute("DELETE FROM sessions WHERE expires<?", (now(),))
            conn.execute("INSERT INTO sessions VALUES(?,?,?,?)", (digest(token), username, csrf, expiry))
            return {"token": token, "csrf": csrf, "user": self.safe_user(user)}

    @staticmethod
    def safe_user(user):
        return {"username": user["username"], "display_name": user["display_name"], "role": user["role"],
                "must_change_password": bool(user["must_change_password"])}

    def authenticate(self, token, api=False, *, dingtalk=False):
        with self.connect() as conn:
            if api:
                row = conn.execute("""SELECT u.*,t.id token_id FROM api_tokens t JOIN users u ON u.username=t.username
                  WHERE t.token_hash=? AND t.revoked=0 AND t.expires>? AND u.active=1""", (digest(token), now())).fetchone()
            else:
                row = conn.execute("""SELECT u.*,s.csrf FROM sessions s JOIN users u ON u.username=s.username
                  WHERE s.token_hash=? AND s.expires>? AND u.active=1""", (digest(token), now())).fetchone()
            if not row or (api and row["must_change_password"] and not (dingtalk and token.startswith("dino_ding_"))):
                return None
            result = self.safe_user(row)
            if dingtalk:
                result["must_change_password"] = False
            result["auth_type"] = "api" if api else "session"
            result["csrf"] = None if api else row["csrf"]
            return result

    def logout(self, token):
        with self.connect() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash=?", (digest(token),))

    def change_password(self, username, old_password, new_password):
        if not 10 <= len(new_password) <= 120:
            raise ValueError("新密码需为10至120个字符")
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
            if not row or not hmac.compare_digest(password_hash(old_password, row["salt"]), row["password_hash"]):
                raise ValueError("原密码不正确")
            if hmac.compare_digest(new_password.encode("utf-8"), old_password.encode("utf-8")):
                raise ValueError("新密码不能与原密码相同")
            salt = secrets.token_hex(16)
            conn.execute("UPDATE users SET salt=?,password_hash=?,must_change_password=0 WHERE username=?", (salt, password_hash(new_password, salt), username))
            conn.execute("DELETE FROM sessions WHERE username=?", (username,))
            conn.execute("UPDATE api_tokens SET revoked=1 WHERE username=?", (username,))
            conn.execute("INSERT INTO audit(time,username,action,details_json) VALUES(?,?,?,?)",
                         (now(), username, "change_password", "{}"))

    def users(self):
        with self.connect() as conn:
            return [{**dict(r), "must_change_password": bool(r["must_change_password"])} for r in
                    conn.execute("SELECT username,display_name,role,active,must_change_password FROM users ORDER BY username")]

    def create_user(self, username, display_name, role, *, passwordless=False, actor="admin"):
        import re
        if not re.fullmatch(r"[a-zA-Z0-9_-]{3,32}", username):
            raise ValueError("账号用3至32位字母、数字、下划线或短横线")
        if not display_name.strip() or len(display_name) > 40 or role not in {"viewer", "editor"}:
            raise ValueError("姓名或权限无效；可授权查看或处理事项")
        password, salt = None if passwordless else secrets.token_urlsafe(15), secrets.token_hex(16)
        with self.connect() as conn:
            if conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                raise ValueError("该账号已存在")
            conn.execute("INSERT INTO users(username,display_name,role,salt,password_hash,active,must_change_password) VALUES(?,?,?,?,?,1,?)",
                         (username, display_name.strip(), role, salt, password_hash(password, salt) if password else "!", int(bool(password))))
            conn.execute("INSERT INTO audit(time,username,action,item_id,details_json) VALUES(?,?,?,?,?)",
                         (now(), actor, "create_user", username, json.dumps({"role": role, "passwordless": bool(passwordless)}, ensure_ascii=False)))
        return {"username": username, "display_name": display_name.strip(), "role": role, **({"initial_password": password} if password else {})}

    def disable_user(self, username):
        self.manage_user(username, {"active": False})

    def manage_user(self, username, data, *, actor="admin"):
        if not data or set(data) - {"active", "role"}:
            raise ValueError("仅支持启用/停用和查看/处理权限")
        if "active" in data and not isinstance(data["active"], bool):
            raise ValueError("启用状态需为布尔值")
        if "role" in data and data["role"] not in {"viewer", "editor"}:
            raise ValueError("员工权限可选查看或处理事项")
        with self.connect() as conn:
            row = conn.execute("SELECT role FROM users WHERE username=?", (username,)).fetchone()
            if not row or row["role"] == "admin":
                raise ValueError("不能修改李睿琪管理账号或不存在的账号")
            fields, values = [], []
            for key, value in data.items():
                fields.append(key + "=?")
                values.append(int(value) if key == "active" else value)
            conn.execute("UPDATE users SET " + ",".join(fields) + " WHERE username=?", (*values, username))
            conn.execute("DELETE FROM sessions WHERE username=?", (username,))
            conn.execute("UPDATE api_tokens SET revoked=1 WHERE username=?", (username,))
            conn.execute("INSERT INTO audit(time,username,action,item_id,details_json) VALUES(?,?,?,?,?)",
                         (now(), actor, "manage_user", username, json.dumps(data, ensure_ascii=False)))

    def reset_user_password(self, username):
        with self.connect() as conn:
            user = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
            if not user or user["role"] == "admin":
                raise ValueError("李睿琪管理账号请使用本人修改密码入口")
            password, salt = secrets.token_urlsafe(15), secrets.token_hex(16)
            conn.execute("UPDATE users SET salt=?,password_hash=?,must_change_password=1 WHERE username=?", (salt, password_hash(password, salt), username))
            conn.execute("DELETE FROM sessions WHERE username=?", (username,))
            conn.execute("UPDATE api_tokens SET revoked=1 WHERE username=?", (username,))
            return {"username": username, "display_name": user["display_name"], "initial_password": password}

    def reset_all_passwords(self, password, actor="liruiqi"):
        """仅由已授权本机维护调用；启动和网页路由不会自动执行批量重置。"""
        if not isinstance(password, str) or not 8 <= len(password) <= 120:
            raise ValueError("初始密码需为8至120个字符")
        with self.connect() as conn:
            usernames = [row[0] for row in conn.execute("SELECT username FROM users ORDER BY username")]
            for username in usernames:
                salt = secrets.token_hex(16)
                conn.execute("UPDATE users SET salt=?,password_hash=?,must_change_password=1 WHERE username=?",
                             (salt, password_hash(password, salt), username))
            conn.execute("DELETE FROM sessions")
            conn.execute("UPDATE api_tokens SET revoked=1")
            conn.execute("INSERT INTO audit(time,username,action,details_json) VALUES(?,?,?,?)",
                         (now(), actor, "reset_all_passwords", json.dumps({"usernames": usernames}, ensure_ascii=False)))
            return usernames

    def create_api_token(self, username, label, days, *, dingtalk=False):
        if not label.strip() or len(label) > 60 or days not in {7, 30, 90}:
            raise ValueError("填写令牌用途，并选择7、30或90天有效期")
        token = ("dino_ding_" if dingtalk else "dino_") + secrets.token_urlsafe(36)
        token_id = uuid.uuid4().hex
        stamp = now()
        expires = (datetime.now(TZ) + timedelta(days=days)).isoformat(timespec="seconds")
        with self.connect() as conn:
            user = conn.execute("SELECT active,must_change_password FROM users WHERE username=?", (username,)).fetchone()
            if not user or not user["active"] or (user["must_change_password"] and not dingtalk):
                raise ValueError("请先修改本人初始密码，再生成只读令牌")
            conn.execute("INSERT INTO api_tokens VALUES(?,?,?,?,?,?,0)", (token_id, digest(token), username, label.strip(), stamp, expires))
            conn.execute("INSERT INTO audit(time,username,action,item_id,details_json) VALUES(?,?,?,?,?)",
                         (stamp, username, "create_api_token", token_id, json.dumps({"label": label.strip(), "days": days, "dingtalk": bool(dingtalk)}, ensure_ascii=False)))
        return {"id": token_id, "token": token, "expires": expires, "scope": "只读"}

    def api_tokens(self, username):
        with self.connect() as conn:
            return [dict(r) for r in conn.execute("SELECT id,label,created_at,expires,revoked FROM api_tokens WHERE username=? ORDER BY created_at DESC", (username,))]

    def revoke_api_token(self, username, token_id):
        with self.connect() as conn:
            cursor = conn.execute("UPDATE api_tokens SET revoked=1 WHERE username=? AND id=?", (username, token_id))
            if cursor.rowcount:
                conn.execute("INSERT INTO audit(time,username,action,item_id,details_json) VALUES(?,?,?,?,?)",
                             (now(), username, "revoke_api_token", token_id, "{}"))
            return bool(cursor.rowcount)

    def import_snapshot(self, snapshot, connection=None):
        from app.normalize import validate_snapshot
        from app.office import office_policy, constrain_owner
        office = office_policy(self.workspace)
        validate_snapshot(snapshot)
        inserted = updated = 0
        with (nullcontext(connection) if connection is not None else self.connect()) as conn:
            for item in snapshot["items"]:
                current = conn.execute("SELECT base_json FROM items WHERE id=?", (item["id"],)).fetchone()
                merged = dict(item)
                if current:
                    old = json.loads(current["base_json"])
                    from app.ownership import preserve_assignment
                    preserve_assignment(old, merged, office=office)
                    evidence = {e["locator"]: e for e in old.get("evidence", [])}
                    evidence.update({e["locator"]: e for e in item.get("evidence", [])})
                    merged["evidence"] = list(evidence.values())
                    merged["first_seen"] = min(old["first_seen"], item["first_seen"])
                    merged["last_seen"] = max(old["last_seen"], item["last_seen"])
                    # 既有阶段关闭不由新的自动候选撤销；重新开启走授权人员PATCH。
                    if old.get("status") == "已解决" and item.get("status") != "已解决":
                        for key in ("status", "closed_at", "closure_scope", "review_state", "completion_source", "completed_by", "completed_by_name"):
                            if key in old:
                                merged[key] = old[key]
                    if old.get("progress_at") and later_time(old["progress_at"], merged.get("progress_at")) == old["progress_at"]:
                        for key in ("progress_at", "progress_note", "progress_locator"):
                            if key in old:
                                merged[key] = old[key]
                    if old.get("stage_confirmation") and (not merged.get("stage_confirmation") or
                            later_time(old["stage_confirmation"]["time"], merged["stage_confirmation"]["time"]) == old["stage_confirmation"]["time"]):
                        merged["stage_confirmation"] = old["stage_confirmation"]
                    if old.get("work_completion") and (not merged.get("work_completion") or
                            later_time(old["work_completion"]["time"], merged["work_completion"]["time"]) == old["work_completion"]["time"]):
                        merged["work_completion"] = old["work_completion"]
                    constrain_owner(merged, office)
                    conn.execute("UPDATE items SET base_json=? WHERE id=?", (json.dumps(merged, ensure_ascii=False), item["id"]))
                    updated += 1
                else:
                    constrain_owner(merged, office)
                    conn.execute("INSERT INTO items(id,base_json) VALUES(?,?)", (item["id"], json.dumps(merged, ensure_ascii=False)))
                    inserted += 1
            metadata = {k: v for k, v in snapshot.items() if k != "items"}
            metadata["imported_at"] = now()
            conn.execute("INSERT OR REPLACE INTO metadata VALUES('snapshot',?)", (json.dumps(metadata, ensure_ascii=False),))
        return {"inserted": inserted, "updated": updated}

    def pending_summary(self, office_name):
        """首页人员总览计数。读取超时时放弃摘要，让身份确认继续完成。"""
        from app.office import canonical_name, office_policy

        deadline = monotonic() + 0.12
        try:
            office = office_policy(self.workspace)
            uri = self.path.resolve().as_uri() + '?mode=ro'
            with closing(sqlite3.connect(uri, uri=True, timeout=0)) as conn:
                conn.set_progress_handler(lambda: monotonic() >= deadline, 250)
                # 有人工覆盖时以该值为准；显式置空的负责人不能回落到旧分派。
                groups = conn.execute("""
                    WITH ledger(sales, closed, base, changes) AS (
                        SELECT 0, '已解决', base_json, override_json FROM items
                        UNION ALL
                        SELECT 1, '完成验收', base_json, override_json FROM after_sales
                    ), effective AS (
                        SELECT sales, closed,
                            CASE WHEN json_type(changes, '$.status') IS NULL THEN json_extract(base, '$.status')
                                 ELSE json_extract(changes, '$.status') END AS status,
                            CASE WHEN json_type(changes, '$.owner') IS NULL THEN json_extract(base, '$.owner')
                                 ELSE json_extract(changes, '$.owner') END AS owner,
                            CASE WHEN json_type(changes, '$.include_in_total') IS NULL THEN json_extract(base, '$.include_in_total')
                                 ELSE json_extract(changes, '$.include_in_total') END AS counted
                        FROM ledger
                    )
                    SELECT sales, owner, count(*) FROM effective
                    WHERE status IS NOT closed AND (sales = 0 OR (counted = 1 AND status != '待并案'))
                    GROUP BY sales, owner
                """).fetchall()
        except (sqlite3.Error, OSError, ValueError):
            return None
        if monotonic() >= deadline:
            return None
        production = sum(count for sales, _, count in groups if not sales)
        after_sales = sum(count for sales, _, count in groups if sales)
        mine = (sum(count for _, owner, count in groups if canonical_name(owner, office) == office_name)
                if office_name else None)
        return {'open_total': production + after_sales, 'production_open': production,
                'after_sales_open': after_sales, 'mine_open': mine}

    def snapshot(self):
        from app.briefs import list_summary
        from app.ownership import decorate_owner
        from app.workdays import priority
        from app.office import office_policy
        office = office_policy(self.workspace)
        from app.normalize import _stage_closures
        registered_confirmations = _stage_closures()
        work_path = self.workspace / "private" / "work_completions.json"
        registered_work = json.loads(work_path.read_text("utf-8-sig")) if work_path.is_file() else {}
        with self.connect() as conn:
            meta = conn.execute("SELECT value_json FROM metadata WHERE key='snapshot'").fetchone()
            result = json.loads(meta[0]) if meta else {"version": "0.2.0", "coverage": {}, "period": {}, "generated_at": None}
            brief_row = conn.execute("SELECT value_json FROM metadata WHERE key='list_summaries'").fetchone()
            briefs = json.loads(brief_row[0]) if brief_row else {}
            items = []
            for row in conn.execute("SELECT * FROM items"):
                base, overrides = json.loads(row["base_json"]), json.loads(row["override_json"])
                source_progress = base.get("progress_at")
                manual_evidence = overrides.pop("manual_evidence", [])
                source_last_seen = base["last_seen"]
                base.update(overrides)
                if source_progress and (not base.get("progress_at") or later_time(source_progress, base.get("progress_at")) == source_progress):
                    base["progress_at"] = source_progress
                base["source_last_seen"] = source_last_seen
                if isinstance(base.get("review_state"), str):
                    base["review_state"] = base["review_state"].replace("副厂", "李睿琪")
                if overrides.get("manual_updated_at"):
                    base["last_seen"] = later_time(source_last_seen, overrides["manual_updated_at"])
                base["evidence"] = base.get("evidence", []) + manual_evidence
                registered = registered_confirmations.get(base["id"])
                if registered and any(e.get("locator") == registered.get("locator") and
                                      e.get("time") == registered.get("time") and
                                      e.get("text") == registered.get("text") for e in base["evidence"]):
                    existing_confirmation = base.get("stage_confirmation")
                    if not existing_confirmation or later_time(registered["time"], existing_confirmation["time"]) == registered["time"]:
                        base["stage_confirmation"] = {key: registered[key] for key in ("time", "locator", "scope")}
                reported = registered_work.get(base["id"])
                if reported and any(e.get("locator") == reported.get("locator") and
                                    e.get("time") == reported.get("time") and
                                    e.get("text") == reported.get("text") for e in base["evidence"]):
                    existing_completion = base.get("work_completion")
                    if not existing_completion or later_time(reported["time"], existing_completion["time"]) == reported["time"]:
                        base["work_completion"] = {key: reported[key] for key in ("time", "locator", "scope")}
                base["list_summary"] = list_summary(base, briefs.get(base["id"]))
                base["priority"] = priority(base)
                decorate_owner(base, overrides, office=office)
                items.append(base)
            result["items"] = sorted(items, key=lambda i: (i["status"] == "已解决", not i["priority"]["urgent"], i["last_seen"]), reverse=False)
            if result.get("coverage", {}).get("limitations"):
                result["coverage"]["limitations"] = [str(note).replace("副厂", "李睿琪") for note in result["coverage"]["limitations"]]
            result["team"] = {"跟单": ["张英", "银小芹"], "机械设计": ["王星", "郭逸", "张利伟"], "李睿琪": ["本人绘图 / 协调"]}
            result["office_staff"] = office["names"]
            return result

    def set_list_summaries(self, summaries):
        """本地整理流程保存展示摘要；内容变化后由指纹自动使旧摘要失效。"""
        from app.briefs import summary_fingerprint
        items = {item["id"]: item for item in self.snapshot()["items"]}
        if not isinstance(summaries, dict) or any(
                item_id not in items or not isinstance(text, str) or not text.strip() or len(text) > 80
                for item_id, text in summaries.items()):
            raise ValueError("清单摘要需对应已有事项，每条1至80个字符")
        with self.connect() as conn:
            row = conn.execute("SELECT value_json FROM metadata WHERE key='list_summaries'").fetchone()
            saved = json.loads(row[0]) if row else {}
            saved.update({item_id: {"text": text.strip(), "fingerprint": summary_fingerprint(items[item_id])}
                          for item_id, text in summaries.items()})
            conn.execute("INSERT OR REPLACE INTO metadata VALUES('list_summaries',?)",
                         (json.dumps(saved, ensure_ascii=False),))

    def update_item(self, item_id, changes, username):
        changes = dict(changes or {})
        has_expected = "expected_updated_at" in changes
        expected_updated_at = changes.pop("expected_updated_at", None)
        with self.connect() as conn:
            actor = conn.execute("SELECT username,role,display_name FROM users WHERE username=? AND active=1", (username,)).fetchone()
        if not actor:
            raise ValueError("操作账号无效")
        is_admin = actor["role"] == "admin"
        from app.permissions import permission_profile, require_item_edit, ItemPermissionError
        if not permission_profile(dict(actor), self.workspace)['can_write']:
            raise ItemPermissionError("该账号仅有查看权限")
        allowed = {"owner", "owner_confirmation", "deadline", "status", "closure_scope", "closure_note"}
        if not changes or set(changes) - allowed:
            raise ValueError("只支持负责人、期限、状态和关闭依据")
        if "status" in changes and changes["status"] not in STATUSES:
            raise ValueError("状态无效")
        if any(v is not None and not isinstance(v, str) for v in changes.values()):
            raise ValueError("字段必须为文字或空值")
        if has_expected and expected_updated_at is not None and not isinstance(expected_updated_at, str):
            raise ValueError("字段必须为文字或空值")
        for key, limit in [("owner", 80), ("deadline", 200), ("closure_scope", 2000), ("closure_note", 2000)]:
            if len(changes.get(key) or "") > limit:
                raise ValueError("字段内容过长")
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
            if not row:
                raise KeyError("事项不存在")
            base, overrides = json.loads(row["base_json"]), json.loads(row["override_json"])
            if has_expected and (overrides.get("manual_updated_at") or "") != (expected_updated_at or ""):
                raise ConflictError("该事项已被其他人员更新，请刷新后再保存")
            actor = require_item_edit(conn, username, base, overrides, changes, self.workspace)
            from app.ownership import manual_owner
            from app.office import office_policy
            manual_owner(base, overrides, changes, {"username": username, "display_name": actor["display_name"]}, office=office_policy(self.workspace))
            stamp = now()
            note = changes.pop("closure_note", "") or ""
            if note.strip() in {"好", "好的", "收到", "OK", "ok", "安排", "已阅", "查看"}:
                raise ValueError("请填写实际处理内容，收悉或安排不能重新计时")
            if note.strip():
                overrides["progress_at"] = stamp
                overrides.setdefault("progress_notes", []).append({"time": stamp, "username": username, "name": actor["display_name"], "note": note.strip()})
            current_status = overrides.get("status", base["status"])
            current_scope = overrides.get("closure_scope", base.get("closure_scope"))
            target_status = changes.get("status", current_status)
            newly_closed = (current_status != "已解决" and target_status == "已解决")
            changing_closed_scope = (current_status == "已解决" and target_status == "已解决" and "closure_scope" in changes and changes["closure_scope"] != current_scope)
            if newly_closed or changing_closed_scope:
                existing_closed_at = overrides.get("closed_at", base.get("closed_at"))
                if newly_closed or not existing_closed_at:
                    changes["closed_at"] = stamp
                changes["review_state"] = "李睿琪已复核" if is_admin else "员工手工补录完成"
                changes["completion_source"] = "manual"
                changes["completed_by"] = username
                changes["completed_by_name"] = actor["display_name"]
                changes["closure_scope"] = changes.get("closure_scope") or (current_scope if current_status == "已解决" else None) or ("仅本事项所述工作，人工补录完成；以完成说明为准" if note.strip() else "仅本事项所述工作，人工标记完成；未填写补充说明")
                overrides.setdefault("manual_evidence", []).append({"locator": "manual:" + uuid.uuid4().hex, "time": stamp, "sender": actor["display_name"], "text": note.strip() or "看板人工标记已完成，未填写补充说明；不代表聊天确认或客户验收"})
            elif "status" in changes and target_status != "已解决":
                changes["closed_at"] = None
                changes["completion_source"] = None
                changes["completed_by"] = None
                changes["completed_by_name"] = None
                if "closure_scope" not in changes:
                    changes["closure_scope"] = None
                changes["review_state"] = "李睿琪人工更新" if is_admin else "处理人员更新，待李睿琪复核"
            elif note.strip():
                overrides.setdefault("manual_evidence", []).append({"locator": "manual:" + uuid.uuid4().hex, "time": stamp, "sender": actor["display_name"], "text": note.strip()})
            overrides.update(changes)
            overrides["manual_updated_at"] = stamp
            conn.execute("UPDATE items SET override_json=? WHERE id=?", (json.dumps(overrides, ensure_ascii=False), item_id))
            conn.execute("INSERT INTO audit(time,username,action,item_id,details_json) VALUES(?,?,?,?,?)", (stamp, username, "update_item", item_id, json.dumps({**changes, "closure_note": note}, ensure_ascii=False)))
        return next(i for i in self.snapshot()["items"] if i["id"] == item_id)

    def add_item(self, data, username):
        title = (data.get("title") or "").strip()
        category = data.get("category", "任务")
        summary = (data.get("summary") or "").strip()
        owner, deadline = data.get("owner") or None, data.get("deadline") or None
        if not title or len(title) > 160 or category not in {"问题", "任务", "资料", "确认"}:
            raise ValueError("请填写有效标题和事项分类")
        if len(summary) > 4000 or len(owner or "") > 80 or len(deadline or "") > 200:
            raise ValueError("事项内容过长")
        timestamp, item_id = now(), "MANUAL-" + uuid.uuid4().hex
        item = {"id": item_id, "title": title, "category": category, "status": "待处理", "owner": owner,
                "deadline": deadline, "first_seen": timestamp, "last_seen": timestamp, "summary": summary,
                "next_step": "按已登记要求落实处理、完成后提交验证", "source_id": "manual", "group": "手工登记",
                "evidence": [{"locator": "manual:" + uuid.uuid4().hex, "time": timestamp, "sender": username,
                              "text": summary or "李睿琪手工登记本事项"}], "closure_scope": None,
                "review_state": "李睿琪手工登记", "closed_at": None}
        with self.connect() as conn:
            if owner:
                from app.ownership import manual_owner
                actor = conn.execute("SELECT display_name FROM users WHERE username=?", (username,)).fetchone()
                ownership = {"owner": owner, "owner_confirmation": "confirmed"}
                from app.office import office_policy
                manual_owner(item, {}, ownership, {"username": username, "display_name": actor[0] if actor else username}, office=office_policy(self.workspace))
                item.update(ownership)
            conn.execute("INSERT INTO items(id,base_json) VALUES(?,?)", (item_id, json.dumps(item, ensure_ascii=False)))
            conn.execute("INSERT INTO audit(time,username,action,item_id,details_json) VALUES(?,?,?,?,?)",
                         (timestamp, username, "add_item", item_id, json.dumps({"title": title}, ensure_ascii=False)))
        return item
