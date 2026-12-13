# 本机 ZFS 快照与 PVE 代码保险库拉取 — 系统安装、恢复与回退手册

> **注意**：本文档仅供管理员（主管）审查后手动执行，请按实际环境核对每一步再运行。

## 一、架构与交付文件清单

本方案由两部分组成：
- **本机整集快照（`zfs-autosnap`）**：继续对配置目录所在的整个 ZFS 数据集拍快照并加 `autosnap` 锁，按 `createtxg` 排序，防止卸载/映射异常误删及系统时钟回拨误删。
- **PVE 代码保险库（`code-vault-pull`）**：PVE 通过受限只读 `rrsync` 从本机拉取代码目录（默认 `/data/projects`、`/data/desktop`、`/data/backup`，遵守 `.gitignore`、排除规则及 `.env` 保留规则），在 PVE 本地对 `vault/desktop-code` 拍快照并加 `vault` 锁；不再使用 `zfs send/recv`。

### 1. 本机（桌面主机，默认 `10.0.0.176`）

| 仓库路径 | 安装目标路径 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- | --- |
| `system/zfs-autosnap` | `/usr/local/sbin/zfs-autosnap` | `root:root` | `0755` | 替换现有自动快照脚本（由既有 systemd timer 调用） |
| `system/zfs-autosnap-admin` | `/usr/local/sbin/zfs-autosnap-admin` | `root:root` | `0755` | 经 `pkexec` 以 root 运行的配置管理工具（含本机与 `vault` 配置） |
| `system/org.ppbox.zfs-autosnap.policy` | `/usr/share/polkit-1/actions/org.ppbox.zfs-autosnap.policy` | `root:root` | `0644` | Polkit 策略（`auth_admin`，不缓存授权） |
| `system/zfs-vault-report` | `/usr/local/sbin/zfs-vault-report` | `root:root` | `0755` | `zfsbackup` 用户的 SSH forced command，仅接收 `<=256KB` 状态 JSON |

本机运行时目录与文件：

| 路径 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- |
| `/etc/zfs-autosnap` | `root:root` | `0755` | 配置目录 |
| `/etc/zfs-autosnap/config.json` | `root:root` | `0644` | 本机快照与保险库共享配置（PVE 只读拉取） |
| `/var/lib/zfs-autosnap` | `root:root` | `0755` | 状态目录 |
| `/var/lib/zfs-autosnap/status.json` | `root:root` | `0644` | `zfs-autosnap` 原子写入的运行状态与可信映射 |
| `/var/lib/zfs-autosnap/vault` | `zfsbackup:zfsbackup` | `0755` | 保险库状态回传目录（仅 `zfsbackup` 可写） |
| `/var/lib/zfs-autosnap/vault/vault.json` | `zfsbackup:zfsbackup` | `0644` | `zfs-vault-report` 原子写入的保险库报告 |

### 2. PVE 主机（保险库主机，默认 `10.0.0.5`）

| 仓库路径 | 安装目标路径 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- | --- |
| `system/code-vault-pull` | `/usr/local/sbin/code-vault-pull` | `root:root` | `0755` | 定时拉取代码、本地拍 ZFS 快照并加 `vault` 锁 |
| `system/code-vault-pull.service` | `/etc/systemd/system/code-vault-pull.service` | `root:root` | `0644` | systemd oneshot 服务（`TimeoutStartSec=3600`） |
| `system/code-vault-pull.timer` | `/etc/systemd/system/code-vault-pull.timer` | `root:root` | `0644` | 每 5 分钟唤醒检查间隔（`OnCalendar=*:0/5`，`Persistent=true`） |

PVE 运行时目录、配置与密钥：

| 路径 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- |
| `/vault/desktop-code` | `vaultsync:vaultsync` | `0755` | 保险库数据集 `vault/desktop-code` 挂载点（`quota=180G`） |
| `/etc/code-vault` | `root:root` | `0755` | PVE 本地配置目录 |
| `/etc/code-vault/config.json` | `root:root` | `0644` | PVE 拉取配置（源地址、双密钥路径、保底天数与空间阈值） |
| `/var/lib/code-vault` | `root:root` | `0755` | PVE 本地状态目录 |
| `/var/lib/code-vault/state.json` | `root:root` | `0644` | PVE 本地权威快照记录（`name/createtxg/pve_time`）与上次有效配置缓存 |
| `/var/lib/vaultsync/.ssh/code_vault_pull` | `vaultsync:vaultsync` | `0600` | 拉取专用 SSH 私钥（因 `rsync` 以 `vaultsync` 运行，必须归 `vaultsync`） |
| `/var/lib/vaultsync/.ssh/known_hosts` | `vaultsync:vaultsync` | `0644` | 本机 SSH 主机指纹（供 `vaultsync` 非交互校验） |
| `/root/.ssh/code_vault_report` | `root:root` | `0600` | 汇报专用 SSH 私钥（以 `root` 汇报给本机 `zfsbackup`） |
| `/root/.ssh/known_hosts` | `root:root` | `0644` | 本机 SSH 主机指纹（供 `root` 非交互汇报） |

