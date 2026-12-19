#!/usr/bin/env python3
"""把已经加入保险库的电脑升级到这份代码。在代码目录里运行：

    cd <代码目录> && git pull && sudo python3 deploy/pc/upgrade.py

它做的事（先检查完再动手；已经是最新的就什么都不改，可以重复运行）：
  1. 用这份代码里的 zfs-vault-agent 读本机的 /etc/code-vault/config.json，以 zfsbackup 身份试运行一次
     （和加入命令同一个检查）；不通过就停下，什么都不改。设置读不懂（例如还带着旧版的 keep_all_days、
     keep_daily_days）也在这一步按 agent 的校验报错；
  2. 把这份代码里加入命令装的四个文件（agent、common、找回命令、卸载脚本）装到同样的位置：已有的原子替换，
     权限和属主照旧；缺的按加入命令的权限装上（root）。

它不会：改本机的设置、动 PVE 上的备份历史和授权文件。
还没有加入保险库的电脑（没有 /etc/code-vault/config.json）请用保险库页面上「添加电脑」给出的命令。
"""

from __future__ import annotations

import os
import sys

sys.dont_write_bytecode = True  # 以 root 运行：不在代码目录里留下 root 所有的 __pycache__
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # python3 -I 也能找到同目录的 join.py
import join  # noqa: E402  同目录的加入命令：路径、原子写入、试运行都用它的那一份
from join import CONFIG, INSTALL, P, Stop, say  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# 安装包里的文件来自代码里的哪里（与保险库页面打包给加入命令的是同一批文件）
SOURCES = {
    "zfs-vault-agent": "system/zfs-vault-agent",
    "code_vault_common.py": "system/code_vault_common.py",
    "code-vault-restore": "system/code-vault-restore",
    "vault-uninstall.py": "deploy/pc/uninstall.py",
}


def read_bundle() -> dict[str, bytes]:
    files = {}
    for name, rel in SOURCES.items():
        try:
            with open(os.path.join(REPO, rel), "rb") as fh:
                files[name] = fh.read()
        except OSError:
            raise Stop(f"代码目录 {REPO} 里没有 {rel}，已停止（没有改动任何东西）。请先在代码目录里 git pull") from None
    return files


def plan_programs(files: dict[str, bytes]) -> list[tuple[str, bytes, int, tuple[int, int] | None]]:
    """和这份代码不同或缺少的文件：(安装位置, 新内容, 权限, 属主)。已有的照旧权限和属主；缺的用加入命令的
    权限，属主为 None（装成 root 的）。"""
    plan = []
    for name, (dest, mode) in INSTALL.items():
        real = P(dest)
        if not os.path.lexists(real):
            plan.append((dest, files[name], mode, None))
            continue
        if os.path.islink(real) or not os.path.isfile(real):
            raise Stop(f"{dest} 不是普通文件（可能是链接），已停止（没有改动任何东西）")
        with open(real, "rb") as fh:
            if fh.read() == files[name]:
                continue
        st = os.stat(real)
        plan.append((dest, files[name], st.st_mode & 0o7777, (st.st_uid, st.st_gid)))
    return plan


def main() -> int:
    if not join.PREFIX and os.geteuid() != 0:
        raise Stop("请用 sudo 运行：sudo python3 deploy/pc/upgrade.py")
    got = join.read_config()
    if got is None:
        raise Stop(f"这台电脑还没有加入保险库（没有 {CONFIG}），没有改动任何东西。"
                   "加入请用 PVE 保险库页面上「添加电脑」给出的命令")
    files = read_bundle()
    vault = got[1].get("vault")
    name = vault.get("source_name") if isinstance(vault, dict) else None
    programs = plan_programs(files)
    # 已经是最新的也要检查：设置读不懂时 PVE 每一轮都取不到它，不能说「没事」
    join.preflight(files, name, None, join.final_attrs())
    if not programs:
        say("完成", "已经是最新的，没有要改的东西")
        return 0
    for dest, data, mode, ids in programs:
        join.write_file(dest, data, mode, owner=None if ids else "root", ids=ids)
        say("更新" if ids else "安装", dest)
    say("完成", "升级好了")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Stop as exc:
        print(f"[停止] {exc}", file=sys.stderr)
        sys.exit(1)
