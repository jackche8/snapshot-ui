#!/usr/bin/env bash
# Real OpenZFS + real findmnt + real rsync + real rrsync integration drill using temporary file-backed pools.
# Pool names strictly start with `snapui-it-` and backing files live under `/var/tmp/snapui-it/`.
# Simulates the LXC split architecture:
#   - `code-vault-sync` runs unprivileged as `nobody`, writing mirror + sync-result.json
#   - `code-vault-snap` runs offline as `root`, reading sync-result.json, snapping/holding/pruning, writing host-status.json
# Run as root by supervisor: `sudo bash tests/zfs_it.sh`
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: tests/zfs_it.sh must be run as root (sudo bash tests/zfs_it.sh)" >&2
  exit 1
fi

for bin in zfs zpool findmnt rsync rrsync python3 truncate setpriv unshare; do
  command -v "$bin" >/dev/null 2>&1 || { echo "ERROR: missing required command: $bin" >&2; exit 1; }
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
ORIG_SYS_DIR="${PROJECT_DIR}/system"

RUN_ID="$(date +%s)-$$"
SRC_POOL="snapui-it-src-${RUN_ID}"
VAULT_POOL="snapui-it-vault-${RUN_ID}"
WORK_DIR="/var/tmp/snapui-it/run-${RUN_ID}"
RUN_AS_USER="nobody"
RUN_AS_UID="$(id -u "$RUN_AS_USER")"
RUN_AS_GID="$(id -g "$RUN_AS_USER")"
RUN_AS_GROUP="$(id -gn "$RUN_AS_USER")"

cleanup() {
  local rc=$?
  set +e
  for pool in "$VAULT_POOL" "$SRC_POOL"; do
    if [[ "$pool" == snapui-it-* ]] && zpool list -H -o name "$pool" >/dev/null 2>&1; then
      zpool destroy -f "$pool"
    fi
  done
  if [[ "$WORK_DIR" == /var/tmp/snapui-it/run-* && -d "$WORK_DIR" ]]; then
    rm -rf "$WORK_DIR"
  fi
  if [[ "$rc" -eq 0 ]]; then
    echo "=== ALL REAL-ZFS + REAL-RSYNC (LXC SYNC/SNAP) INTEGRATION CHECKS PASSED ==="
  else
    echo "=== INTEGRATION DRILL FAILED (rc=${rc}) ===" >&2
  fi
  exit "$rc"
}
trap cleanup EXIT

mkdir -p /var/tmp/snapui-it
chmod 0755 /var/tmp/snapui-it
mkdir -p \
  "${WORK_DIR}/sys" \
  "${WORK_DIR}/mnt-src" \
  "${WORK_DIR}/mnt-vault" \
  "${WORK_DIR}/etc-src" \
  "${WORK_DIR}/etc-ct" \
  "${WORK_DIR}/etc-host" \
  "${WORK_DIR}/var/vault" \
  "${WORK_DIR}/var/vault-request" \
  "${WORK_DIR}/var/host" \
  "${WORK_DIR}/ct/state" \
  "${WORK_DIR}/ct/hoststatus" \
  "${WORK_DIR}/bin"

chmod 0755 \
  "${WORK_DIR}" \
  "${WORK_DIR}/sys" \
  "${WORK_DIR}/mnt-src" \
  "${WORK_DIR}/mnt-vault" \
  "${WORK_DIR}/etc-src" \
  "${WORK_DIR}/etc-ct" \
  "${WORK_DIR}/etc-host" \
  "${WORK_DIR}/var" \
  "${WORK_DIR}/var/vault-request" \
  "${WORK_DIR}/ct" \
  "${WORK_DIR}/ct/hoststatus" \
  "${WORK_DIR}/bin"
chmod 0700 "${WORK_DIR}/var/host"
chown "${RUN_AS_USER}:${RUN_AS_GROUP}" "${WORK_DIR}/ct/state" "${WORK_DIR}/var/vault"
chmod 0755 "${WORK_DIR}/ct/state" "${WORK_DIR}/var/vault"

# Copy system/ scripts into WORK_DIR/sys so `nobody` can always traverse/execute them
# even if PROJECT_DIR lives under a restricted path or under /data (during unshare -m preview test).
cp -a "${ORIG_SYS_DIR}/." "${WORK_DIR}/sys/"
chmod 0755 "${WORK_DIR}/sys/zfs-autosnap" \
           "${WORK_DIR}/sys/zfs-autosnap-admin" \
           "${WORK_DIR}/sys/zfs-vault-agent" \
           "${WORK_DIR}/sys/code-vault-sync" \
           "${WORK_DIR}/sys/code-vault-snap"
