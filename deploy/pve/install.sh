#!/usr/bin/env bash
# 在 PVE 宿主机上部署（或升级）保险库页面。以 root 在仓库目录里运行，可以重复运行：
#
#   已有保险库（迁移）：  WEB_CTID=121 WEB_IP=192.168.1.61/24 GW=192.168.1.1 bash deploy/pve/install.sh
#   全新的 PVE：          再加上 SYNC_CTID=120 SYNC_IP=192.168.1.60/24 VAULT_QUOTA=180G
#
# 它做的事：升级宿主机和同步容器里的程序（旧文件先备份）；装只读小接口 code-vault-gate 和请求处理
# code-vault-intake；新建一个独立的非特权容器跑网页。它不删除、不改动任何数据集和快照。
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
put() { # put 源 目标 权限 ：内容相同就跳过
  if same "$1" "$2"; then return 0; fi
  install -D -m "$3" "$1" "$2"
  say 安装 "${2#"$R"}"
}

# ---------- 0. 检查 ----------
[[ -n "$R" || $EUID -eq 0 ]] || die "请用 root 运行"
for c in pct zfs python3 systemctl pveam pvesm lvs; do
  command -v "$c" >/dev/null || die "没有找到 $c。这个脚本要在 PVE 宿主机上运行"
done
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' || die "宿主机的 Python 低于 3.11（需要 PVE 8 或更新）"
for f in system/code-vault-snap system/code-vault-sync system/code-vault-gate system/code-vault-intake \
         system/code_vault_common.py vault_web/server.py web/pve/index.html deploy/pc/join.py; do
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
trap resume_timer EXIT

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
  put "$REPO/system/code-vault-snap.service" "$UNITS/code-vault-snap.service" 0644
  put "$REPO/system/code-vault-snap.timer" "$UNITS/code-vault-snap.timer" 0644
fi

# ---------- 3. 备份现在的程序和快照清单，再装新程序 ----------
n=1; while [[ -e "$BACKUP" ]]; do n=$((n + 1)); BACKUP="$STATE/backup/$STAMP-$n"; done
install -d -m 0700 "$BACKUP/host" "$BACKUP/ct"
for f in code-vault-snap code_vault_common.py code-vault-gate code-vault-intake; do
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

put "$REPO/system/code_vault_common.py" "$SBIN/code_vault_common.py" 0644
for f in code-vault-snap code-vault-gate code-vault-intake; do put "$REPO/system/$f" "$SBIN/$f" 0755; done
pct push "$SYNC_CTID" "$REPO/system/code_vault_common.py" /usr/local/bin/code_vault_common.py --perms 0644
pct push "$SYNC_CTID" "$REPO/system/code-vault-sync" /usr/local/bin/code-vault-sync --perms 0755
say 完成 "同步容器里的程序已更新"

# ---------- 4. 只读小接口和请求处理 ----------
id cvgate >/dev/null 2>&1 || {
  useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin --comment "Code vault read-only gate" cvgate
  say 新建 "账号 cvgate（只跑只读小接口）"
}
install -d -m 0755 "$WEB" "$WEB/config" "$WEB/request" "$WEB/status" "$WEB/join" "$WEB/result" "$WEB/sources" "$SOCK"
install -d -m 0700 "$WEB/queue"
own cvgate:cvgate "$WEB/queue" "$SOCK"
for u in code-vault-gate.service code-vault-intake.path code-vault-intake.service; do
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
  systemctl enable code-vault-gate.service code-vault-intake.path >/dev/null
  systemctl restart code-vault-gate.service
  systemctl start code-vault-intake.path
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
TMP="$(mktemp -d)"
trap 'rm -rf -- "$TMP"; resume_timer' EXIT
tar -C "$REPO" --exclude='__pycache__' --owner=0 --group=0 -cf "$TMP/app.tar" vault_web snapshot_ui web/pve deploy/pc \
  system/zfs-vault-agent system/code_vault_common.py system/code-vault-restore system/zfs-autosnap \
  system/zfs-autosnap-admin system/org.ppbox.zfs-autosnap.policy
printf 'VAULT_WEB_LISTEN=0.0.0.0:%s\nVAULT_WEB_PUBLIC_URL=%s\n' "$WEB_PORT" "$WEB_URL" > "$TMP/vault-web.env"
pct push "$WEB_CTID" "$TMP/app.tar" /opt/snapshot-ui.tar --perms 0600
pct push "$WEB_CTID" "$TMP/vault-web.env" /etc/vault-web.env --perms 0644
pct push "$WEB_CTID" "$REPO/deploy/pve/vault-web.service" /etc/systemd/system/vault-web.service --perms 0644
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

# ---------- 6. 记录这次部署，重新启用定时备份 ----------
python3 -B - "$RECORD" "$WEB_CTID" "$WEB_IP" "$GW" "$WEB_PORT" "$GATE_HARDENING" "${FIRST_BACKUP:-}" "${BACKUP#"$R"}" "$MODE" <<'PY'
import json, os, sys
path, ctid, ip, gw, port, hardening, first, last, mode = sys.argv[1:10]
try:
    rec = json.load(open(path, encoding="utf-8"))
except (OSError, ValueError):
    rec = {}
rec.update({"web_ctid": int(ctid), "web_ip": ip, "gw": gw, "web_port": int(port), "gate_hardening": hardening, "last_backup": last})
rec.setdefault("installed_as", mode)
if first:
    rec["first_backup"] = first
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
echo "检查部署：bash deploy/pve/verify.sh"