---

## 二、安装前人工确认清单

1. **本机 `rrsync` 路径已核实**：本机运行 `dpkg -L rsync | grep rrsync` 确认路径为 `/usr/bin/rrsync`；另外 `/usr/bin/rrsync` 默认禁用 `-s`（`--protect-args`），因此 `code-vault-pull` 显式使用 `--no-protect-args`（`rrsync` 不经 shell，直接以 Python 解析并 `execv` 调用 `rsync`）。
2. **本机 `sshd_config`**：
   - 确认 `PermitRootLogin` 为 `forced-commands-only` 或 `prohibit-password`（仅允许密钥 + forced command，不要开启密码登录）；
   - 确认 `PermitUserEnvironment` 为 `no`（默认）；
   - 若配置了 `AllowUsers` / `AllowGroups`，需放行 `root`（来自 `10.0.0.5`）与 `zfsbackup`。
3. **IP 与防火墙**：确认本机 IP 为 `10.0.0.176`，PVE IP 为 `10.0.0.5`，本机防火墙放行 `10.0.0.5` 访问 SSH。
4. **PVE 磁盘空间**：执行 `lvs pve/data` 确认 thin pool 剩余空间足以创建 200G 精简卷 `vault-zfs` 并承载 180G 数据集配额。
5. **本机既有定时器**：确认 `/etc/systemd/system/zfs-autosnap@.service` 及 `frequent/hourly/daily/weekly` timer 均调用 `/usr/local/sbin/zfs-autosnap %i`。

---

## 三、PVE 主机安装步骤（在 PVE 上以 root 执行）

### 1. 创建精简卷、ZFS 池与代码保险库数据集

```bash
# 先核对 thin pool 剩余空间
lvs pve/data

# 创建 200G thin LV
lvcreate -V 200G -T pve/data -n vault-zfs

# 创建 ZFS 保险库池（ashift=12，compression=lz4，池根不挂载）
zpool create -o ashift=12 -O compression=lz4 -O atime=off -O mountpoint=none \
  vault /dev/pve/vault-zfs

# 创建代码镜像数据集并设置挂载点与 180G 配额
zfs create -o mountpoint=/vault/desktop-code -o quota=180G vault/desktop-code

# 核对状态
zpool status vault
zfs list -o name,mountpoint,quota,compression -r vault
```

### 2. 创建非特权同步用户 `vaultsync` 并授予挂载点属主

```bash
useradd --system \
  --create-home \
  --home-dir /var/lib/vaultsync \
  --shell /usr/sbin/nologin \
  --comment "Unprivileged rsync user for code-vault-pull" \
  vaultsync

chown vaultsync:vaultsync /vault/desktop-code
chmod 0755 /vault/desktop-code
```

### 3. 生成两把专用 SSH 密钥并固定本机 `known_hosts`

```bash
# 1) 拉取密钥（归 vaultsync 所有，仅用于本机 root 的 rrsync -ro）
install -d -o vaultsync -g vaultsync -m 0700 /var/lib/vaultsync/.ssh
ssh-keygen -t ed25519 -N "" -f /var/lib/vaultsync/.ssh/code_vault_pull -C "code-vault-pull@pve"
chown vaultsync:vaultsync /var/lib/vaultsync/.ssh/code_vault_pull /var/lib/vaultsync/.ssh/code_vault_pull.pub
chmod 0600 /var/lib/vaultsync/.ssh/code_vault_pull

# 2) 汇报密钥（归 root 所有，仅用于本机 zfsbackup 的 zfs-vault-report）
install -d -o root -g root -m 0700 /root/.ssh
ssh-keygen -t ed25519 -N "" -f /root/.ssh/code_vault_report -C "code-vault-report@pve"
chmod 0600 /root/.ssh/code_vault_report

# 3) 固定本机 SSH 主机指纹（BatchMode=yes 不会交互确认新指纹）
ssh-keyscan -t ed25519 10.0.0.176 | tee -a /root/.ssh/known_hosts >> /var/lib/vaultsync/.ssh/known_hosts
chown vaultsync:vaultsync /var/lib/vaultsync/.ssh/known_hosts
chmod 0644 /var/lib/vaultsync/.ssh/known_hosts /root/.ssh/known_hosts

# 打印两把公钥，按第四节配置到本机
echo "=== PULL PUBKEY (放到本机 /root/.ssh/authorized_keys) ==="
cat /var/lib/vaultsync/.ssh/code_vault_pull.pub
echo "=== REPORT PUBKEY (放到本机 /var/lib/zfsbackup/.ssh/authorized_keys) ==="
cat /root/.ssh/code_vault_report.pub
```

