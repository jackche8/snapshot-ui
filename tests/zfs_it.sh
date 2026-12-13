#!/usr/bin/env bash
# Real OpenZFS integration drill using temporary file-backed pools.
# Pool names strictly start with `snapui-it-` and backing files live under `/var/tmp/snapui-it/`.
# Run as root by supervisor: `sudo bash tests/zfs_it.sh`
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: tests/zfs_it.sh must be run as root (sudo bash tests/zfs_it.sh)" >&2
  exit 1
fi

for bin in zfs zpool python3 truncate; do
  command -v "$bin" >/dev/null 2>&1 || { echo "ERROR: missing required command: $bin" >&2; exit 1; }
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
SYS_DIR="${PROJECT_DIR}/system"

RUN_ID="$(date +%s)-$$"
SRC_POOL="snapui-it-src-${RUN_ID}"
VAULT_POOL="snapui-it-vault-${RUN_ID}"
WORK_DIR="/var/tmp/snapui-it/run-${RUN_ID}"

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
    echo "=== ALL REAL-ZFS INTEGRATION CHECKS PASSED ==="
  else
    echo "=== INTEGRATION DRILL FAILED (rc=${rc}) ===" >&2
  fi
  exit "$rc"
}
trap cleanup EXIT

mkdir -p "${WORK_DIR}/mnt-src" "${WORK_DIR}/etc" "${WORK_DIR}/var/vault" "${WORK_DIR}/bin"
truncate -s 128M "${WORK_DIR}/src.img" "${WORK_DIR}/vault.img"

echo "[1/7] Creating temporary file-backed ZFS pools: ${SRC_POOL}, ${VAULT_POOL}"
zpool create -f -o ashift=12 -R "${WORK_DIR}/mnt-src" "$SRC_POOL" "${WORK_DIR}/src.img"
zfs create -o mountpoint=/data "${SRC_POOL}/data"
zfs create -o mountpoint=/home "${SRC_POOL}/home"
mkdir -p "${WORK_DIR}/mnt-src/data/app" "${WORK_DIR}/mnt-src/home/spp"

zpool create -f -o ashift=12 -O compression=lz4 -O mountpoint=none "$VAULT_POOL" "${WORK_DIR}/vault.img"
zfs create -o canmount=off "${VAULT_POOL}/desktop"

SRC_CONFIG="${WORK_DIR}/etc/autosnap-config.json"
SRC_STATUS="${WORK_DIR}/var/status.json"
SRC_REPORT="${WORK_DIR}/var/vault/vault.json"
VAULT_CONFIG="${WORK_DIR}/etc/vault-config.json"
VAULT_LOCK="${WORK_DIR}/var/pull.lock"

cat > "$SRC_CONFIG" <<EOF
{
  "dirs": ["${WORK_DIR}/mnt-src/data"],
  "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52}
}
EOF

echo "[2/7] Testing zfs-autosnap-admin validations and config updates"
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" add-dir "${WORK_DIR}/mnt-src/home/spp" >/dev/null
[[ -f "${SRC_CONFIG}.bak" ]] || { echo "FAIL: config.json.bak not created" >&2; exit 1; }

PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" set-keep hourly 24 >/dev/null

if PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" add-dir /tmp >/dev/null 2>&1; then
  echo "FAIL: admin should have rejected non-ZFS /tmp" >&2
  exit 1
fi
echo "PASS: zfs-autosnap-admin"

echo "[3/7] Testing zfs-autosnap migration, snapshot creation, and autosnap hold"
echo "v0" > "${WORK_DIR}/mnt-src/data/data.txt"
zfs snapshot "${SRC_POOL}/data@auto-hourly-20261201-0000"
sleep 1

echo "v1" > "${WORK_DIR}/mnt-src/data/data.txt"
ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" ZFS_AUTOSNAP_STATUS="$SRC_STATUS" ZFS_AUTOSNAP_NOW=1797100000 \
  "${SYS_DIR}/zfs-autosnap" hourly

zfs holds -H "${SRC_POOL}/data@auto-hourly-20261201-0000" | grep -q $'\tautosnap\t' \
  || { echo "FAIL: migration did not hold pre-existing snapshot" >&2; exit 1; }

H1_FULL="$(zfs list -H -t snapshot -o name -s creation -d 1 "${SRC_POOL}/data" | tail -n 1)"
H1_SHORT="${H1_FULL#*@}"
zfs holds -H "$H1_FULL" | grep -q $'\tautosnap\t' \
  || { echo "FAIL: new snapshot missing autosnap hold" >&2; exit 1; }
echo "PASS: zfs-autosnap create + migration hold (${H1_FULL})"

