"""只读调用 zfs / zpool / systemctl，并解析输出。"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass

from .settings import Settings

LABELS = ("frequent", "hourly", "daily", "weekly")
AUTO_RE = re.compile(r"^auto-(frequent|hourly|daily|weekly)-\d{8}-\d{4}$")
HOLD_TAG = "autosnap"
HOLDS_BATCH = 100


class CmdError(Exception):
    """外部命令无法执行或返回失败。"""


def run(cmd: list[str], timeout: float = 20, stdin: bytes | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            cmd,
            input=stdin.decode() if stdin else None,
            stdin=None if stdin else subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CmdError(f"{os.path.basename(cmd[0])} 无法执行：{exc}") from exc


def _ok(proc: subprocess.CompletedProcess[str], what: str) -> str:
    if proc.returncode != 0:
        raise CmdError(f"{what} 失败：{proc.stderr.strip() or proc.returncode}")
    return proc.stdout


def _int(raw: str) -> int | None:
    try:
        return int(raw)
    except ValueError:
        return None


def label_of(snap_name: str) -> str:
    m = AUTO_RE.match(snap_name)
    return m.group(1) if m else "manual"


@dataclass
class Filesystem:
    name: str
    mountpoint: str
    mounted: bool
    snap_used: int | None


@dataclass
class Snapshot:
    dataset: str
    name: str
    creation: int
    used: int | None
    label: str

    @property
    def full(self) -> str:
        return f"{self.dataset}@{self.name}"

    def as_dict(self) -> dict:
        return {"name": self.name, "creation": self.creation, "used": self.used, "label": self.label}


def filesystems(s: Settings) -> list[Filesystem]:
    out = _ok(
        run([s.zfs, "list", "-H", "-p", "-t", "filesystem", "-o", "name,mountpoint,mounted,usedbysnapshots"]),
        "zfs list",
    )
    result = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 3 or not parts[0]:
            continue
        mp = parts[1]
        if mp.startswith("/"):
            mp = os.path.realpath(mp) if os.path.exists(mp) else os.path.normpath(mp)
        result.append(Filesystem(parts[0], mp, parts[2] == "yes", _int(parts[3]) if len(parts) > 3 else None))
    return result


def snapshots(s: Settings) -> dict[str, list[Snapshot]]:
    out = _ok(run([s.zfs, "list", "-H", "-p", "-t", "snapshot", "-o", "name,creation,used"]), "zfs list 快照")
    by_ds: dict[str, list[Snapshot]] = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 2 or "@" not in parts[0]:
            continue
        creation = _int(parts[1])
        if creation is None:
            continue
        ds, name = parts[0].split("@", 1)
        used = _int(parts[2]) if len(parts) > 2 else None
        by_ds.setdefault(ds, []).append(Snapshot(ds, name, creation, used, label_of(name)))
    for snaps in by_ds.values():
        snaps.sort(key=lambda x: (x.creation, x.name))
    return by_ds


def holds(s: Settings, full_names: list[str]) -> tuple[dict[str, set[str]], list[str]]:
    """批量查询锁；一批失败时逐个重试，记录无法查询的快照。"""
    result: dict[str, set[str]] = {n: set() for n in full_names}
    errors: list[str] = []

    def parse(out: str) -> None:
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                result.setdefault(parts[0], set()).add(parts[1])

    for i in range(0, len(full_names), HOLDS_BATCH):
        batch = full_names[i : i + HOLDS_BATCH]
        proc = run([s.zfs, "holds", "-H", *batch])
        if proc.returncode == 0:
            parse(proc.stdout)
            continue
        for name in batch:
            one = run([s.zfs, "holds", "-H", name])
            if one.returncode == 0:
                parse(one.stdout)
            else:
                errors.append(name)
    return result, errors


def pools(s: Settings, names: list[str]) -> list[dict]:
    if not names:
        return []
    out = _ok(run([s.zpool, "list", "-H", "-p", "-o", "name,size,allocated,free,capacity,health", *names]), "zpool list")
    result = []
    for line in out.splitlines():
        p = line.split("\t")
        if len(p) < 6:
            continue
        result.append(
            {"name": p[0], "size": _int(p[1]), "alloc": _int(p[2]), "free": _int(p[3]), "cap": _int(p[4].rstrip("%")), "health": p[5]}
        )
    return result


def timers(s: Settings) -> dict[str, int | None]:
    """返回各类别定时器的下次运行时间（秒）；systemctl 不可用时为空。"""
    proc = run([s.systemctl, "list-timers", "--all", "--no-pager", "-o", "json"])
    if proc.returncode != 0:
        return {}
    try:
        rows = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        return {}
    result: dict[str, int | None] = {}
    for row in rows if isinstance(rows, list) else []:
        unit = str(row.get("unit", ""))
        m = re.fullmatch(r"zfs-autosnap-(frequent|hourly|daily|weekly)\.timer", unit)
        if m:
            nxt = row.get("next")
            result[m.group(1)] = int(nxt) // 1_000_000 if isinstance(nxt, int) and nxt > 0 else None
    return result


def resolve_dir(path: str, fss: list[Filesystem]) -> tuple[Filesystem | None, str | None]:
    """目录 → 所在的已挂载 ZFS 文件系统（与 zfs-autosnap 的判断一致）。"""
    if not path.startswith("/"):
        return None, "请输入以 / 开头的完整路径"
    real = os.path.realpath(path)
    best: Filesystem | None = None
    for fs in fss:
        if not fs.mounted or not fs.mountpoint.startswith("/"):
            continue
        mp = fs.mountpoint
        if mp == "/" or real == mp or real.startswith(mp + "/"):
            if best is None or len(mp) > len(best.mountpoint):
                best = fs
    if best is None:
        return None, "不在已挂载的 ZFS 上，无法快照"
    probe = real
    while not os.path.exists(probe) and probe != "/":
        probe = os.path.dirname(probe)
    try:
        if os.path.exists(best.mountpoint) and os.stat(probe).st_dev != os.stat(best.mountpoint).st_dev:
            return None, "在挂载于 ZFS 下的其他文件系统上（例如临时文件系统），无法快照"
    except OSError:
        pass
    return best, None
