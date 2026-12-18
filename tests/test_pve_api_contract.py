"""浏览器 ↔ vault_web 契约（v2 设计 §7.1）：样例数据全部通过 vault_web.contract 的校验，
覆盖设计要求的状态，而且页面上能点到的每一处都有样例；故意改坏的样例必须被拒绝（证明校验真的在检查）。"""

from __future__ import annotations

import copy
import json
import posixpath
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from conftest import PROJECT_ROOT
from vault_web import contract

FIXTURES = contract.load_fixtures()
MAKER = PROJECT_ROOT / "tests" / "fixtures" / "make_pve_api_fixtures.py"

REQUIRED_STATES = {
    "normal", "offline", "loading", "unreadable", "unreadable_entry", "huge", "paging", "too_many", "blocked_any",
    "builtin", "gitignore", "dir_rule", "stopped", "nested_unit", "root_level_file", "last_unit", "conflict",
    "include_mode", "override", "sensitive", "link", "outside_root", "timeout", "busy", "dry_run", "saved",
    "preview_text", "preview_image", "too_large", "binary", "quota_warn", "quota_stopped", "waiting", "failed", "login",
    # 第二批（主管第 3 项）
    "no_computers", "empty_dir", "nothing_selected", "last_seen", "backup_requested", "gone", "link_out",
    "restore_deletes", "adds_whole", "absorbs_excludes", "merge_gitignore", "remove_unit",
    "history", "no_snapshots", "incomplete", "versions", "download", "restore_command", "backup_now", "accepted_pending",
    "too_many_requests", "join", "fingerprint", "already_registered", "expired", "done",
    # 正式保存没等到结果（202 带编号）和凭编号问到的四种结果
    "save_result", "save_result_pending", "save_result_saved", "save_result_refused", "save_result_unknown",
    # 第一期：每个文件夹的更改记录
    "folder_history", "history_truncated", "history_unknown", "history_empty",
    # 子任务 7 A 包：密码修改、移除电脑、认证失败区分、主机指纹替换、名字不一致拦截
    "password_change", "remove_computer", "remove_result", "auth_failed", "host_key_changed", "name_mismatch",
    # 超过 24 小时无成功轮次提醒
    "stale_alert",
}
# 页面上看得到、但样例里故意不给内容的文件夹（点开时假服务回「没有样例数据」）；其余文件夹和文件都能点开
NOT_OPENED = {
    ("desktop", "notes/build"),
    ("desktop", "projects/node_modules"), ("desktop", "projects/dist"),
    ("studio", "music"), ("studio", "work/api"), ("studio", "work/site"),
    ("newpc", "projects"), ("newpc", "games"), ("spare", "code"), ("spare", "photos"),
    ("desktop", "/data/docs"), ("desktop", "/data/notes"), ("desktop", "/data/oldstuff"),
    ("desktop", "/data/projects/app"), ("desktop", "/data/projects/old"),
    ("laptop", "/home/alice/code"), ("laptop", "/home/alice/documents"), ("laptop", "/home/alice/music"),
    ("studio", "/data/music"), ("studio", "/data/work"),
}
PAGING = {"live_ls__huge_page1", "live_ls__huge_page2", "live_ls__too_many"}  # 只有第一张图片给了预览


def test_fixture_directory_is_not_empty() -> None:
    assert len(FIXTURES) >= 30


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_every_fixture_satisfies_the_contract(name: str) -> None:
    fx = FIXTURES[name]
    assert fx["name"] == name
    assert contract.validate_fixture(fx) == []


def test_fixtures_cover_every_required_state() -> None:
    seen = {s for fx in FIXTURES.values() for s in fx["states"]}
    blocked = any(e.get("check") == "blocked" for fx in FIXTURES.values()
                  for e in (fx["response"]["body"].get("entries") or []))
    seen |= {"blocked_any"} if blocked else set()
    assert REQUIRED_STATES - seen == set()


def test_every_error_code_has_a_status_and_live_codes_come_from_common() -> None:
    from vault_web.common import cvc

    assert set(cvc.LIVE_ERRORS) <= set(contract.ERROR_STATUS)
    for code in contract.ERROR_STATUS:
        status, body = contract.error_body(code)
        assert status == contract.ERROR_STATUS[code] and body["error"]["code"] == code and body["ok"] is False


