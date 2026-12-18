"""Part B: the PVE web service (vault_web) on top of the real gate, the real intake and the real sync chain.

Every answer of /api/ these tests get is checked against vault_web/contract.py (Browser.call): the contract the
page is built on holds for the real service, not only for the fixtures.

Red lines checked here:
  - the page's whole interface is a closed list with no way to delete snapshots, release locks or change retention;
  - every /api route needs a login, and changes need the page's own header and origin;
  - removing a directory only stops future syncs; restore goes through a one-time ticket and never overwrites;
  - a join code works for one computer, for 24 hours, and nothing reaches the host before the user confirms.
"""

from __future__ import annotations

import ast
import hashlib
import http.client
import json
import os
import posixpath
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from conftest import PROJECT_ROOT, SYSTEM_DIR, load_script_module, read_json, write_json
from test_vault_day_uncertain import _zfs_snaps
from test_vault_intake import HOST_KEY, OTHER_KEY, Host
from test_vault_known_issues import T0
from test_vault_snap import _run_routed_snap, _setup_routed_env

GATE_PATH = SYSTEM_DIR / "code-vault-gate"


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
INTAKE_PATH = SYSTEM_DIR / "code-vault-intake"
PASSWORD = "correct horse battery"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
_SEQ = [0]


class Browser:
    """A tiny stand-in for the page: keeps the session cookie and sends the page's own header on changes."""

    def __init__(self, port: int) -> None:
        self.port, self.cookie = port, None

    def call(self, method: str, path: str, body: Any = None, headers: dict[str, str | None] | None = None,
             raw: bool = False) -> tuple[int, Any, http.client.HTTPResponse]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        h: dict[str, str | None] = {"Cookie": self.cookie}
        if method == "POST":
            h.update({"X-Requested-With": "vault-web", "Content-Type": "application/json"})
        h.update(headers or {})
        data = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, body=data, headers={k: v for k, v in h.items() if v is not None})
        resp = conn.getresponse()
        payload = resp.read()
        conn.close()
        cookie = resp.getheader("Set-Cookie")
        if cookie:
            self.cookie = cookie.split(";")[0]
        if path.startswith("/api/") and method in ("GET", "POST"):
            errs = contract_errors(method, path, resp, payload, body)
            assert errs == [], (method, path, resp.status, errs, payload[:300])
        return resp.status, (payload if raw else json.loads(payload)), resp

    def get(self, path: str, **kw: Any) -> tuple[int, Any]:
        return self.call("GET", path, **kw)[:2]

    def post(self, path: str, body: Any = None, **kw: Any) -> tuple[int, Any]:
        return self.call("POST", path, body if body is not None else {}, **kw)[:2]

    def login(self) -> "Browser":
        assert self.post("/api/login", {"password": PASSWORD})[0] == 200
        return self


def contract_errors(method: str, path: str, resp: http.client.HTTPResponse, payload: bytes, request: Any) -> list[str]:
    """What is wrong with one real answer of /api/ by vault_web/contract.py.  A downloaded file (/api/file, 200) is
    the file itself; a route the contract does not have must be the contract's `no_route` error."""
    from vault_web import contract

    route = path.split("?", 1)[0]
    if (method, route) == ("GET", "/api/file") and resp.status == 200:
        return []
    if not (resp.getheader("Content-Type") or "").startswith("application/json"):
        return [f"not JSON: {resp.getheader('Content-Type')}"]
    body = json.loads(payload)
    if (method, route) not in contract.ENDPOINTS:
        return [] if resp.status == 404 and body == contract.error_body("no_route")[1] else ["unknown route answered"]
    return contract.validate_response(method, route, resp.status, body, request if method == "POST" else None)


class Web:
    """Gate (host side) + intake pump (host side, root in real life) + the web service (inside its container)."""

    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch, web_dir: Path, intake: Any, now: float) -> None:
        from vault_web import gate as gate_client, server, store

        monkeypatch.setenv("VAULT_WEB_STATE", str(tmp / "web-state"))
        monkeypatch.delenv("CODE_VAULT_NOW", raising=False)  # the in-process intake uses the real clock
        store.set_password(PASSWORD)
        for sub in ("queue", "status", "config", "request", "join", "result", "sources"):
            (web_dir / sub).mkdir(parents=True, exist_ok=True)
        self.web_dir, self.intake, self.clock = web_dir, intake, [float(now)]
        _SEQ[0] += 1
        self.sock = f"/tmp/cvweb-{os.getpid()}-{_SEQ[0]}.sock"
        self.gate = load_script_module(GATE_PATH, f"code_vault_gate_web_{_SEQ[0]}")    # the host's gate, in process
        self.gate_server = self.gate.serve(self.sock)
        self.store = store.Store(now=lambda: self.clock[0])
        self.httpd = server.make_server(("127.0.0.1", 0), gate=gate_client.Gate(self.sock), store=self.store)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.pump_on, self.running = True, True
        for target in (self.gate_server.serve_forever, self.httpd.serve_forever, self._pump):
            threading.Thread(target=target, daemon=True).start()

    def _pump(self) -> None:
        while self.running:
            if self.pump_on and any(n.endswith(".json") for n in os.listdir(self.web_dir / "queue")):
                self.intake.process_queue()
            time.sleep(0.03)

    def browser(self) -> Browser:
        return Browser(self.port)

    def close(self) -> None:
        self.running = False
        for srv in (self.httpd, self.gate_server):
            srv.shutdown()
            srv.server_close()
        if os.path.exists(self.sock):
            os.unlink(self.sock)


# ---------------------------------------------------------------------------
# The interface itself
# ---------------------------------------------------------------------------

