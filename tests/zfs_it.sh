#!/usr/bin/env bash
# Real OpenZFS + real findmnt + real rsync + real rrsync multi-source integration drill using temporary file-backed pools.
# Pool names strictly start with `snapui-it-` and backing files live under `/var/tmp/snapui-it/`.
# Simulates the multi-host LXC split architecture with TWO child datasets (desktop + laptop) and TWO simulated sources:
#   - `vault/sources` parent dataset with total quota, child datasets `vault/sources/desktop` & `vault/sources/laptop`
#   - `code-vault-sync` runs unprivileged as `nobody`, writing per-source mirror & /state/<name>/sync-result.json
#   - `code-vault-snap` runs offline as `root`, snapping/holding/pruning per source & writing /hoststatus/<name>/host-status.json
#   - covers one source online & pruning while the second source stays offline (zero new snaps, zero deletions),
#     plus unregistered directory ignore, per-host report isolation, and unprivileged vault-preview.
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
    echo "=== ALL REAL-ZFS + REAL-RSYNC (MULTI-SOURCE LXC SYNC/SNAP) INTEGRATION CHECKS PASSED ==="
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
  "${WORK_DIR}/mnt-vault/sources" \
  "${WORK_DIR}/etc-src/desktop" \
  "${WORK_DIR}/etc-src/laptop" \
  "${WORK_DIR}/etc-ct" \
  "${WORK_DIR}/etc-host" \
  "${WORK_DIR}/var/vault/desktop" \
  "${WORK_DIR}/var/vault/laptop" \
  "${WORK_DIR}/var/vault-request/desktop" \
  "${WORK_DIR}/var/vault-request/laptop" \
  "${WORK_DIR}/var/host-sources" \
  "${WORK_DIR}/ct/state/desktop" \
  "${WORK_DIR}/ct/state/laptop" \
  "${WORK_DIR}/ct/hoststatus/desktop" \
  "${WORK_DIR}/ct/hoststatus/laptop" \
  "${WORK_DIR}/bin"

chmod 0755 \
  "${WORK_DIR}" \
  "${WORK_DIR}/sys" \
  "${WORK_DIR}/mnt-src" \
  "${WORK_DIR}/mnt-vault" \
  "${WORK_DIR}/mnt-vault/sources" \
  "${WORK_DIR}/etc-src" \
  "${WORK_DIR}/etc-src/desktop" \
  "${WORK_DIR}/etc-src/laptop" \
  "${WORK_DIR}/etc-ct" \
  "${WORK_DIR}/etc-host" \
  "${WORK_DIR}/var" \
  "${WORK_DIR}/var/vault" \
  "${WORK_DIR}/var/vault-request" \
  "${WORK_DIR}/var/vault-request/desktop" \
  "${WORK_DIR}/var/vault-request/laptop" \
  "${WORK_DIR}/ct" \
  "${WORK_DIR}/ct/hoststatus" \
  "${WORK_DIR}/ct/hoststatus/desktop" \
  "${WORK_DIR}/ct/hoststatus/laptop" \
  "${WORK_DIR}/bin"
chmod 0700 "${WORK_DIR}/var/host-sources"
chown -R "${RUN_AS_USER}:${RUN_AS_GROUP}" "${WORK_DIR}/ct/state" "${WORK_DIR}/var/vault/desktop" "${WORK_DIR}/var/vault/laptop"
chmod 0755 "${WORK_DIR}/ct/state" "${WORK_DIR}/ct/state/desktop" "${WORK_DIR}/ct/state/laptop" \
           "${WORK_DIR}/var/vault/desktop" "${WORK_DIR}/var/vault/laptop"

# Copy system/ scripts into WORK_DIR/sys so `nobody` can traverse/execute them
# even if PROJECT_DIR lives under a restricted path or under /data (during unshare -m preview test).
cp -a "${ORIG_SYS_DIR}/." "${WORK_DIR}/sys/"
chmod 0755 "${WORK_DIR}/sys/zfs-autosnap" \
           "${WORK_DIR}/sys/zfs-autosnap-admin" \
           "${WORK_DIR}/sys/zfs-vault-agent" \
           "${WORK_DIR}/sys/code-vault-sync" \
           "${WORK_DIR}/sys/code-vault-snap"
chmod 0644 "${WORK_DIR}/sys/code_vault_common.py"
SYS_DIR="${WORK_DIR}/sys"

