"""A1: `codevault:day_uncertain` — a snapshot whose monotonic day cannot be proven keeps its flag forever.

A snapshot's `[age_lo, age_clock]` bracket only proves which monotonic day it was created on when both
readings were taken under one boot_id with the counter running continuously in between, and the
post-creation `age_clock` was written in that same round. On every other path (power loss after
`stamp_pending=True` was saved, boot_id unreadable before or after creation, any later re-stamp) the
host lost real elapsed time, so the stamped day may be earlier than the true one. Such snapshots get
the persistent ZFS user property `codevault:day_uncertain=1` (mirrored in host state and compared by
the consistency check); inside the daily window they are always kept and never take a per-day slot.

The three end-to-end reproductions below fail on the code before this fix: the day-crossing snapshot
was stamped into day 0 and, on day 8, displaced the only snapshot really created on day 0.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

import fakezfs
from conftest import CODE_VAULT_COMMON_PATH, CODE_VAULT_SNAP_BIN, load_script_module, read_json, write_json
from test_vault_monotonic_age import _bump_clock, _make_clock_advancing_rsync
from test_vault_snap import _build_snap_env, round_record, setup_single_snap_env

DAY = 86400
T0 = 1797150000
BOOT0 = 30_000
DATASET = "vault/sources/desktop"
PROP = "codevault:day_uncertain"


class _PowerLoss(BaseException):
    """Simulated power cut: not an `Exception`, so no handler in the script can swallow it."""


def _snap_path() -> Path:
    override_dir = os.environ.get("TEST_SYSTEM_DIR_OVERRIDE")
    return Path(override_dir) / "code-vault-snap" if override_dir else Path(CODE_VAULT_SNAP_BIN)


def _zfs_snaps(p: dict[str, Any]) -> list[dict[str, Any]]:
    return fakezfs.load_state(str(p["zfs_state"]))["datasets"][DATASET]["snapshots"]


class _Rig:
    """Runs real `code-vault-snap.main([])` rounds against fakezfs with a file-backed CLOCK_BOOTTIME."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        *,
        min_interval_minutes: int = 1,
    ) -> None:
        self.p = setup_single_snap_env(tmp_path / "env", min_interval_minutes=min_interval_minutes)
        self.rsync = _make_clock_advancing_rsync(tmp_path / "fake_rsync")
        self.bt_file = tmp_path / "boottime.txt"
        self.act_file = tmp_path / "rsync_action.txt"
        self.act_file.write_text("0\n", encoding="utf-8")
        self.monkeypatch = monkeypatch
        self.capsys = capsys
        self.round_no = 0

    def reboot(self, boottime: float) -> None:
        self.p["boot_id_file"].write_text(f"aaaaaaaa-0000-0000-0000-{self.round_no:012d}\n", encoding="utf-8")
        self.bt_file.write_text(f"{boottime}\n", encoding="utf-8")

    def run(
        self,
        *,
        now_ts: int,
        boottime: float | None = None,
        sync_seconds: float = 0,
        snapshot_seconds: float = 0,
        boot_id_fail_calls: tuple[int, ...] = (),
        power_loss_after_pending: bool = False,
        age_clock_readback_fail: bool = False,
    ) -> int | None:
        """One round. Returns the exit code, or None when the simulated power loss cut the round short.

        `boot_id_fail_calls` numbers the boot_id reads of the round: 1 = round start, 2 = right before
        `zfs snapshot`, 3 = right after it. `age_clock_readback_fail`: after this round's `zfs snapshot`,
        the first `zfs get codevault:age_clock` (the read-back that verifies the stamp) fails once.
        """
        self.round_no += 1
        if boottime is not None:
            self.bt_file.write_text(f"{boottime}\n", encoding="utf-8")
        self.act_file.write_text(f"{sync_seconds}\n", encoding="utf-8")
        (self.p["remote_data"] / "projects" / "app.py").write_text(f"round {self.round_no}\n", encoding="utf-8")
        env = _build_snap_env(
            self.p,
            now_ts=now_ts,
            extra_env={
                "RSYNC_BIN": str(self.rsync),
                "TEST_BOOTTIME_FILE": str(self.bt_file),
                "TEST_RSYNC_ACTION_FILE": str(self.act_file),
            },
        )
        env.pop("CODE_VAULT_BOOTTIME", None)
        bt_file = self.bt_file

        with self.monkeypatch.context() as mp:
            for k, v in env.items():
                mp.setenv(k, v)
            mp.delenv("CODE_VAULT_BOOTTIME", raising=False)
            snap_mod = load_script_module(_snap_path(), f"snap_day_uncertain_{self.round_no}")
            mp.setattr(snap_mod, "get_host_boottime", lambda: (float(bt_file.read_text(encoding="utf-8")), None))

            boot_id_calls = {"n": 0}
            orig_boot_id = snap_mod.read_host_boot_id

            def _boot_id(path: str) -> tuple[str | None, str | None]:
                boot_id_calls["n"] += 1
                if boot_id_calls["n"] in boot_id_fail_calls:
                    return None, "injected boot_id read failure"
                return orig_boot_id(path)

            mp.setattr(snap_mod, "read_host_boot_id", _boot_id)

            orig_rb = snap_mod.cvc.run_bounded
            readback = {"armed": False}

            def _run_bounded(cmd: list[str], *a: Any, **kw: Any) -> Any:
                is_zfs = len(cmd) >= 2 and "fakezfs" in cmd[0]
                if readback["armed"] and is_zfs and cmd[1] == "get" and "codevault:age_clock" in cmd:
                    readback["armed"] = False
                    return 1, b"", b"injected read-back failure", None
                res = orig_rb(cmd, *a, **kw)
                if is_zfs and cmd[1] == "snapshot":
                    if snapshot_seconds:
                        _bump_clock(bt_file, snapshot_seconds)
                    readback["armed"] = age_clock_readback_fail
                return res

            mp.setattr(snap_mod.cvc, "run_bounded", _run_bounded)

            orig_save = snap_mod.save_host_state

            def _save(sp: str, st: dict[str, Any]) -> None:
                orig_save(sp, st)
                if power_loss_after_pending and any(
                    isinstance(r, dict) and r.get("stamp_pending") is True and r.get("held") is False
                    for r in st.get("snapshots", {}).values()
                ):
                    raise _PowerLoss()

            mp.setattr(snap_mod, "save_host_state", _save)
            try:
                rc: int | None = snap_mod.main([])
            except _PowerLoss:
                rc = None
            self.capsys.readouterr()
        return rc


