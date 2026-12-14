"""读取保险库报告 vault.json（第九轮报告契约，schema_version 2），以及「立即备份」请求。

报告由宿主机给出结论、经容器发回本机，zfs-vault-agent 校验后写入。宿主机只在真正尝试过同步的轮次发报告，
status 为 backed_up / partial / failed；保险库目录为空时发一份 empty（不同步、不拍快照）。ok 当且仅当 status == backed_up。

报告能不能用，只由 agent 所用的 load_json_no_dup_keys 和 validate_vault_report 决定（契约只有 system/code_vault_common.py 一份），
界面不另写校验规则；本机电脑名取配置里的 vault.source_name，没有设置时整份报告不可用。
校验通过后 parse() 只把字段转成界面要用的格式，不再做判断。「上次成功」只取 last_success。

立即备份：以本机用户身份把随机 nonce 原子写入请求目录下的 request 文件；宿主机看到新的 nonce 后安排一轮同步
（限流时最多晚 10 分钟），并在那一轮报告的 triggered_by_nonce 里回填。请求目录由安装步骤创建，不存在即未安装。
请求文件的读取规则与 agent 的 read_request_nonce 相同。
"""

from __future__ import annotations

import datetime
import ipaddress
import json
import math
import os
import re
import secrets
import stat
import tempfile
import urllib.parse
from typing import Any

from .contract import vault_agent
from .settings import Settings

REQUEST_FILE = "request"
REQUEST_START_WINDOW = 10 * 60  # 限流时宿主机最多晚 10 分钟才执行请求
REQUEST_DONE_SHOW = 30 * 60  # 完成后保留提示的时长
CLOCK_SKEW = 300  # 允许的时钟偏差（秒）：时间比本机晚超过这么多即判为时钟异常。保险库报告、本地快照、请求窗口共用


TS_MIN = 946684800  # 2000-01-01：更早的时间视为无效
TS_MAX = 4102444800  # 2100-01-01：更晚的时间视为无效
INT_MAX = 2 ** 62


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
    """本机配置、运行记录里的时间 → Unix 秒：字符串须是带时区的完整 ISO 时间（规则同 agent 的 parse_iso_utc），
    数字视为 Unix 秒；无效或不在 2000–2100 年之间时为 None。"""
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


def _rts(raw: Any) -> int | None:
    """已通过校验的报告里的时间（ISO 字符串或 null）→ Unix 秒。"""
    d = vault_agent().parse_iso_utc(raw)
    return None if d is None else int(d.timestamp())


def invalid(rep: Any, source: str | None = None) -> str | None:
    """报告不可用的原因（validate_vault_report 原样给出），可用时为 None。
    source 为本机电脑名；读取本机报告时总会传入。不传时只做与来源无关的检查（跨层测试用）。"""
    expected = source if source is not None else (rep.get("source") if isinstance(rep, dict) else None)
    _, why = vault_agent().validate_vault_report(rep, expected_source=expected)
    return why


def zh(text: Any) -> str:
    """校验器、宿主机和管理命令给出的英文原因 → 中文说法（规则只有 code_vault_common.reason_zh 一份）。
    规则加载不了时原样返回。"""
    try:
        return vault_agent().reason_zh(text)
    except Exception:  # system/ 缺失或损坏：宁可显示英文原文
        return text if isinstance(text, str) else ""


def empty_text() -> str:
    try:
        return vault_agent().VAULT_EMPTY_TEXT
    except Exception:
        return "保险库为空，拖入文件夹开始备份"


def parse(rep: dict) -> dict:
    """把已通过 validate_vault_report 的报告转成界面格式；不再判断字段是否有效。
    快照保持报告里的顺序（宿主机按 createtxg 从新到旧排好）：PVE 的墙钟可能被调过，按时间重排会把顺序排错。"""
    snaps = [{"name": x["name"], "time": _rts(x["creation"]), "complete": x["complete"]} for x in rep["snapshots"]]
    eff, off = rep["effective_config"], rep["unreachable_since_last_report"]
    return {
        "status": rep["status"],
        "ok": rep["ok"],
        "source": rep["source"],
        "run_id": rep["run_id"],
        "host_time": _rts(rep["host_time"]),
        "triggered_by_nonce": rep["triggered_by_nonce"],
        "last_success": _rts(rep["last_success"]),
        "last_snapshot": _rts(rep["last_snapshot"]),
        "unreachable_since_last_report": {"count": off["count"], "first": _rts(off["first"]), "last": _rts(off["last"])},
        "snapshots": snaps,
        "snapshot_count": len(snaps),
        "complete_count": sum(1 for x in snaps if x["complete"]),
        # recoverable_until 是宿主机按墙钟估的，实际按单调运行时间保留，界面不显示这个精确期限（A4），所以不取
        "anomalies": [{"dir": a["dir"], "reason": a["reason"], "last_snapshot_before": _rts(a["last_snapshot_before"])}
                      for a in rep["anomalies"]],
        "errors": [zh(e) for e in rep["errors"]],
        "settings": {k: eff[k] for k in ("every_minutes", "keep_all_days", "keep_daily_days", "keep_all_days_floor",
                                         "keep_daily_days_floor", "dirs", "using_fallback_config")},
        "truncated": rep["truncated"],
        "truncated_fields": list(rep["truncated_fields"]),
    }


