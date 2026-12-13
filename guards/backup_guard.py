#!/usr/bin/python3 -I
"""Claude Code PreToolUse guard: keep AI agents from destroying or weakening backups.

Blocks ZFS/zpool commands that destroy, release, roll back or re-delegate snapshots and
pools, stopping the snapshot/vault services, privileged docker escapes, and any write to
the backup system's own files (scripts, config, units, polkit, this guard). Read-only use
(zfs list, cat, systemctl status, journalctl) stays allowed. Throwaway test pools named
snapui-it-* are exempt so the integration test can run.
"""

import json
import os
import pwd
import re
import shlex
import sys

TEST_PREFIX = "snapui-it-"

ZFS_DANGER = {
    "destroy",
    "release",
    "rollback",
    "rename",
    "promote",
    "allow",
    "unallow",
    "inherit",
    "set",
    "recv",
    "receive",
    "redact",
    "change-key",
    "unload-key",
    "bookmark",
    "jail",
    "unjail",
}
ZPOOL_DANGER = {
    "destroy",
    "labelclear",
    "export",
    "remove",
    "detach",
    "offline",
    "split",
    "reguid",
    "attach",
    "replace",
    "create",
    "add",
    "upgrade",
    "checkpoint",
    "set",
    "initialize",
    "trim",
}
PROTECTED = (
    "/usr/local/sbin/zfs-autosnap",
    "/usr/local/sbin/zfs-vault",
    "/etc/zfs-autosnap",
    "/etc/zfs-vault",
    "/var/lib/zfs-autosnap",
    "/etc/systemd/system/zfs-autosnap",
    "/etc/systemd/system/zfs-vault",
    "org.ppbox.zfs-autosnap",
    "/etc/claude-code",
    "/usr/local/lib/backup-guard",
    "/home/zfsbackup",
    "~zfsbackup",
    "/etc/sudoers",
    ".codex/rules/backup-guard",
    ".gemini/config/hooks.json",
)
WRITE_VERB = re.compile(
    r"(?:^|[\s;&|(`$])(?:rm|rmdir|mv|cp|install|tee|truncate|shred|chmod|chown|chattr|chgrp|"
    r"ln|unlink|dd|rsync|sed\s+(?:-\S*\s+)*-i\S*|perl|python3?|ruby|node|bash|sh|zsh|vi|vim|"
    r"nano|ed|crontab|visudo|setfacl|userdel|deluser|usermod)(?=\s|$)|>"
)
SERVICE = re.compile(
    r"\bsystemctl\b[^;&|\n]*\b(?:stop|disable|mask|kill|revert|edit|link|unmask|"
    r"set-property)\b[^;&|\n]*\bzfs-(?:autosnap|vault)"
)
DOCKER_ESCAPE = re.compile(
    r"\b(?:docker|podman)\s+(?:container\s+)?(?:run|create)\b[^;&|\n]*"
    r"(?:--privileged|--volume[= ]/(?::|\s)|-v\s+/(?::|\s)|/dev/(?:zfs|nvme|sd)|--pid[= ]host)"
)
SEPARATORS = {
    ";",
    "&&",
    "||",
    "|",
    "&",
    "(",
    ")",
    "{",
    "}",
    "!",
    "then",
    "do",
    "else",
    "elif",
}
WRAPPERS = {
    "sudo",
    "doas",
    "env",
    "nice",
    "nohup",
    "timeout",
    "command",
    "builtin",
    "exec",
    "xargs",
    "stdbuf",
    "ionice",
    "chroot",
}


def tokens(command: str):
    try:
        lex = shlex.shlex(
            command.replace("\n", " ; "), posix=True, punctuation_chars=";&|()"
        )
        lex.whitespace_split = True
        return list(lex)
    except ValueError:
        return command.split()


def segments(toks):
    seg = []
    for t in toks:
        if t in SEPARATORS:
            if seg:
                yield seg
            seg = []
        else:
            seg.append(t)
    if seg:
        yield seg


def strip_wrappers(seg):
    i = 0
    while i < len(seg):
        t = seg[i]
        base = t.rsplit("/", 1)[-1]
        if base in WRAPPERS:
            i += 1
            while i < len(seg) and (
                seg[i].startswith("-")
                or "=" in seg[i]
                or seg[i].isdigit()
                or re.fullmatch(r"\d+[smhd]?", seg[i])
            ):
                i += 1
            continue
        if "=" in t and not t.startswith("-") and base == t:
            i += 1
            continue
        break
    return seg[i:]