def _requests(method: str, path: str) -> list[dict]:
    return [fx["request"] for fx in FIXTURES.values() if (fx["request"]["method"], fx["request"]["path"]) == (method, path)]


def test_fixtures_are_exactly_what_the_maker_writes(tmp_path: Path) -> None:
    subprocess.run([sys.executable, "-I", str(MAKER), str(tmp_path)], check=True, capture_output=True)
    made = {p.name: p.read_text(encoding="utf-8") for p in tmp_path.glob("*.json")}
    kept = {p.name: p.read_text(encoding="utf-8") for p in contract.FIXTURE_DIR.glob("*.json")}
    assert made == kept, "edit tests/fixtures/make_pve_api_fixtures.py and run it, do not edit the JSON by hand"


def test_the_maker_only_writes_its_own_files_and_never_deletes(tmp_path: Path) -> None:
    """复审 R5：生成器以前先删掉目录里所有 *.json（指错目录就会删掉别的数据）。现在有不认识的 JSON 就停下，什么都不写。"""
    (tmp_path / "notes.json").write_text('{"mine": true}\n', encoding="utf-8")
    (tmp_path / "readme.txt").write_text("not json\n", encoding="utf-8")
    run = subprocess.run([sys.executable, "-I", str(MAKER), str(tmp_path)], capture_output=True, text=True, check=False)
    assert run.returncode != 0 and "notes.json" in run.stderr, run
    assert sorted(p.name for p in tmp_path.iterdir()) == ["notes.json", "readme.txt"], "nothing is written or deleted"
    assert (tmp_path / "notes.json").read_text(encoding="utf-8") == '{"mine": true}\n'
    (tmp_path / "notes.json").unlink()
    for _ in range(2):  # 自己生成的文件可以重复覆盖
        subprocess.run([sys.executable, "-I", str(MAKER), str(tmp_path)], check=True, capture_output=True)
        assert (tmp_path / "readme.txt").exists() and len(list(tmp_path.glob("*.json"))) == len(FIXTURES)


def test_every_endpoint_has_a_normal_answer_and_every_request_is_unique() -> None:
    for method, path in contract.ENDPOINTS:
        assert any(fx["response"]["status"] == 200 for fx in FIXTURES.values()
                   if (fx["request"]["method"], fx["request"]["path"]) == (method, path)), (method, path)
    keys = [json.dumps(fx["request"], sort_keys=True, ensure_ascii=False) for fx in FIXTURES.values()
            if fx["response"]["status"] == 200
            and fx["request"]["path"] not in ("/api/session", "/api/join", "/api/overview",
                                              "/api/selection/result", "/api/remove/result")]
    assert len(keys) == len(set(keys)), "two normal answers to the same request: the fake service could not choose"


def test_every_computer_and_everything_listed_can_be_clicked() -> None:
    """主管第 3 项：样例里的状态都能从页面上点到。"""
    overview = FIXTURES["overview__mixed"]["response"]["body"]["computers"]
    live = {(q["query"]["source"], q["query"]["path"]) for q in _requests("GET", "/api/live/ls")}
    history = {(q["query"]["source"], q["query"]["path"]) for q in _requests("GET", "/api/ls")}
    for c in overview:
        for method, path in (("GET", "/api/selection"), ("GET", "/api/snapshots")):
            assert {"source": c["name"]} in [r["query"] for r in _requests(method, path)], (c["name"], path)
        assert (c["name"], "") in live, c["name"]
    previews = {(r["query"]["source"], r["query"]["path"]) for r in _requests("GET", "/api/live/preview")}
    history_previews = {(r["query"]["source"], r["query"]["path"]) for r in _requests("GET", "/api/preview")}
    versions = {(r["query"]["source"], r["query"]["path"]) for r in _requests("GET", "/api/versions")}
    for name, fx in FIXTURES.items():
        req, body = fx["request"], fx["response"]["body"]
        if fx["response"]["status"] != 200 or req["path"] not in ("/api/live/ls", "/api/ls"):
            continue
        source, base = req["query"]["source"], req["query"]["path"]
        opened, shown = (live, previews) if req["path"] == "/api/live/ls" else (history, history_previews)
        for e in body["entries"]:
            path = posixpath.join(base, e["name"]) if base else e["name"]
            if e["type"] == "dir":
                assert (source, path) in opened or (source, path) in NOT_OPENED, (name, path)
            elif name not in PAGING:
                assert (source, path) in shown, (name, path)
                if req["path"] == "/api/ls":
                    assert (source, path) in versions, (name, path, "every file in history has a version list")
    for source, path in NOT_OPENED:
        assert (source, path) not in live | history, f"{source}:{path} has a listing, drop it from NOT_OPENED"
    assert ("desktop", "docs/photos/IMG_00000.jpg") in previews


