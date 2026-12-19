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
OLDER_SNAP = "code-20261212T230000Z-w5t2mx7e"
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
    from vault_web.common import cvc

    return cvc.selection_widened(fixture(saved)["response"]["body"]["selection"], selection)


def narrowed_over(saved: str, selection: dict[str, Any]) -> list[str]:
    from vault_web.common import cvc

    return cvc.selection_narrowed(fixture(saved)["response"]["body"]["selection"], selection)


def until(cond: Any, what: str, timeout: float = 8.0) -> None:
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, what
        time.sleep(0.02)


def norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


# ---------------------------------------------------------------------------
# FakeApi（真实 vault_web 静态文件 + 权威夹具双向契约校验）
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

    def uninject(self, method: str, path: str, data: Any) -> None:
        self.injected.pop(self._key(method, path, data), None)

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

def find_chrome() -> str | None:
    """测试用的 Chromium：先看 SNAPSHOT_UI_CHROME；否则在 Playwright 的浏览器缓存（PLAYWRIGHT_BROWSERS_PATH，
    默认 ~/.cache/ms-playwright）里取版本号最大的 chromium-*；都没有时返回 None，由 Playwright 用它自带的默认浏览器。"""
    if os.environ.get("SNAPSHOT_UI_CHROME"):
        return os.environ["SNAPSHOT_UI_CHROME"]
    cache = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or str(Path.home() / ".cache" / "ms-playwright")
    if cache == "0":  # 浏览器装在 playwright 包里面，交给 Playwright 自己找
        return None
    found = [(int(rev), exe) for exe in Path(cache).glob("chromium-*/chrome-linux*/chrome")
             if exe.is_file() and (rev := exe.parent.parent.name.removeprefix("chromium-")).isdigit()]
    return str(max(found)[1]) if found else None


def launch_chromium(sync_api, p, **kw):
    """按 find_chrome() 启动无头 Chromium；一个可用的浏览器都没有时跳过。"""
    chrome = find_chrome()
    if chrome and not os.path.isfile(chrome):
        pytest.skip(f"没有找到浏览器 {chrome}")
    try:
        return p.chromium.launch(executable_path=chrome, headless=True, **kw)
    except sync_api.Error as e:
        if chrome is None and "Executable doesn't exist" in str(e):
            pytest.skip("没有找到 Playwright 的 Chromium（可以运行 playwright install chromium）")
        raise


@pytest.fixture(scope="module")
def browser():
    sync_api = pytest.importorskip("playwright.sync_api")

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

    def login(self, password: str = PASSWORD) -> None:
        self.pg.fill("#login-password", password)
        self.pg.press("#login-password", "Enter")
        if password == PASSWORD:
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


def _handled(t: Ui, api: FakeApi, extra: dict[str, dict[str, Any]] | None = None) -> None:
    """发一次可观察的总览轮询，确认之前所有异步回答与微任务都已处理完毕。"""
    n = len(api.answered("GET", "/api/overview"))
    overview_says(api, overview_with({**(extra or {}), "studio": {"state": "ok", "reason": None, "error_code": None}}))
    with t.pg.expect_response(lambda r: "/api/overview" in r.url):
        poll(t, api)
    until(lambda: len(api.answered("GET", "/api/overview")) > n, "overview handled")
    t.pg.wait_for_timeout(40)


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
    assert not re.search(r"/api/[a-z/-]*(delete|destroy|release|rollback|prune|hold|retention)|keep_all_days|keep_daily_days|keepText", js, re.I)
    assert "method: 'DELETE'" not in js and "'PUT'" not in js
    assert not re.search(r"\d+\s*天|每\s*\d+\s*分钟", js)
    assert not re.search(r"\d+\s*(?:分钟|小时)内有效", js)
    # 界面文案中不得出现「第一期」等内部阶段用词
    user_strings = re.findall(r"'[^'\n]*第一期[^'\n]*'", js)
    assert not user_strings, user_strings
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
# 2. 模板 D 浏览、文件夹更改记录、2 次点击恢复与 B1 真实落盘路径
# ---------------------------------------------------------------------------