chmod 0644 "${WORK_DIR}/sys/code_vault_common.py"
SYS_DIR="${WORK_DIR}/sys"

truncate -s 128M "${WORK_DIR}/src.img" "${WORK_DIR}/vault.img"

echo "[1/10] Creating temporary file-backed ZFS pools: ${SRC_POOL}, ${VAULT_POOL}"
zpool create -f -o ashift=12 -R "${WORK_DIR}/mnt-src" "$SRC_POOL" "${WORK_DIR}/src.img"
zfs create -o mountpoint=/data "${SRC_POOL}/data"
zfs create -o mountpoint=/home "${SRC_POOL}/home"
zfs create -o mountpoint=/alt "${SRC_POOL}/alt"
mkdir -p "${WORK_DIR}/mnt-src/data/projects/demo/vendor" \
         "${WORK_DIR}/mnt-src/data/projects/demo/build" \
         "${WORK_DIR}/mnt-src/data/projects/demo/data" \
         "${WORK_DIR}/mnt-src/data/projects/demo/scratch" \
         "${WORK_DIR}/mnt-src/data/projects/demo/node_modules/pkg" \
         "${WORK_DIR}/mnt-src/data/projects/demo/.pp/tmp" \
         "${WORK_DIR}/mnt-src/data/projects/data" \
         "${WORK_DIR}/mnt-src/data/projects/scratch" \
         "${WORK_DIR}/mnt-src/data/extra" \
         "${WORK_DIR}/mnt-src/home/spp" \
         "${WORK_DIR}/mnt-src/alt/sub"

PROJ_ROOT="${WORK_DIR}/mnt-src/data/projects"
DEMO="${PROJ_ROOT}/demo"
printf '*.log\n.env\n' > "${DEMO}/.gitignore"
printf 'print("hello")\n' > "${DEMO}/app.py"
printf 'package vendor\n' > "${DEMO}/vendor/lib.go"
printf 'all:\n' > "${DEMO}/build/Makefile"
printf 'SECRET=1\n' > "${DEMO}/.env"
printf 'ignore me\n' > "${DEMO}/debug.log"
printf 'exclude me\n' > "${DEMO}/node_modules/pkg/index.js"
printf 'exclude me\n' > "${DEMO}/.pp/tmp/scratch.txt"
# Anchored `/data/` at root (with .env inside -> MUST be excluded) vs nested `demo/data/` (MUST be kept!)
printf 'root_data_excluded\n' > "${PROJ_ROOT}/data/big.bin"
printf 'ROOT_DATA_ENV=0\n' > "${PROJ_ROOT}/data/.env"
printf '{"keep": true}\n' > "${DEMO}/data/fixture.json"
# Unanchored `scratch/` at root and nested (with .env inside -> BOTH excluded!)
printf 'no\n' > "${PROJ_ROOT}/scratch/a.txt"
printf 'NO_ENV=1\n' > "${PROJ_ROOT}/scratch/.env"
printf 'no\n' > "${DEMO}/scratch/b.txt"
printf 'NO_ENV=2\n' > "${DEMO}/scratch/.env"
for i in $(seq -w 1 35); do
  printf 'mod=%s\n' "$i" > "${DEMO}/mod_${i}.py"
done
printf 'extra=1\n' > "${WORK_DIR}/mnt-src/data/extra/readme.txt"
chmod -R a+rX "${WORK_DIR}/mnt-src"

zpool create -f -o ashift=12 -O compression=lz4 -O mountpoint=none "$VAULT_POOL" "${WORK_DIR}/vault.img"
VAULT_MNT="${WORK_DIR}/mnt-vault/desktop-code"
zfs create -o mountpoint="${VAULT_MNT}" -o quota=100M -o snapdir=hidden "${VAULT_POOL}/desktop-code"
chown "${RUN_AS_USER}:${RUN_AS_GROUP}" "${VAULT_MNT}"
chmod 0755 "${VAULT_MNT}"

SRC_CONFIG="${WORK_DIR}/etc-src/config.json"
SRC_STATUS="${WORK_DIR}/var/status.json"
SRC_REPORT="${WORK_DIR}/var/vault/vault.json"
SRC_REQUEST="${WORK_DIR}/var/vault-request/request"

CT_STATE_DIR="${WORK_DIR}/ct/state"
CT_HOSTSTATUS_DIR="${WORK_DIR}/ct/hoststatus"
SYNC_CONFIG="${WORK_DIR}/etc-ct/sync.json"
SYNC_RESULT="${CT_STATE_DIR}/sync-result.json"
HOST_STATUS="${CT_HOSTSTATUS_DIR}/host-status.json"
SNAP_CONFIG="${WORK_DIR}/etc-host/snap.json"
HOST_STATE="${WORK_DIR}/var/host/host-state.json"
HOST_LOCK="${WORK_DIR}/var/host/snap.lock"

