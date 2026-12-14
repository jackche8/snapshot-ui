"""Live browsing in the sync container (design §2): `code-vault-sync browse` with real rsync and the real
/usr/bin/rrsync -ro behind a fake ssh (tests/test_vault_sync.py), so what is checked is what rsync and
rrsync actually do: listing, the -vv reasons, links, unreadable folders, previews.

The computer's tree (remote_data is its /data):
  README.md                 a file at the root (phase 1: cannot be checked on its own)
  latest -> projects/app    a link inside the root
  restore/                  not selected
  secret/                   unreadable (mode 000)
  notes/                    include-mode unit: todo.md, plan/, build/ (hidden by .gitignore), node_modules/
  projects/                 whole unit, excludes old/, a[1].log and app/.env (an unchecked .env)
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from conftest import base_env, load_script_module
from test_vault_sync import CODE_VAULT_SYNC_BIN, SYNC_TEST_SHIM_BIN, setup_sync_env

SELECTION = {
    "globals": {"exclude": ["node_modules/", "*.tmp"], "keep_env": True, "respect_gitignore": True},
    "units": [
        {"path": "/data/notes", "include": ["build/", "node_modules/", "plan/", "todo.md"], "exclude": []},
        {"path": "/data/projects", "include": None, "exclude": ["a[1].log", "app/.env", "old/"]},
    ],
}
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


class PC:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.env_ctx = setup_sync_env(tmp / "w", vault_dirs=["/data/projects"])
        self.data: Path = self.env_ctx["remote_data"]
        self.keys = tmp / "browse-keys"
        (self.keys / "desktop").mkdir(parents=True)
        (self.keys / "desktop" / "id_pull").write_text("BROWSE COPY OF THE PULL KEY\n")
        (self.keys / "desktop" / "known_hosts").write_text("")
        self.shm = tmp / "shm"
        self.shm.mkdir()
        self.outside = tmp / "outside"
        (self.outside / "sub").mkdir(parents=True)
        self.overrides: dict[str, Any] = {}

    def put(self, rel: str, data: bytes | str = b"x") -> Path:
        path = self.data / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode() if isinstance(data, str) else data)
        return path

    def env(self) -> dict[str, str]:
        return base_env({
            "CODE_VAULT_SYNC_CONFIG": str(self.env_ctx["sync_cfg"]), "SSH_BIN": str(self.env_ctx["ssh_wrapper"]),
            "TEST_HOSTS_MAP_JSON": json.dumps(self.env_ctx["hosts_map"]),
            # the computer accepts the browse copy of the pull key on the same rrsync line
            "TEST_HOST_OVERRIDES_JSON": json.dumps({"desktop": {"expected_pull_key": str(self.keys / "desktop" / "id_pull"),
                                                                **self.overrides}}),
            "TEST_BROWSE_KEY_DIR": str(self.keys), "TEST_BROWSE_TMP_DIR": str(self.shm)})

    def run(self, verb: str, rel: str, *, selection: Any = SELECTION, cursor: str | None = None,
            argv: list[str] | None = None) -> tuple[int, dict[str, Any]]:
        env = self.env()
        args = argv if argv is not None else ["--source", "desktop", "--verb", verb, "--root-index", "0", "--rel", rel,
                                              *(["--cursor", cursor] if cursor is not None else [])]
        proc = subprocess.run([SYNC_TEST_SHIM_BIN, "browse", *args], input=json.dumps({"selection": selection}).encode(),
                              capture_output=True, env=env, timeout=60, check=False)
        assert proc.returncode in (0, 3), proc.stderr.decode()
        assert proc.stdout.count(b"\n") == 1, proc.stdout
        return proc.returncode, json.loads(proc.stdout)

    def ls(self, rel: str, **kw: Any) -> dict[str, dict[str, Any]]:
        rc, out = self.run("ls", rel, **kw)
        assert rc == 0 and out["ok"] is True, out
        return {e["name"]: e for e in out["entries"]}


@pytest.fixture()
def pc(tmp_path: Path) -> PC:
    w = PC(tmp_path)
    w.put("README.md", "# root file\n")
    os.symlink("projects/app", w.data / "latest")
    (w.data / "restore").mkdir()
    w.put("notes/todo.md", "todo\n")
    w.put("notes/plan/a.md", "plan\n")
    w.put("notes/build/out.bin", "b")
    w.put("notes/node_modules/x/index.js", "js")
    w.put("notes/other.txt", "other")
    w.put("notes/sub.log", "log")
    w.put("notes/.gitignore", "build/\n*.log\n")
    w.put("projects/.gitignore", "dist/\n*.log\n")
    w.put("projects/app/main.py", "print('hello')\n")
    w.put("projects/app/debug.log", "deep log")
    w.put("projects/app/.env", "TOKEN=1\n")
    w.put("projects/old/v1.zip", "zip")
    w.put("projects/a[1].log", "log")
    w.put("projects/.env", "SECRET=1\n")
    w.put("projects/scratch.tmp", "t")
    w.put("projects/node_modules/x/index.js", "js")
    w.put("projects/dist/app.js", "js")
    os.symlink(str(w.outside), w.data / "projects" / "link_out")
    os.symlink("app", w.data / "projects" / "lnk")
    (w.data / "secret").mkdir()
    (w.data / "secret").chmod(0)
    yield w
    (w.data / "secret").chmod(0o755)


def _view(e: dict[str, Any]) -> tuple[Any, ...]:
    return e["check"], e.get("block_reason"), e["excluded"]


def test_the_root_listing(pc: PC) -> None:
    got = pc.ls("")
    assert sorted(got) == ["README.md", "latest", "notes", "projects", "restore", "secret"], "sorted by name"
    assert _view(got["projects"]) == ("partial", None, None) and _view(got["notes"]) == ("partial", None, None)
    assert _view(got["restore"]) == ("none", None, None)
    assert _view(got["README.md"]) == ("blocked", "root_level_file", None)
    assert got["latest"]["type"] == "link" and got["latest"]["link_target"] == "projects/app"
    assert got["secret"]["unreadable"] is True and not any(e["unreadable"] for n, e in got.items() if n != "secret")
    assert got["projects"]["size"] is None and got["README.md"]["size"] == len("# root file\n")
    assert got["README.md"]["mtime"].endswith("Z")


def test_a_unit_with_rules_shows_why_each_item_is_left_out(pc: PC) -> None:
    got = pc.ls("projects")
    assert _view(got["old"]) == ("none", None, {"by": "dir_rule", "rule": "old/"})
    assert _view(got["a[1].log"]) == ("none", None, {"by": "dir_rule", "rule": "a[1].log"}), "the user's own rule wins"
    assert _view(got["node_modules"]) == ("blocked", "builtin", {"by": "builtin", "rule": "node_modules/"})
    assert _view(got["scratch.tmp"]) == ("blocked", "builtin", {"by": "builtin", "rule": "*.tmp"})
    assert _view(got["dist"]) == ("blocked", "gitignore", {"by": "gitignore"})
    assert _view(got[".env"]) == ("all", None, None) and got[".env"]["sensitive"] is True, "keep_env lets .env through"
    assert _view(got["app"]) == ("partial", None, None), "app/.env is unchecked below it"
    assert _view(got[".gitignore"]) == ("all", None, None)
    assert got["link_out"]["type"] == "link" and _view(got["link_out"]) == ("all", None, None), "backed up as a link"


def test_an_unchecked_env_and_the_parents_gitignore_one_level_down(pc: PC) -> None:
    """Decision #18: the unit's own uncheck of .env wins over keep_env.  The unit root's .gitignore
    reaches the subfolder, as in the backup."""
    got = pc.ls("projects/app")
    assert _view(got[".env"]) == ("none", None, {"by": "dir_rule", "rule": "app/.env"})
    assert _view(got["debug.log"]) == ("blocked", "gitignore", {"by": "gitignore"})
    assert _view(got["main.py"]) == ("all", None, None)


def test_inside_a_folder_the_user_unchecked(pc: PC) -> None:
    got = pc.ls("projects/old")
    assert _view(got["v1.zip"]) == ("none", None, {"by": "dir_rule", "rule": "old/"})
    # An exclude written without the slash (a file or a folder of that name) prints as `/old`, the same
    # text as the rule that keeps the call on its way there: the reason must still come through.
    lenient = json.loads(json.dumps(SELECTION))
    lenient["units"][1]["exclude"] = ["a[1].log", "app/.env", "old"]
    got = pc.ls("projects/old", selection=lenient)
    assert _view(got["v1.zip"]) == ("none", None, {"by": "dir_rule", "rule": "old"})


def test_include_mode_shows_the_real_rules_not_the_catch_all(pc: PC) -> None:
    """B3b: the classifying call leaves out `+ /name` and `- /*`, so .gitignore and the built-in excludes
    show as themselves (D2, D3); an included item is checked whatever the rules say, with the rule
    it overrides shown (E1, D4); an item not included and hit by no rule can be checked."""
    got = pc.ls("notes")
    assert _view(got["build"]) == ("all", None, {"by": "gitignore"})
    assert _view(got["node_modules"]) == ("all", None, {"by": "builtin", "rule": "node_modules/"})
    assert _view(got["sub.log"]) == ("blocked", "gitignore", {"by": "gitignore"})
    assert _view(got["other.txt"]) == ("none", None, None)
    assert _view(got["todo.md"]) == ("all", None, None) and _view(got["plan"]) == ("all", None, None)
    assert _view(pc.ls("notes/plan")["a.md"]) == ("all", None, None)


def test_links_and_paths_that_leave_the_root(pc: PC) -> None:
    assert pc.run("ls", "latest") == (3, {"ok": False, "error": "is_link"}), "a link inside the root"
    assert pc.run("ls", "projects/link_out") == (3, {"ok": False, "error": "is_link"})
    assert pc.run("ls", "projects/link_out/sub") == (3, {"ok": False, "error": "outside_root"}), "rrsync: unsafe arg"
    assert pc.run("ls", "projects/lnk") == (3, {"ok": False, "error": "is_link"})
    pc.put("projects/app/deeper/f.txt")
    assert pc.run("ls", "projects/lnk/deeper") == (3, {"ok": False, "error": "is_link"}), "a link on the way, in a unit"
    rc, out = pc.run("preview", "latest")
    assert rc == 0 and out["kind"] == "link" and "text" not in out


def test_missing_unreadable_and_not_a_folder(pc: PC) -> None:
    assert pc.run("ls", "nope") == (3, {"ok": False, "error": "not_found"})
    assert pc.run("ls", "projects/nope/deeper") == (3, {"ok": False, "error": "not_found"})
    assert pc.run("ls", "secret") == (3, {"ok": False, "error": "unreadable"})
    assert pc.run("ls", "README.md")[1]["error"] == "invalid"
    assert pc.run("preview", "projects/nope.txt") == (3, {"ok": False, "error": "not_found"})


def test_names_are_read_back_exactly(pc: PC) -> None:
    names = ["with space.txt", "ünï.txt", "tab\tname", "ctl\x01x", "back\\slash", "a\\#012b", "star*.txt", "q?.md"]
    for name in names:
        pc.put(f"restore/{name}")
    assert sorted(pc.ls("restore")) == sorted(names)


def test_wildcards_in_a_path_never_reach_a_sibling(pc: PC) -> None:
    """The computer's rrsync expands wildcards in the path it is given: `a[1]` would list `a1`."""
    pc.put("restore/a1/in_a1")
    pc.put("restore/a[1]/in_bracket")
    pc.put("restore/st*r/in_star")
    pc.put("restore/stXr/in_x")
    assert list(pc.ls("restore/a[1]")) == ["in_bracket"]
    assert list(pc.ls("restore/st*r")) == ["in_star"]
    rc, out = pc.run("preview", "restore/a[1]/in_bracket")
    assert rc == 0 and out["text"] == "x"


