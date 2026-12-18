"""界面审查（afb1723，BLOCKED）阻断项的后端复现测试：每条都先在原实现上失败，修复后通过。

B1 找回路径安全、B2 找回结果如实统计、B3 无权限不当成已删除、B4 选择上限与深目录、B5 健康判断、
B6 异常数值不破坏状态接口、B9 已停止备份的数据集仍可浏览找回；另补 CSP 响应头断言。
全部在临时目录里的假环境中运行，不读写真实的 /etc、/var/lib、/data。
"""

from __future__ import annotations

import contextlib
import datetime
import json
import os
import resource
import shutil
import signal
import sys
import threading
import time
from pathlib import Path

import pytest

from snapui_env import NOW, PROJECT_ROOT, Env, iso

sys.path.insert(0, str(PROJECT_ROOT))

from snapshot_ui import files, restore, state  # noqa: E402
from snapshot_ui.server import CSP, make_server  # noqa: E402
from snapshot_ui.settings import Settings  # noqa: E402

TERMINAL = ("done", "failed", "error")


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    e = Env(tmp_path).build(frequent=12, hourly=8, daily=2)
    for k, v in e.env().items():
        monkeypatch.setenv(k, v)
    return e


def ctx_at(env: Env, ds: str, when: int) -> files.Ctx:
    name = max(((n, t) for n, t in env.snaps[ds] if t <= when), key=lambda x: x[1])[0]
    mp = env.data if ds == "rpool/DATA" else env.home
    return files.Ctx(str(mp), name)


def finish(job: restore.Job, seconds: float = 20) -> dict:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        pub = job.public()
        if pub["state"] in TERMINAL:
            return pub
        time.sleep(0.02)
    raise AssertionError(f"找回任务没有进入结束状态，停在 {job.public()['state']}")


def tree_files(p: Path) -> list[str]:
    return sorted(str(x.relative_to(p)) for x in p.rglob("*"))


# ---------------- B1 找回路径安全 ----------------
def test_b1_restore_root_symlink_is_refused(env: Env) -> None:
    ctx = ctx_at(env, "rpool/DATA", NOW)
    elsewhere = env.base / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere, env.restore)
    pub = finish(restore.Restorer(str(env.restore)).start(ctx, ["desktop/todo.txt"]))
    assert pub["state"] != "done" and "链接" in pub["message"]
    assert pub["items"] == [] and tree_files(elsewhere) == []


def test_b1_target_swapped_to_symlink_during_copy(env: Env) -> None:
    """复制到一半时把正在写入的目标目录换成指向别处的链接：后续内容仍写进原来那个目录，不会写到别处。"""
    ctx = ctx_at(env, "rpool/DATA", NOW - 6 * 3600)
    elsewhere = env.base / "elsewhere"
    elsewhere.mkdir()
    target = env.restore / ctx.snapshot / str(env.data).lstrip("/") / "projects" / "AccountHub"
    first = target / "package.json"  # 子项按名称排序，先复制 package.json，再进入 src/
    done: list[int] = []

    def hook(frame, event, arg) -> None:  # 在找回线程里每次函数调用时检查；与实现细节无关
        if not done and os.path.lexists(first):
            done.append(1)
            os.rename(target, target.with_name("AccountHub.moved"))
            os.symlink(elsewhere, target)

    threading.setprofile(hook)
    try:
        job = restore.Restorer(str(env.restore)).start(ctx, ["projects/AccountHub"])
    finally:
        threading.setprofile(None)  # type: ignore[arg-type]
    finish(job)
    assert done, "没有触发替换"
    assert tree_files(elsewhere) == [], "写到了链接指向的其他目录"
    assert (target.with_name("AccountHub.moved") / "src" / "index.js").exists()


