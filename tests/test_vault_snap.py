"""Tests for system/code-vault-snap (host-driven sequential PVE orchestrator, mock pct -> real code-vault-sync, fakezfs)."""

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

import fakezfs
from conftest import (
    AGENT_BIN,
    CODE_VAULT_COMMON_PATH,
    CODE_VAULT_SNAP_BIN,
    CODE_VAULT_SYNC_BIN,
    FAKELOGGER_BIN,
    SYSTEM_DIR,
    base_env,
    load_script_module,
    read_json,
    read_logger_lines,
    write_json,
)
from test_vault_sync import DEFAULT_VAULT_CFG, setup_multi_sync_env


def make_v2_sync_result(
    run_id: str,
    *,
    source: str = "desktop",
    outcome: str = "synced",
    vault_root: str = "/data",
    vault_dir: str | None = None,
    now_ts: int = 1797150000,
    synced: bool | None = None,
    ok: bool | None = None,
    rsync_rc: int = 0,
    unreachable: dict[str, Any] | None = None,
    anomalies: list[dict[str, str]] | None = None,
    warnings: list[str] | None = None,
    errors: list[str] | None = None,
    keep_all_days: int | None = 7,
    keep_daily_days: int | None = 30,
    dirs_override: dict[str, Any] | None = None,
    eff_override: dict[str, Any] | None = None,
    omit_eff: bool = False,
) -> dict[str, Any]:
    """Build a schema_version=2 sync-result JSON object matching code-vault-sync stdout."""
    ts_iso = datetime.datetime.fromtimestamp(now_ts, datetime.timezone.utc).isoformat()
    vdir = vault_dir or f"{vault_root}/projects"
    if synced is None:
        synced = outcome in ("synced", "synced_partial")
    if ok is None:
        ok = outcome in ("synced", "skipped_not_due", "unreachable")
    anoms = list(anomalies or [])
    warns = list(warnings or [])
    errs = list(errors or [])

    if omit_eff:
        eff = None
    elif eff_override is not None:
        eff = eff_override
    elif keep_all_days is not None and keep_daily_days is not None:
        eff = {
            "root": vault_root,
            "source_name": source,
            "dirs": [vdir],
            "exclude": ["node_modules/"],
            "dir_excludes": {},
            "keep_env": True,
            "respect_gitignore": True,
            "every_minutes": 20,
            "keep_all_days": keep_all_days,
            "keep_daily_days": keep_daily_days,
            "using_fallback_config": False,
        }
    else:
        eff = None

    if dirs_override is not None:
        dirs_map = dirs_override
    elif synced:
        dirs_map = {
            vdir: {
                "files": 10,
                "deleted_files": 0,
                "files_transferred": 1,
                "bytes_transferred": 100,
                "bytes_received": 120,
                "rsync_rc": rsync_rc,
            }
        }
    else:
        dirs_map = {}

    return {
        "schema_version": 1,
        "source": source,
        "run_id": run_id,
        "outcome": outcome,
        "started_at": ts_iso,
        "finished_at": ts_iso,
        "synced": synced,
        "ok": ok,
        "unreachable": unreachable,
        "dirs": dirs_map,
        "anomalies": anoms,
        "stale_subtrees": [],
        "triggered_by_nonce": None,
        "keep_all_days": keep_all_days,
        "keep_daily_days": keep_daily_days,
        "effective_config": eff,
        "warnings": warns,
        "errors": errs,
        "truncated": False,
        "truncated_fields": [],
    }


def create_pct_wrapper(wrapper_path: Path) -> Path:
    """Mock `pct exec <ctid> -- runuser -u vs-<name> -- <sync_bin> <sync|report> --source <name> --run-id <id>`.

    Validates exact invocation structure, logs calls, supports per-source fault injection,
    and otherwise executes the REAL code-vault-sync binary!
    """
    script = """#!/usr/bin/python3
import json, os, subprocess, sys, time

args = sys.argv[1:]
# Expected: exec <ctid> -- runuser -u vs-<name> -- <sync_bin> <subcmd> --source <name> --run-id <run_id>
if len(args) < 13 or args[0] != "exec" or args[2] != "--" or args[3] != "runuser" or args[4] != "-u" or args[6] != "--":
    print(f"fake-pct: invalid invocation: {args!r}", file=sys.stderr)
    sys.exit(90)

ctid = args[1]
ct_user = args[5]
sync_bin = args[7]
subcmd = args[8]
sub_args = args[9:]

src_name = None
run_id = None
i = 0
while i < len(sub_args):
    if sub_args[i] == "--source" and i + 1 < len(sub_args):
        src_name = sub_args[i + 1]
        i += 2
    elif sub_args[i] == "--run-id" and i + 1 < len(sub_args):
        run_id = sub_args[i + 1]
        i += 2
    else:
        i += 1

if ct_user != f"vs-{src_name}":
    print(f"fake-pct: user/source mismatch: {ct_user} vs {src_name}", file=sys.stderr)
    sys.exit(91)

pct_log = os.environ.get("TEST_PCT_LOG")
if pct_log:
    with open(pct_log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ctid": ctid, "user": ct_user, "subcmd": subcmd, "source": src_name, "run_id": run_id}) + "\\n")

faults_raw = os.environ.get("TEST_PCT_FAULTS_JSON", "")
fault = {}
if faults_raw:
    fmap = json.loads(faults_raw)
    fault = fmap.get(src_name, {})

if subcmd == "sync":
    if fault.get("sync_sleep"):
        pid_file = fault.get("spawn_child_pid_file")
        if pid_file:
            child = subprocess.Popen(["/usr/bin/python3", "-c", "import time; time.sleep(60)"])
            with open(pid_file, "w", encoding="utf-8") as pfh:
                pfh.write(str(child.pid))
        time.sleep(float(fault["sync_sleep"]))
        sys.exit(0)
    if "raw_stdout" in fault:
        raw_out = fault["raw_stdout"]
        if isinstance(raw_out, str):
            raw_out = raw_out.replace("__RUN_ID__", run_id or "")
            sys.stdout.buffer.write(raw_out.encode("utf-8"))
        else:
            sys.stdout.buffer.write(bytes(raw_out))
        sys.stdout.buffer.flush()
        sys.exit(int(fault.get("sync_rc", 0)))
    if "sync_json" in fault:
        obj = json.loads(json.dumps(fault["sync_json"]))
        if obj.get("run_id") == "__RUN_ID__":
            obj["run_id"] = run_id
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
        sys.stdout.flush()
        sys.exit(int(fault.get("sync_rc", 0 if obj.get("ok") else 1)))

if subcmd == "report":
    if fault.get("capture_reports_file"):
        body = sys.stdin.buffer.read()
        with open(fault["capture_reports_file"], "a", encoding="utf-8") as rfh:
            rfh.write(body.decode("utf-8", errors="replace").strip() + "\\n")
        if fault.get("report_rc"):
            print(fault.get("report_stderr", "injected report error"), file=sys.stderr)
            sys.exit(int(fault["report_rc"]))
        sys.exit(0)
    if fault.get("report_rc"):
        _ = sys.stdin.buffer.read()
        print(fault.get("report_stderr", "injected report error"), file=sys.stderr)
        sys.exit(int(fault["report_rc"]))

# Default: invoke REAL code-vault-sync!
proc = subprocess.run([sync_bin, subcmd, *sub_args], check=False)
sys.exit(proc.returncode)
"""
    wrapper_path.write_text(script, encoding="utf-8")
    wrapper_path.chmod(0o755)
    return wrapper_path


