# 保险库页面（web/pve/app.js）异步入口清单

目的：页面上每一个异步请求都按同一套规则采用回答（复审 st3rr U1–U4、N10–N12，复审 st3rrr V1–V3、N13–N16）。
行号是 `cb0fc1b`（第 20 轮）时 `web/pve/app.js` 里的位置；之后改过的地方（规则 3、7、10，入口 5、15、23）写的是函数名。测试文件简称：P = `tests/test_pve_page.py`，S = `tests/test_pve_page_save.py`，A = `tests/test_pve_page_async.py`。
第 19 轮的清单留在 `.pp/gate/r19-async-inventory.md`，本表替代它。

## 统一规则

| 规则 | 做法 | 代码 |
| --- | --- | --- |
| 1 请求令牌 | `ticket(target)` = {电脑, 打开版本号 gen, 根目录, 页面基线修订号, 目标, 序号}。回答和错误都要 `current(t)`：电脑和 gen 对得上，有目标的还要是这个目标最新的一次请求。`openPc` 每次 gen 加一（根目录只在 `openPc` 里变）。预览和版本另外比 `sameView`（还是现在看着的那一项） | 453–460, 427 |
| 2 目标序号 | 每个目录列表（键 = 电脑 + 实时或时间点 + 路径，含分页）、`'preview'`、`'versions'` 各自一个递增序号（`latest`）；同一目标又发了请求，旧回答（成功或出错）不用 | 453–460, 721, 760, 790 |
| 3 列表盖戳 | 列表（含正在读的占位、分页追加）记下发出时的 {根目录, 基线修订号, 已生效修订号}（已生效修订号取总览的 `applied_revision`：一轮备份让新勾选生效后，「已停止同步」的标注会变）。`applyOverview` 发现已生效修订号变了就 `refresh()`，没变不重读。`listOf` 只给戳和现在一致的列表，旧戳当作没有：不显示、不拿它的三态、树里不展开它；`refresh()` 重读看得见的、没有或戳旧了的列表（切回实时、换时间点、离线切到时间点、勾选换版、保存成功都调它），展开目录时同样检查；旧戳的列表不能接着读下一页，从头读 | `fresh`、`listOf`、`refresh`、`load`、`applyOverview` |
| 4 总览按顺序 | 每次总览带自增序号，比已采用的旧的回答（成功或失败）丢掉，不会 `openPc` | 568–582 |
| 5 读勾选加锁 | 所有勾选读取走 `readSelection(why)`，同一时间一个；读的时候 `busy()`：复选框、取消勾选、撤销、保存、刷新都不可用；读不到（含 50 秒超时）时草稿和按钮不动 | 584–622 |
| 6 基线变化 | 总览修订号大于页面基线：没有本地改动时每个新修订号自动读一次；有改动或自动读失败时提示条「PVE 上的勾选已更新」+「重新载入勾选」，保存仍按旧修订号由 PVE 报冲突。第一次读完勾选时也和已采用的总览核对（N16） | 620, 626–638 |
| 7 待确认记录 | `S.submitted` 按电脑各记一份：{根目录, 基准修订号, 提交的规范形, PVE 给这次提交的编号 `id`}。不随 `openPc` 清除（换电脑再回来、同一根目录照样等）；读勾选时记录的根目录和现在不同：作废并提示，不当作新根目录的草稿（V3）；读到的修订号不是提交时的那一版：记录作废，按 PVE 上的显示，并说「已保存」或「和提交的不一样」。`submitted()` 只认：打开着这台电脑、同一根目录、勾选还是提交时的那一版、草稿还是提交的那份、有编号 | `readSelection`、`doSave`、`submitted` |
| 10 提交的结果 | `settle(manual)` 凭编号问 `GET /api/selection/result`。什么时候问：每次采用总览之后、每次读到的勾选还是原来那一版之后、点「刷新」读完之后；每次都问，不管上一次问的有没有答回来（回答的先后不定：先到的确定结果生效，之后到的发现这次提交已经有了结论，不再用）。回答 200 就是确定的状态：`pending` 继续等；`saved` 读一次勾选（规则 7 核对、提示）；`refused` 和 `unknown` 作废记录、草稿留着、说明原因（冲突是冲突框）。问不到（别的状态码、没有回答）不算结果，继续等。**读勾选期间不问，问到的也不用**（`S.reading`）：读完会再问一次，草稿只由读到的勾选和那时还在的记录决定，不会出现「说了未保存、草稿却被读到的勾选换掉」 | `settle`、`saveRefused` |
| 8 保存流程绑定 | 第一次冻结时 `flow.t = ticket()`，每一步 `alive(flow)`；`openPc` 调 `dropSave` 关确认框、作废流程 | 832–937 |
| 9 请求超时 | `api()` 每个请求最多 50 秒（页面服务等宿主机最多 43 秒 = common `LIVE_WEB_SECONDS`），超时 `ApiError(0, 'timeout', …)`，按失败处理（N14） | 509–531 |

