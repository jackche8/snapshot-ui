"""「备份与找回」浏览器测试（Playwright）：真实入口 + 假环境，截图输出到 .pp/gate/snapshot-ui-e2e/。

运行：/data/projects/agent-hub/.venv-dev/bin/python -m pytest -q tests/test_snapshot_ui_e2e.py
服务用 /usr/bin/python3 -I 启动（与 systemd 单元一致），端口随机，避开 4320/4330。
"""

from __future__ import annotations

import http.client
import os
import socket
import subprocess
import time
from pathlib import Path

import pytest

from snapui_env import LONG_NAME, NOW, PROJECT_ROOT, Env

sync_api = pytest.importorskip("playwright.sync_api")

CHROME = os.environ.get("SNAPSHOT_UI_CHROME", "/home/spp/.cache/ms-playwright/chromium-1234/chrome-linux64/chrome")
SHOTS = PROJECT_ROOT / ".pp" / "gate" / "snapshot-ui-e2e"
H = 3600


def free_port() -> int:
    while True:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if port not in (4320, 4330):
            return port


@pytest.fixture(scope="module")
def env(tmp_path_factory: pytest.TempPathFactory) -> Env:
    return Env(tmp_path_factory.mktemp("snapui")).build()


@pytest.fixture(scope="module")
def base_url(env: Env):
    port = free_port()
    proc = subprocess.Popen(
        ["/usr/bin/python3", "-I", str(PROJECT_ROOT / "snapshot_ui"), "serve", "--port", str(port)],
        cwd="/", env={"PATH": "/usr/bin:/bin", **env.env()}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    for _ in range(100):
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
            conn.request("GET", "/", headers={"Host": f"localhost:{port}"})
            if conn.getresponse().status == 200:
                break
        except OSError:
            time.sleep(0.05)
    else:
        proc.kill()
        pytest.fail("服务没有启动：" + (proc.stderr.read() if proc.stderr else ""))
    yield f"http://localhost:{port}/"
    proc.terminate()
    proc.wait(timeout=5)


@pytest.fixture(scope="module")
def browser():
    if not os.path.exists(CHROME):
        pytest.skip(f"没有找到浏览器 {CHROME}")
    SHOTS.mkdir(parents=True, exist_ok=True)
    with sync_api.sync_playwright() as p:
        b = p.chromium.launch(
            executable_path=CHROME, args=["--lang=zh-CN"],
            env={**os.environ, "LANG": "zh_CN.UTF-8", "LANGUAGE": "zh_CN:zh"},
        )
        yield b
        b.close()


class Page:
    """打开页面，收集控制台错误；测试结束时断言没有错误、没有横向溢出。"""

    def __init__(self, browser, url: str, width: int = 1280, height: int = 820, query: str = ""):
        self.ctx = browser.new_context(viewport={"width": width, "height": height}, locale="zh-CN", timezone_id="America/Los_Angeles")
        self.page = self.ctx.new_page()
        self.errors: list[str] = []
        self.page.on("console", lambda m: self.errors.append(m.text) if m.type == "error" else None)
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.goto(url + query)
        self.page.wait_for_selector("#table .tr:not(.th)")

    def shot(self, name: str, full: bool = False) -> None:
        self.page.wait_for_timeout(150)
        self.page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=full)

    def no_overflow(self) -> None:
        assert self.page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth"), "页面横向溢出"
        assert self.page.evaluate("[...document.querySelectorAll('dialog[open], dialog[open] .m-body')].every((d) => d.scrollWidth <= d.clientWidth + 1)"), "对话框横向溢出"

    def close(self) -> None:
        self.ctx.close()
        assert self.errors == [], self.errors


@pytest.fixture()
def open_page(browser, base_url):
    pages: list[Page] = []

    def _open(**kw) -> Page:
        p = Page(browser, base_url, **kw)
        pages.append(p)
        return p

    yield _open
    for p in pages:
        p.close()


def text(page, sel: str) -> str:
    return page.locator(sel).first.inner_text()


def snap_before(env: Env, ds: str, label: str, when: int) -> str:
    return max(((n, t) for n, t in env.snaps[ds] if n.startswith(f"auto-{label}-") and t <= when), key=lambda x: x[1])[0]


# ---------------- 状态与三层保护 ----------------
def test_status_normal_all_protection_on(env: Env, open_page) -> None:
    env.set_holds("all")
    env.set_guard(True, True, True)
    env.write_vault("backed_up")
    p = open_page()
    pg = p.page
    assert text(pg, "#ovStatus h1") == "备份正常"
    assert "下次运行 22:45" in text(pg, "#ovStatus")
    assert text(pg, "#ovProtect .sum") == "全部启用 3/3"
    for key in ("hold", "guard", "vault"):
        assert text(pg, f"#ovProtect [data-layer={key}] .pstate") == "已启用"
    assert "上次成功 今天 22:27" in text(pg, "#ovProtect [data-layer=vault] .how")
    assert "30 个快照" in text(pg, "#ovProtect [data-layer=vault] .how")
    p.no_overflow()
    p.shot("01-main-normal")


def test_protection_partial(env: Env, open_page) -> None:
    env.set_holds("partial")
    env.set_guard(True, False, True)
    env.write_vault("backed_up")
    pg = open_page().page
    assert text(pg, "#ovProtect .sum") == "部分启用 1/3"
    assert text(pg, "#ovProtect [data-layer=hold] .pstate") == "部分启用"
    assert "3 个最新快照没有锁" in text(pg, "#ovProtect [data-layer=hold] .how")
    chips = pg.locator("#ovProtect [data-layer=guard] .gitem")
    assert chips.all_inner_texts() == ["Claude", "Codex", "AGY"]
    assert pg.locator("#ovProtect [data-layer=guard] .gitem.ok").count() == 2
    pg.screenshot(path=str(SHOTS / "02-protection-partial.png"), clip={"x": 0, "y": 0, "width": 1280, "height": 180})


def test_protection_off_and_vault_stale(env: Env, open_page) -> None:
    env.set_holds("none")
    env.set_guard(False, False, False)
    env.write_vault(None)
    pg = open_page().page
    assert text(pg, "#ovProtect .sum") == "未启用 0/3"
    assert text(pg, "#ovProtect [data-layer=vault] .pstate") == "未启用"
    pg.screenshot(path=str(SHOTS / "03-protection-off.png"), clip={"x": 0, "y": 0, "width": 1280, "height": 180})
    env.write_vault("stale")
    pg.click("button[data-action=refresh]")
    pg.wait_for_selector("#ovProtect [data-layer=vault] .pstate.error:text-is('超时未备份')")
    assert "上次成功在 5 小时前，超过 75 分钟" in text(pg, "#ovProtect [data-layer=vault] .how")


def test_status_stale(env: Env, open_page) -> None:
    env.shift_snapshots(3 * H)
    try:
        p = open_page()
        pg = p.page
        assert text(pg, "#ovStatus h1") == "备份异常"
        assert "已经 3 小时没有新快照" in text(pg, "#ovStatus")
        assert "之后没有新快照" in text(pg, ".gapnote")
        p.shot("04-main-stale")
    finally:
        env.shift_snapshots(-3 * H)


# ---------------- 切换快照 ----------------
def test_switch_snapshots_and_roots(env: Env, open_page) -> None:
    pg = open_page().page
    latest = snap_before(env, "rpool/DATA", "frequent", NOW)
    assert latest in text(pg, "#fInfo")
    pg.click("#typeSeg button[data-type=hourly]")
    assert pg.locator("#ticks .tk").count() == 24
    target = snap_before(env, "rpool/DATA", "hourly", NOW - 6 * H)
    pg.click(f'#ticks .tk[data-name="{target}"]')
    pg.wait_for_selector(f'#fInfo:has-text("{target}")')
    # 键盘左右键逐个切换
    pg.focus(f'#ticks .tk[data-name="{target}"]')
    pg.keyboard.press("ArrowLeft")
    earlier = snap_before(env, "rpool/DATA", "hourly", NOW - 7 * H)
    pg.wait_for_selector(f'#fInfo:has-text("{earlier}")')
    # 按日期和时间跳转：落到不晚于该时间的最近快照
    pg.fill("#jDate", "2026-12-12")
    pg.fill("#jTime", "20:07")
    pg.click("button[data-action=jump]")
    pg.wait_for_selector('#fInfo:has-text("auto-hourly-20261212-2000")')
    # 切到家目录：保留时间点，起始位置是 spp，并出现「手动」类别
    pg.click("#rootSeg button:has-text('家目录')")
    pg.wait_for_selector("#table .tr[data-rel='spp/文档']")
    assert pg.locator("#crumbs button").last.inner_text() == "spp"
    assert "auto-hourly-20261212-2000" in text(pg, "#fInfo")
    pg.click("#typeSeg button[data-type=manual]")
    pg.wait_for_selector('#fInfo:has-text("pre-move-20261211-1540")')
    assert "不计入计划统计" in text(pg, "#keepText")
    # 每周还没有快照：显示首次生成时间
    pg.click("#typeSeg button[data-type=weekly]")
    assert "还没有每周快照" in text(pg, "#strip")