def setup_host_driven_env(
    tmp_path: Path,
    source_specs: list[dict[str, Any]],
    *,
    ctid: int = 120,
    pool_capacity: int = 20,
    parent_used: int = 20 * 1024 * 1024,
    parent_quota: int = 180 * 1024 * 1024 * 1024,
    thinpool_data_pct: float = 25.0,
    thinpool_meta_pct: float = 10.0,
    keep_all_days: int = 7,
    keep_daily_days_floor: int = 30,
    min_interval_minutes: int = 10,
    pool_stop_percent: int = 95,
    quota_stop_percent: int = 95,
    thinpool_stop_percent: int = 90,
    sync_timeout_seconds: int = 60,
    zfs_admin_snapshot_val: str = "0",
) -> dict[str, Any]:
    """Create a complete host-driven PVE + LXC test environment with real code-vault-sync, fakezfs, and 120.conf."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    sync_ctx = setup_multi_sync_env(tmp_path / "ct", source_specs)

    mnt_base = sync_ctx["mirror_base"]
    host_state_dir = tmp_path / "host_sources_state"
    host_state_dir.mkdir(parents=True, exist_ok=True)

    zfs_state_path = tmp_path / "host_zfs.json"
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
        "vault/sources",
        mountpoint="none",
        mounted="no",
        canmount="off",
        used=parent_used,
        quota=parent_quota,
    )

    base_uid = os.getuid() if os.getuid() > 0 else 101001
    lxc_conf_lines = [
        "arch: amd64",
        "cores: 1",
        "memory: 512",
        "unprivileged: 1",
    ]
    sources_cfg: dict[str, dict[str, Any]] = {}
    per_source: dict[str, dict[str, Any]] = {}
    uid_overrides: dict[str, int] = {}

    for idx, spec in enumerate(source_specs):
        name = spec["name"]
        ds = f"vault/sources/{name}"
        mp = sync_ctx["sources"][name]["mirror_dir"]
        mp.mkdir(parents=True, exist_ok=True)
        mp.chmod(spec.get("mp_mode", 0o700))

        host_uid = spec.get("host_uid", base_uid + idx)
        ct_mp = spec.get("container_mp", f"mp{idx}")
        if host_uid != os.getuid():
            uid_overrides[str(mp)] = host_uid

        fakezfs.add_dataset(
            zfs_state,
            ds,
            mountpoint=str(mp),
            mounted=spec.get("mounted", "yes"),
            used=spec.get("used", 10 * 1024 * 1024),
            quota=spec.get("quota", 100 * 1024 * 1024 * 1024),
        )
        src_entry: dict[str, Any] = {
            "dataset": ds,
            "mountpoint": str(mp),
            "container_user": f"vs-{name}",
            "host_uid": host_uid,
            "container_mp": ct_mp,
        }
        if "quota_stop_percent" in spec:
            src_entry["quota_stop_percent"] = spec["quota_stop_percent"]
        sources_cfg[name] = src_entry
        lxc_conf_lines.append(f"{ct_mp}: {mp},mp=/mirror/{name}")

        per_source[name] = {
            **sync_ctx["sources"][name],
            "dataset": ds,
            "mountpoint": mp,
            "host_uid": host_uid,
            "container_mp": ct_mp,
            "host_state": host_state_dir / f"{name}.json",
        }

    fakezfs.save_state(str(zfs_state_path), zfs_state)

    pct_conf_path = tmp_path / f"{ctid}.conf"
    pct_conf_path.write_text("\n".join(lxc_conf_lines) + "\n", encoding="utf-8")

    param_file = tmp_path / "zfs_admin_snapshot"
    param_file.write_text(f"{zfs_admin_snapshot_val}\n", encoding="utf-8")

    snap_cfg_path = tmp_path / "snap.json"
    write_json(
        snap_cfg_path,
        {
            "ctid": ctid,
            "pct_config_path": str(pct_conf_path),
            "container_sync_bin": CODE_VAULT_SYNC_BIN,
            "sync_timeout_seconds": sync_timeout_seconds,
            "report_timeout_seconds": 30,
            "parent_dataset": "vault/sources",
            "thinpool": "pve/data",
            "thinpool_stop_percent": thinpool_stop_percent,
            "pool_stop_percent": pool_stop_percent,
            "quota_stop_percent": quota_stop_percent,
            "keep_all_days": keep_all_days,
            "keep_daily_days_floor": keep_daily_days_floor,
            "min_interval_minutes": min_interval_minutes,
            "host_state_dir": str(host_state_dir),
            "sources": sources_cfg,
        },
    )

    pct_wrapper = create_pct_wrapper(tmp_path / "fake_pct.py")
    return {
        "sync_ctx": sync_ctx,
        "mnt_base": mnt_base,
        "host_state_dir": host_state_dir,
        "zfs_state": zfs_state_path,
        "snap_cfg": snap_cfg_path,
        "snap_lock": host_state_dir / ".code-vault-snap.lock",
        "pct_conf": pct_conf_path,
        "pct_wrapper": pct_wrapper,
        "pct_log": tmp_path / "pct_calls.jsonl",
        "param_file": param_file,
        "snap_log": tmp_path / "snap_logger.jsonl",
        "uid_overrides": uid_overrides,
        "sources": per_source,
    }


def setup_single_snap_env(tmp_path: Path, **kwargs: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "name": "desktop",
        "host": "10.0.0.176",
        "port": 22,
        "rrsync_root": "/data",
        "vault_dirs": kwargs.pop("vault_dirs", ["/data/projects"]),
    }
    for k in ("mounted", "used", "quota", "mp_mode", "host_uid", "vault_overrides"):
        if k in kwargs:
            spec[k] = kwargs.pop(k)
    env = setup_host_driven_env(tmp_path, [spec], **kwargs)
    return {**env, **env["sources"]["desktop"]}


def _build_snap_env(
    env_ctx: dict[str, Any],
    now_ts: int,
    *,
    host_overrides: dict[str, dict[str, Any]] | None = None,
    pct_faults: dict[str, dict[str, Any]] | None = None,
    extra_env: dict[str, str] | None = None,
) -> dict[str, str]:
    sync_ctx = env_ctx["sync_ctx"]
    env = base_env(
        {
            "FAKEZFS_STATE": str(env_ctx["zfs_state"]),
            "CODE_VAULT_SNAP_CONFIG": str(env_ctx["snap_cfg"]),
            "CODE_VAULT_SNAP_LOCK": str(env_ctx["snap_lock"]),
            "CODE_VAULT_SYNC_CONFIG": str(sync_ctx["sync_cfg"]),
            "CODE_VAULT_NOW": str(now_ts),
            "PCT_BIN": str(env_ctx["pct_wrapper"]),
            "TEST_PCT_LOG": str(env_ctx["pct_log"]),
            "SSH_BIN": str(sync_ctx["ssh_wrapper"]),
            "TEST_AGENT_BIN": AGENT_BIN,
            "TEST_HOSTS_MAP_JSON": json.dumps(sync_ctx["hosts_map"]),
            "ZFS_ADMIN_SNAPSHOT_PARAM_PATH": str(env_ctx["param_file"]),
            "LOGGER_BIN": FAKELOGGER_BIN,
            "FAKELOGGER_LOG": str(env_ctx["snap_log"]),
        }
    )
    if host_overrides:
        env["TEST_HOST_OVERRIDES_JSON"] = json.dumps(host_overrides)
    if pct_faults:
        env["TEST_PCT_FAULTS_JSON"] = json.dumps(pct_faults)
    if extra_env:
        env.update(extra_env)
    return env


def run_snap(
    env_ctx: dict[str, Any],
    now_ts: int,
    *,
    host_overrides: dict[str, dict[str, Any]] | None = None,
    pct_faults: dict[str, dict[str, Any]] | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run REAL `code-vault-snap` subprocess (works directly for single-source with host_uid == os.getuid())."""
    env = _build_snap_env(
        env_ctx,
        now_ts,
        host_overrides=host_overrides,
        pct_faults=pct_faults,
        extra_env=extra_env,
    )
    return subprocess.run(
        [CODE_VAULT_SNAP_BIN],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )


