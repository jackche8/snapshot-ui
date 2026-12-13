# 保险库页面（PVE）的截图

这些截图是 `web/pve/` 这套页面在测试里的实际内容，不是设计稿。

| 截图 | 内容 |
| --- | --- |
| `desktop-preview.png` | 左侧目录列表，右侧选时间点、文件列表、文本预览、同一文件在各个时间点的版本 |
| `desktop-restore-command.png` | 「找回命令」弹窗 |
| `desktop-folder-not-in-time-point.png` | 所选时间点里还没有这个文件夹 |
| `desktop-local-snapshots.png` | 「本机快照」一项：说明要在那台电脑上看 |
| `desktop-empty-vault.png` | 保险库为空 |
| `desktop-remove-folder.png` | 目录失败时的提示条，以及「移出保险库」的确认 |
| `desktop-wizard-command.png`、`desktop-wizard-fingerprint.png`、`desktop-wizard-done.png` | 「添加电脑」的三个阶段 |
| `mobile-preview.png`、`mobile-failed.png`、`mobile-waiting-first-round.png`、`mobile-login-error.png` | 手机宽度下的预览、失败、等待第一轮同步、密码不对 |

## 怎么生成的

当前环境没有浏览器，所以分两步：

1. `tests/test_pve_page.py` 用 node 在一个极小的页面环境（`tests/pve_page_dom.js`）里运行真实的
   `web/pve/app.js`，对着真实的页面服务点击、输入。设了 `PVE_PAGE_SHOTS` 时，测试在几个时刻把页面内容存下来。
2. `render.py` 用 WeasyPrint（打印排版引擎）配上 `web/pve/app.css` 把存下来的内容画成 PNG。

```
PVE_PAGE_SHOTS=/tmp/pve-shots python3 -m pytest tests/test_pve_page.py -q
python3 docs/pve-page/render.py /tmp/pve-shots
```

所以截图里的文字、按钮、状态是页面脚本真实生成的；版式由打印引擎画出，和浏览器里可能有细小差别。
已知的差别在 `render.py` 里各有一行注释：下拉框画成文字框、图片预览换成占位块、每张截图只留最后一条提示。

**页面没有在真实浏览器里验证过。** 第一次在浏览器里打开时，请对照这些截图看一遍版式。
