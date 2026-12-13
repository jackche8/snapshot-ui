# 本机 ZFS 快照与 PVE 代码保险库拉取 — 系统安装、恢复与回退手册

> **注意**：本文档仅供管理员（主管）审查后手动执行。请严格按「四、安装顺序」分步执行，**在完成指纹核对、手动试跑和恢复验收前不要启用定时器**。

## 一、架构与交付文件清单

- **本机整集快照（`zfs-autosnap`）**：对配置目录所在整个 ZFS 数据集拍快照并加 `autosnap` 锁，按 `createtxg` 排序；可信「目录 → 数据集」映射仅由 `zfs-autosnap-admin`（`seed-map` / `add-dir` / `replace-dir`）写入 `config.json`，`zfs-autosnap` 只读不写；解析结果与映射不一致或本轮出现任何错误时跳过全部清理；删除前先识别其他锁并跳过，实际 `destroy` 出错立即停止全部清理。
- **PVE 代码保险库（`code-vault-pull`）**：
  - 配置通道与汇报通道复用本机受限账号 `zfsbackup` 的 forced command `zfs-vault-agent`（仅支持 `config` 输出 ≤64KB 已校验 `vault` 段与可选 `request_nonce`，以及 `report` 接收 ≤256KB 状态 JSON，其余一律退出码 2 拒绝）。
  - 代码读取通道使用本机 `root` 专用只读密钥，限制为 `command="/usr/bin/rrsync -ro /data",from="10.0.0.5",restrict`，读取范围严格收窄至 `/data`（所有 `vault.dirs` 必须位于 `/data/` 下、无符号链接与 `..`、互不包含）。
  - 支持每目录单独排除（`vault.dir_excludes`，过滤顺序：`keep_env` `+` → 目录 `-` → 全局 `-` → `:- .gitignore`）及免密码立即备份（桌面用户原子写入 `/var/lib/zfs-autosnap/vault-request/request` 随机 nonce，≤64 字节）。
  - PVE 写入前强校验 `zfs get mounted,mountpoint,quota`（`quota > 0`）、`findmnt` 与底层 LVM `thinpool` 使用率；目标目录创建、符号链接检查与 `rsync` 全程以非特权 `vaultsync` 执行，root 不在同步目录树中做按路径操作。
  - **简化时间保底保留策略**：
    - PVE 本地配置 `keep_all_days`（默认 7，最小 7）与 `keep_daily_days_floor`（默认 30）；本机配置的 `vault.keep_all_days` / `vault.keep_daily_days` 只能延长（取两者较大值），不可缩短。
    - 最近 `keep_all_days` 天内的每一个快照**无条件保留不删**（以 PVE 本地时间记录为准）；超过 `keep_all_days` 天且在 `keep_daily_days` 天内的，每个 PVE 本地日历日保留最后一个；最新快照永远保留。
    - 清理前核对快照列表查询成功、本地记录（`name`/`createtxg`/`guid`/`pve_time`）与 ZFS 一致且无时钟回拨；不满足则跳删、报错、`ok=false`。
    - 大规模删除、`rsync` 返回 25 或 23/24 部分失败等异常写入报告 `anomalies`（含 `last_snapshot_before` 与 `recoverable_until`）并置 `ok=false`，安全由 `keep_all_days` 保底直接保障。

### 1. 本机（桌面主机，默认 `10.0.0.176`）

| 仓库路径 | 安装目标路径 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- | --- |
| `system/zfs-autosnap` | `/usr/local/sbin/zfs-autosnap` | `root:root` | `0755` | 本机自动快照脚本 |
| `system/zfs-autosnap-admin` | `/usr/local/sbin/zfs-autosnap-admin` | `root:root` | `0755` | 经 `pkexec` 以 root 运行的配置助手 |
| `system/org.ppbox.zfs-autosnap.policy` | `/usr/share/polkit-1/actions/org.ppbox.zfs-autosnap.policy` | `root:root` | `0644` | Polkit 策略（`auth_admin`，无 keep） |
| `system/zfs-vault-agent` | `/usr/local/sbin/zfs-vault-agent` | `root:root` | `0755` | `zfsbackup` 的 SSH forced command（仅 `config` / `report`） |

本机运行时目录与文件：

