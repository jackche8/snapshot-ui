"""The v2 vault page (web/pve/, template A「三栏文件管理器」, ppwiki decision #14) in a real headless browser.

Where the data comes from:
  - every endpoint of the contract (vault_web/contract.py ENDPOINTS) is answered from tests/fixtures/pve_api/*.json,
    the one authoritative copy: a GET matches a fixture's query exactly, a POST its whole body exactly; when several
    fixtures answer the same request (an error and a success), the test picks one with FakeApi.use (a scene).  Every
    request the page sends is checked with contract.validate_request and every answer that goes back (fixture,
    generated no_route, or an answer a test injects) with contract.validate_response.  A request no fixture covers
    fails the test; it is never passed on to a real service.  Injected answers are only for what no fixture can hold
    (see FakeApi.inject);
  - a test that needs the real chain (password login, the real join script, real time points) names the endpoints
    it forwards to the real page service (FORWARD_*).  Those answers come from the real vault_web, which is not on
    the new contract yet (sub-task 3), so they are not contract-checked: those tests assert what the user sees;
  - the page's own files (/, /app.js, /app.css) come from the real page service, with its headers.

Screenshots go to .pp/gate/pve-page/, or to $PVE_PAGE_SHOTS (desktop 1440×900, phone 390×844).
"""
from __future__ import annotations

import base64
import copy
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
SHOTS = Path(os.environ.get("PVE_PAGE_SHOTS") or PROJECT_ROOT / ".pp" / "gate" / "pve-page")  # docs/pve-page/render.py sets it
DESKTOP, PHONE = {"width": 1440, "height": 900}, {"width": 390, "height": 844}
NOW = "2026-12-13T11:45:00Z"  # the fixtures' server time (overview.now)
needs_node = pytest.mark.skipif(NODE is None, reason="没有找到 node，页面脚本的纯函数测试跑不了")

# Endpoints a test may send to the real page service instead of the fixtures (declared per test).
FORWARD_LOGIN = frozenset({("GET", "/api/session"), ("POST", "/api/login")})
FORWARD_HISTORY = frozenset({("GET", "/api/snapshots"), ("GET", "/api/ls"), ("GET", "/api/preview"), ("GET", "/api/versions"),
                             ("GET", "/api/file"), ("POST", "/api/restore-command")})
FORWARD_JOIN = frozenset({("POST", "/api/join"), ("GET", "/api/join"), ("POST", "/api/join/confirm"), ("POST", "/api/join/cancel")})


def fixture(name: str) -> dict[str, Any]:
    from vault_web import contract

    return copy.deepcopy(contract.load_fixtures()[name])


# ---------------------------------------------------------------------------
# The fake API
# ---------------------------------------------------------------------------

class FakeApi:
    """`scene`: fixtures that win over the others for the same request (an error for a folder, another overview).
    `forward`: endpoints sent to the real page service for this test only.
    When several successful fixtures answer the same request and neither the scene nor DEFAULTS picks one, the test
    fails (no silent choice by name)."""

    DEFAULTS = ("overview__mixed", "session__logged_in")  # the usual answers where other fixtures answer the same request

    def __init__(self, upstream: Web, scene: tuple[str, ...] = (), delay_scale: float = 0.0,
                 forward: frozenset[tuple[str, str]] = frozenset()) -> None:
        from vault_web import contract

        self.contract, self.upstream = contract, upstream
        self.fixtures = contract.load_fixtures()
        for name, fx in self.fixtures.items():
            assert contract.validate_fixture(fx) == [], name
        assert set(forward) <= set(contract.ENDPOINTS), set(forward) - set(contract.ENDPOINTS)
        self.forward, self.delay_scale = frozenset(forward), delay_scale
        self.scene: list[str] = []
        self.use(*scene)
        self.injected: dict[tuple[str, str, str], tuple[int, Any]] = {}
        self.held: dict[tuple[str, str, str], threading.Event] = {}  # answers held back until the test lets them go
        self.calls: list[str] = []
        self.requests: list[tuple[str, str, Any]] = []
        self.posts: list[tuple[str, Any]] = []
        self.bad: list[str] = []        # contract violations, in what the page sent or what went back
        self.misses: list[str] = []     # requests no fixture covers
        self.forwarded: list[str] = []  # requests that went to the real service (declared in `forward`)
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

    def use(self, *scene: str) -> None:
        unknown = [n for n in scene if n not in self.fixtures]
        assert not unknown, unknown
        self.scene = list(scene)

    @staticmethod
    def _key(method: str, path: str, data: Any) -> tuple[str, str, str]:
        return (method, path, json.dumps(data, sort_keys=True, ensure_ascii=False))

    def inject(self, method: str, path: str, data: Any, status: int, body: Any) -> None:
        """Answer exactly this request with (status, body).  Only for an answer no fixture can hold: a fixture's answer
        must be what the real service says for that request (tests/test_pve_api_contract.py).  The answer is validated
        like any other."""
        self.injected[self._key(method, path, data)] = (status, body)

    def hold(self, method: str, path: str, data: Any) -> threading.Event:
        """Keep the answer to exactly this request back until the returned event is set (the answer is the fixture's)."""
        gate = self.held[self._key(method, path, data)] = threading.Event()
        return gate

    def selection_posts(self) -> list[Any]:
        return [body for path, body in self.posts if path == "/api/selection"]

    def asked(self, method: str, path: str) -> list[Any]:
        return [data for m, p, data in self.requests if (m, p) == (method, path)]

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def check(self) -> None:
        """What every test ends with: nothing outside the contract, nothing without a fixture, and every real save
        is the dry run before it with only dry_run taken away."""
        assert self.bad == [], self.bad
        assert self.misses == [], self.misses
        sel = self.selection_posts()
        for i, body in enumerate(sel):
            if not body.get("dry_run"):
                assert i > 0 and sel[i - 1] == {**body, "dry_run": True}, ("a save without the same dry run just before it", body)

    def _pick(self, method: str, path: str, data: Any) -> dict[str, Any] | None:
        key = "body" if method == "POST" else "query"
        same = [fx for fx in self.fixtures.values()
                if (fx["request"]["method"], fx["request"]["path"]) == (method, path) and fx["request"][key] == data]
        for name in [*self.scene, *self.DEFAULTS]:
            if self.fixtures[name] in same:
                return self.fixtures[name]
        same.sort(key=lambda fx: (fx["response"]["status"] != 200, fx["name"]))
        ok = [fx["name"] for fx in same if fx["response"]["status"] == 200]
        if len(ok) > 1:
            with self.lock:
                self.bad.append(f"{method} {path} {data}: several fixtures answer it ({ok}); pick one with a scene")
        return same[0] if same else None

    def handle(self, h: BaseHTTPRequestHandler, method: str) -> None:
        url = urllib.parse.urlsplit(h.path)
        raw = h.rfile.read(int(h.headers.get("Content-Length") or 0)) if method == "POST" else b""
        if not url.path.startswith("/api/"):
            self._forward(h, method, raw)  # the page's own files
            return
        data: Any = dict(urllib.parse.parse_qsl(url.query, keep_blank_values=True)) if method == "GET" else json.loads(raw or b"{}")
        with self.lock:
            self.calls.append(f"{method} {url.path}")
            self.requests.append((method, url.path, data))
            if method == "POST":
                self.posts.append((url.path, data))
        if (method, url.path) in self.forward:
            with self.lock:
                self.forwarded.append(f"{method} {url.path}")
            self._forward(h, method, raw)
            return
        errs = [f"{method} {url.path} {data}: {e}" for e in self.contract.validate_request(method, url.path, data)]
        key = self._key(method, url.path, data)
        if key in self.held:  # before the answer is picked: a held request gets the scene of the moment it is let go
            if not self.held[key].wait(30):
                with self.lock:
                    self.bad.append(f"held answer never released: {key}")
        injected = self.injected.get(key)
        fx = None if injected else self._pick(method, url.path, data)
        if injected:
            status, body = injected
        elif fx is None:
            with self.lock:
                self.misses.append(f"{method} {url.path} {json.dumps(data, ensure_ascii=False)}")
            status, body = self.contract.error_body("no_route", "假服务：这个请求没有样例数据")
        else:
            status, body = fx["response"]["status"], fx["response"]["body"]
            time.sleep(fx["response"]["delay_ms"] / 1000 * self.delay_scale)
        who = fx["name"] if fx else "injected" if injected else "no_route"
        errs += [f"answer {who} to {method} {url.path} {data}: {e}"
                 for e in self.contract.validate_response(method, url.path, status, body, data if method == "POST" else None)]
        with self.lock:
            self.bad += errs
        if url.path == "/api/file" and status == 200:  # the fixture writes the file as {content_type, filename, data_b64}
            out, ctype = base64.b64decode(body["data_b64"]), body["content_type"]
            disposition = "inline" if data.get("inline") == "1" else f"attachment; filename=\"{body['filename']}\""
        else:
            out, ctype, disposition = json.dumps(body, ensure_ascii=False).encode(), "application/json; charset=utf-8", None
        h.send_response(status)
        h.send_header("Content-Type", ctype)
        if disposition:
            h.send_header("Content-Disposition", disposition)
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
    from test_snapshot_ui_e2e import launch_chromium  # 同一套找浏览器的规则

    SHOTS.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS")}
    with sync_api.sync_playwright() as p:
        b = launch_chromium(sync_api, p, args=["--lang=zh-CN"], env={**env, "LANG": "zh_CN.UTF-8"})
        yield b
        b.close()


