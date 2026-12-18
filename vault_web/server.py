"""保险库页面的 HTTP 接口。

登录后才能用 /api/ 下的接口；/j/<加入码>/ 和 /r/<找回票据> 凭一次性的码访问，供电脑上运行的命令使用。
ROUTES 是全部接口（与 vault_web/contract.py 的 ENDPOINTS 相同），其中没有删除快照、释放锁、修改保留期的接口，
也没有任何接口能做到这些事。/api/ 的请求先按契约检查结构，错误一律是契约的格式 {ok:false, error:{code, message}}；
/j/ 和 /r/ 由电脑上的命令读取（join.py、各电脑上已装的 code-vault-restore），沿用 A 版的 {error: 文字}。
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import tarfile
import traceback
import urllib.parse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import contract
from .gate import Gate, GateError
from .service import UNINSTALL_COMMAND, Service, ServiceError
from .store import Store, has_password

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = PROJECT_ROOT / "web" / "pve"
STATIC = {
    "/app.js": "application/javascript; charset=utf-8",
    "/logic.js": "application/javascript; charset=utf-8",
    "/dom.js": "application/javascript; charset=utf-8",
    "/api.js": "application/javascript; charset=utf-8",
    "/ui-chrome.js": "application/javascript; charset=utf-8",
    "/ui-browse.js": "application/javascript; charset=utf-8",
    "/ui-scope.js": "application/javascript; charset=utf-8",
    "/ui-dialogs.js": "application/javascript; charset=utf-8",
    "/app.css": "text/css; charset=utf-8",
    "/favicon.svg": "image/svg+xml",
}
MAX_BODY = 64 * 1024
# 太大的请求体报哪个错误码：勾选请求只有勾选本身会大，试算比保存多一个 dry_run，所以在上限附近两者都报
# selection_too_large，不会一个报请求太大、一个报勾选太大（主管裁决，审查 2rr 之后）
TOO_LARGE = {"/api/selection": "selection_too_large"}
COOKIE = "vault_session"
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
HOST_RE = re.compile(r"^[A-Za-z0-9.\-]{1,253}(:[0-9]{1,5})?$|^\[[0-9A-Fa-f:]{2,45}\](:[0-9]{1,5})?$")
CODE_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")
# 装到电脑上的文件（加入命令下载的包里只有这些）
PC_BUNDLE = (
    ("system/zfs-vault-agent", "zfs-vault-agent"),
    ("system/code_vault_common.py", "code_vault_common.py"),
    ("system/code-vault-restore", "code-vault-restore"),
    ("system/zfs-autosnap", "zfs-autosnap"),
    ("system/zfs-autosnap-admin", "zfs-autosnap-admin"),
    ("system/org.ppbox.zfs-autosnap.policy", "org.ppbox.zfs-autosnap.policy"),
    ("deploy/pc/uninstall.py", "vault-uninstall.py"),
)

# 全部接口：(方法, 路径) → (处理函数名, 是否需要登录)。
ROUTES: dict[tuple[str, str], tuple[str, bool]] = {
    ("GET", "/api/session"): ("session", False),
    ("POST", "/api/login"): ("login", False),
    ("POST", "/api/password"): ("password", True),
    ("POST", "/api/logout"): ("logout", True),
    ("GET", "/api/overview"): ("overview", True),
    ("GET", "/api/live/ls"): ("live_ls", True),
    ("GET", "/api/live/preview"): ("live_preview", True),
    ("GET", "/api/selection"): ("selection_get", True),
    ("POST", "/api/selection"): ("selection_post", True),
    ("GET", "/api/selection/result"): ("selection_result", True),
    ("GET", "/api/snapshots"): ("snapshots", True),
    ("GET", "/api/ls"): ("ls", True),
    ("GET", "/api/preview"): ("preview", True),
    ("GET", "/api/file"): ("file", True),
    ("GET", "/api/versions"): ("versions", True),
    ("GET", "/api/history"): ("history", True),
    ("POST", "/api/backup-now"): ("backup_now", True),
    ("POST", "/api/restore-command"): ("restore_command", True),
    ("POST", "/api/remove"): ("remove", True),
    ("GET", "/api/remove/result"): ("remove_result", True),
    ("POST", "/api/join"): ("join_start", True),
    ("GET", "/api/join"): ("join_status", True),
    ("POST", "/api/join/confirm"): ("join_confirm", True),
    ("POST", "/api/join/cancel"): ("join_cancel", True),
}
# 凭加入码访问（电脑上的命令用）：/j/<码>/<动作>
JOIN_ROUTES = {("GET", "install.py"), ("GET", "bundle.tar"), ("POST", "hello"), ("GET", "wait"), ("POST", "done")}


def build_bundle() -> bytes:
    """装到电脑上的文件打成一个包；内容固定时字节也固定，加入命令里带着它的 SHA-256。"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for src, name in PC_BUNDLE:
            data = (PROJECT_ROOT / src).read_bytes()
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), 0o644, 0
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class App:
    def __init__(self, service: Service, store: Store, public_url: str | None = None) -> None:
        self.service, self.store = service, store
        self.public_url = public_url.rstrip("/") if public_url else None
        self.bundle = build_bundle()
        self.bundle_sha256 = hashlib.sha256(self.bundle).hexdigest()
        self.join_template = (PROJECT_ROOT / "deploy" / "pc" / "join.py").read_text(encoding="utf-8")

    def base_url(self, host_header: str | None) -> str:
        """写进命令里的页面地址：优先用部署时配置的地址；否则用浏览器访问时的地址。"""
        if self.public_url:
            return self.public_url
        if not host_header or not HOST_RE.fullmatch(host_header):
            raise ServiceError("internal", "无法确定页面地址，请在部署配置里设置 public_url")
        return f"http://{host_header}"

    def install_script(self, join: dict[str, Any], base_url: str) -> bytes:
        params = {"base_url": base_url, "code": join["code"], "name": join["name"], "root": join["root"],
                  "bundle_sha256": self.bundle_sha256}
        line = "PARAMS = json.loads(" + repr(json.dumps(params, ensure_ascii=True)) + ")"
        if "PARAMS = None  # @PARAMS@" not in self.join_template:
            raise ServiceError("internal", "加入脚本模板损坏")
        return self.join_template.replace("PARAMS = None  # @PARAMS@", line, 1).encode("utf-8")

    def join_command(self, join: dict[str, Any], base_url: str) -> dict[str, str]:
        script = self.install_script(join, base_url)
        digest = hashlib.sha256(script).hexdigest()
        url = f"{base_url}/j/{join['code']}/install.py"
        return {
            "command": f"curl -fsS '{url}' -o /tmp/vault-join.py && echo '{digest}  /tmp/vault-join.py' | sha256sum -c - "
                       "&& sudo python3 /tmp/vault-join.py",
            "uninstall": UNINSTALL_COMMAND,
        }