cat > "$SRC_CONFIG" <<EOF
{
  "dirs": ["${WORK_DIR}/mnt-src/data"],
  "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
  "retired": {},
  "vault": {
    "dirs": ["/data/projects"],
    "exclude": [".pp/tmp/", "node_modules/", ".venv*/"],
    "dir_excludes": {},
    "keep_env": true,
    "respect_gitignore": true,
    "every_minutes": 20,
    "keep_all_days": 7,
    "keep_daily_days": 30
  }
}
EOF
chmod 0644 "$SRC_CONFIG"

echo "[2/10] Testing zfs-autosnap-admin (seed-map, strict paths, dir_excludes, vault-set)"
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" seed-map >/dev/null
[[ -f "${SRC_CONFIG}.bak" ]] || { echo "FAIL: config.json.bak missing after seed-map" >&2; exit 1; }

if PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" seed-map >/dev/null 2>&1; then
  echo "FAIL: seed-map should require --force when dir_datasets already exists" >&2; exit 1
fi
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" seed-map --force >/dev/null

PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" add-dir "${WORK_DIR}/mnt-src/home/spp" >/dev/null
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" set-keep hourly 2 >/dev/null
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" vault-add-exclude ".tox/" >/dev/null
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" vault-set-dir-excludes /data/projects "/data/" "scratch/" >/dev/null
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" vault-set keep_all_days 7 >/dev/null
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" vault-set keep_daily_days 30 >/dev/null

if PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" vault-set keep_last 2 >/dev/null 2>&1; then
  echo "FAIL: admin should reject removed key keep_last" >&2; exit 1
fi
if PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" vault-set keep_all_days 6 >/dev/null 2>&1; then
  echo "FAIL: admin should reject keep_all_days < 7" >&2; exit 1
fi
ln -s "${WORK_DIR}/mnt-src/alt/sub" "${WORK_DIR}/link_alt"
if PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" add-dir "${WORK_DIR}/link_alt" >/dev/null 2>&1; then
  echo "FAIL: admin should reject symlink in add-dir" >&2; exit 1
fi
if PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" add-dir /tmp >/dev/null 2>&1; then
  echo "FAIL: admin should reject non-ZFS /tmp" >&2; exit 1
fi
if PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" vault-add-dir /home/spp >/dev/null 2>&1; then
  echo "FAIL: admin should reject vault dir outside /data/" >&2; exit 1
fi
if PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" vault-add-exclude "+ .env" >/dev/null 2>&1; then
  echo "FAIL: admin should reject illegal exclude '+ .env'" >&2; exit 1
fi
echo "PASS: zfs-autosnap-admin privileged config operations"

echo "[3/10] Testing unprivileged vault-check-dir & vault-preview as ${RUN_AS_USER} (isolated mount ns over real ZFS)"
if [[ -d /data ]]; then
  PREVIEW_NS_SH="${WORK_DIR}/bin/run_preview_ns.sh"
  cat > "$PREVIEW_NS_SH" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
data_src="$1"; uid="$2"; gid="$3"; admin="$4"; cfg="$5"
mount --bind "$data_src" /data

# vault-check-dir on existing configured dir -> ok=false with overlaps
set +e
chk_ov="$(setpriv --reuid="$uid" --regid="$gid" --init-groups -- \
  env HOME=/tmp ZFS_AUTOSNAP_CONFIG="$cfg" "$admin" vault-check-dir /data/projects)"
rc_ov=$?
set -e
[[ "$rc_ov" -ne 0 ]] || { echo "FAIL: vault-check-dir should reject overlap" >&2; exit 1; }
python3 - "$chk_ov" <<'PY'
import json, sys
d = json.loads(sys.argv[1])
assert d["ok"] is False and d["overlaps"] == ["/data/projects"], d
PY

# vault-check-dir on clean dir -> ok=true
chk_ok="$(setpriv --reuid="$uid" --regid="$gid" --init-groups -- \
  env HOME=/tmp ZFS_AUTOSNAP_CONFIG="$cfg" "$admin" vault-check-dir /data/extra)"
python3 - "$chk_ok" <<'PY'
import json, sys
d = json.loads(sys.argv[1])
assert d["ok"] is True and d["overlaps"] == [], d
PY

# vault-preview on /data/projects (configured root)
prev_root="$(setpriv --reuid="$uid" --regid="$gid" --init-groups -- \
  env HOME=/tmp ZFS_AUTOSNAP_CONFIG="$cfg" "$admin" vault-preview /data/projects --depth 2 --timeout 8)"
