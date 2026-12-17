"""调用 zfs-autosnap-admin：修改配置经 pkexec（系统弹密码框）；只读的检查与预览以本机用户身份直接调用。

只解析 admin 输出的 JSON，不自行改配置、不复算规则。取值范围直接取自 admin 脚本（contract），
这里只做基本格式检查，避免把明显不合法的参数交给 pkexec。
"""

from __future__ import annotations

import json

from . import zfs
from .contract import KEEP_MAX, VAULT_BOOL_KEYS, VAULT_INT_BOUNDS, VAULT_MAX_EXCLUDES, VAULT_MAX_PATTERN_LEN, reason_zh
from .settings import Settings

CANCEL_CODES = (126, 127)

# 界面输入框使用的范围，与 admin 的校验同源
LIMITS = {
    "keep": {"min": 1, "max": KEEP_MAX},
    "vault": {k: {"min": lo, "max": hi} for k, (lo, hi) in VAULT_INT_BOUNDS.items()},
    "vault_max_excludes": VAULT_MAX_EXCLUDES,
    "vault_max_pattern_len": VAULT_MAX_PATTERN_LEN,
}
PATH_ACTIONS = {"add-dir", "remove-dir", "vault-remove-dir"}
PATTERN_ACTIONS = {"vault-add-exclude", "vault-remove-exclude"}
REPLACE_ACTIONS = {"replace-dir", "vault-replace-dir"}  # OLD NEW，一次 pkexec，admin 保证原子
DIR_PATTERNS_ACTIONS = {"vault-add-dir", "vault-set-dir-excludes"}  # DIR [P ...]，一次 pkexec
# 保险库备份哪些内容（目录、排除规则、.env 和 .gitignore 两个开关）只在 PVE 页面上勾选（v2）：
# 本机页面一律不执行这些，不看是否有 vault-managed 标记。频率（vault-set every_minutes）仍可在本机改。
VAULT_DIR_ACTIONS = {"vault-add-dir", "vault-remove-dir", "vault-replace-dir", "vault-set-dir-excludes",
                     "vault-add-exclude", "vault-remove-exclude"}
PREVIEW_DEPTH = (1, 5)
PREVIEW_TIMEOUT = 8
MAX_PATH_LEN = 4096


def _clean(text: object) -> str | None:
    if not isinstance(text, str) or not text.strip() or "\x00" in text or "\n" in text or "\r" in text:
        return None
    return text.strip()


def _path(text: object) -> str | None:
    p = _clean(text)
    return p if p and p.startswith("/") and len(p) <= MAX_PATH_LEN else None


def _pattern(text: object) -> tuple[str | None, str]:
    p = _clean(text)
    if not p or p.startswith("-"):
        return None, "排除规则不能为空，也不能以 - 开头"
    if len(p) > VAULT_MAX_PATTERN_LEN:
        return None, f"排除规则不能超过 {VAULT_MAX_PATTERN_LEN} 个字符"
    return p, ""


def validate(action: str, args: list) -> tuple[list[str] | None, str]:
    if not isinstance(args, list) or not all(isinstance(a, (str, int, bool)) for a in args):
        return None, "参数不合法"
    if action in PATH_ACTIONS:
        p = _path(args[0]) if len(args) == 1 else None
        if not p:
            return None, "请输入以 / 开头的完整路径"
        return [p], ""
    if action in REPLACE_ACTIONS:
        paths = [_path(a) for a in args] if len(args) == 2 else []
        if len(paths) != 2 or not all(paths):
            return None, "请输入以 / 开头的完整路径"
        if paths[0] == paths[1]:
            return None, "新目录与原目录相同"
        return paths, ""
    if action in DIR_PATTERNS_ACTIONS:
        p = _path(args[0]) if args else None
        if not p:
            return None, "请输入以 / 开头的完整路径"
        pats: list[str] = []
        for raw in args[1:]:
            pat, err = _pattern(raw)
            if not pat:
                return None, err
            if pat not in pats:
                pats.append(pat)
        if len(pats) > VAULT_MAX_EXCLUDES:
            return None, f"每个目录最多 {VAULT_MAX_EXCLUDES} 条排除规则"
        if action == "vault-add-dir":
            return [p, *[x for pat in pats for x in ("--exclude", pat)]], ""
        return [p, *pats], ""
    if action in PATTERN_ACTIONS:
        p, err = _pattern(args[0]) if len(args) == 1 else (None, "排除规则不能为空，也不能以 - 开头")
        return ([p], "") if p else (None, err)
    if action == "set-keep":
        if len(args) != 2 or args[0] not in zfs.LABELS:
            return None, "保留类别不正确"
        try:
            n = int(args[1])
        except (TypeError, ValueError):
            return None, "保留数量必须是整数"
        if isinstance(args[1], bool) or n < LIMITS["keep"]["min"]:
            return None, f"保留数量至少为 {LIMITS['keep']['min']}"
        return [args[0], str(n)], ""
    if action == "vault-set":
        if len(args) != 2:
            return None, "参数不合法"
        key, value = args
        if key in VAULT_BOOL_KEYS:
            if not isinstance(value, bool):
                return None, "开关只能是开或关"
            return [key, "true" if value else "false"], ""
        if key in LIMITS["vault"]:
            try:
                n = int(value)
            except (TypeError, ValueError):
                return None, "请输入整数"
            if isinstance(value, bool):
                return None, "请输入整数"
            return [key, str(n)], ""
        return None, "不支持的设置项"
    return None, "不支持的操作"


