# 全部部署在 PVE，每台电脑只运行一次命令

这份文档讲的是保险库页面在 PVE 上的装法：怎么部署、怎么添加电脑、怎么找回文件、已有部署怎么迁过来、怎么退回去，以及每个设计为什么这样选。逐条手工安装的写法仍在 [`system/README.md`](../system/README.md)，两种装法装出来的是同一套程序和同一套数据。

> **没有在真实 PVE 上验证过。** 这里的程序和脚本都在测试里跑过（假的 `pct`、`zfs`、`systemctl`，真实的文件、套接字和 HTTP），但没有在真实的 PVE、真实的 ZFS 和真实的 SSH 上运行过。第一次部署请按「部署」一节做完后运行 `deploy/pve/verify.sh`，并留意文末「没有验证过的部分」。

## 结构

```text
电脑（desktop、laptop …）                     PVE 宿主机
  本机页面 127.0.0.1:4330                        code-vault-snap（root，每 5 分钟；拍快照、加锁、按保留规则清理）
  （浏览和找回本机快照）                          code-vault-intake（root；处理页面排队的三种请求）
  zfs-vault-agent、只读拉取授权                   code-vault-gate（账号 cvgate；只读小接口，没有网络）
        ▲  只读拉取（rrsync -ro）                        ▲ 只经过一个套接字文件
        │                                               │
  同步容器 code-vault-sync（非特权）             网页容器 vault-web（非特权，新建）
  持有每台电脑的拉取密钥                          不持有任何密钥；不挂保险库；只挂小接口的目录（只读）
  /mirror/<电脑> ← 宿主机 /vault/sources/<电脑>   浏览器 → http://<网页容器地址>:8080
```

- **网页在一个新的、独立的非特权容器里**，不和同步容器合并。它里面没有拉取密钥，没有 SSH 私钥，也没有挂保险库的任何目录。
- **网页读快照的方式：宿主机上的只读小接口**（`code-vault-gate`）。网页容器只通过一个套接字文件和它说话；这个文件所在的目录以只读方式挂进容器。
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
| 网页和它的接口没有删除快照、释放锁、修改宿主机保留下限的能力；保留时间在页面上改短，不会当天生效 | 网页的接口是一张写死的表（`vault_web/server.py` 的 `ROUTES`），小接口的也是（`system/code-vault-gate` 的 `ROUTES`）：只有读，加上往队列里放四种请求（改目录和排除规则、立即备份、添加电脑、改全局配置）。处理请求的 `code-vault-intake` 只调用 `zfs list` 和 `zfs create`，不改 `snap.json`。保留时间只能通过「全局配置」改，规则在 `system/code_vault_common.py` 里，由宿主机执行：不能低于写死的下限（7 天 / 30 天）和 `snap.json` 里的下限；改长立即生效；改短先记为「待生效」，7 天后才生效，这期间在页面上改回原值即取消。全局配置文件读不出来时这一轮直接失败，不会退回更短的保留时间 | `tests/test_global_settings.py`（取值范围、推迟生效、坏文件报错）、`tests/test_vault_gate.py`（接口表、源码里没有删除类调用）、`tests/test_vault_intake.py`（只用两个 zfs 动词、`snap.json` 不变、改短要等 7 天）、`tests/test_vault_web.py::test_the_page_interface_is_a_closed_list_with_nothing_destructive`、`tests/test_vault_web.py::test_global_settings_drive_every_round_and_a_shorter_retention_waits`（真实的备份流程：改长后旧时间点不被清理，改短 7 天后才清理）、`tests/test_pve_deploy.py::test_no_deploy_script_contains_a_destructive_command` |
| 从网页移除一个目录，只停止以后的同步；已有历史照常保留 | 移除目录只改「下一轮同步哪些目录」。清理快照只由宿主机按保留规则做，和目录列表无关 | `tests/test_vault_web.py`（移除目录后旧时间点仍可浏览和找回）、`tests/test_vault_intake.py` |
| 网页容器被攻破，也不能影响宿主机上的快照 | 容器是非特权的，没有 ZFS 工具，没有挂保险库。它能做的只有调用小接口：读，和排队上面四种请求。它能把保留时间改短到下限（7 天 / 30 天），但要等 7 天才生效，这期间页面上一直显示这条待生效的改动。「立即备份」受宿主机最小间隔限制，不能用来刷请求。排队的请求数有上限（200） | `tests/test_vault_gate.py`、`tests/test_vault_intake.py`、`verify.sh` 的越权请求探测 |
| 网页容器读不到任何电脑的拉取密钥 | 密钥在同步容器里。小接口只能打开 `snap.json` 登记的挂载点下的快照目录，路径逐级打开、不跟随符号链接；它的账号进不了 `/etc/pve`、`/root`、`/etc/ssh`、同步容器的根文件系统（见「小接口的加固」） | `tests/test_vault_gate.py`（路径越界、符号链接、时间点名越界）、`tests/test_pve_deploy.py`（推进网页容器的文件里没有同步程序和密钥） |
| 电脑上的 AI 直接调用这些接口 | 页面要登录；会改东西的请求要带页面自己的请求头并且来源一致。即使拿到登录状态，能做的也只是上表里的事：没有任何地址能删除、解锁或让保留时间当天变短 | `tests/test_vault_web.py`（未登录 401、跨站请求被拒、5 次错密码锁 60 秒） |
| 没有默认密码，登录密码只能由打开页面的人设置一次 | 安装脚本不生成密码。还没有密码时，不登录能做的只有设置密码（`/api/setup`）；密码文件一旦存在这个地址就不再接受请求，文件损坏时也一样。改密码要先给出现在的密码，输错计入登录的错误次数，改完后其他设备上的登录全部失效 | `tests/test_vault_web.py::test_first_visit_sets_the_password_once_and_there_is_no_default`、`::test_changing_the_password_needs_the_current_one_and_ends_other_sessions`、`tests/test_pve_page.py`（页面上的设置密码和改密码）、`tests/test_pve_deploy.py`（安装脚本不设置也不打印密码） |

