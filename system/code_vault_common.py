"""Shared constants, bounded subprocess runner, atomic I/O, and schema validators for code-vault-sync and code-vault-snap.

Installed identically to `/usr/local/sbin/code_vault_common.py` on the PVE host and
`/usr/local/bin/code_vault_common.py` inside the LXC sync container.
Pure Python 3.11+ standard library.
"""

from __future__ import annotations

import datetime
import json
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

DEFAULT_VAULT_ROOT = "/data"
VAULT_ROOT_PREFIX = "/data/"
MAX_REMOTE_CONFIG_BYTES = 64 * 1024
MAX_REPORT_BYTES = 256 * 1024
MAX_SYNC_RESULT_BYTES = 256 * 1024
MAX_REQUEST_NONCE_BYTES = 64
MAX_SUBPROCESS_OUTPUT_BYTES = 1024 * 1024
MAX_REPORT_SNAPSHOTS = 200
MAX_DELETE_FLOOR = 50
MAX_JSON_DEPTH = 20
MAX_SOURCES = 100
MAX_KNOWN_DIRS = 500

# B1: Hardcoded non-lowerable host retention floors (config cannot lower below these).
HOST_FLOOR_KEEP_ALL_DAYS = 7
HOST_FLOOR_KEEP_DAILY_DAYS = 30
MIN_KEEP_ALL_DAYS = HOST_FLOOR_KEEP_ALL_DAYS
MAX_KEEP_DAYS = 3650

VAULT_MAX_DIRS = 50
VAULT_MAX_EXCLUDES = 200
VAULT_MAX_PATTERN_LEN = 200
VAULT_INT_BOUNDS = {
    "every_minutes": (10, 1440),
    "keep_all_days": (MIN_KEEP_ALL_DAYS, MAX_KEEP_DAYS),
    "keep_daily_days": (MIN_KEEP_ALL_DAYS, MAX_KEEP_DAYS),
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
        "keep_all_days",
        "keep_daily_days",
    }
)

SYNC_OUTCOMES = frozenset(
    {
        "synced",
        "synced_partial",
        "skipped_not_due",
        "unreachable",
        "failed",
    }
)
REPORT_STATUSES = frozenset(
    {
        "skipped_not_due",
        "unreachable",
        "synced_awaiting_snapshot",
        "backed_up",
        "failed",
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
        "triggered_by_nonce",
        "keep_all_days",
        "keep_daily_days",
        "effective_config",
        "warnings",
        "errors",
        "truncated",
        "truncated_fields",
    }
)
ALLOWED_DIR_RESULT_KEYS = frozenset(
    {
        "files",
        "deleted_files",
        "files_transferred",
        "bytes_transferred",
        "bytes_received",
        "rsync_rc",
    }
)

GLOB_CHARS = set("*?[]{}")
SOURCE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
CONTAINER_MP_RE = re.compile(r"^mp[0-9]+$")
DATASET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")
REQUEST_NONCE_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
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
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat()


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