class Ui:
    """One browser tab on the page; collects script errors and checks there is no sideways scrolling."""

    def __init__(self, browser: Any, base: str, size: dict[str, int], now: str) -> None:
        self.ctx = browser.new_context(viewport=size, locale="zh-CN", timezone_id="UTC", device_scale_factor=1,
                                       has_touch=size["width"] < 600)
        self.pg = self.ctx.new_page()
        self.pg.set_default_timeout(8000)
        self.pg.clock.set_fixed_time(now)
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

    def focused(self) -> dict[str, Any]:
        return self.pg.evaluate("""() => { const a = document.activeElement
          return { key: a && a.dataset ? a.dataset.key || null : null, text: a ? (a.getAttribute('aria-label') || a.textContent).trim() : '',
                   inDialog: !!(a && a.closest('.dlg')) } }""")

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

    def duplicate_keys(self) -> list[str]:
        return self.pg.evaluate("""() => { const seen = new Map()
          for (const el of document.querySelectorAll('[data-key]')) seen.set(el.dataset.key, (seen.get(el.dataset.key) || 0) + 1)
          return [...seen].filter(([, n]) => n > 1).map(([k]) => k) }""")

    def shot(self, name: str) -> None:
        self.pg.wait_for_timeout(50)
        self.pg.screenshot(path=str(SHOTS / f"{name}.png"))

    def close(self) -> None:
        self.ctx.close()
        assert not self.errors, self.errors


@pytest.fixture
def ui(browser: Any):
    tabs: list[Ui] = []

    def _open(base: str, size: dict[str, int] = DESKTOP, now: str = NOW) -> Ui:
        tab = Ui(browser, base, size, now)
        tabs.append(tab)
        return tab

    yield _open
    for tab in tabs:
        tab.close()


@pytest.fixture
def fake(chain: Chain):
    apis: list[FakeApi] = []

    def _make(*scene: str, delay_scale: float = 0.0, forward: frozenset[tuple[str, str]] = frozenset()) -> FakeApi:
        api = FakeApi(chain.web, scene, delay_scale, forward)
        apis.append(api)
        return api

    yield _make
    for api in apis:
        api.close()
        api.check()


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


def until(cond: Any, what: str, timeout: float = 8.0) -> None:
    """Wait for something the fake API sees (not the page): polls, no fixed sleep."""
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, what
        time.sleep(0.02)


LATEST = "code-20261213T112000Z-k3v9d2qa"           # desktop's newest time point in the fixtures
LAPTOP_LATEST = "code-20261213T090000Z-a7c2e9f1"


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
    from vault_web import contract

    js, html, css = (APP_JS.read_text(), (PAGE / "index.html").read_text(), (PAGE / "app.css").read_text())
    # Names from a computer (file names, paths, reasons) reach the page as text only.
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function", "srcdoc", "javascript:"):
        assert banned not in js, banned
    assert not re.search(r"<script(?![^>]*\bsrc=)", html), "no inline script: the page's CSP would refuse it anyway"
    assert not re.search(r"\son[a-z]+\s*=", html) and "http://" not in html.replace("http://www.w3.org/", "") and "https://" not in html
    assert "url(" not in css and "@import" not in css, "nothing is loaded from anywhere else"
    # Every address the page calls is in the contract; nothing destructive.
    called = set(re.findall(r"'(/api/[a-z/-]+)'", js))
    assert called and called <= {path for _method, path in contract.ENDPOINTS}, called - {path for _m, path in contract.ENDPOINTS}
    assert "/api/dirs" not in called, "v2 changes what is backed up only through /api/selection"
    assert not re.search(r"/api/[a-z/-]*(delete|destroy|release|rollback|prune|hold|retention)|keep_all_days\s*:|keep_daily_days\s*:", js, re.I)
    assert "method: 'DELETE'" not in js and "'PUT'" not in js
    # Frequency and retention come from the computer's report (overview keep), never written into the page (N5).
    assert not re.search(r"\d+\s*天|每\s*\d+\s*分钟", js), re.findall(r".{20}(?:\d+\s*天|每\s*\d+\s*分钟).{10}", js)
    # How long a restore command or a join code is valid comes from the answer's expires (item 7 of the 2nd batch).
    assert not re.search(r"\d+\s*(?:分钟|小时)内有效", js), re.findall(r".{20}\d+\s*(?:分钟|小时)内有效.{10}", js)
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

