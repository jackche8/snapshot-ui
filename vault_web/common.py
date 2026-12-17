"""system/code_vault_common.py：宿主机、同步容器和这个页面共用的那一份规则（校验、常量、中文原因）。

网页容器里它和 vault_web 一起解包在同一个项目目录下（install.sh 打的包）。这里把它当作模块加载一次，
登记为 sys.modules["code_vault_common"]：读源码、compile 后 exec，不经过 importlib 的加载器，
所以不会在 system/ 下生成 __pycache__。已经加载过（同一进程里别处先导入了）就直接用那一份。
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

PATH = Path(__file__).resolve().parent.parent / "system" / "code_vault_common.py"
NAME = "code_vault_common"


def _load() -> types.ModuleType:
    mod = sys.modules.get(NAME)
    if mod is not None:
        return mod
    mod = types.ModuleType(NAME)
    mod.__file__ = str(PATH)
    sys.modules[NAME] = mod
    try:
        exec(compile(PATH.read_text(encoding="utf-8"), str(PATH), "exec", dont_inherit=True), mod.__dict__)
    except BaseException:
        del sys.modules[NAME]
        raise
    return mod


cvc = _load()
