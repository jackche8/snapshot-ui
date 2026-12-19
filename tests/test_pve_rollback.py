"""rollback.sh (deploy/pve/), and what install.sh and rollback.sh leave of the timer when they stop: run against the fake
pct / zfs / systemctl / findmnt / umount of test_pve_deploy in a throw-away root.  What these cannot show is how a real
PVE host behaves (the snapshot automounts in the sync container, systemd); tests/zfs_it.sh drills the real rollback.
"""

from __future__ import annotations

import fcntl
import shutil
from pathlib import Path

import pytest

from conftest import SYSTEM_DIR, read_json, write_json
from test_pve_deploy import CT_PROGRAMS, CVC, HOST_PROGRAMS, PC_VAULT, Pve, _next_round, _programs, f3d, pve_fixture  # noqa: F401
from test_rejoin_then_round import PC_VAULT as ROUND_PC, f3  # noqa: F401  (f3, pve_fixture: the fixtures)


def test_rollback_switches_the_page_off_and_touches_no_snapshot(pve: Pve) -> None:
    pve.existing_vault()
    assert pve.install().returncode == 0
    (pve.var / "web" / "config" / "desktop.json").write_text('{"dirs": ["/data/projects"]}')
    (pve.var / "web" / "request" / "desktop.json").write_text('{"nonce": "web-1"}')
    pve.edit(lambda s: (s["zfs_log"].clear(), s["pct_log"].clear()))

    res = pve.run("rollback.sh")
    assert res.returncode == 0, res.stdout + res.stderr
    state = pve.state
    assert state["active"]["code-vault-gate.service"] is False and state["active"]["code-vault-intake.path"] is False
    assert state["active"]["code-vault-live.socket"] is False and state["enabled"]["code-vault-live.socket"] is False
    assert state["active"]["code-vault-snap.timer"] is True
    assert state["cts"]["121"]["running"] is False and "121" in state["cts"]
    assert not state["zfs_log"] and not {"destroy", "push"} & pve.verbs("pct")
    assert not list((pve.var / "web" / "config").iterdir()) and not list((pve.var / "web" / "request").iterdir())
    kept = next((pve.var / "rollback").iterdir())
    assert (kept / "config" / "desktop.json").read_text() == '{"dirs": ["/data/projects"]}'
    assert (pve.sbin / "code-vault-snap").read_bytes() == (SYSTEM_DIR / "code-vault-snap").read_bytes()
    assert "/etc/code-vault/config.json" in res.stdout and "vault-managed.json" not in res.stdout

    res = pve.run("rollback.sh", "--programs")
    assert res.returncode == 0, res.stdout + res.stderr
    assert (pve.sbin / "code-vault-snap").read_bytes() == f3d("code-vault-snap")
    assert (pve.root / "ct/120/usr/local/bin/code-vault-sync").read_bytes() == f3d("code-vault-sync")
    assert not pve.state["zfs_log"] and "destroy" not in pve.verbs("pct")

    # And forward again: install.sh brings the new programs and the page back.
    res = pve.install()
    assert res.returncode == 0, res.stdout + res.stderr
    assert (pve.sbin / "code-vault-snap").read_bytes() == (SYSTEM_DIR / "code-vault-snap").read_bytes()
    assert pve.state["active"]["code-vault-gate.service"] and pve.state["cts"]["121"]["running"]


