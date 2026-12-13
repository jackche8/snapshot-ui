"""找回：把快照里的条目复制到 <找回目录>/<快照名>/<原完整路径>，同名自动加序号，从不覆盖。

安全：找回目录本身不能是符号链接；从它开始用目录文件描述符逐级打开（O_NOFOLLOW | O_DIRECTORY），
之后的建目录、建文件、复制都基于已经验证过的描述符（openat 语义）。复制途中有人把路径换成链接，
后续内容也只会写进原来那个目录。新文件用 O_EXCL 创建，同名时换下一个序号，不存在覆盖的可能。

统计：成功、失败、跳过分开计数；只登记真正复制成功的条目；文件写到一半失败时删掉这个半截文件，
一项里什么都没复制成功时连同本次建的空文件夹一起清理。遍历用显式栈，不递归；任何异常都进入可见的失败状态。
"""

from __future__ import annotations

import errno
import os
import secrets
import stat
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field

from .files import Ctx, FileError, snap_dir, split_rel

MAX_ITEMS = 500  # 一次最多找回的条目数；前端用同一个值限制选择
MAX_DEPTH = 256  # 文件夹层级上限：每层占两个描述符，超过的部分计为失败
CHUNK = 1024 * 1024
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
NEW_FILE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


def candidates(name: str) -> Iterator[str]:
    """同名时依次给出「名字 (2)」「名字 (3)」…；文件的序号放在扩展名前，例如「报告 (2).docx」。"""
    yield name
    stem, ext = os.path.splitext(name)
    if not stem or (ext and len(ext) > 12):
        stem, ext = name, ""
    n = 2
    while True:
        yield f"{stem} ({n}){ext}"
        n += 1


def numbered(path: str) -> str:
    """路径形式的序号规则（展示与测试用；实际创建用 candidates + O_EXCL，不先查后建）。"""
    parent, name = os.path.split(path)
    return next(os.path.join(parent, c) for c in candidates(name) if not os.path.lexists(os.path.join(parent, c)))


def _msg(exc: BaseException | str) -> str:
    if isinstance(exc, str):
        return exc
    return exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)


