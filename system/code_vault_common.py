"""Shared constants, bounded subprocess runner, atomic I/O, and schema validators.

The single copy of the vault config/report contract, imported by code-vault-snap, code-vault-sync,
zfs-autosnap-admin and zfs-vault-agent. Installed identically to `/usr/local/sbin/code_vault_common.py`
on the PVE host and on each client PC, and `/usr/local/bin/code_vault_common.py` inside the LXC sync container.
Pure Python 3.11+ standard library.
"""

from __future__ import annotations

import base64
import binascii
import datetime
import fnmatch
import hashlib
import json
import math
import os
import posixpath
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable

VAULT_HOLD_TAG = "vault"
SNAP_PREFIX = "code-"
SNAP_NAME_UTC_RE = re.compile(r"^code-[0-9]{8}T[0-9]{6}Z-[A-Za-z0-9]{8}$")
SNAP_NAME_LEGACY_RE = re.compile(r"^code-[0-9]{8}-[0-9]{6}$")
RUN_MARKER_FILENAME = ".code-vault-run"
ZFS_PROP_COMPLETE = "codevault:complete"
ZFS_PROP_RUN_ID = "codevault:run_id"
ZFS_PROP_AGE_LO = "codevault:age_lo"
ZFS_PROP_AGE_CLOCK = "codevault:age_clock"
ZFS_PROP_DAY_UNCERTAIN = "codevault:day_uncertain"
ZFS_PROP_AGE_HW = "codevault:age_hw"
REPORT_SCHEMA_VERSION = 4
SYNC_RESULT_SCHEMA_VERSION = 2

DEFAULT_VAULT_ROOT = "/data"
VAULT_ROOT_PREFIX = "/data/"
MAX_REMOTE_CONFIG_BYTES = 64 * 1024
MAX_REPORT_BYTES = 256 * 1024
MAX_SYNC_RESULT_BYTES = 256 * 1024
MAX_WEB_FILE_BYTES = 2 * MAX_REPORT_BYTES   # a file under the web dir (status, config): written and read within this
# Review B5b: two budgets.  A request body the gate accepts from the web container, and that request as the gate
# queues it for intake (re-serialized, with its id): the gate checks the exact bytes against the second before
# writing, intake reads the queue within it, so whatever is queued reaches intake's own checks.
MAX_REQUEST_BYTES = 64 * 1024
MAX_QUEUE_FILE_BYTES = MAX_REQUEST_BYTES + 1024
MAX_REQUEST_NONCE_BYTES = 64
MAX_RUN_MARKER_BYTES = 256
MAX_SUBPROCESS_OUTPUT_BYTES = 1024 * 1024
MAX_REPORT_SNAPSHOTS = 200
MAX_DELETE_FLOOR = 50
MAX_JSON_DEPTH = 20
MAX_SOURCES = 100
MAX_KNOWN_DIRS = 500

# The one retention rule (select_snapshots_to_keep): every point of the last KEEP_ALL_DAYS days, then one per day
# for ever.  Fixed in code: nothing (snap.json, the computer, the page) can change it.
KEEP_ALL_DAYS = 7
RETENTION_TEXT = f"最近 {KEEP_ALL_DAYS} 天的时间点全部保留，更早的每天留一份，永久保留。备份只能在 PVE 上用命令删除。"

VAULT_MAX_DIRS = 50
VAULT_MAX_EXCLUDES = 200
VAULT_MAX_PATTERN_LEN = 200
VAULT_INT_BOUNDS = {
    "every_minutes": (10, 1440),
}
VAULT_BOOL_KEYS = ("keep_env", "respect_gitignore")
ALLOWED_VAULT_KEYS = frozenset(
    {
        "source_name",
        "root",
        "dirs",
        "exclude",
        "dir_excludes",
        "keep_env",
        "respect_gitignore",
        "every_minutes",
    }
)

SYNC_OUTCOMES = frozenset(
    {
        "synced",
        "partial",
        "skipped_not_due",
        "unreachable",
        "failed",
        # vault.dirs is empty: nothing was synced, nothing may be snapshotted
        "empty",
    }
)
REPORT_STATUSES = frozenset(
    {
        "backed_up",
        "partial",
        "failed",
        # the PC's vault.dirs is empty: no sync and no snapshot this round (never shown as healthy)
        "empty",
    }
)
VAULT_EMPTY_TEXT = "保险库为空，拖入文件夹开始备份"
ALLOWED_REPORT_TRUNCATED_FIELDS = frozenset(
    {
        "snapshots",
        "anomalies",
        "errors",
        "payload",
    }
)
ALLOWED_SYNC_TRUNCATED_FIELDS = frozenset(
    {
        "stale_subtrees",
        "warnings",
        "errors",
        "anomalies",
        "payload",
    }
)
ANOMALY_PARAM_SPECS: dict[str, tuple[str, ...]] = {
    "max_delete": ("max_delete",),
    "missing_dir": ("rsync_rc",),
    "partial_transfer": ("rsync_rc",),
    "deleted_over_threshold": ("deleted_files", "threshold"),
    "file_drop_over_threshold": ("prev_files", "files", "threshold"),
    "empty_dir": (),
}
# v2: optional params, always 1 when present, that only pick another fixed template; the report still
# carries only the rendered reason (contract v3).
#   selection_changed (§4.5): a deletion anomaly in a round whose unit rules changed says so;
#   include_unit (§4.7): the unit backs up only checked items, so "empty" and "missing" mean other things.
ANOMALY_OPTIONAL_PARAMS: dict[str, tuple[str, ...]] = {
    "max_delete": ("selection_changed",),
    "deleted_over_threshold": ("selection_changed",),
    "empty_dir": ("include_unit",),
    "missing_dir": ("include_unit",),
}
SELECTION_CHANGED_NOTE = "（勾选有变化：如果重新勾选了之前停止同步的内容，部分删除可能来自那里）"
INCLUDE_EMPTY_REASON = "勾选的文件或文件夹在电脑上都不存在了（可能被删除或改名）"
ALLOWED_REPORT_KEYS = frozenset(
    {
        "schema_version",
        "source",
        "run_id",
        "host_time",
        "status",
        "ok",
        "last_success",
        "last_snapshot",
        "snapshots",
        "anomalies",
        "errors",
        "effective_config",
        "truncated",
        "truncated_fields",
    }
)
ALLOWED_REPORT_EFFECTIVE_CONFIG_KEYS = frozenset(
    {
        "every_minutes",
        "dirs",
        "using_fallback_config",
    }
)

ALLOWED_SYNC_RESULT_KEYS = frozenset(
    {
        "schema_version",
        "source",
        "run_id",
        "outcome",
        "started_at",
        "finished_at",
        "synced",
        "ok",
        "unreachable",
        "dirs",
        "anomalies",
        "stale_subtrees",
        "applied_revision",
        "selected_sizes",
        "effective_config",
        "warnings",
        "errors",
        "truncated",
        "truncated_fields",
    }
)
# v2 (design §5): sizes of what is selected, per unit and per include item: {abs path: {bytes, files}}.
MAX_SELECTED_SIZES = 500
REQUIRED_DIR_STAT_KEYS = (
    "files",
    "deleted_files",
    "files_transferred",
    "bytes_transferred",
    "bytes_received",
)
ALLOWED_DIR_RESULT_KEYS = frozenset(
    {
        "files",
        "deleted_files",
        "files_transferred",
        "bytes_transferred",
        "bytes_received",
        "rsync_rc",
        "error",
    }
)

GLOB_CHARS = set("*?[]{}")
SOURCE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
CONTAINER_MP_RE = re.compile(r"^mp[0-9]+$")
DATASET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")
REQUEST_NONCE_MAX = 64
REQUEST_NONCE_RE = re.compile(rf"^[A-Za-z0-9._:-]{{1,{REQUEST_NONCE_MAX}}}$")
# The id the gate gives a queued request (<seconds>-<16 hex>); intake names the result file after it, and the
# page service hands it to the page for a save it could not wait out (GET /api/selection/result).
REQUEST_ID_RE = re.compile(r"^[0-9]{1,12}-[0-9a-f]{16}$")
RUN_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,64}$")


def find_bin(env_name: str, cmd_name: str, fallbacks: tuple[str, ...]) -> str:
    override = os.environ.get(env_name)
    if override:
        return override
    found = shutil.which(cmd_name)
    if found:
        return found
    for path in fallbacks:
        if os.path.exists(path):
            return path
    return cmd_name


def get_now(env_var: str = "CODE_VAULT_NOW") -> float:
    override = os.environ.get(env_var)
    if override:
        return float(override)
    return time.time()


def iso_utc(ts: float) -> str:
    return datetime.datetime.fromtimestamp(int(ts), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_code_snapshot_name(now_ts: float, run_id: str) -> str:
    """Format unique UTC snapshot name: `code-YYYYmmddTHHMMSSZ-<run_id[:8]>`."""
    if not isinstance(run_id, str) or len(run_id) < 8 or not RUN_ID_RE.fullmatch(run_id):
        raise ValueError(f"invalid run_id for snapshot name: {run_id!r}")
    run_prefix = run_id[:8]
    if not re.fullmatch(r"[A-Za-z0-9]{8}", run_prefix):
        raise ValueError(f"run_id prefix must be 8 ASCII alphanumeric chars: {run_id!r}")
    stamp = datetime.datetime.fromtimestamp(int(now_ts), datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{SNAP_PREFIX}{stamp}-{run_prefix}"


def is_code_snapshot_name(short_name: str) -> bool:
    """Recognize both new UTC unique names (`code-YYYYmmddTHHMMSSZ-<8hex>`) and legacy (`code-YYYYmmdd-HHMMSS`) names."""
    return isinstance(short_name, str) and short_name.startswith(SNAP_PREFIX)


def parse_iso_utc(raw: Any) -> datetime.datetime | None:
    if not isinstance(raw, str) or not raw or len(raw) > 64:
        return None
    text = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.datetime.fromisoformat(text)
        if dt.tzinfo is None or dt.utcoffset() is None:
            return None
        return dt.astimezone(datetime.timezone.utc)
    except (ValueError, OverflowError):
        return None


def log_msg(logger_bin: str, tag: str, message: str) -> None:
    clean = message.replace("\n", " ").replace("\r", " ")
    clean = clean.encode("utf-8", errors="replace").decode("utf-8", errors="replace")[:400]
    try:
        subprocess.run(
            [logger_bin, "-t", tag, "--", clean],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def has_surrogate_or_unencodable(obj: Any, *, depth: int = 0) -> str | None:
    """B7: Reject lone Unicode surrogate codepoints (U+D800..U+DFFF) or unencodable strings at input boundary."""
    if depth > MAX_JSON_DEPTH + 4:
        return f"nesting exceeds max depth {MAX_JSON_DEPTH}"
    if isinstance(obj, str):
        for ch in obj:
            code = ord(ch)
            if 0xD800 <= code <= 0xDFFF:
                return f"string contains lone Unicode surrogate U+{code:04X}"
        try:
            obj.encode("utf-8", errors="strict")
        except UnicodeEncodeError as exc:
            return f"string is not valid UTF-8: {exc}"
        return None
    if isinstance(obj, dict):
        for k, v in obj.items():
            err = has_surrogate_or_unencodable(k, depth=depth + 1)
            if err:
                return err
            err = has_surrogate_or_unencodable(v, depth=depth + 1)
            if err:
                return err
        return None
    if isinstance(obj, (list, tuple)):
        for item in obj:
            err = has_surrogate_or_unencodable(item, depth=depth + 1)
            if err:
                return err
        return None
    return None


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")


def check_json_depth(obj: Any, depth: int = 0) -> bool:
    if depth > MAX_JSON_DEPTH:
        return False
    if isinstance(obj, dict):
        return all(check_json_depth(v, depth + 1) for v in obj.values())
    if isinstance(obj, list):
        return all(check_json_depth(v, depth + 1) for v in obj)
    return True


def load_json_no_dup_keys(raw_text: str) -> Any:
    """Parse JSON rejecting duplicate object keys, non-finite constants, excessive depth, and lone surrogates."""
    pre_err = has_surrogate_or_unencodable(raw_text)
    if pre_err:
        raise ValueError(pre_err)

    def _no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"duplicate JSON key: {k!r}")
            out[k] = v
        return out

    parsed = json.loads(raw_text, object_pairs_hook=_no_dups, parse_constant=_reject_non_finite)
    if not check_json_depth(parsed):
        raise ValueError(f"JSON nesting exceeds max depth {MAX_JSON_DEPTH}")
    surr_err = has_surrogate_or_unencodable(parsed)
    if surr_err:
        raise ValueError(surr_err)
    return parsed


def json_file_bytes(data: dict[str, Any]) -> bytes:
    """Exactly the bytes atomic_write_json puts on disk (so a size can be checked before writing)."""
    return (json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8", errors="strict")


def atomic_write_json(
    path: str,
    data: dict[str, Any],
    mode: int = 0o644,
    *,
    max_bytes: int | None = None,
) -> None:
    surr_err = has_surrogate_or_unencodable(data)
    if surr_err:
        raise ValueError(f"refusing to write unencodable JSON to {path}: {surr_err}")
    raw_bytes = json_file_bytes(data)
    if max_bytes is not None and len(raw_bytes) > max_bytes:
        raise ValueError(
            f"serialized JSON for {path} ({len(raw_bytes)} bytes) exceeds {max_bytes} bytes limit"
        )
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    if os.path.islink(parent):
        raise OSError(f"refusing to write into symlink directory: {parent}")
    os.makedirs(parent, exist_ok=True)
    if os.path.islink(abs_path):
        raise OSError(f"refusing to replace symlink target: {abs_path}")
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(abs_path)}.",
        suffix=".tmp",
        dir=parent,
    )
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, abs_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def safe_read_bounded_json(
    path: str,
    *,
    max_bytes: int = MAX_SYNC_RESULT_BYTES,
) -> tuple[dict[str, Any] | None, bool, str | None]:
    """Read a JSON object safely: refuse symlinks on parent & file (dir_fd + O_NOFOLLOW), enforce max_bytes, no dup keys, no surrogates."""
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    base = os.path.basename(abs_path)
    if not base or base in (".", ".."):
        return None, False, f"invalid file path: {path}"
    if os.path.islink(parent):
        return None, False, f"parent directory is a symlink: {parent}"

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dir_fd = os.open(parent, dir_flags)
    except FileNotFoundError:
        return None, True, None
    except OSError as exc:
        return None, False, f"refused or failed to open parent directory {parent}: {exc}"

    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        try:
            fd = os.open(base, file_flags, dir_fd=dir_fd)
        except FileNotFoundError:
            return None, True, None
        except OSError as exc:
            return None, False, f"refused or failed to open {path}: {exc}"
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            pass

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, False, f"not a regular file: {path}"
        if st.st_size > max_bytes:
            return None, False, f"file exceeds {max_bytes} bytes limit: {path} ({st.st_size} bytes)"
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 16384)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None, False, f"file exceeds {max_bytes} bytes limit while reading: {path}"
            chunks.append(chunk)
        raw = b"".join(chunks)
    except OSError as exc:
        return None, False, f"failed to read {path}: {exc}"
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    if not raw:
        return None, False, f"empty JSON file: {path}"
    try:
        parsed = load_json_no_dup_keys(raw.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        return None, False, f"invalid JSON in {path}: {exc}"

    if not isinstance(parsed, dict):
        return None, False, f"JSON root must be an object in {path}"
    return parsed, False, None


def _pgid_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _ensure_process_group_gone(pgid: int, proc: subprocess.Popen[bytes]) -> bool:
    """Ensure the entire process group has exited; returns True iff confirmed gone."""
    proc.poll()
    if not _pgid_alive(pgid):
        return True

    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        proc.poll()
        return True
    except OSError:
        pass

    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        proc.poll()
        if not _pgid_alive(pgid):
            return True
        time.sleep(0.05)

    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        proc.poll()
        return True
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass

    kill_deadline = time.monotonic() + 1.0
    while time.monotonic() < kill_deadline:
        proc.poll()
        if not _pgid_alive(pgid):
            return True
        time.sleep(0.05)

    proc.poll()
    return not _pgid_alive(pgid)


def run_bounded(
    cmd: list[str],
    *,
    stdin_data: bytes | None = None,
    env: dict[str, str] | None = None,
    max_bytes: int = MAX_SUBPROCESS_OUTPUT_BYTES,
    max_stdout_bytes: int | None = None,
    timeout: float | None = None,
) -> tuple[int, bytes, bytes, str | None]:
    """Run subprocess in new session, bounding stdout+stderr (and optional separate stdout cap) & reaping PGID."""
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        start_new_session=True,
    )
    assert proc.stdout is not None
    assert proc.stderr is not None
    pgid = proc.pid

    out_buf = bytearray()
    err_buf = bytearray()
    total_bytes = [0]
    stdout_bytes = [0]
    count_lock = threading.Lock()
    exceeded = threading.Event()
    exceeded_reason: list[str] = []
    kill_lock = threading.Lock()

    def _trigger_kill() -> bool:
        with kill_lock:
            return _ensure_process_group_gone(pgid, proc)

    def _reader(stream: Any, buf: bytearray, is_stdout: bool) -> None:
        try:
            while True:
                chunk = stream.read(16384)
                if not chunk:
                    break
                over = False
                reason = ""
                with count_lock:
                    rem_total = max_bytes - total_bytes[0]
                    if is_stdout and max_stdout_bytes is not None:
                        rem_out = max_stdout_bytes - stdout_bytes[0]
                        if len(chunk) > rem_out:
                            over = True
                            reason = f"subprocess stdout exceeded {max_stdout_bytes} bytes limit"
                        allowed = min(len(chunk), max(0, rem_total), max(0, rem_out))
                    else:
                        allowed = min(len(chunk), max(0, rem_total))
                    if len(chunk) > rem_total and not over:
                        over = True
                        reason = f"subprocess combined output exceeded {max_bytes} bytes limit"
                    if allowed > 0:
                        buf.extend(chunk[:allowed])
                        total_bytes[0] += allowed
                        if is_stdout:
                            stdout_bytes[0] += allowed
                if over:
                    if not exceeded_reason:
                        exceeded_reason.append(reason)
                    exceeded.set()
                    _trigger_kill()
                    break
        except OSError:
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def _writer(stream: Any, data: bytes) -> None:
        try:
            view = memoryview(data)
            for offset in range(0, len(view), 16384):
                if exceeded.is_set() or proc.poll() is not None:
                    break
                stream.write(view[offset : offset + 16384])
            stream.flush()
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    t_out = threading.Thread(target=_reader, args=(proc.stdout, out_buf, True), daemon=True)
    t_err = threading.Thread(target=_reader, args=(proc.stderr, err_buf, False), daemon=True)
    t_in: threading.Thread | None = None
    t_out.start()
    t_err.start()
    if stdin_data is not None and proc.stdin is not None:
        t_in = threading.Thread(target=_writer, args=(proc.stdin, stdin_data), daemon=True)
        t_in.start()

    timed_out = False
    pgid_gone = False
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _trigger_kill()
        try:
            rc = proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            rc = -1
    finally:
        pgid_gone = _trigger_kill()

    t_out.join(timeout=2)
    t_err.join(timeout=2)
    if t_in is not None:
        t_in.join(timeout=2)

    if not pgid_gone:
        return -1, bytes(out_buf), bytes(err_buf), f"process group {pgid} still alive after forced termination"
    if exceeded.is_set():
        msg = exceeded_reason[0] if exceeded_reason else f"subprocess output exceeded {max_bytes} bytes limit"
        return -1, bytes(out_buf), bytes(err_buf), msg
    if timed_out:
        return -1, bytes(out_buf), bytes(err_buf), f"subprocess timed out after {timeout}s"
    return rc, bytes(out_buf), bytes(err_buf), None


