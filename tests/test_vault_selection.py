"""v2 勾选规范形和原因码（code_vault_common）：纯函数部分。

真实 rsync 的往返测试（通配符转义、include 模式）随勾选模型一起做；这里只守住规范形的校验、
编译出来的规则文本，以及原因码从容器到报告的固定格式。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from conftest import CODE_VAULT_COMMON_PATH, load_script_module

cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_selection_test")
VECTORS_PATH = Path(__file__).parent / "fixtures" / "selection_vectors.json"
VECTORS_MAKER = Path(__file__).parent / "fixtures" / "make_selection_vectors.py"
VECTORS = json.loads(VECTORS_PATH.read_text(encoding="utf-8"))
TOGGLE = {v["name"]: v for v in VECTORS["toggle"]}
GLOBALS = {"exclude": ["node_modules/", "*.tmp"], "keep_env": True, "respect_gitignore": True}


def _sel(*units: dict[str, Any], globals_: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"globals": dict(globals_ or GLOBALS), "units": list(units)}


def _unit(path: str, exclude: list[str] | None = None, include: Any = None) -> dict[str, Any]:
    return {"path": path, "include": include, "exclude": exclude or []}


def test_a_valid_selection_comes_back_unchanged() -> None:
    raw = _sel(_unit("/data/docs"), _unit("/data/notes", ["plan/old/"], include=["plan/", "todo.md"]),
               _unit("/data/projects", ["a[1].log", "old/", "x/y/z.txt"]), globals_={**GLOBALS, "exclude": ["*.tmp", "node_modules/"]})
    clean, code, msg = cvc.canonical_selection(raw, root="/data")
    assert (code, msg) == (None, None)
    assert clean == raw, "names are stored raw: no escaping, no leading '/'"


def test_order_is_normalised_to_code_points() -> None:
    raw = _sel(_unit("/data/projects", ["old/", "a[1].log", "B.txt"]), _unit("/data/notes", include=["todo.md", "plan/"]),
               globals_={**GLOBALS, "exclude": ["node_modules/", "*.tmp"]})
    clean, code, _msg = cvc.canonical_selection(raw, root="/data")
    assert code is None and clean == _sel(_unit("/data/notes", include=["plan/", "todo.md"]),
                                          _unit("/data/projects", ["B.txt", "a[1].log", "old/"]),
                                          globals_={**GLOBALS, "exclude": ["*.tmp", "node_modules/"]})
    assert cvc.canonical_selection(clean, root="/data")[0] == clean, "canonical form is a fixed point"


@pytest.mark.parametrize("raw, code", [
    (_sel(), "last_unit"),
    (_sel(_unit("/etc")), "invalid"),                                   # outside the root
    (_sel(_unit("/data")), "invalid"),                                  # the root itself
    (_sel(_unit("/data/a"), _unit("/data/a/b")), "invalid"),            # overlapping units
    (_sel(_unit("/data/a*")), "invalid"),                               # wildcard in a unit path
    (_sel(_unit("/data", include=["README.md"])), "root_level_file"),  # a single file directly in the root
    (_sel(_unit("/data/a", include=["x/y.txt"])), "nested_unit"),       # two levels of include (phase 2)
    (_sel(_unit("/data/a", include=["x/y/"])), "nested_unit"),
    (_sel(_unit("/data/a", include=[])), "invalid"),                    # an empty include: remove the unit instead
    (_sel(_unit("/data/a", include=["x", "x"])), "invalid"),
    (_sel(_unit("/data/a", include="x")), "invalid"),
    (_sel(_unit("/data/a", include=["./x"])), "invalid"),
    (_sel(_unit("/data/a", ["x/"], include=["x/"])), "invalid"),        # included and excluded at once
    (_sel(_unit("/data/a", ["x"], include=["x/"])), "invalid"),
    (_sel(_unit("/data/a", ["/abs"])), "invalid"),                      # unit excludes are relative
    (_sel(_unit("/data/a", ["../up"])), "invalid"),
    (_sel(_unit("/data/a", ["a//b"])), "invalid"),
    (_sel(_unit("/data/a", ["bad\nname"])), "invalid"),
    (_sel(_unit("/data/a", ["x", "x"])), "invalid"),
    (_sel(_unit("/data/a"), globals_={**GLOBALS, "exclude": ["/build/"]}), "invalid"),   # anchored global
    (_sel(_unit("/data/a"), globals_={**GLOBALS, "keep_env": "yes"}), "invalid"),
    (_sel(_unit("/data/a"), globals_={"exclude": [], "keep_env": True}), "invalid"),
    ({"globals": GLOBALS, "units": [_unit("/data/a")], "revision": 3}, "invalid"),     # no extra keys
    ({"globals": GLOBALS, "units": [{"path": "/data/a", "include": None, "exclude": [], "keep_all_days": 1}]}, "invalid"),
])
def test_invalid_selections_are_refused_with_a_code(raw: dict[str, Any], code: str) -> None:
    clean, got, msg = cvc.canonical_selection(raw, root="/data")
    assert clean is None and got == code and msg


BACKSLASH_UNIT_ZH = "名字里有反斜杠（\\）的文件夹不能单独作为备份单元，可以勾选它的上一层：/data/b\\s"


def test_a_unit_path_with_a_backslash_is_refused_and_names_inside_a_unit_are_not() -> None:
    """Decision #24: the backup names its unit path on the computer's rrsync command line, where a backslash is read
    differently by rsync versions (tests/test_vault_live.py); a name inside a unit goes into a filter rule
    (rsync_literal) and stays allowed.  The computer's own folder list is refused the same way, with the same words:
    an old config with such a folder fails loudly and is never skipped."""
    clean, code, msg = cvc.canonical_selection(_sel(_unit("/data/b\\s")), root="/data")
    assert (clean, code) == (None, "invalid") and cvc.reason_zh(msg) == BACKSLASH_UNIT_ZH
    clean, code, _msg = cvc.canonical_selection(_sel(_unit("/data/a", ["x\\y/"], include=["b\\s/", "z"])), root="/data")
    assert code is None and clean is not None and clean["units"][0]["exclude"] == ["x\\y/"]
    assert cvc.toggle_selection(_sel(_unit("/data/a")), "/data/b\\s", is_dir=True, on=True, root="/data") == (None, "invalid")
    assert cvc.toggle_selection(_sel(_unit("/data/a")), "/data/b\\s/f.txt", is_dir=False, on=True,
                                root="/data") == (None, "invalid")
    done, err = cvc.toggle_selection(_sel(_unit("/data/a")), "/data/a/b\\s", is_dir=True, on=False, root="/data")
    assert err is None and done is not None and done["units"][0]["exclude"] == ["b\\s/"]
    vault, err = cvc.validate_vault_config({"root": "/data", "dirs": ["/data/a", "/data/b\\s"], "exclude": []})
    assert vault is None and cvc.reason_zh(err) == BACKSLASH_UNIT_ZH


@pytest.mark.parametrize("name, literal", [
    ("plain.txt", "plain.txt"),
    ("back\\slash", "back\\slash"),            # no wildcard: rsync does not read '\' as an escape
    ("a[1].txt", "a\\[1\\].txt"),
    ("*.txt", "\\*.txt"),
    ("a?b", "a\\?b"),
    ("m\\[x]", "m\\\\\\[x\\]"),
    ("**", "\\*\\*"),
])
def test_rsync_literal_escapes_once_and_only_when_needed(name: str, literal: str) -> None:
    assert cvc.rsync_literal(name) == literal


def test_unit_rules_are_anchored_at_the_unit_and_keep_the_directory_slash() -> None:
    rules = cvc.unit_filter_rules(_unit("/data/p", ["old/", "a[1].log", "x/y z/"]))
    assert rules == ["- /old/", "- /a\\[1\\].log", "- /x/y z/"]
    assert cvc.unit_filter_rules(_unit("/data/n", ["plan/old/"], include=["plan/", "b[1].md"])) == [
        "+ /plan/", "- /b\\[1\\].md/", "+ /b\\[1\\].md", "- /*", "- /plan/old/"], \
        "include mode: listed top-level items, strictly typed (decision #19), then the rest of the top level is out"
    assert cvc.unit_filter_rules(_unit("/data/n", [], include=["x", "x/"])) == ["+ /x/", "- /x/", "+ /x", "- /*"], \
        "folders first: including both the folder x and a file x keeps both"
    vault = {"keep_env": True, "exclude": ["node_modules/"], "respect_gitignore": True, "dir_excludes": {"/data/p": ["pc/"]}}
    # Decision #18: what the user unchecked comes first (rsync: first match wins), then keep_env, then the rest.
    assert cvc.build_rsync_filter_args(vault, "/data/p", rules) == [
        "--filter=- /old/", "--filter=- /a\\[1\\].log", "--filter=- /x/y z/", "--filter=+ .env", "--filter=+ .env.*",
        "--filter=- node_modules/", "--filter=- .pp/tmp/", "--filter=- .pp/gate/", "--filter=- .pp/logs/",
        "--filter=- .pp/cache/", "--filter=+ .pp/***", "--filter=:- .gitignore"], \
        "unit rules replace the computer's dir_excludes; .pp/ comes before .gitignore (decision #45)"


def test_selection_vault_takes_only_identity_and_schedule_from_the_computer() -> None:
    pc = {"source_name": "desktop", "root": "/data", "dirs": ["/data/pc-only"], "exclude": ["pc/"], "dir_excludes": {},
          "keep_env": True, "respect_gitignore": False, "every_minutes": 20}
    sel, _c, _m = cvc.canonical_selection(_sel(_unit("/data/p", ["old/"]), globals_={**GLOBALS, "keep_env": False}),
                                          root="/data")
    vault, err = cvc.selection_vault(pc, sel, root="/data")
    assert err is None and vault == {
        "source_name": "desktop", "root": "/data", "dirs": ["/data/p"], "exclude": sorted(GLOBALS["exclude"]), "dir_excludes": {},
        "keep_env": False, "respect_gitignore": True, "every_minutes": 20}


def test_reason_codes_are_fixed_words_and_reach_the_report_in_one_format() -> None:
    errors = ["plain text first", cvc.tag_sync_error("config_auth", "SSH authentication/protocol failure (rc=1): x"),
              cvc.tag_sync_error("mirror_prep", "y")]
    assert cvc.first_sync_error_code(errors) == "config_auth"
    assert cvc.first_sync_error_code(["[made_up] z"]) is None
    with pytest.raises(ValueError):
        cvc.tag_sync_error("made_up", "z")
    for code, text in cvc.SYNC_ERROR_CODES.items():
        assert cvc.reason_zh(f"container sync failed (exit code 1): {code}") == f"同步容器执行失败（退出码 1）：{text}"
    assert cvc.reason_zh("container sync failed (exit code 1)") == "同步容器执行失败（退出码 1）"


@pytest.mark.parametrize("path, sensitive", [
    (".env", True), ("/data/app/.ENV", True), ("app/.env.local", True), ("deploy/server.pem", True), ("tls.key", True),
    ("id_rsa", True), ("id_rsa.pub", True), ("id_ed25519", True), ("cert.p12", True), (".netrc", True), (".pgpass", True),
    (".git-credentials", True), (".npmrc", True), (".pypirc", True), ("vault.kdbx", True), ("credentials.json", True),
    ("credentials-prod.json", True),
    ("env", False), ("my.env", False), (".envrc", False), ("app.py", False), ("keys/", False), ("credentials.txt", False),
    ("/data/.env/notes.txt", False),
])
def test_the_sensitive_name_list_is_matched_on_the_file_name(path: str, sensitive: bool) -> None:
    assert cvc.is_sensitive_name(path) is sensitive


# ---- page operations (design §4.3) and what a selection covers (§4.4) ----------------------------
# The cases live in tests/fixtures/make_selection_vectors.py; the JSON is what common computes for them.

def test_the_selection_vectors_are_exactly_what_common_computes(tmp_path: Path) -> None:
    out = tmp_path / "vectors.json"
    subprocess.run([sys.executable, "-I", str(VECTORS_MAKER), str(out)], check=True, capture_output=True)
    assert out.read_text(encoding="utf-8") == VECTORS_PATH.read_text(encoding="utf-8"), \
        "regenerate: python3 -I tests/fixtures/make_selection_vectors.py tests/fixtures/selection_vectors.json"


def _units(name: str) -> list[tuple[str, Any, list[str]]]:
    v = TOGGLE[name]
    assert v["error"] is None, v
    return [(u["path"], u["include"], u["exclude"]) for u in v["result"]["units"]]


def _notices(name: str) -> list[tuple[str, str, list[str]]]:
    return [(n["code"], n["path"], n["affected"]) for n in TOGGLE[name]["notices"]]


def test_checking_a_folder_takes_in_the_units_below_it() -> None:
    assert _units("check_folder_absorbs_units") == [("/data/music", None, []), ("/data/work", None, [])]
    assert _notices("check_folder_absorbs_units") == [("absorbs_excludes", "/data/work", ["/data/work/site"])]


def test_checking_a_file_merges_only_direct_child_units_and_rebases_their_excludes() -> None:
    assert _units("check_file_merges_direct_children") == [
        ("/data/music", None, []), ("/data/work", ["README.md", "api/", "site/"], ["site/tmp/"])]
    assert _notices("check_file_merges_direct_children") == [
        ("merge_gitignore", "/data/work", ["/data/work/api", "/data/work/site"])]
    assert _units("check_file_new_include_unit") == [("/data/docs", None, []), ("/data/misc", ["a.txt"], [])]
    for name, code in (("check_file_nested_unit", "nested_unit"), ("check_file_include_child_nested", "nested_unit"),
                       ("check_root_level_file", "root_level_file"), ("check_the_root", "invalid"),
                       ("check_outside_the_root", "invalid"), ("check_folder_with_wildcard_name", "invalid"),
                       ("uncheck_last_unit", "last_unit")):
        assert (TOGGLE[name]["result"], TOGGLE[name]["error"], TOGGLE[name]["notices"]) == (None, code, []), name


def test_rechecking_an_unchecked_item_or_anything_in_it_restores_all_of_it() -> None:
    restored = [("/data/docs", None, []), ("/data/notes", ["plan/", "todo.md"], ["plan/old/"]),
                ("/data/projects", None, ["a[1].log", "app/cache/"])]
    for name in ("recheck_excluded_folder", "recheck_inside_excluded_folder"):
        assert _units(name) == restored, name
        assert _notices(name) == [("restore_deletes", "/data/projects/old", [])], name
    assert _notices("recheck_excluded_file_with_wildcard") == [("restore_deletes", "/data/projects/a[1].log", [])]
    assert _units("check_partly_checked_unit")[2] == ("/data/projects", None, [])
    assert _units("include_recheck_inside")[1] == ("/data/notes", ["plan/", "todo.md"], [])


def test_in_include_mode_checking_inside_a_folder_adds_the_whole_folder() -> None:
    for name in ("include_add_inside_folder", "include_add_folder"):
        assert _units(name)[1] == ("/data/notes", ["archive/", "plan/", "todo.md"], ["plan/old/"]), name
        assert _notices(name) == [("adds_whole", "/data/notes/archive", [])], name
    assert _units("include_add_file")[1] == ("/data/notes", ["b.md", "plan/", "todo.md"], ["plan/old/"])
    assert _notices("include_add_file") == []


def test_unchecking_adds_one_raw_exclude_or_drops_an_include_item_or_a_unit() -> None:
    assert _units("uncheck_folder_in_unit")[2] == ("/data/projects", None, ["a[1].log", "app/cache/", "build/", "old/"])
    assert _units("uncheck_file_in_unit")[2][2] == ["a[1].log", "app/cache/", "old/", "x.log"]
    assert _units("uncheck_wildcard_file_in_unit")[2][2] == ["a[1].log", "app/cache/", "b[2]*.log", "old/"]
    assert _units("uncheck_folder_with_excludes_inside")[2][2] == ["a[1].log", "app/", "old/"]
    assert _units("uncheck_include_item")[1] == ("/data/notes", ["todo.md"], [])
    assert _units("uncheck_last_include_item") == [("/data/docs", None, [])]
    assert _units("uncheck_inside_include_item")[1] == ("/data/notes", ["plan/", "todo.md"], ["plan/a.md", "plan/old/"])
    assert _units("uncheck_whole_unit") == [("/data/docs", None, []), ("/data/notes", ["plan/", "todo.md"], ["plan/old/"])]
    assert _units("uncheck_folder_above_units") == [("/data/music", None, [])]
    for name in ("uncheck_already_unchecked", "uncheck_not_included", "check_already_checked"):
        assert TOGGLE[name]["result"] == TOGGLE[name]["selection"] and TOGGLE[name]["notices"] == [], name
    assert all(not v["notices"] for v in VECTORS["toggle"] if not v["on"]), "unchecking never needs a notice"


def test_a_file_and_a_folder_of_the_same_name_are_unchecked_separately() -> None:
    """Reviewer S3: unchecking the file x keeps the excludes of the folder x/ that is still backed up; unchecking the
    folder takes its excludes along.  A file that took a whole-folder unit's path is not backed up: unchecking it
    changes nothing, checking it checks a file in the parent folder (which takes the unit in)."""
    assert _units("include_uncheck_file_keeps_same_named_folder_excludes")[1] == ("/data/notes", ["x/"], ["x/ignored"])
    assert _units("include_uncheck_folder_drops_its_excludes")[1] == ("/data/notes", ["x"], [])
    assert _units("uncheck_file_in_unit_over_folder_excludes")[1] == ("/data/notes", None, ["x"])
    v = TOGGLE["uncheck_file_where_unit_folder_was"]
    assert v["result"] == v["selection"] and v["widened"] == []
    assert _units("check_file_where_unit_folder_was")[1] == ("/data/projects", ["app", "app/"], ["app/cache/"])
    for name in ("include_uncheck_file_keeps_same_named_folder_excludes", "include_uncheck_folder_drops_its_excludes",
                 "uncheck_file_in_unit_over_folder_excludes", "uncheck_file_where_unit_folder_was"):
        assert TOGGLE[name]["widened"] == [], name
    unit_app = TOGGLE["check_file_where_unit_folder_was"]["selection"]["units"]
    assert cvc.covered("/data/projects/app", unit_app, is_dir=False) is False
    assert cvc.covered("/data/projects/app", unit_app, is_dir=True) is True
    assert cvc.live_entry_check(unit_app, "/data", "/data/projects/app", is_dir=False, hit=None) == ("none", None, None)


def test_every_result_is_canonical_and_its_notices_point_inside_it() -> None:
    for v in VECTORS["toggle"]:
        if v["result"] is None:
            continue
        assert cvc.canonical_selection(v["result"], root=VECTORS["root"]) == (v["result"], None, None), v["name"]
        units = [u["path"] for u in v["result"]["units"]]
        for n in v["notices"]:
            assert any(n["path"] == u or n["path"].startswith(u + "/") for u in units), (v["name"], n)


def test_what_a_selection_covers_and_what_history_shows_as_stopped() -> None:
    got = {(c["name"], p["path"], p["is_dir"]): (p["covered"], p["sync_state"]) for c in VECTORS["covered"] for p in c["probes"]}
    assert got[("desktop", "/data/projects/old", True)] == (False, "stopped")
    assert got[("desktop", "/data/projects/old", False)] == (True, "active"), "`old/` matches only a folder"
    assert got[("desktop", "/data/projects/a[1].log", False)] == (False, "stopped")
    assert got[("desktop", "/data/projects/a1.log", False)] == (True, "active"), "names are literal, not patterns"
    assert got[("desktop", "/data/notes/plan/old/x.md", False)] == (False, "stopped")
    assert got[("desktop", "/data/notes/other.txt", False)] == (False, "stopped"), "not included"
    assert got[("desktop", "/data/oldstuff", True)] == (False, "stopped"), "a folder no unit covers any more"
    assert got[("desktop", "/data", True)] == (False, "active"), "a folder on the way to units"
    assert got[("studio", "/data/work", True)] == (False, "active")


def test_the_server_reaches_the_notices_the_fixtures_promise() -> None:
    """Every saved or dry-run answer in the page fixtures carries exactly common's notices."""
    fixtures = Path(__file__).parent / "fixtures" / "pve_api"
    saved = {}
    posts = []
    for f in sorted(fixtures.glob("selection_*.json")):
        fx = json.loads(f.read_text(encoding="utf-8"))
        if fx["request"]["path"] != "/api/selection":   # selection_result__*: what became of a submitted save
            continue
        if fx["request"]["method"] == "GET":
            got = fx["response"]["body"]
            saved[fx["request"]["query"]["source"]] = got["selection"] if got["revision"] else None  # 0: nothing saved
        elif fx["response"]["status"] == 200:
            posts.append(fx)
    assert len(posts) >= 10
    for fx in posts:
        body, answer = fx["request"]["body"], fx["response"]["body"]
        old = saved[body["source"]]
        assert cvc.selection_notices(old or {"units": []}, body["selection"]) == answer["notices"], fx["name"]
        assert cvc.selection_widened(old, body["selection"]) == answer["widened"], fx["name"]
        assert answer["widens"] is bool(answer["widened"]), fx["name"]
        assert cvc.selection_narrowed(old, body["selection"]) == answer["narrowed"], fx["name"]
    by_name = {fx["name"]: fx["response"]["body"]["widened"] for fx in posts}
    assert by_name["selection_post__dry_run_notes_whole_but_todo"] == ["/data/notes"], "reviewer R1: include -> whole -> uncheck todo.md"
    assert by_name["selection_post__dry_run_two_widen"] == ["/data/notes", "/data/restore"], "reviewer S2: each place is listed"
    assert by_name["selection_post__dry_run_unit_moves_down"] == ["/data/projects/app"], "reviewer S1, decision #21"
    narrowed = {fx["name"]: fx["response"]["body"]["narrowed"] for fx in posts}
    assert narrowed["selection_post__dry_run_unit_moves_down"] == ["/data/projects"], "the rest of projects stops"
    assert by_name["selection_post__dry_run_notes_uncheck_todo"] == [], "only unchecking"


