#!/usr/bin/env bash
# Real OpenZFS + real findmnt + real rsync + real rrsync + real /proc host-driven multi-source integration drill.
# Pool names strictly start with `snapui-it-` and backing files live under `/var/tmp/snapui-it/`.
# Simulates Round 10 host-driven sequential LXC architecture with TWO child datasets (desktop + laptop)
# and TWO distinct unused container-mapped numeric UIDs (in 100001..165535, NOT in /etc/passwd):
#   - `vault/sources` parent dataset with total quota; child datasets `vault/sources/{desktop,laptop}` mode 0700
#   - `code-vault-snap` (host root) drives `pct exec -- env -i ... runuser -u vs-<name>` -> `tests/sync_test_shim.py` -> real `code-vault-sync`
#   - covers R11-1 (host pct nested storage:vol mount rejection + REAL container nested ZFS dataset mount inside private `unshare -m`),
#     R10-1 (fail-closed /proc + cgroup v2 scoping: same-UID process in sibling cgroup NOT killed; pre-sync residual fails round),
#     R10-2 (`.code-vault-run` dataset proof positive + wrong-mirror negative with 0 snapshots; fixed env -i; shim without prod env override),
#     R10-3 (structured anomalies rendered by host; no free-text passthrough),
#     B1/R9-5 (`codevault:complete=1|0`, same-day complete preferred over partial at Day 8),
#     R9-1 (pre-sync min_interval throttle skips sync with ZERO pct calls),
#     B4 (0700 + distinct UIDs + real /etc/passwd & lxc.idmap check + source_name),
#     R9-8/R10-4 (the computer's zfs-vault-agent answers only `config`; anything else is refused),
#     B9 (seed-map unmounted child rejection + vault-preview complete=false),
#     B11 (`env` override + rc=1 + reason/state/snapshot count assertions),
#     every round's record checked where the PVE page reads it (<web dir>/status/<name>.json, schema 4),
#     the fixed retention (7 days keep every round, then one per day forever) on real snapshots and holds,
#     [15a/20] the hand delete command (list, refusals, preview, delete --yes),
#     v2 [16/20]–[18a/20]: history browsing through the real gate (ZFS snapshot automount under the mirror root)
#     followed by a synced round; unchecking; include-mode merge; zfs diff;
#     [18b/20] an install stopped before the host's code-vault-snap (BASELINE_REV code-vault-snap, v2 common,
#     v2 container) cannot back up; [19/20] rollback.sh --programs with a computer already upgraded fails its rounds
#     and deletes nothing, and installing again backs up; [19a/20] sync container auto-heal (stopped -> pct start,
#     boot lock race -> recheck running, start failure -> failed report with zero snapshots deleted); [20/20] real
#     ZFS remove/archive (with active snapshot automount), same-name rejoin from an empty dataset, and second
#     same-day archive (-2 suffix).
# The computer's own programs (zfs-autosnap, -admin, zfs-vault-agent) run from a separate copy (pc-sys), so the
# host and container program swaps of [18b]/[19] never touch the computer's side.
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
RESID_PID=""
OTHER_CG_PID=""
OTHER_CG_DIR=""

# Pick two distinct unused numeric UIDs inside standard PVE unprivileged mapping (100001..165535)
# that do NOT exist in /etc/passwd and have ZERO running processes on the host!
pick_unused_uid() {
  local start_uid="$1"
  local avoid_uid="${2:-0}"
  local cand="$start_uid"
  while [[ "$cand" -lt 165500 ]]; do
    if [[ "$cand" -ne "$avoid_uid" ]] \
      && ! awk -F: -v u="$cand" '$3 == u { found=1 } END { exit !found }' /etc/passwd \
      && ! ps -eo uid= | awk -v u="$cand" '$1 == u { found=1 } END { exit !found }'; then
      echo "$cand"
      return 0
    fi
    cand=$(( cand + 1 ))
  done
  echo "ERROR: failed to find unused UID in 100001..165500" >&2
  return 1
}

UID_DESK="$(pick_unused_uid 101901 0)"
GID_DESK="$UID_DESK"
UID_LAP="$(pick_unused_uid "$(( UID_DESK + 1 ))" "$UID_DESK")"
GID_LAP="$UID_LAP"

cleanup() {
  local rc=$?
  set +e
  if [[ -n "${RESID_PID:-}" ]]; then
    kill -9 "$RESID_PID" 2>/dev/null || true
  fi
  if [[ -n "${OTHER_CG_PID:-}" ]]; then
    kill -9 "$OTHER_CG_PID" 2>/dev/null || true
  fi
  if [[ -n "${OTHER_CG_DIR:-}" && "$OTHER_CG_DIR" == /sys/fs/cgroup/snapui-it-other-* && -d "$OTHER_CG_DIR" ]]; then
    for _ in $(seq 1 40); do
      rmdir "$OTHER_CG_DIR" 2>/dev/null && break
      sleep 0.05
    done
  fi
  for pool in "$VAULT_POOL" "$SRC_POOL"; do
    if [[ "$pool" == snapui-it-* ]] && zpool list -H -o name "$pool" >/dev/null 2>&1; then
      zpool destroy -f "$pool"
    fi
    if [[ "$pool" == snapui-it-* && -d "/${pool}" ]]; then
      rm -rf "/${pool}"
    fi
  done
  if [[ "$WORK_DIR" == /var/tmp/snapui-it/run-* && -d "$WORK_DIR" ]]; then
    rm -rf "$WORK_DIR"
  fi
  if [[ "$rc" -eq 0 ]]; then
    echo "=== ALL REAL-ZFS + REAL-RSYNC + REAL-/PROC+CGROUP (ROUND 10 HOST-DRIVEN) INTEGRATION CHECKS PASSED ==="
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
  "${WORK_DIR}/pc-sys" \
  "${WORK_DIR}/web/queue" \
  "${WORK_DIR}/mnt-src" \
  "${WORK_DIR}/mnt-vault/sources" \
  "${WORK_DIR}/etc-src/desktop" \
  "${WORK_DIR}/etc-src/laptop" \
  "${WORK_DIR}/etc-ct" \
  "${WORK_DIR}/etc-host" \
  "${WORK_DIR}/var/host-sources" \
  "${WORK_DIR}/ct/state/desktop" \
  "${WORK_DIR}/ct/state/laptop" \
  "${WORK_DIR}/ct/keys/desktop" \
  "${WORK_DIR}/ct/keys/laptop" \
  "${WORK_DIR}/bin"

chmod 0755 \
  "${WORK_DIR}" \
  "${WORK_DIR}/sys" \
  "${WORK_DIR}/pc-sys" \
  "${WORK_DIR}/web" \
  "${WORK_DIR}/web/queue" \
  "${WORK_DIR}/mnt-src" \
  "${WORK_DIR}/mnt-vault" \
  "${WORK_DIR}/mnt-vault/sources" \
  "${WORK_DIR}/etc-src" \
  "${WORK_DIR}/etc-src/desktop" \
  "${WORK_DIR}/etc-src/laptop" \
  "${WORK_DIR}/etc-ct" \
  "${WORK_DIR}/etc-host" \
  "${WORK_DIR}/var" \
  "${WORK_DIR}/ct" \
  "${WORK_DIR}/ct/state" \
  "${WORK_DIR}/ct/keys" \
  "${WORK_DIR}/bin"
chmod 0700 "${WORK_DIR}/var/host-sources"

chown "${UID_DESK}:${GID_DESK}" "${WORK_DIR}/ct/state/desktop" "${WORK_DIR}/ct/keys/desktop"
chown "${UID_LAP}:${GID_LAP}" "${WORK_DIR}/ct/state/laptop" "${WORK_DIR}/ct/keys/laptop"
chmod 0700 "${WORK_DIR}/ct/state/desktop" "${WORK_DIR}/ct/state/laptop" \
           "${WORK_DIR}/ct/keys/desktop" "${WORK_DIR}/ct/keys/laptop"

cp -a "${ORIG_SYS_DIR}/." "${WORK_DIR}/sys/"
cp "${SCRIPT_DIR}/sync_test_shim.py" "${WORK_DIR}/bin/sync_test_shim.py"
chmod 0755 "${WORK_DIR}/sys/zfs-autosnap" \
           "${WORK_DIR}/sys/zfs-autosnap-admin" \
           "${WORK_DIR}/sys/zfs-vault-agent" \
           "${WORK_DIR}/sys/code-vault-sync" \
           "${WORK_DIR}/sys/code-vault-snap" \
           "${WORK_DIR}/bin/sync_test_shim.py"
chmod 0644 "${WORK_DIR}/sys/code_vault_common.py"
SYS_DIR="${WORK_DIR}/sys"
SYNC_SHIM="${WORK_DIR}/bin/sync_test_shim.py"
# The computer's own programs: deploy/pc puts zfs-autosnap, -admin, zfs-vault-agent and the common next to each other.
cp -a "${SYS_DIR}/." "${WORK_DIR}/pc-sys/"
PC_SYS_DIR="${WORK_DIR}/pc-sys"
# Where the PVE page reads each round's record (status/<name>.json) and leaves its requests; every round writes here.
WEB_DIR="${WORK_DIR}/web"
export CODE_VAULT_WEB_DIR="$WEB_DIR"
STATUS_DESK="${WEB_DIR}/status/desktop.json"
STATUS_LAP="${WEB_DIR}/status/laptop.json"

SELF_CGROUP="$(awk -F: '$1=="0"{print $3; exit}' /proc/self/cgroup)"
if [[ -z "$SELF_CGROUP" || "$SELF_CGROUP" != /* || "$SELF_CGROUP" == "/" ]]; then
  echo "ERROR: could not determine non-root cgroup v2 path for test process (got '${SELF_CGROUP}')" >&2
  exit 1
fi

truncate -s 160M "${WORK_DIR}/src.img" "${WORK_DIR}/vault.img"

echo "[1/20] Creating temporary file-backed ZFS pools with vault/sources + 2 distinct-UID 0700 child datasets (${UID_DESK}, ${UID_LAP})"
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
         "${WORK_DIR}/mnt-src/data/backup" \
         "${WORK_DIR}/mnt-src/data/extra" \
         "${WORK_DIR}/mnt-src/home/spp" \
         "${WORK_DIR}/mnt-src/home/alice/code/node_modules/pkg" \
         "${WORK_DIR}/mnt-src/alt/sub"

# Seed source 1 (`desktop`, rrsync_root=/data, dirs=[/data/projects, /data/backup])
PROJ_ROOT="${WORK_DIR}/mnt-src/data/projects"
BACKUP_ROOT="${WORK_DIR}/mnt-src/data/backup"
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
printf 'backup_doc=1\n' > "${BACKUP_ROOT}/doc.txt"
printf 'extra=1\n' > "${WORK_DIR}/mnt-src/data/extra/readme.txt"

# Seed source 2 (`laptop`, rrsync_root=/home/alice)
LAP_CODE="${WORK_DIR}/mnt-src/home/alice/code"
printf 'print("hello laptop")\n' > "${LAP_CODE}/laptop_app.py"
printf 'LAP_SECRET=1\n' > "${LAP_CODE}/.env"
printf 'exclude me\n' > "${LAP_CODE}/node_modules/pkg/index.js"
chmod -R a+rX "${WORK_DIR}/mnt-src"

# Vault pool with parent dataset `sources` (total quota) and 2 per-source 0700 child datasets!
zpool create -f -o ashift=12 -O compression=lz4 -O mountpoint=none "$VAULT_POOL" "${WORK_DIR}/vault.img"
VAULT_MNT_BASE="${WORK_DIR}/mnt-vault/sources"
VAULT_MNT_DESK="${VAULT_MNT_BASE}/desktop"
VAULT_MNT_LAP="${VAULT_MNT_BASE}/laptop"
zfs create -o mountpoint=none -o quota=130M "${VAULT_POOL}/sources"
zfs create -o mountpoint="${VAULT_MNT_DESK}" -o quota=90M -o snapdir=hidden "${VAULT_POOL}/sources/desktop"
zfs create -o mountpoint="${VAULT_MNT_LAP}" -o quota=60M -o snapdir=hidden "${VAULT_POOL}/sources/laptop"
chown "${UID_DESK}:${GID_DESK}" "${VAULT_MNT_DESK}"
chown "${UID_LAP}:${GID_LAP}" "${VAULT_MNT_LAP}"
chmod 0700 "${VAULT_MNT_DESK}" "${VAULT_MNT_LAP}"

# B4 real OS permission isolation verification: UID_DESK cannot write into UID_LAP's 0700 mirror!
if setpriv --reuid="$UID_DESK" --regid="$GID_DESK" --clear-groups -- \
  touch "${VAULT_MNT_LAP}/cross_write_probe" 2>/dev/null; then
  echo "FAIL: B4 isolation broken — uid ${UID_DESK} wrote into uid ${UID_LAP} mirror" >&2
  exit 1
fi
echo "PASS: B4 0700 cross-UID mirror isolation (${UID_DESK} cannot write ${UID_LAP})"

SRC_CONFIG_DESK="${WORK_DIR}/etc-src/desktop/config.json"
SRC_CONFIG_LAP="${WORK_DIR}/etc-src/laptop/config.json"
SRC_STATUS="${WORK_DIR}/var/status.json"

CT_STATE_DIR="${WORK_DIR}/ct/state"
SYNC_CONFIG="${WORK_DIR}/etc-ct/sync.json"
SNAP_CONFIG="${WORK_DIR}/etc-host/snap.json"
PCT_CONF="${WORK_DIR}/etc-host/120.conf"
PCT_CALL_LOG="${WORK_DIR}/pct_calls.log"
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
    "dirs": ["/data/projects", "/data/backup"],
    "exclude": [".pp/tmp/", "node_modules/", ".venv*/"],
    "dir_excludes": {},
    "keep_env": true,
    "respect_gitignore": true,
    "every_minutes": 20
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
    "every_minutes": 20
  }
}
EOF
chmod 0644 "$SRC_CONFIG_DESK" "$SRC_CONFIG_LAP"

echo "[2/20] Testing zfs-autosnap-admin (seed-map, B9 unmounted child rejection, strict paths, dir_excludes, vault-set without keep_*)"
zfs create -o mountpoint=/data/unmchild "${SRC_POOL}/data/unmchild"
zfs unmount "${SRC_POOL}/data/unmchild"
set +e
seed_unm_out="$(PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" "${PC_SYS_DIR}/zfs-autosnap-admin" seed-map 2>&1)"
rc_seed_unm=$?
set -e
[[ "$rc_seed_unm" -ne 0 ]] || { echo "FAIL: B9 seed-map should reject unmounted child dataset" >&2; exit 1; }
printf '%s' "$seed_unm_out" | grep -q "unmchild" || { echo "FAIL: B9 seed-map output did not name unmchild: $seed_unm_out" >&2; exit 1; }
zfs destroy "${SRC_POOL}/data/unmchild"

PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${PC_SYS_DIR}/zfs-autosnap-admin" seed-map >/dev/null
[[ -f "${SRC_CONFIG_DESK}.bak" ]] || { echo "FAIL: config.json.bak missing after seed-map" >&2; exit 1; }

if PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${PC_SYS_DIR}/zfs-autosnap-admin" seed-map >/dev/null 2>&1; then
  echo "FAIL: seed-map should require --force when dir_datasets already exists" >&2; exit 1
