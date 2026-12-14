"""The v2 vault page keeping in step with PVE while it stays open, in a real headless browser: a save PVE took but
had not finished when it answered (202) and what became of it (GET /api/selection/result), a save whose answer never
came, answers that come back late, reading the selection while the page stays open (review st3rr U1–U4), and
listings stamped with the root, the revision and the applied revision they were read under (review st3rrr V1–V3,
N14, N16).

Split from tests/test_pve_page_save.py so that the gate can run the three page files side by side.  The fake API,
the browser, the tab helper and the fixtures are tests/test_pve_page.py's: where the data comes from and how every
request and answer is checked is in its module docstring.  Screenshots go to the same place.
"""
from __future__ import annotations

import copy
from typing import Any

import pytest

from test_pve_page import (DESKTOP, LATEST, PHONE, FakeApi, Ui, _handled, fixture, narrowed_over, no_root,
                          overview_says, overview_with, pending_save, poll, result_is, until, widened_over)
from test_pve_page import browser, fake, ui  # noqa: F401  (fixtures)
from test_vault_web import chain  # noqa: F401  (fixture: the real page service behind the fake API)


# ---------------------------------------------------------------------------
# A save PVE took but had not finished (202)
# ---------------------------------------------------------------------------

def test_a_save_accepted_but_not_confirmed_is_not_called_unsaved(fake: Any, ui: Any) -> None:
    """N5: PVE took the real save but did not answer in time (202 accepted_pending, with the id of the submission).
    That is not a refusal: the page shows PVE's sentence as a notice (not 「未保存」), keeps the draft and marks it
    submitted, and asks PVE what became of that id (GET /api/selection/result): by itself after the 202, and with
    「刷新」, which also says when PVE has not got to it or cannot be asked.  The 202 is PVE's own answer
    (pending_save), injected for the request the page really sends: the real service gives it only when the host is
    slow."""
    from vault_web import contract

    api = fake()
    t = ui(api.base)
    pg = t.pg
    dry, saved = (fixture(f"selection_post__{k}_notes_uncheck_todo")["request"]["body"] for k in ("dry_run", "saved"))
    status, body = pending_save()
    asks = {"id": body["request_id"]}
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
    until(lambda: api.answered("GET", "/api/selection/result") == [asks], "the page asks what became of the submission, by its id")
    t.no_overflow("submitted, not confirmed")
    t.shot("desktop-save-submitted")
    # Changed again it is a new, unsaved draft; back to what was sent, it is the submitted one again.
    t.row("other.txt").locator("input").check()
    assert "未保存：新增 1 项，取消 1 项" in t.text(".foot.dirty")
    t.row("other.txt").locator("input").uncheck()
    pg.wait_for_selector(".foot >> text=已提交，正在等待 PVE 确认")
    # 「刷新」: PVE still has revision 8 and the submission is still queued (selection_result__pending); the draft
    # stays submitted.
    pg.locator(".foot .btn", has_text="刷新").click()
    pg.wait_for_selector("#toast >> text=PVE 还没有处理完，请稍后再刷新")
    assert "已提交，正在等待 PVE 确认" in t.text(".foot")
    # The page service cannot reach the host for the result: that says nothing about the submission.  The page says
    # so and goes on waiting.
    down = contract.error_body("host_unavailable")
    api.inject("GET", "/api/selection/result", asks, *down)
    pg.locator(".foot .btn", has_text="刷新").click()
    pg.wait_for_selector(f"#toast .bad >> text=问不到这次提交的结果：{down[1]['error']['message']}")
    assert "已提交，正在等待 PVE 确认" in t.text(".foot") and "未保存" not in t.text(".foot")
    # Later PVE has it (revision 9, what it saved): the page takes PVE's selection and the footer is back to normal.
    result_is(api, "saved", asks["id"])
    api.inject("GET", "/api/selection", {"source": "desktop"}, 200, _pve_saved_untick_todo())
    pg.locator(".foot .btn", has_text="刷新").click()
    pg.wait_for_selector("#toast >> text=已保存")
    pg.wait_for_selector(".foot:not(.dirty) >> text=已选")
    assert "已提交" not in t.text(".foot") and "未保存" not in t.text(".foot")


