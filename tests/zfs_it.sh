#!/usr/bin/env bash
# Real OpenZFS + real findmnt + real rsync + real rrsync integration drill using temporary file-backed pools.
# Pool names strictly start with `snapui-it-` and backing files live under `/var/tmp/snapui-it/`.
# Run as root by supervisor: `sudo bash tests/zfs_it.sh`
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: tests/zfs_it.sh must be run as root (sudo bash tests/zfs_it.sh)" >&2
  exit 1
fi

for bin in zfs zpool findmnt rsync rrsync python3 truncate setpriv; do
  command -v "$bin" >/dev/null 2>&1 || { echo "ERROR: missing required command: $bin" >&2; exit 1; }
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
SYS_DIR="${PROJECT_DIR}/system"

RUN_ID="$(date +%s)-$$"
SRC_POOL="snapui-it-src-${RUN_ID}"
VAULT_POOL="snapui-it-vault-${RUN_ID}"
WORK_DIR="/var/tmp/snapui-it/run-${RUN_ID}"
RUN_AS_USER="nobody"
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
    echo "=== ALL REAL-ZFS + REAL-RSYNC INTEGRATION CHECKS PASSED ==="
  else
    echo "=== INTEGRATION DRILL FAILED (rc=${rc}) ===" >&2
  fi
  exit "$rc"
}
trap cleanup EXIT

mkdir -p /var/tmp/snapui-it
chmod 0755 /var/tmp/snapui-it
mkdir -p "${WORK_DIR}/mnt-src" "${WORK_DIR}/mnt-vault" "${WORK_DIR}/etc-src" "${WORK_DIR}/var/vault" "${WORK_DIR}/var/pve" "${WORK_DIR}/etc-pve" "${WORK_DIR}/bin"
chmod 0755 "${WORK_DIR}" "${WORK_DIR}/mnt-src" "${WORK_DIR}/mnt-vault" "${WORK_DIR}/bin" "${WORK_DIR}/etc-src"

truncate -s 128M "${WORK_DIR}/src.img" "${WORK_DIR}/vault.img"

echo "[1/9] Creating temporary file-backed ZFS pools: ${SRC_POOL}, ${VAULT_POOL}"
zpool create -f -o ashift=12 -R "${WORK_DIR}/mnt-src" "$SRC_POOL" "${WORK_DIR}/src.img"
zfs create -o mountpoint=/data "${SRC_POOL}/data"
zfs create -o mountpoint=/home "${SRC_POOL}/home"
zfs create -o mountpoint=/alt "${SRC_POOL}/alt"
mkdir -p "${WORK_DIR}/mnt-src/data/projects/demo/vendor" \
         "${WORK_DIR}/mnt-src/data/projects/demo/build" \
         "${WORK_DIR}/mnt-src/data/projects/demo/node_modules/pkg" \
         "${WORK_DIR}/mnt-src/data/projects/demo/.pp/tmp" \
         "${WORK_DIR}/mnt-src/data/dir_b" \
         "${WORK_DIR}/mnt-src/home/spp" \
         "${WORK_DIR}/mnt-src/alt/sub"
chmod -R a+rX "${WORK_DIR}/mnt-src"

zpool create -f -o ashift=12 -O compression=lz4 -O mountpoint=none "$VAULT_POOL" "${WORK_DIR}/vault.img"
VAULT_MNT="${WORK_DIR}/mnt-vault/desktop-code"
zfs create -o mountpoint="${VAULT_MNT}" -o quota=100M "${VAULT_POOL}/desktop-code"
chown "${RUN_AS_USER}:${RUN_AS_GROUP}" "${VAULT_MNT}"
chmod 0755 "${VAULT_MNT}"

