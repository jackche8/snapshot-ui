"""deploy/pve/uninstall.sh: read-only --check, safe container teardown, delegation to code-vault-intake remove,
host file archiving, fresh reinstall, and fail-closed stops against fake pct / zfs / systemctl / intake.
"""

from __future__ import annotations

import json
import os
import shlex
import socket
from pathlib import Path
from typing import Any

import pytest

from conftest import read_json, write_json
from test_pve_deploy import Pve, pve_fixture  # noqa: F401  (pve_fixture: the fixture)

FAKE_INTAKE = r'''#!/usr/bin/env python3
"""Stand-in for A package's `code-vault-intake remove --name <name> --json`:
records each call, enforces exact CLI & exit codes (0 ok, 1 exec failure, 2 bad args, 3 not registered & no residue),
verifies sync CT is running (zero changes if stopped), archives dataset to <pool>/archive/<name>-<YYYYMMDD>
(suffixing -2, -3 on collision), writes archive record under sibling <state>/archive/<tag>/manifest.json,
detaches container_mp from sync CT, drops source from snap.json, and prints JSON:
{"ok": true, "name": ..., "archived_dataset": ..., "archive_dir": ...}."""
import json, os, sys

args = sys.argv[1:]
state_path = os.environ["FAKE_STATE"]
state = json.load(open(state_path, encoding="utf-8"))
snap_path = os.environ["CODE_VAULT_SNAP_CONFIG"]
snap = json.load(open(snap_path, encoding="utf-8"))
web_dir = os.environ["CODE_VAULT_WEB_DIR"]
ctid = str(snap["ctid"])

call = {"args": args, "ct_running": bool(state["cts"].get(ctid, {}).get("running")),
        "timer_active": bool(state["active"].get("code-vault-snap.timer")),
        "gate_active": bool(state["active"].get("code-vault-gate.service")),
        "intake_service_active": bool(state["active"].get("code-vault-intake.service"))}
state.setdefault("intake_log", []).append(call)

if len(args) != 4 or args[0] != "remove" or args[1] != "--name" or args[3] != "--json":
    print(json.dumps({"ok": False, "error": f"bad remove args: {args!r}"}))
    json.dump(state, open(state_path, "w", encoding="utf-8"))
    sys.exit(2)

name = args[2]
if os.environ.get("FAKE_INTAKE_BAD_ARGS") == name:
    print(json.dumps({"ok": False, "error": f"injected bad args for {name}"}))
    json.dump(state, open(state_path, "w", encoding="utf-8"))
    sys.exit(2)

if os.environ.get("FAKE_INTAKE_NOT_FOUND") == name:
    print(json.dumps({"ok": False, "error": f"source {name} not registered and no residue"}))
    json.dump(state, open(state_path, "w", encoding="utf-8"))
    sys.exit(3)

if os.environ.get("FAKE_INTAKE_FAIL") == name:
    print(json.dumps({"ok": False, "error": f"injected remove failure for {name}"}))
    json.dump(state, open(state_path, "w", encoding="utf-8"))
    sys.exit(1)

if not call["ct_running"]:
    print(json.dumps({"ok": False, "error": f"sync container {ctid} is not running"}))
    json.dump(state, open(state_path, "w", encoding="utf-8"))
    sys.exit(1)

entry = snap["sources"].get(name)
if not entry:
    print(json.dumps({"ok": False, "error": f"source {name} not in snap.json"}))
    json.dump(state, open(state_path, "w", encoding="utf-8"))
    sys.exit(3)

if os.environ.get("FAKE_INTAKE_BAD_JSON") == name:
    json.dump(state, open(state_path, "w", encoding="utf-8"))
    print("not-valid-json")
    sys.exit(0)

ds = entry["dataset"]
pool = ds.split("/", 1)[0]
archive_parent = f"{pool}/archive"
today = os.environ.get("CODE_VAULT_UNINSTALL_DATE", "20261218")
tag = f"{name}-{today}"
target = f"{archive_parent}/{tag}"
n = 1
while target in state["datasets"]:
    n += 1
    tag = f"{name}-{today}-{n}"
    target = f"{archive_parent}/{tag}"

if os.environ.get("FAKE_INTAKE_LEAVE_DS") != name:
    state["datasets"].setdefault(archive_parent, {"mountpoint": "none", "readonly": "on"})
    props = dict(state["datasets"].pop(ds, {}))
    props.update({"mountpoint": "none", "readonly": "on"})
    state["datasets"][target] = props
    if ds in state["snapshots"]:
        state["snapshots"][target] = [s.replace(ds + "@", target + "@", 1) for s in state["snapshots"].pop(ds)]

archive_dir = os.path.join(os.path.dirname(os.path.abspath(web_dir)), "archive", tag)
os.makedirs(archive_dir, exist_ok=True)
with open(os.path.join(archive_dir, "manifest.json"), "w", encoding="utf-8") as fh:
    json.dump({"name": name, "archived_dataset": target}, fh)

# Detach the computer's bind mount from sync CT (unless test asks to leave it for uninstall.sh's mp cleanup).
if os.environ.get("FAKE_INTAKE_KEEP_MP") != name and entry.get("container_mp"):
    mp = entry["container_mp"]
    state["cts"][ctid]["config"] = [ln for ln in state["cts"][ctid]["config"] if not ln.startswith(mp + ":")]

del snap["sources"][name]
with open(snap_path, "w", encoding="utf-8") as fh:
    json.dump(snap, fh, indent=2)
json.dump(state, open(state_path, "w", encoding="utf-8"))
print(json.dumps({"ok": True, "name": name, "archived_dataset": target, "archive_dir": archive_dir}))
'''


