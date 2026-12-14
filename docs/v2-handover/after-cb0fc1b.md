# `cb0fc1b` 之后云端做了什么

写于 2026-12-14。`README.md` 记的是 `cb0fc1b` 交接时的状态；这份文件记之后的事：复审结论、用户定的 5 件事、改了什么、测了什么、还剩什么。两份不一致的地方以这份为准。第 1–5 节写的是 `2618e51` 推上去时的状态；本地第一次测试之后的事在第 6 节，第二次测试之后的事在第 7 节。

分工（用户定）：云端负责方案、编码、审查；本地会话负责测试、反馈、ppwiki 记录。不再请其他审查员。

## 1. 复审 `cb0fc1b`

通过，没有阻断问题。

- 方法：用一个假的 DOM、假的接口和假的时钟，在 Node 里运行真实的 `web/pve/app.js`，按场景核对页面发了什么请求、显示了什么。这套脚本不在仓库里。
- 在 `b8ee166` 上，上一次审查报告的几组场景都出错；在 `cb0fc1b` 上全部正确。V1–V3、N13–N16 确实修复了。
- 复审时新发现一项：等待确认的提交只记一份。一台电脑的保存在等 PVE 确认时，另一台电脑又出现一次等待，回到第一台就不再显示「等待确认」。已经修复（见 3.2）。
- `README.md` 第 3 节第 2 项列的页面问题，前三项都用脚本复现了，也都修复了（见 3.2）。

## 2. 用户定的 5 件事（2026-12-14）

| # | 问题 | 决定 |
|---|---|---|
| 1 | 保存交给 PVE 后被拒绝，页面分不出「拒绝」和「还没处理」 | 现在做：202 的回答带这次提交的编号，另有一个接口凭编号问结果 |
| 2 | 回退成功后定时备份怎么办 | 恢复成回退前的状态：原来启用就启用，原来没启用就保持不启用 |
| 3 | 回退后要不要核对「时间点只增不减」并跑一轮 | 不做。`rollback.sh` 里没有任何 `zfs` 命令；`f3d0b72` 的备份程序每轮按保留规则删除到期的时间点，跑一轮再核对会误报 |
| 4 | 怎么交付 | 云端直接推到 `v2`，不开 PR；本地只拉取、测试、反馈，不提交代码 |
| 5 | 三条旧记录 | 「保险库第 17 轮」现在归档；「本机接入向导」「找回时生成自动恢复命令」两条澄清，等部署实测通过后再关 |

## 3. 改动

### 3.1 后端：保存的结果可以问

- `POST /api/selection` 正式保存，交给宿主机后没在期限内等到结果：回答 202 `accepted_pending`，**带 `request_id`**。
- 试算没等到结果：不再回答 202，回答 502 `host_unavailable`。试算不落盘，没有可以等的结果。
- 新接口 `GET /api/selection/result?id=<request_id>`，问到了就回答 200：`{state, saved, refused}`。
  - `pending`：还在队列里。
  - `saved`：`saved` 就是正式保存成功的回答。
  - `refused`：`refused` 是 `{code, message}`，和当场被拒的错误相同。
  - `unknown`：宿主机上没有这次提交的记录。结果文件保留 24 小时。
  - 回答不是 200 只表示这一次没问到，页面继续等。
- 小接口 `/v1/result` 多回一个 `queued`（这次提交还在不在队列里）。小接口的路由没有增加，仍然只有读和三种请求。
- 请求编号的格式 `REQUEST_ID_RE` 放进 `code_vault_common.py`，小接口、接收程序、契约共用一份。
- 契约见 `backend-design.md` 7.1 和 `vault_web/contract.py`；样例 `tests/fixtures/pve_api/selection_result__*.json`、`selection_post__saved_plain_pending.json`。

### 3.2 页面（`web/pve/app.js`）

规则和入口的完整清单在 `page-async-inventory.md`（规则 3、7、10，入口 5、15、23，以及「cb0fc1b 之后」一节）。

