"""Tests for system/code-vault-snap (Round 9 host-driven sequential PVE orchestrator, vault-contract-r9.md)."""

from __future__ import annotations

import datetime
import fcntl
import hashlib
import json
import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest

import fakezfs
from conftest import (
    ADMIN_BIN,
    AGENT_BIN,
    CODE_VAULT_COMMON_PATH,
    CODE_VAULT_SNAP_BIN,
    CODE_VAULT_SYNC_BIN,
    FAKEFINDMNT_BIN,
    FAKELOGGER_BIN,
    FAKEZFS_BIN,
    SYNC_TEST_SHIM_BIN,
    SYSTEM_DIR,
    base_env,
    load_script_module,
    read_json,
    write_json,
)
from test_vault_sync import setup_multi_sync_env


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
    dir_error: str | None = None,
    unreachable: dict[str, Any] | None = None,
    anomalies: list[dict[str, Any]] | None = None,
    warnings: list[str] | None = None,
    errors: list[str] | None = None,
    keep_all_days: int | None = 7,
    keep_daily_days: int | None = 30,
    dirs_override: dict[str, Any] | None = None,
    eff_source_name: str | None = None,
    eff_override: dict[str, Any] | None = None,
    omit_eff: bool = False,
    truncated: bool = False,
    truncated_fields: list[str] | None = None,
) -> dict[str, Any]:
    """Build a schema_version=1 sync-result JSON object matching Round 9 code-vault-sync stdout."""
    ts_iso = datetime.datetime.fromtimestamp(int(now_ts), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    vdir = vault_dir or f"{vault_root}/projects"
    if synced is None:
        synced = outcome in ("synced", "partial")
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
            "source_name": eff_source_name if eff_source_name is not None else source,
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
        entry: dict[str, Any] = {
            "files": 10,
            "deleted_files": 0,
            "files_transferred": 1,
            "bytes_transferred": 100,
            "bytes_received": 120,
            "rsync_rc": rsync_rc,
        }
        if dir_error is not None:
            entry["error"] = dir_error
        dirs_map = {vdir: entry}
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
        "truncated": truncated,
        "truncated_fields": list(truncated_fields or []),
    }


