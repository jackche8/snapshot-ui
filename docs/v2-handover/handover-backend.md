# 后端交接：子任务 5（PVE 部署：install / verify / rollback）

给接手的云端 AI。工作树 `/data/projects/snapshot-ui/.pp/wt/v2-next`（分支 v2-next）。`/data/projects/snapshot-ui` 本身是生产（f3d0b72，本机 4330 从那里运行），不要改它，也不要在里面跑测试；`.pp/wt/v2` 留给审查员只读。

## 1. 做到哪了

| 步骤 | 状态 | 提交 |
|---|---|---|
| ① vb-<n> 浏览账号（只经 intake 的 CT_HELPER `browse-user` 建） | 完成 | 81f2c1a 及之前 |
| ② intake migrate + install.sh（--check、--allow-unmigrated、迁移分支、先 common 后程序、原子写、持锁） | 完成 | 81f2c1a、c0bba93 |
| ③ verify.sh（程序、基线、live、vb 权限和跨账号、rsync 版本、未迁移的电脑） | 完成 | c0bba93 |
| ④ rollback.sh + 定时器 trap 规则 | 完成，等主管提交 | 本轮 |
| ⑥ 文档 | 完成（云端，`cb0fc1b` 之后） | 见 `after-cb0fc1b.md` |
| ⑦ 门禁收尾 | 云端跑了不需要浏览器的部分；完整门禁（浏览器、真实 ZFS）由本地跑 | 见 `after-cb0fc1b.md` |

本轮（④）改的文件：`deploy/pve/lib.sh`（新）、`deploy/pve/install.sh`、`deploy/pve/verify.sh`、`deploy/pve/rollback.sh`、`system/code-vault-intake`、`tests/test_pve_deploy.py`、`tests/test_pve_rollback.py`（新）。

## 2. 还剩什么

### ⑥ 文档
- `docs/pve-deploy.md:273` 和 `docs/delivery.md:46`：还写着单个 `tests/test_pve_page.py`、「不需要浏览器」。页面测试已经拆成两个文件，现在用无头 Chromium（这部分归前端，文件名跟前端核对）。
- `docs/pve-deploy.md` 的安装、检查、回退几节（约 85–245 行），要和实现一致：
  - `--check`（只读，会停就退出码 3）和 `--allow-unmigrated` 的用法；
  - 迁移分支和顺序、原子写入、持锁；
  - 定时器规则（见 §3）；
  - verify.sh 的 §7、§8、§9；
  - rollback.sh 的步骤（见 §3）。
- `docs/pve-deploy.md:217` 说 verify.sh 会核对安装前记下的时间点：这一点 verify.sh §7 确实在做，不用改。
- `deploy/pve/install.sh` 约 435 行，升级时的结尾提示「下一步：打开页面，点「添加电脑」，电脑名和根目录填现有的…」：
  - 主管意见：设计上电脑端零改动，迁移已经建好加入记录（`web/sources/<n>.json`）和浏览账号，这句要删掉或改写，例如改成「打开页面核对每台电脑的勾选（迁移已生成修订 1）」。
  - 全新部署那一句保留。
  - 现在没有测试断言这句。改了之后在 `tests/test_pve_deploy.py` 的升级安装测试里补一条断言。
- `install.sh` 开头 1–12 行的说明，按现在的步骤核对一遍。

### ⑦ 门禁
- 跑完整门禁：`ls tests/test_*.py`，共 36 个文件。
- 确认没有留下 `system/__pycache__`。
- 可选：`tests/zfs_it.sh` 的 [19/19] 改成调用 rollback.sh 的卸载逻辑。现在 [18b] 自己卸载自动挂载。zfs_it 需要 root，由主管运行。

### 等主管裁决的两点（④ 有意没做）

