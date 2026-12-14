#!/usr/bin/env bash
# 在 PVE 宿主机上部署（或升级）保险库页面。以 root 在仓库目录里运行，可以重复运行：
#
#   已有保险库（迁移）：  WEB_CTID=121 WEB_IP=192.168.1.61/24 GW=192.168.1.1 bash deploy/pve/install.sh
#   全新的 PVE：          再加上 SYNC_CTID=120 SYNC_IP=192.168.1.60/24 VAULT_QUOTA=180G
#   只检查、不改动：      bash deploy/pve/install.sh --check
#   有电脑表示不了也继续：bash deploy/pve/install.sh --allow-unmigrated（先看 --check 的说明）
#
# 它做的事：升级宿主机和同步容器里的程序（旧文件先备份）；把每台电脑现在备份的目录写成 PVE 上的勾选
# （修订 1）；装只读小接口 code-vault-gate、请求处理 code-vault-intake 和实时浏览 code-vault-live；
# 新建一个独立的非特权容器跑网页。它不删除、不改动任何数据集和快照。
# 说明、迁移和回退步骤见 docs/pve-deploy.md。
set -euo pipefail

R="${CODE_VAULT_DEPLOY_ROOT:-}"   # 仅测试用：所有宿主机路径放到这个目录下
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CONF="$R/etc/code-vault"
STATE="$R/var/lib/code-vault"
WEB="$STATE/web"
SOCK="$STATE/gate-sock"
SBIN="$R/usr/local/sbin"
UNITS="$R/etc/systemd/system"
RECORD="$CONF/web.json"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP="$STATE/backup/$STAMP"
# 容器里看到的路径不带测试前缀
HOST_SOCK="/var/lib/code-vault/gate-sock"

say() { printf '[%s] %s\n' "$1" "$2"; }
die() { printf '[停止] %s\n' "$*" >&2; exit 1; }
own() { [[ -n "$R" ]] || chown "$@"; }
jget() { # jget 文件 键 ：读 JSON 顶层的一个值，没有就输出空
  python3 -B - "$1" "$2" <<'PY'
import json, sys
try:
    value = json.load(open(sys.argv[1], encoding="utf-8")).get(sys.argv[2])
except (OSError, ValueError, AttributeError):
    value = None
print("" if value is None else value)
PY
}
same() { [[ -f "$2" ]] && cmp -s "$1" "$2"; }
sha() { sha256sum "$1" 2>/dev/null | cut -d' ' -f1; }

CHECK=0; ALLOW_UNMIGRATED=0
for arg in "$@"; do
  case "$arg" in
    --check) CHECK=1 ;;
    --allow-unmigrated) ALLOW_UNMIGRATED=1 ;;
    *) die "不认识的参数 $arg（只有 --check 和 --allow-unmigrated）" ;;
  esac
done
TMP="$(mktemp -d)"
trap 'rm -rf -- "$TMP"' EXIT
STOPS=()                                  # --check：安装会在哪里停下
stop_or_note() { if [[ $CHECK == 1 ]]; then say 检查 "安装会在这里停下：$*"; STOPS+=("$*"); else die "$*"; fi; }
put() { # put 源 目标 权限 ：内容相同就跳过。先写同一目录下的临时文件再改名：不会有只写了一半的文件
  if same "$1" "$2"; then return 0; fi
  local tmp; tmp="$(dirname "$2")/.$(basename "$2").install-new"
  install -d -m 0755 "$(dirname "$2")"
  install -T -m "$3" "$1" "$tmp" && mv -fT "$tmp" "$2" \
    || { rm -f -- "${tmp:?}" 2>/dev/null || true; die "写不进 ${2#"$R"}（原因见上面）。已经装好的不退回：停在这里也照常备份，处理后重新运行"; }
  say 安装 "${2#"$R"}"
}
ct_put() { # ct_put 容器 源 目标 权限 ：同上，推到容器里同一目录下的临时文件，再在容器里改名
  local tmp; tmp="$(dirname "$3")/.$(basename "$3").install-new"
  pct push "$1" "$2" "$tmp" --perms "$4" && pct exec "$1" -- mv -fT "$tmp" "$3" \
    || die "推不进容器 $1 的 $3（原因见上面）。已经装好的不退回：停在这里也照常备份，处理后重新运行"
}

# ---------- 0. 检查 ----------
[[ -n "$R" || $EUID -eq 0 ]] || die "请用 root 运行"
for c in pct zfs python3 systemctl pveam pvesm lvs sha256sum flock; do
  command -v "$c" >/dev/null || die "没有找到 $c。这个脚本要在 PVE 宿主机上运行"
