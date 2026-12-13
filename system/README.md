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
PVE 宿主机 (<PVE_IP>，root，唯一 timer：code-vault-snap.timer 每 5 分钟按电脑顺序执行)
  ├── 父数据集 vault/sources（总 quota 180G），子数据集 vault/sources/<name>（独立 quota，snapdir=hidden）
  ├── 校验 zfs_admin_snapshot == 0、thinpool、父/子配额、挂载/findmnt、0700+UID+LXC mp 三者一致
  ├── 1) 宿主机先按 fail-closed 扫描 /proc（同时匹配 host_uid 与 container_cgroup_prefix cgroup v2 路径），扫不清或发现残留即判 failed（不调用 sync、不拍照、不清理）；随后校验 min_interval_minutes 限流（限流轮次绝不调用 sync，仅可为未送达旧报告重发 report）
  ├── 2) pct exec <ctid> -- env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin LANG=C.UTF-8 runuser -u vs-<name> -- code-vault-sync sync --source <name> --run-id <id>（mirror 固定为代码常量 /mirror/<name>，无生产环境覆盖开关；同步结束前原子写入并 fsync /mirror/<name>/.code-vault-run）
  ├── 3) 退出后立即再扫 /proc+cgroup 清零残留进程；pct 非 0 退出码一律判 failed；严格校验 stdout JSON（拒重复键/孤立代理字符、run_id 与全部来源字段一致、结构化异常与固定枚举 truncated_fields、目录与统计齐全）
  ├── 4) 拍快照前复核零写入进程并核对宿主机 <mountpoint>/.code-vault-run 与本轮 run_id 一致，随后拍快照写入 ZFS 属性 codevault:complete=1|0 与 codevault:run_id=<id>，先落盘 held=false，再加 hold vault 并改为 held=true；每日稀疏化优先保留 complete 版本
  └── 5) 仅在尝试过同步的轮次经 code-vault-sync report 发回 v2 契约报告（backed_up | partial | failed，异常理由由宿主机按固定模板生成，紧凑 JSON ≤256KB；agent 写盘全程持有 .vault.lock 互斥锁）
```

> **残余风险说明（B4 / 报告无签名）**：每台电脑在容器内使用独立的非特权用户 `vs-<name>`、独立的拉取/汇报密钥以及 `0700` 权限的 `/mirror/<name>` 挂载点，且宿主机校验 `host_uid` 属于容器非特权映射区间并不与宿主机 `/etc/passwd` 冲突，普通同步用户彼此无法越权读写；但若容器内部 `root` 被攻破，攻击者仍可跨 `vs-<name>` 用户访问容器内各电脑的镜像与 SSH 密钥，亦可能伪造发回本机的 `vault.json` 报告（本方案不做报告签名，属于已接受的容器 root 风险）。即便如此，**历史 ZFS 快照与 `vault` hold 均由离线宿主机控制**（且 `zfs_admin_snapshot=0`、`snapdir=hidden`、容器无 ZFS 工具），容器内即使拿到 root 也无法删除任何历史快照。

### 1. 本机（主电脑 `desktop`，IP `<PC_IP>`，桌面用户 `<desktop-user>`）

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
| `/var/lib/zfs-autosnap/install-manifest.json` | `root:root` | `0644` | 客户端安装清单（记录本次新建账号标识、新建文件 SHA256、新建空目录和追加的授权行，供精确回退使用） |
| `/var/lib/zfs-autosnap/status.json` | `root:root` | `0644` | `zfs-autosnap` 运行状态 |
| `/var/lib/zfs-autosnap/vault` | `zfsbackup:zfsbackup` | `0755` | 保险库回传报告目录 |
| `/var/lib/zfs-autosnap/vault/vault.json` | `zfsbackup:zfsbackup` | `0644` | `zfs-vault-agent report` 原子写入的本电脑专属保险库报告 |
| `/var/lib/zfs-autosnap/vault-request` | `<desktop-user>:<主组>` | `0755` | 免密码立即备份请求目录（桌面用户原子写入 `request` nonce，≤64 字节） |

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
| `/var/lib/code-vault/install-manifest.json` | `root:root` | `0644` | PVE 宿主机安装清单（记录本次新建程序、unit、配置 SHA256 与新建目录，供精确回退使用） |
| `/var/lib/code-vault/sources/<name>.json` | `root:root` | `0600` | 宿主机私有权威状态（目录 `0700`，容器完全不可见；回退时务必保留） |
| `/etc/code-vault/snap.json` | `root:root` | `0644` | 宿主机配置（`ctid`、`pct_config_path`、`container_cgroup_prefix`、`sources` 含 `host_uid`/`container_mp`） |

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

1. 确定 LXC 容器 ID（下文以 `CTID=120` 为例）、静态 IP `<CT_IP>`、网关 `<GW_IP>` 与主电脑 `desktop` IP `<PC_IP>`。
2. 确认 PVE `lvs pve/data` 剩余数据空间与元数据空间明显低于 90%，且已下载 Debian 12/13 LXC 模板。
3. 确认 PVE 宿主机 `cat /sys/module/zfs/parameters/zfs_admin_snapshot` 输出为 `0`。
4. 确认非特权容器的 UID 映射起始值（PVE 默认 `100000`，故容器 UID `1001` 对应宿主机 `101001`；可在宿主机核对 `/etc/subuid`）。
5. 容器启动后核对其真实 cgroup v2 路径：`cat /proc/$(lxc-info -n 120 -p -H)/cgroup`（应输出 `0::/lxc/120` 或以 `/lxc/120/` 开头；若宿主机 cgroup 前缀不同，须同步修改 `/etc/code-vault/snap.json` 中的 `container_cgroup_prefix`）。
6. 独立获取主电脑 SSH 主机指纹用于第二步比对：`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`。

---

## 四、严格安装顺序

> 必须按 **步骤 1（宿主机 + LXC + 本机全部配完，不启 timer） → 步骤 2（独立核对 SSH 指纹） → 步骤 3（手动试跑与恢复验收） → 步骤 4（最后启用宿主机 timer）** 顺序执行。全程 `set -euo pipefail`，任何一步失败立即停止。

### 通用安全安装辅助函数（PVE 宿主机与客户端共用）

> 首次安装采用**统一目标预检 + 存在即停**策略：
> - 宿主机与客户端的每一个目标文件（程序、systemd unit、配置文件、Polkit 策略、`zfsbackup` 的 `authorized_keys`）都先通过 `precheck_install_file` 统一预检，全部通过后才执行任何写盘操作（包括宿主机 `/etc/modprobe.d/zfs.conf`），再通过 `safe_install_file` 安装；
> - **目标已存在即停止（无论内容是否相同）**，不再跳过已有文件，也不做「备份后替换」（后续升级另行编写升级流程）；
> - `seed-map` 在独立的 `mktemp -d` 暂存目录内通过 `ZFS_AUTOSNAP_CONFIG=<暂存目录>/config.json` 执行，`.bak` 仅产生于暂存目录并随暂存目录删除，最终配置由 `safe_install_file` 安装到 `/etc/zfs-autosnap/config.json`，清单中记录最终配置的 SHA256；
> - 创建账号前使用 `check_account_clean_for_install` 检查：账号已存在、家目录已存在或 `authorized_keys` 已存在（即使账号不存在），均立即停止；
> - 清单由同目录 `mktemp` 排他创建临时文件后原子重命名落盘，记录 `users`（含 `created_by_install` 布尔值）、`created_files`（含 `sha256`）、`created_dirs`（仅本次新建目录）及 `authorized_keys_entries`。

```bash
# BEGIN precheck_install_file
precheck_install_file() {
  local src="$1"
  local dst="$2"

  if [[ ! -f "$src" ]]; then
    echo "ERROR: missing install source file: ${src}" >&2
    return 1
  fi
  if [[ -L "$dst" || -e "$dst" ]]; then
    echo "ERROR: target already exists: ${dst}; aborting fresh install" >&2
    return 1
  fi
  return 0
}
# END precheck_install_file

