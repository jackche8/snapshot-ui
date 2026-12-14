# 交接：保险库页面（PVE）前端

写给接手写代码的云端 AI。本地前端 Agent 做到第 20 轮（复审 st3rrr V1–V3、N13–N16）为止，之后不再改代码。
工作树：`/data/projects/snapshot-ui/.pp/wt/v2-next`（分支 v2-next）。`/data/projects/snapshot-ui` 本身是生产环境，不要改，也不要在里面跑测试；`.pp/wt/v2` 是审查员取证用的，只读。

## 1. 文件

| 文件 | 内容 |
| --- | --- |
| `web/pve/app.js` | 整个页面，没有构建步骤。前半是纯函数（`module.exports` 导出给逻辑测试），后半是页面（`if (typeof document !== 'undefined') (() => { … })()`）：状态对象 `S`、请求、渲染、对话框。接口契约在 `vault_web/contract.py`（后端的，不要改） |
| `web/pve/app.css`、`web/pve/index.html` | 样式和页面骨架 |
| `tests/pve_page_logic.js` | 纯函数测试（node 直接跑） |
| `tests/test_pve_page.py`、`tests/test_pve_page_save.py`、`tests/test_pve_page_async.py` | 无头 Chromium 页面测试（第三个文件是 `cb0fc1b` 之后从保存那个文件里拆出来的：没等到结果的保存、迟到的回答、读勾选、列表的戳）。假接口 `FakeApi` 和浏览器工具都在 `test_pve_page.py`，它的模块说明写了数据从哪来 |
| `tests/fixtures/pve_api/*.json` | 假接口的回答，**由后端** `tests/fixtures/make_pve_api_fixtures.py` 生成，不要手改；缺样例时列出来交给后端加 |
| `docs/pve-page/README.md` 和截图 | 每张截图说明页面在那个状态下的样子；截图有变化就重拍并改说明 |
| `docs/v2-handover/page-async-inventory.md` | **异步入口清单**：规则、每个异步入口各自的令牌检查、目标序号、成功和失败处理、覆盖的测试。`cb0fc1b` 之后的规则（3、7、10）以它为准 |

## 2. 页面的异步规则（每个异步请求都按这一套，不要零散加判断）

> `cb0fc1b` 之后改了三处，下面第 3、7 条是当时的写法，现在的见 `page-async-inventory.md`：列表的戳加了已生效修订号；待确认记录按电脑各记一份并带 PVE 给的编号；新增「提交的结果」（`settle`：凭编号问 `GET /api/selection/result`，读勾选期间不问、问到的也不用）。

1. **请求令牌**（`ticket(target)`、`current(t)`，app.js 453–460）：发出时记下电脑、打开版本号 `S.gen`（每次 `openPc` 加一，根目录只在 `openPc` 里变）、根目录、页面基线修订号（`S.sel.revision`）。回答和**错误回调**都要 `current(t)` 才采用。
2. **目标序号**：目录列表（键 = 电脑 + 实时或时间点 + 路径，分页和整份共用）、`'preview'`、`'versions'` 各自一个递增序号（`latest`）。同一目标又发了请求，旧回答一律不用。预览和版本另外比 `sameView`（还是现在看着的那一项）。
3. **列表盖戳**（`fresh`、`listOf`，540–541）：每份列表记下发出请求时的 {根目录, 基线修订号}。`listOf` 只给戳和现在一致的列表，旧戳当作没有：不显示、不拿它的三态。`refresh()`（701）重读看得见的、没有或戳旧了的列表；勾选换版（`readSelection`、`doSave` 成功）、切回实时、换时间点都调它；展开目录也查戳；旧戳的列表不能接着读下一页。
4. **总览按顺序**（568–582）：每次总览带自增序号，旧的回答丢掉，不会触发 `openPc`。
5. **读勾选加锁**（`readSelection(why)`，584）：打开电脑、冲突后重新载入、待确认时刷新、自动跟随都走它，同一时间一个；读的时候 `busy()` 为真，复选框、撤销、保存、刷新都不可用；读不到时草稿和按钮不动。读完和已采用的总览核对（`noteBase(comp())`，N16）。
6. **基线变化**（`noteBase`、`followBase`，626–638）：总览修订号**大于**页面基线才算变了。没有本地改动时每个新修订号自动读一次；有改动时保留草稿，提示条「PVE 上的勾选已更新」+「重新载入勾选」，保存仍按旧修订号提交，由 PVE 报冲突（审查员确认这样是对的，不要把请求里的修订号换成新的）。
7. **待确认记录**（202 `accepted_pending`）：`S.submitted = {pc, root, base, sel}`。不随 `openPc` 清除（换电脑再回来、同一根目录还能核对）；根目录变了作废并提示。`submitted()` 要求电脑、根目录、基准修订号、草稿都对得上。
8. **保存流程绑定**（832–937）：第一次冻结时 `flow.t = ticket()`，试算、再次试算、确认、复核、正式提交每一步 `alive(flow)`；`openPc` 调 `dropSave` 关掉确认框、作废流程；正式请求已经发出的不说「未保存」。
9. **请求超时**（`api()`，509–531）：每个请求最多 50 秒（页面服务等宿主机最多 43 秒 = common 的 `LIVE_WEB_SECONDS`），超时抛 `ApiError(0, 'timeout', …)`，按失败处理。下载和图片走浏览器链接，不经 `api()`。
10. **例外**：立即备份（用户的操作，只提示，提示带电脑名）、下载、图片、复制不需要令牌，理由见清单第 17、20–22 项。