def validate_source_name(raw_name: Any) -> tuple[str | None, str | None]:
    if not isinstance(raw_name, str) or not raw_name:
        return None, "source name must be a non-empty string"
    if not SOURCE_NAME_RE.fullmatch(raw_name):
        return (
            None,
            f"invalid source name {raw_name!r}: must match ^[a-z0-9][a-z0-9-]{{0,31}}$",
        )
    return raw_name, None


def is_valid_dataset_name(ds: str) -> bool:
    if not ds or not DATASET_RE.fullmatch(ds):
        return False
    if "//" in ds or ds.endswith("/") or ".." in ds.split("/"):
        return False
    return True


def paths_overlap(a: str, b: str) -> bool:
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def validate_exclude_pattern(pattern: Any) -> str | None:
    if not isinstance(pattern, str) or not pattern:
        return "exclude pattern must be a non-empty string"
    surr = has_surrogate_or_unencodable(pattern)
    if surr:
        return f"exclude pattern invalid unicode: {surr}"
    if len(pattern) > VAULT_MAX_PATTERN_LEN:
        return f"exclude pattern length exceeds {VAULT_MAX_PATTERN_LEN}"
    if "\x00" in pattern or "\n" in pattern or "\r" in pattern:
        return "exclude pattern must not contain NUL or newline characters"
    if pattern[0].isspace():
        return "exclude pattern must not start with whitespace"
    if pattern[0] in ("+", "-", ":", "!"):
        return f"exclude pattern must not start with {pattern[0]!r}"
    if pattern.startswith(".") and len(pattern) >= 2 and pattern[1].isspace():
        return "exclude pattern must not start with '.' followed by whitespace"
    if ".." in pattern:
        return "exclude pattern must not contain '..'"
    return None


def validate_vault_root(raw_root: Any) -> tuple[str | None, str | None]:
    if not isinstance(raw_root, str) or not raw_root:
        return None, "vault root must be a non-empty string"
    surr = has_surrogate_or_unencodable(raw_root)
    if surr:
        return None, f"vault root invalid unicode: {surr}"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_root):
        return None, "vault root must not contain control or NUL characters"
    if any(ch in GLOB_CHARS for ch in raw_root):
        return None, f"vault root must not contain glob characters: {raw_root}"
    if not raw_root.startswith("/"):
        return None, f"vault root must be absolute: {raw_root}"
    if ".." in raw_root.split("/"):
        return None, f"vault root must not contain '..': {raw_root}"
    norm = posixpath.normpath(raw_root)
    if norm != raw_root:
        return None, f"vault root must be normalized (got {raw_root!r}, expected {norm!r})"
    if norm == "/":
        return None, "vault root cannot be '/'"
    return norm, None


def validate_vault_dir(
    raw_path: Any, vault_root: str | None = DEFAULT_VAULT_ROOT
) -> tuple[str | None, str | None]:
    if not isinstance(raw_path, str) or not raw_path:
        return None, "vault directory must be a non-empty string"
    surr = has_surrogate_or_unencodable(raw_path)
    if surr:
        return None, f"vault directory invalid unicode: {surr}"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_path):
        return None, "vault directory must not contain control or NUL characters"
    if any(ch in GLOB_CHARS for ch in raw_path):
        return None, f"vault directory must not contain glob characters: {raw_path}"
    if "\\" in raw_path:
        # Decision #24: the path goes on the computer's rrsync command line, where rsync versions read a
        # backslash differently (tests/test_vault_live.py); names inside a unit are filter rules (rsync_literal).
        return None, f"vault directory must not contain a backslash: {raw_path}"
    if not raw_path.startswith("/"):
        return None, f"vault directory must be absolute: {raw_path}"
    if ".." in raw_path.split("/"):
        return None, f"vault directory must not contain '..': {raw_path}"
    norm = posixpath.normpath(raw_path)
    if norm != raw_path:
        return None, f"vault directory must be normalized (got {raw_path!r}, expected {norm!r})"
    if norm == "/":
        return None, "vault directory cannot be '/'"
    if vault_root is not None:
        clean_root, r_err = validate_vault_root(vault_root)
        if r_err or clean_root is None:
            return None, r_err or "invalid vault root"
        prefix = f"{clean_root}/"
        if not raw_path.startswith(prefix):
            return None, f"vault directory must be under {prefix}: {raw_path}"
    return raw_path, None


def validate_vault_config(
    raw_vault: Any, *, expected_root: str | None = None
) -> tuple[dict[str, Any] | None, str | None]:
    """Canonical vault config validator (the one copy used by admin, agent, sync, and snap)."""
    if not isinstance(raw_vault, dict):
        return None, "vault section must be a JSON object"
    surr_err = has_surrogate_or_unencodable(raw_vault)
    if surr_err:
        return None, f"vault config invalid unicode: {surr_err}"

    unknown_keys = sorted(set(raw_vault.keys()) - ALLOWED_VAULT_KEYS)
    if unknown_keys:
        return None, f"unknown vault config keys: {unknown_keys}"

    source_name_val: str | None = None
    if "source_name" in raw_vault and raw_vault["source_name"] is not None:
        sn, sn_err = validate_source_name(raw_vault["source_name"])
        if sn_err or sn is None:
            return None, f"vault.source_name: {sn_err}"
        source_name_val = sn

    raw_root = raw_vault.get("root", DEFAULT_VAULT_ROOT)
    cfg_root, root_err = validate_vault_root(raw_root)
    if root_err or cfg_root is None:
        return None, root_err or "invalid vault.root"

    if expected_root is not None:
        clean_expected, exp_err = validate_vault_root(expected_root)
        if exp_err or clean_expected is None:
            return None, exp_err or "invalid expected_root"
        if "root" in raw_vault and cfg_root != clean_expected:
            return (
                None,
                f"vault.root ({cfg_root}) does not match expected rrsync_root ({clean_expected})",
            )
        effective_root = clean_expected
    else:
        effective_root = cfg_root

    raw_dirs = raw_vault.get("dirs")
    # An empty list is valid: the vault then syncs nothing and takes no snapshot ("empty").
    if not isinstance(raw_dirs, list) or len(raw_dirs) > VAULT_MAX_DIRS:
        return None, f"vault.dirs must be a list of at most {VAULT_MAX_DIRS} paths"
    dirs: list[str] = []
    for d in raw_dirs:
        norm_d, err = validate_vault_dir(d, vault_root=effective_root)
        if err or norm_d is None:
            return None, err or "invalid vault directory"
        for existing in dirs:
            if paths_overlap(norm_d, existing):
                return None, f"vault directories overlap: {norm_d} and {existing}"
        dirs.append(norm_d)
    dir_set = set(dirs)

    raw_excl = raw_vault.get("exclude")
    if not isinstance(raw_excl, list) or len(raw_excl) > VAULT_MAX_EXCLUDES:
        return None, f"vault.exclude must be a list of at most {VAULT_MAX_EXCLUDES} patterns"
    excludes: list[str] = []
    seen_excl: set[str] = set()
    for pat in raw_excl:
        err = validate_exclude_pattern(pat)
        if err:
            return None, err
        if pat in seen_excl:
            return None, f"duplicate exclude pattern: {pat}"
        seen_excl.add(pat)
        excludes.append(pat)

    raw_dir_excl = raw_vault.get("dir_excludes", {})
    if not isinstance(raw_dir_excl, dict):
        return None, "vault.dir_excludes must be a JSON object"
    dir_excludes: dict[str, list[str]] = {}
    for d_key, pat_list in raw_dir_excl.items():
        if not isinstance(d_key, str) or d_key not in dir_set:
            return None, f"vault.dir_excludes key is not a configured directory: {d_key!r}"
        if not isinstance(pat_list, list) or len(pat_list) > VAULT_MAX_EXCLUDES:
            return (
                None,
                f"vault.dir_excludes[{d_key!r}] must be a list of at most {VAULT_MAX_EXCLUDES} patterns",
            )
        seen_dp: set[str] = set()
        clean_dp: list[str] = []
        for pat in pat_list:
            err = validate_exclude_pattern(pat)
            if err:
                return None, f"vault.dir_excludes[{d_key!r}]: {err}"
            if pat in seen_dp:
                return None, f"duplicate exclude pattern for {d_key}: {pat}"
            seen_dp.add(pat)
            clean_dp.append(pat)
        if clean_dp:
            dir_excludes[d_key] = clean_dp

    result: dict[str, Any] = {
        "root": effective_root,
        "dirs": dirs,
        "exclude": excludes,
        "dir_excludes": dir_excludes,
    }
    if source_name_val is not None:
        result["source_name"] = source_name_val

    for bkey in VAULT_BOOL_KEYS:
        val = raw_vault.get(bkey)
        if not isinstance(val, bool):
            return None, f"vault.{bkey} must be a boolean"
        result[bkey] = val

    for ikey, (lo, hi) in VAULT_INT_BOUNDS.items():
        val = raw_vault.get(ikey)
        if isinstance(val, bool) or not isinstance(val, int) or val < lo or val > hi:
            return None, f"vault.{ikey} must be an integer in [{lo}, {hi}]"
        result[ikey] = val

    return result, None


# ---- v2 live browsing: error codes shared by container, host and web page --------
# The single list of codes a live browse/preview request can end with.  The sync
# container emits them, code-vault-live and the gate pass them through, and
# vault_web/contract.py maps them to HTTP statuses for the page.  Text is what the
# page shows; it never contains file names or contents.
LIVE_ERRORS: dict[str, str] = {
    "offline": "电脑现在连不上（关机、断网或休眠）",
    "timeout": "读取超时，请稍后再试",
    "unreadable": "没有读取这个位置的权限",
    "not_found": "这个位置不存在了（可能已被删除或改名）",
    "outside_root": "这个位置不在可以浏览的根目录里",
    "is_link": "这是一个符号链接，不能展开或预览",
    "busy": "这台电脑同时读取的请求太多，请稍后再试",
    "unsupported_name": "路径里有反斜杠（\\），暂时不能在这里展开或预览；可以在上一层勾选它",
    "too_complex": "这一层内容太多，无法确认每一项是否会备份；可以在上一层勾选或取消整个文件夹",
}


