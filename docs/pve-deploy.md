# 全部部署在 PVE，每台电脑只运行一次命令

这份文档讲的是保险库页面在 PVE 上的装法：怎么部署、怎么添加电脑、怎么找回文件、已有部署怎么迁过来、怎么退回去，以及每个设计为什么这样选。逐条手工安装的写法仍在 [`system/README.md`](../system/README.md)，两种装法装出来的是同一套程序和同一套数据。

> **没有在真实 PVE 上验证过。** 这里的程序和脚本都在测试里跑过（假的 `pct`、`zfs`、`systemctl`，真实的文件、套接字和 HTTP），但没有在真实的 PVE、真实的 ZFS 和真实的 SSH 上运行过。第一次部署请按「部署」一节做完后运行 `deploy/pve/verify.sh`，并留意文末「没有验证过的部分」。

## 结构

```text
电脑（desktop、laptop …）                     PVE 宿主机
  本机页面 127.0.0.1:4330                        code-vault-snap（root，每 5 分钟；拍快照、加锁、按保留规则清理）
  （浏览和找回本机快照）                          code-vault-intake（root；处理页面排队的三种请求）
  zfs-vault-agent、只读拉取授权                   code-vault-gate（账号 cvgate；只读小接口，没有网络）
                                                 code-vault-live（root；经同步容器只读列出、预览电脑上现在的文件）
        ▲  只读拉取（rrsync -ro）                        ▲ 只经过一个套接字文件
        │                                               │
  同步容器 code-vault-sync（非特权）             网页容器 vault-web（非特权，新建）
  持有每台电脑的拉取密钥                          不持有任何密钥；不挂保险库；只挂小接口的目录（只读）
  /mirror/<电脑> ← 宿主机 /vault/sources/<电脑>   浏览器 → http://<网页容器地址>:8080
```

- **网页在一个新的、独立的非特权容器里**，不和同步容器合并。它里面没有拉取密钥，没有 SSH 私钥，也没有挂保险库的任何目录。
- **网页读快照的方式：宿主机上的只读小接口**（`code-vault-gate`）。网页容器只通过一个套接字文件和它说话；这个文件所在的目录以只读方式挂进容器。
- **页面上勾选要备份的内容时，看到的是电脑上现在的文件**：小接口把请求交给宿主机上的 `code-vault-live`，它在同步容器里以这台电脑专用的浏览账号 `vb-<电脑>` 运行一次只读的 rsync。用的是原有的只读拉取授权，电脑上不新增任何授权。
- **本机快照留在电脑上**，仍由本机页面（127.0.0.1:4330）浏览和找回。PVE 没有任何进入电脑的通道。

### 为什么用小接口，不把快照目录直接挂进网页容器

两种做法都考虑过：

| | 把 `/vault/sources/<电脑>` 只读挂进网页容器 | 宿主机上的只读小接口（选用） |
|---|---|---|
| 非特权容器里能不能看到 `.zfs/snapshot` | 不一定。数据集是 `snapdir=hidden`，快照靠内核自动挂载；自动挂载出来的子挂载是否传进容器、里面的文件属主怎么映射，随 PVE 和 ZFS 版本不同，这里也无法验证 | 不依赖这一点：小接口在宿主机上读 |
| 容器被攻破后能读到什么 | 所有电脑的全部历史文件，直接读文件系统 | 同样能读到历史文件内容（页面的功能就是读它们），但只能经过小接口的几个只读地址 |
| 能不能写 | 只读挂载挡住写入；但容器配置里多了一条通向保险库的挂载，配置写错一次（漏了 `ro=1`）就是可写 | 小接口的程序里没有写文件系统的代码路径；它的账号只有「读文件」一项特权 |
| 加一台电脑 | 要给网页容器加挂载点并重启容器 | 不用动网页容器 |

小接口多了一个常驻进程，这是代价。换来的是：网页容器的配置里永远只有一条挂载，而且指向的目录里只有一个套接字文件；`verify.sh` 能一眼核对这一点。

## 安全红线，以及各自靠什么保证

| 红线 | 靠什么保证 | 测试 |
|---|---|---|
| 网页和它的接口没有删除快照、释放锁、改保留规则的能力 | 网页的接口是一张写死的表（`vault_web/server.py` 的 `ROUTES`），小接口的也是（`system/code-vault-gate` 的 `ROUTES`）：只有读，加上往队列里放四种请求（改勾选、立即备份、添加/重新加入电脑、移除并封存电脑）。处理请求的 `code-vault-intake` 只允许 `zfs list`、`zfs create`、`zfs rename` 到 `vault/archive/` 下以及对封存数据集 `zfs set mountpoint=none`/`readonly=on`，绝不调用 `zfs destroy`/`release`/`rollback`；保留规则写死在程序里（最近 7 天的时间点全部保留，更早的每天留一份，永久保留），没有任何设置能改它 | `tests/test_vault_gate.py`（接口表、源码里没有删除类调用）、`tests/test_vault_intake.py`（只用四个受限 zfs 动词与封存校验）、`tests/test_vault_retention.py`（保留规则）、`tests/test_vault_web.py::test_the_page_interface_is_a_closed_list_with_nothing_destructive`、`tests/test_pve_deploy.py::test_no_deploy_script_contains_a_destructive_command` |
| 从网页移除一个目录，只停止以后的同步；已有历史照常保留 | 移除目录只改「下一轮同步哪些目录」。清理快照只由宿主机按保留规则做，和目录列表无关 | `tests/test_vault_web.py`（移除目录后旧时间点仍可浏览和找回）、`tests/test_vault_intake.py` |
| 网页容器被攻破，也不能影响宿主机上的快照 | 容器是非特权的，没有 ZFS 工具，没有挂保险库。它能做的只有调用小接口：读，和排队上面四种请求。「移除电脑」只会只读封存到 `vault/archive/`，不删快照和锁；「立即备份」受宿主机最小间隔限制，不能用来刷请求。排队的请求数有上限（200） | `tests/test_vault_gate.py`、`tests/test_vault_intake.py`、`verify.sh` 的越权请求探测 |
| 网页容器读不到任何电脑的拉取密钥 | 密钥在同步容器里。小接口只能打开 `snap.json` 登记的挂载点下的快照目录，路径逐级打开、不跟随符号链接；它的账号进不了 `/etc/pve`、`/root`、`/etc/ssh`、同步容器的根文件系统（见「小接口的加固」） | `tests/test_vault_gate.py`（路径越界、符号链接、时间点名越界）、`tests/test_pve_deploy.py`（推进网页容器的文件里没有同步程序和密钥） |
| 电脑上的 AI 直接调用这些接口 | 页面要登录（密码在安装时生成）；会改东西的请求要带页面自己的请求头并且来源一致。即使拿到登录状态，能做的也只是上表里的事：没有任何地址能删除、解锁或缩短保留 | `tests/test_vault_web.py`（未登录 401、跨站请求被拒、5 次错密码锁 60 秒） |

