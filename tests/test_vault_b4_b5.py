"""Round 17 Part 2 tests for B4 (cleanup hold safety) and B5 (pre-sync consistency check & UTC unique naming).

Covers:
  - B4-1: Expired snapshots with other holds -> skip BEFORE release (ZERO release, ZERO destroy),
          vault hold & held=true preserved, logger records skip, round record stays consistent;
    (Expired = an older point of a day past the last 7 days that is not that day's pick: retention keeps
    every point of the last 7 days and one per older day for ever, so these fixtures put several points
    on one old day.)
  - B4-2: destroy fails after release -> immediately restore & verify vault hold, stop cleanup,
          report failed with reason, state held=true matches live ZFS hold;
  - B4-3: destroy fails AND re-hold fails -> persist held=false (NEVER held=true when ZFS unheld),
          report failed; next round complete_pending_holds retries hold -> recovers to held=true;
  - B5-1: Throttled round with missing live vault hold -> detects BEFORE throttling, does NOT sync,
          writes a NEW failed round record (new run_id) for the PVE page;
  - B5-2: Would-be skipped_not_due round with missing hold OR tampered codevault:age_clock ->
          detects BEFORE sync, does NOT sync, writes a NEW failed round record;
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
from test_vault_snap import _build_snap_env, round_record, setup_single_snap_env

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
    8 points of one day 45 days ago, each holding both `vault` and `keep-audit`; 7 of them are expired
    (the day keeps its latest).  Cleanup MUST check other holds BEFORE releasing `vault` -> ZERO release,
    ZERO destroy, all 8 retain both holds and held=True in host state, logger records skip, record backed_up.
    """
    p = setup_single_snap_env(tmp_path / "b4_other_holds", min_interval_minutes=10)
    (p["remote_data"] / "projects" / "app.py").write_text("fresh\n", encoding="utf-8")
    day = 86400
    t0 = 1797150000

    z = fakezfs.load_state(str(p["zfs_state"]))
    recs: dict[str, Any] = {}
    expired_names: list[str] = []
    for i in range(8):
        sname = f"code-20261001T1{i}0000Z-aaaa{i:04d}"
        expired_names.append(sname)
        cr = t0 - 45 * day + i * 3600
        age_i = i * 3600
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
            "last_snapshot_creation": t0 - 45 * day + 7 * 3600,
            "last_snapshot_age_clock": 7 * 3600,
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

    rep = round_record(p)
    assert rep["status"] == "backed_up" and rep["ok"] is True

    logs = "\n".join(" ".join(entry) for entry in read_logger_lines(p["snap_log"]))
    assert "skip destroy" in logs and "keep-audit" in logs

    # Follow-up round must pass early consistency check cleanly (all vault holds intact!)
    (p["remote_data"] / "projects" / "app.py").write_text("fresh2\n", encoding="utf-8")
    r2 = _run_snap(p, now_ts=t0 + 1800)
    assert r2.returncode == 0, r2.stderr
    assert round_record(p)["status"] == "backed_up"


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
        (s_old1, 101, "GD1", t0 - 45 * day, 0),           # expired: s_old2 is its day's latest
        (s_old2, 102, "GD2", t0 - 45 * day + 3600, 3600),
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
            "last_snapshot_creation": t0 - 45 * day + 3600,
            "last_snapshot_age_clock": 3600,
            "age_clock": {
                "seconds": 45 * day,
                "boot_id": "11111111-2222-3333-4444-555555555555",
                "boottime": (t0 - 1700000000) - 1800,
            },
        },
    )

    r = _run_snap(p, now_ts=t0)
    assert r.returncode != 0
    rep = round_record(p)
    assert rep["status"] == "failed" and rep["ok"] is False and rep["errors"]

    z_after = fakezfs.load_state(str(p["zfs_state"]))
    snaps_map = {s["name"]: s for s in z_after["datasets"]["vault/sources/desktop"]["snapshots"]}
    st_after = read_json(p["host_state"])
    assert s_old1 in snaps_map and s_old2 in snaps_map
    assert "vault" in snaps_map[s_old1]["holds"], "B4 regression: s_old1 left unheld after destroy failure!"
    assert st_after["snapshots"][s_old1]["held"] is True
    assert "vault" in snaps_map[s_old2]["holds"]
    assert st_after["snapshots"][s_old2]["held"] is True

    # Clear destroy fail rule -> next round sees consistent held state and deletes the expired one only.
    z_after["fail_rules"] = []
    fakezfs.save_state(str(p["zfs_state"]), z_after)
    (p["remote_data"] / "projects" / "app.py").write_text("v2\n", encoding="utf-8")
    r2 = _run_snap(p, now_ts=t0 + 1800)
    assert r2.returncode == 0, r2.stderr
    assert round_record(p)["status"] == "backed_up"
    left = {s["name"] for s in fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]}
    assert s_old1 not in left and s_old2 in left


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
    # s_keep is the same day's latest point, so s_old is expired (older days keep one point each).
    s_keep = "code-20261001T110000Z-cccc0002"
    fakezfs.add_snapshot(
        z,
        "vault/sources/desktop",
        s_keep,
        creation=cr_old + 3600,
        guid="GDRF2",
        createtxg=102,
        holds={"vault": cr_old + 3600},
        properties={
            "codevault:complete": "1",
            "codevault:run_id": "cccc0002" + "0" * 24,
            "codevault:age_lo": "3600",
            "codevault:age_clock": "3600",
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
                },
                s_keep: {
                    "name": s_keep,
                    "creation": cr_old + 3600,
                    "createtxg": 102,
                    "guid": "GDRF2",
                    "run_id": "cccc0002" + "0" * 24,
                    "complete": True,
                    "age_lo": 3600,
                    "age_clock": 3600,
                    "stamp_pending": False,
                    "held": True,
                },
            },
            "last_snapshot_creation": cr_old + 3600,
            "last_snapshot_age_clock": 3600,
            "age_clock": {
                "seconds": 45 * day,
                "boot_id": "11111111-2222-3333-4444-555555555555",
                "boottime": (t0 - 1700000000) - 1800,
            },
        },
    )

    r1 = _run_snap(p, now_ts=t0)
    assert r1.returncode != 0
    rep1 = round_record(p)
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
    assert round_record(p)["status"] == "backed_up"


