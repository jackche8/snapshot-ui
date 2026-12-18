"""每台电脑的轮次记录：宿主机每跑完一轮（同步过、部分、失败、保险库为空）写进 status/<名字>.json 的 report。
只有这个页面读它；格式和校验只有 code_vault_common.validate_vault_report 一份（REPORT_SCHEMA_VERSION）。

这里是三件事：
  - read()   取出并校验一份记录，转成页面用的格式（parse）；版本不对、内容不对时给出中文原因，不猜它的意思
  - judge()  由一份记录得出总览上的状态和原因
  - 时间的小工具（ts、dur）

连不上电脑、或者还没到时间的轮次不写记录；连不上看 status 的 last_round（service 判断离线），不看这里。
"""

from __future__ import annotations

from typing import Any

from .common import cvc

CLOCK_SKEW = 300  # 记录里的时间比现在晚超过这么多秒，按时钟异常处理
LONG_AGO = 366 * 86400  # 超过一年不再给出天数：时钟出错时算出的「36524 天」没有意义
NO_RECORD_TEXT = "还没有备份记录：PVE 还没有和这台电脑完成过一轮"
FALLBACK_TEXT = "这一轮没读到电脑上的有效设置，按上次读到的设置备份"


def ts(raw: Any) -> int | None:
    """ISO 时间（带时区，规则同 common.parse_iso_utc）→ Unix 秒；不是这种时间时为 None。"""
    d = cvc.parse_iso_utc(raw)
    return None if d is None else int(d.timestamp())


def zh(text: Any) -> str:
    """宿主机和校验器给出的英文原因 → 中文（common.reason_zh）。"""
    return cvc.reason_zh(text)


def dur(sec: float) -> str:
    sec = int(sec)
    if sec < 3600:
        return f"{max(1, sec // 60)} 分钟"
    if sec < 86400 * 2:
        return f"{sec // 3600} 小时"
    if sec <= LONG_AGO:
        return f"{sec // 86400} 天"
    return "一年以上"


def parse(rep: dict[str, Any]) -> dict[str, Any]:
    """已通过 validate_vault_report 的记录 → 页面格式，不再判断字段是否有效。
    时间点保持记录里的顺序（宿主机按 createtxg 从新到旧排好；PVE 的墙钟可能被调过，按时间重排会排错）。"""
    eff = rep["effective_config"]
    return {
        "status": rep["status"],
        "run_id": rep["run_id"],
        "host_time": ts(rep["host_time"]),
        "last_success": ts(rep["last_success"]),
        "last_snapshot": ts(rep["last_snapshot"]),
        "snapshots": [{"name": s["name"], "time": ts(s["creation"]), "complete": s["complete"]} for s in rep["snapshots"]],
        "errors": [zh(e) for e in rep["errors"]],
        "error_code": cvc.extract_report_sync_error(rep["errors"]),
        "every_minutes": eff["every_minutes"],
        "dirs": list(eff["dirs"]),
        "using_fallback_config": eff["using_fallback_config"],
    }


def read(raw: Any, source: str) -> tuple[dict[str, Any] | None, str | None]:
    """status 里的 report → (解析后的记录, None)；还没有记录时 (None, None)；用不了时 (None, 中文原因)。"""
    if raw is None:
        return None, None
    _, why = cvc.validate_vault_report(raw, expected_source=source)
    return (None, f"备份记录无法读取：{zh(why)}") if why else (parse(raw), None)


def max_age(every_minutes: int) -> int:
    """上次成功距现在超过这么多秒算超时：间隔的 3 倍再加 15 分钟。"""
    return (every_minutes * 3 + 15) * 60


def _limit_text(sec: int) -> str:
    return f"{sec // 60} 分钟" if sec % 3600 else dur(sec)


def _clock_ahead(rep: dict[str, Any], now: float) -> str | None:
    newest = max(t for t in (rep["host_time"], rep["last_success"], rep["last_snapshot"]) if t is not None)
    ahead = newest - now
    return f"最近一轮的记录时间比现在晚 {dur(ahead)}，PVE 的时钟可能被往回调过，备份可能已停止" if ahead > CLOCK_SKEW else None


def judge(rep: dict[str, Any] | None, err: str | None, now: float, *, every_default: int | None = None) -> tuple[str, str]:
    """由一份已解析的记录得出 (状态, 原因)。状态是总览的 ok / partial / failed / stale / waiting。

    - 记录用不了：failed，原因就是为什么用不了。还没有记录：waiting。
    - 时钟异常（记录里的时间晚于现在超过 CLOCK_SKEW）算 failed：记录来自「未来」时永远不会超时。
    - 超时：上次成功距现在超过 max_age(间隔)。间隔取这一轮的，没有时取 every_default（上一轮生效的）；
      两者都不知道时不判断超时。还没有成功过（last_success 为空）不算超时，原因里说「还没有完整的备份」。
    - 记录是「保险库为空」，但页面上已经勾选了内容（service 只在这时调用）：等下一轮，等太久算超时。
    同时满足几条时按 时钟、失败、超时、部分 的顺序取最严重的；关键原因放在最前面（页面上过长时会截断）。"""
    if err:
        return "failed", err
    if rep is None:
        return "waiting", NO_RECORD_TEXT
    every = rep["every_minutes"] or every_default
    limit = max_age(every) if every else None
    clock = _clock_ahead(rep, now)
    if rep["status"] == "empty":
        if clock:
            return "failed", clock
        if limit is not None and now - rep["host_time"] > limit:
            return "stale", f"已勾选内容，但 PVE 超过 {_limit_text(limit)}没有同步"
        return "waiting", "已勾选内容，等待 PVE 下一轮同步"
    last = rep["last_success"]
    stale = last is not None and limit is not None and now - last > limit
    first_err = rep["errors"][0] if rep["errors"] else None
    run = {"failed": f"最近一次备份失败：{first_err or '原因未知'}",
           "partial": f"最近一次备份部分完成：{first_err or '有目录没有同步成功'}"}.get(rep["status"])
    late = ("还没有完整的备份" if last is None
            else f"上次成功在 {dur(now - last)}前，超过 {_limit_text(limit)}" if stale and limit is not None else None)
    state = ("failed" if clock or rep["status"] == "failed" else "stale" if stale
             else "partial" if rep["status"] == "partial" else "ok")
    fallback = FALLBACK_TEXT if rep["using_fallback_config"] else None
    reasons = [clock, *([late, run] if stale or last is None else [run, late]), fallback]
    return state, "；".join(x for x in reasons if x)
