"""备份保险库第二版第一期（模板 D）异步并发竞态与迟到回答测试。"""
from __future__ import annotations

import copy
from typing import Any

import pytest

from test_pve_page import (LATEST, FakeApi, Ui, fixture, no_root, overview_says, overview_with,
                           pending_save, poll, result_is, until)
from test_pve_page import browser, fake, ui  # noqa: F401
from test_vault_web import chain  # noqa: F401


def _pve_saved_untick_todo() -> dict[str, Any]:
    sel = fixture("selection_get__normal")["response"]["body"]
    sel["revision"] = 9
    sel["selection"] = fixture("selection_post__saved_notes_uncheck_todo")["request"]["body"]["selection"]
    return sel


def test_pending_save_202_and_result_polling(fake: Any, ui: Any) -> None:
    from vault_web import contract

    api = fake()
    t = ui(api.base)
    pg = t.pg
    dry, saved = (fixture(f"selection_post__{k}_notes_uncheck_todo")["request"]["body"] for k in ("dry_run", "saved"))
    status, body = pending_save()
    asks = {"id": body["request_id"]}
    api.inject("POST", "/api/selection", saved, status, body)

    t.browse_row("projects").wait_for()
    t.go_scope()
    pg.locator('[data-key="sdir:/data/notes"]').click()
    t.scope_row("todo.md").wait_for()
    t.scope_row("todo.md").locator("input").uncheck()
    pg.locator('[data-key="foot:save"]').click()

    # 202 是提示，不是「未保存」错误；保存条进入待确认并自动问 selection/result
    toast = pg.locator("#toast > div", has_text=body["error"]["message"])
    toast.wait_for()
    assert "bad" not in (toast.get_attribute("class") or "") and "未保存" not in t.text("#toast")
    assert api.selection_posts() == [dry, saved]
    pg.wait_for_selector(".savebar >> text=已提交，正在等待 PVE 确认")
    until(lambda: api.answered("GET", "/api/selection/result") == [asks], "auto-poll selection/result")

    # 再次改动变成新草稿，改回提交时的勾选则恢复待确认
    t.scope_row("other.txt").locator("input").check()
    assert "还没保存" in t.text(".savebar.dirty")
    t.scope_row("other.txt").locator("input").uncheck()
    pg.wait_for_selector(".savebar >> text=已提交，正在等待 PVE 确认")

    # 点刷新：pending → 继续等；host_unavailable → 提示问不到但继续等；saved → 读最新勾选恢复正常
    pg.locator('[data-key="foot:recheck"]').click()
    pg.wait_for_selector("#toast >> text=PVE 还没有处理完，请稍后再刷新")

    down = contract.error_body("host_unavailable")
    api.inject("GET", "/api/selection/result", asks, *down)
    pg.locator('[data-key="foot:recheck"]').click()
    pg.wait_for_selector(f"#toast .bad >> text=问不到这次提交的结果：{down[1]['error']['message']}")
    assert "已提交，正在等待 PVE 确认" in t.text(".savebar")

    result_is(api, "saved", asks["id"])
    api.inject("GET", "/api/selection", {"source": "desktop"}, 200, _pve_saved_untick_todo())
    pg.locator('[data-key="foot:recheck"]').click()
    pg.wait_for_selector("#toast >> text=已保存")
    pg.wait_for_selector(".savebar:not(.dirty) >> text=已选")


@pytest.mark.parametrize("became", ("refused", "unknown"))
def test_pending_save_settled_on_overview_poll(fake: Any, ui: Any, became: str) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    saved = fixture("selection_post__saved_notes_uncheck_todo")["request"]["body"]
    api.inject("POST", "/api/selection", saved, *pending_save())

    t.browse_row("projects").wait_for()
    t.go_scope()
    pg.locator('[data-key="sdir:/data/notes"]').click()
    t.scope_row("todo.md").locator("input").uncheck()
    pg.locator('[data-key="foot:save"]').click()
    pg.wait_for_selector(".savebar >> text=已提交，正在等待 PVE 确认")

    result_is(api, became)
    poll(t, api)
    # 被拒绝或找不到记录后不再等：草稿留着作为未保存改动
    pg.wait_for_selector(".savebar.dirty >> text=还没保存")