## 3. 怎么跑

所有浏览器测试都只用无头 Chromium，不开 Xvfb、X、dbus 或任何图形会话；命令前加 `env -u DISPLAY -u WAYLAND_DISPLAY -u DBUS_SESSION_BUS_ADDRESS`，临时目录放工作树的 `.pp/tmp/`，门禁输出放 `.pp/gate/`。Python 用 `/data/projects/agent-hub/.venv-dev/bin/python`。

```bash
cd /data/projects/snapshot-ui/.pp/wt/v2-next
# 逻辑测试
node tests/pve_page_logic.js web/pve/app.js tests/fixtures/pve_api      # 打印 ok
# 两个页面测试文件并行（门禁脚本，输出 .pp/gate/review-after-page.txt、review-after-logic.txt，截图 .pp/gate/pve-page/）
bash .pp/tmp/review-fix/run-gate.sh after
# 单跑几个页面测试
bash .pp/tmp/r19-run.sh tests/test_pve_page_save.py "older_listing or new_root"
# e2e（本机页面 snapshot_ui，长短两种 TMPDIR，输出 .pp/gate/r19-e2e-{long,short}.txt）
bash .pp/tmp/e2e-r13.sh
# 审查员的勾选一致性验收（6 个场景：live、history、history202、late、root、root202）
TMPDIR="$PWD/.pp/tmp/rev-st3r3" node .pp/tmp/rev-st3r3/invariants.cjs
```

`invariants.cjs` 靠 `root-render.cjs` 在 Node VM 里跑整个 app.js、导出内部函数名。函数改名时只能改副本里的导出，不能改场景和断言。第 20 轮在副本的沙箱里加了 `AbortController` 和空的 `clearTimeout`（页面的超时要用），场景和断言没动。

**修复前后对照和变异**都在工作树的副本里做（`.pp/tmp/mut/tree`），不要临时替换共享文件：
- `.pp/tmp/mut/run.sh <变异名|none|base:<app.js>> <测试文件> <-k> <输出名>` → `.pp/gate/mutant-<输出名>.txt`
- `.pp/tmp/mut/mutate.py`：变异表（每个变异的原文必须恰好出现一次）
- `.pp/tmp/mut/round20.sh`：第 20 轮的对照和 7 个变异，汇总在 `.pp/gate/round20-contrasts.txt`（每次还在副本里跑 invariants.cjs）

**写页面测试的办法**：用 `FakeApi.hold(method, path, data, once=True)` 挂起一个请求，做用户操作或换状态（`overview_says` + `poll` 换总览，`api.inject` 换回答，被挂起的请求放行时才取回答），再放行，然后用 `_handled(t, api)` 等页面处理完（再轮询一次总览）。不要用后面的点击当同步点。挂起不要超过 50 秒的假时钟（`poll` 每次快进 31 秒），否则页面会按超时放弃这个请求。

## 4. 还没解决或没验证的地方

> 第 1–4 项 `cb0fc1b` 之后已经解决（见 `after-cb0fc1b.md`）；第 4 项拆出了第三个测试文件，并行的时间要本地量。下面保留交接时的原文。

1. **契约里没有待确认保存的结果**：202 之后 PVE 处理完，如果拒绝了、修订号和根目录都没变，页面分不出「拒绝了」和「还没处理」，「刷新」会一直说「PVE 还没有处理完」。根目录变了的拒绝已经能看出来（V3）。要根治需要后端在 202 里给请求编号，或者 `GET /api/selection` 带上最近一次提交的状态，这要主管和后端决定。
2. **正式保存发出后超时或断网**：页面提示「未保存：…」，但 PVE 可能已经保存了（断网时原来就是这样，现在多了 50 秒超时）。数据上安全：再保存时 PVE 按修订号报冲突。提示文字不准确，未处理。
3. **列表的戳不含 `applied_revision`**：「已停止同步」标注（`sync_state`）按生效的勾选算，生效修订号单独变化时列表不重读，标注要等下次重读才更新。主管给的规则只要求根目录和基线修订号。
4. **门禁时间超标**：两个页面文件并行 70 秒（目标 60 秒）。原因是用例数（保存文件 42 个，每个 1–2.5 秒，多数是浏览器启动和页面打开）。没有 pytest-xdist；可以拆出第三个测试文件并行跑，要主管同意。
5. **没有在真实 PVE 和真实浏览器上验证**这一套异步规则；假总览是固定的，跟随新修订号的测试靠注入总览模拟。
6. 「复制」没有页面测试（无头浏览器不给剪贴板权限）。
7. 截图对比的已知噪声：`desktop-history-preview`、`desktop-wizard-command`（散点），以前还有 `desktop-loading`、`desktop-wizard-fingerprint`。
8. 审查员提到添加电脑完成后的关闭和继续都会读总览（已有顺序保护），重复读取可以合并，未做。

## 5. 约定

- 业务规则在后端（`vault_web`、`system/code_vault_common.py`），页面不复算；契约缺字段时报给主管，不自己造。
- 界面上看得见的改动按项目惯例先出模板、等用户选定再实施。
- 不做 git 写操作（提交由主管做）；不用 sudo；不起常驻服务；删除已有文件要先得到明确同意。
- 进度和证据记在 ppwiki：`PVE总页面：浏览电脑文件并勾选自动备份/子任务/4/记录`。
