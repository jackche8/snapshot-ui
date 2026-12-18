"""Part B: the PVE deployment scripts (deploy/pve/), run against fake pct / zfs / systemctl in a throw-away root.

What these tests can show: the scripts are repeatable, refuse unsafe layouts, never issue a destructive command, keep
the old programs for rollback, and that verify.sh notices a wrong layout.  What they cannot show is how a real PVE
host behaves (LXC, ZFS snapshot automount, systemd sandboxing); docs/pve-deploy.md says so.
"""

from __future__ import annotations

import fcntl
import functools
import hashlib
import json
import os
import pty
import re
import select
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
import types
from pathlib import Path
from typing import Any

import pytest

from conftest import CODE_VAULT_COMMON_PATH, PROJECT_ROOT, SYSTEM_DIR, load_script_module, read_json, write_json
from test_rejoin_then_round import PC_VAULT as ROUND_PC, T_SEED, World, f3  # noqa: F401  (f3: the fixture)

CVC = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_pve_deploy")

DEPLOY = PROJECT_ROOT / "deploy" / "pve"

FAKE_PCT = r'''#!/usr/bin/env python3
import fcntl, json, os, shutil, sys
state_path = os.environ["FAKE_STATE"]
state = json.load(open(state_path))
args = sys.argv[1:]
state["pct_log"].append(args)
def snap_lock_held():
    """Whether someone holds code-vault-snap's lock now (install.sh does while it puts programs)."""
    with open(os.environ["FAKE_SNAP_LOCK"], "a+") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
def save():
    json.dump(state, open(state_path, "w"))
def trace(*words):
    """Into Pve.trace_writes' log too (when it is on): the host's and the containers' writes in one order."""
    log = os.path.join(os.path.dirname(os.environ["FAKE_CT_ROOT"]), "writes.log")
    if os.path.exists(log):
        with open(log, "a") as fh:
            fh.write(" ".join(["pct", "held" if snap_lock_held() else "free", *words]) + "\n")
verb, ctid = args[0], (args[1] if len(args) > 1 else "")
cts = state["cts"]
rc = 0
if verb == "create":
    opts = dict(zip(args[3::2], args[4::2]))
    storage = opts.get("--rootfs", "local-lvm:2").split(":", 1)[0]
    cfg = ["hostname: " + opts["--hostname"], "unprivileged: " + opts["--unprivileged"],
           "rootfs: %s:vm-%s-disk-0,size=2G" % (storage, ctid)]
    if "--net0" in opts:
        cfg.append("net0: " + opts["--net0"])
    cts[ctid] = {"running": False, "config": cfg}
elif ctid not in cts:
    print("Configuration file 'nodes/pve/lxc/%s.conf' does not exist" % ctid, file=sys.stderr)
    rc = 2
elif verb == "status":
    print("status: " + ("running" if cts[ctid]["running"] else "stopped"))
elif verb == "start" and os.environ.get("FAKE_PCT_FAIL_START") == ctid:
    print("startup for container '%s' failed" % ctid, file=sys.stderr)
    rc = 1
elif verb in ("start", "reboot"):
    cts[ctid]["running"] = True
elif verb in ("shutdown", "stop"):
    cts[ctid]["running"] = False
elif verb == "config":
    print("\n".join(cts[ctid]["config"]))
elif verb == "set":
    if args[2] == "--delete" and len(args) >= 4:
        key = args[3]
        cts[ctid]["config"] = [line for line in cts[ctid]["config"] if not line.startswith(key + ":")]
    elif args[2] == "-mp0":
        cts[ctid]["config"].append("mp0: " + args[3])
    else:
        cts[ctid]["config"].append(" ".join(args[2:]))
elif verb == "destroy":
    if cts[ctid]["running"]:
        print("unable to destroy CT %s - container is running" % ctid, file=sys.stderr)
        rc = 255
    else:
        del cts[ctid]
elif verb == "push" and os.environ.get("FAKE_PCT_FAIL_PUSH") == args[3]:
    print("failed to push " + args[3], file=sys.stderr)
    rc = 1
elif verb == "push":
    dest = os.path.join(os.environ["FAKE_CT_ROOT"], ctid, args[3].lstrip("/"))
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    shutil.copyfile(args[2], dest)
    if "--perms" in args:
        os.chmod(dest, int(args[args.index("--perms") + 1], 8))
    state.setdefault("writes", []).append(["push", ctid, args[3], snap_lock_held()])
    trace("push", ctid, args[3])
elif verb == "pull":
    src = os.path.join(os.environ["FAKE_CT_ROOT"], ctid, args[2].lstrip("/"))
    if os.path.isfile(src):
        shutil.copyfile(src, args[3])
    else:
        rc = 1
elif verb == "exec":
    state.setdefault("exec_ttys", []).append([ctid, *args[3:5], [os.isatty(fd) for fd in (0, 1, 2)]])
    cmd = args[3:]
    ct_root = os.path.join(os.environ["FAKE_CT_ROOT"], ctid)
    if cmd[:2] == ["/bin/bash", "-c"] and cmd[3:5] == ["code-vault-enroll", ""]:   # code-vault-intake's CT_HELPER
        hverb, hargs = cmd[5], cmd[6:]
        if os.environ.get("FAKE_PCT_FAIL_HELPER") == hverb:              # as when the container's disk is full
            print("failed: " + hverb, file=sys.stderr)
            sys.exit(1)
        files = {"read-sync": "etc/code-vault/sync.json",
                 "read-state": "var/lib/code-vault-sync/%s/sync-state.json" % (hargs[0] if hargs else "")}
        if hverb in files:
            path = os.path.join(ct_root, files[hverb])
            if os.path.isfile(path):
                print(open(path).read(), end="")
            else:
                rc = 1
        elif hverb == "write-state":                                      # the whole file, its mode kept
            path = os.path.join(ct_root, "var/lib/code-vault-sync/%s/sync-state.json" % hargs[0])
            if os.path.isfile(path):
                data = sys.stdin.read()
                with open(path + ".new", "w") as fh:
                    fh.write(data)
                os.chmod(path + ".new", os.stat(path).st_mode & 0o7777)
                os.replace(path + ".new", path)
                state.setdefault("state_written", []).append([hargs[0], data])
            else:
                rc = 1
        elif hverb == "browse-audit":
            cts[ctid].setdefault("audited", {})[hargs[0]] = hargs[1:]
            print("".join(line + "\n" for line in cts[ctid].get("audit", {}).get(hargs[0], []) + ["done"]), end="")
        elif hverb in ("browse-user", "browse-check"):
            if hverb == "browse-user":
                cts[ctid].setdefault("browse", {})[hargs[0]] = cts[ctid].get("browse_answer", "ok")
            print(cts[ctid].get("browse", {}).get(hargs[0], "no-account"))
        else:
            rc = 2
    elif cmd[:2] == ["mv", "-fT"]:
        os.replace(os.path.join(ct_root, cmd[2].lstrip("/")), os.path.join(ct_root, cmd[3].lstrip("/")))
        state.setdefault("writes", []).append(["mv", ctid, cmd[2], cmd[3], snap_lock_held()])
        trace("mv", ctid, cmd[2], cmd[3])
    elif cmd[:3] == ["rm", "-f", "--"]:
        target = os.path.join(ct_root, cmd[3].lstrip("/"))
        if os.path.lexists(target):
            os.remove(target)
    elif cmd[:2] == ["rsync", "--version"]:
        print(cts[ctid].get("rsync", "rsync  version 3.5.2  protocol version 32"))
    elif cmd[:1] == ["install"]:
        cts[ctid].setdefault("dirs", []).append(cmd[-1])
    elif cmd[:2] == ["env", "-i"] and "browse" in cmd:                 # code-vault-live, as vb-<name>
        cts[ctid].setdefault("browsed", []).append(cmd[cmd.index("-u") + 1])
        print(cts[ctid].get("browse_output", '{"ok": true, "path": "", "entries": [], "next_cursor": null, "total": 0, "too_many": false}'))
        rc = int(cts[ctid].get("browse_rc", 0))
    elif cmd[:2] == ["test", "-s"]:
        rc = 0 if cts[ctid].get("password") else 1
    elif "set-password" in cmd:
        cts[ctid]["password"] = sys.stdin.readline().strip()
    elif cmd[:2] == ["test", "-e"]:
        rc = 1
    elif cmd[:1] == ["find"]:
        print(cts[ctid].get("keys", ""), end="")
    elif cmd[:2] == ["systemctl", "show"]:
        print("vaultweb")
save()
sys.exit(rc)
'''

