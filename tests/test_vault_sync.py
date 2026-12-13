"""Tests for system/code-vault-sync (multi-source LXC container side, real rsync + real rrsync) and zfs-vault-agent."""

from __future__ import annotations

import datetime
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
    """Multi-host SSH wrapper routing zfsbackup@<host> -> real zfs-vault-agent and root@<host> -> real rrsync -ro."""
    script = """#!/usr/bin/python3
import json, os, subprocess, sys

args = sys.argv[1:]
port = 22
i = 0
while i < len(args):
    tok = args[i]
    if tok == "-p" and i + 1 < len(args):
        port = int(args[i + 1])
        i += 2
    elif tok in ("-i", "-o", "-l") and i + 1 < len(args):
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
    """Create a multi-source LXC sync environment with shared keys/known_hosts and per-source mounts."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    mirror_base = tmp_path / "ct_mirror"
    state_base = tmp_path / "ct_state"
    hoststatus_base = tmp_path / "ct_hoststatus"
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text("", encoding="utf-8")
    for p in (mirror_base, state_base, hoststatus_base):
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
        src_hoststatus = hoststatus_base / name
        req_dir = tmp_path / f"req_{name}"
        for d in (src_mirror, src_state, src_hoststatus, req_dir):
            d.mkdir(parents=True, exist_ok=True)

        report_path = tmp_path / f"vault_rep_{name}" / "vault.json"
        agent_log = tmp_path / f"agent_{name}.jsonl"
        req_file = req_dir / "request"

        sync_sources_cfg.append(
            {
                "name": name,
                "host": host,
                "port": port,
                "rrsync_root": rrsync_root,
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
        }
        per_source[name] = {
            "remote_data": src_root,
            "desktop_cfg": cfg_path,
            "mirror_dir": src_mirror,
            "state_dir": src_state,
            "sync_state": src_state / "sync-state.json",
            "sync_result": src_state / "sync-result.json",
            "host_status": src_hoststatus / "host-status.json",
            "report_path": report_path,
            "request_file": req_file,
            "agent_log": agent_log,
        }

    sync_cfg_path = tmp_path / "sync.json"
    write_json(
        sync_cfg_path,
        {
            "pull_key": "/dev/null",
            "report_key": "/dev/null",
            "known_hosts": str(known_hosts),
            "mirror_dir": str(mirror_base),
            "state_dir": str(state_base),
            "hoststatus_dir": str(hoststatus_base),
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
        "hoststatus_base": hoststatus_base,
        "sync_cfg": sync_cfg_path,
        "sync_lock": state_base / ".code-vault-sync.lock",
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


def run_sync(
    env_ctx: dict[str, Any],
    now_ts: int,
    *,
    host_overrides: dict[str, dict[str, Any]] | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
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

    # Custom vault.root (e.g. /home/alice on another Linux host) works cleanly!
    custom_vault = {
        **DEFAULT_VAULT_CFG,
        "root": "/home/alice",
        "dirs": ["/home/alice/code"],
    }
    write_json(cfg_path, {"vault": custom_vault})
    r_custom = run_agent("config")
    assert r_custom.returncode == 0
    assert json.loads(r_custom.stdout.decode())["root"] == "/home/alice"

    write_json(cfg_path, {"vault": DEFAULT_VAULT_CFG})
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
        {**DEFAULT_VAULT_CFG, "root": "/"},
        {**DEFAULT_VAULT_CFG, "root": "/home/alice", "dirs": ["/data/projects"]},
        {**DEFAULT_VAULT_CFG, "dirs": ["/data/a", "/data/a/b"]},
        {**DEFAULT_VAULT_CFG, "dirs": ["/data/projects/"]},
        {**DEFAULT_VAULT_CFG, "keep_all_days": 6},
        {**DEFAULT_VAULT_CFG, "keep_all_days": 40, "keep_daily_days": 30},
        {**DEFAULT_VAULT_CFG, "keep_last": 2},
        {**DEFAULT_VAULT_CFG, "dir_excludes": {"/data/not_configured": ["foo/"]}},
    ):
        write_json(cfg_path, {"vault": bad_vault})
        assert run_agent("config").returncode != 0

    good = {"source": "desktop", "ok": True, "pool_percent": 15, "snapshots": []}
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


def test_sync_multi_host_isolation_offline_schedule_and_report_privacy(tmp_path: Path) -> None:
    """Two hosts (desktop:/data + laptop:/home/alice): independent sync, offline, nonce, and zero cross-host report leakage."""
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
    # Pre-seed distinct host-status.json per source with unique snapshot names & datasets.
    for s_name, s_obj, snap_tag in (
        ("desktop", desk, "code-20261201-111111"),
        ("laptop", lap, "code-20261201-222222"),
    ):
        write_json(
            s_obj["host_status"],
            {
                "schema_version": 1,
                "source": s_name,
                "ok": True,
                "started_at": "2026-12-01T00:00:00+00:00",
                "finished_at": "2026-12-01T00:00:05+00:00",
                "last_run_id": f"prev_{s_name}_0001",
                "snapshot_taken": True,
                "latest_snapshot": snap_tag,
                "dataset": f"vault/sources/{s_name}",
                "dataset_used": 1000,
                "dataset_quota": 50 * 1024**3,
                "pool": "vault",
                "pool_percent": 15,
                "thinpool": "pve/data",
                "thinpool_data_percent": 20.0,
                "thinpool_metadata_percent": 10.0,
                "snapshots": [
                    {
                        "name": snap_tag,
                        "createtxg": 101,
                        "guid": f"G_{s_name}",
                        "pve_time": t0 - 3600,
                        "pve_time_iso": datetime.datetime.fromtimestamp(t0 - 3600, datetime.timezone.utc).isoformat(),
                    }
                ],
                "effective_retention": {
                    "keep_all_days": 7,
                    "keep_daily_days": 30,
                    "keep_all_days_floor": 7,
                    "keep_daily_days_floor": 30,
                    "min_interval_minutes": 10,
                },
                "anomalies": [],
                "warnings": [],
                "errors": [],
            },
        )

    # 1) Both online -> sync independently into /mirror/<name>, write /state/<name>/sync-result.json, report isolated!
    r0 = run_sync(ctx, now_ts=t0)
    assert r0.returncode == 0, r0.stderr
    assert (desk["mirror_dir"] / "data" / "projects" / "desk_secret.py").exists()
    assert not (desk["mirror_dir"] / "home").exists()
    assert (lap["mirror_dir"] / "home" / "alice" / "code" / "laptop_secret.py").exists()
    assert not (lap["mirror_dir"] / "data").exists()

    rep_desk_raw = desk["report_path"].read_text(encoding="utf-8")
    rep_lap_raw = lap["report_path"].read_text(encoding="utf-8")
    # Strict privacy/isolation: desktop report contains ZERO laptop identifiers, and vice versa!
    for forbidden in ("laptop", "alice", "code-20261201-222222", "vault/sources/laptop"):
        assert forbidden not in rep_desk_raw, f"leaked {forbidden!r} into desktop report"
    for forbidden in ("desktop", "/data/projects", "code-20261201-111111", "vault/sources/desktop"):
        assert forbidden not in rep_lap_raw, f"leaked {forbidden!r} into laptop report"

    rep_desk = json.loads(rep_desk_raw)
    rep_lap = json.loads(rep_lap_raw)
    assert rep_desk["source"] == "desktop" and rep_desk["dataset"] == "vault/sources/desktop"
    assert rep_lap["source"] == "laptop" and rep_lap["dataset"] == "vault/sources/laptop"

    # 2) At t0 + 25m: desktop due (every 20m) & online; laptop offline (Connection timed out) ->
    #    overall rc=0, desktop syncs fresh run_id, laptop records unreachable!
    desk_rid0 = read_json(desk["sync_result"])["run_id"]
    r1 = run_sync(ctx, now_ts=t0 + 25 * 60, host_overrides={"laptop": {"unreachable": "Connection timed out"}})
    assert r1.returncode == 0, r1.stderr
    sr_desk1 = read_json(desk["sync_result"])
    sr_lap1 = read_json(lap["sync_result"])
    assert sr_desk1["run_id"] != desk_rid0 and sr_desk1["synced"] is True and sr_desk1["unreachable"] is None
    assert sr_lap1["source"] == "laptop" and sr_lap1["synced"] is False and sr_lap1["ok"] is True
    assert sr_lap1["unreachable"]["count"] == 1

    # 3) At t0 + 30m: laptop comes back online with its own nonce while desktop is NOT due (only 5m since last run) ->
    #    ONLY laptop syncs; desktop stays untouched!
    lap["request_file"].write_text("lap-nonce-01", encoding="utf-8")
    desk_rid1 = sr_desk1["run_id"]
    r2 = run_sync(ctx, now_ts=t0 + 30 * 60)
    assert r2.returncode == 0, r2.stderr
    assert read_json(desk["sync_result"])["run_id"] == desk_rid1
    sr_lap2 = read_json(lap["sync_result"])
    assert sr_lap2["synced"] is True and sr_lap2["unreachable"] is None
    assert sr_lap2["triggered_by_nonce"] == "lap-nonce-01"


def test_sync_source_name_validation_collision_and_rrsync_root_enforcement(tmp_path: Path) -> None:
    """Validate source name regex, duplicate name collisions, and per-source rrsync_root directory enforcement."""
    # 1) Invalid source names & duplicate collisions rejected by load_sync_config!
    sync_mod = load_script_module(Path(CODE_VAULT_SYNC_BIN), "code_vault_sync_val_mod")
    base_cfg: dict[str, Any] = {
        "pull_key": "/dev/null",
        "report_key": "/dev/null",
        "sources": [{"name": "desktop", "host": "10.0.0.176", "port": 22, "rrsync_root": "/data"}],
    }
    cfg_p = tmp_path / "sync_val.json"

    for bad_name in ("", "Desktop", "my_pc", "-lead", "a" * 33, "a/b", "../etc", "pc.1"):
        bad_cfg = {
            **base_cfg,
            "sources": [{"name": bad_name, "host": "10.0.0.176", "port": 22, "rrsync_root": "/data"}],
        }
        write_json(cfg_p, bad_cfg)
        parsed, err = sync_mod.load_sync_config(str(cfg_p))
        assert parsed is None and err is not None, f"should reject source name {bad_name!r}"

    # Duplicate source name collision rejected!
    dup_cfg = {
        **base_cfg,
        "sources": [
            {"name": "desktop", "host": "10.0.0.176", "port": 22, "rrsync_root": "/data"},
            {"name": "desktop", "host": "10.0.0.177", "port": 22, "rrsync_root": "/home/u"},
        ],
    }
    write_json(cfg_p, dup_cfg)
    assert sync_mod.load_sync_config(str(cfg_p))[0] is None

    # Illegal rrsync_root ('/', trailing '/', '..', relative) rejected!
    for bad_root in ("/", "/data/", "/home/../etc", "relative/dir", "/data/*"):
        bad_r_cfg = {
            **base_cfg,
            "sources": [{"name": "desktop", "host": "10.0.0.176", "port": 22, "rrsync_root": bad_root}],
        }
        write_json(cfg_p, bad_r_cfg)
        assert sync_mod.load_sync_config(str(cfg_p))[0] is None, f"should reject rrsync_root {bad_root!r}"

    # 2) Runtime rrsync_root enforcement: laptop has rrsync_root=/home/alice; remote config trying
    #    dirs outside /home/alice/ (e.g. /data/projects, /home/bob/code, /home/alice itself, or wrong root) MUST be rejected!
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
    for evil_vault in (
        {**DEFAULT_VAULT_CFG, "root": "/data", "dirs": ["/data/projects"]},
        {**DEFAULT_VAULT_CFG, "root": "/home/alice", "dirs": ["/home/bob/code"]},
        {**DEFAULT_VAULT_CFG, "root": "/home/alice", "dirs": ["/home/alice"]},
        {**DEFAULT_VAULT_CFG, "root": "/home/alice", "dirs": ["/home/alice/a", "/home/alice/a/sub"]},
    ):
        r = run_sync(
            ctx,
            now_ts=t0,
            host_overrides={"laptop": {"raw_config_json": json.dumps(evil_vault)}},
        )
        assert r.returncode != 0
        sr = read_json(lap["sync_result"])
        assert sr["ok"] is False and sr["synced"] is False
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
    assert sr["source"] == "desktop"
    assert sr["ok"] is True and sr["synced"] is True and sr["unreachable"] is None
    assert sr["keep_all_days"] == 7 and sr["keep_daily_days"] == 30
    assert sr["anomalies"] == []


def test_sync_unreachable_exits_0_tracks_count_and_clears_on_recovery(tmp_path: Path) -> None:
    """When host is unreachable (timeout/refused/no route), exit 0, record unreachable, clear once back."""
    paths = setup_sync_env(tmp_path, vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")

    t0 = 1797150000
    r1 = run_sync(paths, now_ts=t0, host_overrides={"desktop": {"unreachable": "Connection timed out"}})
    assert r1.returncode == 0, r1.stderr
    sr1 = read_json(paths["sync_result"])
    assert sr1["ok"] is True and sr1["synced"] is False
    assert sr1["unreachable"]["count"] == 1
    first_since = sr1["unreachable"]["since"]

    r2 = run_sync(paths, now_ts=t0 + 600, host_overrides={"desktop": {"unreachable": "Connection refused"}})
    assert r2.returncode == 0, r2.stderr
    sr2 = read_json(paths["sync_result"])
    assert sr2["unreachable"]["count"] == 2
    assert sr2["unreachable"]["since"] == first_since

    r3 = run_sync(paths, now_ts=t0 + 1200, host_overrides={"desktop": {"pull_unreachable": "No route to host"}})
    assert r3.returncode == 0, r3.stderr
    sr3 = read_json(paths["sync_result"])
    assert sr3["ok"] is True and sr3["synced"] is False
    assert sr3["unreachable"]["count"] == 3
    assert sr3["unreachable"]["since"] == first_since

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

    t0 = 1797150000
    assert run_sync(paths, now_ts=t0).returncode == 0

    for auth_err in (
        "zfsbackup@10.0.0.176: Permission denied (publickey).",
        "Host key verification failed.",
    ):
        r = run_sync(paths, now_ts=t0 + 1800, host_overrides={"desktop": {"auth_fail": auth_err}})
        assert r.returncode != 0
        sr = read_json(paths["sync_result"])
        assert sr["ok"] is False and sr["synced"] is False and sr["unreachable"] is None
        assert sr["errors"]

    r_pull = run_sync(
        paths,
        now_ts=t0 + 3600,
        host_overrides={"desktop": {"pull_auth_fail": "root@10.0.0.176: Permission denied (publickey)."}},
    )
    assert r_pull.returncode != 0
    sr_p = read_json(paths["sync_result"])
    assert sr_p["ok"] is False and sr_p["synced"] is False and sr_p["unreachable"] is None


def test_sync_rc23_deleted_30_and_rc25_anomalies(tmp_path: Path) -> None:
    """Real rsync rc=23 with deleted=30 AND rc=25 max-delete both produce anomalies in sync-result.json."""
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

    assert run_sync(paths, now_ts=t0 + 5 * 60).returncode == 0
    assert read_json(paths["sync_result"])["run_id"] == run_id_0

    for bad in ("x" * 65, "bad space", "line\n2"):
        paths["request_file"].write_text(bad, encoding="utf-8")
        assert run_sync(paths, now_ts=t0 + 6 * 60).returncode == 0
        assert read_json(paths["sync_result"])["run_id"] == run_id_0

    paths["request_file"].write_text("nonce-001", encoding="utf-8")
    assert run_sync(paths, now_ts=t0 + 7 * 60).returncode == 0
    sr_imm = read_json(paths["sync_result"])
    assert sr_imm["run_id"] != run_id_0
    assert sr_imm["triggered_by_nonce"] == "nonce-001"

    assert run_sync(paths, now_ts=t0 + 9 * 60).returncode == 0
    assert read_json(paths["sync_result"])["run_id"] == sr_imm["run_id"]


def test_sync_fallback_config_and_both_invalid_stops(tmp_path: Path) -> None:
    paths = setup_sync_env(tmp_path / "fb", vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    t0 = 1797150000
    assert run_sync(paths, now_ts=t0).returncode == 0

    evil_low = json.dumps({**DEFAULT_VAULT_CFG, "dirs": ["/data/projects"], "keep_all_days": 3})
    r_fb = run_sync(paths, now_ts=t0 + 25 * 60, host_overrides={"desktop": {"raw_config_json": evil_low}})
    assert r_fb.returncode == 0, r_fb.stderr
    sr = read_json(paths["sync_result"])
    assert sr["effective_config"]["using_fallback_config"] is True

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
    r_bad = run_sync(paths2, now_ts=t0, host_overrides={"desktop": {"raw_config_json": evil_remote}})
    assert r_bad.returncode != 0
    assert not (paths2["mirror_dir"] / "data" / "projects" / "keep.py").exists()


def test_sync_merges_host_status_into_vault_json_with_unreachable_and_host(tmp_path: Path) -> None:
    paths = setup_sync_env(tmp_path, vault_dirs=["/data/projects"])
    (paths["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")

    t0 = 1797150000
    write_json(
        paths["host_status"],
        {
            "schema_version": 1,
            "source": "desktop",
            "ok": True,
            "started_at": "2026-12-13T00:00:00+00:00",
            "finished_at": "2026-12-13T00:00:05+00:00",
            "last_run_id": "prevrunid1234",
            "snapshot_taken": True,
            "latest_snapshot": "code-20261213-000000",
            "dataset": "vault/sources/desktop",
            "dataset_used": 123456,
            "dataset_quota": 120 * 1024 * 1024 * 1024,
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
    assert rep["source"] == "desktop"
    assert rep["ok"] is True
    assert rep["unreachable"] is None
    assert rep["host"] == {
        "last_run": "2026-12-13T00:00:05+00:00",
        "last_run_id": "prevrunid1234",
        "ok": True,
        "errors": [],
    }
    assert rep["dataset"] == "vault/sources/desktop"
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
    r_f = run_sync(paths, now_ts=1797150000, host_overrides={"desktop": {"report_flood": True}})
    assert r_f.returncode == 0 and "exceeded" in r_f.stderr.lower()

    with open(paths["sync_lock"], "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        r_lk = run_sync(paths, now_ts=1797155000)
        assert r_lk.returncode != 0 and "already running" in r_lk.stderr.lower()
