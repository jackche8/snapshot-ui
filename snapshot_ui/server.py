"""本机 HTTP 服务：只监听 127.0.0.1，校验 Host 头与来源，所有接口请求必须带启动时生成的 token。"""

from __future__ import annotations

import json
import math
import os
import secrets
import sys
import traceback
import subprocess
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import admin, files, locate, state, vault, zfs
from .restore import Restorer
from .settings import Settings

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
STATIC = {
    "/app.js": "application/javascript; charset=utf-8",
    "/app.css": "text/css; charset=utf-8",
    "/favicon.svg": "image/svg+xml",
}
MAX_BODY = 256 * 1024
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


class App:
    def __init__(self, settings: Settings, port: int):
        self.s = settings
        self.port = port
        self.token = secrets.token_urlsafe(32)
        self.restorer = Restorer(settings.restore_root)
        self.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.allowed_origins = {f"http://{h}" for h in self.allowed_hosts}
        self._roots: tuple[float, dict[str, tuple[str, bool]]] = (0.0, {})
        self._lock = threading.Lock()

    # 浏览根目录白名单：当前配置推出的数据集，加上配置 retired 里已停止备份、仍挂载的数据集
    def roots(self, fresh: bool = False) -> dict[str, tuple[str, bool]]:
        with self._lock:
            at, cached = self._roots
            if not fresh and time.monotonic() - at < 5:
                return cached
        result = state.browse_roots(state.load_config(self.s), zfs.filesystems(self.s))
        with self._lock:
            self._roots = (time.monotonic(), result)
        return result

    def ctx(self, ds: str | None, snap: str | None) -> files.Ctx:
        roots = self.roots()
        if ds not in roots:
            roots = self.roots(fresh=True)
        if not ds or ds not in roots:
            raise files.FileError("bad_root", "这个位置不在备份范围内", 404)
        return files.Ctx(roots[ds][0], snap or "")

    def budget(self) -> files.Budget:
        return files.Budget(self.s.scan_max_dirs, self.s.scan_max_seconds, self.s.scan_max_results)

    def index_html(self) -> bytes:
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        return html.replace("__SNAPSHOT_UI_TOKEN__", self.token).encode()

    def open_folder(self, job_id: str) -> dict:
        job = self.restorer.get(job_id or "")
        folder = job.folder() if job else None
        if not folder:
            return {"ok": False, "error": "找不到这次找回的结果"}
        root = os.path.realpath(self.s.restore_root)
        real = os.path.realpath(folder)
        if real != root and not real.startswith(root + os.sep):
            return {"ok": False, "error": "只能打开找回目录里的文件夹"}
        if not os.path.isdir(real):
            return {"ok": False, "error": "文件夹已不存在"}
        try:
            subprocess.Popen(
                [self.s.xdg_open, real], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True,
            )
        except OSError as exc:
            return {"ok": False, "error": f"无法打开文件夹：{exc.strerror or exc}", "folder": real}
        return {"ok": True, "folder": real}

    def check_dir(self, path: Any) -> dict:
        """添加目录前的预览：所在数据集、会一并备份的其他目录。只读，不改配置。"""
        if not isinstance(path, str) or not path.startswith("/"):
            return {"ok": False, "error": "请输入以 / 开头的完整路径"}
        if not os.path.isdir(path):
            return {"ok": False, "error": "路径不存在或不是文件夹"}
        fss = zfs.filesystems(self.s)
        fs, err = zfs.resolve_dir(path, fss)
        if err or fs is None:
            return {"ok": False, "error": err or "不在 ZFS 上"}
        cfg = state.load_config(self.s)
        real = os.path.realpath(path)
        if real in {os.path.realpath(d) for d in cfg["dirs"]}:
            return {"ok": False, "error": "这个目录已经在备份里"}
        same = [d for d in cfg["dirs"] if (zfs.resolve_dir(d, fss)[0] or zfs.Filesystem("", "", False, None)).name == fs.name]
        return {"ok": True, "path": real, "dataset": fs.name, "mountpoint": fs.mountpoint, "already_covered_by": same}


