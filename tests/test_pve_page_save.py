"""Selecting and saving on the v2 vault page in a real headless browser: live browsing with ticks, the change list
before saving, offline unticks, refused saves and PVE's own version of the selection; answers that come back late,
reading the selection while the page stays open (review st3rr U1–U4), and listings stamped with the root and the
revision they were read under (review st3rrr V1–V3, N14, N16).

Split from tests/test_pve_page.py so that the gate can run the two files side by side.  The fake API, the browser,
the tab helper and the fixtures are that file's: where the data comes from and how every request and answer is
checked is in its module docstring.  Screenshots go to the same place.
"""
from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from conftest import PROJECT_ROOT
from test_pve_page import (DESKTOP, LAPTOP_LATEST, LATEST, PHONE, FakeApi, Ui, _handled, fixture, narrowed_over,
                          no_root, overview_says, overview_with, poll, until, widened_over)
from test_pve_page import browser, fake, ui  # noqa: F401  (fixtures)
from test_vault_web import chain  # noqa: F401  (fixture: the real page service behind the fake API)


# ---------------------------------------------------------------------------
# Live browse, tick, save (desktop)
# ---------------------------------------------------------------------------

def test_live_browse_sizes_and_save(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    # Wide screen: the first computer opens by itself, on its live files.
    pg.wait_for_selector(".rows .trow")
    assert pg.locator(".pcrow.on .nm").inner_text() == "desktop"
    assert pg.locator(".when select").input_value() == "live" and "现在 · 电脑上的实时文件" in t.text(".when select")
    side = t.text(".side")
    assert "电脑 · 5 台" in side and "desktop 上可浏览的目录" in side
    assert "在线 · 上次 今天 11:20 · 已选 7.8 GB" in side
    assert "离线（最后在线 今天 09:12）" in side and "保险库空间已用 88%，接近上限" in side, "laptop"
    assert "未勾选" in t.text(".pcrow >> nth=4"), "spare has nothing selected"

    # Sizes (decision #15): ticked folders show last round's size; unticked show 「—」.
    docs, notes, projects, restore = t.row("docs"), t.row("notes"), t.row("projects"), t.row("restore")
    assert docs.locator(".sz").inner_text() == "约 1.1 GB · 3,120 个文件"
    assert docs.locator(".sz").get_attribute("title") == "上一轮备份（11:20）时统计"
    assert notes.locator(".sz").inner_text() == "已选部分 约 51.2 KB"
    assert projects.locator(".sz").inner_text() == "已选部分 约 6.7 GB"
    assert restore.locator(".sz").inner_text() == "—" and restore.locator(".sz").get_attribute("title") == "没有勾选"
    assert docs.locator("input[type=checkbox]").is_checked()
    assert pg.evaluate("() => [...document.querySelectorAll('.rows .trow')].filter(r => r.querySelector('input:indeterminate')).length") == 2
    readme = t.row("README.md")
    assert readme.locator("input").count() == 0 and "根目录下的文件不能单独勾选，请勾选所在的文件夹" in readme.inner_text()
    assert t.row("secret-vault").locator("small").inner_text() == "没有读取权限"
    assert t.row("latest").locator(".sz").inner_text() == "链接" and "链接 → projects/app" in t.row("latest").inner_text()
    foot = t.text(".foot")
    assert "已选 3 项 · 约 7.8 GB · 212,440 个文件（上一轮统计） + 1 项待统计" in foot
    assert "保险库已用 39 GB / 50 GB（78%）" in foot and "上次成功备份 今天 11:20 · 勾选在下一次成功备份时生效" in foot
    assert "计算大小" not in pg.content() and "统计中" not in pg.content()
    # Revision 8 is saved but not applied yet: said once, in the footer (no banner above the files)
    assert pg.locator(".notes .banner").count() == 0, t.text(".notes")
    t.no_overflow("desktop live root")
    assert t.unnamed_buttons() == [] and t.duplicate_keys() == []
    t.shot("desktop-live-root")

    # Inside a folder that is a unit: own exclusions can be ticked again; rules cannot; subfolders show 「—」.
    projects.locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=package.json")
    old = t.row("old")
    assert "已停止同步，保留最后版本" in old.inner_text() and not old.locator("input").is_checked()
    assert t.row("app").locator(".sz").inner_text() == "—"
    assert t.row("node_modules").locator("input").count() == 0 and "自动排除 · node_modules/" in t.row("node_modules").inner_text()
    assert "自动排除 · .gitignore 规则 dist/" in t.row("dist").inner_text()
    assert "敏感文件：只显示信息，不预览内容" in t.row(".env").inner_text()
    assert [b.inner_text() for b in pg.locator(".crumbs button").all()] == ["/data", "projects"]
    assert t.tree("projects").get_attribute("class").split().count("cur") == 1
    assert t.duplicate_keys() == [], "the tree, the list and the pane each have their own focus keys"

    # Tick「old」again, save: dry run first, its notices in a confirmation, then the real save — the fixture pair.
    old.locator("input").check()
    assert "未保存：新增 1 项" in t.text(".foot.dirty") and "已停止同步" not in old.inner_text()
    t.shot("desktop-unsaved")
    pg.locator(".foot .btn.pri").click()
    dlg = pg.locator(".dlg")
    dlg.wait_for()
    seen = dlg.inner_text()
    assert "保存 1 处改动" in seen and "恢复同步" in seen and "/data/projects/old" in seen
    assert "重新勾选 /data/projects/old 会恢复整个文件夹" in seen and "保存后，下一次成功备份时生效。" in seen
    t.no_overflow("save confirmation")
    t.shot("desktop-save-confirm")
    dlg.locator("footer .btn.pri").click()
    pg.wait_for_selector("#toast >> text=已保存，下一次成功备份时生效")
    assert "PVE 整理后" not in t.text("#toast"), "the saved selection is the one sent"
    assert api.selection_posts() == [fixture("selection_post__dry_run")["request"]["body"], fixture("selection_post__saved")["request"]["body"]]
    pg.wait_for_selector(".foot:not(.dirty)")

    # The fixtures do not change after a save: start again from revision 8.
    pg.reload()
    pg.wait_for_selector(".rows .trow >> text=notes")
    # Include mode: build/ is ticked over .gitignore; other.txt can be ticked; untick shows the computer's retention rule.
    t.tree("notes").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=other.txt")
    # Sizes inside an include unit (decision #23): the unit has its total and a single file its size; the folders it
    # includes (no stats in live_ls__include_mode) show 「—」 in the list and in the details pane, and nothing
    # promises a later count.
    pane_size = pg.locator(".pv .meta").locator("xpath=span[.='大小']/following-sibling::b[1]")
    assert pane_size.inner_text() == "已选部分 约 51.2 KB", "notes is a unit: its total"
    no_total = "不单独统计：第一期只统计备份单元的总量"
    for name in ("plan", "build"):
        sz = t.row(name).locator(".sz")
        assert (sz.inner_text(), sz.get_attribute("title")) == ("—", no_total), name
    assert t.row("todo.md").locator(".sz").inner_text() == "812 B"
    assert "下一轮统计" not in pg.content()
    t.row("plan").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=q1.md")
    assert (pane_size.inner_text(), pane_size.get_attribute("title")) == ("—", no_total)
    assert "下一轮统计" not in pg.content()
    pg.locator(".crumbs button", has_text="notes").click()
    pg.wait_for_selector(".rows .trow >> text=other.txt")
    t.row("todo.md").locator(".nmb").click()
    pg.wait_for_selector(".pv pre")
    assert pane_size.inner_text() == "812 B"
    assert "已勾选（会盖过 .gitignore 规则 build/）" in t.row("build").inner_text()
    assert t.row("sub.log").locator("input").count() == 0
    t.row("other.txt").locator("input").check()
    t.row("todo.md").locator("input").uncheck()
    foot = t.text(".foot.dirty")
    assert "未保存：新增 1 项，取消 1 项" in foot and "取消勾选只表示以后不再同步" in foot and "保留到 30 天" in foot
    pg.locator(".foot .btn", has_text="撤销").click()
    assert pg.locator(".foot.dirty").count() == 0 and t.row("todo.md").locator("input").is_checked()

    # Keyboard (N3): Space ticks, Enter saves; inside the confirmation Tab cycles, Escape gives focus back to 保存勾选.
    t.row("archive").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=2018.md")
    t.row("2018.md").locator("input").focus()
    pg.keyboard.press("Space")
    assert "未保存：新增 1 项" in t.text(".foot.dirty")
    pg.locator(".foot .btn.pri").focus()
    pg.keyboard.press("Enter")
    pg.locator(".dlg").wait_for()
    assert "勾选里面的一项时，会加入整个 /data/notes/archive" in t.text(".dlg")
    order = []
    for _ in range(7):
        pg.keyboard.press("Tab")
        f = t.focused()
        assert f["inDialog"], ("Tab left the dialog", f)
        order.append(f["text"])
    assert order[:3] == order[3:6] and len(set(order[:3])) == 3, order
    pg.keyboard.press("Shift+Tab")
    assert t.focused()["inDialog"]
    pg.keyboard.press("Escape")
    assert pg.locator(".dlg").count() == 0
    f = t.focused()
    assert f["key"] == "foot:save" and f["text"] == "保存勾选", f

    # The selection being confirmed is frozen (B7): a tick sent while the dialog is open changes nothing,
    # and what is saved is exactly what was tried.
    pg.keyboard.press("Enter")
    pg.locator(".dlg").wait_for()
    pg.evaluate("() => document.querySelector('.tree .tr input[aria-label^=\"勾选 docs\"]').click()")
    assert "未保存：新增 1 项" in t.text(".foot.dirty") and "取消" not in t.text(".foot.dirty .dirtytxt")
    pg.locator(".dlg footer .btn.pri").click()
    pg.wait_for_selector("#toast >> text=已保存")
    assert api.selection_posts()[-2:] == [fixture("selection_post__dry_run_adds_whole")["request"]["body"],
                                          fixture("selection_post__saved_adds_whole")["request"]["body"]]

    # Untick every unit: the last one cannot go (「至少保留一项」).
    t.tree("/data").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=docs")
    t.row("docs").locator("input").uncheck()
    notes_box = t.row("notes").locator("input")
    notes_box.click()  # partial → all while online
    notes_box.uncheck()
    projects_box = t.row("projects").locator("input")
    projects_box.click()  # partial → all
    assert projects_box.is_disabled() and t.row("projects").locator("label.cbx").get_attribute("title") == "至少保留一项"




def test_draft_is_the_real_change(fake: Any, ui: Any) -> None:
    """B7: re-ticking a file inside an excluded folder brings back the whole folder; unticking the file again leaves
    the rest of the folder in.  The page must still see an unsaved change (the review's counterexample)."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=projects")
    t.row("projects").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=old")
    t.row("old").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=notes.txt")
    t.row("notes.txt").locator("input").check()
    assert t.row("v1.zip").locator("input").is_checked(), "ticking one file brings back the whole old/"
    t.row("notes.txt").locator("input").uncheck()
    assert t.row("v1.zip").locator("input").is_checked() and not t.row("notes.txt").locator("input").is_checked()
    assert pg.locator(".foot.dirty").count() == 1, "old/ is back except notes.txt: that is a change"
    assert "未保存：新增 1 项" in t.text(".foot.dirty")
    pg.locator(".foot .btn", has_text="撤销").click()
    assert pg.locator(".foot.dirty").count() == 0 and not t.row("v1.zip").locator("input").is_checked()
    # Decision #18: unticking .env is allowed and really excludes it; the page shows exactly that.
    t.tree("projects").locator(".nmb").click()
    env = t.row(".env").locator("input")
    assert env.is_enabled() and env.is_checked()
    env.uncheck()
    assert not env.is_checked() and "未保存：取消 1 项" in t.text(".foot.dirty")
    pg.locator(".foot .btn", has_text="撤销").click()




def test_switching_computers_asks_before_dropping_changes(fake: Any, ui: Any) -> None:
    """B7: unsaved changes are not dropped silently when another computer is picked."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=restore")
    t.row("restore").locator("input").check()
    pg.locator(".pcrow", has_text="studio").click()
    dlg = pg.locator(".dlg")
    dlg.wait_for()
    assert "desktop 上有 1 处勾选改动还没保存。切换到 studio 会丢掉这些改动。" in dlg.inner_text()
    t.no_overflow("switch guard")
    t.shot("desktop-switch-guard")
    dlg.locator("footer .btn", has_text="返回").click()
    assert pg.locator(".pcrow.on .nm").inner_text() == "desktop" and pg.locator(".foot.dirty").count() == 1
    pg.locator(".pcrow", has_text="studio").click()
    pg.locator(".dlg footer .btn", has_text="丢掉改动").click()
    pg.wait_for_selector(".rows .trow >> text=work")
    assert pg.locator(".pcrow.on .nm").inner_text() == "studio" and pg.locator(".foot.dirty").count() == 0

    # studio: ticking work absorbs the units below it; the confirmation names them (notice objects).
    t.row("work").locator("input").click()  # partial → all
    assert "未保存：新增 1 项" in t.text(".foot.dirty")
    pg.locator(".foot .btn.pri").click()
    dlg.wait_for()
    seen = dlg.inner_text()
    assert "全部勾选" in seen and "/data/work" in seen
    assert "勾选 /data/work 会备份它下面的全部内容，/data/work/site 里之前取消的项会恢复。" in seen
    dlg.locator("footer .btn.pri").click()
    pg.wait_for_selector("#toast >> text=已保存")
    assert api.selection_posts() == [fixture("selection_post__dry_run_absorbs")["request"]["body"],
                                     fixture("selection_post__saved_absorbs")["request"]["body"]]



