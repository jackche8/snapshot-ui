"""Round 17 Part 3 tests for monotonic report ordering (`host_seq`, `schema_version=3`, createtxg list order).

Covers:
  - Cross-layer scenario 1 (host -> agent -> UI parse & health):
      wall clock jumps +100y (host backed_up, UI shows clock anomaly), then calibrated back ->
      next normal round is accepted by real agent WITHOUT removing vault.json, last_success &
      last_snapshot reflect the calibrated snapshot (newest by createtxg), and UI recovers to `ok`!
  - Cross-layer scenario 2 (host -> agent -> UI parse & health):
      wall clock rolls back 1 day -> report is accepted directly by real agent via monotonic host_seq,
      snapshots[] ordered newest-to-oldest by createtxg, and UI validates & parses cleanly.
  - Direct agent `host_seq` ordering rules:
      schema_version=3 required (2 rejected), host_seq > prev accepted even when host_time goes backwards,
      host_seq == prev & same run_id accepted (retry), host_seq == prev & different run_id rejected,
      host_seq < prev rejected (state-loss rebuild) and auto-recovers once host_seq catches up,
      backed_up last_success matches first complete entry in snapshots[] by list order.
"""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import fakezfs
from conftest import (
    AGENT_BIN,
    CODE_VAULT_SNAP_BIN,
    FAKELOGGER_BIN,
    FAKEZFS_BIN,
    PROJECT_ROOT,
    SYSTEM_DIR,
    read_json,
    write_json,
)
from test_vault_snap import _build_snap_env, setup_single_snap_env
from test_vault_sync import DEFAULT_VAULT_CFG, make_v2_report

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _sys_dir() -> Path:
    override = os.environ.get("TEST_SYSTEM_DIR_OVERRIDE")
    return Path(override) if override else SYSTEM_DIR


def _load_agent_compile_exec(agent_path: Path) -> dict[str, Any]:
    """Load zfs-vault-agent via compile+exec so system/__pycache__ is NEVER created."""
    source = agent_path.read_text(encoding="utf-8")
    ns: dict[str, Any] = {"__name__": "zfs_vault_agent_r17_p3", "__file__": str(agent_path)}
    exec(compile(source, str(agent_path), "exec"), ns)
    return ns


def _setup_routed_env(tmp_path: Path, **kwargs: Any) -> dict[str, Any]:
    p = setup_single_snap_env(tmp_path, **kwargs)
    sdir = _sys_dir()
    cfg = read_json(p["snap_cfg"])
    cfg["container_sync_bin"] = str(sdir / "code-vault-sync")
    write_json(p["snap_cfg"], cfg)
    return p