truncate -s 160M "${WORK_DIR}/src.img" "${WORK_DIR}/vault.img"

echo "[1/10] Creating temporary file-backed ZFS pools with vault/sources + 2 child datasets (desktop, laptop)"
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
         "${WORK_DIR}/mnt-src/home/alice/code/node_modules/pkg" \
         "${WORK_DIR}/mnt-src/alt/sub"

# Seed source 1 (`desktop`, rrsync_root=/data)
PROJ_ROOT="${WORK_DIR}/mnt-src/data/projects"
DEMO="${PROJ_ROOT}/demo"
printf '*.log\n.env\n' > "${DEMO}/.gitignore"
printf 'print("hello desktop")\n' > "${DEMO}/app.py"
printf 'package vendor\n' > "${DEMO}/vendor/lib.go"
printf 'all:\n' > "${DEMO}/build/Makefile"
printf 'SECRET=1\n' > "${DEMO}/.env"
printf 'ignore me\n' > "${DEMO}/debug.log"
printf 'exclude me\n' > "${DEMO}/node_modules/pkg/index.js"
printf 'exclude me\n' > "${DEMO}/.pp/tmp/scratch.txt"
printf 'root_data_excluded\n' > "${PROJ_ROOT}/data/big.bin"
printf 'ROOT_DATA_ENV=0\n' > "${PROJ_ROOT}/data/.env"
printf '{"keep": true}\n' > "${DEMO}/data/fixture.json"
printf 'no\n' > "${PROJ_ROOT}/scratch/a.txt"
printf 'NO_ENV=1\n' > "${PROJ_ROOT}/scratch/.env"
printf 'no\n' > "${DEMO}/scratch/b.txt"
printf 'NO_ENV=2\n' > "${DEMO}/scratch/.env"
for i in $(seq -w 1 35); do
  printf 'mod=%s\n' "$i" > "${DEMO}/mod_${i}.py"
done
printf 'extra=1\n' > "${WORK_DIR}/mnt-src/data/extra/readme.txt"

# Seed source 2 (`laptop`, rrsync_root=/home/alice)
LAP_CODE="${WORK_DIR}/mnt-src/home/alice/code"
printf 'print("hello laptop")\n' > "${LAP_CODE}/laptop_app.py"
printf 'LAP_SECRET=1\n' > "${LAP_CODE}/.env"
printf 'exclude me\n' > "${LAP_CODE}/node_modules/pkg/index.js"
chmod -R a+rX "${WORK_DIR}/mnt-src"

# Vault pool with parent dataset `sources` (total quota) and 2 per-source child datasets!
zpool create -f -o ashift=12 -O compression=lz4 -O mountpoint=none "$VAULT_POOL" "${WORK_DIR}/vault.img"
VAULT_MNT_BASE="${WORK_DIR}/mnt-vault/sources"
VAULT_MNT_DESK="${VAULT_MNT_BASE}/desktop"
VAULT_MNT_LAP="${VAULT_MNT_BASE}/laptop"
zfs create -o mountpoint=none -o quota=130M "${VAULT_POOL}/sources"
zfs create -o mountpoint="${VAULT_MNT_DESK}" -o quota=90M -o snapdir=hidden "${VAULT_POOL}/sources/desktop"
zfs create -o mountpoint="${VAULT_MNT_LAP}" -o quota=60M -o snapdir=hidden "${VAULT_POOL}/sources/laptop"
chown "${RUN_AS_USER}:${RUN_AS_GROUP}" "${VAULT_MNT_DESK}" "${VAULT_MNT_LAP}"
chmod 0755 "${VAULT_MNT_DESK}" "${VAULT_MNT_LAP}"

SRC_CONFIG_DESK="${WORK_DIR}/etc-src/desktop/config.json"
SRC_CONFIG_LAP="${WORK_DIR}/etc-src/laptop/config.json"
SRC_STATUS="${WORK_DIR}/var/status.json"
SRC_REPORT_DESK="${WORK_DIR}/var/vault/desktop/vault.json"
SRC_REPORT_LAP="${WORK_DIR}/var/vault/laptop/vault.json"
SRC_REQUEST_DESK="${WORK_DIR}/var/vault-request/desktop/request"
SRC_REQUEST_LAP="${WORK_DIR}/var/vault-request/laptop/request"

