#!/usr/bin/env bash
# 一键卸载 PVE 宿主机上的备份保险库运行组件，并将每台电脑的数据集只读封存到 vault/archive/。
# 以 root 在源码包目录里运行（建议先 --check 只读确认）：
#
#   bash deploy/pve/uninstall.sh --check   只读：列出要停的服务、要封存的数据集、要销毁的容器和要挪走的文件
#   bash deploy/pve/uninstall.sh           正式卸载
#
# 顺序：停触发器与常驻服务并等待在途备份与页面请求结束 → 调源码包里的 code-vault-intake remove --json
# 逐台封存数据集 → 核对 vault/sources 无残留 → 解绑绝对路径绑定挂载后销毁同步/网页容器
# → 宿主机程序/单元/配置/状态（含 /var/lib/code-vault/archive/）挪到 /root/code-vault-old-<日期>/
# → 删除 cvgate 账号。绝不删除任何 ZFS 快照、数据集或存储池；卸载后可直接运行 install.sh 全新重装。
set -euo pipefail

R="${CODE_VAULT_DEPLOY_ROOT:-}"   # 仅测试用：所有宿主机路径放到这个目录下
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CONF="$R/etc/code-vault"
STATE="$R/var/lib/code-vault"
WEB="$STATE/web"
SBIN="$R/usr/local/sbin"
UNITS="$R/etc/systemd/system"
ROOT_DIR="$R/root"
TODAY="${CODE_VAULT_UNINSTALL_DATE:-$(date +%Y%m%d)}"
if [[ -n "$R" && -n "${CODE_VAULT_DEPLOY_INTAKE:-}" ]]; then
  INTAKE="$CODE_VAULT_DEPLOY_INTAKE"
else
  INTAKE="$REPO/system/code-vault-intake"
fi

# shellcheck source=lib.sh
. "$REPO/deploy/pve/lib.sh"   # say die jget

CHECK=0
for arg in "$@"; do
  case "$arg" in
    --check) CHECK=1 ;;
    *) die "不认识的参数 $arg（只有 --check）" ;;
  esac
done

STOPS=()
stop_or_note() { if [[ $CHECK == 1 ]]; then say 检查 "卸载会在这里停下：$*"; STOPS+=("$*"); else die "$*"; fi; }
ct_exists() { pct status "$1" >/dev/null 2>&1; }
ct_running() { pct status "$1" 2>/dev/null | grep -q running; }

SBIN_FILES=(code-vault-snap code_vault_common.py code-vault-gate code-vault-intake code-vault-live)
UNIT_ITEMS=(code-vault-snap.service code-vault-snap.timer code-vault-gate.service code-vault-gate.service.d
            code-vault-intake.path code-vault-intake.service code-vault-live.socket code-vault-live.service)
DISABLE_UNITS=(code-vault-snap.timer code-vault-intake.path code-vault-live.socket code-vault-gate.service)
STOP_UNITS=(code-vault-live.service)

# ---------- 0. 只读预检 ----------
[[ -n "$R" || $EUID -eq 0 ]] || die "请用 root 运行"
for c in pct zfs python3 systemctl id userdel flock; do
  type -P "$c" >/dev/null || die "没有找到 $c。这个脚本要在 PVE 宿主机上运行"   # type -P：只认 PATH 里的程序（lib.sh 的 pct 是函数）
done
[[ -f "$INTAKE" ]] || die "仓库不完整，缺少 system/code-vault-intake"

FOUND_ANY=0
for p in "$CONF" "$STATE"; do [[ ! -e "$p" ]] || FOUND_ANY=1; done
for f in "${SBIN_FILES[@]}"; do [[ ! -e "$SBIN/$f" ]] || FOUND_ANY=1; done
for u in "${UNIT_ITEMS[@]}"; do [[ ! -e "$UNITS/$u" ]] || FOUND_ANY=1; done
! id cvgate >/dev/null 2>&1 || FOUND_ANY=1
[[ $FOUND_ANY == 1 ]] || die "这台宿主机上没有找到已安装的保险库组件，什么都没有改"

