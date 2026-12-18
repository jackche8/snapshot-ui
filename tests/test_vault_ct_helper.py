"""The sync container's helper of code-vault-intake (CT_HELPER), its bash itself, run here.

test_vault_intake fakes `pct exec` and never runs the helper.  This runs its browse verbs with bash on this
machine: the files under a temporary directory given as the helper's path prefix (its first argument; always
"" in production, coordinator's ruling: never an environment variable), and the account and ownership commands
(getent, id, useradd, install, stat, mv) replaced by small fakes that keep accounts and owners in a JSON file.
Nothing runs as root and no account is created on this machine.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest

from conftest import SYSTEM_DIR, load_script_module

INTAKE = load_script_module(SYSTEM_DIR / "code-vault-intake", "code_vault_intake_ct_helper")

# One Python file for every faked command; it looks at the name it was called by.
FAKE_TOOLS = r'''#!/usr/bin/python3
import json, os, shutil, sys
db_path = os.environ["FAKE_DB"]
db = json.load(open(db_path))
tool, args = os.path.basename(sys.argv[0]), sys.argv[1:]
db["log"].append([tool, *args])

def save(rc=0, out=""):
    json.dump(db, open(db_path, "w"))
    sys.stdout.write(out)
    sys.exit(rc)

def known(user):
    return user == "root" or user in db["passwd"]

if tool == "getent":
    table = db["passwd"] if args[0] == "passwd" else db["groups"]
    save(0, f"{args[1]}:x:{table[args[1]]}\n") if args[1] in table else save(2)
def groups_of(user):
    return {user} | set(db.get("member_of", {}).get(user, []))

if tool == "id":
    assert args[0] in ("-u", "-Gn"), args
    if args[1] not in db["passwd"]:
        save(1)
    save(0, f"{db['passwd'][args[1]]}\n") if args[0] == "-u" else save(0, " ".join(sorted(groups_of(args[1]))) + "\n")
if tool == "runuser":                    # runuser -u <user> -- test -r <path>, by owners and mode bits
    assert args[0] == "-u" and args[2:5] == ["--", "test", "-r"], args
    user, path = args[1], args[5]
    if user not in db["passwd"]:
        save(1)
    def allowed(p, bit):
        owner, group = db["owners"].get(p, ["root", "root"])
        mode = stat.S_IMODE(os.stat(p).st_mode)
        return bool(mode & (bit << 6) if owner == user else mode & (bit << 3) if group in groups_of(user) else mode & bit)
    parents, d = [], os.path.dirname(path)
    while d.startswith(os.environ["FAKE_ROOT"]) and d != os.environ["FAKE_ROOT"]:
        parents.append(d)
        d = os.path.dirname(d)
    ok = os.path.exists(path) and all(allowed(d, 1) for d in parents) and allowed(path, 4)
    save(0 if ok else 1)
if tool == "useradd":
    name = args[-1]
    assert "--system" in args and "-U" in args, args          # the browse account: a system user, own group
    uid = 900 + sum(1 for u in db["passwd"].values() if u < 1000)
    db["passwd"][name] = db["groups"][name] = uid
    save()
if tool == "userdel":
    name = args[-1]
    if name not in db["passwd"]:
        save(6)
    db["passwd"].pop(name, None)
    db["groups"].pop(name, None)
    save()
if tool == "groupdel":
    name = args[-1]
    if name not in db["groups"]:
        save(6)
    db["groups"].pop(name, None)
    save()
if tool == "install":
    opts, rest, i = {}, [], 0
    while i < len(args):
        if args[i] in ("-o", "-g", "-m"):
            opts[args[i]] = args[i + 1]; i += 2
        elif args[i] == "-d":
            opts["-d"] = True; i += 1
        else:
            rest.append(args[i]); i += 1
    if not known(opts.get("-o", "root")) or not (opts.get("-g", "root") == "root" or opts["-g"] in db["groups"]):
        save(1)
    targets = rest if opts.get("-d") else rest[1:]
    for t in targets:
        if opts.get("-d"):
            os.makedirs(t, exist_ok=True)
        else:
            shutil.copyfile(rest[0], t)
        os.chmod(t, int(opts.get("-m", "755"), 8))
        db["owners"][t] = [opts.get("-o", "root"), opts.get("-g", "root")]
    save()
if tool == "mv":
    src, dst = [a for a in args if not a.startswith("-")]
    os.replace(src, dst)
    if src in db["owners"]:
        db["owners"][dst] = db["owners"].pop(src)
    save()
if tool == "stat":
    assert args[0] == "-c", args
    fmt, path = args[1], args[2]
    owner, group = db["owners"].get(path, ["root", "root"])
    save(0, fmt.replace("%U", owner).replace("%G", group).replace("%a", format(stat.S_IMODE(os.stat(path).st_mode), "o"))
         + "\n") if os.path.exists(path) else save(1)
save(99)
'''.replace("import json, os, shutil, sys", "import json, os, shutil, stat, sys")


class Container:
    """The sync container's files under a prefix, and the fake account database."""

    def __init__(self, tmp: Path) -> None:
        self.root = tmp / "ct"
        self.ssh = self.root / "var/lib/code-vault-sync/desktop/.ssh"
        self.ssh.mkdir(parents=True)
        (self.ssh / "pull_key").write_text("PULL KEY ONE\n")
        (self.ssh / "known_hosts").write_text("192.0.2.10 ssh-ed25519 AAAA\n")
        (self.root / "etc/code-vault").mkdir(parents=True)
        (self.root / "etc/code-vault/sync.json").write_text('{"sources": []}\n')
        self.db = tmp / "db.json"
        self.db.write_text(json.dumps({"passwd": {"vs-desktop": 1001}, "groups": {"vs-desktop": 1001},
                                       "owners": {}, "log": []}))
        self.bin = tmp / "bin"
        self.bin.mkdir()
        tool = self.bin / "fake-tool"
        tool.write_text(FAKE_TOOLS)
        tool.chmod(0o755)
        for name in ("getent", "id", "useradd", "userdel", "groupdel", "install", "mv", "stat", "runuser"):
            (self.bin / name).symlink_to(tool)
        self.browse = self.root / "var/lib/code-vault-browse/desktop"

    def run(self, verb: str, *args: str, prefix: str | None = None, stdin: str = "") -> subprocess.CompletedProcess[str]:
        # exactly the argv code-vault-intake hands to `pct exec ... --`, with a prefix instead of CT_ROOT
        argv = ["/bin/bash", "-c", INTAKE.CT_HELPER, "code-vault-enroll",
                str(self.root) if prefix is None else prefix, verb, *args]
        return subprocess.run(argv, input=stdin, capture_output=True, text=True, check=False, timeout=30,
                              env={"PATH": f"{self.bin}:/usr/bin:/bin", "FAKE_DB": str(self.db), "LANG": "C.UTF-8",
                                   "FAKE_ROOT": str(self.root)})

    def state(self) -> dict[str, Any]:
        return json.loads(self.db.read_text())

    def owner(self, path: Path) -> tuple[str, str, int]:
        user, group = self.state()["owners"][str(path)]
        return user, group, stat.S_IMODE(path.stat().st_mode)

    def put_db(self, **changes: Any) -> None:
        self.db.write_text(json.dumps({**self.state(), **changes}))