class Handler(BaseHTTPRequestHandler):
    server_version = "vault-web"
    protocol_version = "HTTP/1.1"
    # 回答分两次写出去（先头，后正文）。不关 Nagle 的话，正文要等浏览器确认收到了头才发，而浏览器在一条用过的连接上是
    # 晚确认的（Linux 上约 40 毫秒，有的系统更久）：同一条连接上接着来的每个请求都白等这么久
    disable_nagle_algorithm = True
    app: App

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    # ---------- 输出 ----------
    def _head(self, status: int, ctype: str, length: int | None, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        if length is not None:
            self.send_header("Content-Length", str(length))
        else:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def _json(self, status: int, obj: Any, extra: dict[str, str] | None = None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._head(status, "application/json; charset=utf-8", len(body), extra)
        self.wfile.write(body)

    def _fail(self, status: int, message: str) -> None:
        """/j/、/r/ 和页面文件的错误（A 版格式，电脑上的命令读它）。"""
        self._json(status, {"ok": False, "error": message})

    def _error(self, code: str, message: str | None = None, request_id: str | None = None) -> None:
        """/api/ 的错误：只经 contract.error_body，状态码由错误码决定。"""
        self._json(*contract.error_body(code, message, request_id))

    def _refuse(self, api: bool, code: str, message: str | None, request_id: str | None = None) -> None:
        if api:
            self._error(code, message, request_id)
        else:
            status, body = contract.error_body(code, message)
            self._fail(status, body["error"]["message"])

    def _pipe(self, conn: Any, resp: Any) -> None:
        try:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)
        finally:
            conn.close()

    # ---------- 输入 ----------
    def _session(self) -> str | None:
        try:
            jar = SimpleCookie(self.headers.get("Cookie") or "")
        except Exception:  # noqa: BLE001
            return None
        return jar[COOKIE].value if COOKIE in jar else None

    def _drop(self, length: int) -> None:
        while length > 0:
            chunk = self.rfile.read(min(MAX_BODY, length))
            if not chunk:
                return
            length -= len(chunk)

    def _body(self, path: str) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length > MAX_BODY:
            # 太大的请求体也读完（分块读，读了就丢）再回答：对方还在发的时候就回答并关连接，对方的发送会失败，
            # 读不到这个回答
            self._drop(length)
            raise ServiceError(TOO_LARGE.get(path, "request_too_large"))
        if length < 0:
            self.close_connection = True  # 不知道请求体有多长，读不完：不能留在连接里被当成下一个请求
            raise ServiceError(TOO_LARGE.get(path, "request_too_large"))
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            raise ServiceError("invalid", "请求格式不正确") from None
        if not isinstance(data, dict):
            raise ServiceError("invalid", "请求格式不正确")
        return data

    def _same_origin(self) -> bool:
        """改动类请求必须来自页面自己：带自定义请求头，而且 Origin（如果有）和 Host 一致。"""
        if self.headers.get("X-Requested-With") != "vault-web":
            return False
        origin = self.headers.get("Origin")
        return origin is None or urllib.parse.urlsplit(origin).netloc == (self.headers.get("Host") or "")

    # ---------- 分发 ----------
    def _dispatch(self, method: str) -> None:
        url = urllib.parse.urlsplit(self.path)
        q = {k: v[-1] for k, v in urllib.parse.parse_qs(url.query, keep_blank_values=True).items()}
        api = url.path.startswith("/api/")
        try:
            # 请求体先整个读完（超过上限的读了就丢），再做任何判断：这样被拒绝的请求也不会在连接里留下没读的数据
            self._posted = self._body(url.path) if method == "POST" else {}
            if url.path.startswith("/j/"):
                self._join_route(method, url.path)
            elif url.path.startswith("/r/") and method == "GET":
                self._restore(url.path[3:])
            elif api:
                route = ROUTES.get((method, url.path))
                if route is None:
                    self._error("no_route")
                    return
                name, need_login = route
                if need_login and not self.app.store.session_ok(self._session()):
                    self._error("unauthorized")
                    return
                if method == "POST" and not self._same_origin():
                    self._error("forbidden_origin")
                    return
                data = q if method == "GET" else self._posted
                if contract.validate_request(method, url.path, data):
                    self._error("invalid")
                    return
                getattr(self, "r_" + name)(data)
            elif method == "GET" and url.path in ("/", "/index.html"):
                body = (WEB_DIR / "index.html").read_bytes()
                self._head(200, "text/html; charset=utf-8", len(body), {"Content-Security-Policy": CSP})
                self.wfile.write(body)
            elif method == "GET" and url.path in STATIC:
                body = (WEB_DIR / url.path.lstrip("/")).read_bytes()
                self._head(200, STATIC[url.path], len(body))
                self.wfile.write(body)
            else:
                self._fail(404, "没有这个页面")
        except ServiceError as exc:
            self._refuse(api, exc.code, exc.message, exc.request_id)
        except GateError as exc:
            self._refuse(api, _gate_code(exc), _gate_zh(exc))
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except FileNotFoundError:
            if api:
                self._error("internal", "页面文件缺失")
            else:
                self._fail(404, "页面文件缺失")
        except Exception:  # noqa: BLE001  细节只写进服务日志（journalctl -u vault-web），不给到页面
            traceback.print_exc()
            self._refuse(api, "internal", None)

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    # ---------- 登录 ----------
    def r_session(self, _q: dict[str, Any]) -> None:
        self._json(200, {"logged_in": self.app.store.session_ok(self._session()), "password_set": has_password()})

    def r_login(self, body: dict[str, Any]) -> None:
        if self.app.store.locked():
            self._error("too_many_requests", "密码输错次数太多，请一分钟后再试")
            return
        token = self.app.store.login(body.get("password"))
        if token is None:
            self._error("wrong_password")
            return
        self._json(200, {"ok": True}, {"Set-Cookie": f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200"})

    def r_password(self, body: dict[str, Any]) -> None:
        try:
            res = self.app.store.change_password(self._session(), body.get("current"), body.get("new"))
        except ValueError as exc:
            self._error("invalid", str(exc))
            return
        if res == "locked":
            self._error("too_many_requests", "密码输错次数太多，请一分钟后再试")
            return
        if res == "wrong":
            self._error("wrong_current_password")
            return
        self._json(200, {"ok": True, "note": "密码已修改，其他设备上的登录已失效"})

    def r_logout(self, _body: dict[str, Any]) -> None:
        self.app.store.logout(self._session())
        self._json(200, {"ok": True}, {"Set-Cookie": f"{COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"})

    # ---------- 只读 ----------
    def r_overview(self, _q: dict[str, Any]) -> None:
        self._json(200, self.app.service.overview())

    def r_live_ls(self, q: dict[str, Any]) -> None:
        self._json(200, self.app.service.live_ls(q))

    def r_live_preview(self, q: dict[str, Any]) -> None:
        self._json(200, self.app.service.live_preview(q))

    def r_selection_get(self, q: dict[str, Any]) -> None:
        self._json(200, self.app.service.selection_get(q))

    def r_selection_post(self, body: dict[str, Any]) -> None:
        self._json(200, self.app.service.selection_post(body))

    def r_selection_result(self, q: dict[str, Any]) -> None:
        self._json(200, self.app.service.selection_result(q))

    def r_snapshots(self, q: dict[str, Any]) -> None:
        self._json(200, self.app.service.snapshots(q.get("source")))

    def r_ls(self, q: dict[str, Any]) -> None:
        self._json(200, self.app.service.ls(q))

    def r_preview(self, q: dict[str, Any]) -> None:
        self._json(200, self.app.service.preview(q))

    def r_versions(self, q: dict[str, Any]) -> None:
        self._json(200, self.app.service.versions(q))

    def r_history(self, q: dict[str, Any]) -> None:
        self._json(200, self.app.service.history(q))

    def r_file(self, q: dict[str, Any]) -> None:
        """下载单个文件；inline=1 且是图片时按图片给出（用于预览）。内容一律不当作网页执行。"""
        conn, resp, name, image = self.app.service.open_file(q)
        inline = q.get("inline") == "1" and image is not None
        quoted = urllib.parse.quote(name, safe="")
        extra = {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
                 "Content-Disposition": ("inline" if inline else "attachment") + f"; filename*=UTF-8''{quoted}"}
        self._head(200, image if inline and image else "application/octet-stream", int(resp.headers.get("Content-Length") or 0), extra)
        self._pipe(conn, resp)

    # ---------- 改动：立即备份、找回命令 ----------
    def r_backup_now(self, body: dict[str, Any]) -> None:
        self._json(200, self.app.service.backup_now(body))

    def r_restore_command(self, body: dict[str, Any]) -> None:
        self._json(200, self.app.service.restore_ticket(body, self.app.base_url(self.headers.get("Host"))))

    def r_remove(self, body: dict[str, Any]) -> None:
        self._json(200, self.app.service.remove(body))

    def r_remove_result(self, q: dict[str, Any]) -> None:
        self._json(200, self.app.service.remove_result(q))

    def r_join_start(self, body: dict[str, Any]) -> None:
        view = self.app.service.join_start(body)
        join = self.app.store.join(view["code"]) or {}
        self._json(200, {**view, **self.app.join_command(join, self.app.base_url(self.headers.get("Host")))})

    def r_join_status(self, q: dict[str, Any]) -> None:
        self._json(200, self.app.service.join_status(q.get("code")))

    def r_join_confirm(self, body: dict[str, Any]) -> None:
        self._json(200, self.app.service.join_confirm(body))

    def r_join_cancel(self, body: dict[str, Any]) -> None:
        self._json(200, self.app.service.join_cancel(body))

    # ---------- 凭一次性的码访问 ----------
    def _join_route(self, method: str, path: str) -> None:
        parts = path.split("/")
        if len(parts) != 4 or not CODE_RE.fullmatch(parts[2]) or (method, parts[3]) not in JOIN_ROUTES:
            self._fail(404, "没有这个地址")
            return
        code, action = parts[2], parts[3]
        app = self.app
        if action in ("install.py", "bundle.tar"):
            join = app.store.join(code)
            if join is None or join["expires"] <= app.store.now():
                self._fail(410, "加入码不存在或已过期，请在页面上重新生成命令")
                return
            body = app.bundle if action == "bundle.tar" else app.install_script(join, app.base_url(self.headers.get("Host")))
            self._head(200, "application/octet-stream", len(body))
            self.wfile.write(body)
        elif action == "hello":
            self._json(200, app.service.join_hello(code, self._posted, self.client_address[0]))
        elif action == "wait":
            self._json(200, app.service.join_wait(code))
        else:
            self._json(200, app.service.join_done(code, self._posted))

    def _restore(self, ticket: str) -> None:
        if not CODE_RE.fullmatch(ticket):
            self._fail(404, "没有这个地址")
            return
        conn, resp, item = self.app.service.open_ticket(ticket)
        self._head(200, "application/x-tar", None, {
            "X-Restore-Snapshot": item["snap"], "X-Restore-Path": urllib.parse.quote(item["path"], safe="/")})
        self._pipe(conn, resp)


_GATE_ZH = {
    "unknown source": "没有这台电脑", "invalid source name": "没有这台电脑", "invalid snapshot name": "时间点不正确",
    "not found": "找不到这个文件或文件夹，或者这个时间点已经不在了", "not a directory": "这不是文件夹",
    "not a folder": "这不是文件夹", "not a regular file": "这不是普通文件", "invalid path": "路径不正确",
    "cannot open": "打不开（可能是链接或特殊文件）", "cannot stat": "读不到这个文件的信息",
    "only folders and regular files can be opened": "只能打开文件夹和普通文件（链接不会被跟随）",
    "too many pending requests": "待处理的请求太多，请稍后再试", "request queue is not writable": "PVE 暂时无法接收请求",
}


def _gate_code(exc: GateError) -> str:
    """gate 的拒绝对应的契约错误码（按 HTTP 状态；404 里分出「没有这台电脑」）。"""
    if exc.status == 404:
        return "not_enrolled" if exc.message in ("unknown source", "invalid source name") else "not_found"
    return {400: "invalid", 403: "unreadable", 413: "request_too_large", 429: "too_many_requests"}.get(
        exc.status, "host_unavailable")


def _gate_zh(exc: GateError) -> str:
    return _GATE_ZH.get(exc.message, exc.message if re.search(r"[一-鿿]", exc.message) else "读取失败，请稍后再试")


def make_server(listen: tuple[str, int], *, gate: Gate | None = None, store: Store | None = None,
                public_url: str | None = None) -> ThreadingHTTPServer:
    store = store or Store()
    app = App(Service(gate or Gate(), store, now=store.now), store, public_url)
    handler = type("BoundHandler", (Handler,), {"app": app})
    httpd = ThreadingHTTPServer(listen, handler)
    httpd.daemon_threads = True
    httpd.app = app  # type: ignore[attr-defined]
    return httpd
