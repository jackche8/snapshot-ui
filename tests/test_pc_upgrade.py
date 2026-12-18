"""deploy/pc/upgrade.py：已经加入保险库的电脑升级到这份代码。

在一个临时目录里搭出电脑的文件树（CODE_VAULT_JOIN_PREFIX，与加入命令的测试同一个开关），以子进程运行真实的
upgrade.py：只替换已经装着的程序（权限、属主照旧，原子替换），去掉配置里旧版的保留天数，删掉不再使用的
立即备份请求和保险库报告；再运行一次什么都不改。没有加入过、配置是链接或读不了时停下，一个字节也不改。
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
CONFIG = "etc/zfs-autosnap/config.json"
MARKER = "etc/zfs-autosnap/vault-managed.json"
POLICY = "usr/share/polkit-1/actions/org.ppbox.zfs-autosnap.policy"
REQUEST = "var/lib/zfs-autosnap/vault-request"
REPORT_DIR = "var/lib/zfs-autosnap/vault"

OLD_VAULT = {
    "source_name": "desktop",
    "dirs": ["/data/projects", "/data/backup"],
    "exclude": [".pp/tmp/", "node_modules/"],
    "dir_excludes": {},
    "keep_env": True,
    "respect_gitignore": True,
    "every_minutes": 20,
    "keep_all_days": 7,
    "keep_daily_days": 30,
}
OLD_CONFIG = {"dirs": ["/data"], "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52}, "retired": {},
              "vault": OLD_VAULT}


def _write(path: Path, data: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(mode)


@pytest.fixture()
def pc(tmp_path: Path) -> Path:
    """一台用旧版加入过保险库的电脑：标记、旧版 agent 和 common、旧配置、请求和报告都在；没装 zfs-autosnap-admin；
    策略文件已经是最新的。"""
    root = tmp_path / "pc"
    _write(root / MARKER, b'{"url": "http://192.0.2.60:8080/vault", "source": "desktop"}\n', 0o644)
    _write(root / SBIN / "zfs-vault-agent", b"#!/usr/bin/python3\n# old agent\n", 0o750)
    _write(root / SBIN / "code_vault_common.py", b"# old common\n", 0o644)
    _write(root / POLICY, (PROJECT_ROOT / "system" / "org.ppbox.zfs-autosnap.policy").read_bytes(), 0o644)
    _write(root / CONFIG, json.dumps(OLD_CONFIG, indent=2).encode() + b"\n", 0o640)
    _write(root / REQUEST / "request", b"1797143820-0123456789abcdef\n", 0o644)
    _write(root / REPORT_DIR / "vault.json", b'{"schema_version": 3}\n', 0o644)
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


def test_upgrade_replaces_installed_programs_strips_retention_and_removes_leftovers(pc: Path) -> None:
    agent, common = pc / SBIN / "zfs-vault-agent", pc / SBIN / "code_vault_common.py"
    inodes = {p: p.stat().st_ino for p in (agent, common, pc / CONFIG)}
    policy_before = (pc / POLICY).stat().st_ino
    proc = upgrade(pc)
    assert proc.returncode == 0, proc.stderr
    # 只换装着的程序：内容来自这份代码，权限照旧，原子替换（新的 inode），没装的不装
    assert agent.read_bytes() == (PROJECT_ROOT / "system" / "zfs-vault-agent").read_bytes()
    assert common.read_bytes() == (PROJECT_ROOT / "system" / "code_vault_common.py").read_bytes()
    assert (agent.stat().st_mode & 0o7777, common.stat().st_mode & 0o7777) == (0o750, 0o644)
    assert agent.stat().st_ino != inodes[agent] and common.stat().st_ino != inodes[common]
    assert (pc / POLICY).stat().st_ino == policy_before, "unchanged program is not rewritten"
    for absent in ("zfs-autosnap-admin", "zfs-autosnap", "code-vault-restore"):
        assert not (pc / SBIN / absent).exists(), absent
    assert not (pc / "usr/local/lib/snapshot-ui/vault-uninstall.py").exists()
    # 配置：只去掉两个旧键，其余一字不差，权限照旧，原子写入
    cfg = json.loads((pc / CONFIG).read_text(encoding="utf-8"))
    assert cfg["vault"] == {k: v for k, v in OLD_VAULT.items() if k not in ("keep_all_days", "keep_daily_days")}
    assert {k: v for k, v in cfg.items() if k != "vault"} == {k: v for k, v in OLD_CONFIG.items() if k != "vault"}
    assert (pc / CONFIG).stat().st_mode & 0o7777 == 0o640 and (pc / CONFIG).stat().st_ino != inodes[pc / CONFIG]
    # 不再使用的请求和报告连同空目录一起删掉
    assert not (pc / REQUEST).exists() and not (pc / REPORT_DIR).exists()
    assert "[完成] 升级好了" in proc.stdout and "systemctl --user restart snapshot-ui.service" in proc.stdout
    assert not list(PROJECT_ROOT.joinpath("deploy", "pc").glob("__pycache__")), "no bytecode left in the checkout"
    # 再运行一次：什么都不改
    before = tree(pc)
    again = upgrade(pc)
    assert again.returncode == 0, again.stderr
    assert "[完成] 已经是最新的" in again.stdout
    assert tree(pc) == before


def test_upgrade_keeps_a_leftover_folder_that_holds_other_files(pc: Path) -> None:
    (pc / REPORT_DIR / "notes.txt").write_text("mine\n", encoding="utf-8")
    proc = upgrade(pc)
    assert proc.returncode == 0, proc.stderr
    assert not (pc / REPORT_DIR / "vault.json").exists() and (pc / REPORT_DIR / "notes.txt").read_text() == "mine\n"
    assert "[保留]" in proc.stdout


def test_upgrade_refuses_a_computer_that_never_joined(pc: Path) -> None:
    (pc / MARKER).unlink()
    (pc / SBIN / "zfs-vault-agent").unlink()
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
    assert proc.returncode == 1 and proc.stderr.startswith("[停止] ") and "etc/zfs-autosnap/config.json" in proc.stderr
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
