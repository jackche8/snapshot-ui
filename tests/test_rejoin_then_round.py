"""同名重新接入之后的第一轮（v2 设计 §6.1、§10）：test_rejoin_then_round a–f。

时间线和生产一致：
  18:55 f3d0b72 的宿主机、容器和 agent 跑完整的一轮（种子：同步状态、镜像、运行标记、快照、宿主机状态、报告都是
        f3d0b72 自己写的，不是手工拼的）
  装上新版宿主机和容器程序（电脑端不动）
  19:10 未到期的一轮（分支 e）：退出码 0，只有 1 次取配置
  19:15 页面用同一个名字重新加入这台电脑（真实 intake 的 join 请求，走「认领」分支）
        页面操作，各分支不同
  19:20 到期的一轮：synced，有新快照，电脑端的 agent 接受报告

真实程序：code-vault-snap、code-vault-sync（经 tests/sync_test_shim.py 换镜像目录）、code-vault-intake、
zfs-vault-agent、rrsync、rsync、deploy/pc/join.py。替身：pct、ssh（用 SSH_ORIGINAL_COMMAND 调用真实 agent 和 rrsync）、
zfs（fakezfs）、systemctl、logger。

电脑端保持 f3d0b72（v2 迁移电脑零操作）：pc/ 下面是电脑的文件系统，agent 是 f3d0b72 版，配置不带 root 键。
"""

from __future__ import annotations

import datetime
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest

import fakezfs
from conftest import FAKELOGGER_BIN, FAKEZFS_BIN, PROJECT_ROOT, SYSTEM_DIR, load_script_module, read_json, write_json
from test_vault_snap import _build_snap_env, setup_host_driven_env

F3 = "f3d0b72"
SRC = "desktop"
PC_HOST = "192.0.2.10"           # 文档专用地址；ssh 是替身，不会连任何机器
CT_IP = "192.0.2.50"
HOST_KEY = "ssh-ed25519 " + "H" * 68
PULL_PUB = "ssh-ed25519 " + "P" * 68 + " code-vault-pull:desktop@ct"
REPORT_PUB = "ssh-ed25519 " + "R" * 68 + " code-vault-report:desktop@ct"
DATASET = f"vault/sources/{SRC}"
T_SEED = int(datetime.datetime(2026, 12, 13, 10, 55, 14, tzinfo=datetime.timezone.utc).timestamp())  # 18:55:14 +08
T_NOT_DUE = T_SEED + 15 * 60     # 19:10
T_DUE = T_SEED + 25 * 60         # 19:20
MARK = "# snapshot-ui:code-vault"
# f3d0b72 时期按 README 手写的两行授权（F:system/README.md:669、708），带同一个标记
HAND_ROOT_LINE = f'command="/usr/bin/rrsync -ro /data",from="{CT_IP}",restrict {PULL_PUB} {MARK}'
HAND_AGENT_LINE = (f'from="{CT_IP}",command="/usr/local/sbin/zfs-vault-agent",no-pty,no-port-forwarding,'
                   f"no-agent-forwarding,no-X11-forwarding,restrict {REPORT_PUB} {MARK}")
OWN_KEY_LINE = "ssh-ed25519 " + "U" * 68 + " alice@phone"

# 电脑配置（f3d0b72 时期常见写法：不带 root 键，默认就是 /data）
PC_VAULT = {
    "source_name": SRC,
    "dirs": ["/data/projects", "/data/backup"],
    "exclude": [".pp/tmp/", "node_modules/"],
    "dir_excludes": {},
    "keep_env": True,
    "respect_gitignore": True,
    "every_minutes": 20,
    "keep_all_days": 7,
    "keep_daily_days": 30,
}
# 分支 c 在页面上保存的勾选：目录、全局排除、keep_env 都和电脑配置不同
PVE_SELECTION = {
    "globals": {"exclude": ["*.bin"], "keep_env": False, "respect_gitignore": True},
    "units": [
        {"path": "/data/projects", "include": None, "exclude": ["old/"]},
        {"path": "/data/docs", "include": None, "exclude": []},
    ],
}

