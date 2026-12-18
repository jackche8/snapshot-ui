"""Part B red lines: the read-only gate between the PVE web page and the vault."""

from __future__ import annotations

import ast
import http.client
import io
import json
import os
import socket
import tarfile
import threading
import time
from pathlib import Path

import pytest

from conftest import SYSTEM_DIR, load_script_module, write_json

GATE_PATH = SYSTEM_DIR / "code-vault-gate"
SNAP_A = "code-20261213T184000Z-abcdefgh"
SNAP_B = "code-20261212T092000Z-abcdefgh"


class _UnixConn(http.client.HTTPConnection):
    def __init__(self, path: str) -> None:
        super().__init__("gate")
        self._path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(self._path)


class Rig:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp = tmp_path
        self.web = tmp_path / "web"
        for sub in ("queue", "status", "config", "request", "join", "result", "sources"):
            (self.web / sub).mkdir(parents=True)
        self.mounts = {name: tmp_path / "vault" / "sources" / name for name in ("desktop", "laptop")}
        write_json(tmp_path / "snap.json", {"ctid": 120, "sources": {
            name: {"dataset": f"vault/sources/{name}", "mountpoint": str(mp)} for name, mp in self.mounts.items()}})
        monkeypatch.setenv("CODE_VAULT_SNAP_CONFIG", str(tmp_path / "snap.json"))
        monkeypatch.setenv("CODE_VAULT_WEB_DIR", str(self.web))
        self.gate = load_script_module(GATE_PATH, "code_vault_gate_test")
        self.sock = f"/tmp/cvgate-{os.getpid()}-{id(self) % 100000}.sock"
        self.server = self.gate.serve(self.sock)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def snap(self, source: str, snap: str) -> Path:
        path = self.mounts[source] / ".zfs" / "snapshot" / snap
        path.mkdir(parents=True, exist_ok=True)
        return path

    def call(self, method: str, url: str, body: dict | None = None) -> tuple[int, bytes, dict]:
        conn = _UnixConn(self.sock)
        data = json.dumps(body).encode() if body is not None else None
        conn.request(method, url, body=data, headers={"Content-Length": str(len(data))} if data else {})
        resp = conn.getresponse()
        payload = resp.read()
        conn.close()
        return resp.status, payload, dict(resp.getheaders())

    def get(self, url: str) -> tuple[int, dict]:
        status, payload, _ = self.call("GET", url)
        return status, json.loads(payload)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        os.unlink(self.sock)


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    r = Rig(tmp_path, monkeypatch)
    snap = r.snap("desktop", SNAP_A)
    (snap / "data" / "projects" / "src").mkdir(parents=True)
    (snap / "data" / "projects" / "app.py").write_text("print('new')\n")
    (snap / "data" / "projects" / "src" / "lib.py").write_text("x = 1\n")
    old = r.snap("desktop", SNAP_B)
    (old / "data" / "projects").mkdir(parents=True)
    (old / "data" / "projects" / "app.py").write_text("print('old')\n")
    other = r.snap("laptop", SNAP_A)
    (other / "secret.txt").write_text("laptop only\n")
    yield r
    r.close()


def test_gate_interface_is_read_plus_three_requests_and_nothing_else(rig: Rig) -> None:
    """Red line: no route deletes snapshots, releases holds or changes retention."""
    assert set(rig.gate.ROUTES) == {
        ("GET", "/v1/sources"), ("GET", "/v1/snapshots"), ("GET", "/v1/ls"), ("GET", "/v1/versions"),
        ("GET", "/v1/history"), ("GET", "/v1/join"), ("GET", "/v1/result"), ("GET", "/v1/file"),
        ("GET", "/v1/tar"), ("POST", "/v1/requests"), ("GET", "/v1/live/ls"), ("GET", "/v1/live/preview"),
    }
    assert rig.gate.REQUEST_KINDS == ("selection", "backup_now", "join", "remove")
    for method in ("DELETE", "PUT", "PATCH"):
        assert rig.call(method, "/v1/snapshots?source=desktop")[0] == 501
    for url in ("/v1/destroy", "/v1/release", "/v1/retention", "/v1/hold", "/v1/keep", "/"):
        assert rig.call("POST", url, {"source": "desktop", "snap": SNAP_A})[0] == 404
    snaps_before = sorted(os.listdir(rig.mounts["desktop"] / ".zfs" / "snapshot"))
    for kind in ("delete_snapshot", "release", "set_retention", "prune", "destroy", "config"):
        status, _, _ = rig.call("POST", "/v1/requests", {"kind": kind, "source": "desktop", "snap": SNAP_A})
        assert status == 400
    assert sorted(os.listdir(rig.mounts["desktop"] / ".zfs" / "snapshot")) == snaps_before
    assert os.listdir(rig.web / "queue") == []


