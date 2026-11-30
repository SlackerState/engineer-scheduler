"""工单工作台 —— 入口（程序文件名仍叫「工程师排班管理」，旧版本的在线更新按这个名字找新程序）。

  python main.py            打开桌面窗口（Windows 用 Edge 应用窗口，Mac 用 WKWebView）
  python main.py --web      网页模式，浏览器访问 http://127.0.0.1:8765
  python main.py --selftest 结果.json   打包自检（CI 用）
  工程师排班管理.exe --apply-update <旧进程号> <安装目录>   Windows 在线更新时由新版本自动执行
  工程师排班管理 --wait-pid <进程号>   热更新后重开：等旧进程退出再启动

这里只做一件事：选用哪份代码。数据目录里有可用的小更新包（见 patchload.py）就用它的 backend/ 和 ui/，
否则用打包进程序的。真正的启动逻辑在 backend/app.py（可以热更新）；本文件和 patchload.py 改了要发完整安装包。
"""
from __future__ import annotations

import os
import sys
import time
import traceback
from pathlib import Path

import patchload


def resource_dir() -> Path:
    # PyInstaller 打包后资源解压到 sys._MEIPASS
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def wait_pid(pid: int, timeout: float = 60) -> None:
    """等指定进程退出（热更新重开时等旧程序关掉，免得两个同时在跑）。"""
    if sys.platform == "win32":
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if h:
            k32.WaitForSingleObject(h, int(timeout * 1000))
            k32.CloseHandle(h)
        return
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.3)


def _log(msg: str) -> None:
    try:
        d = patchload.patches_dir()
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "patch.log", "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


def main():
    argv = sys.argv[1:]
    if "--wait-pid" in argv:
        i = argv.index("--wait-pid")
        wait_pid(int(argv[i + 1]))
        del argv[i:i + 2]
        sys.argv[1:] = argv
    res = resource_dir()
    info = patchload.build_info(res)
    ui = res / "ui"
    folder = None
    # 打包自检、Windows 完整更新的替换步骤只用程序自带的代码
    if not ({"--selftest", "--apply-update"} & set(argv)):
        folder = patchload.pick(info)
    while folder:
        patchload.activate(folder)
        try:
            import backend.app  # noqa: F401  先把小包的代码全部载入一遍，出错就当场退回
            import backend.api  # noqa: F401
            if (folder / "ui" / "index.html").exists():
                ui = folder / "ui"
            _log(f"使用小更新包 {folder.name}（底座 {info.get('version')}）")
            break
        except Exception:
            _log(f"小更新包 {folder.name} 加载出错，退回：\n{traceback.format_exc()}")
            patchload.fail_current()  # 标为坏的，退回上一个能用的小包（没有就用底座）
            patchload.deactivate()
            folder = patchload.pick(info)
    # 给后台看：底座版本、正在用的小包、底座指纹（在线更新据此决定下小包还是完整安装包）
    os.environ["ES_BUNDLE_VERSION"] = info.get("version", "")
    os.environ["ES_BASE"] = info.get("base", "")
    os.environ["ES_PATCH_VERSION"] = folder.name if folder else ""
    from backend.app import run
    run(resource=res, ui=ui)


if __name__ == "__main__":
    main()