INTAKE_FAKE_PCT = r'''#!/usr/bin/python3
import json, os, sys
a = sys.argv[1:]
with open(os.environ["INTAKE_PCT_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(a[:2] + a[8:]) + "\n")
if a[0] != "exec" or a[2:5] != ["--", "/bin/bash", "-c"] or a[6:8] != ["code-vault-enroll", ""]:
    sys.exit(90)
verb, rest = a[8], a[9:]
if verb == "read-known-hosts":
    sys.stdout.write(open(os.environ["INTAKE_KNOWN_HOSTS"]).read())
elif verb == "pubkeys":
    sys.stdout.write(os.environ["INTAKE_PULL_PUB"] + "\n" + os.environ["INTAKE_REPORT_PUB"] + "\n")
elif verb == "ip":
    sys.stdout.write(os.environ["INTAKE_CT_IP"] + " fd00::50\n")
elif verb == "read-sync":
    sys.stdout.write(open(os.environ["INTAKE_SYNC_JSON"]).read())
elif verb == "browse-user":
    sys.stdout.write("ok\n")
else:
    sys.exit(2)
'''

LOGGING_SSH = r'''#!/usr/bin/python3
import json, os, sys
args = sys.argv[1:]
i, user = 0, ""
while i < len(args) and args[i].startswith("-"):
    if args[i] == "-l":
        user = args[i + 1]
    i += 2 if args[i] in ("-p", "-i", "-o", "-l") else 1
if i < len(args) and "@" in args[i]:
    user = args[i].split("@", 1)[0]
cmd = " ".join(args[i + 1:])
with open(os.environ["TEST_SSH_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"user": user, "cmd": "config" if cmd == "config" else "report" if cmd == "report" else "rsync"}) + "\n")
os.execv(os.environ["TEST_REAL_SSH"], [os.environ["TEST_REAL_SSH"], *args])
'''


# ------------------------------------------------------------------ 程序版本


