"""`code-vault-snap list` and `code-vault-snap delete`: the administrator removes time points by hand on the PVE host.

A time point destroyed by hand (`zfs release` + `zfs destroy`) leaves host state claiming it, so every later round of
that computer fails its state-vs-ZFS check.  `delete` goes through the rounds' own pieces instead (the same lock, the
same check, the same destroy_snapshot as the retention cleanup), so the next round goes on as usual; and it deletes
nothing unless every check passes for every name.

The rounds here hand code-vault-snap a fixed sync result (the fake container writes the run marker and prints it), so
the tests need no rsync: what is under test is the host side.
"""

from __future__ import annotations

import fcntl
import subprocess
from pathlib import Path
from typing import Any

import pytest

import fakezfs
from conftest import FAKEZFS_BIN, read_json
from test_vault_snap import make_sync_result, round_record, run_snap, setup_single_snap_env

T0 = 1797150000
DATASET = "vault/sources/desktop"
SYNCED = {"desktop": {"sync_json": make_sync_result("__RUN_ID__"), "sync_rc": 0, "write_run_marker": True}}


def _vault_with_points(tmp_path: Path, count: int = 4) -> tuple[dict[str, Any], list[str]]:
    """A source with `count` time points made by real rounds 20 minutes apart; names oldest first."""
    p = setup_single_snap_env(tmp_path, min_interval_minutes=10)
    for i in range(count):
        res = run_snap(p, now_ts=T0 + i * 1200, pct_faults=SYNCED)
        assert res.returncode == 0, res.stderr
    assert round_record(p)["status"] == "backed_up"
    return p, _zfs_names(p)


def _zfs(p: dict[str, Any]) -> dict[str, Any]:
    return fakezfs.load_state(str(p["zfs_state"]))


def _zfs_names(p: dict[str, Any]) -> list[str]:
    return [s["name"] for s in _zfs(p)["datasets"][DATASET]["snapshots"]]


def _state_names(p: dict[str, Any]) -> list[str]:
    return sorted(read_json(p["host_state"])["snapshots"])


def _snap_cli(p: dict[str, Any], *argv: str) -> subprocess.CompletedProcess[str]:
    return run_snap(p, now_ts=T0 + 3 * 3600, argv=list(argv), extra_env={"TZ": "UTC"})


def _delete(p: dict[str, Any], *names: str, yes: bool = False) -> subprocess.CompletedProcess[str]:
    return _snap_cli(p, "delete", "--source", "desktop", *names, *(["--yes"] if yes else []))


def _next_round_status(p: dict[str, Any]) -> str:
    res = run_snap(p, now_ts=T0 + 4 * 3600, pct_faults=SYNCED)
    return round_record(p)["status"] + ("" if res.returncode == 0 else f" rc={res.returncode}: {res.stderr}")


def _destructive_calls(p: dict[str, Any]) -> list[list[str]]:
    return [c for c in _zfs(p)["history"] if c[0] in ("release", "destroy")]


def _set_fail_rules(p: dict[str, Any], rules: list[dict[str, Any]]) -> None:
    z = _zfs(p)
    z["fail_rules"] = rules
    fakezfs.save_state(str(p["zfs_state"]), z)


def test_list_shows_the_time_points_newest_first_and_marks_the_newest(tmp_path: Path) -> None:
    p, names = _vault_with_points(tmp_path, 3)
    res = _snap_cli(p, "list", "--source", "desktop")
    assert res.returncode == 0, res.stderr
    lines = res.stdout.splitlines()
    assert lines[0] == f"desktop 共 3 个时间点（{DATASET}，从新到旧）："
    assert [line.split()[0] for line in lines[1:]] == names[::-1]
    assert lines[1].endswith("完整  最新，不能删") and "2026-12-13 09:00:00 UTC" in lines[1]
    assert not any("最新" in line for line in lines[2:])
    assert [c[0] for c in _zfs(p)["history"]][-1] == "list"     # read only


