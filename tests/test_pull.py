"""Tests for system/zfs-vault-pull (end-to-end against real zfs-vault-serve) and systemd units."""

from __future__ import annotations

import datetime
import fcntl
import subprocess
from pathlib import Path

import fakezfs
from conftest import (
    PULL_BIN,
    SERVE_BIN,
    SYSTEM_DIR,
    base_env,
    read_json,
    write_json,
)


def _setup_pull_env(
    tmp_path: Path,
    vault_capacity: int = 25,
    keep_hours: int = 48,
    keep_days: int = 90,
    keep_weeks: int = 52,
    warn_percent: int = 80,
) -> dict[str, Path]:
    src_data = tmp_path / "src_data"
    src_home = tmp_path / "src_home"
    src_data.mkdir()
    src_home.mkdir()

    src_state_path = tmp_path / "source_zfs.json"
    src_state = fakezfs.init_state(str(src_state_path), pools={"rpool": {"capacity": 15}})
    perms = {"zfsbackup": ["send", "hold", "release"]}
    fakezfs.add_dataset(src_state, "rpool/DATA", mountpoint=str(src_data), mounted="yes", allow=perms)
    fakezfs.add_dataset(
        src_state,
        "rpool/USERDATA/home_j9vkcm",
        mountpoint=str(src_home),
        mounted="yes",
        allow=perms,
    )
    fakezfs.save_state(str(src_state_path), src_state)

    src_config_path = tmp_path / "source_config.json"
    write_json(
        src_config_path,
        {
            "dirs": [str(src_data), str(src_home)],
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        },
    )
    src_status_path = tmp_path / "source_status.json"
    write_json(
        src_status_path,
        {"datasets_known": ["rpool/DATA", "rpool/USERDATA/home_j9vkcm"]},
    )
    src_report_path = tmp_path / "source_vault" / "vault.json"

    vault_state_path = tmp_path / "vault_zfs.json"
    vault_state = fakezfs.init_state(
        str(vault_state_path), pools={"vault": {"capacity": vault_capacity}}
    )
    fakezfs.add_dataset(vault_state, "vault", mountpoint="none", mounted="no", canmount="off")
    fakezfs.add_dataset(
        vault_state, "vault/desktop", mountpoint="none", mounted="no", canmount="off"
    )
    fakezfs.save_state(str(vault_state_path), vault_state)

    vault_config_path = tmp_path / "vault_config.json"
    write_json(
        vault_config_path,
        {
            "source": "zfsbackup@10.0.0.176",
            "ssh_key": "/root/.ssh/zfs_vault_pull",
            "target": "vault/desktop",
            "keep_hours": keep_hours,
            "keep_days": keep_days,
            "keep_weeks": keep_weeks,
            "warn_percent": warn_percent,
        },
    )

    return {
        "src_state": src_state_path,
        "src_config": src_config_path,
        "src_status": src_status_path,
        "src_report": src_report_path,
        "vault_state": vault_state_path,
        "vault_config": vault_config_path,
        "vault_lock": tmp_path / "pull.lock",
        "pull_log": tmp_path / "pull_logger.jsonl",
        "serve_log": tmp_path / "serve_logger.jsonl",
        "ssh_log": tmp_path / "ssh_calls.jsonl",
    }


