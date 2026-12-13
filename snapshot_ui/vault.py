"""读取保险库报告 vault.json（第九轮报告契约，schema_version 2），以及「立即备份」请求。

报告由宿主机给出结论、经容器发回本机，zfs-vault-agent 校验后写入。宿主机只在真正尝试过同步的轮次发报告，
status 只有 backed_up / partial / failed；ok 当且仅当 status == backed_up。
字段：schema_version、source、run_id、host_time、status、ok、triggered_by_nonce、last_success、last_snapshot、
unreachable_since_last_report{count, first, last}、snapshots[{name, creation, complete}]、
anomalies[{dir, reason, last_snapshot_before, recoverable_until}]、errors[]、effective_config{...}、truncated、truncated_fields[]。

版本、status、ok、last_success 不符合契约，或 backed_up 违反一致性规则（必有完整快照，last_success 等于最新完整快照的时间）时，
整份报告按“无法使用”处理；其余字段缺失或类型不对时降为“未知”，不报错。时间只接受带时区的完整 ISO 时间（与 zfs-vault-agent 相同）。
「上次成功」只取 last_success（最新一个 complete 快照的创建时间），不从快照列表推断。

立即备份：以本机用户身份把随机 nonce 原子写入请求目录下的 request 文件；宿主机看到新的 nonce 后安排一轮同步
（限流时最多晚 10 分钟），并在那一轮报告的 triggered_by_nonce 里回填。请求目录由安装步骤创建，不存在即未安装。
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

SCHEMA_VERSION = 2
STATUSES = ("backed_up", "partial", "failed")
MAX_SNAPSHOTS = 200
MAX_ANOMALIES = 20
MAX_ERRORS = 20
MAX_TEXT = 500
REQUEST_FILE = "request"
NONCE_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
SOURCE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
TRUNCATED_FIELDS = ("snapshots", "anomalies", "errors", "payload")  # 契约补充（第十轮）的固定枚举
REQUEST_START_WINDOW = 10 * 60  # 限流时宿主机最多晚 10 分钟才执行请求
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


def _iso(raw: Any) -> datetime.datetime | None:
    """与 zfs-vault-agent 的 parse_iso_utc 相同：只接受带时区的完整 ISO 时间（以 Z 或 ±HH:MM 结尾），
    只有日期、没有时区的一律无效；另外限定在 2000–2100 年之间。"""
    if not isinstance(raw, str) or not raw or len(raw) > 64:
        return None
    text = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        d = datetime.datetime.fromisoformat(text)
        if d.tzinfo is None or d.utcoffset() is None:
            return None
        return d if TS_MIN <= d.timestamp() <= TS_MAX else None
    except (ValueError, OverflowError, OSError):
        return None


def ts(raw: Any) -> int | None:
    """时间 → Unix 秒。字符串按 _iso() 的规则；数字视为 Unix 秒（本机配置、运行记录会用到）。
    非有限值、无法解析或不在 2000–2100 年之间时为 None。"""
    if isinstance(raw, str):
        d = _iso(raw)
        return None if d is None else int(d.timestamp())
    v = _finite(raw)
    return int(v) if v is not None and TS_MIN <= v <= TS_MAX else None


def _rts(raw: Any) -> int | None:
    """报告里的时间：契约规定为 ISO 字符串，数字一律无效。"""
    return ts(raw) if isinstance(raw, str) else None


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


def _size(raw: Any) -> int | None:
    return _int(raw, 0)


def _str(raw: Any, limit: int = MAX_TEXT) -> str | None:
    return raw[:limit] if isinstance(raw, str) and raw else None


def _errors(raw: Any) -> list[str]:
    """errors 是字符串列表（宿主机已脱敏）；其他类型的条目丢弃，每条最多 MAX_TEXT 个字符。"""
    if not isinstance(raw, list):
        return []
    return [x[:MAX_TEXT] for x in raw if isinstance(x, str) and x][:MAX_ERRORS]


def _snap_entries(raw: Any) -> tuple[list[tuple[datetime.datetime, str, bool]], int]:
    """快照条目的有效性规则，与 zfs-vault-agent 相同：name 为 1–128 个字符的字符串，creation 为带时区的完整 ISO 时间，
    complete 为布尔值。不满足的条目既不展示，也不参与成功判定。返回 (有效条目，从新到旧; 无效条目数)。"""
    items = raw if isinstance(raw, list) else []
    good = []
    for v in items:
        if not isinstance(v, dict):
            continue
        name, when, done = v.get("name"), _iso(v.get("creation")), v.get("complete")
        if isinstance(name, str) and 0 < len(name) <= 128 and when is not None and isinstance(done, bool):
            good.append((when, name, done))
    good.sort(reverse=True)
    return good, len(items) - len(good)


def _snapshots(raw: Any) -> list[dict]:
    """[{name, time, complete}]，从新到旧，最多 MAX_SNAPSHOTS 条；与 invalid() 的成功判定用同一组有效条目。"""
    good, _ = _snap_entries(raw)
    return [{"name": n, "time": int(w.timestamp()), "complete": c} for w, n, c in good[:MAX_SNAPSHOTS]]


def _anomalies(raw: Any) -> list[dict]:
    """检测到大规模删除：宿主机本轮不覆盖上一版本；last_snapshot_before 时的快照可找回到 recoverable_until。"""
    out = []
    for v in raw if isinstance(raw, list) else []:
        if not isinstance(v, dict):
            continue
        out.append({
            "dir": _str(v.get("dir")),
            "reason": _str(v.get("reason")) or "",
            "last_snapshot_before": _rts(v.get("last_snapshot_before")),
            "recoverable_until": _rts(v.get("recoverable_until")),
        })
    return out[:MAX_ANOMALIES]


def _offline(raw: Any) -> dict:
    """unreachable_since_last_report：上一份报告之后电脑连不上的轮次。"""
    raw = raw if isinstance(raw, dict) else {}
    count = _int(raw.get("count"), 0, 10 ** 9) or 0
    return {"count": count, "first": _rts(raw.get("first")) if count else None, "last": _rts(raw.get("last")) if count else None}


def _settings(raw: Any) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    dirs = raw.get("dirs")
    return {
        "every_minutes": _int(raw.get("every_minutes"), 1, 10 ** 6),
        "keep_all_days": _int(raw.get("keep_all_days"), 0, 10 ** 6),
        "keep_daily_days": _int(raw.get("keep_daily_days"), 0, 10 ** 6),
        "keep_all_days_floor": _int(raw.get("keep_all_days_floor"), 0, 10 ** 6),
        "keep_daily_days_floor": _int(raw.get("keep_daily_days_floor"), 0, 10 ** 6),
        "dirs": [x for x in dirs if isinstance(x, str) and x.startswith("/")][:200] if isinstance(dirs, list) else [],
        "using_fallback_config": raw.get("using_fallback_config") is True,
    }


def invalid(rep: dict) -> str | None:
    """契约的硬性要求（与 zfs-vault-agent 的拒收条件一致）；不满足时整份报告不可信。
    只对决定「是否成功」的字段（status、ok、last_success、backed_up 时的快照列表）拒收；其余字段无效时降为未知。"""
    ver = rep.get("schema_version")
    if type(ver) is not int or ver != SCHEMA_VERSION:
        return f"报告格式版本不符（schema_version={json.dumps(ver, ensure_ascii=False)[:20]}，需要 {SCHEMA_VERSION}），PVE 端可能还没升级"
    st = rep.get("status")
    if st not in STATUSES:
        return f"报告的 status 无法识别：{json.dumps(st, ensure_ascii=False)[:40]}"
    if rep.get("ok") is not (st == "backed_up"):
        return "报告的 ok 与 status 不一致"
    last_raw = rep.get("last_success")
    last = _iso(last_raw)
    if last_raw is not None and last is None:
        return f"报告的 last_success 格式无效：{json.dumps(last_raw, ensure_ascii=False)[:40]}（需要带时区的完整 ISO 时间）"
    if st == "backed_up":
        # 一致性规则（契约补充，第十轮；与 code_vault_common / zfs-vault-agent 相同）：backed_up 必有完整快照，
        # last_success 等于其中最新一个的创建时间。用与展示相同的一组有效条目判断，按时间比较，不按字符串比较。
        good, bad = _snap_entries(rep.get("snapshots"))
        done = [w for w, _, c in good if c]
        if bad:
            return f"报告说已备份，但快照列表里有 {bad} 条无效条目，无法确认"
        if last is None or not done:
            return "报告说已备份，但 last_success 缺失，或没有完整快照"
        if last != max(done):
            return "报告说已备份，但 last_success 与最新完整快照的时间不一致"
    return None


def parse(rep: dict) -> dict:
    """解析已通过 invalid() 检查的报告。"""
    snaps = _snapshots(rep.get("snapshots"))
    nonce, source = rep.get("triggered_by_nonce"), rep.get("source")
    fields = rep.get("truncated_fields")
    return {
        "status": rep["status"],
        "ok": rep["status"] == "backed_up",
        "source": source if isinstance(source, str) and SOURCE_RE.fullmatch(source) else None,
        "run_id": _str(rep.get("run_id"), 64),
        "host_time": _rts(rep.get("host_time")),
        "triggered_by_nonce": nonce if isinstance(nonce, str) and NONCE_RE.fullmatch(nonce) else None,
        "last_success": _rts(rep.get("last_success")),
        "last_snapshot": _rts(rep.get("last_snapshot")),
        "unreachable_since_last_report": _offline(rep.get("unreachable_since_last_report")),
        "snapshots": snaps,
        "snapshot_count": len(snaps),
        "complete_count": sum(1 for x in snaps if x["complete"] is True),
        "anomalies": _anomalies(rep.get("anomalies")),
        "errors": _errors(rep.get("errors")),
        "settings": _settings(rep.get("effective_config")),
        "truncated": rep.get("truncated") is True,
        # 只认契约枚举；不认识的值忽略
        "truncated_fields": [x for x in TRUNCATED_FIELDS if isinstance(fields, list) and x in fields],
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
    why = invalid(raw)
    if why:
        return None, f"保险库报告无法使用：{why}"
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
    """state: not_installed 请求目录不存在 / idle / requested 已请求未满 10 分钟 / late 超过 10 分钟仍没有按它同步 /
    done 按这次请求同步且 status 为 backed_up、没有异常（保留 30 分钟）/ failed 按这次请求同步但 partial、failed 或有异常。
    是否按这次请求同步，只看报告的 triggered_by_nonce。"""
    if not _request_dir_ok(s.vault_request_dir):
        return {"state": "not_installed"}
    req = _read_request(s)
    if req is None:
        return {"state": "idle"}
    nonce, at = req
    out: dict[str, Any] = {"requested_at": int(at)}
    if rep and rep["triggered_by_nonce"] == nonce:
        fin = rep["host_time"] or at
        if now - fin > REQUEST_DONE_SHOW:
            return {"state": "idle"}
        ok = rep["status"] == "backed_up" and not rep["anomalies"]
        return {**out, "state": "done" if ok else "failed", "finished_at": fin, "status": rep["status"]}
    # 宿主机最迟 10 分钟内会执行请求；在那之后才生成的报告却没带这个 nonce，说明请求早已处理过、报告又被之后的定时轮次覆盖
    if rep and rep["host_time"] and rep["host_time"] > at + REQUEST_START_WINDOW + CLOCK_MARGIN:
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
def max_age(every_minutes: int) -> int:
    """契约：last_success 距现在不超过 every_minutes × 3 + 15 分钟。"""
    return (every_minutes * 3 + 15) * 60


def _limit_text(sec: int) -> str:
    return f"{sec // 60} 分钟" if sec % 3600 else dur(sec)


def layer(s: Settings, now: float, cfg_vault: dict) -> dict[str, Any]:
    """verdict：ok 正常（backed_up 且 last_success 未超时）/ partial 部分 / failed 失败 /
    stale 超时未备份（last_success 不为空且已过旧）。同时满足时按 failed、stale、partial 的顺序取最严重的，原因全部列出。
    last_success 为空时不算超时（契约补充，第十轮）：partial 显示「部分」并说明「还没有完整的备份」；
    backed_up 不会走到这里（read_report 已拒收）。state 供防删保护汇总：ok → on，partial → partial，failed / stale → error。"""
    base = {"key": "vault", "name": "异地备份", "how": "PVE 定时同步代码目录并拍快照加锁，本机无法删除那边的历史"}
    rep, err = read_report(s)
    req = request_state(s, now, rep)
    if err:
        return {**base, "state": "error", "verdict": None, "reason": err, "report": None, "now": req}
    if rep is None:
        return {**base, "state": "off", "verdict": None, "reason": "还没有保险库报告，PVE 端尚未运行", "report": None, "now": req}
    every = rep["settings"]["every_minutes"] or _int(cfg_vault.get("every_minutes"), 1, 10 ** 6) or 20
    limit = max_age(every)
    last = rep["last_success"]
    stale = last is not None and now - last > limit
    first_err = rep["errors"][0] if rep["errors"] else None
    run = {"failed": f"最近一次备份失败：{first_err or '原因未知'}",
           "partial": f"最近一次备份部分完成：{first_err or '有目录没有同步成功'}"}.get(rep["status"])
    late = "还没有完整的备份" if last is None else f"上次成功在 {dur(now - last)}前，超过 {_limit_text(limit)}" if stale else None
    verdict = "failed" if rep["status"] == "failed" else "stale" if stale else "partial" if rep["status"] == "partial" else "ok"
    # 关键的原因放在最前面（超时、或还没有完整备份）：界面上原因过长时会截断
    reasons = [late, run] if stale or last is None else [run, late]
    state = {"ok": "on", "partial": "partial"}.get(verdict, "error")
    return {**base, "state": state, "verdict": verdict, "reason": "；".join(x for x in reasons if x), "report": rep, "max_age": limit, "now": req}
