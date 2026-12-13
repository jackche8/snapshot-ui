"""Tests for system/code-vault-snap (PVE host offline ZFS snapshotter, fakezfs, ZERO network)."""

from __future__ import annotations

import datetime
import fcntl
import json
import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import fakezfs
from conftest import (
    CODE_VAULT_SNAP_BIN,
    FAKELOGGER_BIN,
    SYSTEM_DIR,
    base_env,
    read_json,
    write_json,
)


def make_sync_result(
    run_id: str,
    *,
    now_ts: int = 1797150000,
    synced: bool = True,
    ok: bool = True,
    unreachable: dict[str, Any] | None = None,
    anomalies: list[dict[str, str]] | None = None,
    errors: list[str] | None = None,
    keep_all_days: int | None = 7,
    keep_daily_days: int | None = 30,
) -> dict[str, Any]:
    ts_iso = datetime.datetime.fromtimestamp(now_ts, datetime.timezone.utc).isoformat()
    anoms = list(anomalies or [])
    errs = list(errors or [])
    eff = None
    if keep_all_days is not None and keep_daily_days is not None:
        eff = {
            "dirs": ["/data/projects"],
            "exclude": ["node_modules/"],
            "dir_excludes": {},
            "keep_env": True,
            "respect_gitignore": True,
            "every_minutes": 20,
            "keep_all_days": keep_all_days,
            "keep_daily_days": keep_daily_days,
            "using_fallback_config": False,
        }
    return {
        "schema_version": 1,
        "run_id": run_id,
        "started_at": ts_iso,
        "finished_at": ts_iso,
        "synced": synced,
        "ok": ok,
        "unreachable": unreachable,
        "dirs": (
            {
                "/data/projects": {
                    "files": 10,
                    "deleted_files": 0,
                    "files_transferred": 1,
                    "bytes_transferred": 100,
                    "bytes_received": 120,
                    "rsync_rc": 0,
                }
            }
            if synced
            else {}
        ),
        "anomalies": anoms,
        "stale_subtrees": [],
        "triggered_by_nonce": None,
        "keep_all_days": keep_all_days,
        "keep_daily_days": keep_daily_days,
        "effective_config": eff,
        "warnings": [],
        "errors": errs,
    }


def setup_snap_env(
    tmp_path: Path,
    *,
    pool_capacity: int = 20,
    ds_used: int = 10 * 1024 * 1024,
    ds_quota: int = 180 * 1024 * 1024 * 1024,
    ds_mounted: str = "yes",
    thinpool_data_pct: float = 25.0,
    thinpool_meta_pct: float = 10.0,
    keep_all_days: int = 7,
    keep_daily_days_floor: int = 30,
    min_interval_minutes: int = 10,
    pool_stop_percent: int = 95,
    thinpool_stop_percent: int = 90,
    zfs_admin_snapshot_val: str = "0",
) -> dict[str, Path]:
    mountpoint = tmp_path / "vault_mnt"
    ct_state_dir = tmp_path / "ct_state"
    ct_hoststatus_dir = tmp_path / "ct_hoststatus"
    host_var_dir = tmp_path / "host_var"
    for d in (mountpoint, ct_state_dir, ct_hoststatus_dir, host_var_dir):
        d.mkdir(parents=True, exist_ok=True)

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
        "vault/desktop-code",
        mountpoint=str(mountpoint),
        mounted=ds_mounted,
        used=ds_used,
        quota=ds_quota,
    )
    fakezfs.save_state(str(zfs_state_path), zfs_state)

    param_file = tmp_path / "zfs_admin_snapshot"
    param_file.write_text(f"{zfs_admin_snapshot_val}\n", encoding="utf-8")

    sync_result_path = ct_state_dir / "sync-result.json"
    host_status_path = ct_hoststatus_dir / "host-status.json"
    host_state_path = host_var_dir / "host-state.json"
    snap_cfg_path = tmp_path / "snap.json"

    write_json(
        snap_cfg_path,
        {
            "dataset": "vault/desktop-code",
            "mountpoint": str(mountpoint),
            "thinpool": "pve/data",
            "thinpool_stop_percent": thinpool_stop_percent,
            "pool_stop_percent": pool_stop_percent,
            "keep_all_days": keep_all_days,
            "keep_daily_days_floor": keep_daily_days_floor,
            "min_interval_minutes": min_interval_minutes,
            "sync_result_path": str(sync_result_path),
            "host_status_path": str(host_status_path),
            "state_path": str(host_state_path),
        },
    )

    return {
        "mountpoint": mountpoint,
        "zfs_state": zfs_state_path,
        "snap_cfg": snap_cfg_path,
        "host_state": host_state_path,
        "snap_lock": host_var_dir / ".code-vault-snap.lock",
        "sync_result": sync_result_path,
        "host_status": host_status_path,
        "param_file": param_file,
        "snap_log": tmp_path / "snap_logger.jsonl",
    }