@pytest.fixture(scope="module")
def f3(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """f3d0b72（生产版本）的 system/，取自 git，不改一个字节。"""
    out = tmp_path_factory.mktemp("f3d0b72")
    top = subprocess.run(["git", "-C", str(PROJECT_ROOT), "rev-parse", "--show-toplevel"], capture_output=True,
                         text=True, check=False).stdout.strip()
    proc = subprocess.run(["git", "-C", top or str(PROJECT_ROOT), "archive", f"{F3}:system"], capture_output=True,
                          check=False)
    assert proc.returncode == 0, f"need commit {F3} in this repository: {proc.stderr.decode(errors='replace')}"
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tar:
        tar.extractall(out, filter="data")
    return out


# ------------------------------------------------------------------ 环境


class World:
    """一台 f3d0b72 时期的电脑 desktop、PVE 宿主机和同步容器。"""

    def __init__(self, tmp_path: Path, f3: Path) -> None:
        self.tmp, self.f3 = tmp_path, f3
        self.new_system = SYSTEM_DIR
        self.p = setup_host_driven_env(tmp_path / "w", [
            {"name": SRC, "host": PC_HOST, "port": 22, "rrsync_root": "/data", "vault_dirs": PC_VAULT["dirs"]}])
        self.p.update(self.p["sources"][SRC])
        self.web = tmp_path / "web"
        self.ssh_log = tmp_path / "ssh_calls.jsonl"
        self.logging_ssh = tmp_path / "logging_ssh.py"
        self.logging_ssh.write_text(LOGGING_SSH, encoding="utf-8")
        self.logging_ssh.chmod(0o755)

        # 电脑：f3d0b72 版 agent、配置、手写的授权行
        self.pc = tmp_path / "pc"
        self.agent = self.pc / "usr/local/sbin/zfs-vault-agent"
        self.agent.parent.mkdir(parents=True)
        self.agent.write_bytes((f3 / "zfs-vault-agent").read_bytes())
        self.agent.chmod(0o755)
        self.pc_config = self.pc / "etc/zfs-autosnap/config.json"
        write_json(self.pc_config, {"dirs": ["/data"], "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
                                    "retired": {}, "vault": PC_VAULT})
        self.report = self.pc / "var/lib/zfs-autosnap/vault/vault.json"
        self.report.parent.mkdir(parents=True)
        (self.pc / "var/lib/zfs-autosnap/vault-request").mkdir(parents=True)
        (self.pc / "etc/ssh").mkdir(parents=True)
        (self.pc / "etc/ssh/ssh_host_ed25519_key.pub").write_text(HOST_KEY + " root@desktop\n", encoding="utf-8")
        self.root_auth = self.pc / "root/.ssh/authorized_keys"
        self.root_auth.parent.mkdir(parents=True)
        self.root_auth.write_text(f"{OWN_KEY_LINE}\n{HAND_ROOT_LINE}\n", encoding="utf-8")
        self.agent_auth = self.pc / "var/lib/zfsbackup/.ssh/authorized_keys"
        self.agent_auth.parent.mkdir(parents=True)
        self.agent_auth.write_text(f"{HAND_AGENT_LINE}\n", encoding="utf-8")
        self.data = self.p["remote_data"]          # 电脑上的 /data
        (self.pc / "data").mkdir()
        hcfg = self.p["sync_ctx"]["hosts_map"][f"{PC_HOST}:22"]
        hcfg.update(config_path=str(self.pc_config), report_path=str(self.report),
                    request_file=str(self.pc / "var/lib/zfs-autosnap/vault-request/request"))

        # 容器信任的主机公钥（f3d0b72 部署时人工核对后写入）
        self.p["known_hosts"].write_text(f"{PC_HOST} {HOST_KEY}\n", encoding="utf-8")

        files = {
            "projects/app/main.py": "print(1)\n",
            "projects/app/.gitignore": ".env*\n",
            "projects/app/.env": "TOKEN=seed\n",
            "projects/old/notes.txt": "old\n",
            "backup/b.txt": "b\n",
            "docs/manual.txt": "manual\n",
            "docs/build/out.bin": "bin\n",
        }
        for rel, text in files.items():
            self.put(rel, text)

    def put(self, rel: str, text: str) -> None:
        path = self.data / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def mirror(self, rel: str) -> Path:
        return self.p["mountpoint"] / "data" / rel

    # -- 宿主机一轮
    def round(self, now: int, *, old: bool = False, host: Path | None = None,
              ct: Path | None = None) -> subprocess.CompletedProcess[str]:
        """One timer round.  `old` picks f3d0b72 for both sides; `host` / `ct` give the host's and the sync
        container's program directories apart (an install stopped half way)."""
        system = self.f3 if old else self.new_system
        host, ct = host or system, ct or system
        cfg = read_json(self.p["snap_cfg"])
        cfg["container_sync_bin"] = str(ct / "code-vault-sync")
        write_json(self.p["snap_cfg"], cfg)
        self.ssh_log.write_text("", encoding="utf-8")
        env = _build_snap_env(self.p, now, extra_env={
            "TEST_AGENT_BIN": str(self.agent),
            "SSH_BIN": str(self.logging_ssh),
            "TEST_REAL_SSH": str(self.p["sync_ctx"]["ssh_wrapper"]),
            "TEST_SSH_LOG": str(self.ssh_log),
            "CODE_VAULT_WEB_DIR": str(self.web),
        })
        return subprocess.run([sys.executable, str(host / "code-vault-snap")], env=env, capture_output=True,
                              text=True, check=False, timeout=120)

    def ssh_calls(self) -> list[str]:
        return [f"{c['user']}:{c['cmd']}" for c in map(json.loads, self.ssh_log.read_text().splitlines())]

    def snapshots(self) -> list[dict[str, Any]]:
        return fakezfs.load_state(str(self.p["zfs_state"]))["datasets"][DATASET]["snapshots"]

    def sync_state(self) -> dict[str, Any]:
        return read_json(self.p["sync_state"])

    def status(self) -> dict[str, Any]:
        return read_json(self.web / "status" / f"{SRC}.json")

    # -- 装上新版程序：页面目录（电脑端不动）
    def install_new(self) -> None:
        (self.web / "queue").mkdir(parents=True)

    # -- 页面请求，经真实 intake 处理
    def intake(self, body: dict[str, Any], now: int) -> dict[str, Any]:
        seq = len(list((self.web / "result").glob("*.json"))) if (self.web / "result").is_dir() else 0
        request_id = f"{now}-{seq + 1:016x}"
        write_json(self.web / "queue" / f"{request_id}.json", {**body, "id": request_id})
        fake_pct = self.tmp / "intake_fake_pct.py"
        fake_pct.write_text(INTAKE_FAKE_PCT, encoding="utf-8")
        fake_pct.chmod(0o755)
        fake_systemctl = self.tmp / "fake_systemctl.sh"
        fake_systemctl.write_text('#!/bin/sh\necho "$@" >> "$INTAKE_PCT_LOG.systemctl"\n', encoding="utf-8")
        fake_systemctl.chmod(0o755)
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "CODE_VAULT_WEB_DIR": str(self.web),
            "CODE_VAULT_SNAP_CONFIG": str(self.p["snap_cfg"]),
            "CODE_VAULT_SNAP_LOCK": str(self.p["snap_lock"]),
            "CODE_VAULT_NOW": str(now),
            "PCT_BIN": str(fake_pct),
            "ZFS_BIN": FAKEZFS_BIN,
            "FAKEZFS_STATE": str(self.p["zfs_state"]),
            "SYSTEMCTL_BIN": str(fake_systemctl),
            "LOGGER_BIN": FAKELOGGER_BIN,
            "FAKELOGGER_LOG": str(self.tmp / "intake_logger.jsonl"),
            "INTAKE_PCT_LOG": str(self.tmp / "intake_pct.jsonl"),
            "INTAKE_KNOWN_HOSTS": str(self.p["known_hosts"]),
            "INTAKE_PULL_PUB": PULL_PUB,
            "INTAKE_REPORT_PUB": REPORT_PUB,
            "INTAKE_CT_IP": CT_IP,
            "INTAKE_SYNC_JSON": str(self.p["sync_ctx"]["sync_cfg"]),
        }
        proc = subprocess.run([sys.executable, str(self.new_system / "code-vault-intake")], env=env,
                              capture_output=True, text=True, check=False, timeout=60)
        assert proc.returncode == 0, proc.stderr
        return read_json(self.web / "result" / f"{request_id}.json")

    def rejoin_on_page(self, now: int) -> dict[str, Any]:
        """页面上用同一个名字重新加入 desktop：intake 走「认领」分支。"""
        join_id = "rejoin-0001"
        res = self.intake({"kind": "join", "join_id": join_id, "name": SRC, "host": PC_HOST, "port": 22,
                           "root": "/data", "host_keys": [HOST_KEY]}, now)
        assert res["ok"] is True, res
        return read_json(self.web / "join" / f"{join_id}.json")


