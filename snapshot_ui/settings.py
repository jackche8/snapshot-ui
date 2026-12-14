"""运行参数：外部命令与数据文件路径。默认指向真实系统，测试通过环境变量改到临时目录。"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field


def _bin(env: str, name: str, fallbacks: tuple[str, ...]) -> str:
    override = os.environ.get(env)
    if override:
        return override
    found = shutil.which(name)
    if found:
        return found
    for path in fallbacks:
        if os.path.exists(path):
            return path
    return name


@dataclass
class Settings:
    zfs: str = field(default_factory=lambda: _bin("ZFS_BIN", "zfs", ("/usr/sbin/zfs", "/sbin/zfs")))
    zpool: str = field(default_factory=lambda: _bin("ZPOOL_BIN", "zpool", ("/usr/sbin/zpool", "/sbin/zpool")))
    systemctl: str = field(default_factory=lambda: _bin("SYSTEMCTL_BIN", "systemctl", ("/usr/bin/systemctl",)))
    pkexec: str = field(default_factory=lambda: _bin("PKEXEC_BIN", "pkexec", ("/usr/bin/pkexec",)))
    xdg_open: str = field(default_factory=lambda: _bin("XDG_OPEN_BIN", "xdg-open", ("/usr/bin/xdg-open",)))
    admin: str = field(default_factory=lambda: os.environ.get("ZFS_AUTOSNAP_ADMIN", "/usr/local/sbin/zfs-autosnap-admin"))
    config_path: str = field(default_factory=lambda: os.environ.get("ZFS_AUTOSNAP_CONFIG", "/etc/zfs-autosnap/config.json"))
    status_path: str = field(default_factory=lambda: os.environ.get("ZFS_AUTOSNAP_STATUS", "/var/lib/zfs-autosnap/status.json"))
    vault_path: str = field(default_factory=lambda: os.environ.get("ZFS_VAULT_REPORT", "/var/lib/zfs-autosnap/vault/vault.json"))
    vault_request_dir: str = field(
        default_factory=lambda: os.environ.get("ZFS_VAULT_REQUEST_DIR", "/var/lib/zfs-autosnap/vault-request")
    )
    # 加入命令写下的标记：有它表示保险库目录改由 PVE 页面管理（内容是页面地址）
    vault_managed_path: str = field(
        default_factory=lambda: os.environ.get("ZFS_VAULT_MANAGED", "/etc/zfs-autosnap/vault-managed.json")
    )
    # PVE 保险库页面的地址，部署时写进用户服务；标记文件里有可用的地址时以标记为准
    pve_url: str = field(default_factory=lambda: os.environ.get("SNAPSHOT_UI_PVE_URL", ""))
    # 拖入文件夹时在这里找候选位置；为空时用配置里 vault.root（admin 的默认值 /data）
    vault_root: str = field(default_factory=lambda: os.environ.get("SNAPSHOT_UI_VAULT_ROOT", ""))
    restore_root: str = field(default_factory=lambda: os.environ.get("SNAPSHOT_UI_RESTORE_ROOT", "/data/restore"))
    claude_guard: str = field(
        default_factory=lambda: os.environ.get(
            "SNAPSHOT_UI_CLAUDE_GUARD", "/etc/claude-code/managed-settings.d/50-backup-guard.json"
        )
    )
    home: str = field(default_factory=lambda: os.environ.get("HOME") or os.path.expanduser("~"))
    # 用于测试固定“现在”；正式运行为 None
    now: float | None = field(
        default_factory=lambda: float(os.environ["SNAPSHOT_UI_NOW"]) if os.environ.get("SNAPSHOT_UI_NOW") else None
    )
    # 规则常量
    stale_seconds: int = 20 * 60
    vault_max_age: int = 3 * 3600
    # 递归扫描上限
    scan_max_dirs: int = field(default_factory=lambda: int(os.environ.get("SNAPSHOT_UI_SCAN_MAX_DIRS", "20000")))
    scan_max_seconds: float = field(default_factory=lambda: float(os.environ.get("SNAPSHOT_UI_SCAN_MAX_SECONDS", "8")))
    scan_max_results: int = 2000

    @property
    def codex_rules(self) -> str:
        return os.path.join(self.home, ".codex", "rules", "backup-guard.rules")

    @property
    def gemini_hooks(self) -> str:
        return os.path.join(self.home, ".gemini", "config", "hooks.json")