def _install_fake_intake(pve: Pve) -> Path:
    path = pve.bin / "fake-intake.py"
    path.write_text(FAKE_INTAKE, encoding="utf-8")
    path.chmod(0o755)
    return path


def _uninstall(pve: Pve, *args: str, intake: Path | None = None, **env: str):
    fake_intake = intake or _install_fake_intake(pve)
    return pve.run(
        "uninstall.sh",
        *args,
        CODE_VAULT_DEPLOY_INTAKE=str(fake_intake),
        CODE_VAULT_UNINSTALL_DATE=env.pop("CODE_VAULT_UNINSTALL_DATE", "20261218"),
        **env,
    )


def _add_laptop(pve: Pve) -> None:
    cfg = read_json(pve.conf / "snap.json")
    cfg["sources"]["laptop"] = {
        "dataset": "vault/sources/laptop",
        "mountpoint": "/vault/sources/laptop",
        "container_user": "vs-laptop",
        "host_uid": 101002,
        "container_mp": "mp1",
    }
    write_json(pve.conf / "snap.json", cfg)

    def seed(s: dict[str, Any]) -> None:
        s["cts"]["120"]["config"].append("mp1: /vault/sources/laptop,mp=/mirror/laptop")
        s["datasets"]["vault/sources/laptop"] = {}
        s["snapshots"]["vault/sources/laptop"] = ["vault/sources/laptop@code-20261215T080000Z-11112222"]

    pve.edit(seed)


def test_uninstall_check_is_read_only_and_lists_all_planned_actions(pve: Pve) -> None:
    pve.existing_vault()
    assert pve.install().returncode == 0
    before_files = pve.files()
    pve.edit(lambda s: (s["pct_log"].clear(), s["zfs_log"].clear(), s["systemctl_log"].clear()))

    res = _uninstall(pve, "--check")
    assert res.returncode == 0, res.stdout + res.stderr
    for needle in (
        "封存电脑 desktop（vault/sources/desktop）→ 调用 code-vault-intake remove --name desktop --json",
        "同步容器 120（code-vault-sync，运行中）：先解绑 [mp0(/vault/sources/desktop)]，再 pct destroy 120",
        "网页容器 121（vault-web，运行中）：先解绑 [mp0(/var/lib/code-vault/gate-sock)]，再 pct destroy 121",
        "/root/code-vault-old-20261218/",
        "删除系统账号 cvgate",
        "[检查] 可以卸载。什么都没有改",
    ):
        assert needle in res.stdout, needle
    assert pve.files() == before_files
    assert pve.state["systemctl_log"] == []
    assert pve.verbs("pct") <= {"status", "config"}
    assert "start" not in pve.verbs("pct")
    assert pve.verbs("zfs") <= {"list"}
    assert pve.state.get("intake_log", []) == []


