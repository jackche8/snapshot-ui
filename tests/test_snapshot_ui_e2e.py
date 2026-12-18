"""「备份与找回」浏览器测试（Playwright）：真实入口 + 假环境，截图输出到 .pp/gate/snapshot-ui-e2e/。

运行：/data/projects/agent-hub/.venv-dev/bin/python -m pytest -q tests/test_snapshot_ui_e2e.py
服务用 /usr/bin/python3 -I 启动（与 systemd 单元一致），端口随机，避开 4320/4330。
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path

import pytest

from snapui_env import LONG_NAME, NOW, PROJECT_ROOT, ZONE, Env

sync_api = pytest.importorskip("playwright.sync_api")

SHOTS = PROJECT_ROOT / ".pp" / "gate" / "snapshot-ui-e2e"
H = 3600


def find_chrome() -> str | None:
    """测试用的 Chromium：先看 SNAPSHOT_UI_CHROME；否则在 Playwright 的浏览器缓存（PLAYWRIGHT_BROWSERS_PATH，
    默认 ~/.cache/ms-playwright）里取版本号最大的 chromium-*；都没有时返回 None，由 Playwright 用它自带的默认浏览器。
    tests/test_pve_page.py 也用这个函数。"""
    if os.environ.get("SNAPSHOT_UI_CHROME"):
        return os.environ["SNAPSHOT_UI_CHROME"]
    cache = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or str(Path.home() / ".cache" / "ms-playwright")
    if cache == "0":  # 浏览器装在 playwright 包里面，交给 Playwright 自己找
        return None
    found = [(int(rev), exe) for exe in Path(cache).glob("chromium-*/chrome-linux*/chrome")
             if exe.is_file() and (rev := exe.parent.parent.name.removeprefix("chromium-")).isdigit()]
    return str(max(found)[1]) if found else None


def launch_chromium(sync_api, p, **kw):
    """按 find_chrome() 启动无头 Chromium；一个可用的浏览器都没有时跳过（和以前找不到浏览器时一样）。"""
    chrome = find_chrome()
    if chrome and not os.path.isfile(chrome):
        pytest.skip(f"没有找到浏览器 {chrome}")
    try:
        return p.chromium.launch(executable_path=chrome, headless=True, **kw)
    except sync_api.Error as e:
        if chrome is None and "Executable doesn't exist" in str(e):
            pytest.skip("没有找到 Playwright 的 Chromium（可以运行 playwright install chromium）")
        raise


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
    SHOTS.mkdir(parents=True, exist_ok=True)
    with sync_api.sync_playwright() as p:
        b = launch_chromium(sync_api, p, args=["--lang=zh-CN"], env={**os.environ, "LANG": "zh_CN.UTF-8", "LANGUAGE": "zh_CN:zh"})
        yield b
        b.close()


class Page:
    """打开页面，收集控制台错误；测试结束时断言没有错误、没有横向溢出。"""

    def __init__(self, browser, url: str, width: int = 1280, height: int = 820, query: str = ""):
        self.ctx = browser.new_context(viewport={"width": width, "height": height}, locale="zh-CN", timezone_id=ZONE)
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


PVE_LINK = "http://192.0.2.60:8080/vault"
RETENTION = "最近 7 天的时间点全部保留，更早的每天留一份，永久保留"


def join_vault(env: Env, url: str | None = PVE_LINK) -> None:
    """加入保险库时写下的标记文件；url 为 None 时删除（未加入）。"""
    marker = env.base / "etc" / "vault-managed.json"
    if url is None:
        marker.unlink(missing_ok=True)
    else:
        marker.write_text(json.dumps({"url": url, "source": "desktop"}) + "\n", encoding="utf-8")


# ---------------- 状态与三层保护 ----------------
def test_status_normal_all_protection_on(env: Env, open_page) -> None:
    env.set_holds("all")
    env.set_guard(True, True, True)
    join_vault(env)
    try:
        p = open_page()
        pg = p.page
        assert text(pg, "#ovStatus h1") == "备份正常"
        assert "下次运行 22:45" in text(pg, "#ovStatus")
        assert text(pg, "#ovProtect .sum") == "全部启用 3/3"
        for key in ("hold", "guard"):
            assert text(pg, f"#ovProtect [data-layer={key}] .pstate") == "已启用"
        # 异地备份一行只给出固定的保留规则和 PVE 保险库页面的链接
        row = pg.locator("#ovProtect [data-layer=vault]")
        assert text(pg, "#ovProtect [data-layer=vault] .pstate") == "已加入"
        assert RETENTION in text(pg, "#ovProtect [data-layer=vault] .how")
        link = row.locator("a", has_text="打开保险库页面")
        assert link.get_attribute("href") == PVE_LINK
        assert link.get_attribute("target") == "_blank" and link.get_attribute("rel") == "noopener noreferrer"
        assert row.locator("button").count() == 0 and "立即备份" not in row.inner_text()
        p.no_overflow()
        p.shot("01-main-normal")
    finally:
        join_vault(env, None)


def test_protection_partial(env: Env, open_page) -> None:
    env.set_holds("partial")
    env.set_guard(True, False, True)
    join_vault(env)
    try:
        pg = open_page().page
    finally:
        join_vault(env, None)
    assert text(pg, "#ovProtect .sum") == "部分启用 1/3"
    assert text(pg, "#ovProtect [data-layer=hold] .pstate") == "部分启用"
    assert "3 个最新快照没有锁" in text(pg, "#ovProtect [data-layer=hold] .how")
    chips = pg.locator("#ovProtect [data-layer=guard] .gitem")
    assert chips.all_inner_texts() == ["Claude", "Codex", "AGY"]
    assert pg.locator("#ovProtect [data-layer=guard] .gitem.ok").count() == 2
    pg.screenshot(path=str(SHOTS / "02-protection-partial.png"), clip={"x": 0, "y": 0, "width": 1280, "height": 180})


def test_protection_off_and_vault_not_joined(env: Env, open_page) -> None:
    env.set_holds("none")
    env.set_guard(False, False, False)
    join_vault(env, None)
    pg = open_page().page
    assert text(pg, "#ovProtect .sum") == "未启用 0/3"
    assert text(pg, "#ovProtect [data-layer=vault] .pstate") == "未加入"
    assert "这台电脑上没有保险库页面的地址" in text(pg, "#ovProtect [data-layer=vault] .how")
    assert pg.locator("#ovProtect [data-layer=vault] a").count() == 0
    pg.screenshot(path=str(SHOTS / "03-protection-off.png"), clip={"x": 0, "y": 0, "width": 1280, "height": 180})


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
    # 按日期和时间跳转（浏览器和快照名都按假环境的 ZONE）：落到不晚于该时间的最近快照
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
        # 保险库备份哪些内容只在 PVE 页面上勾选（v2）：本机只有说明、同步频率和固定的保留规则
        vault = pg.locator("#dirsBody section[aria-labelledby=secVault]")
        assert "保险库备份哪些内容、每次同步的结果和快照都在 PVE 的保险库页面上" in vault.inner_text()
        assert "这台电脑上没有记录保险库页面的地址。" in vault.inner_text(), "no marker: say so, no link"
        assert vault.locator("a").count() == 0
        for sel in ("#exclForm", "#dropZone", ".dirrow", "input[type=checkbox]", "button[data-action=vaultNow]",
                    "button[data-action=editDir][data-scope=vault]", "button[data-action=rmExclude]"):
            assert vault.locator(sel).count() == 0, sel
        assert "立即备份" not in vault.inner_text()
        assert [i.get_attribute("data-num") for i in vault.locator("input[data-num]").all()] == ["vault:every_minutes"]
        assert RETENTION in text(pg, "#dirsBody .floor")
        # 保留数量：下限 1，很小时提示
        box = "#dirsBody input[data-num='keep:frequent']"
        pg.fill(box, "2")
        assert pg.locator("#keepWarn").is_visible()
        assert "误删后发现得晚" in text(pg, "#keepWarn")
        p.shot("10-dirs-keep-small")
        pg.click("#dirsBody button[data-action=saveNum][data-num='keep:frequent']")
        pg.wait_for_selector("#dirsBody [role=status]:has-text('15 分钟快照保留 2 个')")
        assert env.pk_calls()[-1] == {"action": "set-keep", "args": ["frequent", "2"]}
        # 保险库同步频率仍在本机设置；保留规则固定在 PVE 上，本机没有输入框
        pg.fill("#dirsBody input[data-num='vault:every_minutes']", "5")
        pg.click("#dirsBody button[data-action=saveNum][data-num='vault:every_minutes']")
        pg.wait_for_selector("#toast:has-text('10–1440')")
        pg.fill("#dirsBody input[data-num='vault:every_minutes']", "30")
        pg.click("#dirsBody button[data-action=saveNum][data-num='vault:every_minutes']")
        pg.wait_for_selector("#dirsBody [role=status]:has-text('保险库同步频率改为每 30 分钟')")
        assert env.pk_calls()[-1] == {"action": "vault-set", "args": ["every_minutes", "30"]}
    finally:
        env.write_config()
        env.set_pkexec("ok")


# ---------------- 窄屏 ----------------
def test_narrow_layout(env: Env, open_page) -> None:
    env.set_holds("partial")
    env.set_guard(True, False, True)
    join_vault(env)
    p = open_page(width=400, height=860)
    pg = p.page
    join_vault(env, None)
    p.no_overflow()
    assert pg.locator("#ovProtect [data-layer=vault] a", has_text="打开保险库页面").is_visible()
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
        # 保险库目录不在这里改（v2：在 PVE 页面上勾选）
        assert pg.locator("#dirsBody button[data-action=editDir][data-scope=vault]").count() == 0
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


# ---------------- 保险库：加入入口改为指向 PVE 页面（v2） ----------------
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


def drop(pg, mime: str, value: str) -> None:
    """合成一次拖放（只能模拟浏览器给出的数据类型，真实拖拽由用户验证）。"""
    pg.evaluate("""([mime, value]) => {
      const dt = new DataTransfer()
      if (mime === 'file') dt.items.add(new File(['x'], value)); else dt.setData(mime, value)
      for (const t of ['dragenter', 'dragover', 'drop']) document.body.dispatchEvent(new DragEvent(t, { dataTransfer: dt, bubbles: true, cancelable: true }))
    }""", [mime, value])


def test_vault_entry_points_point_to_the_pve_page(env: Env, work: Path, open_page) -> None:
    """v2：保险库备份哪些内容只在 PVE 页面上勾选。桌面图标、右键菜单、拖入都不再打开加入窗口、不弹密码框，
    而是打开目录抽屉，说明去哪里加；有 vault-managed 标记时给出链接。"""
    calls = len(env.pk_calls())
    for width, query in ((1280, q_add(work)), (400, q_add(work, "ctx")), (1280, f"{q_add(env.data / 'x.md')}&add_error=not_dir")):
        p = open_page(width=width, height=860, query=query)
        pg = p.page
        pg.wait_for_selector("#dirs:not([hidden])")
        assert pg.evaluate("location.search") == ""  # 参数读取后从地址栏去掉，刷新不会重复打开
        assert not pg.is_visible("#authDlg")
        assert "请到那里加入文件夹" in text(pg, "#toast")
        assert "保险库备份哪些内容、每次同步的结果和快照都在 PVE 的保险库页面上" in text(pg, "#dirsBody")
        p.no_overflow()
        if width == 400:
            p.shot("21-narrow-add-points-to-pve")
        p.close()
    # 拖入：松开后同样只提示；加入窗口和拖入遮罩都已不在页面上
    p = open_page()
    pg = p.page
    assert pg.locator("#vaultDlg, #dropmask, #dropZone").count() == 0
    drop(pg, "text/x-moz-url", f"file://{str(work).replace(' ', '%20')}\ncc-relay")
    pg.wait_for_selector("#dirs:not([hidden])")
    assert "请到那里加入文件夹" in text(pg, "#toast")
    p.close()
    assert len(env.pk_calls()) == calls, "nothing was changed on this computer"

    # 页面地址由后端给出（vault 一行的 url：先用标记文件里的，其次用 SNAPSHOT_UI_PVE_URL），都没有时只写说明
    def with_pve_url(route) -> None:
        res = route.fetch()
        body = res.json()
        next(x for x in body["protection"] if x["key"] == "vault").update(url="http://pve-from-env.lan:8080", state="on")
        route.fulfill(response=res, json=body)

    def vault_link(pg) -> str | None:
        pg.click("button[data-action=openDirs]")
        link = pg.locator("#dirsBody section[aria-labelledby=secVault] a", has_text="打开保险库页面")
        if not link.count():
            return None
        assert link.get_attribute("target") == "_blank" and link.get_attribute("rel") == "noopener noreferrer"
        return link.get_attribute("href")

    def reload_status(pg) -> None:
        pg.route("**/api/status", with_pve_url)
        with pg.expect_response("**/api/status"):
            pg.click("#top button[data-action=refresh]")
        pg.wait_for_selector("#toast:has-text('已刷新')")

    p = open_page()
    reload_status(p.page)
    assert vault_link(p.page) == "http://pve-from-env.lan:8080"
    p.close()
    join_vault(env, "http://pve.lan:8080")
    try:
        p = open_page()
        assert vault_link(p.page) == "http://pve.lan:8080", "the marker written at join time comes first"
        p.shot("22-vault-points-to-pve")
    finally:
        join_vault(env, None)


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


def test_review_long_paths_wrap_in_the_restore_result(env: Env, open_page) -> None:
    """找回结果框里的路径再长也换行，不横向溢出：路径的长短来自用户的文件名，和测试的临时目录无关。
    这里的名字是一长串没有空格、连字符的英文（中文和连字符处本来就能换行），一个文件读不了，结果框里有已复制的列表和失败的条目。"""
    env.clear_restore()
    name = "a_folder_name_with_no_spaces_that_goes_on_and_on_" * 3 + "end"
    folder = latest_snap_dir(env, "rpool/USERDATA/home") / "spp" / name
    folder.mkdir()
    (folder / ("a_file_name_with_no_spaces_that_goes_on_" * 3 + "ok.txt")).write_text("ok\n")
    bad = folder / ("a_file_name_with_no_spaces_that_goes_on_" * 3 + "bad.txt")
    bad.write_text("bad\n")
    os.chmod(bad, 0)
    try:
        for width in (1280, 400):
            p = open_page(width=width, height=860)
            pg = p.page
            pg.click("#rootSeg button:has-text('家目录')")
            pg.wait_for_selector(f"#table .tr[data-rel='spp/{name}']")
            pg.click(f"#table .tr[data-rel='spp/{name}'] button[data-action=restoreOne]")
            pg.click("button[data-action=doRestore]")
            pg.wait_for_selector("#rTitle:text-is('部分找回')")
            assert "1 项未能复制" in text(pg, "#rBody") and bad.name in text(pg, "#rBody .errlist")
            p.no_overflow()
            pg.click("#rFoot button[data-action=closeRestore]")
            p.close()
            env.clear_restore()
    finally:
        os.chmod(bad, 0o644)
        shutil.rmtree(folder)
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


def test_review_keep_span_updates(env: Env, open_page) -> None:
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