| 路径 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- |
| `/etc/zfs-autosnap` | `root:root` | `0755` | 配置目录 |
| `/etc/zfs-autosnap/config.json` | `root:root` | `0644` | 本机快照、可信 `dir_datasets` 映射与 `vault` 配置（`zfsbackup` 只读） |
| `/var/lib/zfs-autosnap` | `root:root` | `0755` | 状态目录 |
| `/var/lib/zfs-autosnap/status.json` | `root:root` | `0644` | `zfs-autosnap` 运行状态（不存可信映射） |
| `/var/lib/zfs-autosnap/vault` | `zfsbackup:zfsbackup` | `0755` | 保险库回传报告目录 |
| `/var/lib/zfs-autosnap/vault/vault.json` | `zfsbackup:zfsbackup` | `0644` | `zfs-vault-agent report` 原子写入的保险库报告 |
| `/var/lib/zfs-autosnap/vault-request` | `spp:spp` | `0755` | 立即备份请求目录（桌面用户原子写入 `request` nonce，≤64 字节，`zfsbackup` 只读） |

### 2. PVE 主机（保险库主机，默认 `10.0.0.5`）

| 仓库路径 | 安装目标路径 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- | --- |
| `system/code-vault-pull` | `/usr/local/sbin/code-vault-pull` | `root:root` | `0755` | 拉取代码、校验目标、本地拍快照、按保底策略清理并汇报 |
| `system/code-vault-pull.service` | `/etc/systemd/system/code-vault-pull.service` | `root:root` | `0644` | `TimeoutStartSec=3600`、`MemoryMax=1G`、`TasksMax=64` |
| `system/code-vault-pull.timer` | `/etc/systemd/system/code-vault-pull.timer` | `root:root` | `0644` | `OnCalendar=*:0/5`、`Persistent=true` |

PVE 运行时目录、配置与双密钥：

| 路径 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- |
| `/vault/desktop-code` | `vaultsync:vaultsync` | `0755` | 数据集 `vault/desktop-code` 挂载点（`quota=180G`） |
| `/etc/code-vault/config.json` | `root:root` | `0644` | PVE 本地配置（含不可被本机缩短的保底天数与空间阈值） |
| `/var/lib/code-vault/state.json` | `root:root` | `0644` | PVE 本地权威快照（`name`/`createtxg`/`guid`/`pve_time`）与 nonce 状态（回退时务必保留） |
| `/var/lib/vaultsync/.ssh/code_vault_pull` | `vaultsync:vaultsync` | `0600` | 拉取专用 SSH 私钥（仅 `vaultsync` 可读） |
| `/var/lib/vaultsync/.ssh/known_hosts` | `vaultsync:vaultsync` | `0644` | 经人工独立核对的本机 SSH 主机指纹 |
| `/root/.ssh/code_vault_report` | `root:root` | `0600` | `zfs-vault-agent`（`config`/`report`）专用 SSH 私钥 |
| `/root/.ssh/known_hosts` | `root:root` | `0644` | 经人工独立核对的本机 SSH 主机指纹 |

---

## 二、为什么不修改全局 `PermitRootLogin`

- **不要修改本机 `/etc/ssh/sshd_config` 的全局 `PermitRootLogin`**（保持系统默认 `prohibit-password` 即可）。
- 原因：
  1. 若把全局 `PermitRootLogin` 改为 `forced-commands-only`，可能锁死管理员已有的其他 root 密钥登录通道；若改为 `yes` 则会放开密码登录，降低安全性。
  2. OpenSSH 对 `authorized_keys` 中每把公钥独立生效选项：我们给拉取公钥绑定 `command="/usr/bin/rrsync -ro /data",from="10.0.0.5",restrict`，已经把**这把公钥**严格限定为只能从 `10.0.0.5` 执行只读 `/data` 的 `rrsync`，同时 `restrict` 自动关闭端口转发、agent 转发、X11 转发、PTY 与 `user-rc`。
  3. 同时确认 `/etc/ssh/sshd_config` 未开启 `PermitUserEnvironment`（默认为 `no`），且如配置了 `AllowUsers` 需允许 `root` 与 `zfsbackup`。

