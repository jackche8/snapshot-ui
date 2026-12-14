"""生成 tests/fixtures/selection_vectors.json：勾选模型的测试向量，结果全部由 system/code_vault_common.py 算出。

页面的草稿逻辑（web/pve/app.js）在浏览器里做同样的操作，前端用这份 JSON 和自己的结果逐条比对；
后端的 tests/test_vault_selection.py 检查重新生成的结果和提交的 JSON 一字不差，并对关键用例写明预期。

JSON 结构（schema 1）：
  root       这台示例电脑的根目录（所有用例共用）
  toggle     [{name, note, selection, path, is_dir, on, result, error, notices, widened, widens, narrowed}]
             在规范形 selection 上勾选（on=true）或取消勾选 path；成功时 result 是新的规范形、error 为 null，
             失败时 result 为 null、error 是错误码；notices 是 selection_notices(selection, result)（失败时为 []）；
             widened 是 selection_widened(selection, result)：result 可能备份 selection 没有备份的内容的位置
             （排好序、互不包含；失败时为 []），widens 是它不为空；narrowed 是 selection_narrowed(selection, result)：
             result 不再备份 selection 备份的内容的位置（只给用户看，按结构精确判断；失败时为 []）
  covered    [{name, selection, probes: [{path, is_dir, covered, sync_state}]}]
             这份勾选是否备份 path（只看勾选结构）；历史里的 sync_state（active 或 stopped）
  canonical  [{name, input, result, error}]  canonical_selection 的结果：顺序规范化，其余不合规的给错误码
  widens     [{name, note, saved, selection, widened, widens, narrowed}]  selection_widened(saved, selection)：selection 可能备份
             saved 没有备份的内容的位置（决策 #20、#21）：新的单元路径整个算（父级 .gitignore 和锚定在原单元根上的规则
             不再生效），include 新加的顶层项也算（它越过 .gitignore 和全局排除），其余按两份规范形的集合比较；
             widens 是它不为空；narrowed 是 selection_narrowed(saved, selection)。页面逐条列出 widened 和 narrowed，
             离线时拦下 widens=true 的保存
用法：python3 -I tests/fixtures/make_selection_vectors.py tests/fixtures/selection_vectors.json
"""

import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # never leave system/__pycache__ behind
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "system"))
import code_vault_common as cvc  # noqa: E402

ROOT = "/data"
GLOBALS = {"exclude": ["*.tmp", "node_modules/"], "keep_env": True, "respect_gitignore": True}


def unit(path, exclude=(), include=None):
    return {"path": path, "include": include, "exclude": list(exclude)}


def sel(*units):
    clean, code, msg = cvc.canonical_selection({"globals": GLOBALS, "units": list(units)}, root=ROOT)
    assert clean is not None and clean["units"] == list(units), (code, msg, units)  # cases are written canonical
    return clean


DESKTOP = sel(unit("/data/docs"), unit("/data/notes", ["plan/old/"], ["plan/", "todo.md"]),
              unit("/data/projects", ["a[1].log", "app/cache/", "old/"]))
STUDIO = sel(unit("/data/music"), unit("/data/work/api"), unit("/data/work/site", ["tmp/"]))
DEEP = sel(unit("/data/work/api"), unit("/data/work/x/y"))
INCLUDE_CHILD = sel(unit("/data/work/api", include=["src/"]))
ONE = sel(unit("/data/docs"))
DUAL = sel(unit("/data/docs"), unit("/data/notes", ["x/ignored"], ["x", "x/"]))
UNIT_APP = sel(unit("/data/docs"), unit("/data/projects/app", ["cache/"]))