def test_the_page_interface_is_a_closed_list_with_nothing_destructive() -> None:
    from vault_web import contract, gate as gate_client, server

    assert set(server.ROUTES) == set(contract.ENDPOINTS) == {
        ("GET", "/api/session"), ("POST", "/api/login"), ("POST", "/api/logout"), ("POST", "/api/password"),
        ("GET", "/api/overview"), ("GET", "/api/live/ls"), ("GET", "/api/live/preview"), ("GET", "/api/selection"),
        ("POST", "/api/selection"), ("GET", "/api/selection/result"), ("GET", "/api/snapshots"), ("GET", "/api/ls"),
        ("GET", "/api/preview"), ("GET", "/api/file"), ("GET", "/api/versions"), ("GET", "/api/history"),
        ("POST", "/api/backup-now"), ("POST", "/api/restore-command"), ("POST", "/api/remove"),
        ("GET", "/api/remove/result"), ("POST", "/api/join"), ("GET", "/api/join"),
        ("POST", "/api/join/confirm"), ("POST", "/api/join/cancel")}
    assert {
        "/app.js", "/logic.js", "/dom.js", "/api.js", "/ui-chrome.js",
        "/ui-browse.js", "/ui-scope.js", "/ui-dialogs.js", "/app.css", "/favicon.svg",
    } == set(server.STATIC)
    assert {r for r, (_h, login) in server.ROUTES.items() if not login} == {("GET", "/api/session"), ("POST", "/api/login")}
    assert server.JOIN_ROUTES == {("GET", "install.py"), ("GET", "bundle.tar"), ("POST", "hello"), ("GET", "wait"), ("POST", "done")}
    assert gate_client.REQUEST_KINDS == ("selection", "backup_now", "join", "remove")
    assert not [m for m in dir(server.Handler) if m.startswith("do_") and m not in ("do_GET", "do_POST")]
    # The web container's code runs no commands at all and never names a snapshot-changing verb.
    for path in sorted((PROJECT_ROOT / "vault_web").glob("*.py")):
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src)
        imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        imported |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        assert not imported & {"subprocess", "pty", "ctypes", "shutil", "paramiko"}, (path.name, imported)
        assert "snapshot_ui" not in imported, (path.name, "the page service has its own code, the rules come from common")
        calls = {ast.unparse(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
        assert not {c for c in calls if c.startswith(("os.system", "os.exec", "os.spawn", "os.popen", "os.remove", "os.rmdir"))}, path.name
        text = "\n".join(ast.unparse(n) for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
                         and not (n.value.strip().startswith(("保险库", "网页", "和宿主机")) and "\n" in n.value))
        for word in ("destroy", "zfs release", "rollback", "keep_all_days", "keep_daily_days", "pull_key"):
            assert word not in text, (path.name, word)
    # The files shipped to a computer: only the read-only agent, the local snapshot tool and the restore helper.
    assert [name for _src, name in server.PC_BUNDLE] == [
        "zfs-vault-agent", "code_vault_common.py", "code-vault-restore", "zfs-autosnap", "zfs-autosnap-admin",
        "org.ppbox.zfs-autosnap.policy", "vault-uninstall.py"]
    assert server.build_bundle() == server.build_bundle(), "the bundle is reproducible so its hash can be pinned"


# ---------------------------------------------------------------------------
# The round record the host writes for the page (vault_web/rounds.py)
# ---------------------------------------------------------------------------

def test_a_round_record_is_read_as_the_host_wrote_it_and_judged() -> None:
    """A record of this version is read field by field: the snapshot order is the host's (not re-sorted by the wall
    clock), times become seconds, reasons Chinese.  The overview's state comes from it: ok, partial, failed, too long
    since the last success (3 intervals and 15 minutes), a record from the future (the PVE clock went back), and a
    round on the cached settings says so."""
    from test_vault_sync import make_round_record
    from vault_web import rounds

    h = 3600
    t0 = rounds.ts("2026-12-13T10:00:00Z")
    snaps = [{"name": "code-20261213-100000", "creation": "2026-12-13T10:00:00Z", "complete": True},
             {"name": "code-20261213-104000", "creation": "2026-12-13T10:40:00Z", "complete": False}]  # clock set back
    rec = make_round_record(status="partial", snapshots=snaps, errors=["container sync failed (exit code 1)"])
    got, why = rounds.read(rec, "desktop")
    assert why is None and got == {
        "status": "partial", "run_id": rec["run_id"], "host_time": t0, "last_success": t0, "last_snapshot": t0,
        "snapshots": [{"name": "code-20261213-100000", "time": t0, "complete": True},
                      {"name": "code-20261213-104000", "time": t0 + 2400, "complete": False}],
        "errors": [rounds.zh("container sync failed (exit code 1)")], "error_code": None, "every_minutes": 20,
        "dirs": ["/data/projects"], "using_fallback_config": False}
    assert got["errors"] != rec["errors"], "said in Chinese"
    for raw_err, expected_code in (
        ("container sync failed (exit code 1): config_auth", "config_auth"),
        ("container sync failed (exit code 1): rsync_auth", "rsync_auth"),
        ("container sync failed (exit code 1): not_in_code_table", None),
        ("no colon here", None),
    ):
        parsed_err, err_why = rounds.read(make_round_record(status="failed", errors=[raw_err]), "desktop")
        assert err_why is None and parsed_err is not None and parsed_err["error_code"] == expected_code, raw_err

    def judge(now: int, **kw: Any) -> tuple[str, str]:
        rep_, err = rounds.read(make_round_record(**kw), "desktop")
        return rounds.judge(rep_, err, now)

    assert judge(t0 + 600) == ("ok", "")
    assert judge(t0 + 600, status="partial", ok=False) == ("partial", "最近一次备份部分完成：有目录没有同步成功")
    assert judge(t0 + 600, status="failed", last_success=None, last_snapshot=None, snapshots=[],
                 errors=["boom"]) == ("failed", "还没有完整的备份；最近一次备份失败：boom")
    limit = (20 * 3 + 15) * 60
    assert judge(t0 + limit)[0] == "ok" and judge(t0 + limit + 1) == ("stale", "上次成功在 1 小时前，超过 75 分钟")
    assert judge(t0 - 301) == ("failed", "最近一轮的记录时间比现在晚 5 分钟，PVE 的时钟可能被往回调过，备份可能已停止")
    fallback = {"every_minutes": 20, "dirs": ["/data/projects"], "using_fallback_config": True}
    assert judge(t0 + 600, effective_config=fallback) == ("ok", rounds.FALLBACK_TEXT)
    # A failed round that got no settings from the computer has no interval: the one the round before ran with is
    # used, and with none known it is never called late.
    no_settings = {"every_minutes": None, "dirs": [], "using_fallback_config": False}
    rep_, _ = rounds.read(make_round_record(status="failed", effective_config=no_settings), "desktop")
    assert rounds.judge(rep_, None, t0 + 30 * h) == ("failed", "最近一次备份失败：原因未知")
    assert rounds.judge(rep_, None, t0 + 30 * h, every_default=20) == (
        "failed", "上次成功在 30 小时前，超过 75 分钟；最近一次备份失败：原因未知")
    assert rounds.judge(None, None, t0) == ("waiting", rounds.NO_RECORD_TEXT)


def test_a_record_of_another_version_or_computer_is_said_and_never_read() -> None:
    """The page reads one version of the record (REPORT_SCHEMA_VERSION).  One left from before the upgrade (version 3:
    host_seq, keep_*, the computer's nonce) is failed with the version as the reason; none of its fields is used.
    The same for a record of another computer."""
    from test_vault_sync import make_round_record
    from vault_web import rounds
    from vault_web.common import cvc

    assert cvc.REPORT_SCHEMA_VERSION == 4
    v4 = make_round_record()
    v3 = {**v4, "schema_version": 3, "host_seq": 7, "triggered_by_nonce": None,
          "unreachable_since_last_report": {"count": 0, "first": None, "last": None},
          "effective_config": {**v4["effective_config"], "keep_all_days": 7, "keep_daily_days": 30}}
    why = "备份记录无法读取：报告版本是 3，页面只认版本 4（PVE 上的程序版本不一致，请重新运行安装）"
    assert rounds.read(v3, "desktop") == (None, why)
    assert rounds.judge(*rounds.read(v3, "desktop"), rounds.ts(v4["host_time"])) == ("failed", why)
    assert rounds.read({**v4, "schema_version": 5}, "desktop")[1].startswith("备份记录无法读取：报告版本是 5")
    assert rounds.read(v4, "laptop") == (None, "备份记录无法读取：报告属于另一台电脑（本机是 'laptop'，报告写的是 'desktop'）")
    assert rounds.read(None, "desktop") == (None, None)


# ---------------------------------------------------------------------------
# Browse, change folders, back up now, restore: against the real sync chain
# ---------------------------------------------------------------------------

class Chain:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.p = _setup_routed_env(tmp_path / "pve", min_interval_minutes=10)
        self.web_dir = tmp_path / "web"
        (self.web_dir / "queue").mkdir(parents=True)
        monkeypatch.setenv("CODE_VAULT_WEB_DIR", str(self.web_dir))
        monkeypatch.setenv("CODE_VAULT_SNAP_CONFIG", str(self.p["snap_cfg"]))
        monkeypatch.setenv("SYSTEMCTL_BIN", "/bin/true")
        monkeypatch.setenv("LOGGER_BIN", "/bin/true")
        self.projects = self.p["remote_data"] / "projects"
        self.mount = Path(self.p["mountpoint"])
        self.web = Web(tmp_path, monkeypatch, self.web_dir, load_script_module(INTAKE_PATH, f"code_vault_intake_web_{_SEQ[0]}"), T0)

    def round(self, at: int, env: dict[str, str] | None = None, expect_rc: int = 0) -> list[str]:
        """One real host round; then expose what fakezfs snapshotted the way ZFS would under .zfs/snapshot."""
        res = _run_routed_snap(self.p, now_ts=T0 + at, extra_env={
            "CODE_VAULT_BOOTTIME": str(32_100 + at), "CODE_VAULT_WEB_DIR": str(self.web_dir), **(env or {})})
        assert res.returncode == expect_rc, res.stderr
        names = [s["name"] for s in _zfs_snaps(self.p)]
        for name in names:
            dest = self.mount / ".zfs" / "snapshot" / name
            if not dest.exists():
                dest.mkdir(parents=True)
                shutil.copytree(self.mount / "data", dest / "data", symlinks=True)
        self.web.clock[0] = T0 + at + 30
        return names


@pytest.fixture
def chain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    c = Chain(tmp_path, monkeypatch)
    yield c
    c.web.close()


def test_login_is_required_and_changes_must_come_from_the_page(chain: Chain) -> None:
    from vault_web import server

    anon = chain.web.browser()
    assert anon.get("/api/session") == (200, {"logged_in": False, "password_set": True})
    for (method, path), (_name, need_login) in server.ROUTES.items():
        if need_login:
            status, body = anon.call(method, path, {} if method == "POST" else None)[:2]
            assert status == 401 and body["error"] == {"code": "unauthorized", "message": "请先登录"}, (method, path)
    for method in ("DELETE", "PUT", "PATCH"):
        assert anon.call(method, "/api/overview", raw=True)[0] == 501
    assert anon.get("/api/nothing")[0] == 404 and anon.get("/../etc/passwd")[0] == 404

    assert anon.post("/api/login", {"password": "wrong"}) == (401, {"ok": False, "error": {"code": "wrong_password", "message": "密码不对"}})
    assert anon.post("/api/login", {"password": 7})[1]["error"]["code"] == "invalid", "the contract's request shape"
    b = chain.web.browser().login()
    assert "HttpOnly" in b.call("POST", "/api/login", {"password": PASSWORD})[2].getheader("Set-Cookie")
    assert b.get("/api/overview")[0] == 200
    # A logged-in browser visiting another site: that site's requests carry the cookie but not the header/origin.
    assert b.post("/api/backup-now", {"source": "desktop"}, headers={"X-Requested-With": None})[0] == 403
    assert b.post("/api/backup-now", {"source": "desktop"}, headers={"Origin": "http://evil.example"})[0] == 403
    assert not os.listdir(chain.web_dir / "queue") and not os.listdir(chain.web_dir / "request")
    assert b.post("/api/logout")[0] == 200 and b.get("/api/overview")[0] == 401

    # Five wrong passwords lock the login for a minute, the right password included.
    for _ in range(4):  # one wrong try was made above
        assert anon.post("/api/login", {"password": "wrong-again"})[0] == 401
    assert anon.post("/api/login", {"password": PASSWORD})[0] == 429
    chain.web.clock[0] += 61
    assert anon.post("/api/login", {"password": PASSWORD})[0] == 200
    chain.web.clock[0] += 12 * 3600 + 1
    assert anon.get("/api/overview")[0] == 401, "sessions end after 12 hours"


def test_answers_on_a_kept_connection_do_not_wait_for_the_browsers_acknowledgement(chain: Chain) -> None:
    """The service writes an answer in two pieces (head, then body).  With Nagle's algorithm on, the body is kept back
    until the browser has acknowledged the head, and on a connection it has used before a browser acknowledges late
    (about 40 ms on Linux, longer on some systems): every request after the first on a kept connection would wait
    that long.  The handler turns Nagle off.  Eight requests one after another on one connection: with the wait every one
    of the later seven takes 40 ms or more; without it, a millisecond or two.  The fastest of them is what is
    checked, so a busy machine does not fail this."""
    conn = http.client.HTTPConnection("127.0.0.1", chain.web.port, timeout=60)
    took = []
    for _ in range(8):
        start = time.monotonic()
        conn.request("GET", "/api/session")
        resp = conn.getresponse()
        assert (resp.status, json.loads(resp.read())) == (200, {"logged_in": False, "password_set": True})
        took.append(time.monotonic() - start)
    conn.close()
    assert min(took[1:]) < 0.02, took


def test_a_request_too_large_is_answered_after_all_of_it_is_read(chain: Chain) -> None:
    """The service reads the whole announced body before it answers, also one over its limit (in pieces, dropped).
    An answer written while the sender is still sending, on a connection closed right after, is one the sender never
    reads: its sending fails first.  Eight megabytes over the limit, so the body cannot wait in the connection's
    buffers: without the read this request ends in a broken connection, not in an answer.  Nothing of the body is
    left on the connection either: the next request on it is answered as usual."""
    from vault_web import contract, server

    conn = http.client.HTTPConnection("127.0.0.1", chain.web.port, timeout=60)
    for path, code in (("/api/selection", "selection_too_large"), ("/api/login", "request_too_large")):
        conn.request("POST", path, body=b"x" * (server.MAX_BODY + 8 * 1024 * 1024),
                     headers={"X-Requested-With": "vault-web", "Content-Type": "application/json"})
        resp = conn.getresponse()
        assert (resp.status, json.loads(resp.read())) == contract.error_body(code), path
        conn.request("GET", "/api/session")
        resp = conn.getresponse()
        assert (resp.status, json.loads(resp.read())) == (200, {"logged_in": False, "password_set": True}), path
    conn.close()


def test_browse_preview_download_versions_and_restore(chain: Chain, tmp_path: Path) -> None:
    from vault_web.common import cvc

    app = chain.projects / "app.py"
    app.write_text("print('v0')\n")
    (chain.projects / "logo.png").write_bytes(PNG)
    (chain.projects / "blob.bin").write_bytes(b"\x00\x01\x02" * 100)
    first = chain.round(0)
    assert len(first) == 1
    app.write_text("print('v1')\n")
    snaps = chain.round(1320)
    assert len(snaps) == 2
    old, new = first[0], [n for n in snaps if n != first[0]][0]
    # Something a compromised PC could plant in its own mirror: a link out of the vault.
    os.symlink("/etc/passwd", chain.mount / ".zfs" / "snapshot" / new / "data" / "projects" / "passwd-link")
    snap_json_before = chain.p["snap_cfg"].read_bytes()
    b = chain.web.browser().login()

    status, ov = b.get("/api/overview")
    assert status == 200 and [c["name"] for c in ov["computers"]] == ["desktop"]
    c = ov["computers"][0]
    assert (c["state"], c["online"], c["roots"], c["backup_requested"]) == ("ok", True, ["/data"], False)
    assert c["every_minutes"] == 20, "the interval the last round ran with"
    assert ov["retention"] == cvc.RETENTION_TEXT and "keep" not in c, "one retention rule, the same for every computer"
    assert c["last_seen"] == _iso(T0 + 1320) and c["last_backup"] is not None
    assert "next_round" not in c, "no time is promised (ruling: the page does not predict when a round runs)"
    # nothing saved on the page yet: the computer's own folder is what is selected, with last round's size
    sel = c["selection"]
    assert (sel["revision"], sel["applied_revision"], sel["pending_revision"], sel["items"], sel["pending_items"]) == (0, None, None, 1, 0)
    assert sel["files"] == 3 and sel["bytes"] == len("print('v1')\n") + len(PNG) + 300

    listed = b.get("/api/snapshots?source=desktop")[1]["snapshots"]
    report_order = [s["name"] for s in read_json(chain.web_dir / "status" / "desktop.json")["report"]["snapshots"]]
    assert [s["name"] for s in listed] == report_order and set(report_order) == {old, new}

    status, ls = b.get(f"/api/ls?source=desktop&snap={new}&path=/data/projects")
    assert status == 200 and {e["name"]: e["type"] for e in ls["entries"]} == {
        "app.py": "file", "logo.png": "file", "blob.bin": "file", "passwd-link": "link"}
    assert b.get(f"/api/preview?source=desktop&snap={new}&path=/data/projects/app.py")[1]["text"] == "print('v1')\n"
    assert b.get(f"/api/preview?source=desktop&snap={old}&path=/data/projects/app.py")[1]["text"] == "print('v0')\n"
    assert b.get(f"/api/preview?source=desktop&snap={new}&path=/data/projects/logo.png")[1]["kind"] == "image"
    assert b.get(f"/api/preview?source=desktop&snap={new}&path=/data/projects/blob.bin")[1]["kind"] == "binary"

    status, data, resp = b.call("GET", f"/api/file?source=desktop&snap={old}&path=/data/projects/app.py", raw=True)
    assert status == 200 and data == b"print('v0')\n" and resp.getheader("Content-Type") == "application/octet-stream"
    assert resp.getheader("Content-Disposition") == "attachment; filename*=UTF-8''app.py"
    status, data, resp = b.call("GET", f"/api/file?source=desktop&snap={new}&path=/data/projects/logo.png&inline=1", raw=True)
    assert data == PNG and resp.getheader("Content-Type") == "image/png" and "sandbox" in resp.getheader("Content-Security-Policy")
    # Even asked nicely, a script file is never served as a page.
    resp = b.call("GET", f"/api/file?source=desktop&snap={new}&path=/data/projects/app.py&inline=1", raw=True)[2]
    assert resp.getheader("Content-Type") == "application/octet-stream" and resp.getheader("X-Content-Type-Options") == "nosniff"

    versions = b.get("/api/versions?source=desktop&path=/data/projects/app.py")[1]["versions"]
    assert [v["snap"] for v in versions] == report_order and all(v["changed"] for v in versions)
    same = b.get("/api/versions?source=desktop&path=/data/projects/logo.png")[1]["versions"]
    assert sorted(v["changed"] for v in same) == [False, True], "an unchanged file is one version seen at two times"

    # Out of the vault: links are not followed, and paths outside the computer's root are refused.
    for path in ("/data/projects/passwd-link", "/etc/passwd", "/data/../etc/passwd", "/data/projects/../../etc/passwd", "data"):
        for route in ("preview", "file"):
            status, payload, _ = b.call("GET", f"/api/{route}?source=desktop&snap={new}&path={path}", raw=True)
            assert status in (400, 403, 404, 422) and b"root:" not in payload, (route, path, status)
    assert b.get("/api/ls?source=desktop&snap=code-20261213-000000/../..&path=/data")[1]["error"]["code"] == "invalid"
    assert b.get("/api/ls?source=nobody&snap=" + new + "&path=/data") == (404, {"ok": False, "error": {
        "code": "not_enrolled", "message": "没有这台电脑"}})

    # Restore: the page only hands out a one-time command; the computer runs it and nothing is overwritten.
    status, res = b.post("/api/restore-command", {"source": "desktop", "snap": old, "path": "/data/projects"})
    assert status == 200 and res["command"].startswith(f"code-vault-restore '{chain.web.base}/r/") and "/data/restore/" in res["note"]
    assert b.post("/api/restore-command", {"source": "desktop", "snap": old, "path": "/data/projects/gone.txt"})[1]["error"]["code"] == "not_found"
    assert b.post("/api/restore-command", {"source": "desktop", "snap": old, "path": "/data/projects/passwd-link"})[0] == 404
    url = res["command"].split("'")[1]
    dest = tmp_path / "restore"
    dest.mkdir()

    def restore(u: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-B", str(SYSTEM_DIR / "code-vault-restore"), u, "--dest", str(dest)],
                              capture_output=True, text=True, check=False, env={"PATH": os.environ["PATH"]})

    done = restore(url)
    assert done.returncode == 0, done.stderr
    got = dest / old / "data" / "projects" / "app.py"
    assert got.read_text() == "print('v0')\n" and (dest / old / "data" / "projects" / "logo.png").read_bytes() == PNG
    again = restore(url)
    assert again.returncode != 0 and "已经用过或者过期" in again.stderr + again.stdout, "a restore command works once"
    got.write_text("my local edit\n")
    url2 = b.post("/api/restore-command", {"source": "desktop", "snap": old, "path": "/data/projects"})[1]["command"].split("'")[1]
    assert restore(url2).returncode == 0
    assert got.read_text() == "my local edit\n", "an existing file is never overwritten"
    assert sorted(p.read_text() for p in dest.rglob("app.py")) == ["my local edit\n", "print('v0')\n"]
    chain.web.clock[0] += 16 * 60
    url3 = b.post("/api/restore-command", {"source": "desktop", "snap": old, "path": "/data/projects/app.py"})[1]["command"].split("'")[1]
    chain.web.clock[0] += 16 * 60
    assert restore(url3).returncode != 0, "a restore command expires after 15 minutes"
    # A stranger on the LAN without a ticket gets nothing.
    assert chain.web.browser().call("GET", "/r/" + "A" * 43, raw=True)[0] == 410
    assert chain.p["snap_cfg"].read_bytes() == snap_json_before


SECRET = "TOKEN=synthetic-test-value"
SENSITIVE = (".env", ".env.local", "deploy/server.pem", "keys/id_ed25519", "credentials.prod.json", "home/.netrc")


def test_sensitive_files_are_never_shown_or_downloaded_from_history_but_can_be_restored(chain: Chain) -> None:
    """Decision #17: the same rule as live browsing, checked before any content is read; restore is unchanged."""
    from urllib.parse import quote

    (chain.projects / "app.py").write_text("print('ok')\n")
    for rel in SENSITIVE:
        (chain.projects / rel).parent.mkdir(parents=True, exist_ok=True)
        (chain.projects / rel).write_text(f"{SECRET} {rel}\n")
    snap = chain.round(0)[0]
    taken = chain.mount / ".zfs" / "snapshot" / snap / "data" / "projects"
    assert all((taken / rel).is_file() for rel in SENSITIVE), "they are backed up as usual"
    b = chain.web.browser().login()
    gate = chain.web.httpd.app.service.gate
    opened: list[tuple[str, Any]] = []
    real_open = gate.open
    gate.open = lambda route, **q: (opened.append((route, q.get("path"))), real_open(route, **q))[1]

    for rel in SENSITIVE:
        query = f"source=desktop&snap={snap}&path={quote('/data/projects/' + rel)}"
        status, body = b.get(f"/api/preview?{query}")
        assert status == 200 and body["kind"] == "sensitive" and "text" not in body, (rel, body)
        assert body["size"] == len(f"{SECRET} {rel}\n") and SECRET not in json.dumps(body)
        for inline in ("", "&inline=1"):
            status, data, _resp = b.call("GET", f"/api/file?{query}{inline}", raw=True)
            assert status == 403 and SECRET.encode() not in data, (rel, status, data)
    assert opened == [], "a sensitive file's content is never read for the browser"
    for folder in sorted({posixpath.dirname("/data/projects/" + rel) for rel in SENSITIVE}):
        status, body = b.get(f"/api/ls?source=desktop&snap={snap}&path={quote(folder)}")
        assert status == 200, body
        for e in body["entries"]:
            rel = posixpath.relpath(posixpath.join(folder, e["name"]), "/data/projects")
            assert e["sensitive"] is (rel in SENSITIVE), (folder, e)

    query = f"source=desktop&snap={snap}&path=/data/projects/app.py"
    assert b.get(f"/api/preview?{query}")[1]["text"] == "print('ok')\n", "other files are shown as before"
    status, res = b.post("/api/restore-command", {"source": "desktop", "snap": snap, "path": "/data/projects/.env"})
    assert status == 200 and res["command"].startswith("code-vault-restore '"), res


def _select(b: Browser, units: list[tuple[str, list[str]]], base: int, exclude: list[str] | None = None,
            dry_run: bool | None = None) -> tuple[int, dict[str, Any]]:
    """Save (or try) a selection the way the page does: POST /api/selection, answered by the real intake."""
    selection = {"globals": {"exclude": exclude or [], "keep_env": True, "respect_gitignore": True},
                 "units": [{"path": path, "include": None, "exclude": ex} for path, ex in units]}
    body = {"source": "desktop", "base_revision": base, "selection": selection}
    return b.post("/api/selection", {**body, "dry_run": dry_run} if dry_run is not None else body)


def test_until_the_root_is_known_nothing_is_browsed_saved_or_backed_up(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    """Coordinator's ruling: no "/" stands in for a root nobody knows. Before its first round a computer the page did
    not add has none (no enrolment record, no effective settings): the overview shows no root and why, and every
    request that would need it is refused with one code and text, before anything is queued for the host (review
    st3r T2: a root that turns up before the intake gets to a queued save would make it a real one); the intake
    (which saves) refuses alike. Offline comes first (state offline, also with no root) until a round reaches the
    computer."""
    from vault_web import contract

    queued: list[str] = []
    to_queue = chain.web.gate.ROUTES[("POST", "/v1/requests")]

    def root_arrives_once_queued(body: dict[str, Any]) -> dict[str, Any]:
        queued.append(body.get("kind"))
        write_json(chain.web_dir / "sources" / "desktop.json", {"root": "/data"})
        return to_queue(body)
    monkeypatch.setitem(chain.web.gate.ROUTES, ("POST", "/v1/requests"), root_arrives_once_queued)

    b = chain.web.browser().login()
    no_root = contract.cvc.NO_ROOT_TEXT
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["name"], c["online"], c["roots"], c["state"], c["reason"]) == ("desktop", True, [], "failed", no_root)
    refused = (422, {"ok": False, "error": {"code": "host_refused", "message": no_root}})
    assert b.get("/api/live/ls?source=desktop&root=0&path=") == refused
    assert b.get("/api/live/preview?source=desktop&root=0&path=projects/app.py") == refused
    assert b.get("/api/selection?source=desktop") == refused
    assert _select(b, [("/data/projects", [])], 0, dry_run=True) == refused
    assert _select(b, [("/data/projects", [])], 0) == refused
    assert b.post("/api/backup-now", {"source": "desktop"}) == refused
    assert queued == [], "refused before the queue"
    assert not (chain.web_dir / "config" / "desktop.json").exists()
    assert not (chain.web_dir / "request" / "desktop.json").exists()
    monkeypatch.setitem(chain.web.gate.ROUTES, ("POST", "/v1/requests"), to_queue)
    # Offline comes first: a round that cannot reach the computer tells no root either.
    chain.round(0, env={"TEST_HOST_OVERRIDES_JSON": json.dumps({"desktop": {"unreachable": "Connection timed out"}})})
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["online"], c["roots"], c["state"]) == (False, [], "offline")
    assert b.get("/api/live/ls?source=desktop&root=0&path=") == refused
    (chain.projects / "app.py").write_text("v0\n")
    chain.round(1320)
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["online"], c["roots"], c["state"]) == (True, ["/data"], "ok"), "the first round that reaches it tells the root"
    # Review st3: the history has one entry check too.  With the root unknown again (no record, no settings), no
    # time point is listed (coordinator's ruling st3r N9: like every other history request), its top level is not
    # shown, and no file of it is read, listed by version, handed out or restored.
    snap = b.get("/api/snapshots?source=desktop")[1]["snapshots"][0]["name"]
    assert b.get(f"/api/ls?source=desktop&snap={snap}&path=/data")[0] == 200
    write_json(chain.web_dir / "status" / "desktop.json", {})
    assert b.get("/api/snapshots?source=desktop") == refused
    q = f"source=desktop&snap={snap}"
    for path in ("/", "/data", "/data/projects/app.py"):
        assert b.get(f"/api/ls?{q}&path={path}") == refused, path
        assert b.get(f"/api/preview?{q}&path={path}") == refused, path
        assert b.get(f"/api/versions?source=desktop&path={path}") == refused, path
        status, payload, _ = b.call("GET", f"/api/file?{q}&path={path}", raw=True)
        assert (status, json.loads(payload)) == refused, path
        assert b.post("/api/restore-command", {"source": "desktop", "snap": snap, "path": path}) == refused, path


