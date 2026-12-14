"""Part B: root-side handling of what the PVE web page asks for (code-vault-intake).

Red lines covered here:
  * the page can only change synced directories/excludes, ask for a backup, or add a computer;
  * nothing it sends can delete a snapshot, release a hold or touch retention;
  * removing a directory only stops future syncs; existing snapshots stay;
  * a computer name that is already registered is never re-keyed or taken over.
"""

from __future__ import annotations

import ast
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

import fakezfs
from conftest import SYSTEM_DIR, load_script_module, read_json, write_json
from test_vault_known_issues import T0
from test_vault_day_uncertain import _zfs_snaps
from test_vault_report_order import _run_routed_snap, _setup_routed_env

INTAKE_PATH = SYSTEM_DIR / "code-vault-intake"
HOST_KEY = "ssh-ed25519 " + "A" * 68
OTHER_KEY = "ssh-ed25519 " + "B" * 68

FAKE_PCT = r'''#!/usr/bin/python3
import json, os, sys
state_path = os.environ["FAKEPCT_STATE"]
st = json.load(open(state_path))
a = sys.argv[1:]
st["calls"].append(a[:1] + (a[7:] if a[0] == "exec" else a[2:]))
out = ""
if a[0] == "config":
    out = st["conf"]
elif a[0] == "set":
    st["conf"] += f"{a[2][1:]}: {a[3]}\n"
elif a[0] == "reboot":
    pass
elif a[0] == "exec":
    assert a[2:5] == ["--", "/bin/bash", "-c"] and a[6] == "code-vault-enroll", a
    verb, rest = a[7], a[8:]
    if verb == "user":
        st["users"].setdefault(rest[0], {"uid": rest[1], "pull": "ssh-ed25519 " + "P" * 68 + " code-vault-pull:%s@ct" % rest[0],
                                         "report": "ssh-ed25519 " + "R" * 68 + " code-vault-report:%s@ct" % rest[0]})
        out = st["users"][rest[0]]["pull"] + "\n" + st["users"][rest[0]]["report"] + "\n"
    elif verb == "pubkeys":
        out = st["users"][rest[0]]["pull"] + "\n" + st["users"][rest[0]]["report"] + "\n"
    elif verb == "write-known-hosts":
        st["known_hosts"][rest[0]] = sys.stdin.read()
    elif verb == "read-known-hosts":
        out = st["known_hosts"].get(rest[0], "")
    elif verb == "read-sync":
        out = json.dumps(st["sync"])
    elif verb == "write-sync":
        st["sync"] = json.loads(sys.stdin.read())
    elif verb == "ip":
        out = "192.168.1.50 fd00::50 \n"
    else:
        sys.exit(2)
else:
    sys.exit(2)
json.dump(st, open(state_path, "w"))
sys.stdout.write(out)
'''

FAKE_ZFS = r'''#!/usr/bin/python3
import json, os, sys
state_path = os.environ["FAKEPCT_STATE"]
st = json.load(open(state_path))
a = sys.argv[1:]
st["zfs_calls"].append(a)
rc = 0
if a[0] == "list":
    rc = 0 if a[-1] in st["datasets"] else 1
elif a[0] == "create":
    st["datasets"].append(a[-1])
    mp = [x.split("=", 1)[1] for x in a if x.startswith("mountpoint=")][0]
    os.makedirs(mp, exist_ok=True)
json.dump(st, open(state_path, "w"))
sys.exit(rc)
'''

FAKE_SYSTEMCTL = '#!/bin/sh\necho "$@" >> "$FAKEPCT_STATE.systemctl"\n'