def open_restore_root(root: str) -> int:
    """打开找回目录：上一级视为可信（例如 /data）；找回目录不存在时创建，存在时必须是真实目录，不能是链接。"""
    root = os.path.normpath(root)
    parent, name = os.path.split(root)
    if not os.path.isabs(root) or not name:
        raise FileError("bad_target", f"找回目录 {root} 不合法")
    try:
        pfd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as exc:
        raise FileError("bad_target", f"找回目录的上一级 {parent} 无法打开：{_msg(exc)}") from None
    try:
        try:
            os.mkdir(name, 0o755, dir_fd=pfd)
        except FileExistsError:
            pass
        return os.open(name, DIR_FLAGS, dir_fd=pfd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise FileError("bad_target", f"找回目录 {root} 是链接或不是文件夹，为避免写到别处，已拒绝找回") from None
        raise FileError("bad_target", f"找回目录 {root} 无法使用：{_msg(exc)}") from None
    finally:
        os.close(pfd)


def open_child_dir(fd: int, name: str, created: list[tuple[int, str]], shown: str) -> int:
    """在已验证的目录 fd 下打开（必要时创建）子目录；是链接或不是目录时停止。"""
    try:
        os.mkdir(name, 0o755, dir_fd=fd)
        created.append((fd, name))
    except FileExistsError:
        pass
    try:
        return os.open(name, DIR_FLAGS, dir_fd=fd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise FileError("bad_target", f"找回目录中的 {shown} 不是普通文件夹，已停止") from None
        raise FileError("bad_target", f"找回目录中的 {shown} 无法打开：{_msg(exc)}") from None


def _set_meta(fd: int, st: os.stat_result) -> None:
    os.fchmod(fd, stat.S_IMODE(st.st_mode))
    os.utime(fd, ns=(st.st_atime_ns, st.st_mtime_ns))


@dataclass
class _Frame:
    sfd: int  # 快照一侧的目录
    dfd: int  # 找回目录一侧的目录
    path: str  # 原路径，只用于提示
    st: os.stat_result
    depth: int
    names: list[str]
    i: int = 0


@dataclass
class _Tally:
    ok: int = 0  # 本项里复制成功的文件与链接
    fail: int = 0


@dataclass
class Job:
    id: str
    snapshot: str
    sources: list[tuple[str, str]]  # (快照中的绝对路径, 原完整路径)
    restore_root: str
    state: str = "counting"  # counting / copying / done / failed
    result: str = ""  # 结束后：ok 全部成功 / partial 部分成功 / failed 没有找回任何内容
    total_bytes: int = 0
    total_files: int = 0
    processed: int = 0  # 已处理的文件数（成功 + 失败 + 跳过），只用于进度
    done_bytes: int = 0
    copied: int = 0  # 复制成功的文件与链接
    failed: int = 0  # 失败的条目
    skipped: int = 0  # 跳过的特殊文件（设备、管道等）
    errors: list[str] = field(default_factory=list)
    items: list[dict] = field(default_factory=list)  # 只登记复制成功（或部分成功）的条目
    message: str = ""
    started: float = field(default_factory=time.time)
    finished: float | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def public(self) -> dict:
        with self.lock:
            return {
                "id": self.id, "state": self.state, "result": self.result, "snapshot": self.snapshot,
                "total_bytes": self.total_bytes, "total_files": self.total_files,
                "processed": self.processed, "done_bytes": self.done_bytes,
                "copied": self.copied, "failed": self.failed, "skipped": self.skipped,
                "errors": self.errors[:20], "error_count": self.failed,
                "items": list(self.items), "message": self.message, "folder": self._folder(),
            }

    def folder(self) -> str | None:
        with self.lock:
            return self._folder()

    def _folder(self) -> str | None:
        """所有找回条目共同所在的文件夹，供「打开所在文件夹」使用。"""
        targets = [i["target"] for i in self.items]
        if not targets:
            return None
        return os.path.commonpath([os.path.dirname(t) for t in targets])

    # ---- 计数 ----
    def _fail(self, tally: _Tally, path: str, exc: BaseException | str) -> None:
        tally.fail += 1
        with self.lock:
            self.failed += 1
            self.processed += 1
            self.errors.append(f"{path}：{_msg(exc)}")

    def _ok(self, tally: _Tally) -> None:
        tally.ok += 1
        with self.lock:
            self.copied += 1
            self.processed += 1

    def _skip(self) -> None:
        with self.lock:
            self.skipped += 1
            self.processed += 1

    def _count(self, top: str) -> None:
        """统计要复制的文件数与大小（只用于进度），显式栈，不递归。"""
        stack = [(top, 0)]
        while stack:
            path, depth = stack.pop()
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                if depth + 1 >= MAX_DEPTH:
                    continue
                try:
                    with os.scandir(path) as it:
                        stack.extend((e.path, depth + 1) for e in it)
                except OSError:
                    continue
            else:
                with self.lock:
                    self.total_files += 1
                    if stat.S_ISREG(st.st_mode):
                        self.total_bytes += st.st_size

    # ---- 复制 ----
    def _copy_file(self, sfd: int, name: str, dfd: int, dst_names: Iterator[str], st: os.stat_result,
                   shown: str, tally: _Tally) -> str | None:
        try:  # 先打开源文件：读不了就不在找回目录里建任何东西
            src = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=sfd)
        except OSError as exc:
            self._fail(tally, shown, exc)
            return None
        dst, target, written = -1, None, 0
        try:
            for cand in dst_names:
                try:
                    dst = os.open(cand, NEW_FILE_FLAGS, 0o600, dir_fd=dfd)
                except FileExistsError:
                    continue
                target = cand
                break
            if target is None:
                raise FileExistsError(errno.EEXIST, "目标已存在")
            while buf := os.read(src, CHUNK):
                view = memoryview(buf)
                while view:
                    n = os.write(dst, view)
                    view = view[n:]
                    written += n
                    with self.lock:
                        self.done_bytes += n
            _set_meta(dst, st)
        except OSError as exc:
            if target is not None:
                os.close(dst)
                dst = -1
                try:
                    os.unlink(target, dir_fd=dfd)  # 删掉写了一半的文件
                except OSError:
                    pass
                with self.lock:
                    self.done_bytes -= written
            self._fail(tally, shown, exc)
            return None
        finally:
            os.close(src)
            if dst >= 0:
                os.close(dst)
        self._ok(tally)
        return target

    def _copy_link(self, sfd: int, name: str, dfd: int, dst_names: Iterator[str], st: os.stat_result,
                   shown: str, tally: _Tally) -> str | None:
        try:
            link = os.readlink(name, dir_fd=sfd)
            for cand in dst_names:
                try:
                    os.symlink(link, cand, dir_fd=dfd)
                except FileExistsError:
                    continue
                try:
                    os.utime(cand, ns=(st.st_atime_ns, st.st_mtime_ns), dir_fd=dfd, follow_symlinks=False)
                except (OSError, NotImplementedError):
                    pass
                self._ok(tally)
                return cand
            raise FileExistsError(errno.EEXIST, "目标已存在")
        except OSError as exc:
            self._fail(tally, shown, exc)
        return None

    def _copy_tree(self, sfd: int, name: str, dfd: int, target: str, st: os.stat_result, shown: str, tally: _Tally) -> None:
        """复制文件夹内容（target 已由调用方新建）：显式栈；每层持有快照与目标两侧的目录描述符。"""
        stack: list[_Frame] = []
        top_s = top_d = -1
        try:
            top_s = os.open(name, DIR_FLAGS, dir_fd=sfd)
            top_d = os.open(target, DIR_FLAGS, dir_fd=dfd)
            names = sorted(os.listdir(top_s))
        except OSError as exc:
            for x in (top_s, top_d):
                if x >= 0:
                    os.close(x)
            self._fail(tally, shown, exc)
            return
        stack.append(_Frame(top_s, top_d, shown, st, 0, names))
        try:
            while stack:
                fr = stack[-1]
                if fr.i >= len(fr.names):
                    try:  # 子项都复制完再设置权限与时间（权限里可能没有写）
                        _set_meta(fr.dfd, fr.st)
                    except OSError:
                        pass
                    stack.pop()
                    os.close(fr.sfd)
                    os.close(fr.dfd)
                    continue
                child = fr.names[fr.i]
                fr.i += 1
                path = f"{fr.path}/{child}"
                try:
                    cst = os.stat(child, dir_fd=fr.sfd, follow_symlinks=False)
                except OSError as exc:
                    self._fail(tally, path, exc)
                    continue
                if stat.S_ISLNK(cst.st_mode):
                    self._copy_link(fr.sfd, child, fr.dfd, iter([child]), cst, path, tally)
                elif stat.S_ISREG(cst.st_mode):
                    self._copy_file(fr.sfd, child, fr.dfd, iter([child]), cst, path, tally)
                elif stat.S_ISDIR(cst.st_mode):
                    if fr.depth + 1 >= MAX_DEPTH:
                        self._fail(tally, path, f"文件夹层级超过 {MAX_DEPTH} 层，这一层以下没有复制")
                        continue
                    cs = cd = -1
                    try:
                        os.mkdir(child, 0o700, dir_fd=fr.dfd)
                        cd = os.open(child, DIR_FLAGS, dir_fd=fr.dfd)
                        cs = os.open(child, DIR_FLAGS, dir_fd=fr.sfd)
                        sub = sorted(os.listdir(cs))
                    except OSError as exc:
                        for x in (cs, cd):
                            if x >= 0:
                                os.close(x)
                        self._fail(tally, path, exc)
                        continue
                    stack.append(_Frame(cs, cd, path, cst, fr.depth + 1, sub))
                else:
                    self._skip()
        finally:
            for fr in stack:
                os.close(fr.sfd)
                os.close(fr.dfd)

    @staticmethod
    def _remove_empty_tree(dfd: int, name: str) -> None:
        """清理本次建的、最终什么都没复制成功的文件夹：只删空文件夹（rmdir 遇到非空会失败），显式栈。"""
        order: list[tuple[int, str]] = []
        opened: list[int] = []
        stack = [(dfd, name)]
        try:
            while stack:
                pfd, n = stack.pop()
                order.append((pfd, n))
                try:
                    fd = os.open(n, DIR_FLAGS, dir_fd=pfd)
                except OSError:
                    continue
                opened.append(fd)
                try:
                    stack.extend((fd, c) for c in os.listdir(fd))
                except OSError:
                    continue
            for pfd, n in reversed(order):
                try:
                    os.rmdir(n, dir_fd=pfd)
                except OSError:
                    pass
        finally:
            for fd in opened:
                os.close(fd)

    def _restore_one(self, root_fd: int, src: str, original: str) -> None:
        parts = [p for p in os.path.dirname(original).split("/") if p]
        base = os.path.basename(original)
        tally = _Tally()
        fds: list[int] = []
        created: list[tuple[int, str]] = []
        src_parent = -1
        try:
            fd, shown = root_fd, self.restore_root
            for p in [self.snapshot, *parts]:
                shown = os.path.join(shown, p)
                fd = open_child_dir(fd, p, created, shown)
                fds.append(fd)
            try:
                src_parent = os.open(os.path.dirname(src), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
                st = os.stat(base, dir_fd=src_parent, follow_symlinks=False)
            except OSError as exc:
                self._fail(tally, original, exc)
                return
            names = candidates(base)
            target = None
            if stat.S_ISLNK(st.st_mode):
                target = self._copy_link(src_parent, base, fd, names, st, original, tally)
            elif stat.S_ISREG(st.st_mode):
                target = self._copy_file(src_parent, base, fd, names, st, original, tally)
            elif stat.S_ISDIR(st.st_mode):
                target = next(c for c in names if self._mkdir_new(fd, c))
                self._copy_tree(src_parent, base, fd, target, st, original, tally)
                if tally.fail and not tally.ok:
                    self._remove_empty_tree(fd, target)
                    target = None
            else:
                self._skip()
            if target is not None:
                with self.lock:
                    self.items.append({
                        "source": original, "target": os.path.join(shown, target),
                        "renamed": target != base, "partial": tally.fail > 0,
                    })
        finally:
            if src_parent >= 0:
                os.close(src_parent)
            for pfd, name in reversed(created):  # 本次建的上级文件夹最终没用上时去掉（非空时 rmdir 失败，正好保留）
                try:
                    os.rmdir(name, dir_fd=pfd)
                except OSError:
                    pass
            for x in reversed(fds):
                os.close(x)

    @staticmethod
    def _mkdir_new(fd: int, name: str) -> bool:
        try:
            os.mkdir(name, 0o700, dir_fd=fd)
        except FileExistsError:
            return False
        return True

    def run(self) -> None:
        root_fd = -1
        try:
            for src, _ in self.sources:
                self._count(src)
            with self.lock:
                self.state = "copying"
            root_fd = open_restore_root(self.restore_root)
            for src, original in self.sources:
                self._restore_one(root_fd, src, original)
            with self.lock:
                if not self.items:
                    self.state, self.result = "failed", "failed"
                    self.message = "没有找回任何内容" if self.failed else "选中的都是无法复制的特殊文件（设备、管道等）"
                else:
                    self.state = "done"
                    self.result = "partial" if self.failed else "ok"
                    self.message = "部分条目未能复制" if self.failed else ""
        except FileError as exc:
            with self.lock:
                self.state, self.result, self.message = "failed", "failed", exc.message
        except Exception as exc:  # noqa: BLE001 —— 任何意外都要进入可见的失败状态，不能停在进行中
            with self.lock:
                self.state, self.result = "failed", "failed"
                self.message = f"找回中断：{_msg(exc)}"
        finally:
            if root_fd >= 0:
                os.close(root_fd)
            with self.lock:
                self.finished = time.time()


class Restorer:
    def __init__(self, restore_root: str):
        self.restore_root = restore_root
        self.jobs: dict[str, Job] = {}
        self.lock = threading.Lock()

    def start(self, ctx: Ctx, rels: list[str]) -> Job:
        if not isinstance(rels, list) or not rels:
            raise FileError("bad_request", "没有选择要找回的条目")
        if len(rels) > MAX_ITEMS:
            raise FileError("bad_request", f"一次最多找回 {MAX_ITEMS} 项，请分批找回")
        sources, seen = [], set()
        for rel in rels:
            parts = split_rel(rel)
            if not parts or rel in seen:
                continue
            seen.add(rel)
            parent = snap_dir(ctx, parts[:-1])
            src = os.path.join(parent, parts[-1])
            if not os.path.lexists(src):
                raise FileError("missing", f"快照里没有 {rel}", 404)
            original = os.path.join(ctx.mountpoint, *parts)
            sources.append((src, original))
        if not sources:
            raise FileError("bad_request", "没有选择要找回的条目")
        # 选了文件夹又选了其中的文件时，只复制外层文件夹
        originals = [o for _, o in sources]
        sources = [(s, o) for s, o in sources if not any(o.startswith(p + "/") for p in originals)]
        job = Job(secrets.token_hex(8), ctx.snapshot, sources, self.restore_root)
        with self.lock:
            self.jobs[job.id] = job
            self._prune()
        threading.Thread(target=job.run, name=f"restore-{job.id}", daemon=True).start()
        return job

    def get(self, job_id: str) -> Job | None:
        with self.lock:
            return self.jobs.get(job_id)

    def _prune(self) -> None:
        done = sorted((j for j in self.jobs.values() if j.finished), key=lambda j: j.finished or 0)
        for j in done[:-50]:
            self.jobs.pop(j.id, None)
