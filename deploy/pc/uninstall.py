#!/usr/bin/env python3
"""把这台电脑从保险库里撤出来：sudo python3 /usr/local/lib/snapshot-ui/vault-uninstall.py

只撤销「加入命令」做过的事：删掉两行只读授权、它新装的文件和定时器、它新建的账号；
被它更新过的文件换回原来那一份。可以重复运行。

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


def drop_marked_lines(path: str) -> None:
    real = P(path)
    if os.path.islink(real) or not os.path.isfile(real):
        return
    with open(real, encoding="utf-8", errors="surrogateescape") as fh:
        lines = fh.read().split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    kept = [ln for ln in lines if not ln.rstrip().endswith(MARK)]
    if len(kept) == len(lines):
        say("跳过", f"{path} 里没有保险库的授权行")
        return
    st = os.stat(real)
    tmp = f"{real}.tmp-{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as fh:
        fh.write("".join(ln + "\n" for ln in kept))
    os.chmod(tmp, st.st_mode & 0o777)
    if not PREFIX:
        os.chown(tmp, st.st_uid, st.st_gid)
    os.rename(tmp, real)
    say("删除", f"{path} 里的保险库授权行（其他行没有动）")


def main() -> int:
    if not PREFIX and os.geteuid() != 0:
        print("请用 sudo 运行", file=sys.stderr)
        return 1
    try:
        with open(P(MANIFEST), encoding="utf-8") as fh:
            man = json.load(fh)
    except (OSError, ValueError):
        man = {}
    for path in AUTH_FILES:
        drop_marked_lines(path)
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
