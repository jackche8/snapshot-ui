"""生成 tests/fixtures/pve_api/*.json：样例数据只在这里写，JSON 是生成结果（前端的假服务和 JS 测试直接读 JSON）。
结构由 vault_web/contract.py 校验；tests/test_pve_api_contract.py 检查重新生成的结果和提交的 JSON 一字不差。

样例世界（页面时钟固定在 2026-12-13 11:45 UTC）：
  desktop  在线、正常，根目录 /data：实时浏览、勾选（恢复整个 X、加入整个 Z、取消一个单元）、历史、版本、找回
  laptop   离线，根目录 /home/alice：实时浏览报离线，只能看 PVE 上的勾选和取消勾选，历史照常
  studio   在线、失败，根目录 /data：两个嵌套在 work/ 下的单元，用来演示吸收（absorbs_excludes）和合并（merge_gitignore）
  newpc    刚加入，等第一轮：新勾选尚未生效，还没有时间点，已请求立即备份
  spare    什么都没选：revision 0，还没有时间点
用法：python3 -I tests/fixtures/make_pve_api_fixtures.py tests/fixtures/pve_api
只写自己生成的文件，从不删除：目录里有不是这次生成的 JSON（不认识的文件，或以前生成、现在改了名的样例）
就停下并列出来，什么都不写；以前生成的旧样例请自己 git rm。
"""

import base64
import datetime
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # never leave system/__pycache__ behind (tests assert the agent is loaded without one)
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "system"))
import code_vault_common as cvc  # noqa: E402  (the one sensitive-name rule, decision #17; the retention text)

OUT = Path(sys.argv[1])
MADE: dict[str, str] = {}  # 样例名 → JSON 文本；全部生成完、核对过目录之后才写

NOW = "2026-12-13T11:45:00Z"
T = "2026-12-13T11:40:00Z"
T_PREV = "2026-12-13T11:20:00Z"


def epoch(iso):
    return int(datetime.datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp())


GLOBALS = {"exclude": sorted([".pp/tmp/", "node_modules/", ".venv*/", "venv/", "__pycache__/", ".pytest_cache/", ".cache/"]),
           "keep_env": True, "respect_gitignore": True}


def unit(path, include=None, exclude=()):
    return {"path": path, "include": sorted(include) if include is not None else None, "exclude": sorted(exclude)}


def sel(*units):
    return {"globals": GLOBALS, "units": sorted(units, key=lambda u: u["path"])}


DOCS, NOTES, PROJECTS = unit("/data/docs"), unit("/data/notes", ["todo.md", "plan/", "build/"]), unit("/data/projects", None, ["old/", "a[1].log"])
SELECTION = sel(PROJECTS, DOCS, NOTES)


def computer(name, **kw):
    base = {
        "name": name, "online": True, "state": "ok", "reason": None, "last_backup": T_PREV,
        "roots": ["/data"],
        "selection": {"revision": 7, "applied_revision": 7, "pending_revision": None, "items": 3,
                      "bytes": 8_412_331_008, "files": 212_440, "stats_at": T_PREV, "pending_items": 0},
        "vault_usage": {"used": 41_875_931_136, "quota": 53_687_091_200, "percent": 78.0, "warn": False, "stopped": False},
        "last_seen": T, "every_minutes": 20, "backup_requested": False, "error_code": None, "port": 22, "stale_alert": None,
    }
    for k, v in kw.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            base[k] = {**base[k], **v}
        else:
            base[k] = v
    return base


def entry(name, typ="file", **kw):
    e = {"name": name, "type": typ, "size": None if typ == "dir" else 1024, "mtime": T_PREV, "unreadable": False,
         "sensitive": False, "excluded": None, "check": "none", "sync_state": "none"}
    e.update(kw)
    return e


LISTED = {"/api/live/preview": {}, "/api/preview": {}}   # 列表里出现过的文件：(source, path) → 列表项
PREVIEWED = {"/api/live/preview": set(), "/api/preview": set(), "/api/versions": set()}


def fx(name, states, note, method, path, data, status, body, delay_ms=0):
    key = "body" if method == "POST" else "query"
    if path in PREVIEWED:
        PREVIEWED[path].add((data["source"], data["path"]))
    doc = {"name": name, "states": states, "note": note,
           "request": {"method": method, "path": path, key: data},
           "response": {"status": status, "delay_ms": delay_ms, "body": body}}
    assert name not in MADE, name
    MADE[name] = json.dumps(doc, ensure_ascii=False, indent=1) + "\n"


def err(code, status, message):
    return status, {"ok": False, "error": {"code": code, "message": message}}


def notice(code, path, *affected):
    return {"code": code, "path": path, "affected": list(affected)}


OFFLINE_MSG = "电脑现在连不上（关机、断网或休眠）"

# ======================================================================= overview
EMPTY_SEL = {"revision": 0, "applied_revision": None, "pending_revision": None, "items": 0, "bytes": None,
             "files": None, "stats_at": None, "pending_items": 0}
DESKTOP_PENDING = {"revision": 8, "pending_revision": 8, "pending_items": 1}


def others():
    """overview__mixed 里 desktop 以外的四台电脑。"""
    return [
       computer("laptop", online=False, state="offline", reason=OFFLINE_MSG, error_code="offline", roots=["/home/alice"],
                last_backup="2026-12-13T09:00:00Z", last_seen="2026-12-13T09:12:00Z",
                selection={"revision": 5, "applied_revision": 5, "items": 3, "bytes": 3_221_225_472, "files": 48_120,
                           "stats_at": "2026-12-13T09:00:00Z"},
                vault_usage={"used": 47_244_640_256, "quota": 53_687_091_200, "percent": 88.0, "warn": True}),
       computer("studio", state="failed", reason="同步容器执行失败（退出码 1）：PVE 上保存的目录设置无效",
                error_code="host_settings_invalid",
                selection={"revision": 3, "applied_revision": 3, "items": 3, "bytes": 912_680_550, "files": 7_310}),
       computer("newpc", state="waiting", reason="已加入，等待第一轮备份", last_backup=None, every_minutes=None, backup_requested=True,
                selection={"revision": 1, "applied_revision": None, "pending_revision": 1, "items": 1, "bytes": None,
                           "files": None, "stats_at": None, "pending_items": 1},
                vault_usage={"used": 0, "quota": 53_687_091_200, "percent": 0.0}),
       computer("spare", state="empty", reason="还没有勾选要备份的内容", last_backup=None, every_minutes=None,
                selection=EMPTY_SEL, vault_usage={"used": 0, "quota": 53_687_091_200, "percent": 0.0}),
    ]


fx("overview__mixed", ["normal", "offline", "failed", "waiting", "quota_warn", "pending", "last_seen", "backup_requested",
                       "nothing_selected"],
   "五台电脑：desktop 正常（有未生效的新勾选）；laptop 离线（最后在线 09:12，用量接近配额）；studio 失败；"
   "newpc 刚加入、等第一轮、已请求立即备份；spare 什么都没选。now 是服务器当前时间",
   "GET", "/api/overview", {}, 200,
   {"now": NOW, "retention": cvc.RETENTION_TEXT, "computers": [computer("desktop", selection=DESKTOP_PENDING), *others()]})
fx("overview__desktop_offline", ["offline", "offline_after_dry_run"],
   "和 overview__mixed 相同，只是 desktop 在 11:44 离线了（晚于 11:20 的最后一次备份）：用来测「试算之后电脑才离线」，"
   "这时 widens=true 的保存要拦下",
   "GET", "/api/overview", {}, 200,
   {"now": NOW, "retention": cvc.RETENTION_TEXT, "computers": [computer("desktop", online=False, state="offline", reason=OFFLINE_MSG,
                                       error_code="offline", last_seen="2026-12-13T11:44:00Z", selection=DESKTOP_PENDING), *others()]})
fx("overview__quota_stopped", ["quota_stopped"], "数据集用量达到上限，已停止备份（不会删除快照）",
   "GET", "/api/overview", {}, 200, {"now": NOW, "retention": cvc.RETENTION_TEXT, "computers": [
       computer("desktop", state="failed", reason="保险库数据集用量超过配额上限，已停止备份（不会删除快照）",
                vault_usage={"used": 51_539_607_552, "quota": 53_687_091_200, "percent": 96.0, "warn": True, "stopped": True})]})
fx("overview__no_computers", ["no_computers"], "还没有加入任何电脑", "GET", "/api/overview", {}, 200,
   {"now": NOW, "retention": cvc.RETENTION_TEXT, "computers": []})
# 主管裁决：不知道根目录时不拿 / 顶替（服务端 Service._computer）
ROOT_UNKNOWN = computer("oldpc", state="failed", reason=cvc.NO_ROOT_TEXT, roots=[], last_backup=None, last_seen=None,
                        every_minutes=None, port=None, selection=EMPTY_SEL,
                        vault_usage={"used": None, "quota": None, "percent": None, "warn": False, "stopped": False})