fi
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${PC_SYS_DIR}/zfs-autosnap-admin" seed-map --force >/dev/null

PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${PC_SYS_DIR}/zfs-autosnap-admin" add-dir "${WORK_DIR}/mnt-src/home/spp" >/dev/null
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${PC_SYS_DIR}/zfs-autosnap-admin" set-keep hourly 2 >/dev/null
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${PC_SYS_DIR}/zfs-autosnap-admin" vault-add-exclude ".tox/" >/dev/null
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${PC_SYS_DIR}/zfs-autosnap-admin" vault-set-dir-excludes /data/projects "/data/" "scratch/" >/dev/null
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${PC_SYS_DIR}/zfs-autosnap-admin" vault-set every_minutes 20 >/dev/null
# The retention is fixed on the PVE host: the computer has no keep_* setting left to set.
set +e
keep_set_out="$(PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${PC_SYS_DIR}/zfs-autosnap-admin" vault-set keep_all_days 7 2>&1)"
rc_keep_set=$?
set -e
[[ "$rc_keep_set" -ne 0 ]] && printf '%s' "$keep_set_out" | grep -q "unknown vault setting key" \
  || { echo "FAIL: vault-set must refuse the retired keep_all_days (rc=${rc_keep_set}): ${keep_set_out}" >&2; exit 1; }
python3 - "$SRC_CONFIG_DESK" <<'PY2'
import json, sys
vault = json.load(open(sys.argv[1]))["vault"]
assert not [k for k in vault if k.startswith("keep_all") or k.startswith("keep_daily")], vault
assert vault["every_minutes"] == 20, vault
PY2
echo "PASS: zfs-autosnap-admin privileged config operations & B9 seed-map; vault-set refuses the retired keep_* settings"

echo "[3/20] Testing unprivileged vault-check-dir & vault-preview (incl. B9 complete=false on rc=23)"
if [[ -d /data ]]; then
  PREVIEW_NS_SH="${WORK_DIR}/bin/run_preview_ns.sh"
  cat > "$PREVIEW_NS_SH" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
data_src="$1"; uid="$2"; gid="$3"; admin="$4"; cfg="$5"
mount --bind "$data_src" /data

set +e
chk_ov="$(setpriv --reuid="$uid" --regid="$gid" --clear-groups -- \
  env HOME=/tmp ZFS_AUTOSNAP_CONFIG="$cfg" "$admin" vault-check-dir /data/projects)"
rc_ov=$?
set -e
[[ "$rc_ov" -ne 0 ]] || { echo "FAIL: vault-check-dir should reject overlap" >&2; exit 1; }
python3 - "$chk_ov" <<'PY'
import json, sys
d = json.loads(sys.argv[1])
assert d["ok"] is False and d["overlaps"] == ["/data/projects"], d
PY

chk_ok="$(setpriv --reuid="$uid" --regid="$gid" --clear-groups -- \
  env HOME=/tmp ZFS_AUTOSNAP_CONFIG="$cfg" "$admin" vault-check-dir /data/extra)"
python3 - "$chk_ok" <<'PY'
import json, sys
d = json.loads(sys.argv[1])
assert d["ok"] is True and d["overlaps"] == [], d
PY

prev_root="$(setpriv --reuid="$uid" --regid="$gid" --clear-groups -- \
  env HOME=/tmp ZFS_AUTOSNAP_CONFIG="$cfg" "$admin" vault-preview /data/projects --depth 2 --timeout 8)"
python3 - "$prev_root" <<'PY'
import json, sys
d = json.loads(sys.argv[1])
assert d["ok"] is True and d["complete"] is True and d["incomplete_reason"] is None, d
assert d["parent"] == "/data/projects", d
assert d["included_bytes"] > 0 and isinstance(d["total_bytes"], int) and d["included_bytes"] < d["total_bytes"], d
PY

mkdir -p /data/projects/demo/unreadable_dir
printf 'secret\n' > /data/projects/demo/unreadable_dir/f.txt
chmod 000 /data/projects/demo/unreadable_dir
prev_rc23="$(setpriv --reuid="$uid" --regid="$gid" --clear-groups -- \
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
    "${WORK_DIR}/mnt-src/data" "$UID_DESK" "$GID_DESK" "${PC_SYS_DIR}/zfs-autosnap-admin" "$SRC_CONFIG_DESK"
  echo "PASS: unprivileged vault-check-dir & vault-preview (including B9 complete=false)"
else
  echo "WARN: /data mountpoint not present on host; skipping unshare -m vault-preview check"
fi

echo "[4/20] Testing zfs-autosnap (migration, P1-5 unmount guard, P1-6 clock rollback) and replace-dir"
zfs snapshot "${SRC_POOL}/data@auto-hourly-20261201-0000"
sleep 1
ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" ZFS_AUTOSNAP_STATUS="$SRC_STATUS" \
  "${PC_SYS_DIR}/zfs-autosnap" hourly

zfs holds -H "${SRC_POOL}/data@auto-hourly-20261201-0000" | grep -q $'\tautosnap\t' \
  || { echo "FAIL: migration did not hold pre-existing snapshot" >&2; exit 1; }

BEFORE_CNT="$(zfs list -H -t snapshot -o name -d 1 "${SRC_POOL}/data" | wc -l)"
set +e
ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" ZFS_AUTOSNAP_STATUS="$SRC_STATUS" \
  ZFS_AUTOSNAP_NOW="$(( $(date +%s) - 86400 ))" \
  "${PC_SYS_DIR}/zfs-autosnap" hourly >/dev/null 2>&1
rc_rb=$?
set -e
[[ "$rc_rb" -ne 0 ]] || { echo "FAIL: clock rollback should exit non-zero" >&2; exit 1; }
AFTER_CNT="$(zfs list -H -t snapshot -o name -d 1 "${SRC_POOL}/data" | wc -l)"
[[ "$AFTER_CNT" -ge "$BEFORE_CNT" ]] || { echo "FAIL: clock rollback deleted snapshots" >&2; exit 1; }

zfs unmount "${SRC_POOL}/home"
HOME_BEFORE="$(zfs list -H -t snapshot -o name -d 1 "${SRC_POOL}/home" | wc -l)"
set +e
ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" ZFS_AUTOSNAP_STATUS="$SRC_STATUS" \
  "${PC_SYS_DIR}/zfs-autosnap" hourly >/dev/null 2>&1
rc_unm=$?
set -e
[[ "$rc_unm" -ne 0 ]] || { echo "FAIL: unmounted subdataset should exit non-zero" >&2; exit 1; }
HOME_AFTER="$(zfs list -H -t snapshot -o name -d 1 "${SRC_POOL}/home" | wc -l)"
[[ "$HOME_AFTER" -eq "$HOME_BEFORE" ]] || { echo "FAIL: unmounted dataset had snapshots deleted" >&2; exit 1; }
zfs mount "${SRC_POOL}/home"

PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${PC_SYS_DIR}/zfs-autosnap-admin" replace-dir "${WORK_DIR}/mnt-src/home/spp" "${WORK_DIR}/mnt-src/alt/sub" >/dev/null
echo "PASS: zfs-autosnap and replace-dir"

echo "[5/20] Testing zfs-vault-agent: config (B4 source_name, no keep_* left) is all it answers; report, id refused, nothing written"
SSH_ORIGINAL_COMMAND="config" ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" \
  "${PC_SYS_DIR}/zfs-vault-agent" | python3 -c '
import json, sys
d = json.load(sys.stdin)
assert d["source_name"] == "desktop" and d["root"] == "/data", d
assert not [k for k in d if k.startswith("keep_all") or k.startswith("keep_daily")], d'
# The computer no longer takes round records or "back up now" requests: the record stays on the PVE host.
AGENT_TRAP="${WORK_DIR}/agent-trap"
mkdir -p "$AGENT_TRAP"
set +e
printf '{"schema_version":4,"source":"desktop"}\n' | \
  SSH_ORIGINAL_COMMAND="report" ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" LOGGER_BIN=/bin/true \
  ZFS_VAULT_REPORT="${AGENT_TRAP}/vault.json" ZFS_VAULT_REQUEST_FILE="${AGENT_TRAP}/request" \
  "${PC_SYS_DIR}/zfs-vault-agent" >/dev/null 2>&1
rc_report=$?
SSH_ORIGINAL_COMMAND="id" ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG_DESK" LOGGER_BIN=/bin/true \
  "${PC_SYS_DIR}/zfs-vault-agent" >/dev/null 2>&1
rc_cmd=$?
set -e
[[ "$rc_report" -eq 2 ]] || { echo "FAIL: the agent must refuse report like any other command (rc=${rc_report})" >&2; exit 1; }
[[ "$rc_cmd" -eq 2 ]] || { echo "FAIL: agent must exit 2 for disallowed command" >&2; exit 1; }
[[ -z "$(ls -A "$AGENT_TRAP")" ]] || { echo "FAIL: the agent wrote on the computer: $(ls -A "$AGENT_TRAP")" >&2; exit 1; }
echo "PASS: zfs-vault-agent"

echo "[6/20] Setting up host-driven pct wrapper (env -i + shim), real cgroup v2 (${SELF_CGROUP}), and testing B11 zfs_admin_snapshot guard"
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
chown -R "${UID_DESK}:${GID_DESK}" "${WORK_DIR}/ct/keys/desktop"
chown -R "${UID_LAP}:${GID_LAP}" "${WORK_DIR}/ct/keys/laptop"

cat > "$PCT_CONF" <<EOF
arch: amd64
cores: 1
memory: 512
unprivileged: 1
lxc.idmap: u 0 100000 65536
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
        "rr": "${WORK_DIR}/mnt-src/data",
        "pull_key": "${WORK_DIR}/ct/keys/desktop/id_pull",
        "report_key": "${WORK_DIR}/ct/keys/desktop/id_report",
    },
    ("laptop.it", 2222): {
        "cfg": "${SRC_CONFIG_LAP}",
        "rr": "${WORK_DIR}/mnt-src/home/alice",
        "pull_key": "${WORK_DIR}/ct/keys/laptop/id_pull",
        "report_key": "${WORK_DIR}/ct/keys/laptop/id_report",
    },
    ("192.0.2.22", 2222): {
        "cfg": "${SRC_CONFIG_LAP}",
        "rr": "${WORK_DIR}/mnt-src/home/alice",
        "pull_key": "/var/lib/code-vault-sync/laptop/.ssh/pull_key",
        "report_key": "/var/lib/code-vault-sync/laptop/.ssh/report_key",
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
    sys.exit(subprocess.run(["${PC_SYS_DIR}/zfs-vault-agent"], env=env, check=False).returncode)

sys.exit(subprocess.run(["/usr/bin/rrsync", "-ro", h["rr"]], env=env, check=False).returncode)
EOF
chmod 0755 "$LOCAL_SSH"

NESTED_SYNC_NS="${WORK_DIR}/bin/run_nested_sync_ns.sh"
cat > "$NESTED_SYNC_NS" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
nested_src="$1"; nested_dst="$2"; run_uid="$3"; run_gid="$4"
local_ssh="$5"; sync_cfg="$6"; sync_bin="$7"; mirror_base="$8"; sync_shim="$9"
shift 9
mount --bind "$nested_src" "$nested_dst"
exec setpriv --reuid="$run_uid" --regid="$run_gid" --clear-groups -- \
  env HOME=/tmp SSH_BIN="$local_ssh" CODE_VAULT_SYNC_CONFIG="$sync_cfg" \
  TEST_CODE_VAULT_SYNC_PATH="$sync_bin" TEST_MIRROR_BASE_DIR="$mirror_base" \
  "$sync_shim" "$@"
EOF
chmod 0755 "$NESTED_SYNC_NS"

FAKE_PCT="${WORK_DIR}/bin/fake-pct"
cat > "$FAKE_PCT" <<EOF
#!/usr/bin/env bash
set -euo pipefail
if [[ "\$#" -eq 2 && ( "\$1" == "status" || "\$1" == "start" ) ]]; then
  ct_state_file="\${IT_PCT_STATE_FILE:-}"
  ct_log_file="\${IT_PCT_CT_LOG:-}"
  [[ -z "\$ct_log_file" ]] || printf '%s %s\n' "\$1" "\$2" >> "\$ct_log_file"
  if [[ -z "\$ct_state_file" || ! -f "\$ct_state_file" ]]; then
    [[ "\$1" != "status" ]] || echo "status: running"
    exit 0
  fi
  st="\$(cat "\$ct_state_file")"
  if [[ "\$1" == "status" ]]; then
    echo "status: \$st"
    exit 0
  fi
  if [[ "\${IT_PCT_START_RACE:-0}" == "1" ]]; then
    echo "running" > "\$ct_state_file"
    echo "can't lock file '/run/lock/lxc/pve-config-\$2.lock' - got timeout" >&2
    exit 255
  fi
  if [[ "\${IT_PCT_START_FAIL:-0}" == "1" ]]; then
    echo "startup for container '\$2' failed" >&2
    exit 1
  fi
  echo "running" > "\$ct_state_file"
  exit 0
fi
if [[ "\$#" -lt 15 || "\$1" != "exec" || "\$3" != "--" || "\$4" != "env" || "\$5" != "-i" \
  || "\$6" != "PATH=/usr/sbin:/usr/bin:/sbin:/bin" || "\$7" != "LANG=C.UTF-8" \
  || "\$8" != "runuser" || "\$9" != "-u" || "\${11}" != "--" ]]; then
  echo "fake-pct: invalid fixed-env args: \$*" >&2
  exit 90
fi
ct_user="\${10}"
shift 11
sync_bin="\$1"
subcmd="\$2"
shift 2
printf '%s %s\n' "\$ct_user" "\$subcmd" >> "${PCT_CALL_LOG}"
case "\$ct_user" in
  vs-desktop)
    run_uid="${UID_DESK}"
    run_gid="${GID_DESK}"
    ;;
  vs-laptop)
    run_uid="\${IT_LAP_UID_OVERRIDE:-${UID_LAP}}"
    run_gid="\${IT_LAP_UID_OVERRIDE:-${GID_LAP}}"
    ;;
  *)
    echo "fake-pct: unknown container user: \${ct_user}" >&2
    exit 91
    ;;
esac
if [[ "\$subcmd" == "sync" ]]; then
  mirror_base="\${IT_MIRROR_BASE_OVERRIDE:-${VAULT_MNT_BASE}}"
  if [[ "\$ct_user" == "vs-desktop" && -n "\${IT_NESTED_MOUNT_SRC:-}" && -n "\${IT_NESTED_MOUNT_DST:-}" ]]; then
    exec unshare -m --propagation private "${NESTED_SYNC_NS}" \
      "\${IT_NESTED_MOUNT_SRC}" "\${IT_NESTED_MOUNT_DST}" "\$run_uid" "\$run_gid" \
      "${LOCAL_SSH}" "${SYNC_CONFIG}" "\$sync_bin" "\$mirror_base" "${SYNC_SHIM}" \
      "\$subcmd" "\$@"
  fi
  exec setpriv --reuid="\$run_uid" --regid="\$run_gid" --clear-groups -- \
    env HOME=/tmp SSH_BIN="${LOCAL_SSH}" CODE_VAULT_SYNC_CONFIG="${SYNC_CONFIG}" \
    TEST_CODE_VAULT_SYNC_PATH="\$sync_bin" TEST_MIRROR_BASE_DIR="\$mirror_base" \
    "${SYNC_SHIM}" "\$subcmd" "\$@"
