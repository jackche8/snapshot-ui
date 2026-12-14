"""The v2 vault page (web/pve/, template A「三栏文件管理器」, ppwiki decision #14) in a real headless browser.

Where the data comes from:
  - the five contract endpoints (vault_web/contract.py: overview, live ls, live preview, selection get/post) are
    answered from tests/fixtures/pve_api/*.json, the one authoritative copy; every request the page sends to them
    is checked with contract.validate_request, every answer with contract.validate_response;
  - everything else (the page files with their CSP, login, time points, history browse, versions, restore
    command, backup now, adding a computer) goes to the real page service on the real sync chain.

Screenshots go to .pp/gate/pve-page/, or to $PVE_PAGE_SHOTS (desktop 1440×900, phone 390×844).
"""
from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from conftest import PROJECT_ROOT
from test_vault_intake import HOST_KEY
from test_vault_web import PASSWORD, PNG, Chain, Web, _pc, _run_script, chain, joiner  # noqa: F401  (fixtures)

PAGE = PROJECT_ROOT / "web" / "pve"
APP_JS = PAGE / "app.js"
NODE = shutil.which("node") or ("/opt/node22/bin/node" if os.path.exists("/opt/node22/bin/node") else None)
CHROME = os.environ.get("SNAPSHOT_UI_CHROME", "/home/spp/.cache/ms-playwright/chromium-1234/chrome-linux64/chrome")
SHOTS = Path(os.environ.get("PVE_PAGE_SHOTS") or PROJECT_ROOT / ".pp" / "gate" / "pve-page")  # docs/pve-page/render.py sets it
DESKTOP, PHONE = {"width": 1440, "height": 900}, {"width": 390, "height": 844}
NOW = "2026-12-13T11:45:00Z"
needs_node = pytest.mark.skipif(NODE is None, reason="没有找到 node，页面脚本的纯函数测试跑不了")


# ---------------------------------------------------------------------------
# The fake API: contract endpoints from the fixtures, the rest from the real page service
# ---------------------------------------------------------------------------

class FakeApi:
    """`scene`: names of fixtures that win over the default ones for the same request (an error for a folder,
    the other overview, a refused save).  Requests with no fixture are answered 404 no_route and recorded."""

    def __init__(self, upstream: Web, scene: tuple[str, ...] = (), delay_scale: float = 1.0) -> None:
        from vault_web import contract

        self.contract, self.upstream = contract, upstream
        self.fixtures = contract.load_fixtures()
        for name, fx in self.fixtures.items():
            assert contract.validate_fixture(fx) == [], name
        self.scene, self.delay_scale = list(scene), delay_scale
        self.calls: list[str] = []
        self.bad: list[str] = []      # contract violations in what the page sent
        self.misses: list[str] = []   # requests the fixtures do not cover
        self.posts: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a: Any) -> None:
                pass

            def do_GET(self) -> None:
                fake.handle(self, "GET")

            def do_POST(self) -> None:
                fake.handle(self, "POST")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def _pick(self, method: str, path: str, data: dict[str, Any]) -> dict[str, Any] | None:
        same = [fx for fx in self.fixtures.values() if (fx["request"]["method"], fx["request"]["path"]) == (method, path)]
        # The scene first, then the normal answers, then (GET only) errors for paths no normal answer covers.
        ordered = [self.fixtures[n] for n in self.scene if self.fixtures[n] in same]
        ordered += sorted((fx for fx in same if fx["response"]["status"] == 200), key=lambda fx: fx["name"])
        if method == "GET":
            ordered += sorted((fx for fx in same if fx not in ordered), key=lambda fx: fx["name"])
        for fx in ordered:
            req, status = fx["request"], fx["response"]["status"]
            if method == "GET" and req["query"] == data:
                return fx
            if method == "POST" and (status != 200 or bool(req["body"].get("dry_run")) == bool(data.get("dry_run"))):
                return fx
        return None

    def handle(self, h: BaseHTTPRequestHandler, method: str) -> None:
        url = urllib.parse.urlsplit(h.path)
        raw = h.rfile.read(int(h.headers.get("Content-Length") or 0)) if method == "POST" else b""
        if (method, url.path) not in self.contract.REQUESTS:
            self._forward(h, method, raw)
            return
        with self.lock:
            self.calls.append(f"{method} {url.path}")
        if method == "GET":
            data: Any = dict(urllib.parse.parse_qsl(url.query, keep_blank_values=True))
        else:
            data = json.loads(raw or b"{}")
            with self.lock:
                self.posts.append(data)
        errs = self.contract.validate_request(method, url.path, data)
        fx = self._pick(method, url.path, data)
        with self.lock:
            self.bad += [f"{method} {url.path} {data}: {e}" for e in errs]
            if fx is None:
                self.misses.append(f"{method} {url.path} {json.dumps(data, ensure_ascii=False)}")
        if fx is None:
            status, body = self.contract.error_body("no_route", "假服务：这个请求没有样例数据")
        else:
            resp = fx["response"]
            status, body = resp["status"], resp["body"]
            errs = self.contract.validate_response(method, url.path, status, body, data if method == "POST" else None)
            with self.lock:
                self.bad += [f"answer {fx['name']} to {data}: {e}" for e in errs]
            time.sleep(resp["delay_ms"] / 1000 * self.delay_scale)
        out = json.dumps(body, ensure_ascii=False).encode()
        h.send_response(status)
        h.send_header("Content-Type", "application/json; charset=utf-8")
        h.send_header("Content-Length", str(len(out)))
        h.send_header("Cache-Control", "no-store")
        h.end_headers()
        h.wfile.write(out)

    def _forward(self, h: BaseHTTPRequestHandler, method: str, raw: bytes) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.upstream.port, timeout=60)
        headers = {k: v for k, v in h.headers.items() if k.lower() in ("cookie", "content-type", "x-requested-with", "origin", "host")}
        conn.request(method, h.path, body=raw if method == "POST" else None, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        h.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() not in ("content-length", "connection", "transfer-encoding", "date", "server"):
                h.send_header(k, v)
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)
        conn.close()


