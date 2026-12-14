# 保险库页面（PVE）的截图

这些截图是 `web/pve/` 这套页面在无头 Chromium 里的实际样子，不是设计稿。布局来自选定的模板 A「三栏文件管理器」：
左栏是电脑和目录树，中间是文件表，右栏是预览，底栏是已选汇总和保存。手机上分成三屏：电脑 → 文件 → 预览。

桌面截图是 1440×900，手机截图是 390×844。

| 截图 | 内容 |
| --- | --- |
| `desktop-live-root.png` | 电脑上的实时文件：勾选三态、上一轮统计的大小、根目录下的文件不能单独勾选、没有读取权限、链接，底栏的已选汇总和保险库用量 |
| `desktop-unsaved.png` | 重新勾选之前取消的文件夹后，底栏显示「未保存」 |
| `desktop-save-confirm.png` | 保存前先试算（dry_run），确认框里列出改动和需要知道的提示 |
| `desktop-loading.png` | 打开文件夹时从电脑读取（1 到 3 秒） |
| `desktop-preview-text.png`、`desktop-preview-sensitive.png` | 文本预览；`.env` 一类只显示信息，不显示内容 |
| `desktop-error-timeout.png` | 读取超时，可以重试 |
| `desktop-quota-stopped.png` | 保险库空间已满、已停止备份（已有时间点不会被删除） |
| `desktop-offline-history.png` | 电脑离线：自动切到最近的时间点，只能取消勾选 |
| `desktop-history-preview.png` | 某个时间点的文件、预览和这个文件在各个时间点的版本 |
| `desktop-restore-command.png` | 「找回命令」弹窗 |
| `desktop-wizard-command.png`、`desktop-wizard-fingerprint.png`、`desktop-wizard-done.png` | 「添加电脑」的三个阶段 |
| `phone-1-computers.png`、`phone-2-files.png`、`phone-3-unsaved.png`、`phone-4-preview.png` | 手机：电脑列表、文件、未保存的勾选、预览 |

## 怎么生成的

```
python3 docs/pve-page/render.py
```

它运行 `tests/test_pve_page.py`，再把测试拍下的截图拷到这里。测试的做法：

- 页面是真实的 `web/pve/`，由真实的页面服务连同它的 CSP 一起提供，在无头 Chromium（Playwright）里打开。
- 浏览器和页面服务之间的契约（`vault_web/contract.py`：电脑总览、实时列目录、实时预览、读取和保存勾选）用
  `tests/fixtures/pve_api/*.json` 的样例数据回答。页面发出的每个请求都用 `contract.validate_request` 检查，
  每个回答都用 `contract.validate_response` 检查。
- 其余接口（登录、时间点、历史浏览、版本、找回命令、立即备份、添加电脑）走真实的同步链路和页面服务；
  「添加电脑」那一步还会真的运行加入脚本。
- 浏览器的时钟固定在 2026-12-13 11:45 UTC，和样例数据的时间对得上。历史文件是测试当时真实写下的，
  所以它们的修改时间会比这个时钟晚。

`tests/pve_page_logic.js` 用 node 检查页面里的纯函数：勾选三态、大小一栏、底栏汇总、配额提示和勾选的变换。

截图只用来对照版式，页面行为以测试为准。