def run_snap(
    paths: dict[str, Path],
    now_ts: int,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = base_env(
        {
            "FAKEZFS_STATE": str(paths["zfs_state"]),
            "CODE_VAULT_SNAP_CONFIG": str(paths["snap_cfg"]),
            "CODE_VAULT_SNAP_LOCK": str(paths["snap_lock"]),
            "CODE_VAULT_NOW": str(now_ts),
            "ZFS_ADMIN_SNAPSHOT_PARAM_PATH": str(paths["param_file"]),
            "LOGGER_BIN": FAKELOGGER_BIN,
            "FAKELOGGER_LOG": str(paths["snap_log"]),
        }
    )
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [CODE_VAULT_SNAP_BIN],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )


def test_snap_takes_snapshot_holds_vault_and_writes_host_status(tmp_path: Path) -> None:
    paths = setup_snap_env(tmp_path)
    t0 = 1797150000
    write_json(paths["sync_result"], make_sync_result("run_00000001", now_ts=t0))

    r = run_snap(paths, now_ts=t0)
    assert r.returncode == 0, r.stderr

    zfs_st = fakezfs.load_state(str(paths["zfs_state"]))
    snaps = zfs_st["datasets"]["vault/desktop-code"]["snapshots"]
    assert len(snaps) == 1
    assert snaps[0]["name"].startswith("code-")
    assert "vault" in snaps[0]["holds"]

    hst = read_json(paths["host_state"])
    rec = hst["snapshots"][snaps[0]["name"]]
    assert rec["guid"] == snaps[0]["guid"]
    assert rec["createtxg"] == snaps[0]["createtxg"]
    assert rec["pve_time"] == t0
    assert rec["run_id"] == "run_00000001"

    hs = read_json(paths["host_status"])
    assert hs["ok"] is True
    assert hs["snapshot_taken"] is True
    assert hs["last_run_id"] == "run_00000001"
    assert hs["latest_snapshot"] == snaps[0]["name"]
    assert len(hs["snapshots"]) == 1
    assert hs["effective_retention"]["keep_all_days"] == 7
    assert hs["effective_retention"]["keep_daily_days"] == 30


def test_snap_offline_40_days_unreachable_no_snapshot_zero_deletions(tmp_path: Path) -> None:
    """Simulate desktop powered off / unreachable for 40 days -> ZERO snapshots created, ZERO snapshots deleted!"""
    paths = setup_snap_env(tmp_path, keep_all_days=7, keep_daily_days_floor=30)
    t0 = int(datetime.datetime(2026, 12, 1, 9, 0, 0).timestamp())

    # Take 3 baseline snapshots on Day 0.
    for idx in range(3):
        ts = t0 + idx * 1200
        write_json(paths["sync_result"], make_sync_result(f"run_init_000{idx}", now_ts=ts))
        assert run_snap(paths, now_ts=ts).returncode == 0

    zfs_before = fakezfs.load_state(str(paths["zfs_state"]))
    names_before = [s["name"] for s in zfs_before["datasets"]["vault/desktop-code"]["snapshots"]]
    assert len(names_before) == 3

    # Desktop goes offline for 40 days; container writes unreachable sync-result.json on Day 1, 10, 25, 40.
    since_iso = datetime.datetime.fromtimestamp(t0 + 86400, datetime.timezone.utc).isoformat()
    for cnt, day in enumerate((1, 10, 25, 40), start=1):
        ts = t0 + day * 86400
        write_json(
            paths["sync_result"],
            make_sync_result(
                f"run_offline_{day:02d}",
                now_ts=ts,
                synced=False,
                ok=True,
                unreachable={
                    "since": since_iso,
                    "count": cnt,
                    "last_attempt": datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat(),
                },
            ),
        )
        r = run_snap(paths, now_ts=ts)
        assert r.returncode == 0, r.stderr
        hs = read_json(paths["host_status"])
        assert hs["ok"] is True and hs["snapshot_taken"] is False

    zfs_after = fakezfs.load_state(str(paths["zfs_state"]))
    names_after = [s["name"] for s in zfs_after["datasets"]["vault/desktop-code"]["snapshots"]]
    assert names_after == names_before
    assert not any(c[0] == "destroy" for c in zfs_after["history"])


