"""备份保险库第二版第一期（模板 D）异步并发竞态、读锁、50s 超时与 202 状态机测试。"""
from __future__ import annotations

import copy
from typing import Any

import pytest

from test_pve_page import (LATEST, FakeApi, Ui, _handled, fixture, narrowed_over, no_root,
                           overview_says, overview_with, pending_save, poll, result_is, until, widened_over)
from test_pve_page import browser, fake, ui  # noqa: F401
from test_vault_web import chain  # noqa: F401

ROOT = {"source": "desktop", "root": "0", "path": ""}
NOTES = {"source": "desktop", "root": "0", "path": "notes"}
DESKTOP_SEL = {"source": "desktop"}
REV9 = {"desktop": {"selection": {"revision": 9, "pending_revision": 9}}}


def _pve_saved_untick_todo(revision: int = 9) -> dict[str, Any]:
    after = fixture("selection_get__normal")["response"]["body"]
    return {**after, "revision": revision, "selection": fixture("selection_post__saved_notes_uncheck_todo")["response"]["body"]["selection"]}


def _pve_saved_without_docs(revision: int = 9) -> dict[str, Any]:
    after = fixture("selection_get__normal")["response"]["body"]
    return {**after, "revision": revision, "selection": fixture("selection_post__saved_plain")["response"]["body"]["selection"]}


def _notes_without_todo(api: FakeApi) -> None:
    body = fixture("live_ls__include_mode")["response"]["body"]
    todo = next(e for e in body["entries"] if e["name"] == "todo.md")
    todo.update(check="none", sync_state="stopped")
    todo.pop("stats", None)
    api.inject("GET", "/api/live/ls", NOTES, 200, body)


def _root_without_docs(api: FakeApi) -> None:
    body = fixture("live_ls__root")["response"]["body"]
    docs = next(e for e in body["entries"] if e["name"] == "docs")
    docs.update(check="none", sync_state="stopped")
    docs.pop("stats", None)
    api.inject("GET", "/api/live/ls", ROOT, 200, body)


def _locked(t: Ui, *names: str) -> None:
    """读勾选期间：复选框全禁用并标明原因，撤销/保存/刷新按钮也禁用。"""
    for name in names:
        assert t.scope_row(name).locator("input").is_disabled(), name
        assert t.scope_row(name).locator("label.cbx").get_attribute("title") == "正在读取勾选，请稍等", name
    for key in ("foot:undo", "foot:save", "foot:recheck"):
        b = t.pg.locator(f'[data-key="{key}"]')
        assert b.count() == 0 or b.is_disabled(), key


def _submitted_untick_todo(api: FakeApi, t: Ui) -> dict[str, Any]:
    pg = t.pg
    api.inject("POST", "/api/selection", fixture("selection_post__saved_notes_uncheck_todo")["request"]["body"], *pending_save())
    t.browse_row("projects").wait_for()
    t.go_scope()
    pg.locator('[data-key="sdir:/data/notes"]').click()
    t.scope_row("todo.md").wait_for()
    t.scope_row("todo.md").locator("input").uncheck()
    pg.locator('[data-key="foot:save"]').click()
    pg.wait_for_selector(".savebar >> text=已提交，正在等待 PVE 确认")
    return _pve_saved_untick_todo()


# ---------------------------------------------------------------------------
# 1. 202 待确认与手动刷新
# ---------------------------------------------------------------------------

def test_a_save_accepted_but_not_confirmed_is_not_called_unsaved(fake: Any, ui: Any) -> None:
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
    t.scope_row("todo.md").locator("input").uncheck()
    pg.locator('[data-key="foot:save"]').click()

    toast = pg.locator("#toast > div", has_text=body["error"]["message"])
    toast.wait_for()
    assert "bad" not in (toast.get_attribute("class") or "") and "未保存" not in t.text("#toast")
    assert api.selection_posts() == [dry, saved]
    pg.wait_for_selector(".savebar >> text=已提交，正在等待 PVE 确认")
    until(lambda: api.answered("GET", "/api/selection/result") == [asks], "auto-poll selection/result")

    t.scope_row("other.txt").locator("input").check()
    assert "还没保存" in t.text(".savebar.dirty")
    t.scope_row("other.txt").locator("input").uncheck()
    pg.wait_for_selector(".savebar >> text=已提交，正在等待 PVE 确认")

    pg.locator('[data-key="foot:recheck"]').click()
    pg.wait_for_selector("#toast >> text=PVE 还没有处理完，请稍后再刷新")

    down = contract.error_body("host_unavailable")
    api.inject("GET", "/api/selection/result", asks, *down)
    pg.locator('[data-key="foot:recheck"]').click()
    pg.wait_for_selector(f"#toast .bad >> text=问不到这次提交的结果：{down[1]['error']['message']}")
    assert "已提交，正在等待 PVE 确认" in t.text(".savebar")

    result_is(api, "saved", asks["id"])
    api.inject("GET", "/api/selection", DESKTOP_SEL, 200, _pve_saved_untick_todo())
    pg.locator('[data-key="foot:recheck"]').click()
    pg.wait_for_selector("#toast >> text=已保存")
    pg.wait_for_selector(".savebar:not(.dirty) >> text=已选")