FAKE_ZFS = r'''#!/usr/bin/env python3
import json, os, sys
state_path = os.environ["FAKE_STATE"]
state = json.load(open(state_path))
args = sys.argv[1:]
state["zfs_log"].append(args)
rc = 0
if args[0] == "list" and "snapshot" in args:
    print("\n".join(state["snapshots"].get(args[-1], [])))
elif args[0] == "list":
    target = args[-1]
    if target not in state["datasets"]:
        rc = 1
    elif "-d" in args and args[args.index("-d") + 1] == "1":
        prefix = target + "/"
        found = [d for d in sorted(state["datasets"]) if d == target or (d.startswith(prefix) and "/" not in d[len(prefix):])]
        print("\n".join(found))
    else:
        print(target)
elif args[0] == "get":
    print(state["datasets"].get(args[-1], {}).get(args[-2], "0"))
elif args[0] == "create":
    props = dict(a.split("=", 1) for a in args[1:-1] if "=" in a)
    state["datasets"][args[-1]] = props
else:
    rc = 9
json.dump(state, open(state_path, "w"))
sys.exit(rc)
'''

FAKE_SYSTEMCTL = r'''#!/usr/bin/env python3
import json, os, sys
state_path = os.environ["FAKE_STATE"]
state = json.load(open(state_path))
args = [a for a in sys.argv[1:] if not a.startswith("--") or a == "--now"]
state["systemctl_log"].append(sys.argv[1:])
active = state["active"]
rc = 0
verb = args[0] if args else ""
units = [a for a in args[1:] if a != "--now" and not a.startswith("-")]
enabled = state.setdefault("enabled", {})
if verb in ("enable", "disable"):
    enabled.update({u: verb == "enable" for u in units})
if verb == "is-active":
    countdown = state.get("active_countdown", {})
    still = True
    for u in units:
        if u in countdown and countdown[u] > 0:
            countdown[u] -= 1
            if countdown[u] == 0:
                active[u] = False
        if not active.get(u):
            still = False
    rc = 0 if still else 3
elif verb == "is-enabled":
    rc = 0 if all(enabled.get(u) for u in units) else 1
elif verb in ("start", "restart") or (verb == "enable" and "--now" in args):
    for u in units:
        active[u] = True
elif verb == "stop" or (verb == "disable" and "--now" in args):
    for u in units:
        active[u] = False
elif verb == "show":
    print(os.environ.get("FAKE_GATE_PID", "0"))
json.dump(state, open(state_path, "w"))
sys.exit(rc)
'''

FAKE_SIMPLE = r'''#!/usr/bin/env python3
import json, os, sys
state_path = os.environ["FAKE_STATE"]
state = json.load(open(state_path))
name = os.path.basename(sys.argv[0])
args = sys.argv[1:]
state.setdefault("other_log", []).append([name, *args])
rc = 0
if name == "pveam":
    print("NAME                                                         SIZE")
    print("local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst         120.29MB")
elif name == "id":
    rc = 0 if args[-1] in state["users"] else 1
elif name == "useradd":
    state["users"].append(args[-1])
elif name == "userdel":
    if args[-1] in state["users"]:
        state["users"] = [u for u in state["users"] if u != args[-1]]
    else:
        print("userdel: user '%s' does not exist" % args[-1], file=sys.stderr)
        rc = 6
elif name == "lvs":
    print("  41.20")
elif name == "findmnt":
    print("".join(" ".join(m) + "\n" for m in state.get("mounts", [])), end="")
elif name == "umount":
    target = args[-1]
    if target in state.get("busy", []):
        print("umount: %s: target is busy." % target, file=sys.stderr)
        rc = 32
    else:
        state["mounts"] = [m for m in state.get("mounts", []) if m[0] != target]
json.dump(state, open(state_path, "w"))
sys.exit(rc)
'''

OLD_PROGRAM = "#!/bin/sh\n# a program this install.sh does not know (neither f3d0b72 nor a v2 it installed)\n"
PC_VAULT = {"source_name": "desktop", "dirs": ["/data/projects"], "exclude": ["node_modules"],
            "dir_excludes": {"/data/projects": ["/old/"]}, "keep_env": True, "respect_gitignore": True,
            "every_minutes": 20, "keep_all_days": 7, "keep_daily_days": 30}     # the computer's own config, cached
A_DOC = {"schema": 1, "dirs": ["/data/notes"], "exclude": [], "dir_excludes": {}, "updated_at": "2026-12-12T09:00:00Z"}


@functools.lru_cache(maxsize=None)
def f3d(name: str) -> bytes:
    """A program as f3d0b72 has it: what production runs now (the host's code-vault-snap is the migration's baseline)."""
    return subprocess.run(["git", "-C", str(PROJECT_ROOT), "show", f"f3d0b72:system/{name}"], capture_output=True,
                          check=True).stdout