def _submitted_untick_todo(api: FakeApi, t: Ui) -> dict[str, Any]:
    """desktop: untick notes/todo.md and save; PVE takes it and answers 202 with the fixtures' id (as in the test
    above; asked what became of it, PVE says pending until the test says otherwise: result_is).  Returns the answer
    PVE gives for the selection once it has saved it (revision 9, exactly what was sent)."""
    pg = t.pg
    api.inject("POST", "/api/selection", fixture("selection_post__saved_notes_uncheck_todo")["request"]["body"], *pending_save())
    pg.wait_for_selector(".rows .trow >> text=notes")
    t.tree("notes").locator(".nmb").click()
    t.row("todo.md").locator("input").uncheck()
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector(".foot >> text=已提交，正在等待 PVE 确认")
    return _pve_saved_untick_todo()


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
    asks = {"id": pending_save()[1]["request_id"]}
    until(lambda: api.answered("GET", "/api/selection/result") == [asks], "asked once after the 202: still queued")
    pg.locator(".pcrow", has_text="studio").click()
    pg.wait_for_selector(".rows .trow >> text=music")
    pg.locator(".pcrow", has_text="desktop").click()
    pg.wait_for_selector(".foot >> text=已提交，正在等待 PVE 确认")
    until(lambda: api.answered("GET", "/api/selection/result") == [asks, asks], "asked again on coming back: still queued")
    t.row("notes").locator(".nmb").click()
    assert not t.row("todo.md").locator("input").is_checked(), "the draft is what was sent"
    api.inject("GET", "/api/selection", DESKTOP_SEL, 200, after)
    result_is(api, "saved")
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
# listing are what PVE worked out for one root and one revision of the selection, and its 「已停止同步」 marks for
# the revision in use: the page keeps the root, the revision and the applied revision it asked under with the
# listing, and a listing whose stamp is not the page's is not shown (it is read again).  A listing takes only the
# answer to its newest request.  A 202 waits for its computer, root and revision.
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
    api = fake()
    t = ui(api.base)
    pg = t.pg
    t.row("docs").wait_for()
    assert t.row("docs").locator("input").is_checked()
    if how == "submitted here":
        api.use("selection_post__saved_plain_pending")  # PVE's 202 for exactly this save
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
    status, pending = pending_save()
    api.inject("POST", "/api/selection", {k: v for k, v in dry2.items() if k != "dry_run"}, status, pending)
    t.row("restore").locator("input").check()
    pg.locator(".foot .btn.pri").click()
    pg.locator(".dlg footer .btn.pri").click()
    pg.wait_for_selector(f"#toast >> text={pending['error']['message']}")
    pg.wait_for_selector(".foot >> text=已提交，正在等待 PVE 确认")
    assert "未保存" not in t.text(".foot") and pg.locator(".foot .btn.pri").count() == 0