# ---- v2: why a sync round failed (one fixed code per cause) ----------------------
# The container puts `[<code>] ` in front of every error it reports.  The host takes the
# first code into the report as `container sync failed (exit code N): <code>`, so the
# computer and the page learn the cause without any free text crossing over.
SYNC_ERROR_CODES: dict[str, str] = {
    "host_settings_invalid": "PVE 上保存的勾选在这一轮无效（没有改用电脑自己的目录）",
    "config_auth": "取配置时电脑拒绝了连接或回传程序运行失败（检查电脑上的 zfs-vault-agent）",
    "config_identity": "电脑报告的名字和登记的不一致",
    "config_invalid_no_cache": "电脑的保险库配置无效，也没有可用的上一份配置",
    "state_unreadable": "同步容器读不懂自己的状态文件",
    "mirror_prep": "准备镜像目录失败",
    "mirror_boundary": "镜像目录的挂载边界检查失败",
    "rsync_auth": "拉取时电脑拒绝了连接",
    "rsync_failed": "拉取文件失败",
    "run_marker": "写入本轮运行标记失败",
    "unexpected_exception": "同步容器内部出错",
    "sync_container_down": "同步容器没在运行，自动拉起也失败了",
}
SYNC_ERROR_TAG_RE = re.compile(r"^\[([a-z_]{1,40})\] ")


def tag_sync_error(code: str, text: str) -> str:
    if code not in SYNC_ERROR_CODES:
        raise ValueError(f"unknown sync error code: {code}")
    return f"[{code}] {text}"


def first_sync_error_code(errors: Any) -> str | None:
    """The cause of a failed round: the first error that carries a known code."""
    for text in errors if isinstance(errors, list) else []:
        m = SYNC_ERROR_TAG_RE.match(text) if isinstance(text, str) else None
        if m and m.group(1) in SYNC_ERROR_CODES:
            return m.group(1)
    return None


def extract_report_sync_error(errors: Any) -> str | None:
    """Structured sync error code from report.errors[0]'s trailing `: <code>` (only if in SYNC_ERROR_CODES)."""
    if not isinstance(errors, list) or not errors or not isinstance(errors[0], str):
        return None
    head, _, code = errors[0].rpartition(": ")
    return code if head and code in SYNC_ERROR_CODES else None


HOST_KEY_RE = re.compile(r"^(ssh-ed25519|ecdsa-sha2-nistp(256|384|521)|ssh-rsa) ([A-Za-z0-9+/]{32,1024}={0,2})$")


def host_key_fingerprint(key_line: str) -> str | None:
    """SHA256 fingerprint matching `ssh-keygen -l` (`SHA256:<digest> (<type>)`), or None if invalid."""
    if not isinstance(key_line, str):
        return None
    m = HOST_KEY_RE.fullmatch(key_line)
    if not m:
        return None
    try:
        blob = base64.b64decode(m.group(3), validate=True)
    except (binascii.Error, ValueError):
        return None
    digest = base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")
    return f"SHA256:{digest} ({m.group(1)})"


# ---- v2 selection: what of a computer is backed up (the PVE page is the authority) ----
# Canonical form (design §4.1): non-overlapping units below the computer's root, plus three
# global settings.  Names are stored raw (no leading "/", no escaping); they are turned into
# rsync rules only when a round compiles them (`unit_filter_rules`, one `rsync_literal` each).
# Identity, schedule and retention never come from here: they stay in the computer's config.
SELECTION_SCHEMA = 2
SELECTION_DOC_KEYS = ("schema", "revision", "updated_at", "globals", "units")
SELECTION_GLOBAL_KEYS = ("exclude", "keep_env", "respect_gitignore")
SELECTION_UNIT_KEYS = ("path", "include", "exclude")
MAX_UNIT_RULES = 200
RSYNC_WILDCARDS = frozenset("*?[")


def rsync_literal(name: str) -> str:
    """A raw name as an rsync pattern that matches only that name.

    rsync reads `\\` as an escape only in patterns that contain a wildcard, so a name without
    `* ? [` stays as it is; a name with one of them gets each of `\\ * ? [ ]` escaped.
    """
    if not any(ch in RSYNC_WILDCARDS for ch in name):
        return name
    return "".join("\\" + ch if ch in "\\*?[]" else ch for ch in name)


def _rel_name_error(raw: Any) -> str | None:
    """A unit-relative raw path: `a/b.txt` for a file, `a/b/` for a directory."""
    if not isinstance(raw, str) or not raw:
        return "selection names must be non-empty strings"
    if len(raw) > VAULT_MAX_PATTERN_LEN or has_surrogate_or_unencodable(raw):
        return f"selection name is too long or not valid text: {raw[:40]!r}"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return "selection names must not contain control characters"
    if raw.startswith("/"):
        return f"selection names are relative to their unit: {raw!r}"
    body = raw[:-1] if raw.endswith("/") else raw
    if any(part in ("", ".", "..") for part in body.split("/")):
        return f"selection name is not a clean relative path: {raw!r}"
    return None


SELECTION_ERROR_CODES = ("invalid", "last_unit", "nested_unit", "root_level_file")


def canonical_selection(raw: Any, *, root: str,
                        allow_empty: bool = False) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """The one validator of a PVE selection, used by intake when saving and by the container
    when a round applies it (same function, same input: the selection and the computer's root).

    Returns (clean, None, None) or (None, code, message); code is one of SELECTION_ERROR_CODES.
    The clean form is canonical: units sorted by path, every name list sorted by code point.
    Order is normalised; duplicates and everything else that is not a valid selection are refused.

    Phase 1 rules (design §4.1, §4.3): a unit lies strictly below the root and units never overlap;
    `include` is null (the whole folder) or a non-empty list of top-level names (a name with a `/`
    inside would be a second level: `nested_unit`); a unit at the root itself is a single file
    picked at the root (`root_level_file`) when it has an include list, otherwise just invalid;
    no exclude may name an included top-level item (the `+` rule would win and the page would
    show it as unchecked while it is backed up).

    `allow_empty` (review B1): no units at all is a selection to judge against (nothing saved yet:
    page_selection, live browsing), never one to save (`last_unit`; intake and rounds keep the default).
    """
    def bad(message: str, code: str = "invalid") -> tuple[None, str, str]:
        return None, code, message

    if not isinstance(raw, dict) or set(raw) != {"globals", "units"}:
        return bad("selection must be an object with exactly globals and units")
    glob, units = raw["globals"], raw["units"]
    if not isinstance(glob, dict) or set(glob) != set(SELECTION_GLOBAL_KEYS):
        return bad(f"selection globals must have exactly {list(SELECTION_GLOBAL_KEYS)}")
    excl = glob["exclude"]
    if not isinstance(excl, list) or len(excl) > VAULT_MAX_EXCLUDES:
        return bad(f"selection globals.exclude must be a list of at most {VAULT_MAX_EXCLUDES} patterns")
    for pat in excl:
        err = validate_exclude_pattern(pat)
        if err:
            return bad(err)
        if pat.startswith("/"):
            return bad(f"a global exclude applies to every unit and cannot be anchored with '/': {pat}")
    if len(set(excl)) != len(excl):
        return bad("duplicate global exclude pattern")
    for key in ("keep_env", "respect_gitignore"):
        if not isinstance(glob[key], bool):
            return bad(f"selection globals.{key} must be a boolean")
    if not isinstance(units, list) or len(units) > VAULT_MAX_DIRS:
        return bad(f"selection units must be a list of at most {VAULT_MAX_DIRS}")
    if not units and not allow_empty:
        return None, "last_unit", "at least one unit must stay selected"
    clean_root, root_err = validate_vault_root(root)
    if root_err or clean_root is None:
        return bad(root_err or "invalid vault root")
    clean_units: list[dict[str, Any]] = []
    for unit in units:
        if not isinstance(unit, dict) or set(unit) != set(SELECTION_UNIT_KEYS):
            return bad(f"selection units must have exactly {list(SELECTION_UNIT_KEYS)}")
        include, rules = unit["include"], unit["exclude"]
        if unit["path"] == clean_root:
            if include is not None:
                return bad("a single file directly in the root cannot be selected yet; select its folder", "root_level_file")
            return bad(f"the root {clean_root} itself cannot be a unit")
        path, err = validate_vault_dir(unit["path"], vault_root=clean_root)
        if err or path is None:
            return bad(err or "invalid unit path")
        for other in clean_units:
            if paths_overlap(path, other["path"]):
                return bad(f"selection units overlap: {path} and {other['path']}")
        if include is not None:
            if not isinstance(include, list) or not include or len(include) > MAX_UNIT_RULES:
                return bad(f"unit include must be null or a list of 1 to {MAX_UNIT_RULES} names (remove the unit instead)")
            for name in include:
                err = _rel_name_error(name)
                if err:
                    return bad(err)
                if "/" in name.rstrip("/"):
                    return bad(f"only top-level items of {path} can be included: {name!r}", "nested_unit")
            if len(set(include)) != len(include):
                return bad(f"duplicate include in unit {path}")
        if not isinstance(rules, list) or len(rules) > MAX_UNIT_RULES:
            return bad(f"unit exclude must be a list of at most {MAX_UNIT_RULES} names")
        for name in rules:
            err = _rel_name_error(name)
            if err:
                return bad(err)
        if len(set(rules)) != len(rules):
            return bad(f"duplicate exclude in unit {path}")
        both = {n.rstrip("/") for n in include or []} & {n.rstrip("/") for n in rules}
        if both:
            return bad(f"unit {path} both includes and excludes {sorted(both)[0]!r}")
        clean_units.append({"path": path, "include": sorted(include) if include is not None else None,
                            "exclude": sorted(rules)})
    return {"globals": {"exclude": sorted(excl), "keep_env": glob["keep_env"],
                        "respect_gitignore": glob["respect_gitignore"]},
            "units": sorted(clean_units, key=lambda u: u["path"])}, None, None


def selection_document(selection: dict[str, Any], revision: int, updated_at: str) -> dict[str, Any]:
    """The file intake saves as <web dir>/config/<name>.json (keys: SELECTION_DOC_KEYS)."""
    return {"schema": SELECTION_SCHEMA, "revision": revision, "updated_at": updated_at, **selection}


def host_input_bytes(payload: dict[str, Any]) -> bytes:
    """What code-vault-snap hands to `code-vault-sync --host-config-stdin` (read with MAX_HOST_INPUT_BYTES)."""
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def selection_size(selection: dict[str, Any], revision: int) -> int:
    """The larger of the two forms a saved selection takes on the host: the file intake writes and the
    input code-vault-snap passes to the container, with the longest "back up now" nonce beside it.
    Both are read with MAX_HOST_INPUT_BYTES, so a selection over that must be refused before saving."""
    saved = json_file_bytes(selection_document(selection, revision, iso_utc(0)))
    passed = host_input_bytes({"vault": None, "request_nonce": "n" * REQUEST_NONCE_MAX,
                               "selection": selection, "revision": revision})
    return max(len(saved), len(passed))


# Files whose content never goes to a browser, live or from history (design §12 #4, decision #17):
# no preview, no download; they are backed up as usual and the restore command recovers them.
# Matched on the file's own name, ignoring case (blocking too much is the safe side).
SENSITIVE_NAME_PATTERNS = (".env", ".env.*", "*.pem", "*.key", "id_rsa*", "id_ed25519*", "*.p12", ".netrc",
                           ".pgpass", ".git-credentials", ".npmrc", ".pypirc", "*.kdbx", "credentials*.json")


def history_entry_sensitive(name: str, entry_type: str) -> bool:
    """A history listing entry is marked sensitive when it is not a folder and its name is on the list:
    the same entries whose preview and download are refused (decision #17)."""
    return entry_type != "dir" and is_sensitive_name(name)


def is_sensitive_name(path: str) -> bool:
    name = posixpath.basename(path.rstrip("/")).lower()
    return any(fnmatch.fnmatchcase(name, pat) for pat in SENSITIVE_NAME_PATTERNS)


def _anchored(name: str) -> str:
    """A raw unit-relative name as an rsync pattern anchored at the unit (the transfer root): one
    rsync_literal per name, the directory slash kept outside the escaping."""
    body, slash = (name[:-1], "/") if name.endswith("/") else (name, "")
    return f"/{rsync_literal(body)}{slash}"


def unit_filter_rules(unit: dict[str, Any]) -> list[str]:
    """A unit's own rules as rsync filter rules, in order (design §4.2).

    Include mode: each included top-level item, then `- /*` (top level only, so deeper levels keep
    the usual rules, keep_env included); then the unit's excludes as `- /<name>`.  These go before
    keep_env and the global rules (build_rsync_filter_args, decision #18).

    Includes are strictly typed (decision #19): a folder `x/` is `+ /x/` (folders only); a file `x`
    is `- /x/` then `+ /x`, so a folder that later takes the file's name is not backed up.  Folders
    come first, so a unit including both `x/` and `x` keeps both.
    """
    out = []
    if unit["include"] is not None:
        folders = [name for name in unit["include"] if name.endswith("/")]
        files = [name for name in unit["include"] if not name.endswith("/")]
        out += [f"+ {_anchored(name)}" for name in folders]
        for name in files:
            out += [f"- {_anchored(name + '/')}", f"+ {_anchored(name)}"]
        out.append("- /*")
    out += [f"- {_anchored(name)}" for name in unit["exclude"]]
    return out


# ---- v2 selection: what a selection covers (§4.4) and the page's operations on it (§4.3) ----
# The page's draft logic (web/pve/app.js) does the same operations in the browser;
# tests/fixtures/selection_vectors.json is generated from these functions so both are checked
# against the same cases.  Only the selection's structure counts here: global excludes, built-in
# rules and .gitignore are applied by rsync and are not seen (design §4.4, known limitation).

def _rel_under(path: str, base: str) -> str | None:
    """`path` relative to `base` when it lies strictly below it, else None."""
    return path[len(base) + 1:] if path.startswith(base + "/") else None


def _name_matches(name: str, rel: str, is_dir: bool) -> bool:
    """Whether an exclude (`- /<name>`) matches `rel` itself or one of its folders (rsync never
    descends into a folder a rule matched).  `x/` matches only a folder; `x` matches a file or a
    folder, as rsync does: an exclude only ever backs up less.  Includes: _include_matches."""
    body = name.rstrip("/")
    if rel == body:
        return is_dir or not name.endswith("/")
    return rel.startswith(body + "/")


def _include_matches(name: str, rel: str, is_dir: bool) -> bool:
    """Whether an included top-level name covers `rel`, strictly by type (decision #19): a folder `x/`
    covers the folder x and everything in it; a file `x` covers only a file x (unit_filter_rules)."""
    if name.endswith("/"):
        return (rel == name[:-1] and is_dir) or rel.startswith(name)
    return rel == name and not is_dir


def _unit_of(units: list[dict[str, Any]], path: str) -> dict[str, Any] | None:
    return next((u for u in units if u["path"] == path or _rel_under(path, u["path"]) is not None), None)


def covered(path: str, units: list[dict[str, Any]], *, is_dir: bool) -> bool:
    """Whether the selection backs up `path`: inside a unit, included (include mode) and not excluded.
    A unit is a folder: a file that took a unit's path is not backed up (rsync is given `<unit>/`)."""
    unit = _unit_of(units, path)
    if unit is None:
        return False
    rel = _rel_under(path, unit["path"])
    if rel is None:
        return is_dir
    if unit["include"] is not None and not any(_include_matches(n, rel, is_dir) for n in unit["include"]):
        return False
    return not any(_name_matches(n, rel, is_dir) for n in unit["exclude"])