# ---------------------------------------------------------------------------
# Offline: untick only (B8)
# ---------------------------------------------------------------------------

def test_offline_computer_unticks_a_partial_item_and_saves(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=docs")
    pg.locator(".pcrow", has_text="laptop").click()
    pg.wait_for_selector(".notes >> text=电脑离线")
    pg.wait_for_selector(".rows .trow >> text=music")
    assert pg.locator(".when option[value=live]").is_disabled() and pg.locator(".when select").input_value() == LAPTOP_LATEST
    foot = pg.locator(".foot")
    assert foot.locator(".btn", has_text="找回这个文件夹").count() == 1 and foot.locator(".btn", has_text="立即备份").count() == 0, \
        "offline: no 「立即备份」 (PVE would refuse it)"
    music = t.row("music").locator("input")
    assert music.evaluate("el => el.indeterminate") and music.is_enabled()
    assert t.row("music").locator("label.cbx").get_attribute("title") == "部分勾选，点一下取消整项"
    music.click()  # offline: a partial item is unticked as a whole, never ticked
    assert not music.is_checked() and not music.evaluate("el => el.indeterminate")
    assert "最后在线 今天 09:12" in t.text(".notes") and "可以取消已勾选的内容，新增勾选要等电脑上线" in t.text(".notes")
    assert "未保存：取消 1 项" in t.text(".foot.dirty") and "保留到 30 天" in t.text(".foot.dirty"), "laptop's own retention (keep)"
    t.no_overflow("offline partial")
    t.shot("desktop-offline-history")
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector("#toast >> text=已保存")
    assert api.selection_posts() == [fixture("selection_post__dry_run_laptop")["request"]["body"],
                                     fixture("selection_post__saved_laptop")["request"]["body"]]
    # Unticked items cannot be ticked while offline; the last unit cannot go.
    assert t.row("music").locator("input").is_disabled()
    assert t.row("music").locator("label.cbx").get_attribute("title") == "电脑离线，暂时只能取消勾选"
    t.row("documents").locator("input").uncheck()
    assert t.row("code").locator("input").is_disabled() and t.row("code").locator("label.cbx").get_attribute("title") == "至少保留一项"




def test_online_additions_are_not_saved_after_going_offline(fake: Any, ui: Any) -> None:
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=restore")
    t.row("restore").locator("input").check()  # added while online
    assert "未保存：新增 1 项" in t.text(".foot.dirty")
    api.use("live_ls__error_offline")
    t.tree("projects").locator(".chev").click()  # expanding projects finds the computer offline
    pg.wait_for_selector("#toast >> text=电脑离线，已切到最近的时间点")
    pg.wait_for_selector(".rows .trow >> text=oldstuff")
    assert pg.locator(".when select").input_value() == LATEST and "离线" in t.text(".pcrow.on .chip")
    assert "未保存：新增 1 项" in t.text(".foot.dirty"), "the draft is kept"
    pg.locator(".foot .btn.pri").click()
    dlg = pg.locator(".dlg")
    dlg.wait_for()
    assert "电脑离线，这次改动暂时不能保存" in dlg.inner_text() and "/data/restore" in dlg.inner_text()
    assert api.selection_posts() == [fixture("selection_post__dry_run_restore")["request"]["body"]], \
        "the dry run only (it says widens=true): no real save while the computer is offline"
    dlg.locator("footer .btn", has_text="撤销全部改动").click()
    assert pg.locator(".foot.dirty").count() == 0
    # History rows of ticked folders can still be unticked offline (package.json is inside the projects unit).
    t.row("projects").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=package.json")
    t.row("package.json").locator("input").uncheck()
    assert "未保存：取消 1 项" in t.text(".foot.dirty")




def _go_offline_at_data(api: FakeApi, t: Ui) -> None:
    """Back to /data with only projects unfolded (the history fixtures cover those), then the computer is found offline."""
    pg = t.pg
    t.tree("/data").locator(".nmb").click()
    t.tree("notes").locator(".chev").click()  # fold notes: no history fixture for /data/notes
    api.use("live_ls__error_offline", "overview__desktop_offline")
    t.tree("projects").locator(".chev").click()  # unfolding projects finds the computer offline
    pg.wait_for_selector("#toast >> text=电脑离线，已切到最近的时间点")
    pg.wait_for_selector(".rows .trow >> text=oldstuff")




def test_offline_draft_that_widens_is_not_saved(fake: Any, ui: Any) -> None:
    """R1 (decision #20), the reviewer's counterexample (a): notes (include mode) is ticked as a whole folder, then
    todo.md is unticked.  The change list alone shows only 「不再同步 todo.md」, but other.txt and the rest of notes are
    now backed up: the dry run says widens=true.  Offline that is not saved, and the list says where the range grows.
    Only unticking todo.md (widens=false) is saved offline; online the widening change is shown and saved."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    narrow = [fixture(f"selection_post__{k}_notes_uncheck_todo")["request"]["body"] for k in ("dry_run", "saved")]
    wide = [fixture(f"selection_post__{k}_notes_whole_but_todo")["request"]["body"] for k in ("dry_run", "saved")]

    def open_notes() -> None:
        pg.wait_for_selector(".rows .trow >> text=notes")
        t.row("notes").locator(".nmb").click()
        pg.wait_for_selector(".rows .trow >> text=todo.md")

    def whole_but_todo() -> None:
        pg.wait_for_selector(".rows .trow >> text=notes")
        t.row("notes").locator("input").click()  # partial (include mode) → the whole folder
        open_notes()
        assert t.row("other.txt").locator("input").is_checked(), "the whole of notes: other.txt is in now"
        t.row("todo.md").locator("input").uncheck()
        assert "未保存：取消 1 项" in t.text(".foot.dirty"), "the list alone looks like an untick only"

    # Unticking only todo.md while offline: widens=false, saved.
    open_notes()
    t.row("todo.md").locator("input").uncheck()
    _go_offline_at_data(api, t)
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector("#toast >> text=已保存")
    assert api.selection_posts() == narrow

    # The widening draft while offline: the dry run goes out, nothing is saved, the list names notes.
    api.use()
    pg.reload()
    whole_but_todo()
    _go_offline_at_data(api, t)
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector(".dlg >> text=电脑离线，这次改动暂时不能保存")
    seen = t.text(".dlg")
    assert "备份范围有扩大" in seen and "/data/notes" in seen, seen
    t.no_overflow("offline widening refused")
    t.shot("desktop-offline-widens")
    assert api.selection_posts() == narrow + wide[:1], "the dry run only"
    pg.locator(".dlg footer .btn", has_text="返回").click()
    assert pg.locator(".foot.dirty").count() == 1, "the draft is kept"

    # Online the same change is shown for what it is before it is saved.
    api.use()
    pg.reload()
    whole_but_todo()
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector(".dlg >> text=保存 2 处改动")
    rows = [r.inner_text() for r in pg.locator(".dlg .chg li").all()]
    assert rows == ["备份范围有扩大\n/data/notes", "不再同步\n/data/notes/todo.md"], rows
    pg.locator(".dlg footer .btn.pri").click()
    pg.wait_for_selector("#toast >> text=已保存")
    assert api.selection_posts() == narrow + wide[:1] + wide




def test_every_place_the_backup_grows_is_listed(fake: Any, ui: Any) -> None:
    """S2 (review batch 2), the reviewer's ex-save.js: notes becomes the whole folder (todo.md unticked) and restore is
    ticked.  The draft already has an addition (restore), but notes grows too: PVE's widened names both places and
    the page lists every one of them (restore once, as its own addition row).  Online that is confirmed before saving;
    offline it is refused and the refusal names both.  Fixtures selection_post__{dry_run,saved}_two_widen."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    dry, saved = (fixture(f"selection_post__{k}_two_widen")["request"]["body"] for k in ("dry_run", "saved"))
    assert fixture("selection_post__dry_run_two_widen")["response"]["body"]["widened"] == ["/data/notes", "/data/restore"]

    def draft() -> None:
        pg.wait_for_selector(".rows .trow >> text=notes")
        t.row("notes").locator("input").click()  # partial (include mode) → the whole folder
        t.row("notes").locator(".nmb").click()
        pg.wait_for_selector(".rows .trow >> text=todo.md")
        t.row("todo.md").locator("input").uncheck()
        t.tree("/data").locator(".nmb").click()
        pg.wait_for_selector(".rows .trow >> text=restore")
        t.row("restore").locator("input").check()
        assert "未保存：新增 1 项，取消 1 项" in t.text(".foot.dirty")

    # Offline: refused after the dry run, naming both places.
    draft()
    _go_offline_at_data(api, t)
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector(".dlg >> text=电脑离线，这次改动暂时不能保存")
    rows = [r.inner_text() for r in pg.locator(".dlg .chg li").all()]
    assert rows == ["备份范围有扩大\n/data/notes", "不再同步\n/data/notes/todo.md", "新增\n/data/restore"], rows
    assert api.selection_posts() == [dry], "the dry run only"
    pg.locator(".dlg footer .btn", has_text="返回").click()

    # Online: confirmed first, every change and every place listed, then saved exactly as tried.
    api.use()
    pg.reload()
    draft()
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector(".dlg >> text=保存 3 处改动")
    rows = [r.inner_text() for r in pg.locator(".dlg .chg li").all()]
    assert rows == ["备份范围有扩大\n/data/notes", "不再同步\n/data/notes/todo.md", "新增\n/data/restore"], rows
    t.no_overflow("every widened place listed")
    t.shot("desktop-save-widened")
    pg.locator(".dlg footer .btn.pri").click()
    pg.wait_for_selector("#toast >> text=已保存")
    assert api.selection_posts() == [dry, dry, saved]




def test_going_offline_after_the_dry_run_is_checked_before_saving(fake: Any, ui: Any) -> None:
    """R1 (decision #20, item 2): right before the real save the page reads the overview again.  The dry run went out
    while desktop was online; by the time the user confirms, desktop is offline: an addition is not saved."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=projects")
    t.row("projects").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=old")
    t.row("old").locator("input").check()  # re-tick old/: an addition (the dry run has a notice, so a confirmation)
    pg.locator(".foot .btn.pri").click()
    dlg = pg.locator(".dlg")
    dlg.wait_for()
    overviews = len(api.asked("GET", "/api/overview"))
    api.use("overview__desktop_offline")  # desktop goes offline now
    dlg.locator("footer .btn.pri").click()
    pg.wait_for_selector(".dlg >> text=电脑已经离线，这次改动暂时不能保存")
    assert "/data/projects/old" in t.text(".dlg") and "离线时只能取消勾选" in t.text(".dlg")
    assert "离线（最后在线 今天 11:44）" in t.text(".pcrow.on"), t.text(".pcrow.on")
    assert len(api.asked("GET", "/api/overview")) == overviews + 1, "the overview is read again before the real save"
    assert api.selection_posts() == [fixture("selection_post__dry_run")["request"]["body"]], "the dry run only, no real save"
    pg.locator(".dlg footer .btn", has_text="返回").click()
    assert pg.locator(".foot.dirty").count() == 1, "the draft is kept"




def test_offline_tidied_selection_with_additions_is_not_saved(fake: Any, ui: Any) -> None:
    """R1 (decision #20): offline, the user only unticks; PVE's tidied version of it also brings back code's build/
    (its dry run says widens=true, widened=[/home/alice/code/build]).  Nothing is saved.  Injected answers: only an
    injected answer can differ from the canonical selection the page sends (see
    test_the_server_selection_is_what_is_saved); widened is PVE's own rule applied to the tidied version."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    dry = fixture("selection_post__dry_run_laptop")["request"]["body"]  # laptop: untick music
    tidy = copy.deepcopy(dry["selection"])
    for u in tidy["units"]:
        if u["path"] == "/home/alice/code":
            u["exclude"] = []
    widened, narrowed = widened_over("selection_get__laptop", tidy), narrowed_over("selection_get__laptop", tidy)
    assert widened == ["/home/alice/code/build"] and narrowed == ["/home/alice/music"]
    dry2 = {**dry, "selection": tidy}
    for body in (dry, dry2):
        api.inject("POST", "/api/selection", body, 200, {"revision": None, "notices": [], "selection": tidy,
                                                         "widened": widened, "widens": True, "narrowed": narrowed})
    pg.wait_for_selector(".rows .trow >> text=docs")
    pg.locator(".pcrow", has_text="laptop").click()
    pg.wait_for_selector(".rows .trow >> text=music")
    t.row("music").locator("input").click()  # offline: the partial music is unticked as a whole
    assert "未保存：取消 1 项" in t.text(".foot.dirty")
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector(".dlg >> text=电脑离线，这次改动暂时不能保存")  # PVE's version widens: refused before any confirmation
    places = [r.inner_text() for r in pg.locator(".dlg ul.chg:not(.ops) li").all()]
    ops = [r.inner_text() for r in pg.locator(".dlg ul.chg.ops li").all()]
    assert places == ["备份范围有扩大\n/home/alice/code/build", "不再同步\n/home/alice/music"], places
    assert ops == ["全部勾选\n/home/alice/code"], "the page's own row for the same change: listed apart (N1)"
    assert api.selection_posts() == [dry, dry2], "two dry runs, no real save"



def test_every_place_the_backup_shrinks_is_listed(fake: Any, ui: Any) -> None:
    """S1 (review batch 2): projects is unticked as a whole, then projects/app is ticked on its own.  At the unit
    boundaries the page sees no change (projects is partly ticked before and after), so its own list is empty; PVE's
    narrowed names projects (the rest of it stops) and widened names projects/app (its own unit now).  Both are
    listed before saving.  Fixtures selection_post__{dry_run,saved}_unit_moves_down."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    dry, saved = (fixture(f"selection_post__{k}_unit_moves_down")["request"]["body"] for k in ("dry_run", "saved"))
    answer = fixture("selection_post__dry_run_unit_moves_down")["response"]["body"]
    assert (answer["narrowed"], answer["widened"]) == (["/data/projects"], ["/data/projects/app"])
    pg.wait_for_selector(".rows .trow >> text=projects")
    box = t.row("projects").locator("input")
    box.click()  # partly ticked → the whole folder
    box.click()  # → not ticked: the unit is gone
    assert not box.is_checked()
    t.row("projects").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=app")
    t.row("app").locator("input").check()
    assert "未保存：勾选有调整" in t.text(".foot.dirty"), "the page's own list has nothing to count"
    # Sizes (decision #23, S7): in the draft projects is no longer a unit, so the details pane does not show the total
    # the root listing still carries for it; app, a unit now and not counted yet, waits for the next round.
    pane_size = pg.locator(".pv .meta").locator("xpath=span[.='大小']/following-sibling::b[1]")
    assert (pane_size.inner_text(), pane_size.get_attribute("title")) == ("—", "不单独统计：第一期只统计备份单元的总量")
    assert t.row("app").locator(".sz").inner_text() == "下一轮统计"
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector(".dlg >> text=保存 2 处改动")
    rows = [r.inner_text() for r in pg.locator(".dlg .chg li").all()]
    assert rows == ["不再同步\n/data/projects", "备份范围有扩大\n/data/projects/app"], rows
    pg.locator(".dlg footer .btn.pri").click()
    pg.wait_for_selector("#toast >> text=已保存")
    assert api.selection_posts() == [dry, saved]


def test_operations_are_listed_apart_from_the_places(fake: Any, ui: Any) -> None:
    """N1 (review batch 2r): on studio, README.md in work is ticked; work becomes one include-mode unit taking in api
    and site.  PVE counts one place (work, widened); the page's own row 「新增 README.md」 is the operation that led to it:
    listed apart under the change and not counted.  Fixtures selection_post__{dry_run,saved}_merge."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    dry, saved = (fixture(f"selection_post__{k}_merge")["request"]["body"] for k in ("dry_run", "saved"))
    assert fixture("selection_post__dry_run_merge")["response"]["body"]["widened"] == ["/data/work"]
    pg.wait_for_selector(".rows .trow >> text=docs")
    pg.locator(".pcrow", has_text="studio").click()
    pg.wait_for_selector(".rows .trow >> text=work")
    t.row("work").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=README.md")
    # Sizes (decision #23, S7): api and site are units, with their totals; work is not one yet.
    def sizes() -> dict[str, tuple[str, str | None]]:
        return {n: (t.row(n).locator(".sz").inner_text(), t.row(n).locator(".sz").get_attribute("title")) for n in ("api", "site")}

    pane_size = pg.locator(".pv .meta").locator("xpath=span[.='大小']/following-sibling::b[1]")
    no_total = "不单独统计：第一期只统计备份单元的总量"
    assert sizes() == {"api": ("约 11.4 MB · 900 个文件", "上一轮备份（11:20）时统计"),
                       "site": ("已选部分 约 665 KB", "已选部分：上一轮备份（11:20）时统计，只算已备份的部分")}, sizes()
    assert (pane_size.inner_text(), pane_size.get_attribute("title")) == ("—", no_total)
    t.row("README.md").locator("input").check()
    # After the tick, the draft has work as one include unit taking in api and site: their old totals are not
    # shown any more (the listing still carries them), and work, a unit not counted yet, waits for the next round.
    assert sizes() == {"api": ("—", no_total), "site": ("—", no_total)}, sizes()
    assert (pane_size.inner_text(), pane_size.get_attribute("title")) == ("下一轮统计", "保存后，下一轮备份时统计")
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector(".dlg >> text=保存 1 处改动")
    places = [r.inner_text() for r in pg.locator(".dlg ul.chg:not(.ops) li").all()]
    ops = [r.inner_text() for r in pg.locator(".dlg ul.chg.ops li").all()]
    assert places == ["备份范围有扩大\n/data/work"] and ops == ["新增\n/data/work/README.md"], (places, ops)
    assert "页面上的操作（已经算在上面的变化里，不另计数）" in t.text(".dlg")
    t.no_overflow("operations listed apart")
    t.shot("desktop-save-operations")
    pg.locator(".dlg footer .btn.pri").click()
    pg.wait_for_selector("#toast >> text=已保存")
    assert api.selection_posts() == [dry, saved]
    pg.wait_for_selector(".foot:not(.dirty)")
    assert sizes() == {"api": ("—", no_total), "site": ("—", no_total)}, ("saved: still not units", sizes())


# ---------------------------------------------------------------------------
# Refused saves and PVE's own version of the selection
# ---------------------------------------------------------------------------

def test_save_refused(fake: Any, ui: Any) -> None:
    """Refusals at the dry run or at the real save keep the draft; a conflict offers to reload.  The fixtures answer
    the body the page sends for ticking restore (selection_post__*_restore*), picked with scenes."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=restore")
    dry = fixture("selection_post__dry_run_restore")["request"]["body"]
    saved = fixture("selection_post__saved_restore")["request"]["body"]
    t.row("restore").locator("input").check()
    save = pg.locator(".foot .btn.pri")

    def confirm() -> None:  # restore grows the backup (widened), so a save whose dry run passes asks first
        dlg = pg.locator(".dlg", has_text="保存 1 处改动")
        dlg.wait_for()
        assert "新增\n/data/restore" in dlg.inner_text() and "备份范围有扩大" not in dlg.inner_text(), "listed once"
        dlg.locator("footer .btn.pri").click()

    api.use("selection_post__dry_run_restore_error_host_unavailable")
    save.click()
    pg.wait_for_selector("#toast >> text=未保存：宿主机暂时没有响应")
    pg.wait_for_selector(".foot.dirty .btn.pri:not([disabled])")
    api.use("selection_post__saved_restore_error_host_unavailable")  # the dry run passes, the real save does not
    save.click()
    confirm()
    until(lambda: len(api.selection_posts()) == 3, "the dry run and then the real save")
    pg.wait_for_selector(".foot.dirty .btn.pri:not([disabled])")
    assert pg.locator("#toast div", has_text="未保存：宿主机暂时没有响应").count() == 2
    assert t.row("restore").locator("input").is_checked(), "nothing is lost when a save is refused"

    api.use("selection_post__dry_run_restore_error_conflict")
    save.click()
    pg.wait_for_selector(".dlg >> text=勾选已经在别处改过，请刷新后再保存")
    pg.locator(".dlg .btn", has_text="返回").click()
    assert pg.locator(".foot.dirty").count() == 1, "「返回」 keeps the draft"
    api.use("selection_post__saved_restore_error_conflict")
    save.click()
    confirm()
    pg.wait_for_selector(".dlg >> text=勾选已经在别处改过，请刷新后再保存")
    pg.locator(".dlg .btn", has_text="重新载入勾选").click()
    pg.wait_for_selector(".foot:not(.dirty)")
    assert not t.row("restore").locator("input").is_checked()
    assert api.selection_posts() == [dry, dry, saved, dry, dry, saved]

    # Login expired: back to the login form, nothing of the computer is left on the page.
    api.use("live_ls__error_unauthorized")
    t.tree("/data").locator(".nmb").click()
    pg.wait_for_selector("#login-password")
    assert pg.locator(".shell").count() == 0




def test_refused_dry_runs_keep_the_draft(fake: Any, ui: Any) -> None:
    """PVE refuses some selections at the dry run (canonical_selection: the refused canonical vectors in
    selection_vectors.json, e.g. invalid, nested_unit, root_level_file, last_unit).  The page's clicks never build
    those, and the page does not re-check them; whatever PVE refuses, the page shows PVE's sentence, keeps the draft,
    sends no real save and opens no dialog.  Each answer is PVE's own refusal (selection_post__error_<code>), injected
    for the dry run the page really sends: the real service accepts that body, so no fixture holds the pair.
    selection_too_large (413, a selection or an answer too big to pass) comes the same way at the dry run."""
    vectors = json.loads((PROJECT_ROOT / "tests" / "fixtures" / "selection_vectors.json").read_text(encoding="utf-8"))
    codes = sorted({c["error"] for c in vectors["canonical"] if c["error"]})
    assert codes, "selection_vectors.json has refused canonical vectors"
    codes.append("selection_too_large")
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=restore")
    dry = fixture("selection_post__dry_run_restore")["request"]["body"]
    t.row("restore").locator("input").check()
    save = pg.locator(".foot .btn.pri")
    for n, code in enumerate(codes, 1):
        answer = fixture(f"selection_post__error_{code}")["response"]
        api.inject("POST", "/api/selection", dry, answer["status"], answer["body"])
        save.click()
        pg.wait_for_selector(f"#toast >> text=未保存：{answer['body']['error']['message']}")
        until(lambda: len(api.selection_posts()) == n, f"the dry run refused with {code}")
        pg.wait_for_selector(".foot.dirty .btn.pri:not([disabled])")
        assert "未保存：新增 1 项" in t.text(".foot.dirty"), code
        assert t.row("restore").locator("input").is_checked(), f"{code}: the draft is kept"
        assert pg.locator(".dlg").count() == 0, code
    assert api.selection_posts() == [dry] * len(codes), "a refused dry run is never followed by a real save"


def test_a_real_save_refused_as_too_large_keeps_the_draft(fake: Any, ui: Any) -> None:
    """selection_too_large (413) can also come at the real save, after a dry run that passed.  The page shows PVE's
    sentence and keeps the draft; nothing is saved and no dialog opens.  The dry run is the fixture pair's own (only
    narrowing, so no confirmation); the refusal is PVE's own (selection_post__error_selection_too_large), injected
    for the real save the page really sends: the real service saves that body, so no fixture holds the pair."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    dry, saved = (fixture(f"selection_post__{k}_notes_uncheck_todo")["request"]["body"] for k in ("dry_run", "saved"))
    answer = fixture("selection_post__error_selection_too_large")["response"]
    api.inject("POST", "/api/selection", saved, answer["status"], answer["body"])
    pg.wait_for_selector(".rows .trow >> text=notes")
    t.tree("notes").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=todo.md")
    t.row("todo.md").locator("input").uncheck()
    assert "未保存：取消 1 项" in t.text(".foot.dirty")
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector(f"#toast >> text=未保存：{answer['body']['error']['message']}")
    until(lambda: len(api.selection_posts()) == 2, "the dry run, then the refused real save")
    assert api.selection_posts() == [dry, saved]
    pg.wait_for_selector(".foot.dirty .btn.pri:not([disabled])")
    assert "未保存：取消 1 项" in t.text(".foot.dirty") and not t.row("todo.md").locator("input").is_checked(), "the draft is kept"
    assert pg.locator(".dlg").count() == 0 and "已保存" not in t.text("#toast")


def test_a_save_accepted_but_not_confirmed_is_not_called_unsaved(fake: Any, ui: Any) -> None:
    """N5: PVE took the real save but did not answer in time (202 accepted_pending).  That is not a refusal: the page
    shows PVE's sentence as a notice (not 「未保存」), keeps the draft and marks it submitted, and 「刷新」 asks PVE
    whether it has saved it.  The answers are PVE's own (contract.error_body), injected for the requests the page
    really sends: the real service answers them only when the host is slow, so no fixture holds the pair."""
    from vault_web import contract

    api = fake()
    t = ui(api.base)
    pg = t.pg
    dry, saved = (fixture(f"selection_post__{k}_notes_uncheck_todo")["request"]["body"] for k in ("dry_run", "saved"))
    status, body = contract.error_body("accepted_pending")
    api.inject("POST", "/api/selection", saved, status, body)
    pg.wait_for_selector(".rows .trow >> text=notes")
    t.tree("notes").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=todo.md")
    t.row("todo.md").locator("input").uncheck()
    pg.locator(".foot .btn.pri").click()
    toast = pg.locator("#toast > div", has_text=body["error"]["message"])
    toast.wait_for()
    assert "bad" not in (toast.get_attribute("class") or "") and "未保存" not in t.text("#toast"), "a notice, not a refusal"
    assert api.selection_posts() == [dry, saved]
    pg.wait_for_selector(".foot >> text=已提交，正在等待 PVE 确认")
    foot = t.text(".foot")
    assert "未保存" not in foot and pg.locator(".foot.dirty").count() == 0 and pg.locator(".foot .btn.pri").count() == 0, foot
    assert not t.row("todo.md").locator("input").is_checked() and pg.locator(".dlg").count() == 0, "the draft is kept, as sent"
    t.no_overflow("submitted, not confirmed")
    t.shot("desktop-save-submitted")
    # Changed again it is a new, unsaved draft; back to what was sent, it is the submitted one again.
    t.row("other.txt").locator("input").check()
    assert "未保存：新增 1 项，取消 1 项" in t.text(".foot.dirty")
    t.row("other.txt").locator("input").uncheck()
    pg.wait_for_selector(".foot >> text=已提交，正在等待 PVE 确认")
    # 「刷新」: PVE still has revision 8 (the fixture), so it has not got there yet; the draft stays submitted.
    pg.locator(".foot .btn", has_text="刷新").click()
    pg.wait_for_selector("#toast >> text=PVE 还没有处理完，请稍后再刷新")
    assert "已提交，正在等待 PVE 确认" in t.text(".foot")
    # Later PVE has it (revision 9, what it saved): the page takes PVE's selection and the footer is back to normal.
    after = fixture("selection_get__normal")["response"]["body"]
    after = {**after, "revision": 9, "selection": fixture("selection_post__saved_notes_uncheck_todo")["response"]["body"]["selection"]}
    api.inject("GET", "/api/selection", {"source": "desktop"}, 200, after)
    pg.locator(".foot .btn", has_text="刷新").click()
    pg.wait_for_selector("#toast >> text=已保存")
    pg.wait_for_selector(".foot:not(.dirty) >> text=已选")
    assert "已提交" not in t.text(".foot") and "未保存" not in t.text(".foot")


def _submitted_untick_todo(api: FakeApi, t: Ui) -> dict[str, Any]:
    """desktop: untick notes/todo.md and save; PVE takes it and answers 202 (as in the test above).  Returns the
    answer PVE gives for the selection once it has saved it (revision 9, exactly what was sent)."""
    from vault_web import contract

    pg = t.pg
    status, body = contract.error_body("accepted_pending")
    api.inject("POST", "/api/selection", fixture("selection_post__saved_notes_uncheck_todo")["request"]["body"], status, body)
    pg.wait_for_selector(".rows .trow >> text=notes")
    t.tree("notes").locator(".nmb").click()
    t.row("todo.md").locator("input").uncheck()
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector(".foot >> text=已提交，正在等待 PVE 确认")
    after = fixture("selection_get__normal")["response"]["body"]
    return {**after, "revision": 9, "selection": fixture("selection_post__saved_notes_uncheck_todo")["response"]["body"]["selection"]}


# ---------------------------------------------------------------------------
# Answers that come back late (review st3rr U3).  Every request carries a ticket (the computer and how many times the
# page has opened computers, S.gen); an answer or an error is used only while both still hold.  The overview poll
# has its own order.  The tests hold an answer (FakeApi.hold, once), change what the page shows, then let it go.
# ---------------------------------------------------------------------------

def _away_and_back(t: Ui) -> None:
    """desktop → studio → desktop: desktop is opened again (a new ticket), as after its root changed."""
    pg = t.pg
    pg.locator(".pcrow", has_text="studio").click()
    pg.wait_for_selector(".rows .trow >> text=Desktop.txt")
    pg.locator(".pcrow", has_text="desktop").click()
    t.row("README.md").wait_for()


def test_late_answers_from_before_opening_again_are_dropped(fake: Any, ui: Any) -> None:
    """Review st3rr U3①: a folder listing, the time points and a preview asked for before desktop was opened again
    come back after the newer ones.  None of them is used, and the old preview's 「offline」 does not switch the page
    to the time points.  The old answers are injected when they are let go (empty, offline): only they differ."""
    from vault_web import contract

    api = fake()
    t = ui(api.base)
    pg = t.pg
    notes, snaps = {"source": "desktop", "root": "0", "path": "notes"}, {"source": "desktop"}
    todo = {"source": "desktop", "root": "0", "path": "notes/todo.md"}
    todo_text = fixture("preview__auto_desktop_notes_todo_md")["response"]["body"]["text"].strip()
    t.row("notes").wait_for()
    gates = [api.hold("GET", "/api/live/ls", notes, once=True)]
    t.row("notes").locator(".nmb").click()  # the old listing of notes, held
    until(lambda: notes in api.asked("GET", "/api/live/ls"), "the first listing of notes is on its way")
    pg.locator(".pcrow", has_text="studio").click()
    pg.wait_for_selector(".rows .trow >> text=Desktop.txt")
    gates.append(api.hold("GET", "/api/snapshots", snaps, once=True))
    n = api.asked("GET", "/api/snapshots").count(snaps)
    pg.locator(".pcrow", has_text="desktop").click()  # desktop opening, its time points held
    until(lambda: api.asked("GET", "/api/snapshots").count(snaps) == n + 1, "desktop's time points are on their way")
    _away_and_back(t)
    t.row("notes").locator(".nmb").click()
    gates.append(api.hold("GET", "/api/live/preview", todo, once=True))
    t.row("todo.md").locator(".nmb").click()  # the old preview, held
    until(lambda: todo in api.asked("GET", "/api/live/preview"), "the first preview is on its way")
    _away_and_back(t)
    t.row("notes").locator(".nmb").click()
    t.row("todo.md").locator(".nmb").click()
    pg.wait_for_selector(f".pv >> text={todo_text}")
    api.inject("GET", "/api/live/ls", notes, 200, {"path": "notes", "entries": [], "next_cursor": None, "total": 0,
                                                   "too_many": False, "history_complete": True})
    api.inject("GET", "/api/snapshots", snaps, 200, {"snapshots": []})
    api.inject("GET", "/api/live/preview", todo, *contract.error_body("offline"))
    for gate, url in zip(gates, ("/api/live/ls", "/api/snapshots", "/api/live/preview")):
        with pg.expect_request_finished(lambda r, url=url: url in r.url and "source=desktop" in r.url):
            gate.set()
    _handled(t, api)
    assert t.row("other.txt").count() == 1 and todo_text in t.text(".pv"), "the newer listing and preview"
    assert pg.locator(".when select").input_value() == "live" and "离线" not in t.text(".pcrow.on") + t.text(".notes")
    assert "电脑离线" not in t.text("#toast") and pg.locator(f".when select option[value='{LATEST}']").count() == 1, "the newer time points"


def test_late_versions_from_before_opening_again_are_dropped(fake: Any, ui: Any) -> None:
    """Review st3rr U3①: the version list of package.json at desktop's newest time point is asked for, desktop is
    opened again and the same file at the same time point shows its versions; then the old list (one version,
    injected when it is let go) comes back.  The pane keeps the newer list."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    asked = {"source": "desktop", "path": "/data/projects/package.json"}

    def package_json() -> None:
        pg.locator(".when select").select_option(LATEST)
        t.row("projects").locator(".nmb").click()
        t.row("package.json").locator(".nmb").click()

    t.row("projects").wait_for()
    gate = api.hold("GET", "/api/versions", asked, once=True)
    package_json()
    until(lambda: asked in api.asked("GET", "/api/versions"), "the first version list is on its way")
    _away_and_back(t)
    package_json()
    pg.wait_for_selector(".pv >> text=3 个时间点里有，2 个不同的版本")
    old = fixture("versions__package_json")["response"]["body"]
    api.inject("GET", "/api/versions", asked, 200, {**old, "versions": old["versions"][:1]})
    with pg.expect_request_finished(lambda r: "/api/versions" in r.url):
        gate.set()
    _handled(t, api)
    assert "3 个时间点里有，2 个不同的版本" in t.text(".pv") and api.asked("GET", "/api/versions") == [asked] * 2
    # The restore command of the same file, asked for before desktop is opened again: no dialog for it afterwards.
    restore = fixture("restore_command__file")["request"]["body"]
    gate = api.hold("POST", "/api/restore-command", restore, once=True)
    pg.locator(".pv .btn", has_text="找回命令").click()
    until(lambda: restore in api.asked("POST", "/api/restore-command"), "the first restore command is on its way")
    _away_and_back(t)
    with pg.expect_request_finished(lambda r: "/api/restore-command" in r.url):
        gate.set()
    package_json()
    pg.locator(".pv .btn", has_text="找回命令").click()
    pg.locator(".dlg", has_text="找回命令").wait_for()
    assert pg.locator(".dlg").count() == 1 and api.asked("POST", "/api/restore-command") == [restore] * 2


def test_an_older_overview_answer_is_dropped(fake: Any, ui: Any) -> None:
    """Review st3rr U3②: two overview polls are on their way; the newer one comes back first, the user unticks
    todo.md, then the older one comes back saying PVE does not know desktop's root.  It is older than what the page
    has: dropped, so desktop is not opened again and the draft stays.  A third poll (studio fixed) shows the page
    has handled both."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.row("notes").locator(".nmb").click()
    t.row("todo.md").wait_for()
    gate = api.hold("GET", "/api/overview", {}, once=True)
    poll(t, api)  # the older one, held
    with pg.expect_response(lambda r: "/api/overview" in r.url):
        poll(t, api)  # the newer one, answered
    t.row("todo.md").locator("input").uncheck()
    assert "未保存：取消 1 项" in t.text(".foot.dirty")
    reads = len(api.asked("GET", "/api/selection"))
    overview_says(api, overview_with({"desktop": no_root()}))
    with pg.expect_request_finished(lambda r: "/api/overview" in r.url):
        gate.set()
    _handled(t, api)
    assert "未保存：取消 1 项" in t.text(".foot.dirty") and not t.row("todo.md").locator("input").is_checked()
    assert "没有可浏览的目录" not in t.text(".list") and len(api.asked("GET", "/api/selection")) == reads, "not opened again"


# ---------------------------------------------------------------------------
# Reading the selection while the page stays open (review st3rr U1, U2, U4): one read at a time, the ticks locked
# while it reads; a newer revision on PVE followed when nothing is changed here; a save bound to the opening.
# ---------------------------------------------------------------------------

def _pve_saved_untick_todo(revision: int = 9) -> dict[str, Any]:
    """desktop's selection once PVE has saved notes/todo.md unticked (what selection_post__saved_notes_uncheck_todo
    saves), as GET /api/selection answers it."""
    after = fixture("selection_get__normal")["response"]["body"]
    return {**after, "revision": revision, "selection": fixture("selection_post__saved_notes_uncheck_todo")["response"]["body"]["selection"]}


def _notes_without_todo(api: FakeApi) -> None:
    """From now on the live listing of notes is the one for that selection: todo.md unticked, stopped (its last
    version stays in the newest backup)."""
    body = fixture("live_ls__include_mode")["response"]["body"]
    todo = next(e for e in body["entries"] if e["name"] == "todo.md")
    todo.update(check="none", sync_state="stopped")
    todo.pop("stats", None)
    api.inject("GET", "/api/live/ls", NOTES, 200, body)


NOTES, DESKTOP_SEL = {"source": "desktop", "root": "0", "path": "notes"}, {"source": "desktop"}
REV9 = {"desktop": {"selection": {"revision": 9, "pending_revision": 9}}}  # the overview once PVE has revision 9


def _locked(t: Ui, *names: str) -> None:
    """While the selection is read nothing can be ticked (each box says why), undone or saved."""
    for name in names:
        assert t.row(name).locator("input").is_disabled(), name
        assert t.row(name).locator("label.cbx").get_attribute("title") == "正在读取勾选，请稍等", name
    for label in ("撤销", "保存勾选", "刷新"):
        btn = t.pg.locator(".foot .btn", has_text=label)
        assert btn.count() == 0 or btn.is_disabled(), label


@pytest.mark.parametrize("pve_has", ["what was sent", "another selection"])
def test_a_refresh_locks_the_ticks_until_pve_answers(fake: Any, ui: Any, pve_has: str) -> None:
    """Review st3r T5, st3rr U1: 「刷新」 reads PVE's selection.  While it reads (the answer is held back) nothing can
    be ticked, undone or saved, so there is no newer edit for PVE's answer to keep or drop.  Then the page shows
    PVE's selection: what was sent (revision 9), or another one (revision 10, as before the submission)."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    after = _submitted_untick_todo(api, t)
    if pve_has == "another selection":
        after = {**fixture("selection_get__normal")["response"]["body"], "revision": 10}
    api.inject("GET", "/api/selection", DESKTOP_SEL, 200, after)
    gate = api.hold("GET", "/api/selection", DESKTOP_SEL, once=True)
    pg.locator(".foot .btn", has_text="刷新").click()
    until(lambda: len(api.asked("GET", "/api/selection")) == 2, "the refresh is on its way (after the first read on opening)")
    _locked(t, "other.txt", "todo.md")
    gate.set()
    pg.wait_for_selector("#toast >> text=" + ("已保存" if pve_has == "what was sent" else "PVE 上的勾选和提交的不一样，页面按 PVE 上的显示"))
    pg.wait_for_selector(".foot:not(.dirty) >> text=已选")
    assert "已提交" not in t.text(".foot") and t.row("other.txt").locator("input").is_enabled()


@pytest.mark.parametrize("read", ["answered", "refused"])
def test_reloading_after_a_conflict_locks_the_ticks(fake: Any, ui: Any, read: str) -> None:
    """Review st3rr U1: after a conflict, 「重新载入勾选」 reads PVE's selection (revision 10).  While it reads (held
    back) nothing can be ticked, undone or saved, so an edit made after the click cannot be wiped by the answer.
    Answered: PVE's selection, nothing unsaved.  Refused: the draft and the buttons are as before the click, with
    PVE's sentence; nothing is cleared."""
    from vault_web import contract

    api = fake("selection_post__dry_run_restore_error_conflict")
    t = ui(api.base)
    pg = t.pg
    t.row("restore").locator("input").check()
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector(".dlg >> text=勾选已经在别处改过，请刷新后再保存")
    newer = {**fixture("selection_get__normal")["response"]["body"], "revision": 10}
    api.inject("GET", "/api/selection", DESKTOP_SEL, *((200, newer) if read == "answered" else contract.error_body("host_unavailable")))
    gate = api.hold("GET", "/api/selection", DESKTOP_SEL, once=True)
    pg.locator(".dlg .btn", has_text="重新载入勾选").click()
    until(lambda: len(api.asked("GET", "/api/selection")) == 2, "the reload is on its way")
    _locked(t, "restore", "docs", "notes")
    gate.set()
    if read == "answered":
        pg.wait_for_selector(".foot:not(.dirty)")
        assert not t.row("restore").locator("input").is_checked() and t.row("docs").locator("input").is_enabled()
    else:
        pg.wait_for_selector("#toast >> text=读不到勾选：宿主机暂时没有响应")
        pg.wait_for_selector(".foot.dirty .btn.pri:not([disabled])")
        assert "未保存：新增 1 项" in t.text(".foot.dirty") and t.row("restore").locator("input").is_checked()
        assert t.row("docs").locator("input").is_enabled() and pg.locator(".banner.failed").count() == 0
        # Opening desktop again while PVE still cannot answer: there is no selection to show, the notice says why.
        pg.locator(".pcrow", has_text="studio").click()
        pg.locator(".dlg .btn", has_text="丢掉改动").click()
        pg.wait_for_selector(".rows .trow >> text=Desktop.txt")
        pg.locator(".pcrow", has_text="desktop").click()
        pg.wait_for_selector(".banner.failed >> text=读不到勾选：宿主机暂时没有响应")
        t.row("restore").wait_for()
        assert pg.locator(".rows input[type=checkbox]").count() == 0 and pg.locator(".foot.dirty").count() == 0


