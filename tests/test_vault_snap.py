"""Tests for system/code-vault-snap (multi-source PVE host offline ZFS snapshotter, fakezfs, ZERO network)."""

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
    load_script_module,
    read_json,
    write_json,
)


def make_sync_result(
    run_id: str,
    *,
    source: str = "desktop",
    vault_root: str = "/data",
    vault_dir: str | None = None,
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
    vdir = vault_dir or f"{vault_root}/projects"
    anoms = list(anomalies or [])
    errs = list(errors or [])
    eff = None
    if keep_all_days is not None and keep_daily_days is not None:
        eff = {
            "root": vault_root,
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
    return {
        "schema_version": 1,
        "source": source,
        "run_id": run_id,
        "started_at": ts_iso,
        "finished_at": ts_iso,
        "synced": synced,
        "ok": ok,
        "unreachable": unreachable,
        "dirs": (
            {
                vdir: {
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


def setup_multi_snap_env(
    tmp_path: Path,
    source_specs: list[dict[str, Any]],
    *,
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
    zfs_admin_snapshot_val: str = "0",
) -> dict[str, Any]:
    mnt_base = tmp_path / "vault_sources"
    ct_state_dir = tmp_path / "ct_state"
    ct_hoststatus_dir = tmp_path / "ct_hoststatus"
    host_state_dir = tmp_path / "host_sources_state"
    for d in (mnt_base, ct_state_dir, ct_hoststatus_dir, host_state_dir):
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
        "vault/sources",
        mountpoint="none",
        mounted="no",
        canmount="off",
        used=parent_used,
        quota=parent_quota,
    )

    sources_cfg: dict[str, dict[str, Any]] = {}
    per_source: dict[str, dict[str, Path]] = {}

    for spec in source_specs:
        name = spec["name"]
        ds = f"vault/sources/{name}"
        mp = mnt_base / name
        mp.mkdir(parents=True, exist_ok=True)
        (ct_state_dir / name).mkdir(parents=True, exist_ok=True)
        (ct_hoststatus_dir / name).mkdir(parents=True, exist_ok=True)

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
        }
        if "quota_stop_percent" in spec:
            src_entry["quota_stop_percent"] = spec["quota_stop_percent"]
        sources_cfg[name] = src_entry
        per_source[name] = {
            "mountpoint": mp,
            "sync_result": ct_state_dir / name / "sync-result.json",
            "host_status": ct_hoststatus_dir / name / "host-status.json",
            "host_state": host_state_dir / f"{name}.json",
        }

    fakezfs.save_state(str(zfs_state_path), zfs_state)

    param_file = tmp_path / "zfs_admin_snapshot"
    param_file.write_text(f"{zfs_admin_snapshot_val}\n", encoding="utf-8")

    snap_cfg_path = tmp_path / "snap.json"
    write_json(
        snap_cfg_path,
        {
            "parent_dataset": "vault/sources",
            "thinpool": "pve/data",
            "thinpool_stop_percent": thinpool_stop_percent,
            "pool_stop_percent": pool_stop_percent,
            "quota_stop_percent": quota_stop_percent,
            "keep_all_days": keep_all_days,
            "keep_daily_days_floor": keep_daily_days_floor,
            "min_interval_minutes": min_interval_minutes,
            "state_dir": str(ct_state_dir),
            "hoststatus_dir": str(ct_hoststatus_dir),
            "host_state_dir": str(host_state_dir),
            "sources": sources_cfg,
        },
    )

    return {
        "mnt_base": mnt_base,
        "ct_state_dir": ct_state_dir,
        "ct_hoststatus_dir": ct_hoststatus_dir,
        "host_state_dir": host_state_dir,
        "zfs_state": zfs_state_path,
        "snap_cfg": snap_cfg_path,
        "snap_lock": host_state_dir / ".code-vault-snap.lock",
        "param_file": param_file,
        "snap_log": tmp_path / "snap_logger.jsonl",
        "sources": per_source,
    }


def setup_snap_env(
    tmp_path: Path,
    *,
    pool_capacity: int = 20,
    ds_used: int = 10 * 1024 * 1024,
    ds_quota: int = 120 * 1024 * 1024 * 1024,
    ds_mounted: str = "yes",
    parent_used: int = 20 * 1024 * 1024,
    parent_quota: int = 180 * 1024 * 1024 * 1024,
    thinpool_data_pct: float = 25.0,
    thinpool_meta_pct: float = 10.0,
    keep_all_days: int = 7,
    keep_daily_days_floor: int = 30,
    min_interval_minutes: int = 10,
    pool_stop_percent: int = 95,
    thinpool_stop_percent: int = 90,
    zfs_admin_snapshot_val: str = "0",
) -> dict[str, Any]:
    """Convenience single-source ('desktop') wrapper built on top of setup_multi_snap_env."""
    multi = setup_multi_snap_env(
        tmp_path,
        [
            {
                "name": "desktop",
                "mounted": ds_mounted,
                "used": ds_used,
                "quota": ds_quota,
            }
        ],
        pool_capacity=pool_capacity,
        parent_used=parent_used,
        parent_quota=parent_quota,
        thinpool_data_pct=thinpool_data_pct,
        thinpool_meta_pct=thinpool_meta_pct,
        keep_all_days=keep_all_days,
        keep_daily_days_floor=keep_daily_days_floor,
        min_interval_minutes=min_interval_minutes,
        pool_stop_percent=pool_stop_percent,
        thinpool_stop_percent=thinpool_stop_percent,
        zfs_admin_snapshot_val=zfs_admin_snapshot_val,
    )
    desk = multi["sources"]["desktop"]
    return {
        **multi,
        **desk,
    }


def run_snap(
    env_ctx: dict[str, Any],
    now_ts: int,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = base_env(
        {
            "FAKEZFS_STATE": str(env_ctx["zfs_state"]),
            "CODE_VAULT_SNAP_CONFIG": str(env_ctx["snap_cfg"]),
            "CODE_VAULT_SNAP_LOCK": str(env_ctx["snap_lock"]),
            "CODE_VAULT_NOW": str(now_ts),
            "ZFS_ADMIN_SNAPSHOT_PARAM_PATH": str(env_ctx["param_file"]),
            "LOGGER_BIN": FAKELOGGER_BIN,
            "FAKELOGGER_LOG": str(env_ctx["snap_log"]),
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


def test_snap_two_hosts_a_normal_cleans_while_b_offline_untouched(tmp_path: Path) -> None:
    """Two hosts: A (desktop) stays online, snapshots & prunes on Day 8; B (laptop) is offline 40d -> untouched."""
    ctx = setup_multi_snap_env(
        tmp_path,
        [{"name": "desktop"}, {"name": "laptop"}],
        keep_all_days=7,
        keep_daily_days_floor=30,
    )
    desk = ctx["sources"]["desktop"]
    lap = ctx["sources"]["laptop"]

    def ts_local(y: int, m: int, d: int, h: int) -> int:
        return int(datetime.datetime(y, m, d, h, 0, 0).timestamp())

    # Day 0: both A and B take 3 snapshots (09:00, 14:00, 21:00).
    for idx, hour in enumerate((9, 14, 21)):
        ts = ts_local(2026, 12, 1, hour)
        write_json(desk["sync_result"], make_sync_result(f"run_desk_d0_{idx}", source="desktop", now_ts=ts))
        write_json(
            lap["sync_result"],
            make_sync_result(
                f"run_lap_d0_{idx}", source="laptop", vault_root="/home/alice", now_ts=ts
            ),
        )
        assert run_snap(ctx, now_ts=ts).returncode == 0

    zfs_d0 = fakezfs.load_state(str(ctx["zfs_state"]))
    lap_snaps_d0 = [s["name"] for s in zfs_d0["datasets"]["vault/sources/laptop"]["snapshots"]]
    assert len(zfs_d0["datasets"]["vault/sources/desktop"]["snapshots"]) == 3
    assert len(lap_snaps_d0) == 3

    # Day 8: desktop syncs normally -> gets new snapshot AND prunes earlier Day 0 snaps;
    # laptop is unreachable -> ZERO snapshots taken, ZERO snapshots deleted!
    t_day8 = ts_local(2026, 12, 9, 12)
    since_iso = datetime.datetime.fromtimestamp(t_day8, datetime.timezone.utc).isoformat()
    write_json(desk["sync_result"], make_sync_result("run_desk_d8_01", source="desktop", now_ts=t_day8))
    write_json(
        lap["sync_result"],
        make_sync_result(
            "run_lap_off_d8",
            source="laptop",
            vault_root="/home/alice",
            now_ts=t_day8,
            synced=False,
            ok=True,
            unreachable={"since": since_iso, "count": 1, "last_attempt": since_iso},
        ),
    )
    assert run_snap(ctx, now_ts=t_day8).returncode == 0

    zfs_d8 = fakezfs.load_state(str(ctx["zfs_state"]))
    desk_d8 = {s["name"] for s in zfs_d8["datasets"]["vault/sources/desktop"]["snapshots"]}
    lap_d8 = [s["name"] for s in zfs_d8["datasets"]["vault/sources/laptop"]["snapshots"]]
    assert desk_d8 == {"code-20261201-210000", "code-20261209-120000"}
    assert lap_d8 == lap_snaps_d0
    assert read_json(desk["host_status"])["snapshot_taken"] is True
    assert read_json(lap["host_status"])["snapshot_taken"] is False

    # Day 40: desktop continues normal snapshots; laptop STILL offline -> all 3 Day 0 laptop snaps STILL intact!
    t_day40 = ts_local(2027, 1, 10, 12)
    write_json(desk["sync_result"], make_sync_result("run_desk_d40_01", source="desktop", now_ts=t_day40))
    write_json(
        lap["sync_result"],
        make_sync_result(
            "run_lap_off_d40",
            source="laptop",
            vault_root="/home/alice",
            now_ts=t_day40,
            synced=False,
            ok=True,
            unreachable={
                "since": since_iso,
                "count": 500,
                "last_attempt": datetime.datetime.fromtimestamp(t_day40, datetime.timezone.utc).isoformat(),
            },
        ),
    )
    assert run_snap(ctx, now_ts=t_day40).returncode == 0
    zfs_d40 = fakezfs.load_state(str(ctx["zfs_state"]))
    assert [s["name"] for s in zfs_d40["datasets"]["vault/sources/laptop"]["snapshots"]] == lap_snaps_d0
    assert "code-20270110-120000" in {s["name"] for s in zfs_d40["datasets"]["vault/sources/desktop"]["snapshots"]}


def test_snap_malicious_b_cannot_affect_a_and_unregistered_dirs_ignored(tmp_path: Path) -> None:
    """Malicious B (oversize, symlink, out-of-range, forged A name/path) never harms A; unregistered dirs ignored."""
    ctx = setup_multi_snap_env(tmp_path, [{"name": "desktop"}, {"name": "laptop"}])
    desk = ctx["sources"]["desktop"]
    lap = ctx["sources"]["laptop"]

    # Also plant an UNREGISTERED source directory written by container!
    rogue_dir = ctx["ct_state_dir"] / "rogue"
    rogue_dir.mkdir(parents=True)
    write_json(rogue_dir / "sync-result.json", make_sync_result("run_rogue_0001", source="rogue"))

    t0 = 1797150000
    # Baseline: both A and B take 1 valid snapshot.
    write_json(desk["sync_result"], make_sync_result("run_a_base_01", source="desktop", now_ts=t0))
    write_json(lap["sync_result"], make_sync_result("run_b_base_01", source="laptop", vault_root="/home/alice", now_ts=t0))
    assert run_snap(ctx, now_ts=t0).returncode == 0
    # Unregistered 'rogue' MUST be completely ignored!
    assert not (ctx["host_state_dir"] / "rogue.json").exists()
    assert not (ctx["ct_hoststatus_dir"] / "rogue" / "host-status.json").exists()

    def count_snaps(ds: str) -> int:
        return len(fakezfs.load_state(str(ctx["zfs_state"]))["datasets"][ds]["snapshots"])

    assert count_snaps("vault/sources/desktop") == 1
    assert count_snaps("vault/sources/laptop") == 1

    # Attack 1: B writes oversize (>256KB) sync-result while A submits valid run -> A snapshots, B fails!
    t1 = t0 + 900
    write_json(desk["sync_result"], make_sync_result("run_a_good_02", source="desktop", now_ts=t1))
    lap["sync_result"].write_text('{"x":"' + "a" * (256 * 1024 + 50) + '"}', encoding="utf-8")
    r1 = run_snap(ctx, now_ts=t1)
    assert r1.returncode != 0
    assert count_snaps("vault/sources/desktop") == 2
    assert count_snaps("vault/sources/laptop") == 1
    assert read_json(desk["host_status"])["ok"] is True
    assert read_json(lap["host_status"])["ok"] is False

    # Attack 2: B forges A's name ("source": "desktop") + A's paths while A submits valid run ->
    # B rejected for source mismatch, A snapshots normally!
    t2 = t1 + 900
    write_json(desk["sync_result"], make_sync_result("run_a_good_03", source="desktop", now_ts=t2))
    write_json(
        lap["sync_result"],
        make_sync_result("run_b_forge_a", source="desktop", vault_root="/data", now_ts=t2),
    )
    r2 = run_snap(ctx, now_ts=t2)
    assert r2.returncode != 0
    assert count_snaps("vault/sources/desktop") == 3
    assert count_snaps("vault/sources/laptop") == 1
    hs_b2 = read_json(lap["host_status"])
    assert hs_b2["ok"] is False and any("mismatch" in e.lower() for e in hs_b2["errors"])
    assert read_json(desk["host_status"])["ok"] is True

    # Attack 3: B writes out-of-range fields (keep_all_days=1) + path traversal dir key -> B rejected, A unaffected!
    t3 = t2 + 900
    write_json(desk["sync_result"], make_sync_result("run_a_good_04", source="desktop", now_ts=t3))
    write_json(
        lap["sync_result"],
        {
            **make_sync_result("run_b_oob_04", source="laptop", vault_root="/home/alice", now_ts=t3),
            "keep_all_days": 1,
            "dirs": {"/data/../etc": {"files": 1, "rsync_rc": 0}},
        },
    )
    r3 = run_snap(ctx, now_ts=t3)
    assert r3.returncode != 0
    assert count_snaps("vault/sources/desktop") == 4
    assert count_snaps("vault/sources/laptop") == 1
    assert read_json(desk["host_status"])["ok"] is True

    # Attack 4: B replaces /state/laptop/sync-result.json with symlink to A's sync-result.json ->
    # B rejected by O_NOFOLLOW, A snapshots normally!
    t4 = t3 + 900
    write_json(desk["sync_result"], make_sync_result("run_a_good_05", source="desktop", now_ts=t4))
    lap["sync_result"].unlink()
    lap["sync_result"].symlink_to(desk["sync_result"])
    r4 = run_snap(ctx, now_ts=t4)
    assert r4.returncode != 0
    assert count_snaps("vault/sources/desktop") == 5
    assert count_snaps("vault/sources/laptop") == 1
    assert read_json(desk["host_status"])["ok"] is True
    assert read_json(lap["host_status"])["ok"] is False
    lap["sync_result"].unlink()

    # Attack 5: B replaces /state/laptop directory itself with symlink to /state/desktop ->
    # B rejected by O_DIRECTORY|O_NOFOLLOW, A snapshots normally!
    t5 = t4 + 900
    write_json(desk["sync_result"], make_sync_result("run_a_good_06", source="desktop", now_ts=t5))
    lap_state_dir = ctx["ct_state_dir"] / "laptop"
    lap_state_dir.rmdir()
    lap_state_dir.symlink_to(ctx["ct_state_dir"] / "desktop")
    r5 = run_snap(ctx, now_ts=t5)
    assert r5.returncode != 0
    assert count_snaps("vault/sources/desktop") == 6
    assert count_snaps("vault/sources/laptop") == 1
    assert read_json(desk["host_status"])["ok"] is True
    assert read_json(lap["host_status"])["ok"] is False

    # Still zero artifacts for unregistered 'rogue'!
    assert not (ctx["host_state_dir"] / "rogue.json").exists()
    assert not (ctx["ct_hoststatus_dir"] / "rogue" / "host-status.json").exists()


def test_snap_config_source_name_validation_and_collisions(tmp_path: Path) -> None:
    """snap.json strictly validates source names, 1:1 name/dataset/mountpoint mapping, collisions, and dup JSON keys."""
    snap_mod = load_script_module(Path(CODE_VAULT_SNAP_BIN), "code_vault_snap_val_mod")
    cfg_p = tmp_path / "snap_val.json"

    base: dict[str, Any] = {
        "parent_dataset": "vault/sources",
        "thinpool": "pve/data",
        "sources": {
            "desktop": {
                "dataset": "vault/sources/desktop",
                "mountpoint": "/vault/sources/desktop",
            }
        },
    }
    write_json(cfg_p, base)
    assert snap_mod.load_snap_config(str(cfg_p))[1] is None

    # Invalid source names
    for bad_name in ("", "Desktop", "my_pc", "-bad", "a" * 33, "a/b"):
        write_json(
            cfg_p,
            {
                **base,
                "sources": {
                    bad_name: {
                        "dataset": f"vault/sources/{bad_name}",
                        "mountpoint": f"/vault/sources/{bad_name}",
                    }
                },
            },
        )
        assert snap_mod.load_snap_config(str(cfg_p))[0] is None, f"should reject name {bad_name!r}"

    # Mismatched leaf in dataset or mountpoint
    for bad_sources in (
        {"desktop": {"dataset": "vault/sources/other", "mountpoint": "/vault/sources/desktop"}},
        {"desktop": {"dataset": "vault/sources/desktop", "mountpoint": "/vault/sources/other"}},
        {"desktop": {"dataset": "vault/wrongparent/desktop", "mountpoint": "/vault/sources/desktop"}},
        # Duplicate dataset / overlapping mountpoint without parent_dataset
        {
            "a": {"dataset": "vault/sources/a", "mountpoint": "/vault/sources/a"},
            "b": {"dataset": "vault/sources/a/b", "mountpoint": "/vault/sources/b"},
        },
        {
            "a": {"dataset": "vault/sources/a", "mountpoint": "/vault/sources/a"},
            "b": {"dataset": "vault/sources/b", "mountpoint": "/vault/sources/a/b"},
        },
    ):
        cand = {**base, "sources": bad_sources}
        if "a" in bad_sources:
            cand.pop("parent_dataset", None)
        write_json(cfg_p, cand)
        assert snap_mod.load_snap_config(str(cfg_p))[0] is None, f"should reject {bad_sources}"

    # Duplicate JSON key in raw snap.json rejected!
    raw_dup = (
        '{"thinpool": "pve/data", "sources": {'
        '"desktop": {"dataset": "vault/sources/desktop", "mountpoint": "/vault/sources/desktop"},'
        '"desktop": {"dataset": "vault/sources/desktop", "mountpoint": "/vault/sources/desktop"}'
        "}}"
    )
    cfg_p.write_text(raw_dup, encoding="utf-8")
    assert snap_mod.load_snap_config(str(cfg_p))[0] is None


def test_snap_takes_snapshot_holds_vault_and_writes_host_status(tmp_path: Path) -> None:
    paths = setup_snap_env(tmp_path)
    t0 = 1797150000
    write_json(paths["sync_result"], make_sync_result("run_00000001", now_ts=t0))

    r = run_snap(paths, now_ts=t0)
    assert r.returncode == 0, r.stderr

    zfs_st = fakezfs.load_state(str(paths["zfs_state"]))
    snaps = zfs_st["datasets"]["vault/sources/desktop"]["snapshots"]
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
    assert hs["source"] == "desktop"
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

    for idx in range(3):
        ts = t0 + idx * 1200
        write_json(paths["sync_result"], make_sync_result(f"run_init_000{idx}", now_ts=ts))
        assert run_snap(paths, now_ts=ts).returncode == 0

    zfs_before = fakezfs.load_state(str(paths["zfs_state"]))
    names_before = [s["name"] for s in zfs_before["datasets"]["vault/sources/desktop"]["snapshots"]]
    assert len(names_before) == 3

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
    names_after = [s["name"] for s in zfs_after["datasets"]["vault/sources/desktop"]["snapshots"]]
    assert names_after == names_before
    assert not any(c[0] == "destroy" for c in zfs_after["history"])


def test_snap_only_cleans_after_new_snapshot_and_sparsifies_day8_and_day31(tmp_path: Path) -> None:
    """Cleanup runs ONLY after a new snapshot is taken; verifies Day 8 sparsification & Day 32 expiry."""
    paths = setup_snap_env(tmp_path, keep_all_days=7, keep_daily_days_floor=30)

    def ts_local(y: int, m: int, d: int, h: int) -> int:
        return int(datetime.datetime(y, m, d, h, 0, 0).timestamp())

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

    t_day8 = ts_local(2026, 12, 9, 12)
    assert run_snap(paths, now_ts=t_day8).returncode == 0
    zfs_idle = fakezfs.load_state(str(paths["zfs_state"]))
    assert len(zfs_idle["datasets"]["vault/sources/desktop"]["snapshots"]) == 5
    assert not any(c[0] == "destroy" for c in zfs_idle["history"])

    write_json(paths["sync_result"], make_sync_result("run_d8_1200", now_ts=t_day8))
    assert run_snap(paths, now_ts=t_day8).returncode == 0
    zfs_d8 = fakezfs.load_state(str(paths["zfs_state"]))
    rem_d8 = {s["name"] for s in zfs_d8["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert "code-20261201-090000" not in rem_d8
    assert "code-20261201-140000" not in rem_d8
    assert "code-20261201-210000" in rem_d8
    assert "code-20261203-100000" in rem_d8
    assert "code-20261203-180000" in rem_d8
    assert "code-20261209-120000" in rem_d8

    t_day32 = ts_local(2027, 1, 2, 10)
    write_json(paths["sync_result"], make_sync_result("run_d32_1000", now_ts=t_day32))
    assert run_snap(paths, now_ts=t_day32).returncode == 0
    rem_d32 = {
        s["name"]
        for s in fakezfs.load_state(str(paths["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    }
    assert "code-20261201-210000" not in rem_d32
    assert "code-20261203-100000" not in rem_d32
    assert rem_d32 == {"code-20261203-180000", "code-20261209-120000", "code-20270102-100000"}


def test_snap_malicious_sync_result_rejected_replayed_or_rate_limited(tmp_path: Path) -> None:
    """Host treats sync-result.json as untrusted: oversize, symlink, invalid fields, replay, and floods blocked."""
    paths = setup_snap_env(tmp_path, min_interval_minutes=10)
    t0 = 1797150000

    write_json(paths["sync_result"], make_sync_result("run_hist_0001", now_ts=t0))
    assert run_snap(paths, now_ts=t0).returncode == 0
    write_json(paths["sync_result"], make_sync_result("run_hist_0002", now_ts=t0 + 900))
    assert run_snap(paths, now_ts=t0 + 900).returncode == 0

    def snap_count() -> int:
        return len(fakezfs.load_state(str(paths["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"])

    assert snap_count() == 2

    paths["sync_result"].write_text('{"x":"' + "a" * (256 * 1024 + 50) + '"}', encoding="utf-8")
    assert run_snap(paths, now_ts=t0 + 2000).returncode != 0
    assert read_json(paths["host_status"])["ok"] is False
    assert snap_count() == 2

    secret = tmp_path / "secret.json"
    write_json(secret, make_sync_result("run_sym_9999", now_ts=t0 + 2500))
    paths["sync_result"].unlink()
    paths["sync_result"].symlink_to(secret)
    assert run_snap(paths, now_ts=t0 + 2500).returncode != 0
    assert read_json(paths["host_status"])["ok"] is False
    assert snap_count() == 2
    paths["sync_result"].unlink()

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

    write_json(paths["sync_result"], make_sync_result("run_hist_0001", now_ts=t0 + 4000))
    r_rep = run_snap(paths, now_ts=t0 + 4000)
    assert r_rep.returncode == 0
    hs_rep = read_json(paths["host_status"])
    assert hs_rep["snapshot_taken"] is False
    assert any("replayed" in w.lower() for w in hs_rep["warnings"])
    assert snap_count() == 2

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
    assert fakezfs.load_state(str(paths["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"] == []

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

    t2 = t1 + 1800
    write_json(paths["sync_result"], make_sync_result("run_ext_0003", now_ts=t2, keep_all_days=20, keep_daily_days=60))
    assert run_snap(paths, now_ts=t2).returncode == 0
    hs2 = read_json(paths["host_status"])
    assert hs2["effective_retention"]["keep_all_days"] == 20
    assert hs2["effective_retention"]["keep_daily_days"] == 60


def test_snap_p0_2_unmounted_overlaid_zero_quota_parent_quota_thinpool_and_space_stops(tmp_path: Path) -> None:
    t0 = 1797150000

    for name, kwargs, expected_substr in (
        ("unmounted", {"ds_mounted": "no"}, "not mounted"),
        ("zero_quota", {"ds_quota": 0}, "quota"),
        ("parent_zero_quota", {"parent_quota": 0}, "parent dataset"),
        ("parent_quota_full", {"parent_used": int(180 * 1024**3 * 0.96), "parent_quota": 180 * 1024**3}, "parent dataset"),
        ("thinpool_full", {"thinpool_data_pct": 92.0, "thinpool_stop_percent": 90}, "thinpool"),
        ("pool_full", {"pool_capacity": 95, "pool_stop_percent": 95}, "pool_stop_percent"),
        ("quota_full", {"ds_used": int(120 * 1024**3 * 0.96), "ds_quota": 120 * 1024**3}, "usage"),
    ):
        p = setup_snap_env(tmp_path / name, **kwargs)
        write_json(p["sync_result"], make_sync_result(f"run_{name}_01", now_ts=t0))
        r = run_snap(p, now_ts=t0)
        assert r.returncode != 0
        hs = read_json(p["host_status"])
        assert hs["ok"] is False and hs["snapshot_taken"] is False
        assert any(expected_substr in e.lower() or "usage" in e.lower() for e in hs["errors"])

    p_ov = setup_snap_env(tmp_path / "overlay")
    zfs_ov = fakezfs.load_state(str(p_ov["zfs_state"]))
    zfs_ov["mounts"] = {str(p_ov["mountpoint"]): {"source": "/dev/sda1", "fstype": "ext4"}}
    fakezfs.save_state(str(p_ov["zfs_state"]), zfs_ov)
    write_json(p_ov["sync_result"], make_sync_result("run_overlay_01", now_ts=t0))
    assert run_snap(p_ov, now_ts=t0).returncode != 0
    assert read_json(p_ov["host_status"])["snapshot_taken"] is False


def test_snap_clock_rollback_guid_mismatch_final_list_fail_and_p1_5_stop(tmp_path: Path) -> None:
    t_now = 1797150000

    p_g = setup_snap_env(tmp_path / "guid_mm")
    zfs_g = fakezfs.load_state(str(p_g["zfs_state"]))
    fakezfs.add_snapshot(
        zfs_g, "vault/sources/desktop", "code-20250101-000000", creation=1700000000, guid="REAL_G", createtxg=101, holds={"vault": 1700000000}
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

    p_fl = setup_snap_env(tmp_path / "final_list")
    zfs_fl = fakezfs.load_state(str(p_fl["zfs_state"]))
    zfs_fl["fail_rules"] = [{"cmd": "list", "target": "createtxg,guid", "rc": 1, "stderr": "list io err"}]
    fakezfs.save_state(str(p_fl["zfs_state"]), zfs_fl)
    write_json(p_fl["sync_result"], make_sync_result("run_fl_0001", now_ts=t_now))
    assert run_snap(p_fl, now_ts=t_now).returncode != 0
    assert any("final snapshot list query failed" in e for e in read_json(p_fl["host_status"])["errors"])

    p_d = setup_snap_env(tmp_path / "p15_stop")
    zfs_d = fakezfs.load_state(str(p_d["zfs_state"]))
    snaps_rec: dict[str, Any] = {}
    for name, txg, guid, pve_t in (
        ("code-20261101-100000", 101, "G101", t_now - 40 * 86400),
        ("code-20261102-100000", 102, "G102", t_now - 39 * 86400),
    ):
        fakezfs.add_snapshot(
            zfs_d, "vault/sources/desktop", name, creation=pve_t, guid=guid, createtxg=txg, holds={"vault": pve_t}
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
    rem_d = {s["name"]: s for s in zfs_d_after["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert "code-20261101-100000" in rem_d and "code-20261102-100000" in rem_d
    assert "vault" in rem_d["code-20261102-100000"]["holds"]
    assert not any(c[0] == "destroy" and "code-20261102-100000" in c[1] for c in zfs_d_after["history"])


def test_snap_units_flock_and_readme_multihost_and_rollback_script(tmp_path: Path) -> None:
    service = (SYSTEM_DIR / "code-vault-snap.service").read_text(encoding="utf-8")
    timer = (SYSTEM_DIR / "code-vault-snap.timer").read_text(encoding="utf-8")
    assert "MemoryMax=" in service
    assert "TasksMax=" in service
    assert "PrivateNetwork=yes" in service
    assert "OnCalendar=*:0/5" in timer
    assert "Persistent=true" in timer

    p_flk = setup_snap_env(tmp_path / "flock")
    with open(p_flk["snap_lock"], "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        r_lk = run_snap(p_flk, now_ts=1797150000)
        assert r_lk.returncode != 0 and "already running" in r_lk.stderr.lower()

    readme = (SYSTEM_DIR / "README.md").read_text(encoding="utf-8")
    assert "vault/desktop-code" not in readme
    for required in (
        "vault/sources",
        "vault/sources/desktop",
        "mp=/mirror/desktop",
        "mp=/state",
        "mp=/hoststatus,ro=1",
        "手动添加一台电脑",
        "pct set",
        "pct create",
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

    def run_rb(auth_file: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/usr/bin/bash", "-c", f"set -euo pipefail\n{snippet}\nremove_root_marked_auth_lines \"$1\"\n", "rb", str(auth_file)],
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

    sym_dir = tmp_path / "c2"
    sym_dir.mkdir()
    sym_auth = sym_dir / "authorized_keys"
    sym_auth.symlink_to(auth1)
    assert run_rb(sym_auth).returncode != 0