# ---------------------------------------------------------------------------
# 2. 读锁（原 U1：刷新读锁 + 冲突重读锁，成功与失败保草稿）
# ---------------------------------------------------------------------------

def test_a_refresh_and_conflict_reload_lock_the_ticks(fake: Any, ui: Any) -> None:
    from vault_web import contract

    api = fake()
    t = ui(api.base)
    pg = t.pg

    # (a) 202 后点「刷新」读 selection 期间锁定勾选，返回另一版本时提示按 PVE 显示
    _submitted_untick_todo(api, t)
    other_ver = {**fixture("selection_get__normal")["response"]["body"], "revision": 10}
    api.inject("GET", "/api/selection", DESKTOP_SEL, 200, other_ver)
    gate = api.hold("GET", "/api/selection", DESKTOP_SEL, once=True)
    pg.locator('[data-key="foot:recheck"]').click()
    until(lambda: len(api.asked("GET", "/api/selection")) == 2, "refresh read held")
    _locked(t, "other.txt", "todo.md")
    gate.set()
    pg.wait_for_selector("#toast >> text=PVE 上的勾选和提交的不一样，页面按 PVE 上的显示")
    assert t.scope_row("other.txt").locator("input").is_enabled()

    # (b) 冲突后点「重新载入勾选」：先测失败（解锁并保草稿），再测成功（解锁并清脏状态）
    api.uninject("GET", "/api/selection", DESKTOP_SEL)
    api.use("selection_post__dry_run_restore_error_conflict")
    pg.reload()
    t.go_scope()
    t.scope_row("restore").locator("input").check()
    pg.locator('[data-key="foot:save"]').click()
    pg.wait_for_selector(".dlg >> text=勾选已经在别处改过")

    api.inject("GET", "/api/selection", DESKTOP_SEL, *contract.error_body("host_unavailable"))
    gate2 = api.hold("GET", "/api/selection", DESKTOP_SEL, once=True)
    n_reads = len(api.asked("GET", "/api/selection"))
    pg.locator('[data-key="dlg:reload"]').click()
    until(lambda: len(api.asked("GET", "/api/selection")) == n_reads + 1, "conflict reload held")
    _locked(t, "restore", "docs", "notes")
    gate2.set()
    pg.wait_for_selector("#toast .bad >> text=读不到勾选：宿主机暂时没有响应")
    assert t.scope_row("restore").locator("input").is_checked() and t.scope_row("docs").locator("input").is_enabled()

    # 再次冲突重读成功
    api.inject("GET", "/api/selection", DESKTOP_SEL, 200, other_ver)
    pg.locator('[data-key="foot:save"]').click()
    pg.locator('[data-key="dlg:reload"]').click()
    pg.wait_for_selector(".savebar:not(.dirty)")
    assert not t.scope_row("restore").locator("input").is_checked()


# ---------------------------------------------------------------------------
# 3. 50 秒请求超时（原 N14 读勾选超时 + 正式保存超时主动重读）
# ---------------------------------------------------------------------------