def test_gate_never_starts_another_program_or_removes_vault_files() -> None:
    """Red line: the gate cannot run zfs/pct and has no code path that deletes below the vault."""
    tree = ast.parse(GATE_PATH.read_text(encoding="utf-8"))
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert not imported & {"subprocess", "shutil", "ctypes", "pty", "multiprocessing"}
    os_calls = [n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and isinstance(n.func.value, ast.Name) and n.func.value.id == "os"]
    forbidden = {"system", "popen", "fork", "remove", "rmdir", "removedirs", "truncate", "chmod", "chown",
                 "symlink", "link", "mkdir", "makedirs", "replace", "write", "kill"}
    assert not [c for c in os_calls if c in forbidden or c.startswith(("exec", "spawn", "posix_spawn"))]
    assert os_calls.count("unlink") == 1  # only its own stale socket
    assert os_calls.count("rename") == 1  # only inside its own request queue
    assert "run_bounded" not in GATE_PATH.read_text(encoding="utf-8")


def test_gate_lists_reads_and_compares_versions(rig: Rig) -> None:
    status, body = rig.get("/v1/snapshots?source=desktop")
    assert status == 200 and body["snapshots"] == [SNAP_B, SNAP_A]
    status, body = rig.get(f"/v1/ls?source=desktop&snap={SNAP_A}&path=data/projects")
    assert status == 200
    assert [(e["name"], e["type"]) for e in body["entries"]] == [("src", "dir"), ("app.py", "file")]
    status, payload, headers = rig.call("GET", f"/v1/file?source=desktop&snap={SNAP_A}&path=data/projects/app.py")
    assert status == 200 and payload == b"print('new')\n" and headers["X-Size"] == "13"
    status, payload, _ = rig.call("GET", f"/v1/file?source=desktop&snap={SNAP_A}&path=data/projects/app.py&offset=7&limit=3")
    assert payload == b"new"
    status, body = rig.get("/v1/versions?source=desktop&path=data/projects/app.py")
    assert [(v["snap"], v["size"]) for v in body["versions"]] == [(SNAP_B, 13), (SNAP_A, 13)]
    status, body = rig.get("/v1/versions?source=desktop&path=data/projects/src/lib.py")
    assert [v["snap"] for v in body["versions"]] == [SNAP_A]


@pytest.mark.parametrize("path", ["../../../etc/passwd", "data/../../..", "data/projects/../../../../laptop",
                                  "./data", "data/./projects", "data\x00x"])
def test_gate_refuses_paths_that_step_outside(rig: Rig, path: str) -> None:
    from urllib.parse import quote
    for route in ("ls", "file", "tar"):
        status, _, _ = rig.call("GET", f"/v1/{route}?source=desktop&snap={SNAP_A}&path={quote(path)}")
        assert status == 400


@pytest.mark.parametrize("snap", ["..", ".", "../../laptop", "code-20261213T184000Z-abcdefgh/..", "", "x"])
def test_gate_refuses_snapshot_names_that_are_not_ours(rig: Rig, snap: str) -> None:
    from urllib.parse import quote
    assert rig.call("GET", f"/v1/ls?source=desktop&snap={quote(snap)}&path=")[0] == 400
    assert rig.call("GET", f"/v1/ls?source=..%2Flaptop&snap={SNAP_A}&path=")[0] in (400, 404)
    assert rig.call("GET", f"/v1/ls?source=nobody&snap={SNAP_A}&path=")[0] == 404