@pytest.fixture
def ct(tmp_path: Path) -> Container:
    return Container(tmp_path)


def test_production_calls_the_helper_with_no_prefix() -> None:
    assert INTAKE.CT_ROOT == ""
    assert 'root="$1"; verb="$2"; name="${3:-}"' in INTAKE.CT_HELPER


def test_the_browse_account_has_its_own_uid_and_copies_only_it_can_read(ct: Container) -> None:
    """Design §7.5 with the coordinator's modes: /var/lib/code-vault-browse root:root 0755, <name>/ root:vb-<name>
    0750, id_pull vb-<name> 0600 (the pull key, byte for byte), known_hosts 0644."""
    assert ct.run("browse-check", "desktop").stdout == "no-account\n"
    done = ct.run("browse-user", "desktop")
    assert (done.returncode, done.stdout) == (0, "ok\n"), done.stderr
    st = ct.state()
    assert st["passwd"]["vb-desktop"] != st["passwd"]["vs-desktop"] and st["groups"]["vb-desktop"] == st["passwd"]["vb-desktop"]
    assert ct.owner(ct.browse.parent) == ("root", "root", 0o755)
    assert ct.owner(ct.browse) == ("root", "vb-desktop", 0o750)
    assert ct.owner(ct.browse / "id_pull") == ("vb-desktop", "vb-desktop", 0o600)
    assert ct.owner(ct.browse / "known_hosts") == ("root", "root", 0o644)
    assert (ct.browse / "id_pull").read_bytes() == (ct.ssh / "pull_key").read_bytes()
    assert (ct.browse / "known_hosts").read_bytes() == (ct.ssh / "known_hosts").read_bytes()
    assert sorted(os.listdir(ct.browse)) == ["id_pull", "known_hosts"], "no .new file is left behind"
    assert ct.run("browse-check", "desktop").stdout == "ok\n"


