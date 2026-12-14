"""Real rounds driven by what the PVE page saved: the page's requests go through the real code-vault-intake,
the host (code-vault-snap, routed) drives the container's code-vault-sync over real rsync.

Split out of test_vault_intake.py (which keeps the intake's own checks) so the two run in parallel.
Red lines covered here:
  * removing a directory on the page only stops future syncs; existing snapshots and the mirror stay;
  * a selection counts as applied only once a held snapshot was taken with it;
  (rule changes, sizes and usage: test_vault_rule_change_rounds.py)
"""

from __future__ import annotations

import os
import sys
import shutil
from pathlib import Path
from typing import Any

import pytest

import fakezfs
from conftest import CODE_VAULT_COMMON_PATH, SYSTEM_DIR, load_script_module, read_json, write_json
from test_vault_known_issues import T0
from test_vault_day_uncertain import _zfs_snaps
from test_vault_report_order import _run_routed_snap, _setup_routed_env

INTAKE_PATH = SYSTEM_DIR / "code-vault-intake"
cvc = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_page_rounds_test")


# ---------------------------------------------------------------------------
# End to end: PVE-managed directories drive the real host + container + agent chain.
# ---------------------------------------------------------------------------


class PageRig:
    """Real host rounds (routed code-vault-snap with the container's code-vault-sync) and the real intake."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: str) -> None:
        self.p = _setup_routed_env(tmp_path / "pve", min_interval_minutes=10)
        self.web = tmp_path / "web"
        (self.web / "queue").mkdir(parents=True)
        monkeypatch.setenv("CODE_VAULT_WEB_DIR", str(self.web))
        monkeypatch.setenv("CODE_VAULT_SNAP_CONFIG", str(self.p["snap_cfg"]))
        monkeypatch.setenv("SYSTEMCTL_BIN", "/bin/true")
        monkeypatch.setenv("LOGGER_BIN", "/bin/true")
        self.intake = load_script_module(INTAKE_PATH, module)
        self.seq = 0

    def ask(self, body: dict[str, Any]) -> dict[str, Any]:
        self.seq += 1
        rid = f"{2000 + self.seq}-{self.seq:016x}"
        write_json(self.web / "queue" / f"{rid}.json", {**body, "id": rid})
        self.intake.process_queue()
        return read_json(self.web / "result" / f"{rid}.json")

    def rnd(self, at: int) -> Any:
        return _run_routed_snap(self.p, now_ts=T0 + at,
                                extra_env={"CODE_VAULT_BOOTTIME": str(32_100 + at), "CODE_VAULT_WEB_DIR": str(self.web)})


def test_removing_a_directory_on_the_page_only_stops_future_syncs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = PageRig(tmp_path, monkeypatch, "code_vault_intake_e2e")
    p, web, ask, rnd = rig.p, rig.web, rig.ask, rig.rnd
    cfg = read_json(p["desktop_cfg"])
    cfg["vault"]["dirs"] = ["/data/projects", "/data/notes"]
    write_json(p["desktop_cfg"], cfg)
    (p["remote_data"] / "notes").mkdir(exist_ok=True)
    app, note = p["remote_data"] / "projects" / "app.py", p["remote_data"] / "notes" / "todo.md"
    app.write_text("v0\n")
    note.write_text("n0\n")

    # Round 1: nothing set on the page yet, the PC's own list drives (smooth migration).
    assert rnd(0).returncode == 0
    mirror = Path(p["mountpoint"]) / "data"
    assert (mirror / "projects" / "app.py").read_text() == "v0\n" and (mirror / "notes" / "todo.md").read_text() == "n0\n"
    status = read_json(web / "status" / "desktop.json")
    assert status["report"]["status"] == "backed_up" and status["effective_config"]["root"] == "/data"
    assert sorted(status["effective_config"]["dirs"]) == ["/data/notes", "/data/projects"]
    snaps1 = [s["name"] for s in _zfs_snaps(p)]
    assert len(snaps1) == 1

    # The page removes /data/notes and asks for a backup now.
    globs = {"exclude": cfg["vault"]["exclude"], "keep_env": True, "respect_gitignore": True}
    only_projects = {"globals": globs, "units": [{"path": "/data/projects", "include": None, "exclude": []}]}
    assert ask({"kind": "selection", "source": "desktop", "base_revision": 0, "selection": only_projects})["revision"] == 1
    saved = (web / "config" / "desktop.json").read_bytes()
    assert ask({"kind": "backup_now", "source": "desktop"})["ok"] is True
    nonce = read_json(web / "request" / "desktop.json")["nonce"]
    app.write_text("v1\n")
    note.write_text("n1 must not be copied\n")
    # The host's own minimum interval is a floor the page cannot get around.
    assert rnd(120).returncode == 0
    assert (mirror / "projects" / "app.py").read_text() == "v0\n" and len(_zfs_snaps(p)) == 1
    r2 = rnd(660)  # past the host floor, still inside the PC's 20 minute schedule: the request forces it
    assert r2.returncode == 0, r2.stderr
    assert (mirror / "projects" / "app.py").read_text() == "v1\n"
    assert (mirror / "notes" / "todo.md").read_text() == "n0\n", "a removed directory is no longer synced"
    rep = read_json(p["report_path"])
    assert rep["status"] == "backed_up" and rep["effective_config"]["dirs"] == ["/data/projects"]
    assert rep["triggered_by_nonce"] == nonce
    snaps2 = [s["name"] for s in _zfs_snaps(p)]
    assert snaps2[: len(snaps1)] == snaps1 and len(snaps2) == 2, "history stays; removing a directory deletes nothing"
    assert not any(c[0] in ("destroy", "release") for c in fakezfs.load_state(str(p["zfs_state"]))["history"])
    # The PC's own list is no longer what counts, even though it still names /data/notes.
    assert "/data/notes" in read_json(p["desktop_cfg"])["vault"]["dirs"]

    # The same request is not served twice.
    p["pct_log"].write_text("")
    assert rnd(1320).returncode == 0
    assert len(_zfs_snaps(p)) == 2

    # A request made on the PC itself still works beside the page's, and neither replays the other.
    p["request_file"].parent.mkdir(parents=True, exist_ok=True)
    p["request_file"].write_text("pc-request-1\n")
    app.write_text("v1b\n")
    assert rnd(1980).returncode == 0  # 11 minutes after the last sync: only the PC's request can force it
    assert (mirror / "projects" / "app.py").read_text() == "v1b\n"
    assert read_json(p["report_path"])["triggered_by_nonce"] == "pc-request-1"
    assert rnd(2640).returncode == 0
    assert len(_zfs_snaps(p)) == 3, "the page's older request is not served a second time"
    app.write_text("v1\n")
    assert rnd(3300).returncode == 0 and len(_zfs_snaps(p)) == 4  # the regular 20 minute schedule

    # A settings file that cannot be used stops the sync instead of silently using the PC's list again.
    (web / "config" / "desktop.json").write_text("{not json")
    app.write_text("v2\n")
    r4 = rnd(5400)
    assert r4.returncode != 0
    assert (mirror / "projects" / "app.py").read_text() == "v1\n", "no sync with unusable settings"
    assert len(_zfs_snaps(p)) == 4
    assert read_json(web / "status" / "desktop.json")["settings_error"] == "PVE 上保存的目录设置无法读取"
    # The page cannot paper over it (that would restart the revision); once it is repaired on PVE, syncing resumes.
    res = ask({"kind": "selection", "source": "desktop", "base_revision": 1, "selection": only_projects})
    assert (res["ok"], res["code"]) == (False, "host_refused")
    assert (web / "config" / "desktop.json").read_text() == "{not json"
    (web / "config" / "desktop.json").write_bytes(saved)
    assert rnd(7200).returncode == 0
    assert (mirror / "projects" / "app.py").read_text() == "v2\n"
    status = read_json(web / "status" / "desktop.json")
    assert status["settings_error"] is None and status["report"]["status"] == "backed_up"
    assert not any(c[0] in ("destroy", "release") for c in fakezfs.load_state(str(p["zfs_state"]))["history"])


def test_a_selection_counts_as_applied_once_a_held_snapshot_was_taken_with_it(tmp_path: Path,
                                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    """Decision #16 (revised): applied_revision moves once a round ran with the selection and its snapshot was taken
    and held (report backed_up or partial).  A failed round, no snapshot or no hold keeps the last applied one."""
    rig = PageRig(tmp_path, monkeypatch, "code_vault_intake_b5")
    status_path = rig.web / "status" / "desktop.json"
    globs = {"exclude": read_json(rig.p["desktop_cfg"])["vault"]["exclude"], "keep_env": True, "respect_gitignore": True}

    def select(base: int, *paths: str) -> None:
        units = [{"path": path, "include": None, "exclude": []} for path in paths]
        res = rig.ask({"kind": "selection", "source": "desktop", "base_revision": base,
                       "selection": {"globals": globs, "units": units}})
        assert res["revision"] == base + 1, res

    def fails_once(cmd: str) -> None:
        st = fakezfs.load_state(str(rig.p["zfs_state"]))
        st["fail_rules"].append({"cmd": cmd, "once": True, "stderr": f"injected: {cmd} failed"})
        fakezfs.save_state(str(rig.p["zfs_state"]), st)

    def after_round(at: int) -> tuple[str, Any]:
        rig.rnd(at)
        status = read_json(status_path)
        return status["report"]["status"], status.get("applied_revision")

    for rel in ("projects/app.py", "desktop/note.txt", "backup/b.txt"):
        (rig.p["remote_data"] / rel).parent.mkdir(parents=True, exist_ok=True)
        (rig.p["remote_data"] / rel).write_text("v0\n")
    assert rig.rnd(0).returncode == 0
    select(0, "/data/projects")
    fails_once("snapshot")
    assert after_round(1320) == ("failed", None), "the round ran with the selection, but took no snapshot"
    assert read_json(status_path)["effective_config"]["dirs"] == ["/data/projects"] and len(_zfs_snaps(rig.p)) == 1
    assert after_round(2640) == ("backed_up", 1)

    # A file that cannot be read in the new selection: partial, with a snapshot taken and held -> in effect.
    select(1, "/data/projects", "/data/desktop")
    locked = rig.p["remote_data"] / "desktop" / "locked.txt"
    locked.write_text("x\n")
    locked.chmod(0)
    assert not os.access(locked, os.R_OK), "needs a user that cannot read a mode-000 file (not root)"
    assert after_round(3960) == ("partial", 2)

    # Snapshot taken but not held: not in effect; the last applied one stays.
    select(2, "/data/projects", "/data/desktop", "/data/backup")
    fails_once("hold")
    assert after_round(5280) == ("failed", 2)
    locked.chmod(0o644)
    assert after_round(6600) == ("backed_up", 3)


def test_an_unchecked_env_file_stays_out_of_the_mirror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Decision #18, with real rsync: an explicit uncheck wins over keep_env; keep_env still wins over the
    global excludes and .gitignore."""
    rig = PageRig(tmp_path, monkeypatch, "code_vault_intake_b6")
    data, mirror = rig.p["remote_data"], Path(rig.p["mountpoint"]) / "data"
    (data / "projects" / "app").mkdir(parents=True, exist_ok=True)
    (data / "projects" / "app" / "main.py").write_text("v0\n")
    (data / "projects" / "lib").mkdir(exist_ok=True)
    (data / "projects" / "lib" / ".gitignore").write_text(".env\n")
    assert rig.rnd(0).returncode == 0
    globs = {"exclude": [*read_json(rig.p["desktop_cfg"])["vault"]["exclude"], "*.local"], "keep_env": True,
             "respect_gitignore": True}
    unit = {"path": "/data/projects", "include": None, "exclude": ["app/.env", "app/.env.prod"]}
    res = rig.ask({"kind": "selection", "source": "desktop", "base_revision": 0, "selection": {"globals": globs, "units": [unit]}})
    assert res["revision"] == 1, res
    for rel in ("app/.env", "app/.env.prod", "lib/.env", "lib/.env.local", "app/.env.test"):
        (data / "projects" / rel).write_text("TOKEN=synthetic\n")
    assert rig.rnd(1320).returncode == 0
    assert read_json(rig.web / "status" / "desktop.json")["applied_revision"] == 1
    copied = {rel: (mirror / "projects" / rel).is_file()
              for rel in ("app/.env", "app/.env.prod", "lib/.env", "lib/.env.local", "app/.env.test")}
    assert copied == {"app/.env": False, "app/.env.prod": False,  # unchecked by the user
                      "lib/.env": True,                            # keep_env beats .gitignore
                      "lib/.env.local": True,                      # keep_env beats a global exclude
                      "app/.env.test": True}, copied               # keep_env, not unchecked


