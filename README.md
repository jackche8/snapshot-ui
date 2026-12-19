# snapshot-ui

本仓库是一套 Linux 桌面备份方案。它要解决的问题是：自动化工具（包括 AI 代理）可能误删本机文件，备份不能跟着一起丢。备份历史只在 PVE 上的保险库里，电脑上只留 PVE 来拉文件所需的部件：

| 部分 | 组件 | 作用 |
|---|---|---|
| 异地保险库 | `system/code-vault-snap`（PVE 宿主机）、`system/code-vault-sync`（非特权 LXC）、`system/zfs-vault-agent`（本机） | 宿主机逐台电脑调度：容器以只读方式拉取代码，宿主机确认数据已写入备份数据集后拍快照。最近 7 天的快照全部保留，更早的每天保留 1 份，永久保留；规则写死在代码里，没有设置能改。网页和电脑都删不了备份，只能在 PVE 上用 `code-vault-snap delete` 删（见 [docs/pve-deploy.md](docs/pve-deploy.md)「删除时间点」）；空间快满时停下并报错，不会自动删。 |
| 保险库页面 | `vault_web/`、`web/pve/`、`deploy/pve/` | 在 PVE 的一个非特权容器里。浏览每台电脑现在的文件并勾选要备份的内容，查看历史、生成找回命令（找回时不覆盖已有文件，同名自动加序号），添加和移除电脑。 |
| 电脑端 | `deploy/pc/`、`system/zfs-vault-agent`、`system/code-vault-restore` | 页面「添加电脑」生成的一条命令：装上只读的 `zfs-vault-agent`、找回命令和两行只读授权，保险库设置在 `/etc/code-vault/config.json`。卸载用 `/usr/local/lib/snapshot-ui/vault-uninstall.py`。 |

部署、添加电脑、找回、迁移和回退见 [`docs/pve-deploy.md`](docs/pve-deploy.md)，页面截图见 [`docs/pve-page/`](docs/pve-page/README.md)。

## 状态

项目仍在开发中，正在进行多轮独立审查，**尚未发布正式版本**。保险库的安装、恢复和回退步骤见 [`system/README.md`](system/README.md)。文档中 `<PC_IP>`、`<PVE_IP>`、`<desktop-user>` 这类尖括号写法是占位符，安装时替换成你自己的值。

## 依赖

- 电脑：Linux，Python 3.11 及以上（只用标准库），rsync、rrsync，openssh-server
- 异地保险库：Proxmox VE 宿主机（OpenZFS），以及两个非特权 LXC 容器（同步、页面）

## 测试

```sh
python3 -m pytest tests/              # 单元、契约和页面测试（页面的浏览器测试需要 Playwright）
sudo bash tests/zfs_it.sh             # 真实 ZFS + rsync 演练：只在一次性文件池上运行，结束后清理
```

## 许可

[MIT](LICENSE)
