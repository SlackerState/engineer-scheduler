"""界面语言：中文 / English。

词典是 ui/i18n/en.json（中文原文 → 英文），界面（i18next）和后台共用同一份：
界面在 bootstrap 时拿到词典；后台返回给界面的提示、错误信息用 tr() 翻译。
原文里的 {{名字}} 是占位符，tr("共 {{n}} 单", n=3) → 中文「共 3 单」/ 英文「3 orders」。
没翻译到的照原文（中文）显示，不会空白。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

LANGS = ("zh", "en")
_lang = "zh"
_en: dict[str, str] | None = None


def _dict_path() -> Path:
    # PyInstaller 打包后资源在 sys._MEIPASS；开发时在仓库根目录
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return root / "ui" / "i18n" / "en.json"


def en_dict() -> dict[str, str]:
    global _en
    if _en is None:
        try:
            _en = json.loads(_dict_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _en = {}
    return _en


def set_lang(lang: str) -> str:
    global _lang
    _lang = lang if lang in LANGS else "zh"
    return _lang


def lang() -> str:
    return _lang


def join(items) -> str:
    """列举几样东西：中文用顿号，英文用逗号。"""
    return (", " if _lang == "en" else "、").join(str(x) for x in items)


def tr(text: str, **kw) -> str:
    s = en_dict().get(text, text) if _lang == "en" else text
    if kw:
        s = re.sub(r"\{\{\s*(\w+)\s*\}\}", lambda m: str(kw.get(m.group(1), m.group(0))), s)
    return s
