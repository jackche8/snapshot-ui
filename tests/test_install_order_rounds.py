"""An install stopped half way (design §9, deploy/pve/install.sh step 3): the rounds the timer runs meanwhile.

install.sh puts the v2 code_vault_common.py on the host, then the container's common and sync, then the host's
code-vault-snap.  An install that stops after any of these resumes the timer; each state it can leave behind must back
up as f3d0b72 did on both sides, the calling convention from before part B: the f3d0b72 host hands the container no
page settings, so the computer's own config decides, whatever a page document says.

Real programs: code-vault-snap and code-vault-sync of f3d0b72 (git) and of this tree, each with the common next to it,
the f3d0b72 agent on the computer, rrsync, rsync.  Fakes: pct, ssh, zfs (fakezfs).  The same timeline in each state,
compared round for round with f3d0b72 on both sides: exit code, what went over ssh, the report the computer accepted,
the dataset (snapshots, holds, properties, retention), the host's state and the mirror.  Only run ids differ (uuid4).

Either side alone on v2 fails every round, which is why the install order is common first, then the programs:
  host f3d0b72, container v2: the f3d0b72 common refuses the result's applied_revision and selected_sizes
  host v2, container f3d0b72: the f3d0b72 sync refuses --host-config-stdin
"""

from __future__ import annotations

import concurrent.futures
import json
import re
import shutil
from pathlib import Path
from typing import Any

import pytest

import fakezfs
from conftest import SYSTEM_DIR, read_json, write_json
from test_rejoin_then_round import DATASET, PC_HOST, PC_VAULT, SRC, T_SEED, World, f3  # noqa: F401  (f3: fixture)

DAY = 86400
# (seconds after the first round, what happens before it)
TIMELINE = [
    (0, "first"),                  # first round: synced, the first snapshot
    (5 * 60, "throttled"),         # min_interval_minutes: no sync at all
    (15 * 60, "not_due"),          # every_minutes 20: the config is fetched, nothing else
    (25 * 60, "change"),           # due: synced, a new snapshot
    (50 * 60, "offline"),          # the computer cannot be reached: no report, the counter goes up
    (75 * 60, "change"),           # back: synced, the report carries the missed round
    (8 * DAY, "change"),           # day 8: keep_all_days 7 runs out, day 0 keeps one snapshot (keep_daily_days)
    (8 * DAY + 25 * 60, "none"),   # one more due round with nothing changed
]
# A page document that is not the computer's config: with the f3d0b72 host it is not read.
PAGE_DOC = {"schema": 2, "revision": 1, "updated_at": "2026-12-13T10:00:00Z",
            "globals": {"exclude": [], "keep_env": False, "respect_gitignore": False},
            "units": [{"path": "/data/docs", "include": None, "exclude": []}]}


@pytest.fixture(scope="module")
def programs(f3: Path, tmp_path_factory: pytest.TempPathFactory) -> dict[str, tuple[Path, Path]]:  # noqa: F811  (f3: the fixture's value)
    """(host, container) program directories for each state an install can stop in."""
    base = tmp_path_factory.mktemp("programs")

    def with_v2_common(name: str) -> Path:
        out = base / name
        shutil.copytree(f3, out)
        shutil.copy2(SYSTEM_DIR / "code_vault_common.py", out / "code_vault_common.py")
        return out

    host_half, ct_half = with_v2_common("host"), with_v2_common("ct")
    return {
        "before": (f3, f3),                   # nothing put yet (or the host's common failed)
        "host_common": (host_half, f3),       # the host's common is v2
        "ct_common": (host_half, ct_half),    # and the container's
        "ct_sync": (host_half, SYSTEM_DIR),   # and the container's sync: only the host's code-vault-snap is old
        "ct_only": (f3, SYSTEM_DIR),          # counterexample: the container first, the host untouched
        "host_only": (SYSTEM_DIR, f3),        # counterexample: the host first (the order before this ruling)
    }


def _run(tmp: Path, f3_dir: Path, host: Path, ct: Path) -> tuple[World, list[dict[str, Any]]]:
    w = World(tmp, f3_dir)
    write_json(w.web / "config" / f"{SRC}.json", PAGE_DOC)
    hcfg = w.p["sync_ctx"]["hosts_map"][f"{PC_HOST}:22"]
    rounds = []
    for i, (dt, what) in enumerate(TIMELINE):
        if what == "change":
            w.put(f"projects/app/round{i}.txt", f"{i}\n")
        if what == "offline":
            hcfg["unreachable"] = "Connection timed out"
        proc = w.round(T_SEED + dt, host=host, ct=ct)
        hcfg.pop("unreachable", None)
        mirror = w.p["mountpoint"]
        rounds.append({
            "what": what, "rc": proc.returncode, "ssh": w.ssh_calls(),
            "report": read_json(w.report) if w.report.exists() else None,
            "dataset": {k: v for k, v in fakezfs.load_state(str(w.p["zfs_state"]))["datasets"][DATASET].items()
                        if k != "mountpoint"},
            "host_state": {f.name: read_json(f) for f in sorted((tmp / "w" / "host_sources_state").glob("*.json"))},
            "mirror": {str(f.relative_to(mirror)): f.read_text(errors="replace")
                       for f in sorted(mirror.rglob("*")) if f.is_file()},
            "stderr": proc.stderr,
        })
    return w, rounds


