"""Real rounds after the page changed the rules of a unit (design §4.5, §5): no false file-drop alarm, deletions
after a re-check say they may come from the change, and the sizes, usage and applied selection the page shows.
The rig is the one in test_vault_page_rounds.py; split out so the two files run in parallel."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest

from conftest import CODE_VAULT_COMMON_PATH, SYSTEM_DIR, load_script_module, read_json
from test_vault_page_rounds import PageRig

cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_rule_change_rounds_test")


def _page_round(rig: PageRig, at: int, units: list[dict[str, Any]], base: int) -> dict[str, Any]:
    """Save `units` on the page (revision base + 1), run the round at `at`, return the host's status for the page.
    The page can save only once the computer's root is known (its first round, or its enrolment)."""
    globs = {"exclude": [], "keep_env": True, "respect_gitignore": True}
    res = rig.ask({"kind": "selection", "source": "desktop", "base_revision": base, "selection": {"globals": globs, "units": units}})
    assert res["revision"] == base + 1, res
    assert rig.rnd(at).returncode in (0, 1)
    return read_json(rig.web / "status" / "desktop.json")


def _reasons(status: dict[str, Any]) -> list[str]:
    return [a["reason"] for a in status["report"]["anomalies"]]


def test_unchecking_a_big_folder_is_not_reported_as_files_dropping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Design §4.5: rules that changed make the last file count meaningless; the excluded folder stays in the mirror."""
    rig = PageRig(tmp_path, monkeypatch, "code_vault_intake_sigs")
    data, mirror = rig.p["remote_data"], Path(rig.p["mountpoint"]) / "data"
    (data / "projects" / "big").mkdir(parents=True)
    (data / "projects" / "app.py").write_text("v0\n")
    for i in range(60):
        (data / "projects" / "big" / f"f{i:02d}.txt").write_text("x\n")
    assert rig.rnd(0).returncode == 0
    st = _page_round(rig, 1320, [{"path": "/data/projects", "include": None, "exclude": []}], 0)
    assert (st["report"]["status"], st["applied_revision"]) == ("backed_up", 1), _reasons(st)
    st = _page_round(rig, 2640, [{"path": "/data/projects", "include": None, "exclude": ["big/"]}], 1)
    assert (st["report"]["status"], _reasons(st), st["applied_revision"]) == ("backed_up", [], 2)
    assert len(list((mirror / "projects" / "big").iterdir())) == 60, "unchecked: stopped, the last version stays"
    (data / "projects" / "app.py").write_text("v1\n")
    assert rig.rnd(3960).returncode == 0
    st = read_json(rig.web / "status" / "desktop.json")
    assert (st["report"]["status"], _reasons(st)) == ("backed_up", []), "the new baseline holds"


def test_rechecking_a_folder_says_its_deletions_may_come_from_the_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Design §4.5 (non-blocking 1): the anomalies stay as they are, --max-delete stays, the reason says why.
    A second unit keeps the round partial (a round whose only unit hit --max-delete: the next test)."""
    rig = PageRig(tmp_path, monkeypatch, "code_vault_intake_settling")
    data, mirror = rig.p["remote_data"], Path(rig.p["mountpoint"]) / "data"
    (data / "projects" / "big").mkdir(parents=True)
    (data / "notes").mkdir()
    (data / "notes" / "todo.md").write_text("n\n")
    (data / "projects" / "app.py").write_text("v0\n")
    for i in range(60):
        (data / "projects" / "big" / f"f{i:02d}.txt").write_text("x\n")
    notes = {"path": "/data/notes", "include": None, "exclude": []}
    whole = {"path": "/data/projects", "include": None, "exclude": []}
    assert rig.rnd(0).returncode == 0
    assert _page_round(rig, 1320, [notes, whole], 0)["report"]["status"] == "backed_up"
    assert _page_round(rig, 2640, [notes, {**whole, "exclude": ["big/"]}], 1)["report"]["status"] == "backed_up"
    for f in (data / "projects" / "big").iterdir():
        f.unlink()                                     # deleted on the computer while unchecked
    st = _page_round(rig, 3960, [notes, whole], 2)     # checked again: rsync now deletes them from the mirror
    reasons = _reasons(st)
    assert st["report"]["status"] == "partial" and len(reasons) == 2, reasons
    assert all(r.endswith(cvc.SELECTION_CHANGED_NOTE) for r in reasons), reasons
    assert any("max_delete=50" in r for r in reasons), "--max-delete is unchanged"
    assert 0 < len(list((mirror / "projects" / "big").iterdir())) < 60, "the rest is deleted in later rounds"
    assert rig.rnd(5280).returncode == 0
    st = read_json(rig.web / "status" / "desktop.json")
    assert (st["report"]["status"], _reasons(st)) == ("backed_up", []), "the remaining deletions settle without alarm"
    assert not list((mirror / "projects" / "big").iterdir())
    for i in range(30):                                # deletions with unchanged rules: no such note
        (data / "projects" / f"tmp{i:02d}.txt").write_text("t\n")
    assert rig.rnd(6600).returncode == 0
    for i in range(30):
        (data / "projects" / f"tmp{i:02d}.txt").unlink()
    assert rig.rnd(7920).returncode == 1, "the host exits 1 on anomalies"
    reasons = _reasons(read_json(rig.web / "status" / "desktop.json"))
    assert reasons and not any(cvc.SELECTION_CHANGED_NOTE in r for r in reasons), reasons


