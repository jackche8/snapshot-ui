"""deploy/pc/upgrade.py：已经加入保险库的电脑升级到这份代码。

在一个临时目录里搭出电脑的文件树（CODE_VAULT_JOIN_PREFIX，与加入命令的测试同一个开关），以子进程运行真实的
upgrade.py：加入命令装的四个文件，已有的原子替换（权限、属主照旧），缺的按加入命令的权限装上；设置一个字节也不改；
再运行一次什么都不改。
没有加入过（没有配置）、配置是链接、读不了或 agent 不认（例如还带着旧版的保留天数）时停下，一个字节也不改。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import PROJECT_ROOT

UPGRADE = PROJECT_ROOT / "deploy" / "pc" / "upgrade.py"
SBIN = "usr/local/sbin"
CONFIG = "etc/code-vault/config.json"

VAULT = {
    "source_name": "desktop",
    "root": "/data",
    "dirs": ["/data/projects", "/data/backup"],
    "exclude": [".pp/tmp/", "node_modules/"],
    "dir_excludes": {},
    "keep_env": True,
    "respect_gitignore": True,
    "every_minutes": 20,
}


def _write(path: Path, data: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(mode)


@pytest.fixture()
def pc(tmp_path: Path) -> Path:
    """一台加入过保险库的电脑，程序是旧版：旧 agent 和 common；找回命令已经是最新的；卸载脚本缺了。"""
    root = tmp_path / "pc"
    _write(root / SBIN / "zfs-vault-agent", b"#!/usr/bin/python3\n# old agent\n", 0o750)
    _write(root / SBIN / "code_vault_common.py", b"# old common\n", 0o644)
    _write(root / SBIN / "code-vault-restore", (PROJECT_ROOT / "system" / "code-vault-restore").read_bytes(), 0o755)
    _write(root / CONFIG, json.dumps({"vault": VAULT}, indent=2).encode() + b"\n", 0o640)
    return root


def upgrade(root: Path) -> subprocess.CompletedProcess[str]:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "CODE_VAULT_JOIN_PREFIX": str(root)}
    return subprocess.run([sys.executable, "-I", str(UPGRADE)], env=env, capture_output=True, text=True, timeout=120,
                          check=False)


def tree(root: Path) -> dict[str, tuple[bytes | None, int, int]]:
    """每个文件和目录：内容（目录为 None）、权限位和 inode（看出是不是原地改写）。试运行的临时目录不算。"""
    out = {}
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        if rel == "tmp" or rel.startswith("tmp/"):
            continue
        st = p.lstat()
        data = None
        if p.is_file() and not p.is_symlink():
            data = p.read_bytes() if os.access(p, os.R_OK) else b"<unreadable>"
        out[rel] = (data, st.st_mode & 0o7777, st.st_ino)
    return out


def test_upgrade_replaces_installed_programs_and_leaves_the_settings(pc: Path) -> None:
    agent, common = pc / SBIN / "zfs-vault-agent", pc / SBIN / "code_vault_common.py"
    inodes = {p: p.stat().st_ino for p in (agent, common)}
    config_before = tree(pc)[CONFIG]
    restore_before = (pc / SBIN / "code-vault-restore").stat().st_ino
    proc = upgrade(pc)
    assert proc.returncode == 0, proc.stderr
    # 内容来自这份代码，已有的权限照旧、原子替换（新的 inode）；缺的卸载脚本按加入命令的权限装上
    assert agent.read_bytes() == (PROJECT_ROOT / "system" / "zfs-vault-agent").read_bytes()
    assert common.read_bytes() == (PROJECT_ROOT / "system" / "code_vault_common.py").read_bytes()
    assert (agent.stat().st_mode & 0o7777, common.stat().st_mode & 0o7777) == (0o750, 0o644)
    assert agent.stat().st_ino != inodes[agent] and common.stat().st_ino != inodes[common]
    assert (pc / SBIN / "code-vault-restore").stat().st_ino == restore_before, "unchanged program is not rewritten"
    uninstall = pc / "usr/local/lib/snapshot-ui/vault-uninstall.py"
    assert uninstall.read_bytes() == (PROJECT_ROOT / "deploy" / "pc" / "uninstall.py").read_bytes()
    assert uninstall.stat().st_mode & 0o7777 == 0o755
    assert tree(pc)[CONFIG] == config_before, "the settings are not touched"
    assert "[完成] 升级好了" in proc.stdout
    assert not list(PROJECT_ROOT.joinpath("deploy", "pc").glob("__pycache__")), "no bytecode left in the checkout"
    # 再运行一次：什么都不改
    before = tree(pc)
    again = upgrade(pc)
    assert again.returncode == 0, again.stderr
    assert "[完成] 已经是最新的" in again.stdout
    assert tree(pc) == before


@pytest.mark.parametrize("programs", ["outdated", "current"])
def test_upgrade_stops_on_settings_with_the_retired_retention_days(pc: Path, programs: str) -> None:
    """旧版的 keep_all_days / keep_daily_days 不再去掉：agent 的校验不认它们，升级按这个校验停下、一个字节也不改；
    程序已经是最新的也一样（这时 PVE 每一轮都取不到设置，不能说「已经是最新的」）。"""
    if programs == "current":
        assert upgrade(pc).returncode == 0
    (pc / CONFIG).write_text(json.dumps({"vault": {**VAULT, "keep_all_days": 7, "keep_daily_days": 30}}), encoding="utf-8")
    before = tree(pc)
    proc = upgrade(pc)
    assert proc.returncode == 1 and "unknown vault config keys" in proc.stderr and "keep_all_days" in proc.stderr, proc.stderr
    assert tree(pc) == before


def test_upgrade_puts_back_a_missing_common_next_to_the_agent(pc: Path) -> None:
    """agent 离不开旁边的 common：缺了就和其他缺的文件一样装上，不会留下一个读不了设置的新 agent。"""
    common = pc / SBIN / "code_vault_common.py"
    common.unlink()
    proc = upgrade(pc)
    assert proc.returncode == 0, proc.stderr
    assert common.read_bytes() == (PROJECT_ROOT / "system" / "code_vault_common.py").read_bytes()
    assert common.stat().st_mode & 0o7777 == 0o644 and "[安装] /usr/local/sbin/code_vault_common.py" in proc.stdout


def test_upgrade_refuses_a_computer_that_never_joined(pc: Path) -> None:
    (pc / CONFIG).unlink()
    before = tree(pc)
    proc = upgrade(pc)
    assert proc.returncode == 1 and "还没有加入保险库" in proc.stderr, proc.stderr
    assert tree(pc) == before


@pytest.mark.parametrize("case", ["link", "unreadable", "not_json"])
def test_upgrade_writes_nothing_when_the_config_cannot_be_trusted(pc: Path, case: str) -> None:
    cfg = pc / CONFIG
    if case == "link":
        real = pc / "elsewhere" / "config.json"
        real.parent.mkdir()
        real.write_bytes(cfg.read_bytes())
        cfg.unlink()
        cfg.symlink_to(real)
    elif case == "unreadable":
        if os.geteuid() == 0:
            pytest.skip("root 读得了 0000 的文件")
        cfg.chmod(0)
    else:
        cfg.write_text("{not json", encoding="utf-8")
    before = tree(pc)
    proc = upgrade(pc)
    assert proc.returncode == 1 and proc.stderr.startswith("[停止] ") and "etc/code-vault/config.json" in proc.stderr
    assert tree(pc) == before


def test_upgrade_ships_the_same_files_as_the_join_bundle() -> None:
    """升级用的文件清单、加入命令的安装位置和保险库页面打包的文件是同一批。"""
    code = (f"import sys, json; sys.path.insert(0, {str(PROJECT_ROOT / 'deploy' / 'pc')!r}); import upgrade, join; "
            "print(json.dumps([upgrade.SOURCES, sorted(join.INSTALL), sorted(join.BUNDLE_FILES)]))")
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "CODE_VAULT_JOIN_PREFIX": "/nonexistent"}
    out = subprocess.run([sys.executable, "-I", "-B", "-c", code], env=env, capture_output=True, text=True, check=True)
    sources, install, bundle = json.loads(out.stdout)
    from vault_web.server import PC_BUNDLE
    assert sources == {name: src for src, name in PC_BUNDLE}
    assert sorted(sources) == install == bundle
    for rel in sources.values():
        assert (PROJECT_ROOT / rel).is_file(), rel