def _covers(selection: dict[str, Any] | None, path: str, is_dir: bool) -> bool:
    return selection is not None and cvc.covered(path, selection["units"], is_dir=is_dir)


def test_widens_compares_what_is_backed_up_as_sets() -> None:
    """Decision #20, the reviewer's R1 counterexample first: an include-mode unit made whole, then todo.md unchecked,
    shows only "todo.md stops", yet backs up other.txt that was never checked."""
    saved = _sel(_unit("/data/docs"), _unit("/data/notes", [], include=["build/", "plan/", "todo.md"]),
                 _unit("/data/projects", ["old/"]))
    r1 = _sel(_unit("/data/docs"), _unit("/data/notes", ["todo.md"]), _unit("/data/projects", ["old/"]))
    assert cvc.selection_widens(saved, r1) is True and _covers(r1, "/data/notes/other.txt", False)
    assert not _covers(saved, "/data/notes/other.txt", False)
    only_less = _sel(_unit("/data/docs"), _unit("/data/notes", [], include=["build/", "plan/"]), _unit("/data/projects", ["old/"]))
    assert cvc.selection_widens(saved, only_less) is False
    assert cvc.selection_widens(saved, saved) is False and cvc.selection_widens(None, saved) is True
    typed = _sel(_unit("/data/docs"), _unit("/data/notes", [], include=["build/", "plan/", "todo.md/"]), _unit("/data/projects", ["old/"]))
    assert cvc.selection_widens(saved, typed) is True, "decision #19: a folder todo.md is not the file todo.md"
    assert cvc.selection_widens(saved, {**saved, "globals": {**GLOBALS, "exclude": []}}) is True
    assert cvc.selection_widens(saved, {**saved, "globals": {**GLOBALS, "respect_gitignore": False}}) is True
    assert cvc.selection_widens(saved, {**saved, "globals": {**GLOBALS, "exclude": [*GLOBALS["exclude"], "x/"]}}) is False


