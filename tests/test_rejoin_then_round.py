"""同名重新接入之后的第一轮（v2 设计 §6.1、§10）：test_rejoin_then_round a–f。

v2 的电脑端设置不再有 keep_*（保留规则只有宿主机上的一条），宿主机也不再把报告发回电脑。升级的先后不影响备份：
PVE 先装上新版（install.sh 的迁移把同步容器缓存的电脑配置里的 keep_* 去掉），还没升级的电脑每一轮读不懂自己的设置，
就用缓存里它上次的设置照常备份；电脑运行 deploy/pc/upgrade.py（或在页面上重新加入）以后，读它自己的设置。时间线：
  18:55 f3d0b72 的宿主机、容器和 agent 跑完整的一轮（种子：同步状态、镜像、运行标记、快照、宿主机状态都是
        f3d0b72 自己写的，不是手工拼的）
  装上新版宿主机和容器程序（World.install_new：install.sh 在换程序之前做的事，迁移用真实的 intake）
  19:10 电脑还没升级的一轮（分支 e）：取一次设置，读不懂，用缓存的设置；还没到电脑的 20 分钟，不拉取，退出码 0
  19:15 页面用同一个名字重新加入这台电脑（真实 intake 的 join 请求，走「认领」分支），
        电脑上运行加入命令（真实 deploy/pc/join.py）：换上新版 agent，设置去掉 keep_*
        页面操作，各分支不同；分支 g 不重新加入，电脑上运行 deploy/pc/upgrade.py
  19:20 到期的一轮：synced，有新快照，记录只写给页面（status 里的 report），不再回传电脑

真实程序：code-vault-snap、code-vault-sync（经 tests/sync_test_shim.py 换镜像目录）、code-vault-intake、
zfs-vault-agent、rrsync、rsync、deploy/pc/join.py、deploy/pc/upgrade.py。替身：pct、ssh（用 SSH_ORIGINAL_COMMAND 调用真实 agent 和 rrsync）、
zfs（fakezfs）、systemctl、logger。

pc/ 下面是电脑的文件系统：开始时 agent 是 f3d0b72 版，配置不带 root 键（World，其他测试也用它搭 f3d0b72 的电脑）。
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
elif verb == "read-sync":                           # as the container sees it: its state under /var/lib/code-vault-sync
    sync = json.load(open(os.environ["INTAKE_SYNC_JSON"]))
    sys.stdout.write(json.dumps({**sync, "state_dir": "/var/lib/code-vault-sync"}))
elif verb == "browse-user":
    sys.stdout.write("ok\n")
elif verb in ("read-state", "write-state"):        # the sync container's copy of the computer's state (migrate)
    path = os.path.join(os.environ["INTAKE_STATE_DIR"], rest[0], "sync-state.json")
    if not os.path.isfile(path):
        sys.exit(1)
    if verb == "read-state":
        sys.stdout.write(open(path).read())
    else:
        with open(path + ".new", "wb") as fh:
            fh.write(sys.stdin.buffer.read())
        os.chmod(path + ".new", os.stat(path).st_mode & 0o7777)
        os.replace(path + ".new", path)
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
            # where f3d0b72's agent keeps the report and the backup-now request (the ssh stand-in passes them on)
            "ZFS_VAULT_REPORT": str(self.report),
            "ZFS_VAULT_REQUEST_FILE": str(self.pc / "var/lib/zfs-autosnap/vault-request/request"),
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

    # -- 装上新版程序：deploy/pve/install.sh 在换程序之前对这台宿主机做的事（电脑端不动）
    def install_new(self, now: int = T_SEED + 5 * 60) -> None:
        """snap.json 里没有旧版的保留下限和报告超时（install.sh 在换程序之前去掉），再用真实的 intake 从 f3d0b72 迁移：
        电脑的目录写成修订 1，同步容器缓存的电脑配置去掉 keep_*，建浏览账号。round() 默认就跑新版程序。"""
        (self.web / "queue").mkdir(parents=True, exist_ok=True)
        cfg = read_json(self.p["snap_cfg"])
        write_json(self.p["snap_cfg"], {k: v for k, v in cfg.items()
                                        if k not in ("keep_all_days", "keep_daily_days_floor", "report_timeout_seconds")})
        proc = subprocess.run([sys.executable, str(self.new_system / "code-vault-intake"), "migrate", "--programs", F3],
                              env=self._intake_env(now), capture_output=True, text=True, check=False, timeout=60)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "去掉了 keep_all_days、keep_daily_days" in proc.stdout, proc.stdout

    # -- 页面请求，经真实 intake 处理
    def intake(self, body: dict[str, Any], now: int) -> dict[str, Any]:
        seq = len(list((self.web / "result").glob("*.json"))) if (self.web / "result").is_dir() else 0
        request_id = f"{now}-{seq + 1:016x}"
        write_json(self.web / "queue" / f"{request_id}.json", {**body, "id": request_id})
        proc = subprocess.run([sys.executable, str(self.new_system / "code-vault-intake")], env=self._intake_env(now),
                              capture_output=True, text=True, check=False, timeout=60)
        assert proc.returncode == 0, proc.stderr
        return read_json(self.web / "result" / f"{request_id}.json")

    def _intake_env(self, now: int) -> dict[str, str]:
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
            "INTAKE_STATE_DIR": str(Path(self.p["sync_state"]).parent.parent),
        }
        return env

    def rejoin_on_page(self, now: int) -> dict[str, Any]:
        """页面上用同一个名字重新加入 desktop：intake 走「认领」分支。"""
        join_id = "rejoin-0001"
        res = self.intake({"kind": "join", "join_id": join_id, "name": SRC, "host": PC_HOST, "port": 22,
                           "root": "/data", "host_keys": [HOST_KEY]}, now)
        assert res["ok"] is True, res
        return read_json(self.web / "join" / f"{join_id}.json")


def _iso(ts: int) -> str:
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


FALLBACK = "failed to load valid remote config"


def _timeline_until_upgrade(w: World) -> bytes:
    """18:55 f3d0b72 一轮 → 装新版 → 19:10 电脑还没升级的一轮（分支 e 的断言）。
    返回电脑上 f3d0b72 的 agent 写下的报告（之后再没有东西发回电脑）。"""
    seed = w.round(T_SEED, old=True)
    assert seed.returncode == 0, seed.stderr
    assert w.ssh_calls() == ["zfsbackup:config", "root:rsync", "root:rsync", "zfsbackup:report"]
    assert read_json(w.report)["status"] == "backed_up" and len(w.snapshots()) == 1
    state = w.sync_state()
    assert state["last_success_start"] == T_SEED and set(state["known_dirs"]) == set(PC_VAULT["dirs"])
    assert (w.p["mountpoint"] / ".code-vault-run").is_file() and w.mirror("projects/app/main.py").is_file()

    cached = w.sync_state()["last_valid_vault_config"]
    assert cached["keep_all_days"] == PC_VAULT["keep_all_days"], "f3d0b72 caches the computer's settings as they are"
    w.install_new()
    assert w.sync_state()["last_valid_vault_config"] == {
        k: v for k, v in cached.items() if k not in ("keep_all_days", "keep_daily_days")}, "only keep_* is taken out"
    before = w.round(T_NOT_DUE)
    assert before.returncode == 0, before.stdout + before.stderr
    assert w.ssh_calls() == ["zfsbackup:config"], "the computer's settings are fetched once, nothing is pulled"
    assert FALLBACK in before.stderr and "keep_all_days" in before.stderr, "the host's log says it used the cached settings"
    assert len(w.snapshots()) == 1
    status = w.status()
    assert status["last_round"] == {"at": _iso(T_NOT_DUE), "outcome": "skipped_not_due"}, status
    assert "report" not in status, "a round that is not due writes no record"
    return w.report.read_bytes()


def _timeline_until_rejoin(w: World) -> bytes:
    """_timeline_until_upgrade → 19:15 页面重新加入。"""
    report = _timeline_until_upgrade(w)
    joined = w.rejoin_on_page(T_NOT_DUE + 5 * 60)
    assert joined["state"] == "ready" and joined["adopted"] is True and joined["root"] == "/data", joined
    return report


def _join_on_pc(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """19:15 电脑上运行加入命令：新版 agent，设置里的 keep_* 去掉，其余（目录、排除、电脑名）原样。"""
    rc, why = _run_join_on_pc(w, _bundle(broken_agent=False), monkeypatch)
    assert rc == 0, why
    assert w.agent.read_bytes() == (w.new_system / "zfs-vault-agent").read_bytes()
    vault = read_json(w.pc_config)["vault"]
    assert vault == {k: v for k, v in PC_VAULT.items() if k not in ("keep_all_days", "keep_daily_days")}, vault


def _assert_due_round_synced(w: World, pc_report: bytes | None, proc: subprocess.CompletedProcess[str], *,
                             snapshots: int = 2, fallback: bool = False) -> dict[str, Any]:
    """到期的一轮：拉取、拍快照，记录（版本 4）写进页面的 status；电脑那边只被取了配置（pc_report 为 None：电脑升级时
    删掉了旧的报告）。fallback：电脑还没升级，用的是同步容器缓存的它上次的设置。"""
    assert proc.returncode == 0, proc.stdout + proc.stderr
    calls = w.ssh_calls()
    assert calls[0] == "zfsbackup:config" and "root:rsync" in calls and "zfsbackup:report" not in calls, calls
    assert len(w.snapshots()) == snapshots, "the due round takes a new snapshot"
    record = w.status()["report"]
    assert (record["schema_version"], record["source"], record["status"], record["errors"]) == (4, SRC, "backed_up", []), record
    assert record["effective_config"]["using_fallback_config"] is fallback and (FALLBACK in proc.stderr) is fallback, proc.stderr
    if pc_report is None:
        assert not w.report.exists(), "the computer's upgrade removed the old report and nothing writes it"
    else:
        assert w.report.read_bytes() == pc_report, "nothing is sent to the computer any more"
    return record


# ------------------------------------------------------------------ 分支


@pytest.fixture
def world(tmp_path: Path, f3: Path) -> World:
    return World(tmp_path, f3)


def test_rejoin_then_round_a_nothing_done_on_the_page(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    seed = _timeline_until_rejoin(world)
    _join_on_pc(world, monkeypatch)
    world.put("projects/app/new.py", "x\n")
    report = _assert_due_round_synced(world, seed, world.round(T_DUE))
    assert report["effective_config"]["dirs"] == sorted(PC_VAULT["dirs"]), "the migration's revision 1: the computer's folders"
    assert world.mirror("projects/app/new.py").is_file()


def test_rejoin_then_round_b_backup_now_only(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    seed = _timeline_until_rejoin(world)
    _join_on_pc(world, monkeypatch)
    assert world.intake({"kind": "backup_now", "source": SRC}, T_DUE - 60)["ok"] is True
    nonce = read_json(world.web / "request" / f"{SRC}.json")["nonce"]
    _assert_due_round_synced(world, seed, world.round(T_DUE))
    assert world.status()["served_request"] == nonce


def test_rejoin_then_round_c_selection_saved_on_the_page(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    seed = _timeline_until_rejoin(world)
    _join_on_pc(world, monkeypatch)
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
    # 缓存里只有电脑自己的配置，页面的勾选从不写进去
    cached = world.sync_state()["last_valid_vault_config"]
    assert cached["dirs"] == PC_VAULT["dirs"] and cached["exclude"] == PC_VAULT["exclude"] and cached["keep_env"] is True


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
    """A join command whose preflight fails replaces nothing: the computer keeps f3d0b72's agent and settings, so the
    round after it still cannot read them and backs up with the settings cached in the sync container; running the
    command again upgrades it, and the next due round reads the computer's own."""
    seed = _timeline_until_rejoin(world)
    before = {p: p.read_bytes() for p in world.pc.rglob("*") if p.is_file()}
    rc, why = _run_join_on_pc(world, _bundle(broken_agent=True), monkeypatch)
    assert rc == 1 and "zfsbackup" in why, why
    after = {p: p.read_bytes() for p in world.pc.rglob("*") if p.is_file() and p.name != "commands.log"}
    changed = sorted(str(p.relative_to(world.pc)) for p in set(before) | set(after) if before.get(p) != after.get(p))
    assert changed == [], f"the preflight stops before replacing anything: {changed}"
    assert world.agent.read_bytes() == (world.f3 / "zfs-vault-agent").read_bytes()
    record = _assert_due_round_synced(world, seed, world.round(T_DUE), fallback=True)
    assert record["effective_config"]["dirs"] == sorted(PC_VAULT["dirs"])
    _join_on_pc(world, monkeypatch)
    _assert_due_round_synced(world, seed, world.round(T_DUE + 25 * 60), snapshots=3)


