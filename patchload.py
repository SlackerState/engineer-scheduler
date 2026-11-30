"""热更新（小更新包）：启动时从数据目录加载新版本的代码和界面，不用替换整个程序。

打包好的程序（底座）= Python、第三方库、启动入口（main.py、本文件）+ 当时的 backend/ 和 ui/。
小更新包只有 backend/*.py、ui/ 和 patch.json（版本号、底座指纹），解压在 数据目录/patches/<版本>/。
底座指纹见 tools/patch_tool.py：依赖清单、启动入口、代码用到的外部模块有变化，指纹就变，旧底座不能用新的小包，
在线更新会改走完整安装包。

启动时（pick）：state.json 记着当前用哪个小包（current）、上一个能用的（previous）、坏掉的（bad）。
新装的小包先是「待确认」（pending），界面打开（bootstrap 成功）后 confirm() 标为正常；连续 MAX_TRIES 次启动都没打开界面，
就退回上一个能用的版本，这个版本以后不再用。小包的代码一加载就出错的，main.py 当场退回（fail_current）。
本文件不在小包里，改它要发完整安装包。
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import sys
from pathlib import Path

PACKAGE = "backend"
MAX_TRIES = 2


def data_dir() -> Path:
    """同 backend.db.app_dir（这里不能导入 backend）。"""
    override = os.environ.get("ES_DATA_DIR")
    if override:
        d = Path(override)
    elif sys.platform == "win32":
        d = Path(os.environ.get("APPDATA", Path.home())) / "EngineerScheduler"
    elif sys.platform == "darwin":
        d = Path.home() / "Library" / "Application Support" / "EngineerScheduler"
    else:
        d = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "EngineerScheduler"
    return d


def patches_dir() -> Path:
    return data_dir() / "patches"


def ver(s: str) -> tuple:
    out = []
    for part in str(s or "").strip().lstrip("vV").split("."):
        num = "".join(ch for ch in part if ch.isdigit())
        out.append(int(num or 0))
    return tuple(out + [0] * (3 - len(out)))


def build_info(resource: Path) -> dict:
    """打包时写进程序的 build_info.json：{version, base}。开发模式没有，返回 {}（不加载小包）。
    ES_BUILD_INFO 可以指定另一个文件（本地演练热更新用）。"""
    try:
        f = Path(os.environ["ES_BUILD_INFO"]) if os.environ.get("ES_BUILD_INFO") else resource / "build_info.json"
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def read_state(root: Path | None = None) -> dict:
    try:
        return json.loads(((root or patches_dir()) / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_state(state: dict, root: Path | None = None) -> None:
    root = root or patches_dir()
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / "state.json.tmp"
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, root / "state.json")


def usable(version: str, info: dict, root: Path | None = None) -> Path | None:
    """这个版本的小包能不能在当前底座上用：目录在、底座指纹一致、比底座自带的版本新、没被标为坏的。"""
    if not version or not info.get("base"):
        return None
    root = root or patches_dir()
    d = root / version
    try:
        meta = json.loads((d / "patch.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if meta.get("base") != info["base"] or ver(meta.get("version")) <= ver(info.get("version")):
        return None
    if version in read_state(root).get("bad", []) or not (d / PACKAGE / "__init__.py").exists():
        return None
    return d


def pick(info: dict, root: Path | None = None) -> Path | None:
    """启动时选用哪个小包（没有可用的返回 None，用底座自带的）。待确认的小包每次启动记一次，次数用完就退回。"""
    root = root or patches_dir()
    st = read_state(root)
    cur = st.get("current")
    if cur and st.get("pending"):
        if st.get("tries", 0) >= MAX_TRIES:
            st = _fall_back(st)
            cur = st.get("current")
        else:
            st["tries"] = st.get("tries", 0) + 1
        write_state(st, root)
    return usable(cur, info, root) if cur else None


def _fall_back(st: dict) -> dict:
    bad = st.get("current")
    st["bad"] = sorted(set(st.get("bad", [])) | {bad}) if bad else st.get("bad", [])
    st["current"] = st.pop("previous", None)
    st["pending"] = False
    st["tries"] = 0
    st["fell_back"] = bad
    return st


def fail_current(root: Path | None = None) -> None:
    """小包的代码一加载就出错：标为坏的，退回上一个能用的版本（下次启动生效，本次由 main.py 改用底座）。"""
    root = root or patches_dir()
    write_state(_fall_back(read_state(root)), root)


def confirm(version: str, root: Path | None = None) -> None:
    """界面已经打开：这个小包算正常。"""
    root = root or patches_dir()
    st = read_state(root)
    if st.get("current") == version and st.get("pending"):
        st["pending"] = False
        st["tries"] = 0
        write_state(st, root)


def install(version: str, root: Path | None = None) -> None:
    """下载解压好的小包设为下次启动使用（待确认），原来用的那个留作退回用。"""
    root = root or patches_dir()
    st = read_state(root)
    if st.get("current") and st.get("current") != version and not st.get("pending"):
        st["previous"] = st["current"]
    st.update(current=version, pending=True, tries=0)
    st.pop("fell_back", None)
    write_state(st, root)


class _Finder:
    """让 import backend / backend.xxx 从小包目录加载（放在 sys.meta_path 最前，先于打包进程序里的同名模块）。"""

    def __init__(self, folder: Path):
        self.folder = folder

    def find_spec(self, fullname, path=None, target=None):
        if fullname != PACKAGE and not fullname.startswith(PACKAGE + "."):
            return None
        parts = fullname.split(".")
        base = self.folder.joinpath(*parts)
        if (base / "__init__.py").exists():
            return importlib.util.spec_from_file_location(fullname, base / "__init__.py",
                                                          submodule_search_locations=[str(base)])
        if base.with_suffix(".py").exists():
            return importlib.util.spec_from_file_location(fullname, base.with_suffix(".py"))
        return None


_finder: _Finder | None = None


def activate(folder: Path) -> None:
    global _finder
    _finder = _Finder(folder)
    sys.meta_path.insert(0, _finder)


def deactivate() -> None:
    """退回底座：去掉加载器，清掉已经从小包载入的模块。"""
    global _finder
    if _finder in sys.meta_path:
        sys.meta_path.remove(_finder)
    _finder = None
    for name in [n for n in sys.modules if n == PACKAGE or n.startswith(PACKAGE + ".")]:
        del sys.modules[name]
