# deploy/pve 的四个脚本共用的部分（install.sh、verify.sh、rollback.sh、uninstall.sh 用 source 读进来，不单独运行）。
# 调用者先设好 R（仅测试用的路径前缀）、REPO、CONF、STATE、UNITS。

say() { printf '[%s] %s\n' "$1" "$2"; }
die() { printf '[停止] %s\n' "$*" >&2; exit 1; }
pct() { # 容器里的命令不碰终端。lxc-attach 只要标准输入、输出、错误里有一个是终端，就接管会话的终端（/dev/tty），
        # 读走用户在网页 Shell 里粘贴在后面的命令（2026-12-18）。所以 pct exec 的这三个里是终端的：输入换成 /dev/null
        # （要喂给容器的输入照旧用管道接上），输出和错误经管道原样转回终端；退出码不变。其余子命令不进容器，原样调用。
  [[ ${1-} == exec ]] || { command pct "$@"; return; }
  (
    [[ ! -t 0 ]] || exec </dev/null
    [[ ! -t 1 ]] || exec > >(cat)
    [[ ! -t 2 ]] || exec 2> >(cat >&2)
    exec pct "$@"
  )
}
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

sources() { # snap.json 里的每台电脑，一行一台：名字 数据集 挂载点（名字按 common 的规则核对过，可以拼进路径）
  python3 -B - "$REPO/system" "$CONF/snap.json" <<'PY'
import json, sys
sys.path.insert(0, sys.argv[1])
import code_vault_common as cvc
for name, entry in sorted(json.load(open(sys.argv[2], encoding="utf-8")).get("sources", {}).items()):
    if cvc.validate_source_name(name)[1]:
        sys.exit(f"snap.json 里有不合法的电脑名：{name!r}")
    print(name, entry["dataset"], entry["mountpoint"])
PY
}

not_f3d0b72() { # not_f3d0b72 目录 ：目录里 4 个回退用的程序哪些不是 f3d0b72（缺少也算），按 baseline-f3d0b72.sha256（主管裁决 Q3）
  local f want
  for f in host/code-vault-snap host/code_vault_common.py ct/code-vault-sync ct/code_vault_common.py; do
    want="$(awk -v p="system/${f#*/}" '$2 == p {print $1}' "$REPO/deploy/pve/baseline-f3d0b72.sha256")"
    [[ -n "$want" && "$(sha "$1/$f")" == "$want" ]] || printf '%s\n' "$f"
  done
}

# 写程序（主管裁决）：先写同一目录下的临时文件再改名，不会有只写了一半的文件。在任何一个文件上停下，已经写好的都不退回；
# 这时新旧程序混着，一轮也不能跑：swap_begin 之后定时备份保持停用，重新运行把程序换完才恢复（tests/test_install_order_rounds.py）。
put() { # put 源 目标 权限 ：内容相同就跳过
  if same "$1" "$2"; then return 0; fi
  local tmp; tmp="$(dirname "$2")/.$(basename "$2").install-new"
  install -d -m 0755 "$(dirname "$2")"
  install -T -m "$3" "$1" "$tmp" && mv -fT "$tmp" "$2" \
    || { rm -f -- "${tmp:?}" 2>/dev/null || true; die "写不进 ${2#"$R"}（原因见上面）。已经换好的不退回"; }
  say 安装 "${2#"$R"}"
}
ct_put() { # ct_put 容器 源 目标 权限 ：同上，推到容器里同一目录下的临时文件，再在容器里改名
  local tmp; tmp="$(dirname "$3")/.$(basename "$3").install-new"
  pct push "$1" "$2" "$tmp" --perms "$4" && pct exec "$1" -- mv -fT "$tmp" "$3" \
    || die "推不进容器 $1 的 $3（原因见上面）。已经换好的不退回"
}
snap_lock() { # code-vault-snap 自己的锁（f3d0b72 和 v2 是同一个文件；intake 加电脑、迁移时也拿它）。换程序时一直拿着
  if [[ -n "$R" ]]; then printf '%s\n' "$STATE/test-snap.lock"; return; fi
  local dir; dir="$(jget "$CONF/snap.json" host_state_dir)"
  printf '%s\n' "${dir:-/var/lib/code-vault/sources}/.code-vault-snap.lock"
}

# 定时备份（主管裁决）：脚本改东西之前停下它；没做完就退出时恢复成开始前的样子，不一律启用。
# 只有一种例外：程序换到一半（SWAP_MARK 在）。那时新旧程序混着，每一轮都会出错，定时备份保持停用，连重启后也不自己启动；
# SWAP_MARK 里记着开始换之前定时备份的样子，换完的那次运行按它恢复。
TIMER_WAS=off
SWAP_MARK="$STATE/programs-swap-unfinished"
timer_pause() { # 先记下原来的样子（启用并且在运行才算 on；上次换到一半停下的，按那时记下的），再停下，等正在跑的一轮结束
  if systemctl is-enabled --quiet code-vault-snap.timer 2>/dev/null && systemctl is-active --quiet code-vault-snap.timer; then
    TIMER_WAS=on
  fi
  if [[ -f "$SWAP_MARK" ]]; then
    TIMER_WAS="$(cat "$SWAP_MARK")"; [[ $TIMER_WAS == on ]] || TIMER_WAS=off
  fi
  [[ -f "$UNITS/code-vault-snap.timer" ]] || return 0
  systemctl stop code-vault-snap.timer
  for _ in $(seq 1 540); do
    systemctl is-active --quiet code-vault-snap.service || break
    sleep 5
  done
  ! systemctl is-active --quiet code-vault-snap.service || die "有一轮备份 45 分钟还没有结束。等它结束后再运行"
}
swap_begin() { printf '%s\n' "$TIMER_WAS" > "$SWAP_MARK"; }   # 拿着 snap 的锁、写第一个程序之前
swap_end() { rm -f -- "$SWAP_MARK"; }                            # 最后一个程序写好之后
timer_restore() { # timer_restore 没做完时的说明 重跑的命令 ：EXIT trap 用；做完了的脚本先把 trap 换掉
  if [[ -f "$SWAP_MARK" ]]; then
    systemctl disable --now code-vault-snap.timer >/dev/null 2>&1 || true
    printf '[注意] 程序没有换完：宿主机和同步容器里新旧程序混着，备份不能跑，定时备份保持停用（重启后也不会自己启动）。修好后重新运行 %s，换完会恢复定时备份\n' "$2" >&2
  elif [[ $TIMER_WAS != on ]]; then
    printf '[注意] %s\n' "$1" >&2
  elif systemctl enable --now code-vault-snap.timer >/dev/null; then
    say 恢复 "定时备份照原来的样子重新启用"
  else
    printf '[注意] 定时备份没能重新启用（原因见上面）。运行 systemctl enable --now code-vault-snap.timer\n' >&2
  fi
}