def test_browse_folder_history_and_two_click_restore(fake: Any, ui: Any) -> None:
    from vault_web import contract

    api = fake()
    t = ui(api.base)
    pg = t.pg

    t.browse_row("projects").wait_for()
    assert t.text(".pcbtn") == "desktop"
    bar = t.text(".statusbar")
    assert "正常" in bar and "上次备份 11:20" in bar and "频率 每 20 分钟一轮" in bar and "保险库已用 39 GB" in bar
    assert "docs、notes、projects" in bar
    assert pg.locator('[data-key="top:logout"]').count() == 1
    assert pg.locator('[aria-label="设置"]').count() == 1 and pg.locator('[data-key="top:more"]').count() == 1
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

    # 目录级恢复弹窗（「恢复这个文件夹…」）+ 生成命令失败重试
    dir_cmd_req = {"source": "desktop", "snap": LATEST, "path": "/data/projects"}
    api.inject("POST", "/api/restore-command", dir_cmd_req, *contract.error_body("host_unavailable"))
    pg.locator('[data-key="hist:restore-dir"]').click()
    pg.wait_for_selector(".dlg >> text=生成命令失败：宿主机暂时没有响应")
    api.inject("POST", "/api/restore-command", dir_cmd_req, 200, fixture("restore_command__file")["response"]["body"])
    pg.locator(".dlg footer .btn.pri", has_text="重试").click()
    pg.wait_for_selector(".dlg .cmd code")
    assert f"/data/restore/{LATEST}/data/projects/" in t.text(".dlg")
    pg.keyboard.press("Escape")

    # 展开第二轮（含删除项 legacy.txt）：点恢复传该轮的 prev_snap（删除前版本）
    pg.locator(f'.recs [data-key="round:{PREV_SNAP}"]').click()
    pg.wait_for_selector(".recs >> text=legacy.txt")
    prev_cmd_req = {"source": "desktop", "snap": OLDER_SNAP, "path": "/data/projects/legacy.txt"}
    api.inject("POST", "/api/restore-command", prev_cmd_req, 200, fixture("restore_command__file")["response"]["body"])
    pg.locator(f'[data-key="rfile:{PREV_SNAP}:del:legacy.txt"]').click()
    pg.wait_for_selector(".dlg .cmd code")
    assert prev_cmd_req in api.asked("POST", "/api/restore-command")
    assert f"/data/restore/{OLDER_SNAP}/data/projects/legacy.txt" in t.text(".dlg")
    pg.keyboard.press("Escape")

    # 2 次点击拿到恢复命令，且 B1 落盘路径与 code-vault-restore 一致（/data/restore/<snap>/<path>）
    t.browse_row("package.json").locator(".fname").click()  # 点击 1
    pg.wait_for_selector(".recs pre.code")
    assert '"name": "app"' in t.text(".recs pre.code")
    pg.wait_for_selector(".recs .vers li")
    t.shot("v2-desktop-file-versions")
    pg.locator('[data-key="file:restore"]').click()  # 点击 2
    pg.wait_for_selector(".dlg .cmd code")
    dlg_text = t.text(".dlg")
    assert "/data/projects/package.json" in dlg_text
    assert f"/data/restore/{LATEST}/data/projects/package.json" in dlg_text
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


# ---------------------------------------------------------------------------
# 3. B2 回归（看时间点切轮次/收起/加载失败重试）、更改记录翻页/错误/迟到丢弃、敏感隔离
# ---------------------------------------------------------------------------

