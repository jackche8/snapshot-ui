#!/usr/bin/env python3
"""把这台电脑从保险库里撤出来：sudo python3 /usr/local/lib/snapshot-ui/vault-uninstall.py

删掉加入命令写入的两行只读授权（清单里记着原文，原来就有的行一行不动，被它换掉的行放回去）、
zfs-vault-agent、code_vault_common.py、code-vault-restore、保险库设置 /etc/code-vault/config.json、
卸载脚本与清单本身；zfsbackup 账号是加入时新建的（清单 users 里有它），就删掉账号和它空了的授权文件、
.ssh 与家目录。之后空了的 /etc/code-vault、/var/lib/code-vault、/usr/local/lib/snapshot-ui 也删掉。
不还原旧版 agent。可以重复运行。

不动：你自己的文件、这台电脑上的 ZFS 快照、手写的授权行；PVE 上已封存或保留的历史也不受影响。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

PREFIX = os.environ.get("CODE_VAULT_JOIN_PREFIX", "")
MARK = "# snapshot-ui:code-vault"
MANIFEST = "/var/lib/code-vault/join-manifest.json"
AUTH_FILES = ("/root/.ssh/authorized_keys", "/var/lib/zfsbackup/.ssh/authorized_keys")
VAULT_FILES = (
    "/usr/local/sbin/zfs-vault-agent",
    "/usr/local/sbin/code_vault_common.py",
    "/usr/local/sbin/code-vault-restore",
    "/etc/code-vault/config.json",
    "/usr/local/lib/snapshot-ui/vault-uninstall.py",
)
AGENT_HOME = "/var/lib/zfsbackup"
# 加入命令建的目录：空了就删（PVE 宿主机上同名的目录不会走到这里：卸载只在电脑上运行）
VAULT_DIRS = ("/etc/code-vault", "/var/lib/code-vault", "/usr/local/lib/snapshot-ui")


def P(path: str) -> str:
    return PREFIX + path


def say(tag: str, text: str) -> None:
    print(f"[{tag}] {text}", flush=True)


def sysrun(cmd: list[str]) -> None:
    if PREFIX:
        with open(P("/commands.log"), "a", encoding="utf-8") as fh:
            fh.write(" ".join(cmd) + "\n")
        return
    subprocess.run(cmd, stdin=subprocess.DEVNULL, check=False)


def undo_auth_lines(path: str, record: object) -> None:
    """只删加入命令写入的那一行（清单里记着原文），并放回它当时换掉的带标记的行。

    清单里没有记录就一行都不动：带同一个标记的行也可能是以前手写的，分不清的时候宁可留着，由用户自己删。
    """
    real = P(path)
    if os.path.islink(real) or not os.path.isfile(real):
        return
    added = record.get("added") if isinstance(record, dict) else None
    restore = [ln for ln in (record.get("replaced") or []) if isinstance(ln, str)] if isinstance(record, dict) else []
    with open(real, encoding="utf-8", errors="surrogateescape", newline="") as fh:  # 原样读：\r 也是行的一部分
        lines = fh.read().split("\n")
    if not isinstance(added, str):
        if any(ln.rstrip().endswith(MARK) for ln in lines):
            say("提示", f"{path} 里有带 {MARK} 标记的行，但没有记录是这次加入写的，没有删。不再需要时请手动删除")
        return
    if lines and lines[-1] == "":
        lines.pop()
    kept = [ln for ln in lines if ln != added]
    kept += [ln for ln in restore if ln not in kept]
    if kept == lines:
        say("跳过", f"{path} 里没有这次加入写入的授权行")
        return
    st = os.stat(real)
    tmp = f"{real}.tmp-{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape", newline="") as fh:
        fh.write("".join(ln + "\n" for ln in kept))
    os.chmod(tmp, st.st_mode & 0o777)
    if not PREFIX:
        os.chown(tmp, st.st_uid, st.st_gid)
    os.rename(tmp, real)
    say("删除", f"{path} 里加入命令写入的那一行" + ("，并放回了它换掉的行" if restore else "") + "（其他行没有动）")


def remove_empty_dir(path: str) -> None:
    real = P(path)
    if os.path.islink(real) or not os.path.isdir(real):
        return
    if os.listdir(real):
        say("保留", f"{path}（里面还有别的文件）")
        return
    os.rmdir(real)
    say("删除", f"{path}（空目录）")


def remove_agent_home() -> None:
    """zfsbackup 是加入时新建的：授权文件里已经没有别的行就删掉它，再删空了的 .ssh 和家目录。"""
    auth = P(f"{AGENT_HOME}/.ssh/authorized_keys")
    if os.path.isfile(auth) and not os.path.islink(auth):
        with open(auth, encoding="utf-8", errors="surrogateescape") as fh:
            if fh.read().strip():
                say("保留", f"{AGENT_HOME}/.ssh/authorized_keys（里面还有别的授权行）")
                return
        os.unlink(auth)
    remove_empty_dir(f"{AGENT_HOME}/.ssh")
    remove_empty_dir(AGENT_HOME)


def main() -> int:
    if not PREFIX and os.geteuid() != 0:
        print("请用 sudo 运行", file=sys.stderr)
        return 1
    try:
        with open(P(MANIFEST), encoding="utf-8") as fh:
            man = json.load(fh)
    except (OSError, ValueError):
        man = {}
    records = man.get("auth_lines") if isinstance(man.get("auth_lines"), dict) else {}
    for path in AUTH_FILES:
        undo_auth_lines(path, records.get(path))
    for path in VAULT_FILES:
        real = P(path)
        if os.path.isfile(real) and not os.path.islink(real):
            os.unlink(real)
            say("删除", path)
    if "zfsbackup" in (man.get("users") or []):
        sysrun(["userdel", "zfsbackup"])
        say("删除", "账号 zfsbackup")
        remove_agent_home()
    if os.path.isfile(P(MANIFEST)) and not os.path.islink(P(MANIFEST)):
        os.unlink(P(MANIFEST))
    for path in VAULT_DIRS:
        remove_empty_dir(path)
    say("完成", "这台电脑的保险库接入已撤掉；这台电脑上的文件、ZFS 快照和 PVE 上已有的历史都没有动")
    return 0


if __name__ == "__main__":
    sys.exit(main())