def test_widened_lists_every_place_the_backup_grows() -> None:
    """Reviewer S2: two units widen at once, both are listed (the page shows each).  Reviewer S1 and decision #21:
    a unit whose root moves (to a child, or split into children) loses the .gitignore above it and the rules anchored
    at the old root, so the new root counts as widening although its structure is smaller.  An include item lets
    itself through .gitignore and the global excludes, so a newly included item counts too."""
    saved = _sel(_unit("/data/docs"), _unit("/data/notes", [], include=["build/", "plan/", "todo.md"]),
                 _unit("/data/projects", ["old/"]))
    two = _sel(_unit("/data/docs"), _unit("/data/notes", ["todo.md"]), _unit("/data/projects", ["old/"]), _unit("/data/restore"))
    assert cvc.selection_widened(saved, two) == ["/data/notes", "/data/restore"]
    down = _sel(_unit("/data/docs"), _unit("/data/notes", [], include=["build/", "plan/", "todo.md"]), _unit("/data/projects/app"))
    assert not any(_covers(down, p, d) and not _covers(saved, p, d) for p in ("/data/projects/app", "/data/projects/app/x")
                   for d in (False, True)), "smaller as a structure"
    assert cvc.selection_widened(saved, down) == ["/data/projects/app"]
    only_include = _sel(_unit("/data/docs", include=["README.md"]), _unit("/data/notes", [], include=["build/", "plan/", "todo.md"]),
                        _unit("/data/projects", ["old/"]))
    assert cvc.selection_widened(saved, only_include) == ["/data/docs/README.md"]
    fewer_items = _sel(_unit("/data/docs"), _unit("/data/notes", [], include=["plan/"]), _unit("/data/projects", ["old/"]))
    assert cvc.selection_widened(saved, fewer_items) == [], "items that were included already"
    back = _sel(_unit("/data/docs"), _unit("/data/notes", [], include=["build/", "plan/", "todo.md"]), _unit("/data/projects"))
    assert cvc.selection_widened(saved, back) == ["/data/projects/old"]


