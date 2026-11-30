"""热更新（小更新包）。运行：python -m unittest discover tests"""
import hashlib
import json
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import patchload

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import patch_tool  # noqa: E402

INFO = {"version": "1.30.0", "base": "abc"}


class Loader(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def add(self, version, base="abc"):
        d = self.root / version
        (d / "backend").mkdir(parents=True)
        (d / "backend/__init__.py").write_text("")
        (d / "patch.json").write_text(json.dumps({"version": version, "base": base}))

    def test_uses_newer_patch_for_same_base(self):
        self.add("1.30.1")
        patchload.install("1.30.1", self.root)
        self.assertEqual(patchload.pick(INFO, self.root), self.root / "1.30.1")

    def test_ignores_patch_for_other_base_or_not_newer(self):
        # 底座变了（依赖、启动入口不同）或完整安装包已经更新：小包不能用
        self.add("1.30.1", base="other")
        patchload.install("1.30.1", self.root)
        self.assertIsNone(patchload.pick(INFO, self.root))
        self.add("1.29.9")
        patchload.install("1.29.9", self.root)
        self.assertIsNone(patchload.pick(INFO, self.root))

    def test_falls_back_when_window_never_opens(self):
        # 新小包连续 MAX_TRIES 次启动都没打开界面：退回上一个能用的，这个记为坏的
        self.add("1.30.1"); self.add("1.30.2")
        patchload.install("1.30.1", self.root)
        patchload.confirm("1.30.1", self.root)
        patchload.install("1.30.2", self.root)
        for _ in range(patchload.MAX_TRIES):
            self.assertEqual(patchload.pick(INFO, self.root).name, "1.30.2")
        self.assertEqual(patchload.pick(INFO, self.root).name, "1.30.1")
        st = patchload.read_state(self.root)
        self.assertEqual((st["bad"], st["fell_back"], st["pending"]), (["1.30.2"], "1.30.2", False))

    def test_confirmed_patch_stays(self):
        self.add("1.30.1")
        patchload.install("1.30.1", self.root)
        patchload.pick(INFO, self.root)
        patchload.confirm("1.30.1", self.root)
        for _ in range(5):
            self.assertEqual(patchload.pick(INFO, self.root).name, "1.30.1")

    def test_load_error_goes_back_to_previous(self):
        self.add("1.30.1"); self.add("1.30.2")
        patchload.install("1.30.1", self.root); patchload.confirm("1.30.1", self.root)
        patchload.install("1.30.2", self.root)
        patchload.fail_current(self.root)
        self.assertEqual(patchload.pick(INFO, self.root).name, "1.30.1")
        patchload.fail_current(self.root)  # 上一个也坏了：用程序自带的
        self.assertIsNone(patchload.pick(INFO, self.root))

    def test_cleanup_after_full_update(self):
        from backend.updater import cleanup_patches
        self.add("1.30.1"); self.add("1.30.2"); self.add("1.29.0")
        patchload.install("1.30.1", self.root); patchload.confirm("1.30.1", self.root)
        patchload.install("1.30.2", self.root)
        cleanup_patches("1.30.0", self.root)
        self.assertEqual(sorted(d.name for d in self.root.iterdir() if d.is_dir()), ["1.30.1", "1.30.2"])
        cleanup_patches("1.31.0", self.root)  # 完整安装包已经比两个小包都新
        self.assertEqual([d for d in self.root.iterdir() if d.is_dir()], [])
        self.assertIsNone(patchload.read_state(self.root)["current"])


class Build(unittest.TestCase):
    def test_patch_has_only_code_and_ui_and_matching_checksum(self):
        out = Path(tempfile.mkdtemp())
        try:
            m = patch_tool.build_patch(out)
            data = (out / patch_tool.PATCH_ZIP).read_bytes()
            self.assertEqual((m["size"], m["sha256"]), (len(data), hashlib.sha256(data).hexdigest()))
            names = zipfile.ZipFile(out / patch_tool.PATCH_ZIP).namelist()
            self.assertIn("backend/app.py", names)
            self.assertIn("ui/index.html", names)
            self.assertIn("patch.json", names)
            self.assertTrue(all(n == "patch.json" or n.startswith(("backend/", "ui/")) for n in names), names)
            self.assertFalse(any("__pycache__" in n for n in names))
            self.assertEqual(json.loads(zipfile.ZipFile(out / patch_tool.PATCH_ZIP).read("patch.json"))["base"], patch_tool.base())
        finally:
            shutil.rmtree(out, ignore_errors=True)

    def test_base_ignores_line_endings_but_not_imports(self):
        src = Path(tempfile.mkdtemp())
        try:
            shutil.copytree(ROOT / "backend", src / "backend", ignore=shutil.ignore_patterns("__pycache__"))
            for n in patch_tool.BASE_FILES:
                shutil.copy2(ROOT / n, src / n)
            b = patch_tool.base(src)
            raw = (src / "main.py").read_bytes().replace(b"\r\n", b"\n")  # Windows 上检出的本来就是 \r\n
            (src / "main.py").write_bytes(raw.replace(b"\n", b"\r\n"))
            self.assertEqual(patch_tool.base(src), b, "Windows 检出的 \\r\\n 不影响指纹")
            with open(src / "backend/parts.py", "a") as f:
                f.write("\nimport csv\n")
            self.assertNotEqual(patch_tool.base(src), b, "新用到的模块可能没打进程序，要改走完整安装包")
        finally:
            shutil.rmtree(src, ignore_errors=True)


class Offer(unittest.TestCase):
    def offer(self, manifest, base="abc"):
        from backend import updater
        u = updater.Updater(lambda: {})
        assets = {updater.PATCH_JSON: {"browser_download_url": "http://x/m.json"},
                  updater.PATCH_ZIP: {"browser_download_url": "http://x/p.zip", "size": 9}}
        resp = mock.Mock(); resp.json.return_value = manifest
        with mock.patch.dict("os.environ", {"ES_BASE": base}), \
                mock.patch.object(updater, "install_path", return_value=Path("/app")), \
                mock.patch.object(updater.net, "request", return_value=resp), \
                mock.patch.object(updater.net, "check", side_effect=lambda s, r: r), \
                mock.patch.object(updater.patchload, "read_state", return_value={"bad": ["1.31.1"]}):
            return u._patch_offer(assets, manifest.get("version"))

    def test_same_base_gets_patch(self):
        r = self.offer({"version": "1.31.0", "base": "abc", "size": 9, "sha256": "s"})
        self.assertEqual(r, {"url": "http://x/p.zip", "size": 9, "sha256": "s"})

    def test_other_base_or_bad_version_gets_full_installer(self):
        self.assertIsNone(self.offer({"version": "1.31.0", "base": "zzz"}))
        self.assertIsNone(self.offer({"version": "1.31.1", "base": "abc"}))
