"""Host-side ordering and high-water handling of the round record (`status/<name>.json` "report", schema 4).

Covers:
  - a +100 year wall-clock jump then calibration: the record lists snapshots newest-first by createtxg and
    its last_success / last_snapshot are the calibrated snapshot, not the far-future one;
  - a tampered future `codevault:age_clock` on a snapshot cannot poison the host counter or cleanup;
  - a failed dataset `codevault:age_hw` write skips cleanup and records `failed`; a parent's value does not
    leak into a fresh child.

The record is written only for the PVE page; nothing is sent to the computer, so there is no report
sequence (`host_seq` / `codevault:report_hw`) any more.
"""

from __future__ import annotations

import datetime
import subprocess
from pathlib import Path

import fakezfs
from conftest import FAKEZFS_BIN, SYSTEM_DIR, load_script_module, read_json
from test_vault_snap import _run_routed_snap, _setup_routed_env, round_record


def test_r17_jump_100y_then_calibrate_record_ordered_by_createtxg(tmp_path: Path) -> None:
    """1) Normal backup at t0.  2) Wall clock +100 years: snapshot taken, record backed_up.
    3) Wall clock calibrated back: the record is backed_up, lists the calibrated snapshot first (createtxg),
       and last_success / last_snapshot are the calibrated one, not the +100y one."""
    cvc = load_script_module(SYSTEM_DIR / "code_vault_common.py", "cvc_report_order_100y")
    p = _setup_routed_env(tmp_path / "jump_100y_calibrate", min_interval_minutes=10)
    t0 = int(datetime.datetime(2026, 12, 13, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    boot0 = 10_000

    (p["remote_data"] / "projects" / "app.py").write_text("v0_normal\n", encoding="utf-8")
    r0 = _run_routed_snap(p, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)})
    assert r0.returncode == 0, r0.stderr

    (p["remote_data"] / "projects" / "app.py").write_text("v1_future_100y\n", encoding="utf-8")
    t_future = t0 + 100 * 365 * 86400
    r1 = _run_routed_snap(p, now_ts=t_future, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 600)})
    assert r1.returncode == 0, r1.stderr
    rep1 = round_record(p)
    assert rep1["status"] == "backed_up" and rep1["ok"] is True

    (p["remote_data"] / "projects" / "app.py").write_text("v2_calibrated\n", encoding="utf-8")
    t_cal = t0 + 1800
    r2 = _run_routed_snap(p, now_ts=t_cal, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 1800)})
    assert r2.returncode == 0, r2.stderr
    rep2 = round_record(p)
    assert rep2["run_id"] != rep1["run_id"]
    assert rep2["schema_version"] == 4 and "host_seq" not in rep2
    assert rep2["status"] == "backed_up" and rep2["ok"] is True
    assert len(rep2["snapshots"]) == 3
    assert rep2["snapshots"][0]["creation"] == "2026-12-13T10:30:00Z"
    assert rep2["last_success"] == "2026-12-13T10:30:00Z"
    assert rep2["last_snapshot"] == "2026-12-13T10:30:00Z"
    assert cvc.validate_vault_report(rep2, expected_source="desktop")[1] is None
    for retired in ("last_report_seq", "pending_report", "unreachable_since_last_report"):
        assert retired not in read_json(p["host_state"])