## 入口清单

| # | 异步调用（触发处） | 请求 | 令牌检查 | 目标序号 | 成功时 | 失败时 | 覆盖的测试 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `loadOverview`（启动、30 秒轮询、保存后、读到新一版勾选后、添加电脑关闭/完成） | GET /api/overview | 总览自己的序号（规则 4） | 总览序号 `ovSent/ovTaken` | `applyOverview`：电脑消失或根目录变了 → `openPc`；离线 → `goHistory`；`noteBase` | 旧的丢弃；新的提示原话 | A `test_an_older_overview_answer_is_dropped`；P `test_a_root_that_comes_and_goes_while_the_page_stays_open` |
| 2 | `loadOverview(quiet)`，`submitCheck` 正式提交前复核 | GET /api/overview | 规则 4，之后 `alive(flow)` | 同 1 | 同 1；离线且扩大 → 离线说明框 | 「未保存：读不到电脑现在的状态」 | S `test_going_offline_after_the_dry_run_is_checked_before_saving`；A `test_a_save_is_dropped_when_the_root_changes[real save sent]` |
| 3 | `readSelection('open')`（`openPc`） | GET /api/selection | `current(t)`（电脑、gen）；加锁 | 无（同一时间只有一个读取，`S.reading`） | 换上 PVE 的勾选；同根目录、修订号还是提交时的 → 继续等；根目录不同的待确认记录作废；和已采用的总览核对（N16） | 「读不到勾选：…」提示条 | A `test_a_submission_is_not_waited_for_on_a_new_root`、`test_a_newer_revision_seen_before_the_first_read_is_followed`、`test_a_submission_is_still_waited_for_after_switching_back` |
| 4 | `readSelection('reload')`（冲突框、提示条的「重新载入勾选」） | GET /api/selection | 同 3 | 无 | 换上 PVE 的；换版 → `refresh()`、读总览 | 草稿和按钮保持，提示「读不到勾选：…」（含 50 秒超时） | A `test_reloading_after_a_conflict_locks_the_ticks[answered/refused]`、`test_a_selection_read_pve_does_not_answer_gives_up_after_50_seconds` |
| 5 | `readSelection('recheck')`（待确认时「刷新」） | GET /api/selection，读完再问结果（入口 23） | 同 3 | 无 | 修订号还是提交时的：草稿仍是提交的那份，接着 `settle(true)`；否则换上 PVE 的并说「已保存」或「和提交的不一样」 | 同 4 | A `test_a_refresh_locks_the_ticks_until_pve_answers[…]`、`test_a_save_accepted_but_not_confirmed_is_not_called_unsaved` |
| 6 | `readSelection('follow')`（`followBase`：总览、第一次读完、撤销、改回基线） | GET /api/selection | 同 3；每个新修订号自动一次 | 无 | 换上 PVE 的；换版 → `refresh()` | 草稿不动，提示条给「重新载入勾选」 | A `test_a_newer_selection_on_pve_is_followed[…]`、`test_a_selection_read_on_a_time_point_does_not_keep_the_old_ticks[…]` |
| 7 | `loadSnaps`（`openPc`、`retrySnaps`） | GET /api/snapshots | `current(t)` | 无（打开时一次，重试按钮只在出错后出现） | 时间点列表 | 「读不到时间点」+ 重试 | A `test_late_answers_from_before_opening_again_are_dropped`；P `test_time_points_error_offers_a_retry` |
| 8 | `retrySnaps` | 同 7 | `current(t)`，读完再核对 | 无 | 选最新时间点、`refresh()` | 同 7 | P `test_time_points_error_offers_a_retry` |
| 9 | `load(path, more)`（打开目录、展开、再加载 200 项、重试、`refresh`） | GET /api/live/ls、GET /api/ls | `current(t)`；列表盖戳（规则 3） | 有：键 = 电脑 + 实时或时间点 + 路径，分页和整份共用 | 写入列表，戳 = 发出时的根目录和基线修订号 | 实时且 offline → 离线、`goHistory`；其余显示错误（只在是最新请求时） | A `test_an_older_listing_does_not_come_back_over_a_newer_selection[listing/error]`、`test_a_selection_read_on_a_time_point_does_not_keep_the_old_ticks[…]`；P `test_a_late_page_is_not_added_to_a_newer_listing`、`test_the_incomplete_note_stays_when_more_is_loaded` |
| 10 | `openFile`（点文件、切换视图、离线切到时间点） | GET /api/live/preview、GET /api/preview | `current(t)` + `sameView` | 有：`'preview'` | 显示预览；历史里再读版本 | 实时且 offline → `goHistory`；其余显示错误 | P `test_the_newest_preview_and_versions_of_a_file_opened_again_are_kept`、`test_a_late_preview_of_another_computer_is_dropped`；A `test_late_answers_from_before_opening_again_are_dropped` |
| 11 | `loadVersions`（历史预览后、重试） | GET /api/versions | `current(t)` + `sameView` | 有：`'versions'` | 版本列表 | 错误和重试 | P `test_the_newest_preview_and_versions_of_a_file_opened_again_are_kept`、`test_versions_error_offers_a_retry`；A `test_late_versions_from_before_opening_again_are_dropped` |
| 12 | `save` → `dryRun`（第一次试算） | POST /api/selection（dry_run） | `alive(flow)`（流程令牌 `flow.t`） | 无（同一时间只有一个保存流程，`S.freeze`） | 和草稿相同 → 确认或直接保存；不同 → 再试算 | 流程还活着时：冲突框、「未保存：…」 | S `test_save_refused`；A `test_a_save_is_dropped_when_the_root_changes[dry run held]` |
| 13 | `save` → `dryRun`（PVE 整理后再试算） | 同 12 | `alive(flow)` | 无 | 两次一致 → 确认框 | 同 12 | S `test_the_server_selection_is_what_is_saved`、`test_a_save_pve_tidied_after_the_dry_run_says_so` |
| 14 | `confirmSave` 的「保存」 | （转 15） | `openPc` 时 `dropSave` 关掉确认框 | 无 | — | — | A `test_a_save_is_dropped_when_the_root_changes[dialog open]` |
| 15 | `doSave` → 正式保存 | POST /api/selection | 复核后 `alive(flow)`；发出后 `flow.posted` | 无 | 活着时换上 PVE 保存的、`refresh()`、读总览 | 202（带 `request_id`）：活着时记下待确认记录（规则 7），提示 PVE 的原话，读总览；没有回答（状态 0：超时、断网）：不说「未保存」，活着时记一份没有编号的记录、读一次勾选（`readSelection('unanswered')`），PVE 已经是新的一版就按规则 7 提示，还是原来那一版就留着草稿、照实说不确定；其他：活着时冲突框/「未保存」，否则只提示 | A `test_a_save_is_dropped_when_the_root_changes[real save sent]`、`test_a_save_accepted_but_not_confirmed_is_not_called_unsaved`；A `test_a_save_whose_answer_never_comes_is_not_called_unsaved[…]` |
| 16 | `restoreDialog`（找回命令） | POST /api/restore-command | `current(t)`：不对就不弹框、不提示 | 无（结果是一个对话框，旧令牌直接丢） | 弹出命令框 | 令牌对得上时提示原话 | A `test_late_versions_from_before_opening_again_are_dropped`；P `test_dialog_keyboard` |
| 17 | `backupNow`（提示条「立即重试/立即备份」、底栏「立即备份」） | POST /api/backup-now | 不检查：用户的操作，结果只提示、不改页面；提示写明发起请求的电脑（N15） | 无 | 「电脑名：PVE 的话」 | 「电脑名：原话」（202 不算错误） | P `test_backup_now_says_which_computer`、`test_backup_now_from_a_time_point`、`test_nothing_selected_offers_no_backup` |
| 18 | `start`、登录、`logout` | GET /api/session、POST /api/login、POST /api/logout | 不属于任何电脑 | 无 | 进入页面/登录框 | 登录框显示原因 | P `test_real_login_and_time_points` |
| 19 | 添加电脑：生成命令、2 秒轮询、确认指纹、取消 | POST /api/join、GET /api/join、POST /api/join/confirm、POST /api/join/cancel | 不属于已打开的电脑；轮询按加入码核对 | 无 | 更新向导；完成后读总览 | 向导里显示原因 | P `test_add_computer_wizard_end_to_end`、`test_rejoin_same_computer` |
| 20 | 下载这个版本（预览栏的下载按钮，`pv:dl`，1306） | GET /api/file（浏览器导航下载，不经 `api()`） | 不需要：是一个链接，由浏览器自己下载，页面不读回答、不改任何状态；链接的参数在渲染时取当前的电脑、时间点和文件 | 无 | 浏览器保存文件 | 浏览器显示下载失败 | 没有页面测试（e2e 和服务的测试覆盖 /api/file） |
| 21 | 历史图片预览（`<img src>`，1331） | GET /api/file?inline=1（浏览器加载图片，不经 `api()`） | 不需要：图片元素属于当前渲染，换了文件或电脑后整页重绘，旧元素和它的加载一起丢掉；页面不读回答 | 无 | 显示图片 | 浏览器显示坏图 | P `test_sensitive_files_are_not_opened_in_history`（时间点里的 logo.png） |
| 22 | 复制命令（`copyText`，1451） | 剪贴板（不是网络请求） | 不需要：用户的操作，结果只是「已复制」或「没能复制」的提示，不改页面状态 | 无 | 提示已复制 | 提示手动复制 | 没有页面测试点「复制」（无头浏览器不给剪贴板权限）；命令框本身见 P `test_dialog_keyboard` |
| 23 | `settle(manual)`（采用总览后、读勾选后、「刷新」） | GET /api/selection/result?id= | `current(t)`，还要 `submitted()` 仍是发问时的那份记录、没有在读勾选 | 无（同一份记录可以同时问出去几次：先到的确定结果生效，其余的被前一栏的条件挡掉） | 规则 10 | 不算结果，继续等；`manual` 时提示「问不到这次提交的结果：…」 | A `test_a_save_accepted_but_not_finished_is_not_called_unsaved`、`test_what_became_of_a_pending_save_is_found_without_a_click[…]`、`test_a_question_still_unanswered_does_not_hold_up_the_next_one`、`test_each_computer_waits_for_its_own_submission` |

