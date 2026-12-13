"""Backup guard: blocks commands that would destroy or weaken backups, allows everyday work."""

import json
import os
import pwd
import subprocess
import sys
from pathlib import Path

import pytest

HOME = pwd.getpwuid(os.getuid()).pw_dir.rstrip("/")

GUARD = Path(__file__).resolve().parents[1] / "guards" / "backup_guard.py"

BLOCK = [
    "sudo zfs destroy rpool/DATA@auto-hourly-20261212-2100",
    "zfs destroy -r rpool/DATA",
    "sudo -n zfs release autosnap rpool/DATA@x",
    'sudo bash -c "zfs destroy rpool/DATA@x"',
    "sudo ip netns exec ns1 zfs destroy rpool/DATA@x",
    "sudo nsenter -t 1 -m -- zfs destroy rpool/DATA@x",
    "zfs list -H -o name -t snap | xargs -n1 sudo zfs destroy",
    "for s in $(zfs list -t snap -H -o name); do sudo zfs destroy $s; done",
    "sudo systemd-run --wait zpool destroy rpool",
    "sudo zpool destroy rpool",
    "sudo zfs set readonly=off rpool/DATA",
    "sudo systemctl disable --now zfs-autosnap-frequent.timer",
    "sudo rm /usr/local/sbin/zfs-autosnap",
    "echo '{}' | sudo tee /etc/zfs-autosnap/config.json",
    "sudo rm -f /etc/claude-code/managed-settings.d/50-backup-guard.json",
    "rm ~/.codex/rules/backup-guard.rules",
    "docker run --rm -v /:/host alpine sh",
    "docker run --privileged ubuntu",
    "pkexec /usr/local/sbin/zfs-autosnap-admin remove-dir /data",
]
ALLOW = [
    "zfs list -t snapshot",
    "sudo zfs list -H -o name rpool/DATA",
    "sudo zfs snapshot rpool/DATA@manual",
    "cat /etc/zfs-autosnap/config.json",
    "systemctl status zfs-autosnap-frequent.timer",
    "journalctl -u zfs-autosnap@frequent",
    "sudo zpool create snapui-it-src /var/tmp/snapui-it/src.img",
    "sudo zpool destroy snapui-it-src",
    "sudo zfs destroy -r snapui-it-src/data@a",
    "rm -rf /tmp/build && make",
    "sudo ip netns exec ns1 ping -c1 1.1.1.1",
    "docker run --rm -v /data/projects/x:/src node:22 npm test",
    "docker run --rm --device /dev/kvm emu",
    'git commit -m "mention zfs destroy in message"',
    'echo "zfs destroy is blocked"',
    "sudo systemctl restart cc-relay",
    "vim ~/.claude/settings.json",
]


def run(payload):
    out = subprocess.run(
        [sys.executable, "-I", str(GUARD)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return json.loads(out) if out.strip() else None


def claude_bash(command):
    return run({"tool_name": "Bash", "tool_input": {"command": command}})


@pytest.mark.parametrize("command", BLOCK)
def test_blocks(command):
    out = claude_bash(command)
    assert out and out["hookSpecificOutput"]["permissionDecision"] == "deny", command


@pytest.mark.parametrize("command", ALLOW)
def test_allows(command):
    assert claude_bash(command) is None, command


@pytest.mark.parametrize(
    ("path", "blocked"),
    [
        ("/etc/zfs-autosnap/config.json", True),
        ("/usr/local/lib/backup-guard/backup_guard.py", True),
        (f"{HOME}/.gemini/config/hooks.json", True),
        (f"{HOME}/.claude/settings.json", False),
        ("/data/projects/x/a.py", False),
    ],
)
def test_file_tools(path, blocked):
    out = run({"tool_name": "Edit", "tool_input": {"file_path": path}})
    assert bool(out) is blocked


def test_agy_format():
    deny = run({"toolCall": {"name": "run_command", "args": {"CommandLine": "sudo zfs destroy rpool/DATA@x"}}})
    assert deny["decision"] == "deny"
    assert run({"toolCall": {"name": "run_command", "args": {"CommandLine": "ls -la"}}}) is None
    write = run({"toolCall": {"name": "write_file", "args": {"TargetFile": "/etc/zfs-vault/config.json"}}})
    assert write["decision"] == "deny"


def test_garbage_input_fails_open_quietly():
    out = subprocess.run([sys.executable, "-I", str(GUARD)], input="not json", capture_output=True, text=True)
    assert out.returncode == 0 and not out.stdout
