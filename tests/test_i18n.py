"""界面语言（中文 / English）。运行：python -m unittest discover tests"""
import ast
import json
import re
import unittest
from pathlib import Path

from backend import i18n

ROOT = Path(__file__).resolve().parent.parent
PH = re.compile(r"\{\{\s*(\w+)\s*\}\}")


def en_pairs():
    return json.loads((ROOT / "ui/i18n/en.json").read_text(encoding="utf-8"), object_pairs_hook=lambda kv: kv)


def backend_keys():
    for f in sorted((ROOT / "backend").glob("*.py")):
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "tr" and node.args \
                    and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                yield f.name, node.args[0].value


class Dictionary(unittest.TestCase):
    def test_no_duplicate_keys(self):
        keys = [k for k, _ in en_pairs()]
        self.assertEqual(len(keys), len(set(keys)), "同一原文出现两次，后一条会覆盖前一条")

    def test_placeholders_match(self):
        # 英文里的 {{x}} 要和原文一样，否则数字、单号显示不出来
        for k, v in en_pairs():
            self.assertEqual(set(PH.findall(k)), set(PH.findall(v)), k)

    def test_every_backend_message_is_translated(self):
        have = dict(en_pairs())
        missing = sorted({f"{f}: {k}" for f, k in backend_keys() if k not in have})
        self.assertEqual(missing, [], "后台 tr() 的原文要在 ui/i18n/en.json 里有英文")


class Translate(unittest.TestCase):
    def tearDown(self):
        i18n.set_lang("zh")

    def test_chinese_is_unchanged(self):
        i18n.set_lang("zh")
        self.assertEqual(i18n.tr("剩 {{span}}", span="3 天"), "剩 3 天")
        self.assertEqual(i18n.join(["a", "b"]), "a、b")

    def test_english(self):
        i18n.set_lang("en")
        self.assertEqual(i18n.tr("{{n}} 天", n=3), "3 days")
        self.assertEqual(i18n.tr("剩 {{span}}", span=i18n.tr("{{n}} 天", n=3)), "3 days left")
        self.assertEqual(i18n.join(["a", "b"]), "a, b")

    def test_untranslated_falls_back_to_chinese(self):
        i18n.set_lang("en")
        self.assertEqual(i18n.tr("这句没有翻译 {{x}}", x=1), "这句没有翻译 1")

    def test_risk_text_follows_language(self):
        from datetime import datetime
        from backend.logic import risk_of
        o = {"appointment": "2026-11-10 12:00", "status": "处理中"}
        now = datetime(2026, 11, 13, 12, 0)
        i18n.set_lang("en")
        self.assertEqual(risk_of(o, now=now)["text"], "Overdue 3 days")
        i18n.set_lang("zh")
        self.assertEqual(risk_of(o, now=now)["text"], "已超期 3 天")