def _assert_day0_survives_day8(rig: _Rig, s0_name: str, s1_name: str, day8_boottime: float) -> None:
    """Shared tail of the three reproductions: on day 8 the only real day-0 snapshot must survive."""
    props1 = {s["name"]: s for s in _zfs_snaps(rig.p)}[s1_name]["properties"]
    assert props1["codevault:age_lo"] == "86399"
    assert props1["codevault:age_clock"] == "86399", "the host lost the 2 seconds; the stamp says day 0"

    assert rig.run(now_ts=T0 + 8 * DAY, boottime=day8_boottime) == 0
    assert round_record(rig.p)["status"] == "backed_up"
    remaining = {s["name"]: s for s in _zfs_snaps(rig.p)}
    assert s0_name in remaining, (
        f"the only snapshot really created on day 0 ({s0_name}) was deleted and reported backed_up; "
        f"remaining={sorted(remaining)}"
    )
    assert len(remaining) == 3 and s1_name in remaining

    assert props1.get(PROP) == "1", "a snapshot whose day cannot be proven must carry day_uncertain=1"
    assert remaining[s1_name]["properties"].get(PROP) == "1", "day_uncertain is never cleared"
    assert PROP not in remaining[s0_name]["properties"]
    st = read_json(rig.p["host_state"])
    assert st["snapshots"][s1_name]["day_uncertain"] is True
    assert st["snapshots"][s1_name]["stamp_pending"] is False
    assert st["snapshots"][s0_name].get("day_uncertain", False) is False