def test_50_second_timeouts_on_selection_read_and_save(fake: Any, ui: Any) -> None:
    api = fake("selection_post__dry_run_restore_error_conflict")
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()
    t.go_scope()

    # (a) N14：冲突重读挂起超 50s 自动放弃、解锁、保草稿
    t.scope_row("restore").locator("input").check()
    pg.locator('[data-key="foot:save"]').click()
    pg.wait_for_selector(".dlg >> text=勾选已经在别处改过")
    read_gate = api.hold("GET", "/api/selection", DESKTOP_SEL, once=True)
    n_reads = len(api.asked("GET", "/api/selection"))
    pg.locator('[data-key="dlg:reload"]').click()
    until(lambda: len(api.asked("GET", "/api/selection")) == n_reads + 1, "reload held")
    _locked(t, "restore", "docs")
    pg.clock.fast_forward(51_000)
    pg.wait_for_selector("#toast .bad >> text=读不到勾选：保险库页面的服务 50 秒内没有回答，请稍后再试")
    assert t.scope_row("restore").locator("input").is_checked() and t.scope_row("docs").locator("input").is_enabled()
    read_gate.set()

    # (b) 正式保存挂起超 50s：PVE 未保存 → 立即重读，保草稿且不误报「未保存：」；PVE 已保存 → 提示「已保存」
    api.use()
    pg.locator('[data-key="foot:undo"]').click()
    pg.locator('[data-key="sdir:/data/notes"]').click()
    t.scope_row("todo.md").locator("input").uncheck()
    saved = fixture("selection_post__saved_notes_uncheck_todo")["request"]["body"]
    save_gate1 = api.hold("POST", "/api/selection", saved, once=True)
    pg.locator('[data-key="foot:save"]').click()
    until(lambda: saved in api.selection_posts(), "real save 1 held")
    pg.clock.fast_forward(51_000)
    pg.wait_for_selector("#toast .bad >> text=没有等到保存的回答（保险库页面的服务 50 秒内没有回答，请稍后再试），不确定 PVE 有没有保存")
    assert "未保存：" not in t.text("#toast")
    assert not t.scope_row("todo.md").locator("input").is_checked() and pg.locator(".savebar.dirty").count() == 1
    assert api.asked("GET", "/api/selection/result") == []
    save_gate1.set()

    # 再试一次 50s 超时但 PVE 实际已落盘 revision 9 → 主动重读后报「已保存」
    save_gate2 = api.hold("POST", "/api/selection", saved, once=True)
    n_posts = len(api.selection_posts())
    pg.locator('[data-key="foot:save"]').click()
    until(lambda: len(api.selection_posts()) == n_posts + 2, "real save 2 held")
    api.inject("GET", "/api/selection", DESKTOP_SEL, 200, _pve_saved_untick_todo())
    _notes_without_todo(api)
    pg.clock.fast_forward(51_000)
    pg.wait_for_selector("#toast >> text=已保存")
    pg.wait_for_selector(".savebar:not(.dirty) >> text=已选")
    assert "未保存" not in t.text("#toast")
    save_gate2.set()


# ---------------------------------------------------------------------------
# 4. 202 多电脑各自等待 + 切回/改回/新根/新修订/整理版 202
# ---------------------------------------------------------------------------

def test_each_computer_waits_for_its_own_submission(fake: Any, ui: Any) -> None:
    """原 test_each_computer_waits_for_its_own_submission：desktop 与 laptop 独立等待 202，互不覆盖。"""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    _submitted_untick_todo(api, t)
    asks = {"id": pending_save()[1]["request_id"]}
    until(lambda: api.answered("GET", "/api/selection/result") == [asks], "desktop result polled")

    other = "1797162300-fedcba9876543210"
    api.inject("POST", "/api/selection", fixture("selection_post__saved_laptop")["request"]["body"], *pending_save(other))
    result_is(api, "pending", other)
    t.select_pc("laptop")
    t.scope_row("music").locator("input").click()
    pg.locator('[data-key="foot:save"]').click()
    pg.wait_for_selector(".savebar >> text=已提交，正在等待 PVE 确认")
    until(lambda: {"id": other} in api.answered("GET", "/api/selection/result"), "laptop result polled")

    # 切回 desktop 仍等待，并继续轮询 desktop 的 id
    t.select_pc("desktop")
    pg.wait_for_selector(".savebar >> text=已提交，正在等待 PVE 确认")
    until(lambda: api.answered("GET", "/api/selection/result").count(asks) == 2, "desktop polled again")
    pg.locator('[data-key="sdir:/data/notes"]').click()
    assert not t.scope_row("todo.md").locator("input").is_checked()

    # desktop 被拒、laptop 已保存：各自结算
    result_is(api, "refused")
    result_is(api, "saved", other)
    saved_laptop = fixture("selection_post__saved_laptop")["response"]["body"]
    api.inject("GET", "/api/selection", {"source": "laptop"}, 200,
               {**fixture("selection_get__laptop")["response"]["body"], "revision": saved_laptop["revision"], "selection": saved_laptop["selection"]})
    poll(t, api)
    pg.wait_for_selector(".savebar.dirty >> text=还没保存")

    t.select_pc("laptop")
    pg.locator('[data-key="dlg:discard"]').click()
    pg.wait_for_selector("#toast >> text=已保存")
    t.scope_row("documents").wait_for()
    assert "已提交" not in t.text(".savebar") and not t.scope_row("music").locator("input").is_checked()