SYNC_CTID=""
WEB_CTID=""
WEB_IP=""
GW=""
WEB_PORT=""
SYNC_IP=""
BRIDGE=""
STORAGE=""
VAULT_PARENT="vault/sources"
ARCHIVE_PARENT="vault/archive"
THINPOOL=""
SOURCE_NAMES=()
SOURCE_DATASETS=()

load_snap_json() {
  SYNC_CTID=""
  VAULT_PARENT="vault/sources"
  ARCHIVE_PARENT="vault/archive"
  THINPOOL=""
  SOURCE_NAMES=()
  SOURCE_DATASETS=()
  [[ -f "$CONF/snap.json" ]] || return 0
  local snap_info
  snap_info="$(python3 -B - "$REPO/system" "$CONF/snap.json" <<'PY'
import json, re, sys
sys.path.insert(0, sys.argv[1])
import code_vault_common as cvc
try:
    cfg = json.load(open(sys.argv[2], encoding="utf-8"))
except (OSError, ValueError) as exc:
    sys.exit(f"读不懂 {sys.argv[2]}：{exc}")
if not isinstance(cfg, dict):
    sys.exit(f"{sys.argv[2]} 不是 JSON 对象")
ctid = cfg.get("ctid")
if isinstance(ctid, bool) or not isinstance(ctid, int) or ctid < 1 or ctid > 999999999:
    sys.exit(f"{sys.argv[2]} 里的 ctid 不合法：{ctid!r}")
parent = cfg.get("parent_dataset") or "vault/sources"
if not isinstance(parent, str) or not cvc.is_valid_dataset_name(parent):
    sys.exit(f"{sys.argv[2]} 里的 parent_dataset 不合法：{parent!r}")
sources = cfg.get("sources")
if not isinstance(sources, dict):
    sys.exit(f"{sys.argv[2]} 里的 sources 不是对象")
print(f"CTID\t{ctid}")
print(f"PARENT\t{parent}")
thinpool = cfg.get("thinpool")
if isinstance(thinpool, str) and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", thinpool):
    print(f"THINPOOL\t{thinpool}")
for name, entry in sorted(sources.items()):
    if cvc.validate_source_name(name)[1]:
        sys.exit(f"{sys.argv[2]} 里有不合法的电脑名：{name!r}")
    ds = entry.get("dataset") if isinstance(entry, dict) else None
    if not isinstance(ds, str) or not cvc.is_valid_dataset_name(ds):
        sys.exit(f"{sys.argv[2]} 里 {name} 的 dataset 不合法：{ds!r}")
    print(f"SRC\t{name}\t{ds}")
PY
)" || return 1
  local kind a b
  while IFS=$'\t' read -r kind a b; do
    case "$kind" in
      CTID) SYNC_CTID="$a" ;;
      PARENT) VAULT_PARENT="$a" ;;
      THINPOOL) THINPOOL="$a" ;;
      SRC) SOURCE_NAMES+=("$a"); SOURCE_DATASETS+=("$b") ;;
    esac
  done <<<"$snap_info"
  ARCHIVE_PARENT="${VAULT_PARENT%/*}/archive"  # same rule as code-vault-intake _archive_parent: the parent dataset's sibling
}

load_snap_json || stop_or_note "无法解析 /etc/code-vault/snap.json（原因见上面）"

if [[ -f "$CONF/web.json" ]]; then
  WEB_INFO="$(python3 -B - "$CONF/web.json" <<'PY'
import json, re, sys
try:
    rec = json.load(open(sys.argv[1], encoding="utf-8"))
except (OSError, ValueError) as exc:
    sys.exit(f"读不懂 {sys.argv[1]}：{exc}")
if not isinstance(rec, dict):
    sys.exit(f"{sys.argv[1]} 不是 JSON 对象")
ctid = rec.get("web_ctid")
if ctid is not None:
    if isinstance(ctid, bool) or not isinstance(ctid, int) or ctid < 1 or ctid > 999999999:
        sys.exit(f"{sys.argv[1]} 里的 web_ctid 不合法：{ctid!r}")
    print(f"CTID\t{ctid}")
web_ip = rec.get("web_ip")
if isinstance(web_ip, str) and re.fullmatch(r"([0-9]{1,3}\.){3}[0-9]{1,3}/[0-9]{1,2}", web_ip):
    print(f"IP\t{web_ip}")