fi
# code-vault-snap only ever runs code-vault-sync sync; anything else (the retired report) goes nowhere.
echo "fake-pct: only code-vault-sync sync runs in the container, not: \$subcmd" >&2
exit 92
EOF
chmod 0755 "$FAKE_PCT"

# Note: sync.json does NOT contain mirror_dir (Ruling #6)!
cat > "$SYNC_CONFIG" <<EOF
{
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
  "container_cgroup_prefix": "${SELF_CGROUP}",
  "container_sync_bin": "${SYS_DIR}/code-vault-sync",
  "sync_timeout_seconds": 120,
  "parent_dataset": "${VAULT_POOL}/sources",
  "thinpool": "pve/data",
  "thinpool_stop_percent": 90,
  "host_state_dir": "${HOST_STATE_DIR}",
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

FAKE_BOOT_ID="${WORK_DIR}/fake_boot_id"
printf '11111111-2222-3333-4444-555555555555\n' > "$FAKE_BOOT_ID"

T_DAY0="$(( $(date +%s) + 30 ))"
BOOT_DAY0=100000
T_BOOT_EPOCH="$(( T_DAY0 - BOOT_DAY0 ))"

# B11: Uses `env` so caller-supplied KEY=VAL overrides are passed cleanly; real /etc/passwd and real /proc are used!
run_snap_as_root() {
  local now_ts="$1"
  shift
  env PCT_BIN="$FAKE_PCT" LVS_BIN="$FAKE_LVS" \
    CODE_VAULT_BOOT_ID_PATH="$FAKE_BOOT_ID" \
    CODE_VAULT_SNAP_CONFIG="$SNAP_CONFIG" \
    CODE_VAULT_SNAP_LOCK="$HOST_LOCK" CODE_VAULT_NOW="$now_ts" \
    CODE_VAULT_BOOTTIME="$(( now_ts - T_BOOT_EPOCH ))" "$@" \
    "${SYS_DIR}/code-vault-snap"
}

run_snap_subcmd() {
  local now_ts="$1"
  local boottime_val="$2"
  shift 2
  env PCT_BIN="$FAKE_PCT" LVS_BIN="$FAKE_LVS" \
    CODE_VAULT_BOOT_ID_PATH="$FAKE_BOOT_ID" \
    CODE_VAULT_SNAP_CONFIG="$SNAP_CONFIG" \
    CODE_VAULT_SNAP_LOCK="$HOST_LOCK" CODE_VAULT_NOW="$now_ts" \
    CODE_VAULT_BOOTTIME="$boottime_val" \
    "${SYS_DIR}/code-vault-snap" "$@"
}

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

echo "[7/20] Testing R11-1 nested mount rejection: host pct storage:vol check + REAL nested ZFS dataset in private unshare -m"
# 7a) Host-side pct config with `storage:vol,mp=/mirror/desktop/data` -> rejected BEFORE pct, 0 snapshots!
NESTED_PCT_CONF="${WORK_DIR}/etc-host/120-nested.conf"
NESTED_SNAP_CFG="${WORK_DIR}/etc-host/snap-nested.json"
cp "$PCT_CONF" "$NESTED_PCT_CONF"
printf 'mp2: local-lvm:vm-120-disk-1,mp=/mirror/desktop/data\n' >> "$NESTED_PCT_CONF"
python3 - "$SNAP_CONFIG" "$NESTED_SNAP_CFG" "$NESTED_PCT_CONF" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
cfg["pct_config_path"] = sys.argv[3]
json.dump(cfg, open(sys.argv[2], "w"), indent=2)
PY
NESTED_HOST_ERR="${WORK_DIR}/nested_host_err.log"
set +e
env PCT_BIN="$FAKE_PCT" LVS_BIN="$FAKE_LVS" CODE_VAULT_SNAP_CONFIG="$NESTED_SNAP_CFG" \
  CODE_VAULT_SNAP_LOCK="$HOST_LOCK" CODE_VAULT_NOW="$(( T_DAY0 - 7200 ))" IT_OFFLINE_HOSTS="laptop.it" \
  "${SYS_DIR}/code-vault-snap" >/dev/null 2>"$NESTED_HOST_ERR"
rc_nh=$?
set -e
[[ "$rc_nh" -ne 0 ]] || { echo "FAIL: R11-1 host pct nested storage:vol mount must exit non-zero" >&2; exit 1; }
grep -qi "nested" "$NESTED_HOST_ERR" || { echo "FAIL: R11-1 stderr missing nested reason: $(cat "$NESTED_HOST_ERR")" >&2; exit 1; }
if [[ -f "$PCT_CALL_LOG" ]] && grep -q '^vs-desktop ' "$PCT_CALL_LOG"; then
  echo "FAIL: R11-1 host nested mount should reject desktop before pct (calls: $(cat "$PCT_CALL_LOG"))" >&2
  exit 1
fi
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq 0 ]]

# 7b) Container-side REAL nested ZFS dataset inside private `unshare -m` mount namespace!
NESTED_DECOY_MNT="${WORK_DIR}/mnt-nested-decoy"
zfs create -o mountpoint="${NESTED_DECOY_MNT}" -o quota=20M "${VAULT_POOL}/nested-decoy"
chown "${UID_DESK}:${GID_DESK}" "${NESTED_DECOY_MNT}"
chmod 0700 "${NESTED_DECOY_MNT}"
mkdir -p "${VAULT_MNT_DESK}/data/projects"
chown -R "${UID_DESK}:${GID_DESK}" "${VAULT_MNT_DESK}/data"

T_NESTED="$(( T_DAY0 - 7200 ))"
NESTED_CT_ERR="${WORK_DIR}/nested_ct_err.log"
set +e
run_snap_as_root "$T_NESTED" \
  IT_OFFLINE_HOSTS="laptop.it" \
  IT_NESTED_MOUNT_SRC="${NESTED_DECOY_MNT}" \
  IT_NESTED_MOUNT_DST="${VAULT_MNT_DESK}/data/projects" \
  >/dev/null 2>"$NESTED_CT_ERR"
rc_nc=$?
set -e
[[ "$rc_nc" -ne 0 ]] || { echo "FAIL: R11-1 container nested ZFS dataset mount must exit non-zero" >&2; exit 1; }
[[ -z "$(ls -A "${NESTED_DECOY_MNT}")" ]] || { echo "FAIL: R11-1 rsync wrote into nested decoy dataset!" >&2; exit 1; }
[[ ! -e "${VAULT_MNT_DESK}/.code-vault-run" ]] || { echo "FAIL: R11-1 .code-vault-run must not exist on nested mount rejection" >&2; exit 1; }
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq 0 ]]
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/laptop" | wc -l)" -eq 0 ]]
python3 - "$STATUS_DESK" <<'PY'
import json, sys
rep = json.load(open(sys.argv[1]))["report"]
assert rep["status"] == "failed" and rep["ok"] is False, rep
PY
rm -rf "${VAULT_MNT_DESK}/data"
zfs destroy -f "${VAULT_POOL}/nested-decoy"
echo "PASS: R11-1 host pct storage:vol AND real container nested ZFS dataset (unshare -m) both rejected with ZERO rsync writes and ZERO snapshots"

echo "[8/20] Testing R10-2 negative case: sync shim writing to wrong directory -> missing .code-vault-run -> failed, ZERO snapshots"
WRONG_MIRROR="${WORK_DIR}/wrong-mirror"
mkdir -p "${WRONG_MIRROR}/desktop" "${WRONG_MIRROR}/laptop"
chown "${UID_DESK}:${GID_DESK}" "${WRONG_MIRROR}/desktop"
chown "${UID_LAP}:${GID_LAP}" "${WRONG_MIRROR}/laptop"
chmod 0700 "${WRONG_MIRROR}/desktop" "${WRONG_MIRROR}/laptop"
T_WRONG="$(( T_DAY0 - 3600 ))"
set +e
run_snap_as_root "$T_WRONG" IT_MIRROR_BASE_OVERRIDE="$WRONG_MIRROR" >/dev/null 2>&1
rc_wrong=$?
set -e
[[ "$rc_wrong" -ne 0 ]] || { echo "FAIL: R10-2 wrong-mirror sync must exit non-zero" >&2; exit 1; }
[[ -f "${WRONG_MIRROR}/desktop/.code-vault-run" ]] || { echo "FAIL: expected decoy .code-vault-run in wrong mirror" >&2; exit 1; }
[[ ! -e "${VAULT_MNT_DESK}/.code-vault-run" && ! -e "${VAULT_MNT_LAP}/.code-vault-run" ]] \
  || { echo "FAIL: real dataset should not have .code-vault-run after wrong-mirror run" >&2; exit 1; }
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq 0 ]]
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/laptop" | wc -l)" -eq 0 ]]
python3 - "$STATUS_DESK" "$STATUS_LAP" <<'PY'
import json, sys
for p in sys.argv[1:]:
    rep = json.load(open(p))["report"]
    assert rep["status"] == "failed" and rep["ok"] is False, rep
    assert any("同步结果未写入备份数据集" in e for e in rep["errors"]), rep
PY
echo "PASS: R10-2 wrong-mirror sync cleanly rejected with status=failed and ZERO snapshots"

echo "[9/20] Running host-driven 2-source sync+snap (.code-vault-run verified, codevault:complete=1, codevault:age_clock set, schema-4 record on the PVE page, privacy isolation)"
run_snap_as_root "$T_DAY0"

DST_DESK_PROJ="${VAULT_MNT_DESK}/data/projects"
DST_DESK_DEMO="${DST_DESK_PROJ}/demo"
DST_LAP_CODE="${VAULT_MNT_LAP}/home/alice/code"

[[ -f "${VAULT_MNT_DESK}/.code-vault-run" && ! -L "${VAULT_MNT_DESK}/.code-vault-run" ]]
[[ -f "${VAULT_MNT_LAP}/.code-vault-run" && ! -L "${VAULT_MNT_LAP}/.code-vault-run" ]]
[[ -f "${DST_DESK_DEMO}/app.py" ]]
[[ -f "${DST_DESK_DEMO}/.env" ]]
[[ -f "${DST_DESK_DEMO}/data/fixture.json" ]]
[[ -f "${VAULT_MNT_DESK}/data/backup/doc.txt" ]]
[[ ! -e "${DST_DESK_DEMO}/debug.log" ]]
[[ ! -e "${DST_DESK_DEMO}/node_modules" ]]
[[ ! -e "${DST_DESK_PROJ}/data" ]]
[[ ! -e "${DST_DESK_PROJ}/scratch" ]]
[[ -f "${DST_LAP_CODE}/laptop_app.py" ]]
[[ -f "${DST_LAP_CODE}/.env" ]]
[[ ! -e "${DST_LAP_CODE}/node_modules" ]]

DESK_SNAP1="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/desktop" | tail -n 1)"
LAP_SNAP1="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/laptop" | tail -n 1)"
DESK_RUN1="$(cat "${VAULT_MNT_DESK}/.code-vault-run")"
LAP_RUN1="$(cat "${VAULT_MNT_LAP}/.code-vault-run")"
[[ "${DESK_SNAP1##*@}" =~ ^code-[0-9]{8}T[0-9]{6}Z-${DESK_RUN1:0:8}$ ]] \
  || { echo "FAIL: B5 desktop snapshot name not UTC+run_id8 format: ${DESK_SNAP1}" >&2; exit 1; }
[[ "${LAP_SNAP1##*@}" =~ ^code-[0-9]{8}T[0-9]{6}Z-${LAP_RUN1:0:8}$ ]] \
  || { echo "FAIL: B5 laptop snapshot name not UTC+run_id8 format: ${LAP_SNAP1}" >&2; exit 1; }
zfs holds -H "$DESK_SNAP1" | grep -q $'\tvault\t'
zfs holds -H "$LAP_SNAP1" | grep -q $'\tvault\t'
[[ "$(zfs list -H -t snapshot -o codevault:complete "$DESK_SNAP1")" == "1" ]]
[[ "$(zfs list -H -t snapshot -o codevault:complete "$LAP_SNAP1")" == "1" ]]
DESK_AGE1_LINE="$(zfs get -H -p -o value,source codevault:age_clock "$DESK_SNAP1")"
LAP_AGE1_LINE="$(zfs get -H -p -o value,source codevault:age_clock "$LAP_SNAP1")"
DESK_LO1_LINE="$(zfs get -H -p -o value,source codevault:age_lo "$DESK_SNAP1")"
LAP_LO1_LINE="$(zfs get -H -p -o value,source codevault:age_lo "$LAP_SNAP1")"
IFS=$'\t' read -r DESK_AGE1 DESK_AGE1_SRC <<< "$DESK_AGE1_LINE"
IFS=$'\t' read -r LAP_AGE1 LAP_AGE1_SRC <<< "$LAP_AGE1_LINE"
IFS=$'\t' read -r DESK_LO1 DESK_LO1_SRC <<< "$DESK_LO1_LINE"
IFS=$'\t' read -r LAP_LO1 LAP_LO1_SRC <<< "$LAP_LO1_LINE"
[[ "$DESK_AGE1" =~ ^[0-9]+$ && "$DESK_AGE1_SRC" == "local" ]] \
  || { echo "FAIL: desktop snapshot codevault:age_clock must be local non-negative int: ${DESK_AGE1_LINE}" >&2; exit 1; }
[[ "$LAP_AGE1" =~ ^[0-9]+$ && "$LAP_AGE1_SRC" == "local" ]] \
  || { echo "FAIL: laptop snapshot codevault:age_clock must be local non-negative int: ${LAP_AGE1_LINE}" >&2; exit 1; }
[[ "$DESK_LO1" =~ ^[0-9]+$ && "$DESK_LO1_SRC" == "local" && "$DESK_LO1" -le "$DESK_AGE1" ]] \
  || { echo "FAIL: desktop snapshot codevault:age_lo must be local int <= age_clock: ${DESK_LO1_LINE} vs ${DESK_AGE1}" >&2; exit 1; }
[[ "$LAP_LO1" =~ ^[0-9]+$ && "$LAP_LO1_SRC" == "local" && "$LAP_LO1" -le "$LAP_AGE1" ]] \
  || { echo "FAIL: laptop snapshot codevault:age_lo must be local int <= age_clock: ${LAP_LO1_LINE} vs ${LAP_AGE1}" >&2; exit 1; }
for _ds in "${VAULT_POOL}/sources/desktop" "${VAULT_POOL}/sources/laptop"; do
  _hw_line="$(zfs get -H -p -o value,source codevault:age_hw "$_ds")"
  IFS=$'\t' read -r _hw_val _hw_src <<< "$_hw_line"
  [[ "$_hw_val" =~ ^[0-9]+$ && "$_hw_src" == "local" ]] \
    || { echo "FAIL: ${_ds} codevault:age_hw must be local non-negative int: ${_hw_line}" >&2; exit 1; }
done
[[ "$DESK_RUN1" == "$(zfs list -H -t snapshot -o codevault:run_id "$DESK_SNAP1")" ]]
[[ "$LAP_RUN1" == "$(zfs list -H -t snapshot -o codevault:run_id "$LAP_SNAP1")" ]]

