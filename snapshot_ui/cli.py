"""命令行：serve 启动本机服务。"""

from __future__ import annotations

import argparse
import resource
import sys

from .server import make_server
from .settings import Settings


def _raise_fd_limit() -> None:
    """找回深层文件夹时每层占两个目录描述符：把软上限提到 8192（不超过硬上限），避免默认 1024 不够用。"""
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        want = 8192 if hard == resource.RLIM_INFINITY else min(8192, hard)
        if soft != resource.RLIM_INFINITY and soft < want:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    except (ValueError, OSError):
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="snapshot_ui", description="备份与找回：本机快照浏览与找回")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="启动本机网页服务（只监听 127.0.0.1）")
    serve.add_argument("--port", type=int, default=4330)
    args = parser.parse_args(argv)

    if args.cmd == "serve":
        _raise_fd_limit()
        try:
            httpd, app = make_server(Settings(), args.port)
        except OSError as exc:
            print(f"无法监听 127.0.0.1:{args.port}：{exc.strerror or exc}", file=sys.stderr)
            return 1
        print(f"备份与找回：http://localhost:{app.port}/", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
    return 0
