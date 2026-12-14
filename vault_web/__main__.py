"""启动保险库页面，或重设登录密码。

    python3 -m vault_web serve [--listen 0.0.0.0:8080] [--public-url http://192.168.1.5:8080]
    python3 -m vault_web set-password        # 忘记密码时用：从标准输入读一行

登录密码平时在页面上设置：第一次打开页面时设置，之后在「全局配置」里修改。
"""

from __future__ import annotations

import argparse
import sys

from . import store
from .server import make_server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vault_web")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve")
    serve.add_argument("--listen", default="0.0.0.0:8080")
    serve.add_argument("--public-url", default=None)
    sub.add_parser("set-password")
    args = parser.parse_args(argv)
    if args.cmd == "set-password":
        password = sys.stdin.readline().rstrip("\r\n")
        try:
            store.set_password(password)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print("密码已设置")
        return 0
    host, _, port = args.listen.rpartition(":")
    httpd = make_server((host or "0.0.0.0", int(port)), public_url=args.public_url)
    if not store.has_password():
        print("还没有设置登录密码：第一次打开页面时设置", file=sys.stderr)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
