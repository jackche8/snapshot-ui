"""浏览器 ↔ vault_web 的接口契约（v2 设计 §7.1）：唯一权威来源。

前端按 tests/fixtures/pve_api/*.json 接线；这些样例数据和服务端的真实响应都必须通过本模块的校验，
所以契约只在这里写一次：
  - validate_request(method, path, data)        请求（GET 的查询参数或 POST 的请求体）
  - validate_response(method, path, status, body) 响应
  - validate_fixture(fixture)                   一份样例数据（请求 + 响应）

结构用下面几个小构造器描述（obj / opt / nullable / list_of / enum），对象一律“键不多不少”。
结构之外的跨字段规则写在 _CHECKS 里。只用标准库。

错误响应统一是 {"ok": false, "error": {"code": <ERROR_STATUS 中的键>, "message": <中文>}}，
HTTP 状态码由 ERROR_STATUS 决定。电脑和同步容器产生的错误码来自 code_vault_common.LIVE_ERRORS，
这里只给它们配上状态码，不另写一份清单。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

from snapshot_ui.contract import common

FIXTURE_DIR = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "pve_api"

# ---------------------------------------------------------------- 错误码

# 电脑和同步容器产生的错误（code_vault_common.LIVE_ERRORS）对应的 HTTP 状态码
_LIVE_STATUS = {
    "offline": 503,
    "timeout": 504,
    "unreadable": 403,
    "not_found": 404,
    "outside_root": 400,
    "is_link": 400,
    "busy": 429,
}
# 页面服务自己产生的错误
_WEB_ERRORS: dict[str, tuple[int, str]] = {
    "invalid": (422, "请求的内容不正确"),
    "conflict": (409, "勾选已经在别处改过，请刷新后再保存"),
    "root_level_file": (422, "根目录下的单个文件暂不支持，请勾选所在的文件夹"),
    "last_unit": (422, "至少保留一项"),
    "nested_unit": (422, "请勾选上层文件夹"),
    "not_enrolled": (404, "没有这台电脑"),
    "unauthorized": (401, "请先登录"),
    "forbidden_origin": (403, "请求来源不对"),
    "no_route": (404, "没有这个接口"),
    "request_too_large": (413, "请求太大"),
    "internal": (500, "页面服务内部出错"),
    "host_unavailable": (502, "宿主机暂时没有响应"),
}


def _error_table() -> dict[str, tuple[int, str]]:
    live = common().LIVE_ERRORS
    if set(live) != set(_LIVE_STATUS):
        raise RuntimeError(f"LIVE_ERRORS and _LIVE_STATUS disagree: {sorted(set(live) ^ set(_LIVE_STATUS))}")
    table = {code: (_LIVE_STATUS[code], text) for code, text in live.items()}
    overlap = set(table) & set(_WEB_ERRORS)
    if overlap:
        raise RuntimeError(f"error codes defined twice: {sorted(overlap)}")
    table.update(_WEB_ERRORS)
    return table


ERRORS: dict[str, tuple[int, str]] = _error_table()
ERROR_STATUS: dict[str, int] = {code: status for code, (status, _text) in ERRORS.items()}


def error_body(code: str, message: str | None = None) -> tuple[int, dict[str, Any]]:
    """服务端构造错误响应的唯一入口：返回 (HTTP 状态码, 响应体)。"""
    status, text = ERRORS[code]
    return status, {"ok": False, "error": {"code": code, "message": message or text}}


# ---------------------------------------------------------------- 枚举和上限

COMPUTER_STATES = ("ok", "partial", "failed", "offline", "waiting", "stale")
ENTRY_TYPES = ("file", "dir", "link", "special")
EXCLUDED_BY = ("builtin", "gitignore", "dir_rule")
CHECK_STATES = ("all", "partial", "none", "blocked")
BLOCK_REASONS = ("builtin", "gitignore", "root_level_file")
SYNC_STATES = ("active", "stopped", "none")
PREVIEW_KINDS = ("text", "image", "binary", "link", "special", "sensitive", "too_large")
IMAGE_MIMES = ("image/png", "image/jpeg", "image/gif", "image/webp")
NOTICES = ("merge_gitignore", "restore_deletes", "adds_whole", "absorbs_excludes")

PAGE_SIZE = 200            # 每页最多 200 项（设计 §1）
LIST_CAP = 20_000          # 单层最多给 20,000 项，超过时 too_many=true
PREVIEW_TEXT_BYTES = 256 * 1024
PREVIEW_IMAGE_BYTES = 2 * 1024 * 1024
MAX_UNITS = 50
MAX_UNIT_RULES = 200

ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
SOURCE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")

# ---------------------------------------------------------------- 结构描述


class _Opt:
    def __init__(self, spec: Any) -> None:
        self.spec = spec


class _Nullable:
    def __init__(self, spec: Any) -> None:
        self.spec = spec


class _List:
    def __init__(self, spec: Any, max_len: int | None = None) -> None:
        self.spec, self.max_len = spec, max_len


class _Enum:
    def __init__(self, values: tuple[str, ...]) -> None:
        self.values = values


def opt(spec: Any) -> _Opt:
    return _Opt(spec)


def nullable(spec: Any) -> _Nullable:
    return _Nullable(spec)


def list_of(spec: Any, max_len: int | None = None) -> _List:
    return _List(spec, max_len)


def enum(*values: str) -> _Enum:
    return _Enum(values)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


_SCALARS: dict[str, Callable[[Any], bool]] = {
    "str": lambda v: isinstance(v, str),
    "int": lambda v: _is_int(v) and v >= 0,
    "num": lambda v: (isinstance(v, (int, float)) and not isinstance(v, bool)) and v >= 0,
    "bool": lambda v: isinstance(v, bool),
    "iso": lambda v: isinstance(v, str) and bool(ISO_RE.fullmatch(v)),
    "abs_path": lambda v: isinstance(v, str) and v.startswith("/") and "\x00" not in v and ".." not in v.split("/"),
    "source": lambda v: isinstance(v, str) and bool(SOURCE_RE.fullmatch(v)),
}


def _check(spec: Any, value: Any, where: str) -> list[str]:
    if isinstance(spec, _Nullable):
        return [] if value is None else _check(spec.spec, value, where)
    if isinstance(spec, _Enum):
        return [] if value in spec.values else [f"{where}: {value!r} is not one of {list(spec.values)}"]
    if isinstance(spec, _List):
        if not isinstance(value, list):
            return [f"{where}: expected a list"]
        if spec.max_len is not None and len(value) > spec.max_len:
            return [f"{where}: more than {spec.max_len} items"]
        errs: list[str] = []
        for i, item in enumerate(value):
            errs += _check(spec.spec, item, f"{where}[{i}]")
        return errs
    if isinstance(spec, dict):
        if not isinstance(value, dict):
            return [f"{where}: expected an object"]
        errs = []
        for key, sub in spec.items():
            if key not in value:
                if not isinstance(sub, _Opt):
                    errs.append(f"{where}: missing key {key!r}")
                continue
            errs += _check(sub.spec if isinstance(sub, _Opt) else sub, value[key], f"{where}.{key}")
        extra = sorted(set(value) - set(spec))
        if extra:
            errs.append(f"{where}: unknown keys {extra}")
        return errs
    if isinstance(spec, str):
        return [] if _SCALARS[spec](value) else [f"{where}: {value!r} is not a valid {spec}"]
    raise TypeError(f"bad spec at {where}: {spec!r}")


# ---------------------------------------------------------------- 各接口的结构

SELECTION = {
    "globals": {"exclude": list_of("str", MAX_UNIT_RULES), "keep_env": "bool", "respect_gitignore": "bool"},
    "units": list_of(
        {"path": "abs_path", "include": nullable(list_of("str", MAX_UNIT_RULES)), "exclude": list_of("str", MAX_UNIT_RULES)},
        MAX_UNITS,
    ),
}

COMPUTER = {
    "name": "source",
    "online": "bool",
    "state": enum(*COMPUTER_STATES),
    "reason": nullable("str"),
    "last_backup": nullable("iso"),
    "next_round": nullable("iso"),
    "roots": list_of("abs_path", 1),  # 第一期每台电脑一个根目录（设计 §3）
    "selection": {
        "revision": "int",
        "applied_revision": nullable("int"),
        "pending_revision": nullable("int"),
        "items": "int",
        "bytes": nullable("int"),
        "files": nullable("int"),
        "stats_at": nullable("iso"),
        "pending_items": "int",
    },
    "vault_usage": {"used": nullable("int"), "quota": nullable("int"), "percent": nullable("num"), "warn": "bool", "stopped": "bool"},
}

ENTRY = {
    "name": "str",
    "type": enum(*ENTRY_TYPES),
    "size": nullable("int"),
    "mtime": nullable("iso"),
    "link_target": opt("str"),
    "unreadable": "bool",
    "sensitive": "bool",
    "excluded": nullable({"by": enum(*EXCLUDED_BY), "rule": opt("str")}),
    "check": enum(*CHECK_STATES),
    "block_reason": opt(enum(*BLOCK_REASONS)),
    "sync_state": enum(*SYNC_STATES),
    "stats": opt({"bytes": "int", "files": "int", "at": "iso"}),
}

LIVE_LS_QUERY = {"source": "source", "root": "str", "path": "str", "cursor": opt("str")}
LIVE_LS = {
    "path": "str",
    "entries": list_of(ENTRY, PAGE_SIZE),
    "next_cursor": nullable("str"),
    "total": "int",
    "too_many": "bool",
}

PREVIEW_QUERY = {"source": "source", "root": "str", "path": "str"}
PREVIEW = {
    "kind": enum(*PREVIEW_KINDS),
    "size": nullable("int"),
    "mtime": nullable("iso"),
    "text": opt("str"),
    "mime": opt(enum(*IMAGE_MIMES)),
    "data_b64": opt("str"),
}

SELECTION_QUERY = {"source": "source"}
SELECTION_GET = {
    "revision": "int",
    "applied_revision": nullable("int"),
    "selection": SELECTION,
    "updated_at": nullable("iso"),
}
SELECTION_POST_BODY = {"source": "source", "base_revision": "int", "selection": SELECTION, "dry_run": opt("bool")}
SELECTION_POST = {"revision": nullable("int"), "applies_at": nullable("iso"), "notices": list_of(enum(*NOTICES))}

ERROR = {"ok": "bool", "error": {"code": enum(*ERRORS), "message": "str"}}

REQUESTS: dict[tuple[str, str], Any] = {
    ("GET", "/api/overview"): {},
    ("GET", "/api/live/ls"): LIVE_LS_QUERY,
    ("GET", "/api/live/preview"): PREVIEW_QUERY,
    ("GET", "/api/selection"): SELECTION_QUERY,
    ("POST", "/api/selection"): SELECTION_POST_BODY,
}
RESPONSES: dict[tuple[str, str], Any] = {
    ("GET", "/api/overview"): {"computers": list_of(COMPUTER)},
    ("GET", "/api/live/ls"): LIVE_LS,
    ("GET", "/api/live/preview"): PREVIEW,
    ("GET", "/api/selection"): SELECTION_GET,
    ("POST", "/api/selection"): SELECTION_POST,
}

# ---------------------------------------------------------------- 跨字段规则


def _check_selection(sel: Any, where: str) -> list[str]:
    """规范形只存原名（设计 §4.1，B3a）：相对于单元、不带开头的 /、不转义；include 只有一层。"""
    errs: list[str] = []
    if not isinstance(sel, dict):
        return errs
    for i, pat in enumerate(sel.get("globals", {}).get("exclude", []) or []):
        if isinstance(pat, str) and pat.startswith("/"):
            errs.append(f"{where}.globals.exclude[{i}]: anchored global exclude is not allowed")
    paths: list[str] = []
    for i, unit in enumerate(sel.get("units", []) or []):
        if not isinstance(unit, dict):
            continue
        at = f"{where}.units[{i}]"
        path = unit.get("path")
        if isinstance(path, str):
            paths.append(path.rstrip("/"))
        include = unit.get("include")
        if isinstance(include, list):
            if not include:
                errs.append(f"{at}.include: empty include list (remove the unit instead)")
            for j, name in enumerate(include):
                if not isinstance(name, str) or not name or name.startswith("/") or "/" in name.rstrip("/"):
                    errs.append(f"{at}.include[{j}]: must be one top-level name, got {name!r}")
        for j, rel in enumerate(unit.get("exclude", []) or []):
            if not isinstance(rel, str) or not rel or rel.startswith("/") or ".." in rel.split("/"):
                errs.append(f"{at}.exclude[{j}]: must be a raw path relative to the unit, got {rel!r}")
    for a in paths:
        for b in paths:
            if a != b and b.startswith(a + "/"):
                errs.append(f"{where}.units: {a} and {b} overlap")
    if len(set(paths)) != len(paths):
        errs.append(f"{where}.units: duplicate unit path")
    return errs


def _check_ls(body: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    entries = body.get("entries") or []
    if body.get("total", 0) < len(entries):
        errs.append("total is smaller than the number of entries")
    if body.get("too_many") and body.get("total") != LIST_CAP:
        errs.append(f"too_many=true requires total == {LIST_CAP}")
    if not body.get("too_many") and body.get("total", 0) > LIST_CAP:
        errs.append(f"total above {LIST_CAP} requires too_many=true")
    for i, e in enumerate(entries):
        at = f"entries[{i}]"
        if (e.get("type") == "link") != ("link_target" in e):
            errs.append(f"{at}: link_target is present exactly when type is link")
        check, reason, excl = e.get("check"), e.get("block_reason"), e.get("excluded")
        if (check == "blocked") != (reason is not None):
            errs.append(f"{at}: block_reason is present exactly when check is blocked")
        if reason in ("builtin", "gitignore") and (excl or {}).get("by") != reason:
            errs.append(f"{at}: block_reason {reason} must match excluded.by")
        if excl and excl.get("by") == "dir_rule" and check != "none":
            errs.append(f"{at}: an item excluded by the user's own rule is unchecked (check none)")
        if "stats" in e and check not in ("all", "partial"):
            errs.append(f"{at}: stats are only shown for checked items")
        if e.get("type") == "dir" and e.get("size") is not None:
            errs.append(f"{at}: directory size comes from stats, size must be null")
    names = [e.get("name") for e in entries]
    if len(set(names)) != len(names):
        errs.append("duplicate entry names")
    return errs


def _check_preview(body: dict[str, Any]) -> list[str]:
    kind = body.get("kind")
    has_text, has_img = "text" in body, ("data_b64" in body or "mime" in body)
    if kind == "text":
        if not has_text or has_img:
            return ["kind text carries text and nothing else"]
        if len(body["text"].encode("utf-8")) > PREVIEW_TEXT_BYTES:
            return [f"text preview exceeds {PREVIEW_TEXT_BYTES} bytes"]
        return []
    if kind == "image":
        if has_text or "data_b64" not in body or "mime" not in body:
            return ["kind image carries mime and data_b64 and nothing else"]
        if len(body["data_b64"]) > (PREVIEW_IMAGE_BYTES * 4) // 3 + 4:
            return [f"image preview exceeds {PREVIEW_IMAGE_BYTES} bytes"]
        return []
    if has_text or has_img:
        return [f"kind {kind} carries no content"]
    return []


def _check_selection_post(body: dict[str, Any], request: dict[str, Any] | None) -> list[str]:
    dry = bool((request or {}).get("dry_run"))
    if dry and (body.get("revision") is not None or body.get("applies_at") is not None):
        return ["a dry run saves nothing: revision and applies_at are null"]
    if request is not None and not dry and (body.get("revision") is None or body.get("applies_at") is None):
        return ["a real save returns the new revision and applies_at"]
    if request is not None and not dry and body.get("revision") != request.get("base_revision", -1) + 1:
        return ["a real save returns base_revision + 1"]
    return []


# ---------------------------------------------------------------- 对外函数


def validate_request(method: str, path: str, data: Any) -> list[str]:
    spec = REQUESTS.get((method, path))
    if spec is None:
        return [f"unknown endpoint {method} {path}"]
    errs = _check(spec, data, "request")
    if (method, path) == ("POST", "/api/selection") and not errs:
        errs += _check_selection(data["selection"], "request.selection")
    return errs


def validate_response(method: str, path: str, status: int, body: Any, request: Any = None) -> list[str]:
    if (method, path) not in RESPONSES:
        return [f"unknown endpoint {method} {path}"]
    if status != 200:
        if not isinstance(body, dict) or body.get("ok") is not False:
            return ["error response must be {ok:false, error:{code, message}}"]
        errs = _check(ERROR, body, "response")
        if errs:
            return errs
        code = body["error"]["code"]
        if ERROR_STATUS.get(code) != status:
            errs.append(f"error code {code} goes with HTTP {ERROR_STATUS.get(code)}, not {status}")
        return errs
    errs = _check(RESPONSES[(method, path)], body, "response")
    if errs:
        return errs
    if path == "/api/live/ls":
        errs += _check_ls(body)
    elif path == "/api/live/preview":
        errs += _check_preview(body)
    elif path == "/api/selection" and method == "GET":
        errs += _check_selection(body["selection"], "response.selection")
    elif path == "/api/selection" and method == "POST":
        errs += _check_selection_post(body, request)
    return errs


FIXTURE_KEYS = {"name", "states", "note", "request", "response"}


def validate_fixture(fx: Any) -> list[str]:
    """一份样例数据：{name, states:[...], note, request:{method, path, query|body}, response:{status, delay_ms, body}}。
    delay_ms 只给前端的假服务用，用来演示「读取中」。"""
    if not isinstance(fx, dict) or set(fx) != FIXTURE_KEYS:
        return [f"fixture must have exactly the keys {sorted(FIXTURE_KEYS)}"]
    req, resp = fx["request"], fx["response"]
    if not isinstance(fx["states"], list) or not fx["states"] or not all(isinstance(s, str) for s in fx["states"]):
        return ["states must be a non-empty list of strings"]
    if not isinstance(req, dict) or not isinstance(resp, dict):
        return ["request and response must be objects"]
    method, path = req.get("method"), req.get("path")
    data_key = "body" if method == "POST" else "query"
    if set(req) != {"method", "path", data_key}:
        return [f"request must have exactly method, path, {data_key}"]
    if set(resp) != {"status", "delay_ms", "body"} or not _is_int(resp["status"]) or not _is_int(resp["delay_ms"]):
        return ["response must have exactly status, delay_ms (ints) and body"]
    errs = [f"request: {e}" for e in validate_request(method, path, req[data_key])]
    errs += [f"response: {e}" for e in validate_response(method, path, resp["status"], resp["body"],
                                                        req[data_key] if method == "POST" else None)]
    return errs


def load_fixtures(directory: Path = FIXTURE_DIR) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for path in sorted(directory.glob("*.json")):
        out[path.stem] = json.loads(path.read_text(encoding="utf-8"))
    return out
