#!/usr/bin/python3
"""Fake `zpool` CLI backed by the same JSON state file as fakezfs.py."""

from __future__ import annotations

import json
import os
import sys


def main() -> int:
    state_path = os.environ.get("FAKEZFS_STATE")
    if not state_path:
        print("fakezpool: FAKEZFS_STATE not set", file=sys.stderr)
        return 127

    args = sys.argv[1:]
    if not args or args[0] != "list":
        print(f"unsupported zpool subcommand: {args}", file=sys.stderr)
        return 2

    with open(state_path, "r", encoding="utf-8") as fh:
        state = json.load(fh)

    props = ["name"]
    parseable = False
    targets: list[str] = []
    i = 1
    while i < len(args):
        tok = args[i]
        if tok == "-H":
            i += 1
        elif tok == "-p":
            parseable = True
            i += 1
        elif tok == "-o" and i + 1 < len(args):
            props = args[i + 1].split(",")
            i += 2
        elif tok.startswith("-"):
            print(f"unsupported option {tok}", file=sys.stderr)
            return 2
        else:
            targets.append(tok)
            i += 1

    pools = state.get("pools", {})
    names = targets if targets else sorted(pools.keys())
    for pool in names:
        if pool not in pools:
            print(f"cannot open '{pool}': no such pool", file=sys.stderr)
            return 1
        info = pools[pool]
        vals = []
        for p in props:
            if p == "name":
                vals.append(pool)
            elif p == "capacity":
                cap = int(info.get("capacity", 0))
                vals.append(str(cap) if parseable else f"{cap}%")
            else:
                vals.append(str(info.get(p, "-")))
        print("\t".join(vals))
    return 0


if __name__ == "__main__":
    sys.exit(main())