- **等待确认的提交按电脑各记一份**（`S.submitted` 是一张表：电脑 → 根目录、基准修订号、提交的勾选、编号）。
- **凭编号问结果**（`settle`）：每次采用总览之后、每次读勾选发现还是原来那一版之后、点「刷新」时各问一次，不管上一次问的有没有答回来（见第 6 节）。
  - 保存成功：提示「已保存」，页面按 PVE 上的勾选显示。
  - 被拒绝：提示「未保存：原因」，草稿留在页面上，可以改了再保存。
  - 没有记录：提示核对勾选后重新保存。
  - 正在读勾选时不问；读勾选期间回来的结果不用，读完再问一次。这样被拒绝的草稿不会被读到的勾选换掉。
- **正式保存没等到回答**（超时或者断网）：不再说「未保存」。页面马上读一次 PVE 上的勾选：已经是新的一版就按它显示；还是原来那一版，就保留改动并说明「不确定 PVE 有没有保存」。
- **列表的标记加上已生效修订号**：一轮备份让新勾选生效后，看得见的列表会重读，「已停止同步」的标注跟着更新。总览里已生效修订号没变时不重读。
- 页面可见的文字只增加了上面几条提示，没有改版式。

### 3.3 部署脚本

- `rollback.sh`：结束时定时备份恢复成回退前的状态。原来没启用的，保持不启用，并说明怎么启用。
- `install.sh`：升级结束的提示改成「打开页面，核对每台电脑的勾选」，并说明已有的电脑上不用运行任何命令。全新部署的提示不变。
- `gate-probe.py`（`install.sh` 和 `verify.sh` 共用）：每个请求一次写出。原来请求头和请求体分两次写；小接口对不支持的方法只看请求头就回答并关闭连接，第二次写有时会遇到已关闭的连接，`verify.sh` 就会误报「连不上小接口」。云端全量测试时出现过一次。

### 3.4 测试

- 页面测试拆成三个文件：`tests/test_pve_page.py`（28 个）、`tests/test_pve_page_save.py`（17 个）、`tests/test_pve_page_async.py`（24 个，展开 34 例）。三个文件可以按文件并行。
- `tests/test_vault_web.py`、`tests/test_vault_gate.py`、`tests/test_pve_api_contract.py`：202 带编号、问结果的四种状态、试算不回答 202。
- `tests/test_vault_web.py`：同一条连接上接着来的请求，回答不多等（见第 6 节）。
- `tests/test_pve_rollback.py`：回退结束后定时备份和回退前一样（启用、没启用，页面层、程序层各一例），并且不启动任何一轮备份。
- `tests/test_pve_deploy.py`：升级提示的文字；探测脚本每个请求只写一次。
- `tests/test_vault_selection.py`：核对样例里的提示时，只取 `/api/selection` 的样例。

### 3.5 文档

- `docs/pve-deploy.md`：结构、装了什么、已有保险库时的安装（先 `--check`、分支表、顺序、定时器规则）、新增「检查部署」一节、迁移、回退、页面、页面的测试、没有验证过的部分，都按现在的脚本重写。
- `docs/delivery.md`、`docs/pve-page/README.md`、`docs/pve-page/render.py`：页面测试的文件名和 v2 的变化。
- 本目录：`README.md`、`handover-backend.md`、`handover-frontend.md`、`backend-design.md`、`page-async-inventory.md` 各自加了指向这份文件的说明。

`backend-design.md` 第 9 节写的回退设计和实现有几处不同，以 `docs/pve-deploy.md`「回退」一节和 `rollback.sh` 为准：参数是 `--programs`（不是 `--to-baseline`），不核对「只增不减」，不跑一轮，定时备份恢复成回退前的状态。

## 4. 云端测了什么

云端没有无头浏览器，也没有真实的 ZFS。

| 项 | 结果 |
|---|---|
| `pytest`，37 个文件，非 root 运行 | 1089 个通过，82 个跳过（都是需要浏览器的），3 个失败（见下，和改动无关） |
| `node --check web/pve/app.js`、`node tests/pve_page_logic.js web/pve/app.js tests/fixtures/pve_api` | 通过 |
| 页面场景脚本（第 1 节的方法，21 个场景） | 全部正确 |
| 三个页面测试文件、`tests/test_snapshot_ui_e2e.py` | **没有运行**（需要 Playwright）。`test_pve_page_async.py` 里的新测试是没有运行过就写下的，第一次运行在本地 |
| `sudo bash tests/zfs_it.sh` | 没有运行 |

