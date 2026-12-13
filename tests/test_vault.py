"""Tests for system/zfs-vault-report, system/code-vault-pull (with real rsync + rrsync -ro), and units."""

from __future__ import annotations

import datetime
import fcntl
import getpass
import json
import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest

import fakezfs
from conftest import (
    CODE_VAULT_PULL_BIN,
    FAKEZFS_BIN,
    FAKEZPOOL_BIN,
    FAKELOGGER_BIN,
    REPORT_BIN,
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
    """Create a local ssh wrapper routing root@ -> real /usr/bin/rrsync -ro and zfsbackup@ -> zfs-vault-report."""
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

if target.startswith("zfsbackup@"):
    if os.environ.get("TEST_REPORT_SSH_FAIL") == "1":
        print("fake-ssh: simulated report ssh failure", file=sys.stderr)
        sys.exit(255)
    env = dict(os.environ)
    env["ZFS_VAULT_REPORT"] = os.environ["TEST_REPORT_PATH"]
    env["FAKELOGGER_LOG"] = os.environ["TEST_REPORT_LOG"]
    if remote_args:
        env["SSH_ORIGINAL_COMMAND"] = " ".join(remote_args)
    else:
        env.pop("SSH_ORIGINAL_COMMAND", None)
    rc = subprocess.run([os.environ["TEST_REPORT_BIN"]], env=env, check=False).returncode
    sys.exit(rc)

if os.environ.get("TEST_PULL_SSH_FAIL") == "1":
    print("fake-ssh: simulated pull ssh failure", file=sys.stderr)
    sys.exit(255)

env = dict(os.environ)
env["SSH_ORIGINAL_COMMAND"] = " ".join(remote_args)
rc = subprocess.run(["/usr/bin/rrsync", "-ro", os.environ["TEST_REMOTE_ROOT"]], env=env, check=False).returncode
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
    floor_days: int = 7,
    pool_stop_percent: int = 95,
    max_delete_ratio: float = 0.2,
    write_remote_config: bool = True,
    vault_overrides: dict[str, Any] | None = None,
) -> dict[str, Path]:
    remote_root = tmp_path / "remote_root"
    remote_root.mkdir(parents=True, exist_ok=True)
    dirs = vault_dirs if vault_dirs is not None else ["/data/projects"]
    for d in dirs:
        (remote_root / d.lstrip("/")).mkdir(parents=True, exist_ok=True)

    remote_cfg_file = remote_root / "etc" / "zfs-autosnap" / "config.json"
    if write_remote_config:
        vault_section = dict(DEFAULT_VAULT_CFG)
        vault_section["dirs"] = list(dirs)
        if vault_overrides:
            vault_section.update(vault_overrides)
        write_json(
            remote_cfg_file,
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
    fakezfs.add_dataset(zfs_state, "vault", mountpoint="none", mounted="no", canmount="off")
    fakezfs.add_dataset(
        zfs_state,
        "vault/desktop-code",
        mountpoint=str(mountpoint),
        mounted="yes",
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
            "floor_days": floor_days,
            "rsync_timeout": 60,
            "max_delete_ratio": max_delete_ratio,
            "pool_stop_percent": pool_stop_percent,
        },
    )

    ssh_wrapper = _create_ssh_wrapper(tmp_path / "fake_ssh.py")

    return {
        "remote_root": remote_root,
        "remote_cfg": remote_cfg_file,
        "mountpoint": mountpoint,
        "zfs_state": zfs_state_path,
        "pve_cfg": pve_cfg_path,
        "pve_state": tmp_path / "pve_state.json",
        "pve_lock": tmp_path / "pve_pull.lock",
        "pve_log": tmp_path / "pve_logger.jsonl",
        "report_path": tmp_path / "desktop_vault" / "vault.json",
        "report_log": tmp_path / "report_logger.jsonl",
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
            "TEST_REMOTE_ROOT": str(paths["remote_root"]),
            "TEST_REPORT_BIN": REPORT_BIN,
            "TEST_REPORT_PATH": str(paths["report_path"]),
            "TEST_REPORT_LOG": str(paths["report_log"]),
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


def test_zfs_vault_report_accepts_valid_and_rejects_bad(tmp_path: Path) -> None:
    report_path = tmp_path / "vault" / "vault.json"
    log_path = tmp_path / "report.log"

    def run_rep(data: bytes, orig_cmd: str | None = None) -> subprocess.CompletedProcess[bytes]:
        extra = {
            "ZFS_VAULT_REPORT": str(report_path),
            "FAKELOGGER_LOG": str(log_path),
        }
        if orig_cmd is not None:
            extra["SSH_ORIGINAL_COMMAND"] = orig_cmd
        return subprocess.run(
            [REPORT_BIN],
            input=data,
            env=base_env(extra),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )

    good = {"ok": True, "pool_percent": 15, "snapshots": []}
    r_ok = run_rep(json.dumps(good).encode("utf-8"))
    assert r_ok.returncode == 0, r_ok.stderr.decode()
    assert read_json(report_path) == good
    assert stat.S_IMODE(report_path.stat().st_mode) == 0o644

    # Oversize (> 256KB) rejected with exit 2 and does not overwrite existing report.
    oversize = b'{"x":"' + b"a" * (256 * 1024 + 10) + b'"}'
    assert run_rep(oversize).returncode == 2
    assert read_json(report_path) == good

    # Empty, invalid JSON, non-object JSON, disallowed SSH_ORIGINAL_COMMAND all exit 2.
    for bad_payload in (b"", b"{bad", b"[1,2]", b'"str"', b"123", b"null"):
        assert run_rep(bad_payload).returncode == 2
    assert run_rep(b'{"ok":true}', orig_cmd="rm -rf /").returncode == 2

    logs = read_logger_lines(log_path)
    assert len(logs) >= 8
    assert all("zfs-vault-report" in line for line in logs)


def test_sync_gitignore_vendor_build_env_excludes_and_symlinks(tmp_path: Path) -> None:
    paths = _setup_vault_env(tmp_path, vault_dirs=["/data/projects"])
    proj = paths["remote_root"] / "data" / "projects" / "myrepo"
    (proj / "vendor").mkdir(parents=True)
    (proj / "build").mkdir(parents=True)
    (proj / "dist").mkdir(parents=True)
    (proj / ".pp" / "tmp").mkdir(parents=True)
    (proj / "node_modules" / "pkg").mkdir(parents=True)
    (proj / ".venv" / "bin").mkdir(parents=True)
    (proj / ".venv-dev" / "bin").mkdir(parents=True)

    # .gitignore ignores *.log, dist/, and .env* — does NOT ignore committed vendor/ or build/.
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
    # Kept files: code, committed vendor/ & build/, .gitignore, .env & .env.local
    assert (dst_proj / "app.py").read_text(encoding="utf-8") == "print('ok')\n"
    assert (dst_proj / "vendor" / "lib.go").exists()
    assert (dst_proj / "build" / "Makefile").exists()
    assert (dst_proj / ".env").read_text(encoding="utf-8") == "API_KEY=keep\n"
    assert (dst_proj / ".env.local").read_text(encoding="utf-8") == "LOCAL=keep\n"

    # Excluded by .gitignore or default excludes:
    assert not (dst_proj / "debug.log").exists()
    assert not (dst_proj / "dist").exists()
    assert not (dst_proj / ".pp" / "tmp").exists()
    assert not (dst_proj / "node_modules").exists()
    assert not (dst_proj / ".venv").exists()
    assert not (dst_proj / ".venv-dev").exists()

    # Symlink preserved as symlink, NOT dereferenced!
    lnk = dst_proj / "escape_link"
    assert lnk.is_symlink()
    assert os.readlink(lnk) == "/etc/hostname"

    # ZFS snapshot created and held with 'vault' tag.
    zfs_st = fakezfs.load_state(str(paths["zfs_state"]))
    snaps = zfs_st["datasets"]["vault/desktop-code"]["snapshots"]
    assert len(snaps) == 1
    assert snaps[0]["name"].startswith("code-")
    assert "vault" in snaps[0]["holds"]

    # Report written to desktop vault.json with all required sections.
    rep = read_json(paths["report_path"])
    assert rep["ok"] is True
    assert rep["started_at"] and rep["finished_at"]
    assert rep["dataset"] == "vault/desktop-code"
    assert rep["dataset_used"] == 10 * 1024 * 1024
    assert rep["dataset_quota"] == 180 * 1024 * 1024 * 1024
    assert rep["pool_percent"] == 20
    assert rep["dirs"]["/data/projects"]["rsync_rc"] == 0
    assert rep["dirs"]["/data/projects"]["files"] > 0
    assert rep["dirs"]["/data/projects"]["bytes_transferred"] > 0
    assert len(rep["snapshots"]) == 1
    assert rep["snapshots"][0]["name"] == snaps[0]["name"]
    assert rep["snapshots"][0]["pve_time"] == now_ts
    assert rep["effective_config"]["floor_days"] == 7
    assert rep["effective_config"]["effective_daily_days"] == 7
    assert rep["warnings"] == []
    assert rep["errors"] == []
    assert rep["retired"] == []


def test_max_delete_triggers_warning_keeps_old_files_and_still_snapshots(tmp_path: Path) -> None:
    paths = _setup_vault_env(tmp_path, vault_dirs=["/data/projects"])
    src_dir = paths["remote_root"] / "data" / "projects"

    # Create 1100 files so deleting all of them exceeds the 1000-file --max-delete floor.
    for i in range(1100):
        (src_dir / f"f_{i:04d}.txt").write_text("x", encoding="utf-8")

    t1 = 1797150000
    r1 = _run_pull(paths, now_ts=t1)
    assert r1.returncode == 0, r1.stderr
    dst_dir = paths["mountpoint"] / "data" / "projects"
    assert len(list(dst_dir.glob("f_*.txt"))) == 1100

    # Simulate AI mass-deleting all 1100 files on source!
    for f in src_dir.glob("f_*.txt"):
        f.unlink()

    t2 = t1 + 25 * 60
    r2 = _run_pull(paths, now_ts=t2)
    assert r2.returncode == 0, r2.stderr

    # Mirror must retain remaining files (rsync stopped at --max-delete=1000 and exited 25!).
    remaining_files = list(dst_dir.glob("f_*.txt"))
    assert len(remaining_files) >= 100

    rep = read_json(paths["report_path"])
    assert rep["ok"] is True
    assert rep["dirs"]["/data/projects"]["rsync_rc"] == 25
    assert any("疑似大规模删除，已暂停镜像删除" in w for w in rep["warnings"])

    # Snapshot was STILL taken on round 2!
    zfs_st = fakezfs.load_state(str(paths["zfs_state"]))
    assert len(zfs_st["datasets"]["vault/desktop-code"]["snapshots"]) == 2


def test_remote_config_invalid_or_missing_fallback_and_no_cache_error(tmp_path: Path) -> None:
    # Case 1: Missing remote config and NO cached config -> fails with ok=false.
    paths = _setup_vault_env(tmp_path, write_remote_config=False)
    r_fail = _run_pull(paths, now_ts=1797150000)
    assert r_fail.returncode != 0
    rep_fail = read_json(paths["report_path"])
    assert rep_fail["ok"] is False
    assert rep_fail["errors"]

    # Case 2: Valid config succeeds and populates PVE cached config.
    paths2 = _setup_vault_env(tmp_path / "case2", vault_dirs=["/data/projects"])
    (paths2["remote_root"] / "data" / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    t1 = 1797150000
    assert _run_pull(paths2, now_ts=t1).returncode == 0

    # Case 3: Remote config corrupted with illegal exclude patterns -> falls back with warning!
    for bad_cfg in (
        {"vault": {**DEFAULT_VAULT_CFG, "dirs": ["/data/projects"], "exclude": [". /etc/passwd"]}},
        {"vault": {**DEFAULT_VAULT_CFG, "dirs": ["/data/projects"], "exclude": ["+ .env"]}},
        {"vault": {**DEFAULT_VAULT_CFG, "dirs": ["/data/projects"], "exclude": ["../escape"]}},
        {"vault": {**DEFAULT_VAULT_CFG, "dirs": ["/"]}},
    ):
        t1 += 25 * 60
        write_json(paths2["remote_cfg"], bad_cfg)
        r_fb = _run_pull(paths2, now_ts=t1)
        assert r_fb.returncode == 0, r_fb.stderr
        rep = read_json(paths2["report_path"])
        assert rep["ok"] is True
        assert rep["effective_config"]["using_fallback_config"] is True
        assert any("last valid cached config" in w for w in rep["warnings"])

    # Case 4: Remote config oversized (> 256KB) -> rejected by --max-size, falls back with warning!
    t1 += 25 * 60
    paths2["remote_cfg"].write_text('{"pad":"' + "a" * (300 * 1024) + '"}', encoding="utf-8")
    r_big = _run_pull(paths2, now_ts=t1)
    assert r_big.returncode == 0, r_big.stderr
    assert read_json(paths2["report_path"])["effective_config"]["using_fallback_config"] is True


def test_schedule_gate_skips_quietly_until_every_minutes(tmp_path: Path) -> None:
    paths = _setup_vault_env(tmp_path, vault_dirs=["/data/projects"])
    (paths["remote_root"] / "data" / "projects" / "a.py").write_text("v1\n", encoding="utf-8")

    t1 = 1797150000
    assert _run_pull(paths, now_ts=t1).returncode == 0
    paths["report_path"].unlink()

    # 10 minutes later (< every_minutes=20): exits 0 quietly without syncing or reporting!
    r_skip = _run_pull(paths, now_ts=t1 + 10 * 60)
    assert r_skip.returncode == 0
    assert not paths["report_path"].exists()
    assert len(fakezfs.load_state(str(paths["zfs_state"]))["datasets"]["vault/desktop-code"]["snapshots"]) == 1

    # 20 minutes later: runs and takes 2nd snapshot!
    r_due = _run_pull(paths, now_ts=t1 + 20 * 60)
    assert r_due.returncode == 0, r_due.stderr
    assert paths["report_path"].exists()
    assert len(fakezfs.load_state(str(paths["zfs_state"]))["datasets"]["vault/desktop-code"]["snapshots"]) == 2


def test_cleanup_by_createtxg_local_time_floor_days_keep_newest_and_retired_dir(tmp_path: Path) -> None:
    # Configure floor_days=10 while desktop requests keep_daily_days=7 -> floor 10 days wins!
    paths = _setup_vault_env(
        tmp_path,
        vault_dirs=["/data/projects"],
        floor_days=10,
        vault_overrides={"keep_last": 2, "keep_daily_days": 7},
    )
    (paths["remote_root"] / "data" / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    # Simulate previously synced directory /data/old_code now removed from config -> retired!
    retired_mirror = paths["mountpoint"] / "data" / "old_code"
    retired_mirror.mkdir(parents=True)
    (retired_mirror / "legacy.py").write_text("keep me\n", encoding="utf-8")

    # Anchor now at 2026-12-12 18:00 local time.
    now_dt = datetime.datetime(2026, 12, 12, 18, 0, 0)
    now_ts = int(now_dt.timestamp())

    def ts_at(y: int, m: int, d: int, h: int, mn: int = 0) -> int:
        return int(datetime.datetime(y, m, d, h, mn, 0).timestamp())

    # Pre-seed snapshots with monotonic createtxg AND exact PVE local records:
    seeded = [
        # 15 days ago (> floor_days=10): DELETE
        ("code-20261127-100000", 101, ts_at(2026, 11, 27, 10)),
        # 8 days ago (Dec 4: > keep_daily_days=7, <= floor_days=10 -> floor_days PROTECTS latest of Dec 4!)
        ("code-20261204-090000", 102, ts_at(2026, 12, 4, 9)),   # earlier on Dec 4 -> DELETE
        ("code-20261204-210000", 103, ts_at(2026, 12, 4, 21)),  # LATEST on Dec 4 -> KEEP (floor_days!)
        # 2 days ago (Dec 10: within 7d -> KEEP latest of Dec 10 only)
        ("code-20261210-080000", 104, ts_at(2026, 12, 10, 8)),  # earlier on Dec 10 -> DELETE
        ("code-20261210-200000", 105, ts_at(2026, 12, 10, 20)), # LATEST on Dec 10 -> KEEP
        # Today (Dec 12): earlier morning snap -> DELETE (since today has T_mid + T_new as keep_last=2!)
        ("code-20261212-080000", 106, ts_at(2026, 12, 12, 8)),  # DELETE
        ("code-20261212-160000", 107, ts_at(2026, 12, 12, 16)), # KEEP (2nd latest in keep_last=2)
    ]

    zfs_st = fakezfs.load_state(str(paths["zfs_state"]))
    snap_records: dict[str, Any] = {}
    for name, txg, pve_t in seeded:
        # Deliberately set ZFS 'creation' to garbage/skewed value to prove cleanup uses PVE local pve_time!
        fakezfs.add_snapshot(
            zfs_st,
            "vault/desktop-code",
            name,
            creation=1000000,
            createtxg=txg,
            holds={"vault": pve_t},
        )
        snap_records[name] = {
            "name": name,
            "createtxg": txg,
            "pve_time": pve_t,
            "pve_time_iso": datetime.datetime.fromtimestamp(pve_t, datetime.timezone.utc).isoformat(),
        }
    # Non-@code- snapshot must NEVER be touched!
    fakezfs.add_snapshot(zfs_st, "vault/desktop-code", "manual-save", creation=100, createtxg=50)
    fakezfs.save_state(str(paths["zfs_state"]), zfs_st)

    write_json(
        paths["pve_state"],
        {
            "last_success": ts_at(2026, 12, 12, 16),
            "last_success_start": ts_at(2026, 12, 12, 16),
            "last_valid_vault_config": None,
            "snapshots": snap_records,
            "known_dirs": ["/data/projects", "/data/old_code"],
        },
    )

    res = _run_pull(paths, now_ts=now_ts)
    assert res.returncode == 0, res.stderr

    new_name = f"code-{now_dt.strftime('%Y%m%d-%H%M%S')}"
    zfs_after = fakezfs.load_state(str(paths["zfs_state"]))
    remaining = {s["name"] for s in zfs_after["datasets"]["vault/desktop-code"]["snapshots"]}
    assert remaining == {
        "manual-save",
        "code-20261204-210000",  # kept by floor_days=10!
        "code-20261210-200000",  # latest of Dec 10
        "code-20261212-160000",  # kept by keep_last=2
        new_name,                # newest
    }

    # Verify release vault occurred BEFORE destroy for every deleted snapshot.
    hist = zfs_after["history"]
    destroyed = [cmd[1] for cmd in hist if cmd[0] == "destroy"]
    assert len(destroyed) == 4
    for snap_full in destroyed:
        assert hist.index(["release", "vault", snap_full]) < hist.index(["destroy", snap_full])

    # Retired dir subtree preserved untouched and reported in retired[]!
    assert (retired_mirror / "legacy.py").read_text(encoding="utf-8") == "keep me\n"
    rep = read_json(paths["report_path"])
    assert rep["retired"] == ["/data/old_code"]
    assert rep["effective_config"]["floor_days"] == 10
    assert rep["effective_config"]["effective_daily_days"] == 10


def test_state_mismatch_or_missing_forbids_auto_deletion(tmp_path: Path) -> None:
    # Case A: ZFS has snapshots not present in PVE state.json (e.g. state file deleted).
    paths = _setup_vault_env(tmp_path / "missing_state", vault_dirs=["/data/projects"])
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
    rep = read_json(paths["report_path"])
    assert rep["ok"] is False
    assert any("does not match" in e.lower() for e in rep["errors"])
    # All 5 old snapshots + 1 newly created = 6 -> ZERO deleted!
    zfs_after = fakezfs.load_state(str(paths["zfs_state"]))
    assert len(zfs_after["datasets"]["vault/desktop-code"]["snapshots"]) == 6
    assert not any(c[0] == "destroy" for c in zfs_after["history"])

    # Case B: state.json has wrong createtxg for an existing snapshot.
    paths_b = _setup_vault_env(tmp_path / "txg_mismatch", vault_dirs=["/data/projects"])
    zfs_b = fakezfs.load_state(str(paths_b["zfs_state"]))
    fakezfs.add_snapshot(
        zfs_b,
        "vault/desktop-code",
        "code-20250101-000000",
        creation=1700000000,
        createtxg=300,
        holds={"vault": 1700000000},
    )
    fakezfs.save_state(str(paths_b["zfs_state"]), zfs_b)
    write_json(
        paths_b["pve_state"],
        {
            "last_success": 1700000000,
            "last_success_start": 1700000000,
            "last_valid_vault_config": None,
            "snapshots": {
                "code-20250101-000000": {
                    "name": "code-20250101-000000",
                    "createtxg": 999,  # WRONG TXG!
                    "pve_time": 1700000000,
                }
            },
            "known_dirs": ["/data/projects"],
        },
    )
    rb = _run_pull(paths_b, now_ts=1797150000)
    assert rb.returncode != 0
    assert read_json(paths_b["report_path"])["ok"] is False
    assert not any(c[0] == "destroy" for c in fakezfs.load_state(str(paths_b["zfs_state"]))["history"])


def test_space_threshold_stops_without_deleting_snapshots(tmp_path: Path) -> None:
    # Case 1: Pool capacity >= 95%
    paths1 = _setup_vault_env(tmp_path / "pool_full", pool_capacity=95, pool_stop_percent=95)
    zfs1 = fakezfs.load_state(str(paths1["zfs_state"]))
    fakezfs.add_snapshot(
        zfs1, "vault/desktop-code", "code-20250101-000000", creation=1700000000, createtxg=101, holds={"vault": 1700000000}
    )
    fakezfs.save_state(str(paths1["zfs_state"]), zfs1)

    r1 = _run_pull(paths1, now_ts=1797150000)
    assert r1.returncode != 0
    rep1 = read_json(paths1["report_path"])
    assert rep1["ok"] is False
    assert any("95%" in e for e in rep1["errors"])
    assert not any(c[0] == "destroy" for c in fakezfs.load_state(str(paths1["zfs_state"]))["history"])

    # Case 2: Dataset used/quota >= 95% (pool itself only 30% full)
    quota = 180 * 1024 * 1024 * 1024
    used = int(quota * 0.96)
    paths2 = _setup_vault_env(
        tmp_path / "quota_full", pool_capacity=30, ds_used=used, ds_quota=quota, pool_stop_percent=95
    )
    r2 = _run_pull(paths2, now_ts=1797150000)
    assert r2.returncode != 0
    rep2 = read_json(paths2["report_path"])
    assert rep2["ok"] is False
    assert any("quota" in e.lower() or "usage" in e.lower() for e in rep2["errors"])
    assert not any(c[0] == "destroy" for c in fakezfs.load_state(str(paths2["zfs_state"]))["history"])


def test_report_caps_snapshots_at_200_and_report_ssh_failure_only_logs(tmp_path: Path) -> None:
    paths = _setup_vault_env(
        tmp_path,
        vault_dirs=["/data/projects"],
        vault_overrides={"keep_last": 250, "keep_daily_days": 30},
    )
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
            "last_valid_vault_config": None,
            "snapshots": snap_records,
            "known_dirs": ["/data/projects"],
        },
    )

    r = _run_pull(paths, now_ts=now_ts)
    assert r.returncode == 0, r.stderr
    rep = read_json(paths["report_path"])
    assert len(rep["snapshots"]) == 200

    # If report SSH fails during an otherwise healthy run, only log warning and exit 0.
    r2 = _run_pull(paths, now_ts=now_ts + 25 * 60, extra_env={"TEST_REPORT_SSH_FAIL": "1"})
    assert r2.returncode == 0
    assert "report delivery" in r2.stderr.lower()


def test_flock_prevents_concurrent_runs(tmp_path: Path) -> None:
    paths = _setup_vault_env(tmp_path)
    paths["pve_lock"].parent.mkdir(parents=True, exist_ok=True)
    with open(paths["pve_lock"], "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        r = _run_pull(paths, now_ts=1797150000)
        assert r.returncode != 0
        assert "already running" in r.stderr.lower()
        assert not paths["report_path"].exists()


def test_build_run_as_cmd_as_root_and_systemd_units(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = load_script_module(Path(CODE_VAULT_PULL_BIN), "code_vault_pull_mod")
    monkeypatch.setattr(os, "geteuid", lambda: 0)

    # Refuses run_as="root" when running as root.
    _, _, _, err_root = mod.build_run_as_cmd(["rsync"], "root", "/usr/bin/setpriv", "/usr/sbin/runuser")
    assert err_root is not None and "root" in err_root.lower()

    # Drops privileges to non-root user (e.g. 'nobody') via setpriv and updates HOME.
    wrapped, env, pw, err = mod.build_run_as_cmd(
        ["rsync", "-rlptD"], "nobody", "/usr/bin/setpriv", "/usr/sbin/runuser"
    )
    assert err is None and pw is not None
    assert wrapped[0] == "/usr/bin/setpriv"
    assert f"--reuid={pw.pw_uid}" in wrapped
    assert f"--regid={pw.pw_gid}" in wrapped
    assert "--init-groups" in wrapped
    assert wrapped[-2:] == ["rsync", "-rlptD"]
    assert env["HOME"] == pw.pw_dir
    assert env["USER"] == "nobody"

    # Systemd units check.
    service = (SYSTEM_DIR / "code-vault-pull.service").read_text(encoding="utf-8")
    timer = (SYSTEM_DIR / "code-vault-pull.timer").read_text(encoding="utf-8")
    assert "TimeoutStartSec=3600" in service
    assert "ExecStart=/usr/local/sbin/code-vault-pull" in service
    assert "OnCalendar=*:0/5" in timer
    assert "Persistent=true" in timer
    assert "Unit=code-vault-pull.service" in timer


def test_corrupt_state_and_source_rsync_failure_report_ok_false(tmp_path: Path) -> None:
    # Case 1: Corrupt PVE state.json -> forbids all deletion, reports ok=False, exits non-zero.
    paths = _setup_vault_env(tmp_path / "corrupt", vault_dirs=["/data/projects"])
    zfs_st = fakezfs.load_state(str(paths["zfs_state"]))
    fakezfs.add_snapshot(
        zfs_st,
        "vault/desktop-code",
        "code-20250101-000000",
        creation=1700000000,
        createtxg=101,
        holds={"vault": 1700000000},
    )
    fakezfs.save_state(str(paths["zfs_state"]), zfs_st)
    paths["pve_state"].write_text("{corrupt json", encoding="utf-8")

    r = _run_pull(paths, now_ts=1797150000)
    assert r.returncode != 0
    rep = read_json(paths["report_path"])
    assert rep["ok"] is False
    assert any("corrupt" in e.lower() for e in rep["errors"])
    assert not any(c[0] == "destroy" for c in fakezfs.load_state(str(paths["zfs_state"]))["history"])

    # Case 2: Source rsync failure (non-existent dir on source -> rc=23) -> no snapshot, ok=False!
    paths2 = _setup_vault_env(tmp_path / "missing_src", vault_dirs=["/data/missing_dir"])
    shutil_rm = paths2["remote_root"] / "data" / "missing_dir"
    shutil_rm.rmdir()
    r2 = _run_pull(paths2, now_ts=1797150000)
    assert r2.returncode != 0
    rep2 = read_json(paths2["report_path"])
    assert rep2["ok"] is False
    assert rep2["dirs"]["/data/missing_dir"]["rsync_rc"] != 0
    assert fakezfs.load_state(str(paths2["zfs_state"]))["datasets"]["vault/desktop-code"]["snapshots"] == []


def test_cleanup_never_deletes_newest_even_when_all_ancient_and_output_cap(tmp_path: Path) -> None:
    mod = load_script_module(Path(CODE_VAULT_PULL_BIN), "code_vault_pull_mod_cap")

    # Test select_snapshots_to_keep directly when ALL snapshots are 500 days old.
    now_ts = 1797150000
    ordered = [
        {"name": "code-20250101-000000", "createtxg": 100, "pve_time": now_ts - 600 * 86400},
        {"name": "code-20250201-000000", "createtxg": 101, "pve_time": now_ts - 500 * 86400},
    ]
    kept = mod.select_snapshots_to_keep(ordered, now_ts=now_ts, keep_last=0, effective_daily_days=7)
    assert kept == {"code-20250201-000000"}

    # Test 1MB subprocess output cap terminates flooding child cleanly.
    rc, out, _err, bound_err = mod.run_bounded(
        ["/usr/bin/python3", "-c", "import sys; sys.stdout.buffer.write(b'x' * (3 * 1024 * 1024))"],
        max_bytes=1024 * 1024,
        timeout=10,
    )
    assert rc == -1
    assert bound_err is not None and "exceeded" in bound_err
    assert len(out) <= 1024 * 1024