> **关于 `--no-protect-args`**：已在本机运行 `dpkg -L rsync | grep rrsync` 确认路径为 `/usr/bin/rrsync`。`/usr/bin/rrsync` 默认禁用 `-s`（`--protect-args`），因此 `code-vault-pull` 显式使用 `--no-protect-args`（`rrsync` 不经 shell，直接解析参数并以 `os.execv` 调用 `rsync`）。

---

## 三、安装前人工确认清单

1. 本机 IP（`10.0.0.176`）、PVE IP（`10.0.0.5`）及防火墙规则。
2. PVE `lvs pve/data` thin pool 剩余数据空间与元数据空间（须明显低于 90%）。
3. 本机 `ls -la /usr/bin/rrsync` 存在，且 `/etc/zfs-autosnap/config.json` 中所有 `vault.dirs` 均在 `/data/` 下且互不包含。
4. 独立获取本机 SSH 主机指纹用于第二步比对：`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`。

---

## 四、严格安装顺序

> 必须按 **步骤 1（两端配置完，不启 timer） → 步骤 2（独立核对 SSH 指纹） → 步骤 3（手动运行并完成恢复验收） → 步骤 4（最后启用 timer）** 的顺序执行。

### 步骤 1A：PVE 端配置（暂不启用 timer）

```bash
# 1) 创建 thin LV、ZFS 池与带配额的数据集
lvs pve/data
lvcreate -V 200G -T pve/data -n vault-zfs
zpool create -o ashift=12 -O compression=lz4 -O atime=off -O mountpoint=none \
  vault /dev/pve/vault-zfs
zfs create -o mountpoint=/vault/desktop-code -o quota=180G vault/desktop-code

# 2) 创建非特权同步用户 vaultsync
useradd --system --create-home --home-dir /var/lib/vaultsync \
  --shell /usr/sbin/nologin --comment "Unprivileged rsync user for code-vault-pull" vaultsync
chown vaultsync:vaultsync /vault/desktop-code
chmod 0755 /vault/desktop-code

# 3) 生成两把专用密钥
install -d -o vaultsync -g vaultsync -m 0700 /var/lib/vaultsync/.ssh
ssh-keygen -t ed25519 -N "" -f /var/lib/vaultsync/.ssh/code_vault_pull -C "code-vault-pull@pve"
chown vaultsync:vaultsync /var/lib/vaultsync/.ssh/code_vault_pull /var/lib/vaultsync/.ssh/code_vault_pull.pub
chmod 0600 /var/lib/vaultsync/.ssh/code_vault_pull

install -d -o root -g root -m 0700 /root/.ssh
ssh-keygen -t ed25519 -N "" -f /root/.ssh/code_vault_report -C "code-vault-report@pve"
chmod 0600 /root/.ssh/code_vault_report

# 4) 安装程序、配置与 systemd unit（注意：此时不要 enable/start timer！）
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
  "thinpool": "pve/data",
  "thinpool_stop_percent": 90,
  "keep_all_days": 7,
  "keep_daily_days_floor": 30,
  "delete_alert_min": 20,
  "delete_alert_ratio": 0.10,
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

echo "=== PULL PUBKEY (配置到本机 /root/.ssh/authorized_keys) ==="
cat /var/lib/vaultsync/.ssh/code_vault_pull.pub
echo "=== AGENT PUBKEY (配置到本机 /var/lib/zfsbackup/.ssh/authorized_keys) ==="
cat /root/.ssh/code_vault_report.pub
```

### 步骤 1B：本机配置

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

# 2b) 写入本机可信「目录 -> 数据集」映射（全部目录须已正常挂载在 ZFS 上）
/usr/local/sbin/zfs-autosnap-admin seed-map

# 3) 创建受限用户 zfsbackup（无 sudo、锁密码，/bin/sh 供 sshd 启动 forced command）
useradd --system --create-home --home-dir /var/lib/zfsbackup \
  --shell /bin/sh --comment "Restricted ZFS vault config/report agent" zfsbackup
passwd -l zfsbackup
id zfsbackup
install -d -o zfsbackup -g zfsbackup -m 0755 /var/lib/zfs-autosnap/vault
# 创建桌面用户免密码立即备份请求目录（界面以 spp 身份原子写入 request 文件）
install -d -o spp -g spp -m 0755 /var/lib/zfs-autosnap/vault-request