def _roots() -> dict[str, str]:
    return {c["name"]: c["roots"][0] for c in FIXTURES["overview__mixed"]["response"]["body"]["computers"]}


def _selection_errors(fx: dict) -> list[str]:
    """B10：勾选是否合法只由 common.canonical_selection 判断（契约只管结构）。成功的样例必须原样通过
    （已是规范形）；故意出错的样例得到的错误码必须就是 common 给的那个；revision 0 表示还没有保存过。"""
    cvc, roots = contract.cvc, _roots()
    req, status, body = fx["request"], fx["response"]["status"], fx["response"]["body"]
    if req["method"] == "GET":
        sel = body["selection"]
        if body["revision"] == 0:
            return [] if sel["units"] == [] and body["updated_at"] is None else ["revision 0 means nothing saved yet"]
        got, want = cvc.canonical_selection(sel, root=roots[req["query"]["source"]]), (sel, None, None)
        return [] if got == want else [f"stored selection is not canonical: {got[1:] if got[0] is None else got[0]}"]
    sel = req["body"]["selection"]
    got = cvc.canonical_selection(sel, root=roots[req["body"]["source"]])
    code = body["error"]["code"] if status != 200 else None
    if code in cvc.SELECTION_ERROR_CODES:
        return [] if got[0] is None and got[1] == code else [f"common says {got[1]}, the fixture says {code}"]
    if got != (sel, None, None):
        return [f"the request is not a canonical selection: {got[1:] if got[0] is None else got[0]}"]
    return [] if status != 200 or body["selection"] == got[0] else ["the answer's selection is not common's canonical form"]


def test_every_selection_in_the_fixtures_is_judged_by_common_alone() -> None:
    names = [n for n, fx in FIXTURES.items() if fx["request"]["path"] == "/api/selection"]
    assert len(names) >= 20
    for name in names:
        assert _selection_errors(FIXTURES[name]) == [], name


def test_history_entries_say_sensitive_by_the_rule_in_common() -> None:
    cvc, seen = contract.cvc, set()
    for fx in FIXTURES.values():
        if fx["request"]["path"] == "/api/ls" and fx["response"]["status"] == 200:
            for e in fx["response"]["body"]["entries"]:
                assert e["sensitive"] == cvc.history_entry_sensitive(e["name"], e["type"]), e
                seen.add(e["sensitive"])
    assert seen == {True, False}


def test_the_page_can_reach_every_refusal_of_a_save_with_a_body_it_really_sends() -> None:
    """前端需求 1：试算和正式保存的 conflict、宿主机无响应，请求体和页面真的会发出的一样（勾上 restore）。"""
    dry = FIXTURES["selection_post__dry_run_restore"]["request"]["body"]
    got = {(fx["request"]["body"].get("dry_run", False), fx["response"]["body"]["error"]["code"])
           for fx in FIXTURES.values() if fx["request"]["path"] == "/api/selection" and fx["response"]["status"] != 200
           and fx["request"]["body"]["selection"] == dry["selection"] and fx["request"]["body"]["base_revision"] == dry["base_revision"]}
    assert got == {(True, "conflict"), (True, "host_unavailable"), (False, "conflict"), (False, "host_unavailable")}


def test_a_rejoin_of_the_same_name_can_be_followed_to_the_end() -> None:
    code = FIXTURES["join_start__rejoin"]["response"]["body"]["code"]
    states = {fx["response"]["body"]["state"] for fx in FIXTURES.values()
              if fx["request"]["path"] == "/api/join" and fx["request"]["method"] == "GET" and fx["request"]["query"] == {"code": code}}
    assert {"new", "hello", "queued", "ready", "done"} <= states
    assert FIXTURES["join_confirm__rejoin_queued"]["request"]["body"] == {"code": code}