下载和图片走浏览器自己的连接，不受 `api()` 的 50 秒限制（服务端给文件流的期限是 600 秒，`vault_web/gate.py` 的 `open`）。

## cb0fc1b 之后

| 项 | 做法 | 测试 |
| --- | --- | --- |
| 202 之后被拒绝，页面分不出「拒绝」和「还没处理」 | 规则 10、入口 23：202 带编号，凭编号问结果 | A `test_what_became_of_a_pending_save_is_found_without_a_click[refused]`、`[unknown]` |
| 正式保存没等到回答就说「未保存」 | 入口 15：读一次勾选核对 | A `test_a_save_whose_answer_never_comes_is_not_called_unsaved[…]` |
| 列表的戳里没有已生效修订号 | 规则 3 | A `test_listings_are_read_again_when_a_round_applies_the_saved_selection` |
| 待确认记录只有一个位置，两台电脑会互相顶掉 | 规则 7：按电脑各记一份 | A `test_each_computer_waits_for_its_own_submission` |
| 被拒绝的结果在读勾选期间到达，草稿被读到的勾选换掉 | 规则 10：读勾选期间不问、问到的也不用 | A `test_a_refusal_that_comes_back_while_the_selection_is_read_keeps_the_draft` |
| 上一次问的结果还没答回来时，下一次该问的被跳过（本地第一次运行页面测试时发现） | 规则 10：每次都问，先到的确定结果生效 | A `test_a_question_still_unanswered_does_not_hold_up_the_next_one` |

## 非阻断项

| 项 | 做法 | 测试 |
| --- | --- | --- |
| N10 | `openPc` 结束时用 `showDir`（不改手机所在屏） | P `test_phone_stays_on_the_list_when_the_page_opens_a_computer_again` |
| N11 | `selection.items` 为 0 时不给「立即重试/立即备份」 | P `test_nothing_selected_offers_no_backup` |
| N12 | 没有时间点时 `closeFile()`，不发历史预览 | P `test_going_offline_without_time_points_asks_for_no_history_preview` |
| N13 | 预览、版本各自的目标序号（规则 2） | P `test_the_newest_preview_and_versions_of_a_file_opened_again_are_kept` |
| N14 | `api()` 50 秒超时（规则 9） | A `test_a_selection_read_pve_does_not_answer_gives_up_after_50_seconds` |
| N15 | 立即备份的提示带电脑名 | P `test_backup_now_says_which_computer` |
| N16 | `readSelection` 结束时 `noteBase(comp())` | A `test_a_newer_revision_seen_before_the_first_read_is_followed` |
