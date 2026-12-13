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


# 现在对应位置的状态：ok 可读的真实目录；missing 某一级不存在或已不是文件夹（快照里的条目确实不在了）；
# forbidden 没有权限；error 读取失败；link 某一级现在是链接（不跟随）。后三种都无法比较，结果标为“无法比较”。
LIVE_UNKNOWN = ("forbidden", "error", "link")
LIVE_WHY = {"forbidden": "没有权限读取", "error": "读取失败", "link": "现在是一个链接，不跟随比较"}


def _os_why(exc: OSError) -> str:
    if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
        return "missing"
    return "forbidden" if isinstance(exc, PermissionError) else "error"


def live_dir(ctx: Ctx, parts: list[str]) -> tuple[str | None, str]:
    """现在的对应目录及其状态（见上）。只有 ok 时返回路径。"""
    path = ctx.live_root
    for p in parts:
        path = os.path.join(path, p)
        try:
            st = os.lstat(path)
        except OSError as exc:
            return None, _os_why(exc)
        if stat.S_ISLNK(st.st_mode):
            return None, "link"
        if not stat.S_ISDIR(st.st_mode):
            return None, "missing"
    return path, "ok"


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


def _item(name: str, rel: str, info: dict, state: str, live_st: os.stat_result | None, why: str = "") -> dict:
    now = None
    if live_st is not None:
        lk = _kind(live_st.st_mode)
        now = {"kind": lk, "size": None if lk == "dir" else live_st.st_size, "mtime": int(live_st.st_mtime)}
    return {"name": name, "rel": rel, **info, "state": state, "now": now, "why": why}


def _live_entries(live: str | None, status: str) -> tuple[dict[str, os.DirEntry], str]:
    """列出现在的目录；读不了时返回对应的状态，不把它当成空目录。"""
    if live is None or status != "ok":
        return {}, status
    try:
        with os.scandir(live) as it:
            return {e.name: e for e in it}, "ok"
    except OSError as exc:
        return {}, _os_why(exc) if not isinstance(exc, FileNotFoundError) else "missing"


def _live_state(info: dict, name: str, live: str | None, status: str, live_map: dict) -> tuple[str, os.stat_result | None, str]:
    """(与现在比较的结果, 现在的 stat, 无法比较的原因)。"""
    if status == "missing":
        return "deleted", None, ""
    if status != "ok":
        return "unknown", None, status
    le = live_map.get(name)
    if le is None:
        return "deleted", None, ""
    try:
        live_st = le.stat(follow_symlinks=False)
    except FileNotFoundError:
        return "deleted", None, ""
    except OSError as exc:
        return "unknown", None, _os_why(exc)
    st = compare(info, live_st, os.path.join(live or "", name))
    return st, live_st, "error" if st == "unknown" else ""


def _sort(items: list[dict]) -> list[dict]:
    return sorted(items, key=lambda i: (i["kind"] != "dir", i["name"].lower(), i["name"]))


LIST_MAX = 20000  # 单层最多读取的条目数；超出时只列出前面这些并说明


def list_dir(ctx: Ctx, rel: str) -> dict:
    parts = split_rel(rel)
    d = snap_dir(ctx, parts)
    entries, truncated = [], ""
    try:
        with os.scandir(d) as it:
            for e in it:
                if len(entries) >= LIST_MAX:
                    truncated = f"这个文件夹超过 {LIST_MAX} 项，只列出了其中 {LIST_MAX} 项，请用搜索查找"
                    break
                entries.append(e)
    except PermissionError:
        raise FileError("forbidden", "没有权限读取这个文件夹", 403) from None
    except OSError as exc:
        raise FileError("read_error", f"读取快照失败：{exc.strerror or exc}", 500) from None
    live, lstatus = live_dir(ctx, parts)
    live_map, lstatus = _live_entries(live, lstatus)
    items, skipped, unknown = [], 0, 0
    for e in entries:
        try:
            info = _info(e.stat(follow_symlinks=False), e.path)
        except OSError:
            skipped += 1
            continue
        state, live_st, why = _live_state(info, e.name, live, lstatus, live_map)
        unknown += state == "unknown"
        items.append(_item(e.name, "/".join([*parts, e.name]), info, state, live_st, why))
    return {"items": _sort(items), "skipped": skipped, "live_exists": lstatus == "ok", "live": lstatus,
            "unknown": unknown, "truncated": truncated}


