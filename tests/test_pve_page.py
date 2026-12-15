"""备份保险库第二版第一期页面（web/pve/，模板 D「目录 + 更改记录式」，ppwiki 决策 #35）浏览器测试。

数据全部来自权威契约（vault_web/contract.py + tests/fixtures/pve_api/*.json）或转发给真实 vault_web；
页面静态文件由真实 vault_web 提供，校验 CSP 与静态白名单。截图输出到 .pp/gate/pve-page/（或 $PVE_PAGE_SHOTS）。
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

from conftest import PROJECT_ROOT, load_script_module
from test_vault_intake import HOST_KEY
from test_vault_web import PASSWORD, PNG, Chain, Web, _pc, _run_script, chain, contract_errors, joiner  # noqa: F401
from test_vault_live import SELECTION as LIVE_SELECTION, cvc, pc  # noqa: F401
from test_vault_live_host import host  # noqa: F401

PAGE = PROJECT_ROOT / "web" / "pve"
JS_FILES = ("app.js", "logic.js", "dom.js", "api.js", "ui-chrome.js", "ui-browse.js", "ui-scope.js", "ui-dialogs.js")
NODE = shutil.which("node") or ("/opt/node22/bin/node" if os.path.exists("/opt/node22/bin/node") else None)
SHOTS = Path(os.environ.get("PVE_PAGE_SHOTS") or PROJECT_ROOT / ".pp" / "gate" / "pve-page")
DESKTOP, PHONE = {"width": 1440, "height": 900}, {"width": 390, "height": 844}
NOW = "2026-12-13T11:45:00Z"
LATEST = "code-20261213T112000Z-k3v9d2qa"
PREV_SNAP = "code-20261213T110000Z-p81nz0cw"
LAPTOP_LATEST = "code-20261213T090000Z-a7c2e9f1"
needs_node = pytest.mark.skipif(NODE is None, reason="没有找到 node，页面脚本的纯函数测试跑不了")

FORWARD_LOGIN = frozenset({("GET", "/api/session"), ("POST", "/api/login"), ("POST", "/api/logout")})
FORWARD_HISTORY = frozenset({
    ("GET", "/api/snapshots"), ("GET", "/api/ls"), ("GET", "/api/preview"),
    ("GET", "/api/versions"), ("GET", "/api/history"), ("GET", "/api/file"), ("POST", "/api/restore-command"),
})
FORWARD_JOIN = frozenset({("POST", "/api/join"), ("GET", "/api/join"), ("POST", "/api/join/confirm"), ("POST", "/api/join/cancel")})


def fixture(name: str) -> dict[str, Any]:
    from vault_web import contract

    return copy.deepcopy(contract.load_fixtures()[name])


def widened_over(saved: str, selection: dict[str, Any]) -> list[str]:
    from snapshot_ui.contract import common

    return common().selection_widened(fixture(saved)["response"]["body"]["selection"], selection)


def narrowed_over(saved: str, selection: dict[str, Any]) -> list[str]:
    from snapshot_ui.contract import common

    return common().selection_narrowed(fixture(saved)["response"]["body"]["selection"], selection)


def until(cond: Any, what: str, timeout: float = 8.0) -> None:
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, what
        time.sleep(0.02)


def norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


# ---------------------------------------------------------------------------
# FakeApi（与旧测试相同：真实 vault_web 静态文件 + 权威夹具双向契约校验）
# ---------------------------------------------------------------------------

class FakeApi:
    DEFAULTS = ("overview__mixed", "session__logged_in", "selection_result__pending")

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
        self.held: dict[tuple[str, str, str], tuple[threading.Event, bool]] = {}
        self.calls: list[str] = []
        self.requests: list[tuple[str, str, Any]] = []
        self.answers: list[tuple[str, str, Any]] = []
        self.posts: list[tuple[str, Any]] = []
        self.bad: list[str] = []
        self.misses: list[str] = []
        self.forwarded: list[str] = []
        self.real: list[tuple[str, str, Any, int, bytes]] = []
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def log_message(self, *_a: Any) -> None:
                pass

            def do_GET(self) -> None:
                fake.handle(self, "GET")

            def do_POST(self) -> None:
                fake.handle(self, "POST")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def use(self, *scene: str) -> None:
        unknown = [n for n in scene if n not in self.fixtures]
        assert not unknown, unknown
        self.scene = list(scene)

    @staticmethod
    def _key(method: str, path: str, data: Any) -> tuple[str, str, str]:
        return (method, path, json.dumps(data, sort_keys=True, ensure_ascii=False))

    def inject(self, method: str, path: str, data: Any, status: int, body: Any) -> None:
        self.injected[self._key(method, path, data)] = (status, body)

    def hold(self, method: str, path: str, data: Any, once: bool = False) -> threading.Event:
        gate = threading.Event()
        self.held[self._key(method, path, data)] = (gate, once)
        return gate

    def selection_posts(self) -> list[Any]:
        return [body for path, body in self.posts if path == "/api/selection"]

    def asked(self, method: str, path: str) -> list[Any]:
        return [data for m, p, data in self.requests if (m, p) == (method, path)]

    def answered(self, method: str, path: str) -> list[Any]:
        return [data for m, p, data in self.answers if (m, p) == (method, path)]

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def check(self) -> None:
        assert self.bad == [], self.bad
        assert self.misses == [], self.misses
        sel = self.selection_posts()
        for i, body in enumerate(sel):
            if not body.get("dry_run"):
                assert i > 0 and sel[i - 1] == {**body, "dry_run": True}, ("a save without dry_run just before it", body)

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
            self._forward(h, method, raw)
            return
        data: Any = dict(urllib.parse.parse_qsl(url.query, keep_blank_values=True)) if method == "GET" else json.loads(raw or b"{}")
        with self.lock:
            self.calls.append(f"{method} {url.path}")
            self.requests.append((method, url.path, data))
            if method == "POST":
                self.posts.append((url.path, data))
        errs = [f"{method} {url.path} {data}: {e}" for e in self.contract.validate_request(method, url.path, data)]
        if (method, url.path) in self.forward:
            with self.lock:
                self.forwarded.append(f"{method} {url.path}")
                self.bad += errs
            self._forward(h, method, raw, data)
            return
        key = self._key(method, url.path, data)
        with self.lock:
            gate, once = self.held.get(key, (None, False))
            if once:
                del self.held[key]
        if gate is not None:
            if not gate.wait(30):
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
        if url.path == "/api/file" and status == 200:
            out, ctype = base64.b64decode(body["data_b64"]), body["content_type"]
            disposition = "inline" if data.get("inline") == "1" else f'attachment; filename="{body["filename"]}"'
        else:
            out, ctype, disposition = json.dumps(body, ensure_ascii=False).encode(), "application/json; charset=utf-8", None
        try:
            h.send_response(status)
            h.send_header("Content-Type", ctype)
            if disposition:
                h.send_header("Content-Disposition", disposition)
            h.send_header("Content-Length", str(len(out)))
            h.send_header("Cache-Control", "no-store")
            h.end_headers()
            h.wfile.write(out)
        except (BrokenPipeError, ConnectionResetError):
            return
        with self.lock:
            self.answers.append((method, url.path, data))

    def _forward(self, h: BaseHTTPRequestHandler, method: str, raw: bytes, data: Any = None) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.upstream.port, timeout=60)
        headers = {k: v for k, v in h.headers.items() if k.lower() in ("cookie", "content-type", "x-requested-with", "origin", "host")}
        conn.request(method, h.path, body=raw if method == "POST" else None, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        if data is not None:
            path = urllib.parse.urlsplit(h.path).path
            errs = [f"real answer {resp.status} to {method} {path} {data}: {e}"
                    for e in contract_errors(method, h.path, resp, body, data if method == "POST" else None)]
            with self.lock:
                self.bad += errs
                self.real.append((method, path, data, resp.status, body))
        conn.close()
        try:
            h.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() not in ("content-length", "connection", "transfer-encoding", "date", "server"):
                    h.send_header(k, v)
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            h.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


# ---------------------------------------------------------------------------
# 浏览器与 Ui 辅助
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def browser():
    sync_api = pytest.importorskip("playwright.sync_api")
    from test_snapshot_ui_e2e import launch_chromium

    SHOTS.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS")}
    with sync_api.sync_playwright() as p:
        b = launch_chromium(sync_api, p, args=["--lang=zh-CN"], env={**env, "LANG": "zh_CN.UTF-8"})
        yield b
        b.close()


class Ui:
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
        return norm_ws(self.pg.locator(sel).first.inner_text())

    def go_scope(self) -> None:
        self.pg.locator('[data-key="tab:scope"]').click()
        self.pg.wait_for_selector(".scope")

    def go_browse(self) -> None:
        self.pg.locator('[data-key="tab:browse"]').click()
        self.pg.wait_for_selector(".browse")

    def select_pc(self, name: str) -> None:
        self.pg.locator('[data-key="top:pc"]').click()
        self.pg.locator(f'[data-key="menu:pc:{name}"]').click()

    def browse_row(self, name: str) -> Any:
        return self.pg.locator(".ftab .frow", has=self.pg.locator(".fname .ell", has_text=re.compile(f"^{re.escape(name)}$")))

    def scope_row(self, name: str) -> Any:
        return self.pg.locator(".treebox .tree .tr", has=self.pg.locator(".nm .ell", has_text=re.compile(f"^{re.escape(name)}$")))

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
            if (r.width && getComputedStyle(el).display !== 'none' && r.right > W + 1) {
              const anc = el.closest('.dirs, .rlist, .ftab, .treebox, .rules, .dtree, pre.code')
              if (anc && anc.getBoundingClientRect().right <= W + 1) continue
              out.push((el.className.baseVal ?? el.className) + ' ' + Math.round(r.right))
            }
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
    (chain.projects / "src").mkdir()
    (chain.projects / "app.py").write_text("print('v0')\n")
    (chain.projects / "src" / "<img src=x onerror=alert(1)> & co.txt").write_text("odd name\n")
    (chain.projects / ("很长的文件名" * 12 + ".md")).write_text("long\n")
    (chain.projects / "logo.png").write_bytes(PNG)
    chain.round(0)
    (chain.projects / "app.py").write_text("print('v1')\nprint('second line')\n")
    return chain.round(1320)


def overview_with(changes: dict[str, dict[str, Any]]) -> dict[str, Any]:
    body = fixture("overview__mixed")["response"]["body"]
    for pc in body["computers"]:
        fields = dict(changes.get(pc["name"], {}))
        pc["selection"].update(fields.pop("selection", {}))
        pc.update(fields)
    return body


def no_root() -> dict[str, Any]:
    oldpc = fixture("overview__root_unknown")["response"]["body"]["computers"][1]
    return {"roots": [], "state": "failed", "reason": oldpc["reason"]}


def overview_says(api: FakeApi, body: dict[str, Any] | None) -> None:
    api.inject("GET", "/api/overview", {}, 200, body or fixture("overview__mixed")["response"]["body"])


def pending_save(request_id: str | None = None) -> tuple[int, dict[str, Any]]:
    from vault_web import contract

    return contract.error_body("accepted_pending", request_id=request_id or fixture("selection_result__pending")["request"]["query"]["id"])


def result_is(api: FakeApi, state: str, request_id: str | None = None, refused: dict[str, str] | None = None) -> None:
    fx = fixture(f"selection_result__{state}")
    if request_id is None and refused is None:
        api.use(*[n for n in api.scene if not n.startswith("selection_result__")], fx["name"])
        return
    body = fx["response"]["body"] if refused is None else {**fx["response"]["body"], "refused": refused}
    api.inject("GET", "/api/selection/result", {"id": request_id or fx["request"]["query"]["id"]}, 200, body)


def poll(t: Ui, api: FakeApi) -> None:
    n = len(api.asked("GET", "/api/overview"))
    t.pg.clock.fast_forward(31_000)
    until(lambda: len(api.asked("GET", "/api/overview")) > n, "the overview poll is asked for")


# ---------------------------------------------------------------------------
# 1. 静态规则、纯函数与安全扫描
# ---------------------------------------------------------------------------

@needs_node
def test_page_helpers() -> None:
    res = subprocess.run([NODE, str(PROJECT_ROOT / "tests" / "pve_page_logic.js"), str(PAGE / "logic.js"),
                          str(PROJECT_ROOT / "tests" / "fixtures" / "pve_api")], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stdout + res.stderr
    for name in JS_FILES:
        chk = subprocess.run([NODE, "--check", str(PAGE / name)], capture_output=True, text=True, check=False)
        assert chk.returncode == 0, f"{name}: {chk.stderr}"


def test_page_files_keep_to_the_rules(joiner: tuple[Any, Web]) -> None:
    from vault_web import contract

    js = "\n".join((PAGE / name).read_text() for name in JS_FILES)
    html, css = (PAGE / "index.html").read_text(), (PAGE / "app.css").read_text()
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function", "srcdoc", "javascript:"):
        assert banned not in js, banned
    assert not re.search(r"<script(?![^>]*\bsrc=)", html), "no inline script"
    assert not re.search(r"\son[a-z]+\s*=", html) and "http://" not in html.replace("http://www.w3.org/", "") and "https://" not in html
    assert "url(" not in css and "@import" not in css, "nothing external in CSS"
    called = set(re.findall(r"'(/api/[a-z/-]+)'", js))
    assert called and called <= {path for _m, path in contract.ENDPOINTS}, called - {path for _m, path in contract.ENDPOINTS}
    assert "/api/dirs" not in called
    assert not re.search(r"/api/[a-z/-]*(delete|destroy|release|rollback|prune|hold|retention)|keep_all_days\s*:|keep_daily_days\s*:", js, re.I)
    assert "method: 'DELETE'" not in js and "'PUT'" not in js
    assert not re.search(r"\d+\s*天|每\s*\d+\s*分钟", js)
    assert not re.search(r"\d+\s*(?:分钟|小时)内有效", js)
    icons = set(re.findall(r"'(i-[a-z0-9-]+)'", js))
    defined = set(re.findall(r'<symbol id="(i-[a-z0-9-]+)"', html))
    assert icons <= defined, icons - defined
    assert "LIVE_ERRORS" not in js

    _host, web = joiner
    b = web.browser()
    status, body, resp = b.call("GET", "/", raw=True)
    assert status == 200 and body == (PAGE / "index.html").read_bytes()
    csp = resp.getheader("Content-Security-Policy")
    assert "default-src 'none'" in csp and "script-src 'self'" in csp and "unsafe-eval" not in csp
    assert "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]
    for name in (*JS_FILES, "app.css", "favicon.svg"):
        status, body, resp = b.call("GET", f"/{name}", raw=True)
        assert status == 200 and body == (PAGE / name).read_bytes(), name


# ---------------------------------------------------------------------------
# 2. 模板 D 浏览、文件夹更改记录、2 次点击拿到恢复命令
# ---------------------------------------------------------------------------

def test_browse_folder_history_and_two_click_restore(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg

    # 默认打开 desktop 的「浏览」页第一层（备份项列表）
    t.browse_row("projects").wait_for()
    assert t.text(".pcbtn") == "desktop"
    bar = t.text(".statusbar")
    assert "正常" in bar and "上次备份 11:20" in bar and "频率 每 20 分钟一轮" in bar and "保险库已用 39 GB" in bar
    assert "docs、notes、projects" in bar
    assert pg.locator('[data-key="top:logout"]').count() == 1
    assert pg.locator('[aria-label="设置"]').count() == 0, "第一期没有设置页"
    t.no_overflow("desktop browse home")
    assert t.unnamed_buttons() == [] and t.duplicate_keys() == []

    # 进入 projects：左目录树、中文件表、右栏真实 GET /api/history 更改记录
    t.browse_row("projects").locator(".fname").click()
    t.browse_row("package.json").wait_for()
    pg.wait_for_selector(".recs .cfl")
    assert "电脑上的位置 /data/projects" in t.text(".mid .loc")
    recs = t.text(".recs")
    assert "projects 的更改记录" in recs
    assert "package.json" in recs and ".env" in recs and "app/main.py" in recs and "app/new_name.py" in recs
    assert "原 app/old_name.py" in recs
    assert pg.locator('.recs [data-key="hist:older"]').count() == 1
    assert "已停止同步" in t.browse_row("a[1].log").inner_text()
    t.no_overflow("desktop browse projects")
    assert t.unnamed_buttons() == [] and t.duplicate_keys() == []
    t.shot("v2-desktop-browse-folder")

    # 展开第二轮（含删除项 legacy.txt）：点恢复应传该轮的 prev_snap（删除前版本）
    pg.locator(f'.recs [data-key="round:{PREV_SNAP}"]').click()
    pg.wait_for_selector(".recs >> text=legacy.txt")
    older_snap = "code-20261212T230000Z-w5t2mx7e"
    prev_cmd_req = {"source": "desktop", "snap": older_snap, "path": "/data/projects/legacy.txt"}
    api.inject("POST", "/api/restore-command", prev_cmd_req, 200, fixture("restore_command__file")["response"]["body"])
    pg.locator(f'[data-key="rfile:{PREV_SNAP}:del:legacy.txt"]').click()
    pg.wait_for_selector(".dlg .cmd code")
    assert prev_cmd_req in api.asked("POST", "/api/restore-command")
    pg.keyboard.press("Escape")

    # 从看到文件到拿到恢复命令：不超过 2 次点击（1 点文件 → 2 点「恢复这一版」）
    t.browse_row("package.json").locator(".fname").click()  # 点击 1
    pg.wait_for_selector(".recs pre.code")
    assert '"name": "app"' in t.text(".recs pre.code")
    pg.wait_for_selector(".recs .vers li")
    t.shot("v2-desktop-file-versions")
    pg.locator('[data-key="file:restore"]').click()  # 点击 2
    pg.wait_for_selector(".dlg .cmd code")
    dlg_text = t.text(".dlg")
    assert "/data/projects/package.json" in dlg_text
    assert "/data/restore/2026-12-13_1120/data/projects/package.json" in dlg_text
    assert "15 分钟内有效（今天 12:00 失效），只能用一次" in dlg_text
    assert "code-vault-restore" in dlg_text
    t.no_overflow("desktop restore dialog")
    t.shot("v2-desktop-restore-dialog")
    pg.keyboard.press("Escape")
    assert t.focused()["key"] == "file:restore"

    # 未知轮次（/data/docs）、截断轮次（/data/notes）、空记录（laptop /home/alice/code）
    api.inject("GET", "/api/ls", {"source": "desktop", "snap": LATEST, "path": "/data/docs"}, 200,
               {"path": "/data/docs", "entries": [], "truncated": False})
    api.inject("GET", "/api/ls", {"source": "desktop", "snap": LATEST, "path": "/data/notes"}, 200,
               {"path": "/data/notes", "entries": [], "truncated": False})
    pg.locator('[data-key="dtree:/data/docs"]').click()
    pg.wait_for_selector(".recs >> text=明细未知")
    assert "无法列出明细" in t.text(".recs")
    pg.locator('[data-key="dtree:/data/notes"]').click()
    pg.wait_for_selector(".recs >> text=本轮共改动 83 项，仅列出前 50 项")

    api.inject("GET", "/api/ls", {"source": "laptop", "snap": LAPTOP_LATEST, "path": "/home/alice/code"}, 200,
               {"path": "/home/alice/code", "entries": [], "truncated": False})
    t.select_pc("laptop")
    t.browse_row("code").wait_for()
    t.browse_row("code").locator(".fname").click()
    pg.wait_for_selector(".recs >> text=这段时间没有改动记录")


def test_browse_at_time_and_sensitive_isolation(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg

    t.browse_row("projects").wait_for()
    t.browse_row("projects").locator(".fname").click()
    t.browse_row(".env").wait_for()

    # 敏感文件：点击不发 /api/preview 和 /api/versions，不提供下载按钮，仍可恢复
    t.browse_row(".env").locator(".fname").click()
    pg.wait_for_selector(".recs >> text=敏感文件，不显示内容")
    assert pg.locator('[data-key="file:dl"]').count() == 0
    assert pg.locator(".recs pre.code").count() == 0
    assert not any(q["path"].endswith("/.env") for q in api.asked("GET", "/api/preview"))
    assert not any(q["path"].endswith("/.env") for q in api.asked("GET", "/api/versions"))
    assert pg.locator('[data-key="file:restore"]').is_enabled()

    # 返回更改记录并切「看这时的样子」→ 回到现在
    pg.locator('[data-key="file:back"]').click()
    pg.wait_for_selector(".recs .cfl")
    api.inject("GET", "/api/ls", {"source": "desktop", "snap": PREV_SNAP, "path": "/data/projects"}, 200,
               fixture("ls__desktop_projects")["response"]["body"])
    pg.locator(f'.recs [data-key="round:{PREV_SNAP}"]').click()
    pg.locator(f'[data-key="round-view:{PREV_SNAP}"]').click()
    pg.wait_for_selector(".atbar >> text=正在看 11:00 的样子")
    pg.locator('[data-key="browse:backnow"]').click()
    assert pg.locator(".atbar").count() == 0


# ---------------------------------------------------------------------------
# 3. 真实登录/退出 + 真实历史链路（含真 GET /api/history、XSS 转义、长路径）
# ---------------------------------------------------------------------------

def test_real_login_logout_and_real_history_chain(chain: Chain, fake: Any, ui: Any) -> None:
    _history(chain)
    api = fake(forward=FORWARD_LOGIN | FORWARD_HISTORY)
    t = ui(api.base)
    t.login()
    pg = t.pg

    t.browse_row("projects").wait_for()
    t.browse_row("projects").locator(".fname").click()
    t.browse_row("app.py").wait_for()
    t.no_overflow("real history long filename")
    assert t.browse_row("很长的文件名" * 12 + ".md").count() == 1

    # XSS 文件名只作纯文本显示
    t.browse_row("src").locator(".fname").click()
    t.browse_row("<img src=x onerror=alert(1)> & co.txt").wait_for()
    assert pg.locator("img[src=x]").count() == 0 and pg.locator(".ftab img").count() == 0

    # 返回 projects 看 app.py 的预览、版本切换、下载与恢复
    pg.locator('[data-key="bcrumb:/data/projects"]').click()
    t.browse_row("app.py").locator(".fname").click()
    pg.wait_for_selector(".recs pre.code >> text=second line")
    pg.wait_for_selector(".recs >> text=2 个时间点里有，2 个不同版本")
    assert pg.locator('[data-key="file:dl"]').count() == 1
    pg.locator(".recs .vers li:not(.on) .vb").click()
    pg.wait_for_selector(".recs pre.code >> text=v0")

    # 图片预览
    t.browse_row("logo.png").locator(".fname").click()
    pg.wait_for_selector(".recs .pv-img img")

    # 恢复命令
    pg.locator('[data-key="file:restore"]').click()
    pg.wait_for_selector(".dlg .cmd code >> text=code-vault-restore")
    assert "/data/projects/logo.png" in t.text(".dlg")
    pg.keyboard.press("Escape")

    # 退出登录回到登录页
    pg.locator('[data-key="top:logout"]').click()
    pg.wait_for_selector("#login-password")
    assert {"GET /api/session", "POST /api/login", "POST /api/logout",
            "GET /api/snapshots", "GET /api/ls", "GET /api/preview", "GET /api/versions", "GET /api/history"} <= set(api.forwarded)
    assert {f"{m} {p}" for m, p, *_ in api.real} == set(api.forwarded)


# ---------------------------------------------------------------------------
# 4. 手机端（390×844）浏览、更改记录、文件详情、备份范围无溢出
# ---------------------------------------------------------------------------

def test_phone_browse_history_file_and_scope(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base, PHONE)
    pg = t.pg

    t.browse_row("projects").wait_for()
    t.no_overflow("phone browse home")
    t.browse_row("projects").locator(".fname").click()
    t.browse_row("package.json").wait_for()
    t.no_overflow("phone browse projects")
    t.shot("v2-phone-browse")

    # 手机点「更改记录」切到右栏
    pg.locator('[data-key="browse:mhist"]').click()
    pg.wait_for_selector(".recs .cfl")
    t.no_overflow("phone history")
    t.shot("v2-phone-history")
    pg.locator('[data-key="hist:back"]').click()
    t.browse_row("package.json").wait_for()

    # 手机点文件看预览+版本+恢复
    t.browse_row("package.json").locator(".fname").click()
    pg.wait_for_selector(".recs pre.code")
    t.no_overflow("phone file preview")
    t.shot("v2-phone-file")

    # 切到「备份范围」
    t.go_scope()
    t.scope_row("docs").wait_for()
    t.no_overflow("phone scope")
    t.shot("v2-phone-scope")
    assert t.unnamed_buttons() == [] and t.duplicate_keys() == []


# ---------------------------------------------------------------------------
# 5. 状态行各场景、键盘焦点圈定与立即备份
# ---------------------------------------------------------------------------

def test_status_states_quota_stopped_and_unknown_root(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()

    # 离线电脑 laptop
    t.select_pc("laptop")
    pg.wait_for_selector(".statusbar.off")
    bar = t.text(".statusbar")
    assert "离线" in bar and "保险库空间已用 88%，接近上限" in bar
    assert pg.locator('[data-key="top:backup"]').is_disabled()

    # 失败电脑 studio
    t.select_pc("studio")
    pg.wait_for_selector(".statusbar.bad")
    assert "立即重试" in t.text(".statusbar")

    # 未勾选 spare
    t.select_pc("spare")
    pg.wait_for_selector(".browse >> text=还没有时间点")
    assert pg.locator('[data-key="top:backup"]').is_disabled()

    # 配额达到停止阈值：不能立即重试
    api.use("overview__quota_stopped")
    pg.reload()
    pg.wait_for_selector(".statusbar .why-bad")
    assert "保险库空间达到停止阈值，已停止备份；已有的时间点不会被删除" in t.text(".statusbar")
    assert "立即重试" not in t.text(".statusbar")
    assert pg.locator('[data-key="top:backup"]').is_disabled()

    # 根目录未知
    api.use("overview__root_unknown")
    pg.reload()
    t.select_pc("oldpc")
    pg.wait_for_selector(".empty-shell >> text=没有可浏览的目录")

    # 还没有电脑
    api.use("overview__no_computers")
    pg.reload()
    pg.wait_for_selector(".empty-shell >> text=还没有电脑")


def test_keyboard_dialog_focus_and_backup_now(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()

    # 电脑菜单键盘方向键与 Esc
    pg.locator('[data-key="top:pc"]').click()
    pg.wait_for_selector(".menu")
    pg.locator('[data-key="menu:pc:desktop"]').focus()
    pg.keyboard.press("ArrowDown")
    assert t.focused()["key"] == "menu:pc:laptop"
    pg.keyboard.press("Escape")
    assert pg.locator(".menu").count() == 0 and t.focused()["key"] == "top:pc"

    # 立即备份提示带电脑名
    pg.locator('[data-key="top:backup"]').click()
    pg.wait_for_selector("#toast >> text=desktop：")

    # 弹窗焦点圈定（Tab 留在弹窗内）+ Esc 关闭回焦
    pg.locator('[data-key="top:pc"]').click()
    pg.locator('[data-key="menu:addpc"]').click()
    pg.wait_for_selector(".dlg")
    for _ in range(10):
        pg.keyboard.press("Tab")
        assert t.focused()["inDialog"], "focus must stay inside the dialog"
    pg.keyboard.press("Escape")
    assert pg.locator(".dlg").count() == 0 and t.focused()["key"] == "top:pc"


# ---------------------------------------------------------------------------
# 6. 添加电脑向导（真 joiner 端到端）+ 重复接入 + 真 live 链路烟测
# ---------------------------------------------------------------------------

def test_add_computer_wizard_end_to_end(joiner: tuple[Any, Web], ui: Any, tmp_path: Path) -> None:
    _host, web = joiner
    api = FakeApi(web, forward=FORWARD_LOGIN | FORWARD_JOIN)
    try:
        t = ui(api.base)
        t.login()
        pg = t.pg
        t.browse_row("projects").wait_for()

        pg.locator('[data-key="top:pc"]').click()
        pg.locator('[data-key="menu:addpc"]').click()
        pg.wait_for_selector(".dlg >> text=填写电脑信息")
        pg.fill("#j-name", "Lap Top")
        pg.fill("#j-root", "/data/")
        pg.press("#j-root", "Enter")
        pg.wait_for_selector(".dlg .err:not(:empty)")
        assert pg.locator(".dlg .cmd").count() == 0

        pg.fill("#j-name", "spare")
        pg.press("#j-name", "Enter")
        pg.wait_for_selector(".dlg .cmd >> text=sudo python3 /tmp/vault-join.py")
        command = pg.locator(".dlg .cmd code").first.inner_text()
        code = re.search(r"/j/([A-Za-z0-9_-]+)/install\.py", command).group(1)

        pc_dir = tmp_path / "pc"
        (pc_dir / "etc" / "ssh").mkdir(parents=True)
        (pc_dir / "etc" / "ssh" / "ssh_host_ed25519_key.pub").write_text(HOST_KEY + " root@spare\n")
        (pc_dir / "data").mkdir(parents=True)
        script = tmp_path / "vault-join.py"
        script.write_bytes(_pc(web, code, "install.py", raw=True)[1])
        result: dict[str, Any] = {}
        runner = threading.Thread(target=lambda: result.update(run=_run_script(script, pc_dir, False)), daemon=True)
        runner.start()
        pg.wait_for_selector(".dlg >> text=和终端里显示的指纹一样，再点确认", timeout=30000)
        pg.locator(".dlg .btn", has_text="一致，继续").click()
        pg.wait_for_selector(".dlg >> text=已写入只读拉取授权", timeout=30000)
        runner.join(timeout=60)
        assert result["run"].returncode == 0, result["run"].stdout + result["run"].stderr
        pg.wait_for_selector(".dlg .joined >> text=还没有勾选任何内容，什么都不会备份")
        pg.locator(".dlg .btn", has_text="选择要备份的内容").click()

        # 自动切到 spare 的「备份范围」页并保存首次勾选
        t.scope_row("code").wait_for()
        assert t.text(".pcbtn") == "spare"
        t.scope_row("code").locator("input").check()
        pg.locator('[data-key="foot:save"]').click()
        dlg = pg.locator(".dlg", has_text="保存 1 处改动")
        dlg.wait_for()
        dlg.locator('[data-key="dlg:save"]').click()
        pg.wait_for_selector("#toast >> text=已保存")
        assert api.selection_posts() == [fixture("selection_post__dry_run_first")["request"]["body"],
                                         fixture("selection_post__saved_first")["request"]["body"]]
    finally:
        api.close()
    api.check()


def test_rejoin_same_computer(fake: Any, ui: Any) -> None:
    api = fake("join_start__rejoin", "join_status__rejoin_done")
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()
    pg.locator('[data-key="top:pc"]').click()
    pg.locator('[data-key="menu:addpc"]').click()
    pg.fill("#j-name", "desktop")
    pg.fill("#j-root", "/data")
    pg.press("#j-root", "Enter")
    pg.wait_for_selector(".dlg >> text=这个名字已经登记过")
    pg.clock.fast_forward(2500)
    pg.wait_for_selector(".dlg .joined >> text=PVE 上已经保存了这台电脑的勾选：3 项")


@pytest.fixture
def live_web(host: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    from test_vault_known_issues import T0
    from test_vault_web import INTAKE_PATH

    monkeypatch.setenv("CODE_VAULT_LIVE_SOCKET", host.sock)
    web = Web(host.root, monkeypatch, host.web, load_script_module(INTAKE_PATH, "code_vault_intake_pve_page"), T0)
    yield web
    web.close()


def test_the_page_on_the_real_live_chain(host: Any, live_web: Any, ui: Any) -> None:
    from vault_web import contract

    applied = cvc.canonical_selection(LIVE_SELECTION, root="/data")[0]
    status = {"source": "desktop", "applied_revision": 3, "applied_selection": applied, "effective_config": {"root": "/data"},
              "last_seen": "2026-12-13T09:58:00Z",
              "selected_sizes": {"/data/projects": {"bytes": 4096, "files": 9, "at": "2026-12-13T09:58:00Z"}}}
    host.write("status", status)
    snap_dir = host.root / "mirror" / ".zfs" / "snapshot" / "code-20261213-095800" / "data" / "projects" / "app"
    snap_dir.mkdir(parents=True)
    (snap_dir / "main.py").write_text("print('hello')\n")

    api = FakeApi(live_web, forward=frozenset(contract.ENDPOINTS))
    try:
        t = ui(api.base)
        t.login()
        pg = t.pg
        pg.wait_for_selector(".statusbar")
        t.go_scope()
        t.scope_row("projects").wait_for()
        assert t.scope_row("projects").locator("input").is_checked() or pg.evaluate(
            "() => !!document.querySelector('.treebox input[data-part=\"1\"]')")
        t.no_overflow("real live chain scope")
    finally:
        api.close()
    api.check()
