"""浏览器 ↔ vault_web 的接口契约（v2 设计 §7.1）：唯一权威来源，页面用到的全部接口都在 REQUESTS 里。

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

两类时间：v2 新接口（总览、实时浏览、勾选）用 ISO 字符串；历史类接口（时间点、历史列表和预览、版本、
找回命令、添加电脑）沿用 A 版的 Unix 秒（epoch），成功时的响应结构也是 A 版原样。

/api/file 返回的是文件本身。样例里它的 body 写成 {content_type, filename, data_b64}，
假服务把 data_b64 解码后按 content_type 原样返回；真实服务出错时仍是上面的 JSON 错误格式。

勾选只在这里检查结构（键、类型、数量上限，上限取自 common）。是否合法、规范形是什么，只由
common.canonical_selection 判断（第一批审查 B10）：规范形里每个列表按码点排好序、不重复，单元按 path
排序，同一份勾选只有一种写法；服务端保存时用它，样例测试也用它（tests/test_pve_api_contract.py）。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

from .common import cvc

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
    "unsupported_name": 422,
    "too_complex": 422,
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
    "wrong_password": (401, "密码不对"),
    "wrong_current_password": (403, "现在的密码不对"),
    "too_many_requests": (429, "请求太多，请稍后再试"),
    "expired": (410, "已经过期，请在页面上重新开始"),
    # 说明换成具体原因；不知道这台电脑的根目录时（总览 roots 为空）是 common.NO_ROOT_TEXT，
    # 实时列表、预览、读取和保存勾选、立即备份都用它
    "host_refused": (422, "PVE 没有接受这个请求"),
    "nothing_selected": (409, "还没有勾选要备份的内容"),
    "sensitive": (403, "敏感文件不在浏览器里显示或下载。需要时请用「找回」生成命令，在电脑上恢复"),
    "accepted_pending": (202, "已提交，PVE 还没有处理完，稍后刷新页面查看"),
    # 勾选保存后太大（宿主机读不了），或这次改动的回答太大（gate 传不回页面）：试算和保存同一个码，旧勾选不变（审查 B5）
    "selection_too_large": (413, "这次勾选或改动太大，没有保存；请分几次修改"),
}


def _error_table() -> dict[str, tuple[int, str]]:
    live = cvc.LIVE_ERRORS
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


def error_body(code: str, message: str | None = None, request_id: str | None = None) -> tuple[int, dict[str, Any]]:
    """服务端构造错误响应的唯一入口：返回 (HTTP 状态码, 响应体)。request_id 只有正式保存勾选没等到结果时（202）才带：
    宿主机给这次提交的编号，页面凭它问结果（GET /api/selection/result）。"""
    status, text = ERRORS[code]
    body: dict[str, Any] = {"ok": False, "error": {"code": code, "message": message or text}}
    return status, body if request_id is None else {**body, "request_id": request_id}


# ---------------------------------------------------------------- 枚举和上限

COMPUTER_STATES = ("ok", "partial", "failed", "offline", "waiting", "stale", "empty")
COMPUTER_ERROR_CODES = ("offline", *cvc.SYNC_ERROR_CODES)
ENTRY_TYPES = ("file", "dir", "link", "special")
EXCLUDED_BY = ("builtin", "gitignore", "dir_rule")
CHECK_STATES = ("all", "partial", "none", "blocked")
BLOCK_REASONS = ("builtin", "gitignore", "root_level_file")
SYNC_STATES = ("active", "stopped", "none")
PREVIEW_KINDS = cvc.LIVE_PREVIEW_KINDS                              # 审查 N3：取自 common
IMAGE_MIMES = tuple(dict.fromkeys(cvc.LIVE_IMAGE_TYPES.values()))   # 容器按扩展名给出的类型（审查 N3：取自 common）
NOTICES = ("merge_gitignore", "restore_deletes", "adds_whole", "absorbs_excludes")
NOTICES_WITH_AFFECTED = ("merge_gitignore", "absorbs_excludes")  # 这两种提示还要列出受影响的原单元
HISTORY_TYPES = ("file", "dir", "link", "other")                  # A 版 code-vault-gate entry_kind
HISTORY_PREVIEW_KINDS = ("text", "image", "binary", "sensitive")
HISTORY_CHANGE_OPS = ("add", "mod", "del", "rename")
HISTORY_ROUND_STATUS = ("ok", "unknown")
JOIN_STATES = ("new", "hello", "queued", "ready", "done", "failed", "expired")

# 实时浏览的上限只在 common 里定义一次（容器端 browse 用同一份；审查 N3）
PAGE_SIZE = cvc.LIVE_PAGE_SIZE                    # 每页最多 200 项（设计 §1）
LIST_CAP = cvc.LIVE_LIST_CAP                      # 单层最多给 20,000 项，超过时 too_many=true
PREVIEW_TEXT_BYTES = cvc.LIVE_PREVIEW_TEXT_BYTES
PREVIEW_IMAGE_BYTES = cvc.LIVE_PREVIEW_IMAGE_BYTES
MAX_UNITS = cvc.VAULT_MAX_DIRS
MAX_UNIT_RULES = cvc.MAX_UNIT_RULES
HISTORY_LIST_CAP = 5000    # A 版 code-vault-gate MAX_LIST_ENTRIES，超过时 truncated=true
HISTORY_ROUND_CAP = 50     # 每轮改动列表最多返回 50 条，超出标 truncated=true 并给 total
HISTORY_PAGE_LIMIT = 50    # 每页最多返回 50 轮（默认 20）

ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
SOURCE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
JOIN_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")  # 与 vault_web.server.CODE_RE 相同
HISTORY_LIMIT_RE = re.compile(r"^(?:[1-9]|[1-4][0-9]|50)$")

# ---------------------------------------------------------------- 结构描述


class _Opt:
    def __init__(self, spec: Any) -> None:
        self.spec = spec


class _Nullable:
    def __init__(self, spec: Any) -> None:
        self.spec = spec


class _List:
    def __init__(self, spec: Any, max_len: int | None = None, min_len: int = 0) -> None:
        self.spec, self.max_len, self.min_len = spec, max_len, min_len


class _Enum:
    def __init__(self, values: tuple[str, ...]) -> None:
        self.values = values


class _Map:
    def __init__(self, spec: Any, max_len: int) -> None:
        self.spec, self.max_len = spec, max_len


def opt(spec: Any) -> _Opt:
    return _Opt(spec)


def nullable(spec: Any) -> _Nullable:
    return _Nullable(spec)


def list_of(spec: Any, max_len: int | None = None, min_len: int = 0) -> _List:
    return _List(spec, max_len, min_len)


def enum(*values: str) -> _Enum:
    return _Enum(values)


def map_of(spec: Any, max_len: int) -> _Map:
    """键是字符串、值都符合 spec 的对象（键不固定）。"""
    return _Map(spec, max_len)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_snap(v: Any) -> bool:
    return isinstance(v, str) and bool(cvc.SNAP_NAME_UTC_RE.fullmatch(v) or cvc.SNAP_NAME_LEGACY_RE.fullmatch(v))


_SCALARS: dict[str, Callable[[Any], bool]] = {
    "str": lambda v: isinstance(v, str),
    "true": lambda v: v is True,
    "false": lambda v: v is False,
    "epoch": lambda v: _is_int(v) and v >= 0,
    "snap": _is_snap,
    "join_code": lambda v: isinstance(v, str) and bool(JOIN_CODE_RE.fullmatch(v)),
    "int": lambda v: _is_int(v) and v >= 0,
    "num": lambda v: (isinstance(v, (int, float)) and not isinstance(v, bool)) and v >= 0,
    "bool": lambda v: isinstance(v, bool),
    "iso": lambda v: isinstance(v, str) and bool(ISO_RE.fullmatch(v)),
    "abs_path": lambda v: isinstance(v, str) and v.startswith("/") and "\x00" not in v and ".." not in v.split("/"),
    "source": lambda v: isinstance(v, str) and bool(SOURCE_RE.fullmatch(v)),
    "request_id": lambda v: isinstance(v, str) and bool(cvc.REQUEST_ID_RE.fullmatch(v)),
    "history_limit": lambda v: isinstance(v, str) and bool(HISTORY_LIMIT_RE.fullmatch(v)),
}


def _check(spec: Any, value: Any, where: str) -> list[str]:
    if isinstance(spec, _Nullable):
        return [] if value is None else _check(spec.spec, value, where)
    if isinstance(spec, _Enum):
        return [] if value in spec.values else [f"{where}: {value!r} is not one of {list(spec.values)}"]
    if isinstance(spec, _Map):
        if not isinstance(value, dict):
            return [f"{where}: expected an object"]
        if len(value) > spec.max_len:
            return [f"{where}: more than {spec.max_len} keys"]
        errs = []
        for key, item in value.items():
            errs += _check(spec.spec, item, f"{where}.{key}")
        return errs
    if isinstance(spec, _List):
        if not isinstance(value, list):
            return [f"{where}: expected a list"]
        if spec.max_len is not None and len(value) > spec.max_len:
            return [f"{where}: more than {spec.max_len} items"]
        if len(value) < spec.min_len:
            return [f"{where}: fewer than {spec.min_len} items" if value else f"{where}: must not be empty"]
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
    "globals": {"exclude": list_of("str", cvc.VAULT_MAX_EXCLUDES), "keep_env": "bool", "respect_gitignore": "bool"},
    "units": list_of(
        {"path": "abs_path", "include": nullable(list_of("str", MAX_UNIT_RULES)), "exclude": list_of("str", MAX_UNIT_RULES)},
        MAX_UNITS,
    ),
}

STALE_ALERT_SECONDS = 24 * 3600
STALE_ALERT = {
    "last_success": nullable("iso"),
    "last_error": nullable("str"),
}

COMPUTER = {
    "name": "source",
    "online": "bool",
    "state": enum(*COMPUTER_STATES),
    "reason": nullable("str"),
    "last_backup": nullable("iso"),
    # 不预测下一轮的时间（主管裁决「页面是否承诺生效时间」：第一期不预测）：勾选是否已经生效看 selection 的
    # pending_revision 和 applied_revision
    # 第一期每台电脑正好一个根目录（设计 §3）；不知道根目录时为空，只和 state failed 一起（_check_overview；
    # 离线优先，离线时也可以为空），这时实时浏览、勾选（读取、试算、保存：不入队）、立即备份、时间点列表和历史接口
    # 都是 host_refused，不拿 "/" 顶替（审查 st3r T2、N9）
    "roots": list_of("abs_path", 1),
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
    "last_seen": nullable("iso"),          # 最后一次连上这台电脑的时间（离线时页面显示「最后在线」）
    "every_minutes": nullable("int"),      # 备份间隔（分钟），取自最近一轮；还没有轮次、或那一轮没取到电脑的设置时为 null
    "backup_requested": "bool",            # 页面请求的「立即备份」还没被宿主机处理（A 版规则，最多显示一小时）
    "error_code": nullable(enum(*COMPUTER_ERROR_CODES)),  # 结构化故障码（offline 或同步容器码表），用于区分提示
    "port": nullable("int"),               # 这台电脑的 SSH 端口（来自加入记录，供卡片生成修复命令）
    "stale_alert": nullable(STALE_ALERT),  # 超过 24 小时没有成功的一轮时给出提醒（最后成功时间、最近一次失败原因），否则为 null
}
# retention：保留规则只有一条、写死在宿主机的程序里（common.RETENTION_TEXT），页面原样显示，不能修改（_check_overview）
OVERVIEW = {"now": "iso", "retention": "str", "computers": list_of(COMPUTER)}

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
    # 这一页 stopped 和 none 的标注是否都确实问过最新的时间点：历史读不了、或者历史列表被截断而这一页有名字没
    # 列到时为 false，页面提示「历史标注不完整」（这些项按 none 显示）。实时列表本身不受影响（审查 st3 B1、N1）
    "history_complete": "bool",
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
# 保存前要提示的事项：path 是被勾选、恢复或加入的那一项；affected 是被吸收或合并的原单元（只有两种提示带）
NOTICE = {"code": enum(*NOTICES), "path": "abs_path", "affected": list_of("abs_path", MAX_UNITS)}
# selection：common.canonical_selection 给出的规范形（试算和正式保存都返回）。页面以它为准，和本地草稿不同时提示用户
# widened：common.selection_widened(已保存, selection)，可能备份已保存的勾选没有备份的内容的位置（决策 #20、#21），
#   排好序、互不包含、都在 selection 的单元里；页面逐条列出。新的单元路径整个算（父级 .gitignore 和锚定在原单元根上的
#   规则不再生效），include 新加的顶层项也算（它越过 .gitignore 和全局排除）；全局规则放宽或还没保存过时是每个单元
# widens：widened 不为空。页面在电脑离线时拦下 widens=true 的保存（离线只允许缩小范围），试算之后电脑才离线也一样
# narrowed：common.selection_narrowed(已保存, selection)，不再备份内容的位置（只给用户看，按结构精确判断，不保守），
#   排好序、互不包含；位置是差异开始的地方（取消 projects、改勾 projects/app：narrowed 是 projects，widened 是 projects/app）。
#   全局规则收紧时是两份都有的每个单元；还没保存过时为空
SELECTION_POST = {"revision": nullable("int"), "notices": list_of(NOTICE), "selection": SELECTION,
                  "widened": list_of("abs_path"), "widens": "bool", "narrowed": list_of("abs_path")}
# 一次正式保存的结果（POST /api/selection 没等到结果、回答 202 时给了 request_id，页面凭它来问）。这个接口回答 200
# 就是这次提交确定的状态；其它状态码只表示「这次没问到」（页面继续等），所以提交被拒绝也写在 200 里，不和查询失败混在一起：
#   pending：还在 PVE 的队列里；saved：保存了，saved 就是保存当时该给的回答（revision 是新的修订号）；
#   refused：PVE 拒绝了，refused 是保存当时该给的错误码和说明；unknown：PVE 上没有这次提交的记录（结果只留一天，
#   或者这个编号不是一次正式保存）
SELECTION_RESULT_STATES = ("pending", "saved", "refused", "unknown")
SELECTION_RESULT = {"state": enum(*SELECTION_RESULT_STATES), "saved": nullable(SELECTION_POST),
                    "refused": nullable({"code": enum(*ERRORS), "message": "str"})}

# ---- 历史类接口（A 版原样，ls 每项加 sync_state）
SOURCE_QUERY = {"source": "source"}
SNAPSHOTS = {"snapshots": list_of({"name": "snap", "time": nullable("epoch"), "complete": nullable("bool")})}
HISTORY_QUERY = {"source": "source", "snap": "snap", "path": "abs_path"}
# sensitive：common.history_entry_sensitive（不是文件夹、名字在敏感名单里），页面不用先请求预览才知道
HISTORY_ENTRY = {"name": "str", "type": enum(*HISTORY_TYPES), "size": nullable("int"), "mtime": "epoch",
                 "sync_state": enum(*SYNC_STATES), "sensitive": "bool"}
HISTORY_LS = {"path": "abs_path", "entries": list_of(HISTORY_ENTRY, HISTORY_LIST_CAP), "truncated": "bool"}
HISTORY_PREVIEW = {"path": "abs_path", "size": "int", "mtime": "epoch", "kind": enum(*HISTORY_PREVIEW_KINDS),
                   "text": opt("str"), "truncated": opt("bool")}
VERSIONS_QUERY = {"source": "source", "path": "abs_path"}
VERSIONS = {"path": "abs_path", "versions": list_of({"snap": "snap", "time": nullable("epoch"), "type": enum(*HISTORY_TYPES),
                                                     "size": nullable("int"), "mtime": "epoch", "changed": "bool"})}
# 文件夹更改记录（zfs diff 比较相邻快照）：只返回有改动的轮次以及算不出来的「未知」轮次，不把失败当成无改动
FOLDER_HISTORY_QUERY = {"source": "source", "path": "abs_path", "before": opt("snap"), "limit": opt("history_limit")}
HISTORY_CHANGE = {"path": "str", "op": enum(*HISTORY_CHANGE_OPS), "old_path": opt("str"), "sensitive": "bool"}
HISTORY_ROUND = {
    "snap": "snap",
    "prev_snap": "snap",
    "time": nullable("epoch"),
    "at": nullable("iso"),
    "status": enum(*HISTORY_ROUND_STATUS),
    "reason": opt("str"),
    "total": nullable("int"),
    "truncated": "bool",
    "changes": list_of(HISTORY_CHANGE, HISTORY_ROUND_CAP),
}
FOLDER_HISTORY = {
    "path": "abs_path",
    "rounds": list_of(HISTORY_ROUND, HISTORY_PAGE_LIMIT),
    "scanned": "int",
    "has_more": "bool",
    "next_before": nullable("snap"),
}
FILE_QUERY = {"source": "source", "snap": "snap", "path": "abs_path", "inline": opt(enum("1"))}
FILE = {"content_type": "str", "filename": "str", "data_b64": "str"}  # 只在样例里这样写，见模块说明
RESTORE_COMMAND = {"command": "str", "expires": "epoch", "note": "str"}
BACKUP_NOW = {"ok": "true", "note": "str"}
OK = {"ok": "true"}

# ---- 登录、改密码、移除电脑和添加电脑
SESSION = {"logged_in": "bool", "password_set": "bool"}
PASSWORD_BODY = {"current": "str", "new": "str"}
PASSWORD_OK = {"ok": "true", "note": "str"}
REMOVE_BODY = {"source": "source", "confirm": "str"}
REMOVE_OK = {"ok": "true", "source": "source", "archived_dataset": "str", "uninstall": "str", "note": "str"}
REMOVE_RESULT_STATES = ("pending", "done", "refused", "unknown")
REMOVE_RESULT = {"state": enum(*REMOVE_RESULT_STATES), "result": nullable(REMOVE_OK),
                 "refused": nullable({"code": enum(*ERRORS), "message": "str"})}
JOIN_START_BODY = {"name": "str", "root": "str", "host": nullable("str"), "port": "int"}
JOIN_CODE = {"code": "join_code"}
JOIN_CONFIRM_BODY = {"code": "join_code", "replace_host_key": opt("bool")}
JOIN_EXISTING = {"name": "source", "root": "abs_path"}
JOIN_VIEW = {
    "code": "join_code", "state": enum(*JOIN_STATES), "name": "source", "root": "abs_path", "port": "int",
    "host": nullable("str"), "expires": "epoch", "fingerprints": list_of("str", 4),
    "old_fingerprints": list_of("str", 8), "host_key_changed": "bool",
    "has_zfs": nullable("bool"), "hostname": nullable("str"), "steps": nullable(map_of("str", 12)),
    "error": nullable("str"), "already_registered": "bool", "existing": nullable(JOIN_EXISTING),
}
JOIN_START = {**JOIN_VIEW, "command": "str", "uninstall": "str"}

ERROR = {"ok": "false", "error": {"code": enum(*ERRORS), "message": "str"}}

# 页面用到的全部接口：(方法, 路径) → 请求结构（GET 的查询参数或 POST 的请求体）、响应结构
ENDPOINTS: dict[tuple[str, str], tuple[Any, Any]] = {
    ("GET", "/api/overview"): ({}, OVERVIEW),
    ("GET", "/api/live/ls"): (LIVE_LS_QUERY, LIVE_LS),
    ("GET", "/api/live/preview"): (PREVIEW_QUERY, PREVIEW),
    ("GET", "/api/selection"): (SELECTION_QUERY, SELECTION_GET),
    ("POST", "/api/selection"): (SELECTION_POST_BODY, SELECTION_POST),
    ("GET", "/api/selection/result"): ({"id": "request_id"}, SELECTION_RESULT),
    ("GET", "/api/snapshots"): (SOURCE_QUERY, SNAPSHOTS),
    ("GET", "/api/ls"): (HISTORY_QUERY, HISTORY_LS),
    ("GET", "/api/preview"): (HISTORY_QUERY, HISTORY_PREVIEW),
    ("GET", "/api/versions"): (VERSIONS_QUERY, VERSIONS),
    ("GET", "/api/history"): (FOLDER_HISTORY_QUERY, FOLDER_HISTORY),
    ("GET", "/api/file"): (FILE_QUERY, FILE),
    ("POST", "/api/restore-command"): (HISTORY_QUERY, RESTORE_COMMAND),
    ("POST", "/api/backup-now"): (SOURCE_QUERY, BACKUP_NOW),
    ("GET", "/api/session"): ({}, SESSION),
    ("POST", "/api/login"): ({"password": "str"}, OK),
    ("POST", "/api/password"): (PASSWORD_BODY, PASSWORD_OK),
    ("POST", "/api/logout"): ({}, OK),
    ("POST", "/api/remove"): (REMOVE_BODY, REMOVE_OK),
    ("GET", "/api/remove/result"): ({"id": "request_id"}, REMOVE_RESULT),
    ("POST", "/api/join"): (JOIN_START_BODY, JOIN_START),
    ("GET", "/api/join"): (JOIN_CODE, JOIN_VIEW),
    ("POST", "/api/join/confirm"): (JOIN_CONFIRM_BODY, JOIN_VIEW),
    ("POST", "/api/join/cancel"): (JOIN_CODE, OK),
}
REQUESTS: dict[tuple[str, str], Any] = {k: req for k, (req, _resp) in ENDPOINTS.items()}
RESPONSES: dict[tuple[str, str], Any] = {k: resp for k, (_req, resp) in ENDPOINTS.items()}

# ---------------------------------------------------------------- 跨字段规则


def _iso_epoch(raw: str | None) -> int | None:
    if not isinstance(raw, str):
        return None
    dt = cvc.parse_iso_utc(raw)
    return None if dt is None else int(dt.timestamp())


def _check_stale_alerts(body: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    now_ts = _iso_epoch(body["now"])
    for i, c in enumerate(body["computers"]):
        at = f"computers[{i}]"
        alert = c["stale_alert"]
        last_ts = _iso_epoch(c["last_backup"])
        if alert is not None:
            if c["state"] == "empty":
                errs.append(f"{at}: state empty has no stale_alert")
            if alert["last_success"] != c["last_backup"]:
                errs.append(f"{at}: stale_alert.last_success must match last_backup")
            if last_ts is not None and now_ts is not None and now_ts - last_ts <= STALE_ALERT_SECONDS:
                errs.append(f"{at}: stale_alert with last_success requires more than 24 hours since last_backup")
            if alert["last_error"] == "":
                errs.append(f"{at}: stale_alert.last_error must be non-empty or null")
        elif c["state"] != "empty" and last_ts is not None and now_ts is not None and now_ts - last_ts > STALE_ALERT_SECONDS:
            errs.append(f"{at}: missing stale_alert when more than 24 hours since last_backup")
    return errs


def _check_overview(body: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    if body["retention"] != cvc.RETENTION_TEXT:
        errs.append("retention must be the host's one rule (common.RETENTION_TEXT)")
    names = [c["name"] for c in body["computers"]]
    if len(set(names)) != len(names):
        errs.append("duplicate computer names")
    for i, c in enumerate(body["computers"]):
        at = f"computers[{i}]"
        if (c["state"] == "offline") != (c["online"] is False):
            errs.append(f"{at}: state offline goes with online=false and only with it")
        if not c["roots"] and c["state"] not in ("failed", "offline"):
            errs.append(f"{at}: roots may be empty only when the state is failed or offline (the root is not known)")
        if c["state"] == "empty" and (c["selection"]["items"] or c["selection"]["pending_items"]):
            errs.append(f"{at}: state empty means nothing is selected")
        if c["vault_usage"]["stopped"] and not c["vault_usage"]["warn"]:
            errs.append(f"{at}: a stopped vault is also a warning")
        if (c["error_code"] == "offline") != (c["state"] == "offline"):
            errs.append(f"{at}: error_code offline goes with state offline and only with it")
        if c["error_code"] is not None and c["error_code"] != "offline" and c["state"] != "failed":
            errs.append(f"{at}: non-offline error_code is only reported when state is failed")
        if c["port"] is not None and not 1 <= c["port"] <= 65535:
            errs.append(f"{at}: port must be in 1..65535")
    return errs + _check_stale_alerts(body)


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


def _check_history_ls(body: dict[str, Any]) -> list[str]:
    errs = [f"entries[{i}]: directory size must be null" for i, e in enumerate(body["entries"])
            if e["type"] == "dir" and e["size"] is not None]
    names = [e["name"] for e in body["entries"]]
    return errs + (["duplicate entry names"] if len(set(names)) != len(names) else [])


def _check_history_preview(body: dict[str, Any]) -> list[str]:
    if (body["kind"] == "text") != ("text" in body) or ("text" in body) != ("truncated" in body):
        return ["text and truncated are present exactly when kind is text"]
    return []


def _valid_rel_change_path(p: str) -> bool:
    return bool(p) and not p.startswith("/") and not p.endswith("/") and "\x00" not in p and ".." not in p.split("/")


def _check_folder_history(body: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    rounds = body["rounds"]
    if len(rounds) > body["scanned"]:
        errs.append("rounds count exceeds scanned count")
    if body["has_more"] is not (body["next_before"] is not None):
        errs.append("next_before is given exactly when has_more is true")
    snaps = [r["snap"] for r in rounds]
    if len(set(snaps)) != len(snaps):
        errs.append("duplicate round snaps")
    for i, r in enumerate(rounds):
        at = f"rounds[{i}]"
        if r["snap"] == r["prev_snap"]:
            errs.append(f"{at}: snap and prev_snap must differ")
        if (r["time"] is None) != (r["at"] is None):
            errs.append(f"{at}: time and at must both be present or both null")
        if r["status"] == "unknown":
            if "reason" not in r or not r["reason"]:
                errs.append(f"{at}: unknown round requires a non-empty reason")
            if r["total"] is not None or r["changes"] or r["truncated"]:
                errs.append(f"{at}: unknown round has total=null, changes=[], truncated=false")
            continue
        if "reason" in r:
            errs.append(f"{at}: ok round carries no reason")
        if r["total"] is None or r["total"] <= 0:
            errs.append(f"{at}: ok round must report at least one change (total > 0)")
        elif r["truncated"] is not (len(r["changes"]) < r["total"]):
            errs.append(f"{at}: truncated must be true iff len(changes) < total")
        elif r["truncated"] and len(r["changes"]) != HISTORY_ROUND_CAP:
            errs.append(f"{at}: truncated round must carry exactly {HISTORY_ROUND_CAP} changes")
        for j, c in enumerate(r["changes"]):
            cat = f"{at}.changes[{j}]"
            if not _valid_rel_change_path(c["path"]):
                errs.append(f"{cat}: invalid relative path {c['path']!r}")
            if (c["op"] == "rename") != ("old_path" in c):
                errs.append(f"{cat}: old_path is present exactly when op is rename")
            elif "old_path" in c and not _valid_rel_change_path(c["old_path"]):
                errs.append(f"{cat}: invalid old_path {c['old_path']!r}")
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
    errs: list[str] = []
    units = [u.get("path", "") for u in (request or {}).get("selection", {}).get("units", []) if isinstance(u, dict)]
    for i, n in enumerate(body.get("notices") or []):
        if (n["code"] in NOTICES_WITH_AFFECTED) != bool(n["affected"]):
            errs.append(f"notices[{i}]: only {list(NOTICES_WITH_AFFECTED)} list the affected units")
        if request is not None and not any(n["path"] == u or n["path"].startswith(u + "/") for u in units):
            errs.append(f"notices[{i}]: {n['path']} is not inside the selection that was sent")
    widened = body.get("widened") or []
    if body.get("widens") is not bool(widened):
        errs.append("widens is true exactly when widened lists a place")
    for field in ("widened", "narrowed"):
        places = body.get(field) or []
        if places != sorted(set(places)) or any(p.startswith(q + "/") for p in places for q in places):
            errs.append(f"{field} is sorted, without repeats, and no place lies inside another")
    for i, p in enumerate(widened):
        if request is not None and not any(p == u or p.startswith(u + "/") for u in units):
            errs.append(f"widened[{i}]: {p} is not inside the selection that was sent")
    if errs:
        return errs
    dry = bool((request or {}).get("dry_run"))
    if dry and body.get("revision") is not None:
        return ["a dry run saves nothing: revision is null"]
    if request is not None and not dry and body.get("revision") is None:
        return ["a real save returns the new revision"]
    if request is not None and not dry and body.get("revision") != request.get("base_revision", -1) + 1:
        return ["a real save returns base_revision + 1"]
    return []


def _check_selection_result(body: dict[str, Any]) -> list[str]:
    state, saved, refused = body["state"], body["saved"], body["refused"]
    if (saved is not None) != (state == "saved") or (refused is not None) != (state == "refused"):
        return ["saved is given exactly when state is saved, refused exactly when state is refused"]
    if refused is not None and ERROR_STATUS[refused["code"]] == 202:
        return ["a submission that is not finished is state pending, not a refusal"]
    if saved is None:
        return []
    if saved["revision"] is None:
        return ["a saved selection has its new revision"]
    return _check_selection_post(saved, None)


def _check_remove_result(body: dict[str, Any]) -> list[str]:
    state, result, refused = body["state"], body["result"], body["refused"]
    if (result is not None) != (state == "done") or (refused is not None) != (state == "refused"):
        return ["result is given exactly when state is done, refused exactly when state is refused"]
    if refused is not None and ERROR_STATUS[refused["code"]] == 202:
        return ["a submission that is not finished is state pending, not a refusal"]
    return []


def _check_join_view(body: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    if body["host_key_changed"] and not (body["already_registered"] and body["state"] == "hello"):
        errs.append("host_key_changed is true only while an already-registered join waits in state hello")
    if not body["host_key_changed"] and body["old_fingerprints"]:
        errs.append("old_fingerprints is only given when host_key_changed is true")
    if body["existing"] is not None and (body["state"] != "failed" or body["fingerprints"]):
        errs.append("existing is only given when hello failed before fingerprint verification")
    return errs


# 没等到结果（202）时带 request_id 的接口：正式保存勾选和移除电脑。试算不落盘，不会是 202
PENDING_WITH_ID = {("POST", "/api/selection"), ("POST", "/api/remove")}


def _check_error(method: str, path: str, status: int, body: dict[str, Any], request: Any) -> list[str]:
    with_id = status == 202 and (method, path) in PENDING_WITH_ID
    spec = {**ERROR, "request_id": "request_id"} if with_id else ERROR
    errs = _check(spec, body, "response")
    if errs:
        return errs
    code = body["error"]["code"]
    if ERROR_STATUS.get(code) != status:
        return [f"error code {code} goes with HTTP {ERROR_STATUS.get(code)}, not {status}"]
    if with_id and isinstance(request, dict) and request.get("dry_run") is True:
        return ["a dry run saves nothing and is never left pending (no 202)"]
    return []


# ---------------------------------------------------------------- 对外函数


_RESPONSE_CHECKS: dict[tuple[str, str], Callable[[dict[str, Any], Any], list[str]]] = {
    ("GET", "/api/overview"): lambda body, _req: _check_overview(body),
    ("GET", "/api/live/ls"): lambda body, _req: _check_ls(body),
    ("GET", "/api/live/preview"): lambda body, _req: _check_preview(body),
    ("POST", "/api/selection"): _check_selection_post,
    ("GET", "/api/selection/result"): lambda body, _req: _check_selection_result(body),
    ("GET", "/api/ls"): lambda body, _req: _check_history_ls(body),
    ("GET", "/api/preview"): lambda body, _req: _check_history_preview(body),
    ("GET", "/api/history"): lambda body, _req: _check_folder_history(body),
    ("GET", "/api/remove/result"): lambda body, _req: _check_remove_result(body),
    ("POST", "/api/join"): lambda body, _req: _check_join_view(body),
    ("GET", "/api/join"): lambda body, _req: _check_join_view(body),
    ("POST", "/api/join/confirm"): lambda body, _req: _check_join_view(body),
}


def validate_request(method: str, path: str, data: Any) -> list[str]:
    spec = REQUESTS.get((method, path))
    if spec is None:
        return [f"unknown endpoint {method} {path}"]
    return _check(spec, data, "request")


def validate_response(method: str, path: str, status: int, body: Any, request: Any = None) -> list[str]:
    if (method, path) not in RESPONSES:
        return [f"unknown endpoint {method} {path}"]
    if status != 200:
        if not isinstance(body, dict) or body.get("ok") is not False:
            return ["error response must be {ok:false, error:{code, message}}"]
        return _check_error(method, path, status, body, request)
    errs = _check(RESPONSES[(method, path)], body, "response")
    check = _RESPONSE_CHECKS.get((method, path))
    if errs or check is None:
        return errs
    return check(body, request)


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
