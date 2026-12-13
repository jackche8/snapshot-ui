"""Part B: the one-time restore command run on the computer (system/code-vault-restore)."""

from __future__ import annotations

import io
import os
import tarfile
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from conftest import SYSTEM_DIR, load_script_module

SNAP = "code-20261213T184000Z-abcdefgh"
TICKET = "/r/" + "t" * 32


@pytest.fixture(scope="module")
def helper() -> Any:
    return load_script_module(SYSTEM_DIR / "code-vault-restore", "code_vault_restore_test")


def _tar(members: list[tuple[str, str, Any]]) -> bytes:
    """members: (name, kind, payload) with kind in dir|file|sym|hard|dev|fifo."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w|", format=tarfile.PAX_FORMAT) as tar:
        for name, kind, payload in members:
            info = tarfile.TarInfo(name)
            info.mtime = 1_700_000_000
            if kind == "dir":
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(info)
            elif kind == "file":
                data = payload.encode()
                info.size, info.mode = len(data), 0o4755
                tar.addfile(info, io.BytesIO(data))
            elif kind == "sym":
                info.type, info.linkname = tarfile.SYMTYPE, payload
                tar.addfile(info)
            elif kind == "hard":
                info.type, info.linkname = tarfile.LNKTYPE, payload
                tar.addfile(info)
            elif kind == "dev":
                info.type, info.devmajor, info.devminor = tarfile.CHRTYPE, 1, 3
                tar.addfile(info)
            elif kind == "fifo":
                info.type = tarfile.FIFOTYPE
                tar.addfile(info)
    return buf.getvalue()


class _Server:
    def __init__(self) -> None:
        self.body = b""
        self.status = 200
        self.headers = {"X-Restore-Snapshot": SNAP, "X-Restore-Path": "/data/projects/app"}
        self.hits = 0
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802
                outer.hits += 1
                self.send_response(outer.status)
                for k, v in outer.headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(outer.body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}{TICKET}"


@pytest.fixture
def srv() -> Any:
    s = _Server()
    yield s
    s.httpd.shutdown()


def test_folder_lands_under_snapshot_and_original_path(helper: Any, srv: _Server, tmp_path: Path) -> None:
    srv.body = _tar([("app", "dir", None), ("app/main.py", "file", "print(1)\n"), ("app/sub", "dir", None),
                     ("app/sub/a.txt", "file", "a"), ("app/link", "sym", "main.py")])
    dest = tmp_path / "restore"
    where, ext = helper.restore(srv.url, str(dest))
    base = dest / SNAP / "data" / "projects" / "app"
    assert where == str(base) and (ext.files, ext.folders, ext.skipped) == (3, 2, 0)
    assert (base / "main.py").read_text() == "print(1)\n" and (base / "sub" / "a.txt").read_text() == "a"
    assert os.readlink(base / "link") == "main.py"
    assert (base / "main.py").stat().st_mode & 0o7000 == 0, "setuid bits are dropped"
    assert int((base / "main.py").stat().st_mtime) == 1_700_000_000


def test_same_name_gets_a_number_and_nothing_is_overwritten(helper: Any, srv: _Server, tmp_path: Path) -> None:
    dest = tmp_path / "restore"
    srv.body = _tar([("app", "dir", None), ("app/main.py", "file", "v1")])
    first, _ = helper.restore(srv.url, str(dest))
    srv.body = _tar([("app", "dir", None), ("app/main.py", "file", "v2")])
    second, _ = helper.restore(srv.url, str(dest))
    third, _ = helper.restore(srv.url, str(dest))
    assert [Path(p).name for p in (first, second, third)] == ["app", "app (2)", "app (3)"]
    assert (Path(first) / "main.py").read_text() == "v1" and (Path(second) / "main.py").read_text() == "v2"

    srv.headers["X-Restore-Path"] = urllib.parse.quote("/data/projects/报告.docx")
    srv.body = _tar([("报告.docx", "file", "one")])
    f1, _ = helper.restore(srv.url, str(dest))
    srv.body = _tar([("报告.docx", "file", "two")])
    f2, _ = helper.restore(srv.url, str(dest))
    assert Path(f1).name == "报告.docx" and Path(f2).name == "报告 (2).docx"
    assert Path(f1).read_text() == "one" and Path(f2).read_text() == "two"


def test_hostile_archive_cannot_leave_the_restored_item(helper: Any, srv: _Server, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("untouched")
    srv.body = _tar([
        ("app", "dir", None),
        ("../evil.txt", "file", "x"), ("/etc/evil.txt", "file", "x"), ("app/../../evil2.txt", "file", "x"),
        ("other/evil3.txt", "file", "x"),
        ("app/out", "sym", str(outside)),             # a link pointing outside ...
        ("app/out/keep.txt", "file", "overwritten"),  # ... then a write "through" it
        ("app/out/new.txt", "file", "planted"),
        ("app/dev", "dev", None), ("app/pipe", "fifo", None), ("app/hard", "hard", "/etc/passwd"),
        ("app/ok.txt", "file", "ok"),
        ("app", "dir", None),
    ])
    dest = tmp_path / "restore"
    where, ext = helper.restore(srv.url, str(dest))
    base = Path(where)
    assert (base / "ok.txt").read_text() == "ok"
    assert (outside / "keep.txt").read_text() == "untouched" and sorted(os.listdir(outside)) == ["keep.txt"]
    assert not (tmp_path / "evil.txt").exists() and not (dest / "evil.txt").exists() and not (dest / SNAP / "evil2.txt").exists()
    assert not (base.parent / "other").exists()
    # The folder the archive wrote to first is a real folder; the same-named link could not replace it.
    assert (base / "out").is_dir() and not (base / "out").is_symlink()
    assert (base / "out" / "new.txt").read_text() == "planted"
    assert not (base / "dev").exists() and not (base / "pipe").exists() and not (base / "hard").exists()
    assert ext.skipped >= 8


def test_restore_folder_or_parents_that_are_links_are_refused(helper: Any, srv: _Server, tmp_path: Path) -> None:
    srv.body = _tar([("app", "dir", None), ("app/a", "file", "a")])
    target = tmp_path / "elsewhere"
    target.mkdir()
    link = tmp_path / "restore-link"
    link.symlink_to(target)
    with pytest.raises(helper.RestoreError):
        helper.restore(srv.url, str(link))
    dest = tmp_path / "restore"
    (dest / SNAP).mkdir(parents=True)
    (dest / SNAP / "data").symlink_to(target)
    with pytest.raises(helper.RestoreError):
        helper.restore(srv.url, str(dest))
    assert os.listdir(target) == []


@pytest.mark.parametrize("headers", [
    {"X-Restore-Snapshot": "../x", "X-Restore-Path": "/data/a"},
    {"X-Restore-Snapshot": SNAP, "X-Restore-Path": "/data/../../etc/a"},
    {"X-Restore-Snapshot": SNAP, "X-Restore-Path": "relative/a"},
    {"X-Restore-Snapshot": SNAP, "X-Restore-Path": "/"},
    {},
])
def test_bad_server_answers_are_refused(helper: Any, srv: _Server, tmp_path: Path, headers: dict[str, str]) -> None:
    srv.headers = headers
    srv.body = _tar([("a", "file", "a")])
    with pytest.raises(helper.RestoreError):
        helper.restore(srv.url, str(tmp_path / "restore"))
    assert not (tmp_path / "restore").exists() or not any((tmp_path / "restore").rglob("a"))


def test_bad_urls_used_tickets_and_cli(helper: Any, srv: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for url in ("file:///etc/passwd", "http://127.0.0.1/other", srv.url + "?x=1", "ftp://x/r/" + "t" * 32, "-x"):
        assert helper.main([url, "--dest", str(tmp_path / "r")]) in (1, 2)
    assert srv.hits == 0
    srv.status = 410
    assert helper.main([srv.url, "--dest", str(tmp_path / "r")]) == 1
    assert "重新生成" in capsys.readouterr().err
    srv.status, srv.body = 200, _tar([("app", "dir", None), ("app/a", "file", "a")])
    assert helper.main([srv.url, "--dest", str(tmp_path / "r")]) == 0
    out = capsys.readouterr().out
    assert "已找回到" in out and "原来位置的文件没有被改动" in out
    whole = _tar([("app", "dir", None), ("app/big.bin", "file", "x" * 50_000), ("app/z", "file", "z")])
    for cut in (30_000, 51_800):  # inside a file's data, and just before the end-of-archive marker
        srv.body = whole[:cut]
        assert helper.main([srv.url, "--dest", str(tmp_path / "r")]) == 1
        assert "传输没有完成" in capsys.readouterr().err
