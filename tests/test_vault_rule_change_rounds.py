"""Real rounds after the page changed the rules of a unit (design §4.5, §5): no false file-drop alarm, deletions
after a re-check say they may come from the change, and the sizes, usage and applied selection the page shows.
The rig is the one in test_vault_page_rounds.py; split out so the two files run in parallel."""

from __future__ import annotations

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
    """Design §5: a unit's size is its rsync --stats (what is backed up), an include item's is read from the mirror."""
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
        "/data/notes": {"bytes": 77, "files": 3, "at": at}, "/data/notes/plan": {"bytes": 70, "files": 2, "at": at},
        "/data/notes/todo.md": {"bytes": 7, "files": 1, "at": at}, "/data/projects": {"bytes": 35, "files": 2, "at": at}}
    assert st["applied_selection"] == cvc.canonical_selection(
        {"globals": {"exclude": [], "keep_env": True, "respect_gitignore": True}, "units": units}, root="/data")[0]
    usage = st["vault_usage"]
    assert usage["quota"] > 0 and usage["used"] >= 0 and usage["at"] == at, usage


def test_a_size_not_measured_this_round_keeps_its_last_value_while_it_is_selected() -> None:
    snap = load_script_module(SYSTEM_DIR / "code-vault-snap", "code_vault_snap_sizes")
    previous = {"/data/a": {"bytes": 5, "files": 1, "at": "T1"}, "/data/b": {"bytes": 7, "files": 2, "at": "T1"},
                "/data/gone": {"bytes": 9, "files": 3, "at": "T1"}}
    merged = snap.merge_selected_sizes(previous, {"/data/a": {"bytes": 6, "files": 1}}, {"/data/a", "/data/b"}, "T2")
    assert merged == {"/data/a": {"bytes": 6, "files": 1, "at": "T2"}, "/data/b": {"bytes": 7, "files": 2, "at": "T1"}}
    host_input = cvc.host_input_bytes({"selection": {"globals": {}, "units": [
        {"path": "/data/n", "include": ["plan/", "todo.md"], "exclude": []}, {"path": "/data/p", "include": None, "exclude": []}]}})
    assert snap.selected_paths({"dirs": ["/data/n", "/data/p"]}, host_input) == {
        "/data/n", "/data/n/plan", "/data/n/todo.md", "/data/p"}
    assert snap.selected_paths({"dirs": ["/data/p"]}, None) == {"/data/p"}