def test_a1_power_loss_after_stamp_pending_keeps_real_day0_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reproduction 1: stamp_pending=True is on disk, power is cut before the post-creation reading."""
    rig = _Rig(tmp_path, monkeypatch, capsys)
    assert rig.run(now_ts=T0, boottime=BOOT0) == 0  # S0 at cumulative second 0
    s0_name = _zfs_snaps(rig.p)[0]["name"]

    # S1: counter reads 86399 before creation, the snapshot really exists at 86401 (next day).
    assert rig.run(
        now_ts=T0 + DAY, boottime=BOOT0 + DAY - 1, snapshot_seconds=2, power_loss_after_pending=True
    ) is None
    snaps = _zfs_snaps(rig.p)
    assert len(snaps) == 2
    s1_name = snaps[1]["name"]
    assert "codevault:age_clock" not in snaps[1]["properties"]
    assert read_json(rig.p["host_state"])["snapshots"][s1_name]["stamp_pending"] is True

    # Reboot. Time across boots is not counted, so the retry can only stamp 86399 (= day 0).
    rig.reboot(500)
    rig.run(now_ts=T0 + DAY + 600)
    _assert_day0_survives_day8(rig, s0_name, s1_name, 500 + 7 * DAY + 3600)


def test_a1_boot_id_unreadable_after_creation_keeps_real_day0_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reproduction 2: the boot_id read right after `zfs snapshot` fails once; the next round recovers."""
    rig = _Rig(tmp_path, monkeypatch, capsys)
    assert rig.run(now_ts=T0, boottime=BOOT0) == 0
    s0_name = _zfs_snaps(rig.p)[0]["name"]

    assert rig.run(now_ts=T0 + DAY, boottime=BOOT0 + DAY - 1, snapshot_seconds=2, boot_id_fail_calls=(3,)) == 1
    s1_name = _zfs_snaps(rig.p)[1]["name"]
    assert read_json(rig.p["host_state"])["snapshots"][s1_name]["stamp_pending"] is True

    rig.run(now_ts=T0 + DAY + 600, boottime=BOOT0 + DAY + 600)
    _assert_day0_survives_day8(rig, s0_name, s1_name, BOOT0 + DAY + 600 + 7 * DAY + 3600)


def test_a1_boot_id_unreadable_before_creation_keeps_real_day0_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reproduction 3: the boot_id read right before `zfs snapshot` fails once; the read after it works."""
    rig = _Rig(tmp_path, monkeypatch, capsys)
    assert rig.run(now_ts=T0, boottime=BOOT0) == 0
    s0_name = _zfs_snaps(rig.p)[0]["name"]

    # Round starts at 86399, the sync takes 2 s (really 86401), then the pre-creation read fails:
    # the 2 s are lost and the post-creation read re-anchors at 86399, so the stamp is written at once.
    rig.run(now_ts=T0 + DAY, boottime=BOOT0 + DAY - 1, sync_seconds=2, boot_id_fail_calls=(2,))
    snaps = _zfs_snaps(rig.p)
    assert len(snaps) == 2
    s1_name = snaps[1]["name"]
    flagged_at_creation = snaps[1]["properties"].get(PROP)

    _assert_day0_survives_day8(rig, s0_name, s1_name, BOOT0 + DAY + 1 + 7 * DAY + 3600)
    assert flagged_at_creation == "1", "known before creation: set atomically by `zfs snapshot -o`"


def test_a1_continuous_same_boot_round_is_not_flagged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The one path that leaves the flag unset: both readings under one boot_id, stamp written at once."""
    rig = _Rig(tmp_path, monkeypatch, capsys)
    assert rig.run(now_ts=T0, boottime=BOOT0, sync_seconds=30, snapshot_seconds=2) == 0
    snap = _zfs_snaps(rig.p)[0]
    assert PROP not in snap["properties"]
    assert snap["properties"]["codevault:age_clock"] == "32"
    assert read_json(rig.p["host_state"])["snapshots"][snap["name"]]["day_uncertain"] is False