def test_snap_only_cleans_after_new_snapshot_and_sparsifies_day8_and_day31(tmp_path: Path) -> None:
    """Cleanup runs ONLY after a new snapshot is taken; verifies Day 8 sparsification & Day 31 expiry."""
    paths = setup_snap_env(tmp_path, keep_all_days=7, keep_daily_days_floor=30)

    def ts_local(y: int, m: int, d: int, h: int) -> int:
        return int(datetime.datetime(y, m, d, h, 0, 0).timestamp())

    # Take 3 snapshots on Dec 1 (09:00, 14:00, 21:00) and 2 on Dec 3 (10:00, 18:00).
    schedule = [
        ("run_d0_0900", ts_local(2026, 12, 1, 9)),
        ("run_d0_1400", ts_local(2026, 12, 1, 14)),
        ("run_d0_2100", ts_local(2026, 12, 1, 21)),
        ("run_d2_1000", ts_local(2026, 12, 3, 10)),
        ("run_d2_1800", ts_local(2026, 12, 3, 18)),
    ]
    for rid, ts in schedule:
        write_json(paths["sync_result"], make_sync_result(rid, now_ts=ts))
        assert run_snap(paths, now_ts=ts).returncode == 0

    # Advance to Day 8 (Dec 9 12:00) WITHOUT a new run_id (idle tick) -> ZERO snapshots cleaned!
    t_day8 = ts_local(2026, 12, 9, 12)
    assert run_snap(paths, now_ts=t_day8).returncode == 0
    zfs_idle = fakezfs.load_state(str(paths["zfs_state"]))
    assert len(zfs_idle["datasets"]["vault/desktop-code"]["snapshots"]) == 5
    assert not any(c[0] == "destroy" for c in zfs_idle["history"])

    # Now container delivers a NEW run_id on Day 8 -> new snapshot taken AND Day 0 sparsified to 21:00 only!
    write_json(paths["sync_result"], make_sync_result("run_d8_1200", now_ts=t_day8))
    assert run_snap(paths, now_ts=t_day8).returncode == 0
    zfs_d8 = fakezfs.load_state(str(paths["zfs_state"]))
    rem_d8 = {s["name"] for s in zfs_d8["datasets"]["vault/desktop-code"]["snapshots"]}
    assert "code-20261201-090000" not in rem_d8
    assert "code-20261201-140000" not in rem_d8
    assert "code-20261201-210000" in rem_d8
    assert "code-20261203-100000" in rem_d8
    assert "code-20261203-180000" in rem_d8
    assert "code-20261209-120000" in rem_d8

    # Day 32 (Jan 2 10:00) with NEW run_id -> Dec 1 (21:00) > 30d deleted; Dec 3 (18:00), Dec 9, Jan 2 kept!
    t_day32 = ts_local(2027, 1, 2, 10)
    write_json(paths["sync_result"], make_sync_result("run_d32_1000", now_ts=t_day32))
    assert run_snap(paths, now_ts=t_day32).returncode == 0
    rem_d32 = {
        s["name"]
        for s in fakezfs.load_state(str(paths["zfs_state"]))["datasets"]["vault/desktop-code"]["snapshots"]
    }
    assert "code-20261201-210000" not in rem_d32
    assert "code-20261203-100000" not in rem_d32
    assert rem_d32 == {"code-20261203-180000", "code-20261209-120000", "code-20270102-100000"}


