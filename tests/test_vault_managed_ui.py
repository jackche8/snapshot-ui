"""v2: what the vault backs up is chosen only on the PVE page; the local page (127.0.0.1:4330) never edits it.

The local page's vault row is informational: a link to the PVE page and the fixed retention rule, nothing else."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from snapshot_ui import admin, contract, state, vault
from snapshot_ui.settings import Settings
from snapui_env import Env
from test_snapshot_ui_backend import req, server  # noqa: F401  (fixture)


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    e = Env(tmp_path).build(frequent=2, hourly=1, daily=1)
    for k, v in e.env().items():
        monkeypatch.setenv(k, v)
    return e


DIR = "/data/work"
PVE_OWNED = [*[(a, [DIR]) for a in sorted(admin.VAULT_DIR_ACTIONS)],
             ("vault-set", ["keep_env", False]), ("vault-set", ["respect_gitignore", True])]


def _refused(app, tok, url: str | None) -> None:  # noqa: ANN001
    for action, args in PVE_OWNED:
        code, r = req(app, "POST", "/api/config", tok, {"action": action, "args": args})
        assert code == 200 and r["ok"] is False and r["managed"] is True and r["url"] == url, (action, r)
        assert "PVE 页面" in r["error"]


def test_local_page_never_edits_what_the_vault_backs_up(env: Env, server, monkeypatch) -> None:  # noqa: F811, ANN001
    app, tok = server, {"X-Snapshot-Token": server.token}
    marker = Path(Settings().vault_managed_path)
    calls = len(env.pk_calls())

    def page(link: str | None) -> None:
        row = next(p for p in state.build_status(Settings())["protection"] if p["key"] == "vault")
        assert (row["url"], row["state"]) == (link, "on" if link else "off")
        _refused(app, tok, link)

    # Zero steps on the computer: no marker and no address yet.  Still refused, just without a link.
    page(None)
    # The address written into the user service at deployment.
    monkeypatch.setenv("SNAPSHOT_UI_PVE_URL", "http://192.0.2.60:8080")
    app.s.pve_url = "http://192.0.2.60:8080"
    page("http://192.0.2.60:8080")
    # A marker with a usable address wins over the service setting; an unusable one does not hide it.
    marker.write_text('{"url": "https://pve.example:8443/vault", "source": "desktop"}\n')
    page("https://pve.example:8443/vault")
    marker.write_text('{"url": "javascript:alert(1)"}')
    page("http://192.0.2.60:8080")
    marker.unlink()
    monkeypatch.setenv("SNAPSHOT_UI_PVE_URL", "javascript:alert(1)")
    app.s.pve_url = "javascript:alert(1)"
    page(None)
    assert len(env.pk_calls()) == calls, "nothing was changed on this computer and no password was asked for"
    # The frequency is still set here; local snapshots are not the vault.  Retention is fixed on the PVE.
    assert req(app, "POST", "/api/config", tok, {"action": "vault-set", "args": ["every_minutes", 30]})[1]["ok"] is True
    for key in ("keep_all_days", "keep_daily_days"):
        r = req(app, "POST", "/api/config", tok, {"action": "vault-set", "args": [key, 40]})[1]
        assert r["ok"] is False and not r.get("managed"), r
    assert req(app, "POST", "/api/config", tok, {"action": "add-dir", "args": [str(env.srv / "app")]})[1]["ok"] is True
    assert [c["action"] for c in env.pk_calls()[calls:]] == ["vault-set", "add-dir"]


@pytest.mark.parametrize("content", [
    "not json", "[]", '{"url": "javascript:alert(1)"}', '{"url": "http://a b"}', '{"url": "http://x/\\"><script>"}',
    '{"url": 5}', '{"url": "' + "http://" + "a" * 5000 + '"}',
])
def test_a_marker_that_cannot_be_trusted_gives_no_link(env: Env, content: str) -> None:
    marker = Path(Settings().vault_managed_path)
    marker.write_text(content)
    assert vault.pve_link(Settings(pve_url="")) is None
    marker.unlink()
    os.symlink("/etc/hostname", marker)
    assert vault.pve_link(Settings(pve_url="")) is None


def _node() -> str:
    import shutil

    node = shutil.which("node") or "/opt/node22/bin/node"
    if not os.path.exists(node):
        pytest.skip("没有找到 node")
    return node


def _app_js() -> str:
    from conftest import PROJECT_ROOT

    return (PROJECT_ROOT / "web" / "app.js").read_text(encoding="utf-8")


def _render(js: str, names: list[str], call: str, st: dict | None) -> object:
    """Run the named top-level definitions of app.js in node (icons stubbed) and return `call`'s value."""
    import re
    import subprocess

    parts = ["const icon = () => ''"]  # the icon set is markup only
    for name in names:
        # A definition runs until the next top-level statement or comment.
        m = re.search(rf"^(?:const {name} = |function {name}\().*?(?=^(?:const |let |function |async function |// |/\*))",
                      js, re.M | re.S)
        assert m, name
        parts.append(m.group(0))
    script = "\n".join([*parts, f"const ST = {json.dumps(st)}", f"console.log(JSON.stringify({call}))"])
    return json.loads(subprocess.run([_node(), "-e", script], capture_output=True, text=True, check=True).stdout)


