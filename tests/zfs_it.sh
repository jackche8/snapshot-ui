#!/usr/bin/env bash
# Real OpenZFS + real findmnt + real rsync + real rrsync host-driven multi-source integration drill.
# Pool names strictly start with `snapui-it-` and backing files live under `/var/tmp/snapui-it/`.
# Simulates the Round 8 host-driven sequential LXC architecture with TWO child datasets (desktop + laptop)
# and TWO distinct unprivileged UIDs (simulating container users vs-desktop & vs-laptop):
#   - `vault/sources` parent dataset with total quota; child datasets `vault/sources/{desktop,laptop}` mode 0700
#   - `code-vault-snap` (host root) drives `pct exec` -> `setpriv` (distinct UIDs) -> `code-vault-sync sync|report`
#   - covers B1 (ZFS creation retention), B4 (0700 + distinct UIDs + LXC mpN + source_name), B6 (awaiting follow-up),
#     B9 (seed-map unmounted child rejection + vault-preview complete=false), B11 (env override + rc=1 + reason assert),
#     offline laptop preservation while desktop sparsifies, and per-host report privacy.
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

# Pick two distinct non-root system accounts to simulate vs-desktop and vs-laptop UID isolation (B4).
USER_DESK="nobody"
UID_DESK="$(id -u "$USER_DESK")"
GID_DESK="$(id -g "$USER_DESK")"
GROUP_DESK="$(id -gn "$USER_DESK")"

USER_LAP=""
for cand in daemon bin sys games mail sync; do
  if id -u "$cand" >/dev/null 2>&1; then
    cid="$(id -u "$cand")"
    if [[ "$cid" -gt 0 && "$cid" -ne "$UID_DESK" ]]; then
      USER_LAP="$cand"
      break
    fi
  fi
done
if [[ -z "$USER_LAP" ]]; then
  echo "ERROR: could not find a second distinct non-root system user" >&2
  exit 1
fi
UID_LAP="$(id -u "$USER_LAP")"
GID_LAP="$(id -g "$USER_LAP")"
GROUP_LAP="$(id -gn "$USER_LAP")"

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
    echo "=== ALL REAL-ZFS + REAL-RSYNC (HOST-DRIVEN MULTI-SOURCE) INTEGRATION CHECKS PASSED ==="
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
  "${WORK_DIR}/ct/keys/desktop" \
  "${WORK_DIR}/ct/keys/laptop" \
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
  "${WORK_DIR}/ct/state" \
  "${WORK_DIR}/ct/keys" \
  "${WORK_DIR}/bin"
chmod 0700 "${WORK_DIR}/var/host-sources"

chown "${USER_DESK}:${GROUP_DESK}" \
  "${WORK_DIR}/ct/state/desktop" "${WORK_DIR}/ct/keys/desktop" "${WORK_DIR}/var/vault/desktop"
chown "${USER_LAP}:${GROUP_LAP}" \
  "${WORK_DIR}/ct/state/laptop" "${WORK_DIR}/ct/keys/laptop" "${WORK_DIR}/var/vault/laptop"
chmod 0700 "${WORK_DIR}/ct/state/desktop" "${WORK_DIR}/ct/state/laptop" \
           "${WORK_DIR}/ct/keys/desktop" "${WORK_DIR}/ct/keys/laptop"
chmod 0755 "${WORK_DIR}/var/vault/desktop" "${WORK_DIR}/var/vault/laptop"

# Copy system/ scripts into WORK_DIR/sys so unprivileged users can execute them cleanly.
cp -a "${ORIG_SYS_DIR}/." "${WORK_DIR}/sys/"
chmod 0755 "${WORK_DIR}/sys/zfs-autosnap" \
           "${WORK_DIR}/sys/zfs-autosnap-admin" \
           "${WORK_DIR}/sys/zfs-vault-agent" \
           "${WORK_DIR}/sys/code-vault-sync" \
           "${WORK_DIR}/sys/code-vault-snap"
chmod 0644 "${WORK_DIR}/sys/code_vault_common.py"
SYS_DIR="${WORK_DIR}/sys"

truncate -s 160M "${WORK_DIR}/src.img" "${WORK_DIR}/vault.img"