还有四条设计上的限制：

- **网页不能移除一台电脑**，也不能改已有电脑的配额。添加电脑只新建数据集，不改已有的；全局配置里的配额只用于以后添加的电脑。
- **第一次打开页面的人设置密码。** 装好之后到设置密码之前，局域网里任何能打开页面的人都可以抢先设置。所以装完请马上打开页面设置；`install.sh` 和 `verify.sh` 在密码还没设置时都会提醒。被别人抢先时，在 PVE 上重设密码（见「登录密码」）。
- **加入码**只能绑定第一台报到的电脑，24 小时有效，用过即废。页面先显示那台电脑的主机指纹，你确认之后宿主机才开始登记。
- **已登记的电脑不会被同名的另一台顶替**：重复加入时，同步容器里已经信任的主机密钥必须都在这次报到的密钥里，否则拒绝。

## 装了什么

**PVE 宿主机**

| 文件 | 位置 | 说明 |
|---|---|---|
| `system/code-vault-snap`、`system/code_vault_common.py` | `/usr/local/sbin/` | 原有程序，升级 |
| `system/code-vault-gate` | `/usr/local/sbin/code-vault-gate` | 只读小接口。账号 `cvgate`，只有 `CAP_DAC_READ_SEARCH`，没有网络 |
| `system/code-vault-intake` | `/usr/local/sbin/code-vault-intake` | 处理队列里的请求。root，由 `code-vault-intake.path` 在队列有东西时启动 |
| `deploy/pve/*.service`、`*.path` | `/etc/systemd/system/` | 上面两个程序的单元 |
| `deploy/pve/code-vault-gate-hardening.conf` | `/etc/systemd/system/code-vault-gate.service.d/10-hardening.conf` | 小接口的挂载环境加固，可能被安装脚本自动撤掉，见下 |
| 页面数据 | `/var/lib/code-vault/web/{config,request,status,queue,join,result,sources}` | 只有 `queue` 属于 `cvgate`，其余属于 root |
| 套接字目录 | `/var/lib/code-vault/gate-sock/` | 只读挂进网页容器的 `/srv/code-vault-gate` |
| 部署记录 | `/etc/code-vault/web.json` | 网页容器编号、地址、备份位置 |
| 旧程序备份 | `/var/lib/code-vault/backup/<时间>/` | 每次运行安装脚本前的程序，和当时的时间点清单 |

**同步容器**：`/usr/local/bin/code-vault-sync` 和 `code_vault_common.py` 升级，其余不动。

