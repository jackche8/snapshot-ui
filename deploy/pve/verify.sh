#!/usr/bin/env bash
# 检查 PVE 上的保险库页面部署。只读：不改任何配置、数据集和快照。以 root 在仓库目录里运行：
#   bash deploy/pve/verify.sh
set -uo pipefail

R="${CODE_VAULT_DEPLOY_ROOT:-}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CONF="$R/etc/code-vault"
STATE="$R/var/lib/code-vault"
SOCK="$STATE/gate-sock/gate.sock"
FAILS=0
ok() { printf '[通过] %s\n' "$1"; }
bad() { printf '[不对] %s\n' "$1"; FAILS=$((FAILS + 1)); }
note() { printf '[注意] %s\n' "$1"; }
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

[[ -f "$CONF/web.json" ]] || { echo "[停止] 没有找到 $CONF/web.json：还没有运行过 deploy/pve/install.sh" >&2; exit 2; }
WEB_CTID="$(jget "$CONF/web.json" web_ctid)"
WEB_IP="$(jget "$CONF/web.json" web_ip)"
WEB_PORT="$(jget "$CONF/web.json" web_port)"
SYNC_CTID="$(jget "$CONF/snap.json" ctid)"

# 1. 服务
for u in code-vault-gate.service code-vault-intake.path code-vault-snap.timer; do
  if systemctl is-active --quiet "$u"; then ok "$u 在运行"; else bad "$u 没有在运行"; fi
done

# 2. 小接口的进程：不是 root，只有「读文件」这一项特权，没有网络
PID="$(systemctl show -p MainPID --value code-vault-gate.service 2>/dev/null || true)"
if [[ "$PID" =~ ^[1-9][0-9]*$ && -r "$R/proc/$PID/status" ]]; then
  ST="$R/proc/$PID/status"
  uid="$(awk '/^Uid:/ {print $3}' "$ST")"
  cap="$(awk '/^CapEff:/ {print $2}' "$ST")"
  bnd="$(awk '/^CapBnd:/ {print $2}' "$ST")"
  nnp="$(awk '/^NoNewPrivs:/ {print $2}' "$ST")"
  [[ "$uid" != 0 ]] && ok "小接口不是以 root 运行（uid $uid）" || bad "小接口在以 root 运行"
  [[ "$cap" == 0000000000000004 && "$bnd" == 0000000000000004 ]] && ok "小接口只有读文件这一项特权（CAP_DAC_READ_SEARCH）" \
    || bad "小接口的特权不对：CapEff=$cap CapBnd=$bnd（应该都是 0000000000000004）"
  [[ "$nnp" == 1 ]] && ok "小接口不能再获得新特权" || bad "小接口没有设置 NoNewPrivileges"
  if [[ -z "$R" ]]; then
    links="$(nsenter -t "$PID" -n ip -o link 2>/dev/null | grep -vc ' lo:' || true)"
    [[ "$links" == 0 ]] && ok "小接口没有网络" || bad "小接口的环境里有网卡"
    if [[ "$(readlink "/proc/$PID/ns/mnt")" != "$(readlink /proc/1/ns/mnt)" ]]; then
      ok "小接口在独立的挂载环境里（看不到 /etc/pve、/root、宿主机的 SSH 密钥）"
    else
      note "小接口没有用独立的挂载环境（这台宿主机上那样读不到快照，或者安装时设了 GATE_HARDENING=off）。它仍然不是 root，没有网络，也没有写入特权"
    fi
  fi
else
  bad "找不到小接口的进程"
fi
[[ -S "$SOCK" ]] && ok "小接口的入口在 ${SOCK#"$R"}" || bad "没有小接口的入口 ${SOCK#"$R"}"

# 3. 请求目录：小接口只能往 queue 里写，别的目录它写不了
for d in config request status join result sources; do
  owner="$(stat -c %U "$STATE/web/$d" 2>/dev/null || echo 没有)"
  [[ -n "$R" || "$owner" == root ]] || bad "$STATE/web/$d 的属主是 $owner（应该是 root）"
done
[[ -z "$R" ]] && { [[ "$(stat -c %U "$STATE/web/queue" 2>/dev/null)" == cvgate ]] && ok "请求目录的属主正确" || bad "$STATE/web/queue 的属主不是 cvgate"; }

# 4. 网页容器：非特权；只挂了小接口的目录，而且只读；里面没有任何密钥，也看不到保险库
CFG="$(pct config "$WEB_CTID" 2>/dev/null || true)"
if [[ -z "$CFG" ]]; then
  bad "没有网页容器 $WEB_CTID"