def test_202_undo_new_root_new_revision_and_tidied(fake: Any, ui: Any) -> None:
    """原 U2②（202 改回原样自动跟随）+ V3（root 变作废旧 202）+ T5（新 revision 作废旧 202 + 整理版 202）。"""
    api = fake()
    t = ui(api.base)
    pg = t.pg

    # (a) U2②：202 后把 todo.md 勾回原样，PVE 落盘 rev 9 后自动跟随并提示已保存
    after = _submitted_untick_todo(api, t)
    t.scope_row("todo.md").locator("input").check()
    pg.wait_for_selector(".savebar:not(.dirty) >> text=已选")
    api.inject("GET", "/api/selection", DESKTOP_SEL, 200, after)
    _notes_without_todo(api)
    overview_says(api, overview_with(REV9))
    poll(t, api)
    pg.wait_for_selector("#toast >> text=已保存")
    assert not t.scope_row("todo.md").locator("input").is_checked()

    # (b) T5：base_revision 推进到 10 后，旧 202 作废，重勾同一改动为新草稿而非待确认
    api.uninject("GET", "/api/selection", DESKTOP_SEL)
    api.uninject("GET", "/api/live/ls", NOTES)
    overview_says(api, None)
    pg.reload()
    _submitted_untick_todo(api, t)
    t.select_pc("studio")
    t.scope_row("Desktop.txt").wait_for()
    normal = fixture("selection_get__normal")["response"]["body"]
    api.inject("GET", "/api/selection", DESKTOP_SEL, 200, {**normal, "revision": 10})
    t.select_pc("desktop")
    pg.locator('[data-key="sdir:/data/notes"]').click()
    t.scope_row("todo.md").locator("input").uncheck()
    pg.wait_for_selector(".savebar.dirty >> text=还没保存")
    assert "已提交" not in t.text(".savebar") and pg.locator('[data-key="foot:save"]').is_enabled()

    # (c) V3：root 变成 /data/docs，旧根的 202 作废并提示
    api.uninject("GET", "/api/selection", DESKTOP_SEL)
    pg.reload()
    _submitted_untick_todo(api, t)
    api.inject("GET", "/api/selection", DESKTOP_SEL, 200, {**normal, "selection": {**normal["selection"], "units": []}})
    plan = next(e for e in fixture("live_ls__include_mode")["response"]["body"]["entries"] if e["name"] == "plan")
    plan.update(check="none", sync_state="none")
    plan.pop("stats", None)
    api.inject("GET", "/api/live/ls", ROOT, 200, {"path": "", "entries": [plan], "next_cursor": None, "total": 1,
                                                  "too_many": False, "history_complete": True})
    moved = {"desktop": {"roots": ["/data/docs"], "state": "failed", "reason": "PVE 上保存的勾选在这台电脑上用不了，请重新勾选后保存",
                         "selection": {"items": 0, "pending_items": 0}}}
    overview_says(api, overview_with(moved))
    poll(t, api)
    pg.wait_for_selector("#toast >> text=这台电脑的根目录变了，之前提交的勾选不再等待确认，页面按 PVE 上现在的勾选显示")
    t.scope_row("plan").wait_for()
    assert "已提交" not in t.text(".savebar") and pg.locator(".savebar.dirty").count() == 0

    # (d) T5：PVE 整理后的勾选收到 202 以服务端整理版为准等待
    api.uninject("GET", "/api/selection", DESKTOP_SEL)
    api.uninject("GET", "/api/live/ls", ROOT)
    overview_says(api, None)
    pg.reload()
    t.go_scope()
    dry = fixture("selection_post__dry_run_restore")["request"]["body"]
    tidy = copy.deepcopy(dry["selection"])
    for u in tidy["units"]:
        if u["path"] == "/data/restore":
            u["exclude"] = ["tmp/"]
    dry2 = {**dry, "selection": tidy}
    grows = {"widened": widened_over("selection_get__normal", tidy), "widens": True, "narrowed": narrowed_over("selection_get__normal", tidy)}
    for b in (dry, dry2):
        api.inject("POST", "/api/selection", b, 200, {"revision": None, "notices": [], "selection": tidy, **grows})
    status, pend = pending_save()
    api.inject("POST", "/api/selection", {k: v for k, v in dry2.items() if k != "dry_run"}, status, pend)
    t.scope_row("restore").locator("input").check()
    pg.locator('[data-key="foot:save"]').click()
    pg.locator('[data-key="dlg:save"]').click()
    pg.wait_for_selector(".savebar >> text=已提交，正在等待 PVE 确认")


