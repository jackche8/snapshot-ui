#!/usr/bin/python3
"""Fake `findmnt` CLI backed by FAKEZFS_STATE JSON."""

from __future__ import annotations

import json
import os
import posixpath
import sys


def main() -> int:
    state_path = os.environ.get("FAKEZFS_STATE")
    if not state_path:
        print("fakefindmnt: FAKEZFS_STATE not set", file=sys.stderr)
        return 127

    args = sys.argv[1:]
    mp: str | None = None
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--mountpoint" and i + 1 < len(args):
            mp = posixpath.normpath(args[i + 1])
            i += 2
        elif tok == "-o" and i + 1 < len(args):
            i += 2
        else:
            i += 1

    if not mp:
        print("fakefindmnt: missing --mountpoint", file=sys.stderr)
        return 2

    with open(state_path, "r", encoding="utf-8") as fh:
        state = json.load(fh)

    # Explicit mount overrides (e.g. simulating ext4/tmpfs mounted over the target path).
    mounts = state.get("mounts", {})
    if mp in mounts:
        entry = mounts[mp]
        if entry is None:
            return 1
        print(f"{entry['source']} {entry['fstype']}")
        return 0

    for ds_name, ds in sorted(state.get("datasets", {}).items()):
        ds_mp = ds.get("mountpoint", "none")
        if ds.get("mounted", "yes") == "yes" and ds_mp.startswith("/"):
            if posixpath.normpath(ds_mp) == mp:
                print(f"{ds_name} zfs")
                return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
