"""Tests for system/code-vault-sync (host-driven LXC worker, real rsync + real rrsync) and zfs-vault-agent."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import subprocess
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

# Enforce per-source SSH key match when configured in test hosts_map (B4).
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
    if remote_cmd.strip() == "config" and hcfg.get("raw_config_json"):
        sys.stdout.write(hcfg["raw_config_json"])
        sys.stdout.flush()
        sys.exit(0)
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
    """Create a multi-source LXC sync environment with per-source dedicated keys/known_hosts (B4)."""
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
            "mirror_dir": str(mirror_base),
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
    """Convenience single-source ('desktop') wrapper built on top of setup_multi_sync_env."""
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
    return {
        **multi,
        **desk,
    }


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
        [CODE_VAULT_SYNC_BIN, "sync", "--source", source, "--run-id", run_id],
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
        else (json.dumps(report_payload, ensure_ascii=False) + "\n").encode("utf-8")
    )
    return subprocess.run(
        [CODE_VAULT_SYNC_BIN, "report", "--source", source, "--run-id", run_id],
        input=stdin_bytes,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )


def test_zfs_vault_agent_config_report_nonce_source_name_and_b4_b7_rejections(tmp_path: Path) -> None:
    """Test zfs-vault-agent config/report plus B4 source_name check and B7 duplicate-key/surrogate rejections."""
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

    r_cfg = run_agent("config")
    assert r_cfg.returncode == 0, r_cfg.stderr.decode()
    assert len(r_cfg.stdout) <= 64 * 1024
    out_cfg = json.loads(r_cfg.stdout.decode())
    assert out_cfg["request_nonce"] is None
    assert {k: v for k, v in out_cfg.items() if k != "request_nonce"} == desk_vault

    # Custom vault.root (e.g. /home/alice on another Linux host) works cleanly!
    custom_vault = {
        **DEFAULT_VAULT_CFG,
        "root": "/home/alice",
        "source_name": "laptop",
        "dirs": ["/home/alice/code"],
    }
    write_json(cfg_path, {"vault": custom_vault})
    r_custom = run_agent("config")
    assert r_custom.returncode == 0
    assert json.loads(r_custom.stdout.decode())["root"] == "/home/alice"

    write_json(cfg_path, {"vault": desk_vault})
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
        {**desk_vault, "dirs": ["/etc"]},
        {**desk_vault, "root": "/"},
        {**desk_vault, "root": "/home/alice", "dirs": ["/data/projects"]},
        {**desk_vault, "dirs": ["/data/a", "/data/a/b"]},
        {**desk_vault, "dirs": ["/data/projects/"]},
        {**desk_vault, "keep_all_days": 6},
        {**desk_vault, "keep_all_days": 40, "keep_daily_days": 30},
        {**desk_vault, "keep_last": 2},
        {**desk_vault, "source_name": "BAD_NAME"},
        {**desk_vault, "dir_excludes": {"/data/not_configured": ["foo/"]}},
    ):
        write_json(cfg_path, {"vault": bad_vault})
        assert run_agent("config").returncode != 0

    write_json(cfg_path, {"vault": desk_vault})

    # Matching source_name succeeds and writes 0o644 report!
    good = {"source": "desktop", "status": "backed_up", "ok": True, "pool_percent": 15, "snapshots": []}
    assert run_agent("report", json.dumps(good).encode("utf-8")).returncode == 0
    assert read_json(report_path) == good
    assert stat.S_IMODE(report_path.stat().st_mode) == 0o644

    # B4: Report with mismatched source or missing source MUST be rejected (rc=2) without overwriting vault.json!
    for wrong_src in (
        {"source": "laptop", "status": "backed_up", "ok": True},
        {"status": "backed_up", "ok": True},
        {"source": "", "status": "backed_up", "ok": True},
    ):
        r_bad_src = run_agent("report", json.dumps(wrong_src).encode("utf-8"))
        assert r_bad_src.returncode == 2
        assert read_json(report_path) == good

    # B4: Missing vault.source_name in local config MUST refuse report!
    write_json(cfg_path, {"vault": DEFAULT_VAULT_CFG})
    assert run_agent("report", json.dumps(good).encode("utf-8")).returncode == 2
    # Explicitly setting ZFS_VAULT_SOURCE_NAME works as fallback when configured!
    assert run_agent("report", json.dumps(good).encode("utf-8"), env_source_name="desktop").returncode == 0

    write_json(cfg_path, {"vault": desk_vault})

    # B7: Duplicate JSON keys and lone UTF-16 surrogates rejected (rc=2)!
    dup_key = b'{"source": "laptop", "source": "desktop", "ok": true}'
    lone_surr = b'{"source": "desktop", "ok": true, "msg": "\\ud800"}'
    oversize = b'{"source":"desktop","x":"' + b"a" * (256 * 1024 + 10) + b'"}'
    deep = ('{"source":"desktop","a":' * 25 + "1" + "}" * 25).encode("utf-8")
    for bad_payload in (
        dup_key,
        lone_surr,
        oversize,
        b"",
        b"{bad",
        b"[1,2]",
        b'"str"',
        b"123",
        b"null",
        b'{"source":"desktop","x": NaN}',
        deep,
    ):
        assert run_agent("report", bad_payload).returncode == 2, f"should reject {bad_payload[:60]!r}"
    for bad_cmd in (None, "", "id", "config extra", "report extra"):
        assert run_agent(bad_cmd).returncode == 2
    assert len(read_logger_lines(log_path)) >= 14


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
    # 1) Sync both sources independently via CLI; stdout emits bounded JSON (NO sync-result.json file!).
    p_d0, r_d0 = run_sync_cmd(ctx, now_ts=t0, source="desktop", run_id="run_desk_0001")
    p_l0, r_l0 = run_sync_cmd(ctx, now_ts=t0, source="laptop", run_id="run_lap_0001")
    assert p_d0.returncode == 0 and r_d0["outcome"] == "synced" and r_d0["run_id"] == "run_desk_0001"
    assert p_l0.returncode == 0 and r_l0["outcome"] == "synced" and r_l0["run_id"] == "run_lap_0001"
    assert not (desk["state_dir"] / "sync-result.json").exists()
    assert not (lap["state_dir"] / "sync-result.json").exists()

    assert (desk["mirror_dir"] / "data" / "projects" / "desk_secret.py").exists()
    assert not (desk["mirror_dir"] / "home").exists()
    assert (lap["mirror_dir"] / "home" / "alice" / "code" / "laptop_secret.py").exists()
    assert not (lap["mirror_dir"] / "data").exists()

    # 2) Deliver reports via `report` subcommand using per-source dedicated report keys.
    rep_d = {"source": "desktop", "run_id": "run_desk_0001", "status": "backed_up", "ok": True}
    rep_l = {"source": "laptop", "run_id": "run_lap_0001", "status": "backed_up", "ok": True}
    assert run_report_cmd(ctx, rep_d, source="desktop", run_id="run_desk_0001").returncode == 0
    assert run_report_cmd(ctx, rep_l, source="laptop", run_id="run_lap_0001").returncode == 0
    assert read_json(desk["report_path"]) == rep_d
    assert read_json(lap["report_path"]) == rep_l

    # Report subcommand rejects mismatched source or run_id before touching SSH!
    assert run_report_cmd(ctx, rep_l, source="desktop", run_id="run_lap_0001").returncode != 0
    assert run_report_cmd(ctx, rep_d, source="desktop", run_id="run_wrong_id").returncode != 0

    # 3) At t0 + 25m: desktop due & online; laptop offline -> desktop synced, laptop unreachable (rc=0)!
    p_d1, r_d1 = run_sync_cmd(ctx, now_ts=t0 + 25 * 60, source="desktop", run_id="run_desk_0002")
    p_l1, r_l1 = run_sync_cmd(
        ctx,
        now_ts=t0 + 25 * 60,
        source="laptop",
        run_id="run_lap_0002",
        host_overrides={"laptop": {"unreachable": "Connection timed out"}},
    )
    assert p_d1.returncode == 0 and r_d1["outcome"] == "synced" and r_d1["unreachable"] is None
    assert p_l1.returncode == 0 and r_l1["outcome"] == "unreachable" and r_l1["synced"] is False and r_l1["ok"] is True
    assert r_l1["unreachable"]["count"] == 1

    # 4) At t0 + 30m: laptop returns online with its own nonce while desktop is NOT due ->
    #    desktop returns skipped_not_due, laptop returns synced with triggered_by_nonce!
    lap["request_file"].write_text("lap-nonce-01", encoding="utf-8")
    p_d2, r_d2 = run_sync_cmd(ctx, now_ts=t0 + 30 * 60, source="desktop", run_id="run_desk_0003")
    p_l2, r_l2 = run_sync_cmd(ctx, now_ts=t0 + 30 * 60, source="laptop", run_id="run_lap_0003")
    assert p_d2.returncode == 0 and r_d2["outcome"] == "skipped_not_due" and r_d2["synced"] is False
    assert p_l2.returncode == 0 and r_l2["outcome"] == "synced" and r_l2["unreachable"] is None
    assert r_l2["triggered_by_nonce"] == "lap-nonce-01"


def test_b4_sync_config_rejects_duplicate_targets_shared_keys_and_bad_roots(tmp_path: Path) -> None:
    """B4 repro: sync.json MUST reject duplicate host:port, shared SSH keys, bad source names, and bad rrsync_root."""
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

    # Valid two-source config passes.
    write_json(
        cfg_p,
        {
            "sources": [
                make_src("desktop", host="10.0.0.176", port=22, rrsync_root="/data"),
                make_src("laptop", host="10.0.0.180", port=22, rrsync_root="/home/alice"),
            ]
        },
    )
    parsed_ok, err_ok = sync_mod.load_sync_config(str(cfg_p))
    assert parsed_ok is not None and err_ok is None

    # Bad source names rejected.
    for bad_name in ("", "Desktop", "my_pc", "-lead", "a" * 33, "a/b", "../etc", "pc.1"):
        write_json(cfg_p, {"sources": [make_src(bad_name)]})
        assert sync_mod.load_sync_config(str(cfg_p))[0] is None, f"should reject name {bad_name!r}"

    # Duplicate source name rejected.
    write_json(cfg_p, {"sources": [make_src("desktop", host="10.0.0.176"), make_src("desktop", host="10.0.0.177")]})
    assert sync_mod.load_sync_config(str(cfg_p))[0] is None

    # B4: Duplicate SSH target host:port (case-insensitive) rejected!
    write_json(
        cfg_p,
        {
            "sources": [
                make_src("desktop", host="hostA.lan", port=22),
                make_src("laptop", host="HOSTA.lan", port=22),
            ]
        },
    )
    p_dup_t, e_dup_t = sync_mod.load_sync_config(str(cfg_p))
    assert p_dup_t is None and e_dup_t is not None and "duplicate ssh target" in e_dup_t.lower()

    # B4: pull_key == report_key within one source rejected!
    write_json(
        cfg_p,
        {
            "sources": [
                make_src(
                    "desktop",
                    pull_key="/etc/code-vault/keys/desktop/same",
                    report_key="/etc/code-vault/keys/desktop/same",
                )
            ]
        },
    )
    p_same_k, e_same_k = sync_mod.load_sync_config(str(cfg_p))
    assert p_same_k is None and e_same_k is not None and "distinct" in e_same_k.lower()

    # B4: Shared key file across two sources rejected!
    write_json(
        cfg_p,
        {
            "sources": [
                make_src("desktop", host="10.0.0.176", pull_key="/etc/code-vault/keys/shared_pull"),
                make_src("laptop", host="10.0.0.180", pull_key="/etc/code-vault/keys/shared_pull"),
            ]
        },
    )
    p_sh_k, e_sh_k = sync_mod.load_sync_config(str(cfg_p))
    assert p_sh_k is None and e_sh_k is not None and "shares key" in e_sh_k.lower()

    # Illegal rrsync_root rejected.
    for bad_root in ("/", "/data/", "/home/../etc", "relative/dir", "/data/*"):
        write_json(cfg_p, {"sources": [make_src("desktop", rrsync_root=bad_root)]})
        assert sync_mod.load_sync_config(str(cfg_p))[0] is None, f"should reject rrsync_root {bad_root!r}"

    # Runtime rrsync_root enforcement: remote config trying dirs outside /home/alice/ MUST fail!
    ctx = setup_multi_sync_env(
        tmp_path / "rr_run",
        [
            {
                "name": "laptop",
                "host": "10.0.0.180",
                "port": 22,
                "rrsync_root": "/home/alice",
                "vault_dirs": ["/home/alice/code"],
            }
        ],
    )
    lap = ctx["sources"]["laptop"]
    (lap["remote_data"] / "code" / "a.py").write_text("ok\n", encoding="utf-8")

    t0 = 1797150000
    for idx, evil_vault in enumerate(
        (
            {**DEFAULT_VAULT_CFG, "root": "/data", "dirs": ["/data/projects"]},
            {**DEFAULT_VAULT_CFG, "root": "/home/alice", "dirs": ["/home/bob/code"]},
            {**DEFAULT_VAULT_CFG, "root": "/home/alice", "dirs": ["/home/alice"]},
            {**DEFAULT_VAULT_CFG, "root": "/home/alice", "dirs": ["/home/alice/a", "/home/alice/a/sub"]},
        )
    ):
        proc, sr = run_sync_cmd(
            ctx,
            now_ts=t0,
            source="laptop",
            run_id=f"run_evil_{idx:04d}",
            host_overrides={"laptop": {"raw_config_json": json.dumps(evil_vault)}},
        )
        assert proc.returncode != 0
        assert sr["outcome"] == "failed" and sr["ok"] is False and sr["synced"] is False
        assert not (lap["mirror_dir"] / "home" / "alice" / "code" / "a.py").exists()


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

    assert sr["source"] == "desktop"
    assert sr["outcome"] == "synced"
    assert sr["ok"] is True and sr["synced"] is True and sr["unreachable"] is None
    assert sr["keep_all_days"] == 7 and sr["keep_daily_days"] == 30
    assert sr["anomalies"] == []


def test_sync_unreachable_exits_0_tracks_count_and_clears_on_recovery(tmp_path: Path) -> None:
    """When host is unreachable (timeout/refused/no route), exit 0, outcome=unreachable, clear once back."""
    paths = setup_sync_env(tmp_path, vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")

    t0 = 1797150000
    p1, sr1 = run_sync_cmd(
        paths, now_ts=t0, run_id="run_u_0001", host_overrides={"desktop": {"unreachable": "Connection timed out"}}
    )
    assert p1.returncode == 0, p1.stderr
    assert sr1["outcome"] == "unreachable" and sr1["ok"] is True and sr1["synced"] is False
    assert sr1["unreachable"]["count"] == 1
    first_since = sr1["unreachable"]["since"]

    p2, sr2 = run_sync_cmd(
        paths, now_ts=t0 + 600, run_id="run_u_0002", host_overrides={"desktop": {"unreachable": "Connection refused"}}
    )
    assert p2.returncode == 0, p2.stderr
    assert sr2["outcome"] == "unreachable"
    assert sr2["unreachable"]["count"] == 2
    assert sr2["unreachable"]["since"] == first_since

    p3, sr3 = run_sync_cmd(
        paths, now_ts=t0 + 1200, run_id="run_u_0003", host_overrides={"desktop": {"pull_unreachable": "No route to host"}}
    )
    assert p3.returncode == 0, p3.stderr
    assert sr3["outcome"] == "unreachable" and sr3["ok"] is True and sr3["synced"] is False
    assert sr3["unreachable"]["count"] == 3
    assert sr3["unreachable"]["since"] == first_since

    p4, sr4 = run_sync_cmd(paths, now_ts=t0 + 1800, run_id="run_u_0004")
    assert p4.returncode == 0, p4.stderr
    assert sr4["outcome"] == "synced" and sr4["ok"] is True and sr4["synced"] is True and sr4["unreachable"] is None
    assert read_json(paths["sync_state"])["unreachable"] is None
    assert (paths["mirror_dir"] / "data" / "projects" / "a.py").exists()


def test_sync_auth_and_protocol_failure_is_real_error(tmp_path: Path) -> None:
    """SSH authentication / host-key failures are real errors (rc!=0, outcome=failed, NOT unreachable)."""
    paths = setup_sync_env(tmp_path, vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")

    t0 = 1797150000
    assert run_sync_cmd(paths, now_ts=t0, run_id="run_a_0001")[0].returncode == 0

    for idx, auth_err in enumerate(
        (
            "zfsbackup@10.0.0.176: Permission denied (publickey).",
            "Host key verification failed.",
        )
    ):
        proc, sr = run_sync_cmd(
            paths,
            now_ts=t0 + (idx + 1) * 1800,
            run_id=f"run_a_err_{idx}",
            host_overrides={"desktop": {"auth_fail": auth_err}},
        )
        assert proc.returncode != 0
        assert sr["outcome"] == "failed" and sr["ok"] is False and sr["synced"] is False and sr["unreachable"] is None
        assert sr["errors"]

    p_pull, sr_p = run_sync_cmd(
        paths,
        now_ts=t0 + 5400,
        run_id="run_a_pull",
        host_overrides={"desktop": {"pull_auth_fail": "root@10.0.0.176: Permission denied (publickey)."}},
    )
    assert p_pull.returncode != 0
    assert sr_p["outcome"] == "failed" and sr_p["ok"] is False and sr_p["synced"] is False and sr_p["unreachable"] is None


def test_b2_sync_rc24_allowed_and_rc23_rc25_produce_synced_partial(tmp_path: Path) -> None:
    """B2 repro: rc=24 (vanished) -> synced+ok=True with warning; rc=23/rc=25 -> synced_partial+ok=False."""
    t0 = 1797150000

    # 1) rsync rc=24 (vanished source files) is allowed -> outcome="synced", ok=True, warning recorded!
    paths24 = setup_sync_env(tmp_path / "rc24", vault_dirs=["/data/projects"])
    (paths24["remote_data"] / "projects" / "live.py").write_text("v=1\n", encoding="utf-8")
    fake_rsync24 = tmp_path / "rsync24.sh"
    fake_rsync24.write_text("#!/bin/sh\n/usr/bin/rsync \"$@\"\nexit 24\n", encoding="utf-8")
    fake_rsync24.chmod(0o755)
    p24, sr24 = run_sync_cmd(
        paths24,
        now_ts=t0,
        run_id="run_rc24_001",
        extra_env={"RSYNC_BIN": str(fake_rsync24)},
    )
    assert p24.returncode == 0, p24.stderr
    assert sr24["outcome"] == "synced" and sr24["synced"] is True and sr24["ok"] is True
    assert sr24["dirs"]["/data/projects"]["rsync_rc"] == 24
    assert any("24" in w for w in sr24["warnings"])

    # 2) Real rsync rc=23 with deleted_files=30 -> synced_partial, synced=True, ok=False, anomaly recorded!
    paths23 = setup_sync_env(tmp_path / "rc23", vault_dirs=["/data/projects"])
    src = paths23["remote_data"] / "projects"
    for i in range(40):
        (src / f"orig_{i:02d}.py").write_text(f"v={i}\n", encoding="utf-8")
    assert run_sync_cmd(paths23, now_ts=t0, run_id="run_rc23_000")[0].returncode == 0

    for i in range(30):
        (src / f"orig_{i:02d}.py").unlink()
        (src / f"new_{i:02d}.py").write_text(f"n={i}\n", encoding="utf-8")
    unreadable = src / "zzz_unreadable.py"
    unreadable.write_text("locked\n", encoding="utf-8")
    unreadable.chmod(0o000)
    try:
        p23, sr23 = run_sync_cmd(paths23, now_ts=t0 + 25 * 60, run_id="run_rc23_001")
    finally:
        unreadable.chmod(0o644)

    assert p23.returncode != 0
    assert sr23["outcome"] == "synced_partial" and sr23["synced"] is True and sr23["ok"] is False
    assert sr23["dirs"]["/data/projects"]["rsync_rc"] == 23
    assert sr23["dirs"]["/data/projects"]["deleted_files"] == 30
    assert len(sr23["anomalies"]) == 1
    assert "rc=23" in sr23["anomalies"][0]["reason"] and "deleted_files=30" in sr23["anomalies"][0]["reason"]

    # 3) Real rsync rc=25 (max-delete triggered) -> synced_partial, synced=True, ok=False, mirror preserved!
    paths25 = setup_sync_env(tmp_path / "rc25", vault_dirs=["/data/projects"])
    src2 = paths25["remote_data"] / "projects"
    for i in range(120):
        (src2 / f"f_{i:03d}.py").write_text("x\n", encoding="utf-8")
    assert run_sync_cmd(paths25, now_ts=t0, run_id="run_rc25_000")[0].returncode == 0
    for f in src2.glob("f_*.py"):
        f.unlink()
    p25, sr25 = run_sync_cmd(paths25, now_ts=t0 + 25 * 60, run_id="run_rc25_001")
    assert p25.returncode != 0
    assert sr25["outcome"] == "synced_partial" and sr25["synced"] is True and sr25["ok"] is False
    assert sr25["dirs"]["/data/projects"]["rsync_rc"] == 25
    assert len(sr25["anomalies"]) == 1
    assert len(list((paths25["mirror_dir"] / "data" / "projects").glob("f_*.py"))) >= 70


def test_sync_immediate_backup_request_nonce_and_schedule_gate(tmp_path: Path) -> None:
    paths = setup_sync_env(tmp_path, vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")

    t0 = 1797150000
    p0, sr0 = run_sync_cmd(paths, now_ts=t0, run_id="run_n_0000")
    assert p0.returncode == 0 and sr0["outcome"] == "synced"

    p_skip, sr_skip = run_sync_cmd(paths, now_ts=t0 + 5 * 60, run_id="run_n_0001")
    assert p_skip.returncode == 0 and sr_skip["outcome"] == "skipped_not_due" and sr_skip["synced"] is False

    for idx, bad in enumerate(("x" * 65, "bad space", "line\n2")):
        paths["request_file"].write_text(bad, encoding="utf-8")
        p_b, sr_b = run_sync_cmd(paths, now_ts=t0 + 6 * 60, run_id=f"run_nb_{idx}")
        assert p_b.returncode == 0 and sr_b["outcome"] == "skipped_not_due"

    paths["request_file"].write_text("nonce-001", encoding="utf-8")
    p_imm, sr_imm = run_sync_cmd(paths, now_ts=t0 + 7 * 60, run_id="run_n_imm1")
    assert p_imm.returncode == 0 and sr_imm["outcome"] == "synced"
    assert sr_imm["triggered_by_nonce"] == "nonce-001"

    p_again, sr_again = run_sync_cmd(paths, now_ts=t0 + 9 * 60, run_id="run_n_imm2")
    assert p_again.returncode == 0 and sr_again["outcome"] == "skipped_not_due"


def test_sync_fallback_config_and_both_invalid_stops(tmp_path: Path) -> None:
    paths = setup_sync_env(tmp_path / "fb", vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    t0 = 1797150000
    assert run_sync_cmd(paths, now_ts=t0, run_id="run_fb_000")[0].returncode == 0

    evil_low = json.dumps({**DEFAULT_VAULT_CFG, "dirs": ["/data/projects"], "keep_all_days": 3})
    p_fb, sr_fb = run_sync_cmd(
        paths,
        now_ts=t0 + 25 * 60,
        run_id="run_fb_001",
        host_overrides={"desktop": {"raw_config_json": evil_low}},
    )
    assert p_fb.returncode == 0, p_fb.stderr
    assert sr_fb["outcome"] == "synced" and sr_fb["effective_config"]["using_fallback_config"] is True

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
    p_bad, sr_bad = run_sync_cmd(
        paths2,
        now_ts=t0,
        run_id="run_fb_bad",
        host_overrides={"desktop": {"raw_config_json": evil_remote}},
    )
    assert p_bad.returncode != 0
    assert sr_bad["outcome"] == "failed" and sr_bad["synced"] is False and sr_bad["ok"] is False
    assert not (paths2["mirror_dir"] / "data" / "projects" / "keep.py").exists()


def test_b8_sync_stdout_hard_256kb_cap_never_emits_oversized_or_false_success(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B8 repro: serialize_bounded_json & _emit_bounded_sync_result enforce <=256KB hard cap and NEVER emit oversized ok=True."""
    cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_b8_mod")
    sync_mod = load_script_module(Path(CODE_VAULT_SYNC_BIN), "sync_b8_mod")

    # 1) Truncatable lists (warnings/stale_subtrees) shrink cleanly to fit <= 256KB with truncated=True!
    truncatable = {
        "schema_version": 1,
        "source": "desktop",
        "run_id": "run_b8_trunc",
        "outcome": "synced",
        "ok": True,
        "synced": True,
        "started_at": "2026-12-13T00:00:00+00:00",
        "finished_at": "2026-12-13T00:00:05+00:00",
        "dirs": {"/data/projects": {"files": 10, "deleted_files": 0, "transferred_files": 1, "transferred_bytes": 10, "rsync_rc": 0}},
        "anomalies": [],
        "stale_subtrees": [f"/data/old_{i:04d}_" + "x" * 200 for i in range(1500)],
        "warnings": [f"warn_{i:04d}_" + "w" * 200 for i in range(1500)],
        "errors": [],
        "truncated": False,
        "truncated_fields": [],
    }
    obj1, raw1, used_fb1 = cvc.serialize_bounded_json(
        truncatable,
        max_bytes=cvc.MAX_SYNC_RESULT_BYTES,
        fallback_factory=lambda sz: {"outcome": "failed", "ok": False, "synced": False, "truncated": True, "errors": [f"oversized {sz}"]},
    )
    assert used_fb1 is False and len(raw1) <= cvc.MAX_SYNC_RESULT_BYTES
    parsed1 = json.loads(raw1.decode("utf-8"))
    assert parsed1["truncated"] is True and obj1["truncated"] is True
    assert set(parsed1["truncated_fields"]) >= {"stale_subtrees", "warnings"}

    # 2) Irreducible oversized payload (e.g. huge dirs dict) MUST fail safe to tiny outcome="failed", ok=False <= 256KB!
    huge_dirs = {
        f"/data/dir_{i:04d}": {"note": "X" * 5000, "files": i, "rsync_rc": 0}
        for i in range(80)
    }
    oversized_success = {
        "schema_version": 1,
        "source": "desktop",
        "run_id": "run_b8_over",
        "outcome": "synced",
        "ok": True,
        "synced": True,
        "started_at": "2026-12-13T00:00:00+00:00",
        "finished_at": "2026-12-13T00:00:05+00:00",
        "dirs": huge_dirs,
        "anomalies": [],
        "stale_subtrees": [],
        "warnings": [],
        "errors": [],
        "truncated": False,
        "truncated_fields": [],
    }
    emitted_obj, used_fb2 = sync_mod._emit_bounded_sync_result(
        oversized_success,
        source_name="desktop",
        run_id="run_b8_over",
        started_at="2026-12-13T00:00:00+00:00",
        expected_root="/data",
    )
    assert used_fb2 is True and emitted_obj["outcome"] == "failed"
    emitted = capsys.readouterr().out
    assert len(emitted.encode("utf-8")) <= cvc.MAX_SYNC_RESULT_BYTES
    parsed2 = json.loads(emitted)
    assert parsed2["outcome"] == "failed"
    assert parsed2["ok"] is False
    assert parsed2["synced"] is False
    assert parsed2["truncated"] is True
    assert parsed2["run_id"] == "run_b8_over"
    assert parsed2["errors"]


