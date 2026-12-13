#!/usr/bin/python3
"""Fake `lvs` CLI backed by FAKEZFS_STATE JSON."""

from __future__ import annotations

import json
import os
import sys


def main() -> int:
    state_path = os.environ.get("FAKEZFS_STATE")
    if not state_path:
        print("fakelvs: FAKEZFS_STATE not set", file=sys.stderr)
        return 127

    args = sys.argv[1:]
    target: str | None = None
    i = 0
    while i < len(args):
        tok = args[i]
        if tok in ("-o", "--options") and i + 1 < len(args):
            i += 2
        elif tok.startswith("-"):
            i += 1
        else:
            target = tok
            i += 1

    if not target:
        print("fakelvs: missing thinpool target", file=sys.stderr)
        return 2

    with open(state_path, "r", encoding="utf-8") as fh:
        state = json.load(fh)

    thinpools = state.get("thinpools", {})
    if target in thinpools:
        info = thinpools[target]
        if info is None:
            print(f"Volume group/LV {target} not found", file=sys.stderr)
            return 5
        data_pct = float(info.get("data_percent", 25.0))
        meta_pct = float(info.get("metadata_percent", 10.0))
    else:
        data_pct = 25.0
        meta_pct = 10.0

    print(f"  {data_pct:.2f}  {meta_pct:.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