def _same_but_run_ids(rounds: list[dict[str, Any]]) -> Any:
    """The rounds with each run id (and the 8 characters of it in snapshot names) numbered in order of appearance."""
    text = json.dumps([{k: v for k, v in r.items() if k != "stderr"} for r in rounds], sort_keys=True)
    ids: list[str] = []
    for m in re.finditer(r"\b[0-9a-f]{32}\b", text):
        if m.group() not in ids:
            ids.append(m.group())
    for n, rid in enumerate(ids):
        text = text.replace(rid, f"run{n:02d}" + "-" * 27).replace(rid[:8], f"run{n:02d}--")
    return json.loads(text)


STATES = ("before", "host_common", "ct_common", "ct_sync")


@pytest.fixture(scope="module")
def timelines(f3: Path, programs: dict[str, tuple[Path, Path]],  # noqa: F811  (f3: the fixture's value)
              tmp_path_factory: pytest.TempPathFactory) -> dict[str, list[dict[str, Any]]]:
    """The timeline in each state, side by side (each in its own directories; the rounds are subprocesses)."""
    dirs = {state: tmp_path_factory.mktemp(state) for state in STATES}
    with concurrent.futures.ThreadPoolExecutor(len(STATES)) as pool:
        futures = {state: pool.submit(_run, dirs[state], f3, *programs[state]) for state in STATES}
        return {state: future.result()[1] for state, future in futures.items()}


@pytest.fixture(scope="module")
def f3d0b72_rounds(timelines: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    return timelines["before"]


def test_the_timeline_with_f3d0b72_on_both_sides(f3d0b72_rounds: list[dict[str, Any]]) -> None:
    """What the comparison stands on: each round of the timeline did what it is there for."""
    r = {i: x for i, x in enumerate(f3d0b72_rounds)}
    sync = ["zfsbackup:config", "root:rsync", "root:rsync", "zfsbackup:report"]
    names = [[s["name"] for s in x["dataset"]["snapshots"]] for x in f3d0b72_rounds]
    assert all(x["rc"] == 0 for x in f3d0b72_rounds), [x["stderr"] for x in f3d0b72_rounds]
    assert (r[0]["ssh"], len(names[0]), r[0]["report"]["status"]) == (sync, 1, "backed_up")
    assert r[1]["ssh"] == [] and "throttled by min_interval_minutes" in r[1]["stderr"]
    assert r[2]["ssh"] == ["zfsbackup:config"] and names[2] == names[0]
    assert r[3]["ssh"] == sync and len(names[3]) == 2
    assert r[4]["report"] == r[3]["report"] and names[4] == names[3], "offline: no report, no snapshot"
    assert r[4]["host_state"][f"{SRC}.json"]["unreachable_since_last_report"]["count"] == 1
    assert r[5]["ssh"] == sync and len(names[5]) == 3 and r[5]["report"]["unreachable_since_last_report"]["count"] == 1
    assert len(names[6]) == 2 and names[6][0] in names[5], "day 8: day 0 keeps one of its three"
    assert all(s["holds"] for s in r[7]["dataset"]["snapshots"]), "every kept snapshot is held"
    assert r[7]["report"]["status"] == "backed_up" and r[7]["report"]["effective_config"]["dirs"] == PC_VAULT["dirs"]
    assert not any(k.startswith("docs/") for k in r[7]["mirror"]), "the page document is not what is backed up"


@pytest.mark.parametrize("state", STATES[1:])
def test_each_state_an_install_can_stop_in_backs_up_round_for_round_as_f3d0b72(
        state: str, timelines: dict[str, list[dict[str, Any]]]) -> None:
    assert _same_but_run_ids(timelines[state]) == _same_but_run_ids(timelines["before"])


@pytest.mark.parametrize("state, why", [
    ("ct_only", "sync-result contains unknown keys: ['applied_revision', 'selected_sizes']"),
    ("host_only", "unexpected argument: --host-config-stdin"),
])
def test_either_side_alone_on_v2_fails_every_round(state: str, why: str, f3: Path,  # noqa: F811  (f3: the fixture's value)
                                                   programs: dict[str, tuple[Path, Path]], tmp_path: Path) -> None:
    w = World(tmp_path, f3)
    write_json(w.web / "config" / f"{SRC}.json", {**PAGE_DOC, "units": [
        {"path": d, "include": None, "exclude": []} for d in PC_VAULT["dirs"]]})   # what the migration writes
    for dt in (0, 25 * 60):
        proc = w.round(T_SEED + dt, host=programs[state][0], ct=programs[state][1])
        assert proc.returncode != 0 and why in proc.stderr, proc.stderr
        assert read_json(w.report)["status"] == "failed"
    assert fakezfs.load_state(str(w.p["zfs_state"]))["datasets"][DATASET]["snapshots"] == []
