# 保险库页面（PVE）的截图

这些截图是 `web/pve/` 这套页面在无头 Chromium 里的实际样子，不是设计稿。布局来自选定的模板 A「三栏文件管理器」：
左栏是电脑和目录树，中间是文件表，右栏是预览，底栏是已选汇总和保存。手机上分成三屏：电脑 → 文件 → 预览。

桌面截图是 1440×900，手机截图是 390×844。

| 截图 | 内容 |
| --- | --- |
| `desktop-live-root.png` | 电脑上的实时文件：勾选三态、上一轮统计的大小、根目录下的文件不能单独勾选、没有读取权限、链接，底栏的已选汇总和保险库用量。第一期不预测时间：底栏只说上次成功备份的时间和这份勾选是否已经生效（按 `pending_revision`、`applied_revision`；这里修订 8 已保存、7 已生效），不在文件上方另加提示；悬停提示里是电脑上次报告的备份频率（电脑上的设置可能已经改了）。列表里的三态是 PVE 按某个根目录、某一版勾选算的：勾选换了一版（别处保存、自己保存、待确认的提交被处理），看得见的列表马上重读，重读完之前显示「正在读取」，不显示旧的三态；同一个文件夹、预览和版本只采用最新一次请求的回答 |
| `desktop-unsaved.png` | 重新勾选之前取消的文件夹后，底栏显示「未保存」 |
| `desktop-save-confirm.png` | 保存前先试算（dry_run），确认框里列出实际改变的备份范围和需要知道的提示；保存后在下一次成功备份时生效，不写时间 |
| `desktop-save-widened.png` | 草稿里已经有一条新增（勾选 restore），notes 又从 include 变成整个文件夹：按试算的 `widened` 逐处列出「备份范围有扩大」、按 `narrowed` 逐处列出「不再同步」，页面已经列出的同类行不重复；只要有扩大，保存前一定确认 |
| `desktop-save-operations.png` | 改动的条数只按 PVE 给出的变化位置（`widened`、`narrowed`）计；页面自己算出的操作（这里是勾选 README.md）另外列在「页面上的操作」里，不另计数。背景里 api、site 在草稿里已经合并进 work，不再是单元，大小显示「—」（不显示上一轮的统计）；work 成了单元，还没统计，显示「下一轮统计」 |
| `desktop-save-submitted.png` | 正式保存已经交给 PVE、但没等到结果（202 `accepted_pending`）：提示 PVE 的原话，不说「未保存」；草稿留着，底栏标成「已提交，正在等待 PVE 确认」。202 的回答带着这次提交的编号（`request_id`），页面凭它问结果（`GET /api/selection/result`）：每次采用总览之后自动问一次，点「刷新」也问。保存了就读一次勾选、提示「已保存」；被拒绝就提示原因（修订号冲突时是冲突确认框），PVE 上没有这次提交的记录就提示「未保存」，这两种草稿都留着；还没处理完就继续等。每台电脑各记各的提交。读勾选期间复选框、撤销和保存都不能用，也不问结果，读完再放开；换到别的电脑再回来，只要还是同一个根目录，就继续等；根目录变了，之前的提交不再等待，提示一句，按 PVE 上现在的勾选显示。正式保存连回答都没有等到（超时、断网）时同样不说「未保存」：页面读一次 PVE 上的勾选，和提交的一样就提示「已保存」 |
| `desktop-selection-moved.png`、`phone-selection-moved.png` | 总览说 PVE 上已经有新的一版勾选（别处保存的）。页面上没有改动时自动读一次、换上新的；这里还有没保存的改动时（桌面图）草稿留着，提示条说明改动是在旧的勾选上做的、保存时 PVE 会提示冲突，给「重新载入勾选」；自动读取没读到时（手机图）提示条同样给「重新载入勾选」，底栏不说旧的那份是否生效 |
| `desktop-save-tidied.png` | PVE 整理后的勾选和页面上的草稿不同：先说明，列出整理后的改动，保存的是整理后的勾选 |
| `desktop-switch-guard.png` | 有没保存的改动时切换电脑，先问一句 |
| `desktop-loading.png` | 打开文件夹时从电脑读取（1 到 3 秒） |
| `desktop-live-marks-incomplete.png`、`phone-live-marks-incomplete.png` | PVE 没能拿最新的时间点核对 /data/projects/old2（实时列表的 `history_complete` 为 false，样例 `live_ls__history_incomplete`）：列表照常，上方提示「已停止同步」的标注不完整；回到 projects（核对过）就没有这条提示。加载下一页后，只要有一页没核对完，提示就一直在 |
| `desktop-preview-text.png`、`desktop-preview-sensitive.png` | 文本预览；`.env` 一类只显示信息，不显示内容 |
| `desktop-history-sensitive.png` | 在时间点里重新打开 `.env`：同样只显示信息，没有下载，只有找回命令 |
| `desktop-error-timeout.png` | 读取超时，可以重试。页面自己的每个请求最多等 50 秒（页面服务等电脑最多 43 秒），超时同样按失败处理：读勾选的锁放开、草稿留着、可以重试 |
| `desktop-quota-stopped.png` | 保险库空间达到停止阈值、已停止备份（已有时间点不会被删除） |
| `desktop-root-unknown.png` | PVE 不知道这台电脑的根目录（总览 `roots` 为空、失败）：只显示 PVE 给的原因，不浏览、不勾选、不看时间点，没有「立即重试」「立即备份」（PVE 会拒绝），文件区提示用「添加电脑」重新加入（样例 `overview__root_unknown`）。页面开着时 PVE 知道了根目录（或者又不知道了），总览更新后页面自己重新打开这台电脑，不用刷新：手机停在原来那一屏，进行中的保存作废（确认框关掉，提示「未保存」），重新打开之前发出的读取回来后都不再采用 |
| `desktop-root-unknown-offline.png` | 同样不知道根目录，电脑又连不上：离线优先，只说离线的原因和最后在线时间，不提时间点和勾选；照样不浏览（真实服务，`test_vault_live_host` 那条链） |
| `desktop-offline-history.png` | 离线的电脑：查看最近的时间点，只能取消勾选；部分勾选的项点一下取消整项 |
| `desktop-offline-widens.png` | 离线时保存一份会扩大备份范围的草稿（include 变成整个文件夹、再取消一项）：按试算的 `widens` 拦下，并列出这次的全部改动：扩大的位置按 `widened`、不再同步的位置按 `narrowed` 逐条列出 |
| `desktop-history-preview.png` | 某个时间点的文件、预览和这个文件在各个时间点的版本；电脑在线时，时间点的底栏也有「立即备份」（离线、不知道根目录、还没有勾选任何内容时没有：PVE 会拒绝） |
| `desktop-restore-command.png` | 「找回命令」弹窗，有效期按回答里的 `expires` 算 |
| `desktop-wizard-command.png`、`desktop-wizard-fingerprint.png`、`desktop-wizard-done.png` | 「添加电脑」的三个阶段（用同名电脑 desktop 重新加入的样例：完成时说明 PVE 上保留着原来的勾选） |
| `phone-1-computers.png`、`phone-2-files.png`、`phone-3-unsaved.png`、`phone-4-preview.png` | 手机：电脑列表、文件、未保存的勾选、预览 |
| `phone-5-history.png` | 手机上看某个时间点：底栏有「找回这个文件夹」和「立即备份」 |

