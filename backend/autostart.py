"""Windows 登录后自动在后台启动（放在服务器上一直运行时用）。

写当前用户的启动项 HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run（不用管理员权限），
命令是「程序 --background」：只启动同步和本地服务、不开窗口；再双击图标会打开窗口连到这个已在运行的程序。
服务器要在没人登录时也运行，可以设成自动登录，或改用「任务计划程序」→「不管用户是否登录都要运行」（见 README）。
"""
from __future__ import annotations

import sys
from pathlib import Path

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
NAME = "EngineerScheduler"


def supported() -> bool:
    return sys.platform == "win32"


def command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --background'
    main = Path(__file__).resolve().parent.parent / "main.py"
    return f'"{sys.executable}" "{main}" --background'


def set_enabled(on: bool):
    if not supported():
        return
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, NAME, 0, winreg.REG_SZ, command())
        else:
            try:
                winreg.DeleteValue(k, NAME)
            except FileNotFoundError:
                pass
