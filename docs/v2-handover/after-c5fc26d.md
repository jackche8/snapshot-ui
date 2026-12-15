# `c5fc26d` 之后：第二版页面第一期

2026-12-15。用户把第二版分成两期，先上线第一期（ppwiki #37）：模板 D 的新界面加上文件夹的更改记录。这一期由本地 Agent Hub 实施（本任务的一次例外；长期仍按 ppwiki #11），主管提交。

## 1. 用户看到的变化

- 页面换成模板 D：顶栏是电脑、「浏览」「备份范围」两个页签和「立即备份」，下面一行是状态。
- 浏览从备份项开始，逐层进入文件夹。右栏是这个文件夹（含子文件夹）每一轮改了哪些文件：新增、修改、删除、改名。已有的时间点都能看。可以「看这时的样子」，也可以对某个文件或整个文件夹点「恢复」。
- 恢复只有「另存一份」：放到电脑上的 `/data/restore/<时间点>/<原路径>`，不覆盖现有文件。页面给一条一次性命令，在电脑上运行。
- 「备份范围」和「添加电脑」的流程不变，只换了样式。
- 截图见 `docs/pve-page/`。

## 2. 改动

| 提交 | 内容 |
| --- | --- |
| `335b0f4` | 后端：宿主机 `code-vault-live` 新增 `diff`，对相邻两个时间点运行 `zfs diff -H -F`，换算回电脑上的路径，结果放进有上限的内存缓存。小接口转发 `GET /v1/history`，页面服务提供 `GET /api/history`。算不出来的一轮标 `unknown`，不当作没有改动。小接口的加固不变，网页容器没有新权限，没有新的状态文件，不动保留规则和报告 |
| `55c104f` | 页面：按模板 D 重写 `web/pve/`。拆成 `app.js`、`logic.js`、`api.js`、`dom.js`、`ui-*.js` 几个 ES 模块，不用 `innerHTML`。旧的单文件页面删除，页面测试改为针对新页面 |
| `477827b` | 后端：一次更改记录请求里的 `zfs list` 和每一轮 `zfs diff` 共用 `LIVE_HOST_SECONDS` 内的一个时限。时间不够的那一轮留给下一页，不标 `unknown` |
| `fdcae31` | 页面：终审的 B1–B4。恢复弹窗里的位置和 `code-vault-restore` 实际写入的一致；看过去某一轮时切换轮次会重新读取；电脑重新上线后可以再勾选；补回页面测试（23 → 36 个） |
| `5a5ccbf` | 页面：复审的 B5。读取更改记录时切到别的文件夹再切回来，不再一直停在「正在读取」 |

## 3. 测了什么

- 完整 pytest：37 个文件按文件并行，全部通过。`fdcae31` 时是 1184 passed、162 秒。
- `node tests/pve_page_logic.js web/pve/logic.js tests/fixtures/pve_api`：ok。
- `sudo bash tests/zfs_it.sh`：19/19 通过。新增的 `[18a/19]` 在真实 ZFS 上核对：新增、修改、删除、中文路径和转义、敏感文件、单轮 50 条截断、翻页、越界路径。
- 审查：Gemini 审查员（AGY `gemini-4-neon-xhigh`）做了终审和定向复审，报告在本地 `.pp/tmp/v2d/review-p1.md`（不入库）。

## 4. 在 PVE 上升级（root；2026-12-15 已升级）

只换宿主机的 `code-vault-gate`、`code-vault-live` 和网页容器里的页面服务、页面。备份程序、同步容器、电脑上都不用动。电脑上的 `code-vault-restore` 已由「添加电脑」装好。

PVE 上没有 git：下载这个提交的源码包，核对校验值（和 git 里的版本逐个文件一致），在解开的目录里运行。

```bash
mkdir -p /root/snapshot-ui-v2 && cd /root/snapshot-ui-v2 \
 && curl -fsSL -o d0c8e6b.tar.gz https://github.com/jackche8/snapshot-ui/archive/d0c8e6b2103b169e3633a063677a5f51b5dca8f4.tar.gz \
 && echo 'd09ea8299d5a575bee554caa1da47fe2d8b2433f28daba605cee9532227d0555  d0c8e6b.tar.gz' | sha256sum -c - \
 && tar -xzf d0c8e6b.tar.gz && cd snapshot-ui-d0c8e6b2103b169e3633a063677a5f51b5dca8f4 \
 && bash deploy/pve/install.sh --check \
 && bash deploy/pve/install.sh \
 && bash deploy/pve/verify.sh
```

`--check` 只读。网页容器编号等参数从第一次安装记下的 `/etc/code-vault/web.json` 取，不用再给。升级后打开页面，核对以下几项：

- 浏览能进入备份项；
- 右栏能看到更改记录；
- 恢复弹窗给出命令；
- 「备份范围」的勾选和升级前一样。

## 5. 回退

在上次安装 `c5fc26d` 时解开的目录里重新运行：

```bash
cd /root/snapshot-ui-v2/snapshot-ui-c5fc26dd10165e8062b00dcf1aa41e3fe1bd35b9 && bash deploy/pve/install.sh && bash deploy/pve/verify.sh
```

`install.sh` 把宿主机的小接口、实时浏览程序和网页容器里的 `/opt/snapshot-ui` 整体换回 `c5fc26d`。已有的时间点和页面上保存的勾选都不受影响。

## 6. 还剩什么（第二期）

- 恢复回原处，以及恢复后的撤回；
- 多个目录、添加和移除备份项（移除入口的 A/B 样式用户还没选）；
- 设置页、首次设置密码；
- 内容对比；
- `contract-v1` 里的新接口。

方案保留在本地的 `.pp/tmp/v2d/`。

审查提出、本期没做的建议：

- 历史预览的 `binary`/`truncated`/报错状态，以及另外几处 P1 测试；
- `install.sh` 用 `chmod -R a+rX`，防止 umask 0077 时网页容器读不到页面文件；
- `verify.sh` 和 `gate-probe.py` 增加对 `/api/history`、`/v1/history` 的探针。
