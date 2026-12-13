"""Part B: once a computer has joined the PVE page, the local page (127.0.0.1:4330) stops editing vault folders."""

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


def test_local_page_hands_vault_folders_over_to_the_pve_page(env: Env, server) -> None:  # noqa: F811
    app, tok = server, {"X-Snapshot-Token": server.token}
    marker = Path(Settings().vault_managed_path)
    assert state.build_status(Settings())["vault_managed"] is None
    calls = len(env.pk_calls())
    assert req(app, "POST", "/api/config", tok, {"action": "vault-add-dir", "args": [str(env.data / "work")]})[1]["ok"] is True
    assert len(env.pk_calls()) == calls + 1

    marker.write_text('{"url": "http://192.168.1.60:8080", "source": "desktop"}\n')
    assert state.build_status(Settings())["vault_managed"] == {"url": "http://192.168.1.60:8080"}
    calls = len(env.pk_calls())
    for action in sorted(admin.VAULT_DIR_ACTIONS):
        code, r = req(app, "POST", "/api/config", tok, {"action": action, "args": [str(env.data / "work")]})
        assert code == 200 and r["ok"] is False and r["managed"] is True and r["url"] == "http://192.168.1.60:8080"
        assert "PVE 页面" in r["error"]
    assert len(env.pk_calls()) == calls, "nothing was changed on this computer"
    # Local snapshots are not the vault: their settings still work here.
    assert req(app, "POST", "/api/config", tok, {"action": "add-dir", "args": [str(env.srv / "app")]})[1]["ok"] is True
    assert admin.VAULT_DIR_ACTIONS == {"vault-add-dir", "vault-remove-dir", "vault-replace-dir", "vault-set-dir-excludes",
                                       "vault-add-exclude", "vault-remove-exclude"}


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
