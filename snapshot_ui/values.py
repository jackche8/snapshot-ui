"""本机配置和运行记录里的值：JSON 常量、时间戳、时长和时钟偏差的说法。只做转换，不读文件。"""

from __future__ import annotations

import datetime
import math
from typing import Any

CLOCK_SKEW = 300  # 允许的时钟偏差（秒）：时间比本机晚超过这么多即判为时钟异常
TS_MIN = 946684800  # 2000-01-01：更早的时间视为无效
TS_MAX = 4102444800  # 2100-01-01：更晚的时间视为无效
LONG_AGO = 366 * 86400  # 超过一年不再给出天数：时钟出错时算出的「36524 天」没有意义


def no_constant(name: str) -> None:
    """json.load 的 parse_constant：本机配置、运行记录里的 NaN / Infinity 一律当作缺失。"""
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
    """时间 → Unix 秒：字符串须是带时区的完整 ISO 时间，数字视为 Unix 秒；无效或不在 2000–2100 年之间时为 None。"""
    if isinstance(raw, str):
        if not raw or len(raw) > 64:
            return None
        try:
            d = datetime.datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
            v: float | None = d.timestamp() if d.tzinfo is not None and d.utcoffset() is not None else None
        except (ValueError, OverflowError, OSError):
            return None
    else:
        v = _finite(raw)
    return int(v) if v is not None and TS_MIN <= v <= TS_MAX else None


def dur(sec: float) -> str:
    sec = int(sec)
    if sec < 3600:
        return f"{max(1, sec // 60)} 分钟"
    if sec < 86400 * 2:
        return f"{sec // 3600} 小时"
    if sec <= LONG_AGO:
        return f"{sec // 86400} 天"
    return "一年以上"


def clock_ahead(what: str, ahead: float, cause: str) -> str | None:
    """时钟异常：ahead 秒超过 CLOCK_SKEW 时返回「{what}比本机晚 X，{cause}」，否则 None。"""
    return f"{what}比本机晚 {dur(ahead)}，{cause}" if ahead > CLOCK_SKEW else None