def test_a1_flag_written_to_zfs_but_not_to_state_heals_even_with_unreadable_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Power loss between `zfs set codevault:day_uncertain=1` and the state save must not leave a
    permanent state-vs-ZFS mismatch: the next round re-marks every pending snapshot first, and it
    does so without needing the clock.
    """
    rig = _Rig(tmp_path, monkeypatch, capsys)
    assert rig.run(now_ts=T0, boottime=BOOT0) == 0
    assert rig.run(now_ts=T0 + 3600, boottime=BOOT0 + 3600, power_loss_after_pending=True) is None
    s1_name = _zfs_snaps(rig.p)[1]["name"]
    z = fakezfs.load_state(str(rig.p["zfs_state"]))
    z["datasets"][DATASET]["snapshots"][1]["properties"][PROP] = "1"
    fakezfs.save_state(str(rig.p["zfs_state"]), z)

    rig.reboot(700)
    assert rig.run(now_ts=T0 + 7200, boot_id_fail_calls=(1, 2, 3)) == 1  # clock unreadable all round
    rec = read_json(rig.p["host_state"])["snapshots"][s1_name]
    assert rec["day_uncertain"] is True and rec["stamp_pending"] is True
    assert read_json(rig.p["host_state"]).get("consistency_failure") is None

    assert rig.run(now_ts=T0 + 9000, boottime=2500) == 0
    rec = read_json(rig.p["host_state"])["snapshots"][s1_name]
    assert rec["day_uncertain"] is True and rec["stamp_pending"] is False


def _keep(cvc: Any, items: list[dict[str, Any]], now_age: int) -> set[str]:
    keep, warnings = cvc.select_snapshots_to_keep(items, now_age)
    assert warnings == []
    return keep


def _item(name: str, txg: int, age: int, *, uncertain: bool = False, complete: bool = True) -> dict[str, Any]:
    return {
        "name": name,
        "createtxg": txg,
        "creation": 1000 + txg,
        "complete": complete,
        "age_lo": age,
        "age_clock": age,
        "stamp_pending": False,
        "day_uncertain": uncertain,
    }


def test_a1_select_keeps_flagged_snapshots_without_taking_a_day_slot() -> None:
    snap_mod = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_day_uncertain_select")
    items = [
        _item("day0_real", 1, 10),
        _item("day0_flagged", 2, 86399, uncertain=True),
        _item("day1_a", 3, DAY + 5),
        _item("day1_b", 4, DAY + 500),
        _item("newest", 5, 20 * DAY),
    ]
    keep = _keep(snap_mod, items, 20 * DAY)
    assert keep == {"day0_real", "day0_flagged", "day1_b", "newest"}

    # Without the flag the later snapshot takes day 0's only slot (the behaviour being fixed).
    items[1]["day_uncertain"] = False
    assert "day0_real" not in _keep(snap_mod, items, 20 * DAY)

    # Retention is for ever: 40 days on, each day still keeps one point and the flagged one still stays.
    items[1]["day_uncertain"] = True
    keep_late = _keep(snap_mod, [*items[:4], _item("newest", 5, 40 * DAY)], 40 * DAY)
    assert keep_late == {"day0_real", "day0_flagged", "day1_b", "newest"}


def test_a1_consistency_check_compares_flag_between_state_and_zfs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = _Rig(tmp_path, monkeypatch, capsys)
    assert rig.run(now_ts=T0, boottime=BOOT0) == 0
    name = _zfs_snaps(rig.p)[0]["name"]
    snap_mod = load_script_module(_snap_path(), "snap_day_uncertain_verify")

    def _verify() -> list[str]:
        monkeypatch.setenv("FAKEZFS_STATE", str(rig.p["zfs_state"]))
        _ordered, errs = snap_mod.verify_host_state_matches_zfs(
            zfs_bin=fakezfs.__file__,
            dataset=DATASET,
            state=read_json(rig.p["host_state"]),
            state_corrupt=False,
        )
        return errs

    def _set_zfs(value: str | None) -> None:
        z = fakezfs.load_state(str(rig.p["zfs_state"]))
        props = z["datasets"][DATASET]["snapshots"][0]["properties"]
        props.pop(PROP, None)
        if value is not None:
            props[PROP] = value
        fakezfs.save_state(str(rig.p["zfs_state"]), z)

    def _set_state(value: Any) -> None:
        st = read_json(rig.p["host_state"])
        st["snapshots"][name]["day_uncertain"] = value
        write_json(rig.p["host_state"], st)

    assert _verify() == []

    _set_zfs("1")  # ZFS says uncertain, state does not
    assert any("day_uncertain mismatch" in e for e in _verify())
    _set_state(True)
    assert _verify() == []

    _set_zfs(None)  # the flag was removed from ZFS behind the host's back
    assert any("day_uncertain mismatch" in e for e in _verify())

    _set_zfs("yes")  # only unset or exactly "1" are valid
    assert any("invalid" in e and PROP in e for e in _verify())

    _set_zfs("1")
    _set_state("1")  # wrong type in state
    assert any("corrupt recorded day_uncertain" in e for e in _verify())

    # Records written before this field existed have no key: that means "not flagged".
    st = read_json(rig.p["host_state"])
    del st["snapshots"][name]["day_uncertain"]
    write_json(rig.p["host_state"], st)
    _set_zfs(None)
    assert _verify() == []