# Each round's record stays on the PVE host, in the page's status file; it is checked with the contract the page uses.
STATUS_CHECK="${WORK_DIR}/bin/status_check.py"
cat > "$STATUS_CHECK" <<'PY'
"""status_check.py <sys dir> <status file> <source> <expected status> [<round start epoch>]: the page's view of a round.

The record (report) passes the schema-4 contract; when a round start is given, the round that ran at that time is
the last one (last_round) and, as the computer answered with its own config, also its last_seen."""
import datetime, json, sys
sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
import code_vault_common as cvc

st = json.load(open(sys.argv[2], encoding="utf-8"))
source, want = sys.argv[3], sys.argv[4]
rep, err = cvc.validate_vault_report(st.get("report"), expected_source=source)
assert err is None and rep is not None, (err, st.get("report"))
assert rep["schema_version"] == 4 and rep["source"] == source and rep["status"] == want, rep
assert rep["ok"] is (want == "backed_up"), rep
assert st["source"] == source, st
if len(sys.argv) > 5:
    at = datetime.datetime.fromtimestamp(int(sys.argv[5]), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert st["last_round"]["at"] == at and st["last_seen"] == at, (st.get("last_round"), st.get("last_seen"), at)
    assert st["last_round"]["outcome"] in ("synced", "partial"), st["last_round"]
PY
status_check() { python3 "$STATUS_CHECK" "$SYS_DIR" "$@"; }

status_check "$STATUS_DESK" desktop backed_up "$T_DAY0"
status_check "$STATUS_LAP" laptop backed_up "$T_DAY0"
python3 - "$STATUS_DESK" "$STATUS_LAP" "${VAULT_MNT_DESK}/.code-vault-run" "${VAULT_MNT_LAP}/.code-vault-run" <<'PY'
import json, sys
desk_txt = open(sys.argv[1]).read()
lap_txt = open(sys.argv[2]).read()
assert "laptop" not in desk_txt and "alice" not in desk_txt, desk_txt
assert "desktop" not in lap_txt and "/data/projects" not in lap_txt, lap_txt
d = json.loads(desk_txt)
l = json.loads(lap_txt)
for st, run_file in ((d, sys.argv[3]), (l, sys.argv[4])):
    rep = st["report"]
    assert rep["run_id"] == open(run_file).read().strip(), rep
    assert len(rep["snapshots"]) == 1 and rep["snapshots"][0]["complete"] is True, rep
    assert rep["last_success"] == rep["last_snapshot"] == rep["snapshots"][0]["creation"], rep
    assert st["last_round"]["outcome"] == "synced", st["last_round"]
assert sorted(d["report"]["effective_config"]["dirs"]) == ["/data/backup", "/data/projects"], d["report"]
PY
echo "PASS: host-driven 2-source sync+snap (.code-vault-run, codevault:complete=1, schema-4 record on the PVE page, privacy isolation)"

echo "[10/20] Testing R9-1 pre-sync min_interval throttle with a pending \"back up now\" from the PVE page (sync NOT invoked, ZERO pct calls, no new record)"
# The page's "back up now" goes through the real code-vault-intake, as the gate hands it over (systemctl is a no-op).
WEB_REQUESTS=0
web_backup_now() {  # web_backup_now <source>
  WEB_REQUESTS="$(( WEB_REQUESTS + 1 ))"
  local rid
  rid="$(( 2000 + WEB_REQUESTS ))-$(printf '%016x' "$(( 2000 + WEB_REQUESTS ))")"
  printf '{"kind":"backup_now","source":"%s","id":"%s"}\n' "$1" "$rid" > "${WEB_DIR}/queue/${rid}.json"
  env CODE_VAULT_SNAP_CONFIG="$SNAP_CONFIG" LOGGER_BIN=/bin/true SYSTEMCTL_BIN=/bin/true \
    python3 "${SYS_DIR}/code-vault-intake"
  python3 -c 'import json, sys; r = json.load(open(sys.argv[1])); assert r.get("ok") is True, r' "${WEB_DIR}/result/${rid}.json"
}
web_backup_now desktop
DESK_REQ_NONCE="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["nonce"])' "${WEB_DIR}/request/desktop.json")"
round_of() {  # round_of <status file>: the record and the last round, which a round that did not run leaves alone
  python3 -c 'import json, sys; st = json.load(open(sys.argv[1])); print(json.dumps([st.get("report"), st.get("last_round")], sort_keys=True))' "$1"
}
DESK_ROUND_TH="$(round_of "$STATUS_DESK")"
PCT_BEFORE_TH="$(wc -l < "$PCT_CALL_LOG")"
run_snap_as_root "$(( T_DAY0 + 120 ))"
PCT_AFTER_TH="$(wc -l < "$PCT_CALL_LOG")"
[[ "$PCT_AFTER_TH" -eq "$PCT_BEFORE_TH" ]] || { echo "FAIL: R9-1 throttled round invoked pct (${PCT_BEFORE_TH} -> ${PCT_AFTER_TH})" >&2; exit 1; }
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq 1 ]]
[[ "$(round_of "$STATUS_DESK")" == "$DESK_ROUND_TH" ]] || { echo "FAIL: R9-1 a throttled round wrote a record" >&2; exit 1; }
python3 - "${HOST_STATE_DIR}/desktop.json" <<'PY'
import json, sys
st = json.load(open(sys.argv[1]))
assert st.get("last_throttled_at"), st
assert "awaiting_snapshot" not in st, st
PY
echo "PASS: R9-1 pre-sync throttling skipped sync cleanly with zero pct calls"

echo "[11/20] Testing the page's \"back up now\" (desktop runs before its 20 minutes), R9-5 partial snapshot (codevault:complete=0, host template anomaly reason) and same-day complete-first retention at monotonic Day 8"
sleep 2
# +700 s: desktop's 20 minutes are not up, the page's request (left pending by [10]) runs it; laptop is not due.
# Create an unreadable file in /data/backup so /data/projects succeeds (rc=0) while /data/backup fails (rc=23) -> PARTIAL!
printf 'locked\n' > "${BACKUP_ROOT}/zzz_locked.txt"
chmod 000 "${BACKUP_ROOT}/zzz_locked.txt"
set +e
run_snap_as_root "$(( T_DAY0 + 700 ))"
rc_part=$?
set -e
chmod 0644 "${BACKUP_ROOT}/zzz_locked.txt"
[[ "$rc_part" -ne 0 ]] || { echo "FAIL: partial run must exit non-zero" >&2; exit 1; }
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq 2 ]]
DESK_SNAP2_PARTIAL="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/desktop" | tail -n 1)"
[[ "$(zfs list -H -t snapshot -o codevault:complete "$DESK_SNAP2_PARTIAL")" == "0" ]]
zfs holds -H "$DESK_SNAP2_PARTIAL" | grep -q $'\tvault\t'
status_check "$STATUS_DESK" desktop partial "$(( T_DAY0 + 700 ))"
python3 - "$STATUS_DESK" "${DESK_SNAP1##*@}" "${DESK_SNAP2_PARTIAL##*@}" "$DESK_REQ_NONCE" "$STATUS_LAP" <<'PY'
import json, sys
st = json.load(open(sys.argv[1]))
assert st.get("served_request") == sys.argv[4], (st.get("served_request"), sys.argv[4])
lap = json.load(open(sys.argv[5]))
assert lap["last_round"]["outcome"] == "skipped_not_due", lap["last_round"]
d = st["report"]
assert d["status"] == "partial" and d["ok"] is False, d
assert d["snapshots"][0]["name"] == sys.argv[3] and d["snapshots"][0]["complete"] is False, d["snapshots"]
assert d["snapshots"][1]["name"] == sys.argv[2] and d["snapshots"][1]["complete"] is True, d["snapshots"]
assert d["last_success"] == d["snapshots"][1]["creation"], d
assert d["last_snapshot"] == d["snapshots"][0]["creation"], d
assert any(a["dir"] == "/data/backup" and "部分文件传输失败（rsync rc=23）" == a["reason"] for a in d["anomalies"]), d
PY

# Monotonic Day 8: advance ONLY CODE_VAULT_BOOTTIME by +8d+3h (wall clock advances only +35m!)
# Because DESK_SNAP1 (complete=1) and DESK_SNAP2_PARTIAL (complete=0) share monotonic day 0,
# complete-first daily thinning MUST KEEP DESK_SNAP1 (complete=1) and PRUNE DESK_SNAP2_PARTIAL (complete=0)!
BOOT_DAY8="$(( BOOT_DAY0 + 8 * 86400 + 10800 ))"
T_DAY8_WALL="$(( T_DAY0 + 2100 ))"
chmod 000 "${BACKUP_ROOT}/zzz_locked.txt"
set +e
run_snap_as_root "$T_DAY8_WALL" CODE_VAULT_BOOTTIME="$BOOT_DAY8" IT_OFFLINE_HOSTS="laptop.it"
rc_d8=$?
set -e
chmod 0644 "${BACKUP_ROOT}/zzz_locked.txt"
[[ "$rc_d8" -ne 0 ]] || { echo "FAIL: Day 8 partial run must exit non-zero" >&2; exit 1; }

zfs list -H -t snapshot -o name "$DESK_SNAP1" >/dev/null \
  || { echo "FAIL: R9-5 same-day complete snapshot DESK_SNAP1 was pruned!" >&2; exit 1; }
if zfs list -H -t snapshot -o name "$DESK_SNAP2_PARTIAL" >/dev/null 2>&1; then
  echo "FAIL: R9-5 earlier partial snapshot DESK_SNAP2_PARTIAL should be pruned in favor of DESK_SNAP1" >&2; exit 1
fi
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq 2 ]]
DESK_SNAP_D8="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/desktop" | tail -n 1)"
[[ "$DESK_SNAP_D8" != "$DESK_SNAP1" && "$(zfs list -H -t snapshot -o codevault:complete "$DESK_SNAP_D8")" == "0" ]] \
  || { echo "FAIL: Day 8 should have taken a new partial snapshot: ${DESK_SNAP_D8}" >&2; exit 1; }
status_check "$STATUS_DESK" desktop partial "$T_DAY8_WALL"
# Offline laptop kept its snapshot untouched!
LAP_CNT_D8="$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/laptop" | wc -l)"
[[ "$LAP_CNT_D8" -eq 1 ]]
echo "PASS: R9-5 same-day complete snapshot preserved over partial at monotonic Day 8 (and offline laptop untouched)"

echo "[12/20] Testing R10-1 real cgroup v2 scoping (same-UID process in sibling cgroup NOT killed; pre-sync residual fails round) + monotonic Day 40: one point per day kept forever"
# Create a transient sibling cgroup v2 directly via kernel cgroupfs (ZERO X/display/dbus sessions!).
OTHER_CG_DIR="/sys/fs/cgroup/snapui-it-other-${RUN_ID}"
mkdir "$OTHER_CG_DIR"

# Spawn TWO real detached `setsid` background processes BOTH running under UID_DESK:
#   1) RESID_PID in SELF_CGROUP (matches container_cgroup_prefix -> MUST be SIGKILLed and fail this round!)
#   2) OTHER_CG_PID moved into /snapui-it-other-${RUN_ID} (different cgroup, same UID -> MUST NOT be killed!)
RESID_PID="$(setpriv --reuid="$UID_DESK" --regid="$GID_DESK" --clear-groups -- \
  /usr/bin/python3 -c 'import subprocess; p = subprocess.Popen(["/usr/bin/python3", "-c", "import time; time.sleep(120)"], start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); print(p.pid)')"
OTHER_CG_PID="$(setpriv --reuid="$UID_DESK" --regid="$GID_DESK" --clear-groups -- \
  /usr/bin/python3 -c 'import subprocess; p = subprocess.Popen(["/usr/bin/python3", "-c", "import time; time.sleep(120)"], start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); print(p.pid)')"
printf '%s\n' "$OTHER_CG_PID" > "${OTHER_CG_DIR}/cgroup.procs"

kill -0 "$RESID_PID" 2>/dev/null || { echo "FAIL: residual probe process failed to start" >&2; exit 1; }
kill -0 "$OTHER_CG_PID" 2>/dev/null || { echo "FAIL: sibling-cgroup probe process failed to start" >&2; exit 1; }
[[ "$(awk -F: '$1=="0"{print $3; exit}' "/proc/${OTHER_CG_PID}/cgroup")" == "/snapui-it-other-${RUN_ID}" ]] \
  || { echo "FAIL: failed to place OTHER_CG_PID into sibling cgroup v2" >&2; exit 1; }

# Round 11a: Pre-sync finds RESID_PID in SELF_CGROUP -> kills RESID_PID, leaves OTHER_CG_PID ALIVE,
# fails THIS round with report '上一轮同步进程仍在运行', takes ZERO snapshots, skips cleanup!
BOOT_DAY40="$(( BOOT_DAY0 + 40 * 86400 + 10800 ))"
BOOT_DAY40_PRE="$(( BOOT_DAY40 - 1800 ))"
T_DAY40_PRE_WALL="$(( T_DAY0 + 3600 ))"
T_DAY40_WALL="$(( T_DAY0 + 5400 ))"
set +e
run_snap_as_root "$T_DAY40_PRE_WALL" CODE_VAULT_BOOTTIME="$BOOT_DAY40_PRE" IT_OFFLINE_HOSTS="laptop.it" >/dev/null 2>&1
rc_pre_resid=$?
set -e
[[ "$rc_pre_resid" -ne 0 ]] || { echo "FAIL: R10-1 pre-sync residual process must fail round" >&2; exit 1; }
if kill -0 "$RESID_PID" 2>/dev/null; then
  echo "FAIL: R10-1 residual setsid process ${RESID_PID} in target cgroup survived host scan!" >&2
  exit 1
fi
RESID_PID=""
kill -0 "$OTHER_CG_PID" 2>/dev/null \
  || { echo "FAIL: R10-1 sibling-cgroup process ${OTHER_CG_PID} (same UID, different cgroup) was wrongly killed!" >&2; exit 1; }
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq 2 ]]
status_check "$STATUS_DESK" desktop failed
python3 - "$STATUS_DESK" <<'PY'
import json, sys
rep = json.load(open(sys.argv[1]))["report"]
assert any("上一轮同步进程仍在运行" in e for e in rep["errors"]), rep
PY

# Round 11b (clean monotonic Day 40 run while OTHER_CG_PID is STILL running in sibling cgroup):
# succeeds, keeps OTHER_CG_PID alive across pre-sync / post-sync / pre-snapshot scans; the retention keeps every
# point younger than 7 days and, for each older day, its one point (the complete one first), forever.
run_snap_as_root "$T_DAY40_WALL" CODE_VAULT_BOOTTIME="$BOOT_DAY40" IT_OFFLINE_HOSTS="laptop.it"
kill -0 "$OTHER_CG_PID" 2>/dev/null \
  || { echo "FAIL: R10-1 sibling-cgroup process ${OTHER_CG_PID} was wrongly killed on clean round!" >&2; exit 1; }
kill -9 "$OTHER_CG_PID" 2>/dev/null || true
OTHER_CG_PID=""
for _ in $(seq 1 40); do
  rmdir "$OTHER_CG_DIR" 2>/dev/null && break
  sleep 0.05
done
OTHER_CG_DIR=""

# Monotonic Day 40: Day 0's complete point (age 40d) and Day 8's only point (age 32d, partial) are each the one point of
# their day, so both stay, held, next to the fresh complete one; nothing older than 30 days is deleted any more.
# Offline laptop still untouched!
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq 3 ]] \
  || { echo "FAIL: Day 40 should keep 3 desktop points: $(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | tr '\n' ' ')" >&2; exit 1; }