# ---------------------------------------------------------------------------
# What became of a save the page could not wait out.  A 202 carries the id PVE gave the submission; the page asks
# for its result (GET /api/selection/result) after every overview it takes and after every selection read that
# still shows the old revision, whether or not an earlier question has been answered, and never while the
# selection is being read.  The first answer that is final for that submission counts: saved (the page reads
# PVE's selection), refused or unknown (the page stops waiting, the draft is an unsaved change again); answers
# that come after it are not used.  A save whose answer never came has no id: the page reads PVE's selection once
# and says what it finds.
#
# The tests wait until the fake API has sent an answer (FakeApi.answered) before they change what the next
# question is answered or hold it back: a request that has only arrived (asked) may not have its answer yet.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("became", ["saved", "refused", "unknown"])
def test_what_became_of_a_pending_save_is_found_without_a_click(fake: Any, ui: Any, became: str) -> None:
    """After a 202 (todo.md unticked) every overview poll asks PVE for the result of that submission.  Still queued:
    the page goes on waiting.  Saved: the page reads PVE's selection (revision 9) and says so.  Refused (revision 8
    stays; selection_result__refused) or unknown (PVE holds no record of it): the page stops waiting and says why as
    「未保存」; the draft is an unsaved change again, with 「保存勾选」, and nothing more is asked."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    after = _submitted_untick_todo(api, t)
    asks = {"id": pending_save()[1]["request_id"]}
    until(lambda: api.answered("GET", "/api/selection/result") == [asks], "asked once after the 202: still queued")
    poll(t, api)
    until(lambda: api.answered("GET", "/api/selection/result") == [asks, asks], "asked again with the poll: still queued")
    pg.wait_for_selector(".foot >> text=已提交，正在等待 PVE 确认")
    if became == "saved":
        api.inject("GET", "/api/selection", DESKTOP_SEL, 200, after)
        _notes_without_todo(api)
    result_is(api, became)
    poll(t, api)
    if became == "saved":
        pg.wait_for_selector("#toast >> text=已保存")
        pg.wait_for_selector(".foot:not(.dirty) >> text=已选")
        t.row("todo.md").locator(".tag").wait_for()
        assert not t.row("todo.md").locator("input").is_checked() and "已提交" not in t.text(".foot")
        assert len(api.asked("GET", "/api/selection")) == 2, "PVE's selection is read once for it"
    else:
        why = (fixture("selection_result__refused")["response"]["body"]["refused"]["message"] if became == "refused"
               else "PVE 上没有这次提交的记录，请核对勾选后重新保存")
        pg.wait_for_selector(f"#toast .bad >> text=未保存：{why}")
        pg.wait_for_selector(".foot.dirty .btn.pri:not([disabled])")
        foot = t.text(".foot.dirty")
        assert "未保存：取消 1 项" in foot and "已提交" not in foot, foot
        assert not t.row("todo.md").locator("input").is_checked(), "the draft is kept"
        assert len(api.asked("GET", "/api/selection")) == 1, "nothing was saved: the selection is not read again"
    n = len(api.asked("GET", "/api/selection/result"))
    _handled(t, api)
    assert len(api.asked("GET", "/api/selection/result")) == n == 3, "that submission is settled: not asked again"


def test_a_refusal_that_comes_back_while_the_selection_is_read_keeps_the_draft(fake: Any, ui: Any) -> None:
    """The result of a pending save is neither asked for nor used while PVE's selection is being read.  After a 202
    (todo.md unticked) PVE refuses the submission.  The answer saying so is held back; 「刷新」 starts reading the
    selection (held back too); then the refusal comes back and one more poll is handled.  Nothing comes of either:
    the read would otherwise replace a draft the page had just called unsaved.  When the read answers (revision 8,
    as submitted) the result is asked again: 「未保存」 with PVE's reason, and the edit is still an unsaved change."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    _submitted_untick_todo(api, t)
    asks = {"id": pending_save()[1]["request_id"]}
    until(lambda: api.answered("GET", "/api/selection/result") == [asks], "asked once after the 202: still queued")
    result_is(api, "refused")
    late = api.hold("GET", "/api/selection/result", asks, once=True)
    poll(t, api)
    until(lambda: len(api.asked("GET", "/api/selection/result")) == 2, "asked with the poll; the answer is held back")
    read = api.hold("GET", "/api/selection", DESKTOP_SEL, once=True)
    pg.locator(".foot .btn", has_text="刷新").click()
    until(lambda: len(api.asked("GET", "/api/selection")) == 2, "the refresh is reading PVE's selection")
    late.set()
    until(lambda: len(api.answered("GET", "/api/selection/result")) == 2, "the refusal has gone back to the page")
    _handled(t, api)
    assert len(api.asked("GET", "/api/selection/result")) == 2, "not asked again while the selection is read"
    read.set()
    why = fixture("selection_result__refused")["response"]["body"]["refused"]["message"]
    pg.wait_for_selector(f"#toast .bad >> text=未保存：{why}")
    pg.wait_for_selector(".foot.dirty .btn.pri:not([disabled])")
    foot = t.text(".foot.dirty")
    assert "未保存：取消 1 项" in foot and "已提交" not in foot, foot
    assert not t.row("todo.md").locator("input").is_checked(), "the edit is still on the page"
    assert len(api.asked("GET", "/api/selection/result")) == 3, "asked once more after the read, then settled"