@dataclass
class Budget:
    max_dirs: int
    max_seconds: float
    max_results: int
    dirs: int = 0
    skipped: int = 0
    unknown: int = 0  # 现在无法读取、因而无法判断的位置
    unknown_examples: list[str] = field(default_factory=list)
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

    def late(self) -> bool:
        """逐条检查时间上限：一个文件夹里有大量条目时也能按时停下。"""
        if not self.truncated and time.monotonic() - self.start > self.max_seconds:
            self.truncated = f"扫描超过 {int(self.max_seconds)} 秒，超出上限"
        return bool(self.truncated)

    def mark_unknown(self, path: str) -> None:
        self.unknown += 1
        if len(self.unknown_examples) < 5:
            self.unknown_examples.append(path)

    def full(self, n: int) -> bool:
        if n >= self.max_results:
            self.truncated = f"结果超过 {self.max_results} 条"
            return True
        return False

    def result(self, items: list[dict]) -> dict:
        incomplete = ""
        if self.unknown:
            incomplete = f"有 {self.unknown} 个位置现在无法读取（没有权限或读取失败），其中的文件无法判断是否已删除"
        return {"items": items, "skipped": self.skipped, "truncated": self.truncated, "scanned_dirs": self.dirs,
                "unknown": self.unknown, "unknown_examples": self.unknown_examples, "incomplete": incomplete}


def _scan(ctx: Ctx, parts: list[str], budget: Budget, on_entry) -> None:
    """深度优先遍历快照里的真实目录；on_entry(e, st, state, live_st, why, p) 返回 True 表示继续进入该子目录。"""
    live, lstatus = live_dir(ctx, parts)
    stack = [(snap_dir(ctx, parts), live, lstatus, parts)]
    while stack:
        sdir, ldir, lstatus, p = stack.pop()
        if not budget.tick():
            return
        try:
            with os.scandir(sdir) as it:
                entries = list(it)
        except OSError:
            budget.skipped += 1
            continue
        live_map, lstatus = _live_entries(ldir, lstatus)
        if entries and lstatus in LIVE_UNKNOWN:
            budget.mark_unknown(os.path.join(ctx.live_root, *p))
        for e in sorted(entries, key=lambda x: x.name, reverse=True):
            if budget.late():
                return
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                budget.skipped += 1
                continue
            info = _info(st, e.path)
            state, live_st, why = _live_state(info, e.name, ldir, lstatus, live_map)
            if state == "unknown" and lstatus == "ok":
                budget.mark_unknown(os.path.join(ldir or "", e.name))
            descend = on_entry(e, info, state, live_st, why, p)
            if budget.truncated:
                return
            if descend and stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                if state == "deleted":
                    child = (None, "missing")
                elif state == "unknown":
                    child = (None, why or lstatus)
                elif live_st is not None and stat.S_ISLNK(live_st.st_mode):
                    child = (None, "link")
                elif live_st is not None and stat.S_ISDIR(live_st.st_mode):
                    child = (os.path.join(ldir or "", e.name), "ok")
                else:
                    child = (None, "missing")
                stack.append((e.path, *child, [*p, e.name]))


def search(ctx: Ctx, rel: str, q: str, budget: Budget) -> dict:
    needle = (q or "").strip().lower()
    if not needle:
        raise FileError("bad_query", "请输入要搜索的文件名")
    found: list[dict] = []

    def on_entry(e, info, state, live_st, why, p) -> bool:
        if needle in e.name.lower():
            found.append(_item(e.name, "/".join([*p, e.name]), info, state, live_st, why))
            budget.full(len(found))
        return True

    _scan(ctx, split_rel(rel), budget, on_entry)
    return budget.result(_sort(found))


def deleted_since(ctx: Ctx, rel: str, budget: Budget) -> dict:
    """那时有、现在没有：只列最外层被删除的条目，不再进入已删除的文件夹。
    现在无法读取的位置不算删除：不列入结果、不再深入，计入 unknown 并把结果标为不完整。"""
    found: list[dict] = []

    def on_entry(e, info, state, live_st, why, p) -> bool:
        if state == "deleted":
            found.append(_item(e.name, "/".join([*p, e.name]), info, "deleted", None))
            budget.full(len(found))
            return False
        return state != "unknown"

    _scan(ctx, split_rel(rel), budget, on_entry)
    return budget.result(sorted(found, key=lambda i: i["rel"].lower()))