TOGGLE = [
    # name, note, selection, path, is_dir, on
    ("check_folder_absorbs_units", "勾选 Y：下面原有的单元全部吸收（site 的排除一并清空，提示 absorbs_excludes）",
     STUDIO, "/data/work", True, True),
    ("check_folder_new_unit", "勾选一个不在任何单元里的文件夹：新单元", ONE, "/data/photos", True, True),
    ("check_file_new_include_unit", "勾选一个不在任何单元里的文件：父目录成为 include 模式的单元", ONE, "/data/misc/a.txt", False, True),
    ("check_file_merges_direct_children", "父目录下的单元都是直接子项：合并成 include 模式（提示 merge_gitignore），排除改以父目录为基准",
     STUDIO, "/data/work/README.md", False, True),
    ("check_file_nested_unit", "父目录下有不是直接子项的单元：nested_unit", DEEP, "/data/work/README.md", False, True),
    ("check_file_include_child_nested", "父目录下的直接子单元本身是 include 模式：nested_unit", INCLUDE_CHILD, "/data/work/README.md", False, True),
    ("check_root_level_file", "根目录下的文件：root_level_file", ONE, "/data/README.md", False, True),
    ("check_the_root", "根目录本身不能成为单元", ONE, "/data", True, True),
    ("check_outside_the_root", "根目录外", ONE, "/etc/hosts", False, True),
    ("check_folder_with_wildcard_name", "文件夹名带通配符的不能成为单元（单元路径不许有 * ? [）", ONE, "/data/a[1]", True, True),
    ("recheck_excluded_folder", "重新勾选已取消的 old/：删掉这一条排除，整个恢复（提示 restore_deletes）",
     DESKTOP, "/data/projects/old", True, True),
    ("recheck_inside_excluded_folder", "勾选 old/ 里面的一项：同样删掉 old/ 这一条，整个 old 恢复", DESKTOP, "/data/projects/old/keep.txt", False, True),
    ("recheck_excluded_file_with_wildcard", "重新勾选 a[1].log（原名，不转义）", DESKTOP, "/data/projects/a[1].log", False, True),
    ("check_partly_checked_folder_in_unit", "勾选单元里部分勾选的文件夹：清掉里面的排除", DESKTOP, "/data/projects/app", True, True),
    ("check_partly_checked_unit", "勾选部分勾选的单元本身：整个文件夹，排除全部清空", DESKTOP, "/data/projects", True, True),
    ("check_include_mode_unit", "勾选 include 模式的单元本身：变回整个文件夹", DESKTOP, "/data/notes", True, True),
    ("include_add_inside_folder", "include 模式里勾选未包含的文件夹里的一项：加入整个 archive/（提示 adds_whole）",
     DESKTOP, "/data/notes/archive/2018.md", False, True),
    ("include_add_folder", "include 模式里勾选未包含的文件夹本身：同样加入整个 archive/", DESKTOP, "/data/notes/archive", True, True),
    ("include_add_file", "include 模式里勾选未包含的顶层文件：加入这个文件，没有提示", DESKTOP, "/data/notes/b.md", False, True),
    ("include_recheck_inside", "include 项里重新勾选已取消的 plan/old/ 里面的一项", DESKTOP, "/data/notes/plan/old/x.md", False, True),
    ("check_already_checked", "勾选已经勾选的文件：不变", DESKTOP, "/data/projects/app/main.py", False, True),
    ("uncheck_folder_in_unit", "在单元里取消一个文件夹：加入排除（目录以 / 结尾）", DESKTOP, "/data/projects/build", True, False),
    ("uncheck_file_in_unit", "在单元里取消一个文件：加入排除（不带 /）", DESKTOP, "/data/projects/x.log", False, False),
    ("uncheck_wildcard_file_in_unit", "取消名字带通配符的文件：排除里存原名", DESKTOP, "/data/projects/b[2]*.log", False, False),
    ("uncheck_folder_with_excludes_inside", "取消一个里面已有排除的文件夹：里面的排除并入这一条", DESKTOP, "/data/projects/app", True, False),
    ("uncheck_include_item", "取消 include 模式的顶层项 plan/：移出 include，plan/ 下的排除一并删掉", DESKTOP, "/data/notes/plan", True, False),
    ("uncheck_last_include_item", "取消 include 里的最后一项：删除这个单元", sel(unit("/data/docs"), unit("/data/notes", include=["todo.md"])),
     "/data/notes/todo.md", False, False),
    ("uncheck_inside_include_item", "取消 include 项里面的一项：加入排除", DESKTOP, "/data/notes/plan/a.md", False, False),
    ("uncheck_whole_unit", "取消整个单元：连同它的排除一起删除", DESKTOP, "/data/projects", True, False),
    ("uncheck_folder_above_units", "取消部分勾选的上层文件夹：下面的单元全部删除", STUDIO, "/data/work", True, False),
    ("uncheck_last_unit", "取消最后一项：last_unit", ONE, "/data/docs", True, False),
    ("uncheck_already_unchecked", "取消已经不备份的项：不变", DESKTOP, "/data/projects/old/x.txt", False, False),
    ("uncheck_not_included", "取消 include 模式里本来就没包含的项：不变", DESKTOP, "/data/notes/other.txt", False, False),
    ("r1_include_to_whole_then_uncheck", "审查员 R1：include 模式的 notes 先变整个文件夹、再取消 todo.md；"
     "相对最初的勾选仍是扩大（other.txt 这类原来没选的内容会备份）。selection 是第一步之后的样子，widens 另见 widens 组",
     sel(unit("/data/docs"), unit("/data/notes"), unit("/data/projects", ["a[1].log", "app/cache/", "old/"])),
     "/data/notes/todo.md", False, False),
    # 决策 #19：勾选按类型严格区分（todo.md 是文件、todo.md/ 是文件夹）
    ("include_check_folder_named_like_file", "include 里选的是文件 todo.md，原位置现在是同名文件夹：勾选它另加 todo.md/",
     DESKTOP, "/data/notes/todo.md", True, True),
    ("uncheck_folder_named_like_included_file", "include 里只选了文件 todo.md，同名文件夹本来就不备份：取消它不变",
     DESKTOP, "/data/notes/todo.md", True, False),
    ("include_uncheck_folder_keeps_same_named_file", "include 里同时有文件 x 和文件夹 x/：取消文件夹只移出 x/",
     sel(unit("/data/docs"), unit("/data/notes", include=["x", "x/"])), "/data/notes/x", True, False),
    # 审查员 S3：同名文件和文件夹都选了，只取消文件：文件夹 x/ 还在备份，它下面的排除要留着
    ("include_uncheck_file_keeps_same_named_folder_excludes", "include 里同时有文件 x 和文件夹 x/（x/ignored 已取消）：取消文件 x "
     "只移出 x，x/ignored 的排除留着", DUAL, "/data/notes/x", False, False),
    ("include_uncheck_folder_drops_its_excludes", "同上，取消的是文件夹 x/：移出 x/，它下面的排除一并删掉", DUAL, "/data/notes/x", True, False),
    ("uncheck_file_in_unit_over_folder_excludes", "整个文件夹的单元里排除过 x/ignored，现在 x 是文件、取消它：加 x（同名文件夹也排除），"
     "x/ignored 随之没用、删掉", sel(unit("/data/docs"), unit("/data/notes", ["x/ignored"])), "/data/notes/x", False, False),
    # 审查员 S3：整个文件夹的单元，原位置现在是同名文件（单元按文件夹备份，文件不在备份里）
    ("uncheck_file_where_unit_folder_was", "单元 projects/app 的位置现在是文件：这个文件本来就不备份，取消它不变",
     UNIT_APP, "/data/projects/app", False, False),
    ("check_file_where_unit_folder_was", "同上，勾选这个文件：等于在 projects 里勾选文件，projects 变成 include 模式，app/ 和 app 都选上",
     UNIT_APP, "/data/projects/app", False, True),
    # 决定 #24：单元路径不能有反斜杠（勾选这样的文件夹或它里面的文件会让它成为单元：invalid）；单元里面的名字照常
    ("check_folder_with_backslash", "勾选名字里有反斜杠的文件夹：它会成为单元，invalid（可以勾选上一层）", ONE,
     "/data/b\\s", True, True),
    ("check_file_in_folder_with_backslash", "勾选这种文件夹里的文件：它的文件夹会成为 include 单元，同样 invalid", ONE,
     "/data/b\\s/f.txt", False, True),
    ("uncheck_backslash_name_in_unit", "单元里面名字带反斜杠的文件夹照常可以取消（排除规则按原样写）", ONE,
     "/data/docs/b\\s", True, False),
]