def _run_routed_snap(
    p: dict[str, Any],
    *,
    now_ts: int,
    args: list[str] | None = None,
    pct_faults: dict[str, dict[str, Any]] | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    sdir = _sys_dir()
    merged = {"TEST_AGENT_BIN": str(sdir / "zfs-vault-agent")}
    if extra_env:
        merged.update(extra_env)
    env = _build_snap_env(p, now_ts=now_ts, pct_faults=pct_faults, extra_env=merged)
    snap_bin = str(sdir / "code-vault-snap") if os.environ.get("TEST_SYSTEM_DIR_OVERRIDE") else CODE_VAULT_SNAP_BIN
    return subprocess.run(
        [sys.executable, snap_bin, *(args or [])],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )


def _bind_ui_agent(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Point snapshot_ui.vault at the active zfs-vault-agent via compile+exec (in-memory only, no __pycache__)."""
    from snapshot_ui import contract, vault as ui_vault

    sdir = _sys_dir()
    if os.environ.get("TEST_SYSTEM_DIR_OVERRIDE"):
        mod = contract.load_script(sdir / "zfs-vault-agent", "zfs_vault_agent_r17_override")
        monkeypatch.setattr(ui_vault, "vault_agent", lambda: mod)
    else:
        contract.vault_agent.cache_clear()
    return ui_vault


# ---------------------------------------------------------------------------
# Cross-layer Scenario 1: +100y jump -> clock anomaly -> calibrate back -> UI ok
# ---------------------------------------------------------------------------


def test_r17_cross_layer_jump_100y_then_calibrate_recovers_ui_to_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cross-layer Scenario 1 (host -> real agent -> read-only snapshot_ui.vault):
    1) Normal backup at t0 -> UI verdict=ok.
    2) Wall clock jumps +100 years -> host takes snapshot & reports backed_up (2 snaps kept),
       real agent accepts, UI reports verdict=clock (时钟异常).
    3) Wall clock calibrated back to normal (t0 + 1800) WITHOUT removing vault.json ->
       next normal round is ACCEPTED by real agent (host_seq increased), snapshots[] ordered by
       createtxg (newest calibrated snap first), last_success & last_snapshot == t_cal,
       and UI recovers immediately to verdict=ok (state=on), NOT clock!
    """
    from snapshot_ui.settings import Settings

    ui_vault = _bind_ui_agent(monkeypatch)
    sdir = _sys_dir()
    p = _setup_routed_env(tmp_path / "jump_100y_calibrate", min_interval_minutes=10)
    settings = Settings(vault_path=str(p["report_path"]), vault_request_dir=str(tmp_path / "req-none"))
    cfg_vault = {"source_name": "desktop", "every_minutes": 20}

    t0 = int(datetime.datetime(2026, 12, 13, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    boot0 = 10_000

    # Round 0: normal
    (p["remote_data"] / "projects" / "app.py").write_text("v0_normal\n", encoding="utf-8")
    r0 = _run_routed_snap(p, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)})
    assert r0.returncode == 0, r0.stderr
    lay0 = ui_vault.layer(settings, now=t0 + 60, cfg_vault=cfg_vault)
    assert lay0["verdict"] == "ok" and lay0["state"] == "on", lay0

    # Round 1: wall clock jumps +100 years, monotonic boottime +600s
    (p["remote_data"] / "projects" / "app.py").write_text("v1_future_100y\n", encoding="utf-8")
    t_future = t0 + 100 * 365 * 86400
    r1 = _run_routed_snap(p, now_ts=t_future, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 600)})
    assert r1.returncode == 0, r1.stderr
    rep1 = read_json(p["report_path"])
    assert rep1["status"] == "backed_up" and rep1["ok"] is True
    lay1 = ui_vault.layer(settings, now=t0 + 660, cfg_vault=cfg_vault)
    assert lay1["verdict"] == "clock" and lay1["state"] == "error", lay1

    # Round 2: wall clock calibrated back to t0 + 1800, boottime +1800s; DO NOT delete vault.json!
    (p["remote_data"] / "projects" / "app.py").write_text("v2_calibrated\n", encoding="utf-8")
    t_cal = t0 + 1800
    r2 = _run_routed_snap(p, now_ts=t_cal, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 1800)})
    assert r2.returncode == 0, r2.stderr

    rep2 = read_json(p["report_path"])
    assert rep2["run_id"] != rep1["run_id"], (
        "Agent rejected calibrated report (stuck on old +100y vault.json)!"
    )
    assert rep1.get("schema_version") == 3 and rep1.get("host_seq") == 600
    assert rep2["schema_version"] == 3 and rep2["host_seq"] == 1800
    assert rep2["status"] == "backed_up" and rep2["ok"] is True
    assert read_json(p["host_state"])["pending_report"] is None
    assert len(rep2["snapshots"]) == 3
    # snapshots[0] is the calibrated snapshot (newest by createtxg), NOT the +100y snapshot!
    assert rep2["snapshots"][0]["creation"] == "2026-12-13T10:30:00Z"
    assert rep2["last_success"] == "2026-12-13T10:30:00Z"
    assert rep2["last_snapshot"] == "2026-12-13T10:30:00Z"

    # compile+exec agent validation & read-only UI layer() verdict == ok!
    agent_ns = _load_agent_compile_exec(sdir / "zfs-vault-agent")
    assert agent_ns["validate_vault_report"](rep2, expected_source="desktop")[1] is None
    assert ui_vault.invalid(rep2, "desktop") is None
    lay2 = ui_vault.layer(settings, now=t_cal + 60, cfg_vault=cfg_vault)
    assert lay2["verdict"] == "ok" and lay2["state"] == "on", (
        f"UI still stuck in non-ok verdict after calibration: {lay2}"
    )
    assert not (SYSTEM_DIR / "__pycache__").exists()


# ---------------------------------------------------------------------------
# Cross-layer Scenario 2: wall clock rolled back 1 day -> report accepted & UI parses
# ---------------------------------------------------------------------------