@pytest.mark.parametrize("case", ["fresh", "not_f3d0b72", "missing"])
def test_rollback_of_programs_changes_nothing_unless_it_has_the_f3d0b72_programs_to_put_back(pve: Pve, case: str) -> None:
    """Q3: rollback.sh checks the programs it would put back (first_backup) against deploy/pve/baseline-f3d0b72.sha256
    before it changes anything, the page included; a fresh host has none."""
    if case == "fresh":
        assert pve.install(SYNC_CTID="120", SYNC_IP="192.168.1.60/24", VAULT_QUOTA="180G").returncode == 0
    else:
        pve.existing_vault()
        assert pve.install().returncode == 0
        first = pve.root / read_json(pve.conf / "web.json")["first_backup"].lstrip("/")
        if case == "not_f3d0b72":
            (first / "ct" / "code-vault-sync").write_bytes(f3d("code-vault-sync") + b"# changed\n")
        else:
            (first / "host" / "code_vault_common.py").unlink()
    before = pve.files()
    pve.edit(lambda s: s["systemctl_log"].clear())
    res = pve.run("rollback.sh", "--programs")
    said = {"fresh": "全新部署", "not_f3d0b72": "这些程序不是 f3d0b72", "missing": "这些程序不是 f3d0b72"}[case]
    assert res.returncode != 0 and said in res.stderr and "什么都没有改" in res.stderr, res.stdout + res.stderr
    if case != "fresh":
        assert {"not_f3d0b72": "ct/code-vault-sync", "missing": "host/code_vault_common.py"}[case] in res.stderr
    assert pve.files() == before and not pve.state["systemctl_log"], "not even the page is switched off"


# ---------------------------------------------------------------- the timer when a run stops; rollback (subtask 5 step 4)

TIMER = "code-vault-snap.timer"
CT_COMMON_PUSH = "/usr/local/bin/.code_vault_common.py.install-new"
MARK = "programs-swap-unfinished"
RETIRED = ("keep_all_days", "keep_daily_days_floor", "report_timeout_seconds")


def _timer(pve: Pve) -> tuple[bool, bool]:
    state = pve.state
    return bool(state["enabled"].get(TIMER)), bool(state["active"].get(TIMER))