def create_pct_wrapper(wrapper_path: Path) -> Path:
    """Mock `pct exec <ctid> -- env -i PATH=... LANG=C.UTF-8 runuser -u vs-<name> -- <sync_bin> <sync|report> ...`.

    Validates exact fixed-env invocation structure, logs calls, supports fault injection (including nested `setsid`
    grandchild processes registered in scoped procfs with cgroup v2!), and otherwise execs `tests/sync_test_shim.py`.
    """
    script = """#!/usr/bin/python3
import json, os, subprocess, sys, time

args = sys.argv[1:]
expected_fixed = [
    "env",
    "-i",
    "PATH=/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG=C.UTF-8",
    "runuser",
    "-u",
]
if (
    len(args) < 17
    or args[0] != "exec"
    or args[2] != "--"
    or args[3:9] != expected_fixed
    or args[10] != "--"
):
    print(f"fake-pct: invalid invocation: {args!r}", file=sys.stderr)
    sys.exit(90)

ctid = args[1]
ct_user = args[9]
sync_bin = args[11]
subcmd = args[12]
sub_args = args[13:]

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
        pid_file = fault.get("spawn_setsid_pid_file")
        if pid_file:
            # Spawn a REAL nested grandchild in a brand-new session (`setsid`) so outer PGID kill leaves it alive!
            child = subprocess.Popen(
                ["/usr/bin/python3", "-c", "import time; time.sleep(60)"],
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            with open(pid_file, "w", encoding="utf-8") as pfh:
                pfh.write(str(child.pid))
            proc_root = os.environ.get("CODE_VAULT_PROC_ROOT")
            if proc_root and os.path.isdir(proc_root):
                pdir = os.path.join(proc_root, str(child.pid))
                os.makedirs(pdir, exist_ok=True)
                status_link = os.path.join(pdir, "status")
                try:
                    os.symlink(f"/proc/{child.pid}/status", status_link)
                except FileExistsError:
                    pass
                cg_val = fault.get("setsid_cgroup", f"/lxc/{ctid}/ns/sync")
                with open(os.path.join(pdir, "cgroup"), "w", encoding="utf-8") as cfh:
                    cfh.write(f"0::{cg_val}\\n")
        time.sleep(float(fault["sync_sleep"]))
        sys.exit(0)
    if fault.get("write_run_marker") and src_name and run_id:
        mbase = os.environ.get("TEST_CT_MIRROR_BASE", "")
        if mbase:
            mdir = os.path.join(mbase, src_name)
            os.makedirs(mdir, exist_ok=True)
            with open(os.path.join(mdir, ".code-vault-run"), "w", encoding="utf-8") as mfh:
                mfh.write(f"{run_id}\\n")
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
        sys.exit(int(fault.get("sync_rc", 0)))

if subcmd == "report":
    if fault.get("report_rc"):
        _ = sys.stdin.buffer.read()
        print(fault.get("report_stderr", "injected report error"), file=sys.stderr)
        sys.exit(int(fault["report_rc"]))

env = dict(os.environ)
shim_bin = os.environ.get("TEST_SYNC_SHIM_BIN")
if subcmd == "sync" and shim_bin:
    if os.environ.get("TEST_CT_MIRROR_BASE"):
        env["TEST_MIRROR_BASE_DIR"] = os.environ["TEST_CT_MIRROR_BASE"]
    env["TEST_CODE_VAULT_SYNC_PATH"] = sync_bin
    proc = subprocess.run([shim_bin, subcmd, *sub_args], env=env, check=False)
else:
    proc = subprocess.run([sync_bin, subcmd, *sub_args], env=env, check=False)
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
    """Create a complete Round 9 host-driven PVE + LXC test environment with real code-vault-sync, fakezfs, 120.conf, subuid/passwd, and scoped procfs."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    sync_ctx = setup_multi_sync_env(tmp_path / "ct", source_specs)

    mnt_base = sync_ctx["mirror_base"]
    host_state_dir = tmp_path / "host_sources_state"
    scoped_proc = tmp_path / "scoped_proc"
    host_state_dir.mkdir(parents=True, exist_ok=True)
    scoped_proc.mkdir(parents=True, exist_ok=True)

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
    # Test subuid covers [base_uid, base_uid + 100) as non-root container UIDs (host_start = base_uid - 1 >= 0).
    subuid_file = tmp_path / "subuid"
    subuid_file.write_text(f"root:{max(0, base_uid - 1)}:200\n", encoding="utf-8")
    passwd_file = tmp_path / "passwd"
    passwd_file.write_text("root:x:0:0:root:/root:/bin/bash\n", encoding="utf-8")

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

    boot_id_file = tmp_path / "boot_id"
    boot_id_file.write_text("11111111-2222-3333-4444-555555555555\n", encoding="utf-8")
    timedatectl_bin = tmp_path / "faketimedatectl.sh"
    timedatectl_bin.write_text(
        "#!/bin/sh\n"
        "rc=\"${FAKE_NTP_RC:-0}\"\n"
        "if [ \"$rc\" -ne 0 ]; then\n"
        "  echo \"${FAKE_NTP_STDERR:-timedatectl error}\" >&2\n"
        "  exit \"$rc\"\n"
        "fi\n"
        "printf '%s\\n' \"${FAKE_NTP_SYNC:-yes}\"\n",
        encoding="utf-8",
    )
    timedatectl_bin.chmod(0o755)

    pct_wrapper = create_pct_wrapper(tmp_path / "fake_pct.py")
    return {
        "sync_ctx": sync_ctx,
        "mnt_base": mnt_base,
        "host_state_dir": host_state_dir,
        "scoped_proc": scoped_proc,
        "subuid_file": subuid_file,
        "passwd_file": passwd_file,
        "boot_id_file": boot_id_file,
        "timedatectl_bin": timedatectl_bin,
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
            "TEST_CT_MIRROR_BASE": str(sync_ctx["mirror_base"]),
            "TEST_SYNC_SHIM_BIN": SYNC_TEST_SHIM_BIN,
            "CODE_VAULT_NOW": str(now_ts),
            "CODE_VAULT_BOOTTIME": str(max(1, now_ts - 1700000000)),
            "CODE_VAULT_BOOT_ID_PATH": str(env_ctx["boot_id_file"]),
            "TIMEDATECTL_BIN": str(env_ctx["timedatectl_bin"]),
            "PCT_BIN": str(env_ctx["pct_wrapper"]),
            "TEST_PCT_LOG": str(env_ctx["pct_log"]),
            "SSH_BIN": str(sync_ctx["ssh_wrapper"]),
            "TEST_AGENT_BIN": AGENT_BIN,
            "TEST_HOSTS_MAP_JSON": json.dumps(sync_ctx["hosts_map"]),
            "ZFS_ADMIN_SNAPSHOT_PARAM_PATH": str(env_ctx["param_file"]),
            "HOST_SUBUID_PATH": str(env_ctx["subuid_file"]),
            "HOST_PASSWD_PATH": str(env_ctx["passwd_file"]),
            "CODE_VAULT_PROC_ROOT": str(env_ctx["scoped_proc"]),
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
    argv: list[str] | None = None,
    host_overrides: dict[str, dict[str, Any]] | None = None,
    pct_faults: dict[str, dict[str, Any]] | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = _build_snap_env(
        env_ctx, now_ts, host_overrides=host_overrides, pct_faults=pct_faults, extra_env=extra_env
    )
    return subprocess.run(
        [CODE_VAULT_SNAP_BIN, *(argv or [])],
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
    argv: list[str] | None = None,
    host_overrides: dict[str, dict[str, Any]] | None = None,
    pct_faults: dict[str, dict[str, Any]] | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    env = _build_snap_env(
        env_ctx, now_ts, host_overrides=host_overrides, pct_faults=pct_faults, extra_env=extra_env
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

    mod = load_script_module(Path(CODE_VAULT_SNAP_BIN), "code_vault_snap_multi_r9")
    monkeypatch.setattr(os, "lstat", _patched_lstat)
    rc = mod.main(argv if argv is not None else [])
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def test_r9_item1_pct_nonzero_rc42_all_fail_partial_and_missing_stats(tmp_path: Path) -> None:
    """Review-snap6 #1 counterexamples (Ruling #4): pct rc=42, sole dir rc=255 partial, missing stats -> ALL failed!"""
    cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_item1_r9")
    p = setup_single_snap_env(tmp_path / "strict_fail")
    t0 = 1797150000

    # Counterexample 1: pct exits 42 even though stdout is a 100% valid `synced` JSON -> MUST be failed, 0 snaps!
    r42 = run_snap(
        p,
        now_ts=t0,
        pct_faults={"desktop": {"sync_json": make_v2_sync_result("__RUN_ID__", now_ts=t0), "sync_rc": 42}},
    )
    assert r42.returncode != 0 and "rc=42" in r42.stderr
    assert fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []
    rep42 = read_json(p["report_path"])
    assert cvc.validate_vault_report(rep42, expected_source="desktop")[1] is None
    assert rep42["status"] == "failed" and rep42["ok"] is False

    # Counterexample 2: sole directory has rsync_rc=255 while claiming outcome="partial" -> MUST be rejected & failed!
    sole255 = make_v2_sync_result(
        "__RUN_ID__",
        outcome="partial",
        rsync_rc=255,
        dir_error="ssh failed rc=255",
        errors=["ssh failed rc=255"],
        now_ts=t0 + 1200,
    )
    r255 = run_snap(p, now_ts=t0 + 1200, pct_faults={"desktop": {"sync_json": sole255, "sync_rc": 0}})
    assert r255.returncode != 0 and "at least one dir" in r255.stderr.lower()
    assert fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []
    assert read_json(p["report_path"])["status"] == "failed"

    # Counterexample 3: missing required stat fields (only {"rsync_rc": 0}) -> MUST be rejected & failed!
    missing_stats = make_v2_sync_result(
        "__RUN_ID__",
        outcome="synced",
        dirs_override={"/data/projects": {"rsync_rc": 0}},
        now_ts=t0 + 2400,
    )
    rms = run_snap(p, now_ts=t0 + 2400, pct_faults={"desktop": {"sync_json": missing_stats, "sync_rc": 0}})
    assert rms.returncode != 0 and "missing required stat field" in rms.stderr.lower()
    assert fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []
    assert read_json(p["report_path"])["status"] == "failed"

    # Positive check: real 2-dir partial (dir 1 rc=0, dir 2 rc=23) -> snapshot codevault:complete=0, status="partial", ok=False, last_success=None!
    p2 = setup_single_snap_env(tmp_path / "real_partial", vault_dirs=["/data/projects", "/data/backup"])
    (p2["remote_data"] / "projects" / "ok.py").write_text("ok=1\n", encoding="utf-8")
    (p2["remote_data"] / "backup" / "ok2.py").write_text("ok=2\n", encoding="utf-8")
    locked = p2["remote_data"] / "backup" / "locked.py"
    locked.write_text("no\n", encoding="utf-8")
    locked.chmod(0o000)
    try:
        rp = run_snap(p2, now_ts=t0)
    finally:
        locked.chmod(0o644)
    assert rp.returncode != 0
    snaps_p2 = fakezfs.load_state(str(p2["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    assert len(snaps_p2) == 1
    assert snaps_p2[0]["properties"]["codevault:complete"] == "0"
    rep_p2 = read_json(p2["report_path"])
    assert cvc.validate_vault_report(rep_p2, expected_source="desktop")[1] is None
    assert rep_p2["status"] == "partial" and rep_p2["ok"] is False
    assert rep_p2["last_success"] is None and rep_p2["last_snapshot"] is not None
    assert rep_p2["snapshots"][0]["complete"] is False


def test_r9_item2_nested_setsid_writer_killed_via_proc_and_uid_range_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Review-snap6 #2 counterexample (Ruling #3): nested setsid grandchild killed via /proc scan; stuck writer -> failed; UID range/passwd checks."""
    p = setup_single_snap_env(tmp_path / "setsid_kill", sync_timeout_seconds=5)
    t0 = 1797150000
    setsid_pid_file = tmp_path / "nested_setsid.pid"

    # 1) Real grandchild in NEW session (`setsid`) survives PGID kill on timeout -> host /proc scan SIGKILLs it!
    r_to = run_snap(
        p,
        now_ts=t0,
        pct_faults={
            "desktop": {
                "sync_sleep": 20,
                "spawn_setsid_pid_file": str(setsid_pid_file),
            }
        },
    )
    assert r_to.returncode != 0
    assert setsid_pid_file.exists()
    grandchild_pid = int(setsid_pid_file.read_text(encoding="utf-8").strip())
    # Confirm the nested `setsid` process is genuinely DEAD (killed by host /proc UID scan)!
    with pytest.raises(ProcessLookupError):
        os.kill(grandchild_pid, 0)
    assert fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []
    rep = read_json(p["report_path"])
    assert rep["status"] == "failed" and rep["ok"] is False

    # 2) If a residual writer STILL survives SIGKILL -> report failed with 「同步进程未能结束」, NO snapshot, NO cleanup!
    p_stuck = setup_single_snap_env(tmp_path / "stuck_writer")
    (p_stuck["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    env_stuck = _build_snap_env(p_stuck, t0)
    for k, v in env_stuck.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("TEST_PCT_FAULTS_JSON", raising=False)
    snap_mod = load_script_module(Path(CODE_VAULT_SNAP_BIN), "snap_stuck_mod")
    monkeypatch.setattr(snap_mod, "find_pids_by_uid_and_cgroup", lambda _uid, _cg, **kw: ([], None))
    monkeypatch.setattr(snap_mod, "ensure_no_writer_processes", lambda _uid, _cg, **kw: (False, [424242], None))
    rc_st = snap_mod.main()
    _ = capsys.readouterr()
    assert rc_st != 0
    assert fakezfs.load_state(str(p_stuck["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []
    rep_st = read_json(p_stuck["report_path"])
    assert rep_st["status"] == "failed" and rep_st["ok"] is False
    assert any("同步进程未能结束" in e for e in rep_st["errors"])

    # 3) Ruling #3 host_uid validation: collides with host /etc/passwd, outside LXC range, container root UID, or unprivileged=0 -> REJECTED!
    p_pw = setup_single_snap_env(tmp_path / "passwd_collide")
    p_pw["passwd_file"].write_text(f"root:x:0:0::/root:/bin/sh\nspp:x:{os.getuid()}:{os.getuid()}::/home/spp:/bin/sh\n", encoding="utf-8")
    r_pw = run_snap(p_pw, now_ts=t0)
    assert r_pw.returncode != 0 and "/etc/passwd" in r_pw.stderr
    assert not p_pw["pct_log"].exists()

    p_oor = setup_single_snap_env(tmp_path / "uid_out_of_range")
    p_oor["subuid_file"].write_text("root:200000:65536\n", encoding="utf-8")
    r_oor = run_snap(p_oor, now_ts=t0)
    assert r_oor.returncode != 0 and "outside container" in r_oor.stderr.lower()
    assert not p_oor["pct_log"].exists()

    p_ctroot = setup_single_snap_env(tmp_path / "uid_ct_root")
    p_ctroot["subuid_file"].write_text(f"root:{os.getuid()}:65536\n", encoding="utf-8")  # maps container UID 0 -> os.getuid()!
    r_ctr = run_snap(p_ctroot, now_ts=t0)
    assert r_ctr.returncode != 0 and "outside container" in r_ctr.stderr.lower()

    p_priv = setup_single_snap_env(tmp_path / "privileged_ct")
    p_priv["pct_conf"].write_text(
        p_priv["pct_conf"].read_text(encoding="utf-8").replace("unprivileged: 1", "unprivileged: 0"),
        encoding="utf-8",
    )
    r_priv = run_snap(p_priv, now_ts=t0)
    assert r_priv.returncode != 0 and "unprivileged" in r_priv.stderr.lower()


def test_r9_item3_pre_sync_throttling_no_awaiting_and_pending_report_retry(tmp_path: Path) -> None:
    """Ruling #1: min_interval throttles BEFORE sync (no pct call, no awaiting_snapshot); failed snap -> failed; failed report retries same run_id."""
    p = setup_single_snap_env(tmp_path / "throttle", min_interval_minutes=10)
    (p["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    t0 = 1797150000

    assert run_snap(p, now_ts=t0).returncode == 0
    rep0 = read_json(p["report_path"])
    assert rep0["status"] == "backed_up" and rep0["ok"] is True
    calls_after_0 = len(p["pct_log"].read_text(encoding="utf-8").splitlines())
    assert calls_after_0 == 2  # sync + report

    # 2 minutes later (<10m), even with a fresh nonce -> throttled BEFORE sync: ZERO pct calls, NO report overwrite!
    p["request_file"].write_text("nonce-fast-1", encoding="utf-8")
    (p["remote_data"] / "projects" / "a.py").write_text("v2\n", encoding="utf-8")
    r_th = run_snap(p, now_ts=t0 + 120)
    assert r_th.returncode == 0 and "throttled" in r_th.stderr.lower()
    assert len(p["pct_log"].read_text(encoding="utf-8").splitlines()) == calls_after_0
    assert read_json(p["host_state"])["last_throttled_at"] is not None
    assert "awaiting_snapshot" not in read_json(p["host_state"])
    assert read_json(p["report_path"]) == rep0

    # Snapshot failure reports `failed` (NO awaiting_snapshot); next eligible round re-syncs cleanly -> backed_up!
    p_sf = setup_single_snap_env(tmp_path / "snap_fail")
    (p_sf["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    zfs_sf = fakezfs.load_state(str(p_sf["zfs_state"]))
    zfs_sf["fail_rules"] = [{"cmd": "snapshot", "target": "vault/sources/desktop", "rc": 1, "stderr": "io busy"}]
    fakezfs.save_state(str(p_sf["zfs_state"]), zfs_sf)
    r_sf = run_snap(p_sf, now_ts=t0)
    assert r_sf.returncode != 0
    rep_sf = read_json(p_sf["report_path"])
    assert rep_sf["status"] == "failed" and rep_sf["ok"] is False

    zfs_sf2 = fakezfs.load_state(str(p_sf["zfs_state"]))
    zfs_sf2["fail_rules"] = []
    fakezfs.save_state(str(p_sf["zfs_state"]), zfs_sf2)
    assert run_snap(p_sf, now_ts=t0 + 1800).returncode == 0
    assert read_json(p_sf["report_path"])["status"] == "backed_up"

    # Pending report delivery retry: same run_id resent on next throttled/skipped tick!
    p_pr = setup_single_snap_env(tmp_path / "pending_rep", min_interval_minutes=10)
    (p_pr["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    assert run_snap(p_pr, now_ts=t0, pct_faults={"desktop": {"report_rc": 1}}).returncode == 0
    assert not p_pr["report_path"].exists()
    saved_rep = read_json(p_pr["host_state"])["pending_report"]
    assert saved_rep["status"] == "backed_up"
    saved_rid = saved_rep["run_id"]

    # 3 minutes later (throttled!): ONLY `report` for pending_report retry (same run_id), NEVER `sync`!
    pct_before_retry = len(p_pr["pct_log"].read_text(encoding="utf-8").splitlines())
    assert run_snap(p_pr, now_ts=t0 + 180).returncode == 0
    pct_after_lines = [
        json.loads(line)
        for line in p_pr["pct_log"].read_text(encoding="utf-8").splitlines()[pct_before_retry:]
        if line.strip()
    ]
    assert len(pct_after_lines) == 1
    assert pct_after_lines[0]["subcmd"] == "report"
    assert pct_after_lines[0]["run_id"] == saved_rid
    assert not any(c["subcmd"] == "sync" for c in pct_after_lines)
    delivered = read_json(p_pr["report_path"])
    assert delivered["run_id"] == saved_rid and delivered["status"] == "backed_up"
    assert read_json(p_pr["host_state"])["pending_report"] is None


def test_r9_item4_effective_config_source_name_mismatch_and_b5_no_cross_host_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Review-snap6 #4/#7 counterexample: top-level source=desktop with effective_config.source_name=laptop REJECTED & zero cross-host leak!"""
    ctx = setup_host_driven_env(
        tmp_path,
        [
            {"name": "desktop", "host": "10.0.0.176", "port": 22, "rrsync_root": "/data", "vault_dirs": ["/data/projects"]},
            {"name": "laptop", "host": "10.0.0.180", "port": 2222, "rrsync_root": "/home/alice", "vault_dirs": ["/home/alice/code"]},
        ],
    )
    (ctx["sources"]["laptop"]["remote_data"] / "code" / "app.py").write_text("ok\n", encoding="utf-8")
    t0 = 1797150000

    # desktop returns top-level source="desktop", BUT nested effective_config.source_name="laptop"!
    nested_forged = make_v2_sync_result(
        "__RUN_ID__", source="desktop", eff_source_name="laptop", vault_root="/data", now_ts=t0
    )
    rc, _out, stderr = run_snap_multi(
        monkeypatch,
        capsys,
        ctx,
        now_ts=t0,
        pct_faults={"desktop": {"sync_json": nested_forged, "sync_rc": 0}},
    )
    assert rc != 0
    assert "effective_config.source_name mismatch" in stderr and "laptop" in stderr
    assert fakezfs.load_state(str(ctx["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []

    # Client vault.json delivered to desktop MUST contain ZERO mention of laptop, alice, or host paths!
    desk_rep_raw = ctx["sources"]["desktop"]["report_path"].read_text(encoding="utf-8")
    for forbidden in ("laptop", "alice", "vault/sources/laptop", "/var/lib/code-vault/", "/etc/pve/lxc/"):
        assert forbidden not in desk_rep_raw, f"leaked {forbidden!r} into desktop report"
    desk_rep = json.loads(desk_rep_raw)
    assert desk_rep["status"] == "failed" and desk_rep["ok"] is False

    # Meanwhile laptop STILL finished cleanly with isolated backed_up report!
    lap_rep_raw = ctx["sources"]["laptop"]["report_path"].read_text(encoding="utf-8")
    assert "desktop" not in lap_rep_raw
    lap_rep = json.loads(lap_rep_raw)
    assert lap_rep["source"] == "laptop" and lap_rep["status"] == "backed_up" and lap_rep["ok"] is True


def test_r9_item5_same_day_complete_preferred_over_partial_on_day8_cleanup(tmp_path: Path) -> None:
    """Review-snap6 #5 counterexample (Ruling #5): Day 0 morning complete + evening partial -> Day 8 cleanup KEEPS complete and PRUNES partial!"""
    p = setup_single_snap_env(
        tmp_path,
        vault_dirs=["/data/projects", "/data/backup"],
        keep_all_days=7,
        keep_daily_days_floor=30,
    )
    (p["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    (p["remote_data"] / "backup" / "doc.txt").write_text("doc1\n", encoding="utf-8")

    def ts_local(y: int, m: int, d: int, h: int) -> int:
        return int(datetime.datetime(y, m, d, h, 0, 0).timestamp())

    # Day 0 09:00 -> COMPLETE snapshot!
    t_d0_am = ts_local(2026, 12, 1, 9)
    assert run_snap(p, now_ts=t_d0_am).returncode == 0
    rep_am = read_json(p["report_path"])
    assert rep_am["status"] == "backed_up" and rep_am["ok"] is True
    snap_d0_complete = rep_am["snapshots"][0]["name"]
    assert rep_am["snapshots"][0]["complete"] is True
    last_succ_am = rep_am["last_success"]

    # Day 0 21:00 -> PARTIAL snapshot (projects ok, backup has unreadable file rc=23)!
    t_d0_pm = ts_local(2026, 12, 1, 21)
    locked = p["remote_data"] / "backup" / "zzz_locked.txt"
    locked.write_text("secret\n", encoding="utf-8")
    locked.chmod(0o000)
    try:
        r_pm = run_snap(p, now_ts=t_d0_pm)
    finally:
        locked.chmod(0o644)
    assert r_pm.returncode != 0
    rep_pm = read_json(p["report_path"])
    assert rep_pm["status"] == "partial" and rep_pm["ok"] is False
    snap_d0_partial = rep_pm["snapshots"][0]["name"]
    assert snap_d0_partial != snap_d0_complete
    assert rep_pm["snapshots"][0]["complete"] is False
    assert rep_pm["snapshots"][1]["name"] == snap_d0_complete and rep_pm["snapshots"][1]["complete"] is True
    # last_success stays at morning complete snap; last_snapshot advances to evening partial snap!
    assert rep_pm["last_success"] == last_succ_am
    assert rep_pm["last_snapshot"] == rep_pm["snapshots"][0]["creation"]

    # Day 1 (only partial snapshots on Day 1: 09:00 and 21:00) -> verify Day 1 keeps latest partial when no complete exists!
    locked.chmod(0o000)
    try:
        assert run_snap(p, now_ts=ts_local(2026, 12, 2, 9)).returncode != 0
        assert run_snap(p, now_ts=ts_local(2026, 12, 2, 21)).returncode != 0
    finally:
        locked.chmod(0o644)

    # Day 9 12:00 (both Day 0 and Day 1 are > 7 days old!) -> new complete snap triggers cleanup!
    t_d9 = ts_local(2026, 12, 10, 12)
    assert run_snap(p, now_ts=t_d9).returncode == 0
    rem = {
        s["name"]: s["properties"]["codevault:complete"]
        for s in fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    }
    # Day 0: MORNING COMPLETE KEPT, EVENING PARTIAL PRUNED!
    assert snap_d0_complete in rem and rem[snap_d0_complete] == "1"
    assert snap_d0_partial not in rem
    # Day 1 (partial-only day): 21:00 latest partial kept, 09:00 partial pruned!
    assert "code-20261202-210000" in rem and rem["code-20261202-210000"] == "0"
    assert "code-20261202-090000" not in rem
    assert "code-20261210-120000" in rem


def test_r9_item7_hold_failure_persists_held_false_and_recovers_next_round(tmp_path: Path) -> None:
    """Ruling #7: zfs hold failure leaves snapshot registered with held=False; next round completes hold -> held=True."""
    p = setup_single_snap_env(tmp_path)
    (p["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    t0 = 1797150000

    zfs0 = fakezfs.load_state(str(p["zfs_state"]))
    zfs0["fail_rules"] = [{"cmd": "hold", "target": "vault/sources/desktop", "rc": 1, "stderr": "hold temp err"}]
    fakezfs.save_state(str(p["zfs_state"]), zfs0)

    r0 = run_snap(p, now_ts=t0)
    assert r0.returncode != 0
    hst0 = read_json(p["host_state"])
    assert len(hst0["snapshots"]) == 1
    s0_name = next(iter(hst0["snapshots"]))
    assert hst0["snapshots"][s0_name]["held"] is False
    rep0 = read_json(p["report_path"])
    assert rep0["status"] == "failed" and rep0["ok"] is False

    # Clear hold failure -> next round (25m later) completes pending hold on s0, takes s1, and reaches backed_up!
    zfs1 = fakezfs.load_state(str(p["zfs_state"]))
    zfs1["fail_rules"] = []
    fakezfs.save_state(str(p["zfs_state"]), zfs1)
    r1 = run_snap(p, now_ts=t0 + 25 * 60)
    assert r1.returncode == 0, r1.stderr
    hst1 = read_json(p["host_state"])
    assert hst1["snapshots"][s0_name]["held"] is True
    assert len(hst1["snapshots"]) == 2
    zfs_after = fakezfs.load_state(str(p["zfs_state"]))
    for s in zfs_after["datasets"]["vault/sources/desktop"]["snapshots"]:
        assert "vault" in s["holds"]
    assert read_json(p["report_path"])["status"] == "backed_up"


def test_b1_retention_hard_floors_zfs_creation_corrupt_state_and_strict_bounds(tmp_path: Path) -> None:
    """B1: hardcoded >=7/>=30 floors, strict > bounds, corrupt state/future creation block cleanup."""
    snap_mod = load_script_module(Path(CODE_VAULT_SNAP_BIN), "snap_b1_r9")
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
    for bad_floor in ({"keep_all_days": 6}, {"keep_daily_days_floor": 29}):
        write_json(cfg_p, {**base_cfg, **bad_floor})
        assert snap_mod.load_snap_config(str(cfg_p))[0] is None

    # Strict > boundary: age == 7*86400 KEPT; age == 7*86400+1 eligible!
    t_now = int(datetime.datetime(2026, 12, 8, 12, 0, 0).timestamp())
    t_exact = t_now - 7 * 86400
    snaps = [
        {"name": "code-20261201-115959", "creation": t_exact - 1, "createtxg": 100, "complete": True},
        {"name": "code-20261201-120000", "creation": t_exact, "createtxg": 101, "complete": True},
        {"name": "code-20261201-180000", "creation": t_exact + 6 * 3600, "createtxg": 102, "complete": True},
        {"name": "code-20261208-120000", "creation": t_now, "createtxg": 103, "complete": True},
    ]
    keep = snap_mod.select_snapshots_to_keep(snaps, t_now, effective_keep_all_days=7, effective_daily_days=30)
    assert "code-20261201-120000" in keep and "code-20261201-115959" not in keep

    # Corrupted state creation=0 blocks cleanup (snapshot NOT deleted)!
    p_cor = setup_single_snap_env(tmp_path / "corrupt_ts")
    (p_cor["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    t0 = int(datetime.datetime(2026, 12, 1, 9, 0, 0).timestamp())
    assert run_snap(p_cor, now_ts=t0).returncode == 0
    hst = read_json(p_cor["host_state"])
    s0_name = next(iter(hst["snapshots"]))
    hst["snapshots"][s0_name]["creation"] = 0
    write_json(p_cor["host_state"], hst)
    assert run_snap(p_cor, now_ts=t0 + 86400).returncode != 0
    zfs_cor = fakezfs.load_state(str(p_cor["zfs_state"]))
    assert s0_name in [s["name"] for s in zfs_cor["datasets"]["vault/sources/desktop"]["snapshots"]]
    assert not any(c[0] == "destroy" for c in zfs_cor["history"])


def test_r9_item10_flock_skips_exit_0_lru_source_order_service_timeout_and_b7_b8(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ruling #10 + B7/B8: flock busy exits 0, LRU source ordering, default sync_timeout=900, TimeoutStartSec=2400, B7/B8."""
    snap_mod = load_script_module(Path(CODE_VAULT_SNAP_BIN), "snap_r9_10_mod")
    cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_r9_10_mod")

    # Default sync_timeout_seconds == 900 & service TimeoutStartSec=2400!
    cfg_min = tmp_path / "min_snap.json"
    write_json(
        cfg_min,
        {
            "ctid": 120,
            "sources": {
                "desktop": {
                    "dataset": "vault/sources/desktop",
                    "mountpoint": "/vault/sources/desktop",
                    "container_user": "vs-desktop",
                    "host_uid": 101001,
                    "container_mp": "mp0",
                }
            },
        },
    )
    parsed_min, err_min = snap_mod.load_snap_config(str(cfg_min))
    assert err_min is None and parsed_min is not None and parsed_min["sync_timeout_seconds"] == 900

    service = (SYSTEM_DIR / "code-vault-snap.service").read_text(encoding="utf-8")
    timer = (SYSTEM_DIR / "code-vault-snap.timer").read_text(encoding="utf-8")
    assert "TimeoutStartSec=2400" in service
    assert "MemoryMax=" in service and "TasksMax=" in service and "PrivateNetwork=yes" not in service
    assert "OnCalendar=*:0/5" in timer and "Persistent=true" in timer

    # Flock busy -> exits 0 cleanly (skips overlapping run)!
    p_flk = setup_single_snap_env(tmp_path / "flock")
    with open(p_flk["snap_lock"], "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        r_lk = run_snap(p_flk, now_ts=1797150000)
        assert r_lk.returncode == 0 and "skipping" in r_lk.stderr.lower()
        assert not p_flk["pct_log"].exists()

    # LRU source ordering: desktop attempted more recently than laptop -> laptop processed FIRST!
    ctx = setup_host_driven_env(
        tmp_path / "lru",
        [
            {"name": "desktop", "host": "10.0.0.176", "port": 22, "rrsync_root": "/data", "vault_dirs": ["/data/projects"]},
            {"name": "laptop", "host": "10.0.0.180", "port": 2222, "rrsync_root": "/home/alice", "vault_dirs": ["/home/alice/code"]},
        ],
    )
    (ctx["sources"]["desktop"]["remote_data"] / "projects" / "a.py").write_text("a=1\n", encoding="utf-8")
    (ctx["sources"]["laptop"]["remote_data"] / "code" / "b.py").write_text("b=1\n", encoding="utf-8")
    write_json(ctx["sources"]["desktop"]["host_state"], {"snapshots": {}, "last_attempt_ts": 1797150000})
    write_json(ctx["sources"]["laptop"]["host_state"], {"snapshots": {}, "last_attempt_ts": 1797140000})

    rc_lru, _o, e_lru = run_snap_multi(monkeypatch, capsys, ctx, now_ts=1797151000)
    assert rc_lru == 0, e_lru
    calls = [json.loads(line) for line in ctx["pct_log"].read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [c["source"] for c in calls if c["subcmd"] == "sync"] == ["laptop", "desktop"]

    # B7: lone surrogate on desktop rejected, laptop still succeeds!
    surr = '{"schema_version":1,"source":"desktop","run_id":"__RUN_ID__","outcome":"synced","ok":true,"synced":true,"warnings":["\\ud800"]}'
    rc_s, _os, err_s = run_snap_multi(
        monkeypatch, capsys, ctx, now_ts=1797153000, pct_faults={"desktop": {"raw_stdout": surr, "sync_rc": 0}}
    )
    assert rc_s != 0 and "surrogate" in err_s.lower()
    assert read_json(ctx["sources"]["desktop"]["report_path"])["status"] == "failed"
    assert read_json(ctx["sources"]["laptop"]["report_path"])["status"] == "backed_up"

    # B8: >200 snapshots truncated newest-first (snapshots[0] is NEWEST!), and >256KB fallback is valid v2 failed report!
    p_b8 = setup_single_snap_env(tmp_path / "many_snaps")
    (p_b8["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    t_now = 1797150000
    zfs_b8 = fakezfs.load_state(str(p_b8["zfs_state"]))
    snap_recs: dict[str, Any] = {}
    for i in range(205):
        ts = t_now - (210 - i) * 600
        sname = f"code-20261201-{i:06d}"
        fakezfs.add_snapshot(
            zfs_b8,
            "vault/sources/desktop",
            sname,
            creation=ts,
            guid=f"G{i}",
            createtxg=100 + i,
            holds={"vault": ts},
            properties={"codevault:complete": "1", "codevault:run_id": f"r_{i:06d}"},
        )
        snap_recs[sname] = {
            "name": sname,
            "creation": ts,
            "createtxg": 100 + i,
            "guid": f"G{i}",
            "run_id": f"r_{i:06d}",
            "complete": True,
            "held": True,
        }
    fakezfs.save_state(str(p_b8["zfs_state"]), zfs_b8)
    write_json(p_b8["host_state"], {"snapshots": snap_recs, "last_snapshot_creation": t_now - 3600})
    assert run_snap(p_b8, now_ts=t_now).returncode == 0
    rep_b8 = read_json(p_b8["report_path"])
    assert cvc.validate_vault_report(rep_b8, expected_source="desktop")[1] is None
    assert len(rep_b8["snapshots"]) == 200
    assert rep_b8["truncated"] is True and "snapshots" in rep_b8["truncated_fields"]
    # Newest snapshot is index 0!
    assert rep_b8["snapshots"][0]["creation"] == rep_b8["last_snapshot"]

    # Irreducible >256KB report -> valid v2 failed fallback <= 256KB!
    huge_rep = {
        **rep_b8,
        "effective_config": {
            **rep_b8["effective_config"],
            "dirs": [f"/data/d_{i:04d}_" + "x" * 6000 for i in range(60)],
        },
    }
    fb_rep, fb_bytes, used_fb = snap_mod._build_bounded_client_report(
        huge_rep,
        source_name="desktop",
        run_id="run_b8_fb01",
        host_time="2026-12-13T10:00:00Z",
        last_success="2026-12-13T09:00:00Z",
        last_snapshot="2026-12-13T09:00:00Z",
        unreachable_counter={"count": 0, "first": None, "last": None},
        host_floor_all=7,
        host_floor_daily=30,
    )
    assert used_fb is True and len(fb_bytes) <= 256 * 1024
    assert cvc.validate_vault_report(fb_rep, expected_source="desktop")[1] is None
    assert fb_rep["status"] == "failed" and fb_rep["ok"] is False and fb_rep["truncated"] is True


def test_snap_p0_2_prechecks_zfs_admin_snapshot_and_p1_5_destroy_stop(tmp_path: Path) -> None:
    """Host pre-checks block BEFORE pct exec without creating host state; P1-5 destroy error halts remaining cleanup."""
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
        ("bad_mode", {"mp_mode": 0o755}, "0700"),
    ):
        p = setup_single_snap_env(tmp_path / name, **kwargs)
        r = run_snap(p, now_ts=t0)
        assert r.returncode != 0, f"{name} should fail"
        assert expected_substr in r.stderr.lower() or "usage" in r.stderr.lower()
        assert not p["pct_log"].exists()
        assert not p["host_state"].exists()
        assert fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []

    # P1-5: destroy error stops immediately without touching remaining snapshots!
    p_d = setup_single_snap_env(tmp_path / "p15_stop")
    (p_d["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    zfs_d = fakezfs.load_state(str(p_d["zfs_state"]))
    snaps_rec: dict[str, Any] = {}
    for sname, txg, guid, pve_t in (
        ("code-20261101-100000", 101, "G101", t0 - 40 * 86400),
        ("code-20261102-100000", 102, "G102", t0 - 39 * 86400),
    ):
        fakezfs.add_snapshot(
            zfs_d,
            "vault/sources/desktop",
            sname,
            creation=pve_t,
            guid=guid,
            createtxg=txg,
            holds={"vault": pve_t},
            properties={"codevault:complete": "1", "codevault:run_id": f"r_{txg}"},
        )
        snaps_rec[sname] = {
            "name": sname,
            "creation": pve_t,
            "createtxg": txg,
            "guid": guid,
            "run_id": f"r_{txg}",
            "complete": True,
            "held": True,
        }
    zfs_d["fail_rules"] = [{"cmd": "destroy", "target": "code-20261101-100000", "rc": 1, "stderr": "destroy io err"}]
    fakezfs.save_state(str(p_d["zfs_state"]), zfs_d)
    write_json(
        p_d["host_state"],
        {
            "snapshots": snaps_rec,
            "last_snapshot_creation": t0 - 39 * 86400,
            "clock_baseline": {
                "wall_time": t0 - 600,
                "boottime": (t0 - 1700000000) - 600,
                "boot_id": "11111111-2222-3333-4444-555555555555",
            },
            "prune_hold": None,
        },
    )
    assert run_snap(p_d, now_ts=t0).returncode != 0
    zfs_after = fakezfs.load_state(str(p_d["zfs_state"]))
    assert any(c[0] == "destroy" for c in zfs_after["history"])
    rem_d = {s["name"]: s for s in zfs_after["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert "code-20261101-100000" in rem_d and "code-20261102-100000" in rem_d
    assert "vault" in rem_d["code-20261102-100000"]["holds"]


def test_r10_group1_proc_scan_fail_closed_cgroup_scoping_and_presync_residual(tmp_path: Path) -> None:
    """Round 10 Group 1 + Non-blocker #1 counterexamples:
    - 3 scan failure modes (listdir, status, cgroup PermissionError / missing) -> all failed, 0 sync, 0 snapshots;
    - 2 real processes with same UID in /lxc/120 vs /lxc/121 (+ /lxc/1200 trap) -> ONLY /lxc/120 killed, others alive;
    - Pre-sync residual process -> killed AND THIS round still fails with report '上一轮同步进程仍在运行', 0 snapshots.
    """
    snap_mod = load_script_module(Path(CODE_VAULT_SNAP_BIN), "snap_r10_g1_mod")
    t0 = 1797150000

    # Config validation for optional container_cgroup_prefix (default `/lxc/<ctid>`).
    cfg_cg = tmp_path / "snap_cg.json"
    base_cfg = {
        "ctid": 120,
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
    write_json(cfg_cg, base_cfg)
    parsed_def, err_def = snap_mod.load_snap_config(str(cfg_cg))
    assert err_def is None and parsed_def is not None and parsed_def["container_cgroup_prefix"] == "/lxc/120"
    for bad_cg in ("/", "/lxc/120/", "lxc/120", "/lxc/../etc", ""):
        write_json(cfg_cg, {**base_cfg, "container_cgroup_prefix": bad_cg})
        assert snap_mod.load_snap_config(str(cfg_cg))[0] is None

    # 1) Three /proc scan failure modes -> ALL fail closed (0 syncs, 0 snapshots, failed report)!
    # 1a: os.listdir(proc_root) PermissionError
    p_ls = setup_single_snap_env(tmp_path / "scan_listdir_err")
    (p_ls["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    p_ls["scoped_proc"].chmod(0o000)
    try:
        r_ls = run_snap(p_ls, now_ts=t0)
    finally:
        p_ls["scoped_proc"].chmod(0o755)
    assert r_ls.returncode != 0
    assert fakezfs.load_state(str(p_ls["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []
    pct_ls = [json.loads(l) for l in p_ls["pct_log"].read_text(encoding="utf-8").splitlines() if l.strip()]
    assert not any(c["subcmd"] == "sync" for c in pct_ls)
    rep_ls = read_json(p_ls["report_path"])
    assert rep_ls["status"] == "failed" and rep_ls["ok"] is False
    assert any("无法确认同步进程状态" in e for e in rep_ls["errors"])

    # 1b: /proc/<pid>/status PermissionError
    p_st = setup_single_snap_env(tmp_path / "scan_status_err")
    (p_st["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    fake_pid_st = p_st["scoped_proc"] / "99991"
    fake_pid_st.mkdir()
    st_file = fake_pid_st / "status"
    st_file.write_text(f"State:\tS (sleeping)\nUid:\t{os.getuid()}\t{os.getuid()}\t{os.getuid()}\t{os.getuid()}\n", encoding="utf-8")
    (fake_pid_st / "cgroup").write_text("0::/lxc/120\n", encoding="utf-8")
    st_file.chmod(0o000)
    try:
        r_st = run_snap(p_st, now_ts=t0)
    finally:
        st_file.chmod(0o644)
    assert r_st.returncode != 0
    assert fakezfs.load_state(str(p_st["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []
    rep_st = read_json(p_st["report_path"])
    assert rep_st["status"] == "failed" and any("无法确认同步进程状态" in e for e in rep_st["errors"])

    # 1c: /proc/<pid>/cgroup PermissionError AND missing cgroup file AND missing `0::` line!
    for mode in ("perm", "missing", "no_v2"):
        p_cg = setup_single_snap_env(tmp_path / f"scan_cgroup_{mode}")
        (p_cg["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
        fp = p_cg["scoped_proc"] / "99992"
        fp.mkdir()
        (fp / "status").write_text(
            f"State:\tS (sleeping)\nUid:\t{os.getuid()}\t{os.getuid()}\t{os.getuid()}\t{os.getuid()}\n",
            encoding="utf-8",
        )
        cg_f = fp / "cgroup"
        if mode == "perm":
            cg_f.write_text("0::/lxc/120\n", encoding="utf-8")
            cg_f.chmod(0o000)
        elif mode == "no_v2":
            cg_f.write_text("1:name=systemd:/lxc/120\n", encoding="utf-8")
        try:
            r_cg = run_snap(p_cg, now_ts=t0)
        finally:
            if cg_f.exists():
                cg_f.chmod(0o644)
        assert r_cg.returncode != 0, f"cgroup {mode} must fail closed"
        assert fakezfs.load_state(str(p_cg["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []
        rep_cg = read_json(p_cg["report_path"])
        assert rep_cg["status"] == "failed" and any("无法确认同步进程状态" in e for e in rep_cg["errors"])

    # 2) Real 2-process (+ prefix-trap 3rd process) cgroup isolation + pre-sync residual failure!
    p_iso = setup_single_snap_env(tmp_path / "cgroup_isolation")
    (p_iso["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    proc_in = subprocess.Popen(
        ["/usr/bin/python3", "-c", "import time; time.sleep(60)"],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    proc_other = subprocess.Popen(
        ["/usr/bin/python3", "-c", "import time; time.sleep(60)"],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    proc_trap = subprocess.Popen(
        ["/usr/bin/python3", "-c", "import time; time.sleep(60)"],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for child, cg_str in (
            (proc_in, "0::/lxc/120/ns/sync\n"),
            (proc_other, "0::/lxc/121/ns/sync\n"),
            (proc_trap, "0::/lxc/1200\n"),
        ):
            pd = p_iso["scoped_proc"] / str(child.pid)
            pd.mkdir()
            (pd / "status").symlink_to(f"/proc/{child.pid}/status")
            (pd / "cgroup").write_text(cg_str, encoding="utf-8")

        # Round 1: pre-sync finds proc_in in /lxc/120 -> kills ONLY proc_in, leaves /lxc/121 & /lxc/1200 ALIVE,
        # skips sync/snapshot/cleanup, and emits failed report with '上一轮同步进程仍在运行'!
        r_pre = run_snap(p_iso, now_ts=t0)
        assert r_pre.returncode != 0
        # Wait/reap proc_in (child of this test process so wait() reaps zombie cleanly!).
        rc_in = proc_in.wait(timeout=5)
        assert rc_in != 0  # killed by SIGKILL (-9)!
        # Other cgroup processes with SAME UID MUST still be alive!
        assert proc_other.poll() is None
        assert proc_trap.poll() is None
        os.kill(proc_other.pid, 0)
        os.kill(proc_trap.pid, 0)

        assert fakezfs.load_state(str(p_iso["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []
        pct_pre = [json.loads(l) for l in p_iso["pct_log"].read_text(encoding="utf-8").splitlines() if l.strip()]
        assert not any(c["subcmd"] == "sync" for c in pct_pre)
        rep_pre = read_json(p_iso["report_path"])
        assert rep_pre["status"] == "failed" and rep_pre["ok"] is False
        assert any("上一轮同步进程仍在运行" in e for e in rep_pre["errors"])

        # Round 2 (proc_in is now dead, proc_other & proc_trap STILL running in other cgroups):
        # succeeds cleanly with backed_up AND still leaves proc_other & proc_trap alive!
        r_ok = run_snap(p_iso, now_ts=t0 + 1800)
        assert r_ok.returncode == 0, r_ok.stderr
        assert proc_other.poll() is None and proc_trap.poll() is None
        assert read_json(p_iso["report_path"])["status"] == "backed_up"
    finally:
        for ch in (proc_in, proc_other, proc_trap):
            if ch.poll() is None:
                ch.kill()
                ch.wait(timeout=5)


def test_r10_group2_wrong_mirror_or_missing_run_marker_fails_zero_snaps(tmp_path: Path) -> None:
    """Round 10 Group 2 counterexample: sync writes to a different dir -> missing/stale/symlink .code-vault-run -> failed, 0 snaps!"""
    p = setup_single_snap_env(tmp_path / "wrong_mirror")
    (p["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    t0 = 1797150000

    # 1) Redirect sync shim to a different writable dir -> dataset mountpoint has NO .code-vault-run!
    wrong_base = tmp_path / "other_writable_dir"
    (wrong_base / "desktop").mkdir(parents=True)
    r_wrong = run_snap(p, now_ts=t0, extra_env={"TEST_CT_MIRROR_BASE": str(wrong_base)})
    assert r_wrong.returncode != 0
    assert (wrong_base / "desktop" / ".code-vault-run").exists()
    assert not (p["mountpoint"] / ".code-vault-run").exists()
    assert fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []
    rep_w = read_json(p["report_path"])
    assert rep_w["status"] == "failed" and rep_w["ok"] is False
    assert any("同步结果未写入备份数据集" in e for e in rep_w["errors"])

    # 2) Stale `.code-vault-run` with wrong run_id in dataset mountpoint -> still rejected!
    (p["mountpoint"] / ".code-vault-run").write_text("stale_old_run_id_999\n", encoding="utf-8")
    r_stale = run_snap(
        p,
        now_ts=t0 + 1800,
        pct_faults={"desktop": {"sync_json": make_v2_sync_result("__RUN_ID__", now_ts=t0 + 1800), "sync_rc": 0}},
    )
    assert r_stale.returncode != 0
    assert fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []
    assert any("同步结果未写入备份数据集" in e for e in read_json(p["report_path"])["errors"])

    # 3) Symlink `.code-vault-run` -> rejected via O_NOFOLLOW!
    (p["mountpoint"] / ".code-vault-run").unlink()
    sym_target = tmp_path / "sym_run_target"
    sym_target.write_text("anything\n", encoding="utf-8")
    (p["mountpoint"] / ".code-vault-run").symlink_to(sym_target)
    r_sym = run_snap(
        p,
        now_ts=t0 + 3600,
        pct_faults={"desktop": {"sync_json": make_v2_sync_result("__RUN_ID__", now_ts=t0 + 3600), "sync_rc": 0}},
    )
    assert r_sym.returncode != 0
    assert fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []
    assert any("同步结果未写入备份数据集" in e for e in read_json(p["report_path"])["errors"])


def test_r10_group3_no_free_text_passthrough_in_anomalies_and_truncated_fields(tmp_path: Path) -> None:
    """Round 10 Group 3 counterexample: poisoned anomaly reason / dir errors / truncated_fields carrying 'vault/sources/laptop' NEVER leak into vault.json!"""
    cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_r10_g3")
    p = setup_single_snap_env(tmp_path / "no_passthrough", vault_dirs=["/data/projects", "/data/backup"])
    t0 = 1797150000

    two_eff = {
        "root": "/data",
        "source_name": "desktop",
        "dirs": ["/data/projects", "/data/backup"],
        "exclude": ["node_modules/"],
        "dir_excludes": {},
        "keep_env": True,
        "respect_gitignore": True,
        "every_minutes": 20,
        "keep_all_days": 7,
        "keep_daily_days": 30,
        "using_fallback_config": False,
    }
    two_dirs = {
        "/data/projects": {
            "files": 10,
            "deleted_files": 30,
            "files_transferred": 1,
            "bytes_transferred": 100,
            "bytes_received": 120,
            "rsync_rc": 0,
        },
        "/data/backup": {
            "files": 5,
            "deleted_files": 0,
            "files_transferred": 0,
            "bytes_transferred": 0,
            "bytes_received": 0,
            "rsync_rc": 23,
            "error": "leaked path vault/sources/laptop in dir error",
        },
    }

    # Case 1: Malicious partial sync-result puts "vault/sources/laptop" into truncated_fields -> REJECTED outright, 0 snaps, ZERO leak!
    bad_tf_sync = make_v2_sync_result(
        "__RUN_ID__",
        source="desktop",
        outcome="partial",
        dirs_override=two_dirs,
        eff_override=two_eff,
        anomalies=[
            {
                "dir": "/data/projects",
                "code": "deleted_over_threshold",
                "params": {"deleted_files": 30, "threshold": 20},
                "reason": "leaked vault/sources/laptop in reason",
            }
        ],
        errors=["leaked vault/sources/laptop in errors"],
        truncated=True,
        truncated_fields=["vault/sources/laptop"],
        now_ts=t0,
    )
    r1 = run_snap(
        p,
        now_ts=t0,
        pct_faults={"desktop": {"sync_json": bad_tf_sync, "sync_rc": 0, "write_run_marker": True}},
    )
    assert r1.returncode != 0
    assert fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []
    rep1_raw = p["report_path"].read_text(encoding="utf-8")
    assert "vault/sources/laptop" not in rep1_raw and "laptop" not in rep1_raw
    rep1 = json.loads(rep1_raw)
    assert cvc.validate_vault_report(rep1, expected_source="desktop")[1] is None
    assert rep1["status"] == "failed"

    # Case 2: Valid structured partial carrying poisoned free-text `reason`, poisoned `errors`, poisoned dir `error`,
    #         and sync-only `"warnings"` in `truncated_fields` -> host renders fixed Chinese template, strips free text,
    #         filters `truncated_fields` to report enum, and ZERO `"vault/sources/laptop"` appears anywhere in vault.json!
    poisoned_partial = make_v2_sync_result(
        "__RUN_ID__",
        source="desktop",
        outcome="partial",
        dirs_override=two_dirs,
        eff_override=two_eff,
        anomalies=[
            {
                "dir": "/data/projects",
                "code": "deleted_over_threshold",
                "params": {"deleted_files": 30, "threshold": 20},
                "reason": "SECRET LEAK vault/sources/laptop",
            }
        ],
        errors=["SECRET LEAK vault/sources/laptop"],
        truncated=True,
        truncated_fields=["warnings", "anomalies"],
        now_ts=t0 + 1800,
    )
    r2 = run_snap(
        p,
        now_ts=t0 + 1800,
        pct_faults={"desktop": {"sync_json": poisoned_partial, "sync_rc": 0, "write_run_marker": True}},
    )
    assert r2.returncode != 0  # partial returns non-zero
    rep2_raw = p["report_path"].read_text(encoding="utf-8")
    assert "vault/sources/laptop" not in rep2_raw
    assert "laptop" not in rep2_raw
    assert "SECRET LEAK" not in rep2_raw
    rep2 = json.loads(rep2_raw)
    assert cvc.validate_vault_report(rep2, expected_source="desktop")[1] is None
    assert rep2["status"] == "partial" and rep2["ok"] is False
    assert rep2["anomalies"][0]["dir"] == "/data/projects"
    assert rep2["anomalies"][0]["reason"] == "本轮删除 30 个文件，超过阈值 20"
    assert rep2["truncated_fields"] == ["anomalies"]
    assert any("目录 /data/backup 同步未完成（rsync rc=23）" == e for e in rep2["errors"])


def test_r11_item1_host_rejects_nested_and_overlapping_pct_mounts_all_volume_formats(tmp_path: Path) -> None:
    """Round 11 Item 1 counterexamples (host side):
    Host MUST parse ALL `mpN:` formats (`storage:vol`, `volume=...`, reversed key order, host bind path),
    reject ANY mp strictly under `/mirror/<name>/` or overlapping `/mirror/<name>` (0 pct calls, 0 snapshots),
    fail closed on malformed/duplicate `mpN:`, and cleanly handle Proxmox `[snapshot]` sections & unrelated mounts.
    """
    t0 = 1797150000
    bad_cases = (
        ("storage_vol_nested", "mp1: local-lvm:vm-120-disk-1,mp=/mirror/desktop/data", "nested"),
        ("volume_kv_nested", "mp1: volume=local-zfs:subvol-120-disk-1,mp=/mirror/desktop/data/projects,size=10G", "nested"),
        ("reversed_kv_nested", "mp1: mp=/mirror/desktop/data,volume=local-lvm:vm-120-disk-2", "nested"),
        ("host_bind_nested", "mp1: /srv/decoy,mp=/mirror/desktop/sub", "nested"),
        ("ancestor_mirror", "mp1: local-lvm:vm-120-disk-3,mp=/mirror", "overlap"),
        ("ancestor_root", "mp1: local-lvm:vm-120-disk-4,mp=/", "overlap"),
        ("duplicate_target", "mp1: local-lvm:vm-120-disk-5,mp=/mirror/desktop", "overlap"),
        ("malformed_no_mp", "mp1: local-lvm:vm-120-disk-6,size=8G", "invalid lxc mount"),
        ("duplicate_mp_field", "mp1: local-lvm:vm-120-disk-6,mp=/mirror/desktop/data,mp=/srv/safe", "duplicate mp="),
        ("duplicate_key", "mp0: local-lvm:vm-120-disk-7,mp=/srv/dup", "duplicate lxc mount"),
    )
    for label, extra_line, expected_tok in bad_cases:
        p = setup_single_snap_env(tmp_path / label)
        (p["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
        orig = p["pct_conf"].read_text(encoding="utf-8")
        p["pct_conf"].write_text(orig + extra_line + "\n", encoding="utf-8")
        r = run_snap(p, now_ts=t0)
        assert r.returncode != 0, f"{label} MUST be rejected"
        assert expected_tok in r.stderr.lower(), (label, r.stderr)
        assert not p["pct_log"].exists(), f"{label} MUST NOT invoke pct"
        assert fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []

    # Two sources whose mp targets contain each other -> rejected!
    p_two = setup_single_snap_env(tmp_path / "two_source_overlap")
    (p_two["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    p_two["pct_conf"].write_text(
        p_two["pct_conf"].read_text(encoding="utf-8") + "mp1: /vault/sources/desktop/sub,mp=/mirror/desktop/sub\n",
        encoding="utf-8",
    )
    r_two = run_snap(p_two, now_ts=t0)
    assert r_two.returncode != 0 and "nested" in r_two.stderr.lower()
    assert not p_two["pct_log"].exists()

    # Positive check: unrelated storage volume (`mp9: local-lvm:...,mp=/srv/scratch`) + Proxmox `[snap1]` section
    # repeating historical `mp0:` MUST NOT block valid desktop backup!
    p_ok = setup_single_snap_env(tmp_path / "unrelated_and_snapshot_sec")
    (p_ok["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    orig_ok = p_ok["pct_conf"].read_text(encoding="utf-8")
    p_ok["pct_conf"].write_text(
        orig_ok
        + "mp9: local-lvm:vm-120-disk-9,mp=/srv/scratch,size=2G\n"
        + "\n[pre_upgrade]\n"
        + f"mp0: {p_ok['mountpoint']},mp=/mirror/desktop\n",
        encoding="utf-8",
    )
    r_ok = run_snap(p_ok, now_ts=t0)
    assert r_ok.returncode == 0, r_ok.stderr
    assert read_json(p_ok["report_path"])["status"] == "backed_up"


def test_r10_group5_readme_uniform_install_conflict_leftover_home_and_rollback(tmp_path: Path) -> None:
    """Round 10 Group 5 + Round 11 Item 3 & Non-blocker counterexamples:
    - Target already exists -> STOP EVEN IF CONTENT IS IDENTICAL (no skip, no safe_backup_and_replace);
    - Host `/etc/modprobe.d/zfs.conf` modification occurs STRICTLY AFTER all `precheck_install_file` checks;
    - Client `seed-map` runs in isolated staging dir (`prepare_seeded_config`), leaving `/etc/.../config.json.bak` untouched,
      and manifest records the FINAL seeded config's exact SHA256;
    - `write_install_manifest` uses exclusive `mktemp` in same dir (no fixed `.tmp`) and refuses overwrite;
    - Leftover home/authorized_keys rejected even without user; rollback uses plain `userdel` (NO `-r`) + sha256 + empty `rmdir`.
    """
    readme = (SYSTEM_DIR / "README.md").read_text(encoding="utf-8")
    assert '"mirror_dir": "/mirror"' not in readme
    assert "synced_awaiting_snapshot" not in readme
    assert "safe_backup_and_replace" not in readme
    assert "userdel -r" not in readme
    assert ".install-manifest.json.tmp" not in readme
    for required in (
        "vault/sources",
        "vault/sources/desktop",
        "mp=/mirror/desktop",
        "vs-desktop",
        "pct exec",
        "container_cgroup_prefix",
        "lxc-info",
        ".code-vault-run",
        "不做报告签名",
        "TimeoutStartSec=2400",
        '"sync_timeout_seconds": 900',
        "codevault:complete",
        "/var/lib/code-vault/install-manifest.json",
        "/var/lib/zfs-autosnap/install-manifest.json",
        "precheck_install_file",
        "safe_install_file",
        "prepare_seeded_config",
        "safe_mkdir_tracked",
        "check_account_clean_for_install",
        "write_install_manifest",
        "rollback_from_manifest",
        "sha256sum",
    ):
        assert required in readme, f"README missing: {required}"

    # Round 11 Non-blocker: Step 1A MUST place `/etc/modprobe.d/zfs.conf` edit AFTER all 5 `precheck_install_file` checks!
    step_1a = readme.split("### 步骤 1A：", 1)[1].split("### 步骤 1B：", 1)[0]
    last_precheck_idx = step_1a.rfind("precheck_install_file")
    modprobe_write_idx = step_1a.find("/etc/modprobe.d/zfs.conf")
    assert last_precheck_idx > 0 and modprobe_write_idx > last_precheck_idx

    def extract_block(tag: str) -> str:
        return readme.split(f"# BEGIN {tag}", 1)[1].split(f"# END {tag}", 1)[0]

    all_fns = "\n".join(
        [
            "set -euo pipefail",
            extract_block("precheck_install_file"),
            extract_block("safe_install_file"),
            extract_block("prepare_seeded_config"),
            extract_block("safe_mkdir_tracked"),
            extract_block("check_account_clean_for_install"),
            extract_block("safe_append_marked_auth_line"),
            extract_block("write_install_manifest"),
            extract_block("remove_root_marked_auth_lines"),
            extract_block("rollback_from_manifest"),
        ]
    )

    def run_bash(script: str, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/usr/bin/bash", "-c", f"{all_fns}\n{script}\n", "t", *args],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )

    # 1) Host-side install conflict counterexamples:
    #    1a) Different content -> STOP before touching any file!
    #    1b) Round 11 Item 3: IDENTICAL content -> MUST ALSO STOP (NO skip!)!
    host_stage = tmp_path / "host_stage"
    host_dst = tmp_path / "host_dst"
    host_stage.mkdir()
    (host_dst / "sbin").mkdir(parents=True)
    (host_dst / "systemd").mkdir(parents=True)
    (host_dst / "etc").mkdir(parents=True)

    src_snap = host_stage / "code-vault-snap"
    src_svc = host_stage / "code-vault-snap.service"
    src_cfg = host_stage / "snap.json"
    src_snap.write_text("#!/usr/bin/python3 -I\n# snap v1\n", encoding="utf-8")
    src_svc.write_text("[Unit]\nDescription=snap\n", encoding="utf-8")
    src_cfg.write_text('{"ctid":120}\n', encoding="utf-8")

    dst_svc = host_dst / "systemd" / "code-vault-snap.service"
    dst_svc.write_text("[Unit]\nDescription=custom_admin_unit\n", encoding="utf-8")
    r_host_conf = run_bash(
        """
        precheck_install_file "$1" "$4"
        precheck_install_file "$2" "$5"
        precheck_install_file "$3" "$6"
        """,
        str(src_snap),
        str(src_svc),
        str(src_cfg),
        str(host_dst / "sbin" / "code-vault-snap"),
        str(dst_svc),
        str(host_dst / "etc" / "snap.json"),
    )
    assert r_host_conf.returncode != 0 and "already exists" in r_host_conf.stderr.lower()
    assert not (host_dst / "sbin" / "code-vault-snap").exists()
    assert dst_svc.read_text(encoding="utf-8") == "[Unit]\nDescription=custom_admin_unit\n"

    # 1b) Round 11 Item 3 counterexample: pre-existing IDENTICAL file -> precheck AND safe_install_file MUST STOP!
    dst_svc.unlink()
    dst_cfg = host_dst / "etc" / "snap.json"
    dst_cfg.write_text(src_cfg.read_text(encoding="utf-8"), encoding="utf-8")
    h_files = tmp_path / "h_files.log"
    h_files.write_text("", encoding="utf-8")
    r_same_pre = run_bash('precheck_install_file "$1" "$2"', str(src_cfg), str(dst_cfg))
    assert r_same_pre.returncode != 0 and "already exists" in r_same_pre.stderr.lower()
    r_same_inst = run_bash('safe_install_file "$1" "$2" 0644 "$3"', str(src_cfg), str(dst_cfg), str(h_files))
    assert r_same_inst.returncode != 0 and "already exists" in r_same_inst.stderr.lower()
    assert h_files.read_text(encoding="utf-8") == ""

    # Fresh install succeeds cleanly, manifest uses exclusive mktemp (leaves decoy `.tmp` untouched & refuses existing manifest)!
    dst_cfg.unlink()
    h_users = tmp_path / "h_users.log"
    h_dirs = tmp_path / "h_dirs.log"
    h_auth = tmp_path / "h_auth.log"
    for lf in (h_users, h_files, h_dirs, h_auth):
        lf.write_text("", encoding="utf-8")
    h_new_dir = host_dst / "fresh_host_dir"
    h_manifest = tmp_path / "host-manifest.json"
    decoy_fixed_tmp = tmp_path / ".host-manifest.json.tmp"
    decoy_fixed_tmp.write_text("DO_NOT_TOUCH\n", encoding="utf-8")
    r_h_inst = run_bash(
        """
        safe_mkdir_tracked "$1" 0755 root root "$6"
        safe_install_file "$2" "$3" 0755 "$5"
        safe_install_file "$4" "$7" 0644 "$5"
        safe_install_file "$8" "$9" 0644 "$5"
        write_install_manifest "${10}" "${11}" "$5" "$6" "${12}"
        """,
        str(h_new_dir),
        str(src_snap),
        str(h_new_dir / "code-vault-snap"),
        str(src_svc),
        str(h_files),
        str(h_dirs),
        str(dst_svc),
        str(src_cfg),
        str(dst_cfg),
        str(h_manifest),
        str(h_users),
        str(h_auth),
    )
    assert r_h_inst.returncode == 0, r_h_inst.stderr
    assert decoy_fixed_tmp.read_text(encoding="utf-8") == "DO_NOT_TOUCH\n"
    # Second write_install_manifest to same path MUST refuse to overwrite!
    assert (
        run_bash(
            'write_install_manifest "$1" "$2" "$3" "$4" "$5"',
            str(h_manifest),
            str(h_users),
            str(h_files),
            str(h_dirs),
            str(h_auth),
        ).returncode
        != 0
    )

    hm = read_json(h_manifest)
    assert hm["schema_version"] == 3
    recorded_host_paths = [e["path"] for e in hm["created_files"]]
    assert set(recorded_host_paths) == {str(h_new_dir / "code-vault-snap"), str(dst_svc), str(dst_cfg)}

    # Modify dst_svc on host, then rollback host manifest -> unmodified deleted, modified preserved, empty dir removed!
    dst_svc.write_text("[Unit]\nDescription=admin_edited_after_install\n", encoding="utf-8")
    fake_userdel_log = tmp_path / "userdel.log"
    fake_userdel = tmp_path / "fake_userdel.sh"
    fake_userdel.write_text(f'#!/bin/sh\necho "$@" >> "{fake_userdel_log}"\n', encoding="utf-8")
    fake_userdel.chmod(0o755)
    r_h_rb = run_bash('rollback_from_manifest "$1" "$2"', str(h_manifest), str(fake_userdel))
    assert r_h_rb.returncode == 0, r_h_rb.stderr
    assert not (h_new_dir / "code-vault-snap").exists()
    assert not h_new_dir.exists()  # became empty -> rmdir!
    assert not dst_cfg.exists()
    assert dst_svc.exists() and "sha256 mismatch" in r_h_rb.stderr.lower()
    assert not fake_userdel_log.exists()

    # 2) Round 11 Item 3 counterexample: staging `prepare_seeded_config` with REAL `zfs-autosnap-admin seed-map`!
    #    - Pre-existing `/etc/.../config.json.bak` MUST NOT be overwritten!
    #    - Installed `/etc/.../config.json` contains seeded `dir_datasets`!
    #    - Manifest recorded SHA256 MUST equal the FINAL installed `config.json` SHA256!
    seed_zfs_state = tmp_path / "seed_zfs.json"
    seed_data_dir = tmp_path / "fake_data_root"
    seed_data_dir.mkdir()
    seed_st = fakezfs.init_state(str(seed_zfs_state), pools={"rpool": {"capacity": 20}})
    fakezfs.add_dataset(seed_st, "rpool/DATA", mountpoint=str(seed_data_dir), mounted="yes")
    fakezfs.save_state(str(seed_zfs_state), seed_st)

    # Non-root shim executing REAL `system/zfs-autosnap-admin` (patching only geteuid=0 for unprivileged pytest).
    admin_shim = tmp_path / "admin_root_shim.py"
    admin_shim.write_text(
        f"""#!/usr/bin/python3
import importlib.machinery, importlib.util, os, sys
sys.dont_write_bytecode = True
loader = importlib.machinery.SourceFileLoader("admin_under_test", {ADMIN_BIN!r})
spec = importlib.util.spec_from_loader(loader.name, loader)
mod = importlib.util.module_from_spec(spec)
loader.exec_module(mod)
mod.os.geteuid = lambda: 0
sys.exit(mod.main())
""",
        encoding="utf-8",
    )
    admin_shim.chmod(0o755)

    etc_dir = tmp_path / "etc_autosnap"
    etc_dir.mkdir()
    preexisting_bak = etc_dir / "config.json.bak"
    preexisting_bak.write_text('{"old_admin_backup": true}\n', encoding="utf-8")

    raw_cfg = tmp_path / "draft_config.json"
    write_json(
        raw_cfg,
        {
            "dirs": [str(seed_data_dir)],
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
            "retired": {},
            "vault": {
                "source_name": "desktop",
                "root": "/data",
                "dirs": ["/data/projects"],
                "exclude": ["node_modules/"],
                "dir_excludes": {},
                "keep_env": True,
                "respect_gitignore": True,
                "every_minutes": 20,
                "keep_all_days": 7,
                "keep_daily_days": 30,
            },
        },
    )
    final_cfg_stage = tmp_path / "final_config.json"
    installed_cfg = etc_dir / "config.json"
    s_users = tmp_path / "s_users.log"
    s_files = tmp_path / "s_files.log"
    s_dirs = tmp_path / "s_dirs.log"
    s_auth = tmp_path / "s_auth.log"
    for lf in (s_users, s_files, s_dirs, s_auth):
        lf.write_text("", encoding="utf-8")
    s_manifest = tmp_path / "seed-manifest.json"

    seed_env = base_env(
        {
            "FAKEZFS_STATE": str(seed_zfs_state),
            "ZFS_BIN": FAKEZFS_BIN,
            "FINDMNT_BIN": FAKEFINDMNT_BIN,
            "LOGGER_BIN": FAKELOGGER_BIN,
            "FAKELOGGER_LOG": str(tmp_path / "seed_admin.log"),
            "PKEXEC_UID": "1000",
        }
    )
    r_seed = run_bash(
        """
        precheck_install_file "$1" "$4"
        prepare_seeded_config "$1" "$2" "$3"
        safe_install_file "$3" "$4" 0644 "$5"
        write_install_manifest "$6" "$7" "$5" "$8" "$9"
        """,
        str(raw_cfg),
        str(admin_shim),
        str(final_cfg_stage),
        str(installed_cfg),
        str(s_files),
        str(s_manifest),
        str(s_users),
        str(s_dirs),
        str(s_auth),
        env=seed_env,
    )
    assert r_seed.returncode == 0, r_seed.stderr
    # Pre-existing /etc/.../config.json.bak MUST be untouched!
    assert preexisting_bak.read_text(encoding="utf-8") == '{"old_admin_backup": true}\n'
    # Installed config MUST have real `dir_datasets` populated by seed-map!
    inst_data = read_json(installed_cfg)
    assert inst_data["dir_datasets"] == {str(seed_data_dir): "rpool/DATA"}
    # Manifest SHA256 MUST exactly match FINAL installed config.json!
    actual_sha = hashlib.sha256(installed_cfg.read_bytes()).hexdigest()
    sm = read_json(s_manifest)
    assert sm["created_files"] == [{"path": str(installed_cfg), "sha256": actual_sha}]
    # Rollback deletes final config.json cleanly (SHA256 matches!) while preserving preexisting_bak!
    assert run_bash('rollback_from_manifest "$1" "$2"', str(s_manifest), str(fake_userdel)).returncode == 0
    assert not installed_cfg.exists()
    assert preexisting_bak.read_text(encoding="utf-8") == '{"old_admin_backup": true}\n'

    # 3) Client account / leftover home dir / leftover authorized_keys checks (EVEN when user does NOT exist!):
    fake_id_missing = tmp_path / "id_missing.sh"
    fake_id_missing.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    fake_id_missing.chmod(0o755)
    fake_id_exists = tmp_path / "id_exists.sh"
    fake_id_exists.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_id_exists.chmod(0o755)

    leftover_home = tmp_path / "leftover_zfsbackup"
    leftover_home.mkdir()
    r_lh = run_bash(
        'check_account_clean_for_install zfsbackup "$1" "$1/.ssh/authorized_keys" "$2"',
        str(leftover_home),
        str(fake_id_missing),
    )
    assert r_lh.returncode != 0 and "home directory" in r_lh.stderr.lower()

    clean_home = tmp_path / "clean_zfsbackup"
    leftover_ak = tmp_path / "orphan_authorized_keys"
    leftover_ak.write_text("ssh-ed25519 AAAA old@key\n", encoding="utf-8")
    r_lak = run_bash(
        'check_account_clean_for_install zfsbackup "$1" "$2" "$3"',
        str(clean_home),
        str(leftover_ak),
        str(fake_id_missing),
    )
    assert r_lak.returncode != 0 and "authorized_keys" in r_lak.stderr.lower()

    r_eu = run_bash(
        'check_account_clean_for_install zfsbackup "$1" "$1/.ssh/authorized_keys" "$2"',
        str(clean_home),
        str(fake_id_exists),
    )
    assert r_eu.returncode != 0 and "already exists" in r_eu.stderr.lower()

    assert (
        run_bash(
            'check_account_clean_for_install zfsbackup "$1" "$1/.ssh/authorized_keys" "$2"',
            str(clean_home),
            str(fake_id_missing),
        ).returncode
        == 0
    )

    # 4) Client manifest v3 rollback: plain `userdel` (NO `-r`!), only created_by_install=true deleted,
    #    sha256 mismatch preserves modified file AND its non-empty parent dir, authorized_keys keeps admin key!
    c_users = tmp_path / "c_users.log"
    c_files = tmp_path / "c_files.log"
    c_dirs = tmp_path / "c_dirs.log"
    c_auth = tmp_path / "c_auth.log"
    c_users.write_text("zfsbackup\ttrue\npreexisting\tfalse\n", encoding="utf-8")
    c_files.write_text("", encoding="utf-8")
    c_dirs.write_text("", encoding="utf-8")

    ssh_dir = tmp_path / "root_ssh"
    ssh_dir.mkdir(mode=0o700)
    auth = ssh_dir / "authorized_keys"
    admin_key = "ssh-ed25519 AAAA_ADMIN_KEEP admin@host"  # no trailing LF!
    auth.write_bytes(admin_key.encode("utf-8"))
    auth.chmod(0o600)
    vault_line = 'command="/usr/bin/rrsync -ro /data",from="10.0.0.55",restrict ssh-ed25519 AAAA_V x@ct # snapshot-ui:code-vault'
    assert run_bash('safe_append_marked_auth_line "$1" "$2"', str(auth), vault_line).returncode == 0
    assert auth.read_text(encoding="utf-8").splitlines() == [admin_key, vault_line]
    c_auth.write_text(f"{auth}\t # snapshot-ui:code-vault\n", encoding="utf-8")

    c_manifest = tmp_path / "client-manifest.json"
    ak_src = host_stage / "zfsbackup_ak"
    ak_src.write_text("restrict ssh-ed25519 AAAA_REP\n", encoding="utf-8")
    r_c_inst = run_bash(
        """
        safe_mkdir_tracked "$1/.ssh" 0700 root root "$4"
        safe_mkdir_tracked "$2" 0755 root root "$4"
        safe_install_file "$3" "$1/.ssh/authorized_keys" 0600 "$5"
        safe_install_file "$6" "$2/kept_after_edit.sh" 0755 "$5"
        write_install_manifest "$7" "$8" "$5" "$4" "$9"
        """,
        str(clean_home),
        str(tmp_path / "nonempty_dir"),
        str(ak_src),
        str(c_dirs),
        str(c_files),
        str(src_snap),
        str(c_manifest),
        str(c_users),
        str(c_auth),
    )
    assert r_c_inst.returncode == 0, r_c_inst.stderr

    # Edit kept_after_edit.sh so rollback MUST preserve both the file and its parent directory!
    (tmp_path / "nonempty_dir" / "kept_after_edit.sh").write_text("# modified by admin\n", encoding="utf-8")

    r_c_rb = run_bash('rollback_from_manifest "$1" "$2"', str(c_manifest), str(fake_userdel))
    assert r_c_rb.returncode == 0, r_c_rb.stderr
    # authorized_keys matched sha256 -> removed, so clean_home/.ssh and clean_home became empty -> rmdir'd!
    assert not (clean_home / ".ssh" / "authorized_keys").exists()
    assert not clean_home.exists()
    # Modified file & its non-empty dir preserved!
    assert (tmp_path / "nonempty_dir" / "kept_after_edit.sh").exists()
    assert (tmp_path / "nonempty_dir").exists()
    # Root authorized_keys restored to admin key only!
    assert auth.read_text(encoding="utf-8").splitlines() == [admin_key]
    # userdel called ONLY for zfsbackup (NOT preexisting) and WITHOUT `-r`!
    ud_calls = fake_userdel_log.read_text(encoding="utf-8").splitlines()
    assert ud_calls == ["zfsbackup"]
    assert all("-r" not in line for line in ud_calls)


def test_r12_oversized_pct_conf_snap_json_and_admin_param_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 12 counterexamples (review-snap9 #1 + host config audit):
    - pct <ctid>.conf > 256KB with nested `mp1:` past 256KB MUST fail closed (NO silent truncation -> backed_up!);
    - snap.json > 256KB MUST fail closed (rc!=0, 0 pct calls, 0 snapshots);
    - zfs_admin_snapshot param > 64 bytes (`0` + 80 spaces + `1`) MUST fail closed (NO read(64) silent truncation!);
    - oversized host state file -> marked corrupt (automatic cleanup disabled).
    """
    t0 = 1797150000

    # 1) Exact code-vault-snap:376 counterexample:
    #    Valid pct config padded with > 256KB of comments, followed by nested `mp1:` past byte 262144!
    p_pct = setup_single_snap_env(tmp_path / "pct_over_256k")
    (p_pct["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    orig_pct = p_pct["pct_conf"].read_text(encoding="utf-8")
    comment_pad = ("# " + "x" * 98 + "\n") * 2700  # ~272KB
    nested_after_pad = "mp1: local-lvm:vm-120-disk-1,mp=/mirror/desktop/data\n"
    p_pct["pct_conf"].write_text(orig_pct + comment_pad + nested_after_pad, encoding="utf-8")
    assert p_pct["pct_conf"].stat().st_size > 256 * 1024

    r_pct = run_snap(p_pct, now_ts=t0)
    assert r_pct.returncode != 0
    assert "exceeds" in r_pct.stderr.lower()
    assert not p_pct["pct_log"].exists(), "oversized pct config MUST fail before invoking pct"
    assert fakezfs.load_state(str(p_pct["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []

    # 2) Oversized snap.json (> 256KB) -> fail closed, 0 pct calls, 0 snapshots!
    p_cfg = setup_single_snap_env(tmp_path / "snap_cfg_over_256k")
    (p_cfg["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    orig_snap_json = p_cfg["snap_cfg"].read_text(encoding="utf-8")
    p_cfg["snap_cfg"].write_text(orig_snap_json + (" " * (256 * 1024 + 32)), encoding="utf-8")
    assert p_cfg["snap_cfg"].stat().st_size > 256 * 1024

    r_cfg = run_snap(p_cfg, now_ts=t0)
    assert r_cfg.returncode != 0
    assert "exceeds" in r_cfg.stderr.lower()
    assert not p_cfg["pct_log"].exists()
    assert fakezfs.load_state(str(p_cfg["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []

    # 3) zfs_admin_snapshot param > 64 bytes (`0` followed by 80 spaces and `1`) -> MUST NOT truncate at 64!
    p_adm = setup_single_snap_env(tmp_path / "adm_param_over_64")
    (p_adm["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    p_adm["param_file"].write_text("0" + (" " * 80) + "1\n", encoding="utf-8")

    r_adm = run_snap(p_adm, now_ts=t0)
    assert r_adm.returncode != 0
    assert "exceeds" in r_adm.stderr.lower()
    assert not p_adm["pct_log"].exists()
    assert fakezfs.load_state(str(p_adm["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []

    # 4) Oversized host state file -> marked corrupt cleanly!
    snap_mod = load_script_module(Path(CODE_VAULT_SNAP_BIN), "snap_r12_state_mod")
    big_st = tmp_path / "big_state.json"
    big_st.write_text('{"snapshots":{}}' + (" " * 2048), encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(snap_mod, "MAX_HOST_STATE_BYTES", 1024)
        _st, corrupt, err = snap_mod.load_host_state(str(big_st))
    assert corrupt is True and err is not None and "exceeds" in err.lower()


def test_r13_host_state_pending_report_limits_and_readme_desktop_user_precheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 13:
    1) Host state write enforces MAX_HOST_STATE_BYTES: exact limit succeeds & reloads cleanly; +1B fails & preserves file.
    2) send_report_via_container & _flush_pending_report reject payloads > MAX_REPORT_BYTES BEFORE calling pct.
    3) README.md Step 1C checks DESKTOP_USER and resolves actual primary group via `id -gn "$DESKTOP_USER"`
       STRICTLY BEFORE useradd / safe_mkdir_tracked, and uses "$DESKTOP_GROUP" for vault-request.
    """
    snap_mod = load_script_module(Path(CODE_VAULT_SNAP_BIN), "snap_r13_mod")
    cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_r13_snap_mod")

    # 1) Host state exact boundary vs +1B
    st_path = tmp_path / "desktop.json"
    orig_st = b'{"snapshots": {}}\n'
    st_path.write_bytes(orig_st)
    cand_st = {
        "snapshots": {"code-20261213-000000": {"name": "code-20261213-000000", "guid": "1", "held": True}},
        "last_run_id": "run_r13_host",
        "last_snapshot_creation": 1797150000,
        "last_attempt_ts": 1797150000,
        "unreachable_since_last_report": {"count": 0, "first": None, "last": None},
        "pending_report": None,
    }
    exact_len = len((json.dumps(cand_st, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))

    with monkeypatch.context() as mp:
        mp.setattr(snap_mod, "MAX_HOST_STATE_BYTES", exact_len - 1)
        with pytest.raises(ValueError, match="exceeds"):
            snap_mod.save_host_state(str(st_path), cand_st)
    assert st_path.read_bytes() == orig_st

    with monkeypatch.context() as mp:
        mp.setattr(snap_mod, "MAX_HOST_STATE_BYTES", exact_len)
        snap_mod.save_host_state(str(st_path), cand_st)
        loaded, corrupt, err = snap_mod.load_host_state(str(st_path))
    assert not corrupt and err is None and loaded["last_run_id"] == "run_r13_host"

    # 2) send_report_via_container & _flush_pending_report reject > MAX_REPORT_BYTES without calling pct
    pct_spy_log = tmp_path / "pct_spy.log"
    pct_spy = tmp_path / "pct_spy.sh"
    pct_spy.write_text(f"#!/bin/sh\necho CALLED >> '{pct_spy_log}'\nexit 0\n", encoding="utf-8")
    pct_spy.chmod(0o755)
    fake_cfg = {
        "ctid": 120,
        "container_sync_bin": "/usr/local/bin/code-vault-sync",
        "report_timeout_seconds": 30,
    }
    fake_src = {"name": "desktop", "container_user": "vs-desktop"}

    err_send = snap_mod.send_report_via_container(
        pct_bin=str(pct_spy),
        cfg=fake_cfg,
        src_cfg=fake_src,
        run_id="run_r13_bigrep",
        payload_bytes=b"x" * (cvc.MAX_REPORT_BYTES + 1),
    )
    assert err_send is not None and "exceeds" in err_send.lower()
    assert not pct_spy_log.exists(), "pct MUST NOT be invoked for oversized report payload"

    err_exact_send = snap_mod.send_report_via_container(
        pct_bin=str(pct_spy),
        cfg=fake_cfg,
        src_cfg=fake_src,
        run_id="run_r13_okrep",
        payload_bytes=b"x" * cvc.MAX_REPORT_BYTES,
    )
    assert err_exact_send is None
    assert pct_spy_log.read_text(encoding="utf-8").splitlines() == ["CALLED"]
    pct_spy_log.unlink()

    st_pending = dict(cand_st)
    st_pending["pending_report"] = {
        "run_id": "run_r13_bigpend",
        "blob": "a" * (cvc.MAX_REPORT_BYTES + 100),
    }
    st_pending_path = tmp_path / "pending_state.json"
    snap_mod.save_host_state(str(st_pending_path), st_pending)
    warns: list[str] = []
    snap_mod._flush_pending_report(
        pct_bin=str(pct_spy),
        cfg=fake_cfg,
        src_cfg=fake_src,
        state=st_pending,
        state_path=str(st_pending_path),
        state_corrupt=False,
        host_warnings=warns,
    )
    assert not pct_spy_log.exists()
    assert st_pending["pending_report"] is None
    assert any("exceeds" in w.lower() for w in warns)

    # 3) README.md Step 1C: DESKTOP_USER + primary group check MUST precede useradd & safe_mkdir_tracked!
    readme = (SYSTEM_DIR / "README.md").read_text(encoding="utf-8")
    step_1c = readme.split("### 步骤 1C：", 1)[1].split("### 步骤 2：", 1)[0]
    idx_desk_req = step_1c.find("DESKTOP_USER=")
    idx_desk_id = step_1c.find('id "$DESKTOP_USER"')
    idx_desk_grp = step_1c.find('id -gn "$DESKTOP_USER"')
    idx_useradd = step_1c.find("useradd ")
    idx_mkdir = step_1c.find("safe_mkdir_tracked ")
    assert idx_desk_req > 0 and idx_desk_id > idx_desk_req and idx_desk_grp > idx_desk_id
    assert idx_desk_grp < idx_useradd and idx_desk_grp < idx_mkdir
    assert 'safe_mkdir_tracked /var/lib/zfs-autosnap/vault-request 0755 "$DESKTOP_USER" "$DESKTOP_GROUP"' in step_1c
    assert 'safe_mkdir_tracked /var/lib/zfs-autosnap/vault-request 0755 "$DESKTOP_USER" "$DESKTOP_USER"' not in step_1c

    # Real bash check of the Step 1C DESKTOP_USER precheck snippet: unset fails, nonexistent fails, real user resolves group!
    bash_block = step_1c.split("```bash\n", 1)[1].split("\n```", 1)[0]
    precheck_lines = []
    for ln in bash_block.splitlines():
        if ln.startswith("if [[ -e /var/lib/zfs-autosnap/install-manifest.json"):
            break
        precheck_lines.append(ln)
    precheck_snippet = "\n".join(precheck_lines) + '\nprintf "%s:%s\\n" "$DESKTOP_USER" "$DESKTOP_GROUP"\n'

    r_unset = subprocess.run(
        ["/usr/bin/bash", "-c", precheck_snippet],
        env={"PATH": "/usr/bin:/bin"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert r_unset.returncode != 0 and "DESKTOP_USER" in r_unset.stderr

    r_baduser = subprocess.run(
        ["/usr/bin/bash", "-c", precheck_snippet],
        env={"PATH": "/usr/bin:/bin", "DESKTOP_USER": "nonexistent_snapui_user_99999"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert r_baduser.returncode != 0

    # Real user with primary group differing from username (e.g. `nobody` -> `nogroup` on Debian/Ubuntu) or current user
    import grp
    import pwd

    pw_cur = pwd.getpwuid(os.getuid())
    expected_grp = grp.getgrgid(pw_cur.pw_gid).gr_name
    r_ok = subprocess.run(
        ["/usr/bin/bash", "-c", precheck_snippet],
        env={"PATH": "/usr/bin:/bin", "DESKTOP_USER": pw_cur.pw_name},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert r_ok.returncode == 0, r_ok.stderr
    assert r_ok.stdout.strip() == f"{pw_cur.pw_name}:{expected_grp}"


def test_r14_readme_clock_anomaly_recovery_end_to_end(tmp_path: Path) -> None:
    """Round 14 (non-blocker #2): Verify README Section 8 '时钟异常的恢复' content and end-to-end recovery flow.

    Simulates the exact review-snap11 2126 clock-jump -> fix-to-2026 scenario:
    1) Normal backup at 2026 -> backed_up;
    2) Clock jumps to 2126 -> future snapshot + future vault.json created;
    3) Clock fixed back to 2026 -> code-vault-snap blocks sync (clock rollback detected);
    4) Extracted README reset_clock_baseline_state refuses while future @code-* exists;
    5) Apply README steps: zfs rename future @code-* -> @clock-anomaly-* (no destroy, hold intact),
       run README reset_clock_baseline_state (backup + atomic time reset), backup & move client vault.json;
    6) Next code-vault-snap succeeds (rc=0): new 2026 snapshot created, ALL prior snapshots + holds intact
       (0 destroy, 0 release), client vault.json restored to backed_up with 2026 host_time!
    """
    readme = (SYSTEM_DIR / "README.md").read_text(encoding="utf-8")
    assert "## 八、时钟异常的恢复" in readme
    sec8 = readme.split("## 八、时钟异常的恢复", 1)[1]
    for token in (
        "timedatectl status",
        "chronyc tracking",
        "chronyc sources -v",
        "zfs rename",
        "@clock-anomaly-",
        "last_snapshot_creation",
        "last_attempt_ts",
        "last_throttled_at",
        "pending_report",
        "unreachable_since_last_report",
        "vault.json.clock-bak.",
        '"backed_up"',
        "systemctl start code-vault-snap.timer",
    ):
        assert token in sec8, f"README section 8 missing: {token}"

    reset_fn = sec8.split("# BEGIN reset_clock_baseline_state", 1)[1].split(
        "# END reset_clock_baseline_state", 1
    )[0]

    p = setup_single_snap_env(tmp_path / "clock_recover", min_interval_minutes=10)
    (p["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")

    t_2026 = 1797150000  # 2026-12-13
    t_future = t_2026 + 5 * 86400  # +5 days (within 7d floor so orig_2026_snap is kept!)
    t_fixed = t_2026 + 3600
    t_recover = t_fixed + 600

    # Round 1: normal 2026 backup
    r1 = run_snap(p, now_ts=t_2026)
    assert r1.returncode == 0, r1.stderr
    snaps_r1 = [s["name"] for s in fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]]
    assert len(snaps_r1) == 1
    orig_2026_snap = snaps_r1[0]
    assert read_json(p["report_path"])["status"] == "backed_up"

    # Round 2: host clock jumps +5 days -> future snapshot + future vault.json
    (p["remote_data"] / "projects" / "app.py").write_text("v2_future\n", encoding="utf-8")
    r2 = run_snap(p, now_ts=t_future)
    assert r2.returncode == 0, r2.stderr
    snaps_r2 = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    assert len(snaps_r2) == 2
    future_snap = next(s["name"] for s in snaps_r2 if s["creation"] > t_fixed)
    assert read_json(p["report_path"])["host_time"].startswith("2026-12-18")

    # Round 3: clock corrected back -> host refuses sync due to clock rollback!
    r3 = run_snap(p, now_ts=t_fixed)
    assert r3.returncode != 0
    assert "clock rollback" in r3.stderr.lower()

    # README Step 3 safety guard: running reset_clock_baseline_state BEFORE zfs rename MUST fail cleanly!
    env_reset = {
        "PATH": "/usr/bin:/bin",
        "FAKEZFS_STATE": str(p["zfs_state"]),
        "CODE_VAULT_NOW": str(t_fixed),
    }
    r_pre_reset = subprocess.run(
        [
            "/usr/bin/bash",
            "-c",
            f"set -euo pipefail\n{reset_fn}\nreset_clock_baseline_state desktop \"$1\" \"$2\"\n",
            "t",
            str(p["snap_cfg"]),
            FAKEZFS_BIN,
        ],
        env=env_reset,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert r_pre_reset.returncode != 0
    assert "zfs rename" in r_pre_reset.stderr

    # README Step 2: zfs rename future @code-* -> @clock-anomaly-* (NO destroy, NO release!)
    renamed_short = "clock-anomaly-" + future_snap[len("code-") :]
    r_ren = subprocess.run(
        [FAKEZFS_BIN, "rename", f"vault/sources/desktop@{future_snap}", f"vault/sources/desktop@{renamed_short}"],
        env=env_reset,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert r_ren.returncode == 0, r_ren.stderr

    # README Step 3: run extracted reset_clock_baseline_state -> backs up & resets time baseline fields!
    r_reset = subprocess.run(
        [
            "/usr/bin/bash",
            "-c",
            f"set -euo pipefail\n{reset_fn}\nreset_clock_baseline_state desktop \"$1\" \"$2\"\n",
            "t",
            str(p["snap_cfg"]),
            FAKEZFS_BIN,
        ],
        env=env_reset,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert r_reset.returncode == 0, r_reset.stderr
    baks = list(p["host_state_dir"].glob("desktop.json.clock-bak.*"))
    assert len(baks) == 1
    st_after_reset = read_json(p["host_state_dir"] / "desktop.json")
    assert st_after_reset["last_snapshot_creation"] == t_2026
    assert st_after_reset["last_attempt_ts"] is None
    assert st_after_reset["last_throttled_at"] is None
    assert st_after_reset["pending_report"] is None
    assert st_after_reset["unreachable_since_last_report"] == {"count": 0, "first": None, "last": None}
    assert set(st_after_reset["snapshots"].keys()) == {orig_2026_snap}

    # README Step 4: backup & move client vault.json
    rep_bak = p["report_path"].parent / "vault.json.clock-bak.test"
    rep_bak.write_bytes(p["report_path"].read_bytes())
    p["report_path"].unlink()

    # README Step 5: manual run restores full backup flow!
    (p["remote_data"] / "projects" / "app.py").write_text("v3_recovered\n", encoding="utf-8")
    r4 = run_snap(p, now_ts=t_recover)
    assert r4.returncode == 0, r4.stderr

    zfs_after = fakezfs.load_state(str(p["zfs_state"]))
    snaps_final = zfs_after["datasets"]["vault/sources/desktop"]["snapshots"]
    names_final = [s["name"] for s in snaps_final]
    # 3 snapshots total: orig_2026_snap + renamed @clock-anomaly-* + new recovered 2026 snap!
    assert len(snaps_final) == 3
    assert orig_2026_snap in names_final
    assert renamed_short in names_final
    # ALL 3 snapshots keep their `vault` hold, ZERO destroy/release commands ever executed!
    for s in snaps_final:
        assert "vault" in s["holds"], f"snapshot {s['name']} lost vault hold!"
    assert not any(c[0] in ("destroy", "release") for c in zfs_after["history"])

    # Client vault.json restored to backed_up with 2026-12-13 timestamps!
    rep_final = read_json(p["report_path"])
    assert rep_final["status"] == "backed_up" and rep_final["ok"] is True
    assert rep_final["host_time"].startswith("2026-12-13")
    assert rep_final["last_success"].startswith("2026-12-13")

    # Case B: Exact 2126 (+100y) jump where only the 2126 snapshot remains -> rename leaves 0 @code-* snaps ->
    # reset_clock_baseline_state sets last_snapshot_creation=None and next run recovers cleanly to backed_up!
    p2 = setup_single_snap_env(tmp_path / "clock_recover_2126", min_interval_minutes=10)
    (p2["remote_data"] / "projects" / "app.py").write_text("v1_2126\n", encoding="utf-8")
    t_2126 = t_2026 + 100 * 365 * 86400
    assert run_snap(p2, now_ts=t_2126).returncode == 0
    snap_2126 = fakezfs.load_state(str(p2["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][0]["name"]
    assert read_json(p2["report_path"])["host_time"].startswith("2126-")
    r_blk = run_snap(p2, now_ts=t_fixed)
    assert r_blk.returncode != 0 and "clock rollback" in r_blk.stderr.lower()

    env_reset2 = {"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(p2["zfs_state"]), "CODE_VAULT_NOW": str(t_fixed)}
    ren2 = "clock-anomaly-" + snap_2126[len("code-") :]
    assert subprocess.run(
        [FAKEZFS_BIN, "rename", f"vault/sources/desktop@{snap_2126}", f"vault/sources/desktop@{ren2}"],
        env=env_reset2, check=False,
    ).returncode == 0
    assert subprocess.run(
        [
            "/usr/bin/bash",
            "-c",
            f"set -euo pipefail\n{reset_fn}\nreset_clock_baseline_state desktop \"$1\" \"$2\"\n",
            "t",
            str(p2["snap_cfg"]),
            FAKEZFS_BIN,
        ],
        env=env_reset2, check=False,
    ).returncode == 0
    assert read_json(p2["host_state_dir"] / "desktop.json")["last_snapshot_creation"] is None
    p2["report_path"].unlink()
    assert run_snap(p2, now_ts=t_recover).returncode == 0
    snaps_p2 = fakezfs.load_state(str(p2["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    assert len(snaps_p2) == 2 and any(s["name"] == ren2 and "vault" in s["holds"] for s in snaps_p2)
    rep_p2 = read_json(p2["report_path"])
    assert rep_p2["status"] == "backed_up" and rep_p2["ok"] is True and rep_p2["host_time"].startswith("2026-")


def test_r15_item1_clock_jump_2126_and_same_boot_5d_jump_set_prune_hold_and_keep_history(
    tmp_path: Path,
) -> None:
    """Round 15 blocker #1 (review-snap12 #1 counterexamples):
    1) Existing 2026 normal snapshot, wall jumps to 2126 while boottime only advances 10m (same boot) ->
       MUST set prune_hold, keep 2026 snapshot & vault hold untouched (0 destroy/release), report partial + clock warning!
    2) Two same-day complete snapshots, real boottime advances only 3 days while wall jumps +8 days (5 days fast) ->
       MUST set prune_hold, keep BOTH Day 0 complete snapshots & holds untouched, report partial + clock warning!
    """
    t0 = 1797150000  # 2026-12-13 09:00
    boot0 = 10000

    # Counterexample A: 2026 -> 2126 forward jump with existing history snapshot!
    p_a = setup_single_snap_env(tmp_path / "jump_2126", min_interval_minutes=10)
    (p_a["remote_data"] / "projects" / "app.py").write_text("v1_2026\n", encoding="utf-8")
    r_a1 = run_snap(p_a, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)})
    assert r_a1.returncode == 0, r_a1.stderr
    snaps_a1 = fakezfs.load_state(str(p_a["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    assert len(snaps_a1) == 1
    orig_2026 = snaps_a1[0]["name"]

    t_2126 = t0 + 100 * 365 * 86400
    (p_a["remote_data"] / "projects" / "app.py").write_text("v2_2126\n", encoding="utf-8")
    r_a2 = run_snap(p_a, now_ts=t_2126, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 600)})
    assert r_a2.returncode != 0
    zfs_a2 = fakezfs.load_state(str(p_a["zfs_state"]))
    snaps_a2 = {s["name"]: s for s in zfs_a2["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert orig_2026 in snaps_a2, "2026 history snapshot MUST NOT be pruned on 2126 clock jump!"
    assert "vault" in snaps_a2[orig_2026]["holds"]
    assert len(snaps_a2) == 2
    assert not any(c[0] in ("destroy", "release") for c in zfs_a2["history"])
    st_a2 = read_json(p_a["host_state"])
    assert isinstance(st_a2.get("prune_hold"), dict) and st_a2["prune_hold"].get("reason")
    rep_a2 = read_json(p_a["report_path"])
    assert rep_a2["status"] == "partial" and rep_a2["ok"] is False
    assert "宿主机时钟可能跳变，已暂停清理，需人工确认" in rep_a2["errors"]

    # Counterexample B: Two same-day complete snapshots, real elapsed 3 days (boottime +3d), wall jumped +8d (5 days fast)!
    p_b = setup_single_snap_env(tmp_path / "jump_5d_fast", min_interval_minutes=10)
    (p_b["remote_data"] / "projects" / "app.py").write_text("day0_a\n", encoding="utf-8")
    assert run_snap(p_b, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)}).returncode == 0
    (p_b["remote_data"] / "projects" / "app.py").write_text("day0_b\n", encoding="utf-8")
    assert run_snap(p_b, now_ts=t0 + 3600, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 3600)}).returncode == 0
    snaps_b0 = [
        s["name"]
        for s in fakezfs.load_state(str(p_b["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    ]
    assert len(snaps_b0) == 2

    # Real time passed 3 days, but wall clock jumped +8 days (5 days fast -> would trigger Day 8 thinning!)
    (p_b["remote_data"] / "projects" / "app.py").write_text("day3_wall_day8\n", encoding="utf-8")
    r_b3 = run_snap(
        p_b,
        now_ts=t0 + 3600 + 8 * 86400,
        extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 3600 + 3 * 86400)},
    )
    assert r_b3.returncode != 0
    zfs_b3 = fakezfs.load_state(str(p_b["zfs_state"]))
    snaps_b3 = {s["name"]: s for s in zfs_b3["datasets"]["vault/sources/desktop"]["snapshots"]}
    for old_name in snaps_b0:
        assert old_name in snaps_b3, f"earlier Day 0 complete snapshot {old_name} was wrongly pruned!"
        assert "vault" in snaps_b3[old_name]["holds"]
    assert len(snaps_b3) == 3
    assert not any(c[0] in ("destroy", "release") for c in zfs_b3["history"])
    assert isinstance(read_json(p_b["host_state"]).get("prune_hold"), dict)
    rep_b3 = read_json(p_b["report_path"])
    assert rep_b3["status"] == "partial" and rep_b3["ok"] is False
    assert "宿主机时钟可能跳变，已暂停清理，需人工确认" in rep_b3["errors"]


def test_r15_item1_cross_reboot_gt_3d_approve_clock_ntp_unsynced_and_max_prune_6(
    tmp_path: Path,
) -> None:
    """Round 15 ruling #1 complete behavior:
    1) Cross-reboot delta_wall > 3 days -> sets persistent prune_hold; subsequent normal runs keep holding until
       `code-vault-snap approve-clock --source desktop` clears prune_hold & records new baseline, then cleanup resumes!
    2) NTP not synchronized (`no` or timedatectl error) -> skips cleanup for THIS round ONLY (NO prune_hold!);
       next round when NTP is `yes`, cleanup runs automatically without approve-clock!
    3) Hard delete cap MAX_PRUNE_PER_RUN == 6: with 10 expired snapshots, Round 1 deletes exactly 6, Round 2 deletes remaining 4!
    """
    t0 = 1797150000
    boot0 = 5000

    # 1) Cross-reboot > 3 days -> prune_hold -> stays held -> approve-clock -> resumes cleanup!
    p_rb = setup_single_snap_env(tmp_path / "reboot_gt3d", min_interval_minutes=10)
    (p_rb["remote_data"] / "projects" / "a.py").write_text("d0_1\n", encoding="utf-8")
    assert run_snap(p_rb, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)}).returncode == 0
    (p_rb["remote_data"] / "projects" / "a.py").write_text("d0_2\n", encoding="utf-8")
    assert run_snap(p_rb, now_ts=t0 + 1800, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 1800)}).returncode == 0
    d0_snaps = [
        s["name"]
        for s in fakezfs.load_state(str(p_rb["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    ]
    assert len(d0_snaps) == 2

    # Reboot (new boot_id) + wall jumped +8 days (> 3 days!)
    p_rb["boot_id_file"].write_text("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee\n", encoding="utf-8")
    t_d8 = t0 + 8 * 86400 + 3600
    (p_rb["remote_data"] / "projects" / "a.py").write_text("d8_reboot\n", encoding="utf-8")
    r_rb = run_snap(p_rb, now_ts=t_d8, extra_env={"CODE_VAULT_BOOTTIME": "400"})
    assert r_rb.returncode != 0
    assert isinstance(read_json(p_rb["host_state"]).get("prune_hold"), dict)
    assert len(fakezfs.load_state(str(p_rb["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]) == 3
    rep_rb = read_json(p_rb["report_path"])
    assert rep_rb["status"] == "partial" and "宿主机时钟可能跳变，已暂停清理，需人工确认" in rep_rb["errors"]

    # Another normal run 30m later on same boot_id STILL does NOT prune because prune_hold persists!
    (p_rb["remote_data"] / "projects" / "a.py").write_text("d8_still_held\n", encoding="utf-8")
    r_still = run_snap(p_rb, now_ts=t_d8 + 1800, extra_env={"CODE_VAULT_BOOTTIME": "2200"})
    assert r_still.returncode != 0
    assert len(fakezfs.load_state(str(p_rb["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]) == 4
    assert read_json(p_rb["report_path"])["status"] == "partial"

    # Explicit admin command: approve-clock clears prune_hold and records current baseline (no snapshots deleted!)
    r_app = run_snap(
        p_rb,
        now_ts=t_d8 + 2000,
        argv=["approve-clock", "--source", "desktop"],
        extra_env={"CODE_VAULT_BOOTTIME": "2400"},
    )
    assert r_app.returncode == 0, r_app.stderr
    st_app = read_json(p_rb["host_state"])
    assert st_app["prune_hold"] is None
    assert st_app["clock_baseline"]["boot_id"] == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    assert len(fakezfs.load_state(str(p_rb["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]) == 4

    # Next normal run resumes cleanup (prunes earlier Day 0 snapshot) and returns backed_up!
    (p_rb["remote_data"] / "projects" / "a.py").write_text("d8_after_approve\n", encoding="utf-8")
    r_resumed = run_snap(p_rb, now_ts=t_d8 + 3600, extra_env={"CODE_VAULT_BOOTTIME": "4000"})
    assert r_resumed.returncode == 0, r_resumed.stderr
    snaps_resumed = [
        s["name"]
        for s in fakezfs.load_state(str(p_rb["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    ]
    assert d0_snaps[0] not in snaps_resumed and d0_snaps[1] in snaps_resumed
    assert read_json(p_rb["report_path"])["status"] == "backed_up"

    # 2) NTP not synchronized -> skips cleanup this round ONLY, does NOT set prune_hold; next NTP=yes cleans up!
    p_ntp = setup_single_snap_env(tmp_path / "ntp_unsync", min_interval_minutes=10)
    (p_ntp["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
    assert run_snap(p_ntp, now_ts=t0).returncode == 0
    (p_ntp["remote_data"] / "projects" / "a.py").write_text("v2\n", encoding="utf-8")
    assert run_snap(p_ntp, now_ts=t0 + 1800).returncode == 0

    (p_ntp["remote_data"] / "projects" / "a.py").write_text("v3_no_ntp\n", encoding="utf-8")
    r_nontp = run_snap(p_ntp, now_ts=t0 + 8 * 86400 + 3600, extra_env={"FAKE_NTP_SYNC": "no"})
    assert r_nontp.returncode == 0, r_nontp.stderr
    assert read_json(p_ntp["host_state"]).get("prune_hold") is None
    assert len(fakezfs.load_state(str(p_ntp["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]) == 3

    # Also test timedatectl non-zero exit -> still skips cleanup, no prune_hold!
    (p_ntp["remote_data"] / "projects" / "a.py").write_text("v4_ntp_err\n", encoding="utf-8")
    r_ntperr = run_snap(p_ntp, now_ts=t0 + 8 * 86400 + 5400, extra_env={"FAKE_NTP_RC": "1"})
    assert r_ntperr.returncode == 0, r_ntperr.stderr
    assert read_json(p_ntp["host_state"]).get("prune_hold") is None
    assert len(fakezfs.load_state(str(p_ntp["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]) == 4

    # Once NTP returns yes -> cleanup runs automatically without approve-clock!
    (p_ntp["remote_data"] / "projects" / "a.py").write_text("v5_ntp_yes\n", encoding="utf-8")
    r_ntpyes = run_snap(p_ntp, now_ts=t0 + 8 * 86400 + 7200, extra_env={"FAKE_NTP_SYNC": "yes"})
    assert r_ntpyes.returncode == 0, r_ntpyes.stderr
    # Earlier Day 0 snap pruned -> 4 remaining (1 Day 0 + 3 Day 8)
    assert len(fakezfs.load_state(str(p_ntp["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]) == 4

    # 3) MAX_PRUNE_PER_RUN == 6: 10 expired (>35d) snapshots -> Round 1 deletes 6, Round 2 deletes remaining 4!
    snap_mod = load_script_module(Path(CODE_VAULT_SNAP_BIN), "snap_r15_cap_mod")
    assert snap_mod.MAX_PRUNE_PER_RUN == 6

    p_cap = setup_single_snap_env(tmp_path / "max_prune_6", min_interval_minutes=10)
    (p_cap["remote_data"] / "projects" / "a.py").write_text("cap1\n", encoding="utf-8")
    zfs_cap = fakezfs.load_state(str(p_cap["zfs_state"]))
    cap_recs: dict[str, Any] = {}
    for i in range(10):
        ts_old = t0 - (45 - i) * 86400
        sname = f"code-202610{i + 1:02d}-100000"
        fakezfs.add_snapshot(
            zfs_cap,
            "vault/sources/desktop",
            sname,
            creation=ts_old,
            guid=f"GCAP{i:02d}",
            createtxg=100 + i,
            holds={"vault": ts_old},
            properties={"codevault:complete": "1", "codevault:run_id": f"rcap_{i:02d}"},
        )
        cap_recs[sname] = {
            "name": sname,
            "creation": ts_old,
            "createtxg": 100 + i,
            "guid": f"GCAP{i:02d}",
            "run_id": f"rcap_{i:02d}",
            "complete": True,
            "held": True,
        }
    fakezfs.save_state(str(p_cap["zfs_state"]), zfs_cap)
    write_json(
        p_cap["host_state"],
        {
            "snapshots": cap_recs,
            "last_snapshot_creation": t0 - 36 * 86400,
            "clock_baseline": {
                "wall_time": t0 - 600,
                "boottime": (t0 - 1700000000) - 600,
                "boot_id": "11111111-2222-3333-4444-555555555555",
            },
            "prune_hold": None,
        },
    )

    r_c1 = run_snap(p_cap, now_ts=t0)
    assert r_c1.returncode == 0, r_c1.stderr
    zfs_c1 = fakezfs.load_state(str(p_cap["zfs_state"]))
    destroys_c1 = [c for c in zfs_c1["history"] if c[0] == "destroy"]
    assert len(destroys_c1) == 6
    # 10 old - 6 deleted + 1 new = 5 snapshots remaining
    assert len(zfs_c1["datasets"]["vault/sources/desktop"]["snapshots"]) == 5

    (p_cap["remote_data"] / "projects" / "a.py").write_text("cap2\n", encoding="utf-8")
    r_c2 = run_snap(p_cap, now_ts=t0 + 1800)
    assert r_c2.returncode == 0, r_c2.stderr
    zfs_c2 = fakezfs.load_state(str(p_cap["zfs_state"]))
    destroys_c2 = [c for c in zfs_c2["history"] if c[0] == "destroy"]
    assert len(destroys_c2) == 10  # 6 + remaining 4
    assert len(zfs_c2["datasets"]["vault/sources/desktop"]["snapshots"]) == 2


def test_r15_item2_readme_reset_script_verifies_isolation_and_item3_run_source_no_prune(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Round 15 blocker #2 & item #3:
    1) README `reset_clock_baseline_state` MUST reject and leave host state UNCHANGED when:
       - target `@clock-anomaly-*` snapshot is missing;
       - GUID does not match original record;
       - creation timestamp does not match original record;
       - `vault` hold is missing (checked via `zfs holds`).
    2) `code-vault-snap run --source desktop --no-prune` ONLY processes `desktop`, skips cleanup on `desktop`,
       and NEVER syncs or prunes `laptop` (even if `laptop` has 40-day expired snapshots)!
    3) README Section 8 uses `code-vault-snap run --source ... --no-prune`, `approve-clock`, and `sync-state.json`.
    """
    readme = (SYSTEM_DIR / "README.md").read_text(encoding="utf-8")
    sec8 = readme.split("## 八、时钟异常的恢复", 1)[1]
    assert "code-vault-snap run --source" in sec8 and "--no-prune" in sec8
    assert "code-vault-snap approve-clock --source" in sec8
    assert "sync-state.json" in sec8
    assert "/var/lib/code-vault-sync/<name>/state.json" not in sec8

    reset_fn = sec8.split("# BEGIN reset_clock_baseline_state", 1)[1].split(
        "# END reset_clock_baseline_state", 1
    )[0]

    t_now = 1797150000
    t_future = t_now + 100 * 365 * 86400
    orig_snap = "code-21261213-120000"
    iso_snap = "clock-anomaly-21261213-120000"

    def run_reset_case(case_name: str, zfs_mutator: Any) -> tuple[subprocess.CompletedProcess[str], bytes, bytes, list[Path]]:
        case_dir = tmp_path / case_name
        case_dir.mkdir()
        st_dir = case_dir / "state"
        st_dir.mkdir()
        zfs_st_path = case_dir / "zfs.json"
        zst = fakezfs.init_state(str(zfs_st_path))
        fakezfs.add_dataset(zst, "vault/sources/desktop", mountpoint=str(case_dir / "mnt"), mounted="yes")
        zfs_mutator(zst)
        fakezfs.save_state(str(zfs_st_path), zst)

        snap_cfg = case_dir / "snap.json"
        write_json(
            snap_cfg,
            {
                "host_state_dir": str(st_dir),
                "sources": {"desktop": {"dataset": "vault/sources/desktop"}},
            },
        )
        host_st_path = st_dir / "desktop.json"
        write_json(
            host_st_path,
            {
                "snapshots": {
                    orig_snap: {
                        "name": orig_snap,
                        "creation": t_future,
                        "createtxg": 105,
                        "guid": "GUID_FUTURE_105",
                        "run_id": "run_f105",
                        "complete": True,
                        "held": True,
                    }
                },
                "last_snapshot_creation": t_future,
                "last_attempt_ts": t_future,
                "last_throttled_at": None,
                "pending_report": None,
                "unreachable_since_last_report": {"count": 0, "first": None, "last": None},
            },
        )
        before_bytes = host_st_path.read_bytes()
        proc = subprocess.run(
            [
                "/usr/bin/bash",
                "-c",
                f"set -euo pipefail\n{reset_fn}\nreset_clock_baseline_state desktop \"$1\" \"$2\"\n",
                "t",
                str(snap_cfg),
                FAKEZFS_BIN,
            ],
            env={"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(zfs_st_path), "CODE_VAULT_NOW": str(t_now)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        after_bytes = host_st_path.read_bytes()
        baks = list(st_dir.glob("desktop.json.clock-bak.*"))
        return proc, before_bytes, after_bytes, baks

    # Case 2a: Target @clock-anomaly-* snapshot is MISSING -> MUST fail, state untouched!
    proc_miss, b_m, a_m, baks_m = run_reset_case("missing_iso", lambda _z: None)
    assert proc_miss.returncode != 0
    assert b_m == a_m and baks_m == []

    # Case 2b: Target exists, but GUID mismatch -> MUST fail, state untouched!
    proc_guid, b_g, a_g, baks_g = run_reset_case(
        "wrong_guid",
        lambda z: fakezfs.add_snapshot(
            z, "vault/sources/desktop", iso_snap, creation=t_future, guid="WRONG_GUID", createtxg=105, holds={"vault": t_future}
        ),
    )
    assert proc_guid.returncode != 0 and "guid" in proc_guid.stderr.lower()
    assert b_g == a_g and baks_g == []

    # Case 2c: Target exists with right GUID & creation, but MISSING `vault` hold -> MUST fail, state untouched!
    proc_hold, b_h, a_h, baks_h = run_reset_case(
        "missing_hold",
        lambda z: fakezfs.add_snapshot(
            z, "vault/sources/desktop", iso_snap, creation=t_future, guid="GUID_FUTURE_105", createtxg=105, holds={}
        ),
    )
    assert proc_hold.returncode != 0 and "hold" in proc_hold.stderr.lower()
    assert b_h == a_h and baks_h == []

    # Case 2d: Target exists with right GUID & hold, but creation mismatch -> MUST fail, state untouched!
    proc_cr, b_c, a_c, baks_c = run_reset_case(
        "wrong_creation",
        lambda z: fakezfs.add_snapshot(
            z, "vault/sources/desktop", iso_snap, creation=t_future + 1, guid="GUID_FUTURE_105", createtxg=105, holds={"vault": t_future}
        ),
    )
    assert proc_cr.returncode != 0 and "creation" in proc_cr.stderr.lower()
    assert b_c == a_c and baks_c == []

    # Case 2e: All 4 checks match -> succeeds!
    proc_ok, _b_ok, a_ok, baks_ok = run_reset_case(
        "all_valid",
        lambda z: fakezfs.add_snapshot(
            z, "vault/sources/desktop", iso_snap, creation=t_future, guid="GUID_FUTURE_105", createtxg=105, holds={"vault": t_future}
        ),
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    assert len(baks_ok) == 1
    assert json.loads(a_ok.decode("utf-8"))["snapshots"] == {}

    # 3) Item 3: Two-host `run --source desktop --no-prune` ONLY syncs desktop & prunes NEITHER desktop NOR laptop!
    ctx = setup_host_driven_env(
        tmp_path / "run_noprune_two_hosts",
        [
            {"name": "desktop", "host": "10.0.0.176", "port": 22, "rrsync_root": "/data", "vault_dirs": ["/data/projects"]},
            {"name": "laptop", "host": "10.0.0.180", "port": 2222, "rrsync_root": "/home/alice", "vault_dirs": ["/home/alice/code"]},
        ],
        min_interval_minutes=10,
    )
    (ctx["sources"]["desktop"]["remote_data"] / "projects" / "d.py").write_text("d1\n", encoding="utf-8")
    (ctx["sources"]["laptop"]["remote_data"] / "code" / "l.py").write_text("l1\n", encoding="utf-8")

    # Pre-seed 40-day expired snapshots on BOTH desktop and laptop!
    z2 = fakezfs.load_state(str(ctx["zfs_state"]))
    for sname_src, ds_name, txg_i in (("desktop", "vault/sources/desktop", 101), ("laptop", "vault/sources/laptop", 201)):
        ts_old = t_now - 40 * 86400
        old_s = f"code-20261101-0{txg_i % 10}0000"
        fakezfs.add_snapshot(
            z2, ds_name, old_s, creation=ts_old, guid=f"G_{sname_src}", createtxg=txg_i,
            holds={"vault": ts_old}, properties={"codevault:complete": "1", "codevault:run_id": f"r_{sname_src}"},
        )
        write_json(
            ctx["sources"][sname_src]["host_state"],
            {
                "snapshots": {
                    old_s: {
                        "name": old_s, "creation": ts_old, "createtxg": txg_i,
                        "guid": f"G_{sname_src}", "run_id": f"r_{sname_src}", "complete": True, "held": True,
                    }
                },
                "last_snapshot_creation": ts_old,
                "clock_baseline": {
                    "wall_time": t_now - 600,
                    "boottime": (t_now - 1700000000) - 600,
                    "boot_id": "11111111-2222-3333-4444-555555555555",
                },
                "prune_hold": None,
            },
        )
    fakezfs.save_state(str(ctx["zfs_state"]), z2)

    rc_np, _o_np, e_np = run_snap_multi(
        monkeypatch, capsys, ctx, now_ts=t_now, argv=["run", "--source", "desktop", "--no-prune"]
    )
    assert rc_np == 0, e_np
    z2_after = fakezfs.load_state(str(ctx["zfs_state"]))
    # Desktop got a fresh snapshot (1 -> 2), ZERO snapshots destroyed!
    assert len(z2_after["datasets"]["vault/sources/desktop"]["snapshots"]) == 2
    # Laptop was NOT touched at all (still 1 expired snapshot, 0 pct calls for laptop)!
    assert len(z2_after["datasets"]["vault/sources/laptop"]["snapshots"]) == 1
    assert not any(c[0] in ("destroy", "release") for c in z2_after["history"])
    pct_calls = [json.loads(ln) for ln in ctx["pct_log"].read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert all(c["source"] == "desktop" for c in pct_calls)
    assert read_json(ctx["sources"]["desktop"]["report_path"])["status"] == "backed_up"


def test_r16_bug1_same_round_clock_jump_after_baseline_and_during_ntp_and_before_release_destroy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Round 16 #1 (review-snap13 TRACE 22 & 24):
    1A) Wall jumps +100y or +5d RIGHT AFTER clock_baseline is persisted in the same round ->
        MUST NOT prune oldest snapshot (uses verified_wall + re-checks drift > 60s), sets prune_hold, reports partial!
    1B) Wall jumps +100y DURING timedatectl check -> MUST NOT persist jumped baseline or prune, sets prune_hold!
    1C) Wall jumps +120s (>60s) mid-cleanup right before `zfs release` -> MUST stop before release/destroy, set prune_hold!
    """
    t0 = 1797150000
    day = 86400

    # 1A) Exact TRACE 24 repro: (+100y after 1200s, and +5d after 3d with two Day 0 snaps)
    for tag, extra_jump, elapsed in (("jump_100y", 36524 * day, 1200), ("jump_5d", 5 * day, 3 * day)):
        p = setup_single_snap_env(tmp_path / tag, min_interval_minutes=10)
        (p["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
        assert run_snap(p, now_ts=t0).returncode == 0
        if extra_jump == 5 * day:
            (p["remote_data"] / "projects" / "app.py").write_text("v2\n", encoding="utf-8")
            assert run_snap(p, now_ts=t0 + 1200).returncode == 0
            t_cur = t0 + 1200 + elapsed
        else:
            t_cur = t0 + elapsed
        orig_oldest = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][0]["name"]

        (p["remote_data"] / "projects" / "app.py").write_text("v3\n", encoding="utf-8")
        boot_cur = t_cur - 1700000000
        env = _build_snap_env(p, t_cur, extra_env={"CODE_VAULT_BOOTTIME": str(boot_cur)})
        with monkeypatch.context() as mp:
            for k, v in env.items():
                mp.setenv(k, v)
            snap_mod = load_script_module(Path(CODE_VAULT_SNAP_BIN), f"snap_r16_1a_{tag}")
            clock_box = {"now": float(t_cur)}
            orig_save = snap_mod.save_host_state

            def _jump_after_baseline(sp: str, st: dict[str, Any]) -> None:
                orig_save(sp, st)
                cb = st.get("clock_baseline")
                if clock_box["now"] == float(t_cur) and isinstance(cb, dict) and cb.get("wall_time") == float(t_cur):
                    clock_box["now"] = float(t_cur + extra_jump)

            mp.setattr(snap_mod.cvc, "get_now", lambda: clock_box["now"])
            mp.setattr(snap_mod, "save_host_state", _jump_after_baseline)
            rc = snap_mod.main([])
            capsys.readouterr()

        assert clock_box["now"] == float(t_cur + extra_jump)
        assert rc != 0
        zfs_after = fakezfs.load_state(str(p["zfs_state"]))
        snaps_after = {s["name"]: s for s in zfs_after["datasets"]["vault/sources/desktop"]["snapshots"]}
        assert orig_oldest in snaps_after, f"{tag}: oldest snapshot {orig_oldest} was wrongly destroyed!"
        assert "vault" in snaps_after[orig_oldest]["holds"]
        assert not any(c[0] in ("release", "destroy") for c in zfs_after["history"])
        assert isinstance(read_json(p["host_state"]).get("prune_hold"), dict)
        rep = read_json(p["report_path"])
        assert rep["status"] == "partial" and rep["ok"] is False
        assert "宿主机时钟可能跳变，已暂停清理，需人工确认" in rep["errors"]

    # 1B) Exact TRACE 22 `jump_at_ntp`: wall jumps +100y DURING check_ntp_synchronized -> prune_hold, 0 deletes!
    p_ntp = setup_single_snap_env(tmp_path / "jump_at_ntp", min_interval_minutes=10)
    (p_ntp["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    assert run_snap(p_ntp, now_ts=t0).returncode == 0
    orig_ntp = fakezfs.load_state(str(p_ntp["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][0]["name"]

    t_n2 = t0 + 1200
    (p_ntp["remote_data"] / "projects" / "app.py").write_text("v2\n", encoding="utf-8")
    env_n = _build_snap_env(p_ntp, t_n2, extra_env={"CODE_VAULT_BOOTTIME": str(t_n2 - 1700000000)})
    with monkeypatch.context() as mp:
        for k, v in env_n.items():
            mp.setenv(k, v)
        snap_mod = load_script_module(Path(CODE_VAULT_SNAP_BIN), "snap_r16_1b_ntp")
        clock_box = {"now": float(t_n2)}

        def _ntp_with_jump(_bin: str) -> tuple[bool, str | None]:
            clock_box["now"] = float(t_n2 + 36524 * day)
            return True, None

        mp.setattr(snap_mod.cvc, "get_now", lambda: clock_box["now"])
        mp.setattr(snap_mod, "check_ntp_synchronized", _ntp_with_jump)
        rc_n = snap_mod.main([])
        capsys.readouterr()

    assert rc_n != 0
    zfs_n = fakezfs.load_state(str(p_ntp["zfs_state"]))
    assert any(s["name"] == orig_ntp and "vault" in s["holds"] for s in zfs_n["datasets"]["vault/sources/desktop"]["snapshots"])
    assert not any(c[0] in ("release", "destroy") for c in zfs_n["history"])
    assert isinstance(read_json(p_ntp["host_state"]).get("prune_hold"), dict)
    assert read_json(p_ntp["report_path"])["status"] == "partial"

    # 1C) Mid-cleanup jump (+120s > 60s) right before `release` on Day 8 -> stops BEFORE release & destroy, sets prune_hold!
    p_mid = setup_single_snap_env(tmp_path / "jump_mid_cleanup", min_interval_minutes=10)
    (p_mid["remote_data"] / "projects" / "app.py").write_text("d0_1\n", encoding="utf-8")
    assert run_snap(p_mid, now_ts=t0).returncode == 0
    (p_mid["remote_data"] / "projects" / "app.py").write_text("d0_2\n", encoding="utf-8")
    assert run_snap(p_mid, now_ts=t0 + 1800).returncode == 0
    d0_oldest = fakezfs.load_state(str(p_mid["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][0]["name"]

    t_d8 = t0 + 8 * day + 3600
    (p_mid["remote_data"] / "projects" / "app.py").write_text("d8\n", encoding="utf-8")
    env_m = _build_snap_env(p_mid, t_d8, extra_env={"CODE_VAULT_BOOTTIME": str(t_d8 - 1700000000)})
    with monkeypatch.context() as mp:
        for k, v in env_m.items():
            mp.setenv(k, v)
        snap_mod = load_script_module(Path(CODE_VAULT_SNAP_BIN), "snap_r16_1c_mid")
        clock_box = {"now": float(t_d8)}
        orig_get_holds = snap_mod.get_snapshot_holds

        def _jump_before_release(zb: str, full_s: str) -> tuple[set[str], str | None]:
            res = orig_get_holds(zb, full_s)
            if full_s.endswith("@" + d0_oldest):
                clock_box["now"] = float(t_d8 + 120)  # +120s > 60s drift right before release!
            return res

        mp.setattr(snap_mod.cvc, "get_now", lambda: clock_box["now"])
        mp.setattr(snap_mod, "get_snapshot_holds", _jump_before_release)
        rc_m = snap_mod.main([])
        capsys.readouterr()

    assert rc_m != 0
    zfs_m = fakezfs.load_state(str(p_mid["zfs_state"]))
    snaps_m = {s["name"]: s for s in zfs_m["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert d0_oldest in snaps_m and "vault" in snaps_m[d0_oldest]["holds"]
    assert not any(c[0] in ("release", "destroy") for c in zfs_m["history"])
    assert isinstance(read_json(p_mid["host_state"]).get("prune_hold"), dict)
    assert read_json(p_mid["report_path"])["status"] == "partial"


def test_r16_bug2_ntp_off_clock_jump_not_absorbed_on_resync(tmp_path: Path) -> None:
    """Round 16 #2 (review-snap13 TRACE 22 'NTP resync'):
    1) Starting with NTP=no across multiple rounds, then wall jumps +2 days (only 1200s boottime) as NTP becomes yes ->
       MUST NOT absorb jump into missing baseline; MUST set prune_hold, delete 0 snapshots, report partial!
    2) Slow cumulative drift during NTP=no (+400s on round 1, +400s on round 2 when NTP=yes -> 800s > 600s) ->
       because NTP=no never advances existing baseline, cumulative drift MUST be caught & set prune_hold!
    """
    t0 = 1797150000
    day = 86400
    boot0 = 50000

    # 2A) Exact TRACE 22 'NTP resync' scenario!
    p = setup_single_snap_env(tmp_path / "ntp_resync_jump", min_interval_minutes=10)
    t_cur = t0
    b_cur = boot0
    (p["remote_data"] / "projects" / "a.py").write_text("r0\n", encoding="utf-8")
    assert run_snap(p, now_ts=t_cur, extra_env={"CODE_VAULT_BOOTTIME": str(b_cur), "FAKE_NTP_SYNC": "no"}).returncode == 0
    t_cur += 1200
    b_cur += 1200
    (p["remote_data"] / "projects" / "a.py").write_text("r1\n", encoding="utf-8")
    assert run_snap(p, now_ts=t_cur, extra_env={"CODE_VAULT_BOOTTIME": str(b_cur), "FAKE_NTP_SYNC": "no"}).returncode == 0
    for idx in range(3):
        t_cur += 2 * day
        b_cur += 2 * day
        (p["remote_data"] / "projects" / "a.py").write_text(f"r_d{idx}\n", encoding="utf-8")
        assert run_snap(p, now_ts=t_cur, extra_env={"CODE_VAULT_BOOTTIME": str(b_cur), "FAKE_NTP_SYNC": "no"}).returncode == 0

    snaps_before = [s["name"] for s in fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]]
    assert len(snaps_before) == 5

    # Now boottime advances only 1200s, while wall jumps +2 days AND NTP becomes yes!
    b_cur += 1200
    t_cur += 2 * day
    (p["remote_data"] / "projects" / "a.py").write_text("r_resync_jump\n", encoding="utf-8")
    r_resync = run_snap(p, now_ts=t_cur, extra_env={"CODE_VAULT_BOOTTIME": str(b_cur), "FAKE_NTP_SYNC": "yes"})
    assert r_resync.returncode != 0
    zfs_after = fakezfs.load_state(str(p["zfs_state"]))
    assert len(zfs_after["datasets"]["vault/sources/desktop"]["snapshots"]) == 6
    assert not any(c[0] in ("release", "destroy") for c in zfs_after["history"])
    assert isinstance(read_json(p["host_state"]).get("prune_hold"), dict)
    rep = read_json(p["report_path"])
    assert rep["status"] == "partial" and rep["ok"] is False
    assert "宿主机时钟可能跳变，已暂停清理，需人工确认" in rep["errors"]

    # 2B) Cumulative drift across NTP=no (+400s then +400s -> 800s > 600s) MUST NOT be absorbed by NTP=no advancing baseline!
    p2 = setup_single_snap_env(tmp_path / "ntp_off_creep", min_interval_minutes=10)
    (p2["remote_data"] / "projects" / "a.py").write_text("c0\n", encoding="utf-8")
    assert run_snap(p2, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0), "FAKE_NTP_SYNC": "yes"}).returncode == 0
    # Round 1 (NTP=no): boottime +1200, wall +1600 (+400s drift, <=600s, baseline MUST NOT advance!)
    (p2["remote_data"] / "projects" / "a.py").write_text("c1\n", encoding="utf-8")
    assert run_snap(p2, now_ts=t0 + 1600, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 1200), "FAKE_NTP_SYNC": "no"}).returncode == 0
    assert read_json(p2["host_state"])["clock_baseline"]["wall_time"] == t0
    # Round 2 (NTP=yes): boottime +1200 more, wall +1600 more -> cumulative drift +800s > 600s -> MUST set prune_hold!
    (p2["remote_data"] / "projects" / "a.py").write_text("c2\n", encoding="utf-8")
    r_c2 = run_snap(p2, now_ts=t0 + 3200, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 2400), "FAKE_NTP_SYNC": "yes"})
    assert r_c2.returncode != 0
    assert isinstance(read_json(p2["host_state"]).get("prune_hold"), dict)
    assert read_json(p2["report_path"])["status"] == "partial"


def test_r16_bug3_state_zfs_inconsistency_fails_even_with_ntp_off_and_no_prune(tmp_path: Path) -> None:
    """Round 16 #3 (review-snap13 TRACE 23):
    State-vs-ZFS consistency (missing snapshot, GUID/creation mismatch, missing live `vault` hold) MUST be checked
    on EVERY round independent of pruning, NTP=no, and `--no-prune`; inconsistency MUST report `failed` (never `backed_up`).
    """
    t0 = 1797150000

    # 3A) Out-of-band renamed snapshot (missing from ZFS `@code-*`) fails on normal, NTP=no, AND `--no-prune`!
    for mode in ("normal", "ntpoff", "no_prune"):
        p = setup_single_snap_env(tmp_path / f"inconsist_{mode}", min_interval_minutes=10)
        (p["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
        assert run_snap(p, now_ts=t0).returncode == 0
        orig_snap = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][0]["name"]
        r_ren = subprocess.run(
            [FAKEZFS_BIN, "rename", f"vault/sources/desktop@{orig_snap}", f"vault/sources/desktop@clock-anomaly-{orig_snap[5:]}"],
            env={"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(p["zfs_state"])},
            check=False,
        )
        assert r_ren.returncode == 0

        (p["remote_data"] / "projects" / "a.py").write_text("v2\n", encoding="utf-8")
        extra = {"FAKE_NTP_SYNC": "no"} if mode == "ntpoff" else None
        argv = ["run", "--source", "desktop", "--no-prune"] if mode == "no_prune" else None
        res = run_snap(p, now_ts=t0 + 1200, argv=argv, extra_env=extra)
        assert res.returncode != 0, f"{mode}: inconsistent state MUST exit non-zero!"
        rep = read_json(p["report_path"])
        assert rep["status"] == "failed" and rep["ok"] is False, f"{mode}: got {rep['status']}"
        assert not any(c[0] == "destroy" for c in fakezfs.load_state(str(p["zfs_state"]))["history"])

    # 3B) Out-of-band `zfs release vault` on existing snapshot (missing live hold) MUST fail even on NTP=no and `--no-prune`!
    for mode in ("ntpoff", "no_prune"):
        p = setup_single_snap_env(tmp_path / f"missing_hold_{mode}", min_interval_minutes=10)
        (p["remote_data"] / "projects" / "a.py").write_text("v1\n", encoding="utf-8")
        assert run_snap(p, now_ts=t0).returncode == 0
        orig_snap = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][0]["name"]
        assert subprocess.run(
            [FAKEZFS_BIN, "release", "vault", f"vault/sources/desktop@{orig_snap}"],
            env={"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(p["zfs_state"])},
            check=False,
        ).returncode == 0

        (p["remote_data"] / "projects" / "a.py").write_text("v2\n", encoding="utf-8")
        extra = {"FAKE_NTP_SYNC": "no"} if mode == "ntpoff" else None
        argv = ["run", "--source", "desktop", "--no-prune"] if mode == "no_prune" else None
        res = run_snap(p, now_ts=t0 + 1200, argv=argv, extra_env=extra)
        assert res.returncode != 0, f"{mode}: missing live vault hold MUST fail!"
        rep = read_json(p["report_path"])
        assert rep["status"] == "failed" and rep["ok"] is False


def test_r16_bug4_readme_late_recovery_reset_and_unrecorded_zfs_snap_bijection(tmp_path: Path) -> None:
    """Round 16 #4 (review-snap13 TRACE 22 'late recovery reset'):
    1) Clock jumps +15m (+900s), snapshot created at t0+2100, clock fixed (-900s -> t0+1200), admin renames
       snapshot to `@clock-anomaly-*`, then waits 17m (+1020s so now = t0+2220 > snap.creation!) before running
       README `reset_clock_baseline_state` -> MUST verify `@clock-anomaly-*` (GUID/creation/hold) and REMOVE the
       renamed entry cleanly (NO dangling record!), and subsequent approve-clock + no-prune + regular run ALL succeed!
    2) Bijection enforcement: `reset_clock_baseline_state` MUST refuse (leaving state untouched) if:
       - an old state record (`creation <= now`) is missing in ZFS with NO `@clock-anomaly-*` counterpart;
       - ZFS has an extra live `@code-*` snapshot missing from host state;
       - a remaining live `@code-*` snapshot in ZFS is missing its `vault` hold!
    """
    readme = (SYSTEM_DIR / "README.md").read_text(encoding="utf-8")
    sec8 = readme.split("## 八、时钟异常的恢复", 1)[1]
    reset_fn = sec8.split("# BEGIN reset_clock_baseline_state", 1)[1].split(
        "# END reset_clock_baseline_state", 1
    )[0]

    # 4A) Exact TRACE 22 'late recovery reset' end-to-end flow!
    t0 = 1797150000
    boot0 = 50000
    p = setup_single_snap_env(tmp_path / "late_reset", min_interval_minutes=10)
    (p["remote_data"] / "projects" / "a.py").write_text("v0\n", encoding="utf-8")
    assert run_snap(p, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)}).returncode == 0
    snap0 = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][0]["name"]

    # Jump +900s (15m fast) after 1200s real boottime -> snap1 created at t0+2100, prune_hold set!
    (p["remote_data"] / "projects" / "a.py").write_text("v1_fast\n", encoding="utf-8")
    r_jump = run_snap(p, now_ts=t0 + 1200 + 900, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 1200)})
    assert r_jump.returncode != 0
    assert isinstance(read_json(p["host_state"]).get("prune_hold"), dict)
    snaps_j = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    snap1 = next(s["name"] for s in snaps_j if s["name"] != snap0)

    # Admin corrects clock (-900s -> t0+1200), renames snap1 -> @clock-anomaly-*, then waits 17m (+1020s -> t0+2220 > t0+2100!)
    iso1 = "clock-anomaly-" + snap1[len("code-") :]
    assert subprocess.run(
        [FAKEZFS_BIN, "rename", f"vault/sources/desktop@{snap1}", f"vault/sources/desktop@{iso1}"],
        env={"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(p["zfs_state"])},
        check=False,
    ).returncode == 0

    t_late = t0 + 1200 + 1020  # t0 + 2220 > snap1.creation (t0 + 2100)!
    boot_late = boot0 + 1200 + 1020
    r_reset = subprocess.run(
        [
            "/usr/bin/bash",
            "-c",
            f"set -euo pipefail\n{reset_fn}\nreset_clock_baseline_state desktop \"$1\" \"$2\"\n",
            "t",
            str(p["snap_cfg"]),
            FAKEZFS_BIN,
        ],
        env={"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(p["zfs_state"]), "CODE_VAULT_NOW": str(t_late)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert r_reset.returncode == 0, r_reset.stderr
    st_after = read_json(p["host_state"])
    assert snap1 not in st_after["snapshots"], "late reset MUST NOT leave dangling snap1 in state!"
    assert set(st_after["snapshots"].keys()) == {snap0}

    # Approve clock, move vault.json, run --no-prune AND next regular run -> BOTH MUST succeed with backed_up!
    assert run_snap(
        p, now_ts=t_late, argv=["approve-clock", "--source", "desktop"], extra_env={"CODE_VAULT_BOOTTIME": str(boot_late)}
    ).returncode == 0
    p["report_path"].unlink()
    (p["remote_data"] / "projects" / "a.py").write_text("v2_rec\n", encoding="utf-8")
    r_np = run_snap(
        p,
        now_ts=t_late + 1200,
        argv=["run", "--source", "desktop", "--no-prune"],
        extra_env={"CODE_VAULT_BOOTTIME": str(boot_late + 1200)},
    )
    assert r_np.returncode == 0, r_np.stderr
    assert read_json(p["report_path"])["status"] == "backed_up"

    (p["remote_data"] / "projects" / "a.py").write_text("v3_reg\n", encoding="utf-8")
    r_reg = run_snap(
        p, now_ts=t_late + 2400, extra_env={"CODE_VAULT_BOOTTIME": str(boot_late + 2400)}
    )
    assert r_reg.returncode == 0, r_reg.stderr
    assert read_json(p["report_path"])["status"] == "backed_up"

    # 4B) Negative bijection cases -> reset_clock_baseline_state MUST refuse & leave host state untouched!
    def run_bijection_case(cname: str, setup_fn: Any) -> tuple[subprocess.CompletedProcess[str], bytes, bytes]:
        cdir = tmp_path / cname
        cdir.mkdir()
        sdir = cdir / "state"
        sdir.mkdir()
        zpath = cdir / "zfs.json"
        zst = fakezfs.init_state(str(zpath))
        fakezfs.add_dataset(zst, "vault/sources/desktop", mountpoint=str(cdir / "mnt"), mounted="yes")
        st_obj: dict[str, Any] = {
            "snapshots": {},
            "last_snapshot_creation": t0,
            "last_attempt_ts": t0,
            "last_throttled_at": None,
            "pending_report": None,
            "unreachable_since_last_report": {"count": 0, "first": None, "last": None},
        }
        setup_fn(zst, st_obj)
        fakezfs.save_state(str(zpath), zst)
        scfg = cdir / "snap.json"
        write_json(scfg, {"host_state_dir": str(sdir), "sources": {"desktop": {"dataset": "vault/sources/desktop"}}})
        hst = sdir / "desktop.json"
        write_json(hst, st_obj)
        before = hst.read_bytes()
        proc = subprocess.run(
            [
                "/usr/bin/bash",
                "-c",
                f"set -euo pipefail\n{reset_fn}\nreset_clock_baseline_state desktop \"$1\" \"$2\"\n",
                "t",
                str(scfg),
                FAKEZFS_BIN,
            ],
            env={"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(zpath), "CODE_VAULT_NOW": str(t0 + 5000)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        return proc, before, hst.read_bytes()

    # 4B-1: Old dangling state entry (creation <= now) with NO @clock-anomaly-* snapshot in ZFS -> REFUSED!
    def _dangling_old(z: dict, s: dict) -> None:
        s["snapshots"]["code-20261213-000000"] = {
            "name": "code-20261213-000000", "creation": t0, "createtxg": 100, "guid": "G100", "complete": True, "held": True
        }

    p_d, b_d, a_d = run_bijection_case("bij_dangling_old", _dangling_old)
    assert p_d.returncode != 0 and b_d == a_d

    # 4B-2: Extra live @code-* snapshot in ZFS missing from state -> REFUSED!
    def _extra_in_zfs(z: dict, s: dict) -> None:
        fakezfs.add_snapshot(z, "vault/sources/desktop", "code-20261213-000000", creation=t0, guid="G100", createtxg=100, holds={"vault": t0})
        fakezfs.add_snapshot(z, "vault/sources/desktop", "code-20261213-001000", creation=t0 + 600, guid="G101", createtxg=101, holds={"vault": t0 + 600})
        s["snapshots"]["code-20261213-000000"] = {
            "name": "code-20261213-000000", "creation": t0, "createtxg": 100, "guid": "G100", "complete": True, "held": True
        }

    p_e, b_e, a_e = run_bijection_case("bij_extra_zfs", _extra_in_zfs)
    assert p_e.returncode != 0 and b_e == a_e

    # 4B-3: Remaining live @code-* snapshot missing `vault` hold in ZFS -> REFUSED!
    def _missing_live_hold(z: dict, s: dict) -> None:
        fakezfs.add_snapshot(z, "vault/sources/desktop", "code-20261213-000000", creation=t0, guid="G100", createtxg=100, holds={})
        s["snapshots"]["code-20261213-000000"] = {
            "name": "code-20261213-000000", "creation": t0, "createtxg": 100, "guid": "G100", "complete": True, "held": True
        }

    p_h, b_h, a_h = run_bijection_case("bij_missing_live_hold", _missing_live_hold)
    assert p_h.returncode != 0 and b_h == a_h
