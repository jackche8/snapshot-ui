"""防删保护里「异地备份」一行：保险库由 PVE 管理，本机只给出 PVE 保险库页面的地址和固定的保留规则。

保险库备份哪些内容、每一轮的结果和快照列表都在 PVE 的保险库页面上看；本机不收报告，也不能请求立即备份。
页面地址以加入命令写下的标记文件（root 所有）为准，其次用部署时写进用户服务的 SNAPSHOT_UI_PVE_URL。"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import stat
import urllib.parse
from typing import Any

from .contract import RETENTION_TEXT
from .settings import Settings

HOW = "PVE 定时同步代码目录并拍快照加锁，本机无法删除那边的历史"
NO_URL = "这台电脑上没有保险库页面的地址：还没有加入保险库，或加入时没有记录地址"
MARKER_MAX_BYTES = 4096

MANAGED_URL_RE = re.compile(r"^https?://[A-Za-z0-9.\-\[\]:]{1,255}(/[A-Za-z0-9._~/\-]{0,200})?$")
HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
NUMERIC_LABEL_RE = re.compile(r"^(?:[0-9]+|0[xX][0-9A-Fa-f]*)$")  # 浏览器把最后一段是数字的主机一律当 IPv4 解析


def usable_url(raw: Any) -> str | None:
    """PVE 页面地址能不能当链接用（标记文件和 SNAPSHOT_UI_PVE_URL 都用这一个判断）：只允许 http(s)、
    一个主机名或 IP、可选的端口 1–65535 和不带参数的路径；不带账号密码、查询串和 #。不能用时为 None。"""
    if not isinstance(raw, str) or not MANAGED_URL_RE.fullmatch(raw):
        return None
    try:
        parts = urllib.parse.urlsplit(raw)
        port = parts.port  # 不是 1–65535 的数字时抛 ValueError
    except ValueError:
        return None
    host = parts.hostname or ""
    if parts.netloc.endswith(":") or port == 0 or parts.username is not None or parts.query or parts.fragment:
        return None
    try:
        ipaddress.ip_address(host)
    except ValueError:
        labels = host.split(".")
        # 不是合法 IP 的「数字地址」（999.1.1.1、1.2.3、01.2.3.4、0x7f.1）不能当主机名放过
        if parts.netloc.startswith("[") or NUMERIC_LABEL_RE.fullmatch(labels[-1]) \
                or not all(HOST_LABEL_RE.fullmatch(label) for label in labels):
            return None
    return raw


def _marker_url(path: str) -> str | None:
    """加入命令写下的标记文件里的地址：必须是普通文件、属于 root（或运行本页面的用户）、不超过 4 KiB 的 JSON。"""
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_uid not in (0, os.geteuid()) or st.st_size > MARKER_MAX_BYTES:
            return None
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return usable_url(data.get("url") if isinstance(data, dict) else None)


def pve_link(s: Settings) -> str | None:
    """PVE 保险库页面的地址：标记里有可用地址时以标记为准，其次用 SNAPSHOT_UI_PVE_URL；都没有时为 None。"""
    return _marker_url(s.vault_managed_path) or usable_url(s.pve_url)


def layer(s: Settings) -> dict[str, Any]:
    """「异地备份」一行：有页面地址就是已加入（on），并给出链接；保留规则是固定的那一条。"""
    url = pve_link(s)
    return {"key": "vault", "name": "异地备份", "how": HOW, "retention": RETENTION_TEXT,
            "url": url, "state": "on" if url else "off", "reason": "" if url else NO_URL}