def test_gate_never_follows_symlinks_planted_by_a_computer(rig: Rig, tmp_path: Path) -> None:
    """Red line: a link inside one computer's snapshot cannot reach host files or another computer."""
    outside = tmp_path / "host-secret"
    outside.mkdir()
    (outside / "pull_key").write_text("PRIVATE KEY\n")
    snap = rig.snap("desktop", SNAP_A)
    os.symlink(outside, snap / "data" / "link-dir")
    os.symlink(outside / "pull_key", snap / "data" / "link-file")
    os.symlink(rig.mounts["laptop"] / ".zfs" / "snapshot" / SNAP_A, snap / "data" / "other-pc")
    os.symlink("/etc/passwd", snap / "data" / "abs")
    os.mkfifo(snap / "data" / "pipe")

    status, body = rig.get(f"/v1/ls?source=desktop&snap={SNAP_A}&path=data")
    kinds = {e["name"]: e["type"] for e in body["entries"]}
    assert kinds["link-dir"] == kinds["link-file"] == kinds["other-pc"] == kinds["abs"] == "link"
    assert kinds["pipe"] == "other"
    for path in ("data/link-dir", "data/link-dir/pull_key", "data/other-pc", "data/other-pc/secret.txt"):
        assert rig.call("GET", f"/v1/ls?source=desktop&snap={SNAP_A}&path={path}")[0] in (403, 404)
    for path in ("data/link-file", "data/link-dir/pull_key", "data/other-pc/secret.txt", "data/abs", "data/pipe"):
        status, payload, _ = rig.call("GET", f"/v1/file?source=desktop&snap={SNAP_A}&path={path}")
        assert status in (403, 404) and b"PRIVATE" not in payload and b"laptop only" not in payload

    status, payload, _ = rig.call("GET", f"/v1/tar?source=desktop&snap={SNAP_A}&path=data")
    assert status == 200
    members = {m.name: m for m in tarfile.open(fileobj=io.BytesIO(payload))}
    assert members["data/link-file"].issym() and members["data/link-dir"].issym() and members["data/other-pc"].issym()
    assert "data/pipe" not in members
    assert not any(name.startswith(("data/link-dir/", "data/other-pc/")) for name in members)
    assert b"PRIVATE KEY" not in payload and b"laptop only" not in payload
    assert members["data/projects/app.py"].isreg()


def test_gate_tar_of_one_file_and_missing_path(rig: Rig) -> None:
    status, payload, _ = rig.call("GET", f"/v1/tar?source=desktop&snap={SNAP_A}&path=data/projects/app.py")
    assert status == 200
    tar = tarfile.open(fileobj=io.BytesIO(payload))
    assert tar.getnames() == ["app.py"] and tar.extractfile("app.py").read() == b"print('new')\n"
    assert rig.call("GET", f"/v1/tar?source=desktop&snap={SNAP_A}&path=data/nope")[0] == 404


def test_gate_queues_requests_and_shows_status_files(rig: Rig) -> None:
    write_json(rig.web / "status" / "desktop.json", {"source": "desktop", "report": {"status": "backed_up"}})
    write_json(rig.web / "config" / "desktop.json", {"schema": 1, "dirs": ["/data/projects"]})
    status, body = rig.get("/v1/sources")
    by_name = {s["name"]: s for s in body["sources"]}
    assert by_name["desktop"]["status"]["report"]["status"] == "backed_up"
    assert by_name["desktop"]["config"]["dirs"] == ["/data/projects"] and by_name["laptop"]["status"] is None
    assert by_name["desktop"]["unreadable"] == [] and by_name["laptop"]["unreadable"] == []

    status, payload, _ = rig.call("POST", "/v1/requests", {"kind": "backup_now", "source": "desktop"})
    assert status == 200
    request_id = json.loads(payload)["id"]
    queued = json.loads((rig.web / "queue" / f"{request_id}.json").read_text())
    assert queued == {"kind": "backup_now", "source": "desktop", "id": request_id}
    assert rig.call("POST", "/v1/requests", {"kind": "backup_now", "source": "nobody"})[0] == 404
    status, rm_payload, _ = rig.call("POST", "/v1/requests", {"kind": "remove", "source": "laptop"})
    assert status == 200
    rm_id = json.loads(rm_payload)["id"]
    assert json.loads((rig.web / "queue" / f"{rm_id}.json").read_text()) == {
        "kind": "remove", "source": "laptop", "id": rm_id}
    (rig.web / "queue" / f"{rm_id}.json").unlink()
    assert rig.call("POST", "/v1/requests", {"kind": "remove", "source": "nobody"})[0] == 404
    # The answer says whether the request still waits in the queue: intake writes its result before it takes the
    # request out, so "not queued and no result" is "the host holds nothing for this id", never "not yet".
    assert rig.get(f"/v1/result?id={request_id}") == (200, {"result": None, "queued": True})
    write_json(rig.web / "result" / f"{request_id}.json", {"ok": True})
    assert rig.get(f"/v1/result?id={request_id}")[1] == {"result": {"ok": True}, "queued": True}
    (rig.web / "queue" / f"{request_id}.json").unlink()
    assert rig.get(f"/v1/result?id={request_id}")[1] == {"result": {"ok": True}, "queued": False}
    assert rig.get("/v1/result?id=1765650000-0123456789abcdef")[1] == {"result": None, "queued": False}
    assert rig.get("/v1/result?id=../config/desktop")[0] == 400
    assert rig.get("/v1/join?id=../config/desktop")[0] == 400


