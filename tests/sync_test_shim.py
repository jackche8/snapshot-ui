#!/usr/bin/python3 -I
"""Test-only shim that loads the real `system/code-vault-sync` module and patches `MIRROR_BASE_DIR`.

Production `system/code-vault-sync` has NO environment override for mirror paths; unit tests and
`tests/zfs_it.sh` invoke this shim so the real script runs against an isolated temporary mirror directory.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import sys

sys.dont_write_bytecode = True


def _load_sync_module(sync_script_path: str):
    script_dir = os.path.dirname(os.path.realpath(sync_script_path))
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    loader = importlib.machinery.SourceFileLoader("code_vault_sync_under_test", sync_script_path)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def main() -> int:
    default_script = os.path.join(
        os.path.dirname(os.path.dirname(os.path.realpath(__file__))),
        "system",
        "code-vault-sync",
    )
    sync_script_path = os.environ.get("TEST_CODE_VAULT_SYNC_PATH", default_script)
    mod = _load_sync_module(sync_script_path)

    test_mirror_base = os.environ.get("TEST_MIRROR_BASE_DIR")
    if test_mirror_base:
        mod.MIRROR_BASE_DIR = test_mirror_base

    for const, env_name in (("BROWSE_KEY_DIR", "TEST_BROWSE_KEY_DIR"), ("BROWSE_TMP_DIR", "TEST_BROWSE_TMP_DIR")):
        if os.environ.get(env_name):
            setattr(mod, const, os.environ[env_name])
    if os.environ.get("TEST_BROWSE_RSYNC_OUTPUT_BYTES"):   # a small cap, so a test reaches it with few files
        mod.BROWSE_RSYNC_OUTPUT_BYTES = int(os.environ["TEST_BROWSE_RSYNC_OUTPUT_BYTES"])

    test_mountinfo = os.environ.get("TEST_MOUNTINFO_PATH")
    if test_mountinfo:
        mod.MOUNTINFO_PATH = test_mountinfo

    return int(mod.main())


if __name__ == "__main__":
    sys.exit(main())