def test_snap_malicious_sync_result_rejected_replayed_or_rate_limited(tmp_path: Path) -> None:
    """Host treats sync-result.json as untrusted: oversize, symlink, invalid fields, replay, and floods blocked."""
    paths = setup_snap_env(tmp_path, min_interval_minutes=10)
    t0 = 1797150000

    # Baseline 2 snapshots so we can test historical replay AND rate-limit!
    write_json(paths["sync_result"], make_sync_result("run_hist_0001", now_ts=t0))
    assert run_snap(paths, now_ts=t0).returncode == 0
    write_json(paths["sync_result"], make_sync_result("run_hist_0002", now_ts=t0 + 900))
    assert run_snap(paths, now_ts=t0 + 900).returncode == 0

    def snap_count() -> int:
        return len(fakezfs.load_state(str(paths["zfs_state"]))["datasets"]["vault/desktop-code"]["snapshots"])

    assert snap_count() == 2

    # 1) Oversize (> 256KB) -> error, rc!=0, NO snapshot!
    paths["sync_result"].write_text('{"x":"' + "a" * (256 * 1024 + 50) + '"}', encoding="utf-8")
    assert run_snap(paths, now_ts=t0 + 2000).returncode != 0
    assert read_json(paths["host_status"])["ok"] is False
    assert snap_count() == 2

    # 2) Symlink sync-result.json -> error, rc!=0, NO snapshot!
    secret = tmp_path / "secret.json"
    write_json(secret, make_sync_result("run_sym_9999", now_ts=t0 + 2500))
    paths["sync_result"].unlink()
    paths["sync_result"].symlink_to(secret)
    assert run_snap(paths, now_ts=t0 + 2500).returncode != 0
    assert read_json(paths["host_status"])["ok"] is False
    assert snap_count() == 2
    paths["sync_result"].unlink()

    # 3) Out-of-range / invalid fields -> error, rc!=0, NO snapshot!
    bad_payloads = [
        {**make_sync_result("run_bad_0001", now_ts=t0 + 3000), "keep_all_days": 2},
        {**make_sync_result("run_bad_0002", now_ts=t0 + 3000), "keep_all_days": 40, "keep_daily_days": 20},
        {**make_sync_result("run_bad_0003", now_ts=t0 + 3000), "extra_injected": "evil"},
        {**make_sync_result("bad;cmd", now_ts=t0 + 3000)},
        {**make_sync_result("run_bad_0005", now_ts=t0 + 3000), "ok": True, "errors": ["boom"]},
    ]
    for payload in bad_payloads:
        write_json(paths["sync_result"], payload)
        assert run_snap(paths, now_ts=t0 + 3000).returncode != 0
        assert snap_count() == 2

    # 4) Replay of historical `run_hist_0001` -> warning, NO snapshot!
    write_json(paths["sync_result"], make_sync_result("run_hist_0001", now_ts=t0 + 4000))
    r_rep = run_snap(paths, now_ts=t0 + 4000)
    assert r_rep.returncode == 0
    hs_rep = read_json(paths["host_status"])
    assert hs_rep["snapshot_taken"] is False
    assert any("replayed" in w.lower() for w in hs_rep["warnings"])
    assert snap_count() == 2

    # 5) Rate limit: new run_id only 2 minutes after run_hist_0002 (< min_interval_minutes=10) -> throttled!
    write_json(paths["sync_result"], make_sync_result("run_flood_001", now_ts=t0 + 900 + 120))
    r_rl = run_snap(paths, now_ts=t0 + 900 + 120)
    assert r_rl.returncode == 0
    hs_rl = read_json(paths["host_status"])
    assert hs_rl["snapshot_taken"] is False
    assert any("rate-limited" in w.lower() for w in hs_rl["warnings"])
    assert snap_count() == 2


def test_snap_zfs_admin_snapshot_nonzero_fails_and_blocks(tmp_path: Path) -> None:
    """If /sys/module/zfs/parameters/zfs_admin_snapshot != '0', snap MUST fail without snapshotting or cleaning."""
    paths = setup_snap_env(tmp_path, zfs_admin_snapshot_val="1")
    t0 = 1797150000
    write_json(paths["sync_result"], make_sync_result("run_unsafe_01", now_ts=t0))

    r = run_snap(paths, now_ts=t0)
    assert r.returncode != 0
    hs = read_json(paths["host_status"])
    assert hs["ok"] is False and hs["snapshot_taken"] is False
    assert any("zfs_admin_snapshot" in e for e in hs["errors"])
    assert fakezfs.load_state(str(paths["zfs_state"]))["datasets"]["vault/desktop-code"]["snapshots"] == []

    # Also fail if parameter file is unreadable/missing!
    paths["param_file"].unlink()
    r2 = run_snap(paths, now_ts=t0 + 900)
    assert r2.returncode != 0
    assert any("zfs_admin_snapshot" in e for e in read_json(paths["host_status"])["errors"])


