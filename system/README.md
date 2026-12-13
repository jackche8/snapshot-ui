# 本机 ZFS 快照与 PVE LXC 宿主机驱动多机代码保险库 — 系统安装、扩展、恢复与回退手册

> **注意**：本文档仅供管理员（主管）审查后手动执行。请严格按「四、安装顺序」分步执行，**在完成指纹核对、手动试跑和恢复验收前不要启用定时器**。

## 一、宿主机驱动多机架构与交付文件清单

```text
多台 Linux 电脑（主电脑名默认 desktop，其他电脑如 laptop，电脑名满足 ^[a-z0-9][a-z0-9-]{0,31}$）
  ├── zfs-autosnap + zfs-autosnap-admin（按 vault.root 校验，默认 /data，其他电脑可用 /home/<用户>）
  ├── zfs-vault-agent（zfsbackup 受限账号：config / report；report 强制核对本机 vault.source_name）
  └── root 专用密钥：command="/usr/bin/rrsync -ro <rrsync_root>",from="<CT_IP>",restrict
        ▲                                     │
        │ (步骤 4：汇报确认后的 vault.json)    ▼ (步骤 1：SSH 只读拉取)
PVE 非特权 LXC 容器 code-vault-sync (<CT_IP>，容器内【无任何 systemd timer】，无 ZFS 工具)
  ├── /usr/local/bin/code-vault-sync + code_vault_common.py（仅由宿主机 pct exec 同步调用）
  ├── 每台电脑独立容器用户 vs-<name>（独立 UID、独立 ~/.ssh 密钥目录、独立私有状态目录 0700）
  └── 每台电脑独立 bind mount：mpN → 宿主机 /vault/sources/<name> → 容器 /mirror/<name>（属主为对应宿主机 UID，权限 0700）
        ▲                                     │
        │ (宿主机下发随机 run_id 驱动)         ▼ (stdout 单个 <=256KB JSON，不再使用交接文件)
PVE 宿主机 (10.0.0.5，root，唯一 timer：code-vault-snap.timer 每 5 分钟按电脑顺序执行)
  ├── 父数据集 vault/sources（总 quota 180G），子数据集 vault/sources/<name>（独立 quota，snapdir=hidden）
  ├── 校验 zfs_admin_snapshot == 0、thinpool、父/子配额、挂载/findmnt、0700+UID+LXC mp 三者一致
  ├── 1) 宿主机先扫描 /proc 清零 host_uid 残留进程并校验 min_interval_minutes 限流（限流时不调用 sync）
  ├── 2) pct exec ... runuser -u vs-<name> -- code-vault-sync sync --source <name> --run-id <id>（mirror 固定为代码常量 /mirror/<name>）
  ├── 3) 退出后立即再扫 /proc 清零残留进程；pct 非 0 退出码一律判 failed；严格校验 stdout JSON（拒重复键/孤立代理字符、run_id 与全部来源字段一致、目录与统计齐全）
  ├── 4) 拍快照写入 ZFS 属性 codevault:complete=1|0 与 codevault:run_id=<id>，先落盘 held=false，再加 hold vault 并改为 held=true；每日稀疏化优先保留 complete 版本
  └── 5) 仅在尝试过同步的轮次经 code-vault-sync report 发回 v2 契约报告（backed_up | partial | failed，紧凑 JSON ≤256KB）
```

> **残余风险说明（B4 / 报告无签名）**：每台电脑在容器内使用独立的非特权用户 `vs-<name>`、独立的拉取/汇报密钥以及 `0700` 权限的 `/mirror/<name>` 挂载点，且宿主机校验 `host_uid` 属于容器非特权映射区间并不与宿主机 `/etc/passwd` 冲突，普通同步用户彼此无法越权读写；但若容器内部 `root` 被攻破，攻击者仍可跨 `vs-<name>` 用户访问容器内各电脑的镜像与 SSH 密钥，亦可能伪造发回本机的 `vault.json` 报告（本方案不做报告签名，属于已接受的容器 root 风险）。即便如此，**历史 ZFS 快照与 `vault` hold 均由离线宿主机控制**（且 `zfs_admin_snapshot=0`、`snapdir=hidden`、容器无 ZFS 工具），容器内即使拿到 root 也无法删除任何历史快照。

### 1. 本机（主电脑 `desktop`，默认 `10.0.0.176`）

| 仓库路径 | 安装目标路径 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- | --- |
| `system/zfs-autosnap` | `/usr/local/sbin/zfs-autosnap` | `root:root` | `0755` | 本机自动快照脚本（只读 `config.json` 可信映射） |
| `system/zfs-autosnap-admin` | `/usr/local/sbin/zfs-autosnap-admin` | `root:root` | `0755` | 配置助手（写命令需 `pkexec` root；`vault-check-dir` / `vault-preview` 无需 root；`seed-map` 识别未挂载子数据集并校验 `findmnt`） |
| `system/org.ppbox.zfs-autosnap.policy` | `/usr/share/polkit-1/actions/org.ppbox.zfs-autosnap.policy` | `root:root` | `0644` | Polkit 策略（`auth_admin`，无 keep） |
| `system/zfs-vault-agent` | `/usr/local/sbin/zfs-vault-agent` | `root:root` | `0755` | `zfsbackup` 的 SSH forced command（仅 `config` / `report`，强校验 `vault.source_name`） |

本机运行时目录与文件：

| 路径 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- |
| `/etc/zfs-autosnap/config.json` | `root:root` | `0644` | 本机快照、可信 `dir_datasets` 与 `vault`（含 `source_name`、`root`）配置 |
| `/var/lib/zfs-autosnap/install-manifest.json` | `root:root` | `0644` | 安装清单（记录本次新建账号、文件、备份和授权行，供精确回退使用） |
| `/var/lib/zfs-autosnap/status.json` | `root:root` | `0644` | `zfs-autosnap` 运行状态 |
| `/var/lib/zfs-autosnap/vault` | `zfsbackup:zfsbackup` | `0755` | 保险库回传报告目录 |
| `/var/lib/zfs-autosnap/vault/vault.json` | `zfsbackup:zfsbackup` | `0644` | `zfs-vault-agent report` 原子写入的本电脑专属保险库报告 |
| `/var/lib/zfs-autosnap/vault-request` | `spp:spp` | `0755` | 免密码立即备份请求目录（桌面用户原子写入 `request` nonce，≤64 字节） |