def test_two_computers_have_a_file_at_the_same_path_with_different_previews() -> None:
    by_path: dict[str, dict[str, str]] = {}
    for fx in FIXTURES.values():
        if fx["request"]["path"] == "/api/live/preview" and fx["response"]["body"].get("kind") == "text":
            q = fx["request"]["query"]
            by_path.setdefault(q["path"], {})[q["source"]] = fx["response"]["body"]["text"]
    same = {p: t for p, t in by_path.items() if len(t) > 1 and len(set(t.values())) > 1}
    assert "README.md" in same, "N4：切换电脑后，同一路径的预览必须能区分来源"


def test_the_contract_takes_its_limits_from_common_and_judges_no_names() -> None:
    cvc = contract.cvc
    assert (contract.MAX_UNITS, contract.MAX_UNIT_RULES) == (cvc.VAULT_MAX_DIRS, cvc.MAX_UNIT_RULES)
    # A request with names common refuses still has the right structure: the contract lets it through,
    # common decides (and the server answers with common's code).
    body = copy.deepcopy(FIXTURES["selection_post__saved"]["request"]["body"])
    for bad in ("./x", "a//b", "x\ny", "../x", "/abs"):
        body["selection"]["units"][0]["exclude"] = [bad]
        assert contract.validate_request("POST", "/api/selection", body) == [], bad
        assert cvc.canonical_selection(body["selection"], root="/data")[1] == "invalid", bad


def test_sensitive_files_follow_the_one_rule_in_common_live_and_history() -> None:
    """决定 #17：名单只在 common 里；实时和历史一样不给内容，也不能经浏览器下载。"""
    cvc = contract.cvc
    for name, fx in FIXTURES.items():
        req, status, body = fx["request"], fx["response"]["status"], fx["response"]["body"]
        if status == 200 and req["path"] == "/api/live/ls":
            for e in body["entries"]:
                assert e["sensitive"] is (e["type"] == "file" and cvc.is_sensitive_name(e["name"])), (name, e["name"])
        elif req["path"] in ("/api/live/preview", "/api/preview") and status == 200:
            assert (body["kind"] == "sensitive") is cvc.is_sensitive_name(req["query"]["path"]), name
            assert body["kind"] != "sensitive" or not {"text", "data_b64", "mime"} & set(body), name
        elif req["path"] == "/api/file":
            sensitive = cvc.is_sensitive_name(req["query"]["path"])
            assert (status, body.get("error", {}).get("code")) == (403, "sensitive") if sensitive else status == 200, name
        elif req["path"] == "/api/history" and status == 200:
            base = body["path"].rstrip("/")
            for r in body["rounds"]:
                for c in r["changes"]:
                    want = cvc.is_sensitive_name(f"{base}/{c['path']}") or (
                        "old_path" in c and cvc.is_sensitive_name(f"{base}/{c['old_path']}")
                    )
                    assert c["sensitive"] is want, (name, c)
    assert {"history_preview__sensitive", "file__error_sensitive", "preview__sensitive"} <= set(FIXTURES)


def test_save_flows_are_pairs_and_notices_follow_the_request() -> None:
    """每个试算都有一模一样的正式保存（只差 dry_run），两者给出同样的提示；不同的请求给出不同的提示。"""
    posts = [fx for fx in FIXTURES.values() if fx["request"]["path"] == "/api/selection"
             and fx["request"]["method"] == "POST" and fx["response"]["status"] == 200]
    dry = {json.dumps({k: v for k, v in fx["request"]["body"].items() if k != "dry_run"}, sort_keys=True): fx
           for fx in posts if fx["request"]["body"].get("dry_run")}
    real = {json.dumps(fx["request"]["body"], sort_keys=True): fx for fx in posts if not fx["request"]["body"].get("dry_run")}
    assert dry.keys() == real.keys() and len(dry) >= 6
    for key, fx in dry.items():
        for field in ("notices", "widened", "widens", "narrowed"):
            assert fx["response"]["body"][field] == real[key]["response"]["body"][field], (fx["name"], field)
    assert sum(len(fx["response"]["body"]["widened"]) > 1 for fx in dry.values()) >= 1, "reviewer S2: several places at once"
    codes = {n["code"] for fx in dry.values() for n in fx["response"]["body"]["notices"]}
    assert codes == set(contract.NOTICES)
    bases = {fx["request"]["query"]["source"]: fx["response"]["body"]["revision"]
             for fx in FIXTURES.values() if fx["name"].startswith("selection_get__")}
    for fx in posts:
        assert fx["request"]["body"]["base_revision"] == bases[fx["request"]["body"]["source"]], fx["name"]