def test_uninstall_check_never_starts_stopped_sync_container(pve: Pve) -> None:
    """`uninstall.sh --check` must NEVER call `pct start`, even when the sync container is stopped
    and snap.json still has computers to archive."""
    pve.existing_vault()
    assert pve.install().returncode == 0
    pve.edit(lambda s: (
        s["cts"]["120"].update(running=False),
        s["pct_log"].clear(),
        s["zfs_log"].clear(),
        s["systemctl_log"].clear(),
    ))
    before_files = pve.files()

    chk = _uninstall(pve, "--check")
    assert chk.returncode == 0, chk.stdout + chk.stderr
    assert "同步容器 120（code-vault-sync，已停止）：正式卸载时将先 pct start 120 执行封存" in chk.stdout
    assert pve.verbs("pct") <= {"status", "config"}
    assert "start" not in pve.verbs("pct")
    assert pve.state["cts"]["120"]["running"] is False
    assert pve.state.get("intake_log", []) == []
    assert pve.files() == before_files


def _parse_reinstall_cmd(stdout: str) -> tuple[str, dict[str, str]]:
    """Extract the printed `... bash deploy/pve/install.sh` line and its leading VAR=VAL env map."""
    lines = stdout.splitlines()
    for i, line in enumerate(lines):
        if line.strip() == "要全新重装，运行：" and i + 1 < len(lines):
            cmd = lines[i + 1].strip()
            tokens = shlex.split(cmd)
            assert tokens[-2:] == ["bash", "deploy/pve/install.sh"], cmd
            env: dict[str, str] = {}
            for tok in tokens[:-2]:
                assert "=" in tok, (tok, cmd)
                k, v = tok.split("=", 1)
                env[k] = v
            return cmd, env
    raise AssertionError(f"reinstall command not found in output:\n{stdout}")