done
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' || die "宿主机的 Python 低于 3.11（需要 PVE 8 或更新）"
for f in system/code-vault-snap system/code-vault-sync system/code-vault-gate system/code-vault-intake \
         system/code-vault-live system/code_vault_common.py vault_web/server.py web/pve/index.html deploy/pc/join.py \
         deploy/pve/baseline-f3d0b72.sha256; do
  [[ -f "$REPO/$f" ]] || die "仓库不完整，缺少 $f"
done

WEB_CTID="${WEB_CTID:-$(jget "$RECORD" web_ctid)}"
WEB_IP="${WEB_IP:-$(jget "$RECORD" web_ip)}"
GW="${GW:-$(jget "$RECORD" gw)}"
WEB_PORT="${WEB_PORT:-$(jget "$RECORD" web_port)}"; WEB_PORT="${WEB_PORT:-8080}"
BRIDGE="${BRIDGE:-vmbr0}"
STORAGE="${STORAGE:-local-lvm}"
GATE_HARDENING="${GATE_HARDENING:-$(jget "$RECORD" gate_hardening)}"; GATE_HARDENING="${GATE_HARDENING:-on}"
CIDR_RE='^([0-9]{1,3}\.){3}[0-9]{1,3}/[0-9]{1,2}$'
IP_RE='^([0-9]{1,3}\.){3}[0-9]{1,3}$'
[[ "$WEB_CTID" =~ ^[1-9][0-9]{2,8}$ ]] || die "请设置 WEB_CTID=<网页容器的编号，例如 121>（一个还没有被使用的编号）"
[[ "$WEB_IP" =~ $CIDR_RE ]] || die "请设置 WEB_IP=<网页容器的地址，例如 192.168.1.61/24>"
[[ "$GW" =~ $IP_RE ]] || die "请设置 GW=<网关地址，例如 192.168.1.1>"
[[ "$WEB_PORT" =~ ^[0-9]{2,5}$ ]] || die "WEB_PORT 不正确"
WEB_ADDR="${WEB_IP%/*}"
WEB_URL="http://$WEB_ADDR:$WEB_PORT"

if [[ -f "$CONF/snap.json" ]]; then
  MODE=upgrade
  SYNC_CTID="$(jget "$CONF/snap.json" ctid)"
  [[ "$SYNC_CTID" =~ ^[1-9][0-9]{2,8}$ ]] || die "$CONF/snap.json 里没有同步容器的编号（ctid）"
  say 检测 "已有保险库（同步容器 $SYNC_CTID）：按迁移处理，数据集和快照不动"
else
  MODE=fresh
  SYNC_CTID="${SYNC_CTID:-}"; SYNC_IP="${SYNC_IP:-}"
  VAULT_PARENT="${VAULT_PARENT:-vault/sources}"; THINPOOL="${THINPOOL:-pve/data}"
  [[ "$SYNC_CTID" =~ ^[1-9][0-9]{2,8}$ ]] || die "这台 PVE 上还没有保险库。请再设置 SYNC_CTID=<同步容器的编号，例如 120>"
  [[ "$SYNC_IP" =~ $CIDR_RE ]] || die "请再设置 SYNC_IP=<同步容器的地址，例如 192.168.1.60/24>"
  [[ "$VAULT_PARENT" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*(/[A-Za-z0-9][A-Za-z0-9_.-]*)+$ ]] || die "VAULT_PARENT 不正确"
  say 检测 "这台 PVE 上还没有保险库：全新部署"
fi
[[ "$WEB_CTID" != "$SYNC_CTID" ]] || die "网页容器不能和同步容器是同一个（WEB_CTID 和同步容器编号相同）"

pick_template() {
  local t
  t="$(pveam list local 2>/dev/null | awk '$1 ~ /vztmpl\/debian-1[23]-standard/ {print $1}' | sort | tail -n 1)"
  [[ -n "$t" ]] || die "没有找到 Debian 12 或 13 的容器模板。先运行：pveam update && pveam download local \$(pveam available --section system | awk '/debian-12-standard/ {print \$2}' | tail -n 1)"
  printf '%s\n' "$t"
}
ct_exists() { pct status "$1" >/dev/null 2>&1; }
ct_running() { pct status "$1" 2>/dev/null | grep -q running; }
ct_start() { ct_running "$1" || { pct start "$1"; sleep "${CODE_VAULT_DEPLOY_SLEEP:-5}"; }; }

