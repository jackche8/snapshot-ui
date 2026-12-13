#!/usr/bin/python3
"""Fake `logger` CLI that appends invocations to FAKELOGGER_LOG as JSON lines."""

from __future__ import annotations

import json
import os
import sys


def main() -> int:
    log_path = os.environ.get("FAKELOGGER_LOG")
    if log_path:
        os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(sys.argv[1:], ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