还有三条设计上的限制：

- **网页移除电脑只做只读封存，不删除数据**，也不能改配额。数据集改名到 `vault/archive/<名>-<YYYYMMDD>` 并设 `mountpoint=none`、`readonly=on`，保留全部历史快照和锁；之后可用同一名字从空数据集重新添加。
- **加入码**只能绑定第一台报到的电脑，24 小时有效，用过即废。电脑报到时若本机配置里已登记了不同的电脑名或根目录，页面当场拒绝而不进入指纹核对；核对一致并确认之后宿主机才开始登记。
- **已登记的电脑不会被静默顶替**：同名重新加入时，同步容器的 `known_hosts` 是唯一权威来源；主机密钥变化（例如电脑重装系统）时默认拒绝不改动，页面展示新旧指纹、经用户显式确认替换后才更新同步容器信任的主机密钥与浏览副本。

## 装了什么

**PVE 宿主机**

| 文件 | 位置 | 说明 |
|---|---|---|
| `system/code-vault-snap`、`system/code_vault_common.py` | `/usr/local/sbin/` | 原有程序，升级 |
| `system/code-vault-gate` | `/usr/local/sbin/code-vault-gate` | 只读小接口。账号 `cvgate`，只有 `CAP_DAC_READ_SEARCH`，没有网络 |
| `system/code-vault-intake` | `/usr/local/sbin/code-vault-intake` | 处理队列里的请求。root，由 `code-vault-intake.path` 在队列有东西时启动 |
| `system/code-vault-live` | `/usr/local/sbin/code-vault-live` | 实时浏览。root，只做一件事：在同步容器里以 `vb-<电脑>` 的身份只读列出或预览电脑上的文件。入口 `/run/code-vault-live/live.sock` 只有 root 和小接口的组能连，不挂进网页容器 |
| `deploy/pve/*.service`、`*.path`、`*.socket` | `/etc/systemd/system/` | 上面三个程序的单元 |
| `deploy/pve/code-vault-gate-hardening.conf` | `/etc/systemd/system/code-vault-gate.service.d/10-hardening.conf` | 小接口的挂载环境加固，可能被安装脚本自动撤掉，见下 |
| 页面数据 | `/var/lib/code-vault/web/{config,request,status,queue,join,result,sources}` | 只有 `queue` 属于 `cvgate`，其余属于 root |
| 套接字目录 | `/var/lib/code-vault/gate-sock/` | 只读挂进网页容器的 `/srv/code-vault-gate` |
| 部署记录 | `/etc/code-vault/web.json` | 网页容器编号、地址、备份位置、装过的程序版本、迁移时表示不了的电脑 |
| 旧程序备份 | `/var/lib/code-vault/backup/<时间>/` | 每次运行安装脚本前的程序，和当时的时间点清单 |

**同步容器**：`/usr/local/bin/code-vault-sync` 和 `code_vault_common.py` 升级；新增 `/var/lib/code-vault-browse/<电脑>/`，里面是浏览账号 `vb-<电脑>` 用的拉取密钥副本（`id_pull`，只有这个账号能读）和 `known_hosts`。原有的密钥、配置和挂载不动。

**网页容器**（新建）：`/opt/snapshot-ui/`（页面程序）、`/etc/vault-web.env`、`/etc/systemd/system/vault-web.service`（账号 `vaultweb`）、`/var/lib/vault-web/`（密码的散列、加入码）。

**每台电脑**（由「添加电脑」那条命令安装；升级已有的保险库后，每台已经加入的电脑运行一次 `deploy/pc/upgrade.py`，见「迁移现有部署」）：`/usr/local/sbin/{zfs-vault-agent,code_vault_common.py,code-vault-restore}`，有 ZFS 时还有 `zfs-autosnap`、`zfs-autosnap-admin` 和 polkit 策略；账号 `zfsbackup`；两行授权；`/etc/zfs-autosnap/vault-managed.json`；卸载脚本 `/usr/local/lib/snapshot-ui/vault-uninstall.py`。

## 部署（在 PVE 宿主机上，root）

前提：PVE 8 或更新；有一个 Debian 12 或 13 的容器模板（`pveam list local` 能看到）；PVE 宿主机不需要 `git`，按提交号下载 GitHub 源码包即可：