def test_sync_p1_4_combined_1mb_cap_pgid_error_no_container_units_and_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify container systemd units are removed, 1MB combined cap, PGID reaping, report flood cap, and per-source flock."""
    cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_p14_test")

    # Host-driven architecture: NO timer/service inside container!
    assert not (SYSTEM_DIR / "code-vault-sync.service").exists()
    assert not (SYSTEM_DIR / "code-vault-sync.timer").exists()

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

    cvc2 = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_pgalive_test")
    monkeypatch.setattr(cvc2, "_ensure_process_group_gone", lambda _pgid, _proc: False)
    rc_pg, _, _, err_pg = cvc2.run_bounded(["/usr/bin/python3", "-c", "print('hi')"], timeout=5)
    assert rc_pg == -1 and err_pg is not None and "still alive" in err_pg

    paths = setup_sync_env(tmp_path / "flood", vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "a.py").write_text("ok\n", encoding="utf-8")
    r_f = run_report_cmd(
        paths,
        {"source": "desktop", "run_id": "run_flood_1", "status": "backed_up", "ok": True},
        run_id="run_flood_1",
        host_overrides={"desktop": {"report_flood": True}},
    )
    assert r_f.returncode != 0 and b"exceeded" in r_f.stderr.lower()

    with open(paths["sync_lock"], "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        p_lk, sr_lk = run_sync_cmd(paths, now_ts=1797155000, run_id="run_lock_1")
        assert p_lk.returncode != 0
        assert sr_lk["outcome"] == "failed" and any("already running" in e.lower() for e in sr_lk["errors"])
