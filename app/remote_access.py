"""可选HTTPS网关：仅本机显式配置的回环连接及专用密钥可声明外网来源。"""
import hmac
import ipaddress
import json
import re
from urllib.parse import urlsplit

_HOST_PATTERN = re.compile(r'[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?')
_SECRET_PATTERN = re.compile(r'[A-Za-z0-9_-]{43,128}')
_COMPANY_CONST = re.compile(r"const\s+company\s*=\s*['\"](https://[^'\"]+)['\"]\s*;")
_UPSTREAM_CONST = re.compile(r"const\s+upstream\s*=\s*['\"](https://[^'\"]+)['\"]\s*;")


def _parse_https_origin(value):
    """校验严格 HTTPS 域名入口（无路径、无端口、非 IP）。"""
    if not isinstance(value, str):
        return None
    parsed = urlsplit(value)
    if (parsed.scheme != 'https' or not parsed.hostname or '.' not in parsed.hostname
            or parsed.username or parsed.password or parsed.port not in (None, 443)
            or parsed.path or parsed.query or parsed.fragment
            or not _HOST_PATTERN.fullmatch(parsed.hostname)):
        return None
    try:
        ipaddress.ip_address(parsed.hostname)
        return None
    except ValueError:
        return value


def _company_gateway_origin(store, upstream_origin):
    """当本机已部署公司公网网关与独立隧道且匹配当前上游源站时，返回公司入口域名。"""
    gateway_script = store.workspace / 'automation' / 'company-gateway' / 'gateway.mjs'
    company_token = store.private / 'remote_access' / 'company' / 'connector.token'
    if not gateway_script.is_file() or not company_token.is_file():
        return None
    try:
        script_text = gateway_script.read_text('utf-8-sig')
    except OSError:
        return None
    company_match = _COMPANY_CONST.search(script_text)
    upstream_match = _UPSTREAM_CONST.search(script_text)
    if not company_match or not upstream_match:
        return None
    if _parse_https_origin(upstream_match.group(1)) != upstream_origin:
        return None
    return _parse_https_origin(company_match.group(1))


class RemoteGateway:
    def __init__(self, store):
        self.origin = None
        self.secret = None
        self.notification_origin = None
        path = store.private / 'remote_access' / (store.path.stem + '.json')
        try:
            value = json.loads(path.read_text('utf-8-sig'))
            if value.get('enabled') is not True:
                return
            origin = _parse_https_origin(value['public_origin'])
            secret = value['gateway_secret']
            if not origin or not isinstance(secret, str) or not _SECRET_PATTERN.fullmatch(secret):
                return
            self.origin, self.secret = origin, secret
            if 'notification_origin' in value:
                self.notification_origin = _parse_https_origin(value.get('notification_origin'))
            else:
                self.notification_origin = _company_gateway_origin(store, origin) or origin
        except (OSError, ValueError, KeyError, TypeError):
            return

    def verify(self, client_ip, headers):
        if not self.origin or not ipaddress.ip_address(client_ip).is_loopback:
            return None
        key = headers.get('X-Dino-Gateway-Key', '')
        claimed = headers.get('X-Dino-Public-Origin', '')
        if not isinstance(key, str) or not key.isascii() or not hmac.compare_digest(key, self.secret) or claimed != self.origin:
            return None
        return self.origin