def test_r17_cross_layer_wall_clock_rollback_1d_report_accepted_by_agent_and_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cross-layer Scenario 2 (host -> real agent -> read-only snapshot_ui.vault):
    After a normal report at t0, PVE wall clock rolls back 1 full day (t0 - 86400) while
    monotonic boottime advances +1200s. Real zfs-vault-agent MUST accept the new report
    directly via host_seq (1200 > 0), with snapshots[] ordered by createtxg and UI parse succeeding.
    """
    from snapshot_ui.settings import Settings

    ui_vault = _bind_ui_agent(monkeypatch)
    sdir = _sys_dir()
    p = _setup_routed_env(tmp_path / "rollback_1d", min_interval_minutes=10)
    settings = Settings(vault_path=str(p["report_path"]), vault_request_dir=str(tmp_path / "req-none"))
    cfg_vault = {"source_name": "desktop", "every_minutes": 20}

    t0 = int(datetime.datetime(2026, 12, 13, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    t_rb = t0 - 86400  # 1 day earlier: 2026-12-12T10:00:00Z
    boot0 = 20_000

    # Round 0 at t0
    (p["remote_data"] / "projects" / "app.py").write_text("v0\n", encoding="utf-8")
    r0 = _run_routed_snap(p, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)})
    assert r0.returncode == 0, r0.stderr
    rep0 = read_json(p["report_path"])
    assert rep0["status"] == "backed_up"

    # Round 1: wall clock rolled back 1 day, boottime +1200s -> MUST be accepted directly!
    (p["remote_data"] / "projects" / "app.py").write_text("v1_rb1d\n", encoding="utf-8")
    r1 = _run_routed_snap(p, now_ts=t_rb, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 1200)})
    assert r1.returncode == 0, r1.stderr

    rep1 = read_json(p["report_path"])
    assert rep1["run_id"] != rep0["run_id"], "Agent rejected 1-day rollback report!"
    assert rep0.get("schema_version") == 3 and rep0.get("host_seq") == 0
    assert rep1["schema_version"] == 3 and rep1["host_seq"] == 1200
    assert rep1["status"] == "backed_up" and rep1["ok"] is True
    assert read_json(p["host_state"])["pending_report"] is None
    assert len(rep1["snapshots"]) == 2
    assert rep1["snapshots"][0]["creation"] == "2026-12-12T10:00:00Z"
    assert rep1["snapshots"][1]["creation"] == "2026-12-13T10:00:00Z"
    assert rep1["last_success"] == "2026-12-12T10:00:00Z"
    assert rep1["last_snapshot"] == "2026-12-12T10:00:00Z"

    agent_ns = _load_agent_compile_exec(sdir / "zfs-vault-agent")
    assert agent_ns["validate_vault_report"](rep1, expected_source="desktop")[1] is None
    assert ui_vault.invalid(rep1, "desktop") is None
    parsed = ui_vault.parse(rep1)
    assert parsed["status"] == "backed_up" and parsed["ok"] is True
    assert parsed["last_success"] == t_rb and parsed["last_snapshot"] == t_rb
    # When local PC clock matches t_rb (e.g. PVE had been 1 day fast and was corrected to real time t_rb),
    # UI verdict is immediately `ok`!
    lay = ui_vault.layer(settings, now=t_rb + 60, cfg_vault=cfg_vault)
    assert lay["verdict"] == "ok" and lay["state"] == "on", lay
    assert not (SYSTEM_DIR / "__pycache__").exists()


# ---------------------------------------------------------------------------
# Direct agent host_seq rules: ordering, idempotent retry, state-loss catchup
# ---------------------------------------------------------------------------


def test_r17_agent_host_seq_ordering_retry_and_state_loss_catchup(tmp_path: Path) -> None:
    """Verify real zfs-vault-agent host_seq acceptance/rejection rules directly:
    - schema_version=2 rejected;
    - host_seq > prev accepted even with earlier host_time;
    - host_seq == prev with same run_id accepted (idempotent retry);
    - host_seq == prev with different run_id rejected;
    - host_seq < prev (e.g. after host state loss rebuild) rejected, then auto-recovers once host_seq > prev;
    - backed_up last_success checked against FIRST complete entry in snapshots[] (list order, not max).
    """
    sdir = _sys_dir()
    agent_bin = str(sdir / "zfs-vault-agent") if os.environ.get("TEST_SYSTEM_DIR_OVERRIDE") else AGENT_BIN
    cfg_path = tmp_path / "config.json"
    report_path = tmp_path / "vault.json"
    log_path = tmp_path / "agent.jsonl"
    write_json(
        cfg_path,
        {
            "dirs": ["/data"],
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
            "vault": {**DEFAULT_VAULT_CFG, "source_name": "desktop"},
        },
    )

    def send(rep: dict[str, Any]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [agent_bin],
            input=json.dumps(rep, separators=(",", ":")) + "\n",
            env={
                "PATH": "/usr/bin:/bin",
                "SSH_ORIGINAL_COMMAND": "report",
                "ZFS_AUTOSNAP_CONFIG": str(cfg_path),
                "ZFS_VAULT_REPORT": str(report_path),
                "ZFS_VAULT_REQUEST_FILE": str(tmp_path / "req"),
                "LOGGER_BIN": FAKELOGGER_BIN,
                "FAKELOGGER_LOG": str(log_path),
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )

    # 1) schema_version=2 rejected
    v2_rep = {**make_v2_report(run_id="run_v2_old", host_seq=100), "schema_version": 2}
    assert send(v2_rep).returncode == 2
    assert not report_path.exists()

    # 2) Initial v3 report with host_seq=1000 (future year 2126 host_time)
    r_fut = make_v2_report(
        run_id="run_seq_1000",
        host_time="2126-12-13T10:00:00Z",
        host_seq=1000,
        last_success="2126-12-13T10:00:00Z",
        last_snapshot="2126-12-13T10:00:00Z",
        snapshots=[{"name": "code-21261213T100000Z-aaaa0001", "creation": "2126-12-13T10:00:00Z", "complete": True}],
    )
    assert send(r_fut).returncode == 0
    assert read_json(report_path)["host_seq"] == 1000

    # 3) Equal host_seq + SAME run_id -> accepted (retry)
    assert send(r_fut).returncode == 0

    # 4) Equal host_seq + DIFFERENT run_id -> rejected
    r_eq_diff = make_v2_report(run_id="run_seq_1000_diff", host_time="2126-12-13T11:00:00Z", host_seq=1000)
    assert send(r_eq_diff).returncode == 2

    # 5) Lower host_seq (e.g., state lost & rebuilt to 600 < 1000) -> rejected temporarily
    r_lower = make_v2_report(run_id="run_seq_600", host_time="2126-12-14T10:00:00Z", host_seq=600)
    assert send(r_lower).returncode == 2
    assert read_json(report_path)["run_id"] == "run_seq_1000"

    # 6) host_seq catches up to 1200 > 1000, WITH 2026 host_time (100 years earlier!) and 2026 snap first in list ->
    #    ACCEPTED, while passing list-order first-complete rule!
    r_catchup = make_v2_report(
        run_id="run_seq_1200",
        host_time="2026-12-13T10:30:00Z",
        host_seq=1200,
        last_success="2026-12-13T10:30:00Z",
        last_snapshot="2026-12-13T10:30:00Z",
        snapshots=[
            {"name": "code-20261213T103000Z-bbbb0002", "creation": "2026-12-13T10:30:00Z", "complete": True},
            {"name": "code-21261213T100000Z-aaaa0001", "creation": "2126-12-13T10:00:00Z", "complete": True},
        ],
    )
    assert send(r_catchup).returncode == 0
    assert read_json(report_path)["run_id"] == "run_seq_1200"
    assert read_json(report_path)["host_seq"] == 1200

    # 7) backed_up where last_success matches MAX creation (2126) instead of FIRST complete (2026) -> REJECTED!
    r_bad_order = {**r_catchup, "run_id": "run_seq_1300", "host_seq": 1300, "last_success": "2126-12-13T10:00:00Z"}
    assert send(r_bad_order).returncode == 2
    assert read_json(report_path)["run_id"] == "run_seq_1200"


# ---------------------------------------------------------------------------
# last_report_seq edge cases: reboot first-round failure & unreadable clock reports
# ---------------------------------------------------------------------------


def test_r17_reboot_first_round_failed_report_accepted_by_agent_and_ui_shows_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After PVE reboots (boot_id changes, age_clock does NOT advance), the very first round's
    failed report MUST receive host_seq = max(current_age_sec, last_report_seq + 1), be accepted
    immediately by real zfs-vault-agent, and make snapshot_ui.vault.layer() report verdict='failed'
    (NEVER staying on the pre-reboot backed_up report!).
    """
    from snapshot_ui.settings import Settings

    ui_vault = _bind_ui_agent(monkeypatch)
    p = _setup_routed_env(tmp_path / "reboot_first_fail", min_interval_minutes=10)
    settings = Settings(vault_path=str(p["report_path"]), vault_request_dir=str(tmp_path / "req-none"))
    cfg_vault = {"source_name": "desktop", "every_minutes": 20}

    t0 = int(datetime.datetime(2026, 12, 13, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    boot0 = 10_000

    # Round 0 & 1 before reboot -> vault.json holds backed_up with host_seq=1200
    (p["remote_data"] / "projects" / "app.py").write_text("v0\n", encoding="utf-8")
    assert _run_routed_snap(p, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)}).returncode == 0
    (p["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    assert _run_routed_snap(p, now_ts=t0 + 1200, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 1200)}).returncode == 0

    rep_pre = read_json(p["report_path"])
    assert rep_pre["status"] == "backed_up" and rep_pre["host_seq"] == 1200
    assert ui_vault.layer(settings, now=t0 + 1260, cfg_vault=cfg_vault)["verdict"] == "ok"

    # Reboot: change boot_id & reset boottime, AND trigger a failure on the very first round (missing live vault hold)
    p["boot_id_file"].write_text("99999999-aaaa-bbbb-cccc-dddddddddddd\n", encoding="utf-8")
    snap_name = next(iter(read_json(p["host_state"])["snapshots"]))
    assert subprocess.run(
        [FAKEZFS_BIN, "release", "vault", f"vault/sources/desktop@{snap_name}"],
        env={"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(p["zfs_state"])},
        check=False,
    ).returncode == 0

    r_fail = _run_routed_snap(p, now_ts=t0 + 1800, extra_env={"CODE_VAULT_BOOTTIME": "300"})
    assert r_fail.returncode != 0

    # Real zfs-vault-agent MUST have accepted the post-reboot failed report immediately!
    rep_post = read_json(p["report_path"])
    assert rep_post["status"] == "failed" and rep_post["ok"] is False, (
        f"Post-reboot failed report rejected by agent; UI would still show stale {rep_post['status']!r}!"
    )
    assert rep_post["host_seq"] == 1201
    assert rep_post["run_id"] != rep_pre["run_id"]
    st_post = read_json(p["host_state"])
    assert st_post["age_clock"]["seconds"] == 1200
    assert st_post["last_report_seq"] == 1201
    assert st_post["pending_report"] is None

    # UI layer() MUST judge failed (error), NOT ok!
    lay_post = ui_vault.layer(settings, now=t0 + 1860, cfg_vault=cfg_vault)
    assert lay_post["verdict"] == "failed" and lay_post["state"] == "error", lay_post


def test_r17_unreadable_age_clock_two_consecutive_reports_both_accepted_by_agent(
    tmp_path: Path,
) -> None:
    """When boottime/boot_id is unreadable (age_clock cannot advance), two consecutive rounds
    producing new reports MUST both increment host_seq via last_report_seq and BOTH be accepted
    by real zfs-vault-agent; also verifies last_report_seq persists even if report delivery fails.
    """
    p = _setup_routed_env(tmp_path / "unreadable_two_reports", min_interval_minutes=10)
    t0 = int(datetime.datetime(2026, 12, 13, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    boot0 = 50_000

    # Round 0: normal backed_up (host_seq=0)
    (p["remote_data"] / "projects" / "app.py").write_text("v0\n", encoding="utf-8")
    assert _run_routed_snap(p, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)}).returncode == 0
    rep0 = read_json(p["report_path"])
    assert rep0["status"] == "backed_up" and rep0["host_seq"] == 0

    # Round 1: unreadable boottime -> age_clock stays 0, stamp_pending=True, host_seq=1 -> ACCEPTED by real agent!
    (p["remote_data"] / "projects" / "app.py").write_text("v1_unr\n", encoding="utf-8")
    r1 = _run_routed_snap(p, now_ts=t0 + 1200, extra_env={"CODE_VAULT_BOOTTIME": "not_a_float"})
    assert r1.returncode != 0
    rep1 = read_json(p["report_path"])
    assert rep1["status"] == "failed" and rep1["run_id"] != rep0["run_id"], (
        f"1st unreadable-clock report rejected by agent! vault.json={rep1}"
    )
    assert rep1["host_seq"] == 1
    assert read_json(p["host_state"])["last_report_seq"] == 1
    assert read_json(p["host_state"])["pending_report"] is None

    # Round 2: missing boot_id -> age_clock stays 0, stamp_pending=True, host_seq=2 -> ALSO ACCEPTED by real agent!
    (p["remote_data"] / "projects" / "app.py").write_text("v2_unr\n", encoding="utf-8")
    r2 = _run_routed_snap(
        p,
        now_ts=t0 + 2400,
        extra_env={
            "CODE_VAULT_BOOTTIME": str(boot0 + 2400),
            "CODE_VAULT_BOOT_ID_PATH": str(tmp_path / "missing_boot_id"),
        },
    )
    assert r2.returncode != 0
    rep2 = read_json(p["report_path"])
    assert rep2["status"] == "failed" and rep2["run_id"] != rep1["run_id"], (
        f"2nd unreadable-clock report rejected by agent! vault.json={rep2}"
    )
    assert rep2["host_seq"] == 2
    assert read_json(p["host_state"])["last_report_seq"] == 2
    assert read_json(p["host_state"])["pending_report"] is None

    # Round 3: unreadable clock AND delivery fails -> last_report_seq=3 MUST still be persisted on disk!
    (p["remote_data"] / "projects" / "app.py").write_text("v3_unr_fail_deliv\n", encoding="utf-8")
    r3 = _run_routed_snap(
        p,
        now_ts=t0 + 3600,
        pct_faults={"desktop": {"report_rc": 1}},
        extra_env={"CODE_VAULT_BOOTTIME": "not_a_float"},
    )
    assert r3.returncode != 0
    st3 = read_json(p["host_state"])
    assert st3["last_report_seq"] == 3
    assert st3["pending_report"]["host_seq"] == 3


# ---------------------------------------------------------------------------
# R17-2 & R17-3: Dataset high-water marks (codevault:age_hw & codevault:report_hw)
# ---------------------------------------------------------------------------


def test_r17_2_tampered_future_snapshot_age_clock_cannot_poison_counter_or_prune(
    tmp_path: Path,
) -> None:
    """R17-2 exact reproduction:
    1) Tamper an existing snapshot's `codevault:age_clock` to 40 days; run `--no-prune` -> reports `failed`,
       and MUST NOT advance monotonic age_clock / dataset `codevault:age_hw` to 40 days!
    2) Restore the snapshot's `codevault:age_clock` back to its original value.
    3) Run a normal round -> MUST report `backed_up` and MUST NOT delete the 30-minute-old snapshot!
    Also verifies dataset `codevault:age_hw`/`codevault:report_hw` local values and that dataset-to-snapshot
    inheritance does not interfere with local snapshot `codevault:age_clock`.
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
    rep_np = read_json(p["report_path"])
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
    rep_norm = read_json(p["report_path"])
    assert rep_norm["status"] == "backed_up" and rep_norm["ok"] is True
    z_after = fakezfs.load_state(str(p["zfs_state"]))
    rem_names = [s["name"] for s in z_after["datasets"]["vault/sources/desktop"]["snapshots"]]
    assert s0_name in rem_names and s1_name in rem_names and len(rem_names) == 3, (
        f"R17-2 regression: recent snapshot was falsely pruned! remaining={rem_names}"
    )

    # Verify dataset high-water properties are local non-negative ints, inherited onto snapshots cleanly,
    # and snapshot codevault:age_clock stays local!
    for prop, expected in (("codevault:age_hw", "3600"), ("codevault:report_hw", "3600")):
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


def test_r17_3_restored_old_state_cannot_resend_stale_backed_up_over_newer_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R17-3 exact reproduction:
    1) Undelivered `backed_up` pending_report has host_seq=1201 (delivery failed); snapshot old state JSON.
    2) State file is lost; next round detects inconsistency and delivers a `failed` report accepted by
       real zfs-vault-agent; UI reports failed.
    3) Restore the old state JSON (with pending_report host_seq=1201) and run a throttled round ->
       host MUST discard stale pending_report (1201 != dataset report_hw 1202) and NOT resend it;
       vault.json & UI MUST remain `failed`!
    """
    from snapshot_ui.settings import Settings

    ui_vault = _bind_ui_agent(monkeypatch)
    p = _setup_routed_env(tmp_path / "r17_3_stale_resend", min_interval_minutes=10)
    settings = Settings(vault_path=str(p["report_path"]), vault_request_dir=str(tmp_path / "req-none"))
    cfg_vault = {"source_name": "desktop", "every_minutes": 20}

    t0 = int(datetime.datetime(2026, 12, 13, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    boot0 = 10_000

    # Round 0: normal backed_up (host_seq=0) delivered into vault.json
    (p["remote_data"] / "projects" / "app.py").write_text("v0\n", encoding="utf-8")
    assert _run_routed_snap(p, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)}).returncode == 0
    assert read_json(p["report_path"])["host_seq"] == 0

    # Round 1 (+1200s): sync fails AND report delivery fails -> advances age_clock=1200, last_report_seq=1200
    # without taking a new snapshot (vault.json still at host_seq=0)
    r_fail1 = _run_routed_snap(
        p,
        now_ts=t0 + 1200,
        pct_faults={"desktop": {"raw_stdout": "", "sync_rc": 1, "report_rc": 1}},
        extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 1200)},
    )
    assert r_fail1.returncode != 0
    assert read_json(p["host_state"])["last_report_seq"] == 1200

    # Step 1: Reboot (age_clock stays 1200; elapsed since S0=1200 >= 600 so NOT throttled), sync+snap S1
    # (age_clock=1200) succeeds, report delivery FAILS -> pending backed_up with host_seq=1201!
    p["boot_id_file"].write_text("22222222-3333-4444-5555-666666666666\n", encoding="utf-8")
    (p["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    r_pend = _run_routed_snap(
        p,
        now_ts=t0 + 1800,
        pct_faults={"desktop": {"report_rc": 1}},
        extra_env={"CODE_VAULT_BOOTTIME": "300"},
    )
    assert r_pend.returncode == 0, r_pend.stderr
    st_old = read_json(p["host_state"])
    assert st_old["pending_report"]["status"] == "backed_up"
    assert st_old["pending_report"]["host_seq"] == 1201
    old_state_backup = p["host_state"].read_bytes()

    # Step 2: Host state file is LOST! Reboot & run with delivery UP -> consistency fails ->
    # real agent accepts new failed report (with dataset report_hw -> host_seq=1202) and UI shows failed!
    p["host_state"].unlink()
    p["boot_id_file"].write_text("33333333-4444-5555-6666-777777777777\n", encoding="utf-8")
    r_lost = _run_routed_snap(p, now_ts=t0 + 1860, extra_env={"CODE_VAULT_BOOTTIME": "400"})
    assert r_lost.returncode != 0
    rep_lost = read_json(p["report_path"])
    assert rep_lost["status"] == "failed" and rep_lost["ok"] is False
    assert ui_vault.layer(settings, now=t0 + 1900, cfg_vault=cfg_vault)["verdict"] == "failed"

    # Step 3: Restore old state JSON (with pending_report backed_up host_seq=1201) and run a THROTTLED round!
    p["host_state"].write_bytes(old_state_backup)
    p["pct_log"].write_text("", encoding="utf-8")
    r_throttled = _run_routed_snap(p, now_ts=t0 + 1920, extra_env={"CODE_VAULT_BOOTTIME": "460"})
    assert r_throttled.returncode == 0, r_throttled.stderr

    # Old pending_report (1201) MUST have been discarded (not resent) and UI MUST stay failed!
    rep_after = read_json(p["report_path"])
    assert rep_after["status"] == "failed" and rep_after["ok"] is False, (
        f"R17-3 regression: stale pending backed_up (1201) overwrote newer failed report! vault.json={rep_after}"
    )
    assert rep_after["host_seq"] == 1202
    assert p["pct_log"].read_text(encoding="utf-8").strip() == ""
    assert read_json(p["host_state"])["pending_report"] is None
    lay_after = ui_vault.layer(settings, now=t0 + 1960, cfg_vault=cfg_vault)
    assert lay_after["verdict"] == "failed" and lay_after["state"] == "error", lay_after


def test_r17_dataset_hw_write_failure_skips_cleanup_and_reports_failed(tmp_path: Path) -> None:
    """Dataset high-water write failures:
    A) `codevault:age_hw` write failure -> skips cleanup (0 destroys) AND reports `failed` (not partial/backed_up).
    B) `codevault:report_hw` write failure -> report is STILL sent, with `status='failed'` and explicit reason.
    C) Parent dataset `codevault:age_hw`/`codevault:report_hw` does NOT contaminate child source dataset.
    """
    t0 = int(datetime.datetime(2026, 12, 13, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    boot0 = 50_000
    day = 86400

    # --- Subcase A: codevault:age_hw write failure -> NO cleanup, status=failed ---
    p_a = _setup_routed_env(tmp_path / "hw_fail_age", min_interval_minutes=10)
    (p_a["remote_data"] / "projects" / "app.py").write_text("v0\n", encoding="utf-8")
    assert _run_routed_snap(p_a, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)}).returncode == 0
    old_snap = fakezfs.load_state(str(p_a["zfs_state"]))["datasets"]["vault/sources/desktop"]["snapshots"][0]["name"]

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
    assert old_snap in snaps_a and len(snaps_a) == 2
    rep_a = read_json(p_a["report_path"])
    assert rep_a["status"] == "failed" and rep_a["ok"] is False, rep_a
    assert any("高水位" in e and "不清理" in e for e in rep_a["errors"]), rep_a["errors"]

    # --- Subcase B: codevault:report_hw write failure -> report STILL sent, status=failed with reason ---
    p_b = _setup_routed_env(tmp_path / "hw_fail_report", min_interval_minutes=10)
    (p_b["remote_data"] / "projects" / "app.py").write_text("vb0\n", encoding="utf-8")
    assert _run_routed_snap(p_b, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)}).returncode == 0

    z_b = fakezfs.load_state(str(p_b["zfs_state"]))
    z_b["fail_rules"].append(
        {"cmd": "set", "target": "codevault:report_hw", "rc": 1, "stderr": "injected zfs set report_hw failure"}
    )
    fakezfs.save_state(str(p_b["zfs_state"]), z_b)

    (p_b["remote_data"] / "projects" / "app.py").write_text("vb1\n", encoding="utf-8")
    r_b = _run_routed_snap(
        p_b,
        now_ts=t0 + 1800,
        extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 1800)},
    )
    assert r_b.returncode != 0
    rep_b = read_json(p_b["report_path"])
    assert rep_b["status"] == "failed" and rep_b["ok"] is False and rep_b["host_seq"] == 1800, rep_b
    assert any("报告序号高水位" in e for e in rep_b["errors"]), rep_b["errors"]

    # --- Subcase C: Parent dataset properties do NOT contaminate fresh child source dataset ---
    p_c = _setup_routed_env(tmp_path / "hw_parent_isolation", min_interval_minutes=10)
    zfs_env_c = {"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(p_c["zfs_state"])}
    assert subprocess.run(
        [FAKEZFS_BIN, "set", "codevault:age_hw=9999999", "vault/sources"],
        env=zfs_env_c,
        check=False,
    ).returncode == 0
    assert subprocess.run(
        [FAKEZFS_BIN, "set", "codevault:report_hw=8888888", "vault/sources"],
        env=zfs_env_c,
        check=False,
    ).returncode == 0
    (p_c["remote_data"] / "projects" / "app.py").write_text("vc0\n", encoding="utf-8")
    r_c = _run_routed_snap(p_c, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)})
    assert r_c.returncode == 0, r_c.stderr
    rep_c = read_json(p_c["report_path"])
    assert rep_c["status"] == "backed_up" and rep_c["host_seq"] == 0, rep_c
    assert read_json(p_c["host_state"])["age_clock"]["seconds"] == 0


