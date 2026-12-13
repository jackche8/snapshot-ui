# 本机 ZFS 快照与 PVE 保险库拉取 — 系统安装与回退手册

> **注意**：本文档仅供管理员（主管）审查后手动执行，所有命令均需按实际环境核对后再运行。

## 一、交付文件清单、目标位置与权限

### 1. 本机（桌面主机，默认 `10.0.0.176`）

| 仓库路径 | 安装目标路径 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- | --- |
| `system/zfs-autosnap` | `/usr/local/sbin/zfs-autosnap` | `root:root` | `0755` | 替换现有 bash 版自动快照脚本（由既有 systemd timer 调用） |
| `system/zfs-autosnap-admin` | `/usr/local/sbin/zfs-autosnap-admin` | `root:root` | `0755` | 经 `pkexec` 以 root 运行的配置修改工具 |
| `system/org.ppbox.zfs-autosnap.policy` | `/usr/share/polkit-1/actions/org.ppbox.zfs-autosnap.policy` | `root:root` | `0644` | Polkit 策略（`auth_admin`，不缓存授权） |
| `system/zfs-vault-serve` | `/usr/local/sbin/zfs-vault-serve` | `root:root` | `0755` | `zfsbackup` 用户的 SSH forced command |

本机运行时目录与数据文件：

| 路径 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- |
| `/etc/zfs-autosnap` | `root:root` | `0755` | 配置目录 |
| `/etc/zfs-autosnap/config.json` | `root:root` | `0644` | 自动快照配置（`zfsbackup` 与界面只读） |
| `/var/lib/zfs-autosnap` | `root:root` | `0755` | 状态目录 |
| `/var/lib/zfs-autosnap/status.json` | `root:root` | `0644` | `zfs-autosnap` 原子写入的运行状态 |
| `/var/lib/zfs-autosnap/vault` | `zfsbackup:zfsbackup` | `0755` | 保险库回传报告目录（仅 `zfsbackup` 可写） |
| `/var/lib/zfs-autosnap/vault/vault.json` | `zfsbackup:zfsbackup` | `0644` | `zfs-vault-serve report` 原子写入的保险库状态 |

### 2. PVE 主机（保险库主机，默认 `10.0.0.5`）

| 仓库路径 | 安装目标路径 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- | --- |
| `system/zfs-vault-pull` | `/usr/local/sbin/zfs-vault-pull` | `root:root` | `0755` | 定时从本机拉取 `@auto-hourly-` 快照并清理 |
| `system/zfs-vault-pull.service` | `/etc/systemd/system/zfs-vault-pull.service` | `root:root` | `0644` | systemd oneshot 服务 |
| `system/zfs-vault-pull.timer` | `/etc/systemd/system/zfs-vault-pull.timer` | `root:root` | `0644` | 每小时第 7 分钟触发（`Persistent=true`） |

PVE 运行时配置与密钥：

| 路径 | 属主:属组 | 权限 | 说明 |
| --- | --- | --- | --- |
| `/etc/zfs-vault` | `root:root` | `0755` | 拉取配置目录 |
| `/etc/zfs-vault/config.json` | `root:root` | `0644` | 拉取目标、保留策略与告警阈值 |
| `/root/.ssh/zfs_vault_pull` | `root:root` | `0600` | PVE 专用免密 SSH 私钥 |
| `/root/.ssh/zfs_vault_pull.pub` | `root:root` | `0644` | 对应公钥（填入本机 `authorized_keys`） |

---

## 二、安装前人工确认清单

在执行安装前，请先确认以下环境事实：

1. **网络地址**：本机 IP 是否为 `10.0.0.176`，PVE 主机 IP 是否为 `10.0.0.5`；本机防火墙是否允许 `10.0.0.5` 访问 SSH 端口。
2. **本机 ZFS 数据集名**：运行 `zfs list -H -t filesystem -o name,mountpoint,mounted` 确认 `/data` 与 `/home` 对应数据集仍为 `rpool/DATA` 和 `rpool/USERDATA/home_j9vkcm`。
3. **本机 SSH 配置**：检查 `/etc/ssh/sshd_config`：
   - 确认 `PermitUserEnvironment` 未开启（默认为 `no`），防止远端注入环境变量；
   - 若配置了 `AllowUsers` / `AllowGroups`，需放行 `zfsbackup`（配合 `from="10.0.0.5"` 与 `authorized_keys` 强限制）。
4. **PVE 存储空间**：在 PVE 上执行 `lvs pve/data` 确认 thin pool 剩余空间足够创建 200G 精简卷 `vault-zfs`（并预留警戒余量）。
5. **本机既有定时器**：确认 `/etc/systemd/system/zfs-autosnap@.service` 及 `frequent/hourly/daily/weekly` timer 均指向 `/usr/local/sbin/zfs-autosnap %i`。

---

## 三、本机安装步骤（在本机以 root 执行）

### 1. 备份现有脚本并安装新文件