> 用户已定（2026-12-14）：第 1 点不做；第 2 点改成恢复回退前的状态（原来停着就保持停着），`rollback.sh` 和测试已改。
1. 设计 §9 回退里的「核对时间点只增不减」和「启用定时器并跑一轮」，rollback.sh 没有做。原因：
   - f3d0b72 的 code-vault-snap 每一轮都会按保留规则释放、删除到期的快照（`git show f3d0b72:system/code-vault-snap` 约 1979–1998 行），所以跨一轮严格要求「只增不减」会误报；
   - 回退后马上手动跑的一轮，如果离上一轮不到 `min_interval_minutes`（10 分钟），会被限流跳过，等于什么都没验证；
   - 回退脚本本身不会删快照（红线测试守着）；真实的回退演练在 zfs_it [19/19]。
   - 如果要做，可以照 verify.sh §7 的写法：先记下清单，之后对比，保留期到期的只提示。
2. rollback.sh 成功结束时一律启用定时器（原来就是这样）。主管的裁决只管 trap，回退前定时器本来关着的情况要不要保持关着，请主管定。

## 3. 已定口径（主管裁决，都有测试守着）

- **安装顺序**：
  - 第 0 步只读：检查、迁移预检、rsync 版本。停在这里什么都没改。
  - 然后：停定时器 → 备份 → 迁移（`intake migrate`，在任何程序之前）→ 拿锁 → 宿主机 common → 容器 common → 容器 sync → 宿主机 snap → gate、intake、live → 放锁 → 单元、网页容器 → 启用定时器。
  - 停在任何一个程序上，状态都是 P1、P2 或 P3。`tests/test_install_order_rounds.py` 逐轮证明它们和 f3d0b72 备份结果相同。反过来，只换一边（B、H 两种）每一轮都会失败。
- **原子写入**：`lib.sh` 的 `put` / `ct_put`。先写同目录的 `.<名>.install-new`，再 `mv -fT`（容器里用 `pct exec mv -fT`）。
- **锁**：`${host_state_dir}/.code-vault-snap.lock`，f3d0b72 和 v2 共用，intake 加电脑、迁移时也拿。换程序全程 `flock -w 1800` 持有。
- **回退顺序**：反过来，宿主机 snap → 容器 sync → 容器 common → 宿主机 common，依次经过 P3、P2、P1。
- **迁移分支**，按宿主机 code-vault-snap 的 sha256 判断：
  - 等于 f3d0b72 基线：首次升级。
    - 没有文档：按电脑配置新建修订 1。
    - 有文档：先备份到 `$BACKUP/web-config/`，再替换。
  - 等于仓库里这一份，或者在 `web.json` 的 `v2_snap_sha256` 里：重复运行。
    - v2 勾选：不动。
    - 加入时写的空起点：不动。
    - A 版文档、读不了、认不出：不动，记为表示不了。
  - 两样都不是：停下，说明原因，不猜分支。
  - 有电脑表示不了：安装停下。加 `--allow-unmigrated` 才继续，这些电脑保持修订 0，列进汇总、`web.json` 的 `unmigrated` 和 verify.sh。
- **Q1–Q4**：
  - Q1：修订 1 由 `intake migrate` 生成。
  - Q2：rsync 低于 3.1.0 就停；不是 3.5.2 只提示，以试列的结果为准。
  - Q3：保留 `--programs`。rollback.sh 在改任何东西之前，按 `deploy/pve/baseline-f3d0b72.sha256` 核对 first_backup 里的 4 个程序（`lib.sh` 的 `not_f3d0b72`），对不上就停下；verify.sh §8 打印这项核对。
  - Q4：vb-<n> 只由 intake 建。
- **定时器 trap 规则**（`lib.sh` 的 `timer_pause` / `timer_restore`，install.sh 和 rollback.sh 都用）：
  - 停定时器之前先记下它是否「已启用并且在运行」。
  - 没做完就退出时：原来是这样，就 `enable --now`，打印「[恢复] 定时备份照原来的样子重新启用」；否则保持关闭，stderr 打印「新程序没有装完，定时器未启用，修好后重跑 install.sh」（rollback.sh 打印「回退没有做完，定时器未启用，修好后重跑 rollback.sh[ --programs]」）。
  - 做完了：install.sh 启用定时器，然后换掉 trap；rollback.sh 恢复成回退前的样子（原来是「已启用并且在运行」才重新启用，否则保持关闭并说明），然后换掉 trap。
