# 本机 ZFS 快照与 PVE LXC 代码保险库 — 系统安装、恢复与回退手册

> **注意**：本文档仅供管理员（主管）审查后手动执行。请严格按「四、安装顺序」分步执行，**在完成指纹核对、手动试跑和恢复验收前不要启用定时器**。

## 一、架构与交付文件清单

```text
本机 (10.0.0.176)
  ├── zfs-autosnap + zfs-autosnap-admin（本机整集快照，可信 dir_datasets 仅由 admin 写入）
  ├── zfs-vault-agent（zfsbackup 受限账号：仅 config / report，带 request_nonce）
  └── root 专用密钥：command="/usr/bin/rrsync -ro /data",from="<CT_IP>",restrict
        │
        ▼ (SSH 只读拉取)
PVE 非特权 LXC 容器 code-vault-sync (<CT_IP>，容器内普通用户 vaultsync，无 ZFS 工具)
  ├── /usr/local/sbin/code-vault-sync + code_vault_common.py（每 5 分钟 timer）
  ├── 写 /mirror（mp0 → 宿主机 /vault/desktop-code，读写）
  ├── 写 /state/sync-result.json（mp1 → 宿主机 /var/lib/code-vault/ct/state，读写，≤256KB）
  └── 读 /hoststatus/host-status.json（mp2 → 宿主机 /var/lib/code-vault/ct/hoststatus，只读）
        │
        ▼ (宿主机只读一个受限 JSON，零网络访问)
PVE 宿主机 (10.0.0.5，root，PrivateNetwork=yes)
  ├── /usr/local/sbin/code-vault-snap + code_vault_common.py（每 5 分钟 timer）
  ├── 校验 zfs_admin_snapshot == 0、挂载/配额/thinpool、sync-result.json schema
  ├── 仅在有新 run_id 且距上次快照 ≥ min_interval_minutes(10) 时拍 ZFS 快照并加 vault 锁
  ├── 清理仅在本轮成功拍出新快照后执行（本机关机/unreachable 期间不拍不删）
  └── 保留策略：最近 keep_all_days(保底 7) 天全留；超出后在 keep_daily_days(保底 30) 天内按宿主机日历日留每日最后一个；最新快照永留
```

### 1. 本机（桌面主机，默认 `10.0.0.176`）

| 仓库路径 | 安装目标路径 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- | --- |
| `system/zfs-autosnap` | `/usr/local/sbin/zfs-autosnap` | `root:root` | `0755` | 本机自动快照脚本（只读 `config.json` 可信映射） |
| `system/zfs-autosnap-admin` | `/usr/local/sbin/zfs-autosnap-admin` | `root:root` | `0755` | 配置助手（写命令需 `pkexec` root；`vault-check-dir` / `vault-preview` 无需 root） |
| `system/org.ppbox.zfs-autosnap.policy` | `/usr/share/polkit-1/actions/org.ppbox.zfs-autosnap.policy` | `root:root` | `0644` | Polkit 策略（`auth_admin`，无 keep） |
| `system/zfs-vault-agent` | `/usr/local/sbin/zfs-vault-agent` | `root:root` | `0755` | `zfsbackup` 的 SSH forced command（仅 `config` / `report`） |

本机运行时目录与文件：

| 路径 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- |
| `/etc/zfs-autosnap/config.json` | `root:root` | `0644` | 本机快照、可信 `dir_datasets` 映射与 `vault` 配置（`zfsbackup` 只读） |
| `/var/lib/zfs-autosnap/status.json` | `root:root` | `0644` | `zfs-autosnap` 运行状态（不存可信映射） |
| `/var/lib/zfs-autosnap/vault` | `zfsbackup:zfsbackup` | `0755` | 保险库回传报告目录 |
| `/var/lib/zfs-autosnap/vault/vault.json` | `zfsbackup:zfsbackup` | `0644` | `zfs-vault-agent report` 原子写入的保险库报告 |
| `/var/lib/zfs-autosnap/vault-request` | `spp:spp` | `0755` | 免密码立即备份请求目录（桌面用户原子写入 `request` nonce，≤64 字节，`zfsbackup` 只读） |