# ---------- 0b. 宿主机程序、同步容器的 rsync、迁移预检（都只读：在这里停下时什么都没有改） ----------
# 迁移的分支按宿主机上 code-vault-snap 的 sha256 定（主管裁决）：等于 f3d0b72 基线是首次升级（它不读 web 目录，
# config 里的文档现在不生效）；等于仓库里这一份、或者是这个脚本装过的 v2（web.json 的 v2_snap_sha256）是重复运行；
# 两样都不是就停，不凭猜测选分支。
BASE_SNAP="$(awk '$2 == "system/code-vault-snap" {print $1}' "$REPO/deploy/pve/baseline-f3d0b72.sha256")"
REPO_SNAP="$(sha "$REPO/system/code-vault-snap")"
known_v2() { # known_v2 sha ：web.json 里记着这个脚本装过它
  python3 -B - "$RECORD" "$1" <<'PY'
import json, sys
try:
    known = json.load(open(sys.argv[1], encoding="utf-8")).get("v2_snap_sha256")
except (OSError, ValueError, AttributeError):
    known = None
sys.exit(0 if isinstance(known, list) and sys.argv[2] in known else 1)
PY
}
PROGRAMS=none
MIG=(env CODE_VAULT_SNAP_CONFIG="$CONF/snap.json" CODE_VAULT_WEB_DIR="$WEB")
[[ -z "$R" ]] || MIG+=(CODE_VAULT_SNAP_LOCK="$STATE/test-snap.lock")   # 仅测试：真实环境用 snap.json 里的目录
snap_lock() { # code-vault-snap 自己的锁（f3d0b72 和 v2 是同一个文件；intake 加电脑、迁移时也拿它）
  if [[ -n "$R" ]]; then printf '%s\n' "$STATE/test-snap.lock"; return; fi
  local dir; dir="$(jget "$CONF/snap.json" host_state_dir)"
  printf '%s\n' "${dir:-/var/lib/code-vault/sources}/.code-vault-snap.lock"
}
check_rsync() { # 同步容器里的 rsync 客户端（Q2）：低于 3.1.0 停；不是验证过的 3.5.2 只提示，以装好后的试列为准
  local line
  line="$(pct exec "$SYNC_CTID" -- rsync --version 2>/dev/null | head -n 1 || true)"
  RSYNC_VERSION="$(sed -n 's/^rsync  *version  *v\{0,1\}\([0-9][0-9.]*\).*/\1/p' <<<"$line")"
  if [[ -z "$RSYNC_VERSION" ]]; then
    stop_or_note "读不到同步容器 $SYNC_CTID 里 rsync 的版本（rsync --version 没有输出）"
  elif [[ "$(printf '%s\n3.1.0\n' "$RSYNC_VERSION" | sort -V | head -n 1)" != 3.1.0 ]]; then
    stop_or_note "同步容器里的 rsync 是 $RSYNC_VERSION，低于 3.1.0，实时浏览用不了。先在容器里升级 rsync"
  elif [[ "$RSYNC_VERSION" != 3.5.2 ]]; then
    say 注意 "同步容器里的 rsync 是 $RSYNC_VERSION：实时浏览只在 3.5.2 上验证过，装好后会用每台电脑的浏览账号试列一次根目录，以试列的结果为准"
  else
    say 检测 "同步容器里的 rsync 是 $RSYNC_VERSION（验证过的版本）"
  fi
}
RSYNC_VERSION=""
if [[ "$MODE" == upgrade ]]; then
  HOST_SNAP="$(sha "$SBIN/code-vault-snap")"
  if [[ -n "$HOST_SNAP" && "$HOST_SNAP" == "$BASE_SNAP" ]]; then
    PROGRAMS=f3d0b72; why="等于 f3d0b72 基线：首次升级"
  elif [[ -n "$HOST_SNAP" && "$HOST_SNAP" == "$REPO_SNAP" ]]; then
    PROGRAMS=v2; why="等于仓库里这一份：重复运行"
  elif [[ -n "$HOST_SNAP" ]] && known_v2 "$HOST_SNAP"; then
    PROGRAMS=v2; why="是这个脚本装过的 v2（web.json 的 v2_snap_sha256）：重复运行"
  else
    PROGRAMS=unknown; why="既不是 f3d0b72 基线 $BASE_SNAP，也不是这个脚本装过的任何 v2"
  fi
  say 检测 "宿主机的 code-vault-snap：sha256 ${HOST_SNAP:-（没有这个文件）}，$why"
  [[ "$PROGRAMS" != unknown ]] || stop_or_note "宿主机上的程序认不出来，不能判断 config 里的文件现在是否生效。先运行 bash deploy/pve/rollback.sh --programs 换回 f3d0b72，或者把这个 sha256 和原因告诉维护者"
  if ! ct_running "$SYNC_CTID"; then
    stop_or_note "同步容器 $SYNC_CTID 没有运行，读不到 rsync 的版本和电脑的配置。先运行 pct start $SYNC_CTID"
  else
    check_rsync
    if [[ "$PROGRAMS" != unknown ]]; then
      rc=0; "${MIG[@]}" python3 -B "$REPO/system/code-vault-intake" migrate --programs "$PROGRAMS" --check \
        --plan-out "$TMP/plan.json" || rc=$?
      case $rc in
        0) ;;
        3) [[ $ALLOW_UNMIGRATED == 1 ]] || stop_or_note "有电脑表示不了（见上面每台电脑的原因和处理办法）。确认后加 --allow-unmigrated 再运行：这些电脑保持修订 0，沿用电脑自己的目录" ;;
        *) stop_or_note "迁移检查没有做完（退出码 $rc）" ;;
      esac
    fi
  fi