class Host:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp = tmp_path
        self.web = tmp_path / "web"
        (self.web / "queue").mkdir(parents=True)
        self.parent = str(tmp_path / "vault" / "sources").lstrip("/")
        self.state = tmp_path / "fake-state.json"
        write_json(self.state, {"calls": [], "zfs_calls": [], "datasets": [f"{self.parent}/desktop"], "users": {
            "desktop": {"uid": "1001", "pull": "ssh-ed25519 " + "p" * 68, "report": "ssh-ed25519 " + "r" * 68}},
            "known_hosts": {"desktop": f"192.168.1.10 {HOST_KEY}\n"},
            "conf": f"arch: amd64\nmp0: /{self.parent}/desktop,mp=/mirror/desktop\n",
            "sync": {"state_dir": "/var/lib/code-vault-sync", "sources": [{"name": "desktop", "host": "192.168.1.10"}]}})
        self.snap_json = tmp_path / "snap.json"
        write_json(self.snap_json, {"ctid": 120, "parent_dataset": self.parent, "keep_all_days": 7,
                                    "keep_daily_days_floor": 30, "host_state_dir": str(tmp_path / "host-state"),
                                    "sources": {"desktop": {"dataset": f"{self.parent}/desktop",
                                                            "mountpoint": f"/{self.parent}/desktop",
                                                            "container_user": "vs-desktop", "host_uid": 101001,
                                                            "container_mp": "mp0"}}})
        write_json(self.web / "status" / "desktop.json", {"source": "desktop", "effective_config": {"root": "/data"}})
        for name, body in (("pct", FAKE_PCT), ("zfs", FAKE_ZFS), ("systemctl", FAKE_SYSTEMCTL)):
            path = tmp_path / f"fake{name}"
            path.write_text(body)
            path.chmod(0o755)
            monkeypatch.setenv(f"{name.upper()}_BIN", str(path))
        logger = tmp_path / "fakelogger"
        logger.write_text('#!/bin/sh\necho "$@" >> "$FAKEPCT_STATE.log"\n')
        logger.chmod(0o755)
        monkeypatch.setenv("LOGGER_BIN", str(logger))
        monkeypatch.setenv("FAKEPCT_STATE", str(self.state))
        monkeypatch.setenv("CODE_VAULT_SNAP_CONFIG", str(self.snap_json))
        monkeypatch.setenv("CODE_VAULT_WEB_DIR", str(self.web))
        monkeypatch.setenv("CODE_VAULT_ENROLL_CONFIG", str(tmp_path / "enroll.json"))
        self.intake = load_script_module(INTAKE_PATH, "code_vault_intake_test")
        self.chowns: list[tuple[str, int, int]] = []
        monkeypatch.setattr(self.intake.os, "chown", lambda p, u, g: self.chowns.append((str(p), u, g)))
        self.seq = 0

    def send(self, body: dict[str, Any]) -> dict[str, Any]:
        self.seq += 1
        request_id = f"{1000 + self.seq}-{self.seq:016x}"
        write_json(self.web / "queue" / f"{request_id}.json", {**body, "id": request_id})
        assert self.intake.process_queue() == 1
        assert os.listdir(self.web / "queue") == []
        return read_json(self.web / "result" / f"{request_id}.json")

    def fake(self) -> dict[str, Any]:
        return read_json(self.state)

    def join(self, **over: Any) -> dict[str, Any]:
        body = {"kind": "join", "join_id": "join-0001", "name": "laptop", "host": "192.168.1.23", "port": 22,
                "root": "/home/alice", "host_keys": [HOST_KEY]}
        body.update(over)
        self.send(body)
        return read_json(self.web / "join" / f"{body['join_id']}.json")


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    return Host(tmp_path, monkeypatch)


def test_intake_source_has_no_way_to_delete_snapshots_or_touch_the_retention_floors() -> None:
    """intake runs only `zfs list` and `zfs create`, and never names a retention key: the one way retention
    changes is a "settings" request, decided by the shared rule (a shorter retention waits) and written to
    intake's own settings file, never to snap.json."""
    text = INTAKE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(text)
    zfs_verbs = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.List) and len(node.elts) >= 2:
            first, second = node.elts[0], node.elts[1]
            if isinstance(first, ast.Attribute) and first.attr == "zfs" and isinstance(second, ast.Constant):
                zfs_verbs.add(second.value)
    assert zfs_verbs == {"list", "create"}
    for word in ('"destroy"', '"release"', '"hold"', '"rollback"', '"inherit"', "keep_all_days", "keep_daily_days",
                 "min_interval_minutes", "shutil"):
        assert word not in text.split('"""', 2)[2], word
    settings_fn = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "apply_settings"][0]
    calls = {ast.unparse(n.func) for n in ast.walk(settings_fn) if isinstance(n, ast.Call)}
    assert "cvc.plan_global_settings" in calls and "_write" in calls
    assert not calls & {"save_snap", "_save_snap", "cvc.atomic_write_json", "open", "bins.run", "run"}, calls
    writes = [ast.unparse(n) for n in ast.walk(settings_fn) if isinstance(n, ast.Call) and ast.unparse(n.func) == "_write"]
    assert writes == ["_write(*cvc.GLOBAL_SETTINGS_FILE, planned)"]