# BEGIN safe_install_file
safe_install_file() {
  local src="$1"
  local dst="$2"
  local mode="$3"
  local created_log="$4"
  local owner="${5:-root}"
  local group="${6:-root}"
  local dst_sha

  precheck_install_file "$src" "$dst" || return 1
  install -m "$mode" "$src" "$dst"
  if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    chown "${owner}:${group}" "$dst"
  fi
  dst_sha="$(sha256sum "$dst" | awk '{print $1}')"
  printf '%s\t%s\n' "$dst" "$dst_sha" >> "$created_log"
}
# END safe_install_file

# BEGIN prepare_seeded_config
prepare_seeded_config() {
  local raw_cfg="$1"
  local admin_bin="$2"
  local out_cfg="$3"
  local seed_dir

  if [[ ! -f "$raw_cfg" ]]; then
    echo "ERROR: missing raw config file: ${raw_cfg}" >&2
    return 1
  fi
  seed_dir="$(mktemp -d /tmp/snapui-seed-map.XXXXXX)"
  cp -- "$raw_cfg" "${seed_dir}/config.json"
  if ! ZFS_AUTOSNAP_CONFIG="${seed_dir}/config.json" "$admin_bin" seed-map >/dev/null; then
    rm -rf -- "$seed_dir"
    echo "ERROR: seed-map failed in isolated staging directory; /etc was not modified" >&2
    return 1
  fi
  cp -- "${seed_dir}/config.json" "$out_cfg"
  rm -rf -- "$seed_dir"
}
# END prepare_seeded_config

# BEGIN safe_mkdir_tracked
safe_mkdir_tracked() {
  local dir="$1"
  local mode="$2"
  local owner="$3"
  local group="$4"
  local dirs_log="$5"
  local parent

  if [[ -L "$dir" ]]; then
    echo "ERROR: refusing to use symlink directory: ${dir}" >&2
    return 1
  fi
  if [[ -e "$dir" ]]; then
    if [[ ! -d "$dir" ]]; then
      echo "ERROR: path exists and is not a directory: ${dir}" >&2
      return 1
    fi
    return 0
  fi
  parent="$(dirname "$dir")"
  if [[ "$parent" != "$dir" && ! -d "$parent" ]]; then
    safe_mkdir_tracked "$parent" 0755 root root "$dirs_log"
  fi
  mkdir -m "$mode" "$dir"
  if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    chown "${owner}:${group}" "$dir"
  fi
  printf '%s\n' "$dir" >> "$dirs_log"
}
# END safe_mkdir_tracked

# BEGIN check_account_clean_for_install
check_account_clean_for_install() {
  local username="$1"
  local home_dir="$2"
  local auth_keys_path="${3:-${home_dir}/.ssh/authorized_keys}"
  local id_cmd="${4:-id}"

  if "$id_cmd" "$username" >/dev/null 2>&1; then
    echo "ERROR: user '${username}' already exists; aborting fresh install" >&2
    return 1
  fi
  if [[ -e "$home_dir" || -L "$home_dir" ]]; then
    echo "ERROR: home directory '${home_dir}' already exists (even if user '${username}' does not); aborting install" >&2
    return 1
  fi
  if [[ -e "${home_dir}/.ssh" || -L "${home_dir}/.ssh" ]]; then
    echo "ERROR: leftover SSH directory '${home_dir}/.ssh' already exists; aborting install" >&2
    return 1
  fi
  if [[ -e "$auth_keys_path" || -L "$auth_keys_path" ]]; then
    echo "ERROR: leftover authorized_keys '${auth_keys_path}' already exists; aborting install" >&2
    return 1
  fi
  return 0
}
# END check_account_clean_for_install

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

