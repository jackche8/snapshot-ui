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
mkdir -p "${WORK_DIR}/mnt-src" "${WORK_DIR}/mnt-vault" "${WORK_DIR}/etc-src" "${WORK_DIR}/var/vault" "${WORK_DIR}/var/vault-request" "${WORK_DIR}/var/pve" "${WORK_DIR}/etc-pve" "${WORK_DIR}/bin"
chmod 0755 "${WORK_DIR}" "${WORK_DIR}/mnt-src" "${WORK_DIR}/mnt-vault" "${WORK_DIR}/bin" "${WORK_DIR}/etc-src" "${WORK_DIR}/var/vault-request"

truncate -s 128M "${WORK_DIR}/src.img" "${WORK_DIR}/vault.img"

echo "[1/9] Creating temporary file-backed ZFS pools: ${SRC_POOL}, ${VAULT_POOL}"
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
SRC_REQUEST="${WORK_DIR}/var/vault-request/request"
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

echo "[2/9] Testing zfs-autosnap-admin (seed-map, strict paths, dir_excludes, vault-set keep_all_days/keep_daily_days)"
PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" seed-map >/dev/null
[[ -f "${SRC_CONFIG}.bak" ]] || { echo "FAIL: config.json.bak missing after seed-map" >&2; exit 1; }

# seed-map again without --force MUST be rejected; with --force MUST succeed!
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

# Reject removed keep_last, keep_all_days < 7, symlink / '..', non-ZFS /tmp, outside /data/!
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
python3 - "$SRC_CONFIG" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
assert cfg["vault"]["dir_excludes"] == {"/data/projects": ["/data/", "scratch/"]}, cfg["vault"]
assert "keep_last" not in cfg["vault"], cfg["vault"]
PY
echo "PASS: zfs-autosnap-admin (seed-map + dir_excludes + strict path validation)"

echo "[3/9] Testing zfs-autosnap migration, holds, createtxg, P1-5 unmount guard, P1-6 clock rollback"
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

echo "[4/9] Testing zfs-autosnap-admin replace-dir (strict OLD/NEW + cross-dataset retirement via config.dir_datasets)"
if PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" replace-dir "${WORK_DIR}/mnt-src/home/spp/" "${WORK_DIR}/mnt-src/alt/sub" >/dev/null 2>&1; then
  echo "FAIL: replace-dir should reject non-exact OLD with trailing slash" >&2; exit 1
fi
if PKEXEC_UID=1000 ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" \
  "${SYS_DIR}/zfs-autosnap-admin" replace-dir "${WORK_DIR}/mnt-src/home/spp" /tmp >/dev/null 2>&1; then
  echo "FAIL: replace-dir should reject non-ZFS /tmp" >&2; exit 1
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
echo "PASS: replace-dir"

echo "[5/9] Testing zfs-vault-agent (config + request_nonce, report, and disallowed command rejection)"
SSH_ORIGINAL_COMMAND="config" ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" ZFS_VAULT_REPORT="$SRC_REPORT" \
  ZFS_VAULT_REQUEST_FILE="$SRC_REQUEST" \
  "${SYS_DIR}/zfs-vault-agent" | python3 -c 'import json, sys; d = json.load(sys.stdin); assert d["dirs"] == ["/data/projects"] and d["request_nonce"] is None'

printf 'it-check-nonce\n' > "$SRC_REQUEST"
SSH_ORIGINAL_COMMAND="config" ZFS_AUTOSNAP_CONFIG="$SRC_CONFIG" ZFS_VAULT_REPORT="$SRC_REPORT" \
  ZFS_VAULT_REQUEST_FILE="$SRC_REQUEST" \
  "${SYS_DIR}/zfs-vault-agent" | python3 -c 'import json, sys; d = json.load(sys.stdin); assert d["request_nonce"] == "it-check-nonce"'
rm -f "$SRC_REQUEST"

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

echo "[6/9] Seeding code files (incl. anchored /data/ & unanchored scratch/ with .env inside) and local rrsync wrapper"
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
    env["ZFS_VAULT_REQUEST_FILE"] = "${SRC_REQUEST}"
    sys.exit(subprocess.run(["${SYS_DIR}/zfs-vault-agent"], env=env, check=False).returncode)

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
  "keep_all_days": 7,
  "keep_daily_days_floor": 30,
  "delete_alert_min": 20,
  "delete_alert_ratio": 0.10,
  "rsync_timeout": 60,
  "max_delete_ratio": 0.2,
  "pool_stop_percent": 95
}
EOF