# ---------------- 浏览与找回 ----------------
def test_browse_restore_with_numbering(env: Env, open_page) -> None:
    env.clear_restore()
    p = open_page()
    pg = p.page
    pg.click("#typeSeg button[data-type=hourly]")
    target = snap_before(env, "rpool/DATA", "hourly", NOW - 6 * H)
    pg.click(f'#ticks .tk[data-name="{target}"]')
    pg.wait_for_selector(f'#fInfo:has-text("{target}")')
    pg.click("#table .tr[data-rel='projects'] button.nm")
    pg.wait_for_selector("#table .tr[data-rel='projects/AccountHub']")
    assert text(pg, "#table .tr[data-rel='projects/AccountHub'] .badge") == "已删除"
    assert text(pg, "#table .tr[data-rel='projects/notes.md'] .badge") == "已修改"
    assert text(pg, "#table .tr[data-rel='projects/snapshot-ui'] .badge") == "未变"
    pg.click("#filterSeg button[data-f=deleted]")
    assert pg.locator("#table .tr:not(.th)").count() == 2
    p.shot("05-browse-deleted-filter")
    pg.click("#filterSeg button[data-f=all]")

    def restore_notes() -> None:
        pg.hover("#table .tr[data-rel='projects/notes.md']")
        pg.click("#table .tr[data-rel='projects/notes.md'] button[data-action=restoreOne]")
        pg.wait_for_selector("#restoreDlg[open]")
        pg.click("button[data-action=doRestore]")
        pg.wait_for_selector("#rTitle:text-is('已找回')")

    restore_notes()
    first = env.restore / target / str(env.data).lstrip("/") / "projects" / "notes.md"
    assert first.read_text(encoding="utf-8") == "旧笔记\n"
    pg.click("#rFoot button[data-action=closeRestore]")
    restore_notes()
    assert "改名为「notes (2).md」" in text(pg, "#rBody")
    assert (first.parent / "notes (2).md").exists()
    p.shot("06-restore-renamed")
    pg.click("button[data-action=openFolder]")
    pg.wait_for_selector("#toast:has-text('已在文件管理器中打开')")
    for _ in range(50):
        if env.xdg_log.exists():
            break
        time.sleep(0.05)
    assert env.xdg_log.read_text(encoding="utf-8").splitlines()[-1] == str(first.parent)
    # 找回期间的确认页：多选后一次找回
    pg.click("#rFoot button[data-action=closeRestore]")
    pg.click("#table .tr[data-rel='projects/AccountHub'] input[type=checkbox]")
    pg.click("#table .tr[data-rel='projects/image-api'] input[type=checkbox]")
    assert "已选 2 项" in text(pg, "#selbar")
    pg.click("button[data-action=restoreSel]")
    pg.wait_for_selector("#restoreDlg[open]")
    assert "找回 2 项" == text(pg, "#rTitle")
    p.shot("07-restore-confirm")
    pg.click("button[data-action=doRestore]")
    pg.wait_for_selector("#rTitle:text-is('已找回')")
    assert (first.parent / "AccountHub" / "src" / "index.js").exists()


def test_search_and_long_names(env: Env, open_page) -> None:
    p = open_page()
    pg = p.page
    pg.fill("#q", "main")
    # 最新快照里 image-api 已经没有了
    pg.wait_for_selector("#table:has-text('没有找到')")
    pg.click("#typeSeg button[data-type=daily]")
    pg.fill("#q", "main")
    pg.wait_for_selector("#table .tr[data-rel='projects/image-api/main.py']")
    assert text(pg, "#table .tr[data-rel='projects/image-api/main.py'] .sub") == "projects/image-api/"
    pg.fill("#q", "")
    pg.click("#rootSeg button:has-text('家目录')")
    pg.click("#table .tr[data-rel='spp/文档'] button.nm")
    pg.wait_for_selector(f"#table .tr[data-rel='spp/文档/{LONG_NAME}']")
    p.no_overflow()


# ---------------- 找回误删 ----------------
def test_find_deleted_guide(env: Env, open_page) -> None:
    env.clear_restore()
    p = open_page()
    pg = p.page
    pg.click("button[data-action=openGuide]")
    pg.locator("#guideBody .opt", has_text="备份目录").first.click()
    pg.locator("#guideBody button[data-gaction=time]", has_text="最早").click()
    pg.wait_for_selector("#guideBody .dl-row .nm b")
    names = pg.locator("#guideBody .dl-row .nm b").all_inner_texts()
    assert set(names) == {"AccountHub", "AGENT.PPWIKI.MD", "image-api"}
    # 不默认全选：由用户勾选
    assert pg.is_disabled("#guideFoot button[data-gaction=restore]") and pg.locator("#guideBody input[data-gaction=one]:checked").count() == 0
    pg.click("#guideBody input[data-gaction=all]")
    assert "找回 3 项" in text(pg, "#guideFoot")
    p.shot("08-guide-results")
    pg.click("#guideBody input[data-rel='projects/image-api']")
    assert "找回 2 项" in text(pg, "#guideFoot")
    pg.click("#guideFoot button[data-gaction=restore]")
    pg.wait_for_selector("#restoreDlg[open]")
    pg.click("button[data-action=doRestore]")
    pg.wait_for_selector("#rTitle:text-is('已找回')")
    assert len(list(env.restore.rglob("AGENT.PPWIKI.MD"))) == 1
    pg.click("#rFoot button[data-action=closeRestore]")
    # 在文件区查看：切到同一快照，筛选「已删除」
    pg.click("#guideFoot button[data-gaction=view]")
    pg.wait_for_selector("#guide", state="hidden")
    pg.wait_for_selector("#filterSeg button[data-f=deleted][aria-pressed=true]")


# ---------------- 备份目录与保险库设置 ----------------
def test_dirs_and_vault_settings(env: Env, open_page) -> None:
    env.write_config()
    env.set_pkexec("ok")
    try:
        p = open_page()
        pg = p.page
        pg.click("button[data-action=openDirs]")
        pg.wait_for_selector("#dirs:not([hidden])")
        p.shot("09-dirs-drawer")
        # 添加：先预览所在数据集，再经（假的）pkexec 保存
        app_dir = str(env.srv / "app")
        pg.click("#dirsBody button[data-action=addDir][data-scope=local]")
        pg.fill("#dirPath", app_dir)
        pg.wait_for_selector("#dirPreview .kv")
        assert "rpool/SRV" in text(pg, "#dirPreview")
        pg.click("#dirSave")
        pg.wait_for_selector("#dirsBody .safe[role=status]:has-text('已保存')")
        assert env.pk_calls()[-1] == {"action": "add-dir", "args": [app_dir]}
        assert pg.locator("#rootSeg button:has-text('服务')").count() == 1
        # 移除：先确认，说明已有快照的去向
        pg.click(f"#dirsBody button[data-action=rmDir][data-path='{app_dir}']")
        pg.wait_for_selector("#confirmDlg[open]")
        assert "已有快照不会被删除" in text(pg, "#cBody")
        pg.click("#cOk")
        pg.wait_for_selector("#dirsBody .safe[role=status]:has-text('移除备份目录')")
        assert env.pk_calls()[-1] == {"action": "remove-dir", "args": [app_dir]}
        assert pg.locator("#rootSeg button:has-text('服务')").count() == 0
        # 用户在系统密码框点了取消
        env.set_pkexec("cancel")
        pg.fill("#exclInput", "dist/")
        pg.click("#exclForm button[type=submit]")
        pg.wait_for_selector("#dirsBody [role=status]:has-text('已取消，配置未变')")
        assert "dist/" not in text(pg, "#dirsBody .excl")
        env.set_pkexec("ok")
        pg.fill("#exclInput", "dist/")
        pg.click("#exclForm button[type=submit]")
        pg.wait_for_selector("#dirsBody .excl .chip:has-text('dist/')")
        assert env.pk_calls()[-1] == {"action": "vault-add-exclude", "args": ["dist/"]}
        pg.click("#dirsBody button[data-action=rmExclude][data-pattern='dist/']")
        pg.wait_for_selector("#dirsBody .excl .chip:has-text('dist/')", state="detached")
        # 保留数量：下限 1，很小时提示
        box = "#dirsBody input[data-num='keep:frequent']"
        pg.fill(box, "2")
        assert pg.locator("#keepWarn").is_visible()
        assert "误删后发现得晚" in text(pg, "#keepWarn")
        p.shot("10-dirs-keep-small")
        pg.click("#dirsBody button[data-action=saveNum][data-num='keep:frequent']")
        pg.wait_for_selector("#dirsBody [role=status]:has-text('15 分钟快照保留 2 个')")
        assert env.pk_calls()[-1] == {"action": "set-keep", "args": ["frequent", "2"]}
        # 开关与保险库数值
        pg.click("#dirsBody input[data-toggle=keep_env]")
        pg.wait_for_selector("#dirsBody [role=status]:has-text('关闭「保留 .env 密钥文件」')")
        assert env.pk_calls()[-1] == {"action": "vault-set", "args": ["keep_env", "false"]}
        assert not pg.is_checked("#dirsBody input[data-toggle=keep_env]")
        pg.fill("#dirsBody input[data-num='vault:every_minutes']", "5")
        pg.click("#dirsBody button[data-action=saveNum][data-num='vault:every_minutes']")
        pg.wait_for_selector("#toast:has-text('10–1440')")
        pg.fill("#dirsBody input[data-num='vault:every_minutes']", "30")
        pg.click("#dirsBody button[data-action=saveNum][data-num='vault:every_minutes']")
        pg.wait_for_selector("#dirsBody [role=status]:has-text('频率改为 30')")
        # 保险库移除目录
        vdir = str(env.data / "backup")
        pg.click(f"#dirsBody button[data-action=rmVaultDir][data-path='{vdir}']")
        pg.wait_for_selector("#confirmDlg[open]")
        pg.click("#cOk")
        pg.wait_for_selector("#dirsBody [role=status]:has-text('保险库移除目录')")
        assert env.pk_calls()[-1] == {"action": "vault-remove-dir", "args": [vdir]}
        # 保留规则：全部保留天数 + 每天一份保留天数，注明 PVE 端保底
        assert pg.locator("#dirsBody input[data-num='vault:keep_last']").count() == 0
        assert pg.get_attribute("#dirsBody input[data-num='vault:keep_all_days']", "min") == "7"
        pg.fill("#dirsBody input[data-num='vault:keep_daily_days']", "45")
        pg.click("#dirsBody button[data-action=saveNum][data-num='vault:keep_daily_days']")
        pg.wait_for_selector("#dirsBody [role=status]:has-text('每天一份保留天数改为 45')")
        assert env.pk_calls()[-1] == {"action": "vault-set", "args": ["keep_daily_days", "45"]}
        assert "PVE 端保底：7 天内全部保留，每天一份保留 30 天，本机无法改短。" in text(pg, "#dirsBody .floor")
        assert "必须在 /data 下" in text(pg, "#vNowBox + .dnote")
    finally:
        env.write_config()
        env.set_pkexec("ok")


