"""Multi-source contract and full host-driven E2E tests between code-vault-snap (PVE host) and code-vault-sync (LXC)."""

from __future__ import annotations

import datetime
import json
from pathlib import Path

import pytest

import fakezfs
from conftest import CODE_VAULT_COMMON_PATH, load_script_module, read_json
from test_vault_snap import make_v2_sync_result, run_snap_multi, setup_host_driven_env


def test_sync_result_schema_contract_positive_and_negative() -> None:
    """Verify B2/B7 schema contract of code-vault-sync stdout JSON enforced by code-vault-snap."""
    cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_contract_test")

    valid_cases = [
        (
            make_v2_sync_result("run_ok_000001", source="desktop", outcome="synced", vault_root="/data", rsync_rc=0),
            "desktop",
            "run_ok_000001",
            "/data",
        ),
        (
            # B2: rsync rc=24 (vanished source files) is allowed for outcome="synced"!
            make_v2_sync_result(
                "run_v24_00002",
                source="laptop-1",
                outcome="synced",
                vault_root="/home/alice",
                vault_dir="/home/alice/code",
                rsync_rc=24,
                warnings=["rsync rc=24 vanished files"],
            ),
            "laptop-1",
            "run_v24_00002",
            "/home/alice",
        ),
        (
            make_v2_sync_result(
                "run_part_0003",
                source="desktop",
                outcome="synced_partial",
                rsync_rc=23,
                anomalies=[{"dir": "/data/projects", "reason": "rsync rc=23, deleted_files=30"}],
            ),
            "desktop",
            "run_part_0003",
            "/data",
        ),
        (
            make_v2_sync_result(
                "run_skip_0004",
                source="desktop",
                outcome="skipped_not_due",
                keep_all_days=7,
                keep_daily_days=30,
            ),
            "desktop",
            "run_skip_0004",
            "/data",
        ),
        (
            make_v2_sync_result(
                "run_unreach_5",
                source="laptop",
                outcome="unreachable",
                vault_root="/home/alice",
                unreachable={
                    "since": "2026-12-13T00:00:00+00:00",
                    "count": 3,
                    "last_attempt": "2026-12-13T00:15:00+00:00",
                },
                keep_all_days=None,
                keep_daily_days=None,
            ),
            "laptop",
            "run_unreach_5",
            "/home/alice",
        ),
        (
            make_v2_sync_result(
                "run_fail_0006",
                source="desktop",
                outcome="failed",
                errors=["SSH authentication failed"],
                keep_all_days=None,
                keep_daily_days=None,
            ),
            "desktop",
            "run_fail_0006",
            "/data",
        ),
    ]
    for payload, exp_src, exp_rid, exp_root in valid_cases:
        val, err = cvc.validate_sync_result(
            payload, expected_source=exp_src, expected_run_id=exp_rid, expected_root=exp_root
        )
        assert err is None and val is not None, (payload, err)
        val_h, err_h = cvc.validate_sync_result(payload, expected_source=exp_src, expected_run_id=exp_rid)
        assert err_h is None and val_h is not None, (payload, err_h)

    invalid_cases = [
        ("not-a-dict", None, None, None),
        ({**make_v2_sync_result("run_bad_01"), "schema_version": 2}, "desktop", "run_bad_01", None),
        ({**make_v2_sync_result("run_bad_src"), "source": "Bad_Name"}, None, "run_bad_src", None),
        # Forged source name & mismatched run_id
        (make_v2_sync_result("run_forge_a", source="desktop"), "laptop", "run_forge_a", None),
        (make_v2_sync_result("run_wrong_id", source="desktop"), "desktop", "run_expected_id", None),
        (make_v2_sync_result("run_wrong_rt", source="laptop", vault_root="/data"), "laptop", "run_wrong_rt", "/home/alice"),
        (make_v2_sync_result("short"), "desktop", "short", None),
        ({**make_v2_sync_result("run_bad_02"), "unknown_key": 1}, "desktop", "run_bad_02", None),
        ({**make_v2_sync_result("run_bad_out"), "outcome": "backed_up"}, "desktop", "run_bad_out", None),
        # B2: Self-contradictory `synced` outcomes
        (make_v2_sync_result("run_b2_empty", dirs_override={}), "desktop", "run_b2_empty", "/data"),
        (make_v2_sync_result("run_b2_rc23", rsync_rc=23), "desktop", "run_b2_rc23", "/data"),
        (make_v2_sync_result("run_b2_rc25", rsync_rc=25), "desktop", "run_b2_rc25", "/data"),
        (make_v2_sync_result("run_b2_noeff", omit_eff=True), "desktop", "run_b2_noeff", "/data"),
        (make_v2_sync_result("run_b2_okf", outcome="synced", ok=False), "desktop", "run_b2_okf", "/data"),
        (
            make_v2_sync_result("run_b2_anom", outcome="synced", anomalies=[{"dir": "/data/projects", "reason": "bad"}]),
            "desktop",
            "run_b2_anom",
            "/data",
        ),
        (
            make_v2_sync_result("run_b2_partok", outcome="synced_partial", ok=True, rsync_rc=23),
            "desktop",
            "run_b2_partok",
            "/data",
        ),
        # Retention bounds & bad paths
        ({**make_v2_sync_result("run_bad_03"), "keep_all_days": 6}, "desktop", "run_bad_03", None),
        ({**make_v2_sync_result("run_bad_04"), "keep_all_days": 30, "keep_daily_days": 14}, "desktop", "run_bad_04", None),
        ({**make_v2_sync_result("run_bad_06"), "ok": True, "errors": ["err"]}, "desktop", "run_bad_06", None),
        (
            {
                **make_v2_sync_result("run_bad_07"),
                "unreachable": {
                    "since": "2026-12-13T00:00:00+00:00",
                    "count": 1,
                    "last_attempt": "2026-12-13T00:00:00+00:00",
                },
            },
            "desktop",
            "run_bad_07",
            None,
        ),
        # B7: Lone surrogate rejected at schema boundary!
        (
            make_v2_sync_result("run_b7_surr", warnings=["bad\ud800char"]),
            "desktop",
            "run_b7_surr",
            "/data",
        ),
        (
            {**make_v2_sync_result("run_bad_09"), "dirs": {"/data/projects": {"files": -1, "rsync_rc": 0}}},
            "desktop",
            "run_bad_09",
            "/data",
        ),
    ]
    for bad, exp_src, exp_rid, exp_root in invalid_cases:
        val, err = cvc.validate_sync_result(
            bad, expected_source=exp_src, expected_run_id=exp_rid, expected_root=exp_root
        )
        assert val is None and err is not None, f"should reject: {bad}"


