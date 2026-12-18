"""Part B: root-side handling of what the PVE web page asks for (code-vault-intake).

Red lines covered here:
  * the page can only save a checked selection (with its revision), ask for a backup, or add a computer;
  * nothing it sends can delete a snapshot, release a hold or touch retention;
  * removing a directory only stops future syncs (the real rounds are in test_vault_page_rounds.py);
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

from conftest import CODE_VAULT_COMMON_PATH, SYSTEM_DIR, load_script_module, read_json, write_json

INTAKE_PATH = SYSTEM_DIR / "code-vault-intake"
HOST_KEY = "ssh-ed25519 " + "A" * 68
OTHER_KEY = "ssh-ed25519 " + "B" * 68

FAKE_PCT = r'''#!/usr/bin/python3
import json, os, sys
state_path = os.environ["FAKEPCT_STATE"]
st = json.load(open(state_path))
a = sys.argv[1:]
st["calls"].append(a[:1] + (a[8:] if a[0] == "exec" else a[2:]))
out = ""
if a[0] == "status":
    out = "status: " + ("running" if st.get("ct_running", True) else "stopped") + "\n"
elif a[0] == "config":
    out = st["conf"]
elif a[0] == "set":
    if a[2] == "--delete":
        prefix = f"{a[3]}:"
        st["conf"] = "".join(ln for ln in st["conf"].splitlines(True) if not ln.startswith(prefix))
    else:
        st["conf"] += f"{a[2][1:]}: {a[3]}\n"
elif a[0] == "reboot":
    pass
elif a[0] == "exec":
    assert a[2:5] == ["--", "/bin/bash", "-c"] and a[6:8] == ["code-vault-enroll", ""], a   # no path prefix
    verb, rest = a[8], a[9:]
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
    elif verb == "remove-user":
        st["users"].pop(rest[0], None)
        st["known_hosts"].pop(rest[0], None)
        st.get("browse", {}).pop(rest[0], None)
    elif verb == "read-sync":
        out = json.dumps(st["sync"])
    elif verb == "write-sync":
        st["sync"] = json.loads(sys.stdin.read())
    elif verb == "browse-user":
        st.setdefault("browse", {})[rest[0]] = st.get("browse_answer", "ok")
        out = st["browse"][rest[0]] + "\n"
    elif verb == "browse-check":
        out = st.get("browse", {}).get(rest[0], "no-account") + "\n"
    elif verb == "browse-audit":
        st.setdefault("audited", {})[rest[0]] = rest[1:]
        out = "".join(line + "\n" for line in st.get("audit", {}).get(rest[0], []) + ["done"])
    elif verb == "read-state":
        if rest[0] not in st.get("sync_states", {}):
            sys.exit(1)
        out = json.dumps(st["sync_states"][rest[0]])
    elif verb == "write-state":
        if rest[0] not in st.get("sync_states", {}):
            sys.exit(1)
        text = sys.stdin.read()
        st["sync_states"][rest[0]] = json.loads(text)
        st.setdefault("state_written", []).append([rest[0], text])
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
out = ""
if st.get("fail_zfs_verb") == a[0]:
    rc = 1
    sys.stderr.write(f"injected failure on zfs {a[0]}\n")
elif a[0] == "list":
    ds = a[-1]
    if ds not in st["datasets"]:
        rc = 1
    elif "-t" in a and "snapshot" in a:
        for snap, guid in st.get("snapshots", {}).get(ds, []):
            out += f"{ds}@{snap}\t{guid}\n"
    elif "-o" in a and "mountpoint" in a:
        mp = st.get("props", {}).get(ds, {}).get("mountpoint", "/" + ds)
        out = mp + "\n"
    else:
        out = ds + "\n"
elif a[0] == "create":
    ds = a[-1]
    st["datasets"].append(ds)
    mps = [x.split("=", 1)[1] for x in a if x.startswith("mountpoint=")]
    mp = mps[0] if mps else "none"
    st.setdefault("props", {}).setdefault(ds, {})["mountpoint"] = mp
    if mp != "none":
        os.makedirs(mp, exist_ok=True)
elif a[0] == "rename":
    src, dst = a[1], a[2]
    if src not in st["datasets"] or dst in st["datasets"]:
        rc = 1
    else:
        st["datasets"] = [dst if d == src else d for d in st["datasets"]]
        props = st.setdefault("props", {})
        if src in props:
            props[dst] = props.pop(src)
        snaps = st.setdefault("snapshots", {})
        if src in snaps:
            snaps[dst] = snaps.pop(src)
elif a[0] == "set":
    kv, ds = a[1], a[2]
    if ds not in st["datasets"] or "=" not in kv:
        rc = 1
    else:
        k, v = kv.split("=", 1)
        st.setdefault("props", {}).setdefault(ds, {})[k] = v
else:
    rc = 9
json.dump(st, open(state_path, "w"))
sys.stdout.write(out)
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
        write_json(self.snap_json, {"ctid": 120, "parent_dataset": self.parent,
                                    "host_state_dir": str(tmp_path / "host-state"),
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
    zfs_set_props = set()
    zfs_renames = 0
    umount_calls = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.List) and len(node.elts) >= 2:
            first, second = node.elts[0], node.elts[1]
            if isinstance(first, ast.Attribute) and first.attr == "zfs":
                assert isinstance(second, ast.Constant) and isinstance(second.value, str), ast.unparse(node)
                verb = second.value
                zfs_verbs.add(verb)
                if verb == "set":
                    assert len(node.elts) == 4 and isinstance(node.elts[2], ast.Constant), ast.unparse(node)
                    assert node.elts[2].value in ("mountpoint=none", "readonly=on"), ast.unparse(node)
                    assert isinstance(node.elts[3], ast.Name) and node.elts[3].id == "archived_ds", ast.unparse(node)
                    zfs_set_props.add(node.elts[2].value)
                elif verb == "rename":
                    assert len(node.elts) == 4, ast.unparse(node)
                    assert isinstance(node.elts[3], ast.Name) and node.elts[3].id == "archived_ds", ast.unparse(node)
                    zfs_renames += 1
            if isinstance(first, ast.Attribute) and first.attr == "umount":
                assert len(node.elts) == 3 and isinstance(second, ast.Constant) and second.value == "--", ast.unparse(node)
                umount_calls += 1
    assert zfs_verbs == {"list", "create", "rename", "set"}
    assert zfs_set_props == {"mountpoint=none", "readonly=on"}
    assert zfs_renames == 1 and umount_calls == 1
    # The computer's retired retention keys are named once, to take them out of the sync container's cached copy of
    # its config; nowhere else (snap.json's retention is not this program's to touch).
    retired = 'RETIRED_VAULT_KEYS = ("keep_all_days", "keep_daily_days")\n'
    assert text.count(retired) == 1
    assert retired in (SYSTEM_DIR.parent / "deploy" / "pc" / "join.py").read_text(), "the same keys the computer drops"
    code = text.split('"""', 2)[2].replace(retired, "")
    for word in ('"destroy"', '"release"', '"hold"', '"rollback"', '"inherit"', "keep_all_days", "keep_daily_days",
                 "min_interval_minutes", "shutil"):
        assert word not in code, word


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


def test_the_first_save_starts_from_the_empty_selection_the_page_browsed_with(host: Host) -> None:
    """Review B1: a new computer has nothing saved (revision 0); the page starts from common.page_selection (no units,
    the computer's globals), checks a folder and saves revision 1.  Saving the empty start as it is stays last_unit."""
    cvc = host.intake.cvc
    rev, start, unusable = cvc.page_selection(None, {"root": "/data", "exclude": ["*.tmp"], "keep_env": True,
                                                    "respect_gitignore": True}, root="/data")
    assert rev == 0 and start["units"] == [] and unusable is None
    assert _save(host, 0, start).get("code") == "last_unit"
    first, err = cvc.toggle_selection(start, "/data/projects", is_dir=True, on=True, root="/data")
    assert err is None and first is not None
    dry = _save(host, 0, first, dry_run=True)
    assert (dry["ok"], dry["revision"], dry["widened"], dry["narrowed"]) == (True, None, ["/data/projects"], []), dry
    saved = _save(host, 0, first)
    assert (saved["ok"], saved["revision"], saved["selection"]) == (True, 1, first), saved
    cfg = read_json(host.web / "config" / "desktop.json")
    assert (cfg["revision"], cfg["units"], cfg["globals"]) == (1, first["units"], start["globals"])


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