def test_uninstall_runs_in_safe_order_archives_all_sources_and_allows_fresh_reinstall(pve: Pve) -> None:
    pve.existing_vault()
    # Give CT 120 and the web CT custom non-default network/port/ctid values (none matching old hardcoded examples).
    pve.edit(lambda s: s["cts"]["120"]["config"].append(
        "net0: name=eth0,bridge=vmbr0,gw=198.51.100.1,hwaddr=BC:24:11:00:00:10,ip=198.51.100.60/24,type=veth"
    ))
    assert pve.install(
        WEB_CTID="131", WEB_IP="198.51.100.61/24", GW="198.51.100.1", WEB_PORT="8443",
    ).returncode == 0
    _add_laptop(pve)
    # Also create a real Unix socket at gate-sock/gate.sock to verify it is cleaned cleanly before moving $STATE.
    sock_path = pve.var / "gate-sock" / "gate.sock"
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    srv.close()
    assert sock_path.is_socket()

    chk = _uninstall(pve, "--check")
    assert chk.returncode == 0, chk.stdout + chk.stderr
    chk_cmd, chk_env = _parse_reinstall_cmd(chk.stdout)

    snaps_desk = list(pve.state["snapshots"]["vault/sources/desktop"])
    snaps_lap = list(pve.state["snapshots"]["vault/sources/laptop"])
    pve.edit(lambda s: (s["pct_log"].clear(), s["zfs_log"].clear(), s["systemctl_log"].clear()))

    # Leave laptop's mp1 attached by fake intake so we verify uninstall.sh also detaches remaining absolute mpN on CT 120.
    res = _uninstall(pve, FAKE_INTAKE_KEEP_MP="laptop")
    assert res.returncode == 0, res.stdout + res.stderr
    state = pve.state

    # 1) Triggers/daemons disabled BEFORE intake remove ran; code-vault-intake.service is NEVER killed via `stop`.
    for unit in ("code-vault-snap.timer", "code-vault-intake.path", "code-vault-live.socket", "code-vault-gate.service"):
        assert state["enabled"].get(unit) is False and state["active"].get(unit) is False, unit
    assert ["stop", "code-vault-intake.service"] not in state["systemctl_log"]
    intake_log = state["intake_log"]
    assert [c["args"] for c in intake_log] == [
        ["remove", "--name", "desktop", "--json"],
        ["remove", "--name", "laptop", "--json"],
    ]
    assert all(c["ct_running"] and not c["timer_active"] and not c["gate_active"] for c in intake_log)

    # 2) Both sources archived under vault/archive/* with all snapshots intact; vault/sources empty; uninstall.sh only used zfs list.
    assert pve.verbs("zfs") == {"list"}
    assert "vault/sources" in state["datasets"]
    assert "vault/sources/desktop" not in state["datasets"] and "vault/sources/laptop" not in state["datasets"]
    assert state["datasets"]["vault/archive/desktop-20261218"]["readonly"] == "on"
    assert state["datasets"]["vault/archive/desktop-20261218"]["mountpoint"] == "none"
    assert len(state["snapshots"]["vault/archive/desktop-20261218"]) == len(snaps_desk)
    assert len(state["snapshots"]["vault/archive/laptop-20261218"]) == len(snaps_lap)

    # 3) Containers 120 & 131 had their remaining bind mounts detached before pct destroy.
    assert state["cts"] == {}
    pct_log = state["pct_log"]
    assert ["set", "120", "--delete", "mp1"] in pct_log and ["destroy", "120"] in pct_log
    assert pct_log.index(["set", "120", "--delete", "mp1"]) < pct_log.index(["destroy", "120"])
    assert ["set", "131", "--delete", "mp0"] in pct_log and ["destroy", "131"] in pct_log
    assert pct_log.index(["set", "131", "--delete", "mp0"]) < pct_log.index(["destroy", "131"])

    # 4) Host files (including sibling /var/lib/code-vault/archive/<tag>/) moved under test-prefixed
    #    <R>/root/code-vault-old-20261218/, originals gone, cvgate removed.
    old = pve.root / "root" / "code-vault-old-20261218"
    assert (old / "etc-code-vault" / "snap.json").is_file()
    assert (old / "etc-code-vault" / "web.json").is_file()
    assert (old / "usr-local-sbin" / "code-vault-snap").is_file()
    assert (old / "systemd" / "code-vault-gate.service.d" / "10-hardening.conf").is_file()
    assert (old / "var-lib-code-vault" / "web").is_dir()
    assert read_json(old / "var-lib-code-vault" / "archive" / "desktop-20261218" / "manifest.json") == {
        "name": "desktop", "archived_dataset": "vault/archive/desktop-20261218",
    }
    assert read_json(old / "var-lib-code-vault" / "archive" / "laptop-20261218" / "manifest.json") == {
        "name": "laptop", "archived_dataset": "vault/archive/laptop-20261218",
    }
    assert not (old / "var-lib-code-vault" / "gate-sock" / "gate.sock").exists()
    assert not pve.conf.exists() and not pve.var.exists()
    assert not list(pve.sbin.glob("code-vault-*")) and not (pve.sbin / "code_vault_common.py").exists()
    assert not list(pve.units.glob("code-vault-*"))
    assert "cvgate" not in state["users"]

    # 5) Printed reinstall command matches `--check`, uses real config values, omits VAULT_QUOTA (vault/sources still exists),
    #    and runs fresh install.sh directly with ZERO hardcoded defaults!
    real_cmd, real_env = _parse_reinstall_cmd(res.stdout)
    assert real_cmd == chk_cmd
    assert real_env == chk_env == {
        "WEB_CTID": "131",
        "WEB_IP": "198.51.100.61/24",
        "GW": "198.51.100.1",
        "WEB_PORT": "8443",
        "SYNC_CTID": "120",
        "SYNC_IP": "198.51.100.60/24",
    }
    assert "VAULT_QUOTA" not in real_cmd and "192.168.1." not in real_cmd and "<" not in real_cmd
    reinstall = pve.run("install.sh", **real_env)
    assert reinstall.returncode == 0, reinstall.stdout + reinstall.stderr
    assert "[跳过] 数据集 vault/sources 已存在" in reinstall.stdout
    assert read_json(pve.conf / "snap.json")["sources"] == {}
    assert read_json(pve.conf / "snap.json")["ctid"] == 120
    web_rec = read_json(pve.conf / "web.json")
    assert web_rec["installed_as"] == "fresh"
    assert (web_rec["web_ctid"], web_rec["web_ip"], web_rec["gw"], web_rec["web_port"]) == (
        131, "198.51.100.61/24", "198.51.100.1", 8443,
    )
    assert "vault/archive/desktop-20261218" in pve.state["datasets"]


