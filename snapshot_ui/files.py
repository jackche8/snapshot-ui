"""在快照里只读浏览、与现在对比、搜索文件名、列出“那时有、现在没有”。

路径一律逐级 lstat 检查：只能进入真实目录，不跟随符号链接，不能用 .. 跳出快照根目录。
"""

from __future__ import annotations

import os
import stat
import time
from dataclasses import dataclass, field


class FileError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def split_rel(rel: str | None) -> list[str]:
    if not rel:
        return []
    if not isinstance(rel, str):
        raise FileError("bad_path", "路径不合法")
    parts = rel.split("/")
    for p in parts:
        if p in ("", ".", "..") or "\x00" in p:
            raise FileError("bad_path", "路径不合法")
    return parts


@dataclass
class Ctx:
    """一个数据集的一个快照：快照根目录与现在的根目录。"""

    mountpoint: str
    snapshot: str

    def __post_init__(self) -> None:
        if not self.snapshot or "/" in self.snapshot or self.snapshot in (".", "..") or "\x00" in self.snapshot:
            raise FileError("bad_snapshot", "快照名不合法")

    @property
    def snap_root(self) -> str:
        return os.path.join(self.mountpoint, ".zfs", "snapshot", self.snapshot)

    @property
    def live_root(self) -> str:
        return self.mountpoint


def snap_dir(ctx: Ctx, parts: list[str]) -> str:
    """快照里的目录；每一级都必须是真实目录。"""
    try:
        st = os.stat(ctx.snap_root)  # 快照目录由 ZFS 自动挂载，根本身可以跟随
    except FileNotFoundError:
        raise FileError("gone", "这个快照已不存在，可能已按保留规则自动清理", 404) from None
    except PermissionError:
        raise FileError("forbidden", "没有权限读取这个快照", 403) from None
    if not stat.S_ISDIR(st.st_mode):
        raise FileError("gone", "这个快照已不存在，可能已按保留规则自动清理", 404)
    path = ctx.snap_root
    for p in parts:
        path = os.path.join(path, p)
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            raise FileError("missing", "快照里没有这个文件夹", 404) from None
        except PermissionError:
            raise FileError("forbidden", "没有权限读取这个文件夹", 403) from None
        if stat.S_ISLNK(st.st_mode):
            raise FileError("link", "这是一个链接，不能进入")
        if not stat.S_ISDIR(st.st_mode):
            raise FileError("not_dir", "这不是文件夹")
    return path


def live_dir(ctx: Ctx, parts: list[str]) -> str | None:
    """现在的对应目录；任一级不存在或不是真实目录时返回 None。"""
    path = ctx.live_root
    for p in parts:
        path = os.path.join(path, p)
        try:
            st = os.lstat(path)
        except OSError:
            return None
        if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
            return None
    return path


def _kind(mode: int) -> str:
    if stat.S_ISLNK(mode):
        return "link"
    if stat.S_ISDIR(mode):
        return "dir"
    if stat.S_ISREG(mode):
        return "file"
    return "other"


def _info(st: os.stat_result, path: str) -> dict:
    kind = _kind(st.st_mode)
    link = ""
    if kind == "link":
        try:
            link = os.readlink(path)
        except OSError:
            link = ""
    return {"kind": kind, "size": None if kind == "dir" else st.st_size, "mtime": int(st.st_mtime), "link": link}


def compare(info: dict, live_st: os.stat_result | None, live_path: str) -> str:
    """与现在比较：deleted 已删除 / modified 已修改 / same 未变。文件夹只看本层是否有增删。"""
    if live_st is None:
        return "deleted"
    kind = _kind(live_st.st_mode)
    if kind != info["kind"]:
        return "modified"
    if kind == "link":
        try:
            return "same" if os.readlink(live_path) == info["link"] else "modified"
        except OSError:
            return "unknown"
    if kind == "file" and live_st.st_size != info["size"]:
        return "modified"
    return "same" if int(live_st.st_mtime) == info["mtime"] else "modified"


def _item(name: str, rel: str, info: dict, state: str, live_st: os.stat_result | None) -> dict:
    now = None
    if live_st is not None:
        lk = _kind(live_st.st_mode)
        now = {"kind": lk, "size": None if lk == "dir" else live_st.st_size, "mtime": int(live_st.st_mtime)}
    return {"name": name, "rel": rel, **info, "state": state, "now": now}


def _live_entries(live: str | None) -> tuple[dict[str, os.DirEntry], bool]:
    if live is None:
        return {}, True
    try:
        with os.scandir(live) as it:
            return {e.name: e for e in it}, True
    except OSError:
        return {}, False