COVERED = [
    ("desktop", DESKTOP, [
        ("/data", True), ("/data/docs", True), ("/data/docs/a/b.txt", False), ("/data/oldstuff", True),
        ("/data/projects/app", True), ("/data/projects/app/cache", True), ("/data/projects/app/cache/x", False),
        ("/data/projects/old", True), ("/data/projects/old/x.txt", False),
        ("/data/projects/old", False),  # `old/` matches only a folder: a file named old is backed up
        ("/data/projects/a[1].log", False), ("/data/projects/a1.log", False),
        ("/data/notes", True), ("/data/notes/todo.md", False), ("/data/notes/plan", True), ("/data/notes/plan/a.md", False),
        ("/data/notes/plan/old", True), ("/data/notes/plan/old/x.md", False), ("/data/notes/other.txt", False),
        ("/data/notes/archive", True),
        # 决策 #19：include 按类型严格区分；exclude 照 rsync：文件名的排除也排除同名文件夹（只会少备份）
        ("/data/notes/todo.md", True), ("/data/notes/todo.md/new.txt", False), ("/data/notes/plan", False),
        ("/data/projects/a[1].log", True), ("/data/projects/a[1].log/x", False),
        # 审查员 S3：单元按文件夹备份，原位置变成同名文件时不在备份里
        ("/data/docs", False),
    ]),
    ("studio", STUDIO, [("/data/work", True), ("/data/work/README.md", False), ("/data/work/site/tmp", True),
                        ("/data/work/site/src", True), ("/data/music/a.mp3", False)]),
]