def test_browse_at_time_toggle_rounds_and_history_paging_errors(fake: Any, ui: Any) -> None:
    from vault_web import contract

    api = fake()
    t = ui(api.base)
    pg = t.pg

    t.browse_row("projects").wait_for()
    t.browse_row("projects").locator(".fname").click()
    t.browse_row(".env").wait_for()
    pg.wait_for_selector(".recs .cfl")

    # 更改记录翻页「更早的记录」：先失败保原记录 → 重试翻页成功追加新轮次
    page2_q = {"source": "desktop", "path": "/data/projects", "before": PREV_SNAP}
    api.inject("GET", "/api/history", page2_q, *contract.error_body("host_unavailable"))
    pg.locator('[data-key="hist:older"]').click()
    pg.wait_for_selector("#toast .bad >> text=加载更早记录失败：宿主机暂时没有响应")
    assert "package.json" in t.text(".recs") and pg.locator('[data-key="hist:older"]').is_enabled()

    page2_body = {
        "path": "/data/projects",
        "rounds": [{
            "snap": OLDER_SNAP, "prev_snap": "code-20261212T220000Z-a1b2c3d4",
            "time": 1797116400, "at": "2026-12-12T23:00:00Z", "status": "ok",
            "total": 1, "truncated": False,
            "changes": [{"path": "older_note.md", "op": "add", "sensitive": False}],
        }],
        "scanned": 1, "has_more": False, "next_before": None,
    }
    api.inject("GET", "/api/history", page2_q, 200, page2_body)
    # B5 回归：翻页还没回来就切到 notes，再切回 projects，那一页照样接上，不会一直停在加载
    api.inject("GET", "/api/ls", {"source": "desktop", "snap": LATEST, "path": "/data/notes"}, 200,
               {"path": "/data/notes", "entries": [], "truncated": False})
    page2_gate = api.hold("GET", "/api/history", page2_q, once=True)
    pg.locator('[data-key="hist:older"]').click()
    until(lambda: api.asked("GET", "/api/history").count(page2_q) == 2, "projects older page held")
    pg.locator('[data-key="dtree:/data/notes"]').click()
    pg.wait_for_selector(".recs >> text=本轮共改动 83 项，仅列出前 50 项")
    page2_gate.set()
    until(lambda: api.answered("GET", "/api/history").count(page2_q) == 2, "projects older page answered")
    pg.locator('[data-key="dtree:/data/projects"]').click()
    pg.wait_for_selector(".recs >> text=older_note.md")
    assert pg.locator('[data-key="hist:older"]').count() == 0

    # B2 回归：在「看这时的样子」下切到另一轮重载目录（不卡骨架屏），加载失败可重试，再点当前轮收起回「现在」
    prev_ls_body = {
        "path": "/data/projects",
        "entries": [{"name": "prev_only.txt", "type": "file", "size": 42, "mtime": 1797159600, "sync_state": "active", "sensitive": False}],
        "truncated": False,
    }
    older_ls_body = {
        "path": "/data/projects",
        "entries": [{"name": "older_only.txt", "type": "file", "size": 99, "mtime": 1797116400, "sync_state": "active", "sensitive": False}],
        "truncated": False,
    }
    api.inject("GET", "/api/ls", {"source": "desktop", "snap": PREV_SNAP, "path": "/data/projects"}, 200, prev_ls_body)
    api.inject("GET", "/api/ls", {"source": "desktop", "snap": OLDER_SNAP, "path": "/data/projects"}, *contract.error_body("host_unavailable"))

    pg.locator(f'.recs [data-key="round:{PREV_SNAP}"]').click()
    pg.locator(f'[data-key="round-view:{PREV_SNAP}"]').click()
    pg.wait_for_selector(".atbar >> text=正在看 11:00 的样子")
    t.browse_row("prev_only.txt").wait_for()

    # 在 atTime=true 下点另一轮 OLDER_SNAP：不卡骨架屏，先遇错展示重试按钮，重试成功加载该轮目录
    pg.locator(f'.recs [data-key="round:{OLDER_SNAP}"]').click()
    pg.wait_for_selector(".atbar >> text=正在看 昨天 23:00 的样子")
    pg.wait_for_selector('.mid [data-key="browse:retry-list"]')
    api.inject("GET", "/api/ls", {"source": "desktop", "snap": OLDER_SNAP, "path": "/data/projects"}, 200, older_ls_body)
    pg.locator('.mid [data-key="browse:retry-list"]').click()
    t.browse_row("older_only.txt").wait_for()

    # 再点当前展开轮 OLDER_SNAP：收起并自动回到「现在」
    pg.locator(f'.recs [data-key="round:{OLDER_SNAP}"]').click()
    assert pg.locator(".atbar").count() == 0
    t.browse_row("package.json").wait_for()

    # 敏感文件：不请求 /api/preview 和 /api/versions，无下载按钮，仍可恢复
    t.browse_row(".env").locator(".fname").click()
    pg.wait_for_selector(".recs >> text=敏感文件，不显示内容")
    assert pg.locator('[data-key="file:dl"]').count() == 0 and pg.locator(".recs pre.code").count() == 0
    assert not any(q["path"].endswith("/.env") for q in api.asked("GET", "/api/preview"))
    assert not any(q["path"].endswith("/.env") for q in api.asked("GET", "/api/versions"))
    assert pg.locator('[data-key="file:restore"]').is_enabled()

    # 更改记录初次加载失败重试 + 切文件夹丢弃迟到的 /api/history
    api.inject("GET", "/api/ls", {"source": "desktop", "snap": LATEST, "path": "/data/docs"}, 200,
               {"path": "/data/docs", "entries": [], "truncated": False})
    api.inject("GET", "/api/ls", {"source": "desktop", "snap": LATEST, "path": "/data/notes"}, 200,
               {"path": "/data/notes", "entries": [], "truncated": False})
    docs_hist_q = {"source": "desktop", "path": "/data/docs"}
    api.inject("GET", "/api/history", docs_hist_q, *contract.error_body("host_unavailable"))
    pg.locator('[data-key="dtree:/data/docs"]').click()
    pg.wait_for_selector('.recs [data-key="hist:retry"]')
    api.uninject("GET", "/api/history", docs_hist_q)
    # 挂起 docs 的重试请求，期间切到 notes；docs 迟到返回不应覆盖 notes 的截断记录
    gate = api.hold("GET", "/api/history", docs_hist_q, once=True)
    pg.locator('.recs [data-key="hist:retry"]').click()
    until(lambda: api.asked("GET", "/api/history").count(docs_hist_q) == 2, "docs history retry held")
    pg.locator('[data-key="dtree:/data/notes"]').click()
    pg.wait_for_selector(".recs >> text=本轮共改动 83 项，仅列出前 50 项")
    gate.set()
    until(lambda: api.answered("GET", "/api/history").count(docs_hist_q) == 2, "docs history retry answered")
    assert "notes 的更改记录" in t.text(".recs") and "明细未知" not in t.text(".recs")
    # B5 回归：回到 docs，迟到的那次回答存在 docs 自己名下，不再停在「正在读取更改记录」，也不重发
    pg.locator('[data-key="dtree:/data/docs"]').click()
    pg.wait_for_selector(".recs >> text=明细未知")
    assert "正在读取更改记录" not in t.text(".recs")
    assert api.asked("GET", "/api/history").count(docs_hist_q) == 2