SRC_CONFIG="${WORK_DIR}/etc-src/config.json"
SRC_STATUS="${WORK_DIR}/var/status.json"
SRC_REPORT="${WORK_DIR}/var/vault/vault.json"
PVE_CONFIG="${WORK_DIR}/etc-pve/config.json"
PVE_STATE="${WORK_DIR}/var/pve/state.json"
PVE_LOCK="${WORK_DIR}/var/pve/pull.lock"

cat > "$SRC_CONFIG" <<EOF
{
  "dirs": ["${WORK_DIR}/mnt-src/data"],
  "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
  "retired": {},
  "vault": {
    "dirs": ["/data/projects"],
    "exclude": [".pp/tmp/", "node_modules/", ".venv*/"],
    "keep_env": true,
    "respect_gitignore": true,
    "every_minutes": 20,
    "keep_last": 1,
    "keep_daily_days": 7
  }
}
EOF
chmod 0644 "$SRC_CONFIG"

echo "[2/9] Testing zfs-autosnap-admin (local + vault /data/ scope + vault-replace-dir + P1-3 overlap + exclude rules)"
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" ZFS_AUTOSNAP_STATUS="$SRC_STATUS" \
  "${SYS_DIR}/zfs-autosnap-admin" add-dir "${WORK_DIR}/mnt-src/home/spp" >/dev/null
[[ -f "${SRC_CONFIG}.bak" ]] || { echo "FAIL: config.json.bak missing" >&2; exit 1; }

PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" set-keep hourly 2 >/dev/null
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" vault-add-exclude ".tox/" >/dev/null
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" vault-add-dir /data/tmp_vault >/dev/null
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" vault-replace-dir /data/tmp_vault /data/dir_b >/dev/null
if PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" vault-replace-dir /data/dir_b /etc >/dev/null 2>&1; then
  echo "FAIL: admin should reject vault-replace-dir outside /data/" >&2; exit 1
fi
python3 - "$SRC_CONFIG" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
assert cfg["vault"]["dirs"] == ["/data/projects", "/data/dir_b"], cfg["vault"]["dirs"]
PY

if PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" add-dir /tmp >/dev/null 2>&1; then
  echo "FAIL: admin should reject non-ZFS /tmp" >&2; exit 1
fi
if PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" vault-add-dir /home/spp >/dev/null 2>&1; then
  echo "FAIL: admin should reject vault dir outside /data/" >&2; exit 1
fi
if PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" vault-add-dir /data/projects/demo >/dev/null 2>&1; then
  echo "FAIL: admin should reject overlapping child vault dir" >&2; exit 1
fi
if PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" vault-add-exclude "+ .env" >/dev/null 2>&1; then
  echo "FAIL: admin should reject illegal exclude '+ .env'" >&2; exit 1
fi
echo "PASS: zfs-autosnap-admin"

echo "[3/9] Testing zfs-autosnap migration, holds, createtxg, P1-5 unmount guard, P1-6 clock rollback"
zfs snapshot "${SRC_POOL}/data@auto-hourly-20261201-0000"
sleep 1
ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" ZFS_AUTOSNAP_STATUS="$SRC_STATUS" \
  "${SYS_DIR}/zfs-autosnap" hourly

zfs holds -H "${SRC_POOL}/data@auto-hourly-20261201-0000" | grep -q $'\tautosnap\t' \
  || { echo "FAIL: migration did not hold pre-existing snapshot" >&2; exit 1; }

# P1-6: clock rollback must skip all cleanup and exit non-zero.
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

# P1-5: temporarily unmount home dataset -> must fail and delete ZERO snapshots.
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
echo "PASS: zfs-autosnap"

echo "[4/9] Testing zfs-autosnap-admin replace-dir (atomic rejection + cross-dataset retirement via trusted map)"
if PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" ZFS_AUTOSNAP_STATUS="$SRC_STATUS" \
  "${SYS_DIR}/zfs-autosnap-admin" replace-dir "${WORK_DIR}/mnt-src/home/spp" /tmp >/dev/null 2>&1; then
  echo "FAIL: replace-dir should reject non-ZFS /tmp" >&2; exit 1
