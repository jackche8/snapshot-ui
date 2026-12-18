"""保险库页面的业务规则：总览、实时浏览、勾选、历史浏览、找回、立即备份、添加电脑。

每台电脑的状态由它的轮次记录得出（rounds.py），校验和其余规则用 system/code_vault_common.py（common.py 加载），这里不另写一份。
响应结构和错误码只按 vault_web/contract.py（v2 设计 §7.1）。
凡是会改变宿主机的事，都只是把请求交给宿主机（gate.post_request），由宿主机自己校验后执行。
实时浏览经 gate 交给宿主机上的 code-vault-live，这里只转交请求、转回回答。
"""

from __future__ import annotations

import ipaddress
import posixpath
import re
import secrets
import time
from typing import Any

from . import contract, rounds
from .common import cvc
from .gate import Gate, GateError
from .store import Store

PREVIEW_TEXT_BYTES = 256 * 1024
PREVIEW_IMAGE_BYTES = 20 * 1024 * 1024
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp", ".bmp": "image/bmp", ".ico": "image/x-icon", ".svg": "image/svg+xml"}
RESULT_WAIT_SECONDS = 20
DRY_RUN_LATE_TEXT = "PVE 没有及时完成试算，请稍后再保存"
OFFLINE_TEXT = "电脑现在连不上（关机、断网或休眠）"
# 宿主机上读不了的文件（gate 的 unreadable）：页面照实说，不当成「还没有」（审查 N2）
UNREADABLE_TEXT = {
    "status": "PVE 上这台电脑的状态文件读不了，详情见 PVE 日志",
    "config": "PVE 上保存的勾选读不了，详情见 PVE 日志；修好之前不能修改勾选",
    "info": "PVE 上这台电脑的加入记录读不了，详情见 PVE 日志",
    "request": "PVE 上这台电脑的「立即备份」请求读不了，详情见 PVE 日志",   # 审查 st3 N2：不当成没有请求
}
# 保存过、但按这台电脑现在的根目录用不了的勾选（例如重新加入时换了根目录）：保留修订号，页面可以重新勾选后保存（审查 N5）
UNUSABLE_TEXT = "PVE 上保存的勾选在这台电脑上用不了（{}），请重新勾选后保存；在这之前不会备份"
CJK_RE = re.compile(r"[一-鿿]")
HOST_KEY_RE = cvc.HOST_KEY_RE
ROOT_RE = re.compile(r"^[A-Za-z0-9._/@+-]{2,200}$")
UNINSTALL_COMMAND = "sudo python3 /usr/local/lib/snapshot-ui/vault-uninstall.py"


class ServiceError(Exception):
    """拒绝一个请求：code 是契约里的错误码（contract.ERRORS），message 显示在页面上（不给时用错误码自己的说明）。
    HTTP 状态码只由错误码决定；电脑上的命令用的 /j/、/r/ 地址沿用 A 版的错误格式，状态码同样取自错误码。
    request_id：正式保存勾选没等到结果（accepted_pending）时宿主机给这次提交的编号，页面凭它问结果。"""

    def __init__(self, code: str, message: str | None = None, request_id: str | None = None) -> None:
        if code not in contract.ERRORS:
            raise ValueError(f"not an error code of the contract: {code}")
        self.code, self.message, self.status = code, message or contract.ERRORS[code][1], contract.ERROR_STATUS[code]
        self.request_id = request_id
        super().__init__(self.message)


def _name(raw: Any) -> str:
    name, err = cvc.validate_source_name(raw)
    if err or name is None:
        raise ServiceError("invalid", "电脑名只能用小写字母、数字和连字符，最长 32 个字符")
    return name