def test_overview_poll_follows_or_warns_base_revision(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()
    t.go_scope()
    t.scope_row("docs").wait_for()

    # 无本地改动时：总览发现 revision 9，自动重读 selection
    api.inject("GET", "/api/selection", {"source": "desktop"}, 200, _pve_saved_untick_todo())
    overview_says(api, overview_with({"desktop": {"selection": {"revision": 9}}}))
    poll(t, api)
    pg.wait_for_selector("#toast >> text=PVE 上的勾选已更新，页面已经重新读取")

    # 有本地改动时：总览发现 revision 10，不覆盖草稿，显示提示条和「重新载入勾选」
    t.scope_row("docs").locator("input").uncheck()
    overview_says(api, overview_with({"desktop": {"selection": {"revision": 10}}}))
    poll(t, api)
    pg.wait_for_selector(".treebox .banner >> text=PVE 上的勾选已更新")
    assert pg.locator('[data-key="scope:reload"]').count() == 1
    assert not t.scope_row("docs").locator("input").is_checked(), "本地草稿不能被偷偷覆盖"


def test_late_answers_are_dropped(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()

    # 1. 迟到的浏览预览：打开 package.json 挂起，切到 a[1].log 完成，再放行旧回答，不应覆盖当前预览
    t.browse_row("projects").locator(".fname").click()
    t.browse_row("package.json").wait_for()
    pkg_q = {"source": "desktop", "snap": LATEST, "path": "/data/projects/package.json"}
    gate = api.hold("GET", "/api/preview", pkg_q, once=True)
    t.browse_row("package.json").locator(".fname").click()
    until(lambda: pkg_q in api.asked("GET", "/api/preview"), "package.json preview held")

    t.browse_row("a[1].log").locator(".fname").click()
    pg.wait_for_selector(".recs .fp-t >> text=a[1].log")
    gate.set()
    pg.wait_for_timeout(120)
    assert "a[1].log" in t.text(".recs .fp-t") and '"name": "app"' not in t.text(".recs")

    # 2. 迟到的备份范围目录回答：切去 studio 再切回，挂起的旧列表放行后不能覆盖当前内容
    t.go_scope()
    t.scope_row("notes").wait_for()
    notes_q = {"source": "desktop", "root": "0", "path": "notes"}
    gate2 = api.hold("GET", "/api/live/ls", notes_q, once=True)
    t.scope_row("notes").locator(".nmbtn").click()
    until(lambda: notes_q in api.asked("GET", "/api/live/ls"), "notes live_ls held")
    t.select_pc("studio")
    t.scope_row("Desktop.txt").wait_for()
    gate2.set()
    pg.wait_for_timeout(120)
    assert t.text(".pcbtn") == "studio" and t.scope_row("Desktop.txt").count() == 1


def test_root_change_or_pc_removed_drops_pending_flow(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()
    t.go_scope()
    t.scope_row("restore").wait_for()

    # 打开保存确认框，同时总览回报根目录没了：确认框必须自动关闭并废弃保存流程
    t.scope_row("restore").locator("input").check()
    pg.locator('[data-key="foot:save"]').click()
    pg.wait_for_selector(".dlg >> text=保存 1 处改动")
    overview_says(api, overview_with({"desktop": no_root()}))
    poll(t, api)
    pg.wait_for_selector(".treebox >> text=没有可浏览的目录")
    assert pg.locator(".dlg").count() == 0

    # 切到 studio 后总览里删除 studio：弹出提示并自动切到剩余电脑，不崩溃
    t.select_pc("studio")
    t.scope_row("Desktop.txt").wait_for()
    body = copy.deepcopy(fixture("overview__mixed")["response"]["body"])
    body["computers"] = [c for c in body["computers"] if c["name"] != "studio"]
    overview_says(api, body)
    poll(t, api)
    pg.wait_for_selector("#toast .bad >> text=PVE 上已经没有 studio 这台电脑")
    assert t.text(".pcbtn") == "desktop"
