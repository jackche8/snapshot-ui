#!/usr/bin/env python3
"""对宿主机上的只读小接口做两种检查，install.sh 和 verify.sh 共用。只发请求，不改任何东西。

    gate-probe.py <socket> browse     能否列出一个现有时间点的内容：0 能；1 不能；2 还没有时间点可测
    gate-probe.py <socket> redlines   小接口是否拒绝一切「删除、解锁、改保留期」类请求和越界路径：0 全部拒绝；1 有没拒绝的
"""

from __future__ import annotations

import http.client
import json
import socket
import sys
import urllib.parse
from typing import Any


def call(sock_path: str, method: str, path: str, body: Any = None) -> tuple[int, Any]:
    payload = b"" if body is None else json.dumps(body).encode("utf-8")
    head = [f"{method} {path} HTTP/1.1", "Host: gate", "Connection: close"]
    if body is not None:
        head += ["Content-Type: application/json", f"Content-Length: {len(payload)}"]
    # The whole request goes out in one write. The gate answers a method it does not serve from the
    # headers alone and closes; a body sent in a second write could then meet a closed socket.
    request = "\r\n".join(head + ["", ""]).encode("ascii") + payload
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(60)
        sock.connect(sock_path)
        sock.sendall(request)
        resp = http.client.HTTPResponse(sock, method=method)
        try:
            resp.begin()
            raw = resp.read()
        finally:
            resp.close()
    try:
        return resp.status, json.loads(raw)
    except ValueError:
        return resp.status, None


def browse(sock_path: str) -> int:
    status, data = call(sock_path, "GET", "/v1/sources")
    if status != 200 or not isinstance(data, dict):
        print(f"读不到电脑列表（HTTP {status}）")
        return 1
    tested = 0
    for src in data.get("sources") or []:
        name = src["name"]
        status, snaps = call(sock_path, "GET", "/v1/snapshots?" + urllib.parse.urlencode({"source": name}))
        if status != 200:
            print(f"{name}：读不到时间点列表（HTTP {status}）")
            return 1
        names = snaps.get("snapshots") or []
        if not names:
            continue
        query = urllib.parse.urlencode({"source": name, "snap": names[-1], "path": ""})
        status, _ = call(sock_path, "GET", "/v1/ls?" + query)
        if status != 200:
            print(f"{name}：读不到时间点 {names[-1]} 里的内容（HTTP {status}）")
            return 1
        print(f"{name}：{len(names)} 个时间点，最新的 {names[-1]} 可以浏览")
        tested += 1
    return 0 if tested else 2


def redlines(sock_path: str) -> int:
    status, data = call(sock_path, "GET", "/v1/sources")
    names = [s["name"] for s in (data or {}).get("sources") or []] if status == 200 else []
    source = names[0] if names else "none"
    probes: list[tuple[str, str, Any]] = [
        ("DELETE", "/v1/snapshots?source=" + source, None),
        ("PUT", "/v1/sources", {"name": source}),
        ("POST", "/v1/snapshots", {"source": source, "destroy": True}),
        ("POST", "/v1/release", {"source": source}),
        ("POST", "/v1/retention", {"source": source, "keep_all_days": 0}),
        ("GET", "/v1/destroy?source=" + source, None),
    ]
    for kind in ("destroy", "release", "retention", "prune", "delete_snapshot", "set_keep", "remove_source"):
        probes.append(("POST", "/v1/requests", {"kind": kind, "source": source}))
    bad = 0
    for method, path, body in probes:
        status, _ = call(sock_path, method, path, body)
        if 200 <= status < 300:
            print(f"没有拒绝：{method} {path} {body}")
            bad += 1
    if names:
        status, snaps = call(sock_path, "GET", "/v1/snapshots?" + urllib.parse.urlencode({"source": source}))
        snap = ((snaps or {}).get("snapshots") or ["code-20260101T000000Z-00000000"])[-1]
        for path in ("../../../etc/shadow", "/etc/shadow", "data/../../..", ".zfs/snapshot"):
            for route in ("/v1/ls", "/v1/file", "/v1/tar"):
                query = urllib.parse.urlencode({"source": source, "snap": snap, "path": path})
                status, _ = call(sock_path, "GET", f"{route}?{query}")
                if 200 <= status < 300:
                    print(f"没有拒绝越界路径：{route} {path}")
                    bad += 1
        for snap_name in ("..", "../..", snap + "/..", "."):
            query = urllib.parse.urlencode({"source": source, "snap": snap_name, "path": ""})
            status, _ = call(sock_path, "GET", "/v1/ls?" + query)
            if 200 <= status < 300:
                print(f"没有拒绝越界的时间点名：{snap_name}")
                bad += 1
    print(f"发了 {len(probes)} 个删除、解锁、改保留期类请求" + ("和越界路径请求" if names else "") + ("，全部被拒绝" if not bad else f"，{bad} 个没有被拒绝"))
    return 1 if bad else 0


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[2] not in ("browse", "redlines"):
        print(__doc__, file=sys.stderr)
        return 64
    try:
        return browse(sys.argv[1]) if sys.argv[2] == "browse" else redlines(sys.argv[1])
    except (OSError, http.client.HTTPException, KeyError, TypeError, AttributeError) as exc:
        print(f"连不上小接口：{exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
