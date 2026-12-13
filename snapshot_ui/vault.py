"""读取 PVE 汇报的保险库报告 vault.json（格式见 system/code-vault-sync 的 build_report），以及「立即备份」请求。

报告字段：ok、started_at、finished_at、dataset、dataset_used、dataset_quota、pool、pool_percent、
thinpool_data_percent、thinpool_metadata_percent、dirs{目录: {files, bytes_transferred, rsync_rc, ...}}、
snapshots[{name, createtxg, guid, pve_time, pve_time_iso}]、
anomalies[{dir, reason, last_snapshot_before, recoverable_until}]、stale_subtrees[]、triggered_by_nonce、
unreachable{since, count, last_attempt}、host{last_run, errors, ...}、
effective_config{every_minutes, keep_all_days, keep_daily_days, keep_all_days_floor, keep_daily_days_floor, dir_excludes, ...}、
warnings、errors。全部容错：缺字段、类型不对都按“未知”处理，不报错。

立即备份：以本机用户身份把随机 nonce 原子写入请求目录下的 request 文件；PVE 下次（每 5 分钟）取配置时
看到新的 nonce 就立即拉取，并在报告的 triggered_by_nonce 里回填。请求目录由安装步骤创建，不存在即未安装。
"""

from __future__ import annotations

import datetime
import json
import math
import os
import re
import secrets
import stat
import tempfile
from typing import Any

from .settings import Settings

MAX_SNAPSHOTS = 200
MAX_ANOMALIES = 20
REQUEST_FILE = "request"
NONCE_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
REQUEST_START_WINDOW = 5 * 60  # PVE 每 5 分钟检查一次请求
REQUEST_DONE_SHOW = 30 * 60  # 完成后保留提示的时长
CLOCK_MARGIN = 60  # PVE 与本机时钟的容差


TS_MIN = 946684800  # 2000-01-01：更早的时间视为无效
TS_MAX = 4102444800  # 2100-01-01：更晚的时间视为无效
INT_MAX = 2 ** 62


def no_constant(name: str) -> None:
    """json.load 的 parse_constant：文件里的 NaN / Infinity 一律当作缺失。"""
    return None


