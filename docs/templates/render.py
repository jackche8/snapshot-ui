#!/usr/bin/env python3
"""把 docs/templates 里的静态模板渲染成 PNG 截图。

用 WeasyPrint（打印排版引擎）而不是真实浏览器：不执行脚本，所以状态
(data-state) 和手机视图 (data-view) 由本脚本直接改写到 <body> 上，图标的
<use> 引用也在这里展开。截图只用来比较版式，和浏览器里的实际效果可能有
细小差别。

用法：python3 docs/templates/render.py   （需要 weasyprint 和 pdftoppm）
"""
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "screenshots"
COLORS = {"i-w": "#ffffff", "i-ok": "#168360", "i-red": "#ab392d", "i-amber": "#8a5100",
          "i-mute": "#5d6b6a", "i-teal": "#106c5a"}
SHOTS = [  # (后缀, 宽, 高, state, view)
    ("desktop-normal", 1280, 760, "normal", "detail"),
    ("desktop-empty", 1280, 760, "empty", "detail"),
    ("desktop-error", 1280, 760, "error", "detail"),
    ("desktop-wizard", 1280, 760, "wizard", "detail"),
    ("mobile-list", 390, 760, "normal", "list"),
    ("mobile-detail", 390, 760, "normal", "detail"),
    ("mobile-empty", 390, 760, "empty", "detail"),
    ("mobile-wizard", 390, 760, "wizard", "detail"),
]


def expand_icons(html: str) -> str:
    symbols = {m.group(1): (m.group(2), m.group(3)) for m in re.finditer(
        r'<symbol id="([\w-]+)" viewBox="([^"]+)">(.*?)</symbol>', html, re.S)}

    def one(m: re.Match) -> str:
        classes, style, ref = m.group(1), m.group(2) or "", m.group(3)
        box, inner = symbols[ref]
        color = next((COLORS[c] for c in classes.split() if c in COLORS), "#1e2929")
        width = "1.4" if "big" in classes.split() else "1.8"
        return (f'<svg class="{classes}"{style} viewBox="{box}" fill="none" stroke="{color}" '
                f'stroke-width="{width}" stroke-linecap="round" stroke-linejoin="round">{inner}</svg>')

    return re.sub(r'<svg class="([^"]*)"( style="[^"]*")?><use href="#([\w-]+)"/></svg>', one, html)


def render(template: Path) -> None:
    import weasyprint

    source = expand_icons(template.read_text(encoding="utf-8"))
    shots = list(SHOTS)
    if "data-has-home" in source:  # 这套模板另有一张总览页
        shots[1:1] = [("desktop-home", 1280, 760, "normal", "list"), ("desktop-home-empty", 1280, 760, "empty", "list")]
        shots = [s for s in shots if s[0] not in ("desktop-empty", "mobile-empty")] + [("mobile-home-empty", 390, 760, "empty", "list")]
    for suffix, width, height, state, view in shots:
        html = re.sub(r'<body data-state="\w+" data-view="\w+"',
                      f'<body data-state="{state}" data-view="{view}"', source, count=1)
        # WeasyPrint 不按页面宽度套用 max-width 媒体查询，按钮在弹性布局里也会被拉宽：
        # 手机截图直接启用手机样式，按钮换成等价的 span。
        if width < 760:
            html = re.sub(r"@media \(max-width:\d+px\)", "@media all", html)
        html = html.replace("<button", "<span").replace("</button>", "</span>")
        html = html.replace("</style>", f"@page{{size:{width}px {height}px;margin:0}}"
                            "html,body{height:" + str(height) + "px}.demo{display:none}</style>", 1)
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "page.pdf"
            weasyprint.HTML(string=html, base_url=str(HERE)).write_pdf(str(pdf))
            target = OUT / f"{template.stem}-{suffix}"
            subprocess.run(["pdftoppm", "-png", "-r", "96", "-f", "1", "-l", "1", "-singlefile",
                            str(pdf), str(target)], check=True)
            print(target.name + ".png")


def main() -> int:
    OUT.mkdir(exist_ok=True)
    names = sys.argv[1:] or sorted(p.name for p in HERE.glob("t*.html"))
    for name in names:
        render(HERE / name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