def test_vault_drawer(env: Env, open_page) -> None:
    env.write_vault("failed")
    p = open_page()
    pg = p.page
    pg.click("#ovProtect button[data-action=openVault]")
    pg.wait_for_selector("#vault:not([hidden]) .vsnap")
    assert pg.locator("#vaultBody .vsnap").count() == 30
    # 错误原因只出现一次：第一条已写在结论里，不在错误列表里重复
    assert pg.locator("#vaultBody .alert-box", has_text="rsync 连接中断 (rc=12)").count() == 1
    steps = text(pg, "#vaultBody .steps")
    assert "rsync -rlptD --ignore-existing" in steps and "zfs list -t snapshot" in steps
    assert "/vault/sources/<电脑名>/.zfs/snapshot/<快照名>/<原路径>/" in steps
    # 命令固定不变：不拼接报告或配置里的值，这些值只出现在占位符说明里
    assert "tank/vault/ppbox" not in steps and str(env.data) not in steps and "code-2026" not in steps
    assert str(env.data / "projects").lstrip("/") in text(pg, "#vaultBody .kv.ph")
    # 结论（失败）与「上次成功」（只取 last_success）分开显示
    assert text(pg, "#vaultBody .vsum").split("\n") == ["状态", "失败", "上次成功", "今天 22:07", "最新快照", "今天 22:07",
                                                        "最近报告", "今天 22:27", "快照", "30 个（完整 29）"]
    p.shot("11-vault-drawer")
    env.write_vault("backed_up")


# ---------------- 窄屏 ----------------
def test_narrow_layout(env: Env, open_page) -> None:
    env.set_holds("partial")
    env.set_guard(True, False, True)
    env.write_vault("backed_up")
    p = open_page(width=400, height=860)
    pg = p.page
    p.no_overflow()
    p.shot("12-narrow-main", full=True)
    pg.click("#table .tr[data-rel='projects'] button.nm")
    pg.wait_for_selector("#table .tr[data-rel='projects/notes.md']")
    pg.click("#table .tr[data-rel='projects/notes.md'] button[data-action=restoreOne]")
    pg.wait_for_selector("#restoreDlg[open]")
    p.no_overflow()
    p.shot("13-narrow-restore")
    pg.click("#rFoot button[data-action=closeRestore]")
    pg.click("button[data-action=openDirs]")
    pg.wait_for_selector("#dirs:not([hidden])")
    p.no_overflow()
    p.shot("14-narrow-dirs")
    pg.click("#dirs button[data-action=closeDrawer]")
    pg.click("button[data-action=openGuide]")
    pg.locator("#guideBody .opt", has_text="备份目录").first.click()
    pg.locator("#guideBody button[data-gaction=time]", has_text="最早").click()
    pg.wait_for_selector("#guideBody .dl-row .nm b")
    p.no_overflow()
    p.shot("15-narrow-guide")


def test_vault_anomaly_and_offline(env: Env, open_page) -> None:
    env.write_vault("anomaly")
    try:
        import json as _json

        rep = _json.loads(env.vault.read_text(encoding="utf-8"))
        a = rep["anomalies"][0]
        p = open_page()
        pg = p.page
        note = pg.locator("#ovProtect [data-layer=vault] .anomaly-note")
        expect = "检测到大规模删除，删除前的快照（12-12 22:07）还在保险库里，PVE 至少保留 7 天，请尽快找回"
        assert note.inner_text() == expect and note.locator("svg").count() == 1
        assert expect in note.get_attribute("title") and "rsync hit --max-delete" in note.get_attribute("title")
        pg.click("#ovProtect button[data-action=openVault]")
        pg.wait_for_selector("#vault:not([hidden]) .vsnap")
        assert pg.locator("#vaultBody .alert-box.warnish", has_text=expect).count() == 1
        p.shot("17-vault-anomaly")
        # 上一份报告之后电脑离线过：灰色提示，不算故障
        env.write_vault("backed_up", offline=3)
        pg.click("#vault button[data-action=closeDrawer]")
        pg.click("#top button[data-action=refresh]")
        pg.wait_for_selector("#ovProtect [data-layer=vault] .offline-note")
        off = pg.locator("#ovProtect [data-layer=vault] .offline-note")
        assert off.inner_text() == "电脑离线期间未备份（3 次）" and "不算故障" in off.get_attribute("title")
        assert text(pg, "#ovProtect [data-layer=vault] .pstate") == "已启用"
        pg.screenshot(path=str(SHOTS / "34-protection-offline.png"), clip={"x": 0, "y": 0, "width": 1280, "height": 180})
    finally:
        env.write_vault("backed_up")


# ---------------- 修改目录（原地编辑，一次密码） ----------------
def test_edit_dirs(env: Env, open_page) -> None:
    env.write_config()
    env.set_pkexec("ok")
    try:
        p = open_page()
        pg = p.page
        pg.click("button[data-action=openDirs]")
        pg.wait_for_selector("#dirs:not([hidden])")
        old = str(env.home / "spp")
        edit_btn = f"#dirsBody button[data-action=editDir][data-scope=local][data-path='{old}']"
        assert pg.get_attribute(edit_btn, "aria-label") == f"修改 {old}" and pg.get_attribute(edit_btn, "title") == "修改目录"
        bb = pg.locator(f"{edit_btn} svg").bounding_box()  # 铅笔图标真实可见
        assert bb and bb["width"] >= 14 and bb["height"] >= 14
        # 取消：Esc 恢复原行，焦点回到修改按钮，抽屉不关闭
        calls0 = len(env.pk_calls())
        pg.click(edit_btn)
        assert pg.input_value("#editInput") == old
        assert "不会立即删除" in text(pg, "#dirsBody .diredit small")
        pg.fill("#editInput", "/somewhere/else")
        pg.keyboard.press("Escape")
        pg.wait_for_selector("#editInput", state="detached")
        assert pg.is_visible("#dirs") and pg.evaluate("document.activeElement.dataset.action") == "editDir"
        assert len(env.pk_calls()) == calls0
        # 报错：原样显示 admin 的错误，并恢复原值
        admin_err = f"new path does not exist: {env.srv / 'nope'}"
        env.set_pkexec("error", admin_err)
        pg.click(edit_btn)
        pg.fill("#editInput", str(env.srv / "nope"))
        pg.keyboard.press("Enter")
        pg.wait_for_selector("#dirsBody .alert-box[role=status]")
        assert text(pg, "#dirsBody .alert-box[role=status]") == f"未保存：{admin_err}"
        assert pg.locator("#editInput").count() == 0
        assert pg.locator(edit_btn).count() == 1  # 行恢复为原来的目录
        # 用户在系统密码框点了取消
        env.set_pkexec("cancel")
        pg.click(edit_btn)
        pg.fill("#editInput", str(env.srv / "app"))
        pg.click("#dirsBody .diredit button[type=submit]")
        pg.wait_for_selector("#dirsBody [role=status]:has-text('已取消，配置未变')")
        # 成功：只调用一次 replace-dir；旧数据集不再被覆盖时提示逐步过期
        env.set_pkexec("ok", retired_dataset="rpool/USERDATA/home")
        calls = len(env.pk_calls())
        pg.click(edit_btn)
        pg.fill("#editInput", str(env.srv / "app"))
        pg.click("#dirsBody .diredit button[type=submit]")
        pg.wait_for_selector(f"#dirsBody .safe[role=status]:has-text('改为 {env.srv / 'app'}')")
        assert env.pk_calls()[calls:] == [{"action": "replace-dir", "args": [old, str(env.srv / "app")]}]
        assert "rpool/USERDATA/home 不再被任何目录覆盖，它的快照会按保留规则逐步过期，不会立即删除" in text(pg, "#dirsBody .safe[role=status]")
        env.set_pkexec("ok")
        assert pg.locator("#rootSeg button:has-text('服务')").count() == 1
        assert pg.locator("#rootSeg button:has-text('家目录')").count() == 0
        # 保险库目录
        vold = str(env.data / "backup")
        vbtn = f"#dirsBody button[data-action=editDir][data-scope=vault][data-path='{vold}']"
        pg.click(vbtn)
        assert "旧目录在保险库里的历史会保留，并受保护" in text(pg, "#dirsBody .diredit small")
        assert "必须在 /data 下" in text(pg, "#dirsBody .diredit small")
        pg.wait_for_selector("#toast", state="hidden")  # 等上一次保存的提示消失，截图不被遮挡
        p.shot("18-edit-vault-dir")
        pg.fill("#editInput", str(env.data / "archive"))
        pg.click("#dirsBody .diredit button[type=submit]")
        pg.wait_for_selector("#dirsBody .safe[role=status]:has-text('保险库目录')")
        assert env.pk_calls()[-1] == {"action": "vault-replace-dir", "args": [vold, str(env.data / "archive")]}
        assert pg.locator(f"#dirsBody button[data-action=editDir][data-scope=vault][data-path='{env.data / 'archive'}']").count() == 1
    finally:
        env.write_config()
        env.set_pkexec("ok")