DESK_SNAP_D40="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/desktop" | tail -n 1)"
for _s in "$DESK_SNAP1" "$DESK_SNAP_D8" "$DESK_SNAP_D40"; do
  zfs holds -H "$_s" | awk -F'\t' '$2 == "vault" { found=1 } END { exit !found }' \
    || { echo "FAIL: Day 40 point ${_s} is gone or lost its vault hold" >&2; exit 1; }
done
[[ "$(zfs list -H -t snapshot -o codevault:complete "$DESK_SNAP_D40")" == "1" ]]
status_check "$STATUS_DESK" desktop backed_up "$T_DAY40_WALL"
python3 - "$STATUS_DESK" "${DESK_SNAP_D40##*@}" "${DESK_SNAP_D8##*@}" "${DESK_SNAP1##*@}" <<'PY'
import json, sys
rep = json.load(open(sys.argv[1]))["report"]
assert [s["name"] for s in rep["snapshots"]] == sys.argv[2:], (rep["snapshots"], sys.argv[2:])
assert [s["complete"] for s in rep["snapshots"]] == [True, False, True], rep["snapshots"]
PY
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/laptop" | wc -l)" -eq 1 ]]
zfs list -H -t snapshot -o name "$LAP_SNAP1" >/dev/null
echo "PASS: R10-1 real cgroup v2 scoping verified (target-cgroup killed & failed round; sibling-cgroup survived), and at monotonic Day 40 each older day's one point is kept"

echo "[13/20] Testing laptop reconnect recovery (offline rounds shown as unreachable on the page; its 40-day-old point kept; isolated record)"
python3 - "$STATUS_LAP" "$T_DAY40_WALL" <<'PY'
import datetime, json, sys
st = json.load(open(sys.argv[1]))
at = datetime.datetime.fromtimestamp(int(sys.argv[2]), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
assert st["last_round"] == {"at": at, "outcome": "unreachable"}, st["last_round"]
assert st.get("last_seen") and st["last_seen"] < at, st.get("last_seen")
PY
BOOT_RECONN="$(( BOOT_DAY40 + 1800 ))"
T_RECONN_WALL="$(( T_DAY40_WALL + 1800 ))"
run_snap_as_root "$T_RECONN_WALL" CODE_VAULT_BOOTTIME="$BOOT_RECONN"
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/laptop" | wc -l)" -eq 2 ]] \
  || { echo "FAIL: laptop should keep its Day 0 point next to the new one" >&2; exit 1; }
LAP_SNAP2="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/laptop" | tail -n 1)"
for _s in "$LAP_SNAP1" "$LAP_SNAP2"; do
  zfs holds -H "$_s" | awk -F'\t' '$2 == "vault" { found=1 } END { exit !found }' \
    || { echo "FAIL: laptop point ${_s} is gone or lost its vault hold" >&2; exit 1; }
done
status_check "$STATUS_LAP" laptop backed_up "$T_RECONN_WALL"
python3 - "$STATUS_LAP" "${LAP_SNAP2##*@}" "${LAP_SNAP1##*@}" <<'PY'
import json, sys
st_txt = open(sys.argv[1]).read()
assert "desktop" not in st_txt and "/data/projects" not in st_txt, st_txt
rep = json.loads(st_txt)["report"]
assert [s["name"] for s in rep["snapshots"]] == sys.argv[2:], rep["snapshots"]
assert all(s["complete"] is True for s in rep["snapshots"]), rep["snapshots"]
PY
echo "PASS: laptop recovery: the page saw it offline, then a fresh isolated record; its 40-day-old point stays"

echo "[14/20] Testing R17 +100y forward wall clock jump (monotonic +1200s): history preserved without prune_hold or approve-clock + run --source --no-prune"
DESK_SNAP_PRE_JUMP="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/desktop" | tail -n 1)"
DESK_AGE_PRE_JUMP="$(zfs list -H -t snapshot -o codevault:age_clock "$DESK_SNAP_PRE_JUMP")"
DESK_CNT_PRE_JUMP="$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)"
[[ -n "$DESK_SNAP_PRE_JUMP" ]]
T_JUMP_2126="$(( T_RECONN_WALL + 100 * 365 * 86400 ))"
BOOT_JUMP="$(( BOOT_RECONN + 1200 ))"
printf 'jump_v1\n' > "${PROJ_ROOT}/clock_jump.txt"
run_snap_as_root "$T_JUMP_2126" CODE_VAULT_BOOTTIME="$BOOT_JUMP" IT_OFFLINE_HOSTS="laptop.it"
# Existing history snapshot MUST NOT be destroyed and MUST retain its real OpenZFS `vault` hold!
zfs list -H -t snapshot -o name "$DESK_SNAP_PRE_JUMP" >/dev/null \
  || { echo "FAIL: R17 existing snapshot ${DESK_SNAP_PRE_JUMP} was wrongly destroyed on +100y clock jump!" >&2; exit 1; }
zfs holds -H "$DESK_SNAP_PRE_JUMP" | awk -F'\t' '$2 == "vault" { found=1 } END { exit !found }' \
  || { echo "FAIL: R17 existing snapshot ${DESK_SNAP_PRE_JUMP} lost its real vault hold!" >&2; exit 1; }
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq $(( DESK_CNT_PRE_JUMP + 1 )) ]]
DESK_SNAP_JUMP="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/desktop" | tail -n 1)"
DESK_AGE_JUMP="$(zfs list -H -t snapshot -o codevault:age_clock "$DESK_SNAP_JUMP")"
[[ "$DESK_AGE_JUMP" -eq $(( DESK_AGE_PRE_JUMP + 1200 )) ]] \
  || { echo "FAIL: expected age_clock=$(( DESK_AGE_PRE_JUMP + 1200 )), got ${DESK_AGE_JUMP}" >&2; exit 1; }
status_check "$STATUS_DESK" desktop backed_up "$T_JUMP_2126"
python3 - "${HOST_STATE_DIR}/desktop.json" <<'PY'
import json, sys
st = json.load(open(sys.argv[1]))
assert "prune_hold" not in st and "clock_baseline" not in st, st
PY

# Verify `run --source desktop --no-prune` processes ONLY desktop and preserves all holds
: > "$PCT_CALL_LOG"
printf 'noprune_v2\n' > "${PROJ_ROOT}/clock_jump.txt"
run_snap_subcmd "$(( T_JUMP_2126 + 1800 ))" "$(( BOOT_JUMP + 1800 ))" run --source desktop --no-prune
if grep -q '^vs-laptop ' "$PCT_CALL_LOG"; then
  echo "FAIL: R17 run --source desktop --no-prune should NOT touch laptop!" >&2
  exit 1
fi
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq $(( DESK_CNT_PRE_JUMP + 2 )) ]]
echo "PASS: R17 +100y forward clock jump kept history via monotonic age_clock without prune_hold, and run --source --no-prune isolated desktop"

echo "[15/20] Testing R17 wall clock rollback (back from 2126 to current epoch): sync, snapshot, and the page's record follows the newest round"
T_ROLLBACK_1="$(( T_DAY0 + 10000 ))"
BOOT_ROLLBACK_1="$(( BOOT_JUMP + 3600 ))"
DESK_CNT_BEFORE_RB="$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)"
printf 'rollback_v1\n' > "${PROJ_ROOT}/clock_jump.txt"
run_snap_subcmd "$T_ROLLBACK_1" "$BOOT_ROLLBACK_1" run --source desktop
DESK_CNT_AFTER_RB1="$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)"
[[ "$DESK_CNT_AFTER_RB1" -eq $(( DESK_CNT_BEFORE_RB + 1 )) ]] \
  || { echo "FAIL: R17 wall-clock rollback skipped snapshot (${DESK_CNT_BEFORE_RB} -> ${DESK_CNT_AFTER_RB1})" >&2; exit 1; }
DESK_SNAP_RB1="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/desktop" | tail -n 1)"
[[ "${DESK_SNAP_RB1##*@}" =~ ^code-[0-9]{8}T[0-9]{6}Z-[A-Za-z0-9]{8}$ ]] \
  || { echo "FAIL: B5 rolled-back snapshot name not UTC+run_id8 format: ${DESK_SNAP_RB1}" >&2; exit 1; }
[[ "$(zfs list -H -t snapshot -o codevault:complete "$DESK_SNAP_RB1")" == "1" ]]
zfs holds -H "$DESK_SNAP_RB1" | awk -F'\t' '$2 == "vault" { found=1 } END { exit !found }' \
  || { echo "FAIL: R17 rolled-back snapshot ${DESK_SNAP_RB1} missing vault hold!" >&2; exit 1; }
# The page shows the round that just ran, although its time is 100 years before the previous record's.
status_check "$STATUS_DESK" desktop backed_up "$T_ROLLBACK_1"
python3 - "$STATUS_DESK" "$DESK_CNT_AFTER_RB1" "${DESK_SNAP_RB1##*@}" "${VAULT_MNT_DESK}/.code-vault-run" <<'PY'
import json, sys
rep = json.load(open(sys.argv[1]))["report"]
expected_cnt, expected_top = int(sys.argv[2]), sys.argv[3]
assert rep["run_id"] == open(sys.argv[4]).read().strip(), rep
assert len(rep["snapshots"]) == expected_cnt and rep["snapshots"][0]["name"] == expected_top, rep
assert rep["last_success"] == rep["snapshots"][0]["creation"] == rep["last_snapshot"], rep
PY

# Roll wall clock back even further: the round still syncs, snapshots and replaces the record.
T_ROLLBACK_2="$(( T_DAY0 + 8400 ))"
BOOT_ROLLBACK_2="$(( BOOT_ROLLBACK_1 + 1800 ))"
printf 'rollback_v2\n' > "${PROJ_ROOT}/clock_jump.txt"
run_snap_subcmd "$T_ROLLBACK_2" "$BOOT_ROLLBACK_2" run --source desktop
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq $(( DESK_CNT_AFTER_RB1 + 1 )) ]]
zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | while read -r s; do
  zfs holds -H "$s" | awk -F'\t' '$2 == "vault" { found=1 } END { exit !found }' \
    || { echo "FAIL: R17 snapshot ${s} missing vault hold after rollback!" >&2; exit 1; }
done
status_check "$STATUS_DESK" desktop backed_up "$T_ROLLBACK_2"
python3 - "$STATUS_DESK" "$(( DESK_CNT_AFTER_RB1 + 1 ))" "${VAULT_MNT_DESK}/.code-vault-run" <<'PY'
import json, sys
rep = json.load(open(sys.argv[1]))["report"]
assert rep["run_id"] == open(sys.argv[3]).read().strip(), rep
assert len(rep["snapshots"]) == int(sys.argv[2]), rep
PY
# Verify the dataset high-water property codevault:age_hw (no report counter is kept any more) and local snapshot
# codevault:age_clock
for _ds in "${VAULT_POOL}/sources/desktop" "${VAULT_POOL}/sources/laptop"; do
  _hw_line="$(zfs get -H -p -o value,source codevault:age_hw "$_ds")"
  IFS=$'\t' read -r _hw_val _hw_src <<< "$_hw_line"
  [[ "$_hw_val" =~ ^[0-9]+$ && "$_hw_src" == "local" ]] \
    || { echo "FAIL: final ${_ds} codevault:age_hw must be local non-negative int: ${_hw_line}" >&2; exit 1; }
  _rhw_line="$(zfs get -H -p -o value,source codevault:report_hw "$_ds")"
  [[ "$(cut -f2 <<< "$_rhw_line")" == "-" ]] \
    || { echo "FAIL: ${_ds} still has a codevault:report_hw counter: ${_rhw_line}" >&2; exit 1; }
  zfs list -H -t snapshot -o name -d 1 "$_ds" | while read -r _s; do
    _age_line="$(zfs get -H -p -o value,source codevault:age_clock "$_s")"
    _lo_line="$(zfs get -H -p -o value,source codevault:age_lo "$_s")"
    IFS=$'\t' read -r _age_val _age_src <<< "$_age_line"
    IFS=$'\t' read -r _lo_val _lo_src <<< "$_lo_line"
    [[ "$_age_val" =~ ^[0-9]+$ && "$_age_src" == "local" ]] \
      || { echo "FAIL: final snapshot ${_s} codevault:age_clock must be local non-negative int: ${_age_line}" >&2; exit 1; }
    [[ "$_lo_val" =~ ^[0-9]+$ && "$_lo_src" == "local" && "$_lo_val" -le "$_age_val" ]] \
      || { echo "FAIL: final snapshot ${_s} codevault:age_lo must be local int <= age_clock: ${_lo_line} vs ${_age_val}" >&2; exit 1; }
  done
done
echo "PASS: R17 wall-clock rollback continued syncing, snapshotting with vault hold, and the page's record followed each round"

echo "[15a/20] The hand delete command on real ZFS: list, refusals (newest, unknown, another hold), preview, delete --yes; the next round keeps the rest"
snap_cmd() { run_snap_subcmd "$(( T_ROLLBACK_2 + 600 ))" "$(( BOOT_ROLLBACK_2 + 600 ))" "$@"; }
DESK_NEWEST="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/desktop" | tail -n 1)"
DEL_BEFORE="${WORK_DIR}/del_snaps_before"
zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/desktop" > "$DEL_BEFORE"
list_out="$(snap_cmd list --source desktop)"
[[ "$(printf '%s\n' "$list_out" | grep -c '^  code-')" -eq "$(wc -l < "$DEL_BEFORE")" ]] \
  || { echo "FAIL: list did not show every time point: ${list_out}" >&2; exit 1; }
printf '%s\n' "$list_out" | grep -q "^  ${DESK_NEWEST##*@} .*最新，不能删$" \
  || { echo "FAIL: list did not mark the newest point: ${list_out}" >&2; exit 1; }