### 2. PVE 宿主机（离线快照端，无任何连接本机的 SSH 密钥）

| 仓库路径 | 安装目标路径 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- | --- |
| `system/code_vault_common.py` | `/usr/local/sbin/code_vault_common.py` | `root:root` | `0644` | 宿主机与容器共用的校验函数、契约 schema 与受限子进程封装 |
| `system/code-vault-snap` | `/usr/local/sbin/code-vault-snap` | `root:root` | `0755` | 离线读 `sync-result.json`、核验 ZFS、拍快照、加锁、清理并写 `host-status.json` |
| `system/code-vault-snap.service` | `/etc/systemd/system/code-vault-snap.service` | `root:root` | `0644` | `PrivateNetwork=yes`、`MemoryMax=256M`、`TasksMax=32` |
| `system/code-vault-snap.timer` | `/etc/systemd/system/code-vault-snap.timer` | `root:root` | `0644` | `OnCalendar=*:0/5`、`Persistent=true` |

宿主机运行时目录与文件：

| 路径 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- |
| `/vault/desktop-code` | `101000:101000` | `0755` | 数据集 `vault/desktop-code` 挂载点（`quota=180G,snapdir=hidden`），映射给容器 `mp0 -> /mirror` |
| `/var/lib/code-vault/ct/state` | `101000:101000` | `0755` | 映射给容器 `mp1 -> /state`（读写），宿主机只读其中 `sync-result.json` |
| `/var/lib/code-vault/ct/hoststatus` | `root:root` | `0755` | 映射给容器 `mp2 -> /hoststatus`（**只读**），宿主机原子写入 `host-status.json` |
| `/var/lib/code-vault/host-state.json` | `root:root` | `0644` | 宿主机私有权威状态（容器不可见；回退时务必保留） |
| `/etc/code-vault/snap.json` | `root:root` | `0644` | 宿主机配置（保底天数、`min_interval_minutes` 与空间阈值） |

### 3. LXC 容器 `code-vault-sync`（非特权容器，占位 IP `<CT_IP>`）

| 仓库路径 | 容器内安装路径 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- | --- |
| `system/code_vault_common.py` | `/usr/local/sbin/code_vault_common.py` | `root:root` | `0644` | 与宿主机同一份共享校验模块 |
| `system/code-vault-sync` | `/usr/local/sbin/code-vault-sync` | `root:root` | `0755` | 以 `vaultsync` 拉取代码、写 `/state/sync-result.json` 并合并 `/hoststatus/host-status.json` 汇报本机 |
| `system/code-vault-sync.service` | `/etc/systemd/system/code-vault-sync.service` | `root:root` | `0644` | `User=vaultsync`、`MemoryMax=512M`、`TasksMax=64`、`NoNewPrivileges=yes` |
| `system/code-vault-sync.timer` | `/etc/systemd/system/code-vault-sync.timer` | `root:root` | `0644` | `OnCalendar=*:0/5`、`Persistent=true` |

容器内配置与密钥（均由 `vaultsync`，UID/GID `1000:1000` → 宿主机 `101000:101000` 持有）：
- `/etc/code-vault/sync.json`（`root:root`, `0644`）
- `/var/lib/vaultsync/.ssh/code_vault_pull`（`vaultsync:vaultsync`, `0600`）
- `/var/lib/vaultsync/.ssh/code_vault_report`（`vaultsync:vaultsync`, `0600`）
- `/var/lib/vaultsync/.ssh/known_hosts`（`vaultsync:vaultsync`, `0644`）

---

## 二、为什么不修改全局 `PermitRootLogin`

