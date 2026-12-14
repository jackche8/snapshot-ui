"""v2: what the vault backs up is chosen only on the PVE page; the local page (127.0.0.1:4330) never edits it."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from snapshot_ui import admin, state, vault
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

    def page(url: str | None, managed: str | None, link: str | None) -> None:
        st = state.build_status(Settings())
        assert (st["pve_url"], st["vault_managed"]) == (url, {"url": managed} if managed else None)
        _refused(app, tok, link)

    # Zero steps on the computer: no marker and no address yet.  Still refused, just without a link.
    page(None, None, None)
    # The address written into the user service at deployment.
    monkeypatch.setenv("SNAPSHOT_UI_PVE_URL", "http://192.168.1.60:8080")
    app.s.pve_url = "http://192.168.1.60:8080"
    page("http://192.168.1.60:8080", None, "http://192.168.1.60:8080")
    # A marker with a usable address wins over the service setting; an unusable one does not hide it.
    marker.write_text('{"url": "https://pve.example:8443/vault", "source": "desktop"}\n')
    page("http://192.168.1.60:8080", "https://pve.example:8443/vault", "https://pve.example:8443/vault")
    marker.write_text('{"url": "javascript:alert(1)"}')
    page("http://192.168.1.60:8080", None, "http://192.168.1.60:8080")
    marker.unlink()
    monkeypatch.setenv("SNAPSHOT_UI_PVE_URL", "javascript:alert(1)")
    app.s.pve_url = "javascript:alert(1)"
    page(None, None, None)
    assert len(env.pk_calls()) == calls, "nothing was changed on this computer and no password was asked for"
    # Frequency and retention days are still set here; local snapshots are not the vault.
    assert req(app, "POST", "/api/config", tok, {"action": "vault-set", "args": ["every_minutes", 30]})[1]["ok"] is True
    assert req(app, "POST", "/api/config", tok, {"action": "vault-set", "args": ["keep_daily_days", 40]})[1]["ok"] is True
    assert req(app, "POST", "/api/config", tok, {"action": "add-dir", "args": [str(env.srv / "app")]})[1]["ok"] is True
    assert [c["action"] for c in env.pk_calls()[calls:]] == ["vault-set", "vault-set", "add-dir"]


@pytest.mark.parametrize("content", [
    "not json", "[]", '{"url": "javascript:alert(1)"}', '{"url": "http://a b"}', '{"url": "http://x/\\"><script>"}',
    '{"url": 5}', '{"url": "' + "http://" + "a" * 5000 + '"}',
])
def test_a_marker_that_cannot_be_trusted_gives_no_link(env: Env, content: str) -> None:
    marker = Path(Settings().vault_managed_path)
    marker.write_text(content)
    assert vault.managed(Settings()) is None
    marker.unlink()
    os.symlink("/etc/hostname", marker)
    assert vault.managed(Settings()) is None


def test_local_page_script_points_to_the_pve_page_instead_of_asking_for_a_password() -> None:
    """v2: the local page has no way to edit what the vault backs up, marker or not, and the link it shows is
    built from the validated addresses only (marker first, then SNAPSHOT_UI_PVE_URL)."""
    import json
    import re
    import shutil
    import subprocess

    from conftest import PROJECT_ROOT

    js = (PROJECT_ROOT / "web" / "app.js").read_text()
    used = {a for pair in re.findall(r"adminDo\((?:[^,()]*\? )?'([a-z-]+)'(?: : '([a-z-]+)')?", js) for a in pair if a}
    assert "vault-set" in used and not used & admin.VAULT_DIR_ACTIONS, used
    # The two global switches are shown only (the backend refuses them as well, see the test above).
    assert re.findall(r"<input type=\"checkbox\" \$\{v\.(keep_env|respect_gitignore) \? 'checked' : ''\} disabled ", js) \
        == ["keep_env", "respect_gitignore"]
    assert 'id="exclForm"' not in js and 'id="dropZone"' not in js
    # The note: escaped address, opened in a new tab without handing over the opener; shown in the folder drawer
    # and in the vault drawer.
    note = re.search(r"^const managedNote = .+?</div></div>`$", js, re.M | re.S).group(0)
    assert 'href="${esc(pveUrl())}"' in note and 'target="_blank" rel="noopener noreferrer"' in note
    assert js.count("${managedNote()}") == 3 and js.count("${vaultPart}") == 1
    rule = re.search(r"^const pveUrl = (.+)$", js, re.M).group(1)
    node = shutil.which("node") or "/opt/node22/bin/node"
    if not os.path.exists(node):
        pytest.skip("没有找到 node")
    cases = [{"vault_managed": {"url": "https://a"}, "pve_url": "http://b"}, {"vault_managed": None, "pve_url": "http://b"},
             {"vault_managed": None, "pve_url": None}, None]
    script = f"console.log(JSON.stringify({json.dumps(cases)}.map((ST) => ({rule})())))"
    out = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out == ["https://a", "http://b", "", ""], "the same order as vault.pve_link on the backend"