ROW = ["esc", "P_ICON", "P_STATE", "V_STATE", "layerRow"]
NOTE = ["esc", "vaultLayer", "managedNote"]


def test_vault_row_shows_the_pve_link_and_the_retention_rule(env: Env, monkeypatch) -> None:  # noqa: ANN001
    """The overview row: joined -> the fixed retention rule and an escaped link that opens in a new tab."""
    import html

    js = _app_js()
    monkeypatch.setenv("SNAPSHOT_UI_PVE_URL", "http://192.0.2.60:8080/vault")
    st = state.build_status(Settings())
    row = next(p for p in st["protection"] if p["key"] == "vault")
    out = _render(js, ROW, f"layerRow({json.dumps(row)})", st)
    assert html.escape(contract.RETENTION_TEXT, quote=True).replace("&#x27;", "&#39;") in out
    assert '<a class="text" href="http://192.0.2.60:8080/vault" target="_blank" rel="noopener noreferrer">' in out
    assert "已加入" in out and "立即备份" not in out
    note = _render(js, NOTE, "managedNote()", st)
    assert 'href="http://192.0.2.60:8080/vault" target="_blank" rel="noopener noreferrer"' in note
    # A hostile address from an older backend could never become markup.
    evil = {**row, "url": 'http://x/"><script>'}
    out = _render(js, ROW, f"layerRow({json.dumps(evil)})", st)
    assert "<script>" not in out and 'href="http://x/&quot;&gt;&lt;script&gt;"' in out


def test_vault_row_without_an_address_says_so_and_links_nowhere(env: Env, monkeypatch) -> None:  # noqa: ANN001
    js = _app_js()
    monkeypatch.delenv("SNAPSHOT_UI_PVE_URL", raising=False)
    st = state.build_status(Settings())
    row = next(p for p in st["protection"] if p["key"] == "vault")
    out = _render(js, ROW, f"layerRow({json.dumps(row)})", st)
    assert vault.NO_URL in out and "未加入" in out and "<a " not in out
    note = _render(js, NOTE, "managedNote()", st)
    assert "<a " not in note and "没有记录保险库页面的地址" in note


def test_local_page_has_no_backup_now_report_or_retention_setting() -> None:
    """The local page edits nothing the PVE owns: no folder or switch edits, no 立即备份, no vault report drawer,
    no retention days; only the sync frequency is a number on this computer."""
    import re

    from conftest import PROJECT_ROOT

    js = _app_js()
    page = (PROJECT_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    used = {a for pair in re.findall(r"adminDo\((?:[^,()]*\? )?'([a-z-]+)'(?: : '([a-z-]+)')?", js) for a in pair if a}
    assert "vault-set" in used and not used & admin.VAULT_DIR_ACTIONS, used
    assert 'id="exclForm"' not in js and 'id="dropZone"' not in js
    for gone in ("立即备份", "/api/vault/now", "keep_all_days", "keep_daily_days", "vault.json", "nonce"):
        assert gone not in js and gone not in page, gone
    assert 'id="vault"' not in page
    assert re.findall(r"num\('vault', '([a-z_]+)'", js) == ["every_minutes"]
    assert set(admin.LIMITS["vault"]) == {"every_minutes"}
    assert js.count("${managedNote()}") == 1 and "${esc(vl.retention)}" in js


@pytest.mark.parametrize("bad", [
    "https://:8080", "https://pve.example:99999", "https://pve.example:0", "https://pve.example:", "http:///vault",
    "https://user:pw@pve.example", "https://pve.example/vault?x=1", "https://pve.example/#top", "ftp://pve.example",
    "https://-bad-.example", "https://pve..example", "javascript:ignore",
    # 不是合法 IP 的数字地址不能当主机名（复审非阻断项）
    "http://999.1.1.1:8080", "http://192.0.2.256/", "http://1.2.3", "http://01.2.3.4", "http://0x7f.1", "https://pve.123",
])
def test_an_unusable_marker_address_never_hides_the_valid_service_address(env: Env, bad: str) -> None:
    marker = Path(Settings().vault_managed_path)
    marker.write_text(json.dumps({"url": bad, "source": "desktop"}))
    s = Settings(pve_url="https://valid.example:8443/vault")
    assert vault.pve_link(s) == "https://valid.example:8443/vault", bad
    s.pve_url = bad
    assert vault.usable_url(bad) is None and vault.pve_link(s) is None, bad


@pytest.mark.parametrize("good", [
    "https://pve.example", "http://192.0.2.60:8080", "https://pve.example:8443/vault", "http://[fd00::5]:8080/",
    "https://pve-1.lan/vault/", "http://192.0.2.10:8006", "https://1pve.lan", "https://pve.lan123",
])
def test_a_usable_marker_address_wins(env: Env, good: str) -> None:
    marker = Path(Settings().vault_managed_path)
    marker.write_text(json.dumps({"url": good}))
    s = Settings(pve_url="https://valid.example")
    assert vault.usable_url(good) == good and vault.pve_link(s) == good