def test_narrowed_lists_where_the_backup_stops_exactly() -> None:
    """For the user (not a protection), so exact: unchecking projects and checking projects/app stops the rest of
    projects (narrowed at projects, widened at projects/app); a global rule that lets less through narrows every unit
    both selections have; nothing saved, nothing narrows."""
    saved = _sel(_unit("/data/docs"), _unit("/data/projects", ["old/"]))
    down = _sel(_unit("/data/docs"), _unit("/data/projects/app"))
    assert (cvc.selection_narrowed(saved, down), cvc.selection_widened(saved, down)) == (["/data/projects"], ["/data/projects/app"])
    assert cvc.selection_narrowed(saved, _sel(_unit("/data/docs"), _unit("/data/projects", ["old/", "x.log"]))) == \
        ["/data/projects/x.log"]
    assert cvc.selection_narrowed(saved, saved) == [] and cvc.selection_narrowed(None, saved) == []
    tighter = {**saved, "globals": {**GLOBALS, "exclude": [*GLOBALS["exclude"], "*.log"]}}
    assert cvc.selection_narrowed(saved, tighter) == ["/data/docs", "/data/projects"]
    assert cvc.selection_narrowed(saved, {**saved, "globals": {**GLOBALS, "keep_env": False}}) == ["/data/docs", "/data/projects"]
    assert cvc.selection_narrowed(saved, {**saved, "globals": {**GLOBALS, "exclude": ["*.tmp"]}}) == [], "looser: widened only"


