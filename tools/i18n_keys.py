"""界面翻译检查：列出要翻译的中文原文，找出漏翻的地方。

原文来自：
  - ui/index.html 的文字、placeholder、title
  - ui/app.js 里 t('…') 的原文
  - backend/*.py 里 tr('…') 的原文
  - ui/app.js 字符串、模板里固定的中文片段（按 HTML 标签切开）。界面上整段完全对上的文字会按词典自动翻译，
    所以这些片段也要进词典
另外检查 app.js 里「中文和变量拼在同一段文字里」的地方（如 `共 ${n} 单`）：这种对不上词典，必须改成
t('共 {{n}} 单', {n})，用 --dynamic 列出来。

用法：
  python tools/i18n_keys.py            列出全部原文
  python tools/i18n_keys.py --missing  只列 ui/i18n/en.json 里还没有的
  python tools/i18n_keys.py --dynamic  列出中文和变量拼在一起、要改成 t() 的地方（行号）
"""
import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CJK = re.compile(r"[㐀-鿿]")
TAG = re.compile(r"<[^>]*>")


class Texts(HTMLParser):
    def __init__(self):
        super().__init__()
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        for k, v in attrs:
            if k in ("placeholder", "title") and v and CJK.search(v):
                self.out.append(v.strip())

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip and CJK.search(data):
            self.out.append(data.strip())


def js_strings(src: str):
    """扫一遍 JS：返回 [(行号, 种类, 片段列表, 是否在 t( 里)]。模板字符串拆成 ${} 之间的固定片段。
    种类：'str' 普通字符串，'tpl' 模板。跳过注释和正则字面量里的内容（粗略判断）。"""
    out, i, n = [], 0, len(src)

    def line(pos):
        return src.count("\n", 0, pos) + 1

    def read_tpl(i):
        """i 指向 ` 之后；返回 (结束位置, 片段列表[(文字, 左边是${}, 右边是${})])"""
        parts, buf, left_expr = [], [], False
        while i < n:
            c = src[i]
            if c == "\\":
                buf.append(src[i:i + 2]); i += 2; continue
            if c == "`":
                parts.append(("".join(buf), left_expr, False)); return i + 1, parts
            if c == "$" and src[i + 1:i + 2] == "{":
                parts.append(("".join(buf), left_expr, True)); buf = []
                i = skip_expr(i + 2); left_expr = True; continue
            buf.append(c); i += 1
        return i, parts

    def skip_expr(i):
        depth = 1
        while i < n and depth:
            c = src[i]
            if c in "'\"":
                i = skip_str(i + 1, c); continue
            if c == "`":
                j, parts = read_tpl(i + 1)
                out.append((line(i), "tpl", parts, src[max(0, i - 3):i].endswith("t(")))
                i = j; continue
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
            i += 1
        return i

    def skip_str(i, q):
        while i < n and src[i] != q:
            i += 2 if src[i] == "\\" else 1
        return i + 1

    prev = ""
    while i < n:
        c = src[i]
        if src.startswith("//", i):
            i = src.find("\n", i); i = n if i < 0 else i; continue
        if src.startswith("/*", i):
            i = src.find("*/", i) + 2; continue
        if c == "/" and prev in "(,=:[!&|?{};" :  # 正则字面量
            j = i + 1
            while j < n and src[j] not in "/\n":
                j += 2 if src[j] == "\\" else 1
            i = j + 1; prev = "x"; continue
        if c in "'\"":
            j = skip_str(i + 1, c)
            in_t = bool(re.search(r"\bt\(\s*$", src[max(0, i - 4):i]))
            out.append((line(i), "str", [(src[i + 1:j - 1], False, False)], in_t))
            i = j; prev = "x"; continue
        if c == "`":
            j, parts = read_tpl(i + 1)
            in_t = bool(re.search(r"\bt\(\s*$", src[max(0, i - 4):i]))
            out.append((line(i), "tpl", parts, in_t))
            i = j; prev = "x"; continue
        if not c.isspace():
            prev = c
        i += 1
    return out


def pieces(text):
    """按 HTML 标签切开，返回 [(文字, 在开头, 在结尾)]：在开头/结尾 = 和片段边界之间没有标签"""
    segs, pos = [], 0
    for m in TAG.finditer(text):
        segs.append((text[pos:m.start()], pos == 0, False)); pos = m.end()
    segs.append((text[pos:], pos == 0, True))
    return segs


def scan():
    keys, dynamic = [], []
    p = Texts()
    p.feed((ROOT / "ui/index.html").read_text(encoding="utf-8"))
    keys += p.out
    js = (ROOT / "ui/app.js").read_text(encoding="utf-8")
    # t('…') 的原文（包括写在模板 ${} 里的）
    for m in re.finditer(r"""\bt\(\s*(['"])((?:\\.|(?!\1).)*?)\1""", js):
        keys.append(m.group(2).replace("\\'", "'").replace('\\"', '"'))
    for ln, kind, parts, in_t in js_strings(js):
        for text, left_expr, right_expr in parts:
            text = text.replace("\\'", "'").replace('\\"', '"').replace("\\n", "\n")
            if in_t:
                if CJK.search(text):
                    keys.append(text.strip())
                continue
            for piece, at_start, at_end in pieces(text):
                if not CJK.search(piece):
                    continue
                # 属性值（title="…${x}"）里的也算：按引号再切一次
                # 被 ${} 打断的标签：「">文字」取 > 后面，「文字<input …」取 < 前面
                clean = piece.split(">")[-1].split("<")[0] if ("<" in piece or ">" in piece) else piece
                for sub in [clean] + ([] if clean == piece else []) + re.findall(r'(?:title|placeholder)="([^"]*)', piece):
                    if CJK.search(sub):
                        keys.append(sub.strip())
                glued = (at_start and left_expr and not piece[:1].isspace() is False) or (at_end and right_expr)
                if (at_start and left_expr) or (at_end and right_expr):
                    if CJK.search(piece.strip()) and not re.fullmatch(r"\s*[（(]?\s*", piece):
                        dynamic.append((ln, piece.strip()))
    # 后台 tr('…') 的原文（后台给界面的提示、错误信息）
    import ast
    for f in sorted((ROOT / "backend").glob("*.py")):
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "tr" and node.args \
                    and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                keys.append(node.args[0].value)
    seen, res = set(), []
    for k in keys:
        k = k.strip()
        if k and k not in seen and CJK.search(k):
            seen.add(k); res.append(k)
    return res, dynamic


if __name__ == "__main__":
    raw = (ROOT / "ui/i18n/en.json").read_text(encoding="utf-8")
    pairs = json.loads(raw, object_pairs_hook=lambda kv: kv)
    dup = sorted({k for k, _ in pairs if sum(1 for x, _ in pairs if x == k) > 1})
    if dup:
        print("重复的原文（后一条会覆盖前一条）：", dup, file=sys.stderr)
    have = dict(pairs)
    keys, dynamic = scan()
    if "--dynamic" in sys.argv:
        for ln, piece in dynamic:
            print(f"{ln}: {piece}")
    else:
        for k in keys:
            if "--missing" not in sys.argv or k not in have:
                print(json.dumps(k, ensure_ascii=False))
