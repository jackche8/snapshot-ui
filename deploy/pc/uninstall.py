#!/usr/bin/env python3
"""把这台电脑从保险库里撤出来：sudo python3 /usr/local/lib/snapshot-ui/vault-uninstall.py

只撤销「加入命令」做过的事：删掉它写入的两行只读授权（清单里记着原文，原来就有的行一行不动，
被它换掉的行放回去）、它新装的文件和定时器、它新建的账号；被它更新过的文件换回原来那一份。可以重复运行。

不会动的东西：本机的 ZFS 快照、/etc/zfs-autosnap/config.json、你自己的文件；
PVE 上已有的备份历史也不受影响，仍按保留规则保留（PVE 之后会显示这台电脑「联系不上」）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

PREFIX = os.environ.get("CODE_VAULT_JOIN_PREFIX", "")
MARK = "# snapshot-ui:code-vault"
MANIFEST = "/var/lib/zfs-autosnap/join-manifest.json"
AUTH_FILES = ("/root/.ssh/authorized_keys", "/var/lib/zfsbackup/.ssh/authorized_keys")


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

    清单里没有记录（旧版加入命令装的）就一行都不动：带同一个标记的行也可能是以前手写的，
    分不清的时候宁可留着，由用户自己删。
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
    units = [u for u in man.get("units", []) if isinstance(u, str) and u.startswith("/etc/systemd/system/zfs-autosnap-")]
    timers = [os.path.basename(u) for u in units if u.endswith(".timer")]
    if timers:
        sysrun(["systemctl", "disable", "--now", *timers])
    for path in [*units, *[f for f in man.get("files", []) if isinstance(f, str)]]:
        real = P(path)
        if os.path.isfile(real) and not os.path.islink(real):
            os.unlink(real)
            say("删除", path)
    for path, backup in (man.get("replaced") or {}).items():
        if isinstance(path, str) and isinstance(backup, str) and os.path.isfile(P(backup)):
            os.replace(P(backup), P(path))
            say("还原", path)
    if units:
        sysrun(["systemctl", "daemon-reload"])
    if "zfsbackup" in (man.get("users") or []):
        sysrun(["userdel", "zfsbackup"])
        say("删除", "账号 zfsbackup")
    if os.path.isfile(P(MANIFEST)):
        os.unlink(P(MANIFEST))
    say("完成", "这台电脑不再向保险库同步。本机快照和 PVE 上已有的备份历史都没有动")
    return 0


if __name__ == "__main__":
    sys.exit(main())