def test_an_enrolment_record_whose_root_is_not_valid_is_no_root_for_any_request(chain: Chain,
                                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """Review st3rr U5: an empty root in the enrolment record left the overview without a root while the history
    answered.  A root that validate_vault_root refuses is no root (common.source_root), for every request alike, before
    anything is queued; the last round's root does not stand in for it.  A record with no root in it still has the
    last round's (before the page added the computer)."""
    from vault_web import contract

    queued: list[str] = []
    to_queue = chain.web.gate.ROUTES[("POST", "/v1/requests")]
    monkeypatch.setitem(chain.web.gate.ROUTES, ("POST", "/v1/requests"),
                        lambda body: queued.append(body.get("kind")) or to_queue(body))
    b = chain.web.browser().login()
    (chain.projects / "app.py").write_text("v0\n")
    chain.round(0)
    snap = b.get("/api/snapshots?source=desktop")[1]["snapshots"][0]["name"]
    q = f"source=desktop&snap={snap}"
    no_root = contract.cvc.NO_ROOT_TEXT
    refused = (422, {"ok": False, "error": {"code": "host_refused", "message": no_root}})
    record = chain.web_dir / "sources" / "desktop.json"
    for bad in ("", "data", "/", "/data/", "/data/../etc", 5, None):
        write_json(record, {"root": bad, "host": "192.0.2.10", "port": 22})
        c = b.get("/api/overview")[1]["computers"][0]
        assert (c["roots"], c["state"], c["reason"]) == ([], "failed", no_root), bad
        assert b.get("/api/snapshots?source=desktop") == refused, bad
        for path in ("/", "/data", "/data/projects/app.py"):
            assert b.get(f"/api/ls?{q}&path={path}") == refused, (bad, path)
            assert b.get(f"/api/preview?{q}&path={path}") == refused, (bad, path)
            assert b.get(f"/api/versions?source=desktop&path={path}") == refused, (bad, path)
            status, payload, _ = b.call("GET", f"/api/file?{q}&path={path}", raw=True)
            assert (status, json.loads(payload)) == refused, (bad, path)
            assert b.post("/api/restore-command", {"source": "desktop", "snap": snap, "path": path}) == refused
        assert b.get("/api/live/ls?source=desktop&root=0&path=") == refused, bad
        assert b.get("/api/selection?source=desktop") == refused, bad
        assert _select(b, [("/data/projects", [])], 0, dry_run=True) == refused, bad
        assert _select(b, [("/data/projects", [])], 0) == refused, bad
        assert b.post("/api/backup-now", {"source": "desktop"}) == refused, bad
    assert queued == [] and not (chain.web_dir / "config" / "desktop.json").exists()
    write_json(record, {"host": "192.0.2.10", "port": 22})
    c = b.get("/api/overview")[1]["computers"][0]
    assert c["roots"] == ["/data"] and b.get("/api/snapshots?source=desktop")[0] == 200
    assert b.get(f"/api/ls?{q}&path=/data")[0] == 200


def test_selection_backup_now_and_states(chain: Chain) -> None:
    (chain.projects / "app.py").write_text("v0\n")
    (chain.p["remote_data"] / "notes").mkdir(exist_ok=True)
    (chain.p["remote_data"] / "notes" / "todo.md").write_text("n0\n")
    chain.round(0)
    snap_json_before = chain.p["snap_cfg"].read_bytes()
    b = chain.web.browser().login()
    cfg_path = chain.web_dir / "config" / "desktop.json"
    assert not cfg_path.exists(), "until the first change on the page the computer's own list keeps driving"
    assert b.post("/api/dirs", {"source": "desktop", "action": "remove", "dir": "/data/projects"})[0] == 404, \
        "the A page's directory list entry is gone: it bypassed the revision"
    start = b.get("/api/selection?source=desktop")[1]
    assert start == {"revision": 0, "applied_revision": None, "updated_at": None,
                     "selection": {"globals": start["selection"]["globals"], "units": []}}

    # A dry run saves nothing; then check a second folder on PVE; the computer's own list stays what it is.
    status, dry = _select(b, [("/data/notes", []), ("/data/projects", [])], 0, dry_run=True)
    assert status == 200 and (dry["revision"], dry["widens"]) == (None, True) and not cfg_path.exists()
    status, saved = _select(b, [("/data/notes", []), ("/data/projects", [])], 0)
    c = b.get("/api/overview")[1]["computers"][0]
    assert status == 200 and saved["revision"] == 1 and "applies_at" not in saved, "whether it applies: pending_revision"
    assert {k: c["selection"][k] for k in ("revision", "applied_revision", "pending_revision", "items", "pending_items")} == \
        {"revision": 1, "applied_revision": None, "pending_revision": 1, "items": 2, "pending_items": 1}, \
        "notes waits for its first size; projects keeps the one of the last round"

    # Exclude rules: global and per folder.
    status, saved = _select(b, [("/data/notes", ["drafts/"]), ("/data/projects", [])], 1, exclude=["*.log", "node_modules/"])
    assert (status, saved["revision"]) == (200, 2)
    cfg = read_json(cfg_path)
    assert cfg["globals"]["exclude"] == ["*.log", "node_modules/"] and cfg["units"][0]["exclude"] == ["drafts/"]
    got = b.get("/api/selection?source=desktop")[1]
    assert (got["revision"], got["selection"], got["updated_at"]) == (2, saved["selection"], cfg["updated_at"])
    assert _select(b, [("/data/notes", ["../x"])], 2)[1]["error"]["code"] == "invalid"
    assert _select(b, [("/data/notes", [])], 1)[0:2] == (409, {"ok": False, "error": {
        "code": "conflict", "message": "勾选已经在别处改过，请刷新后再保存"}})

    # Back up now: a request for the host, which keeps its own minimum interval.
    status, res = b.post("/api/backup-now", {"source": "desktop"})
    assert status == 200 and "PVE" in res["note"], res
    assert read_json(chain.web_dir / "request" / "desktop.json")["nonce"].startswith("web-")
    assert b.get("/api/overview")[1]["computers"][0]["backup_requested"] is True
    names = chain.round(1320)
    mirror = chain.mount / "data"
    assert (mirror / "notes" / "todo.md").read_text() == "n0\n" and len(names) == 2
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["state"], c["backup_requested"]) == ("ok", False)
    assert {k: c["selection"][k] for k in ("applied_revision", "pending_revision", "items", "pending_items")} == \
        {"applied_revision": 2, "pending_revision": None, "items": 2, "pending_items": 0}

    # Uncheck a folder: future syncs stop; what is already in the vault stays, snapshots included.  The last one stays.
    assert _select(b, [("/data/projects", [])], 2)[1]["revision"] == 3
    assert _select(b, [], 3)[1]["error"]["code"] == "last_unit"
    assert [u["path"] for u in b.get("/api/selection?source=desktop")[1]["selection"]["units"]] == ["/data/projects"]

    def history_states(snap: str, path: str) -> dict[str, str]:
        status, body = b.get(f"/api/ls?source=desktop&snap={snap}&path={path}")
        assert status == 200, body
        return {e["name"]: e["sync_state"] for e in body["entries"]}

    assert history_states(names[-1], "/data")["notes"] == "active", "a saved but not yet applied revision changes nothing"
    (chain.p["remote_data"] / "notes" / "todo.md").write_text("n1 must not be copied\n")
    after = chain.round(2640)
    # Design §4.4: what the applied selection no longer covers keeps its last version and shows as stopped.
    assert {k: v for k, v in history_states(after[-1], "/data").items() if k in ("notes", "projects")} == \
        {"notes": "stopped", "projects": "active"}
    assert history_states(after[-1], "/data/notes")["todo.md"] == "stopped"
    usage = b.get("/api/overview")[1]["computers"][0]["vault_usage"]
    assert usage["quota"] > 0 and 0 <= usage["percent"] < 80 and usage["stopped"] is False, usage
    assert set(names) <= set(after), "no snapshot was deleted by unchecking a folder"
    assert (mirror / "notes" / "todo.md").read_text() == "n0\n"
    assert all(s["name"] in after for s in b.get("/api/snapshots?source=desktop")[1]["snapshots"])
    old_file = f"/api/preview?source=desktop&snap={names[-1]}&path=/data/notes/todo.md"
    assert b.get(old_file)[1]["text"] == "n0\n", "history of an unchecked folder can still be browsed"

    # Failed and overdue.
    chain.round(3960)
    assert b.get("/api/overview")[1]["computers"][0]["state"] == "ok"
    chain.web.clock[0] += 3 * 86400
    b.login()
    c = b.get("/api/overview")[1]["computers"][0]
    assert c["state"] == "stale" and "超过" in c["reason"]
    status_path = chain.web_dir / "status" / "desktop.json"
    write_json(status_path, {**read_json(status_path), "settings_error": "PVE 上保存的目录设置无法读取"})
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["state"], c["reason"]) == ("failed", "PVE 上保存的目录设置无法读取")
    good = read_json(status_path)
    v3 = {**good["report"], "schema_version": 3, "host_seq": 9, "triggered_by_nonce": None,
          "unreachable_since_last_report": {"count": 0, "first": None, "last": None},
          "effective_config": {**good["report"]["effective_config"], "keep_all_days": 7, "keep_daily_days": 30}}
    write_json(status_path, {**good, "settings_error": None, "report": v3})
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["state"], c["reason"]) == ("failed", "备份记录无法读取：报告版本是 3，页面只认版本 4"
                                         "（PVE 上的程序版本不一致，请重新运行安装）"), "a record of another version is never read"
    assert c["last_backup"] is None and c["every_minutes"] == 20, "nothing is taken from it (the interval is the status's)"
    listed = b.get("/api/snapshots?source=desktop")[1]["snapshots"]
    assert listed and {(s["time"], s["complete"]) for s in listed} == {(None, None)}, "the times on disk, none of its"
    # Offline: the last round could not reach it; last_seen stays the last round that did.
    write_json(status_path, {**good, "settings_error": None, "last_round": {"at": _iso(T0 + 5280), "outcome": "unreachable"}})
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["online"], c["state"], c["last_seen"]) == (False, "offline", good["last_seen"]) and good["last_seen"] == _iso(T0 + 3960)
    # Review N5: a saved selection that no longer fits (here no units, written by hand) keeps its revision: the page
    # says why, starts from no units, and a save from that revision replaces it.
    write_json(status_path, good)
    saved_doc = read_json(cfg_path)
    write_json(cfg_path, {**saved_doc, "units": []})
    c = b.get("/api/overview")[1]["computers"][0]
    assert c["state"] == "failed" and c["reason"].startswith("PVE 上保存的勾选在这台电脑上用不了"), c["reason"]
    got = b.get("/api/selection?source=desktop")[1]
    assert (got["revision"], got["selection"]["units"]) == (saved_doc["revision"], [])
    assert b.post("/api/backup-now", {"source": "desktop"})[1]["error"] == {"code": "host_refused", "message": c["reason"]}
    assert _select(b, [("/data/projects", [])], got["revision"])[1]["revision"] == got["revision"] + 1
    assert not b.get("/api/overview")[1]["computers"][0]["reason"].startswith("PVE 上保存的勾选在这台电脑上用不了")
    # Review N2: a status or a saved selection the host cannot read is said, never taken for "nothing yet".
    status_path.write_text("{")
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["state"], c["reason"]) == ("failed", "PVE 上这台电脑的状态文件读不了，详情见 PVE 日志")
    write_json(status_path, good)
    cfg_path.write_text("[]")
    c = b.get("/api/overview")[1]["computers"][0]
    assert c["state"] == "failed" and "保存的勾选读不了" in c["reason"]
    assert b.get("/api/selection?source=desktop")[1]["error"] == {"code": "host_refused", "message": c["reason"]}
    assert _select(b, [("/data/projects", [])], 4)[1]["error"]["code"] == "host_refused", "and never overwritten"
    assert cfg_path.read_text() == "[]"
    assert chain.p["snap_cfg"].read_bytes() == snap_json_before, "nothing the page did touched the host's retention settings"


