"""热更新自测（CI 在打包后运行，也可以本地演练）：

  python tools/patch_selftest.py <程序> [--e2e]

<程序>：打包后的可执行文件（Windows 的 exe、Mac 的 .app/Contents/MacOS/xxx）；本地演练可以写 "python main.py"
（这时用 ES_BUILD_INFO 模拟打包信息）。
1. 加载：数据目录里放一个 99.0.1 的小更新包（待确认），启动 → 界面接口返回的版本是 99.0.1，小包被标为正常
2. 退回：再放一个代码有错的 99.0.2 → 启动后自动退回 99.0.1，99.0.2 记为坏的
3. --e2e（只能用打包后的程序）：本地假发布页提供 99.0.3 的小更新包 → 检查更新是小更新 → 下载校验 → 重启更新
   → 新进程用上 99.0.3（Windows 看重开后的接口，Mac 看 patch.log）
全部通过打印「热更新测试正常」。
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT))
import patch_tool  # noqa: E402


def make_patch(version: str, out: Path, broken: bool = False) -> dict:
    """在临时副本里把版本号改成 version 打一个小更新包（底座指纹和本仓库一致）。"""
    src = Path(tempfile.mkdtemp(prefix="es-patchsrc-"))
    for name in ("backend", "ui"):
        shutil.copytree(ROOT / name, src / name, ignore=shutil.ignore_patterns("__pycache__"))
    for name in patch_tool.BASE_FILES:
        shutil.copy2(ROOT / name, src / name)
    (src / "backend/version.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    if broken:
        with open(src / "backend/api.py", "a", encoding="utf-8") as f:
            f.write("\nraise RuntimeError(\"热更新自测：故意坏掉的小包\")\n")
    m = patch_tool.build_patch(out, src)
    shutil.rmtree(src, ignore_errors=True)
    return m


def unpack(zpath: Path, dst: Path):
    import zipfile
    with zipfile.ZipFile(zpath) as z:
        z.extractall(dst)


def call(port: int, method: str, args=None, timeout=10):
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/{method}", data=json.dumps(args or []).encode(), method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        j = json.loads(r.read())
    if not j.get("ok"):
        raise RuntimeError(j.get("error"))
    return j["result"]


def wait_boot(port: int, proc=None, seconds=90) -> dict:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"程序退出了（{proc.returncode}）")
        try:
            return call(port, "bootstrap")
        except Exception:
            time.sleep(1.5)
    raise RuntimeError("程序没有启动")


def start(cmd: list[str], data: Path, port: int, extra_env=None):
    env = dict(os.environ, ES_DATA_DIR=str(data), **(extra_env or {}))
    return subprocess.Popen(cmd + ["--web", "--port", str(port)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def stop(p):
    if p and p.poll() is None:
        p.kill()
        p.wait(10)


def state(data: Path) -> dict:
    return json.loads((data / "patches/state.json").read_text("utf-8"))


def main():
    args = [a for a in sys.argv[1:] if a != "--e2e"]
    e2e = "--e2e" in sys.argv
    cmd = args[0].split() if len(args) == 1 and " " in args[0] else args
    work = Path(tempfile.mkdtemp(prefix="es-patchtest-"))
    data = work / "data"
    pdir = data / "patches"
    extra = {}
    if not Path(cmd[0]).name.lower().startswith("python"):
        pass  # 打包后的程序：用它自带的 build_info.json
    else:
        info = work / "build_info.json"
        info.write_text(json.dumps({"version": "1.0.0", "base": patch_tool.base()}), encoding="utf-8")
        extra["ES_BUILD_INFO"] = str(info)
    ok = True

    # 1. 加载
    m1 = make_patch("99.0.1", work / "p1")
    unpack(work / "p1" / patch_tool.PATCH_ZIP, pdir / "99.0.1")
    (pdir / "state.json").write_text(json.dumps({"current": "99.0.1", "pending": True, "tries": 0}), encoding="utf-8")
    p = start(cmd, data, 8781, extra)
    try:
        boot = wait_boot(8781, p)
        v1 = boot.get("version")
    finally:
        stop(p)
    st = state(data)
    print(f"1. 加载：界面版本 {v1}，待确认 {st.get('pending')}")
    ok &= v1 == "99.0.1" and not st.get("pending")

    # 2. 退回
    make_patch("99.0.2", work / "p2", broken=True)
    unpack(work / "p2" / patch_tool.PATCH_ZIP, pdir / "99.0.2")
    st.update(current="99.0.2", previous="99.0.1", pending=True, tries=0)
    (pdir / "state.json").write_text(json.dumps(st), encoding="utf-8")
    p = start(cmd, data, 8782, extra)
    try:
        boot = wait_boot(8782, p)
        v2, msg = boot.get("version"), (boot.get("update_result") or {}).get("message", "")
    finally:
        stop(p)
    st = state(data)
    print(f"2. 退回：界面版本 {v2}，坏的 {st.get('bad')}，提示「{msg}」")
    ok &= v2 == "99.0.1" and "99.0.2" in st.get("bad", []) and "99.0.2" in msg

    # 3. 在线更新走小更新包
    if e2e:
        feed = work / "feed"
        m3 = make_patch("99.0.3", feed)
        port = 18951
        (feed / "latest.json").write_text(json.dumps({"tag_name": "v99.0.3", "body": "ci", "assets": [
            {"name": patch_tool.PATCH_ZIP, "size": m3["size"], "browser_download_url": f"http://127.0.0.1:{port}/{patch_tool.PATCH_ZIP}"},
            {"name": patch_tool.PATCH_JSON, "size": 1, "browser_download_url": f"http://127.0.0.1:{port}/{patch_tool.PATCH_JSON}"},
        ]}), encoding="utf-8")
        handler = lambda *a, **k: http.server.SimpleHTTPRequestHandler(*a, directory=str(feed), **k)  # noqa: E731
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        p = start(cmd, data, 8783, dict(extra, ES_PORT="8784"))
        relaunched = False
        try:
            wait_boot(8783, p)
            call(8783, "save_settings", [{"update_api_url": f"http://127.0.0.1:{port}/latest.json", "auto_check_update": False}])
            c = call(8783, "update_check", timeout=30)
            print(f"3. 检查更新：{c.get('message')}，方式 {c.get('mode')}，大小 {c.get('size')}")
            ok &= c.get("mode") == "patch" and c.get("available")
            call(8783, "update_download")
            for _ in range(60):
                s = call(8783, "update_state")
                if s["phase"] in ("ready", "error"):
                    break
                time.sleep(1)
            print(f"   下载：{s['phase']} {s['message']}")
            ok &= s["phase"] == "ready"
            call(8783, "update_apply")
            p.wait(30)
            print(f"   旧进程已退出：{p.poll() is not None}")
            log = pdir / "patch.log"
            for _ in range(90):
                if sys.platform == "win32":
                    try:
                        relaunched = call(8784, "bootstrap").get("version") == "99.0.3"
                    except Exception:
                        pass
                else:
                    relaunched = log.exists() and "使用小更新包 99.0.3" in log.read_text("utf-8")
                if relaunched:
                    break
                time.sleep(1)
            print(f"   重开后用上 99.0.3：{relaunched}")
            ok &= relaunched
        finally:
            stop(p)
            srv.shutdown()
            # 关掉重开的那个进程：只按这次测的程序的完整路径找，不碰电脑上正在用的同名程序
            exe = str(Path(cmd[0]).resolve())
            if sys.platform == "win32":
                subprocess.run(["powershell", "-NoProfile", "-Command",
                                f"Get-CimInstance Win32_Process | Where-Object {{ $_.ExecutablePath -eq '{exe}' -or "
                                f"($_.Name -eq 'msedge.exe' -and $_.CommandLine -like '*es-ui-*') }} | "
                                "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"],
                               capture_output=True)
            else:
                subprocess.run(["pkill", "-f", exe], capture_output=True)
    print((pdir / "patch.log").read_text("utf-8") if (pdir / "patch.log").exists() else "（没有 patch.log）")
    shutil.rmtree(work, ignore_errors=True)
    if not ok:
        print("热更新测试失败")
        sys.exit(1)
    print("热更新测试正常")


if __name__ == "__main__":
    main()