### 2. PVE 宿主机（驱动与快照端，无任何客户端 SSH 私钥）

| 仓库路径 | 安装目标路径 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- | --- |
| `system/code_vault_common.py` | `/usr/local/sbin/code_vault_common.py` | `root:root` | `0644` | 共享校验函数、硬编码保底常量、契约 schema 与受限子进程封装 |
| `system/code-vault-snap` | `/usr/local/sbin/code-vault-snap` | `root:root` | `0755` | 顺序驱动 `pct exec` 同步、严格校验、拍快照加锁、按 ZFS `creation` 清理并汇报 |
| `system/code-vault-snap.service` | `/etc/systemd/system/code-vault-snap.service` | `root:root` | `0644` | `TimeoutStartSec=2400`、`MemoryMax=512M`、`TasksMax=64`（匹配默认 `sync_timeout_seconds=900`） |
| `system/code-vault-snap.timer` | `/etc/systemd/system/code-vault-snap.timer` | `root:root` | `0644` | 唯一系统定时器：`OnCalendar=*:0/5`、`Persistent=true` |

宿主机运行时目录与数据集：

| 路径 / 数据集 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- |
| `vault/sources` | — | — | 父数据集，`mountpoint=none`，总 `quota=180G` |
| `/vault/sources/desktop`（`vault/sources/desktop`） | `101001:101001` | `0700` | 主电脑子数据集（独立 `quota` + `snapdir=hidden`），映射给容器 `mp0 -> /mirror/desktop`（对应容器用户 `vs-desktop`，UID `1001`） |
| `/var/lib/code-vault/sources/<name>.json` | `root:root` | `0600` | 宿主机私有权威状态（目录 `0700`，容器完全不可见；回退时务必保留） |
| `/etc/code-vault/snap.json` | `root:root` | `0644` | 宿主机配置（`ctid`、`pct_config_path`、`sources` 含 `host_uid`/`container_mp`） |

### 3. LXC 容器 `code-vault-sync`（非特权容器，占位 IP `<CT_IP>`，无 timer）

| 仓库路径 | 容器内安装路径 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- | --- |
| `system/code_vault_common.py` | `/usr/local/bin/code_vault_common.py` | `root:root` | `0644` | 与宿主机同一份共享校验模块 |
| `system/code-vault-sync` | `/usr/local/bin/code-vault-sync` | `root:root` | `0755` | `sync`/`report` 子命令，仅由宿主机 `pct exec -- runuser -u vs-<name>` 调用 |

容器内每台电脑独立用户与密钥目录（不共用密钥、不共用可写状态目录）：
- 配置：`/etc/code-vault/sync.json`（`root:root`, `0644`；拒绝重复 `host:port` 与重复密钥路径）
- 电脑 `desktop`（UID/GID `1001:1001` → 宿主机 `101001:101001`）：
  - `/var/lib/code-vault-sync/desktop`（`vs-desktop:vs-desktop`, `0700`）
  - `/var/lib/code-vault-sync/desktop/.ssh/{pull_key,report_key,known_hosts}`（`0700`/`0600`/`0644`）

---

## 二、为什么不修改全局 `PermitRootLogin`

- **不要修改客户端 `/etc/ssh/sshd_config` 的全局 `PermitRootLogin`**（保持系统默认 `prohibit-password` 即可）。
- 原因：
  1. 修改全局 `PermitRootLogin` 可能锁死管理员已有的其他 root 密钥登录通道或放开密码登录。
  2. OpenSSH 对 `authorized_keys` 中每把公钥独立生效选项：拉取公钥绑定 `command="/usr/bin/rrsync -ro <rrsync_root>",from="<CT_IP>",restrict`，已将该公钥严格限定为只能从 LXC 容器 `<CT_IP>` 执行只读 `<rrsync_root>` 的 `rrsync`，并关闭转发/PTY/user-rc；宿主机不持有任何客户端 SSH 私钥。
  3. 确认 `/etc/ssh/sshd_config` 未开启 `PermitUserEnvironment`（默认 `no`），如配置了 `AllowUsers` 需允许 `root` 与 `zfsbackup`。

> **关于 `--no-protect-args`**：已在本机运行 `dpkg -L rsync | grep rrsync` 确认路径为 `/usr/bin/rrsync`。`/usr/bin/rrsync` 默认禁用 `-s`（`--protect-args`），因此 `code-vault-sync` 显式使用 `--no-protect-args`。

---

## 三、安装前人工确认清单

1. 确定 LXC 容器 ID（下文以 `CTID=120` 为例）、静态 IP `<CT_IP>`、网关 `<GW_IP>` 与主电脑 `desktop` IP `10.0.0.176`。
2. 确认 PVE `lvs pve/data` 剩余数据空间与元数据空间明显低于 90%，且已下载 Debian 12/13 LXC 模板。
3. 确认 PVE 宿主机 `cat /sys/module/zfs/parameters/zfs_admin_snapshot` 输出为 `0`。
4. 确认非特权容器的 UID 映射起始值（PVE 默认 `100000`，故容器 UID `1001` 对应宿主机 `101001`；可在宿主机核对 `/etc/subuid`）。
5. 独立获取主电脑 SSH 主机指纹用于第二步比对：`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`。

---

## 四、严格安装顺序

> 必须按 **步骤 1（宿主机 + LXC + 本机全部配完，不启 timer） → 步骤 2（独立核对 SSH 指纹） → 步骤 3（手动试跑与恢复验收） → 步骤 4（最后启用宿主机 timer）** 顺序执行。全程 `set -euo pipefail`，任何一步失败立即停止。