# BEGIN write_install_manifest
write_install_manifest() {
  local manifest_path="$1"
  local users_log="$2"
  local created_files_log="$3"
  local created_dirs_log="$4"
  local auth_entries_log="$5"
  local parent base tmp

  if [[ -L "$manifest_path" || -e "$manifest_path" ]]; then
    echo "ERROR: install manifest already exists: ${manifest_path}; aborting" >&2
    return 1
  fi
  parent="$(dirname "$manifest_path")"
  base="$(basename "$manifest_path")"
  if [[ -L "$parent" || ! -d "$parent" ]]; then
    echo "ERROR: manifest parent directory is missing or a symlink: ${parent}" >&2
    return 1
  fi

  # Exclusively create random temp file in same directory (O_CREAT|O_EXCL via mktemp) before atomic rename.
  tmp="$(mktemp "${parent}/.${base}.XXXXXX")"
  if ! python3 - "$tmp" "$users_log" "$created_files_log" "$created_dirs_log" "$auth_entries_log" <<'PY'
import datetime, json, os, sys

tmp_path, users_log, files_log, dirs_log, auth_log = sys.argv[1:6]
users = []
with open(users_log, encoding="utf-8") as fh:
    for raw in fh:
        line = raw.rstrip("\n")
        if not line:
            continue
        uname, created_flag = line.split("\t", 1)
        users.append({"name": uname, "created_by_install": created_flag == "true"})

created_files = []
with open(files_log, encoding="utf-8") as fh:
    for raw in fh:
        line = raw.rstrip("\n")
        if not line:
            continue
        path, sha = line.split("\t", 1)
        created_files.append({"path": path, "sha256": sha})

created_dirs = []
with open(dirs_log, encoding="utf-8") as fh:
    for raw in fh:
        d = raw.rstrip("\n")
        if d and d not in created_dirs:
            created_dirs.append(d)

auth_entries = []
with open(auth_log, encoding="utf-8") as fh:
    for raw in fh:
        line = raw.rstrip("\n")
        if not line:
            continue
        af, marker = line.split("\t", 1)
        auth_entries.append({"file": af, "marker": marker})

manifest = {
    "schema_version": 3,
    "installed_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "users": users,
    "created_files": created_files,
    "created_dirs": created_dirs,
    "authorized_keys_entries": auth_entries,
}
with open(tmp_path, "w", encoding="utf-8") as fh:
    json.dump(manifest, fh, indent=2)
    fh.write("\n")
    fh.flush()
    os.fsync(fh.fileno())
os.chmod(tmp_path, 0o644)
PY
  then
    rm -f -- "$tmp"
    return 1
  fi

  if [[ -L "$manifest_path" || -e "$manifest_path" ]]; then
    rm -f -- "$tmp"
    echo "ERROR: install manifest appeared concurrently: ${manifest_path}; aborting" >&2
    return 1
  fi
  mv -n -- "$tmp" "$manifest_path"
  if [[ -e "$tmp" ]]; then
    rm -f -- "$tmp"
    echo "ERROR: refusing to overwrite existing manifest: ${manifest_path}" >&2
    return 1
  fi
}
# END write_install_manifest
```

### 步骤 1A：PVE 宿主机配置（建 `vault/sources` 与 `vault/sources/desktop`，统一冲突预检，暂不启用 timer）

```bash
set -euo pipefail
# 先加载上方「通用安全安装辅助函数」后再执行本节

# 1) 只读预检：检查宿主机安装清单不存在且 zfs_admin_snapshot 必须为 0（不修改任何系统文件！）
if [[ -e /var/lib/code-vault/install-manifest.json || -L /var/lib/code-vault/install-manifest.json ]]; then
  echo "ERROR: /var/lib/code-vault/install-manifest.json already exists; roll back or inspect previous install" >&2
  exit 1
fi
[[ "$(cat /sys/module/zfs/parameters/zfs_admin_snapshot)" == "0" ]]

# 2) 先生成暂存 snap.json 并对全部 5 个宿主机安装目标统一预检（任何已存在目标即报错停止，不改任何文件！）
HOST_STAGE="$(mktemp -d /tmp/snapui-host-stage.XXXXXX)"
HOST_USERS_LOG="${HOST_STAGE}/users.log"
HOST_FILES_LOG="${HOST_STAGE}/files.log"
HOST_DIRS_LOG="${HOST_STAGE}/dirs.log"
HOST_AUTH_LOG="${HOST_STAGE}/auth.log"
: > "$HOST_USERS_LOG"
: > "$HOST_FILES_LOG"
: > "$HOST_DIRS_LOG"
: > "$HOST_AUTH_LOG"
trap 'rm -rf -- "$HOST_STAGE"' EXIT