echo "[1/11] Creating temporary file-backed ZFS pools with vault/sources + 2 distinct-UID 0700 child datasets"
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

# Vault pool with parent dataset `sources` (total quota) and 2 per-source 0700 child datasets with distinct UIDs (B4)!
zpool create -f -o ashift=12 -O compression=lz4 -O mountpoint=none "$VAULT_POOL" "${WORK_DIR}/vault.img"
VAULT_MNT_BASE="${WORK_DIR}/mnt-vault/sources"
VAULT_MNT_DESK="${VAULT_MNT_BASE}/desktop"
VAULT_MNT_LAP="${VAULT_MNT_BASE}/laptop"
zfs create -o mountpoint=none -o quota=130M "${VAULT_POOL}/sources"
zfs create -o mountpoint="${VAULT_MNT_DESK}" -o quota=90M -o snapdir=hidden "${VAULT_POOL}/sources/desktop"
zfs create -o mountpoint="${VAULT_MNT_LAP}" -o quota=60M -o snapdir=hidden "${VAULT_POOL}/sources/laptop"
chown "${USER_DESK}:${GROUP_DESK}" "${VAULT_MNT_DESK}"
chown "${USER_LAP}:${GROUP_LAP}" "${VAULT_MNT_LAP}"
chmod 0700 "${VAULT_MNT_DESK}" "${VAULT_MNT_LAP}"

# B4 real OS permission isolation verification: USER_DESK must NOT be able to write into USER_LAP's 0700 mirror!
if setpriv --reuid="$UID_DESK" --regid="$GID_DESK" --init-groups -- \
  touch "${VAULT_MNT_LAP}/cross_write_probe" 2>/dev/null; then
  echo "FAIL: B4 isolation broken — ${USER_DESK} wrote into ${USER_LAP} mirror" >&2
  exit 1
fi
echo "PASS: B4 0700 cross-UID mirror isolation (${USER_DESK}=${UID_DESK} cannot write ${USER_LAP}=${UID_LAP})"

SRC_CONFIG_DESK="${WORK_DIR}/etc-src/desktop/config.json"
SRC_CONFIG_LAP="${WORK_DIR}/etc-src/laptop/config.json"
SRC_STATUS="${WORK_DIR}/var/status.json"
SRC_REPORT_DESK="${WORK_DIR}/var/vault/desktop/vault.json"
SRC_REPORT_LAP="${WORK_DIR}/var/vault/laptop/vault.json"
SRC_REQUEST_DESK="${WORK_DIR}/var/vault-request/desktop/request"
SRC_REQUEST_LAP="${WORK_DIR}/var/vault-request/laptop/request"

CT_STATE_DIR="${WORK_DIR}/ct/state"
SYNC_CONFIG="${WORK_DIR}/etc-ct/sync.json"
SNAP_CONFIG="${WORK_DIR}/etc-host/snap.json"
PCT_CONF="${WORK_DIR}/etc-host/120.conf"
HOST_STATE_DIR="${WORK_DIR}/var/host-sources"
HOST_LOCK="${HOST_STATE_DIR}/snap.lock"

