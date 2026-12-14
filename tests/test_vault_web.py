"""Part B: the PVE web service (vault_web) on top of the real gate, the real intake and the real sync chain.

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
from test_vault_report_order import _run_routed_snap, _setup_routed_env

GATE_PATH = SYSTEM_DIR / "code-vault-gate"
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
        return resp.status, (payload if raw else json.loads(payload)), resp

    def get(self, path: str, **kw: Any) -> tuple[int, Any]:
        return self.call("GET", path, **kw)[:2]

    def post(self, path: str, body: Any = None, **kw: Any) -> tuple[int, Any]:
        return self.call("POST", path, body if body is not None else {}, **kw)[:2]

    def login(self) -> "Browser":
        assert self.post("/api/login", {"password": PASSWORD})[0] == 200
        return self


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
        self.gate_server = load_script_module(GATE_PATH, f"code_vault_gate_web_{_SEQ[0]}").serve(self.sock)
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
    from vault_web import gate as gate_client, server

    assert set(server.ROUTES) == {
        ("GET", "/api/session"), ("POST", "/api/login"), ("POST", "/api/logout"), ("GET", "/api/overview"),
        ("GET", "/api/snapshots"), ("GET", "/api/ls"), ("GET", "/api/preview"), ("GET", "/api/file"),
        ("GET", "/api/versions"), ("POST", "/api/backup-now"),
        ("POST", "/api/restore-command"), ("POST", "/api/join"), ("GET", "/api/join"),
        ("POST", "/api/join/confirm"), ("POST", "/api/join/cancel")}
    assert {r for r, (_h, login) in server.ROUTES.items() if not login} == {("GET", "/api/session"), ("POST", "/api/login")}
    assert server.JOIN_ROUTES == {("GET", "install.py"), ("GET", "bundle.tar"), ("POST", "hello"), ("GET", "wait"), ("POST", "done")}
    assert gate_client.REQUEST_KINDS == ("selection", "backup_now", "join")
    assert not [m for m in dir(server.Handler) if m.startswith("do_") and m not in ("do_GET", "do_POST")]
    # The web container's code runs no commands at all and never names a snapshot-changing verb.
    for path in sorted((PROJECT_ROOT / "vault_web").glob("*.py")):
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src)
        imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        imported |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        assert not imported & {"subprocess", "pty", "ctypes", "shutil", "paramiko"}, (path.name, imported)
        calls = {ast.unparse(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
        assert not {c for c in calls if c.startswith(("os.system", "os.exec", "os.spawn", "os.popen", "os.remove", "os.rmdir"))}, path.name
        text = "\n".join(ast.unparse(n) for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
                         and not (n.value.strip().startswith(("保险库", "网页", "和宿主机")) and "\n" in n.value))
        for word in ("destroy", "zfs release", "rollback", "keep_all_days_floor", "keep_daily_days_floor", "pull_key"):
            assert word not in text, (path.name, word)
    # The files shipped to a computer: only the read-only agent, the local snapshot tool and the restore helper.
    assert [name for _src, name in server.PC_BUNDLE] == [
        "zfs-vault-agent", "code_vault_common.py", "code-vault-restore", "zfs-autosnap", "zfs-autosnap-admin",
        "org.ppbox.zfs-autosnap.policy", "vault-uninstall.py"]
    assert server.build_bundle() == server.build_bundle(), "the bundle is reproducible so its hash can be pinned"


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

    def round(self, at: int) -> list[str]:
        """One real host round; then expose what fakezfs snapshotted the way ZFS would under .zfs/snapshot."""
        res = _run_routed_snap(self.p, now_ts=T0 + at, extra_env={
            "CODE_VAULT_BOOTTIME": str(32_100 + at), "CODE_VAULT_WEB_DIR": str(self.web_dir)})
        assert res.returncode == 0, res.stderr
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
            assert status == 401 and body["error"] == "请先登录", (method, path)
    for method in ("DELETE", "PUT", "PATCH"):
        assert anon.call(method, "/api/overview", raw=True)[0] == 501
    assert anon.get("/api/nothing")[0] == 404 and anon.get("/../etc/passwd")[0] == 404

    assert anon.post("/api/login", {"password": "wrong"})[0] == 401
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


def test_browse_preview_download_versions_and_restore(chain: Chain, tmp_path: Path) -> None:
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
    assert status == 200 and [s["name"] for s in ov["sources"]] == ["desktop"]
    src = ov["sources"][0]
    assert src["state"] == "ok" and src["root"] == "/data" and src["managed"] is False and src["snapshot_count"] == 2
    assert src["dirs"] == [{"path": "/data/projects", "state": "ok", "reason": src["reason"], "exclude": []}]
    assert src["keep"] == {"keep_all_days": 7, "keep_daily_days": 30, "every_minutes": 20}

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
            assert status in (400, 403, 404) and b"root:" not in payload, (route, path, status)
    assert b.get("/api/ls?source=desktop&snap=code-20261213-000000/../..&path=/data")[0] == 400
    assert b.get("/api/ls?source=nobody&snap=" + new + "&path=/data")[0] == 404

    # Restore: the page only hands out a one-time command; the computer runs it and nothing is overwritten.
    status, res = b.post("/api/restore-command", {"source": "desktop", "snap": old, "path": "/data/projects"})
    assert status == 200 and res["command"].startswith(f"code-vault-restore '{chain.web.base}/r/") and "/data/restore/" in res["note"]
    assert b.post("/api/restore-command", {"source": "desktop", "snap": old, "path": "/data/projects/gone.txt"})[0] == 404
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


def _select(chain: Chain, units: list[tuple[str, list[str]]], base: int, exclude: list[str] | None = None) -> dict[str, Any]:
    """Save a selection the way the page does: a `selection` request through the gate, answered by the real intake."""
    from vault_web import gate as gate_client

    gate = gate_client.Gate(chain.web.sock)
    selection = {"globals": {"exclude": exclude or [], "keep_env": True, "respect_gitignore": True},
                 "units": [{"path": path, "include": None, "exclude": ex} for path, ex in units]}
    request_id = gate.post_request({"kind": "selection", "source": "desktop", "base_revision": base, "selection": selection})
    deadline = time.monotonic() + 20
    while (res := gate.get("/v1/result", id=request_id)["result"]) is None:
        assert time.monotonic() < deadline, "intake did not answer"
        time.sleep(0.03)
    return res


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

    # Check a second folder on PVE; the computer's own list stays what it is.
    assert _select(chain, [("/data/notes", []), ("/data/projects", [])], 0)["revision"] == 1
    src = b.get("/api/overview")[1]["sources"][0]
    assert src["managed"] is True and [d["path"] for d in src["dirs"]] == ["/data/notes", "/data/projects"]
    assert [d["state"] for d in src["dirs"]] == ["waiting", "ok"], "a new folder waits for its first sync"

    # Exclude rules: global and per folder.
    saved = _select(chain, [("/data/notes", ["drafts/"]), ("/data/projects", [])], 1, exclude=["*.log", "node_modules/"])
    assert saved["revision"] == 2
    cfg = read_json(cfg_path)
    assert cfg["globals"]["exclude"] == ["*.log", "node_modules/"] and cfg["units"][0]["exclude"] == ["drafts/"]
    src = b.get("/api/overview")[1]["sources"][0]
    assert src["exclude"] == ["*.log", "node_modules/"] and [d["exclude"] for d in src["dirs"]] == [["drafts/"], []]
    assert _select(chain, [("/data/notes", ["../x"])], 2)["code"] == "invalid"
    assert _select(chain, [("/data/notes", [])], 1)["code"] == "conflict"

    # Back up now: a request for the host, which keeps its own minimum interval.
    status, res = b.post("/api/backup-now", {"source": "desktop"})
    assert status == 200 and "PVE" in res["note"], res
    assert read_json(chain.web_dir / "request" / "desktop.json")["nonce"].startswith("web-")
    assert b.get("/api/overview")[1]["sources"][0]["backup_requested"] is True
    names = chain.round(1320)
    mirror = chain.mount / "data"
    assert (mirror / "notes" / "todo.md").read_text() == "n0\n" and len(names) == 2
    src = b.get("/api/overview")[1]["sources"][0]
    assert src["state"] == "ok" and [d["state"] for d in src["dirs"]] == ["ok", "ok"] and src["backup_requested"] is False

    # Uncheck a folder: future syncs stop; what is already in the vault stays, snapshots included.  The last one stays.
    assert _select(chain, [("/data/projects", [])], 2)["revision"] == 3
    assert _select(chain, [], 3)["code"] == "last_unit"
    assert [d["path"] for d in b.get("/api/overview")[1]["sources"][0]["dirs"]] == ["/data/projects"]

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
    usage = b.get("/api/overview")[1]["sources"][0]["vault_usage"]
    assert usage is not None and usage["quota"] > 0 and 0 <= usage["percent"] < 80 and usage["stopped"] is False, usage
    assert set(names) <= set(after), "no snapshot was deleted by unchecking a folder"
    assert (mirror / "notes" / "todo.md").read_text() == "n0\n"
    assert all(s["name"] in after for s in b.get("/api/snapshots?source=desktop")[1]["snapshots"])
    old_file = f"/api/preview?source=desktop&snap={names[-1]}&path=/data/notes/todo.md"
    assert b.get(old_file)[1]["text"] == "n0\n", "history of an unchecked folder can still be browsed"

    # Failed and overdue.
    chain.round(3960)
    assert b.get("/api/overview")[1]["sources"][0]["state"] == "ok"
    chain.web.clock[0] += 3 * 86400
    b.login()
    src = b.get("/api/overview")[1]["sources"][0]
    assert src["state"] == "stale" and "超过" in src["reason"]
    status_path = chain.web_dir / "status" / "desktop.json"
    write_json(status_path, {**read_json(status_path), "settings_error": "PVE 上保存的目录设置无法读取"})
    src = b.get("/api/overview")[1]["sources"][0]
    assert (src["state"], src["reason"]) == ("failed", "PVE 上保存的目录设置无法读取")
    write_json(status_path, {"source": "desktop", "report": {"schema_version": 3, "status": "backed_up"}})
    src = b.get("/api/overview")[1]["sources"][0]
    assert src["state"] == "failed" and src["reason"].startswith("报告无法读取"), "a broken report never shows as fine"
    assert chain.p["snap_cfg"].read_bytes() == snap_json_before, "nothing the page did touched the host's retention settings"


# ---------------------------------------------------------------------------
# Adding a computer
# ---------------------------------------------------------------------------

@pytest.fixture
def joiner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    host = Host(tmp_path, monkeypatch)
    web = Web(tmp_path, monkeypatch, host.web, host.intake, T0)
    yield host, web
    web.close()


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
        assert b.post("/api/join", bad)[0] == 400, bad
    status, join = b.post("/api/join", {"name": "laptop", "root": "/home/alice"})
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
    assert _pc(web, code, "hello", {"host_keys": ["ssh-ed25519 not base64!"]})[0] == 400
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
    names = [s["name"] for s in b.get("/api/overview")[1]["sources"]]
    assert sorted(names) == ["desktop", "laptop"]
    laptop = [s for s in b.get("/api/overview")[1]["sources"] if s["name"] == "laptop"][0]
    assert laptop["state"] == "empty" and laptop["root"] == "/home/alice" and laptop["managed"] is True

    # 24 hours, and cancel.
    code2 = b.post("/api/join", {"name": "tablet", "root": "/home/bob", "host": "192.168.1.77"})[1]["code"]
    web.clock[0] += 24 * 3600 + 1
    b.login()
    assert _pc(web, code2, "hello", {"host_keys": [HOST_KEY]})[0] == 410
    assert _pc(web, code2, "install.py", raw=True)[0] == 410
    assert b.post("/api/join/confirm", {"code": code2})[0] == 410
    assert b.get(f"/api/join?code={code2}")[1]["state"] == "expired"
    code3 = b.post("/api/join", {"name": "tablet", "root": "/home/bob"})[1]["code"]
    assert b.post("/api/join/cancel", {"code": code3})[1] == {"ok": True}
    assert _pc(web, code3, "hello", {"host_keys": [HOST_KEY]})[1] == {"state": "used"}
    assert "tablet" not in read_json(host.snap_json)["sources"]


def test_join_never_replaces_a_registered_computer_with_other_keys(joiner: tuple[Host, Web]) -> None:
    host, web = joiner
    b = web.browser().login()
    join = b.post("/api/join", {"name": "desktop", "root": "/data", "host": "192.168.1.10"})[1]
    assert _pc(web, join["code"], "hello", {"host_keys": [OTHER_KEY]})[0] == 200
    assert b.get(f"/api/join?code={join['code']}")[1]["already_registered"] is True
    b.post("/api/join/confirm", {"code": join["code"]})
    deadline = time.time() + 20
    while (res := _pc(web, join["code"], "wait")[1])["state"] not in ("failed", "ready"):
        assert time.time() < deadline
        time.sleep(0.05)
    assert res["state"] == "failed", res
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
    code = b.post("/api/join", {"name": "laptop", "root": "/home/alice"})[1]["code"]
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
    code2 = b.post("/api/join", {"name": "laptop", "root": "/home/alice"})[1]["code"]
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

    # A different name on a computer that already belongs to the vault is refused before anything is written.
    code4 = b.post("/api/join", {"name": "other", "root": "/home/alice"})[1]["code"]
    script4 = tmp_path / "vault-join-4.py"
    script4.write_bytes(_pc(web, code4, "install.py", raw=True)[1])
    fourth = _run_script(script4, pc, zfs)
    assert fourth.returncode == 1 and "不一样" in fourth.stderr
    assert (pc / "root" / ".ssh" / "authorized_keys").read_text() == root_auth

    # Uninstall: only what the join added goes away; local config, the user's keys and PVE history stay.
    uninstall = pc / "usr" / "local" / "lib" / "snapshot-ui" / "vault-uninstall.py"
    undone = _run_script(uninstall, pc, zfs)
    assert undone.returncode == 0, undone.stderr
    assert (pc / "root" / ".ssh" / "authorized_keys").read_text() == mine
    assert (pc / "var" / "lib" / "zfsbackup" / ".ssh" / "authorized_keys").read_text() == ""
    assert {p.name for p in sbin.iterdir()} == {"zfs-vault-agent"}
    assert (sbin / "zfs-vault-agent").read_text() == "#!/bin/sh\n# an older agent\n", "the file it replaced is put back"
    assert not (pc / "etc" / "zfs-autosnap" / "vault-managed.json").exists()
    assert (pc / "etc" / "zfs-autosnap" / "config.json").exists()
    assert not list((pc / "etc" / "systemd" / "system").glob("zfs-autosnap-*")) if zfs else True
    assert "laptop" in read_json(host.snap_json)["sources"], "uninstalling a computer deletes nothing on PVE"
    assert _run_script(uninstall, pc, zfs).returncode in (0, 2), "the uninstall script removed itself; running a copy again is harmless"


def test_join_script_stops_before_installing_when_the_download_was_tampered_with(joiner: tuple[Host, Web], tmp_path: Path) -> None:
    _host, web = joiner
    b = web.browser().login()
    pc = tmp_path / "pc"
    (pc / "etc" / "ssh").mkdir(parents=True)
    (pc / "etc" / "ssh" / "ssh_host_ed25519_key.pub").write_text(HOST_KEY + "\n")
    (pc / "home" / "alice").mkdir(parents=True)
    code = b.post("/api/join", {"name": "laptop", "root": "/home/alice"})[1]["code"]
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