```bash
REV=<提交号>
mkdir -p "/root/snapshot-ui-${REV}"
curl -fsSL "https://github.com/jackche8/snapshot-ui/archive/${REV}.tar.gz" \
  | tar -xz --strip-components=1 -C "/root/snapshot-ui-${REV}"
cd "/root/snapshot-ui-${REV}"
```

### 已经有保险库（有 `/etc/code-vault/snap.json`）

选一个没用过的容器编号和一个空闲地址给网页容器。先只检查，再安装：

```bash
WEB_CTID=121 WEB_IP=192.168.1.61/24 GW=192.168.1.1 bash deploy/pve/install.sh --check
WEB_CTID=121 WEB_IP=192.168.1.61/24 GW=192.168.1.1 bash deploy/pve/install.sh
bash deploy/pve/verify.sh
```

**`--check` 只读，什么都不改。** 它打印：宿主机上的 `code-vault-snap` 是哪个版本、因此走哪个迁移分支；同步容器里 rsync 的版本；每台电脑会怎样迁移，表示不了的电脑各自的原因和处理办法。可以安装时退出码是 0；安装会停下时退出码是 3，并列出每一处。

迁移分支按宿主机 `code-vault-snap` 的 sha256 判断，不猜：

| 宿主机上的程序 | 分支 | 每台电脑的勾选 |
|---|---|---|
| 等于 `deploy/pve/baseline-f3d0b72.sha256` 里的基线 | 首次升级 | 按电脑现在的配置（目录、每个目录的排除、全局排除、是否保留 `.env`、是否遵守 `.gitignore`）生成修订 1，备份的内容和升级前相同；页面目录里已有的旧文档先备份到 `<这次的备份>/web-config/` 再替换 |
| 等于仓库里这一份，或者是这个脚本以前装过的（`web.json` 的 `v2_snap_sha256`） | 重复运行 | 已有的勾选不动 |
| 都不是 | 停下 | 什么都不改。先运行 `rollback.sh --programs` 换回基线，或者查清这份程序的来历 |

有电脑的配置表示不成勾选时，安装默认停下。看过 `--check` 列出的原因后，可以加 `--allow-unmigrated` 继续：这些电脑保持修订 0，照旧按电脑自己的配置备份，直到在页面上勾选并保存；它们会列在安装的结尾、`web.json` 的 `unmigrated` 和 `verify.sh` 里。同步容器里的 rsync 低于 3.1.0 时也会停下（实时浏览用不了）；不是 3.5.2 只提示，以安装时试列的结果为准。

安装的顺序：

1. 检查（上面这些，只读；停在这里什么都没改）。
2. 暂停定时备份，等正在跑的一轮结束。
3. 备份现在的程序、`snap.json` 和每台电脑的时间点清单到 `/var/lib/code-vault/backup/<时间>/`。
4. 迁移：写每台电脑的勾选和加入记录（`web/sources/<电脑>.json`），去掉同步容器缓存的电脑配置里旧版的保留天数（`keep_all_days`、`keep_daily_days`），在同步容器里建浏览账号 `vb-<电脑>`。这时宿主机上还是原来的程序；迁移没做完就停下时，原来的程序照常备份。
5. 拿着 `code-vault-snap` 的锁，先从 `snap.json` 去掉旧版的 `keep_all_days`、`keep_daily_days_floor`、`report_timeout_seconds`（保留规则固定在程序里），再换程序：宿主机的 `code_vault_common.py` → 同步容器的 `code_vault_common.py` → 同步容器的 `code-vault-sync` → 宿主机的 `code-vault-snap`、小接口、请求处理、实时浏览。每个文件都是先写到同一目录下的临时名、再改名，不会留下写了一半的程序。
6. 装单元，启动小接口，新建网页容器，以每台电脑的浏览账号试着列一次根目录。
7. 记录这次部署，启用定时备份，打印页面地址和登录密码（只显示这一次）。

第 5 步停在任何一个文件上，宿主机和同步容器里新旧程序混着，一轮也不能跑：定时备份保持停用（重启后也不会自己启动），脚本说明要重新运行 `install.sh`。重新运行把程序换完，再启用定时备份（`tests/test_install_order_rounds.py` 核对过每一个停下的位置）。

**定时备份的规则**：脚本先记下定时器是不是「已启用并且在运行」。还没开始换程序就退出时恢复成那个样子：原来开着就重新启用，原来关着就保持关着并说明。换程序换到一半退出时保持停用，直到重新运行换完。装完了一律启用。

整个过程不运行任何会改数据集的 zfs 命令（只有 `zfs list`）。接下来看「迁移现有部署」一节。

### 全新的 PVE

先要有 ZFS 池（见下面「还没有 vault 池」），然后：

```bash
WEB_CTID=121 WEB_IP=192.168.1.61/24 \
SYNC_CTID=120 SYNC_IP=192.168.1.60/24 \
GW=192.168.1.1 VAULT_QUOTA=180G \
bash deploy/pve/install.sh
bash deploy/pve/verify.sh
```

`VAULT_QUOTA` 是所有电脑加起来的总配额。每台电脑默认配额 50G；要改，在添加电脑之前写 `/etc/code-vault/enroll.json`：`{"quota": "120G"}`。

可选的参数：`WEB_PORT`（默认 8080）、`BRIDGE`（默认 `vmbr0`）、`STORAGE`（容器磁盘放哪，默认 `local-lvm`）、`VAULT_PARENT`（默认 `vault/sources`）、`THINPOOL`（默认 `pve/data`；保险库每轮都会检查它的用量，没有精简池就无法运行）。

脚本可以重复运行：已经做过的跳过，参数从 `/etc/code-vault/web.json` 取，密码不变。以后更新版本就是按新提交号下载并解压源码包，再运行一次 `bash deploy/pve/install.sh`。

