# snapshot-ui

本仓库是一套 Linux 桌面备份方案。它要解决的问题是：自动化工具（包括 AI 代理）可能误删本机文件，备份不能跟着一起丢。整套方案分三层：

| 层 | 组件 | 作用 |
|---|---|---|
| 本机快照 | `system/zfs-autosnap`、`system/zfs-autosnap-admin` | 每 15 分钟对 ZFS 数据集拍快照，并加 hold。目录与数据集的映射只能由管理员写入，经 pkexec 授权。 |
| 异地保险库 | `system/code-vault-snap`（PVE 宿主机）、`system/code-vault-sync`（非特权 LXC）、`system/zfs-vault-agent`（本机） | 宿主机逐台电脑调度：容器以只读方式拉取代码，宿主机确认数据已写入备份数据集后拍快照。最近 7 天的快照全部保留，更早的每天保留 1 份，永久保留；规则写死在代码里，没有设置能改。网页和电脑都删不了备份，只能在 PVE 上用 `code-vault-snap delete` 删（见 [docs/pve-deploy.md](docs/pve-deploy.md)「删除时间点」）；空间快满时停下并报错，不会自动删。 |
| 网页界面 | `snapshot_ui/`、`web/`、`deploy/` | 运行在本机 127.0.0.1。可以浏览快照和找回文件（找回时不覆盖已有文件，同名自动加序号），管理备份目录，拖入文件夹即可加入异地备份，也可以按目录设置排除项。 |

推荐的装法是把保险库和它的页面全部部署在 PVE 上（`vault_web/`、`web/pve/`、`deploy/pve/`），每台电脑只运行一次页面生成的命令（`deploy/pc/`）：部署、添加电脑、找回、迁移和回退见 [`docs/pve-deploy.md`](docs/pve-deploy.md)，页面截图见 [`docs/pve-page/`](docs/pve-page/README.md)。本机页面继续负责本机快照。

`guards/` 里是给 AI 代理用的命令拦截规则，阻止它们删除快照或修改备份配置。

## 状态

项目仍在开发中，正在进行多轮独立审查，**尚未发布正式版本**。保险库的安装、恢复和回退步骤见 [`system/README.md`](system/README.md)。文档中 `<PC_IP>`、`<PVE_IP>`、`<desktop-user>` 这类尖括号写法是占位符，安装时替换成你自己的值。

## 依赖

- Linux，OpenZFS，Python 3.11 及以上（只用标准库），rsync、rrsync，polkit（pkexec）
- 异地保险库：Proxmox VE 宿主机，以及一个非特权 LXC 容器

## 测试

```sh
python3 -m pytest tests/              # 单元、契约和界面测试（e2e 需要 Playwright）
sudo bash tests/zfs_it.sh             # 真实 ZFS + rsync 演练：只在一次性文件池上运行，结束后清理
```

## 许可

[MIT](LICENSE)
