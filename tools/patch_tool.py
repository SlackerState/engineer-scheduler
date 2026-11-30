"""打包时用：底座指纹、build_info.json、小更新包。

底座指纹（base）：依赖清单 requirements.txt、启动入口 main.py / patchload.py、backend 代码用到的外部模块（import 的
标准库、第三方库）。这些都没变，新代码才能在旧底座上跑：小更新包不含 Python 和第三方库，打包时也只打进当时用到的模块。
任何一项变了，指纹就变，在线更新会改走完整安装包。换行符统一成 \\n 再算（Windows 上 git 检出可能是 \\r\\n）。

  python tools/patch_tool.py base                 打印底座指纹
  python tools/patch_tool.py info  <输出文件>      写 build_info.json（{version, base}，打进安装包）
  python tools/patch_tool.py patch <输出目录>      写 EngineerScheduler-patch.zip（backend/*.py、ui/、patch.json）
                                                  和 EngineerScheduler-patch.json（版本、指纹、SHA-256、大小，在线更新时先下这个）
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATCH_ZIP = "EngineerScheduler-patch.zip"
PATCH_JSON = "EngineerScheduler-patch.json"
BASE_FILES = ("requirements.txt", "main.py", "patchload.py")


def _text(p: Path) -> bytes:
    return p.read_bytes().replace(b"\r\n", b"\n")


def external_imports(root: Path = ROOT) -> list[str]:
    """backend/*.py 里 import 的外部模块（完整模块名），不含 backend 自己。"""
    mods = set()
    for f in sorted((root / "backend").glob("*.py")):
        for node in ast.walk(ast.parse(_text(f).decode("utf-8"))):
            if isinstance(node, ast.Import):
                mods.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                mods.add(node.module)  # 用完整模块名：新用到同一个包里的别的子模块，打包时可能没打进去
    return sorted(m for m in mods if m.split(".")[0] not in ("backend", "__future__"))


def base(root: Path = ROOT) -> str:
    h = hashlib.sha256()
    for name in BASE_FILES:
        h.update(name.encode() + b"\0" + _text(root / name) + b"\0")
    h.update(("imports:" + ",".join(external_imports(root))).encode())
    return h.hexdigest()[:16]


def version(root: Path = ROOT) -> str:
    m = re.search(r'__version__\s*=\s*"([^"]+)"', (root / "backend/version.py").read_text(encoding="utf-8"))
    return m.group(1) if m else "0.0.0"


def patch_files(root: Path = ROOT) -> list[Path]:
    files = [p for p in sorted((root / "backend").glob("*.py"))]
    files += [p for p in sorted((root / "ui").rglob("*")) if p.is_file() and "__pycache__" not in p.parts and p.name != ".DS_Store"]
    return files


def build_patch(out: Path, root: Path = ROOT) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    meta = {"version": version(root), "base": base(root)}
    zpath = out / PATCH_ZIP
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for p in patch_files(root):
            info = zipfile.ZipInfo(p.relative_to(root).as_posix(), date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, p.read_bytes())
        z.writestr("patch.json", json.dumps(meta, ensure_ascii=False))
    data = zpath.read_bytes()
    manifest = {**meta, "name": PATCH_ZIP, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    (out / PATCH_JSON).write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    return manifest


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "base":
        print(base())
    elif cmd == "info":
        Path(sys.argv[2]).write_text(json.dumps({"version": version(), "base": base()}), encoding="utf-8")
        print(Path(sys.argv[2]).read_text(encoding="utf-8"))
    elif cmd == "patch":
        print(json.dumps(build_patch(Path(sys.argv[2])), ensure_ascii=False, indent=1))
    else:
        sys.exit(__doc__)