def test_live_browse_sizes_and_save(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    # Wide screen: the first computer opens by itself, on its live files.
    pg.wait_for_selector(".rows .trow")
    assert pg.locator(".pcrow.on .nm").inner_text() == "desktop"
    assert pg.locator(".when select").input_value() == "live" and "现在 · 电脑上的实时文件" in t.text(".when select")
    side = t.text(".side")
    assert "电脑 · 5 台" in side and "desktop 上可浏览的目录" in side
    assert "在线 · 上次 今天 11:20 · 已选 7.8 GB" in side
    assert "离线（最后在线 今天 09:12）" in side and "保险库空间已用 88%，接近上限" in side, "laptop"
    assert "未勾选" in t.text(".pcrow >> nth=4"), "spare has nothing selected"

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
    assert "保险库已用 39 GB / 50 GB（78%）" in foot and "每 20 分钟自动备份 · 下一轮 12:00" in foot
    assert "计算大小" not in pg.content() and "统计中" not in pg.content()
    assert "已保存。下一轮备份（12:00）时生效。" in t.text(".notes"), "revision 8 is saved but not applied yet"
    t.no_overflow("desktop live root")
    assert t.unnamed_buttons() == [] and t.duplicate_keys() == []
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
    assert t.duplicate_keys() == [], "the tree, the list and the pane each have their own focus keys"

    # Tick「old」again, save: dry run first, its notices in a confirmation, then the real save — the fixture pair.
    old.locator("input").check()
    assert "未保存：新增 1 项" in t.text(".foot.dirty") and "已停止同步" not in old.inner_text()
    assert "已保存" not in t.text(".notes"), "no 「已保存」 banner next to unsaved changes"
    t.shot("desktop-unsaved")
    pg.locator(".foot .btn.pri").click()
    dlg = pg.locator(".dlg")
    dlg.wait_for()
    seen = dlg.inner_text()
    assert "保存 1 处改动" in seen and "恢复同步" in seen and "/data/projects/old" in seen
    assert "重新勾选 /data/projects/old 会恢复整个文件夹" in seen and "保存后，下一轮备份（12:00）时生效。" in seen
    t.no_overflow("save confirmation")
    t.shot("desktop-save-confirm")
    dlg.locator("footer .btn.pri").click()
    pg.wait_for_selector("#toast >> text=已保存。下一轮备份（12:00）时生效")
    assert api.selection_posts() == [fixture("selection_post__dry_run")["request"]["body"], fixture("selection_post__saved")["request"]["body"]]
    pg.wait_for_selector(".foot:not(.dirty)")

    # The fixtures do not change after a save: start again from revision 8.
    pg.reload()
    pg.wait_for_selector(".rows .trow >> text=notes")
    # Include mode: build/ is ticked over .gitignore; other.txt can be ticked; untick shows the computer's retention rule.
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

    # Keyboard (N3): Space ticks, Enter saves; inside the confirmation Tab cycles, Escape gives focus back to 保存勾选.
    t.row("archive").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=2018.md")
    t.row("2018.md").locator("input").focus()
    pg.keyboard.press("Space")
    assert "未保存：新增 1 项" in t.text(".foot.dirty")
    pg.locator(".foot .btn.pri").focus()
    pg.keyboard.press("Enter")
    pg.locator(".dlg").wait_for()
    assert "勾选里面的一项时，会加入整个 /data/notes/archive" in t.text(".dlg")
    order = []
    for _ in range(7):
        pg.keyboard.press("Tab")
        f = t.focused()
        assert f["inDialog"], ("Tab left the dialog", f)
        order.append(f["text"])
    assert order[:3] == order[3:6] and len(set(order[:3])) == 3, order
    pg.keyboard.press("Shift+Tab")
    assert t.focused()["inDialog"]
    pg.keyboard.press("Escape")
    assert pg.locator(".dlg").count() == 0
    f = t.focused()
    assert f["key"] == "foot:save" and f["text"] == "保存勾选", f

    # The selection being confirmed is frozen (B7): a tick sent while the dialog is open changes nothing,
    # and what is saved is exactly what was tried.
    pg.keyboard.press("Enter")
    pg.locator(".dlg").wait_for()
    pg.evaluate("() => document.querySelector('.tree .tr input[aria-label^=\"勾选 docs\"]').click()")
    assert "未保存：新增 1 项" in t.text(".foot.dirty") and "取消" not in t.text(".foot.dirty .dirtytxt")
    pg.locator(".dlg footer .btn.pri").click()
    pg.wait_for_selector("#toast >> text=已保存")
    assert api.selection_posts()[-2:] == [fixture("selection_post__dry_run_adds_whole")["request"]["body"],
                                          fixture("selection_post__saved_adds_whole")["request"]["body"]]

    # Untick every unit: the last one cannot go (「至少保留一项」).
    t.tree("/data").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=docs")
    t.row("docs").locator("input").uncheck()
    notes_box = t.row("notes").locator("input")
    notes_box.click()  # partial → all while online
    notes_box.uncheck()
    projects_box = t.row("projects").locator("input")
    projects_box.click()  # partial → all
    assert projects_box.is_disabled() and t.row("projects").locator("label.cbx").get_attribute("title") == "至少保留一项"


def test_draft_is_the_real_change(fake: Any, ui: Any) -> None:
    """B7: re-ticking a file inside an excluded folder brings back the whole folder; unticking the file again leaves
    the rest of the folder in.  The page must still see an unsaved change (the review's counterexample)."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=projects")
    t.row("projects").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=old")
    t.row("old").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=notes.txt")
    t.row("notes.txt").locator("input").check()
    assert t.row("v1.zip").locator("input").is_checked(), "ticking one file brings back the whole old/"
    t.row("notes.txt").locator("input").uncheck()
    assert t.row("v1.zip").locator("input").is_checked() and not t.row("notes.txt").locator("input").is_checked()
    assert pg.locator(".foot.dirty").count() == 1, "old/ is back except notes.txt: that is a change"
    assert "未保存：新增 1 项" in t.text(".foot.dirty")
    pg.locator(".foot .btn", has_text="撤销").click()
    assert pg.locator(".foot.dirty").count() == 0 and not t.row("v1.zip").locator("input").is_checked()
    # Decision #18: unticking .env is allowed and really excludes it; the page shows exactly that.
    t.tree("projects").locator(".nmb").click()
    env = t.row(".env").locator("input")
    assert env.is_enabled() and env.is_checked()
    env.uncheck()
    assert not env.is_checked() and "未保存：取消 1 项" in t.text(".foot.dirty")
    pg.locator(".foot .btn", has_text="撤销").click()


def test_switching_computers_asks_before_dropping_changes(fake: Any, ui: Any) -> None:
    """B7: unsaved changes are not dropped silently when another computer is picked."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=restore")
    t.row("restore").locator("input").check()
    pg.locator(".pcrow", has_text="studio").click()
    dlg = pg.locator(".dlg")
    dlg.wait_for()
    assert "desktop 上有 1 处勾选改动还没保存。切换到 studio 会丢掉这些改动。" in dlg.inner_text()
    t.no_overflow("switch guard")
    t.shot("desktop-switch-guard")
    dlg.locator("footer .btn", has_text="返回").click()
    assert pg.locator(".pcrow.on .nm").inner_text() == "desktop" and pg.locator(".foot.dirty").count() == 1
    pg.locator(".pcrow", has_text="studio").click()
    pg.locator(".dlg footer .btn", has_text="丢掉改动").click()
    pg.wait_for_selector(".rows .trow >> text=work")
    assert pg.locator(".pcrow.on .nm").inner_text() == "studio" and pg.locator(".foot.dirty").count() == 0

    # studio: ticking work absorbs the units below it; the confirmation names them (notice objects).
    t.row("work").locator("input").click()  # partial → all
    assert "未保存：新增 1 项" in t.text(".foot.dirty")
    pg.locator(".foot .btn.pri").click()
    dlg.wait_for()
    seen = dlg.inner_text()
    assert "全部勾选" in seen and "/data/work" in seen
    assert "勾选 /data/work 会备份它下面的全部内容，/data/work/site 里之前取消的项会恢复。" in seen
    dlg.locator("footer .btn.pri").click()
    pg.wait_for_selector("#toast >> text=已保存")
    assert api.selection_posts() == [fixture("selection_post__dry_run_absorbs")["request"]["body"],
                                     fixture("selection_post__saved_absorbs")["request"]["body"]]


# ---------------------------------------------------------------------------
# Offline: untick only (B8)
# ---------------------------------------------------------------------------