# ---------------------------------------------------------------------------
# 5. 轮询自动结算（saved/refused/unknown）+ 读勾选期间迟到 refused 不破草稿 + 慢查询不阻塞
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("became", ("saved", "refused", "unknown"))
def test_what_became_of_a_pending_save_without_click(fake: Any, ui: Any, became: str) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    after = _submitted_untick_todo(api, t)
    asks = {"id": pending_save()[1]["request_id"]}
    until(lambda: api.answered("GET", "/api/selection/result") == [asks], "initial result polled")

    if became == "saved":
        api.inject("GET", "/api/selection", DESKTOP_SEL, 200, after)
        _notes_without_todo(api)
    result_is(api, became)
    poll(t, api)
    if became == "saved":
        pg.wait_for_selector("#toast >> text=已保存")
        pg.wait_for_selector(".savebar:not(.dirty) >> text=已选")
        assert not t.scope_row("todo.md").locator("input").is_checked()
    else:
        pg.wait_for_selector(".savebar.dirty >> text=还没保存")
        assert not t.scope_row("todo.md").locator("input").is_checked()
    n = len(api.asked("GET", "/api/selection/result"))
    _handled(t, api)
    assert len(api.asked("GET", "/api/selection/result")) == n, "settled: stop asking"


def test_result_races_during_read_and_slow_poll(fake: Any, ui: Any) -> None:
    """原 test_a_refusal_that_comes_back_while_the_selection_is_read_keeps_the_draft + test_a_question_still_unanswered_does_not_hold_up_the_next_one。"""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    _submitted_untick_todo(api, t)
    asks = {"id": pending_save()[1]["request_id"]}
    until(lambda: api.answered("GET", "/api/selection/result") == [asks], "initial poll")

    # 读勾选期间迟到 refused 不破坏草稿
    result_is(api, "refused")
    late = api.hold("GET", "/api/selection/result", asks, once=True)
    poll(t, api)
    until(lambda: len(api.asked("GET", "/api/selection/result")) == 2, "result held")
    read = api.hold("GET", "/api/selection", DESKTOP_SEL, once=True)
    pg.locator('[data-key="foot:recheck"]').click()
    until(lambda: len(api.asked("GET", "/api/selection")) == 2, "selection read held")
    late.set()
    until(lambda: len(api.answered("GET", "/api/selection/result")) == 2, "late refusal delivered during read")
    _handled(t, api)
    assert len(api.asked("GET", "/api/selection/result")) == 2, "not asked during selection read"
    read.set()
    pg.wait_for_selector(".savebar.dirty >> text=还没保存")
    assert not t.scope_row("todo.md").locator("input").is_checked()

    # 慢 result 查询不阻塞下一次轮询，且慢回答迟到后不重复报错
    result_is(api, "pending")
    pg.reload()
    _submitted_untick_todo(api, t)
    n0 = len(api.answered("GET", "/api/selection/result"))
    slow = api.hold("GET", "/api/selection/result", asks, once=True)
    poll(t, api)
    until(lambda: len(api.asked("GET", "/api/selection/result")) == n0 + 1, "slow poll sent")
    result_is(api, "refused")
    poll(t, api)
    pg.wait_for_selector(".savebar.dirty >> text=还没保存")
    slow.set()
    _handled(t, api)
    assert not t.scope_row("todo.md").locator("input").is_checked() and pg.locator(".dlg").count() == 0