gw = rec.get("gw")
if isinstance(gw, str) and re.fullmatch(r"([0-9]{1,3}\.){3}[0-9]{1,3}", gw):
    print(f"GW\t{gw}")
port = rec.get("web_port")
if not isinstance(port, bool) and isinstance(port, (int, str)) and re.fullmatch(r"[0-9]{2,5}", str(port)):
    print(f"PORT\t{port}")
PY
)" || stop_or_note "无法解析 /etc/code-vault/web.json（原因见上面）"
  while IFS=$'\t' read -r kind val; do
    case "$kind" in
      CTID) WEB_CTID="$val" ;;
      IP) WEB_IP="$val" ;;
      GW) GW="$val" ;;
      PORT) WEB_PORT="$val" ;;
    esac
  done <<<"$WEB_INFO"
fi

if [[ -n "$SYNC_CTID" && -n "$WEB_CTID" && "$SYNC_CTID" == "$WEB_CTID" ]]; then
  stop_or_note "同步容器与网页容器编号相同（$SYNC_CTID），配置异常"
fi

# 停服务、销毁容器前从 pct config 只读补齐网络与存储信息（用于生成可直接照抄的重装命令）
read_ct_net() { # read_ct_net <ctid> ：只读输出 KEY\tVALUE（IP/GW/BRIDGE/STORAGE）
  local ctid="$1" cfg
  [[ -n "$ctid" ]] && ct_exists "$ctid" || return 0
  cfg="$(pct config "$ctid" 2>/dev/null)" || return 0
  python3 -B - "$cfg" <<'PY'
import re, sys
cidr_re = re.compile(r"^([0-9]{1,3}\.){3}[0-9]{1,3}/[0-9]{1,2}$")
ip_re = re.compile(r"^([0-9]{1,3}\.){3}[0-9]{1,3}$")
name_re = re.compile(r"^[A-Za-z0-9_.-]+$")
ip = gw = bridge = storage = ""
for raw in sys.argv[1].splitlines():
    line = raw.strip()
    if not line or line.startswith("#"):
        continue
    if line.startswith("[") and line.endswith("]"):
        break
    if line.startswith("net0:"):
        for part in line.split(":", 1)[1].split(","):
            part = part.strip()
            if part.startswith("ip=") and cidr_re.fullmatch(part[3:].strip()):
                ip = part[3:].strip()
            elif part.startswith("gw=") and ip_re.fullmatch(part[3:].strip()):
                gw = part[3:].strip()
            elif part.startswith("bridge=") and name_re.fullmatch(part[7:].strip()):
                bridge = part[7:].strip()
    elif line.startswith("rootfs:"):
        spec = line.split(":", 1)[1].strip()
        first = spec.split(",", 1)[0].strip()
        if first.startswith("volume="):
            first = first[7:].strip()
        if ":" in first:
            cand = first.split(":", 1)[0].strip()
            if name_re.fullmatch(cand):
                storage = cand
if ip:
    print(f"IP\t{ip}")
if gw:
    print(f"GW\t{gw}")
if bridge:
    print(f"BRIDGE\t{bridge}")
if storage:
    print(f"STORAGE\t{storage}")
PY
}

if [[ -n "$WEB_CTID" ]]; then
  while IFS=$'\t' read -r k v; do
    case "$k" in
      IP) [[ -n "$WEB_IP" ]] || WEB_IP="$v" ;;
      GW) [[ -n "$GW" ]] || GW="$v" ;;
      BRIDGE) [[ -n "$BRIDGE" ]] || BRIDGE="$v" ;;
      STORAGE) [[ -n "$STORAGE" ]] || STORAGE="$v" ;;
    esac
  done < <(read_ct_net "$WEB_CTID")
fi
if [[ -n "$SYNC_CTID" ]]; then
  while IFS=$'\t' read -r k v; do
    case "$k" in
      IP) [[ -n "$SYNC_IP" ]] || SYNC_IP="$v" ;;
      GW) [[ -n "$GW" ]] || GW="$v" ;;
      BRIDGE) [[ -n "$BRIDGE" ]] || BRIDGE="$v" ;;
      STORAGE) [[ -n "$STORAGE" ]] || STORAGE="$v" ;;
    esac
  done < <(read_ct_net "$SYNC_CTID")
