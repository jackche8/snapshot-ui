"""备份保险库第二版第一期（模板 D）「备份范围」勾选、试算、离线防扩大与保存测试。"""
from __future__ import annotations

import copy
import json
from typing import Any

from conftest import PROJECT_ROOT
from test_pve_page import (FakeApi, Ui, fixture, narrowed_over, overview_says, overview_with,
                           poll, until, widened_over)
from test_pve_page import browser, fake, ui  # noqa: F401
from test_vault_web import chain  # noqa: F401


def _go_offline_at_data(api: FakeApi, t: Ui) -> None:
    """让 desktop 在备份范围页切入离线（总览轮询回报 offline）。"""
    api.use("overview__desktop_offline")
    poll(t, api)
    t.pg.wait_for_selector(".treebox .banner.off")


def test_scope_browse_sizes_rules_and_save(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()
    t.go_scope()
    t.scope_row("docs").wait_for()

    assert "docs" in t.text(".dirs") and "projects" in t.text(".dirs")
    assert ".gitignore" in t.text(".rules") and "node_modules/" in t.text(".rules")
    assert t.scope_row("docs").locator(".sz").inner_text() == "约 1.1 GB · 3,120 个文件"
    assert t.scope_row("notes").locator(".sz").inner_text() == "已选部分 约 51.2 KB"
    assert t.scope_row("projects").locator(".sz").inner_text() == "已选部分 约 6.7 GB"
    assert t.scope_row("restore").locator(".sz").inner_text() == "—"
    assert t.scope_row("docs").locator("input[type=checkbox]").is_checked()
    assert pg.evaluate("() => [...document.querySelectorAll('.treebox .tr input')].filter((x) => x.indeterminate).length") == 2
    assert t.scope_row("README.md").locator("input").count() == 0
    assert "根目录下的文件不能单独勾选" in t.scope_row("README.md").inner_text()
    assert "没有读取权限" in t.scope_row("secret-vault").inner_text()
    assert "链接 → projects/app" in t.scope_row("latest").inner_text()
    assert "已选 3 项 · 约 7.8 GB · 212,440 个文件（上一轮统计） + 1 项待统计" in t.text(".savebar")
    t.no_overflow("desktop scope root")
    assert t.unnamed_buttons() == [] and t.duplicate_keys() == []
    t.shot("v2-desktop-scope")

    t.scope_row("projects").locator(".nmbtn").click()
    t.scope_row("package.json").wait_for()
    assert "已停止同步" in t.scope_row("old").inner_text()
    assert "自动排除 · node_modules/" in t.scope_row("node_modules").inner_text()
    assert "自动排除 · .gitignore 规则 dist/" in t.scope_row("dist").inner_text()
    assert "敏感文件：只显示信息，不预览内容" in t.scope_row(".env").inner_text()

    t.scope_row("old").locator("input").check()
    assert "还没保存" in t.text(".savebar.dirty") and "新增 1 项" in t.text(".savebar.dirty")
    t.shot("v2-desktop-scope-dirty")
    pg.locator('[data-key="foot:save"]').click()
    dlg = pg.locator(".dlg")
    dlg.wait_for()
    seen = t.text(".dlg")
    assert "保存 1 处改动" in seen and "恢复同步" in seen and "/data/projects/old" in seen
    assert "重新勾选 /data/projects/old 会恢复整个文件夹" in seen
    t.no_overflow("save confirmation")
    dlg.locator('[data-key="dlg:save"]').click()
    pg.wait_for_selector("#toast >> text=已保存，下一次成功备份时生效")
    assert api.selection_posts() == [
        fixture("selection_post__dry_run")["request"]["body"],
        fixture("selection_post__saved")["request"]["body"],
    ]
    pg.wait_for_selector(".savebar:not(.dirty)")


def test_scope_pagination_errors_and_incomplete_history(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()
    t.go_scope()
    pg.locator('[data-key="sdir:/data/docs"]').click()
    t.scope_row("photos").wait_for()

    t.scope_row("photos").locator(".nmbtn").click()
    pg.wait_for_selector(".more-row >> text=已显示 200 / 12,480 项")
    pg.locator('[data-key="scope:more"]').click()
    pg.wait_for_selector(".more-row >> text=已显示 400 / 12,480 项")
    pg.locator('[data-key="scrumb:/data/docs"]').click()
    t.scope_row("scans").locator(".nmbtn").click()
    pg.wait_for_selector(".treebox .banner >> text=这个文件夹超过 20,000 项")

    pg.locator('[data-key="sdir:/data/projects"]').click()
    t.scope_row("old2").locator(".nmbtn").click()
    pg.wait_for_selector(".treebox .banner >> text=这一层的「已停止同步」标注不完整")

    pg.locator('[data-key="sdir:/data/notes"]').click()
    t.scope_row("plan").locator(".nmbtn").click()
    t.scope_row("a\\b").locator(".nmbtn").click()
    pg.wait_for_selector('[data-key="scope:up"]')
    assert pg.locator('[data-key="scope:retry-list"]').count() == 0
    pg.locator('[data-key="scope:up"]').click()
    t.scope_row("q1.md").wait_for()

    api.use("live_ls__error_timeout")
    pg.locator('[data-key="sdir:/data/projects"]').click()
    pg.wait_for_selector(".treebox >> text=读取超时，请稍后再试")
    assert pg.locator('[data-key="scope:retry-list"]').count() == 1
    api.use()
    pg.locator('[data-key="scope:retry-list"]').click()
    t.scope_row("package.json").wait_for()


def test_draft_is_real_change_and_switch_pc_guard(fake: Any, ui: Any) -> None:
    """原 B7 test_draft_is_the_real_change + 切电脑保护。"""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()
    t.go_scope()
    t.scope_row("restore").wait_for()

    # 勾再取消：恢复干净
    t.scope_row("restore").locator("input").check()
    assert pg.locator(".savebar.dirty").count() == 1
    t.scope_row("restore").locator("input").uncheck()
    assert pg.locator(".savebar.dirty").count() == 0

    # B7 反例：排除目录 old/ 内勾 notes.txt（恢复整个 old/）再取消 notes.txt，v1.zip 仍在备份范围，草稿仍为脏
    pg.locator('[data-key="sdir:/data/projects"]').click()
    t.scope_row("old").locator(".nmbtn").click()
    t.scope_row("notes.txt").wait_for()
    t.scope_row("notes.txt").locator("input").check()
    assert t.scope_row("v1.zip").locator("input").is_checked()
    t.scope_row("notes.txt").locator("input").uncheck()
    assert "新增 1 项" in t.text(".savebar.dirty") and t.scope_row("v1.zip").locator("input").is_checked()
    pg.locator('[data-key="foot:undo"]').click()
    assert pg.locator(".savebar.dirty").count() == 0

    # 切电脑未保存保护
    pg.locator('[data-key="scrumb:/data"]').click()
    t.scope_row("docs").locator("input").uncheck()
    assert "取消 1 项" in t.text(".savebar.dirty")
    t.select_pc("studio")
    pg.wait_for_selector(".dlg >> text=还有没保存的改动")
    pg.locator('[data-key="dlg:back"]').click()
    assert t.text(".pcbtn") == "desktop"
    t.select_pc("studio")
    pg.locator('[data-key="dlg:discard"]').click()
    t.scope_row("Desktop.txt").wait_for()
    assert t.text(".pcbtn") == "studio"


def test_offline_untick_and_online_recovery_keeps_draft(fake: Any, ui: Any) -> None:
    """离线取消保存 + B3 回归（离线→上线自动切回实时目录且保留未保存草稿、放开新增勾选）。"""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()

    # 离线电脑 laptop：只能取消勾选并保存
    t.select_pc("laptop")
    t.go_scope()
    t.scope_row("music").wait_for()
    assert pg.locator(".treebox .banner.off").count() >= 1
    assert t.scope_row("documents").locator("input").is_checked()
    assert pg.evaluate("() => document.querySelector('[data-key=\"schk:/home/alice/code\"]').indeterminate") is True
    t.scope_row("music").locator("input").click()
    pg.locator('[data-key="foot:save"]').click()
    pg.wait_for_selector("#toast >> text=已保存，下一次成功备份时生效")
    assert api.selection_posts() == [
        fixture("selection_post__dry_run_laptop")["request"]["body"],
        fixture("selection_post__saved_laptop")["request"]["body"],
    ]

    # B3 回归：desktop 在线变离线 → 离线取消 docs 留草稿（此时 restore 禁用）→ 上线后自动恢复实时目录且不丢 docs 草稿，且 restore 可勾选
    t.select_pc("desktop")
    t.scope_row("docs").wait_for()
    _go_offline_at_data(api, t)
    t.scope_row("docs").wait_for()
    t.scope_row("docs").locator("input").uncheck()
    assert "取消 1 项" in t.text(".savebar.dirty")
    assert pg.locator('[data-key="schk:/data/oldstuff"]').is_disabled()

    api.use()
    poll(t, api)
    pg.wait_for_selector("#toast >> text=desktop 已上线，已切回实时目录")
    t.scope_row("restore").wait_for()
    assert pg.locator(".treebox .banner.off").count() == 0
    assert "取消 1 项" in t.text(".savebar.dirty") and not t.scope_row("docs").locator("input").is_checked(), "草稿未丢"
    assert t.scope_row("restore").locator("input").is_enabled(), "上线后放开新增勾选"
    t.scope_row("restore").locator("input").check()
    assert "新增 1 项" in t.text(".savebar.dirty") and "取消 1 项" in t.text(".savebar.dirty")


def test_offline_draft_that_widens_is_not_saved(fake: Any, ui: Any) -> None:
    """原 R1 反例 a（test_offline_draft_that_widens_is_not_saved）：notes 全勾再取消 todo.md，离线拒收保草稿，在线展示扩大+取消并保存。"""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    narrow = [fixture(f"selection_post__{k}_notes_uncheck_todo")["request"]["body"] for k in ("dry_run", "saved")]
    wide = [fixture(f"selection_post__{k}_notes_whole_but_todo")["request"]["body"] for k in ("dry_run", "saved")]

    def whole_but_todo() -> None:
        t.go_scope()
        t.scope_row("notes").wait_for()
        t.scope_row("notes").locator("input").click()
        t.scope_row("notes").locator(".nmbtn").click()
        t.scope_row("todo.md").wait_for()
        assert t.scope_row("other.txt").locator("input").is_checked()
        t.scope_row("todo.md").locator("input").uncheck()
        assert "取消 1 项" in t.text(".savebar.dirty")

    # 离线仅取消 todo.md（widens=false）：可保存
    t.browse_row("projects").wait_for()
    t.go_scope()
    t.scope_row("notes").locator(".nmbtn").click()
    t.scope_row("todo.md").wait_for()
    t.scope_row("todo.md").locator("input").uncheck()
    api.inject("GET", "/api/ls", {"source": "desktop", "snap": fixture("snapshots__desktop")["response"]["body"]["snapshots"][0]["name"],
                                  "path": "/data/notes"}, 200, {"path": "/data/notes", "entries": [], "truncated": False})
    _go_offline_at_data(api, t)
    pg.locator('[data-key="foot:save"]').click()
    pg.wait_for_selector("#toast >> text=已保存")
    assert api.selection_posts() == narrow

    # 离线 notes 全勾再取消 todo.md（widens=true）：只发 dry_run，拒收并指明 /data/notes 扩大，保草稿
    api.use()
    pg.reload()
    whole_but_todo()
    _go_offline_at_data(api, t)
    pg.locator('[data-key="foot:save"]').click()
    pg.wait_for_selector(".dlg >> text=电脑离线，这次改动暂时不能保存")
    seen = t.text(".dlg")
    assert "备份范围有扩大" in seen and "/data/notes" in seen
    assert api.selection_posts() == narrow + wide[:1]
    pg.locator('[data-key="dlg:back"]').click()
    assert pg.locator(".savebar.dirty").count() == 1

    # 在线：明确列出扩大与不再同步，确认后保存
    api.use()
    pg.reload()
    whole_but_todo()
    pg.locator('[data-key="foot:save"]').click()
    pg.wait_for_selector(".dlg >> text=保存 2 处改动")
    rows = [r.inner_text() for r in pg.locator(".dlg .chg li").all()]
    assert rows == ["备份范围有扩大\n/data/notes", "不再同步\n/data/notes/todo.md"], rows
    pg.locator('[data-key="dlg:save"]').click()
    pg.wait_for_selector("#toast >> text=已保存")
    assert api.selection_posts() == narrow + wide[:1] + wide


def test_offline_tidied_selection_with_additions_is_not_saved(fake: Any, ui: Any) -> None:
    """原 R1 整理扩大（test_offline_tidied_selection_with_additions_is_not_saved）：离线仅取消但 PVE 整理后 widens=true，拒收。"""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    dry = fixture("selection_post__dry_run_laptop")["request"]["body"]
    tidy = copy.deepcopy(dry["selection"])
    for u in tidy["units"]:
        if u["path"] == "/home/alice/code":
            u["exclude"] = []
    widened, narrowed = widened_over("selection_get__laptop", tidy), narrowed_over("selection_get__laptop", tidy)
    dry2 = {**dry, "selection": tidy}
    for body in (dry, dry2):
        api.inject("POST", "/api/selection", body, 200,
                   {"revision": None, "notices": [], "selection": tidy, "widened": widened, "widens": True, "narrowed": narrowed})

    t.browse_row("projects").wait_for()
    t.select_pc("laptop")
    t.go_scope()
    t.scope_row("music").wait_for()
    t.scope_row("music").locator("input").click()
    pg.locator('[data-key="foot:save"]').click()
    pg.wait_for_selector(".dlg >> text=电脑离线，这次改动暂时不能保存")
    places = [r.inner_text() for r in pg.locator(".dlg ul.chg:not(.ops) li").all()]
    ops = [r.inner_text() for r in pg.locator(".dlg ul.chg.ops li").all()]
    assert places == ["备份范围有扩大\n/home/alice/code/build", "不再同步\n/home/alice/music"]
    assert ops == ["全部勾选\n/home/alice/code"]
    assert api.selection_posts() == [dry, dry2]


def test_every_place_the_backup_grows_shrinks_and_ops_apart(fake: Any, ui: Any) -> None:
    """原 S2（多处扩大）+ S1（单元下移缩小）+ N1（操作与位置分列）。"""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()
    t.go_scope()

    # S2：notes 全勾去 todo.md + 勾 restore → 确认框列 3 处
    t.scope_row("notes").locator("input").click()
    t.scope_row("notes").locator(".nmbtn").click()
    t.scope_row("todo.md").locator("input").uncheck()
    pg.locator('[data-key="scrumb:/data"]').click()
    t.scope_row("restore").locator("input").check()
    pg.locator('[data-key="foot:save"]').click()
    pg.wait_for_selector(".dlg >> text=保存 3 处改动")
    rows = [r.inner_text() for r in pg.locator(".dlg .chg li").all()]
    assert rows == ["备份范围有扩大\n/data/notes", "不再同步\n/data/notes/todo.md", "新增\n/data/restore"]
    pg.locator('[data-key="dlg:back"]').click()
    pg.locator('[data-key="foot:undo"]').click()

    # S1：取消 projects 再单勾 projects/app → 本地行空但服务端 narrowed/widened 列 2 处
    box = t.scope_row("projects").locator("input")
    box.click()
    box.click()
    t.scope_row("projects").locator(".nmbtn").click()
    t.scope_row("app").locator("input").check()
    assert "勾选有调整" in t.text(".savebar.dirty")
    assert t.scope_row("app").locator(".sz").inner_text() == "下一轮统计"
    pg.locator('[data-key="foot:save"]').click()
    pg.wait_for_selector(".dlg >> text=保存 2 处改动")
    rows = [r.inner_text() for r in pg.locator(".dlg .chg li").all()]
    assert rows == ["不再同步\n/data/projects", "备份范围有扩大\n/data/projects/app"]
    pg.locator('[data-key="dlg:save"]').click()
    pg.wait_for_selector("#toast >> text=已保存")

    # N1：studio work/README.md 合并 api 与 site → 位置与操作分列
    t.select_pc("studio")
    t.scope_row("work").locator(".nmbtn").click()
    t.scope_row("README.md").locator("input").check()
    pg.locator('[data-key="foot:save"]').click()
    pg.wait_for_selector(".dlg >> text=保存 1 处改动")
    places = [r.inner_text() for r in pg.locator(".dlg ul.chg:not(.ops) li").all()]
    ops = [r.inner_text() for r in pg.locator(".dlg ul.chg.ops li").all()]
    assert places == ["备份范围有扩大\n/data/work"] and ops == ["新增\n/data/work/README.md"]
    assert "页面上的操作（已经算在上面的变化里，不另计数）" in t.text(".dlg")
    pg.locator('[data-key="dlg:save"]').click()
    pg.wait_for_selector("#toast >> text=已保存")


def test_going_offline_after_the_dry_run_is_checked_before_saving(fake: Any, ui: Any) -> None:
    """原 R1 item 2：试算时在线、确认前变离线 → 正式提交前重读总览发现离线并拒收扩大。"""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()
    t.go_scope()
    t.scope_row("projects").locator(".nmbtn").click()
    t.scope_row("old").locator("input").check()
    pg.locator('[data-key="foot:save"]').click()
    pg.wait_for_selector(".dlg >> text=保存 1 处改动")
    overviews = len(api.asked("GET", "/api/overview"))
    api.use("overview__desktop_offline")
    pg.locator('[data-key="dlg:save"]').click()
    pg.wait_for_selector(".dlg >> text=电脑已经离线，这次改动暂时不能保存")
    assert "/data/projects/old" in t.text(".dlg")
    assert len(api.asked("GET", "/api/overview")) == overviews + 1
    assert api.selection_posts() == [fixture("selection_post__dry_run")["request"]["body"]]
    pg.locator('[data-key="dlg:back"]').click()
    assert pg.locator(".savebar.dirty").count() == 1


def test_save_refused_conflict_413_422_and_backup_pending(fake: Any, ui: Any) -> None:
    """原 test_save_refused + test_refused_dry_runs_keep_the_draft + 正式保存 413 + backup_now 202。"""
    from vault_web import contract

    vectors = json.loads((PROJECT_ROOT / "tests" / "fixtures" / "selection_vectors.json").read_text(encoding="utf-8"))
    codes = sorted({c["error"] for c in vectors["canonical"] if c["error"]}) + ["selection_too_large"]

    api = fake("backup_now__pending")
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()
    t.select_pc("studio")
    pg.locator('[data-key="top:backup"]').click()
    toast = pg.locator("#toast > div", has_text=fixture("backup_now__pending")["response"]["body"]["error"]["message"])
    toast.wait_for()
    assert "bad" not in (toast.get_attribute("class") or "")

    # 切回 desktop 测全量 422 试算拒收 + 413 试算拒收 + 正式保存 409 冲突与重载 + 正式保存 413
    t.select_pc("desktop")
    t.go_scope()
    t.scope_row("restore").wait_for()
    dry = fixture("selection_post__dry_run_restore")["request"]["body"]
    t.scope_row("restore").locator("input").check()
    save = pg.locator('[data-key="foot:save"]')

    for n, code in enumerate(codes, 1):
        ans = fixture(f"selection_post__error_{code}")["response"]
        api.inject("POST", "/api/selection", dry, ans["status"], ans["body"])
        save.click()
        until(lambda: len(api.selection_posts()) == n, f"dry run refused: {code}")
        pg.wait_for_selector(f"#toast >> text=未保存：{ans['body']['error']['message']}")
        pg.wait_for_selector('.savebar.dirty [data-key="foot:save"]:not([disabled])')
        assert t.scope_row("restore").locator("input").is_checked() and pg.locator(".dlg").count() == 0

    api.uninject("POST", "/api/selection", dry)
    # 正式保存阶段返回 409 冲突
    api.use("selection_post__saved_restore_error_conflict")
    save.click()
    pg.locator('[data-key="dlg:save"]').click()
    pg.wait_for_selector(".dlg >> text=勾选已经在别处改过，请刷新后再保存")
    pg.locator('[data-key="dlg:reload"]').click()
    pg.wait_for_selector(".savebar:not(.dirty)")
    assert not t.scope_row("restore").locator("input").is_checked()

    # 正式保存阶段返回 413 selection_too_large：保草稿
    api.use()
    pg.locator('[data-key="sdir:/data/notes"]').click()
    t.scope_row("todo.md").locator("input").uncheck()
    notes_saved = fixture("selection_post__saved_notes_uncheck_todo")["request"]["body"]
    too_big = fixture("selection_post__error_selection_too_large")["response"]
    api.inject("POST", "/api/selection", notes_saved, too_big["status"], too_big["body"])
    save.click()
    until(lambda: notes_saved in api.selection_posts(), "real save 413 sent")
    pg.wait_for_selector(f"#toast >> text=未保存：{too_big['body']['error']['message']}")
    pg.wait_for_selector('.savebar.dirty [data-key="foot:save"]:not([disabled])')
    assert not t.scope_row("todo.md").locator("input").is_checked() and pg.locator(".savebar.dirty").count() == 1

    # 试算超时 502 保草稿
    api.uninject("POST", "/api/selection", notes_saved)
    notes_dry = fixture("selection_post__dry_run_notes_uncheck_todo")["request"]["body"]
    api.inject("POST", "/api/selection", notes_dry, *contract.error_body("host_unavailable", "PVE 没有及时完成试算，请稍后再保存"))
    save.click()
    pg.wait_for_selector("#toast .bad >> text=未保存：PVE 没有及时完成试算，请稍后再保存")
    pg.wait_for_selector('.savebar.dirty [data-key="foot:save"]:not([disabled])')
    assert pg.locator(".savebar.dirty").count() == 1


def test_the_server_selection_is_what_is_saved_and_post_save_tidied(fake: Any, ui: Any) -> None:
    """原 test_the_server_selection_is_what_is_saved + test_a_save_pve_tidied_after_the_dry_run_says_so。"""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()
    t.go_scope()
    t.scope_row("restore").wait_for()

    dry = fixture("selection_post__dry_run_restore")["request"]["body"]
    saved = fixture("selection_post__saved_restore")["request"]["body"]
    tidy = copy.deepcopy(dry["selection"])
    for u in tidy["units"]:
        if u["path"] == "/data/restore":
            u["exclude"] = ["tmp/"]
    grows = {"widened": widened_over("selection_get__normal", tidy), "widens": True, "narrowed": narrowed_over("selection_get__normal", tidy)}
    dry2 = {**dry, "selection": tidy}
    saved2 = {k: v for k, v in dry2.items() if k != "dry_run"}

    # 1. 试算时 PVE 整理 → 二次试算 → 确认框提示整理 → 保存整理版
    api.inject("POST", "/api/selection", dry, 200, {"revision": None, "notices": [], "selection": tidy, **grows})
    api.inject("POST", "/api/selection", dry2, 200, {"revision": None, "notices": [], "selection": tidy, **grows})
    api.inject("POST", "/api/selection", saved2, 200, {"revision": 9, "notices": [], "selection": tidy, **grows})
    t.scope_row("restore").locator("input").check()
    pg.locator('[data-key="foot:save"]').click()
    pg.wait_for_selector(".dlg >> text=PVE 按规则整理了这份勾选，和页面上的草稿不完全一样")
    pg.locator('[data-key="dlg:save"]').click()
    pg.wait_for_selector("#toast >> text=已保存，下一次成功备份时生效")
    assert "PVE 整理后" not in t.text("#toast")
    assert api.selection_posts() == [dry, dry2, saved2]

    # 2. 正式保存阶段 PVE 再次整理 → toast 明确说明按 PVE 保存的显示
    api.uninject("POST", "/api/selection", dry)
    api.inject("POST", "/api/selection", saved, 200, {"revision": 9, "notices": [], "selection": tidy, **grows})
    pg.reload()
    t.go_scope()
    t.scope_row("restore").locator("input").check()
    pg.locator('[data-key="foot:save"]').click()
    pg.locator('[data-key="dlg:save"]').click()
    pg.wait_for_selector("#toast >> text=PVE 整理后的勾选和提交的不完全一样，页面按 PVE 保存的显示")
    pg.wait_for_selector(".savebar:not(.dirty)")