def _run_pull(
    paths: dict[str, Path],
    now_ts: int | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env_vars = {
        "FAKEZFS_STATE": str(paths["vault_state"]),
        "ZFS_VAULT_CONFIG": str(paths["vault_config"]),
        "ZFS_VAULT_LOCK": str(paths["vault_lock"]),
        "FAKELOGGER_LOG": str(paths["pull_log"]),
        "FAKESSH_SERVE_BIN": SERVE_BIN,
        "FAKESSH_SOURCE_STATE": str(paths["src_state"]),
        "FAKESSH_SOURCE_CONFIG": str(paths["src_config"]),
        "FAKESSH_SOURCE_STATUS": str(paths["src_status"]),
        "FAKESSH_SOURCE_REPORT": str(paths["src_report"]),
        "FAKESSH_SERVE_LOG": str(paths["serve_log"]),
        "FAKESSH_LOG": str(paths["ssh_log"]),
    }
    if now_ts is not None:
        env_vars["ZFS_VAULT_NOW"] = str(now_ts)
    if extra_env:
        env_vars.update(extra_env)

    return subprocess.run(
        [PULL_BIN],
        env=base_env(env_vars),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )


def _snap_name(ts: int, label: str = "hourly") -> str:
    dt = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
    return f"auto-{label}-{dt.strftime('%Y%m%d-%H%M')}"


def test_full_pull_incremental_one_by_one_source_hold_move_and_no_F(tmp_path: Path) -> None:
    paths = _setup_pull_env(tmp_path, vault_capacity=35, warn_percent=80)
    t0 = 1797100000

    # Populate source with frequent, hourly, daily snapshots.
    src = fakezfs.load_state(str(paths["src_state"]))
    fakezfs.add_snapshot(src, "rpool/DATA", _snap_name(t0 - 3600, "hourly"), creation=t0 - 3600)
    fakezfs.add_snapshot(src, "rpool/DATA", _snap_name(t0 - 900, "frequent"), creation=t0 - 900)
    h1 = _snap_name(t0, "hourly")
    fakezfs.add_snapshot(src, "rpool/DATA", h1, creation=t0, holds={"autosnap": t0})
    fakezfs.add_snapshot(src, "rpool/DATA", _snap_name(t0, "daily"), creation=t0 + 10)

    home_h1 = _snap_name(t0, "hourly")
    fakezfs.add_snapshot(
        src, "rpool/USERDATA/home_j9vkcm", home_h1, creation=t0, holds={"autosnap": t0}
    )
    fakezfs.save_state(str(paths["src_state"]), src)

    # Run 1: Initial full receive of LATEST hourly only.
    res1 = _run_pull(paths, now_ts=t0 + 420)
    assert res1.returncode == 0, res1.stderr

    vault = fakezfs.load_state(str(paths["vault_state"]))
    assert "vault/desktop/rpool_DATA" in vault["datasets"]
    assert "vault/desktop/rpool_USERDATA_home_j9vkcm" in vault["datasets"]

    # Check properties and NO -F ever used on recv!
    data_tgt = vault["datasets"]["vault/desktop/rpool_DATA"]
    assert data_tgt["canmount"] == "off"
    assert data_tgt["readonly"] == "on"
    assert [s["name"] for s in data_tgt["snapshots"]] == [h1]
    assert "vault" in data_tgt["snapshots"][0]["holds"]

    recv_cmds = [c for c in vault["history"] if c[0] in ("recv", "receive")]
    assert len(recv_cmds) == 2
    for cmd in recv_cmds:
        assert "-F" not in cmd
        assert "-u" in cmd
        assert "canmount=off" in cmd
        assert "readonly=on" in cmd

    # Check source vault hold set on latest hourly only.
    src_after1 = fakezfs.load_state(str(paths["src_state"]))
    src_data_snaps = {s["name"]: s for s in src_after1["datasets"]["rpool/DATA"]["snapshots"]}
    assert "vault" in src_data_snaps[h1]["holds"]
    assert "vault" not in src_data_snaps[_snap_name(t0 - 3600, "hourly")]["holds"]

    # Check report written to source vault.json.
    report1 = read_json(paths["src_report"])
    assert report1["ok"] is True
    assert report1["pool_percent"] == 35
    assert report1["warn_percent"] == 80
    assert report1["warn_exceeded"] is False
    assert report1["warnings"] == []
    assert report1["errors"] == []
    assert report1["datasets"]["rpool/DATA"]["latest_snapshot"] == h1
    assert report1["datasets"]["rpool/DATA"]["generation"] == 1
    assert report1["datasets"]["rpool/USERDATA/home_j9vkcm"]["target"] == (
        "vault/desktop/rpool_USERDATA_home_j9vkcm"
    )

    # Add frequent snapshots + 3 new hourlies (h2, h3, h4) on rpool/DATA.
    h2 = _snap_name(t0 + 3600, "hourly")
    h3 = _snap_name(t0 + 7200, "hourly")
    h4 = _snap_name(t0 + 10800, "hourly")
    fakezfs.add_snapshot(
        src_after1, "rpool/DATA", _snap_name(t0 + 900, "frequent"), creation=t0 + 900
    )
    fakezfs.add_snapshot(src_after1, "rpool/DATA", h2, creation=t0 + 3600, holds={"autosnap": t0 + 3600})
    fakezfs.add_snapshot(
        src_after1, "rpool/DATA", _snap_name(t0 + 4500, "frequent"), creation=t0 + 4500
    )
    fakezfs.add_snapshot(src_after1, "rpool/DATA", h3, creation=t0 + 7200, holds={"autosnap": t0 + 7200})
    fakezfs.add_snapshot(src_after1, "rpool/DATA", h4, creation=t0 + 10800, holds={"autosnap": t0 + 10800})
    fakezfs.save_state(str(paths["src_state"]), src_after1)

    # Run 2: Incremental one by one (-i, never -I).
    res2 = _run_pull(paths, now_ts=t0 + 11220)
    assert res2.returncode == 0, res2.stderr

    vault2 = fakezfs.load_state(str(paths["vault_state"]))
    data_snaps2 = vault2["datasets"]["vault/desktop/rpool_DATA"]["snapshots"]
    assert [s["name"] for s in data_snaps2] == [h1, h2, h3, h4]
    assert all("vault" in s["holds"] for s in data_snaps2)
    assert all("-F" not in c for c in vault2["history"] if c[0] in ("recv", "receive"))

    # Verify source send history used -i sequentially (never -I, -R, -p).
    src2 = fakezfs.load_state(str(paths["src_state"]))
    send_cmds = [c for c in src2["history"] if c[0] == "send"]
    inc_sends = [c for c in send_cmds if "-i" in c]
    assert inc_sends == [
        ["send", "-i", f"@{h1}", f"rpool/DATA@{h2}"],
        ["send", "-i", f"@{h2}", f"rpool/DATA@{h3}"],
        ["send", "-i", f"@{h3}", f"rpool/DATA@{h4}"],
    ]
    for c in send_cmds:
        assert "-I" not in c and "-R" not in c and "-p" not in c

    # Verify source vault hold moved cleanly to h4 and released from h1, h2, h3!
    src2_snaps = {s["name"]: s for s in src2["datasets"]["rpool/DATA"]["snapshots"]}
    assert "vault" not in src2_snaps[h1]["holds"]
    assert "vault" not in src2_snaps[h2]["holds"]
    assert "vault" not in src2_snaps[h3]["holds"]
    assert "vault" in src2_snaps[h4]["holds"]
    # autosnap holds on source were NEVER touched!
    assert "autosnap" in src2_snaps[h1]["holds"]

    report2 = read_json(paths["src_report"])
    assert report2["datasets"]["rpool/DATA"]["latest_snapshot"] == h4
    assert report2["datasets"]["rpool/DATA"]["transferred"] == 3


def test_missing_common_snapshot_and_guid_mismatch_create_new_generations(tmp_path: Path) -> None:
    paths = _setup_pull_env(tmp_path)
    t0 = 1797100000
    h1 = _snap_name(t0, "hourly")

    # Seed source with only rpool/DATA to keep assertions crisp.
    write_json(
        paths["src_config"],
        {"dirs": [str(tmp_path / "src_data")], "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52}},
    )
    write_json(paths["src_status"], {"datasets_known": ["rpool/DATA"]})

    src = fakezfs.load_state(str(paths["src_state"]))
    fakezfs.add_snapshot(src, "rpool/DATA", h1, creation=t0, guid="1001")
    fakezfs.save_state(str(paths["src_state"]), src)

    # Gen 1 initial pull
    assert _run_pull(paths, now_ts=t0 + 400).returncode == 0

    # Simulate baseline deleted on source -> only h5 exists now!
    h5 = _snap_name(t0 + 5 * 3600, "hourly")
    src = fakezfs.load_state(str(paths["src_state"]))
    src["datasets"]["rpool/DATA"]["snapshots"] = []
    fakezfs.add_snapshot(src, "rpool/DATA", h5, creation=t0 + 5 * 3600, guid="2005")
    fakezfs.save_state(str(paths["src_state"]), src)

    res_g2 = _run_pull(paths, now_ts=t0 + 5 * 3600 + 400)
    assert res_g2.returncode == 0, res_g2.stderr

    vault = fakezfs.load_state(str(paths["vault_state"]))
    # Old generation untouched!
    assert "vault/desktop/rpool_DATA" in vault["datasets"]
    assert [s["name"] for s in vault["datasets"]["vault/desktop/rpool_DATA"]["snapshots"]] == [h1]
    assert "vault" in vault["datasets"]["vault/desktop/rpool_DATA"]["snapshots"][0]["holds"]
    # New generation .g2 created!
    assert "vault/desktop/rpool_DATA.g2" in vault["datasets"]
    assert [s["name"] for s in vault["datasets"]["vault/desktop/rpool_DATA.g2"]["snapshots"]] == [h5]
    assert all("-F" not in c for c in vault["history"] if c[0] in ("recv", "receive"))

    report_g2 = read_json(paths["src_report"])
    assert report_g2["ok"] is True
    assert report_g2["datasets"]["rpool/DATA"]["generation"] == 2
    assert report_g2["datasets"]["rpool/DATA"]["target"] == "vault/desktop/rpool_DATA.g2"
    assert report_g2["datasets"]["rpool/DATA"]["old_generations"] == ["vault/desktop/rpool_DATA"]
    assert any("no common snapshot" in w and ".g2" in w for w in report_g2["warnings"])

    # Next pull adds h6 -> must increment onto .g2, NOT create .g3!
    h6 = _snap_name(t0 + 6 * 3600, "hourly")
    src = fakezfs.load_state(str(paths["src_state"]))
    fakezfs.add_snapshot(src, "rpool/DATA", h6, creation=t0 + 6 * 3600, guid="2006")
    fakezfs.save_state(str(paths["src_state"]), src)

    res_inc_g2 = _run_pull(paths, now_ts=t0 + 6 * 3600 + 400)
    assert res_inc_g2.returncode == 0, res_inc_g2.stderr
    vault = fakezfs.load_state(str(paths["vault_state"]))
    assert "vault/desktop/rpool_DATA.g3" not in vault["datasets"]
    assert [s["name"] for s in vault["datasets"]["vault/desktop/rpool_DATA.g2"]["snapshots"]] == [h5, h6]

    # Now simulate SAME NAME h6 on source but DIFFERENT GUID -> must NOT reuse .g2, creates .g3!
    src = fakezfs.load_state(str(paths["src_state"]))
    src["datasets"]["rpool/DATA"]["snapshots"] = []
    fakezfs.add_snapshot(src, "rpool/DATA", h6, creation=t0 + 6 * 3600, guid="9999")
    fakezfs.save_state(str(paths["src_state"]), src)

    res_g3 = _run_pull(paths, now_ts=t0 + 7 * 3600)
    assert res_g3.returncode == 0, res_g3.stderr
    vault = fakezfs.load_state(str(paths["vault_state"]))
    assert "vault/desktop/rpool_DATA.g3" in vault["datasets"]
    assert [s["name"] for s in vault["datasets"]["vault/desktop/rpool_DATA.g2"]["snapshots"]] == [h5, h6]
    report_g3 = read_json(paths["src_report"])
    assert report_g3["datasets"]["rpool/DATA"]["generation"] == 3
    assert report_g3["datasets"]["rpool/DATA"]["old_generations"] == [
        "vault/desktop/rpool_DATA",
        "vault/desktop/rpool_DATA.g2",
    ]


def test_bucketed_cleanup_hours_days_weeks_and_preserve_newest(tmp_path: Path) -> None:
    paths = _setup_pull_env(tmp_path, keep_hours=48, keep_days=90, keep_weeks=52)
    write_json(
        paths["src_config"],
        {"dirs": [str(tmp_path / "src_data")], "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52}},
    )
    write_json(paths["src_status"], {"datasets_known": ["rpool/DATA"]})

    # Anchor now at 2026-12-12 12:00:00 UTC (Saturday).
    now_dt = datetime.datetime(2026, 12, 12, 12, 0, 0, tzinfo=datetime.timezone.utc)
    now_ts = int(now_dt.timestamp())

    def ts_at(y: int, m: int, d: int, h: int) -> int:
        return int(datetime.datetime(y, m, d, h, 0, 0, tzinfo=datetime.timezone.utc).timestamp())

    # 1) Older than 52 weeks (~400 days ago): must be DELETED
    old_beyond_weeks = ts_at(2025, 11, 1, 10)

    # 2) Within 52 weeks, older than 90 days (e.g., 2026-08-10 Mon & 2026-08-12 Wed -> same ISO week 33!)
    week33_mon = ts_at(2026, 8, 10, 2)  # earliest in ISO week 33 -> KEEP
    week33_wed = ts_at(2026, 8, 12, 8)  # later in ISO week 33 -> DELETE
    # Another ISO week (week 34: 2026-08-17 Mon) -> KEEP
    week34_mon = ts_at(2026, 8, 17, 5)

    # 3) Within 90 days, older than 48h (e.g., 2026-12-05 -> 3 snaps same day)
    day_d1 = ts_at(2026, 12, 5, 1)   # earliest of Dec 5 -> KEEP
    day_d2 = ts_at(2026, 12, 5, 6)   # later on Dec 5 -> DELETE
    day_d3 = ts_at(2026, 12, 5, 18)  # later on Dec 5 -> DELETE

    # 4) Within 48h (Dec 11 & Dec 12): ALL kept!
    recent_1 = ts_at(2026, 12, 11, 2)
    recent_2 = ts_at(2026, 12, 11, 14)
    recent_3 = ts_at(2026, 12, 12, 11)  # latest common snapshot

    all_ts = [
        old_beyond_weeks,
        week33_mon,
        week33_wed,
        week34_mon,
        day_d1,
        day_d2,
        day_d3,
        recent_1,
        recent_2,
        recent_3,
    ]

    vault = fakezfs.load_state(str(paths["vault_state"]))
    fakezfs.add_dataset(
        vault,
        "vault/desktop/rpool_DATA",
        mountpoint="none",
        mounted="no",
        canmount="off",
        readonly="on",
    )
    for idx, t in enumerate(all_ts, start=1):
        fakezfs.add_snapshot(
            vault,
            "vault/desktop/rpool_DATA",
            _snap_name(t, "hourly"),
            creation=t,
            guid=str(5000 + idx),
            holds={"vault": t},
        )
    # Non-hourly snapshot on vault must NEVER be deleted by bucketed cleanup.
    fakezfs.add_snapshot(
        vault,
        "vault/desktop/rpool_DATA",
        "manual-archive",
        creation=old_beyond_weeks - 86400,
        guid="8888",
    )
    fakezfs.save_state(str(paths["vault_state"]), vault)

    # Source has latest snapshot recent_3 matching GUID -> up-to-date, runs prune!
    src = fakezfs.load_state(str(paths["src_state"]))
    fakezfs.add_snapshot(
        src,
        "rpool/DATA",
        _snap_name(recent_3, "hourly"),
        creation=recent_3,
        guid=str(5000 + len(all_ts)),
        holds={"vault": recent_3},
    )
    fakezfs.save_state(str(paths["src_state"]), src)

    res = _run_pull(paths, now_ts=now_ts)
    assert res.returncode == 0, res.stderr

    vault_after = fakezfs.load_state(str(paths["vault_state"]))
    remaining = {
        s["name"] for s in vault_after["datasets"]["vault/desktop/rpool_DATA"]["snapshots"]
    }
    expected_kept = {
        "manual-archive",
        _snap_name(week33_mon, "hourly"),
        _snap_name(week34_mon, "hourly"),
        _snap_name(day_d1, "hourly"),
        _snap_name(recent_1, "hourly"),
        _snap_name(recent_2, "hourly"),
        _snap_name(recent_3, "hourly"),
    }
    assert remaining == expected_kept

    # Verify release vault occurred before destroy for every deleted snapshot.
    hist = vault_after["history"]
    destroyed = [cmd[1] for cmd in hist if cmd[0] == "destroy"]
    assert len(destroyed) == 4
    for snap_full in destroyed:
        d_idx = hist.index(["destroy", snap_full])
        r_idx = hist.index(["release", "vault", snap_full])
        assert r_idx < d_idx


def test_bucketed_cleanup_always_keeps_newest_even_if_ancient(tmp_path: Path) -> None:
    paths = _setup_pull_env(tmp_path, keep_hours=48, keep_days=90, keep_weeks=52)
    write_json(
        paths["src_config"],
        {"dirs": [str(tmp_path / "src_data")], "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52}},
    )
    write_json(paths["src_status"], {"datasets_known": ["rpool/DATA"]})

    now_ts = int(datetime.datetime(2026, 12, 12, 12, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    ancient_1 = now_ts - 600 * 86400
    ancient_2 = now_ts - 500 * 86400

    vault = fakezfs.load_state(str(paths["vault_state"]))
    fakezfs.add_dataset(
        vault, "vault/desktop/rpool_DATA", mountpoint="none", mounted="no", canmount="off", readonly="on"
    )
    fakezfs.add_snapshot(
        vault, "vault/desktop/rpool_DATA", _snap_name(ancient_1, "hourly"), creation=ancient_1, guid="7001", holds={"vault": ancient_1}
    )
    fakezfs.add_snapshot(
        vault, "vault/desktop/rpool_DATA", _snap_name(ancient_2, "hourly"), creation=ancient_2, guid="7002", holds={"vault": ancient_2}
    )
    fakezfs.save_state(str(paths["vault_state"]), vault)

    src = fakezfs.load_state(str(paths["src_state"]))
    fakezfs.add_snapshot(
        src, "rpool/DATA", _snap_name(ancient_2, "hourly"), creation=ancient_2, guid="7002", holds={"vault": ancient_2}
    )
    fakezfs.save_state(str(paths["src_state"]), src)

    res = _run_pull(paths, now_ts=now_ts)
    assert res.returncode == 0, res.stderr

    vault_after = fakezfs.load_state(str(paths["vault_state"]))
    remaining = [s["name"] for s in vault_after["datasets"]["vault/desktop/rpool_DATA"]["snapshots"]]
    assert remaining == [_snap_name(ancient_2, "hourly")]


def test_warn_percent_exceeded_in_report(tmp_path: Path) -> None:
    paths = _setup_pull_env(tmp_path, vault_capacity=85, warn_percent=80)
    t0 = 1797100000
    src = fakezfs.load_state(str(paths["src_state"]))
    fakezfs.add_snapshot(src, "rpool/DATA", _snap_name(t0, "hourly"), creation=t0)
    fakezfs.save_state(str(paths["src_state"]), src)

    res = _run_pull(paths, now_ts=t0 + 400)
    assert res.returncode == 0, res.stderr
    report = read_json(paths["src_report"])
    assert report["pool_percent"] == 85
    assert report["warn_percent"] == 80
    assert report["warn_exceeded"] is True
    assert any("85%" in w for w in report["warnings"])


def test_flock_prevents_concurrent_runs(tmp_path: Path) -> None:
    paths = _setup_pull_env(tmp_path)
    paths["vault_lock"].parent.mkdir(parents=True, exist_ok=True)
    with open(paths["vault_lock"], "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        res = _run_pull(paths)
        assert res.returncode != 0
        assert "already running" in res.stderr.lower()
        assert not paths["ssh_log"].exists()
        assert not paths["src_report"].exists()


def test_ssh_failure_exits_nonzero(tmp_path: Path) -> None:
    paths = _setup_pull_env(tmp_path)
    res = _run_pull(paths, extra_env={"FAKESSH_FAIL_RC": "255"})
    assert res.returncode != 0
    assert "ssh list failed" in res.stderr.lower()


def test_systemd_units_validity() -> None:
    service = (SYSTEM_DIR / "zfs-vault-pull.service").read_text(encoding="utf-8")
    timer = (SYSTEM_DIR / "zfs-vault-pull.timer").read_text(encoding="utf-8")

    assert "Type=oneshot" in service
    assert "ExecStart=/usr/local/sbin/zfs-vault-pull" in service
    assert "Persistent=true" in timer
    assert "*:07:00" in timer
    assert "Unit=zfs-vault-pull.service" in timer


def test_mid_incremental_failure_preserves_progress_and_continues_other_datasets(
    tmp_path: Path,
) -> None:
    paths = _setup_pull_env(tmp_path)
    t0 = 1797100000
    h1 = _snap_name(t0, "hourly")
    h2 = _snap_name(t0 + 3600, "hourly")
    h3 = _snap_name(t0 + 7200, "hourly")

    src = fakezfs.load_state(str(paths["src_state"]))
    fakezfs.add_snapshot(src, "rpool/DATA", h1, creation=t0)
    fakezfs.add_snapshot(src, "rpool/USERDATA/home_j9vkcm", h1, creation=t0)
    fakezfs.save_state(str(paths["src_state"]), src)

    assert _run_pull(paths, now_ts=t0 + 300).returncode == 0

    # Add h2, h3 on both datasets, but fail send of rpool/DATA@h3.
    src = fakezfs.load_state(str(paths["src_state"]))
    fakezfs.add_snapshot(src, "rpool/DATA", h2, creation=t0 + 3600)
    fakezfs.add_snapshot(src, "rpool/DATA", h3, creation=t0 + 7200)
    fakezfs.add_snapshot(src, "rpool/USERDATA/home_j9vkcm", h2, creation=t0 + 3600)
    src["fail_rules"].append(
        {"cmd": "send", "target": f"rpool/DATA@{h3}", "rc": 1, "stderr": "send stream broken"}
    )
    fakezfs.save_state(str(paths["src_state"]), src)

    res = _run_pull(paths, now_ts=t0 + 7500)
    assert res.returncode != 0

    # rpool/DATA received h2, moved source vault hold h1 -> h2, stopped on h3.
    vault = fakezfs.load_state(str(paths["vault_state"]))
    assert [s["name"] for s in vault["datasets"]["vault/desktop/rpool_DATA"]["snapshots"]] == [h1, h2]
    # Other dataset rpool/USERDATA/home_j9vkcm still completed!
    assert [
        s["name"] for s in vault["datasets"]["vault/desktop/rpool_USERDATA_home_j9vkcm"]["snapshots"]
    ] == [h1, h2]

    src_after = fakezfs.load_state(str(paths["src_state"]))
    src_data = {s["name"]: s for s in src_after["datasets"]["rpool/DATA"]["snapshots"]}
    assert "vault" not in src_data[h1]["holds"]
    assert "vault" in src_data[h2]["holds"]
    assert "vault" not in src_data[h3]["holds"]

    report = read_json(paths["src_report"])
    assert report["ok"] is False
    assert any("send stream broken" in e for e in report["errors"])
    assert report["datasets"]["rpool/DATA"]["latest_snapshot"] == h2
    assert report["datasets"]["rpool/USERDATA/home_j9vkcm"]["latest_snapshot"] == h2


def test_missing_target_root_reports_error_and_exits_nonzero(tmp_path: Path) -> None:
    paths = _setup_pull_env(tmp_path)
    t0 = 1797100000
    src = fakezfs.load_state(str(paths["src_state"]))
    fakezfs.add_snapshot(src, "rpool/DATA", _snap_name(t0, "hourly"), creation=t0)
    fakezfs.save_state(str(paths["src_state"]), src)

    # Remove vault/desktop from vault pool.
    vault = fakezfs.load_state(str(paths["vault_state"]))
    del vault["datasets"]["vault/desktop"]
    fakezfs.save_state(str(paths["vault_state"]), vault)

    res = _run_pull(paths, now_ts=t0 + 300)
    assert res.returncode != 0
    report = read_json(paths["src_report"])
    assert report["ok"] is False
    assert any("vault/desktop" in e for e in report["errors"])

