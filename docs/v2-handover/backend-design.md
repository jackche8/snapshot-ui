# snapshot-ui v2 后端设计（第 4 版，按第二次定向复审意见修订，未实施）

基线：生产 `f3d0b72`；参考 `a489992`（`.pp/tmp/src-a489992/`，下称 A 版）。`A:文件:行` 指 A 版源码，`F:文件:行` 指 f3d0b72。审查员的实验见 `.pp/tmp/rev-v2design.1/`（第 1 轮）和 `.pp/tmp/rev-v2design.2/`（第 2 轮，E1–E5）和 `.pp/tmp/rev-v2design.3/`（第 3 轮，D1–D4）。

修订记录：
- 第 2 版：B1 在 §6.1 和 §10 中解决，B2a–d 在 §4 中解决；非阻断项 1–11 分散在 §2、§4、§7、§9、§10 中。
- 第 3 版：**B2e** 在 §4.1、§4.3（合并只允许直接子项，否则返回 `nested_unit`）和 §2.2 中解决。第 2 轮非阻断项 1–9 写在 §4.3、§4.4、§4.5、§4.7、§5、§6.1、§9 中。主管对 4 个范围问题的决定写在 §12。
- 第 4 版：**B3a**（规范形只存原名，编译时只转义一次）在 §4.1、§4.2、§4.3、§10 中解决；**B3b**（include 模式顶层项的分类）在 §2.2、§4.2、§4.3 中解决。补充项写在 §4.2、§4.3、§4.4、§4.5、§5、§7.1、§10 和未验证项中。
- 第 4.1 版（实施中，第一批审查后）：按 ppwiki 决策 #18 改过滤顺序（§4.2、§2.2）：单元 exclude 先于 keep_env；按决策 #17 改敏感文件规则（§2.3）：实时和历史都不预览、不经浏览器下载；删除 A 版 `config` 请求和 `/api/dirs`（§6.2、§7.1、§7.2，B3）。决策 #16（主管修订）–#18 补进 §12。
- 第 4.2 版（子任务 2 实施）：§4.3 的操作、`covered`、提示事项都在 common 中实现（`toggle_selection`、`covered`/`sync_state`、`selection_notices`），测试向量 `tests/fixtures/selection_vectors.json` 由它们生成；§4.5 的 settling 不另存键，按「签名还没随新基线记下」推出（理由见 §4.5）；§5 的大小、§4.4 的配额和「已停止同步」的数据来源写明到 status 的键。快照自动挂载（zfs_it 发现）：gate 读历史会让 ZFS 把快照自动挂载到 `<镜像根>/.zfs/snapshot/<名>`（宿主机，经挂载传播也可能出现在容器里，约 300 秒后自动卸载），容器的嵌套挂载检查（R11-1）因此拒绝下一轮。改为只放行「镜像根本身是整个 ZFS 数据集 D，嵌套挂载是 zfs、root 为 `/`、来源恰好是 `D@<名>`、挂载点恰好是 `<镜像根>/.zfs/snapshot/<名>`」这一种，其余照旧拒绝；同步目录的第一段不能是 `.zfs`。见 §9 回退注意。

## 0. 结论

1. **架构不变**：浏览器 → 网页容器（不持有密钥）→ gate（非特权，原样）→ 新增的宿主机 root 小服务 `code-vault-live`（只读动作）→ `pct exec` 进入同步容器，以 `vb-<电脑>` 账号运行 → 电脑上原有的 `rrsync -ro <根目录>`。
2. **浏览复用拉取私钥（主管决定）**：同步容器里给 `vb-<n>` 复制一份拉取私钥（`0600`），电脑上不新增授权行。**第一期迁移不需要在电脑上重新运行任何命令。** 取舍：浏览和拉取不能分开吊销，换密钥时两份要一起换。`vb-<n>` 的 UID 与 `vs-<n>` 不同，因此宿主机按 UID 加 cgroup 扫描残留进程时不会误杀浏览进程（A:code-vault-snap:1016-1024）。`vb-<n>` 也没有镜像目录的写权限。
3. **勾选的权威来源是 PVE**，范围包括目录、排除、单个文件，以及全局 exclude、keep_env、respect_gitignore（主管决定）。电脑配置只提供 source_name、root、计划和保留期，保留期仍受宿主机下限约束。勾选的规范形是一组**互不重叠的单元**（§4），由 common 中唯一的函数编译成 `dirs / dir_excludes / dir_includes(新)` 和全局三项。报告契约 v3 和保留年龄算法不变。
4. **迁移失败**：19:20 那一轮同时有两个独立的变化，一是“A 版下第一个到期的轮次”，二是“重新接入后的第一轮”。按时间排除之后，最可能的是重新接入后改变了同步输入（页面保存的设置，或新换上的 agent），见 §6.1。确认原因需要用户运行两条只读命令（§6.1 末尾）。
5. **第一期**：单根（desktop 为 `/data`），契约写成列表；实时浏览和预览；单元式三态勾选，含单个文件（根目录下的单个文件、以及会造成多层 include 的勾选除外）；已勾选项显示上一轮统计的大小（ppwiki 决策 #15）；保险库已用空间和配额；报告里带失败原因码；本机页面 4330 的保险库区域改为只读；迁移，以及一条命令回到 f3d0b72（只换程序）。后端约 10 天，前端约 4.5 天（§11）。

---

## 1. 最短逻辑流程

```text
[迁移/接入] install.sh 根据容器里的 last_valid_vault_config 生成 PVE 勾选 revision=1（与现状完全相同）
           新电脑：页面命令 → join.py → intake 登记（写 sources/<n>.json 和空勾选）
[浏览] 浏览器 → vault_web → gate → code-vault-live → pct exec vb-<n> → ssh（拉取密钥的副本）→ rrsync -ro
       输出单层目录项或单个文件预览；不改变任何状态
[保存] 浏览器 POST 完整规范形 → gate 队列 → intake 用 canonical_selection 校验和编译 → web/config/<n>.json（revision+1）
[下一轮] code-vault-snap → 标准输入 host_input（含 revision）→ code-vault-sync 用 PVE 设置替换电脑配置中的对应键 → rsync
         → 宿主机拍快照、加锁、按规则清理 → status/<n>.json：applied_revision、selected_sizes
[历史/找回] 「查看：时间点」→ gate 读 .zfs/snapshot（A 版原样）→ 找回命令（A 版原样）
```

| 场景 | 实时浏览 | 保存勾选 | 下一轮 |
|---|---|---|---|
| 正常 | 单层目录 1～3 秒（每次点击都要一次 ssh，主管决定第一期接受），每页 200 项 | revision+1，返回下一轮的时间 | `applied_revision == revision` |
| 电脑离线 | ssh 退出码 255 或连接超时 8 秒 → `offline`；页面切到最近的时间点 | 照常保存 | 现有 `unreachable` 状态，不删除任何快照 |
| 超时 | 15 秒 → `timeout` | — | 现有 `sync_timeout_seconds` |
| 权限不足 | rsync 报 `opendir … Permission denied` → 这一项 `unreadable:true` | 允许勾选，备份时以 `partial` 呈现 | 现有 `partial_transfer` 异常 |
| 超大目录 | 单层超过 20,000 项 → `too_many`，只给前 20,000 项，按名称排序后分页 | 上限：50 个单元，每个单元 200 条包含、200 条排除 | — |
| 符号链接 | 用 `-l` 列出链接目标，不加 `-L`；进入或预览链接时，rrsync 返回 `unsafe arg`（退出码 12）→ `is_link` 或 `outside_root`（§2.4） | 链接作为链接备份 | 现有：不传 `-L` |
| 并发 | live：每台电脑并发 2、全局并发 4、排队 8，超出返回 `busy`。浏览与拉取互不加锁：`rrsync -ro` 隐含 `-no-lock`（`/usr/bin/rrsync:1019`） | 带 `base_revision`，不一致返回 `conflict` | intake 持有 snap 锁（A:code-vault-intake:349） |
| 路径越界 | `..`、空段、NUL、绝对路径、不在根目录下：四层都调用 common 中的 `validate_rel_path` 拒绝；电脑上的 rrsync 是最后一道防线（§2.4） | 同一个函数 | `validate_vault_config` |

---

## 2. 实时浏览通道

### 2.1 rsync 命令（只在容器中拼接，参数写死）

| 动作 | 命令要点 |
|---|---|
| ls | `rsync --list-only --dirs -l --no-protect-args -e <ssh 拉取密钥副本> <target>:/<rel>/`（**不加 `-L`**） |
| 排除状态 | 在单元根上执行 `rsync --list-only -r -l -vv`，过滤参数 = 该单元编译出的规则 + 限定路径的规则（§2.2） |
| preview | 先用列表里的大小判断，再整文件拉取到 `vb-<n>` 的 tmpfs（`0700`），取完立即删除；`--max-size=<上限+1>` 只作为防止文件变大的保护（超限时 rsync 退出码 0 但不传文件，判为 `too_large`） |

网页和宿主机只能传入「动作 + 根序号 + 相对路径 + 游标」，无法注入 rsync 参数。

### 2.2 排除状态和原因（在容器中计算，规则与真实备份同源）

