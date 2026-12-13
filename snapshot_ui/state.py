"""汇总界面需要的状态：备份是否正常、计划与快照、浏览根目录、备份目录、三层防删保护。"""

from __future__ import annotations

import copy
import json
import os
import time
from typing import Any

from . import vault, zfs
from .admin import LIMITS
from .contract import DEFAULT_CONFIG, VAULT_DEFAULT
from .settings import Settings

LOCAL_DEFAULT = {"dirs": DEFAULT_CONFIG["dirs"], "keep": DEFAULT_CONFIG["keep"]}
ROOT_LABELS = {"data": "数据", "home": "家目录", "root": "root 家目录", "srv": "服务", "etc": "系统配置"}


def now_ts(s: Settings) -> float:
    return s.now if s.now is not None else time.time()


def _vault_config(raw: Any) -> dict[str, Any]:
    """vault 段逐项容错：缺失或类型不对的项用默认值。"""
    out = copy.deepcopy(VAULT_DEFAULT)
    if not isinstance(raw, dict):
        return out
    for key in ("dirs", "exclude"):
        v = raw.get(key)
        if isinstance(v, list) and all(isinstance(x, str) for x in v):
            out[key] = list(v)
    de = raw.get("dir_excludes")
    if isinstance(de, dict):
        out["dir_excludes"] = {k: list(v) for k, v in de.items()
                               if isinstance(k, str) and isinstance(v, list) and all(isinstance(x, str) for x in v)}
    if isinstance(raw.get("root"), str) and raw["root"].startswith("/"):
        out["root"] = raw["root"]
    for key in ("keep_env", "respect_gitignore"):
        if isinstance(raw.get(key), bool):
            out[key] = raw[key]
    for key in ("every_minutes", "keep_all_days", "keep_daily_days"):
        v = raw.get(key)
        if isinstance(v, int) and not isinstance(v, bool):
            out[key] = v
    return out


