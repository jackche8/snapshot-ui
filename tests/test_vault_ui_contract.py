"""跨层契约：宿主机真实流程产出的 vault.json，界面后端必须原样认出（vault-contract-r9）。"""

from __future__ import annotations

import datetime
import json
from pathlib import Path

import pytest

from snapshot_ui import vault
from snapshot_ui.settings import Settings
from test_vault_snap import run_snap_multi, setup_host_driven_env


def _ts(y: int, m: int, d: int, h: int) -> int:
    return int(datetime.datetime(y, m, d, h, 0, 0).timestamp())


def test_ui_parses_real_backed_up_and_partial_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ctx = setup_host_driven_env(
        tmp_path,
        [{"name": "desktop", "host": "10.0.0.176", "port": 22, "rrsync_root": "/data",
          "vault_dirs": ["/data/projects", "/data/backup"]}],
        min_interval_minutes=10,
    )
    desk = ctx["sources"]["desktop"]
    (desk["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    (desk["remote_data"] / "backup" / "doc.txt").write_text("doc1\n", encoding="utf-8")

    rc, _o, err = run_snap_multi(monkeypatch, capsys, ctx, now_ts=_ts(2026, 12, 1, 9))
    assert rc == 0, err
    rep = json.loads(desk["report_path"].read_text(encoding="utf-8"))
    assert rep["schema_version"] == 3 and rep["host_seq"] == 0
    assert vault.invalid(rep) is None
    ok = vault.parse(rep)
    assert ok["status"] == "backed_up" and ok["ok"] is True and ok["source"] == "desktop"
    assert ok["last_success"] is not None and ok["last_success"] == ok["last_snapshot"]
    assert ok["snapshot_count"] == ok["complete_count"] == 1
    assert ok["run_id"] == rep["run_id"] and ok["host_time"] is not None
    assert ok["settings"], "effective_config 必须被界面读到"

    locked = desk["remote_data"] / "backup" / "zzz_locked.txt"
    locked.write_text("locked\n", encoding="utf-8")
    locked.chmod(0o000)
    try:
        run_snap_multi(monkeypatch, capsys, ctx, now_ts=_ts(2026, 12, 1, 21))
    finally:
        locked.chmod(0o644)
    rep2 = json.loads(desk["report_path"].read_text(encoding="utf-8"))
    assert rep2["schema_version"] == 3 and rep2["host_seq"] > rep["host_seq"]
    assert vault.invalid(rep2) is None
    part = vault.parse(rep2)
    assert part["status"] == "partial" and part["ok"] is False
    assert part["snapshot_count"] == 2 and part["complete_count"] == 1
    assert part["snapshots"][0]["complete"] is False and part["snapshots"][1]["complete"] is True
    assert part["last_success"] == ok["last_success"], "上次成功只能来自完整快照"
    assert part["last_snapshot"] > part["last_success"]
    assert part["errors"], "部分失败必须带原因"


def test_ui_clock_jump_100y_shows_clock_anomaly_and_recovers_after_calibration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """R17 新行为（单调年龄 + host_seq）：
    1) +100 年墙钟跳变：宿主机照常备份（status=backed_up）且保住历史快照；本机界面因报告时间超前显示「时钟异常」（verdict=clock）；
    2) 校准墙钟回来再跑一轮：无需删除 vault.json，agent 按 host_seq 接收新报告，last_success/last_snapshot 取按 createtxg
       最新的快照时间，界面立刻恢复「正常」（verdict=ok, state=on）。
    """
    ctx = setup_host_driven_env(
        tmp_path,
        [{"name": "desktop", "host": "10.0.0.176", "port": 22, "rrsync_root": "/data",
          "vault_dirs": ["/data/projects"]}],
        min_interval_minutes=10,
    )
    desk = ctx["sources"]["desktop"]
    settings = Settings(vault_path=str(desk["report_path"]), vault_request_dir=str(tmp_path / "req-none"))
    cfg_vault = {"source_name": "desktop", "every_minutes": 20}

    (desk["remote_data"] / "projects" / "app.py").write_text("v1\n", encoding="utf-8")
    t0, boot0 = _ts(2026, 12, 1, 9), 10_000
    rc0, _o0, err0 = run_snap_multi(monkeypatch, capsys, ctx, now_ts=t0, extra_env={"CODE_VAULT_BOOTTIME": str(boot0)})
    assert rc0 == 0, err0

    # 同一次开机只过了 10 分钟，墙上时间跳到 +100 年：宿主机仍为 backed_up 且保住历史快照；界面判「时钟异常」!
    (desk["remote_data"] / "projects" / "app.py").write_text("v2_future\n", encoding="utf-8")
    rc1, _o1, err1 = run_snap_multi(
        monkeypatch,
        capsys,
        ctx,
        now_ts=t0 + 100 * 365 * 86400,
        extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 600)},
    )
    assert rc1 == 0, err1
    rep_jump = json.loads(desk["report_path"].read_text(encoding="utf-8"))
    assert rep_jump["schema_version"] == 3 and rep_jump["host_seq"] == 600
    assert vault.invalid(rep_jump, "desktop") is None
    parsed_jump = vault.parse(rep_jump)
    assert parsed_jump["status"] == "backed_up" and parsed_jump["ok"] is True
    assert parsed_jump["snapshot_count"] == 2, "原有快照必须保留"

    lay_jump = vault.layer(settings, now=t0 + 660, cfg_vault=cfg_vault)
    assert lay_jump["verdict"] == "clock" and lay_jump["state"] == "error", lay_jump

    # 校准 PVE 时钟回到正常时间（t0 + 1800），不删 vault.json，再跑一轮正常备份（boottime +1800）：
    # agent 按 host_seq=1800 > 600 接收新报告；界面因 last_success/last_snapshot 取最新 createtxg 恢复「正常」！
    (desk["remote_data"] / "projects" / "app.py").write_text("v3_calibrated\n", encoding="utf-8")
    t_cal = t0 + 1800
    rc2, _o2, err2 = run_snap_multi(
        monkeypatch,
        capsys,
        ctx,
        now_ts=t_cal,
        extra_env={"CODE_VAULT_BOOTTIME": str(boot0 + 1800)},
    )
    assert rc2 == 0, err2
    rep_cal = json.loads(desk["report_path"].read_text(encoding="utf-8"))
    assert rep_cal["schema_version"] == 3 and rep_cal["host_seq"] == 1800
    assert rep_cal["run_id"] != rep_jump["run_id"]
    assert vault.invalid(rep_cal, "desktop") is None
    parsed_cal = vault.parse(rep_cal)
    assert parsed_cal["status"] == "backed_up" and parsed_cal["ok"] is True
    assert parsed_cal["snapshot_count"] == 3, "全部 3 份快照（含历史快照）均应保留"
    assert parsed_cal["last_success"] == t_cal and parsed_cal["last_snapshot"] == t_cal

    lay_cal = vault.layer(settings, now=t_cal + 60, cfg_vault=cfg_vault)
    assert lay_cal["verdict"] == "ok" and lay_cal["state"] == "on", lay_cal
