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
    assert payload["config"]["vault"]["dirs"] == ["/data/projects", "/data/desktop", "/data/backup"]
    assert payload["config"]["vault"]["every_minutes"] == 20
    assert payload["config"]["vault"]["keep_last"] == 2
    assert payload["config"]["vault"]["keep_daily_days"] == 7
    assert payload["config"]["vault"]["keep_env"] is True
    assert payload["config"]["vault"]["respect_gitignore"] is True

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
    assert payload2["config"]["dirs"] == ["/data"]
    assert payload2["config"]["keep"] == custom["keep"]
    assert payload2["config"]["retired"] == {}
    assert payload2["config"]["vault"]["every_minutes"] == 20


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
        "dir_datasets": {
            "/data": "rpool/DATA",
            "/home/spp": "rpool/USERDATA/home_j9vkcm",
        },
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
    [("frequent", 1), ("hourly", 1), ("daily", 1), ("weekly", 1)],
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


def test_remove_dir_records_retired_and_readd_clears_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    d1 = tmp_path / "data"
    d1_sub = d1 / "sub"
    d2 = tmp_path / "home"
    d1_sub.mkdir(parents=True)
    d2.mkdir(parents=True)

    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/DATA", mountpoint=str(d1), mounted="yes")
    fakezfs.add_dataset(state, "rpool/HOME", mountpoint=str(d2), mounted="yes")
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    write_json(
        config_path,
        {
            "dirs": [str(d1), str(d1_sub), str(d2)],
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
            "retired": {},
            "dir_datasets": {
                str(d1): "rpool/DATA",
                str(d1_sub): "rpool/DATA",
                str(d2): "rpool/HOME",
            },
        },
    )
    log_path = tmp_path / "logger.jsonl"

    # Removing d1_sub leaves d1 on rpool/DATA -> rpool/DATA must NOT be retired!
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["remove-dir", str(d1_sub)], state_path, config_path, log_path
    )
    assert rc == 0 and p["ok"] is True
    assert p["retired_dataset"] is None
    assert "rpool/DATA" not in p["config"]["retired"]

    # Removing d2 leaves no dirs on rpool/HOME -> rpool/HOME MUST be added to retired!
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["remove-dir", str(d2)], state_path, config_path, log_path
    )
    assert rc == 0 and p["ok"] is True
    assert p["retired_dataset"] == "rpool/HOME"
    assert "rpool/HOME" in p["config"]["retired"]

    # Re-adding d2 clears rpool/HOME from retired and updates dir_datasets!
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["add-dir", str(d2)], state_path, config_path, log_path
    )
    assert rc == 0 and p["ok"] is True
    assert "rpool/HOME" not in p["config"]["retired"]
    assert p["config"]["dir_datasets"][str(d2.resolve())] == "rpool/HOME"


def test_vault_dir_subcommands_and_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_path = tmp_path / "zfs.json"
    fakezfs.init_state(str(state_path))
    config_path = tmp_path / "config.json"
    log_path = tmp_path / "logger.jsonl"

    # Relative path, root '/', '/data' itself, paths outside '/data/', globs, '..' all rejected.
    root_link = tmp_path / "to_root"
    root_link.symlink_to("/")
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    for bad_path in (
        "rel/dir",
        "/",
        "/data",
        "/data/..",
        "/data2/foo",
        "/home/spp",
        "/etc/ssh",
        "/data/proj*",
        "/data/a?b",
        str(root_link),
        str(outside_dir),
    ):
        rc, p = _call_admin_as_root(
            monkeypatch, capsys, ["vault-add-dir", bad_path], state_path, config_path, log_path
        )
        assert rc != 0 and p["ok"] is False, f"should reject {bad_path}"

    # P1-3: child of existing '/data/projects' rejected!
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["vault-add-dir", "/data/projects/sub"], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False
    assert "overlap" in p["error"].lower()

    # Add valid vault dir under /data/ and reject duplicate and parent of it.
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["vault-add-dir", "/data/work/repo"], state_path, config_path, log_path
    )
    assert rc == 0 and p["ok"] is True
    assert "/data/work/repo" in p["config"]["vault"]["dirs"]

    # Duplicate rejected.
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["vault-add-dir", "/data/work/repo/"], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False

    # P1-3: parent of existing '/data/work/repo' rejected!
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["vault-add-dir", "/data/work"], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False
    assert "overlap" in p["error"].lower()

    # Remove existing dir succeeds; removing unknown dir fails.
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["vault-remove-dir", "/data/work/repo"], state_path, config_path, log_path
    )
    assert rc == 0 and p["ok"] is True
    assert "/data/work/repo" not in p["config"]["vault"]["dirs"]

    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["vault-remove-dir", "/data/no_such_dir"], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False

    # Max 50 dirs enforced.
    cfg = read_json(config_path)
    cfg["vault"]["dirs"] = [f"/data/dir_{i}" for i in range(50)]
    write_json(config_path, cfg)
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["vault-add-dir", "/data/dir_50"], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False
    assert "50" in p["error"]


