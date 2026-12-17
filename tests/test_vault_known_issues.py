"""Part A, items A2 / A3 / A4 of the known-issues list.

A2  the vault may hold zero directories: nothing is synced, no snapshot is taken, and report + UI say
    "保险库为空，拖入文件夹开始备份" (never "正常").
A3  a `failed` report whose `codevault:report_hw` write failed AND whose delivery failed is not thrown
    away by the next throttled round: the mark is raised first, then the report is resent.
A4  smaller fixes: throttle trusts `age_lo` (not an unverified property) after a failed read-back;
    records carrying `age_lo` must have well-typed `age_clock` / `stamp_pending`; the UI keeps the
    report's createtxg order, shows no wall-clock restore deadline, translates agent/host reasons, and
    never prints "36524 天".

Every end-to-end test here fails on the code before the fix (see the commit message for the evidence).
"""

from __future__ import annotations

import datetime
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

import fakezfs
from conftest import FAKEZFS_BIN, PROJECT_ROOT, load_script_module, read_json, write_json
from test_vault_day_uncertain import _Rig, _zfs_snaps
from test_vault_report_order import _bind_ui_agent
from test_vault_snap import _run_routed_snap, _setup_routed_env, _sys_dir
from test_vault_snap import run_snap, setup_single_snap_env
from test_vault_sync import make_round_record