# ---------------------------------------------------------------------------
# 6. 总览轮询（跟随、保草稿、N16 首次读前已见新版、U3② 旧总览被 OrderedGate 丢弃）
# ---------------------------------------------------------------------------

def test_overview_poll_follows_warns_first_read_and_older_dropped(fake: Any, ui: Any) -> None:
    api = fake()
    # N16：首次读勾选返回 rev 8，但总览已是 rev 9 → 立刻自动再读 rev 9
    overview_says(api, overview_with(REV9))
    first = api.hold("GET", "/api/selection", DESKTOP_SEL, once=True)
    t = ui(api.base)
    pg = t.pg
    until(lambda: len(api.asked("GET", "/api/selection")) == 1, "first selection read held")
    second = api.hold("GET", "/api/selection", DESKTOP_SEL, once=True)
    first.set()
    until(lambda: len(api.asked("GET", "/api/selection")) == 2, "follow-up read triggered right away")
    api.inject("GET", "/api/selection", DESKTOP_SEL, 200, _pve_saved_untick_todo())
    _notes_without_todo(api)
    second.set()
    pg.wait_for_selector("#toast >> text=PVE 上的勾选已更新，页面已经重新读取")

    # 有本地草稿时总览出现 rev 10：不覆盖草稿，出提示条
    t.go_scope()
    t.scope_row("docs").locator("input").uncheck()
    overview_says(api, overview_with({"desktop": {"selection": {"revision": 10}}}))
    poll(t, api)
    pg.wait_for_selector(".treebox .banner >> text=PVE 上的勾选已更新")
    assert not t.scope_row("docs").locator("input").is_checked()

    # U3②：两个并发的 overview 中，较旧的迟到回报 no_root，被 OrderedGate 丢弃，不重置页面、不丢草稿
    ov_gate = api.hold("GET", "/api/overview", {}, once=True)
    poll(t, api)  # 第 1 个（较旧）挂起
    # 通过点「立即备份」触发第 2 个（较新）非静默 loadOverview，并先收到回答
    n_ov = len(api.asked("GET", "/api/overview"))
    with pg.expect_response(lambda r: "/api/overview" in r.url):
        pg.locator('[data-key="top:backup"]').click()
    until(lambda: len(api.asked("GET", "/api/overview")) >= n_ov + 1, "newer overview answered")
    # 现在让较旧的第 1 个带着 no_root 迟到返回：必须被 OrderedGate 丢弃
    overview_says(api, overview_with({"desktop": no_root()}))
    with pg.expect_request_finished(lambda r: "/api/overview" in r.url):
        ov_gate.set()
    _handled(t, api, {"desktop": {"selection": {"revision": 10}}})
    assert "没有可浏览的目录" not in t.text(".treebox")
    assert not t.scope_row("docs").locator("input").is_checked()


# ---------------------------------------------------------------------------
# 7. 带戳列表缓存（原 V1 跨页签换版、V2 旧列表迟到丢弃、applied_revision 推进自动重读）
# ---------------------------------------------------------------------------