SETTINGS = {"every_minutes": 20, "keep_all_days": 7, "keep_daily_days": 30, "keep_env": True,
            "respect_gitignore": True, "quota": "50G"}
DAY = 86400
NOW = 1_800_000_000


def test_settings_request_raises_at_once_and_delays_a_shorter_retention(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODE_VAULT_NOW", str(NOW))
    saved_path = host.web / "settings" / "global.json"
    snap_before = read_json(host.snap_json)
    # The computer keeps 14/60 days now; the first save cannot quietly cut that.
    write_json(host.web / "status" / "desktop.json", {"source": "desktop", "effective_config": {
        "root": "/data", "dirs": ["/data/projects"], "every_minutes": 20, "keep_all_days": 14, "keep_daily_days": 60,
        "keep_env": True, "respect_gitignore": True, "using_fallback_config": False}})
    assert host.send({"kind": "settings", "settings": SETTINGS})["ok"] is True
    saved = read_json(saved_path)
    assert (saved["keep_all_days"], saved["keep_daily_days"]) == (14, 60), "what is in use stays in force"
    assert saved["pending_keep"] == {"keep_all_days": 7, "keep_daily_days": 30, "effective_at": NOW + 7 * DAY}
    assert stat.S_IMODE(os.stat(saved_path).st_mode) == 0o644

    # Asking for the same thing again a day later does not push the date back.
    monkeypatch.setenv("CODE_VAULT_NOW", str(NOW + DAY))
    assert host.send({"kind": "settings", "settings": {**SETTINGS, "every_minutes": 60, "quota": "200G"}})["ok"] is True
    saved = read_json(saved_path)
    assert saved["every_minutes"] == 60 and saved["quota"] == "200G", "everything but a shorter retention is immediate"
    assert saved["pending_keep"]["effective_at"] == NOW + 7 * DAY and saved["keep_all_days"] == 14

    # A different shorter target starts its own seven days.
    assert host.send({"kind": "settings", "settings": {**SETTINGS, "keep_all_days": 10, "keep_daily_days": 40}})["ok"] is True
    saved = read_json(saved_path)
    assert saved["pending_keep"] == {"keep_all_days": 10, "keep_daily_days": 40, "effective_at": NOW + 8 * DAY}
    assert (saved["keep_all_days"], saved["keep_daily_days"]) == (14, 60)

    # Raising is immediate and cancels the pending change.
    assert host.send({"kind": "settings", "settings": {**SETTINGS, "keep_all_days": 21, "keep_daily_days": 90}})["ok"] is True
    saved = read_json(saved_path)
    assert (saved["keep_all_days"], saved["keep_daily_days"], saved["pending_keep"]) == (21, 90, None)

    # One value up, one down: the longer one applies now, the shorter one waits.
    assert host.send({"kind": "settings", "settings": {**SETTINGS, "keep_all_days": 30, "keep_daily_days": 45}})["ok"] is True
    saved = read_json(saved_path)
    assert (saved["keep_all_days"], saved["keep_daily_days"]) == (30, 90)
    assert saved["pending_keep"] == {"keep_all_days": 30, "keep_daily_days": 45, "effective_at": NOW + 8 * DAY}

    # Once the date has passed the shorter values are what is in force, and shortening further waits again.
    monkeypatch.setenv("CODE_VAULT_NOW", str(NOW + 9 * DAY))
    assert host.send({"kind": "settings", "settings": {**SETTINGS, "keep_all_days": 30, "keep_daily_days": 40}})["ok"] is True
    saved = read_json(saved_path)
    assert (saved["keep_all_days"], saved["keep_daily_days"]) == (30, 45)
    assert saved["pending_keep"] == {"keep_all_days": 30, "keep_daily_days": 40, "effective_at": NOW + 16 * DAY}

    assert read_json(host.snap_json) == snap_before, "the host's own floors are never rewritten"
    assert host.fake()["zfs_calls"] == [] and host.fake()["calls"] == []


@pytest.mark.parametrize("bad", [
    {**SETTINGS, "keep_all_days": 6}, {**SETTINGS, "keep_all_days": 0}, {**SETTINGS, "keep_daily_days": 29},
    {**SETTINGS, "keep_all_days": 40, "keep_daily_days": 30}, {**SETTINGS, "keep_daily_days": 3651},
    {**SETTINGS, "every_minutes": 9}, {**SETTINGS, "every_minutes": 1441}, {**SETTINGS, "every_minutes": "20"},
    {**SETTINGS, "keep_all_days": True}, {**SETTINGS, "keep_env": "yes"}, {**SETTINGS, "quota": "0G"},
    {**SETTINGS, "quota": "50G; zfs destroy -r tank"}, {**SETTINGS, "quota": 50},
    {**SETTINGS, "keep_all_days_floor": 1}, {**SETTINGS, "min_interval_minutes": 1}, {**SETTINGS, "pending_keep": None},
    {**SETTINGS, "dirs": ["/etc"]}, {k: v for k, v in SETTINGS.items() if k != "quota"}, None, "shorter", [],
])
def test_settings_request_refuses_anything_outside_the_fixed_list_and_bounds(host: Host, bad: Any) -> None:
    snap_before = read_json(host.snap_json)
    assert host.send({"kind": "settings", "settings": SETTINGS})["ok"] is True
    saved = (host.web / "settings" / "global.json").read_bytes()
    res = host.send({"kind": "settings", "settings": bad})
    assert res["ok"] is False and res["error"], bad
    assert (host.web / "settings" / "global.json").read_bytes() == saved
    assert read_json(host.snap_json) == snap_before and host.fake()["zfs_calls"] == []


def test_quota_of_a_new_computer_comes_from_the_global_settings(host: Host) -> None:
    write_json(host.tmp / "enroll.json", {"quota": "80G"})
    assert host.send({"kind": "settings", "settings": {**SETTINGS, "quota": "200G"}})["ok"] is True
    assert host.join()["state"] == "ready"
    creates = [c for c in host.fake()["zfs_calls"] if c[0] == "create"]
    assert len(creates) == 1 and "quota=200G" in creates[0]
    assert {c[0] for c in host.fake()["zfs_calls"]} == {"list", "create"}, "an existing computer's quota is never changed"


def test_config_request_changes_only_dirs_and_excludes(host: Host) -> None:
    ok = host.send({"kind": "config", "source": "desktop",
                    "vault": {"dirs": ["/data/projects", "/data/notes"], "exclude": ["*.tmp"], "dir_excludes": {}}})
    assert ok["ok"] is True
    cfg = read_json(host.web / "config" / "desktop.json")
    assert cfg["dirs"] == ["/data/projects", "/data/notes"] and cfg["exclude"] == ["*.tmp"]
    snap_before = read_json(host.snap_json)

    for bad in (
        {"dirs": ["/etc"]},                                   # outside this computer's root
        {"dirs": ["/data/../etc"]},
        {"dirs": ["/data/projects"], "keep_all_days": 1},     # retention is not the page's to change
        {"dirs": ["/data/projects"], "keep_daily_days": 1},
        {"dirs": ["/data/projects"], "every_minutes": 100000},
        {"dirs": ["/data/projects"], "root": "/"},
        {"dirs": ["/data/projects"], "source_name": "laptop"},
        {"dirs": "/data/projects"},
        "delete everything",
    ):
        res = host.send({"kind": "config", "source": "desktop", "vault": bad})
        assert res["ok"] is False and res["error"], bad
    assert read_json(host.web / "config" / "desktop.json") == cfg
    assert host.send({"kind": "config", "source": "nobody", "vault": {"dirs": []}})["ok"] is False
    for kind in ("delete_snapshot", "release_hold", "set_retention", "prune", None):
        assert host.send({"kind": kind, "source": "desktop", "snapshot": "code-x"})["ok"] is False
    assert read_json(host.snap_json) == snap_before
    assert host.fake()["zfs_calls"] == [] and host.fake()["calls"] == []


def test_backup_now_writes_a_fresh_nonce_and_starts_a_round(host: Host) -> None:
    assert host.send({"kind": "backup_now", "source": "desktop"})["ok"] is True
    first = read_json(host.web / "request" / "desktop.json")["nonce"]
    assert host.send({"kind": "backup_now", "source": "desktop"})["ok"] is True
    second = read_json(host.web / "request" / "desktop.json")["nonce"]
    assert first != second and first.startswith("web-")
    assert Path(str(host.state) + ".systemctl").read_text().splitlines() == ["start --no-block code-vault-snap.service"] * 2
    assert host.send({"kind": "backup_now", "source": "nobody"})["ok"] is False


def test_join_adds_a_computer_step_by_step_and_is_repeatable(host: Host) -> None:
    res = host.join()
    assert res["state"] == "ready" and res["adopted"] is False, res
    assert res["pull_pub"].startswith("ssh-ed25519 PPPP") and res["report_pub"].startswith("ssh-ed25519 RRRR")
    assert res["ct_ip"] == "192.168.1.50" and res["root"] == "/home/alice"
    fake = host.fake()
    ds, mp = f"{host.parent}/laptop", f"/{host.parent}/laptop"
    assert ["create", "-o", f"mountpoint={mp}", "-o", "quota=50G", "-o", "snapdir=hidden", ds] in fake["zfs_calls"]
    assert {c[0] for c in fake["zfs_calls"]} == {"list", "create"}
    assert host.chowns == [(mp, 101002, 101002)] and stat.S_IMODE(os.stat(mp).st_mode) == 0o700
    assert f"mp1: {mp},mp=/mirror/laptop" in fake["conf"]
    assert fake["users"]["laptop"]["uid"] == "1002"
    assert fake["known_hosts"]["laptop"] == f"192.168.1.23 {HOST_KEY}\n"
    assert fake["known_hosts"]["desktop"] == f"192.168.1.10 {HOST_KEY}\n", "other computers are untouched"
    entry = [e for e in fake["sync"]["sources"] if e["name"] == "laptop"][0]
    assert entry == {"name": "laptop", "host": "192.168.1.23", "port": 22, "rrsync_root": "/home/alice",
                     "pull_key": "/var/lib/code-vault-sync/laptop/.ssh/pull_key",
                     "report_key": "/var/lib/code-vault-sync/laptop/.ssh/report_key",
                     "known_hosts": "/var/lib/code-vault-sync/laptop/.ssh/known_hosts"}
    snap = read_json(host.snap_json)
    assert snap["sources"]["laptop"] == {"dataset": ds, "mountpoint": mp, "container_user": "vs-laptop",
                                         "host_uid": 101002, "container_mp": "mp1"}
    assert snap["keep_all_days"] == 7 and snap["keep_daily_days_floor"] == 30
    assert read_json(host.web / "config" / "laptop.json")["dirs"] == [], "nothing is synced until folders are picked"
    assert [c for c in fake["calls"] if c[0] == "reboot"] == [["reboot"]]

    # The page can now set this computer's folders even before its first sync.
    assert host.send({"kind": "config", "source": "laptop", "vault": {"dirs": ["/home/alice/code"]}})["ok"] is True
    assert host.send({"kind": "config", "source": "laptop", "vault": {"dirs": ["/data/projects"]}})["ok"] is False

    # Same computer again (the command was run twice): nothing is created or restarted a second time.
    again = host.join(join_id="join-0002")
    assert again["state"] == "ready" and again["adopted"] is True and again["pull_pub"] == res["pull_pub"]
    fake2 = host.fake()
    assert [c for c in fake2["zfs_calls"] if c[0] == "create"] == [c for c in fake["zfs_calls"] if c[0] == "create"]
    assert [c for c in fake2["calls"] if c[0] in ("reboot", "set")] == [c for c in fake["calls"] if c[0] in ("reboot", "set")]
    assert read_json(host.web / "config" / "laptop.json")["dirs"] == ["/home/alice/code"]


def test_join_resumes_after_a_half_finished_attempt(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    real_ct = host.intake._ct

    def flaky(bins: Any, ctid: int, verb: str, *args: str, stdin: bytes | None = None) -> str:
        if verb == "read-sync":
            raise RuntimeError("container went away")
        return real_ct(bins, ctid, verb, *args, stdin=stdin)

    monkeypatch.setattr(host.intake, "_ct", flaky)
    failed = host.join()
    assert failed["state"] == "failed" and "PVE" in failed["error"] and "container went away" not in failed["error"]
    assert "laptop" not in read_json(host.snap_json)["sources"], "a half-built computer is never registered"
    monkeypatch.setattr(host.intake, "_ct", real_ct)
    done = host.join(join_id="join-0003")
    assert done["state"] == "ready" and done["adopted"] is False
    fake = host.fake()
    assert len([c for c in fake["zfs_calls"] if c[0] == "create"]) == 1
    assert len([c for c in fake["calls"] if c[0] == "reboot"]) == 1
    assert read_json(host.snap_json)["sources"]["laptop"]["container_mp"] == "mp1"


def test_join_never_takes_over_a_registered_name(host: Host) -> None:
    before_snap, before_fake = read_json(host.snap_json), host.fake()
    res = host.join(name="desktop", host="192.168.1.99", host_keys=[OTHER_KEY])
    assert res["state"] == "failed" and "指纹" in res["error"]
    after = host.fake()
    assert read_json(host.snap_json) == before_snap
    assert after["known_hosts"] == before_fake["known_hosts"] and after["users"] == before_fake["users"]
    assert after["sync"] == before_fake["sync"] and after["zfs_calls"] == [] and after["conf"] == before_fake["conf"]
    same = host.join(name="desktop", host="192.168.1.10", host_keys=[HOST_KEY], join_id="join-0004")
    assert same["state"] == "ready" and same["adopted"] is True and same["root"] == "/data"
    assert host.fake()["zfs_calls"] == []


def test_join_recognises_a_computer_set_up_by_hand_before_the_page_existed(host: Host) -> None:
    """Migration: the existing computer was added by hand (ssh-keyscan output, one key type, maybe a hashed name)."""
    rsa = "ssh-rsa " + "C" * 372

    def with_known_hosts(text: str, keys: list[str], join_id: str) -> dict[str, Any]:
        fake = host.fake()
        fake["known_hosts"]["desktop"] = text
        write_json(host.state, fake)
        return host.join(name="desktop", host="192.168.1.10", host_keys=keys, join_id=join_id)

    hashed = f"# 192.168.1.10:22 SSH-2.0-OpenSSH_9.2\n|1|c2FsdA==|aGFzaA== {HOST_KEY}\n\n"
    res = with_known_hosts(hashed, [rsa, HOST_KEY], "join-0101")
    assert res["state"] == "ready" and res["adopted"] is True, res
    assert host.fake()["known_hosts"]["desktop"] == hashed, "the trusted file is left exactly as it was"
    # A key the container trusts but the computer does not have: not the same computer.
    res = with_known_hosts(f"192.168.1.10 {HOST_KEY}\n192.168.1.10 {OTHER_KEY}\n", [HOST_KEY], "join-0102")
    assert res["state"] == "failed" and "指纹" in res["error"]
    for text in ("", "# only a comment\n", f"@cert-authority * {HOST_KEY}\n", "192.168.1.10 broken-line\n"):
        res = with_known_hosts(text, [HOST_KEY], "join-0103")
        assert res["state"] == "failed", text
    assert host.fake()["zfs_calls"] == [] and read_json(host.snap_json)["sources"].keys() == {"desktop"}


def test_a_host_without_any_computer_yet_is_valid(tmp_path: Path) -> None:
    """Fresh deployment: computers are added from the page afterwards."""
    snap = load_script_module(SYSTEM_DIR / "code-vault-snap", "code_vault_snap_empty_sources")
    path = tmp_path / "snap.json"
    write_json(path, {"ctid": 120, "parent_dataset": "vault/sources", "sources": {}})
    cfg, err = snap.load_snap_config(str(path))
    assert err is None and cfg["sources"] == {}
    write_json(path, {"ctid": 120, "parent_dataset": "vault/sources", "sources": []})
    assert snap.load_snap_config(str(path))[1] is not None


@pytest.mark.parametrize("field,value", [
    ("name", "../x"), ("name", "Laptop"), ("name", "a" * 33), ("host", "evil.example"), ("host", "1.2.3.4; rm -rf /"),
    ("port", 0), ("port", "22"), ("root", "/"), ("root", "/home/a b"), ("root", "/home/$(id)"), ("root", "relative"),
    ("host_keys", []), ("host_keys", ["ssh-ed25519 AAAA\nssh-rsa BBBB"]), ("host_keys", [HOST_KEY + " ; id"]),
    ("join_id", "../../etc"),
])
def test_join_rejects_bad_input_before_touching_anything(host: Host, field: str, value: Any) -> None:
    before = read_json(host.snap_json)
    body = {"kind": "join", "join_id": "join-0009", "name": "laptop", "host": "192.168.1.23", "port": 22,
            "root": "/home/alice", "host_keys": [HOST_KEY], field: value}
    host.send(body)
    if field != "join_id":
        assert read_json(host.web / "join" / "join-0009.json")["state"] == "failed"
    else:
        assert not (host.web / "join").exists() or os.listdir(host.web / "join") == []
    fake = host.fake()
    assert fake["zfs_calls"] == [] and fake["calls"] == [] and read_json(host.snap_json) == before


# ---------------------------------------------------------------------------
# End to end: PVE-managed directories drive the real host + container + agent chain.
# ---------------------------------------------------------------------------


def test_removing_a_directory_on_the_page_only_stops_future_syncs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = _setup_routed_env(tmp_path / "pve_dirs", min_interval_minutes=10)
    web = tmp_path / "web"
    (web / "queue").mkdir(parents=True)
    monkeypatch.setenv("CODE_VAULT_WEB_DIR", str(web))
    monkeypatch.setenv("CODE_VAULT_SNAP_CONFIG", str(p["snap_cfg"]))
    monkeypatch.setenv("SYSTEMCTL_BIN", "/bin/true")
    monkeypatch.setenv("LOGGER_BIN", "/bin/true")
    intake = load_script_module(INTAKE_PATH, "code_vault_intake_e2e")
    seq = [0]

    def ask(body: dict[str, Any]) -> dict[str, Any]:
        seq[0] += 1
        rid = f"{2000 + seq[0]}-{seq[0]:016x}"
        write_json(web / "queue" / f"{rid}.json", {**body, "id": rid})
        intake.process_queue()
        return read_json(web / "result" / f"{rid}.json")

    extra = {"CODE_VAULT_WEB_DIR": str(web)}
    cfg = read_json(p["desktop_cfg"])
    cfg["vault"]["dirs"] = ["/data/projects", "/data/notes"]
    write_json(p["desktop_cfg"], cfg)
    (p["remote_data"] / "notes").mkdir(exist_ok=True)
    app, note = p["remote_data"] / "projects" / "app.py", p["remote_data"] / "notes" / "todo.md"
    app.write_text("v0\n")
    note.write_text("n0\n")

    # Round 1: nothing set on the page yet, the PC's own list drives (smooth migration).

    def rnd(at: int) -> Any:
        return _run_routed_snap(p, now_ts=T0 + at, extra_env={"CODE_VAULT_BOOTTIME": str(32_100 + at), **extra})

    assert rnd(0).returncode == 0
    mirror = Path(p["mountpoint"]) / "data"
    assert (mirror / "projects" / "app.py").read_text() == "v0\n" and (mirror / "notes" / "todo.md").read_text() == "n0\n"
    status = read_json(web / "status" / "desktop.json")
    assert status["report"]["status"] == "backed_up" and status["effective_config"]["root"] == "/data"
    assert sorted(status["effective_config"]["dirs"]) == ["/data/notes", "/data/projects"]
    snaps1 = [s["name"] for s in _zfs_snaps(p)]
    assert len(snaps1) == 1

    # The page removes /data/notes and asks for a backup now.
    assert ask({"kind": "config", "source": "desktop", "vault": {"dirs": ["/data/projects"]}})["ok"] is True
    assert ask({"kind": "backup_now", "source": "desktop"})["ok"] is True
    nonce = read_json(web / "request" / "desktop.json")["nonce"]
    app.write_text("v1\n")
    note.write_text("n1 must not be copied\n")
    # The host's own minimum interval is a floor the page cannot get around.
    assert rnd(120).returncode == 0
    assert (mirror / "projects" / "app.py").read_text() == "v0\n" and len(_zfs_snaps(p)) == 1
    r2 = rnd(660)  # past the host floor, still inside the PC's 20 minute schedule: the request forces it
    assert r2.returncode == 0, r2.stderr
    assert (mirror / "projects" / "app.py").read_text() == "v1\n"
    assert (mirror / "notes" / "todo.md").read_text() == "n0\n", "a removed directory is no longer synced"
    rep = read_json(p["report_path"])
    assert rep["status"] == "backed_up" and rep["effective_config"]["dirs"] == ["/data/projects"]
    assert rep["triggered_by_nonce"] == nonce
    snaps2 = [s["name"] for s in _zfs_snaps(p)]
    assert snaps2[: len(snaps1)] == snaps1 and len(snaps2) == 2, "history stays; removing a directory deletes nothing"
    assert not any(c[0] in ("destroy", "release") for c in fakezfs.load_state(str(p["zfs_state"]))["history"])
    # The PC's own list is no longer what counts, even though it still names /data/notes.
    assert "/data/notes" in read_json(p["desktop_cfg"])["vault"]["dirs"]

    # The same request is not served twice.
    p["pct_log"].write_text("")
    assert rnd(1320).returncode == 0
    assert len(_zfs_snaps(p)) == 2

    # A request made on the PC itself still works beside the page's, and neither replays the other.
    p["request_file"].parent.mkdir(parents=True, exist_ok=True)
    p["request_file"].write_text("pc-request-1\n")
    app.write_text("v1b\n")
    assert rnd(1980).returncode == 0  # 11 minutes after the last sync: only the PC's request can force it
    assert (mirror / "projects" / "app.py").read_text() == "v1b\n"
    assert read_json(p["report_path"])["triggered_by_nonce"] == "pc-request-1"
    assert rnd(2640).returncode == 0
    assert len(_zfs_snaps(p)) == 3, "the page's older request is not served a second time"
    app.write_text("v1\n")
    assert rnd(3300).returncode == 0 and len(_zfs_snaps(p)) == 4  # the regular 20 minute schedule

    # A settings file that cannot be used stops the sync instead of silently using the PC's list again.
    (web / "config" / "desktop.json").write_text("{not json")
    app.write_text("v2\n")
    r4 = rnd(5400)
    assert r4.returncode != 0
    assert (mirror / "projects" / "app.py").read_text() == "v1\n", "no sync with unusable settings"
    assert len(_zfs_snaps(p)) == 4
    assert read_json(web / "status" / "desktop.json")["settings_error"] == "PVE 上保存的目录设置无法读取"
    # Putting usable settings back clears the note and syncing resumes.
    assert ask({"kind": "config", "source": "desktop", "vault": {"dirs": ["/data/projects"]}})["ok"] is True
    assert rnd(7200).returncode == 0
    assert (mirror / "projects" / "app.py").read_text() == "v2\n"
    status = read_json(web / "status" / "desktop.json")
    assert status["settings_error"] is None and status["report"]["status"] == "backed_up"
    assert not any(c[0] in ("destroy", "release") for c in fakezfs.load_state(str(p["zfs_state"]))["history"])
