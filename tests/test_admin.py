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
    AGENT_BIN,
    CODE_VAULT_COMMON_PATH,
    FAKEFINDMNT_BIN,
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
    findmnt_bin: str = FAKEFINDMNT_BIN,
) -> tuple[int, dict]:
    mod = load_script_module(Path(ADMIN_BIN), "zfs_autosnap_admin_mod")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setenv("ZFS_BIN", FAKEZFS_BIN)
    monkeypatch.setenv("FINDMNT_BIN", findmnt_bin)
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
    assert payload["config"]["dirs"] == ["/data", "/home"]
    assert payload["config"]["keep"] == {
        "frequent": 96,
        "hourly": 48,
        "daily": 90,
        "weekly": 52,
    }
    assert payload["config"]["vault"]["root"] == "/data"
    assert payload["config"]["vault"]["dirs"] == ["/data/projects", "/data/desktop", "/data/backup"]
    assert payload["config"]["vault"]["dir_excludes"] == {}
    assert payload["config"]["vault"]["every_minutes"] == 20
    assert payload["config"]["vault"]["keep_all_days"] == 7
    assert payload["config"]["vault"]["keep_daily_days"] == 30
    assert "keep_last" not in payload["config"]["vault"]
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

    # Symlink escaping ZFS rejected with explicit symlink message.
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["add-dir", str(symlink_to_outside)], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False
    assert "符号链接" in p["error"]

    # C.2: Symlink even pointing to a valid ZFS subdir MUST be rejected with realpath hint!
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["add-dir", str(symlink_to_zfs)], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False
    assert "符号链接" in p["error"]
    assert str(zfs_sub.resolve()) in p["error"]

    # C.2: Paths with '..' or trailing slash MUST be rejected!
    for non_norm in (f"{zfs_sub}/", f"{zfs_root}/proj/../proj", f"{zfs_root}/./proj"):
        rc, p = _call_admin_as_root(
            monkeypatch, capsys, ["add-dir", non_norm], state_path, config_path, log_path
        )
        assert rc != 0 and p["ok"] is False

    # Exact canonical real path succeeds!
    rc, p = _call_admin_as_root(
        monkeypatch,
        capsys,
        ["add-dir", str(zfs_sub)],
        state_path,
        config_path,
        log_path,
        pkexec_uid="1042",
    )
    assert rc == 0 and p["ok"] is True
    assert p["path"] == str(zfs_sub)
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

    # Duplicate path rejected!
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["add-dir", str(zfs_sub)], state_path, config_path, log_path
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

    # C.2: Trailing slash on OLD is NOT normalized and MUST be rejected!
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["remove-dir", "/home/spp/"], state_path, config_path, log_path
    )
    assert rc != 0 and p["ok"] is False

    # Removing one of two dirs by exact string succeeds and writes .bak.
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["remove-dir", "/home/spp"], state_path, config_path, log_path, pkexec_uid="1001"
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