def test_the_backup_names_its_unit_path_literally_too(pc: PC) -> None:
    """The backup's remote path goes through the same function as browsing, checked with the real rrsync: `a[1]/`
    is `a[1]`, never its sibling `a1`.  Unit paths with wildcards are refused since f3d0b72 (validate_vault_dir),
    so this is defence in depth."""
    pc.put("restore/a1/in_a1")
    pc.put("restore/a[1]/in_bracket")
    sync = load_script_module(Path(CODE_VAULT_SYNC_BIN), "code_vault_sync_literal_spec")
    cfg, err = sync.load_sync_config(str(pc.env_ctx["sync_cfg"]))
    assert err is None and cfg is not None, err
    src = cfg["sources"]["desktop"]
    spec = sync.rrsync_remote_spec(src["pull_target"], "/data/restore/a[1]", "/data")
    ssh_e = sync.build_pull_ssh_e(str(pc.env_ctx["ssh_wrapper"]), str(pc.keys / "desktop" / "id_pull"), src["port"], 8,
                                  str(pc.keys / "desktop" / "known_hosts"))
    out = subprocess.run(["rsync", "--list-only", "-r", "--no-protect-args", "-e", ssh_e, spec], env=pc.env(),
                         capture_output=True, timeout=60, check=False)
    assert out.returncode == 0, out.stderr.decode()
    names = {line.split()[-1] for line in out.stdout.decode().splitlines() if line[:1] in "-d"}
    assert names == {".", "in_bracket"}, names
    assert spec.endswith(":/restore/a[[]1]/")