def test_a_request_too_large_is_answered_after_all_of_it_is_read(rig: Rig) -> None:
    """The gate reads the whole announced body before it answers, also one over its limit (in pieces, dropped).  An
    answer written while the page service is still sending, on a connection closed right after, is one it never
    reads: its write to the closed connection fails first, and a selection that is too large comes out as a host
    that does not answer.  One byte over the limit that happened now and then (the body goes out in a second write,
    which could come after the gate had closed).  Four megabytes over, the body cannot wait in the socket's buffer:
    without the read, that request never gets its answer."""
    for over in (1, 4 * 1024 * 1024):
        conn = _UnixConn(rig.sock)
        conn.request("POST", "/v1/requests", body=b"x" * (rig.gate.MAX_REQUEST_BYTES + over))
        resp = conn.getresponse()
        assert (resp.status, json.loads(resp.read())) == (413, {"error": "request body missing or too large"}), over
        conn.close()
    assert os.listdir(rig.web / "queue") == []


def test_a_file_that_cannot_be_read_is_never_taken_for_a_missing_one(rig: Rig, capfd: pytest.CaptureFixture[str]) -> None:
    """Review N2: /v1/sources names the files that are there but cannot be read (the page says so), without their path;
    a result or join file that cannot be read is an error, never "not done yet"."""
    (rig.web / "status" / "desktop.json").write_bytes(b"{" + b" " * (1 << 19) + b"}")
    (rig.web / "config" / "desktop.json").write_text("[1, 2]")
    (rig.web / "request" / "desktop.json").mkdir()
    by_name = {s["name"]: s for s in rig.get("/v1/sources")[1]["sources"]}
    assert by_name["desktop"]["unreadable"] == ["status", "config", "request"]
    assert by_name["desktop"]["status"] is None and by_name["desktop"]["config"] is None
    assert by_name["laptop"]["unreadable"] == []
    request_id = "1765650000-0123456789abcdef"
    (rig.web / "result" / f"{request_id}.json").write_text("{")
    status, body = rig.get(f"/v1/result?id={request_id}")
    assert (status, body) == (502, {"error": "result file is unreadable"})
    assert str(rig.web) not in json.dumps(body) and f"result/{request_id}.json is unreadable" in capfd.readouterr().err


