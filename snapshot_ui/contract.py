"""与 system/ 下脚本的约定：默认值、取值范围和保险库报告的校验都直接取自 system/ 下的脚本，界面后端不再写一份。

脚本没有 .py 后缀，用 load_script 当作模块加载；它们只在 __main__ 下执行 main()，加载没有副作用。
保险库的校验规则只有 system/code_vault_common.py 一份，admin 和 agent 都从它导入，这里经由这两个脚本取用。"""

from __future__ import annotations

import types
from functools import lru_cache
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


@lru_cache(maxsize=1)
def vault_agent() -> types.ModuleType:
    """system/zfs-vault-agent：界面读取保险库报告时用的规则（validate_vault_report、parse_iso_utc 等，
    均来自 code_vault_common.py）。"""
    return load_script(PROJECT_ROOT / "system" / "zfs-vault-agent", "zfs_vault_agent")


def common() -> types.ModuleType:
    """system/code_vault_common.py 本身（agent 加载时已经导入；不另外导入一次，免得在 system/ 下留字节码缓存）。"""
    import sys

    vault_agent()
    return sys.modules["code_vault_common"]


_autosnap = load_script(PROJECT_ROOT / "system" / "zfs-autosnap", "zfs_autosnap")
_admin = load_script(PROJECT_ROOT / "system" / "zfs-autosnap-admin", "zfs_autosnap_admin")

DEFAULT_CONFIG: dict[str, Any] = _autosnap.DEFAULT_CONFIG
VAULT_DEFAULT: dict[str, Any] = _admin.DEFAULT_VAULT_CONFIG
KEEP_MAX: int = _admin.KEEP_MAX
VAULT_INT_BOUNDS: dict[str, tuple[int, int]] = _admin.VAULT_INT_BOUNDS
VAULT_BOOL_KEYS: tuple[str, ...] = _admin.VAULT_BOOL_KEYS
VAULT_MAX_EXCLUDES: int = _admin.VAULT_MAX_EXCLUDES
VAULT_MAX_PATTERN_LEN: int = _admin.VAULT_MAX_PATTERN_LEN