R1_SAVED = DESKTOP
WIDENS = [
    ("r1_include_to_whole_minus_todo", "notes 从 include 三项变成整个文件夹再取消 todo.md：扩大", R1_SAVED,
     sel(unit("/data/docs"), unit("/data/notes", ["todo.md"]), unit("/data/projects", ["a[1].log", "app/cache/", "old/"]))),
    ("uncheck_include_item_only", "只取消 include 里的 todo.md：不扩大", R1_SAVED,
     sel(unit("/data/docs"), unit("/data/notes", ["plan/old/"], ["plan/"]), unit("/data/projects", ["a[1].log", "app/cache/", "old/"]))),
    ("same", "完全相同：不扩大", R1_SAVED, R1_SAVED),
    ("remove_unit", "删掉一个单元：不扩大", R1_SAVED,
     sel(unit("/data/notes", ["plan/old/"], ["plan/", "todo.md"]), unit("/data/projects", ["a[1].log", "app/cache/", "old/"]))),
    ("drop_exclude", "删掉一条排除（重新勾选 old/）：扩大", R1_SAVED,
     sel(unit("/data/docs"), unit("/data/notes", ["plan/old/"], ["plan/", "todo.md"]), unit("/data/projects", ["a[1].log", "app/cache/"]))),
    ("add_exclude", "多一条排除：不扩大", R1_SAVED,
     sel(unit("/data/docs", ["tmp/"]), unit("/data/notes", ["plan/old/"], ["plan/", "todo.md"]),
         unit("/data/projects", ["a[1].log", "app/cache/", "old/"]))),
    ("file_include_to_folder", "include 的文件 todo.md 换成文件夹 todo.md/：扩大（类型严格）", R1_SAVED,
     sel(unit("/data/docs"), unit("/data/notes", ["plan/old/"], ["plan/", "todo.md/"]), unit("/data/projects", ["a[1].log", "app/cache/", "old/"]))),
    ("folder_exclude_to_file_exclude", "排除 old/ 换成 old：文件名的排除也排除同名文件夹，只会少备份：不扩大", R1_SAVED,
     sel(unit("/data/docs"), unit("/data/notes", ["plan/old/"], ["plan/", "todo.md"]), unit("/data/projects", ["a[1].log", "app/cache/", "old"]))),
    ("whole_unit_to_children", "决策 #21：整个 projects 换成它下面的 app（app/cache 仍排除）。结构上是缩小，但单元根变了，"
     "projects/.gitignore 和锚定在 projects 上的规则管不到 app：保守算扩大，位置是 app", R1_SAVED,
     sel(unit("/data/docs"), unit("/data/notes", ["plan/old/"], ["plan/", "todo.md"]), unit("/data/projects/app", ["cache/"]))),
    ("child_unit_drops_parent_exclude", "整个 projects 换成它下面整个 app：原来排除的 app/cache 会备份，扩大", R1_SAVED,
     sel(unit("/data/docs"), unit("/data/notes", ["plan/old/"], ["plan/", "todo.md"]), unit("/data/projects/app"))),
    ("merge_children_into_include", "work 下面的 api、site 合并成 include 模式并加 README.md：扩大", STUDIO,
     sel(unit("/data/music"), unit("/data/work", ["site/tmp/"], ["README.md", "api/", "site/"]))),
    ("global_exclude_removed", "删掉一条全局排除：扩大", R1_SAVED,
     {**R1_SAVED, "globals": {**GLOBALS, "exclude": ["*.tmp"]}}),
    ("gitignore_off", "不再遵守 .gitignore：扩大", R1_SAVED, {**R1_SAVED, "globals": {**GLOBALS, "respect_gitignore": False}}),
    ("keep_env_off", "不再保留 .env：不扩大", R1_SAVED, {**R1_SAVED, "globals": {**GLOBALS, "keep_env": False}}),
    ("nothing_saved", "还没保存过勾选（saved 为 null）：扩大", None, ONE),
    ("s2_two_units_widen", "审查员 S2：notes 从 include 变成整个文件夹再取消 todo.md，同时新勾选 restore：两处扩大，各列一条",
     R1_SAVED, sel(unit("/data/docs"), unit("/data/notes", ["todo.md"]), unit("/data/projects", ["a[1].log", "app/cache/", "old/"]),
                   unit("/data/restore"))),
    ("include_overrides_filters", "决策 #21：整个 docs 换成只 include README.md。结构上是缩小，但 include 的项越过 .gitignore "
     "和全局排除：README.md 原来若被它们排除，现在会备份，算扩大", R1_SAVED,
     sel(unit("/data/docs", include=["README.md"]), unit("/data/notes", ["plan/old/"], ["plan/", "todo.md"]),
         unit("/data/projects", ["a[1].log", "app/cache/", "old/"]))),
    ("include_kept_items_only", "include 模式里保留原有的项、去掉一项：不扩大（原来就 include 的项本来就越过过滤规则）", R1_SAVED,
     sel(unit("/data/docs"), unit("/data/notes", ["plan/old/"], ["todo.md"]), unit("/data/projects", ["a[1].log", "app/cache/", "old/"]))),
    ("split_unit_into_children", "决策 #21：整个 work 拆成它下面的 api 和 site 两个单元：两个新单元根，各列一条",
     sel(unit("/data/music"), unit("/data/work")), sel(unit("/data/music"), unit("/data/work/api"), unit("/data/work/site"))),
    ("restore_two_excludes", "同一单元里恢复两处排除：各列一条（不会合并成单元本身）", R1_SAVED,
     sel(unit("/data/docs"), unit("/data/notes", ["plan/old/"], ["plan/", "todo.md"]), unit("/data/projects", ["a[1].log"]))),
]

