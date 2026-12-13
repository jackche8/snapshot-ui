"""拖入文件夹时浏览器只给名称和第一层子项、不给路径：在保险库根目录（/data）下按名称找同名文件夹，
再按第一层子项的重合程度排序，交给用户确认。只读、有时间和数量上限、不跟随符号链接。"""

from __future__ import annotations

import os
import time
from collections import deque

from .settings import Settings

MAX_DEPTH = 6
MAX_SECONDS = 3.0
MAX_RESULTS = 5
MAX_CHILDREN = 2000
NAME_MAX = 255


def _name(raw: object) -> str | None:
    if not isinstance(raw, str) or not raw or len(raw) > NAME_MAX or "/" in raw or "\x00" in raw or raw in (".", ".."):
        return None
    return raw


def _children(path: str) -> set[str]:
    out: set[str] = set()
    try:
        with os.scandir(path) as it:
            for entry in it:
                out.add(entry.name)
                if len(out) >= MAX_CHILDREN:
                    break
    except OSError:
        pass
    return out


def find(s: Settings, root_dir: str, name: object, children: object) -> dict:
    target = _name(name)
    if target is None:
        return {"ok": False, "error": "文件夹名称不合法", "candidates": []}
    want = {c for c in (children if isinstance(children, list) else [])[:MAX_CHILDREN] if _name(c)}
    root = os.path.realpath(root_dir)
    deadline = time.monotonic() + MAX_SECONDS
    found: list[str] = []
    queue = deque([(root, 0)])
    visited = 0
    complete = True
    while queue:
        if time.monotonic() > deadline or visited >= s.scan_max_dirs:
            complete = False
            break
        cur, depth = queue.popleft()
        visited += 1
        try:
            with os.scandir(cur) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            if entry.name == target:
                found.append(entry.path)
            # 依赖、缓存和隐藏目录里不会是要找的项目，跳过以控制耗时
            if depth + 1 < MAX_DEPTH and not entry.name.startswith(".") and entry.name not in ("node_modules", "__pycache__"):
                queue.append((entry.path, depth + 1))
    rows = []
    for path in found:
        have = _children(path)
        matched = len(want & have)
        rows.append({"path": path, "matched": matched, "total": len(want), "extra": len(have - want),
                     "exact": bool(want) and matched == len(want) and not (have - want)})
    rows.sort(key=lambda r: (-r["matched"], r["extra"], len(r["path"]), r["path"]))
    return {"ok": True, "name": target, "candidates": rows[:MAX_RESULTS], "more": max(0, len(rows) - MAX_RESULTS),
            "complete": complete, "root": root}