def _payload(proc) -> dict | None:
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _no_result(proc) -> str:
    detail = (proc.stderr or proc.stdout).strip().splitlines()
    return "管理命令没有返回结果" + (f"：{detail[-1]}" if detail else "")


def pve_owned(action: str, args: object) -> bool:
    """本机页面不能改、只能到 PVE 页面上改的操作：VAULT_DIR_ACTIONS 和两个全局开关（VAULT_BOOL_KEYS）。"""
    if action in VAULT_DIR_ACTIONS:
        return True
    return action == "vault-set" and isinstance(args, list) and bool(args) and args[0] in VAULT_BOOL_KEYS


def call(s: Settings, action: str, args: list) -> dict:
    clean, err = validate(action, args)
    if clean is None:
        return {"ok": False, "error": err}
    try:
        proc = zfs.run([s.pkexec, s.admin, action, *clean], timeout=600)
    except zfs.CmdError as exc:
        return {"ok": False, "error": str(exc)}
    if proc.returncode in CANCEL_CODES:
        return {"ok": False, "canceled": True, "error": "已取消，配置未变"}
    payload = _payload(proc)
    if payload is None:
        return {"ok": False, "error": _no_result(proc)}
    if not payload.get("ok"):
        return {"ok": False, "error": reason_zh(str(payload.get("error") or "")) or "管理命令执行失败"}
    return {
        "ok": True, "action": payload.get("action", action), "dataset": payload.get("dataset"),
        "retired_dataset": payload.get("retired_dataset"),
    }


# ---------- 只读：不经 pkexec ----------
def _readonly(s: Settings, args: list[str], timeout: float) -> dict:
    try:
        proc = zfs.run([s.admin, *args], timeout=timeout)
    except zfs.CmdError as exc:
        return {"ok": False, "error": str(exc)}
    payload = _payload(proc)
    if payload is None:
        return {"ok": False, "error": _no_result(proc)}
    return payload


def check_dir(s: Settings, path: object) -> dict:
    """能否加入保险库：{ok, error, path, overlaps, contained_in, same}。
    contained_in：已有的保险库目录里包含它的那个；same：它本身就是保险库目录。"""
    p = _path(path)
    if not p:
        return {"ok": False, "error": "请输入以 / 开头的完整路径", "path": None, "overlaps": [], "contained_in": None, "same": False}
    r = _readonly(s, ["vault-check-dir", p], 30)
    overlaps = [x for x in r.get("overlaps") or [] if isinstance(x, str)]
    parent = next((x for x in overlaps if p.startswith(x.rstrip("/") + "/")), None)
    ok = r.get("ok") is True
    return {
        "ok": ok, "error": None if ok else reason_zh(str(r.get("error") or "")) or "检查失败",
        "path": p, "overlaps": overlaps, "contained_in": parent, "same": p in overlaps,
    }


def _node(raw: object, depth: int = 0) -> dict | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("name"), str) or depth > 8:
        return None
    inc, tot, ex = raw.get("included_bytes"), raw.get("total_bytes"), raw.get("excluded_by")
    kids = [n for n in (_node(c, depth + 1) for c in raw.get("children") or []) if n]
    return {
        "name": raw["name"],
        "included_bytes": inc if isinstance(inc, int) and not isinstance(inc, bool) else 0,
        "total_bytes": tot if isinstance(tot, int) and not isinstance(tot, bool) else None,
        "excluded_by": ex if isinstance(ex, str) and ex else None,
        "children": kids,
    }


def preview(s: Settings, path: object, depth: object = 2) -> dict:
    """按真实 rsync 规则预演会备份哪些内容：{ok, path, parent, depth, complete, incomplete_reason,
    tree{name, included_bytes, total_bytes, excluded_by, children}}。
    complete=false（rsync rc=23/24，有内容读不到或中途消失）时仍给出预览，原因原样交给界面显示；
    admin 没给出 complete 时为 None（未知），界面不作判断。"""
    p = _path(path)
    if not p:
        return {"ok": False, "error": "请输入以 / 开头的完整路径"}
    try:
        d = min(max(int(depth), PREVIEW_DEPTH[0]), PREVIEW_DEPTH[1])  # type: ignore[call-overload]
    except (TypeError, ValueError):
        d = 2
    r = _readonly(s, ["vault-preview", p, "--depth", str(d), "--timeout", str(PREVIEW_TIMEOUT)], PREVIEW_TIMEOUT + 22)
    if r.get("ok") is not True:
        return {"ok": False, "error": reason_zh(str(r.get("error") or "")) or "预览失败"}
    tree = _node({**r, "name": r.get("name") or p.rsplit("/", 1)[-1]})
    parent, complete, why = r.get("parent"), r.get("complete"), r.get("incomplete_reason")
    return {
        "ok": True, "path": str(r.get("path") or p), "parent": parent if isinstance(parent, str) else None, "depth": d, "tree": tree,
        "complete": complete if isinstance(complete, bool) else None,
        "incomplete_reason": why.strip()[:600] if isinstance(why, str) and why.strip() else None,
    }