def test_uninstall_starts_stopped_sync_container_before_remove_and_stops_when_start_fails(pve: Pve) -> None:
    pve.existing_vault()
    assert pve.install().returncode == 0

    # Case A: sync container stopped and `pct start` fails -> stop cleanly, do not call remove or destroy anything.
    pve.edit(lambda s: s["cts"]["120"].update(running=False))
    fail = _uninstall(pve, FAKE_PCT_FAIL_START="120")
    assert fail.returncode != 0 and "同步容器 120 未运行且无法启动" in fail.stderr
    assert pve.state.get("intake_log", []) == []
    assert "120" in pve.state["cts"] and "121" in pve.state["cts"]
    assert (pve.conf / "snap.json").is_file()

    # Case B: sync container stopped, `pct start` succeeds -> remove runs with CT running, uninstall finishes.
    ok = _uninstall(pve)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert [c["args"] for c in pve.state["intake_log"]] == [["remove", "--name", "desktop", "--json"]]
    assert pve.state["intake_log"][0]["ct_running"] is True
    assert pve.state["cts"] == {}


def test_uninstall_reuses_existing_archive_avoids_overwriting_old_dir_and_handles_pre_v2(pve: Pve) -> None:
    # Pre-v2 host (no web.json, no CT 121, no cvgate), existing vault/archive & same-day collisions.
    pve.existing_vault()
    pve.edit(lambda s: s["datasets"].update({
        "vault/archive": {"mountpoint": "none", "readonly": "on"},
        "vault/archive/desktop-20261218": {"mountpoint": "none", "readonly": "on"},
    }))
    (pve.root / "root" / "code-vault-old-20261218").mkdir(parents=True)
    (pve.root / "root" / "code-vault-old-20261218" / "keep.txt").write_text("earlier\n")

    chk = _uninstall(pve, "--check")
    assert chk.returncode == 0 and "封存父数据集 vault/archive 已存在，将直接复用" in chk.stdout
    res = _uninstall(pve)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "vault/archive/desktop-20261218-2" in pve.state["datasets"]
    assert (pve.root / "root" / "code-vault-old-20261218" / "keep.txt").read_text() == "earlier\n"
    assert (pve.root / "root" / "code-vault-old-20261218-2" / "etc-code-vault" / "snap.json").is_file()
    assert pve.state["cts"] == {}