def test_edit_dirs_narrow(env: Env, open_page) -> None:
    env.write_config()
    p = open_page(width=400, height=860)
    pg = p.page
    pg.click("button[data-action=openDirs]")
    pg.wait_for_selector("#dirs:not([hidden])")
    pg.click(f"#dirsBody button[data-action=editDir][data-scope=local][data-path='{env.home / 'spp'}']")
    pg.wait_for_selector("#editInput")
    p.no_overflow()
    box = pg.locator("#dirsBody .diredit button[type=submit]").bounding_box()
    assert box and box["height"] >= 36 and box["x"] + box["width"] <= 400
    p.shot("19-narrow-edit-dir")


def test_vault_row_keeps_last_success_visible(env: Env, open_page) -> None:
    env.write_vault("anomaly")
    try:
        for width in (1280, 1100, 400):
            p = open_page(width=width)
            pg = p.page
            how = pg.locator("#ovProtect [data-layer=vault] .how")
            vb = pg.locator("#ovProtect [data-layer=vault] .vb")
            hb, bb = how.bounding_box(), vb.bounding_box()
            assert bb["x"] + bb["width"] <= hb["x"] + hb["width"] + 1, f"{width}px 时上次成功被挤出"
            assert "上次成功 今天" in vb.inner_text()
            note = pg.locator("#ovProtect [data-layer=vault] .anomaly-note")
            assert "检测到大规模删除" in note.get_attribute("title")
            assert pg.locator("#ovProtect [data-layer=vault] button[data-action=vaultNow]").is_visible()
            p.no_overflow()
            if width == 1280:
                pg.screenshot(path=str(SHOTS / "16-protection-anomaly.png"), clip={"x": 0, "y": 0, "width": 1280, "height": 210})
            if width == 400:
                p.shot("20-narrow-protection-anomaly")
    finally:
        env.write_vault("backed_up")


# ---------------- 加入保险库（选定模板 A：对话框）、排除、拖入候选、包含关系、立即备份 ----------------
def vault_cfg(env: Env, **over) -> dict:
    v = {
        "dirs": [str(env.data / "projects"), str(env.data / "desktop"), str(env.data / "backup")],
        "exclude": [".pp/tmp/", "node_modules/", ".venv*/", "__pycache__/"], "dir_excludes": {},
        "keep_env": True, "respect_gitignore": True, "every_minutes": 20, "keep_all_days": 7, "keep_daily_days": 30,
    }
    return {**v, **over}


@pytest.fixture()
def work(env: Env):
    """拖入用的项目目录与桌面子目录；测完恢复配置。"""
    root = env.data / "work" / "cc-relay"
    if not root.exists():
        env.add_vault_fixture()
    env.write_config()
    env.set_pkexec("ok")
    env.set_admin()
    yield root
    env.write_config()
    env.set_pkexec("ok")
    env.set_admin()


def q_add(path: Path | str, src: str = "ext") -> str:
    from urllib.parse import quote

    return f"?add={quote(str(path), safe='')}&src={src}"


def tick(pg, rel: str, on: bool = True) -> None:
    """点勾选框（勾选后整棵树会重绘，所以重新查询再断言）。"""
    pg.click(f"[data-vex='{rel}']")
    assert pg.is_checked(f"[data-vex='{rel}']") is on


def dlg_ok(pg) -> bool:
    return pg.evaluate("(() => { const d = document.querySelector('#vaultDlg'); return d.open && d.scrollWidth <= d.clientWidth + 1 })()")


def test_vault_add_from_desktop_icon(env: Env, work: Path, open_page) -> None:
    for width, shot in ((1280, "21-add-dialog"), (400, "22-narrow-add-dialog")):
        p = open_page(width=width, height=860, query=q_add(work))
        pg = p.page
        pg.wait_for_selector("#vaultDlg[open] #vTree .vt-row")
        assert pg.evaluate("location.search") == ""  # 参数读取后从地址栏去掉，刷新不会重复打开
        assert text(pg, "#vTitle") == "加入保险库备份"
        assert text(pg, "#vBody .vt-path") == str(work) and text(pg, "#vBody .vt-src") == "来自桌面图标"
        assert "可以加入：在 /data 下，与已有的 3 个目录不重叠" in text(pg, "#vBody .vt-ok")
        # 规则命中的子目录：锁定、标出规则原文
        venv = pg.locator("#vTree .vt-row:has([data-vex='.venv-linux'])")
        assert venv.locator("input").is_disabled() and venv.locator("input").is_checked()
        assert "全局 .venv*/" in venv.locator(".vt-rule").get_attribute("title")
        assert pg.locator("#vTree .vt-row:has([data-vex='logs']) .vt-rule").get_attribute("title") == "已按规则自动排除：.gitignore"
        before = text(pg, "#vFoot .vt-est b")
        assert before.startswith("约 ") and "3.9G" in before
        pg.click("[data-vtw='frontend']")
        nm = pg.locator("#vTree .vt-row:has([data-vex='frontend/node_modules'])")
        assert nm.locator("input").is_disabled() and pg.evaluate("document.activeElement.dataset.vtw") == "frontend"
        tick(pg, "data")
        tick(pg, "generated_images")
        # 键盘：Tab 到复选框，空格切换
        pg.focus("[data-vex='docs']")
        pg.keyboard.press("Space")
        assert pg.is_checked("[data-vex='docs']") and pg.evaluate("document.activeElement.dataset.vex") == "docs"
        pg.keyboard.press("Space")
        assert not pg.is_checked("[data-vex='docs']")
        after = text(pg, "#vFoot .vt-est")
        assert "约 " in after and "你选择排除 3.9G" in after
        assert dlg_ok(pg)
        p.no_overflow()
        pg.wait_for_selector("#toast", state="hidden")
        p.shot(shot)
        if width == 400:
            box = pg.locator("#vFoot [data-vact=save]").bounding_box()
            assert box and box["height"] >= 40
            break
        # 保存：一次 pkexec，排除随新目录一起提交
        calls = len(env.pk_calls())
        pg.click("#vFoot [data-vact=save]")
        pg.wait_for_selector("#dirsBody .safe[role=status]:has-text('保险库加入')")
        assert env.pk_calls()[calls:] == [{"action": "vault-add-dir", "args": [str(work), "--exclude", "/data/", "--exclude", "/generated_images/"]}]
        assert not pg.is_visible("#vaultDlg")
        assert "单独排除 2 项" in text(pg, "#dirsBody .safe[role=status]")
        assert pg.locator("#dirsBody .flash-now").is_visible()  # 保存后可以立即备份
        row = pg.locator("#dirsBody .dirrow", has_text=str(work))
        assert "单独排除 2 项" in row.inner_text()
        p.close()
        env.write_config()


def test_vault_add_cancel_and_admin_error(env: Env, work: Path, open_page) -> None:
    p = open_page(query=q_add(work, "ctx"))
    pg = p.page
    pg.wait_for_selector("#vaultDlg[open] #vTree .vt-row")
    assert text(pg, "#vBody .vt-src") == "来自文件管理器右键"
    env.set_pkexec("cancel")
    pg.click("#vFoot [data-vact=save]")
    pg.wait_for_selector("#toast:has-text('已取消，配置未变')")
    assert pg.is_visible("#vaultDlg") and pg.locator("#vBody .alert-box").count() == 0
    env.set_pkexec("error", "路径含符号链接，请使用真实路径: /data/x")
    pg.click("#vFoot [data-vact=save]")
    pg.wait_for_selector("#vBody .alert-box[role=alert]")
    assert "路径含符号链接，请使用真实路径: /data/x" in text(pg, "#vBody .alert-box[role=alert]")
    pg.keyboard.press("Escape")
    assert not pg.is_visible("#vaultDlg")


def test_vault_exclude_existing_dir(env: Env, work: Path, open_page) -> None:
    desk = str(env.data / "desktop")
    for width, shot in ((1280, "23-exclude-dialog"), (400, "24-narrow-exclude-dialog")):
        env.write_config(vault=vault_cfg(env, dir_excludes={desk: ["/录屏/", "*.tmp"]}))
        p = open_page(width=width, height=860)
        pg = p.page
        pg.click("button[data-action=openDirs]")
        pg.wait_for_selector("#dirs:not([hidden])")
        assert "单独排除 2 项" in pg.locator("#dirsBody .dirrow", has_text=desk).inner_text()
        btn = f"#dirsBody button[data-action=vaultExclude][data-path='{desk}']"
        assert pg.get_attribute(btn, "aria-label") == f"排除设置 {desk}" and pg.get_attribute(btn, "title") == "设置不备份的子目录"
        pg.click(btn)
        pg.wait_for_selector("#vaultDlg[open] #vTree .vt-row")
        assert text(pg, "#vTitle") == "排除设置"
        rec = "[data-vex='录屏']"
        assert pg.is_checked(rec) and not pg.is_disabled(rec)  # 自己的规则可以取消
        assert "*.tmp" in text(pg, "#vBody .excl")  # 树里显示不到的规则保存时保留
        assert pg.is_disabled("#vFoot [data-vact=save]")  # 没有改动
        tick(pg, "录屏", False)
        tick(pg, "设计稿")
        assert "约 " in text(pg, "#vFoot .vt-est b")
        assert dlg_ok(pg)
        p.no_overflow()
        p.shot(shot)
        if width == 400:
            break
        calls = len(env.pk_calls())
        pg.click("#vFoot [data-vact=save]")
        pg.wait_for_selector("#dirsBody .safe[role=status]:has-text('排除设置')")
        assert env.pk_calls()[calls:] == [{"action": "vault-set-dir-excludes", "args": [desk, "*.tmp", "/设计稿/"]}]
        p.close()