del_refused() {  # del_refused <what> <args...>: delete stops with rc 1 and no point changes
  local what="$1" out rc
  shift
  set +e
  out="$(snap_cmd delete --source desktop "$@" 2>&1)"
  rc=$?
  set -e
  [[ "$rc" -eq 1 ]] && printf '%s' "$out" | grep -q "什么都没删" \
    || { echo "FAIL: delete ${what} should stop (rc=${rc}): ${out}" >&2; exit 1; }
  diff -q "$DEL_BEFORE" <(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/desktop") >/dev/null \
    || { echo "FAIL: delete ${what} changed the time points" >&2; exit 1; }
}
del_refused "of the newest point" "${DESK_NEWEST##*@}" --yes
del_refused "of a name that is not there" "code-20000101T000000Z-deadbeef" --yes
zfs hold it-keep "$DESK_SNAP1"
del_refused "of a point with another hold" "${DESK_SNAP1##*@}" --yes
zfs holds -H "$DESK_SNAP1" | awk -F'\t' '$2 == "vault" { v=1 } $2 == "it-keep" { k=1 } END { exit !(v && k) }' \
  || { echo "FAIL: the refused delete touched the holds of ${DESK_SNAP1}" >&2; exit 1; }
zfs release it-keep "$DESK_SNAP1"
preview_out="$(snap_cmd delete --source desktop "${DESK_SNAP_D8##*@}")"
printf '%s' "$preview_out" | grep -q "这次只是预览，什么都没删" \
  || { echo "FAIL: delete without --yes should only preview: ${preview_out}" >&2; exit 1; }
zfs list -H -t snapshot -o name "$DESK_SNAP_D8" >/dev/null || { echo "FAIL: the preview deleted ${DESK_SNAP_D8}" >&2; exit 1; }
del_out="$(snap_cmd delete --source desktop "${DESK_SNAP_D8##*@}" --yes)"
printf '%s' "$del_out" | grep -q "已删除 ${DESK_SNAP_D8##*@}" || { echo "FAIL: delete --yes: ${del_out}" >&2; exit 1; }
if zfs list -H -t snapshot -o name "$DESK_SNAP_D8" >/dev/null 2>&1; then
  echo "FAIL: delete --yes left ${DESK_SNAP_D8}" >&2; exit 1
fi
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq $(( $(wc -l < "$DEL_BEFORE") - 1 )) ]]
python3 - "${HOST_STATE_DIR}/desktop.json" "${DESK_SNAP_D8##*@}" <<'PY'
import json, sys
st = json.load(open(sys.argv[1]))
assert sys.argv[2] not in st["snapshots"], ("the host state still has the deleted point", sorted(st["snapshots"]))
PY
# The next round backs up on top of what is left and deletes nothing else.
T_AFTER_DEL="$(( T_ROLLBACK_2 + 1800 ))"
BOOT_AFTER_DEL="$(( BOOT_ROLLBACK_2 + 1800 ))"
DEL_AFTER="${WORK_DIR}/del_snaps_after"
zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/sources/desktop" > "$DEL_AFTER"
printf 'after_delete\n' > "${PROJ_ROOT}/clock_jump.txt"
run_snap_subcmd "$T_AFTER_DEL" "$BOOT_AFTER_DEL" run --source desktop
while read -r _s; do
  zfs holds -H "$_s" | awk -F'\t' '$2 == "vault" { found=1 } END { exit !found }' \
    || { echo "FAIL: the round after delete removed ${_s} or its hold" >&2; exit 1; }
done < "$DEL_AFTER"
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/desktop" | wc -l)" -eq $(( $(wc -l < "$DEL_AFTER") + 1 )) ]]
status_check "$STATUS_DESK" desktop backed_up "$T_AFTER_DEL"
echo "PASS: delete refused the newest, an unknown name and a point with another hold; previewed; deleted one point with --yes; the next round kept the rest"

# ---------------------------------------------------------------------------------------------------------------
# v2 (PVE page selection, design §4.4, §4.5, §4.3 merge, §9 rollback).  The page's saves go through the real
# code-vault-intake (as the gate hands them over); rounds are the real host + container, desktop only.
# BASELINE_REV: the programs a rollback goes back to (default f3d0b72, the version in production before v2).
BASELINE_REV="${BASELINE_REV:-f3d0b72}"
V2_T="$T_AFTER_DEL"
V2_BOOT="$BOOT_AFTER_DEL"
V2_SAVES=0
V2_STATUS="$STATUS_DESK"
DESK_DS="${VAULT_POOL}/sources/desktop"

v2_round() {  # one desktop round 30 minutes (wall and monotonic) after the last one
  V2_T="$(( V2_T + 1800 ))"
  V2_BOOT="$(( V2_BOOT + 1800 ))"
  run_snap_subcmd "$V2_T" "$V2_BOOT" run --source desktop
}

v2_save() {  # v2_save <base_revision> <selection JSON>: a page save, answered by the real intake
  V2_SAVES="$(( V2_SAVES + 1 ))"
  local rid
  rid="$(( 3000 + V2_SAVES ))-$(printf '%016x' "$(( 3000 + V2_SAVES ))")"
  python3 - "${WEB_DIR}/queue/${rid}.json" "$rid" "$1" "$2" <<'PY'
import json, sys
path, rid, base, selection = sys.argv[1], sys.argv[2], int(sys.argv[3]), json.loads(sys.argv[4])
with open(path, "w", encoding="utf-8") as fh:
    json.dump({"kind": "selection", "source": "desktop", "base_revision": base, "selection": selection, "id": rid}, fh,
              separators=(",", ":"))
PY
  env CODE_VAULT_SNAP_CONFIG="$SNAP_CONFIG" LOGGER_BIN=/bin/true SYSTEMCTL_BIN=/bin/true \
    python3 "${SYS_DIR}/code-vault-intake"
  python3 - "${WEB_DIR}/result/${rid}.json" "$(( $1 + 1 ))" <<'PY'
import json, sys
res = json.load(open(sys.argv[1]))
assert res.get("ok") is True and res.get("revision") == int(sys.argv[2]), res
PY
}

v2_snapshots() { zfs list -H -t snapshot -o name -s createtxg -d 1 "$DESK_DS"; }

v2_all_kept_and_held() {  # v2_all_kept_and_held <file with the snapshot names before>
  local s
  while read -r s; do
    zfs list -H -t snapshot -o name "$s" >/dev/null 2>&1 || { echo "FAIL: v2 snapshot ${s} was deleted" >&2; exit 1; }
  done < "$1"
  v2_snapshots | while read -r s; do
    zfs holds -H "$s" | awk -F'\t' '$2 == "vault" { found=1 } END { exit !found }' \
      || { echo "FAIL: v2 snapshot ${s} has no vault hold" >&2; exit 1; }
  done
}

v2_check() {  # v2_check <applied revision|->: the round backed up with no anomaly (and applied that revision)
  python3 - "$V2_STATUS" "$1" <<'PY'
import json, sys
st = json.load(open(sys.argv[1]))
rep = st["report"]
assert rep["status"] == "backed_up" and rep["ok"] is True and rep["anomalies"] == [], rep
assert sys.argv[2] == "-" or st.get("applied_revision") == int(sys.argv[2]), (st.get("applied_revision"), sys.argv[2])
PY
}

v2_automounts() { findmnt -rn -o TARGET,SOURCE,FSTYPE | awk -v p="${VAULT_MNT_DESK}/.zfs/snapshot/" 'index($1, p) == 1'; }

echo "[16/20] v2 history browsing: the gate opens a snapshot, ZFS automounts it under the mirror root; the next round still syncs"
GATE_SNAP="$(v2_snapshots | tail -n 1)"
GATE_SNAP="${GATE_SNAP##*@}"
CODE_VAULT_SNAP_CONFIG="$SNAP_CONFIG" python3 - "$SYS_DIR" "$GATE_SNAP" <<'PY'
import importlib.machinery, importlib.util, sys
sys.dont_write_bytecode = True
loader = importlib.machinery.SourceFileLoader("code_vault_gate_it", sys.argv[1] + "/code-vault-gate")
spec = importlib.util.spec_from_loader(loader.name, loader)
gate = importlib.util.module_from_spec(spec)
loader.exec_module(gate)
assert sys.argv[2] in gate.r_snapshots({"source": "desktop"})["snapshots"]
names = [e["name"] for e in gate.r_ls({"source": "desktop", "snap": sys.argv[2], "path": "data"})["entries"]]
assert "projects" in names, names
PY
v2_automounts | awk -v t="${VAULT_MNT_DESK}/.zfs/snapshot/${GATE_SNAP}" -v s="${DESK_DS}@${GATE_SNAP}" \
  '$1 == t && $2 == s && $3 == "zfs" { found=1 } END { exit !found }' \
  || { echo "FAIL: v2 the gate's browse left no snapshot automount; this step cannot test anything" >&2; v2_automounts >&2; exit 1; }
# Before the fix: the mount rule of BASELINE_REV (unchanged from R11-1 until v2) refuses this mirror; after: accepted.
V2_OLD_SYS="${WORK_DIR}/v2_old_sys"
mkdir -p "$V2_OLD_SYS"
for f in code-vault-sync code_vault_common.py; do
  git -c safe.directory='*' -C "$PROJECT_DIR" show "${BASELINE_REV}:system/${f}" > "${V2_OLD_SYS}/${f}"
done
for d in "$V2_OLD_SYS" "$SYS_DIR"; do
  python3 - "${d}/code-vault-sync" "$VAULT_MNT_DESK" "$([[ "$d" == "$SYS_DIR" ]] && echo new || echo old)" <<'PY'
import importlib.machinery, importlib.util, sys
sys.dont_write_bytecode = True
loader = importlib.machinery.SourceFileLoader("code_vault_sync_it", sys.argv[1])
spec = importlib.util.spec_from_loader(loader.name, loader)
sync = importlib.util.module_from_spec(spec)
loader.exec_module(sync)
err = sync.check_no_nested_mounts(sys.argv[2])
if sys.argv[3] == "old":
    assert err is not None and "nested mountpoint" in err and "/.zfs/snapshot/" in err, err
else:
    assert err is None, err
print(f"  {sys.argv[3]} mount rule: {'refuses' if err else 'accepts'} the mirror with the snapshot automount")
PY
done
v2_round  # nothing saved on the page yet: the computer's own list; the page now knows the root
v2_check -
v2_automounts | grep -q . || { echo "FAIL: v2 the automount was gone before the round; nothing was tested" >&2; exit 1; }
echo "PASS: v2 a round right after browsing history through the gate synced with the snapshot automount in place"

echo "[17/20] v2 unchecking: the folder stays in the mirror and in every snapshot; changed rules raise no file-drop alarm"
SEL_BASE='{"globals":{"exclude":[".pp/tmp/",".tox/",".venv*/","node_modules/"],"keep_env":true,"respect_gitignore":true},"units":[{"path":"/data/backup","include":null,"exclude":[]},{"path":"/data/projects","include":null,"exclude":[]}]}'
SEL_NOBIG='{"globals":{"exclude":[".pp/tmp/",".tox/",".venv*/","node_modules/"],"keep_env":true,"respect_gitignore":true},"units":[{"path":"/data/backup","include":null,"exclude":[]},{"path":"/data/projects","include":null,"exclude":["bigv2/"]}]}'
v2_save 0 "$SEL_BASE"
mkdir -p "${PROJ_ROOT}/bigv2"
for i in $(seq -w 0 59); do printf 'x%s\n' "$i" > "${PROJ_ROOT}/bigv2/f${i}.txt"; done
v2_round
v2_check 1
[[ "$(find "${DST_DESK_PROJ}/bigv2" -type f | wc -l)" -eq 60 ]]
v2_save 1 "$SEL_NOBIG"
V2_BEFORE="${WORK_DIR}/v2_snaps_before_uncheck"
v2_snapshots > "$V2_BEFORE"
v2_round
v2_check 2  # no file_drop_over_threshold although 60 of ~70 files left the transfer
[[ "$(find "${DST_DESK_PROJ}/bigv2" -type f | wc -l)" -eq 60 ]] \
  || { echo "FAIL: v2 unchecked folder was removed from the mirror" >&2; exit 1; }
