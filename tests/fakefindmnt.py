#!/usr/bin/python3
"""Fake `findmnt` CLI backed by FAKEZFS_STATE JSON (supports --mountpoint and --target)."""

from __future__ import annotations

import json
import os
import posixpath
import sys


def _is_prefix(path: str, mp: str) -> bool:
    if mp == "/":
        return path.startswith("/")
    return path == mp or path.startswith(mp + "/")


def main() -> int:
    state_path = os.environ.get("FAKEZFS_STATE")
    if not state_path:
        print("fakefindmnt: FAKEZFS_STATE not set", file=sys.stderr)
        return 127

    args = sys.argv[1:]
    mp: str | None = None
    target: str | None = None
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--mountpoint" and i + 1 < len(args):
            mp = posixpath.normpath(args[i + 1])
            i += 2
        elif tok == "--target" and i + 1 < len(args):
            target = posixpath.normpath(args[i + 1])
            i += 2
        elif tok == "-o" and i + 1 < len(args):
            i += 2
        else:
            i += 1

    if not mp and not target:
        print("fakefindmnt: missing --mountpoint or --target", file=sys.stderr)
        return 2

    with open(state_path, "r", encoding="utf-8") as fh:
        state = json.load(fh)

    mounts = state.get("mounts", {})

    if mp is not None:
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

    assert target is not None
    # Collect all active mountpoints (datasets + explicit overrides) and pick longest prefix for --target.
    active: dict[str, tuple[str, str]] = {}
    for ds_name, ds in sorted(state.get("datasets", {}).items()):
        ds_mp = ds.get("mountpoint", "none")
        if ds.get("mounted", "yes") == "yes" and ds_mp.startswith("/"):
            active[posixpath.normpath(ds_mp)] = (ds_name, "zfs")
    for m_path, entry in mounts.items():
        norm_m = posixpath.normpath(m_path)
        if entry is None:
            active.pop(norm_m, None)
        else:
            active[norm_m] = (entry["source"], entry["fstype"])

    best_mp: str | None = None
    best_pair: tuple[str, str] | None = None
    for cand_mp, pair in active.items():
        if _is_prefix(target, cand_mp):
            if best_mp is None or len(cand_mp) > len(best_mp):
                best_mp = cand_mp
                best_pair = pair

    if best_pair is None:
        return 1
    print(f"{best_pair[0]} {best_pair[1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