def _timeline_until_rejoin(w: World) -> dict[str, Any]:
    """18:55 f3d0b72 一轮 → 装新版 → 19:10 未到期一轮（分支 e 的断言）→ 19:15 页面重新加入。"""
    seed = w.round(T_SEED, old=True)
    assert seed.returncode == 0, seed.stderr
    assert w.ssh_calls() == ["zfsbackup:config", "root:rsync", "root:rsync", "zfsbackup:report"]
    seed_report = read_json(w.report)
    assert seed_report["status"] == "backed_up" and len(w.snapshots()) == 1
    state = w.sync_state()
    assert state["last_success_start"] == T_SEED and set(state["known_dirs"]) == set(PC_VAULT["dirs"])
    assert (w.p["mountpoint"] / ".code-vault-run").is_file() and w.mirror("projects/app/main.py").is_file()

    w.install_new()
    not_due = w.round(T_NOT_DUE)
    assert not_due.returncode == 0, not_due.stderr
    assert w.ssh_calls() == ["zfsbackup:config"], "a round that is not due fetches the config once and nothing else"
    assert len(w.snapshots()) == 1 and read_json(w.report) == seed_report

    joined = w.rejoin_on_page(T_NOT_DUE + 5 * 60)
    assert joined["state"] == "ready" and joined["adopted"] is True and joined["root"] == "/data", joined
    return seed_report


