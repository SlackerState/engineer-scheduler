"""把用到的 Tabler Icons（MIT）打成一个 SVG sprite，写成 ui/vendor/icons.js（页面加载时插入 body）。参数：tabler 包目录 输出文件"""
import re, sys, json
from pathlib import Path
src, out = Path(sys.argv[1]), Path(sys.argv[2])
NAMES = """list-details search calendar-week chart-bar calendar-event bolt package users settings refresh external-link
file-type-doc x plus download info-circle alert-triangle check chevron-down filter copy phone map-pin user tool clock
language clipboard-list truck arrow-right world login circle-check circle-x loader-2 arrows-exchange photo
building-warehouse mail file-spreadsheet upload folder-open trash pencil dots-vertical""".split()
ver = json.loads((src / "package.json").read_text())["version"]
syms = []
for n in NAMES:
    svg = (src / "icons/outline" / f"{n}.svg").read_text()
    body = re.search(r">\s*(.*)</svg>", svg, re.S).group(1)
    body = re.sub(r'<path stroke="none" d="M0 0h24v24H0z" fill="none"\s*/>', "", body)
    body = re.sub(r"\s+", " ", body).strip()
    syms.append(f'<symbol id="i-{n}" viewBox="0 0 24 24">{body}</symbol>')
sprite = ('<svg xmlns="http://www.w3.org/2000/svg" style="display:none" fill="none" stroke="currentColor" '
          'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' + "".join(syms) + "</svg>")
out.write_text(f"/* Tabler Icons {ver} (MIT License, https://tabler.io/icons) - 软件用到的图标打成的 sprite，由脚本生成 */\n"
               f"document.body.insertAdjacentHTML('afterbegin', {json.dumps(sprite, ensure_ascii=False)});\n")
print(len(NAMES), "icons,", out.stat().st_size, "bytes")