def test_a_new_computer_starts_with_the_globals_its_join_writes() -> None:
    """Review N3: deploy/pc/join.py runs on the computer before code_vault_common is there, so it keeps its own copy of
    the default excludes; the page starts a computer with nothing saved from DEFAULT_SELECTION_GLOBALS.  Both say the
    same, read from join.py's source (it is not imported: it is a script for the computer)."""
    import ast

    tree = ast.parse((Path(__file__).parents[1] / "deploy" / "pc" / "join.py").read_text(encoding="utf-8"))
    consts = {t.id: n.value for n in tree.body if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)}
    plan = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "plan_config")
    vault = next(n.value for n in ast.walk(plan) if isinstance(n, ast.Assign)
                 and any(isinstance(t, ast.Name) and t.id == "vault" for t in n.targets))
    written = {k.value: v for k, v in zip(vault.keys, vault.values) if isinstance(k, ast.Constant)}
    assert isinstance(written["exclude"], ast.Name) and written["exclude"].id == "DEFAULT_EXCLUDES"
    joined = {"exclude": sorted(ast.literal_eval(consts["DEFAULT_EXCLUDES"])),
              "keep_env": ast.literal_eval(written["keep_env"]), "respect_gitignore": ast.literal_eval(written["respect_gitignore"])}
    assert joined == cvc.DEFAULT_SELECTION_GLOBALS
    assert cvc.canonical_selection({"globals": joined, "units": []}, root="/data", allow_empty=True)[0] == \
        {"globals": joined, "units": []}


