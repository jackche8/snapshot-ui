# 交付说明：A 修复已知问题、B 全部部署在 PVE、C 页面改版

五次提交都在 `main` 上，每次的提交说明里有当时的测试结果。

> 这是当时的交付记录。之后电脑上的本机快照、本机页面（4330）和备份保护钩子都已删除（决策 #46），现行做法见 [`pve-deploy.md`](pve-deploy.md)。

| 部分 | 提交 | 全量测试（非 root 运行 `python3 -m pytest tests/ -q`） |
|---|---|---|
| 改动之前 | `eabc516` | 295 通过，4 失败，6 跳过 |
| A1 | `437abba` | 302 通过，4 失败，6 跳过 |
| A2 到 A4 | `d176c40` | 316 通过，4 失败，6 跳过 |
| 页面模板 | `c746908` | 只加了 `docs/templates/` |
| B | `8702ad5` | 398 通过，4 失败，44 跳过 |
| C | `9976553` | 405 通过，4 失败，44 跳过 |

一直失败的 4 条和这次改动无关，在改动之前的 `eabc516` 上同样失败，原因是测试环境的限制：
`test_autosnap.py::test_hold_failure_and_non_zfs_submount_recorded_as_errors`、
`test_snapshot_ui_launcher.py` 的两条、`test_vault_snap.py::test_r9_item2_nested_setsid_writer_killed_via_proc_and_uid_range_checks`。
请在你的机器上再跑一遍，以你那边的结果为准。跳过的 44 条里，39 条是本机页面的 Playwright 测试（测试环境没有浏览器），5 条要求仓库在 `/data` 下。

## A. 修复已知问题

**A1（`437abba`）** 跨日快照补写后丢失「日期不确定」。

- 改动：`system/code-vault-snap`、`system/code_vault_common.py`、`system/README.md`。
- 新测试：`tests/test_vault_day_uncertain.py`（7 条，含三条复现）；`tests/test_vault_monotonic_age.py` 的 350 轮随机测试加入了「stamp_pending 后重启」和 boot_id 偶发不可读。
- 修复前失败的证据：三条复现在修复前都失败，报「第 0 天唯一实际创建的快照被删，而且报告 backed_up」；随机测试在修复前失败于「实际创建于第 8 天的快照被记成第 7 天，没有日期不确定标记」。

**A2 到 A4（`d176c40`）**

- 改动：`system/code_vault_common.py`、`code-vault-snap`、`code-vault-sync`、`zfs-autosnap-admin`、`zfs-vault-agent`、`system/README.md`、`snapshot_ui/{vault,server,admin}.py`、`web/app.{js,css}`。
- 新测试：`tests/test_vault_known_issues.py`（14 条）。
- 修复前失败的证据：同一个文件在修复前 12 条失败、2 条通过（例如「vault.dirs must be a list of 1..50 paths」、空保险库显示「正常」、失败报告丢失后仍是 backed_up、「36524 天」）。
- A4 里「契约校验写了两份」已经由之前合并的 PR #1 统一，这次加了一条测试确认 `zfs-vault-agent` 里没有自己的校验。

## B. 全部部署在 PVE（`8702ad5`）

部署步骤、本机命令示例、迁移、回退、安全红线和各自的测试，都在 [`pve-deploy.md`](pve-deploy.md)。

- 新程序：`vault_web/`（页面服务）、`system/code-vault-gate`（宿主机只读小接口）、`system/code-vault-intake`（宿主机处理页面排队的请求）、`system/code-vault-restore`（电脑上的找回命令）、`deploy/pc/{join,uninstall}.py`、`deploy/pve/`（`install.sh`、`verify.sh`、`rollback.sh` 和各个单元）、`web/pve/`。
- 改动：`system/{code-vault-snap,code-vault-sync,code_vault_common.py,README.md}`、`snapshot_ui/{admin,contract,server,settings,state,vault}.py`。
- 新测试 82 条：`tests/test_vault_gate.py`、`test_vault_intake.py`、`test_vault_restore_helper.py`、`test_vault_web.py`、`test_vault_managed_ui.py`、`test_pve_deploy.py`。
- 安全红线的测试：见 `pve-deploy.md`「安全红线，以及各自靠什么保证」表格的最后一列。

## C. 页面改版（`9976553`）

- 改动：`web/pve/app.{js,css}`、`web/app.js`（本机页面：目录改由 PVE 管理后变成只读并给出链接）、`system/code_vault_common.py`（排除规则被拒绝时的中文说明）。
- 新测试 7 条：`tests/test_pve_page.py`（6 条，含整条「添加电脑」流程）、`tests/test_vault_managed_ui.py` 里 1 条；另有 `tests/pve_page_logic.js`。
  - 这是 `9976553` 当时的状态。v2 起页面测试改在无头 Chromium（Playwright）里运行，分成 `tests/test_pve_page.py`、`tests/test_pve_page_save.py`、`tests/test_pve_page_async.py` 三个文件，见 [`pve-deploy.md`](pve-deploy.md)「页面的测试」。
- 截图：[`pve-page/`](pve-page/README.md)。

## 我自己做的决定，以及理由

你说由我全权决定，所以下面这些没有停下来问。哪一条不合适，告诉我改。

**A**