fi
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" ZFS_AUTOSNAP_STATUS="$SRC_STATUS" \
  "${SYS_DIR}/zfs-autosnap-admin" replace-dir "${WORK_DIR}/mnt-src/home/spp" "${WORK_DIR}/mnt-src/alt/sub" >/dev/null
python3 - "$SRC_CONFIG" "${WORK_DIR}/mnt-src/data" "${WORK_DIR}/mnt-src/alt/sub" "${SRC_POOL}/home" "${SRC_POOL}/alt" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
data_dir, alt_dir, home_ds, alt_ds = sys.argv[2:6]
assert cfg["dirs"] == [data_dir, alt_dir], cfg["dirs"]
assert home_ds in cfg["retired"], cfg["retired"]
assert cfg["dir_datasets"].get(alt_dir) == alt_ds, cfg.get("dir_datasets")
PY
echo "PASS: replace-dir"

echo "[5/9] Testing zfs-vault-agent (config, report, and disallowed command rejection)"
SSH_ORIGINAL_COMMAND="config" ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" ZFS_VAULT_REPORT="$SRC_REPORT" \
  "${SYS_DIR}/zfs-vault-agent" | python3 -c 'import json, sys; d = json.load(sys.stdin); assert d["dirs"] == ["/data/projects", "/data/dir_b"]'

printf '{"ok": true}\n' | SSH_ORIGINAL_COMMAND="report" ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  ZFS_VAULT_REPORT="$SRC_REPORT" "${SYS_DIR}/zfs-vault-agent"
[[ -f "$SRC_REPORT" ]]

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

echo "[6/9] Setting up local rrsync -ro <test-pool-data> wrapper and seeding code files in projects + dir_b"
DEMO="${WORK_DIR}/mnt-src/data/projects/demo"
DIR_B="${WORK_DIR}/mnt-src/data/dir_b"
printf '*.log\n.env\n' > "${DEMO}/.gitignore"
printf 'print("hello")\n' > "${DEMO}/app.py"
printf 'package vendor\n' > "${DEMO}/vendor/lib.go"
printf 'all:\n' > "${DEMO}/build/Makefile"
printf 'SECRET=1\n' > "${DEMO}/.env"
printf 'ignore me\n' > "${DEMO}/debug.log"
printf 'exclude me\n' > "${DEMO}/node_modules/pkg/index.js"
printf 'exclude me\n' > "${DEMO}/.pp/tmp/scratch.txt"
for i in $(seq -w 1 35); do
  printf 'mod=%s\n' "$i" > "${DEMO}/mod_${i}.py"
done
for i in $(seq -w 01 05); do
  printf 'b=%s\n' "$i" > "${DIR_B}/b_${i}.py"
done
chmod -R a+rX "${WORK_DIR}/mnt-src"

# Fake lvs stub because desktop host does not have PVE LVM thinpool pve/data.
FAKE_LVS="${WORK_DIR}/bin/fake-lvs"
cat > "$FAKE_LVS" <<'EOF'
#!/usr/bin/env bash
echo "  20.00  10.00"
EOF
chmod 0755 "$FAKE_LVS"

# Local SSH wrapper: zfsbackup@ -> real zfs-vault-agent; root@ -> real rrsync -ro <test_pool_data>.
LOCAL_SSH="${WORK_DIR}/bin/local-ssh"
cat > "$LOCAL_SSH" <<EOF
#!/usr/bin/python3
import os, subprocess, sys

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
    sys.exit(subprocess.run(["${SYS_DIR}/zfs-vault-agent"], env=env, check=False).returncode)

fail_dir = os.environ.get("IT_FAIL_DIR", "")
if fail_dir and fail_dir in env["SSH_ORIGINAL_COMMAND"]:
    print(f"local-ssh: simulated failure for {fail_dir}", file=sys.stderr)
    sys.exit(255)