cat > "$SRC_CONFIG_DESK" <<EOF
{
  "dirs": ["${WORK_DIR}/mnt-src/data"],
  "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
  "retired": {},
  "vault": {
    "source_name": "desktop",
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
    "source_name": "laptop",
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

echo "[2/11] Testing zfs-autosnap-admin (seed-map, B9 unmounted child rejection, strict paths, dir_excludes)"
# B9: Unmounted child dataset under /data MUST cause seed-map to refuse!
zfs create -o mountpoint=/data/unmchild "${SRC_POOL}/data/unmchild"
zfs unmount "${SRC_POOL}/data/unmchild"
set +e
seed_unm_out="$(PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" "${SYS_DIR}/zfs-autosnap-admin" seed-map 2>&1)"
rc_seed_unm=$?
set -e
[[ "$rc_seed_unm" -ne 0 ]] || { echo "FAIL: B9 seed-map should reject unmounted child dataset" >&2; exit 1; }
printf '%s' "$seed_unm_out" | grep -q "unmchild" || { echo "FAIL: B9 seed-map output did not name unmchild: $seed_unm_out" >&2; exit 1; }
zfs destroy "${SRC_POOL}/data/unmchild"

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
echo "PASS: zfs-autosnap-admin privileged config operations & B9 seed-map"

echo "[3/11] Testing unprivileged vault-check-dir & vault-preview (incl. B9 complete=false on rc=23)"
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
assert d["ok"] is True and d["complete"] is True and d["incomplete_reason"] is None, d
assert d["parent"] == "/data/projects", d
assert d["included_bytes"] > 0 and isinstance(d["total_bytes"], int) and d["included_bytes"] < d["total_bytes"], d
by_name = {c["name"]: c for c in d["children"]}
assert by_name["data"]["excluded_by"] == "本目录 /data/", by_name["data"]
assert by_name["scratch"]["excluded_by"] == "本目录 scratch/", by_name["scratch"]
demo_ch = {c["name"]: c for c in by_name["demo"]["children"]}
assert demo_ch["node_modules"]["excluded_by"] == "全局 node_modules/", demo_ch["node_modules"]
assert demo_ch["scratch"]["excluded_by"] == "本目录 scratch/", demo_ch["scratch"]
assert demo_ch["data"]["excluded_by"] is None and demo_ch["data"]["included_bytes"] > 0, demo_ch["data"]
PY

# B9: Unreadable dir triggers real rsync rc=23 -> vault-preview MUST return complete=false!
mkdir -p /data/projects/demo/unreadable_dir
printf 'secret\n' > /data/projects/demo/unreadable_dir/f.txt
chmod 000 /data/projects/demo/unreadable_dir
prev_rc23="$(setpriv --reuid="$uid" --regid="$gid" --init-groups -- \
  env HOME=/tmp ZFS_AUTOSNAP_CONFIG="$cfg" "$admin" vault-preview /data/projects --depth 2 --timeout 8)"
chmod 755 /data/projects/demo/unreadable_dir
rm -rf /data/projects/demo/unreadable_dir
python3 - "$prev_rc23" <<'PY'
import json, sys
d = json.loads(sys.argv[1])
assert d["ok"] is True and d["complete"] is False and "23" in (d["incomplete_reason"] or ""), d
PY
EOF
  chmod 0755 "$PREVIEW_NS_SH"
  unshare -m --propagation private bash "$PREVIEW_NS_SH" \
    "${WORK_DIR}/mnt-src/data" "$UID_DESK" "$GID_DESK" "${SYS_DIR}/zfs-autosnap-admin" "$SRC_CONFIG_DESK"
  echo "PASS: unprivileged vault-check-dir & vault-preview (including B9 complete=false)"
else
  echo "WARN: /data mountpoint not present on host; skipping unshare -m vault-preview check"
fi

echo "[4/11] Testing zfs-autosnap (migration, P1-5 unmount guard, P1-6 clock rollback) and replace-dir"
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

echo "[5/11] Testing zfs-vault-agent config, B4 source_name report enforcement, and rejection"
SSH_ORIGINAL_COMMAND="config" ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" ZFS_VAULT_REPORT="$SRC_REPORT_DESK" \
  ZFS_VAULT_REQUEST_FILE="$SRC_REQUEST_DESK" \
  "${SYS_DIR}/zfs-vault-agent" | python3 -c 'import json, sys; d = json.load(sys.stdin); assert d["source_name"] == "desktop" and d["root"] == "/data"'

SSH_ORIGINAL_COMMAND="config" ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_LAP" ZFS_VAULT_REPORT="$SRC_REPORT_LAP" \
  ZFS_VAULT_REQUEST_FILE="$SRC_REQUEST_LAP" \
  "${SYS_DIR}/zfs-vault-agent" | python3 -c 'import json, sys; d = json.load(sys.stdin); assert d["source_name"] == "laptop" and d["root"] == "/home/alice"'

set +e
printf '{"source":"laptop","status":"backed_up","ok":true}\n' | \
  SSH_ORIGINAL_COMMAND="report" ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" ZFS_VAULT_REPORT="$SRC_REPORT_DESK" \
  "${SYS_DIR}/zfs-vault-agent" >/dev/null 2>&1
rc_wrong_src=$?
SSH_ORIGINAL_COMMAND="id" ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" ZFS_VAULT_REPORT="$SRC_REPORT_DESK" \
  "${SYS_DIR}/zfs-vault-agent" >/dev/null 2>&1
rc_cmd=$?
set -e
[[ "$rc_wrong_src" -eq 2 ]] || { echo "FAIL: B4 zfs-vault-agent must reject mismatched source (rc=${rc_wrong_src})" >&2; exit 1; }
[[ "$rc_cmd" -eq 2 ]] || { echo "FAIL: zfs-vault-agent must exit 2 for disallowed command" >&2; exit 1; }
echo "PASS: zfs-vault-agent"

echo "[6/11] Setting up host-driven pct wrapper, per-source keys, 120.conf, and testing B11 zfs_admin_snapshot guard"
FAKE_LVS="${WORK_DIR}/bin/fake-lvs"
cat > "$FAKE_LVS" <<'EOF'
#!/usr/bin/env bash
echo "  20.00  10.00"
EOF
chmod 0755 "$FAKE_LVS"

for src in desktop laptop; do
  printf 'FAKE_PULL_%s\n' "$src" > "${WORK_DIR}/ct/keys/${src}/id_pull"
  printf 'FAKE_REP_%s\n' "$src" > "${WORK_DIR}/ct/keys/${src}/id_report"
  : > "${WORK_DIR}/ct/keys/${src}/known_hosts"
  chmod 0600 "${WORK_DIR}/ct/keys/${src}/id_pull" "${WORK_DIR}/ct/keys/${src}/id_report"
  chmod 0644 "${WORK_DIR}/ct/keys/${src}/known_hosts"
done
chown -R "${USER_DESK}:${GROUP_DESK}" "${WORK_DIR}/ct/keys/desktop"
chown -R "${USER_LAP}:${GROUP_LAP}" "${WORK_DIR}/ct/keys/laptop"

cat > "$PCT_CONF" <<EOF
arch: amd64
cores: 1
memory: 512
unprivileged: 1
mp0: ${VAULT_MNT_DESK},mp=/mirror/desktop
mp1: ${VAULT_MNT_LAP},mp=/mirror/laptop
EOF
chmod 0644 "$PCT_CONF"

LOCAL_SSH="${WORK_DIR}/bin/local-ssh"
cat > "$LOCAL_SSH" <<EOF
#!/usr/bin/python3
import os, subprocess, sys

args = sys.argv[1:]
port = 22
login = None
identity = None
i = 0
while i < len(args):
    if args[i] == "-p" and i + 1 < len(args):
        port = int(args[i + 1])
        i += 2
    elif args[i] == "-l" and i + 1 < len(args):
        login = args[i + 1]
        i += 2
    elif args[i] == "-i" and i + 1 < len(args):
        identity = args[i + 1]
        i += 2
    elif args[i] == "-o" and i + 1 < len(args):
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
        "pull_key": "${WORK_DIR}/ct/keys/desktop/id_pull",
        "report_key": "${WORK_DIR}/ct/keys/desktop/id_report",
    },
    ("laptop.it", 2222): {
        "cfg": "${SRC_CONFIG_LAP}",
        "rep": "${SRC_REPORT_LAP}",
        "req": "${SRC_REQUEST_LAP}",
        "rr": "${WORK_DIR}/mnt-src/home/alice",
        "pull_key": "${WORK_DIR}/ct/keys/laptop/id_pull",
        "report_key": "${WORK_DIR}/ct/keys/laptop/id_report",
    },
}
h = hosts.get((host, port))
if not h:
    sys.stderr.write(f"ssh: unknown host {host}:{port}\n")
    sys.exit(255)