# 4) 配置 zfsbackup 授权（带唯一标记 # snapshot-ui:code-vault，便于精确回退）
install -d -o zfsbackup -g zfsbackup -m 0700 /var/lib/zfsbackup/.ssh
cat <<'EOF' > /var/lib/zfsbackup/.ssh/authorized_keys
from="10.0.0.5",command="/usr/local/sbin/zfs-vault-agent",no-pty,no-port-forwarding,no-agent-forwarding,no-X11-forwarding,restrict <粘贴 PVE code_vault_report.pub 整行> # snapshot-ui:code-vault
EOF
chown zfsbackup:zfsbackup /var/lib/zfsbackup/.ssh/authorized_keys
chmod 0600 /var/lib/zfsbackup/.ssh/authorized_keys

# 5) 配置 root 专用只读 /data 拉取授权（先备份原 authorized_keys，不修改全局 PermitRootLogin）
install -d -o root -g root -m 0700 /root/.ssh
if [[ -f /root/.ssh/authorized_keys ]]; then
  cp -a /root/.ssh/authorized_keys "/root/.ssh/authorized_keys.bak.$(date +%Y%m%d-%H%M%S)"
fi
touch /root/.ssh/authorized_keys
chmod 0600 /root/.ssh/authorized_keys
cat <<'EOF' >> /root/.ssh/authorized_keys
command="/usr/bin/rrsync -ro /data",from="10.0.0.5",restrict <粘贴 PVE code_vault_pull.pub 整行> # snapshot-ui:code-vault
EOF
```

### 步骤 2：独立核对 SSH 主机指纹

1. **在本机**直接打印本机 ED25519 主机指纹（通过本机终端或独立可信通道记录）：
   ```bash
   ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
   ```
2. **在 PVE**获取指纹到临时文件，**人工逐字比对与本机输出完全一致**后再写入两个 `known_hosts`：
   ```bash
   ssh-keyscan -t ed25519 10.0.0.176 > /tmp/desktop_hostkey.pub
   ssh-keygen -lf /tmp/desktop_hostkey.pub
   # 确认上面输出的 SHA256 指纹与本机完全一致后执行：
   cat /tmp/desktop_hostkey.pub | tee -a /root/.ssh/known_hosts >> /var/lib/vaultsync/.ssh/known_hosts
   chown vaultsync:vaultsync /var/lib/vaultsync/.ssh/known_hosts
   chmod 0644 /var/lib/vaultsync/.ssh/known_hosts /root/.ssh/known_hosts
   rm -f /tmp/desktop_hostkey.pub
   ```

### 步骤 3：手动试跑一次并完成恢复验收

1. 在本机试跑 `zfs-autosnap` 并检查状态与 `admin`：
   ```bash
   /usr/local/sbin/zfs-autosnap hourly
   cat /var/lib/zfs-autosnap/status.json
   pkexec /usr/local/sbin/zfs-autosnap-admin show
   ```
2. 在 PVE 测试 `zfs-vault-agent`（`config` 成功、非法命令返回 2）并手动运行一次 `code-vault-pull`：
   ```bash
   ssh -i /root/.ssh/code_vault_report -o BatchMode=yes zfsbackup@10.0.0.176 config
   ssh -i /root/.ssh/code_vault_report -o BatchMode=yes zfsbackup@10.0.0.176 id; echo "expect_rc2=$?"

   /usr/local/sbin/code-vault-pull
   echo "pull_rc=$?"
   zfs list -t snapshot -o name,creation,createtxg -s createtxg -d 1 vault/desktop-code
   cat /var/lib/code-vault/state.json
   ```
3. 在本机核对回传报告 `/var/lib/zfs-autosnap/vault/vault.json` 中 `ok: true`。
4. **执行一次恢复验收**：按「五、从保险库手动找回文件」选一个真实小目录推回本机 `/data/restore/vault-<快照名>/`，核对文件内容无误后删除该演练恢复目录。

### 步骤 4：最后启用定时器

确认步骤 3 全部通过后，在 PVE 上启用定时器：

```bash
systemctl enable --now code-vault-pull.timer
systemctl list-timers code-vault-pull.timer
```

---

## 五、从保险库手动找回文件

> **安全原则**：不要直接覆盖本机现网目录；恢复前先确认快照中的目标目录不是指向外部的符号链接，并在本机创建完整父目录。

1. **在 PVE** 查看快照并核查源目录不是指向外部的符号链接：
   ```bash
   zfs list -t snapshot -o name,creation,createtxg -s createtxg -d 1 vault/desktop-code

   SNAP="code-20261212-220000"
   SRC_SUB="/vault/desktop-code/.zfs/snapshot/${SNAP}/data/projects/my-project"

   # 确认目标路径本身及其关键父目录均不是符号链接，且检查内部是否存在指向外部的软链接
   test ! -L "/vault/desktop-code/.zfs/snapshot/${SNAP}/data"
   test ! -L "/vault/desktop-code/.zfs/snapshot/${SNAP}/data/projects"
   test ! -L "${SRC_SUB}"
   test -d "${SRC_SUB}"
   find "${SRC_SUB}" -type l -ls
   ```
2. **在本机**创建完整的隔离恢复父目录：
   ```bash
   SNAP="code-20261212-220000"
   mkdir -p "/data/restore/vault-${SNAP}/data/projects/my-project"
   ```
3. **在 PVE** 使用管理员 SSH 会话（非 `rrsync -ro` 密钥）将快照目录推回本机恢复目录（**不加 `--delete`**）：
   ```bash
   rsync -rlptD --info=progress2 \
     "${SRC_SUB}/" \
     "spp@10.0.0.176:/data/restore/vault-${SNAP}/data/projects/my-project/"
   ```
4. **在本机**核对 `/data/restore/vault-${SNAP}/data/projects/my-project/` 内容确认无误后，再手动迁回业务位置。

---

## 六、回退步骤

> **重要约束**：
> - 先停止两端定时器再操作；
> - 修改任何 `authorized_keys` 前先备份，且**只删除带 `# snapshot-ui:code-vault` 标记的行**；
> - **保留 PVE 的 `/var/lib/code-vault/state.json`**（若删掉 `state.json` 但保留了快照，后续重新启用会触发一致性保护）；
> - **不要批量释放快照锁，也不要吞掉错误（禁用 `|| true`）**；确需手工删某条快照时先用 `zfs holds -H` 逐条审查后再按需处理。

