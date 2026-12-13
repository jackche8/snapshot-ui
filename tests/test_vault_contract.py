"""Multi-source contract and end-to-end handoff tests between code-vault-sync (container) and code-vault-snap (host)."""

from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any

import fakezfs
from conftest import CODE_VAULT_COMMON_PATH, load_script_module, read_json, write_json
from test_vault_snap import make_sync_result, run_snap, setup_multi_snap_env
from test_vault_sync import run_sync, setup_multi_sync_env


def _wire_multi_shared_mounts(
    tmp_path: Path, source_specs: list[dict[str, Any]]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Connect multi-source container sync's mirror/state/hoststatus directly to host snap's directories."""
    sync_ctx = setup_multi_sync_env(tmp_path / "sync", source_specs)
    snap_ctx = setup_multi_snap_env(
        tmp_path / "snap",
        [{"name": s["name"]} for s in source_specs],
    )

    sync_cfg = read_json(sync_ctx["sync_cfg"])
    sync_cfg["mirror_dir"] = str(snap_ctx["mnt_base"])
    sync_cfg["state_dir"] = str(snap_ctx["ct_state_dir"])
    sync_cfg["hoststatus_dir"] = str(snap_ctx["ct_hoststatus_dir"])
    write_json(sync_ctx["sync_cfg"], sync_cfg)

    sync_ctx["mirror_base"] = snap_ctx["mnt_base"]
    sync_ctx["state_base"] = snap_ctx["ct_state_dir"]
    sync_ctx["hoststatus_base"] = snap_ctx["ct_hoststatus_dir"]
    sync_ctx["sync_lock"] = snap_ctx["ct_state_dir"] / ".code-vault-sync.lock"
    for s in source_specs:
        name = s["name"]
        sync_ctx["sources"][name]["mirror_dir"] = snap_ctx["sources"][name]["mountpoint"]
        sync_ctx["sources"][name]["state_dir"] = snap_ctx["ct_state_dir"] / name
        sync_ctx["sources"][name]["sync_state"] = snap_ctx["ct_state_dir"] / name / "sync-state.json"
        sync_ctx["sources"][name]["sync_result"] = snap_ctx["sources"][name]["sync_result"]
        sync_ctx["sources"][name]["host_status"] = snap_ctx["sources"][name]["host_status"]

    return sync_ctx, snap_ctx


def test_sync_result_schema_contract_positive_and_negative() -> None:
    cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_contract_test")

    valid_cases = [
        (make_sync_result("run_ok_000001", source="desktop", vault_root="/data"), "desktop", "/data"),
        (
            make_sync_result(
                "run_lap_00001", source="laptop-1", vault_root="/home/alice", vault_dir="/home/alice/code"
            ),
            "laptop-1",
            "/home/alice",
        ),
        (
            make_sync_result(
                "run_anom_0002",
                source="desktop",
                synced=True,
                ok=False,
                anomalies=[{"dir": "/data/projects", "reason": "deleted_files=30 > 20"}],
            ),
            "desktop",
            "/data",
        ),
        (
            make_sync_result(
                "run_unreach_03",
                source="laptop",
                vault_root="/home/alice",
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
            "laptop",
            "/home/alice",
        ),
        (
            make_sync_result(
                "run_err_00004",
                source="desktop",
                synced=False,
                ok=False,
                errors=["SSH authentication failed"],
                keep_all_days=None,
                keep_daily_days=None,
            ),
            "desktop",
            "/data",
        ),
    ]
    for payload, exp_src, exp_root in valid_cases:
        val, err = cvc.validate_sync_result(payload, expected_source=exp_src, expected_root=exp_root)
        assert err is None and val is not None, (payload, err)
        # Host-side validation (expected_root=None, expected_source=exp_src) also accepts!
        val_h, err_h = cvc.validate_sync_result(payload, expected_source=exp_src)
        assert err_h is None and val_h is not None, (payload, err_h)

    invalid_cases = [
        ("not-a-dict", None, None),
        ({**make_sync_result("run_bad_01"), "schema_version": 2}, "desktop", None),
        ({**make_sync_result("run_bad_src"), "source": "Bad_Name"}, None, None),
        (make_sync_result("run_forge_a", source="desktop"), "laptop", None),  # forged A's name!
        (make_sync_result("run_wrong_rt", source="laptop", vault_root="/data"), "laptop", "/home/alice"),
        (make_sync_result("short"), "desktop", None),
        ({**make_sync_result("run_bad_02"), "unknown_key": 1}, "desktop", None),
        ({**make_sync_result("run_bad_03"), "keep_all_days": 6}, "desktop", None),
        ({**make_sync_result("run_bad_04"), "keep_all_days": 30, "keep_daily_days": 14}, "desktop", None),
        ({**make_sync_result("run_bad_05"), "keep_all_days": None, "keep_daily_days": None, "synced": True}, "desktop", None),
        ({**make_sync_result("run_bad_06"), "ok": True, "errors": ["err"]}, "desktop", None),
        (
            {
                **make_sync_result("run_bad_07"),
                "synced": True,
                "unreachable": {"since": "2026-12-13T00:00:00+00:00", "count": 1, "last_attempt": "2026-12-13T00:00:00+00:00"},
            },
            "desktop",
            None,
        ),
        ({**make_sync_result("run_bad_08"), "anomalies": [{"dir": "/etc", "reason": "bad dir"}]}, "desktop", "/data"),
        ({**make_sync_result("run_bad_09"), "dirs": {"/data/projects": {"files": -1, "rsync_rc": 0}}}, "desktop", "/data"),
    ]
    for bad, exp_src, exp_root in invalid_cases:
        val, err = cvc.validate_sync_result(bad, expected_source=exp_src, expected_root=exp_root)
        assert val is None and err is not None, f"should reject: {bad}"

    # Host-status source mismatch rejected!
    good_hs = {
        "schema_version": 1,
        "source": "desktop",
        "ok": True,
        "finished_at": "2026-12-13T00:00:00+00:00",
        "snapshots": [],
        "anomalies": [],
        "warnings": [],
        "errors": [],
    }
    assert cvc.validate_host_status(good_hs, expected_source="desktop")[1] is None
    assert cvc.validate_host_status(good_hs, expected_source="laptop")[0] is None


def test_e2e_multi_host_sync_to_snap_contract_offline_anomaly_and_privacy(tmp_path: Path) -> None:
    """Full 2-host contract E2E: real rsync sync -> host snap -> isolated per-host vault.json reports."""
    cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_e2e_test")
    sync_ctx, snap_ctx = _wire_multi_shared_mounts(
        tmp_path,
        [
            {
                "name": "desktop",
                "host": "10.0.0.176",
                "port": 22,
                "rrsync_root": "/data",
                "vault_dirs": ["/data/projects"],
            },
            {
                "name": "laptop",
                "host": "10.0.0.180",
                "port": 2222,
                "rrsync_root": "/home/alice",
                "vault_dirs": ["/home/alice/code"],
            },
        ],
    )
    desk = sync_ctx["sources"]["desktop"]
    lap = sync_ctx["sources"]["laptop"]

    # Plant unregistered directory under state_dir; host snap must ignore it throughout!
    rogue_dir = snap_ctx["ct_state_dir"] / "rogue"
    rogue_dir.mkdir(parents=True)
    write_json(rogue_dir / "sync-result.json", make_sync_result("run_rogue_e2e", source="rogue"))

    src_desk = desk["remote_data"] / "projects"
    for i in range(40):
        (src_desk / f"orig_{i:02d}.py").write_text(f"orig={i}\n", encoding="utf-8")
    src_lap = lap["remote_data"] / "code"
    (src_lap / "lap_app.py").write_text("laptop_v1\n", encoding="utf-8")

    # Round 0: both online -> sync -> validate -> snap -> validate host-status!
    t0 = int(datetime.datetime(2026, 12, 1, 9, 0, 0).timestamp())
    assert run_sync(sync_ctx, now_ts=t0).returncode == 0
    for name, root in (("desktop", "/data"), ("laptop", "/home/alice")):
        sr, err = cvc.validate_sync_result(
            read_json(sync_ctx["sources"][name]["sync_result"]),
            expected_source=name,
            expected_root=root,
        )
        assert err is None and sr is not None and sr["synced"] is True

    assert run_snap(snap_ctx, now_ts=t0).returncode == 0
    hs_d0, err_d0 = cvc.validate_host_status(read_json(desk["host_status"]), expected_source="desktop")
    hs_l0, err_l0 = cvc.validate_host_status(read_json(lap["host_status"]), expected_source="laptop")
    assert err_d0 is None and hs_d0 is not None and hs_d0["snapshot_taken"] is True
    assert err_l0 is None and hs_l0 is not None and hs_l0["snapshot_taken"] is True
    desk_s1 = hs_d0["latest_snapshot"]
    lap_s1 = hs_l0["latest_snapshot"]

    # Round 1: desktop hits real rsync rc=23 + deleted=30 anomaly; laptop stays clean and takes a 2nd snapshot!
    for i in range(30):
        (src_desk / f"orig_{i:02d}.py").unlink()
        (src_desk / f"new_{i:02d}.py").write_text(f"new={i}\n", encoding="utf-8")
    unreadable = src_desk / "zzz_locked.py"
    unreadable.write_text("locked\n", encoding="utf-8")
    unreadable.chmod(0o000)
    try:
        t1 = t0 + 25 * 60
        r1 = run_sync(sync_ctx, now_ts=t1)
        assert r1.returncode != 0  # desktop failed; laptop still synced cleanly!
    finally:
        unreadable.chmod(0o644)

    assert run_snap(snap_ctx, now_ts=t1).returncode == 0
    hs_d1 = read_json(desk["host_status"])
    hs_l1 = read_json(lap["host_status"])
    assert hs_d1["snapshot_taken"] is False and len(hs_d1["anomalies"]) == 1
    assert hs_d1["anomalies"][0]["last_snapshot_before"] == desk_s1
    expected_until = datetime.datetime.fromtimestamp(t0 + 7 * 86400, datetime.timezone.utc).isoformat()
    assert hs_d1["anomalies"][0]["recoverable_until"] == expected_until
    assert hs_l1["snapshot_taken"] is True and hs_l1["ok"] is True

    # Verify strict report isolation on both hosts!
    rep_d1_txt = desk["report_path"].read_text(encoding="utf-8")
    rep_l1_txt = lap["report_path"].read_text(encoding="utf-8")
    assert "laptop" not in rep_d1_txt and "alice" not in rep_d1_txt
    assert "desktop" not in rep_l1_txt and "/data/projects" not in rep_l1_txt
    rep_d1 = json.loads(rep_d1_txt)
    rep_l1 = json.loads(rep_l1_txt)
    assert rep_d1["ok"] is False and rep_d1["anomalies"][0]["recoverable_until"] == expected_until
    assert rep_l1["ok"] is True and rep_l1["anomalies"] == []

    # Round 2 (Day 0 + 50m): desktop recovers; laptop goes offline -> both exit 0!
    t2 = t1 + 25 * 60
    assert run_sync(sync_ctx, now_ts=t2, host_overrides={"laptop": {"unreachable": "No route to host"}}).returncode == 0
    assert run_snap(snap_ctx, now_ts=t2).returncode == 0

    # Round 3 (Day 40): desktop stays online and prunes expired snaps; laptop STILL offline 40 days ->
    # laptop keeps BOTH Day 0 snapshots untouched!
    t_d40 = t0 + 40 * 86400
    assert run_sync(sync_ctx, now_ts=t_d40, host_overrides={"laptop": {"unreachable": "No route to host"}}).returncode == 0
    assert run_snap(snap_ctx, now_ts=t_d40).returncode == 0

    zfs_st = fakezfs.load_state(str(snap_ctx["zfs_state"]))
    lap_snaps = [s["name"] for s in zfs_st["datasets"]["vault/sources/laptop"]["snapshots"]]
    desk_snaps = [s["name"] for s in zfs_st["datasets"]["vault/sources/desktop"]["snapshots"]]
    assert len(lap_snaps) == 2 and lap_s1 in lap_snaps
    assert len(desk_snaps) == 1  # Day 0 snaps >30d expired on desktop after Day 40 new snapshot!

    # Round 4 (Day 40 + 5m): laptop reconnects -> clears unreachable, receives isolated laptop vault.json!
    assert run_sync(sync_ctx, now_ts=t_d40 + 300).returncode == 0
    rep_l4_txt = lap["report_path"].read_text(encoding="utf-8")
    assert "desktop" not in rep_l4_txt and "/data/projects" not in rep_l4_txt
    rep_l4 = json.loads(rep_l4_txt)
    assert rep_l4["source"] == "laptop" and rep_l4["ok"] is True and rep_l4["unreachable"] is None
    assert len(rep_l4["snapshots"]) == 2

    # Unregistered 'rogue' remained completely ignored!
    assert not (snap_ctx["host_state_dir"] / "rogue.json").exists()
    assert not (snap_ctx["ct_hoststatus_dir"] / "rogue" / "host-status.json").exists()
