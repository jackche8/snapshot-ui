"""Tests for system/code-vault-sync (Round 9 host-driven LXC worker, real rsync + rrsync) and zfs-vault-agent (v2 contract)."""

from __future__ import annotations

import errno
import fcntl
import io
import json
import os
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from conftest import (
    AGENT_BIN,
    CODE_VAULT_COMMON_PATH,
    CODE_VAULT_SYNC_BIN,
    FAKELOGGER_BIN,
    SYNC_TEST_SHIM_BIN,
    SYSTEM_DIR,
    base_env,
    load_script_module,
    read_json,
    read_logger_lines,
    write_json,
)

DEFAULT_VAULT_CFG: dict[str, Any] = {
    "root": "/data",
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


def make_v2_report(
    *,
    source: str = "desktop",
    run_id: str = "run_test_00000001",
    host_time: str = "2026-12-13T10:00:00Z",
    host_seq: int = 0,
    status: str = "backed_up",
    ok: bool | None = None,
    triggered_by_nonce: str | None = None,
    last_success: str | None = "2026-12-13T10:00:00Z",
    last_snapshot: str | None = "2026-12-13T10:00:00Z",
    unreachable_since_last_report: dict[str, Any] | None = None,
    snapshots: list[dict[str, Any]] | None = None,
    anomalies: list[dict[str, Any]] | None = None,
    errors: list[str] | None = None,
    effective_config: dict[str, Any] | None = None,
    truncated: bool = False,
    truncated_fields: list[str] | None = None,
) -> dict[str, Any]:
    """Construct a schema_version=3 vault report (name kept for compatibility with UI test imports)."""
    return {
        "schema_version": 3,
        "source": source,
        "run_id": run_id,
        "host_time": host_time,
        "host_seq": host_seq,
        "status": status,
        "ok": (status == "backed_up") if ok is None else ok,
        "triggered_by_nonce": triggered_by_nonce,
        "last_success": last_success,
        "last_snapshot": last_snapshot,
        "unreachable_since_last_report": (
            unreachable_since_last_report
            if unreachable_since_last_report is not None
            else {"count": 0, "first": None, "last": None}
        ),
        "snapshots": (
            snapshots
            if snapshots is not None
            else [{"name": "code-20261213-100000", "creation": last_success or host_time, "complete": True}]
        ),
        "anomalies": list(anomalies or []),
        "errors": list(errors or []),
        "effective_config": (
            effective_config
            if effective_config is not None
            else {
                "keep_all_days": 7,
                "keep_daily_days": 30,
                "keep_all_days_floor": 7,
                "keep_daily_days_floor": 30,
                "every_minutes": 20,
                "dirs": ["/data/projects"],
                "using_fallback_config": False,
            }
        ),
        "truncated": truncated,
        "truncated_fields": list(truncated_fields or []),
    }


def create_ssh_wrapper(wrapper_path: Path) -> Path:
    """Multi-host SSH wrapper routing zfsbackup@<host> -> real zfs-vault-agent and root@<host> -> real rrsync -ro.

    Also verifies B4 per-source SSH identity key isolation (-i matches expected pull_key/report_key).
    """
    script = """#!/usr/bin/python3
import json, os, subprocess, sys

args = sys.argv[1:]
port = 22
identity_file = None
i = 0
while i < len(args):
    tok = args[i]
    if tok == "-p" and i + 1 < len(args):
        port = int(args[i + 1])
        i += 2
    elif tok == "-i" and i + 1 < len(args):
        identity_file = args[i + 1]
        i += 2
    elif tok in ("-o", "-l") and i + 1 < len(args):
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

user, host = target.split("@", 1) if "@" in target else ("", target)
hosts_map = json.loads(os.environ["TEST_HOSTS_MAP_JSON"])
key_hp = f"{host}:{port}"
hcfg = hosts_map.get(key_hp) or hosts_map.get(host)
if not hcfg:
    print(f"ssh: Could not resolve hostname {host}: Name or service not known", file=sys.stderr)
    sys.exit(255)

overrides_raw = os.environ.get("TEST_HOST_OVERRIDES_JSON", "")
if overrides_raw:
    ov_map = json.loads(overrides_raw)
    src_name = hcfg.get("name", "")
    if src_name in ov_map:
        hcfg = {**hcfg, **ov_map[src_name]}
    if host in ov_map:
        hcfg = {**hcfg, **ov_map[host]}

if user == "zfsbackup":
    expected_key = hcfg.get("expected_report_key")
    if expected_key and identity_file != expected_key:
        print(f"Permission denied (publickey): wrong report key {identity_file} != {expected_key}", file=sys.stderr)
        sys.exit(255)
else:
    expected_key = hcfg.get("expected_pull_key")
    if expected_key and identity_file != expected_key:
        print(f"Permission denied (publickey): wrong pull key {identity_file} != {expected_key}", file=sys.stderr)
        sys.exit(255)

sim_unreach = hcfg.get("unreachable", "")
if sim_unreach:
    print(f"ssh: connect to host {host} port {port}: {sim_unreach}", file=sys.stderr)
    sys.exit(255)

sim_auth = hcfg.get("auth_fail", "")
if sim_auth:
    print(sim_auth, file=sys.stderr)
    sys.exit(255)

if user == "zfsbackup":
    if remote_cmd.strip() == "report" and hcfg.get("report_ssh_fail"):
        print("fake-ssh: simulated report ssh failure", file=sys.stderr)
        sys.exit(255)
    if remote_cmd.strip() == "report" and hcfg.get("report_flood"):
        _ = sys.stdin.buffer.read()
        try:
            sys.stdout.buffer.write(b"F" * (3 * 1024 * 1024))
            sys.stdout.buffer.flush()
        except BrokenPipeError:
            pass
        sys.exit(0)
    if remote_cmd.strip() == "config" and hcfg.get("raw_config_json") is not None:
        sys.stdout.write(hcfg["raw_config_json"])
        sys.stdout.flush()
        if hcfg.get("raw_config_stderr"):
            sys.stderr.write(hcfg["raw_config_stderr"])
            sys.stderr.flush()
        sys.exit(int(hcfg.get("raw_config_rc", 0)))
    env = dict(os.environ)
    env["ZFS_AUTOSNAP_CONFIG"] = hcfg["config_path"]
    env["ZFS_VAULT_REPORT"] = hcfg["report_path"]
    env["ZFS_VAULT_REQUEST_FILE"] = hcfg["request_file"]
    env["FAKELOGGER_LOG"] = hcfg["agent_log"]
    if hcfg.get("agent_source_name"):
        env["ZFS_VAULT_SOURCE_NAME"] = hcfg["agent_source_name"]
    env["SSH_ORIGINAL_COMMAND"] = remote_cmd
    rc = subprocess.run([os.environ["TEST_AGENT_BIN"]], env=env, check=False).returncode
    sys.exit(rc)

sim_pull_unreach = hcfg.get("pull_unreachable", "")
if sim_pull_unreach:
    print(f"ssh: connect to host {host} port {port}: {sim_pull_unreach}", file=sys.stderr)
    sys.exit(255)

sim_pull_auth = hcfg.get("pull_auth_fail", "")
if sim_pull_auth:
    print(sim_pull_auth, file=sys.stderr)
    sys.exit(255)

env = dict(os.environ)
env["SSH_ORIGINAL_COMMAND"] = remote_cmd
rc = subprocess.run(["/usr/bin/rrsync", "-ro", hcfg["remote_root"]], env=env, check=False).returncode
sys.exit(rc)
"""
    wrapper_path.write_text(script, encoding="utf-8")
    wrapper_path.chmod(0o755)
    return wrapper_path


def setup_multi_sync_env(
    tmp_path: Path,
    source_specs: list[dict[str, Any]],
    *,
    delete_alert_min: int = 20,
    delete_alert_ratio: float = 0.10,
    max_delete_ratio: float = 0.2,
) -> dict[str, Any]:
    """Create a multi-source LXC sync environment (NO mirror_dir in sync.json; test override via env only)."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    mirror_base = tmp_path / "ct_mirror"
    state_base = tmp_path / "ct_state"
    keys_base = tmp_path / "ct_keys"
    for p in (mirror_base, state_base, keys_base):
        p.mkdir(parents=True, exist_ok=True)

    sync_sources_cfg: list[dict[str, Any]] = []
    hosts_map: dict[str, dict[str, Any]] = {}
    per_source: dict[str, dict[str, Path]] = {}

    for spec in source_specs:
        name = spec["name"]
        host = spec.get("host", f"{name}.test")
        port = spec.get("port", 22)
        rrsync_root = spec.get("rrsync_root", "/data")
        vault_dirs = spec.get("vault_dirs", [f"{rrsync_root}/projects"])
        write_remote_config = spec.get("write_remote_config", True)
        vault_overrides = spec.get("vault_overrides")

        src_root = tmp_path / f"remote_{name}"
        src_root.mkdir(parents=True, exist_ok=True)
        root_prefix = f"{rrsync_root}/"
        for d in vault_dirs:
            if d.startswith(root_prefix):
                (src_root / d[len(root_prefix) :]).mkdir(parents=True, exist_ok=True)

        cfg_path = tmp_path / f"etc_{name}" / "config.json"
        if write_remote_config:
            vault_section = dict(DEFAULT_VAULT_CFG)
            vault_section["root"] = rrsync_root
            vault_section["source_name"] = spec.get("source_name", name)
            vault_section["dirs"] = list(vault_dirs)
            vault_section["dir_excludes"] = {}
            if vault_overrides:
                vault_section.update(vault_overrides)
            write_json(
                cfg_path,
                {
                    "dirs": [rrsync_root],
                    "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
                    "retired": {},
                    "vault": vault_section,
                },
            )

        src_mirror = mirror_base / name
        src_state = state_base / name
        src_key_dir = keys_base / name
        req_dir = tmp_path / f"req_{name}"
        for d in (src_mirror, src_state, src_key_dir, req_dir):
            d.mkdir(parents=True, exist_ok=True)

        pull_key = src_key_dir / "id_pull"
        report_key = src_key_dir / "id_report"
        known_hosts = src_key_dir / "known_hosts"
        pull_key.write_text(f"FAKE_PULL_KEY_{name}\n", encoding="utf-8")
        report_key.write_text(f"FAKE_REPORT_KEY_{name}\n", encoding="utf-8")
        known_hosts.write_text("", encoding="utf-8")
        pull_key.chmod(0o600)
        report_key.chmod(0o600)

        report_path = tmp_path / f"vault_rep_{name}" / "vault.json"
        agent_log = tmp_path / f"agent_{name}.jsonl"
        req_file = req_dir / "request"

        sync_sources_cfg.append(
            {
                "name": name,
                "host": host,
                "port": port,
                "rrsync_root": rrsync_root,
                "pull_key": str(pull_key),
                "report_key": str(report_key),
                "known_hosts": str(known_hosts),
                "ssh_connect_timeout": spec.get("ssh_connect_timeout", 10),
            }
        )
        hosts_map[f"{host}:{port}"] = {
            "name": name,
            "remote_root": str(src_root),
            "config_path": str(cfg_path),
            "report_path": str(report_path),
            "request_file": str(req_file),
            "agent_log": str(agent_log),
            "expected_pull_key": str(pull_key),
            "expected_report_key": str(report_key),
        }
        per_source[name] = {
            "remote_data": src_root,
            "desktop_cfg": cfg_path,
            "mirror_dir": src_mirror,
            "state_dir": src_state,
            "sync_state": src_state / "sync-state.json",
            "sync_lock": src_state / ".sync.lock",
            "pull_key": pull_key,
            "report_key": report_key,
            "known_hosts": known_hosts,
            "report_path": report_path,
            "request_file": req_file,
            "agent_log": agent_log,
        }

    sync_cfg_path = tmp_path / "sync.json"
    write_json(
        sync_cfg_path,
        {
            "state_dir": str(state_base),
            "delete_alert_min": delete_alert_min,
            "delete_alert_ratio": delete_alert_ratio,
            "rsync_timeout": 60,
            "max_delete_ratio": max_delete_ratio,
            "ssh_connect_timeout": 10,
            "sources": sync_sources_cfg,
        },
    )

    ssh_wrapper = create_ssh_wrapper(tmp_path / "fake_ssh.py")
    return {
        "mirror_base": mirror_base,
        "state_base": state_base,
        "sync_cfg": sync_cfg_path,
        "sync_log": tmp_path / "sync_logger.jsonl",
        "ssh_wrapper": ssh_wrapper,
        "hosts_map": hosts_map,
        "sources": per_source,
    }


def setup_sync_env(
    tmp_path: Path,
    *,
    vault_dirs: list[str] | None = None,
    delete_alert_min: int = 20,
    delete_alert_ratio: float = 0.10,
    max_delete_ratio: float = 0.2,
    write_remote_config: bool = True,
    vault_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    multi = setup_multi_sync_env(
        tmp_path,
        [
            {
                "name": "desktop",
                "host": "10.0.0.176",
                "port": 22,
                "rrsync_root": "/data",
                "vault_dirs": vault_dirs if vault_dirs is not None else ["/data/projects"],
                "write_remote_config": write_remote_config,
                "vault_overrides": vault_overrides,
            }
        ],
        delete_alert_min=delete_alert_min,
        delete_alert_ratio=delete_alert_ratio,
        max_delete_ratio=max_delete_ratio,
    )
    desk = multi["sources"]["desktop"]
    return {**multi, **desk}


def run_sync_cmd(
    env_ctx: dict[str, Any],
    now_ts: int,
    *,
    source: str = "desktop",
    run_id: str = "run_test_00000001",
    host_overrides: dict[str, dict[str, Any]] | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    env = base_env(
        {
            "CODE_VAULT_SYNC_CONFIG": str(env_ctx["sync_cfg"]),
            "TEST_MIRROR_BASE_DIR": str(env_ctx["mirror_base"]),
            "CODE_VAULT_NOW": str(now_ts),
            "SSH_BIN": str(env_ctx["ssh_wrapper"]),
            "LOGGER_BIN": FAKELOGGER_BIN,
            "FAKELOGGER_LOG": str(env_ctx["sync_log"]),
            "TEST_AGENT_BIN": AGENT_BIN,
            "TEST_HOSTS_MAP_JSON": json.dumps(env_ctx["hosts_map"]),
        }
    )
    if host_overrides:
        env["TEST_HOST_OVERRIDES_JSON"] = json.dumps(host_overrides)
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [SYNC_TEST_SHIM_BIN, "sync", "--source", source, "--run-id", run_id],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert len(proc.stdout.encode("utf-8")) <= 256 * 1024
    payload = json.loads(proc.stdout)
    return proc, payload


def run_report_cmd(
    env_ctx: dict[str, Any],
    report_payload: dict[str, Any] | bytes,
    *,
    source: str = "desktop",
    run_id: str = "run_test_00000001",
    host_overrides: dict[str, dict[str, Any]] | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    env = base_env(
        {
            "CODE_VAULT_SYNC_CONFIG": str(env_ctx["sync_cfg"]),
            "SSH_BIN": str(env_ctx["ssh_wrapper"]),
            "LOGGER_BIN": FAKELOGGER_BIN,
            "FAKELOGGER_LOG": str(env_ctx["sync_log"]),
            "TEST_AGENT_BIN": AGENT_BIN,
            "TEST_HOSTS_MAP_JSON": json.dumps(env_ctx["hosts_map"]),
        }
    )
    if host_overrides:
        env["TEST_HOST_OVERRIDES_JSON"] = json.dumps(host_overrides)
    if extra_env:
        env.update(extra_env)
    stdin_bytes = (
        report_payload
        if isinstance(report_payload, bytes)
        else (json.dumps(report_payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    )
    return subprocess.run(
        [CODE_VAULT_SYNC_BIN, "report", "--source", source, "--run-id", run_id],
        input=stdin_bytes,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )


def test_zfs_vault_agent_r9_contract_strict_checks_and_compact_disk_size(tmp_path: Path) -> None:
    """Ruling #8 & vault-contract-r9.md: agent rejects failed+ok=True, host_time regression, writes compact JSON <=256KB."""
    cfg_path = tmp_path / "config.json"
    report_path = tmp_path / "vault" / "vault.json"
    request_file = tmp_path / "vault-request" / "request"
    request_file.parent.mkdir(parents=True)
    log_path = tmp_path / "agent.log"

    desk_vault = {**DEFAULT_VAULT_CFG, "source_name": "desktop"}
    write_json(
        cfg_path,
        {
            "dirs": ["/data"],
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
            "vault": desk_vault,
        },
    )

    def run_agent(
        orig_cmd: str | None,
        data: bytes = b"",
        *,
        env_source_name: str | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        extra = {
            "ZFS_AUTOSNAP_CONFIG": str(cfg_path),
            "ZFS_VAULT_REPORT": str(report_path),
            "ZFS_VAULT_REQUEST_FILE": str(request_file),
            "FAKELOGGER_LOG": str(log_path),
        }
        if orig_cmd is not None:
            extra["SSH_ORIGINAL_COMMAND"] = orig_cmd
        if env_source_name is not None:
            extra["ZFS_VAULT_SOURCE_NAME"] = env_source_name
        return subprocess.run(
            [AGENT_BIN],
            input=data,
            env=base_env(extra),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )

    # 1) config subcommand + nonce + bad vault rejections
    r_cfg = run_agent("config")
    assert r_cfg.returncode == 0, r_cfg.stderr.decode()
    out_cfg = json.loads(r_cfg.stdout.decode())
    assert out_cfg["request_nonce"] is None and out_cfg["source_name"] == "desktop"

    request_file.write_text("nonce-20261213-xyz\n", encoding="utf-8")
    assert json.loads(run_agent("config").stdout.decode())["request_nonce"] == "nonce-20261213-xyz"
    for bad_nonce in ("a" * 65, "has space", "line1\nline2", ""):
        request_file.write_text(bad_nonce, encoding="utf-8")
        assert json.loads(run_agent("config").stdout.decode())["request_nonce"] is None

    # 2) Valid v3 report accepted and written as COMPACT JSON (0o644)
    good1 = make_v2_report(source="desktop", run_id="run_ag_0001", host_time="2026-12-13T10:00:00Z", host_seq=100, status="backed_up")
    r_ok = run_agent("report", json.dumps(good1).encode("utf-8"))
    assert r_ok.returncode == 0, r_ok.stderr.decode()
    raw_disk = report_path.read_bytes()
    assert len(raw_disk.splitlines()) == 1  # compact single-line JSON!
    assert len(raw_disk) <= 256 * 1024
    assert json.loads(raw_disk) == good1
    assert stat.S_IMODE(report_path.stat().st_mode) == 0o644

    # 3) Review-snap6 counterexample: status="failed" with ok=True MUST be rejected (rc=2)!
    for bad_rep in (
        make_v2_report(run_id="run_ag_bad1", host_time="2026-12-13T10:05:00Z", host_seq=200, status="failed", ok=True),
        make_v2_report(run_id="run_ag_bad2", host_time="2026-12-13T10:05:00Z", host_seq=200, status="partial", ok=True),
        make_v2_report(run_id="run_ag_bad3", host_time="2026-12-13T10:05:00Z", host_seq=200, status="backed_up", ok=False),
        make_v2_report(run_id="run_ag_bad4", host_time="2026-12-13T10:05:00Z", host_seq=200, status="synced_awaiting_snapshot", ok=False),
        make_v2_report(source="laptop", run_id="run_ag_bad5", host_time="2026-12-13T10:05:00Z", host_seq=200, status="backed_up"),
        {**make_v2_report(run_id="run_ag_bad6", host_time="2026-12-13T10:05:00Z", host_seq=200), "schema_version": 2},
        {**make_v2_report(run_id="run_ag_bad6b", host_time="2026-12-13T10:05:00Z", host_seq=200), "schema_version": 1},
        {**make_v2_report(run_id="run_ag_bad7", host_time="2026-12-13T10:05:00Z", host_seq=200), "extra_key": 1},
        {**make_v2_report(run_id="run_ag_bad8", host_time="2026-12-13T10:05:00Z"), "host_seq": -1},
        {**make_v2_report(run_id="run_ag_bad9", host_time="2026-12-13T10:05:00Z"), "host_seq": True},
    ):
        assert run_agent("report", json.dumps(bad_rep).encode("utf-8")).returncode == 2
        assert read_json(report_path) == good1

    # 4) Monotonic host_seq enforcement (host_time no longer determines ordering):
    #    - Lower host_seq (even with later host_time!) -> REJECT (rc=2)!
    older = make_v2_report(run_id="run_ag_old1", host_time="2026-12-13T12:00:00Z", host_seq=99, status="backed_up")
    assert run_agent("report", json.dumps(older).encode("utf-8")).returncode == 2
    #    - Equal host_seq with DIFFERENT run_id -> REJECT (rc=2)!
    same_seq_diff_id = make_v2_report(run_id="run_ag_diff", host_time="2026-12-13T12:00:00Z", host_seq=100, status="backed_up")
    assert run_agent("report", json.dumps(same_seq_diff_id).encode("utf-8")).returncode == 2
    #    - Equal host_seq with SAME run_id -> ALLOWED (idempotent retry)!
    assert run_agent("report", json.dumps(good1).encode("utf-8")).returncode == 0
    #    - Higher host_seq with EARLIER host_time (wall clock rolled back!) -> ACCEPTED (rc=0)!
    rolled_back = make_v2_report(
        run_id="run_ag_rb1",
        host_time="2026-12-12T08:00:00Z",
        host_seq=150,
        status="backed_up",
        last_success="2026-12-12T08:00:00Z",
        last_snapshot="2026-12-12T08:00:00Z",
    )
    assert run_agent("report", json.dumps(rolled_back).encode("utf-8")).returncode == 0
    assert read_json(report_path)["run_id"] == "run_ag_rb1"

    # 5) Large valid report (~245KB compact) does NOT bloat past 256KB on disk (review-snap6 non-blocker #3)!
    many_anoms = [
        {
            "dir": "/data/projects",
            "reason": f"anomaly_{i:03d}_" + "x" * 450,
            "last_snapshot_before": "2026-12-13T10:00:00Z",
            "recoverable_until": "2026-12-20T10:00:00Z",
        }
        for i in range(100)
    ]
    many_snaps = [
        {"name": f"code-20261213-{i:06d}", "creation": "2026-12-13T10:05:00Z", "complete": True}
        for i in range(200)
    ]
    large_rep = make_v2_report(
        run_id="run_ag_large",
        host_time="2026-12-13T10:05:00Z",
        host_seq=200,
        status="partial",
        anomalies=many_anoms,
        snapshots=many_snaps,
        errors=[f"err_{i:03d}_" + "e" * 450 for i in range(100)],
    )
    large_compact = (json.dumps(large_rep, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    assert len(large_compact) <= 256 * 1024
    assert run_agent("report", large_compact).returncode == 0
    assert len(report_path.read_bytes()) <= 256 * 1024

    # 6) Duplicate keys, lone surrogates, oversize, missing local source_name, disallowed commands all rejected (rc=2)!
    dup_key = b'{"source":"laptop","source":"desktop"}'
    lone_surr = json.dumps(good1).replace("desktop", "desktop\\ud800").encode("utf-8")
    oversize = b'{"x":"' + b"a" * (256 * 1024 + 10) + b'"}'
    for bad_raw in (dup_key, lone_surr, oversize, b"", b"{bad", b"[1,2]", b'{"x": NaN}'):
        assert run_agent("report", bad_raw).returncode == 2
    for bad_cmd in (None, "", "id", "config extra", "report extra"):
        assert run_agent(bad_cmd).returncode == 2

    write_json(cfg_path, {"vault": DEFAULT_VAULT_CFG})  # no source_name
    good2 = make_v2_report(run_id="run_ag_0002", host_time="2026-12-13T10:10:00Z", host_seq=300)
    assert run_agent("report", json.dumps(good2).encode("utf-8")).returncode == 2
    assert run_agent("report", json.dumps(good2).encode("utf-8"), env_source_name="desktop").returncode == 0
    assert len(read_logger_lines(log_path)) >= 14


def test_b4_sync_config_rejects_duplicate_targets_shared_keys_mirror_dir_and_bad_roots(tmp_path: Path) -> None:
    """Ruling #6 & B4 repro: sync.json MUST reject mirror_dir override, duplicate host:port, shared keys, bad roots."""
    sync_mod = load_script_module(Path(CODE_VAULT_SYNC_BIN), "code_vault_sync_val_mod")

    def make_src(
        name: str,
        host: str = "10.0.0.176",
        port: int = 22,
        rrsync_root: str = "/data",
        pull_key: str | None = None,
        report_key: str | None = None,
        known_hosts: str | None = None,
    ) -> dict[str, Any]:
        return {
            "name": name,
            "host": host,
            "port": port,
            "rrsync_root": rrsync_root,
            "pull_key": pull_key or f"/etc/code-vault/keys/{name}/id_pull",
            "report_key": report_key or f"/etc/code-vault/keys/{name}/id_report",
            "known_hosts": known_hosts or f"/etc/code-vault/keys/{name}/known_hosts",
        }

    cfg_p = tmp_path / "sync_val.json"

    # Valid two-source config without mirror_dir passes.
    write_json(
        cfg_p,
        {
            "sources": [
                make_src("desktop", host="10.0.0.176", port=22, rrsync_root="/data"),
                make_src("laptop", host="10.0.0.180", port=22, rrsync_root="/home/alice"),
            ]
        },
    )
    assert sync_mod.load_sync_config(str(cfg_p))[1] is None

    # Review-snap6 counterexample #5 (Ruling #6): mirror_dir in sync.json MUST be REJECTED!
    write_json(
        cfg_p,
        {
            "mirror_dir": "/tmp/hijacked_mirror",
            "sources": [make_src("desktop")],
        },
    )
    p_mir, e_mir = sync_mod.load_sync_config(str(cfg_p))
    assert p_mir is None and e_mir is not None and "mirror_dir" in e_mir

    # Bad source names, duplicate source names, duplicate host:port, pull_key==report_key, shared keys, bad rrsync_root.
    for bad_name in ("", "Desktop", "my_pc", "-lead", "a" * 33, "a/b", "../etc", "pc.1"):
        write_json(cfg_p, {"sources": [make_src(bad_name)]})
        assert sync_mod.load_sync_config(str(cfg_p))[0] is None

    write_json(cfg_p, {"sources": [make_src("desktop", host="10.0.0.176"), make_src("desktop", host="10.0.0.177")]})
    assert sync_mod.load_sync_config(str(cfg_p))[0] is None

    write_json(cfg_p, {"sources": [make_src("desktop", host="hostA.lan", port=22), make_src("laptop", host="HOSTA.lan", port=22)]})
    assert "duplicate ssh target" in (sync_mod.load_sync_config(str(cfg_p))[1] or "").lower()

    write_json(cfg_p, {"sources": [make_src("desktop", pull_key="/k/same", report_key="/k/same")]})
    assert "distinct" in (sync_mod.load_sync_config(str(cfg_p))[1] or "").lower()

    write_json(
        cfg_p,
        {
            "sources": [
                make_src("desktop", host="10.0.0.176", pull_key="/k/shared"),
                make_src("laptop", host="10.0.0.180", pull_key="/k/shared"),
            ]
        },
    )
    assert "shares key" in (sync_mod.load_sync_config(str(cfg_p))[1] or "").lower()

    for bad_root in ("/", "/data/", "/home/../etc", "relative/dir", "/data/*"):
        write_json(cfg_p, {"sources": [make_src("desktop", rrsync_root=bad_root)]})
        assert sync_mod.load_sync_config(str(cfg_p))[0] is None


def test_r9_item4_remote_wrong_source_name_aborts_without_cache_fallback(tmp_path: Path) -> None:
    """Review-snap6 counterexample #6 (Ruling #6): remote wrong/missing source_name MUST abort immediately WITHOUT cache fallback!"""
    paths = setup_sync_env(tmp_path, vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "v1.py").write_text("v1\n", encoding="utf-8")
    t0 = 1797150000

    # Round 0 succeeds -> populates last_valid_vault_config cache on container!
    p0, sr0 = run_sync_cmd(paths, now_ts=t0, run_id="run_sn_0001")
    assert p0.returncode == 0 and sr0["outcome"] == "synced"
    assert read_json(paths["sync_state"])["last_valid_vault_config"] is not None

    # Update remote file to prove rsync does NOT run when source_name mismatches!
    (paths["remote_data"] / "projects" / "should_not_sync.py").write_text("nope\n", encoding="utf-8")

    # Case 1: Remote returns wrong source_name ("laptop" instead of "desktop") -> ABORT, NO fallback!
    wrong_sn = json.dumps({**DEFAULT_VAULT_CFG, "source_name": "laptop", "dirs": ["/data/projects"]})
    p1, sr1 = run_sync_cmd(
        paths,
        now_ts=t0 + 25 * 60,
        run_id="run_sn_0002",
        host_overrides={"desktop": {"raw_config_json": wrong_sn}},
    )
    assert p1.returncode != 0
    assert sr1["outcome"] == "failed" and sr1["synced"] is False and sr1["ok"] is False
    assert any("source_name" in e for e in sr1["errors"])
    assert not (paths["mirror_dir"] / "data" / "projects" / "should_not_sync.py").exists()

    # 2) Case 2: Remote omits source_name altogether -> ABORT, NO fallback!
    missing_sn = json.dumps({**DEFAULT_VAULT_CFG, "dirs": ["/data/projects"]})
    p2, sr2 = run_sync_cmd(
        paths,
        now_ts=t0 + 50 * 60,
        run_id="run_sn_0003",
        host_overrides={"desktop": {"raw_config_json": missing_sn}},
    )
    assert p2.returncode != 0
    assert sr2["outcome"] == "failed" and sr2["synced"] is False
    assert not (paths["mirror_dir"] / "data" / "projects" / "should_not_sync.py").exists()

    # Case 3 (Round 10 Group 2 counterexample): Remote exits NON-ZERO (rc=1, rc=2, rc=255)
    # while stdout carries another source_name ("laptop") -> MUST immediately abort WITHOUT cache fallback!
    for bad_rc, bad_err in ((1, "remote error"), (2, "disallowed"), (255, "connection closed")):
        p3, sr3 = run_sync_cmd(
            paths,
            now_ts=t0 + 75 * 60,
            run_id=f"run_sn_rc{bad_rc:03d}",
            host_overrides={
                "desktop": {
                    "raw_config_json": wrong_sn,
                    "raw_config_rc": bad_rc,
                    "raw_config_stderr": bad_err,
                }
            },
        )
        assert p3.returncode != 0
        assert sr3["outcome"] == "failed" and sr3["synced"] is False and sr3["ok"] is False
        assert any("source_name" in e for e in sr3["errors"])
        assert not (paths["mirror_dir"] / "data" / "projects" / "should_not_sync.py").exists()


def test_r10_group2_prod_sync_ignores_mirror_env_and_writes_run_marker(tmp_path: Path) -> None:
    """Round 10 Group 2: production code-vault-sync has NO CODE_VAULT_TEST_MIRROR_DIR switch; shim writes .code-vault-run."""
    prod_src = Path(CODE_VAULT_SYNC_BIN).read_text(encoding="utf-8")
    assert "CODE_VAULT_TEST_MIRROR_DIR" not in prod_src

    paths = setup_sync_env(tmp_path / "marker", vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    (paths["remote_data"] / "projects" / "b.py").write_text("v2\n", encoding="utf-8")
    t0 = 1797150000

    # Calling PRODUCTION binary with CODE_VAULT_TEST_MIRROR_DIR pointing at a writable temp dir MUST NOT write there!
    decoy_mirror = tmp_path / "decoy_mirror"
    (decoy_mirror / "desktop").mkdir(parents=True)
    env_prod = base_env(
        {
            "CODE_VAULT_SYNC_CONFIG": str(paths["sync_cfg"]),
            "CODE_VAULT_TEST_MIRROR_DIR": str(decoy_mirror),
            "CODE_VAULT_NOW": str(t0),
            "SSH_BIN": str(paths["ssh_wrapper"]),
            "LOGGER_BIN": FAKELOGGER_BIN,
            "FAKELOGGER_LOG": str(paths["sync_log"]),
            "TEST_AGENT_BIN": AGENT_BIN,
            "TEST_HOSTS_MAP_JSON": json.dumps(paths["hosts_map"]),
        }
    )
    p_prod = subprocess.run(
        [CODE_VAULT_SYNC_BIN, "sync", "--source", "desktop", "--run-id", "run_prod_env_01"],
        env=env_prod,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    # Production tries fixed `/mirror/desktop` (missing in unprivileged test) -> fails cleanly, decoy stays empty!
    assert p_prod.returncode != 0
    assert list((decoy_mirror / "desktop").iterdir()) == []

    # Via test shim: `.code-vault-run` is written atomically at mirror root and survives rsync --delete!
    p1, sr1 = run_sync_cmd(paths, now_ts=t0, run_id="run_mark_0001")
    assert p1.returncode == 0 and sr1["outcome"] == "synced"
    marker = paths["mirror_dir"] / ".code-vault-run"
    assert marker.is_file() and not marker.is_symlink()
    assert marker.read_text(encoding="utf-8").strip() == "run_mark_0001"

    # Delete a file in source so rsync --delete runs -> `.code-vault-run` updates to new run_id & is NOT deleted!
    (paths["remote_data"] / "projects" / "b.py").unlink()
    p2, sr2 = run_sync_cmd(paths, now_ts=t0 + 25 * 60, run_id="run_mark_0002")
    assert p2.returncode == 0 and sr2["outcome"] == "synced"
    assert not (paths["mirror_dir"] / "data" / "projects" / "b.py").exists()
    assert marker.read_text(encoding="utf-8").strip() == "run_mark_0002"


def test_r10_group4_agent_flock_interleaving_and_fail_closed_prev_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 10 Group 4 counterexample: concurrent older backed_up vs newer failed CANNOT interleave; corrupt/unreadable existing report -> rc=2!"""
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
            "vault": {**DEFAULT_VAULT_CFG, "source_name": "desktop"},
        },
    )

    def run_agent_proc(payload: dict[str, Any]) -> subprocess.CompletedProcess[bytes]:
        raw = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        return subprocess.run(
            [AGENT_BIN],
            input=raw,
            env=base_env(
                {
                    "SSH_ORIGINAL_COMMAND": "report",
                    "ZFS_AUTOSNAP_CONFIG": str(cfg_path),
                    "ZFS_VAULT_REPORT": str(report_path),
                    "ZFS_VAULT_REQUEST_FILE": str(request_file),
                    "FAKELOGGER_LOG": str(log_path),
                }
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )

    # 1) Deterministic interleaving counterexample (fails WITHOUT `.vault.lock`, passes WITH `.vault.lock`):
    #    - Thread 1 submits OLDER backed_up (10:00) and pauses inside atomic_write_bytes for 0.35s.
    #    - While Thread 1 is paused, real subprocess submits NEWER failed (10:05).
    #    - WITH `.vault.lock`: subprocess blocks until Thread 1 finishes writing 10:00, THEN writes 10:05 failed!
    #      Final on-disk vault.json MUST be 10:05 failed (older backed_up MUST NOT overwrite newer failed!).
    agent_mod = load_script_module(Path(AGENT_BIN), "agent_r10_lock_mod")
    entered_write = threading.Event()
    orig_atomic = agent_mod.atomic_write_bytes

    def slow_atomic(path: str, raw_bytes: bytes, mode: int = 0o644) -> None:
        entered_write.set()
        time.sleep(0.35)
        orig_atomic(path, raw_bytes, mode=mode)

    monkeypatch.setattr(agent_mod, "atomic_write_bytes", slow_atomic)

    older_ok = make_v2_report(
        source="desktop", run_id="run_race_old01", host_time="2026-12-13T10:00:00Z", host_seq=100, status="backed_up"
    )
    newer_fail = make_v2_report(
        source="desktop", run_id="run_race_new02", host_time="2026-12-13T10:05:00Z", host_seq=200, status="failed", errors=["failed"]
    )
    older_bytes = (json.dumps(older_ok, separators=(",", ":")) + "\n").encode("utf-8")

    t1_rc: list[int] = []

    def _run_t1() -> None:
        fake_stdin = type("FakeStdin", (), {"buffer": io.BytesIO(older_bytes)})()
        monkeypatch.setattr(agent_mod.sys, "stdin", fake_stdin)
        t1_rc.append(agent_mod.cmd_report(FAKELOGGER_BIN, str(cfg_path), str(report_path)))

    th = threading.Thread(target=_run_t1)
    th.start()
    assert entered_write.wait(timeout=5.0), "thread 1 never entered atomic_write_bytes"
    # Spawn real agent subprocess with NEWER failed report while Thread 1 is paused inside lock!
    proc_new = run_agent_proc(newer_fail)
    th.join(timeout=5.0)
    assert t1_rc == [0]
    assert proc_new.returncode == 0, proc_new.stderr.decode()
    assert (report_path.parent / ".vault.lock").exists()
    final_disk = read_json(report_path)
    assert final_disk["run_id"] == "run_race_new02"
    assert final_disk["status"] == "failed" and final_disk["ok"] is False

    # Reverse direction: Thread 1 holds lock writing host_seq=300 failed; concurrent older host_seq=250 backed_up MUST exit 2!
    entered_write.clear()
    newest_fail = make_v2_report(
        source="desktop", run_id="run_race_new03", host_time="2026-12-13T10:10:00Z", host_seq=300, status="failed", errors=["failed2"]
    )
    stale_ok = make_v2_report(
        source="desktop", run_id="run_race_old04", host_time="2026-12-13T10:08:00Z", host_seq=250, status="backed_up"
    )
    newest_bytes = (json.dumps(newest_fail, separators=(",", ":")) + "\n").encode("utf-8")
    t2_rc: list[int] = []

    def _run_t2() -> None:
        fake_stdin = type("FakeStdin", (), {"buffer": io.BytesIO(newest_bytes)})()
        monkeypatch.setattr(agent_mod.sys, "stdin", fake_stdin)
        t2_rc.append(agent_mod.cmd_report(FAKELOGGER_BIN, str(cfg_path), str(report_path)))

    th2 = threading.Thread(target=_run_t2)
    th2.start()
    assert entered_write.wait(timeout=5.0)
    proc_stale = run_agent_proc(stale_ok)
    th2.join(timeout=5.0)
    assert t2_rc == [0]
    assert proc_stale.returncode == 2
    assert read_json(report_path)["run_id"] == "run_race_new03"

    # 2) Existing report exists but is corrupt, empty, missing host_seq, or unreadable -> MUST refuse overwrite (rc=2)!
    next_ok = make_v2_report(
        source="desktop", run_id="run_after_bad1", host_time="2026-12-13T10:20:00Z", host_seq=400, status="backed_up"
    )
    for label, content in (
        ("corrupt_json", b"{not valid json"),
        ("empty_file", b""),
        ("missing_host_seq", b'{"schema_version":3,"source":"desktop","host_time":"2026-12-13T10:00:00Z"}'),
    ):
        report_path.write_bytes(content)
        r_bad = run_agent_proc(next_ok)
        assert r_bad.returncode == 2, f"{label} should refuse overwrite with rc=2"
        assert report_path.read_bytes() == content

    # Unreadable existing report (chmod 000) -> refuse overwrite (rc=2)!
    report_path.write_text(json.dumps(newest_fail), encoding="utf-8")
    report_path.chmod(0o000)
    try:
        r_perm = run_agent_proc(next_ok)
        assert r_perm.returncode == 2
    finally:
        report_path.chmod(0o644)
    assert read_json(report_path)["run_id"] == "run_race_new03"

    # 3) Round 10 Group 3: agent rejects invalid truncated_fields enum and unconfigured anomaly dir (rc=2)!
    bad_tf = make_v2_report(
        source="desktop",
        run_id="run_bad_tf01",
        host_time="2026-12-13T10:25:00Z",
        status="partial",
        truncated=True,
        truncated_fields=["vault/sources/laptop"],
    )
    assert run_agent_proc(bad_tf).returncode == 2

    bad_anom_dir = make_v2_report(
        source="desktop",
        run_id="run_bad_ad01",
        host_time="2026-12-13T10:25:00Z",
        status="partial",
        anomalies=[
            {
                "dir": "/data/not-configured",
                "reason": "源目录为空",
                "last_snapshot_before": None,
                "recoverable_until": None,
            }
        ],
    )
    assert run_agent_proc(bad_anom_dir).returncode == 2


def test_sync_multi_host_per_source_keys_cli_schedule_and_report_delivery(tmp_path: Path) -> None:
    """Two hosts (desktop:/data + laptop:/home/alice): host-driven sync|report CLI, dedicated keys, independent schedule."""
    ctx = setup_multi_sync_env(
        tmp_path,
        [
            {
                "name": "desktop",
                "host": "10.0.0.176",
                "port": 22,
                "rrsync_root": "/data",
                "vault_dirs": ["/data/projects"],
                "vault_overrides": {"every_minutes": 20},
            },
            {
                "name": "laptop",
                "host": "10.0.0.180",
                "port": 2222,
                "rrsync_root": "/home/alice",
                "vault_dirs": ["/home/alice/code"],
                "vault_overrides": {"every_minutes": 30},
            },
        ],
    )
    desk = ctx["sources"]["desktop"]
    lap = ctx["sources"]["laptop"]

    (desk["remote_data"] / "projects" / "desk_secret.py").write_text("desktop=1\n", encoding="utf-8")
    (lap["remote_data"] / "code" / "laptop_secret.py").write_text("laptop=1\n", encoding="utf-8")

    t0 = 1797150000
    p_d0, r_d0 = run_sync_cmd(ctx, now_ts=t0, source="desktop", run_id="run_desk_0001")
    p_l0, r_l0 = run_sync_cmd(ctx, now_ts=t0, source="laptop", run_id="run_lap_0001")
    assert p_d0.returncode == 0 and r_d0["outcome"] == "synced" and r_d0["run_id"] == "run_desk_0001"
    assert p_l0.returncode == 0 and r_l0["outcome"] == "synced" and r_l0["run_id"] == "run_lap_0001"
    assert not (desk["state_dir"] / "sync-result.json").exists()
    assert (desk["mirror_dir"] / "data" / "projects" / "desk_secret.py").exists()
    assert (lap["mirror_dir"] / "home" / "alice" / "code" / "laptop_secret.py").exists()

    # Deliver v2 contract reports using dedicated per-source report keys.
    rep_d = make_v2_report(source="desktop", run_id="run_desk_0001", status="backed_up")
    rep_l = make_v2_report(source="laptop", run_id="run_lap_0001", status="backed_up")
    assert run_report_cmd(ctx, rep_d, source="desktop", run_id="run_desk_0001").returncode == 0
    assert run_report_cmd(ctx, rep_l, source="laptop", run_id="run_lap_0001").returncode == 0
    assert read_json(desk["report_path"]) == rep_d
    assert read_json(lap["report_path"]) == rep_l

    # Reject mismatched source, run_id, or invalid status/ok in report subcommand before SSH!
    assert run_report_cmd(ctx, rep_l, source="desktop", run_id="run_lap_0001").returncode != 0
    assert run_report_cmd(ctx, rep_d, source="desktop", run_id="run_wrong_id").returncode != 0
    bad_ok = make_v2_report(source="desktop", run_id="run_desk_0001", status="failed", ok=True)
    assert run_report_cmd(ctx, bad_ok, source="desktop", run_id="run_desk_0001").returncode != 0

    # At t0 + 25m: desktop due & online; laptop offline -> desktop synced, laptop unreachable (rc=0)!
    p_d1, r_d1 = run_sync_cmd(ctx, now_ts=t0 + 25 * 60, source="desktop", run_id="run_desk_0002")
    p_l1, r_l1 = run_sync_cmd(
        ctx,
        now_ts=t0 + 25 * 60,
        source="laptop",
        run_id="run_lap_0002",
        host_overrides={"laptop": {"unreachable": "Connection timed out"}},
    )
    assert p_d1.returncode == 0 and r_d1["outcome"] == "synced"
    assert p_l1.returncode == 0 and r_l1["outcome"] == "unreachable" and r_l1["unreachable"]["count"] == 1

    # At t0 + 30m: laptop returns online with nonce while desktop is not due!
    lap["request_file"].write_text("lap-nonce-01", encoding="utf-8")
    p_d2, r_d2 = run_sync_cmd(ctx, now_ts=t0 + 30 * 60, source="desktop", run_id="run_desk_0003")
    p_l2, r_l2 = run_sync_cmd(ctx, now_ts=t0 + 30 * 60, source="laptop", run_id="run_lap_0003")
    assert p_d2.returncode == 0 and r_d2["outcome"] == "skipped_not_due"
    assert p_l2.returncode == 0 and r_l2["outcome"] == "synced" and r_l2["triggered_by_nonce"] == "lap-nonce-01"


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

    proc, sr = run_sync_cmd(paths, now_ts=1797150000, run_id="run_git_0001")
    assert proc.returncode == 0, proc.stderr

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
    assert sr["outcome"] == "synced" and sr["ok"] is True


def test_r9_item1_sync_rc24_synced_two_dir_partial_and_sole_dir_fail(tmp_path: Path) -> None:
    """Ruling #4: rc=24 -> synced(rc=0); 2 dirs (1 ok + 1 rc=23) -> partial(rc=0); sole dir rc=23/rc=25 -> failed(rc=1)."""
    t0 = 1797150000

    # 1) rc=24 -> outcome="synced", ok=True, rc=0
    paths24 = setup_sync_env(tmp_path / "rc24", vault_dirs=["/data/projects"])
    (paths24["remote_data"] / "projects" / "live.py").write_text("v=1\n", encoding="utf-8")
    fake_rsync24 = tmp_path / "rsync24.sh"
    fake_rsync24.write_text('#!/bin/sh\n/usr/bin/rsync "$@"\nexit 24\n', encoding="utf-8")
    fake_rsync24.chmod(0o755)
    p24, sr24 = run_sync_cmd(paths24, now_ts=t0, run_id="run_rc24_001", extra_env={"RSYNC_BIN": str(fake_rsync24)})
    assert p24.returncode == 0 and sr24["outcome"] == "synced" and sr24["ok"] is True
    assert sr24["dirs"]["/data/projects"]["rsync_rc"] == 24

    # 2) Two dirs: /data/projects succeeds (rc=0), /data/backup has unreadable file (rc=23) -> outcome="partial", rc=0!
    paths_p = setup_sync_env(tmp_path / "two_partial", vault_dirs=["/data/projects", "/data/backup"])
    (paths_p["remote_data"] / "projects" / "ok.py").write_text("ok=1\n", encoding="utf-8")
    (paths_p["remote_data"] / "backup" / "ok2.py").write_text("ok=2\n", encoding="utf-8")
    locked = paths_p["remote_data"] / "backup" / "zzz_locked.py"
    locked.write_text("secret\n", encoding="utf-8")
    locked.chmod(0o000)
    try:
        pp, srp = run_sync_cmd(paths_p, now_ts=t0, run_id="run_part_001")
    finally:
        locked.chmod(0o644)
    assert pp.returncode == 0, pp.stderr
    assert srp["outcome"] == "partial" and srp["synced"] is True and srp["ok"] is False
    assert srp["dirs"]["/data/projects"]["rsync_rc"] == 0
    assert srp["dirs"]["/data/backup"]["rsync_rc"] == 23 and srp["dirs"]["/data/backup"]["error"]

    # 3) Sole dir hitting real rsync rc=23 -> ZERO dirs succeeded with rc in (0,24) -> outcome="failed", rc=1!
    paths23 = setup_sync_env(tmp_path / "sole_rc23", vault_dirs=["/data/projects"])
    (paths23["remote_data"] / "projects" / "ok.py").write_text("x\n", encoding="utf-8")
    l23 = paths23["remote_data"] / "projects" / "locked.py"
    l23.write_text("no\n", encoding="utf-8")
    l23.chmod(0o000)
    try:
        p23, sr23 = run_sync_cmd(paths23, now_ts=t0, run_id="run_f23_001")
    finally:
        l23.chmod(0o644)
    assert p23.returncode != 0
    assert sr23["outcome"] == "failed" and sr23["synced"] is False and sr23["ok"] is False
    assert sr23["dirs"]["/data/projects"]["rsync_rc"] == 23

    # 4) Sole dir hitting real rsync rc=25 (max-delete) -> outcome="failed", rc=1, mirror preserved (>=70 files)!
    paths25 = setup_sync_env(tmp_path / "sole_rc25", vault_dirs=["/data/projects"])
    src2 = paths25["remote_data"] / "projects"
    for i in range(120):
        (src2 / f"f_{i:03d}.py").write_text("x\n", encoding="utf-8")
    assert run_sync_cmd(paths25, now_ts=t0, run_id="run_rc25_000")[0].returncode == 0
    for f in src2.glob("f_*.py"):
        f.unlink()
    p25, sr25 = run_sync_cmd(paths25, now_ts=t0 + 25 * 60, run_id="run_rc25_001")
    assert p25.returncode != 0
    assert sr25["outcome"] == "failed" and sr25["synced"] is False and sr25["ok"] is False
    assert sr25["dirs"]["/data/projects"]["rsync_rc"] == 25
    assert len(list((paths25["mirror_dir"] / "data" / "projects").glob("f_*.py"))) >= 70


def test_sync_unreachable_auth_fallback_nonce_and_b8_cap(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify unreachable(rc=0), auth fail(rc=1), fallback on non-identity invalid config, nonce, and B8 <=256KB cap."""
    paths = setup_sync_env(tmp_path / "misc", vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    t0 = 1797150000

    # Unreachable -> rc=0, outcome="unreachable"
    pu, sru = run_sync_cmd(paths, now_ts=t0, run_id="run_u_0001", host_overrides={"desktop": {"unreachable": "Connection timed out"}})
    assert pu.returncode == 0 and sru["outcome"] == "unreachable" and sru["unreachable"]["count"] == 1

    # Auth fail -> rc!=0, outcome="failed"
    pa, sra = run_sync_cmd(
        paths, now_ts=t0 + 60, run_id="run_a_0001", host_overrides={"desktop": {"auth_fail": "Permission denied (publickey)."}}
    )
    assert pa.returncode != 0 and sra["outcome"] == "failed" and sra["unreachable"] is None

    # Online sync -> synced; next tick before every_minutes -> skipped_not_due; valid nonce -> immediate synced!
    p0, sr0 = run_sync_cmd(paths, now_ts=t0 + 120, run_id="run_ok_0001")
    assert p0.returncode == 0 and sr0["outcome"] == "synced"
    ps, srs = run_sync_cmd(paths, now_ts=t0 + 300, run_id="run_sk_0001")
    assert ps.returncode == 0 and srs["outcome"] == "skipped_not_due"

    paths["request_file"].write_text("nonce-001", encoding="utf-8")
    pn, srn = run_sync_cmd(paths, now_ts=t0 + 360, run_id="run_nc_0001")
    assert pn.returncode == 0 and srn["outcome"] == "synced" and srn["triggered_by_nonce"] == "nonce-001"

    # Non-identity config error (matching source_name, lowered keep_all_days=3) falls back to cache!
    low_days = json.dumps({**DEFAULT_VAULT_CFG, "source_name": "desktop", "dirs": ["/data/projects"], "keep_all_days": 3})
    pfb, srfb = run_sync_cmd(
        paths, now_ts=t0 + 2000, run_id="run_fb_0001", host_overrides={"desktop": {"raw_config_json": low_days}}
    )
    assert pfb.returncode == 0 and srfb["outcome"] == "synced" and srfb["effective_config"]["using_fallback_config"] is True

    # B8: irreducible >256KB sync stdout falls back to tiny outcome="failed", ok=False <= 256KB!
    sync_mod = load_script_module(Path(CODE_VAULT_SYNC_BIN), "sync_b8_r9_mod")
    huge = {
        "schema_version": 1,
        "source": "desktop",
        "run_id": "run_b8_over",
        "outcome": "synced",
        "ok": True,
        "synced": True,
        "started_at": "2026-12-13T00:00:00Z",
        "finished_at": "2026-12-13T00:00:05Z",
        "dirs": {f"/data/d_{i:04d}": {"note": "X" * 5000, "rsync_rc": 0} for i in range(80)},
        "anomalies": [],
        "stale_subtrees": [],
        "warnings": [],
        "errors": [],
        "truncated": False,
        "truncated_fields": [],
    }
    emitted, used_fb = sync_mod._emit_bounded_sync_result(
        huge, source_name="desktop", run_id="run_b8_over", started_at="2026-12-13T00:00:00Z", expected_root="/data"
    )
    out_raw = capsys.readouterr().out
    assert used_fb is True and len(out_raw.encode("utf-8")) <= 256 * 1024
    assert emitted["outcome"] == "failed" and emitted["ok"] is False and emitted["truncated"] is True


def test_sync_p1_4_combined_1mb_cap_pgid_no_container_units_and_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_p14_r9")
    assert not (SYSTEM_DIR / "code-vault-sync.service").exists()
    assert not (SYSTEM_DIR / "code-vault-sync.timer").exists()

    rc_c, out_c, err_c, bound_c = cvc.run_bounded(
        [
            "/usr/bin/python3",
            "-c",
            "import sys; sys.stdout.buffer.write(b'O'*600000); sys.stdout.buffer.flush(); sys.stderr.buffer.write(b'E'*600000); sys.stderr.buffer.flush()",
        ],
        max_bytes=1024 * 1024,
        timeout=10,
    )
    assert rc_c == -1 and bound_c is not None and "exceeded" in bound_c
    assert len(out_c) + len(err_c) <= 1024 * 1024

    paths = setup_sync_env(tmp_path / "lock", vault_dirs=["/data/projects"])
    with open(paths["sync_lock"], "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        p_lk, sr_lk = run_sync_cmd(paths, now_ts=1797155000, run_id="run_lock_1")
        assert p_lk.returncode != 0 and sr_lk["outcome"] == "failed"


def test_r11_item1_container_rejects_nested_mountinfo_and_st_dev_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Round 11 Item 1 counterexamples (container side):
    - mountinfo listing ANY mount strictly under mirror_root (incl. octal-escaped spaces) -> failed, rsync NEVER runs;
    - mountinfo listing mirror_root itself and sibling `<mirror_root>2` -> ALLOWED;
    - unreadable/empty/malformed mountinfo -> fail closed;
    - target dir or parent dir `st_dev` != mirror_root `st_dev` -> failed, rsync NEVER runs, NO `.code-vault-run`.
    """
    paths = setup_sync_env(tmp_path / "nested_ct", vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    t0 = 1797150000
    mirror_dir = str(paths["mirror_dir"])

    rsync_spy_log = tmp_path / "rsync_spy.log"
    rsync_spy = tmp_path / "rsync_spy.sh"
    rsync_spy.write_text(f'#!/bin/sh\necho "$@" >> "{rsync_spy_log}"\nexec /usr/bin/rsync "$@"\n', encoding="utf-8")
    rsync_spy.chmod(0o755)

    # 1) Nested mountpoint in mountinfo under mirror_root -> MUST fail BEFORE invoking rsync!
    mi_nested = tmp_path / "mountinfo_nested"
    mi_nested.write_text(
        f"27 2 0:24 / / rw,relatime - zfs rpool/ROOT rw\n"
        f"40 27 0:50 / {mirror_dir} rw,relatime - zfs vault/sources/desktop rw\n"
        f"41 40 0:51 / {mirror_dir}/data/projects rw,relatime - ext4 /dev/sdb1 rw\n",
        encoding="utf-8",
    )
    p_n1, sr_n1 = run_sync_cmd(
        paths,
        now_ts=t0,
        run_id="run_r11_mi01",
        extra_env={"TEST_MOUNTINFO_PATH": str(mi_nested), "RSYNC_BIN": str(rsync_spy)},
    )
    assert p_n1.returncode != 0
    assert sr_n1["outcome"] == "failed" and sr_n1["synced"] is False and sr_n1["ok"] is False
    assert any("nested mountpoint" in e.lower() for e in sr_n1["errors"])
    assert not rsync_spy_log.exists(), "rsync MUST NOT run when nested mount exists in mountinfo"
    assert not (paths["mirror_dir"] / ".code-vault-run").exists()

    # 2) Octal-escaped space path under mirror_root (`my\040sub`) -> ALSO detected & rejected!
    mi_esc = tmp_path / "mountinfo_escaped"
    mi_esc.write_text(
        f"27 2 0:24 / / rw,relatime - zfs rpool/ROOT rw\n"
        f"41 27 0:51 / {mirror_dir}/my\\040sub rw,relatime - tmpfs tmpfs rw\n",
        encoding="utf-8",
    )
    p_n2, sr_n2 = run_sync_cmd(
        paths,
        now_ts=t0 + 60,
        run_id="run_r11_mi02",
        extra_env={"TEST_MOUNTINFO_PATH": str(mi_esc), "RSYNC_BIN": str(rsync_spy)},
    )
    assert p_n2.returncode != 0 and sr_n2["outcome"] == "failed"
    assert any("my sub" in e for e in sr_n2["errors"])
    assert not rsync_spy_log.exists()

    # 3) Missing / empty / malformed mountinfo -> fail closed!
    for label, mi_content in (
        ("empty", ""),
        ("malformed", "bad line without separator\n"),
    ):
        mi_bad = tmp_path / f"mountinfo_{label}"
        mi_bad.write_text(mi_content, encoding="utf-8")
        p_b, sr_b = run_sync_cmd(
            paths,
            now_ts=t0 + 120,
            run_id=f"run_r11_{label}",
            extra_env={"TEST_MOUNTINFO_PATH": str(mi_bad), "RSYNC_BIN": str(rsync_spy)},
        )
        assert p_b.returncode != 0 and sr_b["outcome"] == "failed", label
        assert not rsync_spy_log.exists()

    p_miss, sr_miss = run_sync_cmd(
        paths,
        now_ts=t0 + 180,
        run_id="run_r11_miss",
        extra_env={"TEST_MOUNTINFO_PATH": str(tmp_path / "no_such_mountinfo"), "RSYNC_BIN": str(rsync_spy)},
    )
    assert p_miss.returncode != 0 and sr_miss["outcome"] == "failed"
    assert not rsync_spy_log.exists()

    # 4) Positive boundary check: mountinfo containing mirror_root itself + sibling `<mirror_root>2` -> ALLOWED!
    mi_ok = tmp_path / "mountinfo_ok"
    mi_ok.write_text(
        f"27 2 0:24 / / rw,relatime - zfs rpool/ROOT rw\n"
        f"40 27 0:50 / {mirror_dir} rw,relatime - zfs vault/sources/desktop rw\n"
        f"42 27 0:52 / {mirror_dir}2 rw,relatime - zfs vault/sources/desktop2 rw\n",
        encoding="utf-8",
    )
    p_ok, sr_ok = run_sync_cmd(
        paths,
        now_ts=t0 + 240,
        run_id="run_r11_miok",
        extra_env={"TEST_MOUNTINFO_PATH": str(mi_ok), "RSYNC_BIN": str(rsync_spy)},
    )
    assert p_ok.returncode == 0 and sr_ok["outcome"] == "synced"
    assert rsync_spy_log.exists()

    # 5) st_dev mismatch fixture (target dir st_dev != mirror_root st_dev even when mountinfo looks clean):
    #    MUST fail in prep_mirror_dirs, sync_directory, AND full cmd_sync without running rsync or writing marker!
    paths_dev = setup_sync_env(tmp_path / "stdev_mismatch", vault_dirs=["/data/projects"])
    (paths_dev["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    dst_proj = paths_dev["mirror_dir"] / "data" / "projects"
    dst_proj.mkdir(parents=True, exist_ok=True)
    real_base_dev = os.lstat(paths_dev["mirror_dir"]).st_dev
    fake_dev_spy = tmp_path / "rsync_dev_spy.log"
    rsync_dev = tmp_path / "rsync_dev_spy.sh"
    rsync_dev.write_text(f'#!/bin/sh\necho "$@" >> "{fake_dev_spy}"\nexit 0\n', encoding="utf-8")
    rsync_dev.chmod(0o755)

    sync_mod = load_script_module(Path(CODE_VAULT_SYNC_BIN), "code_vault_sync_stdev_r11")
    monkeypatch.setattr(sync_mod, "MIRROR_BASE_DIR", str(paths_dev["mirror_base"]))
    monkeypatch.setattr(sync_mod, "MOUNTINFO_PATH", str(mi_ok))

    orig_lstat = os.lstat

    class _DevPatchedStat:
        def __init__(self, real_st: os.stat_result, dev: int) -> None:
            self._real = real_st
            self.st_dev = dev

        def __getattr__(self, item: str) -> Any:
            return getattr(self._real, item)

    target_str = str(dst_proj)

    def _lstat_mismatch(p: Any, *args: Any, **kwargs: Any) -> Any:
        st = orig_lstat(p, *args, **kwargs)
        if os.fspath(p) == target_str:
            return _DevPatchedStat(st, real_base_dev + 9999)
        return st

    monkeypatch.setattr(sync_mod.os, "lstat", _lstat_mismatch)
    # 5a: prep_mirror_dirs rejects st_dev mismatch
    _, _, prep_err = sync_mod.prep_mirror_dirs(str(paths_dev["mirror_dir"]), ["/data/projects"], [])
    assert prep_err is not None and "st_dev" in prep_err

    # 5b: sync_directory rejects st_dev mismatch without calling rsync
    cfg_dev, cfg_err = sync_mod.load_sync_config(str(paths_dev["sync_cfg"]))
    assert cfg_err is None and cfg_dev is not None
    vault_cfg = {**DEFAULT_VAULT_CFG, "source_name": "desktop", "dirs": ["/data/projects"]}
    d_res, _, _, hard_err, _ = sync_mod.sync_directory(
        cfg=cfg_dev,
        src=cfg_dev["sources"]["desktop"],
        src_mirror_dir=str(paths_dev["mirror_dir"]),
        vault_cfg=vault_cfg,
        src_dir="/data/projects",
        existing_count=0,
        prev_files=None,
        rsync_bin=str(rsync_dev),
        ssh_bin=str(paths_dev["ssh_wrapper"]),
    )
    assert hard_err is not None and "st_dev" in hard_err and d_res["rsync_rc"] == -1
    assert not fake_dev_spy.exists()

    # 5c: full cmd_sync rejects st_dev mismatch, rc!=0, NO rsync, NO .code-vault-run!
    for k, v in {
        "CODE_VAULT_NOW": str(t0),
        "TEST_AGENT_BIN": AGENT_BIN,
        "TEST_HOSTS_MAP_JSON": json.dumps(paths_dev["hosts_map"]),
        "FAKELOGGER_LOG": str(paths_dev["sync_log"]),
    }.items():
        monkeypatch.setenv(k, v)
    rc_dev = sync_mod.cmd_sync(
        cfg_dev,
        "desktop",
        "run_r11_stdev1",
        rsync_bin=str(rsync_dev),
        ssh_bin=str(paths_dev["ssh_wrapper"]),
        logger_bin=FAKELOGGER_BIN,
    )
    out_dev = capsys.readouterr().out
    assert rc_dev != 0
    sr_dev = json.loads(out_dev)
    assert sr_dev["outcome"] == "failed" and sr_dev["synced"] is False and sr_dev["ok"] is False
    assert any("st_dev" in e for e in sr_dev["errors"])
    assert not fake_dev_spy.exists()
    assert not (paths_dev["mirror_dir"] / ".code-vault-run").exists()


def test_r11_item2_agent_only_enoent_means_missing_eio_and_symlink_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 11 Item 2 counterexample:
    - Agent uses direct `os.open(O_RDONLY|O_NOFOLLOW)` (NO lexists/exists);
    - ONLY `errno.ENOENT` means no prior report;
    - `os.lstat` returning EIO OR `os.open` returning EIO/EACCES/ELOOP MUST reject (rc=2) and NEVER let older backed_up overwrite newer failed!
    """
    agent_src = Path(AGENT_BIN).read_text(encoding="utf-8")
    read_meta_src = agent_src.split("def _read_prev_report_meta", 1)[1].split("def read_request_nonce", 1)[0]
    assert "lexists" not in read_meta_src and "exists(" not in read_meta_src and "islink(" not in read_meta_src

    cfg_path = tmp_path / "config.json"
    report_path = tmp_path / "vault" / "vault.json"
    report_path.parent.mkdir(parents=True)
    log_path = tmp_path / "agent.log"
    write_json(
        cfg_path,
        {
            "dirs": ["/data"],
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
            "vault": {**DEFAULT_VAULT_CFG, "source_name": "desktop"},
        },
    )
    monkeypatch.setenv("FAKELOGGER_LOG", str(log_path))

    agent_mod = load_script_module(Path(AGENT_BIN), "agent_r11_eio_mod")

    def call_cmd_report(payload: dict[str, Any]) -> int:
        raw = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        fake_stdin = type("FakeStdin", (), {"buffer": io.BytesIO(raw)})()
        monkeypatch.setattr(agent_mod.sys, "stdin", fake_stdin)
        return agent_mod.cmd_report(FAKELOGGER_BIN, str(cfg_path), str(report_path))

    # Seed newer FAILED report (host_seq=200) on disk!
    newer_fail = make_v2_report(
        source="desktop",
        run_id="run_r11_fail05",
        host_time="2026-12-13T10:05:00Z",
        host_seq=200,
        status="failed",
        errors=["sync failed"],
    )
    older_ok = make_v2_report(
        source="desktop",
        run_id="run_r11_ok00",
        host_time="2026-12-13T10:00:00Z",
        host_seq=100,
        status="backed_up",
        last_success="2026-12-13T10:00:00Z",
        last_snapshot="2026-12-13T10:00:00Z",
        snapshots=[{"name": "code-20261213-100000", "creation": "2026-12-13T10:00:00Z", "complete": True}],
    )
    assert call_cmd_report(newer_fail) == 0
    assert read_json(report_path)["run_id"] == "run_r11_fail05"

    # 1) Exact review-snap8 counterexample: os.lstat returns EIO -> agent STILL reads via os.open and REJECTS older backed_up (rc=2)!
    def _lstat_eio(_p: Any, *args: Any, **kwargs: Any) -> Any:
        raise OSError(errno.EIO, "Input/output error")

    with monkeypatch.context() as mp:
        mp.setattr(os, "lstat", _lstat_eio)
        assert call_cmd_report(older_ok) == 2
    assert read_json(report_path)["run_id"] == "run_r11_fail05"
    assert read_json(report_path)["status"] == "failed"

    # 2) os.open on report_path returns EIO / EACCES / ELOOP -> MUST reject (rc=2) and NEVER overwrite vault.json!
    orig_open = os.open
    for err_code, err_msg in (
        (errno.EIO, "Input/output error"),
        (errno.EACCES, "Permission denied"),
        (errno.ELOOP, "Too many levels of symbolic links"),
    ):
        def _open_fault(path: Any, *args: Any, _ec: int = err_code, _em: str = err_msg, **kwargs: Any) -> int:
            if os.fspath(path) == str(report_path):
                raise OSError(_ec, _em)
            return orig_open(path, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(agent_mod.os, "open", _open_fault)
            assert call_cmd_report(older_ok) == 2, f"errno={err_code} must reject with rc=2"
        assert read_json(report_path)["run_id"] == "run_r11_fail05"

    # 3) Real dangling symlink at report_path -> O_NOFOLLOW returns ELOOP -> rejected with rc=2!
    report_path.unlink()
    dangling_target = tmp_path / "never_create_me.json"
    report_path.symlink_to(dangling_target)
    assert call_cmd_report(older_ok) == 2
    assert report_path.is_symlink() and not dangling_target.exists()
    report_path.unlink()

    # 4) Genuine ENOENT (file does not exist) -> allowed (rc=0)!
    assert call_cmd_report(older_ok) == 0
    assert read_json(report_path)["run_id"] == "run_r11_ok00"

    # 5) Real symlink at `.vault.lock` -> O_NOFOLLOW returns ELOOP -> rejected with rc=2!
    lock_p = report_path.parent / ".vault.lock"
    lock_p.unlink()
    lock_p.symlink_to(tmp_path / "lock_target")
    next_ok = make_v2_report(
        source="desktop",
        run_id="run_r11_ok02",
        host_time="2026-12-13T10:15:00Z",
        host_seq=300,
        status="backed_up",
        last_success="2026-12-13T10:15:00Z",
        last_snapshot="2026-12-13T10:15:00Z",
        snapshots=[{"name": "code-20261213-101500", "creation": "2026-12-13T10:15:00Z", "complete": True}],
    )
    assert call_cmd_report(next_ok) == 2
    assert read_json(report_path)["run_id"] == "run_r11_ok00"


SNAP = "code-20261214T112301Z-aca73a29"


def test_r11_item1_the_mirror_datasets_own_snapshot_automount_is_not_a_nested_mount(tmp_path: Path) -> None:
    """Browsing history opens `<mountpoint>/.zfs/snapshot/<snap>`, and ZFS automounts that snapshot for a few
    minutes (host, and the container through propagation).  zfs_it [16/18] found the next round refused with
    "nested mountpoint".  Only that exact automount is let through; every other mount under the mirror root,
    and a synced dir mapping onto `.zfs`, is still refused, and rsync never runs."""
    paths = setup_sync_env(tmp_path / "automount", vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    mirror = str(paths["mirror_dir"])
    base = "27 2 0:24 / / rw,relatime shared:1 - zfs rpool/ROOT rw\n"
    root_line = f"40 27 0:50 / {mirror} rw,relatime shared:20 - zfs vault/sources/desktop rw,xattr,posixacl\n"

    def snap_line(mp: str, source: str, *, fstype: str = "zfs", root: str = "/") -> str:
        return f"90 40 0:91 {root} {mp} ro,relatime shared:44 - {fstype} {source} ro,xattr,posixacl\n"

    automount = snap_line(f"{mirror}/.zfs/snapshot/{SNAP}", f"vault/sources/desktop@{SNAP}")
    mi_ok = tmp_path / "mountinfo_automount"
    mi_ok.write_text(base + root_line + automount, encoding="utf-8")
    rsync_log = tmp_path / "rsync_spy.log"
    rsync_spy = tmp_path / "rsync_spy.sh"
    rsync_spy.write_text(f'#!/bin/sh\necho "$@" >> "{rsync_log}"\nexec /usr/bin/rsync "$@"\n', encoding="utf-8")
    rsync_spy.chmod(0o755)
    proc, res = run_sync_cmd(paths, now_ts=1797150000, run_id="run_automount_ok",
                             extra_env={"TEST_MOUNTINFO_PATH": str(mi_ok), "RSYNC_BIN": str(rsync_spy)})
    assert proc.returncode == 0 and res["outcome"] == "synced", (proc.stderr, res.get("errors"))
    assert rsync_log.exists() and (paths["mirror_dir"] / "data" / "projects" / "app.py").is_file()

    sync_mod = load_script_module(Path(CODE_VAULT_SYNC_BIN), "code_vault_sync_automount")
    refused = {
        "another dataset's snapshot": base + root_line + snap_line(f"{mirror}/.zfs/snapshot/{SNAP}",
                                                                   f"vault/sources/laptop@{SNAP}"),
        "snapshot name differs": base + root_line + snap_line(f"{mirror}/.zfs/snapshot/{SNAP}",
                                                              "vault/sources/desktop@other"),
        "not a snapshot": base + root_line + snap_line(f"{mirror}/.zfs/snapshot/{SNAP}", "vault/sources/desktop"),
        "not zfs": base + root_line + snap_line(f"{mirror}/.zfs/snapshot/{SNAP}", "tmpfs", fstype="tmpfs"),
        "part of a snapshot": base + root_line + snap_line(f"{mirror}/.zfs/snapshot/{SNAP}",
                                                          f"vault/sources/desktop@{SNAP}", root="/data"),
        "deeper inside a snapshot": base + root_line + automount + snap_line(
            f"{mirror}/.zfs/snapshot/{SNAP}/data", f"vault/sources/desktop@{SNAP}"),
        "elsewhere in .zfs": base + root_line + snap_line(f"{mirror}/.zfs/{SNAP}", f"vault/sources/desktop@{SNAP}"),
        "mirror root is not a mount": base + automount,
        "mirror root is part of a dataset": base + root_line.replace(" / ", " /sub ", 1) + automount,
        "two mounts at the mirror root": base + root_line + root_line.replace("vault/sources/desktop",
                                                                             "vault/sources/other") + automount,
        "a nested dataset next to it": base + root_line + automount + snap_line(f"{mirror}/data/projects",
                                                                                "vault/sources/desktop/projects"),
    }
    for label, text in refused.items():
        mi = tmp_path / "mountinfo_refused"
        mi.write_text(text, encoding="utf-8")
        err = sync_mod.check_no_nested_mounts(mirror, mountinfo_path=str(mi))
        assert err is not None and "nested mountpoint" in err, label
    assert sync_mod.check_no_nested_mounts(mirror, mountinfo_path=str(mi_ok)) is None

    mi = tmp_path / "mountinfo_refused"
    mi.write_text(refused["another dataset's snapshot"], encoding="utf-8")
    rsync_log.unlink()
    proc, res = run_sync_cmd(paths, now_ts=1797150000 + 3 * 3600, run_id="run_automount_bad",
                             extra_env={"TEST_MOUNTINFO_PATH": str(mi), "RSYNC_BIN": str(rsync_spy)})
    assert proc.returncode != 0 and res["outcome"] == "failed" and not rsync_log.exists()
    assert any("nested mountpoint" in e for e in res["errors"]), res["errors"]

    # rsync and --delete never reach .zfs: no synced dir may map onto it
    with pytest.raises(ValueError, match=".zfs"):
        sync_mod._safe_components("/.zfs/snapshot/x")
    _, _, prep_err = sync_mod.prep_mirror_dirs(mirror, ["/.zfs/snapshot"], [])
    assert prep_err is not None and ".zfs" in prep_err
    assert not (paths["mirror_dir"] / ".zfs").exists()
    assert sync_mod._safe_components("/data/.zfs") == ["data", ".zfs"]  # a folder named .zfs deeper down is a folder


def test_a_former_unit_still_covered_by_a_current_one_is_not_stale(tmp_path: Path) -> None:
    """Design §4.4: stale_subtrees lists former units that no current unit covers any more.  Units merged into an
    include-mode parent are still backed up; before, every former path that was not itself a unit was listed."""
    paths = setup_sync_env(tmp_path / "stale", vault_dirs=["/data/old", "/data/work/api", "/data/work/site"])
    data = paths["remote_data"]
    for rel in ("old/x.txt", "work/api/a.py", "work/site/s.html", "work/README.md"):
        (data / rel).parent.mkdir(parents=True, exist_ok=True)
        (data / rel).write_text("x\n", encoding="utf-8")
    proc, first = run_sync_cmd(paths, now_ts=1797150000, run_id="run_stale_1")
    assert proc.returncode == 0 and first["outcome"] == "synced", first["errors"]
    cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_stale_test")
    merged = {"globals": {"exclude": [], "keep_env": True, "respect_gitignore": True},
              "units": [{"path": "/data/work", "include": ["README.md", "api/", "site/"], "exclude": []}]}
    host_input = cvc.host_input_bytes({"vault": None, "request_nonce": None, "selection": merged, "revision": 1})
    env = base_env({"CODE_VAULT_SYNC_CONFIG": str(paths["sync_cfg"]), "TEST_MIRROR_BASE_DIR": str(paths["mirror_base"]),
                    "CODE_VAULT_NOW": str(1797150000 + 3 * 3600), "SSH_BIN": str(paths["ssh_wrapper"]),
                    "LOGGER_BIN": FAKELOGGER_BIN, "FAKELOGGER_LOG": str(paths["sync_log"]), "TEST_AGENT_BIN": AGENT_BIN,
                    "TEST_HOSTS_MAP_JSON": json.dumps(paths["hosts_map"])})
    proc = subprocess.run([SYNC_TEST_SHIM_BIN, "sync", "--source", "desktop", "--run-id", "run_stale_2",
                           "--host-config-stdin"], env=env, input=host_input, capture_output=True, check=False)
    second = json.loads(proc.stdout)
    assert proc.returncode == 0 and second["outcome"] == "synced", (second["errors"], proc.stderr)
    assert second["stale_subtrees"] == ["/data/old"]


def test_r12_mountinfo_beyond_4mb_detects_nested_mount_and_overlimit_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Round 12 counterexample (review-snap9 #1):
    - mountinfo > 4,194,304 bytes with a nested mount at the end MUST be detected (NO silent truncation -> synced!);
    - mountinfo exceeding MAX_MOUNTINFO_LINES or MAX_MOUNTINFO_BYTES (incl. giant no-newline line) -> failed ('挂载表过大，无法确认'), rsync NEVER runs;
    - oversized sync.json (> 256KB) -> rejected cleanly.
    """
    paths = setup_sync_env(tmp_path / "mi_big", vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    t0 = 1797150000
    mirror_dir = str(paths["mirror_dir"])

    rsync_spy_log = tmp_path / "rsync_r12_spy.log"
    rsync_spy = tmp_path / "rsync_r12_spy.sh"
    rsync_spy.write_text(f'#!/bin/sh\necho "$@" >> "{rsync_spy_log}"\nexec /usr/bin/rsync "$@"\n', encoding="utf-8")
    rsync_spy.chmod(0o755)

    # 1) Build > 4,194,304 bytes mountinfo ALIGNED on a newline boundary at exactly byte 4,194,304,
    #    with a nested mount strictly AFTER byte 4,194,304!
    #    (Before fix: read(4*1024*1024) silently truncates right at a valid line boundary -> returns synced!)
    mi_over4m = tmp_path / "mountinfo_over_4mb"
    first_line = f"40 27 0:50 / {mirror_dir} rw,relatime - zfs vault/sources/desktop rw\n"
    pad_line = "27 2 0:24 / /unrelated/mount/padding/path/to/push/past/four/megabytes rw,relatime - tmpfs tmpfs rw\n"
    target_boundary = 4 * 1024 * 1024
    nested_tail = f"99999 40 0:99 / {mirror_dir}/data/projects/deep_sub rw,relatime - ext4 /dev/sdb9 rw\n"
    with open(mi_over4m, "w", encoding="utf-8") as fh:
        fh.write(first_line)
        written = len(first_line.encode("utf-8"))
        # Fill with pad_line up to exact boundary, adjusting the last filler line length to hit 4,194,304 exactly!
        pad_len = len(pad_line.encode("utf-8"))
        while target_boundary - written > pad_len + 128:
            fh.write(pad_line)
            written += pad_len
        rem = target_boundary - written
        # Exact valid mountinfo line of byte length `rem` ending with '\n' at byte 4,194,304:
        base_prefix = "27 2 0:24 / /pad/"
        base_suffix = " rw,relatime - tmpfs tmpfs rw\n"
        fill_n = rem - len(base_prefix) - len(base_suffix)
        assert fill_n >= 1
        fh.write(base_prefix + ("x" * fill_n) + base_suffix)
        written += rem
        assert written == target_boundary
        fh.write(nested_tail)
    assert mi_over4m.stat().st_size > 4 * 1024 * 1024

    p_big, sr_big = run_sync_cmd(
        paths,
        now_ts=t0,
        run_id="run_r12_mi4m",
        extra_env={"TEST_MOUNTINFO_PATH": str(mi_over4m), "RSYNC_BIN": str(rsync_spy)},
    )
    assert p_big.returncode != 0
    assert sr_big["outcome"] == "failed" and sr_big["synced"] is False and sr_big["ok"] is False
    assert any("nested mountpoint" in e.lower() and "deep_sub" in e for e in sr_big["errors"])
    assert not rsync_spy_log.exists(), "rsync MUST NOT run when nested mount sits past 4MB in mountinfo"
    assert not (paths["mirror_dir"] / ".code-vault-run").exists()

    # 2) Exceeding MAX_MOUNTINFO_LINES or MAX_MOUNTINFO_BYTES (including single huge line without '\n') ->
    #    MUST fail closed with '挂载表过大，无法确认' and NEVER run rsync!
    sync_mod = load_script_module(Path(CODE_VAULT_SYNC_BIN), "code_vault_sync_r12_mod")
    mi_many_lines = tmp_path / "mountinfo_many_lines"
    mi_many_lines.write_text("27 2 0:24 / / rw,relatime - zfs rpool rw\n" * 60, encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(sync_mod, "MAX_MOUNTINFO_LINES", 50)
        err_lines = sync_mod.check_no_nested_mounts(mirror_dir, mountinfo_path=str(mi_many_lines))
    assert err_lines is not None and "挂载表过大，无法确认" in err_lines

    mi_many_bytes = tmp_path / "mountinfo_many_bytes"
    mi_many_bytes.write_text("27 2 0:24 / /" + ("a" * 2048) + " rw,relatime - zfs rpool rw", encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(sync_mod, "MAX_MOUNTINFO_BYTES", 1024)
        err_bytes = sync_mod.check_no_nested_mounts(mirror_dir, mountinfo_path=str(mi_many_bytes))
    assert err_bytes is not None and "挂载表过大，无法确认" in err_bytes

    # End-to-end cmd_sync with over-limit mountinfo -> outcome="failed", zero rsync!
    cfg_s, cfg_err = sync_mod.load_sync_config(str(paths["sync_cfg"]))
    assert cfg_err is None and cfg_s is not None
    with monkeypatch.context() as mp:
        mp.setattr(sync_mod, "MIRROR_BASE_DIR", str(paths["mirror_base"]))
        mp.setattr(sync_mod, "MOUNTINFO_PATH", str(mi_many_lines))
        mp.setattr(sync_mod, "MAX_MOUNTINFO_LINES", 50)
        for k, v in {
            "CODE_VAULT_NOW": str(t0),
            "TEST_AGENT_BIN": AGENT_BIN,
            "TEST_HOSTS_MAP_JSON": json.dumps(paths["hosts_map"]),
            "FAKELOGGER_LOG": str(paths["sync_log"]),
        }.items():
            mp.setenv(k, v)
        rc_lim = sync_mod.cmd_sync(
            cfg_s,
            "desktop",
            "run_r12_overlim",
            rsync_bin=str(rsync_spy),
            ssh_bin=str(paths["ssh_wrapper"]),
            logger_bin=FAKELOGGER_BIN,
        )
    out_lim = capsys.readouterr().out
    assert rc_lim != 0
    sr_lim = json.loads(out_lim)
    assert sr_lim["outcome"] == "failed" and sr_lim["synced"] is False
    assert any("挂载表过大，无法确认" in e for e in sr_lim["errors"])
    assert not rsync_spy_log.exists()

    # 3) Oversized sync.json (> 256KB) -> rejected cleanly (no silent truncation)!
    big_sync_cfg = tmp_path / "oversized_sync.json"
    orig_sync_text = paths["sync_cfg"].read_text(encoding="utf-8")
    big_sync_cfg.write_text(orig_sync_text + (" " * (256 * 1024 + 32)), encoding="utf-8")
    parsed_big, err_big = sync_mod.load_sync_config(str(big_sync_cfg))
    assert parsed_big is None and err_big is not None and "exceeds" in err_big.lower()


def test_r13_writer_reader_limits_run_marker_sync_state_and_agent_report_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 13 writer-vs-reader boundary tests:
    - `.code-vault-run`: exact MAX_RUN_MARKER_BYTES (256B) writes & passes host verify_run_marker;
      257B fails BEFORE overwriting existing marker.
    - `sync-state.json`: exact MAX_SYNC_STATE_BYTES writes & loads cleanly; +1B raises ValueError & preserves existing file.
    - `zfs-vault-agent report`: exact 256KiB compact report succeeds; 256KiB+1 fails (rc=2) & preserves existing vault.json.
    """
    cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_r13_sync_mod")
    sync_mod = load_script_module(Path(CODE_VAULT_SYNC_BIN), "sync_r13_bound_mod")
    snap_mod = load_script_module(SYSTEM_DIR / "code-vault-snap", "snap_r13_bound_mod")

    # 1) .code-vault-run exact 256B vs 257B boundary
    assert cvc.MAX_RUN_MARKER_BYTES == 256
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    marker_file = mirror / cvc.RUN_MARKER_FILENAME
    marker_file.write_bytes(b"old_marker_id\n")

    too_long_id = "r" * 256  # + "\n" = 257 bytes > 256
    err_over = sync_mod.write_run_marker(str(mirror), too_long_id)
    assert err_over is not None and "exceeds" in err_over.lower()
    assert marker_file.read_bytes() == b"old_marker_id\n"

    exact_id = "r" * 255  # + "\n" = 256 bytes == 256
    assert sync_mod.write_run_marker(str(mirror), exact_id) is None
    assert len(marker_file.read_bytes()) == 256
    assert snap_mod.verify_run_marker(str(mirror), exact_id) is None

    # 2) sync-state.json exact limit vs +1 byte boundary
    st_path = tmp_path / "sync_state.json"
    orig_st = b'{"last_success": 1}\n'
    st_path.write_bytes(orig_st)
    cand_st = {
        "last_request_nonce": None,
        "last_success": 1797150000,
        "last_success_start": 1797150000,
        "known_dirs": ["/data/projects"],
        "dir_file_counts": {"/data/projects": 5},
        "last_valid_vault_config": None,
        "unreachable": None,
    }
    exact_st_len = len((json.dumps(cand_st, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))

    with monkeypatch.context() as mp:
        mp.setattr(sync_mod, "MAX_SYNC_STATE_BYTES", exact_st_len - 1)
        with pytest.raises(ValueError, match="exceeds"):
            sync_mod.save_sync_state(str(st_path), cand_st)
    assert st_path.read_bytes() == orig_st

    with monkeypatch.context() as mp:
        mp.setattr(sync_mod, "MAX_SYNC_STATE_BYTES", exact_st_len)
        sync_mod.save_sync_state(str(st_path), cand_st)
        loaded_st, corrupt_st, err_st = sync_mod.load_sync_state(str(st_path))
    assert not corrupt_st and err_st is None and loaded_st["last_success"] == 1797150000

    # 3) zfs-vault-agent report exact 262,144B vs 262,145B boundary
    cfg_path = tmp_path / "config.json"
    write_json(
        cfg_path,
        {
            "dirs": ["/data"],
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
            "vault": {**DEFAULT_VAULT_CFG, "source_name": "desktop"},
        },
    )
    report_path = tmp_path / "vault.json"
    log_path = tmp_path / "agent.jsonl"

    def build_report_of_exact_bytes(target_bytes: int, run_id: str, host_time: str, host_seq: int) -> bytes:
        rep: dict[str, Any] = {
            "schema_version": 3,
            "source": "desktop",
            "run_id": run_id,
            "host_time": host_time,
            "host_seq": host_seq,
            "status": "failed",
            "ok": False,
            "triggered_by_nonce": None,
            "last_success": None,
            "last_snapshot": None,
            "unreachable_since_last_report": {"count": 0, "first": None, "last": None},
            "snapshots": [],
            "anomalies": [],
            "errors": [],
            "effective_config": {
                "keep_all_days": 7,
                "keep_daily_days": 30,
                "keep_all_days_floor": 7,
                "keep_daily_days_floor": 30,
                "every_minutes": 20,
                "dirs": ["/data/projects"],
                "using_fallback_config": False,
            },
            "truncated": False,
            "truncated_fields": [],
        }

        def ser(obj: dict[str, Any]) -> bytes:
            return (json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")

        rep["effective_config"]["dirs"] = [f"/data/d{i:02d}_" + ("x" * 5200) for i in range(49)]
        rep["effective_config"]["dirs"].append("/data/pad_")
        rem = target_bytes - len(ser(rep))
        assert rem >= 0
        rep["effective_config"]["dirs"][-1] = "/data/pad_" + ("p" * rem)
        out = ser(rep)
        assert len(out) == target_bytes
        return out

    def send_agent_report(raw: bytes) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [AGENT_BIN],
            input=raw,
            env={
                "PATH": "/usr/bin:/bin",
                "SSH_ORIGINAL_COMMAND": "report",
                "ZFS_AUTOSNAP_CONFIG": str(cfg_path),
                "ZFS_VAULT_REPORT": str(report_path),
                "ZFS_VAULT_REQUEST_FILE": str(tmp_path / "req"),
                "LOGGER_BIN": FAKELOGGER_BIN,
                "FAKELOGGER_LOG": str(log_path),
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )

    exact_rep = build_report_of_exact_bytes(262144, "run_r13_exact", "2026-12-13T01:00:00+00:00", 100)
    r_exact = send_agent_report(exact_rep)
    assert r_exact.returncode == 0, r_exact.stderr.decode("utf-8", errors="replace")
    assert report_path.read_bytes() == exact_rep

    over_rep = build_report_of_exact_bytes(262145, "run_r13_over1", "2026-12-13T02:00:00+00:00", 200)
    r_over = send_agent_report(over_rep)
    assert r_over.returncode == 2
    assert report_path.read_bytes() == exact_rep

    # 4) code-vault-sync stdout sync-result exact MAX_SYNC_RESULT_BYTES vs +1 fallback boundary
    class _BufOut:
        def __init__(self) -> None:
            self.buffer = io.BytesIO()

    base_sr: dict[str, Any] = {
        "schema_version": 1,
        "source": "desktop",
        "run_id": "run_r13_sr",
        "outcome": "failed",
        "started_at": "2026-12-13T01:00:00+00:00",
        "finished_at": "2026-12-13T01:00:01+00:00",
        "synced": False,
        "ok": False,
        "unreachable": None,
        "dirs": {},
        "anomalies": [],
        "stale_subtrees": [],
        "triggered_by_nonce": None,
        "keep_all_days": 7,
        "keep_daily_days": 30,
        "effective_config": None,
        "warnings": [],
        "errors": ["err"],
        "truncated": False,
        "truncated_fields": [],
    }
    compact_len = len(
        (json.dumps(base_sr, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    )
    with monkeypatch.context() as mp:
        fake_stdout = _BufOut()
        mp.setattr(sync_mod.sys, "stdout", fake_stdout)
        mp.setattr(sync_mod.cvc, "MAX_SYNC_RESULT_BYTES", compact_len)
        emitted_ok, used_fb_ok = sync_mod._emit_bounded_sync_result(
            base_sr,
            source_name="desktop",
            run_id="run_r13_sr",
            started_at="2026-12-13T01:00:00+00:00",
            expected_root="/data",
        )
        raw_ok = fake_stdout.buffer.getvalue()
    assert not used_fb_ok and len(raw_ok) == compact_len and emitted_ok["errors"] == ["err"]

    with monkeypatch.context() as mp:
        fake_stdout2 = _BufOut()
        mp.setattr(sync_mod.sys, "stdout", fake_stdout2)
        mp.setattr(sync_mod.cvc, "MAX_SYNC_RESULT_BYTES", 2048)
        big_sr = dict(base_sr)
        big_sr["errors"] = ["e" * 500 for _ in range(10)]
        emitted_fb, used_fb_over = sync_mod._emit_bounded_sync_result(
            big_sr,
            source_name="desktop",
            run_id="run_r13_sr",
            started_at="2026-12-13T01:00:00+00:00",
            expected_root="/data",
        )
        raw_fb = fake_stdout2.buffer.getvalue()
    assert used_fb_over is True and len(raw_fb) <= 2048 and emitted_fb["outcome"] == "failed"


def test_r14_parse_iso_utc_overflow_returns_none_and_validators_reject_without_raising(
    tmp_path: Path,
) -> None:
    """Round 14 (review-snap11 non-blocker #1):
    Extreme year + timezone offset strings MUST return None from parse_iso_utc (NO OverflowError!)
    and MUST be cleanly rejected by validate_vault_report in BOTH zfs-vault-agent and code_vault_common.
    """
    agent_mod = load_script_module(Path(AGENT_BIN), "agent_r14_iso_mod")
    cvc_mod = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_r14_iso_mod")

    overflow_cases = (
        "9999-12-31T23:59:59-23:59",
        "0001-01-01T00:00:00+23:59",
        "9999-12-31T23:59:59-00:01",
        "0001-01-01T00:00:00+00:01",
    )
    invalid_cases = (
        *overflow_cases,
        "2026-12-13",
        "2026-12-13T00:00:00",
        "not-a-timestamp",
        "",
    )
    for mod in (agent_mod, cvc_mod):
        for s in invalid_cases:
            assert mod.parse_iso_utc(s) is None, f"{mod.__name__}.parse_iso_utc({s!r}) should be None"
        assert mod.parse_iso_utc("2026-12-13T00:00:00Z") is not None

    def base_report() -> dict[str, Any]:
        return {
            "schema_version": 3,
            "source": "desktop",
            "run_id": "run_r14_iso",
            "host_time": "2026-12-13T01:00:00Z",
            "host_seq": 0,
            "status": "backed_up",
            "ok": True,
            "triggered_by_nonce": None,
            "last_success": "2026-12-13T01:00:00Z",
            "last_snapshot": "2026-12-13T01:00:00Z",
            "unreachable_since_last_report": {"count": 0, "first": None, "last": None},
            "snapshots": [
                {"name": "code-20261213-010000", "creation": "2026-12-13T01:00:00Z", "complete": True}
            ],
            "anomalies": [],
            "errors": [],
            "effective_config": {
                "keep_all_days": 7,
                "keep_daily_days": 30,
                "keep_all_days_floor": 7,
                "keep_daily_days_floor": 30,
                "every_minutes": 20,
                "dirs": ["/data/projects"],
                "using_fallback_config": False,
            },
            "truncated": False,
            "truncated_fields": [],
        }

    for bad_ts in overflow_cases[:2]:
        variants: list[tuple[str, dict[str, Any]]] = []
        r1 = base_report()
        r1["host_time"] = bad_ts
        variants.append(("host_time", r1))

        r2 = base_report()
        r2["last_success"] = bad_ts
        variants.append(("last_success", r2))

        r3 = base_report()
        r3["last_snapshot"] = bad_ts
        variants.append(("last_snapshot", r3))

        r4 = base_report()
        r4["snapshots"][0]["creation"] = bad_ts
        variants.append(("snapshot.creation", r4))

        r5 = base_report()
        r5["status"] = "failed"
        r5["ok"] = False
        r5["anomalies"] = [
            {
                "dir": "/data/projects",
                "reason": "本轮删除 50 个文件，超过阈值 20",
                "last_snapshot_before": bad_ts,
                "recoverable_until": "2026-12-20T01:00:00Z",
            }
        ]
        variants.append(("anomaly.last_snapshot_before", r5))

        r6 = base_report()
        r6["unreachable_since_last_report"] = {"count": 1, "first": bad_ts, "last": "2026-12-13T01:00:00Z"}
        variants.append(("unreachable.first", r6))

        for label, rep in variants:
            for mod in (agent_mod, cvc_mod):
                val, err = mod.validate_vault_report(rep, expected_source="desktop")
                assert val is None and isinstance(err, str) and err, (
                    f"{mod.__name__} failed to reject {label}={bad_ts!r}"
                )

    # Subprocess check: real zfs-vault-agent MUST return rc=2 with clean rejection message (NO Python traceback!)
    cfg_path = tmp_path / "config.json"
    write_json(
        cfg_path,
        {
            "dirs": ["/data"],
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
            "vault": {**DEFAULT_VAULT_CFG, "source_name": "desktop"},
        },
    )
    bad_rep = base_report()
    bad_rep["host_time"] = "9999-12-31T23:59:59-23:59"
    proc = subprocess.run(
        [AGENT_BIN],
        input=json.dumps(bad_rep) + "\n",
        env={
            "PATH": "/usr/bin:/bin",
            "SSH_ORIGINAL_COMMAND": "report",
            "ZFS_AUTOSNAP_CONFIG": str(cfg_path),
            "ZFS_VAULT_REPORT": str(tmp_path / "vault.json"),
            "ZFS_VAULT_REQUEST_FILE": str(tmp_path / "req"),
            "LOGGER_BIN": FAKELOGGER_BIN,
            "FAKELOGGER_LOG": str(tmp_path / "agent.jsonl"),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "Traceback" not in proc.stderr
    assert "host_time" in proc.stderr