def test_snap_host_retention_floors_and_anomaly_recoverable_until(tmp_path: Path) -> None:
    paths = setup_snap_env(tmp_path, keep_all_days=14, keep_daily_days_floor=45)
    t0 = 1797150000
    write_json(paths["sync_result"], make_sync_result("run_base_0001", now_ts=t0, keep_all_days=7, keep_daily_days=30))
    assert run_snap(paths, now_ts=t0).returncode == 0
    hs0 = read_json(paths["host_status"])
    s1_name = hs0["latest_snapshot"]
    assert hs0["effective_retention"]["keep_all_days"] == 14
    assert hs0["effective_retention"]["keep_daily_days"] == 45

    # Anomaly-only sync (rc=25 -> synced=True, ok=False, errors=[], anomalies non-empty):
    # host STILL takes snapshot, SKIPS cleanup, and fills last_snapshot_before + recoverable_until (+14 days)!
    t1 = t0 + 1800
    write_json(
        paths["sync_result"],
        make_sync_result(
            "run_anom_0002",
            now_ts=t1,
            synced=True,
            ok=False,
            anomalies=[{"dir": "/data/projects", "reason": "rsync hit --max-delete=50 (rc=25)"}],
            keep_all_days=7,
            keep_daily_days=30,
        ),
    )
    assert run_snap(paths, now_ts=t1).returncode == 0
    hs1 = read_json(paths["host_status"])
    assert hs1["snapshot_taken"] is True
    assert len(hs1["anomalies"]) == 1
    assert hs1["anomalies"][0]["last_snapshot_before"] == s1_name
    expected_until = datetime.datetime.fromtimestamp(t0 + 14 * 86400, datetime.timezone.utc).isoformat()
    assert hs1["anomalies"][0]["recoverable_until"] == expected_until

    # Container extending beyond host floor (20 / 60) IS honored!
    t2 = t1 + 1800
    write_json(paths["sync_result"], make_sync_result("run_ext_0003", now_ts=t2, keep_all_days=20, keep_daily_days=60))
    assert run_snap(paths, now_ts=t2).returncode == 0
    hs2 = read_json(paths["host_status"])
    assert hs2["effective_retention"]["keep_all_days"] == 20
    assert hs2["effective_retention"]["keep_daily_days"] == 60


def test_snap_p0_2_unmounted_overlaid_zero_quota_thinpool_and_space_stops(tmp_path: Path) -> None:
    t0 = 1797150000

    for name, kwargs, expected_substr in (
        ("unmounted", {"ds_mounted": "no"}, "not mounted"),
        ("zero_quota", {"ds_quota": 0}, "quota"),
        ("thinpool_full", {"thinpool_data_pct": 92.0, "thinpool_stop_percent": 90}, "thinpool"),
        ("pool_full", {"pool_capacity": 95, "pool_stop_percent": 95}, "pool_stop_percent"),
        ("quota_full", {"ds_used": int(180 * 1024**3 * 0.96), "ds_quota": 180 * 1024**3}, "quota_stop_percent"),
    ):
        p = setup_snap_env(tmp_path / name, **kwargs)
        write_json(p["sync_result"], make_sync_result(f"run_{name}_01", now_ts=t0))
        r = run_snap(p, now_ts=t0)
        assert r.returncode != 0
        hs = read_json(p["host_status"])
        assert hs["ok"] is False and hs["snapshot_taken"] is False
        assert any(expected_substr in e.lower() or "usage" in e.lower() for e in hs["errors"])

    # Overlay ext4 mount via findmnt
    p_ov = setup_snap_env(tmp_path / "overlay")
    zfs_ov = fakezfs.load_state(str(p_ov["zfs_state"]))
    zfs_ov["mounts"] = {str(p_ov["mountpoint"]): {"source": "/dev/sda1", "fstype": "ext4"}}
    fakezfs.save_state(str(p_ov["zfs_state"]), zfs_ov)
    write_json(p_ov["sync_result"], make_sync_result("run_overlay_01", now_ts=t0))
    assert run_snap(p_ov, now_ts=t0).returncode != 0
    assert read_json(p_ov["host_status"])["snapshot_taken"] is False