# ---------------------------------------------------------------------------
# 4. 登录（错误密码、真登录/退出、会话中途 401 踢回关弹窗清状态）+ 真实历史链路
# ---------------------------------------------------------------------------

def test_real_login_logout_wrong_password_and_401_kickout(chain: Chain, fake: Any, ui: Any) -> None:
    _history(chain)
    api = fake(forward=FORWARD_LOGIN | FORWARD_HISTORY)
    t = ui(api.base)
    pg = t.pg

    # 错误密码提示
    t.login("wrong-pass-000")
    pg.wait_for_selector(".login .err >> text=密码不对")
    assert pg.locator(".shell").count() == 0

    # 正确密码登录 + 真实历史链路（含真 GET /api/history、XSS 转义、长路径、图片预览）
    t.login()
    t.browse_row("projects").wait_for()
    t.browse_row("projects").locator(".fname").click()
    t.browse_row("app.py").wait_for()
    t.no_overflow("real history long filename")
    assert t.browse_row("很长的文件名" * 12 + ".md").count() == 1

    t.browse_row("src").locator(".fname").click()
    t.browse_row("<img src=x onerror=alert(1)> & co.txt").wait_for()
    assert pg.locator("img[src=x]").count() == 0 and pg.locator(".ftab img").count() == 0

    pg.locator('[data-key="bcrumb:/data/projects"]').click()
    t.browse_row("app.py").locator(".fname").click()
    pg.wait_for_selector(".recs pre.code >> text=second line")
    pg.wait_for_selector(".recs >> text=2 个时间点里有，2 个不同版本")
    assert pg.locator('[data-key="file:dl"]').count() == 1
    pg.locator(".recs .vers li:not(.on) .vb").click()
    pg.wait_for_selector(".recs pre.code >> text=v0")

    t.browse_row("logo.png").locator(".fname").click()
    pg.wait_for_selector(".recs .pv-img img")
    pg.locator('[data-key="file:restore"]').click()
    pg.wait_for_selector(".dlg .cmd code >> text=code-vault-restore")
    pg.keyboard.press("Escape")

    # 退出登录回到登录页
    pg.locator('[data-key="top:logout"]').click()
    pg.wait_for_selector("#login-password")
    assert {"GET /api/session", "POST /api/login", "POST /api/logout",
            "GET /api/snapshots", "GET /api/ls", "GET /api/preview", "GET /api/versions", "GET /api/history"} <= set(api.forwarded)
    assert {f"{m} {p}" for m, p, *_ in api.real} == set(api.forwarded)

    # 会话中途 401：打开着弹窗时收到 401，强制踢回登录页、关闭弹窗、清空页面状态
    t.login()
    t.browse_row("projects").wait_for()
    pg.locator('[data-key="top:pc"]').click()
    pg.locator('[data-key="menu:addpc"]').click()
    pg.wait_for_selector(".dlg")
    api.inject("GET", "/api/overview", {}, *api.contract.error_body("unauthorized"))
    poll(t, api)
    pg.wait_for_selector("#login-password")
    assert pg.locator(".dlg").count() == 0 and pg.locator(".shell").count() == 0


