"""Contract and end-to-end handoff tests between code-vault-sync (container) and code-vault-snap (host)."""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import Any

import fakezfs
from conftest import CODE_VAULT_COMMON_PATH, load_script_module, read_json, write_json
from test_vault_snap import make_sync_result, run_snap, setup_snap_env
from test_vault_sync import run_sync, setup_sync_env


def _wire_shared_mounts(tmp_path: Path, **sync_kwargs: Any) -> tuple[dict[str, Path], dict[str, Path]]:
    """Connect container sync's mirror/state/hoststatus directly to host snap's dataset/ct_state/ct_hoststatus."""
    sync_p = setup_sync_env(tmp_path / "sync", **sync_kwargs)
    snap_p = setup_snap_env(tmp_path / "snap")

    # Re-point sync.json to share host snap's mountpoint (/mirror), ct_state (/state), ct_hoststatus (/hoststatus)!
    sync_cfg = read_json(sync_p["sync_cfg"])
    sync_cfg["mirror_dir"] = str(snap_p["mountpoint"])
    sync_cfg["state_dir"] = str(snap_p["sync_result"].parent)
    sync_cfg["hoststatus_dir"] = str(snap_p["host_status"].parent)
    write_json(sync_p["sync_cfg"], sync_cfg)

    sync_p["mirror_dir"] = snap_p["mountpoint"]
    sync_p["state_dir"] = snap_p["sync_result"].parent
    sync_p["hoststatus_dir"] = snap_p["host_status"].parent
    sync_p["sync_state"] = snap_p["sync_result"].parent / "sync-state.json"
    sync_p["sync_result"] = snap_p["sync_result"]
    sync_p["host_status"] = snap_p["host_status"]
    sync_p["sync_lock"] = snap_p["sync_result"].parent / ".code-vault-sync.lock"
    return sync_p, snap_p


def test_sync_result_schema_contract_positive_and_negative() -> None:
    cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_contract_test")

    valid_cases = [
        make_sync_result("run_ok_000001"),
        make_sync_result(
            "run_anom_0002",
            synced=True,
            ok=False,
            anomalies=[{"dir": "/data/projects", "reason": "deleted_files=30 > 20"}],
        ),
        make_sync_result(
            "run_unreach_03",
            synced=False,
            ok=True,
            unreachable={
                "since": "2026-12-13T00:00:00+00:00",
                "count": 3,
                "last_attempt": "2026-12-13T00:15:00+00:00",
            },
            keep_all_days=None,
            keep_daily_days=None,
        ),
        make_sync_result(
            "run_err_00004",
            synced=False,
            ok=False,
            errors=["SSH authentication failed"],
            keep_all_days=None,
            keep_daily_days=None,
        ),
    ]
    for payload in valid_cases:
        val, err = cvc.validate_sync_result(payload)
        assert err is None and val is not None, (payload, err)

    invalid_cases = [
        "not-a-dict",
        {**make_sync_result("run_bad_01"), "schema_version": 2},
        {**make_sync_result("short")},
        {**make_sync_result("run_bad_02"), "unknown_key": 1},
        {**make_sync_result("run_bad_03"), "keep_all_days": 6},
        {**make_sync_result("run_bad_04"), "keep_all_days": 30, "keep_daily_days": 14},
        {**make_sync_result("run_bad_05"), "keep_all_days": None, "keep_daily_days": None, "synced": True},
        {**make_sync_result("run_bad_06"), "ok": True, "errors": ["err"]},
        {
            **make_sync_result("run_bad_07"),
            "synced": True,
            "unreachable": {"since": "2026-12-13T00:00:00+00:00", "count": 1, "last_attempt": "2026-12-13T00:00:00+00:00"},
        },
        {**make_sync_result("run_bad_08"), "anomalies": [{"dir": "/etc", "reason": "bad dir"}]},
        {**make_sync_result("run_bad_09"), "dirs": {"/data/projects": {"files": -1, "rsync_rc": 0}}},
    ]
    for bad in invalid_cases:
        val, err = cvc.validate_sync_result(bad)
        assert val is None and err is not None, f"should reject: {bad}"


