"""tests/zfs_it.sh needs root and real ZFS, so the regular tests never run it, and a change to a setting or a program
can leave it behind: the retention change dropped keep_* from the computer's settings and snap.json, the drill still
wrote them, and it stopped at step 2 on the host.  These checks read what the drill writes and calls and hold it
against the current programs, so such a drift fails here first."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from conftest import AGENT_BIN, CODE_VAULT_SNAP_BIN, CODE_VAULT_SYNC_BIN, SYSTEM_DIR, TESTS_DIR, load_script_module

DRILL = (TESTS_DIR / "zfs_it.sh").read_text(encoding="utf-8")
agent = load_script_module(Path(AGENT_BIN), "zfs_it_guard_agent")
snap = load_script_module(Path(CODE_VAULT_SNAP_BIN), "zfs_it_guard_snap")
sync = load_script_module(Path(CODE_VAULT_SYNC_BIN), "zfs_it_guard_sync")


def drill_file(target: str, work: Path) -> Path:
    """The file the drill writes with `cat > "$TARGET" <<EOF`: ${UID_*} become a UID, every other ${VAR} a path."""
    m = re.search(rf'^cat > "\${target}" <<EOF\n(.*?)^EOF$', DRILL, re.M | re.S)
    assert m, f"the drill no longer writes ${target}"
    body = re.sub(r"\$\{UID_[A-Z]+\}", "101000", m.group(1))
    body = re.sub(r"\$\{([A-Z_]+)\}", lambda v: str(work / v.group(1).lower()), body)
    path = work / f"{target.lower()}.json"
    path.write_text(body, encoding="utf-8")
    return path


@pytest.mark.parametrize("target", ["SRC_CONFIG_DESK", "SRC_CONFIG_LAP"])
def test_the_computers_settings_in_the_drill_are_ones_the_computer_accepts(tmp_path: Path, target: str) -> None:
    vault, err = agent._read_local_config_vault(str(drill_file(target, tmp_path)))
    assert err is None and vault is not None, err


def test_the_drills_snap_json_is_one_code_vault_snap_accepts(tmp_path: Path) -> None:
    raw: dict[str, Any] = json.loads(drill_file("SNAP_CONFIG", tmp_path).read_text(encoding="utf-8"))
    assert set(raw) <= snap.ALLOWED_SNAP_CONFIG_KEYS, sorted(set(raw) - snap.ALLOWED_SNAP_CONFIG_KEYS)
    for name, src in raw["sources"].items():
        assert set(src) <= snap.ALLOWED_SNAP_SOURCE_KEYS, (name, sorted(set(src) - snap.ALLOWED_SNAP_SOURCE_KEYS))


def test_the_drills_sync_json_is_one_code_vault_sync_accepts(tmp_path: Path) -> None:
    cfg, err = sync.load_sync_config(str(drill_file("SYNC_CONFIG", tmp_path)))
    assert err is None and cfg is not None, err


def test_every_program_the_drill_runs_is_in_system() -> None:
    called = set(re.findall(r"\$\{(?:SYS_DIR|PC_SYS_DIR|ORIG_SYS_DIR)\}/([A-Za-z][A-Za-z0-9_.-]*)", DRILL))
    assert called and not {name for name in called if not (SYSTEM_DIR / name).is_file()}


def test_the_drills_steps_are_numbered_out_of_one_total() -> None:
    labels = re.findall(r'^echo "\[(\d+)([a-z]?)/(\d+)\]', DRILL, re.M)
    whole = [int(n) for n, sub, _total in labels if not sub]
    assert {int(total) for _n, _sub, total in labels} == {max(whole)} and whole == list(range(1, max(whole) + 1)), labels