def test_without_yes_delete_only_previews(tmp_path: Path) -> None:
    p, names = _vault_with_points(tmp_path)
    state_before = p["host_state"].read_bytes()
    res = _delete(p, names[1], names[0])
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines() == [
        f"desktop（{DATASET}）要删除 2 个时间点：",
        f"  {names[0]}  2026-12-13 08:20:00 UTC  完整",            # oldest first, whatever order they were typed in
        f"  {names[1]}  2026-12-13 08:40:00 UTC  完整",
        "这次只是预览，什么都没删。核对无误后加 --yes 再运行一次",
    ]
    assert _zfs_names(p) == names and p["host_state"].read_bytes() == state_before
    assert _destructive_calls(p) == []


def test_delete_keeps_host_state_and_zfs_in_step_so_the_next_round_goes_on(tmp_path: Path) -> None:
    """The bug this command removes: by hand the next round fails; through `delete` it is backed up."""
    p, names = _vault_with_points(tmp_path)
    res = _delete(p, names[0], names[2], yes=True)
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines()[-3:] == [f"已删除 {names[0]}", f"已删除 {names[2]}", "删完了：desktop 删除了 2 个时间点"]
    assert _zfs_names(p) == [names[1], names[3]]
    assert _state_names(p) == sorted([names[1], names[3]])
    assert [c[:2] for c in _destructive_calls(p)] == [
        ["release", "vault"], ["destroy", f"{DATASET}@{names[0]}"],
        ["release", "vault"], ["destroy", f"{DATASET}@{names[2]}"],
    ]
    logs = Path(p["snap_log"]).read_text(encoding="utf-8")
    assert f"delete command destroyed {DATASET}@{names[0]}" in logs
    assert _next_round_status(p) == "backed_up"
    assert names[1] in _zfs_names(p) and names[3] in _zfs_names(p)

    # the same time point destroyed by hand instead: host state still has it, the next round fails
    by_hand, hand_names = _vault_with_points(tmp_path / "by_hand")
    for verb in (["release", "vault"], ["destroy"]):
        subprocess.run([FAKEZFS_BIN, *verb, f"{DATASET}@{hand_names[0]}"],
                       env={"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(by_hand["zfs_state"])}, check=True)
    assert _next_round_status(by_hand).startswith("failed")


def test_any_bad_name_means_nothing_is_deleted(tmp_path: Path) -> None:
    p, names = _vault_with_points(tmp_path)
    state_before = p["host_state"].read_bytes()
    for bad, why in (
        (names[-1], f"{names[-1]} 是最新的时间点，不能删"),
        ("code-20261213T070000Z-00000000", "没有这个时间点：code-20261213T070000Z-00000000"),
        ("../code-x", "不是时间点的名字：../code-x"),
        (f"{DATASET}@{names[1]}", f"不是时间点的名字：{DATASET}@{names[1]}"),
        (names[0], f"名字重复：{names[0]}"),
    ):
        res = _delete(p, names[0], bad, yes=True)
        assert res.returncode == 1, bad
        assert f"[停止] {why}" in res.stderr and "什么都没删" in res.stderr, res.stderr
        assert _zfs_names(p) == names and p["host_state"].read_bytes() == state_before
        assert _destructive_calls(p) == []


def test_a_hold_that_is_not_the_vaults_means_nothing_is_deleted(tmp_path: Path) -> None:
    p, names = _vault_with_points(tmp_path)
    subprocess.run([FAKEZFS_BIN, "hold", "keep-audit", f"{DATASET}@{names[1]}"],
                   env={"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(p["zfs_state"])}, check=True)
    res = _delete(p, names[0], names[1], yes=True)
    assert res.returncode == 1
    assert f"[停止] {names[1]} 上还有别的锁（keep-audit），不是保险库加的，不删" in res.stderr
    assert _zfs_names(p) == names and _destructive_calls(p) == []


def test_host_state_that_does_not_match_zfs_means_nothing_is_deleted(tmp_path: Path) -> None:
    p, names = _vault_with_points(tmp_path)
    subprocess.run([FAKEZFS_BIN, "release", "vault", f"{DATASET}@{names[2]}"],     # out of band
                   env={"PATH": "/usr/bin:/bin", "FAKEZFS_STATE": str(p["zfs_state"])}, check=True)
    res = _delete(p, names[0], yes=True)
    assert res.returncode == 1
    assert "[停止] 宿主机记下的时间点和 ZFS 对不上，什么都没删" in res.stderr and "missing live 'vault' hold" in res.stderr
    assert _zfs_names(p) == names
    assert [c for c in _destructive_calls(p) if c[0] == "destroy"] == []


def test_a_running_round_means_nothing_is_deleted(tmp_path: Path) -> None:
    p, names = _vault_with_points(tmp_path)
    with open(p["snap_lock"], "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        res = _delete(p, names[0], yes=True)
    assert res.returncode == 1 and "备份正在进行" in res.stderr
    assert _zfs_names(p) == names and _destructive_calls(p) == []
    assert _delete(p, names[0], yes=True).returncode == 0       # free again


def test_a_failed_destroy_stops_with_the_vault_hold_back_and_state_still_matching(tmp_path: Path) -> None:
    p, names = _vault_with_points(tmp_path)
    _set_fail_rules(p, [{"cmd": "destroy", "target": names[1], "rc": 1, "stderr": "dataset is busy (simulated)"}])
    res = _delete(p, names[0], names[1], names[2], yes=True)
    assert res.returncode == 1
    assert f"已删除 {names[0]}" in res.stdout
    assert f"[停止] 删除 {names[1]} 没有成功" in res.stderr and "dataset is busy (simulated)" in res.stderr
    assert "它和后面的 1 个时间点都还在；已经删了 1 个" in res.stderr
    assert _zfs_names(p) == names[1:]
    holds = {s["name"]: s["holds"] for s in _zfs(p)["datasets"][DATASET]["snapshots"]}
    assert "vault" in holds[names[1]] and "vault" in holds[names[2]]
    assert read_json(p["host_state"])["snapshots"][names[1]]["held"] is True
    _set_fail_rules(p, [])
    assert _next_round_status(p) == "backed_up"


def test_a_failed_destroy_whose_hold_cannot_come_back_is_marked_and_mended_by_the_next_round(tmp_path: Path) -> None:
    p, names = _vault_with_points(tmp_path)
    _set_fail_rules(p, [
        {"cmd": "destroy", "target": names[0], "rc": 1, "stderr": "dataset is busy (simulated)"},
        {"cmd": "hold", "target": names[0], "rc": 1, "stderr": "hold failed (simulated)", "once": True},
    ])
    res = _delete(p, names[0], yes=True)
    assert res.returncode == 1 and "failed to restore vault hold" in res.stderr
    assert _zfs_names(p) == names
    assert read_json(p["host_state"])["snapshots"][names[0]]["held"] is False   # never claims a hold ZFS lacks
    _set_fail_rules(p, [])
    assert _next_round_status(p) == "backed_up"                                  # the round puts the hold back
    held = {s["name"]: s["holds"] for s in _zfs(p)["datasets"][DATASET]["snapshots"]}[names[0]]
    assert "vault" in held


@pytest.mark.parametrize(
    "argv, why",
    [
        (["delete", "--source", "desktop"], "delete requires at least one time point name"),
        (["delete", "code-20261213T082000Z-00000000"], "delete requires --source <name>"),
        (["list"], "list requires --source <name>"),
        (["list", "--source", "desktop", "--yes"], "unknown argument for list: --yes"),
        (["run", "--yes"], "unknown argument for run: --yes"),
        (["delete", "--source", "desktop", "--no-prune", "x"], "unknown argument for delete: --no-prune"),
        (["remove", "--source", "desktop"], "usage: code-vault-snap"),
        (["delete", "--source", "laptop", "code-20261213T082000Z-00000000"], "unknown source in snap.json: laptop"),
    ],
)
def test_usage_errors_exit_2_and_touch_nothing(tmp_path: Path, argv: list[str], why: str) -> None:
    p = setup_single_snap_env(tmp_path)
    res = _snap_cli(p, *argv)
    assert res.returncode == 2 and why in res.stderr
    assert [c for c in _zfs(p)["history"] if c[0] != "list"] == []