def test_running_it_again_keeps_the_account_and_refreshes_the_copies(ct: Container) -> None:
    ct.run("browse-user", "desktop")
    uid = ct.state()["passwd"]["vb-desktop"]
    (ct.ssh / "pull_key").write_text("PULL KEY TWO\n")             # the computer joined again with a new key
    assert ct.run("browse-check", "desktop").stdout == "differs\n"
    assert ct.run("browse-user", "desktop").stdout == "ok\n"
    assert (ct.browse / "id_pull").read_text() == "PULL KEY TWO\n" and ct.state()["passwd"]["vb-desktop"] == uid
    assert [c for c in ct.state()["log"] if c[0] == "useradd"].__len__() == 1, "the account is made once"


@pytest.mark.parametrize("damage,word", [
    ("same uid", "same-uid"), ("no key copy", "no-copy"), ("no known_hosts copy", "no-copy"),
    ("key copy readable by others", "differs"), ("key copy owned by root", "differs"),
    ("known_hosts copy differs", "differs"),
])
def test_the_check_says_what_is_wrong(ct: Container, damage: str, word: str) -> None:
    assert ct.run("browse-user", "desktop").stdout == "ok\n"
    st = ct.state()
    if damage == "same uid":
        ct.put_db(passwd={**st["passwd"], "vb-desktop": st["passwd"]["vs-desktop"]})
    elif damage == "no key copy":
        (ct.browse / "id_pull").unlink()
    elif damage == "no known_hosts copy":
        (ct.browse / "known_hosts").unlink()
    elif damage == "key copy readable by others":
        (ct.browse / "id_pull").chmod(0o644)
    elif damage == "key copy owned by root":
        ct.put_db(owners={**st["owners"], str(ct.browse / "id_pull"): ["root", "root"]})
    else:
        (ct.browse / "known_hosts").write_text("192.0.2.99 ssh-ed25519 BBBB\n")
    assert ct.run("browse-check", "desktop").stdout == f"{word}\n"


def test_a_prefix_that_is_not_an_absolute_path_is_refused_before_anything_runs(ct: Container) -> None:
    res = ct.run("browse-user", "desktop", prefix="relative/dir")
    assert res.returncode == 2 and "bad root prefix" in res.stderr and ct.state()["log"] == []


