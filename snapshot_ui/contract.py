"""与 system/ 下脚本的约定：默认值和取值范围直接从脚本源码里解析（ast），不在界面后端再写一份；
保险库报告的校验直接调用 system/zfs-vault-agent 里的函数（vault_agent()），界面不另写规则。"""

from __future__ import annotations

import ast
import types
from functools import lru_cache
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _Inline(ast.NodeTransformer):
    """把引用前面已定义常量的名字换成它的值（例如 {"root": DEFAULT_VAULT_ROOT}）。"""

    def __init__(self, known: dict[str, Any]):
        self.known = known

    def visit_Name(self, node: ast.Name) -> ast.AST:
        if node.id in self.known:
            return ast.copy_location(ast.Constant(self.known[node.id]), node)
        return node


@lru_cache(maxsize=None)
def _constants(script: str) -> dict[str, Any]:
    tree = ast.parse((PROJECT_ROOT / "system" / script).read_text(encoding="utf-8"))
    known: dict[str, Any] = {}
    for node in tree.body:
        target = node.target if isinstance(node, ast.AnnAssign) else (node.targets[0] if isinstance(node, ast.Assign) else None)
        if not isinstance(target, ast.Name) or node.value is None:
            continue
        try:
            known[target.id] = ast.literal_eval(_Inline(known).visit(node.value))
        except ValueError:
            continue  # 不是字面量（函数调用、正则等），界面用不到
    return known


def script_constant(script: str, name: str) -> Any:
    known = _constants(script)
    if name not in known:
        raise RuntimeError(f"system/{script} 中没有 {name}")
    return known[name]


DEFAULT_CONFIG: dict[str, Any] = script_constant("zfs-autosnap", "DEFAULT_CONFIG")
VAULT_DEFAULT: dict[str, Any] = script_constant("zfs-autosnap-admin", "DEFAULT_VAULT_CONFIG")
VAULT_INT_BOUNDS: dict[str, tuple[int, int]] = script_constant("zfs-autosnap-admin", "VAULT_INT_BOUNDS")
KEEP_MAX: int = script_constant("zfs-autosnap-admin", "KEEP_MAX")
VAULT_MAX_EXCLUDES: int = script_constant("zfs-autosnap-admin", "VAULT_MAX_EXCLUDES")
VAULT_MAX_PATTERN_LEN: int = script_constant("zfs-autosnap-admin", "VAULT_MAX_PATTERN_LEN")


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
    """system/zfs-vault-agent：保险库报告格式的唯一权威（validate_vault_report、parse_iso_utc 等）。
    agent 只在 __main__ 下执行 main()，作为模块加载没有副作用。"""
    return load_script(PROJECT_ROOT / "system" / "zfs-vault-agent", "zfs_vault_agent")