fx("overview__root_unknown", ["root_unknown", "failed"],
   "oldpc 不知道根目录（没有加入记录，也还没有一轮连上过它）：roots 为空、state failed，说明请重新加入。"
   "页面不能拿 / 当根目录：实时浏览、预览、读取和保存勾选、立即备份都会被拒绝（live_ls__root_unknown）。"
   "离线的电脑优先显示 offline，那时 roots 也可能为空",
   "GET", "/api/overview", {}, 200, {"now": NOW, "retention": cvc.RETENTION_TEXT, "computers": [computer("desktop"), ROOT_UNKNOWN]})
fx("overview__auth_failed", ["auth_failed", "failed", "offline"],
   "故障区分：desktop 拒绝拉取（rsync_auth）、studio 拒绝取配置（config_auth，可提示使用修复命令），laptop 离线（offline，可提示执行 sudo systemctl restart ssh）",
   "GET", "/api/overview", {}, 200, {"now": NOW, "retention": cvc.RETENTION_TEXT, "computers": [
       computer("desktop", state="failed", error_code="rsync_auth",
                reason="最近一次备份失败：同步容器执行失败（退出码 1）：拉取时电脑拒绝了连接"),
       computer("studio", state="failed", error_code="config_auth", port=2222,
                reason="最近一次备份失败：同步容器执行失败（退出码 1）：取配置时电脑拒绝了连接或回传程序运行失败（检查电脑上的 zfs-vault-agent）"),
       computer("laptop", online=False, state="offline", error_code="offline", reason=OFFLINE_MSG, roots=["/home/alice"]),
   ]})

SYNC_CT_FAIL_MSG = cvc.reason_zh("sync container could not be started (pct start 120): sync_container_down")
fx("overview__stale_alert", ["stale_alert", "offline", "failed"],
   "超过 24 小时没有成功的一轮：laptop 离线超 24 小时、studio 因同步容器拉起失败超 24 小时、newpc 加入超 24 小时从未成功、"
   "workstation 定时器停了超 24 小时（无失败记录）；desktop 正常不提醒",
   "GET", "/api/overview", {}, 200, {"now": NOW, "retention": cvc.RETENTION_TEXT, "computers": [
       computer("desktop"),
       computer("laptop", online=False, state="offline", reason=OFFLINE_MSG, error_code="offline", roots=["/home/alice"],
                last_backup="2026-12-11T23:00:00Z", last_seen="2026-12-11T23:15:00Z",
                selection={"stats_at": "2026-12-11T23:00:00Z"},
                stale_alert={"last_success": "2026-12-11T23:00:00Z", "last_error": OFFLINE_MSG}),
       computer("studio", state="failed", error_code="sync_container_down", reason=f"最近一次备份失败：{SYNC_CT_FAIL_MSG}",
                last_backup="2026-12-12T05:00:00Z", last_seen="2026-12-12T05:00:00Z",
                selection={"stats_at": "2026-12-12T05:00:00Z"},
                stale_alert={"last_success": "2026-12-12T05:00:00Z", "last_error": SYNC_CT_FAIL_MSG}),
       computer("newpc", state="waiting", reason="还没有备份记录：PVE 还没有和这台电脑完成过一轮",
                last_backup=None, last_seen=None, every_minutes=None,
                selection={"revision": 1, "applied_revision": None, "pending_revision": 1, "items": 1,
                           "bytes": None, "files": None, "stats_at": None, "pending_items": 1},
                vault_usage={"used": 0, "quota": 53_687_091_200, "percent": 0.0},
                stale_alert={"last_success": None, "last_error": None}),
       computer("workstation", state="stale", reason="上次成功在 30 小时前，超过 75 分钟",
                last_backup="2026-12-12T05:45:00Z", last_seen="2026-12-12T05:45:00Z",
                selection={"stats_at": "2026-12-12T05:45:00Z"},
                stale_alert={"last_success": "2026-12-12T05:45:00Z", "last_error": None}),
   ]})

# ======================================================================= live ls (desktop, root /data)
LS = "/api/live/ls"
Q = {"source": "desktop", "root": "0"}


def ls(name, states, note, path, entries, query=None, delay_ms=0, **extra):
    body = {"path": path, "entries": entries, "next_cursor": None, "total": len(entries), "too_many": False,
            "history_complete": True, **extra}
    source = (query or Q)["source"]
    for e in entries:
        if e["type"] == "file":
            LISTED["/api/live/preview"][(source, f"{path}/{e['name']}".lstrip("/"))] = e
    fx(name, states, note, "GET", LS, query or {**Q, "path": path}, 200, body, delay_ms)


ls("live_ls__root", ["normal", "partial", "all", "include_mode", "root_level_file", "sensitive", "link", "stopped", "unreadable_entry"],
   "/data 根目录：projects 部分勾选（单元带排除）、docs 全选、notes 是 include 模式（部分）、restore 未勾选且是空的、"
   "根目录下的文件不能单独勾选、链接、无权读取的目录", "", [
       entry("docs", "dir", check="all", sync_state="active", stats={"bytes": 1_204_332_544, "files": 3_120, "at": T_PREV}),
       entry("notes", "dir", check="partial", sync_state="active", stats={"bytes": 52_431, "files": 14, "at": T_PREV}),
       entry("projects", "dir", check="partial", sync_state="active", stats={"bytes": 7_207_946_033, "files": 209_306, "at": T_PREV}),
       entry("restore", "dir"),
       entry("secret-vault", "dir", unreadable=True),
       entry("latest", "link", size=12, link_target="projects/app"),
       entry(".env", sensitive=True, check="blocked", block_reason="root_level_file"),
       entry("README.md", size=2_048, check="blocked", block_reason="root_level_file"),
   ])
ls("live_ls__loading", ["loading", "all"], "/data/docs（整个目录已勾选），假服务延迟 1.6 秒返回，用来演示「读取中」。"
   "单元里面的子文件夹第一期不显示大小（设计 §5）", "docs", [
       entry("drafts", "dir", check="all", sync_state="active"),
       entry("photos", "dir", check="all", sync_state="active"),
       entry("scans", "dir", check="all", sync_state="active"),
       entry("manual.pdf", size=4_812_331, check="all", sync_state="active"),
   ], delay_ms=1600)
ls("live_ls__empty_dir", ["empty_dir"], "空文件夹（已勾选的 docs 里面）", "docs/drafts", [])
ls("live_ls__empty_unchecked", ["empty_dir", "none"], "空文件夹（未勾选）", "restore", [])

ls("live_ls__unit_excludes", ["partial", "dir_rule", "stopped", "builtin", "gitignore", "sensitive"],
   "/data/projects 单元内部：old/ 和 a[1].log 是用户自己取消的（可以重新勾选，镜像里保留最后版本），node_modules 内置排除，"
   "dist 被 .gitignore 排除；gone 在列出之后被删掉了（展开时报 not_found），link_out 是挂到根目录之外的位置（展开时报 outside_root）",
   "projects", [
       entry("app", "dir", check="all", sync_state="active"),
       entry("old", "dir", excluded={"by": "dir_rule", "rule": "old/"}, check="none", sync_state="stopped"),
       entry("a[1].log", size=5_120, excluded={"by": "dir_rule", "rule": "a[1].log"}, check="none", sync_state="stopped"),
       entry("node_modules", "dir", excluded={"by": "builtin", "rule": "node_modules/"}, check="blocked", block_reason="builtin"),
       entry("dist", "dir", excluded={"by": "gitignore", "rule": "dist/"}, check="blocked", block_reason="gitignore"),
       entry(".env", size=310, sensitive=True, check="all", sync_state="active"),
       entry("package.json", size=1_733, check="all", sync_state="active"),
       entry("gone", "dir", check="all", sync_state="active"),
       entry("link_out", "dir", check="all", sync_state="active"),
       entry("old2", "dir", check="all", sync_state="active"),      # 点进去是 live_ls__history_incomplete
   ])
ls("live_ls__app", ["all", "preview_text", "binary"], "/data/projects/app：单元里的普通文件，可以预览", "projects/app", [
    entry("bin.dat", size=9_000, check="all", sync_state="active"),
    entry("main.py", size=118, check="all", sync_state="active"),
])
ls("live_ls__excluded_dir", ["dir_rule", "stopped"], "/data/projects/old：用户取消勾选的目录里面，内容停止同步，PVE 保留最后版本",
   "projects/old", [
       entry("v1.zip", size=8_812_000, excluded={"by": "dir_rule", "rule": "old/"}, check="none", sync_state="stopped"),
       entry("notes.txt", size=640, excluded={"by": "dir_rule", "rule": "old/"}, check="none", sync_state="stopped"),
   ])
ls("live_ls__history_incomplete", ["history_incomplete", "none"],
   "/data/projects/old2（projects 单元里，从 live_ls__unit_excludes 点进来）：draft.txt 在勾选里（active，不用问历史）；"
   "v2.zip 被 .gitignore 挡住，要问最新的时间点才知道是 stopped 还是 none。那里这个文件夹读不了（或者历史列表被截断、"
   "这一页有名字没列到）：实时列表照常显示，v2.zip 按 none 显示，页面提示「历史标注不完整」", "projects/old2", [
       entry("draft.txt", size=1_024, check="all", sync_state="active"),
       entry("v2.zip", size=4_096_000, excluded={"by": "gitignore", "rule": "*.zip"}, check="blocked", block_reason="gitignore"),
   ], history_complete=False)
