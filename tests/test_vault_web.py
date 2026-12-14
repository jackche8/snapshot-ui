"""Part B: the PVE web service (vault_web) on top of the real gate, the real intake and the real sync chain.

Red lines checked here:
  - the page's whole interface is a closed list with no way to delete snapshots, release locks or touch the
    host's retention floors; retention changes only in the global settings, where a shorter one waits 7 days;
  - there is no default password: the first visit sets it, once; changing it needs the current one;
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
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import fakezfs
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
        ("GET", "/api/versions"), ("POST", "/api/dirs"), ("POST", "/api/backup-now"),
        ("POST", "/api/restore-command"), ("POST", "/api/join"), ("GET", "/api/join"),
        ("POST", "/api/join/confirm"), ("POST", "/api/join/cancel"),
        ("POST", "/api/setup"), ("POST", "/api/password"), ("GET", "/api/settings"), ("POST", "/api/settings")}
    # Without a login: look at the session, log in, and (only while no password exists) set the first password.
    assert {r for r, (_h, login) in server.ROUTES.items() if not login} == {
        ("GET", "/api/session"), ("POST", "/api/login"), ("POST", "/api/setup")}
    assert server.JOIN_ROUTES == {("GET", "install.py"), ("GET", "bundle.tar"), ("POST", "hello"), ("GET", "wait"), ("POST", "done")}
    assert gate_client.REQUEST_KINDS == ("config", "backup_now", "join", "settings")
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


def test_folders_excludes_backup_now_and_states(chain: Chain) -> None:
    (chain.projects / "app.py").write_text("v0\n")
    (chain.p["remote_data"] / "notes").mkdir(exist_ok=True)
    (chain.p["remote_data"] / "notes" / "todo.md").write_text("n0\n")
    chain.round(0)
    snap_json_before = chain.p["snap_cfg"].read_bytes()
    b = chain.web.browser().login()
    cfg_path = chain.web_dir / "config" / "desktop.json"
    assert not cfg_path.exists(), "until the first change on the page the computer's own list keeps driving"

    # Add a folder; smuggled retention keys in the request are dropped on the way.
    status, res = b.post("/api/dirs", {"source": "desktop", "action": "add", "dir": "/data/notes", "keep_all_days": 0,
                                       "keep_daily_days": 1, "every_minutes": 1, "root": "/", "vault": {"keep_all_days": 0}})
    assert (status, res) == (200, {"ok": True})
    saved = read_json(cfg_path)
    assert saved["dirs"] == ["/data/projects", "/data/notes"]
    assert not {"keep_all_days", "keep_daily_days", "every_minutes", "root", "keep_all_days_floor"} & set(saved)
    src = b.get("/api/overview")[1]["sources"][0]
    assert src["managed"] is True and [d["path"] for d in src["dirs"]] == ["/data/projects", "/data/notes"]
    assert [d["state"] for d in src["dirs"]] == ["ok", "waiting"], "a new folder waits for its first sync"
    for bad in ("/etc", "/", "/data/../etc", "relative", "/data/projects/*", "/data/notes"):
        assert b.post("/api/dirs", {"source": "desktop", "action": "add", "dir": bad})[0] == 400, bad
    assert b.post("/api/dirs", {"source": "desktop", "action": "destroy", "dir": "/data/notes"})[0] == 400
    assert b.post("/api/dirs", {"source": "nobody", "action": "add", "dir": "/data/x"})[0] == 404

    # Exclude rules: global and per folder.
    assert b.post("/api/dirs", {"source": "desktop", "action": "excludes", "exclude": ["node_modules/", "*.log"]})[0] == 200
    assert b.post("/api/dirs", {"source": "desktop", "action": "excludes", "dir": "/data/notes", "dir_exclude": ["drafts/"]})[0] == 200
    saved = read_json(cfg_path)
    assert saved["exclude"] == ["node_modules/", "*.log"] and saved["dir_excludes"] == {"/data/notes": ["drafts/"]}
    assert b.post("/api/dirs", {"source": "desktop", "action": "excludes", "exclude": ["../x"]})[0] == 400

    # Back up now: a request for the host, which keeps its own minimum interval.
    status, res = b.post("/api/backup-now", {"source": "desktop"})
    assert status == 200 and "PVE" in res["note"]
    assert read_json(chain.web_dir / "request" / "desktop.json")["nonce"].startswith("web-")
    assert b.get("/api/overview")[1]["sources"][0]["backup_requested"] is True
    names = chain.round(1320)
    mirror = chain.mount / "data"
    assert (mirror / "notes" / "todo.md").read_text() == "n0\n" and len(names) == 2
    src = b.get("/api/overview")[1]["sources"][0]
    assert src["state"] == "ok" and [d["state"] for d in src["dirs"]] == ["ok", "ok"] and src["backup_requested"] is False

    # Remove folders: future syncs stop; what is already in the vault stays, snapshots included.
    assert b.post("/api/dirs", {"source": "desktop", "action": "remove", "dir": "/data/notes"})[0] == 200
    assert b.post("/api/dirs", {"source": "desktop", "action": "remove", "dir": "/data/notes"})[0] == 400
    assert b.post("/api/dirs", {"source": "desktop", "action": "remove", "dir": "/data/projects"})[0] == 200, "the last one can go too"
    assert read_json(cfg_path)["dirs"] == []
    src = b.get("/api/overview")[1]["sources"][0]
    assert src["state"] == "empty" and src["reason"].startswith("保险库为空，拖入文件夹开始备份") and src["dirs"] == []
    status, res = b.post("/api/backup-now", {"source": "desktop"})
    assert status == 400 and res["error"].startswith("保险库为空")
    after = chain.round(2640)
    assert set(names) <= set(after), "no snapshot was deleted by removing folders"
    assert all(s["name"] in after for s in b.get("/api/snapshots?source=desktop")[1]["snapshots"])
    old_file = f"/api/preview?source=desktop&snap={names[-1]}&path=/data/notes/todo.md"
    assert b.get(old_file)[1]["text"] == "n0\n", "history of a removed folder can still be browsed"
    assert b.get("/api/overview")[1]["sources"][0]["state"] == "empty", "an empty vault never shows as fine"

    # Failed and overdue.
    assert b.post("/api/dirs", {"source": "desktop", "action": "add", "dir": "/data/projects"})[0] == 200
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
# First visit sets the password; changing it; the global settings
# ---------------------------------------------------------------------------

NEW_PASSWORD = "a much better password"
SETTINGS = {"every_minutes": 20, "keep_all_days": 7, "keep_daily_days": 30, "keep_env": True,
            "respect_gitignore": True, "quota": "50G"}
DAY = 86400


def test_first_visit_sets_the_password_once_and_there_is_no_default(joiner: tuple[Host, Web], tmp_path: Path) -> None:
    from vault_web import server

    _host, web = joiner
    auth = tmp_path / "web-state" / "auth.json"
    auth.unlink()  # a fresh install: nothing has set a password
    b = web.browser()
    assert b.get("/api/session") == (200, {"logged_in": False, "password_set": False})
    for guess in ("", "admin", "password", "code-vault", PASSWORD):
        assert b.post("/api/login", {"password": guess})[0] in (401, 429), "no password works before one is set"
    for (method, path), (_name, need_login) in server.ROUTES.items():
        if need_login:
            assert b.call(method, path, {} if method == "POST" else None)[0] == 401, (method, path)

    # Setting it is a change like any other: it has to come from the page itself, and the password has to be usable.
    assert b.post("/api/setup", {"password": NEW_PASSWORD}, headers={"X-Requested-With": None})[0] == 403
    assert b.post("/api/setup", {"password": NEW_PASSWORD}, headers={"Origin": "http://evil.example"})[0] == 403
    for bad in ("short", "", None, 12345678901, ["a" * 12], "x" * 1025):
        status, body = b.post("/api/setup", {"password": bad})
        assert status == 400 and "密码" in body["error"], bad
    assert not auth.exists() and b.cookie is None

    status, body, resp = b.call("POST", "/api/setup", {"password": NEW_PASSWORD})
    assert (status, body) == (200, {"ok": True}) and "HttpOnly" in resp.getheader("Set-Cookie")
    assert b.get("/api/session")[1] == {"logged_in": True, "password_set": True}
    assert b.get("/api/overview")[0] == 200, "setting the password logs this browser in (even right after wrong tries)"
    saved = auth.read_text()
    assert NEW_PASSWORD not in saved and (auth.stat().st_mode & 0o777) == 0o600

    # From now on setup is closed to everyone, logged in or not; only the password gets in.
    other = web.browser()
    for who in (other, b):
        status, body = who.post("/api/setup", {"password": "someone else's password"})
        assert status == 409 and "已经设置过" in body["error"]
    assert auth.read_text() == saved
    web.clock[0] += 61
    assert other.post("/api/login", {"password": "someone else's password"})[0] == 401
    assert other.post("/api/login", {"password": NEW_PASSWORD})[0] == 200

    # A damaged password file does not reopen setup to whoever visits next; `set-password` on the host repairs it.
    auth.write_text("{broken")
    assert other.get("/api/session")[1]["password_set"] is True
    assert web.browser().post("/api/setup", {"password": "someone else's password"})[0] == 409
    assert web.browser().post("/api/login", {"password": NEW_PASSWORD})[0] == 401
    done = subprocess.run([sys.executable, "-B", "-m", "vault_web", "set-password"], input=PASSWORD + "\n", text=True,
                          capture_output=True, check=False, cwd=PROJECT_ROOT, env={**os.environ, "PYTHONPATH": str(PROJECT_ROOT)})
    assert done.returncode == 0, done.stderr
    assert web.browser().post("/api/login", {"password": PASSWORD})[0] == 200


def test_changing_the_password_needs_the_current_one_and_ends_other_sessions(joiner: tuple[Host, Web]) -> None:
    _host, web = joiner
    me, elsewhere = web.browser().login(), web.browser().login()
    assert web.browser().post("/api/password", {"current": PASSWORD, "new": NEW_PASSWORD})[0] == 401, "needs a login"
    assert me.post("/api/password", {"current": PASSWORD, "new": NEW_PASSWORD}, headers={"X-Requested-With": None})[0] == 403
    status, body = me.post("/api/password", {"current": "not the password", "new": NEW_PASSWORD})
    assert (status, body["error"]) == (403, "现在的密码不对")
    assert me.post("/api/password", {"new": NEW_PASSWORD})[0] == 403
    for bad in ("short", "", None, 42, "x" * 1025):
        status, body = me.post("/api/password", {"current": PASSWORD, "new": bad})
        assert status == 400 and "密码" in body["error"], bad
    assert elsewhere.get("/api/overview")[0] == 200 and web.browser().login()

    status, body = me.post("/api/password", {"current": PASSWORD, "new": NEW_PASSWORD})
    assert status == 200 and body["ok"] is True and "其他设备" in body["note"]
    assert me.get("/api/overview")[0] == 200, "the browser that changed it stays logged in"
    assert elsewhere.get("/api/overview")[0] == 401, "every other session ends"
    fresh = web.browser()
    assert fresh.post("/api/login", {"password": PASSWORD})[0] == 401, "the old password is gone"
    assert fresh.post("/api/login", {"password": NEW_PASSWORD})[0] == 200

    # A stolen session cannot guess the current password forever: wrong tries count like wrong logins.
    for _ in range(4):  # together with the wrong tries above this passes the limit of five
        me.post("/api/password", {"current": "guess", "new": "another password"})
    assert me.post("/api/password", {"current": NEW_PASSWORD, "new": "another password"})[0] == 429
    web.clock[0] += 61
    assert me.post("/api/password", {"current": NEW_PASSWORD, "new": "another password"})[0] == 200
    assert web.browser().post("/api/login", {"password": "another password"})[0] == 200


def _destroyed(chain: Chain) -> list[str]:
    return [c[-1] for c in fakezfs.load_state(str(chain.p["zfs_state"]))["history"] if c[0] == "destroy"]


def test_global_settings_drive_every_round_and_a_shorter_retention_waits(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    """The settings saved on the page replace each computer's own schedule and retention.  Keeping longer is
    immediate; keeping shorter takes effect seven days later, and never goes below the host's floors."""
    app = chain.projects / "app.py"
    snap_json_before = chain.p["snap_cfg"].read_bytes()

    def rnd(at: int, text: str) -> list[str]:
        app.write_text(text)
        names = chain.round(at)
        monkeypatch.setenv("CODE_VAULT_NOW", str(chain.web.clock[0]))  # the in-process intake shares the rounds' clock
        return names

    def report() -> dict[str, Any]:
        return read_json(chain.web_dir / "status" / "desktop.json")["report"]

    day0 = rnd(0, "v0\n")
    day0 = rnd(1320, "v1\n")
    day0 = rnd(2640, "v2\n")
    assert len(day0) == 3
    b = chain.web.browser().login()

    # Nothing saved yet: the page shows what the computers use now, so saving it as shown changes nothing.
    status, view = b.get("/api/settings")
    assert status == 200 and view["saved"] is False and view["pending"] is None and view["error"] is None
    assert view["values"] == SETTINGS
    assert view["limits"] == {"every_minutes": [10, 1440], "keep_all_days": [7, 3650], "keep_daily_days": [30, 3650]}
    assert view["delay_days"] == 7
    assert not (chain.web_dir / "settings").exists()

    # Out of bounds, unknown keys, the host's floors: refused before anything reaches the host.
    for bad in ({**SETTINGS, "keep_all_days": 1}, {**SETTINGS, "keep_daily_days": 7}, {**SETTINGS, "every_minutes": 1},
                {**SETTINGS, "keep_all_days_floor": 1}, {**SETTINGS, "min_interval_minutes": 1},
                {**SETTINGS, "quota": "lots"}, {k: v for k, v in SETTINGS.items() if k != "keep_env"}, None, "all"):
        status, body = b.post("/api/settings", {"settings": bad})
        assert status == 400 and body["error"], bad
    assert b.post("/api/settings", {"settings": {**SETTINGS, "keep_all_days": 1}})[1]["error"] == "「全部保留」要填 7 到 3650 之间的整数（天）"
    assert b.post("/api/settings", SETTINGS)[0] == 400, "the values go under `settings`, nothing is guessed"
    assert not os.listdir(chain.web_dir / "queue") and not (chain.web_dir / "settings").exists()

    # Keep longer, back up every 30 minutes: in force from the next round, whatever the computer's own file says.
    longer = {**SETTINGS, "every_minutes": 30, "keep_all_days": 21, "keep_daily_days": 60, "quota": "200G"}
    status, view = b.post("/api/settings", {"settings": longer})
    assert status == 200 and view["ok"] is True and view["saved"] is True and view["values"] == longer
    assert view["pending"] is None and view["note"] == "已保存，下一轮备份开始生效"
    assert read_json(chain.p["desktop_cfg"])["vault"]["keep_all_days"] == 7, "the computer's own file is not touched"
    names = rnd(2640 + 1320, "v3\n")
    assert len(names) == 3, "22 minutes after the last sync is inside the new 30 minute interval"
    first_day = rnd(2640 + 1860, "v3\n")
    assert len(first_day) == 4
    eff = report()["effective_config"]
    assert (eff["every_minutes"], eff["keep_all_days"], eff["keep_daily_days"]) == (30, 21, 60)
    assert b.get("/api/overview")[1]["sources"][0]["keep"] == {"keep_all_days": 21, "keep_daily_days": 60, "every_minutes": 30}

    # Day 8: under the computer's own 7 days the three snapshots of day 0 would be thinned to one. They are all kept.
    names = rnd(8 * DAY, "v4\n")
    assert set(day0) <= set(names) and _destroyed(chain) == []

    # Ask for the shortest retention the page allows: saved, but not in force for seven days.
    b.login()
    status, view = b.post("/api/settings", {"settings": {**longer, "keep_all_days": 7, "keep_daily_days": 30}})
    assert status == 200 and view["values"] == longer, "what is in force has not changed"
    due = int(chain.web.clock[0]) + 7 * DAY
    assert view["pending"] == {"keep_all_days": 7, "keep_daily_days": 30, "effective_at": due}
    assert view["note"] == "已保存。保留时间改短要等 7 天才生效，在这之前可以随时改回来"
    names = rnd(9 * DAY, "v5\n")
    assert set(day0) <= set(names) and _destroyed(chain) == []
    assert (report()["effective_config"]["keep_all_days"], report()["effective_config"]["keep_daily_days"]) == (21, 60)
    b.login()
    assert b.get("/api/settings")[1]["pending"]["effective_at"] == due
    names = rnd(15 * DAY - 600, "v6\n")  # ten minutes before the date
    assert set(day0) <= set(names) and _destroyed(chain) == []

    # Seven days after the request the shorter retention applies: the first day is thinned to its last snapshot.
    names = rnd(15 * DAY + 1800, "v7\n")
    eff = report()["effective_config"]
    assert (eff["keep_all_days"], eff["keep_daily_days"]) == (7, 30)
    assert [n for n in first_day if n in names] == [max(first_day)]
    assert sorted(name.split("@")[-1] for name in _destroyed(chain)) == sorted(first_day)[:3]
    b.login()
    view = b.get("/api/settings")[1]
    assert view["pending"] is None and (view["values"]["keep_all_days"], view["values"]["keep_daily_days"]) == (7, 30)
    assert chain.p["snap_cfg"].read_bytes() == snap_json_before, "the host's own floors were never rewritten"