def test_a_save_the_host_has_not_finished_is_answered_with_its_id_and_its_result_can_be_asked(
        chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    """Decision of 2026-12-14 (a refused save must reach the page): a real save the host did not answer in time is in
    its queue, so it may still be saved or refused.  The page gets 202 with the id of the submission and asks
    GET /api/selection/result: 200 is what became of it (pending, saved, refused, unknown); any other status only
    means the question could not be answered.  A dry run saves nothing: one that was not finished is just a failure."""
    from vault_web import service
    from vault_web.gate import GateError

    (chain.projects / "app.py").write_text("v0\n")
    chain.round(0)
    b = chain.web.browser().login()
    # The host handles its queue in the order of the ids, and an id starts with the second it was made in.  A request
    # sent after one that is still waiting comes a whole wait later (20 seconds outside this test): the wait here has
    # to stay over one second, or the dry run and the save after it could be handled the other way round.
    monkeypatch.setattr(service, "RESULT_WAIT_SECONDS", 1.1)
    queue, cfg_path = chain.web_dir / "queue", chain.web_dir / "config" / "desktop.json"

    def result(request_id: str) -> tuple[int, Any]:
        return b.get(f"/api/selection/result?id={request_id}")

    def host_catches_up() -> None:
        chain.web.pump_on = True
        deadline = time.monotonic() + 10
        while any(queue.glob("*.json")) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not any(queue.glob("*.json"))
        chain.web.pump_on = False

    chain.web.pump_on = False  # the host is busy: nothing in the queue is handled
    status, dry = _select(b, [("/data/projects", [])], 0, dry_run=True)
    assert (status, dry) == (502, {"ok": False, "error": {"code": "host_unavailable", "message": "PVE 没有及时完成试算，请稍后再保存"}})
    dry_id = next(queue.glob("*.json")).stem
    status, pending = _select(b, [("/data/projects", [])], 0)
    assert status == 202 and pending["error"]["code"] == "accepted_pending" and not cfg_path.exists()
    first = pending["request_id"]
    assert (queue / f"{first}.json").exists()
    assert result(first) == (200, {"state": "pending", "saved": None, "refused": None})
    host_catches_up()
    status, answer = result(first)
    assert (status, answer["state"], answer["refused"]) == (200, "saved", None)
    got = b.get("/api/selection?source=desktop")[1]
    assert (answer["saved"]["revision"], answer["saved"]["selection"]) == (1, got["selection"]) and got["revision"] == 1
    assert answer["saved"]["widens"] is True, "the answer the save itself would have given"

    # A save from a revision that has moved on, also not answered in time: the host refuses it once it gets to it.
    status, pending = _select(b, [("/data/projects", ["tmp/"])], 0)
    second = pending["request_id"]
    assert status == 202 and second != first and result(second)[1]["state"] == "pending"
    host_catches_up()
    assert result(second) == (200, {"state": "refused", "saved": None, "refused": {
        "code": "conflict", "message": "勾选已经在别处改过，请刷新后再保存"}})
    assert read_json(cfg_path)["revision"] == 1 and result(first)[1]["state"] == "saved", "asking changes nothing"

    # Ids the host holds nothing for, or that are no real save (a dry run, a backup request), and what is no id at all.
    chain.web.pump_on = True
    assert b.post("/api/backup-now", {"source": "desktop"})[0] == 200
    backup_id = max(p.stem for p in (chain.web_dir / "result").glob("*.json") if p.stem not in (dry_id, first, second))
    for request_id in (dry_id, backup_id, "1700000000-0123456789abcdef"):
        assert result(request_id) == (200, {"state": "unknown", "saved": None, "refused": None}), request_id
    assert b.get("/api/selection/result?id=../config/desktop")[0] == 422 and b.get("/api/selection/result")[0] == 422

    # Once queued, a save is never called failed because its result could not be asked for: still 202 with the id;
    # and the question itself failing is an error, never an answer about the submission.
    gate = chain.web.httpd.app.service.gate
    ask = gate.get

    def no_results(route: str, /, **params: Any) -> dict[str, Any]:
        if route == "/v1/result":
            raise GateError(503, "连不上 PVE 宿主机上的只读接口")
        return ask(route, **params)

    monkeypatch.setattr(gate, "get", no_results)
    status, pending = _select(b, [("/data/projects", ["tmp/"])], 1)
    assert status == 202 and pending["error"]["code"] == "accepted_pending"
    assert result(pending["request_id"])[0:2] == (502, {"ok": False, "error": {
        "code": "host_unavailable", "message": "连不上 PVE 宿主机上的只读接口"}})
    assert _select(b, [("/data/projects", [])], 1, dry_run=True)[0] == 502
    monkeypatch.setattr(gate, "get", ask)
    host_catches_up()
    assert result(pending["request_id"])[1]["saved"]["revision"] == 2 and read_json(cfg_path)["revision"] == 2


def _big(pad: int) -> dict[str, Any]:
    """Six units of 200 rules (about 60 KB to send, well over the host's 64 KiB once saved with indentation), and
    `pad` more ASCII characters on the rules: each one makes every form of the request one byte longer."""
    units = []
    for u in range(6):
        rules = [f"{i:03d}" + "x" * 43 for i in range(200)]
        for i in range(200):
            take = min(100, pad)
            rules[i], pad = rules[i] + "k" * take, pad - take
        units.append({"path": f"/data/u{u}", "include": None, "exclude": rules})
    assert pad == 0
    return {"globals": {"exclude": [], "keep_env": True, "respect_gitignore": True}, "units": units}


def test_a_selection_too_large_to_send_is_selection_too_large_for_a_dry_run_and_a_save_alike(chain: Chain) -> None:
    """Coordinator ruling after review 2rr: a dry run is longer than its save by `"dry_run": true` on the page's request
    (and one byte shorter on the gate's, `true` against `false`).  Where either crosses the page service's limit or
    the gate's, one of the two used to be refused as request_too_large and the other judged by intake as
    selection_too_large.  Every too-large selection request is selection_too_large (413), wherever it is stopped."""
    from vault_web import server

    (chain.projects / "app.py").write_text("v0\n")
    chain.round(0)
    b = chain.web.browser().login()
    cfg_path = chain.web_dir / "config" / "desktop.json"
    gate = chain.web.httpd.app.service.gate
    sent: list[int] = []
    real_json = gate._json
    gate._json = lambda method, path, params=None, body=None: (
        sent.append(len(body)) if path == "/v1/requests" else None, real_json(method, path, params, body))[1]
    gate_limit = load_script_module(GATE_PATH, "code_vault_gate_limit").MAX_REQUEST_BYTES

    def body(pad: int, dry: bool) -> dict[str, Any]:
        return {"source": "desktop", "base_revision": 0, "selection": _big(pad), **({"dry_run": True} if dry else {})}

    def page_size(pad: int, dry: bool) -> int:
        return len(json.dumps(body(pad, dry)).encode())          # what Browser.call sends

    def gate_size(pad: int, dry: bool) -> int:
        sent.clear()
        b.post("/api/selection", body(pad, dry))
        assert len(sent) == 1, "it was sent to the gate"
        return sent[0]

    # Small enough for both limits: intake judges both, by the saved form.
    assert page_size(0, True) < server.MAX_BODY and gate_size(0, False) < gate_limit
    to_gate = {dry: gate_size(0, dry) - page_size(0, dry) for dry in (True, False)}
    page_pad = server.MAX_BODY - page_size(0, False)               # the save just fits the page service, the dry run not
    gate_pad = gate_limit - (page_size(0, True) + to_gate[True])   # the dry run just fits the gate, the save not
    assert page_size(page_pad, False) == server.MAX_BODY < page_size(page_pad, True)
    assert page_size(gate_pad, True) + to_gate[True] == gate_limit < page_size(gate_pad, False) + to_gate[False]
    for pad in (0, gate_pad, page_pad):
        answers = []
        for dry in (True, False):
            status, res = b.post("/api/selection", body(pad, dry))
            answers.append((status, res["error"]["code"]))
            assert not cfg_path.exists(), (pad, dry)
        assert answers == [(413, "selection_too_large")] * 2, (pad, answers)


def test_a_computer_a_round_cannot_reach_is_offline_since_the_last_round_that_did(chain: Chain) -> None:
    """Overview online and last_seen from real rounds: every round asks the computer first, so a round that reached
    it (synced, partial, empty, or not due) is when it was last seen; one that could not leaves that as it was."""
    from vault_web import service

    (chain.projects / "app.py").write_text("v0\n")
    chain.round(0)
    b = chain.web.browser().login()
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["online"], c["state"], c["last_seen"]) == (True, "ok", _iso(T0))
    chain.round(1320, env={"TEST_HOST_OVERRIDES_JSON": json.dumps({"desktop": {"unreachable": "Connection timed out"}})})
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["online"], c["state"], c["reason"], c["last_seen"]) == (False, "offline", service.OFFLINE_TEXT, _iso(T0))
    chain.round(2640)
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["online"], c["state"], c["last_seen"]) == (True, "ok", _iso(T0 + 2640))