@pytest.mark.parametrize("case", ["install_on", "install_off", "rollback_on", "rollback_off"])
def test_a_run_that_stops_before_the_swap_leaves_the_timer_as_it_found_it(pve: Pve, case: str) -> None:
    """Coordinator's ruling: install.sh and rollback.sh that stop before they put any program put the timer back as it
    was before they ran, never simply on: on again only if it was enabled and running; otherwise it stays off and
    stderr says so.  (install.sh: its migration stops; rollback.sh: a round holds code-vault-snap's lock.)"""
    script, before = case.split("_")
    pve.existing_vault()
    if script == "rollback":
        assert pve.install().returncode == 0
    if before == "off":
        pve.edit(lambda s: (s["enabled"].update({TIMER: False}), s["active"].update({TIMER: False})))
    was, programs = _timer(pve), _programs(pve)
    if script == "install":
        res, stop = pve.install(FAKE_PCT_FAIL_HELPER="write-state"), "迁移没有完成"
    else:
        pve.snap_lock.parent.mkdir(parents=True, exist_ok=True)
        with open(pve.snap_lock, "a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            res, stop = pve.run("rollback.sh", "--programs", CODE_VAULT_DEPLOY_LOCK_WAIT="1"), "有一轮备份 30 分钟还没有结束"
    assert res.returncode != 0 and stop in res.stderr, res.stdout + res.stderr
    assert _timer(pve) == was == ((True, True) if before == "on" else (False, False))
    assert _programs(pve) == programs and not (pve.var / MARK).exists()
    said = {"install": "[注意] 新程序没有装完，定时器未启用，修好后重跑 install.sh",
            "rollback": "[注意] 回退没有做完，定时器未启用，修好后重跑 rollback.sh --programs"}[script]
    assert (said in res.stderr, "[恢复] 定时备份照原来的样子重新启用" in res.stdout) == (before != "on", before == "on")
    assert "程序没有换完" not in res.stderr


def test_a_fresh_install_stopped_in_the_swap_leaves_the_timer_off(pve: Pve) -> None:
    """A fresh host has no timer before: one stopped while putting the programs leaves it off and says so (the swap
    note of tests/test_install_order_rounds.py)."""
    res = pve.install(FAKE_PCT_FAIL_PUSH=CT_COMMON_PUSH, SYNC_CTID="120", SYNC_IP="192.168.1.60/24", VAULT_QUOTA="180G")
    assert res.returncode != 0 and "推不进容器 120 的 /usr/local/bin/code_vault_common.py" in res.stderr, res.stdout + res.stderr
    assert _timer(pve) == (False, False) and (pve.var / MARK).read_text() == "off\n"
    assert "[注意] 程序没有换完" in res.stderr and "[恢复]" not in res.stdout


@pytest.mark.parametrize("programs", [False, True], ids=["page_only", "programs"])
@pytest.mark.parametrize("before", ["on", "off"])
def test_a_rollback_that_finishes_leaves_the_timer_as_it_found_it(pve: Pve, programs: bool, before: str) -> None:
    """The user's decision (2026-12-14): a finished rollback puts the timer back as it was before it ran, like one that
    stops.  It was on: on again.  It was off (switched off by the administrator): it stays off and the script says how
    to switch it on.  Either way the rollback runs no backup and writes nothing to ZFS."""
    pve.existing_vault()
    assert pve.install().returncode == 0
    if before == "off":
        pve.edit(lambda s: (s["enabled"].update({TIMER: False}), s["active"].update({TIMER: False})))
    was = _timer(pve)
    pve.edit(lambda s: (s["zfs_log"].clear(), s["systemctl_log"].clear()))
    res = pve.run("rollback.sh", *(["--programs"] if programs else []))
    assert res.returncode == 0, res.stdout + res.stderr
    assert _timer(pve) == was == ((True, True) if before == "on" else (False, False))
    off = "[注意] 定时备份在回退前就没有启用，现在保持不启用。要启用就运行 systemctl enable --now code-vault-snap.timer"
    assert ("[完成] 定时备份已重新启用" in res.stdout, off in res.stdout) == (before == "on", before == "off"), res.stdout
    assert "定时器未启用，修好后重跑" not in res.stderr, "that is for a rollback that stopped"
    assert pve.verbs("zfs") <= {"list", "get"}, "no snapshot, hold or dataset is touched"
    assert not [e for e in pve.state["systemctl_log"] if e[0] == "start" and "code-vault-snap.service" in e], "no round is started"


PAGE_RAW = {"globals": {"exclude": ["node_modules", "*.tmp"], "keep_env": False, "respect_gitignore": True},
            "units": [{"path": "/data/projects", "include": ["app/"], "exclude": []},
                      {"path": "/data/notes", "include": None, "exclude": ["drafts/"]}]}


@pytest.mark.parametrize("case", ["same", "differs", "no_dirs"])
def test_rollback_first_prints_how_the_page_differs_from_each_computers_own_config(pve: Pve, case: str) -> None:
    """Design §9: once the page's documents are moved aside every round backs up the computer's own config, so what only
    the page had stops being backed up without any error.  rollback.sh lists it before it changes anything; and a
    computer added on the page (its own config has no folders) backs up nothing then."""
    pve.existing_vault()
    assert pve.install().returncode == 0
    if case == "differs":
        selection, _code, err = CVC.canonical_selection(PAGE_RAW, root="/data")
        assert err is None, err
        pve.put_doc(CVC.selection_document(selection, 2, "2026-12-14T00:00:00Z"))
    elif case == "no_dirs":
        write_json(pve.root / "ct/120/var/lib/code-vault-sync/desktop/sync-state.json",
                   {"last_valid_vault_config": {**PC_VAULT, "dirs": [], "dir_excludes": {}}})
        pve.put_doc({"schema": 1, "dirs": [], "exclude": [], "dir_excludes": {}, "updated_at": "2026-12-14T00:00:00Z"})
    doc = (pve.var / "web" / "config" / "desktop.json").read_bytes()
    res = pve.run("rollback.sh")
    assert res.returncode == 0, res.stdout + res.stderr
    needles = {
        "same": ["PVE 上的勾选（修订 1）和电脑自己的配置相同：回退后备份的内容不变"],
        "differs": ["PVE 上的勾选（修订 2）和电脑自己的配置不同。回退后按电脑的配置备份：只在 PVE 上的不再备份",
                    "目录：只有 PVE 勾选里有 /data/notes", "全局排除：只有 PVE 勾选里有 *.tmp",
                    "/data/notes 的排除：PVE 勾选 /drafts/；电脑配置 无", "/data/projects 的排除：PVE 勾选 无；电脑配置 /old/",
                    "/data/projects：PVE 勾选只备份其中的 app/；电脑配置备份整个目录", "保留 .env：PVE 勾选否；电脑配置是"],
        "no_dirs": ["PVE 上没有勾选：回退前后都按电脑自己的配置备份",
                    "电脑自己的配置里没有目录（在页面上加入的电脑）：回退后这台电脑什么都不备份"]}[case]
    for needle in needles:
        assert needle in res.stdout, needle
    assert ("电脑自己的配置里没有目录" in res.stdout) == (case == "no_dirs")
    out = res.stdout
    assert out.index("[对照] desktop") < out.index("[完成] 定时备份已暂停"), "printed before anything is changed"
    assert [f.read_bytes() for f in pve.var.glob("rollback/*/config/desktop.json")] == [doc]


def test_rollback_of_programs_goes_back_through_the_proven_states_atomically_under_the_lock(pve: Pve) -> None:
    """Coordinator's ruling: install.sh's order reversed (the host's code-vault-snap, the container's sync, the
    container's common, the host's common), each program a whole file renamed over the old one, under
    code-vault-snap's lock, the timer off from the first program to the last (tests/test_install_order_rounds.py).
    snap.json gets back the keys install.sh took out (from the copy of the first install's backup).  The
    live-browsing key copies go (design §9)."""
    pve.existing_vault()
    pve.edit_snap_json(report_timeout_seconds=90)
    original = read_json(pve.conf / "snap.json")
    assert pve.install().returncode == 0
    assert not set(RETIRED) & set(read_json(pve.conf / "snap.json"))
    browse = pve.root / "ct/120/var/lib/code-vault-browse/desktop"
    browse.mkdir(parents=True)
    (browse / "id_pull").write_text("key\n")
    (browse / "known_hosts").write_text("hosts\n")
    log = pve.trace_writes()
    res = pve.run("rollback.sh", "--programs")
    assert res.returncode == 0, res.stdout + res.stderr
    sbin, seq = str(pve.sbin), []
    for line in log.read_text().splitlines():
        tool, held, rest = line.split(" ", 2)
        args = rest.split()
        if tool == "install" and args[0] == "-T":
            assert Path(args[-1]).name.endswith(".install-new"), args     # never straight onto the program
        elif tool == "mv" and sbin in args[-1]:
            assert args[0] == "-fT" and args[-2] == str(Path(args[-1]).parent / f".{Path(args[-1]).name}.install-new"), args
            seq.append(("host", Path(args[-1]).name, held))
        elif tool == "pct" and args[0] == "push":
            assert Path(args[2]).name.endswith(".install-new"), args
        elif tool == "pct" and args[0] == "mv":
            assert args[2] == str(Path(args[3]).parent / f".{Path(args[3]).name}.install-new"), args
            seq.append(("ct", Path(args[3]).name, held))
    assert seq == [("host", "code-vault-snap", "held"), ("ct", "code-vault-sync", "held"),
                   ("ct", "code_vault_common.py", "held"), ("host", "code_vault_common.py", "held")]
    assert set(_programs(pve).values()) == {"f3d0b72"} and not (pve.var / MARK).exists()
    assert read_json(pve.conf / "snap.json") == original, "the retired keys are back, with the values they had"
    assert "[完成] /etc/code-vault/snap.json 放回了安装前的 keep_all_days 7、keep_daily_days_floor 30、report_timeout_seconds 90" in res.stdout
    kept = next((pve.var / "rollback").iterdir())
    for side, names in (("host", HOST_PROGRAMS), ("ct", CT_PROGRAMS)):
        for name in names:
            assert (kept / side / name).read_bytes() == (SYSTEM_DIR / name).read_bytes(), "the v2 ones are kept"
    assert not (browse / "id_pull").exists() and (browse / "known_hosts").exists()
    assert _timer(pve) == (True, True) and not pve.state["active"]["code-vault-live.socket"]
    assert pve.verbs("zfs") <= {"list", "get"} and not list(pve.root.rglob("*.install-new"))


SNAPDIR = "/vault/sources/desktop/.zfs/snapshot"
AUTOMOUNT = [f"{SNAPDIR}/code-20261213T184000Z-abcdefgh", "vault/sources/desktop@code-20261213T184000Z-abcdefgh", "zfs"]
NOT_AUTOMOUNTS = [["/vault/sources/desktop", "vault/sources/desktop", "zfs"],              # the mirror itself
                  [f"{SNAPDIR}/code-x", "tmpfs", "tmpfs"],                                # not zfs
                  [f"{SNAPDIR}/code-y", "vault/sources/desktop@code-z", "zfs"],           # not where ZFS puts code-z
                  ["/vault/sources/desktop/data", "vault/sources/desktop@code-d", "zfs"],  # not under .zfs/snapshot
                  [f"{SNAPDIR}/code-l", "vault/sources/laptop@code-l", "zfs"]]            # another dataset's snapshot


@pytest.mark.parametrize("busy", [False, True], ids=["unmounted", "busy"])
def test_rollback_of_programs_unmounts_only_the_snapshot_automounts_and_stops_when_one_stays(pve: Pve, busy: bool) -> None:
    """Design §9: f3d0b72's sync refuses a round with any mount under the mirror, the snapshot automounts that browsing
    history leaves included.  rollback.sh unmounts exactly those (zfs, <dataset>@<name> at <mountpoint>/.zfs/snapshot/
    <name>, the one kind v2's sync lets through) and nothing else; one that stays stops it before any program changes."""
    pve.existing_vault()
    assert pve.install().returncode == 0
    pve.edit(lambda s: s.update(mounts=[AUTOMOUNT, *NOT_AUTOMOUNTS], busy=[AUTOMOUNT[0]] if busy else []))
    res = pve.run("rollback.sh", "--programs")
    umounts = [e for e in pve.state.get("other_log", []) if e[0] == "umount"]
    assert umounts == [["umount", "--", AUTOMOUNT[0]]], umounts
    if busy:
        assert res.returncode != 0 and f"卸不掉快照的自动挂载（有程序正在用）：{AUTOMOUNT[0]}" in res.stderr, res.stdout + res.stderr
        assert set(_programs(pve).values()) == {"v2"} and _timer(pve) == (True, True)
    else:
        assert res.returncode == 0, res.stdout + res.stderr
        assert set(_programs(pve).values()) == {"f3d0b72"} and "[完成] 卸下了 1 个快照的自动挂载" in res.stdout
    assert pve.state["mounts"] == ([AUTOMOUNT] if busy else []) + NOT_AUTOMOUNTS


# (what fails, how; where it stops; what the programs are then)
ROLLBACK_FAILURES = {
    "host_snap": ("blocked", "/usr/local/sbin/code-vault-snap", "写不进 /usr/local/sbin/code-vault-snap",
                  {"host code-vault-snap": "v2", "host code_vault_common.py": "v2",
                   "ct code-vault-sync": "v2", "ct code_vault_common.py": "v2"}),
    "ct_sync": ("push", "/usr/local/bin/.code-vault-sync.install-new", "推不进容器 120 的 /usr/local/bin/code-vault-sync",
                {"host code-vault-snap": "f3d0b72", "host code_vault_common.py": "v2",
                 "ct code-vault-sync": "v2", "ct code_vault_common.py": "v2"}),
    "ct_common": ("push", CT_COMMON_PUSH, "推不进容器 120 的 /usr/local/bin/code_vault_common.py",
                  {"host code-vault-snap": "f3d0b72", "host code_vault_common.py": "v2",
                   "ct code-vault-sync": "f3d0b72", "ct code_vault_common.py": "v2"}),
    "host_common": ("blocked", "/usr/local/sbin/code_vault_common.py", "写不进 /usr/local/sbin/code_vault_common.py",
                    {"host code-vault-snap": "f3d0b72", "host code_vault_common.py": "v2",
                     "ct code-vault-sync": "f3d0b72", "ct code_vault_common.py": "f3d0b72"}),
}


@pytest.mark.parametrize("case", ROLLBACK_FAILURES)
def test_a_rollback_that_stops_midway_keeps_the_timer_off_and_a_rerun_completes(
        pve: Pve, f3: Path, tmp_path: Path, case: str) -> None:  # noqa: F811  (f3: the fixture's value)
    """Whichever program rollback.sh cannot put, it stops with the timer stopped and disabled (the programs are mixed:
    no round may run, tests/test_install_order_rounds.py), says to run it again, and running it again completes: the
    timer is on again and the next round backs up the computer's own folders with f3d0b72's programs."""
    pve.existing_vault()
    assert pve.install().returncode == 0
    how, path, stop, state = ROLLBACK_FAILURES[case]
    blocker = pve.root / str(Path(path).parent).lstrip("/") / f".{Path(path).name}.install-new"
    if how == "blocked":
        (blocker / "x").mkdir(parents=True)
        res = pve.run("rollback.sh", "--programs")
        shutil.rmtree(blocker)
    else:
        res = pve.run("rollback.sh", "--programs", FAKE_PCT_FAIL_PUSH=path)
    assert res.returncode != 0 and stop in res.stderr, res.stdout + res.stderr
    assert "[注意] 程序没有换完" in res.stderr and "修好后重新运行 rollback.sh --programs" in res.stderr, res.stderr
    assert _timer(pve) == (False, False) and (pve.var / MARK).read_text() == "on\n" and _programs(pve) == state
    assert not list(pve.root.rglob("*.install-new")), "no half-written file is left"
    res = pve.run("rollback.sh", "--programs")
    assert res.returncode == 0, res.stdout + res.stderr
    assert set(_programs(pve).values()) == {"f3d0b72"} and _timer(pve) == (True, True) and not (pve.var / MARK).exists()
    nxt = _next_round(pve, f3, tmp_path / "round")
    assert (nxt["rc"], nxt["report"]["status"], len(nxt["snapshots"]), nxt["pulled"]) == (0, "backed_up", 2, True), nxt["out"]
    assert nxt["snapshots"][-1]["holds"] and nxt["report"]["effective_config"]["dirs"] == ROUND_PC["dirs"]


def test_after_a_rollback_a_computer_already_upgraded_fails_its_rounds_and_loses_no_snapshot(
        pve: Pve, f3: Path, tmp_path: Path) -> None:  # noqa: F811  (f3: the fixture's value)
    """What rollback.sh --programs says at its end: a computer that already ran deploy/pc/upgrade.py has settings
    without keep_*, which f3d0b72's programs refuse (and the cached copy has none either): its rounds fail until it gets
    its old version back, and no time point is deleted meanwhile."""
    pve.existing_vault()
    assert pve.install().returncode == 0
    res = pve.run("rollback.sh", "--programs")
    assert res.returncode == 0 and "已经运行过 deploy/pc/upgrade.py" in res.stdout, res.stdout + res.stderr
    nxt = _next_round(pve, f3, tmp_path / "round", pc_upgraded=True)
    assert nxt["rc"] != 0 and not nxt["pulled"] and len(nxt["snapshots"]) == 1, nxt["out"]