# ---------------- B2 找回结果如实统计 ----------------
def test_b2_unreadable_source_is_a_failure_not_a_success(env: Env) -> None:
    ctx = ctx_at(env, "rpool/USERDATA/home", NOW)
    src = Path(ctx.snap_root) / "spp" / "文档" / "报告.docx"
    os.chmod(src, 0)
    try:
        pub = finish(restore.Restorer(str(env.restore)).start(ctx, ["spp/文档/报告.docx"]))
    finally:
        os.chmod(src, 0o644)
    assert pub["state"] == "failed", pub
    assert pub["copied"] == 0 and pub["failed"] == 1 and pub["items"] == []
    dst = env.restore / ctx.snapshot / str(env.home).lstrip("/") / "spp" / "文档" / "报告.docx"
    assert not dst.exists()


def test_b2_partial_directory_counts_and_lists_only_success(env: Env) -> None:
    ctx = ctx_at(env, "rpool/USERDATA/home", NOW)
    bad = Path(ctx.snap_root) / "spp" / "文档" / "报告.docx"
    os.chmod(bad, 0)
    try:
        pub = finish(restore.Restorer(str(env.restore)).start(ctx, ["spp/文档"]))
    finally:
        os.chmod(bad, 0o644)
    assert pub["state"] == "done" and pub["result"] == "partial"
    assert pub["copied"] == 1 and pub["failed"] == 1 and pub["skipped"] == 0
    assert len(pub["items"]) == 1 and pub["items"][0]["partial"] is True
    target = Path(pub["items"][0]["target"])
    assert not (target / "报告.docx").exists() and len(list(target.iterdir())) == 1


def test_b2_interrupted_write_leaves_no_half_file(env: Env) -> None:
    """写到一半失败（这里用文件大小上限模拟磁盘写满）：删掉写了一半的文件，计为失败。"""
    ctx = ctx_at(env, "rpool/DATA", NOW)
    big = Path(ctx.snap_root) / "desktop" / "big.bin"
    big.write_bytes(b"x" * (3 * 1024 * 1024))
    old_sig = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (1536 * 1024, hard))
    try:
        pub = finish(restore.Restorer(str(env.restore)).start(ctx, ["desktop/big.bin"]))
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
        signal.signal(signal.SIGXFSZ, old_sig)
        big.unlink()
    dst = env.restore / ctx.snapshot / str(env.data).lstrip("/") / "desktop" / "big.bin"
    assert not dst.exists(), "留下了写了一半的文件"
    assert pub["state"] == "failed" and pub["copied"] == 0 and pub["failed"] == 1


# ---------------- B3 无权限不当成已删除 ----------------
def test_b3_unreadable_live_dir_is_unknown_not_deleted(env: Env) -> None:
    ctx = ctx_at(env, "rpool/DATA", NOW - 6 * 3600)
    live = env.data / "projects"
    os.chmod(live, 0)
    try:
        listed = files.list_dir(ctx, "projects/snapshot-ui")
        budget = files.Budget(1000, 10, 1000)
        gone = files.deleted_since(ctx, "", budget)
    finally:
        os.chmod(live, 0o755)
    assert {i["state"] for i in listed["items"]} == {"unknown"}, listed["items"]
    assert listed["live"] == "forbidden"
    # 现在无法读取的位置里的条目不能进入误删结果；结果标为不完整
    assert all(not i["rel"].startswith("projects/") for i in gone["items"]), gone["items"]
    assert gone["unknown"] >= 1 and gone["incomplete"]


def test_b3_missing_parent_still_means_deleted(env: Env) -> None:
    ctx = ctx_at(env, "rpool/DATA", NOW - 6 * 3600)
    listed = files.list_dir(ctx, "projects/AccountHub")  # 现在整个文件夹都不在了
    assert {i["state"] for i in listed["items"]} == {"deleted"} and listed["live"] == "missing"