else
  say 检测 "全新部署：没有要迁移的电脑；同步容器建好后检查它的 rsync"
fi
if [[ $CHECK == 1 ]]; then
  if [[ ${#STOPS[@]} -eq 0 ]]; then
    say 检查 "可以安装。什么都没有改"
    exit 0
  fi
  say 检查 "安装会停下（${#STOPS[@]} 处，见上面）。什么都没有改"
  exit 3
fi

# ---------- 1. 停下定时备份，等正在跑的一轮结束 ----------
if [[ -f "$UNITS/code-vault-snap.timer" ]]; then
  systemctl stop code-vault-snap.timer
  for _ in $(seq 1 540); do
    systemctl is-active --quiet code-vault-snap.service || break
    sleep 5
  done
  ! systemctl is-active --quiet code-vault-snap.service || die "有一轮备份 45 分钟还没有结束。等它结束后再运行"
  say 完成 "定时备份已暂停（脚本结束前会重新启用）"
fi
resume_timer() { [[ ! -f "$UNITS/code-vault-snap.timer" ]] || systemctl enable --now code-vault-snap.timer || true; }
trap 'rm -rf -- "$TMP"; resume_timer' EXIT

# ---------- 2. 全新部署：父数据集、宿主机配置、同步容器 ----------
if [[ "$MODE" == fresh ]]; then
  POOL="${VAULT_PARENT%%/*}"
  zfs list -H -o name "$POOL" >/dev/null 2>&1 || die "没有 ZFS 池 $POOL。先按 docs/pve-deploy.md「还没有 vault 池」建好，再运行"
  lvs --noheadings -o data_percent "$THINPOOL" >/dev/null 2>&1 || die "没有找到精简池 $THINPOOL（保险库每轮都会检查它的用量）。用 THINPOOL=<卷组/精简池> 指定"
  PARAM="$R/sys/module/zfs/parameters/zfs_admin_snapshot"
  if [[ -f "$PARAM" && "$(cat "$PARAM")" != 0 ]]; then
    echo 0 > "$PARAM"
    grep -qs 'zfs_admin_snapshot=0' "$R/etc/modprobe.d/zfs.conf" || echo 'options zfs zfs_admin_snapshot=0' >> "$R/etc/modprobe.d/zfs.conf"
    say 完成 "已关闭 zfs_admin_snapshot（容器不能用 mkdir 造快照）"
  fi
  if zfs list -H -o name "$VAULT_PARENT" >/dev/null 2>&1; then
    [[ "$(zfs get -Hp -o value quota "$VAULT_PARENT")" != 0 ]] || die "$VAULT_PARENT 没有配额。先运行：zfs set quota=<大小，例如 180G> $VAULT_PARENT"
    say 跳过 "数据集 $VAULT_PARENT 已存在"
  else
    [[ "${VAULT_QUOTA:-}" =~ ^[1-9][0-9]{0,5}[MGT]$ ]] || die "请再设置 VAULT_QUOTA=<保险库总配额，例如 180G>"
    zfs create -o mountpoint=none -o quota="$VAULT_QUOTA" "$VAULT_PARENT"
    say 新建 "数据集 $VAULT_PARENT（配额 $VAULT_QUOTA）"
  fi
  install -d -m 0755 "$CONF" "$STATE"
  install -d -m 0700 "$STATE/sources"
  python3 -B - "$CONF/snap.json" "$SYNC_CTID" "$VAULT_PARENT" "$THINPOOL" <<'PY'
import json, os, sys
path, ctid, parent, thinpool = sys.argv[1:5]
cfg = {"ctid": int(ctid), "pct_config_path": f"/etc/pve/lxc/{ctid}.conf", "container_cgroup_prefix": f"/lxc/{ctid}",
       "container_sync_bin": "/usr/local/bin/code-vault-sync", "sync_timeout_seconds": 900, "report_timeout_seconds": 60,
       "parent_dataset": parent, "thinpool": thinpool, "thinpool_stop_percent": 90, "pool_stop_percent": 95,
       "quota_stop_percent": 95, "keep_all_days": 7, "keep_daily_days_floor": 30, "min_interval_minutes": 10,
       "host_state_dir": "/var/lib/code-vault/sources", "sources": {}}
with open(path + ".new", "w", encoding="utf-8") as fh:
    json.dump(cfg, fh, indent=2)
    fh.write("\n")
os.chmod(path + ".new", 0o644)
os.rename(path + ".new", path)
PY
  say 写入 "/etc/code-vault/snap.json（还没有电脑；保留下限：全部保留 7 天、每天一份 30 天）"
  if ct_exists "$SYNC_CTID"; then
    say 跳过 "同步容器 $SYNC_CTID 已存在"
  else
    pct create "$SYNC_CTID" "$(pick_template)" --hostname code-vault-sync --unprivileged 1 --cores 1 --memory 512 \
      --swap 256 --rootfs "$STORAGE:4" --net0 "name=eth0,bridge=$BRIDGE,ip=$SYNC_IP,gw=$GW" --features nesting=0 --onboot 1
    say 新建 "同步容器 $SYNC_CTID（非特权）"
  fi
  ct_start "$SYNC_CTID"
  pct exec "$SYNC_CTID" -- bash -euo pipefail -c '
    command -v rsync >/dev/null && command -v ssh-keygen >/dev/null && command -v python3 >/dev/null || {
      apt-get update
      apt-get install -y --no-install-recommends rsync openssh-client python3 ca-certificates
    }
    install -d -o root -g root -m 0755 /etc/code-vault /var/lib/code-vault-sync
    [ -s /etc/code-vault/sync.json ] || cat > /etc/code-vault/sync.json <<JSON
{"state_dir": "/var/lib/code-vault-sync", "delete_alert_min": 20, "delete_alert_ratio": 0.10, "rsync_timeout": 300,
 "max_delete_ratio": 0.2, "ssh_connect_timeout": 15, "sources": []}
JSON
    chmod 0644 /etc/code-vault/sync.json'
  check_rsync
  put "$REPO/system/code-vault-snap.service" "$UNITS/code-vault-snap.service" 0644
  put "$REPO/system/code-vault-snap.timer" "$UNITS/code-vault-snap.timer" 0644
fi

# ---------- 3. 备份现在的程序和快照清单，再装新程序 ----------
n=1; while [[ -e "$BACKUP" ]]; do n=$((n + 1)); BACKUP="$STATE/backup/$STAMP-$n"; done
install -d -m 0700 "$BACKUP/host" "$BACKUP/ct"
for f in code-vault-snap code_vault_common.py code-vault-gate code-vault-intake code-vault-live; do
  [[ ! -f "$SBIN/$f" ]] || cp -p "$SBIN/$f" "$BACKUP/host/$f"
done
ct_start "$SYNC_CTID"
for f in code-vault-sync code_vault_common.py; do
  pct pull "$SYNC_CTID" "/usr/local/bin/$f" "$BACKUP/ct/$f" 2>/dev/null || true
done
python3 -B - "$CONF/snap.json" <<'PY' | while read -r name dataset; do
import json, sys
for name, entry in sorted(json.load(open(sys.argv[1], encoding="utf-8")).get("sources", {}).items()):
    print(name, entry["dataset"])
PY
  zfs list -H -t snapshot -o name -d 1 "$dataset" > "$BACKUP/snapshots-$name.txt" 2>/dev/null || true
done
[[ -n "$(jget "$RECORD" first_backup)" ]] || FIRST_BACKUP="${BACKUP#"$R"}"
say 备份 "现在的程序和快照清单：${BACKUP#"$R"}"

# 迁移（设计 §9，主管裁决）：在装新程序之前，用仓库里马上要装的 intake 和 common，结果必须和第 0 步的检查相同。
# 宿主机这时还是原来的程序：迁移没做完就停下，f3d0b72 不读 web 目录，恢复定时备份是安全的，重跑还是首次升级。
if [[ "$PROGRAMS" == f3d0b72 || "$PROGRAMS" == v2 ]]; then
  allow=(); [[ $ALLOW_UNMIGRATED == 0 ]] || allow=(--allow-unmigrated)
  rc=0; "${MIG[@]}" python3 -B "$REPO/system/code-vault-intake" migrate --programs "$PROGRAMS" --expect "$TMP/plan.json" \
    --backup-dir "$BACKUP/web-config" "${allow[@]}" || rc=$?
  [[ $rc -eq 0 ]] || die "迁移没有完成（退出码 $rc，原因见上面），新程序没有装，宿主机还是原来的程序。处理后重新运行"
  say 完成 "迁移：每台电脑的勾选、加入记录和浏览账号已就绪${allow[*]:+（表示不了的电脑保持修订 0）}"
fi

# 装程序（主管裁决）：先宿主机和容器的 common，再容器的 code-vault-sync，最后宿主机的 code-vault-snap 和其余程序。
# v2 的 common 也能给 f3d0b72 的程序用：在任何一步停下、定时器恢复以后，每一轮都和 f3d0b72 一样备份，按电脑自己的
# 配置（tests/test_install_order_rounds.py）；只换一边的程序，每一轮都会失败。装的时候拿着 code-vault-snap 的锁：
# 不会有一轮正在跑（第 1 步停了定时器，页面的「立即备份」也会等这把锁）。
LOCK="$(snap_lock)"
install -d -m 0700 "$(dirname "$LOCK")"
exec 9>>"$LOCK"
flock -w "${CODE_VAULT_DEPLOY_LOCK_WAIT:-1800}" 9 || die "有一轮备份 30 分钟还没有结束（拿不到 ${LOCK#"$R"}）。新程序没有装，等它结束后再运行"
put "$REPO/system/code_vault_common.py" "$SBIN/code_vault_common.py" 0644
ct_put "$SYNC_CTID" "$REPO/system/code_vault_common.py" /usr/local/bin/code_vault_common.py 0644
ct_put "$SYNC_CTID" "$REPO/system/code-vault-sync" /usr/local/bin/code-vault-sync 0755
say 完成 "同步容器里的程序已更新"
for f in code-vault-snap code-vault-gate code-vault-intake code-vault-live; do put "$REPO/system/$f" "$SBIN/$f" 0755; done
exec 9>&-
pct exec "$SYNC_CTID" -- install -d -o root -g root -m 0755 /var/lib/code-vault-browse

# ---------- 4. 只读小接口和请求处理 ----------
id cvgate >/dev/null 2>&1 || {
  useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin --comment "Code vault read-only gate" cvgate
  say 新建 "账号 cvgate（只跑只读小接口）"
}
install -d -m 0755 "$WEB" "$WEB/config" "$WEB/request" "$WEB/status" "$WEB/join" "$WEB/result" "$WEB/sources" "$SOCK"
install -d -m 0700 "$WEB/queue"
own cvgate:cvgate "$WEB/queue" "$SOCK"
for u in code-vault-gate.service code-vault-intake.path code-vault-intake.service code-vault-live.socket \
         code-vault-live.service; do
  put "$REPO/deploy/pve/$u" "$UNITS/$u" 0644
done
DROPIN="$UNITS/code-vault-gate.service.d"
apply_hardening() {
  if [[ "$GATE_HARDENING" == on ]]; then
    put "$REPO/deploy/pve/code-vault-gate-hardening.conf" "$DROPIN/10-hardening.conf" 0644
    # 同步容器的根文件系统如果在宿主机上直接可见（ZFS 存储），也对小接口隐藏：拉取密钥在那里面
    local vol path
    vol="$(pct config "$SYNC_CTID" | sed -n 's/^rootfs: \([^,]*\).*/\1/p')"
    path="$(pvesm path "$vol" 2>/dev/null || true)"
    if [[ -n "$path" && -d "$path" ]]; then
      printf '[Service]\nInaccessiblePaths=-%s\n' "$path" > "$DROPIN/20-sync-rootfs.conf"
    fi
  else
    rm -f "$DROPIN/10-hardening.conf" "$DROPIN/20-sync-rootfs.conf"
  fi
  systemctl daemon-reload
  systemctl enable code-vault-gate.service code-vault-intake.path code-vault-live.socket >/dev/null
  systemctl restart code-vault-gate.service
  systemctl start code-vault-intake.path code-vault-live.socket
  systemctl try-restart code-vault-live.service   # 已经在跑的换成新程序；没在跑的等第一次请求时由 socket 启动
}
apply_hardening
gate_selftest() { # 小接口能否列出一个现有时间点的内容。0 能；1 不能；2 还没有时间点可测
  [[ -z "$R" ]] || return "${CODE_VAULT_DEPLOY_SELFTEST:-2}"
  sleep 2
  python3 -B "$REPO/deploy/pve/gate-probe.py" "$SOCK/gate.sock" browse >/dev/null
}
rc=0; gate_selftest || rc=$?
if [[ $rc -eq 1 && "$GATE_HARDENING" == on ]]; then
  GATE_HARDENING=off
  apply_hardening
  rc=0; gate_selftest || rc=$?
  [[ $rc -eq 1 ]] || say 注意 "这台宿主机上，小接口在独立的挂载环境里看不到快照内容，已改为不用那组加固选项（见 docs/pve-deploy.md「小接口的加固」）"
fi
case $rc in
  0) say 完成 "只读小接口已启动，能读到现有的时间点（加固：$GATE_HARDENING）" ;;
  2) say 完成 "只读小接口已启动（加固：$GATE_HARDENING）。现在还没有时间点可测，第一次备份后请运行 deploy/pve/verify.sh" ;;
  *) say 注意 "只读小接口读不到时间点。运行 journalctl -u code-vault-gate -n 50 查看原因" ;;