def test_vault_contained_dir_opens_parent_excludes(env: Env, work: Path, open_page) -> None:
    proj = env.data / "projects"
    sub = proj / "snapshot-ui"
    made = [sub / "web" / "src", sub / ".pp" / "tmp", sub / "docs"]
    for d in made:
        d.mkdir(parents=True, exist_ok=True)
    (sub / "web" / "src" / "a.ts").write_text("x\n" * 400, encoding="utf-8")
    try:
        for width, shot in ((1280, "27-contained-overlap"), (400, "28-narrow-contained-overlap")):
            p = open_page(width=width, height=860, query=q_add(sub, "ctx"))
            pg = p.page
            pg.wait_for_selector("#vaultDlg[open] #vTree .vt-row")
            assert text(pg, "#vTitle") == "排除设置"
            assert f"它已经包含在 {proj} 里，会一起备份，不用再加入" in text(pg, "#vBody .safe")
            # 定位到这个子目录：它是第一行、已展开、焦点在它的复选框上
            first = pg.locator("#vTree .vt-row").first
            assert first.get_attribute("aria-expanded") == "true" and "snapshot-ui" in first.inner_text()
            pg.wait_for_timeout(100)
            assert pg.evaluate("document.activeElement.dataset.vex") == ""
            assert pg.get_attribute("[data-vex='']", "aria-label") == "不备份 snapshot-ui"
            pg.click("[data-vtw='.pp']")
            assert "全局 .pp/tmp/" in pg.get_attribute("#vTree .vt-row:has([data-vex='.pp/tmp']) .vt-rule", "title")
            tick(pg, "web")
            assert "这个子目录预计备份" in text(pg, "#vFoot .vt-est")
            assert dlg_ok(pg)
            p.no_overflow()
            p.shot(shot)
            if width == 400:
                break
            calls = len(env.pk_calls())
            pg.click("#vFoot [data-vact=save]")
            pg.wait_for_selector("#dirsBody .safe[role=status]:has-text('排除设置')")
            assert env.pk_calls()[calls:] == [{"action": "vault-set-dir-excludes", "args": [str(proj), "/snapshot-ui/web/"]}]
            assert pg.locator(f"#dirsBody .dirrow:has-text('{work}')").count() == 0  # 没有新增目录
            p.close()
            env.write_config()
    finally:
        import shutil

        for d in (sub / "web", sub / ".pp", sub / "docs"):
            shutil.rmtree(d)


def test_vault_add_rejected(env: Env, work: Path, open_page) -> None:
    # 包含已有的保险库目录：admin 原文 + 说明
    env.write_config(vault=vault_cfg(env, dirs=[str(work), str(env.data / "desktop")]))
    p = open_page(query=q_add(work.parent))
    pg = p.page
    pg.wait_for_selector("#vaultDlg[open] #vBody .alert-box")
    assert text(pg, "#vBody .alert-box").startswith("不能加入保险库")
    assert f"vault directory overlaps with existing directory: {work.parent} vs {work}" in text(pg, "#vBody .alert-box small")
    assert f"它包含已在保险库里的 {work}" in text(pg, "#vBody .safe")
    assert pg.evaluate("document.activeElement === null || document.activeElement.closest('#vaultDlg') !== null")
    p.shot("29-overlap-error")
    pg.click("#vFoot [data-vact=close]")
    # 不在 /data 下、不是文件夹：中文原文
    for q, expect in ((q_add(env.home / "spp"), "保险库目录必须位于 /data/ 下"),
                      (f"{q_add(env.data / 'projects' / 'notes.md')}&add_error=not_dir", "只能加入文件夹，收到的不是文件夹")):
        pg.goto(pg.url.split("?")[0] + q)
        pg.wait_for_selector("#vaultDlg[open] #vBody .alert-box")
        assert expect in text(pg, "#vBody .alert-box")
    # 预演失败：显示原因，可以重试
    env.set_admin(preview_error="rsync preview timed out after 8.0s")
    pg.goto(pg.url.split("?")[0] + q_add(env.data / "work" / "cc-relay" / "docs"))
    pg.wait_for_selector("#vaultDlg[open] [data-vact=retry]")
    assert "rsync preview timed out after 8.0s" in text(pg, "#vBody .alert-box")
    env.set_admin()
    pg.click("[data-vact=retry]")
    pg.wait_for_selector("#vaultDlg[open] #vTree")


def drop(pg, mime: str, value: str) -> None:
    """合成一次拖放（只能模拟浏览器给出的数据类型，真实拖拽由用户验证）。"""
    pg.evaluate("""([mime, value]) => {
      const dt = new DataTransfer()
      if (mime === 'file') dt.items.add(new File(['x'], value)); else dt.setData(mime, value)
      for (const t of ['dragenter', 'dragover', 'drop']) document.body.dispatchEvent(new DragEvent(t, { dataTransfer: dt, bubbles: true, cancelable: true }))
    }""", [mime, value])


def test_vault_drop_paths_and_candidates(env: Env, work: Path, open_page) -> None:
    other = env.data / "backup" / "old" / "cc-relay"
    for n in ("README.md", "docs", "unrelated"):
        (other / n).mkdir(parents=True, exist_ok=True)
    for width, shot in ((1280, "25-drop-candidates"), (400, "26-narrow-drop-candidates")):
        p = open_page(width=width, height=860)
        pg = p.page
        pg.click("button[data-action=openDirs]")
        pg.wait_for_selector("#dirs:not([hidden]) #dropZone")
        if width == 1280:
            # 拖进窗口时整页显示遮罩
            pg.evaluate("""() => { const dt = new DataTransfer(); dt.setData('text/x-moz-url', 'file:///x'); document.body.dispatchEvent(new DragEvent('dragenter', { dataTransfer: dt, bubbles: true, cancelable: true })) }""")
            assert pg.is_visible("#dropmask") and "松开即可加入保险库备份" in text(pg, "#dropmask")
            p.shot("32-drop-mask")
            pg.evaluate("""() => { const dt = new DataTransfer(); dt.setData('text/x-moz-url', 'file:///x'); document.body.dispatchEvent(new DragEvent('dragleave', { dataTransfer: dt, bubbles: true })) }""")
            assert not pg.is_visible("#dropmask")
            # Firefox：x-moz-url 给出 file:// 路径，直接进入加入流程
            drop(pg, "text/x-moz-url", f"file://{str(work).replace(' ', '%20')}\ncc-relay")
            pg.wait_for_selector("#vaultDlg[open] #vTree .vt-row")
            assert text(pg, "#vBody .vt-src") == "来自拖入，已识别路径" and text(pg, "#vBody .vt-path") == str(work)
            pg.click("#vFoot [data-vact=close]")
            # Chrome：只有文件，不是文件夹
            drop(pg, "file", "报价单.pdf")
            pg.wait_for_selector("#vaultDlg[open] #vManual")
            assert "没能确定拖入的是哪个文件夹" in text(pg, "#vBody .alert-box")
            assert "拖到桌面上的「备份与找回」图标上" in text(pg, "#vBody .vt-ways")
            assert pg.is_disabled("#vManualGo")
            p.shot("33-drop-none")
            pg.click("#vFoot [data-vact=close]")
        # 只拿到名称和第一层子项：在 /data 下找候选，让用户确认
        kids = sorted(x.name for x in work.iterdir())
        pg.evaluate("([n, k]) => vaultOpenName(n, k)", ["cc-relay", kids])
        pg.wait_for_selector("#vaultDlg[open] .vt-cand")
        assert text(pg, "#vTitle") == "确认是哪个文件夹"
        cands = pg.locator(".vt-cand")
        assert cands.count() == 2 and str(work) in cands.nth(0).inner_text()
        assert f"名称和第一层 {len(kids)} 项完全一致" in cands.nth(0).inner_text()
        assert "名称相同，第一层 2/" in cands.nth(1).inner_text()
        pg.wait_for_timeout(100)
        assert pg.evaluate("document.activeElement.name") == "vcand"
        assert dlg_ok(pg)
        p.no_overflow()
        p.shot(shot)
        if width == 400:
            # 都不是：改为手动输入，回车继续
            pg.click("[data-vact=notThese]")
            pg.fill("#vManual", str(work))
            pg.keyboard.press("Enter")
            pg.wait_for_selector("#vaultDlg[open] #vTree .vt-row")
            assert text(pg, "#vBody .vt-src") == "手动输入"
            break
        pg.click("#vFoot [data-vact=usePick]")
        pg.wait_for_selector("#vaultDlg[open] #vTree .vt-row")
        assert text(pg, "#vBody .vt-src") == "来自拖入，已确认位置"
        p.close()


