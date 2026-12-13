"""Tests for system/zfs-autosnap."""

from __future__ import annotations

import datetime
import json
import stat
import subprocess
from pathlib import Path

import pytest

import fakezfs
from conftest import (
    AUTOSNAP_BIN,
    base_env,
    load_script_module,
    read_json,
    read_logger_lines,
    write_json,
)


def _run_autosnap(
    label: str,
    state_path: Path,
    config_path: Path,
    status_path: Path,
    log_path: Path,
    now_ts: int | None = None,
) -> subprocess.CompletedProcess[str]:
    extra = {
        "FAKEZFS_STATE": str(state_path),
        "ZFS_AUTOSNAP_CONFIG": str(config_path),
        "ZFS_AUTOSNAP_STATUS": str(status_path),
        "FAKELOGGER_LOG": str(log_path),
    }
    if now_ts is not None:
        extra["ZFS_AUTOSNAP_NOW"] = str(now_ts)
    return subprocess.run(
        [AUTOSNAP_BIN, label],
        env=base_env(extra),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )


def test_invalid_cli_usage(tmp_path: Path) -> None:
    proc = subprocess.run(
        [AUTOSNAP_BIN, "monthly"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "usage" in proc.stderr.lower()

    proc_empty = subprocess.run(
        [AUTOSNAP_BIN],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert proc_empty.returncode == 2


def test_snapshot_hold_dedup_and_same_minute_idempotent(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    sub_dir = data_dir / "projects"
    home_dir = tmp_path / "home"
    user_dir = home_dir / "spp"
    sub_dir.mkdir(parents=True)
    user_dir.mkdir(parents=True)

    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/DATA", mountpoint=str(data_dir), mounted="yes")
    fakezfs.add_dataset(state, "rpool/HOME", mountpoint=str(home_dir), mounted="yes")
    # Unmounted dataset sharing the same mountpoint must be ignored!
    fakezfs.add_dataset(state, "rpool/DATA_UNMOUNTED", mountpoint=str(data_dir), mounted="no")
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    write_json(
        config_path,
        {
            "dirs": [str(data_dir), str(sub_dir), str(user_dir)],
            "dir_datasets": {
                str(data_dir): "rpool/DATA",
                str(sub_dir): "rpool/DATA",
                str(user_dir): "rpool/HOME",
            },
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        },
    )
    status_path = tmp_path / "status.json"
    log_path = tmp_path / "logger.jsonl"

    now_ts = 1797100800
    stamp = datetime.datetime.fromtimestamp(now_ts).strftime("%Y%m%d-%H%M")

    res = _run_autosnap("hourly", state_path, config_path, status_path, log_path, now_ts=now_ts)
    assert res.returncode == 0, res.stderr

    st = fakezfs.load_state(str(state_path))
    # Verify non-recursive snapshot and dedup (data_dir + sub_dir -> single snapshot on rpool/DATA).
    snap_cmds = [cmd for cmd in st["history"] if cmd[0] == "snapshot"]
    assert snap_cmds == [
        ["snapshot", f"rpool/DATA@auto-hourly-{stamp}"],
        ["snapshot", f"rpool/HOME@auto-hourly-{stamp}"],
    ]
    assert all("-r" not in cmd for cmd in snap_cmds)

    # Verify autosnap hold applied to both snapshots.
    assert "autosnap" in st["datasets"]["rpool/DATA"]["snapshots"][0]["holds"]
    assert "autosnap" in st["datasets"]["rpool/HOME"]["snapshots"][0]["holds"]
    assert st["datasets"]["rpool/DATA_UNMOUNTED"]["snapshots"] == []

    # Verify status.json structure and permissions (0644).
    status = read_json(status_path)
    assert stat.S_IMODE(status_path.stat().st_mode) == 0o644
    assert status["datasets_known"] == ["rpool/DATA", "rpool/HOME"]
    assert status["hourly"]["ok"] is True
    assert status["hourly"]["errors"] == []
    assert status["hourly"]["snapshots"] == {
        "rpool/DATA": f"rpool/DATA@auto-hourly-{stamp}",
        "rpool/HOME": f"rpool/HOME@auto-hourly-{stamp}",
    }

    # Running again in the same minute must treat existing snapshot as success.
    res2 = _run_autosnap("hourly", state_path, config_path, status_path, log_path, now_ts=now_ts)
    assert res2.returncode == 0, res2.stderr
    assert read_json(status_path)["hourly"]["ok"] is True


def test_missing_config_uses_defaults(tmp_path: Path) -> None:
    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    # Use virtual mountpoints matching DEFAULT_CONFIG (/data, /home/spp).
    # Note: fake mountpoints match real host /data and /home if they exist, so test
    # whether default config resolves /data and /home/spp via fakezfs.
    fakezfs.add_dataset(state, "rpool/DATA", mountpoint="/data", mounted="yes")
    fakezfs.add_dataset(state, "rpool/USERDATA/home_j9vkcm", mountpoint="/home", mounted="yes")
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "nonexistent-config.json"
    status_path = tmp_path / "status.json"
    log_path = tmp_path / "logger.jsonl"

    res = _run_autosnap("frequent", state_path, config_path, status_path, log_path, now_ts=1797100800)
    # Missing config uses DEFAULT_CONFIG (/data, /home/spp) and still takes protective snapshots,
    # while flagging missing trusted dir_datasets mapping (requiring `seed-map`) and skipping cleanup!
    assert res.returncode != 0
    status = read_json(status_path)
    assert status["datasets_known"] == ["rpool/DATA", "rpool/USERDATA/home_j9vkcm"]
    assert "dir_datasets" not in status
    assert any("seed-map" in e for e in status["frequent"]["errors"])
    st = fakezfs.load_state(str(state_path))
    assert len(st["datasets"]["rpool/DATA"]["snapshots"]) == 1
    assert len(st["datasets"]["rpool/USERDATA/home_j9vkcm"]["snapshots"]) == 1


def test_first_run_migration_idempotent_and_ignores_manual(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/DATA", mountpoint=str(data_dir), mounted="yes")
    # Pre-existing @auto-* snapshots: one without hold, one already held, one manual snapshot.
    fakezfs.add_snapshot(state, "rpool/DATA", "auto-daily-20261201-0000", creation=1796000000)
    fakezfs.add_snapshot(
        state,
        "rpool/DATA",
        "auto-hourly-20261210-0000",
        creation=1796900000,
        holds={"autosnap": 1796900001},
    )
    fakezfs.add_snapshot(state, "rpool/DATA", "manual-before-upgrade", creation=1796950000)
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    write_json(
        config_path,
        {
            "dirs": [str(data_dir)],
            "dir_datasets": {str(data_dir): "rpool/DATA"},
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        },
    )
    status_path = tmp_path / "status.json"
    log_path = tmp_path / "logger.jsonl"

    res = _run_autosnap("hourly", state_path, config_path, status_path, log_path, now_ts=1797100800)
    assert res.returncode == 0, res.stderr

    st = fakezfs.load_state(str(state_path))
    snaps_by_name = {s["name"]: s for s in st["datasets"]["rpool/DATA"]["snapshots"]}
    # Unheld @auto-daily-* received autosnap hold.
    assert "autosnap" in snaps_by_name["auto-daily-20261201-0000"]["holds"]
    # Already-held @auto-hourly-* stayed held without redundant hold call.
    assert "autosnap" in snaps_by_name["auto-hourly-20261210-0000"]["holds"]
    hold_cmds = [c for c in st["history"] if c[0] == "hold"]
    assert ["hold", "autosnap", "rpool/DATA@auto-hourly-20261210-0000"] not in hold_cmds
    # Manual snapshot untouched.
    assert snaps_by_name["manual-before-upgrade"]["holds"] == {}


def test_count_cleanup_preserves_other_labels_and_manual(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/DATA", mountpoint=str(data_dir), mounted="yes")
    base_ts = 1797000000
    for idx in range(5):
        ts = base_ts + idx * 3600
        stamp = datetime.datetime.fromtimestamp(ts).strftime("%Y%m%d-%H%M")
        fakezfs.add_snapshot(
            state,
            "rpool/DATA",
            f"auto-hourly-{stamp}",
            creation=ts,
            holds={"autosnap": ts},
        )
    # Different label and manual snapshot must NEVER be deleted by hourly run.
    fakezfs.add_snapshot(
        state,
        "rpool/DATA",
        "auto-daily-20261201-0000",
        creation=base_ts - 86400,
        holds={"autosnap": base_ts - 86400},
    )
    fakezfs.add_snapshot(state, "rpool/DATA", "manual-keep", creation=base_ts - 99999)
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    write_json(
        config_path,
        {
            "dirs": [str(data_dir)],
            "dir_datasets": {str(data_dir): "rpool/DATA"},
            "keep": {"frequent": 96, "hourly": 3, "daily": 90, "weekly": 52},
        },
    )
    status_path = tmp_path / "status.json"
    write_json(
        status_path,
        {"datasets_known": ["rpool/DATA"], "migrated_datasets": ["rpool/DATA"]},
    )
    log_path = tmp_path / "logger.jsonl"

    new_ts = base_ts + 5 * 3600
    res = _run_autosnap("hourly", state_path, config_path, status_path, log_path, now_ts=new_ts)
    assert res.returncode == 0, res.stderr

    st = fakezfs.load_state(str(state_path))
    remaining_names = [s["name"] for s in st["datasets"]["rpool/DATA"]["snapshots"]]
    hourly_remaining = [n for n in remaining_names if n.startswith("auto-hourly-")]
    assert len(hourly_remaining) == 3
    assert "auto-daily-20261201-0000" in remaining_names
    assert "manual-keep" in remaining_names

    # Verify release autosnap occurred before destroy for each deleted snapshot.
    hist = st["history"]
    destroy_indices = [i for i, cmd in enumerate(hist) if cmd[0] == "destroy"]
    assert len(destroy_indices) == 3
    for d_idx in destroy_indices:
        snap = hist[d_idx][1]
        rel_indices = [
            i for i, cmd in enumerate(hist) if cmd == ["release", "autosnap", snap]
        ]
        assert rel_indices and rel_indices[0] < d_idx


def test_removed_dataset_time_cleanup_and_never_delete_newest(tmp_path: Path) -> None:
    active_dir = tmp_path / "active"
    active_dir.mkdir()
    removed_dir = tmp_path / "removed"
    removed_dir.mkdir()

    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/ACTIVE", mountpoint=str(active_dir), mounted="yes")
    fakezfs.add_dataset(state, "rpool/OLD", mountpoint=str(removed_dir), mounted="yes")

    now_ts = 1797500000
    # keep.hourly = 4 -> window is 4 * 3600 = 14400s.
    # Put 3 snapshots on rpool/OLD, ALL older than keep*interval (count <= keep, so ONLY time rule fires!).
    # Oldest two must be deleted, NEWEST ONE must NEVER be deleted!
    fakezfs.add_snapshot(
        state,
        "rpool/OLD",
        "auto-hourly-20261201-0100",
        creation=now_ts - 10 * 3600,
        holds={"autosnap": now_ts - 10 * 3600},
    )
    fakezfs.add_snapshot(
        state,
        "rpool/OLD",
        "auto-hourly-20261201-0200",
        creation=now_ts - 8 * 3600,
        holds={"autosnap": now_ts - 8 * 3600},
    )
    fakezfs.add_snapshot(
        state,
        "rpool/OLD",
        "auto-hourly-20261201-0300",
        creation=now_ts - 6 * 3600,
        holds={"autosnap": now_ts - 6 * 3600},
    )
    # Also test a second removed dataset where one snapshot is still INSIDE the window.
    fakezfs.add_dataset(state, "rpool/OLD2", mountpoint=str(tmp_path / "removed2"), mounted="yes")
    fakezfs.add_snapshot(
        state,
        "rpool/OLD2",
        "auto-hourly-20261201-0000",
        creation=now_ts - 6 * 3600,
        holds={"autosnap": now_ts - 6 * 3600},
    )
    fakezfs.add_snapshot(
        state,
        "rpool/OLD2",
        "auto-hourly-20261201-0400",
        creation=now_ts - 2 * 3600,
        holds={"autosnap": now_ts - 2 * 3600},
    )
    fakezfs.add_snapshot(
        state,
        "rpool/OLD2",
        "auto-hourly-20261201-0500",
        creation=now_ts - 1 * 3600,
        holds={"autosnap": now_ts - 1 * 3600},
    )
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    write_json(
        config_path,
        {
            "dirs": [str(active_dir)],
            "dir_datasets": {str(active_dir): "rpool/ACTIVE"},
            "keep": {"frequent": 96, "hourly": 4, "daily": 90, "weekly": 52},
            "retired": {
                "rpool/OLD": "2026-12-01T00:00:00+00:00",
                "rpool/OLD2": "2026-12-01T00:00:00+00:00",
            },
        },
    )
    status_path = tmp_path / "status.json"
    write_json(
        status_path,
        {
            "datasets_known": ["rpool/ACTIVE", "rpool/OLD", "rpool/OLD2"],
            "migrated_datasets": ["rpool/ACTIVE", "rpool/OLD", "rpool/OLD2"],
        },
    )
    log_path = tmp_path / "logger.jsonl"

    res = _run_autosnap("hourly", state_path, config_path, status_path, log_path, now_ts=now_ts)
    assert res.returncode == 0, res.stderr

    st = fakezfs.load_state(str(state_path))
    old_snaps = [s["name"] for s in st["datasets"]["rpool/OLD"]["snapshots"]]
    # Only the newest 1 survives even though all 3 were past keep*interval!
    assert old_snaps == ["auto-hourly-20261201-0300"]

    # rpool/OLD2: expired one deleted, two within keep*interval preserved.
    old2_snaps = [s["name"] for s in st["datasets"]["rpool/OLD2"]["snapshots"]]
    assert old2_snaps == ["auto-hourly-20261201-0400", "auto-hourly-20261201-0500"]


def test_vault_hold_skipped_without_error_and_autosnap_not_readded(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/DATA", mountpoint=str(data_dir), mounted="yes")
    base_ts = 1797000000
    # Snapshot 0 has BOTH autosnap and vault holds.
    fakezfs.add_snapshot(
        state,
        "rpool/DATA",
        "auto-hourly-20261210-0000",
        creation=base_ts,
        holds={"autosnap": base_ts, "vault": base_ts},
    )
    fakezfs.add_snapshot(
        state,
        "rpool/DATA",
        "auto-hourly-20261210-0100",
        creation=base_ts + 3600,
        holds={"autosnap": base_ts + 3600},
    )
    fakezfs.add_snapshot(
        state,
        "rpool/DATA",
        "auto-hourly-20261210-0200",
        creation=base_ts + 7200,
        holds={"autosnap": base_ts + 7200},
    )
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    write_json(
        config_path,
        {
            "dirs": [str(data_dir)],
            "dir_datasets": {str(data_dir): "rpool/DATA"},
            "keep": {"frequent": 96, "hourly": 2, "daily": 90, "weekly": 52},
        },
    )
    status_path = tmp_path / "status.json"
    log_path = tmp_path / "logger.jsonl"

    # Run 1 (also performs first-run migration on rpool/DATA):
    # Creates snap3; keeps snap2 + snap3; tries to delete snap0 (vault held) and snap1 (deleted).
    res1 = _run_autosnap(
        "hourly", state_path, config_path, status_path, log_path, now_ts=base_ts + 10800
    )
    assert res1.returncode == 0, res1.stderr
    status1 = read_json(status_path)
    assert status1["hourly"]["ok"] is True
    assert status1["hourly"]["errors"] == []

    st1 = fakezfs.load_state(str(state_path))
    snaps1 = {s["name"]: s for s in st1["datasets"]["rpool/DATA"]["snapshots"]}
    # snap1 destroyed; snap0 skipped because of vault hold; autosnap released and NOT re-added!
    assert "auto-hourly-20261210-0100" not in snaps1
    assert "auto-hourly-20261210-0000" in snaps1
    assert set(snaps1["auto-hourly-20261210-0000"]["holds"].keys()) == {"vault"}
    # Logged skip message.
    logs = read_logger_lines(log_path)
    assert any("skip destroy" in " ".join(line) and "vault" in " ".join(line) for line in logs)

    # Run 2: snap0 STILL has vault hold -> must stay without autosnap hold, still no error!
    res2 = _run_autosnap(
        "hourly", state_path, config_path, status_path, log_path, now_ts=base_ts + 14400
    )
    assert res2.returncode == 0, res2.stderr
    st2 = fakezfs.load_state(str(state_path))
    snaps2 = {s["name"]: s for s in st2["datasets"]["rpool/DATA"]["snapshots"]}
    assert set(snaps2["auto-hourly-20261210-0000"]["holds"].keys()) == {"vault"}

    # Simulate PVE releasing vault hold on snap0; Run 3 must now destroy snap0 cleanly!
    snaps2["auto-hourly-20261210-0000"]["holds"].clear()
    fakezfs.save_state(str(state_path), st2)

    res3 = _run_autosnap(
        "hourly", state_path, config_path, status_path, log_path, now_ts=base_ts + 18000
    )
    assert res3.returncode == 0, res3.stderr
    st3 = fakezfs.load_state(str(state_path))
    names3 = [s["name"] for s in st3["datasets"]["rpool/DATA"]["snapshots"]]
    assert "auto-hourly-20261210-0000" not in names3


def test_errors_not_swallowed_snapshot_failure_and_non_zfs_dir(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    non_zfs_dir = tmp_path / "outside"
    data_dir.mkdir()
    non_zfs_dir.mkdir()

    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/DATA", mountpoint=str(data_dir), mounted="yes")
    state["fail_rules"].append(
        {"cmd": "snapshot", "target": "rpool/DATA@", "rc": 1, "stderr": "out of space"}
    )
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    write_json(
        config_path,
        {
            "dirs": [str(data_dir), str(non_zfs_dir)],
            "dir_datasets": {str(data_dir): "rpool/DATA"},
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        },
    )
    status_path = tmp_path / "status.json"
    log_path = tmp_path / "logger.jsonl"

    res = _run_autosnap("daily", state_path, config_path, status_path, log_path, now_ts=1797100800)
    assert res.returncode != 0
    assert "out of space" in res.stderr
    assert str(non_zfs_dir) in res.stderr

    status = read_json(status_path)
    assert status["daily"]["ok"] is False
    assert len(status["daily"]["errors"]) == 2
    assert any("out of space" in e for e in status["daily"]["errors"])
    assert any("not on a mounted ZFS" in e for e in status["daily"]["errors"])


def test_destroy_non_hold_failure_is_recorded_as_error(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/DATA", mountpoint=str(data_dir), mounted="yes")
    base_ts = 1797000000
    fakezfs.add_snapshot(
        state,
        "rpool/DATA",
        "auto-weekly-20261101-0000",
        creation=base_ts,
        holds={"autosnap": base_ts},
    )
    fakezfs.add_snapshot(
        state,
        "rpool/DATA",
        "auto-weekly-20261108-0000",
        creation=base_ts + 604800,
        holds={"autosnap": base_ts + 604800},
    )
    state["fail_rules"].append(
        {"cmd": "destroy", "target": "auto-weekly-20261101-0000", "rc": 1, "stderr": "I/O error"}
    )
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    write_json(
        config_path,
        {
            "dirs": [str(data_dir)],
            "dir_datasets": {str(data_dir): "rpool/DATA"},
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 2},
        },
    )
    status_path = tmp_path / "status.json"
    write_json(
        status_path,
        {"datasets_known": ["rpool/DATA"], "migrated_datasets": ["rpool/DATA"]},
    )
    log_path = tmp_path / "logger.jsonl"

    res = _run_autosnap(
        "weekly", state_path, config_path, status_path, log_path, now_ts=base_ts + 2 * 604800
    )
    assert res.returncode != 0
    assert "I/O error" in res.stderr
    status = read_json(status_path)
    assert status["weekly"]["ok"] is False
    assert any("I/O error" in e for e in status["weekly"]["errors"])


def test_status_preserves_other_labels(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/DATA", mountpoint=str(data_dir), mounted="yes")
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    write_json(
        config_path,
        {
            "dirs": [str(data_dir)],
            "dir_datasets": {str(data_dir): "rpool/DATA"},
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        },
    )
    status_path = tmp_path / "status.json"
    log_path = tmp_path / "logger.jsonl"

    assert _run_autosnap("frequent", state_path, config_path, status_path, log_path, now_ts=1797100000).returncode == 0
    assert _run_autosnap("hourly", state_path, config_path, status_path, log_path, now_ts=1797103600).returncode == 0

    status = read_json(status_path)
    assert "frequent" in status and status["frequent"]["ok"] is True
    assert "hourly" in status and status["hourly"]["ok"] is True


def test_hold_failure_and_non_zfs_submount_recorded_as_errors(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/ROOT", mountpoint="/", mounted="yes")
    fakezfs.add_dataset(state, "rpool/DATA", mountpoint=str(data_dir), mounted="yes")
    state["fail_rules"].append(
        {"cmd": "hold", "target": "rpool/DATA@", "rc": 1, "stderr": "hold failed"}
    )
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    # tmp_path / "outside" lives on tmpfs (/tmp) whereas "/" is a different st_dev!
    outside = tmp_path / "outside"
    outside.mkdir()
    write_json(
        config_path,
        {
            "dirs": [str(data_dir), str(outside)],
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        },
    )
    status_path = tmp_path / "status.json"
    log_path = tmp_path / "logger.jsonl"

    res = _run_autosnap("hourly", state_path, config_path, status_path, log_path, now_ts=1797100800)
    assert res.returncode != 0
    status = read_json(status_path)
    assert status["hourly"]["ok"] is False
    assert any("hold failed" in e for e in status["hourly"]["errors"])
    assert any("non-ZFS filesystem" in e for e in status["hourly"]["errors"])


def test_p1_5_unmounted_subdataset_fallback_to_parent_blocks_all_cleanup(tmp_path: Path) -> None:
    """Repro P1-5: sub-dataset temporarily unmounts and dir resolves to parent dataset."""
    parent_dir = tmp_path / "parent"
    sub_dir = parent_dir / "data"
    home_dir = parent_dir / "home"
    sub_dir.mkdir(parents=True)
    home_dir.mkdir(parents=True)

    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/PARENT", mountpoint=str(parent_dir), mounted="yes")
    fakezfs.add_dataset(state, "rpool/DATA", mountpoint=str(sub_dir), mounted="yes")
    fakezfs.add_dataset(state, "rpool/HOME", mountpoint=str(home_dir), mounted="yes")
    t0 = 1797000000
    for i in range(4):
        ts = t0 + i * 3600
        stamp = datetime.datetime.fromtimestamp(ts).strftime("%Y%m%d-%H%M")
        fakezfs.add_snapshot(
            state, "rpool/DATA", f"auto-hourly-{stamp}", creation=ts, holds={"autosnap": ts}
        )
        fakezfs.add_snapshot(
            state, "rpool/HOME", f"auto-hourly-{stamp}", creation=ts, holds={"autosnap": ts}
        )
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    write_json(
        config_path,
        {
            "dirs": [str(sub_dir), str(home_dir)],
            "dir_datasets": {str(sub_dir): "rpool/DATA", str(home_dir): "rpool/HOME"},
            "keep": {"frequent": 96, "hourly": 2, "daily": 90, "weekly": 52},
            "retired": {},
        },
    )
    status_path = tmp_path / "status.json"
    log_path = tmp_path / "logger.jsonl"

    # Run 1 (healthy): verifies trusted mapping from config.json and NEVER writes dir_datasets to status.json!
    r1 = _run_autosnap("hourly", state_path, config_path, status_path, log_path, now_ts=t0 + 4 * 3600)
    assert r1.returncode == 0, r1.stderr
    st_json = read_json(status_path)
    assert "dir_datasets" not in st_json

    # Temporarily unmount rpool/DATA -> sub_dir now matches parent rpool/PARENT!
    zfs_st = fakezfs.load_state(str(state_path))
    zfs_st["datasets"]["rpool/DATA"]["mounted"] = "no"
    data_snaps_before = [s["name"] for s in zfs_st["datasets"]["rpool/DATA"]["snapshots"]]
    home_snaps_before = [s["name"] for s in zfs_st["datasets"]["rpool/HOME"]["snapshots"]]
    fakezfs.save_state(str(state_path), zfs_st)

    # Run 2 (10 hours later so rpool/DATA snapshots would be past keep*interval if treated as retired!):
    r2 = _run_autosnap("hourly", state_path, config_path, status_path, log_path, now_ts=t0 + 20 * 3600)
    assert r2.returncode != 0
    st2 = read_json(status_path)
    assert st2["hourly"]["ok"] is False
    assert any("expected trusted dataset rpool/DATA" in e for e in st2["hourly"]["errors"])

    zfs_after = fakezfs.load_state(str(state_path))
    # Parent dataset was NOT snapshotted!
    assert zfs_after["datasets"]["rpool/PARENT"]["snapshots"] == []
    # Zero historical snapshots deleted on rpool/DATA OR rpool/HOME!
    assert [s["name"] for s in zfs_after["datasets"]["rpool/DATA"]["snapshots"]] == data_snaps_before
    for snap in home_snaps_before:
        assert snap in [s["name"] for s in zfs_after["datasets"]["rpool/HOME"]["snapshots"]]


def test_p1_5_unretired_known_dataset_not_cleaned_and_errors(tmp_path: Path) -> None:
    """Known dataset missing from active_set without being in config.retired must NOT be cleaned."""
    active_dir = tmp_path / "active"
    active_dir.mkdir()
    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/ACTIVE", mountpoint=str(active_dir), mounted="yes")
    fakezfs.add_dataset(state, "rpool/STALE", mountpoint=str(tmp_path / "stale"), mounted="yes")
    now_ts = 1797500000
    for idx in range(3):
        ts = now_ts - (10 - idx) * 3600
        fakezfs.add_snapshot(
            state,
            "rpool/STALE",
            f"auto-hourly-20261201-0{idx}00",
            creation=ts,
            holds={"autosnap": ts},
        )
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    write_json(
        config_path,
        {
            "dirs": [str(active_dir)],
            "keep": {"frequent": 96, "hourly": 2, "daily": 90, "weekly": 52},
            "retired": {},
        },
    )
    status_path = tmp_path / "status.json"
    write_json(
        status_path,
        {
            "datasets_known": ["rpool/ACTIVE", "rpool/STALE"],
            "migrated_datasets": ["rpool/ACTIVE", "rpool/STALE"],
        },
    )
    log_path = tmp_path / "logger.jsonl"

    res = _run_autosnap("hourly", state_path, config_path, status_path, log_path, now_ts=now_ts)
    assert res.returncode != 0
    assert any("rpool/STALE" in e and "retired" in e for e in read_json(status_path)["hourly"]["errors"])

    st_after = fakezfs.load_state(str(state_path))
    assert len(st_after["datasets"]["rpool/STALE"]["snapshots"]) == 3


def test_p1_6_clock_rollback_skips_all_cleanup_and_protects_new_snapshot(tmp_path: Path) -> None:
    """Repro P1-6: keep=24 with clock rollback must protect newly created snapshot and skip all cleanup."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/DATA", mountpoint=str(data_dir), mounted="yes")

    future_base = 1800000000
    for i in range(24):
        ts = future_base + i * 3600
        stamp = datetime.datetime.fromtimestamp(ts).strftime("%Y%m%d-%H%M")
        fakezfs.add_snapshot(
            state,
            "rpool/DATA",
            f"auto-hourly-{stamp}",
            creation=ts,
            createtxg=1000 + i,
            holds={"autosnap": ts},
        )
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    write_json(
        config_path,
        {
            "dirs": [str(data_dir)],
            "keep": {"frequent": 96, "hourly": 24, "daily": 90, "weekly": 52},
            "retired": {},
        },
    )
    status_path = tmp_path / "status.json"
    write_json(
        status_path,
        {"datasets_known": ["rpool/DATA"], "migrated_datasets": ["rpool/DATA"]},
    )
    log_path = tmp_path / "logger.jsonl"

    # Clock rolled back 10 days earlier than the existing snapshots!
    rollback_now = future_base - 10 * 86400
    new_stamp = datetime.datetime.fromtimestamp(rollback_now).strftime("%Y%m%d-%H%M")
    res = _run_autosnap("hourly", state_path, config_path, status_path, log_path, now_ts=rollback_now)
    assert res.returncode != 0
    status = read_json(status_path)
    assert status["hourly"]["ok"] is False
    assert any("clock rollback" in e.lower() for e in status["hourly"]["errors"])

    st_after = fakezfs.load_state(str(state_path))
    snaps = st_after["datasets"]["rpool/DATA"]["snapshots"]
    # All 24 historical snapshots PLUS the newly created snapshot survive (zero deleted!).
    assert len(snaps) == 25
    assert f"auto-hourly-{new_stamp}" in [s["name"] for s in snaps]
    assert not any(cmd[0] == "destroy" for cmd in st_after["history"])


def test_p1_6_sorts_by_createtxg_not_creation(tmp_path: Path) -> None:
    """When clock has recovered, cleanup uses createtxg ordering rather than skewed creation."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/DATA", mountpoint=str(data_dir), mounted="yes")

    # Older TXG 200 has LATER creation (1797105000) than newer TXG 201 (1797100000)!
    fakezfs.add_snapshot(
        state,
        "rpool/DATA",
        "auto-hourly-20261212-0300",
        creation=1797105000,
        createtxg=200,
        holds={"autosnap": 1797105000},
    )
    fakezfs.add_snapshot(
        state,
        "rpool/DATA",
        "auto-hourly-20261212-0100",
        creation=1797100000,
        createtxg=201,
        holds={"autosnap": 1797100000},
    )
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    write_json(
        config_path,
        {
            "dirs": [str(data_dir)],
            "dir_datasets": {str(data_dir): "rpool/DATA"},
            "keep": {"frequent": 96, "hourly": 2, "daily": 90, "weekly": 52},
            "retired": {},
        },
    )
    status_path = tmp_path / "status.json"
    write_json(
        status_path,
        {"datasets_known": ["rpool/DATA"], "migrated_datasets": ["rpool/DATA"]},
    )
    log_path = tmp_path / "logger.jsonl"

    # now_ts is >= max_creation (1797105000), so cleanup proceeds by createtxg:
    # TXG 200 must be deleted, TXG 201 and new TXG 202 must survive!
    now_ts = 1797109000
    res = _run_autosnap("hourly", state_path, config_path, status_path, log_path, now_ts=now_ts)
    assert res.returncode == 0, res.stderr

    st_after = fakezfs.load_state(str(state_path))
    remaining = [s["name"] for s in st_after["datasets"]["rpool/DATA"]["snapshots"]]
    assert "auto-hourly-20261212-0300" not in remaining
    assert "auto-hourly-20261212-0100" in remaining
    assert len(remaining) == 2


def test_keep_min_one_supported(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/DATA", mountpoint=str(data_dir), mounted="yes")
    fakezfs.add_snapshot(
        state,
        "rpool/DATA",
        "auto-frequent-20261212-0000",
        creation=1797100000,
        holds={"autosnap": 1797100000},
    )
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    write_json(
        config_path,
        {
            "dirs": [str(data_dir)],
            "dir_datasets": {str(data_dir): "rpool/DATA"},
            "keep": {"frequent": 1, "hourly": 1, "daily": 1, "weekly": 1},
            "retired": {},
        },
    )
    status_path = tmp_path / "status.json"
    write_json(
        status_path,
        {"datasets_known": ["rpool/DATA"], "migrated_datasets": ["rpool/DATA"]},
    )
    log_path = tmp_path / "logger.jsonl"

    res = _run_autosnap("frequent", state_path, config_path, status_path, log_path, now_ts=1797100900)
    assert res.returncode == 0, res.stderr
    st_after = fakezfs.load_state(str(state_path))
    assert len(st_after["datasets"]["rpool/DATA"]["snapshots"]) == 1


def test_p1_5_repro_case1_missing_known_dataset_without_dir_map_skips_all_cleanup(
    tmp_path: Path,
) -> None:
    """Repro review P1-5 case 1: known sub-dataset missing with no prior dir_datasets must block ALL cleanup."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/DATA", mountpoint=str(data_dir), mounted="yes")
    fakezfs.add_dataset(state, "rpool/RETIRED", mountpoint=str(tmp_path / "ret"), mounted="yes")
    base_ts = 1797000000
    for i in range(3):
        fakezfs.add_snapshot(
            state,
            "rpool/DATA",
            f"auto-hourly-20261210-0{i}00",
            creation=base_ts + i * 3600,
            holds={"autosnap": base_ts + i * 3600},
        )
        fakezfs.add_snapshot(
            state,
            "rpool/RETIRED",
            f"auto-hourly-20261201-0{i}00",
            creation=base_ts - (50 - i) * 3600,
            holds={"autosnap": base_ts - (50 - i) * 3600},
        )
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    write_json(
        config_path,
        {
            "dirs": [str(data_dir)],
            "keep": {"frequent": 1, "hourly": 1, "daily": 1, "weekly": 1},
            "retired": {"rpool/RETIRED": "2026-12-01T00:00:00+00:00"},
        },
    )
    status_path = tmp_path / "status.json"
    # Note: rpool/GONE is in datasets_known, and old status has NO dir_datasets!
    write_json(
        status_path,
        {
            "datasets_known": ["rpool/DATA", "rpool/GONE"],
            "migrated_datasets": ["rpool/DATA"],
        },
    )
    log_path = tmp_path / "logger.jsonl"

    res = _run_autosnap("hourly", state_path, config_path, status_path, log_path, now_ts=base_ts + 10 * 3600)
    assert res.returncode != 0
    st = fakezfs.load_state(str(state_path))
    assert not any(c[0] in ("release", "destroy") for c in st["history"])
    assert len(st["datasets"]["rpool/DATA"]["snapshots"]) == 4
    assert len(st["datasets"]["rpool/RETIRED"]["snapshots"]) == 3


def test_p1_5_repro_case2_corrupt_status_backs_up_preserves_mapping_and_skips_cleanup(
    tmp_path: Path,
) -> None:
    """Repro review P1-5 case 2: corrupt status.json backs up file, does not overwrite trusted map, skips all cleanup."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/DATA", mountpoint=str(data_dir), mounted="yes")
    base_ts = 1797000000
    for i in range(3):
        fakezfs.add_snapshot(
            state,
            "rpool/DATA",
            f"auto-hourly-20261210-0{i}00",
            creation=base_ts + i * 3600,
            holds={"autosnap": base_ts + i * 3600},
        )
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    write_json(
        config_path,
        {
            "dirs": [str(data_dir)],
            "dir_datasets": {str(data_dir): "rpool/DATA"},
            "keep": {"frequent": 1, "hourly": 1, "daily": 1, "weekly": 1},
            "retired": {},
        },
    )
    status_path = tmp_path / "status.json"
    status_path.write_text("{corrupt-json-bytes", encoding="utf-8")
    log_path = tmp_path / "logger.jsonl"

    now_ts = base_ts + 10 * 3600
    res = _run_autosnap("hourly", state_path, config_path, status_path, log_path, now_ts=now_ts)
    assert res.returncode != 0

    # Corrupt backup preserved with exact original bytes.
    bak = tmp_path / f"status.json.corrupt.{now_ts}"
    assert bak.exists()
    assert bak.read_text(encoding="utf-8") == "{corrupt-json-bytes"

    # Trusted mapping is NEVER written to status.json, and ZERO snapshots released/destroyed!
    status = read_json(status_path)
    assert status["hourly"]["ok"] is False
    assert status["mapping_untrusted"] is True
    assert "dir_datasets" not in status
    st = fakezfs.load_state(str(state_path))
    assert not any(c[0] in ("release", "destroy") for c in st["history"])

    # Subsequent run STILL refuses cleanup while mapping_untrusted is set!
    res2 = _run_autosnap("hourly", state_path, config_path, status_path, log_path, now_ts=now_ts + 3600)
    assert res2.returncode != 0
    assert "dir_datasets" not in read_json(status_path)
    st2 = fakezfs.load_state(str(state_path))
    assert not any(c[0] in ("release", "destroy") for c in st2["history"])


def test_p1_5_repro_case3_clock_check_query_failure_skips_all_cleanup(tmp_path: Path) -> None:
    """Repro review P1-5 case 3: zfs list failure during clock rollback check must skip ALL cleanup."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/DATA", mountpoint=str(data_dir), mounted="yes")
    base_ts = 1797000000
    for i in range(3):
        fakezfs.add_snapshot(
            state,
            "rpool/DATA",
            f"auto-hourly-20261210-0{i}00",
            creation=base_ts + i * 3600,
            holds={"autosnap": base_ts + i * 3600},
        )
    # Fail the snapshot list call during detect_clock_rollback once (subsequent calls succeed).
    state["fail_rules"].append(
        {"cmd": "list", "target": "snapshot", "rc": 1, "stderr": "transient list error", "once": True}
    )
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    write_json(
        config_path,
        {
            "dirs": [str(data_dir)],
            "dir_datasets": {str(data_dir): "rpool/DATA"},
            "keep": {"frequent": 1, "hourly": 1, "daily": 1, "weekly": 1},
            "retired": {},
        },
    )
    status_path = tmp_path / "status.json"
    write_json(
        status_path,
        {
            "datasets_known": ["rpool/DATA"],
            "migrated_datasets": ["rpool/DATA"],
            "dir_datasets": {str(data_dir): "rpool/DATA"},
        },
    )
    log_path = tmp_path / "logger.jsonl"

    res = _run_autosnap("hourly", state_path, config_path, status_path, log_path, now_ts=base_ts + 10 * 3600)
    assert res.returncode != 0
    assert any("transient list error" in e for e in read_json(status_path)["hourly"]["errors"])
    st = fakezfs.load_state(str(state_path))
    assert not any(c[0] in ("release", "destroy") for c in st["history"])


def test_p1_5_repro_case4_new_snapshot_hold_failure_skips_all_cleanup(tmp_path: Path) -> None:
    """Repro review P1-5 case 4: hold failure on new snapshot with keep=1 must NOT delete older locked backups."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/DATA", mountpoint=str(data_dir), mounted="yes")
    base_ts = 1797000000
    for i in range(2):
        fakezfs.add_snapshot(
            state,
            "rpool/DATA",
            f"auto-hourly-20261210-0{i}00",
            creation=base_ts + i * 3600,
            holds={"autosnap": base_ts + i * 3600},
        )
    state["fail_rules"].append(
        {"cmd": "hold", "target": "rpool/DATA@", "rc": 1, "stderr": "hold failed"}
    )
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    write_json(
        config_path,
        {
            "dirs": [str(data_dir)],
            "dir_datasets": {str(data_dir): "rpool/DATA"},
            "keep": {"frequent": 1, "hourly": 1, "daily": 1, "weekly": 1},
            "retired": {},
        },
    )
    status_path = tmp_path / "status.json"
    write_json(
        status_path,
        {
            "datasets_known": ["rpool/DATA"],
            "migrated_datasets": ["rpool/DATA"],
            "dir_datasets": {str(data_dir): "rpool/DATA"},
        },
    )
    log_path = tmp_path / "logger.jsonl"

    res = _run_autosnap("hourly", state_path, config_path, status_path, log_path, now_ts=base_ts + 10 * 3600)
    assert res.returncode != 0
    assert any("hold failed" in e for e in read_json(status_path)["hourly"]["errors"])
    st = fakezfs.load_state(str(state_path))
    # Existing 2 locked snapshots MUST remain untouched!
    assert not any(c[0] in ("release", "destroy") for c in st["history"])
    assert len(st["datasets"]["rpool/DATA"]["snapshots"]) == 3


def test_p1_6_repro_autosnap_refuses_retired_cleanup_without_complete_trusted_mapping(
    tmp_path: Path,
) -> None:
    """Repro P1-6: retired dataset cleanup must be refused when trusted dir_datasets mapping is missing."""
    active_dir = tmp_path / "active"
    active_dir.mkdir()
    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/ACTIVE", mountpoint=str(active_dir), mounted="yes")
    fakezfs.add_dataset(state, "rpool/OLD", mountpoint=str(tmp_path / "old"), mounted="yes")
    now_ts = 1797500000
    for i in range(3):
        fakezfs.add_snapshot(
            state,
            "rpool/OLD",
            f"auto-hourly-20261201-0{i}00",
            creation=now_ts - (10 - i) * 3600,
            holds={"autosnap": now_ts - (10 - i) * 3600},
        )
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    write_json(
        config_path,
        {
            "dirs": [str(active_dir)],
            "keep": {"frequent": 96, "hourly": 2, "daily": 90, "weekly": 52},
            "retired": {"rpool/OLD": "2026-12-01T00:00:00+00:00"},
        },
    )
    status_path = tmp_path / "status.json"
    # Intentionally omit dir_datasets for active_dir!
    write_json(
        status_path,
        {
            "datasets_known": ["rpool/ACTIVE", "rpool/OLD"],
            "migrated_datasets": ["rpool/ACTIVE", "rpool/OLD"],
        },
    )
    log_path = tmp_path / "logger.jsonl"

    res = _run_autosnap("hourly", state_path, config_path, status_path, log_path, now_ts=now_ts)
    assert res.returncode != 0
    assert any("incomplete trusted" in e.lower() for e in read_json(status_path)["hourly"]["errors"])
    st = fakezfs.load_state(str(state_path))
    # Zero snapshots deleted on rpool/OLD!
    assert len(st["datasets"]["rpool/OLD"]["snapshots"]) == 3
    assert not any(c[0] in ("release", "destroy") for c in st["history"])


def test_p1_5_cleanup_stops_immediately_on_holds_or_destroy_failure(tmp_path: Path) -> None:
    """Repro P1-5 non-blocking item: any holds/release/destroy error during cleanup immediately aborts ALL further cleanup."""
    d1 = tmp_path / "d1"
    d2 = tmp_path / "d2"
    d1.mkdir()
    d2.mkdir()

    # Subcase A: holds query fails during cleanup of d1 -> zero release/destroy on d1 AND d2!
    state_a = tmp_path / "zfs_a.json"
    st_a = fakezfs.init_state(str(state_a))
    fakezfs.add_dataset(st_a, "rpool/D1", mountpoint=str(d1), mounted="yes")
    fakezfs.add_dataset(st_a, "rpool/D2", mountpoint=str(d2), mounted="yes")
    base_ts = 1797000000
    for i in range(3):
        for ds in ("rpool/D1", "rpool/D2"):
            fakezfs.add_snapshot(
                st_a, ds, f"auto-hourly-20261210-0{i}00", creation=base_ts + i * 3600, holds={"autosnap": base_ts}
            )
    st_a["fail_rules"].append(
        {"cmd": "holds", "target": "rpool/D1@auto-hourly-20261210-0000", "rc": 1, "stderr": "holds I/O err"}
    )
    fakezfs.save_state(str(state_a), st_a)

    cfg_a = tmp_path / "cfg_a.json"
    write_json(
        cfg_a,
        {
            "dirs": [str(d1), str(d2)],
            "keep": {"frequent": 96, "hourly": 1, "daily": 90, "weekly": 52},
            "retired": {},
            "dir_datasets": {str(d1): "rpool/D1", str(d2): "rpool/D2"},
        },
    )
    status_a = tmp_path / "status_a.json"
    write_json(
        status_a,
        {
            "datasets_known": ["rpool/D1", "rpool/D2"],
            "migrated_datasets": ["rpool/D1", "rpool/D2"],
            "dir_datasets": {str(d1): "rpool/D1", str(d2): "rpool/D2"},
        },
    )
    r_a = _run_autosnap("hourly", state_a, cfg_a, status_a, tmp_path / "log_a.jsonl", now_ts=base_ts + 10 * 3600)
    assert r_a.returncode != 0
    hist_a = fakezfs.load_state(str(state_a))["history"]
    assert not any(c[0] in ("release", "destroy") for c in hist_a)

    # Subcase B: destroy fails on 1st candidate of D1 -> stops immediately before 2nd candidate of D1 AND before D2!
    state_b = tmp_path / "zfs_b.json"
    st_b = fakezfs.init_state(str(state_b))
    fakezfs.add_dataset(st_b, "rpool/D1", mountpoint=str(d1), mounted="yes")
    fakezfs.add_dataset(st_b, "rpool/D2", mountpoint=str(d2), mounted="yes")
    for i in range(3):
        for ds in ("rpool/D1", "rpool/D2"):
            fakezfs.add_snapshot(
                st_b, ds, f"auto-hourly-20261210-0{i}00", creation=base_ts + i * 3600, holds={"autosnap": base_ts}
            )
    st_b["fail_rules"].append(
        {"cmd": "destroy", "target": "rpool/D1@auto-hourly-20261210-0000", "rc": 1, "stderr": "destroy failed"}
    )
    fakezfs.save_state(str(state_b), st_b)

    status_b = tmp_path / "status_b.json"
    write_json(
        status_b,
        {
            "datasets_known": ["rpool/D1", "rpool/D2"],
            "migrated_datasets": ["rpool/D1", "rpool/D2"],
            "dir_datasets": {str(d1): "rpool/D1", str(d2): "rpool/D2"},
        },
    )
    r_b = _run_autosnap("hourly", state_b, cfg_a, status_b, tmp_path / "log_b.jsonl", now_ts=base_ts + 10 * 3600)
    assert r_b.returncode != 0
    st_b_after = fakezfs.load_state(str(state_b))
    # Only the 1st candidate of D1 was attempted; 2nd candidate of D1 and ALL of D2 were NOT released/destroyed!
    destroys = [c for c in st_b_after["history"] if c[0] == "destroy"]
    assert destroys == [["destroy", "rpool/D1@auto-hourly-20261210-0000"]]
    assert len(st_b_after["datasets"]["rpool/D2"]["snapshots"]) == 4


def test_p1_5_repro_other_hold_skipped_before_destroy_and_destroy_error_never_masked(
    tmp_path: Path,
) -> None:
    """Repro review-snap4 P1-5:
    1) Snapshot with another hold (`vault`) is recognized BEFORE destroy and skipped without invoking destroy.
    2) If an actual destroy fails (even if an unexpected hold appears or I/O fails), stop ALL cleanup immediately!
    """
    d1 = tmp_path / "d1"
    d1.mkdir()
    base_ts = 1797000000

    # Part 1: snap0 holds {autosnap, vault} + inject destroy fail rule on snap0 ->
    # pre-check recognizes `vault` hold, skips snap0 WITHOUT calling destroy, and cleans snap1!
    state1 = tmp_path / "zfs1.json"
    st1 = fakezfs.init_state(str(state1))
    fakezfs.add_dataset(st1, "rpool/D1", mountpoint=str(d1), mounted="yes")
    fakezfs.add_snapshot(
        st1, "rpool/D1", "auto-hourly-20261210-0000", creation=base_ts, holds={"autosnap": base_ts, "vault": base_ts}
    )
    fakezfs.add_snapshot(
        st1, "rpool/D1", "auto-hourly-20261210-0100", creation=base_ts + 3600, holds={"autosnap": base_ts + 3600}
    )
    fakezfs.add_snapshot(
        st1, "rpool/D1", "auto-hourly-20261210-0200", creation=base_ts + 7200, holds={"autosnap": base_ts + 7200}
    )
    st1["fail_rules"].append(
        {"cmd": "destroy", "target": "auto-hourly-20261210-0000", "rc": 1, "stderr": "I/O error"}
    )
    fakezfs.save_state(str(state1), st1)

    cfg1 = tmp_path / "cfg1.json"
    write_json(
        cfg1,
        {
            "dirs": [str(d1)],
            "dir_datasets": {str(d1): "rpool/D1"},
            "keep": {"frequent": 96, "hourly": 1, "daily": 90, "weekly": 52},
            "retired": {},
        },
    )
    status1 = tmp_path / "status1.json"
    write_json(status1, {"datasets_known": ["rpool/D1"], "migrated_datasets": ["rpool/D1"]})
    r1 = _run_autosnap("hourly", state1, cfg1, status1, tmp_path / "log1.jsonl", now_ts=base_ts + 10800)
    assert r1.returncode == 0, r1.stderr
    hist1 = fakezfs.load_state(str(state1))["history"]
    # Destroy was NEVER called on vault-held snap0; snap1 and snap2 were cleanly destroyed!
    assert not any(c[0] == "destroy" and "20261210-0000" in c[1] for c in hist1)
    assert any(c[0] == "destroy" and "20261210-0100" in c[1] for c in hist1)

    # Part 2: snap0 has NO other hold at pre-check, destroy returns error -> MUST NOT continue to snap1!
    state2 = tmp_path / "zfs2.json"
    st2 = fakezfs.init_state(str(state2))
    fakezfs.add_dataset(st2, "rpool/D1", mountpoint=str(d1), mounted="yes")
    for i in range(3):
        fakezfs.add_snapshot(
            st2, "rpool/D1", f"auto-hourly-20261210-0{i}00", creation=base_ts + i * 3600, holds={"autosnap": base_ts}
        )
    st2["fail_rules"].append(
        {"cmd": "destroy", "target": "auto-hourly-20261210-0000", "rc": 1, "stderr": "simulated destroy I/O error"}
    )
    fakezfs.save_state(str(state2), st2)
    status2 = tmp_path / "status2.json"
    write_json(status2, {"datasets_known": ["rpool/D1"], "migrated_datasets": ["rpool/D1"]})
    r2 = _run_autosnap("hourly", state2, cfg1, status2, tmp_path / "log2.jsonl", now_ts=base_ts + 10800)
    assert r2.returncode != 0
    assert read_json(status2)["hourly"]["ok"] is False
    st2_after = fakezfs.load_state(str(state2))
    assert [c for c in st2_after["history"] if c[0] == "destroy"] == [
        ["destroy", "rpool/D1@auto-hourly-20261210-0000"]
    ]
    assert len(st2_after["datasets"]["rpool/D1"]["snapshots"]) == 4


def test_p1_6_repro_autosnap_never_writes_or_promotes_untrusted_mapping_on_unmount(
    tmp_path: Path,
) -> None:
    """Repro review-snap4 P1-6: unmounted subdataset resolves to parent -> autosnap errors, NEVER writes dir_datasets."""
    parent_dir = tmp_path / "parent"
    sub_dir = parent_dir / "sub"
    sub_dir.mkdir(parents=True)
    state_path = tmp_path / "zfs.json"
    st = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(st, "rpool/PARENT", mountpoint=str(parent_dir), mounted="yes")
    fakezfs.add_dataset(st, "rpool/SUB", mountpoint=str(sub_dir), mounted="no")
    fakezfs.save_state(str(state_path), st)

    config_path = tmp_path / "config.json"
    orig_cfg = {
        "dirs": [str(sub_dir)],
        "keep": {"frequent": 96, "hourly": 1, "daily": 90, "weekly": 52},
        "retired": {},
    }
    write_json(config_path, orig_cfg)
    status_path = tmp_path / "status.json"
    res = _run_autosnap("hourly", state_path, config_path, status_path, tmp_path / "log.jsonl", now_ts=1797100800)
    assert res.returncode != 0
    # Neither config.json nor status.json has any promoted parent mapping!
    assert read_json(config_path) == orig_cfg
    assert "dir_datasets" not in read_json(status_path)


def test_r12_oversized_config_and_status_fail_closed(tmp_path: Path) -> None:
    """Round 12: Oversized config.json (>256KB) or status.json (>4MB) MUST fail closed, never truncate or cleanup."""
    d1 = tmp_path / "d1"
    d1.mkdir()
    base_ts = 1797100000
    state_path = tmp_path / "zfs.json"
    st = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(st, "rpool/D1", mountpoint=str(d1), mounted="yes")
    for i in range(3):
        fakezfs.add_snapshot(
            st, "rpool/D1", f"auto-hourly-20261210-0{i}00", creation=base_ts + i * 3600, holds={"autosnap": base_ts}
        )
    fakezfs.save_state(str(state_path), st)

    # 1) Oversized config.json (> 256KB) -> non-zero exit, 0 snapshots taken/destroyed!
    big_cfg = tmp_path / "big_config.json"
    base_cfg_txt = json.dumps(
        {
            "dirs": [str(d1)],
            "keep": {"frequent": 96, "hourly": 1, "daily": 90, "weekly": 52},
            "dir_datasets": {str(d1): "rpool/D1"},
        }
    )
    big_cfg.write_text(base_cfg_txt + (" " * (256 * 1024 + 32)), encoding="utf-8")
    status_path = tmp_path / "status.json"
    r_cfg = _run_autosnap("hourly", state_path, big_cfg, status_path, tmp_path / "log1.jsonl", now_ts=base_ts + 10 * 3600)
    assert r_cfg.returncode != 0
    assert "exceeds" in r_cfg.stderr.lower()
    assert len(fakezfs.load_state(str(state_path))["datasets"]["rpool/D1"]["snapshots"]) == 3

    # 2) Oversized status.json (> 4MB) -> non-zero exit, NO cleanup performed!
    ok_cfg = tmp_path / "ok_config.json"
    ok_cfg.write_text(base_cfg_txt, encoding="utf-8")
    big_status = tmp_path / "big_status.json"
    big_status.write_text('{"datasets_known":["rpool/D1"]}' + (" " * (4 * 1024 * 1024 + 32)), encoding="utf-8")
    r_st = _run_autosnap("hourly", state_path, ok_cfg, big_status, tmp_path / "log2.jsonl", now_ts=base_ts + 10 * 3600)
    assert r_st.returncode != 0
    assert "exceeds" in r_st.stderr.lower()
    st_after = fakezfs.load_state(str(state_path))
    # New snapshot taken (3 -> 4), ZERO old snapshots destroyed!
    assert len(st_after["datasets"]["rpool/D1"]["snapshots"]) == 4
    assert not any(c[0] == "destroy" for c in st_after["history"])


def test_r13_status_write_size_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Round 13: zfs-autosnap MUST check MAX_STATUS_BYTES before overwriting status.json."""
    mod = load_script_module(Path(AUTOSNAP_BIN), "autosnap_r13_status_mod")
    status_path = tmp_path / "status.json"
    orig_bytes = b'{"datasets_known": ["rpool/OLD"]}\n'
    status_path.write_bytes(orig_bytes)

    probe_status = {
        "datasets_known": ["rpool/D1"],
        "migrated_datasets": ["rpool/D1"],
        "hourly": {
            "last_run": "2026-12-10T00:00:00+00:00",
            "ok": True,
            "errors": [],
            "snapshots": {"rpool/D1": "auto-hourly-20261210-0000"},
        },
    }
    exact_len = len((json.dumps(probe_status, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))

    # 1) Limit = exact_len - 1 (exceeds by 1 byte) -> MUST fail & leave existing status.json untouched!
    with monkeypatch.context() as mp:
        mp.setattr(mod, "MAX_STATUS_BYTES", exact_len - 1)
        errs: list[str] = []
        w_err = mod._finalize_status(
            str(status_path),
            {},
            "hourly",
            "2026-12-10T00:00:00+00:00",
            errs,
            {"rpool/D1": "auto-hourly-20261210-0000"},
            {"rpool/D1"},
            {"rpool/D1"},
        )
    capsys.readouterr()
    assert w_err is not None and "exceeds" in w_err.lower()
    assert status_path.read_bytes() == orig_bytes

    # 2) Limit = exact_len (exact boundary) -> MUST succeed and be readable by load_status!
    with monkeypatch.context() as mp:
        mp.setattr(mod, "MAX_STATUS_BYTES", exact_len)
        errs_ok: list[str] = []
        w_err_ok = mod._finalize_status(
            str(status_path),
            {},
            "hourly",
            "2026-12-10T00:00:00+00:00",
            errs_ok,
            {"rpool/D1": "auto-hourly-20261210-0000"},
            {"rpool/D1"},
            {"rpool/D1"},
        )
        assert w_err_ok is None and errs_ok == []
        assert len(status_path.read_bytes()) == exact_len
        loaded, untrusted, _bak, l_err = mod.load_status(str(status_path), 1797100000.0)
    assert not untrusted and l_err is None and loaded["datasets_known"] == ["rpool/D1"]