- **不要修改本机 `/etc/ssh/sshd_config` 的全局 `PermitRootLogin`**（保持系统默认 `prohibit-password` 即可）。
- 原因：
  1. 修改全局 `PermitRootLogin` 可能锁死管理员已有的其他 root 密钥登录通道或放开密码登录。
  2. OpenSSH 对 `authorized_keys` 中每把公钥独立生效选项：拉取公钥绑定 `command="/usr/bin/rrsync -ro /data",from="<CT_IP>",restrict`，已将该公钥严格限定为只能从 LXC 容器 `<CT_IP>` 执行只读 `/data` 的 `rrsync`，并关闭转发/PTY/user-rc；宿主机不再持有任何连接本机的私钥。
  3. 确认 `/etc/ssh/sshd_config` 未开启 `PermitUserEnvironment`（默认 `no`），如配置了 `AllowUsers` 需允许 `root` 与 `zfsbackup`。

> **关于 `--no-protect-args`**：已在本机运行 `dpkg -L rsync | grep rrsync` 确认路径为 `/usr/bin/rrsync`。`/usr/bin/rrsync` 默认禁用 `-s`（`--protect-args`），因此 `code-vault-sync` 显式使用 `--no-protect-args`。

---

## 三、安装前人工确认清单

1. 确定 LXC 容器 ID（下文以 `<CTID>` 例如 `120` 为例）、静态 IP `<CT_IP>`、网关 `<GW_IP>` 与本机 IP `10.0.0.176`。
2. 确认 PVE `lvs pve/data` 剩余数据空间与元数据空间明显低于 90%，且已下载 Debian 12/13 LXC 模板（`pveam available --section system`）。
3. 确认 PVE 宿主机 `cat /sys/module/zfs/parameters/zfs_admin_snapshot` 输出为 `0`（防止容器内通过 `.zfs/snapshot` 执行 `rmdir` 删除快照）。
4. 独立获取本机 SSH 主机指纹用于第二步比对：`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`。

---

## 四、严格安装顺序

> 必须按 **步骤 1（宿主机 + LXC + 本机全部配完，不启 timer） → 步骤 2（独立核对 SSH 指纹） → 步骤 3（手动试跑与恢复验收） → 步骤 4（最后启用 timer）** 顺序执行。

### 步骤 1A：PVE 宿主机配置（暂不启用 timer）

```bash
# 1) 检查 zfs_admin_snapshot 必须为 0（并写入 modprobe 配置防重启漂移）
cat /sys/module/zfs/parameters/zfs_admin_snapshot
# 预期输出: 0
grep -qs 'zfs_admin_snapshot=0' /etc/modprobe.d/zfs.conf || \
  echo 'options zfs zfs_admin_snapshot=0' >> /etc/modprobe.d/zfs.conf

# 2) 创建 thin LV、ZFS 池与带配额且 snapdir=hidden 的数据集
lvs pve/data
lvcreate -V 200G -T pve/data -n vault-zfs
zpool create -o ashift=12 -O compression=lz4 -O atime=off -O mountpoint=none \
  vault /dev/pve/vault-zfs
zfs create -o mountpoint=/vault/desktop-code -o quota=180G -o snapdir=hidden \
  vault/desktop-code

# 3) 创建宿主机侧目录，并将容器可写挂载点属主设为非特权容器 UID/GID 1000 映射后的 101000:101000
install -d -o root -g root -m 0755 /etc/code-vault /var/lib/code-vault /var/lib/code-vault/ct
install -d -o 101000 -g 101000 -m 0755 /var/lib/code-vault/ct/state
install -d -o root -g root -m 0755 /var/lib/code-vault/ct/hoststatus
chown 101000:101000 /vault/desktop-code
chmod 0755 /vault/desktop-code

# 4) 安装宿主机离线快照程序与 unit（暂不启 timer！）
install -o root -g root -m 0644 system/code_vault_common.py /usr/local/sbin/code_vault_common.py
install -o root -g root -m 0755 system/code-vault-snap /usr/local/sbin/code-vault-snap

cat <<'EOF' > /etc/code-vault/snap.json
{
  "dataset": "vault/desktop-code",
  "mountpoint": "/vault/desktop-code",
  "thinpool": "pve/data",
  "thinpool_stop_percent": 90,
  "pool_stop_percent": 95,
  "quota_stop_percent": 95,
  "keep_all_days": 7,
  "keep_daily_days_floor": 30,
  "min_interval_minutes": 10,
  "sync_result_path": "/var/lib/code-vault/ct/state/sync-result.json",
  "host_status_path": "/var/lib/code-vault/ct/hoststatus/host-status.json",
  "state_path": "/var/lib/code-vault/host-state.json"
}
EOF
chown root:root /etc/code-vault/snap.json
chmod 0644 /etc/code-vault/snap.json

install -o root -g root -m 0644 system/code-vault-snap.service /etc/systemd/system/code-vault-snap.service
install -o root -g root -m 0644 system/code-vault-snap.timer /etc/systemd/system/code-vault-snap.timer
systemctl daemon-reload
```

