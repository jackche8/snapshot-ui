"""Round 17 tests for monotonic host uptime retention (`age_clock` / `codevault:age_clock`).

Covers:
  - Scenarios 1–3 (B1, B2, B3) via real CLI entry point (`code-vault-snap` + fakezfs + env),
    verifiable directly on baseline commit 58ed57a (must fail there, pass here);
  - Scenario 4: wall-clock rollback never skips sync or snapshots;
  - Section 3 cross-layer test: host rollback -> real `zfs-vault-agent` (loaded via compile+exec,
    no system/__pycache__) -> read-only `snapshot_ui.vault` parse;
  - Scenario 5: normal aging (Day 8 thinning, Day 35 expiry) driven by CODE_VAULT_BOOTTIME,
    reboot downtime excluded;
  - Scenario 6: state file loss rebuilds `age_clock` from max live snapshot `codevault:age_clock`;
  - Scenario 7: missing / invalid / future `codevault:age_clock` snapshots are kept (age=0) & logged;
  - Scenario 8: fixed-seed randomized property test (350 rounds, fast in-process real host logic);
  - Edge cases: unreadable boottime/boot_id (no cleanup, partial + reason, safe recovery),
    same-boot boottime backwards warning, age_clock atomic save failure disables cleanup.
"""

from __future__ import annotations

import datetime
import io
import json
import os
import random
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

import pytest

import fakezfs
from conftest import (
    AGENT_BIN,
    CODE_VAULT_SNAP_BIN,
    FAKEZFS_BIN,
    PROJECT_ROOT,
    SYSTEM_DIR,
    load_script_module,
    read_json,
    read_logger_lines,
    write_json,
)
from test_vault_snap import (
    _build_snap_env,
    make_v2_sync_result,
    run_snap,
    setup_single_snap_env,
)


def _load_agent_compile_exec() -> dict[str, Any]:
    """Load system/zfs-vault-agent via compile+exec so system/__pycache__ is NEVER created."""
    src_path = SYSTEM_DIR / "zfs-vault-agent"
    source = src_path.read_text(encoding="utf-8")
    ns: dict[str, Any] = {"__name__": "zfs_vault_agent_r17", "__file__": str(src_path)}
    exec(compile(source, str(src_path), "exec"), ns)
    return ns


# ---------------------------------------------------------------------------
# Scenarios 1–3: B1, B2, B3 (real CLI entry point + fakezfs + env overrides)
# ---------------------------------------------------------------------------


def test_r17_s1_b1_2126_jump_hold_fail_then_retry_keeps_2026_snapshot(tmp_path: Path) -> None:
    """Scenario 1 (B1 from review-snap14):
    Upgraded state with 2026 snapshot (no clock_baseline); wall clock jumps to 2126 and new
    snapshot's `zfs hold` fails; next round hold retry succeeds -> 2026 history snapshot MUST NOT be deleted!
    """
    p = setup_single_snap_env(tmp_path / "b1_2126_hold_fail", min_interval_minutes=10)
    (p["remote_data"] / "projects" / "app.py").write_text("v1_2026\n", encoding="utf-8")

    t_2026 = 1797150000  # 2026-12-13
    boot0 = 10_000
    r0 = run_snap(p, now_ts=t_2026, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)})
    assert r0.returncode == 0, r0.stderr

    snaps0 = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    assert len(snaps0) == 1
    snap_2026 = snaps0[0]["name"]

    # Simulate pre-R15 upgraded state lacking `clock_baseline` (harmless no-op on R17).
    st0 = read_json(p["host_state"])
    st0.pop("clock_baseline", None)
    write_json(p["host_state"], st0)

    # Round 1: wall jumps +100y (2126), only 10m real uptime, `zfs hold` fails once!
    t_2126 = t_2026 + 100 * 365 * 86400
    z1 = fakezfs.load_state(str(p["zfs_state"]))
    z1["fail_rules"] = [{"cmd": "hold", "target": "vault/sources/desktop", "rc": 1, "once": True, "stderr": "hold fail"}]
    fakezfs.save_state(str(p["zfs_state"]), z1)

    (p["remote_data"] / "projects" / "app.py").write_text("v2_2126_unheld\n", encoding="utf-8")
    r1 = run_snap(p, now_ts=t_2126, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 600)})
    assert r1.returncode != 0  # hold failed -> failed round

    # Round 2: 20m later (still 2126), hold retry succeeds -> cleanup runs -> 2026 snapshot MUST survive!
    (p["remote_data"] / "projects" / "app.py").write_text("v3_2126_retry\n", encoding="utf-8")
    r2 = run_snap(p, now_ts=t_2126 + 1200, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 1800)})
    assert r2.returncode == 0, r2.stderr

    z2 = fakezfs.load_state(str(p["zfs_state"]))
    snaps2 = {s["name"]: s for s in z2["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert snap_2026 in snaps2, f"B1 regression: 2026 snapshot {snap_2026} was wrongly deleted! remaining={list(snaps2)}"
    assert "vault" in snaps2[snap_2026]["holds"]
    assert len(snaps2) == 3
    assert not any(c[0] == "destroy" for c in z2["history"])


def test_r17_s2_b2_reboot_ntp_off_then_2d_jump_keeps_5d_snapshot(tmp_path: Path) -> None:
    """Scenario 2 (B2 from review-snap14):
    Day 0 takes 2 complete snapshots; Day 5 syncs; reboot with NTP=no across 2 rounds;
    20m later NTP=yes and wall clock jumps +2d+2h (total wall age > 7d, real age only ~5d) ->
    Day 0 complete snapshot MUST NOT be deleted!
    """
    p = setup_single_snap_env(tmp_path / "b2_reboot_ntp_jump", min_interval_minutes=10)
    day = 86400
    t0 = 1797150000
    boot0 = 10_000

    # Day 0: two complete snapshots on same day (boot_id B1, NTP=yes)
    (p["remote_data"] / "projects" / "app.py").write_text("d0_a\n", encoding="utf-8")
    assert run_snap(p, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0), "FAKE_NTP_SYNC": "yes"}).returncode == 0
    snap_d0_a = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][0]["name"]

    (p["remote_data"] / "projects" / "app.py").write_text("d0_b\n", encoding="utf-8")
    assert (
        run_snap(
            p,
            now_ts=t0 + 3600,
            extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 3600), "FAKE_NTP_SYNC": "yes"},
        ).returncode
        == 0
    )

    # Day 5 on same boot B1 (NTP=yes)
    t_d5 = t0 + 5 * day + 3600
    b_d5 = boot0 + 5 * day + 3600
    (p["remote_data"] / "projects" / "app.py").write_text("d5\n", encoding="utf-8")
    assert run_snap(p, now_ts=t_d5, extra_env={"CODE_VAULT_BOOTTIME": str(b_d5), "FAKE_NTP_SYNC": "yes"}).returncode == 0

    # Reboot -> new boot_id B2, NTP=no for two rounds (20m apart)
    p["boot_id_file"].write_text("22222222-3333-4444-5555-666666666666\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("rb_1\n", encoding="utf-8")
    assert (
        run_snap(
            p,
            now_ts=t_d5 + 1200,
            extra_env={"CODE_VAULT_BOOTTIME": "1200", "FAKE_NTP_SYNC": "no"},
        ).returncode
        == 0
    )
    (p["remote_data"] / "projects" / "app.py").write_text("rb_2\n", encoding="utf-8")
    assert (
        run_snap(
            p,
            now_ts=t_d5 + 2400,
            extra_env={"CODE_VAULT_BOOTTIME": "2400", "FAKE_NTP_SYNC": "no"},
        ).returncode
        == 0
    )

    # 20m more real uptime, NTP becomes yes, wall clock jumps +2d + 2h (wall age of snap_d0_a = 7d+3h40m > 7d,
    # delta since B1 baseline = 2d+2h40m < 3d cross-reboot threshold on 58ed57a!).
    t_jump = t_d5 + 2 * day + 2 * 3600 + 2400
    (p["remote_data"] / "projects" / "app.py").write_text("rb_jump\n", encoding="utf-8")
    r_j = run_snap(p, now_ts=t_jump, extra_env={"CODE_VAULT_BOOTTIME": "3600", "FAKE_NTP_SYNC": "yes"})
    assert r_j.returncode == 0, r_j.stderr

    z_after = fakezfs.load_state(str(p["zfs_state"]))
    snaps_after = {s["name"]: s for s in z_after["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert snap_d0_a in snaps_after, (
        f"B2 regression: ~5-day-old snapshot {snap_d0_a} was wrongly deleted after reboot+NTP jump! "
        f"remaining={list(snaps_after)}"
    )
    assert "vault" in snaps_after[snap_d0_a]["holds"]
    assert not any(c[0] == "destroy" for c in z_after["history"])


def test_r17_s3_b3_slow_clock_40d_then_corrected_keeps_1h_snapshot(tmp_path: Path) -> None:
    """Scenario 3 (B3 from review-snap14):
    First backup runs with wall clock 40 days slow (NTP=no); 20m later clock is corrected (NTP=yes).
    One hour after the first backup, normal backup runs -> the 1-hour-old first snapshot MUST NOT be deleted!
    """
    p = setup_single_snap_env(tmp_path / "b3_slow_clock_40d", min_interval_minutes=10)
    day = 86400
    t_real = 1797150000
    t_slow = t_real - 40 * day
    boot0 = 10_000

    # Round 0: first backup while wall clock is 40 days slow
    (p["remote_data"] / "projects" / "app.py").write_text("first_slow\n", encoding="utf-8")
    r0 = run_snap(p, now_ts=t_slow, extra_env={"CODE_VAULT_BOOTTIME": str(boot0), "FAKE_NTP_SYNC": "no"})
    assert r0.returncode == 0, r0.stderr
    snap_first = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][0]["name"]

    # Round 1: 20m later, clock corrected to real time (NTP=yes)
    (p["remote_data"] / "projects" / "app.py").write_text("after_fix\n", encoding="utf-8")
    r1 = run_snap(p, now_ts=t_real, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 1200), "FAKE_NTP_SYNC": "yes"})

    # On old version 58ed57a, Round 1 sets prune_hold -> follow documented approve-clock + --no-prune recovery
    # (on R17, prune_hold does not exist and Round 1 already succeeded cleanly with backed_up!).
    st1 = read_json(p["host_state"])
    if st1.get("prune_hold") is not None:
        r_app = run_snap(
            p,
            now_ts=t_real + 1200,
            argv=["approve-clock", "--source", "desktop"],
            extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 2400)},
        )
        assert r_app.returncode == 0, r_app.stderr
        (p["remote_data"] / "projects" / "app.py").write_text("verify_noprune\n", encoding="utf-8")
        r_np = run_snap(
            p,
            now_ts=t_real + 2400,
            argv=["run", "--source", "desktop", "--no-prune"],
            extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 3600), "FAKE_NTP_SYNC": "yes"},
        )
        assert r_np.returncode == 0, r_np.stderr
    else:
        assert r1.returncode == 0, r1.stderr

    # Round 2: ~1 hour after first backup, normal backup runs -> first snapshot MUST survive!
    (p["remote_data"] / "projects" / "app.py").write_text("normal_1h\n", encoding="utf-8")
    r2 = run_snap(p, now_ts=t_real + 3600, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 4800), "FAKE_NTP_SYNC": "yes"})
    assert r2.returncode == 0, r2.stderr

    z_after = fakezfs.load_state(str(p["zfs_state"]))
    snaps_after = {s["name"]: s for s in z_after["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert snap_first in snaps_after, (
        f"B3 regression: 1-hour-old snapshot {snap_first} was wrongly deleted after 40d slow clock fix! "
        f"remaining={list(snaps_after)}"
    )
    assert "vault" in snaps_after[snap_first]["holds"]
    assert not any(c[0] == "destroy" for c in z_after["history"])


# ---------------------------------------------------------------------------
# Scenario 4 & Section 3 Cross-layer Test: Wall-clock rollback
# ---------------------------------------------------------------------------


def test_r17_s4_wall_clock_rollback_continues_sync_and_snapshot(tmp_path: Path) -> None:
    """Scenario 4: Wall clock rolled back before latest snapshot MUST NOT stop sync or snapshots;
    min_interval throttling is governed strictly by monotonic age_clock."""
    p = setup_single_snap_env(tmp_path / "wall_rollback", min_interval_minutes=10)
    (p["remote_data"] / "projects" / "app.py").write_text("v1_future\n", encoding="utf-8")

    t_high = int(datetime.datetime(2026, 12, 20, 12, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    t_low = int(datetime.datetime(2026, 12, 13, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    boot0 = 50_000

    # Round 0 at 2026-12-20
    r0 = run_snap(p, now_ts=t_high, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)})
    assert r0.returncode == 0, r0.stderr
    snaps0 = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    assert len(snaps0) == 1
    s0 = snaps0[0]
    assert s0["properties"]["codevault:age_clock"] == "0"

    # Round 1: wall clock rolls back 7 days BEFORE s0, monotonic boottime advances +20m -> MUST sync & snapshot!
    (p["remote_data"] / "projects" / "app.py").write_text("v2_rolled_back\n", encoding="utf-8")
    r1 = run_snap(p, now_ts=t_low, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 1200)})
    assert r1.returncode == 0, r1.stderr
    snaps1 = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    assert len(snaps1) == 2
    s1 = snaps1[1]
    assert s1["createtxg"] > s0["createtxg"]
    assert s1["creation"] < s0["creation"]
    assert s1["properties"]["codevault:age_clock"] == "1200"
    assert "vault" in s1["holds"]

    # Round 2: only +3m monotonic elapsed (<10m min_interval) even if wall jumps forward -> MUST throttle (0 sync calls)!
    pct_before = [json.loads(l) for l in p["pct_log"].read_text(encoding="utf-8").splitlines() if l.strip()]
    r2 = run_snap(p, now_ts=t_high + 7200, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 1380)})
    assert r2.returncode == 0, r2.stderr
    pct_after = [json.loads(l) for l in p["pct_log"].read_text(encoding="utf-8").splitlines() if l.strip()]
    new_calls = pct_after[len(pct_before) :]
    assert not any(c["subcmd"] == "sync" for c in new_calls), f"throttled round must not invoke sync: {new_calls}"
    assert len(fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]) == 2

    # Round 3: another rollback to t_low - 3600, monotonic +15m since s1 -> MUST sync & create 3rd snapshot!
    (p["remote_data"] / "projects" / "app.py").write_text("v3_rolled_back_again\n", encoding="utf-8")
    r3 = run_snap(p, now_ts=t_low - 3600, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 2100)})
    assert r3.returncode == 0, r3.stderr
    snaps3 = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    assert len(snaps3) == 3
    assert snaps3[2]["properties"]["codevault:age_clock"] == "2100"
    assert all("vault" in s["holds"] for s in snaps3)