### 暂停备份、掉线自愈与 24 小时提醒

- **暂停备份必须停定时器**：运行 `systemctl disable --now code-vault-snap.timer`。恢复时运行 `systemctl enable --now code-vault-snap.timer`。
- **同步容器掉线自愈**：`code-vault-snap` 每轮开始（通过宿主机安全预检后）会检查同步容器；单独执行 `pct stop <同步容器号>` 或宿主机刚开机尚未启动时，下一轮（5 分钟内）会自动 `pct start` 拉起并继续备份。若拉起失败，这一轮对每台电脑记录失败原因并提示 `pct start <同步容器号>`，不跑同步、不删除任何时间点。
- **网页容器不会自动拉起**：打不开页面时，在 PVE 宿主机上运行 `pct start <网页容器号>`（例如 `pct start 121`）。
- **超过 24 小时无成功备份提醒**：某台已勾选目录的电脑超过 24 小时没有完成一轮成功备份（包括离线、连续失败、或定时器停用），总览接口会给出提醒（最后成功时间与最近一次失败原因）。

### 还没有 vault 池

建池是不可撤销的操作，脚本不替你做。和 `system/README.md` 步骤 1A 相同：

```bash
lvs pve/data
lvcreate -V 200G -T pve/data -n vault-zfs
zpool create -o ashift=12 -O compression=lz4 -O atime=off -O mountpoint=none vault /dev/pve/vault-zfs
```

### 检查部署（`verify.sh`）

`bash deploy/pve/verify.sh` 只读，装完、迁移后、怀疑有问题时都可以运行。它逐项打印「通过」「注意」「不对」，有一项不对就以非 0 退出：

1. 小接口、请求处理的触发器和定时备份在运行。
2. 小接口不是 root，只有读文件这一项特权，没有网络；有没有用独立的挂载环境。
3. 请求目录的属主：小接口只能往 `queue` 里写。
4. 网页容器是非特权的，只读挂了小接口的目录，里面没有密钥，看不到保险库。
5. 小接口拒绝删除、解锁、改保留规则的请求和越界路径；能浏览现有的时间点。
6. 网页没有登录时不给任何数据，没有删除类的地址。
7. 安装前记下的时间点还在不在。不在的会逐个列出：只可能是旧程序在安装前按旧规则清理掉的，安装之后不应该再少，不是的话请停下来查。
8. 宿主机和同步容器里的程序是不是仓库里这一份（安装中途停下时这里会列出来）；`rollback.sh --programs` 要用的程序是不是 f3d0b72。
9. 实时浏览：入口在监听；同步容器里 rsync 的版本；每台电脑的浏览账号、目录和密钥副本的权限，别的账号读不到这份密钥；迁移时表示不了的电脑。

### 改登录密码

登录后在页面设置面板里直接改密码（需输入现密码，新密码至少 10 个字符，改完其他已登录会话失效）。忘记密码时可在 PVE 宿主机命令行重设：

```bash
printf '%s\n' '新密码至少十个字符' | pct exec 121 -- runuser -u vaultweb -- \
  env VAULT_WEB_STATE=/var/lib/vault-web PYTHONPATH=/opt/snapshot-ui python3 -B -m vault_web set-password
```

## 添加电脑

页面上点「添加电脑」，一个弹窗里四步：

1. 填电脑名（小写字母、数字、连字符，例如 `laptop`）和要备份的根目录（例如 `/data` 或 `/home/you`）。页面生成一条命令和一个加入码。
2. 在那台电脑上运行这条命令。形如：

   ```bash
   curl -fsS 'http://192.168.1.61:8080/j/<加入码>/install.py' -o /tmp/vault-join.py \
     && echo '<校验值>  /tmp/vault-join.py' | sha256sum -c - \
     && sudo python3 /tmp/vault-join.py
   ```

3. 命令打印这台电脑的 SSH 主机指纹，页面上也显示收到的指纹。两边一致再点「确认」。
4. 宿主机登记这台电脑（新建数据集、同步容器里的账号和密钥），命令收到公钥后写入授权，结束。

这条命令做的事：

- 检测 ZFS（根目录是不是在 ZFS 上）。**没有 ZFS 的电脑只加入保险库**，不装本机快照。
- 安装 `zfs-vault-agent` 和找回命令；有 ZFS 时安装本机快照 `zfs-autosnap`、`zfs-autosnap-admin`，电脑上还没有快照定时器时一并建好。
- 写入两行授权，都限定来源为同步容器的地址：root 的只读拉取（`rrsync -ro <根目录>`），和 `zfsbackup` 取设置的通道（只能运行 `zfs-vault-agent`，它只会打印这台电脑的保险库设置）。
- 核对主机指纹（上面第 3 步）。
- 它**不安装系统软件包**。缺 `rsync`（要有 `/usr/bin/rrsync`）或 SSH 服务时，它停下来告诉你装什么。

脚本本身的校验值写在命令里，它下载的程序包的校验值写在脚本里；任何一个对不上就停。

**可以重复运行**：加入码用过之后，同一条命令只核对已装好的部分，不改任何东西；要重装或更新，从页面再生成一条命令，已装好而且内容相同的部分会跳过，被替换的文件留一份 `<文件>.before-vault-join`。

**卸载**（在电脑上）：

```bash
sudo python3 /usr/local/lib/snapshot-ui/vault-uninstall.py
```

它只撤掉保险库部分（两行自己写入的授权、`zfs-vault-agent`、`code-vault-restore`、`vault-managed.json`、它新建的 `zfsbackup` 账号），不还原旧 agent；保留本机 ZFS 自动快照程序与定时器、`code_vault_common.py`（本机快照管理命令依赖它）、本机快照和 `/etc/zfs-autosnap/config.json`；PVE 上已有的备份历史不受影响。