# ---------------------------------------------------------------------------
# B5: Pre-sync consistency check on throttled / skipped_not_due rounds
# ---------------------------------------------------------------------------


def test_b5_throttled_round_detects_missing_hold_and_writes_a_new_failed_record(tmp_path: Path) -> None:
    """B5-1:
    1) Round 1 succeeds (backed_up record).
    2) Out-of-band `zfs release vault` removes the hold on the historical snapshot.
    3) Round 2 (THROTTLED: within min_interval_minutes) MUST detect the inconsistency BEFORE throttling,
       NOT invoke sync, and write a NEW failed round record (new run_id).
    4) Round 3 (same ongoing inconsistency) MUST still fail and still not sync.
    """
    t0 = 1797150000
    p = setup_single_snap_env(tmp_path / "b5_throttle", min_interval_minutes=10)
    (p["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    r1 = _run_snap(p, now_ts=t0)
    assert r1.returncode == 0, r1.stderr
    rep1 = round_record(p)
    assert rep1["status"] == "backed_up"
    orig_snap = next(iter(read_json(p["host_state"])["snapshots"]))

    # Out-of-band release of vault hold!
    assert subprocess.run(
        [FAKEZFS_BIN, "release", "vault", f"vault/sources/desktop@{orig_snap}"],
        env={"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(p["zfs_state"])},
        check=False,
    ).returncode == 0

    # Round 2: ONLY +120s (< min_interval_minutes=10m -> would be THROTTLED!).
    p["pct_log"].write_text("", encoding="utf-8")
    r2 = _run_snap(p, now_ts=t0 + 120)
    assert r2.returncode != 0, "B5 regression: throttled round missed missing live vault hold!"
    calls_r2 = _pct_calls(p)
    assert not any(c["subcmd"] == "sync" for c in calls_r2), f"Must not sync on inconsistency: {calls_r2}"
    rep2 = round_record(p)
    assert rep2["status"] == "failed" and rep2["ok"] is False, f"B5 regression: no failed record! rep={rep2}"
    assert rep2["run_id"] != rep1["run_id"], "the failed record MUST have a new run_id"

    # Round 3 (+240s, SAME ongoing inconsistency): still exits non-zero and still runs nothing in the container.
    p["pct_log"].write_text("", encoding="utf-8")
    r3 = _run_snap(p, now_ts=t0 + 240)
    assert r3.returncode != 0
    assert _pct_calls(p) == [], f"an ongoing inconsistency runs nothing in the container: {_pct_calls(p)}"
    assert round_record(p)["status"] == "failed"


def test_b5_skipped_not_due_round_detects_missing_hold_and_age_clock_tampering(tmp_path: Path) -> None:
    """B5-2:
    When past host `min_interval_minutes` (10m) but within client `every_minutes` (60m) — i.e., a round that
    would normally return `skipped_not_due` — early consistency verification MUST catch:
      A) missing live `vault` hold -> fail, ZERO sync, NEW failed round record;
      B) out-of-band tampered `codevault:age_clock` -> fail, ZERO sync, NEW failed round record.
    """
    t0 = 1797150000

    # Subcase A: missing live vault hold on would-be skipped_not_due round (+15m < 60m every_minutes)
    p = setup_single_snap_env(tmp_path / "b5_skip_due_hold", min_interval_minutes=10, vault_overrides={"every_minutes": 60})
    (p["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    assert _run_snap(p, now_ts=t0).returncode == 0
    st1 = read_json(p["host_state"])
    old_id = round_record(p)["run_id"]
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
    rep2 = round_record(p)
    assert rep2["status"] == "failed" and rep2["ok"] is False and rep2["run_id"] != old_id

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
    rep_age = round_record(p2)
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
    rep_atk2 = round_record(p_atk)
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
    leg_expired = "code-20261001-100000"  # old format, age 40d, not its day's latest -> MUST be pruned
    leg_day_pick = "code-20261001-110000"  # old format, the same old day's latest -> kept for ever
    leg_recent = "code-20261210-100000"   # old format, age 3d -> MUST be kept & verified
    leg_recs: dict[str, Any] = {}
    for sname, txg, guid, cr, age_v in (
        (leg_expired, 201, "GL1", t_now - 40 * day, 0),
        (leg_day_pick, 202, "GL3", t_now - 40 * day + 3600, 3600),
        (leg_recent, 203, "GL2", t_now - 3 * day, 37 * day),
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
    assert leg_day_pick in rem_leg, "An old day's latest legacy snapshot is kept for ever"
    new_snaps = [n for n in rem_leg if n not in (leg_recent, leg_day_pick)]
    assert len(new_snaps) == 1 and UTC_SNAP_RE.fullmatch(new_snaps[0]), f"Expected new UTC snapshot, got {new_snaps}"