def test_a_question_still_unanswered_does_not_hold_up_the_next_one(fake: Any, ui: Any) -> None:
    """After a 202 (todo.md unticked) the answer to the question a poll asks is slow (held back).  The next poll asks
    again all the same and is told PVE refused the submission: 「未保存」 with PVE's reason, the draft kept.  The slow
    answer (refused as well by now) arrives later: that submission is settled, the page stays as it is and does not
    ask about it again."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    _submitted_untick_todo(api, t)
    asks = {"id": pending_save()[1]["request_id"]}
    until(lambda: api.answered("GET", "/api/selection/result") == [asks], "asked once after the 202: still queued")
    slow = api.hold("GET", "/api/selection/result", asks, once=True)
    poll(t, api)
    until(lambda: len(api.asked("GET", "/api/selection/result")) == 2, "asked with the poll; the answer is slow")
    result_is(api, "refused")
    poll(t, api)
    why = fixture("selection_result__refused")["response"]["body"]["refused"]["message"]
    pg.wait_for_selector(f"#toast .bad >> text=未保存：{why}")
    assert len(api.asked("GET", "/api/selection/result")) == 3, "asked again without waiting for the slow answer"
    slow.set()
    until(lambda: len(api.answered("GET", "/api/selection/result")) == 3, "the slow answer has gone back to the page")
    _handled(t, api)
    pg.wait_for_selector(".foot.dirty .btn.pri:not([disabled])")
    foot = t.text(".foot.dirty")
    assert "未保存：取消 1 项" in foot and "已提交" not in foot, foot
    assert not t.row("todo.md").locator("input").is_checked() and pg.locator(".dlg").count() == 0, "the draft is kept"
    assert len(api.asked("GET", "/api/selection/result")) == 3, "that submission is settled: not asked again"


def test_each_computer_waits_for_its_own_submission(fake: Any, ui: Any) -> None:
    """desktop and laptop each have a save PVE has not finished, under two ids.  The second 202 does not take the
    first one's place: back on desktop the footer still waits, with the draft as sent.  Then PVE refuses desktop's
    and saves laptop's: each computer is told its own outcome."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    _submitted_untick_todo(api, t)  # desktop, the fixtures' id
    asks = {"id": pending_save()[1]["request_id"]}
    until(lambda: api.answered("GET", "/api/selection/result") == [asks], "desktop's submission is asked for: still queued")
    other = "1797162300-fedcba9876543210"
    api.inject("POST", "/api/selection", fixture("selection_post__saved_laptop")["request"]["body"], *pending_save(other))
    result_is(api, "pending", other)
    pg.locator(".pcrow", has_text="laptop").click()  # no question: desktop's draft was submitted
    pg.wait_for_selector(".rows .trow >> text=music")
    t.row("music").locator("input").click()
    pg.locator(".foot .btn.pri").click()
    pg.wait_for_selector(".foot >> text=已提交，正在等待 PVE 确认")
    until(lambda: {"id": other} in api.answered("GET", "/api/selection/result"), "laptop's submission is asked for by its own id")
    pg.locator(".pcrow", has_text="desktop").click()
    pg.wait_for_selector(".foot >> text=已提交，正在等待 PVE 确认")
    until(lambda: api.answered("GET", "/api/selection/result").count(asks) == 2, "desktop's is asked for again on coming back")
    t.row("notes").locator(".nmb").click()
    assert not t.row("todo.md").locator("input").is_checked(), "desktop's draft is still what was sent"
    # PVE refuses desktop's submission and saves laptop's (revision 6, what was sent).
    result_is(api, "refused")
    result_is(api, "saved", other)
    saved = fixture("selection_post__saved_laptop")["response"]["body"]
    api.inject("GET", "/api/selection", {"source": "laptop"}, 200,
               {**fixture("selection_get__laptop")["response"]["body"], "revision": saved["revision"], "selection": saved["selection"]})
    poll(t, api)
    pg.wait_for_selector(f"#toast .bad >> text=未保存：{fixture('selection_result__refused')['response']['body']['refused']['message']}")
    pg.wait_for_selector(".foot.dirty .btn.pri:not([disabled])")
    assert "未保存：取消 1 项" in t.text(".foot.dirty")
    pg.locator(".pcrow", has_text="laptop").click()
    pg.locator(".dlg footer .btn", has_text="丢掉改动").click()  # desktop's draft is an unsaved change again
    pg.wait_for_selector("#toast >> text=已保存")
    pg.wait_for_selector(".rows .trow >> text=documents")
    assert "已提交" not in t.text(".foot") and pg.locator(".foot.dirty").count() == 0
    assert not t.row("music").locator("input").is_checked()