**加入之后，保险库备份哪些目录、排除哪些，在 PVE 页面上管理。** 电脑上的本机页面会显示这一点并给出 PVE 页面的地址，不再接受这几项修改（避免两边各改各的）。在页面上第一次修改之前，沿用电脑自己原来的目录列表。

## 找回保险库里的文件

页面只生成命令；文件由你在电脑上取回。选中文件或文件夹和时间点，点「生成找回命令」，在电脑上运行：

```bash
code-vault-restore 'http://192.168.1.61:8080/r/<一次性凭证>'
```

- 文件放到 `/data/restore/<时间点>/<原路径>`（`--dest 目录` 可以换地方）。
- **绝不覆盖已有文件**：同名时自动加序号，`报告.txt` → `报告 (2).txt`。
- 凭证 15 分钟内有效，只能用一次。
- 单个文件也可以在页面上直接下载。

### 为什么不在 PVE 上开一个 `rrsync -ro` 的找回入口

考虑过让电脑用 rsync 直接从 PVE 拉。没有采用，原因是：

- rrsync 限制的是目录，不限制客户端选的参数。客户端带 `-L`（跟随符号链接）时，快照里一个指向 `/etc/shadow` 的符号链接会让 root 运行的 rsync 把宿主机的文件读出来。快照的内容来自电脑，电脑上的任何程序都能造这样的链接。
- 那需要在 PVE 上给每台电脑开一个 root 的 SSH 入口，这正是这套设计一直避免的。

现在的做法是页面 → 小接口打包 → 电脑下载：小接口逐级打开路径，全程不跟随符号链接；符号链接在包里就是一个链接，不是它指向的内容。

### 符号链接和路径越界的审查结果

- **小接口（读）**：路径拆成一段一段，从快照根目录开始逐级 `openat`，每一级都带 `O_NOFOLLOW`；`..`、空段、绝对路径、超长路径直接拒绝。时间点名必须完整匹配快照命名格式，不接受任何带 `/` 或 `..` 的名字。只读普通文件和目录，设备、管道、套接字一律跳过。符号链接只列出来、显示指向哪里，预览和下载都不跟过去。
- **找回命令（写）**：只在 `<目标>/<时间点>/` 下面写。逐级打开目录时不跟随符号链接；文件用「必须新建」的方式创建，已存在就换名字；包里的绝对路径和 `..` 拒绝。**符号链接最后才建**，所以前面写的任何文件都不会经过一个刚解出来的链接写到别处；链接建好后原样保留，指向哪里由你自己判断。包中途断了会报出来，不会当成完整。
- **测试**：`tests/test_vault_gate.py`、`tests/test_vault_restore_helper.py`、`tests/test_vault_web.py` 里有对应的用例（指向 `/etc/passwd` 的链接、`../` 越界、同名文件、截断的包）。

## 本机快照的浏览与找回

本机快照在电脑的 ZFS 上，不在 PVE 上。两种方案：

| | 电脑上保留一个只听 127.0.0.1 的小服务（选用） | PVE 通过只读通道去读电脑上的快照 |
|---|---|---|
| 是什么 | 现有的本机页面 `snapshot_ui`（127.0.0.1:4330，带令牌） | 在每台电脑上再开一条给 PVE 的 SSH 只读授权，指向 `.zfs/snapshot` |
| 好处 | PVE 没有任何进入电脑的通道；不新增授权；电脑不在线也不影响 PVE 页面 | 所有东西在一个页面里 |
| 代价 | 本机快照要在那台电脑上看；两个页面 | 网页容器（经同步容器或另一条通道）能读电脑上的全部历史，等于把「网页容器被攻破」的影响从保险库扩大到每台电脑；电脑关机时这部分是空的 |

选第一种。PVE 页面左侧的「本机快照」一项说明这一点并给出本机页面的地址（在那台电脑上打开）。这没有削弱任何一条红线：PVE 侧没有新增能力，电脑侧没有新增对外的服务。

## 迁移现有部署

现状：PVE 上有 vault 池和同步容器，电脑上有本机页面（4330）和手工安装的 agent、授权。

1. **在 PVE 上**按上面「已经有保险库」先运行 `install.sh --check`，看清每台电脑走哪个分支，再正式安装并运行 `verify.sh`。
2. **打开页面**，登录。每台电脑和它已有的全部时间点都在；勾选就是它原来备份的内容（修订 1）。核对一遍。
3. **电脑上的授权和密钥不用动。** 同步容器照旧用原来的拉取授权备份；实时浏览用的是同一把拉取密钥在同步容器里的副本，电脑上不新增授权。电脑要做的只有下面第 4 步，先做后做都行，不影响备份。
4. **更新电脑上的程序和本机页面**：在电脑的仓库目录里 `git pull && sudo python3 deploy/pc/upgrade.py`，然后 `systemctl --user restart snapshot-ui.service`。运行之前这台电脑照常备份，用的是同步容器里存着的它上次的设置（日志里会提示取不到能用的设置）。本机页面的保险库目录变成只读，并给出打开 PVE 页面的链接；本机快照的浏览和找回照旧。
5. 在页面上点一次「立即备份」，确认出现新的时间点、状态是「正常」、勾选显示已经生效。再运行一次 `bash deploy/pve/verify.sh`：它会核对安装前记下的时间点是否都还在。

从这以后，每台电脑备份哪些内容以 PVE 页面上保存的勾选为准；保留规则对所有电脑都一样：最近 7 天的时间点全部保留，更早的每天留一份，永久保留。网页和电脑都删不了备份。