python3 - "$prev_root" <<'PY'
import json, sys
d = json.loads(sys.argv[1])
assert d["ok"] is True and d["parent"] == "/data/projects", d
assert d["included_bytes"] > 0 and isinstance(d["total_bytes"], int) and d["included_bytes"] < d["total_bytes"], d
by_name = {c["name"]: c for c in d["children"]}
assert by_name["data"]["excluded_by"] == "本目录 /data/", by_name["data"]
assert by_name["scratch"]["excluded_by"] == "本目录 scratch/", by_name["scratch"]
demo_ch = {c["name"]: c for c in by_name["demo"]["children"]}
assert demo_ch["node_modules"]["excluded_by"] == "全局 node_modules/", demo_ch["node_modules"]
assert demo_ch["scratch"]["excluded_by"] == "本目录 scratch/", demo_ch["scratch"]
assert demo_ch["data"]["excluded_by"] is None and demo_ch["data"]["included_bytes"] > 0, demo_ch["data"]
PY

# vault-preview on /data/projects/demo (child inside parent)
prev_sub="$(setpriv --reuid="$uid" --regid="$gid" --init-groups -- \
  env HOME=/tmp ZFS_AUTOSNAP_CONFIG="$cfg" "$admin" vault-preview /data/projects/demo --depth 2 --timeout 8)"
python3 - "$prev_sub" <<'PY'
import json, sys
d = json.loads(sys.argv[1])
assert d["ok"] is True and d["parent"] == "/data/projects" and d["name"] == "demo", d
ch = {c["name"]: c for c in d["children"]}
assert ch["data"]["excluded_by"] is None and ch["data"]["included_bytes"] > 0, ch["data"]
assert ch["scratch"]["excluded_by"] == "本目录 scratch/", ch["scratch"]
assert ch["node_modules"]["excluded_by"] == "全局 node_modules/", ch["node_modules"]
PY
EOF
  chmod 0755 "$PREVIEW_NS_SH"
  unshare -m --propagation private bash "$PREVIEW_NS_SH" \
    "${WORK_DIR}/mnt-src/data" "$RUN_AS_UID" "$RUN_AS_GID" "${SYS_DIR}/zfs-autosnap-admin" "$SRC_CONFIG"
  echo "PASS: unprivileged vault-check-dir & vault-preview on real ZFS"
else
  echo "WARN: /data mountpoint not present on host; skipping unshare -m vault-preview check"
fi

echo "[4/10] Testing zfs-autosnap (migration, P1-5 unmount guard, P1-6 clock rollback) and replace-dir"
zfs snapshot "${SRC_POOL}/data@auto-hourly-20261201-0000"
sleep 1
ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" ZFS_AUTOSNAP_STATUS="$SRC_STATUS" \
  "${SYS_DIR}/zfs-autosnap" hourly

zfs holds -H "${SRC_POOL}/data@auto-hourly-20261201-0000" | grep -q $'\tautosnap\t' \
  || { echo "FAIL: migration did not hold pre-existing snapshot" >&2; exit 1; }
python3 - "$SRC_STATUS" <<'PY'
import json, sys
st = json.load(open(sys.argv[1]))
assert "dir_datasets" not in st, "zfs-autosnap must never write dir_datasets to status.json"
PY

BEFORE_CNT="$(zfs list -H -t snapshot -o name -d 1 "${SRC_POOL}/data" | wc -l)"
set +e
ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" ZFS_AUTOSNAP_STATUS="$SRC_STATUS" \
  ZFS_AUTOSNAP_NOW="$(( $(date +%s) - 86400 ))" \
  "${SYS_DIR}/zfs-autosnap" hourly >/dev/null 2>&1
rc_rb=$?
set -e
[[ "$rc_rb" -ne 0 ]] || { echo "FAIL: clock rollback should exit non-zero" >&2; exit 1; }
AFTER_CNT="$(zfs list -H -t snapshot -o name -d 1 "${SRC_POOL}/data" | wc -l)"
[[ "$AFTER_CNT" -ge "$BEFORE_CNT" ]] || { echo "FAIL: clock rollback deleted snapshots" >&2; exit 1; }

zfs unmount "${SRC_POOL}/home"
HOME_BEFORE="$(zfs list -H -t snapshot -o name -d 1 "${SRC_POOL}/home" | wc -l)"
set +e
ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" ZFS_AUTOSNAP_STATUS="$SRC_STATUS" \
  "${SYS_DIR}/zfs-autosnap" hourly >/dev/null 2>&1