fi

# 检查容器主机名与活跃挂载点：只允许绝对路径绑定挂载（拒绝非绝对路径存储卷和 lxc.mount.entry）
inspect_ct_mounts() { # inspect_ct_mounts <ctid> <expected_hostname> ：成功打印每行 "mpN\t<source>"，失败写 stderr 返回 1
  local ctid="$1" expected="$2" cfg
  cfg="$(pct config "$ctid" 2>&1)" || { printf '读不到容器 %s 的配置：%s\n' "$ctid" "$cfg" >&2; return 1; }
  python3 -B - "$ctid" "$expected" "$cfg" <<'PY'
import re, sys
ctid, expected, cfg_text = sys.argv[1], sys.argv[2], sys.argv[3]
hostname = None
mounts = []
seen = set()
for raw in cfg_text.splitlines():
    line = raw.strip()
    if not line or line.startswith("#"):
        continue
    if line.startswith("[") and line.endswith("]"):
        break  # Proxmox snapshot/pending sections start here
    if line.startswith("hostname:"):
        hostname = line.split(":", 1)[1].strip()
        continue
    if line.startswith("lxc.mount.entry"):
        sys.exit(f"容器 {ctid} 含有手工挂载项 {line!r}，拒绝自动销毁")
    m = re.match(r"^(mp[0-9]+)\s*:\s*(.+)$", line)
    if not m:
        continue
    key, spec = m.group(1), m.group(2).strip()
    if key in seen:
        sys.exit(f"容器 {ctid} 有重复挂载点 {key}")
    seen.add(key)
    parts = [p.strip() for p in spec.split(",") if p.strip()]
    vol = None
    for idx, tok in enumerate(parts):
        if tok.startswith("volume="):
            vol = tok[7:].strip()
        elif idx == 0 and "=" not in tok:
            vol = tok
    if not vol or not vol.startswith("/") or ".." in vol.split("/"):
        sys.exit(f"容器 {ctid} 的 {key}（{vol or spec}）不是绝对路径绑定挂载，pct destroy 会永久删除存储卷，已停止")
    mounts.append((key, vol))
if hostname != expected:
    sys.exit(f"容器 {ctid} 的主机名是 {hostname!r}，不是预期的 {expected!r}，拒绝销毁")
for key, vol in mounts:
    print(f"{key}\t{vol}")
PY
}

