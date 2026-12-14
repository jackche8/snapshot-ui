"""The shared rules for the global settings saved on the PVE page (system/code_vault_common.py).

Red lines checked here:
  - the page can set exactly six values, each inside fixed bounds; the hard floors (7 / 30 days) cannot be undercut;
  - a longer retention applies at once, a shorter one only RETENTION_SHORTEN_DELAY_DAYS later;
  - a settings file with anything unexpected in it is an error, never a guess;
  - the sync container accepts global values only from the host, and only the five it knows.
"""

from __future__ import annotations

import io
import json
from typing import Any

import pytest

from conftest import SYSTEM_DIR, load_script_module

cvc = load_script_module(SYSTEM_DIR / "code_vault_common.py", "cvc_global_settings")
GOOD = {"every_minutes": 20, "keep_all_days": 7, "keep_daily_days": 30, "keep_env": True, "respect_gitignore": True,
        "quota": "50G"}
DAY = 86400
NOW = 1_800_000_000


def test_only_the_fixed_values_inside_their_bounds_are_accepted() -> None:
    assert cvc.validate_global_settings(GOOD) == (GOOD, None)
    assert cvc.GLOBAL_SETTINGS_KEYS == ("every_minutes", "keep_all_days", "keep_daily_days", "keep_env", "respect_gitignore", "quota")
    assert (cvc.HOST_FLOOR_KEEP_ALL_DAYS, cvc.HOST_FLOOR_KEEP_DAILY_DAYS, cvc.RETENTION_SHORTEN_DELAY_DAYS) == (7, 30, 7)
    for good in ({**GOOD, "every_minutes": 10}, {**GOOD, "every_minutes": 1440}, {**GOOD, "keep_all_days": 30},
                 {**GOOD, "keep_all_days": 3650, "keep_daily_days": 3650}, {**GOOD, "quota": "1T"}, {**GOOD, "quota": "500M"},
                 {**GOOD, "keep_env": False, "respect_gitignore": False}):
        assert cvc.validate_global_settings(good) == (good, None), good
    for bad in ({**GOOD, "keep_all_days": 6}, {**GOOD, "keep_daily_days": 29}, {**GOOD, "keep_all_days": 31},
                {**GOOD, "keep_daily_days": 3651}, {**GOOD, "every_minutes": 9}, {**GOOD, "every_minutes": 1441},
                {**GOOD, "keep_all_days": 7.0}, {**GOOD, "keep_all_days": "7"}, {**GOOD, "keep_all_days": True},
                {**GOOD, "keep_env": 1}, {**GOOD, "quota": "50"}, {**GOOD, "quota": "50g"}, {**GOOD, "quota": "0G"},
                {**GOOD, "quota": "50G\n"}, {**GOOD, "quota": None}, {**GOOD, "extra": 1}, {**GOOD, "pending_keep": None},
                {k: v for k, v in GOOD.items() if k != "keep_env"}, [], None, "x"):
        clean, err = cvc.validate_global_settings(bad)
        assert clean is None and err, bad


def test_messages_shown_on_the_page_are_in_chinese() -> None:
    shown = {
        "keep_all_days": "「全部保留」要填 7 到 3650 之间的整数（天）",
        "every_minutes": "备份间隔要填 10 到 1440 之间的整数（分钟）",
    }
    for key, text in shown.items():
        assert cvc.reason_zh(cvc.validate_global_settings({**GOOD, key: 1})[1]) == text
    assert cvc.reason_zh(cvc.validate_global_settings({**GOOD, "keep_daily_days": 8})[1]).startswith("「每天一份」")
    assert cvc.reason_zh(cvc.validate_global_settings({**GOOD, "quota": "big"})[1]) == "配额要写成数字加单位，例如 50G、200G、1T"
    assert cvc.reason_zh(cvc.validate_global_settings({**GOOD, "extra": 1})[1]) == "全局配置的内容不完整"
    assert cvc.reason_zh("PVE-managed global settings are unreadable") == "PVE 上保存的全局配置无法读取"


def test_before_the_first_save_the_page_is_offered_what_is_in_use() -> None:
    assert cvc.suggest_global_settings([]) == cvc.GLOBAL_SETTINGS_DEFAULT == GOOD
    in_use = [
        {"root": "/data", "dirs": ["/data/a"], "every_minutes": 30, "keep_all_days": 14, "keep_daily_days": 45,
         "keep_env": False, "respect_gitignore": True, "using_fallback_config": False},
        {"root": "/home/b", "dirs": [], "every_minutes": 15, "keep_all_days": 10, "keep_daily_days": 90,
         "keep_env": True, "respect_gitignore": True},
        None, "garbage", {"every_minutes": 1},  # a computer without a usable status is ignored, not trusted
    ]
    got = cvc.suggest_global_settings(in_use)
    assert got == {"every_minutes": 15, "keep_all_days": 14, "keep_daily_days": 90, "keep_env": False,
                   "respect_gitignore": True, "quota": "50G"}, "the longest retention and the shortest interval"
    assert cvc.validate_global_settings(got) == (got, None)