### 步骤 1A：PVE 宿主机配置（建 `vault/sources` 与 `vault/sources/desktop`，暂不启用 timer）

```bash
set -euo pipefail

# 1) 检查 zfs_admin_snapshot 必须为 0（并写入 modprobe 配置防重启漂移）
[[ "$(cat /sys/module/zfs/parameters/zfs_admin_snapshot)" == "0" ]]
grep -qs 'zfs_admin_snapshot=0' /etc/modprobe.d/zfs.conf || \
  echo 'options zfs zfs_admin_snapshot=0' >> /etc/modprobe.d/zfs.conf

# 2) 创建 thin LV、ZFS 池、总配额父数据集 vault/sources 与主电脑子数据集 vault/sources/desktop
lvs pve/data
lvcreate -V 200G -T pve/data -n vault-zfs
zpool create -o ashift=12 -O compression=lz4 -O atime=off -O mountpoint=none \
  vault /dev/pve/vault-zfs
zfs create -o mountpoint=none -o quota=180G vault/sources
zfs create -o mountpoint=/vault/sources/desktop -o quota=120G -o snapdir=hidden \
  vault/sources/desktop

# 3) 创建宿主机隔离目录：desktop 挂载点属主 101001:101001，权限严格 0700！
install -d -o root -g root -m 0755 /etc/code-vault /var/lib/code-vault
install -d -o root -g root -m 0700 /var/lib/code-vault/sources
chown 101001:101001 /vault/sources/desktop
chmod 0700 /vault/sources/desktop

# 4) 安装宿主机驱动编排器与 unit（先检查配置文件冲突，暂不启 timer！）
if [[ -e /etc/code-vault/snap.json ]]; then
  echo "ERROR: /etc/code-vault/snap.json already exists; back up and remove before fresh install" >&2
  exit 1
fi
install -o root -g root -m 0644 system/code_vault_common.py /usr/local/sbin/code_vault_common.py
install -o root -g root -m 0755 system/code-vault-snap /usr/local/sbin/code-vault-snap

cat <<'EOF' > /etc/code-vault/snap.json
{
  "ctid": 120,
  "pct_config_path": "/etc/pve/lxc/120.conf",
  "container_sync_bin": "/usr/local/bin/code-vault-sync",
  "sync_timeout_seconds": 900,
  "report_timeout_seconds": 60,
  "parent_dataset": "vault/sources",
  "thinpool": "pve/data",
  "thinpool_stop_percent": 90,
  "pool_stop_percent": 95,
  "quota_stop_percent": 95,
  "keep_all_days": 7,
  "keep_daily_days_floor": 30,
  "min_interval_minutes": 10,
  "host_state_dir": "/var/lib/code-vault/sources",
  "sources": {
    "desktop": {
      "dataset": "vault/sources/desktop",
      "mountpoint": "/vault/sources/desktop",
      "container_user": "vs-desktop",
      "host_uid": 101001,
      "container_mp": "mp0",
      "quota_stop_percent": 95
    }
  }
}
EOF
chown root:root /etc/code-vault/snap.json
chmod 0644 /etc/code-vault/snap.json

install -o root -g root -m 0644 system/code-vault-snap.service /etc/systemd/system/code-vault-snap.service
install -o root -g root -m 0644 system/code-vault-snap.timer /etc/systemd/system/code-vault-snap.timer
systemctl daemon-reload
```

### 步骤 1B：在 PVE 创建非特权 LXC 容器 `code-vault-sync`（无容器 timer，每机独立 `vs-<name>`）

```bash
set -euo pipefail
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

# 仅挂载镜像目录（每台电脑单独 mpN，不再需要 /state 或 /hoststatus bind mount！）
pct set "${CTID}" -mp0 /vault/sources/desktop,mp=/mirror/desktop
pct start "${CTID}"

# 拷贝程序到容器 /usr/local/bin（容器内不安装任何 systemd service/timer）
pct push "${CTID}" system/code_vault_common.py /usr/local/bin/code_vault_common.py --perms 0644
pct push "${CTID}" system/code-vault-sync /usr/local/bin/code-vault-sync --perms 0755

# 进入容器安装依赖、为 desktop 创建独立用户 vs-desktop (UID 1001) 与专属密钥
pct exec "${CTID}" -- bash -euo pipefail -c '
apt-get update
apt-get install -y --no-install-recommends rsync openssh-client python3 ca-certificates

groupadd -g 1001 vs-desktop
useradd -u 1001 -g 1001 --create-home --home-dir /var/lib/code-vault-sync/desktop \
  --shell /usr/sbin/nologin --comment "Isolated vault sync user for desktop" vs-desktop
chmod 0700 /var/lib/code-vault-sync/desktop
id vs-desktop  # 确认 uid=1001(vs-desktop) gid=1001(vs-desktop)，对应宿主机 101001:101001

install -d -o vs-desktop -g vs-desktop -m 0700 /var/lib/code-vault-sync/desktop/.ssh
runuser -u vs-desktop -- ssh-keygen -t ed25519 -N "" -f /var/lib/code-vault-sync/desktop/.ssh/pull_key -C "code-vault-pull:desktop@ct"
runuser -u vs-desktop -- ssh-keygen -t ed25519 -N "" -f /var/lib/code-vault-sync/desktop/.ssh/report_key -C "code-vault-report:desktop@ct"
touch /var/lib/code-vault-sync/desktop/.ssh/known_hosts
chown vs-desktop:vs-desktop /var/lib/code-vault-sync/desktop/.ssh/known_hosts
chmod 0644 /var/lib/code-vault-sync/desktop/.ssh/known_hosts

install -d -o root -g root -m 0755 /etc/code-vault
# 注意：容器镜像根目录固定为代码常量 /mirror/<name>，sync.json 禁止配置 mirror_dir
cat <<EOF > /etc/code-vault/sync.json
{
  "state_dir": "/var/lib/code-vault-sync",
  "delete_alert_min": 20,
  "delete_alert_ratio": 0.10,
  "rsync_timeout": 300,
  "max_delete_ratio": 0.2,
  "ssh_connect_timeout": 15,
  "sources": [
    {
      "name": "desktop",
      "host": "10.0.0.176",
      "port": 22,
      "rrsync_root": "/data",
      "pull_key": "/var/lib/code-vault-sync/desktop/.ssh/pull_key",
      "report_key": "/var/lib/code-vault-sync/desktop/.ssh/report_key",
      "known_hosts": "/var/lib/code-vault-sync/desktop/.ssh/known_hosts"
    }
  ]
}
EOF
chown root:root /etc/code-vault/sync.json
chmod 0644 /etc/code-vault/sync.json

echo "=== desktop PULL PUBKEY (配置到 desktop /root/.ssh/authorized_keys，from=<CT_IP>) ==="
cat /var/lib/code-vault-sync/desktop/.ssh/pull_key.pub
echo "=== desktop REPORT PUBKEY (配置到 desktop /var/lib/zfsbackup/.ssh/authorized_keys，from=<CT_IP>) ==="
cat /var/lib/code-vault-sync/desktop/.ssh/report_key.pub
'
```

