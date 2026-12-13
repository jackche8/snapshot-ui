"""Tests for system/zfs-vault-agent, system/code-vault-pull (real rsync + real rrsync -ro /data), and units."""

from __future__ import annotations

import datetime
import fcntl
import getpass
import json
import os
import signal
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

import fakezfs
from conftest import (
    AGENT_BIN,
    CODE_VAULT_PULL_BIN,
    FAKELOGGER_BIN,
    SYSTEM_DIR,
    base_env,
    load_script_module,
    read_json,
    read_logger_lines,
    write_json,
)

DEFAULT_VAULT_CFG: dict[str, Any] = {
    "dirs": ["/data/projects", "/data/desktop", "/data/backup"],
    "exclude": [
        ".pp/tmp/",
        "node_modules/",
        ".venv*/",
        "venv/",
        "__pycache__/",
        ".pytest_cache/",
        ".mypy_cache/",
        ".ruff_cache/",
        ".gradle/",
        ".next/",
        ".turbo/",
        ".cache/",
    ],
    "keep_env": True,
    "respect_gitignore": True,
    "every_minutes": 20,
    "keep_last": 2,
    "keep_daily_days": 7,
}


def _create_ssh_wrapper(wrapper_path: Path) -> Path:
    """Route zfsbackup@ -> real system/zfs-vault-agent and root@ -> real /usr/bin/rrsync -ro <remote_data>."""
    script = """#!/usr/bin/python3
import os, subprocess, sys

args = sys.argv[1:]
i = 0
while i < len(args):
    tok = args[i]
    if tok in ("-i", "-o", "-l", "-p") and i + 1 < len(args):
        i += 2
    elif tok.startswith("-"):
        i += 1
    else:
        break

if i >= len(args):
    print("fake-ssh: missing target", file=sys.stderr)
    sys.exit(255)

target = args[i]
remote_args = args[i + 1 :]
remote_cmd = " ".join(remote_args)

if target.startswith("zfsbackup@"):
    if remote_cmd.strip() == "report" and os.environ.get("TEST_REPORT_SSH_FAIL") == "1":
        print("fake-ssh: simulated report ssh failure", file=sys.stderr)
        sys.exit(255)
    if remote_cmd.strip() == "report" and os.environ.get("TEST_REPORT_FLOOD") == "1":
        _ = sys.stdin.buffer.read()
        try:
            sys.stdout.buffer.write(b"F" * (3 * 1024 * 1024))
            sys.stdout.buffer.flush()
        except BrokenPipeError:
            pass
        sys.exit(0)
    if remote_cmd.strip() == "config" and os.environ.get("TEST_RAW_CONFIG_JSON"):
        sys.stdout.write(os.environ["TEST_RAW_CONFIG_JSON"])
        sys.stdout.flush()
        sys.exit(0)
    env = dict(os.environ)
    env["ZFS_AUTOSNAP_CONFIG"] = os.environ["TEST_DESKTOP_CONFIG"]
    env["ZFS_VAULT_REPORT"] = os.environ["TEST_REPORT_PATH"]
    env["FAKELOGGER_LOG"] = os.environ["TEST_AGENT_LOG"]
    env["SSH_ORIGINAL_COMMAND"] = remote_cmd
    rc = subprocess.run([os.environ["TEST_AGENT_BIN"]], env=env, check=False).returncode
    sys.exit(rc)

if os.environ.get("TEST_PULL_SSH_FAIL") == "1":
    print("fake-ssh: simulated pull ssh failure", file=sys.stderr)
    sys.exit(255)

fail_dir = os.environ.get("TEST_FAIL_DIR", "")
if fail_dir and fail_dir in remote_cmd:
    print(f"fake-ssh: simulated pull failure for {fail_dir}", file=sys.stderr)
    sys.exit(255)

env = dict(os.environ)
env["SSH_ORIGINAL_COMMAND"] = remote_cmd
rc = subprocess.run(["/usr/bin/rrsync", "-ro", os.environ["TEST_REMOTE_DATA"]], env=env, check=False).returncode
sys.exit(rc)
"""
    wrapper_path.write_text(script, encoding="utf-8")
    wrapper_path.chmod(0o755)
    return wrapper_path


def _setup_vault_env(
    tmp_path: Path,
    *,
    vault_dirs: list[str] | None = None,
    pool_capacity: int = 20,
    ds_used: int = 10 * 1024 * 1024,
    ds_quota: int = 180 * 1024 * 1024 * 1024,
    ds_mounted: str = "yes",
    thinpool_data_pct: float = 25.0,
    thinpool_meta_pct: float = 10.0,
    floor_days: int = 7,
    anchor_days: int = 30,
    delete_alert_min: int = 20,
    delete_alert_ratio: float = 0.10,
    pool_stop_percent: int = 95,
    thinpool_stop_percent: int = 90,
    max_delete_ratio: float = 0.2,
    write_remote_config: bool = True,
    vault_overrides: dict[str, Any] | None = None,
) -> dict[str, Path]:
    remote_data = tmp_path / "remote_data"
    remote_data.mkdir(parents=True, exist_ok=True)
    dirs = vault_dirs if vault_dirs is not None else ["/data/projects"]
    for d in dirs:
        if d.startswith("/data/"):
            (remote_data / d[len("/data/") :]).mkdir(parents=True, exist_ok=True)

    desktop_cfg = tmp_path / "desktop_etc" / "config.json"
    if write_remote_config:
        vault_section = dict(DEFAULT_VAULT_CFG)
        vault_section["dirs"] = list(dirs)
        if vault_overrides:
            vault_section.update(vault_overrides)
        write_json(
            desktop_cfg,
            {
                "dirs": ["/data"],
                "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
                "retired": {},
                "vault": vault_section,
            },
        )

    mountpoint = tmp_path / "pve_mount"
    mountpoint.mkdir(parents=True, exist_ok=True)

    zfs_state_path = tmp_path / "pve_zfs.json"
    zfs_state = fakezfs.init_state(str(zfs_state_path), pools={"vault": {"capacity": pool_capacity}})
    zfs_state["thinpools"] = {
        "pve/data": {
            "data_percent": thinpool_data_pct,
            "metadata_percent": thinpool_meta_pct,
        }
    }
    fakezfs.add_dataset(zfs_state, "vault", mountpoint="none", mounted="no", canmount="off")
    fakezfs.add_dataset(
        zfs_state,
        "vault/desktop-code",
        mountpoint=str(mountpoint),
        mounted=ds_mounted,
        used=ds_used,
        quota=ds_quota,
    )
    fakezfs.save_state(str(zfs_state_path), zfs_state)

    pve_cfg_path = tmp_path / "code_vault_config.json"
    write_json(
        pve_cfg_path,
        {
            "source": "root@10.0.0.176",
            "pull_key": "/dev/null",
            "report_target": "zfsbackup@10.0.0.176",
            "report_key": "/dev/null",
            "dataset": "vault/desktop-code",
            "mountpoint": str(mountpoint),
            "run_as": getpass.getuser(),
            "thinpool": "pve/data",
            "thinpool_stop_percent": thinpool_stop_percent,
            "floor_days": floor_days,
            "anchor_days": anchor_days,
            "delete_alert_min": delete_alert_min,
            "delete_alert_ratio": delete_alert_ratio,
            "rsync_timeout": 60,
            "max_delete_ratio": max_delete_ratio,
            "pool_stop_percent": pool_stop_percent,
        },
    )

    ssh_wrapper = _create_ssh_wrapper(tmp_path / "fake_ssh.py")

    return {
        "remote_data": remote_data,
        "desktop_cfg": desktop_cfg,
        "mountpoint": mountpoint,
        "zfs_state": zfs_state_path,
        "pve_cfg": pve_cfg_path,
        "pve_state": tmp_path / "pve_state.json",
        "pve_lock": tmp_path / "pve_pull.lock",
        "pve_log": tmp_path / "pve_logger.jsonl",
        "report_path": tmp_path / "desktop_vault" / "vault.json",
        "agent_log": tmp_path / "agent_logger.jsonl",
        "ssh_wrapper": ssh_wrapper,
    }


