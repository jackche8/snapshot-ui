#!/usr/bin/python3
"""假 systemctl：只支持 `list-timers ... -o json`，内容取自 FAKE_TIMERS 指向的 JSON 文件。"""

import os
import sys


def main() -> int:
    if "list-timers" not in sys.argv[1:]:
        print("fakesystemctl: unsupported", file=sys.stderr)
        return 1
    path = os.environ.get("FAKE_TIMERS")
    if not path or not os.path.exists(path):
        print("[]")
        return 0
    with open(path, encoding="utf-8") as fh:
        sys.stdout.write(fh.read())
    return 0


if __name__ == "__main__":
    sys.exit(main())