def test_r17_cross_layer_rollback_report_agent_and_ui_parse(tmp_path: Path) -> None:
    """Section 3 + R17 Part 3 cross-layer test:
    Real host flow produces schema_version=3 reports ordered by createtxg & host_seq across wall-clock
    rollbacks -> real `zfs-vault-agent` ACCEPTS rolled-back reports (because host_seq increased!) ->
    validated via compile+exec (no system/__pycache__) -> parsed cleanly by read-only `snapshot_ui.vault`!
    """
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    from snapshot_ui import vault as ui_vault

    agent_ns = _load_agent_compile_exec()
    assert not (SYSTEM_DIR / "__pycache__").exists(), "loading agent via compile+exec must not create system/__pycache__"

    p = setup_single_snap_env(tmp_path / "cross_layer_rollback", min_interval_minutes=10)
    t_high = int(datetime.datetime(2026, 12, 20, 12, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    t_low = int(datetime.datetime(2026, 12, 13, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    boot0 = 10_000

    # Round 0 at t_high: snapshot S0 (creation=t_high, complete=True) taken, report delivered (host_seq=0).
    (p["remote_data"] / "projects" / "app.py").write_text("v1_high\n", encoding="utf-8")
    r0 = run_snap(p, now_ts=t_high, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)})
    assert r0.returncode == 0, r0.stderr
    rep0 = read_json(p["report_path"])
    assert rep0["schema_version"] == 3 and rep0["host_seq"] == 0

    # Round 1 at t_low (< t_high!): wall clock rolled back 7 days, S1 has higher createtxg & host_seq=1200 ->
    # real zfs-vault-agent MUST accept directly WITHOUT deleting vault.json!
    (p["remote_data"] / "projects" / "app.py").write_text("v2_low\n", encoding="utf-8")
    r1 = run_snap(p, now_ts=t_low, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 1200)})
    assert r1.returncode == 0, r1.stderr

    rep = read_json(p["report_path"])
    assert rep["schema_version"] == 3 and rep["host_seq"] == 1200
    assert rep["status"] == "backed_up" and rep["ok"] is True
    assert rep["run_id"] != rep0["run_id"]
    assert len(rep["snapshots"]) == 2
    # snapshots[] ordered newest-to-oldest by createtxg: S1 (t_low) first, S0 (t_high) second!
    assert rep["snapshots"][0]["creation"] == "2026-12-13T10:00:00Z"
    assert rep["snapshots"][1]["creation"] == "2026-12-20T12:00:00Z"
    assert rep["last_success"] == "2026-12-13T10:00:00Z"
    assert rep["last_snapshot"] == "2026-12-13T10:00:00Z"
    assert read_json(p["host_state"])["pending_report"] is None

    # Direct compile+exec agent validation passes
    validated, val_err = agent_ns["validate_vault_report"](rep, expected_source="desktop")
    assert val_err is None and validated is not None

    # Read-only snapshot_ui.vault validation & parse pass
    assert ui_vault.invalid(rep, "desktop") is None
    parsed = ui_vault.parse(rep)
    assert parsed["status"] == "backed_up" and parsed["ok"] is True
    assert parsed["snapshot_count"] == 2 and parsed["complete_count"] == 2
    assert parsed["last_success"] == t_low
    assert parsed["last_snapshot"] == t_low

    # Round 2: another rollback to t_low - 600 with host_seq=2400 -> STILL accepted directly by real agent!
    (p["remote_data"] / "projects" / "app.py").write_text("v3_lower\n", encoding="utf-8")
    r2 = run_snap(p, now_ts=t_low - 600, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 2400)})
    assert r2.returncode == 0, r2.stderr
    rep2 = read_json(p["report_path"])
    assert rep2["host_seq"] == 2400 and rep2["status"] == "backed_up"
    assert len(rep2["snapshots"]) == 3
    assert agent_ns["validate_vault_report"](rep2, expected_source="desktop")[1] is None
    assert ui_vault.invalid(rep2, "desktop") is None
    assert ui_vault.parse(rep2)["last_success"] == t_low - 600
    assert not (SYSTEM_DIR / "__pycache__").exists()


# ---------------------------------------------------------------------------
# Scenario 5: Normal aging (Day 8, Day 35) & reboot downtime exclusion
# ---------------------------------------------------------------------------


def test_r17_s5_normal_aging_8d_35d_and_reboot_downtime_excluded(tmp_path: Path) -> None:
    """Scenario 5:
    Advance CODE_VAULT_BOOTTIME through Day 0, reboot (with 20d wall downtime NOT counted!),
    Day 8 (thins Day 0 preferring complete over partial), and Day 35 (prunes >30d snapshots).
    """
    p = setup_single_snap_env(
        tmp_path / "normal_aging",
        vault_dirs=["/data/projects", "/data/backup"],
        min_interval_minutes=10,
    )
    (p["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    (p["remote_data"] / "backup" / "doc.txt").write_text("doc1\n", encoding="utf-8")

    day = 86400
    t0 = 1797150000
    boot0 = 10_000

    # Day 0: morning complete (age=0) + evening partial (age=3600, same monotonic day 0)
    assert run_snap(p, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)}).returncode == 0
    s0_complete = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][0]["name"]

    locked = p["remote_data"] / "backup" / "locked.txt"
    locked.write_text("no\n", encoding="utf-8")
    locked.chmod(0o000)
    try:
        r_part = run_snap(p, now_ts=t0 + 3600, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 3600)})
    finally:
        locked.chmod(0o644)
    assert r_part.returncode != 0
    s0_partial = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][1]["name"]
    locked.unlink()

    # Day 1 (monotonic age = 1d + 1h): complete snapshot
    (p["remote_data"] / "projects" / "app.py").write_text("d1\n", encoding="utf-8")
    assert run_snap(p, now_ts=t0 + day + 3600, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + day + 3600)}).returncode == 0
    s1_day1 = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][2]["name"]
    assert read_json(p["host_state"])["age_clock"]["seconds"] == day + 3600

    # Reboot with 20 DAYS of powered-off wall downtime! New boot_id -> downtime MUST NOT count!
    p["boot_id_file"].write_text("33333333-4444-5555-6666-777777777777\n", encoding="utf-8")
    t_after_down = t0 + 21 * day
    boot_b2_0 = 500
    # First tick right after boot: age_clock stays at day+3600, boot_id & boottime updated; elapsed since s1 is 0 -> throttled
    assert run_snap(p, now_ts=t_after_down, extra_env={"CODE_VAULT_BOOTTIME": str(boot_b2_0)}).returncode == 0
    assert read_json(p["host_state"])["age_clock"]["seconds"] == day + 3600
    # 20m later on boot B2: monotonic age = day + 4800 (< 7d!) -> syncs, takes snapshot, ZERO deletions!
    (p["remote_data"] / "projects" / "app.py").write_text("after_reboot\n", encoding="utf-8")
    assert (
        run_snap(
            p,
            now_ts=t_after_down + 1200,
            extra_env={"CODE_VAULT_BOOTTIME": str(boot_b2_0 + 1200)},
        ).returncode
        == 0
    )
    snaps_post_rb_list = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    snaps_post_rb = {s["name"] for s in snaps_post_rb_list}
    s_post_rb = snaps_post_rb_list[-1]["name"]
    assert {s0_complete, s0_partial, s1_day1}.issubset(snaps_post_rb) and len(snaps_post_rb) == 4

    # Advance boottime on B2 by +7d + 2h -> total monotonic age = 8d + 3h + 20m (> 7d for Day 0 & Day 1!)
    # Day 0 keeps s0_complete and prunes s0_partial; Day 1 (which holds BOTH s1_day1 and s_post_rb because
    # 20d reboot downtime was NOT counted!) keeps the newer complete s_post_rb and prunes s1_day1!
    boot_d8 = boot_b2_0 + 1200 + 7 * day + 7200
    (p["remote_data"] / "projects" / "app.py").write_text("d8\n", encoding="utf-8")
    assert run_snap(p, now_ts=t_after_down + 3600, extra_env={"CODE_VAULT_BOOTTIME": str(boot_d8)}).returncode == 0
    snaps_d8 = {
        s["name"]
        for s in fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    }
    assert s0_complete in snaps_d8 and s0_partial not in snaps_d8
    assert s_post_rb in snaps_d8 and s1_day1 not in snaps_d8
    assert len(snaps_d8) == 3

    # Advance boottime on B2 by +27d more -> total monotonic age = 35d + 3h + 20m (> 30d for Day 0 and Day 1!)
    boot_d35 = boot_d8 + 27 * day
    (p["remote_data"] / "projects" / "app.py").write_text("d35\n", encoding="utf-8")
    assert run_snap(p, now_ts=t_after_down + 7200, extra_env={"CODE_VAULT_BOOTTIME": str(boot_d35)}).returncode == 0
    snaps_d35 = {
        s["name"]
        for s in fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    }
    assert s0_complete not in snaps_d35
    assert s_post_rb not in snaps_d35
    # Day 8 snapshot is only 27d old monotonically (<= 30d!) so it stays, plus the brand-new Day 35 snapshot!
    assert len(snaps_d35) == 2


# ---------------------------------------------------------------------------
# Scenario 6: State file lost -> rebuilds age_clock from live snapshots max
# ---------------------------------------------------------------------------