# ---------------------------------------------------------------------------
# 5. 手机端（390×844）浏览、更改记录、文件详情、备份范围无溢出（含保存条排版）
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

    pg.locator('[data-key="browse:mhist"]').click()
    pg.wait_for_selector(".recs .cfl")
    t.no_overflow("phone history")
    t.shot("v2-phone-history")
    pg.locator('[data-key="hist:back"]').click()
    t.browse_row("package.json").wait_for()

    t.browse_row("package.json").locator(".fname").click()
    pg.wait_for_selector(".recs pre.code")
    t.no_overflow("phone file preview")
    t.shot("v2-phone-file")

    t.go_scope()
    t.scope_row("docs").wait_for()
    # 验证手机端保存条摘要占满上方整行、不再被按钮挤窄
    dt_w = pg.evaluate("() => document.querySelector('.savebar .dt').getBoundingClientRect().width")
    assert dt_w >= 330, f"phone savebar summary too narrow: {dt_w}"
    t.no_overflow("phone scope")
    t.shot("v2-phone-scope")
    assert t.unnamed_buttons() == [] and t.duplicate_keys() == []


# ---------------------------------------------------------------------------
# 6. 状态行、snapshots/versions 错误重试、未知 root 不多发请求
# ---------------------------------------------------------------------------