### 步骤 1C：主电脑 `desktop` 安全安装（冲突检查、备份、安全换行追加、写入安装清单）

> 以下安全辅助函数保证：① 安装前检查配置与账号冲突；② 追加 `authorized_keys` 前先确保文件以换行符结尾，绝不拼接到管理员原有密钥行；③ 将本次新建账号、新建文件、备份映射和追加的授权行写入 `/var/lib/zfs-autosnap/install-manifest.json`，供回退时精确撤销。

```bash
set -euo pipefail

# BEGIN safe_append_marked_auth_line
safe_append_marked_auth_line() {
  local auth_file="$1"
  local auth_line="$2"
  local marker="${3:- # snapshot-ui:code-vault}"
  local auth_dir ts bak tmp pre_lines post_lines rc match_lines

  if [[ "$auth_line" != *"$marker" ]]; then
    echo "ERROR: auth line must end with marker '${marker}'" >&2
    return 1
  fi
  auth_dir="$(dirname "$auth_file")"
  if [[ -L "$auth_dir" || ! -d "$auth_dir" ]]; then
    echo "ERROR: ssh directory is missing or a symlink: ${auth_dir}" >&2
    return 1
  fi
  if [[ -L "$auth_file" ]]; then
    echo "ERROR: refusing to modify symlink: ${auth_file}" >&2
    return 1
  fi

  ts="$(date +%Y%m%d-%H%M%S)"
  tmp="$(mktemp "${auth_dir}/.authorized_keys.add.XXXXXX")"
  if [[ -f "$auth_file" ]]; then
    bak="$(mktemp "${auth_dir}/authorized_keys.pre-install.${ts}.XXXXXX")"
    cp -p -- "$auth_file" "$bak"
    cmp -s "$auth_file" "$bak" || {
      rm -f -- "$bak" "$tmp"
      echo "ERROR: backup verification failed for ${auth_file}" >&2
      return 1
    }
    set +e
    match_lines="$(grep -Ec "${marker}\$" "$bak")"
    rc=$?
    set -e
    if [[ "$rc" -gt 1 ]]; then
      rm -f -- "$tmp"
      echo "ERROR: grep failed (rc=${rc}) inspecting ${bak}" >&2
      return 1
    fi
    if [[ "$rc" -eq 0 && "$match_lines" -gt 0 ]]; then
      rm -f -- "$tmp"
      echo "ERROR: ${auth_file} already contains marker '${marker}'; aborting to avoid duplicate entry" >&2
      return 1
    fi
    cp -p -- "$bak" "$tmp"
    # B10: If existing file is non-empty and does NOT end with LF (0x0a), append LF first!
    if [[ -s "$tmp" ]]; then
      if [[ "$(tail -c 1 "$tmp" | od -An -tx1 | tr -d ' \n')" != "0a" ]]; then
        printf '\n' >> "$tmp"
      fi
    fi
    chmod --reference="$bak" -- "$tmp"
    if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
      chown --reference="$bak" -- "$tmp"
    fi
  else
    chmod 0600 "$tmp"
  fi

  pre_lines="$(wc -l < "$tmp")"
  printf '%s\n' "$auth_line" >> "$tmp"
  post_lines="$(wc -l < "$tmp")"
  if [[ "$post_lines" -ne $(( pre_lines + 1 )) ]]; then
    rm -f -- "$tmp"
    echo "ERROR: unexpected line count after append (pre=${pre_lines}, post=${post_lines})" >&2
    return 1
  fi

  mv -f -- "$tmp" "$auth_file"
}
# END safe_append_marked_auth_line

# BEGIN safe_install_file
safe_install_file() {
  local src="$1"
  local dst="$2"
  local mode="$3"
  local created_log="$4"
  local src_sha dst_sha

  if [[ -L "$dst" ]]; then
    echo "ERROR: refusing to install over symlink: ${dst}" >&2
    return 1
  fi
  src_sha="$(sha256sum "$src" | awk '{print $1}')"
  if [[ -e "$dst" ]]; then
    if [[ ! -f "$dst" ]]; then
      echo "ERROR: target exists and is not a regular file: ${dst}" >&2
      return 1
    fi
    dst_sha="$(sha256sum "$dst" | awk '{print $1}')"
    if [[ "$src_sha" == "$dst_sha" ]]; then
      echo "INFO: ${dst} already identical (sha256=${dst_sha}); skipping without recording in manifest"
      return 0
    fi
    echo "ERROR: target file already exists with different content: ${dst}; aborting install" >&2
    return 1
  fi
  install -m "$mode" "$src" "$dst"
  if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    chown root:root "$dst"
  fi
  dst_sha="$(sha256sum "$dst" | awk '{print $1}')"
  printf '%s\t%s\n' "$dst" "$dst_sha" >> "$created_log"
}
# END safe_install_file

# BEGIN safe_backup_and_replace
safe_backup_and_replace() {
  local src="$1"
  local dst="$2"
  local mode="$3"
  local backup_log="$4"
  local ts bak new_sha

  if [[ -L "$dst" ]]; then
    echo "ERROR: refusing to replace symlink: ${dst}" >&2
    return 1
  fi
  if [[ ! -f "$dst" ]]; then
    echo "ERROR: expected existing file to back up before replace: ${dst}" >&2
    return 1
  fi
  ts="$(date +%Y%m%d-%H%M%S)"
  bak="$(mktemp "${dst}.pre-install.${ts}.XXXXXX")"
  cp -a -- "$dst" "$bak"
  cmp -s "$dst" "$bak" || {
    rm -f -- "$bak"
    echo "ERROR: backup verification failed for ${dst}" >&2
    return 1
  }
  install -m "$mode" "$src" "$dst"
  if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    chown root:root "$dst"
  fi
  new_sha="$(sha256sum "$dst" | awk '{print $1}')"
  printf '%s\t%s\t%s\n' "$dst" "$bak" "$new_sha" >> "$backup_log"
}
# END safe_backup_and_replace

# 1) 冲突检查：若 config.json 或 install-manifest.json 已存在，立即停止（防止无备份覆盖）
if [[ -e /etc/zfs-autosnap/config.json ]]; then
  echo "ERROR: /etc/zfs-autosnap/config.json already exists; back up and resolve conflict before installing" >&2
  exit 1
fi
if [[ -e /var/lib/zfs-autosnap/install-manifest.json ]]; then
  echo "ERROR: /var/lib/zfs-autosnap/install-manifest.json already exists; roll back or inspect previous install" >&2
  exit 1
fi

# 2) 检查 zfsbackup 账号是否事先已存在（若已存在则不纳入 created_users，且校验冲突）
CREATED_ZFSBACKUP="false"
if id zfsbackup >/dev/null 2>&1; then
  echo "ERROR: user 'zfsbackup' already exists; inspect before installing (if intentionally reusing, confirm manually)" >&2
  exit 1
else
  useradd --system --create-home --home-dir /var/lib/zfsbackup \
    --shell /bin/sh --comment "Restricted ZFS vault config/report agent" zfsbackup
  passwd -l zfsbackup
  CREATED_ZFSBACKUP="true"
fi

# 3) 带时间戳备份旧脚本，并按冲突保护安装新文件（仅记录本次实际新建文件及其 sha256）
CREATED_LOG="$(mktemp /tmp/snapui-created.XXXXXX)"
BACKUP_LOG="$(mktemp /tmp/snapui-backup.XXXXXX)"
trap 'rm -f -- "$CREATED_LOG" "$BACKUP_LOG"' EXIT

if [[ -f /usr/local/sbin/zfs-autosnap ]]; then
  safe_backup_and_replace system/zfs-autosnap /usr/local/sbin/zfs-autosnap 0755 "$BACKUP_LOG"
else
  safe_install_file system/zfs-autosnap /usr/local/sbin/zfs-autosnap 0755 "$CREATED_LOG"
fi
safe_install_file system/zfs-autosnap-admin /usr/local/sbin/zfs-autosnap-admin 0755 "$CREATED_LOG"
safe_install_file system/zfs-vault-agent /usr/local/sbin/zfs-vault-agent 0755 "$CREATED_LOG"
safe_install_file system/org.ppbox.zfs-autosnap.policy \
  /usr/share/polkit-1/actions/org.ppbox.zfs-autosnap.policy 0644 "$CREATED_LOG"

# 4) 初始化配置与状态目录（明确写入 source_name: "desktop" 和 root: "/data"）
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
    "source_name": "desktop",
    "root": "/data",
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

# 5) 写入本机可信「目录 -> 数据集」映射（会拒绝未挂载子数据集并校验 findmnt）
/usr/local/sbin/zfs-autosnap-admin seed-map

# 6) 配置目录与 authorized_keys（使用 safe_append_marked_auth_line 确保独立成行）
install -d -o zfsbackup -g zfsbackup -m 0755 /var/lib/zfs-autosnap/vault
install -d -o spp -g spp -m 0755 /var/lib/zfs-autosnap/vault-request
install -d -o zfsbackup -g zfsbackup -m 0700 /var/lib/zfsbackup/.ssh
cat <<'EOF' > /var/lib/zfsbackup/.ssh/authorized_keys
from="<CT_IP>",command="/usr/local/sbin/zfs-vault-agent",no-pty,no-port-forwarding,no-agent-forwarding,no-X11-forwarding,restrict <粘贴 desktop report_key.pub 整行> # snapshot-ui:code-vault
EOF
chown zfsbackup:zfsbackup /var/lib/zfsbackup/.ssh/authorized_keys
chmod 0600 /var/lib/zfsbackup/.ssh/authorized_keys

install -d -o root -g root -m 0700 /root/.ssh
ROOT_AUTH_LINE='command="/usr/bin/rrsync -ro /data",from="<CT_IP>",restrict <粘贴 desktop pull_key.pub 整行> # snapshot-ui:code-vault'
safe_append_marked_auth_line /root/.ssh/authorized_keys "$ROOT_AUTH_LINE"

# 7) 写入安装清单 /var/lib/zfs-autosnap/install-manifest.json（只记录本次实际创建文件及其 sha256 与带时间戳备份）
python3 - "$CREATED_ZFSBACKUP" "$CREATED_LOG" "$BACKUP_LOG" <<'PY'
import datetime, json, os, sys
created_users = ["zfsbackup"] if sys.argv[1] == "true" else []
created_files = []
with open(sys.argv[2], encoding="utf-8") as fh:
    for line in fh:
        line = line.rstrip("\n")
        if not line:
            continue
        path, sha = line.split("\t", 1)
        created_files.append({"path": path, "sha256": sha})
backed_up_files = []
with open(sys.argv[3], encoding="utf-8") as fh:
    for line in fh:
        line = line.rstrip("\n")
        if not line:
            continue
        path, bak, new_sha = line.split("\t", 2)
        backed_up_files.append({"path": path, "backup": bak, "installed_sha256": new_sha})
manifest = {
    "schema_version": 2,
    "installed_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "created_users": created_users,
    "created_files": created_files,
    "backed_up_files": backed_up_files,
    "authorized_keys_entries": [
        {"file": "/root/.ssh/authorized_keys", "marker": " # snapshot-ui:code-vault"}
    ],
}
tmp = "/var/lib/zfs-autosnap/.install-manifest.json.tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(manifest, fh, indent=2)
    fh.write("\n")
os.chmod(tmp, 0o644)
os.replace(tmp, "/var/lib/zfs-autosnap/install-manifest.json")
PY
```