def test_an_included_folder_has_no_size_as_the_backend_measures_none() -> None:
    """Decision #23 (review S7): an include-mode unit's included file gets its size from the mirror, an included
    folder none in phase 1 (the mirror also keeps what was unchecked inside it); the page shows "—".  The listings
    follow the saved selection of their computer, as the backend does."""
    roots = _roots()
    saved = {fx["request"]["query"]["source"]: fx["response"]["body"]["selection"]
             for fx in FIXTURES.values() if fx["name"].startswith("selection_get__")}
    included = {(src, f"{u['path']}/{n.rstrip('/')}"): n.endswith("/")
                for src, sel in saved.items() for u in sel["units"] for n in u["include"] or []}
    folders = files = 0
    for fx in FIXTURES.values():
        if fx["request"]["path"] != "/api/live/ls" or fx["response"]["status"] != 200:
            continue
        src = fx["request"]["query"]["source"]
        for e in fx["response"]["body"]["entries"]:
            is_folder = included.get((src, posixpath.join(roots[src], fx["request"]["query"]["path"], e["name"])))
            if is_folder is True:
                folders += 1
                assert "stats" not in e, (fx["name"], e["name"])
            elif is_folder is False and "stats" in e:
                files += 1
    assert folders >= 2 and files >= 1


def _mutated(name: str, fn) -> dict:
    fx = copy.deepcopy(FIXTURES[name])
    fn(fx)
    return fx


def _root_entries(fx: dict) -> list:
    return fx["response"]["body"]["entries"]