rc_unm=$?
set -e
[[ "$rc_unm" -ne 0 ]] || { echo "FAIL: unmounted subdataset should exit non-zero" >&2; exit 1; }
HOME_AFTER="$(zfs list -H -t snapshot -o name -d 1 "${SRC_POOL}/home" | wc -l)"
[[ "$HOME_AFTER" -eq "$HOME_BEFORE" ]] || { echo "FAIL: unmounted dataset had snapshots deleted" >&2; exit 1; }
zfs mount "${SRC_POOL}/home"

if PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" replace-dir "${WORK_DIR}/mnt-src/home/spp/" "${WORK_DIR}/mnt-src/alt/sub" >/dev/null 2>&1; then
  echo "FAIL: replace-dir should reject non-exact OLD with trailing slash" >&2; exit 1
fi
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" replace-dir "${WORK_DIR}/mnt-src/home/spp" "${WORK_DIR}/mnt-src/alt/sub" >/dev/null
python3 - "$SRC_CONFIG" "${WORK_DIR}/mnt-src/data" "${WORK_DIR}/mnt-src/alt/sub" "${SRC_POOL}/home" "${SRC_POOL}/alt" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
data_dir, alt_dir, home_ds, alt_ds = sys.argv[2:6]
assert cfg["dirs"] == [data_dir, alt_dir], cfg["dirs"]
assert home_ds in cfg["retired"], cfg["retired"]
assert cfg["dir_datasets"].get(alt_dir) == alt_ds, cfg.get("dir_datasets")
PY
echo "PASS: zfs-autosnap and replace-dir"

echo "[5/10] Testing zfs-vault-agent (config + request_nonce, report, and disallowed command rejection)"
SSH_ORIGINAL_COMMAND="config" ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" ZFS_VAULT_REPORT="$SRC_REPORT" \
  ZFS_VAULT_REQUEST_FILE="$SRC_REQUEST" \
  "${SYS_DIR}/zfs-vault-agent" | python3 -c 'import json, sys; d = json.load(sys.stdin); assert d["dirs"] == ["/data/projects"] and d["request_nonce"] is None'

printf 'it-check-nonce\n' > "$SRC_REQUEST"
chmod 0644 "$SRC_REQUEST"
SSH_ORIGINAL_COMMAND="config" ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" ZFS_VAULT_REPORT="$SRC_REPORT" \
  ZFS_VAULT_REQUEST_FILE="$SRC_REQUEST" \
  "${SYS_DIR}/zfs-vault-agent" | python3 -c 'import json, sys; d = json.load(sys.stdin); assert d["request_nonce"] == "it-check-nonce"'
rm -f "$SRC_REQUEST"

set +e
printf '[1, 2, 3]\n' | SSH_ORIGINAL_COMMAND="report" ZFS_VAULT_REPORT="$SRC_REPORT" \
  "${SYS_DIR}/zfs-vault-agent" >/dev/null 2>&1
rc_rep=$?
SSH_ORIGINAL_COMMAND="id" ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" ZFS_VAULT_REPORT="$SRC_REPORT" \
  "${SYS_DIR}/zfs-vault-agent" >/dev/null 2>&1
rc_cmd=$?
set -e
[[ "$rc_rep" -eq 2 ]] || { echo "FAIL: zfs-vault-agent report should exit 2 for array JSON" >&2; exit 1; }
[[ "$rc_cmd" -eq 2 ]] || { echo "FAIL: zfs-vault-agent should exit 2 for disallowed command" >&2; exit 1; }
echo "PASS: zfs-vault-agent"

echo "[6/10] Preparing sync/snap configs, local rrsync wrapper, and verifying zfs_admin_snapshot guard"
FAKE_LVS="${WORK_DIR}/bin/fake-lvs"
cat > "$FAKE_LVS" <<'EOF'
#!/usr/bin/env bash
echo "  20.00  10.00"
EOF
chmod 0755 "$FAKE_LVS"

LOCAL_SSH="${WORK_DIR}/bin/local-ssh"
cat > "$LOCAL_SSH" <<EOF
#!/usr/bin/python3
import os, subprocess, sys

if os.environ.get("IT_UNREACHABLE") == "1":
    sys.stderr.write("ssh: connect to host 127.0.0.1 port 22: Connection timed out\n")
    sys.exit(255)

args = sys.argv[1:]
i = 0
while i < len(args):
    if args[i] in ("-i", "-o", "-l", "-p") and i + 1 < len(args):
        i += 2
    elif args[i].startswith("-"):
        i += 1
    else:
        break

target = args[i]
rest = args[i + 1 :]
env = dict(os.environ)
env["SSH_ORIGINAL_COMMAND"] = " ".join(rest)

