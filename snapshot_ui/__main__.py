"""入口：`python3 -m snapshot_ui serve`，或在隔离模式下 `python3 -I <项目>/snapshot_ui serve`。

`python3 -I -m snapshot_ui` 在隔离模式下不会把工作目录加入 sys.path，找不到本包；
直接运行包目录时 sys.path[0] 是包目录本身，这里把它换成项目根目录后再按包导入。
"""

import os
import sys

if not __package__:
    pkg_dir = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(pkg_dir)
    sys.path = [root] + [p for p in sys.path if os.path.abspath(p or ".") != pkg_dir]

from snapshot_ui.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
