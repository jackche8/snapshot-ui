"""Tests for system/zfs-vault-serve."""

from __future__ import annotations

import json
import stat
import subprocess
from pathlib import Path

import pytest

import fakezfs
from conftest import (
    SERVE_BIN,
    base_env,
    read_json,
    read_logger_lines,
    write_json,
)


def _setup_serve_env(tmp_path: Path) -> dict[str, Path]:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    old_dir = tmp_path / "old"
    old_dir.mkdir()
    secret_dir = tmp_path / "secret"
    secret_dir.mkdir()

    state_path = tmp_path / "zfs.json"
    state = fakezfs.init_state(str(state_path))
    perms = {"zfsbackup": ["send", "hold", "release"]}
    fakezfs.add_dataset(state, "rpool/DATA", mountpoint=str(data_dir), mounted="yes", allow=perms)
    fakezfs.add_dataset(state, "rpool/OLD", mountpoint=str(old_dir), mounted="yes", allow=perms)
    fakezfs.add_dataset(state, "rpool/SECRET", mountpoint=str(secret_dir), mounted="yes", allow=perms)

    fakezfs.add_snapshot(
        state,
        "rpool/DATA",
        "auto-hourly-20261212-0100",
        creation=1797100000,
        guid="1111111111111111111",
        holds={"autosnap": 1797100001, "vault": 1797100002},
    )
    fakezfs.add_snapshot(
        state,
        "rpool/DATA",
        "auto-hourly-20261212-0200",
        creation=1797103600,
        guid="2222222222222222222",
        holds={"autosnap": 1797103601},
    )
    fakezfs.add_snapshot(
        state,
        "rpool/DATA",
        "manual-private",
        creation=1797104000,
        guid="3333333333333333333",
    )
    fakezfs.add_snapshot(
        state,
        "rpool/OLD",
        "auto-hourly-20261210-0000",
        creation=1796900000,
        guid="4444444444444444444",
    )
    fakezfs.add_snapshot(
        state,
        "rpool/SECRET",
        "auto-hourly-20261212-0200",
        creation=1797103600,
        guid="5555555555555555555",
    )
    fakezfs.save_state(str(state_path), state)

    config_path = tmp_path / "config.json"
    write_json(
        config_path,
        {
            "dirs": [str(data_dir)],
            "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
        },
    )
    status_path = tmp_path / "status.json"
    write_json(status_path, {"datasets_known": ["rpool/DATA", "rpool/OLD"]})

    report_path = tmp_path / "vault" / "vault.json"
    log_path = tmp_path / "serve-logger.jsonl"

    return {
        "state": state_path,
        "config": config_path,
        "status": status_path,
        "report": report_path,
        "log": log_path,
    }


def _run_serve(
    paths: dict[str, Path],
    ssh_cmd: str | None,
    stdin_bytes: bytes = b"",
    user: str = "zfsbackup",
) -> subprocess.CompletedProcess[bytes]:
    extra = {
        "FAKEZFS_STATE": str(paths["state"]),
        "FAKEZFS_USER": user,
        "ZFS_AUTOSNAP_CONFIG": str(paths["config"]),
        "ZFS_AUTOSNAP_STATUS": str(paths["status"]),
        "ZFS_VAULT_REPORT": str(paths["report"]),
        "FAKELOGGER_LOG": str(paths["log"]),
    }
    if ssh_cmd is not None:
        extra["SSH_ORIGINAL_COMMAND"] = ssh_cmd
    return subprocess.run(
        [SERVE_BIN],
        input=stdin_bytes,
        env=base_env(extra),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )


def test_list_returns_allowed_union_and_auto_snapshots_only(tmp_path: Path) -> None:
    paths = _setup_serve_env(tmp_path)
    res = _run_serve(paths, "list")
    assert res.returncode == 0, res.stderr.decode()

    data = json.loads(res.stdout.decode())
    assert set(data["datasets"].keys()) == {"rpool/DATA", "rpool/OLD"}
    assert "rpool/SECRET" not in data["datasets"]

    data_snaps = data["datasets"]["rpool/DATA"]
    assert [s["name"] for s in data_snaps] == [
        "auto-hourly-20261212-0100",
        "auto-hourly-20261212-0200",
    ]
    assert data_snaps[0] == {
        "name": "auto-hourly-20261212-0100",
        "guid": "1111111111111111111",
        "creation": 1797100000,
        "vault_hold": True,
    }
    assert data_snaps[1]["vault_hold"] is False


def test_send_full_and_incremental_without_R_p_I(tmp_path: Path) -> None:
    paths = _setup_serve_env(tmp_path)

    # Full send
    res_full = _run_serve(paths, "send rpool/DATA auto-hourly-20261212-0100")
    assert res_full.returncode == 0, res_full.stderr.decode()
    stream_full = json.loads(res_full.stdout.decode())
    assert stream_full["incremental"] is False
    assert stream_full["name"] == "auto-hourly-20261212-0100"

    # Incremental send
    res_inc = _run_serve(
        paths, "send rpool/DATA auto-hourly-20261212-0200 auto-hourly-20261212-0100"
    )
    assert res_inc.returncode == 0, res_inc.stderr.decode()
    stream_inc = json.loads(res_inc.stdout.decode())
    assert stream_inc["incremental"] is True
    assert stream_inc["from_name"] == "auto-hourly-20261212-0100"
    assert stream_inc["name"] == "auto-hourly-20261212-0200"

    st = fakezfs.load_state(str(paths["state"]))
    send_cmds = [cmd for cmd in st["history"] if cmd[0] == "send"]
    assert send_cmds == [
        ["send", "rpool/DATA@auto-hourly-20261212-0100"],
        ["send", "-i", "@auto-hourly-20261212-0100", "rpool/DATA@auto-hourly-20261212-0200"],
    ]
    for cmd in send_cmds:
        assert "-R" not in cmd
        assert "-p" not in cmd
        assert "-I" not in cmd