LONG_AGO = 366 * 86400  # 超过一年不再给出天数：时钟出错时算出的「36524 天」没有意义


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
    """时钟异常（本地快照与保险库报告共用一套阈值和说法）：ahead 秒超过 CLOCK_SKEW 时返回「{what}比本机晚 X，{cause}」。"""
    return f"{what}比本机晚 {dur(ahead)}，{cause}" if ahead > CLOCK_SKEW else None


def vault_clock_ahead(rep: dict, now: float) -> str | None:
    """保险库报告的时钟异常：host_time、last_success、last_snapshot 任一晚于本机超过 CLOCK_SKEW 时返回原因，否则 None。
    layer() 的结论和 request_state 是否隐藏「已完成」都只用这一个判断。"""
    newest = max((t for t in (rep["host_time"], rep["last_success"], rep["last_snapshot"]) if t is not None), default=now)
    return clock_ahead("宿主机时间", newest - now, "可能是 PVE 时钟错误，备份可能已停止")


def _rules() -> tuple[Any, str | None]:
    """加载 agent 的校验规则；system/zfs-vault-agent 缺失或损坏时返回 (None, 原因)，由调用方降级显示。"""
    try:
        return vault_agent(), None
    except Exception as exc:  # 缺文件、语法错误、导入失败都按“无法加载”处理
        return None, f"无法加载校验规则（{exc}）"


def read_report(s: Settings, source: str | None) -> tuple[dict | None, str | None]:
    """返回 (解析后的报告, 不可用的原因)；文件不存在时两者都为 None。
    读取与校验都用 agent 的函数（大小上限、严格 JSON、validate_vault_report），与 agent 写入时的规则相同。"""
    if not os.path.exists(s.vault_path):
        return None, None
    if not source:
        return None, "保险库报告无法使用：本机未设置保险库电脑名"
    agent, why = _rules()
    if why:  # system/ 缺失或损坏：无法判断，按不可用处理
        return None, f"保险库报告无法使用：{why}"
    try:
        with open(s.vault_path, "rb") as fh:
            data = fh.read(agent.MAX_REPORT_BYTES + 1)
        if len(data) > agent.MAX_REPORT_BYTES:
            raise ValueError(f"超过 {agent.MAX_REPORT_BYTES} 字节")
        raw = agent.load_json_no_dup_keys(data.decode("utf-8", errors="strict"))
    except (OSError, ValueError, RecursionError) as exc:  # UnicodeDecodeError、JSONDecodeError 都是 ValueError
        return None, f"保险库报告无法读取：{exc}"
    why = invalid(raw, source)
    if why:
        return None, f"保险库报告无法使用：{zh(why)}"
    return parse(raw), None


# ---------- 立即备份 ----------
def _request_dir_ok(path: str) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _read_request(s: Settings) -> tuple[str, float] | None:
    """返回 (请求文件的文本, 修改时间)；文件不存在、不是普通文件、为空、超过 64 字节或不是 UTF-8 时为 None。"""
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
    if not raw or len(raw) > 64:  # 与 agent 相同：超过 64 字节即无效
        return None
    try:
        return raw.decode("utf-8", errors="strict"), st.st_mtime
    except UnicodeDecodeError:
        return None