echo "[4/7] Testing zfs-vault-serve allowlist and rejections"
SSH_ORIGINAL_COMMAND="list" \
  ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" ZFS_AUTOSNAP_STATUS="$SRC_STATUS" ZFS_VAULT_REPORT="$SRC_REPORT" \
  "${SYS_DIR}/zfs-vault-serve" | python3 -c '
import json, sys
d = json.load(sys.stdin)["datasets"]
assert "'"${SRC_POOL}/data"'" in d and "'"${SRC_POOL}/home"'" in d
'

set +e
SSH_ORIGINAL_COMMAND="destroy ${SRC_POOL}/data@${H1_SHORT}" \
  ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" ZFS_AUTOSNAP_STATUS="$SRC_STATUS" ZFS_VAULT_REPORT="$SRC_REPORT" \
  "${SYS_DIR}/zfs-vault-serve" >/dev/null 2>&1
rc_bad=$?
set -e
[[ "$rc_bad" -eq 2 ]] || { echo "FAIL: expected exit 2 for disallowed command, got ${rc_bad}" >&2; exit 1; }
echo "PASS: zfs-vault-serve"

# Local ssh wrapper for zfs-vault-pull -> zfs-vault-serve over real ZFS
LOCAL_SSH="${WORK_DIR}/bin/local-ssh"
cat > "$LOCAL_SSH" <<EOF
#!/usr/bin/env bash
set -euo pipefail
remote_cmd="\${@: -1}"
exec env \
  SSH_ORIGINAL_COMMAND="\$remote_cmd" \
  ZFS_AUTOSNAP_CONFIG="${SRC_CONFIG}" \
  ZFS_AUTOSNAP_STATUS="${SRC_STATUS}" \
  ZFS_VAULT_REPORT="${SRC_REPORT}" \
  "${SYS_DIR}/zfs-vault-serve"
EOF
chmod 0755 "$LOCAL_SSH"

cat > "$VAULT_CONFIG" <<EOF
{
  "source": "zfsbackup@127.0.0.1",
  "ssh_key": "/dev/null",
  "target": "${VAULT_POOL}/desktop",
  "keep_hours": 48,
  "keep_days": 90,
  "keep_weeks": 52,
  "warn_percent": 80
}
EOF

VAULT_DATA_TGT="${VAULT_POOL}/desktop/${SRC_POOL}_data"

echo "[5/7] Testing zfs-vault-pull initial full receive and incremental hourly-only receive"
SSH_BIN="$LOCAL_SSH" ZFS_VAULT_CONFIG="$VAULT_CONFIG" ZFS_VAULT_LOCK="$VAULT_LOCK" ZFS_VAULT_NOW=1797100400 \
  "${SYS_DIR}/zfs-vault-pull"

[[ "$(zfs get -H -o value canmount "$VAULT_DATA_TGT")" == "off" ]]
[[ "$(zfs get -H -o value readonly "$VAULT_DATA_TGT")" == "on" ]]
[[ "$(zfs get -H -o value mounted "$VAULT_DATA_TGT")" == "no" ]]
zfs holds -H "${VAULT_DATA_TGT}@${H1_SHORT}" | grep -q $'\tvault\t'
zfs holds -H "${SRC_POOL}/data@${H1_SHORT}" | grep -q $'\tvault\t'

sleep 1
echo "v2-freq" > "${WORK_DIR}/mnt-src/data/data.txt"
ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" ZFS_AUTOSNAP_STATUS="$SRC_STATUS" ZFS_AUTOSNAP_NOW=1797100900 \
  "${SYS_DIR}/zfs-autosnap" frequent

sleep 1
echo "v2-hour" > "${WORK_DIR}/mnt-src/data/data.txt"
ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" ZFS_AUTOSNAP_STATUS="$SRC_STATUS" ZFS_AUTOSNAP_NOW=1797103600 \
  "${SYS_DIR}/zfs-autosnap" hourly
H2_FULL="$(zfs list -H -t snapshot -o name -s creation -d 1 "${SRC_POOL}/data" | grep '@auto-hourly-' | tail -n 1)"
H2_SHORT="${H2_FULL#*@}"

SSH_BIN="$LOCAL_SSH" ZFS_VAULT_CONFIG="$VAULT_CONFIG" ZFS_VAULT_LOCK="$VAULT_LOCK" ZFS_VAULT_NOW=1797104000 \
  "${SYS_DIR}/zfs-vault-pull"