def test_the_other_verbs_read_and_write_under_the_prefix(ct: Container) -> None:
    assert ct.run("read-sync").stdout == '{"sources": []}\n'
    assert ct.run("write-sync", stdin='{"sources": [1]}\n').returncode == 0
    assert (ct.root / "etc/code-vault/sync.json").read_text() == '{"sources": [1]}\n'
    (ct.ssh.parent / "sync-state.json").write_text('{"last_valid_vault_config": null}\n')
    assert ct.run("read-state", "desktop").stdout == '{"last_valid_vault_config": null}\n'
    assert ct.run("read-known-hosts", "desktop").stdout == "192.0.2.10 ssh-ed25519 AAAA\n"


def test_write_state_replaces_the_state_file_whole_with_its_owner_and_mode(ct: Container) -> None:
    """migrate takes the retired retention keys out of the computer's cached config through this verb: the new content
    goes to a file of the same owner and mode as the state file (vs-<name>, 0600 as code-vault-sync writes it), which
    is then renamed over it; nothing is left beside it.  With no state file there is nothing to replace."""
    state = ct.ssh.parent / "sync-state.json"
    state.write_text('{"last_valid_vault_config": {"keep_all_days": 7}}\n')
    state.chmod(0o600)
    ct.put_db(owners={str(state): ["vs-desktop", "vs-desktop"]})
    res = ct.run("write-state", "desktop", stdin='{"last_valid_vault_config": {}}\n')
    assert res.returncode == 0, res.stderr
    assert state.read_text() == '{"last_valid_vault_config": {}}\n'
    assert ct.owner(state) == ("vs-desktop", "vs-desktop", 0o600)
    assert sorted(p.name for p in state.parent.iterdir()) == [".ssh", "sync-state.json"], "nothing is left beside it"
    assert ct.run("read-state", "desktop").stdout == '{"last_valid_vault_config": {}}\n'

    state.unlink()
    res = ct.run("write-state", "desktop", stdin="{}\n")
    assert res.returncode != 0 and not state.exists() and sorted(p.name for p in state.parent.iterdir()) == [".ssh"]


OTHERS = ("vb-laptop", "vs-desktop", "vs-laptop")


def _audit(ct: Container) -> list[list[str]]:
    res = ct.run("browse-audit", "desktop", *OTHERS)
    assert res.returncode == 0 and res.stdout.endswith("done\n"), res.stdout + res.stderr
    return [line.split("\t") for line in res.stdout.splitlines()[:-1]]