def test_snap_clock_rollback_guid_mismatch_final_list_fail_and_p1_5_stop(tmp_path: Path) -> None:
    t_now = 1797150000

    # 1) GUID mismatch blocks cleanup & ok=false
    p_g = setup_snap_env(tmp_path / "guid_mm")
    zfs_g = fakezfs.load_state(str(p_g["zfs_state"]))
    fakezfs.add_snapshot(
        zfs_g, "vault/desktop-code", "code-20250101-000000", creation=1700000000, guid="REAL_G", createtxg=101, holds={"vault": 1700000000}
    )
    fakezfs.save_state(str(p_g["zfs_state"]), zfs_g)
    write_json(
        p_g["host_state"],
        {
            "snapshots": {
                "code-20250101-000000": {
                    "name": "code-20250101-000000",
                    "createtxg": 101,
                    "guid": "BAD_G",
                    "pve_time": 1700000000,
                }
            },
            "seen_run_ids": [],
            "last_run_id": None,
            "last_snapshot_time": 1700000000,
        },
    )
    write_json(p_g["sync_result"], make_sync_result("run_guid_0001", now_ts=t_now))
    assert run_snap(p_g, now_ts=t_now).returncode != 0
    assert read_json(p_g["host_status"])["ok"] is False
    assert not any(c[0] == "destroy" for c in fakezfs.load_state(str(p_g["zfs_state"]))["history"])

    # 2) Clock rollback blocks snapshot and cleanup
    p_rb = setup_snap_env(tmp_path / "clock_rb")
    write_json(
        p_rb["host_state"],
        {
            "snapshots": {},
            "seen_run_ids": [],
            "last_run_id": None,
            "last_snapshot_time": t_now + 86400,
        },
    )
    write_json(p_rb["sync_result"], make_sync_result("run_rb_0001", now_ts=t_now))
    assert run_snap(p_rb, now_ts=t_now).returncode != 0
    assert any("clock rollback" in e.lower() for e in read_json(p_rb["host_status"])["errors"])

    # 3) Final snapshot list query failure -> ok=false (NEVER silent cache)
    p_fl = setup_snap_env(tmp_path / "final_list")
    zfs_fl = fakezfs.load_state(str(p_fl["zfs_state"]))
    zfs_fl["fail_rules"] = [{"cmd": "list", "target": "createtxg,guid", "rc": 1, "stderr": "list io err"}]
    fakezfs.save_state(str(p_fl["zfs_state"]), zfs_fl)
    write_json(p_fl["sync_result"], make_sync_result("run_fl_0001", now_ts=t_now))
    assert run_snap(p_fl, now_ts=t_now).returncode != 0
    assert any("final snapshot list query failed" in e for e in read_json(p_fl["host_status"])["errors"])

    # 4) P1-5: mid-cleanup destroy failure stops immediately before 2nd expired snapshot!
    p_d = setup_snap_env(tmp_path / "p15_stop")
    zfs_d = fakezfs.load_state(str(p_d["zfs_state"]))
    snaps_rec: dict[str, Any] = {}
    for name, txg, guid, pve_t in (
        ("code-20261101-100000", 101, "G101", t_now - 40 * 86400),
        ("code-20261102-100000", 102, "G102", t_now - 39 * 86400),
    ):
        fakezfs.add_snapshot(
            zfs_d, "vault/desktop-code", name, creation=pve_t, guid=guid, createtxg=txg, holds={"vault": pve_t}
        )
        snaps_rec[name] = {"name": name, "createtxg": txg, "guid": guid, "pve_time": pve_t}
    zfs_d["fail_rules"] = [{"cmd": "destroy", "target": "code-20261101-100000", "rc": 1, "stderr": "destroy io err"}]
    fakezfs.save_state(str(p_d["zfs_state"]), zfs_d)
    write_json(
        p_d["host_state"],
        {"snapshots": snaps_rec, "seen_run_ids": [], "last_run_id": None, "last_snapshot_time": t_now - 39 * 86400},
    )
    write_json(p_d["sync_result"], make_sync_result("run_p15_0001", now_ts=t_now))
    assert run_snap(p_d, now_ts=t_now).returncode != 0
    zfs_d_after = fakezfs.load_state(str(p_d["zfs_state"]))
    rem_d = {s["name"]: s for s in zfs_d_after["datasets"]["vault/desktop-code"]["snapshots"]}
    assert "code-20261101-100000" in rem_d and "code-20261102-100000" in rem_d
    assert "vault" in rem_d["code-20261102-100000"]["holds"]
    assert not any(c[0] == "destroy" and "code-20261102-100000" in c[1] for c in zfs_d_after["history"])


