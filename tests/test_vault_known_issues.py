"""Part A, items A2 / A4 of the known-issues list (host side).

A2  the vault may hold zero directories: nothing is synced, no snapshot is taken, and the round record
    for the PVE page says "empty" (never a success).
A4  smaller fixes: throttle trusts `age_lo` (not an unverified property) after a failed read-back;
    records carrying `age_lo` must have well-typed `age_clock` / `stamp_pending`; host reasons are
    translated, and there is one copy of the contract.

(A3, a pending report ahead of `codevault:report_hw`, went away with the reports sent to the computer.)
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any

import pytest

import fakezfs
from conftest import load_script_module, read_json, write_json
from test_vault_day_uncertain import _Rig, _zfs_snaps
from test_vault_snap import _run_routed_snap, _setup_routed_env, _sys_dir
from test_vault_snap import round_record, run_snap, setup_single_snap_env
from test_vault_sync import make_round_record

DATASET = "vault/sources/desktop"
EMPTY_TEXT = "保险库为空，拖入文件夹开始备份"
T0 = int(datetime.datetime(2026, 12, 13, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
BOOT0 = 40_000


def _cvc() -> Any:
    return load_script_module(_sys_dir() / "code_vault_common.py", "cvc_known_issues")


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
    }
    ok, err = cvc.validate_vault_config(base)
    assert err is None and ok is not None and ok["dirs"] == [], err
    _too_many, err_many = cvc.validate_vault_config({**base, "dirs": [f"/data/d{i}" for i in range(51)]})
    assert err_many is not None and "at most 50" in err_many

    eff = {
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


def test_a2_empty_vault_end_to_end_no_sync_no_snapshot_and_record_never_ok(tmp_path: Path) -> None:
    """host -> real container sync -> real agent, with the PC's vault.dirs emptied and refilled."""
    p = _setup_routed_env(tmp_path / "a2_empty", min_interval_minutes=10)
    app = p["remote_data"] / "projects" / "app.py"

    app.write_text("v0\n", encoding="utf-8")
    assert _round(p, 0).returncode == 0
    assert round_record(p)["status"] == "backed_up"
    snaps0 = [s["name"] for s in _zfs_snaps(p)]
    assert len(snaps0) == 1

    # The user removes the last directory: the container says "empty", the host takes no snapshot and prunes nothing.
    _set_pc_vault_dirs(p, [])
    app.write_text("v1 must not be copied\n", encoding="utf-8")
    p["pct_log"].write_text("", encoding="utf-8")
    r1 = _round(p, 1800)
    assert r1.returncode == 0, r1.stderr
    assert _pct_calls(p) == ["sync"], "the host sends nothing to the computer"
    rep1 = round_record(p)
    assert rep1["status"] == "empty" and rep1["ok"] is False and rep1["errors"] == [], rep1
    assert rep1["effective_config"]["dirs"] == []
    assert [s["name"] for s in rep1["snapshots"]] == snaps0, "existing history stays listed"
    assert [s["name"] for s in _zfs_snaps(p)] == snaps0, "an empty round must not snapshot or delete"
    mirror_copy = Path(p["mountpoint"]) / "data" / "projects" / "app.py"
    assert mirror_copy.read_text(encoding="utf-8") == "v0\n", "an empty round must not sync anything"
    zhist = fakezfs.load_state(str(p["zfs_state"]))["history"]
    assert not any(c[0] == "destroy" for c in zhist)
    status1 = read_json(Path(p["web_dir"]) / "status" / "desktop.json")
    assert status1["last_round"]["outcome"] == "empty", status1["last_round"]

    # A "back up now" request from the PVE page while empty is answered by this round's record.
    (Path(p["web_dir"]) / "request").mkdir(parents=True, exist_ok=True)
    write_json(Path(p["web_dir"]) / "request" / "desktop.json", {"nonce": "nonce-empty-0001"})
    assert _round(p, 2400).returncode == 0
    status_req = read_json(Path(p["web_dir"]) / "status" / "desktop.json")
    assert status_req["report"]["status"] == "empty" and status_req["report"]["run_id"] != rep1["run_id"]
    assert status_req["served_request"] == "nonce-empty-0001", status_req.get("served_request")
    assert [s["name"] for s in _zfs_snaps(p)] == snaps0

    # The user adds a directory again: the next round backs it up.
    _set_pc_vault_dirs(p, ["/data/projects"])
    app.write_text("v2\n", encoding="utf-8")
    assert _round(p, 7200).returncode == 0
    rep_back = round_record(p)
    assert rep_back["status"] == "backed_up" and rep_back["effective_config"]["dirs"] == ["/data/projects"]
    assert len(_zfs_snaps(p)) == 2
    assert mirror_copy.read_text(encoding="utf-8") == "v2\n"


def test_a2_empty_round_with_host_failure_records_failed_not_empty(tmp_path: Path) -> None:
    """An empty vault does not hide a broken host: a failed age high-water write makes the round failed."""
    p = _setup_routed_env(tmp_path / "a2_fail", min_interval_minutes=10)
    (p["remote_data"] / "projects" / "app.py").write_text("v0\n", encoding="utf-8")
    assert _round(p, 0).returncode == 0
    snaps0 = [s["name"] for s in _zfs_snaps(p)]
    _set_pc_vault_dirs(p, [])
    z = fakezfs.load_state(str(p["zfs_state"]))
    z["fail_rules"].append({"cmd": "set", "target": "codevault:age_hw", "rc": 1, "stderr": "injected"})
    fakezfs.save_state(str(p["zfs_state"]), z)
    assert _round(p, 1800).returncode != 0
    rep = round_record(p)
    assert rep["status"] == "failed" and rep["ok"] is False and rep["errors"], rep
    assert rep["effective_config"]["dirs"] == []
    assert [s["name"] for s in _zfs_snaps(p)] == snaps0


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
    rep = round_record(p)
    assert rep["status"] == "failed" and rep["ok"] is False
    z = fakezfs.load_state(str(p["zfs_state"]))
    assert not any(c[0] == "destroy" for c in z["history"])


def test_a4_reasons_and_single_contract_copy() -> None:
    cvc = _cvc()
    assert cvc.reason_zh("vault.dirs must be a list of at most 50 paths") == "保险库目录最多 50 个"
    assert cvc.reason_zh("host backup state file is corrupt") == "宿主机的备份状态文件损坏"
    assert cvc.reason_zh("container sync failed (exit code 12)") == "同步容器执行失败（退出码 12）"
    assert cvc.reason_zh("已经是中文的说明") == "已经是中文的说明"
    assert cvc.reason_zh("totally unknown reason 42") == "totally unknown reason 42"
    assert cvc.reason_zh(None) == ""

    # One copy of the contract: the agent defines no validator of its own, it uses the shared one.
    agent_src = (_sys_dir() / "zfs-vault-agent").read_text(encoding="utf-8")
    assert "def validate_" not in agent_src and "def load_json_no_dup_keys" not in agent_src
    agent = load_script_module(_sys_dir() / "zfs-vault-agent", "agent_known_issues")
    for fn in ("validate_vault_config", "load_json_no_dup_keys"):
        assert getattr(agent, fn).__module__ == "code_vault_common", fn

    # Every English reason the validators can return for a round record has a Chinese wording.
    bad = make_round_record()
    bad["schema_version"] = 2
    _r, why = cvc.validate_vault_report(bad)
    assert why and cvc.reason_zh(why) != why and not cvc.reason_zh(why).isascii(), why