if target.startswith("zfsbackup@"):
    env["ZFS_AUTOSNAP_CONFIG"] = "${SRC_CONFIG}"
    env["ZFS_VAULT_REPORT"] = "${SRC_REPORT}"
    env["ZFS_VAULT_REQUEST_FILE"] = "${SRC_REQUEST}"
    sys.exit(subprocess.run(["${SYS_DIR}/zfs-vault-agent"], env=env, check=False).returncode)

sys.exit(subprocess.run(["/usr/bin/rrsync", "-ro", "${WORK_DIR}/mnt-src/data"], env=env, check=False).returncode)
EOF
chmod 0755 "$LOCAL_SSH"

cat > "$SYNC_CONFIG" <<EOF
{
  "source": "root@127.0.0.1",
  "pull_key": "/dev/null",
  "report_target": "zfsbackup@127.0.0.1",
  "report_key": "/dev/null",
  "mirror_dir": "${VAULT_MNT}",
  "state_dir": "${CT_STATE_DIR}",
  "hoststatus_dir": "${CT_HOSTSTATUS_DIR}",
  "delete_alert_min": 20,
  "delete_alert_ratio": 0.10,
  "rsync_timeout": 60,
  "max_delete_ratio": 0.2,
  "ssh_connect_timeout": 10
}
EOF
chmod 0644 "$SYNC_CONFIG"

cat > "$SNAP_CONFIG" <<EOF
{
  "dataset": "${VAULT_POOL}/desktop-code",
  "mountpoint": "${VAULT_MNT}",
  "thinpool": "pve/data",
  "thinpool_stop_percent": 90,
  "sync_result_path": "${SYNC_RESULT}",
  "host_status_path": "${HOST_STATUS}",
  "state_path": "${HOST_STATE}",
  "keep_all_days": 7,
  "keep_daily_days_floor": 30,
  "min_interval_minutes": 10,
  "pool_stop_percent": 95
}
EOF
chmod 0644 "$SNAP_CONFIG"

run_sync_as_nobody() {
  local now_ts="$1"
  shift
  setpriv --reuid="$RUN_AS_UID" --regid="$RUN_AS_GID" --init-groups -- \
    env HOME=/tmp SSH_BIN="$LOCAL_SSH" CODE_VAULT_SYNC_CONFIG="$SYNC_CONFIG" \
    CODE_VAULT_NOW="$now_ts" "$@" \
    "${SYS_DIR}/code-vault-sync"
}

run_snap_as_root() {
  local now_ts="$1"
  shift
  LVS_BIN="$FAKE_LVS" CODE_VAULT_SNAP_CONFIG="$SNAP_CONFIG" \
    CODE_VAULT_SNAP_LOCK="$HOST_LOCK" CODE_VAULT_NOW="$now_ts" "$@" \
    "${SYS_DIR}/code-vault-snap"
}

# Verify zfs_admin_snapshot=1 is rejected by code-vault-snap.
ADMIN_SNAP_ONE="${WORK_DIR}/zfs_admin_snapshot_one"
printf '1\n' > "$ADMIN_SNAP_ONE"
T_DAY0="$(python3 -c 'import datetime; print(int(datetime.datetime(2026, 12, 1, 9, 0, 0).timestamp()))')"
set +e
run_snap_as_root "$T_DAY0" ZFS_ADMIN_SNAPSHOT_PARAM_PATH="$ADMIN_SNAP_ONE" >/dev/null 2>&1
rc_adm=$?
set -e
[[ "$rc_adm" -ne 0 ]] || { echo "FAIL: code-vault-snap must fail when zfs_admin_snapshot != 0" >&2; exit 1; }
echo "PASS: zfs_admin_snapshot=1 rejected"

echo "[7/10] Running code-vault-sync (as ${RUN_AS_USER}) + code-vault-snap (as root) with dir_excludes & nonce"
run_sync_as_nobody "$T_DAY0"
[[ -f "$SYNC_RESULT" ]] || { echo "FAIL: sync-result.json not written by nobody" >&2; exit 1; }

DST_PROJ="${VAULT_MNT}/data/projects"
DST_DEMO="${DST_PROJ}/demo"
[[ -f "${DST_DEMO}/app.py" ]]
[[ -f "${DST_DEMO}/vendor/lib.go" ]]
[[ -f "${DST_DEMO}/build/Makefile" ]]
[[ -f "${DST_DEMO}/.env" ]]
[[ -f "${DST_DEMO}/data/fixture.json" ]]
[[ ! -e "${DST_DEMO}/debug.log" ]]
[[ ! -e "${DST_DEMO}/node_modules" ]]
[[ ! -e "${DST_DEMO}/.pp/tmp" ]]
[[ ! -e "${DST_PROJ}/data" ]]
[[ ! -e "${DST_PROJ}/data/.env" ]]
[[ ! -e "${DST_PROJ}/scratch" ]]
[[ ! -e "${DST_DEMO}/scratch" ]]
[[ ! -e "${DST_DEMO}/scratch/.env" ]]