- **vb 权限**：
  - `/var/lib/code-vault-browse`：root:root 0755；
  - `<n>/`：root:vb-<n> 0750；
  - `id_pull`：vb-<n>:vb-<n> 0600；
  - `known_hosts`：root:root 0644。
  - verify.sh 还核对：其他 vb-<m> 和所有 vs-* 账号读不到 `id_pull`（`runuser … test -r`），也不在 vb-<n> 组里。
- **rollback.sh 的步骤**：
  1. 检查：参数、root；`--programs` 时还检查全新部署、first_backup 和基线。
  2. 打印每台电脑的「[对照]」差异：`code-vault-intake rollback-report`，只读。电脑自己配置里没有目录的，单独提示。
  3. 停定时器（加 trap）。
  4. 停用 intake.path、gate、live.socket，停 intake.service、live.service，关网页容器。
  5. 把页面文档挪到 `rollback/<时间>/`。
  6. `--programs` 时：
     - 卸载快照的自动挂载：只卸 zfs 类型、来源 `<数据集>@<名>`、挂载点 `<snap.json 的 mountpoint>/.zfs/snapshot/<名>` 这一种，用 `umount -- 路径`；卸完再查一遍，还有就停下，不换程序；
     - 备份 v2 程序；
     - 持锁，按反序原子地换回程序；
     - 删除容器里的 `/var/lib/code-vault-browse/<n>/id_pull`。
  7. 定时器恢复成回退前的样子（见上面的定时器规则）。
- **红线**：没有任何接口删快照、解 hold、缩短保留期、改宿主机下限；网页容器不放拉取密钥；电脑上不存能写保险库的凭据；保留算法和报告契约 v3 不变。红线测试 `test_no_deploy_script_contains_a_destructive_command` 扫描 lib/install/verify/rollback 四个脚本，也禁止 umount 带任何选项。
- **测试约束**：
  - 脚本只在替身下运行：pct、zfs、systemctl、findmnt、umount 都是假的，见 `tests/test_pve_deploy.py` 开头。
  - 地址只用 192.0.2.x。
  - 不碰 /usr/local、/etc、/var/lib、/root；需要 root 的 `tests/zfs_it.sh` 交主管跑。

## 4. 没有验证过的

- 真实 PVE 上：
  - `pct push` + `pct exec mv -fT` 是否原子；
  - 真实锁路径上的 flock；
  - 非特权容器里的 `runuser`、`id -Gn` 和 uid 映射；
  - live 的 systemd socket，以及加固后的 gate 能不能连上 `/run/code-vault-live/live.sock`。
- 自动挂载经挂载传播出现在 CT120 里时，宿主机卸载后容器里是否也消失（rollback.sh 只在宿主机上卸）。没消失的话，f3d0b72 那一轮会以 nested mountpoint 安全失败，不删快照，ZFS 到期卸载后下一轮自愈。
- `findmnt -r` 会转义挂载点里的特殊字符；snap.json 的 mountpoint 如果含空格，会匹配不上。现在的 mountpoint 都是 `/vault/sources/<名>` 这种。
- rsync 3.2.7（Debian 12 模板）的输出格式。只在 3.5.2 上验证过。
- zfs_it 的 [18b]（f3d0b72 snap + v2 common + v2 容器，真实 ZFS）由主管在跑，结果以主管回报为准。
- f3d0b72 能否容忍 v2 新增的状态键：要靠 zfs_it [19/19] 的回退演练。

## 5. 证据和工具