CT_STATE_DIR="${WORK_DIR}/ct/state"
CT_HOSTSTATUS_DIR="${WORK_DIR}/ct/hoststatus"
SYNC_CONFIG="${WORK_DIR}/etc-ct/sync.json"
SNAP_CONFIG="${WORK_DIR}/etc-host/snap.json"
HOST_STATE_DIR="${WORK_DIR}/var/host-sources"
HOST_LOCK="${HOST_STATE_DIR}/snap.lock"

cat > "$SRC_CONFIG_DESK" <<EOF
{
  "dirs": ["${WORK_DIR}/mnt-src/data"],
  "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
  "retired": {},
  "vault": {
    "root": "/data",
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
cat > "$SRC_CONFIG_LAP" <<EOF
{
  "dirs": ["${WORK_DIR}/mnt-src/home"],
  "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
  "retired": {},
  "vault": {
    "root": "/home/alice",
    "dirs": ["/home/alice/code"],
    "exclude": [".pp/tmp/", "node_modules/"],
    "dir_excludes": {},
    "keep_env": true,
    "respect_gitignore": true,
    "every_minutes": 20,
    "keep_all_days": 7,
    "keep_daily_days": 30
  }
}
EOF
chmod 0644 "$SRC_CONFIG_DESK" "$SRC_CONFIG_LAP"

echo "[2/10] Testing zfs-autosnap-admin (seed-map, strict paths, vault.root, dir_excludes, vault-set)"
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${SYS_DIR}/zfs-autosnap-admin" seed-map >/dev/null
[[ -f "${SRC_CONFIG_DESK}.bak" ]] || { echo "FAIL: config.json.bak missing after seed-map" >&2; exit 1; }

if PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${SYS_DIR}/zfs-autosnap-admin" seed-map >/dev/null 2>&1; then
  echo "FAIL: seed-map should require --force when dir_datasets already exists" >&2; exit 1
fi
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${SYS_DIR}/zfs-autosnap-admin" seed-map --force >/dev/null

PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${SYS_DIR}/zfs-autosnap-admin" add-dir "${WORK_DIR}/mnt-src/home/spp" >/dev/null
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${SYS_DIR}/zfs-autosnap-admin" set-keep hourly 2 >/dev/null
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${SYS_DIR}/zfs-autosnap-admin" vault-add-exclude ".tox/" >/dev/null
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${SYS_DIR}/zfs-autosnap-admin" vault-set-dir-excludes /data/projects "/data/" "scratch/" >/dev/null
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${SYS_DIR}/zfs-autosnap-admin" vault-set keep_all_days 7 >/dev/null
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${SYS_DIR}/zfs-autosnap-admin" vault-set keep_daily_days 30 >/dev/null

if PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${SYS_DIR}/zfs-autosnap-admin" vault-set keep_last 2 >/dev/null 2>&1; then
  echo "FAIL: admin should reject removed key keep_last" >&2; exit 1
fi
if PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${SYS_DIR}/zfs-autosnap-admin" vault-add-dir /home/spp >/dev/null 2>&1; then
  echo "FAIL: admin should reject vault dir outside vault.root (/data)" >&2; exit 1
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

chk_ok="$(setpriv --reuid="$uid" --regid="$gid" --init-groups -- \
  env HOME=/tmp ZFS_AUTOSNAP_CONFIG="$cfg" "$admin" vault-check-dir /data/extra)"
python3 - "$chk_ok" <<'PY'
import json, sys
d = json.loads(sys.argv[1])
assert d["ok"] is True and d["overlaps"] == [], d
PY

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
EOF
  chmod 0755 "$PREVIEW_NS_SH"
  unshare -m --propagation private bash "$PREVIEW_NS_SH" \
    "${WORK_DIR}/mnt-src/data" "$RUN_AS_UID" "$RUN_AS_GID" "${SYS_DIR}/zfs-autosnap-admin" "$SRC_CONFIG_DESK"
  echo "PASS: unprivileged vault-check-dir & vault-preview on real ZFS"
else
  echo "WARN: /data mountpoint not present on host; skipping unshare -m vault-preview check"
fi

echo "[4/10] Testing zfs-autosnap (migration, P1-5 unmount guard, P1-6 clock rollback) and replace-dir"
zfs snapshot "${SRC_POOL}/data@auto-hourly-20261201-0000"
sleep 1
ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" ZFS_AUTOSNAP_STATUS="$SRC_STATUS" \
  "${SYS_DIR}/zfs-autosnap" hourly

zfs holds -H "${SRC_POOL}/data@auto-hourly-20261201-0000" | grep -q $'\tautosnap\t' \
  || { echo "FAIL: migration did not hold pre-existing snapshot" >&2; exit 1; }

BEFORE_CNT="$(zfs list -H -t snapshot -o name -d 1 "${SRC_POOL}/data" | wc -l)"
set +e
ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" ZFS_AUTOSNAP_STATUS="$SRC_STATUS" \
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
ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" ZFS_AUTOSNAP_STATUS="$SRC_STATUS" \
  "${SYS_DIR}/zfs-autosnap" hourly >/dev/null 2>&1
rc_unm=$?
set -e
[[ "$rc_unm" -ne 0 ]] || { echo "FAIL: unmounted subdataset should exit non-zero" >&2; exit 1; }
HOME_AFTER="$(zfs list -H -t snapshot -o name -d 1 "${SRC_POOL}/home" | wc -l)"
[[ "$HOME_AFTER" -eq "$HOME_BEFORE" ]] || { echo "FAIL: unmounted dataset had snapshots deleted" >&2; exit 1; }
zfs mount "${SRC_POOL}/home"

PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${SYS_DIR}/zfs-autosnap-admin" replace-dir "${WORK_DIR}/mnt-src/home/spp" "${WORK_DIR}/mnt-src/alt/sub" >/dev/null
echo "PASS: zfs-autosnap and replace-dir"

echo "[5/10] Testing zfs-vault-agent for both desktop (/data) and laptop (/home/alice)"
SSH_ORIGINAL_COMMAND="config" ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" ZFS_VAULT_REPORT="$SRC_REPORT_DESK" \
  ZFS_VAULT_REQUEST_FILE="$SRC_REQUEST_DESK" \
  "${SYS_DIR}/zfs-vault-agent" | python3 -c 'import json, sys; d = json.load(sys.stdin); assert d["root"] == "/data" and d["dirs"] == ["/data/projects"]'

SSH_ORIGINAL_COMMAND="config" ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_LAP" ZFS_VAULT_REPORT="$SRC_REPORT_LAP" \
  ZFS_VAULT_REQUEST_FILE="$SRC_REQUEST_LAP" \
  "${SYS_DIR}/zfs-vault-agent" | python3 -c 'import json, sys; d = json.load(sys.stdin); assert d["root"] == "/home/alice" and d["dirs"] == ["/home/alice/code"]'

set +e
SSH_ORIGINAL_COMMAND="id" ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" ZFS_VAULT_REPORT="$SRC_REPORT_DESK" \
  "${SYS_DIR}/zfs-vault-agent" >/dev/null 2>&1
rc_cmd=$?
set -e
[[ "$rc_cmd" -eq 2 ]] || { echo "FAIL: zfs-vault-agent should exit 2 for disallowed command" >&2; exit 1; }
echo "PASS: zfs-vault-agent"

echo "[6/10] Preparing multi-source sync.json, snap.json, SSH wrapper, and verifying zfs_admin_snapshot guard"
FAKE_LVS="${WORK_DIR}/bin/fake-lvs"
cat > "$FAKE_LVS" <<'EOF'
#!/usr/bin/env bash
echo "  20.00  10.00"
EOF
chmod 0755 "$FAKE_LVS"

KNOWN_HOSTS="${WORK_DIR}/etc-ct/known_hosts"
touch "$KNOWN_HOSTS"
chmod 0644 "$KNOWN_HOSTS"

LOCAL_SSH="${WORK_DIR}/bin/local-ssh"
cat > "$LOCAL_SSH" <<EOF
#!/usr/bin/python3
import os, subprocess, sys

args = sys.argv[1:]
port = 22
login = None
i = 0
while i < len(args):
    if args[i] == "-p" and i + 1 < len(args):
        port = int(args[i + 1])
        i += 2
    elif args[i] == "-l" and i + 1 < len(args):
        login = args[i + 1]
        i += 2
    elif args[i] in ("-i", "-o") and i + 1 < len(args):
        i += 2
    elif args[i].startswith("-"):
        i += 1
    else:
        break

target = args[i]
rest = args[i + 1 :]
if "@" in target:
    user, host = target.split("@", 1)
else:
    user, host = login, target

offline = {h.strip() for h in os.environ.get("IT_OFFLINE_HOSTS", "").split(",") if h.strip()}
if host in offline:
    sys.stderr.write(f"ssh: connect to host {host} port {port}: Connection timed out\n")
    sys.exit(255)

hosts = {
    ("desktop.it", 22): {
        "cfg": "${SRC_CONFIG_DESK}",
        "rep": "${SRC_REPORT_DESK}",
        "req": "${SRC_REQUEST_DESK}",
        "rr": "${WORK_DIR}/mnt-src/data",
    },
    ("laptop.it", 2222): {
        "cfg": "${SRC_CONFIG_LAP}",
        "rep": "${SRC_REPORT_LAP}",
        "req": "${SRC_REQUEST_LAP}",
        "rr": "${WORK_DIR}/mnt-src/home/alice",
    },
}
h = hosts.get((host, port))
if not h:
    sys.stderr.write(f"ssh: unknown host {host}:{port}\n")
    sys.exit(255)

env = dict(os.environ)
env["SSH_ORIGINAL_COMMAND"] = " ".join(rest)
if user == "zfsbackup":
    env["ZFS_AUTOSNAP_CONFIG"] = h["cfg"]
    env["ZFS_VAULT_REPORT"] = h["rep"]
    env["ZFS_VAULT_REQUEST_FILE"] = h["req"]
    sys.exit(subprocess.run(["${SYS_DIR}/zfs-vault-agent"], env=env, check=False).returncode)

sys.exit(subprocess.run(["/usr/bin/rrsync", "-ro", h["rr"]], env=env, check=False).returncode)
EOF
chmod 0755 "$LOCAL_SSH"

cat > "$SYNC_CONFIG" <<EOF
{
  "pull_key": "/dev/null",
  "report_key": "/dev/null",
  "known_hosts": "${KNOWN_HOSTS}",
  "mirror_dir": "${VAULT_MNT_BASE}",
  "state_dir": "${CT_STATE_DIR}",
  "hoststatus_dir": "${CT_HOSTSTATUS_DIR}",
  "delete_alert_min": 20,
  "delete_alert_ratio": 0.10,
  "rsync_timeout": 60,
  "max_delete_ratio": 0.2,
  "ssh_connect_timeout": 10,
  "sources": [
    {
      "name": "desktop",
      "host": "desktop.it",
      "port": 22,
      "rrsync_root": "/data"
    },
    {
      "name": "laptop",
      "host": "laptop.it",
      "port": 2222,
      "rrsync_root": "/home/alice"
    }
  ]
}
EOF
chmod 0644 "$SYNC_CONFIG"

cat > "$SNAP_CONFIG" <<EOF
{
  "parent_dataset": "${VAULT_POOL}/sources",
  "thinpool": "pve/data",
  "thinpool_stop_percent": 90,
  "state_dir": "${CT_STATE_DIR}",
  "hoststatus_dir": "${CT_HOSTSTATUS_DIR}",
  "host_state_dir": "${HOST_STATE_DIR}",
  "keep_all_days": 7,
  "keep_daily_days_floor": 30,
  "min_interval_minutes": 10,
  "pool_stop_percent": 95,
  "quota_stop_percent": 95,
  "sources": {
    "desktop": {
      "dataset": "${VAULT_POOL}/sources/desktop",
      "mountpoint": "${VAULT_MNT_DESK}",
      "quota_stop_percent": 95
    },
    "laptop": {
      "dataset": "${VAULT_POOL}/sources/laptop",
      "mountpoint": "${VAULT_MNT_LAP}",
      "quota_stop_percent": 95
    }
  }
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

ADMIN_SNAP_ONE="${WORK_DIR}/zfs_admin_snapshot_one"
printf '1\n' > "$ADMIN_SNAP_ONE"
T_DAY0="$(python3 -c 'import datetime; print(int(datetime.datetime(2026, 12, 1, 9, 0, 0).timestamp()))')"
set +e
run_snap_as_root "$T_DAY0" ZFS_ADMIN_SNAPSHOT_PARAM_PATH="$ADMIN_SNAP_ONE" >/dev/null 2>&1
rc_adm=$?
set -e
[[ "$rc_adm" -ne 0 ]] || { echo "FAIL: code-vault-snap must fail when zfs_admin_snapshot != 0" >&2; exit 1; }
echo "PASS: zfs_admin_snapshot=1 rejected"

echo "[7/10] Running 2-source sync (nobody) + snap (root): dir_excludes, isolation, unregistered dir ignore, nonce"
# Plant an unregistered source dir under ct/state; host snap must ignore it completely!
mkdir -p "${CT_STATE_DIR}/rogue"
printf '{"schema_version":1,"source":"rogue"}\n' > "${CT_STATE_DIR}/rogue/sync-result.json"
chown -R "${RUN_AS_USER}:${RUN_AS_GROUP}" "${CT_STATE_DIR}/rogue"

run_sync_as_nobody "$T_DAY0"
DST_DESK_PROJ="${VAULT_MNT_DESK}/data/projects"
DST_DESK_DEMO="${DST_DESK_PROJ}/demo"
DST_LAP_CODE="${VAULT_MNT_LAP}/home/alice/code"

[[ -f "${DST_DESK_DEMO}/app.py" ]]
[[ -f "${DST_DESK_DEMO}/.env" ]]
[[ -f "${DST_DESK_DEMO}/data/fixture.json" ]]
[[ ! -e "${DST_DESK_DEMO}/debug.log" ]]
[[ ! -e "${DST_DESK_DEMO}/node_modules" ]]
[[ ! -e "${DST_DESK_PROJ}/data" ]]
[[ ! -e "${DST_DESK_PROJ}/scratch" ]]
[[ -f "${DST_LAP_CODE}/laptop_app.py" ]]
[[ -f "${DST_LAP_CODE}/.env" ]]
[[ ! -e "${DST_LAP_CODE}/node_modules" ]]
[[ ! -e "${VAULT_MNT_DESK}/home" ]]
[[ ! -e "${VAULT_MNT_LAP}/data" ]]

run_snap_as_root "$T_DAY0"
DESK_SNAP1="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/desktop" | tail -n 1)"
LAP_SNAP1="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/laptop" | tail -n 1)"
zfs holds -H "$DESK_SNAP1" | grep -q $'\tvault\t'
zfs holds -H "$LAP_SNAP1" | grep -q $'\tvault\t'
[[ ! -e "${HOST_STATE_DIR}/rogue.json" ]]
[[ ! -e "${CT_HOSTSTATUS_DIR}/rogue/host-status.json" ]]

# Trigger immediate backup ONLY on desktop (11m later) -> desktop gets SNAP2, laptop stays at 1 snapshot;
# also verify strict report privacy between desktop and laptop!
printf 'it-desk-nonce-001\n' > "$SRC_REQUEST_DESK"
chmod 0644 "$SRC_REQUEST_DESK"
run_sync_as_nobody "$(( T_DAY0 + 660 ))"
run_snap_as_root "$(( T_DAY0 + 660 ))"
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq 2 ]]
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/laptop" | wc -l)" -eq 1 ]]
DESK_SNAP2="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/desktop" | tail -n 1)"
python3 - "$SRC_REPORT_DESK" "$SRC_REPORT_LAP" <<'PY'
import json, sys
desk_txt = open(sys.argv[1]).read()
lap_txt = open(sys.argv[2]).read()
assert "laptop" not in desk_txt and "alice" not in desk_txt, desk_txt
assert "desktop" not in lap_txt and "/data/projects" not in lap_txt, lap_txt
d = json.loads(desk_txt)
assert d["source"] == "desktop" and d["triggered_by_nonce"] == "it-desk-nonce-001", d
assert d["unreachable"] is None and isinstance(d.get("host"), dict), d
PY
echo "PASS: 2-source sync(nobody) + snap(root), privacy isolation, unregistered ignore, and per-source nonce"