CANONICAL = [
    ("orders_are_normalised", "单元按 path、名字按码点排序",
     {"globals": {**GLOBALS, "exclude": ["node_modules/", "*.tmp"]},
      "units": [unit("/data/projects", ["old/", "B.txt", "a[1].log"]), unit("/data/notes", include=["todo.md", "plan/"])]}),
    ("duplicates_are_refused", "重复的名字不去重，直接拒绝", {"globals": GLOBALS, "units": [unit("/data/projects", ["old/", "old/"])]}),
    ("two_level_include", "两层 include：nested_unit", {"globals": GLOBALS, "units": [unit("/data/notes", include=["plan/a.md"])]}),
    ("root_unit_with_include", "单元就是根目录：root_level_file", {"globals": GLOBALS, "units": [unit("/data", include=["README.md"])]}),
    ("included_and_excluded", "同一项既包含又排除", {"globals": GLOBALS, "units": [unit("/data/notes", ["plan/"], ["plan/"])]}),
    ("overlapping_units", "单元互相重叠", {"globals": GLOBALS, "units": [unit("/data/work"), unit("/data/work/api")]}),
    ("no_units", "没有单元：last_unit", {"globals": GLOBALS, "units": []}),
    ("backslash_in_unit_path", "单元路径里有反斜杠：invalid（决定 #24）", {"globals": GLOBALS, "units": [unit("/data/b\\s")]}),
    ("backslash_in_names_inside_a_unit", "单元里面的名字可以有反斜杠", {"globals": GLOBALS, "units": [
        unit("/data/notes", ["x\\y/"], ["b\\s/", "todo.md"])]}),
]


def _widened(saved, new):
    widened = cvc.selection_widened(saved, new) if new is not None else []
    return {"widened": widened, "widens": bool(widened),
            "narrowed": cvc.selection_narrowed(saved, new) if new is not None else []}


def main() -> None:
    toggle = []
    for name, note, before, path, is_dir, on in TOGGLE:
        result, error = cvc.toggle_selection(before, path, is_dir=is_dir, on=on, root=ROOT)
        toggle.append({"name": name, "note": note, "selection": before, "path": path, "is_dir": is_dir, "on": on,
                       "result": result, "error": error,
                       "notices": cvc.selection_notices(before, result) if result is not None else [],
                       **_widened(before, result)})
    covered = [{"name": name, "selection": selection, "probes": [
        {"path": path, "is_dir": is_dir, "covered": cvc.covered(path, selection["units"], is_dir=is_dir),
         "sync_state": cvc.sync_state(path, selection["units"], is_dir=is_dir)} for path, is_dir in probes]}
        for name, selection, probes in COVERED]
    canonical = []
    for name, note, raw in CANONICAL:
        result, error, _msg = cvc.canonical_selection(raw, root=ROOT)
        canonical.append({"name": name, "note": note, "input": raw, "result": result, "error": error})
    widens = [{"name": name, "note": note, "saved": saved, "selection": new, **_widened(saved, new)}
              for name, note, saved, new in WIDENS]
    names = [v["name"] for v in toggle + covered + canonical + widens]
    assert len(names) == len(set(names)), "vector names are unique"
    doc = {"schema": 1, "root": ROOT, "toggle": toggle, "covered": covered, "canonical": canonical, "widens": widens}
    Path(sys.argv[1]).write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(len(toggle), "toggle,", sum(len(c["probes"]) for c in covered), "covered,", len(canonical), "canonical,",
          len(widens), "widens vectors")


main()
