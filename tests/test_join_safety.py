"""加入命令（deploy/pc/join.py）在电脑上的安全性：审查第一批 B1、B2。

B1：试运行新程序失败时，什么都不改：原配置的内容和权限、程序、授权文件、安装清单都和运行前一样；
    这一次新建的账号也撤掉。
B2：只管理清单里记为自己写入的授权行。手写的行（带不带标记都一样）原样保留；
    已经有同一把公钥、但写法不等价的手写行时，停下说明，不改授权文件。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from conftest import load_script_module, read_json, write_json
from test_rejoin_then_round import (CT_IP, HAND_AGENT_LINE, HAND_ROOT_LINE, MARK, OWN_KEY_LINE, PULL_PUB, REPORT_PUB,
                                    World, _bundle, _run_join_on_pc, f3)  # noqa: F401  (f3 is a fixture)

MANIFEST = "var/lib/zfs-autosnap/join-manifest.json"


@pytest.fixture()
def pc(tmp_path: Path, f3: Path) -> World:  # noqa: F811
    return World(tmp_path, f3)


def _tree(w: World) -> dict[str, tuple[bytes | None, int]]:
    """电脑上的每个文件和目录：内容（目录为 None）和权限位。临时目录和命令记录不算。"""
    out: dict[str, tuple[bytes | None, int]] = {}
    for p in sorted(w.pc.rglob("*")):
        rel = str(p.relative_to(w.pc))
        if rel == "commands.log" or rel == "tmp" or rel.startswith("tmp/") or rel.startswith("data/"):
            continue
        st = p.lstat()
        out[rel] = (p.read_bytes() if p.is_file() else None, st.st_mode & 0o7777)
    return out


def _commands(w: World) -> list[str]:
    log = w.pc / "commands.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _first_join(w: World) -> None:
    """这台电脑还没有加入过：没有配置、没有回传程序、没有 zfsbackup 账号和它的授权文件。"""
    w.pc_config.unlink()
    w.agent.unlink()
    w.agent_auth.unlink()
    w.agent_auth.parent.rmdir()
    w.agent_auth.parent.parent.rmdir()


@pytest.mark.parametrize("case", ["no_vault_section", "has_vault_section", "first_join"])
def test_b1_preflight_failure_changes_nothing(pc: World, case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    if case == "no_vault_section":
        cfg = read_json(pc.pc_config)
        cfg.pop("vault")
        write_json(pc.pc_config, cfg)
        pc.pc_config.chmod(0o640)
    elif case == "first_join":
        _first_join(pc)
    before = _tree(pc)
    rc, why = _run_join_on_pc(pc, _bundle(broken_agent=True), monkeypatch)
    assert rc == 1 and "zfsbackup" in why and "没有替换任何文件" in why, why
    after = _tree(pc)
    changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
    assert changed == [], f"nothing is written before the new programs pass the check: {changed}"
    assert not (pc.pc / MANIFEST).exists()
    if case == "first_join":
        assert [c.split()[0] for c in _commands(pc)] == ["useradd", "passwd", "userdel"], "the account made for the check is removed"
    else:
        assert _commands(pc) == []


def test_b1_the_same_candidate_config_is_checked_and_then_written(pc: World, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = read_json(pc.pc_config)
    cfg.pop("vault")
    write_json(pc.pc_config, cfg)
    pc.pc_config.chmod(0o640)
    rc, why = _run_join_on_pc(pc, _bundle(broken_agent=False), monkeypatch)
    assert rc == 0, why
    written = read_json(pc.pc_config)
    assert written["vault"]["source_name"] == "desktop" and written["dirs"] == cfg["dirs"]
    assert pc.pc_config.stat().st_mode & 0o7777 == 0o640, "the file keeps its permissions"
    assert read_json(pc.pc.joinpath("etc/zfs-autosnap/config.json.before-vault-join")) == cfg


def _hand_lines_with_other_keys(w: World) -> tuple[str, str]:
    """以前按说明手写的两行，带同一个标记，但用的是另一对公钥（例如容器重建以前的）。"""
    root_line = HAND_ROOT_LINE.replace("P" * 68, "Q" * 68)
    agent_line = HAND_AGENT_LINE.replace("R" * 68, "S" * 68)
    w.root_auth.write_text(f"{OWN_KEY_LINE}\n{root_line}\n", encoding="utf-8")
    w.agent_auth.write_text(f"{agent_line}\n", encoding="utf-8")
    return root_line, agent_line


def _lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


def _uninstall(w: World) -> int:
    assert os.environ.get("CODE_VAULT_JOIN_PREFIX") == str(w.pc), "uninstall only ever runs inside the test directory"
    mod = load_script_module(w.pc / "usr/local/lib/snapshot-ui/vault-uninstall.py", "vault_uninstall_safety")
    return mod.main()


def test_b2_hand_written_lines_survive_join_rejoin_and_uninstall(pc: World, monkeypatch: pytest.MonkeyPatch) -> None:
    root_line, agent_line = _hand_lines_with_other_keys(pc)
    root_before, agent_before = pc.root_auth.read_bytes(), pc.agent_auth.read_bytes()
    for attempt in ("join", "rejoin"):
        rc, why = _run_join_on_pc(pc, _bundle(broken_agent=False), monkeypatch)
        assert rc == 0, (attempt, why)
        assert root_line in _lines(pc.root_auth) and OWN_KEY_LINE in _lines(pc.root_auth), attempt
        assert agent_line in _lines(pc.agent_auth), attempt
        assert sum(PULL_PUB in ln for ln in _lines(pc.root_auth)) == 1, "its own line is written once"
        assert sum(REPORT_PUB in ln for ln in _lines(pc.agent_auth)) == 1
    assert _uninstall(pc) == 0
    assert pc.root_auth.read_bytes() == root_before and pc.agent_auth.read_bytes() == agent_before


def test_b2_interrupted_join_leaves_the_hand_written_lines(pc: World, monkeypatch: pytest.MonkeyPatch) -> None:
    root_line, agent_line = _hand_lines_with_other_keys(pc)
    root_before, agent_before = pc.root_auth.read_bytes(), pc.agent_auth.read_bytes()
    real_load = load_script_module

    def load_and_break(path: Path, name: str) -> Any:
        mod = real_load(path, name)
        write = mod.write_file

        def write_file(dest: str, data: bytes, mode: int, owner: str | None = None) -> None:
            if dest == "/root/.ssh/authorized_keys":
                raise KeyboardInterrupt  # 写到第二个授权文件时被打断
            write(dest, data, mode, owner)

        mod.write_file = write_file
        return mod

    monkeypatch.setattr("test_rejoin_then_round.load_script_module", load_and_break)
    with pytest.raises(KeyboardInterrupt):
        _run_join_on_pc(pc, _bundle(broken_agent=False), monkeypatch)
    monkeypatch.setattr("test_rejoin_then_round.load_script_module", real_load)
    assert root_line in _lines(pc.root_auth) and agent_line in _lines(pc.agent_auth)
    assert pc.root_auth.read_bytes() == root_before
    assert _uninstall(pc) == 0
    assert pc.root_auth.read_bytes() == root_before and pc.agent_auth.read_bytes() == agent_before


@pytest.mark.parametrize("variant", ["identical", "options_reordered", "other_comment"])
def test_b2_an_equivalent_hand_written_line_is_left_alone(pc: World, monkeypatch: pytest.MonkeyPatch, variant: str) -> None:
    """生产电脑上的情况：两行手写授权，公钥就是同步容器的那一对。等价的写法算已经授权，什么都不改。"""
    if variant == "options_reordered":
        pc.root_auth.write_text(f'{OWN_KEY_LINE}\nfrom="{CT_IP}",restrict,command="/usr/bin/rrsync -ro /data" {PULL_PUB} {MARK}\n',
                                encoding="utf-8")
    elif variant == "other_comment":
        for path in (pc.root_auth, pc.agent_auth):
            path.write_text(path.read_text(encoding="utf-8").replace(MARK, "handwritten " + MARK), encoding="utf-8")
    root_before, agent_before = pc.root_auth.read_bytes(), pc.agent_auth.read_bytes()
    for _attempt in range(2):
        rc, why = _run_join_on_pc(pc, _bundle(broken_agent=False), monkeypatch)
        assert rc == 0, why
        assert pc.root_auth.read_bytes() == root_before and pc.agent_auth.read_bytes() == agent_before
    assert read_json(pc.pc / MANIFEST)["auth_lines"] == {}, "lines it did not write are not recorded as its own"
    assert _uninstall(pc) == 0
    assert pc.root_auth.read_bytes() == root_before and pc.agent_auth.read_bytes() == agent_before


def test_b2_an_incompatible_hand_written_line_stops_the_join(pc: World, monkeypatch: pytest.MonkeyPatch) -> None:
    pc.root_auth.write_text(f'{OWN_KEY_LINE}\ncommand="/usr/bin/rrsync -ro /home",from="{CT_IP}",restrict {PULL_PUB} {MARK}\n',
                            encoding="utf-8")
    root_before, agent_before = pc.root_auth.read_bytes(), pc.agent_auth.read_bytes()
    rc, why = _run_join_on_pc(pc, _bundle(broken_agent=False), monkeypatch)
    assert rc == 1 and "同一把公钥" in why and "/root/.ssh/authorized_keys" in why, why
    assert pc.root_auth.read_bytes() == root_before and pc.agent_auth.read_bytes() == agent_before, \
        "both files are checked before either is written"
    assert os.path.exists(pc.pc / MANIFEST)