def test_snap_units_flock_and_readme_lxc_and_rollback_script(tmp_path: Path) -> None:
    service = (SYSTEM_DIR / "code-vault-snap.service").read_text(encoding="utf-8")
    timer = (SYSTEM_DIR / "code-vault-snap.timer").read_text(encoding="utf-8")
    assert "MemoryMax=" in service
    assert "TasksMax=" in service
    assert "PrivateNetwork=yes" in service
    assert "OnCalendar=*:0/5" in timer
    assert "Persistent=true" in timer

    # flock prevents concurrent runs
    p_flk = setup_snap_env(tmp_path / "flock")
    with open(p_flk["snap_lock"], "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        r_lk = run_snap(p_flk, now_ts=1797150000)
        assert r_lk.returncode != 0 and "already running" in r_lk.stderr.lower()

    # README covers LXC pct create, mp0/mp1/mp2 ro=1, zfs_admin_snapshot, snapdir=hidden, 101000, userdel, and safe rollback!
    readme = (SYSTEM_DIR / "README.md").read_text(encoding="utf-8")
    for required in (
        "pct create",
        "mp=/mirror",
        "mp=/state",
        "mp=/hoststatus,ro=1",
        "snapdir=hidden",
        "101000",
        "zfs_admin_snapshot",
        "<CT_IP>",
        "userdel -r zfsbackup",
        "zfs-autosnap-admin seed-map",
        "/var/lib/zfs-autosnap/vault-request",
    ):
        assert required in readme, f"README missing: {required}"

    begin_m = "# BEGIN remove_root_marked_auth_lines"
    end_m = "# END remove_root_marked_auth_lines"
    snippet = readme.split(begin_m, 1)[1].split(end_m, 1)[0]
    assert "mktemp" in snippet

    def run_rb(auth_file: Path, extra_path: Path | None = None) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        if extra_path is not None:
            env["PATH"] = f"{extra_path}:{env.get('PATH', '')}"
        return subprocess.run(
            ["/usr/bin/bash", "-c", f"set -euo pipefail\n{snippet}\nremove_root_marked_auth_lines \"$1\"\n", "rb", str(auth_file)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )

    auth1 = tmp_path / "c1" / "authorized_keys"
    auth1.parent.mkdir()
    orig1 = (
        "ssh-ed25519 AAAA_KEEP admin@host\n"
        'command="/usr/bin/rrsync -ro /data",from="<CT_IP>",restrict ssh-ed25519 AAAA_DEL root@ct # snapshot-ui:code-vault\n'
        "ssh-ed25519 AAAA_DECOY user@host # snapshot-ui:code-vault-other\n"
    )
    auth1.write_text(orig1, encoding="utf-8")
    auth1.chmod(0o600)
    assert run_rb(auth1).returncode == 0
    assert "AAAA_DEL" not in auth1.read_text(encoding="utf-8")
    assert "AAAA_KEEP" in auth1.read_text(encoding="utf-8")
    assert "AAAA_DECOY" in auth1.read_text(encoding="utf-8")
    assert stat.S_IMODE(auth1.stat().st_mode) == 0o600

    # Symlink authorized_keys refused!
    sym_dir = tmp_path / "c2"
    sym_dir.mkdir()
    sym_auth = sym_dir / "authorized_keys"
    sym_auth.symlink_to(auth1)
    assert run_rb(sym_auth).returncode != 0