### 步骤 2：独立核对 SSH 主机指纹（写入该电脑专属 known_hosts）

1. **在主电脑**打印 ED25519 主机指纹：`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`
2. **在容器内**抓取并**人工逐字核对一致**后写入 `/var/lib/code-vault-sync/desktop/.ssh/known_hosts`：
   ```bash
   pct exec "${CTID}" -- bash -euo pipefail -c '
   ssh-keyscan -p 22 -t ed25519 10.0.0.176 > /tmp/desktop_hostkey.pub
   ssh-keygen -lf /tmp/desktop_hostkey.pub
   # 确认 SHA256 指纹与主电脑完全一致后执行：
   cat /tmp/desktop_hostkey.pub > /var/lib/code-vault-sync/desktop/.ssh/known_hosts
   chown vs-desktop:vs-desktop /var/lib/code-vault-sync/desktop/.ssh/known_hosts
   chmod 0644 /var/lib/code-vault-sync/desktop/.ssh/known_hosts
   rm -f /tmp/desktop_hostkey.pub
   '
   ```

### 步骤 3：手动试跑一次并完成恢复验收

1. **在主电脑**试跑 `zfs-autosnap` 与只读 `vault-preview`：
   ```bash
   /usr/local/sbin/zfs-autosnap hourly
   cat /var/lib/zfs-autosnap/status.json
   /usr/local/sbin/zfs-autosnap-admin vault-preview /data/projects --depth 2
   ```