def load_config(s: Settings) -> dict[str, Any]:
    """与 zfs-autosnap 相同的校验；文件不存在时用默认值，损坏时报告错误并按默认值显示。"""
    base = {"path": s.config_path, "using_default": True, "error": None,
            **copy.deepcopy(LOCAL_DEFAULT), "vault": copy.deepcopy(VAULT_DEFAULT)}
    if not os.path.exists(s.config_path):
        return base
    try:
        with open(s.config_path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        return {**base, "error": f"配置文件无法读取：{exc}"}
    dirs = raw.get("dirs") if isinstance(raw, dict) else None
    keep_raw = raw.get("keep") if isinstance(raw, dict) else None
    if not isinstance(dirs, list) or not dirs or not all(isinstance(d, str) and d for d in dirs) or not isinstance(keep_raw, dict):
        return {**base, "error": "配置文件格式不正确，自动快照会因此失败"}
    keep = {}
    for k in zfs.LABELS:
        v = keep_raw.get(k, DEFAULT_CONFIG["keep"][k])
        if isinstance(v, bool) or not isinstance(v, int) or v < 1:
            return {**base, "error": f"配置文件中 keep.{k} 不是正整数"}
        keep[k] = v
    return {"path": s.config_path, "using_default": False, "error": None, "dirs": list(dirs), "keep": keep,
            "vault": _vault_config(raw.get("vault"))}


def load_runs(s: Settings) -> dict[str, Any]:
    """读取 zfs-autosnap 写的 status.json；不存在时返回 None，由快照推算。"""
    if not os.path.exists(s.status_path):
        return {"source": "zfs", "runs": None, "error": None}
    try:
        with open(s.status_path, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("根节点不是对象")
    except (OSError, ValueError) as exc:
        return {"source": "zfs", "runs": None, "error": f"运行记录无法读取：{exc}"}
    runs = {}
    for label in zfs.LABELS:
        r = data.get(label)
        if isinstance(r, dict):
            errs = [str(e) for e in r.get("errors", []) if e] if isinstance(r.get("errors"), list) else []
            runs[label] = {"last_run": vault.ts(r.get("last_run")), "ok": bool(r.get("ok")), "errors": errs[:5]}
    return {"source": "status.json", "runs": runs, "error": None}


def guard_layer(s: Settings) -> dict[str, Any]:
    def contains(path: str, needle: str) -> bool:
        try:
            with open(path, encoding="utf-8") as fh:
                return needle in fh.read()
        except OSError:
            return False

    items = [
        {"key": "claude", "label": "Claude", "path": s.claude_guard, "ok": contains(s.claude_guard, "backup_guard")},
        {"key": "codex", "label": "Codex", "path": s.codex_rules, "ok": os.path.isfile(s.codex_rules)},
        {"key": "agy", "label": "AGY", "path": s.gemini_hooks, "ok": contains(s.gemini_hooks, "backup_guard")},
    ]
    n = sum(i["ok"] for i in items)
    state = "on" if n == len(items) else "off" if n == 0 else "partial"
    missing = [i["label"] for i in items if not i["ok"]]
    return {
        "key": "guard", "name": "AI 命令拦截", "how": "拦截 AI 发出的删除文件、销毁快照等危险命令",
        "state": state, "items": items, "reason": "" if not missing else f"未安装：{'、'.join(missing)}",
    }


def hold_layer(s: Settings, active: list[str], snaps: dict[str, list[zfs.Snapshot]]) -> dict[str, Any]:
    """各数据集每个类别最新的 auto 快照都带 autosnap 锁才算启用。"""
    base = {"key": "hold", "name": "本机快照锁定", "how": "ZFS hold，没有管理员密码无法删除快照"}
    latest: list[zfs.Snapshot] = []
    for ds in active:
        for label in zfs.LABELS:
            of_label = [x for x in snaps.get(ds, []) if x.label == label]
            if of_label:
                latest.append(of_label[-1])
    if not latest:
        return {**base, "state": "off", "reason": "还没有自动快照", "missing": []}
    try:
        held, failed = zfs.holds(s, [x.full for x in latest])
    except zfs.CmdError as exc:
        return {**base, "state": "error", "reason": str(exc), "missing": []}
    missing = [x.full for x in latest if zfs.HOLD_TAG not in held.get(x.full, set())]
    if failed:
        return {**base, "state": "error", "reason": f"{len(failed)} 个快照的锁无法查询", "missing": missing}
    state = "on" if not missing else "off" if len(missing) == len(latest) else "partial"
    reason = "" if state == "on" else f"{len(missing)} 个最新快照没有锁"
    return {**base, "state": state, "reason": reason, "missing": missing}


def _root_label(mp: str) -> str:
    if mp == "/":
        return "系统"
    name = os.path.basename(mp)
    return ROOT_LABELS.get(name, name)


def _rel(mp: str, path: str) -> str:
    if mp == "/":
        return path.strip("/")
    return path[len(mp):].strip("/") if path.startswith(mp) else ""


def _also_covered(mp: str, configured: list[str], fss: list[zfs.Filesystem]) -> dict[str, Any]:
    """同一数据集里会被一并备份的其他目录（举例）与被排除的子数据集。"""
    examples: list[str] = []
    try:
        names = sorted(os.listdir(mp))
    except OSError:
        names = []
    child_mps = {fs.mountpoint for fs in fss if fs.mounted and fs.mountpoint != mp and (mp == "/" or fs.mountpoint.startswith(mp + "/"))}
    for name in names:
        full = os.path.join(mp, name)
        if name.startswith(".") or full in child_mps or not os.path.isdir(full) or os.path.islink(full):
            continue
        if any(c == full or c.startswith(full + "/") or full.startswith(c + "/") for c in configured):
            continue
        examples.append(full)
    excluded = sorted(m for m in child_mps if os.path.dirname(m) == mp)
    return {"examples": examples[:5], "more": max(0, len(examples) - 5), "excluded": excluded[:6]}


def build_status(s: Settings) -> dict[str, Any]:
    now = now_ts(s)
    errors: list[str] = []
    cfg = load_config(s)
    runs = load_runs(s)
    try:
        fss = zfs.filesystems(s)
    except zfs.CmdError as exc:
        fss, errors = [], errors + [str(exc)]
    try:
        snaps = zfs.snapshots(s)
    except zfs.CmdError as exc:
        snaps, errors = {}, errors + [str(exc)]
    by_name = {fs.name: fs for fs in fss}

    # 备份目录 → 数据集
    dirs = []
    active: list[str] = []
    for path in cfg["dirs"]:
        fs, err = zfs.resolve_dir(path, fss)
        dirs.append({"path": path, "dataset": fs.name if fs else None, "mountpoint": fs.mountpoint if fs else None, "error": err})
        if fs and fs.name not in active:
            active.append(fs.name)
    for d in dirs:
        ds_snaps = snaps.get(d["dataset"], []) if d["dataset"] else []
        auto = [x for x in ds_snaps if x.label != "manual"]
        manual = [x for x in ds_snaps if x.label == "manual"]
        d["latest"] = auto[-1].as_dict() if auto else None
        d["latest_manual"] = manual[-1].as_dict() if manual else None
        d["peers"] = [o["path"] for o in dirs if o is not d and o["dataset"] and o["dataset"] == d["dataset"]]

    # 浏览根目录：由配置推出的数据集挂载点
    roots = []
    for ds in active:
        fs = by_name[ds]
        configured = [d["path"] for d in dirs if d["dataset"] == ds]
        rels = sorted(_rel(fs.mountpoint, os.path.realpath(p)) for p in configured)
        start = rels[0] if len(rels) == 1 else ""
        counts = {k: 0 for k in (*zfs.LABELS, "manual")}
        for x in snaps.get(ds, []):
            counts[x.label] += 1
        roots.append({
            "dataset": ds, "mountpoint": fs.mountpoint, "label": _root_label(fs.mountpoint), "start_rel": start,
            "snap_used": fs.snap_used, "counts": counts, "dirs": configured,
            "also": _also_covered(fs.mountpoint, [os.path.realpath(p) for p in configured], fss),
            "snapshots": [x.as_dict() for x in snaps.get(ds, [])],
        })

    # 备份是否正常：只看最新 15 分钟快照的时间
    entries = []
    for ds in active:
        freq = [x for x in snaps.get(ds, []) if x.label == "frequent"]
        entries.append({"dataset": ds, "latest": freq[-1].as_dict() if freq else None, "age": now - freq[-1].creation if freq else None})
    missing = [e for e in entries if e["age"] is None]
    worst = missing[0] if missing else max(entries, key=lambda e: e["age"]) if entries else None
    ok = bool(worst and worst["age"] is not None and worst["age"] <= s.stale_seconds)
    if not active:
        reason = "没有可备份的目录：配置里的目录都不在 ZFS 上" if not errors else "无法读取 ZFS 信息"
    elif worst and worst["latest"] is None:
        reason = f"{worst['dataset']} 还没有 15 分钟快照"
    elif not ok:
        reason = f"{worst['dataset']} 超过 20 分钟没有新快照"
    else:
        reason = ""

    pool_names = sorted({ds.split("/", 1)[0] for ds in active})
    try:
        pool_info = zfs.pools(s, pool_names)
    except zfs.CmdError as exc:
        pool_info, errors = [], errors + [str(exc)]
    timers = zfs.timers(s)

    protection = [hold_layer(s, active, snaps), guard_layer(s), vault.layer(s, now, cfg["vault"])]
    return {
        "now": int(now),
        "status": {"ok": ok, "reason": reason, "worst": worst, "stale_seconds": s.stale_seconds},
        "runs": runs,
        "timers": timers,
        "pools": pool_info,
        "config": cfg,
        "dirs": dirs,
        "roots": roots,
        "protection": protection,
        "restore_root": s.restore_root,
        "limits": LIMITS,
        "errors": errors,
    }