@pytest.mark.parametrize("read", ["answered", "refused"])
def test_a_newer_selection_on_pve_is_followed(fake: Any, ui: Any, read: str) -> None:
    """Review st3rr U2: the overview poll says PVE has revision 9 of desktop's selection (saved elsewhere) while this
    page, with nothing changed, shows revision 8.  The page reads the selection by itself, once per new revision;
    the ticks are locked while it reads and the footer does not say whether the old one is in effect.  Answered (on
    a desktop): PVE's selection, and the listing read again (todo.md unticked).  Refused (on a phone): the ticks
    stay as they were, the notice says PVE has a newer selection and offers 「重新载入勾选」; the next poll does not
    read again."""
    from vault_web import contract

    api = fake()
    t = ui(api.base, DESKTOP if read == "answered" else PHONE)
    pg = t.pg
    if read == "refused":
        pg.locator(".pcrow", has_text="desktop").click()
    t.row("notes").locator(".nmb").click()
    assert t.row("todo.md").locator("input").is_checked()
    api.inject("GET", "/api/selection", DESKTOP_SEL, *((200, _pve_saved_untick_todo()) if read == "answered" else contract.error_body("host_unavailable")))
    _notes_without_todo(api)
    overview_says(api, overview_with(REV9))
    gate = api.hold("GET", "/api/selection", DESKTOP_SEL, once=True)
    poll(t, api)
    until(lambda: len(api.asked("GET", "/api/selection")) == 2, "the page reads the selection by itself")
    _locked(t, "todo.md", "other.txt")
    if read == "answered":
        status = pg.locator(".foot .mute.sp")
        assert status.inner_text() == "上次成功备份 今天 11:20", "not 「…生效」 about a selection the page does not show"
    gate.set()
    if read == "answered":
        pg.wait_for_selector("#toast >> text=PVE 上的勾选已更新，页面已经重新读取")
        t.row("todo.md").locator(".tag").wait_for()  # the listing of notes read again
        assert not t.row("todo.md").locator("input").is_checked() and t.row("other.txt").locator("input").is_enabled()
        assert status.inner_text() == "上次成功备份 今天 11:20 · 勾选在下一次成功备份时生效"
        assert pg.locator(".foot.dirty").count() == 0 and "PVE 上的勾选已更新" not in t.text(".notes")
        return
    pg.wait_for_selector("#toast >> text=读不到勾选：宿主机暂时没有响应")
    pg.wait_for_selector(".notes >> text=PVE 上的勾选已更新。")
    assert "页面上显示的还是旧的勾选。" in t.text(".notes") and pg.locator(".foot.dirty").count() == 0
    assert t.row("todo.md").locator("input").is_checked() and t.row("todo.md").locator("input").is_enabled()
    t.no_overflow("phone: a newer selection on PVE")
    pg.clock.fast_forward(8_000)  # the toast's own timer (it covers the footer), well before the next poll
    pg.wait_for_selector("#toast div", state="detached")
    t.shot("phone-selection-moved")
    _handled(t, api, REV9)  # the same revision again: no second read by itself
    assert len(api.asked("GET", "/api/selection")) == 2 and "PVE 上的勾选已更新。" in t.text(".notes")
    api.inject("GET", "/api/selection", DESKTOP_SEL, 200, _pve_saved_untick_todo())
    pg.locator(".notes .btn", has_text="重新载入勾选").click()
    t.row("todo.md").locator(".tag").wait_for()
    assert not t.row("todo.md").locator("input").is_checked() and "PVE 上的勾选已更新" not in t.text(".notes")


