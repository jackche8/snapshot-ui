#!/usr/bin/python3
"""假 xdg-open：不打开窗口，只把参数记录到 FAKE_XDG_LOG。"""

import os
import sys

log = os.environ.get("FAKE_XDG_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(" ".join(sys.argv[1:]) + "\n")
sys.exit(0)
