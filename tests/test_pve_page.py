"""Part C: the vault page (web/pve/) — run for real, without a browser.

There is no build step and no browser in the test environment, so the page script is executed by node inside a
very small page environment (tests/pve_page_dom.js) and pointed at the real page service, which in turn talks
to the real gate, the real host round and the fake ZFS used everywhere else.  What this can check: what text
is on the page, what can be clicked, and what happens after a click.  What it cannot check: layout and drawing.
"""
from __future__ import annotations

import json
import os
import re
import select
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from conftest import PROJECT_ROOT, read_json, write_json
from test_vault_day_uncertain import _zfs_snaps
from test_vault_intake import HOST_KEY
from test_vault_web import PASSWORD, PNG, Chain, Web, _pc, _run_script, chain, joiner  # noqa: F401  (fixtures)

PAGE = PROJECT_ROOT / "web" / "pve"
APP_JS = PAGE / "app.js"
NODE = shutil.which("node") or ("/opt/node22/bin/node" if os.path.exists("/opt/node22/bin/node") else None)
needs_node = pytest.mark.skipif(NODE is None, reason="没有找到 node，页面脚本的测试跑不了")


class Page:
    """The page script running in node: one JSON command in, one JSON answer out."""

    def __init__(self, base: str, narrow: bool = False) -> None:
        env = {"PATH": os.environ["PATH"], "PAGE_NARROW": "1" if narrow else "0", "TZ": "UTC"}
        self.proc = subprocess.Popen([NODE, str(PROJECT_ROOT / "tests" / "pve_page_dom.js"), str(APP_JS), base],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, bufsize=0)
        self.buf = b""

    def do(self, do: str, **cmd: Any) -> dict[str, Any]:
        assert self.proc.stdin and self.proc.stdout
        self.proc.stdin.write(json.dumps({"do": do, **cmd}).encode() + b"\n")
        deadline = time.time() + 60
        while b"\n" not in self.buf:
            ready, _, _ = select.select([self.proc.stdout], [], [], max(0.0, deadline - time.time()))
            chunk = os.read(self.proc.stdout.fileno(), 65536) if ready else b""
            if not chunk:
                err = self.proc.stderr.read() if self.proc.poll() is not None and self.proc.stderr else b""
                raise AssertionError(f"the page script stopped answering during {do} {cmd}: {err.decode(errors='replace')}")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        res = json.loads(line)
        assert "crash" not in res, res["crash"]
        return res

    def must(self, do: str, **cmd: Any) -> dict[str, Any]:
        res = self.do(do, **cmd)
        assert res["ok"], json.dumps(res, ensure_ascii=False)
        return res

    def wait(self, text: str, **cmd: Any) -> dict[str, Any]:
        return self.must("wait", text=text, **cmd)

    def click(self, text: str, **cmd: Any) -> dict[str, Any]:
        return self.must("click", text=text, **cmd)

    def shot(self, name: str) -> None:
        """With PVE_PAGE_SHOTS=<dir>: keep what the page looks like now, for docs/pve-page/render.py."""
        out = os.environ.get("PVE_PAGE_SHOTS")
        if out:
            Path(out).mkdir(parents=True, exist_ok=True)
            (Path(out) / f"{name}.json").write_text(json.dumps(self.must("html"), ensure_ascii=False))

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream:
                stream.close()


@pytest.fixture
def open_page():
    pages: list[Page] = []

    def _open(web: Web, narrow: bool = False, login: bool = True) -> Page:
        page = Page(web.base, narrow)
        pages.append(page)
        page.wait("登录")
        if login:
            page.must("type", id="login-password", value=PASSWORD)
            page.must("submit")
            page.wait("添加电脑")
        return page

    yield _open
    for page in pages:
        page.close()


# ---------------------------------------------------------------------------
# The files themselves
# ---------------------------------------------------------------------------