ls("live_ls__include_mode", ["include_mode", "all", "none", "builtin", "gitignore", "override"],
   "/data/notes 是 include 模式：todo.md、plan/ 已包含；build/ 已包含但命中 .gitignore（显式勾选盖过规则，照常备份）；"
   "other.txt 和 archive/ 未包含、可以勾选；node_modules 和 sub.log 命中规则，不能勾选；"
   "todo.md 有大小，plan/、build/ 这两个 include 的文件夹没有大小（显示「—」）", "notes", [
       entry("todo.md", size=812, check="all", sync_state="active", stats={"bytes": 812, "files": 1, "at": T_PREV}),
       # 决定 #23（审查 S7）：include 的文件夹第一期不出大小（镜像里还留着里面取消勾选的内容），页面显示「—」
       entry("plan", "dir", check="all", sync_state="active"),
       entry("build", "dir", excluded={"by": "gitignore", "rule": "build/"}, check="all", sync_state="active"),
       entry("other.txt", size=77),
       entry("node_modules", "dir", excluded={"by": "builtin", "rule": "node_modules/"}, check="blocked", block_reason="builtin"),
       entry("sub.log", size=900, excluded={"by": "gitignore", "rule": "*.log"}, check="blocked", block_reason="gitignore"),
       entry("archive", "dir"),
   ])
ls("live_ls__include_unlisted", ["include_mode", "none", "adds_whole"],
   "/data/notes/archive：include 模式下未包含的顶层目录里面；勾选其中一项时会加入整个 archive/（提示 adds_whole）",
   "notes/archive", [entry("2018.md", size=3_100), entry("2019.md", size=2_950)])


# ---- huge directory paging
def many(prefix, start, n):
    return [entry(f"{prefix}{i:05d}.jpg", size=100_000 + i, check="all", sync_state="active") for i in range(start, start + n)]


fx("live_ls__huge_page1", ["huge", "paging"], "超大目录第一页：共 12,480 项，每页 200 项，next_cursor 取下一页",
   "GET", LS, {**Q, "path": "docs/photos"}, 200,
   {"path": "docs/photos", "entries": many("IMG_", 0, 200), "next_cursor": "200", "total": 12_480, "too_many": False,
    "history_complete": True})
fx("live_ls__huge_page2", ["huge", "paging"], "超大目录第二页（cursor=200）",
   "GET", LS, {**Q, "path": "docs/photos", "cursor": "200"}, 200,
   {"path": "docs/photos", "entries": many("IMG_", 200, 200), "next_cursor": "400", "total": 12_480, "too_many": False,
    "history_complete": True})
fx("live_ls__too_many", ["huge", "too_many"], "单层超过 20,000 项：只提供前 20,000 项（按名称排序），页面提示「只显示前 20,000 项」",
   "GET", LS, {**Q, "path": "docs/scans"}, 200,
   {"path": "docs/scans", "entries": many("scan_", 0, 200), "next_cursor": "200", "total": 20_000, "too_many": True,
    "history_complete": True})

# ---- 名字里有反斜杠（决定 #24 之前的实测：电脑上的 rrsync 会把反斜杠读错）：上一层照常列出，点开或预览报 unsupported_name
UNSUPPORTED_MSG = cvc.LIVE_ERRORS["unsupported_name"]
ls("live_ls__backslash_names", ["backslash", "all"],
   "/data/notes/plan（notes 是 include 模式，plan/ 整个选上）：a\\b 是名字里有反斜杠的文件夹、x\\y.txt 是这样的文件，"
   "列表照常给出也能勾选；点开 a\\b 或预览 x\\y.txt 报 unsupported_name（只能回到上一级）", "notes/plan", [
       entry("a\\b", "dir", check="all", sync_state="active"),
       entry("q1.md", size=830, check="all", sync_state="active"),
       entry("x\\y.txt", size=64, check="all", sync_state="active"),
   ])

# ---- live errors
for code, status, msg, path, states in (
    ("offline", 503, OFFLINE_MSG, "projects", ["offline"]),
    ("timeout", 504, "读取超时，请稍后再试", "projects", ["timeout"]),
    ("unreadable", 403, "没有读取这个位置的权限", "secret-vault", ["unreadable"]),
    ("not_found", 404, "这个位置不存在了（可能已被删除或改名）", "projects/gone", ["not_found", "gone"]),
    ("is_link", 400, "这是一个符号链接，不能展开或预览", "latest", ["link"]),
    ("outside_root", 400, "这个位置不在可以浏览的根目录里", "projects/link_out", ["outside_root", "link_out"]),
    ("busy", 429, "这台电脑同时读取的请求太多，请稍后再试", "projects", ["busy"]),
    ("unsupported_name", 422, UNSUPPORTED_MSG, "notes/plan/a\\b", ["unsupported_name", "backslash"]),
    # 审查 B4.2：说明每一项为什么被排除的那次 rsync 输出太大、读不全时，整层拒绝，不猜（取自 common）
    ("too_complex", 422, cvc.LIVE_ERRORS["too_complex"], "notes/node_modules", ["too_complex"]),
):
    s, b = err(code, status, msg)
    fx(f"live_ls__error_{code}", states, f"列目录失败：{code}", "GET", LS, {**Q, "path": path}, s, b)
s, b = err("unauthorized", 401, "请先登录")
fx("live_ls__error_unauthorized", ["login"], "登录过期", "GET", LS, {**Q, "path": ""}, s, b)
s, b = err("host_refused", 422, cvc.NO_ROOT_TEXT)
fx("live_ls__root_unknown", ["root_unknown"],
   "overview__root_unknown 里的 oldpc：不知道根目录，列目录被拒绝。预览、读取和保存勾选、立即备份是同一个错误码和说明",
   "GET", LS, {"source": "oldpc", "root": "0", "path": ""}, s, b)