**空间快满时**：保险库用量到了 `snap.json` 里的上限（`pool_stop_percent`、`quota_stop_percent`、`thinpool_stop_percent`），那一轮停下并报失败，页面上能看到原因；程序不会为了腾空间自动删时间点。

### 删除时间点（在 PVE 宿主机上，root）

```bash
code-vault-snap list --source desktop                                   # 时间点的名字，从新到旧
code-vault-snap delete --source desktop code-20261201T080000Z-1a2b3c4d   # 预览：列出要删的，什么都不删
code-vault-snap delete --source desktop code-20261201T080000Z-1a2b3c4d --yes   # 真的删
```

一次可以写多个名字。删除和定时清理走的是同一段程序：先解掉 `vault` 锁再删快照，宿主机的记录同步去掉，所以下一轮照常备份。

**不要手动 `zfs release` / `zfs destroy`**：宿主机记下的时间点会和 ZFS 对不上，这台电脑之后的每一轮都会报失败，也不再清理任何东西（`tests/test_vault_snap.py::test_r16_bug3_state_zfs_inconsistency_fails_even_with_no_prune`）。

下面任何一项不满足，一个都不删（`tests/test_vault_delete.py`）：

- 没有加 `--yes` 时只预览。
- 备份正在进行时不删（和每一轮用同一把锁），过一会儿再运行。
- 宿主机的记录和 ZFS 对得上（和每一轮开头同一个检查）。对不上时先看页面上这台电脑的状态。
- 每个名字都是这台电脑现有的时间点，没有写重复。
- 不能删最新的时间点：保留规则总是留最新的一个，电脑也就总有一个时间点。要删它，先备份一次，等新的出来再删。
- 时间点上除了 `vault` 没有别的锁（比如你自己加的 `zfs hold`）。

删到一半失败（例如快照正被占用）时就停下：前面删掉的已经删了，失败的那个补回 `vault` 锁，后面的不动，宿主机记录仍然和 ZFS 一致。每删一个都记在宿主机日志里（`journalctl -t code-vault-snap`）。页面上的时间点列表按 ZFS 里实际还在的显示，删完就看不到了。

数据和快照为什么不会丢：整个过程不运行 `zfs destroy`、`zfs release`、`zfs rollback`、`zfs set`；`snap.json` 只去掉旧版的三个保留和报告设置（改之前先备份）；不动同步容器原有的密钥和挂载；清理快照仍然只由 `code-vault-snap` 按保留规则做。安装脚本的测试核对了这一点（只出现 `zfs list`）。

## 回退

两种回退都先打印每台电脑「PVE 上的勾选」和「电脑自己的配置」的差异（`[对照]`，只读），再动手。回退之后按电脑自己的配置备份：只在 PVE 页面上加过的目录、单个文件和排除会停止生效（已有的时间点都还在），按这份差异在电脑上重新设置。在页面上新加入的电脑，自己的配置里没有目录，回退后什么都不备份；差异里会单独指出。检查和打印差异出错时，什么都没有改。

**只退掉网页这一层**（保险库继续用新程序备份）：

```bash
bash deploy/pve/rollback.sh
```

它依次：暂停定时备份并等正在跑的一轮结束 → 停用小接口、实时浏览和请求处理 → 关掉网页容器并取消开机自启（不销毁）→ 把页面上保存的勾选和排队的请求挪到 `/var/lib/code-vault/rollback/<时间>/` → 把定时备份恢复成回退前的样子。

**连程序也换回 f3d0b72**（只适用于从已有保险库升级上来的宿主机）：

```bash
bash deploy/pve/rollback.sh --programs
```

在上面的步骤之外：

- 动手之前，按 `deploy/pve/baseline-f3d0b72.sha256` 核对第一次安装前备份的四个程序确实是 f3d0b72，对不上就停下，什么都不改。全新部署的宿主机没有更早的程序，同样停下。
- 卸掉页面看历史时 ZFS 自动挂上的快照：只卸这一种，用 `umount -- <精确路径>`。f3d0b72 的同步程序见到镜像下有挂载会拒绝那一轮。卸不掉（有程序正在用）就停下、不换程序，这时网页这一层已经停用；ZFS 约 5 分钟后自己卸载，之后重跑。
- 把现在的新程序存到 `rollback/<时间>/`，然后拿着 `code-vault-snap` 的锁，按和安装相反的顺序换回：宿主机 `code-vault-snap` → 同步容器 `code-vault-sync` → 同步容器 `code_vault_common.py` → 宿主机 `code_vault_common.py`；再把安装时从 `snap.json` 去掉的三个键按第一次安装前的备份放回去。
- 删除同步容器里实时浏览用的拉取密钥副本。

状态文件不恢复：新程序只在状态里加了键，f3d0b72 不拒绝它不认识的键。旧程序万一读不了新程序写下的状态，会停下来并报失败，不会删除时间点；那种情况重新运行 `install.sh` 回到新版本。

**定时备份**：回退前「已启用并且在运行」的，回退做完或者还没开始换程序就退出时都重新启用；回退前就停着的保持停着，脚本会说明怎么启用。程序换到一半退出时保持停用，重新运行 `rollback.sh --programs`（或 `install.sh`）换完才恢复。

**回退不做的事**：不跑备份；不删除数据集、快照和锁，不销毁容器，不运行任何会改数据的 zfs 命令（测试守着）。脚本也不核对时间点「只增不减」：每一轮备份本来就按保留规则清理到期的时间点，跨一轮的核对会误报。

**电脑上**（每台加入过的，以 root），让本机页面重新可以管理保险库目录：