def request_state(s: Settings, now: float, rep: dict | None) -> dict[str, Any]:
    """state: not_installed 请求目录不存在 / idle / requested 已请求未满 10 分钟 / late 超过 10 分钟仍没有按它同步 /
    done 按这次请求同步且 status 为 backed_up、没有异常（保留 30 分钟）/ failed 按这次请求同步但 partial、failed 或有异常 /
    unknown 有请求文件、但校验规则加载不了，无法判断（error 为原因）。
    是否按这次请求同步，只看报告的 triggered_by_nonce；报告时钟异常（vault_clock_ahead，与 layer() 相同）时不显示完成。"""
    if not _request_dir_ok(s.vault_request_dir):
        return {"state": "not_installed"}
    req = _read_request(s)
    if req is None:
        return {"state": "idle"}
    agent, why = _rules()
    if why:
        return {"state": "unknown", "error": why}
    nonce, at = agent.validate_request_nonce(req[0]), req[1]
    if not nonce:
        return {"state": "idle"}
    out: dict[str, Any] = {"requested_at": int(at)}
    if rep and rep["triggered_by_nonce"] == nonce:
        if rep["status"] == "empty":  # 按请求跑了一轮，但保险库没有目录：没有可报告的备份结果
            return {"state": "idle"}
        fin = rep["host_time"] or at
        if now - fin > REQUEST_DONE_SHOW or vault_clock_ahead(rep, now):
            return {"state": "idle"}
        ok = rep["status"] == "backed_up" and not rep["anomalies"]
        return {**out, "state": "done" if ok else "failed", "finished_at": fin, "status": rep["status"]}
    # 宿主机最迟 10 分钟内会执行请求；在那之后才生成的报告却没带这个 nonce，说明请求早已处理过、报告又被之后的定时轮次覆盖
    if rep and rep["host_time"] and rep["host_time"] > at + REQUEST_START_WINDOW + CLOCK_SKEW:
        return {"state": "idle"}
    return {**out, "state": "requested" if now - at <= REQUEST_START_WINDOW else "late"}


def vault_empty(s: Settings, cfg_vault: dict, rep: dict | None) -> bool:
    """保险库里是否没有任何要备份的内容。layer() 的结论和 request_now() 是否接受请求都只用这一个判断。
    由 PVE 页面勾选时（知道页面地址，见 pve_link），以 PVE 报告里生效的目录为准，本机配置的目录列表不再算数
    （电脑端零操作，那份列表可能是空的，也可能是旧的）；否则以本机配置为准。"""
    if pve_link(s):
        return rep is not None and rep["status"] == "empty" and rep["settings"]["dirs"] == []
    return cfg_vault.get("dirs") == []


def request_now(s: Settings, now: float, cfg_vault: dict | None = None) -> dict[str, Any]:
    """写入新的请求 nonce（原子替换）。已有未处理且未超时的请求时不重复写。cfg_vault：本机配置的 vault 部分
    （电脑名，以及 vault_empty 的判断）；保险库为空时没有可备份的内容，不写请求。"""
    vcfg = cfg_vault or {}
    rep, _ = read_report(s, vcfg.get("source_name"))
    cur = request_state(s, now, rep)
    if cfg_vault is not None and vault_empty(s, cfg_vault, rep):
        return {"ok": False, "error": empty_text(), "now": {"state": "empty"}}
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


def judge(rep: dict | None, err: str | None, now: float, *, dirs_empty: bool, every_default: Any = None) -> dict[str, Any]:
    """由一份已解析的报告得出结论（不读任何文件；本机界面和 PVE 页面共用这一份规则）。
    verdict：ok 正常（backed_up 且 last_success 未超时）/ partial 部分 / failed 失败 /
    stale 超时未备份（last_success 不为空且已过旧）/ clock 时钟异常（报告里的时间晚于本机超过 CLOCK_SKEW）/
    empty 保险库为空（没有保险库目录：不同步、不拍快照，永远不显示「正常」）/
    waiting 刚加入目录，PVE 上一份报告还是「空」，等待下一轮同步（超过期限仍没有同步则为 stale）。
    同时满足时按 clock、failed、stale、partial 的顺序取最严重的，原因全部列出。
    时钟异常单独判断：报告来自未来时 now - last 永远不会超时，宿主机发现时钟回拨后又不再发新报告，只看超时会一直显示正常。
    last_success 为空时不算超时（契约补充，第十轮）：partial 显示「部分」并说明「还没有完整的备份」；
    backed_up 的 last_success 一定存在（校验器保证）。state 供防删保护汇总：ok → on，partial → partial，其余 → error。"""
    if dirs_empty:
        # 保险库为空（A2）：以目录设置为准，哪怕上一份报告还是「成功」。已有的历史仍可在快照列表里查看。
        why = "；".join(x for x in (empty_text(), err) if x)
        return {"state": "off", "verdict": "empty", "reason": why, "report": rep}
    if err:
        return {"state": "error", "verdict": None, "reason": err, "report": None}
    if rep is None:
        return {"state": "off", "verdict": None, "reason": "还没有保险库报告，PVE 端尚未运行", "report": None}
    every = rep["settings"]["every_minutes"] or _int(every_default, 1, 10 ** 6) or 20
    limit = max_age(every)
    if rep["status"] == "empty":
        # 已有目录，但 PVE 最近一份报告还是「保险库为空」：等下一轮同步；等太久按超时处理
        clock = vault_clock_ahead(rep, now)
        waited = now - (rep["host_time"] or now)
        if clock or waited > limit:
            why = clock or f"已加入目录，但 PVE 超过 {_limit_text(limit)}没有同步"
            return {"state": "error", "verdict": "clock" if clock else "stale", "reason": why, "report": rep, "max_age": limit}
        return {"state": "off", "verdict": "waiting", "reason": "已加入目录，等待 PVE 下一轮同步", "report": rep, "max_age": limit}
    last = rep["last_success"]
    stale = last is not None and now - last > limit
    first_err = rep["errors"][0] if rep["errors"] else None
    run = {"failed": f"最近一次备份失败：{first_err or '原因未知'}",
           "partial": f"最近一次备份部分完成：{first_err or '有目录没有同步成功'}"}.get(rep["status"])
    late = "还没有完整的备份" if last is None else f"上次成功在 {dur(now - last)}前，超过 {_limit_text(limit)}" if stale else None
    clock = vault_clock_ahead(rep, now)
    verdict = ("clock" if clock else "failed" if rep["status"] == "failed" else "stale" if stale
               else "partial" if rep["status"] == "partial" else "ok")
    # 关键的原因放在最前面（时钟异常、超时、或还没有完整备份）：界面上原因过长时会截断
    reasons = [clock, *([late, run] if stale or last is None else [run, late])]
    state = {"ok": "on", "partial": "partial"}.get(verdict, "error")
    return {"state": state, "verdict": verdict, "reason": "；".join(x for x in reasons if x), "report": rep, "max_age": limit}


