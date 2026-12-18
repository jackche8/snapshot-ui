"""与 system/ 下脚本的约定：默认值、取值范围和保险库的固定说法都直接取自 system/ 下的脚本，界面后端不再写一份。

脚本没有 .py 后缀，用 load_script 当作模块加载；它们只在 __main__ 下执行 main()，加载没有副作用。
保险库的规则只有 system/code_vault_common.py 一份：zfs-autosnap-admin 加载时把 system/ 放进 sys.path 并导入它
（不写字节码），这里直接取那同一个模块，不另外导入一次。"""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def load_script(path: Path, name: str) -> types.ModuleType:
    """把没有 .py 后缀的脚本当作模块加载：读源码、compile 后 exec 到新模块里。
    不经过 importlib 的加载器，所以不会在脚本所在目录生成 __pycache__ 或 .pyc。"""
    src = path.read_text(encoding="utf-8")
    mod = types.ModuleType(name)
    mod.__file__ = str(path)
    exec(compile(src, str(path), "exec", dont_inherit=True), mod.__dict__)
    return mod


_autosnap = load_script(PROJECT_ROOT / "system" / "zfs-autosnap", "zfs_autosnap")
_admin = load_script(PROJECT_ROOT / "system" / "zfs-autosnap-admin", "zfs_autosnap_admin")
_common: types.ModuleType = sys.modules["code_vault_common"]


def common() -> types.ModuleType:
    """system/code_vault_common.py 本身（zfs-autosnap-admin 加载时导入的那一个）。"""
    return _common


DEFAULT_CONFIG: dict[str, Any] = _autosnap.DEFAULT_CONFIG
VAULT_DEFAULT: dict[str, Any] = _admin.DEFAULT_VAULT_CONFIG
KEEP_MAX: int = _admin.KEEP_MAX
VAULT_INT_BOUNDS: dict[str, tuple[int, int]] = _common.VAULT_INT_BOUNDS
VAULT_BOOL_KEYS: tuple[str, ...] = _common.VAULT_BOOL_KEYS
VAULT_MAX_EXCLUDES: int = _common.VAULT_MAX_EXCLUDES
VAULT_MAX_PATTERN_LEN: int = _common.VAULT_MAX_PATTERN_LEN
RETENTION_TEXT: str = _common.RETENTION_TEXT
reason_zh = _common.reason_zh
