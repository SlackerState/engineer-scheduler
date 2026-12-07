"""工作台连服务器上的 WorkPal 同步服务端（wpservice.py）：经 SSH 隧道调它的接口，查看状态、立即同步、重试、改设置、登录。

服务端只监听服务器本机 127.0.0.1:8766，不对外开端口；这里起一个 ssh -N -L 本机端口:127.0.0.1:8766 的隧道
（Mac、Windows 10 以上都自带 ssh），用设置里的服务器地址（如 ubuntu@1.2.3.4）和密钥文件。
Windows 上的 ssh 不肯用别的用户也能读的私钥（桌面等目录常继承别人的权限，只报 Permission denied (publickey)），
所以先把密钥复制到软件数据目录、换成 LF 换行，并把权限收紧到只有当前用户能读。
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
from pathlib import Path
import threading
import time

import httpx

from .i18n import tr
from .db import app_dir

REMOTE_PORT = 8766
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def private_key_copy(src: str, dest_dir: Path | None = None) -> str:
    """Windows：把密钥复制成只有当前用户能读的文件（内容没变就不重写），返回给 ssh 用的路径。其他系统原样返回。"""
    if sys.platform != "win32":
        return src
    data = Path(src).read_bytes().replace(b"\r\n", b"\n")
    if not data.endswith(b"\n"):
        data += b"\n"
    dest = (dest_dir or app_dir()) / "ssh-key"
    if dest.exists() and dest.read_bytes() == data:
        return str(dest)
    if dest.exists():  # 旧文件是只读的，先放开再覆盖
        subprocess.run(["icacls", str(dest), "/reset"], capture_output=True, creationflags=_NO_WINDOW)
        dest.chmod(0o666)
        dest.unlink()
    dest.write_bytes(data)
    # 只留当前用户：去掉继承的权限，按 SID 授权（中文系统、域账号都不用管名字），再删掉常见的「其他人」
    # （OWNER RIGHTS、CREATOR OWNER、Everyone、Authenticated Users、Users、INTERACTIVE），Windows 的 ssh 才肯用
    who = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, creationflags=_NO_WINDOW)
    sid = who.stdout.decode("ascii", "ignore").strip().split(",")[-1].strip('" \r\n')
    if not sid.startswith("S-"):
        raise RuntimeError(tr('改密钥文件权限失败：{{err}}', err="whoami"))
    for args in (["/inheritance:r"], ["/grant:r", f"*{sid}:F"],
                 ["/remove:g", "*S-1-3-4", "*S-1-3-0", "*S-1-1-0", "*S-1-5-11", "*S-1-5-32-545", "*S-1-5-4"]):
        r = subprocess.run(["icacls", str(dest), *args], capture_output=True, creationflags=_NO_WINDOW)
        if r.returncode:
            raise RuntimeError(tr('改密钥文件权限失败：{{err}}',
                                  err=(r.stdout + r.stderr).decode("utf-8", "replace").strip()[:300]))
    return str(dest)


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
                if not Path(key[1]).is_file():
                    raise RuntimeError(tr('找不到密钥文件：{{path}}', path=key[1]))
                cmd += ["-i", private_key_copy(key[1]), "-o", "IdentitiesOnly=yes"]
            cmd.append(key[0])
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                        creationflags=_NO_WINDOW)
            except FileNotFoundError as e:
                raise RuntimeError(tr('这台电脑上没有 ssh 命令，连不了服务器')) from e
            deadline = time.time() + 20
            while time.time() < deadline:
                if proc.poll() is not None:
                    err = (proc.stderr.read() or b"").decode("utf-8", "replace").strip()
                    raise RuntimeError(tr('连不上服务器 {{target}}：{{err}}', target=key[0], err=err[-800:] or proc.returncode))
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