def test_back_online_with_a_selection_that_no_longer_fits_is_online_and_failed_and_mended_on_the_page(
        chain: Chain) -> None:
    """Review st3 B3: whether a round reached the computer and whether it backed up are told apart.  A computer that
    comes back while its saved selection no longer fits answers the round (with its config, as the cache shows) and
    the round fails on the selection: it is online and failed with the reason, not still offline, so the page lets
    it be checked again; the applied revision stays until a round runs with the new one."""
    from vault_web import service

    (chain.projects / "app.py").write_text("v0\n")
    (chain.p["remote_data"] / "notes").mkdir(exist_ok=True)
    (chain.p["remote_data"] / "notes" / "todo.md").write_text("n0\n")
    chain.round(0)                                                   # the computer's own folders; the root is known
    b = chain.web.browser().login()
    assert _select(b, [("/data/projects", [])], 0)[0] == 200
    chain.round(1320)
    status_path = chain.web_dir / "status" / "desktop.json"
    assert read_json(status_path)["applied_revision"] == 1
    chain.round(2640, env={"TEST_HOST_OVERRIDES_JSON": json.dumps({"desktop": {"unreachable": "Connection timed out"}})})
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["online"], c["state"]) == (False, "offline")
    cfg_path = chain.web_dir / "config" / "desktop.json"
    write_json(cfg_path, {**read_json(cfg_path), "revision": 2, "units": []})   # saved, and no round can use it
    chain.round(3960, expect_rc=1)
    status = read_json(status_path)
    assert (status["last_round"]["outcome"], status["report"]["status"], status["applied_revision"]) == ("failed", "failed", 1)
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["online"], c["state"], c["last_seen"]) == (True, "failed", _iso(T0 + 3960)), "back online, and failed"
    assert c["reason"].startswith(service.UNUSABLE_TEXT.split("（")[0])
    assert (c["selection"]["revision"], c["selection"]["applied_revision"], c["selection"]["pending_revision"]) == \
        (2, 1, None), "a revision no round can use is not waiting to apply"
    assert c["every_minutes"] == 20, "the interval it ran with"
    assert b.get("/api/selection?source=desktop")[1]["revision"] == 2
    status_code, saved = _select(b, [("/data/notes", []), ("/data/projects", [])], 2)
    assert (status_code, saved["revision"], saved["widens"]) == (200, 3, True), "checked again on the page while online"
    chain.round(5280)
    status = read_json(status_path)
    assert (status["report"]["status"], status["applied_revision"]) == ("backed_up", 3)
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["online"], c["state"], c["selection"]["pending_revision"]) == (True, "ok", None)
    assert (chain.mount / "data" / "notes" / "todo.md").read_text() == "n0\n"


def test_each_round_that_ran_says_how_it_ended_and_last_seen_follows_only_the_computers_own_config(chain: Chain) -> None:
    """Review st3r T3, T4 (st3 B3), with real rounds.  A round that ran the container publishes how it ended, so the
    page's online/offline and failed are this round's: a valid failed report is never hidden behind "nothing ticked
    yet" (a computer that just joined and refuses the container is failed), and a round with no valid result is
    failed now, not still offline; a round that did not run (throttled) says nothing.  last_seen moves only with a
    round that ran with the config the computer sent (common.round_reached): one on the cached config does not,
    whether it then synced, was not due or failed; whether it was a backup is decided as before."""
    from vault_web import contract

    status_path = chain.web_dir / "status" / "desktop.json"
    cfg_path = chain.web_dir / "config" / "desktop.json"
    write_json(chain.web_dir / "sources" / "desktop.json", {"root": "/data", "host": "192.0.2.10", "port": 22})
    write_json(cfg_path, {"schema": 1, "dirs": [], "exclude": [], "dir_excludes": {}, "updated_at": _iso(T0)})  # as joined
    (chain.projects / "app.py").write_text("v0\n")
    b = chain.web.browser().login()
    bad_config = {"raw_config_json": json.dumps({      # its own config, but not valid (every_minutes): the cache is used
        "source_name": "desktop", "dirs": ["/data/projects"], "exclude": [], "dir_excludes": {}, "keep_env": True,
        "respect_gitignore": True, "every_minutes": 5})}

    def round_(at: int, expect_rc: int = 0, host: dict[str, Any] | None = None,
               pct: dict[str, Any] | None = None) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        env = {"TEST_HOST_OVERRIDES_JSON": json.dumps({"desktop": host})} if host else {}
        env.update({"TEST_PCT_FAULTS_JSON": json.dumps({"desktop": pct})} if pct else {})
        chain.round(at, env=env, expect_rc=expect_rc)
        status = read_json(status_path)
        return status["last_round"], status["report"], b.get("/api/overview")[1]["computers"][0]

    last, rep, c = round_(0, 1, host={"auth_fail": "Permission denied (publickey)."})
    assert (last, rep["status"], c["online"], c["state"], c["last_seen"]) == (
        {"at": _iso(T0), "outcome": "failed"}, "failed", True, "failed", None), "joined, refused: failed, not empty"
    assert "最近一次备份失败" in c["reason"]
    last, rep, c = round_(1320)
    assert (last["outcome"], c["state"], c["reason"], c["last_seen"]) == (
        "empty", "empty", contract.ERRORS["nothing_selected"][1], _iso(T0 + 1320)), "nothing ticked, with its own config"
    assert _select(b, [("/data/projects", [])], 0)[0] == 200
    last, rep, c = round_(2640)
    assert (last["outcome"], rep["status"], c["state"], c["last_seen"]) == ("synced", "backed_up", "ok", _iso(T0 + 2640))
    last, _rep, _c = round_(2940)                                    # 5 minutes after a snapshot: throttled, not run
    assert last == {"at": _iso(T0 + 2640), "outcome": "synced"}, "a round that did not run says nothing"

    last, rep, c = round_(3540, host=bad_config)                     # on the cached config, not due
    assert last == {"at": _iso(T0 + 3540), "outcome": "skipped_not_due"}
    assert c["last_seen"] == _iso(T0 + 2640), "not due on the cached config: not seen"
    last, rep, c = round_(3960, host=bad_config)                     # on the cached config, due: backed up as before
    assert (last["outcome"], rep["status"], rep["effective_config"]["using_fallback_config"]) == ("synced", "backed_up", True)
    assert c["last_seen"] == _iso(T0 + 2640), "synced on the cached config: not seen"

    last, rep, c = round_(5280, host={"unreachable": "Connection timed out"})
    assert (last["outcome"], c["online"], c["state"]) == ("unreachable", False, "offline")
    last, rep, c = round_(6600, 1, pct={"raw_stdout": "", "sync_rc": 1})    # ran, no valid result
    assert (last, rep["status"], c["online"], c["state"], c["last_seen"]) == (
        {"at": _iso(T0 + 6600), "outcome": "failed"}, "failed", True, "failed", _iso(T0 + 2640)), "failed now, not offline"

    write_json(cfg_path, {**read_json(cfg_path), "revision": 2, "units": []})   # saved, and no round can use it
    last, rep, c = round_(7920, 1, host=bad_config)                  # on the cached config, failed
    assert (last["outcome"], rep["status"], rep["effective_config"]["using_fallback_config"]) == ("failed", "failed", True)
    assert (c["state"], c["last_seen"]) == ("failed", _iso(T0 + 2640)), "failed on the cached config: not seen"
    last, rep, c = round_(9240, 1)                                   # its own config, then failed on the selection
    assert (last["outcome"], c["state"], c["last_seen"]) == ("failed", "failed", _iso(T0 + 9240))


def test_a_failed_record_without_the_computers_settings_shows_no_interval_and_keeps_the_contract(chain: Chain) -> None:
    """Review st3 B2: a round record has every_minutes null when the round got no config (the container failed before
    it said anything), and that record is valid.  The overview built from it keeps the contract (Browser.call checks
    every answer): the interval is null, not a guess; a later round with settings shows it again."""
    write_json(chain.web_dir / "sources" / "desktop.json", {"root": "/data", "host": "192.0.2.10", "port": 22})
    (chain.projects / "app.py").write_text("v0\n")
    b = chain.web.browser().login()
    assert _select(b, [("/data/projects", [])], 0)[0] == 200
    crash = {"TEST_PCT_FAULTS_JSON": json.dumps({"desktop": {"raw_stdout": "", "sync_rc": 1}})}
    chain.round(0, env=crash, expect_rc=1)
    report = read_json(chain.web_dir / "status" / "desktop.json")["report"]
    assert (report["status"], report["effective_config"]["every_minutes"]) == ("failed", None)
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["state"], c["every_minutes"], c["last_backup"]) == ("failed", None, None)
    chain.round(1320)
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["state"], c["every_minutes"]) == ("ok", 20)


def test_a_saved_document_that_is_not_a_selection_is_failed_on_the_overview_and_never_overwritten(chain: Chain) -> None:
    """Review st3 B5 and N2: a config file that reads as JSON but is no selection intake writes (an unknown schema,
    no valid revision, an empty object) cannot be told, so reading and saving are refused and the file stays; the
    overview says so (failed, the same reason) instead of showing the last good round with revision 0.  A request
    file that cannot be read is said as well, not taken for no request."""
    from vault_web import service

    (chain.projects / "app.py").write_text("v0\n")
    chain.round(0)
    b = chain.web.browser().login()
    assert _select(b, [("/data/projects", [])], 0)[0] == 200
    chain.round(1320)
    assert b.get("/api/overview")[1]["computers"][0]["state"] == "ok"
    cfg_path = chain.web_dir / "config" / "desktop.json"
    saved = read_json(cfg_path)
    refused = (422, {"ok": False, "error": {"code": "host_refused", "message": service.UNREADABLE_TEXT["config"]}})
    for bad in ({**saved, "schema": 77}, {**saved, "revision": None}, {}):
        write_json(cfg_path, bad)
        c = b.get("/api/overview")[1]["computers"][0]
        assert (c["state"], c["reason"], c["selection"]["pending_revision"]) == \
            ("failed", service.UNREADABLE_TEXT["config"], None), bad
        assert b.get("/api/selection?source=desktop") == refused, bad
        assert _select(b, [("/data/projects", [])], 1)[0] == 422 and read_json(cfg_path) == bad, "never overwritten"
    write_json(cfg_path, saved)
    assert b.get("/api/overview")[1]["computers"][0]["state"] == "ok"
    write_json(chain.web_dir / "request" / "desktop.json", [])
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["state"], c["reason"], c["backup_requested"]) == ("failed", service.UNREADABLE_TEXT["request"], False)


# ---------------------------------------------------------------------------
# Adding a computer
# ---------------------------------------------------------------------------

@pytest.fixture
def joiner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    host = Host(tmp_path, monkeypatch)
    web = Web(tmp_path, monkeypatch, host.web, host.intake, T0)
    yield host, web
    web.close()


def JOIN_PAGE_BODY(name: str, root: str, host: str | None = None, port: int = 22) -> dict[str, Any]:  # noqa: N802
    """What the page posts to start adding a computer (web/pve/app.js; contract.JOIN_START_BODY)."""
    return {"name": name, "root": root, "host": host, "port": port}


def _pc(web: Web, code: str, action: str, body: Any = None, raw: bool = False) -> tuple[int, Any]:
    return Browser(web.port).call("POST" if body is not None else "GET", f"/j/{code}/{action}", body, raw=raw,
                                  headers={"X-Requested-With": None})[:2]


def test_join_code_is_single_use_bound_to_one_computer_and_confirmed_first(joiner: tuple[Host, Web]) -> None:
    from vault_web import server

    host, web = joiner
    b = web.browser().login()
    for bad in ({"name": "Lap Top", "root": "/home/alice"}, {"name": "laptop", "root": "home"}, {"name": "laptop", "root": "/"},
                {"name": "laptop", "root": "/home/a b"}, {"name": "laptop", "root": "/home/alice", "host": "evil.example"},
                {"name": "laptop", "root": "/home/alice", "port": 0}):
        status, body = b.post("/api/join", {"host": None, "port": 22, **bad})
        assert (status, body["error"]["code"]) == (422, "invalid"), bad
    for partial in ({"name": "laptop", "root": "/home/alice"}, {**JOIN_PAGE_BODY("laptop", "/home/alice"), "extra": 1}):
        assert b.post("/api/join", partial)[1]["error"]["code"] == "invalid", "only what the page sends (the contract)"
    status, join = b.post("/api/join", JOIN_PAGE_BODY("laptop", "/home/alice"))
    assert status == 200 and join["state"] == "new" and join["expires"] == int(T0 + 24 * 3600)
    code = join["code"]
    assert join["uninstall"] == "sudo python3 /usr/local/lib/snapshot-ui/vault-uninstall.py"

    # The command pins the script's hash; the script pins the bundle's hash; no secret is in either.
    status, script = _pc(web, code, "install.py", raw=True)
    digest = hashlib.sha256(script).hexdigest()
    assert join["command"] == (f"curl -fsS '{web.base}/j/{code}/install.py' -o /tmp/vault-join.py && "
                               f"echo '{digest}  /tmp/vault-join.py' | sha256sum -c - && sudo python3 /tmp/vault-join.py")
    bundle = _pc(web, code, "bundle.tar", raw=True)[1]
    assert hashlib.sha256(bundle).hexdigest() in script.decode() and bundle == server.build_bundle()
    assert b"PRIVATE KEY" not in script + bundle and b"pull_key" not in script
    compile(script, "vault-join.py", "exec")
    assert _pc(web, "x" * 32, "install.py", raw=True)[0] == 410 and _pc(web, code, "secrets", raw=True)[0] == 404

    # The computer reports in with its host keys; the page shows the fingerprints for the user to compare.
    # /j/ keeps A's error body (join.py on the computer reads only its text); the status is the error code's.
    assert _pc(web, code, "hello", {"host_keys": ["ssh-ed25519 not base64!"]}) == (422, {"ok": False, "error": "主机公钥格式不对"})
    status, hello = _pc(web, code, "hello", {"host_keys": [HOST_KEY], "has_zfs": True, "hostname": "laptop"})
    assert status == 200 and hello["state"] == "confirm" and hello["fingerprints"][0].startswith("SHA256:")
    view = b.get(f"/api/join?code={code}")[1]
    assert view["state"] == "hello" and view["fingerprints"] == hello["fingerprints"] and view["host"] == "127.0.0.1"
    assert view["has_zfs"] is True
    # A second computer (or someone on the LAN who saw the command) cannot use the same code.
    status, res = _pc(web, code, "hello", {"host_keys": [OTHER_KEY]})
    assert status == 409 and "另一台电脑" in res["error"]
    assert _pc(web, code, "wait")[1] == {"state": "confirm"}
    assert _pc(web, code, "done", {})[0] == 410
    # Nothing has reached the host yet: no request, no dataset, no container change.
    assert os.listdir(host.web / "queue") == [] and not (host.web / "sources" / "laptop.json").exists()
    assert [c for c in host.fake()["zfs_calls"] if c[0] == "create"] == []

    # Only a logged-in user can confirm; the computer's own code cannot.
    assert web.browser().post("/api/join/confirm", {"code": code})[0] == 401
    status, view = b.post("/api/join/confirm", {"code": code})
    assert status == 200 and view["state"] in ("queued", "ready")
    deadline = time.time() + 20
    while _pc(web, code, "wait")[1]["state"] != "ready":
        assert time.time() < deadline
        time.sleep(0.05)
    ready = _pc(web, code, "wait")[1]
    assert ready["pull_pub"].startswith("ssh-ed25519 PPPP") and ready["report_pub"].startswith("ssh-ed25519 RRRR")
    assert ready["ct_ip"] == "192.168.1.50" and ready["root"] == "/home/alice" and ready["name"] == "laptop"
    assert set(ready) == {"state", "pull_pub", "report_pub", "ct_ip", "root", "name", "adopted"}, "public keys only"
    assert host.fake()["known_hosts"]["laptop"] == f"127.0.0.1 {HOST_KEY}\n"
    assert _pc(web, code, "done", {"steps": {"zfs": "yes"}})[1] == {"state": "done"}
    assert b.get(f"/api/join?code={code}")[1]["state"] == "done"
    # Used up: running the command again only checks the computer; the code cannot enrol anything else.
    assert _pc(web, code, "hello", {"host_keys": [OTHER_KEY]})[1] == {"state": "used"}
    assert _pc(web, code, "wait")[1] == {"state": "done"} and _pc(web, code, "done", {})[0] == 410
    computers = b.get("/api/overview")[1]["computers"]
    assert sorted(c["name"] for c in computers) == ["desktop", "laptop"]
    laptop = [c for c in computers if c["name"] == "laptop"][0]
    assert (laptop["state"], laptop["roots"], laptop["online"], laptop["last_seen"]) == \
        ("empty", ["/home/alice"], True, None)
    got = b.get("/api/selection?source=laptop")[1]
    assert (got["revision"], got["selection"]["units"], got["updated_at"]) == (0, [], None), "nothing picked yet"

    # 24 hours, and cancel.
    code2 = b.post("/api/join", JOIN_PAGE_BODY("tablet", "/home/bob", "192.168.1.77"))[1]["code"]
    web.clock[0] += 24 * 3600 + 1
    b.login()
    assert _pc(web, code2, "hello", {"host_keys": [HOST_KEY]})[0] == 410
    assert _pc(web, code2, "install.py", raw=True)[0] == 410
    assert b.post("/api/join/confirm", {"code": code2})[0] == 410
    assert b.get(f"/api/join?code={code2}")[1]["state"] == "expired"
    code3 = b.post("/api/join", JOIN_PAGE_BODY("tablet", "/home/bob"))[1]["code"]
    assert b.post("/api/join/cancel", {"code": code3})[1] == {"ok": True}
    assert _pc(web, code3, "hello", {"host_keys": [HOST_KEY]})[1] == {"state": "used"}
    assert "tablet" not in read_json(host.snap_json)["sources"]


