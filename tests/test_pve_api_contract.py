"""浏览器 ↔ vault_web 契约（v2 设计 §7.1）：样例数据全部通过 vault_web.contract 的校验，
覆盖设计要求的状态；故意改坏的样例必须被拒绝（证明校验真的在检查）。"""

from __future__ import annotations

import copy
import json

import pytest

from vault_web import contract

FIXTURES = contract.load_fixtures()

REQUIRED_STATES = {
    "normal", "offline", "loading", "unreadable", "unreadable_entry", "huge", "paging", "too_many", "blocked_any",
    "builtin", "gitignore", "dir_rule", "stopped", "nested_unit", "root_level_file", "last_unit", "conflict",
    "include_mode", "override", "sensitive", "link", "outside_root", "timeout", "busy", "dry_run", "saved",
    "preview_text", "preview_image", "too_large", "binary", "quota_warn", "quota_stopped", "waiting", "failed", "login",
}


def test_fixture_directory_is_not_empty() -> None:
    assert len(FIXTURES) >= 30


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_every_fixture_satisfies_the_contract(name: str) -> None:
    fx = FIXTURES[name]
    assert fx["name"] == name
    assert contract.validate_fixture(fx) == []


def test_fixtures_cover_every_required_state() -> None:
    seen = {s for fx in FIXTURES.values() for s in fx["states"]}
    blocked = any(e.get("check") == "blocked" for fx in FIXTURES.values()
                  for e in (fx["response"]["body"].get("entries") or []))
    seen |= {"blocked_any"} if blocked else set()
    assert REQUIRED_STATES - seen == set()


def test_every_error_code_has_a_status_and_live_codes_come_from_common() -> None:
    from snapshot_ui.contract import common

    assert set(common().LIVE_ERRORS) <= set(contract.ERROR_STATUS)
    for code in contract.ERROR_STATUS:
        status, body = contract.error_body(code)
        assert status == contract.ERROR_STATUS[code] and body["error"]["code"] == code and body["ok"] is False


def _mutated(name: str, fn) -> dict:
    fx = copy.deepcopy(FIXTURES[name])
    fn(fx)
    return fx


def _root_entries(fx: dict) -> list:
    return fx["response"]["body"]["entries"]


BROKEN = {
    "unknown key in an entry": ("live_ls__root", lambda fx: _root_entries(fx)[0].update(extra=1)),
    "missing key in an entry": ("live_ls__root", lambda fx: _root_entries(fx)[0].pop("sync_state")),
    "bad check value": ("live_ls__root", lambda fx: _root_entries(fx)[0].update(check="maybe")),
    "blocked without reason": ("live_ls__unit_excludes", lambda fx: _root_entries(fx)[3].pop("block_reason")),
    "block reason disagrees with excluded.by": ("live_ls__unit_excludes",
                                                lambda fx: _root_entries(fx)[3].update(block_reason="gitignore")),
    "own exclude shown as checked": ("live_ls__unit_excludes", lambda fx: _root_entries(fx)[1].update(check="all")),
    "link without target": ("live_ls__root", lambda fx: _root_entries(fx)[5].pop("link_target")),
    "directory with a size": ("live_ls__root", lambda fx: _root_entries(fx)[0].update(size=10)),
    "stats on an unchecked item": ("live_ls__root",
                                   lambda fx: _root_entries(fx)[3].update(stats={"bytes": 1, "files": 1, "at": "2026-12-13T11:20:00Z"})),
    "more than one page": ("live_ls__huge_page1", lambda fx: _root_entries(fx).append(dict(_root_entries(fx)[0], name="x"))),
    "too_many with a wrong total": ("live_ls__too_many", lambda fx: fx["response"]["body"].update(total=19_999)),
    "text preview carrying an image": ("preview__text", lambda fx: fx["response"]["body"].update(data_b64="AA==")),
    "sensitive preview carrying text": ("preview__sensitive", lambda fx: fx["response"]["body"].update(text="SECRET=1")),
    "escaped name in the canonical form (B3a)": ("selection_get__normal", lambda fx: fx["response"]["body"]["selection"]["units"][0]
                                                 .update(exclude=["/a\\[1\\].log"])),
    "two-level include (phase 1)": ("selection_get__normal",
                                    lambda fx: fx["response"]["body"]["selection"]["units"][2].update(include=["plan/x.md"])),
    "anchored global exclude": ("selection_get__normal",
                                lambda fx: fx["response"]["body"]["selection"]["globals"].update(exclude=["/build/"])),
    "overlapping units": ("selection_get__normal", lambda fx: fx["response"]["body"]["selection"]["units"].append(
        {"path": "/data/projects/app", "include": None, "exclude": []})),
    "dry run that saved": ("selection_post__dry_run", lambda fx: fx["response"]["body"].update(revision=9)),
    "save skipping a revision": ("selection_post__saved", lambda fx: fx["response"]["body"].update(revision=11)),
    "error code with the wrong HTTP status": ("live_ls__error_offline", lambda fx: fx["response"].update(status=500)),
    "error in the old string format": ("live_ls__error_offline",
                                       lambda fx: fx["response"].update(body={"ok": False, "error": "电脑离线"})),
    "unknown error code": ("selection_post__error_nested_unit",
                           lambda fx: fx["response"]["body"]["error"].update(code="nested")),
    "more than one root in phase 1": ("overview__mixed",
                                      lambda fx: fx["response"]["body"]["computers"][0].update(roots=["/data", "/home/x"])),
    "bad time format": ("overview__mixed",
                        lambda fx: fx["response"]["body"]["computers"][0].update(last_backup="2026-12-13 11:20")),
    "bad source in the query": ("live_ls__root", lambda fx: fx["request"]["query"].update(source="Desk Top")),
}


@pytest.mark.parametrize("label", sorted(BROKEN))
def test_broken_fixtures_are_rejected(label: str) -> None:
    name, fn = BROKEN[label]
    assert contract.validate_fixture(_mutated(name, fn)) != [], label


def test_fixtures_are_plain_json_with_stable_formatting() -> None:
    for name, fx in FIXTURES.items():
        path = contract.FIXTURE_DIR / f"{name}.json"
        assert path.read_text(encoding="utf-8") == json.dumps(fx, ensure_ascii=False, indent=1) + "\n", name