@pytest.mark.parametrize("case, mutate, needle", [
    ("storage_mp", lambda s: s["cts"]["120"]["config"].append("mp1: local-lvm:vm-120-disk-1,mp=/extra"), "不是绝对路径绑定挂载"),
    ("lxc_mount_entry", lambda s: s["cts"]["121"]["config"].append("lxc.mount.entry: /tmp tmp none bind 0 0"), "lxc.mount.entry"),
    ("wrong_hostname", lambda s: s["cts"]["121"]["config"].__setitem__(0, "hostname: other-app"), "不是预期的 'vault-web'"),
    ("orphan_dataset", lambda s: s["datasets"].__setitem__("vault/sources/orphan", {}), "vault/sources/orphan"),
])
def test_uninstall_refuses_unsafe_layouts_in_check_and_real_run(pve: Pve, case: str, mutate, needle: str) -> None:
    pve.existing_vault()
    assert pve.install().returncode == 0
    pve.edit(mutate)
    before = pve.files()

    chk = _uninstall(pve, "--check")
    assert chk.returncode == 3 and needle in chk.stdout, (case, chk.stdout + chk.stderr)
    assert pve.files() == before

    real = _uninstall(pve)
    assert real.returncode != 0 and needle in real.stderr, (case, real.stdout + real.stderr)
    assert "120" in pve.state["cts"] and "121" in pve.state["cts"]
    assert (pve.conf / "snap.json").is_file()


def test_uninstall_stops_when_intake_remove_fails_or_leaves_dataset_behind_or_nothing_installed(pve: Pve) -> None:
    # 1) Nothing installed on host -> clear stop.
    empty_pve = Pve()
    try:
        # Remove empty directories created by Pve.__init__ so nothing is installed.
        for d in (empty_pve.conf, empty_pve.var):
            d.rmdir()
        res_empty = _uninstall(empty_pve)
        assert res_empty.returncode != 0 and "没有找到已安装的保险库组件" in res_empty.stderr
    finally:
        empty_pve.close()

    # 2) intake remove exit codes 1, 2, 3 and malformed JSON all fail closed before destroying containers or moving files.
    pve.existing_vault()
    assert pve.install().returncode == 0
    for env_key, needle in (
        ("FAKE_INTAKE_FAIL", "退出码 1"),
        ("FAKE_INTAKE_BAD_ARGS", "退出码 2"),
        ("FAKE_INTAKE_NOT_FOUND", "退出码 3"),
        ("FAKE_INTAKE_BAD_JSON", "不是有效 JSON"),
    ):
        res_bad = _uninstall(pve, **{env_key: "desktop"})
        assert res_bad.returncode != 0 and needle in res_bad.stderr, (env_key, res_bad.stdout + res_bad.stderr)
        assert "120" in pve.state["cts"] and "121" in pve.state["cts"], env_key
        assert (pve.conf / "snap.json").is_file() and "vault/sources/desktop" in pve.state["datasets"], env_key

    # 3) intake remove exits 0 but fails to move dataset out of vault/sources -> post-remove check stops before destroy!
    res_left = _uninstall(pve, FAKE_INTAKE_LEAVE_DS="desktop")
    assert res_left.returncode != 0 and "仍有未封存的子数据集" in res_left.stderr and "vault/sources/desktop" in res_left.stderr
    assert "120" in pve.state["cts"] and "121" in pve.state["cts"]
    assert (pve.conf / "snap.json").is_file()