### 步骤 1B：在 PVE 创建并配置非特权 LXC 容器 `code-vault-sync`

```bash
# 在 PVE 宿主机执行：替换 <CTID>、<DEBIAN_TEMPLATE>、<CT_IP>、<GW_IP>
CTID=120
TEMPLATE="local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst"

pct create "${CTID}" "${TEMPLATE}" \
  --hostname code-vault-sync \
  --unprivileged 1 \
  --cores 1 \
  --memory 512 \
  --swap 256 \
  --rootfs local-lvm:4 \
  --net0 "name=eth0,bridge=vmbr0,ip=<CT_IP>/24,gw=<GW_IP>" \
  --features nesting=0 \
  --onboot 1

# 挂载 3 个 bind mount（mp2 必须只读 ro=1！）
pct set "${CTID}" -mp0 /vault/desktop-code,mp=/mirror
pct set "${CTID}" -mp1 /var/lib/code-vault/ct/state,mp=/state
pct set "${CTID}" -mp2 /var/lib/code-vault/ct/hoststatus,mp=/hoststatus,ro=1

pct start "${CTID}"

# 拷贝程序与 unit 到容器内
pct push "${CTID}" system/code_vault_common.py /usr/local/sbin/code_vault_common.py --perms 0644
pct push "${CTID}" system/code-vault-sync /usr/local/sbin/code-vault-sync --perms 0755
pct push "${CTID}" system/code-vault-sync.service /etc/systemd/system/code-vault-sync.service --perms 0644
pct push "${CTID}" system/code-vault-sync.timer /etc/systemd/system/code-vault-sync.timer --perms 0644

# 进入容器安装依赖、创建固定 UID/GID 1000 的 vaultsync、生成两把密钥与配置（暂不启 timer！）
pct exec "${CTID}" -- bash -euo pipefail -c '
apt-get update
apt-get install -y --no-install-recommends rsync openssh-client python3 ca-certificates

groupadd -g 1000 vaultsync
useradd -u 1000 -g 1000 --create-home --home-dir /var/lib/vaultsync \
  --shell /usr/sbin/nologin --comment "Unprivileged code-vault sync user" vaultsync
id vaultsync  # 确认 uid=1000(vaultsync) gid=1000(vaultsync)，对应宿主机 101000:101000

install -d -o vaultsync -g vaultsync -m 0700 /var/lib/vaultsync/.ssh
su -s /bin/sh vaultsync -c "ssh-keygen -t ed25519 -N \"\" -f /var/lib/vaultsync/.ssh/code_vault_pull -C \"code-vault-pull@ct\""
su -s /bin/sh vaultsync -c "ssh-keygen -t ed25519 -N \"\" -f /var/lib/vaultsync/.ssh/code_vault_report -C \"code-vault-report@ct\""

install -d -o root -g root -m 0755 /etc/code-vault
cat <<EOF > /etc/code-vault/sync.json
{
  "source": "root@10.0.0.176",
  "pull_key": "/var/lib/vaultsync/.ssh/code_vault_pull",
  "report_target": "zfsbackup@10.0.0.176",
  "report_key": "/var/lib/vaultsync/.ssh/code_vault_report",
  "mirror_dir": "/mirror",
  "state_dir": "/state",
  "hoststatus_dir": "/hoststatus",
  "delete_alert_min": 20,
  "delete_alert_ratio": 0.10,
  "rsync_timeout": 300,
  "max_delete_ratio": 0.2,
  "ssh_connect_timeout": 15
}
EOF
chown root:root /etc/code-vault/sync.json
chmod 0644 /etc/code-vault/sync.json
systemctl daemon-reload

echo "=== PULL PUBKEY (配置到本机 /root/.ssh/authorized_keys，from=<CT_IP>) ==="
cat /var/lib/vaultsync/.ssh/code_vault_pull.pub
echo "=== AGENT PUBKEY (配置到本机 /var/lib/zfsbackup/.ssh/authorized_keys，from=<CT_IP>) ==="
cat /var/lib/vaultsync/.ssh/code_vault_report.pub
'
```