def test_an_include_unit_backs_up_exactly_the_checked_top_level_items(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Design §4.2 with real rsync: `+ /<name>` per included item, `- /*`, then the unit's excludes, keep_env,
    the global excludes and .gitignore.  Names are literal (a[1].md is not a1.md)."""
    rig = PageRig(tmp_path, monkeypatch, "code_vault_intake_include")
    data, mirror = rig.p["remote_data"], Path(rig.p["mountpoint"]) / "data"
    files = ("notes/todo.md", "notes/a[1].md", "notes/a1.md", "notes/other.txt", "notes/.env", "notes/plan/a.md",
             "notes/plan/old/x.md", "notes/plan/.env", "notes/plan/build.log", "notes/plan/node_modules/m.js",
             "notes/skip/b.md", "projects/app.py")
    for rel in files:
        (data / rel).parent.mkdir(parents=True, exist_ok=True)
        (data / rel).write_text("v0\n")
    (data / "notes" / "plan" / ".gitignore").write_text("*.log\n")
    assert rig.rnd(0).returncode == 0
    globs = {"exclude": read_json(rig.p["desktop_cfg"])["vault"]["exclude"], "keep_env": True, "respect_gitignore": True}
    units = [{"path": "/data/notes", "include": ["a[1].md", "plan/", "todo.md"], "exclude": ["plan/old/"]},
             {"path": "/data/projects", "include": None, "exclude": []}]
    res = rig.ask({"kind": "selection", "source": "desktop", "base_revision": 0, "selection": {"globals": globs, "units": units}})
    assert res["revision"] == 1, res
    assert rig.rnd(1320).returncode == 0
    assert read_json(rig.web / "status" / "desktop.json")["applied_revision"] == 1
    got = {rel for rel in files if (mirror / rel).is_file()}
    assert got == {"notes/todo.md", "notes/a[1].md", "notes/plan/a.md", "notes/plan/.env", "projects/app.py"}, sorted(got)

    # Design §4.7: in an include-mode unit "empty" means the checked items are gone, not that the folder is empty
    def notes_reasons(at: int) -> list[str]:
        assert rig.rnd(at).returncode in (0, 1)
        report = read_json(rig.web / "status" / "desktop.json")["report"]
        return [a["reason"] for a in report["anomalies"] if a["dir"] == "/data/notes"]
    for rel in ("notes/todo.md", "notes/a[1].md"):
        (data / rel).unlink()
    shutil.rmtree(data / "notes" / "plan")
    assert notes_reasons(2640) == [cvc.INCLUDE_EMPTY_REASON]
    shutil.rmtree(data / "notes")
    assert [r.split("（")[0] for r in notes_reasons(3960)] == ["单元所在的文件夹不存在或无法访问"]


def test_a_checked_item_that_changes_type_is_not_backed_up_in_its_new_form(tmp_path: Path,
                                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    """Decision #19 with real rsync: checking is strictly by type.  The file todo.md was checked; it is replaced by a
    folder todo.md with new files: the folder is not backed up (the page shows it unchecked).  The folder plan/ was
    checked; it is replaced by a file plan: that file is not backed up either.  What the round backs up is exactly what
    common.covered says.  Before: `+ /todo.md` matched the folder too and copied everything in it."""
    rig = PageRig(tmp_path, monkeypatch, "code_vault_intake_types")
    data, mirror = rig.p["remote_data"], Path(rig.p["mountpoint"]) / "data"
    for rel in ("notes/todo.md", "notes/plan/a.md", "notes/other.txt", "projects/app.py"):
        (data / rel).parent.mkdir(parents=True, exist_ok=True)
        (data / rel).write_text("v0\n")
    assert rig.rnd(0).returncode == 0
    units = [{"path": "/data/notes", "include": ["plan/", "todo.md"], "exclude": []},
             {"path": "/data/projects", "include": None, "exclude": []}]
    globs = {"exclude": [], "keep_env": True, "respect_gitignore": True}
    res = rig.ask({"kind": "selection", "source": "desktop", "base_revision": 0, "selection": {"globals": globs, "units": units}})
    assert res["revision"] == 1, res
    assert rig.rnd(1320).returncode == 0
    assert (mirror / "notes" / "todo.md").is_file() and (mirror / "notes" / "plan" / "a.md").is_file()

    (data / "notes" / "todo.md").unlink()
    (data / "notes" / "todo.md").mkdir()
    (data / "notes" / "todo.md" / "new.txt").write_text("not checked\n")
    shutil.rmtree(data / "notes" / "plan")
    (data / "notes" / "plan").write_text("a file now\n")
    assert rig.rnd(2640).returncode in (0, 1)
    assert not (mirror / "notes" / "todo.md" / "new.txt").exists(), "file -> folder: the folder is not backed up"
    assert not (mirror / "notes" / "plan").is_file(), "folder -> file: the file is not backed up"
    for path, is_dir in (("/data/notes/todo.md", True), ("/data/notes/todo.md/new.txt", False), ("/data/notes/plan", False)):
        assert not cvc.covered(path, units, is_dir=is_dir), path


def test_unchecking_a_file_keeps_the_rules_of_its_same_named_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reviewer S3 with real rsync.  An include-mode unit has both the file x and the folder x/ checked, x/ignored
    unchecked.  Unchecking the file x (the page's operation, common.toggle_selection) only takes the file out: the
    folder x/ is still backed up, so x/ignored stays out.  Before: the exclude went with the file and ignored was
    copied.  And a whole-folder unit whose path is now a file: the round does not back the file up, which is what
    common.covered says (before: covered as a file)."""
    rig = PageRig(tmp_path, monkeypatch, "code_vault_intake_dual")
    data, mirror = rig.p["remote_data"], Path(rig.p["mountpoint"]) / "data"
    for rel in ("notes/x/keep.txt", "notes/x/ignored", "notes/other.txt", "projects/app/main.py"):
        (data / rel).parent.mkdir(parents=True, exist_ok=True)
        (data / rel).write_text("v0\n")
    assert rig.rnd(0).returncode == 0
    both = {"globals": {"exclude": [], "keep_env": True, "respect_gitignore": True},
            "units": [{"path": "/data/notes", "include": ["x", "x/"], "exclude": ["x/ignored"]},
                      {"path": "/data/projects/app", "include": None, "exclude": []}]}
    assert rig.ask({"kind": "selection", "source": "desktop", "base_revision": 0, "selection": both})["revision"] == 1
    no_file, err = cvc.toggle_selection(both, "/data/notes/x", is_dir=False, on=False, root="/data")
    assert err is None and no_file["units"][0] == {"path": "/data/notes", "include": ["x/"], "exclude": ["x/ignored"]}
    res = rig.ask({"kind": "selection", "source": "desktop", "base_revision": 1, "selection": no_file})
    assert (res["revision"], res["widened"], res["widens"]) == (2, [], False), res
    assert rig.rnd(1320).returncode == 0
    assert read_json(rig.web / "status" / "desktop.json")["applied_revision"] == 2
    assert (mirror / "notes" / "x" / "keep.txt").is_file() and not (mirror / "notes" / "x" / "ignored").exists()

    shutil.rmtree(data / "projects" / "app")
    (data / "projects" / "app").write_text("a file now\n")
    assert rig.rnd(2640).returncode in (0, 1)
    assert not (mirror / "projects" / "app").is_file(), "a unit is a folder: the file at its path is not backed up"
    assert not cvc.covered("/data/projects/app", no_file["units"], is_dir=False)
    assert cvc.sync_state("/data/projects/app", no_file["units"], is_dir=False) == "stopped"


class _GateView:
    """What vault_web's history list reads from the gate, served from the rig's own files."""

    def __init__(self, rig: PageRig) -> None:
        self.rig = rig

    def get(self, url: str, **_query: Any) -> dict[str, Any]:
        if url == "/v1/sources":
            cfg = self.rig.web / "config" / "desktop.json"
            return {"sources": [{"name": "desktop", "status": read_json(self.rig.web / "status" / "desktop.json"),
                                 "info": {"root": "/data"}, "config": read_json(cfg) if cfg.exists() else None}]}
        assert url == "/v1/ls"
        return {"entries": [{"name": n, "type": "dir", "size": None, "mtime": 0} for n in ("docs", "projects")],
                "truncated": False}


def _fail_next(rig: PageRig, cmd: str) -> None:
    state = fakezfs.load_state(str(rig.p["zfs_state"]))
    state["fail_rules"].append({"cmd": cmd, "target": rig.p["dataset"], "once": True, "rc": 1, "stderr": "test busy"})
    fakezfs.save_state(str(rig.p["zfs_state"]), state)


def test_what_a_round_ran_with_is_shown_only_with_its_held_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review S5, decision #16: the history list, the directories and the sizes the page shows change only together with
    a held snapshot.  A first page selection whose snapshot fails, then one whose hold fails, leave history as the
    computer's own config had it; the round that is held switches it; a later revision whose snapshot fails leaves the
    applied one.  Before: the attempt's effective_config and sizes were published before the snapshot, so history
    showed projects as stopped with no snapshot taken."""
    sys.path.insert(0, str(SYSTEM_DIR.parent))
    from vault_web import service

    rig = PageRig(tmp_path, monkeypatch, "code_vault_intake_held_only")
    data = rig.p["remote_data"]
    for rel in ("projects/app.py", "docs/a.md"):
        (data / rel).parent.mkdir(parents=True, exist_ok=True)
        (data / rel).write_text("v0\n")
    page = service.Service(_GateView(rig), None)

    def seen() -> tuple[dict[str, str], Any, list[str], Any]:
        st = read_json(rig.web / "status" / "desktop.json")
        snap = _zfs_snaps(rig.p)[-1]["name"]
        entries = page.ls({"source": "desktop", "snap": snap, "path": "/data"})["entries"]
        return ({e["name"]: e["sync_state"] for e in entries}, st.get("applied_revision"),
                sorted(st.get("selected_sizes") or {}), (st.get("effective_config") or {}).get("dirs"))

    assert rig.rnd(0).returncode == 0
    own = ({"docs": "stopped", "projects": "active"}, None, ["/data/projects"], ["/data/projects"])
    assert seen() == own
    globs = {"exclude": [], "keep_env": True, "respect_gitignore": True}
    docs = {"globals": globs, "units": [{"path": "/data/docs", "include": None, "exclude": []}]}
    assert rig.ask({"kind": "selection", "source": "desktop", "base_revision": 0, "selection": docs})["revision"] == 1
    shots = len(_zfs_snaps(rig.p))
    _fail_next(rig, "snapshot")
    assert rig.rnd(1320).returncode != 0
    assert len(_zfs_snaps(rig.p)) == shots and seen() == own, "no snapshot: nothing the page shows changes"
    _fail_next(rig, "hold")
    assert rig.rnd(2640).returncode != 0
    assert len(_zfs_snaps(rig.p)) == shots + 1 and seen() == own, "a snapshot without its hold: still nothing"
    assert rig.rnd(3960).returncode == 0
    applied = ({"docs": "active", "projects": "stopped"}, 1, ["/data/docs"], ["/data/docs"])
    assert seen() == applied
    both = {"globals": globs, "units": [*docs["units"], {"path": "/data/projects", "include": None, "exclude": []}]}
    assert rig.ask({"kind": "selection", "source": "desktop", "base_revision": 1, "selection": both})["revision"] == 2
    _fail_next(rig, "snapshot")
    assert rig.rnd(5280).returncode != 0
    assert seen() == applied, "a later revision that failed leaves the applied one, its sizes included"
    assert read_json(rig.web / "status" / "desktop.json")["report"]["effective_config"]["dirs"] == \
        ["/data/docs", "/data/projects"], "the report keeps what the round tried"