def test_a_backslash_in_a_path_is_refused_never_read_elsewhere(pc: PC) -> None:
    """The computer's rrsync removes backslashes from what it is given and the rsync client escapes them only in some
    versions and places: `c\\[1]` came back as the contents of the sibling `c[1]`, and a client that does not escape
    turns `b\\s` into the sibling `bs`.  No escaping is safe across versions, so a path with a backslash is refused
    with its own code; its parent lists it as it is."""
    for rel in ("restore/b\\s/in_bs", "restore/bs/in_plain", "restore/c\\[1]/in_c_bs_br", "restore/c[1]/in_c_br",
                "restore/x\\y.txt", "restore/xy.txt"):
        pc.put(rel)
    assert {"b\\s", "c\\[1]", "x\\y.txt"} <= set(pc.ls("restore"))
    for verb, rel in (("ls", "restore/c\\[1]"), ("ls", "restore/b\\s"), ("preview", "restore/x\\y.txt"),
                      ("ls", "restore/b\\s/deeper")):
        assert pc.run(verb, rel) == (3, {"ok": False, "error": "unsupported_name"}), (verb, rel)


def test_pages_of_two_hundred_sorted_by_name(pc: PC) -> None:
    for i in range(450):
        pc.put(f"restore/many/f{i:04d}.txt")
    seen, cursor, pages = [], None, 0
    while True:
        rc, out = pc.run("ls", "restore/many", cursor=cursor)
        assert rc == 0 and out["total"] == 450 and out["too_many"] is False
        seen += [e["name"] for e in out["entries"]]
        pages += 1
        if out["next_cursor"] is None:
            break
        cursor = out["next_cursor"]
    assert pages == 3 and seen == [f"f{i:04d}.txt" for i in range(450)]