### 步骤 1C：本机配置

```bash
# 1) 备份旧脚本并安装新文件
cp -a /usr/local/sbin/zfs-autosnap /usr/local/sbin/zfs-autosnap.orig
install -o root -g root -m 0755 system/zfs-autosnap /usr/local/sbin/zfs-autosnap
install -o root -g root -m 0755 system/zfs-autosnap-admin /usr/local/sbin/zfs-autosnap-admin
install -o root -g root -m 0755 system/zfs-vault-agent /usr/local/sbin/zfs-vault-agent
install -o root -g root -m 0644 system/org.ppbox.zfs-autosnap.policy \
  /usr/share/polkit-1/actions/org.ppbox.zfs-autosnap.policy

# 2) 初始化配置与状态目录
install -d -o root -g root -m 0755 /etc/zfs-autosnap /var/lib/zfs-autosnap
cat <<'EOF' > /etc/zfs-autosnap/config.json
{
  "dirs": [
    "/data",
    "/home/spp"
  ],
  "keep": {
    "frequent": 96,
    "hourly": 48,
    "daily": 90,
    "weekly": 52
  },
  "retired": {},
  "vault": {
    "dirs": [
      "/data/projects",
      "/data/desktop",
      "/data/backup"
    ],
    "exclude": [
      ".pp/tmp/",
      "node_modules/",
      ".venv*/",
      "venv/",
      "__pycache__/",
      ".pytest_cache/",
      ".mypy_cache/",
      ".ruff_cache/",
      ".gradle/",
      ".next/",
      ".turbo/",
      ".cache/"
    ],
    "dir_excludes": {},
    "keep_env": true,
    "respect_gitignore": true,
    "every_minutes": 20,
    "keep_all_days": 7,
    "keep_daily_days": 30
  }
}
EOF
chown root:root /etc/zfs-autosnap/config.json
chmod 0644 /etc/zfs-autosnap/config.json

# 2b) 写入本机可信「目录 -> 数据集」映射
/usr/local/sbin/zfs-autosnap-admin seed-map

# 3) 创建受限用户 zfsbackup（无 sudo、锁密码）与目录
useradd --system --create-home --home-dir /var/lib/zfsbackup \
  --shell /bin/sh --comment "Restricted ZFS vault config/report agent" zfsbackup
passwd -l zfsbackup
install -d -o zfsbackup -g zfsbackup -m 0755 /var/lib/zfs-autosnap/vault
install -d -o spp -g spp -m 0755 /var/lib/zfs-autosnap/vault-request

# 4) 配置 zfsbackup 授权（from="<CT_IP>"，带唯一标记 # snapshot-ui:code-vault）
install -d -o zfsbackup -g zfsbackup -m 0700 /var/lib/zfsbackup/.ssh
cat <<'EOF' > /var/lib/zfsbackup/.ssh/authorized_keys
from="<CT_IP>",command="/usr/local/sbin/zfs-vault-agent",no-pty,no-port-forwarding,no-agent-forwarding,no-X11-forwarding,restrict <粘贴容器 code_vault_report.pub 整行> # snapshot-ui:code-vault
EOF
chown zfsbackup:zfsbackup /var/lib/zfsbackup/.ssh/authorized_keys
chmod 0600 /var/lib/zfsbackup/.ssh/authorized_keys

# 5) 配置 root 专用只读 /data 拉取授权（from="<CT_IP>"，不修改全局 PermitRootLogin）
install -d -o root -g root -m 0700 /root/.ssh
if [[ -f /root/.ssh/authorized_keys ]]; then
  cp -a /root/.ssh/authorized_keys "/root/.ssh/authorized_keys.bak.$(date +%Y%m%d-%H%M%S)"
fi
touch /root/.ssh/authorized_keys
chmod 0600 /root/.ssh/authorized_keys
cat <<'EOF' >> /root/.ssh/authorized_keys
command="/usr/bin/rrsync -ro /data",from="<CT_IP>",restrict <粘贴容器 code_vault_pull.pub 整行> # snapshot-ui:code-vault
EOF
```

