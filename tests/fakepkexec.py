#!/usr/bin/python3
"""假 pkexec：不弹密码框，按控制文件模拟「认证通过 / 用户取消 / 管理命令报错」。

调用形式与真实一致：fakepkexec <admin 路径> <子命令> [参数...]
- FAKE_PKEXEC_CTL：控制文件（JSON），{"mode": "ok" | "cancel" | "authfail" | "error" | "garbage", "error": "..."}，默认 ok
- FAKE_PKEXEC_LOG：每次调用追加一行 JSON，记录子命令与参数，供测试断言
- ZFS_AUTOSNAP_CONFIG：mode=ok 时按子命令修改这个配置文件（只覆盖界面会用到的最小行为）
"""

from __future__ import annotations

import json
import os
import sys

DEFAULT_VAULT = {
    "dirs": ["/data/projects", "/data/desktop", "/data/backup"],
    "exclude": [".pp/tmp/", "node_modules/"],
    "dir_excludes": {}, "keep_env": True, "respect_gitignore": True, "every_minutes": 20, "keep_all_days": 7, "keep_daily_days": 30,
}


def emit(payload: dict, code: int) -> int:
    print(json.dumps(payload, ensure_ascii=False))
    return code


def main() -> int:
    argv = sys.argv[1:]
    if len(argv) < 2:
        return 127
    _admin, action, *args = argv
    log = os.environ.get("FAKE_PKEXEC_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"action": action, "args": args}, ensure_ascii=False) + "\n")
    ctl = {}
    ctl_path = os.environ.get("FAKE_PKEXEC_CTL")
    if ctl_path and os.path.exists(ctl_path):
        with open(ctl_path, encoding="utf-8") as fh:
            ctl = json.load(fh)
    mode = ctl.get("mode", "ok")
    if mode == "cancel":
        return 126
    if mode == "authfail":
        print("Error executing command as another user: Not authorized", file=sys.stderr)
        return 127
    if mode == "garbage":
        print("not json")
        return 1
    if mode == "error":
        return emit({"ok": False, "error": ctl.get("error", "simulated failure")}, 1)

    path = os.environ["ZFS_AUTOSNAP_CONFIG"]
    with open(path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    vault = cfg.setdefault("vault", dict(DEFAULT_VAULT))
    if action == "add-dir":
        cfg["dirs"].append(os.path.realpath(args[0]))
    elif action == "remove-dir":
        if len(cfg["dirs"]) <= 1:
            return emit({"ok": False, "error": "cannot remove the last configured directory"}, 1)
        cfg["dirs"] = [d for d in cfg["dirs"] if d != args[0]]
    elif action == "set-keep":
        cfg["keep"][args[0]] = int(args[1])
    elif action == "replace-dir":
        cfg["dirs"] = [os.path.realpath(args[1]) if d == args[0] else d for d in cfg["dirs"]]
    elif action == "vault-replace-dir":
        vault["dirs"] = [args[1] if d == args[0] else d for d in vault["dirs"]]
    elif action == "vault-add-dir":
        # vault-add-dir DIR [--exclude P ...]
        vault["dirs"].append(args[0])
        pats = [args[i + 1] for i in range(1, len(args) - 1) if args[i] == "--exclude"]
        if pats:
            vault.setdefault("dir_excludes", {})[args[0]] = pats
    elif action == "vault-set-dir-excludes":
        if args[0] not in vault["dirs"]:
            return emit({"ok": False, "error": f"vault directory not found in config (exact match required): {args[0]}"}, 1)
        de = vault.setdefault("dir_excludes", {})
        if args[1:]:
            de[args[0]] = list(args[1:])
        else:
            de.pop(args[0], None)
    elif action == "vault-remove-dir":
        vault["dirs"] = [d for d in vault["dirs"] if d != args[0]]
        vault.get("dir_excludes", {}).pop(args[0], None)
    elif action == "vault-add-exclude":
        vault["exclude"].append(args[0])
    elif action == "vault-remove-exclude":
        vault["exclude"] = [x for x in vault["exclude"] if x != args[0]]
    elif action == "vault-set":
        key, value = args
        vault[key] = value == "true" if key in ("keep_env", "respect_gitignore") else int(value)
    else:
        return emit({"ok": False, "error": f"unknown action {action}"}, 2)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)
    return emit({"ok": True, "action": action, "config": cfg, "retired_dataset": ctl.get("retired_dataset")}, 0)


if __name__ == "__main__":
    sys.exit(main())