def test_join_host_key_changed_requires_second_confirm_and_reaches_ready(joiner: tuple[Host, Web]) -> None:
    """Blocker 2 + single-authority known_hosts: rejoining a registered name with a different host key first returns
    host_key_changed + real old fingerprints without modifying known_hosts; the page stays in hello and the PC keeps
    waiting.  A second confirm with replace_host_key=True issues a fresh join_id (never stalling on the old result),
    replaces known_hosts, updates sync.json host/port + browse copies, and reaches ready/done."""
    from vault_web.common import cvc

    host, web = joiner
    b = web.browser().login()
    join = b.post("/api/join", JOIN_PAGE_BODY("desktop", "/data", "192.168.1.10"))[1]
    code = join["code"]
    assert _pc(web, code, "hello", {"host_keys": [OTHER_KEY]})[0] == 200
    view = b.get(f"/api/join?code={code}")[1]
    assert view["state"] == "hello" and view["already_registered"] is True
    assert view["host_key_changed"] is False and view["old_fingerprints"] == []
    # Cannot send replace_host_key before host_key_changed has been reported by intake.
    assert b.post("/api/join/confirm", {"code": code, "replace_host_key": True})[0] == 422

    # 1st confirm: intake detects host key mismatch against container known_hosts.
    assert b.post("/api/join/confirm", {"code": code})[0] == 200
    first_join_id = web.store.join(code)["join_id"]
    deadline = time.time() + 20
    while True:
        view = b.get(f"/api/join?code={code}")[1]
        if view["state"] == "hello" and view["host_key_changed"]:
            break
        assert time.time() < deadline, view
        time.sleep(0.05)
    assert view["old_fingerprints"] == [cvc.host_key_fingerprint(HOST_KEY)]
    assert view["fingerprints"] == [cvc.host_key_fingerprint(OTHER_KEY)]
    assert _pc(web, code, "wait")[1] == {"state": "confirm"}, "PC keeps waiting while user compares old/new fingerprints"
    assert host.fake()["known_hosts"]["desktop"] == f"192.168.1.10 {HOST_KEY}\n", "known_hosts untouched before 2nd confirm"
    # Confirming again without explicit replace_host_key=True is refused.
    status_no_flag, body_no_flag = b.post("/api/join/confirm", {"code": code})
    assert (status_no_flag, body_no_flag["error"]["code"]) == (409, "conflict")

    # 2nd confirm with replace_host_key=True: fresh join_id avoids reading the stale host_key_changed file.
    status2, view2 = b.post("/api/join/confirm", {"code": code, "replace_host_key": True})
    assert status2 == 200 and view2["state"] in ("queued", "ready")
    assert web.store.join(code)["join_id"] != first_join_id
    assert view2["host_key_changed"] is False and view2["old_fingerprints"] == []
    deadline = time.time() + 20
    while (wait := _pc(web, code, "wait")[1])["state"] != "ready":
        assert wait["state"] != "failed", wait
        assert time.time() < deadline, wait
        time.sleep(0.05)
    assert wait["adopted"] is True and wait["pull_pub"] == "ssh-ed25519 " + "p" * 68
    assert wait["report_pub"] == "ssh-ed25519 " + "r" * 68 and wait["root"] == "/data"
    assert host.fake()["known_hosts"]["desktop"] == f"192.168.1.10 {OTHER_KEY}\n"
    assert host.fake()["browse"]["desktop"] == "ok"
    src_rec = read_json(host.web / "sources" / "desktop.json")
    assert "host_key_replaced_at" in src_rec and "host_fingerprints" not in src_rec
    assert _pc(web, code, "done", {"steps": {"zfs": "yes"}})[1] == {"state": "done"}
    assert b.get(f"/api/join?code={code}")[1]["state"] == "done"

    # Empty known_hosts also allows replacement (gated on host_key_changed is True, not bool(old_fingerprints)).
    st = host.fake()
    st["known_hosts"]["desktop"] = ""
    write_json(host.state, st)
    code2 = b.post("/api/join", JOIN_PAGE_BODY("desktop", "/data", "192.168.1.10"))[1]["code"]
    assert _pc(web, code2, "hello", {"host_keys": [HOST_KEY]})[0] == 200
    assert b.post("/api/join/confirm", {"code": code2})[0] == 200
    deadline = time.time() + 20
    while True:
        v = b.get(f"/api/join?code={code2}")[1]
        if v["state"] == "hello" and v["host_key_changed"]:
            break
        assert time.time() < deadline, v
        time.sleep(0.05)
    assert v["old_fingerprints"] == []
    assert b.post("/api/join/confirm", {"code": code2, "replace_host_key": True})[0] == 200
    deadline = time.time() + 20
    while (w2 := _pc(web, code2, "wait")[1])["state"] != "ready":
        assert w2["state"] != "failed", w2
        assert time.time() < deadline, w2
        time.sleep(0.05)
    assert host.fake()["known_hosts"]["desktop"] == f"192.168.1.10 {HOST_KEY}\n"


# ---------------------------------------------------------------------------
# The one command on the computer, and its uninstall
# ---------------------------------------------------------------------------

def _run_script(script: Path, prefix: Path, zfs: bool, *args: str) -> subprocess.CompletedProcess[str]:
    env = {"PATH": os.environ["PATH"], "CODE_VAULT_JOIN_PREFIX": str(prefix), "CODE_VAULT_JOIN_POLL": "0.05",
           "CODE_VAULT_JOIN_FAKE_ZFS": "1" if zfs else "0", "SUDO_USER": "alice"}
    return subprocess.run([sys.executable, "-B", str(script), *args], env=env, capture_output=True, text=True, check=False, timeout=60)


@pytest.mark.parametrize("zfs", [True, False])
def test_one_command_on_the_computer_is_repeatable_and_can_be_undone(joiner: tuple[Host, Web], tmp_path: Path, zfs: bool) -> None:
    host, web = joiner
    b = web.browser().login()
    pc = tmp_path / "pc"
    (pc / "etc" / "ssh").mkdir(parents=True)
    (pc / "etc" / "ssh" / "ssh_host_ed25519_key.pub").write_text(HOST_KEY + " root@laptop\n")
    (pc / "home" / "alice").mkdir(parents=True)
    (pc / "root" / ".ssh").mkdir(parents=True)
    mine = 'ssh-ed25519 ' + "M" * 68 + " alice@phone\n"
    (pc / "root" / ".ssh" / "authorized_keys").write_text(mine)
    (pc / "usr" / "local" / "sbin").mkdir(parents=True)
    (pc / "usr" / "local" / "sbin" / "zfs-vault-agent").write_text("#!/bin/sh\n# an older agent\n")
    code = b.post("/api/join", JOIN_PAGE_BODY("laptop", "/home/alice"))[1]["code"]
    script = tmp_path / "vault-join.py"
    script.write_bytes(_pc(web, code, "install.py", raw=True)[1])

    def confirm_when_asked() -> None:
        deadline = time.time() + 30
        while time.time() < deadline:
            if web.store.join(code)["state"] == "hello":
                b.post("/api/join/confirm", {"code": code})
                return
            time.sleep(0.05)

    threading.Thread(target=confirm_when_asked, daemon=True).start()
    first = _run_script(script, pc, zfs)
    assert first.returncode == 0, first.stdout + first.stderr
    assert ("有 ZFS：安装本机快照" in first.stdout) is zfs and ("没有 ZFS：只加入保险库" in first.stdout) is not zfs
    assert "SHA256:" in first.stdout and "已加入保险库" in first.stdout
    sbin = pc / "usr" / "local" / "sbin"
    installed = {p.name for p in sbin.iterdir()}
    expected = {"zfs-vault-agent", "zfs-vault-agent.before-vault-join", "code_vault_common.py", "code-vault-restore"}
    assert installed == expected | ({"zfs-autosnap", "zfs-autosnap-admin"} if zfs else set())
    assert (sbin / "zfs-vault-agent").read_bytes() == (SYSTEM_DIR / "zfs-vault-agent").read_bytes()
    root_auth = (pc / "root" / ".ssh" / "authorized_keys").read_text()
    assert root_auth.startswith(mine), "the user's own keys are kept"
    assert root_auth.splitlines()[1] == ('command="/usr/bin/rrsync -ro /home/alice",from="192.168.1.50",restrict ssh-ed25519 '
                                         + "P" * 68 + " code-vault-pull:laptop@ct # snapshot-ui:code-vault")
    agent_auth = (pc / "var" / "lib" / "zfsbackup" / ".ssh" / "authorized_keys").read_text().splitlines()
    assert len(agent_auth) == 1 and agent_auth[0].startswith(
        'from="192.168.1.50",command="/usr/local/sbin/zfs-vault-agent",no-pty,no-port-forwarding,') and "restrict" in agent_auth[0]
    assert "-ro" in root_auth and "rrsync /" not in root_auth
    cfg = read_json(pc / "etc" / "zfs-autosnap" / "config.json")
    assert cfg["vault"]["source_name"] == "laptop" and cfg["vault"]["root"] == "/home/alice" and cfg["vault"]["dirs"] == []
    assert cfg["dirs"] == (["/home/alice"] if zfs else [])
    assert read_json(pc / "etc" / "zfs-autosnap" / "vault-managed.json") == {"url": web.base, "source": "laptop"}
    commands = (pc / "commands.log").read_text()
    assert "useradd --system" in commands and ("zfs-autosnap-frequent.timer" in commands) is zfs
    assert (pc / "etc" / "systemd" / "system" / "zfs-autosnap-daily.timer").exists() is zfs
    assert web.store.join(code)["state"] == "done"

    # Run it again: the code is used up, so it only checks what is installed and changes nothing.
    before = {str(p): p.read_bytes() for p in pc.rglob("*") if p.is_file() and p.name != "commands.log"}
    second = _run_script(script, pc, zfs)
    assert second.returncode == 0 and "只检查本机的状态" in second.stdout and "缺少" not in second.stdout
    assert before == {str(p): p.read_bytes() for p in pc.rglob("*") if p.is_file() and p.name != "commands.log"}

    # A fresh command for the same computer: installed parts are skipped, the same keys are adopted.
    code2 = b.post("/api/join", JOIN_PAGE_BODY("laptop", "/home/alice"))[1]["code"]
    script2 = tmp_path / "vault-join-2.py"
    script2.write_bytes(_pc(web, code2, "install.py", raw=True)[1])
    code = code2
    threading.Thread(target=confirm_when_asked, daemon=True).start()
    third = _run_script(script2, pc, zfs)
    assert third.returncode == 0, third.stdout + third.stderr
    assert third.stdout.count("[跳过]") >= 5 and "[安装]" not in third.stdout and "[写入]" not in third.stdout
    assert (pc / "root" / ".ssh" / "authorized_keys").read_text() == root_auth
    assert [c for c in host.fake()["zfs_calls"] if c[0] == "create"] == [
        ["create", "-o", f"mountpoint=/{host.parent}/laptop", "-o", "quota=50G", "-o", "snapdir=hidden", f"{host.parent}/laptop"]]

    # A different name on a computer that already belongs to the vault is refused at hello before intake sees anything.
    code4 = b.post("/api/join", JOIN_PAGE_BODY("other", "/home/alice"))[1]["code"]
    script4 = tmp_path / "vault-join-4.py"
    script4.write_bytes(_pc(web, code4, "install.py", raw=True)[1])
    fourth = _run_script(script4, pc, zfs)
    assert fourth.returncode == 1 and "不一样" in fourth.stderr
    v4 = b.get(f"/api/join?code={code4}")[1]
    assert v4["state"] == "failed" and v4["fingerprints"] == [] and v4["existing"] == {"name": "laptop", "root": "/home/alice"}
    assert b.post("/api/join/confirm", {"code": code4})[0] == 410
    assert "other" not in read_json(host.snap_json)["sources"]
    assert not (host.web / "sources" / "other.json").exists()
    assert (pc / "root" / ".ssh" / "authorized_keys").read_text() == root_auth

    # Uninstall (Ruling Q3): removes only vault parts (deletes zfs-vault-agent without restoring old agent);
    # preserves local ZFS auto-snapshots, timers/services, config.json, and code_vault_common.py when admin exists.
    uninstall = pc / "usr" / "local" / "lib" / "snapshot-ui" / "vault-uninstall.py"
    undone = _run_script(uninstall, pc, zfs)
    assert undone.returncode == 0, undone.stderr
    assert (pc / "root" / ".ssh" / "authorized_keys").read_text() == mine
    assert (pc / "var" / "lib" / "zfsbackup" / ".ssh" / "authorized_keys").read_text() == ""
    assert not (sbin / "zfs-vault-agent").exists(), "Ruling Q3: vault agent is deleted, never restored to old copy"
    assert not (sbin / "code-vault-restore").exists()
    assert not (pc / "etc" / "zfs-autosnap" / "vault-managed.json").exists()
    assert not (pc / "var" / "lib" / "zfs-autosnap" / "join-manifest.json").exists()
    assert not uninstall.exists()
    assert (pc / "etc" / "zfs-autosnap" / "config.json").exists()
    if zfs:
        assert (sbin / "zfs-autosnap").exists() and (sbin / "zfs-autosnap-admin").exists()
        assert (sbin / "code_vault_common.py").exists(), "kept for zfs-autosnap-admin"
        assert sorted(p.name for p in (pc / "etc" / "systemd" / "system").glob("zfs-autosnap-*")) != []
        assert "systemctl disable" not in (pc / "commands.log").read_text()
    else:
        assert not (sbin / "code_vault_common.py").exists()
    assert "laptop" in read_json(host.snap_json)["sources"], "uninstalling a computer deletes nothing on PVE"
    assert _run_script(uninstall, pc, zfs).returncode in (0, 2), "the uninstall script removed itself; running a copy again is harmless"