cat <<'EOF' > "${HOST_STAGE}/snap.json"
{
  "ctid": 120,
  "pct_config_path": "/etc/pve/lxc/120.conf",
  "container_cgroup_prefix": "/lxc/120",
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

precheck_install_file system/code_vault_common.py /usr/local/sbin/code_vault_common.py
precheck_install_file system/code-vault-snap /usr/local/sbin/code-vault-snap
precheck_install_file "${HOST_STAGE}/snap.json" /etc/code-vault/snap.json
precheck_install_file system/code-vault-snap.service /etc/systemd/system/code-vault-snap.service
precheck_install_file system/code-vault-snap.timer /etc/systemd/system/code-vault-snap.timer

# 3) 全部目标预检通过后，才执行系统写入：持久化 zfs_admin_snapshot=0 模块配置、建 thin LV、ZFS 池与数据集
grep -qs 'zfs_admin_snapshot=0' /etc/modprobe.d/zfs.conf || \
  echo 'options zfs zfs_admin_snapshot=0' >> /etc/modprobe.d/zfs.conf
lvs pve/data
lvcreate -V 200G -T pve/data -n vault-zfs
zpool create -o ashift=12 -O compression=lz4 -O atime=off -O mountpoint=none \
  vault /dev/pve/vault-zfs
zfs create -o mountpoint=none -o quota=180G vault/sources
zfs create -o mountpoint=/vault/sources/desktop -o quota=120G -o snapdir=hidden \
  vault/sources/desktop

# 4) 创建宿主机隔离目录：desktop 挂载点属主 101001:101001，权限严格 0700！
safe_mkdir_tracked /etc/code-vault 0755 root root "$HOST_DIRS_LOG"
install -d -o root -g root -m 0755 /var/lib/code-vault
install -d -o root -g root -m 0700 /var/lib/code-vault/sources
chown 101001:101001 /vault/sources/desktop
chmod 0700 /vault/sources/desktop

# 5) 统一通过 safe_install_file 安装宿主机程序、配置与 systemd unit（目标已存在即停，记录新建文件与 SHA256，暂不启 timer！）
safe_install_file system/code_vault_common.py /usr/local/sbin/code_vault_common.py 0644 "$HOST_FILES_LOG"
safe_install_file system/code-vault-snap /usr/local/sbin/code-vault-snap 0755 "$HOST_FILES_LOG"
safe_install_file "${HOST_STAGE}/snap.json" /etc/code-vault/snap.json 0644 "$HOST_FILES_LOG"
safe_install_file system/code-vault-snap.service /etc/systemd/system/code-vault-snap.service 0644 "$HOST_FILES_LOG"
safe_install_file system/code-vault-snap.timer /etc/systemd/system/code-vault-snap.timer 0644 "$HOST_FILES_LOG"

write_install_manifest /var/lib/code-vault/install-manifest.json \
  "$HOST_USERS_LOG" "$HOST_FILES_LOG" "$HOST_DIRS_LOG" "$HOST_AUTH_LOG"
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

# 核对运行中容器的真实 cgroup v2 路径，并确认与 /etc/code-vault/snap.json 的 container_cgroup_prefix 一致！
# 典型输出为 0::/lxc/120 或 0::/lxc/120/init.scope（若为其他前缀如 /lxc.payload.120，须在 snap.json 中显式设置 container_cgroup_prefix）
cat "/proc/$(lxc-info -n "${CTID}" -p -H)/cgroup"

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
      "host": "<PC_IP>",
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

### 步骤 1C：主电脑 `desktop` 安全安装（统一冲突预检、账号与家目录检查、安全换行追加、写入安装清单）

> - 先加载上方「通用安全安装辅助函数」；
> - 先检查 `install-manifest.json`、检查 `zfsbackup` 账号及 `/var/lib/zfsbackup` 家目录/授权文件均不存在、并对**全部目标文件**统一执行 `precheck_install_file`；若任何目标文件（含旧版 `/usr/local/sbin/zfs-autosnap`、配置或 Polkit）已存在（无论内容是否相同），立即停止，由管理员手工确认/移走旧文件后再执行首次安装（不跳过、不做备份替换）；
> - 在独立暂存目录通过 `prepare_seeded_config` 执行 `seed-map` 生成含可信 `dir_datasets` 的最终配置（不触碰 `/etc/zfs-autosnap/config.json.bak`），再用 `safe_install_file` 安装到 `/etc/zfs-autosnap/config.json`，清单记录最终配置的 SHA256；
> - 追加 `/root/.ssh/authorized_keys` 前先确保文件以换行符结尾，绝不拼接到管理员原有密钥行；
> - 清单 `/var/lib/zfs-autosnap/install-manifest.json` 经同目录 `mktemp` 排他创建后原子落盘，记录 `users`（含 `created_by_install: true`）、本次新建文件的 `sha256`、本次新建目录以及追加的授权行。

```bash
set -euo pipefail
# 先加载上方「通用安全安装辅助函数」后再执行本节

# 1) 预检桌面用户与实际主组、清单文件、zfsbackup 账号/遗留家目录/遗留 authorized_keys（任一不满足即停止，不做任何改动！）
DESKTOP_USER="${DESKTOP_USER:?先设置 DESKTOP_USER=<本机桌面用户名>}"
if ! id "$DESKTOP_USER" >/dev/null 2>&1; then
  echo "ERROR: desktop user does not exist: ${DESKTOP_USER}" >&2
  exit 1
fi
DESKTOP_GROUP="$(id -gn "$DESKTOP_USER")"
if [[ -z "$DESKTOP_GROUP" ]]; then
  echo "ERROR: failed to determine primary group for desktop user: ${DESKTOP_USER}" >&2
  exit 1
fi
if [[ -e /var/lib/zfs-autosnap/install-manifest.json || -L /var/lib/zfs-autosnap/install-manifest.json ]]; then
  echo "ERROR: /var/lib/zfs-autosnap/install-manifest.json already exists; roll back or inspect previous install" >&2
  exit 1
fi
check_account_clean_for_install zfsbackup /var/lib/zfsbackup /var/lib/zfsbackup/.ssh/authorized_keys

# 2) 在临时暂存目录准备配置文件与授权文件，并对全部目标统一执行 precheck_install_file（先检查再修改！）
CLIENT_STAGE="$(mktemp -d /tmp/snapui-client-stage.XXXXXX)"
CLIENT_USERS_LOG="${CLIENT_STAGE}/users.log"
CLIENT_FILES_LOG="${CLIENT_STAGE}/files.log"
CLIENT_DIRS_LOG="${CLIENT_STAGE}/dirs.log"
CLIENT_AUTH_LOG="${CLIENT_STAGE}/auth.log"
: > "$CLIENT_USERS_LOG"
: > "$CLIENT_FILES_LOG"
: > "$CLIENT_DIRS_LOG"
: > "$CLIENT_AUTH_LOG"
trap 'rm -rf -- "$CLIENT_STAGE"' EXIT

cat <<'EOF' > "${CLIENT_STAGE}/config.json"
{
  "dirs": [
    "/data",
    "/home/<desktop-user>"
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

cat <<'EOF' > "${CLIENT_STAGE}/zfsbackup_authorized_keys"
from="<CT_IP>",command="/usr/local/sbin/zfs-vault-agent",no-pty,no-port-forwarding,no-agent-forwarding,no-X11-forwarding,restrict <粘贴 desktop report_key.pub 整行> # snapshot-ui:code-vault
EOF

precheck_install_file system/zfs-autosnap /usr/local/sbin/zfs-autosnap
precheck_install_file system/zfs-autosnap-admin /usr/local/sbin/zfs-autosnap-admin
precheck_install_file system/zfs-vault-agent /usr/local/sbin/zfs-vault-agent
precheck_install_file system/org.ppbox.zfs-autosnap.policy /usr/share/polkit-1/actions/org.ppbox.zfs-autosnap.policy
precheck_install_file "${CLIENT_STAGE}/config.json" /etc/zfs-autosnap/config.json
precheck_install_file "${CLIENT_STAGE}/zfsbackup_authorized_keys" /var/lib/zfsbackup/.ssh/authorized_keys

# 3) 在独立暂存目录内运行 seed-map 生成最终配置（.bak 仅产生在暂存目录并随暂存目录删除，不覆盖 /etc 已有 .bak！）
prepare_seeded_config "${CLIENT_STAGE}/config.json" system/zfs-autosnap-admin "${CLIENT_STAGE}/config.final.json"

# 4) 创建 zfsbackup 系统账号（不自动建家目录，家目录由 safe_mkdir_tracked 显式建并记入清单）
useradd --system --no-create-home --home-dir /var/lib/zfsbackup \
  --shell /bin/sh --comment "Restricted ZFS vault config/report agent" zfsbackup
passwd -l zfsbackup
printf 'zfsbackup\ttrue\n' >> "$CLIENT_USERS_LOG"

# 5) 创建本次新建目录（仅记录本次实际新建目录，供回退时按空目录 rmdir）
safe_mkdir_tracked /etc/zfs-autosnap 0755 root root "$CLIENT_DIRS_LOG"
safe_mkdir_tracked /var/lib/zfs-autosnap 0755 root root "$CLIENT_DIRS_LOG"
safe_mkdir_tracked /var/lib/zfs-autosnap/vault 0755 zfsbackup zfsbackup "$CLIENT_DIRS_LOG"
safe_mkdir_tracked /var/lib/zfs-autosnap/vault-request 0755 "$DESKTOP_USER" "$DESKTOP_GROUP" "$CLIENT_DIRS_LOG"
safe_mkdir_tracked /var/lib/zfsbackup 0750 zfsbackup zfsbackup "$CLIENT_DIRS_LOG"
safe_mkdir_tracked /var/lib/zfsbackup/.ssh 0700 zfsbackup zfsbackup "$CLIENT_DIRS_LOG"

# 6) 全部安装目标统一通过 safe_install_file 落盘（目标存在即停，config.json 安装的是 seed-map 后的最终版本，清单摘要与最终文件一致！）
safe_install_file system/zfs-autosnap /usr/local/sbin/zfs-autosnap 0755 "$CLIENT_FILES_LOG"
safe_install_file system/zfs-autosnap-admin /usr/local/sbin/zfs-autosnap-admin 0755 "$CLIENT_FILES_LOG"
safe_install_file system/zfs-vault-agent /usr/local/sbin/zfs-vault-agent 0755 "$CLIENT_FILES_LOG"
safe_install_file system/org.ppbox.zfs-autosnap.policy \
  /usr/share/polkit-1/actions/org.ppbox.zfs-autosnap.policy 0644 "$CLIENT_FILES_LOG"
safe_install_file "${CLIENT_STAGE}/config.final.json" /etc/zfs-autosnap/config.json 0644 "$CLIENT_FILES_LOG"
safe_install_file "${CLIENT_STAGE}/zfsbackup_authorized_keys" \
  /var/lib/zfsbackup/.ssh/authorized_keys 0600 "$CLIENT_FILES_LOG" zfsbackup zfsbackup

# 7) 追加 root 拉取授权行（确保独立成行）并经排他 mktemp 写入客户端安装清单
install -d -o root -g root -m 0700 /root/.ssh
ROOT_AUTH_LINE='command="/usr/bin/rrsync -ro /data",from="<CT_IP>",restrict <粘贴 desktop pull_key.pub 整行> # snapshot-ui:code-vault'
safe_append_marked_auth_line /root/.ssh/authorized_keys "$ROOT_AUTH_LINE"
printf '/root/.ssh/authorized_keys\t # snapshot-ui:code-vault\n' >> "$CLIENT_AUTH_LOG"

write_install_manifest /var/lib/zfs-autosnap/install-manifest.json \
  "$CLIENT_USERS_LOG" "$CLIENT_FILES_LOG" "$CLIENT_DIRS_LOG" "$CLIENT_AUTH_LOG"
```

### 步骤 2：独立核对 SSH 主机指纹（写入该电脑专属 known_hosts）

1. **在主电脑**打印 ED25519 主机指纹：`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`
2. **在容器内**抓取并**人工逐字核对一致**后写入 `/var/lib/code-vault-sync/desktop/.ssh/known_hosts`：
   ```bash
   pct exec "${CTID}" -- bash -euo pipefail -c '
   ssh-keyscan -p 22 -t ed25519 <PC_IP> > /tmp/desktop_hostkey.pub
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

> 供第二阶段一次性加入码实现前临时使用。下面以新增电脑名 `laptop`（须满足 `^[a-z0-9][a-z0-9-]{0,31}$`）、IP `<LAPTOP_IP>`、SSH 端口 `22`、`rrsync_root=/home/alice`、分配配额 `50G`、容器 UID `1002`（宿主机 UID `101002`）、挂载槽位 `mp1` 为例。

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
     "host": "<LAPTOP_IP>",
     "port": 22,
     "rrsync_root": "/home/alice",
     "pull_key": "/var/lib/code-vault-sync/laptop/.ssh/pull_key",
     "report_key": "/var/lib/code-vault-sync/laptop/.ssh/report_key",
     "known_hosts": "/var/lib/code-vault-sync/laptop/.ssh/known_hosts"
   }
   ```

### 4. 在新电脑上安装 `zfs-vault-agent` 与 `authorized_keys`，并核对主机指纹

1. **在新电脑 (`<LAPTOP_IP>`)** 按步骤 1C 安装 `rsync`（确认 `/usr/bin/rrsync`）、`zfs-vault-agent` 与目录，写 `/etc/zfs-autosnap/config.json`：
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
>
> **说明**：快照根目录下的 `.code-vault-run`（例如 `/vault/sources/<name>/.zfs/snapshot/<SNAP>/.code-vault-run`）是宿主机用于校验同步结果确实写入备份数据集的内部标记文件，找回文件时可以直接忽略，不要拷回业务目录。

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
     "<desktop-user>@<PC_IP>:/data/restore/vault-${SNAP}/data/projects/my-project/"
   ```
4. **在本机**核对内容无误后再手动迁回业务目录。

---

## 七、安全回退步骤（按安装清单精确撤销）

> **重要约束**：
> - 先停止宿主机和本机定时器再操作；
> - 宿主机与客户端均严格按各自安装清单（`/var/lib/code-vault/install-manifest.json`、`/var/lib/zfs-autosnap/install-manifest.json`）通过 `rollback_from_manifest` 精确撤销：
>   - 仅删除清单 `created_files` 中**SHA256 与安装时一致**的文件，已被人工修改的文件予以保留并给出提示；
>   - 仅删除清单 `users` 中标记为 `created_by_install: true` 的账号，且使用 `userdel`（**绝不带 `-r`**），**事先已存在的账号绝不删除**；
>   - 仅对清单 `created_dirs` 中的**空目录**按由深到浅顺序执行 `rmdir`，非空目录保留；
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

  # 2) Remove ONLY files created by this install AND whose sha256 still matches (preserve modified files with notice!)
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

  # 3) Remove ONLY users explicitly marked created_by_install=true using plain `userdel` (NEVER `-r`!)
  while IFS= read -r created_u; do
    [[ -n "$created_u" ]] || continue
    "$userdel_cmd" "$created_u"
  done < <(python3 - "$manifest_path" <<'PY'
import json, sys
m = json.load(open(sys.argv[1], encoding="utf-8"))
for entry in m.get("users", []):
    if isinstance(entry, dict) and entry.get("created_by_install") is True:
        name = entry.get("name", "")
        if name:
            print(name)
PY
  )

  # 4) Remove ONLY empty directories recorded in created_dirs (deepest first; NEVER recursive delete!)
  while IFS= read -r created_d; do
    [[ -n "$created_d" ]] || continue
    if [[ -L "$created_d" ]]; then
      echo "ERROR: refusing to remove symlink directory listed in manifest: ${created_d}" >&2
      return 1
    fi
    if [[ ! -d "$created_d" ]]; then
      continue
    fi
    if [[ -z "$(ls -A "$created_d")" ]]; then
      rmdir -- "$created_d"
    else
      echo "INFO: preserving non-empty directory ${created_d}" >&2
    fi
  done < <(python3 - "$manifest_path" <<'PY'
import json, sys
m = json.load(open(sys.argv[1], encoding="utf-8"))
dirs = [d for d in m.get("created_dirs", []) if isinstance(d, str) and d]
for d in sorted(set(dirs), key=lambda p: (p.count("/"), len(p)), reverse=True):
    print(d)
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

### 3. PVE 宿主机与容器按清单回退（保留宿主机各电脑状态文件与保险库快照）

```bash
set -euo pipefail
# 先加载上方 remove_root_marked_auth_lines 与 rollback_from_manifest

# 停机并按需销毁容器（bind mount 的宿主机目录与 ZFS 数据集不受影响）
pct stop "${CTID}"
# 如确认不再需要容器可再手动执行：pct destroy "${CTID}"

# 按宿主机安装清单精确撤销（仅删 SHA256 一致的程序、unit、配置和新建空目录；保留 /var/lib/code-vault/sources/ 与 /vault/sources/）
rollback_from_manifest /var/lib/code-vault/install-manifest.json
systemctl daemon-reload
```

---

## 八、时钟异常的恢复

> **设计说明与安全原则**：
> - 当 PVE 宿主机时钟曾错误跳到未来并完成过记录/快照，随后校回正确时间时，宿主机 `code-vault-snap` 会检测到时钟回拨并拒绝同步与清理；本机 `zfs-vault-agent` 也会拒收 `host_time` 早于旧报告的汇报。这是刻意的防误删保护，但**校时后备份不会自动恢复**，需要人工核实后按本节步骤重置时间基准。
> - 整个恢复流程**绝不执行 `zfs destroy`**，**绝不执行 `zfs release`**，不删除任何快照，不解除任何 `vault` 锁。

### 1. 暂停宿主机定时器并确认 PVE 与本机时钟已正确

1. **在 PVE 宿主机**暂停定时器，确认没有正在运行的 `code-vault-snap` 进程：
   ```bash
   systemctl stop code-vault-snap.timer
   pgrep -af code-vault-snap || true
   ```
2. **在 PVE 宿主机**检查时钟同步状态（`timedatectl` 与 `chrony`）：
   ```bash
   timedatectl status
   chronyc tracking
   chronyc sources -v
   date -u
   ```
   确认：
   - `timedatectl status` 显示 `System clock synchronized: yes`；
   - `chronyc tracking` 显示 `Leap status : Normal`，`System time` 偏差正常（若偏差仍大，先执行 `chronyc makestep` 后再重新核对 `date -u`）。
3. **在本机**同样执行 `timedatectl status` 和 `date -u`，确认本机时间与 PVE 宿主机一致。

### 2. 在 PVE 宿主机检查并无损隔离「未来时间戳」的 `@code-*` 快照

OpenZFS 快照的 `creation` 属性是只读的。如果时钟拨快期间已经拍出 `creation > 当前正确时间` 的 `@code-*` 快照，仅重置状态文件里的 JSON 字段无法解除回拨保护（宿主机仍会读到 ZFS 实时 `creation > now`，且本机 `zfs-vault-agent` 会因 `last_success != max(complete_times)` 拒收新报告）。

1. **只读查询**是否存在未来时间戳的 `@code-*` 快照：
   ```bash
   SRC_NAME="desktop"
   DS="vault/sources/${SRC_NAME}"
   NOW_EPOCH="$(date +%s)"
   zfs list -H -p -t snapshot -o name,creation,createtxg -s createtxg -d 1 "$DS" \
     | awk -v now="$NOW_EPOCH" '$1 ~ /@code-/ && $2 > now'
   ```
2. 若上一步输出**为空**，直接进入第 3 步。
3. 若上一步列出了未来时间戳的 `@code-*` 快照，用 **`zfs rename`** 将它们逐个改名为 `@clock-anomaly-<原后缀>`（脱离 `@code-` 前缀）：
   ```bash
   # 将 <原未来快照名> 替换为上一步查出的名称（不删快照、不释放 vault 锁！）
   # zfs rename "${DS}@code-21261213-120000" "${DS}@clock-anomaly-21261213-120000"

   # 核对改名后数据与 vault hold 完整保留：
   zfs list -t snapshot -o name,creation -s createtxg -d 1 "$DS"
   zfs holds "${DS}@clock-anomaly-21261213-120000"
   ```
   > `zfs rename` 不删除任何数据，原 `vault` hold 完整保留；改名后的 `@clock-anomaly-*` 快照仍可在 `/vault/sources/<name>/.zfs/snapshot/` 中随时只读访问，且永远不会被自动清理。

### 3. 备份并安全重置宿主机状态文件的时间基准

宿主机为每台电脑维护一份私有状态文件（路径为 `/etc/code-vault/snap.json` 中 `host_state_dir` 下的 `<name>.json`，按本 README 安装时为 `/var/lib/code-vault/sources/<name>.json`）。其中记录时间基准的字段如下：

| 状态字段 | 含义 | 重置方式 |
|---|---|---|
| `last_snapshot_creation` | 上次快照 Unix 秒时间戳（无 `@code-*` 快照时用于回拨与限流判定） | 重算为当前剩余正常 `@code-*` 快照中最新的 ZFS `creation`（无剩余则为 `null`） |
| `last_attempt_ts` | 上次尝试同步的 Unix 秒时间戳（多机 LRU 排序基准） | 重置为 `null` |
| `last_throttled_at` | 上次被限流的 UTC ISO 时间 | 重置为 `null` |
| `pending_report` | 待重发的旧报告（可能携带未来 `host_time`） | 重置为 `null` |
| `unreachable_since_last_report` | 离线计数与首尾时间（可能携带未来时间） | 重置为 `{"count": 0, "first": null, "last": null}` |
| `clock_baseline` / `prune_hold` | 时钟基准 `(wall_time, boottime, boot_id)` 与持久暂停清理标记 | 重置脚本将 `clock_baseline` 置空，随后由显式命令 `code-vault-snap approve-clock --source <name>` 解除 `prune_hold` 并写入当前可信基准 |
| `snapshots` | 已登记的 `@code-*` 快照映射 | 对所有已不在实时 `@code-*` 中的记录（含晚重置后当前时间已晚于原记录 `creation` 的情形），**逐项核对**对应 `@clock-anomaly-*` 存在、GUID 与创建时间一致且带 `vault` hold 后移除；同时核对全部保留的实时 `@code-*` 快照与状态 **1:1 精确对应**（含 GUID、createtxg、creation 与实时 `vault` hold）。任一项不符立即停止，原状态不变 |

在 **PVE 宿主机**执行以下只改状态文件的安全脚本（先校验 ZFS 中已无未来 `@code-*` 快照，再逐项核对每个隔离快照的 `@clock-anomaly-*` 存在性、GUID、创建时间与 `zfs holds` 实际 `vault` 锁，并确保重置后状态记录与实时 ZFS `@code-*` 快照完全 1:1 对应；全部通过后再排他备份旧状态文件并同目录 `mktemp` + `fsync` 原子替换，绝不删除快照、绝不动 hold）：

```bash
set -euo pipefail
SRC_NAME="desktop"
SNAP_CFG="/etc/code-vault/snap.json"

# BEGIN reset_clock_baseline_state
reset_clock_baseline_state() {
  local src_name="$1"
  local snap_cfg="${2:-/etc/code-vault/snap.json}"
  local zfs_cmd="${3:-zfs}"
  python3 - "$src_name" "$snap_cfg" "$zfs_cmd" <<'PY'
import json, os, shutil, subprocess, sys, tempfile, time

src_name, snap_cfg_path, zfs_cmd = sys.argv[1], sys.argv[2], sys.argv[3]
now_sec = int(float(os.environ.get("CODE_VAULT_NOW", str(time.time()))))

with open(snap_cfg_path, "r", encoding="utf-8") as fh:
    snap_cfg = json.load(fh)
src_cfg = snap_cfg["sources"][src_name]
dataset = src_cfg["dataset"]
state_dir = snap_cfg.get("host_state_dir", "/var/lib/code-vault/host/sources")
state_path = os.path.join(state_dir, f"{src_name}.json")

if os.path.islink(state_dir) or os.path.islink(state_path):
    raise SystemExit(f"ERROR: refusing to touch symlink state path: {state_path}")
if not os.path.isfile(state_path):
    raise SystemExit(f"ERROR: host state file not found: {state_path}")

proc = subprocess.run(
    [zfs_cmd, "list", "-H", "-p", "-t", "snapshot", "-o", "name,creation,createtxg,guid", "-s", "createtxg", "-d", "1", dataset],
    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True,
)
live_all: dict[str, tuple[int, int, str]] = {}
live_code: dict[str, tuple[int, int, str]] = {}
future_code: list[tuple[str, int]] = []
for line in proc.stdout.splitlines():
    if not line.strip():
        continue
    full, cr_s, txg_s, guid = line.split("\t")[:4]
    short = full.split("@", 1)[1]
    cr, txg, g = int(cr_s), int(txg_s), guid.strip()
    live_all[short] = (cr, txg, g)
    if not short.startswith("code-"):
        continue
    if cr > now_sec:
        future_code.append((short, cr))
    else:
        live_code[short] = (cr, txg, g)

if future_code:
    names = ", ".join(f"{dataset}@{n} (creation={cr})" for n, cr in future_code)
    raise SystemExit(
        f"ERROR: future @code-* snapshots still exist in ZFS ({names}); "
        f"rename them with 'zfs rename' to @clock-anomaly-... first"
    )

def require_vault_hold(full_snap: str) -> None:
    hproc = subprocess.run(
        [zfs_cmd, "holds", "-H", full_snap],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False,
    )
    if hproc.returncode != 0:
        raise SystemExit(
            f"ERROR: zfs holds failed for {full_snap}: {hproc.stderr.strip()}; aborting without modifying state"
        )
    has_hold = any(
        len(cols) >= 2 and cols[0] == full_snap and cols[1] == "vault"
        for cols in (ln.split("\t") for ln in hproc.stdout.splitlines() if ln.strip())
    )
    if not has_hold:
        raise SystemExit(
            f"ERROR: snapshot {full_snap} is missing 'vault' hold; aborting without modifying state"
        )

with open(state_path, "r", encoding="utf-8") as fh:
    st = json.load(fh)

snaps = st.get("snapshots")
if not isinstance(snaps, dict):
    raise SystemExit("ERROR: host state snapshots is not a JSON object; aborting without modifying state")

# 1) Every state entry NOT in live_code (even if now_sec already passed rec.creation in a late reset!)
#    MUST correspond to a verified isolated @clock-anomaly-* snapshot (exists, GUID, creation, vault hold).
# 2) Every state entry IN live_code MUST match ZFS (name, held=True, createtxg, GUID, creation, live vault hold).
# 3) Remaining state keys MUST equal live_code keys 1-to-1 (ZERO dangling entries, ZERO unrecorded ZFS snaps!).
verified_remove: list[str] = []
for k, rec in snaps.items():
    if not isinstance(k, str) or not isinstance(rec, dict):
        raise SystemExit(f"ERROR: corrupt snapshot record {k!r}; aborting without modifying state")
    rec_cr = rec.get("creation")
    rec_guid = rec.get("guid")
    if not isinstance(rec_cr, int) or isinstance(rec_cr, bool) or rec_cr <= 0:
        raise SystemExit(f"ERROR: invalid recorded creation for {k!r}; aborting without modifying state")
    if not isinstance(rec_guid, str) or not rec_guid:
        raise SystemExit(f"ERROR: invalid recorded guid for {k!r}; aborting without modifying state")

    if k not in live_code:
        if not k.startswith("code-"):
            raise SystemExit(f"ERROR: unexpected non-code snapshot record {k!r}; aborting without modifying state")
        iso_name = "clock-anomaly-" + k[len("code-"):]
        if iso_name not in live_all:
            raise SystemExit(
                f"ERROR: isolated snapshot {dataset}@{iso_name} missing for record {k}; aborting without modifying state"
            )
        iso_cr, _iso_txg, iso_guid = live_all[iso_name]
        if iso_guid != rec_guid:
            raise SystemExit(
                f"ERROR: GUID mismatch for isolated snapshot {dataset}@{iso_name}: "
                f"expected {rec_guid!r}, got {iso_guid!r}; aborting without modifying state"
            )
        if iso_cr != rec_cr:
            raise SystemExit(
                f"ERROR: creation mismatch for isolated snapshot {dataset}@{iso_name}: "
                f"expected {rec_cr}, got {iso_cr}; aborting without modifying state"
            )
        require_vault_hold(f"{dataset}@{iso_name}")
        verified_remove.append(k)
    else:
        live_cr, live_txg, live_guid = live_code[k]
        rec_txg = rec.get("createtxg")
        if (
            rec.get("name") != k
            or rec.get("held") is not True
            or not isinstance(rec_txg, int)
            or isinstance(rec_txg, bool)
            or rec_txg != live_txg
            or rec_guid != live_guid
            or abs(rec_cr - live_cr) > 300
        ):
            raise SystemExit(
                f"ERROR: live snapshot {dataset}@{k} does not match state record; aborting without modifying state"
            )
        require_vault_hold(f"{dataset}@{k}")

remaining_keys = set(snaps.keys()) - set(verified_remove)
if remaining_keys != set(live_code.keys()):
    missing_in_state = sorted(set(live_code.keys()) - remaining_keys)
    dangling_in_state = sorted(remaining_keys - set(live_code.keys()))
    raise SystemExit(
        f"ERROR: post-reset state would not match ZFS live @code-* snapshots "
        f"(missing_in_state={missing_in_state[:5]}, dangling_in_state={dangling_in_state[:5]}); "
        f"aborting without modifying state"
    )

ts_tag = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now_sec))
bak_fd, bak_path = tempfile.mkstemp(prefix=f"{src_name}.json.clock-bak.{ts_tag}.", dir=state_dir)
os.close(bak_fd)
shutil.copy2(state_path, bak_path)
os.chmod(bak_path, 0o600)

