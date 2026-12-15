"""code-vault-live, the host side of live browsing (design §7.3, §7.4), through its real Unix socket.

The service runs in-process on a socket under the worktree's .pp/tmp/.  Its `pct` is a fake that checks the
exact `pct exec <ctid> -- env -i ... runuser -u vb-<name> -- <sync_bin> browse ...` line and then runs the
real `code-vault-sync browse` (tests/sync_test_shim.py) against the computer of tests/test_vault_live.py:
real rsync and the real /usr/bin/rrsync -ro.  What pct and systemd do on a real PVE is in tests/zfs_it.sh
and stays unverified here.
"""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from conftest import load_script_module
from test_vault_live import PC, SELECTION, cvc, pc  # noqa: F401  (pc is the computer fixture)
from test_vault_sync import SYNC_TEST_SHIM_BIN

LIVE_PATH = Path(__file__).resolve().parent.parent / "system" / "code-vault-live"
SOCK_DIR = Path(__file__).resolve().parent.parent / ".pp" / "tmp" / "sk"
SYNC_BIN = "/usr/local/bin/code-vault-sync"
_SEQ = [0]

FAKE_PCT = r'''#!/usr/bin/python3
import json, os, sys, time
args = sys.argv[1:]
fixed = ["env", "-i", "PATH=/usr/sbin:/usr/bin:/sbin:/bin", "LANG=C.UTF-8", "runuser", "-u"]
if len(args) < 14 or args[0] != "exec" or args[2] != "--" or args[3:9] != fixed or args[10] != "--" \
        or args[12] != "browse":
    print(f"fake-pct: invalid invocation: {args!r}", file=sys.stderr)
    sys.exit(90)
stdin = sys.stdin.buffer.read()
with open(os.environ["TEST_PCT_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": args, "stdin": json.loads(stdin)}) + "\n")
fault = os.environ.get("TEST_LIVE_PCT_FAULT", "")
if fault == "not_running":
    print("CT 120 not running", file=sys.stderr); sys.exit(2)
if fault == "no_account":
    print(f"runuser: user {args[9]} does not exist", file=sys.stderr); sys.exit(1)
if fault == "crash":
    print("Traceback (most recent call last): ...", file=sys.stderr); sys.exit(1)
if fault == "garbage":
    sys.stdout.write("not json\n"); sys.exit(0)
if fault == "two_lines":
    sys.stdout.write('{"ok": true}\n{"ok": true}\n'); sys.exit(0)
if fault == "odd_code":
    sys.stdout.write('{"ok": false, "error": "rm_rf"}\n'); sys.exit(3)
if fault == "huge":
    sys.stdout.write("x" * (5 * 1024 * 1024)); sys.exit(0)
if fault.startswith("sleep:"):
    time.sleep(float(fault[6:]))
r, w = os.pipe()
os.write(w, stdin); os.close(w); os.dup2(r, 0)
os.execv(os.environ["TEST_SHIM"], [os.environ["TEST_SHIM"], *args[12:]])
'''


