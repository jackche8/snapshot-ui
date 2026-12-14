#!/usr/bin/env bash
# 回退 PVE 上的保险库页面。以 root 在仓库目录里运行：
#
#   bash deploy/pve/rollback.sh             只停用网页这一层：小接口、请求处理和网页容器停掉；目录改回由每台电脑自己的设置决定
#   bash deploy/pve/rollback.sh --programs  再把宿主机和同步容器里的程序换回第一次安装前的版本
#
# 两种都不删除任何数据集、快照和锁，不销毁容器，也不改保留期：页面上保存过的全局配置（备份间隔、保留时间）
# 留在原处继续生效。旧程序不认识全局配置，所以保存过全局配置时 --programs 会先停下来说明后果。
# 每台电脑上还要运行一条命令，脚本最后会打印。
set -euo pipefail

R="${CODE_VAULT_DEPLOY_ROOT:-}"
CONF="$R/etc/code-vault"
STATE="$R/var/lib/code-vault"
WEB="$STATE/web"
SBIN="$R/usr/local/sbin"
UNITS="$R/etc/systemd/system"
PROGRAMS=0
[[ "${1:-}" != --programs ]] || PROGRAMS=1
say() { printf '[%s] %s\n' "$1" "$2"; }
die() { printf '[停止] %s\n' "$*" >&2; exit 1; }
jget() {
  python3 -B - "$1" "$2" <<'PY'
import json, sys
try:
    value = json.load(open(sys.argv[1], encoding="utf-8")).get(sys.argv[2])
except (OSError, ValueError, AttributeError):
    value = None
print("" if value is None else value)
PY
}
[[ -n "$R" || $EUID -eq 0 ]] || die "请用 root 运行"
[[ -f "$CONF/web.json" ]] || die "没有找到 $CONF/web.json：这台宿主机上没有装过保险库页面"
WEB_CTID="$(jget "$CONF/web.json" web_ctid)"
SYNC_CTID="$(jget "$CONF/snap.json" ctid)"
FIRST="$(jget "$CONF/web.json" first_backup)"
INSTALLED_AS="$(jget "$CONF/web.json" installed_as)"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"

# 1. 停下定时备份，等正在跑的一轮结束
systemctl stop code-vault-snap.timer 2>/dev/null || true
for _ in $(seq 1 540); do
  systemctl is-active --quiet code-vault-snap.service || break
  sleep 5
done
! systemctl is-active --quiet code-vault-snap.service || die "有一轮备份 45 分钟还没有结束。等它结束后再运行"

# 2. 停用网页这一层
systemctl disable --now code-vault-intake.path code-vault-gate.service >/dev/null 2>&1 || true
systemctl stop code-vault-intake.service 2>/dev/null || true
say 完成 "小接口和请求处理已停用"
if [[ "$WEB_CTID" =~ ^[1-9][0-9]+$ ]] && pct status "$WEB_CTID" >/dev/null 2>&1; then
  pct shutdown "$WEB_CTID" --timeout 60 2>/dev/null || pct stop "$WEB_CTID" 2>/dev/null || true
  pct set "$WEB_CTID" --onboot 0
  say 完成 "网页容器 $WEB_CTID 已关机，不再开机自启（没有销毁；确认不要了再运行 pct destroy $WEB_CTID）"
fi

# 3. 页面上保存的目录设置和「立即备份」请求挪到一边：之后每台电脑备份哪些目录，改回由它自己的设置决定
install -d -m 0700 "$STATE/rollback/$STAMP"
for d in config request queue; do
  [[ -d "$WEB/$d" ]] || continue
  if [[ -n "$(ls -A "$WEB/$d" 2>/dev/null)" ]]; then
    cp -a "$WEB/$d" "$STATE/rollback/$STAMP/$d"
    find "$WEB/$d" -mindepth 1 -maxdepth 1 -exec rm -f -- {} +
  fi
done
say 完成 "页面上保存的目录设置已挪到 ${STATE#"$R"}/rollback/$STAMP（要恢复就拷回 ${WEB#"$R"}/config）"
GLOBAL="$WEB/settings/global.json"
[[ ! -e "$GLOBAL" ]] || say 保留 "页面上保存的全局配置（备份间隔、保留时间）继续生效：${GLOBAL#"$R"}"

# 4. 可选：程序换回第一次安装前的版本
if [[ $PROGRAMS -eq 1 ]]; then
  [[ "$INSTALLED_AS" == upgrade ]] || die "这台宿主机是用 install.sh 全新部署的，没有更早的程序可以换回。网页这一层已经停用"
  [[ ! -e "$GLOBAL" ]] || die "页面上保存过全局配置（${GLOBAL#"$R"}）。旧程序不认识它：换回旧程序以后，备份间隔和保留时间改回由每台电脑自己的设置决定，保留时间可能比现在短，超出的时间点会在之后的备份里被清理。确认要这样做，就先把这个文件挪到别处，再运行一次本命令。网页这一层已经停用，程序没有动"
  [[ -n "$FIRST" && -f "$R$FIRST/host/code-vault-snap" && -f "$R$FIRST/host/code_vault_common.py" \
     && -f "$R$FIRST/ct/code-vault-sync" && -f "$R$FIRST/ct/code_vault_common.py" ]] \
    || die "没有找到第一次安装前的程序备份（${FIRST:-没有记录}）。网页这一层已经停用，程序没有动"
  install -d -m 0700 "$STATE/rollback/$STAMP/host" "$STATE/rollback/$STAMP/ct"
  for f in code-vault-snap code_vault_common.py; do cp -p "$SBIN/$f" "$STATE/rollback/$STAMP/host/$f"; done
  pct status "$SYNC_CTID" | grep -q running || pct start "$SYNC_CTID"
  install -m 0644 "$R$FIRST/host/code_vault_common.py" "$SBIN/code_vault_common.py"
  install -m 0755 "$R$FIRST/host/code-vault-snap" "$SBIN/code-vault-snap"
  pct push "$SYNC_CTID" "$R$FIRST/ct/code_vault_common.py" /usr/local/bin/code_vault_common.py --perms 0644
  pct push "$SYNC_CTID" "$R$FIRST/ct/code-vault-sync" /usr/local/bin/code-vault-sync --perms 0755
  say 完成 "宿主机和同步容器里的程序已换回 $FIRST 里的版本（刚才的新版本存在 ${STATE#"$R"}/rollback/$STAMP）"
  say 注意 "旧程序读不了新程序写下的状态时会停下来并报失败，不会删任何时间点。那种情况运行 /usr/local/sbin/code-vault-snap 看它报什么，或者重新运行 deploy/pve/install.sh 回到新版本"
fi

# 5. 重新启用定时备份
systemctl daemon-reload
systemctl enable --now code-vault-snap.timer >/dev/null
say 完成 "定时备份已重新启用"

cat <<'TXT'

还要在每台加入过的电脑上做一件事（以 root 运行），让本机页面重新可以管理保险库目录：

    rm -f /etc/zfs-autosnap/vault-managed.json

电脑上的只读拉取授权、zfs-vault-agent 和本机快照都不用动：备份照常进行。
要把这台电脑彻底退出保险库，在电脑上运行：sudo python3 /usr/local/lib/snapshot-ui/vault-uninstall.py
已有的时间点仍然按保留规则保留在 PVE 上。
TXT