def test_rejoin_then_round_e_round_not_due(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """After the computer is upgraded: a round past the host's own floor (10 minutes) but inside the computer's
    20 minute schedule only fetches the settings.  It says how it ended (last_round) and writes no record: the
    page keeps showing the due round's."""
    seed = _timeline_until_rejoin(world)
    _join_on_pc(world, monkeypatch)
    record = _assert_due_round_synced(world, seed, world.round(T_DUE))
    proc = world.round(T_DUE + 11 * 60)
    assert proc.returncode == 0, proc.stderr
    assert world.ssh_calls() == ["zfsbackup:config"]
    assert len(world.snapshots()) == 2
    status = world.status()
    assert status["last_round"] == {"at": _iso(T_DUE + 11 * 60), "outcome": "skipped_not_due"}
    assert status["report"] == record, "a round that is not due writes no record"


def _upgrade_pc(w: World) -> subprocess.CompletedProcess[str]:
    """电脑上运行 deploy/pc/upgrade.py（真实程序；CODE_VAULT_JOIN_PREFIX 把它的 / 换到 pc/ 下）。"""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "CODE_VAULT_JOIN_PREFIX": str(w.pc)}
    return subprocess.run([sys.executable, "-I", str(PROJECT_ROOT / "deploy/pc/upgrade.py")], env=env,
                          capture_output=True, text=True, check=False, timeout=120)


