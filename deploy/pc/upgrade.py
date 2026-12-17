#!/usr/bin/env python3
"""把已经加入保险库的电脑升级到这份代码。在代码目录里运行：

    cd <代码目录> && git pull && sudo python3 deploy/pc/upgrade.py && systemctl --user restart snapshot-ui.service

它做的事（先检查完再动手；已经是最新的就什么都不改，可以重复运行）：
  1. 用这份代码里的 zfs-vault-agent 和将要写入的配置，以 zfsbackup 身份试运行一次（和加入命令同一个检查）；
     不通过就停下，什么都不改；
  2. 去掉 /etc/zfs-autosnap/config.json 里旧版的保留天数（keep_all_days、keep_daily_days）：
     保留规则现在固定在 PVE 上，本机不再设置。原子写入，权限和属主照旧；
  3. 用这份代码替换本机已经装着的程序（只换装着的那些，权限和属主照旧，原子替换）；agent 旁边缺
     code_vault_common.py 时补装（新的 agent 要用它）；
  4. 删掉不再使用的立即备份请求（/var/lib/zfs-autosnap/vault-request）和保险库报告
     （/var/lib/zfs-autosnap/vault/vault.json）：PVE 不再把报告发回电脑，备份结果在 PVE 的保险库页面上看。

它不会：动本机的 ZFS 快照、PVE 上的备份历史、授权文件和定时器。
还没有加入保险库的电脑请用保险库页面上「添加电脑」给出的命令。
"""

from __future__ import annotations

import os
import sys

sys.dont_write_bytecode = True  # 以 root 运行：不在代码目录里留下 root 所有的 __pycache__
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # python3 -I 也能找到同目录的 join.py
import join  # noqa: E402  同目录的加入命令：路径、原子写入、试运行都用它的那一份
from join import CONFIG, INSTALL, MANAGED, SBIN, P, Stop, say  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# 安装包里的文件来自代码里的哪里（与保险库页面打包给加入命令的是同一批文件）
SOURCES = {
    "zfs-vault-agent": "system/zfs-vault-agent",
    "code_vault_common.py": "system/code_vault_common.py",
    "code-vault-restore": "system/code-vault-restore",
    "zfs-autosnap": "system/zfs-autosnap",
    "zfs-autosnap-admin": "system/zfs-autosnap-admin",
    "org.ppbox.zfs-autosnap.policy": "system/org.ppbox.zfs-autosnap.policy",
    "vault-uninstall.py": "deploy/pc/uninstall.py",
}
STATE_DIR = "/var/lib/zfs-autosnap"
# 不再使用的东西：(所在目录, 目录里的文件)。先删文件，目录空了再删目录
LEFTOVERS = ((f"{STATE_DIR}/vault-request", "request"), (f"{STATE_DIR}/vault", "vault.json"))


def read_bundle() -> dict[str, bytes]:
    files = {}
    for name, rel in SOURCES.items():
        try:
            with open(os.path.join(REPO, rel), "rb") as fh:
                files[name] = fh.read()
        except OSError:
            raise Stop(f"代码目录 {REPO} 里没有 {rel}，已停止（没有改动任何东西）。请先在代码目录里 git pull") from None
    return files


def plan_programs(files: dict[str, bytes]) -> list[tuple[str, bytes, os.stat_result | None, int | None]]:
    """本机已经装着、内容和这份代码不同的程序：(安装位置, 新内容, 现在的文件状态, 新装时的权限)。
    没装的不装，只有一样例外：装着 agent、旁边却没有 code_vault_common.py（f3d0b72 时按 README 只装了 agent），
    新的 agent 离不开它，补装上。"""
    plan = []
    for name, (dest, mode) in INSTALL.items():
        real = P(dest)
        if not os.path.lexists(real):
            # 新的 agent 要读它旁边的 common；f3d0b72 时按 README 只装了 agent
            if name == "code_vault_common.py" and os.path.lexists(P(INSTALL["zfs-vault-agent"][0])):
                plan.append((dest, files[name], None, mode))
            continue
        if os.path.islink(real) or not os.path.isfile(real):
            raise Stop(f"{dest} 不是普通文件（可能是链接），已停止（没有改动任何东西）")
        with open(real, "rb") as fh:
            if fh.read() == files[name]:
                continue
        plan.append((dest, files[name], os.stat(real), None))
    return plan