def test_vault_backup_now(env: Env, open_page) -> None:
    env.write_vault("backed_up")
    env.write_request(None)
    try:
        for width, shot in ((1280, "30-now-requested"), (400, "31-narrow-now-requested")):
            env.write_request(None)
            p = open_page(width=width, height=860)
            pg = p.page
            btn = pg.locator("#ovProtect [data-layer=vault] button[data-action=vaultNow]")
            assert btn.inner_text() == "立即备份" and "不需要密码" in btn.get_attribute("title")
            calls = len(env.pk_calls())
            btn.click()
            pg.wait_for_selector("#toast:has-text('已请求立即备份，最迟约 10 分钟内开始')")
            mini = pg.locator("#ovProtect [data-layer=vault] .vt-mini")
            assert "等待 PVE" in mini.inner_text() and pg.evaluate("document.activeElement.classList.contains('vt-mini')")
            assert env.request_nonce() and len(env.pk_calls()) == calls  # 不经 pkexec
            pg.click("button[data-action=openDirs]")
            pg.wait_for_selector("#dirs:not([hidden]) #vNowBox .vt-now.requested")
            assert "已请求，等待 PVE 备份 · 22:37 请求，最迟约 10 分钟内开始" in text(pg, "#vNowBox")
            assert pg.locator("#vNowBtn button").count() == 0
            p.no_overflow()
            pg.wait_for_selector("#toast", state="hidden")
            p.shot(shot)
            p.close()
        # PVE 按这个请求拉完：已完成
        nonce = env.request_nonce()
        env.write_request(nonce, at=NOW - 12 * 60)
        env.write_vault("backed_up", nonce=nonce)
        p = open_page()
        pg = p.page
        assert "已完成" in text(pg, "#ovProtect [data-layer=vault] .vt-mini.ok")
        # 超过 10 分钟没开始：提示可能离线，可以再次请求
        env.write_vault("backed_up")
        env.write_request(nonce, at=NOW - 11 * 60)
        env.write_vault(None)
        pg.click("#top button[data-action=refresh]")
        pg.click("button[data-action=openDirs]")
        pg.wait_for_selector("#vNowBox .vt-now.late")
        assert "已过 10 分钟仍未开始" in text(pg, "#vNowBox") and pg.locator("#vNowBtn button").count() == 1
        pg.click("#vNowBtn button")
        pg.wait_for_selector("#vNowBox .vt-now.requested")
        assert pg.evaluate("document.activeElement.classList.contains('vt-now')")
        assert env.request_nonce() != nonce
        # 还没安装：不显示按钮，说明原因
        env.write_request(None)
        env.request_dir.rmdir()
        pg.click("#dirs button[data-action=closeDrawer]")
        pg.click("#top button[data-action=refresh]")
        pg.wait_for_selector("#ovProtect [data-layer=vault] button[data-action=vaultNow]", state="detached")
        pg.click("button[data-action=openDirs]")
        pg.wait_for_selector("#vNowBox .vt-now.not_installed")
        assert "保险库尚未安装" in text(pg, "#vNowBox")
    finally:
        env.request_dir.mkdir(exist_ok=True)
        env.write_request(None)
        env.write_vault("backed_up")


# ================= 界面审查（afb1723）阻断项的前端复现：修复前失败，修复后通过 =================
def latest_snap_dir(env: Env, ds: str = "rpool/DATA", label: str = "frequent") -> Path:
    name = max(((n, t) for n, t in env.snaps[ds] if n.startswith(f"auto-{label}-")), key=lambda x: x[1])[0]
    mp = env.data if ds == "rpool/DATA" else env.home
    return mp / ".zfs" / "snapshot" / name


def oldest_snap_dir(env: Env, ds: str = "rpool/DATA") -> Path:
    name = min(env.snaps[ds], key=lambda x: x[1])[0]
    return (env.data if ds == "rpool/DATA" else env.home) / ".zfs" / "snapshot" / name


def open_folder(pg, rel: str) -> None:
    pg.click(f"#table .tr[data-rel='{rel}'] button.nm")
    pg.wait_for_selector(f"#crumbs button[data-rel='{rel}']")
    pg.wait_for_selector("#table .tr:not(.th), #table .center")


def test_review_b2_restore_result_is_honest(env: Env, open_page) -> None:
    env.clear_restore()
    bad = latest_snap_dir(env, "rpool/USERDATA/home") / "spp" / "文档" / "报告.docx"
    os.chmod(bad, 0)
    try:
        for width, shots in ((1280, ("35-restore-failed", "36-restore-partial")), (400, (None, "42-narrow-restore-partial"))):
            p = open_page(width=width, height=860)
            pg = p.page
            pg.click("#rootSeg button:has-text('家目录')")
            pg.wait_for_selector("#table .tr[data-rel='spp/文档']")
            if shots[0]:
                open_folder(pg, "spp/文档")
                pg.click("#table .tr[data-rel='spp/文档/报告.docx'] button[data-action=restoreOne]")
                pg.click("button[data-action=doRestore]")
                pg.wait_for_selector("#rTitle:text-is('找回失败')")
                assert "没有找回任何内容" in text(pg, "#rBody") and "1 项未能复制" in text(pg, "#rBody")
                assert pg.locator("#rFoot button[data-action=openFolder]").count() == 0
                assert not list(env.restore.rglob("报告.docx"))
                p.shot(shots[0])
                pg.click("#rFoot button[data-action=closeRestore]")
                pg.click("#crumbs button[data-rel='spp']")
                pg.wait_for_selector("#table .tr[data-rel='spp/文档']")
            pg.click("#table .tr[data-rel='spp/文档'] button[data-action=restoreOne]")
            pg.click("button[data-action=doRestore]")
            pg.wait_for_selector("#rTitle:text-is('部分找回')")
            assert "已复制 1 个文件，1 项失败" in text(pg, "#rBody .done-box h3")
            assert "其中有内容未能复制" in text(pg, "#rBody .done-list")
            p.no_overflow()
            p.shot(shots[1])
            pg.click("#rFoot button[data-action=closeRestore]")
            p.close()
    finally:
        os.chmod(bad, 0o644)
        env.clear_restore()


def test_review_b3_unreadable_now_is_not_deleted(env: Env, open_page) -> None:
    live = env.data / "projects"
    os.chmod(live, 0)
    try:
        p = open_page()
        pg = p.page
        open_folder(pg, "projects")
        open_folder(pg, "projects/snapshot-ui")
        badges = pg.locator("#table .tr:not(.th) .badge").all_inner_texts()
        assert badges and set(badges) == {"无法比较"}, badges
        assert "无法与现在比较（没有权限），不代表已删除" in text(pg, "#fInfo")
        p.no_overflow()
        p.shot("37-unknown-compare")
        pg.click("button[data-action=openGuide]")
        pg.locator("#guideBody .opt", has_text="备份目录").first.click()
        pg.locator("#guideBody button[data-gaction=time]", has_text="最早").click()
        pg.wait_for_selector("#guideBody .dl-row .nm b")
        names = pg.locator("#guideBody .dl-row .nm b").all_inner_texts()
        assert names == ["AGENT.PPWIKI.MD"], names  # projects 现在读不了：里面的条目不能算作已删除
        assert "结果不完整" in text(pg, "#guideBody .alert-box[role=status]")
        p.shot("38-guide-incomplete")
    finally:
        os.chmod(live, 0o755)


def test_review_b4_wizard_respects_limit(env: Env, open_page) -> None:
    old = oldest_snap_dir(env) / "desktop"
    made = [old / f"bulk-{i:03d}.txt" for i in range(501)]
    for f in made:
        f.write_text("x\n", encoding="utf-8")
    try:
        p = open_page()
        pg = p.page
        pg.click("button[data-action=openGuide]")
        pg.locator("#guideBody .opt", has=pg.locator(".ol", has_text="desktop")).first.click()
        pg.locator("#guideBody button[data-gaction=time]", has_text="最早").click()
        pg.wait_for_selector("#guideBody .dl-row .nm b")
        assert pg.locator("#guideBody .dl-row").count() == 502
        # 不默认全选；全选只选到上限，并说明要分批
        assert pg.locator("#guideBody input[data-gaction=one]:checked").count() == 0
        assert pg.is_disabled("#guideFoot button[data-gaction=restore]")
        pg.click("#guideBody input[data-gaction=all]")
        assert "选中前 500 项（共 502 项，一次最多找回 500 项，请分批）" in text(pg, "#guideBody .dl-all")
        assert "找回 500 项" in text(pg, "#guideFoot") and not pg.is_disabled("#guideFoot button[data-gaction=restore]")
        last = pg.locator("#guideBody .dl-row input[data-gaction=one]").nth(501)
        last.click()
        assert not last.is_checked()
        pg.wait_for_selector("#toast:has-text('一次最多找回 500 项')")
        p.shot("43-guide-limit")
    finally:
        for f in made:
            f.unlink()


def test_review_b5_status_counts_every_dir_and_unknown(env: Env, open_page) -> None:
    notzfs = env.base / "notzfs"
    notzfs.mkdir(exist_ok=True)
    env.write_config(dirs=[str(env.data), str(env.home / "spp"), str(notzfs)])
    try:
        p = open_page()
        pg = p.page
        assert text(pg, "#ovStatus h1") == "备份异常"
        assert str(notzfs) in text(pg, "#ovStatus")
        p.shot("39-status-dir-error")
        p.close()
    finally:
        env.write_config()
    p = open_page()
    pg = p.page
    assert text(pg, "#ovStatus h1") == "备份正常"
    pg.route("**/api/status", lambda route: route.abort())
    pg.click("#top button[data-action=refresh]")
    pg.wait_for_selector("#ovStatus.unknown h1:text-is('状态未知')")
    assert "上次成功读取 今天 22:37" in text(pg, "#ovStatus")
    p.errors.clear()  # 被拦截的请求会在控制台留下网络错误，这是本测试故意制造的
    p.shot("40-status-unknown")
    pg.unroute("**/api/status")
    pg.click("#top button[data-action=refresh]")
    pg.wait_for_selector("#ovStatus:not(.unknown) h1:text-is('备份正常')")