esac

# ---------- 5. 网页容器（独立、非特权、不放任何密钥） ----------
if ct_exists "$WEB_CTID"; then
  say 跳过 "网页容器 $WEB_CTID 已存在"
else
  pct create "$WEB_CTID" "$(pick_template)" --hostname vault-web --unprivileged 1 --cores 1 --memory 256 --swap 128 \
    --rootfs "$STORAGE:2" --net0 "name=eth0,bridge=$BRIDGE,ip=$WEB_IP,gw=$GW" --features nesting=0 --onboot 1
  say 新建 "网页容器 $WEB_CTID（非特权）"
fi
WEB_CFG="$(pct config "$WEB_CTID")"
grep -q '^unprivileged: 1' <<<"$WEB_CFG" || die "容器 $WEB_CTID 不是非特权容器，不能用来跑网页"
grep -q '^hostname: vault-web' <<<"$WEB_CFG" || die "容器 $WEB_CTID 不是这个脚本建的网页容器（主机名不是 vault-web）。换一个没有用过的 WEB_CTID"
OTHER_MP="$(grep -E '^(mp[0-9]+|lxc\.mount\.entry)' <<<"$WEB_CFG" | grep -v "mp=/srv/code-vault-gate" || true)"
[[ -z "$OTHER_MP" ]] || die "网页容器 $WEB_CTID 里有别的挂载点，不能继续（它只能挂小接口的目录）：$OTHER_MP"
if ! grep -q 'mp=/srv/code-vault-gate' <<<"$WEB_CFG"; then
  pct set "$WEB_CTID" -mp0 "$HOST_SOCK,mp=/srv/code-vault-gate,ro=1"
  ! ct_running "$WEB_CTID" || pct reboot "$WEB_CTID"
  say 完成 "网页容器只挂了小接口的目录（只读）"
