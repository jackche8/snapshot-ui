"""加入命令（deploy/pc/join.py）在电脑上的安全性：审查第一批 B1、B2，复审 R3、R4。

B1：试运行新程序失败时，什么都不改：原配置的内容和权限、程序、授权文件、安装清单都和运行前一样；
    这一次新建的账号也撤掉。
B2：只管理清单里记为自己写入的授权行。手写的行（带不带标记都一样）原样保留；
    已经有同一把公钥、但写法不等价的手写行时，停下说明，不改授权文件。
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any, Callable

import pytest

from conftest import PROJECT_ROOT, load_script_module, read_json, write_json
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

        def write_file(dest: str, data: bytes, mode: int, owner: str | None = None, **kw: Any) -> None:
            if dest == "/root/.ssh/authorized_keys":
                raise KeyboardInterrupt  # 写到第二个授权文件时被打断
            write(dest, data, mode, owner, **kw)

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


# ------------------------------------------------------------------ R3：试运行验证的是最终安装的条件


def _mode(p: Path) -> int:
    return p.stat().st_mode & 0o7777


def _join_patched(w: World, monkeypatch: pytest.MonkeyPatch, patch: Callable[[Any], None]) -> tuple[Any, str]:
    """运行加入命令，运行前先用 patch 改一下刚载入的 join 模块（注入故障或观察）。"""
    real_load = load_script_module

    def load(path: Path, name: str) -> Any:
        mod = real_load(path, name)
        patch(mod)
        return mod

    monkeypatch.setattr("test_rejoin_then_round.load_script_module", load)
    try:
        return _run_join_on_pc(w, _bundle(broken_agent=False), monkeypatch)
    finally:
        monkeypatch.setattr("test_rejoin_then_round.load_script_module", real_load)


def test_r3_the_candidate_config_is_checked_with_the_permissions_it_is_written_with(
        pc: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """复审 R3：试运行时候选配置的权限、属主和所在目录的权限，与最终写入的完全一样（之前：0644、0755 试，0640 写）。"""
    cfg = read_json(pc.pc_config)
    cfg.pop("vault")
    write_json(pc.pc_config, cfg)
    pc.pc_config.chmod(0o640)
    pc.pc_config.parent.chmod(0o750)
    seen = []
    real_run = subprocess.run

    def observe(cmd: Any, *args: Any, **kw: Any) -> Any:
        staged = (kw.get("env") or {}).get("ZFS_AUTOSNAP_CONFIG")
        if staged:
            path = Path(staged)
            assert path.is_relative_to(pc.pc)
            seen.append((_mode(path), _mode(path.parent), path.stat().st_uid, path.stat().st_gid))
        return real_run(cmd, *args, **kw)

    monkeypatch.setattr(subprocess, "run", observe)
    rc, why = _run_join_on_pc(pc, _bundle(broken_agent=False), monkeypatch)
    monkeypatch.setattr(subprocess, "run", real_run)
    assert rc == 0, why
    st = pc.pc_config.stat()
    assert seen == [(0o640, 0o750, st.st_uid, st.st_gid)], seen
    assert (_mode(pc.pc_config), _mode(pc.pc_config.parent)) == (0o640, 0o750)


def test_r3_a_config_changed_after_the_check_is_not_overwritten(pc: World, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = read_json(pc.pc_config)
    cfg.pop("vault")
    write_json(pc.pc_config, cfg)
    pc.pc_config.chmod(0o644)
    before = pc.pc_config.read_bytes()

    def chmod_after_check(mod: Any) -> None:
        check = mod.preflight

        def preflight(*args: Any) -> None:
            check(*args)
            pc.pc_config.chmod(0o600)   # 试运行之后、写入之前被别人改了权限

        mod.preflight = preflight

    rc, why = _join_patched(pc, monkeypatch, chmod_after_check)
    assert rc == 1 and "被别的程序改过" in why, why
    assert pc.pc_config.read_bytes() == before and _mode(pc.pc_config) == 0o600


def test_r3_an_installed_program_with_the_same_content_gets_its_mode_back(pc: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """复审 R3：内容相同不等于能用。已装好的 agent 被改成 0644、common 改成 0600：再运行一次，权限改回来并核对。"""
    rc, why = _run_join_on_pc(pc, _bundle(broken_agent=False), monkeypatch)
    assert rc == 0, why
    common = pc.pc / "usr/local/sbin/code_vault_common.py"
    pc.agent.chmod(0o644)
    common.chmod(0o600)
    rc, why = _run_join_on_pc(pc, _bundle(broken_agent=False), monkeypatch)
    assert rc == 0, why
    assert (_mode(pc.agent), _mode(common)) == (0o755, 0o644) and os.access(pc.agent, os.X_OK)


def test_r3_a_program_zfsbackup_cannot_run_stops_before_any_authorization(pc: World, monkeypatch: pytest.MonkeyPatch) -> None:
    auth_before = pc.root_auth.read_bytes(), pc.agent_auth.read_bytes()
    rc, why = _join_patched(pc, monkeypatch, lambda mod: setattr(mod, "usable_by_zfsbackup", lambda dest, need: need != "x"))
    assert rc == 1 and "zfsbackup 不能执行" in why and "授权还没有写入" in why, why
    assert (pc.root_auth.read_bytes(), pc.agent_auth.read_bytes()) == auth_before


@pytest.mark.parametrize("error", ["timeout", "os_error"])
def test_r3_any_preflight_error_undoes_the_new_account(pc: World, monkeypatch: pytest.MonkeyPatch, error: str) -> None:
    """复审 R3：试运行超时或出别的错，和没通过一样：刚建的账号删掉，什么都不写（之前只处理 Stop，超时后账号留着）。"""
    _first_join(pc)
    before = _tree(pc)
    real_run = subprocess.run

    def fail(cmd: Any, *args: Any, **kw: Any) -> Any:
        if (kw.get("env") or {}).get("ZFS_AUTOSNAP_CONFIG"):
            if error == "timeout":
                raise subprocess.TimeoutExpired(cmd, 60)
            raise OSError(5, "Input/output error")
        return real_run(cmd, *args, **kw)

    monkeypatch.setattr(subprocess, "run", fail)
    rc, why = _run_join_on_pc(pc, _bundle(broken_agent=False), monkeypatch)
    monkeypatch.setattr(subprocess, "run", real_run)
    assert rc == 1 and "没有替换任何文件" in why, why
    assert ("60 秒" in why) if error == "timeout" else ("OSError" in why), why
    assert [c.split()[0] for c in _commands(pc)] == ["useradd", "passwd", "userdel"]
    after = _tree(pc)
    assert sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k)) == []
    assert not (pc.pc / MANIFEST).exists() and not list((pc.pc / "tmp").glob("vault-join-check-*"))


def test_r3_a_join_whose_cleanup_failed_does_not_report_success(pc: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _first_join(pc)
    real_run = subprocess.run

    def slow(cmd: Any, *args: Any, **kw: Any) -> Any:
        if (kw.get("env") or {}).get("ZFS_AUTOSNAP_CONFIG"):
            raise subprocess.TimeoutExpired(cmd, 60)
        return real_run(cmd, *args, **kw)

    def userdel_fails(mod: Any) -> None:
        run = mod.sysrun
        mod.sysrun = lambda cmd, check=True: 1 if cmd[0] == "userdel" else run(cmd, check)

    monkeypatch.setattr(subprocess, "run", slow)
    rc, why = _join_patched(pc, monkeypatch, userdel_fails)
    monkeypatch.setattr(subprocess, "run", real_run)
    assert rc == 1 and "没能删掉" in why and "userdel zfsbackup" in why, why
    assert not (pc.pc / MANIFEST).exists() and not pc.pc_config.exists()


# ------------------------------------------------------------------ R4：授权行按 sshd 的读法判断，加入和核对用同一个判断


def _verify(w: World, monkeypatch: pytest.MonkeyPatch) -> int:
    """加入码用过以后再运行：只核对（verify_only），不改文件。"""
    monkeypatch.setenv("CODE_VAULT_JOIN_PREFIX", str(w.pc))
    return load_script_module(PROJECT_ROOT / "deploy/pc/join.py", "vault_join_verify_test").verify_only()


def _rewrite(w: World, change: Callable[[str], str]) -> tuple[bytes, bytes]:
    for path in (w.root_auth, w.agent_auth):
        path.write_text(change(path.read_text(encoding="utf-8")), encoding="utf-8")
    return w.root_auth.read_bytes(), w.agent_auth.read_bytes()


TYPE_GAP = {"two_spaces": "ssh-ed25519  ", "tab": "ssh-ed25519\t", "tab_and_spaces": "ssh-ed25519 \t "}


@pytest.mark.parametrize("variant", [*TYPE_GAP, "tab_after_options", "leading_blanks", "custom_comment", "no_mark"])
def test_r4_an_equivalent_line_written_another_way_is_already_authorized(
        pc: World, monkeypatch: pytest.MonkeyPatch, variant: str) -> None:
    """复审 R4：手写行只是空白或注释不同（sshd 照样认），加入不再追加一行，核对也认它已授权（之前：追加重复行；或核对说缺少）。"""
    def change(text: str) -> str:
        if variant in TYPE_GAP:
            return text.replace("ssh-ed25519 ", TYPE_GAP[variant])
        if variant == "tab_after_options":
            return text.replace("restrict ssh-ed25519", "restrict\tssh-ed25519")
        if variant == "leading_blanks":
            return "".join(f" \t{ln}\n" if ln.endswith(MARK) else f"{ln}\n" for ln in text.splitlines())
        return text.replace(MARK, "custom-comment" if variant == "custom_comment" else "")

    before = _rewrite(pc, change)
    for _attempt in ("join", "rejoin"):
        rc, why = _run_join_on_pc(pc, _bundle(broken_agent=False), monkeypatch)
        assert rc == 0, why
        assert (pc.root_auth.read_bytes(), pc.agent_auth.read_bytes()) == before
    assert read_json(pc.pc / MANIFEST)["auth_lines"] == {}
    assert _verify(pc, monkeypatch) == 0
    assert _uninstall(pc) == 0 and (pc.root_auth.read_bytes(), pc.agent_auth.read_bytes()) == before


@pytest.mark.parametrize("gap", [" ", "  ", "\t"], ids=["space", "two_spaces", "tab"])
def test_r4_a_line_with_the_same_key_but_another_root_stops_whatever_the_blanks(
        pc: World, monkeypatch: pytest.MonkeyPatch, gap: str) -> None:
    """复审 R4：同一把公钥、拉取的根目录不同。之前只在单个空格时停下，两个空格或 Tab 就照常追加一行（sshd 用的仍是手写的那行）。"""
    other = HAND_ROOT_LINE.replace(' -ro /data"', ' -ro /home"').replace("ssh-ed25519 ", "ssh-ed25519" + gap)
    pc.root_auth.write_text(f"{OWN_KEY_LINE}\n{other}\n", encoding="utf-8")
    before = pc.root_auth.read_bytes(), pc.agent_auth.read_bytes()
    rc, why = _run_join_on_pc(pc, _bundle(broken_agent=False), monkeypatch)
    assert rc == 1 and "同一把公钥" in why and "/root/.ssh/authorized_keys" in why, why
    assert (pc.root_auth.read_bytes(), pc.agent_auth.read_bytes()) == before


@pytest.mark.parametrize("variant", ["unclosed_quote", "crlf_without_comment"])
def test_r4_a_line_it_cannot_read_but_with_the_key_stops(pc: World, monkeypatch: pytest.MonkeyPatch, variant: str) -> None:
    """判断不了是否等价（sshd 也读不了这一行），就停下，两个文件都不改。"""
    key = PULL_PUB.split(" ")[1]
    bad = (f'command="/usr/bin/rrsync -ro /data,from="{CT_IP}",restrict ssh-ed25519 {key} {MARK}'
           if variant == "unclosed_quote" else f'command="/usr/bin/rrsync -ro /data",from="{CT_IP}",restrict ssh-ed25519 {key}\r')
    pc.root_auth.write_text(f"{OWN_KEY_LINE}\n{bad}\n", encoding="utf-8")
    before = pc.root_auth.read_bytes(), pc.agent_auth.read_bytes()
    rc, why = _run_join_on_pc(pc, _bundle(broken_agent=False), monkeypatch)
    assert rc == 1 and "读不懂" in why, why
    assert (pc.root_auth.read_bytes(), pc.agent_auth.read_bytes()) == before


def test_r4_verify_is_not_fooled_by_the_public_mark(pc: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """复审 R4：核对不再按「行尾有标记」认授权：标记谁都能写。换成别的公钥、带同样标记的行，核对说缺少。"""
    _hand_lines_with_other_keys(pc)
    rc, why = _run_join_on_pc(pc, _bundle(broken_agent=False), monkeypatch)
    assert rc == 0, why
    assert _verify(pc, monkeypatch) == 0
    own = read_json(pc.pc / MANIFEST)["auth_lines"]["/root/.ssh/authorized_keys"]["added"]
    forged = own.replace("P" * 68, "F" * 68)
    pc.root_auth.write_text(pc.root_auth.read_text(encoding="utf-8").replace(own, forged), encoding="utf-8")
    assert forged.endswith(MARK) and _verify(pc, monkeypatch) == 1


def test_r4_other_lines_keep_their_line_endings(pc: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """授权文件按原样读写：别人的行以 \\r\\n 结尾，加入只在最后追加一行，卸载后逐字节还原（之前读的时候把 \\r 去掉了）。"""
    root_line, agent_line = _hand_lines_with_other_keys(pc)
    pc.root_auth.write_bytes(f"{OWN_KEY_LINE}\r\n{root_line}\r\n".encode())
    before = pc.root_auth.read_bytes()
    rc, why = _run_join_on_pc(pc, _bundle(broken_agent=False), monkeypatch)
    assert rc == 0, why
    after = pc.root_auth.read_bytes()
    assert after.startswith(before) and after.count(b"\n") == before.count(b"\n") + 1
    assert _uninstall(pc) == 0 and pc.root_auth.read_bytes() == before


# ------------------------------------------------------------------ 保留规则固定在 PVE 上


def test_r5_rejoin_drops_the_retired_retention_days_and_keeps_the_rest(pc: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """旧版电脑配置里的 keep_all_days / keep_daily_days 去掉（保留规则固定在 PVE 上），vault 段其余各项和文件权限不变，
    原文件留在 .before-vault-join；不再建立「立即备份」请求和报告目录。"""
    old = read_json(pc.pc_config)
    assert {"keep_all_days", "keep_daily_days"} <= set(old["vault"])
    pc.pc_config.chmod(0o640)
    before = pc.pc_config.read_bytes()
    for leftover in ("var/lib/zfs-autosnap/vault-request", "var/lib/zfs-autosnap/vault"):
        (pc.pc / leftover).rmdir()
    rc, why = _run_join_on_pc(pc, _bundle(broken_agent=False), monkeypatch)
    assert rc == 0, why
    new = read_json(pc.pc_config)
    expected = {k: v for k, v in old["vault"].items() if k not in ("keep_all_days", "keep_daily_days")}
    assert new["vault"] == expected
    assert {k: v for k, v in new.items() if k != "vault"} == {k: v for k, v in old.items() if k != "vault"}
    assert _mode(pc.pc_config) == 0o640
    assert Path(f"{pc.pc_config}.before-vault-join").read_bytes() == before
    for leftover in ("var/lib/zfs-autosnap/vault-request", "var/lib/zfs-autosnap/vault"):
        assert not (pc.pc / leftover).exists(), leftover
    # 再加入一次：没有旧键可去，配置一个字节也不变
    again = pc.pc_config.read_bytes()
    rc, why = _run_join_on_pc(pc, _bundle(broken_agent=False), monkeypatch)
    assert rc == 0, why
    assert pc.pc_config.read_bytes() == again