def test_a_longer_retention_is_immediate_and_a_shorter_one_waits() -> None:
    first, err = cvc.plan_global_settings(GOOD, None, [{**GOOD, "keep_all_days": 14, "keep_daily_days": 60}], NOW)
    assert err is None and (first["keep_all_days"], first["keep_daily_days"]) == (14, 60)
    assert first["pending_keep"] == {"keep_all_days": 7, "keep_daily_days": 30, "effective_at": NOW + 7 * DAY}
    assert cvc.resolve_global_settings(first, NOW + 7 * DAY - 1) == (
        {**GOOD, "keep_all_days": 14, "keep_daily_days": 60}, first["pending_keep"], None)
    assert cvc.resolve_global_settings(first, NOW + 7 * DAY) == (GOOD, None, None)

    longer = {**GOOD, "keep_all_days": 30, "keep_daily_days": 365}
    second, err = cvc.plan_global_settings(longer, first, [], NOW + DAY)
    assert err is None and second["pending_keep"] is None
    assert cvc.resolve_global_settings(second, NOW + DAY) == (longer, None, None)

    # The computers' own values no longer matter once a file exists: the file is the baseline.
    third, _ = cvc.plan_global_settings(GOOD, second, [GOOD], NOW + 2 * DAY)
    assert (third["keep_all_days"], third["keep_daily_days"]) == (30, 365)
    assert third["pending_keep"]["effective_at"] == NOW + 9 * DAY
    # Same request again later: the date stays. A file that became unusable: start over from what is in use.
    again, _ = cvc.plan_global_settings(GOOD, third, [], NOW + 5 * DAY)
    assert again["pending_keep"] == third["pending_keep"]
    repaired, _ = cvc.plan_global_settings(GOOD, {**third, "keep_all_days": 1}, [longer], NOW + 5 * DAY)
    assert (repaired["keep_all_days"], repaired["keep_daily_days"]) == (30, 365)
    assert repaired["pending_keep"]["effective_at"] == NOW + 12 * DAY
    assert cvc.plan_global_settings({**GOOD, "keep_all_days": 1}, third, [], NOW) == (None, cvc.validate_global_settings({**GOOD, "keep_all_days": 1})[1])


@pytest.mark.parametrize("change", [
    {"keep_all_days": 1}, {"keep_daily_days": 5}, {"every_minutes": 0}, {"quota": "x"}, {"keep_env": None},
    {"pending_keep": "soon"}, {"pending_keep": {}}, {"pending_keep": {"keep_all_days": 7, "keep_daily_days": 30}},
    {"pending_keep": {"keep_all_days": 1, "keep_daily_days": 30, "effective_at": 0}},
    {"pending_keep": {"keep_all_days": 7, "keep_daily_days": 30, "effective_at": "now"}},
    {"pending_keep": {"keep_all_days": 7, "keep_daily_days": 30, "effective_at": True}},
    {"pending_keep": {"keep_all_days": 40, "keep_daily_days": 30, "effective_at": 0}},
])
def test_a_saved_file_with_anything_unexpected_is_an_error_not_a_guess(change: dict[str, Any]) -> None:
    saved, _ = cvc.plan_global_settings(GOOD, None, [], NOW)
    assert cvc.resolve_global_settings(saved, NOW)[2] is None
    values, pending, err = cvc.resolve_global_settings({**saved, **change}, NOW)
    assert values is None and pending is None and err, change
    for junk in (None, [], "x", 7):
        assert cvc.resolve_global_settings(junk, NOW)[2]


def test_the_sync_container_takes_global_values_only_in_their_own_slot() -> None:
    sync = load_script_module(SYSTEM_DIR / "code-vault-sync", "code_vault_sync_global_settings")
    five = {k: GOOD[k] for k in cvc.GLOBAL_VAULT_KEYS}

    def read(payload: Any) -> tuple[Any, Any]:
        return sync.read_host_input(io.StringIO(json.dumps(payload)))

    assert read({"vault": None, "request_nonce": None, "settings": five}) == (
        {"vault": None, "request_nonce": None, "settings": five}, None)
    assert read({"vault": {"dirs": ["/data/a"]}, "request_nonce": None})[0]["settings"] is None
    for bad in ({"vault": {"dirs": [], "keep_all_days": 7}}, {"vault": {"dirs": [], "every_minutes": 10}},
                {"settings": {**five, "quota": "50G"}}, {"settings": {**five, "dirs": ["/etc"]}},
                {"settings": {k: v for k, v in five.items() if k != "keep_env"}}, {"settings": "x"}, {"retention": five}):
        assert read(bad)[0] is None and read(bad)[1], bad

    # Merged over a computer's own config: the global values win, the per-computer ones stay, bounds still apply.
    base, err = cvc.validate_vault_config({"root": "/data", "dirs": ["/data/a"], "exclude": [], "every_minutes": 60,
                                           "keep_all_days": 7, "keep_daily_days": 30, "keep_env": False,
                                           "respect_gitignore": False})
    assert err is None
    merged, err = cvc.apply_host_vault(base, {**five, "every_minutes": 30, "keep_all_days": 14, "keep_daily_days": 60}, expected_root="/data")
    assert err is None and (merged["every_minutes"], merged["keep_all_days"], merged["keep_daily_days"]) == (30, 14, 60)
    assert merged["dirs"] == ["/data/a"] and merged["root"] == "/data" and merged["keep_env"] is True
    assert cvc.apply_host_vault(base, {**five, "keep_all_days": 1}, expected_root="/data")[0] is None