fi
ct_start "$WEB_CTID"
pct exec "$WEB_CTID" -- bash -euo pipefail -c '
  command -v python3 >/dev/null || { apt-get update; apt-get install -y --no-install-recommends python3; }
  python3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"
  id vaultweb >/dev/null 2>&1 || useradd --system --no-create-home --home-dir /var/lib/vault-web --shell /usr/sbin/nologin vaultweb
  install -d -o vaultweb -g vaultweb -m 0700 /var/lib/vault-web
  install -d -o root -g root -m 0755 /opt'
tar -C "$REPO" --exclude='__pycache__' --owner=0 --group=0 -cf "$TMP/app.tar" vault_web snapshot_ui web/pve deploy/pc \
  system/zfs-vault-agent system/code_vault_common.py system/code-vault-restore system/zfs-autosnap \
  system/zfs-autosnap-admin system/org.ppbox.zfs-autosnap.policy
printf 'VAULT_WEB_LISTEN=0.0.0.0:%s\nVAULT_WEB_PUBLIC_URL=%s\n' "$WEB_PORT" "$WEB_URL" > "$TMP/vault-web.env"
pct push "$WEB_CTID" "$TMP/app.tar" /opt/snapshot-ui.tar --perms 0600
ct_put "$WEB_CTID" "$TMP/vault-web.env" /etc/vault-web.env 0644
ct_put "$WEB_CTID" "$REPO/deploy/pve/vault-web.service" /etc/systemd/system/vault-web.service 0644
pct exec "$WEB_CTID" -- bash -euo pipefail -c '
  rm -rf /opt/snapshot-ui.new
  install -d -o root -g root -m 0755 /opt/snapshot-ui.new
  tar -C /opt/snapshot-ui.new -xf /opt/snapshot-ui.tar
  chmod -R go-w /opt/snapshot-ui.new
  rm -rf /opt/snapshot-ui.old
  [ ! -d /opt/snapshot-ui ] || mv /opt/snapshot-ui /opt/snapshot-ui.old
  mv /opt/snapshot-ui.new /opt/snapshot-ui
  rm -f /opt/snapshot-ui.tar
  systemctl daemon-reload
  systemctl enable vault-web.service >/dev/null 2>&1
  systemctl restart vault-web.service'