def test_change_password_validates_rate_limits_and_invalidates_other_sessions(chain: Chain) -> None:
    """Item 1: POST /api/password verifies current password (403 wrong_current_password, never 401), enforces 10..1024
    length, shares the 5-fail/60s rate limit with /api/login, keeps the caller logged in and logs out other sessions."""
    b1 = chain.web.browser().login()
    b2 = chain.web.browser().login()
    assert b2.get("/api/overview")[0] == 200

    # CSRF check applies to /api/password.
    assert b1.post("/api/password", {"current": PASSWORD, "new": "new-valid-password-1"},
                   headers={"X-Requested-With": None})[0] == 403

    # Shape / length validation returns 422 and does not consume rate-limit attempts.
    for bad in ({"current": PASSWORD, "new": "too-short"}, {"current": PASSWORD, "new": "x" * 1025},
                {"current": 123, "new": "new-valid-password-1"}, {"current": PASSWORD}):
        st, body = b1.post("/api/password", bad)
        assert (st, body["error"]["code"]) == (422, "invalid"), bad

    # Wrong current password returns 403 wrong_current_password (not 401) and shares the 5-fail/60s lock with login.
    for _ in range(5):
        st, body = b1.post("/api/password", {"current": "wrong-current", "new": "new-valid-password-1"})
        assert (st, body["error"]["code"]) == (403, "wrong_current_password")
    st, body = b1.post("/api/password", {"current": PASSWORD, "new": "new-valid-password-1"})
    assert (st, body["error"]["code"]) == (429, "too_many_requests")
    assert chain.web.browser().post("/api/login", {"password": PASSWORD})[0] == 429, "shared lock with /api/login"

    chain.web.clock[0] += 61
    # Successful password change keeps b1's session, invalidates b2's session, and updates the login password.
    new_pw = "brand-new-strong-passphrase"
    st_ok, body_ok = b1.post("/api/password", {"current": PASSWORD, "new": new_pw})
    assert st_ok == 200 and body_ok["ok"] is True and body_ok["note"]
    assert b1.get("/api/overview")[0] == 200, "caller stays logged in"
    assert b2.get("/api/overview")[0] == 401, "other sessions are invalidated immediately"
    assert chain.web.browser().post("/api/login", {"password": PASSWORD})[0] == 401
    assert chain.web.browser().post("/api/login", {"password": new_pw})[0] == 200


def test_remove_computer_end_to_end_pending_poll_and_rejoin_same_name(
        joiner: tuple[Host, Web], monkeypatch: pytest.MonkeyPatch) -> None:
    """Item 2 + Ruling Q1: POST /api/remove requires exact name confirmation, returns 202 + request_id on timeout
    (polled via GET /api/remove/result), archives the dataset without destroying anything, hides the computer from
    /api/overview, and lets the same name rejoin with a fresh empty dataset (same-day second archive gets -2)."""
    from vault_web import service

    host, web = joiner
    b = web.browser().login()
    assert b.post("/api/remove", {"source": "desktop", "confirm": "wrong"})[0] == 422
    assert b.post("/api/remove", {"source": "ghost", "confirm": "ghost"})[0] == 404
    assert b.get("/api/remove/result?id=../bad")[0] == 422
    assert b.get("/api/remove/result?id=1700000000-0123456789abcdef") == (
        200, {"state": "unknown", "result": None, "refused": None})
    # A non-remove request id (selection dry_run) must never be reported as a remove result.
    assert b.post("/api/selection", {
        "source": "desktop", "base_revision": 0, "dry_run": True,
        "selection": {"globals": {"exclude": [], "keep_env": True, "respect_gitignore": True},
                      "units": [{"path": "/data/projects", "include": None, "exclude": []}]},
    })[0] == 200
    other_id = max(p.stem for p in (host.web / "result").glob("*.json"))
    assert b.get(f"/api/remove/result?id={other_id}") == (
        200, {"state": "unknown", "result": None, "refused": None})

    # Seed a snapshot on desktop so we verify archiving preserves it.
    st = host.fake()
    st["snapshots"] = {f"{host.parent}/desktop": [("code-20261218T000000Z-aaaa1111", "9001")]}
    write_json(host.state, st)

    # Paused pump -> 202 accepted_pending -> GET /api/remove/result pending -> resume -> done.
    monkeypatch.setattr(service, "RESULT_WAIT_SECONDS", 0.5)
    web.pump_on = False
    status, pending = b.post("/api/remove", {"source": "desktop", "confirm": "desktop"})
    assert status == 202 and pending["error"]["code"] == "accepted_pending"
    rid = pending["request_id"]
    assert b.get(f"/api/remove/result?id={rid}") == (200, {"state": "pending", "result": None, "refused": None})

    web.pump_on = True
    deadline = time.time() + 10
    while (ans := b.get(f"/api/remove/result?id={rid}")[1])["state"] == "pending":
        assert time.time() < deadline
        time.sleep(0.05)
    assert ans["state"] == "done" and ans["refused"] is None
    archived1 = ans["result"]["archived_dataset"]
    assert (ans["result"]["ok"], ans["result"]["source"], ans["result"]["uninstall"]) == (
        True, "desktop", service.UNINSTALL_COMMAND)
    assert archived1 in ans["result"]["note"]
    assert "/archive/desktop-" in archived1
    assert b.get("/api/overview")[1]["computers"] == []
    assert host.fake()["snapshots"][archived1] == [["code-20261218T000000Z-aaaa1111", "9001"]]

    # Same-name rejoin starts fresh (new empty dataset, adopted=False).
    code = b.post("/api/join", JOIN_PAGE_BODY("desktop", "/data", "192.168.1.10"))[1]["code"]
    assert _pc(web, code, "hello", {"host_keys": [OTHER_KEY]})[0] == 200
    assert b.post("/api/join/confirm", {"code": code})[0] == 200
    deadline = time.time() + 20
    while (w := _pc(web, code, "wait")[1])["state"] != "ready":
        assert w["state"] != "failed", w
        assert time.time() < deadline
        time.sleep(0.05)
    assert w["adopted"] is False
    assert [c["name"] for c in b.get("/api/overview")[1]["computers"]] == ["desktop"]

    # Refused remove when sync container is stopped, verified through GET /api/remove/result.
    st = host.fake()
    st["ct_running"] = False
    write_json(host.state, st)
    web.pump_on = False
    st_ref, pend_ref = b.post("/api/remove", {"source": "desktop", "confirm": "desktop"})
    assert st_ref == 202
    web.pump_on = True
    deadline = time.time() + 10
    while (ans_ref := b.get(f"/api/remove/result?id={pend_ref['request_id']}")[1])["state"] == "pending":
        assert time.time() < deadline
        time.sleep(0.05)
    assert ans_ref["state"] == "refused" and ans_ref["result"] is None and ans_ref["refused"]["code"] == "host_refused"
    assert [c["name"] for c in b.get("/api/overview")[1]["computers"]] == ["desktop"]

    # Synchronous 200 remove when container is back running -> same-day sequence -2.
    st = host.fake()
    st["ct_running"] = True
    write_json(host.state, st)
    monkeypatch.setattr(service, "RESULT_WAIT_SECONDS", 10.0)
    st_ok, res_ok = b.post("/api/remove", {"source": "desktop", "confirm": "desktop"})
    assert st_ok == 200 and res_ok["archived_dataset"] == f"{archived1}-2" and res_ok["uninstall"] == service.UNINSTALL_COMMAND


def test_overview_reports_structured_error_code_for_offline_and_auth_failures(chain: Chain) -> None:
    """Item 3: GET /api/overview exposes error_code ('offline' vs sync error codes like 'config_auth'/'rsync_auth')
    and port so the page can guide the user between restarting sshd and running the repair command."""
    write_json(chain.web_dir / "sources" / "desktop.json", {"root": "/data", "host": "192.0.2.10", "port": 2222})
    (chain.projects / "app.py").write_text("v0\n")
    b = chain.web.browser().login()

    chain.round(0)
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["state"], c["error_code"], c["port"]) == ("ok", None, 2222)

    chain.round(1320, env={"TEST_HOST_OVERRIDES_JSON": json.dumps({"desktop": {"unreachable": "Connection timed out"}})})
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["state"], c["error_code"]) == ("offline", "offline")

    chain.round(2640, expect_rc=1,
                env={"TEST_HOST_OVERRIDES_JSON": json.dumps({"desktop": {"auth_fail": "Permission denied (publickey)."}})})
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["state"], c["error_code"]) == ("failed", "config_auth")

    status_path = chain.web_dir / "status" / "desktop.json"
    st_doc = read_json(status_path)
    st_doc["report"]["errors"] = ["container sync failed (exit code 1): rsync_auth"]
    write_json(status_path, st_doc)
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["state"], c["error_code"]) == ("failed", "rsync_auth")

    chain.round(3960, expect_rc=1,
                env={"TEST_PCT_FAULTS_JSON": json.dumps({"desktop": {"raw_stdout": "", "sync_rc": 1}})})
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["state"], c["error_code"]) == ("failed", None)


def test_join_name_mismatch_stops_at_hello_and_never_reaches_intake(joiner: tuple[Host, Web]) -> None:
    """Item 4: when the computer already has vault.source_name/root in config.json and hello reports a mismatch,
    vault_web rejects immediately (state=failed, fingerprints=[], existing={name, root}) and intake receives no join."""
    host, web = joiner
    b = web.browser().login()

    # Name mismatch: page typed 'ubrutn', computer already configured as 'desktop' (/data).
    code = b.post("/api/join", JOIN_PAGE_BODY("ubrutn", "/data"))[1]["code"]
    st, res = _pc(web, code, "hello", {"host_keys": [HOST_KEY], "existing_name": "desktop", "existing_root": "/data"})
    assert st == 409 and "desktop" in res["error"] and "ubrutn" in res["error"]
    view = b.get(f"/api/join?code={code}")[1]
    assert view["state"] == "failed" and view["fingerprints"] == []
    assert view["existing"] == {"name": "desktop", "root": "/data"}
    assert b.post("/api/join/confirm", {"code": code})[0] == 410
    assert os.listdir(host.web / "queue") == [] and os.listdir(host.web / "join") == []
    assert "ubrutn" not in read_json(host.snap_json)["sources"]

    # Root mismatch with same name.
    code_r = b.post("/api/join", JOIN_PAGE_BODY("desktop", "/home/alice"))[1]["code"]
    st_r, _ = _pc(web, code_r, "hello", {"host_keys": [HOST_KEY], "existing_name": "desktop", "existing_root": "/data"})
    assert st_r == 409
    vr = b.get(f"/api/join?code={code_r}")[1]
    assert vr["state"] == "failed" and vr["existing"] == {"name": "desktop", "root": "/data"}

    # Invalid existing_name still rejects at hello while keeping contract-valid existing=None.
    code_bad = b.post("/api/join", JOIN_PAGE_BODY("ubrutn", "/data"))[1]["code"]
    assert _pc(web, code_bad, "hello", {"host_keys": [HOST_KEY], "existing_name": "../bad", "existing_root": "/data"})[0] == 409
    assert b.get(f"/api/join?code={code_bad}")[1]["existing"] is None

    # Bound host_keys conflict is checked first: a second PC calling hello on an already-bound code cannot flip it to failed.
    code_bound = b.post("/api/join", JOIN_PAGE_BODY("laptop", "/home/alice"))[1]["code"]
    assert _pc(web, code_bound, "hello", {"host_keys": [HOST_KEY]})[0] == 200
    st_intruder, res_intruder = _pc(web, code_bound, "hello", {
        "host_keys": [OTHER_KEY], "existing_name": "other", "existing_root": "/data"})
    assert st_intruder == 409 and "另一台电脑" in res_intruder["error"]
    assert b.get(f"/api/join?code={code_bound}")[1]["state"] == "hello"