def _items(selection: dict[str, Any] | None) -> set[str]:
    return {f"{u['path']}/{n.rstrip('/')}" if n else u["path"]
            for u in (selection or {"units": []})["units"] for n in ["", *(u["include"] or []), *u["exclude"]]}


def test_every_place_in_an_answer_is_one_item_of_the_two_selections() -> None:
    """Review B5: the answer to a save lists places (widened, narrowed, notices with what they affect), each a whole
    path, while the selection keeps a unit's path once and its rules as names.  By construction every place is a unit
    or a rule of the old or the new selection, listed once per list, so the number of places is bounded by the two
    selections; their bytes are not (a long unit path is repeated in each), which intake checks before writing."""
    pairs = [(v["selection"], v["result"]) for v in VECTORS["toggle"] if v["result"] is not None]
    pairs += [(v["saved"], v["selection"]) for v in VECTORS["widens"]]
    assert len(pairs) > 50
    for old, new in pairs:
        items = _items(old) | _items(new)
        notices = cvc.selection_notices(old or {"units": []}, new)
        for name, places in (("widened", cvc.selection_widened(old, new)), ("narrowed", cvc.selection_narrowed(old, new)),
                             ("notices", [n["path"] for n in notices]),
                             *((f"affected by {n['code']}", n["affected"]) for n in notices)):
            assert len(places) == len(set(places)) and set(places) <= items, (name, old, new, places)