echo "[7/9] Running code-vault-pull normal run (dir_excludes + guid) and immediate backup via request_nonce"
T_DAY0="$(python3 -c 'import datetime; print(int(datetime.datetime(2026, 12, 1, 9, 0, 0).timestamp()))')"
SSH_BIN="$LOCAL_SSH" LVS_BIN="$FAKE_LVS" CODE_VAULT_CONFIG="$PVE_CONFIG" \
  CODE_VAULT_STATE="$PVE_STATE" CODE_VAULT_LOCK="$PVE_LOCK" CODE_VAULT_NOW="$T_DAY0" \
  "${SYS_DIR}/code-vault-pull"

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

SNAP1="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/desktop-code" | tail -n 1)"
zfs holds -H "$SNAP1" | grep -q $'\tvault\t' \
  || { echo "FAIL: PVE snapshot missing vault hold" >&2; exit 1; }
python3 - "$SRC_REPORT" "$PVE_STATE" <<'PY'
import json, sys
rep = json.load(open(sys.argv[1]))
st = json.load(open(sys.argv[2]))
assert rep["ok"] is True, rep
assert rep["effective_config"]["keep_all_days"] == 7, rep
assert rep["effective_config"]["keep_daily_days"] == 30, rep
snap_rec = next(iter(st["snapshots"].values()))
assert snap_rec.get("guid"), snap_rec
PY

# Immediate backup via request_nonce only 5 minutes later (< every_minutes=20)!
printf 'it-nonce-001\n' > "$SRC_REQUEST"
SSH_BIN="$LOCAL_SSH" LVS_BIN="$FAKE_LVS" CODE_VAULT_CONFIG="$PVE_CONFIG" \
  CODE_VAULT_STATE="$PVE_STATE" CODE_VAULT_LOCK="$PVE_LOCK" CODE_VAULT_NOW="$(( T_DAY0 + 300 ))" \
  "${SYS_DIR}/code-vault-pull"
CNT_IMM="$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/desktop-code" | wc -l)"
[[ "$CNT_IMM" -eq 2 ]] || { echo "FAIL: immediate backup nonce did not trigger snapshot (got ${CNT_IMM})" >&2; exit 1; }
python3 - "$SRC_REPORT" <<'PY'
import json, sys
rep = json.load(open(sys.argv[1]))
assert rep["triggered_by_nonce"] == "it-nonce-001", rep
PY

# Same nonce 5 minutes later MUST skip quietly (still 2 snapshots)!
SSH_BIN="$LOCAL_SSH" LVS_BIN="$FAKE_LVS" CODE_VAULT_CONFIG="$PVE_CONFIG" \
  CODE_VAULT_STATE="$PVE_STATE" CODE_VAULT_LOCK="$PVE_LOCK" CODE_VAULT_NOW="$(( T_DAY0 + 600 ))" \
  "${SYS_DIR}/code-vault-pull"
CNT_SAME="$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/desktop-code" | wc -l)"
[[ "$CNT_SAME" -eq 2 ]] || { echo "FAIL: repeated nonce should not re-trigger (got ${CNT_SAME})" >&2; exit 1; }
echo "PASS: dir_excludes + immediate backup nonce on real ZFS"

echo "[8/9] Testing unconditional 7-day floor (anomaly + recovery on Day 0 -> ZERO snapshots deleted within 7 days)"
for i in $(seq -w 1 30); do
  rm -f "${DEMO}/mod_${i}.py"
  printf 'replacement=%s\n' "$i" > "${DEMO}/new_${i}.py"
done
chmod -R a+rX "${WORK_DIR}/mnt-src"

# Anomaly run at Day 0 10:00 -> ok=false, anomalies[] populated with recoverable_until, SNAP3 created!
set +e
SSH_BIN="$LOCAL_SSH" LVS_BIN="$FAKE_LVS" CODE_VAULT_CONFIG="$PVE_CONFIG" \
  CODE_VAULT_STATE="$PVE_STATE" CODE_VAULT_LOCK="$PVE_LOCK" CODE_VAULT_NOW="$(( T_DAY0 + 3600 ))" \
  "${SYS_DIR}/code-vault-pull"