def test_e2e_sync_to_snap_contract_rc23_deleted30_offline_and_report_merge(tmp_path: Path) -> None:
    """Full contract E2E: sync writes sync-result.json -> snap validates & snapshots -> sync merges host-status into vault.json."""
    cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_e2e_test")
    sync_p, snap_p = _wire_shared_mounts(tmp_path, vault_dirs=["/data/projects"])

    src = sync_p["remote_data"] / "projects"
    for i in range(40):
        (src / f"orig_{i:02d}.py").write_text(f"orig={i}\n", encoding="utf-8")

    # Round 0: sync -> validate contract -> snap -> validate host-status!
    t0 = 1797150000
    assert run_sync(sync_p, now_ts=t0).returncode == 0
    sr0_raw = read_json(sync_p["sync_result"])
    sr0, err0 = cvc.validate_sync_result(sr0_raw)
    assert err0 is None and sr0 is not None and sr0["synced"] is True

    assert run_snap(snap_p, now_ts=t0).returncode == 0
    hs0, hs0_err = cvc.validate_host_status(read_json(snap_p["host_status"]))
    assert hs0_err is None and hs0 is not None and hs0["snapshot_taken"] is True
    s1_name = hs0["latest_snapshot"]

    # Round 1: same dir deletes 30 + adds 30 + unreadable file (real rsync rc=23, deleted=30)!
    for i in range(30):
        (src / f"orig_{i:02d}.py").unlink()
        (src / f"new_{i:02d}.py").write_text(f"new={i}\n", encoding="utf-8")
    unreadable = src / "zzz_locked.py"
    unreadable.write_text("locked\n", encoding="utf-8")
    unreadable.chmod(0o000)
    try:
        t1 = t0 + 25 * 60
        assert run_sync(sync_p, now_ts=t1).returncode != 0
    finally:
        unreadable.chmod(0o644)

    sr1, err1 = cvc.validate_sync_result(read_json(sync_p["sync_result"]))
    assert err1 is None and sr1 is not None and sr1["synced"] is False and len(sr1["anomalies"]) == 1
    assert run_snap(snap_p, now_ts=t1).returncode == 0
    hs1 = read_json(snap_p["host_status"])
    assert hs1["snapshot_taken"] is False
    assert len(hs1["anomalies"]) == 1
    assert hs1["anomalies"][0]["last_snapshot_before"] == s1_name
    expected_until = datetime.datetime.fromtimestamp(t0 + 7 * 86400, datetime.timezone.utc).isoformat()
    assert hs1["anomalies"][0]["recoverable_until"] == expected_until

    # Also verify Round 1 desktop report ALREADY received enriched anomaly with recoverable_until + host block!
    rep1 = read_json(sync_p["report_path"])
    assert rep1["ok"] is False
    assert rep1["anomalies"][0]["last_snapshot_before"] == s1_name
    assert rep1["anomalies"][0]["recoverable_until"] == expected_until
    assert rep1["host"]["ok"] is True

    # Round 2: desktop goes offline for 40 days -> sync exits 0 with unreachable, snap deletes ZERO snapshots!
    t_off = t0 + 40 * 86400
    assert run_sync(sync_p, now_ts=t_off, extra_env={"TEST_SSH_UNREACHABLE": "No route to host"}).returncode == 0
    sr_off, err_off = cvc.validate_sync_result(read_json(sync_p["sync_result"]))
    assert err_off is None and sr_off is not None and sr_off["unreachable"]["count"] == 1
    assert run_snap(snap_p, now_ts=t_off).returncode == 0
    assert len(fakezfs.load_state(str(snap_p["zfs_state"]))["datasets"]["vault/desktop-code"]["snapshots"]) == 1
    assert not any(c[0] == "destroy" for c in fakezfs.load_state(str(snap_p["zfs_state"]))["history"])

    # Round 3: desktop returns at Day 0 + 50m (well inside 7-day floor) -> sync + snap succeed, S1 STILL preserved!
    t2 = t1 + 25 * 60
    assert run_sync(sync_p, now_ts=t2).returncode == 0
    assert run_snap(snap_p, now_ts=t2).returncode == 0
    zfs_final = fakezfs.load_state(str(snap_p["zfs_state"]))
    snap_names = [s["name"] for s in zfs_final["datasets"]["vault/desktop-code"]["snapshots"]]
    assert len(snap_names) == 2 and s1_name in snap_names
    assert not any(c[0] == "destroy" for c in zfs_final["history"])

    # Round 4: follow-up sync merges fresh host-status (2 snapshots) into desktop vault.json!
    t3 = t2 + 25 * 60
    assert run_sync(sync_p, now_ts=t3).returncode == 0
    rep_merged = read_json(sync_p["report_path"])
    assert rep_merged["ok"] is True
    assert rep_merged["unreachable"] is None
    assert len(rep_merged["snapshots"]) == 2
    assert rep_merged["host"]["last_run_id"] is not None
