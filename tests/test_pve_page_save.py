"""Selecting and saving on the v2 vault page in a real headless browser: live browsing with ticks, the change list
before saving, offline unticks, refused saves and PVE's own version of the selection.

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
from test_pve_page import LAPTOP_LATEST, LATEST, FakeApi, Ui, fixture, narrowed_over, until, widened_over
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


@pytest.mark.parametrize("pve_has", ["what was sent", "another selection"])
def test_a_refresh_answered_after_a_new_edit_keeps_the_edit(fake: Any, ui: Any, pve_has: str) -> None:
    """Review st3r T5: 「刷新」 is on its way when the user ticks something else.  PVE's answer must not wipe the new
    edit.  If PVE has saved what was sent (revision 9), that becomes the saved selection and the edit stays as an
    unsaved change on top of it; if PVE has something else (revision 10, as before the submission), nothing is taken
    over and the whole draft stays unsaved on revision 8 (saving checks the revision).  The answer is held back until
    after the edit."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    after = _submitted_untick_todo(api, t)
    if pve_has == "another selection":
        after = {**fixture("selection_get__normal")["response"]["body"], "revision": 10}
    api.inject("GET", "/api/selection", {"source": "desktop"}, 200, after)
    gate = api.hold("GET", "/api/selection", {"source": "desktop"})
    pg.locator(".foot .btn", has_text="刷新").click()
    until(lambda: len(api.asked("GET", "/api/selection")) == 2, "the refresh is on its way (after the first read on opening)")
    t.row("other.txt").locator("input").check()  # a new edit while the answer is held
    assert "未保存：新增 1 项，取消 1 项" in t.text(".foot.dirty")
    gate.set()
    if pve_has == "what was sent":
        pg.wait_for_selector("#toast >> text=提交的勾选已保存；之后的改动还没保存")
        pg.wait_for_selector(".foot.dirty >> text=未保存：新增 1 项")
        assert "取消" not in t.text(".foot .dirtytxt"), "only the new edit is unsaved, on revision 9"
    else:
        pg.wait_for_selector("#toast >> text=PVE 上的勾选和提交的不一样；之后的改动还没保存")
        assert "未保存：新增 1 项，取消 1 项" in t.text(".foot.dirty"), "the whole draft, still on revision 8"
    assert "已提交" not in t.text(".foot") and pg.locator(".foot .btn.pri", has_text="保存勾选").is_enabled()
    # (The fixture listings stay at revision 8, so only the new edit's own box is checked here; the footer says the rest.)
    assert t.row("other.txt").locator("input").is_checked()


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