def test_a_shorter_retention_can_be_taken_back_and_unusable_settings_stop_the_round(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    app = chain.projects / "app.py"

    def rnd(at: int, text: str, ok: bool = True) -> subprocess.CompletedProcess[str]:
        app.write_text(text)
        res = _run_routed_snap(chain.p, now_ts=T0 + at, extra_env={
            "CODE_VAULT_BOOTTIME": str(32_100 + at), "CODE_VAULT_WEB_DIR": str(chain.web_dir)})
        assert (res.returncode == 0) is ok, res.stderr
        chain.web.clock[0] = T0 + at + 30
        monkeypatch.setenv("CODE_VAULT_NOW", str(chain.web.clock[0]))
        return res

    rnd(0, "v0\n")
    rnd(1320, "v1\n")
    b = chain.web.browser().login()
    longer = {**SETTINGS, "keep_all_days": 14, "keep_daily_days": 60}
    assert b.post("/api/settings", {"settings": longer})[0] == 200
    assert b.post("/api/settings", {"settings": SETTINGS})[1]["pending"] is not None
    # Changed your mind (or someone else asked for it): saving the longer values again cancels it.
    view = b.post("/api/settings", {"settings": longer})[1]
    assert view["pending"] is None and view["values"] == longer
    rnd(8 * DAY, "v2\n")
    rnd(13 * DAY, "v3\n")  # under the cancelled 7 days the first day would have been thinned
    assert _destroyed(chain) == [], "the cancelled change never took effect"

    # A settings file that cannot be used stops the round: the host never falls back to a shorter retention.
    path = chain.web_dir / "settings" / "global.json"
    good = path.read_text()
    mirror = chain.mount / "data" / "projects" / "app.py"
    for broken in ("{not json", json.dumps({**json.loads(good), "keep_all_days": 1}),
                   json.dumps({**json.loads(good), "pending_keep": {"keep_all_days": 1, "keep_daily_days": 1, "effective_at": 0}}),
                   json.dumps({k: v for k, v in json.loads(good).items() if k != "keep_daily_days"})):
        path.write_text(broken)
        rnd(13 * DAY + 3600, "v4\n", ok=False)
        assert mirror.read_text() == "v3\n" and _destroyed(chain) == []
        assert read_json(chain.web_dir / "status" / "desktop.json")["settings_error"] == "PVE 上保存的全局配置无法读取"
    b.login()
    src = b.get("/api/overview")[1]["sources"][0]
    assert (src["state"], src["reason"]) == ("failed", "PVE 上保存的全局配置无法读取")
    # Saving again on the page repairs it; what the computers last ran with (14/60) is the baseline, so
    # asking for less at that moment still waits its seven days.
    view = b.post("/api/settings", {"settings": SETTINGS})[1]
    assert view["ok"] is True and view["error"] is None
    assert (view["values"]["keep_all_days"], view["values"]["keep_daily_days"]) == (14, 60) and view["pending"] is not None
    rnd(13 * DAY + 7200, "v4\n")
    assert mirror.read_text() == "v4\n" and _destroyed(chain) == []
    assert read_json(chain.web_dir / "status" / "desktop.json")["settings_error"] is None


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
