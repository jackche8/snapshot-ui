"""与 system/ 下脚本的约定：默认值和取值范围直接从脚本源码里解析（ast），不在界面后端再写一份。"""

from __future__ import annotations

import ast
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