class Handler(BaseHTTPRequestHandler):
    server_version = "snapshot-ui"
    sys_version = ""
    app: App

    def log_message(self, fmt: str, *args: Any) -> None:  # 只记录错误，避免日志里出现路径
        pass

    # ---------- 输出 ----------
    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", CSP)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code: int, payload: Any) -> None:
        """严格 JSON：不输出 NaN / Infinity。万一某处漏网，把非有限数值降为 null 再输出，接口照常可用。"""
        try:
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        except ValueError:
            body = json.dumps(_finite_only(payload), ensure_ascii=False, allow_nan=False)
        self._send(code, body.encode(), "application/json; charset=utf-8")

    def _crash(self, exc: BaseException) -> None:
        """意外错误：记到标准错误（不含请求内容），给前端一个可见的错误，而不是断开连接。"""
        traceback.print_exception(exc, file=sys.stderr)
        try:
            self._fail(500, f"服务内部错误：{type(exc).__name__}", "internal")
        except OSError:
            pass

    def _fail(self, code: int, error: str, kind: str = "forbidden") -> None:
        self._json(code, {"ok": False, "code": kind, "error": error})

    # ---------- 访问控制 ----------
    def _guard(self, api: bool) -> bool:
        app = self.app
        if self.client_address[0] != "127.0.0.1":
            self._fail(403, "只接受本机访问")
            return False
        if (self.headers.get("Host") or "").lower() not in app.allowed_hosts:
            self._fail(421, "地址不正确，请用 http://localhost:%d/ 打开" % app.port, "bad_host")
            return False
        site = self.headers.get("Sec-Fetch-Site")
        origin = self.headers.get("Origin")
        if origin is not None and origin not in app.allowed_origins:
            self._fail(403, "拒绝跨站请求", "cross_site")
            return False
        if api:
            if site is not None and site not in ("same-origin", "none"):
                self._fail(403, "拒绝跨站请求", "cross_site")
                return False
            if not secrets.compare_digest(self.headers.get("X-Snapshot-Token") or "", app.token):
                self._fail(403, "页面已过期，请刷新后重试", "bad_token")
                return False
        elif site is not None and site not in ("same-origin", "none") and self.headers.get("Sec-Fetch-Mode") != "navigate":
            self._fail(403, "拒绝跨站请求", "cross_site")
            return False
        return True

    # ---------- 路由 ----------
    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_GET(self) -> None:  # noqa: N802
        url = urlsplit(self.path)
        api = url.path.startswith("/api/")
        if not self._guard(api):
            return
        q = {k: v[-1] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
        try:
            if url.path in ("/", "/index.html"):
                self._send(200, self.app.index_html(), "text/html; charset=utf-8")
            elif url.path in STATIC:
                self._send(200, (WEB_DIR / url.path.lstrip("/")).read_bytes(), STATIC[url.path])
            elif url.path == "/api/status":
                self._json(200, state.build_status(self.app.s))
            elif url.path == "/api/list":
                self._json(200, files.list_dir(self.app.ctx(q.get("ds"), q.get("snap")), q.get("path", "")))
            elif url.path == "/api/search":
                ctx = self.app.ctx(q.get("ds"), q.get("snap"))
                self._json(200, files.search(ctx, q.get("path", ""), q.get("q", ""), self.app.budget()))
            elif url.path == "/api/deleted":
                ctx = self.app.ctx(q.get("ds"), q.get("snap"))
                self._json(200, files.deleted_since(ctx, q.get("path", ""), self.app.budget()))
            elif url.path == "/api/vault/check":
                self._json(200, admin.check_dir(self.app.s, q.get("path")))
            elif url.path == "/api/vault/preview":
                self._json(200, admin.preview(self.app.s, q.get("path"), q.get("depth", "2")))
            elif url.path.startswith("/api/restore/"):
                job = self.app.restorer.get(url.path.rsplit("/", 1)[-1])
                if job is None:
                    self._fail(404, "找不到这次找回任务", "missing")
                else:
                    self._json(200, job.public())
            else:
                self._fail(404, "没有这个页面", "missing")
        except files.FileError as exc:
            self._fail(exc.status, exc.message, exc.code)
        except zfs.CmdError as exc:
            self._fail(503, str(exc), "zfs")
        except Exception as exc:  # noqa: BLE001
            self._crash(exc)

    def do_POST(self) -> None:  # noqa: N802
        url = urlsplit(self.path)
        if not self._guard(True):
            return
        if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
            self._fail(415, "请求格式不正确", "bad_request")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            self._fail(413, "请求太大", "bad_request")
            return
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            self._fail(400, "请求格式不正确", "bad_request")
            return
        app = self.app
        try:
            if url.path == "/api/restore":
                job = app.restorer.start(app.ctx(body.get("ds"), body.get("snap")), body.get("paths"))
                self._json(200, job.public())
            elif url.path == "/api/open-folder":
                self._json(200, app.open_folder(str(body.get("job") or "")))
            elif url.path == "/api/config/check-dir":
                self._json(200, app.check_dir(body.get("path")))
            elif url.path == "/api/vault/candidates":
                root = app.s.vault_root or state.load_config(app.s)["vault"].get("root") or "/data"
                self._json(200, locate.find(app.s, root, body.get("name"), body.get("children")))
            elif url.path == "/api/vault/now":
                vcfg = state.load_config(app.s)["vault"]
                self._json(200, vault.request_now(app.s, state.now_ts(app.s), vcfg.get("source_name"), dirs_empty=not vcfg["dirs"]))
            elif url.path == "/api/config":
                action = str(body.get("action") or "")
                held = vault.managed(app.s) if action in admin.VAULT_DIR_ACTIONS else None
                if held:  # 保险库目录和排除规则已改由 PVE 页面管理：本机不再改，只给出页面地址
                    self._json(200, {"ok": False, "managed": True, "url": held["url"],
                                     "error": "保险库目录现在在 PVE 页面上管理，请到那里修改"})
                    return
                result = admin.call(app.s, action, body.get("args") or [])
                app.roots(fresh=True)
                self._json(200, result)
            else:
                self._fail(404, "没有这个接口", "missing")
        except files.FileError as exc:
            self._fail(exc.status, exc.message, exc.code)
        except zfs.CmdError as exc:
            self._fail(503, str(exc), "zfs")
        except Exception as exc:  # noqa: BLE001
            self._crash(exc)


def _finite_only(v: Any) -> Any:
    """把非有限浮点数换成 None（显式栈，不递归）。"""
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if not isinstance(v, (dict, list)):
        return v
    out: Any = {} if isinstance(v, dict) else []
    stack = [(v, out)]
    while stack:
        src, dst = stack.pop()
        pairs = src.items() if isinstance(src, dict) else enumerate(src)
        for k, x in pairs:
            if isinstance(x, float):
                x = x if math.isfinite(x) else None
            elif isinstance(x, (dict, list)):
                y: Any = {} if isinstance(x, dict) else []
                stack.append((x, y))
                x = y
            if isinstance(dst, dict):
                dst[k] = x
            else:
                dst.append(x)
    return out


def make_server(settings: Settings, port: int, host: str = "127.0.0.1") -> tuple[ThreadingHTTPServer, App]:
    app = App(settings, port)
    handler = type("BoundHandler", (Handler,), {"app": app})
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    if port == 0:
        app.port = httpd.server_address[1]
        app.allowed_hosts = {f"127.0.0.1:{app.port}", f"localhost:{app.port}"}
        app.allowed_origins = {f"http://{h}" for h in app.allowed_hosts}
    return httpd, app