### 步骤 2：独立核对 SSH 主机指纹（仅在容器内写入 known_hosts）

1. **在本机**打印本机 ED25519 主机指纹：
   ```bash
   ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
   ```
2. **在容器内**抓取并**人工逐字核对与本机完全一致**后再写入 `/var/lib/vaultsync/.ssh/known_hosts`：
   ```bash
   pct exec "${CTID}" -- bash -euo pipefail -c '
   ssh-keyscan -t ed25519 10.0.0.176 > /tmp/desktop_hostkey.pub
   ssh-keygen -lf /tmp/desktop_hostkey.pub
   # 确认 SHA256 指纹与本机完全一致后执行：
   cat /tmp/desktop_hostkey.pub >> /var/lib/vaultsync/.ssh/known_hosts
   chown vaultsync:vaultsync /var/lib/vaultsync/.ssh/known_hosts
   chmod 0644 /var/lib/vaultsync/.ssh/known_hosts
   rm -f /tmp/desktop_hostkey.pub
   '
   ```

### 步骤 3：手动试跑一次并完成恢复验收

1. **在本机**试跑 `zfs-autosnap` 与只读 `vault-check-dir` / `vault-preview`：
   ```bash
   /usr/local/sbin/zfs-autosnap hourly
   cat /var/lib/zfs-autosnap/status.json
   /usr/local/sbin/zfs-autosnap-admin vault-preview /data/projects --depth 2
   ```
2. **在容器内**以 `vaultsync` 测试 `zfs-vault-agent` 并手动运行一次 `code-vault-sync`：
   ```bash
   pct exec "${CTID}" -- su -s /bin/sh vaultsync -c '
   ssh -i /var/lib/vaultsync/.ssh/code_vault_report -o BatchMode=yes zfsbackup@10.0.0.176 config
   ssh -i /var/lib/vaultsync/.ssh/code_vault_report -o BatchMode=yes zfsbackup@10.0.0.176 id; echo "expect_rc2=$?"
   /usr/local/sbin/code-vault-sync
   cat /state/sync-result.json
   '
   ```
3. **在 PVE 宿主机**手动运行一次 `code-vault-snap`，核对快照、锁与 `host-status.json`：
   ```bash
   /usr/local/sbin/code-vault-snap
   zfs list -t snapshot -o name,creation,createtxg,guid -s createtxg -d 1 vault/desktop-code
   zfs holds -H "$(zfs list -H -t snapshot -o name -s createtxg -d 1 vault/desktop-code | tail -n 1)"
   cat /var/lib/code-vault/ct/hoststatus/host-status.json
   ```
4. **在容器内**再次运行一次汇报或等下一轮，核对本机 `/var/lib/zfs-autosnap/vault/vault.json` 中 `ok: true` 且包含 `snapshots` 与 `host`。
5. **执行一次恢复验收**：按「五、从宿主机 `.zfs/snapshot` 手动找回文件」演练恢复一个小目录到本机 `/data/restore/vault-<快照名>/`，核对无误后清理该恢复演练目录。

### 步骤 4：最后启用两端定时器