BROKEN = {
    "unknown key in an entry": ("live_ls__root", lambda fx: _root_entries(fx)[0].update(extra=1)),
    "missing key in an entry": ("live_ls__root", lambda fx: _root_entries(fx)[0].pop("sync_state")),
    "bad check value": ("live_ls__root", lambda fx: _root_entries(fx)[0].update(check="maybe")),
    "blocked without reason": ("live_ls__unit_excludes", lambda fx: _root_entries(fx)[3].pop("block_reason")),
    "block reason disagrees with excluded.by": ("live_ls__unit_excludes",
                                                lambda fx: _root_entries(fx)[3].update(block_reason="gitignore")),
    "own exclude shown as checked": ("live_ls__unit_excludes", lambda fx: _root_entries(fx)[1].update(check="all")),
    "link without target": ("live_ls__root", lambda fx: _root_entries(fx)[5].pop("link_target")),
    "directory with a size": ("live_ls__root", lambda fx: _root_entries(fx)[0].update(size=10)),
    "stats on an unchecked item": ("live_ls__root",
                                   lambda fx: _root_entries(fx)[3].update(stats={"bytes": 1, "files": 1, "at": "2026-12-13T11:20:00Z"})),
    "more than one page": ("live_ls__huge_page1", lambda fx: _root_entries(fx).append(dict(_root_entries(fx)[0], name="x"))),
    "too_many with a wrong total": ("live_ls__too_many", lambda fx: fx["response"]["body"].update(total=19_999)),
    "text preview carrying an image": ("preview__text", lambda fx: fx["response"]["body"].update(data_b64="AA==")),
    "sensitive preview carrying text": ("preview__sensitive", lambda fx: fx["response"]["body"].update(text="SECRET=1")),
    "notice without the affected units": ("selection_post__dry_run_absorbs",
                                          lambda fx: fx["response"]["body"]["notices"][0].update(affected=[])),
    "notice outside the selection sent": ("selection_post__dry_run",
                                          lambda fx: fx["response"]["body"]["notices"][0].update(path="/data/elsewhere")),
    "notice as a bare code (old format)": ("selection_post__dry_run",
                                           lambda fx: fx["response"]["body"].update(notices=["restore_deletes"])),
    "offline computer shown online": ("overview__mixed", lambda fx: fx["response"]["body"]["computers"][1].update(online=True)),
    "empty computer with items": ("overview__mixed",
                                  lambda fx: fx["response"]["body"]["computers"][4]["selection"].update(items=2)),
    "overview without the server time": ("overview__mixed", lambda fx: fx["response"]["body"].pop("now")),
    # 保留规则只有宿主机程序里的那一条：总览照抄，不能缺、不能改写，也不再有每台电脑的保留天数
    "overview without the retention rule": ("overview__mixed", lambda fx: fx["response"]["body"].pop("retention")),
    "overview with a retention rule of its own": ("overview__mixed",
                                                  lambda fx: fx["response"]["body"].update(retention="保留 30 天")),
    "retention days per computer": ("overview__mixed", lambda fx: fx["response"]["body"]["computers"][0].update(
        keep={"every_minutes": 20, "keep_all_days": 7, "keep_daily_days": 30})),
    "history text preview without truncated": ("history_preview__text", lambda fx: fx["response"]["body"].pop("truncated")),
    "history directory with a size": ("ls__desktop_root", lambda fx: _root_entries(fx)[0].update(size=5)),
    "history time as ISO (A uses Unix seconds)": ("ls__desktop_root",
                                                  lambda fx: _root_entries(fx)[0].update(mtime="2026-12-13T11:20:00Z")),
    "bad snapshot name": ("ls__desktop_root", lambda fx: fx["request"]["query"].update(snap="latest")),
    "success body saying ok false": ("backup_now__ok", lambda fx: fx["response"]["body"].update(ok=False)),
    "202 answered as a success": ("backup_now__pending", lambda fx: fx["response"].update(status=200)),
    "pending save without its id": ("selection_post__saved_plain_pending", lambda fx: fx["response"]["body"].pop("request_id")),
    "pending save with a bad id": ("selection_post__saved_plain_pending", lambda fx: fx["response"]["body"].update(request_id="9")),
    "dry run left pending": ("selection_post__saved_plain_pending", lambda fx: fx["request"]["body"].update(dry_run=True)),
    "id on a pending answer that is not a save": ("backup_now__pending",
                                                  lambda fx: fx["response"]["body"].update(request_id="1765650000-0123456789abcdef")),
    "id on a refusal": ("selection_post__saved_restore_error_conflict",
                        lambda fx: fx["response"]["body"].update(request_id="1765650000-0123456789abcdef")),
    "save result asked without an id": ("selection_result__pending", lambda fx: fx["request"]["query"].update(id="latest")),
    "saved result without the answer": ("selection_result__saved", lambda fx: fx["response"]["body"].update(saved=None)),
    "saved result without a revision": ("selection_result__saved", lambda fx: fx["response"]["body"]["saved"].update(revision=None)),
    "pending result with an answer": ("selection_result__saved", lambda fx: fx["response"]["body"].update(state="pending")),
    "refused result without the reason": ("selection_result__refused", lambda fx: fx["response"]["body"].update(refused=None)),
    "refused result that is only pending": ("selection_result__refused", lambda fx: fx["response"]["body"]["refused"].update(
        code="accepted_pending")),
    "unknown join state": ("join_status__new", lambda fx: fx["response"]["body"].update(state="waiting")),
    "join steps with a number": ("join_status__done", lambda fx: fx["response"]["body"]["steps"].update(account=1)),
    "bad join code": ("join_confirm__queued", lambda fx: fx["request"]["body"].update(code="short")),
    "dry run that saved": ("selection_post__dry_run", lambda fx: fx["response"]["body"].update(revision=9)),
    "widens without a widened place": ("selection_post__dry_run_plain", lambda fx: fx["response"]["body"].update(widens=True)),
    "widened place but widens false": ("selection_post__dry_run_two_widen", lambda fx: fx["response"]["body"].update(widens=False)),
    "widened places out of order": ("selection_post__dry_run_two_widen", lambda fx: fx["response"]["body"]["widened"].reverse()),
    "widened place inside another": ("selection_post__dry_run_two_widen",
                                     lambda fx: fx["response"]["body"]["widened"].append("/data/restore/x")),
    "widened place outside the selection sent": ("selection_post__dry_run_unit_moves_down",
                                                 lambda fx: fx["response"]["body"].update(widened=["/data/projects"])),
    "save answer without widened (old format)": ("selection_post__saved", lambda fx: fx["response"]["body"].pop("widened")),
    "save answer without narrowed": ("selection_post__saved", lambda fx: fx["response"]["body"].pop("narrowed")),
    "narrowed places out of order": ("selection_post__dry_run_two_widen",
                                     lambda fx: fx["response"]["body"].update(narrowed=["/data/notes/x", "/data/notes/a"])),
    "narrowed place inside another": ("selection_post__dry_run_unit_moves_down",
                                      lambda fx: fx["response"]["body"]["narrowed"].append("/data/projects/old")),
    "save skipping a revision": ("selection_post__saved", lambda fx: fx["response"]["body"].update(revision=11)),
    "error code with the wrong HTTP status": ("live_ls__error_offline", lambda fx: fx["response"].update(status=500)),
    "error in the old string format": ("live_ls__error_offline",
                                       lambda fx: fx["response"].update(body={"ok": False, "error": "电脑离线"})),
    "unknown error code": ("selection_post__error_nested_unit",
                           lambda fx: fx["response"]["body"]["error"].update(code="nested")),
    "more than one root in phase 1": ("overview__mixed",
                                      lambda fx: fx["response"]["body"]["computers"][0].update(roots=["/data", "/home/x"])),
    "no root on a computer that is not failed": ("overview__mixed",
                                                 lambda fx: fx["response"]["body"]["computers"][0].update(roots=[])),
    "bad time format": ("overview__mixed",
                        lambda fx: fx["response"]["body"]["computers"][0].update(last_backup="2026-12-13 11:20")),
    "bad source in the query": ("live_ls__root", lambda fx: fx["request"]["query"].update(source="Desk Top")),
    "history unknown round with numeric total": ("history__unknown", lambda fx: fx["response"]["body"]["rounds"][0].update(total=0)),
    "history unknown round without reason": ("history__unknown", lambda fx: fx["response"]["body"]["rounds"][0].pop("reason")),
    "history ok round with zero total": ("history__normal", lambda fx: fx["response"]["body"]["rounds"][0].update(total=0, changes=[])),
    "history rename missing old_path": ("history__normal", lambda fx: fx["response"]["body"]["rounds"][0]["changes"][3].pop("old_path")),
    "history add with old_path": ("history__normal", lambda fx: fx["response"]["body"]["rounds"][0]["changes"][2].update(old_path="x")),
    "history truncated flag disagrees with total": ("history__truncated", lambda fx: fx["response"]["body"]["rounds"][0].update(truncated=False)),
    "history has_more without next_before": ("history__normal", lambda fx: fx["response"]["body"].update(next_before=None)),
    "history rounds exceeds scanned": ("history__normal", lambda fx: fx["response"]["body"].update(scanned=1)),
    "history bad limit query": ("history__normal", lambda fx: fx["request"]["query"].update(limit="0")),
    "overview offline without error_code": ("overview__mixed", lambda fx: fx["response"]["body"]["computers"][1].update(error_code=None)),
    "overview ok with sync error_code": ("overview__mixed", lambda fx: fx["response"]["body"]["computers"][0].update(error_code="rsync_auth")),
    "overview port out of range": ("overview__mixed", lambda fx: fx["response"]["body"]["computers"][0].update(port=70000)),
    "remove pending without request_id": ("remove__pending", lambda fx: fx["response"]["body"].pop("request_id")),
    "remove result done without result": ("remove_result__done", lambda fx: fx["response"]["body"].update(result=None)),
    "remove result pending with result": ("remove_result__done", lambda fx: fx["response"]["body"].update(state="pending")),
    "remove result refused without reason": ("remove_result__refused", lambda fx: fx["response"]["body"].update(refused=None)),
    "join host_key_changed on new computer": ("join_status__hello", lambda fx: fx["response"]["body"].update(host_key_changed=True)),
    "join old_fingerprints without host_key_changed": ("join_status__already_registered", lambda fx: fx["response"]["body"].update(
        old_fingerprints=["SHA256:abc (ssh-ed25519)"])),
    "join existing with fingerprints": ("join_status__name_mismatch", lambda fx: fx["response"]["body"].update(
        fingerprints=["SHA256:abc (ssh-ed25519)"])),
    "join existing on hello state": ("join_status__name_mismatch", lambda fx: fx["response"]["body"].update(state="hello")),
    "stale alert on recent backup": ("overview__mixed", lambda fx: fx["response"]["body"]["computers"][0].update(
        stale_alert={"last_success": "2026-12-13T11:20:00Z", "last_error": None})),
    "missing stale alert after 24h": ("overview__stale_alert", lambda fx: fx["response"]["body"]["computers"][1].update(
        stale_alert=None)),
    "stale alert last_success disagrees with last_backup": ("overview__stale_alert", lambda fx: fx["response"]["body"]["computers"][1]["stale_alert"].update(
        last_success="2026-12-11T00:00:00Z")),
    "stale alert on empty computer": ("overview__mixed", lambda fx: fx["response"]["body"]["computers"][4].update(
        stale_alert={"last_success": None, "last_error": None})),
    "stale alert with empty string error": ("overview__stale_alert", lambda fx: fx["response"]["body"]["computers"][1]["stale_alert"].update(
        last_error="")),
}