# ---------------- B4 选择上限与深目录 ----------------
@contextlib.contextmanager
def deep_chain(top: Path, levels: int):
    """在 top 下逐级建 levels 层名为 d 的文件夹，用完删掉。
    shutil.rmtree（pytest 清理临时目录也用它）每层要占一个描述符，层数超过 ulimit -n（常见 1024）就删不掉，
    会一直留在 /tmp/pytest-of-<用户>/ 里，之后每次启动 pytest 都重试删除。所以由建它的地方负责删。"""
    top.mkdir()
    try:
        fd = os.open(top, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for _ in range(levels):  # os.makedirs 本身是递归实现，这里逐级创建
                os.mkdir("d", dir_fd=fd)
                nfd = os.open("d", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
                os.close(fd)
                fd = nfd
        finally:
            os.close(fd)
        yield top
    finally:
        # 每次把第二层整体上移一层、删掉空出来的第一层：只用到 top 下两层的路径，不占额外描述符
        hop = top / "hop"
        while (top / "d").exists():
            if (top / "d" / "d").exists():
                os.rename(top / "d" / "d", hop)
            os.rmdir(top / "d")
            if hop.exists():
                os.rename(hop, top / "d")
        shutil.rmtree(top)


def test_b4_deep_tree_reaches_visible_terminal_state(env: Env) -> None:
    ctx = ctx_at(env, "rpool/DATA", NOW)
    with deep_chain(Path(ctx.snap_root) / "desktop" / "deep", 1020) as deep:
        (deep / "top.txt").write_text("top\n", encoding="utf-8")
        pub = finish(restore.Restorer(str(env.restore)).start(ctx, ["desktop/deep"]), seconds=60)
    assert pub["state"] in ("done", "failed") and pub["failed"] >= 1
    assert any("层" in e for e in pub["errors"]), pub["errors"]
    assert not deep.exists()


def test_b4_limit_is_published_for_the_ui(env: Env) -> None:
    st = state.build_status(Settings())
    assert st["limits"]["restore_max_items"] == restore.MAX_ITEMS


# ---------------- B5 健康判断 ----------------
def test_b5_every_configured_dir_counts(env: Env) -> None:
    notzfs = env.base / "notzfs"
    notzfs.mkdir()
    env.write_config(dirs=[str(env.data), str(env.home / "spp"), str(notzfs)])
    st = state.build_status(Settings())["status"]
    assert st["ok"] is False and str(notzfs) in st["reason"]


def test_b5_future_snapshot_is_clock_anomaly(env: Env) -> None:
    env.shift_snapshots(-2 * 3600)  # 快照时间比现在还晚 2 小时
    st = state.build_status(Settings())["status"]
    assert st["ok"] is False and "时钟" in st["reason"]


# ---------------- B6 异常数值 ----------------
def test_b6_bad_numbers_degrade_to_unknown(env: Env) -> None:
    """配置里的异常数值不破坏状态：保险库频率回到默认值，停止时间变成未知，接口仍是严格 JSON。"""
    cfg = json.loads(env.config.read_text(encoding="utf-8"))
    cfg["vault"]["every_minutes"] = 1e308
    cfg["retired"] = {"rpool/OLD": 1e300, "rpool/OLD2": 10 ** 30}
    env.config.write_text(json.dumps(cfg), encoding="utf-8")
    st = state.build_status(Settings())
    text = json.dumps(st, allow_nan=False)  # 严格 JSON：不能出现 NaN / Infinity
    assert st["config"]["vault"]["every_minutes"] == 20
    assert st["config"]["retired"] == {"rpool/OLD": None, "rpool/OLD2": None}
    json.loads(text, parse_constant=lambda c: pytest.fail(f"接口里出现了 {c}"))


def test_b6_nan_tokens_in_config_file(env: Env) -> None:
    raw = env.config.read_text(encoding="utf-8").replace('"every_minutes": 20', '"every_minutes": NaN')
    assert "NaN" in raw
    env.config.write_text(raw, encoding="utf-8")
    st = state.build_status(Settings())
    json.dumps(st, allow_nan=False)
    assert st["config"]["error"] is None and st["config"]["vault"]["every_minutes"] == 20  # NaN 记号当作缺失


@pytest.fixture()
def server(env: Env):
    httpd, app = make_server(Settings(), 0)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield app
    httpd.shutdown()
    httpd.server_close()


def get(app, path: str, token: bool = True):
    import http.client

    conn = http.client.HTTPConnection("127.0.0.1", app.port, timeout=10)
    h = {"Host": f"localhost:{app.port}"}
    if token:
        h["X-Snapshot-Token"] = app.token
    conn.request("GET", path, headers=h)
    res = conn.getresponse()
    return res, res.read().decode()


def strict(raw: str):
    def bad(c: str):
        raise ValueError(f"非法 JSON 常量 {c}")

    return json.loads(raw, parse_constant=bad)


def test_b6_status_endpoint_stays_strict_json(server, env: Env) -> None:
    cfg = json.loads(env.config.read_text(encoding="utf-8"))
    cfg["retired"] = {"rpool/OLD": float("inf")}
    cfg["vault"]["every_minutes"] = float("inf")
    env.config.write_text(json.dumps(cfg), encoding="utf-8")  # 文件里是 Infinity 记号
    res, raw = get(server, "/api/status")
    assert res.status == 200
    strict(raw)


# ---------------- B9 已停止备份的数据集 ----------------
def test_b9_retired_dataset_stays_browsable(server, env: Env) -> None:
    cfg = json.loads(env.config.read_text(encoding="utf-8"))
    cfg.update(dirs=[str(env.data)], retired={"rpool/USERDATA/home": iso(NOW - 3600)},
               dir_datasets={str(env.data): "rpool/DATA"})
    env.config.write_text(json.dumps(cfg), encoding="utf-8")
    st = state.build_status(Settings())
    home = next((r for r in st["roots"] if r["dataset"] == "rpool/USERDATA/home"), None)
    assert home and home["retired"] is True and home["snapshots"]
    assert not next(r for r in st["roots"] if r["dataset"] == "rpool/DATA")["retired"]
    # 健康判断只看仍在备份的目录
    assert st["status"]["ok"] is True
    snap = home["snapshots"][-1]["name"]
    res, raw = get(server, f"/api/list?ds=rpool/USERDATA/home&snap={snap}&path=spp")
    assert res.status == 200, raw
    # 不在 retired 里的其他数据集仍然拒绝
    res, raw = get(server, f"/api/list?ds=rpool/SRV&snap={snap}&path=")
    assert res.status == 404


# ---------------- 访问控制补充：CSP 等响应头 ----------------
def test_csp_and_security_headers(server) -> None:
    for path, token in (("/", False), ("/app.js", False), ("/api/status", True)):
        res, _ = get(server, path, token)
        assert res.status == 200
        csp = res.getheader("Content-Security-Policy")
        assert csp == CSP
        parts = dict(p.strip().split(" ", 1) for p in csp.split(";"))
        assert parts["script-src"] == "'self'" and parts["default-src"] == "'none'"
        assert parts["frame-ancestors"] == "'none'" and parts["base-uri"] == "'none'"
        assert res.getheader("X-Frame-Options") == "DENY"
        assert res.getheader("X-Content-Type-Options") == "nosniff"
        assert res.getheader("Cache-Control") == "no-store"


# ---------------- 非阻断项：大目录与扫描时间上限 ----------------
def test_scan_time_limit_is_checked_per_entry(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = ctx_at(env, "rpool/DATA", NOW)
    many = Path(ctx.snap_root) / "desktop" / "many"
    many.mkdir()
    for i in range(200):
        (many / f"f{i:03d}.txt").write_text("x", encoding="utf-8")
    clock = iter(range(10 ** 6))
    monkeypatch.setattr(files.time, "monotonic", lambda: float(next(clock)))  # 每读一次时间前进 1 秒
    budget = files.Budget(1000, 20, 10_000, start=0.0)
    res = files.search(ctx, "desktop/many", "f", budget)
    assert res["truncated"].startswith("扫描超过 20 秒") and len(res["items"]) < 50


def test_list_dir_caps_single_level(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = ctx_at(env, "rpool/DATA", NOW)
    many = Path(ctx.snap_root) / "desktop" / "many"
    many.mkdir()
    for i in range(12):
        (many / f"f{i:02d}.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(files, "LIST_MAX", 5)
    res = files.list_dir(ctx, "desktop/many")
    assert len(res["items"]) == 5 and "超过 5 项" in res["truncated"]