def sync_state(path: str, units: list[dict[str, Any]], *, is_dir: bool) -> str:
    """What a backed-up item is now: `active` while the applied selection still covers it (or it is
    a folder on the way to a unit), `stopped` when it only keeps its last version (design §4.4)."""
    if covered(path, units, is_dir=is_dir) or (is_dir and any(_rel_under(u["path"], path) is not None for u in units)):
        return "active"
    return "stopped"


# ---- v2 live browsing (design §2): limits, paths, the selection a listing is judged against ----
LIVE_PAGE_SIZE = 200                       # entries per page
LIVE_LIST_CAP = 20_000                     # entries of one folder at most; more is `too_many`
LIVE_PREVIEW_TEXT_BYTES = 256 * 1024       # whole text up to this size, otherwise `too_large`
LIVE_PREVIEW_IMAGE_BYTES = 2 * 1024 * 1024
LIVE_IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
                    ".webp": "image/webp"}
# What a preview says a file is (browse preview): its text or image, or why there is none
LIVE_PREVIEW_KINDS = ("text", "image", "binary", "link", "special", "sensitive", "too_large")
LIVE_REL_MAX_BYTES = 4096
# One live request crosses vault_web -> gate -> code-vault-live -> pct exec -> the container; each layer
# waits a little longer than the one below it, so the lowest one that gives up says why (`timeout`).
# One time budget for a live request, from the inside out (review st3 N3): each layer waits longer than everything
# below it, the time spent waiting for a slot included, so an answer on its way is never cut off by the layer above
# and a timeout is said by the layer that ran out of time.
LIVE_CONTAINER_SECONDS = 15                # the container's rsync calls for one request
LIVE_HOST_SECONDS = 22                     # code-vault-live waits for pct exec (container start-up on top)
LIVE_READ_SECONDS = 5                      # code-vault-live reads the request line (the gate sends it at once)
LIVE_QUEUE_SECONDS = 10                    # then waits this long at most for a free slot (`busy` after)
LIVE_HOST_TOTAL_SECONDS = LIVE_READ_SECONDS + LIVE_QUEUE_SECONDS + LIVE_HOST_SECONDS   # read, queue and run
LIVE_GATE_SECONDS = LIVE_HOST_TOTAL_SECONDS + 3   # the gate's deadline for its whole exchange with code-vault-live
LIVE_WEB_SECONDS = LIVE_GATE_SECONDS + 3   # vault_web waits for the gate (its socket timeout for every gate call)
LIVE_STDOUT_LIMITS = {"ls": 4 * 1024 * 1024, "preview": 3 * 1024 * 1024}   # one answer line at most
LIVE_SOCKET = "/run/code-vault-live/live.sock"
ROUND_REACHED = ("synced", "partial", "empty", "skipped_not_due", "failed")   # outcomes that may follow an answer


def round_reached(result: dict[str, Any]) -> bool:
    """Whether a round's validated container result shows that the computer answered it with its own config: the
    page's last_seen (review st3 B3, st3r T4).  One rule for every outcome, by where the config came from: the
    round ran with the config the computer sent this round (effective_config with using_fallback_config false).
    One that ran with the cached config (whether it then synced, found nothing to do, was not due or failed) or
    with none (unreachable, or failed before any config) did not.  Whether the round was a backup is the
    report's business, not this."""
    eff = result.get("effective_config")
    return result.get("outcome") in ROUND_REACHED and isinstance(eff, dict) and eff.get("using_fallback_config") is False


# What a new computer's own config excludes (deploy/pc/join.py DEFAULT_EXCLUDES, which runs on the computer before
# this module is there; kept equal by test_vault_selection.py):
# the globals of a computer that has no selection saved on the PVE page yet and no report either.
DEFAULT_SELECTION_GLOBALS = {
    "exclude": sorted([".pp/tmp/", "node_modules/", ".venv*/", "venv/", "__pycache__/", ".pytest_cache/",
                       ".mypy_cache/", ".ruff_cache/", ".gradle/", ".next/", ".turbo/", ".cache/"]),
    "keep_env": True,
    "respect_gitignore": True,
}


def validate_rel_path(raw: Any, *, allow_root: bool) -> tuple[str | None, str | None]:
    """A path below the computer's root as the page sends it: `projects/app`, `""` for the root.

    Every layer (vault_web, gate, code-vault-live, the container) checks with this one function; the
    computer's rrsync is the last guard.  No leading or trailing slash, no empty, `.` or `..` part, no
    control character (it would have to cross ssh as an argument), at most 255 bytes a part.
    """
    if not isinstance(raw, str) or has_surrogate_or_unencodable(raw):
        return None, "path must be a string"
    if raw == "":
        return ("", None) if allow_root else (None, "path is required")
    if len(raw.encode("utf-8")) > LIVE_REL_MAX_BYTES or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return None, "invalid path"
    parts = raw.split("/")
    if any(p in ("", ".", "..") or len(p.encode("utf-8")) > 255 for p in parts):
        return None, "invalid path"
    return raw, None


def saved_selection_revision(doc: Any) -> int | None:
    """The revision of the page's saved selection (intake's <web dir>/config/<name>.json), the one a save must
    start from; or None when the document is none of what intake writes, so nothing may be shown in its place or
    saved over it (review N5).  No document, and the empty start written before any save (schema 1: enrolment's,
    or the A page's), are revision 0; a selection document (SELECTION_SCHEMA) carries a positive revision."""
    if doc is None:
        return 0
    if not isinstance(doc, dict):
        return None
    if doc.get("schema") == 1:
        return 0
    revision = doc.get("revision")
    return revision if doc.get("schema") == SELECTION_SCHEMA and _is_strict_int(revision) and revision >= 1 else None


def page_selection(doc: Any, effective_config: Any, *, root: str) -> tuple[int, dict[str, Any], str | None]:
    """The selection the PVE page shows and live listings are judged against: (revision, canonical form, why the
    saved one cannot be used, or None).  Callers check page_selection_blocked first.

    A saved selection (intake's config document) as it is.  One saved that does not pass canonical_selection with
    the computer's root (the root changed on a rejoin, or the file was changed by hand) keeps its revision, so the
    page can save over it, and no units, with the reason (review N5): never taken for nothing saved, where every
    save would conflict.  The round refuses it alike (settings_error).  Nothing saved yet (revision 0): no units,
    and the globals the computer reports using (its effective config), else DEFAULT_SELECTION_GLOBALS.
    """
    revision = saved_selection_revision(doc)
    if revision is None:
        return 0, _start_selection(effective_config, root), "the saved selection is unreadable"
    if revision == 0:
        return 0, _start_selection(effective_config, root), None
    clean, _code, err = canonical_selection({"globals": doc.get("globals"), "units": doc.get("units")}, root=root)
    if clean is not None:
        return revision, clean, None
    own = canonical_selection({"globals": doc.get("globals"), "units": []}, root=root, allow_empty=True)[0]
    return revision, own or _start_selection(effective_config, root), err or "invalid selection"


def _start_selection(effective_config: Any, root: str) -> dict[str, Any]:
    glob = dict(DEFAULT_SELECTION_GLOBALS)
    if isinstance(effective_config, dict):
        glob.update({k: effective_config[k] for k in ("exclude", "keep_env", "respect_gitignore") if k in effective_config})
    clean = canonical_selection({"globals": glob, "units": []}, root=root, allow_empty=True)[0]
    return clean if clean is not None else canonical_selection(
        {"globals": DEFAULT_SELECTION_GLOBALS, "units": []}, root=root, allow_empty=True)[0]


def page_selection_blocked(doc: Any, *, config_unreadable: bool, status_unreadable: bool) -> str | None:
    """Why the page's selection cannot be told (review N2, N5), or None.  The saved one cannot be read, or is none
    of what intake writes (saved_selection_revision); or nothing is saved and the status that gives the computer's
    own globals cannot be read.  It is then neither shown nor used to judge a listing: never "nothing saved" in
    its place (intake refuses to overwrite it alike)."""
    if config_unreadable or saved_selection_revision(doc) is None:
        return "the saved selection is unreadable"
    if status_unreadable and saved_selection_revision(doc) == 0:
        return "nothing is saved and the status that gives the computer's own globals is unreadable"
    return None


def classify_filter_rules(unit: dict[str, Any] | None, under: str = "") -> list[str]:
    """The unit rules of the one rsync call that finds out why the items of a folder are hidden (design
    §2.2), the folder being `under` (relative to the unit, "" for the unit itself).

    Inside a top-level folder the unit includes, these are the backup's own rules (unit_filter_rules):
    the `+ /name/` that overrides .gitignore and the global excludes for that folder is there, and
    everything below it is judged in the backup's order (review B3).  Only the include of that folder
    (and of a file of the same name) is kept: another included folder would be walked as well, its items
    filling the call's output for nothing (review N6); rules anchored at other top-level names never
    decide anything below this one, so its items are judged the same.  Anywhere else only the unit's own
    excludes: an include-mode unit's `+ /name` and `- /*` are left out, so that .gitignore and the
    global excludes show as themselves and not as `pattern /*`; whether a top-level item is included is
    decided from the include list (live_entry_check)."""
    if unit is None:
        return []
    top = under.split("/", 1)[0]
    if under and unit["include"] is not None and f"{top}/" in unit["include"]:
        return unit_filter_rules({**unit, "include": [name for name in unit["include"] if name.rstrip("/") == top]})
    return [f"- {_anchored(name)}" for name in unit["exclude"]]


def unit_exclude_patterns(unit: dict[str, Any] | None) -> dict[str, str]:
    """rsync pattern (as -vv prints it) -> the raw name in the unit's exclude list."""
    return {_anchored(name): name for name in (unit or {}).get("exclude", [])}


def unit_containing(units: list[dict[str, Any]], path: str) -> dict[str, Any] | None:
    """The unit that is `path` or contains it."""
    return _unit_of(units, path)


def live_entry_check(units: list[dict[str, Any]], root: str, path: str, *, is_dir: bool,
                     hit: dict[str, str] | None) -> tuple[str, str | None, dict[str, str] | None]:
    """One live listing entry against the saved selection (design §2.2): (check, block_reason, excluded).

    `hit` is the rule that hides the entry in the classifying rsync call (by `builtin` for a global
    exclude, `gitignore`, `dir_rule` for the unit's own exclude), or None.
      a unit itself                          all, or partial when it has rules of its own;
      a top-level item an include-mode unit
        includes                             all whatever the rules say (the include wins, E1/D4),
                                             the rule it overrides is still shown;
      hidden by the unit's own exclude       none (the user's own uncheck; checking it again drops it);
      hidden by any other rule               blocked;
      not included (include mode)            none;
      inside a unit otherwise                all, or partial for a folder with excludes below it;
      outside every unit                     partial above a unit, blocked for a file at the root
                                             (phase 1) or a hidden item, else none.
    """
    unit = _unit_of(units, path)
    if unit is not None and unit["path"] == path:
        if is_dir:
            return ("all" if unit["include"] is None and not unit["exclude"] else "partial"), None, None
        unit = None             # a file that took a unit's path: not backed up, like any file there
    if unit is not None:
        rel = path[len(unit["path"]) + 1:]
        explicit = unit["include"] is not None and "/" not in rel and \
            any(_include_matches(n, rel, is_dir) for n in unit["include"])
        if not explicit and hit is not None:
            return ("none", None, hit) if hit["by"] == "dir_rule" else ("blocked", hit["by"], hit)
        if not explicit and not covered(path, [unit], is_dir=is_dir):
            return "none", None, None
        below = is_dir and any(n.startswith(rel + "/") for n in unit["exclude"])
        return ("partial" if below else "all"), None, hit
    if is_dir and any(_rel_under(u["path"], path) is not None for u in units):
        return "partial", None, None
    if not is_dir and posixpath.dirname(path) == root.rstrip("/"):
        return "blocked", "root_level_file", hit
    if hit is not None and hit["by"] != "dir_rule":
        return "blocked", hit["by"], hit
    return "none", None, None


def toggle_selection(selection: dict[str, Any], path: str, *, is_dir: bool, on: bool,
                     root: str) -> tuple[dict[str, Any] | None, str | None]:
    """One page operation on a canonical selection (design §4.3): check (`on`) or uncheck `path`.

    Returns (canonical selection, None) or (None, code), code one of SELECTION_ERROR_CODES.
    Unchecking what is not backed up, or checking what already is, changes nothing.
    """
    units = [{"path": u["path"], "include": None if u["include"] is None else list(u["include"]),
              "exclude": list(u["exclude"])} for u in selection["units"]]
    unit = _unit_of(units, path)
    rel = _rel_under(path, unit["path"]) if unit is not None else None
    if unit is not None and rel is None and not is_dir:
        # A file that took a unit's path is not backed up (`covered`): unchecking it changes nothing,
        # checking it is checking a file in the parent folder (which takes the unit in, keeping it).
        if not on:
            return canonical_selection(selection, root=root)[0], None
        unit = None
    if on and unit is not None and rel is None:
        unit["include"], unit["exclude"] = None, []      # the unit itself: the whole folder again
    elif on and unit is not None and rel is not None:
        if unit["include"] is not None and not any(_include_matches(n, rel, is_dir) for n in unit["include"]):
            top, _sep, below = rel.partition("/")
            unit["include"].append(f"{top}/" if below or is_dir else top)   # the whole top-level item
        # Checking an unchecked item, or something inside it, drops that one exclude: all of it is back.
        unit["exclude"] = [n for n in unit["exclude"]
                           if not (_name_matches(n, rel, is_dir) or (is_dir and n.startswith(rel + "/")))]
    elif on and (path == root or _rel_under(path, root) is None):
        return None, "invalid"
    elif on and is_dir:                                  # a new unit; the units below it are absorbed
        units = [u for u in units if _rel_under(u["path"], path) is None]
        units.append({"path": path, "include": None, "exclude": []})
    elif on:                                             # a file: its folder becomes an include-mode unit
        parent = posixpath.dirname(path)
        if parent == root:
            return None, "root_level_file"
        below = [u for u in units if _rel_under(u["path"], parent) is not None]
        if any(posixpath.dirname(u["path"]) != parent or u["include"] is not None for u in below):
            return None, "nested_unit"
        units = [u for u in units if _rel_under(u["path"], parent) is None]
        units.append({"path": parent,
                      "include": [posixpath.basename(u["path"]) + "/" for u in below] + [posixpath.basename(path)],
                      "exclude": [f"{posixpath.basename(u['path'])}/{n}" for u in below for n in u["exclude"]]})
    elif unit is None:                                   # a partly checked folder above units
        units = [u for u in units if _rel_under(u["path"], path) is None]
    elif rel is None:
        units.remove(unit)
    elif covered(path, [unit], is_dir=is_dir):
        top_item = next((n for n in unit["include"] or [] if n == (f"{rel}/" if is_dir else rel)), None)
        if top_item is not None:
            unit["include"].remove(top_item)
        else:
            unit["exclude"].append(f"{rel}/" if is_dir else rel)
        # The rules below `rel` go with it once no folder `rel` is backed up any more; while one still
        # is (a file and a folder of that name both included, and only the file unchecked), they stay.
        if not covered(path, [unit], is_dir=True):
            unit["exclude"] = [n for n in unit["exclude"] if n == f"{rel}/" or not n.startswith(rel + "/")]
        if unit["include"] == []:
            units.remove(unit)
    clean, code, _msg = canonical_selection({"globals": selection["globals"], "units": units}, root=root)
    return (clean, None) if clean is not None else (None, code)