say 完成 "网页程序已装进容器 $WEB_CTID"
NEW_PASSWORD=""
if ! pct exec "$WEB_CTID" -- test -s /var/lib/vault-web/auth.json; then
  NEW_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(12))')"
  printf '%s\n' "$NEW_PASSWORD" | pct exec "$WEB_CTID" -- runuser -u vaultweb -- env VAULT_WEB_STATE=/var/lib/vault-web \
    PYTHONPATH=/opt/snapshot-ui python3 -B -m vault_web set-password >/dev/null
fi

# ---------- 5b. 用每台电脑的浏览账号试列一次根目录（设计 §9；Q2：rsync 不是 3.5.2 时以这次的结果为准） ----------
names() { python3 -B -c 'import json, sys; print("\n".join(sorted(json.load(open(sys.argv[1], encoding="utf-8")).get("sources", {}))))' "$1"; }
UNMIGRATED=""
[[ ! -f "$TMP/plan.json" ]] || UNMIGRATED="$(python3 -B -c 'import json, sys; print(" ".join(i["name"] for i in json.load(open(sys.argv[1], encoding="utf-8"))["plan"] if i["status"] != "ok"))' "$TMP/plan.json")"
while read -r name; do
  [[ -n "$name" ]] || continue
  if answer="$("${MIG[@]}" python3 -B "$SBIN/code-vault-live" --once \
       "{\"v\": 1, \"verb\": \"ls\", \"source\": \"$name\", \"root_index\": 0, \"rel\": \"\"}" 2>/dev/null)"; then
    say 试列 "$name：以 vb-$name 的身份列出了根目录"
  else
    say 注意 "$name：以 vb-$name 的身份试列根目录没有成功（${answer:-没有回答}）。电脑在线时运行 bash deploy/pve/verify.sh 再试"
  fi