# 勾选的业务规则由 common 判断（B10）：这些改坏的样例结构仍然合法，但 common 不认
BROKEN_SELECTIONS = {
    "escaped name in the canonical form (B3a)": ("selection_get__normal", lambda fx: fx["response"]["body"]["selection"]["units"][2]
                                                 .update(exclude=["/a\\[1\\].log"])),
    "two-level include stored (phase 1)": ("selection_get__normal",
                                           lambda fx: fx["response"]["body"]["selection"]["units"][1].update(include=["plan/x.md"])),
    "units not sorted": ("selection_get__normal", lambda fx: fx["response"]["body"]["selection"]["units"].reverse()),
    "excludes not sorted in a request": ("selection_post__error_conflict",
                                         lambda fx: fx["request"]["body"]["selection"]["units"][2]["exclude"].reverse()),
    "duplicate include": ("selection_get__normal",
                          lambda fx: fx["response"]["body"]["selection"]["units"][1]["include"].append("todo.md")),
    "anchored global exclude": ("selection_get__normal",
                                lambda fx: fx["response"]["body"]["selection"]["globals"].update(exclude=["/build/"])),
    "overlapping units": ("selection_get__normal", lambda fx: fx["response"]["body"]["selection"]["units"].append(
        {"path": "/data/projects/app", "include": None, "exclude": []})),
}