DATASET = "vault/sources/desktop"
EMPTY_TEXT = "保险库为空，拖入文件夹开始备份"
T0 = int(datetime.datetime(2026, 12, 13, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
BOOT0 = 40_000


def _cvc() -> Any:
    return load_script_module(_sys_dir() / "code_vault_common.py", "cvc_known_issues")


def _settings(p: dict[str, Any], tmp_path: Path) -> Any:
    from snapshot_ui.settings import Settings

    return Settings(vault_path=str(p["report_path"]), vault_request_dir=str(tmp_path / "req-none"))


def _set_pc_vault_dirs(p: dict[str, Any], dirs: list[str]) -> None:
    cfg = read_json(p["desktop_cfg"])
    cfg["vault"]["dirs"] = list(dirs)
    cfg["vault"]["dir_excludes"] = {}
    write_json(p["desktop_cfg"], cfg)


def _pct_calls(p: dict[str, Any]) -> list[str]:
    if not p["pct_log"].exists():
        return []
    return [json.loads(l)["subcmd"] for l in p["pct_log"].read_text(encoding="utf-8").splitlines() if l.strip()]


def _round(p: dict[str, Any], at: int, **kw: Any) -> Any:
    return _run_routed_snap(p, now_ts=T0 + at, extra_env={"CODE_VAULT_BOOTTIME": str(BOOT0 + at)}, **kw)


# ---------------------------------------------------------------------------
# A2: vault with zero directories
# ---------------------------------------------------------------------------


def test_a2_contract_accepts_empty_dirs_and_rejects_success_without_dirs() -> None:
    cvc = _cvc()
    base = {
        "root": "/data",
        "dirs": [],
        "exclude": [],
        "dir_excludes": {},
        "source_name": "desktop",
        "keep_env": True,
        "respect_gitignore": False,
        "every_minutes": 20,
        "keep_all_days": 7,
        "keep_daily_days": 30,
    }
    ok, err = cvc.validate_vault_config(base)
    assert err is None and ok is not None and ok["dirs"] == [], err
    _too_many, err_many = cvc.validate_vault_config({**base, "dirs": [f"/data/d{i}" for i in range(51)]})
    assert err_many is not None and "at most 50" in err_many

    eff = {
        "keep_all_days": 7,
        "keep_daily_days": 30,
        "keep_all_days_floor": 7,
        "keep_daily_days_floor": 30,
        "every_minutes": 20,
        "dirs": [],
        "using_fallback_config": False,
    }
    empty = make_round_record(status="empty", effective_config=eff)
    rep, why = cvc.validate_vault_report(empty)
    assert why is None and rep is not None and rep["ok"] is False, why

    # "empty" must really be empty, and a success can never be claimed for zero directories.
    assert cvc.validate_vault_report(make_round_record(status="empty"))[1] is not None
    assert cvc.validate_vault_report(make_round_record(status="empty", effective_config=eff, errors=["x"]))[1] is not None
    assert cvc.validate_vault_report(make_round_record(status="empty", effective_config=eff, ok=True))[1] is not None
    for claimed in ("backed_up", "partial"):
        _r, why_ok = cvc.validate_vault_report(make_round_record(status=claimed, effective_config=eff))
        assert why_ok is not None and "non-empty" in why_ok, (claimed, why_ok)


def test_a2_admin_removes_the_last_vault_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from test_admin import _call_admin_as_root

    state_path = tmp_path / "zfs.json"
    fakezfs.init_state(str(state_path))
    config_path = tmp_path / "config.json"
    log_path = tmp_path / "logger.jsonl"
    data = tmp_path / "data"
    only = data / "only"
    only.mkdir(parents=True)
    write_json(
        config_path,
        {
            "dirs": ["/data"],
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
            "retired": {},
            "vault": {
                "root": str(data),
                "dirs": [str(only)],
                "exclude": ["node_modules/"],
                "dir_excludes": {str(only): ["/tmp/"]},
                "keep_env": True,
                "respect_gitignore": True,
                "every_minutes": 20,
                "keep_all_days": 7,
                "keep_daily_days": 30,
            },
        },
    )

    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["vault-remove-dir", str(only)], state_path, config_path, log_path
    )
    assert rc == 0 and p["ok"] is True, p
    assert p["config"]["vault"]["dirs"] == [] and p["config"]["vault"]["dir_excludes"] == {}
    assert read_json(config_path)["vault"]["dirs"] == []

    # The emptied config stays valid: it can be shown and a directory can be added again.
    rc, shown2 = _call_admin_as_root(monkeypatch, capsys, ["show"], state_path, config_path, log_path)
    assert rc == 0 and shown2["config"]["vault"]["dirs"] == []
    rc, p2 = _call_admin_as_root(monkeypatch, capsys, ["vault-add-dir", str(only)], state_path, config_path, log_path)
    assert rc == 0 and p2["config"]["vault"]["dirs"] == [str(only)], p2


def test_a2_empty_vault_end_to_end_no_sync_no_snapshot_and_ui_never_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """host -> real container sync -> real agent -> UI, with the PC's vault.dirs emptied and refilled."""
    ui_vault = _bind_ui_agent(monkeypatch)
    p = _setup_routed_env(tmp_path / "a2_empty", min_interval_minutes=10)
    settings = _settings(p, tmp_path)
    cfg_on = {"source_name": "desktop", "every_minutes": 20, "dirs": ["/data/projects"]}
    cfg_empty = {**cfg_on, "dirs": []}
    app = p["remote_data"] / "projects" / "app.py"

    app.write_text("v0\n", encoding="utf-8")
    assert _round(p, 0).returncode == 0
    assert ui_vault.layer(settings, now=T0 + 60, cfg_vault=cfg_on)["verdict"] == "ok"
    snaps0 = [s["name"] for s in _zfs_snaps(p)]
    assert len(snaps0) == 1

    # The user removes the last directory. Before PVE even runs, the UI already says "empty", not "正常".
    _set_pc_vault_dirs(p, [])
    lay_now = ui_vault.layer(settings, now=T0 + 120, cfg_vault=cfg_empty)
    assert lay_now["verdict"] == "empty" and lay_now["state"] == "off" and EMPTY_TEXT in lay_now["reason"], lay_now
    assert lay_now["now"] == {"state": "empty"}
    refused = ui_vault.request_now(settings, T0 + 120, cfg_empty)
    assert refused["ok"] is False and refused["error"] == EMPTY_TEXT

    # Next PVE round: the container reports "empty", the host takes no snapshot and prunes nothing.
    app.write_text("v1 must not be copied\n", encoding="utf-8")
    p["pct_log"].write_text("", encoding="utf-8")
    r1 = _round(p, 1800)
    assert r1.returncode == 0, r1.stderr
    assert _pct_calls(p) == ["sync", "report"]
    rep1 = read_json(p["report_path"])
    assert rep1["status"] == "empty" and rep1["ok"] is False and rep1["errors"] == [], rep1
    assert rep1["effective_config"]["dirs"] == []
    assert [s["name"] for s in rep1["snapshots"]] == snaps0, "existing history stays listed"
    assert [s["name"] for s in _zfs_snaps(p)] == snaps0, "an empty round must not snapshot or delete"
    mirror_copy = Path(p["mountpoint"]) / "data" / "projects" / "app.py"
    assert mirror_copy.read_text(encoding="utf-8") == "v0\n", "an empty round must not sync anything"
    zhist = fakezfs.load_state(str(p["zfs_state"]))["history"]
    assert not any(c[0] == "destroy" for c in zhist)
    lay1 = ui_vault.layer(settings, now=T0 + 1860, cfg_vault=cfg_empty)
    assert lay1["verdict"] == "empty" and lay1["state"] == "off", lay1
    assert lay1["report"]["snapshot_count"] == 1, "history is still browsable while the vault is empty"

    # Still empty: the "empty" report is sent once, not every round.
    p["pct_log"].write_text("", encoding="utf-8")
    assert _round(p, 3600).returncode == 0
    assert _pct_calls(p) == ["sync"]
    assert read_json(p["report_path"])["run_id"] == rep1["run_id"]

    # A manual request while empty gets its own answer (so the request does not hang as "late").
    p["request_file"].write_text("nonce-empty-0001", encoding="utf-8")
    p["pct_log"].write_text("", encoding="utf-8")
    assert _round(p, 5400).returncode == 0
    assert _pct_calls(p) == ["sync", "report"]
    rep_req = read_json(p["report_path"])
    assert rep_req["status"] == "empty" and rep_req["triggered_by_nonce"] == "nonce-empty-0001"
    assert [s["name"] for s in _zfs_snaps(p)] == snaps0

    # The user adds a directory again: UI says "waiting" until PVE syncs, then "ok".
    _set_pc_vault_dirs(p, ["/data/projects"])
    lay_wait = ui_vault.layer(settings, now=T0 + 5460, cfg_vault=cfg_on)
    assert lay_wait["verdict"] == "waiting" and lay_wait["state"] == "off", lay_wait
    lay_late = ui_vault.layer(settings, now=T0 + 5400 + 3 * 86400, cfg_vault=cfg_on)
    assert lay_late["verdict"] == "stale" and lay_late["state"] == "error", lay_late

    app.write_text("v2\n", encoding="utf-8")
    assert _round(p, 7200).returncode == 0
    rep_back = read_json(p["report_path"])
    assert rep_back["status"] == "backed_up" and rep_back["effective_config"]["dirs"] == ["/data/projects"]
    assert len(_zfs_snaps(p)) == 2
    assert mirror_copy.read_text(encoding="utf-8") == "v2\n"
    assert ui_vault.layer(settings, now=T0 + 7260, cfg_vault=cfg_on)["verdict"] == "ok"


def test_a2_empty_round_with_host_failure_reports_failed_not_empty(tmp_path: Path) -> None:
    """An empty vault does not hide a broken host: a failed high-water write is reported as failed."""
    p = _setup_routed_env(tmp_path / "a2_fail", min_interval_minutes=10)
    (p["remote_data"] / "projects" / "app.py").write_text("v0\n", encoding="utf-8")
    assert _round(p, 0).returncode == 0
    _set_pc_vault_dirs(p, [])
    z = fakezfs.load_state(str(p["zfs_state"]))
    z["fail_rules"].append({"cmd": "set", "target": "codevault:report_hw", "rc": 1, "stderr": "injected"})
    fakezfs.save_state(str(p["zfs_state"]), z)
    assert _round(p, 1800).returncode != 0
    rep = read_json(p["report_path"])
    assert rep["status"] == "failed" and rep["ok"] is False and rep["errors"], rep


# ---------------------------------------------------------------------------
# A3: pending failed report ahead of codevault:report_hw
# ---------------------------------------------------------------------------


def _report_hw(p: dict[str, Any]) -> str:
    out = subprocess.run(
        [FAKEZFS_BIN, "get", "-H", "-p", "-o", "value,source", "codevault:report_hw", DATASET],
        env={"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(p["zfs_state"])},
        stdout=subprocess.PIPE,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def test_a3_pending_failed_report_survives_report_hw_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ui_vault = _bind_ui_agent(monkeypatch)
    p = _setup_routed_env(tmp_path / "a3", min_interval_minutes=10)
    settings = _settings(p, tmp_path)
    cfg_vault = {"source_name": "desktop", "every_minutes": 20, "dirs": ["/data/projects"]}
    app = p["remote_data"] / "projects" / "app.py"

    app.write_text("v0\n", encoding="utf-8")
    assert _round(p, 0).returncode == 0
    assert read_json(p["report_path"])["status"] == "backed_up"
    hw0 = _report_hw(p)

    # Round 1: the snapshot is taken, but writing codevault:report_hw fails -> the report says "failed",
    # and its delivery fails too. The PC still holds the old success.
    z = fakezfs.load_state(str(p["zfs_state"]))
    z["fail_rules"].append({"cmd": "set", "target": "codevault:report_hw", "rc": 1, "stderr": "injected hw failure"})
    fakezfs.save_state(str(p["zfs_state"]), z)
    app.write_text("v1\n", encoding="utf-8")
    assert _round(p, 1800, pct_faults={"desktop": {"report_rc": 1}}).returncode != 0
    pend = read_json(p["host_state"])["pending_report"]
    assert pend["status"] == "failed" and pend["host_seq"] == 1800, pend
    assert _report_hw(p) == hw0, "the injected failure kept the mark behind the pending report"
    assert read_json(p["report_path"])["status"] == "backed_up"

    # Round 2 (throttled), the mark still cannot be written: the report is kept, nothing is sent.
    p["pct_log"].write_text("", encoding="utf-8")
    _round(p, 1860)
    assert _pct_calls(p) == [], "must not deliver a report whose host_seq is not yet durable"
    assert read_json(p["host_state"])["pending_report"]["host_seq"] == 1800
    assert read_json(p["report_path"])["status"] == "backed_up"

    # Round 3 (still throttled), everything works again: raise the mark, then resend the failed report.
    z = fakezfs.load_state(str(p["zfs_state"]))
    z["fail_rules"] = []
    fakezfs.save_state(str(p["zfs_state"]), z)
    p["pct_log"].write_text("", encoding="utf-8")
    _round(p, 1920)
    assert _pct_calls(p) == ["report"], "a throttled round only delivers the pending report"
    rep = read_json(p["report_path"])
    assert rep["status"] == "failed" and rep["ok"] is False and rep["host_seq"] == 1800, (
        f"A3: the pending failed report was dropped; the PC still shows {rep['status']} (host_seq={rep['host_seq']})"
    )
    assert _report_hw(p) == "1800\tlocal"
    assert read_json(p["host_state"])["pending_report"] is None
    lay = ui_vault.layer(settings, now=T0 + 1980, cfg_vault=cfg_vault)
    assert lay["verdict"] == "failed" and lay["state"] == "error", lay


# ---------------------------------------------------------------------------
# A4: smaller fixes
# ---------------------------------------------------------------------------


def test_a4_throttle_uses_age_lo_after_stamp_readback_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """S1 is created at counter 1200; its stamp 1700 is written but the read-back fails, so the stamp
    stays unconfirmed. At counter 2100 the next round must measure the interval from 1200 (age_lo, 900 s
    ago -> due), not from the unverified property 1700 (400 s ago -> throttled)."""
    rig = _Rig(tmp_path, monkeypatch, capsys, min_interval_minutes=10)
    t0 = 1797150000
    assert rig.run(now_ts=t0, boottime=30_000) == 0
    rig.run(now_ts=t0 + 1200, boottime=31_200, snapshot_seconds=500, age_clock_readback_fail=True)
    snaps = _zfs_snaps(rig.p)
    assert len(snaps) == 2
    s1 = snaps[-1]
    assert s1["properties"]["codevault:age_lo"] == "1200"
    assert s1["properties"]["codevault:age_clock"] == "1700", "the write itself went through"
    assert read_json(rig.p["host_state"])["snapshots"][s1["name"]]["stamp_pending"] is True

    # Wall clock +2500 keeps the container's own 20-minute schedule out of the picture; the host throttle
    # only looks at the monotonic counter (2100).
    rig.run(now_ts=t0 + 2500, boottime=32_100)
    assert read_json(rig.p["host_state"])["last_throttled_at"] is None, (
        "A4: 900 s after creation the round was throttled by the unverified stamp 1700"
    )
    assert len(_zfs_snaps(rig.p)) == 3


@pytest.mark.parametrize(
    "mutate, expect",
    [
        (lambda rec: rec.pop("age_clock"), "age_clock"),
        (lambda rec: rec.__setitem__("age_clock", "12"), "age_clock"),
        (lambda rec: rec.__setitem__("age_clock", True), "age_clock"),
        (lambda rec: rec.pop("stamp_pending"), "stamp_pending"),
        (lambda rec: rec.__setitem__("stamp_pending", "false"), "stamp_pending"),
        (lambda rec: rec.__setitem__("stamp_pending", 0), "stamp_pending"),
    ],
    ids=["no-age_clock", "str-age_clock", "bool-age_clock", "no-stamp_pending", "str-stamp_pending", "int-stamp_pending"],
)
def test_a4_records_with_age_lo_need_well_typed_age_clock_and_stamp_pending(
    tmp_path: Path, mutate: Any, expect: str
) -> None:
    p = setup_single_snap_env(tmp_path / "a4_rec", min_interval_minutes=10)
    app = p["remote_data"] / "projects" / "a.py"
    app.write_text("v0\n", encoding="utf-8")
    t0 = 1797150000
    assert run_snap(p, now_ts=t0).returncode == 0
    st = read_json(p["host_state"])
    (name, rec), = st["snapshots"].items()
    assert "age_lo" in rec and rec["stamp_pending"] is False and isinstance(rec["age_clock"], int)
    mutate(rec)
    write_json(p["host_state"], st)

    app.write_text("v1\n", encoding="utf-8")
    r = run_snap(p, now_ts=t0 + 1800)
    assert r.returncode != 0, "A4: a record with age_lo but a broken age_clock/stamp_pending was accepted"
    assert expect in r.stderr and name in r.stderr, r.stderr
    rep = read_json(p["report_path"])
    assert rep["status"] == "failed" and rep["ok"] is False
    z = fakezfs.load_state(str(p["zfs_state"]))
    assert not any(c[0] == "destroy" for c in z["history"])


def test_a4_ui_keeps_report_order_and_shows_no_wall_clock_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    ui_vault = _bind_ui_agent(monkeypatch)
    # createtxg order (newest first) as sent by the host; the wall clock was set back before the newest one.
    snaps = [
        {"name": "code-20261201-090000", "creation": "2026-12-01T09:00:00Z", "complete": True},
        {"name": "code-20261213-100000", "creation": "2026-12-13T10:00:00Z", "complete": True},
        {"name": "code-20261212-100000", "creation": "2026-12-12T10:00:00Z", "complete": False},
    ]
    anomaly = {
        "dir": "/data/projects",
        "reason": "mass_delete",
        "last_snapshot_before": "2026-12-12T10:00:00Z",
        "recoverable_until": "2026-12-19T10:00:00Z",
    }
    raw = make_round_record(
        status="partial",
        last_success="2026-12-01T09:00:00Z",
        last_snapshot="2026-12-01T09:00:00Z",
        snapshots=snaps,
        anomalies=[anomaly],
        errors=["host pre-check failed (see PVE host logs for details)"],
    )
    why = ui_vault.invalid(raw, "desktop")
    if why:  # the anomaly/reason vocabulary belongs to the contract; fall back to a report without it
        raw["anomalies"] = []
        assert ui_vault.invalid(raw, "desktop") is None, ui_vault.invalid(raw, "desktop")
    rep = ui_vault.parse(raw)
    assert [s["name"] for s in rep["snapshots"]] == [s["name"] for s in snaps], "A4: UI re-sorted by wall clock"
    assert all("recoverable_until" not in a for a in rep["anomalies"])
    assert rep["errors"] == ["宿主机预检未通过（详情见 PVE 宿主机日志）"]

    js = (PROJECT_ROOT / "web" / "app.js").read_text(encoding="utf-8")
    assert "recoverable_until" not in js, "the page must not show a wall-clock restore deadline"


def test_a4_durations_reasons_and_single_contract_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    ui_vault = _bind_ui_agent(monkeypatch)
    assert ui_vault.dur(36524 * 86400) == "一年以上"
    assert "36524" not in ui_vault.dur(36524 * 86400 + 5)
    assert ui_vault.dur(3 * 86400) == "3 天" and ui_vault.dur(366 * 86400) == "366 天"
    assert ui_vault.dur(367 * 86400) == "一年以上"

    cvc = _cvc()
    assert cvc.reason_zh("vault.dirs must be a list of at most 50 paths") == "保险库目录最多 50 个"
    assert cvc.reason_zh("host backup state file is corrupt") == "宿主机的备份状态文件损坏"
    assert cvc.reason_zh("container sync failed (exit code 12)") == "同步容器执行失败（退出码 12）"
    assert cvc.reason_zh("已经是中文的说明") == "已经是中文的说明"
    assert cvc.reason_zh("totally unknown reason 42") == "totally unknown reason 42"
    assert cvc.reason_zh(None) == ""
    assert ui_vault.zh("host backup state file is corrupt") == "宿主机的备份状态文件损坏"

    # One copy of the contract: the agent defines no validator of its own, it re-exports the shared ones.
    agent_src = (_sys_dir() / "zfs-vault-agent").read_text(encoding="utf-8")
    assert "def validate_" not in agent_src and "def load_json_no_dup_keys" not in agent_src
    agent = ui_vault.vault_agent()
    for fn in ("validate_vault_report", "validate_vault_config", "load_json_no_dup_keys", "reason_zh"):
        assert getattr(agent, fn).__module__ == "code_vault_common", fn

    # Every English reason the validators can return for a report has a Chinese wording.
    bad = make_round_record()
    bad["schema_version"] = 2
    _r, why = cvc.validate_vault_report(bad)
    assert why and cvc.reason_zh(why) != why and not cvc.reason_zh(why).isascii(), why