else
  grep -q '^unprivileged: 1' <<<"$CFG" && ok "网页容器 $WEB_CTID 是非特权容器" || bad "网页容器 $WEB_CTID 不是非特权容器"
  mounts="$(grep -E '^(mp[0-9]+|lxc\.mount\.entry)' <<<"$CFG" || true)"
  if [[ "$(wc -l <<<"$mounts")" == 1 ]] && grep -q 'mp=/srv/code-vault-gate' <<<"$mounts" && grep -q 'ro=1' <<<"$mounts" \
     && grep -q '/var/lib/code-vault/gate-sock,' <<<"$mounts"; then
    ok "网页容器只挂了小接口的目录，而且是只读"
  else
    bad "网页容器的挂载点不对：${mounts:-没有}"
  fi
  [[ "$WEB_CTID" != "$SYNC_CTID" ]] && ok "网页容器和同步容器是两个容器（$WEB_CTID 和 $SYNC_CTID）" || bad "网页容器和同步容器是同一个"
  if pct status "$WEB_CTID" 2>/dev/null | grep -q running; then
    keys="$(pct exec "$WEB_CTID" -- find / -xdev \( -name 'pull_key*' -o -name 'report_key*' -o -name 'id_*' \) -not -path '/proc/*' -not -path '/usr/share/*' 2>/dev/null || true)"
    [[ -z "$keys" ]] && ok "网页容器里没有拉取密钥，也没有任何 SSH 私钥" || bad "网页容器里有密钥文件：$keys"
    pct exec "$WEB_CTID" -- test -e /mirror 2>/dev/null && bad "网页容器里有 /mirror" || ok "网页容器里看不到保险库的数据"
    pct exec "$WEB_CTID" -- systemctl is-active --quiet vault-web.service && ok "网页服务在运行" || bad "网页服务没有在运行（pct exec $WEB_CTID -- journalctl -u vault-web -n 50）"
    pct exec "$WEB_CTID" -- test -s /var/lib/vault-web/auth.json 2>/dev/null && ok "登录密码已经设置" \
      || note "还没有设置登录密码：现在就打开页面设置（第一个打开页面的人设置密码）"
    wuid="$(pct exec "$WEB_CTID" -- systemctl show -p User --value vault-web.service 2>/dev/null || true)"
    [[ "$wuid" == vaultweb ]] && ok "网页服务不是以 root 运行" || bad "网页服务的运行账号是「$wuid」（应该是 vaultweb）"
  else
    bad "网页容器 $WEB_CTID 没有在运行"
  fi
fi

# 5. 小接口拒绝一切删除、解锁、改保留期的请求和越界路径；能浏览现有的时间点
if [[ -S "$SOCK" ]]; then
  out="$(python3 -B "$REPO/deploy/pve/gate-probe.py" "$SOCK" redlines 2>&1)" && ok "$out" || bad "$out"
  out="$(python3 -B "$REPO/deploy/pve/gate-probe.py" "$SOCK" browse 2>&1)"; rc=$?
  case $rc in
    0) while IFS= read -r line; do ok "$line"; done <<<"$out" ;;
    2) note "还没有时间点可以测试浏览。第一次备份完成后再运行一次这个脚本" ;;
    *) bad "$out" ;;
  esac
fi

# 6. 网页：没有登录时什么都不给（没有密码时只能设置密码）；没有删除类的地址
if [[ -n "$WEB_IP" && -z "$R" ]]; then
  python3 -B - "http://${WEB_IP%/*}:$WEB_PORT" <<'PY' && ok "网页没有登录时不给任何数据，也没有删除、解锁、单独改保留期的地址" || bad "网页的检查没有通过（见上面一行）"
import sys, urllib.request, urllib.error
base = sys.argv[1]
def status(method, path):
    req = urllib.request.Request(base + path, method=method, data=b"{}" if method != "GET" else None,
                                 headers={"Content-Type": "application/json", "X-Requested-With": "vault-web"})
    try:
        return urllib.request.urlopen(req, timeout=15).status
    except urllib.error.HTTPError as exc:
        return exc.code
    except OSError as exc:
        print(f"连不上 {base}：{exc}")
        sys.exit(1)
bad = []
for path in ("/api/overview", "/api/settings"):
    if status("GET", path) != 401:
        bad.append(f"GET {path} 没有要求登录")
if status("POST", "/api/settings") != 401 or status("POST", "/api/password") != 401:
    bad.append("没有登录也能改全局配置或登录密码")
for method, path in (("DELETE", "/api/snapshots"), ("POST", "/api/snapshots/delete"), ("POST", "/api/release"),
                     ("POST", "/api/retention"), ("POST", "/api/destroy"), ("PUT", "/api/overview")):
    if status(method, path) < 400:
        bad.append(f"{method} {path} 没有被拒绝")
print("；".join(bad)) if bad else None
sys.exit(1 if bad else 0)
PY
fi

# 7. 安装前记下的时间点现在还在不在（被删的只应该是保留规则到期的）
LAST="$(jget "$CONF/web.json" last_backup)"
if [[ -n "$LAST" && -d "$R$LAST" ]]; then
  python3 -B - "$CONF/snap.json" <<'PY' | while read -r name dataset; do
import json, sys
for name, entry in sorted(json.load(open(sys.argv[1], encoding="utf-8")).get("sources", {}).items()):
    print(name, entry["dataset"])
PY
    before="$R$LAST/snapshots-$name.txt"
    [[ -s "$before" ]] || continue
    now="$(zfs list -H -t snapshot -o name -d 1 "$dataset" 2>/dev/null || true)"
    gone="$(grep -vxFf <(printf '%s\n' "$now") "$before" || true)"
    total="$(wc -l < "$before")"
    if [[ -z "$gone" ]]; then
      ok "$name：安装前的 $total 个时间点都还在"
    else
      note "$name：安装前的 $total 个时间点里，下面这些已经不在（应该只有超过保留期的；不是的话请停下来查）："
      printf '       %s\n' $gone
    fi
  done
fi

echo
if [[ $FAILS -eq 0 ]]; then echo "检查完成：没有发现问题。"; else echo "检查完成：有 $FAILS 项不对。"; fi
exit $((FAILS > 0))