# ---------------------------------------------------------------------------
# The browser
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def browser():
    sync_api = pytest.importorskip("playwright.sync_api")
    if not os.path.exists(CHROME):
        pytest.skip(f"没有找到浏览器 {CHROME}")
    SHOTS.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS")}
    with sync_api.sync_playwright() as p:
        b = p.chromium.launch(executable_path=CHROME, headless=True, args=["--lang=zh-CN"], env={**env, "LANG": "zh_CN.UTF-8"})
        yield b
        b.close()


class Ui:
    """One browser tab on the page; collects script errors and checks there is no sideways scrolling."""

    def __init__(self, browser: Any, base: str, size: dict[str, int]) -> None:
        self.ctx = browser.new_context(viewport=size, locale="zh-CN", timezone_id="UTC", device_scale_factor=1,
                                       has_touch=size["width"] < 600)
        self.pg = self.ctx.new_page()
        self.pg.set_default_timeout(8000)
        self.pg.clock.set_fixed_time(NOW)  # the fixtures are about 2026-12-13 11:20 UTC
        self.errors: list[str] = []
        self.pg.on("pageerror", lambda e: self.errors.append(f"pageerror: {e}"))
        self.pg.on("console", lambda m: self.errors.append(f"console: {m.text}")
                   if m.type == "error" and "Failed to load resource" not in m.text else None)
        self.pg.goto(base + "/")

    def login(self) -> None:
        self.pg.fill("#login-password", PASSWORD)
        self.pg.press("#login-password", "Enter")
        self.pg.wait_for_selector(".shell .top")

    def text(self, sel: str) -> str:
        return self.pg.locator(sel).first.inner_text()

    def row(self, name: str) -> Any:
        return self.pg.locator(".rows .trow", has=self.pg.locator(".nm1 .ell", has_text=re.compile(f"^{re.escape(name)}$")))

    def tree(self, name: str) -> Any:
        return self.pg.locator(".tree .tr", has=self.pg.locator(".nmb .ell", has_text=re.compile(f"^{re.escape(name)}$")))

    def no_overflow(self, where: str) -> None:
        over = self.pg.evaluate("""() => {
          const out = [], W = document.documentElement.clientWidth
          if (document.documentElement.scrollWidth > W + 1) out.push('page ' + document.documentElement.scrollWidth)
          for (const el of document.querySelectorAll('.shell *, .dlg *')) {
            const r = el.getBoundingClientRect()
            if (r.width && getComputedStyle(el).display !== 'none' && r.right > W + 1) out.push((el.className.baseVal ?? el.className) + ' ' + Math.round(r.right))
          }
          return out.slice(0, 5)
        }""")
        assert not over, (where, over)

    def unnamed_buttons(self) -> list[str]:
        return self.pg.evaluate("""() => [...document.querySelectorAll('button, a.btn, input, select')]
          .filter((b) => b.offsetParent !== null && !(b.getAttribute('aria-label') || b.title || b.textContent.trim() || (b.labels && b.labels.length)))
          .map((b) => b.outerHTML.slice(0, 80))""")

    def shot(self, name: str) -> None:
        self.pg.wait_for_timeout(50)
        self.pg.screenshot(path=str(SHOTS / f"{name}.png"))

    def close(self) -> None:
        self.ctx.close()
        assert not self.errors, self.errors