def _assert_due_round_synced(w: World, seed_report: dict[str, Any], proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    assert proc.returncode == 0, proc.stdout + proc.stderr
    calls = w.ssh_calls()
    assert calls[0] == "zfsbackup:config" and calls[-1] == "zfsbackup:report" and "root:rsync" in calls, calls
    assert len(w.snapshots()) == 2, "the due round takes a new snapshot"
    report = read_json(w.report)   # 写进去了，说明电脑端的 f3d0b72 agent 接受了报告
    assert report["host_seq"] > seed_report["host_seq"] and report["status"] == "backed_up", report
    assert report["errors"] == [], report["errors"]
    agent_log = Path(w.p["agent_log"])
    assert not agent_log.exists() or "rejected" not in agent_log.read_text(), agent_log.read_text()
    return report


# ------------------------------------------------------------------ 分支


@pytest.fixture
def world(tmp_path: Path, f3: Path) -> World:
    return World(tmp_path, f3)


def test_rejoin_then_round_a_nothing_done_on_the_page(world: World) -> None:
    seed = _timeline_until_rejoin(world)
    world.put("projects/app/new.py", "x\n")
    report = _assert_due_round_synced(world, seed, world.round(T_DUE))
    assert report["effective_config"]["dirs"] == PC_VAULT["dirs"]
    assert world.mirror("projects/app/new.py").is_file()


def test_rejoin_then_round_b_backup_now_only(world: World) -> None:
    seed = _timeline_until_rejoin(world)
    assert world.intake({"kind": "backup_now", "source": SRC}, T_DUE - 60)["ok"] is True
    nonce = read_json(world.web / "request" / f"{SRC}.json")["nonce"]
    report = _assert_due_round_synced(world, seed, world.round(T_DUE))
    assert report["triggered_by_nonce"] == nonce


def test_rejoin_then_round_c_selection_saved_on_the_page(world: World) -> None:
    seed = _timeline_until_rejoin(world)
    # 页面先读当前 revision，再按它保存（真实 intake 调用 canonical_selection）
    current = 0
    cfg_path = world.web / "config" / f"{SRC}.json"
    if cfg_path.exists():
        current = read_json(cfg_path).get("revision", 0)
    saved = world.intake({"kind": "selection", "source": SRC, "base_revision": current,
                          "selection": PVE_SELECTION}, T_DUE - 60)
    assert saved["ok"] is True, saved
    revision = saved["revision"]
    assert revision == current + 1
    # 这些文件在种子之后才出现，只有新的勾选能决定它们进不进镜像
    world.put("projects/app/.env.local", "TOKEN=new\n")        # keep_env: 电脑 True，PVE False（被 .gitignore 挡住）
    world.put("projects/app/node_modules/m.js", "m\n")        # node_modules/: 只在电脑的排除里
    world.put("projects/old/new.txt", "n\n")                  # old/: 只在 PVE 单元的排除里
    world.put("backup/new.txt", "n\n")                        # /data/backup: 只在电脑的目录里
    world.put("docs/build/new.bin", "n\n")                    # *.bin: 只在 PVE 的全局排除里

    report = _assert_due_round_synced(world, seed, world.round(T_DUE))
    assert report["effective_config"]["dirs"] == sorted(u["path"] for u in PVE_SELECTION["units"]), "saved in canonical order"
    assert world.status()["applied_revision"] == revision
    present = {rel: world.mirror(rel).is_file() for rel in (
        "docs/manual.txt", "projects/app/node_modules/m.js", "projects/app/.env.local", "projects/old/new.txt",
        "backup/new.txt", "docs/build/new.bin", "docs/build/out.bin")}
    assert present == {
        "docs/manual.txt": True, "projects/app/node_modules/m.js": True, "projects/app/.env.local": False,
        "projects/old/new.txt": False, "backup/new.txt": False, "docs/build/new.bin": False, "docs/build/out.bin": False,
    }, "the mirror follows the PVE selection, not the computer's config"
    assert world.mirror("backup/b.txt").is_file(), "an unchecked directory keeps its last version in the mirror"
    # 回退前提（§9）：缓存里只有电脑自己的配置
    cached = world.sync_state()["last_valid_vault_config"]
    assert cached["dirs"] == PC_VAULT["dirs"] and cached["exclude"] == PC_VAULT["exclude"] and cached["keep_env"] is True


def test_rejoin_then_round_g_programs_back_to_f3d0b72_after_v2_rounds(world: World) -> None:
    """设计 §9：回退只换程序。v2 写过的东西（同步状态里的 unit_filter_sigs、status 里的 applied_selection、
    selected_sizes、vault_usage）f3d0b72 都要读得懂：下一轮照常同步、拍快照、报告被电脑端接受，快照只增不减。"""
    seed = _timeline_until_rejoin(world)
    cfg_path = world.web / "config" / f"{SRC}.json"
    current = read_json(cfg_path).get("revision", 0) if cfg_path.exists() else 0
    saved = world.intake({"kind": "selection", "source": SRC, "base_revision": current, "selection": PVE_SELECTION}, T_DUE - 60)
    assert saved["ok"] is True, saved
    world.put("projects/tools/run.sh", "echo\n")
    _assert_due_round_synced(world, seed, world.round(T_DUE))
    narrower = {**PVE_SELECTION, "units": [{**PVE_SELECTION["units"][0], "exclude": ["old/", "tools/"]}, PVE_SELECTION["units"][1]]}
    again = world.intake({"kind": "selection", "source": SRC, "base_revision": saved["revision"], "selection": narrower},
                         T_DUE + 20 * 60)
    assert again["ok"] is True, again
    v2 = world.round(T_DUE + 25 * 60)
    assert v2.returncode == 0, v2.stdout + v2.stderr
    assert read_json(world.report)["status"] == "backed_up"
    assert set(world.sync_state()["unit_filter_sigs"]) == {u["path"] for u in narrower["units"]}
    assert {"applied_selection", "selected_sizes", "vault_usage"} <= set(world.status())
    before, seq = [s["name"] for s in world.snapshots()], read_json(world.report)["host_seq"]

    back = world.round(T_DUE + 50 * 60, old=True)
    assert back.returncode == 0, back.stdout + back.stderr
    report = read_json(world.report)  # 写进去了，说明电脑端的 f3d0b72 agent 接受了报告
    assert (report["status"], report["errors"]) == ("backed_up", []) and report["host_seq"] > seq, report
    after = [s["name"] for s in world.snapshots()]
    assert after[:len(before)] == before and len(after) == len(before) + 1, (before, after)
    assert world.mirror("projects/tools/run.sh").is_file(), "what v2 stopped syncing is still in the mirror"


def _bundle(*, broken_agent: bool) -> bytes:
    from vault_web.server import PC_BUNDLE

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for src, name in PC_BUNDLE:
            data = (PROJECT_ROOT / src).read_bytes()
            if broken_agent and name == "code_vault_common.py":
                # 以 zfsbackup 身份读不到 agent 旁边的 common（生产上 19:20 的候选原因 2）
                data = b"raise PermissionError(13, 'Permission denied', '/usr/local/sbin/code_vault_common.py')\n"
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), 0o644, 0
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _run_join_on_pc(w: World, bundle: bytes, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, str]:
    """在电脑上运行页面生成的加入命令（真实 join.py；只把访问页面的 http 换成内存里的应答）。"""
    monkeypatch.setenv("CODE_VAULT_JOIN_PREFIX", str(w.pc))
    monkeypatch.setenv("CODE_VAULT_JOIN_POLL", "0")
    monkeypatch.setenv("CODE_VAULT_JOIN_FAKE_ZFS", "0")
    monkeypatch.setenv("SUDO_USER", "alice")
    join = load_script_module(PROJECT_ROOT / "deploy/pc/join.py", "vault_join_rejoin_test")
    join.PARAMS = {"base_url": "http://vault.test", "code": "c0de", "name": SRC, "root": "/data",
                   "bundle_sha256": hashlib.sha256(bundle).hexdigest()}
    answers = {"hello": {"state": "hello"}, "bundle.tar": bundle,
               "wait": {"state": "ready", "pull_pub": PULL_PUB, "report_pub": REPORT_PUB, "ct_ip": CT_IP, "root": "/data"},
               "done": {}}
    monkeypatch.setattr(join, "http", lambda path, body=None, raw=False: answers[path])
    try:
        rc = join.main()
        return rc, ""
    except join.Stop as exc:
        return 1, str(exc)