def test_status_states_errors_and_unknown_root(fake: Any, ui: Any) -> None:
    api = fake("snapshots__error_host_unavailable", "versions__error_host_unavailable")
    t = ui(api.base)
    pg = t.pg

    # versions 报错显示错误与「重试」，恢复后正常展示（desktop）
    t.browse_row("projects").wait_for()
    t.browse_row("projects").locator(".fname").click()
    t.browse_row("package.json").locator(".fname").click()
    pg.wait_for_selector('.recs [data-key="file:retry-ver"]')
    api.use("snapshots__error_host_unavailable")
    pg.locator('.recs [data-key="file:retry-ver"]').click()
    pg.wait_for_selector(".recs .vers li")

    # snapshots 报错显示错误与「重试」（laptop），恢复后正常展示
    t.select_pc("laptop")
    pg.wait_for_selector(".statusbar.off")
    pg.wait_for_selector(".mid >> text=读不到时间点")
    assert "保险库空间已用 88%，接近上限" in t.text(".statusbar") and pg.locator('[data-key="top:backup"]').is_disabled()
    api.use()
    pg.locator('[data-key="browse:retry-snaps"]').click()
    t.browse_row("code").wait_for()

    # 失败 / 未勾选 / 配额停备
    t.select_pc("studio")
    pg.wait_for_selector(".statusbar.bad")
    assert "立即重试" in t.text(".statusbar")
    t.select_pc("spare")
    pg.wait_for_selector(".browse >> text=还没有时间点")
    assert pg.locator('[data-key="top:backup"]').is_disabled()

    api.use("overview__quota_stopped")
    pg.reload()
    pg.wait_for_selector(".statusbar .why-bad")
    assert "保险库空间达到停止阈值，已停止备份；已有的时间点不会被删除" in t.text(".statusbar")
    assert "立即重试" not in t.text(".statusbar") and pg.locator('[data-key="top:backup"]').is_disabled()

    # 未知 root：不向 oldpc 发 selection/snapshots/live/ls/history 请求
    api.use("overview__root_unknown")
    pg.reload()
    t.select_pc("oldpc")
    pg.wait_for_selector(".empty-shell >> text=没有可浏览的目录")
    for ep in ("/api/selection", "/api/snapshots", "/api/live/ls", "/api/history"):
        assert not any(q.get("source") == "oldpc" for q in api.asked("GET", ep)), ep

    api.use("overview__no_computers")
    pg.reload()
    pg.wait_for_selector(".empty-shell >> text=还没有电脑")


# ---------------------------------------------------------------------------
# 7. 键盘焦点圈定、迟到的 backup_now 提示带原电脑名（N15）、迟到预览/版本/分页丢弃（N4/N13）
# ---------------------------------------------------------------------------