1. 「日期不确定」标记在三个地方设置（创建时、创建后立即写时间之前、以后补写时）。旧记录没有这个字段，按「没有标记」处理：无法事后判断旧快照当时是否跨日，全部标上会让旧快照永远不参与单日筛选。
2. 空保险库用新状态 `empty`，仍在契约第 3 版内。代价：宿主机、同步容器和电脑上的 `code_vault_common.py` 必须一起升级，旧 agent 不认识新状态。空的一轮不拍照也不清理；空的时候拒绝「立即备份」。
3. A3 先补写高水位再重发；补写再次失败时报告继续保留为待发。
4. 找回截止时间不再显示精确期限；超过一年的时长写成「一年以上」。

**页面模板**

5. 三套模板里选了模板一「三栏工作台」：和你要的结构一致（左侧目录带状态，右侧文件），所有目录的状态始终可见，选时间点、看文件、预览在同一屏。对比见 `templates/README.md`。

**B**

6. 网页容器不挂保险库，只读挂载一个套接字目录，经宿主机上的只读小接口读快照。理由：非特权容器里能不能看到 `.zfs/snapshot` 随 PVE 和 ZFS 版本不同，这里无法验证；直接挂载时，容器配置漏写一次只读就变成可写。小接口在宿主机上读，程序里没有写文件的路径，用独立账号，只有「读文件」一项特权，没有网络。详见 `pve-deploy.md`「为什么用小接口」。
7. 页面能排队的请求只有三种：改目录和排除规则、立即备份、登记电脑。保留期在页面上改不了；两次备份的最小间隔由宿主机决定。
8. 页面不能移除电脑，也不能改配额。
9. 一台电脑的目录第一次在页面上改过之后，就由 PVE 管理；在那之前沿用电脑自己的列表。电脑上有一个标记，本机页面据此不再改保险库目录。
10. 加入码绑定第一台报到的电脑；安装脚本和程序包用校验值钉住；先在页面上确认主机指纹，宿主机才开始登记。
11. 加入命令不替你装系统软件包（`rsync`、`openssh-server` 缺了会提示怎么装），因为在你的电脑上装软件应该由你决定。
12. 找回用一次性的、15 分钟有效的命令，电脑上的小程序从页面取打包好的文件，放到 `/data/restore/` 下，不覆盖，同名加序号。没有在 PVE 上开 root 的 `rrsync -ro` 找回入口：rrsync 不限制客户端的参数，客户端带 `-L` 时，快照里一个指向宿主机文件的符号链接会被 root 读出来。
13. 本机快照留在电脑自己的页面（127.0.0.1:4330）上看，PVE 页面只说明去哪里看。理由：这样 PVE 没有任何进入电脑的通道。取舍见 `pve-deploy.md`「本机快照的浏览与找回」。
14. 在页面上加目录是输入路径（浏览器不会把拖入文件夹的真实路径给网页；给得出时才用拖入）。
15. 页面是局域网明文 HTTP，端口 8080，登录密码在安装时生成。局域网里有不受信任的设备时，请在前面加带证书的反向代理，见 `pve-deploy.md`「传输」。
16. 安装脚本不建 ZFS 池（建池不可撤销），每台电脑默认配额 50G。
17. 迁移现有电脑：在页面上用同样的电脑名和根目录走一遍「添加电脑」，宿主机按同一台电脑处理，不新建数据集、不换密钥。（v2 已改：升级时由安装脚本迁移，电脑上不用运行任何命令。）
18. 回退分两级：只退网页；或连程序一起退回迁移前的版本。

**C**

19. 页面测试不用浏览器：node 在一个极小的页面环境里运行真实的页面脚本，对着真实的页面服务操作。截图由打印排版引擎画出。原因是当前环境没有浏览器。（v2 已改：页面测试在无头 Chromium 里运行，截图也由它拍下。）

## 没有验证过的部分

- **真实 PVE**：`pct create`、只读挂载套接字目录后非特权容器能否连上、小接口用非 root 账号读 `.zfs/snapshot`（快照自动挂载）、systemd 单元里的各项限制。`deploy/pve/verify.sh` 会逐项检查并指出哪一项不对。
- **真实 ZFS 和真实电脑**：`sshd`、`rrsync`、`useradd`、systemd 定时器。整条「添加电脑」链路只在测试里用假的 `pct` 和 `zfs` 跑通过。
- **真实浏览器**：PVE 页面没有在浏览器里打开过；本机页面这次的改动没有被 Playwright 测试覆盖（它们在这里被跳过）。
- 局域网明文 HTTP 的风险没有处理，只写了说明。

## 在本地测试

1. 电脑上：`git pull`，然后非 root 运行 `python3 -m pytest tests/ -q`。装了 node 时页面测试会运行；装了 Playwright 的浏览器时本机页面的 39 条也会运行。
2. PVE 上：按 `pve-deploy.md`「部署」里「已经有保险库」的两条命令执行（先选一个空闲的容器编号和地址），再看 `verify.sh` 的结果。
3. 打开页面登录，应当看到现有电脑和它已有的全部时间点。然后按「迁移现有部署」的第 3 到第 5 步做。
4. 有问题时按「回退」一节退回。两种回退都不删除数据集、快照和锁。