def test_a_newer_selection_on_pve_keeps_local_changes(fake: Any, ui: Any) -> None:
    """Review st3rr U2: PVE has revision 9 while this page has an unsaved change on revision 8.  The draft stays
    (nothing is read by itself); the notice says the change was made on the old selection and offers 「重新载入勾选」.
    Saving still sends revision 8, and PVE refuses it as a conflict (the scene: PVE's own answer to that body).  The
    notice's 「重新载入勾选」 locks the ticks while it reads, then shows PVE's revision 9."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.row("restore").locator("input").check()
    overview_says(api, overview_with(REV9))
    poll(t, api)
    pg.wait_for_selector(".notes >> text=PVE 上的勾选已更新。")
    assert "这里的改动是在旧的勾选上做的，保存时 PVE 会提示冲突；重新载入会丢掉这些改动。" in t.text(".notes")
    assert len(api.asked("GET", "/api/selection")) == 1, "a draft is not replaced by itself"
    assert "未保存：新增 1 项" in t.text(".foot.dirty") and t.row("restore").locator("input").is_checked()
    t.no_overflow("a newer selection on PVE, local changes")
    t.shot("desktop-selection-moved")
    api.use("selection_post__dry_run_restore_error_conflict")
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector(".dlg >> text=勾选已经在别处改过，请刷新后再保存")
    assert [b["base_revision"] for b in api.selection_posts()] == [8]
    pg.locator(".dlg .btn", has_text="返回").click()
    api.use()
    api.inject("GET", "/api/selection", DESKTOP_SEL, 200, _pve_saved_untick_todo())
    gate = api.hold("GET", "/api/selection", DESKTOP_SEL, once=True)
    pg.locator(".notes .btn", has_text="重新载入勾选").click()
    until(lambda: len(api.asked("GET", "/api/selection")) == 2, "the reload is on its way")
    _locked(t, "restore", "docs")
    gate.set()
    pg.wait_for_selector(".foot:not(.dirty) >> text=已选")
    assert not t.row("restore").locator("input").is_checked() and "PVE 上的勾选已更新" not in t.text(".notes")


def test_a_submission_is_still_waited_for_after_switching_back(fake: Any, ui: Any) -> None:
    """Review st3rr U2①: after a 202 the user goes to studio and back while PVE still has revision 8.  The record of
    the submission belongs to desktop and revision 8, not to the opening of the page: the draft is what was sent and
    the footer still waits.  Then the overview says revision 9; the page reads it (locked meanwhile) and says
    PVE has saved it."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    after = _submitted_untick_todo(api, t)
    pg.locator(".pcrow", has_text="studio").click()
    pg.wait_for_selector(".rows .trow >> text=music")
    pg.locator(".pcrow", has_text="desktop").click()
    pg.wait_for_selector(".foot >> text=已提交，正在等待 PVE 确认")
    t.row("notes").locator(".nmb").click()
    assert not t.row("todo.md").locator("input").is_checked(), "the draft is what was sent"
    api.inject("GET", "/api/selection", DESKTOP_SEL, 200, after)
    overview_says(api, overview_with(REV9))
    gate = api.hold("GET", "/api/selection", DESKTOP_SEL, once=True)
    poll(t, api)
    until(lambda: len(api.asked("GET", "/api/selection")) == 4, "the page reads the selection by itself")
    _locked(t, "todo.md", "other.txt")
    gate.set()
    pg.wait_for_selector("#toast >> text=已保存")
    pg.wait_for_selector(".foot:not(.dirty) >> text=已选")
    assert "已提交" not in t.text(".foot")