def test_uninstall_waits_for_in_flight_intake_service_without_stopping_it(pve: Pve) -> None:
    """When `code-vault-intake.service` is running in-flight, `uninstall.sh` disables `code-vault-intake.path`
    and waits for `code-vault-intake.service` to finish naturally without ever running `systemctl stop` on it."""
    pve.existing_vault()
    assert pve.install().returncode == 0

    # Case A: stuck in-flight intake -> never stopped via `systemctl stop`, exits non-zero before remove/destroy/move.
    pve.edit(lambda s: (
        s["active"].update({"code-vault-intake.service": True}),
        s["systemctl_log"].clear(),
    ))
    stuck = _uninstall(pve, CODE_VAULT_DEPLOY_WAIT_POLLS="3")
    assert stuck.returncode != 0 and "code-vault-intake.service" in stuck.stderr
    assert ["stop", "code-vault-intake.service"] not in pve.state["systemctl_log"]
    assert pve.state.get("intake_log", []) == []
    assert "120" in pve.state["cts"] and "121" in pve.state["cts"]

    # Case B: in-flight intake finishes after 3 polls -> uninstall waits, never stops it, then proceeds cleanly.
    pve.edit(lambda s: (
        s["active"].update({"code-vault-intake.service": True}),
        s.update({"active_countdown": {"code-vault-intake.service": 3}}),
        s["systemctl_log"].clear(),
    ))
    ok = _uninstall(pve)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    sc_log = pve.state["systemctl_log"]
    assert ["stop", "code-vault-intake.service"] not in sc_log
    intake_polls = [c for c in sc_log if c == ["is-active", "--quiet", "code-vault-intake.service"]]
    assert len(intake_polls) >= 3, sc_log
    assert pve.state["intake_log"][0]["intake_service_active"] is False
    assert pve.state["cts"] == {}


def test_uninstall_resumes_after_halfway_run_skipping_destroyed_containers(pve: Pve) -> None:
    """Half-way rerun: once `snap.json` has no computers left, already-destroyed containers are skipped
    (no `pct config` / hostname / mpN check and no `pct start`), so uninstall finishes cleanly."""
    pve.existing_vault()
    assert pve.install().returncode == 0
    # Simulate Run 1 having archived desktop (`snap.json` sources now empty, dataset moved) and destroyed CT 120,
    # then stopping before destroying CT 121 and moving host files.
    pve.edit_snap_json(sources={})
    pve.edit(lambda s: (
        s["datasets"].pop("vault/sources/desktop", None),
        s["datasets"].update({"vault/archive/desktop-20261218": {"mountpoint": "none", "readonly": "on"}}),
        s["cts"].pop("120", None),
        s["pct_log"].clear(),
    ))

    chk = _uninstall(pve, "--check")
    assert chk.returncode == 0, chk.stdout + chk.stderr
    assert "同步容器 120 不存在，跳过（不检查主机名和挂载点）" in chk.stdout
    assert ["config", "120"] not in pve.state["pct_log"]
    assert ["start", "120"] not in pve.state["pct_log"]

    pve.edit(lambda s: s["pct_log"].clear())
    res = _uninstall(pve)
    assert res.returncode == 0, res.stdout + res.stderr
    assert ["config", "120"] not in pve.state["pct_log"]
    assert ["start", "120"] not in pve.state["pct_log"]
    assert pve.state.get("intake_log", []) == []
    assert pve.state["cts"] == {}
    assert (pve.root / "root" / "code-vault-old-20261218" / "etc-code-vault" / "snap.json").is_file()
    assert "cvgate" not in pve.state["users"]

    # Also verify when BOTH containers are already destroyed and only host files/cvgate remain.
    pve2 = Pve()
    try:
        pve2.existing_vault()
        assert pve2.install().returncode == 0
        pve2.edit_snap_json(sources={})
        pve2.edit(lambda s: (
            s["datasets"].pop("vault/sources/desktop", None),
            s["cts"].clear(),
            s["pct_log"].clear(),
        ))
        chk2 = _uninstall(pve2, "--check")
        assert chk2.returncode == 0, chk2.stdout + chk2.stderr
        assert ["config", "120"] not in pve2.state["pct_log"] and ["config", "121"] not in pve2.state["pct_log"]
        res2 = _uninstall(pve2)
        assert res2.returncode == 0, res2.stdout + res2.stderr
        assert (pve2.root / "root" / "code-vault-old-20261218" / "etc-code-vault" / "snap.json").is_file()
        assert "cvgate" not in pve2.state["users"]
    finally:
        pve2.close()


