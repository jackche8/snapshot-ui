"""Tests for system/zfs-vault-agent, system/code-vault-pull (real rsync + real rrsync -ro /data), and units."""

from __future__ import annotations

import datetime
import fcntl
import getpass
import json
import os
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
    "dir_excludes": {},
    "keep_env": True,
    "respect_gitignore": True,
    "every_minutes": 20,
    "keep_all_days": 7,
    "keep_daily_days": 30,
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
    env["ZFS_VAULT_REQUEST_FILE"] = os.environ["TEST_REQUEST_FILE"]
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
    keep_all_days: int = 7,
    keep_daily_days_floor: int = 30,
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
        vault_section["dir_excludes"] = {}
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
            "keep_all_days": keep_all_days,
            "keep_daily_days_floor": keep_daily_days_floor,
            "delete_alert_min": delete_alert_min,
            "delete_alert_ratio": delete_alert_ratio,
            "rsync_timeout": 60,
            "max_delete_ratio": max_delete_ratio,
            "pool_stop_percent": pool_stop_percent,
        },
    )

    ssh_wrapper = _create_ssh_wrapper(tmp_path / "fake_ssh.py")
    req_dir = tmp_path / "vault_request"
    req_dir.mkdir(parents=True, exist_ok=True)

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
        "request_file": req_dir / "request",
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
            "TEST_REQUEST_FILE": str(paths["request_file"]),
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