def test_a_dry_run_tells_what_the_saved_selection_would_change(host: Host) -> None:
    """The notices come from common.selection_notices(saved, new): re-checking old/ restores all of it."""
    first = _save(host, 0)
    assert (first["notices"], first["widened"], first["widens"]) == ([], [u["path"] for u in SELECTION["units"]], True), \
        "nothing saved yet: nothing to warn about, all of it is new"
    back = {**SELECTION, "units": [SELECTION["units"][0], {**SELECTION["units"][1], "exclude": []}]}
    dry = _save(host, 1, back, dry_run=True)
    assert dry["notices"] == [{"code": "restore_deletes", "path": "/data/projects/build", "affected": []}], dry
    assert (dry["widened"], dry["widens"]) == (["/data/projects/build"], True), "decision #20: re-checking build/ backs up more"
    saved = _save(host, 1, back)
    assert {k: saved[k] for k in ("notices", "widened", "widens")} == {k: dry[k] for k in ("notices", "widened", "widens")}, \
        "a save returns the same answer"
    less = {**back, "units": [back["units"][1]]}
    assert {k: v for k, v in _save(host, 2, less, dry_run=True).items() if k in ("widened", "widens")} == \
        {"widened": [], "widens": False}, "dropping a unit only backs up less"
    # Decision #21: a unit moved below its old root is a new transfer root; the server cannot tell what the
    # .gitignore above it hid, so it counts as widening (offline the page refuses it).
    down = {**back, "units": [back["units"][0], {"path": "/data/projects/app", "include": None, "exclude": []}]}
    moved = _save(host, 2, down, dry_run=True)
    assert (moved["widened"], moved["widens"], moved["narrowed"]) == (["/data/projects/app"], True, ["/data/projects"]), moved
    assert (dry["narrowed"], first["narrowed"]) == ([], []), "re-checking only adds; nothing saved: nothing narrows"


@pytest.mark.parametrize("case", ["no_units", "backslash", "root_changed"])
def test_a_saved_selection_that_no_longer_fits_keeps_its_revision_and_can_be_saved_over(host: Host, case: str) -> None:
    """Review N5: a saved selection that canonical_selection refuses with the computer's root (no units or a
    backslash, written by hand; or the root changed when the computer joined again) was shown as nothing saved
    (revision 0): every save from the page then conflicted, refresh or not.  It keeps its revision, is shown with no
    units and its own globals, says why, and a save from that revision replaces it."""
    cvc = host.intake.cvc
    cfg_path = host.web / "config" / "desktop.json"
    assert _save(host, 0)["revision"] == 1
    doc, root = read_json(cfg_path), "/data"
    if case == "root_changed":
        write_json(host.web / "sources" / "desktop.json", {"root": "/home/alice", "host": "192.0.2.10", "port": 22})
        root = "/home/alice"
    else:
        doc = {**doc, "revision": 2, "units": [] if case == "no_units" else
               [{"path": "/data/bad\\folder", "include": None, "exclude": []}]}
        write_json(cfg_path, doc)
    assert cvc.page_selection_blocked(doc, config_unreadable=False, status_unreadable=True) is None
    rev, shown, why = cvc.page_selection(doc, {"root": root}, root=root)
    assert (rev, shown, bool(why)) == (doc["revision"], {"globals": doc["globals"], "units": []}, True), why
    fresh = cvc.toggle_selection(shown, f"{root}/projects", is_dir=True, on=True, root=root)[0]
    assert _save(host, 0, fresh)["code"] == "conflict", "what the page did when it took it for nothing saved"
    assert read_json(cfg_path) == doc
    res = _save(host, rev, fresh)
    assert (res["ok"], res["revision"]) == (True, rev + 1) and read_json(cfg_path)["units"] == fresh["units"]


@pytest.mark.parametrize("content", [b"{not json", b"[]", b'{"schema": 9, "revision": 4}', b'{"schema": 2}'])
def test_a_saved_selection_that_cannot_be_read_is_never_overwritten(host: Host, content: bytes) -> None:
    cfg_path = host.web / "config" / "desktop.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_bytes(content)
    for dry_run in (True, False):
        res = _save(host, 0, dry_run=dry_run)
        assert cfg_path.read_bytes() == content, res
        assert (res["ok"], res.get("code")) == (False, "host_refused") and "无法读取" in res["error"], res
    # The page reads it the same way (common.saved_selection_revision): neither shown nor browsed against.
    try:
        doc, unparsable = json.loads(content), False
    except ValueError:
        doc, unparsable = None, True
    assert host.intake.cvc.page_selection_blocked(doc, config_unreadable=unparsable, status_unreadable=False)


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
        assert (res["ok"], res.get("code")) == (False, "selection_too_large") and "太大" in res["error"], res

    # What is accepted is always readable by the next round, even with the longest "back up now" nonce beside it.
    assert _save(host, 1, _wide_selection(2, 98))["revision"] == 2
    write_json(host.web / "request" / "desktop.json", {"nonce": "n" * 64, "requested_at": "2026-12-13T00:00:00Z"})
    passed, err = snap.load_host_web_input("desktop")
    assert err is None and passed is not None and len(passed) <= cvc.MAX_HOST_INPUT_BYTES
    assert json.loads(passed)["selection"]["units"] == _wide_selection(2, 98)["units"]


LONG_UNIT = "/data/" + "/".join(["u" * 200] * 14)       # review B5: every place in the answer repeats this path


def _long(excludes: int) -> dict[str, Any]:
    return {"globals": {"exclude": [], "keep_env": True, "respect_gitignore": True},
            "units": [{"path": LONG_UNIT, "include": None, "exclude": [f"item{i:03d}" for i in range(excludes)]}]}