def plan_leftovers() -> list[tuple[str, str]]:
    """还在的不再使用的东西：(目录, 文件)。目录或文件是链接时停止，不跟着链接删别处的东西。"""
    found = []
    for folder, fname in LEFTOVERS:
        real = P(folder)
        if not os.path.lexists(real):
            continue
        if os.path.islink(real) or not os.path.isdir(real):
            raise Stop(f"{folder} 不是普通目录（可能是链接），已停止（没有改动任何东西）")
        inner = os.path.join(real, fname)
        if os.path.lexists(inner) and (os.path.islink(inner) or not os.path.isfile(inner)):
            raise Stop(f"{folder}/{fname} 不是普通文件（可能是链接），已停止（没有改动任何东西）")
        found.append((folder, fname))
    return found


def write_config(original: bytes, data: bytes, checked: join.Attrs) -> None:
    """原子写入去掉保留天数的配置，权限和属主是试运行时的那一份（checked，即原文件的）；
    期间内容、权限或属主被别的程序改过就停下，不覆盖。"""
    real = P(CONFIG)
    with open(real, "rb") as fh:
        changed = fh.read() != original
    if changed or join._attrs(real) != checked:
        raise Stop(f"{CONFIG} 在运行期间被别的程序改过，已停止（没有覆盖它，程序也还没有替换）")
    mode, *ids = checked
    join.write_file(CONFIG, data, mode, ids=tuple(ids))
    say("更新", f"{CONFIG}：去掉了旧版的保留天数（{'、'.join(join.RETIRED_VAULT_KEYS)}），保留规则固定在 PVE 上")


def remove_leftover(folder: str, fname: str) -> None:
    real = P(folder)
    inner = os.path.join(real, fname)
    if os.path.lexists(inner):
        os.unlink(inner)
        say("删除", f"{folder}/{fname}（不再使用）")
    if os.listdir(real):
        say("保留", f"{folder} 里还有别的文件，没有删这个目录")
        return
    os.rmdir(real)
    say("删除", f"{folder}（空目录，不再使用）")


def main() -> int:
    if not join.PREFIX and os.geteuid() != 0:
        raise Stop("请用 sudo 运行：sudo python3 deploy/pc/upgrade.py")
    if not os.path.lexists(P(MANAGED)) and not os.path.lexists(P(f"{SBIN}/zfs-vault-agent")):
        raise Stop("这台电脑还没有加入保险库（没有 /etc/zfs-autosnap/vault-managed.json，也没有 zfs-vault-agent），"
                   "没有改动任何东西。加入请用 PVE 保险库页面上「添加电脑」给出的命令")

    files = read_bundle()
    got = join.read_config()
    if got is None:
        raise Stop(f"找不到 {CONFIG}，已停止（没有改动任何东西）。请在 PVE 的保险库页面上重新添加这台电脑")
    original, cfg = got
    vault = cfg.get("vault")
    name = vault.get("source_name") if isinstance(vault, dict) else None
    new_config = join.drop_retired_keys(cfg)
    programs = plan_programs(files)
    leftovers = plan_leftovers()
    if new_config is None and not programs and not leftovers:
        say("完成", "已经是最新的，没有要改的东西")
        return 0

    attrs = join.final_attrs(original)
    join.preflight(files, name, new_config, attrs)
    if new_config is not None:
        write_config(original, new_config, attrs[0])
    for dest, data, st, mode in programs:
        if st is None:
            join.write_file(dest, data, mode, owner="root")
            say("安装", dest)
        else:
            join.write_file(dest, data, st.st_mode & 0o7777, ids=(st.st_uid, st.st_gid))
            say("更新", dest)
    for folder, fname in leftovers:
        remove_leftover(folder, fname)
    say("完成", "升级好了。请重启本机页面（不要加 sudo）：systemctl --user restart snapshot-ui.service")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Stop as exc:
        print(f"[停止] {exc}", file=sys.stderr)
        sys.exit(1)