def test_r17_s6_state_lost_rebuilds_age_clock_from_live_snapshots_max(tmp_path: Path) -> None:
    """Scenario 6:
    When host state file is lost (or age_clock missing), age_clock seeds from
    max(valid codevault:age_clock across live snapshots) so existing snapshots' ages are never overestimated.
    """
    p = setup_single_snap_env(tmp_path / "state_lost", min_interval_minutes=10)
    t0 = 1797150000
    boot0 = 10_000

    for idx, dt_b in enumerate((0, 50_000, 200_000)):
        (p["remote_data"] / "projects" / "app.py").write_text(f"v{idx}\n", encoding="utf-8")
        assert (
            run_snap(
                p,
                now_ts=t0 + dt_b,
                extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + dt_b)},
            ).returncode
            == 0
        )

    assert read_json(p["host_state"])["age_clock"]["seconds"] == 200_000
    live_before = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    assert [s["properties"]["codevault:age_clock"] for s in live_before] == ["0", "50000", "200000"]

    # Case A: Delete entire host state file, then run on a fresh boot with high boottime (999999).
    # age_clock rebuilds from dataset `codevault:age_hw` (200000) BEFORE early consistency check,
    # and report host_seq uses max(age_clock, dataset codevault:report_hw + 1) = 200001 so real agent
    # ACCEPTS the failed report immediately on the very first round after state loss!
    p["host_state"].unlink()
    p["boot_id_file"].write_text("44444444-5555-6666-7777-888888888888\n", encoding="utf-8")
    r_lost = run_snap(p, now_ts=t0 + 300_000, extra_env={"CODE_VAULT_BOOTTIME": "999999"})
    assert r_lost.returncode != 0
    st_rebuilt = read_json(p["host_state"])
    assert st_rebuilt["age_clock"]["seconds"] == 200_000
    assert st_rebuilt["age_clock"]["boot_id"] == "44444444-5555-6666-7777-888888888888"
    assert st_rebuilt["age_clock"]["boottime"] == 999999.0
    assert st_rebuilt["last_report_seq"] == 200_001
    assert st_rebuilt["pending_report"] is None
    rep_lost = read_json(p["report_path"])
    assert rep_lost["status"] == "failed" and rep_lost["host_seq"] == 200_001
    ds_after_loss = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]
    assert ds_after_loss["codevault:age_hw"] == "200000"
    assert ds_after_loss["codevault:report_hw"] == "200001"
    # Zero snapshots deleted!
    assert len(ds_after_loss["snapshots"]) == 3

    # Case B: Restore snapshot map (without age_clock) to verify rebuild + advancement + non-overestimation during cleanup
    p2 = setup_single_snap_env(tmp_path / "age_clock_field_lost", min_interval_minutes=10)
    for idx, dt_b in enumerate((0, 50_000, 200_000)):
        (p2["remote_data"] / "projects" / "app.py").write_text(f"v{idx}\n", encoding="utf-8")
        assert (
            run_snap(
                p2,
                now_ts=t0 + dt_b,
                extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + dt_b)},
            ).returncode
            == 0
        )
    st2 = read_json(p2["host_state"])
    st2.pop("age_clock", None)
    write_json(p2["host_state"], st2)
    # First tick rebuilds age_clock to 200000 (not 0, not 200000 + 800000); second tick +1200s advances to 201200!
    assert run_snap(p2, now_ts=t0 + 250_000, extra_env={"CODE_VAULT_BOOTTIME": "800000"}).returncode == 0
    assert read_json(p2["host_state"])["age_clock"]["seconds"] == 200_000
    (p2["remote_data"] / "projects" / "app.py").write_text("v3\n", encoding="utf-8")
    assert run_snap(p2, now_ts=t0 + 251_200, extra_env={"CODE_VAULT_BOOTTIME": "801200"}).returncode == 0
    assert read_json(p2["host_state"])["age_clock"]["seconds"] == 201_200
    live2 = fakezfs.load_state(str(p2["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    assert len(live2) == 4 and live2[-1]["properties"]["codevault:age_clock"] == "201200"


# ---------------------------------------------------------------------------
# Scenario 7: Missing, invalid, or future `codevault:age_clock` kept & logged
# ---------------------------------------------------------------------------


def test_r17_s7_missing_invalid_or_future_age_clock_never_deleted(tmp_path: Path) -> None:
    """Scenario 7:
    Snapshots with missing, invalid, negative, or > current_seconds `codevault:age_clock`
    are treated as age 0 (NEVER deleted) and logged, while valid expired snapshots are pruned normally.
    Also verifies fakezfs `get` / `set` / `inherit` for `codevault:age_clock`.
    """
    p = setup_single_snap_env(tmp_path / "bad_age_prop", min_interval_minutes=10)
    (p["remote_data"] / "projects" / "app.py").write_text("fresh\n", encoding="utf-8")
    day = 86400
    t0 = 1797150000

    z = fakezfs.load_state(str(p["zfs_state"]))
    recs: dict[str, Any] = {}
    specs = (
        ("code-20261001-100000", 101, "G101", t0 - 45 * day, {"codevault:complete": "1", "codevault:run_id": "r101", "codevault:age_lo": "0", "codevault:age_clock": "0"}),
        ("code-20261002-100000", 102, "G102", t0 - 44 * day, {"codevault:complete": "1", "codevault:run_id": "r102"}),  # missing
        ("code-20261003-100000", 103, "G103", t0 - 43 * day, {"codevault:complete": "1", "codevault:run_id": "r103", "codevault:age_clock": "not-an-int"}),
        ("code-20261004-100000", 104, "G104", t0 - 42 * day, {"codevault:complete": "1", "codevault:run_id": "r104", "codevault:age_clock": "-50"}),
    )
    for sname, txg, guid, cr, props in specs:
        fakezfs.add_snapshot(
            z, "vault/sources/desktop", sname, creation=cr, guid=guid, createtxg=txg, holds={"vault": cr}, properties=props
        )
        rec_item: dict[str, Any] = {
            "name": sname,
            "creation": cr,
            "createtxg": txg,
            "guid": guid,
            "run_id": props["codevault:run_id"],
            "complete": True,
            "held": True,
        }
        if "codevault:age_lo" in props:
            # A record that carries age_lo is a new-format record: age_clock and stamp_pending are mandatory.
            rec_item["age_lo"] = int(props["codevault:age_lo"])
            rec_item["age_clock"] = int(props["codevault:age_clock"])
            rec_item["stamp_pending"] = False
        recs[sname] = rec_item
    fakezfs.save_state(str(p["zfs_state"]), z)

    # Verify fakezfs `get`, `set`, `inherit` on codevault:age_clock
    z_env = {"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(p["zfs_state"])}
    g_ok = subprocess.run(
        [FAKEZFS_BIN, "get", "-H", "-p", "-o", "value", "codevault:age_clock", "vault/sources/desktop@code-20261001-100000"],
        env=z_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False,
    )
    assert g_ok.returncode == 0 and g_ok.stdout.strip() == "0"
    g_miss = subprocess.run(
        [FAKEZFS_BIN, "get", "-H", "-p", "-o", "value", "codevault:age_clock", "vault/sources/desktop@code-20261002-100000"],
        env=z_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False,
    )
    assert g_miss.returncode == 0 and g_miss.stdout.strip() == "-"

    write_json(
        p["host_state"],
        {
            "snapshots": recs,
            "last_snapshot_creation": t0 - 42 * day,
            "last_snapshot_age_clock": 0,
            "age_clock": {
                "seconds": 40 * day,
                "boot_id": "11111111-2222-3333-4444-555555555555",
                "boottime": (t0 - 1700000000) - 1800,
            },
        },
    )

    r = run_snap(p, now_ts=t0)
    assert r.returncode == 0, r.stderr

    rem = {s["name"] for s in fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]}
    # Valid 40d-old snapshot pruned; ALL missing/invalid/negative snapshots KEPT!
    assert "code-20261001-100000" not in rem
    assert "code-20261002-100000" in rem
    assert "code-20261003-100000" in rem
    assert "code-20261004-100000" in rem

    logs = read_logger_lines(p["snap_log"])
    joined = "\n".join(" ".join(entry) for entry in logs)
    for kept_bad in ("code-20261002-100000", "code-20261003-100000", "code-20261004-100000"):
        assert kept_bad in joined and "age as 0" in joined

    # Unit check: future age_clock (> current_age_seconds) is ALSO treated as age 0 (kept & logged)
    snap_mod = load_script_module(Path(CODE_VAULT_SNAP_BIN), "snap_r17_s7_unit")
    unit_log = tmp_path / "unit_logger.jsonl"
    os.environ["FAKELOGGER_LOG"] = str(unit_log)
    from conftest import FAKELOGGER_BIN

    ordered = [
        {"name": "s_old_valid", "createtxg": 1, "creation": 1000, "complete": True, "age_lo": 0, "age_clock": 0},
        {"name": "s_missing_lo", "createtxg": 2, "creation": 1000, "complete": True, "age_lo": None, "age_clock": 0},
        {"name": "s_future", "createtxg": 3, "creation": 1001, "complete": True, "age_lo": 0, "age_clock": 99999999},
        {"name": "s_missing", "createtxg": 4, "creation": 1002, "complete": True, "age_lo": 0, "age_clock": None},
        {"name": "s_newest", "createtxg": 5, "creation": 1003, "complete": True, "age_lo": 40 * day, "age_clock": 40 * day},
    ]
    keep = snap_mod.select_snapshots_to_keep(ordered, 40 * day, 7, 30, logger_bin=FAKELOGGER_BIN)
    assert "s_old_valid" not in keep
    assert {"s_missing_lo", "s_future", "s_missing", "s_newest"}.issubset(keep)
    unit_joined = "\n".join(" ".join(entry) for entry in read_logger_lines(unit_log))
    assert "s_future" in unit_joined and "s_missing" in unit_joined and "s_missing_lo" in unit_joined


# ---------------------------------------------------------------------------
# Edge cases: unreadable boottime/boot_id, boottime backwards, write failure
# ---------------------------------------------------------------------------


def test_r17_edge_cases_unreadable_clock_boottime_backwards_and_save_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify Section 1 edge cases:
    1) Unreadable boottime or boot_id: sync & snapshot still run (not throttled), NO cleanup,
       report is partial with clear reason; recovery on same boot does NOT overestimate age of snapshot taken while unreadable.
    2) Same boot_id with boottime backwards: seconds does NOT increase, logger warns.
    3) Atomic age_clock write failure at round start: NO cleanup in this round.
    """
    day = 86400
    t0 = 1797150000
    boot0 = 50_000

    # 1) Unreadable boottime -> sync & snap still run (NOT throttled!), NO cleanup, partial + reason, safe recovery!
    p1 = setup_single_snap_env(tmp_path / "unreadable_boot", min_interval_minutes=10)
    (p1["remote_data"] / "projects" / "app.py").write_text("v0\n", encoding="utf-8")
    assert run_snap(p1, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)}).returncode == 0
    s0 = fakezfs.load_state(str(p1["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][0]["name"]

    # Wait 2 days in reality, boottime is unreadable -> sync & snap S1 succeed (stamp_pending=True),
    # report=failed with reason, 0 destroys! With last_report_seq, host_seq=1 accepted directly!
    (p1["remote_data"] / "projects" / "app.py").write_text("v1_unreadable\n", encoding="utf-8")
    r_unr = run_snap(p1, now_ts=t0 + 2 * day, extra_env={"CODE_VAULT_BOOTTIME": "not_a_float"})
    assert r_unr.returncode != 0
    snaps_u = fakezfs.load_state(str(p1["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    assert len(snaps_u) == 2
    s1_unr = snaps_u[1]["name"]
    rep_u = read_json(p1["report_path"])
    assert rep_u["status"] == "failed" and rep_u["ok"] is False and rep_u["host_seq"] == 1
    assert any("单调时钟" in e and "不清理" in e for e in rep_u["errors"]), rep_u["errors"]
    assert read_json(p1["host_state"])["pending_report"] is None
    assert read_json(p1["host_state"])["snapshots"][s1_unr]["stamp_pending"] is True

    # Also test missing boot_id file -> sync & snap still run (backup never stops!), NO cleanup, host_seq=2 accepted!
    (p1["remote_data"] / "projects" / "app.py").write_text("v2_nobid\n", encoding="utf-8")
    r_nobid = run_snap(
        p1,
        now_ts=t0 + 2 * day + 1800,
        extra_env={
            "CODE_VAULT_BOOTTIME": str(boot0 + 2 * day + 1800),
            "CODE_VAULT_BOOT_ID_PATH": str(tmp_path / "nonexistent_boot_id"),
        },
    )
    assert r_nobid.returncode != 0
    assert len(fakezfs.load_state(str(p1["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]) == 3
    rep_nb = read_json(p1["report_path"])
    assert rep_nb["status"] == "failed" and rep_nb["host_seq"] == 2 and any("不清理" in e for e in rep_nb["errors"])
    assert read_json(p1["host_state"])["pending_report"] is None

    # Fresh source with unreadable boottime on its very first run delivers failed directly to vault.json!
    p1_fresh = setup_single_snap_env(tmp_path / "unreadable_boot_first", min_interval_minutes=10)
    (p1_fresh["remote_data"] / "projects" / "app.py").write_text("v0_unr\n", encoding="utf-8")
    assert run_snap(p1_fresh, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": "not_a_float"}).returncode != 0
    rep_f = read_json(p1_fresh["report_path"])
    assert rep_f["status"] == "failed" and rep_f["ok"] is False and any("不清理" in e for e in rep_f["errors"])

    # Now Day 7 + 1h on the SAME boot_id, boottime readable again!
    # Because anchor was cleared on unreadable rounds, S1 (only 5d old!) MUST NOT have its age overestimated to 7d+1h!
    # First tick re-anchors boottime & completes pending age_clock stamps (elapsed=0 -> throttled); second tick +1200s syncs & succeeds!
    (p1["remote_data"] / "projects" / "app.py").write_text("v3_recovered\n", encoding="utf-8")
    assert run_snap(p1, now_ts=t0 + 7 * day + 3600, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 7 * day + 3600)}).returncode == 0
    assert read_json(p1["host_state"])["snapshots"][s1_unr]["stamp_pending"] is False
    r_rec = run_snap(p1, now_ts=t0 + 7 * day + 4800, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 7 * day + 4800)})
    assert r_rec.returncode == 0, r_rec.stderr
    rem_rec = {s["name"] for s in fakezfs.load_state(str(p1["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert {s0, s1_unr}.issubset(rem_rec), "snapshot taken during unreadable boottime must never be overestimated & pruned!"
    assert read_json(p1["report_path"])["status"] == "backed_up"

    # 2) Same boot_id, boottime goes backwards -> seconds unchanged, logger warning emitted!
    p2 = setup_single_snap_env(tmp_path / "boottime_backwards", min_interval_minutes=10)
    (p2["remote_data"] / "projects" / "app.py").write_text("b0\n", encoding="utf-8")
    assert run_snap(p2, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": "50000"}).returncode == 0
    (p2["remote_data"] / "projects" / "app.py").write_text("b1\n", encoding="utf-8")
    assert run_snap(p2, now_ts=t0 + 1800, extra_env={"CODE_VAULT_BOOTTIME": "51800"}).returncode == 0
    assert read_json(p2["host_state"])["age_clock"]["seconds"] == 1800

    assert run_snap(p2, now_ts=t0 + 3600, extra_env={"CODE_VAULT_BOOTTIME": "49000"}).returncode == 0
    assert read_json(p2["host_state"])["age_clock"]["seconds"] == 1800
    logs2 = "\n".join(" ".join(entry) for entry in read_logger_lines(p2["snap_log"]))
    assert "moved backwards" in logs2.lower(), logs2

    # 3) Atomic write failure when persisting age_clock at round start -> NO cleanup this round!
    p3 = setup_single_snap_env(tmp_path / "save_fail", min_interval_minutes=10)
    (p3["remote_data"] / "projects" / "app.py").write_text("sf\n", encoding="utf-8")
    z3 = fakezfs.load_state(str(p3["zfs_state"]))
    fakezfs.add_snapshot(
        z3,
        "vault/sources/desktop",
        "code-20261001-100000",
        creation=t0 - 40 * day,
        guid="GSF1",
        createtxg=101,
        holds={"vault": t0 - 40 * day},
        properties={"codevault:complete": "1", "codevault:run_id": "rsf1", "codevault:age_lo": "0", "codevault:age_clock": "0"},
    )
    fakezfs.save_state(str(p3["zfs_state"]), z3)
    write_json(
        p3["host_state"],
        {
            "snapshots": {
                "code-20261001-100000": {
                    "name": "code-20261001-100000",
                    "creation": t0 - 40 * day,
                    "createtxg": 101,
                    "guid": "GSF1",
                    "run_id": "rsf1",
                    "complete": True,
                    "age_lo": 0,
                    "age_clock": 0,
                    "stamp_pending": False,
                    "held": True,
                }
            },
            "last_snapshot_age_clock": 0,
            "age_clock": {
                "seconds": 40 * day,
                "boot_id": "11111111-2222-3333-4444-555555555555",
                "boottime": (t0 - 1700000000) - 1800,
            },
        },
    )
    env3 = _build_snap_env(p3, t0)
    with monkeypatch.context() as mp:
        for k, v in env3.items():
            mp.setenv(k, v)
        snap_mod = load_script_module(Path(CODE_VAULT_SNAP_BIN), "snap_r17_savefail")
        orig_save = snap_mod.save_host_state
        calls = {"n": 0}

        def _fail_first_save(sp: str, st: dict[str, Any]) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("injected ENOSPC on age_clock save")
            orig_save(sp, st)

        mp.setattr(snap_mod, "save_host_state", _fail_first_save)
        rc3 = snap_mod.main([])
        capsys.readouterr()

    assert rc3 != 0
    z3_after = fakezfs.load_state(str(p3["zfs_state"]))
    assert not any(c[0] == "destroy" for c in z3_after["history"])
    assert len(z3_after["datasets"]["vault/sources/desktop"]["snapshots"]) == 2
    rep3 = read_json(p3["report_path"])
    assert rep3["status"] == "partial" and any("写盘失败" in e for e in rep3["errors"])


# ---------------------------------------------------------------------------
# Scenario 8: Fixed-seed randomized property test (350 rounds, fast seconds)
# ---------------------------------------------------------------------------


def test_r17_s8_randomized_property_350_rounds_invariants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario 8: Fixed-seed randomized property test (350 rounds, completes in ~1-2s).

    Drives REAL `code-vault-snap._process_one_source` with in-process fakezfs & agent validation under random
    combinations of:
      - wall-clock jumps (±100y, ±40d, ±3d, small jitter, rollback before latest snap),
      - reboots with arbitrary downtime,
      - NTP status (yes/no/error),
      - zfs hold failures,
      - partial vs complete syncs,
      - occasional unreadable boottime/boot_id (whole round, or one single boot_id read right before
        or right after `zfs snapshot`),
      - power loss right after `stamp_pending=True` reached the disk, followed by a reboot.
    Invariants checked on EVERY round:
      1) Every deleted snapshot had true cumulative uptime > 7 * 86400;
      2) For every monotonic day D with any snapshot whose true uptime age <= 30 * 86400,
         at least one snapshot from day D survives;
      3) At least 1 snapshot always survives after creation; at most 6 deleted per round;
      4) `age_clock.seconds` is non-decreasing and never exceeds true cumulative uptime.
      5) A stamped snapshot whose real day (counter that never loses time within a boot) differs from
         its stamped day is flagged `codevault:day_uncertain=1` or visibly straddles a day boundary;
         the flag is never cleared and always matches host state.
    """

    class _PowerLoss(BaseException):
        """Simulated power cut (not an `Exception`, so the per-source handler cannot swallow it)."""

    rng = random.Random(20261213)
    day = 86400

    override_dir = os.environ.get("TEST_SYSTEM_DIR_OVERRIDE")
    snap_path = Path(override_dir) / "code-vault-snap" if override_dir else Path(CODE_VAULT_SNAP_BIN)
    snap_mod = load_script_module(snap_path, "snap_r17_prop")
    agent_ns = _load_agent_compile_exec()

    # In-memory fakezfs state (real fakezfs handlers, zero subprocess fork overhead!)
    mp_dir = tmp_path / "mirror" / "desktop"
    mp_dir.mkdir(parents=True)
    mp_dir.chmod(0o700)
    host_state_dir = tmp_path / "host_state"
    host_state_dir.mkdir(mode=0o700)
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    boot_id_file = tmp_path / "boot_id"
    boot_idx = 0
    boot_id_file.write_text(f"boot-{boot_idx:04d}\n", encoding="utf-8")

    zfs_state: dict[str, Any] = {
        "pools": {"vault": {"capacity": 20}},
        "datasets": {},
        "next_guid": 1000000000000000001,
        "next_txg": 100,
        "fail_rules": [],
        "history": [],
    }
    fakezfs.add_dataset(zfs_state, "vault", mountpoint="none", mounted="no", canmount="off")
    fakezfs.add_dataset(
        zfs_state,
        "vault/sources",
        mountpoint="none",
        mounted="no",
        canmount="off",
        used=1024 * 1024,
        quota=180 * 1024**3,
    )
    fakezfs.add_dataset(
        zfs_state,
        "vault/sources/desktop",
        mountpoint=str(mp_dir),
        mounted="yes",
        used=1024 * 1024,
        quota=100 * 1024**3,
    )

    sim = {
        "wall": 1797150000.0,
        "boottime": 10_000.0,
        "boottime_err": False,
        "boot_id_err": False,
        "post_sync_clock_err": False,
        "anchor_sec": 0.0,
        "anchor_bt": 10_000.0,
        "anchor_known": False,
        "true_uptime": 0.0,
        "partial": False,
        "ntp_state": "yes",
        "reports_validated": 0,
        "snap_truth_counter": {},
        "snap_truth_uptime": {},
        "snap_truth_ideal": {},
        # "Ideal" counter: follows every anchor the host persists, but keeps counting real uptime
        # when the host loses its anchor (unreadable clock) instead of freezing like the host does.
        "ideal_sec": 0.0,
        "ideal_bt": 10_000.0,
        "boot_id_fail_calls": (),
        "boot_id_calls": 0,
        "power_loss": False,
        "names_before": set(),
        "power_losses": 0,
        "single_read_failures": 0,
        "total_sync_time": 0,
        "total_io_latency": 0,
        "probe_fast_round": False,
    }

    def _current_sim_counter() -> float:
        if sim["anchor_known"] and not sim["boottime_err"] and not sim["boot_id_err"]:
            return sim["anchor_sec"] + max(0.0, sim["boottime"] - sim["anchor_bt"])
        return sim["anchor_sec"]

    def _ideal_counter() -> float:
        return sim["ideal_sec"] + max(0.0, sim["boottime"] - sim["ideal_bt"])

    def _advance_intra(dt: int) -> None:
        if dt <= 0:
            return
        sim["boottime"] += dt
        sim["wall"] += dt
        sim["true_uptime"] += dt

    zfs_handlers = {
        "list": fakezfs._cmd_list,
        "get": fakezfs._cmd_get,
        "set": fakezfs._cmd_set,
        "inherit": fakezfs._cmd_inherit,
        "snapshot": fakezfs._cmd_snapshot,
        "hold": fakezfs._cmd_hold,
        "holds": fakezfs._cmd_holds,
        "release": fakezfs._cmd_release,
        "destroy": fakezfs._cmd_destroy,
        "rename": fakezfs._cmd_rename,
    }

    def _inproc_run_bounded(cmd: list[str], **_kwargs: Any) -> tuple[int, bytes, bytes, str | None]:
        exe = cmd[0]
        args = cmd[1:]
        if exe == "INPROC_ZFS":
            sub = args[0]
            rest = args[1:]
            # Inject realistic random latency on dataset property / list / snapshot ZFS operations!
            if not sim["probe_fast_round"] and sub in ("set", "get", "list"):
                dt_op = rng.choice([0, 0, 1, 5, 15, 27])
                _advance_intra(dt_op)
                sim["total_io_latency"] += dt_op
            injected = fakezfs._check_fail_rule(zfs_state, sub, rest)
            if injected is not None:
                rc_f, msg_f = injected
                return rc_f, b"", (msg_f + "\n").encode("utf-8"), None
            out_s, err_s = io.StringIO(), io.StringIO()
            os.environ["CODE_VAULT_NOW"] = str(int(sim["wall"]))
            with redirect_stdout(out_s), redirect_stderr(err_s):
                rc_z = zfs_handlers[sub](zfs_state, rest)
            if sub == "snapshot" and rc_z == 0:
                dt_snap = 0 if sim["probe_fast_round"] else rng.choice([0, 1, 2, 10, 30, 59])
                _advance_intra(dt_snap)
                sim["total_io_latency"] += dt_snap
                target_full = [a for a in rest if "@" in a][-1]
                sname_t = target_full.split("@", 1)[1]
                sim["snap_truth_counter"][sname_t] = _current_sim_counter()
                sim["snap_truth_uptime"][sname_t] = sim["true_uptime"]
                sim["snap_truth_ideal"][sname_t] = _ideal_counter()
            return rc_z, out_s.getvalue().encode("utf-8"), err_s.getvalue().encode("utf-8"), None
        if exe == "INPROC_ZPOOL":
            return 0, b"20\n", b"", None
        if exe == "INPROC_FINDMNT":
            return 0, b"vault/sources/desktop zfs\n", b"", None
        raise AssertionError(f"unexpected subprocess command in property test: {cmd}")

    orig_save_state = snap_mod.save_host_state

    def _inproc_save_state(sp: str, st: dict[str, Any]) -> None:
        orig_save_state(sp, st)
        # Inject random fsync latency (up to 90s!) into state writes!
        if not sim["probe_fast_round"]:
            dt_fsync = rng.choice([0, 0, 0, 2, 15, 45, 90])
            _advance_intra(dt_fsync)
            sim["total_io_latency"] += dt_fsync

    def _inproc_sync(*, pct_bin: str, cfg: dict[str, Any], src_cfg: dict[str, Any], run_id: str) -> tuple[dict[str, Any] | None, str | None, str | None]:
        # R17-1: Advance real intra-round sync duration (0s .. 720s) while rsync runs!
        dt_sync = 0 if sim["probe_fast_round"] else rng.choice([0, 5, 30, 120, 230, 480, 720])
        _advance_intra(dt_sync)
        sim["total_sync_time"] += dt_sync
        if sim["post_sync_clock_err"]:
            sim["boottime_err"] = True
            sim["anchor_known"] = False
        (mp_dir / ".code-vault-run").write_text(f"{run_id}\n", encoding="utf-8")
        if sim["partial"]:
            eff = {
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
            dirs = {
                "/data/projects": {"files": 10, "deleted_files": 0, "files_transferred": 1, "bytes_transferred": 10, "bytes_received": 10, "rsync_rc": 0},
                "/data/backup": {"files": 5, "deleted_files": 0, "files_transferred": 0, "bytes_transferred": 0, "bytes_received": 0, "rsync_rc": 23, "error": "rc=23"},
            }
            res = make_v2_sync_result(run_id, outcome="partial", dirs_override=dirs, eff_override=eff, errors=["rc=23"], now_ts=int(sim["wall"]))
        else:
            res = make_v2_sync_result(run_id, outcome="synced", now_ts=int(sim["wall"]))
        return res, None, None

    def _inproc_send_report(*, pct_bin: str, cfg: dict[str, Any], src_cfg: dict[str, Any], run_id: str, payload_bytes: bytes) -> str | None:
        rep_obj = json.loads(payload_bytes.decode("utf-8"))
        _v, err = agent_ns["validate_vault_report"](rep_obj, expected_source="desktop")
        assert err is None, f"invalid report emitted during property test: {err}\n{rep_obj}"
        sim["reports_validated"] += 1
        return None

    host_uid = os.getuid() if os.getuid() > 0 else 101001
    cfg = {
        "ctid": 120,
        "container_cgroup_prefix": "/lxc/120",
        "container_sync_bin": "/usr/local/bin/code-vault-sync",
        "sync_timeout_seconds": 60,
        "report_timeout_seconds": 30,
        "parent_dataset": "vault/sources",
        "thinpool": "pve/data",
        "thinpool_stop_percent": 90.0,
        "pool_stop_percent": 95.0,
        "quota_stop_percent": 95.0,
        "keep_all_days": 7,
        "keep_daily_days_floor": 30,
        "min_interval_minutes": 10,
        "host_state_dir": str(host_state_dir),
        "sources": {
            "desktop": {
                "name": "desktop",
                "dataset": "vault/sources/desktop",
                "mountpoint": str(mp_dir),
                "container_user": "vs-desktop",
                "host_uid": host_uid,
                "container_mp": "mp0",
                "quota_stop_percent": 95.0,
            }
        },
    }
    lxc_mounts = {"mp0": (str(mp_dir), "/mirror/desktop")}
    allowed_uid_ranges = [(host_uid, host_uid + 100)]
    host_passwd_uids: set[int] = set()

    # Ground-truth ledger for every snapshot ever created: name -> metadata
    truth: dict[str, dict[str, Any]] = {}
    used_wall_secs: set[int] = set()
    prev_age_seconds = 0.0
    total_created = 0
    total_deleted = 0

    orig_advance = snap_mod.advance_age_clock

    def _tracked_advance(**kw: Any) -> Any:
        if sim["power_loss"] and set(kw["state"].get("snapshots", {})) - sim["names_before"]:
            # The new snapshot's record (stamp_pending=True) is on disk; cut power before the
            # post-creation reading is taken.
            raise _PowerLoss()
        res = orig_advance(**kw)
        st_ac = kw["state"].get("age_clock")
        if isinstance(st_ac, dict) and st_ac.get("boot_id") is not None and st_ac.get("boottime") is not None:
            sim["anchor_sec"] = float(st_ac["seconds"])
            sim["anchor_bt"] = float(st_ac["boottime"])
            sim["anchor_known"] = True
            sim["ideal_sec"] = sim["anchor_sec"]
            sim["ideal_bt"] = sim["anchor_bt"]
        else:
            if isinstance(st_ac, dict) and isinstance(st_ac.get("seconds"), (int, float)):
                sim["anchor_sec"] = float(st_ac["seconds"])
            sim["anchor_known"] = False
        return res

    orig_read_boot_id = snap_mod.read_host_boot_id

    def _flaky_read_boot_id(path: str) -> tuple[str | None, str | None]:
        sim["boot_id_calls"] += 1
        if sim["boot_id_calls"] in sim["boot_id_fail_calls"]:
            return None, "injected single boot_id read failure"
        return orig_read_boot_id(path)

    def _reboot(new_boottime: float) -> None:
        nonlocal boot_idx
        boot_idx += 1
        boot_id_file.write_text(f"boot-{boot_idx:04d}\n", encoding="utf-8")
        sim["ideal_sec"] = _ideal_counter()
        sim["ideal_bt"] = new_boottime
        sim["boottime"] = new_boottime
        sim["anchor_known"] = False

    flagged_seen: set[str] = set()

    with monkeypatch.context() as mp:
        # _inproc_run_bounded sets this variable for the in-process fake zfs; registering it here makes
        # the context put it back, so the simulated year-2129 clock does not leak into later tests.
        mp.setenv("CODE_VAULT_NOW", str(int(sim["wall"])))
        mp.setattr(snap_mod, "read_host_boot_id", _flaky_read_boot_id)
        mp.setattr(snap_mod.cvc, "run_bounded", _inproc_run_bounded)
        mp.setattr(snap_mod.cvc, "log_msg", lambda *_a, **_k: None)
        mp.setattr(snap_mod.cvc, "get_now", lambda: sim["wall"])
        mp.setattr(
            snap_mod,
            "get_host_boottime",
            lambda: (None, "injected boottime err") if sim["boottime_err"] else (sim["boottime"], None),
        )
        mp.setattr(snap_mod, "save_host_state", _inproc_save_state)
        mp.setattr(snap_mod, "advance_age_clock", _tracked_advance)
        mp.setattr(snap_mod, "run_container_sync", _inproc_sync)
        mp.setattr(snap_mod, "send_report_via_container", _inproc_send_report)

        for step in range(350):
            # 1) Advance real uptime (5 min .. 14 hours), with 25% boundary-probing near 7d / 30d
            #    or day boundaries so A / A2 / B timing hazards are actively hammered!
            dt_up = rng.choice([300, 600, 900, 1800, 3600, 14400, 28800, 50400])
            live_cur = zfs_state["datasets"]["vault/sources/desktop"]["snapshots"]
            sim["probe_fast_round"] = False
            aimed_at_day_edge = False
            if live_cur and rng.random() < 0.25:
                probe_candidates: list[int] = []
                for s_item in live_cur:
                    t_item = truth.get(s_item["name"])
                    if t_item is None:
                        continue
                    for span in (7 * day, 30 * day):
                        target_u = t_item["true_counter"] + span - rng.randint(1, 200)
                        delta_need = int(target_u - _current_sim_counter())
                        if 600 <= delta_need <= 50400:
                            probe_candidates.append(delta_need)
                if probe_candidates:
                    dt_up = rng.choice(probe_candidates)
                    sim["probe_fast_round"] = True
            elif rng.random() < 0.10:
                # Aim right before a monotonic day boundary so intra-round latency straddles it!
                cur_c = _current_sim_counter()
                next_day_edge = (int(cur_c // day) + 1) * day
                delta_edge = int(next_day_edge - cur_c) - rng.randint(1, 40)
                if 600 <= delta_edge <= 50400:
                    dt_up = delta_edge
                    aimed_at_day_edge = True

            sim["true_uptime"] += dt_up
            # 2) Optional reboot (10% chance): downtime & pre-shutdown tail do NOT add to sim_counter!
            rebooted = (not sim["probe_fast_round"]) and (rng.random() < 0.10)
            sim["boottime_err"] = (not sim["probe_fast_round"]) and (rng.random() < 0.04)
            sim["boot_id_err"] = (not sim["probe_fast_round"]) and (rng.random() < 0.04)
            sim["post_sync_clock_err"] = (
                (not sim["probe_fast_round"])
                and (not sim["boottime_err"])
                and (not sim["boot_id_err"])
                and (rng.random() < 0.04)
            )

            if rebooted:
                sim["boottime"] += dt_up  # uptime before the shutdown: real, but never counted by the host
                _reboot(float(rng.randint(10, 5000)))
                downtime_wall = rng.randint(60, 20 * day)
                sim["wall"] += dt_up + downtime_wall
            else:
                sim["boottime"] += dt_up
                sim["wall"] += dt_up
                if sim["boottime_err"] or sim["boot_id_err"]:
                    sim["anchor_known"] = False

            # 3) Wall-clock chaos (40% chance): ±100y, ±40d, ±3d, small jitter, or rollback!
            if rng.random() < 0.40:
                jump = rng.choice(
                    [
                        100 * 365 * day,
                        -100 * 365 * day,
                        40 * day,
                        -40 * day,
                        3 * day,
                        -3 * day,
                        rng.randint(-7200, 7200),
                    ]
                )
                cand_wall = sim["wall"] + jump
                # Keep wall within valid datetime / ZFS epoch range [2001, 2199]
                if 980_000_000 < cand_wall < 7_200_000_000:
                    sim["wall"] = cand_wall

            # Avoid exact-second snapshot name collision
            while int(sim["wall"]) in used_wall_secs:
                sim["wall"] += 1.0
            used_wall_secs.add(int(sim["wall"]))

            # 4) Random NTP status (advisory/ignored), partial sync, hold failure, stamp failure
            sim["ntp_state"] = rng.choice(["yes", "no", "error"])
            os.environ["FAKE_NTP_SYNC"] = sim["ntp_state"]
            sim["partial"] = rng.random() < 0.20
            r_fault = rng.random()
            if (not sim["probe_fast_round"]) and r_fault < 0.08:
                zfs_state["fail_rules"] = [{"cmd": "hold", "target": "vault/sources/desktop", "rc": 1, "once": True}]
            elif (not sim["probe_fast_round"]) and r_fault < 0.14:
                zfs_state["fail_rules"] = [{"cmd": "set", "target": "codevault:age_clock", "rc": 1, "once": True}]
            else:
                zfs_state["fail_rules"] = []

            # 5) A1 faults (more likely when the round sits right before a day boundary): power loss
            #    right after the pending record is saved, or ONE failing boot_id read (2 = right
            #    before `zfs snapshot`, 3 = right after it).
            r_a1 = rng.random() / (5.0 if aimed_at_day_edge else 1.0)
            sim["power_loss"] = False
            sim["boot_id_fail_calls"] = ()
            sim["boot_id_calls"] = 0
            if sim["probe_fast_round"] or sim["boot_id_err"] or sim["boottime_err"]:
                pass
            elif r_a1 < 0.05:
                sim["power_loss"] = True
            elif r_a1 < 0.08:
                sim["boot_id_fail_calls"] = (2,)
            elif r_a1 < 0.11:
                sim["boot_id_fail_calls"] = (3,)

            before_snaps = {s["name"]: dict(s) for s in zfs_state["datasets"]["vault/sources/desktop"]["snapshots"]}
            sim["names_before"] = set(before_snaps)

            power_lost = False
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                try:
                    snap_mod._process_one_source(
                        cfg=cfg,
                        src_cfg=cfg["sources"]["desktop"],
                        all_source_cfgs=cfg["sources"],
                        lxc_mounts=lxc_mounts,
                        allowed_uid_ranges=allowed_uid_ranges,
                        host_passwd_uids=host_passwd_uids,
                        global_errors=[],
                        pct_bin="INPROC_PCT",
                        zfs_bin="INPROC_ZFS",
                        zpool_bin="INPROC_ZPOOL",
                        findmnt_bin="INPROC_FINDMNT",
                        logger_bin="INPROC_LOGGER",
                        proc_root=str(proc_root),
                        boot_id_path=str(tmp_path / "missing_bid") if sim["boot_id_err"] else str(boot_id_file),
                        no_prune=False,
                    )
                except _PowerLoss:
                    power_lost = True
            if power_lost:
                sim["power_losses"] += 1
                _reboot(float(rng.randint(10, 5000)))
                sim["wall"] += rng.randint(60, 3 * day)
            elif sim["boot_id_fail_calls"] and sim["boot_id_calls"] >= sim["boot_id_fail_calls"][0]:
                sim["single_read_failures"] += 1

            after_list = zfs_state["datasets"]["vault/sources/desktop"]["snapshots"]
            after_snaps = {s["name"]: dict(s) for s in after_list}

            cur_sim_c = _current_sim_counter()
            # Record newly created snapshots strictly from TRUE simulated counter at snapshot completion!
            created_names = set(after_snaps) - set(before_snaps)
            for cname in created_names:
                c_obj = after_snaps[cname]
                tc = sim["snap_truth_counter"].get(cname, cur_sim_c)
                tu = sim["snap_truth_uptime"].get(cname, sim["true_uptime"])
                truth[cname] = {
                    "true_counter": tc,
                    "true_uptime": tu,
                    "true_day": int(sim["snap_truth_ideal"].get(cname, tc) // day),
                    "complete": c_obj["properties"]["codevault:complete"] == "1",
                }
                if "codevault:age_lo" in c_obj["properties"] and "codevault:age_clock" in c_obj["properties"]:
                    lo_p = int(c_obj["properties"]["codevault:age_lo"])
                    hi_p = int(c_obj["properties"]["codevault:age_clock"])
                    assert lo_p <= tc + 1e-6 and tc <= hi_p + 1e-6, (
                        f"step {step}: creation time {tc} outside [age_lo={lo_p}, age_clock={hi_p}]!"
                    )
                total_created += 1

            # Inspect deletions in this round
            deleted_names = set(before_snaps) - set(after_snaps)
            assert len(deleted_names) <= snap_mod.MAX_PRUNE_PER_RUN, f"step {step}: deleted > 6 snaps"
            total_deleted += len(deleted_names)

            # INVARIANT 1: Every deleted snapshot MUST have true age > 7 days!
            for dname in deleted_names:
                true_age = cur_sim_c - truth[dname]["true_counter"]
                assert true_age > 7 * day, (
                    f"step {step}: VIOLATION — deleted snapshot {dname} with true age {true_age}s <= 7d!"
                )
                assert (sim["true_uptime"] - truth[dname]["true_uptime"]) > 7 * day

            # INVARIANT 2: For every TRUE monotonic day D (computed from true creation counter, NOT property!)
            # with any snapshot whose true age <= 30 days, at least 1 snapshot from TRUE day D MUST survive!
            days_within_30d_before = {
                truth[n]["true_day"]
                for n in before_snaps
                if (cur_sim_c - truth[n]["true_counter"]) <= 30 * day
            }
            surviving_true_days = {truth[n]["true_day"] for n in after_snaps}
            for req_day in days_within_30d_before:
                assert req_day in surviving_true_days, (
                    f"step {step}: VIOLATION — true monotonic day {req_day} (true age <= 30d) lost ALL snapshots! "
                    f"deleted={deleted_names}"
                )

            # INVARIANT 3: If any snapshot existed, at least 1 always survives!
            if before_snaps or created_names:
                assert len(after_snaps) >= 1

            # INVARIANT 4: age_clock.seconds is monotonically non-decreasing and <= cur_sim_c & true_uptime!
            st_now = read_json(host_state_dir / "desktop.json")
            cur_sec = float(st_now["age_clock"]["seconds"])
            assert cur_sec >= prev_age_seconds, f"step {step}: age_clock went backwards ({cur_sec} < {prev_age_seconds})"
            assert cur_sec <= cur_sim_c + 1e-6 and cur_sec <= sim["true_uptime"] + 1e-6, (
                f"step {step}: age_clock ({cur_sec}) overestimated true counter ({cur_sim_c}) / uptime ({sim['true_uptime']})!"
            )
            prev_age_seconds = cur_sec

            # INVARIANT 5: a stamped day that differs from the real day is always flagged (or visibly
            # straddling); the flag is never cleared and state agrees with ZFS.
            for sname, s_obj in after_snaps.items():
                props_s = s_obj["properties"]
                flagged = props_s.get("codevault:day_uncertain") == "1"
                assert flagged or "codevault:day_uncertain" not in props_s
                assert flagged or sname not in flagged_seen, f"step {step}: day_uncertain cleared on {sname}"
                if flagged:
                    flagged_seen.add(sname)
                rec_s = st_now["snapshots"].get(sname)
                if rec_s is not None and rec_s.get("stamp_pending") is not True:
                    assert rec_s.get("day_uncertain", False) is flagged, (
                        f"step {step}: state/ZFS day_uncertain disagree on {sname}"
                    )
                if "codevault:age_clock" in props_s and "codevault:age_lo" in props_s:
                    stamped_day = int(props_s["codevault:age_clock"]) // day
                    straddles = int(props_s["codevault:age_lo"]) // day != stamped_day
                    assert truth[sname]["true_day"] == stamped_day or flagged or straddles, (
                        f"step {step}: VIOLATION — {sname} really created on day {truth[sname]['true_day']} "
                        f"is stamped as day {stamped_day} without day_uncertain"
                    )

    assert sim["power_losses"] >= 5, f"property test must exercise power loss after stamp_pending: {sim['power_losses']}"
    assert sim["single_read_failures"] >= 5, (
        f"property test must exercise single boot_id read failures: {sim['single_read_failures']}"
    )
    assert flagged_seen, "property test never produced a day_uncertain snapshot"
    assert total_created >= 150, f"property test too sparse: created only {total_created}"
    assert total_deleted >= 30, f"property test did not exercise deletions: deleted only {total_deleted}"
    assert sim["total_sync_time"] > 10_000, "property test must exercise intra-round sync durations"
    assert sim["total_io_latency"] > 1_000, "property test must exercise intra-round state/ZFS latencies"
    assert sim["reports_validated"] >= 150


# ---------------------------------------------------------------------------
# R17-1: Intra-round sync duration (480s), pre-snapshot unreadable clock, & README bash syntax
# ---------------------------------------------------------------------------


def _make_clock_advancing_rsync(script_path: Path) -> Path:
    """Create a real `rsync` wrapper that advances `TEST_BOOTTIME_FILE` (or injects `ERR`)
    during sync and then execs real `/usr/bin/rsync`.
    """
    code = """#!/usr/bin/python3
import os, sys

clock_path = os.environ["TEST_BOOTTIME_FILE"]
action_path = os.environ["TEST_RSYNC_ACTION_FILE"]
action = ""
if os.path.exists(action_path):
    action = open(action_path, "r", encoding="utf-8").read().strip()
if action == "ERR":
    open(clock_path, "w", encoding="utf-8").write("ERR\\n")
elif action:
    delta = float(action)
    if delta != 0.0:
        cur = float(open(clock_path, "r", encoding="utf-8").read().strip())
        open(clock_path, "w", encoding="utf-8").write(f"{cur + delta}\\n")
os.execv("/usr/bin/rsync", ["/usr/bin/rsync", *sys.argv[1:]])
"""
    script_path.write_text(code, encoding="utf-8")
    script_path.chmod(0o755)
    return script_path


def _run_inproc_snap_with_clock_file(
    p: dict[str, Any],
    *,
    now_ts: int,
    boottime_file: Path,
    rsync_bin: Path,
    rsync_action_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    module_tag: str,
) -> int:
    """Invoke real `code-vault-snap.main([])` with `get_host_boottime()` reading `boottime_file`
    so child `rsync` advancing `boottime_file` simulates real CLOCK_BOOTTIME advancing during sync!
    """
    override_dir = os.environ.get("TEST_SYSTEM_DIR_OVERRIDE")
    snap_path = Path(override_dir) / "code-vault-snap" if override_dir else Path(CODE_VAULT_SNAP_BIN)
    env = _build_snap_env(
        p,
        now_ts=now_ts,
        extra_env={
            "RSYNC_BIN": str(rsync_bin),
            "TEST_BOOTTIME_FILE": str(boottime_file),
            "TEST_RSYNC_ACTION_FILE": str(rsync_action_file),
        },
    )
    env.pop("CODE_VAULT_BOOTTIME", None)

    def _read_clock_file() -> tuple[float | None, str | None]:
        raw = boottime_file.read_text(encoding="utf-8").strip()
        if raw == "ERR":
            return None, "injected pre-snapshot CLOCK_BOOTTIME read failure"
        return float(raw), None

    with monkeypatch.context() as mp:
        for k, v in env.items():
            mp.setenv(k, v)
        mp.delenv("CODE_VAULT_BOOTTIME", raising=False)
        snap_mod = load_script_module(snap_path, module_tag)
        mp.setattr(snap_mod, "get_host_boottime", _read_clock_file)
        rc = snap_mod.main([])
        capsys.readouterr()
    return rc


def test_r17_1_sync_duration_480s_not_counted_into_snapshot_age_at_7d_and_30d_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """R17-1 exact reproduction:
    Container sync (simulated via real rsync wrapper) takes 480 seconds.
    - At true uptime 7d - 180s after S0 creation: S0 MUST be kept (not thinned 180s early!).
    - At true uptime 7d + 120s after S0 creation: S0 IS thinned while S1 (same monotonic day) survives.
    - At true uptime 30d - 180s after S1 creation: S1 MUST be kept (not deleted 180s early!).
    - At true uptime 30d + 120s after S1 creation: S1 IS deleted cleanly.
    """
    p = setup_single_snap_env(tmp_path / "r17_1_sync480", min_interval_minutes=1)
    fake_rsync = _make_clock_advancing_rsync(tmp_path / "fake_rsync_480")
    boottime_file = tmp_path / "boottime.txt"
    action_file = tmp_path / "rsync_action.txt"
    t0 = 1797150000
    day = 86400
    boot0 = 10_000

    # Round 0: starts at boot0=10000, rsync takes 480s -> S0 actually created at 10480 (age_clock=480)
    boottime_file.write_text(f"{boot0}\n", encoding="utf-8")
    action_file.write_text("480\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("v0\n", encoding="utf-8")
    assert _run_inproc_snap_with_clock_file(
        p, now_ts=t0, boottime_file=boottime_file, rsync_bin=fake_rsync,
        rsync_action_file=action_file, monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_r17_1_r0",
    ) == 0
    snaps0 = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    assert len(snaps0) == 1
    s0_name = snaps0[0]["name"]
    s0_age_prop = snaps0[0]["properties"]["codevault:age_clock"]
    s0_rep_seq = read_json(p["report_path"])["host_seq"]
    s0_created_boot = boot0 + 480  # 10480

    # Round 1 (+1h after S0 created, same monotonic day 0): rsync also takes 480s -> S1 created at 14560
    boot_r1_start = s0_created_boot + 3600  # 14080
    boottime_file.write_text(f"{boot_r1_start}\n", encoding="utf-8")
    action_file.write_text("480\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    assert _run_inproc_snap_with_clock_file(
        p, now_ts=t0 + 4080, boottime_file=boottime_file, rsync_bin=fake_rsync,
        rsync_action_file=action_file, monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_r17_1_r1",
    ) == 0
    snaps1 = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    assert len(snaps1) == 2
    s1_name = snaps1[1]["name"]
    s1_age_prop = snaps1[1]["properties"]["codevault:age_clock"]
    s1_created_boot = boot_r1_start + 480  # 14560

    # Round 2: true uptime since S0 creation = 7d - 180s -> S0 MUST BE KEPT!
    boottime_file.write_text(f"{s0_created_boot + 7 * day - 180}\n", encoding="utf-8")
    action_file.write_text("0\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("v2_7d_minus\n", encoding="utf-8")
    assert _run_inproc_snap_with_clock_file(
        p, now_ts=t0 + 7 * day, boottime_file=boottime_file, rsync_bin=fake_rsync,
        rsync_action_file=action_file, monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_r17_1_r2",
    ) == 0
    rem2 = {s["name"] for s in fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert s0_name in rem2 and s1_name in rem2, (
        f"R17-1 regression: S0 deleted 180s BEFORE 7-day true uptime boundary! remaining={rem2}"
    )

    # Round 3: true uptime since S0 creation = 7d + 120s (> 7d + 60s slack) -> S0 IS now thinned, S1 kept!
    boottime_file.write_text(f"{s0_created_boot + 7 * day + 120}\n", encoding="utf-8")
    action_file.write_text("0\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("v3_7d_plus\n", encoding="utf-8")
    assert _run_inproc_snap_with_clock_file(
        p, now_ts=t0 + 7 * day + 1800, boottime_file=boottime_file, rsync_bin=fake_rsync,
        rsync_action_file=action_file, monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_r17_1_r3",
    ) == 0
    rem3 = {s["name"] for s in fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert s0_name not in rem3 and s1_name in rem3, (
        f"Expected S0 thinned after 7d+120s while S1 stays as Day 0 daily snapshot: {rem3}"
    )

    # Round 4: true uptime since S1 creation = 30d - 180s -> S1 MUST BE KEPT!
    boottime_file.write_text(f"{s1_created_boot + 30 * day - 180}\n", encoding="utf-8")
    action_file.write_text("0\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("v4_30d_minus\n", encoding="utf-8")
    assert _run_inproc_snap_with_clock_file(
        p, now_ts=t0 + 30 * day, boottime_file=boottime_file, rsync_bin=fake_rsync,
        rsync_action_file=action_file, monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_r17_1_r4",
    ) == 0
    rem4 = {s["name"] for s in fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert s1_name in rem4, (
        f"R17-1 regression: S1 deleted 180s BEFORE 30-day true uptime boundary! remaining={rem4}"
    )

    # Round 5: true uptime since S1 creation = 30d + 120s (> 30d + 60s slack) -> S1 IS deleted!
    boottime_file.write_text(f"{s1_created_boot + 30 * day + 120}\n", encoding="utf-8")
    action_file.write_text("0\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("v5_30d_plus\n", encoding="utf-8")
    assert _run_inproc_snap_with_clock_file(
        p, now_ts=t0 + 30 * day + 1800, boottime_file=boottime_file, rsync_bin=fake_rsync,
        rsync_action_file=action_file, monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_r17_1_r5",
    ) == 0
    rem5 = {s["name"] for s in fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert s1_name not in rem5, f"Expected S1 pruned after 30d+120s: {rem5}"

    # Verify S0/S1 snapshot attributes & report host_seq reflected post-sync updated age_clock
    assert s0_age_prop == "480" and s0_rep_seq == 480
    assert s1_age_prop == str(s1_created_boot - boot0)


def test_r17_1_pre_snapshot_clock_unreadable_skips_cleanup_and_never_overestimates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """R17-1 item 2:
    When CLOCK_BOOTTIME is readable at round start but becomes unreadable right before `create_snapshot_only`:
    - Cleanup MUST be skipped this round (expired 35d snapshot S0 is NOT deleted);
    - New snapshot S1 records the last known `age_clock` count and clears `(boot_id, boottime)` anchor;
    - Report is `partial` with unreadable-clock reason;
    - On subsequent readable rounds, re-anchoring does NOT retroactively add the unreadable gap,
      so S1's computed age can only be underestimated (never overestimated or prematurely deleted).
    """
    p = setup_single_snap_env(tmp_path / "r17_1_presnap_unr", min_interval_minutes=10)
    fake_rsync = _make_clock_advancing_rsync(tmp_path / "fake_rsync_unr")
    boottime_file = tmp_path / "boottime.txt"
    action_file = tmp_path / "rsync_action.txt"
    t0 = 1797150000
    day = 86400
    boot0 = 20_000

    # Round 0: normal S0 (age_clock=0)
    boottime_file.write_text(f"{boot0}\n", encoding="utf-8")
    action_file.write_text("0\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("u0\n", encoding="utf-8")
    assert _run_inproc_snap_with_clock_file(
        p, now_ts=t0, boottime_file=boottime_file, rsync_bin=fake_rsync,
        rsync_action_file=action_file, monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_r17_1u_r0",
    ) == 0
    s0_name = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][0]["name"]

    # Round 1 (+35d): readable at round start (age_clock=35d so S0 WOULD be deleted if cleanup ran!),
    # then rsync flips clock to unreadable right before snapshot!
    boottime_file.write_text(f"{boot0 + 35 * day}\n", encoding="utf-8")
    action_file.write_text("ERR\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("u1_unr\n", encoding="utf-8")
    rc1 = _run_inproc_snap_with_clock_file(
        p, now_ts=t0 + 35 * day, boottime_file=boottime_file, rsync_bin=fake_rsync,
        rsync_action_file=action_file, monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_r17_1u_r1",
    )
    assert rc1 != 0
    z1 = fakezfs.load_state(str(p["zfs_state"]))
    assert not any(c[0] == "destroy" for c in z1["history"]), "MUST NOT prune when pre-snapshot clock read fails!"
    snaps1 = z1["datasets"]["vault/sources/desktop"]["snapshots"]
    assert len(snaps1) == 2
    s1_name = snaps1[1]["name"]
    assert snaps1[1]["properties"]["codevault:age_lo"] == str(35 * day)
    assert "codevault:age_clock" not in snaps1[1]["properties"]
    st1 = read_json(p["host_state"])
    assert st1["age_clock"]["boot_id"] is None and st1["age_clock"]["boottime"] is None
    assert st1["snapshots"][s1_name]["stamp_pending"] is True and st1["snapshots"][s1_name]["age_clock"] is None
    rep1 = read_json(p["report_path"])
    assert rep1["status"] == "failed" and any("单调时钟" in e and "不清理" in e for e in rep1["errors"])

    # Round 2 (+1d later, clock readable again): re-anchors at 35d WITHOUT adding the 1-day unreadable gap,
    # and completes S1's pending age_clock stamp (= 35d)!
    boottime_file.write_text(f"{boot0 + 36 * day}\n", encoding="utf-8")
    action_file.write_text("0\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("u2_reanchor\n", encoding="utf-8")
    assert _run_inproc_snap_with_clock_file(
        p, now_ts=t0 + 36 * day, boottime_file=boottime_file, rsync_bin=fake_rsync,
        rsync_action_file=action_file, monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_r17_1u_r2",
    ) == 0
    st2 = read_json(p["host_state"])
    assert st2["age_clock"]["seconds"] == 35 * day
    assert st2["snapshots"][s1_name]["stamp_pending"] is False
    assert st2["snapshots"][s1_name]["age_clock"] == 35 * day

    # Round 3 (7d + 1h real uptime after Round 1, i.e., 6d + 1h after Round 2 re-anchor):
    # age_clock is only 35d + 6d + 1h = 41d + 1h -> S1 computed age = 6d + 1h <= 7d -> S1 MUST survive!
    boottime_file.write_text(f"{boot0 + 42 * day + 3600}\n", encoding="utf-8")
    action_file.write_text("0\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("u3_after_7d\n", encoding="utf-8")
    assert _run_inproc_snap_with_clock_file(
        p, now_ts=t0 + 42 * day + 3600, boottime_file=boottime_file, rsync_bin=fake_rsync,
        rsync_action_file=action_file, monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_r17_1u_r3",
    ) == 0
    st3 = read_json(p["host_state"])
    assert st3["age_clock"]["seconds"] == 41 * day + 3600  # strictly <= true uptime (42d + 1h)
    rem3 = {s["name"] for s in fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert s1_name in rem3 and s0_name not in rem3


def test_readme_bash_blocks_and_rollback_syntax_valid() -> None:
    """Every ```bash block in system/README.md (including rollback script and inner bash -c scripts)
    MUST pass `bash -n` and contain NO unquoted `<placeholder>` redirections.
    """
    import re

    readme_lines = (SYSTEM_DIR / "README.md").read_text(encoding="utf-8").splitlines()
    blocks: list[tuple[int, str]] = []
    in_bash = False
    cur: list[str] = []
    start = 0
    for idx, line in enumerate(readme_lines, 1):
        s = line.strip()
        if s.startswith("```bash"):
            in_bash = True
            cur = []
            start = idx + 1
            continue
        if in_bash and s == "```":
            blocks.append((start, "\n".join(cur)))
            in_bash = False
            continue
        if in_bash:
            cur.append(line)

    assert len(blocks) >= 10
    for start_line, body in blocks:
        proc = subprocess.run(["bash", "-n"], input=body, text=True, capture_output=True, check=False)
        assert proc.returncode == 0, f"README bash block at L{start_line} failed bash -n:\n{proc.stderr}"
        # Also validate any single-quoted inner `bash ... -c '...'` scripts
        for m in re.finditer(r"bash\s+[^\n']*?-c\s+'([^']+)'", body, flags=re.DOTALL):
            inner = m.group(1)
            p_in = subprocess.run(["bash", "-n"], input=inner, text=True, capture_output=True, check=False)
            assert p_in.returncode == 0, f"README inner bash -c at block L{start_line} failed bash -n:\n{p_in.stderr}"
            # Ensure no unquoted `<PLACEHOLDER>` in inner command arguments
            for iline in inner.splitlines():
                if iline.lstrip().startswith("#"):
                    continue
                assert not re.search(r"(?:^|\s)<[A-Za-z0-9_.-]+>(?:\s|$)", iline), (
                    f"Unquoted angle-bracket placeholder in inner bash -c (block L{start_line}): {iline}"
                )


# ---------------------------------------------------------------------------
# R17-1 Counterexamples A, A2, B & post-creation stamp failure recovery
# ---------------------------------------------------------------------------


def _run_inproc_snap_with_hooks(
    p: dict[str, Any],
    *,
    now_ts: int,
    boottime_file: Path,
    rsync_bin: Path,
    rsync_action_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    module_tag: str,
    on_save_state: Any | None = None,
    on_run_bounded: Any | None = None,
) -> int:
    """Invoke real `code-vault-snap.main([])` with file-backed `get_host_boottime()`,
    plus optional hooks on `save_host_state` and `cvc.run_bounded` to simulate slow fsync / slow ZFS.
    """
    override_dir = os.environ.get("TEST_SYSTEM_DIR_OVERRIDE")
    snap_path = Path(override_dir) / "code-vault-snap" if override_dir else Path(CODE_VAULT_SNAP_BIN)
    env = _build_snap_env(
        p,
        now_ts=now_ts,
        extra_env={
            "RSYNC_BIN": str(rsync_bin),
            "TEST_BOOTTIME_FILE": str(boottime_file),
            "TEST_RSYNC_ACTION_FILE": str(rsync_action_file),
        },
    )
    env.pop("CODE_VAULT_BOOTTIME", None)

    def _read_clock_file() -> tuple[float | None, str | None]:
        raw = boottime_file.read_text(encoding="utf-8").strip()
        if raw == "ERR":
            return None, "injected CLOCK_BOOTTIME read failure"
        return float(raw), None

    with monkeypatch.context() as mp:
        for k, v in env.items():
            mp.setenv(k, v)
        mp.delenv("CODE_VAULT_BOOTTIME", raising=False)
        snap_mod = load_script_module(snap_path, module_tag)
        mp.setattr(snap_mod, "get_host_boottime", _read_clock_file)
        if on_save_state is not None:
            orig_save = snap_mod.save_host_state

            def _wrapped_save(sp: str, st: dict[str, Any]) -> None:
                orig_save(sp, st)
                on_save_state(sp, st)

            mp.setattr(snap_mod, "save_host_state", _wrapped_save)
        if on_run_bounded is not None:
            orig_rb = snap_mod.cvc.run_bounded

            def _wrapped_rb(cmd: list[str], *a: Any, **kw: Any) -> Any:
                res = orig_rb(cmd, *a, **kw)
                on_run_bounded(cmd, res)
                return res

            mp.setattr(snap_mod.cvc, "run_bounded", _wrapped_rb)
        rc = snap_mod.main([])
        capsys.readouterr()
    return rc


def _bump_clock(boottime_file: Path, delta: float) -> None:
    cur = float(boottime_file.read_text(encoding="utf-8").strip())
    boottime_file.write_text(f"{cur + delta}\n", encoding="utf-8")


def test_r17_1_counterexample_a_slow_fsync_90s_no_early_prune(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Counterexample A:
    Sync takes 230s, then state-file fsync after pre-snapshot clock read takes 90s.
    Snapshot is actually created at cumulative second 320.
    - At true age 7d - 20s and 30d - 20s: MUST be kept (not deleted 20s early!).
    - At true age 7d + 10s and 30d + 10s: cleanly thinned / pruned.
    """
    p = setup_single_snap_env(tmp_path / "r17_1_cex_a", min_interval_minutes=1)
    fake_rsync = _make_clock_advancing_rsync(tmp_path / "fake_rsync_a")
    bt_file = tmp_path / "bt_a.txt"
    act_file = tmp_path / "act_a.txt"
    t0 = 1797150000
    day = 86400
    boot0 = 10_000

    # Round 0: sync=230s, then pre-snapshot save_host_state fsync takes 90s -> S0 actually created at boot0 + 320!
    bt_file.write_text(f"{boot0}\n", encoding="utf-8")
    act_file.write_text("230\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("a0\n", encoding="utf-8")
    fsync_armed = {"done": False}

    def _slow_fsync(_sp: str, st: dict[str, Any]) -> None:
        # Trigger 90s fsync delay on the pre-snapshot age_clock save (right after rsync moved clock +230s)
        ac = st.get("age_clock")
        if (
            not fsync_armed["done"]
            and isinstance(ac, dict)
            and float(ac.get("boottime", 0)) >= boot0 + 230
        ):
            fsync_armed["done"] = True
            _bump_clock(bt_file, 90)

    assert _run_inproc_snap_with_hooks(
        p, now_ts=t0, boottime_file=bt_file, rsync_bin=fake_rsync, rsync_action_file=act_file,
        monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_cex_a_r0", on_save_state=_slow_fsync,
    ) == 0
    s0_obj = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][0]
    s0_name = s0_obj["name"]
    s0_true_boot = boot0 + 320

    # Round 1 (+1h after S0 created, same Day 0): sync=230s + 90s fsync -> S1 actually created at s0_true_boot + 3600 + 320
    r1_start = s0_true_boot + 3600
    bt_file.write_text(f"{r1_start}\n", encoding="utf-8")
    act_file.write_text("230\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("a1\n", encoding="utf-8")
    fsync_armed2 = {"done": False}

    def _slow_fsync2(_sp: str, st: dict[str, Any]) -> None:
        ac = st.get("age_clock")
        if (
            not fsync_armed2["done"]
            and isinstance(ac, dict)
            and float(ac.get("boottime", 0)) >= r1_start + 230
        ):
            fsync_armed2["done"] = True
            _bump_clock(bt_file, 90)

    assert _run_inproc_snap_with_hooks(
        p, now_ts=t0 + 4000, boottime_file=bt_file, rsync_bin=fake_rsync, rsync_action_file=act_file,
        monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_cex_a_r1", on_save_state=_slow_fsync2,
    ) == 0
    s1_obj = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][1]
    s1_name = s1_obj["name"]
    s1_true_boot = r1_start + 320

    # 7d - 20s after S0 true creation -> S0 MUST BE KEPT!
    bt_file.write_text(f"{s0_true_boot + 7 * day - 20}\n", encoding="utf-8")
    act_file.write_text("0\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("a2_7d_m20\n", encoding="utf-8")
    assert _run_inproc_snap_with_hooks(
        p, now_ts=t0 + 7 * day, boottime_file=bt_file, rsync_bin=fake_rsync, rsync_action_file=act_file,
        monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_cex_a_r2",
    ) == 0
    rem_7m = {s["name"] for s in fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert s0_name in rem_7m and s1_name in rem_7m, (
        f"Counterexample A regression: S0 deleted 20s early at 7d boundary! remaining={rem_7m}"
    )

    # 7d + 120s -> S0 now thinned, S1 stays
    bt_file.write_text(f"{s0_true_boot + 7 * day + 120}\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("a3_7d_p120\n", encoding="utf-8")
    assert _run_inproc_snap_with_hooks(
        p, now_ts=t0 + 7 * day + 1800, boottime_file=bt_file, rsync_bin=fake_rsync, rsync_action_file=act_file,
        monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_cex_a_r3",
    ) == 0
    rem_7p = {s["name"] for s in fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert s0_name not in rem_7p and s1_name in rem_7p

    # 30d - 20s after S1 true creation -> S1 MUST BE KEPT!
    bt_file.write_text(f"{s1_true_boot + 30 * day - 20}\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("a4_30d_m20\n", encoding="utf-8")
    assert _run_inproc_snap_with_hooks(
        p, now_ts=t0 + 30 * day, boottime_file=bt_file, rsync_bin=fake_rsync, rsync_action_file=act_file,
        monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_cex_a_r4",
    ) == 0
    rem_30m = {s["name"] for s in fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert s1_name in rem_30m, (
        f"Counterexample A regression: S1 deleted 20s early at 30d boundary! remaining={rem_30m}"
    )

    # 30d + 120s -> S1 pruned
    bt_file.write_text(f"{s1_true_boot + 30 * day + 120}\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("a5_30d_p120\n", encoding="utf-8")
    assert _run_inproc_snap_with_hooks(
        p, now_ts=t0 + 30 * day + 1800, boottime_file=bt_file, rsync_bin=fake_rsync, rsync_action_file=act_file,
        monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_cex_a_r5",
    ) == 0
    rem_30p = {s["name"] for s in fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert s1_name not in rem_30p

    # Verify two-bound properties recorded on S0: age_lo=230, age_clock=320
    assert s0_obj["properties"]["codevault:age_lo"] == "230"
    assert s0_obj["properties"]["codevault:age_clock"] == "320"


def test_r17_1_counterexample_a2_three_slow_zfs_ops_no_early_prune(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Counterexample A2:
    After pre-snapshot counter read, three ZFS commands take 27s (set age_hw), 26s (get age_hw read-back),
    and 27s (duplicate-name zfs list check) = 80s total without any command timing out.
    At true age 7d - 10s and 30d - 10s: snapshot MUST be kept (not deleted 10s early!).
    """
    p = setup_single_snap_env(tmp_path / "r17_1_cex_a2", min_interval_minutes=1)
    fake_rsync = _make_clock_advancing_rsync(tmp_path / "fake_rsync_a2")
    bt_file = tmp_path / "bt_a2.txt"
    act_file = tmp_path / "act_a2.txt"
    t0 = 1797150000
    day = 86400
    boot0 = 20_000

    def _make_slow_zfs_hook(after_marker_dir: Path) -> Any:
        # Inject 27s on pre-snap `set codevault:age_hw`, 26s on its `get codevault:age_hw` verify,
        # and 27s on the duplicate-name `list` right before `zfs snapshot` (total = 80s)!
        phase = {"stage": 0}

        def _hook(cmd: list[str], _res: Any) -> None:
            if not (after_marker_dir / ".code-vault-run").exists():
                return
            if len(cmd) < 2 or "fakezfs" not in cmd[0]:
                return
            sub = cmd[1]
            joined = " ".join(cmd)
            if phase["stage"] == 0 and sub == "set" and "codevault:age_hw=" in joined:
                _bump_clock(bt_file, 27)
                phase["stage"] = 1
            elif phase["stage"] == 1 and sub == "get" and "codevault:age_hw" in joined:
                _bump_clock(bt_file, 26)
                phase["stage"] = 2
            elif phase["stage"] == 2 and sub == "list" and "snapshot" in joined:
                _bump_clock(bt_file, 27)
                phase["stage"] = 3

        return _hook, phase

    # Round 0: S0 actually created at boot0 + 80
    bt_file.write_text(f"{boot0}\n", encoding="utf-8")
    act_file.write_text("0\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("z0\n", encoding="utf-8")
    hook0, ph0 = _make_slow_zfs_hook(p["mountpoint"])
    assert _run_inproc_snap_with_hooks(
        p, now_ts=t0, boottime_file=bt_file, rsync_bin=fake_rsync, rsync_action_file=act_file,
        monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_cex_a2_r0", on_run_bounded=hook0,
    ) == 0
    assert ph0["stage"] == 3, f"expected all 3 slow ZFS ops to fire, got stage={ph0['stage']}"
    s0_obj = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][0]
    s0_name = s0_obj["name"]
    s0_true_boot = boot0 + 80

    # Round 1 (+1h on Day 0): same 27+26+27s = 80s -> S1 actually created at r1_start + 80
    r1_start = s0_true_boot + 3600
    bt_file.write_text(f"{r1_start}\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("z1\n", encoding="utf-8")
    (p["mountpoint"] / ".code-vault-run").unlink()
    hook1, ph1 = _make_slow_zfs_hook(p["mountpoint"])
    assert _run_inproc_snap_with_hooks(
        p, now_ts=t0 + 4000, boottime_file=bt_file, rsync_bin=fake_rsync, rsync_action_file=act_file,
        monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_cex_a2_r1", on_run_bounded=hook1,
    ) == 0
    assert ph1["stage"] == 3
    s1_name = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][1]["name"]
    s1_true_boot = r1_start + 80

    # 7d - 10s after S0 true creation -> S0 MUST BE KEPT!
    bt_file.write_text(f"{s0_true_boot + 7 * day - 10}\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("z2_7d_m10\n", encoding="utf-8")
    assert _run_inproc_snap_with_hooks(
        p, now_ts=t0 + 7 * day, boottime_file=bt_file, rsync_bin=fake_rsync, rsync_action_file=act_file,
        monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_cex_a2_r2",
    ) == 0
    rem_7m = {s["name"] for s in fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert s0_name in rem_7m and s1_name in rem_7m, (
        f"Counterexample A2 regression: S0 deleted 10s early at 7d boundary! remaining={rem_7m}"
    )

    # 30d - 10s after S1 true creation -> S1 MUST BE KEPT!
    bt_file.write_text(f"{s1_true_boot + 30 * day - 10}\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("z3_30d_m10\n", encoding="utf-8")
    assert _run_inproc_snap_with_hooks(
        p, now_ts=t0 + 30 * day, boottime_file=bt_file, rsync_bin=fake_rsync, rsync_action_file=act_file,
        monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_cex_a2_r3",
    ) == 0
    rem_30m = {s["name"] for s in fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert s1_name in rem_30m, (
        f"Counterexample A2 regression: S1 deleted 10s early at 30d boundary! remaining={rem_30m}"
    )
    assert s0_obj["properties"]["codevault:age_lo"] == "0"
    assert s0_obj["properties"]["codevault:age_clock"] == "80"


def test_r17_1_counterexample_b_day_boundary_crossing_keeps_actual_day0_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Counterexample B:
    - S0 (complete) is created at cumulative second 0 (actual Day 0).
    - S1 (complete) is read at second 86399 (Day 0) but actually created 2s later at second 86401 (actual Day 1).
    - On Day 8, S0 MUST SURVIVE (actual Day 0 MUST NOT lose its only snapshot!), AND straddling S1 MUST ALSO
      be kept within the daily window without displacing Day 0's S0.
    """
    p = setup_single_snap_env(tmp_path / "r17_1_cex_b", min_interval_minutes=1)
    fake_rsync = _make_clock_advancing_rsync(tmp_path / "fake_rsync_b")
    bt_file = tmp_path / "bt_b.txt"
    act_file = tmp_path / "act_b.txt"
    t0 = 1797150000
    day = 86400
    boot0 = 30_000

    # Round 0: S0 created at cumulative second 0 (actual Day 0)
    bt_file.write_text(f"{boot0}\n", encoding="utf-8")
    act_file.write_text("0\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("b0\n", encoding="utf-8")
    assert _run_inproc_snap_with_hooks(
        p, now_ts=t0, boottime_file=bt_file, rsync_bin=fake_rsync, rsync_action_file=act_file,
        monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_cex_b_r0",
    ) == 0
    s0_name = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][0]["name"]

    # Round 1: pre-snapshot read at 86399 (Day 0), `zfs snapshot` takes 2s -> actually created at 86401 (Day 1)!
    bt_file.write_text(f"{boot0 + day - 1}\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("b1_cross\n", encoding="utf-8")

    def _cross_day_on_snapshot(cmd: list[str], _res: Any) -> None:
        if len(cmd) >= 2 and "fakezfs" in cmd[0] and cmd[1] == "snapshot":
            _bump_clock(bt_file, 2)

    assert _run_inproc_snap_with_hooks(
        p, now_ts=t0 + day, boottime_file=bt_file, rsync_bin=fake_rsync, rsync_action_file=act_file,
        monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_cex_b_r1", on_run_bounded=_cross_day_on_snapshot,
    ) == 0
    snaps1 = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    s1_obj = snaps1[1]
    s1_name = s1_obj["name"]

    # Round 2: Day 8 (+7d + 3600s) -> S0 enters daily selection; actual Day 0 MUST keep S0!
    bt_file.write_text(f"{boot0 + 7 * day + 3600}\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("b2_day8\n", encoding="utf-8")
    assert _run_inproc_snap_with_hooks(
        p, now_ts=t0 + 8 * day, boottime_file=bt_file, rsync_bin=fake_rsync, rsync_action_file=act_file,
        monkeypatch=monkeypatch, capsys=capsys, module_tag="snap_cex_b_r2",
    ) == 0
    rem_d8 = {s["name"] for s in fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert s0_name in rem_d8, (
        f"Counterexample B regression: actual Day 0 snapshot {s0_name} was deleted by day-crossing S1! remaining={rem_d8}"
    )
    assert s1_name in rem_d8, "Straddling snapshot S1 must also be kept within 30d daily window!"
    assert s1_obj["properties"]["codevault:age_lo"] == "86399"
    assert s1_obj["properties"]["codevault:age_clock"] == "86401"


def test_r17_1_post_creation_stamp_failure_keeps_snapshot_and_next_round_recovers(
    tmp_path: Path,
) -> None:
    """R17-1 item 4:
    1) Post-creation `zfs set codevault:age_clock=...` fails:
       - Snapshot S1 IS kept, locked (`vault` hold), persisted with `stamp_pending=True` & `age_clock=None`;
       - Cleanup skipped this round (expired 35d S0 NOT pruned) and report status is `failed`;
       - `select_snapshots_to_keep` always keeps `stamp_pending=True` snapshot (age counts as 0).
    2) Next round (`zfs set` healthy again):
       - Retries stamping S1 with that round's higher counter (>= P), writes & verifies `codevault:age_clock`,
         clears `stamp_pending=False`, and completes normally (`backed_up`).
    """
    p = setup_single_snap_env(tmp_path / "r17_1_stamp_fail", min_interval_minutes=10)
    t0 = 1797150000
    day = 86400
    boot0 = 40_000

    def _run_ov(now_ts: int, boottime_val: int) -> subprocess.CompletedProcess[str]:
        ov = os.environ.get("TEST_SYSTEM_DIR_OVERRIDE")
        snap_bin = str(Path(ov) / "code-vault-snap") if ov else CODE_VAULT_SNAP_BIN
        env = _build_snap_env(p, now_ts=now_ts, extra_env={"CODE_VAULT_BOOTTIME": str(boottime_val)})
        return subprocess.run([sys.executable, snap_bin], env=env, capture_output=True, text=True, check=False)

    # Round 0: normal S0 (age_lo=0, age_clock=0)
    (p["remote_data"] / "projects" / "app.py").write_text("st0\n", encoding="utf-8")
    assert _run_ov(t0, boot0).returncode == 0
    s0_name = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][0]["name"]

    # Round 1 (+35d): inject zfs set failure targeting codevault:age_clock!
    z1 = fakezfs.load_state(str(p["zfs_state"]))
    z1["fail_rules"].append(
        {"cmd": "set", "target": "codevault:age_clock", "rc": 1, "stderr": "injected zfs set age_clock failure", "once": True}
    )
    fakezfs.save_state(str(p["zfs_state"]), z1)
    (p["remote_data"] / "projects" / "app.py").write_text("st1_fail\n", encoding="utf-8")
    r1 = _run_ov(t0 + 35 * day, boot0 + 35 * day)
    assert r1.returncode != 0

    z1_after = fakezfs.load_state(str(p["zfs_state"]))
    assert not any(c[0] == "destroy" for c in z1_after["history"]), "MUST NOT prune when post-creation stamp fails!"
    snaps1 = z1_after["datasets"]["vault/sources/desktop"]["snapshots"]
    assert len(snaps1) == 2
    s1_obj = snaps1[1]
    s1_name = s1_obj["name"]
    assert "vault" in s1_obj["holds"], "Snapshot MUST still be locked with vault hold even when stamp fails!"
    assert s1_obj["properties"]["codevault:age_lo"] == str(35 * day)
    assert "codevault:age_clock" not in s1_obj["properties"]
    st1 = read_json(p["host_state"])
    assert st1["snapshots"][s1_name]["stamp_pending"] is True
    assert st1["snapshots"][s1_name]["age_clock"] is None
    assert st1["snapshots"][s1_name]["held"] is True
    rep1 = read_json(p["report_path"])
    assert rep1["status"] == "failed" and rep1["ok"] is False

    # Unit check: pending snapshot counts as age 0 (kept even at Day 100!)
    snap_mod = load_script_module(Path(CODE_VAULT_SNAP_BIN), "snap_r17_1_pend_unit")
    keep_u = snap_mod.select_snapshots_to_keep(
        [
            {"name": "s_pend", "createtxg": 1, "creation": 1000, "complete": True, "age_lo": 0, "age_clock": None, "stamp_pending": True},
            {"name": "s_new", "createtxg": 2, "creation": 2000, "complete": True, "age_lo": 100 * day, "age_clock": 100 * day, "stamp_pending": False},
        ],
        100 * day,
        7,
        30,
    )
    assert "s_pend" in keep_u

    # Round 2 (+35d + 1800s, `zfs set` healthy): retries stamping S1 with counter 35d + 1800 (>= P), clears flag!
    (p["remote_data"] / "projects" / "app.py").write_text("st2_ok\n", encoding="utf-8")
    r2 = _run_ov(t0 + 35 * day + 1800, boot0 + 35 * day + 1800)
    assert r2.returncode == 0, r2.stderr
    z2_after = fakezfs.load_state(str(p["zfs_state"]))
    snaps2_map = {s["name"]: s for s in z2_after["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert s1_name in snaps2_map and s0_name not in snaps2_map
    assert snaps2_map[s1_name]["properties"]["codevault:age_clock"] == str(35 * day + 1800)
    st2 = read_json(p["host_state"])
    assert st2["snapshots"][s1_name]["stamp_pending"] is False
    assert st2["snapshots"][s1_name]["age_clock"] == 35 * day + 1800
    assert read_json(p["report_path"])["status"] == "backed_up"
