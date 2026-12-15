# 保险库页面（PVE）的截图

这些截图是 `web/pve/` 这套页面在无头 Chromium 里的实际样子，不是设计稿。布局来自选定的模板 D（`docs/v2-handover/templates/`）：
顶栏是电脑、两个页签「浏览」「备份范围」、「立即备份」；下面一行是状态。手机上页签在顶栏下方，三栏变成逐层进入。
第一期（ppwiki #37）只做了新界面和文件夹的更改记录；恢复回原处、撤回、多目录、设置页等在第二期。

桌面截图是 1440×900，手机截图是 390×844。

| 截图 | 内容 |
| --- | --- |
| `v2-desktop-browse-folder.png` | 浏览：左栏是这台电脑的备份项（取路径最后一段作名字）和目录树，中间是文件表、面包屑和电脑上的真实路径，右栏是这个文件夹（含子文件夹）的更改记录，按轮次列出新增、修改、删除、改名，每条可以恢复。记录来自相邻两个时间点的 `zfs diff`（`GET /api/history`），已有的时间点都能看；算不出来的一轮标「无法列出明细」，不当作没有改动 |
| `v2-desktop-file-versions.png` | 点一个文件：预览和这个文件在各个时间点的版本。`.env` 一类敏感文件不预览、不下载，照样可以恢复 |
| `v2-desktop-restore-dialog.png` | 恢复：另存一份到 `/data/restore/<时间点>/<原路径>`，不覆盖电脑上现有的文件；给出在电脑上运行的一次性命令和有效期。从看到文件到拿到命令点两次 |
| `v2-desktop-scope.png`、`v2-desktop-scope-dirty.png` | 备份范围：上面是备份项，中间是电脑上现在的文件和三态勾选，右边是只读的全局规则；改了以后底栏显示差异和「保存」。保存先试算、再确认，PVE 没有及时答复时凭提交编号问结果，离线时只能取消勾选，和改版前相同 |
| `v2-phone-browse.png`、`v2-phone-history.png`、`v2-phone-file.png`、`v2-phone-scope.png` | 手机：浏览、更改记录、文件、备份范围 |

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

`tests/pve_page_logic.js` 用 node 检查页面里的纯函数（`node tests/pve_page_logic.js web/pve/logic.js tests/fixtures/pve_api`）：勾选三态、大小一栏、底栏汇总、配额提示、勾选的变换
（每一对试算和正式保存的样例，都必须正好是页面点击后发出的请求体）和草稿与已保存勾选的实际差别。

截图只用来对照版式，页面行为以测试为准。