run_snap_as_root "$T_DAY0"
SNAP1="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/desktop-code" | tail -n 1)"
zfs holds -H "$SNAP1" | grep -q $'\tvault\t' \
  || { echo "FAIL: host snapshot missing vault hold" >&2; exit 1; }
[[ "$(zfs get -H -o value snapdir "${VAULT_POOL}/desktop-code")" == "hidden" ]] \
  || { echo "FAIL: dataset snapdir should be hidden" >&2; exit 1; }
python3 - "$HOST_STATUS" "$HOST_STATE" <<'PY'
import json, sys
hs = json.load(open(sys.argv[1]))
st = json.load(open(sys.argv[2]))
assert hs["ok"] is True and hs["snapshot_taken"] is True, hs
assert hs["effective_retention"]["keep_all_days"] == 7, hs
assert hs["effective_retention"]["keep_daily_days"] == 30, hs
snap_rec = next(iter(st["snapshots"].values()))
assert snap_rec.get("guid") and snap_rec.get("createtxg"), snap_rec
PY

# Immediate backup via request_nonce 11 minutes later (< every_minutes=20, >= min_interval_minutes=10).
printf 'it-nonce-001\n' > "$SRC_REQUEST"
chmod 0644 "$SRC_REQUEST"
run_sync_as_nobody "$(( T_DAY0 + 660 ))"
run_snap_as_root "$(( T_DAY0 + 660 ))"
CNT_IMM="$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/desktop-code" | wc -l)"
[[ "$CNT_IMM" -eq 2 ]] || { echo "FAIL: immediate backup nonce did not trigger SNAP2 (got ${CNT_IMM})" >&2; exit 1; }
SNAP2="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/desktop-code" | tail -n 1)"
python3 - "$SRC_REPORT" <<'PY'
import json, sys
rep = json.load(open(sys.argv[1]))
assert rep["ok"] is True, rep
assert rep["triggered_by_nonce"] == "it-nonce-001", rep
assert rep["unreachable"] is None, rep
assert isinstance(rep.get("host"), dict) and rep["host"]["last_run"], rep
PY

# Same nonce 5 minutes later MUST skip quietly (still 2 snapshots).
run_sync_as_nobody "$(( T_DAY0 + 960 ))"
run_snap_as_root "$(( T_DAY0 + 960 ))"
CNT_SAME="$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/desktop-code" | wc -l)"
[[ "$CNT_SAME" -eq 2 ]] || { echo "FAIL: repeated nonce should not re-trigger (got ${CNT_SAME})" >&2; exit 1; }
echo "PASS: split sync(nobody) + snap(root) with dir_excludes and immediate nonce"

echo "[8/10] Testing unconditional 7-day floor (anomaly + recovery on Day 0 -> ZERO snapshots deleted)"
for i in $(seq -w 1 30); do
  rm -f "${DEMO}/mod_${i}.py"
  printf 'replacement=%s\n' "$i" > "${DEMO}/new_${i}.py"
done
chmod -R a+rX "${WORK_DIR}/mnt-src"

# Anomaly run at Day 0 10:00 -> sync exits non-zero & writes anomalies; snap STILL creates SNAP3 and fills recoverable_until!
set +e
run_sync_as_nobody "$(( T_DAY0 + 3600 ))"
rc_anom=$?
set -e
[[ "$rc_anom" -ne 0 ]] || { echo "FAIL: anomaly sync run must exit non-zero" >&2; exit 1; }

run_snap_as_root "$(( T_DAY0 + 3600 ))"
python3 - "$HOST_STATUS" "${SNAP2##*@}" <<'PY'
import json, sys
hs = json.load(open(sys.argv[1]))
snap2_short = sys.argv[2]
assert hs["snapshot_taken"] is True, hs
assert len(hs["anomalies"]) == 1, hs["anomalies"]
assert hs["anomalies"][0]["last_snapshot_before"] == snap2_short, hs["anomalies"]
assert hs["anomalies"][0]["recoverable_until"], hs["anomalies"]
PY

