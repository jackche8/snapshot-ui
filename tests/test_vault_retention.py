"""The one retention rule: every point of the last 7 days stays; of each older day the latest point (the latest
complete one, if the day has one) stays, for ever, whatever happens to the computer.

(a) and (b) run real code-vault-snap rounds (the real code-vault-sync in the fake container, the real agent on the
computer, fakezfs on the host); (c) checks cvc.select_snapshots_to_keep alone; (d) checks the sync with a computer
whose agent is not upgraded yet.  TEST_SYSTEM_DIR_OVERRIDE runs (a), (b) and (c) against another system/ tree.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

import fakezfs
from conftest import load_script_module, read_json
from test_vault_snap import _run_routed_snap, _setup_routed_env, _sys_dir
from test_vault_sync import run_sync_cmd, setup_sync_env

DAY = 86400
HOUR = 3600
T0 = 1797150000                 # wall clock of the first round; the age clock starts there
DATASET = "vault/sources/desktop"
OFFLINE = json.dumps({"desktop": {"unreachable": "No route to host"}})
_SEQ = [0]


def _cvc() -> Any:
    _SEQ[0] += 1
    return load_script_module(_sys_dir() / "code_vault_common.py", f"cvc_retention_{_SEQ[0]}")


# ---------------------------------------------------------------------------
# Real rounds
# ---------------------------------------------------------------------------

class _Pve:
    """One computer (desktop, /data/projects) backed up by real host rounds."""

    def __init__(self, tmp_path: Path) -> None:
        self.p = _setup_routed_env(tmp_path / "pve", min_interval_minutes=10)
        self.pc = self.p["remote_data"] / "projects"
        self.mount = Path(self.p["mountpoint"])
        self.taken: dict[str, int] = {}     # every point a round took (oldest first) -> its age_clock
        self.n = 0

    def snaps(self) -> dict[str, dict[str, str]]:
        snaps = fakezfs.load_state(str(self.p["zfs_state"]))["datasets"][DATASET]["snapshots"]
        return {s["name"]: s["properties"] for s in snaps}

    def round(self, at: int, *, offline: bool = False) -> str | None:
        """One round at T0 + at.  Online, a file on the computer changes first, so the round takes a new point;
        what the mirror holds is then copied to .zfs/snapshot/<point>, as ZFS would show it."""
        before = set(self.snaps())
        if not offline:
            self.n += 1
            (self.pc / "round.txt").write_text(f"round {self.n}\n", encoding="utf-8")
        res = _run_routed_snap(self.p, now_ts=T0 + at, extra_env={"TEST_HOST_OVERRIDES_JSON": OFFLINE} if offline else {})
        assert res.returncode == 0, res.stderr
        after = self.snaps()
        new = [n for n in after if n not in before]
        if offline:
            assert set(after) == before, "an offline round takes and deletes nothing"
            return None
        assert len(new) == 1, (new, res.stderr)
        props = after[new[0]]
        assert props.get("codevault:day_uncertain", "-") in ("-", "false", "0"), props
        self.taken[new[0]] = int(props["codevault:age_clock"])
        shutil.copytree(self.mount / "data", self.mount / ".zfs" / "snapshot" / new[0] / "data", symlinks=True)
        return new[0]

    def now_age(self) -> int:
        return int(read_json(self.p["host_state"])["age_clock"]["seconds"])

    def assert_the_rule(self) -> dict[int, str]:
        """Every point of the last 7 days is there; every older point that is there is the only one of its day and
        the latest one taken that day; every day that ever had a point still has one.  Returns {day: kept point}."""
        now, kept = self.now_age(), set(self.snaps())
        assert kept <= set(self.taken)
        by_day: dict[int, list[str]] = {}
        for name, age in self.taken.items():
            by_day.setdefault(age // DAY, []).append(name)
            if now - age <= 7 * DAY:
                assert name in kept, f"{name} is {now - age}s old and was deleted"
        for name in kept:
            day = self.taken[name] // DAY
            if now - self.taken[name] > 7 * DAY:
                assert [n for n in by_day[day] if n in kept] == [name] == by_day[day][-1:], (day, by_day[day], name)
        for day, names in by_day.items():
            assert any(n in kept for n in names), f"day {day} lost every point ({names})"
        return {day: [n for n in names if n in kept][-1] for day, names in by_day.items()}


def test_a_points_from_before_a_long_offline_time_stay_after_the_computer_comes_back(tmp_path: Path) -> None:
    """Three days of backups with notes.txt on the computer; notes.txt is deleted and the computer goes offline at
    once; 44 days of rounds that cannot reach it; then it comes back for three rounds, which pull the deletion.
    The last point taken before it went offline still holds notes.txt, and each day before it keeps its latest
    point (the 6-a-round prune of points past 30 days used to delete all nine within two rounds)."""
    pve = _Pve(tmp_path)
    (pve.pc / "notes.txt").write_text("only copy of my notes\n", encoding="utf-8")
    for day in range(3):
        for hour in (1, 9, 17):
            pve.round(day * DAY + hour * HOUR)
    last_before = list(pve.taken)[-1]
    assert len(pve.snaps()) == 9

    (pve.pc / "notes.txt").unlink()            # deleted on the computer, which then goes offline right away
    for at in range(2 * DAY + 20 * HOUR, 47 * DAY, 8 * DAY):
        pve.round(at, offline=True)
    assert len(pve.snaps()) == 9

    for hour in (1, 9, 17):                     # back on day 47
        pve.round(47 * DAY + hour * HOUR)

    picks = pve.assert_the_rule()
    assert picks[2] == last_before and set(picks) == {0, 1, 2, 47}
    assert set(pve.snaps()) == {*(picks[d] for d in (0, 1, 2)), *list(pve.taken)[-3:]}
    held = pve.mount / ".zfs" / "snapshot" / last_before / "data" / "projects" / "notes.txt"
    assert held.read_text(encoding="utf-8") == "only copy of my notes\n"
    newest = list(pve.taken)[-1]
    assert not (pve.mount / ".zfs" / "snapshot" / newest / "data" / "projects" / "notes.txt").exists()
    assert (pve.mount / ".zfs" / "snapshot" / newest / "data" / "projects" / "round.txt").exists()


def test_b_one_point_per_day_stays_for_ever(tmp_path: Path) -> None:
    """400 days: two rounds on each of six days spread over the first 371, then on five of the last eight days.
    At the end every one of those days still has its later point, the first day (399 days old) included, and
    every point of the last 7 days is there."""
    pve = _Pve(tmp_path)
    days = [0, 35, 100, 200, 300, 370, 392, 393, 395, 397, 399]
    for day in days:
        pve.round(day * DAY + 2 * HOUR)
        pve.round(day * DAY + 14 * HOUR)
    picks = pve.assert_the_rule()
    assert sorted(picks) == days
    names = list(pve.taken)
    assert picks[0] == names[1] and names[0] not in pve.snaps()
    assert len(pve.snaps()) == 6 + 1 + 2 * 4     # six old days, day 392's later point, the last four days whole


# ---------------------------------------------------------------------------
# select_snapshots_to_keep alone
# ---------------------------------------------------------------------------

def _pt(name: str, txg: int, age: Any, *, lo: Any = "same", complete: bool = True, **extra: Any) -> dict[str, Any]:
    return {"name": name, "createtxg": txg, "age_clock": age, "age_lo": age if lo == "same" else lo,
            "complete": complete, **extra}


NOW = 400 * DAY + 50_000


def test_c_the_newest_point_stays_even_where_its_day_keeps_another() -> None:
    cvc = _cvc()
    items = [_pt("a", 1, 10 * DAY + 100, complete=False), _pt("b", 2, 10 * DAY + 200),
             _pt("c", 3, 10 * DAY + 300, complete=False)]
    assert cvc.select_snapshots_to_keep(items, NOW) == ({"b", "c"}, [])


def test_c_a_point_still_being_stamped_stays_and_is_never_its_days_pick() -> None:
    cvc = _cvc()
    items = [_pt("a", 1, 10 * DAY + 100), _pt("p", 2, None, lo=None, stamp_pending=True), _pt("n", 3, NOW)]
    assert cvc.select_snapshots_to_keep(items, NOW) == ({"a", "p", "n"}, [])
    items = [_pt("a", 1, 10 * DAY + 100), _pt("p", 2, 10 * DAY + 200, stamp_pending=True), _pt("n", 3, NOW)]
    assert cvc.select_snapshots_to_keep(items, NOW) == ({"a", "p", "n"}, [])


@pytest.mark.parametrize("age", [None, -1, NOW + 1, True, 5.0, "86400"])
def test_c_a_missing_invalid_or_future_age_clock_stays_with_a_warning(age: Any) -> None:
    cvc = _cvc()
    items = [_pt("a", 1, 10 * DAY + 100), _pt("x", 2, age, lo=0), _pt("b", 3, 10 * DAY + 200), _pt("n", 4, NOW)]
    keep, warnings = cvc.select_snapshots_to_keep(items, NOW)
    assert keep == {"x", "b", "n"}
    assert len(warnings) == 1 and "snapshot x " in warnings[0] and "codevault:age_clock" in warnings[0]


@pytest.mark.parametrize("lo", [None, -1, 10 * DAY + 201, "0", 1.0])
def test_c_a_missing_or_invalid_age_lo_stays_with_a_warning(lo: Any) -> None:
    cvc = _cvc()
    items = [_pt("a", 1, 10 * DAY + 100), _pt("x", 2, 10 * DAY + 200, lo=lo), _pt("n", 3, NOW)]
    keep, warnings = cvc.select_snapshots_to_keep(items, NOW)
    assert keep == {"a", "x", "n"}      # a is the day's pick: x does not count
    assert len(warnings) == 1 and "snapshot x " in warnings[0] and "codevault:age_lo" in warnings[0]


def test_c_a_point_whose_day_is_uncertain_stays_and_is_never_its_days_pick() -> None:
    cvc = _cvc()
    flagged = [_pt("a", 1, 10 * DAY + 100), _pt("b", 2, 10 * DAY + 200), _pt("u", 3, 10 * DAY + 300, day_uncertain=True),
               _pt("n", 9, NOW)]
    assert cvc.select_snapshots_to_keep(flagged, NOW) == ({"b", "u", "n"}, [])
    straddling = [_pt("a", 1, 10 * DAY + 100), _pt("b", 2, 10 * DAY + 200), _pt("u", 3, 10 * DAY + 300, lo=9 * DAY + 86_000),
                  _pt("n", 9, NOW)]
    assert cvc.select_snapshots_to_keep(straddling, NOW) == ({"b", "u", "n"}, [])
    alone = [_pt("u", 1, 20 * DAY + 5, day_uncertain=True), _pt("v", 2, 20 * DAY + 9, day_uncertain=True), _pt("n", 3, NOW)]
    assert cvc.select_snapshots_to_keep(alone, NOW) == ({"u", "v", "n"}, [])


def test_c_each_older_day_keeps_its_latest_complete_point_else_its_latest_point_for_ever() -> None:
    cvc = _cvc()
    items = [
        _pt("d0-a", 1, 0 * DAY + 10), _pt("d0-b", 2, 0 * DAY + 20), _pt("d0-c", 3, 0 * DAY + 30, complete=False),
        _pt("d31-a", 4, 31 * DAY + 10, complete=False), _pt("d31-b", 5, 31 * DAY + 20, complete=False),
        _pt("d365-a", 6, 365 * DAY + 10), _pt("d365-b", 7, 365 * DAY + 20),
        _pt("n", 8, NOW),
    ]
    assert cvc.select_snapshots_to_keep(items, NOW) == ({"d0-b", "d31-b", "d365-b", "n"}, [])


def test_c_exactly_7_days_old_stays_one_second_more_goes_to_the_days_pick() -> None:
    cvc = _cvc()
    edge = NOW - 7 * DAY
    assert edge // DAY == (edge - 1) // DAY == (edge + 10_000) // DAY   # one day, so only the 7 days decide
    items = [_pt("older", 1, edge - 1), _pt("edge", 2, edge), _pt("later", 3, edge + 10_000), _pt("n", 4, NOW)]
    assert cvc.select_snapshots_to_keep(items, NOW) == ({"edge", "later", "n"}, [])
    assert cvc.select_snapshots_to_keep(items, NOW + 1) == ({"later", "n"}, [])
    assert cvc.select_snapshots_to_keep(items, NOW + 0.9) == ({"edge", "later", "n"}, [])


# ---------------------------------------------------------------------------
# A computer whose agent is not upgraded yet
# ---------------------------------------------------------------------------

def test_d_a_computer_not_yet_upgraded_runs_on_the_cached_config_and_its_request_is_not_served(tmp_path: Path) -> None:
    """Its agent still prints keep_all_days, keep_daily_days and its own request_nonce with the config.  The sync
    refuses that config and runs on the last valid one (which never had keep_*), with the fallback warning; the
    computer's request does not start a round that is not due, and nothing of it is kept."""
    paths = setup_sync_env(tmp_path / "s", vault_dirs=["/data/projects"])
    app = paths["remote_data"] / "projects" / "app.py"
    app.write_text("v1\n", encoding="utf-8")
    proc, res = run_sync_cmd(paths, now_ts=T0, run_id="run_ret_d_0001")
    assert proc.returncode == 0 and res["outcome"] == "synced", proc.stderr
    cached = read_json(paths["sync_state"])["last_valid_vault_config"]
    assert cached["source_name"] == "desktop" and cached["every_minutes"] == 20
    assert not {"keep_all_days", "keep_daily_days", "request_nonce"} & set(cached)

    # What the agent of a computer still on the old version prints for `config`: its vault section with the
    # retired keep_* in it, and the computer's own "back up now" nonce.
    old_print = {**read_json(paths["desktop_cfg"])["vault"], "keep_all_days": 7, "keep_daily_days": 30,
                 "request_nonce": "pc-backup-now-0001"}
    old_pc = {"desktop": {"raw_config_json": json.dumps(old_print, indent=2) + "\n"}}
    reason = "unknown vault config keys: ['keep_all_days', 'keep_daily_days', 'request_nonce']"
    mirrored = paths["mirror_dir"] / "data" / "projects" / "app.py"
    assert mirrored.read_text(encoding="utf-8") == "v1\n"
    app.write_text("v2, a longer line\n", encoding="utf-8")

    # 5 minutes on: not due (every 20 minutes); the computer's nonce does not make it due.
    proc, res = run_sync_cmd(paths, now_ts=T0 + 5 * 60, run_id="run_ret_d_0002", host_overrides=old_pc)
    assert proc.returncode == 0 and res["outcome"] == "skipped_not_due" and res["synced"] is False, proc.stderr
    assert res["effective_config"]["using_fallback_config"] is True
    assert f"failed to load valid remote config ({reason}); using last valid cached config" in res["warnings"]
    assert mirrored.read_text(encoding="utf-8") == "v1\n"

    # 25 minutes on: due; the round runs on the cached config.
    proc, res = run_sync_cmd(paths, now_ts=T0 + 25 * 60, run_id="run_ret_d_0003", host_overrides=old_pc)
    assert proc.returncode == 0 and res["outcome"] == "synced", proc.stderr
    assert res["effective_config"]["using_fallback_config"] is True
    assert not {"keep_all_days", "keep_daily_days", "request_nonce"} & set(res["effective_config"])
    assert f"failed to load valid remote config ({reason}); using last valid cached config" in res["warnings"]
    assert mirrored.read_text(encoding="utf-8") == "v2, a longer line\n"

    state_text = paths["sync_state"].read_text(encoding="utf-8")
    state = json.loads(state_text)
    assert state["last_valid_vault_config"] == cached and state["last_host_request_nonce"] is None
    assert "pc-backup-now-0001" not in state_text and "keep_all_days" not in state_text and "keep_daily" not in state_text