### 4. 安装 `code-vault-pull`、配置与 systemd 定时器

```bash
install -o root -g root -m 0755 system/code-vault-pull /usr/local/sbin/code-vault-pull
install -d -o root -g root -m 0755 /etc/code-vault /var/lib/code-vault

cat <<'EOF' > /etc/code-vault/config.json
{
  "source": "root@10.0.0.176",
  "pull_key": "/var/lib/vaultsync/.ssh/code_vault_pull",
  "report_target": "zfsbackup@10.0.0.176",
  "report_key": "/root/.ssh/code_vault_report",
  "dataset": "vault/desktop-code",
  "mountpoint": "/vault/desktop-code",
  "run_as": "vaultsync",
  "floor_days": 7,
  "rsync_timeout": 300,
  "max_delete_ratio": 0.2,
  "pool_stop_percent": 95
}
EOF
chown root:root /etc/code-vault/config.json
chmod 0644 /etc/code-vault/config.json

install -o root -g root -m 0644 system/code-vault-pull.service /etc/systemd/system/code-vault-pull.service
install -o root -g root -m 0644 system/code-vault-pull.timer /etc/systemd/system/code-vault-pull.timer

systemctl daemon-reload
systemctl enable --now code-vault-pull.timer
systemctl list-timers code-vault-pull.timer
```

---

## 四、本机安装步骤（在本机以 root 执行）

### 1. 备份现有脚本并安装新文件

```bash
# 备份原有脚本以便回退
cp -a /usr/local/sbin/zfs-autosnap /usr/local/sbin/zfs-autosnap.orig

install -o root -g root -m 0755 system/zfs-autosnap /usr/local/sbin/zfs-autosnap
install -o root -g root -m 0755 system/zfs-autosnap-admin /usr/local/sbin/zfs-autosnap-admin
install -o root -g root -m 0755 system/zfs-vault-report /usr/local/sbin/zfs-vault-report
install -o root -g root -m 0644 system/org.ppbox.zfs-autosnap.policy \
  /usr/share/polkit-1/actions/org.ppbox.zfs-autosnap.policy
```

### 2. 初始化 `/etc/zfs-autosnap/config.json` 与状态目录

```bash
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
    "keep_env": true,
    "respect_gitignore": true,
    "every_minutes": 20,
    "keep_last": 2,
    "keep_daily_days": 7
  }
}
EOF
chown root:root /etc/zfs-autosnap/config.json
chmod 0644 /etc/zfs-autosnap/config.json
```

### 3. 创建受限汇报用户 `zfsbackup`（无 sudo）并配置汇报公钥

> 说明：OpenSSH 执行 `authorized_keys` 的 forced command 需要用户具备可用 shell，因此设为 `/bin/sh` 同时 `passwd -l` 锁定密码，不加入任何特权组；由 `command="/usr/local/sbin/zfs-vault-report"` + `restrict` 限制仅可写入 `vault.json`。

```bash
useradd --system \
  --create-home \
  --home-dir /var/lib/zfsbackup \
  --shell /bin/sh \
  --comment "Restricted ZFS vault status reporter" \
  zfsbackup

passwd -l zfsbackup
id zfsbackup  # 确认不在 sudo / adm / wheel 组

# 状态报告目录归 zfsbackup
install -d -o zfsbackup -g zfsbackup -m 0755 /var/lib/zfs-autosnap/vault

# 配置汇报专用公钥（使用 PVE 上的 code_vault_report.pub）
install -d -o zfsbackup -g zfsbackup -m 0700 /var/lib/zfsbackup/.ssh
cat <<'EOF' > /var/lib/zfsbackup/.ssh/authorized_keys
from="10.0.0.5",command="/usr/local/sbin/zfs-vault-report",no-pty,no-port-forwarding,no-agent-forwarding,no-X11-forwarding,restrict <粘贴 PVE code_vault_report.pub 整行>
EOF
chown zfsbackup:zfsbackup /var/lib/zfsbackup/.ssh/authorized_keys
chmod 0600 /var/lib/zfsbackup/.ssh/authorized_keys
```

### 4. 配置本机 `root` 的只读 `rrsync` 公钥

确认 `/usr/bin/rrsync` 存在（`dpkg -L rsync | grep rrsync`）：

