"""Part B: root-side handling of what the PVE web page asks for (code-vault-intake).

Red lines covered here:
  * the page can only save a checked selection (with its revision), ask for a backup, or add a computer;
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
from conftest import CODE_VAULT_COMMON_PATH, SYSTEM_DIR, load_script_module, read_json, write_json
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
            "sync": {"state_dir": "/var/lib/code-vault-sync",
                     "sources": [{"name": "desktop", "host": "192.168.1.10", "rrsync_root": "/data"}]}})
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
        # written the way the gate writes it (compact JSON)
        (self.web / "queue" / f"{request_id}.json").write_text(json.dumps({**body, "id": request_id}, ensure_ascii=False))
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


def test_intake_source_has_no_way_to_delete_snapshots_or_change_retention() -> None:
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


cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_intake_test")
SELECTION = {"globals": {"exclude": ["*.tmp"], "keep_env": True, "respect_gitignore": True},
             "units": [{"path": "/data/notes", "include": None, "exclude": []},
                       {"path": "/data/projects", "include": None, "exclude": ["build/"]}]}


def _save(host: Host, base: Any, selection: Any = SELECTION, source: str = "desktop", **extra: Any) -> dict[str, Any]:
    return host.send({"kind": "selection", "source": source, "base_revision": base, "selection": selection, **extra})


def test_what_is_backed_up_changes_only_through_a_checked_selection(host: Host) -> None:
    cfg_path = host.web / "config" / "desktop.json"
    snap_before = read_json(host.snap_json)
    for vault in ({"dirs": []}, {"dirs": ["/data/projects"]}):  # the A page's request kind no longer exists
        res = host.send({"kind": "config", "source": "desktop", "vault": vault})
        assert not cfg_path.exists(), res
        assert (res["ok"], res.get("code")) == (False, "invalid"), res

    saved = _save(host, 0, keep_all_days=0, every_minutes=1)  # keys beside the selection are never read
    assert (saved["ok"], saved["revision"]) == (True, 1), saved
    cfg = read_json(cfg_path)
    assert {k: cfg[k] for k in ("schema", "revision", "globals", "units")} == {"schema": 2, "revision": 1, **SELECTION}
    before = cfg_path.read_bytes()

    # A saved selection can be neither downgraded by an old request nor emptied, and its revision never goes back.
    for vault in ({"dirs": []}, {"dirs": ["/data/projects"]}):
        res = host.send({"kind": "config", "source": "desktop", "vault": vault})
        assert cfg_path.read_bytes() == before, res
        assert (res["ok"], res.get("code")) == (False, "invalid"), res
    stale = _save(host, 0)
    assert (stale["ok"], stale.get("code")) == (False, "conflict"), stale
    last = _save(host, 1, {**SELECTION, "units": []})
    assert (last["ok"], last.get("code")) == (False, "last_unit"), last
    assert cfg_path.read_bytes() == before

    assert _save(host, 1, source="nobody").get("code") == "not_enrolled"
    for kind in ("delete_snapshot", "release_hold", "set_retention", "prune", None):
        res = host.send({"kind": kind, "source": "desktop", "snapshot": "code-x"})
        assert (res["ok"], res.get("code")) == (False, "invalid")
    assert cfg_path.read_bytes() == before
    assert read_json(host.snap_json) == snap_before
    assert host.fake()["zfs_calls"] == [] and host.fake()["calls"] == []


@pytest.mark.parametrize("selection, code", [
    ({**SELECTION, "units": []}, "last_unit"),
    ({**SELECTION, "units": [{"path": "/etc", "include": None, "exclude": []}]}, "invalid"),
    ({**SELECTION, "globals": {**SELECTION["globals"], "keep_all_days": 0}}, "invalid"),
    ("delete everything", "invalid"),
])
def test_a_refused_selection_keeps_its_code_and_writes_nothing(host: Host, selection: Any, code: str) -> None:
    for dry_run in (True, False):
        res = _save(host, 0, selection, dry_run=dry_run)
        assert (res["ok"], res.get("code")) == (False, code) and res["error"], res
    assert not (host.web / "config" / "desktop.json").exists()


@pytest.mark.parametrize("dry_run", ["true", "false", 1, 0, None, [], {}])
def test_dry_run_must_be_a_boolean(host: Host, dry_run: Any) -> None:
    res = _save(host, 0, dry_run=dry_run)
    assert not (host.web / "config" / "desktop.json").exists(), res
    assert (res["ok"], res.get("code")) == (False, "invalid"), res


def test_a_dry_run_checks_everything_and_writes_nothing(host: Host) -> None:
    cfg_path = host.web / "config" / "desktop.json"
    res = _save(host, 0, dry_run=True)
    assert (res["ok"], res["revision"]) == (True, None), res
    assert not cfg_path.exists()
    assert _save(host, 1, dry_run=True).get("code") == "conflict", "a dry run checks the revision too"
    assert _save(host, 0, dry_run=False)["revision"] == 1
    before = cfg_path.read_bytes()
    assert _save(host, 1, dry_run=True)["revision"] is None
    assert cfg_path.read_bytes() == before


def test_both_a_dry_run_and_a_save_answer_with_the_canonical_selection(host: Host) -> None:
    """Design §7.1: the page shows what the PVE will keep, not its own draft."""
    draft = {"globals": {**SELECTION["globals"], "exclude": ["node_modules/", "*.tmp"]},
             "units": [{"path": "/data/projects", "include": None, "exclude": ["old/", "build/"]},
                       {"path": "/data/notes", "include": ["todo.md", "plan/"], "exclude": []}]}
    canonical = cvc.canonical_selection(draft, root="/data")[0]
    assert canonical is not None and canonical != draft
    dry = _save(host, 0, draft, dry_run=True)
    assert (dry["revision"], dry["selection"]) == (None, canonical), dry
    saved = _save(host, 0, draft)
    assert (saved["revision"], saved["selection"]) == (1, canonical), saved
    assert {k: read_json(host.web / "config" / "desktop.json")[k] for k in ("globals", "units")} == canonical


@pytest.mark.parametrize("content", [b"{not json", b"[]", b'{"schema": 9, "revision": 4}', b'{"schema": 2}'])
def test_a_saved_selection_that_cannot_be_read_is_never_overwritten(host: Host, content: bytes) -> None:
    cfg_path = host.web / "config" / "desktop.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_bytes(content)
    for dry_run in (True, False):
        res = _save(host, 0, dry_run=dry_run)
        assert cfg_path.read_bytes() == content, res
        assert (res["ok"], res.get("code")) == (False, "host_refused") and "无法读取" in res["error"], res


def _wide_selection(units: int, name_len: int) -> dict[str, Any]:
    rules = [f"{j:03d}" + "x" * (name_len - 3) for j in range(200)]
    return {"globals": {"exclude": [], "keep_env": True, "respect_gitignore": True},
            "units": [{"path": f"/data/u{i}", "include": None, "exclude": rules} for i in range(units)]}


def test_a_selection_too_large_for_the_host_is_refused_before_anything_is_written(host: Host) -> None:
    cvc = host.intake.cvc
    snap = load_script_module(SYSTEM_DIR / "code-vault-snap", "code_vault_snap_b4")
    cfg_path = host.web / "config" / "desktop.json"
    assert _save(host, 0)["revision"] == 1
    before = cfg_path.read_bytes()

    # Small enough to pass the gate (64 KiB per request), too large once saved with indentation for the host to read.
    wide = _wide_selection(3, 98)
    request = json.dumps({"kind": "selection", "source": "desktop", "base_revision": 1, "selection": wide,
                          "dry_run": False, "id": "1-" + "0" * 16}, ensure_ascii=False).encode("utf-8")
    on_disk = (json.dumps({"schema": 2, "revision": 2, "updated_at": "2026-12-13T00:00:00Z", **wide},
                          indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    assert len(request) < 64 * 1024 < len(on_disk), (len(request), len(on_disk))
    for dry_run in (True, False):
        res = _save(host, 1, wide, dry_run=dry_run)
        assert cfg_path.read_bytes() == before, res
        assert (res["ok"], res.get("code")) == (False, "invalid") and "太大" in res["error"], res

    # What is accepted is always readable by the next round, even with the longest "back up now" nonce beside it.
    assert _save(host, 1, _wide_selection(2, 98))["revision"] == 2
    write_json(host.web / "request" / "desktop.json", {"nonce": "n" * 64, "requested_at": "2026-12-13T00:00:00Z"})
    passed, err = snap.load_host_web_input("desktop")
    assert err is None and passed is not None and len(passed) <= cvc.MAX_HOST_INPUT_BYTES
    assert json.loads(passed)["selection"]["units"] == _wide_selection(2, 98)["units"]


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
    code = {**SELECTION, "units": [{"path": "/home/alice/code", "include": None, "exclude": []}]}
    assert _save(host, 0, code, source="laptop")["revision"] == 1
    assert _save(host, 1, SELECTION, source="laptop").get("code") == "invalid", "outside this computer's root"

    # Same computer again (the command was run twice): nothing is created or restarted a second time.
    again = host.join(join_id="join-0002")
    assert again["state"] == "ready" and again["adopted"] is True and again["pull_pub"] == res["pull_pub"]
    fake2 = host.fake()
    assert [c for c in fake2["zfs_calls"] if c[0] == "create"] == [c for c in fake["zfs_calls"] if c[0] == "create"]
    assert [c for c in fake2["calls"] if c[0] in ("reboot", "set")] == [c for c in fake["calls"] if c[0] in ("reboot", "set")]
    assert read_json(host.web / "config" / "laptop.json")["units"] == code["units"], "a second join keeps the saved selection"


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
    assert not (host.web / "sources" / "desktop.json").exists()
    same = host.join(name="desktop", host="192.168.1.10", host_keys=[HOST_KEY], join_id="join-0004")
    assert same["state"] == "ready" and same["adopted"] is True and same["root"] == "/data"
    assert host.fake()["zfs_calls"] == [] and host.fake()["sync"] == before_fake["sync"]
    # A computer from before the page existed gets its record, with the root the container really syncs from.
    assert read_json(host.web / "sources" / "desktop.json")["root"] == "/data"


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


class PageRig:
    """Real host rounds (routed code-vault-snap with the container's code-vault-sync) and the real intake."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: str) -> None:
        self.p = _setup_routed_env(tmp_path / "pve", min_interval_minutes=10)
        self.web = tmp_path / "web"
        (self.web / "queue").mkdir(parents=True)
        monkeypatch.setenv("CODE_VAULT_WEB_DIR", str(self.web))
        monkeypatch.setenv("CODE_VAULT_SNAP_CONFIG", str(self.p["snap_cfg"]))
        monkeypatch.setenv("SYSTEMCTL_BIN", "/bin/true")
        monkeypatch.setenv("LOGGER_BIN", "/bin/true")
        self.intake = load_script_module(INTAKE_PATH, module)
        self.seq = 0

    def ask(self, body: dict[str, Any]) -> dict[str, Any]:
        self.seq += 1
        rid = f"{2000 + self.seq}-{self.seq:016x}"
        write_json(self.web / "queue" / f"{rid}.json", {**body, "id": rid})
        self.intake.process_queue()
        return read_json(self.web / "result" / f"{rid}.json")

    def rnd(self, at: int) -> Any:
        return _run_routed_snap(self.p, now_ts=T0 + at,
                                extra_env={"CODE_VAULT_BOOTTIME": str(32_100 + at), "CODE_VAULT_WEB_DIR": str(self.web)})


def test_removing_a_directory_on_the_page_only_stops_future_syncs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = PageRig(tmp_path, monkeypatch, "code_vault_intake_e2e")
    p, web, ask, rnd = rig.p, rig.web, rig.ask, rig.rnd
    cfg = read_json(p["desktop_cfg"])
    cfg["vault"]["dirs"] = ["/data/projects", "/data/notes"]
    write_json(p["desktop_cfg"], cfg)
    (p["remote_data"] / "notes").mkdir(exist_ok=True)
    app, note = p["remote_data"] / "projects" / "app.py", p["remote_data"] / "notes" / "todo.md"
    app.write_text("v0\n")
    note.write_text("n0\n")

    # Round 1: nothing set on the page yet, the PC's own list drives (smooth migration).
    assert rnd(0).returncode == 0
    mirror = Path(p["mountpoint"]) / "data"
    assert (mirror / "projects" / "app.py").read_text() == "v0\n" and (mirror / "notes" / "todo.md").read_text() == "n0\n"
    status = read_json(web / "status" / "desktop.json")
    assert status["report"]["status"] == "backed_up" and status["effective_config"]["root"] == "/data"
    assert sorted(status["effective_config"]["dirs"]) == ["/data/notes", "/data/projects"]
    snaps1 = [s["name"] for s in _zfs_snaps(p)]
    assert len(snaps1) == 1

    # The page removes /data/notes and asks for a backup now.
    globs = {"exclude": cfg["vault"]["exclude"], "keep_env": True, "respect_gitignore": True}
    only_projects = {"globals": globs, "units": [{"path": "/data/projects", "include": None, "exclude": []}]}
    assert ask({"kind": "selection", "source": "desktop", "base_revision": 0, "selection": only_projects})["revision"] == 1
    saved = (web / "config" / "desktop.json").read_bytes()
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
    # The page cannot paper over it (that would restart the revision); once it is repaired on PVE, syncing resumes.
    res = ask({"kind": "selection", "source": "desktop", "base_revision": 1, "selection": only_projects})
    assert (res["ok"], res["code"]) == (False, "host_refused")
    assert (web / "config" / "desktop.json").read_text() == "{not json"
    (web / "config" / "desktop.json").write_bytes(saved)
    assert rnd(7200).returncode == 0
    assert (mirror / "projects" / "app.py").read_text() == "v2\n"
    status = read_json(web / "status" / "desktop.json")
    assert status["settings_error"] is None and status["report"]["status"] == "backed_up"
    assert not any(c[0] in ("destroy", "release") for c in fakezfs.load_state(str(p["zfs_state"]))["history"])


def test_a_selection_counts_as_applied_once_a_held_snapshot_was_taken_with_it(tmp_path: Path,
                                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    """Decision #16 (revised): applied_revision moves once a round ran with the selection and its snapshot was taken
    and held (report backed_up or partial).  A failed round, no snapshot or no hold keeps the last applied one."""
    rig = PageRig(tmp_path, monkeypatch, "code_vault_intake_b5")
    status_path = rig.web / "status" / "desktop.json"
    globs = {"exclude": read_json(rig.p["desktop_cfg"])["vault"]["exclude"], "keep_env": True, "respect_gitignore": True}

    def select(base: int, *paths: str) -> None:
        units = [{"path": path, "include": None, "exclude": []} for path in paths]
        res = rig.ask({"kind": "selection", "source": "desktop", "base_revision": base,
                       "selection": {"globals": globs, "units": units}})
        assert res["revision"] == base + 1, res

    def fails_once(cmd: str) -> None:
        st = fakezfs.load_state(str(rig.p["zfs_state"]))
        st["fail_rules"].append({"cmd": cmd, "once": True, "stderr": f"injected: {cmd} failed"})
        fakezfs.save_state(str(rig.p["zfs_state"]), st)

    def after_round(at: int) -> tuple[str, Any]:
        rig.rnd(at)
        status = read_json(status_path)
        return status["report"]["status"], status.get("applied_revision")

    for rel in ("projects/app.py", "desktop/note.txt", "backup/b.txt"):
        (rig.p["remote_data"] / rel).parent.mkdir(parents=True, exist_ok=True)
        (rig.p["remote_data"] / rel).write_text("v0\n")
    assert rig.rnd(0).returncode == 0
    select(0, "/data/projects")
    fails_once("snapshot")
    assert after_round(1320) == ("failed", None), "the round ran with the selection, but took no snapshot"
    assert read_json(status_path)["effective_config"]["dirs"] == ["/data/projects"] and len(_zfs_snaps(rig.p)) == 1
    assert after_round(2640) == ("backed_up", 1)

    # A file that cannot be read in the new selection: partial, with a snapshot taken and held -> in effect.
    select(1, "/data/projects", "/data/desktop")
    locked = rig.p["remote_data"] / "desktop" / "locked.txt"
    locked.write_text("x\n")
    locked.chmod(0)
    assert not os.access(locked, os.R_OK), "needs a user that cannot read a mode-000 file (not root)"
    assert after_round(3960) == ("partial", 2)

    # Snapshot taken but not held: not in effect; the last applied one stays.
    select(2, "/data/projects", "/data/desktop", "/data/backup")
    fails_once("hold")
    assert after_round(5280) == ("failed", 2)
    locked.chmod(0o644)
    assert after_round(6600) == ("backed_up", 3)


def test_an_unchecked_env_file_stays_out_of_the_mirror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Decision #18, with real rsync: an explicit uncheck wins over keep_env; keep_env still wins over the
    global excludes and .gitignore."""
    rig = PageRig(tmp_path, monkeypatch, "code_vault_intake_b6")
    data, mirror = rig.p["remote_data"], Path(rig.p["mountpoint"]) / "data"
    (data / "projects" / "app").mkdir(parents=True, exist_ok=True)
    (data / "projects" / "app" / "main.py").write_text("v0\n")
    (data / "projects" / "lib").mkdir(exist_ok=True)
    (data / "projects" / "lib" / ".gitignore").write_text(".env\n")
    assert rig.rnd(0).returncode == 0
    globs = {"exclude": [*read_json(rig.p["desktop_cfg"])["vault"]["exclude"], "*.local"], "keep_env": True,
             "respect_gitignore": True}
    unit = {"path": "/data/projects", "include": None, "exclude": ["app/.env", "app/.env.prod"]}
    res = rig.ask({"kind": "selection", "source": "desktop", "base_revision": 0, "selection": {"globals": globs, "units": [unit]}})
    assert res["revision"] == 1, res
    for rel in ("app/.env", "app/.env.prod", "lib/.env", "lib/.env.local", "app/.env.test"):
        (data / "projects" / rel).write_text("TOKEN=synthetic\n")
    assert rig.rnd(1320).returncode == 0
    assert read_json(rig.web / "status" / "desktop.json")["applied_revision"] == 1
    copied = {rel: (mirror / "projects" / rel).is_file()
              for rel in ("app/.env", "app/.env.prod", "lib/.env", "lib/.env.local", "app/.env.test")}
    assert copied == {"app/.env": False, "app/.env.prod": False,  # unchecked by the user
                      "lib/.env": True,                            # keep_env beats .gitignore
                      "lib/.env.local": True,                      # keep_env beats a global exclude
                      "app/.env.test": True}, copied               # keep_env, not unchecked


def test_an_include_unit_backs_up_exactly_the_checked_top_level_items(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Design §4.2 with real rsync: `+ /<name>` per included item, `- /*`, then the unit's excludes, keep_env,
    the global excludes and .gitignore.  Names are literal (a[1].md is not a1.md)."""
    rig = PageRig(tmp_path, monkeypatch, "code_vault_intake_include")
    data, mirror = rig.p["remote_data"], Path(rig.p["mountpoint"]) / "data"
    files = ("notes/todo.md", "notes/a[1].md", "notes/a1.md", "notes/other.txt", "notes/.env", "notes/plan/a.md",
             "notes/plan/old/x.md", "notes/plan/.env", "notes/plan/build.log", "notes/plan/node_modules/m.js",
             "notes/skip/b.md", "projects/app.py")
    for rel in files:
        (data / rel).parent.mkdir(parents=True, exist_ok=True)
        (data / rel).write_text("v0\n")
    (data / "notes" / "plan" / ".gitignore").write_text("*.log\n")
    assert rig.rnd(0).returncode == 0
    globs = {"exclude": read_json(rig.p["desktop_cfg"])["vault"]["exclude"], "keep_env": True, "respect_gitignore": True}
    units = [{"path": "/data/notes", "include": ["a[1].md", "plan/", "todo.md"], "exclude": ["plan/old/"]},
             {"path": "/data/projects", "include": None, "exclude": []}]
    res = rig.ask({"kind": "selection", "source": "desktop", "base_revision": 0, "selection": {"globals": globs, "units": units}})
    assert res["revision"] == 1, res
    assert rig.rnd(1320).returncode == 0
    assert read_json(rig.web / "status" / "desktop.json")["applied_revision"] == 1
    got = {rel for rel in files if (mirror / rel).is_file()}
    assert got == {"notes/todo.md", "notes/a[1].md", "notes/plan/a.md", "notes/plan/.env", "projects/app.py"}, sorted(got)
