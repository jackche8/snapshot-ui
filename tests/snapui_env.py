"""「备份与找回」测试环境：在临时目录里搭一套假的 ZFS 数据集、快照目录、配置与报告。

不触碰真实的 /var/lib、/etc、/data。后端单元测试、浏览器测试与本地预览共用。
"""

from __future__ import annotations

import datetime
import json
import os
import shutil
import sys
import zlib
from pathlib import Path
from zoneinfo import ZoneInfo

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
sys.path.insert(0, str(TESTS_DIR))

import fakezfs  # noqa: E402

FAKEZFS_BIN = str(TESTS_DIR / "fakezfs.py")
FAKEZPOOL_BIN = str(TESTS_DIR / "fakezpool.py")
FAKEPKEXEC_BIN = str(TESTS_DIR / "fakepkexec.py")
FAKESYSTEMCTL_BIN = str(TESTS_DIR / "fakesystemctl.py")
FAKEXDG_BIN = str(TESTS_DIR / "fakexdgopen.py")
FAKEADMIN_BIN = str(TESTS_DIR / "fakeadmin.py")
GIB = 1024 ** 3
MIB = 1024 ** 2

# 假环境自己的时区：快照名里的时间、服务进程的 TZ、浏览器的时区都按它，与运行测试的机器的时区无关
ZONE = "America/Los_Angeles"
# 固定的“现在”：ZONE 时间 2026-12-12 22:37
NOW = 1797143820
H = 3600
OLD_MTIME = NOW - 3 * 86400
T_GONE_PROJECTS = NOW - 5 * H  # 两个项目在这之后被删除
T_GONE_AGENT = NOW - 2 * H  # 桌面上的 AGENT.PPWIKI.MD 在这之后被删除
T_MOD_NOTES = NOW - 3 * H  # notes.md 在这之后被修改
LONG_NAME = "二〇二六年第四季度项目复盘与下一阶段计划（含预算、排期、风险清单和所有附件说明）最终版-v3.md"


def stamp(t: int) -> str:
    """快照名里的时间：和 zfs-autosnap 一样写本地时间，这里的“本地”是假环境的 ZONE。"""
    return datetime.datetime.fromtimestamp(t, ZoneInfo(ZONE)).strftime("%Y%m%d-%H%M")


def iso(t: int) -> str:
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat()


def data_tree(t: int | None) -> dict:
    """t 为 None 表示现在的内容。值为字符串表示文件内容，(内容, mtime) 指定修改时间，dict 为文件夹。"""
    live = t is None
    t = NOW if live else t
    projects: dict = {
        "snapshot-ui": {"README.md": "# snapshot-ui\n", "app.py": "print('hi')\n"},
        "notes.md": ("新的笔记\n" * 20, T_MOD_NOTES) if t >= T_MOD_NOTES else ("旧笔记\n", OLD_MTIME),
    }
    if t < T_GONE_PROJECTS:
        projects["AccountHub"] = {"package.json": '{"name": "accounthub"}\n', "src": {"index.js": "export {}\n"}}
        projects["image-api"] = {"main.py": "app = None\n" * 40}
    if live:
        projects["new-after-snapshots.txt"] = "快照之后才新建\n"
    desktop: dict = {"todo.txt": "买牛奶\n"}
    if t < T_GONE_AGENT:
        desktop["AGENT.PPWIKI.MD"] = "# 说明\n" * 10
    return {"projects": projects, "desktop": desktop, "backup": {"README": "backup\n"}}


def home_tree(t: int | None) -> dict:
    live = t is None
    t = NOW if live else t
    docs: dict = {"报告.docx": "docx-bytes" * 100, LONG_NAME: "长文件名\n"}
    if t < T_GONE_PROJECTS:
        docs["计划.md"] = "计划\n"
    return {"spp": {"文档": docs, ".bashrc": "alias ll='ls -l'\n", "外部链接": ("@link", "/etc")}, "其他用户": {}}


def _mtime_for(names: list[str]) -> int:
    return OLD_MTIME + zlib.crc32("\0".join(sorted(names)).encode()) % 100000