```bash
# 备份原有 bash 脚本以便回退
cp -a /usr/local/sbin/zfs-autosnap /usr/local/sbin/zfs-autosnap.orig

# 安装可执行脚本
install -o root -g root -m 0755 system/zfs-autosnap /usr/local/sbin/zfs-autosnap
install -o root -g root -m 0755 system/zfs-autosnap-admin /usr/local/sbin/zfs-autosnap-admin
install -o root -g root -m 0755 system/zfs-vault-serve /usr/local/sbin/zfs-vault-serve

# 安装 Polkit 策略
install -o root -g root -m 0644 system/org.ppbox.zfs-autosnap.policy \
  /usr/share/polkit-1/actions/org.ppbox.zfs-autosnap.policy
```

### 2. 初始化配置与状态目录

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
  }
}
EOF
chown root:root /etc/zfs-autosnap/config.json
chmod 0644 /etc/zfs-autosnap/config.json
```

### 3. 创建受限用户 `zfsbackup`（无 sudo）

> 说明：OpenSSH 执行 `authorized_keys` 中的 forced command 时依赖用户的登录 shell（`shell -c`），因此 `zfsbackup` 的 shell 设为 `/bin/sh` 而非 `/usr/sbin/nologin`，同时锁定密码、不加入任何特权组，并在 `authorized_keys` 中使用 `command=...` 与 `restrict` 强制限制。

```bash
useradd --system \
  --create-home \
  --home-dir /var/lib/zfsbackup \
  --shell /bin/sh \
  --comment "Restricted ZFS vault pull sender" \
  zfsbackup

passwd -l zfsbackup

# 确认不在 sudo / adm / wheel 等特权组中
id zfsbackup

# 创建 vault 状态报告目录（归 zfsbackup）
install -d -o zfsbackup -g zfsbackup -m 0755 /var/lib/zfs-autosnap/vault
```

### 4. 配置 ZFS 权限委派（`zfs allow`）

仅委派 `send,hold,release`，不委派 `destroy`、`rollback`、`create` 等危险权限：

```bash
zfs allow -u zfsbackup send,hold,release rpool/DATA
zfs allow -u zfsbackup send,hold,release rpool/USERDATA/home_j9vkcm

# 核对委派结果
zfs allow rpool/DATA
zfs allow rpool/USERDATA/home_j9vkcm
```

> **提示**：后续若通过 `zfs-autosnap-admin add-dir` 新增了位于**新的 ZFS 数据集**上的目录，需要管理员对新数据集补充执行 `zfs allow -u zfsbackup send,hold,release <新数据集>`。

### 5. 配置 `zfsbackup` 的 `authorized_keys`

先在 PVE 上生成密钥对（见第四节第 1 步），拿到 `/root/.ssh/zfs_vault_pull.pub` 公钥内容后，在本机写入：

```bash
install -d -o zfsbackup -g zfsbackup -m 0700 /var/lib/zfsbackup/.ssh

cat <<'EOF' > /var/lib/zfsbackup/.ssh/authorized_keys
from="10.0.0.5",command="/usr/local/sbin/zfs-vault-serve",no-pty,no-port-forwarding,no-agent-forwarding,no-X11-forwarding,restrict <粘贴 PVE 公钥整行>
EOF

chown zfsbackup:zfsbackup /var/lib/zfsbackup/.ssh/authorized_keys
chmod 0600 /var/lib/zfsbackup/.ssh/authorized_keys
```

### 6. 本机试跑与验收

```bash
# 手动触发一次 hourly，完成已有 @auto-* 快照的首次 autosnap 补锁迁移
/usr/local/sbin/zfs-autosnap hourly
echo "exit=$?"

# 检查状态文件与锁
cat /var/lib/zfs-autosnap/status.json
zfs holds -H rpool/DATA@$(zfs list -H -t snapshot -o name -s creation -d 1 rpool/DATA | grep '@auto-hourly-' | tail -n 1 | cut -d@ -f2)

# 验证 polkit 与 admin（普通桌面会话下运行会弹出管理员密码框）
pkexec /usr/local/sbin/zfs-autosnap-admin show
```

---

## 四、PVE 主机安装步骤（在 PVE 上以 root 执行）

### 1. 生成专用 SSH 密钥并固定主机指纹

```bash
ssh-keygen -t ed25519 -N "" -f /root/.ssh/zfs_vault_pull -C "zfs-vault-pull@pve"
chmod 0600 /root/.ssh/zfs_vault_pull
cat /root/.ssh/zfs_vault_pull.pub
# 将输出的公钥配置到本机 /var/lib/zfsbackup/.ssh/authorized_keys 后，再继续下一步
```

配置完本机 `authorized_keys` 后，将本机 SSH 主机指纹写入 `/root/.ssh/known_hosts`（因 `BatchMode=yes` 不会交互确认新指纹），并测试 `list` 与非法命令拒绝：

```bash
ssh-keyscan -t ed25519 10.0.0.176 >> /root/.ssh/known_hosts
chmod 0644 /root/.ssh/known_hosts