### 1. 先停止两端定时器

在 PVE 上：
```bash
systemctl disable --now code-vault-pull.timer
```

若本机也要回退到旧版 bash `zfs-autosnap`，先暂停本机定时器：
```bash
systemctl stop zfs-autosnap-frequent.timer zfs-autosnap-hourly.timer zfs-autosnap-daily.timer zfs-autosnap-weekly.timer
```

### 2. 本机回退授权与脚本

> **安全说明**：
> - 专用账号 `zfsbackup` 直接用 `userdel -r zfsbackup` 整体删除，不在低权限账户可写的 `.ssh` 目录里以 root 编辑文件。
> - `/root/.ssh/authorized_keys` 在 root 自有的 `/root/.ssh` 内使用 `mktemp` 处理并拒绝符号链接，按行尾精确匹配移除 ` # snapshot-ui:code-vault`。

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

# 4) 检查本机带锁快照（仅查看，不批量解锁；若后续回退到无锁旧脚本且确认某条快照需清理，再人工逐条检查并处理）
zfs list -H -t snapshot -o name -d 1 rpool/DATA rpool/USERDATA/home_j9vkcm | while read -r s; do
  zfs holds -H "$s"
done

# 5) 恢复本机定时器（仅在确认本机脚本状态正常后启动）
systemctl start zfs-autosnap-frequent.timer zfs-autosnap-hourly.timer zfs-autosnap-daily.timer zfs-autosnap-weekly.timer
```

### 3. PVE 回退（保留 `state.json` 与保险库数据）

```bash
rm -f /etc/systemd/system/code-vault-pull.timer \
      /etc/systemd/system/code-vault-pull.service \
      /usr/local/sbin/code-vault-pull
systemctl daemon-reload

# 注意：保留 /var/lib/code-vault/state.json、/etc/code-vault/config.json 与 vault/desktop-code 快照。
# 仅在管理员明确确认不再需要全部保险库历史数据后，才另行手工评估销毁 vault 池与 pve/vault-zfs。
```
