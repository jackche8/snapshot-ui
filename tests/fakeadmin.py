#!/usr/bin/python3
"""假 zfs-autosnap-admin：只实现以本机用户身份直接调用的只读子命令 vault-check-dir、vault-preview。

在临时目录搭的假 /data（SNAPSHOT_UI_VAULT_ROOT）上按与真实 admin 相同的输出形状给结果；规则匹配只覆盖测试用到的写法：
锚定的 /a/b/、全局的 name/、通配的 .venv*/、带路径的 .pp/tmp/、同目录 .gitignore 里的 name/。
其余子命令与真实 admin 一样要求 root。
- FAKE_ADMIN_CTL：控制文件（JSON），可选 {"check_error": "...", "preview_error": "...", "preview_delay": 秒,
  "preview_incomplete": "原因"（与真实 admin 遇到 rsync rc=23/24 时一样返回 complete=false 和 incomplete_reason）}
- FAKE_ADMIN_LOG：每次调用追加一行 JSON
"""

from __future__ import annotations

import fnmatch
import json
import os
import sys
import time


def emit(payload: dict, code: int) -> int:
    print(json.dumps(payload, ensure_ascii=False))
    return code


def ctl() -> dict:
    path = os.environ.get("FAKE_ADMIN_CTL")
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return {}


def config() -> dict:
    with open(os.environ["ZFS_AUTOSNAP_CONFIG"], encoding="utf-8") as fh:
        return json.load(fh)["vault"]


def path_error(raw: str) -> str | None:
    root = os.environ["SNAPSHOT_UI_VAULT_ROOT"].rstrip("/")
    if not raw.startswith(root + "/"):
        return f"保险库目录必须位于 /data/ 下: {raw}"
    if os.path.normpath(raw) != raw:
        return f"路径必须为规范形式，请使用: {os.path.normpath(raw)}"
    if not os.path.lexists(raw):
        return f"路径不存在: {raw}"
    if os.path.realpath(raw) != raw:
        return f"路径含符号链接，请使用真实路径: {os.path.realpath(raw)}"
    if not os.path.isdir(raw):
        return f"路径不是目录: {raw}"
    return None


def overlap(a: str, b: str) -> bool:
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def check(raw: str) -> int:
    c = ctl()
    if c.get("check_error"):
        return emit({"ok": False, "error": c["check_error"], "overlaps": []}, 1)
    err = path_error(raw)
    if err:
        return emit({"ok": False, "error": err, "overlaps": []}, 1)
    hits = [d for d in config()["dirs"] if overlap(raw, d)]
    if hits:
        return emit({"ok": False, "error": f"vault directory overlaps with existing directory: {raw} vs {hits[0]}", "overlaps": hits}, 1)
    return emit({"ok": True, "error": None, "overlaps": []}, 0)


def rule_for(rel: str, name: str, parent_dir: str, dir_pats: list[str], glob_pats: list[str], gitignore: bool) -> str | None:
    for pat in dir_pats:
        if pat.startswith("/") and pat.strip("/") == rel:
            return f"本目录 {pat}"
    for pat in glob_pats:
        body = pat.rstrip("/")
        if "/" in body:
            if rel == body or rel.endswith("/" + body):
                return f"全局 {pat}"
        elif fnmatch.fnmatchcase(name, body):
            return f"全局 {pat}"
    if gitignore:
        gi = os.path.join(parent_dir, ".gitignore")
        if os.path.isfile(gi):
            with open(gi, encoding="utf-8") as fh:
                if any(line.strip().rstrip("/") == name for line in fh):
                    return ".gitignore"
    return None


def sizes(path: str) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for f in files:
            fp = os.path.join(dirpath, f)
            if not os.path.islink(fp):
                total += os.lstat(fp).st_size
    return total


def node(path: str, rel: str, depth: int, max_depth: int, rules: tuple, excluded_by: str | None) -> dict:
    name = os.path.basename(path)
    if excluded_by is not None:
        return {"name": name, "included_bytes": 0, "total_bytes": sizes(path), "excluded_by": excluded_by, "children": []}
    included, total, children = 0, 0, []
    for entry in sorted(os.scandir(path), key=lambda e: e.name):
        if entry.is_symlink():
            continue
        if entry.is_file():
            size = entry.stat().st_size
            included += size
            total += size
        elif entry.is_dir():
            crel = f"{rel}/{entry.name}" if rel else entry.name
            ex = rule_for(crel, entry.name, path, *rules)
            child = node(entry.path, crel, depth + 1, max_depth, rules, ex)
            included += child["included_bytes"]
            total += child["total_bytes"]
            if depth < max_depth:
                children.append(child)
    if depth >= max_depth:
        children = []
    return {"name": name, "included_bytes": included, "total_bytes": total, "excluded_by": None, "children": children}


def preview(rest: list[str]) -> int:
    c = ctl()
    if c.get("preview_delay"):
        time.sleep(float(c["preview_delay"]))
    if c.get("preview_error"):
        return emit({"ok": False, "error": c["preview_error"]}, 1)
    raw, depth = rest[0], 2
    if "--depth" in rest:
        depth = int(rest[rest.index("--depth") + 1])
    err = path_error(raw)
    if err:
        return emit({"ok": False, "error": err}, 1)
    v = config()
    parent = next((d for d in v["dirs"] if raw == d or raw.startswith(d + "/")), None)
    root = parent or raw
    rules = (v.get("dir_excludes", {}).get(parent, []) if parent else [], v["exclude"], v.get("respect_gitignore", True))
    rel = raw[len(root) + 1:] if raw != root else ""
    ex = rule_for(rel, os.path.basename(raw), os.path.dirname(raw), *rules) if rel else None
    tree = node(raw, rel, 0, depth, rules, ex)
    why = c.get("preview_incomplete")
    return emit({"ok": True, "complete": not why, "incomplete_reason": why or None, "action": "vault-preview", "path": raw,
                 "parent": parent, **tree}, 0)


def main() -> int:
    argv = sys.argv[1:]
    log = os.environ.get("FAKE_ADMIN_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(argv, ensure_ascii=False) + "\n")
    if len(argv) == 2 and argv[0] == "vault-check-dir":
        return check(argv[1])
    if len(argv) >= 2 and argv[0] == "vault-preview":
        return preview(argv[1:])
    return emit({"ok": False, "error": "root privileges required"}, 1)


if __name__ == "__main__":
    sys.exit(main())