def test_rejoin_then_round_d_join_preflight_keeps_the_old_agent(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    seed = _timeline_until_rejoin(world)
    before = {p: p.read_bytes() for p in world.pc.rglob("*") if p.is_file()}
    rc, why = _run_join_on_pc(world, _bundle(broken_agent=True), monkeypatch)
    assert rc == 1 and "zfsbackup" in why, why
    after = {p: p.read_bytes() for p in world.pc.rglob("*") if p.is_file() and p.name != "commands.log"}
    changed = sorted(str(p.relative_to(world.pc)) for p in set(before) | set(after) if before.get(p) != after.get(p))
    assert changed == [], f"the preflight stops before replacing anything: {changed}"
    assert world.agent.read_bytes() == (world.f3 / "zfs-vault-agent").read_bytes()
    _assert_due_round_synced(world, seed, world.round(T_DUE))


def test_rejoin_then_round_e_round_not_due(world: World) -> None:
    seed = world.round(T_SEED, old=True)
    assert seed.returncode == 0, seed.stderr
    world.install_new()
    proc = world.round(T_NOT_DUE)
    assert proc.returncode == 0, proc.stderr
    assert world.ssh_calls() == ["zfsbackup:config"]
    assert len(world.snapshots()) == 1


# ------------------------------------------------------------------ 分支 f：诊断（原因码，设计 §8）


def _fail_round(w: World, case: str) -> dict[str, Any]:
    if case == "host_settings_invalid":
        # 页面保存时还有效、到这一轮已经无效的设置（目录不在根下）：不回退到电脑自己的列表
        write_json(w.web / "config" / f"{SRC}.json", {"schema": 2, "revision": 3, "updated_at": "2026-12-13T11:10:00Z",
                                                       "globals": PVE_SELECTION["globals"],
                                                       "units": [{"path": "/etc", "include": None, "exclude": []}]})
        proc = w.round(T_DUE)
    elif case == "config_auth":
        hcfg = w.p["sync_ctx"]["hosts_map"][f"{PC_HOST}:22"]
        hcfg["raw_config_json"], hcfg["raw_config_rc"] = "", 1   # agent 在电脑上运行失败（例如读不到 common）
        hcfg["raw_config_stderr"] = ("Traceback (most recent call last):\nPermissionError: [Errno 13] Permission denied: "
                                     "'/usr/local/sbin/code_vault_common.py'\n")
        proc = w.round(T_DUE)
        # 正是生产上 19:20 的样子：取配置、回传，没有拉取
        assert w.ssh_calls() == ["zfsbackup:config", "zfsbackup:report"]
    elif case == "mirror_prep":
        blocker = w.mirror("docs")
        blocker.parent.mkdir(parents=True, exist_ok=True)
        blocker.write_text("not a directory\n", encoding="utf-8")       # 镜像里同名的是文件，建不了目录
        write_json(w.web / "config" / f"{SRC}.json", {"schema": 2, "revision": 3, "updated_at": "2026-12-13T11:10:00Z",
                                                       **PVE_SELECTION})
        proc = w.round(T_DUE)
    else:
        raise AssertionError(case)
    assert proc.returncode != 0 or "failed" in proc.stdout + proc.stderr
    report = read_json(w.report)
    assert report["status"] == "failed", report
    return report


@pytest.mark.parametrize("case", ["host_settings_invalid", "config_auth", "mirror_prep"])
def test_rejoin_then_round_f_failure_reports_carry_a_reason_code(world: World, case: str) -> None:
    _timeline_until_rejoin(world)
    report = _fail_round(world, case)
    assert report["errors"][0] == f"container sync failed (exit code 1): {case}", report["errors"]
    assert len(world.snapshots()) == 1, "a failed round takes no snapshot"


def test_rejoin_then_round_f_unexpected_exception_has_its_own_code(world: World, monkeypatch: pytest.MonkeyPatch,
                                                                    capsys: pytest.CaptureFixture[str]) -> None:
    """异常无法从外面注入：在进程内运行真实的容器 sync，让镜像准备抛出异常。"""
    _timeline_until_rejoin(world)
    sync_ctx = world.p["sync_ctx"]
    for key, val in {"CODE_VAULT_SYNC_CONFIG": str(sync_ctx["sync_cfg"]), "CODE_VAULT_NOW": str(T_DUE),
                     "SSH_BIN": str(sync_ctx["ssh_wrapper"]), "LOGGER_BIN": FAKELOGGER_BIN,
                     "FAKELOGGER_LOG": str(world.tmp / "sync_logger.jsonl"), "TEST_AGENT_BIN": str(world.agent),
                     "TEST_HOSTS_MAP_JSON": json.dumps(sync_ctx["hosts_map"])}.items():
        monkeypatch.setenv(key, val)
    sync = load_script_module(world.new_system / "code-vault-sync", "code_vault_sync_rejoin_exc")
    monkeypatch.setattr(sync, "MIRROR_BASE_DIR", str(sync_ctx["mirror_base"]))

    def boom(*_a: Any, **_k: Any) -> Any:
        raise ValueError("boom")

    monkeypatch.setattr(sync, "prep_mirror_dirs", boom)
    rc = sync.main(["sync", "--source", SRC, "--run-id", "run_rejoin_exc01"])
    result = json.loads(capsys.readouterr().out)
    assert rc == 1 and result["outcome"] == "failed"
    assert result["errors"][0].startswith("[unexpected_exception] "), result["errors"]


# ------------------------------------------------------------------ uninstall 不删原有的授权行


@pytest.mark.parametrize("hand_line", ["same_as_join", "written_differently"])
def test_uninstall_after_rejoin_keeps_the_lines_that_were_there_before(world: World, monkeypatch: pytest.MonkeyPatch,
                                                                       hand_line: str) -> None:
    if hand_line == "written_differently":   # 同一个标记，选项顺序不同：等价，加入命令原样保留
        world.root_auth.write_text(f'{OWN_KEY_LINE}\nfrom="{CT_IP}",command="/usr/bin/rrsync -ro /data",restrict '
                                   f"{PULL_PUB} {MARK}\n", encoding="utf-8")
    root_before, agent_before = world.root_auth.read_text(), world.agent_auth.read_text()
    rc, why = _run_join_on_pc(world, _bundle(broken_agent=False), monkeypatch)
    assert rc == 0, why
    assert any(ln.endswith(MARK) for ln in world.root_auth.read_text().splitlines())
    uninstall = load_script_module(world.pc / "usr/local/lib/snapshot-ui/vault-uninstall.py", "vault_uninstall_rejoin")
    assert uninstall.main() == 0
    assert world.root_auth.read_text() == root_before, "the hand-written pull line and the user's own key stay"
    assert world.agent_auth.read_text() == agent_before
