"""网页容器自己的状态：登录密码、会话、一次性加入码、一次性找回票据。

这里没有任何密钥：加入码只用来把「在页面上发起的添加」和「在电脑上运行的命令」对上，
电脑的拉取密钥始终只在同步容器里生成和保存，页面拿到的只有公钥。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time
from typing import Any

DEFAULT_STATE_DIR = "/var/lib/vault-web"
SESSION_SECONDS = 12 * 3600
JOIN_CODE_SECONDS = 24 * 3600  # 加入码 24 小时内有效
TICKET_SECONDS = 15 * 60
MAX_OPEN_JOINS = 20
MAX_TICKETS = 200
LOGIN_FAIL_LIMIT = 5
LOGIN_LOCK_SECONDS = 60
MIN_PASSWORD_LEN = 10
MAX_PASSWORD_LEN = 1024
_SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1}

# 加入过程的状态。new：命令还没运行；hello：电脑已报到，等用户核对指纹；queued：已提交给宿主机；
# ready：宿主机登记完成，电脑可以写入授权；done：电脑完成（加入码作废）；failed：失败（加入码作废）
JOIN_OPEN_STATES = ("new", "hello", "queued", "ready")


def state_dir() -> str:
    return os.environ.get("VAULT_WEB_STATE", DEFAULT_STATE_DIR)


def _write_json(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _read_json(path: str) -> Any:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


# ---------- 登录密码 ----------
def set_password(password: Any) -> None:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LEN:
        raise ValueError(f"密码至少 {MIN_PASSWORD_LEN} 个字符")
    if len(password) > MAX_PASSWORD_LEN:
        raise ValueError(f"密码最长 {MAX_PASSWORD_LEN} 个字符")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, dklen=32, **_SCRYPT)
    _write_json(os.path.join(state_dir(), "auth.json"), {"salt": salt.hex(), "hash": digest.hex(), **_SCRYPT})


def has_password() -> bool:
    return isinstance(_read_json(os.path.join(state_dir(), "auth.json")), dict)


def check_password(password: str) -> bool:
    data = _read_json(os.path.join(state_dir(), "auth.json"))
    if not isinstance(data, dict) or not isinstance(password, str) or len(password) > MAX_PASSWORD_LEN:
        return False
    try:
        digest = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(data["salt"]), dklen=32,
                                n=int(data["n"]), r=int(data["r"]), p=int(data["p"]))
        return hmac.compare_digest(digest, bytes.fromhex(data["hash"]))
    except (KeyError, ValueError, TypeError):
        return False


class Store:
    """会话和票据只在内存里（服务重启即失效）；加入码落盘，重启后 24 小时内仍可继续。"""

    def __init__(self, now: Any = time.time) -> None:
        self.now = now
        self._lock = threading.Lock()
        self._sessions: dict[str, float] = {}
        self._tickets: dict[str, dict[str, Any]] = {}
        self._fails: list[float] = []
        self._joins_path = os.path.join(state_dir(), "joins.json")
        raw = _read_json(self._joins_path)
        self._joins: dict[str, dict[str, Any]] = raw if isinstance(raw, dict) else {}

    # ---------- 登录 ----------
    def login(self, password: Any) -> str | None:
        """密码正确时返回新会话；连续输错后短暂锁定，正确的密码在锁定期间也不接受。"""
        now = self.now()
        with self._lock:
            self._fails = [t for t in self._fails if now - t < LOGIN_LOCK_SECONDS]
            if len(self._fails) >= LOGIN_FAIL_LIMIT:
                return None
        if not isinstance(password, str) or not check_password(password):
            with self._lock:
                self._fails.append(now)
            return None
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._sessions = {k: v for k, v in self._sessions.items() if v > now}
            self._sessions[token] = now + SESSION_SECONDS
        return token

    def locked(self) -> bool:
        now = self.now()
        with self._lock:
            return len([t for t in self._fails if now - t < LOGIN_LOCK_SECONDS]) >= LOGIN_FAIL_LIMIT

    def session_ok(self, token: str | None) -> bool:
        with self._lock:
            return bool(token) and self._sessions.get(token or "", 0) > self.now()

    def logout(self, token: str | None) -> None:
        with self._lock:
            self._sessions.pop(token or "", None)

    def change_password(self, token: str | None, current: Any, new: Any) -> str:
        """改登录密码：共用登录限速，先校验新密码格式再校验现密码；改完保留当前会话，其余全部失效。
        返回 "ok" / "wrong" / "locked"；新密码格式不合要求时抛 ValueError。"""
        now = self.now()
        with self._lock:
            self._fails = [t for t in self._fails if now - t < LOGIN_LOCK_SECONDS]
            if len(self._fails) >= LOGIN_FAIL_LIMIT:
                return "locked"
        if not isinstance(new, str) or len(new) < MIN_PASSWORD_LEN:
            raise ValueError(f"密码至少 {MIN_PASSWORD_LEN} 个字符")
        if len(new) > MAX_PASSWORD_LEN:
            raise ValueError(f"密码最长 {MAX_PASSWORD_LEN} 个字符")
        if not isinstance(current, str) or not check_password(current):
            with self._lock:
                self._fails.append(now)
            return "wrong"
        with self._lock:
            set_password(new)
            self._sessions = {k: v for k, v in self._sessions.items() if k == token and v > now}
        return "ok"

    # ---------- 找回票据：一次性，15 分钟 ----------
    def new_ticket(self, source: str, snap: str, path: str) -> tuple[str, float]:
        now = self.now()
        ticket = secrets.token_urlsafe(32)
        with self._lock:
            self._tickets = {k: v for k, v in self._tickets.items() if v["expires"] > now}
            if len(self._tickets) >= MAX_TICKETS:
                raise ValueError("待使用的找回命令太多，请稍后再试")
            self._tickets[ticket] = {"source": source, "snap": snap, "path": path, "expires": now + TICKET_SECONDS}
        return ticket, now + TICKET_SECONDS

    def take_ticket(self, ticket: str) -> dict[str, Any] | None:
        """取出即作废：同一条找回命令只能用一次。"""
        with self._lock:
            item = self._tickets.pop(ticket, None)
        return item if item and item["expires"] > self.now() else None

    # ---------- 加入码 ----------
    def _save(self) -> None:
        _write_json(self._joins_path, self._joins)

    def _sweep(self) -> None:
        now = self.now()
        # 过期一天以上的记录不再保留
        self._joins = {c: j for c, j in self._joins.items() if now - j["created"] < JOIN_CODE_SECONDS * 2}

    def new_join(self, name: str, root: str, host: str | None, port: int) -> dict[str, Any]:
        now = self.now()
        with self._lock:
            self._sweep()
            open_now = [j for j in self._joins.values() if j["state"] in JOIN_OPEN_STATES and j["expires"] > now]
            if len(open_now) >= MAX_OPEN_JOINS:
                raise ValueError("正在进行的添加太多，请先完成或取消")
            code = secrets.token_urlsafe(24)
            join = {"code": code, "join_id": "join-" + secrets.token_hex(12), "name": name, "root": root,
                    "host": host, "port": port, "created": now, "expires": now + JOIN_CODE_SECONDS, "state": "new",
                    "host_keys": None, "old_fingerprints": [], "host_key_changed": False, "existing": None,
                    "has_zfs": None, "hostname": None, "seen_host": None, "result": None,
                    "error": None, "steps": None}
            self._joins[code] = join
            self._save()
            return dict(join)

    def join(self, code: str) -> dict[str, Any] | None:
        with self._lock:
            j = self._joins.get(code)
            return dict(j) if j else None

    def join_usable(self, code: str) -> dict[str, Any] | None:
        """还能继续用的加入码：没过期，而且没有用完（done）或失败。"""
        j = self.join(code)
        return j if j and j["state"] in JOIN_OPEN_STATES and j["expires"] > self.now() else None

    def update_join(self, code: str, **fields: Any) -> dict[str, Any] | None:
        with self._lock:
            j = self._joins.get(code)
            if not j:
                return None
            j.update(fields)
            self._save()
            return dict(j)