def atomic_write_json(path: str, data: dict[str, Any], mode: int = 0o644) -> None:
    surr_err = has_surrogate_or_unencodable(data)
    if surr_err:
        raise ValueError(f"refusing to write unencodable JSON to {path}: {surr_err}")
    raw_bytes = (json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode(
        "utf-8", errors="strict"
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
    """Canonical vault config validator (identical across admin, agent, sync, and snap)."""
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
    if not isinstance(raw_dirs, list) or not raw_dirs or len(raw_dirs) > VAULT_MAX_DIRS:
        return None, f"vault.dirs must be a list of 1..{VAULT_MAX_DIRS} paths"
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

    if result["keep_daily_days"] < result["keep_all_days"]:
        return (
            None,
            f"vault.keep_daily_days ({result['keep_daily_days']}) must be >= "
            f"vault.keep_all_days ({result['keep_all_days']})",
        )

    return result, None


def validate_request_nonce(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.rstrip("\r\n")
    if not cleaned or len(cleaned.encode("utf-8", errors="ignore")) > MAX_REQUEST_NONCE_BYTES:
        return None
    if not REQUEST_NONCE_RE.fullmatch(cleaned):
        return None
    return cleaned


def build_rsync_filter_args(vault_cfg: dict[str, Any], src_dir: str) -> list[str]:
    """Filter order: keep_env '+' -> per-dir '-' -> global '-' -> ':- .gitignore'."""
    args: list[str] = []
    if vault_cfg["keep_env"]:
        args.append("--filter=+ .env")
        args.append("--filter=+ .env.*")
    for pat in vault_cfg.get("dir_excludes", {}).get(src_dir, []):
        args.append(f"--filter=- {pat}")
    for pat in vault_cfg["exclude"]:
        args.append(f"--filter=- {pat}")
    if vault_cfg["respect_gitignore"]:
        args.append("--filter=:- .gitignore")
    return args


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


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

    if raw.get("schema_version") != 1 or isinstance(raw.get("schema_version"), bool):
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
    dirs: dict[str, dict[str, int]] = {}
    for d_key, d_val in raw_dirs.items():
        norm_d, d_err = validate_vault_dir(d_key, vault_root=expected_root)
        if d_err or norm_d is None:
            return None, f"sync-result invalid dir key {d_key!r}: {d_err}"
        if not isinstance(d_val, dict):
            return None, f"sync-result dir result must be object for {d_key}"
        extra_dk = set(d_val.keys()) - ALLOWED_DIR_RESULT_KEYS
        if extra_dk:
            return None, f"sync-result unknown dir fields for {d_key}: {sorted(extra_dk)}"
        clean_dv: dict[str, int] = {}
        for rk in ("files", "deleted_files", "files_transferred", "bytes_transferred", "bytes_received"):
            v = d_val.get(rk, 0)
            if not _is_strict_int(v) or v < 0:
                return None, f"sync-result invalid {rk} for {d_key}: {v!r}"
            clean_dv[rk] = v
        rc_val = d_val.get("rsync_rc")
        if not _is_strict_int(rc_val) or rc_val < -1 or rc_val > 255:
            return None, f"sync-result invalid rsync_rc for {d_key}: {rc_val!r}"
        clean_dv["rsync_rc"] = rc_val
        dirs[norm_d] = clean_dv

    raw_anoms = raw.get("anomalies")
    if not isinstance(raw_anoms, list) or len(raw_anoms) > 100:
        return None, "sync-result anomalies must be a list of at most 100 items"
    anomalies: list[dict[str, str]] = []
    for item in raw_anoms:
        if not isinstance(item, dict) or set(item.keys()) != {"dir", "reason"}:
            return None, "sync-result anomaly entry must have exact keys {'dir', 'reason'}"
        norm_ad, ad_err = validate_vault_dir(item["dir"], vault_root=expected_root)
        if ad_err or norm_ad is None:
            return None, f"sync-result invalid anomaly dir: {ad_err}"
        reason = item["reason"]
        if not isinstance(reason, str) or not reason or len(reason) > 500:
            return None, "sync-result invalid anomaly reason"
        anomalies.append({"dir": norm_ad, "reason": reason})

    raw_stale = raw.get("stale_subtrees", [])
    if not isinstance(raw_stale, list) or len(raw_stale) > 200:
        return None, "sync-result stale_subtrees must be a list of at most 200 items"
    stale_subtrees: list[str] = []
    for s in raw_stale:
        norm_s, s_err = validate_vault_dir(s, vault_root=expected_root)
        if s_err or norm_s is None:
            return None, f"sync-result invalid stale_subtree: {s_err}"
        stale_subtrees.append(norm_s)

    raw_nonce = raw.get("triggered_by_nonce")
    triggered_by_nonce: str | None = None
    if raw_nonce is not None:
        triggered_by_nonce = validate_request_nonce(raw_nonce)
        if triggered_by_nonce is None:
            return None, f"sync-result invalid triggered_by_nonce: {raw_nonce!r}"

    keep_all_days = raw.get("keep_all_days")
    keep_daily_days = raw.get("keep_daily_days")
    if keep_all_days is None and keep_daily_days is None:
        if synced:
            return None, "sync-result keep_all_days and keep_daily_days are required when synced=true"
    else:
        if (
            not _is_strict_int(keep_all_days)
            or keep_all_days < MIN_KEEP_ALL_DAYS
            or keep_all_days > MAX_KEEP_DAYS
        ):
            return None, f"sync-result keep_all_days out of range [{MIN_KEEP_ALL_DAYS}, {MAX_KEEP_DAYS}]: {keep_all_days!r}"
        if (
            not _is_strict_int(keep_daily_days)
            or keep_daily_days < MIN_KEEP_ALL_DAYS
            or keep_daily_days > MAX_KEEP_DAYS
            or keep_daily_days < keep_all_days
        ):
            return (
                None,
                f"sync-result keep_daily_days invalid ({keep_daily_days!r} < keep_all_days {keep_all_days!r})",
            )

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
    if not isinstance(raw_tf, list) or len(raw_tf) > 20 or not all(isinstance(x, str) and len(x) <= 64 for x in raw_tf):
        return None, "sync-result truncated_fields must be a list of short strings"
    truncated_fields = list(raw_tf)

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
        if (
            keep_all_days != effective_config["keep_all_days"]
            or keep_daily_days != effective_config["keep_daily_days"]
        ):
            return None, "sync-result inconsistent: keep days do not match effective_config"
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
    elif outcome == "synced_partial":
        if not (synced is True and ok is False):
            return None, "sync-result inconsistent: outcome='synced_partial' requires synced=true and ok=false"
        if unreachable is not None:
            return None, "sync-result inconsistent: outcome='synced_partial' cannot have unreachable"
        if effective_config is None:
            return None, "sync-result inconsistent: outcome='synced_partial' requires effective_config"
        if (
            keep_all_days != effective_config["keep_all_days"]
            or keep_daily_days != effective_config["keep_daily_days"]
        ):
            return None, "sync-result inconsistent: keep days do not match effective_config"
        if not dirs:
            return None, "sync-result inconsistent: outcome='synced_partial' requires non-empty dirs"
        cfg_dirs = set(effective_config["dirs"])
        if not set(dirs.keys()).issubset(cfg_dirs):
            return None, "sync-result inconsistent: dirs contains directory not in effective_config.dirs"
        if not errors_out and not anomalies:
            return None, "sync-result inconsistent: outcome='synced_partial' requires non-empty errors or anomalies"
    elif outcome == "skipped_not_due":
        if not (synced is False and ok is True):
            return None, "sync-result inconsistent: outcome='skipped_not_due' requires synced=false and ok=true"
        if unreachable is not None or dirs or errors_out or anomalies:
            return None, "sync-result inconsistent: outcome='skipped_not_due' must have empty dirs/errors/anomalies and unreachable=null"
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
        "schema_version": 1,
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
        "triggered_by_nonce": triggered_by_nonce,
        "keep_all_days": keep_all_days,
        "keep_daily_days": keep_daily_days,
        "effective_config": effective_config,
        "warnings": warnings_out,
        "errors": errors_out,
        "truncated": truncated,
        "truncated_fields": truncated_fields,
    }, None


def serialize_bounded_json(
    payload_obj: dict[str, Any],
    *,
    max_bytes: int,
    fallback_factory: Callable[[int], dict[str, Any]],
) -> tuple[dict[str, Any], bytes, bool]:
    """B8: Hard-bound actual serialized UTF-8 byte size <= max_bytes.

    Truncates bounded list fields with `truncated=True` + `truncated_fields`.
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
            obj[field] = list(obj[field])[-cap:] if field == "snapshots" else list(obj[field])[:cap]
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
        if compact:
            return (json.dumps(d, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode(
                "utf-8", errors="strict"
            )
        return (json.dumps(d, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode(
            "utf-8", errors="strict"
        )

    raw = _encode(obj, compact=False)
    if len(raw) <= max_bytes:
        return obj, raw, False

    # Progressive truncation of variable-length history/message lists.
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
            obj[field] = (
                obj[field][-target_len:]
                if (field == "snapshots" and target_len > 0)
                else obj[field][:target_len]
            )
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