## 怎么生成的

```
python3 docs/pve-page/render.py
```

它运行 `tests/test_pve_page.py`（浏览、历史、预览、出错、登录、手机、添加电脑）、`tests/test_pve_page_save.py`（勾选、改动清单、离线、保存被拒）和 `tests/test_pve_page_async.py`（没等到结果的保存、迟到的回答、读勾选、列表什么时候重读），再把测试拍下的截图拷到这里。测试的做法：

- 页面是真实的 `web/pve/`，由真实的页面服务连同它的 CSP 一起提供，在无头 Chromium（Playwright）里打开。
- 契约（`vault_web/contract.py`）里的接口一律用 `tests/fixtures/pve_api/*.json` 的样例数据回答：GET 按查询参数、
  POST 按整个请求体逐字匹配，没有样例的请求让测试失败。页面发出的每个请求都用 `contract.validate_request` 检查，
  每个回答都用 `contract.validate_response` 检查。
- 有几个测试把接口转给真实的页面服务：真密码登录加真实时间点（历史浏览、版本、找回命令）、「添加电脑」（真的运行
  加入脚本），以及实时浏览那条真实链路（`test_vault_live_host` 的宿主机一侧，全部接口）。转过去的请求和真实服务的
  回答同样按契约检查。
- 浏览器的时钟固定在 2026-12-13 11:45 UTC，和样例数据的服务器时间（总览的 `now`）一致；页面的「今天」按服务器时间算。
  真实时间点里的文件是测试当时写下的，所以它们的修改时间会比这个时钟晚。

`tests/pve_page_logic.js` 用 node 检查页面里的纯函数：勾选三态、大小一栏、底栏汇总、配额提示、勾选的变换
（每一对试算和正式保存的样例，都必须正好是页面点击后发出的请求体）和草稿与已保存勾选的实际差别。

截图只用来对照版式，页面行为以测试为准。