sys.exit(subprocess.run(["/usr/bin/rrsync", "-ro", "${WORK_DIR}/mnt-src/data"], env=env, check=False).returncode)
EOF
chmod 0755 "$LOCAL_SSH"

cat > "$PVE_CONFIG" <<EOF
{
  "source": "root@127.0.0.1",
  "pull_key": "/dev/null",
  "report_target": "zfsbackup@127.0.0.1",
  "report_key": "/dev/null",
  "dataset": "${VAULT_POOL}/desktop-code",
  "mountpoint": "${VAULT_MNT}",
  "run_as": "${RUN_AS_USER}",
  "thinpool": "pve/data",
  "thinpool_stop_percent": 90,
  "floor_days": 7,
  "anchor_days": 30,
  "delete_alert_min": 20,
  "delete_alert_ratio": 0.10,
  "rsync_timeout": 60,
  "max_delete_ratio": 0.2,
  "pool_stop_percent": 95
}
EOF

echo "[7/9] Running code-vault-pull normal run (real findmnt, zfs get, setpriv, rsync, rrsync -ro data, zfs-vault-agent)"
T_NOW="$(date +%s)"
SSH_BIN="$LOCAL_SSH" LVS_BIN="$FAKE_LVS" CODE_VAULT_CONFIG="$PVE_CONFIG" \
  CODE_VAULT_STATE="$PVE_STATE" CODE_VAULT_LOCK="$PVE_LOCK" CODE_VAULT_NOW="$T_NOW" \
  "${SYS_DIR}/code-vault-pull"

DST_DEMO="${VAULT_MNT}/data/projects/demo"
[[ -f "${DST_DEMO}/app.py" ]]
[[ -f "${DST_DEMO}/vendor/lib.go" ]]
[[ -f "${DST_DEMO}/build/Makefile" ]]
[[ -f "${DST_DEMO}/.env" ]]
[[ -f "${VAULT_MNT}/data/dir_b/b_01.py" ]]
[[ ! -e "${DST_DEMO}/debug.log" ]]
[[ ! -e "${DST_DEMO}/node_modules" ]]
[[ ! -e "${DST_DEMO}/.pp/tmp" ]]

SNAP1="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/desktop-code" | tail -n 1)"
SNAP1_SHORT="${SNAP1#*@}"
zfs holds -H "$SNAP1" | grep -q $'\tvault\t' \
  || { echo "FAIL: PVE snapshot missing vault hold" >&2; exit 1; }

python3 - "$SRC_REPORT" <<'PY'
import json, sys
rep = json.load(open(sys.argv[1]))
assert rep["ok"] is True, rep
assert rep["dataset_quota"] > 0, rep
assert len(rep["snapshots"]) == 1, rep
assert rep["effective_config"]["anchor_days"] == 30, rep
PY
echo "PASS: code-vault-pull normal sync + snapshot + hold + report (${SNAP1})"

echo "[8/9] Testing P0-1 two-round scenario on real ZFS (Round 1: projects anomaly + dir_b error; Round 2: normal keep_last=1 -> SNAP1 survives)"
for i in $(seq -w 1 30); do
  rm -f "${DEMO}/mod_${i}.py"
  printf 'replacement=%s\n' "$i" > "${DEMO}/new_${i}.py"
done
chmod -R a+rX "${WORK_DIR}/mnt-src"
sleep 1

# Round 1: projects deletes 30 & adds 30 (rsync rc=0, deleted_files=30>20) while dir_b fails via IT_FAIL_DIR!
set +e
IT_FAIL_DIR="/dir_b/" SSH_BIN="$LOCAL_SSH" LVS_BIN="$FAKE_LVS" CODE_VAULT_CONFIG="$PVE_CONFIG" \
  CODE_VAULT_STATE="$PVE_STATE" CODE_VAULT_LOCK="$PVE_LOCK" CODE_VAULT_NOW="$(( T_NOW + 1800 ))" \
  "${SYS_DIR}/code-vault-pull"
