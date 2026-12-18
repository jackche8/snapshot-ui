"""Round 9 multi-source contract (vault-contract-r9.md) and full host-driven E2E tests."""

from __future__ import annotations

import datetime
import json
from pathlib import Path

import pytest

import fakezfs
from conftest import CODE_VAULT_COMMON_PATH, load_script_module, read_json
from test_vault_snap import make_sync_result, round_record, run_snap_multi, setup_host_driven_env
from test_vault_sync import make_round_record


def test_sync_result_and_v2_report_contract_positive_and_negative() -> None:
    """Verify Round 9 sync-result schema AND vault-contract-r9.md v2 report schema positive & negative cases."""
    cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_contract_r9")

    # 1) sync-result positive cases
    two_dir_partial_eff = {
        "root": "/data",
        "source_name": "desktop",
        "dirs": ["/data/projects", "/data/backup"],
        "exclude": ["node_modules/"],
        "dir_excludes": {},
        "keep_env": True,
        "respect_gitignore": True,
        "every_minutes": 20,
        "using_fallback_config": False,
    }
    two_dir_partial_dirs = {
        "/data/projects": {
            "files": 10,
            "deleted_files": 0,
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
            "error": "rsync /data/backup failed (rc=23): permission denied",
        },
    }
    valid_sync = [
        (
            make_sync_result("run_ok_000001", source="desktop", outcome="synced", vault_root="/data", rsync_rc=0),
            "desktop",
            "run_ok_000001",
            "/data",
        ),
        (
            make_sync_result(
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
            make_sync_result(
                "run_part_0003",
                source="desktop",
                outcome="partial",
                dirs_override=two_dir_partial_dirs,
                eff_override=two_dir_partial_eff,
                errors=["rsync /data/backup failed (rc=23)"],
            ),
            "desktop",
            "run_part_0003",
            "/data",
        ),
        (
            make_sync_result("run_skip_0004", source="desktop", outcome="skipped_not_due"),
            "desktop",
            "run_skip_0004",
            "/data",
        ),
        (
            make_sync_result(
                "run_unreach_5",
                source="laptop",
                outcome="unreachable",
                vault_root="/home/alice",
                unreachable={
                    "since": "2026-12-13T00:00:00Z",
                    "count": 3,
                    "last_attempt": "2026-12-13T00:15:00Z",
                },
                omit_eff=True,
            ),
            "laptop",
            "run_unreach_5",
            "/home/alice",
        ),
        (
            make_sync_result(
                "run_fail_0006",
                source="desktop",
                outcome="failed",
                errors=["SSH authentication failed"],
                omit_eff=True,
            ),
            "desktop",
            "run_fail_0006",
            "/data",
        ),
    ]
    for payload, exp_src, exp_rid, exp_root in valid_sync:
        val, err = cvc.validate_sync_result(
            payload, expected_source=exp_src, expected_run_id=exp_rid, expected_root=exp_root
        )
        assert err is None and val is not None, (payload, err)

    # 2) sync-result negative cases (incl. all review-snap6 counterexamples!)
    invalid_sync = [
        ("not-a-dict", None, None, None),
        ({**make_sync_result("run_bad_01"), "schema_version": 1}, "desktop", "run_bad_01", None),
        # Retired fields (the computer no longer gets reports; retention is not configurable) -> REJECTED!
        ({**make_sync_result("run_ret_01"), "triggered_by_nonce": None}, "desktop", "run_ret_01", "/data"),
        ({**make_sync_result("run_ret_02"), "keep_all_days": 7}, "desktop", "run_ret_02", "/data"),
        (make_sync_result("run_ret_03", eff_override={**make_sync_result("x")["effective_config"], "keep_daily_days": 30}),
         "desktop", "run_ret_03", "/data"),
        (make_sync_result("run_forge_a", source="desktop"), "laptop", "run_forge_a", None),
        (make_sync_result("run_wrong_id", source="desktop"), "desktop", "run_expected_id", None),
        # Nested effective_config.source_name != top-level source!
        (make_sync_result("run_eff_mm", source="desktop", eff_source_name="laptop"), "desktop", "run_eff_mm", "/data"),
        # Legacy outcome name rejected!
        ({**make_sync_result("run_old_out"), "outcome": "synced_partial"}, "desktop", "run_old_out", "/data"),
        # Sole dir rc=255 claiming partial -> REJECTED!
        (
            make_sync_result("run_p255", outcome="partial", rsync_rc=255, dir_error="ssh failed", errors=["ssh failed"]),
            "desktop",
            "run_p255",
            "/data",
        ),
        # Partial with failed dir missing explicit `error` -> REJECTED!
        (
            make_sync_result(
                "run_p_noerr",
                outcome="partial",
                dirs_override={
                    **two_dir_partial_dirs,
                    "/data/backup": {k: v for k, v in two_dir_partial_dirs["/data/backup"].items() if k != "error"},
                },
                eff_override=two_dir_partial_eff,
                errors=["rc=23"],
            ),
            "desktop",
            "run_p_noerr",
            "/data",
        ),
        # Missing required stat fields (only rsync_rc=0) -> REJECTED!
        (
            make_sync_result("run_miss_stat", dirs_override={"/data/projects": {"rsync_rc": 0}}),
            "desktop",
            "run_miss_stat",
            "/data",
        ),
        # synced with rc=23 -> REJECTED!
        (make_sync_result("run_b2_rc23", rsync_rc=23), "desktop", "run_b2_rc23", "/data"),
        # Lone surrogate -> REJECTED!
        (make_sync_result("run_b7_surr", warnings=["bad\ud800char"]), "desktop", "run_b7_surr", "/data"),
        # Round 10 Group 3: free-text-only anomaly (no code/params) -> REJECTED!
        (
            make_sync_result(
                "run_r10_an1",
                outcome="partial",
                dirs_override=two_dir_partial_dirs,
                eff_override=two_dir_partial_eff,
                anomalies=[{"dir": "/data/projects", "reason": "free text vault/sources/laptop"}],
            ),
            "desktop",
            "run_r10_an1",
            "/data",
        ),
        # Round 10 Group 3: anomaly dir NOT in effective_config.dirs -> REJECTED!
        (
            make_sync_result(
                "run_r10_an2",
                outcome="partial",
                dirs_override=two_dir_partial_dirs,
                eff_override=two_dir_partial_eff,
                anomalies=[{"dir": "/data/unconfigured", "code": "empty_dir", "params": {}}],
            ),
            "desktop",
            "run_r10_an2",
            "/data",
        ),
        # Round 10 Group 3: truncated_fields outside fixed enum -> REJECTED!
        (
            make_sync_result(
                "run_r10_tf1",
                outcome="partial",
                dirs_override=two_dir_partial_dirs,
                eff_override=two_dir_partial_eff,
                truncated=True,
                truncated_fields=["vault/sources/laptop"],
            ),
            "desktop",
            "run_r10_tf1",
            "/data",
        ),
    ]
    for bad, exp_src, exp_rid, exp_root in invalid_sync:
        val, err = cvc.validate_sync_result(
            bad, expected_source=exp_src, expected_run_id=exp_rid, expected_root=exp_root
        )
        assert val is None and err is not None, f"should reject: {bad}"

    # Round 10 Group 3: structured anomaly with extraneous `reason` is accepted AND `reason` is stripped!
    val_strip, err_strip = cvc.validate_sync_result(
        make_sync_result(
            "run_r10_strip",
            outcome="partial",
            dirs_override=two_dir_partial_dirs,
            eff_override=two_dir_partial_eff,
            anomalies=[
                {
                    "dir": "/data/projects",
                    "code": "deleted_over_threshold",
                    "params": {"deleted_files": 30, "threshold": 20},
                    "reason": "evil vault/sources/laptop",
                }
            ],
        ),
        expected_source="desktop",
        expected_run_id="run_r10_strip",
        expected_root="/data",
    )
    assert err_strip is None and val_strip is not None
    assert val_strip["anomalies"] == [
        {"dir": "/data/projects", "code": "deleted_over_threshold", "params": {"deleted_files": 30, "threshold": 20}}
    ]
    assert (
        cvc.format_anomaly_reason("deleted_over_threshold", {"deleted_files": 30, "threshold": 20})
        == "本轮删除 30 个文件，超过阈值 20"
    )
    # 规则变化后的说明只陈述事实，不说删除就是勾选造成的（主管裁决，§4.5 非阻断 1）
    assert (
        cvc.format_anomaly_reason("deleted_over_threshold", {"deleted_files": 30, "threshold": 20, "selection_changed": 1})
        == "本轮删除 30 个文件，超过阈值 20（勾选有变化：如果重新勾选了之前停止同步的内容，部分删除可能来自那里）"
    )

    # 3) vault-contract-r9.md v2 report contract positive & negative cases
    for st in ("backed_up", "partial", "failed"):
        rep = make_round_record(status=st)
        assert cvc.validate_vault_report(rep, expected_source="desktop")[1] is None

    for bad_rep in (
        make_round_record(status="failed", ok=True),
        make_round_record(status="partial", ok=True),
        make_round_record(status="backed_up", ok=False),
        make_round_record(status="synced_awaiting_snapshot", ok=False),
        make_round_record(status="unreachable", ok=False),
        make_round_record(status="skipped_not_due", ok=False),
        make_round_record(source="laptop"),
        {**make_round_record(), "schema_version": 1},
        {**make_round_record(), "schema_version": 2},
        {**make_round_record(), "schema_version": 3},
        {**make_round_record(), "host_seq": 0},
        {**make_round_record(), "triggered_by_nonce": None},
        {**make_round_record(), "extra": True},
        {k: v for k, v in make_round_record().items() if k != "last_success"},
        {**make_round_record(), "unreachable_since_last_report": {"count": 0, "first": None, "last": None}},
        make_round_record(effective_config={"every_minutes": 20, "dirs": ["/data/projects"], "keep_all_days": 7,
                                            "using_fallback_config": False}),
        make_round_record(truncated=True, truncated_fields=["vault/sources/laptop"]),
        make_round_record(truncated=True, truncated_fields=["warnings"]),
        make_round_record(
            status="partial",
            anomalies=[
                {
                    "dir": "/data/not-configured",
                    "reason": "源目录为空",
                    "last_snapshot_before": None,
                    "recoverable_until": None,
                }
            ],
        ),
    ):
        assert cvc.validate_vault_report(bad_rep, expected_source="desktop")[0] is None, f"should reject: {bad_rep}"


def test_optional_anomaly_params_only_pick_another_fixed_template() -> None:
    """v2 (design §4.5, §4.7): `selection_changed` and `include_unit` are 1 when present, allowed only on their codes,
    and only change which fixed text the host renders; the round record still carries just that text."""
    cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_contract_optional")
    eff = {"root": "/data", "source_name": "desktop", "dirs": ["/data/notes"], "exclude": [], "dir_excludes": {},
           "keep_env": True, "respect_gitignore": True, "every_minutes": 20, "using_fallback_config": False}
    dirs = {"/data/notes": {"files": 0, "deleted_files": 0, "files_transferred": 0, "bytes_transferred": 0,
                            "bytes_received": 0, "rsync_rc": 0}}

    def check(code: str, params: dict[str, int]) -> str | None:
        res = make_sync_result("run_opt_00001", outcome="partial", dirs_override=dirs, eff_override=eff,
                                  anomalies=[{"dir": "/data/notes", "code": code, "params": params}])
        return cvc.validate_sync_result(res, expected_source="desktop", expected_run_id="run_opt_00001",
                                        expected_root="/data")[1]

    for code, params in (("empty_dir", {"include_unit": 1}), ("missing_dir", {"rsync_rc": 23, "include_unit": 1}),
                         ("max_delete", {"max_delete": 50, "selection_changed": 1}), ("empty_dir", {})):
        assert check(code, params) is None, (code, params)
    for code, params in (("empty_dir", {"include_unit": 2}), ("empty_dir", {"include_unit": True}),
                         ("max_delete", {"max_delete": 50, "include_unit": 1}),
                         ("missing_dir", {"rsync_rc": 23, "selection_changed": 1}), ("empty_dir", {"other": 1})):
        assert check(code, params) is not None, (code, params)
    assert cvc.format_anomaly_reason("empty_dir", {}) == "源目录为空"
    assert cvc.format_anomaly_reason("empty_dir", {"include_unit": 1}) == cvc.INCLUDE_EMPTY_REASON
    assert cvc.format_anomaly_reason("missing_dir", {"rsync_rc": 23}) == "源目录不存在或无法访问（rsync rc=23）"
    assert cvc.format_anomaly_reason("missing_dir", {"rsync_rc": 23, "include_unit": 1}) == \
        "单元所在的文件夹不存在或无法访问（rsync rc=23）"


def test_e2e_r9_host_driven_two_hosts_v2_contract_partial_throttle_offline_and_privacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Full Round 9 2-host E2E verifying vault-contract-r9.md across backed_up, throttled, partial, offline, Day 8 complete-first cleanup, and privacy."""
    cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_e2e_r9")
    ctx = setup_host_driven_env(
        tmp_path,
        [
            {
                "name": "desktop",
                "host": "10.0.0.176",
                "port": 22,
                "rrsync_root": "/data",
                "vault_dirs": ["/data/projects", "/data/backup"],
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

    (desk["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    (desk["remote_data"] / "backup" / "doc.txt").write_text("doc1\n", encoding="utf-8")
    (lap["remote_data"] / "code" / "lap_app.py").write_text("laptop_v1\n", encoding="utf-8")

    def ts_local(y: int, m: int, d: int, h: int, minute: int = 0) -> int:
        return int(datetime.datetime(y, m, d, h, minute, 0).timestamp())

    # Round 0 (Day 0 09:00): Both online -> backed_up, v2 contract valid, zero cross-host leaks!
    t0 = ts_local(2026, 12, 1, 9, 0)
    rc0, _o0, e0 = run_snap_multi(monkeypatch, capsys, ctx, now_ts=t0)
    assert rc0 == 0, e0
    rep_d0 = round_record(ctx, "desktop")
    rep_l0 = round_record(ctx, "laptop")
    assert cvc.validate_vault_report(rep_d0, expected_source="desktop")[1] is None
    assert cvc.validate_vault_report(rep_l0, expected_source="laptop")[1] is None
    assert rep_d0["schema_version"] == cvc.REPORT_SCHEMA_VERSION and rep_d0["status"] == "backed_up" and rep_d0["ok"] is True
    assert rep_l0["schema_version"] == cvc.REPORT_SCHEMA_VERSION and rep_l0["status"] == "backed_up" and rep_l0["ok"] is True
    assert (desk["mountpoint"] / ".code-vault-run").read_text(encoding="utf-8").strip() == rep_d0["run_id"]
    assert (lap["mountpoint"] / ".code-vault-run").read_text(encoding="utf-8").strip() == rep_l0["run_id"]
    desk_s0 = rep_d0["snapshots"][0]["name"]
    lap_s0 = rep_l0["snapshots"][0]["name"]
    desk_s0_creation = rep_d0["last_success"]
    assert desk_s0_creation == rep_d0["last_snapshot"]

    # Round 1 (Day 0 09:02, < 10m min_interval): BOTH throttled BEFORE sync -> ZERO pct calls!
    pct_before_th = len(ctx["pct_log"].read_text(encoding="utf-8").splitlines())
    rc1, _o1, e1 = run_snap_multi(monkeypatch, capsys, ctx, now_ts=ts_local(2026, 12, 1, 9, 2))
    assert rc1 == 0, e1
    assert len(ctx["pct_log"].read_text(encoding="utf-8").splitlines()) == pct_before_th

    # Round 2 (Day 0 21:00): desktop gets partial (projects ok, backup unreadable rc=23); laptop gets backed_up!
    locked = desk["remote_data"] / "backup" / "zzz_locked.txt"
    locked.write_text("locked\n", encoding="utf-8")
    locked.chmod(0o000)
    try:
        rc2, _o2, _e2 = run_snap_multi(monkeypatch, capsys, ctx, now_ts=ts_local(2026, 12, 1, 21, 0))
    finally:
        locked.chmod(0o644)
    assert rc2 != 0

    status_dir = ctx["web_dir"] / "status"
    rep_d2_raw = (status_dir / "desktop.json").read_text(encoding="utf-8")
    rep_l2_raw = (status_dir / "laptop.json").read_text(encoding="utf-8")
    assert "laptop" not in rep_d2_raw and "alice" not in rep_d2_raw
    assert "desktop" not in rep_l2_raw and "/data/projects" not in rep_l2_raw

    rep_d2 = json.loads(rep_d2_raw)["report"]
    rep_l2 = json.loads(rep_l2_raw)["report"]
    assert cvc.validate_vault_report(rep_d2, expected_source="desktop")[1] is None
    assert cvc.validate_vault_report(rep_l2, expected_source="laptop")[1] is None
    assert rep_d2["status"] == "partial" and rep_d2["ok"] is False
    # Newest-to-oldest: [0] is 21:00 partial, [1] is 09:00 complete!
    assert rep_d2["snapshots"][0]["complete"] is False
    assert rep_d2["snapshots"][1]["name"] == desk_s0 and rep_d2["snapshots"][1]["complete"] is True
    assert rep_d2["last_success"] == desk_s0_creation
    assert rep_d2["last_snapshot"] == rep_d2["snapshots"][0]["creation"]
    desk_s1_partial = rep_d2["snapshots"][0]["name"]
    assert rep_l2["status"] == "backed_up" and rep_l2["ok"] is True and len(rep_l2["snapshots"]) == 2

    lap_seen_d0 = read_json(status_dir / "laptop.json")["last_seen"]

    # Round 3 (Day 8 12:00): desktop recovers (backed_up) -> Day 0 is past the 7 days, so its latest complete
    # point stays (for ever) and its later partial one goes.  laptop unreachable -> ZERO snapshots, ZERO
    # deletions, and the page sees the round as unreachable with the computer last seen on Day 0.
    t_d8 = ts_local(2026, 12, 9, 12, 0)
    rc3, _o3, e3 = run_snap_multi(
        monkeypatch,
        capsys,
        ctx,
        now_ts=t_d8,
        host_overrides={"laptop": {"unreachable": "No route to host"}},
    )
    assert rc3 == 0, e3
    zfs_d8 = fakezfs.load_state(str(ctx["zfs_state"]))
    desk_names_d8 = {s["name"] for s in zfs_d8["datasets"]["vault/sources/desktop"]["snapshots"]}
    lap_names_d8 = [s["name"] for s in zfs_d8["datasets"]["vault/sources/laptop"]["snapshots"]]
    assert desk_s0 in desk_names_d8 and desk_s1_partial not in desk_names_d8
    assert len(lap_names_d8) == 2 and lap_s0 in lap_names_d8
    lap_st3 = read_json(status_dir / "laptop.json")
    assert lap_st3["last_round"]["outcome"] == "unreachable" and lap_st3["last_seen"] == lap_seen_d0

    # Round 4 (Day 40 12:00): laptop STILL unreachable; its Day 0 points are all still there.
    t_d40 = ts_local(2027, 1, 10, 12, 0)
    rc4, _o4, e4 = run_snap_multi(
        monkeypatch,
        capsys,
        ctx,
        now_ts=t_d40,
        host_overrides={"laptop": {"unreachable": "No route to host"}},
    )
    assert rc4 == 0, e4
    assert len(fakezfs.load_state(str(ctx["zfs_state"]))["datasets"]["vault/sources/laptop"]["snapshots"]) == 2
    assert read_json(status_dir / "laptop.json")["last_round"]["outcome"] == "unreachable"

    # Round 5 (Day 40 12:30): laptop reconnects -> backed_up; nothing about the offline time is sent anywhere.
    rc5, _o5, e5 = run_snap_multi(monkeypatch, capsys, ctx, now_ts=ts_local(2027, 1, 10, 12, 30))
    assert rc5 == 0, e5
    rep_l5_raw = (status_dir / "laptop.json").read_text(encoding="utf-8")
    assert "desktop" not in rep_l5_raw and "/data/projects" not in rep_l5_raw
    st_l5 = json.loads(rep_l5_raw)
    rep_l5 = st_l5["report"]
    assert cvc.validate_vault_report(rep_l5, expected_source="laptop")[1] is None
    assert rep_l5["status"] == "backed_up" and rep_l5["ok"] is True
    assert st_l5["last_round"]["outcome"] == "synced" and st_l5["last_seen"] != lap_seen_d0
    # Day 0 of the laptop is now 40 days old: its latest complete point (21:00) stays, for ever; 09:00 goes.
    lap_names_d40 = {s["name"] for s in fakezfs.load_state(str(ctx["zfs_state"]))["datasets"]["vault/sources/laptop"]["snapshots"]}
    assert lap_names_d40 == {rep_l2["snapshots"][0]["name"], rep_l5["snapshots"][0]["name"]}, lap_names_d40
    host_state_l = read_json(lap["host_state"])
    for retired in ("unreachable_since_last_report", "pending_report", "last_report_seq", "last_report_status"):
        assert retired not in host_state_l


ROUND_SHAPES = {   # what make_sync_result needs for each outcome to be a valid result
    "synced": {}, "skipped_not_due": {},
    "partial": {"rsync_rc": 24, "errors": ["some files vanished"]},
    "empty": {"ok": True, "dirs_override": {}},
    "failed": {"errors": ["selection_invalid: no unit"]},
    "unreachable": {"unreachable": {"since": "2026-12-13T10:00:00Z", "count": 1, "last_attempt": "2026-12-13T10:00:00Z"}},
}


# Every outcome with the computer's own config, the cached one, or none; the contract wants the config a synced,
# partial, empty or not-due round ran with, so those come with one.
ROUND_CASES = [(o, c) for o in ROUND_SHAPES for c in ("own", "cached", "none")
               if c != "none" or o in ("failed", "unreachable")]


@pytest.mark.parametrize("outcome, config", ROUND_CASES)
def test_a_round_reached_the_computer_only_when_it_ran_with_the_config_the_computer_sent(outcome: str, config: str) -> None:
    """Review st3r T4: common.round_reached (the page's last_seen) judges every outcome alike, by where the round's
    config came from: the computer's own this round (using_fallback_config false), the container's cache, or none.
    Each result is first checked with the container contract, as the host does."""
    cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_round_reached")
    kept = config != "none" and outcome != "unreachable"
    raw = make_sync_result("run_reach_0001", outcome=outcome, omit_eff=not kept, **ROUND_SHAPES[outcome])
    if kept:
        raw["effective_config"]["using_fallback_config"] = config == "cached"
        if outcome == "empty":
            raw["effective_config"]["dirs"] = []
    res, err = cvc.validate_sync_result(raw, expected_source="desktop", expected_run_id="run_reach_0001")
    assert err is None and res is not None, err
    assert cvc.round_reached(res) is (outcome != "unreachable" and config == "own")


BAD_ROOTS = ["", "data", "/", "/data/", "/data/../etc", "/da*ta", "/da\nta", 5, None, ["/data"]]
SOURCE_ROOT_CASES = [
    ({"root": "/data"}, {}, "/data"),
    ({"root": "/data"}, {"effective_config": {"root": "/home/alice"}}, "/data"),      # the record decides
    ({"host": "192.0.2.10"}, {"effective_config": {"root": "/home/alice"}}, "/home/alice"),  # no root in it: the last round's
    (None, {"effective_config": {"root": "/data"}}, "/data"),
    (None, {}, None),
    (None, None, None),
    *[({"root": bad}, {"effective_config": {"root": "/data"}}, None) for bad in BAD_ROOTS],
    *[(None, {"effective_config": {"root": bad}}, None) for bad in BAD_ROOTS],
]


@pytest.mark.parametrize("info, status, root", SOURCE_ROOT_CASES)
def test_a_root_is_known_only_when_it_is_a_valid_one(info: object, status: object, root: str | None) -> None:
    """Review st3rr U5: common.source_root (the overview, the history, live browsing and the selection on the page,
    code-vault-intake and code-vault-live on the host) takes a root only if validate_vault_root does.  An enrolment
    record whose root is not valid is not covered by the last round's either: the page says to join it again."""
    cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_source_root")
    assert cvc.source_root(info, status) == root