2. **在 PVE 宿主机**手动运行一次 `code-vault-snap`（它将顺序驱动容器拉取 → 拍快照加锁 → 发回报告）：
   ```bash
   /usr/local/sbin/code-vault-snap
   zfs list -t snapshot -o name,creation,createtxg,guid,codevault:complete,codevault:run_id -s createtxg -d 1 vault/sources/desktop
   zfs holds -H "$(zfs list -H -t snapshot -o name -s createtxg -d 1 vault/sources/desktop | tail -n 1)"
   ```
3. **在主电脑**核对 `/var/lib/zfs-autosnap/vault/vault.json`：确认 `"schema_version": 2`、`"source": "desktop"`、`"status": "backed_up"`、`"ok": true`、`last_success` 非空且 `snapshots` 按时间从新到旧排列。
4. **执行一次恢复验收**：按「六、从宿主机 `.zfs/snapshot` 手动找回文件」演练恢复一个小目录到本机 `/data/restore/vault-<快照名>/`，核对无误后清理该演练目录。

### 步骤 4：最后启用宿主机定时器（容器内无 timer）

```bash
# 仅在 PVE 宿主机启用唯一 timer：
systemctl enable --now code-vault-snap.timer
systemctl list-timers code-vault-snap.timer
```

---

## 五、手动添加一台电脑

> 供第二阶段一次性加入码实现前临时使用。下面以新增电脑名 `laptop`（须满足 `^[a-z0-9][a-z0-9-]{0,31}$`）、IP `10.0.0.180`、SSH 端口 `22`、`rrsync_root=/home/alice`、分配配额 `50G`、容器 UID `1002`（宿主机 UID `101002`）、挂载槽位 `mp1` 为例。

### 1. 在 PVE 宿主机创建子数据集、设置配额并 `chown` + `chmod 0700`

```bash
set -euo pipefail
NEW_NAME="laptop"
NEW_HOST_UID=101002

zfs create -o mountpoint="/vault/sources/${NEW_NAME}" -o quota=50G -o snapdir=hidden \
  "vault/sources/${NEW_NAME}"
chown "${NEW_HOST_UID}:${NEW_HOST_UID}" "/vault/sources/${NEW_NAME}"
chmod 0700 "/vault/sources/${NEW_NAME}"
```

### 2. 为容器追加 bind mount、创建独立用户 `vs-laptop` 与专属密钥，并重启容器

```bash
set -euo pipefail
CTID=120
NEW_NAME="laptop"
NEW_CT_UID=1002

# 确认未使用的 mp 编号（示例为 mp1）
pct config "${CTID}" | grep -E '^mp[0-9]+:' || true
pct set "${CTID}" -mp1 "/vault/sources/${NEW_NAME},mp=/mirror/${NEW_NAME}"
pct reboot "${CTID}"

pct exec "${CTID}" -- bash -euo pipefail -c "
groupadd -g ${NEW_CT_UID} vs-${NEW_NAME}
useradd -u ${NEW_CT_UID} -g ${NEW_CT_UID} --create-home --home-dir /var/lib/code-vault-sync/${NEW_NAME} \
  --shell /usr/sbin/nologin --comment 'Isolated vault sync user for ${NEW_NAME}' vs-${NEW_NAME}
chmod 0700 /var/lib/code-vault-sync/${NEW_NAME}
install -d -o vs-${NEW_NAME} -g vs-${NEW_NAME} -m 0700 /var/lib/code-vault-sync/${NEW_NAME}/.ssh
runuser -u vs-${NEW_NAME} -- ssh-keygen -t ed25519 -N '' -f /var/lib/code-vault-sync/${NEW_NAME}/.ssh/pull_key -C 'code-vault-pull:${NEW_NAME}@ct'
runuser -u vs-${NEW_NAME} -- ssh-keygen -t ed25519 -N '' -f /var/lib/code-vault-sync/${NEW_NAME}/.ssh/report_key -C 'code-vault-report:${NEW_NAME}@ct'
touch /var/lib/code-vault-sync/${NEW_NAME}/.ssh/known_hosts
chown vs-${NEW_NAME}:vs-${NEW_NAME} /var/lib/code-vault-sync/${NEW_NAME}/.ssh/known_hosts
chmod 0644 /var/lib/code-vault-sync/${NEW_NAME}/.ssh/known_hosts
cat /var/lib/code-vault-sync/${NEW_NAME}/.ssh/pull_key.pub
cat /var/lib/code-vault-sync/${NEW_NAME}/.ssh/report_key.pub
"
```