```bash
rm -f /etc/zfs-autosnap/vault-managed.json
```

回退后旧的保留规则重新生效：每台电脑按它自己设置里的 `keep_all_days`、`keep_daily_days` 清理（不少于 `snap.json` 里的下限），新版本永久保留的每天一份超过这个天数的会被删掉。已经运行过 `deploy/pc/upgrade.py` 的电脑，设置里没有 `keep_all_days`、`keep_daily_days`，换回旧程序后它的每一轮都会失败（不删任何时间点），要把电脑上的程序和设置换回升级前的版本；仓库里没有做这件事的工具。没有运行过的电脑，只读拉取授权、`zfs-vault-agent` 和本机快照都不用动。本机页面是从电脑上的仓库直接运行的：把仓库换回升级前的版本并 `systemctl --user restart snapshot-ui.service`，保险库目录就恢复成可以编辑。

想重新启用，再运行一次 `install.sh`。

## 卸载与重装（在 PVE 宿主机上，root）

需要把整套保险库清理干净再全新重装时，使用 `deploy/pve/uninstall.sh`。**务必先运行 `--check`（只读，什么都不改）核对每一步：**

```bash
bash deploy/pve/uninstall.sh --check
bash deploy/pve/uninstall.sh
```

执行顺序：

1. 停用触发器与常驻服务（`code-vault-snap.timer`、`code-vault-intake.path`、`code-vault-live.socket`、`code-vault-gate.service`），停止 `code-vault-live.service`，并等待在途的 `code-vault-snap.service` 和 `code-vault-intake.service` 自然结束（不直接打断正在处理的页面请求）。
2. 若同步容器未运行先启动它，逐台调用源码包里的 `code-vault-intake remove --name <电脑名> --json`，把 `vault/sources/<电脑>` 只读封存到 `vault/archive/<电脑>-<日期>`（已有 `vault/archive` 直接复用，所有快照原样保留；封存记录写在 `/var/lib/code-vault/archive/`）。
3. 核对 `vault/sources` 下再无未登记的子数据集（若有孤儿数据集立刻停下并列出名字，避免重装后空账本撞上旧快照导致每轮失败）。
4. 停止同步容器和网页容器，逐个确认活跃 `mpN` 都是绝对路径绑定挂载后执行 `pct set --delete mpN` 解绑，再 `pct destroy`；若发现非绝对路径存储卷或 `lxc.mount.entry`，立即停下不销毁。半途失败后重跑时，若 `snap.json` 已无电脑且容器已销毁，会自动跳过该容器的主机名和挂载检查继续收尾。
5. 将 `/usr/local/sbin/{code-vault-*,code_vault_common.py}`、`/etc/systemd/system/code-vault-*`（含 `code-vault-gate.service.d`）、`/etc/code-vault`、`/var/lib/code-vault`（含 `/var/lib/code-vault/archive/` 封存记录）整体移到 `/root/code-vault-old-<日期>/`（不覆写已有归档目录），重载 systemd 并删除系统账号 `cvgate`。

`uninstall.sh` 本身只调用只读的 `zfs list`（`--check` 也绝不会执行 `pct start`），绝不删除 ZFS 存储池、`vault/sources` 父数据集或 `vault/archive/` 下的封存快照。

**全新重装**：卸载完成后，在源码包目录里按「全新的 PVE」一节直接运行 `install.sh`（已有的 `vault/sources` 配额会自动保留跳过）：

```bash
WEB_CTID=121 WEB_IP=192.168.1.61/24 \
SYNC_CTID=120 SYNC_IP=192.168.1.60/24 \
GW=192.168.1.1 VAULT_QUOTA=180G \
bash deploy/pve/install.sh
bash deploy/pve/verify.sh
```

重装完成后，打开新页面重新点击「添加电脑」并在各台电脑上运行生成的命令（或先在电脑上运行 `sudo python3 /usr/local/lib/snapshot-ui/vault-uninstall.py` 清理旧授权）。旧备份仍只读保留在 `vault/archive/` 下。

## 小接口的加固

`code-vault-gate` 固定的部分（写在单元文件里）：账号 `cvgate`；能力只留 `CAP_DAC_READ_SEARCH`（可以读任何文件，但不能写、不能改属主、不能挂载）；`NoNewPrivileges`；`PrivateNetwork`（没有网卡）；只允许 Unix 套接字；内存上限 256M。

可选的部分（`10-hardening.conf`，默认启用）：独立的挂载环境，文件系统只读，`/etc/pve`、`/root`、`/etc/ssh`、`/etc/shadow`、`/var/lib/lxc`、`/var/lib/vz`、同步容器的根文件系统（当它在宿主机上直接可见时）对小接口不可见。

之所以分开：ZFS 的快照是访问时由内核自动挂载的，自动挂载在独立的挂载环境里是否可见，这里没法验证。所以 `install.sh` 在启用加固后会让小接口真的列一次现有时间点的内容；读不到就自动撤掉这一组选项并打印一行说明，结果记在 `web.json` 的 `gate_hardening` 里。`verify.sh` 会显示当前是哪一种。也可以手动指定：`GATE_HARDENING=off bash deploy/pve/install.sh`。

撤掉之后小接口仍然不是 root、没有网络、没有任何写入能力；区别是它的「读任何文件」不再被挡在那几个目录之外，这时保护拉取密钥的只剩小接口程序本身的路径检查（它只打开 `snap.json` 登记的挂载点下的快照目录）。

## 页面

页面在 `web/pve/`（没有构建步骤），由网页容器里的 `vault_web` 提供。实际样子和每种状态见 [`docs/pve-page/`](pve-page/README.md) 里的截图。