**网页容器**（新建）：`/opt/snapshot-ui/`（页面程序）、`/etc/vault-web.env`、`/etc/systemd/system/vault-web.service`（账号 `vaultweb`）、`/var/lib/vault-web/`（密码的散列、加入码）。

**每台电脑**（由那条命令安装）：`/usr/local/sbin/{zfs-vault-agent,code_vault_common.py,code-vault-restore}`，有 ZFS 时还有 `zfs-autosnap`、`zfs-autosnap-admin` 和 polkit 策略；账号 `zfsbackup`；两行授权；`/etc/zfs-autosnap/vault-managed.json`；卸载脚本 `/usr/local/lib/snapshot-ui/vault-uninstall.py`。

## 部署（在 PVE 宿主机上，root）

前提：PVE 8 或更新；有一个 Debian 12 或 13 的容器模板（`pveam list local` 能看到）；宿主机上有 `git`。

```bash
git clone https://github.com/jackche8/snapshot-ui.git /root/snapshot-ui
cd /root/snapshot-ui
```

### 已经有保险库（有 `/etc/code-vault/snap.json`）

选一个没用过的容器编号和一个空闲地址给网页容器：

```bash
WEB_CTID=121 WEB_IP=192.168.1.61/24 GW=192.168.1.1 bash deploy/pve/install.sh
bash deploy/pve/verify.sh
```

脚本会：暂停定时备份并等正在跑的一轮结束 → 备份现在的程序和时间点清单 → 升级宿主机和同步容器里的程序 → 装小接口和请求处理 → 新建网页容器 → 打印页面地址 → 重新启用定时备份。没有默认密码：装完马上打开页面，第一次打开时设置登录密码。它不运行任何会改数据集的 zfs 命令。接下来按「迁移」一节，把现有的电脑接到页面上。

### 全新的 PVE

先要有 ZFS 池（见下面「还没有 vault 池」），然后：

```bash
WEB_CTID=121 WEB_IP=192.168.1.61/24 \
SYNC_CTID=120 SYNC_IP=192.168.1.60/24 \
GW=192.168.1.1 VAULT_QUOTA=180G \
bash deploy/pve/install.sh
bash deploy/pve/verify.sh
```

`VAULT_QUOTA` 是所有电脑加起来的总配额。每台电脑默认配额 50G；要改，在添加电脑之前到页面的「全局配置」里改「新加电脑的空间配额」（没有在页面上保存过全局配置时，也认 `/etc/code-vault/enroll.json`：`{"quota": "120G"}`）。

可选的参数：`WEB_PORT`（默认 8080）、`BRIDGE`（默认 `vmbr0`）、`STORAGE`（容器磁盘放哪，默认 `local-lvm`）、`VAULT_PARENT`（默认 `vault/sources`）、`THINPOOL`（默认 `pve/data`；保险库每轮都会检查它的用量，没有精简池就无法运行）。

脚本可以重复运行：已经做过的跳过，参数从 `/etc/code-vault/web.json` 取，已经设置的密码和全局配置不变。以后更新版本就是 `git pull` 后再运行一次。

### 还没有 vault 池

建池是不可撤销的操作，脚本不替你做。和 `system/README.md` 步骤 1A 相同：

```bash
lvs pve/data
lvcreate -V 200G -T pve/data -n vault-zfs
zpool create -o ashift=12 -O compression=lz4 -O atime=off -O mountpoint=none vault /dev/pve/vault-zfs
```

### 登录密码

没有默认密码。第一次打开页面时，页面让你设置登录密码（至少 10 个字符，输入两次），设置完直接进入。之后要改，在页面右上角的「全局配置」→「登录密码」里输入现在的密码和新密码；改完后其他设备上的登录全部失效。

忘记密码，或者密码被别人抢先设置了，在 PVE 上重设（需要 PVE 的 root）：

```bash
printf '%s\n' '新密码至少十个字符' | pct exec 121 -- runuser -u vaultweb -- \
  env VAULT_WEB_STATE=/var/lib/vault-web PYTHONPATH=/opt/snapshot-ui python3 -B -m vault_web set-password
pct exec 121 -- systemctl restart vault-web.service   # 让已经登录的浏览器全部退出
```

## 全局配置

页面右上角的齿轮。这里的设置对所有电脑生效，保存后从下一轮备份开始使用：