@pytest.mark.parametrize("damage, found", [
    ("none", []),
    ("key copy 0644", [["mode", "{b}/id_pull", "vb-desktop:vb-desktop 644", "vb-desktop:vb-desktop 600"]]),
    ("directory and key copy open", [["mode", "{b}", "root:vb-desktop 755", "root:vb-desktop 750"],
                                     ["mode", "{b}/id_pull", "vb-desktop:vb-desktop 644", "vb-desktop:vb-desktop 600"],
                                     ["reads", "vb-laptop"], ["reads", "vs-desktop"], ["reads", "vs-laptop"]]),
    ("sync account in the browse group", [["group", "vs-desktop"]]),
    ("key copy group readable, laptop in the group", [["mode", "{b}/id_pull", "vb-desktop:vb-desktop 640", "vb-desktop:vb-desktop 600"],
                                                     ["group", "vb-laptop"], ["reads", "vb-laptop"]]),
    ("known_hosts owned by the browse account", [["mode", "{b}/known_hosts", "vb-desktop:root 644", "root:root 644"]]),
    ("parent directory writable", [["mode", "{p}", "root:root 777", "root:root 755"]]),
    ("no copies", [["mode", "{b}", "missing", "root:vb-desktop 750"], ["mode", "{b}/id_pull", "missing", "vb-desktop:vb-desktop 600"],
                   ["mode", "{b}/known_hosts", "missing", "root:root 644"]]),
])
def test_the_audit_names_every_owner_mode_and_account_that_is_wrong(ct: Container, damage: str,
                                                                    found: list[list[str]]) -> None:
    """Coordinator's ruling for verify.sh: the owners and modes, `id -Gn` of every other browse and sync account, and
    `runuser -u <account> -- test -r .../id_pull` for each (here by owners and mode bits, parent directories included):
    the key copy is readable by its browse account only."""
    for name, uid in (("vs-laptop", 1002), ("vb-laptop", 902)):
        ct.put_db(passwd={**ct.state()["passwd"], name: uid}, groups={**ct.state()["groups"], name: uid})
    assert ct.run("browse-user", "desktop").stdout == "ok\n"
    st = ct.state()
    if damage == "key copy 0644":
        (ct.browse / "id_pull").chmod(0o644)
    elif damage == "directory and key copy open":
        ct.browse.chmod(0o755)
        (ct.browse / "id_pull").chmod(0o644)
    elif damage == "sync account in the browse group":
        ct.put_db(member_of={"vs-desktop": ["vb-desktop"]})
    elif damage == "key copy group readable, laptop in the group":
        (ct.browse / "id_pull").chmod(0o640)
        ct.put_db(member_of={"vb-laptop": ["vb-desktop"]})
    elif damage == "known_hosts owned by the browse account":
        ct.put_db(owners={**st["owners"], str(ct.browse / "known_hosts"): ["vb-desktop", "root"]})
    elif damage == "parent directory writable":
        ct.browse.parent.chmod(0o777)
    elif damage == "no copies":
        for f in ("id_pull", "known_hosts"):
            (ct.browse / f).unlink()
        ct.browse.rmdir()
    want = [[f.format(b=ct.browse, p=ct.browse.parent) for f in line] for line in found]
    assert _audit(ct) == want


def test_remove_user_cleans_accounts_keys_and_empty_mirror_safely(ct: Container) -> None:
    """remove-user deletes vs-/vb- users and groups, removes sync & browse dirs, only rmdirs an empty mirror
    dir (never wipes a non-empty mirror), leaves other computers alone, is idempotent, and rejects bad names."""
    assert ct.run("browse-user", "desktop").stdout == "ok\n"
    # A second computer must stay completely untouched.
    other_sync = ct.root / "var/lib/code-vault-sync/laptop/.ssh"
    other_sync.mkdir(parents=True)
    (other_sync / "pull_key").write_text("LAPTOP KEY\n")
    ct.put_db(passwd={**ct.state()["passwd"], "vs-laptop": 1002, "vb-laptop": 902},
              groups={**ct.state()["groups"], "vs-laptop": 1002, "vb-laptop": 902, "vs-desktop": 1001})
    mirror = ct.root / "mirror/desktop"
    mirror.mkdir(parents=True)

    res = ct.run("remove-user", "desktop")
    assert res.returncode == 0, res.stderr
    st = ct.state()
    assert "vs-desktop" not in st["passwd"] and "vb-desktop" not in st["passwd"]
    assert "vs-desktop" not in st["groups"] and "vb-desktop" not in st["groups"]
    assert not (ct.root / "var/lib/code-vault-sync/desktop").exists()
    assert not ct.browse.exists()
    assert not mirror.exists()
    assert (other_sync / "pull_key").read_text() == "LAPTOP KEY\n"
    assert "vs-laptop" in st["passwd"] and "vb-laptop" in st["passwd"]

    # Non-empty /mirror/<name> (e.g. if a bind mount were still attached) is NEVER wiped (rmdir only).
    mirror.mkdir(parents=True)
    (mirror / "keep.txt").write_text("precious\n")
    again = ct.run("remove-user", "desktop")
    assert again.returncode == 0, again.stderr
    assert (mirror / "keep.txt").read_text() == "precious\n"

    for bad in ("", "../etc", "-desktop", "Desk"):
        assert ct.run("remove-user", bad).returncode == 2, bad