def write_tree(base: Path, tree: dict) -> None:
    base.mkdir(parents=True, exist_ok=True)
    for name, val in tree.items():
        p = base / name
        if isinstance(val, dict):
            write_tree(p, val)
        elif isinstance(val, tuple) and val[0] == "@link":
            os.symlink(val[1], p)
        else:
            content, mtime = val if isinstance(val, tuple) else (val, OLD_MTIME)
            p.write_text(content, encoding="utf-8")
            os.utime(p, (mtime, mtime))
    # 文件夹的修改时间只由子项名单决定：内容相同的文件夹 mtime 相同，增删过子项则不同
    m = _mtime_for(list(tree))
    os.utime(base, (m, m))


class Env:
    def __init__(self, base: Path, now: int = NOW):
        self.base = Path(base)
        self.now = now
        self.fs = self.base / "fs"
        self.data = self.fs / "data"
        self.home = self.fs / "home"
        self.srv = self.fs / "srv"
        self.state = self.base / "zfs-state.json"
        self.config = self.base / "etc" / "config.json"
        self.status = self.base / "var" / "status.json"
        self.timers = self.base / "timers.json"
        self.restore = self.base / "restore"
        self.claude = self.base / "etc" / "claude-code" / "50-backup-guard.json"
        self.userhome = self.base / "userhome"
        self.pk_ctl = self.base / "pkexec-ctl.json"
        self.pk_log = self.base / "pkexec-log.jsonl"
        self.admin_ctl = self.base / "admin-ctl.json"
        self.admin_log = self.base / "admin-log.jsonl"
        self.xdg_log = self.base / "xdg-log.txt"
        self.snaps: dict[str, list[tuple[str, int]]] = {}

    # ---------- 搭建 ----------
    def build(self, frequent: int = 40, hourly: int = 24, daily: int = 3) -> "Env":
        st = fakezfs.init_state(str(self.state), pools={
            "rpool": {"capacity": 13, "size": 2027224563712, "allocated": 281237876736, "free": 1745986686976, "health": "ONLINE"},
        })
        fakezfs.add_dataset(st, "rpool/DATA", str(self.data))
        fakezfs.add_dataset(st, "rpool/USERDATA/home", str(self.home))
        fakezfs.add_dataset(st, "rpool/SRV", str(self.srv))
        write_tree(self.data, data_tree(None))
        write_tree(self.home, home_tree(None))
        (self.srv / "app").mkdir(parents=True)
        last = self.now - (self.now % 900)  # 最近一个整 15 分钟
        times = {
            "frequent": [last - i * 900 for i in range(frequent)],
            "hourly": [last - (last % 3600) - i * 3600 for i in range(hourly)],
            "daily": [last - i * 86400 - 6 * 3600 for i in range(daily)],
        }
        for ds, mp, tree_fn in (("rpool/DATA", self.data, data_tree), ("rpool/USERDATA/home", self.home, home_tree)):
            self.snaps[ds] = []
            for label, ts in times.items():
                for t in sorted(ts):
                    self._snap(st, ds, mp, f"auto-{label}-{stamp(t)}", t, tree_fn)
        self._snap(st, "rpool/USERDATA/home", self.home, "pre-move-20261211-1540", self.now - 31 * H, home_tree)
        fakezfs.save_state(str(self.state), st)
        self.write_config()
        self.write_timers()
        self.write_status()
        self.userhome.mkdir(parents=True, exist_ok=True)
        return self

    def _snap(self, st: dict, ds: str, mp: Path, name: str, t: int, tree_fn) -> None:
        fakezfs.add_snapshot(st, ds, name, t)
        write_tree(mp / ".zfs" / "snapshot" / name, tree_fn(t))
        self.snaps[ds].append((name, t))

    def write_config(self, dirs: list[str] | None = None, keep: dict | None = None, vault: dict | None = None) -> None:
        """vault 里没写 source_name 时补上 desktop。"""
        default_vault = {
            "dirs": [str(self.data / "projects"), str(self.data / "desktop"), str(self.data / "backup")],
            "exclude": [".pp/tmp/", "node_modules/", ".venv*/", "__pycache__/"], "dir_excludes": {},
            "keep_env": True, "respect_gitignore": True, "every_minutes": 20,
        }
        cfg = {
            "dirs": dirs or [str(self.data), str(self.home / "spp")],
            "keep": keep or {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
            "vault": {"source_name": "desktop", **(vault or default_vault)},
        }
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")

    def write_timers(self) -> None:
        nxt = self.now - (self.now % 900) + 900
        rows = [
            {"unit": "zfs-autosnap-frequent.timer", "next": nxt * 1_000_000},
            {"unit": "zfs-autosnap-hourly.timer", "next": (self.now - self.now % 3600 + 3600) * 1_000_000},
            {"unit": "zfs-autosnap-daily.timer", "next": (self.now + 4 * H) * 1_000_000},
            {"unit": "zfs-autosnap-weekly.timer", "next": (self.now + 30 * H) * 1_000_000},
        ]
        self.timers.write_text(json.dumps(rows), encoding="utf-8")

    def write_status(self, ok: bool = True) -> None:
        data = {"datasets_known": ["rpool/DATA", "rpool/USERDATA/home"]}
        for label in ("frequent", "hourly", "daily"):
            data[label] = {"last_run": iso(self.now - 420), "ok": ok, "errors": [] if ok else ["zfs snapshot failed: out of space"], "snapshots": {}}
        self.status.parent.mkdir(parents=True, exist_ok=True)
        self.status.write_text(json.dumps(data), encoding="utf-8")

    # ---------- 场景切换（服务运行中也可以改） ----------
    def zstate(self) -> dict:
        return fakezfs.load_state(str(self.state))

    def set_holds(self, mode: str) -> None:
        """mode: all / none / partial（只给 DATA 加锁）。"""
        st = self.zstate()
        for ds_name, ds in st["datasets"].items():
            for snap in ds["snapshots"]:
                held = mode == "all" or (mode == "partial" and ds_name == "rpool/DATA")
                snap["holds"] = {"autosnap": self.now} if held and snap["name"].startswith("auto-") else {}
        fakezfs.save_state(str(self.state), st)

    def shift_snapshots(self, seconds: int) -> None:
        """把所有快照的创建时间整体前移，用于模拟“自动快照已停止”。"""
        st = self.zstate()
        for ds in st["datasets"].values():
            for snap in ds["snapshots"]:
                snap["creation"] -= seconds
        fakezfs.save_state(str(self.state), st)

    def set_guard(self, claude: bool, codex: bool, agy: bool) -> None:
        """按真实安装的样子写三个工具的拦截配置：钩子调用本项目 guards/ 里的脚本，Codex 规则与 guards/ 中一致。"""
        script = PROJECT_ROOT / "guards" / "backup_guard.py"
        hook = json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": f"/usr/bin/python3 {script}"}]}]}})
        rules = (PROJECT_ROOT / "guards" / "backup-guard.rules").read_text(encoding="utf-8")
        targets = [
            (self.claude, claude, hook),
            (self.userhome / ".codex" / "rules" / "backup-guard.rules", codex, rules),
            (self.userhome / ".gemini" / "config" / "hooks.json", agy, json.dumps({"hooks": [{"command": f"python3 {script}"}]})),
        ]
        for path, on, content in targets:
            if on:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            elif path.exists():
                path.unlink()

    def add_vault_fixture(self) -> Path:
        """拖入用的项目目录（不在保险库里）：带依赖、虚拟环境、.gitignore 和大目录；大文件用稀疏文件，不占磁盘。"""
        root = self.data / "work" / "cc-relay"
        tree = {
            "README.md": "# cc-relay\n", ".gitignore": "logs/\n",
            "cc_relay": {"core": {"a.py": "x = 1\n" * 200}, "api": {"b.py": "y = 2\n" * 100}, "__pycache__": {"a.pyc": "x" * 4000}},
            "frontend": {"src": {"main.ts": "export {}\n" * 50}, "node_modules": {"react": {"index.js": "r" * 90000}}},
            ".venv-linux": {"bin": {"python": "py" * 3000}},
            "data": {"uploads": {}, "db": {}},
            "generated_images": {"2026-11": {}, "2026-12": {}},
            "logs": {"app.log": "log\n" * 500},
            "docs": {"guide.md": "# 指南\n" * 40},
        }
        write_tree(root, tree)
        for rel, size in (("data/uploads/big.bin", 2 * GIB + 300 * MIB), ("data/db/main.db", 160 * MIB),
                          ("generated_images/2026-11/batch.tar", 820 * MIB), ("generated_images/2026-12/batch.tar", 690 * MIB)):
            with open(root / rel, "wb") as fh:
                fh.truncate(size)
        # 桌面里给已有保险库目录 /data/desktop 准备几个子目录
        write_tree(self.data / "desktop" / "录屏", {"a.txt": "a\n"})
        with open(self.data / "desktop" / "录屏" / "rec.mkv", "wb") as fh:
            fh.truncate(3 * GIB)
        write_tree(self.data / "desktop" / "设计稿", {"导出": {"x.png": "p" * 9000}, "源文件": {"y.psd": "s" * 20000}})
        write_tree(self.data / "desktop" / "文档", {"z.md": "z\n"})
        return root

    def set_admin(self, **ctl) -> None:
        self.admin_ctl.write_text(json.dumps(ctl, ensure_ascii=False), encoding="utf-8")

    def set_pkexec(self, mode: str, error: str = "", **extra) -> None:
        self.pk_ctl.write_text(json.dumps({"mode": mode, "error": error, **extra}), encoding="utf-8")

    def pk_calls(self) -> list[dict]:
        if not self.pk_log.exists():
            return []
        return [json.loads(x) for x in self.pk_log.read_text(encoding="utf-8").splitlines() if x.strip()]

    def clear_restore(self) -> None:
        if self.restore.exists():
            shutil.rmtree(self.restore)

    # ---------- 运行参数 ----------
    def env(self) -> dict[str, str]:
        return {
            "ZFS_BIN": FAKEZFS_BIN,
            "ZPOOL_BIN": FAKEZPOOL_BIN,
            "SYSTEMCTL_BIN": FAKESYSTEMCTL_BIN,
            "PKEXEC_BIN": FAKEPKEXEC_BIN,
            "XDG_OPEN_BIN": FAKEXDG_BIN,
            "ZFS_AUTOSNAP_ADMIN": FAKEADMIN_BIN,
            "FAKE_ADMIN_CTL": str(self.admin_ctl),
            "FAKE_ADMIN_LOG": str(self.admin_log),
            "ZFS_VAULT_MANAGED": str(self.base / "etc" / "vault-managed.json"),
            "SNAPSHOT_UI_VAULT_ROOT": str(self.data),
            "ZFS_AUTOSNAP_CONFIG": str(self.config),
            "ZFS_AUTOSNAP_STATUS": str(self.status),
            "SNAPSHOT_UI_RESTORE_ROOT": str(self.restore),
            "SNAPSHOT_UI_CLAUDE_GUARD": str(self.claude),
            "SNAPSHOT_UI_NOW": str(self.now),
            "HOME": str(self.userhome),
            "FAKEZFS_STATE": str(self.state),
            "FAKEZFS_NOW": str(self.now),
            "FAKE_TIMERS": str(self.timers),
            "FAKE_PKEXEC_CTL": str(self.pk_ctl),
            "FAKE_PKEXEC_LOG": str(self.pk_log),
            "FAKE_XDG_LOG": str(self.xdg_log),
            "TZ": ZONE,
        }


def main() -> int:
    """手动预览：python3 tests/snapui_env.py <目录> <端口>，搭好环境后启动服务。"""
    import subprocess

    base, port = Path(sys.argv[1]), sys.argv[2]
    if base.exists():
        print(f"{base} 已存在，请换一个新目录", file=sys.stderr)
        return 2
    env = Env(base).build()
    env.set_holds("partial")
    env.set_guard(True, False, True)
    run_env = {**os.environ, **env.env()}
    return subprocess.call(["/usr/bin/python3", "-I", str(PROJECT_ROOT / "snapshot_ui"), "serve", "--port", port], env=run_env)


if __name__ == "__main__":
    sys.exit(main())
