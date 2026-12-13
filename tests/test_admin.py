"""Tests for system/zfs-autosnap-admin and system/org.ppbox.zfs-autosnap.policy."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

import fakezfs
from conftest import (
    ADMIN_BIN,
    FAKEZFS_BIN,
    FAKELOGGER_BIN,
    SYSTEM_DIR,
    base_env,
    load_script_module,
    read_json,
    read_logger_lines,
    write_json,
)


def _call_admin_as_root(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    state_path: Path,
    config_path: Path,
    log_path: Path,
    pkexec_uid: str = "1000",
) -> tuple[int, dict]:
    mod = load_script_module(Path(ADMIN_BIN), "zfs_autosnap_admin_mod")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setenv("ZFS_BIN", FAKEZFS_BIN)
    monkeypatch.setenv("FAKEZFS_STATE", str(state_path))
    monkeypatch.setenv("LOGGER_BIN", FAKELOGGER_BIN)
    monkeypatch.setenv("FAKELOGGER_LOG", str(log_path))
    monkeypatch.setenv("ZFS_AUTOSNAP_CONFIG", str(config_path))
    monkeypatch.setenv("PKEXEC_UID", pkexec_uid)

    rc = mod.main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    return rc, payload


def test_non_root_subprocess_refused(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("test requires non-root execution")
    proc = subprocess.run(
        [ADMIN_BIN, "show"],
        env=base_env({"ZFS_AUTOSNAP_CONFIG": str(tmp_path / "config.json")}),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert "root" in payload["error"].lower()


def test_show_defaults_and_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_path = tmp_path / "zfs.json"
    fakezfs.init_state(str(state_path))
    config_path = tmp_path / "config.json"
    log_path = tmp_path / "logger.jsonl"

    rc, payload = _call_admin_as_root(
        monkeypatch, capsys, ["show"], state_path, config_path, log_path
    )
    assert rc == 0
    assert payload["ok"] is True
    assert payload["using_default"] is True
    assert payload["config"]["dirs"] == ["/data", "/home/spp"]
    assert payload["config"]["keep"] == {
        "frequent": 96,
        "hourly": 48,
        "daily": 90,
        "weekly": 52,
    }

    custom = {
        "dirs": ["/data"],
        "keep": {"frequent": 20, "hourly": 30, "daily": 40, "weekly": 10},
    }
    write_json(config_path, custom)
    rc2, payload2 = _call_admin_as_root(
        monkeypatch, capsys, ["show"], state_path, config_path, log_path
    )
    assert rc2 == 0
    assert payload2["using_default"] is False
    assert payload2["config"] == custom


def test_add_dir_validations_backup_and_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    zfs_root = tmp_path / "zfs_data"
    zfs_sub = zfs_root / "proj"
    zfs_sub.mkdir(parents=True)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    reg_file = zfs_root / "file.txt"
    reg_file.write_text("hello", encoding="utf-8")

    symlink_to_zfs = tmp_path / "link_to_proj"
    symlink_to_zfs.symlink_to(zfs_sub)
    symlink_to_outside = zfs_root / "link_escape"
    symlink_to_outside.symlink_to(outside_dir)

    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/DATA", mountpoint=str(zfs_root), mounted="yes")
    fakezfs.add_dataset(state, "rpool/ROOT", mountpoint="/", mounted="yes")
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    initial_cfg = {
        "dirs": [str(zfs_root)],
        "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
    }
    write_json(config_path, initial_cfg)
    log_path = tmp_path / "logger.jsonl"

    # Relative path rejected.
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["add-dir", "relative/path"], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False

    # Non-existent path rejected.
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["add-dir", str(zfs_root / "missing")], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False

    # Regular file rejected.
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["add-dir", str(reg_file)], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False

    # Symlink escaping ZFS to outside tmpfs dir rejected (even though '/' is ZFS, st_dev differs!).
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["add-dir", str(symlink_to_outside)], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False

    # Symlink pointing to valid ZFS subdir succeeds and stores realpath.
    rc, p = _call_admin_as_root(
        monkeypatch,
        capsys,
        ["add-dir", str(symlink_to_zfs)],
        state_path,
        config_path,
        log_path,
        pkexec_uid="1042",
    )
    assert rc == 0 and p["ok"] is True
    assert p["path"] == str(zfs_sub.resolve())
    assert p["dataset"] == "rpool/DATA"
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o644

    # Backup file config.json.bak matches prior config!
    bak_path = Path(f"{config_path}.bak")
    assert bak_path.exists()
    assert read_json(bak_path) == initial_cfg

    # Audit log recorded with tag zfs-autosnap-admin and PKEXEC_UID.
    logs = read_logger_lines(log_path)
    assert len(logs) == 1
    assert "-t" in logs[0] and "zfs-autosnap-admin" in logs[0]
    assert any("PKEXEC_UID=1042" in tok for tok in logs[0])

    # Duplicate path (exact, trailing slash, and symlink) rejected!
    for dup in (str(zfs_sub), f"{zfs_sub}/", str(symlink_to_zfs)):
        rc, p = _call_admin_as_root(
            monkeypatch, capsys, ["add-dir", dup], state_path, config_path, log_path
        )
        assert rc != 0 and p["ok"] is False
        assert "already" in p["error"].lower()


def test_remove_dir_and_refuse_last(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_path = tmp_path / "zfs.json"
    fakezfs.init_state(str(state_path))
    config_path = tmp_path / "config.json"
    log_path = tmp_path / "logger.jsonl"

    initial = {
        "dirs": ["/data", "/home/spp"],
        "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
    }
    write_json(config_path, initial)

    # Removing unknown path rejected.
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["remove-dir", "/unknown"], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False

    # Removing one of two dirs succeeds and writes .bak.
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["remove-dir", "/home/spp/"], state_path, config_path, log_path, pkexec_uid="1001"
    )
    assert rc == 0 and p["ok"] is True
    assert p["config"]["dirs"] == ["/data"]
    assert read_json(Path(f"{config_path}.bak")) == initial

    # Removing the LAST remaining dir is rejected!
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["remove-dir", "/data"], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False
    assert "last" in p["error"].lower()
    assert read_json(config_path)["dirs"] == ["/data"]


@pytest.mark.parametrize(
    ("label", "min_val"),
    [("frequent", 4), ("hourly", 24), ("daily", 7), ("weekly", 4)],
)
def test_set_keep_bounds_and_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    label: str,
    min_val: int,
) -> None:
    state_path = tmp_path / "zfs.json"
    fakezfs.init_state(str(state_path))
    config_path = tmp_path / "config.json"
    log_path = tmp_path / "logger.jsonl"
    write_json(
        config_path,
        {
            "dirs": ["/data"],
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        },
    )

    # Below min rejected.
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["set-keep", label, str(min_val - 1)], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False

    # Above max (1000) rejected.
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["set-keep", label, "1001"], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False

    # Exact min accepted.
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["set-keep", label, str(min_val)], state_path, config_path, log_path, pkexec_uid="1000"
    )
    assert rc == 0 and p["ok"] is True
    assert p["config"]["keep"][label] == min_val

    # Exact max (1000) accepted.
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["set-keep", label, "1000"], state_path, config_path, log_path
    )
    assert rc == 0 and p["ok"] is True
    assert p["config"]["keep"][label] == 1000

    # Non-integer and bad label rejected.
    for bad_args in (["set-keep", label, "10.5"], ["set-keep", label, "abc"], ["set-keep", "yearly", "10"]):
        rc, p = _call_admin_as_root(
            monkeypatch, capsys, bad_args, state_path, config_path, log_path
        )
        assert rc != 0 and p["ok"] is False


def test_polkit_policy_xml() -> None:
    policy_path = SYSTEM_DIR / "org.ppbox.zfs-autosnap.policy"
    tree = ET.parse(policy_path)
    root = tree.getroot()
    assert root.tag == "policyconfig"

    actions = root.findall("action")
    assert len(actions) == 1
    action = actions[0]
    assert action.attrib["id"] == "org.ppbox.zfs-autosnap.admin"

    messages = [el.text for el in action.findall("message")]
    assert "修改备份配置需要管理员密码" in messages

    defaults = action.find("defaults")
    assert defaults is not None
    assert defaults.findtext("allow_any") == "no"
    assert defaults.findtext("allow_inactive") == "no"
    assert defaults.findtext("allow_active") == "auth_admin"

    ann = action.find("annotate[@key='org.freedesktop.policykit.exec.path']")
    assert ann is not None
    assert ann.text == "/usr/local/sbin/zfs-autosnap-admin"