@pytest.mark.parametrize("label", sorted(BROKEN_SELECTIONS))
def test_broken_selections_are_rejected_by_common(label: str) -> None:
    name, fn = BROKEN_SELECTIONS[label]
    assert _selection_errors(_mutated(name, fn)) != [], label


@pytest.mark.parametrize("label", sorted(BROKEN))
def test_broken_fixtures_are_rejected(label: str) -> None:
    name, fn = BROKEN[label]
    assert contract.validate_fixture(_mutated(name, fn)) != [], label


def test_phase_1_has_one_root_or_none_only_when_failed_because_it_is_not_known() -> None:
    """复审非阻断项：roots 为空以前能通过校验。主管裁决：不知道根目录时不编 "/"，roots 为空，只和 failed 一起
    （离线优先：离线的电脑是 offline，也可以为空）。"""
    def roots(value: list[str], **kw: Any) -> list[str]:
        return contract.validate_fixture(_mutated("overview__mixed", lambda fx: fx["response"]["body"]["computers"][0]
                                                  .update(roots=value, **kw)))
    assert roots(["/data"]) == []
    assert roots([]) == ["response: computers[0]: roots may be empty only when the state is failed or offline "
                         "(the root is not known)"]
    assert roots([], state="failed", reason="x") == [] and roots([], state="offline", online=False, error_code="offline") == []
    for state in sorted(set(contract.COMPUTER_STATES) - {"failed", "offline"}):
        assert [e for e in roots([], state=state) if "roots may be empty" in e], state
    assert roots(["/data", "/home/x"]) and roots(["data"])
    unknown = [c for c in FIXTURES["overview__root_unknown"]["response"]["body"]["computers"] if not c["roots"]]
    assert [(c["state"], c["reason"]) for c in unknown] == [("failed", contract.cvc.NO_ROOT_TEXT)]
    refused = FIXTURES["live_ls__root_unknown"]["response"]
    assert FIXTURES["live_ls__root_unknown"]["request"]["query"]["source"] == unknown[0]["name"]
    assert refused == {"status": 422, "delay_ms": 0, "body": {"ok": False, "error": {
        "code": "host_refused", "message": contract.cvc.NO_ROOT_TEXT}}}


def test_fixtures_are_plain_json_with_stable_formatting() -> None:
    for name, fx in FIXTURES.items():
        path = contract.FIXTURE_DIR / f"{name}.json"
        assert path.read_text(encoding="utf-8") == json.dumps(fx, ensure_ascii=False, indent=1) + "\n", name