def test_a_submission_undone_while_waiting_follows_pve(fake: Any, ui: Any) -> None:
    """Review st3rr U2②: after a 202 the user ticks todo.md again, back to revision 8 as it was: nothing to save and
    nothing waited for on the page.  PVE has meanwhile saved what was sent (revision 9): with nothing changed on the
    page it reads PVE's selection by itself (locked meanwhile), says the submission was saved and shows todo.md
    unticked, not the old revision as if it were in effect."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    after = _submitted_untick_todo(api, t)
    t.row("todo.md").locator("input").check()
    pg.wait_for_selector(".foot:not(.dirty) >> text=已选")
    assert "已提交" not in t.text(".foot")
    api.inject("GET", "/api/selection", DESKTOP_SEL, 200, after)
    _notes_without_todo(api)
    overview_says(api, overview_with(REV9))
    gate = api.hold("GET", "/api/selection", DESKTOP_SEL, once=True)
    poll(t, api)
    until(lambda: len(api.asked("GET", "/api/selection")) == 2, "the page reads the selection by itself")
    _locked(t, "todo.md", "other.txt")
    gate.set()
    pg.wait_for_selector("#toast >> text=已保存")
    t.row("todo.md").locator(".tag").wait_for()
    assert not t.row("todo.md").locator("input").is_checked() and pg.locator(".foot.dirty").count() == 0


@pytest.mark.parametrize("when", ["dry run held", "dialog open", "real save sent"])
def test_a_save_is_dropped_when_the_root_changes(fake: Any, ui: Any, when: str) -> None:
    """Review st3rr U4: the save of a draft (restore ticked) is under way — its dry run on its way, or its
    confirmation open — when the overview says PVE lost desktop's root, and then knows it again.  The page opens
    desktop again: the save is dropped with a word (the dialog closes), and nothing of it comes back afterwards — the
    held dry run's answer (let go while the root is unknown, within the page's 50 s limit) opens nothing, and no
    real save is ever sent.  A real save already sent cannot be taken back: no 「未保存」, and its answer only says
    what PVE did (the page opened again keeps what it read).  A new save works as usual."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    dry, saved = (fixture(f"selection_post__{k}_restore")["request"]["body"] for k in ("dry_run", "saved"))
    held = {"dry run held": dry, "real save sent": saved}.get(when)
    gate = api.hold("POST", "/api/selection", held, once=True) if held else None
    t.row("restore").locator("input").check()
    pg.locator(".foot .btn.pri").click()
    if when != "dry run held":
        pg.locator(".dlg", has_text="保存 1 处改动").wait_for()
    if when == "real save sent":
        pg.locator(".dlg .btn", has_text="保存").last.click()
    if held:
        until(lambda: held in api.selection_posts(), "the held request is on its way")
    overview_says(api, overview_with({"desktop": no_root()}))
    poll(t, api)
    pg.wait_for_selector(".list .blank >> text=没有可浏览的目录")
    assert pg.locator(".dlg").count() == 0 and pg.locator("input[type=checkbox]").count() == 0
    if when == "real save sent":
        assert "未保存" not in t.text("#toast"), "it was sent: not called unsaved"
    else:
        pg.wait_for_selector("#toast >> text=未保存：PVE 上这台电脑的根目录变了，页面已经重新读取")
    if gate:  # let go within the page's 50 s limit (the poll moved the clock 31 s): an answer, not a timeout
        with pg.expect_request_finished(lambda r: "/api/selection" in r.url and r.method == "POST"):
            gate.set()
    if when == "real save sent":
        pg.wait_for_selector("#toast >> text=已保存，下一次成功备份时生效")
    assert pg.locator(".dlg").count() == 0 and pg.locator("input[type=checkbox]").count() == 0
    overview_says(api, None)
    poll(t, api)
    t.row("restore").wait_for()
    assert pg.locator(".foot.dirty").count() == 0 and pg.locator(".dlg").count() == 0
    t.row("restore").locator("input").check()
    pg.locator(".foot .btn.pri").click()
    pg.locator(".dlg", has_text="保存 1 处改动").wait_for()
    assert pg.locator(".dlg").count() == 1, "only the new save's confirmation"
    pg.locator(".dlg .btn", has_text="返回修改").click()
    assert api.selection_posts() == ([dry, saved, dry] if when == "real save sent" else [dry, dry])


