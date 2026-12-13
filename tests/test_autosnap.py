"""Tests for system/zfs-autosnap."""

from __future__ import annotations

import datetime
import stat
import subprocess
from pathlib import Path

import fakezfs
from conftest import (
    AUTOSNAP_BIN,
    base_env,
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
    assert res.returncode == 0, res.stderr
    status = read_json(status_path)
    assert status["datasets_known"] == ["rpool/DATA", "rpool/USERDATA/home_j9vkcm"]
    assert status["frequent"]["ok"] is True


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
            "keep": {"frequent": 96, "hourly": 4, "daily": 90, "weekly": 52},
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