expected_key = h["report_key"] if user == "zfsbackup" else h["pull_key"]
if identity != expected_key:
    sys.stderr.write(f"Permission denied (publickey): wrong key {identity} != {expected_key}\n")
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

# Simulated `pct exec 120 -- runuser -u vs-<name> -- code-vault-sync ...` dropping privileges to distinct UIDs!
FAKE_PCT="${WORK_DIR}/bin/fake-pct"
cat > "$FAKE_PCT" <<EOF
#!/usr/bin/env bash
set -euo pipefail
# Expected: exec <ctid> -- runuser -u <ct_user> -- <sync_bin> <args...>
if [[ "\$#" -lt 9 || "\$1" != "exec" || "\$3" != "--" || "\$4" != "runuser" || "\$5" != "-u" || "\$7" != "--" ]]; then
  echo "fake-pct: invalid args: \$*" >&2
  exit 90
fi
ct_user="\$6"
shift 7
case "\$ct_user" in
  vs-desktop)
    exec setpriv --reuid="${UID_DESK}" --regid="${GID_DESK}" --init-groups -- \
      env HOME=/tmp SSH_BIN="${LOCAL_SSH}" CODE_VAULT_SYNC_CONFIG="${SYNC_CONFIG}" "\$@"
    ;;
  vs-laptop)
    exec setpriv --reuid="${UID_LAP}" --regid="${GID_LAP}" --init-groups -- \
      env HOME=/tmp SSH_BIN="${LOCAL_SSH}" CODE_VAULT_SYNC_CONFIG="${SYNC_CONFIG}" "\$@"
    ;;
  *)
    echo "fake-pct: unknown container user: \${ct_user}" >&2
    exit 91
    ;;