def test_offline_computer_unticks_a_partial_item_and_saves(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=docs")
    pg.locator(".pcrow", has_text="laptop").click()
    pg.wait_for_selector(".notes >> text=电脑离线")
    pg.wait_for_selector(".rows .trow >> text=music")
    assert pg.locator(".when option[value=live]").is_disabled() and pg.locator(".when select").input_value() == LAPTOP_LATEST
    music = t.row("music").locator("input")
    assert music.evaluate("el => el.indeterminate") and music.is_enabled()
    assert t.row("music").locator("label.cbx").get_attribute("title") == "部分勾选，点一下取消整项"
    music.click()  # offline: a partial item is unticked as a whole, never ticked
    assert not music.is_checked() and not music.evaluate("el => el.indeterminate")
    assert "最后在线 今天 09:12" in t.text(".notes") and "可以取消已勾选的内容，新增勾选要等电脑上线" in t.text(".notes")
    assert "未保存：取消 1 项" in t.text(".foot.dirty") and "保留到 30 天" in t.text(".foot.dirty"), "laptop's own retention (keep)"
    t.no_overflow("offline partial")
    t.shot("desktop-offline-history")
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector("#toast >> text=已保存")
    assert api.selection_posts() == [fixture("selection_post__dry_run_laptop")["request"]["body"],
                                     fixture("selection_post__saved_laptop")["request"]["body"]]
    # Unticked items cannot be ticked while offline; the last unit cannot go.
    assert t.row("music").locator("input").is_disabled()
    assert t.row("music").locator("label.cbx").get_attribute("title") == "电脑离线，暂时只能取消勾选"
    t.row("documents").locator("input").uncheck()
    assert t.row("code").locator("input").is_disabled() and t.row("code").locator("label.cbx").get_attribute("title") == "至少保留一项"


def test_online_additions_are_not_saved_after_going_offline(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=restore")
    t.row("restore").locator("input").check()  # added while online
    assert "未保存：新增 1 项" in t.text(".foot.dirty")
    api.use("live_ls__error_offline")
    t.tree("projects").locator(".chev").click()  # expanding projects finds the computer offline
    pg.wait_for_selector("#toast >> text=电脑离线，已切到最近的时间点")
    pg.wait_for_selector(".rows .trow >> text=oldstuff")
    assert pg.locator(".when select").input_value() == LATEST and "离线" in t.text(".pcrow.on .chip")
    assert "未保存：新增 1 项" in t.text(".foot.dirty"), "the draft is kept"
    pg.locator(".foot .btn.pri").click()
    dlg = pg.locator(".dlg")
    dlg.wait_for()
    assert "电脑离线，这次改动暂时不能保存" in dlg.inner_text() and "/data/restore" in dlg.inner_text()
    assert api.selection_posts() == [fixture("selection_post__dry_run_restore")["request"]["body"]], \
        "the dry run only (it says widens=true): no real save while the computer is offline"
    dlg.locator("footer .btn", has_text="撤销全部改动").click()
    assert pg.locator(".foot.dirty").count() == 0
    # History rows of ticked folders can still be unticked offline (package.json is inside the projects unit).
    t.row("projects").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=package.json")
    t.row("package.json").locator("input").uncheck()
    assert "未保存：取消 1 项" in t.text(".foot.dirty")



def _go_offline_at_data(api: FakeApi, t: Ui) -> None:
    """Back to /data with only projects unfolded (the history fixtures cover those), then the computer is found offline."""
    pg = t.pg
    t.tree("/data").locator(".nmb").click()
    t.tree("notes").locator(".chev").click()  # fold notes: no history fixture for /data/notes
    api.use("live_ls__error_offline", "overview__desktop_offline")
    t.tree("projects").locator(".chev").click()  # unfolding projects finds the computer offline
    pg.wait_for_selector("#toast >> text=电脑离线，已切到最近的时间点")
    pg.wait_for_selector(".rows .trow >> text=oldstuff")


def test_offline_draft_that_widens_is_not_saved(fake: Any, ui: Any) -> None:
    """R1 (decision #20), the reviewer's counterexample (a): notes (include mode) is ticked as a whole folder, then
    todo.md is unticked.  The change list alone shows only 「不再同步 todo.md」, but other.txt and the rest of notes are
    now backed up: the dry run says widens=true.  Offline that is not saved, and the list says where the range grows.
    Only unticking todo.md (widens=false) is saved offline; online the widening change is shown and saved."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    narrow = [fixture(f"selection_post__{k}_notes_uncheck_todo")["request"]["body"] for k in ("dry_run", "saved")]
    wide = [fixture(f"selection_post__{k}_notes_whole_but_todo")["request"]["body"] for k in ("dry_run", "saved")]

    def open_notes() -> None:
        pg.wait_for_selector(".rows .trow >> text=notes")
        t.row("notes").locator(".nmb").click()
        pg.wait_for_selector(".rows .trow >> text=todo.md")

    def whole_but_todo() -> None:
        pg.wait_for_selector(".rows .trow >> text=notes")
        t.row("notes").locator("input").click()  # partial (include mode) → the whole folder
        open_notes()
        assert t.row("other.txt").locator("input").is_checked(), "the whole of notes: other.txt is in now"
        t.row("todo.md").locator("input").uncheck()
        assert "未保存：取消 1 项" in t.text(".foot.dirty"), "the list alone looks like an untick only"

    # Unticking only todo.md while offline: widens=false, saved.
    open_notes()
    t.row("todo.md").locator("input").uncheck()
    _go_offline_at_data(api, t)
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector("#toast >> text=已保存")
    assert api.selection_posts() == narrow

    # The widening draft while offline: the dry run goes out, nothing is saved, the list names notes.
    api.use()
    pg.reload()
    whole_but_todo()
    _go_offline_at_data(api, t)
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector(".dlg >> text=电脑离线，这次改动暂时不能保存")
    seen = t.text(".dlg")
    assert "备份范围有扩大" in seen and "/data/notes" in seen, seen
    t.no_overflow("offline widening refused")
    t.shot("desktop-offline-widens")
    assert api.selection_posts() == narrow + wide[:1], "the dry run only"
    pg.locator(".dlg footer .btn", has_text="返回").click()
    assert pg.locator(".foot.dirty").count() == 1, "the draft is kept"

    # Online the same change is shown for what it is before it is saved.
    api.use()
    pg.reload()
    whole_but_todo()
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector(".dlg >> text=保存 2 处改动")
    rows = [r.inner_text() for r in pg.locator(".dlg .chg li").all()]
    assert rows == ["备份范围有扩大\n/data/notes", "不再同步\n/data/notes/todo.md"], rows
    pg.locator(".dlg footer .btn.pri").click()
    pg.wait_for_selector("#toast >> text=已保存")
    assert api.selection_posts() == narrow + wide[:1] + wide

def test_going_offline_after_the_dry_run_is_checked_before_saving(fake: Any, ui: Any) -> None:
    """R1 (decision #20, item 2): right before the real save the page reads the overview again.  The dry run went out
    while desktop was online; by the time the user confirms, desktop is offline: an addition is not saved."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=projects")
    t.row("projects").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=old")
    t.row("old").locator("input").check()  # re-tick old/: an addition (the dry run has a notice, so a confirmation)
    pg.locator(".foot .btn.pri").click()
    dlg = pg.locator(".dlg")
    dlg.wait_for()
    overviews = len(api.asked("GET", "/api/overview"))
    api.use("overview__desktop_offline")  # desktop goes offline now
    dlg.locator("footer .btn.pri").click()
    pg.wait_for_selector(".dlg >> text=电脑已经离线，这次改动暂时不能保存")
    assert "/data/projects/old" in t.text(".dlg") and "离线时只能取消勾选" in t.text(".dlg")
    assert "离线（最后在线 今天 11:44）" in t.text(".pcrow.on"), t.text(".pcrow.on")
    assert len(api.asked("GET", "/api/overview")) == overviews + 1, "the overview is read again before the real save"
    assert api.selection_posts() == [fixture("selection_post__dry_run")["request"]["body"]], "the dry run only, no real save"
    pg.locator(".dlg footer .btn", has_text="返回").click()
    assert pg.locator(".foot.dirty").count() == 1, "the draft is kept"


def test_offline_tidied_selection_with_additions_is_not_saved(fake: Any, ui: Any) -> None:
    """R1 (decision #20): offline, the user only unticks; PVE's tidied version of it adds something (its dry run says
    widens=true).  Nothing is saved.  Injected answers: only an injected answer can differ from
    the canonical selection the page sends (see test_the_server_selection_is_what_is_saved)."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    dry = fixture("selection_post__dry_run_laptop")["request"]["body"]  # laptop: untick music
    tidy = copy.deepcopy(dry["selection"])
    tidy["units"] = sorted(tidy["units"] + [{"path": "/home/alice/music", "include": None, "exclude": []}], key=lambda u: u["path"])
    dry2 = {**dry, "selection": tidy}
    for body in (dry, dry2):
        api.inject("POST", "/api/selection", body, 200,
                   {"revision": None, "applies_at": None, "notices": [], "selection": tidy, "widens": True})
    pg.wait_for_selector(".rows .trow >> text=docs")
    pg.locator(".pcrow", has_text="laptop").click()
    pg.wait_for_selector(".rows .trow >> text=music")
    t.row("music").locator("input").click()  # offline: the partial music is unticked as a whole
    assert "未保存：取消 1 项" in t.text(".foot.dirty")
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector(".dlg >> text=电脑离线，这次改动暂时不能保存")  # PVE's version widens: refused before any confirmation
    assert "全部勾选" in t.text(".dlg") and "/home/alice/music" in t.text(".dlg"), "PVE's version takes all of music"
    assert api.selection_posts() == [dry, dry2], "two dry runs, no real save"


# ---------------------------------------------------------------------------
# Previews, folder states, errors
# ---------------------------------------------------------------------------

def test_previews_and_folder_states(fake: Any, ui: Any) -> None:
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
    assert t.row("drafts").locator(".sz").inner_text() == "—", "subfolder of a unit: no stats in phase 1"
    t.row("manual.pdf").locator(".nmb").click()
    pg.wait_for_selector(".pv >> text=文件太大，不能预览")
    assert "4.6 MB" in t.text(".pv")
    t.row("drafts").locator(".nmb").click()
    pg.wait_for_selector(".blank >> text=空文件夹")
    # A big folder in pages of 200; one over 20,000 entries says only the first 20,000 are listed.
    t.tree("photos").locator(".nmb").click()
    pg.wait_for_selector(".more >> text=已显示 200 / 12,480 项")
    pg.locator(".more .btn", has_text="再加载 200 项").click()
    pg.wait_for_selector(".more >> text=已显示 400 / 12,480 项")
    t.row("IMG_00000.jpg").locator(".nmb").click()
    pg.wait_for_selector(".pv-img img")
    t.tree("scans").locator(".nmb").click()
    pg.wait_for_selector(".banner >> text=这个文件夹超过 20,000 项")

    # Unreadable folder, link, text and sensitive previews; gone and outside-the-root folders.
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
    assert "内容不在页面上显示，也不能在浏览器里下载" in t.text(".pv") and pg.locator(".pv pre").count() == 0
    t.shot("desktop-preview-sensitive")
    t.row("gone").locator(".nmb").click()
    pg.wait_for_selector(".blank >> text=这个位置不存在了")
    pg.locator(".blank .btn", has_text="回到上一级").click()
    t.row("link_out").locator(".nmb").click()
    pg.wait_for_selector(".blank >> text=这个位置不在可以浏览的根目录里")
    pg.locator(".blank .btn", has_text="回到上一级").click()
    pg.wait_for_selector(".rows .trow >> text=package.json")

    # Errors for a folder: busy and timeout offer a retry, with the message from the contract.
    for name, text in (("live_ls__error_busy", "这台电脑同时读取的请求太多，请稍后再试"), ("live_ls__error_timeout", "读取超时，请稍后再试")):
        api.use(name)
        t.tree("projects").locator(".nmb").click()
        pg.wait_for_selector(f".blank >> text={text}")
        assert pg.locator(".blank .btn", has_text="重试").count() == 1
    t.shot("desktop-error-timeout")
    api.use()
    pg.locator(".blank .btn", has_text="重试").click()
    pg.wait_for_selector(".rows .trow >> text=package.json")
    t.no_overflow("after retry")

    # Quota stopped: says so, and that no snapshot is deleted.
    api.use("overview__quota_stopped")
    pg.reload()
    pg.wait_for_selector(".notes .banner.failed")
    pg.wait_for_selector(".rows .trow >> text=docs")
    notes = t.text(".notes")
    assert "保险库空间已满，已停止备份；已有的时间点不会被删除" in notes and "保险库已用 48 GB / 50 GB（96%），含历史时间点" in notes
    assert "立即重试" not in notes, "retrying cannot help while the quota is full"
    assert "保险库空间已满，已停止备份" in t.text(".pcrow.on")
    t.shot("desktop-quota-stopped")


def test_sensitive_files_are_not_opened_in_history(fake: Any, ui: Any) -> None:
    """B6 (decision #17): a sensitive file the computer flagged is never previewed or downloaded through the browser,
    also when the page reopens it for a time point — after going offline, or when the user picks a time point."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=projects")
    t.row(".env").locator(".nmb").click()
    pg.wait_for_selector(".pv >> text=敏感文件，只显示信息")
    api.use("live_ls__error_offline")
    t.tree("projects").locator(".chev").click()
    pg.wait_for_selector("#toast >> text=电脑离线，已切到最近的时间点")
    pg.wait_for_selector(".pv-src >> text=的备份")
    pg.wait_for_selector(".pv >> text=敏感文件，只显示信息")
    assert "需要时用「找回命令」在那台电脑上找回" in t.text(".pv")
    assert pg.locator(".pv a[download]").count() == 0 and pg.locator(".pv .btn.pri", has_text="找回命令").is_enabled()

    api.use()
    pg.reload()
    pg.wait_for_selector(".rows .trow >> text=projects")
    t.row("projects").locator(".nmb").click()
    t.row(".env").locator(".nmb").click()
    pg.wait_for_selector(".pv >> text=敏感文件，只显示信息")
    pg.locator(".when select").select_option(LATEST)
    pg.wait_for_selector(".rows .trow >> text=logo.png")
    pg.wait_for_selector(".pv-src >> text=的备份")
    assert "敏感文件，只显示信息" in t.text(".pv") and "需要时用「找回命令」在那台电脑上找回" in t.text(".pv")
    assert pg.locator(".pv a[download]").count() == 0 and pg.locator(".pv .btn.pri", has_text="找回命令").is_enabled()
    t.no_overflow("history sensitive")
    t.shot("desktop-history-sensitive")
    assert api.asked("GET", "/api/preview") == [] and api.asked("GET", "/api/file") == [], "no history preview or download of .env"
    # Opened straight from a time point: the history list marks .env (sensitive, from the server), so the page shows
    # the information at once and asks for nothing — no preview, no versions, no download.
    api.use()
    pg.reload()
    pg.wait_for_selector(".rows .trow >> text=projects")
    pg.locator(".when select").select_option(LATEST)
    pg.wait_for_selector(".rows .trow >> text=oldstuff")
    t.row("projects").locator(".nmb").click()
    t.row(".env").locator(".nmb").click()
    pg.wait_for_selector(".pv >> text=敏感文件，只显示信息")
    assert pg.locator(".pv a[download]").count() == 0 and "310 B" in t.text(".pv")
    assert api.asked("GET", "/api/preview") == [] and api.asked("GET", "/api/versions") == [] and api.asked("GET", "/api/file") == []
    # Every other file of the time point opens with its preview and its versions (all have fixtures).
    for name, shown in (("package.json", ".pv pre.code"), ("a[1].log", ".pv pre"), ("dist.zip", ".pv >> text=不能预览"),
                        ("logo.png", ".pv-img img")):
        t.row(name).locator(".nmb").click()
        pg.wait_for_selector(shown)
        pg.wait_for_selector(".pv .vers-t small")
        assert re.fullmatch(r"\d+ 个时间点里有，\d+ 个不同的版本", t.text(".pv .vers-t small")), (name, t.text(".pv .vers-t small"))
        assert pg.locator(".pv a[download]").count() == 1, name
    assert [q["path"] for q in api.asked("GET", "/api/versions")] == [
        "/data/projects/package.json", "/data/projects/a[1].log", "/data/projects/dist.zip", "/data/projects/logo.png"]
    # The download link of an ordinary file gives the file itself.
    t.row("package.json").locator(".nmb").click()
    pg.wait_for_selector(".pv >> text=3 个时间点里有，2 个不同的版本")
    href = pg.locator(".pv a[download]").get_attribute("href")
    assert href == f"/api/file?source=desktop&snap={LATEST}&path=%2Fdata%2Fprojects%2Fpackage.json"
    assert pg.evaluate("(u) => fetch(u).then((r) => r.text())", href) == '{\n  "name": "app",\n  "version": "1.0.0"\n}\n'
    assert all(q["path"] != "/data/projects/.env" for q in api.asked("GET", "/api/preview") + api.asked("GET", "/api/versions"))


def test_focus_keys_are_unique(fake: Any, ui: Any) -> None:
    """N3: every focusable control has its own stable key (the tree and the list show the same folder)."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=projects")
    t.row("projects").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=package.json")
    t.tree("app").wait_for()
    assert t.duplicate_keys() == [], "app/ is in the tree and in the list: two checkboxes, two keys"


def test_dialog_keyboard(fake: Any, ui: Any) -> None:
    """N3: Tab stays inside a dialog and cycles; Escape puts focus back on the exact control that opened it."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=projects")
    pg.locator(".when select").select_option(LATEST)
    pg.wait_for_selector(".rows .trow >> text=oldstuff")
    t.row("projects").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=logo.png")
    t.row("package.json").locator(".nmb").click()
    pg.wait_for_selector(".pv pre.code")
    opener = pg.locator(".pv .btn.pri", has_text="找回命令")
    opener.focus()
    pg.keyboard.press("Enter")
    pg.wait_for_selector(".dlg >> text=code-vault-restore")
    seen = t.text(".dlg")
    assert "这条命令 15 分钟内有效（今天 12:00 失效），只能用一次" in seen, "restore_command__file: expires 12:00, server now 11:45"
    assert "不覆盖任何已有文件，同名自动加序号" in seen and "/data/projects/package.json" in seen
    t.no_overflow("restore command")
    t.shot("desktop-restore-command")
    n = pg.evaluate("() => [...document.querySelectorAll('.dlg button, .dlg [tabindex]')].filter((e) => !e.disabled).length")
    order = []
    for _ in range(2 * n + 1):
        pg.keyboard.press("Tab")
        f = t.focused()
        assert f["inDialog"], ("Tab left the dialog", order, f)
        order.append(f["text"])
    assert order[:n] == order[n:2 * n] and len(set(order[:n])) == n, order
    pg.keyboard.press("Shift+Tab")
    assert t.focused()["inDialog"]
    pg.keyboard.press("Escape")
    assert pg.locator(".dlg").count() == 0
    f = t.focused()
    assert f["key"] == "pv:restore" and f["text"] == "找回命令", f


def test_time_points_error_offers_a_retry(fake: Any, ui: Any) -> None:
    """N2: a time-point list that cannot be read is an error with a retry, not 「还没有时间点」."""
    api = fake("snapshots__error_host_unavailable")
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=docs")
    pg.locator(".pcrow", has_text="laptop").click()
    pg.wait_for_selector(".blank >> text=读不到时间点")
    assert "宿主机暂时没有响应" in t.text(".blank") and "还没有时间点" not in t.text(".list")
    api.use()
    pg.locator(".blank .btn", has_text="重试").click()
    pg.wait_for_selector(".rows .trow >> text=music")
    assert pg.locator(".when select").input_value() == LAPTOP_LATEST


def test_versions_error_offers_a_retry(fake: Any, ui: Any) -> None:
    """N2: a version list that cannot be read is an error with a retry, not 「没有」."""
    api = fake("versions__error_host_unavailable")
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=projects")
    pg.locator(".when select").select_option(LATEST)
    pg.wait_for_selector(".rows .trow >> text=oldstuff")
    t.row("projects").locator(".nmb").click()
    t.row("package.json").locator(".nmb").click()
    pg.wait_for_selector(".pv >> text=读不到这个文件的各个版本：宿主机暂时没有响应")
    api.use()
    pg.locator(".pv .btn", has_text="重试").click()
    pg.wait_for_selector(".pv >> text=3 个时间点里有，2 个不同的版本")
    # A time point that was cleaned up meanwhile: says so (only /data has a fixture for it, so fold projects first).
    t.tree("/data").locator(".nmb").click()
    t.tree("projects").locator(".chev").click()
    pg.locator(".when select").select_option("code-20261212T230000Z-w5t2mx7e")
    pg.wait_for_selector(".blank >> text=这个时间点里没有这个文件夹")
    assert "找不到这个文件或文件夹，或者这个时间点已经不在了" in t.text(".blank")


def test_server_time_and_settings_come_from_the_overview(fake: Any, ui: Any) -> None:
    """N5: 「今天」 follows the server's now, not the browser clock; frequency and retention come from the computer's
    report and nothing is promised without one."""
    api = fake()
    t = ui(api.base, now="2026-12-15T08:00:00Z")  # the browser clock is two days ahead of the server
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=docs")
    assert "上次 今天 11:20" in t.text(".pcrow.on")
    assert "每 20 分钟自动备份" in t.text(".foot")
    pg.locator(".pcrow", has_text="newpc").click()
    pg.wait_for_selector(".rows .trow >> text=games")
    foot, notes = t.text(".foot"), t.text(".notes")
    assert "按这台电脑的设置自动备份 · 下一轮 12:00" in foot and "分钟" not in foot
    assert "已加入，等待第一轮备份（12:00）" in notes
    assert pg.locator(".notes .btn", has_text="已请求立即备份").is_disabled(), "backup_requested: asked already"
    assert t.row("projects").locator(".sz").inner_text() == "下一轮统计"
    pg.locator(".pcrow", has_text="spare").click()
    pg.wait_for_selector(".rows .trow >> text=code")
    assert "还没有选择任何内容。勾选文件夹或文件并保存后，按这台电脑的设置自动备份。" in t.text(".foot")
    assert "未勾选" in t.text(".pcrow.on .chip")


def test_save_refused(fake: Any, ui: Any) -> None:
    """Refusals at the dry run or at the real save keep the draft; a conflict offers to reload.  The fixtures answer
    the body the page sends for ticking restore (selection_post__*_restore*), picked with scenes."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=restore")
    dry = fixture("selection_post__dry_run_restore")["request"]["body"]
    saved = fixture("selection_post__saved_restore")["request"]["body"]
    t.row("restore").locator("input").check()
    save = pg.locator(".foot .btn.pri")

    api.use("selection_post__dry_run_restore_error_host_unavailable")
    save.click()
    pg.wait_for_selector("#toast >> text=未保存：宿主机暂时没有响应")
    pg.wait_for_selector(".foot.dirty .btn.pri:not([disabled])")
    api.use("selection_post__saved_restore_error_host_unavailable")  # the dry run passes, the real save does not
    save.click()
    until(lambda: len(api.selection_posts()) == 3, "the dry run and then the real save")
    pg.wait_for_selector(".foot.dirty .btn.pri:not([disabled])")
    assert pg.locator("#toast div", has_text="未保存：宿主机暂时没有响应").count() == 2
    assert t.row("restore").locator("input").is_checked(), "nothing is lost when a save is refused"

    api.use("selection_post__dry_run_restore_error_conflict")
    save.click()
    pg.wait_for_selector(".dlg >> text=勾选已经在别处改过，请刷新后再保存")
    pg.locator(".dlg .btn", has_text="返回").click()
    assert pg.locator(".foot.dirty").count() == 1, "「返回」 keeps the draft"
    api.use("selection_post__saved_restore_error_conflict")
    save.click()
    pg.wait_for_selector(".dlg >> text=勾选已经在别处改过，请刷新后再保存")
    pg.locator(".dlg .btn", has_text="重新载入勾选").click()
    pg.wait_for_selector(".foot:not(.dirty)")
    assert not t.row("restore").locator("input").is_checked()
    assert api.selection_posts() == [dry, dry, saved, dry, dry, saved]

    # Login expired: back to the login form, nothing of the computer is left on the page.
    api.use("live_ls__error_unauthorized")
    t.tree("/data").locator(".nmb").click()
    pg.wait_for_selector("#login-password")
    assert pg.locator(".shell").count() == 0


def test_the_server_selection_is_what_is_saved(fake: Any, ui: Any) -> None:
    """The answer's selection (canonical_selection) is what counts.  If it differs from the draft, the page says so,
    lists the changes PVE's version makes, tries that version again and saves exactly that.
    Injected answers: the page always sends the canonical form, so the real service (and so every fixture) answers
    the same selection back; only an injected answer can show a difference."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=restore")
    dry = fixture("selection_post__dry_run_restore")["request"]["body"]
    tidy = copy.deepcopy(dry["selection"])
    for u in tidy["units"]:
        if u["path"] == "/data/restore":
            u["exclude"] = ["tmp/"]
    dry2 = {**dry, "selection": tidy}
    saved2 = {k: v for k, v in dry2.items() if k != "dry_run"}
    api.inject("POST", "/api/selection", dry, 200, {"revision": None, "applies_at": None, "notices": [], "selection": tidy, "widens": True})
    api.inject("POST", "/api/selection", dry2, 200, {"revision": None, "applies_at": None, "notices": [], "selection": tidy, "widens": True})
    api.inject("POST", "/api/selection", saved2, 200,
               {"revision": 9, "applies_at": "2026-12-13T12:00:00Z", "notices": [], "selection": tidy, "widens": True})
    t.row("restore").locator("input").check()
    assert "未保存：新增 1 项" in t.text(".foot.dirty")
    pg.locator(".foot .btn.pri").click()
    dlg = pg.locator(".dlg")
    dlg.wait_for()
    seen = dlg.inner_text()
    assert "PVE 按规则整理了这份勾选，和页面上的草稿不完全一样" in seen
    assert "新增一部分" in seen and "/data/restore" in seen, "the list is PVE's version: restore without tmp/"
    t.no_overflow("tidied selection")
    t.shot("desktop-save-tidied")
    dlg.locator("footer .btn.pri").click()
    pg.wait_for_selector("#toast >> text=已保存")
    assert api.selection_posts() == [dry, dry2, saved2], "PVE's version is tried, then saved exactly"
    pg.wait_for_selector(".foot:not(.dirty)")