def test_hold_and_release_only_touch_vault_tag(tmp_path: Path) -> None:
    paths = _setup_serve_env(tmp_path)

    # Hold snap 2 (currently only autosnap)
    res_h = _run_serve(paths, "hold rpool/DATA auto-hourly-20261212-0200")
    assert res_h.returncode == 0, res_h.stderr.decode()
    # Idempotent second hold
    res_h2 = _run_serve(paths, "hold rpool/DATA auto-hourly-20261212-0200")
    assert res_h2.returncode == 0

    st = fakezfs.load_state(str(paths["state"]))
    snaps = {s["name"]: s for s in st["datasets"]["rpool/DATA"]["snapshots"]}
    assert set(snaps["auto-hourly-20261212-0200"]["holds"].keys()) == {"autosnap", "vault"}

    # Release snap 1 (must remove ONLY vault, keep autosnap intact!)
    res_r = _run_serve(paths, "release rpool/DATA auto-hourly-20261212-0100")
    assert res_r.returncode == 0, res_r.stderr.decode()
    # Idempotent second release
    res_r2 = _run_serve(paths, "release rpool/DATA auto-hourly-20261212-0100")
    assert res_r2.returncode == 0

    st2 = fakezfs.load_state(str(paths["state"]))
    snaps2 = {s["name"]: s for s in st2["datasets"]["rpool/DATA"]["snapshots"]}
    assert set(snaps2["auto-hourly-20261212-0100"]["holds"].keys()) == {"autosnap"}


def test_report_writes_atomically_and_rejects_oversize_or_non_object(tmp_path: Path) -> None:
    paths = _setup_serve_env(tmp_path)

    good = {"ok": True, "pool_percent": 20, "datasets": {}}
    res = _run_serve(paths, "report", stdin_bytes=json.dumps(good).encode("utf-8"))
    assert res.returncode == 0, res.stderr.decode()
    assert read_json(paths["report"]) == good
    assert stat.S_IMODE(paths["report"].stat().st_mode) == 0o644

    # Oversize > 64KB rejected with exit code 2 and logger entry
    oversize = b'{"pad":"' + b"a" * (65 * 1024) + b'"}'
    res_big = _run_serve(paths, "report", stdin_bytes=oversize)
    assert res_big.returncode == 2
    assert read_json(paths["report"]) == good  # previous file intact

    # Invalid JSON rejected with exit code 2
    res_bad = _run_serve(paths, "report", stdin_bytes=b"{not json")
    assert res_bad.returncode == 2

    # Non-object JSON (array, string, number) rejected with exit code 2
    for payload in (b"[1, 2, 3]", b'"hello"', b"123", b"null"):
        res_non_obj = _run_serve(paths, "report", stdin_bytes=payload)
        assert res_non_obj.returncode == 2

    logs = read_logger_lines(paths["log"])
    assert len(logs) >= 6
    assert all("zfs-vault-serve" in line for line in logs)


@pytest.mark.parametrize(
    "bad_cmd",
    [
        None,
        "",
        "   ",
        "destroy rpool/DATA@auto-hourly-20261212-0100",
        "rollback rpool/DATA@auto-hourly-20261212-0100",
        "/bin/sh",
        "list --all",
        "list; id",
        "list && id",
        "list\nid",
        "send rpool/SECRET auto-hourly-20261212-0200",
        "hold rpool/SECRET auto-hourly-20261212-0200",
        "release rpool/SECRET auto-hourly-20261212-0200",
        "send rpool/DATA manual-private",
        "send rpool/DATA auto-yearly-20261212-0200",
        "send rpool/DATA auto-hourly-20261212-0200;rm",
        "send rpool/DATA auto-hourly-20261212-0200 manual-private",
        "send rpool/DATA auto-hourly-20261212-0200 auto-hourly-20261212-0200",
        "send rpool/DATA auto-hourly-\u0662\u0660\u0662\u0666\u0661\u0662\u0661\u0662-\u0660\u0662\u0660\u0660",
        "hold rpool/DATA auto-hourly-20261212-0200 autosnap",
        "release rpool/DATA auto-hourly-20261212-0200 autosnap",
        "send -R rpool/DATA auto-hourly-20261212-0200",
    ],
)
def test_rejects_disallowed_commands_datasets_and_names(
    tmp_path: Path, bad_cmd: str | None
) -> None:
    paths = _setup_serve_env(tmp_path)
    res = _run_serve(paths, bad_cmd)
    assert res.returncode == 2
    logs = read_logger_lines(paths["log"])
    assert len(logs) == 1
    assert "zfs-vault-serve" in logs[0]


def test_missing_delegation_fails_for_unprivileged_user(tmp_path: Path) -> None:
    paths = _setup_serve_env(tmp_path)
    # Remove delegation for zfsbackup on rpool/DATA.
    st = fakezfs.load_state(str(paths["state"]))
    st["datasets"]["rpool/DATA"]["allow"] = {}
    fakezfs.save_state(str(paths["state"]), st)

    for cmd in (
        "send rpool/DATA auto-hourly-20261212-0100",
        "hold rpool/DATA auto-hourly-20261212-0200",
        "release rpool/DATA auto-hourly-20261212-0100",
    ):
        res = _run_serve(paths, cmd, user="zfsbackup")
        assert res.returncode != 0
        assert b"permission denied" in res.stderr.lower()

