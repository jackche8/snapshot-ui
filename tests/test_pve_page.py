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
    it forwards to the real page service (FORWARD_*).  What the page sends there is checked with
    contract.validate_request, and the real vault_web's answer with the check the service's own tests use
    (test_vault_web.contract_errors); a violation on either side fails the test like one in a fixture;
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

from conftest import PROJECT_ROOT, load_script_module
from test_vault_intake import HOST_KEY
from test_vault_web import PASSWORD, PNG, Chain, Web, _pc, _run_script, chain, contract_errors, joiner  # noqa: F401  (fixtures)
from test_vault_live import SELECTION as LIVE_SELECTION, cvc, pc  # noqa: F401  (pc: the computer of the live chain)
from test_vault_live_host import host  # noqa: F401  (fixture: the host side of the real live chain)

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


def widened_over(saved: str, selection: dict[str, Any]) -> list[str]:
    """`widened` for an injected answer: where `selection` grows the backup over the saved selection of fixture
    `saved` (selection_get__*), by PVE's own rule (common.selection_widened), as the real service would answer."""
    from snapshot_ui.contract import common

    return common().selection_widened(fixture(saved)["response"]["body"]["selection"], selection)


def narrowed_over(saved: str, selection: dict[str, Any]) -> list[str]:
    """`narrowed` for an injected answer: where `selection` stops backing up what the saved selection of fixture
    `saved` (selection_get__*) backs up, by PVE's own rule (common.selection_narrowed)."""
    from snapshot_ui.contract import common

    return common().selection_narrowed(fixture(saved)["response"]["body"]["selection"], selection)


# ---------------------------------------------------------------------------
# The fake API
# ---------------------------------------------------------------------------

class FakeApi:
    """`scene`: fixtures that win over the others for the same request (an error for a folder, another overview).
    `forward`: endpoints sent to the real page service for this test only.
    When several successful fixtures answer the same request and neither the scene nor DEFAULTS picks one, the test
    fails (no silent choice by name)."""

    # the usual answers where other fixtures answer the same request (a save PVE has not finished stays pending until
    # the test says what became of it: result_is)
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
        self.held: dict[tuple[str, str, str], tuple[threading.Event, bool]] = {}  # answers held back until the test lets them go
        self.calls: list[str] = []
        self.requests: list[tuple[str, str, Any]] = []
        self.answers: list[tuple[str, str, Any]] = []  # the requests answered here (not forwarded), once the answer is sent
        self.posts: list[tuple[str, Any]] = []
        self.bad: list[str] = []        # contract violations, in what the page sent or what went back
        self.misses: list[str] = []     # requests no fixture covers
        self.forwarded: list[str] = []  # requests that went to the real service (declared in `forward`)
        self.real: list[tuple[str, str, Any, int, bytes]] = []  # their answers: method, path, query or body, status, body
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            # An answer goes out as two writes (head, body).  With Nagle on, the body waits until the browser has
            # acknowledged the head, and on a connection it has used before a browser acknowledges late (about
            # 40 ms on Linux): answers would reach the page late and out of the order they were sent in.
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
        # close() waits for the serving loop to notice: poll often (the default half second adds up over the tests)
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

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

    def hold(self, method: str, path: str, data: Any, once: bool = False) -> threading.Event:
        """Keep the answer to exactly this request back until the returned event is set (the answer is picked when it is
        let go: a fixture's, or one injected meanwhile).  once: only the next such request; later ones are answered at
        once (an old request held while a newer one with the same query or body comes back first)."""
        gate = threading.Event()
        self.held[self._key(method, path, data)] = (gate, once)
        return gate

    def selection_posts(self) -> list[Any]:
        return [body for path, body in self.posts if path == "/api/selection"]

    def asked(self, method: str, path: str) -> list[Any]:
        return [data for m, p, data in self.requests if (m, p) == (method, path)]

    def answered(self, method: str, path: str) -> list[Any]:
        """The requests whose answer has been sent (asked: the ones that have arrived; their answer may not have been
        picked yet).  Wait for this before changing what the next such request is answered, or holding it back."""
        return [data for m, p, data in self.answers if (m, p) == (method, path)]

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
        if gate is not None:  # before the answer is picked: a held request gets the scene of the moment it is let go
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
        if url.path == "/api/file" and status == 200:  # the fixture writes the file as {content_type, filename, data_b64}
            out, ctype = base64.b64decode(body["data_b64"]), body["content_type"]
            disposition = "inline" if data.get("inline") == "1" else f"attachment; filename=\"{body['filename']}\""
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
            return  # the page gave up on the request (its 50 s limit): the answer was still checked above
        with self.lock:
            self.answers.append((method, url.path, data))

    def _forward(self, h: BaseHTTPRequestHandler, method: str, raw: bytes, data: Any = None) -> None:
        """Pass the request to the real page service and its answer back.  For an endpoint of the contract (`data`:
        the request's query or body) the real answer is checked like a fixture's (test_vault_web.contract_errors: the
        same check the service's own tests use) and kept in `real`."""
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
            pass  # the page let go of the request (a reload): its answer was still checked above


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


