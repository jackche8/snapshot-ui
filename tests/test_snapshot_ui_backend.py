"""「备份与找回」后端测试：状态汇总、三层保护、浏览与对比、找回、管理命令、HTTP 访问控制。

全部使用 tests/snapui_env.py 在临时目录搭的假环境，不读写真实的 /etc、/var/lib、/data。
"""

from __future__ import annotations

import http.client
import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from snapui_env import NOW, PROJECT_ROOT, Env, H, iso

sys.path.insert(0, str(PROJECT_ROOT))

from snapshot_ui import admin, contract, files, restore, state, vault  # noqa: E402
from snapshot_ui.server import make_server  # noqa: E402
from snapshot_ui.settings import Settings  # noqa: E402


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    e = Env(tmp_path).build(frequent=12, hourly=8, daily=2)
    for k, v in e.env().items():
        monkeypatch.setenv(k, v)
    return e


def status(e: Env) -> dict:
    return state.build_status(Settings())


def layer(st: dict, key: str) -> dict:
    return next(p for p in st["protection"] if p["key"] == key)


# ---------------- 状态 ----------------
def test_status_normal_and_roots(env: Env) -> None:
    st = status(env)
    assert st["status"]["ok"] is True
    assert st["errors"] == []
    labels = [(r["label"], r["dataset"], r["start_rel"]) for r in st["roots"]]
    assert labels == [("数据", "rpool/DATA", ""), ("家目录", "rpool/USERDATA/home", "spp")]
    home = st["roots"][1]
    # 手动快照单独成类，不计入计划类别
    assert home["counts"] == {"frequent": 12, "hourly": 8, "daily": 2, "weekly": 0, "manual": 1}
    assert any(s["label"] == "manual" and s["name"] == "pre-move-20261211-1540" for s in home["snapshots"])
    assert st["timers"]["frequent"] == NOW - NOW % 900 + 900
    assert st["pools"][0]["name"] == "rpool" and st["pools"][0]["cap"] == 13
    assert st["runs"]["source"] == "status.json"


def test_status_stale_when_no_new_frequent(env: Env) -> None:
    env.shift_snapshots(3 * 3600)
    st = status(env)
    assert st["status"]["ok"] is False
    assert "超过 20 分钟没有新快照" in st["status"]["reason"]


def test_status_without_status_json_falls_back_to_zfs(env: Env) -> None:
    env.status.unlink()
    st = status(env)
    assert st["runs"] == {"source": "zfs", "runs": None, "error": None}
    assert st["status"]["ok"] is True


def test_config_missing_uses_script_defaults(env: Env) -> None:
    env.config.unlink()
    cfg = state.load_config(Settings())
    assert cfg["using_default"] is True
    assert cfg["dirs"] == ["/data", "/home"]
    assert cfg["keep"] == state.DEFAULT_CONFIG["keep"]
    assert cfg["vault"]["dirs"] == ["/data/projects", "/data/desktop", "/data/backup"]
    assert cfg["vault"]["every_minutes"] == 20


def test_config_corrupt_reports_error(env: Env) -> None:
    env.config.write_text("{not json", encoding="utf-8")
    cfg = state.load_config(Settings())
    assert cfg["error"] and cfg["using_default"] is True


def test_config_vault_section_tolerates_bad_fields(env: Env) -> None:
    env.write_config(vault={"dirs": "oops", "every_minutes": "x", "keep_env": False})
    cfg = state.load_config(Settings())
    assert cfg["vault"]["dirs"] == state.VAULT_DEFAULT["dirs"]
    assert cfg["vault"]["every_minutes"] == 20
    assert cfg["vault"]["keep_env"] is False


def test_roots_follow_config(env: Env) -> None:
    # 添加一个其他数据集里的目录后，浏览位置多出一个根
    env.write_config(dirs=[str(env.data), str(env.home / "spp"), str(env.srv / "app")])
    st = status(env)
    assert [r["label"] for r in st["roots"]] == ["数据", "家目录", "服务"]
    assert st["roots"][2]["snapshots"] == []
    # 同一数据集里的两个目录：如实标出同数据集
    env.write_config(dirs=[str(env.data / "projects"), str(env.data / "desktop")])
    st = status(env)
    assert len(st["roots"]) == 1
    assert st["dirs"][0]["peers"] == [str(env.data / "desktop")]
    # 不在 ZFS 上的目录
    outside = env.base / "outside"
    outside.mkdir()
    env.write_config(dirs=[str(outside)])
    st = status(env)
    assert st["roots"] == [] and st["dirs"][0]["error"]
    assert st["status"]["ok"] is False


# ---------------- 三层保护 ----------------
def test_hold_layer_states(env: Env) -> None:
    assert layer(status(env), "hold")["state"] == "off"
    env.set_holds("partial")
    h = layer(status(env), "hold")
    assert h["state"] == "partial" and all(m.startswith("rpool/USERDATA/home@") for m in h["missing"])
    env.set_holds("all")
    assert layer(status(env), "hold")["state"] == "on"