# ---------------------------------------------------------------------------
# Listings stamped with the root and the selection revision (review st3rrr V1–V3, N14, N16).  The ticks in a
# listing are what PVE worked out for one root and one revision of the selection: the page keeps the root and the
# revision it asked under with the listing, and a listing whose stamp is not the page's is not shown (it is read
# again).  A listing takes only the answer to its newest request.  A 202 waits for its computer, root and revision.
# ---------------------------------------------------------------------------

ROOT = {"source": "desktop", "root": "0", "path": ""}


def _pve_saved_without_docs(revision: int = 9) -> dict[str, Any]:
    """desktop's selection once PVE has saved docs unticked (what selection_post__saved_plain saves), as
    GET /api/selection answers it."""
    after = fixture("selection_get__normal")["response"]["body"]
    return {**after, "revision": revision, "selection": fixture("selection_post__saved_plain")["response"]["body"]["selection"]}


def _root_without_docs(api: FakeApi) -> None:
    """From now on the live listing of desktop's root is the one for that selection: docs unticked, stopped."""
    body = fixture("live_ls__root")["response"]["body"]
    docs = next(e for e in body["entries"] if e["name"] == "docs")
    docs.update(check="none", sync_state="stopped")
    docs.pop("stats", None)
    api.inject("GET", "/api/live/ls", ROOT, 200, body)