def layer(s: Settings, now: float, cfg_vault: dict) -> dict[str, Any]:
    """防删保护里的「异地备份」一行：读本机收到的报告和立即备份请求，结论由 judge() 给出。
    是否为空由 vault_empty() 判断（与「立即备份」同一份）。"""
    base = {"key": "vault", "name": "异地备份", "how": "PVE 定时同步代码目录并拍快照加锁，本机无法删除那边的历史"}
    rep, err = read_report(s, cfg_vault.get("source_name"))
    req = request_state(s, now, rep)
    res = judge(rep, err, now, dirs_empty=vault_empty(s, cfg_vault, rep), every_default=cfg_vault.get("every_minutes"))
    return {**base, **res, "now": {"state": "empty"} if res["verdict"] == "empty" else req}


MANAGED_URL_RE = re.compile(r"^https?://[A-Za-z0-9.\-\[\]:]{1,255}(/[A-Za-z0-9._~/\-]{0,200})?$")
HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
NUMERIC_LABEL_RE = re.compile(r"^(?:[0-9]+|0[xX][0-9A-Fa-f]*)$")  # 浏览器把最后一段是数字的主机一律当 IPv4 解析


def usable_url(raw: Any) -> str | None:
    """PVE 页面地址能不能当链接用（标记文件和 SNAPSHOT_UI_PVE_URL 都用这一个判断）：只允许 http(s)、
    一个主机名或 IP、可选的端口 1–65535 和不带参数的路径；不带账号密码、查询串和 #。不能用时为 None。"""
    if not isinstance(raw, str) or not MANAGED_URL_RE.fullmatch(raw):
        return None
    try:
        parts = urllib.parse.urlsplit(raw)
        port = parts.port  # 不是 1–65535 的数字时抛 ValueError
    except ValueError:
        return None
    host = parts.hostname or ""
    if parts.netloc.endswith(":") or port == 0 or parts.username is not None or parts.query or parts.fragment:
        return None
    try:
        ipaddress.ip_address(host)
    except ValueError:
        labels = host.split(".")
        # 不是合法 IP 的「数字地址」（999.1.1.1、1.2.3、01.2.3.4、0x7f.1）不能当主机名放过
        if parts.netloc.startswith("[") or NUMERIC_LABEL_RE.fullmatch(labels[-1]) \
                or not all(HOST_LABEL_RE.fullmatch(label) for label in labels):
            return None
    return raw


def managed(s: Settings) -> dict[str, str] | None:
    """加入命令写下的标记文件（root 所有），内容是 PVE 页面地址。标记读不懂时返回 None 并不给链接。
    本机页面是否只读不看这里（一律只读，见 admin.pve_owned）。"""
    url = _marker_url(s.vault_managed_path)
    return {"url": url} if url else None


def pve_url(s: Settings) -> str | None:
    """部署时写进用户服务的 SNAPSHOT_UI_PVE_URL（电脑端零操作时没有标记文件）；不是可用的 http(s) 地址时为 None。"""
    return usable_url(s.pve_url)


def pve_link(s: Settings) -> str | None:
    """给页面的 PVE 保险库页面地址：标记里有可用地址时以标记为准，其次用 SNAPSHOT_UI_PVE_URL。"""
    marked = managed(s)
    return marked["url"] if marked else pve_url(s)


def _marker_url(path: str) -> str | None:
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 and st.st_uid != os.geteuid() or st.st_size > 4096:
            return None
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return usable_url(data.get("url") if isinstance(data, dict) else None)