for k in verified_remove:
    del snaps[k]

st["last_snapshot_creation"] = max((v[0] for v in live_code.values()), default=None)
st["last_attempt_ts"] = None
st["last_throttled_at"] = None
st["pending_report"] = None
st["unreachable_since_last_report"] = {"count": 0, "first": None, "last": None}
st["clock_baseline"] = None

raw = (json.dumps(st, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
tmp_fd, tmp_path = tempfile.mkstemp(prefix=f".{src_name}.json.reset.", dir=state_dir)
try:
    os.fchmod(tmp_fd, 0o600)
    with os.fdopen(tmp_fd, "wb") as out:
        out.write(raw)
        out.flush()
        os.fsync(out.fileno())
    os.replace(tmp_path, state_path)
except Exception:
    try:
        os.unlink(tmp_path)
    except OSError:
        pass
    raise

print(f"OK: backup={bak_path} last_snapshot_creation={st['last_snapshot_creation']} verified_isolated={len(verified_remove)} remaining_code_snaps={len(live_code)}")
PY
}
# END reset_clock_baseline_state

reset_clock_baseline_state "$SRC_NAME" "$SNAP_CFG"

# 若该来源存在 prune_hold（时钟跳变或跨开机 >3 天自动挂起的暂停清理标记），确认时钟正常后显式核准并记录新时间基准：
/usr/local/sbin/code-vault-snap approve-clock --source "$SRC_NAME"
```

> 容器内 `/var/lib/code-vault-sync/<name>/sync-state.json` 中的 `last_success` / `last_success_start` 在负时间差时不会阻塞同步，下轮同步成功后会自动覆盖，无需手工编辑。

### 4. 在本机备份并移走旧的 `vault.json`

本机 `zfs-vault-agent report` 要求新报告的 `host_time` 不早于旧 `vault.json` 的 `host_time`。在**本机**以 root 先备份校验再移走旧报告，等待宿主机送来正常时间的新报告：

```bash
set -euo pipefail
REPORT="/var/lib/zfs-autosnap/vault/vault.json"
if [[ -L "$REPORT" ]]; then
  echo "ERROR: refusing to operate on symlink: ${REPORT}" >&2
  exit 1
fi
if [[ -f "$REPORT" ]]; then
  TS="$(date +%Y%m%d-%H%M%S)"
  BAK="$(mktemp "/var/lib/zfs-autosnap/vault/vault.json.clock-bak.${TS}.XXXXXX")"
  cp -p -- "$REPORT" "$BAK"
  cmp -s "$REPORT" "$BAK"
  rm -f -- "$REPORT"
  echo "已备份旧报告到 ${BAK} 并移走 ${REPORT}，等待宿主机下一份报告"
fi
```

### 5. 仅对目标电脑执行一次不清理验收，确认无误后再重启定时器

1. **在 PVE 宿主机**使用 `--source` 与 `--no-prune` 只对目标电脑运行一轮验收（不处理其他电脑，也不执行任何清理，退出码应为 `0`）：
   ```bash
   SRC_NAME="desktop"
   /usr/local/sbin/code-vault-snap run --source "${SRC_NAME}" --no-prune
   ```
2. **核对宿主机快照与锁（确认新快照已生成、没有任何历史快照被误删）**：
   ```bash
   SRC_NAME="desktop"
   zfs list -t snapshot -o name,creation,createtxg,codevault:complete -s createtxg -d 1 "vault/sources/${SRC_NAME}"
   # 确认最新 @code-* 快照及第 2 步改名保留的 @clock-anomaly-* 快照均仍带有 vault 锁：
   zfs list -H -t snapshot -o name -d 1 "vault/sources/${SRC_NAME}" | while read -r s; do
     printf '%s\t' "$s"
     zfs holds -H "$s" | tr '\n' ' '
     echo
   done
   ```
3. **在本机核对新生成的 `vault.json`**：
   ```bash
   cat /var/lib/zfs-autosnap/vault/vault.json
   ```
   确认：`status` 为 `"backed_up"`、`ok` 为 `true`、`host_time` 与 `last_success` 均为当前正确时间，且无时钟异常错误。
4. 全部核对无误后，**在 PVE 宿主机**恢复定时器：
   ```bash
   systemctl start code-vault-snap.timer
   systemctl status code-vault-snap.timer
   ```