class FakeLive:
    """code-vault-live's socket: records each request line and answers with `answer` (bytes), after `delay` seconds."""

    def __init__(self, path: str) -> None:
        import socketserver
        self.path, self.lines, self.answer, self.delay = path, [], b'{"ok": true, "x": 1}\n', 0.0
        fake = self

        class H(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                fake.lines.append(json.loads(self.rfile.readline()))
                time.sleep(fake.delay)
                self.wfile.write(fake.answer)

        self.server = socketserver.ThreadingUnixStreamServer(path, H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        os.unlink(self.path)


@pytest.fixture
def live(rig: Rig, monkeypatch: pytest.MonkeyPatch):
    path = f"/tmp/cvlive-{os.getpid()}-{id(rig) % 100000}.sock"
    monkeypatch.setenv("CODE_VAULT_LIVE_SOCKET", path)
    fake = FakeLive(path)
    yield fake
    fake.close()


def test_live_requests_go_to_code_vault_live_as_one_checked_line(rig: Rig, live: FakeLive) -> None:
    """Design §7.3: the gate passes the verb, computer, root index, path and cursor on and the answer back as it is."""
    assert rig.get("/v1/live/ls?source=desktop&root_index=0&rel=projects%2Fa%20b&cursor=200") == (200, {"ok": True, "x": 1})
    assert rig.get("/v1/live/preview?source=desktop&root_index=0&rel=projects%2Fapp.py") == (200, {"ok": True, "x": 1})
    assert rig.get("/v1/live/ls?source=desktop&root_index=0&rel=") == (200, {"ok": True, "x": 1})
    assert live.lines == [
        {"v": 1, "verb": "ls", "source": "desktop", "root_index": 0, "rel": "projects/a b", "cursor": "200"},
        {"v": 1, "verb": "preview", "source": "desktop", "root_index": 0, "rel": "projects/app.py"},
        {"v": 1, "verb": "ls", "source": "desktop", "root_index": 0, "rel": "", "cursor": "0"}]
    live.answer = b'{"ok": false, "error": "not_found"}\n'
    assert rig.get("/v1/live/ls?source=desktop&root_index=0&rel=gone") == (200, {"ok": False, "error": "not_found"})


@pytest.mark.parametrize("query", [
    "source=desktop&root_index=0&rel=..%2Fetc", "source=desktop&root_index=0&rel=%2Fdata", "source=desktop&root_index=0&rel=a%2F",
    "source=desktop&root_index=1&rel=", "source=desktop&rel=", "source=Desk&root_index=0&rel=",
    "source=desktop&root_index=0&rel=&cursor=-1", "source=desktop&root_index=0&rel=&cursor=20001"])
def test_live_requests_outside_the_contract_are_refused_by_the_gate(rig: Rig, live: FakeLive, query: str) -> None:
    assert rig.get(f"/v1/live/ls?{query}")[0] == 400
    assert rig.get("/v1/live/preview?source=desktop&root_index=0&rel=")[0] == 400, "a preview names a file"
    assert rig.get("/v1/live/preview?source=desktop&root_index=0&rel=a.txt&cursor=0")[0] == 400
    assert rig.get("/v1/live/ls?source=nobody&root_index=0&rel=")[0] == 404
    assert live.lines == []


@pytest.mark.parametrize("answer, delay, code", [
    (b"not json\n", 0.0, "host_unavailable"), (b'{"ok": false, "error": "rm_rf"}\n', 0.0, "host_unavailable"),
    (b'{"ok": true}', 0.0, "host_unavailable"), (b'{"ok": true}\n', 1.5, "timeout")],
    ids=["garbage", "unknown_code", "no_newline", "too_slow"])
def test_what_code_vault_live_gets_wrong_is_host_unavailable_or_timeout(
        rig: Rig, live: FakeLive, monkeypatch: pytest.MonkeyPatch, answer: bytes, delay: float, code: str) -> None:
    monkeypatch.setattr(rig.gate.cvc, "LIVE_GATE_SECONDS", 0.5)
    live.answer, live.delay = answer, delay
    assert rig.get("/v1/live/ls?source=desktop&root_index=0&rel=") == (200, {"ok": False, "error": code})


def test_live_browsing_while_code_vault_live_is_down(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODE_VAULT_LIVE_SOCKET", str(rig.tmp / "no.sock"))
    assert rig.get("/v1/live/ls?source=desktop&root_index=0&rel=") == (200, {"ok": False, "error": "host_unavailable"})


def test_history_requests_go_through_code_vault_live_and_invalid_ones_are_refused(rig: Rig, live: FakeLive) -> None:
    assert rig.get(f"/v1/history?source=desktop&path=%2Fdata%2Fprojects&before={SNAP_A}&limit=10") == (200, {"ok": True, "x": 1})
    assert rig.get("/v1/history?source=desktop&path=%2Fdata%2Fprojects") == (200, {"ok": True, "x": 1})
    assert live.lines == [
        {"v": 1, "verb": "diff", "source": "desktop", "path": "/data/projects", "limit": 10, "before": SNAP_A},
        {"v": 1, "verb": "diff", "source": "desktop", "path": "/data/projects", "limit": 20},
    ]
    live.lines.clear()
    for bad in (
        "/v1/history?source=desktop&path=relative",
        "/v1/history?source=desktop&path=%2Fdata%2F..%2Fetc",
        "/v1/history?source=desktop&path=%2Fdata&before=latest",
        "/v1/history?source=desktop&path=%2Fdata&limit=0",
        "/v1/history?source=desktop&path=%2Fdata&limit=51",
        "/v1/history?source=Desk&path=%2Fdata",
    ):
        assert rig.get(bad)[0] == 400, bad
    assert rig.get("/v1/history?source=nobody&path=%2Fdata")[0] == 404
    assert live.lines == []