# 正常命令：应返回 JSON
ssh -i /root/.ssh/zfs_vault_pull -o BatchMode=yes zfsbackup@10.0.0.176 list

# 非法命令：应返回退出码 2
ssh -i /root/.ssh/zfs_vault_pull -o BatchMode=yes zfsbackup@10.0.0.176 "id"; echo "rc=$?"
```

### 2. 创建保险库精简卷、ZFS 池与目标数据集

```bash
# 确认 thin pool 空间
lvs pve/data

# 创建 200G thin LV
lvcreate -V 200G -T pve/data -n vault-zfs

# 创建 ZFS 保险库池（ashift=12，compression=lz4，不自动挂载）
zpool create -o ashift=12 -O compression=lz4 -O atime=off -O mountpoint=none \
  vault /dev/pve/vault-zfs

# 创建目标根数据集
zfs create -o canmount=off vault/desktop

# 检查池与数据集状态
zpool status vault
zfs list -o name,mountpoint,canmount,compression -r vault
```

### 3. 安装拉取脚本、配置与 systemd 定时器

```bash
install -o root -g root -m 0755 system/zfs-vault-pull /usr/local/sbin/zfs-vault-pull

install -d -o root -g root -m 0755 /etc/zfs-vault
cat <<'EOF' > /etc/zfs-vault/config.json
{
  "source": "zfsbackup@10.0.0.176",
  "ssh_key": "/root/.ssh/zfs_vault_pull",
  "target": "vault/desktop",
  "keep_hours": 48,
  "keep_days": 90,
  "keep_weeks": 52,
  "warn_percent": 80
}
EOF
chown root:root /etc/zfs-vault/config.json
chmod 0644 /etc/zfs-vault/config.json

install -o root -g root -m 0644 system/zfs-vault-pull.service /etc/systemd/system/zfs-vault-pull.service
install -o root -g root -m 0644 system/zfs-vault-pull.timer /etc/systemd/system/zfs-vault-pull.timer

systemctl daemon-reload
systemctl enable --now zfs-vault-pull.timer
systemctl list-timers zfs-vault-pull.timer
```

### 4. PVE 首次试跑与验收

```bash
# 手动触发一次拉取
/usr/local/sbin/zfs-vault-pull
echo "exit=$?"

# 检查保险库数据集与属性（canmount=off, readonly=on）
zfs list -o name,mounted,canmount,readonly -r vault/desktop
zfs list -t snapshot -r vault/desktop
zfs holds -H -r vault/desktop
```

随后在本机检查回传的保险库报告：

```bash
cat /var/lib/zfs-autosnap/vault/vault.json
```

---

## 五、回退步骤

### 1. 本机回退

```bash
# 1) 恢复原有 bash 版自动快照脚本
cp -a /usr/local/sbin/zfs-autosnap.orig /usr/local/sbin/zfs-autosnap
chmod 0755 /usr/local/sbin/zfs-autosnap

# 2) 移除新增程序与 Polkit 策略
rm -f /usr/local/sbin/zfs-autosnap-admin \
      /usr/local/sbin/zfs-vault-serve \
      /usr/share/polkit-1/actions/org.ppbox.zfs-autosnap.policy

# 3) 释放本机已有快照的 autosnap / vault 锁（否则原 bash 脚本 zfs destroy 会报 dataset is busy）
for ds in rpool/DATA rpool/USERDATA/home_j9vkcm; do
  for snap in $(zfs list -H -t snapshot -o name -d 1 "$ds" | grep '@auto-'); do
    zfs release autosnap "$snap" 2>/dev/null || true
    zfs release vault "$snap" 2>/dev/null || true
  done
done

# 4) 撤销 ZFS 委派并禁用/移除 zfsbackup 用户
zfs unallow -u zfsbackup send,hold,release rpool/DATA
zfs unallow -u zfsbackup send,hold,release rpool/USERDATA/home_j9vkcm
rm -f /var/lib/zfsbackup/.ssh/authorized_keys
# 如确认不再需要，可移除账号与状态目录：
# userdel -r zfsbackup
# rm -rf /etc/zfs-autosnap /var/lib/zfs-autosnap
```

### 2. PVE 回退

```bash
# 1) 停止并移除定时器与脚本
systemctl disable --now zfs-vault-pull.timer
rm -f /etc/systemd/system/zfs-vault-pull.timer \
      /etc/systemd/system/zfs-vault-pull.service \
      /usr/local/sbin/zfs-vault-pull \
      /etc/zfs-vault/config.json
systemctl daemon-reload

# 2) 如需销毁保险库池与底层 LV（高危不可逆操作，确认不再需要历史备份后再执行！）
# zpool destroy vault
# lvremove /dev/pve/vault-zfs
# rm -f /root/.ssh/zfs_vault_pull /root/.ssh/zfs_vault_pull.pub
```