V2_LATEST="$(v2_snapshots | tail -n 1)"
[[ "$(find "${VAULT_MNT_DESK}/.zfs/snapshot/${V2_LATEST##*@}/data/projects/bigv2" -type f | wc -l)" -eq 60 ]] \
  || { echo "FAIL: v2 latest snapshot lost the unchecked folder's last version" >&2; exit 1; }
v2_all_kept_and_held "$V2_BEFORE"
printf 'after_uncheck\n' > "${PROJ_ROOT}/demo/app.py"
v2_round
v2_check 2  # the new baseline holds
echo "PASS: v2 unchecked folder kept (mirror + snapshots + holds), no false file-drop alarm after the rules changed"

echo "[18/20] v2 include mode: checking a file merges the direct child units into an include-mode unit"
WORK_SRC="${WORK_DIR}/mnt-src/data/work"
mkdir -p "${WORK_SRC}/api" "${WORK_SRC}/site/tmp"
printf 'api\n' > "${WORK_SRC}/api/a.py"
printf 'site\n' > "${WORK_SRC}/site/s.html"
printf 'tmp\n' > "${WORK_SRC}/site/tmp/t.txt"
printf 'readme\n' > "${WORK_SRC}/README.md"
printf 'other\n' > "${WORK_SRC}/other.txt"
SEL_SPLIT='{"globals":{"exclude":[".pp/tmp/",".tox/",".venv*/","node_modules/"],"keep_env":true,"respect_gitignore":true},"units":[{"path":"/data/backup","include":null,"exclude":[]},{"path":"/data/projects","include":null,"exclude":["bigv2/"]},{"path":"/data/work/api","include":null,"exclude":[]},{"path":"/data/work/site","include":null,"exclude":["tmp/"]}]}'
v2_save 2 "$SEL_SPLIT"
v2_round
v2_check 3
SEL_MERGED="$(python3 - "$SYS_DIR" "$SEL_SPLIT" <<'PY'
import json, sys
sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
import code_vault_common as cvc
merged, code = cvc.toggle_selection(json.loads(sys.argv[2]), "/data/work/README.md", is_dir=False, on=True, root="/data")
assert code is None and merged["units"][-1] == {"path": "/data/work", "include": ["README.md", "api/", "site/"],
                                                "exclude": ["site/tmp/"]}, (code, merged)
print(json.dumps(merged, separators=(",", ":")))
PY
)"
v2_save 3 "$SEL_MERGED"
v2_round
v2_check 4
MIR_WORK="${VAULT_MNT_DESK}/data/work"
[[ -f "${MIR_WORK}/README.md" && -f "${MIR_WORK}/api/a.py" && -f "${MIR_WORK}/site/s.html" ]] \
  || { echo "FAIL: v2 merged include unit missing included items" >&2; exit 1; }
[[ ! -e "${MIR_WORK}/other.txt" && ! -e "${MIR_WORK}/site/tmp" ]] \
  || { echo "FAIL: v2 merged include unit copied an item it does not include" >&2; exit 1; }
python3 - "$V2_STATUS" <<'PY'
import json, sys
st = json.load(open(sys.argv[1]))
sizes = st["selected_sizes"]
assert sizes["/data/work/README.md"]["files"] == 1 and sizes["/data/work/README.md"]["bytes"] > 0, sizes
# decision #23: an included folder has no size in phase 1 (the page shows "—")
assert "/data/work/api" not in sizes and "/data/work/site" not in sizes, sizes
assert sizes["/data/work"]["files"] == 3, sizes
assert st["applied_selection"]["units"][-1]["path"] == "/data/work", st["applied_selection"]
assert st["vault_usage"]["quota"] > 0 and st["vault_usage"]["used"] > 0, st["vault_usage"]
PY
echo "PASS: v2 include-mode merge synced exactly the included items; sizes, applied selection and usage published"

echo "[18a/20] phase-1 folder change history: real zfs diff via code-vault-live (add, mod, del, Chinese UTF-8, sensitive, truncation, pagination)"
printf '中文内容\n' > "${PROJ_ROOT}/demo/说明 文件.md"
printf 'SECRET=1\n' > "${PROJ_ROOT}/demo/.env"
printf 'mod_for_diff\n' > "${PROJ_ROOT}/demo/app.py"
v2_round
v2_check 4
rm -f "${PROJ_ROOT}/demo/说明 文件.md"
v2_round
v2_check 4
CODE_VAULT_SNAP_CONFIG="$SNAP_CONFIG" python3 - "$SYS_DIR" <<'PY'
import json, subprocess, sys

live_bin = f"{sys.argv[1]}/code-vault-live"

def ask(req):
    proc = subprocess.run([sys.executable, "-B", live_bin, "--once", json.dumps(req)],
                          capture_output=True, text=True, check=False)
    data = json.loads(proc.stdout)
    return proc.returncode, data

rc, d1 = ask({"v": 1, "verb": "diff", "source": "desktop", "path": "/data/projects", "limit": 2})
assert rc == 0 and d1["ok"] is True and len(d1["rounds"]) == 2 and d1["has_more"] is True, d1
r_del, r_add = d1["rounds"]
assert r_del["status"] == "ok" and any(c == {"path": "demo/说明 文件.md", "op": "del", "sensitive": False} for c in r_del["changes"]), r_del
add_map = {c["path"]: c for c in r_add["changes"]}
assert add_map.get("demo/说明 文件.md") == {"path": "demo/说明 文件.md", "op": "add", "sensitive": False}, r_add
assert add_map.get("demo/.env") == {"path": "demo/.env", "op": "mod", "sensitive": True}, r_add  # demo/.env exists since the start (line 199)
assert add_map.get("demo/app.py") == {"path": "demo/app.py", "op": "mod", "sensitive": False}, r_add

# Paginate backwards with next_before to reach [17/20]'s 60-file bigv2 round (truncated=True, len==50, total>=60)
rc2, d2 = ask({"v": 1, "verb": "diff", "source": "desktop", "path": "/data/projects", "before": d1["next_before"], "limit": 10})
assert rc2 == 0 and d2["ok"] is True, d2
assert any(r["status"] == "ok" and r["truncated"] is True and len(r["changes"]) == 50 and r["total"] >= 60 for r in d2["rounds"]), d2

# Defense in depth: outside_root is refused by code-vault-live directly
rc_bad, d_bad = ask({"v": 1, "verb": "diff", "source": "desktop", "path": "/etc/shadow"})
assert rc_bad != 0 and d_bad == {"ok": False, "error": "outside_root"}, (rc_bad, d_bad)
PY
echo "PASS: real zfs diff via code-vault-live verified add/mod/del, UTF-8 escapes, sensitive flag, 50-item truncation, pagination and root boundary"

echo "[18b/20] install stopped before the host's code-vault-snap: ${BASELINE_REV} code-vault-snap with the v2 common, the container on v2; a round started anyway fails and changes nothing"
# deploy/pve/install.sh puts the host's common, the container's common and sync, and only then the host's
# code-vault-snap, with the timer stopped until all four are in place: these mixed programs cannot back up.
# tests/test_install_order_rounds.py checks each such state with fakes; this is the host one on real ZFS: a round
# started anyway (by hand) stops with an error, pulls nothing, takes no snapshot, deletes none and writes no record.
P3_SYS="${WORK_DIR}/p3_sys"
mkdir -p "$P3_SYS"
cp -a "${SYS_DIR}/." "${P3_SYS}/"
git -c safe.directory='*' -C "$PROJECT_DIR" show "${BASELINE_REV}:system/code-vault-snap" > "${P3_SYS}/code-vault-snap"
chmod 0755 "${P3_SYS}/code-vault-snap"
cmp -s "${P3_SYS}/code_vault_common.py" "${SYS_DIR}/code_vault_common.py" \
  || { echo "FAIL: P3 the host's common is not the v2 one" >&2; exit 1; }
P3_BEFORE="${WORK_DIR}/p3_snaps_before"
v2_snapshots > "$P3_BEFORE"
P3_STATUS_SUM="$(sha256sum < "$V2_STATUS")"
printf 'mixed\n' > "${PROJ_ROOT}/p3_mixed.txt"
set +e
SYS_DIR="$P3_SYS" v2_round > "${WORK_DIR}/p3_round.log" 2>&1   # snap.json's container_sync_bin is still the v2 code-vault-sync
rc_p3=$?
set -e
[[ "$rc_p3" -ne 0 ]] || { echo "FAIL: P3 ${BASELINE_REV} code-vault-snap with the v2 common should not back up: $(cat "${WORK_DIR}/p3_round.log")" >&2; exit 1; }
v2_all_kept_and_held "$P3_BEFORE"
diff -q "$P3_BEFORE" <(v2_snapshots) >/dev/null || { echo "FAIL: P3 the mixed round changed the time points" >&2; exit 1; }
[[ ! -e "${DST_DESK_PROJ}/p3_mixed.txt" ]] || { echo "FAIL: P3 the mixed round pulled files" >&2; exit 1; }
[[ "$(sha256sum < "$V2_STATUS")" == "$P3_STATUS_SUM" ]] || { echo "FAIL: P3 the mixed round wrote the page's status" >&2; exit 1; }
echo "PASS: P3 ${BASELINE_REV} code-vault-snap with the v2 common stopped (rc=${rc_p3}): nothing pulled, no snapshot added or deleted, no record"

echo "[19/20] rollback drill (rollback.sh --programs) with a computer already upgraded: its rounds fail and delete nothing; installing again backs up"
# rollback.sh --programs unmounts the snapshot automounts the page's history browsing left ([16/20]), then puts back
# the host's code-vault-snap, the container's code-vault-sync and common, the host's common (here one directory serves
# host and container) and the three snap.json keys install.sh had removed.  The computer stays upgraded (pc-sys): its
# config has no keep_* any more, which ${BASELINE_REV} refuses, so every round fails until the PVE side is installed again.
v2_automounts | while read -r _target _rest; do umount -- "$_target" || true; done  # one may expire meanwhile
[[ -z "$(v2_automounts)" ]] || { echo "FAIL: v2 snapshot automounts still present before the rollback" >&2; exit 1; }
for f in code-vault-snap code-vault-sync code_vault_common.py; do
  git -c safe.directory='*' -C "$PROJECT_DIR" show "${BASELINE_REV}:system/${f}" > "${SYS_DIR}/${f}"
done
chmod 0755 "${SYS_DIR}/code-vault-snap" "${SYS_DIR}/code-vault-sync"
chmod 0644 "${SYS_DIR}/code_vault_common.py"
python3 - "$SNAP_CONFIG" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
assert not {"keep_all_days", "keep_daily_days_floor", "report_timeout_seconds"} & set(cfg), cfg
cfg.update(keep_all_days=7, keep_daily_days_floor=30, report_timeout_seconds=30)
json.dump(cfg, open(sys.argv[1], "w"), indent=2)
PY
RB_BEFORE="${WORK_DIR}/v2_snaps_before_rollback"
v2_snapshots > "$RB_BEFORE"
RB_STATUS_SUM="$(sha256sum < "$V2_STATUS")"
printf 'after_rollback\n' > "${PROJ_ROOT}/rollback_new.txt"
set +e
v2_round > "${WORK_DIR}/rollback_round.log" 2>&1
rc_rb=$?
set -e
[[ "$rc_rb" -ne 0 ]] || { echo "FAIL: after the rollback a computer already upgraded should fail its round: $(cat "${WORK_DIR}/rollback_round.log")" >&2; exit 1; }
v2_all_kept_and_held "$RB_BEFORE"
diff -q "$RB_BEFORE" <(v2_snapshots) >/dev/null || { echo "FAIL: the round after the rollback changed the time points" >&2; exit 1; }
[[ ! -e "${DST_DESK_PROJ}/rollback_new.txt" ]] || { echo "FAIL: the round after the rollback pulled files" >&2; exit 1; }
[[ "$(sha256sum < "$V2_STATUS")" == "$RB_STATUS_SUM" ]] || { echo "FAIL: the ${BASELINE_REV} programs wrote the page's status" >&2; exit 1; }
echo "PASS: after rollback.sh --programs the upgraded computer's round failed (rc=${rc_rb}) and deleted nothing"
# Installing again (deploy/pve/install.sh): the v2 programs come back and the three snap.json keys go.
for f in code-vault-snap code-vault-sync code_vault_common.py; do
  cp "${ORIG_SYS_DIR}/${f}" "${SYS_DIR}/${f}"
done
chmod 0755 "${SYS_DIR}/code-vault-snap" "${SYS_DIR}/code-vault-sync"
chmod 0644 "${SYS_DIR}/code_vault_common.py"
python3 - "$SNAP_CONFIG" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
for k in ("keep_all_days", "keep_daily_days_floor", "report_timeout_seconds"):
    del cfg[k]
json.dump(cfg, open(sys.argv[1], "w"), indent=2)
PY
v2_round
v2_check 4
v2_all_kept_and_held "$RB_BEFORE"
[[ "$(v2_snapshots | wc -l)" -eq $(( $(wc -l < "$RB_BEFORE") + 1 )) ]] \
  || { echo "FAIL: the round after installing again did not add exactly one snapshot" >&2; exit 1; }
[[ "$(zfs list -H -t snapshot -o codevault:complete "$(v2_snapshots | tail -n 1)")" == "1" ]]
[[ -f "${DST_DESK_PROJ}/rollback_new.txt" && -f "${DST_DESK_PROJ}/p3_mixed.txt" ]] \
  || { echo "FAIL: the round after installing again did not pull the new files" >&2; exit 1; }
[[ "$(find "${DST_DESK_PROJ}/bigv2" -type f | wc -l)" -eq 60 && -f "${MIR_WORK}/README.md" ]] \
  || { echo "FAIL: the rollback and reinstall lost what v2 had backed up" >&2; exit 1; }
status_check "$STATUS_DESK" desktop backed_up "$V2_T"
echo "PASS: installing again after the rollback backed up at once (the page's selection, revision 4), with every earlier point kept and held"

echo "[19a/20] sync container auto-heal on real ZFS: stopped -> pct start; boot lock race -> succeeds; start failure -> failed report, zero snapshots deleted"
HEAL_STATE="${WORK_DIR}/ct_120_state"
HEAL_LOG="${WORK_DIR}/ct_120_calls.log"
# 1) Stopped container is auto-started and completes a real synced snapshot.
echo "stopped" > "$HEAL_STATE"
: > "$HEAL_LOG"
HEAL_BEFORE_1="${WORK_DIR}/heal_snaps_before_1"
v2_snapshots > "$HEAL_BEFORE_1"
printf 'after_heal\n' > "${PROJ_ROOT}/demo/app.py"
IT_PCT_STATE_FILE="$HEAL_STATE" IT_PCT_CT_LOG="$HEAL_LOG" CODE_VAULT_PCT_START_WAIT=0 v2_round
v2_check 4
v2_all_kept_and_held "$HEAL_BEFORE_1"
[[ "$(cat "$HEAL_STATE")" == "running" ]] || { echo "FAIL: sync container not running after auto-heal" >&2; exit 1; }
[[ "$(cat "$HEAL_LOG")" == $'status 120\nstart 120\nstatus 120' ]] \
  || { echo "FAIL: unexpected pct status/start log: $(cat "$HEAL_LOG")" >&2; exit 1; }
[[ "$(v2_snapshots | wc -l)" -eq $(( $(wc -l < "$HEAL_BEFORE_1") + 1 )) ]] \
  || { echo "FAIL: auto-heal round did not create exactly one snapshot" >&2; exit 1; }
grep -qx 'after_heal' "${DST_DESK_PROJ}/demo/app.py"

# 2) Boot-time lock race: pct start exits non-zero while PVE starts the CT; recheck sees running -> succeeds.
echo "stopped" > "$HEAL_STATE"
: > "$HEAL_LOG"
HEAL_BEFORE_2="${WORK_DIR}/heal_snaps_before_2"
v2_snapshots > "$HEAL_BEFORE_2"
printf 'after_race\n' > "${PROJ_ROOT}/demo/app.py"
IT_PCT_STATE_FILE="$HEAL_STATE" IT_PCT_CT_LOG="$HEAL_LOG" IT_PCT_START_RACE=1 CODE_VAULT_PCT_START_WAIT=0 v2_round
v2_check 4
v2_all_kept_and_held "$HEAL_BEFORE_2"
[[ "$(v2_snapshots | wc -l)" -eq $(( $(wc -l < "$HEAL_BEFORE_2") + 1 )) ]] \
  || { echo "FAIL: boot-race recovery round did not create exactly one snapshot" >&2; exit 1; }

# 3) Start failure: round exits 1, writes valid failed report with fixed code, keeps real snapshots/last_success,
#    clears prior `unreachable` last_round (no false offline), pulls nothing, deletes zero snapshots.
echo "stopped" > "$HEAL_STATE"
: > "$HEAL_LOG"
HEAL_BEFORE_3="${WORK_DIR}/heal_snaps_before_3"
v2_snapshots > "$HEAL_BEFORE_3"
HEAL_LAST_OK="$(python3 - "$V2_STATUS" <<'PY'
import json, sys
st = json.load(open(sys.argv[1]))
last_ok = st["report"]["last_success"]
assert last_ok, st["report"]
st["last_round"] = {"at": last_ok, "outcome": "unreachable"}
json.dump(st, open(sys.argv[1], "w"), indent=2)
print(last_ok)
PY
)"
HEAL_SNAP_CNT="$(wc -l < "$HEAL_BEFORE_3")"
printf 'must_not_pull\n' > "${PROJ_ROOT}/demo/app.py"
set +e
IT_PCT_STATE_FILE="$HEAL_STATE" IT_PCT_CT_LOG="$HEAL_LOG" IT_PCT_START_FAIL=1 CODE_VAULT_PCT_START_WAIT=0 \
  v2_round > "${WORK_DIR}/heal_fail.log" 2>&1
rc_hf=$?
set -e
[[ "$rc_hf" -eq 1 ]] || { echo "FAIL: pct start failure expected rc=1, got ${rc_hf}: $(cat "${WORK_DIR}/heal_fail.log")" >&2; exit 1; }
v2_all_kept_and_held "$HEAL_BEFORE_3"
diff -q "$HEAL_BEFORE_3" <(v2_snapshots) >/dev/null || { echo "FAIL: start failure changed snapshots" >&2; exit 1; }
grep -qx 'after_race' "${DST_DESK_PROJ}/demo/app.py" || { echo "FAIL: start failure pulled files" >&2; exit 1; }
python3 - "$SYS_DIR" "$V2_STATUS" "$HEAL_LAST_OK" "$HEAL_SNAP_CNT" <<'PY'
import json, sys
sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
import code_vault_common as cvc
st = json.load(open(sys.argv[2]))
assert st["last_round"]["outcome"] == "failed", st
rep, err = cvc.validate_vault_report(st.get("report"), expected_source="desktop")
assert err is None and rep is not None, (err, st.get("report"))
assert rep["status"] == "failed" and rep["ok"] is False, rep
assert rep["errors"] == ["sync container could not be started (pct start 120): sync_container_down"], rep
assert rep["last_success"] == sys.argv[3], (rep["last_success"], sys.argv[3])
assert len(rep["snapshots"]) == int(sys.argv[4]), (len(rep["snapshots"]), sys.argv[4])
PY
echo "PASS: sync container auto-heal verified on real ZFS (stopped -> started, boot lock race -> recovered, start failure -> failed report with real snapshots, clears unreachable, all snapshots/holds intact)"

echo "[20/20] Real ZFS remove/archive (active snapshot automount -> archive mountpoint=none readonly=on + holds kept), same-name rejoin from empty dataset, and same-day -2 archive"
# Seed web metadata for laptop so we verify every web file and the host state file move into the archive dir.
mkdir -p "${WEB_DIR}/sources" "${WEB_DIR}/config"
printf '{"root":"/home/alice","host":"laptop.it","port":2222}\n' > "${WEB_DIR}/sources/laptop.json"
printf '{"schema":1,"dirs":["/home/alice/code"],"exclude":[],"dir_excludes":{},"updated_at":"2026-12-18T00:00:00Z"}\n' > "${WEB_DIR}/config/laptop.json"
ENROLL_CFG="${WORK_DIR}/etc-host/enroll.json"
printf '{"quota":"60M"}\n' > "$ENROLL_CFG"

# Trigger a real ZFS snapshot automount under laptop's mirror root before archiving.
LAP_PRE_SNAPS="${WORK_DIR}/lap_snaps_pre_archive"
zfs list -H -t snapshot -o name,guid -s createtxg -d 1 "${VAULT_POOL}/sources/laptop" > "$LAP_PRE_SNAPS"
[[ "$(wc -l < "$LAP_PRE_SNAPS")" -ge 2 ]] || { echo "FAIL: expected >=2 laptop snapshots before archive" >&2; exit 1; }
LAP_SNAP_LAST="$(tail -n 1 "$LAP_PRE_SNAPS" | cut -f1)"
LAP_SNAP_SHORT="${LAP_SNAP_LAST##*@}"
ls "${VAULT_MNT_LAP}/.zfs/snapshot/${LAP_SNAP_SHORT}/home/alice/code/laptop_app.py" >/dev/null
findmnt -rn -o TARGET,SOURCE,FSTYPE | awk -v t="${VAULT_MNT_LAP}/.zfs/snapshot/${LAP_SNAP_SHORT}" \
  -v s="${LAP_SNAP_LAST}" '$1 == t && $2 == s && $3 == "zfs" { found=1 } END { exit !found }' \
  || { echo "FAIL: laptop snapshot automount not present before archive" >&2; exit 1; }

# Lightweight pct shim for code-vault-intake (real zfs, real findmnt, real umount are used directly!).
FAKE_INTAKE_PCT="${WORK_DIR}/bin/fake-intake-pct"
cat > "$FAKE_INTAKE_PCT" <<EOF
#!/usr/bin/python3
import os, sys

pct_conf = "${PCT_CONF}"
sync_cfg = "${SYNC_CONFIG}"
keys_root = "${WORK_DIR}/ct/keys"
state_root = "${WORK_DIR}/ct/state"
a = sys.argv[1:]
if a[0] == "status":
    sys.stdout.write("status: running\\n")
elif a[0] == "config":
    sys.stdout.write(open(pct_conf, encoding="utf-8").read())
elif a[0] == "set":
    lines = open(pct_conf, encoding="utf-8").read().splitlines(True)
    if a[2] == "--delete":
        prefix = f"{a[3]}:"
        lines = [ln for ln in lines if not ln.startswith(prefix)]
    else:
        lines.append(f"{a[2][1:]}: {a[3]}\\n")
    open(pct_conf, "w", encoding="utf-8").write("".join(lines))
elif a[0] == "reboot":
    pass
elif a[0] == "exec":
    verb, rest = a[8], a[9:]
    if verb == "read-sync":
        sys.stdout.write(open(sync_cfg, encoding="utf-8").read())
    elif verb == "write-sync":
        open(sync_cfg, "w", encoding="utf-8").write(sys.stdin.read())
    elif verb == "remove-user":
        name = rest[0]
        kdir = os.path.join(keys_root, name)
        if os.path.isdir(kdir):
            for f in os.listdir(kdir):
                os.unlink(os.path.join(kdir, f))
        sfile = os.path.join(state_root, name, "sync-state.json")
        if os.path.exists(sfile):
            os.unlink(sfile)
    elif verb in ("user", "pubkeys"):
        name = rest[0]
        sys.stdout.write(
            f"ssh-ed25519 {'P' * 68} code-vault-pull:{name}@ct\\n"
            f"ssh-ed25519 {'R' * 68} code-vault-report:{name}@ct\\n"
        )
    elif verb == "write-known-hosts":
        kdir = os.path.join(keys_root, rest[0])
        os.makedirs(kdir, exist_ok=True)
        open(os.path.join(kdir, "known_hosts"), "w", encoding="utf-8").write(sys.stdin.read())
    elif verb == "read-known-hosts":
        kh = os.path.join(keys_root, rest[0], "known_hosts")
        if os.path.isfile(kh):
            sys.stdout.write(open(kh, encoding="utf-8").read())
    elif verb == "browse-user":
        sys.stdout.write("ok\\n")
    elif verb == "ip":
        sys.stdout.write("192.0.2.50\\n")
    else:
        sys.exit(2)
else:
    sys.exit(2)
EOF
chmod 0755 "$FAKE_INTAKE_PCT"

ARCH_T="$V2_T"
ARCH1_JSON="$(env CODE_VAULT_SNAP_CONFIG="$SNAP_CONFIG" CODE_VAULT_SNAP_LOCK="$HOST_LOCK" \
  CODE_VAULT_ENROLL_CONFIG="$ENROLL_CFG" CODE_VAULT_NOW="$ARCH_T" \
  PCT_BIN="$FAKE_INTAKE_PCT" LOGGER_BIN=/bin/true SYSTEMCTL_BIN=/bin/true \
  python3 "${SYS_DIR}/code-vault-intake" remove --name laptop --json)"
read -r ARCH1_DS ARCH1_DIR < <(python3 - "$ARCH1_JSON" "${VAULT_POOL}/archive/laptop-" "${WORK_DIR}/archive/laptop-" <<'PY'
import json, sys
res = json.loads(sys.argv[1])
assert res["ok"] is True and res["name"] == "laptop", res
assert res["archived_dataset"].startswith(sys.argv[2]), res
assert res["archive_dir"].startswith(sys.argv[3]), res
print(res["archived_dataset"], res["archive_dir"])
PY
)

# Verify ZFS archive properties, zero remaining live dataset, zero snapshot automounts, and EVERY snapshot + GUID + hold intact!
if zfs list -H -o name "${VAULT_POOL}/sources/laptop" >/dev/null 2>&1; then
  echo "FAIL: ${VAULT_POOL}/sources/laptop still exists after archive" >&2; exit 1
fi
[[ "$(zfs get -H -o value mountpoint "$ARCH1_DS")" == "none" ]] || { echo "FAIL: archive mountpoint not none" >&2; exit 1; }
[[ "$(zfs get -H -o value readonly "$ARCH1_DS")" == "on" ]] || { echo "FAIL: archive readonly not on" >&2; exit 1; }
[[ "$(zfs get -H -o value mounted "$ARCH1_DS")" == "no" ]] || { echo "FAIL: archive dataset still mounted" >&2; exit 1; }
if findmnt -rn -o TARGET | grep -q "^${VAULT_MNT_LAP}/.zfs/snapshot/"; then
  echo "FAIL: snapshot automount remained after archive" >&2; exit 1
fi
while IFS=$'\t' read -r _orig_snap _orig_guid; do
  _short="${_orig_snap##*@}"
  _arch_snap="${ARCH1_DS}@${_short}"
  _arch_guid="$(zfs list -H -t snapshot -o guid "$_arch_snap")"
  [[ "$_arch_guid" == "$_orig_guid" ]] || { echo "FAIL: snapshot GUID changed for ${_arch_snap}: ${_arch_guid} != ${_orig_guid}" >&2; exit 1; }
  zfs holds -H "$_arch_snap" | awk -F'\t' '$2 == "vault" { found=1 } END { exit !found }' \
    || { echo "FAIL: archived snapshot ${_arch_snap} lost its real vault hold!" >&2; exit 1; }
done < "$LAP_PRE_SNAPS"

# Verify snap.json, sync.json, pct conf, moved metadata files, archive.json, and rc=3 on repeat remove.
python3 - "$SNAP_CONFIG" "$SYNC_CONFIG" "$PCT_CONF" "$WEB_DIR" "$HOST_STATE_DIR" "$ARCH1_DIR" "$ARCH1_DS" <<'PY'
import json, os, sys
snap_p, sync_p, pct_p, web_d, host_d, arch_d, arch_ds = sys.argv[1:]
snap = json.load(open(snap_p))
sync = json.load(open(sync_p))
pct = open(pct_p).read()
assert "laptop" not in snap["sources"] and "desktop" in snap["sources"], snap["sources"]
assert [s["name"] for s in sync["sources"]] == ["desktop"], sync["sources"]
assert "mp1:" not in pct and "mp0:" in pct, pct
for kind in ("sources", "config", "status"):
    assert not os.path.exists(os.path.join(web_d, kind, "laptop.json")), kind
    assert os.path.isfile(os.path.join(arch_d, "web", kind, "laptop.json")), kind
assert not os.path.exists(os.path.join(host_d, "laptop.json"))
assert os.path.isfile(os.path.join(arch_d, "host", "laptop.json"))
meta = json.load(open(os.path.join(arch_d, "archive.json")))
assert meta["status"] == "archived" and meta["archived_dataset"] == arch_ds, meta
PY
set +e
env CODE_VAULT_SNAP_CONFIG="$SNAP_CONFIG" CODE_VAULT_SNAP_LOCK="$HOST_LOCK" \
  CODE_VAULT_NOW="$V2_T" PCT_BIN="$FAKE_INTAKE_PCT" LOGGER_BIN=/bin/true SYSTEMCTL_BIN=/bin/true \
  python3 "${SYS_DIR}/code-vault-intake" remove --name laptop --json >/dev/null 2>&1
rc_repeat=$?
set -e
[[ "$rc_repeat" -eq 3 ]] || { echo "FAIL: repeat remove should exit 3, got ${rc_repeat}" >&2; exit 1; }

# Desktop keeps backing up normally after laptop is removed.
v2_round
v2_check 4

# Re-enroll laptop with the SAME NAME through real code-vault-intake: starts from a brand-new empty dataset.
REJOIN_ID="9001-0000000000000001"
python3 - "${WEB_DIR}/queue/${REJOIN_ID}.json" "$REJOIN_ID" <<'PY'
import json, sys
req = {
    "kind": "join", "id": sys.argv[2], "join_id": sys.argv[2],
    "name": "laptop", "root": "/home/alice", "host": "192.0.2.22", "port": 2222,
    "host_keys": ["ssh-ed25519 " + "A" * 68],
}
json.dump(req, open(sys.argv[1], "w"), separators=(",", ":"))
PY
env CODE_VAULT_SNAP_CONFIG="$SNAP_CONFIG" CODE_VAULT_SNAP_LOCK="$HOST_LOCK" \
  CODE_VAULT_ENROLL_CONFIG="$ENROLL_CFG" CODE_VAULT_NOW="$V2_T" \
  PCT_BIN="$FAKE_INTAKE_PCT" LOGGER_BIN=/bin/true SYSTEMCTL_BIN=/bin/true \
  python3 "${SYS_DIR}/code-vault-intake"
NEW_LAP_UID="$(python3 - "${WEB_DIR}/join/${REJOIN_ID}.json" "$SNAP_CONFIG" <<'PY'
import json, sys
res = json.load(open(sys.argv[1]))
assert res["state"] == "ready" and res["adopted"] is False, res
snap = json.load(open(sys.argv[2]))
assert "laptop" in snap["sources"], snap["sources"]
print(snap["sources"]["laptop"]["host_uid"])
PY
)"
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/laptop" | wc -l)" -eq 0 ]] \
  || { echo "FAIL: re-enrolled laptop dataset must start empty" >&2; exit 1; }

