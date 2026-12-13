"""Tests for system/code-vault-sync (LXC container side, real rsync + real rrsync -ro /data) and zfs-vault-agent."""

from __future__ import annotations

import datetime
import fcntl
import json
import os
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from conftest import (
    AGENT_BIN,
    CODE_VAULT_COMMON_PATH,
    CODE_VAULT_SYNC_BIN,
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


def create_ssh_wrapper(wrapper_path: Path) -> Path:
    """Route zfsbackup@ -> real zfs-vault-agent and root@ -> real /usr/bin/rrsync -ro <remote_data>."""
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

sim_unreach = os.environ.get("TEST_SSH_UNREACHABLE", "")
if sim_unreach:
    print(f"ssh: connect to host 10.0.0.176 port 22: {sim_unreach}", file=sys.stderr)
    sys.exit(255)

sim_auth = os.environ.get("TEST_SSH_AUTH_FAIL", "")
if sim_auth:
    print(sim_auth, file=sys.stderr)
    sys.exit(255)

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

sim_pull_unreach = os.environ.get("TEST_PULL_UNREACHABLE", "")
if sim_pull_unreach:
    print(f"ssh: connect to host 10.0.0.176 port 22: {sim_pull_unreach}", file=sys.stderr)
    sys.exit(255)

sim_pull_auth = os.environ.get("TEST_PULL_AUTH_FAIL", "")
if sim_pull_auth:
    print(sim_pull_auth, file=sys.stderr)
    sys.exit(255)

env = dict(os.environ)
env["SSH_ORIGINAL_COMMAND"] = remote_cmd
rc = subprocess.run(["/usr/bin/rrsync", "-ro", os.environ["TEST_REMOTE_DATA"]], env=env, check=False).returncode
sys.exit(rc)
"""
    wrapper_path.write_text(script, encoding="utf-8")
    wrapper_path.chmod(0o755)
    return wrapper_path


def setup_sync_env(
    tmp_path: Path,
    *,
    vault_dirs: list[str] | None = None,
    delete_alert_min: int = 20,
    delete_alert_ratio: float = 0.10,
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

    mirror_dir = tmp_path / "ct_mirror"
    state_dir = tmp_path / "ct_state"
    hoststatus_dir = tmp_path / "ct_hoststatus"
    req_dir = tmp_path / "vault_request"
    for p in (mirror_dir, state_dir, hoststatus_dir, req_dir):
        p.mkdir(parents=True, exist_ok=True)

    sync_cfg_path = tmp_path / "sync.json"
    write_json(
        sync_cfg_path,
        {
            "source": "root@10.0.0.176",
            "pull_key": "/dev/null",
            "report_target": "zfsbackup@10.0.0.176",
            "report_key": "/dev/null",
            "mirror_dir": str(mirror_dir),
            "state_dir": str(state_dir),
            "hoststatus_dir": str(hoststatus_dir),
            "delete_alert_min": delete_alert_min,
            "delete_alert_ratio": delete_alert_ratio,
            "rsync_timeout": 60,
            "max_delete_ratio": max_delete_ratio,
            "ssh_connect_timeout": 10,
        },
    )

    ssh_wrapper = create_ssh_wrapper(tmp_path / "fake_ssh.py")
    return {
        "remote_data": remote_data,
        "desktop_cfg": desktop_cfg,
        "mirror_dir": mirror_dir,
        "state_dir": state_dir,
        "hoststatus_dir": hoststatus_dir,
        "sync_cfg": sync_cfg_path,
        "sync_state": state_dir / "sync-state.json",
        "sync_result": state_dir / "sync-result.json",
        "host_status": hoststatus_dir / "host-status.json",
        "sync_lock": state_dir / ".code-vault-sync.lock",
        "sync_log": tmp_path / "sync_logger.jsonl",
        "report_path": tmp_path / "desktop_vault" / "vault.json",
        "request_file": req_dir / "request",
        "agent_log": tmp_path / "agent_logger.jsonl",
        "ssh_wrapper": ssh_wrapper,
    }


def run_sync(
    paths: dict[str, Path],
    now_ts: int,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = base_env(
        {
            "CODE_VAULT_SYNC_CONFIG": str(paths["sync_cfg"]),
            "CODE_VAULT_NOW": str(now_ts),
            "SSH_BIN": str(paths["ssh_wrapper"]),
            "LOGGER_BIN": FAKELOGGER_BIN,
            "FAKELOGGER_LOG": str(paths["sync_log"]),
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
        [CODE_VAULT_SYNC_BIN],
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

    r_cfg = run_agent("config")
    assert r_cfg.returncode == 0, r_cfg.stderr.decode()
    assert len(r_cfg.stdout) <= 64 * 1024
    out_cfg = json.loads(r_cfg.stdout.decode())
    assert out_cfg["request_nonce"] is None
    assert {k: v for k, v in out_cfg.items() if k != "request_nonce"} == DEFAULT_VAULT_CFG

    request_file.write_text("nonce-20261213-xyz\n", encoding="utf-8")
    assert json.loads(run_agent("config").stdout.decode())["request_nonce"] == "nonce-20261213-xyz"

    for bad_nonce in ("a" * 65, "has space", "line1\nline2", "bad;cmd", ""):
        request_file.write_text(bad_nonce, encoding="utf-8")
        assert json.loads(run_agent("config").stdout.decode())["request_nonce"] is None

    request_file.unlink()
    sym_target = tmp_path / "secret.txt"
    sym_target.write_text("validnonce", encoding="utf-8")
    request_file.symlink_to(sym_target)
    assert json.loads(run_agent("config").stdout.decode())["request_nonce"] is None
    request_file.unlink()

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

    good = {"ok": True, "pool_percent": 15, "snapshots": []}
    assert run_agent("report", json.dumps(good).encode("utf-8")).returncode == 0
    assert read_json(report_path) == good
    assert stat.S_IMODE(report_path.stat().st_mode) == 0o644

    oversize = b'{"x":"' + b"a" * (256 * 1024 + 10) + b'"}'
    deep = ('{"a":' * 25 + "1" + "}" * 25).encode("utf-8")
    for bad_payload in (oversize, b"", b"{bad", b"[1,2]", b'"str"', b"123", b"null", b'{"x": NaN}', deep):
        assert run_agent("report", bad_payload).returncode == 2
    for bad_cmd in (None, "", "id", "config extra", "report extra"):
        assert run_agent(bad_cmd).returncode == 2
    assert len(read_logger_lines(log_path)) >= 14


def test_sync_gitignore_dir_excludes_env_and_symlinks(tmp_path: Path) -> None:
    """Real rsync + rrsync: verify .gitignore, anchored & unanchored dir_excludes, .env inside excluded dirs."""
    paths = setup_sync_env(
        tmp_path,
        vault_dirs=["/data/projects"],
        vault_overrides={"dir_excludes": {"/data/projects": ["/data/", "scratch/"]}},
    )
    proj_root = paths["remote_data"] / "projects"
    proj = proj_root / "myrepo"
    for d in (
        proj / "vendor",
        proj / "build",
        proj / "dist",
        proj / ".pp" / "tmp",
        proj / "node_modules" / "pkg",
        proj / ".venv" / "bin",
        proj_root / "data",
        proj / "data",
        proj_root / "scratch",
        proj / "scratch",
    ):
        d.mkdir(parents=True)

    (proj / ".gitignore").write_text("*.log\ndist/\n.env\n.env.*\n", encoding="utf-8")
    (proj / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (proj / "vendor" / "lib.go").write_text("package lib\n", encoding="utf-8")
    (proj / "build" / "Makefile").write_text("all:\n", encoding="utf-8")
    (proj / "debug.log").write_text("ignored\n", encoding="utf-8")
    (proj / "dist" / "out.js").write_text("ignored\n", encoding="utf-8")
    (proj / ".env").write_text("API_KEY=keep\n", encoding="utf-8")
    (proj / ".env.local").write_text("LOCAL=keep\n", encoding="utf-8")
    (proj / ".pp" / "tmp" / "x.txt").write_text("excluded\n", encoding="utf-8")
    (proj / "node_modules" / "pkg" / "index.js").write_text("excluded\n", encoding="utf-8")
    (proj / "node_modules" / ".env").write_text("NO=1\n", encoding="utf-8")
    (proj / ".venv" / "bin" / "python").write_text("excluded\n", encoding="utf-8")
    (proj / "escape_link").symlink_to("/etc/hostname")
    (proj_root / "data" / "big.bin").write_text("excluded\n", encoding="utf-8")
    (proj_root / "data" / ".env").write_text("NO=2\n", encoding="utf-8")
    (proj / "data" / "fixture.json").write_text('{"keep": true}\n', encoding="utf-8")
    (proj_root / "scratch" / ".env").write_text("NO=3\n", encoding="utf-8")
    (proj / "scratch" / ".env").write_text("NO=4\n", encoding="utf-8")

    res = run_sync(paths, now_ts=1797150000)
    assert res.returncode == 0, res.stderr

    dst_root = paths["mirror_dir"] / "data" / "projects"
    dst_proj = dst_root / "myrepo"
    assert (dst_proj / "app.py").read_text(encoding="utf-8") == "print('ok')\n"
    assert (dst_proj / "vendor" / "lib.go").exists()
    assert (dst_proj / "build" / "Makefile").exists()
    assert (dst_proj / ".env").read_text(encoding="utf-8") == "API_KEY=keep\n"
    assert (dst_proj / ".env.local").read_text(encoding="utf-8") == "LOCAL=keep\n"
    assert (dst_proj / "data" / "fixture.json").exists()

    for excluded in (
        dst_proj / "debug.log",
        dst_proj / "dist",
        dst_proj / ".pp" / "tmp",
        dst_proj / "node_modules",
        dst_proj / ".venv",
        dst_root / "data",
        dst_root / "scratch",
        dst_proj / "scratch",
    ):
        assert not excluded.exists(), f"should be excluded: {excluded}"

    assert (dst_proj / "escape_link").is_symlink()
    assert os.readlink(dst_proj / "escape_link") == "/etc/hostname"

    sr = read_json(paths["sync_result"])
    assert sr["ok"] is True and sr["synced"] is True and sr["unreachable"] is None
    assert sr["keep_all_days"] == 7 and sr["keep_daily_days"] == 30
    assert sr["anomalies"] == []


def test_sync_unreachable_exits_0_tracks_count_and_clears_on_recovery(tmp_path: Path) -> None:
    """When desktop is unreachable (timeout/refused/no route), exit 0, record unreachable, clear once back."""
    paths = setup_sync_env(tmp_path, vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")

    t0 = 1797150000
    # 1) Connection timed out during config fetch -> rc=0, count=1, synced=False!
    r1 = run_sync(paths, now_ts=t0, extra_env={"TEST_SSH_UNREACHABLE": "Connection timed out"})
    assert r1.returncode == 0, r1.stderr
    sr1 = read_json(paths["sync_result"])
    assert sr1["ok"] is True and sr1["synced"] is False
    assert sr1["unreachable"]["count"] == 1
    first_since = sr1["unreachable"]["since"]

    # 2) Connection refused 10 minutes later -> rc=0, count=2, since preserved!
    r2 = run_sync(paths, now_ts=t0 + 600, extra_env={"TEST_SSH_UNREACHABLE": "Connection refused"})
    assert r2.returncode == 0, r2.stderr
    sr2 = read_json(paths["sync_result"])
    assert sr2["unreachable"]["count"] == 2
    assert sr2["unreachable"]["since"] == first_since

    # 3) No route to host during rsync (config succeeded, pull unreachable) -> rc=0, count=3!
    r3 = run_sync(paths, now_ts=t0 + 1200, extra_env={"TEST_PULL_UNREACHABLE": "No route to host"})
    assert r3.returncode == 0, r3.stderr
    sr3 = read_json(paths["sync_result"])
    assert sr3["ok"] is True and sr3["synced"] is False
    assert sr3["unreachable"]["count"] == 3
    assert sr3["unreachable"]["since"] == first_since

    # 4) Desktop comes back online -> sync runs, unreachable cleared to None!
    r4 = run_sync(paths, now_ts=t0 + 1800)
    assert r4.returncode == 0, r4.stderr
    sr4 = read_json(paths["sync_result"])
    assert sr4["ok"] is True and sr4["synced"] is True and sr4["unreachable"] is None
    assert read_json(paths["sync_state"])["unreachable"] is None
    assert (paths["mirror_dir"] / "data" / "projects" / "a.py").exists()


def test_sync_auth_and_protocol_failure_is_real_error(tmp_path: Path) -> None:
    """SSH authentication / host-key failures are real errors (rc!=0, ok=False, NOT unreachable)."""
    paths = setup_sync_env(tmp_path, vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")

    # Seed valid cached config first to verify auth failure is NEVER hidden behind cache!
    t0 = 1797150000
    assert run_sync(paths, now_ts=t0).returncode == 0

    for auth_err in (
        "zfsbackup@10.0.0.176: Permission denied (publickey).",
        "Host key verification failed.",
    ):
        r = run_sync(paths, now_ts=t0 + 1800, extra_env={"TEST_SSH_AUTH_FAIL": auth_err})
        assert r.returncode != 0
        sr = read_json(paths["sync_result"])
        assert sr["ok"] is False and sr["synced"] is False and sr["unreachable"] is None
        assert sr["errors"]

    # Auth failure on root@ pull channel is also a real error!
    r_pull = run_sync(
        paths,
        now_ts=t0 + 3600,
        extra_env={"TEST_PULL_AUTH_FAIL": "root@10.0.0.176: Permission denied (publickey)."},
    )
    assert r_pull.returncode != 0
    sr_p = read_json(paths["sync_result"])
    assert sr_p["ok"] is False and sr_p["synced"] is False and sr_p["unreachable"] is None


def test_sync_rc23_deleted_30_and_rc25_anomalies(tmp_path: Path) -> None:
    """Real rsync rc=23 with deleted=30 AND rc=25 max-delete both produce anomalies in sync-result.json."""
    # Case 1: rc=23 + deleted=30
    paths = setup_sync_env(tmp_path / "rc23", vault_dirs=["/data/projects"])
    src = paths["remote_data"] / "projects"
    for i in range(40):
        (src / f"orig_{i:02d}.py").write_text(f"v={i}\n", encoding="utf-8")
    t0 = 1797150000
    assert run_sync(paths, now_ts=t0).returncode == 0

    for i in range(30):
        (src / f"orig_{i:02d}.py").unlink()
        (src / f"new_{i:02d}.py").write_text(f"n={i}\n", encoding="utf-8")
    unreadable = src / "zzz_unreadable.py"
    unreadable.write_text("locked\n", encoding="utf-8")
    unreadable.chmod(0o000)
    try:
        r1 = run_sync(paths, now_ts=t0 + 25 * 60)
    finally:
        unreadable.chmod(0o644)

    assert r1.returncode != 0
    sr1 = read_json(paths["sync_result"])
    assert sr1["ok"] is False and sr1["synced"] is False
    assert sr1["dirs"]["/data/projects"]["rsync_rc"] == 23
    assert sr1["dirs"]["/data/projects"]["deleted_files"] == 30
    assert len(sr1["anomalies"]) == 1
    assert "rc=23" in sr1["anomalies"][0]["reason"] and "deleted_files=30" in sr1["anomalies"][0]["reason"]

    # Case 2: rc=25 (max-delete=50) -> synced=True (snapshot still eligible), ok=False, anomalies non-empty!
    paths2 = setup_sync_env(tmp_path / "rc25", vault_dirs=["/data/projects"])
    src2 = paths2["remote_data"] / "projects"
    for i in range(120):
        (src2 / f"f_{i:03d}.py").write_text("x\n", encoding="utf-8")
    assert run_sync(paths2, now_ts=t0).returncode == 0
    for f in src2.glob("f_*.py"):
        f.unlink()
    r2 = run_sync(paths2, now_ts=t0 + 25 * 60)
    assert r2.returncode != 0
    sr2 = read_json(paths2["sync_result"])
    assert sr2["synced"] is True and sr2["ok"] is False and sr2["errors"] == []
    assert sr2["dirs"]["/data/projects"]["rsync_rc"] == 25
    assert len(sr2["anomalies"]) == 1
    assert len(list((paths2["mirror_dir"] / "data" / "projects").glob("f_*.py"))) >= 70


def test_sync_immediate_backup_request_nonce_and_schedule_gate(tmp_path: Path) -> None:
    paths = setup_sync_env(tmp_path, vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")

    t0 = 1797150000
    assert run_sync(paths, now_ts=t0).returncode == 0
    run_id_0 = read_json(paths["sync_result"])["run_id"]

    # Within every_minutes (20m) without nonce -> quiet skip (sync-result unchanged).
    assert run_sync(paths, now_ts=t0 + 5 * 60).returncode == 0
    assert read_json(paths["sync_result"])["run_id"] == run_id_0

    # Oversized / illegal nonces ignored.
    for bad in ("x" * 65, "bad space", "line\n2"):
        paths["request_file"].write_text(bad, encoding="utf-8")
        assert run_sync(paths, now_ts=t0 + 6 * 60).returncode == 0
        assert read_json(paths["sync_result"])["run_id"] == run_id_0

    # Valid nonce -> runs immediately!
    paths["request_file"].write_text("nonce-001", encoding="utf-8")
    assert run_sync(paths, now_ts=t0 + 7 * 60).returncode == 0
    sr_imm = read_json(paths["sync_result"])
    assert sr_imm["run_id"] != run_id_0
    assert sr_imm["triggered_by_nonce"] == "nonce-001"

    # Same nonce 2 minutes later -> quiet skip.
    assert run_sync(paths, now_ts=t0 + 9 * 60).returncode == 0
    assert read_json(paths["sync_result"])["run_id"] == sr_imm["run_id"]


def test_sync_fallback_config_and_both_invalid_stops(tmp_path: Path) -> None:
    paths = setup_sync_env(tmp_path / "fb", vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    t0 = 1797150000
    assert run_sync(paths, now_ts=t0).returncode == 0

    evil_low = json.dumps({**DEFAULT_VAULT_CFG, "dirs": ["/data/projects"], "keep_all_days": 3})
    r_fb = run_sync(paths, now_ts=t0 + 25 * 60, extra_env={"TEST_RAW_CONFIG_JSON": evil_low})
    assert r_fb.returncode == 0, r_fb.stderr
    sr = read_json(paths["sync_result"])
    assert sr["effective_config"]["using_fallback_config"] is True

    # Both remote AND cache invalid -> stop sync, ok=False, rc!=0.
    paths2 = setup_sync_env(tmp_path / "both_bad", vault_dirs=["/data/projects"])
    (paths2["remote_data"] / "projects" / "keep.py").write_text("x\n", encoding="utf-8")
    write_json(
        paths2["sync_state"],
        {
            "last_success": None,
            "last_success_start": None,
            "last_valid_vault_config": {**DEFAULT_VAULT_CFG, "dirs": ["/data/projects", "/data/projects/sub"]},
            "last_request_nonce": None,
            "dir_file_counts": {},
            "known_dirs": [],
            "unreachable": None,
        },
    )
    evil_remote = json.dumps({**DEFAULT_VAULT_CFG, "dirs": ["/etc"]})
    r_bad = run_sync(paths2, now_ts=t0, extra_env={"TEST_RAW_CONFIG_JSON": evil_remote})
    assert r_bad.returncode != 0
    assert not (paths2["mirror_dir"] / "data" / "projects" / "keep.py").exists()


def test_sync_merges_host_status_into_vault_json_with_unreachable_and_host(tmp_path: Path) -> None:
    paths = setup_sync_env(tmp_path, vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")

    # Pre-populate host-status.json as written by PVE host code-vault-snap.
    t0 = 1797150000
    write_json(
        paths["host_status"],
        {
            "schema_version": 1,
            "ok": True,
            "started_at": "2026-12-13T00:00:00+00:00",
            "finished_at": "2026-12-13T00:00:05+00:00",
            "last_run_id": "prevrunid1234",
            "snapshot_taken": True,
            "latest_snapshot": "code-20261213-000000",
            "dataset": "vault/desktop-code",
            "dataset_used": 123456,
            "dataset_quota": 180 * 1024 * 1024 * 1024,
            "pool": "vault",
            "pool_percent": 18,
            "thinpool": "pve/data",
            "thinpool_data_percent": 22.5,
            "thinpool_metadata_percent": 9.0,
            "snapshots": [
                {
                    "name": "code-20261213-000000",
                    "createtxg": 101,
                    "guid": "G101",
                    "pve_time": t0 - 3600,
                    "pve_time_iso": datetime.datetime.fromtimestamp(t0 - 3600, datetime.timezone.utc).isoformat(),
                }
            ],
            "effective_retention": {
                "keep_all_days": 14,
                "keep_daily_days": 45,
                "keep_all_days_floor": 14,
                "keep_daily_days_floor": 45,
                "min_interval_minutes": 10,
            },
            "anomalies": [],
            "warnings": [],
            "errors": [],
        },
    )

    assert run_sync(paths, now_ts=t0).returncode == 0
    rep = read_json(paths["report_path"])
    assert rep["ok"] is True
    assert rep["unreachable"] is None
    assert rep["host"] == {
        "last_run": "2026-12-13T00:00:05+00:00",
        "last_run_id": "prevrunid1234",
        "ok": True,
        "errors": [],
    }
    assert rep["dataset"] == "vault/desktop-code"
    assert rep["pool_percent"] == 18
    assert len(rep["snapshots"]) == 1
    assert rep["effective_config"]["keep_all_days"] == 14
    assert rep["effective_config"]["keep_daily_days"] == 45


def test_sync_common_p1_4_combined_1mb_cap_pgid_error_and_units(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_p14_test")

    service = (SYSTEM_DIR / "code-vault-sync.service").read_text(encoding="utf-8")
    timer = (SYSTEM_DIR / "code-vault-sync.timer").read_text(encoding="utf-8")
    assert "User=vaultsync" in service
    assert "MemoryMax=" in service
    assert "TasksMax=" in service
    assert "OnCalendar=*:0/5" in timer
    assert "Persistent=true" in timer

    # Combined stdout + stderr > 1MB MUST fail!
    rc_c, out_c, err_c, bound_c = cvc.run_bounded(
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
    assert rc_c == -1 and bound_c is not None and "exceeded" in bound_c
    assert len(out_c) + len(err_c) <= 1024 * 1024

    # Orphan grandchild reaped when leader exits early!
    orphan_pid_file = tmp_path / "orphan.pid"
    rc_o, _, _, err_o = cvc.run_bounded(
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
    assert rc_o == 0 and err_o is None
    with pytest.raises(ProcessLookupError):
        os.kill(int(orphan_pid_file.read_text().strip()), 0)

    # PGID still alive after kill -> returns error!
    cvc2 = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_pgalive_test")
    monkeypatch.setattr(cvc2, "_ensure_process_group_gone", lambda _pgid, _proc: False)
    rc_pg, _, _, err_pg = cvc2.run_bounded(["/usr/bin/python3", "-c", "print('hi')"], timeout=5)
    assert rc_pg == -1 and err_pg is not None and "still alive" in err_pg

    # Report 3MB flood bounded cleanly & flock prevents concurrent sync runs.
    paths = setup_sync_env(tmp_path / "flood", vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "a.py").write_text("ok\n", encoding="utf-8")
    r_f = run_sync(paths, now_ts=1797150000, extra_env={"TEST_REPORT_FLOOD": "1"})
    assert r_f.returncode == 0 and "exceeded" in r_f.stderr.lower()

    with open(paths["sync_lock"], "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        r_lk = run_sync(paths, now_ts=1797155000)
        assert r_lk.returncode != 0 and "already running" in r_lk.stderr.lower()