echo "[8/10] Testing unconditional 7-day floor on desktop (anomaly + recovery on Day 0)"
for i in $(seq -w 1 30); do
  rm -f "${DEMO}/mod_${i}.py"
  printf 'replacement=%s\n' "$i" > "${DEMO}/new_${i}.py"
done
chmod -R a+rX "${WORK_DIR}/mnt-src"

set +e
run_sync_as_nobody "$(( T_DAY0 + 3600 ))"
rc_anom=$?
set -e
[[ "$rc_anom" -ne 0 ]] || { echo "FAIL: anomaly sync run must exit non-zero" >&2; exit 1; }

run_snap_as_root "$(( T_DAY0 + 3600 ))"
python3 - "${CT_HOSTSTATUS_DIR}/desktop/host-status.json" "${DESK_SNAP2##*@}" <<'PY'
import json, sys
hs = json.load(open(sys.argv[1]))
assert hs["source"] == "desktop" and hs["snapshot_taken"] is True, hs
assert len(hs["anomalies"]) == 1 and hs["anomalies"][0]["last_snapshot_before"] == sys.argv[2], hs["anomalies"]
assert hs["anomalies"][0]["recoverable_until"], hs["anomalies"]
PY

# Day 0 11:00 recovery -> desktop now has 4 Day 0 snapshots, laptop has 3 Day 0 snapshots (all within 7-day floor).
run_sync_as_nobody "$(( T_DAY0 + 7200 ))"
run_snap_as_root "$(( T_DAY0 + 7200 ))"
DESK_SNAP4="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/desktop" | tail -n 1)"
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq 4 ]]
LAP_CNT_D0="$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/laptop" | wc -l)"
[[ "$LAP_CNT_D0" -eq 3 ]]
echo "PASS: 7-day floor preserved all Day 0 snapshots (desktop=4, laptop=3)"