云端环境里有 3 个测试失败，在没有改动的 `521920f` 上同样失败，和这次的改动无关：

- `tests/test_autosnap.py::test_hold_failure_and_non_zfs_submount_recorded_as_errors`
- `tests/test_snapshot_ui_launcher.py::test_nautilus_script_passes_selection`
- `tests/test_vault_snap.py::test_r9_item2_nested_setsid_writer_killed_via_proc_and_uid_range_checks`

## 5. 还剩什么

1. **本地跑完整门禁**，把结果反馈给云端：
   - `python -m pytest -q tests/`（包括三个页面测试文件和 `tests/test_snapshot_ui_e2e.py`）；
   - `node tests/pve_page_logic.js web/pve/app.js tests/fixtures/pve_api`；
   - `sudo bash tests/zfs_it.sh`；
   - 三个页面测试文件按文件并行的时间（目标 60 秒）。
   - 页面测试有失败时，把失败的测试名和断言原文发回来。
2. **云端按反馈修改**，直接推到 `v2`。
3. **用户在 PVE 上部署**：`install.sh --check` → `install.sh` → `verify.sh`，步骤见 `docs/pve-deploy.md`。部署后在页面上核对每台电脑的勾选，再按 `backend-design.md` 第 9 节的步骤 2 点一次「立即备份」核对。两条澄清对应的功能（「添加电脑」、找回时生成恢复命令）也在这时实测。
4. **发布**：门禁通过、部署核实之后，把 `v2` 快进合并到 `main`。
5. **ppwiki**（本地会话维护）：记下第 2 节的 5 个决定；「保险库第 17 轮」归档；两条澄清在第 3 步实测通过后关闭。

## 6. 本地第一次测试（`2618e51`）和之后的修改

### 6.1 本地的结果（本地会话的报告）

| 项 | 结果 |
|---|---|
| `python -m pytest -q tests/`，37 个文件，串行 | 1204 个通过，2 个失败，没有跳过，1042 秒 |
| `node tests/pve_page_logic.js web/pve/app.js tests/fixtures/pve_api` | 通过 |
| `sudo bash tests/zfs_it.sh` | 20/20 通过，38 秒 |
| 三个页面测试文件按文件并行 | 78.2 秒（目标 60 秒）：`test_pve_page.py` 61.7 秒，`test_pve_page_save.py` 29.6 秒，`test_pve_page_async.py` 77.9 秒 |

- 云端环境里失败的 3 个测试（第 4 节），本地都通过。
- 失败的都在 `tests/test_pve_page_async.py`，共 4 个，单独跑这个文件时 4 个都失败，完整串行那一次碰巧过了 2 个：
  - `test_what_became_of_a_pending_save_is_found_without_a_click[saved]`、`[refused]`、`[unknown]`：结果变了之后的那次轮询，等不到提示；
  - `test_a_refusal_that_comes_back_while_the_selection_is_read_keeps_the_draft`：结果只问了 2 次，测试要 3 次。

### 6.2 原因

两件事叠在一起。

1. **回答分两次写出去，第二次被拖住约 44 毫秒。** 测试用的假服务和真实的页面服务（`vault_web/server.py`）都是先写头、再写正文，连接是保持的（HTTP/1.1）。没关 Nagle 时，正文要等浏览器确认收到了头才发；浏览器在一条用过的连接上是晚确认的。云端量过：同一条连接上第 2 个请求起，每个回答 43.7–44.1 毫秒；关掉 Nagle 后 0.2–2.0 毫秒。测试里换场景、放行回答的时候，上一个回答其实还没到页面，页面看到的先后就乱了。
2. **页面同一时间只问一次结果。** 上一次问的还没答回来时，下一次该问的（下一次轮询、点「刷新」）直接跳过。回答一慢，跳过的那次正好是会问到结果的那次。把回答的先后打乱后，用第 1 节的场景脚本在旧页面上复现了本地的两种失败。