def test_an_answer_too_large_to_reach_the_page_is_refused_before_anything_is_written(host: Host) -> None:
    """Review B5: a 3 KB selection whose answer lists 200 places under a 2.8 KB unit path (notices, widened, narrowed
    each give the whole path) came to 1.15 MB: the gate could not read it, and a real save had already been written.
    The answer is checked in the exact form intake writes, before the config; a dry run and a save of the same
    change get the same code, and whatever is accepted is read by the real gate."""
    gate = load_script_module(SYSTEM_DIR / "code-vault-gate", "code_vault_gate_b5")
    cvc = host.intake.cvc
    cfg_path = host.web / "config" / "desktop.json"

    def send(base: int, selection: dict[str, Any], dry_run: bool) -> tuple[dict[str, Any], int, dict[str, Any] | None]:
        res = _save(host, base, selection, dry_run=dry_run)
        request_id = f"{1000 + host.seq}-{host.seq:016x}"
        size = (host.web / "result" / f"{request_id}.json").stat().st_size
        return res, size, gate.r_result({"id": request_id})["result"]

    assert _save(host, 0, _long(0))["revision"] == 1
    before = cfg_path.read_bytes()
    assert cvc.selection_size(_long(200), 2) < 8 * 1024
    for dry_run in (True, False):
        res, size, read = send(1, _long(200), dry_run)
        assert (res["ok"], res["code"]) == (False, "selection_too_large") and "分几次" in res["error"], res
        assert cfg_path.read_bytes() == before and read == res and size < 4096
    # the largest change that fits: accepted by both, written whole, read whole by the gate; one more is refused by both
    lo, hi = 0, 200
    while hi - lo > 1:
        mid = (lo + hi) // 2
        lo, hi = (mid, hi) if _save(host, 1, _long(mid), dry_run=True)["ok"] else (lo, mid)
    for n, ok in ((lo, True), (hi, False)):
        for dry_run in (True, False):
            if ok and not dry_run:
                break
            res, size, read = send(1, _long(n), dry_run)
            assert res["ok"] is ok and read == res and size <= cvc.MAX_WEB_FILE_BYTES, (n, dry_run, size)
            assert cfg_path.read_bytes() == before
    res, size, read = send(1, _long(lo), False)
    assert res["ok"] and res["revision"] == 2 and read == res and len(res["narrowed"]) == lo
    assert cvc.MAX_WEB_FILE_BYTES - size < 2 * len(LONG_UNIT) + 200, "the bound is the gate's, not a smaller one"

    # The other way round (the 1.15 MB of the review): taking them all out again widens at each place and notices
    # each, so it is refused whole; taken out a third at a time, every step is answered and saved.
    saved = cfg_path.read_bytes()
    for dry_run in (True, False):
        res, size, read = send(2, _long(0), dry_run)
        assert (res["ok"], res["code"], read) == (False, "selection_too_large", res) and cfg_path.read_bytes() == saved
    revision, left = 2, lo
    while left:
        left = max(0, left - lo // 3)
        res, size, read = send(revision, _long(left), False)
        assert res["ok"] and read == res and res["revision"] == revision + 1, (left, size)
        revision += 1
    assert read_json(cfg_path)["units"][0]["exclude"] == []


def _padded(excludes: int, pad: int, unit: str = LONG_UNIT) -> dict[str, Any]:
    """_long(excludes) with `pad` more characters spread over its names (each one appears twice in the answer)."""
    names = [f"item{i:03d}" for i in range(excludes)]
    for i in range(len(names)):
        take = min(80, pad)
        names[i], pad = names[i] + "k" * take, pad - take
    assert pad == 0
    return {"globals": {"exclude": [], "keep_env": True, "respect_gitignore": True},
            "units": [{"path": unit, "include": None, "exclude": names}]}


@pytest.mark.parametrize("saved", [1, 9999, 99999], ids=["next_2", "next_10000", "next_100000"])
def test_a_dry_run_and_a_save_decide_alike_to_the_byte(host: Host, saved: int) -> None:
    """Review batch 2rr B5a: a dry run answers with revision null, longer than a revision of up to three digits, so
    measuring only the save's answer let a dry run through whose answer was one or two bytes over what the gate reads
    (7,186 bytes of selection: 524,289 bytes of answer, read by the gate as nothing).  Review 2rrr N7: from five
    digits on it is the other way round, the save's answer is the larger.  Both answers are measured and the larger
    decides: up to the last byte that fits both are accepted and read whole, from the next both are refused, also
    where the smaller one alone would still fit (measuring only one of them fails here, whichever it is)."""
    gate = load_script_module(SYSTEM_DIR / "code-vault-gate", f"code_vault_gate_b5a_{saved}")
    cvc = host.intake.cvc
    limit = cvc.MAX_WEB_FILE_BYTES
    cfg_path = host.web / "config" / "desktop.json"
    gap = len(str(saved + 1)) - len("null")           # the save's answer minus the dry run's
    _save(host, 0, _long(0))

    def saved_as(unit: str) -> bytes:
        doc = cvc.selection_document(_padded(0, 0, unit), saved, "2026-12-13T00:00:00Z")
        cvc.atomic_write_json(str(cfg_path), doc, 0o644)
        return cfg_path.read_bytes()

    before = saved_as(LONG_UNIT)

    def send(selection: dict[str, Any], dry_run: bool) -> tuple[dict[str, Any], int, dict[str, Any] | None]:
        res = _save(host, saved, selection, dry_run=dry_run)
        request_id = f"{1000 + host.seq}-{host.seq:016x}"
        return res, (host.web / "result" / f"{request_id}.json").stat().st_size, gate.r_result({"id": request_id})["result"]

    lo, hi = 0, 200                                   # the most places whose dry-run answer fits
    while hi - lo > 1:
        mid = (lo + hi) // 2
        lo, hi = (mid, hi) if _save(host, saved, _long(mid), dry_run=True)["ok"] else (lo, mid)
    # Each character of padding adds two bytes (the name is in the selection and in `narrowed`).  Pick the unit path
    # (one character longer flips the parity, as in the review's experiment) and the number of places whose last
    # padding that fits leaves the smaller answer within the limit one character later: the window.
    for unit in (LONG_UNIT, LONG_UNIT + "x"):
        before = saved_as(unit)
        for n in (lo - 1, lo - 2):
            res, z0, _read = send(_padded(n, 0, unit), True)
            last = (limit - z0 - max(0, gap)) // 2   # the most padding whose larger answer fits
            if res["ok"] and z0 + 2 * (last + 1) + min(0, gap) <= limit:
                break
        else:
            continue
        break
    else:
        pytest.fail("no unit path and number of places give the window")
    assert send(_padded(n, 1, unit), True)[1] == z0 + 2

    for dry_run in (True, False):
        res, size, read = send(_padded(n, last, unit), dry_run)
        assert res["ok"] and res["revision"] == (None if dry_run else saved + 1) and read == res, (dry_run, res)
        assert size == z0 + 2 * last + (0 if dry_run else gap) <= limit
        cfg_path.write_bytes(before)                  # back to the saved revision for the next try
    over = z0 + 2 * (last + 1) + max(0, gap)
    assert limit < over <= limit + 2
    for dry_run in (True, False):
        res, size, read = send(_padded(n, last + 1, unit), dry_run)
        assert (res["ok"], res["code"]) == (False, "selection_too_large") and str(over) in res["error"], res
        assert read == res and cfg_path.read_bytes() == before


def _queued(body: dict[str, Any], size: int) -> dict[str, Any]:
    """`body` with a selection that makes the gate's queue file exactly `size` bytes (the gate's id is 27 characters
    until the year 2286): three units of 200 rules with a CJK character each, padded or trimmed one byte at a time."""
    units = [{"path": p, "include": None, "exclude": [f"{i:03d}" + "x" * 93 + "文" for i in range(200)]}
             for p in ("/data/backup", "/data/docs", "/data/projects")]
    sel = {"globals": {"exclude": [], "keep_env": True, "respect_gitignore": True}, "units": units}

    def length() -> int:
        return len(json.dumps({**body, "selection": sel, "id": "1" * 10 + "-" + "0" * 16}, ensure_ascii=False).encode())
    need = size - length()
    for u in units:
        for i, n in enumerate(u["exclude"]):
            take = max(-30, min(30, need))
            u["exclude"][i] = n + "k" * take if take >= 0 else n[:3] + n[3 - take:]
            need -= take
    assert need == 0 and length() == size and cvc.canonical_selection(sel, root="/data")[0] == sel
    return {**body, "selection": sel}


@pytest.mark.parametrize("size", [64 * 1024, 64 * 1024 + 1], ids=["65536", "65537"])
def test_whatever_the_gate_queues_reaches_the_selection_checks(host: Host, size: int) -> None:
    """Review batch 2rr B5b: the gate adds the request's id before queuing it, and intake read the queue with the
    gate's request budget (64 KiB), so a dry run that crossed it by its id was "unreadable" (invalid) while the save
    of the same selection, 17 bytes shorter, was selection_too_large.  Two budgets (common.MAX_REQUEST_BYTES,
    MAX_QUEUE_FILE_BYTES): the gate checks the exact bytes it queues against the second, intake reads within it."""
    gate = load_script_module(SYSTEM_DIR / "code-vault-gate", "code_vault_gate_b5b")
    cvc = host.intake.cvc
    cfg_path = host.web / "config" / "desktop.json"
    assert _save(host, 0)["revision"] == 1
    before = cfg_path.read_bytes()
    for dry_run in (True, False):
        body = _queued({"kind": "selection", "source": "desktop", "base_revision": 1, "dry_run": dry_run}, size)
        wire = len(json.dumps(body, ensure_ascii=False).encode())
        assert wire <= cvc.MAX_REQUEST_BYTES, "a body the gate accepts"
        request_id = gate.r_request(body)["id"]
        assert (host.web / "queue" / f"{request_id}.json").stat().st_size == size
        assert host.intake.process_queue() == 1
        res = gate.r_result({"id": request_id})["result"]
        assert (res["ok"], res["code"]) == (False, "selection_too_large") and "保存后约" in res["error"], (dry_run, res)
        assert cfg_path.read_bytes() == before

    # The gate never queues what intake could not read (re-serialized larger than the budget): nothing is written.
    body = _queued({"kind": "selection", "source": "desktop", "base_revision": 1}, cvc.MAX_QUEUE_FILE_BYTES + 1)
    with pytest.raises(gate.GateError) as refused:
        gate.r_request(body)
    assert refused.value.status == 413 and os.listdir(host.web / "queue") == []
    # ... and intake reads within that budget, not a byte more (files written here, as the gate would).
    for extra, code in ((0, "selection_too_large"), (1, "invalid")):
        request_id = "1" * 10 + "-" + f"{extra:016x}"
        body = _queued({"kind": "selection", "source": "desktop", "base_revision": 1}, cvc.MAX_QUEUE_FILE_BYTES + extra)
        queued = host.web / "queue" / f"{request_id}.json"
        queued.write_bytes(json.dumps({**body, "id": request_id}, ensure_ascii=False).encode())
        assert queued.stat().st_size == cvc.MAX_QUEUE_FILE_BYTES + extra
        assert host.intake.process_queue() == 1
        assert read_json(host.web / "result" / f"{request_id}.json")["code"] == code
        assert cfg_path.read_bytes() == before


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
    assert snap["ctid"] == 120 and snap["parent_dataset"] == host.parent, "the rest of snap.json is untouched"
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


def test_join_makes_the_browse_account_from_the_keys_before_anything_is_registered(host: Host) -> None:
    """Design §7.5, decision Q4: the live-browsing account vb-<name> and its copies of the pull key and known_hosts
    are made by intake when a computer joins: after both exist (they are copied), before the registration.  A
    computer that joins again gets it as well.  One that is not usable afterwards fails the join: nothing is
    registered, the reason is in the log, the page gets the usual sentence."""
    res = host.join()
    verbs = [c[1] for c in host.fake()["calls"] if c[0] == "exec"]
    assert res["state"] == "ready" and host.fake()["browse"] == {"laptop": "ok"}
    assert verbs.index("write-known-hosts") < verbs.index("browse-user") < verbs.index("write-sync")
    again = host.join(name="desktop", host="192.168.1.10", host_keys=[HOST_KEY], join_id="join-0005")
    assert (again["state"], again["adopted"], host.fake()["browse"]["desktop"]) == ("ready", True, "ok")
    fake = host.fake()
    write_json(host.state, {**fake, "browse_answer": "same-uid"})
    failed = host.join(name="phone", host="192.168.1.24", join_id="join-0006")
    assert failed["state"] == "failed" and "PVE" in failed["error"] and "same-uid" not in failed["error"]
    assert "phone" not in read_json(host.snap_json)["sources"]
    assert "the browse account vb-phone is not usable after setting it up: same-uid" in Path(f"{host.state}.log").read_text()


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
    assert res["state"] == "host_key_changed" and "指纹" in res["error"]
    assert res["old_fingerprints"] == [cvc.host_key_fingerprint(HOST_KEY)]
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


def test_join_replaces_host_key_only_after_confirmation_and_updates_sync_and_browse(host: Host) -> None:
    """Ruling Q2 & Blocker 2: container known_hosts is sole authority; replacing requires explicit confirmation +
    exact expected_old_fingerprints, checks sync.json (host, port) conflict first, preserves sources metadata,
    updates known_hosts, sync.json host/port and vb-<name> browse copies."""
    # Enroll a second computer so we can test (host, port) conflict check before known_hosts is touched.
    assert host.join(name="laptop", host="192.0.2.20", port=22, root="/home/alice", host_keys=[HOST_KEY], join_id="join-2000")["state"] == "ready"
    write_json(host.web / "sources" / "desktop.json", {"root": "/data", "host": "192.168.1.10", "port": 22,
                                                       "enrolled_at": "2026-12-01T00:00:00Z"})
    old_fp = cvc.host_key_fingerprint(HOST_KEY)
    assert old_fp is not None

    # Wrong expected_old_fingerprints -> refused back to host_key_changed without touching known_hosts.
    stale = host.join(name="desktop", host="192.0.2.30", port=2222, root="/data", host_keys=[OTHER_KEY],
                      replace_host_key=True, expected_old_fingerprints=["SHA256:stale (ssh-ed25519)"], join_id="join-2001")
    assert stale["state"] == "host_key_changed" and stale["old_fingerprints"] == [old_fp]
    assert host.fake()["known_hosts"]["desktop"] == f"192.168.1.10 {HOST_KEY}\n"

    # (host, port) collision with laptop -> refused BEFORE overwriting known_hosts or sync.json.
    clash = host.join(name="desktop", host="192.0.2.20", port=22, root="/data", host_keys=[OTHER_KEY],
                      replace_host_key=True, expected_old_fingerprints=[old_fp], join_id="join-2002")
    assert clash["state"] == "failed" and "laptop" in clash["error"]
    assert host.fake()["known_hosts"]["desktop"] == f"192.168.1.10 {HOST_KEY}\n"

    # Root mismatch -> refused BEFORE overwriting known_hosts.
    bad_root = host.join(name="desktop", host="192.0.2.30", port=2222, root="/home/other", host_keys=[OTHER_KEY],
                         replace_host_key=True, expected_old_fingerprints=[old_fp], join_id="join-2003")
    assert bad_root["state"] == "failed" and "/data" in bad_root["error"]
    assert host.fake()["known_hosts"]["desktop"] == f"192.168.1.10 {HOST_KEY}\n"

    # Valid confirmed replacement with new IP/port -> updates known_hosts, sync.json, vb-desktop, sources record.
    ok = host.join(name="desktop", host="192.0.2.30", port=2222, root="/data", host_keys=[OTHER_KEY],
                   replace_host_key=True, expected_old_fingerprints=[old_fp], join_id="join-2004")
    assert ok["state"] == "ready" and ok["adopted"] is True and ok["root"] == "/data"
    fake = host.fake()
    assert fake["known_hosts"]["desktop"] == f"[192.0.2.30]:2222 {OTHER_KEY}\n"
    desk_sync = [e for e in fake["sync"]["sources"] if e["name"] == "desktop"][0]
    assert (desk_sync["host"], desk_sync["port"], desk_sync["rrsync_root"]) == ("192.0.2.30", 2222, "/data")
    assert fake["browse"]["desktop"] == "ok"
    src_rec = read_json(host.web / "sources" / "desktop.json")
    assert src_rec["root"] == "/data" and src_rec["host"] == "192.0.2.30" and src_rec["port"] == 2222
    assert src_rec["enrolled_at"] == "2026-12-01T00:00:00Z" and "host_fingerprints" not in src_rec

    # Empty known_hosts (old_fingerprints=[]) can also be replaced after explicit confirmation.
    write_json(host.state, {**host.fake(), "known_hosts": {**host.fake()["known_hosts"], "desktop": ""}})
    probe = host.join(name="desktop", host="192.0.2.30", port=2222, root="/data", host_keys=[HOST_KEY], join_id="join-2005")
    assert probe["state"] == "host_key_changed" and probe["old_fingerprints"] == []
    repaired = host.join(name="desktop", host="192.0.2.30", port=2222, root="/data", host_keys=[HOST_KEY],
                         replace_host_key=True, expected_old_fingerprints=[], join_id="join-2006")
    assert repaired["state"] == "ready" and host.fake()["known_hosts"]["desktop"] == f"[192.0.2.30]:2222 {HOST_KEY}\n"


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
    assert res["state"] == "host_key_changed" and "指纹" in res["error"]
    assert res["old_fingerprints"] == sorted([cvc.host_key_fingerprint(HOST_KEY), cvc.host_key_fingerprint(OTHER_KEY)])
    for text in ("", "# only a comment\n", f"@cert-authority * {HOST_KEY}\n", "192.168.1.10 broken-line\n"):
        res = with_known_hosts(text, [HOST_KEY], "join-0103")
        assert res["state"] == "host_key_changed", text
    assert host.fake()["zfs_calls"] == [] and read_json(host.snap_json)["sources"].keys() == {"desktop"}


def test_remove_archives_source_verifies_snapshots_and_allows_same_name_rejoin(
        host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    """Blocker 1 + Item 2: ordered archive (snap.json -> container -> ZFS rename+snapshot check+set -> web/host files),
    preserves other computers' host state, allows clean same-name rejoin, increments sequence on same-day repeat."""
    monkeypatch.setenv("CODE_VAULT_NOW", "1766016000")  # 2025-12-18T00:00:00Z
    host_state_dir = host.tmp / "host-state"
    host_state_dir.mkdir(parents=True, exist_ok=True)
    write_json(host_state_dir / "desktop.json", {"snapshots": ["code-20251218T000000Z-11111111"]})
    write_json(host_state_dir / "other.json", {"keep": True})
    write_json(host.web / "sources" / "desktop.json", {"root": "/data", "host": "192.168.1.10", "port": 22})
    write_json(host.web / "config" / "desktop.json", {"schema": 2, "revision": 1})
    write_json(host.web / "request" / "desktop.json", {"nonce": "web-1"})
    ds = f"{host.parent}/desktop"
    arch_parent = f"{host.parent.rsplit('/', 1)[0]}/archive"
    write_json(host.state, {**host.fake(), "snapshots": {ds: [["code-20251218T000000Z-11111111", "1001"]]}})

    res = host.send({"kind": "remove", "source": "desktop"})
    assert res["ok"] is True and res["source"] == "desktop"
    assert res["archived_dataset"] == f"{arch_parent}/desktop-20251218"
    arch_dir = Path(res["archive_dir"])
    assert arch_dir == host.tmp / "archive" / "desktop-20251218"
    assert read_json(arch_dir / "archive.json")["status"] == "archived"
    # 1) snap.json cleaned
    assert "desktop" not in read_json(host.snap_json)["sources"]
    # 2) container cleaned: mp0 deleted, rebooted, remove-user ran, sync.json emptied
    fake = host.fake()
    assert ["set", "--delete", "mp0"] in fake["calls"] and ["reboot"] in fake["calls"]
    assert ["exec", "remove-user", "desktop"] in fake["calls"]
    assert "mp0:" not in fake["conf"] and "desktop" not in fake["users"] and fake["sync"]["sources"] == []
    # 3) ZFS archived read-only & unmounted, snapshots+GUID preserved, never destroyed
    arch_ds = f"{arch_parent}/desktop-20251218"
    assert ds not in fake["datasets"] and arch_ds in fake["datasets"]
    assert fake["props"][arch_ds]["mountpoint"] == "none" and fake["props"][arch_ds]["readonly"] == "on"
    assert fake["snapshots"][arch_ds] == [["code-20251218T000000Z-11111111", "1001"]]
    assert not any(c[0] in ("destroy", "release", "rollback") for c in fake["zfs_calls"])
    # 4) web + host state files moved (other computer untouched)
    for kind in ("sources", "config", "status", "request"):
        assert not (host.web / kind / "desktop.json").exists()
        assert (arch_dir / "web" / kind / "desktop.json").is_file()
    assert not (host_state_dir / "desktop.json").exists() and (arch_dir / "host" / "desktop.json").is_file()
    assert read_json(host_state_dir / "other.json") == {"keep": True}

    # Re-add with the same name starts from an empty dataset; removing again same day uses -2.
    rejoined = host.join(name="desktop", host="192.0.2.10", root="/data", host_keys=[HOST_KEY], join_id="join-3001")
    assert rejoined["state"] == "ready" and rejoined["adopted"] is False
    res2 = host.send({"kind": "remove", "source": "desktop"})
    assert res2["ok"] is True and res2["archived_dataset"] == f"{arch_parent}/desktop-20251218-2"
    assert Path(res2["archive_dir"]) == host.tmp / "archive" / "desktop-20251218-2"


def test_remove_refuses_when_sync_container_stopped_with_zero_changes(host: Host) -> None:
    """Blocker 1: stopped sync container fails closed before creating archive record or touching snap.json."""
    before_snap = read_json(host.snap_json)
    write_json(host.state, {**host.fake(), "ct_running": False})
    res = host.send({"kind": "remove", "source": "desktop"})
    assert (res["ok"], res["code"]) == (False, "host_refused") and "没有在运行" in res["error"]
    assert read_json(host.snap_json) == before_snap
    assert not (host.tmp / "archive").exists() and host.fake()["zfs_calls"] == []


def test_remove_half_finished_blocks_re_enroll_and_cli_resume_completes_same_archive(
        host: Host, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Blocker 1 root cause: a failed rename or failed set leaves status='archiving' and keeps host_state_dir
    in place; re-enrolling with the same name is refused (never reuses a dataset with history); re-running
    `code-vault-intake remove --name desktop --json` reuses the exact archive tag and finishes cleanly."""
    monkeypatch.setenv("CODE_VAULT_NOW", "1766016000")
    host_state_dir = host.tmp / "host-state"
    host_state_dir.mkdir(parents=True, exist_ok=True)
    write_json(host_state_dir / "desktop.json", {"snapshots": ["code-20251218T000000Z-22222222"]})
    ds = f"{host.parent}/desktop"
    arch_parent = f"{host.parent.rsplit('/', 1)[0]}/archive"
    arch_ds = f"{arch_parent}/desktop-20251218"
    # Fail during zfs rename: snap.json dropped, container cleaned, archive.json status='archiving', host state kept.
    write_json(host.state, {**host.fake(), "snapshots": {ds: [["code-20251218T000000Z-22222222", "2002"]]},
                            "fail_zfs_verb": "rename"})
    failed = host.send({"kind": "remove", "source": "desktop"})
    assert failed["ok"] is False
    arch_dir = host.tmp / "archive" / "desktop-20251218"
    assert read_json(arch_dir / "archive.json")["status"] == "archiving"
    assert (host_state_dir / "desktop.json").is_file() and ds in host.fake()["datasets"]

    # Re-enrolling same name is refused while unfinished archive / host state / dataset snapshots exist!
    blocked = host.join(name="desktop", host="192.0.2.10", root="/data", host_keys=[HOST_KEY], join_id="join-4001")
    assert blocked["state"] == "failed" and "code-vault-intake remove --name desktop" in blocked["error"]
    assert "desktop" not in read_json(host.snap_json)["sources"]

    # Now fail during zfs set (AFTER rename succeeded!): dataset is gone, archived_ds exists, status still 'archiving'.
    write_json(host.state, {**host.fake(), "fail_zfs_verb": "set"})
    assert host.intake.main(["remove", "--name", "desktop", "--json"]) == 1
    out1 = json.loads(capsys.readouterr().out)
    assert out1["ok"] is False and ds not in host.fake()["datasets"] and arch_ds in host.fake()["datasets"]
    assert read_json(arch_dir / "archive.json")["status"] == "archiving"
    assert (host_state_dir / "desktop.json").is_file()

    # Clear fault and resume via CLI: MUST NOT exit 3, MUST reuse desktop-20251218 (not -2), set props and finish!
    write_json(host.state, {**host.fake(), "fail_zfs_verb": None})
    assert host.intake.main(["remove", "--name", "desktop", "--json"]) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2 == {"ok": True, "name": "desktop", "archived_dataset": arch_ds, "archive_dir": str(arch_dir)}
    assert read_json(arch_dir / "archive.json")["status"] == "archived"
    assert not (host_state_dir / "desktop.json").exists() and (arch_dir / "host" / "desktop.json").is_file()
    assert host.fake()["props"][arch_ds] == {"mountpoint": "none", "readonly": "on"}
    assert not (host.tmp / "archive" / "desktop-20251218-2").exists()

    # CLI exit codes: already gone -> 3; bad name -> 2.
    assert host.intake.main(["remove", "--name", "desktop", "--json"]) == 3
    assert json.loads(capsys.readouterr().out)["code"] == "not_enrolled"
    assert host.intake.main(["remove", "--name", "Bad Name", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["code"] == "invalid"


def test_enroll_refuses_existing_dataset_with_snapshots_or_host_state(host: Host) -> None:
    """Blocker 1 guard: enroll() never reuses an existing dataset that has snapshots or a lingering host state
    file, while still allowing retry of a genuinely empty dataset."""
    ds = f"{host.parent}/orphan"
    # Case 1: dataset exists with snapshots -> refused.
    write_json(host.state, {**host.fake(), "datasets": [*host.fake()["datasets"], ds],
                            "snapshots": {ds: [["code-20251218T000000Z-33333333", "3003"]]}})
    res = host.join(name="orphan", host="192.0.2.40", root="/data", host_keys=[HOST_KEY], join_id="join-5001")
    assert res["state"] == "failed" and "历史时间点" in res["error"] and "orphan" not in read_json(host.snap_json)["sources"]

    # Case 2: empty dataset, but host_state_dir/<name>.json still exists -> refused.
    write_json(host.state, {**host.fake(), "snapshots": {ds: []}})
    host_state = host.tmp / "host-state" / "orphan.json"
    host_state.parent.mkdir(parents=True, exist_ok=True)
    write_json(host_state, {"snapshots": []})
    res2 = host.join(name="orphan", host="192.0.2.40", root="/data", host_keys=[HOST_KEY], join_id="join-5002")
    assert res2["state"] == "failed" and "宿主机状态记录" in res2["error"]

    # Case 3: truly empty dataset, no host state, no unfinished archive -> allowed (enroll half-finished retry).
    host_state.unlink()
    os.makedirs(f"/{ds}", exist_ok=True)
    res3 = host.join(name="orphan", host="192.0.2.40", root="/data", host_keys=[HOST_KEY], join_id="join-5003")
    assert res3["state"] == "ready" and "orphan" in read_json(host.snap_json)["sources"]


def test_remove_unmounts_only_exact_snapshot_automounts_and_refuses_when_busy(
        host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ruling Q4: only `<mp>/.zfs/snapshot/<snap>` automounts matching the exact dataset are unmounted with
    `umount --`; unrelated mounts are untouched; busy automounts fail before zfs rename."""
    ds, mp = f"{host.parent}/desktop", f"/{host.parent}/desktop"
    snap_mount = f"{mp}/.zfs/snapshot/code-20251218T000000Z-aaaaaaaa"
    other_mount = f"/{host.parent}/laptop/.zfs/snapshot/code-20251218T000000Z-bbbbbbbb"
    mounts_file = host.tmp / "mounts.txt"
    umount_log = host.tmp / "umount.log"
    mounts_file.write_text(
        f"{snap_mount} {ds}@code-20251218T000000Z-aaaaaaaa zfs\n"
        f"{other_mount} {host.parent}/laptop@code-20251218T000000Z-bbbbbbbb zfs\n"
        f"{mp}/.zfs/snapshot/fake {ds}@fake ext4\n"
        f"{mp} {ds} zfs\n"
    )
    fake_findmnt = host.tmp / "fakefindmnt"
    fake_findmnt.write_text(f"#!/bin/sh\ncat '{mounts_file}'\n")
    fake_findmnt.chmod(0o755)
    busy_flag = host.tmp / "busy"
    fake_umount = host.tmp / "fakeumount"
    fake_umount.write_text(
        "#!/usr/bin/python3\nimport os, sys\n"
        f"open('{umount_log}', 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"if os.path.exists('{busy_flag}'): sys.exit(32)\n"
        f"t = sys.argv[-1]\n"
        f"lines = [l for l in open('{mounts_file}').readlines() if not l.startswith(t + ' ')]\n"
        f"open('{mounts_file}', 'w').writelines(lines)\n"
    )
    fake_umount.chmod(0o755)
    monkeypatch.setenv("FINDMNT_BIN", str(fake_findmnt))
    monkeypatch.setenv("UMOUNT_BIN", str(fake_umount))

    # Busy automount -> refused before zfs rename; dataset intact.
    busy_flag.write_text("1")
    busy_res = host.send({"kind": "remove", "source": "desktop"})
    assert (busy_res["ok"], busy_res["code"]) == (False, "host_refused") and "占用" in busy_res["error"]
    assert ds in host.fake()["datasets"]
    assert umount_log.read_text().splitlines() == [f"-- {snap_mount}"]

    # Clear busy -> resumes via CLI, unmounts ONLY the exact snapshot automount, renames & archives.
    busy_flag.unlink()
    assert host.intake.main(["remove", "--name", "desktop"]) == 0
    assert umount_log.read_text().splitlines() == [f"-- {snap_mount}", f"-- {snap_mount}"]
    assert other_mount in mounts_file.read_text(), "unrelated mount was never touched"
    assert ds not in host.fake()["datasets"]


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


# ------------------------------------------------------------------ migrate (design §9, subtask 5, decision Q1)

# A computer's own config the way f3d0b72's own page writes it: per-folder excludes are anchored paths (`patOf`: /a/b/).
# Its keep_all_days / keep_daily_days are not here: install.sh removes those retired keys from the sync container's
# cached copy on upgrade (retention is fixed in code now), and the container reads only the computer's other keys.
PC_VAULT = {"source_name": "desktop", "dirs": ["/data/projects", "/data/notes"], "exclude": ["node_modules", "*.pyc"],
            "dir_excludes": {"/data/projects": ["/old/", "/a/b/"]}, "keep_env": True, "respect_gitignore": True,
            "every_minutes": 20}
PC_SELECTION = {"globals": {"exclude": ["*.pyc", "node_modules"], "keep_env": True, "respect_gitignore": True},
                "units": [{"path": "/data/notes", "include": None, "exclude": []},
                          {"path": "/data/projects", "include": None, "exclude": ["a/b/", "old/"]}]}
A_DOC = {"schema": 1, "dirs": ["/data/projects"], "exclude": ["*.log"], "dir_excludes": {"/data/projects": ["/old/"]},
         "updated_at": "2026-12-12T09:00:00Z"}                     # what the A page (a489992) saved
EMPTY_DOC = {"schema": 1, "dirs": [], "exclude": [], "dir_excludes": {}, "updated_at": "2026-12-12T09:00:00Z"}  # joined
V2_DOC = cvc.selection_document(SELECTION, 3, "2026-12-13T00:00:00Z")


def _blocks(args: list[str]) -> list[Any]:
    """rsync filter args with every run of `-` rules as a sorted list: the order inside one decides nothing."""
    out: list[Any] = []
    run: list[str] = []
    for arg in args:
        if arg.startswith("--filter=- "):
            run.append(arg)
            continue
        if run:
            out.append(sorted(run))
            run = []
        out.append(arg)
    return out + ([sorted(run)] if run else [])


def test_the_f3d0b72_page_settings_become_a_selection_whose_rounds_run_the_very_same_rsync_filters() -> None:
    clean, err = cvc.validate_vault_config(PC_VAULT, expected_root="/data")
    assert err is None
    assert cvc.selection_from_vault_config(clean, root="/data") == (PC_SELECTION, None)
    merged, _err = cvc.selection_vault(clean, PC_SELECTION, root="/data")      # what a round runs with (code-vault-sync)
    for unit in PC_SELECTION["units"]:
        assert _blocks(cvc.build_rsync_filter_args(merged, unit["path"], cvc.unit_filter_rules(unit))) == \
            _blocks(cvc.build_rsync_filter_args(clean, unit["path"])), unit["path"]
    for change, needle in (({"dir_excludes": {"/data/projects": ["/a/*.log"]}}, "含通配符"),
                           ({"exclude": ["/build"]}, "以 / 开头"),
                           ({"dir_excludes": {"/data/projects": ["tmp/"]}}, "开头没有 /")):
        bad, err = cvc.validate_vault_config({**PC_VAULT, **change}, expected_root="/data")
        assert err is None, change
        selection, why = cvc.selection_from_vault_config(bad, root="/data")
        assert selection is None and needle in why, (change, why)


def _fake_set(host: Host, **fields: Any) -> None:
    write_json(host.state, {**host.fake(), **fields})


def _tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _migrate(host: Host, capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    rc = host.intake.migrate(list(args))
    out = capsys.readouterr()
    return rc, out.out, out.err


MIGRATE_CASES = [   # what install.sh found on the host, the document in config/, the branch, can it be migrated
    ("f3d0b72", None, "new", True),
    ("f3d0b72", A_DOC, "replace", True),
    ("f3d0b72", EMPTY_DOC, "replace", True),
    ("f3d0b72", V2_DOC, "replace", True),
    ("f3d0b72", "{not json", "replace", False),
    ("v2", None, "new", True),
    ("v2", V2_DOC, "keep_v2", True),
    ("v2", EMPTY_DOC, "keep_empty", True),
    ("v2", A_DOC, "keep_as_is", False),
    ("v2", {"schema": 7, "units": []}, "keep_as_is", False),
]


@pytest.mark.parametrize("programs, doc, branch, migrated", MIGRATE_CASES)
def test_migrate_takes_the_ruled_branch_says_why_and_its_check_writes_nothing(
        host: Host, capsys: pytest.CaptureFixture[str], programs: str, doc: Any, branch: str, migrated: bool) -> None:
    """Coordinator's rulings on subtask 5.  f3d0b72 on the host (the first upgrade): nothing in the web dir is in effect,
    the computer's own config is; a document there is backed up and replaced by that config (revision 1, or the one
    after a v2 selection's).  A v2 install ran before: a v2 selection and the empty start are kept; the A page's
    directories, or a document that is not readable, cannot be made a selection: stopped unless allowed, never
    overwritten.  --check says per computer what it found and which branch, and writes nothing."""
    cfg = host.web / "config" / "desktop.json"
    if doc is not None:
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(doc if isinstance(doc, str) else json.dumps(doc))
    original = cfg.read_bytes() if doc is not None else None
    _fake_set(host, sync_states={"desktop": {"last_valid_vault_config": PC_VAULT}})
    plan, backup = host.tmp / "plan.json", host.tmp / "backup"
    before = _tree(host.web)

    rc, out, _err = _migrate(host, capsys, "--programs", programs, "--check", "--plan-out", str(plan))
    assert rc == (0 if migrated else 3), out
    assert _tree(host.web) == before and not backup.exists(), "--check writes nothing"
    assert not [c for c in host.fake()["calls"] if c[0] == "exec" and c[1] in ("browse-user", "user", "write-sync")]
    assert host.intake.PROGRAMS_TEXT[programs] in out and host.intake.BRANCH_TEXT[branch] in out, out
    if migrated and branch in ("new", "replace"):
        revision = 4 if doc == V2_DOC else 1
        assert f"按电脑现在的配置生成修订 {revision}：" in out
        assert "单元 /data/projects  排除：a/b/、old/" in out and "全局：排除 *.pyc、node_modules；保留 .env：是；遵守 .gitignore：是" in out
    if doc == A_DOC and programs == "f3d0b72":
        assert out.count("A 版文档和电脑配置的差异：") == 1
        for line in ("目录：只有电脑配置里有 /data/notes", "全局排除：只有 A 版文档里有 *.log",
                     "全局排除：只有电脑配置里有 *.pyc、node_modules", "/data/projects 的排除：A 版文档 /old/；电脑配置 /a/b/、/old/"):
            assert "\n         " + line + "\n" in out, line
    if not migrated:
        assert "表示不了：" in out and "怎么办：" in out
        rc, _out, err = _migrate(host, capsys, "--programs", programs, "--expect", str(plan), "--backup-dir", str(backup))
        assert rc == 3 and "--allow-unmigrated" in err and _tree(host.web) == before, "stopped before writing"
        rc, _out, err = _migrate(host, capsys, "--programs", programs, "--expect", str(plan), "--backup-dir", str(backup),
                                 "--allow-unmigrated")
    else:
        rc, _out, err = _migrate(host, capsys, "--programs", programs, "--expect", str(plan), "--backup-dir", str(backup))
    assert rc == 0, err

    if branch == "replace":
        assert (backup / "desktop.json").read_bytes() == original, "the old document is kept"
    else:
        assert not backup.exists()
    if branch in ("keep_v2", "keep_empty", "keep_as_is"):
        assert cfg.read_bytes() == original, "never written over"
    elif migrated:
        saved = read_json(cfg)
        assert {k: saved[k] for k in ("schema", "revision", "globals", "units")} == {
            "schema": 2, "revision": 4 if doc == V2_DOC else 1, **PC_SELECTION}
    else:
        assert not cfg.exists(), "moved away (backed up): the rounds keep the computer's own folders"
    assert read_json(host.web / "sources" / "desktop.json")["root"] == "/data"
    assert host.fake()["browse"] == {"desktop": "ok"}, "the live-browsing account, through the one entry"


def test_a_computer_whose_config_a_selection_cannot_say_or_was_never_read_is_listed_with_why_and_what_to_do(
        host: Host, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = host.web / "config" / "desktop.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps(A_DOC))
    wild = {**PC_VAULT, "dir_excludes": {"/data/projects": ["/a/*.log"]}}
    for states, needle in (({"desktop": {"last_valid_vault_config": wild}}, "含通配符"),
                           ({"desktop": {"last_valid_vault_config": None}}, "还没有成功取到过这台电脑的配置"),
                           ({}, "读不到同步容器里这台电脑的状态文件")):
        _fake_set(host, sync_states=states)
        rc, out, _err = _migrate(host, capsys, "--programs", "f3d0b72", "--check")
        assert rc == 3 and needle in out and f"怎么办：{host.intake.UNMIGRATED_ADVICE}" in out, out
        assert "[迁移] 共 1 台电脑；1 台表示不了：desktop" in out
    backup = host.tmp / "backup"
    rc, _out, _err = _migrate(host, capsys, "--programs", "f3d0b72", "--backup-dir", str(backup), "--allow-unmigrated")
    assert rc == 0 and read_json(backup / "desktop.json") == A_DOC and not cfg.exists(), \
        "the A page's folders would come into effect with the new programs: kept aside, the computer's own ones stay"


@pytest.mark.parametrize("bad", ["", "data", "/", "/data/", "/data/../etc", 5, None])
def test_an_enrolment_record_whose_root_is_not_valid_is_no_root_and_joining_again_mends_it(
        host: Host, capsys: pytest.CaptureFixture[str], bad: Any) -> None:
    """Review st3rr U5 (common.source_root): nothing is saved for it, though the last round ran with /data; the
    migration stops for it with why; joining it again, which the page says to do, makes the record again from the
    root the container syncs from, and the selection can be saved then."""
    record = host.web / "sources" / "desktop.json"
    write_json(record, {"root": bad, "host": "192.168.1.10", "port": 22})
    for dry_run in (True, False):
        res = _save(host, 0, dry_run=dry_run)
        assert (res["ok"], res.get("code"), res.get("error")) == (False, "host_refused", cvc.NO_ROOT_TEXT), res
    assert not (host.web / "config" / "desktop.json").exists()
    _fake_set(host, sync_states={"desktop": {"last_valid_vault_config": PC_VAULT}})
    rc, out, _err = _migrate(host, capsys, "--programs", "f3d0b72", "--check")
    assert rc == 3 and "其中的根目录不合法" in out, out
    again = host.join(name="desktop", host="192.168.1.10", host_keys=[HOST_KEY], join_id="join-0009")
    assert (again["state"], again["adopted"], again["root"]) == ("ready", True, "/data"), again
    assert read_json(record)["root"] == "/data" and _save(host, 0)["ok"] is True


def test_migrate_stops_when_things_changed_since_the_check_and_a_rerun_takes_the_right_branch(
        host: Host, capsys: pytest.CaptureFixture[str]) -> None:
    cfg, plan = host.web / "config" / "desktop.json", host.tmp / "plan.json"
    _fake_set(host, sync_states={"desktop": {"last_valid_vault_config": PC_VAULT}})
    assert _migrate(host, capsys, "--programs", "f3d0b72", "--check", "--plan-out", str(plan))[0] == 0
    _fake_set(host, sync_states={"desktop": {"last_valid_vault_config": {**PC_VAULT, "dirs": ["/data/projects"]}}})
    rc, _out, err = _migrate(host, capsys, "--programs", "f3d0b72", "--expect", str(plan))
    assert rc == 1 and "和安装前的检查不一致" in err and not cfg.exists() and "browse" not in host.fake()

    _fake_set(host, sync_states={"desktop": {"last_valid_vault_config": PC_VAULT}})
    assert _migrate(host, capsys, "--programs", "f3d0b72")[0] == 0
    first = read_json(cfg)
    # The install stopped after this (say, while putting the new programs): the host still runs f3d0b72, so a rerun
    # is a first upgrade again and gives the same selection, one revision on; once v2 runs, it is kept as it is.
    backup = host.tmp / "backup"
    assert _migrate(host, capsys, "--programs", "f3d0b72", "--backup-dir", str(backup))[0] == 0
    again = read_json(cfg)
    assert (again["revision"], again["units"], again["globals"]) == (2, first["units"], first["globals"])
    assert read_json(backup / "desktop.json") == first
    before = cfg.read_bytes()
    rc, out, _err = _migrate(host, capsys, "--programs", "v2")
    assert rc == 0 and cfg.read_bytes() == before and host.intake.BRANCH_TEXT["keep_v2"] in out


OLD_CACHE = {**PC_VAULT, "keep_all_days": 7, "keep_daily_days": 30}   # what an f3d0b72 agent gave the sync


@pytest.mark.parametrize("programs, doc", [("f3d0b72", None), ("f3d0b72", A_DOC), ("v2", V2_DOC), ("v2", EMPTY_DOC)])
def test_migrate_takes_the_retired_retention_keys_out_of_the_cached_config_once_and_nothing_else(
        host: Host, capsys: pytest.CaptureFixture[str], programs: str, doc: Any) -> None:
    """Retention is fixed on PVE: the sync container's copy of a computer's config taken from an f3d0b72 agent still
    has keep_all_days and keep_daily_days, which the new sync refuses, and it falls back to that copy while the
    computer runs the old agent.  The check plans as if they were not there and says they go; migrate takes them out
    of sync-state.json (only them, written as code-vault-sync writes it), on every branch; a second run writes nothing."""
    if doc is not None:
        write_json(host.web / "config" / "desktop.json", doc)
    state = {"last_success": "2026-12-15T08:00:00Z", "last_valid_vault_config": OLD_CACHE,
             "last_host_request_nonce": None, "dir_file_counts": {"/data/projects": 12}, "known_dirs": ["/data/projects"],
             "unreachable": None}
    _fake_set(host, sync_states={"desktop": state})
    plan = host.tmp / "plan.json"

    rc, out, _err = _migrate(host, capsys, "--programs", programs, "--check", "--plan-out", str(plan))
    assert rc == 0, out
    assert "同步容器缓存的电脑配置里有旧版的保留天数（keep_all_days、keep_daily_days）：迁移时去掉" in out
    assert host.fake()["sync_states"]["desktop"] == state and "state_written" not in host.fake(), "--check writes nothing"

    rc, out, err = _migrate(host, capsys, "--programs", programs, "--expect", str(plan), "--backup-dir", str(host.tmp / "b"))
    assert rc == 0, err
    assert "desktop：同步容器缓存的电脑配置去掉了 keep_all_days、keep_daily_days" in out
    written = host.fake()["state_written"]
    assert written == [["desktop", cvc.json_file_bytes({**state, "last_valid_vault_config": PC_VAULT}).decode()]]
    assert host.fake()["browse"] == {"desktop": "ok"}

    rc, out, _err = _migrate(host, capsys, "--programs", "v2")
    assert rc == 0 and host.fake()["state_written"] == written, "nothing left to take out"
    assert "旧版的保留天数" not in out


def test_what_is_backed_up_is_migrated_first_and_a_browse_account_that_fails_stops_with_why(
        host: Host, capsys: pytest.CaptureFixture[str]) -> None:
    _fake_set(host, sync_states={"desktop": {"last_valid_vault_config": PC_VAULT}}, browse_answer="differs")
    rc, _out, err = _migrate(host, capsys, "--programs", "f3d0b72")
    assert rc == 1 and "迁移没有做完" in err and "vb-desktop" in err
    assert read_json(host.web / "config" / "desktop.json")["revision"] == 1, "the selection is there already"
    assert host.intake.main(["migrate"]) == 2 and host.intake.main(["what"]) == 2


def test_verify_tells_verify_sh_per_computer_what_is_right_and_what_is_wrong(
        host: Host, capsys: pytest.CaptureFixture[str]) -> None:
    """Ruling a and the coordinator's cross-account check, as verify.sh relays them: per computer with a root, its
    browse account (the helper's browse-check) and the audit of its copies against every other browse account and every
    sync account (the helper's browse-audit, which test_vault_ct_helper runs).  A computer with no root has none yet.
    Ruling c: who the migration left at revision 0, until a selection is saved for it."""
    snap = read_json(host.snap_json)
    snap["sources"]["laptop"] = {**snap["sources"]["desktop"], "container_user": "vs-laptop", "host_uid": 101002}
    write_json(host.snap_json, snap)
    write_json(host.web / "sources" / "desktop.json", {"root": "/data", "host": "192.168.1.10", "port": 22})
    write_json(host.tmp / "web.json", {"unmigrated": ["desktop", "laptop"]})
    write_json(host.web / "config" / "laptop.json", cvc.selection_document(SELECTION, 2, "2026-12-14T00:00:00Z"))
    _fake_set(host, browse={"desktop": "ok"})
    assert host.intake.main(["verify"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"note\tdesktop：迁移时表示不了，还是修订 0，备份电脑自己设置的目录。{host.intake.UNMIGRATED_ADVICE}",
        "ok\tlaptop：迁移时表示不了，之后已经在页面上保存了勾选（修订 2）",
        "ok\tdesktop：浏览账号 vb-desktop 有自己的 uid，拉取密钥和 known_hosts 的副本和同步账号的一致",
        "ok\tdesktop：副本的属主和权限正确，其他 3 个浏览和同步账号都读不到它的拉取密钥",
        "note\tlaptop：还不知道根目录，没有浏览账号（在页面上重新加入这台电脑后就有）"]
    assert host.fake()["audited"] == {"desktop": ["vb-laptop", "vs-desktop", "vs-laptop"]}

    _fake_set(host, browse={"desktop": "differs"}, audit={"desktop": [
        "mode\t/var/lib/code-vault-browse/desktop/id_pull\tvb-desktop:vb-desktop 644\tvb-desktop:vb-desktop 600",
        "group\tvs-laptop", "reads\tvb-laptop"]})
    assert host.intake.main(["verify"]) == 1
    bad = [line.split("\t")[1] for line in capsys.readouterr().out.splitlines() if line.startswith("bad\t")]
    fix = host.intake.BROWSE_FIX
    assert bad == [
        f"desktop：/var/lib/code-vault-browse/desktop/ 里的副本和同步账号现在的拉取密钥或 known_hosts 不一样，或者 id_pull 的属主和权限不对。{fix}",
        f"desktop：/var/lib/code-vault-browse/desktop/id_pull 的属主和权限是 vb-desktop:vb-desktop 644，应该是 vb-desktop:vb-desktop 600。{fix}",
        f"desktop：vs-laptop 在 vb-desktop 组里，能读到 desktop 的拉取密钥副本。{fix}",
        f"desktop：vb-laptop 能读到 /var/lib/code-vault-browse/desktop/id_pull。{fix}"]
    assert host.intake.main(["verify", "extra"]) == 2
