#!/usr/bin/python3
"""Fake `ssh` CLI that routes calls into the real `system/zfs-vault-serve`."""

from __future__ import annotations

import json
import os
import subprocess
import sys


def main() -> int:
    args = sys.argv[1:]
    log_path = os.environ.get("FAKESSH_LOG")
    if log_path:
        os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(args, ensure_ascii=False) + "\n")

    fail_rc = os.environ.get("FAKESSH_FAIL_RC")
    if fail_rc:
        print("ssh: simulated connection failure", file=sys.stderr)
        return int(fail_rc)

    # Parse `ssh [-i key] [-o opt ...] source remote_cmd`
    i = 0
    positional: list[str] = []
    while i < len(args):
        tok = args[i]
        if tok in ("-i", "-o") and i + 1 < len(args):
            i += 2
        elif tok.startswith("-"):
            i += 1
        else:
            positional.append(tok)
            i += 1

    if len(positional) < 2:
        print(f"fakessh: expected source and remote_cmd, got {args}", file=sys.stderr)
        return 255

    remote_cmd = " ".join(positional[1:])
    serve_bin = os.environ["FAKESSH_SERVE_BIN"]

    child_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "SSH_ORIGINAL_COMMAND": remote_cmd,
        "ZFS_BIN": os.environ["ZFS_BIN"],
        "FAKEZFS_STATE": os.environ["FAKESSH_SOURCE_STATE"],
        "FAKEZFS_USER": os.environ.get("FAKESSH_SOURCE_USER", "zfsbackup"),
        "LOGGER_BIN": os.environ["LOGGER_BIN"],
        "FAKELOGGER_LOG": os.environ.get("FAKESSH_SERVE_LOG", ""),
        "ZFS_AUTOSNAP_CONFIG": os.environ["FAKESSH_SOURCE_CONFIG"],
        "ZFS_AUTOSNAP_STATUS": os.environ["FAKESSH_SOURCE_STATUS"],
        "ZFS_VAULT_REPORT": os.environ["FAKESSH_SOURCE_REPORT"],
    }
    if "FAKEZFS_NOW" in os.environ:
        child_env["FAKEZFS_NOW"] = os.environ["FAKEZFS_NOW"]

    proc = subprocess.run([serve_bin], env=child_env, check=False)
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
