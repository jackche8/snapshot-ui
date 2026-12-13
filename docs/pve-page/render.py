#!/usr/bin/env python3
"""把保险库页面（web/pve/）在测试里的实际内容渲染成 PNG 截图。

这里没有真实浏览器。页面脚本由 node 在 tests/pve_page_dom.js 提供的极小页面环境里运行，对着真实的
页面服务操作；测试在几个时刻把页面内容存成 HTML，本脚本再用 WeasyPrint（打印排版引擎）配上
web/pve/app.css 画出来。所以截图里的文字、按钮和状态是页面脚本真实生成的，版式和浏览器里可能有细小差别。

用法（在仓库根目录）：
    PVE_PAGE_SHOTS=/tmp/pve-shots python3 -m pytest tests/test_pve_page.py -q
    python3 docs/pve-page/render.py /tmp/pve-shots        （需要 weasyprint 和 pdftoppm）
"""
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
PAGE = ROOT / "web" / "pve"

spec = importlib.util.spec_from_file_location("template_render", ROOT / "docs" / "templates" / "render.py")
template_render = importlib.util.module_from_spec(spec)
spec.loader.exec_module(template_render)


def render(dump: Path) -> None:
    import weasyprint

    data = json.loads(dump.read_text(encoding="utf-8"))
    mobile = dump.stem.startswith("mobile")
    width, height = (390, 760) if mobile else (1280, 760)
    shell = (PAGE / "index.html").read_text(encoding="utf-8")
    symbols = re.search(r"<svg[^>]*>\s*(?:<symbol.*?</symbol>\s*)+</svg>", shell, re.S).group(0)
    css = (PAGE / "app.css").read_text(encoding="utf-8")
    if mobile:  # WeasyPrint 不按页面宽度套用 max-width 媒体查询
        css = re.sub(r"@media \(max-width:\d+px\)", "@media all", css)
    css += f"@page{{size:{width}px {height}px;margin:0}}html,body{{height:{height}px}}"
    # WeasyPrint 的弹性布局会把能缩的标题缩到最短、把下拉框当成普通文字框：只在截图里纠正
    css += ".time select{line-height:30px}#toast>div{box-shadow:none}" + ("" if mobile else ".head h2{flex:none}.head h2 .grow{flex:none;overflow:visible}")
    attrs = "".join(f' data-{k}="{data[k]}"' for k in ("view", "pane") if data.get(k))
    body = data["html"].replace("<button", "<span").replace("</button>", "</span>")
    # 测试一步接一步地点，前面几条提示还没到消失的时间：截图里只留最后一条
    body = re.sub(r'(<div id="toast"[^>]*>)((?:<div[^>]*>[^<]*</div>)*)(<div[^>]*>[^<]*</div>)</div>', r"\1\3</div>", body)
    # 测试里的图片地址指向测试服务，截图时没有它：换成占位块
    body = re.sub(r"<img [^>]*>", '<span style="display:block;width:160px;height:120px;background:#e4ebea;border-radius:8px"></span>', body)
    html = f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><style>{css}</style></head><body{attrs}>{symbols}{body}</body></html>'
    # 页面脚本给图标加了无障碍属性和标题，展开图标前先去掉，只留 class 和引用
    html = re.sub(r'<svg class="([^"]*)"[^>]*>(?:<title>[^<]*</title>)?<use href="#([\w-]+)"\s*/?>(?:</use>)?</svg>',
                  r'<svg class="\1"><use href="#\2"/></svg>', html)
    html = template_render.expand_icons(html)
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "page.pdf"
        weasyprint.HTML(string=html, base_url=str(PAGE)).write_pdf(str(pdf))
        subprocess.run(["pdftoppm", "-png", "-r", "96", "-f", "1", "-l", "1", "-singlefile", str(pdf), str(HERE / dump.stem)], check=True)
    print(dump.stem + ".png")


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    for dump in sorted(Path(sys.argv[1]).glob("*.json")):
        render(dump)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
