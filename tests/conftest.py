"""Shared pytest helpers and paths for snapshot-ui system tests."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SYSTEM_DIR = PROJECT_ROOT / "system"
TESTS_DIR = PROJECT_ROOT / "tests"

AUTOSNAP_BIN = str(SYSTEM_DIR / "zfs-autosnap")
ADMIN_BIN = str(SYSTEM_DIR / "zfs-autosnap-admin")
AGENT_BIN = str(SYSTEM_DIR / "zfs-vault-agent")
CODE_VAULT_COMMON_PATH = SYSTEM_DIR / "code_vault_common.py"
CODE_VAULT_SYNC_BIN = str(SYSTEM_DIR / "code-vault-sync")
CODE_VAULT_SNAP_BIN = str(SYSTEM_DIR / "code-vault-snap")
SYNC_TEST_SHIM_BIN = str(TESTS_DIR / "sync_test_shim.py")

FAKEZFS_BIN = str(TESTS_DIR / "fakezfs.py")
FAKEZPOOL_BIN = str(TESTS_DIR / "fakezpool.py")
FAKEFINDMNT_BIN = str(TESTS_DIR / "fakefindmnt.py")
FAKELVS_BIN = str(TESTS_DIR / "fakelvs.py")
FAKELOGGER_BIN = str(TESTS_DIR / "fakelogger.py")


def read_logger_lines(log_path: Path) -> list[list[str]]:
    if not log_path.exists():
        return []
    lines = []
    for raw in log_path.read_text(encoding="utf-8").splitlines():
        if raw.strip():
            lines.append(json.loads(raw))
    return lines


def load_script_module(script_path: Path, mod_name: str) -> Any:
    prev = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        loader = importlib.machinery.SourceFileLoader(mod_name, str(script_path))
        spec = importlib.util.spec_from_loader(mod_name, loader)
        assert spec is not None
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        return module
    finally:
        sys.dont_write_bytecode = prev


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def base_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "ZFS_BIN": FAKEZFS_BIN,
        "ZPOOL_BIN": FAKEZPOOL_BIN,
        "FINDMNT_BIN": FAKEFINDMNT_BIN,
        "LVS_BIN": FAKELVS_BIN,
        "LOGGER_BIN": FAKELOGGER_BIN,
    }
    if extra:
        env.update(extra)
    return env
