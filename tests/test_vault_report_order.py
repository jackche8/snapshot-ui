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
        [sys.executable, snap_bin],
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

    # Round 1: unreadable boottime -> age_clock stays 0, host_seq=1 -> ACCEPTED by real agent!
    (p["remote_data"] / "projects" / "app.py").write_text("v1_unr\n", encoding="utf-8")
    r1 = _run_routed_snap(p, now_ts=t0 + 1200, extra_env={"CODE_VAULT_BOOTTIME": "not_a_float"})
    assert r1.returncode != 0
    rep1 = read_json(p["report_path"])
    assert rep1["status"] == "partial" and rep1["run_id"] != rep0["run_id"], (
        f"1st unreadable-clock report rejected by agent! vault.json={rep1}"
    )
    assert rep1["host_seq"] == 1
    assert read_json(p["host_state"])["last_report_seq"] == 1
    assert read_json(p["host_state"])["pending_report"] is None

    # Round 2: missing boot_id -> age_clock stays 0, host_seq=2 -> ALSO ACCEPTED by real agent!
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
    assert rep2["status"] == "partial" and rep2["run_id"] != rep1["run_id"], (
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