# Verify H2 received, NO frequent snapshots in vault, source vault hold moved H1 -> H2.
zfs list -H -t snapshot -o name -d 1 "$VAULT_DATA_TGT" | grep -q "@${H2_SHORT}$"
if zfs list -H -t snapshot -o name -d 1 "$VAULT_DATA_TGT" | grep -q '@auto-frequent-'; then
  echo "FAIL: frequent snapshot leaked into vault" >&2
  exit 1
fi
zfs holds -H "${SRC_POOL}/data@${H2_SHORT}" | grep -q $'\tvault\t'
if zfs holds -H "${SRC_POOL}/data@${H1_SHORT}" | grep -q $'\tvault\t'; then
  echo "FAIL: old source baseline still has vault hold" >&2
  exit 1
fi
echo "PASS: zfs-vault-pull full + incremental + hold move"

echo "[6/7] Testing zfs-autosnap skips vault-held snapshot without re-adding autosnap hold"
cat > "$SRC_CONFIG" <<EOF
{
  "dirs": ["${WORK_DIR}/mnt-src/data", "${WORK_DIR}/mnt-src/home/spp"],
  "keep": {"frequent": 96, "hourly": 1, "daily": 90, "weekly": 52}
}
EOF
sleep 1
ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" ZFS_AUTOSNAP_STATUS="$SRC_STATUS" ZFS_AUTOSNAP_NOW=1797107200 \
  "${SYS_DIR}/zfs-autosnap" hourly

# H2 must still exist with vault hold and WITHOUT autosnap hold.
zfs list -H -t snapshot -o name "${SRC_POOL}/data@${H2_SHORT}" >/dev/null
zfs holds -H "${SRC_POOL}/data@${H2_SHORT}" | grep -q $'\tvault\t'
if zfs holds -H "${SRC_POOL}/data@${H2_SHORT}" | grep -q $'\tautosnap\t'; then
  echo "FAIL: autosnap hold should not be re-added to vault-held expired snapshot" >&2
  exit 1
fi
echo "PASS: vault hold skips destroy cleanly"

echo "[7/7] Testing missing common snapshot triggers new generation (.g2) preserving old generation"
for s in $(zfs list -H -t snapshot -o name -d 1 "${SRC_POOL}/data" | grep '@auto-hourly-'); do
  zfs release autosnap "$s" 2>/dev/null || true
  zfs release vault "$s" 2>/dev/null || true
  zfs destroy "$s"
done
sleep 1
echo "v4-diverged" > "${WORK_DIR}/mnt-src/data/data.txt"
ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" ZFS_AUTOSNAP_STATUS="$SRC_STATUS" ZFS_AUTOSNAP_NOW=1797110800 \
  "${SYS_DIR}/zfs-autosnap" hourly

SSH_BIN="$LOCAL_SSH" ZFS_VAULT_CONFIG="$VAULT_CONFIG" ZFS_VAULT_LOCK="$VAULT_LOCK" ZFS_VAULT_NOW=1797111200 \
  "${SYS_DIR}/zfs-vault-pull"

# Old generation preserved, .g2 created, report has generation=2 and warning.
zfs list -H -t snapshot -o name -d 1 "$VAULT_DATA_TGT" | grep -q "@${H2_SHORT}$"
zfs list -H -o name "${VAULT_DATA_TGT}.g2" >/dev/null
python3 - "$SRC_REPORT" "${SRC_POOL}/data" <<'PY'
import json, sys
rep = json.load(open(sys.argv[1]))
ds = sys.argv[2]
assert rep["ok"] is True, rep
assert rep["datasets"][ds]["generation"] == 2, rep["datasets"][ds]
assert rep["warnings"], rep
assert rep["pool_percent"] is not None
PY

# Next incremental lands on .g2 without creating .g3.
sleep 1
echo "v5-g2-inc" > "${WORK_DIR}/mnt-src/data/data.txt"
ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" ZFS_AUTOSNAP_STATUS="$SRC_STATUS" ZFS_AUTOSNAP_NOW=1797114400 \
  "${SYS_DIR}/zfs-autosnap" hourly
SSH_BIN="$LOCAL_SSH" ZFS_VAULT_CONFIG="$VAULT_CONFIG" ZFS_VAULT_LOCK="$VAULT_LOCK" ZFS_VAULT_NOW=1797114800 \
  "${SYS_DIR}/zfs-vault-pull"

if zfs list -H -o name "${VAULT_DATA_TGT}.g3" >/dev/null 2>&1; then
  echo "FAIL: unexpected .g3 created" >&2
  exit 1
fi
[[ "$(zfs list -H -t snapshot -o name -d 1 "${VAULT_DATA_TGT}.g2" | wc -l)" -eq 2 ]]
echo "PASS: new generation .g2 preserved old generation and continued incrementally"