@pytest.mark.xfail(strict=True, reason="deploy/pc/upgrade.py replaces only the programs already installed: a computer set "
                   "up by f3d0b72's README has the agent without code_vault_common.py beside it, and the new agent "
                   "cannot import it (the rounds then keep using the cached settings). Remove this mark with the fix.")
def test_rejoin_then_round_g_computer_upgraded_without_rejoining(world: World) -> None:
    """The computer is not joined again: deploy/pc/upgrade.py takes keep_* out of its settings and puts the new agent
    in place.  The next due round reads the computer's own settings (no fallback, no warning about them) and backs up;
    the record goes to the page only."""
    _timeline_until_upgrade(world)
    proc = _upgrade_pc(world)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert world.agent.read_bytes() == (world.new_system / "zfs-vault-agent").read_bytes()
    assert read_json(world.pc_config)["vault"] == {k: v for k, v in PC_VAULT.items()
                                                   if k not in ("keep_all_days", "keep_daily_days")}
    world.put("projects/app/new.py", "x\n")
    record = _assert_due_round_synced(world, None, world.round(T_DUE))
    assert record["effective_config"]["dirs"] == sorted(PC_VAULT["dirs"]) and world.mirror("projects/app/new.py").is_file()
    assert "WARNING" not in world.round(T_DUE + 25 * 60).stderr, "nothing to warn about once the computer is upgraded"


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
        # 正是生产上 19:20 的样子：取配置，没有拉取
        assert w.ssh_calls() == ["zfsbackup:config"]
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
    report = w.status()["report"]
    assert report["status"] == "failed", report
    return report


@pytest.mark.parametrize("case", ["host_settings_invalid", "config_auth", "mirror_prep"])
def test_rejoin_then_round_f_failure_reports_carry_a_reason_code(world: World, case: str,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    _timeline_until_rejoin(world)
    _join_on_pc(world, monkeypatch)
    report = _fail_round(world, case)
    assert report["errors"][0] == f"container sync failed (exit code 1): {case}", report["errors"]
    assert len(world.snapshots()) == 1, "a failed round takes no snapshot"


def test_rejoin_then_round_f_unexpected_exception_has_its_own_code(world: World, monkeypatch: pytest.MonkeyPatch,
                                                                    capsys: pytest.CaptureFixture[str]) -> None:
    """异常无法从外面注入：在进程内运行真实的容器 sync，让镜像准备抛出异常。"""
    _timeline_until_rejoin(world)
    _join_on_pc(world, monkeypatch)
    capsys.readouterr()                       # what the join command printed on the computer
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