def test_review_b7_ancestor_wildcard_cannot_be_excluded(env: Env, open_page) -> None:
    root = env.data / "work" / "globs"
    for d in ("x*/build", "xy/build", "xy/src"):
        (root / d).mkdir(parents=True, exist_ok=True)
        (root / d / "f.txt").write_text("f\n", encoding="utf-8")
    env.set_pkexec("ok")
    try:
        p = open_page(query=q_add(root))
        pg = p.page
        pg.wait_for_selector("#vaultDlg[open] #vTree .vt-row")
        assert pg.is_disabled("[data-vex='x*']")
        pg.click("[data-vtw='x*']")
        # 上级名称里有通配符：子目录也不能单独排除，否则 /x*/build/ 会连带排除 xy/build
        child = "[data-vex='x*/build']"
        assert pg.is_disabled(child), "含通配符的上级目录下，子目录仍可勾选"
        assert "连带排除其他同名目录" in pg.get_attribute(child, "title")
        # 反向：勾选同级的 xy/build 只生成它自己的规则
        pg.click("[data-vtw='xy']")
        tick(pg, "xy/build")
        p.shot("44-exclude-unsafe-path")
        calls = len(env.pk_calls())
        pg.click("#vFoot [data-vact=save]")
        pg.wait_for_selector("#dirsBody .safe[role=status]:has-text('保险库加入')")
        assert env.pk_calls()[calls:] == [{"action": "vault-add-dir", "args": [str(root), "--exclude", "/xy/build/"]}]
    finally:
        import shutil

        shutil.rmtree(root)
        env.write_config()


def test_review_b8_stale_results_are_cleared(env: Env, open_page) -> None:
    p = open_page()
    pg = p.page
    pg.click("#table .tr[data-rel='projects'] input[data-action=check]")
    assert pg.is_visible("#selbar")
    # 切到没有快照的类别：旧快照的列表和选择都要清掉
    pg.click("#typeSeg button[data-type=weekly]")
    assert not pg.is_visible("#selbar")
    assert "还没有每周快照" in text(pg, "#table")
    assert pg.locator("#table .tr:not(.th)").count() == 0
    pg.click("#typeSeg button[data-type=frequent]")
    pg.wait_for_selector("#table .tr[data-rel='projects']")
    # 向导：位置列表重建、序号变化后，仍对应原来选的位置和结果
    open_folder(pg, "projects")
    pg.click("button[data-action=openGuide]")
    pg.locator("#guideBody .opt", has_text="备份目录").first.click()
    pg.locator("#guideBody button[data-gaction=time]", has_text="最早").click()
    pg.wait_for_selector("#guideBody .dl-row .nm b")
    pg.click("#guide button[data-action=closeDrawer]")
    pg.click("#crumbs button[data-rel='']")
    pg.wait_for_selector("#table .tr[data-rel='projects']")
    pg.click("button[data-action=openGuide]")
    pg.wait_for_selector("#guideBody .dl-row .nm b")
    assert pg.get_attribute("#guideBody .opt[aria-pressed=true]", "title") == str(env.data)
    assert set(pg.locator("#guideBody .dl-row .nm b").all_inner_texts()) == {"AccountHub", "AGENT.PPWIKI.MD", "image-api"}


def write_retired(env: Env) -> None:
    import json

    cfg = json.loads(env.config.read_text(encoding="utf-8"))
    cfg.update(dirs=[str(env.data)], retired={"rpool/USERDATA/home": "2026-12-12T20:00:00+00:00"})
    env.config.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")


def test_review_b9_retired_dataset_entry(env: Env, open_page) -> None:
    write_retired(env)
    try:
        for width, shot in ((1280, "45-retired-root"), (400, "46-narrow-retired-root")):
            p = open_page(width=width, height=860)
            pg = p.page
            assert text(pg, "#ovStatus h1") == "备份正常"  # 已停止备份的数据集不参与健康判断
            btn = pg.locator("#rootSeg button", has_text="已停止")
            assert btn.count() == 1 and "家目录" in btn.inner_text()
            btn.click()
            pg.wait_for_selector("#table .tr[data-rel='spp']")
            assert "已停止备份，快照过期前可找回" in text(pg, "#fInfo")
            open_folder(pg, "spp")
            pg.wait_for_selector("#table .tr[data-rel='spp/文档']")
            p.no_overflow()
            p.shot(shot)
            if width == 1280:
                pg.click("button[data-action=openGuide]")
                pg.wait_for_selector("#guideBody .opt:has-text('已停止备份')")
            p.close()
    finally:
        env.write_config()


def test_review_b10_vault_steps_never_embed_values(env: Env, open_page) -> None:
    evil = str(env.data / 'x"; touch /tmp/pwned; echo "')
    env.write_config(vault={"dirs": [evil], "exclude": [], "dir_excludes": {}, "keep_env": True, "respect_gitignore": True,
                            "every_minutes": 20, "keep_all_days": 7, "keep_daily_days": 30})
    env.write_vault("backed_up")
    try:
        p = open_page()
        pg = p.page
        pg.click("#ovProtect button[data-action=openVault]")
        pg.wait_for_selector("#vault:not([hidden]) .steps")
        steps = text(pg, "#vaultBody .steps")
        assert "touch" not in steps and "code-" not in steps
        assert "mkdir /data/restore/vault-<快照名>" in steps and "--ignore-existing" in steps and "--delete" not in steps.replace("不要加 --delete", "")
        assert 'touch /tmp/pwned' in text(pg, "#vaultBody .kv.ph")  # 只作为说明文字出现
        assert pg.get_attribute("#vaultBody .stepsbox button[data-action=copy]", "data-text") == steps
    finally:
        env.write_config()


def test_review_drawer_focus_loop_and_list_focus(env: Env, open_page) -> None:
    p = open_page()
    pg = p.page
    inside = "document.getElementById('dirs').contains(document.activeElement)"
    pg.click("button[data-action=openDirs]")
    pg.wait_for_selector("#dirs:not([hidden])")
    pg.wait_for_timeout(60)
    assert pg.evaluate(inside)
    pg.keyboard.press("Shift+Tab")
    assert pg.evaluate(inside), "Shift+Tab 离开了抽屉"
    for _ in range(80):
        pg.keyboard.press("Tab")
        assert pg.evaluate(inside), "Tab 离开了抽屉"
    pg.keyboard.press("Escape")
    # 列表重绘后焦点回到同一行
    sel = "#table .tr[data-rel='projects'] input[data-action=check]"
    pg.focus(sel)
    pg.keyboard.press("Space")
    assert pg.is_checked(sel)
    assert pg.evaluate("document.activeElement.closest('.tr')?.dataset.rel") == "projects"
    assert pg.evaluate("document.activeElement.dataset.action") == "check"


def test_review_special_names_are_escaped(env: Env, open_page) -> None:
    names = ["<img src=x onerror=window.__pwn=1>.txt", "a\"b'c&d<e>.md"]
    d = latest_snap_dir(env) / "desktop"
    for n in names:
        (d / n).write_text("x\n", encoding="utf-8")
    try:
        p = open_page()
        pg = p.page
        open_folder(pg, "desktop")
        shown = pg.locator("#table .tr:not(.th) .c-name button.nm").all_inner_texts()
        assert all(n in shown for n in names), shown
        assert pg.evaluate("document.querySelectorAll('#table img, #table [onerror]').length") == 0
        rels = pg.evaluate("[...document.querySelectorAll('#table .tr[data-rel]')].map((r) => r.dataset.rel)")
        assert f"desktop/{names[1]}" in rels
        row = pg.locator("#table .tr", has=pg.locator("button.nm", has_text="onerror"))
        row.locator("button[data-action=restoreOne]").click()
        pg.wait_for_selector("#restoreDlg[open]")
        assert names[0] in text(pg, "#rBody .items")
        assert pg.evaluate("document.querySelectorAll('#restoreDlg img').length + (window.__pwn ? 1 : 0)") == 0
        pg.click("#rFoot button[data-action=closeRestore]")
    finally:
        for n in names:
            (d / n).unlink()


def test_review_keep_span_updates_and_env_note(env: Env, open_page) -> None:
    p = open_page()
    pg = p.page
    pg.click("button[data-action=openDirs]")
    pg.wait_for_selector("#dirs:not([hidden])")
    box = "#dirsBody .numbox:has(input[data-num='keep:frequent']) small"
    assert text(pg, box) == "约 24 小时"
    pg.fill("#dirsBody input[data-num='keep:frequent']", "8")
    assert text(pg, box) == "约 2 小时"
    pg.fill("#dirsBody input[data-num='keep:frequent']", "0")
    assert text(pg, box).startswith("请输入 1–")
    assert "并不会排除 .env" in text(pg, "#keepEnvNote")


def test_review_large_folder_renders_in_pages(env: Env, open_page) -> None:
    bulk = latest_snap_dir(env) / "bulk"
    bulk.mkdir()
    for i in range(650):
        (bulk / f"f-{i:04d}.txt").write_text("x", encoding="utf-8")
    try:
        p = open_page()
        pg = p.page
        open_folder(pg, "bulk")
        assert pg.locator("#table .tr:not(.th)").count() == 300
        more = "#table button[data-action=more]"
        assert text(pg, more) == "再显示 300 项（还有 350 项）"
        pg.click(more)
        assert pg.locator("#table .tr:not(.th)").count() == 600
        assert text(pg, more) == "再显示 50 项（还有 50 项）"
        assert pg.evaluate("document.activeElement.dataset.action") == "more"
    finally:
        import shutil

        shutil.rmtree(bulk)