- **布局**：模板 D。顶栏是电脑、页签「浏览」「备份范围」和「立即备份」，下面一行是状态（上次备份、频率、备份项、保险库用量）。手机上逐层进入。页面由 `web/pve/` 里的几个 ES 模块组成（`app.js` 入口，`logic.js` 纯函数，`api.js` 请求，`ui-*.js` 各块界面），不用 `innerHTML`。
- **浏览**：第一层是这台电脑的备份项，再逐层进入文件夹。右栏是这个文件夹（含子文件夹）的更改记录：每一轮新增、修改、删除、改名了哪些文件，来自相邻两个时间点的 `zfs diff`（宿主机的 `code-vault-live` 计算，经小接口 `GET /v1/history`，页面服务 `GET /api/history`），已有的时间点都能看；算不出来的一轮标「无法列出明细」。点某一轮可以「看这时的样子」。点文件看预览和各个版本。`.env` 一类的敏感文件只显示信息，不显示内容。
- **恢复**：另存一份到电脑上的 `/data/restore/<时间点>/<原路径>`，不覆盖现有文件。页面给出一次性的命令，在电脑上运行（电脑上的 `code-vault-restore` 由「添加电脑」安装）。
- **备份范围**：勾选电脑上现在的文件，三态复选框，改完点「保存」。先由 PVE 试算，确认框列出备份范围实际的变化（扩大的、不再同步的），确认后保存，在下一次成功备份时生效。取消勾选只停止以后的同步，已有的时间点照常保留。
- **PVE 没有及时答复时**：正式保存交给 PVE 后没等到结果，页面留着草稿并标成「已提交，正在等待 PVE 确认」，之后凭这次提交的编号向 PVE 问结果：保存了就显示「已保存」；被拒绝就说明原因，改动还留在页面上。
- **添加电脑**：单个弹窗里的分步清单，见上面「添加电脑」一节。
- **离线和出错**：电脑离线时只能看时间点、只能取消勾选，重新上线后自动恢复；读取超时、PVE 不知道这台电脑的根目录、空间达到停止阈值，各有自己的提示。

电脑上的本机页面（127.0.0.1:4330）里，保险库目录是只读的，并给出打开 PVE 页面的链接；本机快照的浏览和找回照旧。

### 页面的测试

页面测试在无头 Chromium（Playwright）里打开真实的 `web/pve/`，由真实的页面服务连同它的 CSP 一起提供。分三个文件，可以按文件并行：

- `tests/test_pve_page.py`：浏览、更改记录、预览、恢复、出错、登录、手机、添加电脑；
- `tests/test_pve_page_save.py`：勾选、改动清单、试算和保存、离线、保存被拒；
- `tests/test_pve_page_async.py`：PVE 没有及时答复的保存和它的结果、迟到的回答、读勾选、列表什么时候重读。

接口一律用 `tests/fixtures/pve_api/*.json` 的样例回答；页面发出的每个请求、收到的每个回答都按契约（`vault_web/contract.py`）检查，没有样例的请求让测试失败。少数测试把接口转给真实的页面服务。做法见 [`docs/pve-page/README.md`](pve-page/README.md)。运行它们（以及本机页面的 `tests/test_snapshot_ui_e2e.py`）需要 Playwright 和测试用的 Chromium。

`tests/pve_page_logic.js` 用 node 检查页面里的纯函数，不需要浏览器：`node tests/pve_page_logic.js web/pve/logic.js tests/fixtures/pve_api`。

截图只用来对照版式，页面的行为以测试为准。

## 传输

页面默认是局域网里的明文 HTTP（端口 8080）。这意味着同一网段上能截改流量的设备可以看到登录密码和浏览的文件内容，也可以在「添加电脑」那条命令下载时做手脚；命令里的校验值能发现下载被改，但命令本身是从页面上复制的。如果你的局域网里有不受信任的设备，请在网页容器前面放一个带证书的反向代理，并把 `/etc/vault-web.env` 里的 `VAULT_WEB_PUBLIC_URL` 改成 `https://…` 的地址。

## 没有验证过的部分

- 真实 PVE 上的 `pct create`、`pct set -mp0 …,ro=1`、套接字文件穿过只读挂载后能否从非特权容器连上。
- 小接口以非 root 账号加 `CAP_DAC_READ_SEARCH` 读取 `snapdir=hidden` 数据集下的 `.zfs/snapshot`，以及快照的自动挂载（有加固和没有加固两种情况）。
- systemd 单元里的各项限制在你的 PVE 版本上是否都被接受。
- 电脑上真实的 `sshd`、`rrsync`、`useradd`、systemd 定时器。
- 「添加电脑」的整条链路只在测试里用假的 `pct` 和 `zfs` 跑通过。
- 页面只在无头 Chromium 里测试过，没有在别的浏览器和真实的手机上看过。
- 真实 PVE 上 `pct push` 加 `pct exec mv -fT` 换程序是不是原子的，真实锁路径上的 `flock`，非特权容器里的 `runuser` 和 uid 映射。
- 实时浏览：`code-vault-live` 的 systemd 套接字，以及加固后的小接口能不能连上 `/run/code-vault-live/live.sock`。同步容器里的 rsync 只在 3.5.2 上验证过输出格式。
- 快照的自动挂载如果经挂载传播出现在同步容器里，宿主机卸载后容器里是否也消失（`rollback.sh --programs` 只在宿主机上卸）。没消失的话，旧程序那一轮会失败、不删时间点，ZFS 到期卸载后下一轮恢复。

`verify.sh` 覆盖了其中能在宿主机上直接检查的部分。任何一项不对，它会指出是哪一项。