# ======================================================================= live preview (desktop)
PV = "/api/live/preview"
PNG = base64.b64encode(bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360f80f0000010101005d0a2db40000000049454e44ae426082")).decode()
fx("preview__text", ["preview_text"], "文本预览（≤ 256 KiB 取全文）", "GET", PV, {**Q, "path": "projects/package.json"}, 200,
   {"kind": "text", "size": 1733, "mtime": T_PREV, "text": "{\n  \"name\": \"app\",\n  \"version\": \"1.0.0\"\n}\n"})
fx("preview__code", ["preview_text"], "代码文件预览", "GET", PV, {**Q, "path": "projects/app/main.py"}, 200,
   {"kind": "text", "size": 118, "mtime": T_PREV,
    "text": "import sys\n\n\ndef main() -> int:\n    print(\"hello from app\")\n    return 0\n\n\nif __name__ == \"__main__\":\n    sys.exit(main())\n"})
fx("preview__readme", ["preview_text", "root_level_file"], "根目录下的文件：不能单独勾选，但可以预览", "GET", PV,
   {**Q, "path": "README.md"}, 200, {"kind": "text", "size": 2048, "mtime": T_PREV, "text": "# /data\n\n这台电脑的数据盘。\n"})
fx("preview__image", ["preview_image"], "图片预览（≤ 2 MiB）", "GET", PV, {**Q, "path": "docs/photos/IMG_00000.jpg"}, 200,
   {"kind": "image", "size": 70, "mtime": T_PREV, "mime": "image/png", "data_b64": PNG})
fx("preview__sensitive", ["sensitive"], ".env 一类只显示信息、不预览内容（内容不离开电脑）", "GET", PV, {**Q, "path": "projects/.env"}, 200,
   {"kind": "sensitive", "size": 310, "mtime": T_PREV})
fx("preview__sensitive_root", ["sensitive", "root_level_file"], "根目录下的 .env：同样不预览内容", "GET", PV, {**Q, "path": ".env"}, 200,
   {"kind": "sensitive", "size": 1024, "mtime": T_PREV})
fx("preview__too_large", ["too_large"], "超过预览上限", "GET", PV, {**Q, "path": "docs/manual.pdf"}, 200,
   {"kind": "too_large", "size": 4_812_331, "mtime": T_PREV})
fx("preview__binary", ["binary"], "无法预览的二进制文件", "GET", PV, {**Q, "path": "projects/app/bin.dat"}, 200,
   {"kind": "binary", "size": 9000, "mtime": T_PREV})
s, b = err("unsupported_name", 422, UNSUPPORTED_MSG)
fx("preview__error_unsupported_name", ["unsupported_name", "backslash"], "预览名字里有反斜杠的文件：unsupported_name", "GET", PV,
   {**Q, "path": "notes/plan/x\\y.txt"}, s, b)
fx("preview__link", ["link"], "符号链接：只显示指向，不预览", "GET", PV, {**Q, "path": "latest"}, 200,
   {"kind": "link", "size": 12, "mtime": T_PREV})
s, b = err("offline", 503, OFFLINE_MSG)
fx("preview__error_offline", ["offline"], "预览时电脑离线", "GET", PV, {**Q, "path": "projects/package.json"}, s, b)

# ======================================================================= selection (desktop, revision 8)
SEL = "/api/selection"


def save_pair(name, states, note, source, base, selection, notices, *, saved):
    """试算和正式保存成对出现：请求体只差 dry_run；正式保存也返回同样的提示。两者都返回规范形（common.canonical_selection
    的结果，样例里的请求本来就是规范形，所以和请求里的一样）。widened 由 common.selection_widened(saved, selection) 算出，
    widens 是它不为空，narrowed 由 common.selection_narrowed(saved, selection) 算出；saved 是这台电脑已保存的勾选
    （还没保存过时是 None）。"""
    body = {"source": source, "base_revision": base, "selection": selection}
    widened = cvc.selection_widened(saved, selection)
    states = [*states, "widens" if widened else "narrows_only"]
    answer = {"notices": notices, "selection": selection, "widened": widened, "widens": bool(widened),
              "narrowed": cvc.selection_narrowed(saved, selection)}
    fx(f"selection_post__dry_run{name}", ["dry_run", *states], f"试算：{note}", "POST", SEL, {**body, "dry_run": True}, 200,
       {"revision": None, **answer})
    fx(f"selection_post__saved{name}", ["saved", *states], f"正式保存：{note}", "POST", SEL, body, 200,
       {"revision": base + 1, **answer})
    return body, {"revision": base + 1, **answer}


fx("selection_get__normal", ["normal", "pending"], "当前勾选（规范形只存原名，不转义，列表排好序）；revision 8 尚未生效（applied 7）",
   "GET", SEL, {"source": "desktop"}, 200, {"revision": 8, "applied_revision": 7, "selection": SELECTION, "updated_at": T})
save_pair("", ["restore_deletes"], "在 projects 里重新勾选 old/：恢复整个 old，停止同步期间删掉的文件也会从最新备份里删掉",
          "desktop", 8, sel(unit("/data/projects", None, ["a[1].log"]), DOCS, NOTES),
          [notice("restore_deletes", "/data/projects/old")], saved=SELECTION)
save_pair("_adds_whole", ["adds_whole", "include_mode"], "在 include 模式的 notes 里勾选 archive/2018.md：加入整个 archive/",
          "desktop", 8, sel(PROJECTS, DOCS, unit("/data/notes", ["todo.md", "plan/", "build/", "archive/"])),
          [notice("adds_whole", "/data/notes/archive")], saved=SELECTION)
PLAIN_BODY, PLAIN_SAVED = save_pair("_plain", ["remove_unit"], "取消勾选整个 docs：没有要提示的事项，直接保存", "desktop", 8,
                                    sel(PROJECTS, NOTES), [], saved=SELECTION)
# 正式保存已经交给 PVE、20 秒内没等到结果：回答 202 并带这次提交的编号（request_id），页面凭它问结果。
# 结果接口回答 200 就是这次提交确定的状态（四种，同一个编号，用 scene 选）；被拒绝也在 200 里，其它状态码只表示这次没问到
RID = f"{epoch(NOW)}-0123456789abcdef"
SR = "/api/selection/result"
s, b = err("accepted_pending", 202, "已提交，PVE 还没有处理完，稍后刷新页面查看")
fx("selection_post__saved_plain_pending", ["saved", "accepted_pending", "save_result"],
   "正式保存（取消勾选 docs）已经交给 PVE，没等到结果：HTTP 202，带这次提交的编号", "POST", SEL, PLAIN_BODY, s, {**b, "request_id": RID})
for state, saved_, refused, note in (
    ("pending", None, None, "还在 PVE 的队列里，继续等"),
    ("saved", PLAIN_SAVED, None, "PVE 保存了：saved 就是保存当时该给的回答（修订 9）"),
    ("refused", None, {"code": "internal", "message": "PVE 上处理请求失败，详情见 PVE 日志"}, "PVE 拒绝了：错误码和说明同保存当时该给的"),
    ("unknown", None, None, "PVE 上没有这次提交的记录（结果只留一天）"),
):
    fx(f"selection_result__{state}", ["save_result", f"save_result_{state}"], f"问一次正式保存的结果：{note}", "GET", SR, {"id": RID},
       200, {"state": state, "saved": saved_, "refused": refused})
RESTORE_ADDED = sel(PROJECTS, DOCS, NOTES, unit("/data/restore"))
save_pair("_restore", ["add_unit"], "勾选 restore（未勾选的空文件夹）：没有要提示的事项", "desktop", 8, RESTORE_ADDED, [],
          saved=SELECTION)
# 审查员 R1 的反例（决策 #20）：notes 原来只 include 三项；点 notes 变成整个文件夹，再取消 todo.md。
# 显示的改动只有「todo.md 不再同步」，但 other.txt 这类原来没选的内容现在会备份：widens=true，离线时页面要拦下
save_pair("_notes_whole_but_todo", ["include_mode", "include_to_whole"],
          "notes 从只备份三项改成整个文件夹、再取消 todo.md：原来没选的内容也会开始备份（widens）",
          "desktop", 8, sel(PROJECTS, DOCS, unit("/data/notes", None, ["todo.md"])), [], saved=SELECTION)
# 审查员 S2：上一条再加勾选 restore。widened 逐个给出扩大的位置（notes 整个、restore），页面每一条都要列出来
save_pair("_two_widen", ["include_mode", "include_to_whole", "add_unit", "two_widen"],
          "notes 变成整个文件夹再取消 todo.md，同时勾选 restore：两处扩大，widened 两条都给",
          "desktop", 8, sel(PROJECTS, DOCS, unit("/data/notes", None, ["todo.md"]), unit("/data/restore")), [], saved=SELECTION)
# 审查员 S1、决策 #21：取消整个 projects、改勾它下面的 app。结构上只是缩小，但单元根变了：projects/.gitignore 和锚定在
# projects 上的规则不再管 app，原来被它们排除的文件会开始备份。服务端看不到电脑上的文件，保守算扩大，位置是新单元本身
save_pair("_unit_moves_down", ["unit_root_moved"],
          "取消整个 projects、改勾 projects/app：单元根变了，原来的 .gitignore 和排除管不到 app，算扩大（离线不能保存）",
          "desktop", 8, sel(DOCS, NOTES, unit("/data/projects/app")), [], saved=SELECTION)
save_pair("_notes_uncheck_todo", ["include_mode", "remove_item"], "在 include 模式的 notes 里只取消 todo.md：只缩小范围",
          "desktop", 8, sel(PROJECTS, DOCS, unit("/data/notes", ["plan/", "build/"])), [], saved=SELECTION)
# 页面真的会发出的请求遇到的拒绝：和 selection_post__dry_run_restore / saved_restore 是同一个请求体，用 scene 选它们
for code, status, msg, dry, note in (
    ("conflict", 409, "勾选已经在别处改过，请刷新后再保存", True, "试算时发现勾选已经在别处保存成 9"),
    ("host_unavailable", 502, "宿主机暂时没有响应", True, "试算时宿主机没有响应（通用的服务错误）"),
    ("conflict", 409, "勾选已经在别处改过，请刷新后再保存", False, "试算通过、确认之后，正式保存前别处已经保存成 9"),
    ("host_unavailable", 502, "宿主机暂时没有响应", False, "正式保存时宿主机没有响应"),
):
    s_, b_ = err(code, status, msg)
    kind = "dry_run" if dry else "saved"
    fx(f"selection_post__{kind}_restore_error_{code}", [kind, code], f"勾选 restore，{note}", "POST", SEL,
       {"source": "desktop", "base_revision": 8, "selection": RESTORE_ADDED, **({"dry_run": True} if dry else {})}, s_, b_)

NESTED = sel(unit("/data/projects", ["app/src/"]), DOCS, NOTES)
for code, status, msg, body, states, note in (
    ("nested_unit", 422, "请勾选上层文件夹", {"source": "desktop", "base_revision": 8, "selection": NESTED}, ["nested_unit"],
     "两层 include（第一期不支持）：请勾选上层文件夹"),
    ("root_level_file", 422, "根目录下的单个文件暂不支持，请勾选所在的文件夹",
     {"source": "desktop", "base_revision": 8, "selection": sel(unit("/data", ["README.md"]))}, ["root_level_file"],
     "单元就是根目录（为了勾选根目录下的文件）"),
    ("last_unit", 422, "至少保留一项", {"source": "desktop", "base_revision": 8, "selection": sel()}, ["last_unit"],
     "取消了最后一项"),
    ("conflict", 409, "勾选已经在别处改过，请刷新后再保存", {"source": "desktop", "base_revision": 7, "selection": SELECTION},
     ["conflict"], "base_revision 7 已经过时（当前是 8）"),
    ("invalid", 422, "请求的内容不正确", {"source": "desktop", "base_revision": 8, "selection": sel(unit("/etc"))}, ["invalid"],
     "单元不在这台电脑的根目录下"),
):
    s, b = err(code, status, msg)
    fx(f"selection_post__error_{code}", states, f"保存被拒（{code}）：{note}", "POST", SEL, body, s, b)
# 审查 B5：太大的勾选或改动，试算和正式保存都用 selection_too_large 拒绝（文字和字节数按 intake 的算法得出）
HUGE = sel(*(unit(f"/data/{d}", None, [f"{j:03d}" + "x" * 95 for j in range(200)]) for d in ("docs", "projects", "restore")))
_size = cvc.selection_size(HUGE, 9)
assert _size > cvc.MAX_HOST_INPUT_BYTES
s, b = err("selection_too_large", 413, f"勾选的内容太大（保存后约 {_size} 字节，上限 {cvc.MAX_HOST_INPUT_BYTES} 字节），"
           "请减少排除的项目后再保存；上一次保存的勾选不变")
fx("selection_post__error_selection_too_large", ["selection_too_large"],
   "保存被拒（selection_too_large）：三个单元各排除 200 项长名字，保存后宿主机读不了；改动太多、回答传不回页面时也是这个码。"
   "试算和正式保存一样拒绝，旧勾选不变", "POST", SEL, {"source": "desktop", "base_revision": 8, "selection": HUGE,
                                                    "dry_run": True}, s, b)

# 决定 #24：单元路径里有反斜杠时拒绝（文字取自 common，和真实服务一致）；单元里面的名字照常允许
BACKSLASH = sel(unit("/data/b\\s"), DOCS, NOTES, PROJECTS)
_clean, _code, _msg = cvc.canonical_selection(BACKSLASH, root="/data")
s, b = err(_code, 422, cvc.reason_zh(_msg))
fx("selection_post__error_invalid_backslash_unit", ["invalid", "backslash"],
   "保存被拒（invalid）：勾选的文件夹名字里有反斜杠，不能作为备份单元，可以勾选它的上一层（决定 #24）", "POST", SEL,
   {"source": "desktop", "base_revision": 8, "selection": BACKSLASH}, s, b)

# ======================================================================= laptop (offline, root /home/alice)
LAPTOP = sel(unit("/home/alice/code", None, ["build/"]), unit("/home/alice/documents"), unit("/home/alice/music", ["playlists/"]))
fx("selection_get__laptop", ["offline", "normal"], "离线电脑：勾选来自 PVE 上保存的规范形，页面只允许取消勾选",
   "GET", SEL, {"source": "laptop"}, 200,
   {"revision": 5, "applied_revision": 5, "selection": LAPTOP, "updated_at": "2026-12-12T20:00:00Z"})
s, b = err("offline", 503, OFFLINE_MSG)
fx("live_ls__laptop_offline", ["offline"], "离线电脑的实时浏览：根目录也读不到", "GET", LS,
   {"source": "laptop", "root": "0", "path": ""}, s, b)
save_pair("_laptop", ["offline", "remove_unit"], "离线时取消勾选整个 music（离线只允许取消）", "laptop", 5,
          sel(unit("/home/alice/code", None, ["build/"]), unit("/home/alice/documents")), [], saved=LAPTOP)

# ======================================================================= studio (online, failed; nested units under work/)
STUDIO = sel(unit("/data/music"), unit("/data/work/api"), unit("/data/work/site", None, ["tmp/"]))
fx("selection_get__studio", ["normal"], "work/ 下面有两个单元（site 带排除）", "GET", SEL, {"source": "studio"}, 200,
   {"revision": 3, "applied_revision": 3, "selection": STUDIO, "updated_at": "2026-12-12T18:00:00Z"})
QS = {"source": "studio", "root": "0"}
ls("live_ls__studio_root", ["partial", "all", "root_level_file"], "studio 的 /data：work 部分勾选（里面有单元）", "", [
    entry("music", "dir", check="all", sync_state="active", stats={"bytes": 900_000_000, "files": 210, "at": T_PREV}),
    entry("work", "dir", check="partial", sync_state="active"),
    entry("Desktop.txt", size=210, check="blocked", block_reason="root_level_file"),
    entry("README.md", size=96, check="blocked", block_reason="root_level_file"),
], query={**QS, "path": ""})
fx("preview__studio_readme", ["preview_text", "same_path"], "studio 的 README.md：和 desktop 的 README.md 路径相同、内容不同（复现 N4：切换电脑后不能显示上一台的预览）",
   "GET", PV, {**QS, "path": "README.md"}, 200, {"kind": "text", "size": 96, "mtime": T_PREV, "text": "# studio 的 /data\n\n这是 studio，不是 desktop。\n"})
ls("live_ls__studio_work", ["partial", "all", "none", "absorbs_excludes", "merge_gitignore"],
   "studio 的 /data/work：勾选 work 会吸收 site（提示 absorbs_excludes）；勾选 README.md 会把两个单元合并成 work（提示 merge_gitignore）",
   "work", [
       entry("api", "dir", check="all", sync_state="active", stats={"bytes": 12_000_000, "files": 900, "at": T_PREV}),
       entry("site", "dir", check="partial", sync_state="active", stats={"bytes": 680_550, "files": 6_200, "at": T_PREV}),
       entry("README.md", size=1_200),
   ], query={**QS, "path": "work"})
save_pair("_absorbs", ["absorbs_excludes"], "勾选 work：备份它下面的全部内容，之前在 site 里取消的 tmp/ 会恢复", "studio", 3,
          sel(unit("/data/music"), unit("/data/work")), [notice("absorbs_excludes", "/data/work", "/data/work/site")],
          saved=STUDIO)
save_pair("_merge", ["merge_gitignore"], "勾选 work/README.md：api 和 site 合并成 include 模式的 work，work 的 .gitignore 也会作用到它们里面",
          "studio", 3, sel(unit("/data/music"), unit("/data/work", ["README.md", "api/", "site/"], ["site/tmp/"])),
          [notice("merge_gitignore", "/data/work", "/data/work/api", "/data/work/site")], saved=STUDIO)

# ======================================================================= newpc (waiting) and spare (nothing selected)
fx("selection_get__newpc", ["pending", "waiting"], "刚加入：第一份勾选（revision 1）等第一轮生效", "GET", SEL, {"source": "newpc"}, 200,
   {"revision": 1, "applied_revision": None, "selection": sel(unit("/data/projects")), "updated_at": "2026-12-13T11:30:00Z"})
ls("live_ls__newpc_root", ["pending", "none"], "newpc 的 /data：projects 已勾选、还没备份过（sync_state none，没有大小）", "", [
    entry("projects", "dir", check="all"),
    entry("games", "dir"),
], query={"source": "newpc", "root": "0", "path": ""})
fx("selection_get__spare", ["nothing_selected"], "什么都没选：revision 0，还没有保存过勾选（第一次保存的 base_revision 是 0）",
   "GET", SEL, {"source": "spare"}, 200, {"revision": 0, "applied_revision": None, "selection": sel(), "updated_at": None})
ls("live_ls__spare_root", ["nothing_selected", "none", "root_level_file"], "spare 的 /data：什么都没勾选", "", [
    entry("code", "dir"),
    entry("photos", "dir"),
    entry("notes.txt", size=120, check="blocked", block_reason="root_level_file"),
], query={"source": "spare", "root": "0", "path": ""})
save_pair("_first", ["nothing_selected"], "第一次勾选（spare 勾选 code）", "spare", 0, sel(unit("/data/code")), [], saved=None)

# ======================================================================= history (A shapes, Unix seconds)
SNAPS = {
    "desktop": [("code-20261213T112000Z-k3v9d2qa", T_PREV, True), ("code-20261213T110000Z-p81nz0cw", "2026-12-13T11:00:00Z", True),
                ("code-20261212T230000Z-w5t2mx7e", "2026-12-12T23:00:00Z", False)],
    "laptop": [("code-20261213T090000Z-a7c2e9f1", "2026-12-13T09:00:00Z", True),
               ("code-20261212T210000Z-b3d8f0a2", "2026-12-12T21:00:00Z", True)],
    "studio": [("code-20261213T112000Z-s1t2u3v4", T_PREV, True)],
    "newpc": [], "spare": [],
}
for src, snaps in SNAPS.items():
    states = ["history"] + ([] if snaps else ["no_snapshots"]) + (["incomplete"] if any(not c for *_x, c in snaps) else [])
    fx(f"snapshots__{src}", states,
       f"{src} 的时间点（新的在前，顺序取自报告；complete=false 是没有拍完整的那一次）" if snaps else f"{src} 还没有时间点",
       "GET", "/api/snapshots", {"source": src}, 200,
       {"snapshots": [{"name": n, "time": epoch(t), "complete": c} for n, t, c in snaps]})
LATEST, OLDEST = SNAPS["desktop"][0][0], SNAPS["desktop"][2][0]


def hentry(name, typ="file", size=None, mtime=T_PREV, sync_state="active"):
    return {"name": name, "type": typ, "size": size if typ == "file" else None, "mtime": epoch(mtime), "sync_state": sync_state,
            "sensitive": cvc.history_entry_sensitive(name, typ)}


def hls(name, states, note, source, snap, path, entries):
    for e in entries:
        if e["type"] == "file":
            LISTED["/api/preview"][(source, f"{path}/{e['name']}")] = {**e, "snap": snap}
    fx(name, states, note, "GET", "/api/ls", {"source": source, "snap": snap, "path": path}, 200,
       {"path": path, "entries": entries, "truncated": False})


hls("ls__desktop_root", ["history", "stopped"], "desktop 最新时间点的 /data：oldstuff 以前勾选过、现在不再同步（保留最后版本）",
    "desktop", LATEST, "/data", [
        hentry("docs", "dir"), hentry("notes", "dir"), hentry("oldstuff", "dir", sync_state="stopped"), hentry("projects", "dir"),
    ])
hls("ls__desktop_projects", ["history", "stopped"], "desktop 最新时间点的 /data/projects：old 和 a[1].log 已取消勾选（停止同步，保留最后版本）",
    "desktop", LATEST, "/data/projects", [
        hentry("app", "dir"), hentry("old", "dir", sync_state="stopped"), hentry(".env", size=310),
        hentry("a[1].log", size=5_120, sync_state="stopped"), hentry("dist.zip", size=48_213), hentry("logo.png", size=70),
        hentry("package.json", size=1_733),
    ])
s, b = err("not_found", 404, "找不到这个文件或文件夹，或者这个时间点已经不在了")
fx("ls__error_not_found", ["history", "not_found"], "最早的时间点刚被保留规则清理掉", "GET", "/api/ls",
   {"source": "desktop", "snap": OLDEST, "path": "/data"}, s, b)
hls("ls__laptop_root", ["history", "offline"], "离线电脑的历史照常可以浏览", "laptop", SNAPS["laptop"][0][0], "/home/alice", [
    hentry("code", "dir", mtime="2026-12-13T08:50:00Z"), hentry("documents", "dir", mtime="2026-12-13T08:50:00Z"),
    hentry("music", "dir", mtime="2026-12-13T08:50:00Z"),
])
hls("ls__studio_root", ["history"], "studio 最新时间点的 /data", "studio", SNAPS["studio"][0][0], "/data", [
    hentry("music", "dir"), hentry("work", "dir"),
])

s, b = err("host_unavailable", 502, "宿主机暂时没有响应")
fx("snapshots__error_host_unavailable", ["history", "host_unavailable"], "读时间点时宿主机没有响应（和 snapshots__laptop 同一个请求，用 scene 选）",
   "GET", "/api/snapshots", {"source": "laptop"}, s, b)
fx("versions__error_host_unavailable", ["history", "versions", "host_unavailable"],
   "读版本列表时宿主机没有响应（和 versions__package_json 同一个请求，用 scene 选）", "GET", "/api/versions",
   {"source": "desktop", "path": "/data/projects/package.json"}, s, b)
s, b = err("not_found", 404, "这个时间点里没有这个文件")
fx("versions__error_not_found", ["history", "versions", "not_found"], "要看版本的文件在任何时间点里都没有", "GET", "/api/versions",
   {"source": "desktop", "path": "/data/projects/gone.txt"}, s, b)

HP = "/api/preview"
HQ = {"source": "desktop", "snap": LATEST}
PKG = "{\n  \"name\": \"app\",\n  \"version\": \"1.0.0\"\n}\n"
fx("history_preview__text", ["history", "preview_text"], "历史文本预览（A 版：最多 256 KB，truncated 表示截断）", "GET", HP,
   {**HQ, "path": "/data/projects/package.json"}, 200,
   {"path": "/data/projects/package.json", "size": 1733, "mtime": epoch(T_PREV), "kind": "text", "text": PKG, "truncated": False})
fx("history_preview__image", ["history", "preview_image"], "历史图片：预览只给类型，页面用 /api/file?inline=1 取原图", "GET", HP,
   {**HQ, "path": "/data/projects/logo.png"}, 200,
   {"path": "/data/projects/logo.png", "size": 70, "mtime": epoch(T_PREV), "kind": "image"})
fx("history_preview__sensitive", ["history", "sensitive"], "历史里的 .env：和实时一样只给大小和时间，不给内容（决定 #17）", "GET", HP,
   {**HQ, "path": "/data/projects/.env"}, 200,
   {"path": "/data/projects/.env", "size": 310, "mtime": epoch(T_PREV), "kind": "sensitive"})
fx("history_preview__binary", ["history", "binary"], "历史里的压缩包：只给大小和时间", "GET", HP,
   {**HQ, "path": "/data/projects/dist.zip"}, 200,
   {"path": "/data/projects/dist.zip", "size": 48_213, "mtime": epoch(T_PREV), "kind": "binary"})
s, b = err("sensitive", 403, "敏感文件不在浏览器里显示或下载。需要时请用「找回」生成命令，在电脑上恢复")
fx("file__error_sensitive", ["history", "sensitive"], "敏感文件不能经浏览器下载；找回命令照常可以恢复", "GET", "/api/file",
   {**HQ, "path": "/data/projects/.env"}, s, b)
fx("file__image_inline", ["history", "preview_image"], "图片原图（inline=1），假服务按 content_type 返回解码后的字节", "GET", "/api/file",
   {**HQ, "path": "/data/projects/logo.png", "inline": "1"}, 200,
   {"content_type": "image/png", "filename": "logo.png", "data_b64": PNG})
fx("file__download", ["history", "download"], "下载这个版本（attachment）", "GET", "/api/file",
   {**HQ, "path": "/data/projects/package.json"}, 200,
   {"content_type": "application/octet-stream", "filename": "package.json", "data_b64": base64.b64encode(PKG.encode()).decode()})
fx("versions__package_json", ["history", "versions"], "同一个文件在各个时间点的版本；和更早一个相比变了的标 changed", "GET", "/api/versions",
   {"source": "desktop", "path": "/data/projects/package.json"}, 200, {"path": "/data/projects/package.json", "versions": [
       {"snap": LATEST, "time": epoch(T_PREV), "type": "file", "size": 1733, "mtime": epoch(T_PREV), "changed": True},
       {"snap": SNAPS["desktop"][1][0], "time": epoch("2026-12-13T11:00:00Z"), "type": "file", "size": 1690,
        "mtime": epoch("2026-12-13T10:41:00Z"), "changed": False},
       {"snap": OLDEST, "time": epoch("2026-12-12T23:00:00Z"), "type": "file", "size": 1690,
        "mtime": epoch("2026-12-13T10:41:00Z") - 86_400, "changed": True},
   ]})
MID_SNAP = SNAPS["desktop"][1][0]
fx("history__normal", ["history", "folder_history"],
   "文件夹更改记录（正常）：相邻快照的新增/修改/删除/改名，含敏感标记与翻页游标", "GET", "/api/history",
   {"source": "desktop", "path": "/data/projects"}, 200, {
       "path": "/data/projects",
       "rounds": [
           {"snap": LATEST, "prev_snap": MID_SNAP, "time": epoch(T_PREV), "at": T_PREV, "status": "ok",
            "total": 4, "truncated": False, "changes": [
                {"path": "package.json", "op": "mod", "sensitive": False},
                {"path": ".env", "op": "mod", "sensitive": True},
                {"path": "app/main.py", "op": "add", "sensitive": False},
                {"path": "app/new_name.py", "op": "rename", "old_path": "app/old_name.py", "sensitive": False},
            ]},
           {"snap": MID_SNAP, "prev_snap": OLDEST, "time": epoch("2026-12-13T11:00:00Z"), "at": "2026-12-13T11:00:00Z",
            "status": "ok", "total": 1, "truncated": False, "changes": [
                {"path": "legacy.txt", "op": "del", "sensitive": False},
            ]},
       ],
       "scanned": 2,
       "has_more": True,
       "next_before": MID_SNAP,
   })
fx("history__truncated", ["history", "folder_history", "history_truncated"],
   "文件夹更改记录（单轮截断）：一轮改动超过 50 条，标 truncated=true 并给出总数", "GET", "/api/history",
   {"source": "desktop", "path": "/data/notes"}, 200, {
       "path": "/data/notes",
       "rounds": [
           {"snap": LATEST, "prev_snap": MID_SNAP, "time": epoch(T_PREV), "at": T_PREV, "status": "ok",
            "total": 83, "truncated": True, "changes": [
                {"path": f"batch/file-{i:03d}.md", "op": "add", "sensitive": False}
                for i in range(50)
            ]},
       ],
       "scanned": 2,
       "has_more": False,
       "next_before": None,
   })
fx("history__unknown", ["history", "folder_history", "history_unknown"],
   "文件夹更改记录（未知）：某轮 zfs diff 算不出来，明确标 status=unknown 与原因，不当作没改动", "GET", "/api/history",
   {"source": "desktop", "path": "/data/docs"}, 200, {
       "path": "/data/docs",
       "rounds": [
           {"snap": LATEST, "prev_snap": MID_SNAP, "time": epoch(T_PREV), "at": T_PREV, "status": "unknown",
            "reason": "这一轮改动太大或对比失败，无法列出明细", "total": None, "truncated": False, "changes": []},
       ],
       "scanned": 2,
       "has_more": False,
       "next_before": None,
   })
fx("history__empty", ["history", "folder_history", "history_empty"],
   "文件夹更改记录（空）：检查过的相邻轮次里这个文件夹都没有改动", "GET", "/api/history",
   {"source": "laptop", "path": "/home/alice/code"}, 200, {
       "path": "/home/alice/code",
       "rounds": [],
       "scanned": 1,
       "has_more": False,
       "next_before": None,
   })
RC = "/api/restore-command"
fx("restore_command__file", ["history", "restore_command"], "找回一个文件：一次性命令，15 分钟内有效", "POST", RC,
   {**HQ, "path": "/data/projects/package.json"}, 200,
   {"command": "code-vault-restore 'http://pve.example:8080/r/Rt7mXq2LpZ9vB4nK8sWc1dYe'", "expires": epoch(NOW) + 900,
    "note": "在要找回文件的那台电脑上运行。文件放到 /data/restore/ 下，不会覆盖任何已有文件。"})
s, b = err("not_found", 404, "这个时间点里没有这个文件")
fx("restore_command__error_not_found", ["history", "not_found"], "要找回的项在这个时间点里不存在", "POST", RC,
   {**HQ, "path": "/data/projects/gone.txt"}, s, b)
s, b = err("too_many_requests", 429, "找回命令生成得太多，请稍后再试")
fx("restore_command__error_too_many", ["history", "too_many_requests"], "一次性找回命令太多", "POST", RC,
   {**HQ, "path": "/data/projects/app"}, s, b)

# ======================================================================= backup now
BN = "/api/backup-now"
fx("backup_now__ok", ["backup_now"], "已请求立即备份", "POST", BN, {"source": "desktop"}, 200,
   {"ok": True, "note": "已请求。PVE 在下一轮开始备份，两次备份之间最少间隔由 PVE 决定，页面改不了"})
fx("backup_now__offline", ["backup_now", "offline"], "离线电脑也可以请求：连上之后的下一轮备份", "POST", BN, {"source": "laptop"}, 200,
   {"ok": True, "note": "已请求。电脑连上之后，PVE 在下一轮开始备份"})
s, b = err("nothing_selected", 409, "还没有勾选要备份的内容，先勾选再备份")
fx("backup_now__error_nothing_selected", ["backup_now", "nothing_selected"], "什么都没选时不能立即备份", "POST", BN,
   {"source": "spare"}, s, b)
s, b = err("accepted_pending", 202, "已提交，PVE 还没有处理完，稍后刷新页面查看")
fx("backup_now__pending", ["backup_now", "accepted_pending"], "宿主机 20 秒内没处理完（HTTP 202，页面当作提示）", "POST", BN,
   {"source": "studio"}, s, b)

# ======================================================================= login
fx("session__logged_in", ["login"], "已登录", "GET", "/api/session", {}, 200, {"logged_in": True, "password_set": True})
fx("session__logged_out", ["login"], "未登录（页面显示登录框）", "GET", "/api/session", {}, 200, {"logged_in": False, "password_set": True})
fx("session__no_password", ["login"], "还没有设置密码（部署时设置）", "GET", "/api/session", {}, 200,
   {"logged_in": False, "password_set": False})
fx("login__ok", ["login"], "登录成功（真实服务同时设置 HttpOnly 的会话 Cookie）", "POST", "/api/login", {"password": "示例密码"}, 200, {"ok": True})
s, b = err("wrong_password", 401, "密码不对")
fx("login__error_wrong_password", ["login"], "密码不对", "POST", "/api/login", {"password": "错的"}, s, b)
s, b = err("too_many_requests", 429, "密码输错次数太多，请一分钟后再试")
fx("login__error_locked", ["login", "too_many_requests"], "输错太多次，锁一分钟", "POST", "/api/login", {"password": "又错了"}, s, b)
fx("logout__ok", ["login"], "退出登录", "POST", "/api/logout", {}, 200, {"ok": True})

# ======================================================================= change password
PW = "/api/password"
fx("password__ok", ["password_change"], "修改登录密码成功，其他已登录会话失效", "POST", PW,
   {"current": "old-example-pass", "new": "new-example-password"}, 200,
   {"ok": True, "note": "密码已修改，其他设备上的登录已失效"})
s, b = err("wrong_current_password", 403, "现在的密码不对")
fx("password__error_wrong_current", ["password_change"], "现在的密码不对（返回 403，不触发登出）", "POST", PW,
   {"current": "wrong-current-pass", "new": "new-example-password"}, s, b)
s, b = err("invalid", 422, "密码至少 10 个字符")
fx("password__error_short", ["password_change", "invalid"], "新密码不足 10 个字符", "POST", PW,
   {"current": "old-example-pass", "new": "short"}, s, b)
s, b = err("too_many_requests", 429, "密码输错次数太多，请一分钟后再试")
fx("password__error_locked", ["password_change", "too_many_requests"], "连续输错触发限速（与登录共用）", "POST", PW,
   {"current": "locked-current-pass", "new": "new-example-password"}, s, b)

# ======================================================================= remove (archive) a computer
RM = "/api/remove"
RM_RES = "/api/remove/result"
RM_ID = "1765626300-abcdef0123456789"
RM_OK = {
    "ok": True,
    "source": "studio",
    "archived_dataset": "vault/archive/studio-20261213",
    "uninstall": "sudo python3 /usr/local/lib/snapshot-ui/vault-uninstall.py",
    "note": "已移出并封存到 vault/archive/studio-20261213（已有时间点未删除）。请在那台电脑上运行卸载命令撤掉保险库授权。",
}
fx("remove__ok", ["remove_computer"], "移除并封存电脑成功，给出在电脑上运行的卸载命令", "POST", RM,
   {"source": "studio", "confirm": "studio"}, 200, RM_OK)
s, b = err("accepted_pending", 202, "已提交，PVE 还没有处理完，请稍候查看结果")
fx("remove__pending", ["remove_computer", "accepted_pending", "remove_result"],
   "移除操作超过 20 秒（如正在备份或重启同步容器）：返回 202 与编号，页面轮询 /api/remove/result", "POST", RM,
   {"source": "laptop", "confirm": "laptop"}, s, {**b, "request_id": RM_ID})
s, b = err("invalid", 422, "请输入正确的电脑名以确认移除")
fx("remove__error_confirm_mismatch", ["remove_computer", "invalid"], "确认名与电脑名不一致", "POST", RM,
   {"source": "studio", "confirm": "desktop"}, s, b)
s, b = err("not_enrolled", 404, "没有这台电脑")
fx("remove__error_not_enrolled", ["remove_computer"], "要移除的电脑不存在", "POST", RM,
   {"source": "nobody", "confirm": "nobody"}, s, b)
fx("remove_result__pending", ["remove_computer", "remove_result"], "移除请求还在 PVE 队列中处理", "GET", RM_RES,
   {"id": RM_ID}, 200, {"state": "pending", "result": None, "refused": None})
fx("remove_result__done", ["remove_computer", "remove_result"], "移除并封存已完成", "GET", RM_RES,
   {"id": RM_ID}, 200, {"state": "done", "result": {**RM_OK, "source": "laptop",
                                                    "archived_dataset": "vault/archive/laptop-20261213",
                                                    "note": "已移出并封存到 vault/archive/laptop-20261213（已有时间点未删除）。请在那台电脑上运行卸载命令撤掉保险库授权。"},
                        "refused": None})
fx("remove_result__refused", ["remove_computer", "remove_result"], "PVE 拒绝或无法完成移除", "GET", RM_RES,
   {"id": RM_ID}, 200, {"state": "refused", "result": None,
                        "refused": {"code": "host_refused", "message": "快照目录正在被占用，暂时无法封存，请稍后再试"}})
fx("remove_result__unknown", ["remove_computer", "remove_result"], "没有这次移除的记录", "GET", RM_RES,
   {"id": "1765626300-0000000000000000"}, 200, {"state": "unknown", "result": None, "refused": None})

# ======================================================================= add a computer
CODE = "J0inC0de-Example_abcdefghijk"
FP = ["SHA256:6m3xR5S0yW1pQ8kZ2nB7vC4dF9gH0jK1lM2nO3pQ4rS (ssh-ed25519)"]
OLD_FP = ["SHA256:1a2b3c4d5e6f7g8h9i0j1k2l3m4n5o6p7q8r9s0t1uV (ssh-ed25519)"]
JOIN = {"code": CODE, "state": "new", "name": "spare2", "root": "/data", "port": 22, "host": None, "expires": epoch(NOW) + 900,
        "fingerprints": [], "old_fingerprints": [], "host_key_changed": False,
        "has_zfs": None, "hostname": None, "steps": None, "error": None, "already_registered": False, "existing": None}


def jv(**kw):
    return {**JOIN, **kw}


JOIN_CMD = {"command": f"curl -fsS 'http://pve.example:8080/j/{CODE}/install.py' -o /tmp/vault-join.py && echo "
                       "'0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef  /tmp/vault-join.py' | sha256sum -c - "
                       "&& sudo python3 /tmp/vault-join.py",
            "uninstall": "sudo python3 /usr/local/lib/snapshot-ui/vault-uninstall.py"}
fx("join_start__ok", ["join"], "第一步：生成在电脑上运行的命令", "POST", "/api/join",
   {"name": "spare2", "root": "/data", "host": None, "port": 22}, 200, {**jv(), **JOIN_CMD})
s, b = err("invalid", 422, "电脑名只能用小写字母、数字和连字符，最长 32 个字符")
fx("join_start__error_invalid", ["join", "invalid"], "电脑名不合规", "POST", "/api/join",
   {"name": "Spare 2", "root": "/data", "host": None, "port": 22}, s, b)
s, b = err("too_many_requests", 429, "正在进行的添加太多，请先完成或取消")
fx("join_start__error_too_many", ["join", "too_many_requests"], "同时进行的添加太多", "POST", "/api/join",
   {"name": "spare3", "root": "/data", "host": None, "port": 22}, s, b)
for state, extra, states, note in (
    ("new", {}, ["join"], "等电脑上运行命令"),
    ("hello", {"host": "192.0.2.21", "fingerprints": FP, "has_zfs": True, "hostname": "spare2"}, ["join", "fingerprint"],
     "电脑已报到：核对指纹后确认"),
    ("queued", {"host": "192.0.2.21", "fingerprints": FP, "has_zfs": True, "hostname": "spare2"}, ["join"], "已提交给 PVE 登记"),
    ("ready", {"host": "192.0.2.21", "fingerprints": FP, "has_zfs": True, "hostname": "spare2"}, ["join"],
     "PVE 已登记，电脑上的命令正在写授权"),
    ("done", {"host": "192.0.2.21", "fingerprints": FP, "has_zfs": True, "hostname": "spare2",
              "steps": {"account": "ok", "agent": "ok", "authorized": "ok"}}, ["join", "done"], "完成"),
    ("failed", {"host": "192.0.2.21", "fingerprints": FP, "has_zfs": True, "hostname": "spare2",
                "error": "这个名字已经登记给另一台电脑（主机指纹不一致）"}, ["join", "failed"], "PVE 拒绝登记"),
    ("expired", {}, ["join", "expired"], "加入码过期"),
):
    fx(f"join_status__{state}", states, f"添加进度：{note}", "GET", "/api/join", {"code": CODE}, 200, jv(state=state, **extra))
fx("join_status__already_registered", ["join", "already_registered", "rejoin"], "名字已经登记过：会按同一台电脑重新接入", "GET", "/api/join",
   {"code": "J0inC0de-Example_desktop00"}, 200,
   jv(code="J0inC0de-Example_desktop00", name="desktop", state="hello", host="192.0.2.10", fingerprints=FP, has_zfs=True,
      hostname="desktop", already_registered=True))
# 同名电脑重新加入，一直走到完成（还是同一台 desktop：PVE 按同一台电脑重新接入，已有的勾选和时间点不变）
RJ = "J0inC0de-Example_desktop00"
RJV = {"code": RJ, "name": "desktop"}
RJ_SEEN = {"host": "192.0.2.10", "fingerprints": FP, "has_zfs": True, "hostname": "desktop"}
fx("join_start__rejoin", ["join", "already_registered", "rejoin"], "重新加入：名字 desktop 已经登记过，会按同一台电脑重新接入",
   "POST", "/api/join", {"name": "desktop", "root": "/data", "host": None, "port": 22}, 200,
   {**jv(**RJV, already_registered=True), **JOIN_CMD, "command": JOIN_CMD["command"].replace(CODE, RJ)})
for state, extra, note in (
    ("new", {"already_registered": True}, "等电脑上运行命令"),
    ("queued", RJ_SEEN, "已确认，交给 PVE 登记"),
    ("ready", RJ_SEEN, "PVE 已登记（同一台电脑），电脑上的命令正在写授权"),
    ("done", {**RJ_SEEN, "steps": {"account": "ok", "agent": "ok", "authorized": "ok"}}, "完成"),
):
    fx(f"join_status__rejoin_{state}", ["join", "rejoin", *(["done"] if state == "done" else [])], f"重新加入 desktop：{note}",
       "GET", "/api/join", {"code": RJ}, 200, jv(**RJV, state=state, **extra))
fx("join_confirm__rejoin_queued", ["join", "rejoin"], "重新加入 desktop：确认指纹一致，交给 PVE 登记", "POST", "/api/join/confirm",
   {"code": RJ}, 200, jv(**RJV, state="queued", **RJ_SEEN))
fx("join_status__host_key_changed", ["join", "rejoin", "host_key_changed"],
   "重装系统后主机指纹变化：页面展示新旧指纹，用户确认后替换同步容器信任的主机密钥", "GET", "/api/join",
   {"code": RJ}, 200,
   jv(**RJV, state="hello", **RJ_SEEN, already_registered=True, host_key_changed=True, old_fingerprints=OLD_FP))
fx("join_confirm__replace_host_key", ["join", "rejoin", "host_key_changed"],
   "用户核对新旧指纹后确认替换同步容器信任的主机密钥", "POST", "/api/join/confirm",
   {"code": RJ, "replace_host_key": True}, 200, jv(**RJV, state="queued", **RJ_SEEN))
s, b = err("conflict", 409, "这台电脑的主机指纹和原来不一致，请核对新旧指纹后确认替换")
fx("join_confirm__error_host_key_changed", ["join", "rejoin", "host_key_changed", "conflict"],
   "主机指纹变化时未显式确认替换会被拒绝", "POST", "/api/join/confirm",
   {"code": "J0inC0de-Example_changed00"}, s, b)
MM = "J0inC0de-Example_mismatch0"
fx("join_status__name_mismatch", ["join", "name_mismatch", "failed"],
   "电脑上已有配置的电脑名/根目录与页面不一致：当场拒绝，不进入指纹核对，给出「改用电脑上的名字」", "GET", "/api/join",
   {"code": MM}, 200,
   jv(code=MM, name="ubrutn", root="/data", state="failed", host="192.0.2.10", has_zfs=True, hostname="desktop",
      existing={"name": "desktop", "root": "/data"},
      error="这台电脑上已登记为 'desktop'（根目录 '/data'），和页面上填的 'ubrutn'（'/data'）不一样。请改用电脑上的名字重新添加"))
fx("join_confirm__queued", ["join"], "确认指纹一致：交给 PVE 登记", "POST", "/api/join/confirm", {"code": CODE}, 200,
   jv(state="queued", host="192.0.2.21", fingerprints=FP, has_zfs=True, hostname="spare2"))
s, b = err("expired", 410, "加入码不存在或已过期")
fx("join_confirm__error_expired", ["join", "expired"], "确认时加入码已过期", "POST", "/api/join/confirm",
   {"code": "J0inC0de-Example_expired00"}, s, b)
fx("join_cancel__ok", ["join"], "取消这次添加", "POST", "/api/join/cancel", {"code": CODE}, 200, {"ok": True})

# ======================================================================= every listed file can be previewed
TEXT_EXT = (".md", ".txt", ".log", ".py", ".json", ".html")
for (source, path), e in sorted(LISTED["/api/live/preview"].items()):
    if (source, path) in PREVIEWED["/api/live/preview"]:
        continue
    slug = path.replace("/", "_").replace(".", "_").replace("[", "").replace("]", "")
    base = {"size": e["size"], "mtime": e["mtime"]}
    if e["sensitive"]:
        body = {"kind": "sensitive", **base}
    elif path.endswith(TEXT_EXT):
        body = {"kind": "text", **base, "text": f"（{path.rsplit('/', 1)[-1]} 的示例内容）\n"}
    else:
        body = {"kind": "binary", **base}
    fx(f"preview__auto_{source}_{slug}", [f"preview_{body['kind']}"] if body["kind"] == "text" else [body["kind"]],
       "列表里每个文件都能点开预览（自动生成的样例）", "GET", PV, {"source": source, "root": "0", "path": path}, 200, body)
for (source, path), e in sorted(LISTED["/api/preview"].items()):
    if (source, path) in PREVIEWED["/api/preview"]:
        continue
    slug = path.strip("/").replace("/", "_").replace(".", "_").replace("[", "").replace("]", "")
    kind = "sensitive" if cvc.is_sensitive_name(path) else "text" if path.endswith(TEXT_EXT) else "binary"
    body = {"path": path, "size": e["size"], "mtime": e["mtime"], "kind": kind,
            **({"text": f"（{path.rsplit('/', 1)[-1]} 在这个时间点的示例内容）\n", "truncated": False} if kind == "text" else {})}
    fx(f"history_preview__auto_{source}_{slug}", ["history", {"text": "preview_text"}.get(kind, kind)],
       "历史列表里每个文件都能点开预览（自动生成的样例）", "GET", HP, {"source": source, "snap": e["snap"], "path": path}, 200, body)
for (source, path), e in sorted(LISTED["/api/preview"].items()):
    if (source, path) in PREVIEWED["/api/versions"]:
        continue
    slug = path.strip("/").replace("/", "_").replace(".", "_").replace("[", "").replace("]", "")
    snaps = SNAPS[source]  # 新的在前；这个文件在每个时间点都一样，只有最早的那次算「变了」（第一次出现）
    fx(f"versions__auto_{source}_{slug}", ["history", "versions"], "历史列表里每个文件都能看版本（自动生成的样例）", "GET", "/api/versions",
       {"source": source, "path": path}, 200, {"path": path, "versions": [
           {"snap": name, "time": epoch(t), "type": "file", "size": e["size"], "mtime": e["mtime"], "changed": i == len(snaps) - 1}
           for i, (name, t, _complete) in enumerate(snaps)]})

OUT.mkdir(exist_ok=True)
unknown = sorted(p.name for p in OUT.glob("*.json") if p.stem not in MADE)
if unknown:
    sys.exit(f"{OUT} 里有 {len(unknown)} 个不是这次生成的 JSON，已停止，没有写入任何文件：{', '.join(unknown)}\n"
             "以前生成、现在不再需要的样例请自己删除（git rm）；不是样例的文件请换一个目录")
for name, text in MADE.items():
    (OUT / f"{name}.json").write_text(text, encoding="utf-8")
print(len(MADE), "fixtures")