# Select /home/alice/code on the re-enrolled laptop and run a real sync + snapshot round.
SEL_LAP_ID="9002-0000000000000002"
python3 - "${WEB_DIR}/queue/${SEL_LAP_ID}.json" "$SEL_LAP_ID" <<'PY'
import json, sys
req = {
    "kind": "selection", "id": sys.argv[2], "source": "laptop", "base_revision": 0,
    "selection": {
        "globals": {"exclude": [".pp/tmp/", "node_modules/"], "keep_env": True, "respect_gitignore": True},
        "units": [{"path": "/home/alice/code", "include": None, "exclude": []}],
    },
}
json.dump(req, open(sys.argv[1], "w"), separators=(",", ":"))
PY
env CODE_VAULT_SNAP_CONFIG="$SNAP_CONFIG" CODE_VAULT_SNAP_LOCK="$HOST_LOCK" \
  CODE_VAULT_NOW="$V2_T" PCT_BIN="$FAKE_INTAKE_PCT" LOGGER_BIN=/bin/true SYSTEMCTL_BIN=/bin/true \
  python3 "${SYS_DIR}/code-vault-intake"
python3 - "${WEB_DIR}/result/${SEL_LAP_ID}.json" <<'PY'
import json, sys
res = json.load(open(sys.argv[1]))
assert res.get("ok") is True and res.get("revision") == 1, res
PY
chmod 0755 "/${VAULT_POOL}" "/${VAULT_POOL}/sources"
chown "${NEW_LAP_UID}:${NEW_LAP_UID}" "${WORK_DIR}/ct/state/laptop"
V2_T="$(( V2_T + 1800 ))"
V2_BOOT="$(( V2_BOOT + 1800 ))"
IT_MIRROR_BASE_OVERRIDE="/${VAULT_POOL}/sources" IT_LAP_UID_OVERRIDE="$NEW_LAP_UID" \
  run_snap_subcmd "$V2_T" "$V2_BOOT" run --source laptop
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/laptop" | wc -l)" -eq 1 ]] \
  || { echo "FAIL: re-enrolled laptop did not create 1 new snapshot" >&2; exit 1; }
LAP_NEW_SNAP="$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/sources/laptop")"

# Second remove on the SAME UTC day (same ARCH_T) gets the -2 suffix; both archives keep mountpoint=none, readonly=on, holds.
ARCH2_JSON="$(env CODE_VAULT_SNAP_CONFIG="$SNAP_CONFIG" CODE_VAULT_SNAP_LOCK="$HOST_LOCK" \
  CODE_VAULT_ENROLL_CONFIG="$ENROLL_CFG" CODE_VAULT_NOW="$ARCH_T" \
  PCT_BIN="$FAKE_INTAKE_PCT" LOGGER_BIN=/bin/true SYSTEMCTL_BIN=/bin/true \
  python3 "${SYS_DIR}/code-vault-intake" remove --name laptop --json)"
ARCH2_DS="$(python3 - "$ARCH2_JSON" "$ARCH1_DS" <<'PY'
import json, sys
res = json.loads(sys.argv[1])
assert res["ok"] is True and res["archived_dataset"] == f"{sys.argv[2]}-2", res
print(res["archived_dataset"])
PY
)"
[[ "$(zfs get -H -o value mountpoint "$ARCH2_DS")" == "none" ]]
[[ "$(zfs get -H -o value readonly "$ARCH2_DS")" == "on" ]]
[[ "$(zfs get -H -o value mounted "$ARCH2_DS")" == "no" ]]
zfs holds -H "${ARCH2_DS}@${LAP_NEW_SNAP##*@}" | awk -F'\t' '$2 == "vault" { found=1 } END { exit !found }' \
  || { echo "FAIL: second archive snapshot lost its real vault hold!" >&2; exit 1; }
# First archive still intact.
[[ "$(zfs list -H -t snapshot -o name -d 1 "$ARCH1_DS" | wc -l)" -eq "$(wc -l < "$LAP_PRE_SNAPS")" ]]
echo "PASS: real ZFS archive unmounted automounts, kept every snapshot+GUID+hold under ${ARCH1_DS} (mountpoint=none, readonly=on), allowed same-name rejoin from empty dataset, and suffixed same-day second archive as ${ARCH2_DS}"