@pytest.mark.parametrize("added", [False, True], ids=["nothing_added", "240_added"])
@pytest.mark.parametrize("extra_uncheck", [False, True], ids=["rules_unchanged", "another_file_unchecked"])
def test_deletions_are_judged_against_the_selection_not_the_stopped_content(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra_uncheck: bool, added: bool) -> None:
    """Decision #22 (reviewer S4) with real rsync.  240 unchecked files keep their last version in the mirror; the
    selection then backs up 26 entries.  24 of them go on the computer.  Whether or not another file is unchecked in
    the same round, that is a deletion over the threshold (20): the stopped content never raises it.  When the rules
    changed only the file-count drop is not judged.  Before: the extra uncheck measured the threshold against the 267
    entries in the mirror (53) and the round was a clean backed_up, the new baseline.

    Decision #22 continued (review batch 2r): the deletions are measured against what the current scope held before
    the round, in one way whether the rules changed or not (rsync's filtered --stats: after - created + deleted), so
    240 files created in the same round do not count.  Before: with the extra uncheck the base was after + deleted
    (266, threshold 53) and the round was a clean backed_up; with unchanged rules it warned."""
    rig = PageRig(tmp_path, monkeypatch, f"code_vault_intake_deletions_{extra_uncheck}_{added}")
    data, mirror = rig.p["remote_data"], Path(rig.p["mountpoint"]) / "data"
    for i in range(240):
        (data / "notes" / "big").mkdir(parents=True, exist_ok=True)
        (data / "notes" / "big" / f"f{i:03d}.txt").write_text("x\n")
    for i in range(23):
        (data / "notes" / "keep").mkdir(parents=True, exist_ok=True)
        (data / "notes" / "keep" / f"k{i:02d}.txt").write_text("k\n")
    for name in ("a.txt", "b.txt"):
        (data / "notes" / name).write_text("n\n")
    (data / "projects").mkdir(exist_ok=True)
    (data / "projects" / "app.py").write_text("v0\n")          # the computer's own config backs up projects
    notes = {"path": "/data/notes", "include": None, "exclude": []}
    assert rig.rnd(0).returncode == 0
    assert _page_round(rig, 1320, [notes], 0)["report"]["status"] == "backed_up"
    st = _page_round(rig, 2640, [{**notes, "exclude": ["big/"]}], 1)
    assert (st["report"]["status"], _reasons(st)) == ("backed_up", []), "unchecking is not a drop"
    assert len(list((mirror / "notes" / "big").iterdir())) == 240, "the last version stays"
    for f in (data / "notes" / "keep").iterdir():
        f.unlink()
    (data / "notes" / "keep").rmdir()
    for i in range(240 if added else 0):
        (data / "notes" / "new").mkdir(exist_ok=True)
        (data / "notes" / "new" / f"n{i:03d}.txt").write_text("new\n")
    st = _page_round(rig, 3960, [{**notes, "exclude": ["a.txt", "big/"] if extra_uncheck else ["big/"]}], 2)
    reasons = _reasons(st)
    assert st["report"]["status"] == "partial", reasons
    deleted = [r for r in reasons if "删除 24 个" in r and "阈值 20" in r]
    assert len(deleted) == 1, reasons
    assert deleted[0].endswith(cvc.SELECTION_CHANGED_NOTE) is extra_uncheck
    assert any("降幅" in r for r in reasons) is (not extra_uncheck and not added), "changed rules: no drop check"
    assert len(list((mirror / "notes" / "big").iterdir())) == 240