```bash
# 在 PVE 宿主机启用宿主机快照 timer
systemctl enable --now code-vault-snap.timer
systemctl list-timers code-vault-snap.timer

# 在 LXC 容器内启用拉取 timer
pct exec "${CTID}" -- systemctl enable --now code-vault-sync.timer
pct exec "${CTID}" -- systemctl list-timers code-vault-sync.timer
```

---

## 五、从宿主机 `.zfs/snapshot` 手动找回文件

> **安全原则**：在 **PVE 宿主机**直接读取只读快照目录（不要从容器内推回），且不要直接覆盖本机现网目录；恢复前先确认目标目录不是指向外部的符号链接。

1. **在 PVE 宿主机**查看快照并检查符号链接：
   ```bash
   zfs list -t snapshot -o name,creation,createtxg,guid -s createtxg -d 1 vault/desktop-code

   SNAP="code-20261213-000000"
   SRC_SUB="/vault/desktop-code/.zfs/snapshot/${SNAP}/data/projects/my-project"

   test ! -L "/vault/desktop-code/.zfs/snapshot/${SNAP}/data"
   test ! -L "/vault/desktop-code/.zfs/snapshot/${SNAP}/data/projects"
   test ! -L "${SRC_SUB}"
   test -d "${SRC_SUB}"
   find "${SRC_SUB}" -type l -ls
   ```
2. **在本机**创建完整隔离恢复目录：
   ```bash
   SNAP="code-20261213-000000"
   mkdir -p "/data/restore/vault-${SNAP}/data/projects/my-project"
   ```
3. **在 PVE 宿主机**使用管理员交互 SSH 会话（非自动化密钥）推回本机恢复目录（**不加 `--delete`**）：
   ```bash
   rsync -rlptD --info=progress2 \
     "${SRC_SUB}/" \
     "spp@10.0.0.176:/data/restore/vault-${SNAP}/data/projects/my-project/"
   ```
4. **在本机**核对 `/data/restore/vault-${SNAP}/data/projects/my-project/` 内容无误后再手动迁回业务目录。

---

## 六、回退步骤

> **重要约束**：
> - 先停止容器、宿主机和本机定时器再操作；
> - 专用账号 `zfsbackup` 直接用 `userdel -r zfsbackup` 整体移除，不在低权限 `.ssh` 目录中以 root 编辑文件；
> - `/root/.ssh/authorized_keys` 在 `/root/.ssh` 内拒绝符号链接并用 `mktemp` 处理；
> - **保留宿主机 `/var/lib/code-vault/host-state.json`** 与 ZFS 快照，不要批量释放锁，也不要吞错（禁止 `|| true`）。

### 1. 先停止定时器

```bash
# 在 PVE 宿主机：
systemctl disable --now code-vault-snap.timer
pct exec "${CTID}" -- systemctl disable --now code-vault-sync.timer
```

若本机也要回退到旧版 bash `zfs-autosnap`，先暂停本机定时器：
```bash
systemctl stop zfs-autosnap-frequent.timer zfs-autosnap-hourly.timer zfs-autosnap-daily.timer zfs-autosnap-weekly.timer
```

### 2. 本机回退授权与脚本

