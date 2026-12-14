"""和宿主机只读小接口（system/code-vault-gate）通信：Unix 套接字上的 HTTP。"""

from __future__ import annotations

import http.client
import json
import os
import socket
import urllib.parse
from typing import Any

from snapshot_ui.contract import common

DEFAULT_SOCKET = "/run/code-vault-gate/gate.sock"
# 网页能向宿主机提出的全部请求种类。宿主机一侧还有同样的白名单（code-vault-gate、code-vault-intake）。
REQUEST_KINDS = ("selection", "backup_now", "join")


class GateError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status, self.message = status, message


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("gate", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._path)
        self.sock = sock


class Gate:
    def __init__(self, socket_path: str | None = None, timeout: float | None = None) -> None:
        self.socket_path = socket_path or os.environ.get("CODE_VAULT_GATE_SOCKET", DEFAULT_SOCKET)
        # 超时只有一个来源（common 的 LIVE_* 链，审查 st3 N3）：比 gate 等实时浏览的整个期限长，实时回答不会被这里截断
        self.timeout = common().LIVE_WEB_SECONDS if timeout is None else timeout

    def _request(self, method: str, path: str, params: dict[str, Any] | None, body: bytes | None,
                 timeout: float | None = None) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        query = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
        conn = _UnixConnection(self.socket_path, timeout or self.timeout)
        try:
            headers = {"Content-Type": "application/json"} if body is not None else {}
            conn.request(method, path + ("?" + query if query else ""), body=body, headers=headers)
            return conn, conn.getresponse()
        except (OSError, http.client.HTTPException):
            conn.close()
            raise GateError(503, "连不上 PVE 宿主机上的只读接口") from None

    def _json(self, method: str, path: str, params: dict[str, Any] | None = None, body: bytes | None = None) -> dict[str, Any]:
        conn, resp = self._request(method, path, params, body)
        try:
            raw = resp.read(8 * 1024 * 1024 + 1)
        except (OSError, http.client.HTTPException):
            raise GateError(503, "PVE 宿主机上的只读接口没有回应") from None
        finally:
            conn.close()
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise GateError(502, "PVE 宿主机上的只读接口回应无法读取") from None
        if resp.status != 200 or not isinstance(data, dict):
            raise GateError(resp.status, str(data.get("error") if isinstance(data, dict) else "") or "请求失败")
        return data

    def get(self, route: str, /, **params: Any) -> dict[str, Any]:
        return self._json("GET", route, params)

    def post_request(self, body: dict[str, Any]) -> str:
        """提交一个请求，返回请求编号。种类不在白名单里时直接拒绝，不发往宿主机。"""
        if body.get("kind") not in REQUEST_KINDS:
            raise GateError(400, "不支持的请求种类")
        data = self._json("POST", "/v1/requests", body=json.dumps(body, ensure_ascii=False).encode("utf-8"))
        return str(data["id"])

    def open(self, route: str, /, **params: Any) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        """文件内容或 tar 流；调用方读完后关闭连接。出错时读出错误说明并抛出 GateError。"""
        conn, resp = self._request("GET", route, params, None, timeout=600)
        if resp.status != 200:
            try:
                msg = json.loads(resp.read(65536).decode("utf-8")).get("error", "")
            except (ValueError, UnicodeDecodeError, OSError, AttributeError):
                msg = ""
            conn.close()
            raise GateError(resp.status, msg or "读取失败")
        return conn, resp