@needs_node
def test_page_helpers() -> None:
    res = subprocess.run([NODE, str(PROJECT_ROOT / "tests" / "pve_page_logic.js"), str(APP_JS)], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    assert subprocess.run([NODE, "--check", str(APP_JS)], capture_output=True, check=False).returncode == 0


def test_page_files_keep_to_the_rules(joiner: tuple[Any, Web]) -> None:
    from vault_web import server

    js, html, css = (APP_JS.read_text(), (PAGE / "index.html").read_text(), (PAGE / "app.css").read_text())
    # Names from a computer (file names, paths, reasons) reach the page as text only.
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function", "srcdoc", "javascript:"):
        assert banned not in js, banned
    assert not re.search(r"<script(?![^>]*\bsrc=)", html), "no inline script: the page's CSP would refuse it anyway"
    assert not re.search(r"\son[a-z]+\s*=", html) and "http://" not in html.replace("http://www.w3.org/", "") and "https://" not in html
    assert "url(" not in css and "@import" not in css, "nothing is loaded from anywhere else"
    # Every address the page calls exists, and the page has no address for anything destructive.
    called = set(re.findall(r"'(/api/[a-z/-]+)'", js))
    known = {path for _method, path in server.ROUTES}
    assert called and called <= known, called - known
    assert not re.search(r"/api/[a-z/-]*(delete|destroy|release|rollback|prune|hold|retention)", js, re.I)
    # Retention is named in exactly one request: the global settings form, which the host bounds and delays.
    assert js.count("post('/api/settings'") == 1 and js.count("settingsBody({") == 1
    assert not re.search(r"keep_all_days_floor|keep_daily_days_floor|min_interval_minutes|max_delete_ratio", js)
    for other in re.findall(r"post\('(/api/[a-z/-]+)', (\{[^\n]*)", js):
        assert other[0] == "/api/settings" or not re.search(r"keep_all_days|keep_daily_days|every_minutes", other[1]), other
    assert "method: 'DELETE'" not in js and "'PUT'" not in js
    # Every icon the script uses is defined in the page.
    icons = set(re.findall(r"'(i-[a-z]+)'", js)) - {"i-ok", "i-red", "i-amber", "i-mute", "i-teal", "i-w"} | {"i-ok"}
    defined = set(re.findall(r'<symbol id="(i-[a-z]+)"', html))
    assert icons <= defined, icons - defined

    # Served with a policy that allows only the page's own files.
    _host, web = joiner
    b = web.browser()
    status, body, resp = b.call("GET", "/", raw=True)
    assert status == 200 and body == (PAGE / "index.html").read_bytes()
    csp = resp.getheader("Content-Security-Policy")
    assert "default-src 'none'" in csp and "script-src 'self'" in csp and "unsafe-eval" not in csp
    assert "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]
    for path, kind in (("/app.js", "javascript"), ("/app.css", "text/css"), ("/favicon.svg", "image/svg+xml")):
        status, body, resp = b.call("GET", path, raw=True)
        assert status == 200 and kind in resp.getheader("Content-Type") and body == (PAGE / path.lstrip("/")).read_bytes()
    assert b.call("GET", "/app.js.map", raw=True)[0] == 404 and b.call("GET", "/../vault_web/store.py", raw=True)[0] in (400, 404)


# ---------------------------------------------------------------------------
# Browse, preview, versions, restore command
# ---------------------------------------------------------------------------

def _two_rounds(chain: Chain) -> list[str]:
    (chain.projects / "src").mkdir()
    (chain.projects / "app.py").write_text("print('v0')\n")
    (chain.projects / "src" / "<img src=x onerror=alert(1)> & co.txt").write_text("odd name\n")
    (chain.projects / "logo.png").write_bytes(PNG)
    (chain.projects / "blob.bin").write_bytes(bytes(range(256)) * 4)
    os.symlink("/etc/passwd", chain.projects / "passwd-link")
    chain.round(0)
    (chain.projects / "app.py").write_text("print('v1')\nprint('second line')\n")
    (chain.projects / "new-later").mkdir()
    (chain.projects / "new-later" / "n.txt").write_text("n\n")
    return chain.round(1320)


@needs_node
def test_browse_preview_versions_and_restore_command(chain: Chain, open_page: Any) -> None:
    names = _two_rounds(chain)
    assert len(names) == 2
    newest, oldest = sorted(names)[-1], sorted(names)[0]
    page = open_page(chain.web)

    # Left: the computer, its folder and its state; the first folder opens by itself on a wide screen.
    side = page.wait("/data/projects")["app"]
    assert "desktop" in side and "保险库（PVE）" in side and "本机快照" in side
    dirs = page.must("list", cls="dir")["items"]
    assert dirs[0]["text"].startswith("/data/projects") and "正常" in dirs[0]["text"] and "on" in dirs[0]["cls"].split()
    seen = page.wait("app.py")["app"]
    assert "共 2 个时间点；最近 7 天的全部保留，之后每天一份" in seen and "到期" not in seen and "截止" not in seen
    rows = [r["text"] for r in page.must("list", cls="row")["items"]]
    assert any(r.startswith("src") for r in rows) and any(r.startswith("blob.bin") and "1 KB" in r for r in rows)
    assert any(r.startswith("passwd-link") and "链接" in r for r in rows)
    assert page.do("click", text="passwd-link", exact=False)["ok"] is False, "links are listed, never opened"
    picker = page.must("choose")["options"]
    assert [o["value"] for o in picker] == [newest, oldest], "time points keep the order of the report (newest first)"

    # Text preview, with the file's versions.
    page.click("app.py", exact=False)
    seen = page.wait("second line")["app"]
    assert "print('v1')" in seen
    page.wait("这个文件在各个时间点的版本")
    page.wait("2 个时间点里有，2 个不同的版本")
    page.shot("desktop-preview")
    link = page.must("state", text="下载", tag="a")
    assert link["attrs"]["href"].startswith("/api/file?source=desktop&snap=") and "path=%2Fdata%2Fprojects%2Fapp.py" in link["attrs"]["href"]
    assert "download" in link["attrs"]

    # Another time point: same file, older content; a folder that did not exist yet says so.
    page.must("choose", value=oldest)
    seen = page.wait("print('v0')")["app"]
    assert "second line" not in seen
    rows = [r["text"] for r in page.must("list", cls="row")["items"]]
    assert not any(r.startswith("new-later") for r in rows)
    page.must("choose", value=newest)
    page.wait("second line")
    page.click("new-later", exact=False)
    page.wait("n.txt")
    page.must("choose", value=oldest)
    page.wait("这个时间点里还没有这个文件夹")
    page.shot("desktop-folder-not-in-time-point")
    page.click("projects")  # the breadcrumb back to the folder itself
    page.wait("app.py")

    # A file name that looks like markup is shown as text and opens like any other file.
    page.click("src", exact=False)
    page.wait("<img src=x onerror=alert(1)> & co.txt")
    page.click("<img src=x onerror=alert(1)> & co.txt", exact=False)
    page.wait("odd name")
    page.click("上一级", exact=False)

    # Image and other files.
    page.click("logo.png", exact=False)
    page.wait("logo.png", **{"in": "app"})
    deadline = time.time() + 10
    while not page.must("list", cls="pv-img")["items"]:
        assert time.time() < deadline
        time.sleep(0.05)
    page.click("blob.bin", exact=False)
    page.wait("这种文件不能预览")

    # Restore: the page only hands out a command for the computer.
    page.click("app.py", exact=False)
    page.wait("print('v0')")
    page.click("找回命令")
    seen = page.wait("code-vault-restore '")["layer"]
    assert f"{chain.web.base}/r/" in seen and "不覆盖任何已有文件，同名自动加序号" in seen and "/data/restore/" in seen
    page.shot("desktop-restore-command")
    page.click("好")
    page.wait("找回命令", gone=True, **{"in": "layer"})
    page.click("找回这个文件夹", exact=False)
    page.wait("code-vault-restore '")
    page.must("key", key="Escape")
    page.wait("code-vault-restore", gone=True, **{"in": "layer"})

    # Local snapshots are not on PVE: the page says where to look instead of pretending.
    page.click("在这台电脑上查看", exact=False)
    seen = page.wait("http://127.0.0.1:4330")["app"]
    assert "PVE 读不到它们" in seen
    page.shot("desktop-local-snapshots")

    made = set(page.must("calls")["calls"])
    assert made <= {"GET /api/session", "POST /api/login", "GET /api/overview", "GET /api/snapshots", "GET /api/ls",
                    "GET /api/preview", "GET /api/versions", "POST /api/restore-command"}, made
    assert sorted(s["name"] for s in _zfs_snaps(chain.p)) == sorted(names)


# ---------------------------------------------------------------------------
# Folders, exclude rules, back up now
# ---------------------------------------------------------------------------

@needs_node
def test_folder_actions_from_the_page(chain: Chain, open_page: Any) -> None:
    (chain.projects / "app.py").write_text("v0\n")
    (chain.p["remote_data"] / "notes").mkdir(exist_ok=True)
    (chain.p["remote_data"] / "notes" / "todo.md").write_text("n0\n")
    names = chain.round(0)
    snap_json_before = chain.p["snap_cfg"].read_bytes()
    page = open_page(chain.web)
    page.wait("app.py")
    cfg_path = chain.web_dir / "config" / "desktop.json"

    # Add a folder: wrong input is explained in the dialog; a dropped folder fills the path in.
    page.click("加入保险库", exact=False)
    page.wait("这台电脑上的文件夹路径")
    assert page.must("field", id="add-dir")["value"] == "/data/"
    page.must("type", id="add-dir", value="notes")
    page.must("submit")
    page.wait("要写成以 / 开头的完整路径")
    page.must("type", id="add-dir", value="/etc")
    page.must("submit")
    page.wait("这台电脑只能备份 /data 之下的文件夹")
    assert not cfg_path.exists()
    page.must("key", key="Escape")
    page.must("drop", data={"text/uri-list": "file:///data/notes/\r\n"})
    page.wait("这台电脑上的文件夹路径")
    assert page.must("field", id="add-dir")["value"] == "/data/notes"
    page.must("submit")
    page.wait("已加入，下一轮开始同步")
    assert read_json(cfg_path)["dirs"] == ["/data/projects", "/data/notes"]
    dirs = {d["text"].split("等待")[0].split("正常")[0]: d["text"] for d in page.must("list", cls="dir")["items"]}
    assert "等待" in dirs["/data/notes"], dirs
    page.wait("已加入，等待下一轮同步")  # the new folder is selected and says why it is empty

    # Exclude rules.
    page.click("排除规则")
    page.wait("只对 /data/notes")
    page.must("type", id="ex-dir", value="drafts/\n\n  *.tmp  ")
    page.must("type", id="ex-all", value="node_modules/")
    page.click("保存")
    page.wait("已保存，下一轮生效")
    saved = read_json(cfg_path)
    assert saved["dir_excludes"] == {"/data/notes": ["drafts/", "*.tmp"]} and saved["exclude"] == ["node_modules/"]
    page.click("排除规则")
    page.wait("只对 /data/notes")
    assert page.must("field", id="ex-dir")["value"] == "drafts/\n*.tmp"
    page.must("type", id="ex-all", value="../outside")
    page.click("保存")
    page.wait("排除规则里不能有 ..", **{"in": "toast"})
    assert read_json(cfg_path)["exclude"] == ["node_modules/"], "a refused change changes nothing"

    # Back up now: asked once, then shown as asked until PVE has dealt with it.
    page.click("立即备份", cls="btn", nth=0)
    page.wait("已请求。PVE 在下一轮开始备份")
    page.wait("已请求备份")
    assert page.do("click", text="已请求备份")["disabled"] is True
    after = chain.round(1320)
    assert len(after) == 2 and (chain.mount / "data" / "notes" / "todo.md").read_text() == "n0\n"

    # Remove a folder: the page says what it does and what it does not do; history stays.
    page.click("/data/notes", exact=False)
    page.wait("todo.md")
    page.click("移出保险库")
    seen = page.wait("已有的时间点不会被删除")["layer"]
    assert "这个页面没有删除时间点的功能" in seen
    page.shot("desktop-remove-folder")
    page.click("移出")
    page.wait("已移出，以后不再同步")
    assert read_json(cfg_path)["dirs"] == ["/data/projects"]
    page.wait("选择左侧的一个目录")
    assert set(names) <= set(s["name"] for s in _zfs_snaps(chain.p)) and len(_zfs_snaps(chain.p)) == 2

    # The last folder can go too; an empty vault is never shown as fine.
    page.click("/data/projects", exact=False)
    page.wait("app.py")
    page.click("移出保险库")
    page.click("移出")
    page.wait("保险库为空，拖入文件夹开始备份")
    assert read_json(cfg_path)["dirs"] == []
    assert page.must("state", text="立即备份 desktop")["disabled"] is True
    empty = page.must("snapshot")["app"]
    assert "正常" not in empty and "选择左侧的一个目录" not in empty
    assert empty.endswith("保险库为空，拖入文件夹开始备份加入之后，PVE 在下一轮开始同步这个文件夹。加入保险库")  # 右侧内容区
    page.shot("desktop-empty-vault")

    made = set(page.must("calls")["calls"])
    assert made <= {"GET /api/session", "POST /api/login", "GET /api/overview", "GET /api/snapshots", "GET /api/ls",
                    "GET /api/preview", "GET /api/versions", "POST /api/dirs", "POST /api/backup-now"}, made
    assert chain.p["snap_cfg"].read_bytes() == snap_json_before, "nothing the page did touched the host's retention settings"
    assert len(_zfs_snaps(chain.p)) == 2


# ---------------------------------------------------------------------------
# Login, small screens, empty and error states
# ---------------------------------------------------------------------------

@needs_node
def test_login_logout_small_screen_and_error_states(chain: Chain, open_page: Any) -> None:
    (chain.projects / "app.py").write_text("v0\n")
    page = open_page(chain.web, narrow=True, login=False)
    assert "/data/projects" not in page.must("snapshot")["app"], "nothing is shown before login"
    page.must("type", id="login-password", value="wrong password")
    page.must("submit")
    page.wait("密码不对")
    page.shot("mobile-login-error")
    page.must("type", id="login-password", value=PASSWORD)
    page.must("submit")

    # Before the first round: the computer is listed and says what it is waiting for; nothing claims to be fine.
    seen = page.wait("等待这台电脑的第一轮同步")
    assert "还没有保险库报告" in seen["app"] and "正常" not in seen["app"]
    assert seen["view"] in (None, "list"), "a phone starts on the list, not inside a folder"
    page.shot("mobile-waiting-first-round")
    assert page.do("click", text="加入保险库", exact=False).get("disabled") is True

    chain.round(0)
    page.wait("/data/projects")
    page.click("/data/projects", exact=False)
    seen = page.wait("app.py")
    assert seen["view"] == "detail" and seen["pane"] == "files"
    page.click("备份目录")  # the menu button on a phone
    assert page.must("snapshot")["view"] == "list"
    page.click("/data/projects", exact=False)
    page.wait("app.py")
    page.click("app.py", exact=False)
    assert page.wait("v0")["pane"] == "preview"
    page.shot("mobile-preview")
    page.click("返回文件列表")
    assert page.must("snapshot")["pane"] == "files"

    # A failure is shown as failed, with the reason, and says the existing time points are safe.
    status_path = chain.web_dir / "status" / "desktop.json"
    write_json(status_path, {**read_json(status_path), "settings_error": "PVE 上保存的目录设置无法读取"})
    seen = page.wait("PVE 上保存的目录设置无法读取。已有的 1 个时间点不受影响")["app"]
    assert "失败" in seen and "正常" not in seen
    page.shot("mobile-failed")
    page.click("app.py", exact=False)
    page.wait("v0")  # history can still be browsed while the last round failed

    page.click("退出登录")
    seen = page.wait("登录")
    assert "/data/projects" not in seen["app"] and seen["layer"] == ""


# ---------------------------------------------------------------------------
# First visit, the global settings and the password
# ---------------------------------------------------------------------------

NEW_PASSWORD = "a much better password"


@needs_node
def test_first_visit_asks_for_a_new_password_instead_of_a_login(joiner: tuple[Any, Web], tmp_path: Path, open_page: Any) -> None:
    _host, web = joiner
    (tmp_path / "web-state" / "auth.json").unlink()  # a fresh install: no password yet
    page = open_page(web, login=False)
    seen = page.wait("设置密码并进入")
    assert "第一次使用：请先设置登录密码" in seen["app"] and "添加电脑" not in seen["app"]
    assert page.must("field", id="login-password")["attrs"]["autocomplete"] == "new-password"
    page.shot("first-visit-set-password")

    page.must("type", id="login-password", value="short")
    page.must("type", id="login-password2", value="short")
    page.must("submit")
    page.wait("密码至少 10 个字符")
    page.must("type", id="login-password", value=NEW_PASSWORD)
    page.must("type", id="login-password2", value=NEW_PASSWORD + " typo")
    page.must("submit")
    page.wait("两次输入的密码不一样")
    assert page.must("calls")["calls"] == ["GET /api/session"], "nothing was sent while the form was wrong"
    assert not (tmp_path / "web-state" / "auth.json").exists()

    page.must("type", id="login-password2", value=NEW_PASSWORD)
    page.must("submit")
    page.wait("添加电脑")  # straight in, no second login
    assert "POST /api/setup" in page.must("calls")["calls"]

    # Anyone who opens the page from now on gets the ordinary login, and only the new password works.
    other = open_page(web, login=False)
    seen = other.must("snapshot")["app"]
    assert "设置密码" not in seen and "第一次使用" not in seen
    assert other.must("field", id="login-password")["attrs"]["autocomplete"] == "current-password"
    other.must("type", id="login-password", value=PASSWORD)
    other.must("submit")
    other.wait("密码不对")
    other.must("type", id="login-password", value=NEW_PASSWORD)
    other.must("submit")
    other.wait("添加电脑")


@needs_node
def test_first_visit_form_gives_way_when_someone_else_set_the_password_first(joiner: tuple[Any, Web], tmp_path: Path, open_page: Any) -> None:
    from vault_web import store

    _host, web = joiner
    (tmp_path / "web-state" / "auth.json").unlink()
    page = open_page(web, login=False)
    page.wait("设置密码并进入")
    store.set_password(PASSWORD)  # another browser finished first
    page.must("type", id="login-password", value=NEW_PASSWORD)
    page.must("type", id="login-password2", value=NEW_PASSWORD)
    page.must("submit")
    seen = page.wait("登录密码已经设置过了，请直接登录")
    assert "设置密码并进入" not in seen["app"] and "添加电脑" not in seen["app"]
    page.must("type", id="login-password", value=NEW_PASSWORD)
    page.must("submit")
    page.wait("密码不对")
    page.must("type", id="login-password", value=PASSWORD)
    page.must("submit")
    page.wait("添加电脑")


@needs_node
def test_global_settings_and_password_change_from_the_page(chain: Chain, open_page: Any) -> None:
    (chain.projects / "app.py").write_text("v0\n")
    chain.round(0)
    snap_json_before = chain.p["snap_cfg"].read_bytes()
    saved_path = chain.web_dir / "settings" / "global.json"
    page = open_page(chain.web)
    page.wait("app.py")

    def fields() -> dict[str, Any]:
        out = {key: page.must("field", id=f"set-{key}")["value"] for key in ("every_minutes", "keep_all_days", "keep_daily_days", "quota")}
        out.update({key: page.must("field", id=f"set-{key}")["checked"] for key in ("keep_env", "respect_gitignore")})
        return out

    # Opening it shows what the computers use now; nothing is written until it is saved.
    page.click("全局配置")
    seen = page.wait("自动备份间隔（分钟）")["layer"]
    for text in ("全部保留（天）", "每天一份保留（天）", "保留 .env 密钥文件", "遵守各仓库的 .gitignore", "新加电脑的空间配额",
                 "还没有保存过", "改短要等 7 天才生效", "不会低于 PVE 宿主机设定的下限", "登录密码", "修改密码"):
        assert text in seen, text
    assert fields() == {"every_minutes": "20", "keep_all_days": "7", "keep_daily_days": "30", "quota": "50G",
                        "keep_env": True, "respect_gitignore": True}
    assert page.must("field", id="set-keep_all_days")["attrs"]["min"] == "7"
    assert not saved_path.exists()
    page.shot("global-settings")

    # A value the host would refuse is explained in the dialog, and nothing is saved.
    page.must("type", id="set-keep_all_days", value="3")
    page.click("保存")
    page.wait("「全部保留」要填 7 到 3650 之间的整数（天）", **{"in": "layer"})
    page.must("type", id="set-keep_all_days", value="90")
    page.click("保存")
    page.wait("「每天一份」的天数（30）不能比「全部保留」的天数（90）少", **{"in": "layer"})
    assert not saved_path.exists()

    # Longer retention, another interval, one switch off, another quota: saved and in force.
    for key, value in (("every_minutes", "30"), ("keep_all_days", "14"), ("keep_daily_days", "60"), ("quota", "200g")):
        page.must("type", id=f"set-{key}", value=value)
    page.must("check", id="set-keep_env", on=False)
    page.click("保存")
    page.wait("已保存，下一轮备份开始生效", **{"in": "toast"})
    assert page.must("snapshot")["layer"] == "", "the dialog closes after saving"
    saved = read_json(saved_path)
    assert {k: saved[k] for k in ("every_minutes", "keep_all_days", "keep_daily_days", "keep_env", "respect_gitignore", "quota")} == {
        "every_minutes": 30, "keep_all_days": 14, "keep_daily_days": 60, "keep_env": False, "respect_gitignore": True, "quota": "200G"}
    assert saved["pending_keep"] is None
    page.click("全局配置")
    seen = page.wait("对所有电脑生效。")["layer"]
    assert "还没有保存过" not in seen
    assert fields() == {"every_minutes": "30", "keep_all_days": "14", "keep_daily_days": "60", "quota": "200G",
                        "keep_env": False, "respect_gitignore": True}

    # Shorter retention: the page says it waits, and keeps saying so until it is taken back.
    page.must("type", id="set-keep_all_days", value="7")
    page.must("type", id="set-keep_daily_days", value="30")
    page.click("保存")
    page.wait("已保存。保留时间改短要等 7 天才生效，在这之前可以随时改回来", **{"in": "toast"})
    saved = read_json(saved_path)
    assert (saved["keep_all_days"], saved["keep_daily_days"]) == (14, 60) and saved["pending_keep"]["keep_all_days"] == 7
    page.click("全局配置")
    seen = page.wait("保留时间将在")["layer"]
    assert "改为：全部保留 7 天，每天一份保留 30 天" in seen and "仍按全部保留 14 天、每天一份保留 60 天执行" in seen
    assert (fields()["keep_all_days"], fields()["keep_daily_days"]) == ("7", "30")
    page.shot("global-settings-pending")
    page.must("type", id="set-keep_all_days", value="14")
    page.must("type", id="set-keep_daily_days", value="60")
    page.click("保存")
    page.wait("已保存，下一轮备份开始生效", **{"in": "toast"})
    assert read_json(saved_path)["pending_keep"] is None
    assert chain.p["snap_cfg"].read_bytes() == snap_json_before

    # The password is changed in the same place, with the current one.
    page.click("全局配置")
    page.wait("修改密码")
    for cur, new, again, problem in ((PASSWORD, "short", "short", "密码至少 10 个字符"),
                                     (PASSWORD, NEW_PASSWORD, NEW_PASSWORD + "x", "两次输入的密码不一样"),
                                     ("not the password", NEW_PASSWORD, NEW_PASSWORD, "现在的密码不对")):
        for field_id, value in (("pw-current", cur), ("pw-new", new), ("pw-again", again)):
            page.must("type", id=field_id, value=value)
        page.must("submit")
        page.wait(problem, **{"in": "layer"})
    page.must("type", id="pw-current", value=PASSWORD)
    page.must("submit")
    page.wait("密码已修改，其他设备上的登录已失效", **{"in": "toast"})
    assert page.must("field", id="pw-new")["value"] == "", "the fields are cleared"
    page.must("key", key="Escape")
    page.wait("app.py")  # this browser stays logged in

    other = open_page(chain.web, login=False)
    other.must("type", id="login-password", value=PASSWORD)
    other.must("submit")
    other.wait("密码不对")
    other.must("type", id="login-password", value=NEW_PASSWORD)
    other.must("submit")
    other.wait("添加电脑")
    used = set(page.must("calls")["calls"])
    assert {"GET /api/settings", "POST /api/settings", "POST /api/password"} <= used


# ---------------------------------------------------------------------------
# Add a computer: the wizard, with the real command run on a (fake) computer
# ---------------------------------------------------------------------------

@needs_node
def test_add_computer_wizard_end_to_end(joiner: tuple[Any, Web], tmp_path: Path, open_page: Any) -> None:
    host, web = joiner
    page = open_page(web)
    page.click("添加电脑", cls="pri", nth=0)
    seen = page.wait("填写电脑信息")["layer"]
    for title in ("在这台电脑的终端里运行一次", "核对主机指纹", "登记并写入只读授权"):
        assert title in seen
    page.must("type", id="j-name", value="Lap Top")
    page.must("type", id="j-root", value="/home/alice/")
    page.must("submit")
    page.wait("电脑名")
    assert not page.must("list", cls="cmd")["items"], "a refused name produces no command"
    page.must("type", id="j-name", value="laptop")
    page.must("submit")
    seen = page.wait("sudo python3 /tmp/vault-join.py")["layer"]
    assert "加入码 24 小时内有效，只能用一次" in seen and "等待这台电脑报到" in seen
    page.shot("desktop-wizard-command")
    command = page.must("list", cls="cmd")["items"][0]["text"]
    code = re.search(r"/j/([A-Za-z0-9_-]+)/install\.py", command).group(1)
    assert command.startswith(f"curl -fsS '{web.base}/j/{code}/install.py'") and "sha256sum -c" in command

    # The computer runs the command (here: the real script against a scratch directory).
    pc = tmp_path / "pc"
    (pc / "etc" / "ssh").mkdir(parents=True)
    (pc / "etc" / "ssh" / "ssh_host_ed25519_key.pub").write_text(HOST_KEY + " root@laptop\n")
    (pc / "home" / "alice").mkdir(parents=True)
    script = tmp_path / "vault-join.py"
    script.write_bytes(_pc(web, code, "install.py", raw=True)[1])
    result: dict[str, Any] = {}
    runner = threading.Thread(target=lambda: result.update(run=_run_script(script, pc, False)), daemon=True)
    runner.start()

    seen = page.wait("和终端里显示的指纹一样，再点确认", timeout=30000)["layer"]
    assert "SHA256:" in seen and "电脑已报到" in seen and "没有 ZFS：只加入保险库" in seen
    assert os.listdir(host.web / "queue") == [] and not (host.web / "sources" / "laptop.json").exists(), "nothing registered before the user confirms"
    page.shot("desktop-wizard-fingerprint")
    page.click("一致，继续")
    seen = page.wait("已写入只读拉取授权", timeout=30000)["layer"]
    runner.join(timeout=60)
    assert result["run"].returncode == 0, result["run"].stdout + result["run"].stderr
    fingerprint = re.search(r"SHA256:[A-Za-z0-9+/]+", seen).group(0)
    assert fingerprint in result["run"].stdout, "the page and the terminal show the same fingerprint"
    assert "sudo python3 /usr/local/lib/snapshot-ui/vault-uninstall.py" in seen and "完成" in seen
    page.shot("desktop-wizard-done")

    # Straight on to choosing folders for the new computer.
    page.click("选择要备份的文件夹")
    page.wait("加入保险库：laptop")
    assert page.must("field", id="add-dir")["value"] == "/home/alice/"
    page.must("type", id="add-dir", value="/home/alice/code")
    page.must("submit")
    page.wait("已加入，下一轮开始同步")
    assert read_json(host.web / "config" / "laptop.json")["dirs"] == ["/home/alice/code"]
    assert "laptop" in page.must("snapshot")["app"]

    # Fingerprints differ: cancelled, and nothing is registered.
    page.click("添加电脑", cls="pri", nth=0)
    page.wait("填写电脑信息")
    page.must("type", id="j-name", value="tablet")
    page.must("type", id="j-root", value="/home/bob")
    page.must("submit")
    page.wait("sudo python3 /tmp/vault-join.py")
    code2 = re.search(r"/j/([A-Za-z0-9_-]+)/install\.py", page.must("list", cls="cmd")["items"][0]["text"]).group(1)
    assert code2 != code
    assert _pc(web, code2, "hello", {"host_keys": [HOST_KEY], "has_zfs": True, "hostname": "tablet"})[0] == 200
    page.wait("和终端里显示的指纹一样，再点确认")
    page.click("不一致")
    page.wait("指纹不一致，已取消，PVE 上没有做任何登记")
    assert not (host.web / "sources" / "tablet.json").exists() and _pc(web, code2, "wait")[1]["state"] == "failed"
    page.click("重新开始")
    page.wait("生成命令")

    made = set(page.must("calls")["calls"])
    assert made <= {"GET /api/session", "POST /api/login", "GET /api/overview", "GET /api/snapshots", "GET /api/ls",
                    "POST /api/join", "GET /api/join", "POST /api/join/confirm", "POST /api/join/cancel", "POST /api/dirs"}, made
