"""在隔离测试库中通过合成公司身份建立钉钉会话。"""
import json

from app.dingtalk_login import DingTalkLogin
from app.store import digest, now


def member_session(server, username):
    ding = server.dingtalk
    if not ding.enabled:
        path = server.store.private / "dingtalk" / (server.store.path.stem + ".json")
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({
            "enabled": True, "corp_id": "syntheticcorp", "client_id": "syntheticclient",
            "client_secret": "synthetic-application-secret",
            "redirect_uri": f"http://127.0.0.1:{server.server_port}/auth/dingtalk/callback",
        }), "utf-8")
        server.dingtalk = ding = DingTalkLogin(server.store)
    subject = "fixture-identity-" + username
    with server.store.connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO dingtalk_identities VALUES(?,?,?,?)",
            (ding.config["corp_id"], digest(subject), username, now()),
        )
    return ding.finish_identity(subject)["session"]