def test_files_back_within_the_threshold_make_the_next_round_clean_and_move_the_baseline(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review batch 2rr S4: the deletion alarm uses this round's base (decision #22 continued), the file-count drop
    the last clean round's count (prev_files, design §4.5); one rule, two bases.  The review's four rounds with real
    rsync and unchanged rules: 300 files, 50 gone (both alarms, threshold 30), 21 back (271: down 29 from 300, within
    the drop threshold 30), unchanged.  Before: the drop was measured against this round's base (250, threshold 25;
    then 271, 27), so the last two rounds stayed partial and the baseline never moved from 300."""
    rig = PageRig(tmp_path, monkeypatch, "code_vault_intake_recovery")
    data = rig.p["remote_data"]
    batch, elsewhere = data / "batch", data / "elsewhere"
    batch.mkdir()
    elsewhere.mkdir()
    for i in range(300):
        (batch / f"{i:03d}").write_text("same\n")
    (data / "projects" / "app.py").write_text("v0\n")          # the computer's own config backs up projects

    def baseline() -> int:
        return read_json(rig.p["sync_state"])["dir_file_counts"]["/data/batch"]

    assert rig.rnd(0).returncode == 0
    st = _page_round(rig, 1320, [{"path": "/data/batch", "include": None, "exclude": []}], 0)
    assert (st["report"]["status"], _reasons(st), baseline()) == ("backed_up", [], 300)
    for i in range(50):
        (batch / f"{i:03d}").rename(elsewhere / f"{i:03d}")
    assert rig.rnd(2640).returncode == 1
    st = read_json(rig.web / "status" / "desktop.json")
    assert (st["report"]["status"], baseline()) == ("partial", 300)
    assert _reasons(st) == ["本轮删除 50 个文件，超过阈值 30", "文件总数由 300 降至 250，降幅超过阈值 30"]
    for i in range(21):
        (elsewhere / f"{i:03d}").rename(batch / f"{i:03d}")
    for at in (3960, 5280):
        assert rig.rnd(at).returncode == 0, at
        st = read_json(rig.web / "status" / "desktop.json")
        assert (st["report"]["status"], _reasons(st), baseline()) == ("backed_up", [], 271), at


def _f3d0b72_common() -> Any:
    """f3d0b72's code_vault_common (the computers keep that agent): its report validator decides what they accept."""
    top = subprocess.run(["git", "-C", str(SYSTEM_DIR), "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                         check=True).stdout.strip()
    src = subprocess.run(["git", "-C", top, "show", "f3d0b72:system/code_vault_common.py"], capture_output=True,
                         check=True).stdout
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "code_vault_common.py"
        path.write_bytes(src)
        return load_script_module(path, "f3d0b72_common_for_reports")


def test_a_round_whose_only_unit_hit_max_delete_is_failed_and_its_report_says_why(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Coordinator ruling (subtask 2): such a round stays failed and --max-delete keeps protecting the mirror, but the
    report now carries the unit's anomalies (with the selection-change note), not only "container sync failed (exit
    code 1)".  Before: run_container_sync dropped the whole result of a non-zero exit."""
    rig = PageRig(tmp_path, monkeypatch, "code_vault_intake_single_max_delete")
    data, mirror = rig.p["remote_data"], Path(rig.p["mountpoint"]) / "data"
    (data / "projects" / "big").mkdir(parents=True)
    (data / "projects" / "app.py").write_text("v0\n")
    for i in range(60):
        (data / "projects" / "big" / f"f{i:02d}.txt").write_text("x\n")
    whole = {"path": "/data/projects", "include": None, "exclude": []}
    assert rig.rnd(0).returncode == 0
    assert _page_round(rig, 1320, [whole], 0)["report"]["status"] == "backed_up"
    assert _page_round(rig, 2640, [{**whole, "exclude": ["big/"]}], 1)["report"]["status"] == "backed_up"
    for f in (data / "projects" / "big").iterdir():
        f.unlink()
    st = _page_round(rig, 3960, [whole], 2)
    rep = st["report"]
    reasons = _reasons(st)
    assert (rep["status"], rep["ok"], st["applied_revision"]) == ("failed", False, 2), rep
    assert reasons and all(r.endswith(cvc.SELECTION_CHANGED_NOTE) for r in reasons), reasons
    assert any("max_delete=50" in r for r in reasons) and {a["dir"] for a in rep["anomalies"]} == {"/data/projects"}
    assert rep["errors"] == ["container sync failed (exit code 1)"], rep["errors"]
    assert 0 < len(list((mirror / "projects" / "big").iterdir())) < 60, "--max-delete still stopped the deletions"
    assert _f3d0b72_common().validate_vault_report(rep, expected_source="desktop")[1] is None, "the computers accept it"
    assert rig.rnd(5280).returncode == 0
    st = read_json(rig.web / "status" / "desktop.json")
    assert (st["report"]["status"], _reasons(st), st["applied_revision"]) == ("backed_up", [], 3)
    assert not list((mirror / "projects" / "big").iterdir())


def test_the_page_gets_the_sizes_the_usage_and_the_applied_selection_from_the_round(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Design §5 with decision #23: a unit's size is its rsync --stats (what is backed up), an included file's is read
    from the mirror (lstat), an included folder has none in phase 1 ("—" on the page).  Review S7: unchecking a file
    inside an included folder keeps it in the mirror as its last version; the sizes only count what is backed up.
    Before: the folder was walked in the mirror and still counted the unchecked file, more than its whole unit."""
    rig = PageRig(tmp_path, monkeypatch, "code_vault_intake_sizes")
    data = rig.p["remote_data"]
    files = {"projects/app.py": 10, "projects/lib/util.py": 25, "projects/node_modules/m.js": 1000,
             "notes/todo.md": 7, "notes/plan/a.md": 30, "notes/plan/b.md": 40, "notes/other.txt": 500}
    for rel, size in files.items():
        (data / rel).parent.mkdir(parents=True, exist_ok=True)
        (data / rel).write_text("x" * size)
    units = [{"path": "/data/notes", "include": ["plan/", "todo.md"], "exclude": []},
             {"path": "/data/projects", "include": None, "exclude": ["node_modules/"]}]
    assert rig.rnd(0).returncode == 0
    st = _page_round(rig, 1320, units, 0)
    assert st["report"]["status"] == "backed_up", _reasons(st)
    at = st["last_round"]["at"]
    assert st["selected_sizes"] == {
        "/data/notes": {"bytes": 77, "files": 3, "at": at},
        "/data/notes/todo.md": {"bytes": 7, "files": 1, "at": at}, "/data/projects": {"bytes": 35, "files": 2, "at": at}}
    assert st["applied_selection"] == cvc.canonical_selection(
        {"globals": {"exclude": [], "keep_env": True, "respect_gitignore": True}, "units": units}, root="/data")[0]
    usage = st["vault_usage"]
    assert usage["quota"] > 0 and usage["used"] >= 0 and usage["at"] == at, usage
    less = [{**units[0], "exclude": ["plan/b.md"]}, units[1]]
    st = _page_round(rig, 2640, less, 1)
    at = st["last_round"]["at"]
    assert (Path(rig.p["mountpoint"]) / "data" / "notes" / "plan" / "b.md").is_file(), "the last version stays"
    assert st["selected_sizes"] == {
        "/data/notes": {"bytes": 37, "files": 2, "at": at},
        "/data/notes/todo.md": {"bytes": 7, "files": 1, "at": at}, "/data/projects": {"bytes": 35, "files": 2, "at": at}}


def test_a_size_not_measured_this_round_keeps_its_last_value_while_it_is_selected() -> None:
    snap = load_script_module(SYSTEM_DIR / "code-vault-snap", "code_vault_snap_sizes")
    previous = {"/data/a": {"bytes": 5, "files": 1, "at": "T1"}, "/data/b": {"bytes": 7, "files": 2, "at": "T1"},
                "/data/gone": {"bytes": 9, "files": 3, "at": "T1"}}
    merged = snap.merge_selected_sizes(previous, {"/data/a": {"bytes": 6, "files": 1}}, {"/data/a", "/data/b"}, "T2")
    assert merged == {"/data/a": {"bytes": 6, "files": 1, "at": "T2"}, "/data/b": {"bytes": 7, "files": 2, "at": "T1"}}
    host_input = cvc.host_input_bytes({"selection": {"globals": {}, "units": [
        {"path": "/data/n", "include": ["plan/", "todo.md"], "exclude": []}, {"path": "/data/p", "include": None, "exclude": []}]}})
    assert snap.selected_paths({"dirs": ["/data/n", "/data/p"]}, host_input) == {
        "/data/n", "/data/n/todo.md", "/data/p"}, "decision #23: an included folder has no size in phase 1"
    assert snap.selected_paths({"dirs": ["/data/p"]}, None) == {"/data/p"}


def test_the_status_for_the_page_stays_within_its_bound_and_is_never_overwritten_blind(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review S6: the status file is written within cvc.MAX_WEB_FILE_BYTES (what the gate reads); the optional sizes
    give way first (included files, then units) and the rest is kept.  A status that cannot be read (here: over the
    bound, as an older version could leave it) is an error and stays as it is.  Before: it was read as {} and
    overwritten, losing effective_config, last_round and vault_usage."""
    web = tmp_path / "web"
    (web / "status").mkdir(parents=True)
    monkeypatch.setenv("CODE_VAULT_WEB_DIR", str(web))
    snap = load_script_module(SYSTEM_DIR / "code-vault-snap", "code_vault_snap_status_bound")
    deep = "/data/" + "/".join(["d" * 200] * 10)
    eff = {"dirs": [deep], "root": "/data"}
    assert snap.publish_web_status("desktop", effective_config=eff, last_round={"at": "T", "outcome": "synced"},
                                   vault_usage={"used": 1, "quota": 2, "stop_percent": 90, "at": "T"}) is None
    many = {f"{deep}/f{i:04d}.txt": {"bytes": 1, "files": 1, "at": "T"} for i in range(250)}
    sizes = {deep: {"bytes": 250, "files": 250, "at": "T"}, **many}
    assert len(cvc.json_file_bytes({"selected_sizes": sizes})) > cvc.MAX_WEB_FILE_BYTES
    assert snap.publish_web_status("desktop", selected_sizes=sizes) is None
    path = web / "status" / "desktop.json"
    st = read_json(path)
    assert path.stat().st_size <= cvc.MAX_WEB_FILE_BYTES
    assert st["selected_sizes"] == {deep: sizes[deep]}, "included files' sizes go first, the unit's stays"
    assert st["effective_config"] == eff and st["last_round"]["outcome"] == "synced" and st["vault_usage"]["used"] == 1

    path.write_bytes(b'{"source": "desktop", "pad": "' + b"x" * cvc.MAX_WEB_FILE_BYTES + b'"}')
    before = path.read_bytes()
    err = snap.publish_web_status("desktop", last_round={"at": "T2", "outcome": "synced"})
    assert err is not None and "unreadable" in err and path.read_bytes() == before

    # Review N2: reading it says which of the two it is, with the reason; only a missing one is empty.
    assert snap.read_web_status("laptop") == ({}, None), "nothing published yet"
    status, why = snap.read_web_status("desktop")
    assert status is None and why is not None and "exceeds" in why and str(path) in why
    (web / "status" / "studio.json").mkdir()
    status, why = snap.read_web_status("studio")
    assert status is None and why is not None and "not a regular file" in why
    assert snap.publish_web_status("studio", last_round={"at": "T2", "outcome": "synced"}) == \
        f"cannot publish status of studio for the PVE page: the current one is unreadable ({why}); left as it is"


def test_the_sizes_never_make_a_round_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review S6 with real rsync: a legal selection (a deep unit including 170 files, a few KB) whose sizes would not fit
    in the sync result (256 KiB).  The round backs up as usual; the unit keeps its size, the included files' sizes give
    way (the page shows "—").  Before: "sync result exceeded 262144 bytes hard limit", the round failed although the
    files were already in the mirror."""
    rig = PageRig(tmp_path, monkeypatch, "code_vault_intake_dense")
    data, mirror = rig.p["remote_data"], Path(rig.p["mountpoint"]) / "data"
    deep = "/".join(["d" * 200] * 8)
    names = [f"f{i:03d}" for i in range(170)]
    (data / deep).mkdir(parents=True)
    for name in names:
        (data / deep / name).write_text("x")
    (data / "projects").mkdir(exist_ok=True)
    (data / "projects" / "app.py").write_text("v0\n")
    unit = {"path": f"/data/{deep}", "include": names, "exclude": []}
    assert len(json.dumps({u: {"bytes": 1, "files": 1} for u in (f"{unit['path']}/{n}" for n in names)})) > 256 * 1024
    assert rig.rnd(0).returncode == 0
    st = _page_round(rig, 1320, [unit], 0)
    assert (st["report"]["status"], _reasons(st), st["applied_revision"]) == ("backed_up", [], 1)
    assert all((mirror / deep / name).is_file() for name in names)
    assert st["selected_sizes"] == {unit["path"]: {"bytes": 170, "files": 170, "at": st["last_round"]["at"]}}