def _finite(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    try:
        v = float(raw)
    except OverflowError:
        return None
    return v if math.isfinite(v) else None


def ts(raw: Any) -> int | None:
    """ISO 时间字符串或 Unix 秒 → Unix 秒；非有限值、无法解析或不在 2000–2100 年之间时为 None。"""
    if isinstance(raw, str) and raw:
        try:
            d = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if d.tzinfo is None:
                d = d.replace(tzinfo=datetime.timezone.utc)
            v: float | None = d.timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    else:
        v = _finite(raw)
    if v is None or not TS_MIN <= v <= TS_MAX:
        return None
    return int(v)


def _first(d: Any, *keys: str) -> Any:
    if not isinstance(d, dict):
        return None
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


def _int(raw: Any, lo: int = -INT_MAX, hi: int = INT_MAX) -> int | None:
    """整数或整数字符串（可带 %）；非有限值、超出 [lo, hi] 时为 None。"""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        try:
            raw = int(raw.strip().rstrip("%"))
        except ValueError:
            return None
    if isinstance(raw, float):
        v = _finite(raw)
        if v is None or not -INT_MAX <= v <= INT_MAX:
            return None
        raw = int(v)
    if not isinstance(raw, int) or not lo <= raw <= hi:
        return None
    return raw


def _pct(raw: Any) -> int | None:
    return _int(raw, 0, 100)


def _size(raw: Any) -> int | None:
    return _int(raw, 0)


def _str(raw: Any) -> str | None:
    return raw if isinstance(raw, str) and raw else None


def _strs(raw: Any) -> list[str]:
    if isinstance(raw, list):
        out = []
        for x in raw:
            if isinstance(x, str):
                out.append(x)
            elif isinstance(x, dict):
                out.append(str(_first(x, "message", "msg", "text", "path", "name") or json.dumps(x, ensure_ascii=False)))
            elif x is not None:
                out.append(str(x))
        return out
    if isinstance(raw, str) and raw:
        return [raw]
    return []


def _dir_results(raw: Any) -> list[dict]:
    rows: list[tuple[str | None, Any]] = []
    if isinstance(raw, dict):
        rows = [(k, v) for k, v in raw.items()]
    elif isinstance(raw, list):
        rows = [(None, v) for v in raw]
    out = []
    for key, v in rows:
        if not isinstance(v, dict):
            continue
        path = _first(v, "path", "dir", "source", "name") or key
        rc = _int(_first(v, "rsync_rc", "rc", "exit_code", "returncode"), -255, 255)
        ok = _first(v, "ok")
        out.append({
            "path": str(path) if path else "（未命名目录）",
            "files": _size(_first(v, "files", "file_count", "num_files", "files_total")),
            "bytes": _size(_first(v, "bytes_transferred", "bytes", "transferred_bytes")),
            "rc": rc,
            # 0 成功；24 源文件在拉取中消失（无害）；25 达到删除上限，已暂停镜像删除（警告，不算失败）
            "ok": bool(ok) if isinstance(ok, bool) else (rc in (0, 24, 25) if rc is not None else None),
            "warn": rc == 25,
        })
    return out


def _snapshots(raw: Any) -> list[dict]:
    out = []
    for v in raw if isinstance(raw, list) else []:
        if isinstance(v, str):
            out.append({"name": v, "time": None, "guid": None, "dirs": []})
        elif isinstance(v, dict):
            name = _first(v, "name", "snapshot")
            if not name:
                continue
            guid = _first(v, "guid")
            out.append({
                "name": str(name),
                "time": ts(_first(v, "pve_time", "pve_time_iso", "time", "creation")),
                "guid": str(guid) if isinstance(guid, (str, int)) and not isinstance(guid, bool) else None,
                "dirs": _dir_results(_first(v, "dirs", "results")),
            })
    out.sort(key=lambda x: (x["time"] or 0, x["name"]), reverse=True)
    return out[:MAX_SNAPSHOTS]


def _num(raw: Any) -> float | None:
    """百分比（可带小数）：只接受 0–100 的有限值。"""
    if isinstance(raw, str):
        try:
            raw = float(raw.strip().rstrip("%"))
        except ValueError:
            return None
    v = _finite(raw)
    return round(v, 1) if v is not None and 0 <= v <= 100 else None


def _anomalies(raw: Any) -> list[dict]:
    """检测到大规模删除：PVE 本轮不覆盖上一版本，last_snapshot_before 之前的版本可找回到 recoverable_until。"""
    out = []
    for v in raw if isinstance(raw, list) else []:
        if isinstance(v, str) and v:
            v = {"reason": v}
        if not isinstance(v, dict):
            continue
        out.append({
            "dir": _str(v.get("dir")),
            "reason": _str(v.get("reason")) or "",
            "last_snapshot_before": _str(v.get("last_snapshot_before")),
            "recoverable_until": ts(v.get("recoverable_until")),
        })
    return out[:MAX_ANOMALIES]


def _unreachable(raw: Any) -> dict | None:
    if not isinstance(raw, dict):
        return None
    count = _int(raw.get("count"), 0, 10 ** 9)
    if not count:
        return None
    return {"since": ts(raw.get("since")), "count": count, "last_attempt": ts(raw.get("last_attempt"))}


def _host(raw: Any) -> dict | None:
    if not isinstance(raw, dict):
        return None
    ok = raw.get("ok")
    return {"last_run": ts(raw.get("last_run")), "ok": ok if isinstance(ok, bool) else None, "errors": _strs(raw.get("errors"))[:5]}


def _dir_excludes(raw: Any) -> dict[str, list[str]]:
    if not isinstance(raw, dict):
        return {}
    return {k: [x for x in v if isinstance(x, str)] for k, v in raw.items() if isinstance(k, str) and isinstance(v, list)}


def parse(rep: dict) -> dict:
    ds = _first(rep, "dataset")
    ds = ds if isinstance(ds, dict) else {}
    pool = _first(rep, "pool")
    pool = pool if isinstance(pool, dict) else {}
    settings = _first(rep, "effective_config", "settings")
    settings = settings if isinstance(settings, dict) else {}
    started = ts(_first(rep, "started_at", "started"))
    finished = ts(_first(rep, "finished_at", "finished", "timestamp"))
    ok = rep.get("ok") is True
    unreachable = _unreachable(rep.get("unreachable"))
    snaps = _snapshots(_first(rep, "snapshots"))
    # 报告里没有单独的“上次成功”：本次成功（且确实拉取了）取结束时间；否则取最新保险库快照的时间（只有拉取成功才会拍快照）
    candidates = [ts(rep.get("last_success")), finished if ok and not unreachable else None, snaps[0]["time"] if snaps else None]
    last_success = max((c for c in candidates if c), default=None)
    stale = _strs(rep.get("stale_subtrees"))
    nonce = rep.get("triggered_by_nonce")
    source = rep.get("source")
    return {
        "ok": ok,
        "source": source if isinstance(source, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", source) else None,
        "started": started,
        "finished": finished,
        "last_success": last_success,
        "dirs": _dir_results(_first(rep, "dirs", "results", "dir_results")),
        "dataset_name": _first(ds, "name") or (rep.get("dataset") if isinstance(rep.get("dataset"), str) else None),
        "mountpoint": _first(ds, "mountpoint") or _first(rep, "mountpoint", "target_root"),
        "used": _size(_first(ds, "used") if ds else _first(rep, "dataset_used", "used")),
        "quota": _size(_first(ds, "quota") if ds else _first(rep, "dataset_quota", "quota")),
        "pool_percent": _pct(_first(pool, "percent", "capacity", "used_percent") if pool else _first(rep, "pool_percent")),
        "thinpool": rep.get("thinpool") if isinstance(rep.get("thinpool"), str) else None,
        "thinpool_data_percent": _num(rep.get("thinpool_data_percent")),
        "thinpool_metadata_percent": _num(rep.get("thinpool_metadata_percent")),
        "snapshots": snaps,
        "snapshot_count": _int(_first(rep, "snapshot_count"), 0, 10 ** 7) or len(snaps),
        "anomalies": _anomalies(rep.get("anomalies")),
        "stale_subtrees": {"count": len(stale), "examples": stale[:5]},
        "triggered_by_nonce": nonce if isinstance(nonce, str) and NONCE_RE.fullmatch(nonce) else None,
        "unreachable": unreachable,
        "host": _host(rep.get("host")),
        "settings": {
            "every_minutes": _int(settings.get("every_minutes"), 1, 10 ** 6),
            "keep_all_days": _int(settings.get("keep_all_days"), 0, 10 ** 6),
            "keep_daily_days": _int(settings.get("keep_daily_days"), 0, 10 ** 6),
            "keep_all_days_floor": _int(settings.get("keep_all_days_floor"), 0, 10 ** 6),
            "keep_daily_days_floor": _int(settings.get("keep_daily_days_floor"), 0, 10 ** 6),
            "keep_env": settings.get("keep_env") if isinstance(settings.get("keep_env"), bool) else None,
            "respect_gitignore": settings.get("respect_gitignore") if isinstance(settings.get("respect_gitignore"), bool) else None,
            "using_fallback_config": settings.get("using_fallback_config") is True,
            "dir_excludes": _dir_excludes(settings.get("dir_excludes")),
        },
        "warnings": _strs(_first(rep, "warnings")),
        "errors": _strs(_first(rep, "errors")),
    }


def dur(sec: float) -> str:
    sec = int(sec)
    if sec < 3600:
        return f"{max(1, sec // 60)} 分钟"
    if sec < 86400 * 2:
        return f"{sec // 3600} 小时"
    return f"{sec // 86400} 天"


def read_report(s: Settings) -> tuple[dict | None, str | None]:
    """返回 (解析后的报告, 读取错误)；文件不存在时两者都为 None。"""
    if not os.path.exists(s.vault_path):
        return None, None
    try:
        with open(s.vault_path, encoding="utf-8") as fh:
            raw = json.load(fh, parse_constant=no_constant)
        if not isinstance(raw, dict):
            raise ValueError("根节点不是对象")
    except (OSError, ValueError) as exc:
        return None, f"保险库报告无法读取：{exc}"
    return parse(raw), None


# ---------- 立即备份 ----------
def _request_dir_ok(path: str) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _read_request(s: Settings) -> tuple[str, float] | None:
    path = os.path.join(s.vault_request_dir, REQUEST_FILE)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        raw = os.read(fd, 65)
    except OSError:
        return None
    finally:
        os.close(fd)
    nonce = raw.decode("utf-8", "replace").strip()
    return (nonce, st.st_mtime) if NONCE_RE.fullmatch(nonce) else None


def request_state(s: Settings, now: float, rep: dict | None) -> dict[str, Any]:
    """state: not_installed 请求目录不存在 / idle / requested 已请求未满 5 分钟 / late 超过 5 分钟仍未拉取 /
    done 已按这次请求拉取成功（保留 30 分钟） / failed 已按这次请求拉取但有错误或异常（保留 30 分钟）。"""
    if not _request_dir_ok(s.vault_request_dir):
        return {"state": "not_installed"}
    req = _read_request(s)
    if req is None:
        return {"state": "idle"}
    nonce, at = req
    out: dict[str, Any] = {"requested_at": int(at)}
    if rep and rep["triggered_by_nonce"] == nonce:
        fin = rep["finished"] or rep["started"] or at
        if now - fin > REQUEST_DONE_SHOW:
            return {"state": "idle"}
        ok = rep["ok"] and not rep["anomalies"]
        return {**out, "state": "done" if ok else "failed", "finished_at": fin}
    # 请求之后 PVE 已经开始过新一轮却没有按它触发：说明这个请求早已处理（之后又被定时运行的报告覆盖）
    if rep and rep["started"] and rep["started"] > at + CLOCK_MARGIN:
        return {"state": "idle"}
    return {**out, "state": "requested" if now - at <= REQUEST_START_WINDOW else "late"}


def request_now(s: Settings, now: float) -> dict[str, Any]:
    """写入新的请求 nonce（原子替换）。已有未处理且未超时的请求时不重复写。"""
    rep, _ = read_report(s)
    cur = request_state(s, now, rep)
    if cur["state"] == "not_installed":
        return {"ok": False, "error": "保险库尚未安装", "now": cur}
    if cur["state"] == "requested":
        return {"ok": True, "now": cur, "repeated": True}
    nonce = f"{int(now)}-{secrets.token_hex(8)}"
    fd, tmp = tempfile.mkstemp(prefix=".request-", dir=s.vault_request_dir)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(nonce + "\n")
            fh.flush()
            os.fchmod(fh.fileno(), 0o644)
            os.utime(fh.fileno(), (now, now))
            os.fsync(fh.fileno())
        os.replace(tmp, os.path.join(s.vault_request_dir, REQUEST_FILE))
    except OSError as exc:
        if os.path.exists(tmp):
            os.unlink(tmp)
        return {"ok": False, "error": f"无法写入请求：{exc}", "now": cur}
    return {"ok": True, "now": request_state(s, now, rep)}


# ---------- 防删保护中的「异地备份」一行 ----------
def layer(s: Settings, now: float, cfg_vault: dict) -> dict[str, Any]:
    base = {"key": "vault", "name": "异地备份", "how": "PVE 定时拉取代码目录并加锁，本机无法删除那边的历史"}
    rep, err = read_report(s)
    req = request_state(s, now, rep)
    if err:
        return {**base, "state": "error", "reason": err, "report": None, "now": req}
    if rep is None:
        return {**base, "state": "off", "reason": "还没有保险库报告，PVE 端尚未运行", "report": None, "now": req}
    every = rep["settings"]["every_minutes"] or _int(cfg_vault.get("every_minutes")) or 20
    limit = max(3 * every * 60, 3600)
    # 「保护是否有效」（state）与「最近一次运行是否成功」（last_run）分开给出
    last_run = "unreachable" if rep["unreachable"] else "ok" if rep["ok"] else "failed"
    out = {**base, "report": rep, "max_age": limit, "now": req, "last_run": last_run}
    # 电脑离线期间 PVE 拉不到，不算故障：以报告本身是否新鲜为准
    ref = rep["finished"] if rep["unreachable"] and rep["finished"] else rep["last_success"]
    if ref is None:
        first = rep["errors"][0] if rep["errors"] else "原因未知"
        return {**out, "state": "error", "reason": f"还没有成功的拉取：{first}"}
    age = now - ref
    if age > limit:
        what = "最近一次报告" if rep["unreachable"] else "最近一次成功"
        return {**out, "state": "error", "reason": f"{what}在 {dur(age)}前，超过 {dur(limit)}"}
    if not rep["ok"] and rep["errors"]:
        return {**out, "state": "on", "reason": f"最近一次运行失败：{rep['errors'][0]}"}
    return {**out, "state": "on", "reason": ""}