def test_r17_report_hw_read_failure_never_lowers_dataset_high_water(tmp_path: Path) -> None:
    """State JSON lost AND round-start read of `codevault:report_hw` fails: the round stops at the host
    pre-check (rc != 0, no sync, no report) and must never overwrite the unknown, possibly higher,
    dataset high-water mark with a lower seq. Step 8 also refuses to write it when it was not read."""
    t0 = int(datetime.datetime(2026, 12, 13, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    boot0 = 50_000
    p = _setup_routed_env(tmp_path / "hw_read_fail", min_interval_minutes=10)
    zfs_env = {"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(p["zfs_state"])}
    ds = "vault/sources/desktop"
    (p["remote_data"] / "projects" / "app.py").write_text("v0\n", encoding="utf-8")
    assert _run_routed_snap(p, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)}).returncode == 0

    # A higher seq was issued earlier (e.g. before a state restore); then the host state JSON is lost.
    assert subprocess.run([FAKEZFS_BIN, "set", "codevault:report_hw=5000", ds], env=zfs_env, check=False).returncode == 0
    p["host_state"].unlink()
    z = fakezfs.load_state(str(p["zfs_state"]))
    z["fail_rules"].append({"cmd": "get", "target": "codevault:report_hw", "rc": 1, "stderr": "injected get failure"})
    fakezfs.save_state(str(p["zfs_state"]), z)

    (p["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    r = _run_routed_snap(p, now_ts=t0 + 1800, extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 1800)})
    assert r.returncode != 0
    assert "codevault:report_hw" in r.stderr, r.stderr
    assert read_json(p["report_path"])["host_time"] == "2026-12-13T10:00:00Z"  # nothing newer delivered

    z = fakezfs.load_state(str(p["zfs_state"]))
    z["fail_rules"] = [x for x in z["fail_rules"] if x.get("cmd") != "get"]
    fakezfs.save_state(str(p["zfs_state"]), z)
    out = subprocess.run(
        [FAKEZFS_BIN, "get", "-H", "-p", "-o", "value,source", "codevault:report_hw", ds],
        env=zfs_env, check=True, capture_output=True, text=True,
    ).stdout.strip()
    assert out == "5000\tlocal", f"dataset report_hw high-water was lowered: {out!r}"
