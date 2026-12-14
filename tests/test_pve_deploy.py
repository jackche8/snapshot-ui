"""Part B: the PVE deployment scripts (deploy/pve/), run against fake pct / zfs / systemctl in a throw-away root.

What these tests can show: the scripts are repeatable, refuse unsafe layouts, never issue a destructive command, keep
the old programs for rollback, and that verify.sh notices a wrong layout.  What they cannot show is how a real PVE
host behaves (LXC, ZFS snapshot automount, systemd sandboxing); docs/pve-deploy.md says so.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
from pathlib import Path

import pytest

from conftest import PROJECT_ROOT, SYSTEM_DIR, load_script_module, read_json, write_json

DEPLOY = PROJECT_ROOT / "deploy" / "pve"

FAKE_PCT = r'''#!/usr/bin/env python3
import json, os, shutil, sys
state_path = os.environ["FAKE_STATE"]
state = json.load(open(state_path))
args = sys.argv[1:]
state["pct_log"].append(args)
def save():
    json.dump(state, open(state_path, "w"))
verb, ctid = args[0], (args[1] if len(args) > 1 else "")
cts = state["cts"]
rc = 0
if verb == "create":
    opts = dict(zip(args[3::2], args[4::2]))
    cts[ctid] = {"running": False, "config": ["hostname: " + opts["--hostname"], "unprivileged: " + opts["--unprivileged"],
                                             "rootfs: local-lvm:vm-%s-disk-0,size=2G" % ctid]}
elif ctid not in cts:
    print("Configuration file 'nodes/pve/lxc/%s.conf' does not exist" % ctid, file=sys.stderr)
    rc = 2
elif verb == "status":
    print("status: " + ("running" if cts[ctid]["running"] else "stopped"))
elif verb in ("start", "reboot"):
    cts[ctid]["running"] = True
elif verb in ("shutdown", "stop"):
    cts[ctid]["running"] = False
elif verb == "config":
    print("\n".join(cts[ctid]["config"]))
elif verb == "set":
    if args[2] == "-mp0":
        cts[ctid]["config"].append("mp0: " + args[3])
    else:
        cts[ctid]["config"].append(" ".join(args[2:]))
elif verb == "push":
    dest = os.path.join(os.environ["FAKE_CT_ROOT"], ctid, args[3].lstrip("/"))
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    shutil.copyfile(args[2], dest)
elif verb == "pull":
    src = os.path.join(os.environ["FAKE_CT_ROOT"], ctid, args[2].lstrip("/"))
    if os.path.isfile(src):
        shutil.copyfile(src, args[3])
    else:
        rc = 1
elif verb == "exec":
    cmd = args[3:]
    if cmd[:2] == ["test", "-s"]:
        rc = 0 if cts[ctid].get("password") else 1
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
    rc = 0 if args[-1] in state["datasets"] else 1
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
if verb == "is-active":
    rc = 0 if all(active.get(u) for u in units) else 3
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
elif name == "lvs":
    print("  41.20")
json.dump(state, open(state_path, "w"))
sys.exit(rc)
'''

OLD_PROGRAM = "#!/bin/sh\n# the program that was installed before the page existed\n"


class Pve:
    def __init__(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="cvd", dir="/tmp"))
        self.bin = self.root / "fakebin"
        self.bin.mkdir()
        for name, body in (("pct", FAKE_PCT), ("zfs", FAKE_ZFS), ("systemctl", FAKE_SYSTEMCTL), ("pveam", FAKE_SIMPLE),
                           ("pvesm", FAKE_SIMPLE), ("lvs", FAKE_SIMPLE), ("id", FAKE_SIMPLE), ("useradd", FAKE_SIMPLE)):
            path = self.bin / name
            path.write_text(body)
            path.chmod(0o755)
        self.state_path = self.root / "fake-state.json"
        write_json(self.state_path, {"pct_log": [], "zfs_log": [], "systemctl_log": [], "cts": {}, "users": [],
                                     "datasets": {"vault": {}}, "snapshots": {}, "active": {}})
        for sub in ("etc/code-vault", "etc/systemd/system", "usr/local/sbin", "var/lib/code-vault", "etc/modprobe.d"):
            (self.root / sub).mkdir(parents=True)
        self.conf = self.root / "etc" / "code-vault"
        self.sbin = self.root / "usr" / "local" / "sbin"
        self.units = self.root / "etc" / "systemd" / "system"
        self.var = self.root / "var" / "lib" / "code-vault"

    @property
    def state(self) -> dict:
        return read_json(self.state_path)

    def edit(self, fn) -> None:
        state = self.state
        fn(state)
        write_json(self.state_path, state)

    def existing_vault(self) -> None:
        """A host as the hand-written README leaves it: one computer, sync container 120, timer running."""
        write_json(self.conf / "snap.json", {
            "ctid": 120, "pct_config_path": "/etc/pve/lxc/120.conf", "parent_dataset": "vault/sources",
            "keep_all_days": 7, "keep_daily_days_floor": 30,
            "sources": {"desktop": {"dataset": "vault/sources/desktop", "mountpoint": "/vault/sources/desktop",
                                    "container_user": "vs-desktop", "host_uid": 101001, "container_mp": "mp0"}}})
        for name in ("code-vault-snap", "code_vault_common.py"):
            (self.sbin / name).write_text(OLD_PROGRAM + name + "\n")
        for name in ("code-vault-snap.service", "code-vault-snap.timer"):
            shutil.copyfile(SYSTEM_DIR / name, self.units / name)
        ct = self.root / "ct" / "120" / "usr" / "local" / "bin"
        ct.mkdir(parents=True)
        for name in ("code-vault-sync", "code_vault_common.py"):
            (ct / name).write_text(OLD_PROGRAM + name + "\n")

        def seed(state: dict) -> None:
            state["cts"]["120"] = {"running": True, "config": [
                "hostname: code-vault-sync", "unprivileged: 1", "rootfs: local-lvm:vm-120-disk-0,size=4G",
                "mp0: /vault/sources/desktop,mp=/mirror/desktop"]}
            state["datasets"].update({"vault/sources": {"quota": "193273528320"}, "vault/sources/desktop": {}})
            state["snapshots"]["vault/sources/desktop"] = [
                "vault/sources/desktop@code-20261212T092000Z-abcdefgh", "vault/sources/desktop@code-20261213T184000Z-abcdefgh"]
            state["active"]["code-vault-snap.timer"] = True
        self.edit(seed)

    def run(self, script: str, *args: str, **env: str) -> subprocess.CompletedProcess:
        full = {"PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(self.root), "LANG": "C.UTF-8",
                "CODE_VAULT_DEPLOY_ROOT": str(self.root), "CODE_VAULT_DEPLOY_SLEEP": "0",
                "FAKE_STATE": str(self.state_path), "FAKE_CT_ROOT": str(self.root / "ct"), **env}
        return subprocess.run(["bash", str(DEPLOY / script), *args], env=full, capture_output=True, text=True, timeout=120)

    def install(self, **env: str) -> subprocess.CompletedProcess:
        return self.run("install.sh", **{"WEB_CTID": "121", "WEB_IP": "192.168.1.61/24", "GW": "192.168.1.1", **env})

    def verbs(self, tool: str) -> set[str]:
        return {entry[0] for entry in self.state[f"{tool}_log"]}

    def close(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


@pytest.fixture
def pve():
    p = Pve()
    yield p
    p.close()


def _password_line(out: str) -> str:
    lines = [line for line in out.splitlines() if line.startswith("登录密码")]
    assert len(lines) == 1, out
    return lines[0]


def test_install_on_an_existing_vault_changes_no_dataset_and_keeps_the_old_programs(pve: Pve) -> None:
    pve.existing_vault()
    before = (pve.conf / "snap.json").read_bytes()
    res = pve.install()
    assert res.returncode == 0, res.stdout + res.stderr
    state = pve.state

    # No ZFS write of any kind, no container destroyed, snap.json untouched.
    assert pve.verbs("zfs") <= {"list"}
    assert not {"destroy", "rollback", "restore", "unlock"} & pve.verbs("pct")
    assert (pve.conf / "snap.json").read_bytes() == before

    # The old programs are kept, the new ones are in place on the host and in the sync container.
    record = read_json(pve.conf / "web.json")
    backup = pve.root / record["first_backup"].lstrip("/")
    assert (backup / "host" / "code-vault-snap").read_text().startswith(OLD_PROGRAM)
    assert (backup / "ct" / "code-vault-sync").read_text().startswith(OLD_PROGRAM)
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
    assert pushed == {"/opt/snapshot-ui.tar", "/etc/vault-web.env", "/etc/systemd/system/vault-web.service"}

    # Nothing that could pull from a computer goes into the page's container.
    import tarfile
    with tarfile.open(pve.root / "ct/121/opt/snapshot-ui.tar") as tar:
        names = tar.getnames()
    assert "vault_web/server.py" in names and "web/pve/index.html" in names and "deploy/pc/join.py" in names
    assert not [n for n in names if "code-vault-sync" in n or "code-vault-snap" in n or "code-vault-intake" in n
                or "pull_key" in n or "__pycache__" in n]
    assert (pve.root / "ct/121/etc/vault-web.env").read_text() == (
        "VAULT_WEB_LISTEN=0.0.0.0:8080\nVAULT_WEB_PUBLIC_URL=http://192.168.1.61:8080\n")

    # Queue is the only directory the gate may write; the timer is back on; no password is made up here.
    assert stat.S_IMODE((pve.var / "web" / "queue").stat().st_mode) == 0o700
    assert state["active"]["code-vault-snap.timer"] and state["active"]["code-vault-gate.service"]
    assert state["active"]["code-vault-intake.path"]
    assert "cvgate" in state["users"]
    assert stat.S_IMODE((pve.var / "web" / "settings").stat().st_mode) == 0o755
    # There is no default password: the installer sets none and prints none; the first visit to the page sets it.
    assert _password_line(res.stdout).startswith("登录密码：还没有。现在就打开页面设置")
    assert "password" not in web
    assert not [entry for entry in state["pct_log"] if "set-password" in entry]
    assert "http://192.168.1.61:8080" in res.stdout


def test_install_can_be_repeated_and_remembers_its_answers(pve: Pve) -> None:
    pve.existing_vault()
    first = pve.install()
    assert first.returncode == 0, first.stdout + first.stderr
    record = read_json(pve.conf / "web.json")
    assert "还没有" in _password_line(first.stdout)

    again = pve.run("install.sh")  # no parameters this time: they come from web.json
    assert again.returncode == 0, again.stdout + again.stderr
    assert "还没有" in _password_line(again.stdout), "still nobody has opened the page: say so again"
    pve.edit(lambda state: state["cts"]["121"].update(password="set on the page by the user"))

    again = pve.run("install.sh")
    assert again.returncode == 0, again.stdout + again.stderr
    state = pve.state
    assert sum(1 for entry in state["pct_log"] if entry[0] == "create") == 1
    assert sum(1 for entry in state["pct_log"] if entry[0] == "set") == 1
    assert state["users"].count("cvgate") == 1
    assert _password_line(again.stdout) == "登录密码没有变。"
    assert state["cts"]["121"]["password"] == "set on the page by the user", "a password that exists is never replaced"
    assert not [entry for entry in state["pct_log"] if "set-password" in entry]
    after = read_json(pve.conf / "web.json")
    assert after["first_backup"] == record["first_backup"] and after["last_backup"] != record["last_backup"]
    # The first backup still holds the programs from before the page existed, not the new ones.
    assert (pve.root / after["first_backup"].lstrip("/") / "host" / "code-vault-snap").read_text().startswith(OLD_PROGRAM)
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

    snap = load_script_module(SYSTEM_DIR / "code-vault-snap", "code_vault_snap_deploy_test")
    cfg, err = snap.load_snap_config(str(pve.conf / "snap.json"))
    assert err is None, err
    assert cfg["sources"] == {} and cfg["keep_all_days"] == 7 and cfg["keep_daily_days_floor"] == 30
    assert read_json(pve.conf / "web.json")["installed_as"] == "fresh"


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
    assert (pve.sbin / "code-vault-snap").read_text().startswith(OLD_PROGRAM)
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


def test_rollback_switches_the_page_off_and_touches_no_snapshot(pve: Pve) -> None:
    pve.existing_vault()
    assert pve.install().returncode == 0
    (pve.var / "web" / "config" / "desktop.json").write_text('{"dirs": ["/data/projects"]}')
    (pve.var / "web" / "request" / "desktop.json").write_text('{"nonce": "web-1"}')
    saved = pve.var / "web" / "settings" / "global.json"
    saved.write_text('{"keep_all_days": 60}')
    pve.edit(lambda s: (s["zfs_log"].clear(), s["pct_log"].clear()))

    res = pve.run("rollback.sh")
    assert res.returncode == 0, res.stdout + res.stderr
    # The retention saved on the page stays in force: switching the page off shortens nothing.
    assert saved.read_text() == '{"keep_all_days": 60}' and "全局配置（备份间隔、保留时间）继续生效" in res.stdout
    state = pve.state
    assert state["active"]["code-vault-gate.service"] is False and state["active"]["code-vault-intake.path"] is False
    assert state["active"]["code-vault-snap.timer"] is True
    assert state["cts"]["121"]["running"] is False and "121" in state["cts"]
    assert not state["zfs_log"] and not {"destroy", "push"} & pve.verbs("pct")
    assert not list((pve.var / "web" / "config").iterdir()) and not list((pve.var / "web" / "request").iterdir())
    kept = next((pve.var / "rollback").iterdir())
    assert (kept / "config" / "desktop.json").read_text() == '{"dirs": ["/data/projects"]}'
    assert (pve.sbin / "code-vault-snap").read_bytes() == (SYSTEM_DIR / "code-vault-snap").read_bytes()
    assert "vault-managed.json" in res.stdout

    # The older programs do not know the global settings and would go back to each computer's own, possibly
    # shorter, retention: that is not done silently.
    res = pve.run("rollback.sh", "--programs")
    assert res.returncode != 0 and "保留时间可能比现在短" in res.stderr and "程序没有动" in res.stderr
    assert (pve.sbin / "code-vault-snap").read_bytes() == (SYSTEM_DIR / "code-vault-snap").read_bytes()
    assert saved.exists() and not pve.state["zfs_log"]
    saved.rename(pve.var / "global.json.moved-away")

    res = pve.run("rollback.sh", "--programs")
    assert res.returncode == 0, res.stdout + res.stderr
    assert (pve.sbin / "code-vault-snap").read_text().startswith(OLD_PROGRAM)
    assert (pve.root / "ct/120/usr/local/bin/code-vault-sync").read_text().startswith(OLD_PROGRAM)
    assert not pve.state["zfs_log"] and "destroy" not in pve.verbs("pct")

    # And forward again: install.sh brings the new programs and the page back.
    res = pve.install()
    assert res.returncode == 0, res.stdout + res.stderr
    assert (pve.sbin / "code-vault-snap").read_bytes() == (SYSTEM_DIR / "code-vault-snap").read_bytes()
    assert pve.state["active"]["code-vault-gate.service"] and pve.state["cts"]["121"]["running"]


def test_rollback_of_programs_is_refused_on_a_host_that_never_had_older_ones(pve: Pve) -> None:
    assert pve.install(SYNC_CTID="120", SYNC_IP="192.168.1.60/24", VAULT_QUOTA="180G").returncode == 0
    res = pve.run("rollback.sh", "--programs")
    assert res.returncode != 0 and "全新部署" in res.stderr
    assert (pve.sbin / "code-vault-snap").read_bytes() == (SYSTEM_DIR / "code-vault-snap").read_bytes()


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
        # Read-only: no ZFS write, nothing queued for the host by the red-line probes.
        assert {e[0] for e in pve.state["zfs_log"]} <= {"list"}
        assert sorted(p.name for p in (pve.var / "web" / "queue").iterdir()) == before[1]

        # A gate running as root with full privileges, a key in the page's container, an extra mount, a lost snapshot.
        def spoil(state: dict) -> None:
            state["cts"]["121"]["config"].append("mp1: /vault/sources/desktop,mp=/mirror/desktop")
            state["cts"]["121"]["keys"] = "/root/.ssh/id_ed25519\n"
            state["snapshots"]["vault/sources/desktop"].pop(0)
        pve.edit(spoil)
        res = pve.run("verify.sh", **_fake_proc(pve, uid=0, cap="000001ffffffffff"))
        assert res.returncode == 1
        for needle in ("小接口在以 root 运行", "小接口的特权不对", "网页容器的挂载点不对", "网页容器里有密钥文件",
                       "code-20261212T092000Z-abcdefgh"):
            assert needle in res.stdout, needle
    finally:
        gate.close()


def test_no_deploy_script_contains_a_destructive_command() -> None:
    """Static red line: the scripts that run as root on the PVE host cannot delete a snapshot, release a hold, shorten
    retention or destroy a container, whatever their input."""
    forbidden = ("zfs destroy", "zfs release", "zfs rollback", "zfs set", "zfs inherit", "zfs rename", "zpool ",
                 "pct destroy", "keep_all_days\": 0", "lvremove", "rm -rf /vault", "rm -rf \"$STATE\"")
    for script in ("install.sh", "verify.sh", "rollback.sh"):
        text = (DEPLOY / script).read_text(encoding="utf-8")
        # Messages shown to the person (after say / die / note / echo / print) are not commands.
        code = "\n".join(re.sub(r"\b(say|die|note|ok|bad|echo|print)\b.*$", "", line)
                         for line in text.split("<<'TXT'")[0].splitlines() if not line.lstrip().startswith("#"))
        for word in forbidden:
            assert word not in code, f"{script}: {word}"
        subprocess.run(["bash", "-n", str(DEPLOY / script)], check=True)
    # gate-probe.py only talks to the gate's socket: it runs no command at all.
    probe = (DEPLOY / "gate-probe.py").read_text(encoding="utf-8")
    assert "subprocess" not in probe and "os.system" not in probe
    # The page's container unit and the gate unit never run as root.
    assert "User=vaultweb" in (DEPLOY / "vault-web.service").read_text()
    gate_unit = (DEPLOY / "code-vault-gate.service").read_text()
    assert "User=cvgate" in gate_unit and "AmbientCapabilities=CAP_DAC_READ_SEARCH" in gate_unit