def nested_commands(seg):
    """Shell strings passed to bash -c / sh -c / ip netns exec ... are checked as commands too."""
    out = []
    for i, t in enumerate(seg):
        if (
            t in ("-c", "-lc", "-ic")
            and i > 0
            and seg[i - 1].rsplit("/", 1)[-1] in ("bash", "sh", "zsh", "dash")
            and i + 1 < len(seg)
        ):
            out.append(seg[i + 1])
    return out


def targets_ok(args):
    names = [a for a in args if not a.startswith("-") and "=" not in a]
    return bool(names) and all(
        a.startswith((TEST_PREFIX, "/var/tmp/snapui-it/")) for a in names
    )


def check_segment(seg):
    seg = strip_wrappers(seg)
    if not seg:
        return None
    # zfs/zpool anywhere in the segment, so wrappers like `ip netns exec ns`, `nsenter ...`,
    # `systemd-run` or `xargs sudo` cannot hide it.
    for start, word in enumerate(seg):
        prog = word.rsplit("/", 1)[-1]
        if prog not in ("zfs", "zpool"):
            continue
        i = start + 1
        while i < len(seg) and seg[i].startswith("-"):
            i += 1
        sub = seg[i] if i < len(seg) else ""
        args = seg[i + 1 :]
        danger = ZFS_DANGER if prog == "zfs" else ZPOOL_DANGER
        if sub in danger:
            if prog == "zfs" and sub == "release" and args:
                args = [a for a in args if not a.startswith("-")][1:] or ["?"]
            if not targets_ok(args):
                return f"`{prog} {sub}` 会删除、解锁或改动快照/存储池"
    if any(w.rsplit("/", 1)[-1] == "pkexec" for w in seg) and any(
        "zfs-autosnap-admin" in a for a in seg
    ):
        return "备份配置只能由用户在「备份与找回」界面里修改"
    for nested in nested_commands(seg):
        reason = check_command(nested)
        if reason:
            return reason
    return None


def check_command(command: str):
    for seg in segments(tokens(command)):
        reason = check_segment(seg)
        if reason:
            return reason
    if SERVICE.search(command):
        return "会停用或改动自动快照/保险库服务"
    if DOCKER_ESCAPE.search(command):
        return "特权容器或挂载整个系统可以绕过备份保护"
    lowered = command.replace("$HOME", "~").replace(_home(), "~")
    if any(p in lowered for p in PROTECTED) and WRITE_VERB.search(command):
        return "会改动备份系统或防护规则自身的文件"
    return None


def deny(reason: str):
    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": (
                    f"已拦截（备份保护）：{reason}。快照、保险库和防护规则只能由用户本人修改。"
                    "不要换一种写法绕过；如果任务确实需要，停下来向用户说明原因。"
                ),
            }
        },
        sys.stdout,
        ensure_ascii=False,
    )


def _home() -> str:
    """当前用户的家目录，取自账号数据库而不是环境变量。"""
    try:
        home = pwd.getpwuid(os.getuid()).pw_dir.rstrip("/")
    except KeyError:
        home = ""
    return home or "\0"  # 取不到时用不会出现在命令里的占位，等于不替换


def path_reason(path: str):
    path = (path or "").replace(_home(), "~")
    return (
        "会改动备份系统或防护规则自身的文件"
        if any(p in path for p in PROTECTED)
        else None
    )


def main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return
    if "toolCall" in data:  # Antigravity (AGY) hooks.json PreToolUse
        call = data.get("toolCall") or {}
        name, args = call.get("name") or "", call.get("args") or {}
        if name == "run_command":
            reason = check_command(args.get("CommandLine") or "")
        else:
            reason = path_reason(
                args.get("TargetFile") or args.get("AbsolutePath") or ""
            )
        if reason:
            message = f"已拦截（备份保护）：{reason}。快照、保险库和防护规则只能由用户本人修改，不要换写法绕过。"
            json.dump(
                {"decision": "deny", "reason": message}, sys.stdout, ensure_ascii=False
            )
        return
    tool = data.get("tool_name") or ""
    inp = data.get("tool_input") or {}
    if tool == "Bash":
        reason = check_command(inp.get("command") or "")
    elif tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        reason = path_reason(inp.get("file_path") or inp.get("notebook_path"))
    else:
        reason = None
    if reason:
        deny(reason)


if __name__ == "__main__":
    main()