def test_more_than_twenty_thousand_is_too_many(pc: PC) -> None:
    many = pc.data / "restore" / "huge"
    many.mkdir()
    for i in range(20_003):
        (many / f"n{i:05d}").touch()
    rc, out = pc.run("ls", "restore/huge", cursor="19800")
    assert rc == 0 and out["too_many"] is True and out["total"] == 20_000
    assert [e["name"] for e in out["entries"]][0] == "n19800" and out["next_cursor"] is None


def test_previews_decide_before_they_fetch(pc: PC) -> None:
    pc.put("restore/t.md", "# title\n")
    pc.put("restore/b.dat", b"\x00\x01binary")
    pc.put("restore/p.png", PNG)
    pc.put("restore/big.txt", "x" * (256 * 1024 + 1))
    pc.put("restore/edge.txt", "y" * (256 * 1024))
    key = pc.put("restore/id_ed25519", "PRIVATE")
    key.chmod(0)   # a fetch would fail: kind sensitive proves the content was never read
    previews = {name: pc.run("preview", f"restore/{name}")[1] for name in
                ("t.md", "b.dat", "p.png", "big.txt", "edge.txt", "id_ed25519")}
    key.chmod(0o600)
    assert previews["t.md"] == {"ok": True, "kind": "text", "text": "# title\n", "size": 8,
                                "mtime": previews["t.md"]["mtime"]}
    assert previews["b.dat"]["kind"] == "binary" and "text" not in previews["b.dat"]
    assert previews["p.png"]["kind"] == "image" and previews["p.png"]["mime"] == "image/png"
    assert base64.b64decode(previews["p.png"]["data_b64"]) == PNG
    assert previews["big.txt"]["kind"] == "too_large" and previews["big.txt"]["size"] == 256 * 1024 + 1
    assert previews["edge.txt"]["kind"] == "text" and len(previews["edge.txt"]["text"]) == 256 * 1024
    assert previews["id_ed25519"] == {"ok": True, "kind": "sensitive", "size": 7, "mtime": previews["id_ed25519"]["mtime"]}
    assert list(pc.shm.iterdir()) == [], "the fetched copies are gone"
    assert pc.run("preview", "restore")[1]["error"] == "invalid", "a folder has no preview"


