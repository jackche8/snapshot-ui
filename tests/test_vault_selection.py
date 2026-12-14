"""v2 勾选规范形和原因码（code_vault_common）：纯函数部分。

真实 rsync 的往返测试（通配符转义、include 模式）随勾选模型一起做；这里只守住规范形的校验、
编译出来的规则文本，以及原因码从容器到报告的固定格式。
"""

from __future__ import annotations

from typing import Any

import pytest

from conftest import CODE_VAULT_COMMON_PATH, load_script_module

cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_selection_test")
GLOBALS = {"exclude": ["node_modules/", "*.tmp"], "keep_env": True, "respect_gitignore": True}


def _sel(*units: dict[str, Any], globals_: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"globals": dict(globals_ or GLOBALS), "units": list(units)}


def _unit(path: str, exclude: list[str] | None = None, include: Any = None) -> dict[str, Any]:
    return {"path": path, "include": include, "exclude": exclude or []}


def test_a_valid_selection_comes_back_unchanged() -> None:
    raw = _sel(_unit("/data/projects", ["old/", "a[1].log", "x/y/z.txt"]), _unit("/data/docs"))
    clean, code, msg = cvc.canonical_selection(raw, root="/data")
    assert (code, msg) == (None, None)
    assert clean == raw, "names are stored raw: no escaping, no leading '/'"


@pytest.mark.parametrize("raw, code", [
    (_sel(), "last_unit"),
    (_sel(_unit("/etc")), "invalid"),                                   # outside the root
    (_sel(_unit("/data")), "invalid"),                                  # the root itself
    (_sel(_unit("/data/a"), _unit("/data/a/b")), "invalid"),            # overlapping units
    (_sel(_unit("/data/a*")), "invalid"),                               # wildcard in a unit path
    (_sel(_unit("/data/a", include=["x.txt"])), "invalid"),             # include lists come with part 2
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
    assert rules == ["/old/", "/a\\[1\\].log", "/x/y z/"]
    vault = {"keep_env": True, "exclude": ["node_modules/"], "respect_gitignore": True, "dir_excludes": {"/data/p": ["pc/"]}}
    assert cvc.build_rsync_filter_args(vault, "/data/p", rules) == [
        "--filter=+ .env", "--filter=+ .env.*", "--filter=- /old/", "--filter=- /a\\[1\\].log", "--filter=- /x/y z/",
        "--filter=- node_modules/", "--filter=:- .gitignore"], "unit rules replace the computer's dir_excludes"


def test_selection_vault_takes_only_identity_schedule_and_retention_from_the_computer() -> None:
    pc = {"source_name": "desktop", "root": "/data", "dirs": ["/data/pc-only"], "exclude": ["pc/"], "dir_excludes": {},
          "keep_env": True, "respect_gitignore": False, "every_minutes": 20, "keep_all_days": 7, "keep_daily_days": 30}
    sel, _c, _m = cvc.canonical_selection(_sel(_unit("/data/p", ["old/"]), globals_={**GLOBALS, "keep_env": False}),
                                          root="/data")
    vault, err = cvc.selection_vault(pc, sel, root="/data")
    assert err is None and vault == {
        "source_name": "desktop", "root": "/data", "dirs": ["/data/p"], "exclude": GLOBALS["exclude"], "dir_excludes": {},
        "keep_env": False, "respect_gitignore": True, "every_minutes": 20, "keep_all_days": 7, "keep_daily_days": 30}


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