rc_anom=$?
set -e
[[ "$rc_anom" -ne 0 ]] || { echo "FAIL: anomaly run must exit non-zero" >&2; exit 1; }
python3 - "$SRC_REPORT" <<'PY'
import json, sys
rep = json.load(open(sys.argv[1]))
assert rep["ok"] is False, rep
assert len(rep["anomalies"]) == 1 and rep["anomalies"][0]["recoverable_until"], rep["anomalies"]
PY

# Normal recovery run at Day 0 11:00 -> SNAP4 created; ALL 4 Day 0 snapshots survive within 7-day floor!
SSH_BIN="$LOCAL_SSH" LVS_BIN="$FAKE_LVS" CODE_VAULT_CONFIG="$PVE_CONFIG" \
  CODE_VAULT_STATE="$PVE_STATE" CODE_VAULT_LOCK="$PVE_LOCK" CODE_VAULT_NOW="$(( T_DAY0 + 7200 ))" \
  "${SYS_DIR}/code-vault-pull"
SNAP4="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/desktop-code" | tail -n 1)"
CNT_D0="$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/desktop-code" | wc -l)"
[[ "$CNT_D0" -eq 4 ]] || { echo "FAIL: expected all 4 Day 0 snapshots inside 7-day floor, got ${CNT_D0}" >&2; exit 1; }
echo "PASS: unconditional 7-day floor preserved all 4 Day 0 snapshots (last=${SNAP4})"

echo "[9/9] Testing time progression via CODE_VAULT_NOW (Day 8 daily sparsification + Day 35 expiry)"
# Advance to Day 8 (Dec 9 12:00, >7d after Dec 1): Dec 1 keeps ONLY SNAP4 (last of Dec 1) + new SNAP5!
T_DAY8="$(( T_DAY0 + 8 * 86400 + 10800 ))"
SSH_BIN="$LOCAL_SSH" LVS_BIN="$FAKE_LVS" CODE_VAULT_CONFIG="$PVE_CONFIG" \
  CODE_VAULT_STATE="$PVE_STATE" CODE_VAULT_LOCK="$PVE_LOCK" CODE_VAULT_NOW="$T_DAY8" \
  "${SYS_DIR}/code-vault-pull"
CNT_D8="$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/desktop-code" | wc -l)"
[[ "$CNT_D8" -eq 2 ]] || { echo "FAIL: expected 2 snapshots at Day 8 (SNAP4 + SNAP5), got ${CNT_D8}" >&2; exit 1; }
zfs list -H -t snapshot -o name "$SNAP4" >/dev/null \
  || { echo "FAIL: Day 0 last snapshot ${SNAP4} should survive at Day 8" >&2; exit 1; }
if zfs list -H -t snapshot -o name "$SNAP1" >/dev/null 2>&1; then
  echo "FAIL: earlier Day 0 snapshot ${SNAP1} should be pruned at Day 8" >&2; exit 1
fi
SNAP5="$(zfs list -H -t snapshot -o name -s createtxg -d 1 "${VAULT_POOL}/desktop-code" | tail -n 1)"

# Advance to Day 35 (Jan 5 12:00, >30d after Dec 1, 27d after Dec 9): SNAP4 pruned, SNAP5 + SNAP6 survive!
T_DAY35="$(( T_DAY0 + 35 * 86400 + 10800 ))"
SSH_BIN="$LOCAL_SSH" LVS_BIN="$FAKE_LVS" CODE_VAULT_CONFIG="$PVE_CONFIG" \
  CODE_VAULT_STATE="$PVE_STATE" CODE_VAULT_LOCK="$PVE_LOCK" CODE_VAULT_NOW="$T_DAY35" \
  "${SYS_DIR}/code-vault-pull"
CNT_D35="$(zfs list -H -t snapshot -o name -d 1 "${VAULT_POOL}/desktop-code" | wc -l)"
[[ "$CNT_D35" -eq 2 ]] || { echo "FAIL: expected 2 snapshots at Day 35 (SNAP5 + SNAP6), got ${CNT_D35}" >&2; exit 1; }
zfs list -H -t snapshot -o name "$SNAP5" >/dev/null \
  || { echo "FAIL: Day 8 snapshot ${SNAP5} should survive at Day 35" >&2; exit 1; }
if zfs list -H -t snapshot -o name "$SNAP4" >/dev/null 2>&1; then
  echo "FAIL: Day 0 snapshot ${SNAP4} (>30d) should be pruned at Day 35" >&2; exit 1
fi
echo "PASS: Day 8 daily sparsification and Day 35 expiry on real ZFS"