@pytest.mark.parametrize("how", ["saved elsewhere", "submitted here"])
def test_a_selection_read_on_a_time_point_does_not_keep_the_old_ticks(fake: Any, ui: Any, how: str) -> None:
    """Review st3rrr V1: desktop's root listing was read under revision 8 (docs ticked).  While the page looks at a
    time point PVE gets revision 9, docs unticked: saved elsewhere, or this page's own save PVE had not confirmed
    (202).  The page reads revision 9 there.  Back on 「现在」 the root listing is read again; while that is held
    back the old listing (docs ticked) is not shown.  Then docs is unticked and marked stopped, also after a poll."""
    from vault_web import contract

    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.row("docs").wait_for()
    assert t.row("docs").locator("input").is_checked()
    if how == "submitted here":
        api.inject("POST", "/api/selection", fixture("selection_post__saved_plain")["request"]["body"], *contract.error_body("accepted_pending"))
        t.row("docs").locator("input").uncheck()
        pg.locator(".foot .btn.pri").click()
        pg.wait_for_selector(".foot >> text=已提交，正在等待 PVE 确认")
    pg.locator(".when select").select_option(LATEST)
    t.row("oldstuff").wait_for()
    api.inject("GET", "/api/selection", DESKTOP_SEL, 200, _pve_saved_without_docs())
    _root_without_docs(api)
    overview_says(api, overview_with(REV9))
    poll(t, api)
    pg.wait_for_selector("#toast >> text=" + ("PVE 上的勾选已更新，页面已经重新读取" if how == "saved elsewhere" else "已保存"))
    gate = api.hold("GET", "/api/live/ls", ROOT, once=True)
    n = api.asked("GET", "/api/live/ls").count(ROOT)
    pg.locator(".when select").select_option("live")
    until(lambda: api.asked("GET", "/api/live/ls").count(ROOT) == n + 1, "the root listing is read again")
    pg.wait_for_selector(".list .loadnote")
    assert t.row("docs").count() == 0, "the listing read under revision 8 is not shown with its ticks"
    gate.set()
    t.row("docs").locator(".tag").wait_for()
    assert not t.row("docs").locator("input").is_checked()
    _handled(t, api, REV9)
    assert not t.row("docs").locator("input").is_checked() and "已提交" not in t.text(".foot")


@pytest.mark.parametrize("late", ["listing", "error"])
def test_an_older_listing_does_not_come_back_over_a_newer_selection(fake: Any, ui: Any, late: str) -> None:
    """Review st3rrr V2: notes is opened again under revision 8 and that listing is held back.  Meanwhile PVE has
    revision 9 (todo.md unticked): the page reads it and lists notes again, todo.md unticked and stopped.  Then the
    held answer comes back, the old listing or an error: it is not the newest request for that listing, so it is
    dropped, also after the next poll."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.row("notes").locator(".nmb").click()
    assert t.row("todo.md").locator("input").is_checked()
    gate = api.hold("GET", "/api/live/ls", NOTES, once=True)
    n = api.asked("GET", "/api/live/ls").count(NOTES)
    t.tree("notes").locator(".nmb").click()  # notes opened again: this listing is held
    until(lambda: api.asked("GET", "/api/live/ls").count(NOTES) == n + 1, "the listing of notes is on its way")
    api.inject("GET", "/api/selection", DESKTOP_SEL, 200, _pve_saved_untick_todo())
    _notes_without_todo(api)
    overview_says(api, overview_with(REV9))
    poll(t, api)
    t.row("todo.md").locator(".tag").wait_for()  # listed again under revision 9
    old = fixture("live_ls__include_mode" if late == "listing" else "live_ls__error_busy")["response"]
    api.inject("GET", "/api/live/ls", NOTES, old["status"], old["body"])
    with pg.expect_request_finished(lambda r: "/api/live/ls" in r.url and "path=notes" in r.url):
        gate.set()
    _handled(t, api, REV9)
    assert not t.row("todo.md").locator("input").is_checked() and t.row("todo.md").locator(".tag").count() == 1


def test_a_submission_is_not_waited_for_on_a_new_root(fake: Any, ui: Any) -> None:
    """Review st3rrr V3: after a 202 (todo.md unticked, root /data) PVE's root for desktop becomes /data/docs.  The
    selection there is empty and still revision 8 (PVE refused the old submission).  When that read comes back
    (held until then) the page drops the record of the old root's submission with a word and shows PVE's selection
    for the new root: plan unticked, nothing waited for or unsaved, also after the next poll.  Switching computers
    and back on the same root still waits (test_a_submission_is_still_waited_for_after_switching_back)."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    _submitted_untick_todo(api, t)
    normal = fixture("selection_get__normal")["response"]["body"]
    api.inject("GET", "/api/selection", DESKTOP_SEL, 200, {**normal, "selection": {**normal["selection"], "units": []}})
    plan = next(e for e in fixture("live_ls__include_mode")["response"]["body"]["entries"] if e["name"] == "plan")
    plan.update(check="none", sync_state="none")
    plan.pop("stats", None)
    api.inject("GET", "/api/live/ls", ROOT, 200, {"path": "", "entries": [plan], "next_cursor": None, "total": 1,
                                                  "too_many": False, "history_complete": True})
    moved = {"desktop": {"roots": ["/data/docs"], "state": "failed", "reason": "PVE 上保存的勾选在这台电脑上用不了，请重新勾选后保存",
                         "selection": {"items": 0, "pending_items": 0}}}
    gate = api.hold("GET", "/api/selection", DESKTOP_SEL, once=True)
    overview_says(api, overview_with(moved))
    poll(t, api)
    until(lambda: len(api.asked("GET", "/api/selection")) == 2, "desktop's selection is read for its new root")
    gate.set()
    pg.wait_for_selector("#toast >> text=这台电脑的根目录变了，之前提交的勾选不再等待确认，页面按 PVE 上现在的勾选显示")
    t.row("plan").wait_for()
    foot = t.text(".foot")
    assert not t.row("plan").locator("input").is_checked() and "已提交" not in foot, foot
    assert pg.locator(".foot.dirty").count() == 0 and pg.locator(".foot .btn", has_text="刷新").count() == 0
    _handled(t, api, moved)
    assert not t.row("plan").locator("input").is_checked() and "已提交" not in t.text(".foot")


