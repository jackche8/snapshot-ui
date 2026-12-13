"""跨层契约：宿主机真实流程产出的 vault.json，界面后端必须原样认出（vault-contract-r9）。"""

from __future__ import annotations

import datetime
import json
from pathlib import Path

import pytest

from snapshot_ui import vault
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
    assert vault.invalid(rep2) is None
    part = vault.parse(rep2)
    assert part["status"] == "partial" and part["ok"] is False
    assert part["snapshot_count"] == 2 and part["complete_count"] == 1
    assert part["snapshots"][0]["complete"] is False and part["snapshots"][1]["complete"] is True
    assert part["last_success"] == ok["last_success"], "上次成功只能来自完整快照"
    assert part["last_snapshot"] > part["last_success"]
    assert part["errors"], "部分失败必须带原因"
