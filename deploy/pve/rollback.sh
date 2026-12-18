#!/usr/bin/env bash
# 回退 PVE 上的保险库页面。以 root 在仓库目录里运行：
#
#   bash deploy/pve/rollback.sh             只停用网页这一层：小接口、实时浏览、请求处理和网页容器停掉；目录改回由每台电脑自己的设置决定
#   bash deploy/pve/rollback.sh --programs  再把宿主机和同步容器里的程序换回 f3d0b72（第一次安装前备份的那一份，先核对确实是它），
#                                           snap.json 里安装时去掉的保留下限也放回去：之后按旧版的保留规则清理
#
# 改动之前先打印每台电脑 PVE 上的勾选和电脑自己配置的差异：回退后按电脑自己的配置备份。
# 两种都不删除任何数据集、快照和锁，不销毁容器，也不跑备份；定时备份恢复成回退前的样子（原来停着就还停着）。
# 每台电脑上还要运行一条命令，脚本最后会打印。
set -euo pipefail

R="${CODE_VAULT_DEPLOY_ROOT:-}"   # 仅测试用：所有宿主机路径放到这个目录下
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CONF="$R/etc/code-vault"
STATE="$R/var/lib/code-vault"
WEB="$STATE/web"
SBIN="$R/usr/local/sbin"
UNITS="$R/etc/systemd/system"
# shellcheck source=lib.sh
. "$REPO/deploy/pve/lib.sh"   # say die jget sha sources not_f3d0b72 put ct_put snap_lock timer_pause swap_begin swap_end timer_restore

PROGRAMS=0
case "$*" in
  "") ;;
  --programs) PROGRAMS=1 ;;
  *) die "不认识的参数 $*（只有 --programs）" ;;
esac
RERUN="rollback.sh$([[ $PROGRAMS == 0 ]] || echo " --programs")"