done < <(names "$CONF/snap.json")

# ---------- 6. 记录这次部署，重新启用定时备份 ----------
python3 -B - "$RECORD" "$WEB_CTID" "$WEB_IP" "$GW" "$WEB_PORT" "$GATE_HARDENING" "${FIRST_BACKUP:-}" "${BACKUP#"$R"}" "$MODE" \
  "$REPO_SNAP" "$RSYNC_VERSION" "$PROGRAMS" "$UNMIGRATED" <<'PY'
import json, os, sys
path, ctid, ip, gw, port, hardening, first, last, mode, snap_sha, rsync, programs, unmigrated = sys.argv[1:14]
try:
    rec = json.load(open(path, encoding="utf-8"))
except (OSError, ValueError):
    rec = {}
rec.update({"web_ctid": int(ctid), "web_ip": ip, "gw": gw, "web_port": int(port), "gate_hardening": hardening, "last_backup": last})
rec.setdefault("installed_as", mode)
if first:
    rec["first_backup"] = first
# what this install put on the host (install.sh tells a v2 it installed from an unknown program by this list),
# the rsync client found in the sync container (verify.sh prints it), the branch it migrated by and who is not migrated
known = rec.get("v2_snap_sha256") if isinstance(rec.get("v2_snap_sha256"), list) else []
rec["v2_snap_sha256"] = known + ([snap_sha] if snap_sha not in known else [])
rec.update({"sync_rsync_version": rsync or None, "migrated_from": programs, "unmigrated": unmigrated.split()})
with open(path + ".new", "w", encoding="utf-8") as fh:
    json.dump(rec, fh, indent=2)
    fh.write("\n")
os.chmod(path + ".new", 0o644)
os.rename(path + ".new", path)
PY
systemctl daemon-reload
resume_timer
say 完成 "定时备份已启用"

echo
echo "保险库页面：$WEB_URL"
if [[ -n "$NEW_PASSWORD" ]]; then
  echo "登录密码：$NEW_PASSWORD   （只显示这一次，请记下。改密码见 docs/pve-deploy.md）"
else
  echo "登录密码没有变。"
fi
if [[ "$MODE" == upgrade ]]; then
  echo "下一步：打开页面，点「添加电脑」，电脑名和根目录填现有的（例如 desktop 和 /data），在那台电脑上运行生成的命令。"
else
  echo "下一步：打开页面，点「添加电脑」，在电脑上运行生成的命令。"
fi
if [[ -n "$UNMIGRATED" ]]; then
  echo "这些电脑没有迁移，保持修订 0：$UNMIGRATED。在页面上先勾选再保存，之前沿用电脑自己的目录（原因见上面「表示不了」）。"
fi
echo "检查部署：bash deploy/pve/verify.sh"