def selection_notices(old: dict[str, Any], new: dict[str, Any]) -> list[dict[str, Any]]:
    """What the page shows before saving `new` over the saved `old` (design §4.3), from the two
    canonical selections alone, so the server and the page reach the same notices.

    absorbs_excludes  a new whole-folder unit takes in old units that had rules of their own;
    merge_gitignore   a new include-mode unit takes in old units (its .gitignore now reaches them);
    restore_deletes   an exclude of a unit is gone and that item is backed up again;
    adds_whole        an include-mode unit includes another folder (all of it).
    """
    out: list[dict[str, Any]] = []
    before_at = {u["path"]: u for u in old["units"]}
    for unit in new["units"]:
        path, before = unit["path"], before_at.get(unit["path"])
        if before is None:
            taken = [u for u in old["units"] if _rel_under(u["path"], path) is not None]
            if unit["include"] is not None and taken:
                out.append({"code": "merge_gitignore", "path": path, "affected": [u["path"] for u in taken]})
            ruled = [u["path"] for u in taken if u["include"] is not None or u["exclude"]]
            if unit["include"] is None and ruled:
                out.append({"code": "absorbs_excludes", "path": path, "affected": ruled})
            continue
        for name in before["exclude"]:
            target = f"{path}/{name.rstrip('/')}"
            if name not in unit["exclude"] and covered(target, [unit], is_dir=name.endswith("/")):
                out.append({"code": "restore_deletes", "path": target, "affected": []})
        if before["include"] is not None and unit["include"] is not None:
            out += [{"code": "adds_whole", "path": f"{path}/{name[:-1]}", "affected": []}
                    for name in unit["include"] if name.endswith("/") and name not in before["include"]]
    return sorted(out, key=lambda n: (n["path"], n["code"]))


def _anchors(units: list[dict[str, Any]]) -> set[str]:
    """Every unit path and every unit path + included or excluded name: where coverage can change."""
    out = set()
    for unit in units:
        out.add(unit["path"])
        out.update(f"{unit['path']}/{name.rstrip('/')}" for name in (unit["include"] or []) + unit["exclude"])
    return out


def _covers_more(more: list[dict[str, Any]], less: list[dict[str, Any]]) -> set[str]:
    """The places where `more` backs up something `less` does not, by structure (`covered`).

    Coverage only depends on where a path stands against the anchors (_anchors) of both, so a path
    equal to an anchor is probed as itself (file and folder), any other one like `<anchor above it>/
    <a name no rule mentions>`; a place is the anchor such a probe starts from."""
    found = set()
    for anchor in _anchors(more + less):
        fresh = f"{anchor}/\x00"       # no rule can name it (names have no control characters)
        if any(covered(p, more, is_dir=d) and not covered(p, less, is_dir=d)
               for p, d in ((anchor, False), (anchor, True), (fresh, False))):
            found.add(anchor)
    return found


def _outermost(places: set[str]) -> list[str]:
    return [p for p in sorted(places) if not any(p.startswith(q + "/") for q in places)]


def selection_widened(old: dict[str, Any] | None, new: dict[str, Any]) -> list[str]:
    """Where saving `new` over the saved `old` may back up something `old` did not (decisions #20, #21):
    the outermost such paths, sorted, each inside a unit of `new`; the page lists every one of them.
    Empty means `new` backs up only less.  No saved selection, or a global rule that lets more
    through (any removal counts): every unit of `new`.

    Per unit of `new`:
      a path no unit of `old` had: the unit itself (decision #21).  Its transfer root is new, so the
        .gitignore files above it and the rules anchored at the old root no longer apply there,
        whatever the structure says; the server cannot see the computer's files to tell.
      an included top-level item `old`'s unit at that path did not include: that item.  rsync lets an
        included item through before keep_env, the global excludes and .gitignore (unit_filter_rules).
      otherwise where the structure covers more than `old`'s unit (_covers_more).  An include-mode
        unit made whole is its own unit path.
    This one is a protection, so it is conservative; selection_narrowed, for display, is exact.
    """
    if old is None:
        return sorted(u["path"] for u in new["units"])
    go, gn = old["globals"], new["globals"]
    if set(go["exclude"]) - set(gn["exclude"]) or (gn["keep_env"] and not go["keep_env"]) \
            or (go["respect_gitignore"] and not gn["respect_gitignore"]):
        return sorted(u["path"] for u in new["units"])
    before_at = {u["path"]: u for u in old["units"]}
    found: set[str] = set()
    for unit in new["units"]:
        path, before = unit["path"], before_at.get(unit["path"])
        if before is None:
            found.add(path)
            continue
        found |= _covers_more([unit], [before])
        found.update(f"{path}/{name.rstrip('/')}" for name in unit["include"] or [] if name not in (before["include"] or []))
    return _outermost(found)


def selection_narrowed(old: dict[str, Any] | None, new: dict[str, Any]) -> list[str]:
    """Where saving `new` over the saved `old` stops backing up something `old` did (shown to the user,
    not a protection, so exact): the outermost places where `old`'s structure covers more than
    `new`'s (_covers_more), sorted.  A place is where the difference starts, as in selection_widened:
    unchecking projects and checking projects/app narrows at projects (all of it but app).  A global
    rule that lets less through narrows every unit both have.  Nothing saved: nothing narrows."""
    if old is None:
        return []
    found = _covers_more(old["units"], new["units"])
    go, gn = old["globals"], new["globals"]
    if set(gn["exclude"]) - set(go["exclude"]) or (go["keep_env"] and not gn["keep_env"]) \
            or (gn["respect_gitignore"] and not go["respect_gitignore"]):
        found.update({u["path"] for u in old["units"]} & {u["path"] for u in new["units"]})
    return _outermost(found)


def selection_widens(old: dict[str, Any] | None, new: dict[str, Any]) -> bool:
    """Whether saving `new` over the saved `old` may back up anything `old` did not (selection_widened).
    The page blocks such saves while the computer is offline (there only unchecking is allowed)."""
    return bool(selection_widened(old, new))


def selection_vault(pc_vault: dict[str, Any], selection: dict[str, Any], *, root: str) -> tuple[dict[str, Any] | None, str | None]:
    """The vault config a round runs with when the PVE page has a selection.

    What is synced comes only from the selection plus the container's own root; the computer's
    validated config supplies only identity and schedule.  The units' own excludes are
    not in here: they are compiled per unit with `unit_filter_rules`.
    """
    merged = {key: pc_vault[key] for key in ("source_name", "every_minutes")
              if key in pc_vault}
    merged.update(root=root, dirs=[u["path"] for u in selection["units"]], exclude=list(selection["globals"]["exclude"]),
                  dir_excludes={}, keep_env=selection["globals"]["keep_env"],
                  respect_gitignore=selection["globals"]["respect_gitignore"])
    return validate_vault_config(merged, expected_root=root)


def selection_from_vault_config(pc_vault: dict[str, Any], *, root: str) -> tuple[dict[str, Any] | None, str | None]:
    """The PVE selection that backs up exactly what a computer's own validated vault config does (design §9: the
    migration saves it as revision 1, so the page shows what is backed up instead of nothing): (selection, None),
    or (None, why in Chinese, for the person running install.sh).

    Every directory is a whole-folder unit.  Its excludes are the computer's per-directory rules, which its own
    page writes as anchored literal paths (`/a/b/`); without the leading `/` they are the unit's excludes.  The
    three globals are taken as they are.  What is made is checked rule by rule: for every directory, the rsync
    filters a round runs with the selection must be the computer's own, the excludes of a block in code-point
    order (each is a `-` rule, so their order decides nothing).  Anything a selection cannot say the same way
    gives None."""
    units = []
    for d in pc_vault["dirs"]:
        names = []
        for pat in pc_vault["dir_excludes"].get(d, []):
            if any(ch in RSYNC_WILDCARDS for ch in pat):
                return None, f"目录 {d} 的排除规则「{pat}」含通配符，页面上的勾选只能排除具体的文件或文件夹"
            if not pat.startswith("/") or pat == "/":
                return None, f"目录 {d} 的排除规则「{pat}」不是从这个目录开始的路径（开头没有 /），页面上的勾选表示不了"
            names.append(pat[1:])
        units.append({"path": d, "include": None, "exclude": names})
    for pat in pc_vault["exclude"]:
        if pat.startswith("/"):
            return None, f"全局排除规则「{pat}」以 / 开头（只排除根目录下的这一项），页面上的全局排除只能是不带 / 开头的规则"
    raw = {"globals": {"exclude": list(pc_vault["exclude"]), "keep_env": pc_vault["keep_env"],
                       "respect_gitignore": pc_vault["respect_gitignore"]}, "units": units}
    selection, _code, err = canonical_selection(raw, root=root)
    if selection is None:
        return None, f"页面上的勾选表示不了这份设置：{reason_zh(err or 'invalid selection')}"
    as_selection, _err = selection_vault(pc_vault, selection, root=root)
    own = {**pc_vault, "exclude": sorted(pc_vault["exclude"]),
           "dir_excludes": {d: sorted(p) for d, p in pc_vault["dir_excludes"].items()}}
    if as_selection is None or sorted(as_selection["dirs"]) != sorted(pc_vault["dirs"]) or any(
            build_rsync_filter_args(as_selection, u["path"], unit_filter_rules(u)) != build_rsync_filter_args(own, u["path"])
            for u in selection["units"]):
        return None, "按页面勾选编译出来的过滤规则和电脑现在的不完全相同"
    return selection, None


# ---- PVE-managed vault settings (part B) ----------------------------------
# The web page on PVE may change only which directories are synced and what is
# excluded.  Schedule and identity never come from the web; retention comes from nowhere (KEEP_ALL_DAYS).
HOST_VAULT_KEYS = ("dirs", "exclude", "dir_excludes")
DEFAULT_WEB_DIR = "/var/lib/code-vault/web"
MAX_HOST_INPUT_BYTES = 64 * 1024


def web_dir() -> str:
    """Directory shared between code-vault-snap, -intake, -gate and -live on the PVE host."""
    return os.environ.get("CODE_VAULT_WEB_DIR", DEFAULT_WEB_DIR)


def read_web_object(kind: str, name: str) -> tuple[dict[str, Any] | None, str | None]:
    """<web dir>/<kind>/<name>.json: (object, None); (None, None) when there is none; (None, why) when it
    is there but cannot be read as an object within MAX_WEB_FILE_BYTES (review N2: an unreadable file is
    never taken for a missing one; `why` names the file, for the host's own log only)."""
    data, _missing, err = safe_read_bounded_json(os.path.join(web_dir(), kind, f"{name}.json"),
                                                 max_bytes=MAX_WEB_FILE_BYTES)
    return (None, err) if err is not None else (data, None)


# What the page says when web_source_root is None: nothing is browsed, saved or backed up then (no "/" stands in).
NO_ROOT_TEXT = "还没有这台电脑的根目录，请在页面上重新加入这台电脑"


def source_root(info: Any, status: Any) -> str | None:
    """rrsync root of a computer from its records: the enrolment record (sources/<n>.json), else the config the
    last sync ran with (status/<n>.json effective_config); None: not known.  The one rule for the host
    (web_source_root) and for vault_web (Service._root, from the gate's copies of the same files; review st3 N4).
    A root that validate_vault_root refuses is not known either (review st3rr U5: an empty one browsed the history);
    nor does the last round's stand in for an enrolment record's that is there but not valid."""
    if isinstance(info, dict) and "root" in info:
        return validate_vault_root(info["root"])[0]
    eff = status.get("effective_config") if isinstance(status, dict) else None
    return validate_vault_root(eff.get("root"))[0] if isinstance(eff, dict) else None


def web_source_root(name: str) -> str | None:
    """source_root of a computer from its files in the web dir."""
    return source_root(read_web_object("sources", name)[0], read_web_object("status", name)[0])


def validate_host_vault(raw: Any, *, root: str) -> tuple[dict[str, Any] | None, str | None]:
    """Validate the PVE-managed part of a vault config (dirs / exclude / dir_excludes only)."""
    if not isinstance(raw, dict):
        return None, "host vault settings must be a JSON object"
    unknown = sorted(set(raw.keys()) - set(HOST_VAULT_KEYS))
    if unknown:
        return None, f"host vault settings may only contain {list(HOST_VAULT_KEYS)}; got {unknown}"
    # The schedule is not part of the PVE-managed settings; the placeholders below only
    # let the one canonical validator run and are dropped again before returning.
    probe = {"root": root, "dirs": raw.get("dirs", []), "exclude": raw.get("exclude", []),
             "dir_excludes": raw.get("dir_excludes", {}), "keep_env": False, "respect_gitignore": False,
             "every_minutes": VAULT_INT_BOUNDS["every_minutes"][0]}
    clean, err = validate_vault_config(probe, expected_root=root)
    if err or clean is None:
        return None, err or "invalid host vault settings"
    return {key: clean[key] for key in HOST_VAULT_KEYS}, None


def apply_host_vault(
    base: dict[str, Any], host_vault: dict[str, Any], *, expected_root: str
) -> tuple[dict[str, Any] | None, str | None]:
    """Replace dirs / exclude / dir_excludes of a validated vault config with the PVE-managed ones."""
    merged = {key: val for key, val in base.items() if key in ALLOWED_VAULT_KEYS}
    for key in HOST_VAULT_KEYS:
        if key in host_vault:
            merged[key] = host_vault[key]
    return validate_vault_config(merged, expected_root=expected_root)


# ---- Retention: the one rule -------------------------------------------------
def select_snapshots_to_keep(
    ordered: list[dict[str, Any]], current_age_seconds: int | float
) -> tuple[set[str], list[str]]:
    """Which vault snapshots stay: (names to keep, warnings for the host log).  Pure; no setting changes it.

    Every snapshot younger than KEEP_ALL_DAYS stays; of older ones the latest per day stays, for ever.
    Ages are on the host's monotonic clock (`age_clock`, taken after creation, so now - age_clock never
    overstates the true age) and a day is floor(age_clock / 86400):
    - the newest snapshot by createtxg always stays;
    - a snapshot still being stamped (`stamp_pending`), or whose `age_clock` is missing, invalid or ahead of
      now, stays (its age is unknown);
    - a snapshot whose day is uncertain stays: `age_lo` missing, invalid or after `age_clock`, `age_lo` and
      `age_clock` on different days (creation straddled midnight), or flagged `day_uncertain`.  It is left out
      of the per-day choice, so it never displaces a snapshot that surely belongs to that day;
    - per day the latest complete snapshot (by createtxg) stays, else the latest of any kind.
    """
    if not ordered:
        return set(), []
    by_txg = sorted(ordered, key=lambda item: (item["createtxg"], item["name"]))
    keep: set[str] = {by_txg[-1]["name"]}
    warnings: list[str] = []
    now_age = math.floor(current_age_seconds)
    latest_complete: dict[int, str] = {}
    latest_any: dict[int, str] = {}
    for item in by_txg:
        name = item["name"]
        if item.get("stamp_pending") is True:
            keep.add(name)
            continue
        age = item.get("age_clock")
        if not _is_strict_int(age) or age < 0 or age > now_age:
            keep.add(name)
            warnings.append(f"snapshot {name} has missing/invalid/future {ZFS_PROP_AGE_CLOCK} "
                            f"({item.get('age_clock_raw', age)!r}, current={now_age}); keeping it")
            continue
        lo = item.get("age_lo")
        if not _is_strict_int(lo) or lo < 0 or lo > age:
            keep.add(name)
            warnings.append(f"snapshot {name} has missing/invalid {ZFS_PROP_AGE_LO} "
                            f"({item.get('age_lo_raw', lo)!r}, age_clock={age}); keeping it")
            continue
        day_uncertain = item.get("day_uncertain") is True or lo // 86400 != age // 86400
        if day_uncertain or now_age - age <= KEEP_ALL_DAYS * 86400:
            keep.add(name)
        if day_uncertain:
            continue
        day = age // 86400
        latest_any[day] = name
        if item.get("complete") is True:
            latest_complete[day] = name
    keep.update(latest_complete.get(day, name) for day, name in latest_any.items())
    return keep, warnings