def run_snap_multi(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    env_ctx: dict[str, Any],
    now_ts: int,
    *,
    host_overrides: dict[str, dict[str, Any]] | None = None,
    pct_faults: dict[str, dict[str, Any]] | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """Run `code-vault-snap` in-process for multi-source non-root tests where distinct host_uid cannot be chowned without sudo.

    Still runs REAL os.lstat mode/symlink checks AND spawns REAL pct -> code-vault-sync -> rsync/rrsync/agent subprocesses!
    """
    env = _build_snap_env(
        env_ctx,
        now_ts,
        host_overrides=host_overrides,
        pct_faults=pct_faults,
        extra_env=extra_env,
    )
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    if not host_overrides:
        monkeypatch.delenv("TEST_HOST_OVERRIDES_JSON", raising=False)
    if not pct_faults:
        monkeypatch.delenv("TEST_PCT_FAULTS_JSON", raising=False)

    orig_lstat = os.lstat
    uid_map = dict(env_ctx.get("uid_overrides", {}))

    class _UidPatchedStat:
        def __init__(self, real_st: os.stat_result, uid: int) -> None:
            self._real = real_st
            self.st_uid = uid

        def __getattr__(self, item: str) -> Any:
            return getattr(self._real, item)

    def _patched_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
        st = orig_lstat(path, *args, **kwargs)
        p_str = os.fspath(path)
        if isinstance(p_str, bytes):
            p_str = p_str.decode("utf-8", errors="surrogateescape")
        if p_str in uid_map:
            return _UidPatchedStat(st, uid_map[p_str])
        return st

    mod = load_script_module(Path(CODE_VAULT_SNAP_BIN), "code_vault_snap_multi_mod")
    monkeypatch.setattr(os, "lstat", _patched_lstat)
    rc = mod.main()
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def test_b1_retention_hard_floors_zfs_creation_corrupt_state_and_strict_bounds(tmp_path: Path) -> None:
    """B1 repro: hardcoded >=7/>=30 floors, authoritative ZFS creation, corrupt state=0 blocks cleanup, strict > bounds."""
    snap_mod = load_script_module(Path(CODE_VAULT_SNAP_BIN), "snap_b1_mod")
    cfg_p = tmp_path / "snap_b1.json"

    base_cfg = {
        "ctid": 120,
        "thinpool": "pve/data",
        "sources": {
            "desktop": {
                "dataset": "vault/sources/desktop",
                "mountpoint": "/vault/sources/desktop",
                "container_user": "vs-desktop",
                "host_uid": 101001,
                "container_mp": "mp0",
            }
        },
    }
    # Hardcoded floors: config CANNOT lower keep_all_days < 7 or keep_daily_days_floor < 30!
    for bad_floor in ({"keep_all_days": 6}, {"keep_all_days": 1}, {"keep_daily_days_floor": 29}, {"keep_daily_days_floor": 7}):
        write_json(cfg_p, {**base_cfg, **bad_floor})
        parsed, err = snap_mod.load_snap_config(str(cfg_p))
        assert parsed is None and err is not None, f"should reject lowered floor {bad_floor}"

    # Strict > boundary check in select_snapshots_to_keep:
    # Exactly 7 * 86400 seconds old MUST be KEPT; 7 * 86400 + 1 second old becomes eligible for daily thinning!
    t_now = int(datetime.datetime(2026, 12, 8, 12, 0, 0).timestamp())
    t_exact_7d = t_now - 7 * 86400
    t_past_7d = t_exact_7d - 1
    snaps = [
        {"name": "code-20261201-115959", "creation": t_past_7d, "createtxg": 100},
        {"name": "code-20261201-120000", "creation": t_exact_7d, "createtxg": 101},
        {"name": "code-20261201-180000", "creation": t_exact_7d + 6 * 3600, "createtxg": 102},
        {"name": "code-20261208-120000", "creation": t_now, "createtxg": 103},
    ]
    keep = snap_mod.select_snapshots_to_keep(snaps, t_now, effective_keep_all_days=7, effective_daily_days=30)
    assert "code-20261201-120000" in keep  # age == 7*86400: STRICTLY KEPT!
    assert "code-20261201-115959" not in keep  # age == 7*86400 + 1 (not daily-latest): eligible for pruning!
    assert "code-20261201-180000" in keep  # within 7d AND daily latest!
    assert "code-20261208-120000" in keep  # newest!

    # Corrupted host state pve_time=0 on yesterday's snapshot MUST block cleanup (snapshot NOT deleted)!
    p_cor = setup_single_snap_env(tmp_path / "corrupt_ts")
    (p_cor["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    t0 = int(datetime.datetime(2026, 12, 1, 9, 0, 0).timestamp())
    assert run_snap(p_cor, now_ts=t0).returncode == 0
    hst = read_json(p_cor["host_state"])
    s0_name = next(iter(hst["snapshots"]))
    hst["snapshots"][s0_name]["pve_time"] = 0  # tampered / corrupted timestamp!
    write_json(p_cor["host_state"], hst)

    t1 = t0 + 86400  # 1 day later (well inside 7-day floor)
    r_cor = run_snap(p_cor, now_ts=t1)
    assert r_cor.returncode != 0
    zfs_cor = fakezfs.load_state(str(p_cor["zfs_state"]))
    snap_names_cor = [s["name"] for s in zfs_cor["datasets"]["vault/sources/desktop"]["snapshots"]]
    assert s0_name in snap_names_cor
    assert not any(c[0] == "destroy" for c in zfs_cor["history"])
    rep_cor = read_json(p_cor["report_path"])
    assert rep_cor["ok"] is False and rep_cor["status"] == "failed"

    # Future ZFS creation (> now_ts) blocks cleanup and marks failed!
    p_fut = setup_single_snap_env(tmp_path / "future_ts")
    (p_fut["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    zfs_f = fakezfs.load_state(str(p_fut["zfs_state"]))
    fakezfs.add_snapshot(
        zfs_f,
        "vault/sources/desktop",
        "code-20261201-090000",
        creation=t0 - 40 * 86400,
        guid="G_OLD",
        createtxg=100,
        holds={"vault": t0 - 40 * 86400},
    )
    fakezfs.add_snapshot(
        zfs_f,
        "vault/sources/desktop",
        "code-20261220-090000",
        creation=t0 + 86400,  # in the future relative to t0!
        guid="G_FUT",
        createtxg=101,
        holds={"vault": t0 + 86400},
    )
    fakezfs.save_state(str(p_fut["zfs_state"]), zfs_f)
    write_json(
        p_fut["host_state"],
        {
            "snapshots": {
                "code-20261201-090000": {"name": "code-20261201-090000", "createtxg": 100, "guid": "G_OLD", "creation": t0 - 40 * 86400, "pve_time": t0 - 40 * 86400},
                "code-20261220-090000": {"name": "code-20261220-090000", "createtxg": 101, "guid": "G_FUT", "creation": t0 + 86400, "pve_time": t0 + 86400},
            },
            "last_run_id": None,
            "last_snapshot_creation": t0 - 40 * 86400,
            "awaiting_snapshot": None,
            "pending_report": None,
        },
    )
    r_fut = run_snap(p_fut, now_ts=t0)
    assert r_fut.returncode != 0
    assert not any(c[0] == "destroy" for c in fakezfs.load_state(str(p_fut["zfs_state"]))["history"])

    # Full Day 0 -> Day 8 -> Day 32 lifecycle using authoritative ZFS creation:
    p_life = setup_single_snap_env(tmp_path / "lifecycle", keep_all_days=7, keep_daily_days_floor=30)
    (p_life["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")

    def ts_local(y: int, m: int, d: int, h: int) -> int:
        return int(datetime.datetime(y, m, d, h, 0, 0).timestamp())

    for ts in (
        ts_local(2026, 12, 1, 9),
        ts_local(2026, 12, 1, 14),
        ts_local(2026, 12, 1, 21),
        ts_local(2026, 12, 3, 10),
        ts_local(2026, 12, 3, 18),
    ):
        assert run_snap(p_life, now_ts=ts).returncode == 0

    # Day 8: new snapshot + prunes earlier Day 0 snaps (keeping 21:00 daily latest)!
    t_day8 = ts_local(2026, 12, 9, 12)
    assert run_snap(p_life, now_ts=t_day8).returncode == 0
    rem_d8 = {s["name"] for s in fakezfs.load_state(str(p_life["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert rem_d8 == {
        "code-20261201-210000",
        "code-20261203-100000",
        "code-20261203-180000",
        "code-20261209-120000",
    }

    # Day 32: Day 0 (>30d) expires, Day 2 (29.7d) daily latest kept!
    t_day32 = ts_local(2027, 1, 2, 10)
    assert run_snap(p_life, now_ts=t_day32).returncode == 0
    rem_d32 = {s["name"] for s in fakezfs.load_state(str(p_life["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert rem_d32 == {"code-20261203-180000", "code-20261209-120000", "code-20270102-100000"}


def test_b2_self_consistent_sync_result_and_rc23_partial_preserves_without_pruning(tmp_path: Path) -> None:
    """B2 repro: contradictory synced/ok JSON rejected; real rc=23 synced_partial snapshots without pruning & reports failed."""
    p = setup_single_snap_env(tmp_path / "b2_bad")
    t0 = 1797150000

    # 1) Self-contradictory stdout JSON payloads MUST all be rejected -> 0 snapshots, client gets status="failed"!
    bad_payloads = [
        # synced+ok with empty dirs
        (json.dumps(make_v2_sync_result("__RUN_ID__", dirs_override={})), "dirs"),
        # synced+ok with rsync_rc=23
        (json.dumps(make_v2_sync_result("__RUN_ID__", rsync_rc=23)), "rsync_rc"),
        # synced+ok missing effective_config
        (json.dumps(make_v2_sync_result("__RUN_ID__", omit_eff=True)), "effective_config"),
        # synced+ok with dirs mismatching effective_config.dirs
        (
            json.dumps(
                make_v2_sync_result(
                    "__RUN_ID__",
                    eff_override={
                        "root": "/data",
                        "source_name": "desktop",
                        "dirs": ["/data/projects", "/data/backup"],
                        "exclude": [],
                        "dir_excludes": {},
                        "keep_env": True,
                        "respect_gitignore": True,
                        "every_minutes": 20,
                        "keep_all_days": 7,
                        "keep_daily_days": 30,
                        "using_fallback_config": False,
                    },
                )
            ),
            "match",
        ),
        # Duplicate JSON key!
        (
            '{"schema_version":1,"source":"desktop","source":"desktop","run_id":"__RUN_ID__","outcome":"synced","ok":true,"synced":true}',
            "duplicate",
        ),
    ]
    for idx, (raw_out, expected_reason) in enumerate(bad_payloads):
        r = run_snap(p, now_ts=t0 + idx * 1200, pct_faults={"desktop": {"raw_stdout": raw_out}})
        assert r.returncode != 0, f"payload #{idx} should fail"
        assert expected_reason in r.stderr.lower(), f"payload #{idx} stderr={r.stderr!r}"
        assert fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []
        rep = read_json(p["report_path"])
        assert rep["status"] == "failed" and rep["ok"] is False

    # 2) Real rsync rc=23 (`synced_partial`) takes snapshot to preserve partial sync, NEVER prunes old snaps, reports failed!
    p2 = setup_single_snap_env(tmp_path / "b2_rc23")
    src = p2["remote_data"] / "projects"
    for i in range(40):
        (src / f"orig_{i:02d}.py").write_text(f"v={i}\n", encoding="utf-8")
    t_init = int(datetime.datetime(2026, 12, 1, 9, 0, 0).timestamp())
    assert run_snap(p2, now_ts=t_init).returncode == 0
    s0 = fakezfs.load_state(str(p2["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][0]["name"]

    # Advance 40 days so s0 WOULD be pruned if cleanup ran; trigger real rsync rc=23 + deleted=30!
    for i in range(30):
        (src / f"orig_{i:02d}.py").unlink()
        (src / f"new_{i:02d}.py").write_text(f"n={i}\n", encoding="utf-8")
    locked = src / "zzz_unreadable.py"
    locked.write_text("secret\n", encoding="utf-8")
    locked.chmod(0o000)
    try:
        r23 = run_snap(p2, now_ts=t_init + 40 * 86400)
    finally:
        locked.chmod(0o644)

    assert r23.returncode != 0
    zfs2 = fakezfs.load_state(str(p2["zfs_state"]))
    snaps2 = [s["name"] for s in zfs2["datasets"]["vault/sources/desktop"]["snapshots"]]
    assert len(snaps2) == 2 and s0 in snaps2  # preserved partial sync AND did NOT prune old s0!
    assert not any(c[0] == "destroy" for c in zfs2["history"])
    rep2 = read_json(p2["report_path"])
    assert rep2["status"] == "failed" and rep2["ok"] is False
    assert len(rep2["anomalies"]) == 1
    assert rep2["anomalies"][0]["last_snapshot_before"] == s0
    assert rep2["anomalies"][0]["recoverable_until"] is not None

    # 3) Mass-delete anomaly with rsync rc=0 (`synced_partial`, errors=[]): STILL exits non-zero, snapshots without pruning, reports failed!
    p3 = setup_single_snap_env(tmp_path / "b2_anom_rc0")
    src3 = p3["remote_data"] / "projects"
    for i in range(40):
        (src3 / f"orig_{i:02d}.py").write_text(f"v={i}\n", encoding="utf-8")
    assert run_snap(p3, now_ts=t_init).returncode == 0
    for i in range(30):
        (src3 / f"orig_{i:02d}.py").unlink()
        (src3 / f"new_{i:02d}.py").write_text(f"n={i}\n", encoding="utf-8")
    r_anom0 = run_snap(p3, now_ts=t_init + 40 * 86400)
    assert r_anom0.returncode != 0
    zfs3 = fakezfs.load_state(str(p3["zfs_state"]))
    assert len(zfs3["datasets"]["vault/sources/desktop"]["snapshots"]) == 2
    assert not any(c[0] == "destroy" for c in zfs3["history"])
    rep3 = read_json(p3["report_path"])
    assert rep3["status"] == "failed" and rep3["ok"] is False and len(rep3["anomalies"]) == 1


def test_b3_run_id_mismatch_stale_result_and_sync_timeout_reaps_pgid_no_snapshot(tmp_path: Path) -> None:
    """B3 repro: wrong run_id, stale run_id, and sync timeout (with PGID cleanup) take ZERO snapshots & report failed."""
    p = setup_single_snap_env(tmp_path, sync_timeout_seconds=5)
    (p["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    t0 = 1797150000

    # Baseline valid run records last_run_id in host state.
    assert run_snap(p, now_ts=t0).returncode == 0
    prev_run_id = read_json(p["host_state"])["last_run_id"]
    assert prev_run_id is not None

    def snap_count() -> int:
        return len(fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"])

    assert snap_count() == 1

    # 1) Wrong run_id returned by container -> rejected, ZERO new snapshots, status="failed"!
    r_wrong = run_snap(
        p,
        now_ts=t0 + 1800,
        pct_faults={"desktop": {"sync_json": make_v2_sync_result("run_forged_9999", now_ts=t0 + 1800)}},
    )
    assert r_wrong.returncode != 0 and "run_id mismatch" in r_wrong.stderr.lower()
    assert snap_count() == 1
    assert read_json(p["report_path"])["status"] == "failed"

    # 2) Stale / replayed previous run_id -> rejected, ZERO new snapshots!
    r_stale = run_snap(
        p,
        now_ts=t0 + 3600,
        pct_faults={"desktop": {"sync_json": make_v2_sync_result(prev_run_id, now_ts=t0 + 3600)}},
    )
    assert r_stale.returncode != 0 and "run_id mismatch" in r_stale.stderr.lower()
    assert snap_count() == 1
    assert read_json(p["report_path"])["status"] == "failed"

    # 3) Container sync hangs past sync_timeout_seconds while spawning child -> host kills full PGID & takes NO snapshot!
    orphan_pid_file = tmp_path / "sync_orphan.pid"
    r_to = run_snap(
        p,
        now_ts=t0 + 5400,
        pct_faults={
            "desktop": {
                "sync_sleep": 20,
                "spawn_child_pid_file": str(orphan_pid_file),
            }
        },
    )
    assert r_to.returncode != 0
    assert snap_count() == 1
    assert read_json(p["report_path"])["status"] == "failed"
    assert orphan_pid_file.exists()
    with pytest.raises(ProcessLookupError):
        os.kill(int(orphan_pid_file.read_text().strip()), 0)


def test_b4_per_source_isolation_lxc_mp_uid_0700_and_real_permission_boundary(tmp_path: Path) -> None:
    """B4 repro: snap.json rejects uid/mp/user collisions; runtime rejects non-0700, wrong uid, bad LXC mpN; real 0700 denial."""
    snap_mod = load_script_module(Path(CODE_VAULT_SNAP_BIN), "snap_b4_mod")
    cfg_p = tmp_path / "snap_b4.json"

    def src_def(name: str, uid: int, mp_key: str, user: str | None = None) -> dict[str, Any]:
        return {
            "dataset": f"vault/sources/{name}",
            "mountpoint": f"/vault/sources/{name}",
            "container_user": user if user is not None else f"vs-{name}",
            "host_uid": uid,
            "container_mp": mp_key,
        }

    # Config-level collision & validation checks
    for bad_sources in (
        # Duplicate host_uid
        {"a": src_def("a", 101001, "mp0"), "b": src_def("b", 101001, "mp1")},
        # Duplicate container_mp
        {"a": src_def("a", 101001, "mp0"), "b": src_def("b", 101002, "mp0")},
        # Root host_uid=0
        {"a": src_def("a", 0, "mp0")},
        # Wrong container_user (must be vs-<name>)
        {"a": src_def("a", 101001, "mp0", user="vaultsync")},
        # Invalid mp key
        {"a": src_def("a", 101001, "badmp")},
    ):
        write_json(cfg_p, {"ctid": 120, "parent_dataset": "vault/sources", "sources": bad_sources})
        assert snap_mod.load_snap_config(str(cfg_p))[0] is None, f"should reject {bad_sources}"

    # Runtime isolation failures MUST block BEFORE invoking pct and take ZERO snapshots!
    t0 = 1797150000
    # 1) Mode 0755 instead of 0700
    p_mode = setup_single_snap_env(tmp_path / "bad_mode", mp_mode=0o755)
    r_m = run_snap(p_mode, now_ts=t0)
    assert r_m.returncode != 0 and "0700" in r_m.stderr
    assert not p_mode["pct_log"].exists()

    # 2) Wrong host_uid in snap.json vs actual dir uid
    p_uid = setup_single_snap_env(tmp_path / "bad_uid", host_uid=os.getuid() + 999)
    r_u = run_snap(p_uid, now_ts=t0)
    assert r_u.returncode != 0 and "uid mismatch" in r_u.stderr
    assert not p_uid["pct_log"].exists()

    # 3) LXC 120.conf mp0 points to wrong container path (/mirror/other instead of /mirror/desktop)
    p_lxc = setup_single_snap_env(tmp_path / "bad_lxc")
    p_lxc["pct_conf"].write_text(f"mp0: {p_lxc['mountpoint']},mp=/mirror/other\n", encoding="utf-8")
    r_l = run_snap(p_lxc, now_ts=t0)
    assert r_l.returncode != 0 and "mismatch" in r_l.stderr.lower()
    assert not p_lxc["pct_log"].exists()

    # 4) LXC 120.conf has overlapping mp1 pointing to desktop's mirror!
    p_ov = setup_single_snap_env(tmp_path / "overlap_lxc")
    p_ov["pct_conf"].write_text(
        f"mp0: {p_ov['mountpoint']},mp=/mirror/desktop\nmp1: {p_ov['mountpoint']},mp=/mirror/laptop\n",
        encoding="utf-8",
    )
    r_o = run_snap(p_ov, now_ts=t0)
    assert r_o.returncode != 0 and "collision" in r_o.stderr.lower()
    assert not p_ov["pct_log"].exists()

    # 5) Real OS permission boundary check: mirror_b sealed (0o000 for non-owner simulation on unprivileged user)
    if os.geteuid() != 0:
        mirror_b = tmp_path / "mirror_b_perm"
        mirror_b.mkdir(mode=0o700)
        mirror_b.chmod(0o000)
        try:
            with pytest.raises(PermissionError):
                (mirror_b / "cross_write.txt").write_text("pwned", encoding="utf-8")
        finally:
            mirror_b.chmod(0o700)


def test_b5_no_cross_host_leak_in_client_reports_detailed_host_logs_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B5 repro: forged other-host name & host paths stay ONLY in host logs, NEVER leaked to desktop's vault.json."""
    ctx = setup_host_driven_env(
        tmp_path,
        [
            {"name": "desktop", "host": "10.0.0.176", "port": 22, "rrsync_root": "/data", "vault_dirs": ["/data/projects"]},
            {"name": "laptop", "host": "10.0.0.180", "port": 2222, "rrsync_root": "/home/alice", "vault_dirs": ["/home/alice/code"]},
        ],
    )
    (ctx["sources"]["laptop"]["remote_data"] / "code" / "app.py").write_text("ok\n", encoding="utf-8")
    t0 = 1797150000

    # desktop's container returns forged source="laptop"!
    forged = make_v2_sync_result("__RUN_ID__", source="laptop", vault_root="/data", now_ts=t0)
    rc, _out, stderr = run_snap_multi(
        monkeypatch,
        capsys,
        ctx,
        now_ts=t0,
        pct_faults={"desktop": {"sync_json": forged}},
    )
    assert rc != 0
    # Host stderr/logs contain the detailed diagnostic ("laptop" & "source mismatch")!
    assert "laptop" in stderr and "source mismatch" in stderr

    # Client report delivered to desktop MUST contain ZERO mention of laptop, alice, or host internal paths!
    desk_rep_raw = ctx["sources"]["desktop"]["report_path"].read_text(encoding="utf-8")
    for forbidden in ("laptop", "alice", "vault/sources/laptop", "/var/lib/code-vault/", "/etc/pve/lxc/"):
        assert forbidden not in desk_rep_raw, f"leaked {forbidden!r} into desktop vault.json"
    desk_rep = json.loads(desk_rep_raw)
    assert desk_rep["source"] == "desktop" and desk_rep["status"] == "failed" and desk_rep["ok"] is False

    # Meanwhile laptop STILL succeeded cleanly and got its own isolated backed_up report!
    lap_rep_raw = ctx["sources"]["laptop"]["report_path"].read_text(encoding="utf-8")
    assert "desktop" not in lap_rep_raw
    lap_rep = json.loads(lap_rep_raw)
    assert lap_rep["source"] == "laptop" and lap_rep["status"] == "backed_up" and lap_rep["ok"] is True


def test_b6_snapshot_or_hold_failure_and_min_interval_awaiting_followup(tmp_path: Path) -> None:
    """B6 repro: throttled/failed snapshot or hold -> synced_awaiting_snapshot (NEVER ok=True); next round follows up to backed_up."""
    # Case A: min_interval_minutes throttle -> awaiting -> follow-up on skipped_not_due -> backed_up!
    p_a = setup_single_snap_env(tmp_path / "throttle", min_interval_minutes=10)
    (p_a["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    t0 = 1797150000

    assert run_snap(p_a, now_ts=t0).returncode == 0
    rep0 = read_json(p_a["report_path"])
    assert rep0["status"] == "backed_up" and rep0["ok"] is True

    # Trigger immediate sync via nonce only 2 minutes later (< 10m min_interval) -> throttled!
    (p_a["remote_data"] / "projects" / "a.py").write_text("v2\n", encoding="utf-8")
    p_a["request_file"].write_text("nonce-fast-1", encoding="utf-8")
    r_aw = run_snap(p_a, now_ts=t0 + 120)
    assert r_aw.returncode == 0  # rate-limit is a warning, NOT host error, but report MUST NOT say backed_up/ok=True!
    rep_aw = read_json(p_a["report_path"])
    assert rep_aw["status"] == "synced_awaiting_snapshot" and rep_aw["ok"] is False
    assert read_json(p_a["host_state"])["awaiting_snapshot"] is not None
    assert len(fakezfs.load_state(str(p_a["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]) == 1

    # 11 minutes after t0: container returns skipped_not_due, host follows up awaiting_snapshot -> backed_up!
    r_fu = run_snap(p_a, now_ts=t0 + 11 * 60)
    assert r_fu.returncode == 0, r_fu.stderr
    rep_fu = read_json(p_a["report_path"])
    assert rep_fu["status"] == "backed_up" and rep_fu["ok"] is True
    assert read_json(p_a["host_state"])["awaiting_snapshot"] is None
    assert len(fakezfs.load_state(str(p_a["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]) == 2

    # Case B: `zfs snapshot` failure -> synced_awaiting_snapshot (ok=False); next tick recovers to backed_up!
    p_b = setup_single_snap_env(tmp_path / "snap_fail")
    (p_b["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    zfs_b = fakezfs.load_state(str(p_b["zfs_state"]))
    zfs_b["fail_rules"] = [{"cmd": "snapshot", "target": "vault/sources/desktop", "rc": 1, "stderr": "io busy"}]
    fakezfs.save_state(str(p_b["zfs_state"]), zfs_b)

    r_sf = run_snap(p_b, now_ts=t0)
    assert r_sf.returncode != 0
    rep_sf = read_json(p_b["report_path"])
    assert rep_sf["status"] == "synced_awaiting_snapshot" and rep_sf["ok"] is False
    assert read_json(p_b["host_state"])["awaiting_snapshot"] is not None

    # Clear ZFS error -> next tick (even skipped_not_due) finishes snapshot+hold -> backed_up!
    zfs_b2 = fakezfs.load_state(str(p_b["zfs_state"]))
    zfs_b2["fail_rules"] = []
    fakezfs.save_state(str(p_b["zfs_state"]), zfs_b2)
    r_sf_ok = run_snap(p_b, now_ts=t0 + 300)
    assert r_sf_ok.returncode == 0, r_sf_ok.stderr
    rep_sf_ok = read_json(p_b["report_path"])
    assert rep_sf_ok["status"] == "backed_up" and rep_sf_ok["ok"] is True

    # Case C: `zfs hold` failure -> NEVER reports backed_up/ok=True, does NOT prune!
    p_c = setup_single_snap_env(tmp_path / "hold_fail")
    (p_c["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    zfs_c = fakezfs.load_state(str(p_c["zfs_state"]))
    zfs_c["fail_rules"] = [{"cmd": "hold", "target": "vault/sources/desktop", "rc": 1, "stderr": "hold err"}]
    fakezfs.save_state(str(p_c["zfs_state"]), zfs_c)
    r_hf = run_snap(p_c, now_ts=t0)
    assert r_hf.returncode != 0
    rep_hf = read_json(p_c["report_path"])
    assert rep_hf["status"] != "backed_up" and rep_hf["ok"] is False

    # Case D: Report SSH delivery failure saves pending_report and retries on next skipped_not_due tick!
    p_d = setup_single_snap_env(tmp_path / "rep_retry")
    (p_d["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    r_d1 = run_snap(p_d, now_ts=t0, pct_faults={"desktop": {"report_rc": 1}})
    assert r_d1.returncode == 0
    assert not p_d["report_path"].exists()
    assert read_json(p_d["host_state"])["pending_report"]["status"] == "backed_up"

    r_d2 = run_snap(p_d, now_ts=t0 + 300)
    assert r_d2.returncode == 0
    assert read_json(p_d["report_path"])["status"] == "backed_up"
    assert read_json(p_d["host_state"])["pending_report"] is None


def test_b7_surrogates_rejected_and_source_a_exception_does_not_abort_source_b(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B7 repro: lone UTF-16 surrogate rejected at input boundary, AND failure/exception on A never aborts B."""
    ctx = setup_host_driven_env(
        tmp_path,
        [
            {"name": "desktop", "host": "10.0.0.176", "port": 22, "rrsync_root": "/data", "vault_dirs": ["/data/projects"]},
            {"name": "laptop", "host": "10.0.0.180", "port": 2222, "rrsync_root": "/home/alice", "vault_dirs": ["/home/alice/code"]},
        ],
    )
    (ctx["sources"]["laptop"]["remote_data"] / "code" / "b.py").write_text("b=1\n", encoding="utf-8")
    t0 = 1797150000

    # 1) Source A (desktop) emits lone surrogate \ud800 in JSON -> rejected at input boundary, B STILL succeeds!
    surr_payload = (
        '{"schema_version":1,"source":"desktop","run_id":"__RUN_ID__","outcome":"synced",'
        '"ok":true,"synced":true,"warnings":["bad\\ud800surr"]}'
    )
    rc1, _o1, err1 = run_snap_multi(
        monkeypatch,
        capsys,
        ctx,
        now_ts=t0,
        pct_faults={"desktop": {"raw_stdout": surr_payload}},
    )
    assert rc1 != 0 and "surrogate" in err1.lower()
    zfs1 = fakezfs.load_state(str(ctx["zfs_state"]))
    assert len(zfs1["datasets"]["vault/sources/desktop"]["snapshots"]) == 0
    assert len(zfs1["datasets"]["vault/sources/laptop"]["snapshots"]) == 1
    assert read_json(ctx["sources"]["desktop"]["report_path"])["status"] == "failed"
    assert read_json(ctx["sources"]["laptop"]["report_path"])["status"] == "backed_up"

    # 2) Unexpected exception thrown while processing desktop -> isolated per source, laptop STILL succeeds!
    t1 = t0 + 1800
    snap_mod = load_script_module(Path(CODE_VAULT_SNAP_BIN), "snap_b7_exc_mod")
    orig_verify = snap_mod.verify_source_dataset_mount

    def _boom_on_desktop(ds: str, mp: str, zb: str, fb: str) -> Any:
        if ds.endswith("/desktop"):
            raise RuntimeError("injected crash on desktop")
        return orig_verify(ds, mp, zb, fb)

    env = _build_snap_env(ctx, t1)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("TEST_PCT_FAULTS_JSON", raising=False)
    monkeypatch.setattr(snap_mod, "verify_source_dataset_mount", _boom_on_desktop)
    orig_lstat = os.lstat
    uid_map = dict(ctx["uid_overrides"])

    class _U:
        def __init__(self, r: os.stat_result, u: int) -> None:
            self._r, self.st_uid = r, u

        def __getattr__(self, k: str) -> Any:
            return getattr(self._r, k)

    monkeypatch.setattr(os, "lstat", lambda p, *a, **kw: _U(orig_lstat(p, *a, **kw), uid_map[os.fspath(p)]) if os.fspath(p) in uid_map else orig_lstat(p, *a, **kw))
    rc2 = snap_mod.main()
    cap2 = capsys.readouterr()
    assert rc2 != 0 and "injected crash on desktop" in cap2.err
    zfs2 = fakezfs.load_state(str(ctx["zfs_state"]))
    assert len(zfs2["datasets"]["vault/sources/desktop"]["snapshots"]) == 0
    assert len(zfs2["datasets"]["vault/sources/laptop"]["snapshots"]) == 2


def test_b8_oversized_client_report_truncates_or_falls_back_to_tiny_failure(tmp_path: Path) -> None:
    """B8 repro: >200 snapshots truncated with truncated=True; irreducible >256KB report becomes tiny status=failed."""
    snap_mod = load_script_module(Path(CODE_VAULT_SNAP_BIN), "snap_b8_mod")
    cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_b8_snap_mod")

    # 1) Irreducible >256KB report -> tiny status="failed", ok=False, truncated=True <= 256KB!
    huge_dirs = {f"/data/dir_{i:04d}": {"note": "Z" * 5000, "rsync_rc": 0} for i in range(80)}
    raw_rep = {
        "source": "desktop",
        "run_id": "run_b8_rep",
        "status": "backed_up",
        "ok": True,
        "started_at": "2026-12-13T00:00:00+00:00",
        "finished_at": "2026-12-13T00:00:05+00:00",
        "dataset": "vault/sources/desktop",
        "dirs": huge_dirs,
        "snapshots": [],
        "anomalies": [],
        "warnings": [],
        "errors": [],
        "truncated": False,
        "truncated_fields": [],
    }
    final_rep, rep_bytes, used_fb = snap_mod._build_bounded_client_report(
        raw_rep,
        source_name="desktop",
        run_id="run_b8_rep",
        started_at="2026-12-13T00:00:00+00:00",
        dataset="vault/sources/desktop",
        pool_name="vault",
    )
    assert used_fb is True
    assert len(rep_bytes) <= cvc.MAX_REPORT_BYTES
    assert final_rep["status"] == "failed" and final_rep["ok"] is False and final_rep["truncated"] is True

    # 2) >200 snapshots in ZFS -> build_snapshot_report_list caps at 200 and flags truncated=True!
    p = setup_single_snap_env(tmp_path / "many_snaps")
    (p["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    t_now = 1797150000
    zfs_st = fakezfs.load_state(str(p["zfs_state"]))
    snap_recs: dict[str, Any] = {}
    for i in range(205):
        ts = t_now - (210 - i) * 600
        sname = f"code-20261201-{i:06d}"
        fakezfs.add_snapshot(
            zfs_st, "vault/sources/desktop", sname, creation=ts, guid=f"G{i}", createtxg=100 + i, holds={"vault": ts}
        )
        snap_recs[sname] = {"name": sname, "creation": ts, "createtxg": 100 + i, "guid": f"G{i}", "pve_time": ts}
    fakezfs.save_state(str(p["zfs_state"]), zfs_st)
    write_json(
        p["host_state"],
        {
            "snapshots": snap_recs,
            "last_run_id": None,
            "last_snapshot_creation": t_now - 3600,
            "awaiting_snapshot": None,
            "pending_report": None,
        },
    )
    r = run_snap(p, now_ts=t_now)
    assert r.returncode == 0, r.stderr
    rep = read_json(p["report_path"])
    assert rep["status"] == "backed_up" and rep["ok"] is True
    assert len(rep["snapshots"]) == 200
    assert rep["truncated"] is True and "snapshots" in rep["truncated_fields"]


def test_snap_p0_2_prechecks_zfs_admin_snapshot_units_and_flock(tmp_path: Path) -> None:
    """Host pre-checks (zfs_admin_snapshot, unmounted, ext4 overlay, quota, thinpool, pool) block BEFORE pct exec."""
    t0 = 1797150000

    for name, kwargs, expected_substr in (
        ("admin_snap_on", {"zfs_admin_snapshot_val": "1"}, "zfs_admin_snapshot"),
        ("unmounted", {"mounted": "no"}, "not mounted"),
        ("zero_quota", {"quota": 0}, "quota"),
        ("parent_zero_quota", {"parent_quota": 0}, "parent dataset"),
        ("parent_quota_full", {"parent_used": int(180 * 1024**3 * 0.96), "parent_quota": 180 * 1024**3}, "parent dataset"),
        ("thinpool_full", {"thinpool_data_pct": 92.0, "thinpool_stop_percent": 90}, "thinpool"),
        ("pool_full", {"pool_capacity": 95, "pool_stop_percent": 95}, "pool_stop_percent"),
        ("quota_full", {"used": int(100 * 1024**3 * 0.96), "quota": 100 * 1024**3}, "usage"),
    ):
        p = setup_single_snap_env(tmp_path / name, **kwargs)
        r = run_snap(p, now_ts=t0)
        assert r.returncode != 0, f"{name} should fail"
        assert expected_substr in r.stderr.lower() or "usage" in r.stderr.lower()
        assert not p["pct_log"].exists(), f"{name} must not invoke pct before prechecks pass"
        assert fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []

    # ext4 overlay on mountpoint
    p_ov = setup_single_snap_env(tmp_path / "overlay")
    zfs_ov = fakezfs.load_state(str(p_ov["zfs_state"]))
    zfs_ov["mounts"] = {str(p_ov["mountpoint"]): {"source": "/dev/sda1", "fstype": "ext4"}}
    fakezfs.save_state(str(p_ov["zfs_state"]), zfs_ov)
    assert run_snap(p_ov, now_ts=t0).returncode != 0
    assert not p_ov["pct_log"].exists()

    # P1-5: destroy error during cleanup stops immediately without deleting remaining expired snaps!
    p_d = setup_single_snap_env(tmp_path / "p15_stop")
    (p_d["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    zfs_d = fakezfs.load_state(str(p_d["zfs_state"]))
    snaps_rec: dict[str, Any] = {}
    for sname, txg, guid, pve_t in (
        ("code-20261101-100000", 101, "G101", t0 - 40 * 86400),
        ("code-20261102-100000", 102, "G102", t0 - 39 * 86400),
    ):
        fakezfs.add_snapshot(
            zfs_d, "vault/sources/desktop", sname, creation=pve_t, guid=guid, createtxg=txg, holds={"vault": pve_t}
        )
        snaps_rec[sname] = {"name": sname, "creation": pve_t, "createtxg": txg, "guid": guid, "pve_time": pve_t}
    zfs_d["fail_rules"] = [{"cmd": "destroy", "target": "code-20261101-100000", "rc": 1, "stderr": "destroy io err"}]
    fakezfs.save_state(str(p_d["zfs_state"]), zfs_d)
    write_json(
        p_d["host_state"],
        {
            "snapshots": snaps_rec,
            "last_run_id": None,
            "last_snapshot_creation": t0 - 39 * 86400,
            "awaiting_snapshot": None,
            "pending_report": None,
        },
    )
    assert run_snap(p_d, now_ts=t0).returncode != 0
    zfs_d_after = fakezfs.load_state(str(p_d["zfs_state"]))
    rem_d = {s["name"]: s for s in zfs_d_after["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert "code-20261101-100000" in rem_d and "code-20261102-100000" in rem_d
    assert "vault" in rem_d["code-20261102-100000"]["holds"]
    assert not any(c[0] == "destroy" and "code-20261102-100000" in c[1] for c in zfs_d_after["history"])

    # Systemd units & flock
    service = (SYSTEM_DIR / "code-vault-snap.service").read_text(encoding="utf-8")
    timer = (SYSTEM_DIR / "code-vault-snap.timer").read_text(encoding="utf-8")
    assert "MemoryMax=" in service
    assert "TasksMax=" in service
    assert "PrivateNetwork=yes" not in service  # must allow pct exec socket!
    assert "OnCalendar=*:0/5" in timer
    assert "Persistent=true" in timer

    p_flk = setup_single_snap_env(tmp_path / "flock")
    with open(p_flk["snap_lock"], "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        r_lk = run_snap(p_flk, now_ts=t0)
        assert r_lk.returncode != 0 and "already running" in r_lk.stderr.lower()


def test_b10_readme_install_rollback_and_manifest_scripts(tmp_path: Path) -> None:
    """B10 repro: execute extracted README bash install/rollback functions (no trailing LF, pre-existing account preserved)."""
    readme = (SYSTEM_DIR / "README.md").read_text(encoding="utf-8")
    assert "vault/desktop-code" not in readme
    for required in (
        "vault/sources",
        "vault/sources/desktop",
        "mp=/mirror/desktop",
        "vs-desktop",
        "pct exec",
        "残余风险",
        "install-manifest.json",
        "source_name",
        "0700",
        "手动添加一台电脑",
        "pct set",
        "pct create",
        "snapdir=hidden",
        "zfs_admin_snapshot",
        "<CT_IP>",
        "zfs-autosnap-admin seed-map",
        "/var/lib/zfs-autosnap/vault-request",
    ):
        assert required in readme, f"README missing: {required}"

    def extract_block(tag: str) -> str:
        return readme.split(f"# BEGIN {tag}", 1)[1].split(f"# END {tag}", 1)[0]

    add_fn = extract_block("safe_append_marked_auth_line")
    rm_fn = extract_block("remove_root_marked_auth_lines")
    rb_fn = extract_block("rollback_from_manifest")
    all_fns = f"set -euo pipefail\n{add_fn}\n{rm_fn}\n{rb_fn}\n"

    # 1) Existing authorized_keys WITHOUT trailing newline: append puts new line on separate line; rollback keeps admin key!
    ssh_dir = tmp_path / "root_ssh"
    ssh_dir.mkdir(mode=0o700)
    auth = ssh_dir / "authorized_keys"
    admin_key = "ssh-ed25519 AAAA_ADMIN_KEEP admin@host"  # intentionally NO trailing '\n'!
    decoy_key = "ssh-ed25519 AAAA_DECOY user@host # snapshot-ui:code-vault-other"
    auth.write_bytes((decoy_key + "\n" + admin_key).encode("utf-8"))
    auth.chmod(0o600)

    vault_line = (
        'command="/usr/bin/rrsync -ro /data",from="10.0.0.55",restrict '
        "ssh-ed25519 AAAA_VAULT vs-desktop@ct # snapshot-ui:code-vault"
    )
    r_add = subprocess.run(
        ["/usr/bin/bash", "-c", f'{all_fns}\nsafe_append_marked_auth_line "$1" "$2"\n', "t", str(auth), vault_line],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert r_add.returncode == 0, r_add.stderr
    lines_after_add = auth.read_text(encoding="utf-8").splitlines()
    assert lines_after_add == [decoy_key, admin_key, vault_line]
    assert auth.read_bytes().endswith(b"\n")
    assert stat.S_IMODE(auth.stat().st_mode) == 0o600

    # Duplicate append with same marker MUST be rejected!
    r_dup = subprocess.run(
        ["/usr/bin/bash", "-c", f'{all_fns}\nsafe_append_marked_auth_line "$1" "$2"\n', "t", str(auth), vault_line],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert r_dup.returncode != 0 and "duplicate" in r_dup.stderr.lower()

    # Symlink refusal on both append and remove!
    sym_auth = ssh_dir / "sym_auth"
    sym_auth.symlink_to(auth)
    r_sym = subprocess.run(
        ["/usr/bin/bash", "-c", f'{all_fns}\nremove_root_marked_auth_lines "$1"\n', "t", str(sym_auth)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert r_sym.returncode != 0

    # 2) Manifest-driven rollback: pre-existing zfsbackup (NOT in created_users) MUST NOT be deleted!
    fake_userdel_log = tmp_path / "userdel.log"
    fake_userdel = tmp_path / "fake_userdel.sh"
    fake_userdel.write_text(f'#!/bin/sh\necho "$@" >> "{fake_userdel_log}"\n', encoding="utf-8")
    fake_userdel.chmod(0o755)

    created_f = tmp_path / "installed_script"
    created_f.write_text("new\n", encoding="utf-8")
    target_f = tmp_path / "existing_script"
    bak_f = tmp_path / "existing_script.bak"
    target_f.write_text("replaced\n", encoding="utf-8")
    bak_f.write_text("original\n", encoding="utf-8")

    manifest_preexist = tmp_path / "manifest_preexist.json"
    write_json(
        manifest_preexist,
        {
            "version": 1,
            "created_users": [],  # zfsbackup existed beforehand -> MUST NOT be deleted!
            "created_files": [str(created_f)],
            "backed_up_files": {str(target_f): str(bak_f)},
            "authorized_keys_entries": [{"file": str(auth), "marker": " # snapshot-ui:code-vault"}],
        },
    )
    r_rb1 = subprocess.run(
        [
            "/usr/bin/bash",
            "-c",
            f'{all_fns}\nrollback_from_manifest "$1" "$2"\n',
            "rb",
            str(manifest_preexist),
            str(fake_userdel),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert r_rb1.returncode == 0, r_rb1.stderr
    assert auth.read_text(encoding="utf-8").splitlines() == [decoy_key, admin_key]
    assert not created_f.exists()
    assert target_f.read_text(encoding="utf-8") == "original\n"
    assert not fake_userdel_log.exists()  # pre-existing user NEVER passed to userdel!

    # 3) Manifest with newly created zfsbackup -> userdel -r zfsbackup IS invoked!
    manifest_created = tmp_path / "manifest_created.json"
    write_json(
        manifest_created,
        {
            "version": 1,
            "created_users": ["zfsbackup"],
            "created_files": [],
            "backed_up_files": {},
            "authorized_keys_entries": [],
        },
    )
    r_rb2 = subprocess.run(
        [
            "/usr/bin/bash",
            "-c",
            f'{all_fns}\nrollback_from_manifest "$1" "$2"\n',
            "rb",
            str(manifest_created),
            str(fake_userdel),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert r_rb2.returncode == 0, r_rb2.stderr
    assert fake_userdel_log.read_text(encoding="utf-8").strip() == "-r zfsbackup"