| 项 | 取值 | 说明 |
|---|---|---|
| 自动备份间隔 | 10–1440 分钟 | PVE 每隔这么久同步一次每台电脑。不会快于宿主机的最小间隔（`snap.json` 的 `min_interval_minutes`） |
| 全部保留 | 7–3650 天 | 这些天内的每个时间点都保留 |
| 每天一份保留 | 30–3650 天，且不少于上一项 | 更早的时间点每天留一份 |
| 保留 .env 密钥文件 | 开 / 关 | 开着时，即使 `.gitignore` 忽略了 `.env` 也照样备份；关掉只是不再强制备份，并不会排除 `.env` |
| 遵守各仓库的 .gitignore | 开 / 关 | |
| 新加电脑的空间配额 | 例如 `50G`、`200G`、`1T` | 只用于以后添加的电脑，不改已有电脑的配额 |
| 登录密码 | 至少 10 个字符 | 见上面「登录密码」 |

每台电脑备份哪些目录、排除什么，仍然在各自的目录上设置，不在这里。

**保存之前和之后。** 没有保存过全局配置时，每台电脑沿用自己配置里的间隔和保留时间，页面上显示的是它们现在在用的值（保留时间取最长的，间隔取最短的）。第一次保存之后以页面为准，各台电脑自己设的间隔和保留时间不再使用。

**保留时间怎么保证不会误删。**

- 改长：立即生效。
- 改短：先记为「待生效」，7 天后才生效；这期间仍按原来的保留时间执行，页面上一直显示这条待生效的改动，把两个天数改回原值再保存就取消了。重复保存同一个目标不会把日期往后推。
- 下限：页面上填不了少于 7 天 / 30 天的值；`snap.json` 里的下限（`keep_all_days`、`keep_daily_days_floor`）更高时以它为准。这些下限只能在 PVE 上用 root 改，页面改不了。
- 全局配置文件（`/var/lib/code-vault/web/settings/global.json`，只有宿主机上的 root 能写）读不出来或内容不对时，这一轮直接失败并在页面上报「PVE 上保存的全局配置无法读取」，不同步也不清理；在页面上重新保存一次即可恢复，这时以各台电脑上一轮在用的保留时间为基准，改短同样要等 7 天。

需要知道的取舍：拿到页面密码的人可以把保留时间改到下限，7 天后生效。这 7 天按宿主机的时钟算。想让更长的保留时间无论如何都不能从页面上改短，把它写进 `snap.json` 的下限。

**只能在 PVE 上改、不在页面上的参数**（都在 `/etc/code-vault/snap.json`，改它需要 PVE 的 root）：保留下限、两次备份的最小间隔、存储池和配额的停止线、一次清理最多删多少的刹车、各种超时；页面的监听地址在 `/etc/vault-web.env`。它们是保护已有备份或这台宿主机的限制，所以不交给网页。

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
- 写入两行授权，都限定来源为同步容器的地址：root 的只读拉取（`rrsync -ro <根目录>`），和 `zfsbackup` 的报告通道（只能运行 `zfs-vault-agent`）。
- 核对主机指纹（上面第 3 步）。
- 它**不安装系统软件包**。缺 `rsync`（要有 `/usr/bin/rrsync`）或 SSH 服务时，它停下来告诉你装什么。

脚本本身的校验值写在命令里，它下载的程序包的校验值写在脚本里；任何一个对不上就停。

**可以重复运行**：加入码用过之后，同一条命令只核对已装好的部分，不改任何东西；要重装或更新，从页面再生成一条命令，已装好而且内容相同的部分会跳过，被替换的文件留一份 `<文件>.before-vault-join`。

**卸载**（在电脑上）：

```bash
sudo python3 /usr/local/lib/snapshot-ui/vault-uninstall.py
```

它删掉两行授权和这条命令装上的东西，把被替换的文件放回去。它不删本机快照，不动 `/etc/zfs-autosnap/config.json`；PVE 上已有的时间点照常按保留规则保留。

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

现状：PVE 上有 vault 池和同步容器 CT120，电脑 `desktop` 上有本机页面（4330）和手工安装的 agent、授权。

