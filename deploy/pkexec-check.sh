#!/usr/bin/env bash
# 验证：在 systemd 用户服务的环境里调用 pkexec，系统密码框能否弹出。
# 请用户本人在图形桌面里打开终端运行（会弹出真实的系统密码框，AI 不要执行）：
#   bash /data/projects/snapshot-ui/deploy/pkexec-check.sh
#
# systemd-run --user 会在用户管理器里起一个临时服务，与 snapshot-ui.service 的运行环境相同（不在登录会话里）。
# 已安装 zfs-autosnap-admin 时调用只读的 show 子命令，否则调用 /usr/bin/true，都不会改任何配置。
#
# 结果判断：
#   弹出密码框，输入正确密码后显示「退出码 0」 → 服务里可以直接使用 pkexec，无需改动
#   弹出密码框，点取消后显示「退出码 126」     → 同上，界面会提示「已取消，配置未变」
#   没有弹框，直接显示「退出码 127」，并提示 Not authorized 或 No authentication agent
#                                              → 用户服务里弹不出密码框，改用报告中的替代方案
set -u
cmd=(/usr/bin/pkexec /usr/bin/true)
if [ -x /usr/local/sbin/zfs-autosnap-admin ]; then
  cmd=(/usr/bin/pkexec /usr/local/sbin/zfs-autosnap-admin show)
fi
echo "以用户服务的身份运行：${cmd[*]}"
systemd-run --user --quiet --wait --pipe --collect -p WorkingDirectory=/data/projects/snapshot-ui "${cmd[@]}"
echo "退出码 $?"