check_container() {
  local ctid="$1" expected="$2" label="$3"
  [[ -n "$ctid" ]] || return 0
  if ! ct_exists "$ctid"; then
    if [[ "$label" == "同步容器" && ${#SOURCE_NAMES[@]} -gt 0 ]]; then
      stop_or_note "同步容器 $ctid 不存在，但 snap.json 里还有未封存的电脑（${SOURCE_NAMES[*]}），无法调用 code-vault-intake remove"
    else
      say 计划 "${label} $ctid 不存在，跳过（不检查主机名和挂载点）"
    fi
    return 0
  fi
  local mp_out status_word start_note=""
  if ! mp_out="$(inspect_ct_mounts "$ctid" "$expected" 2>&1)"; then
    stop_or_note "$mp_out"
    return 0
  fi
  status_word="已停止"
  if ct_running "$ctid"; then
    status_word="运行中"
  elif [[ "$label" == "同步容器" && ${#SOURCE_NAMES[@]} -gt 0 ]]; then
    start_note="正式卸载时将先 pct start $ctid 执行封存，再"
  fi
  local mp_desc="无挂载点"
  if [[ -n "$mp_out" ]]; then
    mp_desc="$(awk -F'\t' '{printf "%s%s(%s)", (NR>1?", ":""), $1, $2}' <<<"$mp_out")"
  fi
  say 计划 "${label} $ctid（$expected，$status_word）：${start_note}先解绑 [$mp_desc]，再 pct destroy $ctid"
}

if zfs list -H -o name "$ARCHIVE_PARENT" >/dev/null 2>&1; then
  say 计划 "封存父数据集 $ARCHIVE_PARENT 已存在，将直接复用"
else
  say 计划 "封存父数据集 $ARCHIVE_PARENT 尚不存在，封存第一台电脑时由 code-vault-intake remove 创建"
fi

if [[ ${#SOURCE_NAMES[@]} -gt 0 ]]; then
  for i in "${!SOURCE_NAMES[@]}"; do
    say 计划 "封存电脑 ${SOURCE_NAMES[$i]}（${SOURCE_DATASETS[$i]}）→ 调用 code-vault-intake remove --name ${SOURCE_NAMES[$i]} --json（封存到 $ARCHIVE_PARENT/${SOURCE_NAMES[$i]}-$TODAY）"
  done
else
  say 计划 "snap.json 中没有已登记的电脑，无需调用 code-vault-intake remove"
fi

# 检查 vault/sources 下是否有未登记在 snap.json 里的孤儿数据集（只读 zfs list）
VAULT_PARENT_EXISTS=0
if zfs list -H -o name "$VAULT_PARENT" >/dev/null 2>&1; then
  VAULT_PARENT_EXISTS=1
  ORPHANS=()
  while IFS= read -r ds; do
    [[ -n "$ds" && "$ds" != "$VAULT_PARENT" ]] || continue
    known=0
    for reg in "${SOURCE_DATASETS[@]}"; do
      [[ "$ds" != "$reg" ]] || { known=1; break; }
    done
    [[ $known == 1 ]] || ORPHANS+=("$ds")
  done < <(zfs list -H -o name -d 1 "$VAULT_PARENT")
  if [[ ${#ORPHANS[@]} -gt 0 ]]; then
    stop_or_note "数据集 $VAULT_PARENT 下有未登记在 snap.json 的子数据集：${ORPHANS[*]}。请先人工核对或封存，避免重装后宿主机账本与旧快照不一致"
  fi
fi

check_container "$SYNC_CTID" "code-vault-sync" "同步容器"
check_container "$WEB_CTID" "vault-web" "网页容器"

OLD="$ROOT_DIR/code-vault-old-$TODAY"
n=1; while [[ -e "$OLD" ]]; do n=$((n + 1)); OLD="$ROOT_DIR/code-vault-old-$TODAY-$n"; done

REINSTALL_CMD=""
REINSTALL_HINTS=()
build_reinstall_cmd() {
  local w_ctid w_ip gw s_ctid s_ip
  local parts=()
  local missing_web=()
  REINSTALL_HINTS=()

  if [[ -n "$WEB_CTID" ]]; then w_ctid="$WEB_CTID"; else w_ctid="<WEB_CTID>"; missing_web+=("WEB_CTID"); fi
  if [[ -n "$WEB_IP" ]]; then w_ip="$WEB_IP"; else w_ip="<WEB_IP>"; missing_web+=("WEB_IP"); fi
  if [[ -n "$GW" ]]; then gw="$GW"; else gw="<GW>"; missing_web+=("GW"); fi
  if [[ -n "$SYNC_CTID" ]]; then s_ctid="$SYNC_CTID"; else s_ctid="<SYNC_CTID>"; fi
  if [[ -n "$SYNC_IP" ]]; then s_ip="$SYNC_IP"; else s_ip="<SYNC_IP>"; fi

  parts+=("WEB_CTID=$w_ctid" "WEB_IP=$w_ip" "GW=$gw")
  [[ -z "$WEB_PORT" ]] || parts+=("WEB_PORT=$WEB_PORT")
  parts+=("SYNC_CTID=$s_ctid" "SYNC_IP=$s_ip")
  if [[ $VAULT_PARENT_EXISTS == 0 ]]; then
    parts+=("VAULT_QUOTA=<VAULT_QUOTA>")
  fi
  [[ -z "$BRIDGE" || "$BRIDGE" == "vmbr0" ]] || parts+=("BRIDGE=$BRIDGE")
  [[ -z "$STORAGE" || "$STORAGE" == "local-lvm" ]] || parts+=("STORAGE=$STORAGE")
  [[ -z "$VAULT_PARENT" || "$VAULT_PARENT" == "vault/sources" ]] || parts+=("VAULT_PARENT=$VAULT_PARENT")
  [[ -z "$THINPOOL" || "$THINPOOL" == "pve/data" ]] || parts+=("THINPOOL=$THINPOOL")
  parts+=("bash deploy/pve/install.sh")
  REINSTALL_CMD="${parts[*]}"

  local old_disp="${OLD#"$R"}"
  if [[ ${#missing_web[@]} -gt 0 ]]; then
    REINSTALL_HINTS+=("${missing_web[*]}：未从当前配置读到；旧配置在 ${old_disp}/etc-code-vault/web.json（若原为未装网页的旧版，按 PVE 局域网网段新选容器号和静态 IP，网关用 ip route 查看）")
  fi
  if [[ -z "$SYNC_CTID" ]]; then
    REINSTALL_HINTS+=("SYNC_CTID：未从当前配置读到；旧配置在 ${old_disp}/etc-code-vault/snap.json 的 ctid 字段，或选一个未占用的容器号")
  fi
  if [[ -z "$SYNC_IP" ]]; then
    REINSTALL_HINTS+=("SYNC_IP：未从同步容器配置（pct config ${SYNC_CTID:-<ctid>} 的 net0）读到静态 CIDR；请按当前网段填写，或在电脑 authorized_keys 的 from=\"...\" 里核对原 IP，旧配置在 ${old_disp}/etc-code-vault/")
  fi
  if [[ $VAULT_PARENT_EXISTS == 0 ]]; then
    REINSTALL_HINTS+=("VAULT_QUOTA：数据集 ${VAULT_PARENT} 不存在，全新安装时需指定总配额（例如 180G，按存储池剩余容量填写）")
  fi
}

print_reinstall_cmd() {
  echo "要全新重装，运行："
  echo "  $REINSTALL_CMD"
  if [[ ${#REINSTALL_HINTS[@]} -gt 0 ]]; then
    echo "其中 <...> 占位项查询方式（旧配置在 ${OLD#"$R"}/）："
    printf '  - %s\n' "${REINSTALL_HINTS[@]}"
  fi
}

build_reinstall_cmd

say 计划 "停用触发器与常驻服务：${DISABLE_UNITS[*]}，停止 ${STOP_UNITS[*]}，等待在途的 code-vault-snap.service 和 code-vault-intake.service 自然结束"
say 计划 "宿主机程序、systemd 单元、/etc/code-vault、/var/lib/code-vault 挪到 ${OLD#"$R"}/"
if id cvgate >/dev/null 2>&1; then
  say 计划 "删除系统账号 cvgate"
else
  say 计划 "系统账号 cvgate 不存在，跳过"
fi

if [[ $CHECK == 1 ]]; then
  print_reinstall_cmd
  if [[ ${#STOPS[@]} -eq 0 ]]; then
    say 检查 "可以卸载。什么都没有改"
    exit 0
  fi
  say 检查 "卸载会停下（${#STOPS[@]} 处，见上面）。什么都没有改"
  exit 3
fi

# ---------- 1. 停触发器与常驻服务，等在途的备份与页面请求自然结束 ----------
for u in "${DISABLE_UNITS[@]}"; do
  if [[ -f "$UNITS/$u" ]] || systemctl is-active --quiet "$u" 2>/dev/null || systemctl is-enabled --quiet "$u" 2>/dev/null; then
    systemctl disable --now "$u" >/dev/null 2>&1 || true
  fi
done
for u in "${STOP_UNITS[@]}"; do
  if [[ -f "$UNITS/$u" ]] || systemctl is-active --quiet "$u" 2>/dev/null; then
    systemctl stop "$u" >/dev/null 2>&1 || true
  fi
done
WAIT_SLEEP="${CODE_VAULT_DEPLOY_SLEEP:-5}"
SNAP_POLLS=540
INTAKE_POLLS=120
if [[ -n "$R" && -n "${CODE_VAULT_DEPLOY_WAIT_POLLS:-}" ]]; then
  SNAP_POLLS="$CODE_VAULT_DEPLOY_WAIT_POLLS"
  INTAKE_POLLS="$CODE_VAULT_DEPLOY_WAIT_POLLS"
fi
for _ in $(seq 1 "$SNAP_POLLS"); do
  systemctl is-active --quiet code-vault-snap.service || break
  sleep "$WAIT_SLEEP"
done
! systemctl is-active --quiet code-vault-snap.service || die "有一轮备份 45 分钟还没有结束。等它结束后再运行"
for _ in $(seq 1 "$INTAKE_POLLS"); do
  systemctl is-active --quiet code-vault-intake.service || break
  sleep "$WAIT_SLEEP"
done
! systemctl is-active --quiet code-vault-intake.service || die "有一个正在处理的页面请求（code-vault-intake.service）10 分钟还没有结束。等它结束后再运行"
say 完成 "定时器和服务已停用，在途任务已结束"

# 等在途的 code-vault-intake.service 结束后重读一次 snap.json，避免漏掉刚完成的电脑登记或移除
load_snap_json || die "无法解析 /etc/code-vault/snap.json（原因见上面）"

# ---------- 2. 逐台调用源码包里的 code-vault-intake remove --json 封存数据集 ----------
ARCHIVED_LIST=()
if [[ ${#SOURCE_NAMES[@]} -gt 0 ]]; then
  ct_exists "$SYNC_CTID" \
    || die "同步容器 $SYNC_CTID 不存在，但 snap.json 里还有未封存的电脑（${SOURCE_NAMES[*]}），无法调用 code-vault-intake remove"
  if ! ct_running "$SYNC_CTID"; then
    start_rc=0
    pct start "$SYNC_CTID" || start_rc=$?
    if [[ $start_rc -eq 0 ]]; then
      sleep "$WAIT_SLEEP"
    fi
    ct_running "$SYNC_CTID" || die "同步容器 $SYNC_CTID 未运行且无法启动（原因见上面）。请先排查后再运行卸载"
    say 启动 "同步容器 $SYNC_CTID 已启动，用于执行封存"
  fi
  REMOVE_ENV=(env CODE_VAULT_SNAP_CONFIG="$CONF/snap.json" CODE_VAULT_WEB_DIR="$WEB")
  [[ -z "$R" ]] || REMOVE_ENV+=(CODE_VAULT_SNAP_LOCK="$STATE/test-snap.lock")
  for name in "${SOURCE_NAMES[@]}"; do
    rm_rc=0
    rm_out="$("${REMOVE_ENV[@]}" python3 -B "$INTAKE" remove --name "$name" --json)" || rm_rc=$?
    if [[ $rm_rc -ne 0 ]]; then
      [[ -z "$rm_out" ]] || printf '%s\n' "$rm_out" >&2
      case "$rm_rc" in
        2) die "封存电脑 $name 参数错误（code-vault-intake remove 退出码 2，请确认源码包版本一致）。容器与宿主机文件尚未改动" ;;
        3) die "电脑 $name 在 code-vault-intake remove 中显示未登记且无残留（退出码 3），与 snap.json 不一致。容器与宿主机文件尚未改动，请核对后重跑" ;;
        *) die "封存电脑 $name 失败（code-vault-intake remove 退出码 $rm_rc）。容器与宿主机文件尚未改动，排查后可重跑 uninstall.sh" ;;
      esac
    fi
    parsed="$(python3 -B - "$name" "$rm_out" <<'PY'
import json, sys
expected_name, raw = sys.argv[1], sys.argv[2]
try:
    doc = json.loads(raw)
except ValueError as exc:
    sys.exit(f"code-vault-intake remove 返回的不是有效 JSON：{exc}")
if not isinstance(doc, dict) or doc.get("ok") is not True or doc.get("name") != expected_name:
    sys.exit(f"code-vault-intake remove 返回结果异常：{doc!r}")
archived_ds = doc.get("archived_dataset")
archive_dir = doc.get("archive_dir")
if not isinstance(archived_ds, str) or not archived_ds:
    sys.exit(f"code-vault-intake remove 缺少 archived_dataset：{doc!r}")
if not isinstance(archive_dir, str):
    sys.exit(f"code-vault-intake remove 缺少 archive_dir：{doc!r}")
print(f"{archived_ds}\t{archive_dir}")
PY
)" || die "解析封存电脑 $name 的输出失败（原因见上面）。容器与宿主机文件尚未改动"
    IFS=$'\t' read -r archived_ds archive_dir <<<"$parsed"
    ARCHIVED_LIST+=("$name → $archived_ds")
    say 封存 "$name → $archived_ds（记录：${archive_dir#"$R"}）"
  done
fi

# ---------- 3. 核对 vault/sources 下再无未封存子数据集 ----------
if zfs list -H -o name "$VAULT_PARENT" >/dev/null 2>&1; then
  LEFTOVER=()
  while IFS= read -r ds; do
    [[ -n "$ds" && "$ds" != "$VAULT_PARENT" ]] || continue
    LEFTOVER+=("$ds")
  done < <(zfs list -H -o name -d 1 "$VAULT_PARENT")
  [[ ${#LEFTOVER[@]} -eq 0 ]] \
    || die "数据集 $VAULT_PARENT 下仍有未封存的子数据集（已停止，未销毁容器）：${LEFTOVER[*]}"
fi

# ---------- 4. 解绑绝对路径绑定挂载并销毁同步/网页容器 ----------
destroy_container() {
  local ctid="$1" expected="$2" label="$3"
  [[ -n "$ctid" ]] && ct_exists "$ctid" || return 0
  local mp_out
  mp_out="$(inspect_ct_mounts "$ctid" "$expected" 2>&1)" || die "$mp_out"
  if ct_running "$ctid"; then
    pct shutdown "$ctid" --timeout 60 2>/dev/null || pct stop "$ctid" || die "无法停止${label} $ctid"
    # 停机后复查一次挂载点：若 code-vault-intake remove 留有 [PENDING] 删除，停机时 PVE 已自动生效
    mp_out="$(inspect_ct_mounts "$ctid" "$expected" 2>&1)" || die "$mp_out"
  fi
  while IFS=$'\t' read -r mp _vol; do
    [[ -n "$mp" ]] || continue
    pct set "$ctid" --delete "$mp" || die "无法从${label} $ctid 解绑挂载点 $mp"
  done <<<"$mp_out"
  pct destroy "$ctid" || die "无法销毁${label} $ctid"
  say 销毁 "${label} $ctid"
}
destroy_container "$SYNC_CTID" "code-vault-sync" "同步容器"
destroy_container "$WEB_CTID" "vault-web" "网页容器"

# ---------- 5. 宿主机程序、单元、配置、状态挪到 /root/code-vault-old-<日期>/ ----------
install -d -m 0700 "$OLD" "$OLD/usr-local-sbin" "$OLD/systemd"
[[ ! -S "$STATE/gate-sock/gate.sock" ]] || rm -f -- "$STATE/gate-sock/gate.sock"
for f in "${SBIN_FILES[@]}"; do
  [[ ! -e "$SBIN/$f" ]] || mv -- "$SBIN/$f" "$OLD/usr-local-sbin/$f"
done
for u in "${UNIT_ITEMS[@]}"; do
  [[ ! -e "$UNITS/$u" ]] || mv -- "$UNITS/$u" "$OLD/systemd/$u"
done
[[ ! -e "$CONF" ]] || mv -- "$CONF" "$OLD/etc-code-vault"
[[ ! -e "$STATE" ]] || mv -- "$STATE" "$OLD/var-lib-code-vault"
systemctl daemon-reload
say 归档 "宿主机程序、单元、配置和状态已挪到 ${OLD#"$R"}/"

# ---------- 6. 删除系统账号 cvgate ----------
if id cvgate >/dev/null 2>&1; then
  userdel cvgate || die "删除系统账号 cvgate 失败"
  say 删除 "系统账号 cvgate"
fi

echo
echo "卸载完成。"
if [[ ${#ARCHIVED_LIST[@]} -gt 0 ]]; then
  echo "已只读封存的数据集（快照均完整保留）："
  printf '  - %s\n' "${ARCHIVED_LIST[@]}"
fi
echo "旧程序、配置和状态保留在：${OLD#"$R"}/"
echo "ZFS 存储池和 $ARCHIVE_PARENT 未删除。"
print_reinstall_cmd