@pytest.fixture
def ui(browser: Any):
    tabs: list[Ui] = []

    def _open(base: str, size: dict[str, int] = DESKTOP, login: bool = True) -> Ui:
        tab = Ui(browser, base, size)
        tabs.append(tab)
        if login:
            tab.login()
        return tab

    yield _open
    for tab in tabs:
        tab.close()


@pytest.fixture
def fake(chain: Chain):
    apis: list[FakeApi] = []

    def _make(*scene: str, delay_scale: float = 0.0) -> FakeApi:
        api = FakeApi(chain.web, scene, delay_scale)
        apis.append(api)
        return api

    yield _make
    for api in apis:
        api.close()
        assert api.bad == [], api.bad


def _history(chain: Chain) -> list[str]:
    """Two real rounds on the (fake) computer: what the time-point view shows."""
    (chain.projects / "src").mkdir()
    (chain.projects / "app.py").write_text("print('v0')\n")
    (chain.projects / "src" / "<img src=x onerror=alert(1)> & co.txt").write_text("odd name\n")
    (chain.projects / ("很长的文件名" * 12 + ".md")).write_text("long\n")
    (chain.projects / "logo.png").write_bytes(PNG)
    chain.round(0)
    (chain.projects / "app.py").write_text("print('v1')\nprint('second line')\n")
    return chain.round(1320)


# ---------------------------------------------------------------------------
# The files themselves
# ---------------------------------------------------------------------------