def test_zfs_vault_agent_config_report_nonce_and_rejections(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    report_path = tmp_path / "vault" / "vault.json"
    request_file = tmp_path / "vault-request" / "request"
    request_file.parent.mkdir(parents=True)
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
            "ZFS_VAULT_REQUEST_FILE": str(request_file),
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

    # 1) `config` outputs validated vault JSON <= 64KB with request_nonce=null when missing.
    r_cfg = run_agent("config")
    assert r_cfg.returncode == 0, r_cfg.stderr.decode()
    assert len(r_cfg.stdout) <= 64 * 1024
    out_cfg = json.loads(r_cfg.stdout.decode())
    assert out_cfg["request_nonce"] is None
    assert {k: v for k, v in out_cfg.items() if k != "request_nonce"} == DEFAULT_VAULT_CFG

    # Valid nonce returned cleanly; oversized/illegal/symlink nonce treated as null!
    request_file.write_text("nonce-20261212-xyz\n", encoding="utf-8")
    assert json.loads(run_agent("config").stdout.decode())["request_nonce"] == "nonce-20261212-xyz"

    for bad_nonce in ("a" * 65, "has space", "line1\nline2", "bad;cmd", ""):
        request_file.write_text(bad_nonce, encoding="utf-8")
        assert json.loads(run_agent("config").stdout.decode())["request_nonce"] is None

    request_file.unlink()
    sym_target = tmp_path / "secret.txt"
    sym_target.write_text("validnonce", encoding="utf-8")
    request_file.symlink_to(sym_target)
    assert json.loads(run_agent("config").stdout.decode())["request_nonce"] is None
    request_file.unlink()

    # Invalid vault configs rejected by `config` (same validator as admin/PVE).
    for bad_vault in (
        {**DEFAULT_VAULT_CFG, "dirs": ["/etc"]},
        {**DEFAULT_VAULT_CFG, "dirs": ["/data/a", "/data/a/b"]},
        {**DEFAULT_VAULT_CFG, "dirs": ["/data/projects/"]},
        {**DEFAULT_VAULT_CFG, "keep_all_days": 6},
        {**DEFAULT_VAULT_CFG, "keep_all_days": 40, "keep_daily_days": 30},
        {**DEFAULT_VAULT_CFG, "keep_last": 2},
        {**DEFAULT_VAULT_CFG, "dir_excludes": {"/data/not_configured": ["foo/"]}},
    ):
        write_json(cfg_path, {"vault": bad_vault})
        assert run_agent("config").returncode != 0

    # 2) `report` accepts valid JSON object <= 256KB atomically with 0644.
    good = {"ok": True, "pool_percent": 15, "snapshots": []}
    r_rep = run_agent("report", json.dumps(good).encode("utf-8"))
    assert r_rep.returncode == 0, r_rep.stderr.decode()
    assert read_json(report_path) == good
    assert stat.S_IMODE(report_path.stat().st_mode) == 0o644

    # Oversize (> 256KB), empty, invalid JSON, non-object, NaN, over-deep rejected with rc=2!
    oversize = b'{"x":"' + b"a" * (256 * 1024 + 10) + b'"}'
    deep = ('{"a":' * 25 + "1" + "}" * 25).encode("utf-8")
    for bad_payload in (oversize, b"", b"{bad", b"[1,2]", b'"str"', b"123", b"null", b'{"x": NaN}', deep):
        assert run_agent("report", bad_payload).returncode == 2
    assert read_json(report_path) == good

    # 3) Any disallowed SSH_ORIGINAL_COMMAND exits 2 and logs!
    for bad_cmd in (None, "", "id", "config extra", "report extra", "send rpool/DATA x"):
        assert run_agent(bad_cmd).returncode == 2

    logs = read_logger_lines(log_path)
    assert len(logs) >= 15
    assert all("zfs-vault-agent" in line for line in logs)


def test_sync_gitignore_vendor_build_env_dir_excludes_and_symlinks(tmp_path: Path) -> None:
    """Real rsync + rrsync: verify .gitignore, anchored & unanchored dir_excludes, and .env inside excluded dirs."""
    paths = _setup_vault_env(
        tmp_path,
        vault_dirs=["/data/projects"],
        vault_overrides={
            "dir_excludes": {
                "/data/projects": [
                    "/data/",        # anchored to /data/projects root only!
                    "scratch/",      # unanchored: excludes at root AND nested subdirs!
                ]
            }
        },
    )
    proj_root = paths["remote_data"] / "projects"
    proj = proj_root / "myrepo"
    (proj / "vendor").mkdir(parents=True)
    (proj / "build").mkdir(parents=True)
    (proj / "dist").mkdir(parents=True)
    (proj / ".pp" / "tmp").mkdir(parents=True)
    (proj / "node_modules" / "pkg").mkdir(parents=True)
    (proj / ".venv" / "bin").mkdir(parents=True)
    (proj / ".venv-dev" / "bin").mkdir(parents=True)
    # Anchored `/data/` at root vs nested `myrepo/data/` (nested MUST be kept!).
    (proj_root / "data").mkdir(parents=True)
    (proj / "data").mkdir(parents=True)
    # Unanchored `scratch/` at root AND nested (BOTH MUST be excluded, including `.env` inside!).
    (proj_root / "scratch").mkdir(parents=True)
    (proj / "scratch").mkdir(parents=True)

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
    (proj / "node_modules" / ".env").write_text("EXCLUDED_NM_ENV=1\n", encoding="utf-8")
    (proj / ".venv" / "bin" / "python").write_text("excluded\n", encoding="utf-8")
    (proj / ".venv-dev" / "bin" / "python").write_text("excluded\n", encoding="utf-8")
    (proj / "escape_link").symlink_to("/etc/hostname")

    # Root anchored `/data/` + `.env` inside it -> MUST be excluded (including `.env`!).
    (proj_root / "data" / "huge.bin").write_text("excluded_root_data\n", encoding="utf-8")
    (proj_root / "data" / ".env").write_text("EXCLUDED_DATA_ENV=1\n", encoding="utf-8")
    # Nested `myrepo/data/` -> NOT matched by anchored `/data/`, MUST be KEPT!
    (proj / "data" / "fixture.json").write_text('{"keep": true}\n', encoding="utf-8")
    # Unanchored `scratch/` at root and nested + `.env` inside -> BOTH excluded (including `.env`!).
    (proj_root / "scratch" / "a.txt").write_text("no\n", encoding="utf-8")
    (proj_root / "scratch" / ".env").write_text("NO_ENV=1\n", encoding="utf-8")
    (proj / "scratch" / "b.txt").write_text("no\n", encoding="utf-8")
    (proj / "scratch" / ".env").write_text("NO_ENV=2\n", encoding="utf-8")

    now_ts = 1797150000
    res = _run_pull(paths, now_ts=now_ts)
    assert res.returncode == 0, res.stderr

    dst_root = paths["mountpoint"] / "data" / "projects"
    dst_proj = dst_root / "myrepo"
    assert (dst_proj / "app.py").read_text(encoding="utf-8") == "print('ok')\n"
    assert (dst_proj / "vendor" / "lib.go").exists()
    assert (dst_proj / "build" / "Makefile").exists()
    assert (dst_proj / ".env").read_text(encoding="utf-8") == "API_KEY=keep\n"
    assert (dst_proj / ".env.local").read_text(encoding="utf-8") == "LOCAL=keep\n"
    assert (dst_proj / "data" / "fixture.json").exists()

    # Excluded files & dirs (and `.env` inside excluded dirs!) MUST NOT exist in mirror!
    assert not (dst_proj / "debug.log").exists()
    assert not (dst_proj / "dist").exists()
    assert not (dst_proj / ".pp" / "tmp").exists()
    assert not (dst_proj / "node_modules").exists()
    assert not (dst_proj / ".venv").exists()
    assert not (dst_proj / ".venv-dev").exists()
    assert not (dst_root / "data").exists()
    assert not (dst_root / "data" / ".env").exists()
    assert not (dst_root / "scratch").exists()
    assert not (dst_proj / "scratch").exists()
    assert not (dst_proj / "scratch" / ".env").exists()

    lnk = dst_proj / "escape_link"
    assert lnk.is_symlink()
    assert os.readlink(lnk) == "/etc/hostname"

    zfs_st = fakezfs.load_state(str(paths["zfs_state"]))
    snaps = zfs_st["datasets"]["vault/desktop-code"]["snapshots"]
    assert len(snaps) == 1
    assert snaps[0]["name"].startswith("code-")
    assert "vault" in snaps[0]["holds"]

    # Local state records name, createtxg, guid, pve_time!
    pve_st = read_json(paths["pve_state"])
    s_rec = pve_st["snapshots"][snaps[0]["name"]]
    assert s_rec["guid"] == snaps[0]["guid"]
    assert s_rec["createtxg"] == snaps[0]["createtxg"]
    assert s_rec["pve_time"] == now_ts

    rep = read_json(paths["report_path"])
    assert rep["ok"] is True
    assert rep["anomalies"] == []
    assert rep["stale_subtrees"] == []
    assert rep["dataset_used"] == 10 * 1024 * 1024
    assert rep["dataset_quota"] == 180 * 1024 * 1024 * 1024
    assert rep["pool_percent"] == 20
    assert rep["effective_config"]["keep_all_days"] == 7
    assert rep["effective_config"]["keep_daily_days"] == 30
    assert rep["effective_config"]["keep_all_days_floor"] == 7
    assert rep["effective_config"]["keep_daily_days_floor"] == 30


def test_review_p0_1_repro_rsync_rc23_deleted_30_and_7day_unconditional_floor(
    tmp_path: Path,
) -> None:
    """Repro review-snap4 P0-1:
    Round 1: same dir deletes 30 & adds 30 files AND 1 file fails read -> real rsync returns rc=23, deleted=30.
    Round 2: read recovers, 0 deletes, minimum keep_daily_days=7 -> ZERO snapshots within 7 days deleted,
    Round 1 report includes anomalies[] with last_snapshot_before and recoverable_until!
    """
    paths = _setup_vault_env(
        tmp_path,
        vault_dirs=["/data/projects"],
        keep_all_days=7,
        keep_daily_days_floor=7,
        vault_overrides={"keep_all_days": 7, "keep_daily_days": 7},
        delete_alert_min=20,
        delete_alert_ratio=0.10,
    )
    src = paths["remote_data"] / "projects"
    for i in range(40):
        (src / f"orig_{i:02d}.py").write_text(f"orig={i}\n", encoding="utf-8")
    flaky = src / "flaky.py"
    flaky.write_text("readable\n", encoding="utf-8")

    # Round 0: baseline creates S1 at T0.
    t0 = 1797150000
    assert _run_pull(paths, now_ts=t0).returncode == 0
    s1_name = fakezfs.load_state(str(paths["zfs_state"]))["datasets"]["vault/desktop-code"]["snapshots"][0]["name"]

    # Round 1: delete 30 files, add 30 new files, AND add an unreadable new file `zzz_unreadable.py`
    # so real rsync deletes all 30 files, fails to read zzz_unreadable.py, and exits 23 with deleted_files=30!
    for i in range(30):
        (src / f"orig_{i:02d}.py").unlink()
        (src / f"new_{i:02d}.py").write_text(f"new={i}\n", encoding="utf-8")
    unreadable = src / "zzz_unreadable.py"
    unreadable.write_text("cannot read me\n", encoding="utf-8")
    unreadable.chmod(0o000)
    try:
        t1 = t0 + 25 * 60
        r1 = _run_pull(paths, now_ts=t1)
    finally:
        unreadable.chmod(0o644)

    assert r1.returncode != 0
    rep1 = read_json(paths["report_path"])
    assert rep1["ok"] is False
    assert rep1["dirs"]["/data/projects"]["rsync_rc"] == 23
    assert rep1["dirs"]["/data/projects"]["deleted_files"] == 30
    assert len(rep1["anomalies"]) == 1
    anom = rep1["anomalies"][0]
    assert anom["dir"] == "/data/projects"
    assert "rc=23" in anom["reason"] and "deleted_files=30" in anom["reason"]
    assert anom["last_snapshot_before"] == s1_name
    expected_until = datetime.datetime.fromtimestamp(t0 + 7 * 86400, datetime.timezone.utc).isoformat()
    assert anom["recoverable_until"] == expected_until

    # Round 2: flaky.py readable again, 0 deletes, minimum keep_all_days=7 & keep_daily_days=7!
    t2 = t1 + 25 * 60
    r2 = _run_pull(paths, now_ts=t2)
    assert r2.returncode == 0, r2.stderr
    rep2 = read_json(paths["report_path"])
    assert rep2["ok"] is True
    zfs2 = fakezfs.load_state(str(paths["zfs_state"]))
    snap_names2 = [s["name"] for s in zfs2["datasets"]["vault/desktop-code"]["snapshots"]]
    assert len(snap_names2) == 2
    assert s1_name in snap_names2
    # ZERO snapshots within 7 days deleted!
    assert not any(c[0] == "destroy" for c in zfs2["history"])


def test_time_progression_keep_all_days_8day_daily_sparsify_31day_expiry_and_stale(
    tmp_path: Path,
) -> None:
    """Verify unconditional 7-day floor, Day 8 daily sparsification (last per local day), Day 31 expiry, keep newest."""
    paths = _setup_vault_env(
        tmp_path,
        vault_dirs=["/data/projects"],
        keep_all_days=7,
        keep_daily_days_floor=30,
        vault_overrides={"keep_all_days": 7, "keep_daily_days": 30},
    )
    (paths["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    stale_dir = paths["mountpoint"] / "data" / "old_removed_dir"
    stale_dir.mkdir(parents=True)
    (stale_dir / "legacy.py").write_text("old\n", encoding="utf-8")

    def ts_local(y: int, m: int, d: int, h: int, mn: int = 0) -> int:
        return int(datetime.datetime(y, m, d, h, mn, 0).timestamp())

    # Seed Day 0 (Dec 1: 3 snapshots) and Day 2 (Dec 3: 2 snapshots) with matching createtxg + guid!
    seeded = [
        ("code-20261201-090000", 101, "1001", ts_local(2026, 12, 1, 9)),
        ("code-20261201-140000", 102, "1002", ts_local(2026, 12, 1, 14)),
        ("code-20261201-210000", 103, "1003", ts_local(2026, 12, 1, 21)),
        ("code-20261203-100000", 104, "1004", ts_local(2026, 12, 3, 10)),
        ("code-20261203-180000", 105, "1005", ts_local(2026, 12, 3, 18)),
    ]
    zfs_st = fakezfs.load_state(str(paths["zfs_state"]))
    snap_records: dict[str, Any] = {}
    for name, txg, guid, pve_t in seeded:
        fakezfs.add_snapshot(
            zfs_st, "vault/desktop-code", name, creation=1000000, guid=guid, createtxg=txg, holds={"vault": pve_t}
        )
        snap_records[name] = {
            "name": name,
            "createtxg": txg,
            "guid": guid,
            "pve_time": pve_t,
            "pve_time_iso": datetime.datetime.fromtimestamp(pve_t, datetime.timezone.utc).isoformat(),
        }
    fakezfs.add_snapshot(zfs_st, "vault/desktop-code", "manual-save", creation=100, guid="999", createtxg=50)
    fakezfs.save_state(str(paths["zfs_state"]), zfs_st)

    write_json(
        paths["pve_state"],
        {
            "last_success": ts_local(2026, 12, 3, 18),
            "last_success_start": ts_local(2026, 12, 3, 18),
            "last_valid_vault_config": None,
            "last_request_nonce": None,
            "snapshots": snap_records,
            "dir_file_counts": {},
            "known_dirs": ["/data/projects", "/data/old_removed_dir"],
        },
    )

    # 1) Day 6 (Dec 7 08:00): ALL Day 0 and Day 2 snapshots are within 7 days -> ZERO deleted!
    t_day6 = ts_local(2026, 12, 7, 8)
    assert _run_pull(paths, now_ts=t_day6).returncode == 0
    zfs_d6 = fakezfs.load_state(str(paths["zfs_state"]))
    assert not any(c[0] == "destroy" for c in zfs_d6["history"])
    assert read_json(paths["report_path"])["stale_subtrees"] == ["/data/old_removed_dir"]

    # 2) Day 8 (Dec 9 12:00): Dec 1 (>7d) keeps ONLY last snapshot (21:00); Dec 3 (6d, <=7d) keeps BOTH!
    t_day8 = ts_local(2026, 12, 9, 12)
    assert _run_pull(paths, now_ts=t_day8).returncode == 0
    zfs_d8 = fakezfs.load_state(str(paths["zfs_state"]))
    rem_d8 = {s["name"] for s in zfs_d8["datasets"]["vault/desktop-code"]["snapshots"]}
    assert "code-20261201-090000" not in rem_d8
    assert "code-20261201-140000" not in rem_d8
    assert "code-20261201-210000" in rem_d8
    assert "code-20261203-100000" in rem_d8
    assert "code-20261203-180000" in rem_d8
    assert "manual-save" in rem_d8
    hist8 = zfs_d8["history"]
    for destroyed in ("vault/desktop-code@code-20261201-090000", "vault/desktop-code@code-20261201-140000"):
        assert hist8.index(["release", "vault", destroyed]) < hist8.index(["destroy", destroyed])

    # 3) Day 31 (Jan 2 10:00, > 30 days after Dec 1): Dec 1 (21:00) deleted; Dec 3 (18:00), Dec 7, Dec 9 kept!
    t_day31 = ts_local(2027, 1, 2, 10)
    assert _run_pull(paths, now_ts=t_day31).returncode == 0
    zfs_d31 = fakezfs.load_state(str(paths["zfs_state"]))
    rem_d31 = {s["name"] for s in zfs_d31["datasets"]["vault/desktop-code"]["snapshots"]}
    assert "code-20261201-210000" not in rem_d31
    assert "code-20261203-100000" not in rem_d31
    assert "code-20261203-180000" in rem_d31
    assert "code-20261207-080000" in rem_d31
    assert "code-20261209-120000" in rem_d31
    assert "code-20270102-100000" in rem_d31

    # 4) Day 100 (Mar 15): all older snapshots > 30 days deleted, newest snapshot ALWAYS survives!
    t_day100 = ts_local(2027, 3, 15, 10)
    assert _run_pull(paths, now_ts=t_day100).returncode == 0
    zfs_d100 = fakezfs.load_state(str(paths["zfs_state"]))
    rem_d100 = {s["name"] for s in zfs_d100["datasets"]["vault/desktop-code"]["snapshots"]}
    assert rem_d100 == {"manual-save", "code-20270315-100000"}


def test_pve_floor_overrides_shorter_desktop_config_and_invalid_cache_stops_sync(tmp_path: Path) -> None:
    """Verify:
    1) Desktop setting keep_all_days < 7 is rejected (falls back to valid cache).
    2) PVE local floor (keep_all_days=14, keep_daily_days_floor=45) overrides shorter desktop (7/30).
    3) Both remote AND cached config invalid -> sync stops cleanly with ok=false (review-snap4 P1-3).
    """
    paths = _setup_vault_env(
        tmp_path / "floor_case",
        vault_dirs=["/data/projects"],
        keep_all_days=14,
        keep_daily_days_floor=45,
        vault_overrides={"keep_all_days": 7, "keep_daily_days": 30},
    )
    (paths["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")

    t0 = 1797150000
    assert _run_pull(paths, now_ts=t0).returncode == 0
    rep0 = read_json(paths["report_path"])
    assert rep0["effective_config"]["keep_all_days"] == 14
    assert rep0["effective_config"]["keep_daily_days"] == 45

    # Take a 2nd snapshot 1 hour later on Day 0, then advance 10 days (< PVE floor 14, > desktop 7):
    # BOTH Day 0 snapshots MUST survive because PVE floor is 14 days!
    assert _run_pull(paths, now_ts=t0 + 3600).returncode == 0
    assert _run_pull(paths, now_ts=t0 + 10 * 86400).returncode == 0
    zfs_10 = fakezfs.load_state(str(paths["zfs_state"]))
    assert len(zfs_10["datasets"]["vault/desktop-code"]["snapshots"]) == 3
    assert not any(c[0] == "destroy" for c in zfs_10["history"])

    # Desktop tries to lower keep_all_days below 7 -> rejected, falls back to cached valid config with warning!
    evil_low = json.dumps({**DEFAULT_VAULT_CFG, "dirs": ["/data/projects"], "keep_all_days": 3})
    r_low = _run_pull(paths, now_ts=t0 + 10 * 86400 + 3600, extra_env={"TEST_RAW_CONFIG_JSON": evil_low})
    assert r_low.returncode == 0, r_low.stderr
    rep_low = read_json(paths["report_path"])
    assert rep_low["effective_config"]["using_fallback_config"] is True
    assert any("last valid cached config" in w for w in rep_low["warnings"])

    # Review-snap4 P1-3: if BOTH remote config AND cached config are invalid (e.g., legacy schema with keep_last
    # or overlapping dirs), sync MUST stop with ok=false and exit non-zero!
    paths_bad = _setup_vault_env(tmp_path / "both_bad", vault_dirs=["/data/projects"])
    (paths_bad["remote_data"] / "projects" / "keep.py").write_text("x\n", encoding="utf-8")
    write_json(
        paths_bad["pve_state"],
        {
            "last_success": None,
            "last_success_start": None,
            "last_valid_vault_config": {
                "dirs": ["/data/projects", "/data/projects/sub"],  # invalid overlapping cache!
                "exclude": [],
                "dir_excludes": {},
                "keep_env": True,
                "respect_gitignore": True,
                "every_minutes": 20,
                "keep_all_days": 7,
                "keep_daily_days": 30,
            },
            "last_request_nonce": None,
            "snapshots": {},
            "dir_file_counts": {},
            "known_dirs": [],
        },
    )
    evil_remote = json.dumps({**DEFAULT_VAULT_CFG, "dirs": ["/etc"]})
    r_stop = _run_pull(paths_bad, now_ts=t0, extra_env={"TEST_RAW_CONFIG_JSON": evil_remote})
    assert r_stop.returncode != 0
    rep_stop = read_json(paths_bad["report_path"])
    assert rep_stop["ok"] is False
    assert any("both remote config" in e for e in rep_stop["errors"])
    assert not (paths_bad["mountpoint"] / "data" / "projects" / "keep.py").exists()


def test_immediate_backup_request_nonce_and_schedule_gate(tmp_path: Path) -> None:
    """B.3: new valid request_nonce triggers immediate run ignoring every_minutes; same/invalid nonce follows schedule."""
    paths = _setup_vault_env(tmp_path, vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")

    t0 = 1797150000
    assert _run_pull(paths, now_ts=t0).returncode == 0
    paths["report_path"].unlink()

    # 1) Within every_minutes (20m) without nonce -> quiet skip!
    r_skip = _run_pull(paths, now_ts=t0 + 5 * 60)
    assert r_skip.returncode == 0
    assert not paths["report_path"].exists()
    assert len(fakezfs.load_state(str(paths["zfs_state"]))["datasets"]["vault/desktop-code"]["snapshots"]) == 1

    # 2) Write illegal/oversized nonces -> treated as null, still quiet skip!
    for bad in ("x" * 65, "bad nonce with spaces", "bad\nline"):
        paths["request_file"].write_text(bad, encoding="utf-8")
        r_bad = _run_pull(paths, now_ts=t0 + 6 * 60)
        assert r_bad.returncode == 0
        assert not paths["report_path"].exists()

    # 3) Write valid nonce -> runs IMMEDIATELY ignoring every_minutes!
    paths["request_file"].write_text("nonce-001", encoding="utf-8")
    r_imm = _run_pull(paths, now_ts=t0 + 7 * 60)
    assert r_imm.returncode == 0, r_imm.stderr
    assert paths["report_path"].exists()
    rep_imm = read_json(paths["report_path"])
    assert rep_imm["triggered_by_nonce"] == "nonce-001"
    assert read_json(paths["pve_state"])["last_request_nonce"] == "nonce-001"
    assert len(fakezfs.load_state(str(paths["zfs_state"]))["datasets"]["vault/desktop-code"]["snapshots"]) == 2
    paths["report_path"].unlink()

    # 4) Same nonce still in file 3 minutes later -> quiet skip!
    r_same = _run_pull(paths, now_ts=t0 + 10 * 60)
    assert r_same.returncode == 0
    assert not paths["report_path"].exists()

    # 5) Different nonce -> runs IMMEDIATELY again!
    paths["request_file"].write_text("nonce-002", encoding="utf-8")
    r_imm2 = _run_pull(paths, now_ts=t0 + 11 * 60)
    assert r_imm2.returncode == 0, r_imm2.stderr
    assert read_json(paths["report_path"])["triggered_by_nonce"] == "nonce-002"
    assert len(fakezfs.load_state(str(paths["zfs_state"]))["datasets"]["vault/desktop-code"]["snapshots"]) == 3


def test_clock_rollback_state_guid_mismatch_and_final_list_failure_forbid_cleanup(
    tmp_path: Path,
) -> None:
    """A.3: clock rollback, missing/corrupt/GUID-mismatched state, and final snapshot list failure all block cleanup & ok=false."""
    t_now = 1797150000

    # 1) Missing local snapshot record -> forbids deletion, ok=false.
    paths_m = _setup_vault_env(tmp_path / "missing_state", vault_dirs=["/data/projects"])
    (paths_m["remote_data"] / "projects" / "a.py").write_text("ok\n", encoding="utf-8")
    zfs_m = fakezfs.load_state(str(paths_m["zfs_state"]))
    for i in range(3):
        fakezfs.add_snapshot(
            zfs_m,
            "vault/desktop-code",
            f"code-2025010{i + 1}-000000",
            creation=1700000000 + i * 86400,
            guid=str(500 + i),
            createtxg=200 + i,
            holds={"vault": 1700000000},
        )
    fakezfs.save_state(str(paths_m["zfs_state"]), zfs_m)
    assert _run_pull(paths_m, now_ts=t_now).returncode != 0
    assert read_json(paths_m["report_path"])["ok"] is False
    assert not any(c[0] == "destroy" for c in fakezfs.load_state(str(paths_m["zfs_state"]))["history"])

    # 2) GUID mismatch between ZFS and state.json -> forbids deletion, ok=false!
    paths_g = _setup_vault_env(tmp_path / "guid_mismatch", vault_dirs=["/data/projects"])
    (paths_g["remote_data"] / "projects" / "a.py").write_text("ok\n", encoding="utf-8")
    zfs_g = fakezfs.load_state(str(paths_g["zfs_state"]))
    fakezfs.add_snapshot(
        zfs_g, "vault/desktop-code", "code-20250101-000000", creation=1700000000, guid="ACTUAL_GUID", createtxg=101, holds={"vault": 1700000000}
    )
    fakezfs.save_state(str(paths_g["zfs_state"]), zfs_g)
    write_json(
        paths_g["pve_state"],
        {
            "last_success": t_now - 3600,
            "last_success_start": t_now - 3600,
            "last_valid_vault_config": None,
            "last_request_nonce": None,
            "snapshots": {
                "code-20250101-000000": {
                    "name": "code-20250101-000000",
                    "createtxg": 101,
                    "guid": "WRONG_GUID",
                    "pve_time": 1700000000,
                }
            },
            "dir_file_counts": {},
            "known_dirs": ["/data/projects"],
        },
    )
    assert _run_pull(paths_g, now_ts=t_now).returncode != 0
    rep_g = read_json(paths_g["report_path"])
    assert rep_g["ok"] is False
    assert any("state mismatch" in e for e in rep_g["errors"])
    assert not any(c[0] == "destroy" for c in fakezfs.load_state(str(paths_g["zfs_state"]))["history"])

    # 3) PVE clock rollback (now < recorded pve_time) -> forbids deletion, ok=false!
    paths_rb = _setup_vault_env(tmp_path / "clock_rb", vault_dirs=["/data/projects"])
    (paths_rb["remote_data"] / "projects" / "a.py").write_text("ok\n", encoding="utf-8")
    zfs_rb = fakezfs.load_state(str(paths_rb["zfs_state"]))
    fakezfs.add_snapshot(
        zfs_rb, "vault/desktop-code", "code-20261220-000000", creation=t_now + 86400, guid="G1", createtxg=101, holds={"vault": t_now + 86400}
    )
    fakezfs.save_state(str(paths_rb["zfs_state"]), zfs_rb)
    write_json(
        paths_rb["pve_state"],
        {
            "last_success": None,
            "last_success_start": None,
            "last_valid_vault_config": None,
            "last_request_nonce": None,
            "snapshots": {
                "code-20261220-000000": {
                    "name": "code-20261220-000000",
                    "createtxg": 101,
                    "guid": "G1",
                    "pve_time": t_now + 86400,
                }
            },
            "dir_file_counts": {},
            "known_dirs": ["/data/projects"],
        },
    )
    assert _run_pull(paths_rb, now_ts=t_now).returncode != 0
    rep_rb = read_json(paths_rb["report_path"])
    assert rep_rb["ok"] is False
    assert any("clock rollback" in e.lower() for e in rep_rb["errors"])
    assert not any(c[0] == "destroy" for c in fakezfs.load_state(str(paths_rb["zfs_state"]))["history"])

    # 4) Final snapshot list query failure MUST NOT silently use cache or return ok=true (review-snap4 P0-1)!
    mod = load_script_module(Path(CODE_VAULT_PULL_BIN), "code_vault_pull_finallist")
    paths_fl = _setup_vault_env(tmp_path / "final_list_fail", vault_dirs=["/data/projects"])
    (paths_fl["remote_data"] / "projects" / "a.py").write_text("ok\n", encoding="utf-8")
    assert _run_pull(paths_fl, now_ts=t_now).returncode == 0
    # Inject failure on `list` snapshots during build_snapshot_report_list directly AND via full pull:
    zfs_fl = fakezfs.load_state(str(paths_fl["zfs_state"]))
    zfs_fl["fail_rules"] = [{"cmd": "list", "target": "createtxg,guid", "rc": 1, "stderr": "final list io err"}]
    fakezfs.save_state(str(paths_fl["zfs_state"]), zfs_fl)
    os.environ["FAKEZFS_STATE"] = str(paths_fl["zfs_state"])
    items_fl, err_fl = mod.build_snapshot_report_list(
        str(Path(__file__).resolve().parent / "fakezfs.py"),
        "vault/desktop-code",
        read_json(paths_fl["pve_state"]),
    )
    assert items_fl == [] and err_fl is not None and "final snapshot list query failed" in err_fl

    # Full run with list failure also exits non-zero and ok=false with zero destroys!
    r_fl = _run_pull(paths_fl, now_ts=t_now + 3600)
    assert r_fl.returncode != 0
    rep_fl = read_json(paths_fl["report_path"])
    assert rep_fl["ok"] is False
    assert any("final snapshot list query failed" in e for e in rep_fl["errors"])

    # 5) Corrupt state file -> ok=false, exit non-zero.
    paths_c = _setup_vault_env(tmp_path / "corrupt_state", vault_dirs=["/data/projects"])
    paths_c["pve_state"].write_text("{corrupt", encoding="utf-8")
    assert _run_pull(paths_c, now_ts=t_now).returncode != 0
    assert read_json(paths_c["report_path"])["ok"] is False


def test_max_delete_rc25_and_missing_dir_report_anomalies_and_ok_false(tmp_path: Path) -> None:
    """A.5: rc=25 (max-delete=50) and missing source dir emit anomalies[] with recoverable_until and ok=false."""
    paths = _setup_vault_env(tmp_path / "rc25", vault_dirs=["/data/projects"])
    src = paths["remote_data"] / "projects"
    for i in range(120):
        (src / f"f_{i:03d}.py").write_text("x\n", encoding="utf-8")

    t1 = 1797150000
    assert _run_pull(paths, now_ts=t1).returncode == 0
    s1_name = fakezfs.load_state(str(paths["zfs_state"]))["datasets"]["vault/desktop-code"]["snapshots"][0]["name"]

    for f in src.glob("f_*.py"):
        f.unlink()

    r2 = _run_pull(paths, now_ts=t1 + 25 * 60)
    assert r2.returncode != 0
    dst_dir = paths["mountpoint"] / "data" / "projects"
    assert len(list(dst_dir.glob("f_*.py"))) >= 70
    rep2 = read_json(paths["report_path"])
    assert rep2["ok"] is False
    assert rep2["dirs"]["/data/projects"]["rsync_rc"] == 25
    assert len(rep2["anomalies"]) == 1
    assert rep2["anomalies"][0]["last_snapshot_before"] == s1_name
    assert rep2["anomalies"][0]["recoverable_until"] is not None

    # Missing source directory -> anomaly + ok=false.
    paths2 = _setup_vault_env(tmp_path / "missing", vault_dirs=["/data/projects"])
    src2 = paths2["remote_data"] / "projects"
    (src2 / "a.py").write_text("ok\n", encoding="utf-8")
    assert _run_pull(paths2, now_ts=t1).returncode == 0
    (src2 / "a.py").unlink()
    src2.rmdir()
    r_miss = _run_pull(paths2, now_ts=t1 + 25 * 60)
    assert r_miss.returncode != 0
    rep_miss = read_json(paths2["report_path"])
    assert rep_miss["ok"] is False
    assert any("does not exist" in a["reason"] for a in rep_miss["anomalies"])


def test_p0_2_repro_unmounted_overlaid_zero_quota_and_thinpool(tmp_path: Path) -> None:
    """P0-2: unmounted dataset, non-ZFS overlay, quota=0, thinpool>=90%, symlink in target."""
    t0 = 1797150000

    p_unm = _setup_vault_env(tmp_path / "unmounted", ds_mounted="no")
    (p_unm["remote_data"] / "projects" / "a.py").write_text("x\n", encoding="utf-8")
    assert _run_pull(p_unm, now_ts=t0).returncode != 0
    assert any("not mounted" in e.lower() for e in read_json(p_unm["report_path"])["errors"])
    assert not (p_unm["mountpoint"] / "data" / "projects" / "a.py").exists()

    p_ov = _setup_vault_env(tmp_path / "overlay")
    (p_ov["remote_data"] / "projects" / "a.py").write_text("x\n", encoding="utf-8")
    zfs_ov = fakezfs.load_state(str(p_ov["zfs_state"]))
    zfs_ov["mounts"] = {str(p_ov["mountpoint"]): {"source": "/dev/sda1", "fstype": "ext4"}}
    fakezfs.save_state(str(p_ov["zfs_state"]), zfs_ov)
    assert _run_pull(p_ov, now_ts=t0).returncode != 0
    assert not (p_ov["mountpoint"] / "data" / "projects" / "a.py").exists()

    p_q0 = _setup_vault_env(tmp_path / "zero_quota", ds_quota=0)
    (p_q0["remote_data"] / "projects" / "a.py").write_text("x\n", encoding="utf-8")
    assert _run_pull(p_q0, now_ts=t0).returncode != 0
    assert any("quota" in e.lower() for e in read_json(p_q0["report_path"])["errors"])

    p_tp = _setup_vault_env(tmp_path / "thinpool_full", thinpool_data_pct=91.5, thinpool_stop_percent=90)
    assert _run_pull(p_tp, now_ts=t0).returncode != 0
    assert any("thinpool" in e.lower() for e in read_json(p_tp["report_path"])["errors"])

    p_lnk = _setup_vault_env(tmp_path / "symlink_target")
    (p_lnk["remote_data"] / "projects" / "a.py").write_text("x\n", encoding="utf-8")
    outside = tmp_path / "outside_escape"
    outside.mkdir()
    (p_lnk["mountpoint"] / "data").symlink_to(outside)
    assert _run_pull(p_lnk, now_ts=t0).returncode != 0
    assert any("symlink" in e.lower() for e in read_json(p_lnk["report_path"])["errors"])


def test_p1_5_repro_pve_cleanup_stops_immediately_on_first_failure(tmp_path: Path) -> None:
    """P1-5: mid-cleanup destroy or holds failure in code-vault-pull stops ALL further deletions."""
    now_dt = datetime.datetime(2026, 12, 12, 18, 0, 0)
    now_ts = int(now_dt.timestamp())

    for fail_mode in ("destroy", "holds"):
        paths = _setup_vault_env(
            tmp_path / fail_mode,
            vault_dirs=["/data/projects"],
            keep_all_days=7,
            keep_daily_days_floor=30,
            vault_overrides={"keep_all_days": 7, "keep_daily_days": 30},
        )
        (paths["remote_data"] / "projects" / "a.py").write_text("ok\n", encoding="utf-8")

        seeded = [
            ("code-20261101-100000", 101, "G101", now_ts - 40 * 86400),
            ("code-20261102-100000", 102, "G102", now_ts - 39 * 86400),
            ("code-20261103-100000", 103, "G103", now_ts - 38 * 86400),
        ]
        zfs_st = fakezfs.load_state(str(paths["zfs_state"]))
        snap_records: dict[str, Any] = {}
        for name, txg, guid, pve_t in seeded:
            fakezfs.add_snapshot(
                zfs_st, "vault/desktop-code", name, creation=pve_t, guid=guid, createtxg=txg, holds={"vault": pve_t}
            )
            snap_records[name] = {"name": name, "createtxg": txg, "guid": guid, "pve_time": pve_t}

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
                "last_valid_vault_config": None,
                "last_request_nonce": None,
                "snapshots": snap_records,
                "dir_file_counts": {},
                "known_dirs": ["/data/projects"],
            },
        )

        res = _run_pull(paths, now_ts=now_ts)
        assert res.returncode != 0
        zfs_after = fakezfs.load_state(str(paths["zfs_state"]))
        remaining = {s["name"]: s for s in zfs_after["datasets"]["vault/desktop-code"]["snapshots"]}
        new_name = f"code-{now_dt.strftime('%Y%m%d-%H%M%S')}"
        assert new_name in remaining
        assert "code-20261101-100000" in remaining
        assert "code-20261102-100000" in remaining
        assert "code-20261103-100000" in remaining
        assert "vault" in remaining["code-20261102-100000"]["holds"]
        assert not any(c[0] == "release" and "code-20261102-100000" in c[2] for c in zfs_after["history"])
        assert not any(c[0] == "destroy" and "code-20261102-100000" in c[1] for c in zfs_after["history"])


def test_space_threshold_pool_and_quota_stop_without_deleting_snapshots(tmp_path: Path) -> None:
    paths1 = _setup_vault_env(tmp_path / "pool_full", pool_capacity=95, pool_stop_percent=95)
    zfs1 = fakezfs.load_state(str(paths1["zfs_state"]))
    fakezfs.add_snapshot(
        zfs1, "vault/desktop-code", "code-20250101-000000", creation=1700000000, guid="G1", createtxg=101, holds={"vault": 1700000000}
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
        keep_all_days=30,
        keep_daily_days_floor=60,
        vault_overrides={"keep_all_days": 30, "keep_daily_days": 60},
    )
    (paths["remote_data"] / "projects" / "a.py").write_text("ok\n", encoding="utf-8")
    now_ts = 1797150000
    zfs_st = fakezfs.load_state(str(paths["zfs_state"]))
    snap_records: dict[str, Any] = {}
    for i in range(205):
        ts = now_ts - (210 - i) * 3600
        name = f"code-{datetime.datetime.fromtimestamp(ts).strftime('%Y%m%d-%H%M%S')}"
        txg = 500 + i
        guid = f"G{txg}"
        fakezfs.add_snapshot(
            zfs_st, "vault/desktop-code", name, creation=ts, guid=guid, createtxg=txg, holds={"vault": ts}
        )
        snap_records[name] = {"name": name, "createtxg": txg, "guid": guid, "pve_time": ts}
    fakezfs.save_state(str(paths["zfs_state"]), zfs_st)
    write_json(
        paths["pve_state"],
        {
            "last_success": now_ts - 3600,
            "last_success_start": now_ts - 3600,
            "last_valid_vault_config": None,
            "last_request_nonce": None,
            "snapshots": snap_records,
            "dir_file_counts": {},
            "known_dirs": ["/data/projects"],
        },
    )

    r = _run_pull(paths, now_ts=now_ts)
    assert r.returncode == 0, r.stderr
    assert len(read_json(paths["report_path"])["snapshots"]) == 200

    r2 = _run_pull(paths, now_ts=now_ts + 25 * 60, extra_env={"TEST_REPORT_SSH_FAIL": "1"})
    assert r2.returncode == 0
    assert "report delivery" in r2.stderr.lower()


def test_p1_4_resource_limits_combined_output_cap_pgid_error_flock_and_systemd_units(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C.5 / P1-4: combined stdout+stderr <= 1MB, PGID-still-alive returns error, orphan grandchild reaped."""
    mod = load_script_module(Path(CODE_VAULT_PULL_BIN), "code_vault_pull_p14")

    # 1) Service & timer unit limits.
    service = (SYSTEM_DIR / "code-vault-pull.service").read_text(encoding="utf-8")
    timer = (SYSTEM_DIR / "code-vault-pull.timer").read_text(encoding="utf-8")
    assert "TimeoutStartSec=3600" in service
    assert "MemoryMax=1G" in service
    assert "TasksMax=64" in service
    assert "OnCalendar=*:0/5" in timer
    assert "Persistent=true" in timer

    # 2) Timeout kills entire process group (child + grandchild).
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

    # 3) Combined stdout + stderr limit (600KB stdout + 600KB stderr = 1.2MB > 1MB MUST fail!).
    rc_comb, out_c, err_c, bound_c = mod.run_bounded(
        [
            "/usr/bin/python3",
            "-c",
            (
                "import sys; "
                "sys.stdout.buffer.write(b'O' * 600000); sys.stdout.buffer.flush(); "
                "sys.stderr.buffer.write(b'E' * 600000); sys.stderr.buffer.flush()"
            ),
        ],
        max_bytes=1024 * 1024,
        timeout=10,
    )
    assert rc_comb == -1 and bound_c is not None and "exceeded" in bound_c
    assert len(out_c) + len(err_c) <= 1024 * 1024

    # 3b) Report 3MB flood bounded cleanly.
    paths_flood = _setup_vault_env(tmp_path / "report_flood", vault_dirs=["/data/projects"])
    (paths_flood["remote_data"] / "projects" / "a.py").write_text("ok\n", encoding="utf-8")
    r_flood = _run_pull(paths_flood, now_ts=1797150000, extra_env={"TEST_REPORT_FLOOD": "1"})
    assert r_flood.returncode == 0, r_flood.stderr
    assert "exceeded" in r_flood.stderr.lower()

    # 4) If process group is still alive after forced termination -> MUST return error!
    mod_pg = load_script_module(Path(CODE_VAULT_PULL_BIN), "code_vault_pull_pgalive")
    monkeypatch.setattr(mod_pg, "_ensure_process_group_gone", lambda _pgid, _proc: False)
    rc_pg, _, _, err_pg = mod_pg.run_bounded(["/usr/bin/python3", "-c", "print('hi')"], timeout=5)
    assert rc_pg == -1 and err_pg is not None and "still alive" in err_pg

    # 5) setpriv drop as root + reject run_as=root.
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    _, _, _, err_root = mod.build_run_as_cmd(["rsync"], "root", "/usr/bin/setpriv", "/usr/sbin/runuser")
    assert err_root is not None
    wrapped, env, _, err_ok = mod.build_run_as_cmd(["rsync"], "nobody", "/usr/bin/setpriv", "/usr/sbin/runuser")
    assert err_ok is None and wrapped[0] == "/usr/bin/setpriv" and env["USER"] == "nobody"

    # 6) flock prevents concurrent runs.
    paths = _setup_vault_env(tmp_path / "flock_case")
    paths["pve_lock"].parent.mkdir(parents=True, exist_ok=True)
    with open(paths["pve_lock"], "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        r_lock = _run_pull(paths, now_ts=1797150000)
        assert r_lock.returncode != 0
        assert "already running" in r_lock.stderr.lower()


def test_readme_rollback_root_authorized_keys_mktemp_no_symlink_and_userdel(tmp_path: Path) -> None:
    """D: verify README uses `userdel -r zfsbackup` and execute `remove_root_marked_auth_lines` directly."""
    readme_text = (SYSTEM_DIR / "README.md").read_text(encoding="utf-8")
    assert "userdel -r zfsbackup" in readme_text
    assert "zfs-autosnap-admin seed-map" in readme_text
    assert "/var/lib/zfs-autosnap/vault-request" in readme_text

    begin_marker = "# BEGIN remove_root_marked_auth_lines"
    end_marker = "# END remove_root_marked_auth_lines"
    assert begin_marker in readme_text and end_marker in readme_text
    snippet = readme_text.split(begin_marker, 1)[1].split(end_marker, 1)[0]
    assert "mktemp" in snippet

    def run_rollback(auth_file: Path, extra_path_dir: Path | None = None) -> subprocess.CompletedProcess[str]:
        script = f"set -euo pipefail\n{snippet}\nremove_root_marked_auth_lines \"$1\"\n"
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

    # Case 1: Normal removal — exact EOL ` # snapshot-ui:code-vault` only; decoys & mode 0600 preserved!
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

    # Case 2: No matching line (grep rc=1) -> succeeds cleanly, file untouched.
    auth2 = tmp_path / "case2" / "authorized_keys"
    auth2.parent.mkdir()
    orig2 = "ssh-ed25519 AAAA_KEEP_ONLY admin@host\n"
    auth2.write_text(orig2, encoding="utf-8")
    assert run_rollback(auth2).returncode == 0
    assert auth2.read_text(encoding="utf-8") == orig2

    # Case 3: Only marked line (empty output) -> refused, original untouched.
    auth3 = tmp_path / "case3" / "authorized_keys"
    auth3.parent.mkdir()
    orig3 = 'command="/usr/bin/rrsync -ro /data" ssh-ed25519 AAAA_ONLY root@pve # snapshot-ui:code-vault\n'
    auth3.write_text(orig3, encoding="utf-8")
    assert run_rollback(auth3).returncode != 0
    assert auth3.read_text(encoding="utf-8") == orig3

    # Case 4: grep rc=2 -> fails immediately, refuses mv, original untouched.
    auth4 = tmp_path / "case4" / "authorized_keys"
    auth4.parent.mkdir()
    auth4.write_text(orig1, encoding="utf-8")
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    fake_grep = fake_bin / "grep"
    fake_grep.write_text("#!/usr/bin/bash\necho 'simulated grep I/O error' >&2\nexit 2\n", encoding="utf-8")
    fake_grep.chmod(0o755)
    assert run_rollback(auth4, extra_path_dir=fake_bin).returncode != 0
    assert auth4.read_text(encoding="utf-8") == orig1

    # Case 5: Symlink authorized_keys -> REFUSED!
    real_target = tmp_path / "real_target"
    real_target.write_text(orig1, encoding="utf-8")
    auth5_dir = tmp_path / "case5"
    auth5_dir.mkdir()
    auth5 = auth5_dir / "authorized_keys"
    auth5.symlink_to(real_target)
    assert run_rollback(auth5).returncode != 0
    assert real_target.read_text(encoding="utf-8") == orig1

    # Case 6: Symlink ssh directory -> REFUSED!
    real_dir = tmp_path / "real_ssh_dir"
    real_dir.mkdir()
    (real_dir / "authorized_keys").write_text(orig1, encoding="utf-8")
    sym_dir = tmp_path / "sym_ssh_dir"
    sym_dir.symlink_to(real_dir)
    assert run_rollback(sym_dir / "authorized_keys").returncode != 0
    assert (real_dir / "authorized_keys").read_text(encoding="utf-8") == orig1
