"""工作台连服务器上的 WorkPal 同步服务端（wpservice.py）：经 SSH 隧道调它的接口，查看状态、立即同步、重试、改设置、登录。

服务端只监听服务器本机 127.0.0.1:8766，不对外开端口；这里起一个 ssh -N -L 本机端口:127.0.0.1:8766 的隧道
（Mac、Windows 10 以上都自带 ssh），用设置里的服务器地址（如 ubuntu@1.2.3.4）和密钥文件。
"""
from __future__ import annotations

import socket
import subprocess
import sys
import threading
import time

import httpx

from .i18n import tr

REMOTE_PORT = 8766


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Remote:
    def __init__(self, get_settings):
        self.get_settings = get_settings
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._port = 0
        self._key = ()

    def target(self) -> str:
        return (self.get_settings().get("wp_server") or "").strip()

    def configured(self) -> bool:
        return bool(self.target())

    def _tunnel(self) -> int:
        s = self.get_settings()
        key = (self.target(), (s.get("wp_server_key") or "").strip())
        with self._lock:
            if self._proc and self._proc.poll() is None and self._key == key:
                return self._port
            self.close()
            port = _free_port()
            cmd = ["ssh", "-N", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=30",
                   "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=15",
                   "-L", f"{port}:127.0.0.1:{REMOTE_PORT}"]
            if key[1]:
                cmd += ["-i", key[1]]
            cmd.append(key[0])
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                        creationflags=flags)
            except FileNotFoundError as e:
                raise RuntimeError(tr('这台电脑上没有 ssh 命令，连不了服务器')) from e
            deadline = time.time() + 20
            while time.time() < deadline:
                if proc.poll() is not None:
                    err = (proc.stderr.read() or b"").decode("utf-8", "replace").strip().splitlines()
                    raise RuntimeError(tr('连不上服务器 {{target}}：{{err}}', target=key[0], err=err[-1] if err else proc.returncode))
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=1):
                        break
                except OSError:
                    time.sleep(0.3)
            else:
                proc.kill()
                raise RuntimeError(tr('连服务器 {{target}} 超时', target=key[0]))
            self._proc, self._port, self._key = proc, port, key
            return port

    def call(self, method: str, *args, timeout: float = 60):
        for attempt in (1, 2):
            port = self._tunnel()
            try:
                r = httpx.post(f"http://127.0.0.1:{port}/api/{method}", json=list(args), timeout=timeout, trust_env=False)
                break
            except httpx.TransportError as e:
                self.close()  # 隧道通了但服务端没在运行，或隧道断了：重连一次
                if attempt == 2:
                    raise RuntimeError(tr('服务器上的同步服务没有响应（{{e}}），请检查服务是否在运行', e=e)) from e
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(data.get("error") or tr('服务器返回错误'))
        return data.get("result")

    def close(self):
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None