def validate_request_nonce(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.rstrip("\r\n")
    if not cleaned or len(cleaned.encode("utf-8", errors="ignore")) > MAX_REQUEST_NONCE_BYTES:
        return None
    if not REQUEST_NONCE_RE.fullmatch(cleaned):
        return None
    return cleaned


# A project's .pp/ holds its ppwiki memory (decisions, tasks, wiki, worktrees): backed up even where the project's
# .gitignore drops it, except what can be made again (decision #45).  After the global excludes, before .gitignore.
PP_EXCLUDES = (".pp/tmp/", ".pp/gate/", ".pp/logs/", ".pp/cache/")
PP_KEEP = ".pp/***"


def build_rsync_filter_args(vault_cfg: dict[str, Any], src_dir: str, unit_rules: list[str] | None = None) -> list[str]:
    """Filter order (rsync: first match wins): per-dir '-' -> keep_env '+' -> global '-' -> .pp '-' -> .pp '+'
    -> ':- .gitignore'.

    What the user excluded in this very directory (decision #18: an explicit uncheck) wins over keep_env;
    keep_env still wins over the global excludes and .gitignore.  The global excludes (node_modules/ in a
    worktree under .pp/wt/) still win inside .pp/; .gitignore does not reach into it.  `unit_rules`
    (compiled from a PVE selection unit) take the place of the computer's dir_excludes.
    """
    if unit_rules is not None:
        args = [f"--filter={rule}" for rule in unit_rules]
    else:
        args = [f"--filter=- {pat}" for pat in vault_cfg.get("dir_excludes", {}).get(src_dir, [])]
    if vault_cfg["keep_env"]:
        args.append("--filter=+ .env")
        args.append("--filter=+ .env.*")
    for pat in vault_cfg["exclude"]:
        args.append(f"--filter=- {pat}")
    args += [f"--filter=- {pat}" for pat in PP_EXCLUDES]
    args.append(f"--filter=+ {PP_KEEP}")
    if vault_cfg["respect_gitignore"]:
        args.append("--filter=:- .gitignore")
    return args


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def format_anomaly_reason(code: str, params: dict[str, int]) -> str:
    """Ruling #3 / vault-contract-r9.md Round 10: Render anomaly reason strictly from host fixed templates."""
    note = SELECTION_CHANGED_NOTE if params.get("selection_changed") else ""
    if code == "max_delete":
        return f"触发单次删除上限（max_delete={params['max_delete']}，rsync rc=25）{note}"
    if code == "missing_dir":
        where = "单元所在的文件夹" if params.get("include_unit") else "源目录"
        return f"{where}不存在或无法访问（rsync rc={params['rsync_rc']}）"
    if code == "partial_transfer":
        return f"部分文件传输失败（rsync rc={params['rsync_rc']}）"
    if code == "deleted_over_threshold":
        return f"本轮删除 {params['deleted_files']} 个文件，超过阈值 {params['threshold']}{note}"
    if code == "file_drop_over_threshold":
        return (
            f"文件总数由 {params['prev_files']} 降至 {params['files']}，"
            f"降幅超过阈值 {params['threshold']}"
        )
    if code == "empty_dir":
        return INCLUDE_EMPTY_REASON if params.get("include_unit") else "源目录为空"
    return "检测到同步异常"


def _validate_selected_sizes(raw: Any, root: str | None) -> tuple[dict[str, dict[str, int]], str | None]:
    if not isinstance(raw, dict) or len(raw) > MAX_SELECTED_SIZES:
        return {}, f"must be an object with at most {MAX_SELECTED_SIZES} entries"
    out: dict[str, dict[str, int]] = {}
    for path, size in raw.items():
        if not isinstance(path, str) or path != posixpath.normpath(path) or has_surrogate_or_unencodable(path) \
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in path) or len(path.encode("utf-8")) > 4096 \
                or not path.startswith(f"{root.rstrip('/')}/" if root else "/") or path == "/":
            return {}, f"bad path {path!r}"
        if not isinstance(size, dict) or set(size) != {"bytes", "files"} \
                or not all(_is_strict_int(v) and 0 <= v <= 10**18 for v in size.values()):
            return {}, f"bad size for {path!r}"
        out[path] = {"bytes": size["bytes"], "files": size["files"]}
    return out, None