- 本轮：
  - `.pp/gate/st5-4/reverse.txt`：17 项反向验证全部被抓到，副本 md5 已核对复原；
  - `.pp/gate/st5-4/before-timer.txt`：用 HEAD 的脚本跑新的定时器测试，失败；
  - `.pp/gate/st5-4/sample-rollback.txt`：一次回退的完整输出（假根目录）；
  - `.pp/gate/st5-4-clean-gate/`：干净副本（HEAD c0bba93 加上本轮 7 个文件，不含前端未提交的改动）的完整门禁，36 个文件，共 1164 passed。
    - 34 个文件直接通过。
    - test_pve_page 和 test_snapshot_ui_e2e 各有 1 条浏览器排版测试失败：一个元素宽度量出来是 0，一个页面横向溢出。当时负载约 25，两条单独重跑都通过（`.pp/gate/st5-4/clean-rerun-browser.txt`），属于负载下的不稳定，和本轮改动无关。
  - `.pp/gate/st5-4-gate/`：在共享工作树里跑的完整门禁。34 个文件通过；test_pve_page 和 test_pve_page_save 失败，原因是前端未提交的 `web/pve/app.js` 报 JS 错误「Cannot read properties of undefined (reading 'root')」。
- 之前：
  - `.pp/gate/st5-2b/reverse.txt`（16/16）；
  - `.pp/gate/st5-3/reverse.txt`（11/11）；
  - `.pp/gate/st5-23-gate/`；
  - `.pp/gate/u5/`。
- 反向验证的用例：`.pp/tmp/st5-4-cases.json`（由 `.pp/tmp/st5-4/make_cases.py` 生成）、`st5-2b-cases.json`、`st5-3-cases.json`。
- 反向验证只在副本里做：
  ```
  rsync -a --delete --exclude .pp --exclude .git ./ .pp/tmp/revtree/
  (cd .pp/tmp/revtree && find . -type f -not -path "./.pp/*" -print0 | sort -z | xargs -0 md5sum > ../revtree.md5)
  mkdir -p .pp/tmp/revtree/.pp/tmp/pt
  cd .pp/tmp/revtree && python3 ../reverse.py <绝对路径输出> ../<cases>.json
  md5sum --quiet -c ../revtree.md5
  ```
- 并行跑测试：`bash .pp/tmp/par_pytest.sh <标签> <文件…>`。Python 是 `/data/projects/agent-hub/.venv-dev/bin/python`，加 `PYTHONDONTWRITEBYTECODE=1`，`--basetemp` 指到 `.pp/tmp/pt/`。
- 快检（60 秒内）：`bash .pp/tmp/par_pytest.sh q tests/test_pve_deploy.py tests/test_pve_rollback.py tests/test_vault_intake.py`，约 52 秒。
- 设计：`/data/projects/snapshot-ui/.pp/tmp/v2-design/backend-design.md`，§7.5 vb、§8 verify、§9 迁移与回退。
- 过程记录：ppwiki `tasks/current/PVE总页面：浏览电脑文件并勾选自动备份/记录`。

## 6. 文件地图

- `deploy/pve/lib.sh`：三个脚本共用。say/die/jget/same/sha、`sources`（用 common 核对电脑名）、`not_f3d0b72`、`put`/`ct_put`、`snap_lock`、`timer_pause`/`timer_restore`。
- `deploy/pve/install.sh`、`verify.sh`、`rollback.sh`、`baseline-f3d0b72.sha256`。
- `system/code-vault-intake`：
  - `migrate`（`migration_plan` / `apply_migration`）；
  - `verify`（`browse_report` / `unmigrated_report`）；
  - `rollback-report`（`rollback_report` / `_selection_diff`）；
  - `CT_HELPER`：容器里的固定动作，第一个参数是测试用的路径前缀，生产固定传空。
- 测试：
  - `tests/test_pve_deploy.py`：安装和 verify；
  - `tests/test_pve_rollback.py`：回退和定时器；
  - `tests/test_install_order_rounds.py`：P0–P3 逐轮比较；
  - `tests/test_vault_intake.py`、`tests/test_vault_ct_helper.py`；
  - `tests/test_rejoin_then_round.py`：用 f3d0b72 版 agent 跑真实的一轮；
  - `tests/zfs_it.sh`：root，主管跑。