### 3. 在 `snap.json` 和 `sync.json` 各新增一条登记

1. **在 PVE 宿主机**编辑 `/etc/code-vault/snap.json`，在 `sources` 下新增（`host_uid` 与 `container_mp` 不得与其他电脑重复）：
   ```json
   "laptop": {
     "dataset": "vault/sources/laptop",
     "mountpoint": "/vault/sources/laptop",
     "container_user": "vs-laptop",
     "host_uid": 101002,
     "container_mp": "mp1",
     "quota_stop_percent": 95
   }
   ```
2. **在 LXC 容器内**编辑 `/etc/code-vault/sync.json`，在 `sources` 数组追加（`host:port` 与密钥路径均不得与其他电脑重复）：
   ```json
   {
     "name": "laptop",
     "host": "10.0.0.180",
     "port": 22,
     "rrsync_root": "/home/alice",
     "pull_key": "/var/lib/code-vault-sync/laptop/.ssh/pull_key",
     "report_key": "/var/lib/code-vault-sync/laptop/.ssh/report_key",
     "known_hosts": "/var/lib/code-vault-sync/laptop/.ssh/known_hosts"
   }
   ```

### 4. 在新电脑上安装 `zfs-vault-agent` 与 `authorized_keys`，并核对主机指纹

1. **在新电脑 (`10.0.0.180`)** 按步骤 1C 安装 `rsync`（确认 `/usr/bin/rrsync`）、`zfs-vault-agent` 与目录，写 `/etc/zfs-autosnap/config.json`：
   - `"source_name": "laptop"`（强制绑定本机身份，防跨机报告写入）；
   - `"root": "/home/alice"`，且 `dirs` 均位于 `/home/alice/` 之下（如 `["/home/alice/code"]`）。
2. **在新电脑**使用 `safe_append_marked_auth_line` 配置 `laptop` 专属公钥：
   - `/var/lib/zfsbackup/.ssh/authorized_keys`：`from="<CT_IP>",command="/usr/local/sbin/zfs-vault-agent",...,restrict <laptop report_key.pub> # snapshot-ui:code-vault`
   - `/root/.ssh/authorized_keys`：`command="/usr/bin/rrsync -ro /home/alice",from="<CT_IP>",restrict <laptop pull_key.pub> # snapshot-ui:code-vault`
3. **独立核对主机指纹**并写入 `/var/lib/code-vault-sync/laptop/.ssh/known_hosts`。
4. **在 PVE 宿主机**手动执行 `/usr/local/sbin/code-vault-snap`，确认 `vault/sources/laptop` 已生成带 `vault` 锁快照且新电脑 `vault.json` 的 `status` 为 `"backed_up"`、`source` 为 `"laptop"`。

---

## 六、从宿主机 `.zfs/snapshot` 手动找回文件

> **安全原则**：在 **PVE 宿主机**直接读取只读快照目录（不要从容器内推回），且不要直接覆盖客户端现网目录；恢复前先确认目标目录不是指向外部的符号链接。

1. **在 PVE 宿主机**查看快照并检查符号链接：
   ```bash
   SRC_NAME="desktop"
   zfs list -t snapshot -o name,creation,createtxg,guid -s createtxg -d 1 "vault/sources/${SRC_NAME}"

   SNAP="code-20261213-000000"
   SRC_SUB="/vault/sources/${SRC_NAME}/.zfs/snapshot/${SNAP}/data/projects/my-project"

   test ! -L "/vault/sources/${SRC_NAME}/.zfs/snapshot/${SNAP}/data"
   test ! -L "/vault/sources/${SRC_NAME}/.zfs/snapshot/${SNAP}/data/projects"
   test ! -L "${SRC_SUB}"
   test -d "${SRC_SUB}"
   find "${SRC_SUB}" -type l -ls
   ```
2. **在本机**创建完整隔离恢复目录：
   ```bash
   SNAP="code-20261213-000000"
   mkdir -p "/data/restore/vault-${SNAP}/data/projects/my-project"
   ```
3. **在 PVE 宿主机**使用管理员交互 SSH 会话推回本机恢复目录（**不加 `--delete`**）：
   ```bash
   rsync -rlptD --info=progress2 \
     "${SRC_SUB}/" \
     "spp@10.0.0.176:/data/restore/vault-${SNAP}/data/projects/my-project/"
   ```
4. **在本机**核对内容无误后再手动迁回业务目录。

---

## 七、安全回退步骤（按安装清单精确撤销）

> **重要约束**：
> - 先停止宿主机和本机定时器再操作；
> - 严格按 `/var/lib/zfs-autosnap/install-manifest.json` 撤销：只有清单 `created_users` 里记录为本次新建的账号才会 `userdel -r`，**事先已存在的账号绝不删除**；
> - `/root/.ssh/authorized_keys` 在 `/root/.ssh` 内拒绝符号链接、先备份校验、用 `mktemp` 移除精确标记行，绝不清空原有管理员密钥；
> - **保留宿主机 `/var/lib/code-vault/sources/` 下各电脑状态文件**与 `vault/sources` ZFS 快照，不要批量释放锁，也不要吞错（禁止 `|| true`）。

### 1. 先停止定时器

```bash
# 在 PVE 宿主机：
systemctl disable --now code-vault-snap.timer
```