def test_widened_agrees_with_checking_every_path() -> None:
    """selection_widened checked by brute force: random selections over a few names, every path up to four levels
    below the root (plus a name no rule uses), files and folders.  Every path the new selection covers and the old
    one does not lies at or under a listed place; every listed place is a new unit root or a newly included item
    (decision #21) or has such a path at or under it; the places are sorted and none lies inside another."""
    import itertools
    import random

    rng = random.Random(20261214)
    names = ["a", "b", "c d"]
    paths = ["/data/" + "/".join(p) for n in (1, 2, 3, 4) for p in itertools.product(names + ["zz"], repeat=n)]

    def random_selection() -> dict[str, Any] | None:
        units: list[dict[str, Any]] = []
        for top in names:
            pick = rng.random()
            if pick < 0.3:
                continue
            path = f"/data/{top}" if pick < 0.75 else f"/data/{top}/{rng.choice(names)}"
            rels = [n + rng.choice(["", "/"]) for n in rng.sample(names, rng.randint(0, 2))]
            deep = [f"{rng.choice(names)}/{rng.choice(names)}/"] if rng.random() < 0.3 else []
            if rng.random() < 0.4 and rels:
                include, exclude = sorted(set(rels)), deep
            else:
                include, exclude = None, sorted(set(rels + deep))
            units.append({"path": path, "include": include, "exclude": exclude})
        clean = cvc.canonical_selection({"globals": GLOBALS, "units": units}, root="/data")[0]
        return clean

    def under(p: str, w: str) -> bool:
        return p == w or p.startswith(w + "/")

    checked = conservative_only = 0
    while checked < 300:
        old, new = random_selection(), random_selection()
        if old is None or new is None:
            continue
        checked += 1
        widened = cvc.selection_widened(old, new)
        assert widened == sorted(set(widened)) and not any(under(p, q) and p != q for p in widened for q in widened)
        brute = [p for p in paths for d in (False, True) if _covers(new, p, d) and not _covers(old, p, d)]
        assert all(any(under(p, w) for w in widened) for p in brute), (old, new, widened)
        old_at = {u["path"]: u for u in old["units"]}
        conservative = {u["path"] for u in new["units"] if u["path"] not in old_at}
        conservative |= {f"{u['path']}/{n.rstrip('/')}" for u in new["units"] if u["path"] in old_at
                         for n in u["include"] or [] if n not in (old_at[u["path"]]["include"] or [])}
        for w in widened:
            assert w in conservative or any(under(p, w) for p in brute), (old, new, w)
        conservative_only += bool(widened) and not brute
        assert cvc.selection_widens(old, new) is bool(widened)
        # selection_narrowed is exact (same globals here): exactly the places where old covers more
        narrowed = cvc.selection_narrowed(old, new)
        assert narrowed == sorted(set(narrowed)) and not any(under(p, q) and p != q for p in narrowed for q in narrowed)
        lost = [p for p in paths for d in (False, True) if _covers(old, p, d) and not _covers(new, p, d)]
        assert all(any(under(p, w) for w in narrowed) for p in lost), (old, new, narrowed)
        assert all(any(under(p, w) for p in lost) for w in narrowed), (old, new, narrowed)
    assert conservative_only > 0, "the random cases reach decision #21"