# ================= 保险库第九轮报告契约 =================
VAULT_LAYER = "#ovProtect [data-layer=vault]"


def test_r9_vault_verdicts_on_overview(env: Env, open_page) -> None:
    """正常 / 部分 / 失败 / 超时未备份；「上次成功」只取 last_success。"""
    cases = [
        ("backed_up", "on", "已启用", None, "上次成功 今天 22:27"),
        ("partial", "partial", "部分", "最近一次备份部分完成：rsync", "上次成功 今天 22:07"),
        ("failed", "error", "失败", "最近一次备份失败：rsync 连接中断", "上次成功 今天 22:07"),
        ("stale", "error", "超时未备份", "上次成功在 5 小时前，超过 75 分钟", "上次成功 今天 17:37"),
        ("only_partial", "partial", "部分", "还没有完整的备份", "上次成功 无"),  # 契约补充（第十轮）：不显示超时
    ]
    try:
        p = open_page()
        pg = p.page
        for kind, cls, label, note, bits in cases:
            env.write_vault(kind)
            pg.click("#top button[data-action=refresh]")
            # 等到这一份报告真正渲染出来（相邻两种情况的标签可能相同）
            pg.wait_for_selector(f"{VAULT_LAYER}:has(.pstate.{cls}:text-is('{label}')):has(.vb:has-text('{bits}'))")
            how = text(pg, f"{VAULT_LAYER} .how")
            if note:
                assert note in how, (kind, how)
            if kind == "only_partial":
                # 只有部分快照：不能把最新快照（22:27）当成上次成功
                assert "22:27" not in text(pg, f"{VAULT_LAYER} .vb") and "最近一次备份部分完成" in how
                pg.screenshot(path=str(SHOTS / "47-vault-only-partial.png"), clip={"x": 0, "y": 0, "width": 1280, "height": 180})
            if kind == "partial":
                pg.screenshot(path=str(SHOTS / "48-vault-partial-overview.png"), clip={"x": 0, "y": 0, "width": 1280, "height": 180})
        p.no_overflow()
    finally:
        env.write_vault("backed_up")


def test_r9_vault_drawer_partial_snapshots(env: Env, open_page) -> None:
    env.write_vault("partial", offline=2)
    try:
        for width, shot in ((1280, "49-vault-drawer-partial"), (400, "50-narrow-vault-drawer-partial")):
            p = open_page(width=width, height=860)
            pg = p.page
            pg.click(f"{VAULT_LAYER} button[data-action=openVault]")
            pg.wait_for_selector("#vault:not([hidden]) .vsnap")
            assert text(pg, "#vaultBody .vsum").split("\n")[:4] == ["状态", "部分", "上次成功", "今天 22:07"]
            # 只标出部分快照：本轮（22:27）和更早的一次
            tags = pg.locator("#vaultBody .vsnap .r").all_inner_texts()
            assert [i for i, t in enumerate(tags) if t] == [0, 7] and {t for t in tags if t} == {"部分"}
            assert "30 个，完整 28 个" in text(pg, "#vaultBody .vsnap-h")
            assert "有目录没有同步成功" in pg.get_attribute("#vaultBody .vsnap .r.part >> nth=0", "title")
            # 找回说明：优先选完整的快照，示例取最新的完整快照
            steps = text(pg, "#vaultBody .stepsbox ~ .kv.ph")
            assert "优先选完整的快照" in steps
            newest_complete = pg.locator("#vaultBody .vsnap .nm").nth(1).inner_text()
            assert newest_complete in steps and pg.locator("#vaultBody .vsnap .nm").nth(0).inner_text() not in steps
            # 离线次数取 unreachable_since_last_report
            assert "电脑离线期间未备份（2 次）" in text(pg, "#vaultBody .offline")
            assert pg.locator("#vaultBody .alert-box", has_text="rc=23").count() == 1
            p.no_overflow()
            p.shot(shot)
            p.close()
    finally:
        env.write_vault("backed_up")


CENTURY = 36525 * 86400  # 约 100 年：PVE 时钟被错设到 2126 年


def test_r14_vault_clock_anomaly(env: Env, open_page) -> None:
    """报告来自 2126 年（PVE 时钟被错设过）：总览和抽屉显示「时钟异常」和原因，日期带上年份，不显示正常。"""
    env.now += CENTURY
    try:
        env.write_vault("backed_up")
    finally:
        env.now -= CENTURY
    try:
        p = open_page()
        pg = p.page
        pg.wait_for_selector(f"{VAULT_LAYER}:has(.pstate.error:text-is('时钟异常'))")
        assert text(pg, f"{VAULT_LAYER} .vb").startswith("上次成功 2126-")
        assert "宿主机时间比本机晚 一年以上，可能是 PVE 时钟错误，备份可能已停止" in text(pg, f"{VAULT_LAYER} .how")
        pg.screenshot(path=str(SHOTS / "52-vault-clock-overview.png"), clip={"x": 0, "y": 0, "width": 1280, "height": 180})
        p.no_overflow()
        p.close()
        for width, shot in ((1280, "53-vault-drawer-clock"), (400, "54-narrow-vault-drawer-clock")):
            p = open_page(width=width, height=860)
            pg = p.page
            pg.click(f"{VAULT_LAYER} button[data-action=openVault]")
            pg.wait_for_selector("#vault:not([hidden]) .vsnap")
            vs = text(pg, "#vaultBody .vsum").split("\n")
            assert vs[:3] == ["状态", "时钟异常", "上次成功"] and vs[3].startswith("2126-"), vs
            # 状态用红色（.vsum b 的默认颜色不能盖过状态色）
            red = pg.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--red').trim()")
            assert pg.evaluate("(r) => { const e = document.createElement('i'); e.style.color = r; document.body.append(e); const c = getComputedStyle(e).color; e.remove(); return c }", red) == \
                pg.evaluate("getComputedStyle(document.querySelector('#vaultBody .vsum b')).color")
            assert "宿主机时间比本机晚" in text(pg, "#vaultBody .alert-box")
            assert text(pg, "#vaultBody .vsnap .t").startswith("2126-")  # 快照列表的 PVE 时间同样带年份
            p.no_overflow()
            p.shot(shot)
            p.close()
    finally:
        env.write_vault("backed_up")


def test_r14_vault_now_unknown_renders(env: Env, open_page) -> None:
    """请求状态 unknown（校验规则加载不了）：显示原因，仍可以请求立即备份，页面不报错。
    后端的真实降级由 test_vault_rules_missing_with_request_degrades 覆盖；这里改写接口返回，只验证界面渲染。"""
    why = "无法加载校验规则（[Errno 2] No such file or directory: 'system/zfs-vault-agent'）"

    def patch(route) -> None:
        res = route.fetch()
        body = res.json()
        next(x for x in body["protection"] if x["key"] == "vault")["now"] = {"state": "unknown", "error": why}
        route.fulfill(response=res, json=body)

    env.write_vault("backed_up")
    for width, shot in ((1280, "55-vault-now-unknown"), (400, "56-narrow-vault-now-unknown")):
        p = open_page(width=width, height=860)
        pg = p.page
        pg.route("**/api/status", patch)
        pg.click("#top button[data-action=refresh]")
        pg.wait_for_selector(f"{VAULT_LAYER} button[data-action=vaultNow][title^='无法判断立即备份请求的状态']")
        pg.click("button[data-action=openDirs]")  # 「立即备份」状态框在备份目录抽屉的保险库一节
        pg.wait_for_selector("#dirs:not([hidden]) #vNowBox .vt-now.unknown")
        assert text(pg, "#vNowBox .vt-now.unknown") == f"无法判断立即备份请求的状态：{why}"
        assert pg.locator("#vNowBtn button[data-action=vaultNow]").count() == 1
        p.no_overflow()
        p.shot(shot)
        pg.unroute("**/api/status")
        p.close()


def test_r9_preview_incomplete_still_saves(env: Env, open_page) -> None:
    work = env.add_vault_fixture()
    why = "部分文件或目录无法读取，预览结果不完整 (rsync rc=23): opendir \"logs/private\" failed: Permission denied (13)"
    env.set_admin(preview_incomplete=why)
    env.set_pkexec("ok")
    try:
        p = open_page(query=q_add(work))
        pg = p.page
        pg.wait_for_selector("#vaultDlg[open] #vTree .vt-row")
        box = pg.locator("#vBody .vt-incomplete")
        assert box.count() == 1 and "预计不完整" in box.inner_text() and why in box.inner_text()
        # 在预览结果上方
        assert box.bounding_box()["y"] < pg.locator("#vTree").bounding_box()["y"]
        assert not pg.is_disabled("#vFoot [data-vact=save]")
        p.shot("51-preview-incomplete")
        calls = len(env.pk_calls())
        pg.click("#vFoot [data-vact=save]")
        pg.wait_for_selector("#dirsBody .safe[role=status]:has-text('保险库加入')")
        assert env.pk_calls()[calls:][0]["action"] == "vault-add-dir"
        # 预演完整时不显示
        env.set_admin()
        p2 = open_page(query=q_add(work))
        p2.page.wait_for_selector("#vaultDlg[open] #vTree .vt-row")
        assert p2.page.locator("#vBody .vt-incomplete").count() == 0
    finally:
        env.set_admin()
        env.write_config()