def _run_pull(
    paths: dict[str, Path],
    now_ts: int,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = base_env(
        {
            "FAKEZFS_STATE": str(paths["zfs_state"]),
            "CODE_VAULT_CONFIG": str(paths["pve_cfg"]),
            "CODE_VAULT_STATE": str(paths["pve_state"]),
            "CODE_VAULT_LOCK": str(paths["pve_lock"]),
            "CODE_VAULT_NOW": str(now_ts),
            "SSH_BIN": str(paths["ssh_wrapper"]),
            "LOGGER_BIN": FAKELOGGER_BIN,
            "FAKELOGGER_LOG": str(paths["pve_log"]),
            "TEST_REMOTE_DATA": str(paths["remote_data"]),
            "TEST_DESKTOP_CONFIG": str(paths["desktop_cfg"]),
            "TEST_AGENT_BIN": AGENT_BIN,
            "TEST_REPORT_PATH": str(paths["report_path"]),
            "TEST_AGENT_LOG": str(paths["agent_log"]),
        }
    )
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [CODE_VAULT_PULL_BIN],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )


def test_zfs_vault_agent_config_report_and_rejections(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    report_path = tmp_path / "vault" / "vault.json"
    log_path = tmp_path / "agent.log"

    write_json(
        cfg_path,
        {
            "dirs": ["/data"],
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
            "vault": DEFAULT_VAULT_CFG,
        },
    )

    def run_agent(orig_cmd: str | None, data: bytes = b"") -> subprocess.CompletedProcess[bytes]:
        extra = {
            "ZFS_AUTOSNAP_CONFIG": str(cfg_path),
            "ZFS_VAULT_REPORT": str(report_path),
            "FAKELOGGER_LOG": str(log_path),
        }
        if orig_cmd is not None:
            extra["SSH_ORIGINAL_COMMAND"] = orig_cmd
        return subprocess.run(
            [AGENT_BIN],
            input=data,
            env=base_env(extra),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )

    # 1) `config` outputs validated vault JSON <= 64KB.
    r_cfg = run_agent("config")
    assert r_cfg.returncode == 0, r_cfg.stderr.decode()
    assert len(r_cfg.stdout) <= 64 * 1024
    assert json.loads(r_cfg.stdout.decode()) == DEFAULT_VAULT_CFG

    # Invalid vault config (outside /data/ or overlapping dirs) rejected by `config`.
    write_json(cfg_path, {"vault": {**DEFAULT_VAULT_CFG, "dirs": ["/etc"]}})
    assert run_agent("config").returncode != 0
    write_json(cfg_path, {"vault": {**DEFAULT_VAULT_CFG, "dirs": ["/data/a", "/data/a/b"]}})
    assert run_agent("config").returncode != 0

    # 2) `report` accepts valid JSON object <= 256KB atomically with 0644.
    good = {"ok": True, "pool_percent": 15, "snapshots": []}
    r_rep = run_agent("report", json.dumps(good).encode("utf-8"))
    assert r_rep.returncode == 0, r_rep.stderr.decode()
    assert read_json(report_path) == good
    assert stat.S_IMODE(report_path.stat().st_mode) == 0o644

    # Oversize (> 256KB), empty, invalid JSON, non-object, NaN, and over-deep JSON rejected with rc=2!
    oversize = b'{"x":"' + b"a" * (256 * 1024 + 10) + b'"}'
    deep = ("{\"a\":" * 25 + "1" + "}" * 25).encode("utf-8")
    for bad_payload in (oversize, b"", b"{bad", b"[1,2]", b'"str"', b"123", b"null", b'{"x": NaN}', deep):
        assert run_agent("report", bad_payload).returncode == 2
    assert read_json(report_path) == good

    # 3) Any disallowed SSH_ORIGINAL_COMMAND exits 2 and logs!
    for bad_cmd in (None, "", "id", "config extra", "report extra", "send rpool/DATA x"):
        assert run_agent(bad_cmd).returncode == 2

    logs = read_logger_lines(log_path)
    assert len(logs) >= 15
    assert all("zfs-vault-agent" in line for line in logs)


def test_sync_gitignore_vendor_build_env_excludes_and_symlinks(tmp_path: Path) -> None:
    paths = _setup_vault_env(tmp_path, vault_dirs=["/data/projects"])
    proj = paths["remote_data"] / "projects" / "myrepo"
    (proj / "vendor").mkdir(parents=True)
    (proj / "build").mkdir(parents=True)
    (proj / "dist").mkdir(parents=True)
    (proj / ".pp" / "tmp").mkdir(parents=True)
    (proj / "node_modules" / "pkg").mkdir(parents=True)
    (proj / ".venv" / "bin").mkdir(parents=True)
    (proj / ".venv-dev" / "bin").mkdir(parents=True)

    (proj / ".gitignore").write_text("*.log\ndist/\n.env\n.env.*\n", encoding="utf-8")
    (proj / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (proj / "vendor" / "lib.go").write_text("package lib\n", encoding="utf-8")
    (proj / "build" / "Makefile").write_text("all:\n\techo hi\n", encoding="utf-8")
    (proj / "debug.log").write_text("ignored\n", encoding="utf-8")
    (proj / "dist" / "out.js").write_text("ignored\n", encoding="utf-8")
    (proj / ".env").write_text("API_KEY=keep\n", encoding="utf-8")
    (proj / ".env.local").write_text("LOCAL=keep\n", encoding="utf-8")
    (proj / ".pp" / "tmp" / "scratch.txt").write_text("excluded\n", encoding="utf-8")
    (proj / "node_modules" / "pkg" / "index.js").write_text("excluded\n", encoding="utf-8")
    (proj / ".venv" / "bin" / "python").write_text("excluded\n", encoding="utf-8")
    (proj / ".venv-dev" / "bin" / "python").write_text("excluded\n", encoding="utf-8")
    (proj / "escape_link").symlink_to("/etc/hostname")

    now_ts = 1797150000
    res = _run_pull(paths, now_ts=now_ts)
    assert res.returncode == 0, res.stderr

    dst_proj = paths["mountpoint"] / "data" / "projects" / "myrepo"
    assert (dst_proj / "app.py").read_text(encoding="utf-8") == "print('ok')\n"
    assert (dst_proj / "vendor" / "lib.go").exists()
    assert (dst_proj / "build" / "Makefile").exists()
    assert (dst_proj / ".env").read_text(encoding="utf-8") == "API_KEY=keep\n"
    assert (dst_proj / ".env.local").read_text(encoding="utf-8") == "LOCAL=keep\n"

    assert not (dst_proj / "debug.log").exists()
    assert not (dst_proj / "dist").exists()
    assert not (dst_proj / ".pp" / "tmp").exists()
    assert not (dst_proj / "node_modules").exists()
    assert not (dst_proj / ".venv").exists()
    assert not (dst_proj / ".venv-dev").exists()

    lnk = dst_proj / "escape_link"
    assert lnk.is_symlink()
    assert os.readlink(lnk) == "/etc/hostname"

    zfs_st = fakezfs.load_state(str(paths["zfs_state"]))
    snaps = zfs_st["datasets"]["vault/desktop-code"]["snapshots"]
    assert len(snaps) == 1
    assert snaps[0]["name"].startswith("code-")
    assert "vault" in snaps[0]["holds"]

    rep = read_json(paths["report_path"])
    assert rep["ok"] is True
    assert rep["dataset_used"] == 10 * 1024 * 1024
    assert rep["dataset_quota"] == 180 * 1024 * 1024 * 1024
    assert rep["pool_percent"] == 20
    assert rep["thinpool_data_percent"] == 25.0
    assert rep["thinpool_metadata_percent"] == 10.0
    assert rep["dirs"]["/data/projects"]["rsync_rc"] == 0
    assert rep["dirs"]["/data/projects"]["files"] > 0
    assert rep["effective_config"]["floor_days"] == 7
    assert rep["effective_config"]["anchor_days"] == 30


def test_p0_1_repro_rsync_rc0_mass_delete_anchors_previous_snapshot_and_expires(
    tmp_path: Path,
) -> None:
    """Repro review P0-1 (rsync rc=0): attacker sets keep_last=1 and deletes 30/40 files (< max-delete=50).

    Previous normal snapshot S1 MUST receive vault-anchor lock, NOT be deleted, and report ok=false + warning.
    After anchor_days=30 elapses, vault-anchor is released and normal cleanup resumes.
    """
    paths = _setup_vault_env(
        tmp_path,
        vault_dirs=["/data/projects"],
        vault_overrides={"keep_last": 1, "keep_daily_days": 7},
        anchor_days=30,
        delete_alert_min=20,
        delete_alert_ratio=0.10,
    )
    src_dir = paths["remote_data"] / "projects"
    for i in range(40):
        (src_dir / f"f_{i:02d}.py").write_text(f"v={i}\n", encoding="utf-8")

    # Run 1 (normal): creates S1.
    t1 = 1797150000
    assert _run_pull(paths, now_ts=t1).returncode == 0
    zfs1 = fakezfs.load_state(str(paths["zfs_state"]))
    s1_name = zfs1["datasets"]["vault/desktop-code"]["snapshots"][0]["name"]

    # Delete 30 out of 40 files -> 30 <= max-delete(50) so rsync returns 0,
    # BUT 30 > max(20, 40 * 0.10) = 20 -> triggers anomaly anchor!
    for i in range(30):
        (src_dir / f"f_{i:02d}.py").unlink()

    t2 = t1 + 25 * 60
    r2 = _run_pull(paths, now_ts=t2)
    assert r2.returncode != 0

    rep2 = read_json(paths["report_path"])
    assert rep2["ok"] is False
    assert rep2["dirs"]["/data/projects"]["rsync_rc"] == 0
    assert rep2["dirs"]["/data/projects"]["deleted_files"] == 30
    assert any(f"检测到大规模删除，已锁定 {s1_name} 保留 30 天" in w for w in rep2["warnings"])

    zfs2 = fakezfs.load_state(str(paths["zfs_state"]))
    snaps2 = {s["name"]: s for s in zfs2["datasets"]["vault/desktop-code"]["snapshots"]}
    # Both S1 and S2 exist; S1 has BOTH vault and vault-anchor holds; ZERO destroy occurred!
    assert len(snaps2) == 2
    assert s1_name in snaps2
    assert "vault" in snaps2[s1_name]["holds"]
    assert "vault-anchor" in snaps2[s1_name]["holds"]
    assert not any(c[0] == "destroy" for c in zfs2["history"])

    # Restore files; Run 3 at +10 days (< anchor_days=30): normal run succeeds, S1 STILL protected!
    for i in range(30):
        (src_dir / f"f_{i:02d}.py").write_text(f"restored={i}\n", encoding="utf-8")
    t3 = t2 + 10 * 86400
    r3 = _run_pull(paths, now_ts=t3)
    assert r3.returncode == 0, r3.stderr
    zfs3 = fakezfs.load_state(str(paths["zfs_state"]))
    snaps3 = {s["name"]: s for s in zfs3["datasets"]["vault/desktop-code"]["snapshots"]}
    assert s1_name in snaps3
    assert "vault-anchor" in snaps3[s1_name]["holds"]

    # Run 4 at +31 days after anchoring (> anchor_days=30): vault-anchor released and S1 cleaned up!
    t4 = t2 + 31 * 86400
    r4 = _run_pull(paths, now_ts=t4)
    assert r4.returncode == 0, r4.stderr
    zfs4 = fakezfs.load_state(str(paths["zfs_state"]))
    snaps4 = [s["name"] for s in zfs4["datasets"]["vault/desktop-code"]["snapshots"]]
    assert s1_name not in snaps4
    hist = zfs4["history"]
    s1_full = f"vault/desktop-code@{s1_name}"
    assert hist.index(["release", "vault-anchor", s1_full]) < hist.index(["destroy", s1_full])


def test_p0_1_repro_rsync_rc25_max_delete_floor_50_anchors_and_preserves_files(
    tmp_path: Path,
) -> None:
    """Repro review P0-1 (rsync rc=25): max-delete floor is 50; deleting 120 files stops at 50 and anchors S1."""
    paths = _setup_vault_env(
        tmp_path,
        vault_dirs=["/data/projects"],
        vault_overrides={"keep_last": 1, "keep_daily_days": 7},
    )
    src_dir = paths["remote_data"] / "projects"
    for i in range(120):
        (src_dir / f"f_{i:03d}.py").write_text("x\n", encoding="utf-8")

    t1 = 1797150000
    assert _run_pull(paths, now_ts=t1).returncode == 0
    s1_name = fakezfs.load_state(str(paths["zfs_state"]))["datasets"]["vault/desktop-code"]["snapshots"][0]["name"]

    # Delete all 120 files -> max_delete = max(50, int(120 * 0.2)) = 50 -> rsync stops and returns 25!
    for f in src_dir.glob("f_*.py"):
        f.unlink()

    t2 = t1 + 25 * 60
    r2 = _run_pull(paths, now_ts=t2)
    assert r2.returncode != 0

    # At least 70 files survived in mirror thanks to max-delete=50!
    dst_dir = paths["mountpoint"] / "data" / "projects"
    assert len(list(dst_dir.glob("f_*.py"))) >= 70

    rep2 = read_json(paths["report_path"])
    assert rep2["ok"] is False
    assert rep2["dirs"]["/data/projects"]["rsync_rc"] == 25
    assert any(f"检测到大规模删除，已锁定 {s1_name} 保留 30 天" in w for w in rep2["warnings"])

    zfs2 = fakezfs.load_state(str(paths["zfs_state"]))
    snaps2 = {s["name"]: s for s in zfs2["datasets"]["vault/desktop-code"]["snapshots"]}
    assert len(snaps2) == 2
    assert "vault-anchor" in snaps2[s1_name]["holds"]
    assert not any(c[0] == "destroy" for c in zfs2["history"])


def test_p0_1_empty_or_missing_source_dir_triggers_anchor(tmp_path: Path) -> None:
    paths = _setup_vault_env(
        tmp_path, vault_dirs=["/data/projects"], vault_overrides={"keep_last": 1}
    )
    src_dir = paths["remote_data"] / "projects"
    for i in range(5):
        (src_dir / f"a{i}.py").write_text("ok\n", encoding="utf-8")

    t1 = 1797150000
    assert _run_pull(paths, now_ts=t1).returncode == 0
    s1_name = fakezfs.load_state(str(paths["zfs_state"]))["datasets"]["vault/desktop-code"]["snapshots"][0]["name"]

    # Case A: Remove entire directory on source -> missing source dir triggers anomaly & locks S1!
    for f in src_dir.glob("*"):
        f.unlink()
    src_dir.rmdir()

    r2 = _run_pull(paths, now_ts=t1 + 25 * 60)
    assert r2.returncode != 0
    rep2 = read_json(paths["report_path"])
    assert rep2["ok"] is False
    assert any(f"检测到大规模删除，已锁定 {s1_name} 保留 30 天" in w for w in rep2["warnings"])
    snaps2 = {
        s["name"]: s
        for s in fakezfs.load_state(str(paths["zfs_state"]))["datasets"]["vault/desktop-code"]["snapshots"]
    }
    assert "vault-anchor" in snaps2[s1_name]["holds"]


def test_p0_2_repro_unmounted_overlaid_zero_quota_and_thinpool(tmp_path: Path) -> None:
    """Repro review P0-2: unmounted dataset, non-ZFS overlay, quota=0, thinpool>=90%, symlink in target."""
    t0 = 1797150000

    # 1) Dataset unmounted (mounted=no) -> MUST fail before writing or deleting anything!
    p_unm = _setup_vault_env(tmp_path / "unmounted", ds_mounted="no")
    (p_unm["remote_data"] / "projects" / "a.py").write_text("x\n", encoding="utf-8")
    r1 = _run_pull(p_unm, now_ts=t0)
    assert r1.returncode != 0
    rep1 = read_json(p_unm["report_path"])
    assert rep1["ok"] is False
    assert any("not mounted" in e.lower() for e in rep1["errors"])
    assert not (p_unm["mountpoint"] / "data" / "projects" / "a.py").exists()

    # 2) Mountpoint overlaid by ext4 (findmnt reports /dev/sda1 ext4 instead of vault/desktop-code zfs)!
    p_ov = _setup_vault_env(tmp_path / "overlay")
    (p_ov["remote_data"] / "projects" / "a.py").write_text("x\n", encoding="utf-8")
    zfs_ov = fakezfs.load_state(str(p_ov["zfs_state"]))
    zfs_ov["mounts"] = {str(p_ov["mountpoint"]): {"source": "/dev/sda1", "fstype": "ext4"}}
    fakezfs.save_state(str(p_ov["zfs_state"]), zfs_ov)
    r2 = _run_pull(p_ov, now_ts=t0)
    assert r2.returncode != 0
    rep2 = read_json(p_ov["report_path"])
    assert rep2["ok"] is False
    assert any("findmnt" in e.lower() or "not backed by" in e.lower() for e in rep2["errors"])
    assert not (p_ov["mountpoint"] / "data" / "projects" / "a.py").exists()

    # 3) Dataset quota == 0 -> MUST stop and refuse!
    p_q0 = _setup_vault_env(tmp_path / "zero_quota", ds_quota=0)
    (p_q0["remote_data"] / "projects" / "a.py").write_text("x\n", encoding="utf-8")
    r3 = _run_pull(p_q0, now_ts=t0)
    assert r3.returncode != 0
    rep3 = read_json(p_q0["report_path"])
    assert rep3["ok"] is False
    assert any("quota" in e.lower() for e in rep3["errors"])
    assert not (p_q0["mountpoint"] / "data" / "projects" / "a.py").exists()

    # 4) Thinpool data_percent or metadata_percent >= 90 -> MUST stop without deleting snapshots!
    p_tp = _setup_vault_env(tmp_path / "thinpool_full", thinpool_data_pct=91.5, thinpool_stop_percent=90)
    r4 = _run_pull(p_tp, now_ts=t0)
    assert r4.returncode != 0
    rep4 = read_json(p_tp["report_path"])
    assert rep4["ok"] is False
    assert any("thinpool" in e.lower() for e in rep4["errors"])

    # 5) Symlink planted inside mountpoint -> unprivileged prep rejects it cleanly!
    p_lnk = _setup_vault_env(tmp_path / "symlink_target")
    (p_lnk["remote_data"] / "projects" / "a.py").write_text("x\n", encoding="utf-8")
    outside = tmp_path / "outside_escape"
    outside.mkdir()
    (p_lnk["mountpoint"] / "data").symlink_to(outside)
    r5 = _run_pull(p_lnk, now_ts=t0)
    assert r5.returncode != 0
    assert any("symlink" in e.lower() for e in read_json(p_lnk["report_path"])["errors"])


def test_p1_3_repro_overlapping_dirs_retired_containment_reject_and_protect_filter(
    tmp_path: Path,
) -> None:
    """Repro review P1-3: reject parent/child dirs, reject adding parent of retired subtree, and P-filter protects."""
    paths = _setup_vault_env(tmp_path, vault_dirs=["/data/projects/app1"])
    (paths["remote_data"] / "projects" / "app1" / "main.py").write_text("precious\n", encoding="utf-8")
    t1 = 1797150000
    assert _run_pull(paths, now_ts=t1).returncode == 0
    assert (paths["mountpoint"] / "data" / "projects" / "app1" / "main.py").exists()

    # 1) Remote config tries to switch from /data/projects/app1 to parent /data/projects (contains retired subtree!).
    t2 = t1 + 25 * 60
    evil_parent = json.dumps({**DEFAULT_VAULT_CFG, "dirs": ["/data/projects"]})
    r2 = _run_pull(paths, now_ts=t2, extra_env={"TEST_RAW_CONFIG_JSON": evil_parent})
    assert r2.returncode == 0, r2.stderr
    rep2 = read_json(paths["report_path"])
    assert rep2["effective_config"]["using_fallback_config"] is True
    assert rep2["effective_config"]["dirs"] == ["/data/projects/app1"]
    assert any("contains retired subtree" in w for w in rep2["warnings"])
    assert (paths["mountpoint"] / "data" / "projects" / "app1" / "main.py").read_text(encoding="utf-8") == "precious\n"

    # 2) Remote config containing parent + child simultaneously is rejected and falls back!
    t3 = t2 + 25 * 60
    evil_overlap = json.dumps({**DEFAULT_VAULT_CFG, "dirs": ["/data/projects", "/data/projects/app1"]})
    r3 = _run_pull(paths, now_ts=t3, extra_env={"TEST_RAW_CONFIG_JSON": evil_overlap})
    assert r3.returncode == 0, r3.stderr
    assert read_json(paths["report_path"])["effective_config"]["using_fallback_config"] is True

    # 3) Direct verification of P-filter rule generation for retired subtree under an active dir.
    mod = load_script_module(Path(CODE_VAULT_PULL_BIN), "code_vault_pull_p13")
    filters = mod.build_rsync_filter_args(DEFAULT_VAULT_CFG, "/data/projects", ["/data/projects/app1"])
    assert filters[0] == "--filter=P /app1/"


def test_p1_3_repro_bidirectional_retired_overlap_and_500_limit_no_truncation(tmp_path: Path) -> None:
    """Repro review-snap3 P1-3:
    1) Direction 2: retired parent `/data/projects`, new config sets child `/data/projects/app1` -> rejected & fallback.
    2) Retired records at 500 -> new config rejected with error + fallback, ZERO truncation of existing 500 records!
    """
    # Part 1: Retired parent -> reject adding child inside retired subtree!
    paths = _setup_vault_env(tmp_path / "bidir", vault_dirs=["/data/projects", "/data/other"])
    (paths["remote_data"] / "projects" / "app1").mkdir(parents=True)
    (paths["remote_data"] / "projects" / "app1" / "code.py").write_text("v1\n", encoding="utf-8")
    (paths["remote_data"] / "other" / "keep.py").write_text("ok\n", encoding="utf-8")

    t1 = 1797150000
    assert _run_pull(paths, now_ts=t1).returncode == 0

    # Retire `/data/projects` by keeping only `/data/other`.
    t2 = t1 + 25 * 60
    only_other = json.dumps({**DEFAULT_VAULT_CFG, "dirs": ["/data/other"]})
    assert _run_pull(paths, now_ts=t2, extra_env={"TEST_RAW_CONFIG_JSON": only_other}).returncode == 0
    assert "/data/projects" in read_json(paths["pve_state"])["retired_dirs"]

    # Now remote config attempts to add child `/data/projects/app1` (inside retired `/data/projects`)!
    t3 = t2 + 25 * 60
    child_inside_retired = json.dumps({**DEFAULT_VAULT_CFG, "dirs": ["/data/other", "/data/projects/app1"]})
    r3 = _run_pull(paths, now_ts=t3, extra_env={"TEST_RAW_CONFIG_JSON": child_inside_retired})
    assert r3.returncode == 0, r3.stderr
    rep3 = read_json(paths["report_path"])
    assert rep3["effective_config"]["using_fallback_config"] is True
    assert rep3["effective_config"]["dirs"] == ["/data/other"]
    assert any("inside retired subtree" in w for w in rep3["warnings"])

    # Part 2: 500 retired records -> reject new config with error, fallback to last valid, NEVER truncate!
    paths2 = _setup_vault_env(tmp_path / "limit500", vault_dirs=["/data/active"])
    (paths2["remote_data"] / "active" / "a.py").write_text("ok\n", encoding="utf-8")
    (paths2["remote_data"] / "brand_new").mkdir(parents=True)
    (paths2["remote_data"] / "brand_new" / "b.py").write_text("new\n", encoding="utf-8")

    t0 = 1797150000
    assert _run_pull(paths2, now_ts=t0).returncode == 0

    # Seed exactly 500 retired directories into PVE state.
    retired_500 = [f"/data/ret_{i:04d}" for i in range(500)]
    st = read_json(paths2["pve_state"])
    st["retired_dirs"] = list(retired_500)
    st["known_dirs"] = ["/data/active"] + list(retired_500)
    write_json(paths2["pve_state"], st)

    # Remote config tries to add `/data/brand_new` -> MUST be rejected with error & fallback, keeping all 500!
    new_cfg = json.dumps({**DEFAULT_VAULT_CFG, "dirs": ["/data/active", "/data/brand_new"]})
    r_lim = _run_pull(paths2, now_ts=t0 + 25 * 60, extra_env={"TEST_RAW_CONFIG_JSON": new_cfg})
    assert r_lim.returncode != 0
    rep_lim = read_json(paths2["report_path"])
    assert rep_lim["ok"] is False
    assert rep_lim["effective_config"]["using_fallback_config"] is True
    assert rep_lim["effective_config"]["dirs"] == ["/data/active"]
    assert any("retired directory limit" in e.lower() for e in rep_lim["errors"])

    st_after = read_json(paths2["pve_state"])
    assert len(st_after["retired_dirs"]) == 500
    assert st_after["retired_dirs"] == retired_500


def test_p0_1_repro_two_round_anomaly_plus_other_dir_error_protects_s1(tmp_path: Path) -> None:
    """Repro review-snap3 P0-1 two-round attack scenario:
    Round 0: /data/dir_a (40 files) + /data/dir_b (10 files), keep_last=1 -> creates S1.
    Round 1: dir_a deletes 30 & adds 30 (rsync rc=0, deleted_files=30 > 20) AND dir_b fails sync!
             S1 MUST be locked IMMEDIATELY with vault-anchor despite dir_b failing and no S2 created.
    Round 2: dir_b recovers, dir_a normal (0 deletes), keep_last=1 -> S2 created, S1 STILL locked, ZERO destroy!
    """
    paths = _setup_vault_env(
        tmp_path,
        vault_dirs=["/data/dir_a", "/data/dir_b"],
        vault_overrides={"keep_last": 1, "keep_daily_days": 7},
        anchor_days=30,
        delete_alert_min=20,
        delete_alert_ratio=0.10,
    )
    dir_a = paths["remote_data"] / "dir_a"
    dir_b = paths["remote_data"] / "dir_b"
    for i in range(40):
        (dir_a / f"orig_{i:02d}.py").write_text(f"orig={i}\n", encoding="utf-8")
    for i in range(10):
        (dir_b / f"b_{i:02d}.py").write_text(f"b={i}\n", encoding="utf-8")

    # Round 0: normal baseline -> creates S1.
    t0 = 1797150000
    assert _run_pull(paths, now_ts=t0).returncode == 0
    zfs0 = fakezfs.load_state(str(paths["zfs_state"]))
    s1_name = zfs0["datasets"]["vault/desktop-code"]["snapshots"][0]["name"]

    # Round 1: dir_a deletes 30 files and creates 30 new files (same total count, rc=0, deleted=30>20),
    # while dir_b fails rsync via TEST_FAIL_DIR!
    for i in range(30):
        (dir_a / f"orig_{i:02d}.py").unlink()
        (dir_a / f"new_{i:02d}.py").write_text(f"new={i}\n", encoding="utf-8")

    t1 = t0 + 25 * 60
    r1 = _run_pull(paths, now_ts=t1, extra_env={"TEST_FAIL_DIR": "/dir_b/"})
    assert r1.returncode != 0
    rep1 = read_json(paths["report_path"])
    assert rep1["ok"] is False
    assert s1_name in rep1["anchors"]
    assert rep1["pending_anchor"] is None
    assert any(f"检测到大规模删除，已锁定 {s1_name} 保留 30 天" in w for w in rep1["warnings"])

    zfs1 = fakezfs.load_state(str(paths["zfs_state"]))
    snaps1 = {s["name"]: s for s in zfs1["datasets"]["vault/desktop-code"]["snapshots"]}
    assert list(snaps1.keys()) == [s1_name]  # Step 5 skipped due to dir_b hard error
    assert "vault-anchor" in snaps1[s1_name]["holds"]
    assert not any(c[0] == "destroy" for c in zfs1["history"])

    # Round 2: dir_b recovers, dir_a has 0 deletions, keep_last=1 -> S2 created, S1 MUST survive with ZERO destroy!
    t2 = t1 + 25 * 60
    r2 = _run_pull(paths, now_ts=t2)
    assert r2.returncode == 0, r2.stderr
    zfs2 = fakezfs.load_state(str(paths["zfs_state"]))
    snaps2 = {s["name"]: s for s in zfs2["datasets"]["vault/desktop-code"]["snapshots"]}
    assert len(snaps2) == 2
    assert s1_name in snaps2
    assert "vault-anchor" in snaps2[s1_name]["holds"]
    assert not any(c[0] == "destroy" for c in zfs2["history"])


def test_p0_1_repro_pending_anchor_retry_on_hold_failure_and_list_failure_blocks_cleanup(
    tmp_path: Path,
) -> None:
    """Repro review-snap3 P0-1:
    1) If `zfs hold vault-anchor` fails during anomaly, `pending_anchor` is persisted atomically and blocks
       ALL cleanup on subsequent rounds until a retry confirms `vault-anchor`!
    2) If snapshot list query fails, error is recorded and ZERO cleanup runs.
    """
    paths = _setup_vault_env(
        tmp_path / "retry_case",
        vault_dirs=["/data/projects"],
        vault_overrides={"keep_last": 1, "keep_daily_days": 7},
        anchor_days=30,
        delete_alert_min=20,
    )
    src = paths["remote_data"] / "projects"
    for i in range(40):
        (src / f"f_{i:02d}.py").write_text(f"v={i}\n", encoding="utf-8")

    t0 = 1797150000
    assert _run_pull(paths, now_ts=t0).returncode == 0
    s1_name = fakezfs.load_state(str(paths["zfs_state"]))["datasets"]["vault/desktop-code"]["snapshots"][0]["name"]

    # Inject failure ONLY on `zfs hold vault-anchor ...`!
    zfs_st = fakezfs.load_state(str(paths["zfs_state"]))
    zfs_st["fail_rules"] = [{"cmd": "hold", "target": "vault-anchor", "rc": 1, "stderr": "simulated hold error"}]
    fakezfs.save_state(str(paths["zfs_state"]), zfs_st)

    # Round 1: mass delete triggers anomaly, hold fails -> pending_anchor persisted!
    for i in range(30):
        (src / f"f_{i:02d}.py").unlink()
    t1 = t0 + 25 * 60
    r1 = _run_pull(paths, now_ts=t1)
    assert r1.returncode != 0
    st1 = read_json(paths["pve_state"])
    assert st1["pending_anchor"] is not None
    assert st1["pending_anchor"]["name"] == s1_name
    assert s1_name not in st1["anchors"]
    assert not any(c[0] == "destroy" for c in fakezfs.load_state(str(paths["zfs_state"]))["history"])

    # Round 2: normal files restored, keep_last=1, hold STILL failing -> retries, stays pending, ZERO destroy!
    for i in range(30):
        (src / f"f_{i:02d}.py").write_text(f"restored={i}\n", encoding="utf-8")
    t2 = t1 + 25 * 60
    r2 = _run_pull(paths, now_ts=t2)
    assert r2.returncode != 0
    st2 = read_json(paths["pve_state"])
    assert st2["pending_anchor"] is not None
    assert st2["pending_anchor"]["name"] == s1_name
    assert not any(c[0] == "destroy" for c in fakezfs.load_state(str(paths["zfs_state"]))["history"])

    # Round 3: clear hold failure -> retry confirms vault-anchor, promotes to anchors, clears pending_anchor,
    # and S1 stays protected even with keep_last=1!
    zfs_ok = fakezfs.load_state(str(paths["zfs_state"]))
    zfs_ok["fail_rules"] = []
    fakezfs.save_state(str(paths["zfs_state"]), zfs_ok)

    t3 = t2 + 25 * 60
    r3 = _run_pull(paths, now_ts=t3)
    assert r3.returncode == 0, r3.stderr
    st3 = read_json(paths["pve_state"])
    assert st3["pending_anchor"] is None
    assert s1_name in st3["anchors"]
    zfs3 = fakezfs.load_state(str(paths["zfs_state"]))
    snaps3 = {s["name"]: s for s in zfs3["datasets"]["vault/desktop-code"]["snapshots"]}
    assert s1_name in snaps3
    assert "vault-anchor" in snaps3[s1_name]["holds"]
    assert not any(c[0] == "destroy" and s1_name in c[1] for c in zfs3["history"])

    # Case 2: pre-run snapshot list query failure records error and forbids cleanup.
    paths_l = _setup_vault_env(
        tmp_path / "list_fail", vault_dirs=["/data/projects"], vault_overrides={"keep_last": 1}
    )
    (paths_l["remote_data"] / "projects" / "a.py").write_text("ok\n", encoding="utf-8")
    zfs_l = fakezfs.load_state(str(paths_l["zfs_state"]))
    fakezfs.add_snapshot(
        zfs_l, "vault/desktop-code", "code-20250101-000000", creation=1700000000, createtxg=101, holds={"vault": 1700000000}
    )
    zfs_l["fail_rules"] = [{"cmd": "list", "target": "createtxg", "rc": 1, "stderr": "simulated list error"}]
    fakezfs.save_state(str(paths_l["zfs_state"]), zfs_l)
    r_l = _run_pull(paths_l, now_ts=1797150000)
    assert r_l.returncode != 0
    rep_l = read_json(paths_l["report_path"])
    assert rep_l["ok"] is False
    assert any("zfs list snapshots failed" in e for e in rep_l["errors"])
    assert not any(c[0] == "destroy" for c in fakezfs.load_state(str(paths_l["zfs_state"]))["history"])


def test_p1_5_repro_pve_cleanup_stops_immediately_on_first_failure(tmp_path: Path) -> None:
    """Repro review-snap3 P1-5: mid-cleanup destroy or holds failure in code-vault-pull stops ALL further deletions."""
    now_dt = datetime.datetime(2026, 12, 12, 18, 0, 0)
    now_ts = int(now_dt.timestamp())

    for fail_mode in ("destroy", "holds"):
        paths = _setup_vault_env(
            tmp_path / fail_mode,
            vault_dirs=["/data/projects"],
            floor_days=7,
            vault_overrides={"keep_last": 1, "keep_daily_days": 7},
        )
        (paths["remote_data"] / "projects" / "a.py").write_text("ok\n", encoding="utf-8")

        seeded = [
            ("code-20261101-100000", 101, now_ts - 40 * 86400),
            ("code-20261102-100000", 102, now_ts - 39 * 86400),
            ("code-20261103-100000", 103, now_ts - 38 * 86400),
        ]
        zfs_st = fakezfs.load_state(str(paths["zfs_state"]))
        snap_records: dict[str, Any] = {}
        for name, txg, pve_t in seeded:
            fakezfs.add_snapshot(
                zfs_st, "vault/desktop-code", name, creation=pve_t, createtxg=txg, holds={"vault": pve_t}
            )
            snap_records[name] = {"name": name, "createtxg": txg, "pve_time": pve_t}

        # Fail ONLY on the first (oldest) candidate snapshot `code-20261101-100000`.
        zfs_st["fail_rules"] = [
            {
                "cmd": fail_mode,
                "target": "code-20261101-100000",
                "rc": 1,
                "stderr": f"simulated {fail_mode} error",
            }
        ]
        fakezfs.save_state(str(paths["zfs_state"]), zfs_st)
        write_json(
            paths["pve_state"],
            {
                "last_success": now_ts - 3600,
                "last_success_start": now_ts - 3600,
                "last_normal_snapshot": "code-20261103-100000",
                "last_valid_vault_config": None,
                "pending_anchor": None,
                "snapshots": snap_records,
                "anchors": {},
                "dir_file_counts": {},
                "known_dirs": ["/data/projects"],
                "retired_dirs": [],
            },
        )

        res = _run_pull(paths, now_ts=now_ts)
        assert res.returncode != 0
        zfs_after = fakezfs.load_state(str(paths["zfs_state"]))
        remaining = {s["name"]: s for s in zfs_after["datasets"]["vault/desktop-code"]["snapshots"]}
        # New snapshot WAS created (proving Step 6 cleanup was genuinely entered),
        # while all 3 old snapshots remain and the 2nd & 3rd were NEVER released or destroyed!
        new_name = f"code-{now_dt.strftime('%Y%m%d-%H%M%S')}"
        assert new_name in remaining
        assert "code-20261101-100000" in remaining
        assert "code-20261102-100000" in remaining
        assert "code-20261103-100000" in remaining
        assert "vault" in remaining["code-20261102-100000"]["holds"]
        assert "vault" in remaining["code-20261103-100000"]["holds"]
        assert not any(c[0] == "release" and "code-20261102-100000" in c[2] for c in zfs_after["history"])
        assert not any(c[0] == "destroy" and "code-20261102-100000" in c[1] for c in zfs_after["history"])


def test_remote_config_invalid_or_missing_fallback_and_no_cache_error(tmp_path: Path) -> None:
    paths = _setup_vault_env(tmp_path / "nocache", write_remote_config=False)
    r_fail = _run_pull(paths, now_ts=1797150000)
    assert r_fail.returncode != 0
    rep_fail = read_json(paths["report_path"])
    assert rep_fail["ok"] is False
    assert rep_fail["errors"]

    paths2 = _setup_vault_env(tmp_path / "case2", vault_dirs=["/data/projects"])
    (paths2["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    t1 = 1797150000
    assert _run_pull(paths2, now_ts=t1).returncode == 0

    for bad_vault in (
        {**DEFAULT_VAULT_CFG, "dirs": ["/data/projects"], "exclude": [". /etc/passwd"]},
        {**DEFAULT_VAULT_CFG, "dirs": ["/data/projects"], "exclude": ["+ .env"]},
        {**DEFAULT_VAULT_CFG, "dirs": ["/data/projects"], "exclude": ["../escape"]},
        {**DEFAULT_VAULT_CFG, "dirs": ["/etc"]},
        {**DEFAULT_VAULT_CFG, "dirs": ["/data/proj*"]},
    ):
        t1 += 25 * 60
        r_fb = _run_pull(
            paths2, now_ts=t1, extra_env={"TEST_RAW_CONFIG_JSON": json.dumps(bad_vault)}
        )
        assert r_fb.returncode == 0, r_fb.stderr
        rep = read_json(paths2["report_path"])
        assert rep["ok"] is True
        assert rep["effective_config"]["using_fallback_config"] is True
        assert any("last valid cached config" in w for w in rep["warnings"])


def test_schedule_gate_skips_quietly_until_every_minutes(tmp_path: Path) -> None:
    paths = _setup_vault_env(tmp_path, vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")

    t1 = 1797150000
    assert _run_pull(paths, now_ts=t1).returncode == 0
    paths["report_path"].unlink()

    r_skip = _run_pull(paths, now_ts=t1 + 10 * 60)
    assert r_skip.returncode == 0
    assert not paths["report_path"].exists()
    assert len(fakezfs.load_state(str(paths["zfs_state"]))["datasets"]["vault/desktop-code"]["snapshots"]) == 1

    r_due = _run_pull(paths, now_ts=t1 + 20 * 60)
    assert r_due.returncode == 0, r_due.stderr
    assert paths["report_path"].exists()
    assert len(fakezfs.load_state(str(paths["zfs_state"]))["datasets"]["vault/desktop-code"]["snapshots"]) == 2


def test_cleanup_by_createtxg_local_time_floor_days_keep_newest_and_retired_dir(tmp_path: Path) -> None:
    paths = _setup_vault_env(
        tmp_path,
        vault_dirs=["/data/projects"],
        floor_days=10,
        vault_overrides={"keep_last": 2, "keep_daily_days": 7},
    )
    (paths["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    retired_mirror = paths["mountpoint"] / "data" / "old_code"
    retired_mirror.mkdir(parents=True)
    (retired_mirror / "legacy.py").write_text("keep me\n", encoding="utf-8")

    now_dt = datetime.datetime(2026, 12, 12, 18, 0, 0)
    now_ts = int(now_dt.timestamp())

    def ts_at(y: int, m: int, d: int, h: int, mn: int = 0) -> int:
        return int(datetime.datetime(y, m, d, h, mn, 0).timestamp())

    seeded = [
        ("code-20261127-100000", 101, ts_at(2026, 11, 27, 10)),
        ("code-20261204-090000", 102, ts_at(2026, 12, 4, 9)),
        ("code-20261204-210000", 103, ts_at(2026, 12, 4, 21)),
        ("code-20261210-080000", 104, ts_at(2026, 12, 10, 8)),
        ("code-20261210-200000", 105, ts_at(2026, 12, 10, 20)),
        ("code-20261212-080000", 106, ts_at(2026, 12, 12, 8)),
        ("code-20261212-160000", 107, ts_at(2026, 12, 12, 16)),
    ]

    zfs_st = fakezfs.load_state(str(paths["zfs_state"]))
    snap_records: dict[str, Any] = {}
    for name, txg, pve_t in seeded:
        fakezfs.add_snapshot(
            zfs_st, "vault/desktop-code", name, creation=1000000, createtxg=txg, holds={"vault": pve_t}
        )
        snap_records[name] = {
            "name": name,
            "createtxg": txg,
            "pve_time": pve_t,
            "pve_time_iso": datetime.datetime.fromtimestamp(pve_t, datetime.timezone.utc).isoformat(),
        }
    fakezfs.add_snapshot(zfs_st, "vault/desktop-code", "manual-save", creation=100, createtxg=50)
    fakezfs.save_state(str(paths["zfs_state"]), zfs_st)

    write_json(
        paths["pve_state"],
        {
            "last_success": ts_at(2026, 12, 12, 16),
            "last_success_start": ts_at(2026, 12, 12, 16),
            "last_normal_snapshot": "code-20261212-160000",
            "last_valid_vault_config": None,
            "snapshots": snap_records,
            "anchors": {},
            "dir_file_counts": {},
            "known_dirs": ["/data/projects", "/data/old_code"],
            "retired_dirs": [],
        },
    )

    res = _run_pull(paths, now_ts=now_ts)
    assert res.returncode == 0, res.stderr

    new_name = f"code-{now_dt.strftime('%Y%m%d-%H%M%S')}"
    zfs_after = fakezfs.load_state(str(paths["zfs_state"]))
    remaining = {s["name"] for s in zfs_after["datasets"]["vault/desktop-code"]["snapshots"]}
    assert remaining == {
        "manual-save",
        "code-20261204-210000",
        "code-20261210-200000",
        "code-20261212-160000",
        new_name,
    }

    hist = zfs_after["history"]
    destroyed = [cmd[1] for cmd in hist if cmd[0] == "destroy"]
    assert len(destroyed) == 4
    for snap_full in destroyed:
        assert hist.index(["release", "vault", snap_full]) < hist.index(["destroy", snap_full])

    assert (retired_mirror / "legacy.py").read_text(encoding="utf-8") == "keep me\n"
    rep = read_json(paths["report_path"])
    assert rep["retired"] == ["/data/old_code"]


def test_state_mismatch_or_corrupt_forbids_auto_deletion(tmp_path: Path) -> None:
    paths = _setup_vault_env(tmp_path / "missing_state", vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "a.py").write_text("ok\n", encoding="utf-8")
    zfs_st = fakezfs.load_state(str(paths["zfs_state"]))
    for i in range(5):
        fakezfs.add_snapshot(
            zfs_st,
            "vault/desktop-code",
            f"code-2025010{i + 1}-000000",
            creation=1700000000 + i * 86400,
            createtxg=200 + i,
            holds={"vault": 1700000000},
        )
    fakezfs.save_state(str(paths["zfs_state"]), zfs_st)

    r = _run_pull(paths, now_ts=1797150000)
    assert r.returncode != 0
    assert read_json(paths["report_path"])["ok"] is False
    assert not any(c[0] == "destroy" for c in fakezfs.load_state(str(paths["zfs_state"]))["history"])

    paths_c = _setup_vault_env(tmp_path / "corrupt_state", vault_dirs=["/data/projects"])
    paths_c["pve_state"].write_text("{corrupt", encoding="utf-8")
    rc = _run_pull(paths_c, now_ts=1797150000)
    assert rc.returncode != 0
    assert read_json(paths_c["report_path"])["ok"] is False


def test_space_threshold_pool_and_quota_stop_without_deleting_snapshots(tmp_path: Path) -> None:
    paths1 = _setup_vault_env(tmp_path / "pool_full", pool_capacity=95, pool_stop_percent=95)
    zfs1 = fakezfs.load_state(str(paths1["zfs_state"]))
    fakezfs.add_snapshot(
        zfs1, "vault/desktop-code", "code-20250101-000000", creation=1700000000, createtxg=101, holds={"vault": 1700000000}
    )
    fakezfs.save_state(str(paths1["zfs_state"]), zfs1)
    assert _run_pull(paths1, now_ts=1797150000).returncode != 0
    assert read_json(paths1["report_path"])["ok"] is False
    assert not any(c[0] == "destroy" for c in fakezfs.load_state(str(paths1["zfs_state"]))["history"])

    quota = 180 * 1024 * 1024 * 1024
    paths2 = _setup_vault_env(
        tmp_path / "quota_full", pool_capacity=30, ds_used=int(quota * 0.96), ds_quota=quota
    )
    assert _run_pull(paths2, now_ts=1797150000).returncode != 0
    assert read_json(paths2["report_path"])["ok"] is False


def test_report_caps_snapshots_at_200_and_report_ssh_failure_only_logs(tmp_path: Path) -> None:
    paths = _setup_vault_env(
        tmp_path,
        vault_dirs=["/data/projects"],
        vault_overrides={"keep_last": 250, "keep_daily_days": 30},
    )
    (paths["remote_data"] / "projects" / "a.py").write_text("ok\n", encoding="utf-8")
    now_ts = 1797150000
    zfs_st = fakezfs.load_state(str(paths["zfs_state"]))
    snap_records: dict[str, Any] = {}
    for i in range(205):
        ts = now_ts - (210 - i) * 3600
        name = f"code-{datetime.datetime.fromtimestamp(ts).strftime('%Y%m%d-%H%M%S')}"
        txg = 500 + i
        fakezfs.add_snapshot(zfs_st, "vault/desktop-code", name, creation=ts, createtxg=txg, holds={"vault": ts})
        snap_records[name] = {"name": name, "createtxg": txg, "pve_time": ts}
    fakezfs.save_state(str(paths["zfs_state"]), zfs_st)
    write_json(
        paths["pve_state"],
        {
            "last_success": now_ts - 3600,
            "last_success_start": now_ts - 3600,
            "last_normal_snapshot": None,
            "last_valid_vault_config": None,
            "snapshots": snap_records,
            "anchors": {},
            "dir_file_counts": {},
            "known_dirs": ["/data/projects"],
            "retired_dirs": [],
        },
    )

    r = _run_pull(paths, now_ts=now_ts)
    assert r.returncode == 0, r.stderr
    assert len(read_json(paths["report_path"])["snapshots"]) == 200

    r2 = _run_pull(paths, now_ts=now_ts + 25 * 60, extra_env={"TEST_REPORT_SSH_FAIL": "1"})
    assert r2.returncode == 0
    assert "report delivery" in r2.stderr.lower()


def test_p1_4_resource_limits_killpg_caps_flock_and_systemd_units(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = load_script_module(Path(CODE_VAULT_PULL_BIN), "code_vault_pull_p14")

    # 1) Service unit includes MemoryMax=1G, TasksMax=64, TimeoutStartSec=3600.
    service = (SYSTEM_DIR / "code-vault-pull.service").read_text(encoding="utf-8")
    timer = (SYSTEM_DIR / "code-vault-pull.timer").read_text(encoding="utf-8")
    assert "TimeoutStartSec=3600" in service
    assert "MemoryMax=1G" in service
    assert "TasksMax=64" in service
    assert "OnCalendar=*:0/5" in timer
    assert "Persistent=true" in timer

    # 2) Subprocess timeout kills entire process group (child + grandchild).
    pid_file = tmp_path / "grandchild.pid"
    rc, _out, _err, bound_err = mod.run_bounded(
        [
            "/usr/bin/python3",
            "-c",
            (
                "import subprocess, time, pathlib; "
                "p = subprocess.Popen(['/usr/bin/python3', '-c', 'import time; time.sleep(30)']); "
                f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid)); "
                "time.sleep(30)"
            ),
        ],
        timeout=0.6,
    )
    assert rc == -1 and bound_err is not None and "timed out" in bound_err
    if pid_file.exists():
        gc_pid = int(pid_file.read_text().strip())
        time.sleep(0.1)
        with pytest.raises(ProcessLookupError):
            os.kill(gc_pid, 0)

    # 2b) Leader exits immediately while grandchild keeps running -> full PGID MUST be reaped!
    orphan_pid_file = tmp_path / "orphan_grandchild.pid"
    rc_o, _out_o, _err_o, bound_err_o = mod.run_bounded(
        [
            "/usr/bin/python3",
            "-c",
            (
                "import subprocess, pathlib, sys; "
                "p = subprocess.Popen(['/usr/bin/python3', '-c', 'import time; time.sleep(30)']); "
                f"pathlib.Path({str(orphan_pid_file)!r}).write_text(str(p.pid)); "
                "sys.exit(0)"
            ),
        ],
        timeout=5.0,
    )
    assert rc_o == 0 and bound_err_o is None
    assert orphan_pid_file.exists()
    orphan_pid = int(orphan_pid_file.read_text().strip())
    with pytest.raises(ProcessLookupError):
        os.kill(orphan_pid, 0)

    # 3) Output cap (1MB) kills flooding child (including send_report streaming output cap!).
    rc2, out2, _err2, bound_err2 = mod.run_bounded(
        ["/usr/bin/python3", "-c", "import sys; sys.stdout.buffer.write(b'x' * (3 * 1024 * 1024))"],
        max_bytes=1024 * 1024,
        timeout=10,
    )
    assert rc2 == -1 and bound_err2 is not None and "exceeded" in bound_err2
    assert len(out2) <= 1024 * 1024

    paths_flood = _setup_vault_env(tmp_path / "report_flood", vault_dirs=["/data/projects"])
    (paths_flood["remote_data"] / "projects" / "a.py").write_text("ok\n", encoding="utf-8")
    r_flood = _run_pull(paths_flood, now_ts=1797150000, extra_env={"TEST_REPORT_FLOOD": "1"})
    # Report failure only logs warning; pull itself succeeds and bounded reader terminates 3MB flood cleanly!
    assert r_flood.returncode == 0, r_flood.stderr
    assert "exceeded" in r_flood.stderr.lower()

    # 4) setpriv drop as root + reject run_as=root.
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    _, _, _, err_root = mod.build_run_as_cmd(["rsync"], "root", "/usr/bin/setpriv", "/usr/sbin/runuser")
    assert err_root is not None
    wrapped, env, _, err_ok = mod.build_run_as_cmd(["rsync"], "nobody", "/usr/bin/setpriv", "/usr/sbin/runuser")
    assert err_ok is None and wrapped[0] == "/usr/bin/setpriv" and env["USER"] == "nobody"

    # 5) flock prevents concurrent runs.
    paths = _setup_vault_env(tmp_path / "flock_case")
    paths["pve_lock"].parent.mkdir(parents=True, exist_ok=True)
    with open(paths["pve_lock"], "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        r_lock = _run_pull(paths, now_ts=1797150000)
        assert r_lock.returncode != 0
        assert "already running" in r_lock.stderr.lower()


def test_readme_rollback_authorized_keys_script_exact_match_and_error_guards(tmp_path: Path) -> None:
    """Execute the exact `remove_marked_auth_lines` bash snippet embedded in system/README.md."""
    readme_text = (SYSTEM_DIR / "README.md").read_text(encoding="utf-8")
    begin_marker = "# BEGIN remove_marked_auth_lines"
    end_marker = "# END remove_marked_auth_lines"
    assert begin_marker in readme_text and end_marker in readme_text
    snippet = readme_text.split(begin_marker, 1)[1].split(end_marker, 1)[0]

    def run_rollback(auth_file: Path, extra_path_dir: Path | None = None) -> subprocess.CompletedProcess[str]:
        script = f"set -euo pipefail\n{snippet}\nremove_marked_auth_lines \"$1\"\n"
        env = dict(os.environ)
        if extra_path_dir is not None:
            env["PATH"] = f"{extra_path_dir}:{env.get('PATH', '')}"
        return subprocess.run(
            ["/usr/bin/bash", "-c", script, "readme_rollback", str(auth_file)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )

    # Case 1: Normal removal — exact EOL ` # snapshot-ui:code-vault` only; decoy lines & mode 0600 preserved!
    auth1 = tmp_path / "case1" / "authorized_keys"
    auth1.parent.mkdir()
    orig1 = (
        "ssh-ed25519 AAAA_KEEP_1 admin@host\n"
        'command="/usr/bin/rrsync -ro /data",from="10.0.0.5",restrict ssh-ed25519 AAAA_DEL root@pve # snapshot-ui:code-vault\n'
        "ssh-ed25519 AAAA_DECOY1 user@host # snapshot-ui:code-vault-other\n"
        "ssh-ed25519 AAAA_DECOY2 # snapshot-ui:code-vault middle\n"
    )
    auth1.write_text(orig1, encoding="utf-8")
    auth1.chmod(0o600)
    r1 = run_rollback(auth1)
    assert r1.returncode == 0, r1.stderr
    after1 = auth1.read_text(encoding="utf-8")
    assert "AAAA_DEL" not in after1
    assert "AAAA_KEEP_1" in after1
    assert "AAAA_DECOY1" in after1
    assert "AAAA_DECOY2" in after1
    assert stat.S_IMODE(auth1.stat().st_mode) == 0o600
    backups1 = list(auth1.parent.glob("authorized_keys.pre-rollback.*"))
    assert len(backups1) == 1
    assert backups1[0].read_text(encoding="utf-8") == orig1

    # Case 2: No matching line (`grep` rc=1) -> succeeds cleanly, file untouched!
    auth2 = tmp_path / "case2" / "authorized_keys"
    auth2.parent.mkdir()
    orig2 = "ssh-ed25519 AAAA_KEEP_ONLY admin@host\n"
    auth2.write_text(orig2, encoding="utf-8")
    r2 = run_rollback(auth2)
    assert r2.returncode == 0, r2.stderr
    assert auth2.read_text(encoding="utf-8") == orig2

    # Case 3: File containing ONLY the marked line (would result in empty file) -> refused, original untouched!
    auth3 = tmp_path / "case3" / "authorized_keys"
    auth3.parent.mkdir()
    orig3 = 'command="/usr/bin/rrsync -ro /data" ssh-ed25519 AAAA_ONLY root@pve # snapshot-ui:code-vault\n'
    auth3.write_text(orig3, encoding="utf-8")
    r3 = run_rollback(auth3)
    assert r3.returncode != 0
    assert auth3.read_text(encoding="utf-8") == orig3

    # Case 4: `grep` returns rc=2 (real error) -> stops immediately, refuses mv, original untouched!
    auth4 = tmp_path / "case4" / "authorized_keys"
    auth4.parent.mkdir()
    auth4.write_text(orig1, encoding="utf-8")
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    fake_grep = fake_bin / "grep"
    fake_grep.write_text("#!/usr/bin/bash\necho 'simulated grep I/O error' >&2\nexit 2\n", encoding="utf-8")
    fake_grep.chmod(0o755)
    r4 = run_rollback(auth4, extra_path_dir=fake_bin)
    assert r4.returncode != 0
    assert auth4.read_text(encoding="utf-8") == orig1