@pytest.mark.parametrize("pve", ["saved it", "did not save it"])
def test_a_save_whose_answer_never_comes_is_not_called_unsaved(fake: Any, ui: Any, pve: str) -> None:
    """The real save is sent and no answer comes within the page's 50 s: the page cannot know whether PVE has it,
    so it reads PVE's selection right away.  PVE saved it (revision 9, what was sent): 「已保存」, nothing unsaved.
    PVE still has revision 8: the draft stays an unsaved change with 「保存勾选」, and the page says it could not
    tell (not 「未保存：」, as for a refusal); if PVE saves it later, the page says the selection on PVE moved."""
    api = fake()
    t = ui(api.base)
    pg = t.pg
    dry, saved = (fixture(f"selection_post__{k}_notes_uncheck_todo")["request"]["body"] for k in ("dry_run", "saved"))
    gate = api.hold("POST", "/api/selection", saved, once=True)
    pg.wait_for_selector(".rows .trow >> text=notes")
    t.tree("notes").locator(".nmb").click()
    pg.wait_for_selector(".rows .trow >> text=todo.md")
    t.row("todo.md").locator("input").uncheck()
    pg.locator(".foot .btn.pri").click()
    until(lambda: api.selection_posts() == [dry, saved], "the real save is on its way")
    if pve == "saved it":
        api.inject("GET", "/api/selection", DESKTOP_SEL, 200, _pve_saved_untick_todo())
        _notes_without_todo(api)
    pg.clock.fast_forward(50_000)
    if pve == "saved it":
        pg.wait_for_selector("#toast >> text=已保存")
        pg.wait_for_selector(".foot:not(.dirty) >> text=已选")
        t.row("todo.md").locator(".tag").wait_for()
        assert "未保存" not in t.text("#toast") and not t.row("todo.md").locator("input").is_checked()
    else:
        pg.wait_for_selector("#toast .bad >> text=没有等到保存的回答（保险库页面的服务 50 秒内没有回答，请稍后再试），不确定 PVE 有没有保存")
        assert "未保存：" not in t.text("#toast")
        pg.wait_for_selector(".foot.dirty .btn.pri:not([disabled])")
        foot = t.text(".foot.dirty")
        assert "未保存：取消 1 项" in foot and "已提交" not in foot, foot
        assert not t.row("todo.md").locator("input").is_checked(), "the draft is kept"
        overview_says(api, overview_with(REV9))  # PVE got to it after all
        poll(t, api)
        pg.wait_for_selector(".notes >> text=PVE 上的勾选已更新。")
    assert api.asked("GET", "/api/selection/result") == [], "no id was given: there is no result to ask for"
    gate.set()  # PVE's answer, too late: the page no longer waits for it


def test_listings_are_read_again_when_a_round_applies_the_saved_selection(fake: Any, ui: Any) -> None:
    """A listing's 「已停止同步」 marks are worked out against the selection in use.  desktop has revision 9 saved
    (todo.md unticked) and revision 8 in use: todo.md is unticked and not marked.  A poll that brings nothing new
    for desktop reads no listing again.  Then a round brings revision 9 into use (the overview's applied_revision):
    the listings on screen are read again, once each, and todo.md is marked stopped."""
    api = fake()
    saved9 = {"desktop": {"selection": {"revision": 9, "applied_revision": 8, "pending_revision": 9}}}
    applied9 = {"desktop": {"selection": {"revision": 9, "applied_revision": 9, "pending_revision": None}}}
    overview_says(api, overview_with(saved9))
    api.inject("GET", "/api/selection", DESKTOP_SEL, 200, _pve_saved_untick_todo())
    before = fixture("live_ls__include_mode")["response"]["body"]
    todo = next(e for e in before["entries"] if e["name"] == "todo.md")
    todo.update(check="none")  # unticked in revision 9; revision 8, still in use, syncs it (sync_state stays active)
    todo.pop("stats", None)
    api.inject("GET", "/api/live/ls", NOTES, 200, before)
    t = ui(api.base)
    t.row("notes").locator(".nmb").click()
    t.row("todo.md").wait_for()
    assert not t.row("todo.md").locator("input").is_checked() and t.row("todo.md").locator(".tag").count() == 0

    def read() -> tuple[int, int]:
        asked = api.asked("GET", "/api/live/ls")
        return asked.count(ROOT), asked.count(NOTES)

    n = read()
    _handled(t, api, saved9)
    assert read() == n, "nothing new for desktop: no listing is read again"
    _notes_without_todo(api)
    overview_says(api, overview_with(applied9))
    poll(t, api)
    t.row("todo.md").locator(".tag").wait_for()
    assert not t.row("todo.md").locator("input").is_checked()
    until(lambda: read() == (n[0] + 1, n[1] + 1), "the root and notes are read again, once each")
    _handled(t, api, applied9)
    assert read() == (n[0] + 1, n[1] + 1)