def test_vault_exclude_subcommands_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_path = tmp_path / "zfs.json"
    fakezfs.init_state(str(state_path))
    config_path = tmp_path / "config.json"
    log_path = tmp_path / "logger.jsonl"

    bad_patterns = [
        "",
        "   ",
        "+ .env",
        "+foo",
        "- node_modules/",
        "-foo",
        ":- .gitignore",
        ":foo",
        ". /etc/passwd",
        ".\t/etc/passwd",
        "!",
        "!important",
        "foo\nbar",
        "foo\rbar",
        "../secret",
        "a/../b",
        "foo..bar",
        "a" * 201,
        " leading-space/",
    ]
    for pat in bad_patterns:
        rc, p = _call_admin_as_root(
            monkeypatch, capsys, ["vault-add-exclude", pat], state_path, config_path, log_path
        )
        assert rc != 0 and p["ok"] is False, f"pattern should be rejected: {pat!r}"

    # Valid pure pattern (including dot-prefixed without space like .tox/) succeeds.
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["vault-add-exclude", ".tox/"], state_path, config_path, log_path
    )
    assert rc == 0 and p["ok"] is True
    assert ".tox/" in p["config"]["vault"]["exclude"]

    # Duplicate rejected.
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["vault-add-exclude", ".tox/"], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False

    # Remove pattern succeeds; removing missing fails.
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["vault-remove-exclude", ".tox/"], state_path, config_path, log_path
    )
    assert rc == 0 and p["ok"] is True
    assert ".tox/" not in p["config"]["vault"]["exclude"]

    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["vault-remove-exclude", "nonexistent/"], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False

    # Max 200 exclude patterns enforced.
    cfg = read_json(config_path)
    cfg["vault"]["exclude"] = [f"pat_{i}/" for i in range(200)]
    write_json(config_path, cfg)
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["vault-add-exclude", "pat_200/"], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False
    assert "200" in p["error"]