def _sort(items: list[dict]) -> list[dict]:
    return sorted(items, key=lambda i: (i["kind"] != "dir", i["name"].lower(), i["name"]))


def list_dir(ctx: Ctx, rel: str) -> dict:
    parts = split_rel(rel)
    d = snap_dir(ctx, parts)
    try:
        with os.scandir(d) as it:
            entries = list(it)
    except PermissionError:
        raise FileError("forbidden", "没有权限读取这个文件夹", 403) from None
    live = live_dir(ctx, parts)
    live_map, live_readable = _live_entries(live)
    items, skipped = [], 0
    for e in entries:
        try:
            info = _info(e.stat(follow_symlinks=False), e.path)
        except OSError:
            skipped += 1
            continue
        le = live_map.get(e.name)
        live_st = None
        if le is not None:
            try:
                live_st = le.stat(follow_symlinks=False)
            except OSError:
                live_st = None
        if not live_readable:
            state = "unknown"
        else:
            state = compare(info, live_st, os.path.join(live or "", e.name))
        items.append(_item(e.name, "/".join([*parts, e.name]), info, state, live_st))
    return {"items": _sort(items), "skipped": skipped, "live_exists": live is not None}


@dataclass
class Budget:
    max_dirs: int
    max_seconds: float
    max_results: int
    dirs: int = 0
    skipped: int = 0
    truncated: str = ""
    start: float = field(default_factory=time.monotonic)

    def tick(self) -> bool:
        """进入一个目录前调用；超出上限时返回 False 并记下原因。"""
        if self.truncated:
            return False
        if self.dirs >= self.max_dirs:
            self.truncated = f"已扫描 {self.max_dirs} 个文件夹，超出上限"
            return False
        if time.monotonic() - self.start > self.max_seconds:
            self.truncated = f"扫描超过 {int(self.max_seconds)} 秒，超出上限"
            return False
        self.dirs += 1
        return True

    def full(self, n: int) -> bool:
        if n >= self.max_results:
            self.truncated = f"结果超过 {self.max_results} 条"
            return True
        return False

    def result(self, items: list[dict]) -> dict:
        return {"items": items, "skipped": self.skipped, "truncated": self.truncated, "scanned_dirs": self.dirs}


def _scan(ctx: Ctx, parts: list[str], budget: Budget, on_entry) -> None:
    """深度优先遍历快照里的真实目录；on_entry 返回 True 表示继续进入该子目录。"""
    stack = [(snap_dir(ctx, parts), live_dir(ctx, parts), parts)]
    while stack:
        sdir, ldir, p = stack.pop()
        if not budget.tick():
            return
        try:
            with os.scandir(sdir) as it:
                entries = list(it)
        except OSError:
            budget.skipped += 1
            continue
        live_map, _ = _live_entries(ldir)
        for e in sorted(entries, key=lambda x: x.name, reverse=True):
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                budget.skipped += 1
                continue
            le = live_map.get(e.name)
            try:
                live_st = le.stat(follow_symlinks=False) if le is not None else None
            except OSError:
                live_st = None
            descend = on_entry(e, st, live_st, p, ldir)
            if budget.truncated:
                return
            if descend and stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                child_live = os.path.join(ldir, e.name) if ldir and live_st is not None and stat.S_ISDIR(live_st.st_mode) else None
                stack.append((e.path, child_live, [*p, e.name]))


def search(ctx: Ctx, rel: str, q: str, budget: Budget) -> dict:
    needle = (q or "").strip().lower()
    if not needle:
        raise FileError("bad_query", "请输入要搜索的文件名")
    found: list[dict] = []

    def on_entry(e, st, live_st, p, ldir) -> bool:
        if needle in e.name.lower():
            info = _info(st, e.path)
            state = compare(info, live_st, os.path.join(ldir or "", e.name))
            found.append(_item(e.name, "/".join([*p, e.name]), info, state, live_st))
            budget.full(len(found))
        return True

    _scan(ctx, split_rel(rel), budget, on_entry)
    return budget.result(_sort(found))


def deleted_since(ctx: Ctx, rel: str, budget: Budget) -> dict:
    """那时有、现在没有：只列最外层被删除的条目，不再进入已删除的文件夹。"""
    found: list[dict] = []

    def on_entry(e, st, live_st, p, ldir) -> bool:
        if live_st is None:
            found.append(_item(e.name, "/".join([*p, e.name]), _info(st, e.path), "deleted", None))
            budget.full(len(found))
            return False
        return True

    _scan(ctx, split_rel(rel), budget, on_entry)
    return budget.result(sorted(found, key=lambda i: i["rel"].lower()))