echo "[9/10] Testing Day 8 & Day 35: desktop online & sparsified while laptop stays OFFLINE (zero deletions on laptop!)"
T_DAY8="$(( T_DAY0 + 8 * 86400 + 10800 ))"
run_sync_as_nobody "$T_DAY8" IT_OFFLINE_HOSTS="laptop.it"
run_snap_as_root "$T_DAY8"

[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq 2 ]]
zfs list -H -t snapshot -o name "$DESK_SNAP4" >/dev/null
if zfs list -H -t snapshot -o name "$DESK_SNAP1" >/dev/null 2>&1; then
  echo "FAIL: earlier desktop Day 0 snapshot should be pruned at Day 8" >&2; exit 1
fi
DESK_SNAP5="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/desktop" | tail -n 1)"
# Laptop offline -> all 3 Day 0 snapshots untouched!
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/laptop" | wc -l)" -eq 3 ]]

T_DAY35="$(( T_DAY0 + 35 * 86400 + 10800 ))"
run_sync_as_nobody "$T_DAY35" IT_OFFLINE_HOSTS="laptop.it"
run_snap_as_root "$T_DAY35"

[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq 2 ]]
zfs list -H -t snapshot -o name "$DESK_SNAP5" >/dev/null
if zfs list -H -t snapshot -o name "$DESK_SNAP4" >/dev/null 2>&1; then
  echo "FAIL: desktop Day 0 snapshot (>30d) should be pruned at Day 35" >&2; exit 1