def test_r17_2_tampered_future_snapshot_age_clock_cannot_poison_counter_or_prune(
    tmp_path: Path,
) -> None:
    """R17-2 exact reproduction:
    1) Tamper an existing snapshot's `codevault:age_clock` to 40 days; run `--no-prune` -> reports `failed`,
       and MUST NOT advance monotonic age_clock / dataset `codevault:age_hw` to 40 days!
    2) Restore the snapshot's `codevault:age_clock` back to its original value.
    3) Run a normal round -> MUST report `backed_up` and MUST NOT delete the 30-minute-old snapshot!
    Also verifies the dataset `codevault:age_hw` local value, that no `codevault:report_hw` is written, and
    that dataset-to-snapshot inheritance does not interfere with local snapshot `codevault:age_clock`.
    """
    p = _setup_routed_env(tmp_path / "r17_2_poison", min_interval_minutes=10)
    t0 = int(datetime.datetime(2026, 12, 13, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    boot0 = 10_000
    day = 86400
    zfs_env = {"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(p["zfs_state"])}

    # Round 0 & Round 1 (+30m): create S0 (age=0) and S1 (age=1800)
    (p["remote_data"] / "projects" / "app.py").write_text("v0\n", encoding="utf-8")
    assert _run_routed_snap(p, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)}).returncode == 0
    (p["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    assert _run_routed_snap(p, now_ts=t0 + 1800, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 1800)}).returncode == 0

    snaps_init = fakezfs.load_state(str(p["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"]
    assert len(snaps_init) == 2
    s0_name, s1_name = snaps_init[0]["name"], snaps_init[1]["name"]

    # Step 1: Tamper S0's codevault:age_clock to 40 days and run --no-prune
    assert subprocess.run(
        [FAKEZFS_BIN, "set", f"codevault:age_clock={40 * day}", f"vault/sources/desktop@{s0_name}"],
        env=zfs_env,
        check=False,
    ).returncode == 0
    r_np = _run_routed_snap(
        p,
        now_ts=t0 + 2400,
        args=["run", "--source", "desktop", "--no-prune"],
        extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 2400)},
    )
    assert r_np.returncode != 0
    rep_np = round_record(p)
    assert rep_np["status"] == "failed" and rep_np["ok"] is False
    assert read_json(p["host_state"])["age_clock"]["seconds"] == 2400, (
        "R17-2 regression: tampered snapshot age_clock poisoned host age_clock counter!"
    )

    # Step 2: Restore S0's codevault:age_clock back to 0
    assert subprocess.run(
        [FAKEZFS_BIN, "set", "codevault:age_clock=0", f"vault/sources/desktop@{s0_name}"],
        env=zfs_env,
        check=False,
    ).returncode == 0

    # Step 3: Normal round (+1h from S0, +30m from S1) -> MUST succeed and KEEP S0 and S1!
    (p["remote_data"] / "projects" / "app.py").write_text("v2\n", encoding="utf-8")
    r_norm = _run_routed_snap(
        p,
        now_ts=t0 + 3600,
        args=["run", "--source", "desktop"],
        extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 3600)},
    )
    assert r_norm.returncode == 0, r_norm.stderr
    rep_norm = round_record(p)
    assert rep_norm["status"] == "backed_up" and rep_norm["ok"] is True
    z_after = fakezfs.load_state(str(p["zfs_state"]))
    rem_names = [s["name"] for s in z_after["datasets"]["vault/sources/desktop"]["snapshots"]]
    assert s0_name in rem_names and s1_name in rem_names and len(rem_names) == 3, (
        f"R17-2 regression: recent snapshot was falsely pruned! remaining={rem_names}"
    )

    # Verify dataset high-water properties are local non-negative ints, inherited onto snapshots cleanly,
    # and snapshot codevault:age_clock stays local!
    for prop, expected in (("codevault:age_hw", "3600"),):
        g_ds = subprocess.run(
            [FAKEZFS_BIN, "get", "-H", "-p", "-o", "value,source", prop, "vault/sources/desktop"],
            env=zfs_env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert g_ds.stdout.strip() == f"{expected}\tlocal"
        g_sn = subprocess.run(
            [FAKEZFS_BIN, "get", "-H", "-p", "-o", "value,source", prop, f"vault/sources/desktop@{s1_name}"],
            env=zfs_env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert g_sn.stdout.strip() == f"{expected}\tinherited from vault/sources/desktop"
    g_ac = subprocess.run(
        [FAKEZFS_BIN, "get", "-H", "-p", "-o", "value,source", "codevault:age_clock", f"vault/sources/desktop@{s1_name}"],
        env=zfs_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert g_ac.stdout.strip() == "1800\tlocal"
    g_rhw = subprocess.run(
        [FAKEZFS_BIN, "get", "-H", "-p", "-o", "value,source", "codevault:report_hw", "vault/sources/desktop"],
        env=zfs_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert g_rhw.stdout.strip() == "-\t-", "the host no longer keeps a report sequence on the dataset"


def test_r17_dataset_age_hw_write_failure_skips_cleanup_and_records_failed(tmp_path: Path) -> None:
    """Dataset high-water handling:
    A) `codevault:age_hw` write failure -> skips cleanup (0 destroys) AND records `failed` (not partial/backed_up).
    C) A parent dataset's `codevault:age_hw` does NOT contaminate the child source dataset.
    """
    t0 = int(datetime.datetime(2026, 12, 13, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    boot0 = 50_000
    day = 86400

    # --- Subcase A: codevault:age_hw write failure -> NO cleanup, status=failed ---
    p_a = _setup_routed_env(tmp_path / "hw_fail_age", min_interval_minutes=10)
    (p_a["remote_data"] / "projects" / "app.py").write_text("v0\n", encoding="utf-8")
    assert _run_routed_snap(p_a, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)}).returncode == 0
    old_snap = fakezfs.load_state(str(p_a["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][0]["name"]
    # A later point on the same day: it is the day's kept one, so old_snap is expired after 7 days.
    (p_a["remote_data"] / "projects" / "app.py").write_text("v0b\n", encoding="utf-8")
    assert _run_routed_snap(p_a, now_ts=t0 + 3600, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 3600)}).returncode == 0

    # Advance past 35 days so old_snap WOULD be eligible for cleanup, and inject zfs set failure on age_hw!
    z_a = fakezfs.load_state(str(p_a["zfs_state"]))
    z_a["fail_rules"].append(
        {"cmd": "set", "target": "codevault:age_hw", "rc": 1, "stderr": "injected zfs set age_hw failure"}
    )
    fakezfs.save_state(str(p_a["zfs_state"]), z_a)

    (p_a["remote_data"] / "projects" / "app.py").write_text("v1_40d\n", encoding="utf-8")
    r_a = _run_routed_snap(
        p_a,
        now_ts=t0 + 40 * day,
        extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 40 * day)},
    )
    assert r_a.returncode != 0
    z_a_after = fakezfs.load_state(str(p_a["zfs_state"]))
    assert not any(c[0] == "destroy" for c in z_a_after["history"]), "MUST NOT prune when age_hw write fails!"
    snaps_a = [s["name"] for s in z_a_after["datasets"]["vault/sources/desktop"]["snapshots"]]
    assert old_snap in snaps_a and len(snaps_a) == 3
    rep_a = round_record(p_a)
    assert rep_a["status"] == "failed" and rep_a["ok"] is False, rep_a
    assert any("高水位" in e and "不清理" in e for e in rep_a["errors"]), rep_a["errors"]

    # --- Subcase C: Parent dataset properties do NOT contaminate fresh child source dataset ---
    p_c = _setup_routed_env(tmp_path / "hw_parent_isolation", min_interval_minutes=10)
    zfs_env_c = {"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(p_c["zfs_state"])}
    assert subprocess.run(
        [FAKEZFS_BIN, "set", "codevault:age_hw=9999999", "vault/sources"],
        env=zfs_env_c,
        check=False,
    ).returncode == 0
    (p_c["remote_data"] / "projects" / "app.py").write_text("vc0\n", encoding="utf-8")
    r_c = _run_routed_snap(p_c, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)})
    assert r_c.returncode == 0, r_c.stderr
    rep_c = round_record(p_c)
    assert rep_c["status"] == "backed_up" and "host_seq" not in rep_c, rep_c
    assert read_json(p_c["host_state"])["age_clock"]["seconds"] == 0