第 1 条在真实的页面服务上同样存在：页面每个接口的回答，只要连接是用过的，都多等这一段。

延迟是云端量出来的，两种失败是用场景脚本复现的；浏览器里没有验证过，要等本地重跑（6.5）。

### 6.3 改了什么

- `vault_web/server.py`：页面服务的连接关掉 Nagle（`disable_nagle_algorithm = True`）。测试 `tests/test_vault_web.py::test_answers_on_a_kept_connection_do_not_wait_for_the_browsers_acknowledgement`（把这一行改回去，这个测试失败）。电脑端的页面服务每个回答之后就关连接，没有这个问题，没有动。
- `web/pve/app.js`：`settle` 去掉「同一时间只问一次」。每次该问就问；先到的确定结果生效，之后到的回答发现这次提交已经有了结论、或者正在读勾选，就不用。点「刷新」时即使上一次问的还没答回来，也有自己的回答和提示。规则见 `page-async-inventory.md` 规则 10、入口 23。
- `tests/test_pve_page.py`：假服务同样关掉 Nagle；新增 `FakeApi.answered()`（回答已经发出去的请求）。
- `tests/test_pve_page_async.py`：改变「结果」的场景、或者扣住下一个回答之前，先等上一个回答发出去（`answered`），不再只等请求到达（`asked`）。新增 `test_a_question_still_unanswered_does_not_hold_up_the_next_one`。

### 6.4 云端测了什么

| 项 | 结果 |
|---|---|
| `pytest`，37 个文件，非 root 运行 | 1090 个通过，83 个跳过（都是需要浏览器的），3 个失败（还是第 4 节那 3 个，云端环境的原因） |
| `node --check web/pve/app.js`、`node tests/pve_page_logic.js web/pve/app.js tests/fixtures/pve_api` | 通过 |
| 页面场景脚本，25 个场景（新增 4 个：回答晚到、回答乱序、读勾选期间到达、上一次问的没答回来时点「刷新」） | 新页面全部正确；这 4 个在 `2618e51` 的页面上出错 |
| 三个页面测试文件 | **没有运行**（云端没有 Playwright）。改过的测试和新增的测试要在本地第一次运行 |

### 6.5 还剩什么

1. **本地重跑**第 5 节第 1 项的门禁。去掉每个回答约 44 毫秒的等待后，三个页面文件都会变快，快多少没有量过；并行时间仍超过 60 秒的话，云端在文件之间重新分配测试，不跳过任何测试。
2. 第 5 节第 3–5 项不变。

重跑的结果在第 7 节。

## 7. 本地第二次测试（`6a1e14b`）和之后的修改

### 7.1 本地的结果（本地会话的报告）

| 项 | 结果 |
|---|---|
| `node tests/pve_page_logic.js web/pve/app.js tests/fixtures/pve_api` | 通过 |
| 三个页面测试文件按文件并行 | 全部通过，54.8 秒（目标 60 秒）：`test_pve_page.py` 28 个 54.2 秒，`test_pve_page_save.py` 17 个 25.3 秒，`test_pve_page_async.py` 34 个 40.7 秒 |
| `tests/test_pve_page_async.py` 单独跑 3 遍 | 每遍 34 个通过，39.3–39.7 秒 |
| `sudo bash tests/zfs_it.sh` | 20/20 通过，41 秒 |
| `python -m pytest -q tests/`，37 个文件，串行 | 1207 个通过，1 个失败，1052 秒 |

第 6 节改的那 4 个页面测试这次都通过了。

失败的是 `tests/test_vault_web.py::test_a_selection_too_large_to_send_is_selection_too_large_for_a_dry_run_and_a_save_alike`：比小接口的上限多 1 字节的那次正式保存，回答是 502 `host_unavailable`，应该是 413 `selection_too_large`；小接口的日志里有这次 413。上一轮这个测试是通过的。