def test_a_selection_read_pve_does_not_answer_gives_up_after_50_seconds(fake: Any, ui: Any) -> None:
    """Review st3rrr N14: every request waits 50 s at most (the page service itself waits 43 s for the host).  After
    a conflict, 「重新载入勾选」 is held back and not answered: after 50 s the page gives up with a word, the ticks
    are unlocked, and the draft and 「保存勾选」 are as before, so the user can try again."""
    api = fake("selection_post__dry_run_restore_error_conflict")
    t = ui(api.base)
    pg = t.pg
    t.row("restore").locator("input").check()
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector(".dlg >> text=勾选已经在别处改过，请刷新后再保存")
    gate = api.hold("GET", "/api/selection", DESKTOP_SEL, once=True)
    pg.locator(".dlg .btn", has_text="重新载入勾选").click()
    until(lambda: len(api.asked("GET", "/api/selection")) == 2, "the reload is on its way")
    _locked(t, "restore", "docs")
    pg.clock.fast_forward(50_000)
    pg.wait_for_selector("#toast >> text=读不到勾选：保险库页面的服务 50 秒内没有回答，请稍后再试")
    pg.wait_for_selector(".foot.dirty .btn.pri:not([disabled])")
    assert "未保存：新增 1 项" in t.text(".foot.dirty") and t.row("restore").locator("input").is_checked()
    assert t.row("docs").locator("input").is_enabled()
    gate.set()  # PVE's answer, too late: the page no longer waits for it


def test_a_newer_revision_seen_before_the_first_read_is_followed(fake: Any, ui: Any) -> None:
    """Review st3rrr N16: the overview already says revision 9 when desktop's first selection read (held) comes back
    with revision 8.  The page checks that read against the overview it has and reads again right away, not at the
    next poll: revision 9, todo.md unticked."""
    api = fake()
    overview_says(api, overview_with(REV9))
    first = api.hold("GET", "/api/selection", DESKTOP_SEL, once=True)
    t = ui(api.base)
    pg = t.pg
    until(lambda: len(api.asked("GET", "/api/selection")) == 1, "desktop's first read is on its way")
    second = api.hold("GET", "/api/selection", DESKTOP_SEL, once=True)
    first.set()
    until(lambda: len(api.asked("GET", "/api/selection")) == 2, "the page reads again by itself")
    api.inject("GET", "/api/selection", DESKTOP_SEL, 200, _pve_saved_untick_todo())
    _notes_without_todo(api)
    second.set()
    pg.wait_for_selector("#toast >> text=PVE 上的勾选已更新，页面已经重新读取")
    t.row("notes").locator(".nmb").click()
    t.row("todo.md").locator(".tag").wait_for()
    assert not t.row("todo.md").locator("input").is_checked() and "PVE 上的勾选已更新" not in t.text(".notes")


def test_a_submission_is_not_waited_for_after_a_newer_revision(fake: Any, ui: Any) -> None:
    """Review st3r T5: the record of a 202 belongs to its base revision.  Back on desktop, PVE has revision 10 (the
    selection as it was before the submission); unticking todo.md again gives the same draft as the old submission,
    but it is a new change on revision 10: 「未保存」 with 「保存勾选」, not 「已提交，正在等待 PVE 确认」."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    _submitted_untick_todo(api, t)
    pg.locator(".pcrow", has_text="studio").click()  # no question: the draft was submitted
    pg.wait_for_selector(".rows .trow >> text=music")
    newer = fixture("selection_get__normal")["response"]["body"]
    api.inject("GET", "/api/selection", {"source": "desktop"}, 200, {**newer, "revision": 10})
    pg.locator(".pcrow", has_text="desktop").click()
    t.tree("notes").locator(".nmb").click()
    t.row("todo.md").locator("input").uncheck()
    pg.wait_for_selector(".foot.dirty >> text=未保存：取消 1 项")
    assert "已提交" not in t.text(".foot") and pg.locator(".foot .btn.pri", has_text="保存勾选").is_enabled()


def test_a_tidied_save_pve_did_not_finish_is_submitted(fake: Any, ui: Any) -> None:
    """Review st3r T5: PVE tidied the dry run, the page sent PVE's version and got 202.  What waits for PVE is what was
    sent: the draft becomes that version and the footer says submitted, not 「未保存」.  Injected answers as in
    test_the_server_selection_is_what_is_saved (only an injected answer can show a tidied version)."""
    from vault_web import contract

    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=restore")
    dry = fixture("selection_post__dry_run_restore")["request"]["body"]
    tidy = copy.deepcopy(dry["selection"])
    for u in tidy["units"]:
        if u["path"] == "/data/restore":
            u["exclude"] = ["tmp/"]
    dry2 = {**dry, "selection": tidy}
    grows = {"widened": widened_over("selection_get__normal", tidy), "widens": True, "narrowed": narrowed_over("selection_get__normal", tidy)}
    for body in (dry, dry2):
        api.inject("POST", "/api/selection", body, 200, {"revision": None, "notices": [], "selection": tidy, **grows})
    status, pending = contract.error_body("accepted_pending")
    api.inject("POST", "/api/selection", {k: v for k, v in dry2.items() if k != "dry_run"}, status, pending)
    t.row("restore").locator("input").check()
    pg.locator(".foot .btn.pri").click()
    pg.locator(".dlg footer .btn.pri").click()
    pg.wait_for_selector(f"#toast >> text={pending['error']['message']}")
    pg.wait_for_selector(".foot >> text=已提交，正在等待 PVE 确认")
    assert "未保存" not in t.text(".foot") and pg.locator(".foot .btn.pri").count() == 0


def test_a_dry_run_or_a_backup_pve_did_not_finish(fake: Any, ui: Any) -> None:
    """N5, the other two 202s.  A dry run PVE did not finish saved nothing: 「未保存」, the draft is kept.  「立即备份」
    accepted but not yet handled (backup_now__pending): PVE's sentence as a notice, not as an error."""
    from vault_web import contract

    api = fake("backup_now__pending")
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=restore")
    pending = fixture("backup_now__pending")
    assert pending["request"]["body"] == {"source": "studio"}
    pg.locator(".pcrow", has_text="studio").click()
    pg.wait_for_selector(".rows .trow >> text=work")
    pg.locator(".foot .btn", has_text="立即备份").click()
    toast = pg.locator("#toast > div", has_text=pending["response"]["body"]["error"]["message"])
    toast.wait_for()
    assert "bad" not in (toast.get_attribute("class") or "")
    pg.locator(".pcrow", has_text="desktop").click()
    pg.wait_for_selector(".rows .trow >> text=restore")
    dry = fixture("selection_post__dry_run_restore")["request"]["body"]
    api.inject("POST", "/api/selection", dry, *contract.error_body("accepted_pending"))
    t.row("restore").locator("input").check()
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector("#toast .bad >> text=未保存：PVE 没有及时完成试算，请稍后再保存")
    pg.wait_for_selector(".foot.dirty .btn.pri:not([disabled])")
    assert "未保存：新增 1 项" in t.text(".foot.dirty") and t.row("restore").locator("input").is_checked()
    assert api.selection_posts() == [dry] and pg.locator(".dlg").count() == 0


def test_the_server_selection_is_what_is_saved(fake: Any, ui: Any) -> None:
    """The answer's selection (canonical_selection) is what counts.  If it differs from the draft, the page says so,
    lists the changes PVE's version makes, tries that version again and saves exactly that.
    Injected answers: the page always sends the canonical form, so the real service (and so every fixture) answers
    the same selection back; only an injected answer can show a difference."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=restore")
    dry = fixture("selection_post__dry_run_restore")["request"]["body"]
    tidy = copy.deepcopy(dry["selection"])
    for u in tidy["units"]:
        if u["path"] == "/data/restore":
            u["exclude"] = ["tmp/"]
    dry2 = {**dry, "selection": tidy}
    saved2 = {k: v for k, v in dry2.items() if k != "dry_run"}
    grows = {"widened": widened_over("selection_get__normal", tidy), "widens": True, "narrowed": narrowed_over("selection_get__normal", tidy)}
    assert grows["widened"] == ["/data/restore"] and grows["narrowed"] == []
    api.inject("POST", "/api/selection", dry, 200, {"revision": None, "notices": [], "selection": tidy, **grows})
    api.inject("POST", "/api/selection", dry2, 200, {"revision": None, "notices": [], "selection": tidy, **grows})
    api.inject("POST", "/api/selection", saved2, 200,
               {"revision": 9, "notices": [], "selection": tidy, **grows})
    t.row("restore").locator("input").check()
    assert "未保存：新增 1 项" in t.text(".foot.dirty")
    pg.locator(".foot .btn.pri").click()
    dlg = pg.locator(".dlg")
    dlg.wait_for()
    seen = dlg.inner_text()
    assert "PVE 按规则整理了这份勾选，和页面上的草稿不完全一样" in seen
    assert "新增一部分" in seen and "/data/restore" in seen, "the list is PVE's version: restore without tmp/"
    t.no_overflow("tidied selection")
    t.shot("desktop-save-tidied")
    dlg.locator("footer .btn.pri").click()
    pg.wait_for_selector("#toast >> text=已保存，下一次成功备份时生效")
    assert "PVE 整理后" not in t.text("#toast"), "what was saved is PVE's version, sent as it is"
    assert api.selection_posts() == [dry, dry2, saved2], "PVE's version is tried, then saved exactly"
    pg.wait_for_selector(".foot:not(.dirty)")


def test_a_save_pve_tidied_after_the_dry_run_says_so(fake: Any, ui: Any) -> None:
    """The real save's answer is what counts too: when its selection is not the one sent (PVE tidied it after the
    dry run), the toast says so after 「已保存，下一次成功备份时生效」 and the page takes PVE's version (nothing left
    unsaved).  Injected answer for the real save (see test_the_server_selection_is_what_is_saved)."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    pg.wait_for_selector(".rows .trow >> text=restore")
    saved = fixture("selection_post__saved_restore")["request"]["body"]
    tidy = copy.deepcopy(saved["selection"])
    for u in tidy["units"]:
        if u["path"] == "/data/restore":
            u["exclude"] = ["tmp/"]
    api.inject("POST", "/api/selection", saved, 200, {"revision": 9, "notices": [], "selection": tidy, "widens": True,
                                                      "widened": widened_over("selection_get__normal", tidy),
                                                      "narrowed": narrowed_over("selection_get__normal", tidy)})
    t.row("restore").locator("input").check()
    pg.locator(".foot .btn.pri").click()
    pg.locator(".dlg footer .btn.pri").click()
    pg.wait_for_selector("#toast >> text=PVE 整理后")
    assert t.text("#toast") == "已保存，下一次成功备份时生效。PVE 整理后的勾选和提交的不完全一样，页面按 PVE 保存的显示"
    pg.wait_for_selector(".foot:not(.dirty)")
    assert api.selection_posts() == [fixture("selection_post__dry_run_restore")["request"]["body"], saved]
