"""保险库页面的业务规则：状态结论、目录设置、全局配置、浏览、找回、添加电脑。

结论用本机界面同一份规则（snapshot_ui.vault.judge），校验用 system/code_vault_common.py，这里不另写一份。
凡是会改变宿主机的事，都只是把请求交给宿主机（gate.post_request），由宿主机自己校验后执行。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import ipaddress
import posixpath
import re
import time
from typing import Any

from snapshot_ui import vault as rules
from snapshot_ui.contract import common

from .gate import Gate, GateError
from .store import Store

PREVIEW_TEXT_BYTES = 256 * 1024
PREVIEW_IMAGE_BYTES = 20 * 1024 * 1024
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp", ".bmp": "image/bmp", ".ico": "image/x-icon", ".svg": "image/svg+xml"}
RESULT_WAIT_SECONDS = 20
HOST_KEY_RE = re.compile(r"^(ssh-ed25519|ecdsa-sha2-nistp(256|384|521)|ssh-rsa) ([A-Za-z0-9+/]{32,1024}={0,2})$")
ROOT_RE = re.compile(r"^[A-Za-z0-9._/@+-]{2,200}$")
# 顶栏和左侧列表上的状态：正常 / 失败 / 超时，另有 空、等待
STATE_OF_VERDICT = {"ok": "ok", "partial": "failed", "failed": "failed", "clock": "failed", "stale": "stale",
                    "empty": "empty", "waiting": "waiting", None: "waiting"}


class ServiceError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message, self.status = message, status


def _cvc() -> Any:
    return common()


def _name(raw: Any) -> str:
    name, err = _cvc().validate_source_name(raw)
    if err or name is None:
        raise ServiceError("电脑名只能用小写字母、数字和连字符，最长 32 个字符")
    return name


def _abs_path(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.startswith("/") or "\x00" in raw or len(raw.encode("utf-8", "replace")) > 4096:
        raise ServiceError("路径不正确")
    parts = [p for p in raw.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise ServiceError("路径不正确")
    return "/" + "/".join(parts)


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


class Service:
    def __init__(self, gate: Gate, store: Store, now: Any = time.time) -> None:
        self.gate, self.store, self.now = gate, store, now

    # ---------- 总览 ----------
    def _sources(self) -> dict[str, dict[str, Any]]:
        return {s["name"]: s for s in self.gate.get("/v1/sources")["sources"]}

    def _source(self, raw_name: Any) -> dict[str, Any]:
        name = _name(raw_name)
        src = self._sources().get(name)
        if src is None:
            raise ServiceError("没有这台电脑", 404)
        return src

    @staticmethod
    def _settings(src: dict[str, Any]) -> dict[str, Any]:
        """这台电脑现在生效的目录设置：页面上设过就用页面的；没设过（刚迁移过来）就是电脑自己上报的那份。"""
        status = src.get("status") or {}
        eff = status.get("effective_config") if isinstance(status.get("effective_config"), dict) else {}
        cfg = src.get("config") if isinstance(src.get("config"), dict) else None
        info = src.get("info") if isinstance(src.get("info"), dict) else {}
        base = cfg if cfg is not None else eff
        dirs = [d for d in base.get("dirs", []) if isinstance(d, str)] if isinstance(base.get("dirs"), list) else []
        exclude = [x for x in base.get("exclude", []) if isinstance(x, str)] if isinstance(base.get("exclude"), list) else []
        dir_ex = base.get("dir_excludes") if isinstance(base.get("dir_excludes"), dict) else {}
        root = info.get("root") if isinstance(info.get("root"), str) else eff.get("root") if isinstance(eff.get("root"), str) else None
        return {"root": root, "dirs": dirs, "exclude": exclude,
                "dir_excludes": {k: v for k, v in dir_ex.items() if k in dirs and isinstance(v, list)},
                "managed": cfg is not None, "known": cfg is not None or bool(eff)}

    def _one(self, src: dict[str, Any], now: float) -> dict[str, Any]:
        name, status = src["name"], src.get("status") or {}
        settings = self._settings(src)
        raw_rep = status.get("report")
        rep, err = None, None
        if raw_rep is not None:
            why = rules.invalid(raw_rep, name)
            if why:
                err = f"报告无法读取：{rules.zh(why)}"
            else:
                rep = rules.parse(raw_rep)
        every = (status.get("effective_config") or {}).get("every_minutes") if isinstance(status.get("effective_config"), dict) else None
        res = rules.judge(rep, err, now, dirs_empty=settings["known"] and not settings["dirs"], every_default=every)
        state, reason = STATE_OF_VERDICT.get(res["verdict"], "failed"), res["reason"]
        if res["verdict"] is None and res["state"] == "error":
            state = "failed"
        if isinstance(status.get("settings_error"), str) and status["settings_error"]:
            state, reason = "failed", status["settings_error"]
        synced = set(rep["settings"]["dirs"]) if rep else set()
        bad = {a["dir"]: rules.zh(a["reason"]) for a in rep["anomalies"]} if rep else {}
        dirs = []
        for d in settings["dirs"]:
            if d in bad:
                d_state, d_reason = "failed", bad[d]
            elif rep is not None and d not in synced:
                d_state, d_reason = "waiting", "已加入，等待下一轮同步"
            else:
                d_state, d_reason = state, reason
            dirs.append({"path": d, "state": d_state, "reason": d_reason, "exclude": settings["dir_excludes"].get(d, [])})
        req = src.get("request") if isinstance(src.get("request"), dict) else None
        # 页面请求的「立即备份」：宿主机真正处理过这一个请求（按编号对）之前，一直显示「已请求」；最多显示一小时
        asked = rules.ts(req.get("requested_at")) if req else None
        nonce = req.get("nonce") if req else None
        pending = bool(asked and isinstance(nonce, str) and status.get("served_request") != nonce and now - asked < 3600)
        return {
            "name": name, "state": state, "reason": reason, "root": settings["root"], "dirs": dirs,
            "exclude": settings["exclude"], "managed": settings["managed"],
            "last_success": rep["last_success"] if rep else None, "host_time": rep["host_time"] if rep else None,
            "snapshot_count": rep["snapshot_count"] if rep else 0,
            "keep": {k: rep["settings"][k] for k in ("keep_all_days", "keep_daily_days", "every_minutes")} if rep else None,
            "backup_requested": pending,
        }

    def overview(self) -> dict[str, Any]:
        now = self.now()
        return {"now": int(now), "empty_text": rules.empty_text(),
                "sources": [self._one(s, now) for s in self._sources().values()]}

    # ---------- 浏览 ----------
    def snapshots(self, raw_name: Any) -> dict[str, Any]:
        """时间点列表。顺序用报告里的（宿主机按创建先后排好，不按墙钟重排）；报告里没有的排在后面。"""
        src = self._source(raw_name)
        on_disk = self.gate.get("/v1/snapshots", source=src["name"])["snapshots"]
        raw_rep = (src.get("status") or {}).get("report")
        listed: list[dict[str, Any]] = []
        if raw_rep is not None and not rules.invalid(raw_rep, src["name"]):
            listed = [s for s in rules.parse(raw_rep)["snapshots"] if s["name"] in set(on_disk)]
        seen = {s["name"] for s in listed}
        rest = [{"name": n, "time": None, "complete": None} for n in sorted(on_disk, reverse=True) if n not in seen]
        return {"snapshots": listed + rest}

    def _browse_args(self, q: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
        src = self._source(q.get("source"))
        snap, path = q.get("snap"), _abs_path(q.get("path"))
        if not isinstance(snap, str) or not (_cvc().SNAP_NAME_UTC_RE.fullmatch(snap) or _cvc().SNAP_NAME_LEGACY_RE.fullmatch(snap)):
            raise ServiceError("时间点不正确")
        root = self._settings(src)["root"]
        if root and not _under(path, root):
            raise ServiceError("这个位置不在这台电脑的备份范围内", 404)
        return src, snap, path

    def ls(self, q: dict[str, Any]) -> dict[str, Any]:
        src, snap, path = self._browse_args(q)
        data = self.gate.get("/v1/ls", source=src["name"], snap=snap, path=path.lstrip("/"))
        return {"path": path, "entries": data["entries"], "truncated": data["truncated"]}

    def versions(self, q: dict[str, Any]) -> dict[str, Any]:
        """同一个文件在各个时间点的版本；和上一个（更早的）时间点相比大小或修改时间变了的标为 changed。"""
        src = self._source(q.get("source"))
        path = _abs_path(q.get("path"))
        root = self._settings(src)["root"]
        if root and not _under(path, root):
            raise ServiceError("这个位置不在这台电脑的备份范围内", 404)
        found = {v["snap"]: v for v in self.gate.get("/v1/versions", source=src["name"], path=path.lstrip("/"))["versions"]}
        out = []
        for snap in self.snapshots(src["name"])["snapshots"]:
            v = found.get(snap["name"])
            if v:
                out.append({"snap": snap["name"], "time": snap["time"], "type": v["type"], "size": v["size"], "mtime": v["mtime"]})
        for cur, older in zip(out, out[1:] + [None]):
            cur["changed"] = older is None or (cur["size"], cur["mtime"], cur["type"]) != (older["size"], older["mtime"], older["type"])
        return {"path": path, "versions": out}

    def preview(self, q: dict[str, Any]) -> dict[str, Any]:
        """文本和代码直接给出内容（最多 256 KB）；图片给出类型，由页面另行取原图；其余只给出大小。"""
        src, snap, path = self._browse_args(q)
        ext = posixpath.splitext(path)[1].lower()
        conn, resp = self.gate.open("/v1/file", source=src["name"], snap=snap, path=path.lstrip("/"), limit=PREVIEW_TEXT_BYTES)
        try:
            size, mtime = int(resp.headers.get("X-Size") or 0), int(resp.headers.get("X-Mtime") or 0)
            base = {"path": path, "size": size, "mtime": mtime}
            if ext in IMAGE_TYPES:
                return {**base, "kind": "image" if size <= PREVIEW_IMAGE_BYTES else "binary"}
            data = resp.read(PREVIEW_TEXT_BYTES)
        finally:
            conn.close()
        if b"\x00" in data[:8192]:
            return {**base, "kind": "binary"}
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data[: len(data) - 4].decode("utf-8", "replace") if size > len(data) else data.decode("utf-8", "replace")
            if text.count("�") > max(8, len(text) // 50):
                return {**base, "kind": "binary"}
        return {**base, "kind": "text", "text": text, "truncated": size > len(data)}

    def open_file(self, q: dict[str, Any]) -> tuple[Any, Any, str, str | None]:
        """整份文件的数据流（下载，或图片预览）。返回 (连接, 回应, 文件名, 图片类型或 None)。"""
        src, snap, path = self._browse_args(q)
        conn, resp = self.gate.open("/v1/file", source=src["name"], snap=snap, path=path.lstrip("/"))
        return conn, resp, posixpath.basename(path) or "file", IMAGE_TYPES.get(posixpath.splitext(path)[1].lower())

    # ---------- 目录设置、立即备份 ----------
    def _wait_result(self, request_id: str) -> None:
        deadline = time.monotonic() + RESULT_WAIT_SECONDS
        while time.monotonic() < deadline:
            res = self.gate.get("/v1/result", id=request_id)["result"]
            if res is not None:
                if not res.get("ok"):
                    raise ServiceError(str(res.get("error") or "PVE 没有接受这个请求"))
                return
            time.sleep(0.25)
        raise ServiceError("已提交，PVE 还没有处理完，稍后刷新页面查看", 202)

    def change_dirs(self, body: dict[str, Any]) -> dict[str, Any]:
        """加入或移出一个目录、修改排除规则。移出只是以后不再同步它，已有的历史照常按保留规则保留。"""
        src = self._source(body.get("source"))
        cur = self._settings(src)
        if not cur["root"]:
            raise ServiceError("还没有这台电脑的同步结果，等下一轮备份完成后再修改目录")
        dirs, exclude, dir_ex = list(cur["dirs"]), list(cur["exclude"]), {k: list(v) for k, v in cur["dir_excludes"].items()}
        action = body.get("action")
        if action == "add":
            path = _abs_path(body.get("dir"))
            if path in dirs:
                raise ServiceError("这个目录已经在保险库里")
            dirs.append(path)
        elif action == "remove":
            path = _abs_path(body.get("dir"))
            if path not in dirs:
                raise ServiceError("保险库里没有这个目录")
            dirs.remove(path)
            dir_ex.pop(path, None)
        elif action == "excludes":
            if "exclude" in body:
                exclude = body.get("exclude")
            if "dir" in body:
                path = _abs_path(body.get("dir"))
                if path not in dirs:
                    raise ServiceError("保险库里没有这个目录")
                pats = body.get("dir_exclude")
                if pats:
                    dir_ex[path] = pats
                else:
                    dir_ex.pop(path, None)
        else:
            raise ServiceError("不支持的操作")
        vault = {"dirs": dirs, "exclude": exclude, "dir_excludes": dir_ex}
        _clean, err = _cvc().validate_host_vault(vault, root=cur["root"])
        if err:
            raise ServiceError(rules.zh(err))
        self._wait_result(self.gate.post_request({"kind": "config", "source": src["name"], "vault": vault}))
        return {"ok": True}

    def backup_now(self, body: dict[str, Any]) -> dict[str, Any]:
        src = self._source(body.get("source"))
        if not self._settings(src)["dirs"]:
            raise ServiceError(rules.empty_text())
        self._wait_result(self.gate.post_request({"kind": "backup_now", "source": src["name"]}))
        return {"ok": True, "note": "已请求。PVE 在下一轮开始备份，两次备份之间最少间隔由 PVE 决定，页面改不了"}

    # ---------- 全局配置：对所有电脑生效 ----------
    def settings(self) -> dict[str, Any]:
        """现在生效的全局配置、还没到期的「改短保留时间」，以及各项的取值范围。
        还没保存过时给出各台电脑现在在用的值（保留时间取最长的），原样保存不会让任何保留时间变短。"""
        cvc = _cvc()
        raw = self.gate.get("/v1/settings")["settings"]
        values, pending, err = cvc.resolve_global_settings(raw, self.now()) if raw is not None else (None, None, None)
        if values is None:
            in_use = [(s.get("status") or {}).get("effective_config") for s in self._sources().values()]
            values = cvc.suggest_global_settings(in_use)
        bounds = cvc.VAULT_INT_BOUNDS
        return {
            "saved": raw is not None and err is None, "values": values, "pending": pending,
            "error": "PVE 上保存的全局配置无法读取，备份已暂停；在这里重新保存一次即可恢复" if err else None,
            "limits": {"every_minutes": list(bounds["every_minutes"]),
                       "keep_all_days": [cvc.HOST_FLOOR_KEEP_ALL_DAYS, cvc.MAX_KEEP_DAYS],
                       "keep_daily_days": [cvc.HOST_FLOOR_KEEP_DAILY_DAYS, cvc.MAX_KEEP_DAYS]},
            "delay_days": cvc.RETENTION_SHORTEN_DELAY_DAYS,
        }

    def change_settings(self, body: dict[str, Any]) -> dict[str, Any]:
        """保存全局配置。这里只做一遍校验好给出说明；是否生效、改短的保留时间何时生效，都由 PVE 宿主机决定。"""
        cvc = _cvc()
        clean, err = cvc.validate_global_settings(body.get("settings"))
        if err or clean is None:
            raise ServiceError(rules.zh(err))
        self._wait_result(self.gate.post_request({"kind": "settings", "settings": clean}))
        view = self.settings()
        note = "已保存，下一轮备份开始生效"
        if view["pending"]:
            note = f"已保存。保留时间改短要等 {view['delay_days']} 天才生效，在这之前可以随时改回来"
        return {**view, "ok": True, "note": note}

    # ---------- 找回 ----------
    def restore_ticket(self, body: dict[str, Any], base_url: str) -> dict[str, Any]:
        """生成一条在电脑上运行的找回命令（一次性，15 分钟内有效）。页面自己不往任何电脑上写文件。"""
        src, snap, path = self._browse_args(body)
        if path == "/":
            raise ServiceError("请选择一个文件或文件夹")
        parent, name = posixpath.split(path)
        listing = self.gate.get("/v1/ls", source=src["name"], snap=snap, path=parent.lstrip("/"))
        if not any(e["name"] == name and e["type"] in ("dir", "file") for e in listing["entries"]):
            raise ServiceError("这个时间点里没有这个文件", 404)
        try:
            ticket, expires = self.store.new_ticket(src["name"], snap, path)
        except ValueError as exc:
            raise ServiceError(str(exc), 429) from None
        return {"command": f"code-vault-restore '{base_url}/r/{ticket}'", "expires": int(expires),
                "note": "在要找回文件的那台电脑上运行。文件放到 /data/restore/ 下，不会覆盖任何已有文件。"}

    def open_ticket(self, ticket: str) -> tuple[Any, Any, dict[str, Any]]:
        item = self.store.take_ticket(ticket)
        if item is None:
            raise ServiceError("这条找回命令已经用过或者过期了", 410)
        conn, resp = self.gate.open("/v1/tar", source=item["source"], snap=item["snap"], path=item["path"].lstrip("/"))
        return conn, resp, item

    # ---------- 添加电脑 ----------
    @staticmethod
    def fingerprint(key_line: str) -> str:
        """和 ssh-keygen -l 相同的 SHA256 指纹。"""
        m = HOST_KEY_RE.fullmatch(key_line)
        if not m:
            raise ServiceError("主机公钥格式不对")
        try:
            blob = base64.b64decode(m.group(3), validate=True)
        except (binascii.Error, ValueError):
            raise ServiceError("主机公钥格式不对") from None
        digest = base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")
        return f"SHA256:{digest} ({m.group(1)})"

    def join_start(self, body: dict[str, Any]) -> dict[str, Any]:
        name = _name(body.get("name"))
        root = body.get("root")
        clean_root, err = _cvc().validate_vault_root(root)
        if err or clean_root is None or not ROOT_RE.fullmatch(clean_root):
            raise ServiceError("备份根目录要写成绝对路径，例如 /home/alice 或 /data（不能有空格和特殊字符）")
        host = body.get("host") or None
        if host is not None:
            try:
                host = str(ipaddress.ip_address(host))
            except ValueError:
                raise ServiceError("电脑地址要写成 IP 地址；留空则自动识别") from None
        port = body.get("port", 22)
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ServiceError("SSH 端口不正确")
        try:
            join = self.store.new_join(name, clean_root, host, port)
        except ValueError as exc:
            raise ServiceError(str(exc), 429) from None
        return self.join_view(join)

    def join_view(self, join: dict[str, Any]) -> dict[str, Any]:
        """给页面看的加入进度。已提交给宿主机的，顺便去问一下结果。"""
        if join["state"] == "queued":
            res = self.gate.get("/v1/join", id=join["join_id"])["join"]
            if res is not None:
                if res.get("state") == "ready":
                    join = self.store.update_join(join["code"], state="ready", result={
                        k: res.get(k) for k in ("pull_pub", "report_pub", "ct_ip", "root", "name", "adopted")}) or join
                else:
                    join = self.store.update_join(join["code"], state="failed",
                                                  error=str(res.get("error") or "PVE 上的登记失败")) or join
        state = join["state"] if join["expires"] > self.now() or join["state"] in ("done", "failed") else "expired"
        exists = join["name"] in self._sources()
        return {
            "code": join["code"], "state": state, "name": join["name"], "root": join["root"], "port": join["port"],
            "host": join["host"] or join["seen_host"], "expires": int(join["expires"]),
            "fingerprints": [self.fingerprint(k) for k in join["host_keys"] or []],
            "has_zfs": join["has_zfs"], "hostname": join["hostname"], "steps": join["steps"], "error": join["error"],
            "already_registered": exists and state in ("new", "hello"),
        }

    def join_status(self, code: Any) -> dict[str, Any]:
        join = self.store.join(code) if isinstance(code, str) else None
        if join is None:
            raise ServiceError("没有这次添加", 404)
        return self.join_view(join)

    def join_hello(self, code: str, body: dict[str, Any], client_ip: str) -> dict[str, Any]:
        """电脑上的命令报到：带上它的 SSH 主机公钥。第一次报到后，这个加入码就绑定在这台电脑上。"""
        join = self.store.join(code)
        if join is None or (join["state"] not in ("done", "failed") and join["expires"] <= self.now()):
            raise ServiceError("加入码不存在或已过期，请在页面上重新生成命令", 410)
        if join["state"] in ("done", "failed"):
            return {"state": "used"}
        keys = body.get("host_keys")
        if not isinstance(keys, list) or not 1 <= len(keys) <= 4 or not all(isinstance(k, str) and HOST_KEY_RE.fullmatch(k) for k in keys):
            raise ServiceError("主机公钥格式不对")
        keys = sorted(set(keys))
        if join["host_keys"] is not None and join["host_keys"] != keys:
            raise ServiceError("这个加入码已经在另一台电脑上用过，请在页面上重新生成命令", 409)
        if join["state"] == "new":
            hostname = body.get("hostname")
            self.store.update_join(code, state="hello", host_keys=keys, has_zfs=bool(body.get("has_zfs")),
                                   seen_host=client_ip,
                                   hostname=hostname[:64] if isinstance(hostname, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", hostname) else None)
        return {"state": "confirm", "fingerprints": [self.fingerprint(k) for k in keys]}

    def join_confirm(self, body: dict[str, Any]) -> dict[str, Any]:
        """用户在页面上确认「指纹一致」之后，才把登记请求交给宿主机。"""
        code = body.get("code")
        join = self.store.join_usable(code) if isinstance(code, str) else None
        if join is None:
            raise ServiceError("加入码不存在或已过期", 410)
        if join["state"] != "hello":
            return self.join_view(join)
        host = join["host"] or join["seen_host"]
        try:
            host = str(ipaddress.ip_address(host))
        except ValueError:
            raise ServiceError("没能识别这台电脑的地址，请重新开始并手动填写 IP 地址") from None
        self.gate.post_request({"kind": "join", "join_id": join["join_id"], "name": join["name"], "host": host,
                                "port": join["port"], "root": join["root"], "host_keys": join["host_keys"]})
        return self.join_view(self.store.update_join(code, state="queued", host=host) or join)

    def join_cancel(self, body: dict[str, Any]) -> dict[str, Any]:
        code = body.get("code")
        join = self.store.join_usable(code) if isinstance(code, str) else None
        if join is not None and join["state"] in ("new", "hello"):
            self.store.update_join(code, state="failed", error="已取消")
        return {"ok": True}

    def join_wait(self, code: str) -> dict[str, Any]:
        """电脑上的命令轮询：登记完成后拿到要写进授权文件的两把公钥（公钥，不是密钥）。"""
        join = self.store.join(code)
        if join is None:
            raise ServiceError("加入码不存在", 410)
        view = self.join_view(join)
        if view["state"] == "ready":
            join = self.store.join(code) or join
            return {"state": "ready", **(join["result"] or {})}
        if view["state"] == "failed":
            return {"state": "failed", "error": view["error"] or "失败"}
        if view["state"] in ("expired", "done"):
            return {"state": view["state"]}
        return {"state": "confirm" if view["state"] == "hello" else view["state"]}

    def join_done(self, code: str, body: dict[str, Any]) -> dict[str, Any]:
        join = self.store.join_usable(code)
        if join is None or join["state"] != "ready":
            raise ServiceError("加入码不存在或已过期", 410)
        steps = body.get("steps")
        clean = {str(k)[:32]: str(v)[:32] for k, v in steps.items()} if isinstance(steps, dict) and len(steps) <= 12 else None
        self.store.update_join(code, state="done", steps=clean)
        return {"state": "done"}
