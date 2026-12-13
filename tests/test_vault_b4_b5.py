"""Round 17 Part 2 tests for B4 (cleanup hold safety) and B5 (pre-sync consistency check & UTC unique naming).

Covers:
  - B4-1: Expired snapshots with other holds -> skip BEFORE release (ZERO release, ZERO destroy),
          vault hold & held=true preserved, logger records skip, report stays consistent;
  - B4-2: destroy fails after release -> immediately restore & verify vault hold, stop cleanup,
          report failed with reason, state held=true matches live ZFS hold;
  - B4-3: destroy fails AND re-hold fails -> persist held=false (NEVER held=true when ZFS unheld),
          report failed; next round complete_pending_holds retries hold -> recovers to held=true;
  - B5-1: Throttled round with missing live vault hold + undelivered backed_up pending_report ->
          detects BEFORE throttling & flush, does NOT sync, drops/replaces old backed_up,
          sends NEW failed report (new run_id); ongoing same inconsistency does NOT spam new reports
          and reuses undelivered failed report cleanly;
  - B5-2: Would-be skipped_not_due round with missing hold OR tampered codevault:age_clock ->
          detects BEFORE sync, does NOT sync, drops old backed_up, sends NEW failed report;
  - B5-3: UTC unique snapshot naming `code-YYYYmmddTHHMMSSZ-<run_id[:8]>`:
          DST fall-back duplicate local time (01:30:00 EDT & 01:30:00 EST) creates distinct UTC names
          and never overwrites existing records; forced name collision in state or ZFS fails without
          overwriting; legacy `code-YYYYmmdd-HHMMSS` snapshots remain compatible in list/verify/prune.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import fakezfs
from conftest import (
    CODE_VAULT_SNAP_BIN,
    FAKEZFS_BIN,
    load_script_module,
    read_json,
    read_logger_lines,
    write_json,
)
from test_vault_snap import _build_snap_env, setup_single_snap_env

UTC_SNAP_RE = re.compile(r"^code-[0-9]{8}T[0-9]{6}Z-[A-Za-z0-9]{8}$")


def _snap_bin() -> str:
    return os.environ.get("TEST_SNAP_BIN_OVERRIDE", CODE_VAULT_SNAP_BIN)


def _run_snap(
    p: dict[str, Any],
    *,
    now_ts: float,
    pct_faults: dict[str, dict[str, Any]] | None = None,
    extra_env: dict[str, str] | None = None,
    argv: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = _build_snap_env(p, now_ts=int(now_ts), pct_faults=pct_faults, extra_env=extra_env)
    cmd = [sys.executable, _snap_bin()] + (list(argv) if argv else [])
    return subprocess.run(
        cmd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )


def _pct_calls(p: dict[str, Any]) -> list[dict[str, Any]]:
    log_path = p["pct_log"]
    if not log_path.exists():
        return []
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# B4: Cleanup hold safety (other holds before release; destroy failure re-hold / held=false)
# ---------------------------------------------------------------------------


def test_b4_other_hold_skips_before_release_zero_release_zero_destroy(tmp_path: Path) -> None:
    """B4-1 (exact review-snap14 B4 case):
    8 expired snapshots each holding both `vault` and `keep-audit`.
    Cleanup MUST check other holds BEFORE releasing `vault` -> ZERO release, ZERO destroy,
    all 8 retain both holds and held=True in host state, logger records skip, report stays backed_up.
    """
    p = setup_single_snap_env(tmp_path / "b4_other_holds", min_interval_minutes=10)
    (p["remote_data"] / "projects" / "app.py").write_text("fresh\n", encoding="utf-8")
    day = 86400
    t0 = 1797150000

    z = fakezfs.load_state(str(p["zfs_state"]))
    recs: dict[str, Any] = {}
    expired_names: list[str] = []
    for i in range(8):
        sname = f"code-202610{i + 1:02d}T100000Z-aaaa{i:04d}"
        expired_names.append(sname)
        cr = t0 - (45 - i) * day
        age_i = i * day
        fakezfs.add_snapshot(
            z,
            "vault/sources/desktop",
            sname,
            creation=cr,
            guid=f"GB4H{i}",
            createtxg=100 + i,
            holds={"vault": cr, "keep-audit": cr},
            properties={
                "codevault:complete": "1",
                "codevault:run_id": f"aaaa{i:04d}" + "0" * 24,
                "codevault:age_lo": str(age_i),
                "codevault:age_clock": str(age_i),
            },
        )
        recs[sname] = {
            "name": sname,
            "creation": cr,
            "createtxg": 100 + i,
            "guid": f"GB4H{i}",
            "run_id": f"aaaa{i:04d}" + "0" * 24,
            "complete": True,
            "age_lo": age_i,
            "age_clock": age_i,
            "stamp_pending": False,
            "held": True,
        }
    fakezfs.save_state(str(p["zfs_state"]), z)
    write_json(
        p["host_state"],
        {
            "snapshots": recs,
            "last_snapshot_creation": t0 - 38 * day,
            "last_snapshot_age_clock": 7 * day,
            "age_clock": {
                "seconds": 45 * day,
                "boot_id": "11111111-2222-3333-4444-555555555555",
                "boottime": (t0 - 1700000000) - 1800,
            },
        },
    )

    r = _run_snap(p, now_ts=t0)
    assert r.returncode == 0, r.stderr

    z_after = fakezfs.load_state(str(p["zfs_state"]))
    releases = [c for c in z_after["history"] if c[0] == "release"]
    destroys = [c for c in z_after["history"] if c[0] == "destroy"]
    assert releases == [], f"B4 regression: released vault hold despite other hold! releases={releases}"
    assert destroys == [], f"B4 regression: attempted destroy despite other hold! destroys={destroys}"

    snaps_map = {s["name"]: s for s in z_after["datasets"]["vault/sources/desktop"]["snapshots"]}
    st_after = read_json(p["host_state"])
    for sname in expired_names:
        assert sname in snaps_map
        assert "vault" in snaps_map[sname]["holds"], f"B4 regression: {sname} lost vault hold!"
        assert "keep-audit" in snaps_map[sname]["holds"]
        assert st_after["snapshots"][sname]["held"] is True

    rep = read_json(p["report_path"])
    assert rep["status"] == "backed_up" and rep["ok"] is True

    logs = "\n".join(" ".join(entry) for entry in read_logger_lines(p["snap_log"]))
    assert "skip destroy" in logs and "keep-audit" in logs

    # Follow-up round must pass early consistency check cleanly (all vault holds intact!)
    (p["remote_data"] / "projects" / "app.py").write_text("fresh2\n", encoding="utf-8")
    r2 = _run_snap(p, now_ts=t0 + 1800)
    assert r2.returncode == 0, r2.stderr
    assert read_json(p["report_path"])["status"] == "backed_up"


def test_b4_destroy_failure_reholds_and_reports_failed_with_consistent_state(tmp_path: Path) -> None:
    """B4-2:
    When `zfs destroy` fails after `zfs release vault`, host MUST immediately restore & verify `vault` hold,
    stop cleanup without touching remaining expired snapshots, keep host state held=True consistent with ZFS,
    and report status=failed with reason.
    """
    p = setup_single_snap_env(tmp_path / "b4_destroy_rehold", min_interval_minutes=10)
    (p["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    day = 86400
    t0 = 1797150000

    z = fakezfs.load_state(str(p["zfs_state"]))
    recs: dict[str, Any] = {}
    s_old1 = "code-20261001T100000Z-bbbb0001"
    s_old2 = "code-20261002T100000Z-bbbb0002"
    for sname, txg, guid, cr, age_v in (
        (s_old1, 101, "GD1", t0 - 45 * day, 0),
        (s_old2, 102, "GD2", t0 - 44 * day, day),
    ):
        fakezfs.add_snapshot(
            z,
            "vault/sources/desktop",
            sname,
            creation=cr,
            guid=guid,
            createtxg=txg,
            holds={"vault": cr},
            properties={
                "codevault:complete": "1",
                "codevault:run_id": f"r{txg}" + "0" * 28,
                "codevault:age_lo": str(age_v),
                "codevault:age_clock": str(age_v),
            },
        )
        recs[sname] = {
            "name": sname,
            "creation": cr,
            "createtxg": txg,
            "guid": guid,
            "run_id": f"r{txg}" + "0" * 28,
            "complete": True,
            "age_lo": age_v,
            "age_clock": age_v,
            "stamp_pending": False,
            "held": True,
        }
    z["fail_rules"] = [{"cmd": "destroy", "target": s_old1, "rc": 1, "stderr": "dataset is busy (simulated)"}]
    fakezfs.save_state(str(p["zfs_state"]), z)
    write_json(
        p["host_state"],
        {
            "snapshots": recs,
            "last_snapshot_creation": t0 - 44 * day,
            "last_snapshot_age_clock": day,
            "age_clock": {
                "seconds": 45 * day,
                "boot_id": "11111111-2222-3333-4444-555555555555",
                "boottime": (t0 - 1700000000) - 1800,
            },
        },
    )

    r = _run_snap(p, now_ts=t0)
    assert r.returncode != 0
    rep = read_json(p["report_path"])
    assert rep["status"] == "failed" and rep["ok"] is False and rep["errors"]

    z_after = fakezfs.load_state(str(p["zfs_state"]))
    snaps_map = {s["name"]: s for s in z_after["datasets"]["vault/sources/desktop"]["snapshots"]}
    st_after = read_json(p["host_state"])
    assert s_old1 in snaps_map and s_old2 in snaps_map
    assert "vault" in snaps_map[s_old1]["holds"], "B4 regression: s_old1 left unheld after destroy failure!"
    assert st_after["snapshots"][s_old1]["held"] is True
    assert "vault" in snaps_map[s_old2]["holds"]
    assert st_after["snapshots"][s_old2]["held"] is True

    # Clear destroy fail rule -> next round sees consistent held state and cleanly deletes both expired snapshots!
    z_after["fail_rules"] = []
    fakezfs.save_state(str(p["zfs_state"]), z_after)
    (p["remote_data"] / "projects" / "app.py").write_text("v2\n", encoding="utf-8")
    r2 = _run_snap(p, now_ts=t0 + 1800)
    assert r2.returncode == 0, r2.stderr
    assert read_json(p["report_path"])["status"] == "backed_up"


def test_b4_destroy_and_rehold_failure_marks_held_false_and_recovers_next_round(tmp_path: Path) -> None:
    """B4-3:
    When `zfs destroy` fails AND restoring `vault` hold ALSO fails, host MUST persist `held=False` on disk
    (NEVER leave `held=True` when ZFS has no hold) and report `failed`; next round's `complete_pending_holds`
    retries `zfs hold vault` and recovers to consistent `held=True`.
    """
    p = setup_single_snap_env(tmp_path / "b4_destroy_rehold_fail", min_interval_minutes=10)
    (p["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    day = 86400
    t0 = 1797150000

    z = fakezfs.load_state(str(p["zfs_state"]))
    s_old = "code-20261001T100000Z-cccc0001"
    cr_old = t0 - 45 * day
    fakezfs.add_snapshot(
        z,
        "vault/sources/desktop",
        s_old,
        creation=cr_old,
        guid="GDRF1",
        createtxg=101,
        holds={"vault": cr_old},
        properties={
            "codevault:complete": "1",
            "codevault:run_id": "cccc0001" + "0" * 24,
            "codevault:age_lo": "0",
            "codevault:age_clock": "0",
        },
    )
    # Fail BOTH destroy AND re-hold targeting s_old (the newly created snapshot's hold has a different name so it succeeds!)
    z["fail_rules"] = [
        {"cmd": "destroy", "target": s_old, "rc": 1, "stderr": "destroy io err"},
        {"cmd": "hold", "target": s_old, "rc": 1, "stderr": "rehold io err"},
    ]
    fakezfs.save_state(str(p["zfs_state"]), z)
    write_json(
        p["host_state"],
        {
            "snapshots": {
                s_old: {
                    "name": s_old,
                    "creation": cr_old,
                    "createtxg": 101,
                    "guid": "GDRF1",
                    "run_id": "cccc0001" + "0" * 24,
                    "complete": True,
                    "age_lo": 0,
                    "age_clock": 0,
                    "stamp_pending": False,
                    "held": True,
                }
            },
            "last_snapshot_creation": cr_old,
            "last_snapshot_age_clock": 0,
            "age_clock": {
                "seconds": 45 * day,
                "boot_id": "11111111-2222-3333-4444-555555555555",
                "boottime": (t0 - 1700000000) - 1800,
            },
        },
    )

    r1 = _run_snap(p, now_ts=t0)
    assert r1.returncode != 0
    rep1 = read_json(p["report_path"])
    assert rep1["status"] == "failed" and rep1["ok"] is False

    z1 = fakezfs.load_state(str(p["zfs_state"]))
    snaps1 = {s["name"]: s for s in z1["datasets"]["vault/sources/desktop"]["snapshots"]}
    st1 = read_json(p["host_state"])
    assert s_old in snaps1
    assert "vault" not in snaps1[s_old]["holds"]
    assert st1["snapshots"][s_old]["held"] is False, (
        f"B4 regression: state claimed held={st1['snapshots'][s_old]['held']!r} while ZFS lacks vault hold!"
    )

    # Clear fail rules and run next round with --no-prune so s_old stays observable after complete_pending_holds!
    z1["fail_rules"] = []
    fakezfs.save_state(str(p["zfs_state"]), z1)
    (p["remote_data"] / "projects" / "app.py").write_text("v2\n", encoding="utf-8")
    r2 = _run_snap(p, now_ts=t0 + 1800, argv=["run", "--source", "desktop", "--no-prune"])
    assert r2.returncode == 0, r2.stderr
    z2 = fakezfs.load_state(str(p["zfs_state"]))
    snaps2 = {s["name"]: s for s in z2["datasets"]["vault/sources/desktop"]["snapshots"]}
    st2 = read_json(p["host_state"])
    assert "vault" in snaps2[s_old]["holds"]
    assert st2["snapshots"][s_old]["held"] is True
    assert read_json(p["report_path"])["status"] == "backed_up"


# ---------------------------------------------------------------------------
# B5: Pre-sync consistency check on throttled / skipped_not_due rounds & pending_report safety
# ---------------------------------------------------------------------------


def test_b5_throttled_round_detects_missing_hold_drops_pending_backed_up_and_dedups_failed(tmp_path: Path) -> None:
    """B5-1:
    1) Round 1 succeeds and produces an undelivered `backed_up` pending_report (report delivery fails).
    2) Out-of-band `zfs release vault` removes the hold on the historical snapshot.
    3) Round 2 (THROTTLED: within min_interval_minutes) MUST detect inconsistency BEFORE throttling/flush,
       NOT invoke sync, NOT resend old backed_up, and send a NEW failed report (new run_id).
    4) Round 3 (same ongoing inconsistency) MUST still fail without generating duplicate reports.
    5) Separate subcase: when failed report delivery fails on Round 2, pending_report is replaced by the
       NEW failed report (NEVER keeping old backed_up), and Round 3 resends that SAME failed report (same run_id).
    """
    t0 = 1797150000

    # --- Subcase A: Delivered failed report on throttled round + deduplication on Round 3 ---
    p = setup_single_snap_env(tmp_path / "b5_throttle_deliver", min_interval_minutes=10)
    (p["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    # Inject report delivery failure on Round 1 so host retains undelivered backed_up pending_report
    r1 = _run_snap(p, now_ts=t0, pct_faults={"desktop": {"report_rc": 1}})
    assert r1.returncode == 0, r1.stderr
    assert not p["report_path"].exists()
    st1 = read_json(p["host_state"])
    old_pending = st1["pending_report"]
    assert isinstance(old_pending, dict) and old_pending["status"] == "backed_up"
    old_run_id = old_pending["run_id"]
    orig_snap = next(iter(st1["snapshots"]))

    # Out-of-band release of vault hold!
    assert subprocess.run(
        [FAKEZFS_BIN, "release", "vault", f"vault/sources/desktop@{orig_snap}"],
        env={"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(p["zfs_state"])},
        check=False,
    ).returncode == 0

    # Round 2: ONLY +120s (< min_interval_minutes=10m -> would be THROTTLED!). Client report delivery is now UP!
    p["pct_log"].write_text("", encoding="utf-8")
    r2 = _run_snap(p, now_ts=t0 + 120)
    assert r2.returncode != 0, "B5 regression: throttled round missed missing live vault hold!"
    calls_r2 = _pct_calls(p)
    assert not any(c["subcmd"] == "sync" for c in calls_r2), f"Must not sync on inconsistency: {calls_r2}"
    assert p["report_path"].exists(), "B5 regression: failed report not delivered on throttled inconsistency!"
    rep2 = read_json(p["report_path"])
    assert rep2["status"] == "failed" and rep2["ok"] is False, (
        f"B5 regression: resent stale backed_up instead of new failed report! rep={rep2}"
    )
    assert rep2["run_id"] != old_run_id, "Failed report MUST have a new run_id"
    assert read_json(p["host_state"])["pending_report"] is None

    # Round 3 (+240s, SAME ongoing inconsistency): still exits non-zero, does NOT generate/send duplicate report!
    p["pct_log"].write_text("", encoding="utf-8")
    r3 = _run_snap(p, now_ts=t0 + 240)
    assert r3.returncode != 0
    assert _pct_calls(p) == [], f"Ongoing same inconsistency should not spam new reports: {_pct_calls(p)}"
    assert read_json(p["report_path"])["run_id"] == rep2["run_id"]

    # --- Subcase B: Failed report undelivered on Round 2 -> replaces old backed_up & resends same run_id on Round 3 ---
    p2 = setup_single_snap_env(tmp_path / "b5_throttle_retry_failed", min_interval_minutes=10)
    (p2["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    assert _run_snap(p2, now_ts=t0, pct_faults={"desktop": {"report_rc": 1}}).returncode == 0
    st_b1 = read_json(p2["host_state"])
    old_backed_up_id = st_b1["pending_report"]["run_id"]
    snap_b1 = next(iter(st_b1["snapshots"]))

    assert subprocess.run(
        [FAKEZFS_BIN, "release", "vault", f"vault/sources/desktop@{snap_b1}"],
        env={"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(p2["zfs_state"])},
        check=False,
    ).returncode == 0

    # Round 2 (+120s, throttled) with report STILL unreachable -> MUST replace pending_report with NEW failed report!
    r_b2 = _run_snap(p2, now_ts=t0 + 120, pct_faults={"desktop": {"report_rc": 1}})
    assert r_b2.returncode != 0
    st_b2 = read_json(p2["host_state"])
    pend_b2 = st_b2["pending_report"]
    assert isinstance(pend_b2, dict) and pend_b2["status"] == "failed" and pend_b2["ok"] is False
    assert pend_b2["run_id"] != old_backed_up_id
    failed_run_id = pend_b2["run_id"]

    # Round 3 (+240s, throttled) with report NOW reachable -> resends SAME failed_run_id (does NOT mint a new one!)
    p2["pct_log"].write_text("", encoding="utf-8")
    r_b3 = _run_snap(p2, now_ts=t0 + 240)
    assert r_b3.returncode != 0
    calls_b3 = _pct_calls(p2)
    assert [c["subcmd"] for c in calls_b3] == ["report"]
    rep_b3 = read_json(p2["report_path"])
    assert rep_b3["status"] == "failed" and rep_b3["run_id"] == failed_run_id
    assert read_json(p2["host_state"])["pending_report"] is None


def test_b5_skipped_not_due_round_detects_missing_hold_and_age_clock_tampering(tmp_path: Path) -> None:
    """B5-2:
    When past host `min_interval_minutes` (10m) but within client `every_minutes` (60m) — i.e., a round that
    would normally return `skipped_not_due` and flush pending_report — early consistency verification MUST catch:
      A) missing live `vault` hold -> fail, ZERO sync, drop old backed_up, send NEW failed report;
      B) out-of-band tampered `codevault:age_clock` -> fail, ZERO sync, send NEW failed report.
    """
    t0 = 1797150000

    # Subcase A: missing live vault hold on would-be skipped_not_due round (+15m < 60m every_minutes)
    p = setup_single_snap_env(tmp_path / "b5_skip_due_hold", min_interval_minutes=10, vault_overrides={"every_minutes": 60})
    (p["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    assert _run_snap(p, now_ts=t0, pct_faults={"desktop": {"report_rc": 1}}).returncode == 0
    st1 = read_json(p["host_state"])
    old_id = st1["pending_report"]["run_id"]
    snap1 = next(iter(st1["snapshots"]))

    assert subprocess.run(
        [FAKEZFS_BIN, "release", "vault", f"vault/sources/desktop@{snap1}"],
        env={"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(p["zfs_state"])},
        check=False,
    ).returncode == 0

    p["pct_log"].write_text("", encoding="utf-8")
    r2 = _run_snap(p, now_ts=t0 + 15 * 60)
    assert r2.returncode != 0, "B5 regression: skipped_not_due round missed missing live vault hold!"
    calls = _pct_calls(p)
    assert not any(c["subcmd"] == "sync" for c in calls), f"Must not invoke sync on inconsistency: {calls}"
    rep2 = read_json(p["report_path"])
    assert rep2["status"] == "failed" and rep2["ok"] is False and rep2["run_id"] != old_id
    assert read_json(p["host_state"])["pending_report"] is None

    # Subcase B: out-of-band tampered codevault:age_clock on would-be skipped_not_due round (+15m)
    p2 = setup_single_snap_env(tmp_path / "b5_skip_due_age", min_interval_minutes=10, vault_overrides={"every_minutes": 60})
    (p2["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    assert _run_snap(p2, now_ts=t0).returncode == 0
    snap_a = next(iter(read_json(p2["host_state"])["snapshots"]))

    assert subprocess.run(
        [FAKEZFS_BIN, "set", "codevault:age_clock=999999", f"vault/sources/desktop@{snap_a}"],
        env={"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(p2["zfs_state"])},
        check=False,
    ).returncode == 0

    p2["pct_log"].write_text("", encoding="utf-8")
    r_age = _run_snap(p2, now_ts=t0 + 15 * 60)
    assert r_age.returncode != 0, "B5 regression: tampered codevault:age_clock was NOT detected!"
    assert not any(c["subcmd"] == "sync" for c in _pct_calls(p2))
    rep_age = read_json(p2["report_path"])
    assert rep_age["status"] == "failed" and rep_age["ok"] is False


# ---------------------------------------------------------------------------
# B5: UTC unique snapshot naming, DST fall-back, collision guard, and legacy compat
# ---------------------------------------------------------------------------


def test_b5_utc_unique_naming_dst_fallback_collision_guard_and_legacy_compat(tmp_path: Path) -> None:
    """B5-3:
    1) DST fall-back under TZ=America/New_York: 2026-11-01 01:30:00 EDT (05:30:00Z) and
       2026-11-01 01:30:00 EST (06:30:00Z) both format to local `01:30:00`.
       New UTC unique naming `code-YYYYmmddTHHMMSSZ-<run_id[:8]>` produces distinct names and NEVER
       overwrites the first snapshot's record (even if first snapshot was renamed out-of-band!).
    2) Forced name collision in state or ZFS fails closed in `create_snapshot_only` without overwriting.
    3) Legacy `code-YYYYmmdd-HHMMSS` snapshots remain compatible in list, verify, and retention pruning.
    """
    # 2026-11-01 01:30:00 EDT = 2026-11-01T05:30:00Z; 1h later 01:30:00 EST = 2026-11-01T06:30:00Z
    t_edt = 1793511000
    t_est = 1793514600
    tz_env = {"TZ": "America/New_York"}

    # 1a) Normal DST fall-back: two snapshots at identical local time 01:30:00 get unique UTC names!
    p = setup_single_snap_env(tmp_path / "b5_dst_normal", min_interval_minutes=10, vault_overrides={"every_minutes": 20})
    (p["remote_data"] / "projects" / "app.py").write_text("dst_v1\n", encoding="utf-8")
    r1 = _run_snap(p, now_ts=t_edt, extra_env=tz_env)
    assert r1.returncode == 0, r1.stderr
    st1 = read_json(p["host_state"])
    s1_name = next(iter(st1["snapshots"]))
    s1_rec = st1["snapshots"][s1_name]
    assert UTC_SNAP_RE.fullmatch(s1_name), f"B5 regression: snapshot name {s1_name!r} is not UTC+run_id8 format!"
    assert s1_name == f"code-20261101T053000Z-{s1_rec['run_id'][:8]}"

    (p["remote_data"] / "projects" / "app.py").write_text("dst_v2\n", encoding="utf-8")
    r2 = _run_snap(p, now_ts=t_est, extra_env=tz_env)
    assert r2.returncode == 0, r2.stderr
    st2 = read_json(p["host_state"])
    assert len(st2["snapshots"]) == 2
    s2_name = [n for n in st2["snapshots"] if n != s1_name][0]
    s2_rec = st2["snapshots"][s2_name]
    assert s2_name == f"code-20261101T063000Z-{s2_rec['run_id'][:8]}"
    assert st2["snapshots"][s1_name]["guid"] == s1_rec["guid"]

    # 1b) Exact review-snap14 B5 DST attack: rename s1 out-of-band while state still holds s1, then run at t_est!
    p_atk = setup_single_snap_env(tmp_path / "b5_dst_attack", min_interval_minutes=10, vault_overrides={"every_minutes": 20})
    (p_atk["remote_data"] / "projects" / "app.py").write_text("atk_v1\n", encoding="utf-8")
    assert _run_snap(p_atk, now_ts=t_edt, extra_env=tz_env).returncode == 0
    st_atk1 = read_json(p_atk["host_state"])
    atk_s1 = next(iter(st_atk1["snapshots"]))
    atk_guid1 = st_atk1["snapshots"][atk_s1]["guid"]

    assert subprocess.run(
        [FAKEZFS_BIN, "rename", f"vault/sources/desktop@{atk_s1}", f"vault/sources/desktop@moved-{atk_s1}"],
        env={"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(p_atk["zfs_state"])},
        check=False,
    ).returncode == 0

    (p_atk["remote_data"] / "projects" / "app.py").write_text("atk_v2\n", encoding="utf-8")
    r_atk2 = _run_snap(p_atk, now_ts=t_est, extra_env=tz_env)
    assert r_atk2.returncode != 0, "B5 regression: renamed snapshot + DST duplicate local time passed!"
    rep_atk2 = read_json(p_atk["report_path"])
    assert rep_atk2["status"] == "failed" and rep_atk2["ok"] is False
    st_atk2 = read_json(p_atk["host_state"])
    assert st_atk2["snapshots"][atk_s1]["guid"] == atk_guid1, "B5 regression: existing GUID was overwritten!"

    # 2) Direct collision guard in `create_snapshot_only`: existing name in state OR ZFS MUST fail!
    snap_mod = load_script_module(Path(_snap_bin()), "snap_b5_coll_mod")
    fixed_rid = "deadbeef" + "1" * 24
    expected_name = "code-20261101T053000Z-deadbeef"
    z_env_old = os.environ.get("FAKEZFS_STATE")
    os.environ["FAKEZFS_STATE"] = str(p["zfs_state"])
    try:
        # 2a) Collision in recorded_snapshots -> refused BEFORE zfs snapshot!
        rec_hit, err_hit = snap_mod.create_snapshot_only(
            FAKEZFS_BIN,
            "vault/sources/desktop",
            t_edt,
            fixed_rid,
            complete=True,
            age_lo=0,
            recorded_snapshots={expected_name: {"name": expected_name, "guid": "KEEP_ME"}},
        )
        assert rec_hit is None and err_hit is not None and "overwrite" in err_hit.lower()

        # 2b) Collision in live ZFS -> refused BEFORE zfs snapshot!
        z_c = fakezfs.load_state(str(p["zfs_state"]))
        fakezfs.add_snapshot(
            z_c,
            "vault/sources/desktop",
            expected_name,
            creation=t_edt,
            guid="G_LIVE_EXIST",
            createtxg=999,
            holds={"vault": t_edt},
            properties={"codevault:complete": "1", "codevault:run_id": fixed_rid, "codevault:age_lo": "0", "codevault:age_clock": "0"},
        )
        fakezfs.save_state(str(p["zfs_state"]), z_c)
        rec_z, err_z = snap_mod.create_snapshot_only(
            FAKEZFS_BIN,
            "vault/sources/desktop",
            t_edt,
            fixed_rid,
            complete=True,
            age_lo=0,
            recorded_snapshots={},
        )
        assert rec_z is None and err_z is not None and "already exists" in err_z.lower()
    finally:
        if z_env_old is None:
            os.environ.pop("FAKEZFS_STATE", None)
        else:
            os.environ["FAKEZFS_STATE"] = z_env_old

    # 3) Legacy `code-YYYYmmdd-HHMMSS` compatibility in list, verify, and retention pruning alongside new UTC snaps!
    p_leg = setup_single_snap_env(tmp_path / "b5_legacy_compat", min_interval_minutes=10)
    (p_leg["remote_data"] / "projects" / "app.py").write_text("leg_fresh\n", encoding="utf-8")
    day = 86400
    t_now = 1797150000
    z_l = fakezfs.load_state(str(p_leg["zfs_state"]))
    leg_expired = "code-20261001-100000"  # old format, age 40d -> MUST be pruned
    leg_recent = "code-20261210-100000"   # old format, age 3d -> MUST be kept & verified
    leg_recs: dict[str, Any] = {}
    for sname, txg, guid, cr, age_v in (
        (leg_expired, 201, "GL1", t_now - 40 * day, 0),
        (leg_recent, 202, "GL2", t_now - 3 * day, 37 * day),
    ):
        fakezfs.add_snapshot(
            z_l,
            "vault/sources/desktop",
            sname,
            creation=cr,
            guid=guid,
            createtxg=txg,
            holds={"vault": cr},
            properties={
                "codevault:complete": "1",
                "codevault:run_id": f"legacy{txg}" + "0" * 23,
                "codevault:age_lo": str(age_v),
                "codevault:age_clock": str(age_v),
            },
        )
        leg_recs[sname] = {
            "name": sname,
            "creation": cr,
            "createtxg": txg,
            "guid": guid,
            "run_id": f"legacy{txg}" + "0" * 23,
            "complete": True,
            "age_lo": age_v,
            "age_clock": age_v,
            "stamp_pending": False,
            "held": True,
        }
    fakezfs.save_state(str(p_leg["zfs_state"]), z_l)
    write_json(
        p_leg["host_state"],
        {
            "snapshots": leg_recs,
            "last_snapshot_creation": t_now - 3 * day,
            "last_snapshot_age_clock": 37 * day,
            "age_clock": {
                "seconds": 40 * day,
                "boot_id": "11111111-2222-3333-4444-555555555555",
                "boottime": (t_now - 1700000000) - 1800,
            },
        },
    )

    r_leg = _run_snap(p_leg, now_ts=t_now)
    assert r_leg.returncode == 0, r_leg.stderr
    rem_leg = [s["name"] for s in fakezfs.load_state(str(p_leg["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]]
    assert leg_expired not in rem_leg, "Expired legacy snapshot should be pruned"
    assert leg_recent in rem_leg, "Recent legacy snapshot should be preserved"
    new_snaps = [n for n in rem_leg if n != leg_recent]
    assert len(new_snaps) == 1 and UTC_SNAP_RE.fullmatch(new_snaps[0]), f"Expected new UTC snapshot, got {new_snaps}"