def overview_with(changes: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """What the overview poll says once something has changed on PVE: overview__mixed with some computers' fields
    changed ({name: {field: value, "selection": {field: value}}}).  Only for injecting (FakeApi.inject): a fixture
    holds one state of PVE."""
    body = fixture("overview__mixed")["response"]["body"]
    for pc in body["computers"]:
        fields = dict(changes.get(pc["name"], {}))
        pc["selection"].update(fields.pop("selection", {}))
        pc.update(fields)
    return body


def no_root() -> dict[str, Any]:
    """A computer whose root PVE does not know (any more): the fields oldpc has in overview__root_unknown."""
    oldpc = fixture("overview__root_unknown")["response"]["body"]["computers"][1]
    return {"roots": [], "state": "failed", "reason": oldpc["reason"]}


def overview_says(api: FakeApi, body: dict[str, Any] | None) -> None:
    """From now on the overview answers `body` (None: overview__mixed again)."""
    api.inject("GET", "/api/overview", {}, 200, body or fixture("overview__mixed")["response"]["body"])


def pending_save(request_id: str | None = None) -> tuple[int, dict[str, Any]]:
    """What POST /api/selection answers for a real save PVE took but has not finished (202 accepted_pending): PVE's
    sentence and the id under which the page asks what became of it (GET /api/selection/result).  The id of the
    selection_result__* fixtures unless another is given.  For injecting: the real service answers this only when
    the host is slow, for whatever was sent."""
    from vault_web import contract

    return contract.error_body("accepted_pending", request_id=request_id or fixture("selection_result__pending")["request"]["query"]["id"])


def result_is(api: FakeApi, state: str, request_id: str | None = None, refused: dict[str, str] | None = None) -> None:
    """From now on PVE answers `state` (pending, saved, refused, unknown) when asked what became of the pending save:
    the fixture selection_result__<state>.  For another id, or another reason for a refusal ({code, message}), that
    fixture's answer is injected for the request."""
    fx = fixture(f"selection_result__{state}")
    if request_id is None and refused is None:
        api.use(*[n for n in api.scene if not n.startswith("selection_result__")], fx["name"])
        return
    body = fx["response"]["body"] if refused is None else {**fx["response"]["body"], "refused": refused}
    api.inject("GET", "/api/selection/result", {"id": request_id or fx["request"]["query"]["id"]}, 200, body)


def poll(t: Ui, api: FakeApi) -> None:
    """Move the browser clock past the 30 s overview poll and wait until the fake API has the request.  Toasts shown
    before go away (their timers run too)."""
    n = len(api.asked("GET", "/api/overview"))
    t.pg.clock.fast_forward(31_000)
    until(lambda: len(api.asked("GET", "/api/overview")) > n, "the overview poll is asked for")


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

    # A name with a backslash (unsupported_name): listed and ticked in its folder, but it cannot be opened or previewed
    # there; PVE's own sentence, no retry (it cannot help), and the way back up to where it can be ticked.
    unsupported = fixture("live_ls__error_unsupported_name")["response"]["body"]["error"]["message"]
    assert fixture("preview__error_unsupported_name")["response"]["body"]["error"]["message"] == unsupported
    t.tree("/data").locator(".nmb").click()
    t.row("notes").locator(".nmb").click()
    t.row("plan").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=x\\y.txt")
    assert t.row("a\\b").locator("input").is_checked(), "ticked through its folder"
    t.row("a\\b").locator(".nmb").click()
    pg.wait_for_selector(f".blank >> text={unsupported}")
    assert [b.inner_text() for b in pg.locator(".blank .btn").all()] == ["回到上一级"], "no retry"
    pg.locator(".blank .btn", has_text="回到上一级").click()
    pg.wait_for_selector(".rows .trow >> text=q1.md")
    assert t.text(".crumbs").endswith("plan"), t.text(".crumbs")
    t.row("x\\y.txt").locator(".nmb").click()
    pg.wait_for_selector(f".pv >> text={unsupported}")
    assert pg.locator(".pv .btn", has_text="重试").count() == 0

    # A layer too big to explain (too_complex): same handling, PVE's sentence, no retry, back up to where the whole
    # folder can be ticked or unticked.
    complex_ = fixture("live_ls__error_too_complex")["response"]["body"]["error"]["message"]
    pg.locator(".crumbs button", has_text="notes").click()
    pg.wait_for_selector(".rows .trow >> text=node_modules")
    t.row("node_modules").locator(".nmb").click()
    pg.wait_for_selector(f".blank >> text={complex_}")
    assert [b.inner_text() for b in pg.locator(".blank .btn").all()] == ["回到上一级"], "no retry"
    pg.locator(".blank .btn", has_text="回到上一级").click()
    pg.wait_for_selector(".rows .trow >> text=todo.md")
    assert t.text(".crumbs").endswith("notes"), t.text(".crumbs")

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
    assert "保险库空间达到停止阈值，已停止备份；已有的时间点不会被删除" in notes and "保险库已用 48 GB / 50 GB（96%），含历史时间点" in notes
    assert "立即重试" not in notes, "retrying cannot help while the quota is full"
    assert "保险库空间达到停止阈值，已停止备份" in t.text(".pcrow.on")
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
    assert t.text(".foot").startswith("读不到时间点") and "还没有时间点" not in t.text(".foot"), "the footer says the same"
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


def test_backup_now_from_a_time_point(fake: Any, ui: Any) -> None:
    """「立即备份」 whenever the computer is online, in either view: looking at a time point, the footer has it next to
    「找回这个文件夹」 (desktop and phone, no sideways scrolling).  Offline or without a known root it is not offered
    (test_offline_computer_unticks_a_partial_item_and_saves, _root_unknown_page)."""
    api = fake()
    for size, shot in ((DESKTOP, None), (PHONE, "phone-5-history")):
        t = ui(api.base, size)
        pg = t.pg
        if size is PHONE:  # the computer list is the first screen on a phone
            pg.locator(".pcrow", has_text="desktop").click()
        t.row("docs").wait_for()
        pg.locator(".when select").select_option(LATEST)
        foot = pg.locator(".foot")
        foot.locator(".btn", has_text="找回这个文件夹").wait_for()
        assert [b.inner_text() for b in foot.locator(".btn").all()] == ["找回这个文件夹", "立即备份"]
        t.no_overflow(f"history footer {size['width']}")
        if shot:
            t.shot(shot)
        foot.locator(".btn", has_text="立即备份").click()
        pg.wait_for_selector("#toast >> text=已请求。PVE 在下一轮开始备份")
        assert pg.locator(".when select").input_value() == LATEST, "still on the time point"
    assert [body for path, body in api.posts if path == "/api/backup-now"] == [{"source": "desktop"}] * 2


def test_phone_names_next_to_a_tag_and_the_history_footer(fake: Any, ui: Any) -> None:
    """Phone: a row with the 「已停止同步」 tag still shows its name, live and at a time point (the whole sentence
    「已停止同步，保留最后版本」 did not fit next to it and left the name no room; on a phone the tag is shortened, and
    a name too long for what is left is cut with an ellipsis);
    the time point's footer keeps its icon on the line of its text, the two buttons on the next line."""
    api = fake()
    t = ui(api.base, PHONE)
    pg = t.pg

    def name_shown(name: str) -> None:
        row = t.row(name)
        row.wait_for()
        got = row.locator(".nm1 .ell").evaluate("""el => { const r = el.getBoundingClientRect(), row = el.closest('.trow'),
          sz = row.querySelector('.sz').getBoundingClientRect(), tag = row.querySelector('.tag').getBoundingClientRect()
          const t = row.querySelector('.tag')
          return { w: r.width, whole: el.scrollWidth <= el.clientWidth + 1, text: el.textContent,
                   apart: r.right <= sz.left + 1 && tag.right <= sz.left + 1 && tag.width > 0,
                   tag: t.innerText, tagWhole: t.scrollWidth <= t.clientWidth + 1 } }""")
        assert got["w"] > 0 and got["whole"] and got["text"] == name and got["apart"], (name, got)
        assert got["tag"] == "已停止同步" and got["tagWhole"], ("the tag is shortened on a phone, not cut", name, got)

    pg.locator(".pcrow", has_text="desktop").click()
    t.row("projects").locator(".nmb").click()
    name_shown("a[1].log")  # live
    pg.locator(".crumbs button", has_text="/data").click()
    pg.locator(".when select").select_option(LATEST)
    name_shown("oldstuff")  # a time point
    t.no_overflow("phone history rows")
    boxes = pg.evaluate("""() => { const f = document.querySelector('.foot'), b = (el) => { const r = el.getBoundingClientRect()
        return { top: Math.round(r.top), mid: Math.round(r.top + r.height / 2) } }
      return { icon: b(f.querySelector(':scope > .i')), sum: b(f.querySelector('.sum')), btns: [...f.querySelectorAll('.btn')].map(b) } }""")
    assert abs(boxes["icon"]["mid"] - boxes["sum"]["mid"]) <= 2, ("the icon is on the line of its text", boxes)
    assert len(boxes["btns"]) == 2 and boxes["btns"][0]["top"] == boxes["btns"][1]["top"] > boxes["sum"]["mid"], boxes


def test_server_time_and_settings_come_from_the_overview(fake: Any, ui: Any) -> None:
    """N5: 「今天」 follows the server's now, not the browser clock; frequency and retention come from the computer's
    report and nothing is promised without one.  The first phase predicts no time: the footer says when the last
    backup succeeded and whether the saved selection applies yet (pending_revision, applied_revision), never a next
    round; the frequency is in its tooltip."""
    api = fake()
    t = ui(api.base, now="2026-12-15T08:00:00Z")  # the browser clock is two days ahead of the server
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=docs")
    assert "上次 今天 11:20" in t.text(".pcrow.on")
    status = pg.locator(".foot > .mute.sp")
    # desktop: revision 8 saved, 7 applied.
    assert status.inner_text() == "上次成功备份 今天 11:20 · 勾选在下一次成功备份时生效"
    # N7: the frequency is the one the computer last reported (it may have been changed since)
    assert status.get_attribute("title") == "上次成功备份 今天 11:20 · 勾选在下一次成功备份时生效。上次报告的备份频率：每 20 分钟"
    pg.locator(".pcrow", has_text="studio").click()
    pg.wait_for_selector(".rows .trow >> text=music")
    assert status.inner_text() == "上次成功备份 今天 11:20 · 勾选已生效", "studio: revision 3 saved and applied"
    pg.locator(".pcrow", has_text="newpc").click()
    pg.wait_for_selector(".rows .trow >> text=games")
    foot, notes = t.text(".foot"), t.text(".notes")
    assert status.inner_text() == "还没有成功备份 · 勾选在下一次成功备份时生效" and "分钟" not in foot
    assert status.get_attribute("title") == "还没有成功备份 · 勾选在下一次成功备份时生效", "no report: no frequency"
    # Only PVE's reason: no time after it
    # N6: only PVE's reason — nothing about time points (a waiting computer can have some already)
    assert notes == "已加入，等待第一轮备份。\n已请求立即备份" and "12:00" not in foot and "下一轮" not in foot, notes
    assert pg.locator(".notes .btn", has_text="已请求立即备份").is_disabled(), "backup_requested: asked already"
    assert t.row("projects").locator(".sz").inner_text() == "下一轮统计"
    pg.locator(".pcrow", has_text="spare").click()
    pg.wait_for_selector(".rows .trow >> text=code")
    # Nothing selected: no frequency in the text (only the tooltip may name the last reported one; spare has no report)
    empty = pg.locator(".foot .sum")
    assert empty.inner_text() == "还没有选择任何内容。勾选文件夹或文件并保存后会定时自动备份。" and empty.get_attribute("title") is None
    assert "未勾选" in t.text(".pcrow.on .chip")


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


# ---------------------------------------------------------------------------
# The page opening a computer again by itself, and what it offers then (review st3rr N10–N12).  Late answers and
# the selection read while the page stays open (U1–U4) are in tests/test_pve_page_async.py.
# ---------------------------------------------------------------------------

def _handled(t: Ui, api: FakeApi, changes: dict[str, dict[str, Any]] | None = None) -> None:
    """Wait until the page has handled every answer that came back before now: one more overview poll (with `changes`,
    and studio fixed) and its effect on the page.  The answers let go before were complete before this poll was even
    asked for."""
    overview_says(api, overview_with({**(changes or {}), "studio": {"state": "ok", "reason": None}}))
    poll(t, api)
    t.pg.wait_for_selector(".pcrow:has-text('studio') .chip >> text=正常", state="attached")  # hidden behind the files on a phone


def test_phone_stays_on_the_list_when_the_page_opens_a_computer_again(fake: Any, ui: Any) -> None:
    """Review st3rr N10: on a phone, back on the list of computers while desktop is the current one.  The overview
    says PVE lost desktop's root, then knows it again: the page opens desktop again by itself (its selection and
    folder are read again), and the phone stays on the list.  Only a tap opens the files."""
    api = fake()
    t = ui(api.base, PHONE)
    pg = t.pg
    pg.locator(".pcrow", has_text="desktop").click()
    t.row("docs").wait_for()
    pg.locator(".top .btn[aria-label=返回]").click()
    overview_says(api, overview_with({"desktop": no_root()}))
    poll(t, api)
    pg.wait_for_selector(".pcrow.on .chip >> text=失败")
    reads, lists = len(api.asked("GET", "/api/selection")), len(api.asked("GET", "/api/live/ls"))
    overview_says(api, None)
    poll(t, api)
    until(lambda: len(api.asked("GET", "/api/live/ls")) > lists, "desktop is opened again, its folder read")
    pg.wait_for_selector(".pcrow.on .chip >> text=正常")
    assert len(api.asked("GET", "/api/selection")) == reads + 1
    assert pg.evaluate("document.body.dataset.mview") == "list" and pg.locator(".side").is_visible() and not pg.locator(".list").is_visible()
    pg.locator(".pcrow", has_text="desktop").click()
    t.row("docs").wait_for()
    assert not pg.locator(".side").is_visible()


def test_nothing_selected_offers_no_backup(fake: Any, ui: Any) -> None:
    """Review st3rr N11: studio's last round failed and nothing is selected any more (overview items 0).  PVE refuses
    a backup then (nothing_selected, backup_now__error_nothing_selected): the page shows the reason and no
    「立即重试」, and neither footer (now, a time point) offers 「立即备份」."""
    api = fake()
    nothing = {"items": 0, "bytes": None, "files": None, "stats_at": None, "pending_items": 0}
    overview_says(api, overview_with({"studio": {"selection": nothing}}))
    t = ui(api.base)
    pg = t.pg
    reason = fixture("overview__mixed")["response"]["body"]["computers"][2]["reason"]
    pg.locator(".pcrow", has_text="studio").click()
    pg.wait_for_selector(".rows .trow >> text=Desktop.txt")
    assert reason in t.text(".notes") and pg.locator(".notes .btn").count() == 0
    assert "还没有选择任何内容" in t.text(".foot") and pg.locator(".foot .btn", has_text="立即备份").count() == 0
    pg.locator(".when select").select_option(fixture("snapshots__studio")["response"]["body"]["snapshots"][0]["name"])
    pg.wait_for_selector(".foot >> text=的时间点")
    assert pg.locator(".foot .btn", has_text="立即备份").count() == 0 and pg.locator(".foot .btn", has_text="找回这个文件夹").count() == 1
    assert api.asked("POST", "/api/backup-now") == []


def test_going_offline_without_time_points_asks_for_no_history_preview(fake: Any, ui: Any) -> None:
    """Review st3rr N12: spare has no time points.  Its notes.txt preview answers 「offline」: the page switches to
    the time points as usual, but with none it asks for no history preview (it would have no time point to name);
    the live preview is cleared and the file area says there are no time points yet."""
    from vault_web import contract

    api = fake()
    t = ui(api.base)
    pg = t.pg
    notes = {"source": "spare", "root": "0", "path": "notes.txt"}
    api.inject("GET", "/api/live/preview", notes, *contract.error_body("offline"))
    pg.locator(".pcrow", has_text="spare").click()
    t.row("notes.txt").locator(".nmb").click()
    pg.wait_for_selector("#toast >> text=电脑离线，已切到最近的时间点")
    pg.wait_for_selector(".list .blank >> text=还没有时间点")
    assert api.asked("GET", "/api/preview") == [] and api.asked("GET", "/api/versions") == []
    assert "notes.txt" not in t.text(".pv") and "电脑离线" in t.text(".notes")


# ---------------------------------------------------------------------------
# One target, several requests (review st3rrr V2 paging, N13, N15): a listing, the preview and the version list each
# take only the answer to their newest request.  「立即备份」 is the user's own action: its answer is always told, with
# the computer it was for.  Listings stamped with the root and the revision are in tests/test_pve_page_async.py.
# ---------------------------------------------------------------------------

def test_a_late_page_is_not_added_to_a_newer_listing(fake: Any, ui: Any) -> None:
    """Review st3rrr V2 (a page added): docs/photos shows its first 200 entries; 「再加载 200 项」 asks for the next
    page (held back) and the folder is opened again (its first page answered).  The held page then comes back: it
    belongs to an older request for that listing and is not added."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    page2 = fixture("live_ls__huge_page2")["request"]["query"]
    t.row("docs").locator(".nmb").click()
    t.row("photos").locator(".nmb").click()
    pg.wait_for_selector(".more >> text=已显示 200 / 12,480 项")
    gate = api.hold("GET", "/api/live/ls", page2, once=True)
    pg.locator(".more .btn", has_text="再加载 200 项").click()
    until(lambda: page2 in api.asked("GET", "/api/live/ls"), "the next page is on its way")
    with pg.expect_response(lambda r: "/api/live/ls" in r.url and "photos" in r.url and "cursor" not in r.url):
        pg.locator(".crumbs button", has_text="photos").click()  # the folder opened again: its first page
    with pg.expect_request_finished(lambda r: "/api/live/ls" in r.url and "cursor=200" in r.url):
        gate.set()
    _handled(t, api)
    assert t.text(".more").startswith("已显示 200 / 12,480 项") and pg.locator(".rows .trow").count() == 200


def test_the_newest_preview_and_versions_of_a_file_opened_again_are_kept(fake: Any, ui: Any) -> None:
    """Review st3rrr N13: todo.md is opened (its preview held back), then other.txt, then todo.md again (answered).
    The held preview then comes back: it is not the newest preview request, so it is dropped.  The same for the
    version list of package.json at a time point (package.json, dist.zip, package.json again)."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    todo = {"source": "desktop", "root": "0", "path": "notes/todo.md"}
    todo_fx = fixture("preview__auto_desktop_notes_todo_md")["response"]["body"]
    t.row("notes").locator(".nmb").click()
    gate = api.hold("GET", "/api/live/preview", todo, once=True)
    t.row("todo.md").locator(".nmb").click()
    until(lambda: todo in api.asked("GET", "/api/live/preview"), "the first preview of todo.md is on its way")
    t.row("other.txt").locator(".nmb").click()
    pg.wait_for_selector(".pv >> text=（other.txt 的示例内容）")
    t.row("todo.md").locator(".nmb").click()
    pg.wait_for_selector(".pv >> text=（todo.md 的示例内容）")
    api.inject("GET", "/api/live/preview", todo, 200, {**todo_fx, "text": "旧的回答\n"})
    with pg.expect_request_finished(lambda r: "/api/live/preview" in r.url and "todo.md" in r.url):
        gate.set()
    _handled(t, api)
    assert "（todo.md 的示例内容）" in t.text(".pv") and "旧的回答" not in t.text(".pv")
    # The version list: at the newest time point, package.json (held), dist.zip, package.json again.  notes is folded
    # first (no fixture lists it at that time point).
    pkg = {"source": "desktop", "path": "/data/projects/package.json"}
    pg.locator(".crumbs button", has_text="/data").click()
    pg.locator(".tree button[aria-label='收起 notes']").click()
    pg.locator(".when select").select_option(LATEST)
    t.row("projects").locator(".nmb").click()
    gate = api.hold("GET", "/api/versions", pkg, once=True)
    t.row("package.json").locator(".nmb").click()
    until(lambda: pkg in api.asked("GET", "/api/versions"), "the first version list of package.json is on its way")
    t.row("dist.zip").locator(".nmb").click()
    pg.wait_for_selector(".pv >> text=dist.zip")
    t.row("package.json").locator(".nmb").click()
    pg.wait_for_selector(".pv >> text=3 个时间点里有，2 个不同的版本")
    old = fixture("versions__package_json")["response"]["body"]
    api.inject("GET", "/api/versions", pkg, 200, {**old, "versions": old["versions"][:1]})
    with pg.expect_request_finished(lambda r: "/api/versions" in r.url and "package.json" in r.url):
        gate.set()
    _handled(t, api)
    assert "3 个时间点里有，2 个不同的版本" in t.text(".pv") and api.asked("GET", "/api/versions").count(pkg) == 2


def test_backup_now_says_which_computer(fake: Any, ui: Any) -> None:
    """Review st3rrr N15: 「立即备份」 on desktop is answered after the page has gone to studio; the word names
    desktop, so it is not taken for studio's."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    asked = {"source": "desktop"}
    t.row("docs").wait_for()
    gate = api.hold("POST", "/api/backup-now", asked, once=True)
    pg.locator(".foot .btn", has_text="立即备份").click()
    until(lambda: asked in api.asked("POST", "/api/backup-now"), "the backup request is on its way")
    pg.locator(".pcrow", has_text="studio").click()
    pg.wait_for_selector(".rows .trow >> text=music")
    gate.set()
    pg.wait_for_selector("#toast >> text=desktop：已请求。PVE 在下一轮开始备份")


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
    assert {f"{m} {p}" for m, p, *_ in api.real} == set(api.forwarded), "every real answer was checked (FakeApi.check)"


# ---------------------------------------------------------------------------
# The real live chain: every endpoint forwarded (see test_vault_live_host)
# ---------------------------------------------------------------------------

@pytest.fixture
def live_web(host: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """test_vault_live_host's `page` (vault_web and the real gate on that code-vault-live), with the host's real
    intake behind it as in test_vault_web's Chain, so that a selection can be saved too."""
    from test_vault_known_issues import T0
    from test_vault_web import INTAKE_PATH

    monkeypatch.setenv("CODE_VAULT_LIVE_SOCKET", host.sock)
    web = Web(host.root, monkeypatch, host.web, load_script_module(INTAKE_PATH, "code_vault_intake_pve_page"), T0)
    yield web
    web.close()


def test_the_page_on_the_real_live_chain(host: Any, live_web: Any, ui: Any) -> None:
    """The page on the whole live chain of test_vault_live_host (vault_web -> real gate -> real code-vault-live ->
    pct stand-in -> real browse with real rsync and rrsync), every endpoint forwarded: each request the page sends
    is checked against the contract and so is each real answer (the real service also refuses a request with a key
    too many or too few as `invalid`: none comes back).  What the user sees follows the real overview (online,
    last_seen, last_backup and the selection's revisions) and the real save; no time is predicted (no next round)."""
    from vault_web import contract

    applied = cvc.canonical_selection(LIVE_SELECTION, root="/data")[0]
    status = {"source": "desktop", "applied_revision": 3, "applied_selection": applied, "effective_config": {"root": "/data"},
              "last_seen": "2026-12-13T09:58:00Z",
              "selected_sizes": {"/data/projects": {"bytes": 4096, "files": 9, "at": "2026-12-13T09:58:00Z"}}}
    host.write("status", status)
    # One time point in the mirror (as in test_vault_live_host): what the page falls back to when the computer is offline.
    snap_dir = host.root / "mirror" / ".zfs" / "snapshot" / "code-20261213-095800" / "data" / "projects" / "app"
    snap_dir.mkdir(parents=True)
    (snap_dir / "main.py").write_text("print('hello')\n")
    snap = json.loads(host.snap.read_text())
    snap["sources"]["desktop"]["mountpoint"] = str(host.root / "mirror")
    host.snap.write_text(json.dumps(snap))
    api = FakeApi(live_web, forward=frozenset(contract.ENDPOINTS))

    def answers(method: str, path: str) -> list[Any]:
        return [json.loads(body) for m, p, _d, _st, body in api.real if (m, p) == (method, path)]

    try:
        t = ui(api.base, now="2026-12-13T10:00:00Z")
        t.login()
        pg = t.pg
        pg.locator(".rows .trow, .list .blank").first.wait_for()
        # A request off the contract shows here first, with the contract's reason and what the real service said.
        assert api.bad == [], (api.bad, [(p, st, json.loads(body)) for _m, p, _d, st, body in api.real if st != 200])
        pg.wait_for_selector(".rows .trow >> text=projects")
        pc = answers("GET", "/api/overview")[-1]["computers"][0]
        assert (pc["online"], pc["state"], pc["last_seen"], pc["last_backup"]) == (True, "waiting", "2026-12-13T09:58:00Z", None)
        sel = pc["selection"]
        assert (sel["revision"], sel["applied_revision"], sel["pending_revision"]) == (3, 3, None), sel
        # Online: 「在线」 (last_seen is for an offline computer).  The footer: no successful backup yet, the saved
        # selection is the one in use (revision 3 applied); only PVE's reason for waiting, no time.
        assert t.text(".pcrow.on").split("\n")[-1].startswith("在线 · ")
        assert t.text(".foot > .mute.sp") == "还没有成功备份 · 勾选已生效"
        notes = t.text(".notes")
        assert notes == f"{pc['reason']}。\n立即备份" and "下一轮" not in t.text(".foot"), ("only PVE's reason (N6)", notes)
        assert t.row("projects").locator(".sz").inner_text() == "已选部分 约 4 KB", "the unit's size from the last round"

        # Live folders and a preview, from the computer.
        t.row("projects").locator(".nmb").click()
        pg.wait_for_selector(".rows .trow >> text=app")
        t.row("app").locator(".nmb").click()
        t.row("main.py").locator(".nmb").click()
        pg.wait_for_selector(".pv pre >> text=print('hello')")

        # Tick restore and save: PVE's dry run (widened), the confirmation, the real save; the toast and then the
        # footer (the next overview: revision 4 pending) say it applies at the next successful backup, with no time.
        t.tree("/data").locator(".nmb").click()
        t.row("restore").locator("input").check()
        pg.locator(".foot .btn.pri").click()
        dlg = pg.locator(".dlg", has_text="保存 1 处改动")
        dlg.wait_for()
        assert "新增\n/data/restore" in dlg.inner_text()
        dlg.locator("footer .btn.pri").click()
        until(lambda: len(answers("POST", "/api/selection")) == 2, "the dry run and the real save")
        saved = answers("POST", "/api/selection")[-1]
        assert saved["revision"] == 4 and "applies_at" not in saved, saved
        pg.wait_for_selector("#toast >> text=已保存，下一次成功备份时生效")
        assert [b.get("dry_run", False) for b in api.selection_posts()] == [True, False]
        pg.wait_for_selector(".foot > .mute.sp >> text=还没有成功备份 · 勾选在下一次成功备份时生效")
        sel = answers("GET", "/api/overview")[-1]["computers"][0]["selection"]
        assert (sel["revision"], sel["applied_revision"], sel["pending_revision"]) == (4, 3, 4), sel

        # Offline: the last round could not reach it.  「离线（最后在线 …）」 from last_seen, here and above the files.
        host.write("status", {**status, "last_round": {"at": "2026-12-13T10:00:00Z", "outcome": "unreachable"}})
        pg.reload()
        pg.wait_for_selector(".pcrow.on >> text=离线（最后在线 今天 09:58）")
        pc = answers("GET", "/api/overview")[-1]["computers"][0]
        assert (pc["online"], pc["state"], pc["last_seen"]) == (False, "offline", "2026-12-13T09:58:00Z")
        assert "最后在线 今天 09:58。" in t.text(".notes")
        # No live files while offline: the page shows the newest time point from the real gate.
        pg.wait_for_selector(".rows .trow >> text=projects")
        assert pg.locator(".when select").input_value() == "code-20261213-095800"
        assert "现在 · 电脑离线，不可用" in t.text(".when select")
        # No request was refused as `invalid` (a key too many or too few): what the page sends is what the service takes.
        refused = [(m, p, d) for m, p, d, st, body in api.real if st != 200 and json.loads(body)["error"]["code"] == "invalid"]
        assert refused == [] and len(api.real) >= 10, refused
    finally:
        api.close()
    api.check()


HISTORY_PARTIAL = "这一层的「已停止同步」标注不完整，有些项可能没有标出来。"


def test_stopped_marks_that_could_not_be_checked(fake: Any, ui: Any) -> None:
    """live_ls__history_incomplete (review st3 B1): PVE could not check /data/projects/old2 against the newest time
    point (history_complete false), so the list is shown as it is and a note above it says the 「已停止同步」 marks may
    be missing.  projects itself was checked (history_complete true): no note there, before or after.  Desktop and
    phone, no sideways scrolling."""
    api = fake()
    for size, shot in ((DESKTOP, "desktop-live-marks-incomplete"), (PHONE, "phone-live-marks-incomplete")):
        t = ui(api.base, size)
        pg = t.pg
        if size is PHONE:  # the computer list is the first screen on a phone
            pg.locator(".pcrow", has_text="desktop").click()
        t.row("projects").locator(".nmb").click()
        t.row("old2").wait_for()
        assert pg.locator(".histnote").count() == 0, "projects was checked"
        t.row("old2").locator(".nmb").click()
        t.row("draft.txt").wait_for()
        note = pg.locator(".list .histnote")
        assert note.inner_text() == HISTORY_PARTIAL
        assert note.bounding_box()["y"] < pg.locator(".list .rows").bounding_box()["y"], "above the list"
        assert "已停止同步" not in t.text(".list .rows") and "自动排除 · .gitignore 规则" in t.row("v2.zip").inner_text()
        t.no_overflow(f"marks incomplete {size['width']}")
        t.shot(shot)
        # The note is about old2 only: back in projects, none.
        pg.locator(".crumbs button", has_text="projects").click()
        t.row("old2").wait_for()
        assert pg.locator(".histnote").count() == 0


def test_the_incomplete_note_stays_when_more_is_loaded(fake: Any, ui: Any) -> None:
    """The note is about the folder: once a page could not be checked, it stays when the next page (checked) is
    added.  docs/photos' first page is answered with history_complete false (otherwise live_ls__huge_page1)."""
    api = fake()
    page1 = fixture("live_ls__huge_page1")
    assert fixture("live_ls__huge_page2")["response"]["body"]["history_complete"] is True
    api.inject("GET", "/api/live/ls", page1["request"]["query"], 200, {**page1["response"]["body"], "history_complete": False})
    t = ui(api.base)
    pg = t.pg
    t.row("docs").locator(".nmb").click()
    t.row("photos").wait_for()
    t.row("photos").locator(".nmb").click()
    pg.wait_for_selector(".more >> text=已显示 200 / 12,480 项")
    assert t.text(".list .histnote") == HISTORY_PARTIAL
    pg.locator(".more .btn", has_text="再加载 200 项").click()
    pg.wait_for_selector(".more >> text=已显示 400 / 12,480 项")
    assert pg.locator(".list .histnote").count() == 1, "still there after a checked page"


def _root_unknown_page(t: Ui, name: str) -> None:
    """A computer whose root PVE does not know (overview roots: []): the page says why and browses nothing — no tree,
    no list, no ticks, no time points."""
    pg = t.pg
    pg.wait_for_selector(".list .blank >> text=没有可浏览的目录")
    assert f"PVE 上没有登记 {name} 可以浏览的目录" in t.text(".list .blank")
    assert pg.locator(".tree").count() == 0 and pg.locator(".rows").count() == 0 and pg.locator("input[type=checkbox]").count() == 0
    assert pg.locator(".crumbs button").count() == 0, "no place to show (and no empty button)"
    # Only the reason: nothing about time points or ticking, and no 「立即重试」/「立即备份」 (PVE would refuse them).
    notes, foot = t.text(".notes"), t.text(".foot")
    assert "时间点" not in notes and "勾选" not in notes + foot and foot == "还没有选择任何内容。", (notes, foot)
    assert pg.locator(".notes .btn, .foot .btn").count() == 0, (notes, foot)
    t.no_overflow(f"{name}: root unknown")


def test_a_computer_whose_root_is_not_known(fake: Any, ui: Any) -> None:
    """overview__root_unknown: oldpc is failed with roots [] and PVE's reason.  The page shows the reason and does not
    ask for its files, selection or time points (PVE would refuse them all: live_ls__root_unknown)."""
    api = fake("overview__root_unknown")
    reason = fixture("live_ls__root_unknown")["response"]["body"]["error"]["message"]
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=docs")
    pg.locator(".pcrow", has_text="oldpc").click()
    _root_unknown_page(t, "oldpc")
    assert f"失败：{reason}。" in t.text(".notes")
    assert [d for _m, _p, d in api.requests if isinstance(d, dict) and d.get("source") == "oldpc"] == []
    t.shot("desktop-root-unknown")
    # Back to a computer with a root: its files again.
    pg.locator(".pcrow", has_text="desktop").click()
    pg.wait_for_selector(".rows .trow >> text=docs")


def test_a_computer_whose_root_is_not_known_on_the_real_chain(host: Any, live_web: Any, ui: Any) -> None:
    """The same on the real service, failed and offline: a sources record without a root and no round that told
    one.  Offline goes first (the reason is the offline one); roots is [] either way and the page browses nothing."""
    from vault_web import contract

    host.write("sources", {"host": "192.0.2.10", "port": 22})
    api = FakeApi(live_web, forward=frozenset(contract.ENDPOINTS))
    try:
        t = ui(api.base, now="2026-12-13T10:00:00Z")
        t.login()
        _root_unknown_page(t, "desktop")
        pc = json.loads([b for m, p, _d, _st, b in api.real if p == "/api/overview"][-1])["computers"][0]
        assert (pc["roots"], pc["online"], pc["state"]) == ([], True, "failed")
        assert f"失败：{pc['reason']}" in t.text(".notes") and "根目录" in pc["reason"]
        host.write("status", {"source": "desktop", "last_seen": "2026-12-13T09:58:00Z",
                              "last_round": {"at": "2026-12-13T10:00:00Z", "outcome": "unreachable"}})
        pg = t.pg
        pg.reload()
        pg.wait_for_selector(".pcrow.on >> text=离线（最后在线 今天 09:58）")
        _root_unknown_page(t, "desktop")
        pc = json.loads([b for m, p, _d, _st, b in api.real if p == "/api/overview"][-1])["computers"][0]
        assert (pc["roots"], pc["online"], pc["state"]) == ([], False, "offline")
        assert t.text(".notes") == f"电脑离线（{pc['reason']}）。最后在线 今天 09:58。", "the reason, and nothing about browsing"
        t.shot("desktop-root-unknown-offline")
        asked = sorted({p for _m, p, *_ in api.real})
        assert asked == ["/api/login", "/api/overview", "/api/session"], asked
    finally:
        api.close()
    api.check()


def test_a_root_that_comes_and_goes_while_the_page_stays_open(host: Any, live_web: Any, ui: Any) -> None:
    """Review st3r T1, on the real service: the page stays open (no reload) while PVE learns the computer's root (the
    first round after joining) and loses it again.  The overview poll (every 30 s; the browser clock is moved on)
    brings the change.  With a root the page opens the computer as on a click: files, ticks, the tree; without one
    it drops the old folder, ticks and listings and shows the reason.  No script error either way (Ui.close)."""
    from vault_web import contract

    no_root = {"host": "192.0.2.10", "port": 22}
    host.write("sources", no_root)
    api = FakeApi(live_web, forward=frozenset(contract.ENDPOINTS))
    try:
        t = ui(api.base, now="2026-12-13T10:00:00Z")
        t.login()
        pg = t.pg
        _root_unknown_page(t, "desktop")

        def overviews() -> list[Any]:  # the real service's answers (recorded once answered)
            return [json.loads(b) for _m, p, _d, _st, b in api.real if p == "/api/overview"]

        def poll() -> list[str]:
            seen = len(overviews())
            pg.clock.fast_forward(31_000)
            until(lambda: len(overviews()) > seen, "the overview poll answered")
            return overviews()[-1]["computers"][0]["roots"]

        host.write("sources", {**no_root, "root": "/data"})
        assert poll() == ["/data"]
        t.row("projects").wait_for()
        assert t.tree("/data").count() == 1 and pg.locator(".rows input[type=checkbox]").count() > 0
        assert "没有可浏览的目录" not in t.text(".list") and [b.inner_text() for b in pg.locator(".crumbs button").all()] == ["/data"]
        t.no_overflow("root now known")
        host.write("sources", no_root)
        assert poll() == []
        _root_unknown_page(t, "desktop")
        assert pg.locator(".crumbs button").count() == 0 and pg.locator(".pv .pv-src, .pv pre").count() == 0
    finally:
        api.close()
    api.check()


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
    dlg = pg.locator(".dlg", has_text="保存 1 处改动")  # the first selection grows the backup (widened): confirm
    dlg.wait_for()
    assert "新增\n/data/code" in dlg.inner_text()
    dlg.locator("footer .btn.pri").click()
    pg.wait_for_selector("#toast >> text=已保存")
    assert api.selection_posts() == [fixture("selection_post__dry_run_first")["request"]["body"],
                                     fixture("selection_post__saved_first")["request"]["body"]]
    assert {"POST /api/join", "GET /api/join", "POST /api/join/confirm"} <= set(api.forwarded)
    assert {f"{m} {p}" for m, p, *_ in api.real} == set(api.forwarded), "every real answer was checked (FakeApi.check)"
