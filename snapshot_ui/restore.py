"""找回：把快照里的条目复制到 <找回目录>/<快照名>/<原完整路径>，同名自动加序号，从不覆盖。

后台线程执行，前端轮询进度。文件用 copy2 保留时间与权限，符号链接原样复制，不跟随。
"""

from __future__ import annotations

import os
import secrets
import shutil
import stat
import threading
import time
from dataclasses import dataclass, field

from .files import Ctx, FileError, snap_dir, split_rel

MAX_ITEMS = 500
CHUNK = 1024 * 1024


def numbered(path: str) -> str:
    """同名时生成「名字 (2)」；文件的序号放在扩展名前，例如「报告 (2).docx」。"""
    if not os.path.lexists(path):
        return path
    parent, name = os.path.split(path)
    stem, ext = os.path.splitext(name)
    if not stem or (ext and len(ext) > 12):
        stem, ext = name, ""
    n = 2
    while True:
        cand = os.path.join(parent, f"{stem} ({n}){ext}")
        if not os.path.lexists(cand):
            return cand
        n += 1


def safe_makedirs(root: str, parts: list[str]) -> str:
    """在找回目录下逐级建目录；遇到符号链接或非目录直接报错，避免写到别处。"""
    os.makedirs(root, exist_ok=True)
    path = root
    for p in parts:
        path = os.path.join(path, p)
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            try:
                os.mkdir(path, 0o755)
            except FileExistsError:
                st = os.lstat(path)
            else:
                continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise FileError("bad_target", f"找回目录中的 {path} 不是普通文件夹，已停止")
    return path


@dataclass
class Job:
    id: str
    snapshot: str
    sources: list[tuple[str, str]]  # (快照中的绝对路径, 原完整路径)
    restore_root: str
    state: str = "counting"  # counting / copying / done / error
    total_bytes: int = 0
    total_files: int = 0
    done_bytes: int = 0
    done_files: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)
    items: list[dict] = field(default_factory=list)
    message: str = ""
    started: float = field(default_factory=time.time)
    finished: float | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def public(self) -> dict:
        with self.lock:
            return {
                "id": self.id, "state": self.state, "snapshot": self.snapshot,
                "total_bytes": self.total_bytes, "total_files": self.total_files,
                "done_bytes": self.done_bytes, "done_files": self.done_files,
                "skipped": self.skipped, "errors": self.errors[:20], "error_count": len(self.errors),
                "items": list(self.items), "message": self.message, "folder": self.folder(),
            }

    def folder(self) -> str | None:
        """所有找回条目共同所在的文件夹，供「打开所在文件夹」使用。"""
        targets = [i["target"] for i in self.items]
        if not targets:
            return None
        return os.path.commonpath([os.path.dirname(t) for t in targets])

    # ---- 执行 ----
    def _err(self, path: str, exc: OSError | str) -> None:
        with self.lock:
            self.errors.append(f"{path}：{exc.strerror if isinstance(exc, OSError) and exc.strerror else exc}")

    def _count(self, path: str) -> None:
        try:
            st = os.lstat(path)
        except OSError:
            return
        if stat.S_ISDIR(st.st_mode):
            try:
                with os.scandir(path) as it:
                    children = [e.path for e in it]
            except OSError:
                return
            for c in children:
                self._count(c)
        else:
            self.total_files += 1
            if stat.S_ISREG(st.st_mode):
                self.total_bytes += st.st_size

    def _copy_file(self, src: str, dst: str) -> None:
        with open(src, "rb") as fin, open(dst, "xb") as fout:
            while True:
                buf = fin.read(CHUNK)
                if not buf:
                    break
                fout.write(buf)
                with self.lock:
                    self.done_bytes += len(buf)
        shutil.copystat(src, dst, follow_symlinks=False)

    def _copy(self, src: str, dst: str) -> None:
        try:
            st = os.lstat(src)
        except OSError as exc:
            self._err(src, exc)
            return
        try:
            if stat.S_ISLNK(st.st_mode):
                os.symlink(os.readlink(src), dst)
                try:
                    shutil.copystat(src, dst, follow_symlinks=False)
                except (OSError, NotImplementedError):
                    pass
            elif stat.S_ISREG(st.st_mode):
                self._copy_file(src, dst)
            elif stat.S_ISDIR(st.st_mode):
                os.mkdir(dst, 0o700)
                try:
                    with os.scandir(src) as it:
                        names = sorted(e.name for e in it)
                except OSError as exc:
                    self._err(src, exc)
                    names = []
                for n in names:
                    self._copy(os.path.join(src, n), os.path.join(dst, n))
                shutil.copystat(src, dst, follow_symlinks=False)
                return
            else:
                with self.lock:
                    self.skipped += 1
                    self.done_files += 1
                return
        except OSError as exc:
            self._err(src, exc)
        with self.lock:
            self.done_files += 1

    def run(self) -> None:
        try:
            for src, _ in self.sources:
                self._count(src)
            with self.lock:
                self.state = "copying"
            for src, original in self.sources:
                parts = [p for p in os.path.dirname(original).split("/") if p]
                parent = safe_makedirs(self.restore_root, [self.snapshot, *parts])
                target = numbered(os.path.join(parent, os.path.basename(original)))
                with self.lock:
                    self.items.append({
                        "source": original, "target": target,
                        "renamed": os.path.basename(target) != os.path.basename(original),
                    })
                self._copy(src, target)
            with self.lock:
                self.state = "done"
                self.message = "部分条目未能复制" if self.errors else ""
        except FileError as exc:
            with self.lock:
                self.state, self.message = "error", exc.message
        except OSError as exc:
            with self.lock:
                self.state, self.message = "error", f"找回失败：{exc.strerror or exc}"
        finally:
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
            raise FileError("bad_request", f"一次最多找回 {MAX_ITEMS} 项")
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