def test_vault_set_subcommand_bounds_and_types(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_path = tmp_path / "zfs.json"
    fakezfs.init_state(str(state_path))
    config_path = tmp_path / "config.json"
    log_path = tmp_path / "logger.jsonl"

    valid_cases = [
        ("every_minutes", "10", 10),
        ("every_minutes", "1440", 1440),
        ("keep_last", "1", 1),
        ("keep_last", "1000", 1000),
        ("keep_daily_days", "7", 7),
        ("keep_daily_days", "3650", 3650),
        ("keep_env", "false", False),
        ("keep_env", "true", True),
        ("respect_gitignore", "false", False),
        ("respect_gitignore", "true", True),
    ]
    for key, raw, expected in valid_cases:
        rc, p = _call_admin_as_root(
            monkeypatch, capsys, ["vault-set", key, raw], state_path, config_path, log_path
        )
        assert rc == 0 and p["ok"] is True
        assert p["config"]["vault"][key] is expected if isinstance(expected, bool) else p["config"]["vault"][key] == expected

    invalid_cases = [
        ("every_minutes", "9"),
        ("every_minutes", "1441"),
        ("every_minutes", "abc"),
        ("keep_last", "0"),
        ("keep_last", "1001"),
        ("keep_daily_days", "6"),
        ("keep_daily_days", "3651"),
        ("keep_env", "yes"),
        ("respect_gitignore", "1"),
        ("floor_days", "1"),
        ("unknown_key", "10"),
    ]
    for key, raw in invalid_cases:
        rc, p = _call_admin_as_root(
            monkeypatch, capsys, ["vault-set", key, raw], state_path, config_path, log_path
        )
        assert rc != 0 and p["ok"] is False, f"vault-set {key} {raw} should fail"


def test_p1_6_repro_symlink_remove_dir_exact_match_ambiguous_reject_and_trusted_retire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Repro review P1-6: A becomes symlink to B; remove-dir B must remove B & retire DS_B, not A/DS_A."""
    dir_b = tmp_path / "dir_b"
    dir_b.mkdir()
    # A is listed FIRST in config, and later turned into a symlink pointing to B!
    dir_a = tmp_path / "dir_a"
    dir_a.symlink_to(dir_b)
    # Third symlink C also points to B -> ambiguous via realpath!
    link_c = tmp_path / "link_c"
    link_c.symlink_to(dir_b)

    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/DS_A", mountpoint=str(tmp_path / "orig_a"), mounted="yes")
    fakezfs.add_dataset(state, "rpool/DS_B", mountpoint=str(dir_b), mounted="yes")
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    base_cfg = {
        "dirs": [str(dir_a), str(dir_b)],
        "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        "retired": {},
        "dir_datasets": {
            str(dir_a): "rpool/DS_A",
            str(dir_b): "rpool/DS_B",
        },
    }
    write_json(config_path, base_cfg)
    log_path = tmp_path / "logger.jsonl"

    # 1) Ambiguous realpath removal via link_c (matches both dir_a and dir_b) MUST be rejected!
    rc_amb, p_amb = _call_admin_as_root(
        monkeypatch, capsys, ["remove-dir", str(link_c)], state_path, config_path, log_path
    )
    assert rc_amb != 0 and p_amb["ok"] is False
    assert "ambiguous" in p_amb["error"].lower()
    assert read_json(config_path)["dirs"] == [str(dir_a), str(dir_b)]

    # 2) Exact removal of dir_b MUST remove dir_b (NOT dir_a!), retire rpool/DS_B (NOT rpool/DS_A!),
    #    and preserve dir_datasets[dir_a] == "rpool/DS_A"!
    rc_b, p_b = _call_admin_as_root(
        monkeypatch, capsys, ["remove-dir", str(dir_b)], state_path, config_path, log_path
    )
    assert rc_b == 0 and p_b["ok"] is True
    assert p_b["path"] == str(dir_b)
    assert p_b["retired_dataset"] == "rpool/DS_B"
    assert p_b["config"]["dirs"] == [str(dir_a)]
    assert "rpool/DS_B" in p_b["config"]["retired"]
    assert "rpool/DS_A" not in p_b["config"]["retired"]
    assert p_b["config"]["dir_datasets"][str(dir_a)] == "rpool/DS_A"
    assert str(dir_b) not in p_b["config"]["dir_datasets"]

    # 3) Test vault-remove-dir ambiguous realpath rejection & exact match priority too!
    vault_b = tmp_path / "vb"
    vault_b.mkdir()
    vault_a = tmp_path / "va"
    vault_a.symlink_to(vault_b)
    vault_c = tmp_path / "vc"
    vault_c.symlink_to(vault_b)

    # Bypass validate_vault_section on load by using valid /data paths for vault-remove-dir exact match test
    # and test find_dir_index directly on symlinked paths!
    mod = load_script_module(Path(ADMIN_BIN), "zfs_autosnap_admin_p16")
    idx_amb, err_amb = mod.find_dir_index([str(vault_a), str(vault_b)], str(vault_c))
    assert idx_amb is None and err_amb is not None and "ambiguous" in err_amb.lower()
    idx_exact, err_exact = mod.find_dir_index([str(vault_a), str(vault_b)], str(vault_b))
    assert err_exact is None and idx_exact == 1


def test_p1_6_repro_missing_or_incomplete_trusted_mapping_rejects_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Repro review P1-6: when saved trusted mapping is missing/incomplete, admin MUST refuse retirement (never infer from live mounts)."""
    parent_dir = tmp_path / "root"
    sub_dir = parent_dir / "sub"
    other_dir = parent_dir / "other"
    sub_dir.mkdir(parents=True)
    other_dir.mkdir(parents=True)

    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    # Sub-dataset is unmounted; live mount resolution would falsely identify sub_dir as rpool/PARENT!
    fakezfs.add_dataset(state, "rpool/PARENT", mountpoint=str(parent_dir), mounted="yes")
    fakezfs.add_dataset(state, "rpool/SUB", mountpoint=str(sub_dir), mounted="no")
    fakezfs.add_dataset(state, "rpool/OTHER", mountpoint=str(other_dir), mounted="yes")
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    log_path = tmp_path / "logger.jsonl"
    monkeypatch.setenv("ZFS_AUTOSNAP_STATUS", str(tmp_path / "no_status.json"))

    # Case 1: Missing mapping for removed dir (sub_dir) -> MUST reject and NOT retire rpool/PARENT!
    cfg1 = {
        "dirs": [str(sub_dir), str(other_dir)],
        "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        "retired": {},
        "dir_datasets": {str(other_dir): "rpool/OTHER"},
    }
    write_json(config_path, cfg1)
    rc1, p1 = _call_admin_as_root(
        monkeypatch, capsys, ["remove-dir", str(sub_dir)], state_path, config_path, log_path
    )
    assert rc1 != 0 and p1["ok"] is False
    assert "trusted" in p1["error"].lower()
    assert read_json(config_path) == cfg1

    # Case 2: Incomplete mapping (removed dir has mapping, but remaining dir lacks mapping) -> MUST reject!
    cfg2 = {
        "dirs": [str(sub_dir), str(other_dir)],
        "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        "retired": {},
        "dir_datasets": {str(sub_dir): "rpool/SUB"},
    }
    write_json(config_path, cfg2)
    rc2, p2 = _call_admin_as_root(
        monkeypatch, capsys, ["remove-dir", str(sub_dir)], state_path, config_path, log_path
    )
    assert rc2 != 0 and p2["ok"] is False
    assert "incomplete" in p2["error"].lower()
    assert read_json(config_path) == cfg2


def test_replace_dir_atomic_success_retirement_and_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    d_old = tmp_path / "ds_old"
    d_new = tmp_path / "ds_new"
    d_same = d_old / "sub"
    d_outside = tmp_path / "outside"
    d_old.mkdir()
    d_new.mkdir()
    d_same.mkdir()
    d_outside.mkdir()

    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/OLD", mountpoint=str(d_old), mounted="yes")
    fakezfs.add_dataset(state, "rpool/NEW", mountpoint=str(d_new), mounted="yes")
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    log_path = tmp_path / "logger.jsonl"
    monkeypatch.setenv("ZFS_AUTOSNAP_STATUS", str(tmp_path / "no_status.json"))

    # Works atomically even when len(dirs) == 1! Retires rpool/OLD and clears rpool/NEW from retired.
    initial = {
        "dirs": [str(d_old)],
        "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        "retired": {"rpool/NEW": "2026-12-01T00:00:00+00:00"},
        "dir_datasets": {str(d_old): "rpool/OLD"},
    }
    write_json(config_path, initial)

    # Rejections leave config untouched (atomicity):
    # 1) NEW not on ZFS
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["replace-dir", str(d_old), str(d_outside)], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False
    assert read_json(config_path) == initial
    assert not Path(f"{config_path}.bak").exists()

    # 2) OLD not found
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["replace-dir", "/no/such", str(d_new)], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False
    assert read_json(config_path) == initial

    # 3) NEW identical to OLD
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["replace-dir", str(d_old), str(d_old)], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False
    assert read_json(config_path) == initial

    # 4) Valid atomic replace across datasets (even with single dir!):
    rc, p = _call_admin_as_root(
        monkeypatch,
        capsys,
        ["replace-dir", str(d_old), str(d_new)],
        state_path,
        config_path,
        log_path,
        pkexec_uid="1055",
    )
    assert rc == 0 and p["ok"] is True
    assert p["action"] == "replace-dir"
    assert p["old_path"] == str(d_old)
    assert p["new_path"] == str(d_new.resolve())
    assert p["dataset"] == "rpool/NEW"
    assert p["retired_dataset"] == "rpool/OLD"
    assert p["config"]["dirs"] == [str(d_new.resolve())]
    assert "rpool/OLD" in p["config"]["retired"]
    assert "rpool/NEW" not in p["config"]["retired"]
    assert p["config"]["dir_datasets"] == {str(d_new.resolve()): "rpool/NEW"}
    assert read_json(Path(f"{config_path}.bak")) == initial
    logs = read_logger_lines(log_path)
    assert any("PKEXEC_UID=1055" in " ".join(l) and "replace-dir" in " ".join(l) for l in logs)

    # 5) Replace on SAME dataset must NOT retire that dataset!
    same_cfg = {
        "dirs": [str(d_old)],
        "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        "retired": {},
        "dir_datasets": {str(d_old): "rpool/OLD"},
    }
    write_json(config_path, same_cfg)
    rc_s, p_s = _call_admin_as_root(
        monkeypatch, capsys, ["replace-dir", str(d_old), str(d_same)], state_path, config_path, log_path
    )
    assert rc_s == 0 and p_s["ok"] is True
    assert p_s["retired_dataset"] is None
    assert "rpool/OLD" not in p_s["config"]["retired"]

    # 6) Missing trusted mapping for OLD refuses replace atomically!
    missing_map_cfg = {
        "dirs": [str(d_old)],
        "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        "retired": {},
    }
    write_json(config_path, missing_map_cfg)
    rc_m, p_m = _call_admin_as_root(
        monkeypatch, capsys, ["replace-dir", str(d_old), str(d_new)], state_path, config_path, log_path
    )
    assert rc_m != 0 and p_m["ok"] is False
    assert read_json(config_path) == missing_map_cfg


def test_vault_replace_dir_atomic_success_and_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_path = tmp_path / "zfs.json"
    fakezfs.init_state(str(state_path))
    config_path = tmp_path / "config.json"
    log_path = tmp_path / "logger.jsonl"

    initial = {
        "dirs": ["/data"],
        "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        "retired": {},
        "vault": {
            "dirs": ["/data/projects", "/data/backup"],
            "exclude": ["node_modules/"],
            "keep_env": True,
            "respect_gitignore": True,
            "every_minutes": 20,
            "keep_last": 2,
            "keep_daily_days": 7,
        },
    }
    write_json(config_path, initial)

    # Rejections leave config untouched:
    # outside /data/, /data itself, glob, overlaps another entry, overlaps OLD (child/parent/same), missing OLD
    bad_pairs = [
        ("/data/projects", "/home/spp"),
        ("/data/projects", "/data"),
        ("/data/projects", "/data/work*"),
        ("/data/projects", "/data/backup"),
        ("/data/projects", "/data/backup/sub"),
        ("/data/projects", "/data/projects/sub"),
        ("/data/projects", "/data/projects"),
        ("/data/not_present", "/data/newdir"),
    ]
    for old_p, new_p in bad_pairs:
        rc, p = _call_admin_as_root(
            monkeypatch, capsys, ["vault-replace-dir", old_p, new_p], state_path, config_path, log_path
        )
        assert rc != 0 and p["ok"] is False, f"vault-replace-dir {old_p} -> {new_p} should fail"
        assert read_json(config_path) == initial

    # Valid atomic replace preserves list order, writes .bak, and logs PKEXEC_UID!
    rc, p = _call_admin_as_root(
        monkeypatch,
        capsys,
        ["vault-replace-dir", "/data/projects", "/data/code"],
        state_path,
        config_path,
        log_path,
        pkexec_uid="1088",
    )
    assert rc == 0 and p["ok"] is True
    assert p["action"] == "vault-replace-dir"
    assert p["old_path"] == "/data/projects"
    assert p["new_path"] == "/data/code"
    assert p["config"]["vault"]["dirs"] == ["/data/code", "/data/backup"]
    assert read_json(Path(f"{config_path}.bak")) == initial
    logs = read_logger_lines(log_path)
    assert any("PKEXEC_UID=1088" in " ".join(l) and "vault-replace-dir" in " ".join(l) for l in logs)

    # Also works when len(vault.dirs) == 1!
    single_cfg = read_json(config_path)
    single_cfg["vault"]["dirs"] = ["/data/code"]
    write_json(config_path, single_cfg)
    rc2, p2 = _call_admin_as_root(
        monkeypatch, capsys, ["vault-replace-dir", "/data/code", "/data/repos"], state_path, config_path, log_path
    )
    assert rc2 == 0 and p2["ok"] is True
    assert p2["config"]["vault"]["dirs"] == ["/data/repos"]



