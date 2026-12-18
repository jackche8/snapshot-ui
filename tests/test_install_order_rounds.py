"""install.sh stopped while it swaps the programs (deploy/pve/install.sh step 3): the timer stays off until a rerun.

install.sh puts the v2 code_vault_common.py on the host, then the container's common and code-vault-sync, then the
host's code-vault-snap, gate, intake and live, holding code-vault-snap's lock.  Between the first and the last of these
the host and the sync container hold a mix of f3d0b72 and v2 that cannot back up: the v2 common no longer has the
retention floors f3d0b72's programs read, and each side's sync contract has keys the other refuses.  So a stop there
leaves the timer stopped and disabled (lib.sh's swap marker remembers it was on) and says to run install.sh again;
the rerun puts the rest, turns the timer back on, and the next round backs up.  A stop before the swap (here: a round
holding the lock) puts the timer back as it was.

Real install.sh against the fake pct / zfs / systemctl of test_pve_deploy; the rounds are real code-vault-snap and
code-vault-sync with the programs the install left (test_pve_deploy._next_round), the computer still on f3d0b72's
agent and settings (the rounds use the settings cached in the sync container).
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from conftest import read_json
from test_pve_deploy import A_DOC, Pve, _next_round, _programs, pve_fixture  # noqa: F401  (pve_fixture: the fixture)
from test_rejoin_then_round import f3  # noqa: F401  (f3: the fixture)

TIMER = "code-vault-snap.timer"
MARK = "programs-swap-unfinished"
V2, F3 = "v2", "f3d0b72"
# where the swap stops (how; the program it cannot put; what the rounds' programs are then: host snap, host common,
# container sync, container common)
STOPS = {
    "host_common": ("blocked", "/usr/local/sbin/code_vault_common.py", "写不进 /usr/local/sbin/code_vault_common.py",
                    (F3, F3, F3, F3)),
    "ct_common": ("push", "/usr/local/bin/.code_vault_common.py.install-new", "推不进容器 120 的 /usr/local/bin/code_vault_common.py",
                  (F3, V2, F3, F3)),
    "ct_sync": ("push", "/usr/local/bin/.code-vault-sync.install-new", "推不进容器 120 的 /usr/local/bin/code-vault-sync",
                (F3, V2, F3, V2)),
    "host_snap": ("blocked", "/usr/local/sbin/code-vault-snap", "写不进 /usr/local/sbin/code-vault-snap",
                  (F3, V2, V2, V2)),
    "host_live": ("blocked", "/usr/local/sbin/code-vault-live", "写不进 /usr/local/sbin/code-vault-live",
                  (V2, V2, V2, V2)),
}


def _timer(pve: Pve) -> tuple[bool, bool]:
    state = pve.state
    return bool(state["enabled"].get(TIMER)), bool(state["active"].get(TIMER))


def _which(pve: Pve) -> tuple[str, ...]:
    p = _programs(pve)
    return (p["host code-vault-snap"], p["host code_vault_common.py"], p["ct code-vault-sync"], p["ct code_vault_common.py"])


def _stop_install(pve: Pve, case: str):
    how, path, _said, _left = STOPS[case]
    if how == "blocked":                          # the temporary file cannot be written: as on a full or read-only disk
        blocker = pve.root / str(Path(path).parent).lstrip("/") / f".{Path(path).name}.install-new"
        (blocker / "x").mkdir(parents=True)
        res = pve.install()
        shutil.rmtree(blocker)
        return res
    return pve.install(FAKE_PCT_FAIL_PUSH=path)


@pytest.mark.parametrize("case", STOPS)
def test_an_install_stopped_in_the_swap_keeps_the_timer_off_and_a_rerun_completes_it(
        pve: Pve, f3: Path, tmp_path: Path, case: str) -> None:  # noqa: F811  (f3: the fixture's value)
    pve.existing_vault()
    pve.put_doc(A_DOC)
    res = _stop_install(pve, case)
    _how, _path, said, left = STOPS[case]
    assert res.returncode != 0 and said in res.stderr and "[完成] 迁移" in res.stdout, res.stdout + res.stderr
    assert "[注意] 程序没有换完" in res.stderr and "修好后重新运行 install.sh，换完会恢复定时备份" in res.stderr, res.stderr
    assert "[恢复]" not in res.stdout
    assert _timer(pve) == (False, False), "stopped and disabled: no round with mixed programs, not even after a reboot"
    assert (pve.var / MARK).read_text() == "on\n", "how the timer was before the swap"
    assert _which(pve) == left
    assert not list(pve.root.rglob("*.install-new")), "no half-written file is left"

    again = pve.install()
    assert again.returncode == 0, again.stdout + again.stderr
    assert "[注意] 上次运行换程序换到一半停下了" in again.stdout
    assert set(_programs(pve).values()) == {V2} and _timer(pve) == (True, True) and not (pve.var / MARK).exists()
    nxt = _next_round(pve, f3, tmp_path / "round")
    assert (nxt["rc"], nxt["report"].get("status"), len(nxt["snapshots"]), nxt["pulled"]) == (0, "backed_up", 2, True), nxt["out"]
    assert nxt["fallback"], "the computer is not upgraded yet: the settings cached in the sync container"
    assert nxt["applied"] == read_json(pve.var / "web" / "config" / "desktop.json")["revision"]


@pytest.mark.parametrize("case", [c for c in STOPS if len(set(STOPS[c][3])) == 2])
def test_the_mixed_programs_a_stopped_swap_leaves_cannot_back_up(
        pve: Pve, f3: Path, tmp_path: Path, case: str) -> None:  # noqa: F811  (f3: the fixture's value)
    """Why the timer stays off: a round with the programs such a stop leaves fails (and deletes nothing)."""
    pve.existing_vault()
    res = _stop_install(pve, case)
    assert res.returncode != 0, res.stdout + res.stderr
    nxt = _next_round(pve, f3, tmp_path / "round")
    assert nxt["rc"] != 0 and not nxt["pulled"], nxt["out"]
    assert len(nxt["snapshots"]) == 1, "the snapshot from before is still there and no new one was taken"


def test_an_install_stopped_before_the_swap_puts_the_timer_back(pve: Pve) -> None:
    """The migration stops (the sync container's state file cannot be written): nothing was swapped, so the timer is
    on again, and snap.json still has the retired keys (they go after the migration, under the lock)."""
    pve.existing_vault()
    before = (pve.conf / "snap.json").read_bytes()
    res = pve.install(FAKE_PCT_FAIL_HELPER="write-state")
    assert res.returncode != 0 and "迁移没有完成" in res.stderr, res.stdout + res.stderr
    assert "[恢复] 定时备份照原来的样子重新启用" in res.stdout and _timer(pve) == (True, True)
    assert set(_programs(pve).values()) == {F3} and (pve.conf / "snap.json").read_bytes() == before
    assert not (pve.var / MARK).exists() and "程序没有换完" not in res.stderr