1. **在 PVE 上**运行上面「已经有保险库」的两条命令。这一步之后保险库照常按原来的方式备份，只是程序换成了新版本。
2. **打开页面**，登录，应该能看到 `desktop` 和它已有的全部时间点。
3. **点「添加电脑」，电脑名填 `desktop`，根目录填现在的（例如 `/data`）**，在 `desktop` 上运行生成的命令。因为这台电脑已经登记过，而且同步容器信任的主机密钥就在它报到的密钥里，宿主机按「同一台电脑」处理：不新建数据集，不换密钥。命令会把电脑上的 `zfs-vault-agent` 和 `code_vault_common.py` 更新到新版本（旧文件留作 `.before-vault-join`），装上找回命令，并写入「目录在 PVE 上管理」的标记。**这一步必须做**：新版本的报告里可能出现「保险库为空」这个状态，旧的 agent 不认识。
4. **更新电脑上的本机页面**：在 `desktop` 的仓库目录里 `git pull`，然后 `systemctl --user restart snapshot-ui.service`。
5. 在页面上点一次「立即备份」，确认出现新的时间点、状态是「正常」。再运行一次 `bash deploy/pve/verify.sh`：它会核对安装前记下的时间点是否都还在。

数据和快照为什么不会丢：整个过程不运行 `zfs destroy`、`zfs release`、`zfs rollback`、`zfs set`，不动 `snap.json`，不动同步容器的密钥和挂载；清理快照仍然只由 `code-vault-snap` 按保留规则做。安装脚本的测试核对了这一点（只出现 `zfs list`）。

## 回退

**只退掉网页这一层**（保险库继续用新程序备份）：

```bash
bash deploy/pve/rollback.sh
```

它停用小接口和请求处理，关掉网页容器（不销毁），把页面上保存的目录设置挪到 `/var/lib/code-vault/rollback/<时间>/`。之后每台电脑备份哪些目录，改回由它自己的配置决定。页面上保存过的全局配置（备份间隔、保留时间）留在原处继续生效，所以停用网页不会让保留时间变短。然后在每台加入过的电脑上：

```bash
sudo rm -f /etc/zfs-autosnap/vault-managed.json
```

注意：在 PVE 页面上改过的目录列表不会写回电脑。回退后请在本机页面上核对一遍保险库目录。

**连程序也换回迁移前的版本**：

```bash
bash deploy/pve/rollback.sh --programs
```

它从第一次安装前的备份里把宿主机和同步容器的程序放回去。电脑上对应地运行卸载命令，或者把 `/usr/local/sbin/zfs-vault-agent.before-vault-join` 和 `code_vault_common.py.before-vault-join` 放回原名。要注意的是：新程序可能已经在状态里写了旧程序不认识的内容（例如「日期不确定」标记、空保险库状态）。旧程序遇到看不懂的状态会停下来并报失败，不会删除时间点；那种情况请重新运行 `install.sh` 回到新版本。所以这一步只建议在刚迁移、发现问题时使用。

旧程序不认识全局配置。保存过全局配置时，这条命令会先停下来说明后果：换回旧程序后，间隔和保留时间改回由每台电脑自己的配置决定，保留时间可能比现在短，超出的时间点会在之后的备份里被清理。确认要这样做，先把 `/var/lib/code-vault/web/settings/global.json` 挪到别处，再运行一次。

两种回退都不删除数据集、快照和锁。想重新启用，再运行一次 `install.sh`。

## 小接口的加固

`code-vault-gate` 固定的部分（写在单元文件里）：账号 `cvgate`；能力只留 `CAP_DAC_READ_SEARCH`（可以读任何文件，但不能写、不能改属主、不能挂载）；`NoNewPrivileges`；`PrivateNetwork`（没有网卡）；只允许 Unix 套接字；内存上限 256M。

可选的部分（`10-hardening.conf`，默认启用）：独立的挂载环境，文件系统只读，`/etc/pve`、`/root`、`/etc/ssh`、`/etc/shadow`、`/var/lib/lxc`、`/var/lib/vz`、同步容器的根文件系统（当它在宿主机上直接可见时）对小接口不可见。

之所以分开：ZFS 的快照是访问时由内核自动挂载的，自动挂载在独立的挂载环境里是否可见，这里没法验证。所以 `install.sh` 在启用加固后会让小接口真的列一次现有时间点的内容；读不到就自动撤掉这一组选项并打印一行说明，结果记在 `web.json` 的 `gate_hardening` 里。`verify.sh` 会显示当前是哪一种。也可以手动指定：`GATE_HARDENING=off bash deploy/pve/install.sh`。