def test_hold_layer_batches_queries(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    real_run = state.zfs.run

    def spy(cmd, *a, **k):
        if "holds" in cmd:
            calls.append(cmd)
        return real_run(cmd, *a, **k)

    monkeypatch.setattr(state.zfs, "run", spy)
    status(env)
    assert len(calls) == 1  # 两个数据集 × 三个类别的最新快照，一次查完


def test_guard_layer_each_tool(env: Env) -> None:
    assert layer(status(env), "guard")["state"] == "off"
    env.set_guard(True, False, True)
    g = layer(status(env), "guard")
    assert g["state"] == "partial"
    assert {i["key"]: i["ok"] for i in g["items"]} == {"claude": True, "codex": False, "agy": True}
    # Claude 的文件存在但没有引用 backup_guard，不算启用
    env.claude.write_text("{}", encoding="utf-8")
    assert {i["key"]: i["ok"] for i in layer(status(env), "guard")["items"]}["claude"] is False
    env.set_guard(True, True, True)
    assert layer(status(env), "guard")["state"] == "on"
    assert {i["state"] for i in layer(status(env), "guard")["items"]} == {"verified"}


def test_guard_layer_detected_vs_verified(env: Env) -> None:
    """只检测到配置、没法确认生效的，不算启用；空的规则文件不算安装。"""
    env.set_guard(True, True, True)
    rules = env.userhome / ".codex" / "rules" / "backup-guard.rules"
    rules.write_text("", encoding="utf-8")
    g = layer(status(env), "guard")
    codex = next(i for i in g["items"] if i["key"] == "codex")
    assert codex["state"] == "missing" and g["state"] == "partial" and "Codex" in g["reason"]
    rules.write_text('prefix_rule(pattern=["zfs", "destroy"], decision="forbidden")\n', encoding="utf-8")
    codex = next(i for i in layer(status(env), "guard")["items"] if i["key"] == "codex")
    assert codex["state"] == "configured" and codex["ok"] is False
    env.claude.write_text('{"hooks": {"PreToolUse": [{"command": "python3 /nonexistent/backup_guard.py"}]}}', encoding="utf-8")
    g = layer(status(env), "guard")
    claude = next(i for i in g["items"] if i["key"] == "claude")
    assert claude["state"] == "configured" and "未验证生效" in g["reason"] and g["state"] == "partial"


def test_vault_layer_states(env: Env) -> None:
    """第九轮契约：status 只有 backed_up / partial / failed；正常 = backed_up 且 last_success 不超过 every_minutes×3+15 分钟。"""
    v = layer(status(env), "vault")
    assert v["state"] == "off" and v["report"] is None
    env.write_vault("backed_up")
    v = layer(status(env), "vault")
    assert (v["state"], v["verdict"], v["reason"]) == ("on", "ok", "")
    assert v["max_age"] == (20 * 3 + 15) * 60
    r = v["report"]
    assert r["status"] == "backed_up" and r["ok"] is True and r["source"] == "desktop" and r["run_id"] == "run-backed_up"
    assert r["host_time"] == NOW - 600 and r["last_success"] == NOW - 600 and r["last_snapshot"] == NOW - 600
    assert r["snapshot_count"] == 30 and r["complete_count"] == 29
    assert r["snapshots"][0] == {"name": r["snapshots"][0]["name"], "time": NOW - 600, "complete": True}
    assert r["snapshots"][7]["complete"] is False
    assert r["unreachable_since_last_report"] == {"count": 0, "first": None, "last": None}
    assert r["errors"] == [] and r["anomalies"] == [] and r["truncated"] is False and r["truncated_fields"] == []
    st = r["settings"]
    assert (st["every_minutes"], st["keep_all_days"], st["keep_daily_days"], st["keep_all_days_floor"], st["keep_daily_days_floor"]) == (20, 7, 30, 7, 30)
    assert st["dirs"] == [str(env.data / d) for d in ("projects", "desktop", "backup")] and st["using_fallback_config"] is False
    # 旧格式的字段一律不再读取
    for old in ("finished", "started", "dirs", "used", "quota", "pool_percent", "thinpool_data_percent", "warnings", "host",
                "stale_subtrees", "unreachable"):
        assert old not in r
    assert "last_run" not in v


def test_vault_partial_and_failed(env: Env) -> None:
    env.write_vault("partial")
    v = layer(status(env), "vault")
    assert (v["state"], v["verdict"]) == ("partial", "partial")
    assert v["reason"].startswith("最近一次备份部分完成：rsync") and "rc=23" in v["reason"]
    r = v["report"]
    # 上次成功取 last_success（最新的完整快照），不是最新快照
    assert r["snapshots"][0]["complete"] is False and r["last_snapshot"] == NOW - 600 and r["last_success"] == NOW - 600 - 1200
    env.write_vault("failed")
    v = layer(status(env), "vault")
    assert (v["state"], v["verdict"]) == ("error", "failed") and "最近一次备份失败：rsync 连接中断" in v["reason"]
    assert v["report"]["ok"] is False and v["report"]["last_success"] == NOW - 1800


def test_vault_stale_last_success(env: Env) -> None:
    env.write_vault("stale")  # backed_up，但 last_success 在 5 小时前
    v = layer(status(env), "vault")
    assert (v["state"], v["verdict"]) == ("error", "stale")
    assert v["reason"] == "上次成功在 5 小时前，超过 75 分钟"  # 20×3+15
    rep = json.loads(env.vault.read_text(encoding="utf-8"))
    rep["effective_config"]["every_minutes"] = 120  # 120×3+15 = 375 分钟
    env.vault.write_text(json.dumps(rep), encoding="utf-8")
    assert layer(status(env), "vault")["verdict"] == "ok"
    # 边界：正好 75 分钟仍正常，再多 1 秒就超时
    env.write_vault("backed_up")
    rep = json.loads(env.vault.read_text(encoding="utf-8"))
    for t, verdict in ((NOW - 75 * 60, "ok"), (NOW - 75 * 60 - 1, "stale")):
        # 一致性规则：backed_up 的 last_success 必须等于最新完整快照的时间，所以快照一起改
        rep.update(last_success=iso(t), last_snapshot=iso(t), snapshots=[{"name": "code-edge", "creation": iso(t), "complete": True}])
        env.vault.write_text(json.dumps(rep), encoding="utf-8")
        assert layer(status(env), "vault")["verdict"] == verdict


# ---------------- 时钟异常：报告时间晚于本机当前时间 ----------------
CENTURY = 36525 * 86400  # 约 100 年：PVE 时钟被错设到 2126 年


def write_vault_ahead(env: Env, ahead: int, kind: str = "backed_up", nonce: str | None = None) -> None:
    """生成 PVE 时钟比本机快 ahead 秒时写出的报告（write_vault 的 host_time 是“当时 - 10 分钟”）。"""
    env.now += ahead
    try:
        env.write_vault(kind, nonce=nonce)
    finally:
        env.now -= ahead


def test_vault_report_from_future_is_clock_anomaly(env: Env) -> None:
    """PVE 时钟被错设到 2126 年时完成过一次备份，改回后宿主机发现时钟回拨、不再发报告。
    本机留着的报告永远不会“超时”：校时后、24 小时后、7 天后都必须判为时钟异常，不能显示正常。"""
    write_vault_ahead(env, CENTURY)
    rep = json.loads(env.vault.read_text(encoding="utf-8"))
    assert rep["last_success"].startswith("2126-") and rep["host_time"].startswith("2126-")
    v = layer(status(env), "vault")  # 校时后（真实入口 build_status）
    assert (v["state"], v["verdict"]) == ("error", "clock")
    assert v["reason"] == "宿主机时间比本机晚 36524 天，可能是 PVE 时钟错误，备份可能已停止"
    s = Settings()
    cfg = state.load_config(s)["vault"]
    for later in (24 * H, 7 * 24 * H):
        v = vault.layer(s, NOW + later, cfg)
        assert (v["state"], v["verdict"]) == ("error", "clock"), later
        assert v["reason"].startswith("宿主机时间比本机晚 ") and "备份可能已停止" in v["reason"]


def test_vault_clock_skew_boundary(env: Env) -> None:
    """允许 300 秒的时钟偏差：比本机晚 299 秒仍按原规则判断，晚 301 秒判为时钟异常。
    只有 host_time 超前（失败的一轮，last_success 是更早的）同样算，并且排在失败前面。"""
    s = Settings()
    cfg = state.load_config(s)["vault"]
    for kind, ahead, verdict in (("backed_up", 299, "ok"), ("backed_up", 301, "clock"), ("failed", 299, "failed"), ("failed", 301, "clock")):
        write_vault_ahead(env, ahead + 600, kind)
        rep = json.loads(env.vault.read_text(encoding="utf-8"))
        assert rep["host_time"] == iso(NOW + ahead)
        assert (rep["last_success"] == rep["host_time"]) == (kind == "backed_up")
        v = vault.layer(s, NOW, cfg)
        assert v["verdict"] == verdict, (kind, ahead, v["reason"])
        if verdict == "clock":
            assert v["state"] == "error" and v["reason"].startswith("宿主机时间比本机晚 5 分钟，可能是 PVE 时钟错误，备份可能已停止")
            assert kind != "failed" or "最近一次备份失败" in v["reason"]  # 其余原因照常列在后面


def test_vault_clock_anomaly_hides_request_done(env: Env) -> None:
    """按请求同步的那份报告来自未来：不能一直显示「已完成」。"""
    nonce = f"{NOW}-0123456789abcdef"
    env.write_request(nonce, at=NOW - 60)
    write_vault_ahead(env, CENTURY, nonce=nonce)
    assert now_state(env) == {"state": "idle"}


def test_vault_clock_anomaly_any_time_hides_request_done(env: Env) -> None:
    """只有 last_success 或只有 last_snapshot 超前（host_time 正常）：与结论用同一个判断，
    显示「时钟异常」时不能同时显示「已完成」。"""
    nonce = f"{NOW}-0123456789abcdef"
    env.write_request(nonce, at=NOW - 60)
    env.write_vault("backed_up", nonce=nonce)
    base = json.loads(env.vault.read_text(encoding="utf-8"))
    assert now_state(env)["state"] == "done"  # 对照：时间都正常时显示完成
    ahead = iso(NOW + 301)
    # backed_up 的 last_success 必须等于最新完整快照的时间（agent 的一致性规则），快照一起改
    only_success = {**base, "last_success": ahead, "snapshots": [{"name": "code-ahead", "creation": ahead, "complete": True}]}
    only_snapshot = {**base, "last_snapshot": ahead}
    for name, rep in (("last_success", only_success), ("last_snapshot", only_snapshot)):
        assert rep["host_time"] == base["host_time"] == iso(NOW - 600)
        env.vault.write_text(json.dumps(rep), encoding="utf-8")
        v = layer(status(env), "vault")
        assert (v["verdict"], v["now"]) == ("clock", {"state": "idle"}), (name, v["verdict"], v["now"])


def test_local_snapshot_clock_skew_shares_threshold(env: Env) -> None:
    """本地快照的时钟异常与保险库用同一个阈值（300 秒）和同一种说法。最新的 15 分钟快照原本在 7 分钟前。"""
    env.shift_snapshots(-(420 + 299))
    st = status(env)["status"]
    assert st["ok"] is True and st["clock_skew"] is False
    env.shift_snapshots(-2)
    st = status(env)["status"]
    assert st["ok"] is False and st["clock_skew"] is True
    assert st["reason"].endswith("的最新快照时间比本机晚 5 分钟，可能是本机时钟被调回过")


@pytest.fixture()
def no_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """system/zfs-vault-agent 缺失：加载器指向一个没有 system/ 的目录。"""
    from snapshot_ui import contract

    monkeypatch.setattr(contract, "PROJECT_ROOT", tmp_path / "no-project")
    contract.vault_agent.cache_clear()
    yield
    contract.vault_agent.cache_clear()


def test_vault_rules_missing_with_request_degrades(env: Env, no_agent, server) -> None:
    """校验脚本缺失、请求文件存在：不抛异常，显示「无法加载校验规则」，接口仍返回严格 JSON。"""
    app = server
    tok = {"X-Snapshot-Token": app.token}
    env.write_request(f"{NOW}-0123456789abcdef", at=NOW - 60)
    for kind in ("backed_up", None):
        env.write_vault(kind)
        v = layer(status(env), "vault")
        assert v["now"]["state"] == "unknown" and v["now"]["error"].startswith("无法加载校验规则（")
        if kind:
            assert v["state"] == "error" and v["reason"].startswith("保险库报告无法使用：无法加载校验规则（")
        else:
            assert v["state"] == "off"
        code, raw = req(app, "GET", "/api/status", tok)
        assert code == 200 and isinstance(raw, dict)
        json.dumps(raw, allow_nan=False)
        assert layer(raw, "vault")["now"]["state"] == "unknown"
    # 仍可以请求立即备份：写请求不需要校验规则
    code, r = req(app, "POST", "/api/vault/now", tok, {})
    assert code == 200 and r["ok"] is True and r["now"]["state"] == "unknown"
    json.dumps(r, allow_nan=False)


def test_vault_only_partial_snapshots_never_count_as_success(env: Env) -> None:
    env.write_vault("only_partial")
    v = layer(status(env), "vault")
    r = v["report"]
    assert r["last_success"] is None and r["last_snapshot"] == NOW - 600 and r["complete_count"] == 0 and r["snapshot_count"] == 30
    # 契约补充（第十轮）：第一次只有部分快照、last_success 为 null 时显示「部分」并说明还没有完整备份，不显示「超时」
    assert v["verdict"] == "partial" and v["state"] == "partial"
    assert v["reason"].startswith("还没有完整的备份；最近一次备份部分完成：rsync")
    # last_success 不为空且过旧时才算超时
    rep = json.loads(env.vault.read_text(encoding="utf-8"))
    rep["last_success"] = iso(NOW - 5 * 3600)
    env.vault.write_text(json.dumps(rep), encoding="utf-8")
    assert layer(status(env), "vault")["verdict"] == "stale"
    # 报告说 backed_up 却没有可用的 last_success：与契约矛盾（backed_up 必有完整快照），整份报告不可用，绝不显示正常
    for bad in (None, "x", 12):
        rep.update(status="backed_up", ok=True, errors=[], last_success=bad)
        env.vault.write_text(json.dumps(rep), encoding="utf-8")
        v = layer(status(env), "vault")
        assert v["state"] == "error" and v["verdict"] is None and v["report"] is None and "last_success" in v["reason"], bad


def test_vault_report_rejected_when_not_contract(env: Env) -> None:
    """是否可用只由 zfs-vault-agent 的 validate_vault_report 决定，原因原样附上。"""
    for kind, why in (("v1", "report contains unknown keys"), ("mismatch", "report inconsistent ok=")):
        env.write_vault(kind)
        v = layer(status(env), "vault")
        assert v["state"] == "error" and v["report"] is None and v["reason"].startswith("保险库报告无法使用：") and why in v["reason"], (kind, v["reason"])
    env.write_vault("backed_up")
    rep = json.loads(env.vault.read_text(encoding="utf-8"))
    for bad in ("awaiting", "skipped_not_due", "unreachable", None, 3):
        env.vault.write_text(json.dumps({**rep, "status": bad, "ok": False}), encoding="utf-8")
        v = layer(status(env), "vault")
        assert v["state"] == "error" and "invalid status" in v["reason"], v["reason"]
    env.vault.write_text("[1, 2]", encoding="utf-8")
    assert layer(status(env), "vault")["state"] == "error"
    # 重复键、NaN 记号：读取也用 agent 的严格解析
    raw = json.dumps(rep)
    for text in (raw[:-1] + ', "status": "backed_up"}', raw.replace('"every_minutes": 20', '"every_minutes": NaN')):
        env.vault.write_text(text, encoding="utf-8")
        v = layer(status(env), "vault")
        assert v["state"] == "error" and v["report"] is None, v["reason"]


def test_vault_needs_local_source_name(env: Env) -> None:
    env.write_vault("backed_up")
    cfg = json.loads(env.config.read_text(encoding="utf-8"))
    del cfg["vault"]["source_name"]
    env.config.write_text(json.dumps(cfg), encoding="utf-8")
    try:
        v = layer(status(env), "vault")
        assert v["state"] == "error" and v["report"] is None and v["reason"] == "保险库报告无法使用：本机未设置保险库电脑名"
        # 电脑名与报告的 source 不一致：agent 拒收，界面同样不可用
        cfg["vault"]["source_name"] = "laptop"
        env.config.write_text(json.dumps(cfg), encoding="utf-8")
        v = layer(status(env), "vault")
        assert v["state"] == "error" and "source mismatch" in v["reason"]
    finally:
        env.write_config()


def test_agent_loader_writes_no_bytecode(tmp_path: Path) -> None:
    """界面加载 system/zfs-vault-agent 时只编译执行源码，不在 system/ 下生成 __pycache__。"""
    import shutil
    import subprocess

    from snapshot_ui import contract

    copy = tmp_path / "system" / "zfs-vault-agent"
    copy.parent.mkdir()
    shutil.copy2(PROJECT_ROOT / "system" / "zfs-vault-agent", copy)
    shutil.copy2(PROJECT_ROOT / "system" / "code_vault_common.py", copy.parent)  # agent 的校验规则都从它导入
    mod = contract.load_script(copy, "agent_copy")
    assert callable(mod.validate_vault_report) and mod.__name__ == "agent_copy"
    assert not (copy.parent / "__pycache__").exists() and not list(tmp_path.rglob("*.pyc"))
    # 真实路径、与线上相同的 python3 -I：system/__pycache__ 不会因此出现或多出文件
    cache = PROJECT_ROOT / "system" / "__pycache__"
    before = sorted(os.listdir(cache)) if cache.exists() else None
    code = f"import sys; sys.path.insert(0, {str(PROJECT_ROOT)!r}); from snapshot_ui import contract; assert contract.vault_agent().validate_vault_report"
    subprocess.run(["/usr/bin/python3", "-I", "-c", code], check=True, timeout=60)
    assert (sorted(os.listdir(cache)) if cache.exists() else None) == before


# 契约补充（第十轮）的一致性规则：直接复用 tests/test_vault_report_consistency.py 的样例，
# 界面的 invalid() 与 code_vault_common / zfs-vault-agent 两个系统校验器结论必须一致
import test_vault_report_consistency as consistency  # noqa: E402  只导入模块，不会重复收集其中的测试
from test_vault_sync import make_v2_report  # noqa: E402

T_NEW, T_OLD = consistency.T_NEW, consistency.T_OLD


def _system_cases() -> list:
    out = []
    for fn, accepted in ((consistency.test_inconsistent_backed_up_rejected, False), (consistency.test_consistent_reports_accepted, True)):
        mark = next(m for m in fn.pytestmark if m.name == "parametrize")
        out += [pytest.param(kw, accepted, id=f"system-{i}") for kw, i in zip(mark.args[1], mark.kwargs["ids"])]
    return out


EXTRA_CASES = [
    # 复审 snap9 第二节第 2 项的两个反例：系统校验器拒绝，界面也必须判为不可用
    pytest.param(dict(status="backed_up", last_success=T_NEW, snapshots=[{"creation": T_NEW, "complete": True}]), False, id="complete_without_name"),
    pytest.param(dict(status="backed_up", last_success="2026-12-13", last_snapshot="2026-12-13T00:00:00Z",
                      snapshots=[{"name": "code-20261213-000000", "creation": "2026-12-13T00:00:00Z", "complete": True}]), False, id="date_only_last_success"),
    pytest.param(dict(status="backed_up", last_success="2026-12-13T10:00:00", snapshots=[consistency.COMPLETE_NEW]), False, id="naive_last_success"),
    pytest.param(dict(status="backed_up", last_success=T_NEW,
                      snapshots=[{"name": "code-20261213-100000", "creation": "2026-12-13T10:00:00", "complete": True}]), False, id="naive_creation"),
    pytest.param(dict(status="partial", last_success="2026-12-13", last_snapshot=T_NEW, snapshots=[consistency.PARTIAL_NEW]), False, id="partial_date_only_last_success"),
    # 复审 snap10 第二节第 1 项：超过 200 条（唯一的完整快照排在第 201 条）、完整快照条目带额外字段
    pytest.param(dict(status="backed_up", last_success="2026-12-13T06:40:00Z",
                      snapshots=[{"name": f"code-{i:03d}", "creation": f"2026-12-13T{10 - i // 60:02d}:{59 - i % 60:02d}:00Z", "complete": False} for i in range(200)]
                      + [{"name": "code-200", "creation": "2026-12-13T06:40:00Z", "complete": True}]), False, id="complete_is_201st"),
    pytest.param(dict(status="backed_up", last_success=T_NEW, snapshots=[{**consistency.COMPLETE_NEW, "size": 1}]), False, id="complete_with_extra_field"),
    # 按时间比较，不按字符串比较：同一时刻的不同写法
    pytest.param(dict(status="backed_up", last_success="2026-12-13T10:00:00+00:00", snapshots=[consistency.COMPLETE_NEW, consistency.COMPLETE_OLD]), True, id="same_instant_utc"),
    pytest.param(dict(status="backed_up", last_success="2026-12-13T02:00:00-08:00", snapshots=[consistency.COMPLETE_NEW, consistency.COMPLETE_OLD]), True, id="same_instant_offset"),
]


@pytest.fixture(scope="module")
def system_validators():
    from conftest import CODE_VAULT_COMMON_PATH, SYSTEM_DIR, load_script_module

    mods = {"common": load_script_module(CODE_VAULT_COMMON_PATH, "cvc_ui_compare"),
            "agent": load_script_module(SYSTEM_DIR / "zfs-vault-agent", "agent_ui_compare")}
    return {k: (lambda rep, m=m: m.validate_vault_report(rep, expected_source="desktop")[1]) for k, m in mods.items()}


@pytest.mark.parametrize("kw, accepted", _system_cases() + EXTRA_CASES)
def test_vault_ui_agrees_with_system_validators(kw: dict, accepted: bool, system_validators) -> None:
    rep = make_v2_report(**kw)
    for name, validate in system_validators.items():
        assert (validate(rep) is None) is accepted, f"系统校验器 {name} 的结论与样例不符：{validate(rep)}"
    why = vault.invalid(rep, "desktop")
    assert (why is None) is accepted, why


def test_vault_inconsistent_report_never_shows_ok(env: Env) -> None:
    """本机留着旧的或损坏的报告时，界面读取后不能显示「正常」：未超时的 09:00 / 10:00 反例也要拒绝。"""
    newest, older = NOW - 600, NOW - 600 - 3600  # 70 分钟前仍在 75 分钟内，单看时间会判为正常
    cases = {
        "只有部分快照": dict(last_success=iso(newest), snapshots=[{"name": "code-b", "creation": iso(newest), "complete": False}]),
        "不是最新完整快照": dict(last_success=iso(older), snapshots=[{"name": "code-b", "creation": iso(newest), "complete": True},
                                                                  {"name": "code-a", "creation": iso(older), "complete": True}]),
        "last_success 为空": dict(last_success=None, snapshots=[{"name": "code-b", "creation": iso(newest), "complete": True}]),
        # 复审 snap9：唯一的完整快照缺少名称（展示时会被丢掉，判定也不能用它）
        "完整快照缺少名称": dict(last_success=iso(newest), snapshots=[{"creation": iso(newest), "complete": True}]),
        # 复审 snap9：last_success 只有日期，最新完整快照恰好是当天零点（UTC）；间隔放宽到 200 分钟，单看时间不会超时
        "last_success 只有日期": dict(last_success="2026-12-13", snapshots=[{"name": "code-b", "creation": "2026-12-13T00:00:00Z", "complete": True}]),
        "last_success 没有时区": dict(last_success="2026-12-13T00:00:00", snapshots=[{"name": "code-b", "creation": "2026-12-13T00:00:00Z", "complete": True}]),
        # 复审 snap10：201 条快照，唯一的完整快照排在第 201 条（展示只到 200 条），时间尚未超时
        "完整快照排在第 201 条": dict(last_success=iso(newest - 200 * 60), snapshots=[
            {"name": f"code-{i:03d}", "creation": iso(newest - i * 60), "complete": i == 200} for i in range(201)]),
        # 复审 snap10：完整快照条目带额外字段
        "完整快照带额外字段": dict(last_success=iso(newest), snapshots=[{"name": "code-b", "creation": iso(newest), "complete": True, "size": 1}]),
    }
    for name, kw in cases.items():
        env.write_vault("backed_up")
        rep = json.loads(env.vault.read_text(encoding="utf-8"))
        rep.update(last_snapshot=iso(newest), **kw)
        rep["effective_config"]["every_minutes"] = 200
        env.vault.write_text(json.dumps(rep), encoding="utf-8")
        v = layer(status(env), "vault")
        assert v["state"] == "error" and v["verdict"] is None and v["report"] is None, (name, v["reason"])
        assert v["reason"].startswith("保险库报告无法使用："), (name, v["reason"])


def test_vault_report_garbage_does_not_crash(env: Env) -> None:
    env.write_vault("garbage")
    v = layer(status(env), "vault")
    assert v["state"] == "error" and v["report"] is None and v["reason"].startswith("保险库报告无法使用：report ")
    json.dumps(status(env), allow_nan=False)


# ---------------- 浏览与对比 ----------------
def ctx_for(env: Env, ds: str, when: int) -> files.Ctx:
    name = max((n for n, t in env.snaps[ds] if t <= when and n.startswith("auto-")), key=lambda n: dict(env.snaps[ds])[n])
    mp = env.data if ds == "rpool/DATA" else env.home
    return files.Ctx(str(mp), name)


def test_list_compares_with_now(env: Env) -> None:
    ctx = ctx_for(env, "rpool/DATA", NOW - 6 * 3600)
    items = {i["name"]: i for i in files.list_dir(ctx, "projects")["items"]}
    assert items["AccountHub"]["state"] == "deleted" and items["AccountHub"]["kind"] == "dir"
    assert items["notes.md"]["state"] == "modified"
    assert items["snapshot-ui"]["state"] == "same"
    assert "new-after-snapshots.txt" not in items
    assert list(items)[0] == "AccountHub"  # 文件夹在前


def test_symlink_is_listed_not_followed(env: Env) -> None:
    ctx = ctx_for(env, "rpool/USERDATA/home", NOW)
    items = {i["name"]: i for i in files.list_dir(ctx, "spp")["items"]}
    assert items["外部链接"]["kind"] == "link" and items["外部链接"]["link"] == "/etc"
    with pytest.raises(files.FileError) as exc:
        files.list_dir(ctx, "spp/外部链接")
    assert exc.value.code == "link"


@pytest.mark.parametrize("bad", ["..", "spp/../..", "/etc", "spp//x", "./spp"])
def test_path_cannot_escape(env: Env, bad: str) -> None:
    ctx = ctx_for(env, "rpool/USERDATA/home", NOW)
    with pytest.raises(files.FileError):
        files.list_dir(ctx, bad)


@pytest.mark.parametrize("bad", ["../x", "a/b", "", "."])
def test_snapshot_name_validated(bad: str) -> None:
    with pytest.raises(files.FileError):
        files.Ctx("/tmp", bad)


def test_missing_snapshot_reports_gone(env: Env) -> None:
    with pytest.raises(files.FileError) as exc:
        files.list_dir(files.Ctx(str(env.data), "auto-frequent-19990101-0000"), "")
    assert exc.value.code == "gone"


def test_unreadable_entries_are_skipped_and_counted(env: Env) -> None:
    ctx = ctx_for(env, "rpool/DATA", NOW)
    locked = Path(ctx.snap_root) / "projects"
    os.chmod(locked, 0o444)  # 能列名字、不能 stat
    try:
        res = files.list_dir(ctx, "projects")
        assert res["items"] == [] and res["skipped"] > 0
        res = files.search(ctx, "", "md", files.Budget(1000, 10, 100))
        assert res["skipped"] >= 1
    finally:
        os.chmod(locked, 0o755)


def test_search_and_limits(env: Env) -> None:
    ctx = ctx_for(env, "rpool/DATA", NOW - 6 * 3600)
    res = files.search(ctx, "", "main", files.Budget(1000, 10, 100))
    assert [i["rel"] for i in res["items"]] == ["projects/image-api/main.py"] and res["truncated"] == ""
    res = files.search(ctx, "", "e", files.Budget(2, 10, 100))
    assert "上限" in res["truncated"]
    res = files.search(ctx, "", "e", files.Budget(1000, 10, 1))
    assert res["truncated"] and len(res["items"]) == 1
    res = files.search(ctx, "", "e", files.Budget(1000, 0, 100))
    assert "秒" in res["truncated"]


def test_deleted_since_lists_outermost_only(env: Env) -> None:
    ctx = ctx_for(env, "rpool/DATA", NOW - 6 * 3600)
    rels = [i["rel"] for i in files.deleted_since(ctx, "", files.Budget(1000, 10, 100))["items"]]
    assert rels == ["desktop/AGENT.PPWIKI.MD", "projects/AccountHub", "projects/image-api"]
    ctx = ctx_for(env, "rpool/DATA", NOW - 3600)
    rels = [i["rel"] for i in files.deleted_since(ctx, "desktop", files.Budget(1000, 10, 100))["items"]]
    assert rels == []


# ---------------- 找回 ----------------
def wait_job(job: restore.Job) -> dict:
    for _ in range(200):
        pub = job.public()
        if pub["state"] in ("done", "failed"):
            return pub
        time.sleep(0.02)
    raise AssertionError("找回任务没有结束")


def test_restore_copies_with_metadata_and_numbering(env: Env) -> None:
    ctx = ctx_for(env, "rpool/USERDATA/home", NOW - 6 * 3600)
    r = restore.Restorer(str(env.restore))
    src = Path(ctx.snap_root) / "spp" / "文档" / "报告.docx"
    os.chmod(src, 0o640)
    pub = wait_job(r.start(ctx, ["spp/文档/报告.docx", "spp/文档/计划.md", "spp/外部链接"]))
    assert pub["state"] == "done" and pub["error_count"] == 0 and pub["result"] == "ok" and pub["copied"] == 3
    base = env.restore / ctx.snapshot / str(env.home).lstrip("/") / "spp"
    dst = base / "文档" / "报告.docx"
    assert dst.read_text(encoding="utf-8") == src.read_text(encoding="utf-8")
    assert int(dst.stat().st_mtime) == int(src.stat().st_mtime)
    assert stat.S_IMODE(dst.stat().st_mode) == 0o640
    assert os.readlink(base / "外部链接") == "/etc"
    assert pub["folder"] == str(base)
    # 再找回一次：同名自动加序号，不覆盖
    pub = wait_job(r.start(ctx, ["spp/文档/报告.docx"]))
    assert pub["items"][0]["renamed"] is True
    assert pub["items"][0]["target"].endswith("文档/报告 (2).docx")
    pub = wait_job(r.start(ctx, ["spp/文档/报告.docx"]))
    assert pub["items"][0]["target"].endswith("报告 (3).docx")


def test_restore_directory_and_nested_selection(env: Env) -> None:
    ctx = ctx_for(env, "rpool/DATA", NOW - 6 * 3600)
    r = restore.Restorer(str(env.restore))
    pub = wait_job(r.start(ctx, ["projects/AccountHub", "projects/AccountHub/package.json"]))
    assert len(pub["items"]) == 1 and pub["copied"] == 2 and pub["total_files"] == 2 and pub["result"] == "ok"
    target = Path(pub["items"][0]["target"])
    assert (target / "src" / "index.js").exists()
    pub = wait_job(r.start(ctx, ["projects/AccountHub"]))
    assert pub["items"][0]["target"].endswith("AccountHub (2)")


def test_restore_refuses_symlinked_target_component(env: Env) -> None:
    ctx = ctx_for(env, "rpool/DATA", NOW)
    elsewhere = env.base / "elsewhere"
    elsewhere.mkdir()
    (env.restore / ctx.snapshot).mkdir(parents=True)
    os.symlink(elsewhere, env.restore / ctx.snapshot / str(env.data).lstrip("/").split("/")[0])
    pub = wait_job(restore.Restorer(str(env.restore)).start(ctx, ["desktop/todo.txt"]))
    assert pub["state"] == "failed" and "不是普通文件夹" in pub["message"]
    assert list(elsewhere.iterdir()) == []


def test_restore_rejects_bad_input(env: Env) -> None:
    ctx = ctx_for(env, "rpool/DATA", NOW)
    r = restore.Restorer(str(env.restore))
    for bad in ([], ["../etc"], ["nope.txt"], "x"):
        with pytest.raises(files.FileError):
            r.start(ctx, bad)


def test_numbered_names() -> None:
    assert restore.numbered("/nonexistent/x") == "/nonexistent/x"


# ---------------- 管理命令 ----------------
def test_admin_call_modes(env: Env) -> None:
    s = Settings()
    assert admin.call(s, "add-dir", [str(env.srv / "app")])["ok"] is True
    assert env.pk_calls()[-1] == {"action": "add-dir", "args": [str(env.srv / "app")]}
    env.set_pkexec("cancel")
    assert admin.call(s, "remove-dir", [str(env.data)]) == {"ok": False, "canceled": True, "error": "已取消，配置未变"}
    env.set_pkexec("authfail")
    assert admin.call(s, "set-keep", ["daily", 3])["canceled"] is True
    env.set_pkexec("error", "path does not exist: /x")
    r = admin.call(s, "vault-add-dir", ["/x"])
    assert r["ok"] is False and "path does not exist" in r["error"]
    env.set_pkexec("garbage")
    assert "没有返回结果" in admin.call(s, "vault-set", ["keep_all_days", 10])["error"]


def test_admin_args_validation(env: Env) -> None:
    s = Settings()
    before = len(env.pk_calls())
    for action, args in [
        ("add-dir", ["relative"]), ("add-dir", ["/a\nb"]), ("set-keep", ["yearly", 1]), ("set-keep", ["daily", 0]),
        ("vault-set", ["rm_rf", 1]), ("vault-set", ["keep_env", "yes"]), ("vault-add-exclude", ["--delete"]),
        ("destroy", ["x"]), ("vault-set", ["every_minutes", True]), ("vault-set", ["keep_last", 3]),
        ("vault-add-dir", []), ("vault-add-dir", ["rel/x"]), ("vault-add-dir", ["/data/x", "-delete"]),
        ("vault-add-dir", ["/data/x", "/a\nb/"]), ("vault-set-dir-excludes", ["/data/x", "--exclude"]),
        ("vault-set-dir-excludes", ["/data/x", *[f"/d{i}/" for i in range(201)]]), ("vault-add-exclude", ["x" * 201]),
    ]:
        assert admin.call(s, action, args)["ok"] is False, (action, args)
    assert len(env.pk_calls()) == before  # 不合法的参数不会交给 pkexec
    assert admin.call(s, "vault-set", ["keep_env", False])["ok"] is True
    assert env.pk_calls()[-1] == {"action": "vault-set", "args": ["keep_env", "false"]}
    assert admin.call(s, "set-keep", ["frequent", 1])["ok"] is True  # 下限 1


def test_admin_dir_pattern_args(env: Env) -> None:
    """新目录连同排除一次提交：vault-add-dir DIR --exclude P ...；已有目录整体替换：vault-set-dir-excludes DIR P ...。"""
    assert admin.validate("vault-add-dir", ["/data/w", "/data/", "/logs/", "/data/"]) == (
        ["/data/w", "--exclude", "/data/", "--exclude", "/logs/"], "")
    assert admin.validate("vault-add-dir", ["/data/w"]) == (["/data/w"], "")
    assert admin.validate("vault-set-dir-excludes", ["/data/w", "/a b/", "*.log"]) == (["/data/w", "/a b/", "*.log"], "")
    assert admin.validate("vault-set-dir-excludes", ["/data/w"]) == (["/data/w"], "")  # 清空
    # 取值范围与 admin 同源：没有 keep_last，新增 keep_all_days
    assert admin.LIMITS["vault"]["keep_all_days"] == {"min": 7, "max": 3650}
    assert admin.LIMITS["vault"]["keep_daily_days"] == {"min": 7, "max": 3650}
    assert "keep_last" not in admin.LIMITS["vault"] and admin.LIMITS["keep"]["max"] == 1000
    env.write_config()
    s = Settings()
    assert admin.call(s, "vault-add-dir", [str(env.data / "work"), "/tmp/"])["ok"] is True
    assert env.pk_calls()[-1] == {"action": "vault-add-dir", "args": [str(env.data / "work"), "--exclude", "/tmp/"]}
    assert state.load_config(s)["vault"]["dir_excludes"] == {str(env.data / "work"): ["/tmp/"]}


# ---------------- HTTP 访问控制 ----------------
@pytest.fixture()
def server(env: Env):
    httpd, app = make_server(Settings(), 0)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield app
    httpd.shutdown()
    httpd.server_close()


def req(app, method: str, path: str, headers: dict | None = None, body: object = None) -> tuple[int, dict | str]:
    conn = http.client.HTTPConnection("127.0.0.1", app.port, timeout=10)
    h = {"Host": f"localhost:{app.port}", **(headers or {})}
    data = json.dumps(body).encode() if body is not None else None
    if data is not None:
        h.setdefault("Content-Type", "application/json")
    conn.request(method, path, body=data, headers=h)
    res = conn.getresponse()
    raw = res.read().decode()
    try:
        return res.status, json.loads(raw)
    except ValueError:
        return res.status, raw


def test_http_guards(server) -> None:
    app = server
    tok = {"X-Snapshot-Token": app.token}
    code, html = req(app, "GET", "/")
    assert code == 200 and app.token in html and "__SNAPSHOT_UI_TOKEN__" not in html
    assert req(app, "GET", "/", {"Host": f"evil.example:{app.port}"})[0] == 421
    assert req(app, "GET", "/api/status")[0] == 403
    assert req(app, "GET", "/api/status", {"X-Snapshot-Token": "wrong"})[0] == 403
    assert req(app, "GET", "/api/status", tok)[0] == 200
    assert req(app, "GET", "/api/status", {**tok, "Sec-Fetch-Site": "cross-site"})[0] == 403
    assert req(app, "POST", "/api/open-folder", {**tok, "Origin": "http://evil.example"}, {"job": "x"})[0] == 403
    assert req(app, "POST", "/api/open-folder", {"Origin": f"http://localhost:{app.port}"}, {"job": "x"})[0] == 403
    assert req(app, "POST", "/api/open-folder", {**tok, "Content-Type": "text/plain"}, {"job": "x"})[0] == 415
    assert req(app, "GET", "/../web/index.html")[0] == 404
    assert req(app, "GET", "/snapshot_ui/server.py")[0] == 404
    code, body = req(app, "GET", "/api/list?ds=rpool/OTHER&snap=x&path=", tok)
    assert code == 404 and body["code"] == "bad_root"
    code, body = req(app, "GET", "/api/list?ds=rpool/DATA&snap=../../etc&path=", tok)
    assert code == 400


def test_http_restore_flow_and_open_folder(server, env: Env) -> None:
    app = server
    tok = {"X-Snapshot-Token": app.token}
    snap = max(n for n, _ in env.snaps["rpool/DATA"] if n.startswith("auto-frequent"))
    code, job = req(app, "POST", "/api/restore", tok, {"ds": "rpool/DATA", "snap": snap, "paths": ["desktop/todo.txt"]})
    assert code == 200
    for _ in range(100):
        code, job = req(app, "GET", f"/api/restore/{job['id']}", tok)
        if job["state"] == "done":
            break
        time.sleep(0.02)
    assert job["state"] == "done"
    code, res = req(app, "POST", "/api/open-folder", tok, {"job": job["id"]})
    assert res["ok"] is True
    for _ in range(50):
        if env.xdg_log.exists():
            break
        time.sleep(0.02)
    assert env.xdg_log.read_text(encoding="utf-8").strip() == res["folder"]
    assert req(app, "POST", "/api/open-folder", tok, {"job": "nope"})[1]["ok"] is False


def test_http_config_and_check_dir(server, env: Env) -> None:
    app = server
    tok = {"X-Snapshot-Token": app.token}
    code, r = req(app, "POST", "/api/config/check-dir", tok, {"path": str(env.data / "projects")})
    assert r["ok"] is True and r["dataset"] == "rpool/DATA" and r["already_covered_by"] == [str(env.data)]
    code, r = req(app, "POST", "/api/config/check-dir", tok, {"path": str(env.data)})
    assert r["ok"] is False and "已经在备份里" in r["error"]
    code, r = req(app, "POST", "/api/config", tok, {"action": "add-dir", "args": [str(env.srv / "app")]})
    assert r["ok"] is True
    code, st = req(app, "GET", "/api/status", tok)
    assert [x["label"] for x in st["roots"]] == ["数据", "家目录", "服务"]


def test_entrypoint_runs_isolated(env: Env, tmp_path: Path) -> None:
    """服务单元用 `python3 -I <项目>/snapshot_ui serve`：隔离模式下也能找到本包并监听 127.0.0.1。"""
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    proc = subprocess.Popen(
        [sys.executable, "-I", str(PROJECT_ROOT / "snapshot_ui"), "serve", "--port", str(port)],
        cwd=str(tmp_path), env={**os.environ, **env.env()}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        line = proc.stdout.readline()
        assert f"http://localhost:{port}/" in line
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
        assert conn.getresponse().status == 200
    finally:
        proc.terminate()
        proc.wait(timeout=5)


# ---------------- 与真实 zfs-autosnap-admin 的参数约定 ----------------
@pytest.mark.parametrize(
    "action,args",
    [
        ("set-keep", ["frequent", 1]),
        ("set-keep", ["weekly", 52]),
        ("vault-set", ["keep_env", False]),
        ("vault-set", ["respect_gitignore", True]),
        ("vault-set", ["every_minutes", 30]),
        ("vault-set", ["keep_all_days", 10]),
        ("vault-set", ["keep_daily_days", 40]),
        ("vault-add-exclude", ["dist/"]),
        ("vault-remove-exclude", ["node_modules/"]),
        ("vault-remove-dir", ["/data/backup"]),
    ],
)
def test_ui_args_accepted_by_real_admin(env: Env, monkeypatch: pytest.MonkeyPatch, capsys, action: str, args: list) -> None:
    """界面生成的参数原样交给编码员实现的 admin（以 root 身份的模拟，不经 pkexec），必须被接受并生效。"""
    from conftest import ADMIN_BIN, FAKELOGGER_BIN, load_script_module

    env.config.unlink()  # 从默认配置开始，vault 段取 admin 的默认值
    clean, err = admin.validate(action, args)
    assert clean is not None, err
    mod = load_script_module(Path(ADMIN_BIN), "zfs_autosnap_admin_contract")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setenv("LOGGER_BIN", FAKELOGGER_BIN)
    monkeypatch.setenv("FAKELOGGER_LOG", str(env.base / "logger.jsonl"))
    rc = mod.main([action, *clean])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0 and payload["ok"] is True, payload
    cfg = state.load_config(Settings())
    assert cfg["error"] is None
    if action == "vault-set":
        assert cfg["vault"][args[0]] == args[1]
    if action == "set-keep":
        assert cfg["keep"][args[0]] == args[1]


# ---------------- 保险库：大规模删除、电脑离线、截断（第九轮契约） ----------------
def test_vault_anomaly(env: Env) -> None:
    env.write_vault("anomaly")
    v = layer(status(env), "vault")
    r = v["report"]
    assert r["anomalies"] == [{"dir": str(env.data / "projects"), "reason": "rsync hit --max-delete=500 (rc=25)",
                               "last_snapshot_before": r["snapshots"][1]["time"], "recoverable_until": NOW - 600 - 1200 + 7 * 86400}]
    assert v["verdict"] == "partial" and v["state"] == "partial"


def test_vault_offline_count_since_last_report(env: Env) -> None:
    env.write_vault("backed_up", offline=4)
    v = layer(status(env), "vault")
    assert v["verdict"] == "ok" and v["reason"] == ""  # 离线轮次本身不算故障
    assert v["report"]["unreachable_since_last_report"] == {"count": 4, "first": NOW - 3 * 3600, "last": NOW - 600 - 1200}
    for bad in (None, 5, "x", [], {"count": -1, "first": None, "last": None}, {"count": True, "first": None, "last": None}):
        rep = json.loads(env.vault.read_text(encoding="utf-8"))
        rep["unreachable_since_last_report"] = bad
        env.vault.write_text(json.dumps(rep), encoding="utf-8")
        assert layer(status(env), "vault")["report"] is None, bad  # 校验器拒收，整份不可用


def test_vault_truncated_report(env: Env) -> None:
    """截断展示只针对已通过校验的报告；校验器本身要求最多 200 条快照、字段取值在枚举内、每条错误不超过 500 字。"""
    env.write_vault("partial")
    rep = json.loads(env.vault.read_text(encoding="utf-8"))
    rep.update(truncated=True, truncated_fields=["snapshots", "errors"])
    env.vault.write_text(json.dumps(rep), encoding="utf-8")
    r = layer(status(env), "vault")["report"]
    assert r["truncated"] is True and r["truncated_fields"] == ["snapshots", "errors"] and r["snapshot_count"] == 30
    for patch in ({"truncated_fields": ["snapshots", "dirs"]}, {"errors": ["x" * 501]}, {"snapshots": rep["snapshots"] * 7},
                  {"triggered_by_nonce": "a" * 65}, {"source": "../etc"}):
        env.vault.write_text(json.dumps({**rep, **patch}), encoding="utf-8")
        assert layer(status(env), "vault")["report"] is None, list(patch)


# ---------------- 立即备份：写请求文件，状态按报告的 triggered_by_nonce 和时间判断 ----------------
def now_state(env: Env) -> dict:
    return layer(status(env), "vault")["now"]


def test_vault_request_states(env: Env) -> None:
    s = Settings()
    env.write_vault("backed_up")
    assert now_state(env) == {"state": "idle"}
    r = vault.request_now(s, NOW)
    nonce = env.request_nonce()
    assert r["ok"] is True and r["now"] == {"state": "requested", "requested_at": NOW}
    assert contract.vault_agent().validate_request_nonce(nonce) == nonce and len(nonce) <= 64
    st = (env.request_dir / "request").stat()
    assert oct(st.st_mode & 0o777) == "0o644" and int(st.st_mtime) == NOW
    assert sorted(os.listdir(env.request_dir)) == ["request"]  # 原子替换，不留临时文件
    # 已请求、未超时：不重复写
    r = vault.request_now(s, NOW + 30)
    assert r["repeated"] is True and env.request_nonce() == nonce
    # 限流时宿主机最多晚 10 分钟执行：9 分钟仍算等待中，超过 10 分钟才算迟迟未开始
    env.write_request(nonce, at=NOW - 9 * 60)
    assert now_state(env)["state"] == "requested"
    env.write_request(nonce, at=NOW - 11 * 60)
    assert now_state(env)["state"] == "late"
    # 报告回填了这个 nonce：按 status 判断，完成时间取 host_time
    env.write_request(nonce, at=NOW - 12 * 60)
    env.write_vault("backed_up", nonce=nonce)
    assert now_state(env) == {"state": "done", "requested_at": NOW - 720, "finished_at": NOW - 600, "status": "backed_up"}
    for kind in ("partial", "failed", "anomaly"):
        env.write_vault(kind, nonce=nonce)
        n = now_state(env)
        assert n["state"] == "failed" and n["status"] == ("failed" if kind == "failed" else "partial"), kind
    # 完成超过 30 分钟后不再提示
    env.write_request(nonce, at=NOW - 6 * 3600)
    env.write_vault("stale", nonce=nonce)
    assert now_state(env) == {"state": "idle"}
    # 请求 10 分钟以后才生成的报告没有带这个 nonce：请求早已处理过，被之后的定时报告覆盖
    env.write_request(nonce, at=NOW - 3600)
    env.write_vault("backed_up")
    assert now_state(env) == {"state": "idle"}
    # 报告在等待窗口内生成、没带 nonce：仍在等待（定时轮次与请求互不覆盖）
    env.write_request(nonce, at=NOW - 11 * 60)
    assert now_state(env)["state"] == "late"
    # late 时可以再次请求：换一个新的 nonce
    env.write_vault(None)
    assert vault.request_now(s, NOW)["now"]["state"] == "requested" and env.request_nonce() != nonce


def test_vault_request_nonce_matches_agent(env: Env) -> None:
    """请求文件的读取与 zfs-vault-agent 一致：超过 64 字节无效，只去掉结尾的换行。"""
    env.write_vault("backed_up")
    for raw, ok in (("a" * 63 + "\n", True), ("a" * 64, True), ("a" * 64 + "\n", False), (" abc\n", False), ("abc \n", False)):
        (env.request_dir / "request").write_bytes(raw.encode())
        assert (now_state(env)["state"] != "idle") is ok, repr(raw)
    (env.request_dir / "request").write_bytes(b"\xff\xfe")
    assert now_state(env) == {"state": "idle"}
    env.write_request(None)


def test_vault_request_not_installed_and_symlink(env: Env, tmp_path: Path) -> None:
    s = Settings()
    (env.request_dir).rmdir()
    assert now_state(env) == {"state": "not_installed"}
    assert vault.request_now(s, NOW) == {"ok": False, "error": "保险库尚未安装", "now": {"state": "not_installed"}}
    # 请求目录是符号链接：按未安装处理，不写入
    target = tmp_path / "elsewhere"
    target.mkdir()
    env.request_dir.symlink_to(target)
    assert vault.request_now(s, NOW)["ok"] is False and list(target.iterdir()) == []
    env.request_dir.unlink()
    env.request_dir.mkdir()
    # request 是指向别处的符号链接：读取时忽略，写入时替换链接本身，不写穿
    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")
    (env.request_dir / "request").symlink_to(outside)
    assert now_state(env) == {"state": "idle"}
    assert vault.request_now(s, NOW)["ok"] is True
    assert outside.read_text(encoding="utf-8") == "keep" and not (env.request_dir / "request").is_symlink()


# ---------------- 修改目录：与真实 zfs-autosnap-admin 的约定（a0fa369） ----------------
def _real_admin(env: Env, monkeypatch: pytest.MonkeyPatch):
    from conftest import ADMIN_BIN, FAKELOGGER_BIN, load_script_module

    from conftest import FAKEFINDMNT_BIN

    mod = load_script_module(Path(ADMIN_BIN), "zfs_autosnap_admin_replace")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setenv("FINDMNT_BIN", FAKEFINDMNT_BIN)  # 新版 admin 用 findmnt 核实挂载来源
    monkeypatch.setenv("LOGGER_BIN", FAKELOGGER_BIN)
    monkeypatch.setenv("FAKELOGGER_LOG", str(env.base / "logger.jsonl"))
    return mod


def _write_trusted_config(env: Env) -> None:
    """replace-dir 需要已保存的“目录→数据集”映射（正常运行时由 zfs-autosnap 写入）。"""
    cfg = json.loads(env.config.read_text(encoding="utf-8"))
    cfg["dir_datasets"] = {str(env.data): "rpool/DATA", str(env.home / "spp"): "rpool/USERDATA/home"}
    cfg["vault"] = dict(state.VAULT_DEFAULT)  # 真实 admin 会校验整个配置：保险库目录必须在 /data 下
    env.config.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def test_replace_dir_with_real_admin(env: Env, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    mod = _real_admin(env, monkeypatch)
    _write_trusted_config(env)
    old, new = str(env.home / "spp"), str(env.srv / "app")
    # 被拒绝：新目录不存在；配置文件一个字节都不变
    before = env.config.read_bytes()
    clean, _ = admin.validate("replace-dir", [old, str(env.srv / "nope")])
    assert mod.main(["replace-dir", *clean]) != 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False and "路径不存在" in payload["error"]
    assert env.config.read_bytes() == before
    # 成功：一次调用完成替换，旧数据集不再被覆盖时标记为逐步过期
    clean, _ = admin.validate("replace-dir", [old, new])
    assert mod.main(["replace-dir", *clean]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["retired_dataset"] == "rpool/USERDATA/home"
    cfg = state.load_config(Settings())
    assert cfg["error"] is None and cfg["dirs"] == [str(env.data), new]


def test_vault_replace_dir_with_real_admin(env: Env, real_data: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    mod = _real_admin(env, monkeypatch)
    proj, other = str(real_data / "proj"), str(real_data / "other")
    _vault_config(env, [proj, other])
    before = env.config.read_bytes()
    for bad_new, why in ((f"{proj}/src", "overlaps"), ("/tmp", "保险库目录必须位于 /data/ 下"), (f"{other}/nope", "路径不存在"),
                         (f"{other}/sub/", "路径必须为规范形式"), (str(real_data / "link"), "路径含符号链接")):
        clean, err = admin.validate("vault-replace-dir", [other, bad_new])
        assert clean is not None, err
        assert mod.main(["vault-replace-dir", *clean]) != 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is False and why in payload["error"], payload
        assert env.config.read_bytes() == before  # 被拒绝时不写配置
    clean, _ = admin.validate("vault-replace-dir", [other, f"{other}/sub"])
    assert mod.main(["vault-replace-dir", *clean]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert state.load_config(Settings())["vault"]["dirs"] == [proj, f"{other}/sub"]


def test_replace_args_validation(env: Env) -> None:
    s = Settings()
    for args in (["/a"], ["/a", "rel"], ["/a", "/a"], ["/a", "/b\nc"], ["/a", "/b", "/c"]):
        assert admin.call(s, "replace-dir", args)["ok"] is False
    assert env.pk_calls() == []
    r = admin.call(s, "vault-replace-dir", ["/data/a", "/data/b"])
    assert r["ok"] is True and env.pk_calls()[-1] == {"action": "vault-replace-dir", "args": ["/data/a", "/data/b"]}


# ---------------- 保险库目录：真实 admin 要求在 /data/ 下、实际存在、不含符号链接 ----------------
@pytest.fixture()
def real_data() -> Path:
    """在本项目的 .pp/tmp 里建一次性目录（位于 /data 下的真实路径），测完删除。"""
    parent = PROJECT_ROOT / ".pp" / "tmp"
    parent.mkdir(parents=True, exist_ok=True)
    if not str(parent).startswith("/data/") or os.path.realpath(parent) != str(parent):
        pytest.skip("项目不在 /data 下的真实路径中，无法满足 admin 对保险库目录的要求")
    base = parent / f"contract-{os.getpid()}-{os.urandom(4).hex()}"
    for d in ("proj/src", "proj/data", "proj/logs", "proj/web/node_modules/react", "proj/.venv-x/bin", "other/sub"):
        (base / d).mkdir(parents=True)
    (base / "proj" / "src" / "main.py").write_text("print(1)\n" * 100, encoding="utf-8")
    (base / "proj" / "data" / "db.bin").write_bytes(b"d" * 50_000)
    (base / "proj" / "logs" / "app.log").write_text("log\n" * 300, encoding="utf-8")
    (base / "proj" / "web" / "node_modules" / "react" / "index.js").write_text("r" * 7000, encoding="utf-8")
    (base / "proj" / ".gitignore").write_text("logs/\n", encoding="utf-8")
    (base / "link").symlink_to(base / "other")
    yield base
    import shutil

    shutil.rmtree(base)


def _vault_config(env: Env, dirs: list[str], dir_excludes: dict | None = None) -> None:
    cfg = json.loads(env.config.read_text(encoding="utf-8"))
    cfg["vault"] = {**state.VAULT_DEFAULT, "dirs": dirs, "dir_excludes": dir_excludes or {}}
    env.config.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def test_vault_dir_patterns_with_real_admin(env: Env, real_data: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """界面勾选生成的 vault-add-dir DIR --exclude /sub/ 与 vault-set-dir-excludes DIR /sub/ 被真实 admin 接受；报错为中文原文。"""
    mod = _real_admin(env, monkeypatch)
    proj, other = str(real_data / "proj"), str(real_data / "other")
    _vault_config(env, [other])

    def run(action: str, args: list) -> tuple[int, dict]:
        clean, err = admin.validate(action, args)
        assert clean is not None, err
        rc = mod.main([action, *clean])
        return rc, json.loads(capsys.readouterr().out)

    rc, out = run("vault-add-dir", [proj, "/data/", "/logs/"])
    assert rc == 0 and out["ok"] is True, out
    v = state.load_config(Settings())["vault"]
    assert v["dirs"] == [other, proj] and v["dir_excludes"] == {proj: ["/data/", "/logs/"]}
    rc, out = run("vault-set-dir-excludes", [proj, "/data/"])
    assert rc == 0 and state.load_config(Settings())["vault"]["dir_excludes"] == {proj: ["/data/"]}
    rc, out = run("vault-set-dir-excludes", [proj])
    assert rc == 0 and state.load_config(Settings())["vault"]["dir_excludes"] == {}
    before = env.config.read_bytes()
    for action, args, why in (
        ("vault-add-dir", [str(real_data / "nope")], "路径不存在"),
        ("vault-add-dir", [str(real_data / "link")], "路径含符号链接"),
        ("vault-add-dir", [f"{real_data}/other/../other"], "路径不能包含"),
        ("vault-add-dir", [f"{other}/sub"], "overlaps"),
        ("vault-set-dir-excludes", [proj, "/a..b/"], ".."),
    ):
        rc, out = run(action, args)
        assert rc != 0 and out["ok"] is False and why in out["error"], (args, out)
    assert env.config.read_bytes() == before


def _has_readonly_admin() -> bool:
    from conftest import ADMIN_BIN

    text = Path(ADMIN_BIN).read_text(encoding="utf-8")
    return "vault-check-dir DIR" in text and "vault-preview DIR" in text


@pytest.mark.skipif(not _has_readonly_admin(), reason="真实 admin 还没有第六轮的只读子命令 vault-check-dir / vault-preview")
def test_readonly_commands_with_real_admin(env: Env, real_data: Path) -> None:
    """以本机用户身份直接运行真实 admin（不经 pkexec、不模拟 root），界面后端能解析它的输出。"""
    from conftest import ADMIN_BIN

    s = Settings()
    s.admin = ADMIN_BIN
    proj, other = str(real_data / "proj"), str(real_data / "other")
    _vault_config(env, [other])
    assert admin.check_dir(s, proj) == {"ok": True, "error": None, "path": proj, "overlaps": [], "contained_in": None, "same": False}
    r = admin.check_dir(s, f"{other}/sub")
    assert r["ok"] is False and r["contained_in"] == other and r["same"] is False and r["overlaps"] == [other]
    r = admin.check_dir(s, other)
    assert r["ok"] is False and r["same"] is True
    r = admin.check_dir(s, "/tmp")
    assert r["ok"] is False and "保险库目录必须位于 /data/ 下" in r["error"]
    r = admin.preview(s, proj, 2)
    assert r["ok"] is True and r["parent"] is None and r["tree"]["name"] == "proj", r
    kids = {c["name"]: c for c in r["tree"]["children"]}
    assert kids[".venv-x"]["excluded_by"] == "全局 .venv*/"
    assert kids["logs"]["excluded_by"] == ".gitignore" and kids["logs"]["included_bytes"] == 0
    assert kids["src"]["excluded_by"] is None and kids["src"]["included_bytes"] == 900
    web = {c["name"]: c for c in kids["web"]["children"]}
    assert web["node_modules"]["excluded_by"] == "全局 node_modules/" and web["node_modules"]["total_bytes"] == 7000
    assert r["tree"]["total_bytes"] >= r["tree"]["included_bytes"] >= 50_900
    # 已在保险库里的目录：按父目录的单独排除预演，标出是哪条规则
    _vault_config(env, [proj], {proj: ["/data/"]})
    r = admin.preview(s, proj, 1)
    assert {c["name"]: c["excluded_by"] for c in r["tree"]["children"]}["data"] == "本目录 /data/"
    r = admin.preview(s, f"{proj}/src", 2)
    assert r["ok"] is True and r["parent"] == proj and r["tree"]["included_bytes"] == 900


# ---------------- 新接口：检查、预演、找候选、立即备份 ----------------
def test_http_vault_check_and_preview(server, env: Env) -> None:
    from urllib.parse import urlencode

    app = server
    tok = {"X-Snapshot-Token": app.token}
    work = env.add_vault_fixture()

    def get(url: str, **q) -> dict:
        code, body = req(app, "GET", f"{url}?{urlencode(q)}", tok)
        assert code == 200
        return body

    r = get("/api/vault/check", path=str(work))
    assert r["ok"] is True and r["contained_in"] is None and r["same"] is False
    r = get("/api/vault/check", path=str(env.data / "projects" / "snapshot-ui"))
    assert r["ok"] is False and r["contained_in"] == str(env.data / "projects") and r["same"] is False
    assert get("/api/vault/check", path=str(env.data / "desktop"))["same"] is True
    assert "路径不存在" in get("/api/vault/check", path=str(work / "nope"))["error"]
    assert get("/api/vault/check", path="relative")["error"] == "请输入以 / 开头的完整路径"
    r = get("/api/vault/preview", path=str(work), depth="2")
    assert r["ok"] is True and r["tree"]["name"] == "cc-relay" and r["depth"] == 2
    assert r["complete"] is True and r["incomplete_reason"] is None
    kids = {c["name"]: c for c in r["tree"]["children"]}
    assert kids[".venv-linux"]["excluded_by"] == "全局 .venv*/" and kids["logs"]["excluded_by"] == ".gitignore"
    assert kids["data"]["included_bytes"] == 2 * 1024**3 + 460 * 1024**2
    assert {c["name"]: c["excluded_by"] for c in kids["frontend"]["children"]}["node_modules"] == "全局 node_modules/"
    # depth 限制在 1–5；只读命令不经 pkexec
    get("/api/vault/preview", path=str(work), depth="99")
    get("/api/vault/preview", path=str(work), depth="x")
    calls = [json.loads(x) for x in env.admin_log.read_text(encoding="utf-8").splitlines()]
    assert [c[c.index("--depth") + 1] for c in calls if c[0] == "vault-preview"] == ["2", "5", "2"]
    assert all(c[c.index("--timeout") + 1] == "8" for c in calls if c[0] == "vault-preview")
    assert env.pk_calls() == []
    env.set_admin(preview_error="rsync preview timed out after 8.0s")
    assert get("/api/vault/preview", path=str(work)) == {"ok": False, "error": "rsync preview timed out after 8.0s"}
    # 预演不完整：complete 和原因一路传到界面，仍然返回预览结果
    env.set_admin(preview_incomplete="部分文件或目录无法读取，预览结果不完整 (rsync rc=23)")
    r = get("/api/vault/preview", path=str(work))
    assert r["ok"] is True and r["complete"] is False and r["incomplete_reason"].endswith("(rsync rc=23)") and r["tree"]["children"]
    env.set_admin()


def test_http_vault_candidates_and_now(server, env: Env) -> None:
    app = server
    tok = {"X-Snapshot-Token": app.token}
    work = env.add_vault_fixture()
    (env.data / "backup" / "old").mkdir()
    write_partial = env.data / "backup" / "old" / "cc-relay"
    write_partial.mkdir()
    for n in ("README.md", "docs", "unrelated"):
        (write_partial / n).mkdir()
    (env.data / "links").mkdir()
    (env.data / "links" / "cc-relay").symlink_to(work)  # 符号链接不算候选
    kids = sorted(os.listdir(work))
    code, r = req(app, "POST", "/api/vault/candidates", tok, {"name": "cc-relay", "children": kids})
    assert code == 200 and r["ok"] is True
    assert [c["path"] for c in r["candidates"]] == [str(work), str(write_partial)]
    assert r["candidates"][0]["exact"] is True and r["candidates"][0]["matched"] == len(kids)
    assert r["candidates"][1]["matched"] == 2 and r["candidates"][1]["exact"] is False
    for bad in ("../x", "a/b", "", ".."):
        assert req(app, "POST", "/api/vault/candidates", tok, {"name": bad, "children": []})[1]["ok"] is False
    assert req(app, "POST", "/api/vault/candidates", tok, {"name": "没有这个", "children": []})[1]["candidates"] == []
    # 立即备份：要 token，只接受 JSON
    assert req(app, "POST", "/api/vault/now", {}, {})[0] == 403
    code, r = req(app, "POST", "/api/vault/now", tok, {})
    assert r["ok"] is True and r["now"]["state"] == "requested"
    code, st = req(app, "GET", "/api/status", tok)
    assert layer(st, "vault")["now"]["state"] == "requested"


def test_candidates_scan_is_bounded(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from snapshot_ui import locate

    env.add_vault_fixture()
    monkeypatch.setattr(locate, "MAX_SECONDS", -1)
    r = locate.find(Settings(), str(env.data), "cc-relay", [])
    assert r["ok"] is True and r["complete"] is False and r["candidates"] == []


@pytest.mark.skipif(not _has_readonly_admin(), reason="真实 admin 还没有只读子命令 vault-preview")
def test_b7_wildcard_rule_hits_sibling_with_real_rsync(env: Env, real_data: Path) -> None:
    """审查 B7 的反向验证（真实 admin + 真实 rsync 预演）：名称含通配符的目录写成规则会连带排除同级的同名目录，
    所以界面禁止为这类路径生成规则；只勾选 xy/build 时，x*/build 不受影响。"""
    from conftest import ADMIN_BIN

    s = Settings()
    s.admin = ADMIN_BIN
    proj = real_data / "proj"
    for d in ("x*/build", "xy/build"):
        (proj / d).mkdir(parents=True)
        (proj / d / "f.txt").write_text("f\n" * 50, encoding="utf-8")

    def builds(pats: list[str]) -> dict[str, str | None]:
        _vault_config(env, [str(proj)], {str(proj): pats})
        r = admin.preview(s, str(proj), 2)
        assert r["ok"] is True, r
        kids = {c["name"]: c for c in r["tree"]["children"]}
        return {n: {c["name"]: c for c in kids[n]["children"]}["build"]["excluded_by"] for n in ("x*", "xy")}

    hit = builds(["/x*/build/"])
    assert hit["x*"] and hit["xy"], hit  # 通配符规则误伤了 xy/build：这正是界面要禁止的
    only = builds(["/xy/build/"])
    assert only["xy"] and only["x*"] is None, only


@pytest.mark.skipif(not _has_readonly_admin(), reason="真实 admin 还没有只读子命令 vault-preview")
def test_preview_complete_flag_with_real_admin(env: Env, real_data: Path) -> None:
    """真实 admin（be2057d）的 vault-preview：rsync rc=23 时 complete=false 并给出原因；界面后端原样传下去。"""
    from conftest import ADMIN_BIN

    s = Settings()
    s.admin = ADMIN_BIN
    proj = real_data / "proj"
    _vault_config(env, [str(real_data / "other")])
    r = admin.preview(s, str(proj), 2)
    assert r["ok"] is True and r["complete"] is True and r["incomplete_reason"] is None
    locked = proj / "src" / "private"
    locked.mkdir()
    (locked / "k.txt").write_text("k", encoding="utf-8")
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("以 root 运行时无法制造不可读目录")
        r = admin.preview(s, str(proj), 2)
        assert r["ok"] is True and r["complete"] is False, r
        assert "rc=23" in r["incomplete_reason"] and r["tree"]["name"] == "proj"
    finally:
        locked.chmod(0o755)