esac
EOF
chmod 0755 "$FAKE_PCT"

cat > "$SYNC_CONFIG" <<EOF
{
  "mirror_dir": "${VAULT_MNT_BASE}",
  "state_dir": "${CT_STATE_DIR}",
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
      "rrsync_root": "/data",
      "pull_key": "${WORK_DIR}/ct/keys/desktop/id_pull",
      "report_key": "${WORK_DIR}/ct/keys/desktop/id_report",
      "known_hosts": "${WORK_DIR}/ct/keys/desktop/known_hosts"
    },
    {
      "name": "laptop",
      "host": "laptop.it",
      "port": 2222,
      "rrsync_root": "/home/alice",
      "pull_key": "${WORK_DIR}/ct/keys/laptop/id_pull",
      "report_key": "${WORK_DIR}/ct/keys/laptop/id_report",
      "known_hosts": "${WORK_DIR}/ct/keys/laptop/known_hosts"
    }
  ]
}
EOF
chmod 0644 "$SYNC_CONFIG"

cat > "$SNAP_CONFIG" <<EOF
{
  "ctid": 120,
  "pct_config_path": "${PCT_CONF}",
  "container_sync_bin": "${SYS_DIR}/code-vault-sync",
  "sync_timeout_seconds": 120,
  "report_timeout_seconds": 30,
  "parent_dataset": "${VAULT_POOL}/sources",
  "thinpool": "pve/data",
  "thinpool_stop_percent": 90,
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
      "container_user": "vs-desktop",
      "host_uid": ${UID_DESK},
      "container_mp": "mp0",
      "quota_stop_percent": 95
    },
    "laptop": {
      "dataset": "${VAULT_POOL}/sources/laptop",
      "mountpoint": "${VAULT_MNT_LAP}",
      "container_user": "vs-laptop",
      "host_uid": ${UID_LAP},
      "container_mp": "mp1",
      "quota_stop_percent": 95
    }
  }
}
EOF
chmod 0644 "$SNAP_CONFIG"

# B11 FIX: Use `env` so caller-supplied KEY=VAL overrides are passed as environment variables (never executed as argv[0])!
run_snap_as_root() {
  local now_ts="$1"
  shift
  env PCT_BIN="$FAKE_PCT" LVS_BIN="$FAKE_LVS" CODE_VAULT_SNAP_CONFIG="$SNAP_CONFIG" \
    CODE_VAULT_SNAP_LOCK="$HOST_LOCK" CODE_VAULT_NOW="$now_ts" "$@" \
    "${SYS_DIR}/code-vault-snap"
}

# Start synthetic clock just ahead of current wall-clock time so real ZFS `creation` <= CODE_VAULT_NOW!
T_DAY0="$(( $(date +%s) + 30 ))"