class Host:
    """The PVE host's files code-vault-live reads, its fake pct and the service on a socket."""

    def __init__(self, pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811  (pc: the fixture's value)
        self.pc, self.root = pc, pc.tmp / "host"
        self.web = self.root / "web"
        for kind in ("sources", "config", "status"):
            (self.web / kind).mkdir(parents=True)
        self.snap = self.root / "snap.json"
        self.snap.write_text(json.dumps({"ctid": 120, "container_sync_bin": SYNC_BIN, "sources": {
            "desktop": {"dataset": "tank/vault/desktop", "mountpoint": "/tank/vault/desktop",
                        "container_user": "vs-desktop", "host_uid": 101000, "container_mp": "mp0"}}}))
        self.write("sources", {"root": "/data", "host": "192.0.2.10", "port": 22})
        self.write("config", cvc.selection_document(SELECTION, 3, "2026-12-13T10:00:00Z"))
        self.pct = self.root / "pct"
        self.pct.write_text(FAKE_PCT)
        self.pct.chmod(0o755)
        self.log = self.root / "pct.log"
        for key, value in {**pc.env(), "TEST_PCT_LOG": str(self.log), "TEST_SHIM": SYNC_TEST_SHIM_BIN,
                           "CODE_VAULT_SNAP_CONFIG": str(self.snap), "CODE_VAULT_WEB_DIR": str(self.web)}.items():
            monkeypatch.setenv(key, value)
        monkeypatch.delenv("TEST_LIVE_PCT_FAULT", raising=False)
        _SEQ[0] += 1
        SOCK_DIR.mkdir(parents=True, exist_ok=True)
        self.sock = str(SOCK_DIR / f"live-{os.getpid()}-{_SEQ[0]}.sock")
        self.live = load_script_module(LIVE_PATH, f"code_vault_live_{_SEQ[0]}")
        self.server = self.live.make_server(self.sock, str(self.pct))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def write(self, kind: str, data: dict[str, Any]) -> None:
        (self.web / kind / "desktop.json").write_text(json.dumps(data))

    def ask(self, req: Any, *, raw: bytes | None = None) -> dict[str, Any]:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(60)
            s.connect(self.sock)
            s.sendall(raw if raw is not None else json.dumps(req).encode() + b"\n")
            s.shutdown(socket.SHUT_WR)
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(1 << 20)
                if not chunk:
                    break
                data += chunk
        assert data.count(b"\n") == 1, data[:200]
        return json.loads(data)

    def ls(self, rel: str, **kw: Any) -> dict[str, Any]:
        return self.ask({"v": 1, "verb": "ls", "source": "desktop", "root_index": 0, "rel": rel, **kw})

    def calls(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        if os.path.exists(self.sock):
            os.unlink(self.sock)


@pytest.fixture()
def host(pc: PC, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: F811
    h = Host(pc, monkeypatch)
    yield h
    h.close()


def test_a_listing_runs_the_containers_browse_as_the_browse_account_with_the_saved_selection(host: Host) -> None:
    out = host.ls("projects")
    assert out["ok"] is True and out["path"] == "projects"
    names = {e["name"]: e for e in out["entries"]}
    assert names["old"]["check"] == "none" and names["old"]["excluded"] == {"by": "dir_rule", "rule": "old/"}
    assert names["app"]["check"] == "partial"                       # app/.env is unchecked
    [call] = host.calls()
    assert call["argv"] == ["exec", "120", "--", "env", "-i", "PATH=/usr/sbin:/usr/bin:/sbin:/bin", "LANG=C.UTF-8",
                            "runuser", "-u", "vb-desktop", "--", SYNC_BIN, "browse", "--source", "desktop",
                            "--verb", "ls", "--root-index", "0", "--rel", "projects", "--cursor", "0"]
    assert call["stdin"] == {"selection": cvc.canonical_selection(SELECTION, root="/data")[0]}   # the saved one
    preview = host.ask({"v": 1, "verb": "preview", "source": "desktop", "root_index": 0, "rel": "projects/app/main.py"})
    assert preview["ok"] is True and preview["kind"] == "text" and preview["text"] == "print('hello')\n"
    assert host.calls()[-1]["argv"][-6:] == ["--verb", "preview", "--root-index", "0", "--rel", "projects/app/main.py"]


def test_before_the_first_save_the_listing_is_judged_against_no_units_and_the_computers_globals(host: Host) -> None:
    (host.web / "config" / "desktop.json").unlink()
    host.write("status", {"effective_config": {"root": "/data", "exclude": ["old/"], "keep_env": True,
                                               "respect_gitignore": True}})
    out = host.ls("projects")
    assert out["ok"] is True
    names = {e["name"]: e for e in out["entries"]}
    assert names["old"]["check"] == "blocked" and names["old"]["excluded"]["by"] == "builtin"
    assert names["app"]["check"] == "none"
    assert host.calls()[0]["stdin"]["selection"] == {
        "globals": {"exclude": ["old/"], "keep_env": True, "respect_gitignore": True}, "units": []}


def test_the_containers_refusals_pass_through_with_their_code(host: Host) -> None:
    assert host.ls("projects/gone") == {"ok": False, "error": "not_found"}
    assert host.ls("latest") == {"ok": False, "error": "is_link"}
    host.pc.put("restore/b\\s/x")
    assert host.ls("restore/b\\s") == {"ok": False, "error": "unsupported_name"}


@pytest.mark.parametrize("raw", [
    b"not json\n",
    b'{"v": 1, "verb": "ls", "source": "desktop", "root_index": 0, "rel": "", "rel": "x"}\n',     # a key twice
    json.dumps({"v": 2, "verb": "ls", "source": "desktop", "root_index": 0, "rel": ""}).encode() + b"\n",
    json.dumps({"v": 1, "verb": "sync", "source": "desktop", "root_index": 0, "rel": ""}).encode() + b"\n",
    json.dumps({"v": 1, "verb": "ls", "source": "Desktop", "root_index": 0, "rel": ""}).encode() + b"\n",
    json.dumps({"v": 1, "verb": "ls", "source": "desktop", "root_index": 1, "rel": ""}).encode() + b"\n",
    json.dumps({"v": 1, "verb": "ls", "source": "desktop", "root_index": True, "rel": ""}).encode() + b"\n",
    json.dumps({"v": 1, "verb": "ls", "source": "desktop", "root_index": 0, "rel": "../etc"}).encode() + b"\n",
    json.dumps({"v": 1, "verb": "ls", "source": "desktop", "root_index": 0, "rel": "/etc"}).encode() + b"\n",
    json.dumps({"v": 1, "verb": "ls", "source": "desktop", "root_index": 0, "rel": "a\nb"}).encode() + b"\n",
    json.dumps({"v": 1, "verb": "ls", "source": "desktop", "root_index": 0, "rel": "", "cursor": "-1"}).encode() + b"\n",
    json.dumps({"v": 1, "verb": "ls", "source": "desktop", "root_index": 0, "rel": "", "cursor": 5}).encode() + b"\n",
    json.dumps({"v": 1, "verb": "ls", "source": "desktop", "root_index": 0, "rel": "", "cursor": "20001"}).encode() + b"\n",
    json.dumps({"v": 1, "verb": "preview", "source": "desktop", "root_index": 0, "rel": ""}).encode() + b"\n",
    json.dumps({"v": 1, "verb": "preview", "source": "desktop", "root_index": 0, "rel": "a", "cursor": "0"}).encode() + b"\n",
    json.dumps({"v": 1, "verb": "ls", "source": "desktop", "root_index": 0, "rel": "", "pct": "x"}).encode() + b"\n",
    json.dumps({"v": 1, "verb": "ls", "source": "desktop", "root_index": 0, "rel": "a" * 9000}).encode() + b"\n",
    b'{"v": 1, "verb": "ls", "source": "desktop", "root_index": 0, "rel": ""}',                       # no newline
])
def test_a_request_is_checked_before_anything_runs(host: Host, raw: bytes) -> None:
    assert host.ask(None, raw=raw) == {"ok": False, "error": "invalid"}
    assert host.calls() == []


def test_an_unknown_computer_is_not_enrolled_and_nothing_runs(host: Host) -> None:
    assert host.ask({"v": 1, "verb": "ls", "source": "laptop", "root_index": 0, "rel": ""}) == {
        "ok": False, "error": "not_enrolled"}
    assert host.calls() == []


@pytest.mark.parametrize("fault", ["not_running", "no_account", "crash", "garbage", "two_lines", "odd_code", "huge"])
def test_when_the_host_side_fails_the_answer_is_host_unavailable(host: Host, monkeypatch: pytest.MonkeyPatch,
                                                                 fault: str, capfd: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("TEST_LIVE_PCT_FAULT", fault)
    assert host.ls("projects") == {"ok": False, "error": "host_unavailable"}
    assert "code-vault-live: host_unavailable:" in capfd.readouterr().err      # the reason goes to the journal


@pytest.mark.parametrize("broken", ["snap_json", "ctid", "root"])
def test_when_the_hosts_own_files_are_unusable_nothing_runs(host: Host, broken: str) -> None:
    if broken == "snap_json":
        host.snap.write_text("{")
    elif broken == "ctid":
        host.snap.write_text(json.dumps({"ctid": "120; reboot", "sources": {"desktop": {}}}))
    else:
        (host.web / "sources" / "desktop.json").unlink()
    assert host.ls("projects") == {"ok": False, "error": "host_unavailable"}
    assert host.calls() == []


@pytest.mark.parametrize("unreadable, saved, refused", [
    ("config", True, True), ("status", False, True), ("status", True, False)],
    ids=["saved_selection", "status_with_nothing_saved", "status_with_a_saved_selection"])
def test_a_selection_that_cannot_be_told_is_never_taken_for_nothing_saved(
        host: Host, capfd: pytest.CaptureFixture[str], unreadable: str, saved: bool, refused: bool) -> None:
    """Review N2: a saved selection that cannot be read is not "nothing saved" (the listing would be judged against
    no units); with nothing saved, neither is a status that cannot be read (its globals are the computer's own).
    With a saved selection the status is not needed."""
    if not saved:
        (host.web / "config" / "desktop.json").unlink()
    (host.web / unreadable / "desktop.json").write_bytes(b"{" + b" " * cvc.MAX_WEB_FILE_BYTES + b"}")
    out = host.ls("projects")
    if refused:
        assert out == {"ok": False, "error": "host_unavailable"} and host.calls() == []
        assert "unreadable" in capfd.readouterr().err
    else:
        assert out["ok"] is True and host.calls()[0]["stdin"] == {"selection": cvc.canonical_selection(SELECTION, root="/data")[0]}


def test_a_container_that_does_not_answer_in_time_is_a_timeout(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host.live.cvc, "LIVE_HOST_SECONDS", 1)
    monkeypatch.setenv("TEST_LIVE_PCT_FAULT", "sleep:5")
    started = time.monotonic()
    assert host.ls("projects") == {"ok": False, "error": "timeout"}
    assert time.monotonic() - started < 4


def test_each_layer_of_a_live_request_waits_longer_than_everything_below_it() -> None:
    """Review st3 N3: one budget, in common, from the inside out.  code-vault-live reads the request, waits for a
    slot and runs pct exec; all of that counts toward the gate's deadline, and vault_web waits longer than the gate.
    The scripts take their values from it rather than keeping their own."""
    from vault_web import gate as gate_client

    live = load_script_module(LIVE_PATH, "code_vault_live_budget")
    sync = load_script_module(LIVE_PATH.parent / "code-vault-sync", "code_vault_sync_budget")
    assert (live.REQUEST_READ_SECONDS, live.WAIT_SECONDS) == (cvc.LIVE_READ_SECONDS, cvc.LIVE_QUEUE_SECONDS)
    assert sync.BROWSE_SECONDS == cvc.LIVE_CONTAINER_SECONDS < cvc.LIVE_HOST_SECONDS
    assert cvc.LIVE_HOST_TOTAL_SECONDS == cvc.LIVE_READ_SECONDS + cvc.LIVE_QUEUE_SECONDS + cvc.LIVE_HOST_SECONDS
    assert cvc.LIVE_HOST_TOTAL_SECONDS < cvc.LIVE_GATE_SECONDS < cvc.LIVE_WEB_SECONDS == gate_client.Gate("x").timeout
    gate_src = (LIVE_PATH.parent / "code-vault-gate").read_text()
    assert "deadline = time.monotonic() + cvc.LIVE_GATE_SECONDS" in gate_src, "the gate's deadline is for the whole exchange"


def test_two_at_a_time_per_computer_four_in_all_eight_waiting() -> None:
    live = load_script_module(LIVE_PATH, "code_vault_live_limits")
    lim = live.Limits()
    assert lim.acquire("a") and lim.acquire("a")
    assert not lim.acquire("a", wait=0.05)                 # a third for the same computer waits, then is busy
    assert lim.acquire("b") and lim.acquire("b")
    assert not lim.acquire("c", wait=0.05)                 # four in all
    lim.release("a")
    assert lim.acquire("c", wait=0.05)
    got: list[bool] = []
    waiters = [threading.Thread(target=lambda: got.append(lim.acquire("d", wait=2))) for _ in range(8)]
    for t in waiters:
        t.start()
    deadline = time.monotonic() + 5
    while lim.waiting < 8 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert lim.waiting == 8 and not lim.acquire("e", wait=2)   # a ninth waiter is turned away at once
    for name in ("a", "b", "b", "c"):
        lim.release(name)
    for t in waiters:
        t.join()
    assert got.count(True) == 2 and got.count(False) == 6   # two get in (per computer), the rest time out


def test_a_third_request_for_one_computer_is_busy_through_the_socket(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host.live, "WAIT_SECONDS", 0.3)
    monkeypatch.setenv("TEST_LIVE_PCT_FAULT", "sleep:1.5")
    answers: list[dict[str, Any]] = []
    threads = [threading.Thread(target=lambda: answers.append(host.ls("projects"))) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(a["ok"] for a in answers) == [False, True, True]
    assert {"ok": False, "error": "busy"} in answers


@pytest.fixture()
def page(host: Host, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The page service (vault_web) and the real gate on top of this code-vault-live: the whole live chain."""
    from test_vault_known_issues import T0
    from test_vault_web import Web

    monkeypatch.setenv("CODE_VAULT_LIVE_SOCKET", host.sock)
    web = Web(host.root, monkeypatch, host.web, None, T0)
    yield web
    web.close()


def _live(b: Any, verb: str, **q: str) -> tuple[int, dict[str, Any]]:
    from urllib.parse import urlencode

    return b.get(f"/api/live/{verb}?" + urlencode({"source": "desktop", "root": "0", **q}))


def test_the_page_browses_live_through_the_gate_and_code_vault_live(host: Host, page: Any) -> None:
    """vault_web -> code-vault-gate -> code-vault-live -> pct (fake) -> code-vault-sync browse (real rsync, rrsync):
    what the container answers reaches the page as it is, every answer and every refusal in the form and with the
    status of vault_web/contract.py (checked on each call by Browser.call)."""
    # What the host knows: the saved selection applied by a round, the sizes it measured, and one snapshot in the
    # mirror that still has projects/old (unchecked: its last version stays) but never had projects/dist (.gitignore).
    applied = cvc.canonical_selection(SELECTION, root="/data")[0]
    host.write("status", {"source": "desktop", "applied_revision": 3, "applied_selection": applied,
                          "effective_config": {"root": "/data"},
                          "selected_sizes": {"/data/projects": {"bytes": 4096, "files": 9, "at": "2026-12-13T10:00:00Z"}}})
    snap_dir = host.root / "mirror" / ".zfs" / "snapshot" / "code-20261213-100000" / "data" / "projects"
    for rel in ("old/v1.zip", "app/main.py"):
        (snap_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (snap_dir / rel).write_text("x")
    snap = json.loads(host.snap.read_text())
    snap["sources"]["desktop"]["mountpoint"] = str(host.root / "mirror")
    host.snap.write_text(json.dumps(snap))

    b = page.browser().login()
    status, got = _live(b, "ls", path="projects")
    direct = host.ls("projects")
    assert status == 200 and {k: v for k, v in got.items() if k not in ("entries", "history_complete")} == {
        k: v for k, v in direct.items() if k not in ("ok", "entries")} and got["next_cursor"] is None
    assert got["history_complete"] is True, "what only the host knows: whether the history marks are complete"
    assert [{k: v for k, v in e.items() if k != "sync_state"} for e in got["entries"]] == direct["entries"], \
        "the container's answer as it is, with what only the host knows added"
    states = {e["name"]: e["sync_state"] for e in got["entries"]}
    assert (states["app"], states["old"], states["dist"], states["a[1].log"]) == ("active", "stopped", "none", "none")
    root = {e["name"]: e for e in _live(b, "ls", path="")[1]["entries"]}
    assert root["projects"]["stats"] == {"bytes": 4096, "files": 9, "at": "2026-12-13T10:00:00Z"}
    assert (root["projects"]["sync_state"], root["README.md"]["sync_state"]) == ("active", "none")
    assert _live(b, "ls", path="")[0] == 200 and _live(b, "ls", path="projects", cursor="0")[1] == got
    status, shown = _live(b, "preview", path="projects/app/main.py")
    assert status == 200 and (shown["kind"], shown["text"]) == ("text", "print('hello')\n")
    status, sel = b.get("/api/selection?source=desktop")
    assert status == 200 and (sel["revision"], sel["selection"]) == (3, cvc.canonical_selection(SELECTION, root="/data")[0])
    assert b.get("/api/overview")[0] == 200
    calls = len(host.calls())

    for (verb, q), (status, code) in {
            ("ls", (("path", "projects/gone"),)): (404, "not_found"),
            ("ls", (("path", "latest"),)): (400, "is_link"),
            ("ls", (("path", "projects/../etc"),)): (422, "invalid"),
            ("ls", (("path", "/etc"),)): (422, "invalid"),
            ("ls", (("path", "projects"), ("root", "1"))): (422, "invalid"),
            ("ls", (("path", "projects"), ("cursor", "x"))): (422, "invalid"),
            ("preview", (("path", ""),)): (422, "invalid"),
            ("ls", (("path", "projects"), ("source", "laptop"))): (404, "not_enrolled")}.items():
        got_status, body = _live(b, verb, **dict(q))
        assert (got_status, body["error"]["code"]) == (status, code), (verb, q, body)
    assert len(host.calls()) == calls + 2, "only the two the container had to answer reached it"


def test_the_live_listing_is_answered_whatever_the_newest_time_point_holds_at_that_place(
        host: Host, page: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review st3 B1 and N1: the newest time point only adds `stopped`, so the live listing is answered whatever it
    holds there.  A place that was a file then (projects/old) or a link (notes) and is a folder now has no history
    children: complete, every item none.  One that is there but cannot be read (restore) is not taken for empty:
    history_complete is false (the page says the marks are incomplete) and the items are none.  A history listing
    cut at the gate's cap is incomplete when a name on the page is not in it."""
    applied = cvc.canonical_selection(SELECTION, root="/data")[0]
    host.write("status", {"source": "desktop", "applied_revision": 3, "applied_selection": applied,
                          "effective_config": {"root": "/data"}})
    hist = host.root / "mirror" / ".zfs" / "snapshot" / "code-20261213-100000" / "data"
    (hist / "projects").mkdir(parents=True)
    (hist / "projects" / "old").write_text("a file then")
    os.symlink("projects", hist / "notes")
    (hist / "restore").mkdir()
    (hist / "restore" / "r.txt").write_text("then")
    host.pc.put("restore/r.txt", "now")
    snap = json.loads(host.snap.read_text())
    snap["sources"]["desktop"]["mountpoint"] = str(host.root / "mirror")
    host.snap.write_text(json.dumps(snap))
    b = page.browser().login()

    def marks(path: str) -> tuple[bool, dict[str, str]]:
        status, got = _live(b, "ls", path=path)
        assert status == 200, (path, got)
        return got["history_complete"], {e["name"]: e["sync_state"] for e in got["entries"]}

    assert marks("projects/old") == (True, {"v1.zip": "none"}), "a file then, a folder now"
    complete, notes = marks("notes")
    assert complete and notes["other.txt"] == notes["sub.log"] == "none" and notes["todo.md"] == "active", "a link then"
    assert marks("restore") == (True, {"r.txt": "stopped"})
    (hist / "restore").chmod(0)
    try:
        assert marks("restore") == (False, {"r.txt": "none"}), "cannot be read is not empty"
    finally:
        (hist / "restore").chmod(0o755)
    (hist / "restore" / "s.txt").write_text("then")
    host.pc.put("restore/s.txt", "now")
    assert marks("restore") == (True, {"r.txt": "stopped", "s.txt": "stopped"})
    cap = page.gate.MAX_LIST_ENTRIES
    monkeypatch.setattr(page.gate, "MAX_LIST_ENTRIES", 1)
    complete, cut = marks("restore")
    assert not complete and sorted(cut.values()) == ["none", "stopped"], "cut at the cap, one of the two not listed"
    monkeypatch.setattr(page.gate, "MAX_LIST_ENTRIES", cap)
    assert marks("projects/app")[0] is True, "not in the newest time point, which is still there: complete"
    snap["sources"]["desktop"]["mountpoint"] = str(host.root / "no-mirror")
    host.snap.write_text(json.dumps(snap))
    assert marks("restore") == (False, {"r.txt": "none", "s.txt": "none"}), "no mirror: not taken for empty (st3r N8)"


def test_a_cut_history_listing_counts_as_complete_when_every_name_on_the_page_is_in_it() -> None:
    """N1: only the names on this page are asked about; a cut listing that has all of them is a complete answer."""
    from vault_web import service

    class CutGate:
        def get(self, route: str, **_q: str) -> dict[str, Any]:
            return {"/v1/sources": {"sources": [{"name": "desktop", "info": {"root": "/data"}, "status": {}}]},
                    "/v1/snapshots": {"snapshots": ["code-20261213-100000"]}}.get(
                route, {"entries": [{"name": "a", "type": "file"}], "truncated": True})

    svc = service.Service(CutGate(), None)  # type: ignore[arg-type]
    src = {"name": "desktop", "status": {}}
    assert svc._latest_names(src, "/data/x", {"a"}) == ({"a"}, True)
    assert svc._latest_names(src, "/data/x", {"a", "b"}) == ({"a"}, False)


def test_the_history_marks_are_complete_only_when_the_time_points_were_read_and_a_missing_place_confirmed() -> None:
    """Review st3r N8 (coordinator's ruling): no time point set (no mirror on the host, its snapshot folder unreadable)
    is not "nothing in the history": incomplete.  No time point yet is complete.  A 404 for the place in the newest
    time point is a missing place only when that time point is still there afterwards; gone, or the set unreadable
    then: incomplete."""
    from vault_web import service
    from vault_web.gate import GateError

    snap = "code-20261213-100000"

    class HistoryGate:
        def __init__(self, answers: list[Any]) -> None:
            self.answers = answers     # /v1/snapshots, one per call: names, or the GateError the gate sends

        def get(self, route: str, **_q: str) -> dict[str, Any]:
            if route == "/v1/sources":
                return {"sources": [{"name": "desktop", "info": {"root": "/data"}, "status": {}}]}
            if route == "/v1/snapshots":
                answer = self.answers.pop(0)
                if isinstance(answer, GateError):
                    raise answer
                return {"snapshots": answer}
            raise GateError(404, "not found")          # /v1/ls: the place is not in the newest time point

    for answers, complete in (([GateError(404, "not found")], False),        # no mirror
                              ([GateError(403, "cannot open")], False),       # its snapshot folder unreadable
                              ([[]], True),                                   # no time point yet
                              ([[snap], [snap]], True),                       # the place is not in it
                              ([[snap], []], False),                          # the time point went in between
                              ([[snap], GateError(404, "not found")], False)):
        svc = service.Service(HistoryGate(list(answers)), None)  # type: ignore[arg-type]
        assert svc._latest_names({"name": "desktop", "status": {}}, "/data/x", {"a"}) == (set(), complete), answers


def test_when_live_browsing_fails_on_the_host_the_page_gets_the_contracts_code(
        host: Host, page: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    b = page.browser().login()
    monkeypatch.setenv("TEST_LIVE_PCT_FAULT", "not_running")
    assert _live(b, "ls", path="projects") == (502, {"ok": False, "error": {
        "code": "host_unavailable", "message": "宿主机暂时没有响应"}}), "the container's English reason stays in the journal"
    monkeypatch.setattr(host.live.cvc, "LIVE_HOST_SECONDS", 1)
    monkeypatch.setenv("TEST_LIVE_PCT_FAULT", "sleep:5")
    status, body = _live(b, "ls", path="projects")
    assert (status, body["error"]["code"]) == (504, "timeout")
    monkeypatch.delenv("TEST_LIVE_PCT_FAULT")
    host.close()                                       # code-vault-live is not running
    status, body = _live(b, "preview", path="projects/app/main.py")
    assert (status, body["error"]["code"]) == (502, "host_unavailable")


def test_with_no_root_known_the_page_browses_nothing_and_says_why(host: Host, page: Any) -> None:
    """Coordinator's ruling: no "/" stands in for a root nobody knows (no enrolment record, no round yet). The overview
    shows no root and the state failed; live listing and preview are refused by the page itself with the same code and
    text as the selection, before the host is asked (the host would refuse too, as host_unavailable)."""
    (host.web / "sources" / "desktop.json").unlink()
    b = page.browser().login()
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["name"], c["roots"], c["state"], c["reason"]) == ("desktop", [], "failed", cvc.NO_ROOT_TEXT)
    refused = (422, {"ok": False, "error": {"code": "host_refused", "message": cvc.NO_ROOT_TEXT}})
    assert _live(b, "ls", path="") == refused
    assert _live(b, "ls", path="projects") == refused
    assert _live(b, "preview", path="projects/app/main.py") == refused
    assert b.get("/api/selection?source=desktop") == refused
    assert host.calls() == []
    host.write("sources", {"root": "/data", "host": "192.0.2.10", "port": 22})
    status, body = _live(b, "ls", path="")
    assert (status, body["path"]) == (200, "") and host.calls()[0]["argv"][-4:] == ["--rel", "", "--cursor", "0"]


def test_the_units_put_the_socket_where_the_gate_asks_for_the_gates_group_only() -> None:
    deploy = Path(__file__).resolve().parent.parent / "deploy" / "pve"
    sock = (deploy / "code-vault-live.socket").read_text()
    lines = {line.split("=", 1)[0]: line.split("=", 1)[1] for line in sock.splitlines() if "=" in line and not line.startswith("#")}
    assert (lines["ListenStream"], lines["SocketUser"], lines["SocketGroup"], lines["SocketMode"]) == (
        cvc.LIVE_SOCKET, "root", "cvgate", "0660")
    assert "Group=cvgate" in (deploy / "code-vault-gate.service").read_text(), "the gate runs in that group"
    settings = {line.split("=", 1)[0] for line in (deploy / "code-vault-live.service").read_text().splitlines()
                if "=" in line and not line.startswith("#")}
    assert "ExecStart=/usr/bin/python3 -B /usr/local/sbin/code-vault-live\n" in (deploy / "code-vault-live.service").read_text()
    assert not settings & {"User", "PrivateNetwork", "RestrictAddressFamilies"}, "root, and pct needs LXC's command socket"


@pytest.mark.parametrize("bad", ["", "data", "/", "/data/", 5, None])
def test_an_enrolment_record_whose_root_is_not_valid_is_no_root_for_the_page_or_the_host(host: Host, page: Any,
                                                                                          bad: Any) -> None:
    """Review st3rr U5: the same rule (common.source_root) on both sides.  The page refuses before it asks the host;
    code-vault-live, asked directly, refuses too and starts nothing in the container.  The last round's root does not
    stand in for the record's."""
    host.write("status", {"effective_config": {"root": "/data"}})
    host.write("sources", {"root": bad, "host": "192.0.2.10", "port": 22})
    b = page.browser().login()
    c = b.get("/api/overview")[1]["computers"][0]
    assert (c["roots"], c["state"], c["reason"]) == ([], "failed", cvc.NO_ROOT_TEXT)
    assert _live(b, "ls", path="") == (422, {"ok": False, "error": {"code": "host_refused", "message": cvc.NO_ROOT_TEXT}})
    assert host.ls("")["error"] == host.ls("projects")["error"] == "host_unavailable"
    assert host.calls() == []
    host.write("sources", {"root": "/data", "host": "192.0.2.10", "port": 22})
    assert _live(b, "ls", path="")[0] == 200


def test_systemd_passes_the_socket_and_a_hand_started_one_is_root_only(tmp_path: Path) -> None:
    """code-vault-live.socket creates the socket (root:cvgate 0660) and passes it as fd 3; started by hand it
    binds its own, 0600."""
    SOCK_DIR.mkdir(parents=True, exist_ok=True)
    path = str(SOCK_DIR / f"act-{os.getpid()}.sock")
    launcher = ("import os, socket, sys\n"
                "s = socket.socket(socket.AF_UNIX); s.bind(sys.argv[1]); os.chmod(sys.argv[1], 0o660); s.listen()\n"
                "os.dup2(s.fileno(), 3) if s.fileno() != 3 else os.set_inheritable(3, True)\n"
                "os.environ.update(LISTEN_FDS='1', LISTEN_PID=str(os.getpid()))\n"
                "os.execv(sys.executable, [sys.executable, '-B', sys.argv[2]])\n")
    snap = tmp_path / "snap.json"
    snap.write_text(json.dumps({"ctid": 120, "sources": {}}))
    env = {"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1", "CODE_VAULT_SNAP_CONFIG": str(snap),
           "PCT_BIN": "/bin/false"}
    proc = subprocess.Popen([sys.executable, "-c", launcher, path, str(LIVE_PATH)], env=env)
    try:
        deadline = time.monotonic() + 10
        answer = None
        while answer is None and time.monotonic() < deadline:
            try:
                with socket.socket(socket.AF_UNIX) as s:
                    s.settimeout(5)
                    s.connect(path)
                    s.sendall(json.dumps({"v": 1, "verb": "ls", "source": "desktop", "root_index": 0, "rel": ""}).encode()
                              + b"\n")
                    answer = json.loads(s.makefile("rb").readline())
            except (FileNotFoundError, ConnectionRefusedError):
                time.sleep(0.05)
        assert answer == {"ok": False, "error": "not_enrolled"}
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o660      # systemd's socket, untouched
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        os.unlink(path)
    live = load_script_module(LIVE_PATH, "code_vault_live_by_hand")
    path = str(SOCK_DIR / f"hand-{os.getpid()}.sock")
    server = live.make_server(path, "/bin/false")
    try:
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    finally:
        server.server_close()
        os.unlink(path)


def test_diff_verb_uses_zfs_diff_with_escaping_renames_pagination_truncation_unknown_and_cache(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Phase 1: code-vault-live verb=diff runs read-only zfs list + zfs diff -H -F, handles renames,
    octal escapes, sensitivity, truncation, unknown rounds, pagination, root bounds and LRU caching."""
    import fakezfs
    from conftest import FAKEZFS_BIN

    state_file = tmp_path / "zfs.json"
    ds = "tank/vault/desktop"
    mp = "/tank/vault/desktop"
    st = fakezfs.init_state(str(state_file))
    fakezfs.add_dataset(st, ds, mountpoint=mp)
    s1 = "code-20261213T100000Z-aaaa0001"
    s2 = "code-20261213T102000Z-aaaa0002"
    s3 = "code-20261213T104000Z-aaaa0003"
    s4 = "code-20261213T110000Z-aaaa0004"
    s5 = "code-20261213T112000Z-aaaa0005"
    # Give s4 a lower creation wallclock than s3 to prove ordering follows createtxg, not wallclock.
    fakezfs.add_snapshot(st, ds, s1, creation=1765620000, createtxg=101)
    fakezfs.add_snapshot(st, ds, s2, creation=1765621200, createtxg=102)
    fakezfs.add_snapshot(st, ds, s3, creation=1765622400, createtxg=103)
    fakezfs.add_snapshot(st, ds, s4, creation=1765622000, createtxg=104)
    fakezfs.add_snapshot(st, ds, s5, creation=1765624800, createtxg=105)
    st["datasets"][ds]["diffs"] = {
        # s4..s5: normal add/mod/del/rename (including rsync -/+ atomic replacement, Chinese + space, sensitive .env, boundary rename)
        f"{s4}..{s5}": [
            {"op": "M", "type": "/", "path": f"{mp}/data/projects"},  # directory noise -> skipped
            {"op": "+", "type": "F", "path": f"{mp}/data/projects/中文 目录/说明.md"},
            {"op": "-", "type": "F", "path": f"{mp}/data/projects/.env"},   # rsync temp-and-rename replacement -> folds to mod!
            {"op": "+", "type": "F", "path": f"{mp}/data/projects/.env"},
            {"op": "-", "type": "F", "path": f"{mp}/data/projects/old.txt"},
            {"op": "R", "type": "F", "path": f"{mp}/data/projects/a.py", "new_path": f"{mp}/data/projects/b.py"},
            {"op": "R", "type": "F", "path": f"{mp}/data/other/in.txt", "new_path": f"{mp}/data/projects/moved_in.txt"},
            {"op": "R", "type": "F", "path": f"{mp}/data/projects/moved_out.txt", "new_path": f"{mp}/data/other/out.txt"},
            {"op": "+", "type": "F", "path": f"{mp}/data/unrelated/x.txt"},
        ],
        # s3..s4: no change inside /data/projects (only /data/unrelated)
        f"{s3}..{s4}": [{"op": "+", "type": "F", "path": f"{mp}/data/unrelated/y.txt"}],
        # s2..s3: truncated (>50 changes)
        f"{s2}..{s3}": [{"op": "+", "type": "F", "path": f"{mp}/data/projects/batch/f-{i:03d}.txt"} for i in range(65)],
        # s1..s2: will fail via fail_rule -> unknown
    }
    st["fail_rules"].append({"cmd": "diff", "target": f"{ds}@{s1}", "rc": 1, "stderr": "injected diff error"})
    fakezfs.save_state(str(state_file), st)

    web = tmp_path / "web"
    (web / "sources").mkdir(parents=True)
    (web / "sources" / "desktop.json").write_text(json.dumps({"root": "/data", "host": "192.0.2.10", "port": 22}))
    snap_cfg = tmp_path / "snap.json"
    snap_cfg.write_text(json.dumps({"ctid": 120, "sources": {"desktop": {"dataset": ds, "mountpoint": mp}}}))
    monkeypatch.setenv("FAKEZFS_STATE", str(state_file))
    monkeypatch.setenv("ZFS_BIN", FAKEZFS_BIN)
    monkeypatch.setenv("CODE_VAULT_SNAP_CONFIG", str(snap_cfg))
    monkeypatch.setenv("CODE_VAULT_WEB_DIR", str(web))

    live = load_script_module(LIVE_PATH, "code_vault_live_diff_test")
    SOCK_DIR.mkdir(parents=True, exist_ok=True)
    sock_path = str(SOCK_DIR / f"diff-{os.getpid()}.sock")
    srv = live.make_server(sock_path, "/bin/false", FAKEZFS_BIN)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def ask(req: dict[str, Any]) -> dict[str, Any]:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(15)
            s.connect(sock_path)
            s.sendall(json.dumps(req).encode() + b"\n")
            s.shutdown(socket.SHUT_WR)
            return json.loads(s.makefile("rb").readline())

    try:
        # Page 1 with limit=2: scans s5 (ok, 6 changes), s4 (empty), s3 (ok, 65 truncated to 50) -> has_more=True (s2 left)
        r1 = ask({"v": 1, "verb": "diff", "source": "desktop", "path": "/data/projects", "limit": 2})
        assert r1["ok"] is True and r1["scanned"] == 3 and r1["has_more"] is True and r1["next_before"] == s3
        assert len(r1["rounds"]) == 2
        rd5, rd3 = r1["rounds"]
        assert (rd5["snap"], rd5["prev_snap"], rd5["status"], rd5["total"], rd5["truncated"]) == (s5, s4, "ok", 6, False)
        by_path = {c["path"]: c for c in rd5["changes"]}
        assert by_path[".env"] == {"path": ".env", "op": "mod", "sensitive": True}
        assert by_path["中文 目录/说明.md"] == {"path": "中文 目录/说明.md", "op": "add", "sensitive": False}
        assert by_path["b.py"] == {"path": "b.py", "op": "rename", "old_path": "a.py", "sensitive": False}
        assert by_path["moved_in.txt"] == {"path": "moved_in.txt", "op": "add", "sensitive": False}
        assert by_path["moved_out.txt"] == {"path": "moved_out.txt", "op": "del", "sensitive": False}
        assert by_path["old.txt"] == {"path": "old.txt", "op": "del", "sensitive": False}
        assert (rd3["snap"], rd3["prev_snap"], rd3["total"], rd3["truncated"], len(rd3["changes"])) == (s3, s2, 65, True, 50)

        # Page 2 using next_before=s3: scans s2 -> injected error -> unknown (never treated as empty!)
        r2 = ask({"v": 1, "verb": "diff", "source": "desktop", "path": "/data/projects", "before": s3, "limit": 2})
        assert r2["ok"] is True and r2["scanned"] == 1 and r2["has_more"] is False and r2["next_before"] is None
        assert len(r2["rounds"]) == 1
        assert r2["rounds"][0]["status"] == "unknown" and r2["rounds"][0]["total"] is None and r2["rounds"][0]["reason"]

        # Cache hit test: querying a subfolder under /data/projects for s5..s3 must NOT re-run `zfs diff`!
        hist_before = [h for h in fakezfs.load_state(str(state_file))["history"] if h and h[0] == "diff"]
        r_sub = ask({"v": 1, "verb": "diff", "source": "desktop", "path": "/data/projects/中文 目录", "limit": 1})
        hist_after = [h for h in fakezfs.load_state(str(state_file))["history"] if h and h[0] == "diff"]
        assert r_sub["ok"] is True and len(r_sub["rounds"]) == 1
        assert r_sub["rounds"][0]["changes"] == [{"path": "说明.md", "op": "add", "sensitive": False}]
        assert len(hist_after) == len(hist_before), "immutable snapshot pair must hit LRU cache"

        # Empty result for folder with no changes
        r_empty = ask({"v": 1, "verb": "diff", "source": "desktop", "path": "/data/nothing", "limit": 2})
        assert r_empty["ok"] is True and r_empty["rounds"] == [r2["rounds"][0]]  # only the unknown s2 round surfaces!

        # Security: outside_root and invalid requests refused without invoking zfs
        assert ask({"v": 1, "verb": "diff", "source": "desktop", "path": "/etc/shadow"}) == {"ok": False, "error": "outside_root"}
        assert ask({"v": 1, "verb": "diff", "source": "desktop", "path": "/data/../etc"}) == {"ok": False, "error": "invalid"}
        assert ask({"v": 1, "verb": "diff", "source": "desktop", "path": "/data/projects", "before": "code-20260101T000000Z-deadbeef"}) == {"ok": False, "error": "not_found"}
    finally:
        srv.shutdown()
        srv.server_close()
        os.unlink(sock_path)


def test_one_history_request_finishes_inside_code_vault_live_s_own_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review p1 (non-blocking #2): zfs list and every zfs diff of one history page share one budget inside
    LIVE_HOST_SECONDS, so the gate never cuts off an answer on its way.  A round that the page has no time left for is
    not marked unknown: the page stops before it and the next page starts at it."""
    from types import SimpleNamespace

    live = load_script_module(LIVE_PATH, "code_vault_live_diff_budget")
    assert live.DIFF_TIMEOUT_SECONDS <= live.DIFF_BUDGET_SECONDS < cvc.LIVE_HOST_SECONDS
    snaps = [(f"code-20261215T{h:02d}0000Z-0000000{h}", 1797300000 + h * 3600) for h in range(1, 6)]
    clock = [100.0]
    monkeypatch.setattr(live, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(live, "dataset_of", lambda name: ("tank/vault/desktop", "/mnt/desktop"))
    monkeypatch.setattr(live.cvc, "web_source_root", lambda name: "/data")
    monkeypatch.setattr(live, "_list_snapshots", lambda zfs_bin, dataset, timeout: snaps)
    req = {"source": "desktop", "path": "/data", "before": None, "limit": 20}

    def pairs_taking(seconds: float) -> list[float]:
        seen: list[float] = []

        def fake_pair(zfs_bin, dataset, mountpoint, prev_snap, cur_snap, cache, timeout):  # noqa: ANN001, ANN202
            seen.append(timeout)
            clock[0] += min(timeout, seconds)
            if timeout < seconds:
                return "out_of_time", None
            return "ok", [("mod", "/data/a.txt", None)]

        monkeypatch.setattr(live, "_diff_pair", fake_pair)
        return seen

    clock[0] = 100.0
    seen = pairs_taking(9)
    res = live.run_diff("zfs", req, None)
    assert clock[0] - 100.0 <= live.DIFF_BUDGET_SECONDS, (clock[0], seen)
    assert [r["snap"] for r in res["rounds"]] == [snaps[4][0], snaps[3][0]] and res["scanned"] == 2, res
    assert res["has_more"] is True and res["next_before"] == snaps[3][0], res   # the next page asks for snaps[2] again

    clock[0] = 100.0
    seen = pairs_taking(60)                     # not even the first round fits: it says why, the page moves on
    res = live.run_diff("zfs", req, None)
    assert clock[0] - 100.0 <= cvc.LIVE_HOST_SECONDS, (clock[0], seen)
    assert [(r["snap"], r["status"]) for r in res["rounds"]] == [(snaps[4][0], "unknown")], res
    assert res["has_more"] is True and res["next_before"] == snaps[4][0], res