本地又单独重跑了这个测试：`6a1e14b` 上连同完整测试那一次共 57 次，失败 3 次；`2618e51` 的导出副本上 50 次，没有失败。本地据此怀疑和 `6a1e14b` 有关，同时说明次数少、不能下结论。

### 7.2 原因

小接口（`system/code-vault-gate`）看到请求体的长度超过上限，就不读请求体，直接回答 413 并关连接。页面服务发请求是分两次写的，先写头，再写请求体。第二次写的时候小接口已经关了连接，这次写就失败，页面服务读不到那个 413，报成「宿主机暂时没有响应」。谁先谁后看两边的调度。小接口和页面服务发请求的代码（`vault_web/gate.py`）在 `2618e51` 和 `6a1e14b` 之间没有变；云端不经过页面服务、直接对着小接口连发请求，就能复现。云端量过：

| 请求体超过上限 | 小接口（Unix 套接字） | 页面服务（TCP） |
|---|---|---|
| 1 字节 | 3000 次里 48 次读不到回答 | 1000 次都读到 |
| 20 万字节 | 每次都读不到 | 1000 次都读到 |
| 100 万字节 | 每次都读不到 | 1000 次里 65 次读不到 |
| 800 万字节 | — | 每次都读不到 |

页面服务对浏览器是同一个写法（`vault_web/server.py` 的 `_body`），只是 TCP 的缓冲大，请求体要大得多才出现：勾选太大时，页面本该提示「这次勾选或改动太大」，这时会变成连不上。

两处的注释都写着「请求体先整个读完，再做任何判断」，只有超过上限这一种情况没有做到。`0fb3a11` 把 `gate-probe.py` 改成一次写出，躲开的是同一类问题（那是小接口对不支持的方法的回答）。

### 7.3 改了什么

- `system/code-vault-gate`：超过上限的请求体也读完（分块读，读了就丢），再回答 413。
- `vault_web/server.py`：同样。读完之后连接里没有剩下的数据，这个连接可以接着用，不再关掉。长度不是数字的请求不知道有多长，仍然回答之后关连接。
- 测试（两个同名）：`tests/test_vault_gate.py::test_a_request_too_large_is_answered_after_all_of_it_is_read`、`tests/test_vault_web.py::test_a_request_too_large_is_answered_after_all_of_it_is_read`。请求体都远大于缓冲，去掉「读完」的那几行，两个测试每次都失败。
- `tests/test_vault_web.py::test_a_save_the_host_has_not_finished_is_answered_with_its_id_and_its_result_can_be_asked`：这是测试自己的问题，云端这一轮跑出来的，本地两次完整测试都碰巧通过。宿主机按编号的顺序处理队列，编号以生成时的秒开头。测试把页面服务等结果的时间缩到 0.6 秒，先后两个请求可能落在同一秒，这时谁先处理不一定，试算可能排到保存后面被拒绝。云端单跑 24 次失败 3 次。实际运行时等的是 20 秒，同一个页面先后发的两个请求不会在同一秒。测试里的等待改成 1.1 秒，云端单跑 30 次都通过。

### 7.4 云端测了什么

| 项 | 结果 |
|---|---|
| `pytest`，37 个文件，非 root 运行 | 1092 个通过，83 个跳过（都是需要浏览器的），3 个失败（还是第 4 节那 3 个，云端环境的原因） |
| 超过上限的请求连发（7.2 的表，改之后重量） | 小接口 5000 次、页面服务 1000 次，每一档都读到 413 |
| 本地失败的那一项（`test_a_selection_too_large_to_send_…`）单独连跑 | 40 次，40 次通过 |
| `test_a_save_the_host_has_not_finished_…` 单独连跑 | 改之前 24 次里失败 3 次，改之后 30 次全部通过 |
| 两项新测试在没改的代码上 | 都失败（发送中断），改了之后通过 |
| 三个页面测试文件 | **没有运行**（云端没有 Playwright）。这一轮没有改页面和页面测试 |

### 7.5 还剩什么

1. **本地重跑**第 5 节第 1 项的门禁。
2. 第 5 节第 3–5 项不变。