def test_a_late_preview_of_another_computer_is_dropped(fake: Any, ui: Any) -> None:
    """N4: desktop and studio both have /data/README.md.  desktop's preview answers late, after the user has moved to
    studio and opened its README.md: the pane keeps studio's text."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=README.md")
    desktop_readme = {"source": "desktop", "root": "0", "path": "README.md"}
    gate = api.hold("GET", "/api/live/preview", desktop_readme)
    t.row("README.md").locator(".nmb").click()
    until(lambda: desktop_readme in api.asked("GET", "/api/live/preview"), "desktop's README.md is asked for")
    pg.locator(".pcrow", has_text="studio").click()
    pg.wait_for_selector(".rows .trow >> text=Desktop.txt")
    t.row("README.md").locator(".nmb").click()
    pg.wait_for_selector(".pv >> text=这是 studio，不是 desktop。")
    with pg.expect_request_finished(lambda r: "/api/live/preview" in r.url and "source=desktop" in r.url):
        gate.set()
    with pytest.raises(Exception, match="Timeout"):
        pg.wait_for_function("() => document.querySelector('.pv').innerText.includes('这台电脑的数据盘')", timeout=1000)
    assert "这是 studio，不是 desktop。" in t.text(".pv") and pg.locator(".pcrow.on .nm").inner_text() == "studio"


def test_rejoin_same_computer(fake: Any, ui: Any) -> None:
    """B9: adding a computer under a name PVE already has keeps its selection; the last step says so (from the
    overview), and 「查看和修改勾选」 opens its files.  Fixtures join_start__rejoin, join_status__rejoin_new,
    join_status__already_registered (hello), join_confirm__rejoin_queued, join_status__rejoin_ready/_done: one scene
    per step."""
    api = fake("join_status__rejoin_new")
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=docs")
    pg.locator(".top .btn.pri", has_text="添加电脑").click()
    pg.wait_for_selector(".dlg >> text=填写电脑信息")
    seen = t.text(".dlg")
    for title in ("在这台电脑的终端里运行一次", "核对主机指纹", "登记并写入只读授权"):
        assert title in seen
    pg.fill("#j-name", "desktop")
    pg.fill("#j-root", "/data/")
    pg.press("#j-root", "Enter")
    pg.wait_for_selector(".dlg .cmd >> text=sudo python3 /tmp/vault-join.py")
    command_step = t.text(".dlg")
    assert "这个名字已经登记过：主机密钥对得上才会继续，按同一台电脑处理" in command_step and "等待这台电脑报到" in command_step
    t.no_overflow("wizard command")
    t.shot("desktop-wizard-command")
    api.use("join_status__already_registered")  # the computer has said hello: same name, fingerprints to compare
    pg.wait_for_selector(".dlg >> text=和终端里显示的指纹一样，再点确认")
    assert "电脑已报到（desktop）" in t.text(".dlg") and "SHA256:6m3xR5S0yW1pQ8kZ2nB7vC4dF9gH0jK1lM2nO3pQ4rS" in t.text(".dlg")
    t.shot("desktop-wizard-fingerprint")
    polls = api.hold("GET", "/api/join", {"code": "J0inC0de-Example_desktop00"})  # no progress answer while confirming
    pg.locator(".dlg .btn", has_text="一致，继续").click()
    pg.wait_for_selector(".dlg >> text=PVE 正在登记这台电脑")
    api.use("join_status__rejoin_ready")
    polls.set()
    pg.wait_for_selector(".dlg >> text=等待电脑上的命令写入只读拉取授权")
    api.use("join_status__rejoin_done")
    pg.wait_for_selector(".dlg .joined >> text=PVE 上已经保存了这台电脑的勾选：3 项，按原来的勾选继续备份")
    t.no_overflow("wizard done")
    t.shot("desktop-wizard-done")
    pg.locator(".dlg .btn", has_text="查看和修改勾选").click()
    assert pg.locator(".dlg").count() == 0
    pg.wait_for_selector(".rows .trow >> text=docs")
    assert pg.locator(".pcrow.on .nm").inner_text() == "desktop" and t.row("docs").locator("input").is_checked()
    assert pg.locator(".foot.dirty").count() == 0
    assert api.asked("POST", "/api/join") == [{"name": "desktop", "root": "/data", "host": None, "port": 22}]
    assert api.asked("POST", "/api/join/confirm") == [{"code": "J0inC0de-Example_desktop00"}]
    # The join code's validity comes from the answer's expires (12:00) and the server's now (11:45).
    assert "加入码 15 分钟内有效（今天 12:00 失效），只能用一次" in command_step, command_step


# ---------------------------------------------------------------------------
# Real chain: password login and real time points (forwarded, see the module docstring)
# ---------------------------------------------------------------------------

def test_real_login_and_time_points(chain: Chain, fake: Any, ui: Any) -> None:
    names = _history(chain)
    newest, oldest = sorted(names)[-1], sorted(names)[0]
    api = fake(forward=FORWARD_LOGIN | FORWARD_HISTORY)
    t = ui(api.base)
    t.login()
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=projects")
    t.row("projects").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=package.json")
    pg.locator(".when select").select_option(newest)
    pg.wait_for_selector(".rows .trow >> text=app.py")
    assert pg.locator(".rows input[type=checkbox]").count() == 0, "ticking happens on the live files"
    long_row = t.row("很长的文件名" * 12 + ".md")
    assert long_row.count() == 1
    t.no_overflow("long name")
    # A file name that looks like markup is shown as text.
    t.row("src").locator(".nmb").click()
    odd = t.row("<img src=x onerror=alert(1)> & co.txt")
    odd.wait_for()
    assert pg.locator("img[src=x]").count() == 0 and pg.locator(".rows img").count() == 0
    t.tree("projects").locator(".nmb").click()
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
    # (The real service's expires is on the real clock, the overview's now is the fixture's: no number is asserted.)
    assert re.search(r"这条命令 .+，只能用一次", seen)
    pg.keyboard.press("Escape")
    assert t.focused()["text"] == "找回命令", "focus goes back to the button that opened the dialog"
    # Back to the live files with the ▶ button (fold projects first: the live fixtures have no src/ and no app.py).
    t.tree("/data").locator(".nmb").click()
    t.tree("projects").locator(".chev").click()
    pg.locator(".when .btn[aria-label=更新的时间点]").click()
    pg.locator(".when .btn[aria-label=更新的时间点]").click()
    pg.wait_for_selector(".rows input[type=checkbox]")
    assert pg.locator(".when select").input_value() == "live"
    assert {"GET /api/session", "POST /api/login", "GET /api/ls", "GET /api/preview", "GET /api/versions"} <= set(api.forwarded)


# ---------------------------------------------------------------------------
# Phone: list → files → preview
# ---------------------------------------------------------------------------

def test_phone_three_screens(fake: Any, ui: Any) -> None:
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
    assert t.text(".top h1").strip().endswith("desktop")
    assert "保险库已用 39 GB / 50 GB（78%）" in t.text(".foot"), "usage is shown on a phone too"
    t.no_overflow("phone files")
    t.shot("phone-2-files")
    box = t.row("restore").locator("label.cbx").bounding_box()
    assert box["width"] >= 40 and box["height"] >= 40, "touch target"
    t.row("restore").locator("input").check()
    t.no_overflow("phone unsaved")
    t.shot("phone-3-unsaved")
    # Back to the list and the same computer again: the draft is still there.
    pg.locator(".top .btn[aria-label=返回]").click()
    pg.locator(".pcrow", has_text="desktop").click()
    assert pg.locator(".foot.dirty").count() == 1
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
# Add a computer: the wizard with the real join script, then the new computer's files and first selection
# ---------------------------------------------------------------------------

def test_add_computer_wizard_end_to_end(joiner: tuple[Any, Web], ui: Any, tmp_path: Path) -> None:
    _host, web = joiner
    api = FakeApi(web, forward=FORWARD_LOGIN | FORWARD_JOIN)
    try:
        t = ui(api.base)
        t.login()
        _wizard(api, web, t, tmp_path)
    finally:
        api.close()
    api.check()


def _wizard(api: FakeApi, web: Web, t: Ui, tmp_path: Path) -> None:
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=docs")
    pg.locator(".top .btn.pri", has_text="添加电脑").click()
    pg.wait_for_selector(".dlg >> text=填写电脑信息")
    seen = t.text(".dlg")
    for title in ("在这台电脑的终端里运行一次", "核对主机指纹", "登记并写入只读授权"):
        assert title in seen
    pg.fill("#j-name", "Lap Top")
    pg.fill("#j-root", "/data/")
    pg.press("#j-root", "Enter")
    pg.wait_for_selector(".dlg .err:not(:empty)")
    assert pg.locator(".dlg .cmd").count() == 0, "a refused name produces no command"
    pg.fill("#j-name", "spare")  # the overview fixture's spare: joined, nothing selected yet
    pg.press("#j-name", "Enter")
    pg.wait_for_selector(".dlg .cmd >> text=sudo python3 /tmp/vault-join.py")
    # (The real service's expires is on the real clock, the overview's now is the fixture's: no number is asserted.)
    assert re.search(r"加入码 .+，只能用一次", t.text(".dlg")) and "等待这台电脑报到" in t.text(".dlg")
    command = pg.locator(".dlg .cmd code").first.inner_text()
    code = re.search(r"/j/([A-Za-z0-9_-]+)/install\.py", command).group(1)
    assert command.startswith(f"curl -fsS '{api.base}/j/{code}/install.py'") and "sha256sum -c" in command

    pc = tmp_path / "pc"
    (pc / "etc" / "ssh").mkdir(parents=True)
    (pc / "etc" / "ssh" / "ssh_host_ed25519_key.pub").write_text(HOST_KEY + " root@spare\n")
    (pc / "data").mkdir(parents=True)
    script = tmp_path / "vault-join.py"
    script.write_bytes(_pc(web, code, "install.py", raw=True)[1])
    result: dict[str, Any] = {}
    runner = threading.Thread(target=lambda: result.update(run=_run_script(script, pc, False)), daemon=True)
    runner.start()
    pg.wait_for_selector(".dlg >> text=和终端里显示的指纹一样，再点确认", timeout=30000)
    assert "SHA256:" in t.text(".dlg") and "没有 ZFS：只加入保险库" in t.text(".dlg")
    pg.locator(".dlg .btn", has_text="一致，继续").click()
    pg.wait_for_selector(".dlg >> text=已写入只读拉取授权", timeout=30000)
    runner.join(timeout=60)
    assert result["run"].returncode == 0, result["run"].stdout + result["run"].stderr
    fingerprint = re.search(r"SHA256:[A-Za-z0-9+/]+", t.text(".dlg")).group(0)
    assert fingerprint in result["run"].stdout, "the page and the terminal show the same fingerprint"
    # The last step says what PVE really has for this computer (from the overview), not a fixed sentence.
    pg.wait_for_selector(".dlg .joined >> text=还没有勾选任何内容，什么都不会备份")
    pg.locator(".dlg .btn", has_text="选择要备份的内容").click()
    assert pg.locator(".dlg").count() == 0

    # The new computer: its live files, nothing ticked, then the first selection saved (dry run, then the real save).
    pg.wait_for_selector(".rows .trow >> text=photos")
    assert pg.locator(".pcrow.on .nm").inner_text() == "spare"
    assert not t.row("code").locator("input").is_checked() and not t.row("photos").locator("input").is_checked()
    assert "还没有选择任何内容" in t.text(".foot")
    t.row("code").locator("input").check()
    assert "未保存：新增 1 项" in t.text(".foot.dirty")
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector("#toast >> text=已保存")
    assert api.selection_posts() == [fixture("selection_post__dry_run_first")["request"]["body"],
                                     fixture("selection_post__saved_first")["request"]["body"]]
    assert {"POST /api/join", "GET /api/join", "POST /api/join/confirm"} <= set(api.forwarded)