def validate_sync_result(
    raw: Any,
    *,
    expected_source: str | None = None,
    expected_run_id: str | None = None,
    expected_root: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Strict B2/B7 contract validator for container stdout JSON from `code-vault-sync sync`."""
    if not isinstance(raw, dict):
        return None, "sync-result must be a JSON object"
    if not check_json_depth(raw):
        return None, "sync-result exceeds max JSON depth"
    surr_err = has_surrogate_or_unencodable(raw)
    if surr_err:
        return None, f"sync-result invalid unicode: {surr_err}"

    unknown = sorted(set(raw.keys()) - ALLOWED_SYNC_RESULT_KEYS)
    if unknown:
        return None, f"sync-result contains unknown keys: {unknown}"

    if raw.get("schema_version") != SYNC_RESULT_SCHEMA_VERSION or isinstance(raw.get("schema_version"), bool):
        return None, f"sync-result unsupported schema_version: {raw.get('schema_version')!r}"

    source_name, src_err = validate_source_name(raw.get("source"))
    if src_err or source_name is None:
        return None, f"sync-result invalid source: {src_err}"
    if expected_source is not None and source_name != expected_source:
        return (
            None,
            f"sync-result source mismatch: expected {expected_source!r}, got {source_name!r}",
        )

    run_id = raw.get("run_id")
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        return None, f"sync-result invalid run_id: {run_id!r}"
    if expected_run_id is not None and run_id != expected_run_id:
        return (
            None,
            f"sync-result run_id mismatch: expected {expected_run_id!r}, got {run_id!r}",
        )

    outcome = raw.get("outcome")
    if not isinstance(outcome, str) or outcome not in SYNC_OUTCOMES:
        return None, f"sync-result invalid outcome: {outcome!r}"

    started_at = raw.get("started_at")
    finished_at = raw.get("finished_at")
    for k, v in (("started_at", started_at), ("finished_at", finished_at)):
        if not isinstance(v, str) or not v or len(v) > 64 or any(ord(c) < 32 for c in v):
            return None, f"sync-result invalid {k}: {v!r}"

    synced = raw.get("synced")
    ok = raw.get("ok")
    if not isinstance(synced, bool) or not isinstance(ok, bool):
        return None, "sync-result synced and ok must be booleans"

    raw_unreach = raw.get("unreachable")
    unreachable: dict[str, Any] | None = None
    if raw_unreach is not None:
        if not isinstance(raw_unreach, dict) or set(raw_unreach.keys()) != {"since", "count", "last_attempt"}:
            return None, "sync-result invalid unreachable object"
        u_since = raw_unreach["since"]
        u_last = raw_unreach["last_attempt"]
        u_cnt = raw_unreach["count"]
        if (
            not isinstance(u_since, str)
            or not u_since
            or len(u_since) > 64
            or not isinstance(u_last, str)
            or not u_last
            or len(u_last) > 64
            or not _is_strict_int(u_cnt)
            or u_cnt < 1
            or u_cnt > 10_000_000
        ):
            return None, "sync-result invalid unreachable field values"
        unreachable = {"since": u_since, "count": u_cnt, "last_attempt": u_last}

    raw_dirs = raw.get("dirs")
    if not isinstance(raw_dirs, dict) or len(raw_dirs) > VAULT_MAX_DIRS:
        return None, f"sync-result dirs must be an object with at most {VAULT_MAX_DIRS} entries"
    dirs: dict[str, dict[str, Any]] = {}
    for d_key, d_val in raw_dirs.items():
        norm_d, d_err = validate_vault_dir(d_key, vault_root=expected_root)
        if d_err or norm_d is None:
            return None, f"sync-result invalid dir key {d_key!r}: {d_err}"
        if not isinstance(d_val, dict):
            return None, f"sync-result dir result must be object for {d_key}"
        extra_dk = set(d_val.keys()) - ALLOWED_DIR_RESULT_KEYS
        if extra_dk:
            return None, f"sync-result unknown dir fields for {d_key}: {sorted(extra_dk)}"
        clean_dv: dict[str, Any] = {}
        for rk in REQUIRED_DIR_STAT_KEYS:
            if rk not in d_val:
                return None, f"sync-result missing required stat field {rk!r} for {d_key}"
            v = d_val[rk]
            if not _is_strict_int(v) or v < 0:
                return None, f"sync-result invalid {rk} for {d_key}: {v!r}"
            clean_dv[rk] = v
        if "rsync_rc" not in d_val:
            return None, f"sync-result missing required rsync_rc for {d_key}"
        rc_val = d_val["rsync_rc"]
        if not _is_strict_int(rc_val) or rc_val < -1 or rc_val > 255:
            return None, f"sync-result invalid rsync_rc for {d_key}: {rc_val!r}"
        clean_dv["rsync_rc"] = rc_val
        if "error" in d_val and d_val["error"] is not None:
            err_s = d_val["error"]
            if not isinstance(err_s, str) or not err_s.strip() or len(err_s) > 500:
                return None, f"sync-result invalid dir error string for {d_key}"
            clean_dv["error"] = err_s
        dirs[norm_d] = clean_dv

    raw_anoms = raw.get("anomalies")
    if not isinstance(raw_anoms, list) or len(raw_anoms) > 100:
        return None, "sync-result anomalies must be a list of at most 100 items"
    anomalies: list[dict[str, Any]] = []
    for item in raw_anoms:
        if not isinstance(item, dict):
            return None, "sync-result anomaly entry must be a JSON object"
        extra_ak = set(item.keys()) - {"dir", "code", "params", "reason"}
        if extra_ak or "dir" not in item or "code" not in item or "params" not in item:
            return None, "sync-result anomaly entry must contain structured {'dir', 'code', 'params'}"
        norm_ad, ad_err = validate_vault_dir(item["dir"], vault_root=expected_root)
        if ad_err or norm_ad is None:
            return None, f"sync-result invalid anomaly dir: {ad_err}"
        code = item["code"]
        if not isinstance(code, str) or code not in ANOMALY_PARAM_SPECS:
            return None, f"sync-result invalid anomaly code: {code!r}"
        raw_params = item["params"]
        req_keys = ANOMALY_PARAM_SPECS[code]
        opt_keys = tuple(k for k in ANOMALY_OPTIONAL_PARAMS.get(code, ()) if isinstance(raw_params, dict) and k in raw_params)
        if not isinstance(raw_params, dict) or set(raw_params.keys()) != set(req_keys) | set(opt_keys):
            return None, f"sync-result anomaly params mismatch for code {code!r}"
        if any(raw_params[k] != 1 or not _is_strict_int(raw_params[k]) for k in opt_keys):
            return None, f"sync-result anomaly optional params must be 1 for code {code!r}"
        clean_params: dict[str, int] = {k: 1 for k in opt_keys}
        for pk in req_keys:
            pv = raw_params[pk]
            if not _is_strict_int(pv):
                return None, f"sync-result anomaly param {pk!r} must be integer"
            if pk == "rsync_rc":
                if pv < -1 or pv > 255:
                    return None, f"sync-result anomaly param rsync_rc out of range: {pv!r}"
            elif pv < 0 or pv > 10_000_000_000:
                return None, f"sync-result anomaly param {pk!r} out of range: {pv!r}"
            clean_params[pk] = pv
        # Any container-supplied free-text `reason` is intentionally stripped (host renders fixed template)!
        anomalies.append({"dir": norm_ad, "code": code, "params": clean_params})

    raw_stale = raw.get("stale_subtrees", [])
    if not isinstance(raw_stale, list) or len(raw_stale) > 200:
        return None, "sync-result stale_subtrees must be a list of at most 200 items"
    stale_subtrees: list[str] = []
    for s in raw_stale:
        norm_s, s_err = validate_vault_dir(s, vault_root=expected_root)
        if s_err or norm_s is None:
            return None, f"sync-result invalid stale_subtree: {s_err}"
        stale_subtrees.append(norm_s)

    # v2: the PVE selection revision this round ran with (absent or null: the computer's own config)
    applied_revision = raw.get("applied_revision")
    if applied_revision is not None and (not _is_strict_int(applied_revision) or applied_revision < 1):
        return None, f"sync-result invalid applied_revision: {applied_revision!r}"
    selected_sizes, sizes_err = _validate_selected_sizes(raw.get("selected_sizes", {}), expected_root)
    if sizes_err:
        return None, f"sync-result invalid selected_sizes: {sizes_err}"

    raw_eff = raw.get("effective_config")
    effective_config: dict[str, Any] | None = None
    if raw_eff is not None:
        if not isinstance(raw_eff, dict):
            return None, "sync-result effective_config must be an object or null"
        using_fb = raw_eff.get("using_fallback_config", False)
        if not isinstance(using_fb, bool):
            return None, "sync-result effective_config.using_fallback_config must be boolean"
        vault_part = {k: v for k, v in raw_eff.items() if k != "using_fallback_config"}
        val_eff, eff_err = validate_vault_config(vault_part, expected_root=expected_root)
        if eff_err or val_eff is None:
            return None, f"sync-result invalid effective_config: {eff_err}"
        # Ruling #6 (B4/B5): ALL structured source fields MUST match current source!
        eff_sn = val_eff.get("source_name")
        if eff_sn != source_name:
            return (
                None,
                f"sync-result effective_config.source_name mismatch: expected {source_name!r}, got {eff_sn!r}",
            )
        effective_config = dict(val_eff)
        effective_config["using_fallback_config"] = using_fb

    warnings_out: list[str] = []
    errors_out: list[str] = []
    for field_name, target_list in (("warnings", warnings_out), ("errors", errors_out)):
        raw_list = raw.get(field_name)
        if not isinstance(raw_list, list) or len(raw_list) > 100:
            return None, f"sync-result {field_name} must be a list of at most 100 strings"
        for msg in raw_list:
            if not isinstance(msg, str) or len(msg) > 500:
                return None, f"sync-result invalid item in {field_name}"
            target_list.append(msg)

    truncated = raw.get("truncated", False)
    if not isinstance(truncated, bool):
        return None, "sync-result truncated must be a boolean"
    raw_tf = raw.get("truncated_fields", [])
    if (
        not isinstance(raw_tf, list)
        or len(raw_tf) > 20
        or not all(isinstance(x, str) and x in ALLOWED_SYNC_TRUNCATED_FIELDS for x in raw_tf)
    ):
        return None, f"sync-result truncated_fields must contain only values in {sorted(ALLOWED_SYNC_TRUNCATED_FIELDS)}"
    truncated_fields = list(raw_tf)

    if effective_config is not None:
        cfg_dirs_check = set(effective_config["dirs"])
        for a_item in anomalies:
            if a_item["dir"] not in cfg_dirs_check:
                return (
                    None,
                    f"sync-result anomaly dir {a_item['dir']!r} is not in effective_config.dirs",
                )

    # B2: Strict cross-field self-consistency checks by outcome!
    if outcome == "synced":
        if not (synced is True and ok is True):
            return None, "sync-result inconsistent: outcome='synced' requires synced=true and ok=true"
        if unreachable is not None:
            return None, "sync-result inconsistent: outcome='synced' cannot have unreachable"
        if errors_out or anomalies:
            return None, "sync-result inconsistent: outcome='synced' cannot have errors or anomalies"
        if effective_config is None:
            return None, "sync-result inconsistent: outcome='synced' requires effective_config"
        cfg_dirs = set(effective_config["dirs"])
        if not dirs or set(dirs.keys()) != cfg_dirs:
            return (
                None,
                f"sync-result inconsistent: dirs keys ({sorted(dirs.keys())}) must exactly match effective_config.dirs ({sorted(cfg_dirs)})",
            )
        for d_key, d_res in dirs.items():
            if d_res["rsync_rc"] not in (0, 24):
                return (
                    None,
                    f"sync-result inconsistent: outcome='synced' requires rsync_rc in (0, 24) for {d_key}, got {d_res['rsync_rc']}",
                )
            if d_res.get("error"):
                return (
                    None,
                    f"sync-result inconsistent: outcome='synced' cannot carry dir error for {d_key}",
                )
    elif outcome == "partial":
        if not (synced is True and ok is False):
            return None, "sync-result inconsistent: outcome='partial' requires synced=true and ok=false"
        if unreachable is not None:
            return None, "sync-result inconsistent: outcome='partial' cannot have unreachable"
        if effective_config is None:
            return None, "sync-result inconsistent: outcome='partial' requires effective_config"
        cfg_dirs = set(effective_config["dirs"])
        if not dirs or set(dirs.keys()) != cfg_dirs:
            return (
                None,
                f"sync-result inconsistent: outcome='partial' dirs ({sorted(dirs.keys())}) must match effective_config.dirs ({sorted(cfg_dirs)})",
            )
        ok_dirs = 0
        failed_dirs = 0
        for d_key, d_res in dirs.items():
            if d_res["rsync_rc"] in (0, 24):
                ok_dirs += 1
            else:
                failed_dirs += 1
                if not d_res.get("error"):
                    return (
                        None,
                        f"sync-result inconsistent: outcome='partial' non-ok dir {d_key} (rc={d_res['rsync_rc']}) missing explicit error",
                    )
        if ok_dirs < 1:
            return (
                None,
                "sync-result inconsistent: outcome='partial' requires at least one dir with rsync_rc in (0, 24)",
            )
        if failed_dirs == 0 and not errors_out and not anomalies:
            return (
                None,
                "sync-result inconsistent: outcome='partial' requires at least one failed dir, error, or anomaly",
            )
    elif outcome == "skipped_not_due":
        if not (synced is False and ok is True):
            return None, "sync-result inconsistent: outcome='skipped_not_due' requires synced=false and ok=true"
        if unreachable is not None or dirs or errors_out or anomalies:
            return None, "sync-result inconsistent: outcome='skipped_not_due' must have empty dirs/errors/anomalies and unreachable=null"
    elif outcome == "empty":
        if not (synced is False and ok is True):
            return None, "sync-result inconsistent: outcome='empty' requires synced=false and ok=true"
        if unreachable is not None or dirs or errors_out or anomalies:
            return None, "sync-result inconsistent: outcome='empty' must have empty dirs/errors/anomalies and unreachable=null"
        if effective_config is None or effective_config["dirs"]:
            return None, "sync-result inconsistent: outcome='empty' requires effective_config with no dirs"
    elif outcome == "unreachable":
        if not (synced is False and ok is True):
            return None, "sync-result inconsistent: outcome='unreachable' requires synced=false and ok=true"
        if unreachable is None:
            return None, "sync-result inconsistent: outcome='unreachable' requires unreachable object"
        if errors_out or anomalies:
            return None, "sync-result inconsistent: outcome='unreachable' cannot have errors or anomalies"
    elif outcome == "failed":
        if not (synced is False and ok is False):
            return None, "sync-result inconsistent: outcome='failed' requires synced=false and ok=false"
        if unreachable is not None:
            return None, "sync-result inconsistent: outcome='failed' cannot have unreachable"
        if not errors_out and not anomalies:
            return None, "sync-result inconsistent: outcome='failed' requires non-empty errors or anomalies"

    return {
        "schema_version": SYNC_RESULT_SCHEMA_VERSION,
        "source": source_name,
        "run_id": run_id,
        "outcome": outcome,
        "started_at": started_at,
        "finished_at": finished_at,
        "synced": synced,
        "ok": ok,
        "unreachable": unreachable,
        "dirs": dirs,
        "anomalies": anomalies,
        "stale_subtrees": stale_subtrees,
        "applied_revision": applied_revision,
        "selected_sizes": selected_sizes,
        "effective_config": effective_config,
        "warnings": warnings_out,
        "errors": errors_out,
        "truncated": truncated,
        "truncated_fields": truncated_fields,
    }, None


def validate_vault_report(
    raw: Any,
    *,
    expected_source: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate a round record (status/<name>.json "report") strictly per its contract (schema_version=4).

    The host writes one at the end of every round that ran (synced, partial, failed, empty) and the PVE page
    reads it; it is never sent anywhere else."""
    if not isinstance(raw, dict):
        return None, "report payload must be a JSON object"
    if not check_json_depth(raw):
        return None, "report payload exceeds max JSON depth"
    surr_err = has_surrogate_or_unencodable(raw)
    if surr_err:
        return None, f"report invalid unicode: {surr_err}"

    # The version first: a record from other program versions gets the version message, not a key list.
    sv = raw.get("schema_version")
    if isinstance(sv, bool) or sv != REPORT_SCHEMA_VERSION:
        return None, f"report unsupported schema_version: {sv!r} (expected {REPORT_SCHEMA_VERSION})"

    unknown = sorted(set(raw.keys()) - ALLOWED_REPORT_KEYS)
    if unknown:
        return None, f"report contains unknown keys: {unknown}"
    missing = sorted(ALLOWED_REPORT_KEYS - set(raw.keys()))
    if missing:
        return None, f"report missing required keys: {missing}"

    src_name, src_err = validate_source_name(raw.get("source"))
    if src_err or src_name is None:
        return None, f"report invalid source: {src_err}"
    if expected_source is not None and src_name != expected_source:
        return None, f"report source mismatch: expected {expected_source!r}, got {src_name!r}"

    run_id = raw.get("run_id")
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        return None, f"report invalid run_id: {run_id!r}"

    host_time = raw.get("host_time")
    if parse_iso_utc(host_time) is None:
        return None, f"report invalid host_time: {host_time!r}"

    status = raw.get("status")
    if not isinstance(status, str) or status not in REPORT_STATUSES:
        return None, f"report invalid status: {status!r}"

    ok = raw.get("ok")
    if not isinstance(ok, bool):
        return None, "report ok must be a boolean"
    expected_ok = status == "backed_up"
    if ok is not expected_ok:
        return None, f"report inconsistent ok={ok!r} for status={status!r} (must be {expected_ok!r})"

    for ts_field in ("last_success", "last_snapshot"):
        val = raw.get(ts_field)
        if val is not None and parse_iso_utc(val) is None:
            return None, f"report invalid {ts_field}: {val!r}"

    snaps = raw.get("snapshots")
    if not isinstance(snaps, list) or len(snaps) > MAX_REPORT_SNAPSHOTS:
        return None, f"report snapshots must be a list of at most {MAX_REPORT_SNAPSHOTS} entries"
    for item in snaps:
        if not isinstance(item, dict) or set(item.keys()) != {"name", "creation", "complete"}:
            return None, "report snapshot entry must have exact keys {'name', 'creation', 'complete'}"
        if not isinstance(item["name"], str) or not item["name"] or len(item["name"]) > 128:
            return None, "report snapshot entry has invalid name"
        if parse_iso_utc(item["creation"]) is None:
            return None, f"report snapshot entry has invalid creation: {item['creation']!r}"
        if not isinstance(item["complete"], bool):
            return None, "report snapshot entry complete must be a boolean"

    anoms = raw.get("anomalies")
    if not isinstance(anoms, list) or len(anoms) > 100:
        return None, "report anomalies must be a list of at most 100 entries"
    for a in anoms:
        if not isinstance(a, dict) or set(a.keys()) != {"dir", "reason", "last_snapshot_before", "recoverable_until"}:
            return None, "report anomaly entry must have exact keys {'dir', 'reason', 'last_snapshot_before', 'recoverable_until'}"
        if not isinstance(a["dir"], str) or not a["dir"] or len(a["dir"]) > 512:
            return None, "report anomaly has invalid dir"
        if not isinstance(a["reason"], str) or not a["reason"] or len(a["reason"]) > 500:
            return None, "report anomaly has invalid reason"
        for af in ("last_snapshot_before", "recoverable_until"):
            if a[af] is not None and parse_iso_utc(a[af]) is None:
                return None, f"report anomaly has invalid {af}: {a[af]!r}"

    errs = raw.get("errors")
    if not isinstance(errs, list) or len(errs) > 100 or not all(isinstance(e, str) and len(e) <= 500 for e in errs):
        return None, "report errors must be a list of at most 100 strings"

    eff = raw.get("effective_config")
    if not isinstance(eff, dict) or set(eff.keys()) != ALLOWED_REPORT_EFFECTIVE_CONFIG_KEYS:
        return None, "report effective_config must have exact contract keys"
    if eff["every_minutes"] is not None:
        if not _is_strict_int(eff["every_minutes"]) or eff["every_minutes"] < 10 or eff["every_minutes"] > 1440:
            return None, f"report effective_config.every_minutes out of range: {eff['every_minutes']!r}"
    if not isinstance(eff["dirs"], list) or len(eff["dirs"]) > VAULT_MAX_DIRS or not all(isinstance(d, str) and d.startswith("/") for d in eff["dirs"]):
        return None, "report effective_config.dirs invalid"
    if not isinstance(eff["using_fallback_config"], bool):
        return None, "report effective_config.using_fallback_config must be boolean"

    if not isinstance(raw.get("truncated"), bool):
        return None, "report truncated must be a boolean"
    tf = raw.get("truncated_fields")
    if (
        not isinstance(tf, list)
        or len(tf) > 20
        or not all(isinstance(x, str) and x in ALLOWED_REPORT_TRUNCATED_FIELDS for x in tf)
    ):
        return None, f"report truncated_fields must contain only values in {sorted(ALLOWED_REPORT_TRUNCATED_FIELDS)}"

    eff_dir_set = set(eff["dirs"])
    for a in anoms:
        if eff_dir_set:
            if a["dir"] not in eff_dir_set:
                return None, f"report anomaly dir {a['dir']!r} is not in effective_config.dirs"
        else:
            return None, "report cannot include anomalies when effective_config.dirs is empty"

    # 保险库为空（A2）：empty 只在目录列表为空时出现，不带错误；有同步结论（backed_up / partial）时目录列表不能为空。
    if status == "empty":
        if eff["dirs"] or errs:
            return None, "report status=empty requires empty effective_config.dirs and no errors"
    elif status in ("backed_up", "partial") and not eff["dirs"]:
        return None, f"report status={status} requires non-empty effective_config.dirs"

    # 契约补充：backed_up 必有完整快照，last_success 等于 snapshots[] 中第一个 complete 条目的 creation（按列表顺序）。
    if status == "backed_up":
        first_complete_dt = next((parse_iso_utc(s["creation"]) for s in snaps if s["complete"]), None)
        last_success_dt = parse_iso_utc(raw.get("last_success"))
        if last_success_dt is None or first_complete_dt is None:
            return None, "report status=backed_up requires last_success and a complete snapshot"
        if last_success_dt != first_complete_dt:
            return None, "report last_success does not match the newest complete snapshot"

    return raw, None


def shed_selected_sizes(obj: dict[str, Any], unit_paths: set[str],
                        fits: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
    """Design §5 sizes are optional, the rest of `obj` is not (review S6): when `obj` does not fit,
    the sizes of a unit's included items go first, then the units' own.  Returns `obj` itself when it
    fits, else a copy with fewer sizes (which may still not fit: the caller refuses it then)."""
    sizes = obj.get("selected_sizes")
    if fits(obj) or not isinstance(sizes, dict) or not sizes:
        return obj
    units_only = {p: v for p, v in sizes.items() if p in unit_paths}
    if len(units_only) < len(sizes):
        trimmed = {**obj, "selected_sizes": units_only}
        if fits(trimmed):
            return trimmed
    return {**obj, "selected_sizes": {}}


def serialize_bounded_json(
    payload_obj: dict[str, Any],
    *,
    max_bytes: int,
    fallback_factory: Callable[[int], dict[str, Any]],
    compact_only: bool = False,
) -> tuple[dict[str, Any], bytes, bool]:
    """B8: Hard-bound actual serialized UTF-8 byte size <= max_bytes.

    Truncates bounded list fields with `truncated=True` + `truncated_fields`.
    `snapshots` is ordered newest-to-oldest, so truncation preserves the newest prefix `[:cap]`.
    If even compact serialization exceeds max_bytes, NEVER emits an oversized or false-success object;
    instead emits a tiny deterministic failure object built by `fallback_factory(actual_bytes)`.
    Returns (final_dict, utf8_bytes, used_fallback_bool).
    """
    obj = dict(payload_obj)
    trunc_fields: list[str] = list(obj.get("truncated_fields", []))

    def _mark(field: str) -> None:
        if field not in trunc_fields:
            trunc_fields.append(field)

    # Initial per-field item caps with truncation tracking.
    caps = (
        ("warnings", 100),
        ("errors", 100),
        ("anomalies", 100),
        ("stale_subtrees", 200),
        ("snapshots", MAX_REPORT_SNAPSHOTS),
    )
    for field, cap in caps:
        if isinstance(obj.get(field), list) and len(obj[field]) > cap:
            obj[field] = list(obj[field])[:cap]
            _mark(field)

    if isinstance(obj.get("warnings"), list):
        obj["warnings"] = [str(w)[:500] for w in obj["warnings"]]
    if isinstance(obj.get("errors"), list):
        obj["errors"] = [str(e)[:500] for e in obj["errors"]]
    if isinstance(obj.get("anomalies"), list):
        cleaned_a = []
        for a in obj["anomalies"]:
            if isinstance(a, dict):
                ca = dict(a)
                if "reason" in ca:
                    ca["reason"] = str(ca["reason"])[:500]
                cleaned_a.append(ca)
        obj["anomalies"] = cleaned_a

    obj["truncated"] = bool(trunc_fields) or bool(obj.get("truncated", False))
    obj["truncated_fields"] = trunc_fields

    def _encode(d: dict[str, Any], *, compact: bool = False) -> bytes:
        if compact or compact_only:
            return (json.dumps(d, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode(
                "utf-8", errors="strict"
            )
        return (json.dumps(d, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode(
            "utf-8", errors="strict"
        )

    raw = _encode(obj, compact=compact_only)
    if len(raw) <= max_bytes:
        return obj, raw, False

    # Progressive truncation of variable-length history/message lists (snapshots keeps newest prefix).
    for field, target_len in (
        ("snapshots", 50),
        ("stale_subtrees", 50),
        ("warnings", 20),
        ("errors", 20),
        ("anomalies", 20),
        ("snapshots", 10),
        ("stale_subtrees", 0),
        ("warnings", 5),
        ("errors", 5),
        ("anomalies", 5),
        ("snapshots", 1),
    ):
        if isinstance(obj.get(field), list) and len(obj[field]) > target_len:
            obj[field] = obj[field][:target_len]
            _mark(field)
            obj["truncated"] = True
            obj["truncated_fields"] = list(trunc_fields)
            raw = _encode(obj, compact=True)
            if len(raw) <= max_bytes:
                return obj, raw, False

    raw = _encode(obj, compact=True)
    if len(raw) <= max_bytes:
        return obj, raw, False

    # Still over hard byte limit -> NEVER emit oversized or ok=True payload; emit tiny failure fallback!
    fb_obj = fallback_factory(len(raw))
    fb_bytes = _encode(fb_obj, compact=True)
    if len(fb_bytes) > max_bytes:
        raise ValueError(f"fallback failure JSON itself exceeds {max_bytes} bytes ({len(fb_bytes)})")
    return fb_obj, fb_bytes, True


def sanitize_client_messages(
    messages: list[str],
    *,
    own_name: str,
    other_names: set[str],
    other_tokens: set[str],
    generic_replacement: str = "internal backup check error (see PVE host logs for details)",
) -> list[str]:
    """B5: Strip/replace any message that might leak another computer's name, dataset, or host path."""
    name_patterns = [
        re.compile(rf"(?<![a-z0-9-]){re.escape(other)}(?![a-z0-9-])", re.IGNORECASE)
        for other in other_names
        if other and other != own_name
    ]
    sensitive_substrings = [tok for tok in other_tokens if tok] + [
        "/var/lib/code-vault/",
        "/etc/pve/lxc/",
        "/etc/code-vault/",
        "vault/sources/",
        "/vault/",
        "/mirror/",
    ]
    out: list[str] = []
    for raw_msg in messages:
        msg = str(raw_msg)
        leaked = False
        for sub in sensitive_substrings:
            if sub in msg:
                leaked = True
                break
        if not leaked:
            for pat in name_patterns:
                if pat.search(msg):
                    leaked = True
                    break
        cleaned = generic_replacement if leaked else msg
        if cleaned not in out:
            out.append(cleaned)
    return out


# ---------------------------------------------------------------------------
# 给界面看的中文说法（A4）。校验器、宿主机和管理命令的原因保持英文（日志只留 ASCII，测试也按英文断言），
# 界面显示前统一经过 reason_zh()；没有收录的原因原样返回，不会丢信息。只此一处，不在界面里另写一份。
# ---------------------------------------------------------------------------
_ZH_EXACT: dict[str, str] = {
    # 宿主机写进报告 errors[] 的固定说法
    "host pre-check failed (see PVE host logs for details)": "宿主机预检未通过（详情见 PVE 宿主机日志）",
    "host backup state file is corrupt": "宿主机的备份状态文件损坏",
    "host container isolation check failed": "宿主机容器隔离检查未通过",
    "PVE-managed vault settings are unreadable": "PVE 上保存的目录设置无法读取",
    "host vault dataset mount check failed": "宿主机保险库数据集挂载检查未通过",
    "host vault pool capacity check failed": "宿主机读不到保险库存储池的容量",
    "vault pool capacity exceeded threshold": "保险库存储池用量超过上限，已停止备份（不会删除快照）",
    "host vault dataset space check failed": "宿主机读不到保险库数据集的空间用量",
    "vault dataset quota is not configured": "保险库数据集没有设置配额",
    "vault dataset quota usage exceeded threshold": "保险库数据集用量超过配额上限，已停止备份（不会删除快照）",
    "failed to query vault snapshots on host": "宿主机无法列出保险库快照",
    "failed to query host dataset age high-water mark": "宿主机读不到数据集的年龄高水位",
    "failed to lock prior vault snapshot on host": "宿主机没能给之前的保险库快照补上锁",
    "failed to lock backup snapshot on host": "宿主机没能给新快照加锁",
    "failed to create backup snapshot on host": "宿主机创建备份快照失败",
    "snapshot retention check encountered an error on host": "宿主机检查快照保留规则时出错，本轮没有清理",
    "failed to query final snapshot list on host": "宿主机无法列出最终的快照列表",
    "container sync failed": "同步容器执行失败",
    "container sync timed out": "同步超时",
    "container sync output exceeded size limit": "同步结果超过大小上限",
    "container sync process error": "同步进程出错",
    "container sync returned empty result": "同步没有返回结果",
    "container sync returned invalid JSON": "同步返回的结果不是有效的 JSON",
    "sync result failed source identity verification": "同步结果的电脑名与登记的不一致",
    "sync result run_id did not match host request": "同步结果不是这一轮请求的结果",
    "sync result failed host validation": "同步结果没有通过宿主机校验",
    # 轮次记录校验（PVE 页面读 validate_vault_report 时）
    "report payload must be a JSON object": "报告不是 JSON 对象",
    "report payload exceeds max JSON depth": "报告的嵌套层数超过上限",
    "report ok must be a boolean": "报告的 ok 字段不是布尔值",
    "report snapshot entry has invalid name": "报告里有快照名无效",
    "report snapshot entry complete must be a boolean": "报告里有快照的 complete 字段不是布尔值",
    "report anomalies must be a list of at most 100 entries": "报告的异常列表格式不对或超过 100 条",
    "report anomaly has invalid dir": "报告里有异常记录的目录无效",
    "report anomaly has invalid reason": "报告里有异常记录的原因无效",
    "report errors must be a list of at most 100 strings": "报告的错误列表格式不对或超过 100 条",
    "report effective_config must have exact contract keys": "报告的生效配置字段与约定不符",
    "report effective_config.dirs invalid": "报告的生效目录列表无效",
    "report effective_config.using_fallback_config must be boolean": "报告的 using_fallback_config 不是布尔值",
    "report truncated must be a boolean": "报告的 truncated 字段不是布尔值",
    "report cannot include anomalies when effective_config.dirs is empty": "报告没有生效目录，却带有异常记录",
    "report status=backed_up requires last_success and a complete snapshot": "报告说备份成功，却没有上次成功时间或完整快照",
    "report last_success does not match the newest complete snapshot": "报告的上次成功时间与最新完整快照对不上",
    "report status=empty requires empty effective_config.dirs and no errors": "报告说保险库为空，却带有目录或错误",
    # 本机身份
    "local config vault.source_name is not configured": "本机还没有设置保险库电脑名",
    # 管理命令
    "root privileges required": "需要管理员权限",
    "path is required": "缺少路径",
    "directory path is required": "缺少目录路径",
    "pattern is required": "缺少排除规则",
    "both OLD and NEW paths are required": "需要同时给出原目录和新目录",
    "cannot remove the last configured directory": "至少要保留一个本机快照目录",
    "failed to load config": "读取配置失败",
    "failed to save config": "保存配置失败",
    "invalid vault configuration": "保险库配置无效",
    **SYNC_ERROR_CODES,
}

_ZH_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(p), t)
    for p, t in (
        # 宿主机
        (r"^sync container could not be started \(pct start (\d+)\): (sync_container_down)$",
         r"\2（容器 \1），请在 PVE 上排查后运行：pct start \1"),
        (r"^container sync failed \(exit code (-?\d+)\)$", r"同步容器执行失败（退出码 \1）"),
        (r"^container sync failed \(exit code (-?\d+)\): ([a-z_]+)$", r"同步容器执行失败（退出码 \1）：\2"),
        (r"^vault report exceeded (\d+) bytes hard limit \((\d+) bytes\)$", r"报告超过 \1 字节上限（实际 \2 字节），只保存了最简结果"),
        # 报告校验
        (r"^report missing required keys: (.+)$", r"报告缺少字段：\1"),
        (r"^report contains unknown keys: (.+)$", r"报告里有约定之外的字段：\1"),
        (r"^report invalid unicode: (.+)$", r"报告里有无效的字符（\1）"),
        (r"^report unsupported schema_version: (.+) \(expected (\d+)\)$", r"报告版本是 \1，页面只认版本 \2（PVE 上的程序版本不一致，请重新运行安装）"),
        (r"^report source mismatch: expected (.+), got (.+)$", r"报告属于另一台电脑（本机是 \1，报告写的是 \2）"),
        (r"^report invalid source: (.+)$", r"报告里的电脑名无效（\1）"),
        (r"^report invalid status: (.+)$", r"报告的状态值不认识（\1），可能是两端版本不一致"),
        (r"^report inconsistent ok=(.+) for status=(.+) \(must be (.+)\)$", r"报告的 ok（\1）与状态（\2）对不上"),
        (r"^report status=(backed_up|partial) requires non-empty effective_config\.dirs$", r"报告状态是 \1，却没有生效的目录"),
        (r"^report snapshots must be a list of at most (\d+) entries$", r"报告的快照列表格式不对或超过 \1 条"),
        (r"^report snapshot entry must have exact keys .+$", "报告里有快照条目的字段与约定不符"),
        (r"^report snapshot entry has invalid creation: (.+)$", r"报告里有快照的创建时间无效（\1）"),
        (r"^report anomaly entry must have exact keys .+$", "报告里有异常记录的字段与约定不符"),
        (r"^report anomaly has invalid (\w+): (.+)$", r"报告里有异常记录的 \1 无效（\2）"),
        (r"^report anomaly dir (.+) is not in effective_config\.dirs$", r"报告里有异常记录指向没有生效的目录（\1）"),
        (r"^report truncated_fields must contain only values in .+$", "报告的截断字段名与约定不符"),
        (r"^report effective_config\.(\w+) out of range: (.+)$", r"报告的生效配置 \1 超出范围（\2）"),
        (r"^report invalid (\w+): (.+)$", r"报告的 \1 字段无效（\2）"),
        # 本机身份与配置
        (r"^cannot determine local source_name \((.+)\)$", r"无法确定本机的保险库电脑名（\1）"),
        (r"^config file not found: (.+)$", r"找不到配置文件 \1"),
        (r"^vault\.dirs must be a list of at most (\d+) paths$", r"保险库目录最多 \1 个"),
        (r"^vault directories overlap: (.+) and (.+)$", r"保险库目录互相包含：\1 和 \2"),
        (r"^vault directory must not contain a backslash: (.+)$",
         r"名字里有反斜杠（\）的文件夹不能单独作为备份单元，可以勾选它的上一层：\1"),
        (r"^vault config invalid: (.+)$", r"保险库配置无效：\1"),
        # 管理命令
        (r"^vault directory overlaps with existing directory: (.+) vs (.+)$", r"\1 与已有的保险库目录 \2 互相包含"),
        (r"^new vault directory overlaps with existing directory: (.+) vs (.+)$", r"新目录 \1 与已有的保险库目录 \2 互相包含"),
        (r"^vault directory not found in config \(exact match required\): (.+)$", r"配置里没有这个保险库目录：\1"),
        (r"^directory not found in config \(exact match required\): (.+)$", r"配置里没有这个目录：\1"),
        (r"^directory already configured: (.+)$", r"这个目录已经在备份里：\1"),
        (r"^new (?:vault )?directory is identical to old directory: (.+)$", r"新目录与原目录相同：\1"),
        (r"^maximum (\d+) vault directories allowed$", r"保险库目录最多 \1 个"),
        (r"^maximum (\d+) exclude patterns allowed(?: per directory)?$", r"排除规则最多 \1 条"),
        (r"^duplicate exclude pattern: (.+)$", r"排除规则重复：\1"),
        (r"^duplicate exclude pattern for (.+): (.+)$", r"目录 \1 的排除规则重复：\2"),
        (r"^vault\.exclude must be a list of at most (\d+) patterns$", r"排除规则最多 \1 条"),
        (r"^vault\.dir_excludes\['(.+)'\]: (.+)$", r"目录 \1 的排除规则不对：\2"),
        (r"^exclude pattern must be a non-empty string$", "排除规则不能为空"),
        (r"^exclude pattern invalid unicode: .+$", "排除规则里有无法识别的字符"),
        (r"^exclude pattern length exceeds (\d+)$", r"排除规则太长（超过 \1 个字符）"),
        (r"^exclude pattern must not contain NUL or newline characters$", "排除规则里不能有换行"),
        (r"^exclude pattern must not start with whitespace$", "排除规则不能以空格开头"),
        (r"^exclude pattern must not start with '\.' followed by whitespace$", "排除规则不能以一个点加空格开头"),
        (r"^exclude pattern must not start with '(.+)'$", r"排除规则不能以 \1 开头"),
        (r"^exclude pattern must not contain '\.\.'$", "排除规则里不能有 .."),
        (r"^exclude pattern already configured: (.+)$", r"这条排除规则已经存在：\1"),
        (r"^exclude pattern not found in config: (.+)$", r"配置里没有这条排除规则：\1"),
        (r"^failed to write config: (.+)$", r"写入配置失败：\1"),
        (r"^keep count must be an integer: (.+)$", r"保留数量必须是整数：\1"),
        (r"^keep\.(\w+) must be between (\d+) and (\d+), got (-?\d+)$", r"保留数量（\1）要在 \2 到 \3 之间，现在是 \4"),
        (r"^vault\.(\w+) must be between (\d+) and (\d+), got (-?\d+)$", r"保险库设置 \1 要在 \2 到 \3 之间，现在是 \4"),
        (r"^vault\.(\w+) must be an integer: (.+)$", r"保险库设置 \1 必须是整数：\2"),
        (r"^(?:new )?path is not on ZFS: (.+)$", r"这个路径不在 ZFS 上：\1"),
        (r"^rsync preview timed out after (\d+)s$", r"预览超过 \1 秒没有完成"),
        (r"^rsync preview failed \(rc=(-?\d+)\): (.*)$", r"预览失败（rsync 退出码 \1）：\2"),
    )
]


def reason_zh(text: Any) -> str:
    """把校验器、宿主机报告和管理命令的英文原因换成中文说法；没有收录的原样返回。"""
    if not isinstance(text, str):
        return ""
    hit = _ZH_EXACT.get(text)
    if hit is not None:
        return hit
    for pat, tmpl in _ZH_PATTERNS:
        m = pat.match(text)
        if m:
            # 嵌套的原因（例如「保险库配置无效：<原因>」）再过一遍
            groups = [reason_zh(g) if g and g != text else (g or "") for g in m.groups()]
            out = tmpl
            for i, g in enumerate(groups, 1):
                out = out.replace(f"\\{i}", g)
            return out
    return text
