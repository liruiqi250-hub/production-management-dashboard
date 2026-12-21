"""公司看板公网接入 V1.0.2。登录后维护固定回环网关和独立 HTTP/2 隧道。"""
import hashlib
import http.client
import json
import msvcrt
import os
from pathlib import Path
import socket
import subprocess
import time


APP = Path(__file__).resolve().parent
ROOT = APP.parents[1]
DATA = ROOT / 'private' / 'remote_access' / 'company'
EDGE = ROOT / 'vendor' / 'cloudflared' / 'cloudflared.exe'
NODE = Path(r'F:\CodexData\ServiceRuntimes\node\node.exe')
FLAGS = subprocess.CREATE_NO_WINDOW


def log(message):
    path = DATA / 'guardian.log'
    if path.exists() and path.stat().st_size > 1024 * 1024:
        path.replace(DATA / 'guardian.previous.log')
    with path.open('a', encoding='utf-8') as stream:
        print(time.strftime('%Y-%m-%d %H:%M:%S'), message, file=stream)


def listening(port):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=2):
            return True
    except OSError:
        return False


def edge_ready():
    conn = http.client.HTTPConnection('127.0.0.1', 20248, timeout=3)
    try:
        conn.request('GET', '/ready')
        response = conn.getresponse()
        return response.status == 200 and json.loads(response.read(2048))['readyConnections'] > 0
    except (KeyError, ValueError, OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def run():
    expected = json.loads((ROOT / 'dependencies' / 'cloudflared.lock.json').read_text('utf-8'))['sha256']
    if hashlib.sha256(EDGE.read_bytes()).hexdigest() != expected or not NODE.is_file():
        raise RuntimeError('运行组件校验失败')
    commands = {
        18769: [str(NODE), str(APP / 'gateway.mjs')],
        20248: [str(EDGE), '--no-autoupdate', 'tunnel', '--protocol', 'http2', '--edge-ip-version', '4',
                '--metrics', '127.0.0.1:20248', '--loglevel', 'warn', '--logfile', str(DATA / 'edge.log'),
                'run', '--token-file', str(DATA / 'connector.token')],
    }
    children = {}
    disconnected = None
    environment = {key: value for key, value in os.environ.items()
                   if key.lower() not in {'http_proxy', 'https_proxy', 'all_proxy'}}
    while True:
        for port, command in commands.items():
            child = children.get(port)
            if child and child.poll() is not None:
                log(f'{port} 进程退出 {child.returncode}')
                del children[port]
                child = None
            # 启动时可以接续本次安装已运行的实例，绝不终止不属于守护进程的 PID。
            if not child and not listening(port):
                process = subprocess.Popen(command, cwd=DATA, env=environment, stdin=subprocess.DEVNULL,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=FLAGS)
                children[port] = process
                log(f'{port} 已启动 PID {process.pid}')
        edge = children.get(20248)
        if edge_ready():
            disconnected = None
        elif disconnected is None:
            disconnected = time.monotonic()
        elif edge and time.monotonic() - disconnected >= 180:
            log('HTTP/2 隧道持续离线，重启本守护进程启动的连接器')
            edge.terminate()
            edge.wait(15)
            disconnected = None
        time.sleep(10)


if __name__ == '__main__':
    with (DATA / 'guardian.lock').open('a+b') as lock:
        if not lock.tell():
            lock.write(b'0')
            lock.flush()
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise SystemExit(0)
        (DATA / 'guardian.pid').write_text(str(os.getpid()), 'ascii')
        log('V1.0.2 已启动')
        run()