rc_anom=$?
set -e
[[ "$rc_anom" -ne 0 ]] || { echo "FAIL: anomaly+dir_b-error round must exit non-zero" >&2; exit 1; }

# SNAP1 must STILL exist (only 1 snapshot since dir_b failed) and ALREADY hold vault-anchor!
SNAP_CNT_R1="$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/desktop-code" | wc -l)"
[[ "$SNAP_CNT_R1" -eq 1 ]] || { echo "FAIL: expected 1 snapshot after Round 1 hard error, got ${SNAP_CNT_R1}" >&2; exit 1; }
zfs list -H -t snapshot -o name "$SNAP1" >/dev/null
zfs holds -H "$SNAP1" | grep -q $'\tvault\t'
zfs holds -H "$SNAP1" | grep -q $'\tvault-anchor\t' \
  || { echo "FAIL: SNAP1 missing immediate vault-anchor hold after Round 1 anomaly+dir_b error" >&2; exit 1; }

python3 - "$SRC_REPORT" "$SNAP1_SHORT" <<'PY'
import json, sys
rep = json.load(open(sys.argv[1]))
s1 = sys.argv[2]
assert rep["ok"] is False, rep
assert rep["pending_anchor"] is None, rep
assert any(f"检测到大规模删除，已锁定 {s1} 保留 30 天" in w for w in rep["warnings"]), rep["warnings"]
assert s1 in rep["anchors"], rep
PY

# Round 2: dir_b recovers, projects has 0 deletions, keep_last=1 -> takes SNAP2 while SNAP1 stays locked & alive!
sleep 1
SSH_BIN="$LOCAL_SSH" LVS_BIN="$FAKE_LVS" CODE_VAULT_CONFIG="$PVE_CONFIG" \
  CODE_VAULT_STATE="$PVE_STATE" CODE_VAULT_LOCK="$PVE_LOCK" CODE_VAULT_NOW="$(( T_NOW + 3600 ))" \
  "${SYS_DIR}/code-vault-pull"

SNAP_CNT_R2="$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/desktop-code" | wc -l)"
[[ "$SNAP_CNT_R2" -eq 2 ]] || { echo "FAIL: expected 2 snapshots after Round 2 (SNAP1 anchored + SNAP2), got ${SNAP_CNT_R2}" >&2; exit 1; }
zfs list -H -t snapshot -o name "$SNAP1" >/dev/null
zfs holds -H "$SNAP1" | grep -q $'\tvault-anchor\t' \
  || { echo "FAIL: SNAP1 lost vault-anchor hold in Round 2" >&2; exit 1; }
echo "PASS: P0-1 two-round scenario locked and preserved ${SNAP1} with vault-anchor"

echo "[9/9] Testing anchor expiry (>30 days) releases vault-anchor and resumes normal cleanup"
sleep 1

SSH_BIN="$LOCAL_SSH" LVS_BIN="$FAKE_LVS" CODE_VAULT_CONFIG="$PVE_CONFIG" \
  CODE_VAULT_STATE="$PVE_STATE" CODE_VAULT_LOCK="$PVE_LOCK" \
  CODE_VAULT_NOW="$(( T_NOW + 32 * 86400 ))" \
  "${SYS_DIR}/code-vault-pull"

if zfs list -H -t snapshot -o name "$SNAP1" >/dev/null 2>&1; then
  echo "FAIL: expired anchor snapshot ${SNAP1} should have been cleaned up after 32 days" >&2
  exit 1
fi
REMAIN_CNT="$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/desktop-code" | wc -l)"
[[ "$REMAIN_CNT" -eq 1 ]] || { echo "FAIL: expected 1 snapshot remaining (keep_last=1), got ${REMAIN_CNT}" >&2; exit 1; }
echo "PASS: anchor expiry + retention cleanup on real ZFS"