def test_stamped_listings_v1_v2_and_applied_revision(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()
    t.go_scope()
    t.scope_row("docs").wait_for()
    assert t.scope_row("docs").locator("input").is_checked()

    # V1：切到「浏览」页期间总览推到 rev 9（取消 docs）→ 切回「备份范围」绝不显示旧 rev 8 缓存
    t.go_browse()
    api.inject("GET", "/api/selection", DESKTOP_SEL, 200, _pve_saved_without_docs())
    _root_without_docs(api)
    overview_says(api, overview_with(REV9))
    poll(t, api)
    pg.wait_for_selector("#toast >> text=PVE 上的勾选已更新，页面已经重新读取")

    root_gate = api.hold("GET", "/api/live/ls", ROOT, once=True)
    n_root = api.asked("GET", "/api/live/ls").count(ROOT)
    t.go_scope()
    until(lambda: api.asked("GET", "/api/live/ls").count(ROOT) == n_root + 1, "root re-read under rev 9")
    assert t.scope_row("docs").count() == 0, "rev 8 cached listing must not be shown"
    root_gate.set()
    t.scope_row("docs").locator(".tag").wait_for()
    assert not t.scope_row("docs").locator("input").is_checked()

    # V2：notes 在 rev 9 下挂起旧列表，期间推到 rev 10 并读完新版；旧列表迟到回来被丢弃
    pg.locator('[data-key="sdir:/data/notes"]').click()
    t.scope_row("todo.md").wait_for()
    old_notes_gate = api.hold("GET", "/api/live/ls", NOTES, once=True)
    n_notes = api.asked("GET", "/api/live/ls").count(NOTES)
    pg.locator('[data-key="sdir:/data/notes"]').click()
    until(lambda: api.asked("GET", "/api/live/ls").count(NOTES) == n_notes + 1, "old notes ls held")

    api.inject("GET", "/api/selection", DESKTOP_SEL, 200, _pve_saved_untick_todo(10))
    _notes_without_todo(api)
    overview_says(api, overview_with({"desktop": {"selection": {"revision": 10, "applied_revision": 9, "pending_revision": 10}}}))
    poll(t, api)
    t.scope_row("todo.md").locator(".tag").wait_for()
    api.inject("GET", "/api/live/ls", NOTES, 200, fixture("live_ls__include_mode")["response"]["body"])
    old_notes_gate.set()
    _handled(t, api, {"desktop": {"selection": {"revision": 10, "applied_revision": 9, "pending_revision": 10}}})
    assert not t.scope_row("todo.md").locator("input").is_checked() and t.scope_row("todo.md").locator(".tag").count() == 1

    # applied_revision 推进到 10：自动重读当前目录，刷新标注
    _notes_without_todo(api)
    n_before = api.asked("GET", "/api/live/ls").count(NOTES)
    overview_says(api, overview_with({"desktop": {"selection": {"revision": 10, "applied_revision": 10, "pending_revision": None}}}))
    poll(t, api)
    until(lambda: api.asked("GET", "/api/live/ls").count(NOTES) == n_before + 1, "re-read on applied_revision change")


# ---------------------------------------------------------------------------
# 8. U4：根目录变化发生在 dry run held / dialog open / real save sent 三个时机 + 电脑消失
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("when", ("dry run held", "dialog open", "real save sent"))
def test_a_save_is_dropped_when_the_root_changes(fake: Any, ui: Any, when: str) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.browse_row("projects").wait_for()
    t.go_scope()
    t.scope_row("restore").wait_for()

    dry, saved = (fixture(f"selection_post__{k}_restore")["request"]["body"] for k in ("dry_run", "saved"))
    held = {"dry run held": dry, "real save sent": saved}.get(when)
    gate = api.hold("POST", "/api/selection", held, once=True) if held else None

    t.scope_row("restore").locator("input").check()
    pg.locator('[data-key="foot:save"]').click()
    if when != "dry run held":
        pg.locator(".dlg", has_text="保存 1 处改动").wait_for()
    if when == "real save sent":
        pg.locator('[data-key="dlg:save"]').click()
    if held:
        until(lambda: held in api.selection_posts(), "held selection post sent")

    overview_says(api, overview_with({"desktop": no_root()}))
    poll(t, api)
    pg.wait_for_selector(".treebox >> text=没有可浏览的目录")
    assert pg.locator(".dlg").count() == 0 and pg.locator(".treebox input[type=checkbox]").count() == 0
    if when == "real save sent":
        assert "未保存" not in t.text("#toast")
    else:
        pg.wait_for_selector("#toast .bad >> text=未保存：PVE 上这台电脑的根目录变了，页面已经重新读取")

    if gate:
        with pg.expect_request_finished(lambda r: "/api/selection" in r.url and r.method == "POST"):
            gate.set()
    if when == "real save sent":
        pg.wait_for_selector("#toast >> text=已保存，下一次成功备份时生效")
    assert pg.locator(".dlg").count() == 0

    # 根目录恢复后可正常重新保存
    overview_says(api, None)
    poll(t, api)
    t.scope_row("restore").wait_for()
    assert pg.locator(".savebar.dirty").count() == 0

    # 仅在一个分支顺带测电脑消失自动切到剩余电脑
    if when == "dialog open":
        t.select_pc("studio")
        t.scope_row("Desktop.txt").wait_for()
        body = copy.deepcopy(fixture("overview__mixed")["response"]["body"])
        body["computers"] = [c for c in body["computers"] if c["name"] != "studio"]
        overview_says(api, body)
        poll(t, api)
        pg.wait_for_selector("#toast .bad >> text=PVE 上已经没有 studio 这台电脑")
        assert t.text(".pcbtn") == "desktop"