class Pve:
    def __init__(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="cvd", dir="/tmp"))
        self.bin = self.root / "fakebin"
        self.bin.mkdir()
        for name, body in (("pct", FAKE_PCT), ("zfs", FAKE_ZFS), ("systemctl", FAKE_SYSTEMCTL), ("pveam", FAKE_SIMPLE),
                           ("pvesm", FAKE_SIMPLE), ("lvs", FAKE_SIMPLE), ("id", FAKE_SIMPLE), ("useradd", FAKE_SIMPLE),
                           ("userdel", FAKE_SIMPLE), ("findmnt", FAKE_SIMPLE), ("umount", FAKE_SIMPLE)):
            path = self.bin / name
            path.write_text(body)
            path.chmod(0o755)
        self.state_path = self.root / "fake-state.json"
        write_json(self.state_path, {"pct_log": [], "zfs_log": [], "systemctl_log": [], "cts": {}, "users": [],
                                     "datasets": {"vault": {}}, "snapshots": {}, "active": {}, "enabled": {}})
        for sub in ("etc/code-vault", "etc/systemd/system", "usr/local/sbin", "var/lib/code-vault", "etc/modprobe.d"):
            (self.root / sub).mkdir(parents=True)
        self.conf = self.root / "etc" / "code-vault"
        self.sbin = self.root / "usr" / "local" / "sbin"
        self.units = self.root / "etc" / "systemd" / "system"
        self.var = self.root / "var" / "lib" / "code-vault"
        self.snap_lock = self.var / "test-snap.lock"       # install.sh's (and intake's) with a test prefix

    def trace_writes(self) -> Path:
        """Log every install and mv on the host (with whether the snap lock is held), then run the real one; the fake
        pct logs its pushes and renames into the same file."""
        log = self.root / "writes.log"
        log.write_text("")
        for name in ("install", "mv"):
            path = self.bin / name
            path.write_text('#!/bin/sh\nheld=free; flock -n "$FAKE_SNAP_LOCK" true 2>/dev/null || held=held\n'
                            f'printf \'%s %s %s\\n\' {name} "$held" "$*" >> {log}\n'
                            'PATH="${PATH#*:}" exec "$(basename "$0")" "$@"\n')
            path.chmod(0o755)
        return log

    @property
    def state(self) -> dict:
        return read_json(self.state_path)

    def edit(self, fn) -> None:
        state = self.state
        fn(state)
        write_json(self.state_path, state)

    def edit_snap_json(self, **changes: Any) -> None:
        path = self.conf / "snap.json"
        write_json(path, {**read_json(path), **changes})

    def existing_vault(self) -> None:
        """A host as the hand-written README leaves it: one computer, sync container 120, timer enabled and running."""
        write_json(self.conf / "snap.json", {
            "ctid": 120, "pct_config_path": "/etc/pve/lxc/120.conf", "parent_dataset": "vault/sources",
            "keep_all_days": 7, "keep_daily_days_floor": 30,
            "sources": {"desktop": {"dataset": "vault/sources/desktop", "mountpoint": "/vault/sources/desktop",
                                    "container_user": "vs-desktop", "host_uid": 101001, "container_mp": "mp0"}}})
        for name in ("code-vault-snap", "code_vault_common.py"):
            (self.sbin / name).write_bytes(f3d(name))
            (self.sbin / name).chmod(0o755 if name == "code-vault-snap" else 0o644)
        for name in ("code-vault-snap.service", "code-vault-snap.timer"):
            shutil.copyfile(SYSTEM_DIR / name, self.units / name)
        ct = self.root / "ct" / "120" / "usr" / "local" / "bin"
        ct.mkdir(parents=True)
        for name in ("code-vault-sync", "code_vault_common.py"):
            (ct / name).write_bytes(f3d(name))
            (ct / name).chmod(0o755 if name == "code-vault-sync" else 0o644)
        write_json(self.root / "ct/120/etc/code-vault/sync.json", {"state_dir": "/var/lib/code-vault-sync", "sources": [
            {"name": "desktop", "host": "192.0.2.10", "port": 22, "rrsync_root": "/data"}]})
        write_json(self.root / "ct/120/var/lib/code-vault-sync/desktop/sync-state.json", {"last_valid_vault_config": PC_VAULT})

        def seed(state: dict) -> None:
            state["cts"]["120"] = {"running": True, "config": [
                "hostname: code-vault-sync", "unprivileged: 1", "rootfs: local-lvm:vm-120-disk-0,size=4G",
                "mp0: /vault/sources/desktop,mp=/mirror/desktop"]}
            state["datasets"].update({"vault/sources": {"quota": "193273528320"}, "vault/sources/desktop": {}})
            state["snapshots"]["vault/sources/desktop"] = [
                "vault/sources/desktop@code-20261212T092000Z-abcdefgh", "vault/sources/desktop@code-20261213T184000Z-abcdefgh"]
            state["active"]["code-vault-snap.timer"] = state["enabled"]["code-vault-snap.timer"] = True
        self.edit(seed)

    def env(self, **env: str) -> dict[str, str]:
        return {"PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(self.root), "LANG": "C.UTF-8",
                "CODE_VAULT_DEPLOY_ROOT": str(self.root), "CODE_VAULT_DEPLOY_SLEEP": "0",
                "FAKE_STATE": str(self.state_path), "FAKE_CT_ROOT": str(self.root / "ct"),
                "FAKE_SNAP_LOCK": str(self.snap_lock), **env}

    def run(self, script: str, *args: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(DEPLOY / script), *args], env=self.env(**env), capture_output=True, text=True,
                              timeout=120)

    def run_in_terminal(self, script: str, *args: str, **env: str) -> tuple[int, str]:
        """Like the PVE web shell: the script's stdin, stdout and stderr are a terminal, which is also its controlling tty."""
        pid, fd = pty.fork()
        if pid == 0:
            os.execvpe("bash", ["bash", str(DEPLOY / script), *args], self.env(**env))
        out, deadline = b"", time.monotonic() + 120
        while time.monotonic() < deadline:
            if not select.select([fd], [], [], 1)[0]:
                continue
            try:
                data = os.read(fd, 65536)
            except OSError:   # the script and everything it started closed the terminal
                break
            if not data:
                break
            out += data
        os.close(fd)
        return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), out.decode(errors="replace")

    def install(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        return self.run("install.sh", *args, **{"WEB_CTID": "121", "WEB_IP": "192.168.1.61/24", "GW": "192.168.1.1", **env})

    def files(self) -> dict[str, bytes]:
        """Every file of the fake host and containers but the fakes' own state."""
        return {str(f.relative_to(self.root)): f.read_bytes() for f in sorted(self.root.rglob("*"))
                if f.is_file() and f != self.state_path and "fakebin" not in f.parts}

    def put_doc(self, doc: dict) -> Path:
        path = self.var / "web" / "config" / "desktop.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc))
        return path

    def verbs(self, tool: str) -> set[str]:
        return {entry[0] for entry in self.state[f"{tool}_log"]}

    def close(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


def test_no_container_command_of_install_gets_the_terminal(pve: Pve) -> None:
    """lxc-attach 见到标准输入、输出、错误里任何一个是终端，就接管会话的终端，读走用户在网页 Shell 里粘贴在后面的命令
    （2026-12-18 两次 install.sh 停在 ct_put）。在终端里跑 install.sh：每一次 pct exec 拿到的都不是终端，设密码照旧从管道读到。"""
    pve.existing_vault()
    rc, out = pve.run_in_terminal("install.sh", WEB_CTID="121", WEB_IP="192.168.1.61/24", GW="192.168.1.1")
    assert rc == 0, out
    execs = pve.state["exec_ttys"]
    assert any(e[1:3] == ["mv", "-fT"] for e in execs), "the programs were put into the sync container"
    assert [e for e in execs if any(e[-1])] == []
    assert pve.state["cts"]["121"]["password"]


@pytest.fixture(name="pve")
def pve_fixture():
    p = Pve()
    yield p
    p.close()


def _password(out: str) -> str | None:
    for line in out.splitlines():
        if line.startswith("登录密码："):
            return line.split("：", 1)[1].split()[0]
    return None


RETIRED_SNAP_KEYS = ("keep_all_days", "keep_daily_days_floor", "report_timeout_seconds")


def test_install_on_an_existing_vault_changes_no_dataset_and_keeps_the_old_programs(pve: Pve) -> None:
    pve.existing_vault()
    pve.edit_snap_json(report_timeout_seconds=60)
    (pve.conf / "snap.json").chmod(0o640)
    before = (pve.conf / "snap.json").read_bytes()
    res = pve.install()
    assert res.returncode == 0, res.stdout + res.stderr
    state = pve.state

    # No ZFS write of any kind (the only zfs verb is list), no container destroyed.
    assert pve.verbs("zfs") == {"list"}
    assert not {"destroy", "rollback", "restore", "unlock"} & pve.verbs("pct")
    # snap.json loses only the retired retention floors and report timeout (the new code-vault-snap refuses them); the
    # original is kept with the programs, and the file keeps its mode.
    record = read_json(pve.conf / "web.json")
    backup = pve.root / record["first_backup"].lstrip("/")
    assert (backup / "host" / "snap.json").read_bytes() == before
    assert read_json(pve.conf / "snap.json") == {k: v for k, v in json.loads(before).items() if k not in RETIRED_SNAP_KEYS}
    assert stat.S_IMODE((pve.conf / "snap.json").stat().st_mode) == 0o640
    assert "[完成] /etc/code-vault/snap.json 去掉了旧版的 keep_all_days、keep_daily_days_floor、report_timeout_seconds" in res.stdout
    snap = load_script_module(SYSTEM_DIR / "code-vault-snap", "code_vault_snap_upgrade_test")
    assert snap.load_snap_config(str(pve.conf / "snap.json"))[1] is None, "the new code-vault-snap accepts it"
    # The sync container's copy of the computer's config loses keep_* (the migration; the new sync refuses them).
    assert read_json(pve.root / "ct/120/var/lib/code-vault-sync/desktop/sync-state.json") == {
        "last_valid_vault_config": {k: v for k, v in PC_VAULT.items() if k not in ("keep_all_days", "keep_daily_days")}}

    # The old programs are kept, the new ones are in place on the host and in the sync container.
    assert (backup / "host" / "code-vault-snap").read_bytes() == f3d("code-vault-snap")
    assert (backup / "ct" / "code-vault-sync").read_bytes() == f3d("code-vault-sync")
    assert (backup / "snapshots-desktop.txt").read_text().splitlines() == state["snapshots"]["vault/sources/desktop"]
    for name in ("code-vault-snap", "code-vault-gate", "code-vault-intake", "code_vault_common.py"):
        assert (pve.sbin / name).read_bytes() == (SYSTEM_DIR / name).read_bytes()
    assert (pve.root / "ct/120/usr/local/bin/code-vault-sync").read_bytes() == (SYSTEM_DIR / "code-vault-sync").read_bytes()

    # The page lives in its own unprivileged container whose only mount is the gate's socket directory, read-only.
    web = state["cts"]["121"]
    assert "unprivileged: 1" in web["config"] and "hostname: vault-web" in web["config"]
    assert [line for line in web["config"] if line.startswith("mp")] == [
        "mp0: /var/lib/code-vault/gate-sock,mp=/srv/code-vault-gate,ro=1"]
    assert not any(line.startswith("mp") and "gate-sock" in line for line in state["cts"]["120"]["config"])
    pushed = {entry[3] for entry in state["pct_log"] if entry[0] == "push" and entry[1] == "121"}
    assert pushed == {"/opt/snapshot-ui.tar", "/etc/.vault-web.env.install-new", "/etc/systemd/system/.vault-web.service.install-new"}
    assert {w[3] for w in state["writes"] if w[0] == "mv" and w[1] == "121"} == {
        "/etc/vault-web.env", "/etc/systemd/system/vault-web.service"}

    # Nothing that could pull from a computer goes into the page's container.
    import tarfile
    with tarfile.open(pve.root / "ct/121/opt/snapshot-ui.tar") as tar:
        names = tar.getnames()
    assert "vault_web/server.py" in names and "web/pve/index.html" in names and "deploy/pc/join.py" in names
    assert "deploy/pc/upgrade.py" in names
    assert not [n for n in names if "code-vault-sync" in n or "code-vault-snap" in n or "code-vault-intake" in n
                or "pull_key" in n or "__pycache__" in n or n.split("/")[0] == "snapshot_ui"]
    assert (pve.root / "ct/121/etc/vault-web.env").read_text() == (
        "VAULT_WEB_LISTEN=0.0.0.0:8080\nVAULT_WEB_PUBLIC_URL=http://192.168.1.61:8080\n")

    # Queue is the only directory the gate may write; the timer is back on; the password is shown once.
    assert stat.S_IMODE((pve.var / "web" / "queue").stat().st_mode) == 0o700
    assert state["active"]["code-vault-snap.timer"] and state["active"]["code-vault-gate.service"]
    assert state["active"]["code-vault-intake.path"]
    assert "cvgate" in state["users"]
    password = _password(res.stdout)
    assert password and len(password) >= 10 and web["password"] == password
    assert "http://192.168.1.61:8080" in res.stdout


def test_install_can_be_repeated_and_remembers_its_answers(pve: Pve) -> None:
    pve.existing_vault()
    first = pve.install()
    assert first.returncode == 0, first.stdout + first.stderr
    record = read_json(pve.conf / "web.json")
    password = pve.state["cts"]["121"]["password"]

    snap_json = (pve.conf / "snap.json").read_bytes()
    again = pve.run("install.sh")  # no parameters this time: they come from web.json
    assert again.returncode == 0, again.stdout + again.stderr
    state = pve.state
    assert (pve.conf / "snap.json").read_bytes() == snap_json and "去掉了旧版的" not in again.stdout
    assert [name for name, _data in state["state_written"]] == ["desktop"], "the cached config is cleaned once"
    assert "programs-swap-unfinished" not in str(pve.files())
    assert sum(1 for entry in state["pct_log"] if entry[0] == "create") == 1
    assert sum(1 for entry in state["pct_log"] if entry[0] == "set") == 1
    assert state["users"].count("cvgate") == 1
    assert _password(again.stdout) is None and "登录密码没有变" in again.stdout
    assert state["cts"]["121"]["password"] == password
    after = read_json(pve.conf / "web.json")
    assert after["first_backup"] == record["first_backup"] and after["last_backup"] != record["last_backup"]
    # The first backup still holds the programs from before the page existed, not the new ones.
    assert (pve.root / after["first_backup"].lstrip("/") / "host" / "code-vault-snap").read_bytes() == f3d("code-vault-snap")
    assert pve.verbs("zfs") <= {"list"}


def test_install_on_a_fresh_host_creates_only_the_parent_dataset_and_a_config_the_host_program_accepts(pve: Pve) -> None:
    res = pve.install(SYNC_CTID="120", SYNC_IP="192.168.1.60/24")
    assert res.returncode != 0 and "VAULT_QUOTA" in res.stderr  # the total quota is the user's decision
    assert not (pve.conf / "snap.json").exists() and "create" not in pve.verbs("zfs")

    res = pve.install(SYNC_CTID="120", SYNC_IP="192.168.1.60/24", VAULT_QUOTA="180G")
    assert res.returncode == 0, res.stdout + res.stderr
    state = pve.state
    creates = [entry for entry in state["zfs_log"] if entry[0] == "create"]
    assert creates == [["create", "-o", "mountpoint=none", "-o", "quota=180G", "vault/sources"]]
    assert pve.verbs("zfs") <= {"list", "get", "create"}
    assert state["cts"]["120"]["config"][:2] == ["hostname: code-vault-sync", "unprivileged: 1"]
    assert state["cts"]["121"]["config"][:2] == ["hostname: vault-web", "unprivileged: 1"]
    assert (pve.units / "code-vault-snap.timer").exists() and state["active"]["code-vault-snap.timer"]
    assert "下一步：打开页面，点「添加电脑」，在电脑上运行生成的命令。" in res.stdout

    snap = load_script_module(SYSTEM_DIR / "code-vault-snap", "code_vault_snap_deploy_test")
    cfg, err = snap.load_snap_config(str(pve.conf / "snap.json"))
    assert err is None, err
    assert cfg["sources"] == {} and not set(RETIRED_SNAP_KEYS) & set(read_json(pve.conf / "snap.json"))
    assert f"[写入] /etc/code-vault/snap.json（还没有电脑）。保留规则：{CVC.RETENTION_TEXT}" in res.stdout
    assert read_json(pve.conf / "web.json")["installed_as"] == "fresh"
    assert [f.read_bytes() for f in pve.var.glob("backup/*/host/snap.json")] == [(pve.conf / "snap.json").read_bytes()]


@pytest.mark.parametrize("env, needle", [
    ({"WEB_CTID": ""}, "WEB_CTID"),
    ({"WEB_IP": "192.168.1.61"}, "WEB_IP"),
    ({"GW": ""}, "GW"),
    ({"WEB_CTID": "120"}, "不能和同步容器是同一个"),
])
def test_install_stops_before_touching_anything_when_an_answer_is_missing_or_unsafe(pve: Pve, env: dict, needle: str) -> None:
    pve.existing_vault()
    res = pve.install(**env)
    assert res.returncode != 0 and needle in res.stderr
    state = pve.state
    assert not state["systemctl_log"] and not [e for e in state["pct_log"] if e[0] not in ("status", "config")]
    assert (pve.sbin / "code-vault-snap").read_bytes() == f3d("code-vault-snap")
    assert not (pve.conf / "web.json").exists()


def test_install_refuses_a_container_that_is_not_a_clean_page_container(pve: Pve) -> None:
    pve.existing_vault()
    pve.edit(lambda s: s["cts"].update({"121": {"running": True, "config": ["hostname: nextcloud", "unprivileged: 1"]}}))
    res = pve.install()
    assert res.returncode != 0 and "主机名不是 vault-web" in res.stderr

    pve.edit(lambda s: s["cts"].update({"121": {"running": True, "config": [
        "hostname: vault-web", "unprivileged: 1", "mp1: /vault/sources/desktop,mp=/mirror/desktop"]}}))
    res = pve.install()
    assert res.returncode != 0 and "别的挂载点" in res.stderr

    pve.edit(lambda s: s["cts"].update({"121": {"running": True, "config": ["hostname: vault-web", "unprivileged: 0"]}}))
    res = pve.install()
    assert res.returncode != 0 and "不是非特权容器" in res.stderr
    assert not [e for e in pve.state["pct_log"] if e[0] in ("push", "set") and e[1] == "121"]
    assert pve.state["active"]["code-vault-snap.timer"]  # a refused run still leaves the backups scheduled


def test_install_drops_the_mount_hardening_when_the_gate_cannot_browse_with_it(pve: Pve) -> None:
    pve.existing_vault()
    res = pve.install(CODE_VAULT_DEPLOY_SELFTEST="0")
    assert res.returncode == 0, res.stdout + res.stderr
    dropin = pve.units / "code-vault-gate.service.d" / "10-hardening.conf"
    assert dropin.read_bytes() == (DEPLOY / "code-vault-gate-hardening.conf").read_bytes()
    assert read_json(pve.conf / "web.json")["gate_hardening"] == "on"

    res = pve.install(CODE_VAULT_DEPLOY_SELFTEST="1")
    assert res.returncode == 0, res.stdout + res.stderr
    assert not dropin.exists() and read_json(pve.conf / "web.json")["gate_hardening"] == "off"
    assert "读不到时间点" in res.stdout
    # The base unit keeps what does not depend on a private mount namespace.
    unit = (pve.units / "code-vault-gate.service").read_text()
    for line in ("User=cvgate", "CapabilityBoundingSet=CAP_DAC_READ_SEARCH", "NoNewPrivileges=yes", "PrivateNetwork=yes"):
        assert line in unit


class _Gate:
    """The real gate on the socket path install.sh uses, reading the fake root's snap.json."""

    def __init__(self, pve: Pve, monkeypatch: pytest.MonkeyPatch) -> None:
        cfg = read_json(pve.conf / "snap.json")
        mount = pve.root / "vault" / "sources" / "desktop"
        cfg["sources"]["desktop"]["mountpoint"] = str(mount)
        write_json(pve.conf / "snap.json", cfg)
        snap = mount / ".zfs" / "snapshot" / "code-20261213T184000Z-abcdefgh" / "data"
        snap.mkdir(parents=True)
        (snap / "a.txt").write_text("a\n")
        monkeypatch.setenv("CODE_VAULT_SNAP_CONFIG", str(pve.conf / "snap.json"))
        monkeypatch.setenv("CODE_VAULT_WEB_DIR", str(pve.var / "web"))
        gate = load_script_module(SYSTEM_DIR / "code-vault-gate", "code_vault_gate_deploy_test")
        self.server = gate.serve(str(pve.var / "gate-sock" / "gate.sock"))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _fake_proc(pve: Pve, *, uid: int = 995, cap: str = "0000000000000004") -> dict[str, str]:
    proc = pve.root / "proc" / "4242"
    proc.mkdir(parents=True, exist_ok=True)
    (proc / "status").write_text(f"Name:\tpython3\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\nCapEff:\t{cap}\nCapBnd:\t{cap}\nNoNewPrivs:\t1\n")
    return {"FAKE_GATE_PID": "4242"}


def test_verify_passes_on_a_clean_deployment_and_names_what_is_wrong_on_a_bad_one(pve: Pve, monkeypatch: pytest.MonkeyPatch) -> None:
    pve.existing_vault()
    assert pve.install().returncode == 0
    gate = _Gate(pve, monkeypatch)
    try:
        before = (pve.state["zfs_log"], sorted(p.name for p in (pve.var / "web" / "queue").iterdir()))
        res = pve.run("verify.sh", **_fake_proc(pve))
        assert res.returncode == 0, res.stdout + res.stderr
        assert "没有发现问题" in res.stdout and "[不对]" not in res.stdout
        assert "全部被拒绝" in res.stdout and "可以浏览" in res.stdout
        assert "安装前的 2 个时间点都还在" in res.stdout
        first = read_json(pve.conf / "web.json")["first_backup"]
        for line in ("宿主机和同步容器里的程序都是仓库里这一份",
                     f"回退用的程序（{first}）是 f3d0b72：需要时 rollback.sh --programs 换回的就是它们",
                     "实时浏览的入口 code-vault-live.socket 已启用，在监听", "实时浏览的程序和 code-vault-live.service 都在",
                     "同步容器里的 rsync 是 3.5.2（验证过的版本）",
                     "desktop：浏览账号 vb-desktop 有自己的 uid，拉取密钥和 known_hosts 的副本和同步账号的一致",
                     "desktop：副本的属主和权限正确，其他 1 个浏览和同步账号都读不到它的拉取密钥"):
            assert f"[通过] {line}\n" in res.stdout, line
        assert pve.state["cts"]["120"]["audited"] == {"desktop": ["vs-desktop"]}
        # Read-only: no ZFS write, nothing queued for the host by the red-line probes.
        assert {e[0] for e in pve.state["zfs_log"]} <= {"list"}
        assert sorted(p.name for p in (pve.var / "web" / "queue").iterdir()) == before[1]

        # A gate running as root with full privileges, a key in the page's container, an extra mount, a lost snapshot.
        def spoil(state: dict) -> None:
            state["cts"]["121"]["config"].append("mp1: /vault/sources/desktop,mp=/mirror/desktop")
            state["cts"]["121"]["keys"] = "/root/.ssh/id_ed25519\n"
            state["snapshots"]["vault/sources/desktop"].pop(0)
            # Live browsing: the socket off, an old rsync, the key copy readable by the sync account.
            state["enabled"]["code-vault-live.socket"] = False
            state["cts"]["120"]["rsync"] = "rsync  version 3.0.9  protocol version 30"
            state["cts"]["120"]["browse"]["desktop"] = "differs"
            state["cts"]["120"]["audit"] = {"desktop": ["reads\tvs-desktop"]}
        pve.edit(spoil)
        (pve.root / "ct/120/usr/local/bin/code-vault-sync").write_bytes(f3d("code-vault-sync"))   # an install stopped half way
        (pve.root / first.lstrip("/") / "host" / "code-vault-snap").write_text(OLD_PROGRAM)   # not what rollback should restore
        write_json(pve.conf / "web.json", {**read_json(pve.conf / "web.json"), "unmigrated": ["desktop"]})
        (pve.var / "web" / "config" / "desktop.json").unlink()     # as --allow-unmigrated leaves one: revision 0
        res = pve.run("verify.sh", **_fake_proc(pve, uid=0, cap="000001ffffffffff"))
        assert res.returncode == 1
        for needle in ("小接口在以 root 运行", "小接口的特权不对", "网页容器的挂载点不对", "网页容器里有密钥文件",
                       "code-20261212T092000Z-abcdefgh",
                       "[不对] 这些程序不是仓库里这一份：同步容器的 /usr/local/bin/code-vault-sync",
                       f"[不对] 回退用的程序（{first}）里这些不是 f3d0b72：host/code-vault-snap。rollback.sh --programs 会停下",
                       "[不对] code-vault-live.socket 没有启用或者没有在监听",
                       "[不对] 同步容器里的 rsync 是 3.0.9，低于 3.1.0，实时浏览用不了",
                       "[不对] desktop：/var/lib/code-vault-browse/desktop/ 里的副本和同步账号现在的拉取密钥",
                       "[不对] desktop：vs-desktop 能读到 /var/lib/code-vault-browse/desktop/id_pull",
                       "[注意] desktop：迁移时表示不了，还是修订 0"):
            assert needle in res.stdout, needle
    finally:
        gate.close()


def test_the_probe_sends_each_request_in_one_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The gate answers a method it does not serve from the headers alone and closes. A body sent in a second
    write can then meet a closed socket, and verify.sh would say it cannot reach a gate that is running."""
    probe = load_script_module(DEPLOY / "gate-probe.py", "gate_probe_test")
    writes: list[bytes] = []

    class Recorded(socket.socket):
        def sendall(self, data: Any, *args: Any) -> None:
            writes.append(bytes(data))
            super().sendall(data, *args)

        def send(self, data: Any, *args: Any) -> int:
            writes.append(bytes(data))
            return super().send(data, *args)

    monkeypatch.setattr(probe, "socket", types.SimpleNamespace(
        socket=Recorded, AF_UNIX=socket.AF_UNIX, SOCK_STREAM=socket.SOCK_STREAM))
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(tmp_path / "gate.sock"))
    server.listen(1)

    def refuse_from_the_headers() -> None:
        conn, _ = server.accept()
        with conn:
            seen = b""
            while b"\r\n\r\n" not in seen:
                seen += conn.recv(1)
            conn.sendall(b"HTTP/1.0 501 Unsupported method\r\nContent-Length: 2\r\n\r\n{}")

    thread = threading.Thread(target=refuse_from_the_headers, daemon=True)
    thread.start()
    try:
        assert probe.call(str(tmp_path / "gate.sock"), "PUT", "/v1/sources", {"name": "desktop"}) == (501, {})
    finally:
        thread.join(5)
        server.close()
    assert len(writes) == 1 and writes[0].endswith(b'\r\n\r\n{"name": "desktop"}'), writes


def test_no_deploy_script_contains_a_destructive_command() -> None:
    """Static red line: the scripts that run as root on the PVE host cannot delete a snapshot, release a hold, shorten
    retention or destroy a container, whatever their input."""
    forbidden = ("zfs destroy", "zfs release", "zfs rollback", "zfs set", "zfs inherit", "zfs rename", "zpool ",
                 "pct destroy", "keep_all_days\": 0", "lvremove", "rm -rf /vault", "rm -rf \"$STATE\"",
                 "zfs umount", "zfs unmount")
    for script in ("lib.sh", "install.sh", "verify.sh", "rollback.sh"):
        text = (DEPLOY / script).read_text(encoding="utf-8")
        # Messages shown to the person (after say / die / note / echo / print) are not commands.
        code = "\n".join(re.sub(r"\b(say|die|note|ok|bad|echo|print)\b.*$", "", line)
                         for line in text.split("<<'TXT'")[0].splitlines() if not line.lstrip().startswith("#"))
        for word in forbidden:
            assert word not in code, f"{script}: {word}"
        # umount only ever takes one exact path (rollback.sh's snapshot automounts): no -l, -a, -R, -f or other option
        assert set(re.findall(r"\bumount\s+(-\S*)", code)) <= {"--"}, f"{script}: an umount with an option"
        subprocess.run(["bash", "-n", str(DEPLOY / script)], check=True)
    # uninstall.sh may destroy the disposable sync/web containers (after detaching bind mounts),
    # but NEVER runs any mutating zfs command (only read-only `zfs list`; archiving belongs in code-vault-intake)
    # and never rm -rf's host state or vault directories.
    utext = (DEPLOY / "uninstall.sh").read_text(encoding="utf-8")
    ucode = "\n".join(re.sub(r"\b(say|die|note|ok|bad|echo|print)\b.*$", "", line)
                      for line in utext.splitlines() if not line.lstrip().startswith("#"))
    uninstall_forbidden = ("zfs destroy", "zfs release", "zfs rollback", "zfs set", "zfs inherit", "zfs rename",
                           "zfs create", "zfs umount", "zfs unmount", "zpool ", "keep_all_days\": 0", "lvremove",
                           "rm -rf /vault", "rm -rf \"$STATE\"", "rm -rf /var/lib/code-vault", "rm -rf /etc/code-vault",
                           "pct destroy --force", "pct destroy --purge")
    for word in uninstall_forbidden:
        assert word not in ucode, f"uninstall.sh: {word}"
    zfs_verbs = set(re.findall(r"(?:^|[;|&(`]\s*)zfs\s+([a-z-]+)", ucode, re.M))
    assert zfs_verbs == {"list"}, f"uninstall.sh zfs verbs must be read-only list only: {zfs_verbs}"
    subprocess.run(["bash", "-n", str(DEPLOY / "uninstall.sh")], check=True)
    # gate-probe.py only talks to the gate's socket: it runs no command at all.
    probe = (DEPLOY / "gate-probe.py").read_text(encoding="utf-8")
    assert "subprocess" not in probe and "os.system" not in probe
    # The page's container unit and the gate unit never run as root.
    assert "User=vaultweb" in (DEPLOY / "vault-web.service").read_text()
    gate_unit = (DEPLOY / "code-vault-gate.service").read_text()
    assert "User=cvgate" in gate_unit and "AmbientCapabilities=CAP_DAC_READ_SEARCH" in gate_unit


# ---------------------------------------------------------------- migration and live browsing (subtask 5)

PC_SELECTION = {"globals": {"exclude": ["node_modules"], "keep_env": True, "respect_gitignore": True},
                "units": [{"path": "/data/projects", "include": None, "exclude": ["old/"]}]}


def _execs(pve: Pve) -> list[list[str]]:
    """What ran in the sync container: CT_HELPER verbs by name, other commands as they are."""
    out = []
    for entry in pve.state["pct_log"]:
        if entry[0] == "exec" and entry[1] == "120":
            cmd = entry[3:]
            out.append(cmd[5:6] if cmd[:2] == ["/bin/bash", "-c"] else cmd)
    return out


def test_the_f3d0b72_baseline_is_what_git_has_for_f3d0b72() -> None:
    entries = [line.split("  ", 1) for line in (DEPLOY / "baseline-f3d0b72.sha256").read_text().splitlines()]
    assert sorted(path for _digest, path in entries) == [
        "system/code-vault-snap", "system/code-vault-sync", "system/code_vault_common.py"]
    for digest, path in entries:
        assert hashlib.sha256(f3d(path.split("/", 1)[1])).hexdigest() == digest, path


def test_check_says_for_each_computer_which_branch_and_why_and_changes_nothing(pve: Pve) -> None:
    """Coordinator's ruling: --check shows the host program's sha256 against the f3d0b72 baseline, and per computer
    the branch, what it is based on, the A page's document against the computer's own config, and what revision 1
    will hold.  It only reads: no unit, no container change, no file."""
    pve.existing_vault()
    pve.put_doc(A_DOC)
    before = pve.files()
    res = pve.install("--check")
    assert res.returncode == 0, res.stdout + res.stderr
    base = (DEPLOY / "baseline-f3d0b72.sha256").read_text().split()[0]
    for needle in (f"sha256 {base}，等于 f3d0b72 基线：首次升级", "同步容器里的 rsync 是 3.5.2",
                   "config/desktop.json：A 版页面的目录设置（schema 1）", "分支：首次升级：先备份这份文档，再按电脑现在的配置替换",
                   "A 版文档和电脑配置的差异：", "目录：只有 A 版文档里有 /data/notes", "按电脑现在的配置生成修订 1：",
                   "单元 /data/projects  排除：old/", "[检查] 可以安装。什么都没有改"):
        assert needle in res.stdout, needle
    assert pve.files() == before and not pve.state["systemctl_log"]
    assert pve.verbs("pct") <= {"status", "config", "exec"}
    assert _execs(pve) == [["rsync", "--version"], ["read-sync"], ["read-state"]], "read only"


def test_install_on_f3d0b72_migrates_before_the_new_programs_and_sets_up_live_browsing(pve: Pve) -> None:
    pve.existing_vault()
    cfg = pve.put_doc(A_DOC)
    res = pve.install()
    assert res.returncode == 0, res.stdout + res.stderr
    record = read_json(pve.conf / "web.json")
    backup = pve.root / record["last_backup"].lstrip("/")
    assert read_json(backup / "web-config" / "desktop.json") == A_DOC, "the A page's document is kept"
    doc = read_json(cfg)
    assert {k: doc[k] for k in ("schema", "revision", "globals", "units")} == {"schema": 2, "revision": 1, **PC_SELECTION}
    assert read_json(pve.var / "web" / "sources" / "desktop.json")["root"] == "/data"
    # Migrated with the repository's intake before the new programs: f3d0b72 was still on the host meanwhile.
    out = res.stdout
    assert out.index("[完成] 迁移") < out.index("[安装] /usr/local/sbin/code_vault_common.py"), "before the first program"
    log = pve.state["pct_log"]
    first_push = next(i for i, e in enumerate(log) if e[0] == "push" and e[1] == "120")
    assert max(i for i, e in enumerate(log) if e[0] == "exec" and "browse-user" in e) < first_push
    ct = pve.state["cts"]["120"]
    assert ct["browse"] == {"desktop": "ok"} and "/var/lib/code-vault-browse" in ct["dirs"]
    assert ct["browsed"] == ["vb-desktop"] and "[试列] desktop：以 vb-desktop 的身份列出了根目录" in out
    # Nothing to run on the computers: the next step is to look at the selections the migration wrote.
    lines = out.splitlines()
    i = next(n for n, line in enumerate(lines) if line.startswith("下一步："))
    assert "核对每台电脑的勾选" in lines[i] and "在每台已经加入的电脑上运行" in lines[i] and "运行生成的命令" not in lines[i]
    assert lines[i + 1].strip() == ("cd <代码目录> && git pull && sudo python3 deploy/pc/upgrade.py && "
                                    "systemctl --user restart snapshot-ui.service")
    assert "运行之前那台电脑照常备份：用同步容器里存着的它上次的设置" in lines[i + 2]
    assert f"保留规则：{CVC.RETENTION_TEXT}" in lines[i + 3]
    for unit in ("code-vault-live.socket", "code-vault-live.service"):
        assert (pve.units / unit).read_bytes() == (DEPLOY / unit).read_bytes()
    assert (pve.sbin / "code-vault-live").read_bytes() == (SYSTEM_DIR / "code-vault-live").read_bytes()
    assert pve.state["active"]["code-vault-live.socket"]
    assert any("code-vault-live.socket" in e for e in pve.state["systemctl_log"] if e[0] == "enable")
    assert (record["v2_snap_sha256"], record["sync_rsync_version"], record["migrated_from"], record["unmigrated"]) == (
        [hashlib.sha256((SYSTEM_DIR / "code-vault-snap").read_bytes()).hexdigest()], "3.5.2", "f3d0b72", [])

    # Again: a v2 on the host, the saved selection kept as it is.
    before = cfg.read_bytes()
    res = pve.install()
    assert res.returncode == 0 and "等于仓库里这一份：重复运行" in res.stdout and "重复运行：已有 v2 勾选，不改动" in res.stdout
    assert cfg.read_bytes() == before and not (pve.root / read_json(pve.conf / "web.json")["last_backup"].lstrip("/")
                                                / "web-config").exists()
    # A v2 this script installed earlier is known by the record, not guessed.
    older = b"#!/usr/bin/env python3\n# an older v2\n"
    (pve.sbin / "code-vault-snap").write_bytes(older)
    rec = read_json(pve.conf / "web.json")
    write_json(pve.conf / "web.json", {**rec, "v2_snap_sha256": rec["v2_snap_sha256"] + [hashlib.sha256(older).hexdigest()]})
    res = pve.install("--check")
    assert res.returncode == 0 and "是这个脚本装过的 v2（web.json 的 v2_snap_sha256）：重复运行" in res.stdout


def test_install_stops_before_any_change_on_a_host_whose_programs_it_does_not_know(pve: Pve) -> None:
    pve.existing_vault()
    (pve.sbin / "code-vault-snap").write_text(OLD_PROGRAM)
    before = pve.files()
    res = pve.install()
    assert res.returncode != 0 and "宿主机上的程序认不出来" in res.stderr
    assert "既不是 f3d0b72 基线" in res.stdout and hashlib.sha256(OLD_PROGRAM.encode()).hexdigest() in res.stdout
    assert pve.files() == before and not pve.state["systemctl_log"] and "push" not in pve.verbs("pct")
    res = pve.install("--check")
    assert res.returncode == 3 and "安装会在这里停下：宿主机上的程序认不出来" in res.stdout and pve.files() == before


def test_a_computer_that_cannot_be_migrated_stops_the_install_unless_allowed_and_is_listed(pve: Pve) -> None:
    pve.existing_vault()
    cfg = pve.put_doc(A_DOC)
    write_json(pve.root / "ct/120/var/lib/code-vault-sync/desktop/sync-state.json", {
        "last_valid_vault_config": {**PC_VAULT, "dir_excludes": {"/data/projects": ["/build-*/"]}}})
    before = pve.files()
    res = pve.install()
    assert res.returncode != 0 and "--allow-unmigrated" in res.stderr and "含通配符" in res.stdout
    assert pve.files() == before and not pve.state["systemctl_log"], "stopped before anything was changed"
    res = pve.install("--check")
    assert res.returncode == 3 and "怎么办：在页面上先勾选再保存，之前沿用电脑自己的目录" in res.stdout

    res = pve.install("--allow-unmigrated")
    assert res.returncode == 0, res.stdout + res.stderr
    record = read_json(pve.conf / "web.json")
    assert record["unmigrated"] == ["desktop"] and not cfg.exists()
    assert read_json(pve.root / record["last_backup"].lstrip("/") / "web-config" / "desktop.json") == A_DOC
    assert "这些电脑没有迁移，保持修订 0：desktop" in res.stdout
    res = pve.run("verify.sh", **_fake_proc(pve))
    assert "[注意] desktop：迁移时表示不了，还是修订 0，备份电脑自己设置的目录。在页面上先勾选再保存，之前沿用电脑自己的目录" \
        in res.stdout, res.stdout


@pytest.mark.parametrize("line, stops, needle", [
    ("rsync  version 3.0.9  protocol version 30", True, "低于 3.1.0"),
    ("", True, "读不到同步容器 120 里 rsync 的版本"),
    ("rsync  version v3.2.7  protocol version 31", False, "实时浏览只在 3.5.2 上验证过"),
])
def test_the_sync_containers_rsync_below_3_1_0_stops_the_install_and_another_than_3_5_2_is_noted(
        pve: Pve, line: str, stops: bool, needle: str) -> None:
    pve.existing_vault()
    pve.edit(lambda s: s["cts"]["120"].update(rsync=line))
    res = pve.install()
    assert needle in (res.stderr if stops else res.stdout)
    assert (res.returncode != 0) is stops
    if stops:
        assert not pve.state["systemctl_log"]
    else:
        assert read_json(pve.conf / "web.json")["sync_rsync_version"] == "3.2.7"


HOST_PROGRAMS = ("code-vault-snap", "code_vault_common.py")
CT_PROGRAMS = ("code-vault-sync", "code_vault_common.py")


def _programs(pve: Pve) -> dict[str, str]:
    """Which version each program the rounds run is: f3d0b72, v2 (this tree) or something else."""
    out = {}
    for side, where, names in (("host", pve.sbin, HOST_PROGRAMS), ("ct", pve.root / "ct/120/usr/local/bin", CT_PROGRAMS)):
        for name in names:
            data = (where / name).read_bytes()
            out[f"{side} {name}"] = "f3d0b72" if data == f3d(name) else "v2" if data == (SYSTEM_DIR / name).read_bytes() else "?"
    return out


def _next_round(pve: Pve, f3_dir: Path, tmp: Path, *, pc_upgraded: bool = False) -> dict[str, Any]:
    """The timer's next due round with exactly the programs the install (or rollback) left on the host and in the sync
    container, and the page document it left: real code-vault-snap and code-vault-sync (each with the common beside it),
    the computer, ssh and zfs as in test_rejoin_then_round.  Production before it: a round with f3d0b72 on both sides
    (the computer's settings cached, one snapshot); then, when this install's migration cleaned the sync container's
    cached config, the same migration on that host (World.install_new); then the page's document at the revision this
    host has (none when it has none, as after a rollback).  The computer keeps f3d0b72's agent and settings unless
    pc_upgraded: then it has the new agent and its settings without keep_* (what deploy/pc/upgrade.py leaves)."""
    host, ct = tmp / "host", tmp / "ct"
    for d, where, names in ((host, pve.sbin, HOST_PROGRAMS), (ct, pve.root / "ct/120/usr/local/bin", CT_PROGRAMS)):
        d.mkdir(parents=True)
        for name in names:
            shutil.copy2(where / name, d / name)
    w = World(tmp / "world", f3_dir)
    seed = w.round(T_SEED, old=True)
    assert seed.returncode == 0, seed.stdout + seed.stderr
    cached = read_json(pve.root / "ct/120/var/lib/code-vault-sync/desktop/sync-state.json")["last_valid_vault_config"]
    if "keep_all_days" not in cached:
        w.install_new()
    doc = pve.var / "web" / "config" / "desktop.json"
    page = w.web / "config" / "desktop.json"
    if doc.exists():
        selection, err = CVC.selection_from_vault_config(ROUND_PC, root="/data")
        assert err is None, err
        write_json(page, CVC.selection_document(selection, read_json(doc)["revision"], "2026-12-14T00:00:00Z"))
    elif page.exists():
        page.unlink()
    write_json(w.web / "sources" / "desktop.json", {"root": "/data", "host": "192.0.2.10", "port": 22})
    if pc_upgraded:
        for name in ("zfs-vault-agent", "code_vault_common.py"):
            shutil.copy2(SYSTEM_DIR / name, w.agent.parent / name)
        cfg = read_json(w.pc_config)
        write_json(w.pc_config, {**cfg, "vault": {k: v for k, v in cfg["vault"].items()
                                                  if k not in ("keep_all_days", "keep_daily_days")}})
    w.put("projects/app/next.txt", "next\n")
    proc = w.round(T_SEED + 25 * 60, host=host, ct=ct)
    status = w.web / "status" / "desktop.json"
    record = read_json(status).get("report") if status.exists() else None
    report = record or (read_json(w.report) if w.report.exists() else {})
    return {"rc": proc.returncode, "out": proc.stdout + proc.stderr, "report": report, "snapshots": w.snapshots(),
            "applied": read_json(status).get("applied_revision") if status.exists() else None,
            "fallback": bool(report.get("effective_config", {}).get("using_fallback_config")),
            "pulled": w.mirror("projects/app/next.txt").is_file()}


def test_every_program_is_put_by_renaming_a_whole_file_while_no_round_can_run(pve: Pve) -> None:
    """Coordinator's ruling: a program is never half written (a temporary file in the same directory, then renamed
    over it; on the host and in the containers), the order is the host's common, the container's common and sync,
    then the host's code-vault-snap and the rest, and code-vault-snap's own lock is held meanwhile."""
    pve.existing_vault()
    log = pve.trace_writes()
    res = pve.install()
    assert res.returncode == 0, res.stdout + res.stderr
    host = [line.split(" ", 2) for line in log.read_text().splitlines()]
    sbin = str(pve.sbin)
    put = [(name, held, args.split()) for name, held, args in host if sbin in args and "-d" not in args.split()]
    order = []
    for name, held, args in put:
        if name == "install":
            assert args[0] == "-T" and Path(args[-1]).name.endswith(".install-new"), args   # never straight onto it
            continue
        tmp, dest = args[-2:]
        assert args[0] == "-fT" and tmp == str(Path(dest).parent / f".{Path(dest).name}.install-new"), args
        order.append(("host", Path(dest).name, held))
    ct = [w for w in pve.state["writes"] if w[1] == "120"]
    assert [w[2] for w in ct if w[0] == "push"] == [f"/usr/local/bin/.{n}.install-new" for n in ("code_vault_common.py", "code-vault-sync")]
    pushes = [("ct", Path(w[3]).name, "held" if w[4] else "free") for w in ct if w[0] == "mv"]
    programs = [o for o in order if o[1] in ("code-vault-snap", "code_vault_common.py", "code-vault-gate",
                                             "code-vault-intake", "code-vault-live")]
    assert programs[:1] + pushes + programs[1:] == [
        ("host", "code_vault_common.py", "held"), ("ct", "code_vault_common.py", "held"), ("ct", "code-vault-sync", "held"),
        ("host", "code-vault-snap", "held"), ("host", "code-vault-gate", "held"), ("host", "code-vault-intake", "held"),
        ("host", "code-vault-live", "held")]
    log_text = res.stdout
    assert log_text.index("[安装] /usr/local/sbin/code_vault_common.py") < log_text.index("[完成] 同步容器里的程序已更新") \
        < log_text.index("[安装] /usr/local/sbin/code-vault-snap")
    assert all(w[-1] for w in ct), "the container's are put under the lock as well"
    web = [w for w in pve.state["writes"] if w[1] == "121" and w[0] == "mv"]
    assert [w[3] for w in web] == ["/etc/vault-web.env", "/etc/systemd/system/vault-web.service"]


def test_while_a_round_holds_the_snap_lock_no_program_is_put(pve: Pve) -> None:
    """The lock install.sh waits for before it puts any program (a round that is running, or a computer being added).
    On a fresh host nothing before that step takes it (an upgrade's migration takes it itself and lets it go first;
    test_every_program_is_put_by_renaming_a_whole_file_while_no_round_can_run shows it held there)."""
    pve.snap_lock.parent.mkdir(parents=True, exist_ok=True)
    with open(pve.snap_lock, "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        res = pve.install(SYNC_CTID="120", SYNC_IP="192.168.1.60/24", VAULT_QUOTA="180G", CODE_VAULT_DEPLOY_LOCK_WAIT="1")
    assert res.returncode != 0 and "有一轮备份 30 分钟还没有结束" in res.stderr, res.stdout + res.stderr
    assert not any((pve.sbin / name).exists() for name in HOST_PROGRAMS)
    assert not [e for e in pve.state["pct_log"] if e[0] == "push"]