def test_e2e_host_driven_two_hosts_full_lifecycle_awaiting_partial_offline_and_privacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Full host-driven 2-host E2E: code-vault-snap -> pct exec -> real code-vault-sync -> real rsync/rrsync -> agent."""
    ctx = setup_host_driven_env(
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
        min_interval_minutes=10,
    )
    desk = ctx["sources"]["desktop"]
    lap = ctx["sources"]["laptop"]

    src_desk = desk["remote_data"] / "projects"
    for i in range(40):
        (src_desk / f"orig_{i:02d}.py").write_text(f"orig={i}\n", encoding="utf-8")
    src_lap = lap["remote_data"] / "code"
    (src_lap / "lap_app.py").write_text("laptop_v1\n", encoding="utf-8")

    # Round 0 (Day 0 09:00): Both online -> sequential sync -> snapshot+hold -> backed_up reports!
    t0 = int(datetime.datetime(2026, 12, 1, 9, 0, 0).timestamp())
    rc0, _o0, e0 = run_snap_multi(monkeypatch, capsys, ctx, now_ts=t0)
    assert rc0 == 0, e0

    # Verify pct call order: desktop sync -> desktop report -> laptop sync -> laptop report under vs-<name>!
    pct_calls = [json.loads(line) for line in ctx["pct_log"].read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [(c["source"], c["user"], c["subcmd"]) for c in pct_calls] == [
        ("desktop", "vs-desktop", "sync"),
        ("desktop", "vs-desktop", "report"),
        ("laptop", "vs-laptop", "sync"),
        ("laptop", "vs-laptop", "report"),
    ]
    assert pct_calls[0]["run_id"] == pct_calls[1]["run_id"]
    assert pct_calls[2]["run_id"] == pct_calls[3]["run_id"]

    rep_d0 = read_json(desk["report_path"])
    rep_l0 = read_json(lap["report_path"])
    assert rep_d0["status"] == "backed_up" and rep_d0["ok"] is True and len(rep_d0["snapshots"]) == 1
    assert rep_l0["status"] == "backed_up" and rep_l0["ok"] is True and len(rep_l0["snapshots"]) == 1
    desk_s0 = rep_d0["snapshots"][0]["name"]
    lap_s0 = rep_l0["snapshots"][0]["name"]

    # Round 1 (Day 0 09:02): desktop immediate nonce within min_interval -> synced_awaiting_snapshot (ok=False)!
    desk["request_file"].write_text("nonce-e2e-01", encoding="utf-8")
    (src_desk / "fresh.py").write_text("v2\n", encoding="utf-8")
    t1 = t0 + 120
    rc1, _o1, e1 = run_snap_multi(monkeypatch, capsys, ctx, now_ts=t1)
    assert rc1 == 0, e1
    rep_d1 = read_json(desk["report_path"])
    assert rep_d1["status"] == "synced_awaiting_snapshot" and rep_d1["ok"] is False

    # Round 2 (Day 0 09:12): container skipped_not_due, host follows up awaiting_snapshot -> backed_up (ok=True)!
    t2 = t0 + 12 * 60
    rc2, _o2, e2 = run_snap_multi(monkeypatch, capsys, ctx, now_ts=t2)
    assert rc2 == 0, e2
    rep_d2 = read_json(desk["report_path"])
    assert rep_d2["status"] == "backed_up" and rep_d2["ok"] is True and len(rep_d2["snapshots"]) == 2
    desk_s1 = rep_d2["snapshots"][-1]["name"]

    # Round 3 (Day 0 09:40): desktop hits real rsync rc=23 + deleted=30; laptop syncs cleanly ->
    # desktop preserves partial data with snapshot, reports status=failed + anomalies; laptop backed_up!
    for i in range(30):
        (src_desk / f"orig_{i:02d}.py").unlink()
        (src_desk / f"new_{i:02d}.py").write_text(f"new={i}\n", encoding="utf-8")
    unreadable = src_desk / "zzz_locked.py"
    unreadable.write_text("locked\n", encoding="utf-8")
    unreadable.chmod(0o000)
    t3 = t0 + 40 * 60
    try:
        rc3, _o3, _e3 = run_snap_multi(monkeypatch, capsys, ctx, now_ts=t3)
    finally:
        unreadable.chmod(0o644)
    assert rc3 != 0

    rep_d3_raw = desk["report_path"].read_text(encoding="utf-8")
    rep_l3_raw = lap["report_path"].read_text(encoding="utf-8")
    assert "laptop" not in rep_d3_raw and "alice" not in rep_d3_raw
    assert "desktop" not in rep_l3_raw and "/data/projects" not in rep_l3_raw
    rep_d3 = json.loads(rep_d3_raw)
    rep_l3 = json.loads(rep_l3_raw)
    assert rep_d3["status"] == "failed" and rep_d3["ok"] is False
    assert len(rep_d3["snapshots"]) == 3  # partial sync preserved by snapshot!
    assert len(rep_d3["anomalies"]) == 1
    assert rep_d3["anomalies"][0]["last_snapshot_before"] == desk_s1
    assert rep_d3["anomalies"][0]["recoverable_until"] is not None
    assert rep_l3["status"] == "backed_up" and rep_l3["ok"] is True and len(rep_l3["snapshots"]) == 2

    # Round 4 (Day 40): desktop recovers & prunes >30d Day 0 snaps; laptop unreachable -> ALL laptop snaps preserved!
    t_d40 = t0 + 40 * 86400
    rc4, _o4, e4 = run_snap_multi(
        monkeypatch,
        capsys,
        ctx,
        now_ts=t_d40,
        host_overrides={"laptop": {"unreachable": "No route to host"}},
    )
    assert rc4 == 0, e4
    zfs_d40 = fakezfs.load_state(str(ctx["zfs_state"]))
    desk_snaps_40 = [s["name"] for s in zfs_d40["datasets"]["vault/sources/desktop"]["snapshots"]]
    lap_snaps_40 = [s["name"] for s in zfs_d40["datasets"]["vault/sources/laptop"]["snapshots"]]
    assert len(desk_snaps_40) == 1 and desk_s0 not in desk_snaps_40
    assert len(lap_snaps_40) == 2 and lap_s0 in lap_snaps_40

    # Round 5 (Day 40 + 30m): laptop reconnects -> clears unreachable, snapshots, prunes expired Day 0 snaps, isolated report!
    rc5, _o5, e5 = run_snap_multi(monkeypatch, capsys, ctx, now_ts=t_d40 + 30 * 60)
    assert rc5 == 0, e5
    rep_l5_raw = lap["report_path"].read_text(encoding="utf-8")
    assert "desktop" not in rep_l5_raw and "/data/projects" not in rep_l5_raw
    rep_l5 = json.loads(rep_l5_raw)
    assert rep_l5["source"] == "laptop" and rep_l5["status"] == "backed_up" and rep_l5["ok"] is True
    assert rep_l5["unreachable"] is None
    assert len(rep_l5["snapshots"]) == 1
