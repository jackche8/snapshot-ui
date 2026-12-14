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
if tool == "id":
    assert args[0] == "-u", args
    save(0, f"{db['passwd'][args[1]]}\n") if args[1] in db["passwd"] else save(1)
if tool == "useradd":
    name = args[-1]
    assert "--system" in args and "-U" in args, args          # the browse account: a system user, own group
    uid = 900 + sum(1 for u in db["passwd"].values() if u < 1000)
    db["passwd"][name] = db["groups"][name] = uid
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
    owner = db["owners"].get(path, ["root", "root"])[0]
    save(0, fmt.replace("%U", owner).replace("%a", format(stat.S_IMODE(os.stat(path).st_mode), "o")) + "\n") \
        if os.path.exists(path) else save(1)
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
        for name in ("getent", "id", "useradd", "install", "mv", "stat"):
            (self.bin / name).symlink_to(tool)
        self.browse = self.root / "var/lib/code-vault-browse/desktop"

    def run(self, verb: str, *args: str, prefix: str | None = None, stdin: str = "") -> subprocess.CompletedProcess[str]:
        # exactly the argv code-vault-intake hands to `pct exec ... --`, with a prefix instead of CT_ROOT
        argv = ["/bin/bash", "-c", INTAKE.CT_HELPER, "code-vault-enroll",
                str(self.root) if prefix is None else prefix, verb, *args]
        return subprocess.run(argv, input=stdin, capture_output=True, text=True, check=False, timeout=30,
                              env={"PATH": f"{self.bin}:/usr/bin:/bin", "FAKE_DB": str(self.db), "LANG": "C.UTF-8"})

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