# B11 verification: assert exact rc=1 (NOT 127!), exact rejection reason, host state unchanged, 0 snapshots created!
ADMIN_SNAP_ONE="${WORK_DIR}/zfs_admin_snapshot_one"
printf '1\n' > "$ADMIN_SNAP_ONE"
ADM_ERR_LOG="${WORK_DIR}/adm_err.log"
set +e
run_snap_as_root "$T_DAY0" ZFS_ADMIN_SNAPSHOT_PARAM_PATH="$ADMIN_SNAP_ONE" > /dev/null 2> "$ADM_ERR_LOG"
rc_adm=$?
set -e
[[ "$rc_adm" -eq 1 ]] || { echo "FAIL: B11 expected rc=1 when zfs_admin_snapshot=1, got rc=${rc_adm} (stderr: $(cat "$ADM_ERR_LOG"))" >&2; exit 1; }
grep -q "zfs_admin_snapshot" "$ADM_ERR_LOG" || { echo "FAIL: B11 stderr missing zfs_admin_snapshot reason: $(cat "$ADM_ERR_LOG")" >&2; exit 1; }
[[ ! -e "${HOST_STATE_DIR}/desktop.json" && ! -e "${HOST_STATE_DIR}/laptop.json" ]] || { echo "FAIL: B11 host state modified on rejection" >&2; exit 1; }
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq 0 ]]
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/laptop" | wc -l)" -eq 0 ]]
echo "PASS: B11 zfs_admin_snapshot=1 rejected cleanly (rc=1, reason verified, state & snapshots unchanged)"

echo "[7/11] Running host-driven 2-source sync+snap+report (distinct UIDs, dir_excludes, report isolation)"
run_snap_as_root "$T_DAY0"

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

DESK_SNAP1="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/desktop" | tail -n 1)"
LAP_SNAP1="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/laptop" | tail -n 1)"
zfs holds -H "$DESK_SNAP1" | grep -q $'\tvault\t'
zfs holds -H "$LAP_SNAP1" | grep -q $'\tvault\t'

python3 - "$SRC_REPORT_DESK" "$SRC_REPORT_LAP" <<'PY'
import json, sys
desk_txt = open(sys.argv[1]).read()
lap_txt = open(sys.argv[2]).read()
assert "laptop" not in desk_txt and "alice" not in desk_txt, desk_txt
assert "desktop" not in lap_txt and "/data/projects" not in lap_txt, lap_txt
d = json.loads(desk_txt)
l = json.loads(lap_txt)
assert d["source"] == "desktop" and d["status"] == "backed_up" and d["ok"] is True, d
assert l["source"] == "laptop" and l["status"] == "backed_up" and l["ok"] is True, l
PY
echo "PASS: host-driven 2-source sync+snap+report with strict privacy isolation"

echo "[8/11] Testing B6 synced_awaiting_snapshot (min_interval throttle) and follow-up backed_up on next tick"
printf 'it-desk-nonce-001\n' > "$SRC_REQUEST_DESK"
chmod 0644 "$SRC_REQUEST_DESK"
# 2 minutes later (< 10m min_interval_minutes): desktop syncs, snapshot deferred -> status=synced_awaiting_snapshot, ok=false!
run_snap_as_root "$(( T_DAY0 + 120 ))"
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq 1 ]]
python3 - "$SRC_REPORT_DESK" <<'PY'
import json, sys
d = json.loads(open(sys.argv[1]).read())
assert d["status"] == "synced_awaiting_snapshot" and d["ok"] is False, d
assert d["triggered_by_nonce"] == "it-desk-nonce-001", d
PY

# 11 minutes after T_DAY0: container skipped_not_due, host follows up awaiting_snapshot -> backed_up!
run_snap_as_root "$(( T_DAY0 + 660 ))"
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq 2 ]]
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/laptop" | wc -l)" -eq 1 ]]
DESK_SNAP2="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/desktop" | tail -n 1)"
python3 - "$SRC_REPORT_DESK" <<'PY'
import json, sys
d = json.loads(open(sys.argv[1]).read())
assert d["status"] == "backed_up" and d["ok"] is True and len(d["snapshots"]) == 2, d
PY
echo "PASS: B6 synced_awaiting_snapshot -> backed_up follow-up verified"