def test_offline_and_a_refused_key(pc: PC) -> None:
    pc.overrides = {"pull_unreachable": "Connection timed out"}
    assert pc.run("ls", "projects") == (3, {"ok": False, "error": "offline"})
    pc.overrides = {"pull_auth_fail": "root@192.0.2.10: Permission denied (publickey)."}
    rc, out = pc.run("ls", "projects")
    assert rc == 3 and out["error"] == "offline" and "密钥" in out["message"]


@pytest.mark.parametrize("argv", [
    ["--source", "desktop", "--verb", "ls", "--root-index", "0", "--rel", "../etc"],
    ["--source", "desktop", "--verb", "ls", "--root-index", "0", "--rel", "/projects"],
    ["--source", "desktop", "--verb", "ls", "--root-index", "0", "--rel", "projects/"],
    ["--source", "desktop", "--verb", "ls", "--root-index", "0", "--rel", "a//b"],
    ["--source", "desktop", "--verb", "ls", "--root-index", "1", "--rel", ""],
    ["--source", "desktop", "--verb", "rm", "--root-index", "0", "--rel", ""],
    ["--source", "desktop", "--verb", "preview", "--root-index", "0", "--rel", ""],
    ["--source", "laptop", "--verb", "ls", "--root-index", "0", "--rel", ""],
    ["--source", "desktop", "--verb", "ls", "--root-index", "0", "--rel", "", "--cursor", "-1"],
], ids=["dotdot", "absolute", "trailing_slash", "empty_part", "second_root", "unknown_verb", "preview_root",
        "unknown_source", "bad_cursor"])
def test_requests_outside_the_contract_are_refused(pc: PC, argv: list[str]) -> None:
    assert pc.run("ls", "", argv=argv) == (3, {"ok": False, "error": "invalid", **({"message": "unknown source"}
                                                                                   if "laptop" in argv else {})})


def test_a_missing_selection_is_refused(pc: PC) -> None:
    assert pc.run("ls", "", selection=None)[1]["error"] == "invalid"
    assert pc.run("ls", "", selection={"globals": {}, "units": []})[1]["error"] == "invalid"