# ---------- 0. 检查，打印差异（都只读：在这里停下时什么都没有改） ----------
[[ -n "$R" || $EUID -eq 0 ]] || die "请用 root 运行"
[[ -f "$CONF/web.json" ]] || die "没有找到 $CONF/web.json：这台宿主机上没有装过保险库页面"
WEB_CTID="$(jget "$CONF/web.json" web_ctid)"
SYNC_CTID="$(jget "$CONF/snap.json" ctid)"
[[ "$SYNC_CTID" =~ ^[1-9][0-9]{2,8}$ ]] || die "$CONF/snap.json 里没有同步容器的编号（ctid）"
FIRST="$(jget "$CONF/web.json" first_backup)"
SRC="$(sources)"
if [[ $PROGRAMS -eq 1 ]]; then
  for c in findmnt umount flock; do command -v "$c" >/dev/null || die "没有找到 $c。什么都没有改"; done
  [[ "$(jget "$CONF/web.json" installed_as)" == upgrade ]] \
    || die "这台宿主机是用 install.sh 全新部署的，没有更早的程序可以换回。什么都没有改；只停用网页这一层就不加 --programs"
  [[ -n "$FIRST" ]] || die "web.json 里没有记录第一次安装前的程序备份（first_backup）。什么都没有改"
  mapfile -t WRONG < <(not_f3d0b72 "$R$FIRST")
  [[ ${#WRONG[@]} -eq 0 ]] || die "第一次安装前备份的这些程序不是 f3d0b72（缺少，或者和 deploy/pve/baseline-f3d0b72.sha256 对不上）：$FIRST 下的 ${WRONG[*]}。什么都没有改，不换程序"
  say 检查 "第一次安装前备份的程序（$FIRST）是 f3d0b72"
fi
env CODE_VAULT_SNAP_CONFIG="$CONF/snap.json" CODE_VAULT_WEB_DIR="$WEB" python3 -B "$REPO/system/code-vault-intake" rollback-report \
  || die "列不出 PVE 上的勾选和电脑配置的差异（原因见上面）。什么都没有改"

# ---------- 1. 停下定时备份，等正在跑的一轮结束 ----------
# 没做完就退出时，定时备份恢复成开始前的样子（主管裁决）：原来启用并且在运行才重新启用；程序换到一半停下时保持停用
trap 'timer_restore "回退没有做完，定时器未启用，修好后重跑 $RERUN" "$RERUN"' EXIT
timer_pause
[[ $TIMER_WAS != on ]] || say 完成 "定时备份已暂停"

# ---------- 2. 停用网页这一层 ----------
for u in code-vault-intake.path code-vault-gate.service code-vault-live.socket; do
  [[ ! -f "$UNITS/$u" ]] || systemctl disable --now "$u" >/dev/null
done
for u in code-vault-intake.service code-vault-live.service; do
  [[ ! -f "$UNITS/$u" ]] || systemctl stop "$u"
done
say 完成 "小接口、实时浏览和请求处理已停用"
if [[ "$WEB_CTID" =~ ^[1-9][0-9]+$ ]] && pct status "$WEB_CTID" >/dev/null 2>&1; then
  pct shutdown "$WEB_CTID" --timeout 60 2>/dev/null || pct stop "$WEB_CTID" 2>/dev/null || true
  pct set "$WEB_CTID" --onboot 0
  say 完成 "网页容器 $WEB_CTID 已关机，不再开机自启（没有销毁；确认不要了再运行 pct destroy $WEB_CTID）"
fi

# ---------- 3. 页面上保存的目录设置和「立即备份」请求挪到一边：之后每台电脑备份哪些目录，改回由它自己的设置决定 ----------
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
KEEP="$STATE/rollback/$STAMP"
install -d -m 0700 "$KEEP"
for d in config request queue; do
  [[ -d "$WEB/$d" ]] || continue
  if [[ -n "$(ls -A "$WEB/$d" 2>/dev/null)" ]]; then
    cp -a "$WEB/$d" "$KEEP/$d"
    find "$WEB/$d" -mindepth 1 -maxdepth 1 -exec rm -f -- {} +
  fi
done
say 完成 "页面上保存的目录设置已挪到 ${KEEP#"$R"}（要恢复就拷回 ${WEB#"$R"}/config）"

# ---------- 4. 可选：程序换回 f3d0b72 ----------
automounts() { # automounts "findmnt 的输出" ：每台电脑镜像下快照的自动挂载，只算 v2 同步程序放行的那一种（设计 §9）：
  # 类型 zfs、来源 <数据集>@<名>、挂载点 <数据集的挂载点>/.zfs/snapshot/<名>。别的挂载一律不算，也就不会去卸
  local name dataset mnt target source fstype
  while read -r name dataset mnt; do
    while read -r target source fstype; do
      if [[ "$fstype" == zfs && "$source" == "$dataset@"?* && "$target" == "$mnt/.zfs/snapshot/${source#"$dataset@"}" ]]; then
        printf '%s\n' "$target"
      fi
    done <<<"$1"
  done <<<"$SRC"
}
if [[ $PROGRAMS -eq 1 ]]; then
  # 页面看历史时，ZFS 把快照自动挂在镜像下面；f3d0b72 的同步程序见到镜像下有挂载就拒绝那一轮。先卸掉（这期间也可能
  # 自己到期卸掉了，所以以卸完再查一遍为准），卸不掉就停下：程序没有换，v2 照常备份
  MOUNTS="$(findmnt -rn -o TARGET,SOURCE,FSTYPE)"
  mapfile -t AUTO < <(automounts "$MOUNTS")
  for t in "${AUTO[@]}"; do umount -- "$t" || true; done
  UNMOUNTED=${#AUTO[@]}
  MOUNTS="$(findmnt -rn -o TARGET,SOURCE,FSTYPE)"
  mapfile -t AUTO < <(automounts "$MOUNTS")
  [[ ${#AUTO[@]} -eq 0 ]] \
    || die "卸不掉快照的自动挂载（有程序正在用）：${AUTO[*]}。程序没有换，网页这一层已经停用；ZFS 约 5 分钟后会自己卸载，之后重跑 $RERUN"
  [[ $UNMOUNTED -eq 0 ]] || say 完成 "卸下了 $UNMOUNTED 个快照的自动挂载（页面看历史时 ZFS 挂上的）"

  install -d -m 0700 "$KEEP/host" "$KEEP/ct"
  for f in code-vault-snap code_vault_common.py; do cp -p "$SBIN/$f" "$KEEP/host/$f"; done
  pct status "$SYNC_CTID" | grep -q running || pct start "$SYNC_CTID"
  for f in code-vault-sync code_vault_common.py; do
    pct pull "$SYNC_CTID" "/usr/local/bin/$f" "$KEEP/ct/$f" || die "从同步容器取不回 /usr/local/bin/$f（原因见上面）。程序没有换"
  done
  # 和 install.sh 相反的顺序（主管裁决）：宿主机 snap → 容器 sync → 容器 common → 宿主机 common，拿着 code-vault-snap 的锁：
  # 不会有一轮正在跑。新旧程序不能混着跑一轮：从 swap_begin 起停在哪一步，定时备份都保持停用，重跑把程序换完才恢复
  LOCK="$(snap_lock)"
  install -d -m 0700 "$(dirname "$LOCK")"
  exec 9>>"$LOCK"
  flock -w "${CODE_VAULT_DEPLOY_LOCK_WAIT:-1800}" 9 || die "有一轮备份 30 分钟还没有结束（拿不到 ${LOCK#"$R"}）。程序没有换，等它结束后重跑 $RERUN"
  swap_begin
  put "$R$FIRST/host/code-vault-snap" "$SBIN/code-vault-snap" 0755
  ct_put "$SYNC_CTID" "$R$FIRST/ct/code-vault-sync" /usr/local/bin/code-vault-sync 0755
  ct_put "$SYNC_CTID" "$R$FIRST/ct/code_vault_common.py" /usr/local/bin/code_vault_common.py 0644
  put "$R$FIRST/host/code_vault_common.py" "$SBIN/code_vault_common.py" 0644
  # install.sh 从 snap.json 去掉的旧版保留下限和报告超时放回去（第一次安装前备份的那一份）：f3d0b72 的程序按它们清理
  python3 -B - "$CONF/snap.json" "$R$FIRST/host/snap.json" <<'PY'
import json, os, sys
path, saved = sys.argv[1:3]
try:
    with open(saved, encoding="utf-8") as fh:
        old = json.load(fh)
except FileNotFoundError:
    sys.exit(0)            # installed by an install.sh that left them in snap.json, and so kept no copy
with open(path, encoding="utf-8") as fh:
    cfg = json.load(fh)
back = {k: old[k] for k in ("keep_all_days", "keep_daily_days_floor", "report_timeout_seconds") if k in old and k not in cfg}
if back:
    st = os.stat(path)
    with open(path + ".new", "w", encoding="utf-8") as fh:
        json.dump({**cfg, **back}, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.chmod(path + ".new", st.st_mode & 0o7777)
    os.chown(path + ".new", st.st_uid, st.st_gid)
    os.rename(path + ".new", path)
    print("[完成] /etc/code-vault/snap.json 放回了安装前的 " + "、".join(f"{k} {v}" for k, v in back.items()))
PY
  swap_end
  exec 9>&-
  say 完成 "宿主机和同步容器里的程序已换回 f3d0b72（刚才的新版本存在 ${KEEP#"$R"}）"
  # 实时浏览用的拉取密钥副本（设计 §7.5、§9）：程序换回后没有谁用它。重新运行 install.sh 会再建
  while read -r name _dataset _mnt; do
    if [[ -n "$name" ]]; then pct exec "$SYNC_CTID" -- rm -f -- "/var/lib/code-vault-browse/$name/id_pull"; fi
  done <<<"$SRC"
  say 完成 "同步容器里实时浏览用的拉取密钥副本已删除"
  say 注意 "旧程序读不了新程序写下的状态时会停下来并报失败，不会删任何时间点。那种情况运行 /usr/local/sbin/code-vault-snap 看它报什么，或者重新运行 deploy/pve/install.sh 回到新版本"
fi

# ---------- 5. 定时备份恢复成回退前的样子 ----------
# 回退前启用并且在运行才重新启用；原来就停着的（比如管理员自己停的）保持停着，只说一声。回退本身不跑备份，也不动任何快照
systemctl daemon-reload
trap - EXIT
if [[ -f "$SWAP_MARK" ]]; then   # 之前的安装或回退把程序换到一半：只回退网页这一层不碰程序，定时备份还是停着
  timer_restore "" "deploy/pve/install.sh 或 rollback.sh --programs"
elif [[ $TIMER_WAS == on ]]; then
  systemctl enable --now code-vault-snap.timer >/dev/null
  say 完成 "定时备份已重新启用"
else
  say 注意 "定时备份在回退前就没有启用，现在保持不启用。要启用就运行 systemctl enable --now code-vault-snap.timer"
fi

cat <<'TXT'

还要在每台加入过的电脑上做一件事（以 root 运行），让本机页面重新可以管理保险库目录：

    rm -f /etc/zfs-autosnap/vault-managed.json

电脑上的只读拉取授权、zfs-vault-agent 和本机快照都不用动：备份照常进行。上面「[对照]」列出的差异，按需要在电脑上重新设置。
要把这台电脑彻底退出保险库，在电脑上运行：sudo python3 /usr/local/lib/snapshot-ui/vault-uninstall.py
已有的时间点仍然按保留规则保留在 PVE 上。
TXT
if [[ $PROGRAMS -eq 1 ]]; then
  cat <<'TXT'

程序换回了 f3d0b72，保留规则也回到旧版：每台电脑按它自己设置里的 keep_all_days、keep_daily_days 清理（不少于 /etc/code-vault/snap.json
里的 keep_all_days、keep_daily_days_floor）。新版本里永久保留的每天一份，超过这个天数的会在之后的几轮里被删掉。
已经运行过 deploy/pc/upgrade.py 的电脑也要换回旧版本：它的设置里已经没有 keep_all_days、keep_daily_days，f3d0b72 的程序
读不懂，这台电脑的每一轮都会失败（不删任何时间点），直到电脑上换回旧版本、设置里加回这两项。现在没有把电脑换回旧版本的工具。
TXT
fi