撤掉之后小接口仍然不是 root、没有网络、没有任何写入能力；区别是它的「读任何文件」不再被挡在那几个目录之外，这时保护拉取密钥的只剩小接口程序本身的路径检查（它只打开 `snap.json` 登记的挂载点下的快照目录）。

## 页面

页面在 `web/pve/`（没有构建步骤），由网页容器里的 `vault_web` 提供。实际样子见 [`docs/pve-page/`](pve-page/README.md) 里的截图。

- **左侧**：按电脑分组的保险库目录，每个目录带状态（正常、失败、超时、空、等待第一轮同步）；每台电脑下面有「加入保险库」和「本机快照」。
- **右侧**：选中目录后，上面一行是「立即备份」「排除规则」「移出保险库」，下面选时间点（前后箭头或下拉），再下面是文件列表和预览。
- **预览**：文本和代码带行号，图片直接显示；其他文件给出「下载」和「找回命令」。预览下面列出这个文件在各个时间点的版本，标出哪些时间点内容有改动，点一下就切到那个时间点。
- **全局配置**（右上角齿轮）：备份间隔、保留时间、两个同步开关、新加电脑的配额，以及改登录密码，见上面「全局配置」一节。
- **操作**：「找回命令」（文件或整个文件夹）、「下载」单个文件、「加入保险库」（输入路径；浏览器给得出路径时也可以拖入）、「排除规则」、「立即备份」、「移出保险库」。
- **添加电脑**：单个弹窗里的分步清单，见上面「添加电脑」一节。
- **第一次打开**：还没有登录密码时，登录框的位置是「设置密码」。
- **空和错误**：没有电脑、保险库为空、等待第一轮同步、所选时间点里没有这个文件夹、文件无法预览、密码不对、登录过期、接口拒绝，各有自己的提示。保险库为空时不显示「正常」。
- **手机**：目录列表和目录内容各占一屏，文件列表和预览也各占一屏，按钮只留图标。

这台电脑的目录改由 PVE 管理之后，本机页面（127.0.0.1:4330）的保险库目录变成只读，并给出打开 PVE 页面的链接；本机快照的浏览和找回照旧。

### 页面的测试

`tests/test_pve_page.py` 不需要浏览器：node 在一个极小的页面环境（`tests/pve_page_dom.js`）里运行真实的 `web/pve/app.js`，对着真实的页面服务完成浏览、预览、版本、找回命令、目录操作、登录登出、第一次打开时设置密码、全局配置和改密码，以及整条「添加电脑」流程。同一个文件里还检查页面脚本只调用服务登记过的接口、不调用任何删除类的地址、保留时间只出现在全局配置这一个请求里、不用 `innerHTML`。`tests/pve_page_logic.js` 检查页面里的纯函数。

这些测试证明的是页面的行为和文字，不是它在浏览器里的版式。

## 传输

页面默认是局域网里的明文 HTTP（端口 8080）。这意味着同一网段上能截改流量的设备可以看到登录密码和浏览的文件内容，也可以在「添加电脑」那条命令下载时做手脚；命令里的校验值能发现下载被改，但命令本身是从页面上复制的。如果你的局域网里有不受信任的设备，请在网页容器前面放一个带证书的反向代理，并把 `/etc/vault-web.env` 里的 `VAULT_WEB_PUBLIC_URL` 改成 `https://…` 的地址。

## 没有验证过的部分

- 真实 PVE 上的 `pct create`、`pct set -mp0 …,ro=1`、套接字文件穿过只读挂载后能否从非特权容器连上。
- 小接口以非 root 账号加 `CAP_DAC_READ_SEARCH` 读取 `snapdir=hidden` 数据集下的 `.zfs/snapshot`，以及快照的自动挂载（有加固和没有加固两种情况）。
- systemd 单元里的各项限制在你的 PVE 版本上是否都被接受。
- 电脑上真实的 `sshd`、`rrsync`、`useradd`、systemd 定时器。
- 「添加电脑」的整条链路只在测试里用假的 `pct` 和 `zfs` 跑通过。
- 页面在真实浏览器里的版式和绘制。页面测试用 node 运行页面脚本，截图由打印引擎画出，都不是浏览器。

`verify.sh` 覆盖了其中能在宿主机上直接检查的部分。任何一项不对，它会指出是哪一项。