def test_vault_dir_subcommands_dir_excludes_and_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_path = tmp_path / "zfs.json"
    fakezfs.init_state(str(state_path))
    config_path = tmp_path / "config.json"
    log_path = tmp_path / "logger.jsonl"

    # 1) Default /data/ prefix rejects relative, root, /data, /data/.., outside /data/, globs, non-existent.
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
        "/data/nonexistent_dir_xyz_999",
    ):
        rc, p = _call_admin_as_root(
            monkeypatch, capsys, ["vault-add-dir", bad_path], state_path, config_path, log_path
        )
        assert rc != 0 and p["ok"] is False, f"should reject {bad_path}"

    # 2) Isolated fake /data root for testing real existing dirs, symlinks, files, --exclude atomicity, dir_excludes!
    fake_data = tmp_path / "data"
    p_proj = fake_data / "projects"
    p_sub = p_proj / "sub"
    p_work = fake_data / "work"
    p_repo = p_work / "repo"
    p_extra = fake_data / "extra"
    p_star = fake_data / "dir_with_*_star"
    for d in (p_sub, p_repo, p_extra, p_star):
        d.mkdir(parents=True)
    reg_file = fake_data / "file.txt"
    reg_file.write_text("hi\n", encoding="utf-8")
    link_to_extra = fake_data / "link_extra"
    link_to_extra.symlink_to(p_extra)
    link_to_star = fake_data / "link_star"
    link_to_star.symlink_to(p_star)

    base_cfg = {
        "dirs": ["/data"],
        "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        "retired": {},
        "vault": {
            "root": str(fake_data),
            "dirs": [str(p_proj)],
            "exclude": ["node_modules/"],
            "dir_excludes": {},
            "keep_env": True,
            "respect_gitignore": True,
            "every_minutes": 20,
            "keep_all_days": 7,
            "keep_daily_days": 30,
        },
    }
    write_json(config_path, base_cfg)

    # Symlinks (including symlink pointing to glob-char target!), regular file, trailing slash, '..' all rejected!
    for bad_local in (
        str(link_to_extra),
        str(link_to_star),
        str(reg_file),
        f"{p_extra}/",
        f"{p_work}/../extra",
        str(p_sub),  # overlaps existing p_proj!
    ):
        rc, p = _call_admin_as_root(
            monkeypatch,
            capsys,
            ["vault-add-dir", bad_local],
            state_path,
            config_path,
            log_path,
        )
        assert rc != 0 and p["ok"] is False, f"should reject {bad_local}"
    assert read_json(config_path) == base_cfg

    # B.2: vault-add-dir DIR --exclude P ... atomicity: bad exclude rejects ENTIRE operation (dir NOT added!).
    rc, p = _call_admin_as_root(
        monkeypatch,
        capsys,
        ["vault-add-dir", str(p_repo), "--exclude", "/.pp/tmp/", "--exclude", "+ .env"],
        state_path,
        config_path,
        log_path,
    )
    assert rc != 0 and p["ok"] is False
    assert read_json(config_path) == base_cfg

    # Valid atomic vault-add-dir with multiple --exclude patterns (both anchored and unanchored)!
    rc, p = _call_admin_as_root(
        monkeypatch,
        capsys,
        ["vault-add-dir", str(p_repo), "--exclude", "/.pp/tmp/", "--exclude", "/data/", "--exclude", "*.tmp"],
        state_path,
        config_path,
        log_path,
    )
    assert rc == 0 and p["ok"] is True
    assert str(p_repo) in p["config"]["vault"]["dirs"]
    assert p["config"]["vault"]["dir_excludes"][str(p_repo)] == ["/.pp/tmp/", "/data/", "*.tmp"]

    # Parent of existing p_repo rejected due to overlap!
    rc, p = _call_admin_as_root(
        monkeypatch,
        capsys,
        ["vault-add-dir", str(p_work)],
        state_path,
        config_path,
        log_path,
    )
    assert rc != 0 and p["ok"] is False
    assert "overlap" in p["error"].lower()

    # B.2: vault-set-dir-excludes replaces, validates, and clears per-dir excludes!
    rc, p = _call_admin_as_root(
        monkeypatch,
        capsys,
        ["vault-set-dir-excludes", str(p_repo), "/cache/", "build/"],
        state_path,
        config_path,
        log_path,
    )
    assert rc == 0 and p["ok"] is True
    assert p["config"]["vault"]["dir_excludes"][str(p_repo)] == ["/cache/", "build/"]

    # Reject bad pattern or unknown dir or non-exact trailing slash on vault-set-dir-excludes!
    for bad_sde in (
        ["vault-set-dir-excludes", f"{p_repo}/", "/cache/"],
        ["vault-set-dir-excludes", str(p_extra), "/cache/"],
        ["vault-set-dir-excludes", str(p_repo), "- bad"],
        ["vault-set-dir-excludes", str(p_repo), "dup/", "dup/"],
    ):
        rc, p = _call_admin_as_root(
            monkeypatch, capsys, bad_sde, state_path, config_path, log_path
        )
        assert rc != 0 and p["ok"] is False

    # Clear per-dir excludes with empty pattern list.
    rc, p = _call_admin_as_root(
        monkeypatch,
        capsys,
        ["vault-set-dir-excludes", str(p_repo)],
        state_path,
        config_path,
        log_path,
    )
    assert rc == 0 and p["ok"] is True
    assert str(p_repo) not in p["config"]["vault"]["dir_excludes"]

    # Re-add exclude on p_repo, then vault-remove-dir removes BOTH dir and its dir_excludes!
    rc, _ = _call_admin_as_root(
        monkeypatch,
        capsys,
        ["vault-set-dir-excludes", str(p_repo), "/tmp/"],
        state_path,
        config_path,
        log_path,
    )
    assert rc == 0
    rc, p = _call_admin_as_root(
        monkeypatch,
        capsys,
        ["vault-remove-dir", str(p_repo)],
        state_path,
        config_path,
        log_path,
    )
    assert rc == 0 and p["ok"] is True
    assert str(p_repo) not in p["config"]["vault"]["dirs"]
    assert str(p_repo) not in p["config"]["vault"]["dir_excludes"]

    # Max 50 dirs enforced.
    cfg = read_json(config_path)
    cfg["vault"]["dirs"] = [str(fake_data / f"dir_{i}") for i in range(50)]
    write_json(config_path, cfg)
    d50 = fake_data / "dir_50"
    d50.mkdir()
    rc, p = _call_admin_as_root(
        monkeypatch,
        capsys,
        ["vault-add-dir", str(d50)],
        state_path,
        config_path,
        log_path,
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
        ("keep_daily_days", "3650", 3650),
        ("keep_all_days", "30", 30),
        ("keep_all_days", "7", 7),
        ("keep_daily_days", "7", 7),
        ("keep_daily_days", "30", 30),
        ("keep_env", "false", False),
        ("keep_env", "true", True),
        ("respect_gitignore", "false", False),
        ("respect_gitignore", "true", True),
    ]
    for key, raw, expected in valid_cases:
        rc, p = _call_admin_as_root(
            monkeypatch, capsys, ["vault-set", key, raw], state_path, config_path, log_path
        )
        assert rc == 0 and p["ok"] is True, f"vault-set {key} {raw} failed: {p}"
        assert p["config"]["vault"][key] is expected if isinstance(expected, bool) else p["config"]["vault"][key] == expected

    # Set keep_all_days=14 first so we can verify keep_daily_days < keep_all_days is rejected!
    rc_ka, _ = _call_admin_as_root(
        monkeypatch, capsys, ["vault-set", "keep_all_days", "14"], state_path, config_path, log_path
    )
    assert rc_ka == 0

    invalid_cases = [
        ("every_minutes", "9"),
        ("every_minutes", "1441"),
        ("every_minutes", "abc"),
        ("keep_all_days", "6"),
        ("keep_all_days", "3651"),
        ("keep_all_days", "60"),  # > current keep_daily_days (30)!
        ("keep_daily_days", "6"),
        ("keep_daily_days", "10"),  # < current keep_all_days (14)!
        ("keep_daily_days", "3651"),
        ("keep_last", "2"),  # REMOVED key!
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


def test_p1_6_repro_strict_exact_old_match_and_no_symlink_dotdot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Repro review-snap4 replace-dir / remove-dir: OLD must match byte-for-byte with ZERO normpath/realpath."""
    dir_b = tmp_path / "dir_b"
    dir_b.mkdir()
    dir_c = tmp_path / "dir_c"
    dir_c.mkdir()
    dir_a = tmp_path / "dir_a"
    dir_a.symlink_to(dir_b)
    link_c = tmp_path / "link_c"
    link_c.symlink_to(dir_b)

    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(state, "rpool/DS_A", mountpoint=str(tmp_path / "orig_a"), mounted="yes")
    fakezfs.add_dataset(state, "rpool/DS_B", mountpoint=str(dir_b), mounted="yes")
    fakezfs.add_dataset(state, "rpool/DS_C", mountpoint=str(dir_c), mounted="yes")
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

    # 1) Symlink + '..' OLD path (e.g., dir_a/../dir_b or link_c or dir_b/) MUST be rejected!
    for bad_old in (str(link_c), f"{dir_a}/../dir_b", f"{dir_b}/"):
        rc_r, p_r = _call_admin_as_root(
            monkeypatch, capsys, ["remove-dir", bad_old], state_path, config_path, log_path
        )
        assert rc_r != 0 and p_r["ok"] is False
        rc_rep, p_rep = _call_admin_as_root(
            monkeypatch, capsys, ["replace-dir", bad_old, str(dir_c)], state_path, config_path, log_path
        )
        assert rc_rep != 0 and p_rep["ok"] is False
    assert read_json(config_path)["dirs"] == [str(dir_a), str(dir_b)]

    # 2) Exact removal of dir_b removes dir_b (NOT dir_a) and retires rpool/DS_B!
    rc_b, p_b = _call_admin_as_root(
        monkeypatch, capsys, ["remove-dir", str(dir_b)], state_path, config_path, log_path
    )
    assert rc_b == 0 and p_b["ok"] is True
    assert p_b["path"] == str(dir_b)
    assert p_b["retired_dataset"] == "rpool/DS_B"
    assert p_b["config"]["dirs"] == [str(dir_a)]
    assert "rpool/DS_B" in p_b["config"]["retired"]
    assert "rpool/DS_A" not in p_b["config"]["retired"]


def test_seed_map_atomic_success_reject_and_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """C.1: seed-map records trusted dir_datasets atomically; rejects on any bad dir; requires --force to overwrite."""
    d1 = tmp_path / "d1"
    d2 = tmp_path / "d2"
    d_bad = tmp_path / "outside"
    d1.mkdir()
    d2.mkdir()
    d_bad.mkdir()
    d_link = tmp_path / "link_d2"
    d_link.symlink_to(d2)

    state_path = tmp_path / "zfs.json"
    st = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(st, "rpool/D1", mountpoint=str(d1), mounted="yes")
    fakezfs.add_dataset(st, "rpool/D2", mountpoint=str(d2), mounted="yes")
    fakezfs.save_state(str(state_path), st)

    config_path = tmp_path / "config.json"
    log_path = tmp_path / "logger.jsonl"

    # 1) If ANY dir is not on ZFS or is a symlink, seed-map rejects atomically with zero writes!
    for bad_dirs in ([str(d1), str(d_bad)], [str(d1), str(d_link)], [str(d1), f"{d2}/"]):
        cfg = {
            "dirs": bad_dirs,
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
            "retired": {},
        }
        write_json(config_path, cfg)
        rc, p = _call_admin_as_root(
            monkeypatch, capsys, ["seed-map"], state_path, config_path, log_path
        )
        assert rc != 0 and p["ok"] is False
        assert read_json(config_path) == cfg

    # 2) Valid dirs -> seed-map succeeds and writes exact dir_datasets!
    good_cfg = {
        "dirs": [str(d1), str(d2)],
        "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        "retired": {},
    }
    write_json(config_path, good_cfg)
    rc, p = _call_admin_as_root(
        monkeypatch, capsys, ["seed-map"], state_path, config_path, log_path
    )
    assert rc == 0 and p["ok"] is True
    assert p["action"] == "seed-map"
    assert p["dir_datasets"] == {str(d1): "rpool/D1", str(d2): "rpool/D2"}
    assert read_json(config_path)["dir_datasets"] == {str(d1): "rpool/D1", str(d2): "rpool/D2"}

    # 3) Running seed-map again without --force MUST be rejected!
    rc2, p2 = _call_admin_as_root(
        monkeypatch, capsys, ["seed-map"], state_path, config_path, log_path
    )
    assert rc2 != 0 and p2["ok"] is False
    assert "--force" in p2["error"]

    # 4) Running seed-map --force succeeds and updates mapping!
    st2 = fakezfs.load_state(str(state_path))
    st2["datasets"]["rpool/D2"]["mounted"] = "no"
    fakezfs.add_dataset(st2, "rpool/D2_NEW", mountpoint=str(d2), mounted="yes")
    fakezfs.save_state(str(state_path), st2)

    rc3, p3 = _call_admin_as_root(
        monkeypatch, capsys, ["seed-map", "--force"], state_path, config_path, log_path
    )
    assert rc3 == 0 and p3["ok"] is True
    assert p3["dir_datasets"][str(d2)] == "rpool/D2_NEW"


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


def test_vault_replace_dir_atomic_success_dir_excludes_migration_and_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_path = tmp_path / "zfs.json"
    fakezfs.init_state(str(state_path))
    config_path = tmp_path / "config.json"
    log_path = tmp_path / "logger.jsonl"

    fake_data = tmp_path / "data"
    p_proj = fake_data / "projects"
    p_proj_sub = p_proj / "sub"
    p_bak = fake_data / "backup"
    p_bak_sub = p_bak / "sub"
    p_code = fake_data / "code"
    p_repos = fake_data / "repos"
    p_star = fake_data / "bad*name"
    for d in (p_proj_sub, p_bak_sub, p_code, p_repos, p_star):
        d.mkdir(parents=True)
    link_to_code = fake_data / "link_code"
    link_to_code.symlink_to(p_code)
    link_to_star = fake_data / "link_star"
    link_to_star.symlink_to(p_star)

    initial = {
        "dirs": ["/data"],
        "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        "retired": {},
        "vault": {
            "root": str(fake_data),
            "dirs": [str(p_proj), str(p_bak)],
            "exclude": ["node_modules/"],
            "dir_excludes": {str(p_proj): ["/.pp/tmp/", "/data/"]},
            "keep_env": True,
            "respect_gitignore": True,
            "every_minutes": 20,
            "keep_all_days": 7,
            "keep_daily_days": 30,
        },
    }
    write_json(config_path, initial)

    # Rejections leave config untouched:
    # outside root, glob, symlink (incl. symlink to glob!), '..', trailing '/', overlaps other dir, missing OLD, same!
    bad_pairs = [
        (str(p_proj), "/home/spp"),
        (str(p_proj), str(fake_data)),
        (str(p_proj), str(p_star)),
        (str(p_proj), str(link_to_star)),
        (str(p_proj), str(link_to_code)),
        (str(p_proj), f"{p_code}/"),
        (str(p_proj), f"{p_proj}/../code"),
        (str(p_proj), str(fake_data / "does_not_exist")),
        (str(p_proj), str(p_bak)),
        (str(p_proj), str(p_bak_sub)),
        (str(p_proj), str(p_proj)),
        (f"{p_proj}/", str(p_code)),
        (str(fake_data / "not_present"), str(p_code)),
    ]
    for old_p, new_p in bad_pairs:
        rc, p = _call_admin_as_root(
            monkeypatch,
            capsys,
            ["vault-replace-dir", old_p, new_p],
            state_path,
            config_path,
            log_path,
        )
        assert rc != 0 and p["ok"] is False, f"vault-replace-dir {old_p} -> {new_p} should fail"
        assert read_json(config_path) == initial

    # Valid atomic replace preserves order, MIGRATES dir_excludes, writes .bak, and logs PKEXEC_UID!
    rc, p = _call_admin_as_root(
        monkeypatch,
        capsys,
        ["vault-replace-dir", str(p_proj), str(p_code)],
        state_path,
        config_path,
        log_path,
        pkexec_uid="1088",
    )
    assert rc == 0 and p["ok"] is True
    assert p["action"] == "vault-replace-dir"
    assert p["old_path"] == str(p_proj)
    assert p["new_path"] == str(p_code)
    assert p["config"]["vault"]["dirs"] == [str(p_code), str(p_bak)]
    assert str(p_proj) not in p["config"]["vault"]["dir_excludes"]
    assert p["config"]["vault"]["dir_excludes"][str(p_code)] == ["/.pp/tmp/", "/data/"]
    assert read_json(Path(f"{config_path}.bak")) == initial
    logs = read_logger_lines(log_path)
    assert any("PKEXEC_UID=1088" in " ".join(l) and "vault-replace-dir" in " ".join(l) for l in logs)

    # Works when len(vault.dirs) == 1 AND allows narrowing/widening relative to OLD itself!
    single_cfg = read_json(config_path)
    single_cfg["vault"]["dirs"] = [str(p_proj)]
    single_cfg["vault"]["dir_excludes"] = {str(p_proj): ["/build/"]}
    write_json(config_path, single_cfg)
    rc2, p2 = _call_admin_as_root(
        monkeypatch,
        capsys,
        ["vault-replace-dir", str(p_proj), str(p_proj_sub)],
        state_path,
        config_path,
        log_path,
    )
    assert rc2 == 0 and p2["ok"] is True
    assert p2["config"]["vault"]["dirs"] == [str(p_proj_sub)]
    assert p2["config"]["vault"]["dir_excludes"] == {str(p_proj_sub): ["/build/"]}


def test_shared_vault_validator_parity_across_admin_agent_and_common() -> None:
    """C.3: admin, agent, and code_vault_common (used by sync & snap) MUST validate identically."""
    admin_mod = load_script_module(Path(ADMIN_BIN), "parity_admin")
    agent_mod = load_script_module(Path(AGENT_BIN), "parity_agent")
    common_mod = load_script_module(CODE_VAULT_COMMON_PATH, "parity_common")

    # The scripts carry no copy of their own: every validator they expose is code_vault_common's.
    for mod, names in (
        (admin_mod, ("validate_vault_config", "validate_vault_root", "validate_exclude_pattern")),
        (agent_mod, ("validate_vault_config", "validate_vault_report", "validate_source_name", "validate_request_nonce")),
    ):
        for name in names:
            assert getattr(mod, name).__module__ == "code_vault_common", (mod.__name__, name)

    base = {
        "dirs": ["/data/projects"],
        "exclude": ["node_modules/"],
        "dir_excludes": {"/data/projects": ["/.pp/tmp/", "/data/"]},
        "keep_env": True,
        "respect_gitignore": True,
        "every_minutes": 20,
        "keep_all_days": 7,
        "keep_daily_days": 30,
    }
    cases = [
        (base, True, None),
        ({**base, "root": "/data"}, True, "/data"),
        ({**base, "root": "/home/alice", "dirs": ["/home/alice/code"], "dir_excludes": {}}, True, "/home/alice"),
        ({**base, "root": "/home/alice", "dirs": ["/home/alice/code"], "dir_excludes": {}}, False, "/data"),
        ({**base, "root": "/", "dirs": ["/data/projects"]}, False, None),
        ({**base, "root": "/home/alice/", "dirs": ["/home/alice/code"], "dir_excludes": {}}, False, None),
        ({**base, "root": "/home/alice", "dirs": ["/home/alice"], "dir_excludes": {}}, False, "/home/alice"),
        ({**base, "keep_all_days": 14, "keep_daily_days": 14}, True, None),
        ({**base, "keep_all_days": 6}, False, None),
        ({**base, "keep_all_days": 30, "keep_daily_days": 14}, False, None),
        ({**base, "keep_last": 2}, False, None),
        ({**base, "dirs": ["/data/projects/"]}, False, None),
        ({**base, "dirs": ["/data/a/../b"]}, False, None),
        ({**base, "dirs": ["/data/a", "/data/a/sub"]}, False, None),
        ({**base, "dirs": ["/home/spp"]}, False, None),
        ({**base, "source_name": "desktop"}, True, None),
        ({**base, "source_name": "work-laptop-01"}, True, None),
        ({**base, "source_name": "Desktop"}, False, None),
        ({**base, "source_name": "../evil"}, False, None),
        ({**base, "dir_excludes": {"/data/other": ["foo/"]}}, False, None),
        ({**base, "dir_excludes": {"/data/projects": ["+ .env"]}}, False, None),
    ]
    for candidate, expect_ok, exp_root in cases:
        res_admin, err_admin = admin_mod.validate_vault_config(candidate, expected_root=exp_root)
        res_agent, err_agent = agent_mod.validate_vault_config(candidate, expected_root=exp_root)
        res_common, err_common = common_mod.validate_vault_config(candidate, expected_root=exp_root)
        assert (err_admin is None) is expect_ok, (candidate, err_admin)
        assert (err_agent is None) is expect_ok, (candidate, err_agent)
        assert (err_common is None) is expect_ok, (candidate, err_common)
        assert res_admin == res_agent == res_common


def test_vault_check_dir_unprivileged_and_overlaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Unprivileged read-only `vault-check-dir` works WITHOUT root and reports exact overlaps."""
    cfg_path = tmp_path / "config.json"

    # 1) Real non-root subprocess check (does NOT require root/pkexec!).
    if os.geteuid() != 0:
        write_json(
            cfg_path,
            {
                "dirs": ["/data"],
                "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
                "vault": {
                    "dirs": ["/data/projects"],
                    "exclude": [],
                    "dir_excludes": {},
                    "keep_env": True,
                    "respect_gitignore": True,
                    "every_minutes": 20,
                    "keep_all_days": 7,
                    "keep_daily_days": 30,
                },
            },
        )
        proc = subprocess.run(
            [ADMIN_BIN, "vault-check-dir", "/home/spp"],
            env=base_env({"ZFS_AUTOSNAP_CONFIG": str(cfg_path)}),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        assert proc.returncode == 1
        out = json.loads(proc.stdout)
        assert out["ok"] is False and "root" not in (out["error"] or "").lower()
        assert out["overlaps"] == []

    # 2) Isolated fake /data root as non-root user: valid dir, overlaps (equal/child/parent), symlink, '..'.
    fake_data = tmp_path / "data"
    p_proj = fake_data / "projects"
    p_sub = p_proj / "app"
    p_work = fake_data / "work"
    p_repo = p_work / "repo"
    p_fresh = fake_data / "fresh"
    for d in (p_sub, p_repo, p_fresh):
        d.mkdir(parents=True)
    p_link = fake_data / "link_fresh"
    p_link.symlink_to(p_fresh)

    write_json(
        cfg_path,
        {
            "dirs": ["/data"],
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
            "vault": {
                "root": str(fake_data),
                "dirs": [str(p_proj), str(p_repo)],
                "exclude": [],
                "dir_excludes": {},
                "keep_env": True,
                "respect_gitignore": True,
                "every_minutes": 20,
                "keep_all_days": 7,
                "keep_daily_days": 30,
            },
        },
    )

    def run_check(target: str) -> tuple[int, dict]:
        mod = load_script_module(Path(ADMIN_BIN), "admin_check_dir_mod")
        monkeypatch.setattr(os, "geteuid", lambda: 1000)  # explicitly non-root!
        monkeypatch.setenv("ZFS_AUTOSNAP_CONFIG", str(cfg_path))
        rc = mod.main(["vault-check-dir", target])
        return rc, json.loads(capsys.readouterr().out)

    # Fresh valid dir -> ok=True, error=None, overlaps=[]
    rc, res = run_check(str(p_fresh))
    assert rc == 0 and res == {"ok": True, "error": None, "overlaps": []}

    # Equal, child of existing, and parent of existing -> ok=False with exact overlaps!
    rc_eq, res_eq = run_check(str(p_proj))
    assert rc_eq == 1 and res_eq["ok"] is False and res_eq["overlaps"] == [str(p_proj)]

    rc_ch, res_ch = run_check(str(p_sub))
    assert rc_ch == 1 and res_ch["ok"] is False and res_ch["overlaps"] == [str(p_proj)]

    rc_pa, res_pa = run_check(str(p_work))
    assert rc_pa == 1 and res_pa["ok"] is False and res_pa["overlaps"] == [str(p_repo)]

    # Symlink & '..' rejected with empty overlaps!
    for bad in (str(p_link), f"{p_fresh}/", f"{p_work}/../fresh"):
        rc_b, res_b = run_check(bad)
        assert rc_b == 1 and res_b["ok"] is False and res_b["overlaps"] == []


def test_vault_preview_unprivileged_real_rsync_rules_parent_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Unprivileged `vault-preview` with REAL rsync: anchored/global/.gitignore rules, parent dir, and timeout->null."""
    fake_data = tmp_path / "data"
    proj_root = fake_data / "projects"
    myrepo = proj_root / "myrepo"
    (proj_root / "data").mkdir(parents=True)
    (proj_root / "other_big").mkdir(parents=True)
    (myrepo / ".pp" / "tmp").mkdir(parents=True)
    (myrepo / "node_modules" / "pkg").mkdir(parents=True)
    (myrepo / "data").mkdir(parents=True)
    (myrepo / "dist").mkdir(parents=True)
    (myrepo / "src").mkdir(parents=True)

    # Parent root files & .gitignore
    (proj_root / ".gitignore").write_text("dist/\n*.log\n", encoding="utf-8")
    (proj_root / "data" / "big.bin").write_bytes(b"X" * 1000)
    (proj_root / "other_big" / "unrelated.bin").write_bytes(b"Z" * 50000)

    # myrepo files (exact known byte sizes!)
    (myrepo / "app.py").write_bytes(b"A" * 100)
    (myrepo / "src" / "main.py").write_bytes(b"B" * 250)
    (myrepo / "data" / "fixture.json").write_bytes(b"C" * 50)
    (myrepo / "debug.log").write_bytes(b"L" * 400)            # ignored by parent .gitignore
    (myrepo / "dist" / "out.js").write_bytes(b"D" * 300)      # ignored by parent .gitignore
    (myrepo / ".pp" / "tmp" / "t.txt").write_bytes(b"T" * 70) # excluded by global .pp/tmp/
    (myrepo / "node_modules" / "pkg" / "a.js").write_bytes(b"N" * 800)  # excluded by global node_modules/

    # Brand-new dir outside configured vault dirs to test direct preview with candidate --exclude
    brand_new = fake_data / "newproj"
    (brand_new / "data").mkdir(parents=True)
    (brand_new / ".pp" / "tmp").mkdir(parents=True)
    (brand_new / "ignored").mkdir(parents=True)
    (brand_new / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    (brand_new / "keep.py").write_bytes(b"K" * 40)
    (brand_new / "data" / "x.bin").write_bytes(b"X" * 500)
    (brand_new / ".pp" / "tmp" / "y.txt").write_bytes(b"Y" * 60)
    (brand_new / "ignored" / "z.txt").write_bytes(b"Z" * 90)

    cfg_path = tmp_path / "config.json"
    write_json(
        cfg_path,
        {
            "dirs": ["/data"],
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
            "vault": {
                "root": str(fake_data),
                "dirs": [str(proj_root)],
                "exclude": [".pp/tmp/", "node_modules/"],
                "dir_excludes": {str(proj_root): ["/data/"]},
                "keep_env": True,
                "respect_gitignore": True,
                "every_minutes": 20,
                "keep_all_days": 7,
                "keep_daily_days": 30,
            },
        },
    )

    def run_preview(argv: list[str], *, force_total_timeout: bool = False) -> tuple[int, dict]:
        mod = load_script_module(Path(ADMIN_BIN), "admin_preview_mod")
        monkeypatch.setattr(os, "geteuid", lambda: 1000)  # explicitly non-root!
        monkeypatch.setenv("ZFS_AUTOSNAP_CONFIG", str(cfg_path))
        if force_total_timeout:
            # First call sets start_ts=0.0 (deadline=8.0); subsequent calls return 100.0 so total_bytes times out!
            calls = [0]

            def fake_mono() -> float:
                calls[0] += 1
                return 0.0 if calls[0] == 1 else 100.0

            monkeypatch.setattr(mod, "_monotonic_now", fake_mono)
        rc = mod.main(["vault-preview", *argv])
        return rc, json.loads(capsys.readouterr().out)

    # 1) Preview brand-new dir with candidate anchored `--exclude /data/` (parent is None).
    rc1, p1 = run_preview([str(brand_new), "--depth", "2", "--timeout", "8", "--exclude", "/data/"])
    assert rc1 == 0 and p1["ok"] is True
    assert p1["complete"] is True and p1["incomplete_reason"] is None
    assert p1["parent"] is None
    assert p1["name"] == "newproj"
    assert p1["excluded_by"] is None
    # Included files: keep.py (40) + .gitignore (9) = 49
    assert p1["included_bytes"] == 49
    assert p1["total_bytes"] == 49 + 500 + 60 + 90
    c1 = {ch["name"]: ch for ch in p1["children"]}
    assert c1["data"]["excluded_by"] == "本目录 /data/"
    assert c1["data"]["included_bytes"] == 0 and c1["data"]["total_bytes"] == 500
    assert c1["ignored"]["excluded_by"] == ".gitignore"
    assert c1["ignored"]["included_bytes"] == 0 and c1["ignored"]["total_bytes"] == 90
    assert c1[".pp"]["excluded_by"] is None
    pp_sub = {ch["name"]: ch for ch in c1[".pp"]["children"]}
    assert pp_sub["tmp"]["excluded_by"] == "全局 .pp/tmp/"
    assert pp_sub["tmp"]["total_bytes"] == 60

    # 2) Preview dir ALREADY inside configured parent (`/data/projects/myrepo`):
    #    - returns `parent == /data/projects`;
    #    - parent's anchored `/data/` does NOT exclude `myrepo/data/`;
    #    - parent's `.gitignore` excludes `myrepo/dist/` and `myrepo/debug.log`;
    #    - global rules exclude `node_modules/` and `.pp/tmp/`.
    rc2, p2 = run_preview([str(myrepo), "--depth", "2"])
    assert rc2 == 0 and p2["ok"] is True
    assert p2["parent"] == str(proj_root)
    assert p2["excluded_by"] is None
    # Included files: app.py (100) + src/main.py (250) + data/fixture.json (50) = 400
    assert p2["included_bytes"] == 400
    assert p2["total_bytes"] == 400 + 400 + 300 + 70 + 800
    c2 = {ch["name"]: ch for ch in p2["children"]}
    assert c2["data"]["excluded_by"] is None and c2["data"]["included_bytes"] == 50
    assert c2["dist"]["excluded_by"] == ".gitignore" and c2["dist"]["included_bytes"] == 0
    assert c2["node_modules"]["excluded_by"] == "全局 node_modules/" and c2["node_modules"]["total_bytes"] == 800
    c2_pp = {ch["name"]: ch for ch in c2[".pp"]["children"]}
    assert c2_pp["tmp"]["excluded_by"] == "全局 .pp/tmp/"

    # 3) Preview dir directly excluded by parent's anchored `/data/` rule (`/data/projects/data`):
    rc3, p3 = run_preview([str(proj_root / "data"), "--depth", "2"])
    assert rc3 == 0 and p3["ok"] is True
    assert p3["parent"] == str(proj_root)
    assert p3["excluded_by"] == "本目录 /data/"
    assert p3["included_bytes"] == 0
    assert p3["total_bytes"] == 1000

    # 4) Timeout during total_bytes calculation returns ok=True, valid included_bytes & excluded_by, total_bytes=None!
    rc4, p4 = run_preview([str(myrepo), "--depth", "2", "--timeout", "8"], force_total_timeout=True)
    assert rc4 == 0 and p4["ok"] is True
    assert p4["included_bytes"] == 400
    assert p4["total_bytes"] is None
    c4 = {ch["name"]: ch for ch in p4["children"]}
    assert c4["node_modules"]["excluded_by"] == "全局 node_modules/"
    assert c4["node_modules"]["total_bytes"] is None


def test_vault_custom_root_non_data_for_other_hosts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Other Linux hosts configure vault.root (e.g. /home/alice); admin honors it across add/replace/check/preview."""
    home_alice = tmp_path / "home" / "alice"
    alice_code = home_alice / "code"
    alice_docs = home_alice / "docs"
    bob_code = tmp_path / "home" / "bob" / "code"
    for d in (alice_code, alice_docs, bob_code):
        d.mkdir(parents=True)
    (alice_code / "main.py").write_bytes(b"X" * 123)

    state_path = tmp_path / "zfs.json"
    fakezfs.init_state(str(state_path))
    config_path = tmp_path / "config.json"
    log_path = tmp_path / "logger.jsonl"

    write_json(
        config_path,
        {
            "dirs": [str(home_alice)],
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
            "retired": {},
            "vault": {
                "root": str(home_alice),
                "dirs": [str(alice_code)],
                "exclude": ["node_modules/"],
                "dir_excludes": {},
                "keep_env": True,
                "respect_gitignore": True,
                "every_minutes": 20,
                "keep_all_days": 7,
                "keep_daily_days": 30,
            },
        },
    )

    # Unprivileged check & preview work directly as real subprocess with custom vault.root!
    if os.geteuid() != 0:
        p_ok = subprocess.run(
            [ADMIN_BIN, "vault-check-dir", str(alice_docs)],
            env=base_env({"ZFS_AUTOSNAP_CONFIG": str(config_path)}),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        assert p_ok.returncode == 0 and json.loads(p_ok.stdout)["ok"] is True

        # Outside vault.root (bob_code or home_alice itself) rejected!
        for outside in (str(bob_code), str(home_alice)):
            p_bad = subprocess.run(
                [ADMIN_BIN, "vault-check-dir", outside],
                env=base_env({"ZFS_AUTOSNAP_CONFIG": str(config_path)}),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )
            assert p_bad.returncode == 1 and json.loads(p_bad.stdout)["ok"] is False

        p_prev = subprocess.run(
            [ADMIN_BIN, "vault-preview", str(alice_code), "--depth", "1"],
            env=base_env({"ZFS_AUTOSNAP_CONFIG": str(config_path)}),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        assert p_prev.returncode == 0
        out_prev = json.loads(p_prev.stdout)
        assert out_prev["ok"] is True and out_prev["parent"] == str(alice_code) and out_prev["included_bytes"] == 123

    # Privileged vault-add-dir honors vault.root (allows alice_docs, rejects bob_code).
    rc_add, res_add = _call_admin_as_root(
        monkeypatch, capsys, ["vault-add-dir", str(alice_docs)], state_path, config_path, log_path
    )
    assert rc_add == 0 and res_add["ok"] is True
    assert res_add["config"]["vault"]["root"] == str(home_alice)
    assert str(alice_docs) in res_add["config"]["vault"]["dirs"]

    rc_out, res_out = _call_admin_as_root(
        monkeypatch, capsys, ["vault-add-dir", str(bob_code)], state_path, config_path, log_path
    )
    assert rc_out != 0 and res_out["ok"] is False


def test_b9_repro_seed_map_and_add_dir_reject_unmounted_child_and_non_zfs_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B9 repro: seed-map and add-dir MUST reject unmounted child datasets (shadowed or beneath) and non-ZFS mounts."""
    data_dir = tmp_path / "data"
    sub_dir = data_dir / "projects"
    sub_inner = sub_dir / "app"
    other_dir = tmp_path / "other"
    sub_inner.mkdir(parents=True)
    other_dir.mkdir(parents=True)

    state_path = tmp_path / "zfs.json"
    config_path = tmp_path / "config.json"
    log_path = tmp_path / "logger.jsonl"

    # Case 1: Target dir /data/projects (and /data/projects/app) has unmounted child dataset rpool/DATA/projects,
    # shadowed by mounted parent rpool/DATA at /data. Both seed-map and add-dir MUST refuse!
    st = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(st, "rpool/DATA", mountpoint=str(data_dir), mounted="yes")
    fakezfs.add_dataset(st, "rpool/DATA/projects", mountpoint=str(sub_dir), mounted="no", canmount="on")
    fakezfs.add_dataset(st, "rpool/OTHER", mountpoint=str(other_dir), mounted="yes")
    fakezfs.save_state(str(state_path), st)

    for target in (sub_dir, sub_inner):
        cfg = {
            "dirs": [str(target)],
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
            "retired": {},
        }
        write_json(config_path, cfg)
        rc_s, p_s = _call_admin_as_root(
            monkeypatch, capsys, ["seed-map"], state_path, config_path, log_path
        )
        assert rc_s != 0 and p_s["ok"] is False
        assert "未挂载" in p_s["error"] and "rpool/DATA/projects" in p_s["error"]
        assert read_json(config_path) == cfg

    # add-dir on shadowed sub_dir also refused!
    base_other = {
        "dirs": [str(other_dir)],
        "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        "retired": {},
        "dir_datasets": {str(other_dir): "rpool/OTHER"},
    }
    write_json(config_path, base_other)
    rc_a, p_a = _call_admin_as_root(
        monkeypatch, capsys, ["add-dir", str(sub_dir)], state_path, config_path, log_path
    )
    assert rc_a != 0 and p_a["ok"] is False
    assert "未挂载" in p_a["error"]
    assert read_json(config_path) == base_other

    # Case 2: Target dir is parent /data while child dataset rpool/DATA/projects beneath it is unmounted -> seed-map refuses!
    cfg_parent = {
        "dirs": [str(data_dir)],
        "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        "retired": {},
    }
    write_json(config_path, cfg_parent)
    rc_p, p_p = _call_admin_as_root(
        monkeypatch, capsys, ["seed-map"], state_path, config_path, log_path
    )
    assert rc_p != 0 and p_p["ok"] is False
    assert "未挂载" in p_p["error"] and "rpool/DATA/projects" in p_p["error"]
    assert read_json(config_path) == cfg_parent

    # Once child dataset is mounted, seed-map succeeds!
    st2 = fakezfs.load_state(str(state_path))
    st2["datasets"]["rpool/DATA/projects"]["mounted"] = "yes"
    fakezfs.save_state(str(state_path), st2)
    rc_ok, p_ok = _call_admin_as_root(
        monkeypatch, capsys, ["seed-map"], state_path, config_path, log_path
    )
    assert rc_ok == 0 and p_ok["ok"] is True
    assert p_ok["dir_datasets"] == {str(data_dir): "rpool/DATA"}

    # Case 3: Non-ZFS filesystem mounted over target dir (findmnt reports ext4) -> refused!
    ext4_findmnt = tmp_path / "fakefindmnt_ext4.sh"
    ext4_findmnt.write_text("#!/bin/sh\necho '/dev/nvme0n1p3 ext4'\n", encoding="utf-8")
    ext4_findmnt.chmod(0o755)
    cfg_ext4 = {
        "dirs": [str(sub_dir)],
        "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        "retired": {},
    }
    write_json(config_path, cfg_ext4)
    rc_e, p_e = _call_admin_as_root(
        monkeypatch,
        capsys,
        ["seed-map"],
        state_path,
        config_path,
        log_path,
        findmnt_bin=str(ext4_findmnt),
    )
    assert rc_e != 0 and p_e["ok"] is False
    assert "ext4" in p_e["error"]


def test_b9_repro_vault_preview_marks_incomplete_on_rsync_23_and_24(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B9 repro: vault-preview MUST return complete=False + incomplete_reason when rsync returns 23 or 24."""
    fake_data = tmp_path / "data"
    proj = fake_data / "proj"
    locked = proj / "secret_dir"
    locked.mkdir(parents=True)
    (proj / "ok.py").write_bytes(b"A" * 50)
    (locked / "hidden.txt").write_bytes(b"B" * 30)

    cfg_path = tmp_path / "config.json"
    write_json(
        cfg_path,
        {
            "dirs": ["/data"],
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
            "vault": {
                "root": str(fake_data),
                "dirs": [str(proj)],
                "exclude": [],
                "dir_excludes": {},
                "keep_env": True,
                "respect_gitignore": True,
                "every_minutes": 20,
                "keep_all_days": 7,
                "keep_daily_days": 30,
            },
        },
    )

    # Case 1: Real rsync rc=23 via chmod 0o000 unreadable subdir (non-root user).
    if os.geteuid() != 0:
        locked.chmod(0o000)
        try:
            proc = subprocess.run(
                [ADMIN_BIN, "vault-preview", str(proj), "--depth", "2"],
                env=base_env({"ZFS_AUTOSNAP_CONFIG": str(cfg_path)}),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )
        finally:
            locked.chmod(0o755)
        assert proc.returncode == 0
        out23 = json.loads(proc.stdout)
        assert out23["ok"] is True
        assert out23["complete"] is False
        assert out23["incomplete_reason"] and "23" in out23["incomplete_reason"]

    # Case 2: Simulated rsync returning rc=24 (vanished source files) -> complete=False with code 24 reason!
    fake_rsync24 = tmp_path / "rsync24.sh"
    fake_rsync24.write_text(
        "#!/bin/sh\n/usr/bin/rsync \"$@\"\nexit 24\n",
        encoding="utf-8",
    )
    fake_rsync24.chmod(0o755)
    mod = load_script_module(Path(ADMIN_BIN), "admin_preview_rc24_mod")
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setenv("ZFS_AUTOSNAP_CONFIG", str(cfg_path))
    monkeypatch.setenv("RSYNC_BIN", str(fake_rsync24))
    rc24 = mod.main(["vault-preview", str(proj), "--depth", "2"])
    out24 = json.loads(capsys.readouterr().out)
    assert rc24 == 0
    assert out24["ok"] is True
    assert out24["complete"] is False
    assert out24["incomplete_reason"] and "24" in out24["incomplete_reason"]


def test_r12_admin_oversized_config_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Round 12: zfs-autosnap-admin MUST fail closed when config.json exceeds 256KB."""
    state_path = tmp_path / "zfs.json"
    st = fakezfs.init_state(str(state_path))
    fakezfs.save_state(str(state_path), st)
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text('{"dirs":[]}' + (" " * (256 * 1024 + 32)), encoding="utf-8")
    log_path = tmp_path / "log.jsonl"
    rc, payload = _call_admin_as_root(
        monkeypatch, capsys, ["show"], state_path, cfg_path, log_path
    )
    assert rc != 0
    assert payload["ok"] is False
    assert "exceeds" in payload["error"].lower()


def test_r13_config_write_size_boundary_and_constant_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Round 13 blocker (review-snap10 #2):
    - Constant parity: zfs-autosnap, zfs-autosnap-admin, zfs-vault-agent share MAX_CONFIG_BYTES (256KiB),
      and admin/agent/common share 64KiB vault export limit and 256KiB report limit.
    - Exact boundary (262,144 bytes): set-keep succeeds and all readers (admin/autosnap/agent) read it.
    - +1 byte overflow (262,145 bytes, exact reviewer repro 96 -> 100): MUST fail, leaving config.json AND .bak untouched!
    - Multi-byte UTF-8 boundary (char count < 262,144, UTF-8 bytes == 262,145): MUST fail!
    - Vault export 64KiB boundary: exact 65,536 bytes (with worst-case 64B nonce) succeeds & agent serves it;
      65,537 bytes fails without modifying config.json or .bak!
    """
    autosnap_mod = load_script_module(SYSTEM_DIR / "zfs-autosnap", "autosnap_r13_const_mod")
    admin_mod = load_script_module(Path(ADMIN_BIN), "admin_r13_const_mod")
    agent_mod = load_script_module(Path(AGENT_BIN), "agent_r13_const_mod")
    cvc_mod = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_r13_const_mod")

    assert autosnap_mod.MAX_CONFIG_BYTES == 256 * 1024
    assert admin_mod.MAX_CONFIG_BYTES == autosnap_mod.MAX_CONFIG_BYTES
    assert agent_mod.MAX_CONFIG_BYTES == autosnap_mod.MAX_CONFIG_BYTES
    assert admin_mod.MAX_VAULT_CONFIG_OUT_BYTES == agent_mod.MAX_CONFIG_OUT_BYTES
    assert admin_mod.MAX_VAULT_CONFIG_OUT_BYTES == cvc_mod.MAX_REMOTE_CONFIG_BYTES
    assert agent_mod.MAX_REPORT_BYTES == cvc_mod.MAX_REPORT_BYTES

    fake_data = tmp_path / "data"
    proj1 = fake_data / "p1"
    proj2 = fake_data / "p2"
    proj1.mkdir(parents=True)
    proj2.mkdir(parents=True)

    state_path = tmp_path / "zfs.json"
    st = fakezfs.init_state(str(state_path))
    fakezfs.add_dataset(st, "rpool/DATA", mountpoint=str(fake_data), mounted="yes")
    fakezfs.save_state(str(state_path), st)

    def dump_utf8(obj: dict) -> bytes:
        return (json.dumps(obj, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")

    # 1) Build exact 262,144-byte valid config with keep.frequent = 96.
    cfg: dict = {
        "dirs": [str(fake_data)],
        "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        "retired": {},
        "dir_datasets": {str(fake_data): "rpool/DATA"},
        "vault": {
            "source_name": "desktop",
            "root": str(fake_data),
            "dirs": [str(proj1)],
            "exclude": [".pp/tmp/"],
            "dir_excludes": {},
            "keep_env": True,
            "respect_gitignore": True,
            "every_minutes": 20,
            "keep_all_days": 7,
            "keep_daily_days": 30,
        },
    }
    idx = 0
    while 262144 - len(dump_utf8(cfg)) > 160:
        cfg["retired"][f"rpool/ret_{idx:05d}"] = "2026-01-01T00:00:00+00:00"
        idx += 1
    probe_key_prefix = "rpool/pad_"
    cfg["retired"][probe_key_prefix] = "2026-01-01T00:00:00+00:00"
    rem = 262144 - len(dump_utf8(cfg))
    assert rem >= 0
    del cfg["retired"][probe_key_prefix]
    cfg["retired"][probe_key_prefix + ("a" * rem)] = "2026-01-01T00:00:00+00:00"
    exact_bytes = dump_utf8(cfg)
    assert len(exact_bytes) == 262144

    cfg_path = tmp_path / "config.json"
    bak_path = tmp_path / "config.json.bak"
    sentinel_bak = b"PREEXISTING_BAK_SENTINEL\n"
    cfg_path.write_bytes(exact_bytes)
    bak_path.write_bytes(sentinel_bak)
    log_path = tmp_path / "audit.jsonl"

    # 1a) Reviewer exact repro: set-keep frequent 100 -> 262,145 bytes -> MUST fail, NO write to config or .bak!
    rc_over, payload_over = _call_admin_as_root(
        monkeypatch, capsys, ["set-keep", "frequent", "100"], state_path, cfg_path, log_path
    )
    assert rc_over != 0
    assert payload_over["ok"] is False
    assert "262144" in payload_over["error"] or "exceeds" in payload_over["error"].lower()
    assert cfg_path.read_bytes() == exact_bytes, "config.json MUST remain untouched on size overflow"
    assert bak_path.read_bytes() == sentinel_bak, "config.json.bak MUST remain untouched on size overflow"
    assert read_logger_lines(log_path) == []

    # 1b) Exact boundary (262,144 bytes): set-keep frequent 95 -> MUST succeed & all readers still accept it!
    rc_ok, payload_ok = _call_admin_as_root(
        monkeypatch, capsys, ["set-keep", "frequent", "95"], state_path, cfg_path, log_path
    )
    assert rc_ok == 0 and payload_ok["ok"] is True
    saved_bytes = cfg_path.read_bytes()
    assert len(saved_bytes) == 262144
    assert read_json(cfg_path)["keep"]["frequent"] == 95
    assert bak_path.read_bytes() == exact_bytes

    rc_show, show_payload = _call_admin_as_root(
        monkeypatch, capsys, ["show"], state_path, cfg_path, log_path
    )
    assert rc_show == 0 and show_payload["ok"] is True
    parsed_as, err_as = autosnap_mod.load_config(str(cfg_path), "frequent")
    assert err_as is None and parsed_as is not None and parsed_as["keep"]["frequent"] == 95
    vault_ag, err_ag = agent_mod._read_local_config_vault(str(cfg_path))
    assert err_ag is None and vault_ag is not None

    # 2) Multi-byte UTF-8 check: char count < 262,144, UTF-8 byte length == 262,145 -> MUST fail!
    utf8_cfg = read_json(cfg_path)
    last_pad_key = next(k for k in utf8_cfg["retired"] if k.startswith(probe_key_prefix))
    del utf8_cfg["retired"][last_pad_key]
    utf8_cfg["retired"]["rpool/中文_"] = "2026-01-01T00:00:00+00:00"
    rem_u = 262144 - len(dump_utf8(utf8_cfg))
    assert rem_u >= 12
    del utf8_cfg["retired"]["rpool/中文_"]
    # Replace ASCII padding with Chinese chars (3 bytes each) to land cleanly on 262,144 bytes, then 95 -> 100 hits 262,145!
    cn_count = rem_u // 3
    ascii_tail = rem_u - cn_count * 3
    utf8_cfg["retired"]["rpool/中文_" + ("汉" * cn_count) + ("x" * ascii_tail)] = "2026-01-01T00:00:00+00:00"
    utf8_text = json.dumps(utf8_cfg, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    assert len(utf8_text) < 262144 and len(utf8_text.encode("utf-8")) == 262144
    utf8_cfg_path = tmp_path / "utf8_config.json"
    utf8_bak_path = tmp_path / "utf8_config.json.bak"
    utf8_cfg_path.write_text(utf8_text, encoding="utf-8")
    utf8_bak_path.write_bytes(sentinel_bak)

    rc_u, pay_u = _call_admin_as_root(
        monkeypatch, capsys, ["set-keep", "frequent", "100"], state_path, utf8_cfg_path, log_path
    )
    assert rc_u != 0 and pay_u["ok"] is False
    assert utf8_cfg_path.read_text(encoding="utf-8") == utf8_text
    assert utf8_bak_path.read_bytes() == sentinel_bak

    # 3) Vault 64KiB export boundary: vault-add-exclude hitting exact 65,536B (with 64B nonce) succeeds & agent serves it;
    #    65,537B MUST fail without modifying config.json or .bak!
    v_cfg: dict = {
        "dirs": [str(fake_data)],
        "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        "retired": {},
        "dir_datasets": {str(fake_data): "rpool/DATA"},
        "vault": {
            "source_name": "desktop",
            "root": str(fake_data),
            "dirs": [str(proj1), str(proj2)],
            "exclude": [],
            "dir_excludes": {
                str(proj1): [f"p1_{i:03d}_" + ("a" * 170) for i in range(180)],
                str(proj2): [f"p2_{i:03d}_" + ("b" * 170) for i in range(160)],
            },
            "keep_env": True,
            "respect_gitignore": True,
            "every_minutes": 20,
            "keep_all_days": 7,
            "keep_daily_days": 30,
        },
    }

    def vault_out_len(v_obj: dict) -> int:
        probe = dict(v_obj)
        probe["request_nonce"] = "a" * 64
        return len(dump_utf8(probe))

    i_ex = 0
    while 65536 - vault_out_len(v_cfg["vault"]) > 240:
        v_cfg["vault"]["exclude"].append(f"g_{i_ex:03d}_" + ("c" * 170))
        i_ex += 1

    v_cfg_path = tmp_path / "vault_64k_config.json"
    v_bak_path = tmp_path / "vault_64k_config.json.bak"
    v_cfg_bytes = dump_utf8(v_cfg)
    v_cfg_path.write_bytes(v_cfg_bytes)
    v_bak_path.write_bytes(sentinel_bak)

    # Probe exact byte delta for adding one pattern to `exclude`!
    probe_v = json.loads(json.dumps(v_cfg["vault"]))
    probe_v["exclude"].append("ex_")
    delta_rem = 65536 - vault_out_len(probe_v)
    assert 0 <= delta_rem <= 190
    exact_pat = "ex_" + ("z" * delta_rem)
    over_pat = "ex_" + ("z" * (delta_rem + 1))

    # 3a) +1 byte over 64KiB -> MUST fail, config and .bak untouched!
    rc_vo, pay_vo = _call_admin_as_root(
        monkeypatch, capsys, ["vault-add-exclude", over_pat], state_path, v_cfg_path, log_path
    )
    assert rc_vo != 0 and pay_vo["ok"] is False
    assert "65536" in pay_vo["error"] or "exceeds" in pay_vo["error"].lower()
    assert v_cfg_path.read_bytes() == v_cfg_bytes
    assert v_bak_path.read_bytes() == sentinel_bak

    # 3b) Exact 65,536 bytes -> MUST succeed AND zfs-vault-agent config with 64-byte nonce MUST succeed!
    rc_ve, pay_ve = _call_admin_as_root(
        monkeypatch, capsys, ["vault-add-exclude", exact_pat], state_path, v_cfg_path, log_path
    )
    assert rc_ve == 0 and pay_ve["ok"] is True
    req_file = tmp_path / "request"
    req_file.write_text("n" * 64, encoding="utf-8")
    ag_proc = subprocess.run(
        [AGENT_BIN],
        env={
            "PATH": "/usr/bin:/bin",
            "SSH_ORIGINAL_COMMAND": "config",
            "ZFS_AUTOSNAP_CONFIG": str(v_cfg_path),
            "ZFS_VAULT_REQUEST_FILE": str(req_file),
            "ZFS_VAULT_REPORT": str(tmp_path / "vault.json"),
            "LOGGER_BIN": FAKELOGGER_BIN,
            "FAKELOGGER_LOG": str(log_path),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    assert ag_proc.returncode == 0, ag_proc.stderr.decode("utf-8", errors="replace")
    assert len(ag_proc.stdout) == 65536