- 有效单元根：最近的已勾选单元；没有的话，就把“如果勾选这个目录”当作单元根。
- 过滤参数 = `build_rsync_filter_args(该单元)`（与备份同一个函数），再追加限定路径的规则 `+ /a/`、`+ /a/b/`、`+ /a/b/*`、`- *`，执行一次 `-r --list-only -vv`。父目录里的 `.gitignore` 因此也会生效。
- 不带过滤参数再列一次单层，两次的差集就是被排除的项。
- 原因取自 `-vv` 输出的 `hiding … because of pattern P`，**丢弃 P 等于限定路径规则的那些行**（这些规则是本次生成的，按字符串逐一比对）。
- **用来分类的那一次 rsync 调用，过滤参数只用原有规则**：单元 exclude、keep_env、全局 exclude、`:- .gitignore`（与备份同一顺序，§4.2），再加限定路径的规则。因为单元 exclude 排在 keep_env 前面，用户取消勾选的 `.env` 命中的是单元 exclude，分类为 `dir_rule`、`check:none`，和实际备份一致（决策 #18）；没有取消勾选的 `.env` 由 keep_env 放行，不显示为排除。**include 模式的 `+ /名称` 和 `- /*` 都不放进去**（B3b）。原因：`-vv` 只报第一条命中的规则，而 `- /*` 排在前面，会把 gitignore 和内置排除都掩盖成 `pattern /*`（D2）；只用原有规则时，它们能正确显示为 `[per-dir .gitignore]`、`node_modules/`（D3）。仍然只调用一次 rsync。
- 分类（include 是否包含用 Python 按**原名**查集合，不做模式匹配）：
  1. 这一项**已经在单元的 include 里** → `check:all`，不管原有规则怎么说。显式 include 会盖过 gitignore 和内置排除，这一项确实在被备份（E1、D4），所以如实显示为全选，同时在 `excluded` 中附上命中的规则，页面显示「已勾选（会盖过 <规则>）」；
  2. 命中 P 来自单元 exclude → `dir_rule`，`check:none`（用户自己的排除，可以重新勾选，§4.3）；
  3. 命中 P 来自全局 exclude → `builtin`，`blocked`；
  4. 命中其余（dir-merge）→ `gitignore`，`blocked`；
  5. include 模式下，没有命中任何规则、也不在 include 里的顶层项 → `excluded:null`，`check:none`（可以勾选）。
  取不到原因时只标 `excluded`，按 `blocked` 处理。

### 2.3 预览上限（与输出上限对齐）

| 类型 | 规则 |
|---|---|
| 敏感文件（§12 #4 的名单，写死在 common 的 `SENSITIVE_NAME_PATTERNS` / `is_sensitive_name`，按文件名、不分大小写） | 实时：在容器中拉取**之前**就拒绝，内容不离开电脑；只返回大小和修改时间。历史（决策 #17）：vault_web 在读内容之前判断，预览只给大小和修改时间（取自目录列表，`kind:"sensitive"`），`/api/file` 返回 403 `sensitive`，不经浏览器下载。备份照常，找回命令照常可以恢复 |
| 文本 | 大小 ≤ 256 KiB 时取全文；超过返回 `too_large`。不截断，契约中没有 `truncated` |
| 图片（png/jpg/gif/webp，不支持 svg） | ≤ 2 MiB；base64 后约 2.7 MiB，加上 JSON 小于 3 MiB |
| 容器输出上限 | ls 4 MiB，preview 3 MiB（`run_bounded`）；live 到 gate 的单行上限 4 MiB |
| 其他 | `binary / link / special`，不取内容 |

### 2.4 符号链接越界：依赖电脑上的 rrsync

- 真正的防线是电脑上的 rrsync：本机 rsync 3.5.2 的 rrsync 对经过链接跳出根目录的路径（例如 `/link_out/`）报 `unsafe arg`，退出码 12（`/usr/bin/rrsync:758`）。容器把「退出码 12 + `unsafe arg`」映射为：上一层列表里这一项是链接 → `is_link`，否则 → `outside_root`。
- 依赖确认：desktop 就是本机，rrsync 版本已经确认。今后新加入的电脑，由 join 预检确认 `/usr/bin/rrsync` 含有 `unsafe arg` 检查并支持 `-ro`（隐含 `-no-lock`），不满足就停止。
- 集成测试使用真实 rrsync（垫片方式同 `tests/zfs_it.sh:547`）：`link_out` 指向根目录外，断言返回 `outside_root`/`is_link`，并且取不到内容。

---

## 3. 多根目录（第二期，主管已决定）

第一期契约中写 `roots: [{root, pull_key}]`，长度只允许 1。第二期每个根加一行授权和一把密钥（`vb-<n>` 同样使用副本），`validate_vault_config` 改为接受 `expected_roots`，`rrsync_remote_spec` 按目录所属的根选择密钥。镜像布局已经是 `/mirror/<n>/<绝对路径>`（A:code-vault-sync:744-745），不需要改。根目录下的单个文件（§4.3）也在第二期一起支持。第二期约 3.5 天。

---

## 4. 勾选模型（解决 B2）

### 4.1 规范形：互不重叠的单元

```json
{"schema": 2, "revision": 7, "updated_at": "…",
 "globals": {"exclude": ["node_modules/", "…"], "keep_env": true, "respect_gitignore": true},
 "units": [
   {"path": "/data/projects", "include": null,                  "exclude": ["old/", "a[1].log"]},
   {"path": "/data/notes",    "include": ["todo.md", "plan/"],   "exclude": []}
 ]}
```

- **规范形只存原名（B3a）**：include 和 exclude 里都是相对于单元的**原始相对路径**，不带开头的 `/`，不做任何转义；目录以 `/` 结尾。例如 `old/`、`a[1].log`、`todo.md`。只有编译成 rsync 参数时，才加开头的 `/`（锚定），并调用**一次** `rsync_literal()`。`covered()`、三态、合并时改换基准路径、页面显示、夹具，一律使用原名。D1 证实：转义一次的 `+ /a\[1\].txt` 能拉到 `a[1].txt`；转义两次就什么都拉不到。
- `include: null` 表示整个目录；`include: [名称…]` 表示只要这个目录**顶层**的这几项（目录名以 `/` 结尾），其下照常递归。**第一期 include 只有一层**：名称里不能带 `/`（目录名末尾的 `/` 除外）。
- **多层 include（第二期）**的写法先记下：要表示 P 下的 `x/y`，编译成 `+ /x/`、`+ /x/y/`、`- /x/*`、`- /*`，后面接原有规则。E4 证实这种写法下，内部的 `.gitignore` 和 node_modules 排除仍然生效。**禁止使用 `***`**：E3 证实它会绕过 `.gitignore`、node_modules 和单元排除。
- 单元路径必须严格位于根目录之下（`validate_vault_dir`，A:code_vault_common.py:741-743），单元之间互不重叠（沿用 `validate_vault_config` 的重叠检查）。报告中的 `effective_config.dirs` 就是各单元路径，f3d0b72 电脑端的报告校验只要求绝对路径且不超过 50 个（F:zfs-vault-agent:356-357），兼容。
- `canonical_selection()` 是唯一的编译和校验入口（common），vault_web 预检与 intake 落盘都调用它。契约（`vault_web/contract.py`）只检查勾选的结构和数量上限（上限取自 common），名字是否合法、是否规范形一律由它判断（第一批审查 B10）。规范形：单元按 path 排序，每个名字列表按码点排序；顺序会被规范化，重复项拒绝（`invalid`）。
- **保存的勾选怎么读（审查 N5）**：修订号只由 `common.saved_selection_revision` 读，intake 和页面同一个函数：没有文件、或者加入时写的空起点（schema 1）是修订号 0；schema 2 带正整数修订号的就是那个修订号；其他一律「读不了」，页面不显示也不按它浏览，intake 拒绝覆盖。修订号读得出、内容却过不了 `canonical_selection`（例如重新加入时换了根目录，或者文件被手改过）的，**保留修订号**，页面显示为没有单元、自己的全局三项，总览为 failed 并说明原因；从这个修订号保存新的勾选即可替换它。轮次同样拒绝它（settings_error）。

### 4.2 编译成 rsync 过滤规则（顺序是规则的一部分）

| 单元类型 | 过滤参数（按顺序） |
|---|---|
| 整个目录 | 单元 exclude `-` → keep_env `+` → 全局 exclude `-` → `:- .gitignore`（`build_rsync_filter_args`）。rsync 取第一条命中的规则，所以用户显式取消勾选优先于 keep_env，keep_env 仍优先于全局 exclude 和 .gitignore（决策 #18；A 版是 keep_env 在最前，取消勾选的 `.env` 仍会被同步，见第一批审查 B6.2）。电脑配置里的 `dir_excludes`（没有 PVE 勾选时）同样排在 keep_env 前面 |
| include 模式 | **先**写 `+ /<名称>`（目录写 `+ /<名称>/`）逐项，再写 `- /*`（只拦顶层），**然后**接上面的现有顺序。`- /*` 只匹配顶层，所以 keep_env 的 `+ .env` 不会把单元顶层未勾选的 `.env` 带进来；更深层照常适用 exclude、gitignore 和 keep_env。**注意（E1、D4）**：显式的 `+ /<名称>` 对这个顶层项本身会盖过 `.gitignore` 和全局排除，例如 `+ /node_modules/` 会把整个 node_modules 备份进来。**由页面根据实时数据限制**：实时列表里是 `blocked` 的项不能勾选；电脑离线、没有实时数据时，页面只允许取消勾选，不允许新增 include 项。canonical_selection **不检查**这一点：电脑离线时也要能保存，而在 Python 里检查就得再写一份 rsync 匹配规则 |

**全局 exclude 禁止用 `/` 开头的锚定写法**：全局规则作用于每个单元，锚定是相对于各单元的传输根，含义不确定。canonical_selection 拒绝这种写法（`invalid`）。