若本机也要回退到旧版 bash `zfs-autosnap`，先暂停本机定时器：
```bash
systemctl stop zfs-autosnap-frequent.timer zfs-autosnap-hourly.timer zfs-autosnap-daily.timer zfs-autosnap-weekly.timer
```

### 2. 客户端按清单精确回退

```bash
set -euo pipefail

# BEGIN remove_root_marked_auth_lines
remove_root_marked_auth_lines() {
  local auth_file="${1:-/root/.ssh/authorized_keys}"
  local marker="${2:- # snapshot-ui:code-vault}"
  local auth_dir tag_re ts bak tmp orig_lines match_lines new_lines rc

  tag_re="${marker}\$"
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

# BEGIN rollback_from_manifest
rollback_from_manifest() {
  local manifest_path="${1:-/var/lib/zfs-autosnap/install-manifest.json}"
  local userdel_cmd="${2:-userdel}"

  if [[ -L "$manifest_path" || ! -f "$manifest_path" ]]; then
    echo "ERROR: install manifest missing or symlink: ${manifest_path}" >&2
    return 1
  fi

  # 1) Remove only authorized_keys entries listed in manifest
  while IFS=$'\t' read -r auth_file marker; do
    [[ -n "$auth_file" ]] || continue
    remove_root_marked_auth_lines "$auth_file" "$marker"
  done < <(python3 - "$manifest_path" <<'PY'
import json, sys
m = json.load(open(sys.argv[1], encoding="utf-8"))
for e in m.get("authorized_keys_entries", []):
    print(f"{e['file']}\t{e['marker']}")
PY
  )

  # 2) Restore backed-up files listed in manifest (verify timestamped backup exists and is non-symlink)
  while IFS=$'\t' read -r target_f bak_f exp_sha; do
    [[ -n "$target_f" ]] || continue
    if [[ -L "$target_f" || -L "$bak_f" || ! -f "$bak_f" ]]; then
      echo "ERROR: invalid backup restore entry: ${target_f} <- ${bak_f}" >&2
      return 1
    fi
    if [[ -n "$exp_sha" && -f "$target_f" ]]; then
      local cur_sha
      cur_sha="$(sha256sum "$target_f" | awk '{print $1}')"
      if [[ "$cur_sha" != "$exp_sha" ]]; then
        echo "WARNING: preserving modified ${target_f} (sha256 mismatch: expected ${exp_sha}, actual ${cur_sha}); backup remains at ${bak_f}" >&2
        continue
      fi
    fi
    cp -a -- "$bak_f" "$target_f"
  done < <(python3 - "$manifest_path" <<'PY'
import json, sys
m = json.load(open(sys.argv[1], encoding="utf-8"))
bu = m.get("backed_up_files", [])
if isinstance(bu, dict):
    for k, v in bu.items():
        print(f"{k}\t{v}\t")
elif isinstance(bu, list):
    for e in bu:
        print(f"{e['path']}\t{e['backup']}\t{e.get('installed_sha256', '')}")
PY
  )

  # 3) Remove ONLY files created by this install AND whose sha256 still matches (preserve modified files with notice!)
  while IFS=$'\t' read -r created_f expected_sha; do
    [[ -n "$created_f" ]] || continue
    if [[ -L "$created_f" ]]; then
      echo "ERROR: refusing to remove symlink listed in manifest: ${created_f}" >&2
      return 1
    fi
    if [[ ! -f "$created_f" ]]; then
      continue
    fi
    if [[ -z "$expected_sha" ]]; then
      echo "WARNING: manifest entry for ${created_f} missing sha256; preserving file" >&2
      continue
    fi
    local actual_sha
    actual_sha="$(sha256sum "$created_f" | awk '{print $1}')"
    if [[ "$actual_sha" != "$expected_sha" ]]; then
      echo "WARNING: preserving modified file ${created_f} (sha256 mismatch: expected ${expected_sha}, actual ${actual_sha})" >&2
      continue
    fi
    rm -f -- "$created_f"
  done < <(python3 - "$manifest_path" <<'PY'
import json, sys
m = json.load(open(sys.argv[1], encoding="utf-8"))
for item in m.get("created_files", []):
    if isinstance(item, dict):
        print(f"{item['path']}\t{item.get('sha256', '')}")
    elif isinstance(item, str):
        print(f"{item}\t")
PY
  )

  # 4) Remove ONLY users explicitly created during this install (NEVER delete pre-existing accounts!)
  while IFS= read -r created_u; do
    [[ -n "$created_u" ]] || continue
    "$userdel_cmd" -r "$created_u"
  done < <(python3 - "$manifest_path" <<'PY'
import json, sys
m = json.load(open(sys.argv[1], encoding="utf-8"))
for u in m.get("created_users", []):
    print(u)
PY
  )
}
# END rollback_from_manifest

rollback_from_manifest /var/lib/zfs-autosnap/install-manifest.json

# 检查本机带锁快照（仅查看，不批量解锁）
zfs list -H -t snapshot -o name -d 1 rpool/DATA rpool/USERDATA/home_j9vkcm | while read -r s; do
  zfs holds -H "$s"
done

# 恢复本机定时器
systemctl start zfs-autosnap-frequent.timer zfs-autosnap-hourly.timer zfs-autosnap-daily.timer zfs-autosnap-weekly.timer
```

### 3. PVE 宿主机与容器回退（保留宿主机各电脑状态文件与保险库快照）

```bash
# 停机并按需销毁容器（bind mount 的宿主机目录与 ZFS 数据集不受影响）
pct stop "${CTID}"
# 如确认不再需要容器可再手动执行：pct destroy "${CTID}"

# 移除宿主机程序与 unit（保留 /var/lib/code-vault/sources/ 与 /vault/sources/）
rm -f /etc/systemd/system/code-vault-snap.timer \
      /etc/systemd/system/code-vault-snap.service \
      /usr/local/sbin/code-vault-snap \
      /usr/local/sbin/code_vault_common.py
systemctl daemon-reload
```