```bash
ls -la /usr/bin/rrsync

install -d -o root -g root -m 0700 /root/.ssh
touch /root/.ssh/authorized_keys
chmod 0600 /root/.ssh/authorized_keys

# 追加 PVE 拉取公钥（只读限制，来源限定 10.0.0.5，开启 restrict）
cat <<'EOF' >> /root/.ssh/authorized_keys
command="/usr/bin/rrsync -ro /",from="10.0.0.5",restrict <粘贴 PVE code_vault_pull.pub 整行>
EOF
```

### 5. 联调验收

在本机试跑本机快照：

```bash
/usr/local/sbin/zfs-autosnap hourly
echo "exit=$?"
cat /var/lib/zfs-autosnap/status.json
pkexec /usr/local/sbin/zfs-autosnap-admin show
```

在 PVE 上手动试跑一次代码保险库拉取并核对结果：

```bash
/usr/local/sbin/code-vault-pull
echo "exit=$?"
zfs list -t snapshot -o name,creation,createtxg -s createtxg -d 1 vault/desktop-code
zfs holds -H $(zfs list -H -t snapshot -o name -s createtxg -d 1 vault/desktop-code | tail -n 1)
cat /var/lib/code-vault/state.json
```

回到本机确认回传报告：

```bash
cat /var/lib/zfs-autosnap/vault/vault.json
```

---

## 五、从保险库手动找回文件（在 PVE 上执行）

> **安全原则**：不要直接覆盖本机正在使用的目录；先推回本机 `/data/restore/vault-<快照名>/`，核对无误后再手动拷回。

1. 在 PVE 上查看可用快照并浏览目标快照内容：

```bash
zfs list -t snapshot -o name,creation,createtxg -s createtxg -d 1 vault/desktop-code

# 假设选定快照 code-20261212-220000，浏览其只读快照视图
SNAP="code-20261212-220000"
ls -la "/vault/desktop-code/.zfs/snapshot/${SNAP}/data/projects/"
```

2. 先在本机创建恢复落点目录（或在 PVE 使用管理员 SSH 密钥推回，注意不能用 `rrsync -ro` 专用密钥，需使用管理员具备写权限的恢复 SSH 会话）：

```bash
# 在本机确认或创建恢复目标目录：
mkdir -p "/data/restore/vault-${SNAP}"

# 从 PVE 推送指定项目或整个目录回本机隔离恢复目录（注意不要加 --delete）：
rsync -rlptD --info=progress2 \
  "/vault/desktop-code/.zfs/snapshot/${SNAP}/data/projects/" \
  "spp@10.0.0.176:/data/restore/vault-${SNAP}/data/projects/"
```

3. 在本机检查 `/data/restore/vault-<快照名>/` 里的文件内容，确认无误后再按需移回原目录。

---

## 六、回退步骤

### 1. 本机回退

```bash
# 1) 恢复原有自动快照脚本
cp -a /usr/local/sbin/zfs-autosnap.orig /usr/local/sbin/zfs-autosnap
chmod 0755 /usr/local/sbin/zfs-autosnap

# 2) 移除新增程序与 Polkit 策略
rm -f /usr/local/sbin/zfs-autosnap-admin \
      /usr/local/sbin/zfs-vault-report \
      /usr/share/polkit-1/actions/org.ppbox.zfs-autosnap.policy

# 3) 释放本机已有快照的 autosnap 锁（否则原脚本 zfs destroy 会报 dataset is busy）
for ds in rpool/DATA rpool/USERDATA/home_j9vkcm; do
  for snap in $(zfs list -H -t snapshot -o name -d 1 "$ds" | grep '@auto-'); do
    zfs release autosnap "$snap" 2>/dev/null || true
  done
done

# 4) 从 /root/.ssh/authorized_keys 删除 rrsync 条目，并清理 zfsbackup
sed -i '/rrsync -ro/d' /root/.ssh/authorized_keys
rm -f /var/lib/zfsbackup/.ssh/authorized_keys
# 如确认不再需要，可移除账号与状态目录：
# userdel -r zfsbackup
# rm -rf /etc/zfs-autosnap /var/lib/zfs-autosnap
```

### 2. PVE 回退

```bash
systemctl disable --now code-vault-pull.timer
rm -f /etc/systemd/system/code-vault-pull.timer \
      /etc/systemd/system/code-vault-pull.service \
      /usr/local/sbin/code-vault-pull \
      /etc/code-vault/config.json \
      /var/lib/code-vault/state.json
systemctl daemon-reload

# 如需彻底销毁保险库（高危不可逆，确认不再需要任何历史备份后再执行！）：
# zpool destroy vault
# lvremove /dev/pve/vault-zfs
# userdel -r vaultsync
# rm -f /root/.ssh/code_vault_report /root/.ssh/code_vault_report.pub
```