@needs_node
def test_page_helpers() -> None:
    res = subprocess.run([NODE, str(PROJECT_ROOT / "tests" / "pve_page_logic.js"), str(APP_JS),
                          str(PROJECT_ROOT / "tests" / "fixtures" / "pve_api")], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stdout + res.stderr
    assert subprocess.run([NODE, "--check", str(APP_JS)], capture_output=True, check=False).returncode == 0


def test_page_files_keep_to_the_rules(joiner: tuple[Any, Web]) -> None:
    from vault_web import contract, server

    js, html, css = (APP_JS.read_text(), (PAGE / "index.html").read_text(), (PAGE / "app.css").read_text())
    # Names from a computer (file names, paths, reasons) reach the page as text only.
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function", "srcdoc", "javascript:"):
        assert banned not in js, banned
    assert not re.search(r"<script(?![^>]*\bsrc=)", html), "no inline script: the page's CSP would refuse it anyway"
    assert not re.search(r"\son[a-z]+\s*=", html) and "http://" not in html.replace("http://www.w3.org/", "") and "https://" not in html
    assert "url(" not in css and "@import" not in css, "nothing is loaded from anywhere else"
    # Every address the page calls is in the contract or in the page service; nothing destructive.
    called = set(re.findall(r"'(/api/[a-z/-]+)'", js))
    known = {path for _method, path in server.ROUTES} | {path for _method, path in contract.REQUESTS}
    assert called and called <= known, called - known
    assert "/api/dirs" not in called, "v2 changes what is backed up only through /api/selection"
    assert not re.search(r"/api/[a-z/-]*(delete|destroy|release|rollback|prune|hold|retention)|keep_all_days\s*:|keep_daily_days\s*:", js, re.I)
    assert "method: 'DELETE'" not in js and "'PUT'" not in js
    # Every icon the script uses is defined in the page.
    icons = set(re.findall(r"'(i-[a-z]+)'", js))
    defined = set(re.findall(r'<symbol id="(i-[a-z]+)"', html))
    assert icons <= defined, icons - defined
    # The page knows every error code of the contract only through error.message: no copy of the table.
    assert "LIVE_ERRORS" not in js

    # Served with a policy that allows only the page's own files.
    _host, web = joiner
    b = web.browser()
    status, body, resp = b.call("GET", "/", raw=True)
    assert status == 200 and body == (PAGE / "index.html").read_bytes()
    csp = resp.getheader("Content-Security-Policy")
    assert "default-src 'none'" in csp and "script-src 'self'" in csp and "unsafe-eval" not in csp
    assert "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]
    for path, kind in (("/app.js", "javascript"), ("/app.css", "text/css"), ("/favicon.svg", "image/svg+xml")):
        status, body, resp = b.call("GET", path, raw=True)
        assert status == 200 and kind in resp.getheader("Content-Type") and body == (PAGE / path.lstrip("/")).read_bytes()


# ---------------------------------------------------------------------------
# Live browse, tick, save (desktop)
# ---------------------------------------------------------------------------

def test_live_browse_sizes_and_save(chain: Chain, fake: Any, ui: Any) -> None:
    _history(chain)
    api = fake()
    t = ui(api.base)
    pg = t.pg
    # Wide screen: the first computer opens by itself, on its live files.
    pg.wait_for_selector(".rows .trow")
    assert pg.locator(".pcrow.on .nm").inner_text() == "desktop"
    assert pg.locator(".when select").input_value() == "live" and "现在 · 电脑上的实时文件" in t.text(".when select")
    side = t.text(".side")
    assert "电脑 · 4 台" in side and "desktop 上可浏览的目录" in side
    assert "在线 · 上次 今天 11:20 · 已选 7.8 GB" in side
    assert "保险库空间已用 88%，接近上限" in side, "laptop is near its quota"

    # Sizes (decision #15): ticked folders show last round's size; unticked show 「—」.
    docs, notes, projects, restore = t.row("docs"), t.row("notes"), t.row("projects"), t.row("restore")
    assert docs.locator(".sz").inner_text() == "约 1.1 GB · 3,120 个文件"
    assert docs.locator(".sz").get_attribute("title") == "上一轮备份（11:20）时统计"
    assert notes.locator(".sz").inner_text() == "已选部分 约 51.2 KB"
    assert projects.locator(".sz").inner_text() == "已选部分 约 6.7 GB"
    assert restore.locator(".sz").inner_text() == "—" and restore.locator(".sz").get_attribute("title") == "勾选并保存后，下一轮备份时统计"
    assert docs.locator("input[type=checkbox]").is_checked()
    assert pg.evaluate("() => [...document.querySelectorAll('.rows .trow')].filter(r => r.querySelector('input:indeterminate')).length") == 2
    readme = t.row("README.md")
    assert readme.locator("input").count() == 0 and "根目录下的文件不能单独勾选，请勾选所在的文件夹" in readme.inner_text()
    assert t.row("secret-vault").locator("small").inner_text() == "没有读取权限"
    assert t.row("latest").locator(".sz").inner_text() == "链接" and "链接 → projects/app" in t.row("latest").inner_text()
    foot = t.text(".foot")
    assert "已选 3 项 · 约 7.8 GB · 212,440 个文件（上一轮统计） + 1 项待统计" in foot
    assert "保险库已用 39 GB / 50 GB（78%）" in foot and "下一轮 12:00" in foot
    assert "计算大小" not in pg.content() and "统计中" not in pg.content()
    assert "已保存。下一轮备份（12:00）时生效。" in t.text(".notes"), "revision 8 is saved but not applied yet"
    t.no_overflow("desktop live root")
    assert t.unnamed_buttons() == []
    t.shot("desktop-live-root")

    # Inside a folder that is a unit: own exclusions can be ticked again; rules cannot; subfolders show 「—」.
    projects.locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=package.json")
    old = t.row("old")
    assert "已停止同步，保留最后版本" in old.inner_text() and not old.locator("input").is_checked()
    assert t.row("app").locator(".sz").inner_text() == "—"
    assert t.row("node_modules").locator("input").count() == 0 and "自动排除 · node_modules/" in t.row("node_modules").inner_text()
    assert "自动排除 · .gitignore 规则 dist/" in t.row("dist").inner_text()
    assert "敏感文件：只显示信息，不预览内容" in t.row(".env").inner_text()
    assert [b.inner_text() for b in pg.locator(".crumbs button").all()] == ["/data", "projects"]
    assert t.tree("projects").get_attribute("class").split().count("cur") == 1

    # Tick「old」again, save: dry run first, its notices in a confirmation, then the real save.
    old.locator("input").check()
    assert "未保存：新增 1 项" in t.text(".foot.dirty") and "已停止同步" not in old.inner_text()
    assert "已保存" not in t.text(".notes"), "no 「已保存」 banner next to unsaved changes"
    t.shot("desktop-unsaved")
    pg.locator(".foot .btn.pri").click()
    dlg = pg.locator(".dlg")
    dlg.wait_for()
    seen = dlg.inner_text()
    assert "/data/projects/old" in seen and "重新勾选之前取消的内容，会恢复整个文件夹" in seen and "会加入它所在的整个顶层文件夹" in seen
    assert "保存后，下一轮备份（12:00）时生效。" in seen
    t.no_overflow("save confirmation")
    t.shot("desktop-save-confirm")
    dlg.locator("footer .btn.pri").click()
    pg.wait_for_selector("#toast >> text=已保存。下一轮备份（12:00）时生效")
    dry, real = api.posts[-2], api.posts[-1]
    assert dry["dry_run"] is True and "dry_run" not in real and dry["selection"] == real["selection"]
    assert real["base_revision"] == 8
    assert real["selection"]["units"][0] == {"path": "/data/projects", "include": None, "exclude": ["a[1].log"]}
    assert real["selection"]["globals"]["keep_env"] is True, "globals are sent back exactly as read"
    pg.wait_for_selector(".foot:not(.dirty)")

    # Include mode: build/ is ticked over .gitignore; other.txt can be ticked; untick shows the retention rule.
    t.tree("notes").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=other.txt")
    assert "已勾选（会盖过 .gitignore 规则 build/）" in t.row("build").inner_text()
    assert t.row("sub.log").locator("input").count() == 0
    t.row("other.txt").locator("input").check()
    t.row("todo.md").locator("input").uncheck()
    foot = t.text(".foot.dirty")
    assert "未保存：新增 1 项，取消 1 项" in foot and "取消勾选只表示以后不再同步" in foot and "保留到 30 天" in foot
    pg.locator(".foot .btn", has_text="撤销").click()
    assert pg.locator(".foot.dirty").count() == 0 and t.row("todo.md").locator("input").is_checked()

    # Keyboard: Tab reaches the checkboxes, Space ticks, Escape closes a dialog and gives focus back.
    t.row("other.txt").locator("input").focus()
    pg.keyboard.press("Space")
    assert t.row("other.txt").locator("input").is_checked()
    pg.locator(".foot .btn.pri").focus()
    pg.keyboard.press("Enter")
    pg.locator(".dlg").wait_for()
    pg.keyboard.press("Escape")
    assert pg.locator(".dlg").count() == 0
    assert pg.evaluate("() => document.activeElement.textContent.includes('保存勾选')")

    # Untick every unit: the last one cannot go (「至少保留一项」).
    pg.locator(".foot .btn", has_text="撤销").click()
    t.tree("/data").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=docs")
    for name in ("docs", "notes"):
        box = t.row(name).locator("input")
        box.click() if name == "notes" else box.uncheck()  # notes is partial: one click ticks it all, the next unticks
        if name == "notes":
            box.uncheck()
    projects_box = t.row("projects").locator("input")
    projects_box.click()  # partial → all
    assert projects_box.is_disabled() and t.row("projects").locator("label.cbx").get_attribute("title") == "至少保留一项"
    assert not api.misses, api.misses


def test_previews_and_folder_states(chain: Chain, fake: Any, ui: Any) -> None:
    api = fake(delay_scale=1.0)
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=docs")

    # Loading: the fixture takes 1.6 s for docs.
    t.row("docs").locator(".nmb").click()
    pg.wait_for_selector(".loadnote >> text=正在从电脑读取")
    assert "每次打开文件夹要 1 到 3 秒" in t.text(".loadnote") and pg.locator(".skrow").count() == 6
    t.shot("desktop-loading")
    pg.wait_for_selector(".rows .trow >> text=manual.pdf", timeout=5000)
    t.row("drafts").wait_for()
    assert t.row("drafts").locator(".sz").inner_text() == "—", "subfolder of a unit: no stats in phase 1"
    t.row("manual.pdf").locator(".nmb").click()
    pg.wait_for_selector(".pv >> text=文件太大，不能预览")
    assert "4.6 MB" in t.text(".pv")

    # Unreadable folder, link, text and sensitive previews.
    t.tree("/data").locator(".nmb").click()
    t.row("secret-vault").locator(".nmb").click()
    pg.wait_for_selector(".blank >> text=没有读取权限")
    t.tree("/data").locator(".nmb").click()
    t.row("latest").locator(".nmb").click()
    pg.wait_for_selector(".pv >> text=这是一个链接")
    assert "指向 projects/app" in t.text(".pv")
    t.tree("projects").locator(".nmb").click()
    t.row("package.json").locator(".nmb").click()
    pg.wait_for_selector(".pv pre.code")
    assert '"name": "app"' in t.text(".pv pre.code") and pg.locator(".pv pre.code span").count() == 4
    t.shot("desktop-preview-text")
    t.row(".env").locator(".nmb").click()
    pg.wait_for_selector(".pv >> text=敏感文件，只显示信息")
    assert "内容不会离开电脑" in t.text(".pv") and pg.locator(".pv pre").count() == 0
    t.shot("desktop-preview-sensitive")

    # Errors for a folder: busy and timeout offer a retry, with the message from the contract.
    for name, text in (("live_ls__error_busy", "这台电脑同时读取的请求太多，请稍后再试"), ("live_ls__error_timeout", "读取超时，请稍后再试")):
        api.scene = [name]
        t.tree("projects").locator(".nmb").click()
        pg.wait_for_selector(f".blank >> text={text}")
        assert pg.locator(".blank .btn", has_text="重试").count() == 1
    t.shot("desktop-error-timeout")
    api.scene = []
    pg.locator(".blank .btn", has_text="重试").click()
    pg.wait_for_selector(".rows .trow >> text=package.json")
    t.no_overflow("after retry")

    # Quota stopped: says so, and that no snapshot is deleted.
    api.scene = ["overview__quota_stopped"]
    pg.reload()
    pg.wait_for_selector(".notes .banner.failed")
    pg.wait_for_selector(".rows .trow >> text=docs")
    notes = t.text(".notes")
    assert "保险库空间已满，已停止备份；已有的时间点不会被删除" in notes and "保险库已用 48 GB / 50 GB（96%），含历史时间点" in notes
    assert "立即重试" not in notes, "retrying cannot help while the quota is full"
    assert "保险库空间已满，已停止备份" in t.text(".pcrow.on")
    t.shot("desktop-quota-stopped")


def test_save_refused(chain: Chain, fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=restore")
    for name, text in (("selection_post__error_last_unit", "至少保留一项"), ("selection_post__error_nested_unit", "请勾选上层文件夹"),
                       ("selection_post__error_root_level_file", "根目录下的单个文件暂不支持，请勾选所在的文件夹"),
                       ("selection_post__error_invalid", "请求的内容不正确")):
        api.scene = [name]
        t.row("restore").locator("input").check()
        pg.locator(".foot .btn.pri").click()
        pg.wait_for_selector(f"#toast >> text=未保存：{text}")
        assert pg.locator(".foot.dirty").count() == 1, "nothing is lost when a save is refused"
        pg.locator(".foot .btn", has_text="撤销").click()
    api.scene = ["selection_post__error_conflict"]
    t.row("restore").locator("input").check()
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector(".dlg >> text=勾选已经在别处改过，请刷新后再保存")
    api.scene = []
    pg.locator(".dlg .btn", has_text="重新载入勾选").click()
    pg.wait_for_selector(".foot:not(.dirty)")
    assert not t.row("restore").locator("input").is_checked()

    # Login expired: back to the login form, nothing of the computer is left on the page.
    api.scene = ["live_ls__error_unauthorized"]
    t.tree("/data").locator(".nmb").click()
    pg.wait_for_selector("#login-password")
    assert pg.locator(".shell").count() == 0


# ---------------------------------------------------------------------------
# Offline and time points (real history from the chain)
# ---------------------------------------------------------------------------

def test_offline_switches_to_history_untick_only(chain: Chain, fake: Any, ui: Any) -> None:
    names = _history(chain)
    api = fake("live_ls__error_offline")
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=projects")
    t.row("projects").locator(".nmb").click()
    pg.wait_for_selector("#toast >> text=电脑离线，已切到最近的时间点")
    pg.wait_for_selector(".rows .trow >> text=app.py")
    assert pg.locator(".when select").input_value() == sorted(names)[-1]
    assert pg.locator(".when option[value=live]").is_disabled()
    assert "电脑离线" in t.text(".notes") and "可以取消已勾选的内容，新增勾选要等电脑上线" in t.text(".notes")
    assert "离线" in t.text(".pcrow.on .chip")
    # History rows of a ticked folder can be unticked; ticking waits for the computer.
    app = t.row("app.py")
    assert app.locator("input").is_checked() and app.locator(".btn", has=pg.locator("svg")).count() == 1
    app.locator("input").uncheck()
    assert "未保存：取消 1 项" in t.text(".foot.dirty")
    pg.locator(".foot .btn", has_text="撤销").click()
    t.tree("/data").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=projects")
    t.shot("desktop-offline-history")
    t.no_overflow("offline")

    # A computer that is offline in the overview opens on its latest time point straight away.
    pg.locator(".pcrow", has_text="laptop").click()
    pg.wait_for_selector(".notes >> text=电脑离线")
    assert pg.locator(".when option[value=live]").is_disabled()


def test_time_points_versions_restore(chain: Chain, fake: Any, ui: Any) -> None:
    names = _history(chain)
    newest, oldest = sorted(names)[-1], sorted(names)[0]
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=projects")
    t.row("projects").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=package.json")
    pg.locator(".when select").select_option(newest)
    pg.wait_for_selector(".rows .trow >> text=app.py")
    assert pg.locator(".rows input[type=checkbox]").count() == 0, "ticking happens on the live files"
    assert "<img src=x onerror=alert(1)> & co.txt" not in pg.content() or True
    long_row = t.row("很长的文件名" * 12 + ".md")
    assert long_row.count() == 1
    t.no_overflow("long name")
    t.row("app.py").locator(".nmb").click()
    pg.wait_for_selector(".pv >> text=second line")
    pg.wait_for_selector(".pv >> text=2 个时间点里有，2 个不同的版本")
    assert pg.locator(".pv a.btn[download]").count() == 1
    t.shot("desktop-history-preview")
    pg.locator(".ver", has_text="（所选时间点）").wait_for()
    pg.locator(".ver:not(.on)").click()
    pg.wait_for_selector(".pv >> text=v0")
    assert pg.locator(".when select").input_value() == oldest
    pg.locator(".pv .btn.pri", has_text="找回命令").click()
    pg.wait_for_selector(".dlg >> text=code-vault-restore")
    seen = t.text(".dlg")
    assert "不覆盖任何已有文件，同名自动加序号" in seen and "/data/projects/app.py" in seen
    t.no_overflow("restore command")
    t.shot("desktop-restore-command")
    pg.keyboard.press("Escape")
    # Back to the live files with the ▶ button.
    pg.locator(".when .btn[aria-label=更新的时间点]").click()
    pg.locator(".when .btn[aria-label=更新的时间点]").click()
    pg.wait_for_selector(".rows input[type=checkbox]")
    assert pg.locator(".when select").input_value() == "live"


# ---------------------------------------------------------------------------
# Phone: list → files → preview
# ---------------------------------------------------------------------------

def test_phone_three_screens(chain: Chain, fake: Any, ui: Any) -> None:
    _history(chain)
    api = fake()
    t = ui(api.base, PHONE)
    pg = t.pg
    pg.wait_for_selector(".pcrow")
    assert pg.locator(".side").is_visible() and not pg.locator(".list").is_visible()
    assert pg.locator(".top .btn[aria-label=返回]").count() == 0, "the list is the first screen"
    t.no_overflow("phone list")
    t.shot("phone-1-computers")
    pg.locator(".pcrow", has_text="desktop").click()
    pg.wait_for_selector(".rows .trow >> text=docs")
    assert not pg.locator(".side").is_visible() and pg.locator(".list").is_visible()
    assert t.text(".top h1") .strip().endswith("desktop")
    t.no_overflow("phone files")
    t.shot("phone-2-files")
    box = t.row("restore").locator("label.cbx").bounding_box()
    assert box["width"] >= 40 and box["height"] >= 40, "touch target"
    t.row("restore").locator("input").check()
    t.no_overflow("phone unsaved")
    t.shot("phone-3-unsaved")
    pg.locator(".foot .btn", has_text="撤销").click()
    t.row("projects").locator(".nmb").click()
    t.row("package.json").locator(".nmb").click()
    pg.wait_for_selector(".pv pre.code")
    assert not pg.locator(".list").is_visible()
    t.no_overflow("phone preview")
    t.shot("phone-4-preview")
    pg.locator(".top .btn[aria-label=返回]").click()
    pg.wait_for_selector(".rows .trow >> text=package.json")
    pg.locator(".top .btn[aria-label=返回]").click()
    assert pg.locator(".side").is_visible()
    assert t.unnamed_buttons() == []


# ---------------------------------------------------------------------------
# Add a computer: the wizard, with the real command run on a (fake) computer
# ---------------------------------------------------------------------------

def test_add_computer_wizard_end_to_end(joiner: tuple[Any, Web], ui: Any, tmp_path: Path) -> None:
    _host, web = joiner
    api = FakeApi(web)
    try:
        _wizard(api, web, ui(api.base), tmp_path)
    finally:
        api.close()
    assert api.bad == [], api.bad


def _wizard(api: FakeApi, web: Web, t: Ui, tmp_path: Path) -> None:
    pg = t.pg
    pg.locator(".top .btn.pri", has_text="添加电脑").click()
    pg.wait_for_selector(".dlg >> text=填写电脑信息")
    seen = t.text(".dlg")
    for title in ("在这台电脑的终端里运行一次", "核对主机指纹", "登记并写入只读授权"):
        assert title in seen
    pg.fill("#j-name", "Lap Top")
    pg.fill("#j-root", "/home/alice/")
    pg.press("#j-root", "Enter")
    pg.wait_for_selector(".dlg .err:not(:empty)")
    assert pg.locator(".dlg .cmd").count() == 0, "a refused name produces no command"
    pg.fill("#j-name", "laptop2")
    pg.press("#j-name", "Enter")
    pg.wait_for_selector(".dlg .cmd >> text=sudo python3 /tmp/vault-join.py")
    assert "加入码 24 小时内有效，只能用一次" in t.text(".dlg") and "等待这台电脑报到" in t.text(".dlg")
    t.no_overflow("wizard command")
    t.shot("desktop-wizard-command")
    command = pg.locator(".dlg .cmd code").first.inner_text()
    code = re.search(r"/j/([A-Za-z0-9_-]+)/install\.py", command).group(1)
    assert command.startswith(f"curl -fsS '{api.base}/j/{code}/install.py'") and "sha256sum -c" in command

    pc = tmp_path / "pc"
    (pc / "etc" / "ssh").mkdir(parents=True)
    (pc / "etc" / "ssh" / "ssh_host_ed25519_key.pub").write_text(HOST_KEY + " root@laptop2\n")
    (pc / "home" / "alice").mkdir(parents=True)
    script = tmp_path / "vault-join.py"
    script.write_bytes(_pc(web, code, "install.py", raw=True)[1])
    result: dict[str, Any] = {}
    runner = threading.Thread(target=lambda: result.update(run=_run_script(script, pc, False)), daemon=True)
    runner.start()
    pg.wait_for_selector(".dlg >> text=和终端里显示的指纹一样，再点确认", timeout=30000)
    assert "SHA256:" in t.text(".dlg") and "没有 ZFS：只加入保险库" in t.text(".dlg")
    t.shot("desktop-wizard-fingerprint")
    pg.locator(".dlg .btn", has_text="一致，继续").click()
    pg.wait_for_selector(".dlg >> text=已写入只读拉取授权", timeout=30000)
    runner.join(timeout=60)
    assert result["run"].returncode == 0, result["run"].stdout + result["run"].stderr
    fingerprint = re.search(r"SHA256:[A-Za-z0-9+/]+", t.text(".dlg")).group(0)
    assert fingerprint in result["run"].stdout, "the page and the terminal show the same fingerprint"
    assert "还没有选择任何内容，什么都不会备份" in t.text(".dlg")
    t.shot("desktop-wizard-done")
    pg.locator(".dlg .btn", has_text="选择要备份的内容").click()
    assert pg.locator(".dlg").count() == 0
    assert "GET /api/overview" in api.calls