fi
# Laptop STILL offline at Day 35 (>30d) -> STILL all 3 Day 0 snapshots untouched!
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/laptop" | wc -l)" -eq 3 ]]
zfs list -H -t snapshot -o name "$LAP_SNAP1" >/dev/null
python3 - "${CT_STATE_DIR}/laptop/sync-result.json" "${CT_HOSTSTATUS_DIR}/laptop/host-status.json" <<'PY'
import json, sys
sr = json.load(open(sys.argv[1]))
hs = json.load(open(sys.argv[2]))
assert sr["source"] == "laptop" and sr["synced"] is False and sr["ok"] is True, sr
assert sr["unreachable"]["count"] == 2, sr
assert hs["source"] == "laptop" and hs["ok"] is True and hs["snapshot_taken"] is False, hs
PY
echo "PASS: desktop sparsified on Day 8 & Day 35 while offline laptop kept all 3 snapshots untouched"

echo "[10/10] Testing laptop reconnect recovery and isolated report delivery"
run_sync_as_nobody "$(( T_DAY35 + 300 ))"
python3 - "${CT_STATE_DIR}/laptop/sync-result.json" "$SRC_REPORT_LAP" <<'PY'
import json, sys
sr = json.load(open(sys.argv[1]))
rep_txt = open(sys.argv[2]).read()
assert "desktop" not in rep_txt and "/data/projects" not in rep_txt, rep_txt
rep = json.loads(rep_txt)
assert sr["source"] == "laptop" and sr["synced"] is True and sr["unreachable"] is None, sr
assert rep["source"] == "laptop" and rep["unreachable"] is None and isinstance(rep.get("host"), dict), rep
PY
echo "PASS: laptop recovery cleared unreachable and delivered isolated vault.json"