**B2a 通配符转义**：编译时，对规范形里的原名调用 common 中唯一的 `rsync_literal()`，**每个名称只调用一次**（B3a）。rsync 只在模式里出现通配符时才把 `\` 当作转义符，所以规则是：名称中含 `* ? [` 中任一字符时，对 `\ * ? [ ]` 逐个加 `\`；不含时原样输出。含换行、NUL 的名称直接拒绝。**单元路径**本身仍然禁止通配符（`validate_vault_dir` 的 GLOB_CHARS，A:code_vault_common.py:726-727），因为远端路径的通配符会在服务端展开。名字里带通配符的目录，只能作为父单元的 include 项被选中。
测试用例（真实 rsync）：`a[1].txt` 与同目录的 `a1.txt`；字面名为 `*.txt` 的文件与 `x.txt`；`a?b` 与 `axb`；`back\slash`（不含通配符，原样）；`m\[x]`（同时含 `\` 和通配符）；`**`；以 `- ` 或 `+ ` 开头的名称。每个用例都断言只拉到目标，没有拉到相似名。
**往返测试（B3a）**：原名 → `canonical_selection` → 编译 → 真实 rsync，断言**恰好**拉到那个文件。同时断言规范形和夹具里存的都是原名，不含 `\`（原名本身带 `\` 的除外）。

**勾选按类型严格区分（决策 #19，第 4.2 版）**：include 里的文件夹 `x/` 编译成 `+ /x/`（只匹配文件夹）；文件 `x` 编译成 `- /x/` 再 `+ /x`，所以原位置后来变成同名文件夹时，这个文件夹不备份，页面也显示未勾选（`covered` 对 include 同样按类型判断）。文件夹类 include 排在文件类前面，同一单元同时 include `x/` 和 `x` 时两者都保留。**决策 #19 的补充（主管已确认）**：exclude 不做严格区分，照 rsync：`x/` 只排除文件夹，`x` 同时排除同名文件和文件夹。理由：只会少备份；rsync 没有「只匹配文件」的规则，硬做要用 `+ /x/`，会越过全局排除；页面按测试向量照实显示，「页面 = 实际备份」成立。

### 4.3 页面操作到规范形

| 操作 | 规范形的变化 |
|---|---|
| 勾选目录 Y（不在任何单元内） | 新单元 `{Y, include:null}`；Y 之下原有的单元**全部吸收并丢弃**（三态中勾选上层即全选，内部的排除和包含一并清空）。如果被吸收的单元里有 exclude 或 include，保存前给出提示 notice `absorbs_excludes`：「勾选 <Y> 会备份它下面的全部内容，之前在 <a> 里取消的项会恢复」 |
| 勾选文件 F（不在任何单元内），父目录 P 位于根目录之下 | P 之下没有单元 → 新建单元 `{P, include:[F]}`。P 之下已有单元，**而且都是 P 的直接子项**（例如 `/data/projects/a`）→ 合并成单元 P：每个原单元变成 P 的 include 项 `a/`，原单元的 exclude 改为以 P 为基准（原名 `old/` → `a/old/`）；原单元如果本身是 include 模式，**同样返回 `nested_unit`**（那样会形成两层 include）。**P 之下有不是直接子项的单元**（例如 `/data/projects/x/y`）→ **拒绝，错误码 `nested_unit`**，页面提示「请勾选上层文件夹」（B2e，主管决定）。第二期改用 §4.1 的多层 include |
| 合并的副作用（非阻断 2） | 合并之后，P 目录里的 `.gitignore` 和 P 这一层的规则也会作用到原单元内部，原来备份的一部分可能变成「已停止同步」。保存前页面提示「合并后，<P> 的 .gitignore 也会作用到 <a> 里面」。保存后的实时浏览会如实显示：容器按真实规则算出 `excluded.by=gitignore`，再结合最新快照，标成 `sync_state:"stopped"`（§4.4） |
| **勾选根目录下的文件**（父目录就是根，B2b） | **第一期拒绝**（错误码 `root_level_file`）：页面上复选框禁用，提示“请勾选所在的文件夹”。原因：单元路径不能等于根（A:code_vault_common.py:741-743），`rrsync_remote_spec` 会触发断言（A:code-vault-sync:725-729）。第二期与多根一起支持 |
| 在单元 U 中**取消**一项 X | U 是 include 模式、且 X 是顶层 include 项 → 移出 include（include 变空就删除 U）；否则在 U.exclude 中加入 X 相对于 U 的原名（文件不带 `/`，目录以 `/` 结尾） |
| **重新勾选已排除的 X 或 X 里的某一项**（B2c，主管决定选 A） | 从 U.exclude **删掉 X 这一条**，于是 X 整个恢复，用户可以再逐项取消。目录和文件都按这条处理，不新增单元，所以不会产生重叠。**页面提示（非阻断 1）**：「将恢复整个 X。X 停止同步期间在电脑上删掉的文件，也会从最新备份里删掉（以前的时间点仍然保留），可能出现“删除较多”的提醒。」rsync 这时会删除镜像里的旧内容，可能触发 `deleted_over_threshold` 或 `max_delete`（退出码 25；实验中删了 5 个、跳过了 10 个）。处理见 §4.5 |
| U 是 include 模式，勾选一个未包含的顶层项 Z，或 Z 里面的某一项 | 把**整个** Z 加入 include。勾选的是 Z 里面的某一项时，**页面先提示「将加入整个 Z」（非阻断 3）**，用户可以再取消不要的项 |
| **取消勾选整个单元 D**（非阻断 11） | 删除单元 D，**D 的 exclude 一并删除**；以后再勾选 D 时就是全选 |
| 删除最后一个单元 | 第一期拒绝（`last_unit`），页面写明「至少保留一项」（主管决定）。原因：报告中的 `empty` 状态 f3d0b72 电脑端不认识，而第一期不更新电脑端程序 |
| 三态 | 位于单元内、且没被 exclude 或未包含的项 → 全选；**已经在 include 里的顶层项一律算全选**（§2.2）；单元内部的中间目录，只要它下面有 exclude 条目，也显示「部分」；是某单元的祖先，或单元带 exclude 或 include → 部分；其余 → 未选；没有被勾选、而且命中内置规则或 gitignore → `blocked`（不能勾选） |

**实现（第 4.2 版）**：上表每一行由 common 的 `toggle_selection(selection, path, is_dir, on, root)` 实现，结果再过一次 `canonical_selection`，所以只会得到规范形或错误码。保存前的提示由 `selection_notices(已保存, 新)` 只根据两份规范形算出：新的整目录单元吸收了带规则的旧单元 → `absorbs_excludes`；新的 include 模式单元并入了旧单元 → `merge_gitignore`；同一单元少了一条排除且该项重新被覆盖 → `restore_deletes`；include 模式单元多了一个目录项 → `adds_whole`（勾选 Z 本身和勾选 Z 里面的项一样提示）。intake 的试算和保存都返回这些提示。`tests/fixtures/selection_vectors.json` 由 `tests/fixtures/make_selection_vectors.py` 用这些函数生成（toggle、covered、canonical 三组用例），前端的 JS 逐条比对，后端测试检查重新生成的结果一字不差。
**是否扩大范围（决策 #20，第 4.2 版）**：common 的 `selection_widens(已保存, 新)` 按集合判断新勾选是否备份了已保存的勾选没有备份的内容：所有单元路径和「单元路径 + 名字」（两份勾选的）作为锚点，每个锚点按文件和文件夹各查一次，再查「锚点 + 一个没有规则提到的名字」；任何路径的覆盖情况都等于其中之一，所以查这些就够（测试用全路径穷举交叉核对）。全局排除少了一条、不再遵守 .gitignore、keep_env 由否变是，也算扩大（保守）。还没保存过勾选时一律算扩大。intake 的试算和保存都返回 `widens`；页面在电脑离线时拦下 `widens=true` 的保存。

### 4.4 rsync 语义（审查员已证实）和随之而来的状态

- `-rlptD --delete` 加 exclude 或 `- /*`、不带 `--delete-excluded` 时，**取消勾选的子树和文件会留在最新的镜像里**，此后每个新快照都带着它们的最后版本。页面在「现在」和最新时间点中把这些项标为 **「已停止同步，保留最后版本」**，契约字段是 `sync_state:"stopped"`（§7）。gate 计算方法：项目存在于最新快照中，但不在 `applied` 规范形的覆盖范围内（common 的 `covered(path, units)`）。**实时列表（子任务 3）**：`sync_state` 和 `stats` 由 vault_web 加在容器的回答上（容器只知道勾选，不知道生效情况和快照）：生效勾选覆盖它（`common.sync_state`）且备份规则没有挡住它（`check` 不是 `blocked`）为 `active`；否则最新时间点里还有它为 `stopped`，没有为 `none`。`stats` 是上一轮在该路径量到的大小，只给勾选了的项。**实现（第 4.2 版）**：宿主机在推进 `applied_revision` 时把那份勾选一起写进 status 的 `applied_selection`；vault_web 的历史列表用 `common.sync_state(path, applied 单元)` 给每项标 `active` 或 `stopped`（通往单元的上层文件夹算 `active`）。还没有页面勾选生效过的电脑，按 `effective_config.dirs` 算（不看电脑自己的排除规则）。所有时间点都按现在生效的勾选标注，含义是「这一项现在还在同步吗」。代价：这部分空间一直不会释放。f3d0b72 中移除的目录（stale_subtrees）也是这样，行为一致。
- **配额风险（主管决定第一期这样处理）**：保险库数据集有配额，空间永远不释放，最后可能写满，导致同步失败（现有的配额检查会停止备份，但不删除快照）。第一期在页面上显示每台电脑的「已用（含历史时间点）/ 配额」（宿主机每轮已经读取数据集的 used 和 quota，A:code-vault-snap:2639 附近，写进 `status/<n>.json` 的 `vault_usage: {used, quota, stop_percent, at}`；vault_web 据此给出 `{used, quota, percent, warn, stopped}`）；用量达到 80% 时左栏和底栏提醒，达到 `quota_stop_percent` 时显示「已停止备份」。清理功能放第二期，做不做由用户决定。
- `stale_subtrees` 改为：以前的单元路径中，不再被任何现行单元覆盖的那些（合并进 include 的不算陈旧）。**实现（第 4.2 版）**：容器用 `common.covered(旧路径, 现行单元, is_dir=True)` 过滤；电脑配置驱动时，现行单元就是各目录的整目录单元。
- **已知限制（非阻断 4）**：`covered(path, units)` 只看勾选结构，**看不到后来新增的 gitignore 规则或全局排除**。所以在**历史视图**里，这类旧内容仍会显示成「同步中」（`active`）。实时视图不受影响，因为它用的是容器按真实规则算出的 `excluded`，再和最新快照结合。第二期可以改为在每轮同步结果中记录每个单元的“本轮实际传输清单签名”，以此判断。

### 4.5 文件数基线（B2d）

`dir_file_counts`（A:code-vault-sync:1278-1285）只按目录记录基线。排除一个大子目录后，下一轮会触发 `file_drop_over_threshold`（A:871-884）。修改：状态文件**新增键** `unit_filter_sigs: {path: sha256(编译后的过滤参数 + 全局三项)}`；签名与上一轮不同时，这一轮按 `prev_files=None` 处理，即不判降幅、只记录新的基线。`max_delete` 仍按镜像中现有的条目数计算（被排除的项不会被删除，所以不受影响）。只新增键、不改原有键的类型，是为了能回退（§9）。

**实现（第 4.2 版，主管已同意）**：签名 = 这个单元编译后的全部过滤参数（单元规则 + keep_env + 全局排除 + gitignore）的 sha256。**新签名只和新基线一起记下**：只在干净的一轮（synced）写 `dir_file_counts` 时同时写 `unit_filter_sigs`，并且只保留现行单元（去掉后再加回的单元算变化）。原因：如果每轮都记签名，变化那一轮有异常时基线没有更新，下一轮签名已相同，就会拿变化前的基线判降幅而误报。迁移后的第一轮（状态里还没有签名）也按变化处理。

**重新勾选引起的删除（非阻断 1）**：「签名与记下的不同」就是「规则变化之后还没有一轮干净地完成」，不另存标记键（原设想的 `unit_sig_settling` 不做，只存一份）。这段时间里，这个单元的删除类异常（`deleted_over_threshold`、`max_delete`）**照常产生、照常显示**，只是带可选参数 `selection_changed: 1`，宿主机按固定模板在原因后面加一句「（勾选有变化：如果重新勾选了之前停止同步的内容，部分删除可能来自那里）」。这句只陈述“勾选变过”，不断言删除由勾选造成：收窄不会删除镜像里的内容，删除也可能确实发生在电脑上（主管裁决，审查 2r S4 续；不另记放宽状态）。这仍然是报告 v3 的 `reason` 字符串。`--max-delete` **不变**：超过上限时，剩下的删除留到之后几轮慢慢完成。干净地完成一轮后，新签名和新基线一起记下，说明随之消失。异常的判定逻辑和阈值都不改。

**删除告警的基数（决定 #22 及续，审查 2r S4）**：`deleted_over_threshold` 的阈值 = max(`delete_alert_min`, 基数 × `delete_alert_ratio`)，基数是**本轮开始前、当前范围内的条目数**，规则变化和不变两种情况用同一个算法：取这个单元过滤后的 rsync `--stats`，基数 = 本轮后条目数（`Number of files` 减去根目录）− 新建数（`Number of created files`）+ 删除数（`Number of deleted files`）。所以同一轮新增的条目不计入，只在镜像里保留旧版本的已取消内容也不计入。规则变化时只免判降幅（`file_drop_over_threshold`，`prev_files=None`），删除告警照常判定。降幅告警用同一个阈值规则，但基数是上一轮干净基线 `prev_files`，不是本轮的删除基数（审查 2rr S4：两者共用本轮基数时，降幅回到阈值以内后仍每轮 partial，基线也不再更新）。`--max-delete` 的上限不变（仍按镜像中现有条目数）。

**所有单元都触发了 `--max-delete` 的一轮（主管裁决）**：这一轮照旧是 failed（容器退出码 1，Ruling #4：非 0 退出一律失败），`--max-delete` 的保护不变；但宿主机不再丢掉这一轮的结果：容器输出通过 `validate_sync_result` 校验、outcome 是 failed 并且带结构化异常时，宿主机把这些异常按固定模板写进报告（原因同上，规则变化时带那句说明），错误仍是「container sync failed (exit code 1)」。其他非 0 退出的轮次不变。f3d0b72 的电脑端 agent 接受 status=failed 且带 anomalies 的报告（测试用 f3d0b72 的校验函数核对）。

### 4.6 保存到生效

```text
保存 → intake：canonical_selection 通过 → 写入 revision=N → status.pending_revision=N（页面：等待生效，不预测时间）
下一轮 → host_input{settings, revision:N} → 容器 apply_host_settings 校验（与 intake 同一函数、同一输入）
     → 成功：结果中 applied_revision=N → status.applied_revision=N
     → 失败：本轮 failed，原因码 host_settings_invalid；不回退到电脑自己的目录列表（A 版行为，保留）
```

**在线与失败分开判断（审查 st3 B3，主管已确认显示口径）**：宿主机收下容器每一份合法的 failed 结果。`last_round.outcome` 照实发布；只要容器没有判为 `unreachable`，总览就算在线。`last_seen` 只在本轮确实用上了从电脑取来的配置时更新（`common.round_reached`）：不论结果是 synced、partial、empty、skipped_not_due 还是 failed，用的是容器缓存的配置（`using_fallback_config`）就不算接触到电脑（审查 st3r T4）；备份是否成功的判定不变。容器跑过但没有给出合法结果的轮次（崩溃、超时、输出为空），`last_round` 发布为本轮的 `failed`，不更新 `last_seen`；不知道是否连上，所以不算离线。被节流、没有执行的轮次不发布（审查 st3r T3）。勾选不合法的电脑重新上线后显示「在线 + failed」，带上原因，页面允许重新勾选；`applied_revision` 要等某一轮按新勾选成功之后才前进。下面两种情况也按「在线 + failed（附原因）」显示：容器在连电脑之前就出错（如 `unexpected_exception`），以及认证失败（`config_auth`）。原因照实显示；这时允许保存也没有坏处，因为保存要等下一次成功的轮次才生效。所以不在同步结果里另加「是否连上」字段。有效的失败报告优先于「还没有勾选」：刚加入、什么都没勾的电脑认证失败，显示 failed 而不是 empty（审查 st3r T3）。

H1 的根源是 intake 和容器“校验同一份东西，但输入不同”。修复：容器合并时只用 PVE 设置加 sync.json 的根，与 intake 的输入完全相同，不再与电脑配置中的目录类键混合（这些键已经不归电脑配置管）。

### 4.7 include 模式的异常文案（非阻断 6）

include 模式的单元里，勾选的文件在电脑上被删掉以后，现有逻辑会报 `empty_dir` 或 `missing_dir`，界面显示「源目录为空」，这是误导。修改：`format_anomaly_reason` 增加“单元类型”参数，判定逻辑不变，只换文案。include 模式下：`empty_dir` → 「勾选的文件或文件夹在电脑上都不存在了（可能被删除或改名）」；`missing_dir` → 「单元所在的文件夹 <P> 不存在或无法访问」。文案仍来自固定模板，契约 v3 不变。**实现（第 4.2 版）**：不加函数参数，改为异常的可选参数 `include_unit: 1`（与 `selection_changed` 同一机制，只在 `empty_dir`、`missing_dir` 上允许）。`missing_dir` 的文案是「单元所在的文件夹不存在或无法访问（rsync rc=N）」：路径已经在异常条目的 `dir` 里，文案里不再重复 <P>。

---

## 5. 已选大小和文件数（ppwiki 决策 #15，已定）

用户的决定：**已勾选的文件夹显示上一轮备份时统计的大小；未勾选的显示「—」；保存后，下一轮补上大小；不做按需「计算大小」。**

| 数字 | 来源 | 第一期 |
|---|---|---|
| 单个文件 | 实时列表中的大小（准确） | 有 |
| 每个单元的总量 | **直接取这一轮 rsync `--stats` 的 `Total file size` 和 `Number of files` 里的 `reg:`（普通文件数）**，不需要遍历（非阻断 5）。`parse_rsync_stats` 增加这两个正则。注意 `--stats` 是这一轮的传输清单，经过过滤，正好是“已备份的部分” | 有 |
| include 模式单元里的每个顶层 include 项 | include 项是文件时，在镜像中 `lstat` 一下；是目录时，只遍历镜像中**这个目录**。每轮所有遍历合计最多 20 秒，超时没算完的项显示「—」，下一轮继续 | 有 |
| 已勾选单元里面的子文件夹 | 需要按层建立的大小索引 | **第二期**（size_index）；第一期显示「—」 |
| 底栏合计 | Σ 各单元总量（只用单元总量，不再加 include 项，避免重复计算） | 有 |

结果写入同步结果的 `selected_sizes`（`{绝对路径: {bytes, files}}`，单元和 include 项都按路径列出，最多 500 项），宿主机再写入 `status/<n>.json` 的 `selected_sizes`（每项加 `at`，即那一轮开始的时间；这一轮没量到、但仍在勾选里的项保留上次的值），不进报告 v3。单元的总量只在这个单元的 rsync 完整结束（rc 0 或 24）时记录；`Number of files` 后面没有括号（rsync 3.1 以前）时不记录。范围已经由主管确认：第一期只统计已勾选的这一层，size_index 放第二期。

**前端需要相对模板 A 调整的显示**：
1. 已勾选的文件夹（单元和 include 项）：大小列显示「约 X · N 个文件」，悬停提示「上一轮备份（hh:mm）时统计」。
2. 未勾选的文件夹：显示「—」，悬停提示「勾选并保存后，下一轮备份时统计」。
3. 新勾选、尚未备份的：显示「下一轮统计」（灰字）。
4. 部分勾选的文件夹：显示「已选部分 约 X」（只算已备份的部分，不是整个文件夹）。
5. 已勾选单元里面的子文件夹：第一期显示「—」，不显示「统计中」。
6. 文件：显示准确大小。
7. 底栏：「已选 N 项 · 约 X · Y 个文件（上一轮统计）」；有新项时追加「+ M 项待统计」。
8. 去掉模板中所有「计算大小」「统计中…」类的入口和进度状态。
9. 「已停止同步，保留最后版本」的标记（§4.4）：灰色标签，不计入底栏合计。
10. 复选框禁用及原因：`blocked`（内置规则、gitignore）、`root_level_file`、`last_unit`（「至少保留一项」）、`nested_unit`（「请勾选上层文件夹」）。include 模式下未包含的项（`check:none`，`excluded:null`）**可以勾选**，不能显示成灰色。
11. 确认提示：「将恢复整个 X…可能出现删除较多的提醒」（§4.3）、「将加入整个 Z」、「合并后 <P> 的 .gitignore 也会作用到 <a> 里面」、「勾选 <Y> 会备份它下面的全部内容…」（`absorbs_excludes`）。
12. 每台电脑显示「已用（含历史时间点）/ 配额」，达到 80% 时提醒（§4.4）。
13. include 项被显式勾选、但命中了 gitignore 或内置规则时，显示「已勾选（会盖过 <规则>）」（§2.2）；电脑离线时只允许取消勾选。

---

## 6. 复用 A 版

### 6.1 迁移失败分析（解决 B1）

**时间线**（证据来自审查员整理的本机 sshd 日志；在 f3d0b72 下，一轮完整的备份是：zfsbackup 取配置 → root 拉取 → zfsbackup 回传，每 20 分钟一次）：

| 时间 | 宿主机/容器 | 电脑 agent | 连接 | 结论 |
|---|---|---|---|---|
| 18:55:13/14/18 | f3d0b72 | f3d0b72 | 取配置 / 拉取 / 回传 | 完整的一轮，`last_success_start≈18:55:14` |
| 安装 A 版 | A | f3d0b72 | — | — |
| 19:10、19:15 | A | f3d0b72 | 只有 1 次取配置 | 距上次不到 20 分钟 → `skipped_not_due`，退出码 0 |
| 19:15–19:20 之间 | A | **重新接入，换成 A 版 agent** | — | — |
| 19:20 | A | A | 取配置 / 回传，**没有拉取** | 失败，退出码 1 |

**两个独立的变化在 19:20 同时出现**：① A 版下第一个到期的轮次；② 重新接入后的第一轮。

**A 版容器的执行顺序**：取配置（A:1083）→ 分类取配置的结果（A:1131-1150）→ 合并 PVE 设置（A:1152-1162）→ 空目录列表分支（A:1181-1215）→ **到期检查**（A:1216-1252）→ prep_mirror_dirs（A:1270）→ 逐目录 sync_directory：挂载边界检查（A:750-772）→ 拼接过滤参数和 remote_spec（A:775-783，含断言 A:727）→ rsync。最外层的 `except Exception` 会把任何异常变成 failed（A:1412-1416），退出码 1（A:1466）。

**按时间排除**：到期检查之前的错误在 19:10 就会出现（会有回传，所以是 2 次连接）。19:10 和 19:15 都只有 1 次连接，说明在 19:15 时：取配置正常、PVE 设置不存在或合并通过、状态文件可读（A:1066，**排除 H4**）、空目录分支没有触发。

**19:20 失败的候选（重新排序）**：

| 序 | 候选 | 属于哪个变化 | 依据和判断 |
|---|---|---|---|
| 1 | **重新接入后改变了同步输入**。(a) 19:15 之后在页面上保存了设置（`web/config/desktop.json`）→ 合并被拒（A:1160）；或者合并通过、目录变了，随后在到期段失败（新单元的 mkdir 或断言 A:727） | ②（a 也依赖 ①：合并通过的情况要到期段才暴露） | intake 和容器校验的输入不同（A:code_vault_common.py:884-911；A:code-vault-intake:140-147）；认领同名电脑时不写 `sources/desktop.json`（A:code-vault-intake:264-271） |
| 2 | **新换的 agent** 使取配置被归为 `auth_or_protocol` 或 `identity_mismatch`，不回退到缓存（A:1131-1136、A:84-97、A:117-118） | ② | 19:15 用的还是旧 agent，所以时间上成立；新 agent 会从 `/usr/local/sbin` 导入 common（A:zfs-vault-agent:23-45；A:deploy/pc/join.py:356-357） |
| 3 | 到期段在**输入不变**的情况下失败：prep_mirror_dirs 的嵌套挂载或 mkdir（A:678-704），挂载边界（A:750-772），异常 | 只有 ① | 可能性低：这一段代码除了 nonce 记录外与 f3d0b72 相同（对比 F:code-vault-sync:1180-1300 与 A:1216-1360），而 18:55 在同一个镜像上通过了；A 版 install.sh 对已有部署不动同步容器的挂载（只对网页容器执行 `pct set`/`reboot`，A:deploy/pve/install.sh:260-261）。只有环境同时变了才会出现 |
| — | ~~H4 状态文件~~ | — | 已排除（见上） |

**确认原因需要用户在 PVE Shell 运行的只读命令**（使用绝对时间窗口）：

```bash
journalctl -t code-vault-snap --since "2026-12-13 19:18" --until "2026-12-13 19:40" -o cat | grep -m5 'rc=1'
pct exec 120 -- journalctl -t code-vault-sync --since "2026-12-13 19:18" --until "2026-12-13 19:40" -o cat | grep -E 'ERROR|WARNING' | head -20
```

第二条是必需的：容器的 stderr 先写 WARNING 后写 ERROR（A:1455-1460），宿主机 `log_msg` 会截到 400 个字符（A:code_vault_common.py:268），所以宿主机日志里的 ERROR 可能被截掉。容器内的 `log_msg` 每条单独记录。

**回归测试 `test_rejoin_then_round`**（假 pct，真实 code-vault-snap 和 code-vault-sync，假 ssh 用 `SSH_ORIGINAL_COMMAND` 调用真实的 agent 和 rrsync 垫片）：

- 种子数据（f3d0b72 格式）：`sync-state.json` 中 `last_success_start = now − 21 分钟`（**本轮到期**），以及 `known_dirs=[/data/projects]`、`dir_file_counts`、`last_valid_vault_config`；镜像 `/mirror/desktop/data/projects/…` 带有已存在的子树和 f3d0b72 的运行标记（`verify_run_marker`，A:code-vault-snap:1055；种子方式同 `tests/zfs_it.sh`）；宿主机状态和数据集高水位。

- **a–c 都使用 f3d0b72 版的 agent**（取自 `git show f3d0b72:system/zfs-vault-agent`），并断言它**接受了报告**：agent 退出码 0，报告文件已写入。“A 版宿主机给 f3d0b72 agent 回传报告”这条路径在生产上从来没走过。两边报告契约唯一的差别，是 A 版的 `REPORT_STATUSES` 多了 `empty`（A:code_vault_common.py:90-100）；第一期用 `last_unit` 保证不会产生 `empty`。

| 分支 | 操作 | 断言 |
|---|---|---|
| a | 页面上什么都不做 | `synced`，有新快照，f3d0b72 agent 接受报告 |
| b | 只点「立即备份」 | `synced`，`triggered_by_nonce` 等于 nonce，agent 接受报告 |
| c | 页面保存勾选 revision=N。**电脑配置的 dirs、exclude、keep_env 都和 PVE 勾选不同，并且不带 `root` 键**（f3d0b72 时期常见的写法，默认就是 `/data`）。保存**必须经过真实的 intake 请求**，由它调用 `canonical_selection`，不能直接写 `config/<n>.json` | **`synced`，并且 `applied_revision == N`**；镜像内容符合 PVE 勾选，不符合电脑配置；报告的 `effective_config.dirs` 等于 PVE 的单元路径；agent 接受报告；`last_valid_vault_config` 仍然是电脑配置（§9） |
| d | 新加入的电脑运行 join，agent 无法以 zfsbackup 身份运行（文件权限或 UID 不对） | **join 预检拦下、不替换文件；旧 agent 继续工作；本轮 `synced`** |
| e | 未到期的轮次 | 退出码 0，只有 1 次取配置 |
| f（诊断，单独的测试） | 逐一注入合并失败、`auth_or_protocol`、prep 失败、异常 | 报告 `errors[0]` 带对应的原因码（§8） |

### 6.2 逐模块处理

| A 版模块 | 处理 | 改动 |
|---|---|---|
| A1–A4 修复 | 保留 | — |
| `code-vault-snap` 的 host_input 通道 | 保留并修改 | 带 revision；从同步结果中提取原因码（§8） |
| `code-vault-sync` | 修改 | `browse` 子命令；include 模式；`unit_filter_sigs`；`selected_sizes`；原因码；合并只用 PVE 设置 |
| `code_vault_common.py` | 修改 | `canonical_selection`、`rsync_literal`、`covered`、`validate_rel_path`、敏感文件名单、`LIVE_ERRORS`、`SYNC_ERROR_CODES`；`HOST_VAULT_KEYS` 扩充为单元加全局三项 |
| `code-vault-gate` | 保留并修改 | 转发 live；读取 selection；计算 `sync_state` |
| `code-vault-intake` | 修改 | 认领同名电脑时写 `sources/<n>.json`；selection 请求带 revision 检查；登记新电脑时在容器中建 `vb-<n>` 并复制密钥。**删除 A 版的 `config` 请求**（目录列表，绕过 revision、能清空电脑；第一批审查 B3，主管决定）：请求种类只剩 `selection`、`backup_now`、`join`，gate 和 vault_web 的 `REQUEST_KINDS` 同步；vault_web 的 `/api/dirs` 一并删除。回退目标 f3d0b72 本来就没有 intake，不受影响 |
| 新增 `code-vault-live` | 新增 | gate 不是 root，不能 `pct exec`；intake 持有 snap 锁，不能用于浏览 |
| `code-vault-restore` | 保留 | — |
| `vault_web/` | 保留并修改 | 增加 §7 的接口；令牌桶限流放第二期 |
| `web/pve/` | 丢弃 | 换成模板 A |
| `deploy/pc/join.py` | 修改（只影响新电脑） | 替换文件前预检：以 zfsbackup 身份试运行 agent；检查 rrsync 含 `unsafe arg`；manifest 记录授权行原文。**不加浏览授权行**。复审 R3（第 4.2 版）：试运行时候选配置的权限、属主和所在目录的权限与最终写入的完全一样，写入前再核对一次，配置在这期间被改过就停下；已装的程序内容相同时也要改回应有的权限，并以 zfsbackup 身份核对能读或能执行，否则在写授权前停下；试运行超时或出任何错误都和没通过一样，刚建的账号要删掉，删不掉就报错，不能报成功。复审 R4：授权行按 sshd 的读法解析（空格和 Tab 都是分隔符，可以连续多个；`\"` 不算引号；公钥按解码后的内容比较），文件按原样读写（`\r` 是行的一部分）。加入、重新加入和只核对共用 `plan_auth_line` 一个判断：哪一行是自己写的，只看清单记下的原文，不看公开的标记；同一把公钥的行，选项一致才算已授权，不一致或读不懂就停下，两个授权文件都不改。只核对时按清单 `auth_expected` 记下的两行判断。 |
| `deploy/pc/uninstall.py` | 修改 | 只删 manifest 中记录的、原文完全相同的行（现在会删掉所有带标记的行，A:deploy/pc/uninstall.py:48，会误删生产环境手写的行，F:system/README.md:669、708） |
| `deploy/pve/install.sh` / `verify.sh` / `rollback.sh` | 修改 | §8、§9 |
| `tests/test_snapshot_ui_e2e.py::test_vault_add_rejected`（A:781） | 修改 | 改为断言 `reason_zh()` 的中文输出 |

---

## 7. 接口契约

错误格式：`{"error":{"code","message"}}`。`LIVE_ERRORS`（common 中唯一来源）：`offline, timeout, unreadable, not_found, outside_root, is_link, too_many, too_large, sensitive, busy, conflict, invalid, root_level_file, last_unit, nested_unit, not_enrolled`。

### 7.1 浏览器 ↔ vault_web（前端按此接线）

| 接口 | 请求 | 响应 |
|---|---|---|
| `GET /api/overview` | — | `{computers:[{name, online, state, reason, last_backup, roots:[…], selection:{revision, applied_revision, pending_revision, items, bytes, files, stats_at, pending_items}, vault_usage:{used, quota, percent, warn, stopped}}]}` |
| `GET /api/live/ls` | `source, root, path, cursor?` | `{path, entries:[{name, type:file\|dir\|link\|special, size, mtime, link_target?, unreadable, sensitive, excluded:{by:builtin\|gitignore\|dir_rule\|null, rule?}\|null, check:all\|partial\|none\|blocked, block_reason?, sync_state:active\|stopped\|none, stats?:{bytes, files, at}}], next_cursor, total, too_many, history_complete}`（history_complete：这一页 stopped/none 的标注是否都确实问过最新的时间点；历史读不了或列表被截断而这一页有名字没列到时为 false；取不到镜像或时间点集合时也是 false，只有确认了最新时间点还在、而那里没有这个路径，才算完整（主管裁决 st3r N8）；实时列表照常返回，审查 st3 B1、N1） |
| `GET /api/live/preview` | `source, root, path` | `{kind:text\|image\|binary\|link\|special\|sensitive\|too_large, size, mtime, text?, mime?, data_b64?}`（没有 truncated） |
| `GET /api/selection` | `source` | `{revision, applied_revision, selection:{globals, units}, updated_at}` |
| `POST /api/selection` | `{source, base_revision, selection, dry_run?}`（完整规范形）。前端先发 `dry_run:true` 拿到需要提示的事项，用户确认后再正式保存 | `{revision, notices:[merge_gitignore\|restore_deletes\|adds_whole\|absorbs_excludes], selection}`（`dry_run` 时 revision 为 null，也不落盘；不返回生效时间，主管裁决「页面是否承诺生效时间」：第一期不预测，总览也没有 next_round，页面看 pending_revision / applied_revision）。`selection` 是 canonical_selection 的结果，试算和正式保存都返回，页面以它为准，和本地草稿不同时提示用户；错误 `conflict`/`invalid`/`root_level_file`/`last_unit`/`nested_unit`，宿主机没响应时 `host_unavailable` |
| `GET /api/selection/result` | `id`（正式保存回答 202 `accepted_pending` 时给的 `request_id`） | 正式保存交给宿主机后没在期限内等到结果时，`POST /api/selection` 回答 202 `{"error":{"code":"accepted_pending","message","request_id"}}`；试算没等到结果不回答 202，回答 502 `host_unavailable`（试算不落盘，没有可等的结果）。这个接口凭编号回答那次提交确定的状态，总是 200：`{state: pending\|saved\|refused\|unknown, saved, refused}`。`pending` 还在队列里；`saved` 时 `saved` 就是正式保存成功的回答；`refused` 时 `refused` 是 `{code, message}`，和当场被拒的错误相同；`unknown` 是宿主机上没有这次提交的记录（结果文件留 24 小时，或者这个编号不是一次正式保存）。非 200 只表示问不到，页面继续等（云端，cb0fc1b 之后，见 `after-cb0fc1b.md`） |
| `/api/snapshots`、`/api/ls`、`/api/preview`、`/api/file`、`/api/versions` | A 版原样 | `ls` 的每一项增加 `sync_state` 和 `sensitive`（`common.history_entry_sensitive`：不是文件夹、名字在敏感名单里）；敏感文件的 `preview` 只给 `kind:"sensitive"`、大小和时间，`file` 返回 403 `sensitive`（决定 #17） |
| `/api/backup-now`、`/api/restore-command`、`/api/join*` | A 版原样 | A 版原样（`restore-command` 的回答带 `expires`，epoch 秒，页面用它显示有效期） |
| ~~`POST /api/dirs`~~ | A 版的目录列表修改，已删除（B3） | — |

不知道根目录时（主管裁决，子任务 3 之后）：加入记录和上一轮实际设置里都没有根目录，总览不拿 `/` 顶替，`roots` 为空，`state` 为 `failed`，说明是 `common.NO_ROOT_TEXT`；离线优先，离线的电脑是 `offline`，`roots` 也可能为空（契约：空 `roots` 只和 `failed` 或 `offline` 一起）。这时实时列表、预览、读取和保存勾选（含试算）、立即备份、时间点列表和历史接口都返回 `host_refused`（422）和同一句说明，页面服务在同一个入口（`Service._known_root`）先拒绝，不去问宿主机，勾选也不入队（审查 st3r T2；时间点列表按主管裁决 st3r N9 一并拒绝）；宿主机的 code-vault-live 和 intake 同样拒绝。第一轮连上电脑之后就有了根目录。根目录要通过 `validate_vault_root` 才算知道（审查 st3rr U5：加入记录里的空字符串曾让历史照常返回）：两边都只用 `common.source_root` 这一个判断；加入记录里有根目录但不合法时按不知道处理，不拿上一轮的顶替，按说明重新加入时 intake 从同步容器的 sync.json 重写这份记录；迁移遇到它停下并说明原因。

### 7.2 vault_web ↔ gate

沿用 A 版 `vault_web/gate.py` 的请求格式（具体帧格式待实施时核对）。新增 `live_ls`、`live_preview`、`selection_get`；`selection_put` 走现有队列（`kind:"selection"`）。队列只接受 `selection`、`backup_now`、`join`（A 版的 `config` 已删除）。

### 7.3 gate ↔ code-vault-live

Unix 套接字 `root:cvgate 0660`，不挂进网页容器。请求和响应各一行 JSON：`{"v":1,"verb":"ls|preview","source","root_index","rel","cursor"}`。容器编号和根目录由 live 自己从 `snap.json` 与 `sources/<n>.json` 读取，不信任调用方。

### 7.4 code-vault-live ↔ 同步容器

`pct exec <ctid> -- env -i PATH=… runuser -u vb-<n> -- /usr/local/bin/code-vault-sync browse --source <n> --verb ls --root-index 0 --rel <rel> [--cursor N]`。`rel` 作为单独的 argv 传入，不经过 shell；规范形从标准输入传入。退出码：0 成功；3 业务错误（stdout 中带错误码）；其他值一律按 `invalid` 处理。

### 7.5 同步容器 ↔ 电脑（第一期电脑端不变）

| 容器账号 | 密钥 | 电脑上的强制命令 | 用途 |
|---|---|---|---|
| `vs-<n>` | `pull_key` | `rrsync -ro <root>` | 拉取（现有） |
| `vs-<n>` | `report_key` | `zfs-vault-agent` | 取配置、回传（现有） |
| `vb-<n>`（UID 不同） | `pull_key` 的副本（`0600`，`/var/lib/code-vault-browse/<n>/`） | 同一行 `rrsync -ro <root>` | 浏览 |

`known_hosts` 也复制一份。install.sh 和 verify.sh 核对两份密钥的指纹一致。

---

## 8. 可诊断性

1. **原因码（第一期）**：common 中的 `SYNC_ERROR_CODES` 包括 `host_settings_invalid, config_auth, config_identity, config_invalid_no_cache, mirror_prep, mirror_boundary, unexpected_exception, rsync_auth, rsync_unreachable, agent_failed`。容器在每条 `errors` 前加 `[code]`。宿主机在 rc≠0 时仍按失败处理（Ruling #4 不变）；如果 stdout 能通过 `validate_sync_result`，就取第一个原因码，写成 `container sync failed (exit code 1): <code>`，再由 `reason_zh` 翻译成中文。这仍是报告 v3 的字符串，内容来自固定模板，不含文件名、文件内容和密钥。f3d0b72 的电脑端会原样显示这个字符串。
2. **verify.sh（第一期）**：用绝对时间窗口打印宿主机日志（`-t code-vault-snap -t code-vault-intake -t code-vault-live`）和容器日志（`pct exec <ctid> -- journalctl -t code-vault-sync`）中的 ERROR/WARN 最后 20 行；打印前把 `ssh-(ed25519|rsa) [A-Za-z0-9+/=]+` 替换成 `<key>`。
3. **页面**：左栏显示上一轮原因码的中文。
4. **第二期**：`code-vault-snap diagnose --source <n>`（逐项只读自检）。

---

## 9. 迁移与回退（非阻断 7）

前提不变：不执行 `zfs destroy/release/rollback/set`，不改保留设置。

**能“只换程序”回退的前提（非阻断 7，实施时逐条有测试守住）**：
1. **只新增键，已有键的类型不变**，例如 `last_host_request_nonce`、`unit_filter_sigs`、`unit_sig_settling`、`applied_revision`。f3d0b72 读同步状态时只检查已知字段的类型，不拒绝未知的键（F:code-vault-sync:334 起的 `load_sync_state`）。
2. **`last_valid_vault_config` 只保存电脑配置**，不保存合并后的 PVE 设置。A 版就是在合并（A:1152）之前写入的（A:code-vault-sync:1139），v2 保持不变。这样回退后，f3d0b72 的缓存回退得到的仍是电脑配置。
3. **宿主机的 `pending_report` 里永远不出现 `empty`**：由 `last_unit` 规则保证（§4.3），另有测试断言。
4. **生产佐证（主管已确认）**：A 版在生产上回退时，`rollback.sh --programs` 只换回了程序、没有恢复状态文件。之后 19:30、19:50、20:10 都是完整的三次连接，19:32 的报告是 backed_up。这就是 f3d0b72 能读 A 版写过的状态的实际证据。v2 只在此基础上再加键。

| 步骤 | 位置 | 操作 | 检查点 |
|---|---|---|---|
| 1 | PVE | `bash deploy/pve/install.sh`：暂停定时器 → 备份程序、`snap.json`、`sync.json`、状态文件（只备份，回退默认不用）和时间点清单 → 升级宿主机和容器的程序 → 建网页容器和 live 服务 → 在容器中建 `vb-desktop` 并复制密钥 → 写 `sources/desktop.json`（取自 `sync.json` 的根）→ 用容器 `sync-state.json` 中的 `last_valid_vault_config` 生成勾选 revision=1（目录、排除、全局三项与现状完全相同）→ 用 `vb-desktop` 浏览根目录一次，确认可用 → 重新启用定时器 | 时间点数量 ≥ 31 |
| 2 | 页面 | 「立即备份」 | 新时间点、状态正常；原有 31 个都还在；`applied_revision=1` |

**电脑端的备份程序不需要任何操作。** 本机页面（127.0.0.1:4330）的保险库目录区域在第一期改为**无条件只读**，并链接到 PVE 页面，不依赖 vault-managed 标记文件（主管决定）。本机页面直接从仓库运行，由主管 `git pull` 后重启用户服务（`systemctl --user restart snapshot-ui.service`）即可，不需要 sudo，也不动备份程序。

> 实现和下面这段设计有几处不同，以 `docs/pve-deploy.md`「回退」一节和 `rollback.sh` 为准：参数是 `--programs`，不核对「只增不减」，不跑一轮，定时器恢复成回退前的状态（用户 2026-12-14 定，见 `after-cb0fc1b.md`）。

**回退**：`bash deploy/pve/rollback.sh --to-baseline`：暂停定时器 → 停用 live、intake、gate，关闭网页容器（不销毁）→ **只把宿主机和容器的程序换回 f3d0b72**，状态文件不动（避免 host_seq 倒退）→ 删除 `vb-desktop` 的密钥副本 → 核对时间点只增不减 → **打印「PVE 勾选与电脑配置的差异」**（多出或缺少的目录、exclude、keep_env、respect_gitignore，以及单元的 include 和 exclude）→ 启用定时器并跑一轮。
- **快照自动挂载**：f3d0b72 拒绝镜像根下的任何挂载，包括 ZFS 的快照自动挂载。回退时先停 gate，再卸载各镜像数据集 `.zfs/snapshot/` 下的自动挂载（或等 `zfs_expire_snapshot`，默认 300 秒）后再跑那一轮；否则最近 5 分钟内浏览过历史的电脑，这一轮会以 `nested mountpoint` 失败（不删快照，下一轮自愈）。rollback.sh 待按此修改（子任务 5）。
- 为什么要打印差异：回退后，电脑配置中的目录类键重新生效。v2 期间在 PVE 上新加的目录、单个文件和排除**会悄悄停止生效**，需要用户对照差异，在本机页面上重新设置。
- 本机页面：主管让本机页面回到 f3d0b72 版本并重启用户服务，本机页面就恢复可编辑。这是仓库文件，不是备份程序。
- v2 期间新加入的电脑：f3d0b72 不认识空目录列表，这些电脑回退后会安全失败（不删快照）。rollback.sh 列出这些电脑。
**备用方案**（只在演练中发现 f3d0b72 读不懂 v2 新增的键时使用）：恢复安装时备份的状态文件，前提是演练证明“状态倒退后 f3d0b72 读取数据集高水位能正常继续，并且不删除快照”。有了上面的生产佐证，预计用不上。

---

## 10. 测试计划（门禁 ≤ 300 秒，非阻断 10）

| 层 | 内容 | 谁运行 | 预算 |
|---|---|---|---|
| 快检 | common：canonical_selection 的往返和各种操作（§4.3 每一行一个用例）、`rsync_literal`（§4.2 的用例清单，先做纯函数部分）、三态、越界路径、敏感文件名单、原因码；vault_web 接口列表是封闭的；live 和 gate 的动作校验；intake 认领同名电脑 | 执行者，`pytest -q -m "not e2e and not zfs and not integ"` | ≤ 60 秒 |
| 集成 | `test_rejoin_then_round`（§6.1 的 a–f，a–c 使用 f3d0b72 agent）；浏览链路使用真实 rsync 和 rrsync 垫片：单层、`-l` 链接目标、`link_out` → 退出码 12 → `outside_root`/`is_link`、`-vv` 原因（去掉限定路径的规则；**分类调用只用原有规则，include 模式下未包含、也没命中规则的顶层项判为 `check:none`**，§2.2）、.gitignore 从父目录继承、敏感文件不取内容、预览大小判断；`rsync_literal` 的真实 rsync 用例；include 模式下 `- /*` 与 keep_env、dir-merge 的关系；**`nested_unit` 被拒，以及只有直接子项时的合并**（合并前后备份内容的差异 = 只多了 P 的 .gitignore 作用的部分）；**重新勾选已排除的 X 触发 `max_delete` 时，原因带「由勾选变更引起」，且 `--max-delete` 不变**；include 模式单文件被删时的文案；`--stats` 得到的单元总量；**B3a 往返测试**（§4.2）；**B3b 分类测试**：include 模式单元下，gitignore 命中的 `build/`、`sub.log` 和内置排除的 `node_modules/` 都判为 `blocked`，不能是 `pattern /*`（复现 D2 和 D3）；已在 include 里的 `node_modules/` 判为 `check:all` 并附上规则（D4） | 执行者，非 root | ≤ 120 秒 |
| 浏览器 | Playwright 无头 Chromium（**不启动** Xvfb），连接假 gate：浏览、勾选、保存（先 dry_run 再提示）、离线、`busy`、敏感文件、§5 的 12 项显示；本机页面 4330 的保险库区域只读并带链接 | 执行者 | ≤ 50 秒 |
| 真实 ZFS | `tests/zfs_it.sh` 扩展：取消勾选后子树和文件保留在镜像中；基线签名变化时不误报；include 模式下的合并；回退演练（v2 跑 3 轮 → 只换回 f3d0b72 程序 → 再跑 1 轮 → 快照只增不减，host_seq 递增）。**需要 root，由主管运行** `sudo bash tests/zfs_it.sh` | 主管 | ≤ 70 秒 |

完整门禁合计 ≤ 300 秒。

**rsync 行为的验证范围**：include 模式下 `- /*` 与 keep_env 的关系、`--list-only -l` 经过 rrsync、`-vv` 的 hiding 行、转义、`unsafe arg`，已由审查员用 rrsync 垫片验证（E1、T1b、D1–D4）。**限定条件：只在本机 rsync 3.5.2 加假 ssh 上验证过。** 其他电脑由 join 预检把关（rrsync 带 `unsafe arg` 检查、`-ro` 隐含 `-no-lock`）；容器里 rsync 客户端的版本由 install.sh 记录，verify.sh 打印出来。
只能在真实 PVE 上验证的：`pct exec` 的标准输入转发；live 的 systemd 限制；`vb-<n>` 的 UID 映射和 tmpfs；gate 套接字经过只读挂载后能否连上；真实 sshd 下复制的密钥能否同时用于浏览和拉取。

---

## 11. 分期、分工与工作量

**第一期范围**：单根；实时浏览和预览（敏感文件只显示信息）；单元式三态勾选，含单个文件（根目录下的文件除外；会形成多层 include 的勾选返回 `nested_unit`），重新勾选即删除排除，全局三项以 PVE 为准；保存后下一轮生效（revision 和 applied_revision，带 dry_run 提示）；已勾选项的大小（单元用 `--stats`，include 项遍历）；「已停止同步，保留最后版本」标记；已用和配额提醒；历史浏览和找回（A 版）；原因码和 verify.sh 日志；本机页面 4330 的保险库区域只读；迁移（电脑端备份程序零操作）和只换程序的回退（打印差异）；修复 uninstall 和那条测试。

| 序 | 工作 | 负责 | 依赖 | 天 |
|---|---|---|---|---|
| 0 | 技术验证：**已由审查员完成**（E1、T1b、D1–D4），实施时把这些实验固化成集成测试（计入第 6 项） | — | — | 0 |
| 1 | common：规范形（含 `nested_unit` 和直接子项合并）、`rsync_literal`、`covered`、各类校验、原因码、notices；§7 的夹具 | 后端 | 0 | 2 |
| 2 | 前端按夹具接线模板 A，含 §5 的 12 项显示调整和 dry_run 提示 | 前端 | 1 的夹具 | 3.5，与 3–5 并行 |
| 2b | **本机页面 4330 的保险库区域改为无条件只读，并链接到 PVE 页面**（`web/app.js` 等仓库文件；由主管 `git pull` 后重启用户服务，不需要 sudo） | 前端 | — | 0.5 |
| 3 | 容器：browse（分类调用只用原有规则，§2.2）、include 模式、基线签名和 settling 标注、`--stats` 总量和 include 项遍历、include 文案、原因码、合并修复 | 后端 | 1 | 2.5 |
| 4 | 宿主机：live 服务、gate 转发和 sync_state、snap 提取原因码、发布已用和配额 | 后端 | 1 | 1.5 |
| 5 | intake（认领、selection 含 dry_run、vb 账号）、install/verify/rollback（含差异打印）、join 预检和 uninstall 修复 | 后端 | 1 | 2 |
| 6 | `test_rejoin_then_round`（f3d0b72 agent）、集成测试、zfs_it 扩展、回退演练 | 后端（zfs_it 由主管运行） | 3–5 | 1.5 |
| 7 | 联调、Playwright、审查 | 全体 | 2–6 | 1.5 |

**工作量变化**：第 4 版后端约 **9.5 天**（加联调 1.5 天），比第 3 版少 0.5 天：技术验证已由审查员完成；B3a、B3b 的修法是减法，分类少了一条规则，规范形也不再存转义后的字符串，不增加工作量。前端约 **4.5 天**，不变（新增的提示和“离线只允许取消勾选”在第 2 项范围内）。**第二期**：多根和根目录下的文件（3.5 天）、多层 include（1 天，写法见 §4.1）、size_index 子文件夹大小（1 天）、`diagnose`（0.5 天）、vault_web 令牌桶（0.5 天）、镜像中已停止同步内容的清理（由用户决定）、B 方案的时间线（前端）。

涉及文件：`system/{code_vault_common.py, code-vault-sync, code-vault-snap, code-vault-gate, code-vault-intake, code-vault-live(新)}`，`vault_web/{server,service,gate}.py`，`deploy/pc/{join,uninstall}.py`，`deploy/pve/{install,verify,rollback}.sh`，`deploy/pve/code-vault-live.{socket,service}`，`tests/{test_vault_selection,test_vault_live,test_rejoin_then_round}.py`，`tests/zfs_it.sh`；前端另有 `web/pve/`（模板 A）和本机页面 `web/app.js`、`snapshot_ui/` 中保险库区域的只读改动。

---

## 12. 决定记录

| # | 问题 | 决定 |
|---|---|---|
| 1 | 多根目录 | **已定（主管）**：第一期单根（desktop 为 `/data`），契约写成列表，多根放第二期 |
| 2 | 未勾选文件夹的大小 | **已定（用户，ppwiki 决策 #15）**：已勾选的文件夹显示上一轮备份时统计的大小；未勾选的显示「—」；保存后下一轮补上；不做按需「计算大小」。显示调整见 §5 |
| 3 | 在已排除的项里重新勾选 | **已定（主管）**：A，重新勾选 = 删掉那条排除（§4.3） |
| 4 | 不预览内容的名单 | **已定（主管）**：`.env`、`.env.*`、`*.pem`、`*.key`、`id_rsa*`、`id_ed25519*`、`*.p12`、`.netrc`、`.pgpass`、`.git-credentials`、`.npmrc`、`.pypirc`、`*.kdbx`、`credentials*.json`，写死在 common 中，页面上不能修改 |
| 5 | 每次点文件夹 1～3 秒 | **已定（主管）**：第一期接受，不做长连接 |
| 6 | 浏览用的密钥 | **已定（主管）**：复用拉取私钥的副本，电脑端不新增授权；代价是不能单独吊销 |
| 7 | 全局三项的权威来源 | **已定（主管）**：第一期以 PVE 为准 |
| 8 | 已勾选项的大小 | **已定（主管）**：第一期只统计已勾选这一层；单元总量用 `--stats`，只有 include 项遍历（§5） |
| 9 | 删除最后一个勾选单元 | **已定（主管）**：第一期不允许，页面写明「至少保留一项」 |
| 10 | 取消勾选的内容留在最新镜像中 | **已定（主管）**：保留；页面显示已用和配额，接近上限时提醒；清理功能放第二期，由用户决定（§4.4） |
| 11 | 本机页面 4330 | **已定（主管）**：第一期保险库区域无条件只读并链接到 PVE 页面，记入前端分工（§11 第 2b 项） |
| 12 | 嵌套单元的勾选 | **已定（主管）**：第一期返回 `nested_unit`，提示「请勾选上层文件夹」；多层 include 放第二期，禁止使用 `***`（§4.1、§4.3） |
| 16 | 勾选何时算已生效（ppwiki 决策 #16，主管修订） | 本轮按这个勾选同步过、而且快照已拍并已加 hold（报告 `backed_up` 或 `partial`）才推进 `applied_revision`；`failed`、没有快照、快照没加 hold 都不推进，保留上次的版本。理由：没有权限的项允许勾选、以 partial 呈现（§2.1），partial 不推进的话含一个读不了的文件的目录会永远「待生效」；部分失败的原因由报告和页面另外显示 |
| 17 | 敏感文件实时与历史一致（ppwiki 决策 #17） | 实时和历史都不预览、不经浏览器下载；找回命令照常可以恢复（§2.3） |
| 18 | 取消勾选与 keep_env 谁优先（ppwiki 决策 #18） | 用户显式取消勾选优先于 keep_env；keep_env 仍优先于全局排除和 .gitignore（§4.2、§2.2） |

## 未验证项

- rsync 行为已在本机 rsync 3.5.2 加假 ssh 上验证；其他 rsync 版本没有验证，由 join 预检把关（§10）。
- 迁移失败的真实原因，需要 §6.1 的两条只读命令确认；分支 a–f 还没写成测试。
- f3d0b72 能读 A 版写过的状态，已有生产佐证（§9 前提 4）。v2 **新增**的键是否被 f3d0b72 宿主机容忍，仍需回退演练。
- `--stats` 中 `Number of files … (reg: N)` 的格式在电脑端 rsync 版本之间是否一致（rsync 3.1 以上才有这种格式），实施时以容器内的 rsync 为准（客户端负责打印统计）。
- A 版 `vault_web/gate.py` 的帧格式还没核对。
- 只能在真实 PVE 上验证的项见 §10。