# Normal recovery run at Day 0 11:00 -> SNAP4 created; ALL 4 Day 0 snapshots survive inside 7-day floor!
run_sync_as_nobody "$(( T_DAY0 + 7200 ))"
run_snap_as_root "$(( T_DAY0 + 7200 ))"
SNAP4="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/desktop-code" | tail -n 1)"
CNT_D0="$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/desktop-code" | wc -l)"
[[ "$CNT_D0" -eq 4 ]] || { echo "FAIL: expected all 4 Day 0 snapshots inside 7-day floor, got ${CNT_D0}" >&2; exit 1; }
echo "PASS: unconditional 7-day floor preserved all 4 Day 0 snapshots (last=${SNAP4})"

echo "[9/10] Testing time progression via CODE_VAULT_NOW (Day 8 daily sparsification + Day 35 expiry)"
T_DAY8="$(( T_DAY0 + 8 * 86400 + 10800 ))"
run_sync_as_nobody "$T_DAY8"
run_snap_as_root "$T_DAY8"
CNT_D8="$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/desktop-code" | wc -l)"
[[ "$CNT_D8" -eq 2 ]] || { echo "FAIL: expected 2 snapshots at Day 8 (SNAP4 + SNAP5), got ${CNT_D8}" >&2; exit 1; }
zfs list -H -t snapshot -o name "$SNAP4" >/dev/null \
  || { echo "FAIL: Day 0 last snapshot ${SNAP4} should survive at Day 8" >&2; exit 1; }
if zfs list -H -t snapshot -o name "$SNAP1" >/dev/null 2>&1; then
  echo "FAIL: earlier Day 0 snapshot ${SNAP1} should be pruned at Day 8" >&2; exit 1
fi
SNAP5="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/desktop-code" | tail -n 1)"

T_DAY35="$(( T_DAY0 + 35 * 86400 + 10800 ))"
run_sync_as_nobody "$T_DAY35"
run_snap_as_root "$T_DAY35"
CNT_D35="$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/desktop-code" | wc -l)"
[[ "$CNT_D35" -eq 2 ]] || { echo "FAIL: expected 2 snapshots at Day 35 (SNAP5 + SNAP6), got ${CNT_D35}" >&2; exit 1; }
zfs list -H -t snapshot -o name "$SNAP5" >/dev/null \
  || { echo "FAIL: Day 8 snapshot ${SNAP5} should survive at Day 35" >&2; exit 1; }
if zfs list -H -t snapshot -o name "$SNAP4" >/dev/null 2>&1; then
  echo "FAIL: Day 0 snapshot ${SNAP4} (>30d) should be pruned at Day 35" >&2; exit 1
fi
SNAP6="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/desktop-code" | tail -n 1)"
echo "PASS: Day 8 daily sparsification and Day 35 expiry on real ZFS"

echo "[10/10] Testing unreachable desktop (40 days offline -> exit 0, ZERO snapshots taken or pruned, then recovery)"
T_OFFLINE="$(( T_DAY0 + 75 * 86400 + 10800 ))"
run_sync_as_nobody "$T_OFFLINE" IT_UNREACHABLE=1
python3 - "$SYNC_RESULT" <<'PY'
import json, sys
sr = json.load(open(sys.argv[1]))
assert sr["synced"] is False and sr["ok"] is True, sr
assert isinstance(sr["unreachable"], dict) and sr["unreachable"]["count"] == 1, sr
PY

run_snap_as_root "$T_OFFLINE"
CNT_OFF="$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/desktop-code" | wc -l)"
[[ "$CNT_OFF" -eq 2 ]] || { echo "FAIL: offline host must NOT delete snapshots (expected 2, got ${CNT_OFF})" >&2; exit 1; }
zfs list -H -t snapshot -o name "$SNAP5" >/dev/null \
  || { echo "FAIL: SNAP5 must survive 40-day offline period" >&2; exit 1; }
zfs list -H -t snapshot -o name "$SNAP6" >/dev/null \
  || { echo "FAIL: SNAP6 must survive 40-day offline period" >&2; exit 1; }
python3 - "$HOST_STATUS" <<'PY'
import json, sys
hs = json.load(open(sys.argv[1]))
assert hs["ok"] is True and hs["snapshot_taken"] is False, hs
PY

# Recovery 5 minutes later: sync reconnects, clears unreachable, and reports merged vault.json with host info.
run_sync_as_nobody "$(( T_OFFLINE + 300 ))"
python3 - "$SYNC_RESULT" "$SRC_REPORT" <<'PY'
import json, sys
sr = json.load(open(sys.argv[1]))
rep = json.load(open(sys.argv[2]))
assert sr["synced"] is True and sr["unreachable"] is None, sr
assert rep["unreachable"] is None and isinstance(rep.get("host"), dict), rep
PY
echo "PASS: unreachable 40-day offline preservation and recovery"