echo "[9/11] Testing B2 synced_partial (deleted=30 anomaly preserves snapshot, reports failed) + 7-day floor"
for i in $(seq -w 1 30); do
  rm -f "${DEMO}/mod_${i}.py"
  printf 'replacement=%s\n' "$i" > "${DEMO}/new_${i}.py"
done
chmod -R a+rX "${WORK_DIR}/mnt-src"

set +e
run_snap_as_root "$(( T_DAY0 + 3600 ))"
rc_anom=$?
set -e
[[ "$rc_anom" -ne 0 ]] || { echo "FAIL: anomaly run must exit non-zero" >&2; exit 1; }
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq 3 ]]
python3 - "$SRC_REPORT_DESK" "${DESK_SNAP2##*@}" <<'PY'
import json, sys
d = json.loads(open(sys.argv[1]).read())
assert d["source"] == "desktop" and d["status"] == "failed" and d["ok"] is False, d
assert len(d["anomalies"]) == 1 and d["anomalies"][0]["last_snapshot_before"] == sys.argv[2], d["anomalies"]
assert d["anomalies"][0]["recoverable_until"], d["anomalies"]
PY

# Recovery at +2h -> desktop has 4 Day 0 snaps, laptop has 3 Day 0 snaps (all within 7-day floor).
run_snap_as_root "$(( T_DAY0 + 7200 ))"
DESK_SNAP4="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/desktop" | tail -n 1)"
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq 4 ]]
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/laptop" | wc -l)" -eq 3 ]]
echo "PASS: B2 partial snapshot preserved & 7-day floor kept all Day 0 snapshots (desktop=4, laptop=3)"

echo "[10/11] Testing Day 8 & Day 35: desktop online & sparsified while laptop stays OFFLINE (zero deletions on laptop!)"
T_DAY8="$(( T_DAY0 + 8 * 86400 + 10800 ))"
run_snap_as_root "$T_DAY8" IT_OFFLINE_HOSTS="laptop.it"

DESK_SNAP5="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/desktop" | tail -n 1)"
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq 1 ]]
if zfs list -H -t snapshot -o name "$DESK_SNAP1" >/dev/null 2>&1; then
  echo "FAIL: earlier desktop Day 0 snapshot should be pruned at Day 8" >&2; exit 1
fi
if zfs list -H -t snapshot -o name "$DESK_SNAP4" >/dev/null 2>&1; then
  echo "FAIL: earlier desktop same-day snapshot should be pruned at Day 8 (replaced by newer same-day DESK_SNAP5)" >&2; exit 1
fi
# Offline laptop -> ZERO snapshots created, ZERO snapshots deleted!
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/laptop" | wc -l)" -eq 3 ]]

T_DAY35="$(( T_DAY0 + 35 * 86400 + 10800 ))"
run_snap_as_root "$T_DAY35" IT_OFFLINE_HOSTS="laptop.it"
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq 1 ]]
if zfs list -H -t snapshot -o name "$DESK_SNAP5" >/dev/null 2>&1; then
  echo "FAIL: expired desktop snapshot (>30d) should be pruned at Day 35" >&2; exit 1
fi
# Laptop STILL offline at Day 35 -> STILL all 3 Day 0 snapshots untouched!
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/laptop" | wc -l)" -eq 3 ]]
zfs list -H -t snapshot -o name "$LAP_SNAP1" >/dev/null
echo "PASS: desktop pruned on Day 8 & Day 35 while offline laptop kept all 3 snapshots untouched"

echo "[11/11] Testing laptop reconnect recovery and isolated report delivery"
run_snap_as_root "$(( T_DAY35 + 1800 ))"
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/laptop" | wc -l)" -eq 1 ]]
python3 - "$SRC_REPORT_LAP" <<'PY'
import json, sys
rep_txt = open(sys.argv[1]).read()
assert "desktop" not in rep_txt and "/data/projects" not in rep_txt, rep_txt
rep = json.loads(rep_txt)
assert rep["source"] == "laptop" and rep["status"] == "backed_up" and rep["ok"] is True, rep
assert rep["unreachable"] is None and isinstance(rep.get("host"), dict), rep
assert len(rep["snapshots"]) == 1, rep
PY
echo "PASS: laptop recovery cleared unreachable, pruned expired snaps after new snap, and delivered isolated vault.json"
