"""备份保险库第二版第一期（模板 D）「备份范围」勾选、试算与保存测试。"""
from __future__ import annotations

import copy
from typing import Any

from test_pve_page import (LAPTOP_LATEST, LATEST, FakeApi, Ui, fixture, narrowed_over, until, widened_over)
from test_pve_page import browser, fake, ui  # noqa: F401
from test_vault_web import chain  # noqa: F401


def test_scope_browse_sizes_rules_and_save(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()
    t.go_scope()
    t.scope_row("docs").wait_for()

    # 左栏备份项 + 右栏只读规则 + 中栏大小/三态/排除说明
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

    # 进入 projects，勾选 old 并保存（dry_run → 确认框 → 正式保存）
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

    # 200 项分页加载与超 20,000 项提示
    t.scope_row("photos").locator(".nmbtn").click()
    pg.wait_for_selector(".more-row >> text=已显示 200 / 12,480 项")
    pg.locator('[data-key="scope:more"]').click()
    pg.wait_for_selector(".more-row >> text=已显示 400 / 12,480 项")
    pg.locator('[data-key="scrumb:/data/docs"]').click()
    t.scope_row("scans").locator(".nmbtn").click()
    pg.wait_for_selector(".treebox .banner >> text=这个文件夹超过 20,000 项")

    # history_complete=false 提示
    pg.locator('[data-key="sdir:/data/projects"]').click()
    t.scope_row("old2").locator(".nmbtn").click()
    pg.wait_for_selector(".treebox .banner >> text=这一层的「已停止同步」标注不完整")

    # 不可重试错误（unsupported_name / too_complex）只给「回到上一级」
    pg.locator('[data-key="sdir:/data/notes"]').click()
    t.scope_row("plan").locator(".nmbtn").click()
    t.scope_row("a\\b").locator(".nmbtn").click()
    pg.wait_for_selector('[data-key="scope:up"]')
    assert pg.locator('[data-key="scope:retry-list"]').count() == 0
    pg.locator('[data-key="scope:up"]').click()
    t.scope_row("q1.md").wait_for()

    # 可重试错误（busy / timeout）提供「重试」
    api.use("live_ls__error_timeout")
    pg.locator('[data-key="sdir:/data/projects"]').click()
    pg.wait_for_selector(".treebox >> text=读取超时，请稍后再试")
    assert pg.locator('[data-key="scope:retry-list"]').count() == 1
    api.use()
    pg.locator('[data-key="scope:retry-list"]').click()
    t.scope_row("package.json").wait_for()


def test_draft_is_real_change_and_switch_pc_guard(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()
    t.go_scope()
    t.scope_row("restore").wait_for()

    # 勾选后立刻取消：无差异，保存条恢复干净
    t.scope_row("restore").locator("input").check()
    assert pg.locator(".savebar.dirty").count() == 1
    t.scope_row("restore").locator("input").uncheck()
    assert pg.locator(".savebar.dirty").count() == 0

    # 有未保存改动时切电脑：弹出保护确认框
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


def test_offline_untick_and_widens_refused(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()

    # 离线电脑 laptop：只能取消勾选，且可以保存（缩小范围）
    t.select_pc("laptop")
    t.go_scope()
    t.scope_row("music").wait_for()
    assert pg.locator(".treebox .banner.off").count() >= 1
    assert t.scope_row("documents").locator("input").is_checked()
    assert pg.evaluate("() => document.querySelector('[data-key=\"schk:/home/alice/code\"]').indeterminate") is True
    # music 是部分勾选（indeterminate），点一下取消整项
    t.scope_row("music").locator("input").click()
    pg.locator('[data-key="foot:save"]').click()
    pg.wait_for_selector("#toast >> text=已保存，下一次成功备份时生效")
    assert api.selection_posts() == [
        fixture("selection_post__dry_run_laptop")["request"]["body"],
        fixture("selection_post__saved_laptop")["request"]["body"],
    ]

    # 在线电脑 desktop 勾选 restore 后变离线，保存时被拒绝并列出扩大项
    t.select_pc("desktop")
    t.scope_row("restore").wait_for()
    t.scope_row("restore").locator("input").check()
    api.use("overview__desktop_offline")
    pg.locator('[data-key="foot:save"]').click()
    pg.wait_for_selector(".dlg >> text=保存 1 处改动")
    pg.locator('[data-key="dlg:save"]').click()
    pg.wait_for_selector(".dlg >> text=电脑已经离线，这次改动暂时不能保存")
    assert "/data/restore" in t.text(".dlg")
    # 正式保存没有发出（只有 dry_run）
    assert len([p for p in api.selection_posts() if p["source"] == "desktop" and not p.get("dry_run")]) == 0


def test_widened_narrowed_ops_and_pve_tidied(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()
    t.go_scope()
    t.scope_row("restore").wait_for()

    # PVE 试算整理后（selection 与草稿不同）：页面二次试算并在确认框注明整理
    dry_req = fixture("selection_post__dry_run_restore")["request"]["body"]
    tidied_sel = fixture("selection_post__dry_run_plain")["request"]["body"]["selection"]
    tidied_dry_req = {**dry_req, "selection": tidied_sel}
    tidied_save_req = {k: v for k, v in tidied_dry_req.items() if k != "dry_run"}
    tidied_dry_resp = {
        "revision": None, "notices": [], "selection": tidied_sel,
        "widened": widened_over("selection_get__normal", tidied_sel),
        "widens": bool(widened_over("selection_get__normal", tidied_sel)),
        "narrowed": narrowed_over("selection_get__normal", tidied_sel),
    }
    api.inject("POST", "/api/selection", dry_req, 200, tidied_dry_resp)
    api.inject("POST", "/api/selection", tidied_dry_req, 200, tidied_dry_resp)
    api.inject("POST", "/api/selection", tidied_save_req, 200, {**tidied_dry_resp, "revision": 9})

    t.scope_row("restore").locator("input").check()
    pg.locator('[data-key="foot:save"]').click()
    pg.wait_for_selector(".dlg >> text=PVE 按规则整理了这份勾选")
    pg.locator('[data-key="dlg:save"]').click()
    pg.wait_for_selector("#toast >> text=已保存，下一次成功备份时生效")
    assert api.selection_posts() == [dry_req, tidied_dry_req, tidied_save_req]


def test_save_refused_conflict_too_large_and_dry_run_errors(fake: Any, ui: Any) -> None:
    from vault_web import contract

    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()
    t.go_scope()
    t.scope_row("restore").wait_for()

    # 409 conflict：弹出冲突框，点「重新载入勾选」丢草稿并刷新
    api.use("selection_post__dry_run_restore_error_conflict")
    t.scope_row("restore").locator("input").check()
    pg.locator('[data-key="foot:save"]').click()
    pg.wait_for_selector(".dlg >> text=勾选已经在别处改过")
    pg.locator('[data-key="dlg:reload"]').click()
    pg.wait_for_selector(".savebar:not(.dirty)")

    # 413 selection_too_large：保留草稿不丢失
    t.scope_row("restore").locator("input").check()
    dry_req = fixture("selection_post__dry_run_restore")["request"]["body"]
    api.inject("POST", "/api/selection", dry_req, *contract.error_body("selection_too_large"))
    pg.locator('[data-key="foot:save"]').click()
    pg.wait_for_selector("#toast .bad >> text=这次勾选或改动太大")
    assert pg.locator(".savebar.dirty").count() == 1 and t.scope_row("restore").locator("input").is_checked()