def test_join_script_stops_before_installing_when_the_download_was_tampered_with(joiner: tuple[Host, Web], tmp_path: Path) -> None:
    _host, web = joiner
    b = web.browser().login()
    pc = tmp_path / "pc"
    (pc / "etc" / "ssh").mkdir(parents=True)
    (pc / "etc" / "ssh" / "ssh_host_ed25519_key.pub").write_text(HOST_KEY + "\n")
    (pc / "home" / "alice").mkdir(parents=True)
    code = b.post("/api/join", JOIN_PAGE_BODY("laptop", "/home/alice"))[1]["code"]
    script = _pc(web, code, "install.py", raw=True)[1].decode()
    real = web.httpd.app.bundle_sha256
    bad = tmp_path / "bad.py"
    bad.write_text(script.replace(real, "0" * 64))
    res = _run_script(bad, pc, False)
    assert res.returncode == 1 and "校验不一致" in res.stderr
    assert not (pc / "usr").exists() and not (pc / "root").exists()
    # The repository copy has no parameters and refuses to run.
    plain = _run_script(PROJECT_ROOT / "deploy" / "pc" / "join.py", pc, False)
    assert plain.returncode == 2
    # No SSH server on the computer: explained, nothing installed.
    os.unlink(pc / "etc" / "ssh" / "ssh_host_ed25519_key.pub")
    ok = tmp_path / "ok.py"
    ok.write_text(script)
    res = _run_script(ok, pc, False)
    assert res.returncode == 1 and "openssh-server" in res.stderr and not (pc / "usr").exists()


@pytest.mark.parametrize("used, stop, stopped", [
    (8_996, 90, False),     # 89.96 %: shown as 90.0, but the host has not stopped (it compares the exact ratio)
    (9_000, 90, True),
    (7_000, 65, True),      # a stop threshold below the warning level: stopped is a warning too
    (6_499, 65, False),
    (7_999, 90, False),
])
def test_the_quota_view_judges_like_the_host_and_a_stop_is_a_warning(used: int, stop: int, stopped: bool) -> None:
    """Reviewer S8: the page's `stopped` is the host's decision (exact ratio >= quota_stop_percent, code-vault-snap);
    rounding is for display only; `warn` always includes `stopped`.  The overview stays within the contract."""
    sys.path.insert(0, str(PROJECT_ROOT))
    from vault_web import contract, service

    view = service.usage_view({"used": used, "quota": 10_000, "stop_percent": stop})
    assert view is not None and view["stopped"] is stopped and view["stopped"] is (used * 100.0 / 10_000 >= stop)
    assert view["warn"] is (stopped or used * 100.0 / 10_000 >= service.USAGE_WARN_PERCENT)
    fx = read_json(PROJECT_ROOT / "tests" / "fixtures" / "pve_api" / "overview__mixed.json")
    body = fx["response"]["body"]
    body["computers"][0]["vault_usage"] = view
    assert contract.validate_response("GET", "/api/overview", 200, body) == []


def test_folder_history_endpoint_end_to_end_via_gate_and_live(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    """Phase 1 end-to-end: browser -> vault_web (/api/history) -> gate (/v1/history) -> code-vault-live -> fakezfs diff."""
    import fakezfs
    from conftest import FAKEZFS_BIN

    live_path = PROJECT_ROOT / "system" / "code-vault-live"
    live_mod = load_script_module(live_path, f"code_vault_live_e2e_{_SEQ[0]}")
    live_sock = f"/tmp/cvlive-web-{os.getpid()}-{_SEQ[0]}.sock"
    monkeypatch.setenv("CODE_VAULT_LIVE_SOCKET", live_sock)
    monkeypatch.setenv("FAKEZFS_STATE", str(chain.p["zfs_state"]))
    monkeypatch.setenv("ZFS_BIN", FAKEZFS_BIN)
    live_srv = live_mod.make_server(live_sock, "/bin/false", FAKEZFS_BIN)
    threading.Thread(target=live_srv.serve_forever, daemon=True).start()
    try:
        # Round 1: initial files
        (chain.projects / "app.py").write_text("v1\n")
        (chain.projects / ".env").write_text("SECRET=1\n")
        snaps1 = chain.round(0)
        # Round 2: modify app.py, modify .env, add sub/util.py
        (chain.projects / "app.py").write_text("v2\n")
        (chain.projects / ".env").write_text("SECRET=2\n")
        (chain.projects / "sub").mkdir(exist_ok=True)
        (chain.projects / "sub" / "util.py").write_text("def f(): pass\n")
        snaps2 = chain.round(1800)
        # Round 3: delete sub/util.py
        (chain.projects / "sub" / "util.py").unlink()
        snaps3 = chain.round(3600)

        b = chain.web.browser().login()
        # Full history of /data/projects (contract validated automatically by Browser!)
        st, body = b.get("/api/history?source=desktop&path=/data/projects")
        assert st == 200 and body["path"] == "/data/projects" and body["scanned"] == 2 and body["has_more"] is False
        assert [r["snap"] for r in body["rounds"]] == [snaps3[-1], snaps2[-1]]
        r3, r2 = body["rounds"]
        assert r3["status"] == "ok" and r3["changes"] == [{"path": "sub/util.py", "op": "del", "sensitive": False}]
        r2_map = {c["path"]: c for c in r2["changes"]}
        assert r2_map["app.py"] == {"path": "app.py", "op": "mod", "sensitive": False}
        assert r2_map[".env"] == {"path": ".env", "op": "mod", "sensitive": True}
        assert r2_map["sub/util.py"] == {"path": "sub/util.py", "op": "add", "sensitive": False}

        # Pagination: limit=1 returns only latest round + next_before, next call returns the earlier round
        st1, p1 = b.get("/api/history?source=desktop&path=/data/projects&limit=1")
        assert st1 == 200 and len(p1["rounds"]) == 1 and p1["has_more"] is True and p1["next_before"] == snaps3[-1]
        st2, p2 = b.get(f"/api/history?source=desktop&path=/data/projects&before={p1['next_before']}&limit=1")
        assert st2 == 200 and [r["snap"] for r in p2["rounds"]] == [snaps2[-1]] and p2["has_more"] is False

        # Outside root is refused
        assert b.get("/api/history?source=desktop&path=/etc")[0] == 400
        # Unknown failure in zfs diff -> status=unknown (not silently dropped as empty)
        zst = fakezfs.load_state(str(chain.p["zfs_state"]))
        zst["fail_rules"].append({"cmd": "diff", "target": snaps1[-1], "rc": 1, "stderr": "io error"})
        fakezfs.save_state(str(chain.p["zfs_state"]), zst)
        live_srv.diff_cache._items.clear()
        st_u, body_u = b.get("/api/history?source=desktop&path=/data/projects")
        assert st_u == 200 and body_u["rounds"][-1]["status"] == "unknown" and body_u["rounds"][-1]["total"] is None
    finally:
        live_srv.shutdown()
        live_srv.server_close()
        if os.path.exists(live_sock):
            os.unlink(live_sock)


def test_overview_stale_alert_covers_24h_offline_failed_timer_stopped_new_and_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Computers with no successful round for >24h get `stale_alert` ({last_success, last_error});
    recent backups, newly enrolled (<24h), and empty computers do not."""
    from test_vault_sync import make_round_record

    h = 3600
    now = 1797240000  # 2026-12-14T...
    host = Host(tmp_path / "host", monkeypatch)
    # Register 6 sources covering all stale_alert branches.
    names = ("recent", "old-off", "old-fail", "old-quiet", "new-fresh", "new-old", "empty-old")
    snap = read_json(host.snap_json)
    snap["sources"] = {
        n: {
            "dataset": f"{host.parent}/{n}",
            "mountpoint": f"/{host.parent}/{n}",
            "container_user": f"vs-{n}",
            "host_uid": 101001 + i,
            "container_mp": f"mp{i}",
        }
        for i, n in enumerate(names)
    }
    write_json(host.snap_json, snap)

    def seed_source(name: str, *, enrolled_at: str | None = None, status: dict[str, Any] | None = None,
                    dirs: list[str] | None = None) -> None:
        info: dict[str, Any] = {"root": "/data", "host": "192.0.2.10", "port": 22}
        if enrolled_at is not None:
            info["enrolled_at"] = enrolled_at
        write_json(host.web / "sources" / f"{name}.json", info)
        if dirs is not None:
            write_json(host.web / "config" / f"{name}.json", {
                "schema": 2, "revision": 1, "updated_at": _iso(now - 48 * h),
                "globals": {"exclude": [], "keep_env": True, "respect_gitignore": True},
                "units": [{"path": d, "include": None, "exclude": []} for d in dirs],
            })
        if status is not None:
            write_json(host.web / "status" / f"{name}.json", status)

    def rep(name: str, *, status: str = "backed_up", last_ts: int | None, host_ts: int,
            errors: list[str] | None = None) -> dict[str, Any]:
        last_iso = _iso(last_ts) if last_ts is not None else None
        snaps = [{"name": "code-20261212T000000Z-abcdefgh", "creation": last_iso, "complete": True}] if last_iso else []
        return make_round_record(
            source=name, status=status, ok=status == "backed_up",
            host_time=_iso(host_ts), last_success=last_iso, last_snapshot=last_iso,
            snapshots=snaps, errors=errors or [],
        )

    # 1) Exactly 24h ago (not > 24h) -> no stale_alert
    seed_source("recent", dirs=["/data/projects"], status={
        "source": "recent", "last_round": {"at": _iso(now - 24 * h), "outcome": "synced"},
        "report": rep("recent", last_ts=now - 24 * h, host_ts=now - 24 * h),
    })
    # 2) Offline > 24h -> stale_alert with offline message
    seed_source("old-off", dirs=["/data/projects"], status={
        "source": "old-off", "last_round": {"at": _iso(now - 600), "outcome": "unreachable"},
        "last_seen": _iso(now - 30 * h),
        "report": rep("old-off", last_ts=now - 30 * h, host_ts=now - 30 * h),
    })
    # 3) Failed > 24h (sync container auto-start failed) -> stale_alert carries Chinese reason with pct start 120
    seed_source("old-fail", dirs=["/data/projects"], status={
        "source": "old-fail", "last_round": {"at": _iso(now - 300), "outcome": "failed"},
        "report": rep("old-fail", status="failed", last_ts=now - 25 * h, host_ts=now - 300,
                      errors=["sync container could not be started (pct start 120): sync_container_down"]),
    })
    # 4) Timer stopped > 24h (last round was backed_up, no error recorded) -> stale_alert with last_error=None
    seed_source("old-quiet", dirs=["/data/projects"], status={
        "source": "old-quiet", "last_round": {"at": _iso(now - 26 * h), "outcome": "synced"},
        "report": rep("old-quiet", last_ts=now - 26 * h, host_ts=now - 26 * h),
    })
    # 5) Brand new (<24h since enrolled, never succeeded) -> no stale_alert
    seed_source("new-fresh", enrolled_at=_iso(now - 2 * h), dirs=["/data/projects"])
    # 6) Enrolled > 24h ago, never succeeded, failed round -> stale_alert with last_success=None and last_error
    seed_source("new-old", enrolled_at=_iso(now - 25 * h), dirs=["/data/projects"], status={
        "source": "new-old", "last_round": {"at": _iso(now - 600), "outcome": "failed"},
        "report": rep("new-old", status="failed", last_ts=None, host_ts=now - 600,
                      errors=["container sync failed (exit code 1): config_auth"]),
    })
    # 7) Empty computer enrolled 48h ago -> never alerts
    seed_source("empty-old", enrolled_at=_iso(now - 48 * h))

    web = Web(tmp_path / "web", monkeypatch, host.web, host.intake, now)
    try:
        b = web.browser().login()
        status_code, body = b.get("/api/overview")
        assert status_code == 200
        by_name = {c["name"]: c for c in body["computers"]}
        assert by_name["recent"]["stale_alert"] is None
        assert by_name["old-off"]["stale_alert"] == {
            "last_success": _iso(now - 30 * h),
            "last_error": "电脑现在连不上（关机、断网或休眠）",
        }
        assert by_name["old-fail"]["stale_alert"] == {
            "last_success": _iso(now - 25 * h),
            "last_error": "同步容器没在运行，自动拉起也失败了（容器 120），请在 PVE 上排查后运行：pct start 120",
        }
        assert by_name["old-quiet"]["stale_alert"] == {
            "last_success": _iso(now - 26 * h),
            "last_error": None,
        }
        assert by_name["new-fresh"]["stale_alert"] is None
        assert by_name["new-old"]["stale_alert"] is not None
        assert by_name["new-old"]["stale_alert"]["last_success"] is None
        assert "zfs-vault-agent" in (by_name["new-old"]["stale_alert"]["last_error"] or "")
        assert by_name["empty-old"]["state"] == "empty" and by_name["empty-old"]["stale_alert"] is None
    finally:
        web.close()


def test_overview_stale_alert_recognizes_adopted_at_and_migrated_at(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never-succeeded computers use `enrolled_at`, `migrated_at`, or `adopted_at` (from `code-vault-intake`
    `_adopt_record`) as the 24h baseline for `stale_alert`."""
    h = 3600
    now = 1797240000
    host = Host(tmp_path / "host_adopted", monkeypatch)
    names = ("adopted-fresh", "adopted-old", "migrated-old")
    snap = read_json(host.snap_json)
    snap["sources"] = {
        n: {
            "dataset": f"{host.parent}/{n}",
            "mountpoint": f"/{host.parent}/{n}",
            "container_user": f"vs-{n}",
            "host_uid": 101001 + i,
            "container_mp": f"mp{i}",
        }
        for i, n in enumerate(names)
    }
    write_json(host.snap_json, snap)

    def seed(name: str, ts_key: str, ts_val: int) -> None:
        write_json(host.web / "sources" / f"{name}.json", {
            "root": "/data", "host": "192.0.2.10", "port": 22, ts_key: _iso(ts_val),
        })
        write_json(host.web / "config" / f"{name}.json", {
            "schema": 2, "revision": 1, "updated_at": _iso(ts_val),
            "globals": {"exclude": [], "keep_env": True, "respect_gitignore": True},
            "units": [{"path": "/data/projects", "include": None, "exclude": []}],
        })

    seed("adopted-fresh", "adopted_at", now - 2 * h)
    seed("adopted-old", "adopted_at", now - 25 * h)
    seed("migrated-old", "migrated_at", now - 25 * h)

    web = Web(tmp_path / "web_adopted", monkeypatch, host.web, host.intake, now)
    try:
        b = web.browser().login()
        status_code, body = b.get("/api/overview")
        assert status_code == 200
        by_name = {c["name"]: c for c in body["computers"]}
        assert by_name["adopted-fresh"]["stale_alert"] is None
        assert by_name["adopted-old"]["stale_alert"] == {"last_success": None, "last_error": None}
        assert by_name["migrated-old"]["stale_alert"] == {"last_success": None, "last_error": None}
    finally:
        web.close()