```bash
# 1) 整体移除专用账号 zfsbackup 及其家目录（自动撤销其 authorized_keys）
if id zfsbackup >/dev/null 2>&1; then
  userdel -r zfsbackup
fi

# 2) 在 /root/.ssh 内安全备份并移除 root 的标记授权行（拒绝符号链接，使用 mktemp，禁止 || true）
# BEGIN remove_root_marked_auth_lines
remove_root_marked_auth_lines() {
  local auth_file="${1:-/root/.ssh/authorized_keys}"
  local auth_dir
  local tag_re=' # snapshot-ui:code-vault$'
  local ts bak tmp orig_lines match_lines new_lines rc

  auth_dir="$(dirname "$auth_file")"
  if [[ -L "$auth_dir" || ! -d "$auth_dir" ]]; then
    echo "ERROR: ssh directory is missing or a symlink: ${auth_dir}" >&2
    return 1
  fi
  if [[ -L "$auth_file" ]]; then
    echo "ERROR: refusing to operate on symlink: ${auth_file}" >&2
    return 1
  fi
  [[ -f "$auth_file" ]] || return 0

  ts="$(date +%Y%m%d-%H%M%S)"
  bak="$(mktemp "${auth_dir}/authorized_keys.pre-rollback.${ts}.XXXXXX")"
  cp -p -- "$auth_file" "$bak"
  cmp -s "$auth_file" "$bak" || {
    rm -f -- "$bak"
    echo "ERROR: backup verification failed for ${auth_file}" >&2
    return 1
  }

  set +e
  match_lines="$(grep -Ec "$tag_re" "$bak")"
  rc=$?
  set -e
  if [[ "$rc" -gt 1 ]]; then
    echo "ERROR: grep count failed (rc=${rc}) for ${bak}; aborting" >&2
    return 1
  fi
  if [[ "$rc" -eq 1 || "$match_lines" -eq 0 ]]; then
    echo "INFO: no matching lines in ${auth_file}; left unchanged"
    return 0
  fi

  tmp="$(mktemp "${auth_dir}/.authorized_keys.new.XXXXXX")"
  set +e
  grep -Ev "$tag_re" "$bak" > "$tmp"
  rc=$?
  set -e
  if [[ "$rc" -gt 1 ]]; then
    rm -f -- "$tmp"
    echo "ERROR: grep filter failed (rc=${rc}) for ${bak}; aborting without mv" >&2
    return 1
  fi

  orig_lines="$(wc -l < "$bak")"
  new_lines="$(wc -l < "$tmp")"
  if [[ ! -s "$tmp" ]]; then
    rm -f -- "$tmp"
    echo "ERROR: filtered ${auth_file} would be empty (orig=${orig_lines}, matched=${match_lines}); refusing mv (inspect ${bak})" >&2
    return 1
  fi
  if [[ "$new_lines" -ne $(( orig_lines - match_lines )) ]]; then
    rm -f -- "$tmp"
    echo "ERROR: line count mismatch for ${auth_file} (orig=${orig_lines}, matched=${match_lines}, new=${new_lines}); aborting" >&2
    return 1
  fi

  chmod --reference="$bak" -- "$tmp"
  if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    chown --reference="$bak" -- "$tmp"
  fi
  mv -f -- "$tmp" "$auth_file"
}
# END remove_root_marked_auth_lines

remove_root_marked_auth_lines /root/.ssh/authorized_keys

# 3) 如需恢复旧版 bash zfs-autosnap 并移除新脚本
cp -a /usr/local/sbin/zfs-autosnap.orig /usr/local/sbin/zfs-autosnap
chmod 0755 /usr/local/sbin/zfs-autosnap
rm -f /usr/local/sbin/zfs-autosnap-admin \
      /usr/local/sbin/zfs-vault-agent \
      /usr/share/polkit-1/actions/org.ppbox.zfs-autosnap.policy

# 4) 检查本机带锁快照（仅查看，不批量解锁）
zfs list -H -t snapshot -o name -d 1 rpool/DATA rpool/USERDATA/home_j9vkcm | while read -r s; do
  zfs holds -H "$s"
done

# 5) 恢复本机定时器
systemctl start zfs-autosnap-frequent.timer zfs-autosnap-hourly.timer zfs-autosnap-daily.timer zfs-autosnap-weekly.timer
```

### 3. PVE 宿主机与容器回退（保留 `host-state.json` 与保险库快照）

```bash
# 停机并按需销毁容器（bind mount 的宿主机目录与 ZFS 数据集不受影响）
pct stop "${CTID}"
# 如确认不再需要容器可再手动执行：pct destroy "${CTID}"

# 移除宿主机程序与 unit（保留 /var/lib/code-vault/host-state.json 与 /vault/desktop-code）
rm -f /etc/systemd/system/code-vault-snap.timer \
      /etc/systemd/system/code-vault-snap.service \
      /usr/local/sbin/code-vault-snap \
      /usr/local/sbin/code_vault_common.py
systemctl daemon-reload
```
