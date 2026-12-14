"""桌面图标（%F）与 Nautilus 右键脚本的入口：只接受文件夹、路径经 URL 编码、不经 shell。

用假的 open-web-service 记录收到的参数，不打开浏览器、不启动服务。
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from snapui_env import PROJECT_ROOT

OPEN = PROJECT_ROOT / "deploy" / "snapshot-ui-open"
NAUTILUS = PROJECT_ROOT / "deploy" / "nautilus-加入备份"


@pytest.fixture()
def opener(tmp_path: Path) -> tuple[Path, dict]:
    log = tmp_path / "opener.jsonl"
    fake = tmp_path / "open-web-service"
    fake.write_text(f"#!/usr/bin/python3 -I\nimport json, sys\nopen({str(log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n", encoding="utf-8")
    fake.chmod(0o755)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "SNAPSHOT_UI_OPENER": str(fake)}
    return log, env


def run(opener: tuple[Path, dict], *args: str, cmd: Path = OPEN, cwd: Path | None = None) -> tuple[list[str], dict]:
    log, env = opener
    if log.exists():
        log.unlink()
    subprocess.run([str(cmd), *args], env=env, cwd=cwd, check=True, timeout=10)
    argv = json.loads(log.read_text(encoding="utf-8"))
    assert argv[0] == "snapshot-ui.service"
    url = urlsplit(argv[1])
    assert (url.scheme, url.netloc, url.path) == ("http", "localhost:4330", "/")
    return argv, {k: v[0] for k, v in parse_qs(url.query).items()}


def test_no_path_opens_page(opener) -> None:
    argv, q = run(opener)
    assert argv[1] == "http://localhost:4330/" and q == {}


def test_directory_is_encoded_and_resolved(opener, tmp_path: Path) -> None:
    # 名称里带 shell 与 URL 的特殊字符：只作为编码后的参数传递
    d = tmp_path / "项目 a&b=c?#;$(touch pwned)`x` 'q'"
    d.mkdir()
    link = tmp_path / "link"
    link.symlink_to(d)
    argv, q = run(opener, "--src", "ext", str(link))
    assert q == {"add": str(d), "src": "ext"}  # 解析成真实路径
    assert "&b=c" not in argv[1] and " " not in argv[1] and "$(" not in argv[1]
    assert not (Path.cwd() / "pwned").exists() and not (tmp_path / "pwned").exists()
    _, q = run(opener, "--src", "ctx", f"file://{d.as_posix().replace(' ', '%20').replace('#', '%23').replace('?', '%3F')}")
    assert q["add"] == str(d) and q["src"] == "ctx"


def test_rejects_non_directories(opener, tmp_path: Path) -> None:
    f = tmp_path / "报价单.pdf"
    f.write_text("x", encoding="utf-8")
    _, q = run(opener, str(f))
    assert q == {"add": str(f), "add_error": "not_dir", "src": "ext"}
    _, q = run(opener, str(tmp_path / "nope"))
    assert q["add_error"] == "not_dir"
    _, q = run(opener, "/tmp/a\nb")
    assert q == {"add_error": "bad_path", "src": "ext"}
    _, q = run(opener, "file://other-host/data/x")
    assert q["add_error"] == "not_dir"
    _, q = run(opener, "--src", "evil&x=1", str(tmp_path))
    assert q["src"] == "ext"  # 来源只接受 ext / ctx


def test_nautilus_script_passes_selection(opener, tmp_path: Path) -> None:
    d = tmp_path / "选中的 文件夹"
    d.mkdir()
    (tmp_path / "second").mkdir()
    # Nautilus 以选中项为参数、当前文件夹为工作目录；只取第一个
    _, q = run(opener, "选中的 文件夹", "second", cmd=NAUTILUS, cwd=tmp_path)
    assert q == {"add": str(d), "src": "ctx"}
    # 名称以 - 开头也不会被当成选项
    dash = tmp_path / "--src"
    dash.mkdir()
    _, q = run(opener, "--src", cmd=NAUTILUS, cwd=tmp_path)
    assert q == {"add": str(dash), "src": "ctx"}


INSTALLED_ROOT = "/data/projects/snapshot-ui"  # where deploy/backup.desktop and the Nautilus script expect the checkout


def test_desktop_entry_passes_files() -> None:
    """The desktop entry and the Nautilus script name the installed checkout, not wherever this test runs
    (a worktree, CI); the launcher they name ships in this checkout at the same relative path."""
    text = (PROJECT_ROOT / "deploy" / "backup.desktop").read_text(encoding="utf-8")
    exec_line = next(x for x in text.splitlines() if x.startswith("Exec="))
    assert exec_line == f"Exec={INSTALLED_ROOT}/deploy/snapshot-ui-open --src ext %F"
    assert f'exec {INSTALLED_ROOT}/deploy/snapshot-ui-open --src ctx -- "$@"' in NAUTILUS.read_text(encoding="utf-8")
    assert os.access(OPEN, os.X_OK) and os.access(NAUTILUS, os.X_OK)