def test_keyboard_dialog_focus_and_late_backup_now(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()

    pg.locator('[data-key="top:pc"]').click()
    pg.wait_for_selector(".menu")
    pg.locator('[data-key="menu:pc:desktop"]').focus()
    pg.keyboard.press("ArrowDown")
    assert t.focused()["key"] == "menu:pc:laptop"
    pg.keyboard.press("Escape")
    assert pg.locator(".menu").count() == 0 and t.focused()["key"] == "top:pc"

    # N15：在 desktop 点立即备份，回答挂起期间切到 studio；回答回来仍写明 desktop
    gate = api.hold("POST", "/api/backup-now", {"source": "desktop"}, once=True)
    pg.locator('[data-key="top:backup"]').click()
    until(lambda: {"source": "desktop"} in api.asked("POST", "/api/backup-now"), "backup-now sent")
    t.select_pc("studio")
    pg.wait_for_selector(".statusbar.bad")
    gate.set()
    pg.wait_for_selector("#toast >> text=desktop：")

    # 弹窗焦点圈定 + Esc 回焦
    pg.locator('[data-key="top:pc"]').click()
    pg.locator('[data-key="menu:addpc"]').click()
    pg.wait_for_selector(".dlg")
    for _ in range(10):
        pg.keyboard.press("Tab")
        assert t.focused()["inDialog"]
    pg.keyboard.press("Escape")
    assert pg.locator(".dlg").count() == 0 and t.focused()["key"] == "top:pc"


def test_late_preview_versions_and_page_load_are_dropped(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()

    # N13：同一文件打开两次（切走再切回），旧的 preview 与 versions 迟到不覆盖新版
    t.browse_row("projects").locator(".fname").click()
    t.browse_row("package.json").wait_for()
    pkg_pv = {"source": "desktop", "snap": LATEST, "path": "/data/projects/package.json"}
    pkg_ver = {"source": "desktop", "path": "/data/projects/package.json"}
    old_pv = api.hold("GET", "/api/preview", pkg_pv, once=True)
    t.browse_row("package.json").locator(".fname").click()
    until(lambda: pkg_pv in api.asked("GET", "/api/preview"), "old preview held")

    t.browse_row("a[1].log").locator(".fname").click()
    pg.wait_for_selector(".recs .fp-t >> text=a[1].log")
    t.browse_row("package.json").locator(".fname").click()
    pg.wait_for_selector(".recs pre.code >> text=1.0.0")
    pg.wait_for_selector(".recs .vers li")

    # 注入不同内容再放行旧预览：不得覆盖当前页面已显示的 1.0.0
    api.inject("GET", "/api/preview", pkg_pv, 200,
               {"path": "/data/projects/package.json", "size": 5, "mtime": 1797160800, "kind": "text", "text": "STALE", "truncated": False})
    old_pv.set()
    pg.wait_for_timeout(100)
    assert "1.0.0" in t.text(".recs pre.code") and "STALE" not in t.text(".recs")

    # N4：跨电脑迟到预览不串味（切到 studio 期间 desktop 的旧版本/预览回来不渲染）
    api.uninject("GET", "/api/preview", pkg_pv)
    old_ver = api.hold("GET", "/api/versions", pkg_ver, once=True)
    pg.locator('[data-key="file:back"]').click()
    t.browse_row("package.json").locator(".fname").click()
    until(lambda: api.asked("GET", "/api/versions").count(pkg_ver) >= 2, "versions held")
    t.select_pc("studio")
    pg.wait_for_selector(".statusbar.bad")
    old_ver.set()
    pg.wait_for_timeout(100)
    assert t.text(".pcbtn") == "studio" and pg.locator(".recs .fp-t").count() == 0

    # 分页「再加载 200 项」迟到不追加到重新打开的列表
    t.select_pc("desktop")
    t.go_scope()
    pg.locator('[data-key="sdir:/data/docs"]').click()
    t.scope_row("photos").locator(".nmbtn").click()
    pg.wait_for_selector(".more-row >> text=已显示 200 / 12,480 项")
    p2_q = {"source": "desktop", "root": "0", "path": "docs/photos", "cursor": "200"}
    p2_gate = api.hold("GET", "/api/live/ls", p2_q, once=True)
    pg.locator('[data-key="scope:more"]').click()
    until(lambda: p2_q in api.asked("GET", "/api/live/ls"), "page 2 held")
    pg.locator('[data-key="scrumb:/data/docs"]').click()
    t.scope_row("photos").locator(".nmbtn").click()
    pg.wait_for_selector(".more-row >> text=已显示 200 / 12,480 项")
    p2_gate.set()
    pg.wait_for_timeout(100)
    assert "已显示 200 / 12,480 项" in t.text(".more-row")


# ---------------------------------------------------------------------------
# 8. 添加电脑向导（真 joiner 端到端）+ 重复接入 + 真 live 链路全流程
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
        runner = threading.Thread(target=lambda: result.update(run=_run_script(script, pc_dir)), daemon=True)
        runner.start()
        pg.wait_for_selector(".dlg >> text=和终端里显示的指纹一样，再点确认", timeout=30000)
        pg.locator(".dlg .btn", has_text="一致，继续").click()
        pg.wait_for_selector(".dlg >> text=已写入只读拉取授权", timeout=30000)
        runner.join(timeout=60)
        assert result["run"].returncode == 0, result["run"].stdout + result["run"].stderr
        pg.wait_for_selector(".dlg .joined >> text=还没有勾选任何内容，什么都不会备份")
        pg.locator(".dlg .btn", has_text="选择要备份的内容").click()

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
    """真 live 全链路（vault_web -> gate -> code-vault-live -> rsync）：实时浏览、勾选保存 rev 3->4、离线切快照浏览与恢复。"""
    from vault_web import contract

    applied = cvc.canonical_selection(LIVE_SELECTION, root="/data")[0]
    status = {"source": "desktop", "applied_revision": 3, "applied_selection": applied, "effective_config": {"root": "/data"},
              "last_seen": "2026-12-13T09:58:00Z",
              "selected_sizes": {"/data/projects": {"bytes": 4096, "files": 9, "at": "2026-12-13T09:58:00Z"}}}
    host.write("status", status)
    snap_dir = host.root / "mirror" / ".zfs" / "snapshot" / "code-20261213-095800" / "data" / "projects" / "app"
    snap_dir.mkdir(parents=True)
    (snap_dir / "main.py").write_text("print('hello')\n")
    snap = json.loads(host.snap.read_text())
    snap["sources"]["desktop"]["mountpoint"] = str(host.root / "mirror")
    host.snap.write_text(json.dumps(snap))

    api = FakeApi(live_web, forward=frozenset(contract.ENDPOINTS))
    answers = lambda m, p: [json.loads(b) for mm, pp, _d, _st, b in api.real if (mm, pp) == (m, p)]
    try:
        t = ui(api.base, now="2026-12-13T10:00:00Z")
        t.login()
        pg = t.pg
        # 1. 浏览真快照历史并拿恢复命令（核对 B1 路径）
        t.browse_row("projects").wait_for()
        t.browse_row("projects").locator(".fname").click()
        t.browse_row("app").locator(".fname").click()
        t.browse_row("main.py").locator(".fname").click()
        pg.wait_for_selector(".recs pre.code >> text=print('hello')")
        pg.locator('[data-key="file:restore"]').click()
        pg.wait_for_selector(".dlg .cmd code >> text=code-vault-restore")
        assert "/data/restore/code-20261213-095800/data/projects/app/main.py" in t.text(".dlg")
        pg.keyboard.press("Escape")

        # 2. 切「备份范围」看真 live 目录与大小，勾选 restore 并保存（rev 3 -> 4）
        t.go_scope()
        t.scope_row("projects").wait_for()
        assert t.scope_row("projects").locator(".sz").inner_text() == "已选部分 约 4 KB"
        t.scope_row("restore").locator("input").check()
        pg.locator('[data-key="foot:save"]').click()
        pg.locator(".dlg", has_text="保存 1 处改动").wait_for()
        pg.locator('[data-key="dlg:save"]').click()
        until(lambda: len(answers("POST", "/api/selection")) == 2, "real dry_run and save")
        assert answers("POST", "/api/selection")[-1]["revision"] == 4
        pg.wait_for_selector("#toast >> text=已保存，下一次成功备份时生效")
        pg.wait_for_selector(".savebar >> text=勾选在下一次成功备份时生效")

        # 3. 电脑变离线：切最新快照目录，再上线自动恢复实时目录（真链路上同时验证 B3）
        host.write("status", {**status, "last_round": {"at": "2026-12-13T10:00:00Z", "outcome": "unreachable"}})
        pg.reload()
        t.go_scope()
        pg.wait_for_selector(".statusbar.off")
        pg.wait_for_selector(".treebox .banner.off")
        t.scope_row("projects").wait_for()

        refused = [(m, p, d) for m, p, d, st, b in api.real if st != 200 and json.loads(b)["error"]["code"] == "invalid"]
        assert refused == [] and len(api.real) >= 10, refused
    finally:
        api.close()
    api.check()