def test_uninstall_reinstall_cmd_placeholders_vault_quota_and_non_default_options(pve: Pve) -> None:
    """When values cannot be read (pre-v2 host with no web.json, dhcp/missing net0 on sync CT), the printed
    reinstall command uses `<NAME>` placeholders with hints pointing to `/root/code-vault-old-<date>/`;
    `VAULT_QUOTA` is included only when `VAULT_PARENT` does not exist; non-default BRIDGE/STORAGE/THINPOOL/
    VAULT_PARENT are preserved in the printed command."""
    # Case A: Pre-v2 host (no web.json), sync CT uses dhcp (no static CIDR), vault/sources exists -> no VAULT_QUOTA.
    pve.existing_vault()
    pve.edit(lambda s: s["cts"]["120"]["config"].append("net0: name=eth0,bridge=vmbr0,ip=dhcp,type=veth"))
    chk_a = _uninstall(pve, "--check")
    assert chk_a.returncode == 0, chk_a.stdout + chk_a.stderr
    cmd_a_chk, env_a_chk = _parse_reinstall_cmd(chk_a.stdout)
    assert env_a_chk == {
        "WEB_CTID": "<WEB_CTID>",
        "WEB_IP": "<WEB_IP>",
        "GW": "<GW>",
        "SYNC_CTID": "120",
        "SYNC_IP": "<SYNC_IP>",
    }
    assert "VAULT_QUOTA" not in cmd_a_chk
    assert "/root/code-vault-old-20261218/etc-code-vault/web.json" in chk_a.stdout
    assert "SYNC_IP：" in chk_a.stdout

    res_a = _uninstall(pve)
    assert res_a.returncode == 0, res_a.stdout + res_a.stderr
    cmd_a_real, _ = _parse_reinstall_cmd(res_a.stdout)
    assert cmd_a_real == cmd_a_chk
    assert "/root/code-vault-old-20261218/" in res_a.stdout

    # Case B: Parent dataset does not exist + custom BRIDGE/STORAGE/THINPOOL/VAULT_PARENT -> VAULT_QUOTA=<VAULT_QUOTA>
    #         and all custom options are included in both --check and formal output.
    pve2 = Pve()
    try:
        pve2.existing_vault()
        assert pve2.install(
            WEB_CTID="141", WEB_IP="198.51.100.41/24", GW="198.51.100.1", WEB_PORT="9090",
            BRIDGE="vmbr1", STORAGE="nvme-lvm",
        ).returncode == 0
        pve2.edit_snap_json(sources={}, parent_dataset="tank/sources", thinpool="nvme/thin")
        pve2.edit(lambda s: (
            s["datasets"].pop("vault/sources/desktop", None),
            s["datasets"].pop("vault/sources", None),
            s["cts"]["120"]["config"].append("net0: name=eth0,bridge=vmbr1,gw=198.51.100.1,ip=198.51.100.40/24,type=veth"),
        ))
        chk_b = _uninstall(pve2, "--check")
        assert chk_b.returncode == 0, chk_b.stdout + chk_b.stderr
        cmd_b_chk, env_b_chk = _parse_reinstall_cmd(chk_b.stdout)
        assert env_b_chk == {
            "WEB_CTID": "141",
            "WEB_IP": "198.51.100.41/24",
            "GW": "198.51.100.1",
            "WEB_PORT": "9090",
            "SYNC_CTID": "120",
            "SYNC_IP": "198.51.100.40/24",
            "VAULT_QUOTA": "<VAULT_QUOTA>",
            "BRIDGE": "vmbr1",
            "STORAGE": "nvme-lvm",
            "VAULT_PARENT": "tank/sources",
            "THINPOOL": "nvme/thin",
        }
        assert "VAULT_QUOTA：" in chk_b.stdout
        res_b = _uninstall(pve2)
        assert res_b.returncode == 0, res_b.stdout + res_b.stderr
        cmd_b_real, _ = _parse_reinstall_cmd(res_b.stdout)
        assert cmd_b_real == cmd_b_chk
    finally:
        pve2.close()