def _abs_path(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.startswith("/") or "\x00" in raw or len(raw.encode("utf-8", "replace")) > 4096:
        raise ServiceError("invalid", "路径不正确")
    parts = [p for p in raw.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise ServiceError("invalid", "路径不正确")
    return "/" + "/".join(parts)


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _iso(ts: float) -> str:
    return cvc.iso_utc(ts)


def _int_or_none(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


def _size_ok(v: Any) -> bool:
    """status 里一项已选大小（宿主机按 §5 写入）：{bytes, files, at}。"""
    return isinstance(v, dict) and all(isinstance(v.get(k), int) and not isinstance(v.get(k), bool) and v[k] >= 0
                                       for k in ("bytes", "files")) \
        and isinstance(v.get("at"), str) and bool(contract.ISO_RE.fullmatch(v["at"]))


USAGE_WARN_PERCENT = 80.0  # 设计 §4.4：用量达到 80% 时提醒
STALE_ALERT_SECONDS = contract.STALE_ALERT_SECONDS


def stale_alert_view(
    *,
    now: float,
    state: str,
    online: bool,
    last_success: int | None,
    info: Any,
    rep: dict[str, Any] | None,
    rep_err: str | None,
    unreadable: list[str],
    root: str | None,
    refused: str | None,
    unusable: str | None,
    settings_error: str | None,
) -> dict[str, Any] | None:
    """超过 24 小时没有成功的一轮时返回 {last_success, last_error}，否则返回 None。
    未勾选（empty）不提醒；从未成功过的新电脑按 enrolled_at/migrated_at/adopted_at 满 24 小时才提醒。"""
    if state == "empty":
        return None
    now_sec = int(now)
    if last_success is not None:
        if now_sec - last_success <= STALE_ALERT_SECONDS:
            return None
    else:
        since = None
        if isinstance(info, dict):
            for key in ("enrolled_at", "migrated_at", "adopted_at"):
                since = rounds.ts(info.get(key))
                if since is not None:
                    break
        if since is None or now_sec - since <= STALE_ALERT_SECONDS:
            return None

    last_error: str | None
    if unreadable:
        last_error = UNREADABLE_TEXT[unreadable[0]]
    elif settings_error:
        last_error = settings_error
    elif not online:
        last_error = OFFLINE_TEXT
    elif root is None:
        last_error = cvc.NO_ROOT_TEXT
    elif refused:
        last_error = refused
    elif unusable:
        last_error = unusable
    elif rep_err:
        last_error = rep_err
    elif rep is not None and rep["status"] in ("failed", "partial"):
        if rep["errors"]:
            last_error = rep["errors"][0]
        elif rep["status"] == "partial":
            last_error = "最近一次备份部分完成：有目录没有同步成功"
        else:
            last_error = "最近一次备份失败：原因未知"
    else:
        last_error = None
    return {"last_success": _iso(last_success) if last_success is not None else None, "last_error": last_error or None}


def usage_view(raw: Any) -> dict[str, Any] | None:
    """保险库数据集已用（含历史时间点）/ 配额：宿主机每轮写进 status 的 vault_usage。
    stopped：达到这台电脑的 quota_stop_percent，宿主机已停止备份（不删除快照）。"""
    if not isinstance(raw, dict) or not all(isinstance(raw.get(k), (int, float)) and not isinstance(raw.get(k), bool)
                                            for k in ("used", "quota", "stop_percent")) or raw["quota"] <= 0:
        return None
    # 和宿主机同一个判断：未舍入的比例对阈值（code-vault-snap），舍入只用于显示；停止了一定也是警告（审查员 S8）
    exact = raw["used"] * 100.0 / raw["quota"]
    stopped = exact >= raw["stop_percent"]
    return {"used": int(raw["used"]), "quota": int(raw["quota"]), "percent": round(exact, 1),
            "warn": stopped or exact >= USAGE_WARN_PERCENT, "stopped": stopped}


class Service:
    def __init__(self, gate: Gate, store: Store, now: Any = time.time) -> None:
        self.gate, self.store, self.now = gate, store, now

    # ---------- 总览 ----------
    def _sources(self) -> dict[str, dict[str, Any]]:
        return {s["name"]: s for s in self.gate.get("/v1/sources")["sources"]}

    def _source(self, raw_name: Any) -> dict[str, Any]:
        name = _name(raw_name)
        src = self._sources().get(name)
        if src is None:
            raise ServiceError("not_enrolled")
        return src

    @staticmethod
    def _status(src: dict[str, Any]) -> dict[str, Any]:
        return src["status"] if isinstance(src.get("status"), dict) else {}

    @staticmethod
    def _effective(src: dict[str, Any]) -> dict[str, Any]:
        """电脑上报的这一轮实际用的设置（宿主机随快照一起写进 status）。"""
        eff = Service._status(src).get("effective_config")
        return eff if isinstance(eff, dict) else {}

    @staticmethod
    def _root(src: dict[str, Any]) -> str | None:
        """这台电脑的根目录：加入记录里的，没有时取上一轮实际用的（common.source_root，宿主机用同一个判断）。"""
        return cvc.source_root(src.get("info"), src.get("status"))

    def _known_root(self, src: dict[str, Any]) -> str:
        """这台电脑的根目录；不知道时拒绝（host_refused），不拿 "/" 或快照的顶层顶替。勾选的读取、试算和保存、
        立即备份、实时浏览、时间点列表和历史接口都经过这里，先于对 gate 的任何请求（审查 st3、st3r T2、N9）；
        宿主机的 intake 和 live 照样再判断一次。"""
        root = self._root(src)
        if root is None:
            raise ServiceError("host_refused", cvc.NO_ROOT_TEXT)
        return root

    def _page_selection(self, src: dict[str, Any]) -> tuple[int, dict[str, Any], str | None]:
        """页面显示、实时浏览据以判断的勾选（common.page_selection）：(修订号, 勾选, 用不了的原因或 None)。
        读不了时报错，不当成「还没保存」。"""
        root = self._known_root(src)
        unreadable = set(src.get("unreadable") or [])
        doc = src.get("config")
        if cvc.page_selection_blocked(doc, config_unreadable="config" in unreadable,
                                         status_unreadable="status" in unreadable):
            bad_config = "config" in unreadable or cvc.saved_selection_revision(doc) is None
            raise ServiceError("host_refused", UNREADABLE_TEXT["config" if bad_config else "status"])
        revision, selection, unusable = cvc.page_selection(doc, self._effective(src), root=root)
        if selection is None:
            raise ServiceError("host_refused", cvc.NO_ROOT_TEXT)
        return revision, selection, unusable and UNUSABLE_TEXT.format(cvc.reason_zh(unusable))

    def _record(self, src: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        """最近一轮的记录（rounds.read）：(记录, None)、还没有时 (None, None)、用不了时 (None, 原因)。"""
        return rounds.read(self._status(src).get("report"), src["name"])

    def _every(self, src: dict[str, Any], rep: dict[str, Any] | None) -> int | None:
        """备份间隔（分钟）：最近一轮的记录里的；那一轮没取到电脑的设置（失败的轮次可能这样）时，取上一轮生效的。"""
        return _int_or_none(rep["every_minutes"] if rep else None) or _int_or_none(self._effective(src).get("every_minutes"))

    def _backup_requested(self, src: dict[str, Any], now: float) -> bool:
        """页面请求的「立即备份」：宿主机真正处理过这一个请求（按编号对）之前一直算已请求；最多一小时。"""
        req = src.get("request") if isinstance(src.get("request"), dict) else None
        asked = rounds.ts(req.get("requested_at")) if req else None
        nonce = req.get("nonce") if req else None
        return bool(asked and isinstance(nonce, str) and self._status(src).get("served_request") != nonce
                    and now - asked < 3600)

    def _selection_view(self, src: dict[str, Any], revision: int, selection: dict[str, Any] | None, *,
                        usable: bool = True) -> dict[str, Any]:
        """底栏和左栏的「已选」：保存过的勾选的单元（还没保存过时是电脑自己在备份的目录），大小取上一轮统计
        （status 的 selected_sizes，设计 §5）；还没量到的单元算「待统计」。用不了的勾选（usable 为假）不算
        等待生效：哪一轮都不会按它备份（审查 st3 B5）。"""
        status = self._status(src)
        applied = status.get("applied_revision") if _int_or_none(status.get("applied_revision")) else None
        if revision and selection is not None:
            units = [u["path"] for u in selection["units"]]
        else:
            dirs = self._effective(src).get("dirs")
            units = [d for d in dirs if isinstance(d, str)] if isinstance(dirs, list) else []
        sizes = status.get("selected_sizes") if isinstance(status.get("selected_sizes"), dict) else {}
        measured = [sizes[u] for u in units if _size_ok(sizes.get(u))]
        return {
            "revision": revision, "applied_revision": applied,
            "pending_revision": revision if usable and revision and revision != applied else None,
            "items": len(units),
            "bytes": sum(m["bytes"] for m in measured) if measured else None,
            "files": sum(m["files"] for m in measured) if measured else None,
            "stats_at": min(m["at"] for m in measured) if measured else None,   # 合计里最早的那一份的时间
            "pending_items": len(units) - len(measured),
        }

    def _computer(self, src: dict[str, Any], now: float) -> dict[str, Any]:
        name, status = src["name"], self._status(src)
        unreadable = [k for k in ("status", "config", "info", "request") if k in set(src.get("unreadable") or [])]
        root = self._root(src)
        refused = None
        try:
            revision, selection, unusable = self._page_selection(src)
        except ServiceError as exc:
            # 读不了、认不出（未知 schema、修订号无效、空对象）或者不知道根目录：读取和保存照样拒绝，总览照实说，
            # 不拿「还没保存」和上一轮的记录顶替（审查 st3 B5）
            revision, selection, unusable, refused = 0, None, None, exc.message
        rep, rep_err = self._record(src)
        last_round = status.get("last_round") if isinstance(status.get("last_round"), dict) else {}
        online = last_round.get("outcome") != "unreachable"
        view = self._selection_view(src, revision, selection, usable=not unusable and refused is None)
        nothing = not view["items"] and not view["pending_items"]
        error_code: str | None = None
        if not online:
            state, reason, error_code = "offline", OFFLINE_TEXT, "offline"
        elif unreadable:
            state, reason = "failed", UNREADABLE_TEXT[unreadable[0]]
        elif root is None:
            state, reason = "failed", cvc.NO_ROOT_TEXT
        elif refused:
            state, reason = "failed", refused
        elif unusable:
            state, reason = "failed", unusable
        elif isinstance(status.get("settings_error"), str) and status["settings_error"]:
            state, reason = "failed", status["settings_error"]
        elif nothing and rep_err is None and not (rep and rep["status"] == "failed"):
            # 还没有勾选：只有记录没说出错时才这样说；新加入的电脑认证失败照样是 failed（审查 st3r T3）
            state, reason = "empty", contract.ERRORS["nothing_selected"][1]
        else:
            state, reason = rounds.judge(rep, rep_err, now, every_default=_int_or_none(self._effective(src).get("every_minutes")))
            if state == "failed" and rep is not None:
                error_code = rep.get("error_code")
        seen = status.get("last_seen")
        info = src.get("info") if isinstance(src.get("info"), dict) else {}
        raw_port = info.get("port")
        port = raw_port if isinstance(raw_port, int) and not isinstance(raw_port, bool) and 1 <= raw_port <= 65535 else None
        settings_err = status.get("settings_error") if isinstance(status.get("settings_error"), str) and status["settings_error"] else None
        last_success_ts = rep["last_success"] if rep and rep["last_success"] is not None else None
        return {
            "name": name, "online": online, "state": state, "reason": reason,
            "last_backup": _iso(last_success_ts) if last_success_ts is not None else None,
            "roots": [root] if root else [],    # 不知道根目录时为空（只和 failed 一起），不拿 "/" 顶替
            "selection": view,
            "vault_usage": usage_view(status.get("vault_usage"))
            or {"used": None, "quota": None, "percent": None, "warn": False, "stopped": False},
            "last_seen": seen if isinstance(seen, str) and contract.ISO_RE.fullmatch(seen) else None,
            "every_minutes": self._every(src, rep),
            "backup_requested": self._backup_requested(src, now),
            "error_code": error_code,
            "port": port,
            "stale_alert": stale_alert_view(
                now=now, state=state, online=online, last_success=last_success_ts, info=src.get("info"),
                rep=rep, rep_err=rep_err, unreadable=unreadable, root=root, refused=refused, unusable=unusable,
                settings_error=settings_err,
            ),
        }

    def overview(self) -> dict[str, Any]:
        now = self.now()
        return {"now": _iso(now), "retention": cvc.RETENTION_TEXT,
                "computers": [self._computer(s, now) for s in self._sources().values()]}

    # ---------- 勾选 ----------
    def selection_get(self, q: dict[str, Any]) -> dict[str, Any]:
        src = self._source(q.get("source"))
        revision, selection, _unusable = self._page_selection(src)    # 用不了的：没有单元，总览里说原因
        status, cfg = self._status(src), src.get("config")
        updated = cfg.get("updated_at") if revision and isinstance(cfg, dict) else None
        return {"revision": revision,
                "applied_revision": status.get("applied_revision") if _int_or_none(status.get("applied_revision")) else None,
                "selection": selection,
                "updated_at": updated if isinstance(updated, str) and contract.ISO_RE.fullmatch(updated) else None}

    def selection_post(self, body: dict[str, Any]) -> dict[str, Any]:
        """保存或试算一份勾选：交给宿主机的 intake（与容器同一个 canonical_selection 判断），等它的回答。
        正式保存时返回新的修订号，试算不落盘，revision 是 null。不预测什么时候生效（主管裁决「页面是否承诺生效时间」：
        第一期不预测）：页面看 selection 的 pending_revision 和 applied_revision。
        没等到回答：试算就是没完成（不落盘，页面稍后重来）；正式保存已经在宿主机的队列里，之后保存与否都有可能，
        所以回答 accepted_pending 并带上这次提交的编号，页面凭它问结果（selection_result）。入队之后问不到结果
        （gate 出错）也一样：不知道结果不等于没保存。"""
        src = self._source(body.get("source"))
        self._known_root(src)    # 不知道根目录：不入队（审查 st3r T2），intake 处理时照样再查
        dry = body.get("dry_run") is True
        try:
            request_id = self.gate.post_request({
                "kind": "selection", "source": src["name"], "base_revision": body.get("base_revision"),
                "selection": body.get("selection"), "dry_run": dry})
        except GateError as exc:
            if exc.status == 413:  # 只有勾选会大：与页面服务自己的上限（server.TOO_LARGE）、intake 的判断同一个错误码
                raise ServiceError("selection_too_large") from None
            raise
        if dry:
            res = self._wait_result(request_id)
            if res is None:
                raise ServiceError("host_unavailable", DRY_RUN_LATE_TEXT)
        else:
            try:
                res = self._wait_result(request_id)
            except GateError:
                res = None
            if res is None:
                raise ServiceError("accepted_pending", request_id=request_id)
        return self._selection_answer(res, dry)

    @staticmethod
    def _selection_answer(res: dict[str, Any], dry: bool) -> dict[str, Any]:
        return {"revision": None if dry else res.get("revision"),
                **{k: res.get(k) for k in ("notices", "selection", "widened", "widens", "narrowed")}}

    def selection_result(self, q: dict[str, Any]) -> dict[str, Any]:
        """一次正式保存的结果（selection_post 回答 accepted_pending 时给的编号）。回答的就是这次提交确定的状态
        （contract.SELECTION_RESULT）；问不到（gate 出错）时照常报错，页面继续等。结果文件里 revision 是整数的才是
        正式保存：试算、立即备份、添加电脑的编号在这里都是 unknown。"""
        res, queued = self._result(q["id"])
        state: dict[str, Any] = {"state": "pending" if queued else "unknown", "saved": None, "refused": None}
        if res is None:
            return state
        if not res.get("ok"):
            refusal = self._refusal(res)
            return {**state, "state": "refused", "refused": {"code": refusal.code, "message": refusal.message}}
        if isinstance(res.get("revision"), bool) or not isinstance(res.get("revision"), int):
            return {**state, "state": "unknown"}
        return {**state, "state": "saved", "saved": self._selection_answer(res, False)}

    # ---------- 实时浏览 ----------
    def _live(self, route: str, q: dict[str, Any], **extra: str) -> tuple[dict[str, Any], str, dict[str, Any]]:
        """经 gate 交给宿主机的 code-vault-live：(这台电脑, 它的根目录, 回答原样去掉 ok)，错误码按契约给状态码。
        不知道根目录时不浏览（宿主机同样拒绝），和勾选、立即备份同一个错误。
        容器给的说明是中文时（给用户看的）才用，否则用错误码自己的说明。"""
        _name(q.get("source"))
        if q.get("root") != "0":
            raise ServiceError("invalid", "第一期每台电脑只有一个根目录")
        rel, err = cvc.validate_rel_path(q.get("path"), allow_root=route == "/v1/live/ls")
        if err or rel is None:
            raise ServiceError("invalid", "路径不正确")
        src = self._source(q.get("source"))
        root = self._known_root(src)
        answer = self.gate.get(route, source=src["name"], root_index="0", rel=rel, **extra)
        if answer.get("ok") is True:
            return src, root, {k: v for k, v in answer.items() if k != "ok"}
        code, message = answer.get("error"), answer.get("message")
        raise ServiceError(code if code in contract.ERRORS else "host_unavailable",
                           message if isinstance(message, str) and CJK_RE.search(message) else None)

    def live_ls(self, q: dict[str, Any]) -> dict[str, Any]:
        cursor = q.get("cursor", "0")
        if not isinstance(cursor, str) or not cursor.isdigit() or int(cursor) > cvc.LIVE_LIST_CAP:
            raise ServiceError("invalid", "翻页位置不正确")
        src, root, answer = self._live("/v1/live/ls", q, cursor=str(int(cursor)))
        entries, complete = self._live_states(src, root, answer["path"], answer["entries"])
        return {**answer, "entries": entries, "history_complete": complete}

    def _live_states(self, src: dict[str, Any], root: str, rel: str,
                     entries: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
        """容器回答的每一项加上 sync_state 和 stats（设计 §4.4、§5；容器只知道勾选，不知道生效情况和快照）。

        sync_state：生效中的勾选覆盖它（common.sync_state，与历史列表同一个判断），而且备份的规则没有挡住它
        （check 不是 blocked：电脑的 .gitignore 或全局排除；被 include 放行的是 all），就是 active；否则最新的
        时间点里还有它（保留最后版本）是 stopped，没有就是 none。stats：上一轮在这个路径量到的大小（单元和
        include 的文件），只给勾选了的项。第二项是 history_complete：stopped 和 none 是否都确实问过历史。"""
        folder = posixpath.join(root, rel) if rel else root
        units = self._applied_units(src) or []
        sizes = self._status(src).get("selected_sizes")
        sizes = sizes if isinstance(sizes, dict) else {}
        active = {e["name"] for e in entries if e["check"] != "blocked" and cvc.sync_state(
            folder.rstrip("/") + "/" + e["name"], units, is_dir=e["type"] == "dir") == "active"}
        asked = {e["name"] for e in entries} - active
        in_latest, complete = self._latest_names(src, folder, asked) if asked else (set(), True)
        out = []
        for e in entries:
            full = folder.rstrip("/") + "/" + e["name"]
            state = "active" if e["name"] in active else "stopped" if e["name"] in in_latest else "none"
            stats = {"stats": sizes[full]} if e["check"] in ("all", "partial") and _size_ok(sizes.get(full)) else {}
            out.append({**e, "sync_state": state, **stats})
        return out, complete

    def _latest_names(self, src: dict[str, Any], folder: str, asked: set[str]) -> tuple[set[str], bool]:
        """这一页要问的名字里，最新的时间点（记录按新到旧排列）的这个文件夹里有哪些，以及回答是否完整（审查 st3
        B1、N1，st3r N8）。历史只决定 stopped 的标注，读不了时实时列表照常返回，页面按 history_complete 提示标注
        不完整。只有确认过的「没有」才算完整：
        - 取到了时间点集合，它是空的：还没有时间点，完整。取不到（宿主机上找不到镜像、时间点目录读不了，gate 的
          404 和其他错误一样）：不完整，不当成没有。
        - 最新的时间点里没有这个路径（gate 404：某一层不在，或者某一层不是文件夹）：再取一次时间点集合，那个时间点
          还在，才确认是路径不在，完整；它已经不在了或者取不到，不完整。
        - 那里的这个对象不是文件夹（原来是文件或链接、现在是文件夹：gate 拒绝列出，400 或 403）：到上一层确认它的
          类型，确实不是文件夹就同样没有历史子项，完整；确认不了（上一层也读不了、或者没列到它）就是不完整。
        - 其余读不了的（真正的 403、gate 出错）：不完整。
        gate 的历史列表最多 contract.HISTORY_LIST_CAP 项，截断时这一页有名字没找到也是不完整。"""
        name, path = src["name"], folder.strip("/")
        try:
            snaps = self.snapshots(name)["snapshots"]
        except GateError:
            return set(), False
        if not snaps:
            return set(), True
        latest = snaps[0]["name"]
        try:
            data = self.gate.get("/v1/ls", source=name, snap=latest, path=path)
        except GateError as exc:
            if exc.status == 404:
                return set(), self._snapshot_still_there(name, latest)
            return set(), exc.status in (400, 403) and self._history_type(name, latest, path) not in (None, "dir")
        found = {e["name"] for e in data["entries"]} & asked
        return found, not data["truncated"] or found == asked

    def _snapshot_still_there(self, name: str, snap: str) -> bool:
        """这个时间点是否还在（取不到时间点集合时为否）：在的话，刚才的 404 说的是路径，不是时间点或镜像。"""
        try:
            return snap in self.gate.get("/v1/snapshots", source=name)["snapshots"]
        except GateError:
            return False

    def _history_type(self, name: str, snap: str, path: str) -> str | None:
        """这个时间点里 path 本身的类型（列出上一层找它），确认不了时为 None。"""
        parent, _, base = path.rpartition("/")
        if not base:
            return None
        try:
            data = self.gate.get("/v1/ls", source=name, snap=snap, path=parent)
        except GateError:
            return None
        return next((e["type"] for e in data["entries"] if e["name"] == base), None)

    def live_preview(self, q: dict[str, Any]) -> dict[str, Any]:
        return self._live("/v1/live/preview", q)[2]

    # ---------- 浏览 ----------
    def snapshots(self, raw_name: Any) -> dict[str, Any]:
        """时间点列表。顺序用最近一轮记录里的（宿主机按创建先后排好，不按墙钟重排）；记录里没有的排在后面。
        不知道根目录时和其他历史接口一样拒绝（主管裁决 st3r N9）。"""
        src = self._source(raw_name)
        self._known_root(src)
        on_disk = self.gate.get("/v1/snapshots", source=src["name"])["snapshots"]
        rep, _why = self._record(src)
        listed = [s for s in rep["snapshots"] if s["name"] in set(on_disk)] if rep else []
        seen = {s["name"] for s in listed}
        rest = [{"name": n, "time": None, "complete": None} for n in sorted(on_disk, reverse=True) if n not in seen]
        return {"snapshots": listed + rest}

    def _browse_args(self, q: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
        src = self._source(q.get("source"))
        snap, path = q.get("snap"), _abs_path(q.get("path"))
        if not isinstance(snap, str) or not (cvc.SNAP_NAME_UTC_RE.fullmatch(snap) or cvc.SNAP_NAME_LEGACY_RE.fullmatch(snap)):
            raise ServiceError("invalid", "时间点不正确")
        self._check_in_root(src, path)
        return src, snap, path

    def _check_in_root(self, src: dict[str, Any], path: str) -> None:
        """历史接口（列表、版本、预览、下载、找回命令）共用的根目录检查。不知道根目录时拒绝，和实时浏览、勾选、
        立即备份同一个错误，不拿快照的顶层顶替（审查 st3）；路径不在根目录下是 outside_root。"""
        if not _under(path, self._known_root(src)):
            raise ServiceError("outside_root", "这个位置不在这台电脑的备份范围内")

    def _applied_units(self, src: dict[str, Any]) -> list[dict[str, Any]] | None:
        """上一次生效的勾选的单元（宿主机随 applied_revision 一起写进 status）。还没有页面勾选生效过的，
        按电脑自己的目录列表算（不看它的排除规则）；什么都不知道时返回 None。"""
        status = src.get("status") or {}
        root = self._root(src)
        applied = status.get("applied_selection")
        if isinstance(applied, dict) and root:
            clean = cvc.canonical_selection(applied, root=root)[0]
            if clean is not None:
                return clean["units"]
        eff = status.get("effective_config") if isinstance(status.get("effective_config"), dict) else {}
        dirs = eff.get("dirs")
        if isinstance(dirs, list) and all(isinstance(d, str) for d in dirs):
            return [{"path": d, "include": None, "exclude": []} for d in dirs]
        return None

    def ls(self, q: dict[str, Any]) -> dict[str, Any]:
        """历史目录列表。sync_state：生效中的勾选还覆盖它就是 active，否则 stopped（只保留最后版本，设计 §4.4）。"""
        src, snap, path = self._browse_args(q)
        data = self.gate.get("/v1/ls", source=src["name"], snap=snap, path=path.lstrip("/"))
        units = self._applied_units(src)
        entries = []
        for e in data["entries"]:
            full = path.rstrip("/") + "/" + e["name"]
            state = cvc.sync_state(full, units, is_dir=e["type"] == "dir") if units is not None else "active"
            entries.append({**e, "sync_state": state, "sensitive": cvc.history_entry_sensitive(e["name"], e["type"])})
        return {"path": path, "entries": entries, "truncated": data["truncated"]}

    def versions(self, q: dict[str, Any]) -> dict[str, Any]:
        """同一个文件在各个时间点的版本；和上一个（更早的）时间点相比大小或修改时间变了的标为 changed。"""
        src = self._source(q.get("source"))
        path = _abs_path(q.get("path"))
        self._check_in_root(src, path)
        found = {v["snap"]: v for v in self.gate.get("/v1/versions", source=src["name"], path=path.lstrip("/"))["versions"]}
        out = []
        for snap in self.snapshots(src["name"])["snapshots"]:
            v = found.get(snap["name"])
            if v:
                out.append({"snap": snap["name"], "time": snap["time"], "type": v["type"], "size": v["size"], "mtime": v["mtime"]})
        for cur, older in zip(out, out[1:] + [None]):
            cur["changed"] = older is None or (cur["size"], cur["mtime"], cur["type"]) != (older["size"], older["mtime"], older["type"])
        return {"path": path, "versions": out}

    def history(self, q: dict[str, Any]) -> dict[str, Any]:
        """文件夹更改记录：宿主机用只读 zfs diff 比较相邻快照，返回有改动的轮次以及算不出来的「未知」轮次。"""
        src = self._source(q.get("source"))
        path = _abs_path(q.get("path"))
        self._check_in_root(src, path)
        params: dict[str, Any] = {"source": src["name"], "path": path}
        if q.get("before"):
            params["before"] = q["before"]
        if q.get("limit"):
            params["limit"] = q["limit"]
        answer = self.gate.get("/v1/history", **params)
        if answer.get("ok") is not True:
            code = answer.get("error")
            raise ServiceError(code if code in contract.ERRORS else "host_unavailable")
        return {
            "path": answer["path"],
            "rounds": answer["rounds"],
            "scanned": answer["scanned"],
            "has_more": answer["has_more"],
            "next_before": answer["next_before"],
        }

    def preview(self, q: dict[str, Any]) -> dict[str, Any]:
        """文本和代码直接给出内容（最多 256 KB）；图片给出类型，由页面另行取原图；其余只给出大小。
        敏感文件（common.is_sensitive_name）不读内容，只给出大小和修改时间（取自目录列表）。"""
        src, snap, path = self._browse_args(q)
        if cvc.is_sensitive_name(path):
            parent, name = posixpath.split(path)
            listing = self.gate.get("/v1/ls", source=src["name"], snap=snap, path=parent.lstrip("/"))
            entry = next((e for e in listing["entries"] if e["name"] == name and e["type"] == "file"), None)
            if entry is None:
                raise ServiceError("not_found", "这个时间点里没有这个文件")
            return {"path": path, "size": entry["size"] or 0, "mtime": entry["mtime"], "kind": "sensitive"}
        ext = posixpath.splitext(path)[1].lower()
        conn, resp = self.gate.open("/v1/file", source=src["name"], snap=snap, path=path.lstrip("/"), limit=PREVIEW_TEXT_BYTES)
        try:
            size, mtime = int(resp.headers.get("X-Size") or 0), int(resp.headers.get("X-Mtime") or 0)
            base = {"path": path, "size": size, "mtime": mtime}
            if ext in IMAGE_TYPES:
                return {**base, "kind": "image" if size <= PREVIEW_IMAGE_BYTES else "binary"}
            data = resp.read(PREVIEW_TEXT_BYTES)
        finally:
            conn.close()
        if b"\x00" in data[:8192]:
            return {**base, "kind": "binary"}
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data[: len(data) - 4].decode("utf-8", "replace") if size > len(data) else data.decode("utf-8", "replace")
            if text.count("�") > max(8, len(text) // 50):
                return {**base, "kind": "binary"}
        return {**base, "kind": "text", "text": text, "truncated": size > len(data)}

    def open_file(self, q: dict[str, Any]) -> tuple[Any, Any, str, str | None]:
        """整份文件的数据流（下载，或图片预览）。返回 (连接, 回应, 文件名, 图片类型或 None)。
        敏感文件不经浏览器下载，读取之前就拒绝；需要时用找回命令恢复到电脑上。"""
        src, snap, path = self._browse_args(q)
        if cvc.is_sensitive_name(path):
            raise ServiceError("sensitive")
        conn, resp = self.gate.open("/v1/file", source=src["name"], snap=snap, path=path.lstrip("/"))
        return conn, resp, posixpath.basename(path) or "file", IMAGE_TYPES.get(posixpath.splitext(path)[1].lower())

    # ---------- 立即备份 ----------
    def _result(self, request_id: str) -> tuple[dict[str, Any] | None, bool]:
        """宿主机（intake）对一个请求的回答（还没有时是 None），和这个请求是否还在队列里。"""
        answer = self.gate.get("/v1/result", id=request_id)
        return answer["result"], answer["queued"] is True

    @staticmethod
    def _refusal(res: dict[str, Any]) -> ServiceError:
        """宿主机拒绝一个请求时的回答：带它的错误码（code-vault-intake IntakeError，都在契约里）。"""
        code, message = res.get("code"), res.get("error")
        return ServiceError(code if code in contract.ERRORS else "host_refused",
                            message if isinstance(message, str) and message else None)

    def _wait_result(self, request_id: str) -> dict[str, Any] | None:
        """等宿主机处理完一个请求，最多 RESULT_WAIT_SECONDS：返回它的回答，被拒绝时抛出它的错误；到时间还没处理完是 None。"""
        deadline = time.monotonic() + RESULT_WAIT_SECONDS
        while time.monotonic() < deadline:
            res, _queued = self._result(request_id)
            if res is not None:
                if not res.get("ok"):
                    raise self._refusal(res)
                return res
            time.sleep(0.25)
        return None

    def backup_now(self, body: dict[str, Any]) -> dict[str, Any]:
        src = self._source(body.get("source"))
        revision, selection, unusable = self._page_selection(src)
        if unusable:
            raise ServiceError("host_refused", unusable)
        if not self._selection_view(src, revision, selection)["items"]:
            raise ServiceError("nothing_selected")
        if self._wait_result(self.gate.post_request({"kind": "backup_now", "source": src["name"]})) is None:
            raise ServiceError("accepted_pending")
        return {"ok": True, "note": "已请求。PVE 在下一轮开始备份，两次备份之间最少间隔由 PVE 决定，页面改不了"}

    # ---------- 找回 ----------
    def restore_ticket(self, body: dict[str, Any], base_url: str) -> dict[str, Any]:
        """生成一条在电脑上运行的找回命令（一次性，15 分钟内有效）。页面自己不往任何电脑上写文件。"""
        src, snap, path = self._browse_args(body)
        if path == "/":
            raise ServiceError("invalid", "请选择一个文件或文件夹")
        parent, name = posixpath.split(path)
        listing = self.gate.get("/v1/ls", source=src["name"], snap=snap, path=parent.lstrip("/"))
        if not any(e["name"] == name and e["type"] in ("dir", "file") for e in listing["entries"]):
            raise ServiceError("not_found", "这个时间点里没有这个文件")
        try:
            ticket, expires = self.store.new_ticket(src["name"], snap, path)
        except ValueError as exc:
            raise ServiceError("too_many_requests", str(exc)) from None
        return {"command": f"code-vault-restore '{base_url}/r/{ticket}'", "expires": int(expires),
                "note": "在要找回文件的那台电脑上运行。文件放到 /data/restore/ 下，不会覆盖任何已有文件。"}

    def open_ticket(self, ticket: str) -> tuple[Any, Any, dict[str, Any]]:
        item = self.store.take_ticket(ticket)
        if item is None:
            raise ServiceError("expired", "这条找回命令已经用过或者过期了")
        conn, resp = self.gate.open("/v1/tar", source=item["source"], snap=item["snap"], path=item["path"].lstrip("/"))
        return conn, resp, item

    # ---------- 移除电脑（只封存，不删） ----------
    @staticmethod
    def _remove_answer(res: dict[str, Any]) -> dict[str, Any]:
        archived = str(res.get("archived_dataset") or "")
        return {
            "ok": True,
            "source": str(res.get("source") or ""),
            "archived_dataset": archived,
            "uninstall": UNINSTALL_COMMAND,
            "note": f"已移出并封存到 {archived}（已有时间点未删除）。请在那台电脑上运行卸载命令撤掉保险库授权。",
        }

    def remove(self, body: dict[str, Any]) -> dict[str, Any]:
        """移除并封存一台电脑：要求页面传入电脑名确认；超时返回 202 与 request_id 供轮询。"""
        name = _name(body.get("source"))
        if body.get("confirm") != name:
            raise ServiceError("invalid", "请输入正确的电脑名以确认移除")
        src = self._source(name)
        request_id = self.gate.post_request({"kind": "remove", "source": src["name"]})
        try:
            res = self._wait_result(request_id)
        except GateError:
            res = None
        if res is None:
            raise ServiceError("accepted_pending", request_id=request_id)
        return self._remove_answer(res)

    def remove_result(self, q: dict[str, Any]) -> dict[str, Any]:
        """一次移除请求的结果（remove 返回 202 时给的编号，复用 gate /v1/result）。"""
        res, queued = self._result(q["id"])
        state: dict[str, Any] = {"state": "pending" if queued else "unknown", "result": None, "refused": None}
        if res is None:
            return state
        if not res.get("ok"):
            refusal = self._refusal(res)
            return {**state, "state": "refused", "refused": {"code": refusal.code, "message": refusal.message}}
        if not (isinstance(res.get("archived_dataset"), str) and isinstance(res.get("source"), str)):
            return {**state, "state": "unknown"}
        return {**state, "state": "done", "result": self._remove_answer(res)}

    # ---------- 添加电脑 ----------
    @staticmethod
    def fingerprint(key_line: str) -> str:
        """和 ssh-keygen -l 相同的 SHA256 指纹（单一实现在 code_vault_common）。"""
        fp = cvc.host_key_fingerprint(key_line)
        if fp is None:
            raise ServiceError("invalid", "主机公钥格式不对")
        return fp

    def join_start(self, body: dict[str, Any]) -> dict[str, Any]:
        name = _name(body.get("name"))
        root = body.get("root")
        clean_root, err = cvc.validate_vault_root(root)
        if err or clean_root is None or not ROOT_RE.fullmatch(clean_root):
            raise ServiceError("invalid", "备份根目录要写成绝对路径，例如 /home/alice 或 /data（不能有空格和特殊字符）")
        host = body.get("host") or None
        if host is not None:
            try:
                host = str(ipaddress.ip_address(host))
            except ValueError:
                raise ServiceError("invalid", "电脑地址要写成 IP 地址；留空则自动识别") from None
        port = body.get("port", 22)
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ServiceError("invalid", "SSH 端口不正确")
        try:
            join = self.store.new_join(name, clean_root, host, port)
        except ValueError as exc:
            raise ServiceError("too_many_requests", str(exc)) from None
        return self.join_view(join)

    def join_view(self, join: dict[str, Any]) -> dict[str, Any]:
        """给页面看的加入进度。已提交给宿主机的，顺便去问一下结果。"""
        if join["state"] == "queued":
            res = self.gate.get("/v1/join", id=join["join_id"])["join"]
            if res is not None:
                if res.get("state") == "ready":
                    join = self.store.update_join(join["code"], state="ready", host_key_changed=False, old_fingerprints=[], result={
                        k: res.get(k) for k in ("pull_pub", "report_pub", "ct_ip", "root", "name", "adopted")}) or join
                elif res.get("state") == "host_key_changed":
                    old_fps = [f for f in (res.get("old_fingerprints") or []) if isinstance(f, str)][:8]
                    join = self.store.update_join(join["code"], state="hello", host_key_changed=True,
                                                  old_fingerprints=old_fps, error=None) or join
                else:
                    join = self.store.update_join(join["code"], state="failed", host_key_changed=False, old_fingerprints=[],
                                                  error=str(res.get("error") or "PVE 上的登记失败")) or join
        state = join["state"] if join["expires"] > self.now() or join["state"] in ("done", "failed") else "expired"
        exists = join["name"] in self._sources()
        changed = bool(join.get("host_key_changed")) and exists and state == "hello"
        fps = [self.fingerprint(k) for k in join["host_keys"] or []]
        return {
            "code": join["code"], "state": state, "name": join["name"], "root": join["root"], "port": join["port"],
            "host": join["host"] or join["seen_host"], "expires": int(join["expires"]),
            "fingerprints": fps,
            "old_fingerprints": list(join.get("old_fingerprints") or []) if changed else [],
            "host_key_changed": changed,
            "has_zfs": join["has_zfs"], "hostname": join["hostname"], "steps": join["steps"], "error": join["error"],
            "already_registered": exists and state in ("new", "hello"),
            "existing": join.get("existing") if state == "failed" and not fps else None,
        }

    def join_status(self, code: Any) -> dict[str, Any]:
        join = self.store.join(code) if isinstance(code, str) else None
        if join is None:
            raise ServiceError("expired", "没有这次添加")
        return self.join_view(join)

    def join_hello(self, code: str, body: dict[str, Any], client_ip: str) -> dict[str, Any]:
        """电脑上的命令报到：带上 SSH 主机公钥和电脑上已有的名字/根目录。
        名字或根目录和页面不一致时当场拒绝，不进入核对指纹和登记。"""
        join = self.store.join(code)
        if join is None or (join["state"] not in ("done", "failed") and join["expires"] <= self.now()):
            raise ServiceError("expired", "加入码不存在或已过期，请在页面上重新生成命令")
        if join["state"] in ("done", "failed"):
            return {"state": "used"}
        keys = body.get("host_keys")
        if not isinstance(keys, list) or not 1 <= len(keys) <= 4 or not all(
            isinstance(k, str) and cvc.host_key_fingerprint(k) is not None for k in keys
        ):
            raise ServiceError("invalid", "主机公钥格式不对")
        keys = sorted(set(keys))
        if join["host_keys"] is not None and join["host_keys"] != keys:
            raise ServiceError("conflict", "这个加入码已经在另一台电脑上用过，请在页面上重新生成命令")
        if join["state"] == "new":
            hostname = body.get("hostname")
            clean_hostname = hostname[:64] if isinstance(hostname, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", hostname) else None
            ex_name = body.get("existing_name")
            ex_root = body.get("existing_root")
            name_diff = ex_name is not None and ex_name != join["name"]
            root_diff = ex_root is not None and ex_root != join["root"]
            if name_diff or root_diff:
                cand_name = join["name"] if ex_name is None else ex_name
                cand_root = join["root"] if ex_root is None else ex_root
                c_name, n_err = cvc.validate_source_name(cand_name)
                c_root, r_err = cvc.validate_vault_root(cand_root)
                suggested = ({"name": c_name, "root": c_root}
                             if not n_err and c_name and not r_err and c_root and ROOT_RE.fullmatch(c_root) else None)
                msg = (f"这台电脑上登记的是电脑名 {cand_name!r}、根目录 {cand_root!r}，"
                       f"和页面上填的 {join['name']!r}、{join['root']!r} 不一样。请在页面上改用电脑上的名字重新添加")
                self.store.update_join(code, state="failed", error=msg, existing=suggested,
                                       has_zfs=bool(body.get("has_zfs")), seen_host=client_ip, hostname=clean_hostname)
                raise ServiceError("conflict", msg)
            self.store.update_join(code, state="hello", host_keys=keys, has_zfs=bool(body.get("has_zfs")),
                                   seen_host=client_ip, hostname=clean_hostname)
        return {"state": "confirm", "fingerprints": [self.fingerprint(k) for k in keys]}

    def join_confirm(self, body: dict[str, Any]) -> dict[str, Any]:
        """用户在页面上确认「指纹一致」（或核对新旧指纹后确认替换）之后，才把登记请求交给宿主机。"""
        code = body.get("code")
        join = self.store.join_usable(code) if isinstance(code, str) else None
        if join is None:
            raise ServiceError("expired", "加入码不存在或已过期")
        if join["state"] != "hello":
            return self.join_view(join)
        replace = body.get("replace_host_key") is True
        changed = bool(join.get("host_key_changed"))
        if changed and not replace:
            raise ServiceError("conflict", "这台电脑的主机指纹和原来不一致，请核对新旧指纹后确认替换")
        if replace and not changed:
            raise ServiceError("invalid", "请先核对主机指纹后再确认替换")
        host = join["host"] or join["seen_host"]
        try:
            host = str(ipaddress.ip_address(host))
        except ValueError:
            raise ServiceError("invalid", "没能识别这台电脑的地址，请重新开始并手动填写 IP 地址") from None
        join_id = "join-" + secrets.token_hex(12) if replace else join["join_id"]
        req: dict[str, Any] = {"kind": "join", "join_id": join_id, "name": join["name"], "host": host,
                               "port": join["port"], "root": join["root"], "host_keys": join["host_keys"]}
        if replace:
            req["replace_host_key"] = True
            req["expected_old_fingerprints"] = list(join.get("old_fingerprints") or [])
        self.gate.post_request(req)
        return self.join_view(self.store.update_join(code, state="queued", host=host, join_id=join_id,
                                                     host_key_changed=False, old_fingerprints=[]) or join)

    def join_cancel(self, body: dict[str, Any]) -> dict[str, Any]:
        code = body.get("code")
        join = self.store.join_usable(code) if isinstance(code, str) else None
        if join is not None and join["state"] in ("new", "hello"):
            self.store.update_join(code, state="failed", error="已取消")
        return {"ok": True}

    def join_wait(self, code: str) -> dict[str, Any]:
        """电脑上的命令轮询：登记完成后拿到要写进授权文件的两把公钥（公钥，不是密钥）。"""
        join = self.store.join(code)
        if join is None:
            raise ServiceError("expired", "加入码不存在")
        view = self.join_view(join)
        if view["state"] == "ready":
            join = self.store.join(code) or join
            return {"state": "ready", **(join["result"] or {})}
        if view["state"] == "failed":
            return {"state": "failed", "error": view["error"] or "失败"}
        if view["state"] in ("expired", "done"):
            return {"state": view["state"]}
        return {"state": "confirm" if view["state"] == "hello" else view["state"]}

    def join_done(self, code: str, body: dict[str, Any]) -> dict[str, Any]:
        join = self.store.join_usable(code)
        if join is None or join["state"] != "ready":
            raise ServiceError("expired", "加入码不存在或已过期")
        steps = body.get("steps")
        clean = {str(k)[:32]: str(v)[:32] for k, v in steps.items()} if isinstance(steps, dict) and len(steps) <= 12 else None
        self.store.update_join(code, state="done", steps=clean)
        return {"state": "done"}
