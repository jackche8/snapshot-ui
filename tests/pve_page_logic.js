// The page's pure functions (web/pve/app.js), with the contract fixtures as input where they apply.
// node tests/pve_page_logic.js web/pve/app.js tests/fixtures/pve_api
'use strict'
process.env.TZ = 'UTC'
const assert = require('assert')
const fs = require('fs')
const path = require('path')
const P = require(path.resolve(process.argv[2]))
const FX = (name) => JSON.parse(fs.readFileSync(path.join(process.argv[3], name + '.json'), 'utf8')).response.body
const eq = assert.deepStrictEqual

// Sizes and times
eq(P.fmtSize(0), '0 B'); eq(P.fmtSize(1023), '1023 B'); eq(P.fmtSize(1024), '1 KB'); eq(P.fmtSize(1536), '1.5 KB')
eq(P.fmtSize(8412331008), '7.8 GB'); eq(P.fmtSize(150 * 1024 * 1024), '150 MB'); eq(P.fmtSize(null), ''); eq(P.fmtSize(-1), '')
eq(P.fmtCount(212440), '212,440'); eq(P.fmtCount(3), '3'); eq(P.fmtCount(null), '')
eq(P.fmtHm('2026-12-13T11:20:00Z'), '11:20'); eq(P.fmtHm(null), ''); eq(P.fmtHm('nonsense'), '')
const NOW = '2026-12-13T12:00:00Z'
eq(P.fmtDay('2026-12-13T01:00:00Z', NOW), '今天'); eq(P.fmtDay('2026-12-12T23:00:00Z', NOW), '昨天')
eq(P.fmtDay('2026-12-01T10:00:00Z', NOW), '12 月 1 日'); eq(P.fmtDay('2025-01-02T10:00:00Z', NOW), '2025 年 1 月 2 日')
eq(P.snapSeconds({ name: 'code-20261213T184000Z-abcd1234' }), Date.UTC(2026, 11, 13, 18, 40) / 1000)
eq(P.snapSeconds({ name: 'x', time: 5 }), 5); eq(P.snapSeconds({ name: 'manual' }), null)
eq(P.snapLabel({ name: 'manual', complete: false }), 'manual（不完整）')

// Paths: the live API wants paths relative to the root ("" is the root itself)
eq(P.relOf('/data', '/data'), ''); eq(P.relOf('/data', '/data/projects/a b'), 'projects/a b'); eq(P.relOf('/', '/etc'), 'etc')
eq(P.absOf('/data', ''), '/data'); eq(P.absOf('/data', 'docs/x'), '/data/docs/x')
eq(P.joinPath('/', 'a'), '/a'); eq(P.parentPath('/data/a'), '/data'); eq(P.parentPath('/data'), '/'); eq(P.baseName('/data/a[1].log'), 'a[1].log')
assert(P.isUnder('/data/projects', '/data') && !P.isUnder('/database', '/data') && P.isUnder('/x', '/'))
eq(P.crumbs('/data', '/data/projects/app').map((c) => c.label), ['/data', 'projects', 'app'])
eq(P.crumbs('/data', '/etc').map((c) => c.path), ['/data'], 'never outside the root')
eq(P.apiUrl('/api/live/ls', { source: 'desktop', root: '0', path: '', cursor: undefined }), '/api/live/ls?source=desktop&root=0&path=')
eq(P.apiUrl('/api/live/ls', { path: 'a b&c' }), '/api/live/ls?path=a%20b%26c')

// Computer states: anything unknown is never shown as fine
eq(P.stateInfo('ok').label, '正常'); eq(P.stateInfo('offline').label, '离线'); eq(P.stateInfo('weird').label, '等待第一轮')
eq(P.wizardSteps(null), ['now', 'todo', 'todo', 'todo'])
eq(P.wizardSteps({ state: 'hello', fingerprints: ['x'] }), ['done', 'done', 'now', 'todo'])
eq(P.wizardSteps({ state: 'done' }), ['done', 'done', 'done', 'done'])
eq(P.wizardSteps({ state: 'failed', fingerprints: ['x'], error: '已取消' }), ['done', 'done', 'bad', 'todo'])

// The fixtures' own selections: draft three-state agrees with what the server said for each entry
const SEL = (name) => FX(`selection_get__${name}`)
const sel = SEL('normal').selection
const root = '/data'
for (const [selName, fx, dir] of [['normal', 'live_ls__root', '/data'], ['normal', 'live_ls__unit_excludes', '/data/projects'],
  ['normal', 'live_ls__include_mode', '/data/notes'], ['normal', 'live_ls__excluded_dir', '/data/projects/old'],
  ['normal', 'live_ls__history_incomplete', '/data/projects/old2'],
  ['studio', 'live_ls__studio_root', '/data'], ['studio', 'live_ls__studio_work', '/data/work'],
  ['newpc', 'live_ls__newpc_root', '/data'], ['spare', 'live_ls__spare_root', '/data']]) {
  const s = SEL(selName).selection
  for (const e of FX(fx).entries) {
    if (e.check === 'blocked') continue
    const p = P.joinPath(dir, e.name)
    // build/ is in the include list though .gitignore names it: the explicit tick wins (contract fixture note)
    eq(P.draftCheck(s.units, p, e.type === 'dir'), e.check, `${fx}: ${e.name}`)
    eq(P.shownCheck(e, p, s, s), e.check, `${fx}: ${e.name} (unchanged draft keeps the server's state)`)
  }
}

// Every save pair in the fixtures is exactly what the page sends for that click: same body, dry run first (B9)
const FXALL = (name) => JSON.parse(fs.readFileSync(path.join(process.argv[3], name + '.json'), 'utf8'))
for (const [pair, source, rootDir, target, isDir, on] of [
  ['', 'normal', '/data', '/data/projects/old', true, true],
  ['_adds_whole', 'normal', '/data', '/data/notes/archive/2018.md', false, true],
  ['_plain', 'normal', '/data', '/data/docs', true, false],
  ['_laptop', 'laptop', '/home/alice', '/home/alice/music', true, false],
  ['_absorbs', 'studio', '/data', '/data/work', true, true],
  ['_merge', 'studio', '/data', '/data/work/README.md', false, true],
  ['_first', 'spare', '/data', '/data/code', true, true],
  ['_restore', 'normal', '/data', '/data/restore', true, true],
]) {
  const got = SEL(source)
  const r = P.toggleSel(got.selection, rootDir, target, isDir, on)
  const body = { source: source === 'normal' ? 'desktop' : source, base_revision: got.revision, selection: r.sel }
  eq(FXALL(`selection_post__saved${pair}`).request.body, body, `saved${pair}`)
  eq(FXALL(`selection_post__dry_run${pair}`).request.body, { ...body, dry_run: true }, `dry_run${pair}`)
  for (const n of FXALL(`selection_post__dry_run${pair}`).response.body.notices) assert(P.noticeText(n).includes(n.path), `notice ${pair} ${n.code}`)
  eq(FXALL(`selection_post__dry_run${pair}`).response.body.notices, FXALL(`selection_post__saved${pair}`).response.body.notices)
  // The answer's selection (canonical_selection) is what the page keeps; for what the page sends it is the same
  eq(FXALL(`selection_post__dry_run${pair}`).response.body.selection, r.sel, `dry_run${pair} answers the same selection`)
  eq(FXALL(`selection_post__saved${pair}`).response.body.selection, r.sel, `saved${pair} answers the same selection`)
}

// Ticking and unticking (design §4.3): every vector of tests/fixtures/selection_vectors.json, made by
// system/code_vault_common.py (toggle_selection, covered, canonical_selection, selection_notices: the authority)
const V = JSON.parse(fs.readFileSync(path.join(process.argv[3], '..', 'selection_vectors.json'), 'utf8'))
eq(V.schema, 1)
assert(V.toggle.length && V.covered.length && V.canonical.length)
const differ = [] // every toggle / covered vector the page disagrees with (checked at the end)
const same = (a, b) => { try { eq(a, b); return true } catch (_) { return false } }
for (const v of V.toggle) {
  const before = JSON.stringify(v.selection)
  const r = P.toggleSel(v.selection, V.root, v.path, v.is_dir, v.on)
  if (v.error ? r.error !== v.error || r.sel : !same(r.sel, v.result)) {
    differ.push(`toggle ${v.name}: page ${JSON.stringify(r.error || r.sel)} / python ${JSON.stringify(v.error || v.result)}`)
  }
  eq(JSON.stringify(v.selection), before, `toggle ${v.name}: the input selection is never changed`)
  // The server's notices for this change (selection_notices): the page has a sentence for each, naming the path
  for (const n of v.notices) assert(P.noticeText(n).includes(n.path), `toggle ${v.name}: notice ${n.code}`)
}
for (const c of V.covered) {
  for (const probe of c.probes) {
    const got = typeof P.covered === 'function' ? P.covered(probe.path, c.selection.units, probe.is_dir) : 'no covered()'
    if (got !== probe.covered) differ.push(`covered ${c.name} ${probe.path} is_dir=${probe.is_dir}: page ${got} / python ${probe.covered}`)
  }
}
// canonical vectors.  Accepted ones: the page writes the canonical order itself, so canonSel must give the same result.
// Refused ones (duplicates, nested_unit, root_level_file, last_unit, ...): only PVE judges them; the page does not
// re-implement that check.  What the page does when PVE refuses a dry run is tested in tests/test_pve_page.py
// (test_refused_dry_runs_keep_the_draft), answering with PVE's own refusal selection_post__error_<code> for every code
// used here, so each of these codes needs that fixture.
const accepted = V.canonical.filter((x) => !x.error), refusedCodes = [...new Set(V.canonical.filter((x) => x.error).map((x) => x.error))]
assert(accepted.length && refusedCodes.length, 'canonical vectors: both accepted and refused ones')
for (const c of accepted) eq(P.canonSel(c.input), c.result, `canonical ${c.name}`)
for (const code of refusedCodes) {
  const file = path.join(process.argv[3], `selection_post__error_${code}.json`)
  assert(fs.existsSync(file), `refused canonical code ${code}: no fixture selection_post__error_${code} for the page test`)
  const res = JSON.parse(fs.readFileSync(file, 'utf8')).response
  eq([res.status, res.body.error.code], [422, code], `selection_post__error_${code}`)
}
const T = (s, p, isDir, on) => P.toggleSel(s, root, p, isDir, on)
eq(sel.units[2].exclude, ['a[1].log', 'old/'], 'the input selection is never changed')
eq(Object.keys(P.cloneSel(sel)).sort(), ['globals', 'units'], 'only the keys the contract allows')
// Only a unit has a folder total (decision #23): not an include folder (plan), not a folder inside a unit, not a file at a unit's path
assert(P.isUnitDir(sel.units, '/data/docs', true) && !P.isUnitDir(sel.units, '/data/notes/plan', true) && !P.isUnitDir(sel.units, '/data/docs', false))
assert(!P.isUnitDir(sel.units, '/data/projects/app', true) && !P.isUnitDir(sel.units, '/data/restore', true))
// Code-point order like Python's sorted(), not UTF-16 order
eq(P.canonSel({ globals: { exclude: ['\u{10000}', '￿', 'b', 'a', 'a'] }, units: [] }).globals.exclude, ['a', 'b', '￿', '\u{10000}'])
assert(P.cpCmp('￿', '\u{10000}') < 0 && P.cpCmp('a', 'ab') < 0 && P.cpCmp('b', 'a') > 0 && P.cpCmp('x', 'x') === 0)

// The real change between the saved selection and the draft (B7): not a record of clicks
const D = (from, to) => P.selDiff(from, to).map((x) => [x.path, x.before, x.after, x.label, x.add])
const tick = (s, p, isDir) => T(s, p, isDir, true).sel, untick = (s, p, isDir) => T(s, p, isDir, false).sel
// Review counterexample: re-tick a file in an excluded folder (the whole folder comes back), untick the file again
let d = untick(tick(sel, '/data/projects/old/notes.txt', false), '/data/projects/old/notes.txt', false)
eq(d.units[2].exclude, ['a[1].log', 'old/notes.txt'])
assert(!P.sameSel(sel, d), 'the scope changed, so there is something to save')
eq(D(sel, d), [['/data/projects/old', 'none', 'partial', '恢复同步一部分', true]])
eq(D(sel, untick(tick(sel, '/data/restore', true), '/data/restore', true)), [], 'tick then untick: nothing changed')
assert(P.sameSel(sel, untick(tick(sel, '/data/projects/old', true), '/data/projects/old', true)), 're-tick then untick old/: same as saved')
eq(D(sel, tick(sel, '/data/projects/old', true)), [['/data/projects/old', 'none', 'all', '恢复同步', true]])
eq(D(sel, untick(sel, '/data/docs', true)), [['/data/docs', 'all', 'none', '不再同步', false]])
eq(D(sel, untick(sel, '/data/docs/drafts', true)), [['/data/docs/drafts', 'all', 'none', '不再同步', false]], 'the unit above is not listed again')
eq(D(sel, untick(sel, '/data/projects', true)), [['/data/projects', 'partial', 'none', '不再同步', false]], 'its own exclusions are part of it')
eq(D(sel, tick(sel, '/data/notes/archive/2018.md', false)), [['/data/notes/archive', 'none', 'all', '新增', true]])
const studio = SEL('studio').selection
eq(D(studio, tick(studio, '/data/work', true)), [['/data/work', 'partial', 'all', '全部勾选', true]])
eq(D(studio, T(studio, '/data/work/README.md', false, true).sel), [['/data/work/README.md', 'none', 'all', '新增', true]], 'merging adds only README.md')
const laptop = SEL('laptop').selection
eq(D(laptop, untick(laptop, '/home/alice/music', true)), [['/home/alice/music', 'partial', 'none', '不再同步', false]])
// Whether a change widens the backup is the server's (selection_widens, decision #20): the page only shows it.
// Offline the page accepts unticks only: no untick ever widens (every toggle vector that unticks says widens=false)
// Where the backup grows and where it shrinks are the server's too (selection_widened / selection_narrowed, decisions
// #20, #21): after the dry run the change list (and its count) is exactly widened + narrowed, each place once, an
// addition for widened and a removal for narrowed, named like the page's own row at that path when there is one.
// The page's other rows are the operation summary, listed apart and not counted (review N1).  widens is exactly
// "widened is not empty"
const L = (saved, next, dry) => P.changeLists(P.selDiff(saved, next), dry).places.map((r) => [r.path, r.label, r.add])
const OPS = (saved, next, dry) => P.changeLists(P.selDiff(saved, next), dry).ops.map((r) => [r.path, r.label, r.add])
const widenedDiffer = [] // checked at the end
for (const v of V.toggle.filter((x) => !x.on && x.result && x.widens !== false)) widenedDiffer.push(`toggle ${v.name}: an untick widens (${JSON.stringify(v.widened)})`)
const checkPlaces = (what, saved, next, res) => {
  eq(res.widens, res.widened.length > 0, `${what}: widens is "widened is not empty"`)
  const rows = P.selDiff(saved, next), { places, ops } = P.changeLists(rows, res)
  const got = places.map((r) => [r.path, r.add]), want = [...res.widened.map((p) => [p, true]), ...res.narrowed.map((p) => [p, false])]
  const key = (x) => JSON.stringify(x)
  if (key(got.map(key).sort()) !== key(want.map(key).sort())) widenedDiffer.push(`${what}: places ${key(got)} / PVE ${key(want)}`)
  if (places.length + ops.length !== rows.length + places.filter((r) => !rows.includes(r)).length) widenedDiffer.push(`${what}: a page row lost`)
}
for (const w of V.widens) checkPlaces(`widens ${w.name}`, w.saved || { units: [] }, w.selection, w)
for (const v of V.toggle.filter((x) => x.result)) checkPlaces(`toggle ${v.name}`, v.selection, v.result, v)
// N1 (review batch 2r, the reviewer's show-rows.js): ticking the partly ticked unit projects restores three excluded
// places.  PVE counts those three; the page's own row 「全部勾选 projects」 is the same change seen from above: it is
// listed apart as the operation and not counted again
const WHOLE = V.toggle.find((v) => v.name === 'check_partly_checked_unit')
eq(L(WHOLE.selection, WHOLE.result, WHOLE), [['/data/projects/a[1].log', '备份范围有扩大', true],
  ['/data/projects/app/cache', '备份范围有扩大', true], ['/data/projects/old', '备份范围有扩大', true]])
eq(OPS(WHOLE.selection, WHOLE.result, WHOLE), [['/data/projects', '全部勾选', true]])
// R1 (the fixture pair): notes becomes the whole folder, then todo.md is unticked — the list says the range grows at notes
const R1 = FXALL('selection_post__dry_run_notes_whole_but_todo')
eq(L(sel, R1.request.body.selection, R1.response.body), [['/data/notes', '备份范围有扩大', true], ['/data/notes/todo.md', '不再同步', false]])
// S2 (review batch 2): notes becomes the whole folder and restore is ticked: both places are listed, though restore
// already makes an addition row
const S2 = FXALL('selection_post__dry_run_two_widen')
eq(S2.response.body.widened, ['/data/notes', '/data/restore'])
eq(L(sel, S2.request.body.selection, S2.response.body),
  [['/data/notes', '备份范围有扩大', true], ['/data/notes/todo.md', '不再同步', false], ['/data/restore', '新增', true]])
const NARROW = FXALL('selection_post__dry_run_notes_uncheck_todo')
eq(L(sel, NARROW.request.body.selection, NARROW.response.body), [['/data/notes/todo.md', '不再同步', false]], 'narrows only: nothing added')
const OLD = FXALL('selection_post__dry_run')
eq(L(sel, OLD.request.body.selection, OLD.response.body), [['/data/projects/old', '恢复同步', true]], 'an addition already listed: nothing more')
// S1 (review batch 2): projects is unticked and projects/app ticked.  The page's own diff sees no change at the unit
// boundaries; PVE's narrowed and widened name both places
const DOWN = FXALL('selection_post__dry_run_unit_moves_down')
eq(L(sel, DOWN.request.body.selection, DOWN.response.body), [['/data/projects', '不再同步', false], ['/data/projects/app', '备份范围有扩大', true]])
eq(P.changeLists([], undefined), { places: [], ops: [] }, 'no dry run yet: only the rows the page works out')

// Size column (decision #15)
const rootLs = FX('live_ls__root').entries, byName = (list, n) => list.find((e) => e.name === n)
eq(P.sizeCell(byName(rootLs, 'docs'), 'all', true), { text: '约 1.1 GB · 3,120 个文件', short: '约 1.1 GB', title: '上一轮备份（11:20）时统计' })
eq(P.sizeCell(byName(rootLs, 'notes'), 'partial', true).text, '已选部分 约 51.2 KB')
eq(P.sizeCell(byName(rootLs, 'restore'), 'none', false), { text: '—', title: '没有勾选' })
eq(P.sizeCell(byName(rootLs, 'restore'), 'all', true), { text: '下一轮统计', title: '保存后，下一轮备份时统计', faint: true })
eq(P.sizeCell(byName(FX('live_ls__unit_excludes').entries, 'app'), 'all', false).text, '—', 'a subfolder inside a unit')
// S7 (review batch 2r, the reviewer's type.js line 3): an include folder without a total is 「—」 with no promise of one
const planChk = P.draftCheck(sel.units, '/data/notes/plan', true), planUnit = P.isUnitDir(sel.units, '/data/notes/plan', true)
eq([planChk, planUnit], ['all', false])
eq(P.sizeCell({ type: 'dir', stats: null }, planChk, planUnit), { text: '—', title: '不单独统计：第一期只统计备份单元的总量' })
eq(P.sizeCell({ type: 'dir', stats: null }, 'partial', false).text, '—', 'partly ticked, not a unit: no total either')
eq(P.sizeCell({ type: 'dir', stats: null }, 'partial', true).text, '下一轮统计', 'a unit with rules, not counted yet')
// S7 (review rr4): ticking README.md on studio merges the units api and site into work's include (the dry run of
// selection_post__*_merge).  The listing still carries their totals from the last round; in the draft they are no
// longer units, so neither total is shown.  Still units (the saved selection): their totals.
const studioWork = FX('live_ls__studio_work').entries, merged = FXALL('selection_post__dry_run_merge').request.body.selection
const studioSaved = FX('selection_get__studio').selection
for (const [name, chk] of [['api', 'all'], ['site', 'partial']]) {
  const p = '/data/work/' + name
  eq([P.draftCheck(merged.units, p, true), P.isUnitDir(merged.units, p, true), !!byName(studioWork, name).stats], [chk, false, true], name)
  eq(P.sizeCell(byName(studioWork, name), chk, false), { text: '—', title: '不单独统计：第一期只统计备份单元的总量' }, `${name} merged into work: no old total`)
  eq(P.isUnitDir(studioSaved.units, p, true), true, name)
}
eq(P.sizeCell(byName(studioWork, 'api'), 'all', true).text, '约 11.4 MB · 900 个文件', 'api still a unit')
eq(P.sizeCell(byName(studioWork, 'site'), 'partial', true).text, '已选部分 约 665 KB', 'site still a unit')
eq(P.sizeCell(byName(rootLs, 'README.md'), 'blocked', false).text, '2 KB')
eq(P.sizeCell(byName(rootLs, 'latest'), 'none', false).text, '链接')

// The line under a name
const inc = FX('live_ls__include_mode').entries, ux = FX('live_ls__unit_excludes').entries
eq(P.entryNote(byName(inc, 'build'), 'all'), '已勾选（会盖过 .gitignore 规则 build/）')
eq(P.entryNote(byName(inc, 'build'), 'partial'), '已勾选一部分（会盖过 .gitignore 规则 build/）', 'a partly ticked override still says so')
eq(P.entryNote(byName(inc, 'node_modules'), 'blocked'), '自动排除 · node_modules/')
eq(P.entryNote(byName(inc, 'sub.log'), 'blocked'), '自动排除 · .gitignore 规则 *.log')
eq(P.entryNote(byName(rootLs, 'README.md'), 'blocked'), '根目录下的文件不能单独勾选，请勾选所在的文件夹')
eq(P.entryNote(byName(rootLs, 'secret-vault'), 'none'), '没有读取权限')
eq(P.entryNote(byName(ux, '.env'), 'all'), '敏感文件：只显示信息，不预览内容')
eq(P.entryNote(byName(rootLs, 'latest'), 'none'), '链接 → projects/app')
eq(P.entryNote(byName(ux, 'old'), 'none'), '')

// Foot and quota, from the overview fixtures
const OV = FX('overview__mixed')
const [desk, laptopPc, , newpc, spare] = OV.computers
eq(OV.computers.map((c) => c.name), ['desktop', 'laptop', 'studio', 'newpc', 'spare'])
eq(P.footSummary(desk.selection), '已选 3 项 · 约 7.8 GB · 212,440 个文件（上一轮统计） + 1 项待统计')
eq(P.footSummary(newpc.selection), '已选 1 项 + 1 项待统计')
eq(P.footSummary(spare.selection), '还没有选择任何内容')
// Whether the saved selection applies yet, from its revisions only (the first phase predicts no time)
const studioPc = OV.computers[2]
eq(P.appliedText(desk.selection), '勾选在下一次成功备份时生效', 'revision 8 pending, 7 applied')
eq(P.appliedText(studioPc.selection), '勾选已生效', 'revision 3 applied')
eq(P.appliedText(newpc.selection), '勾选在下一次成功备份时生效', 'revision 1 pending, none applied yet')
eq(P.appliedText(spare.selection), '', 'never saved: nothing to apply')
eq(P.appliedText({ ...desk.selection, pending_revision: null }), '', 'saved but unusable (B5): neither pending nor applied')
eq(P.appliedText(undefined), '')
eq(P.usageInfo(desk.vault_usage), { text: '保险库已用 39 GB / 50 GB（78%）', tone: '', alert: '', short: '' })
eq(P.usageInfo(laptopPc.vault_usage).alert, '保险库空间已用 88%，接近上限')
const stopped = FX('overview__quota_stopped').computers[0]
// N4: the stop threshold can be below 100 %, so the page does not say the vault is full
eq(P.usageInfo(stopped.vault_usage).alert, '保险库空间达到停止阈值，已停止备份；已有的时间点不会被删除')
eq(P.usageInfo({ ...stopped.vault_usage, percent: 90 }).short, '保险库空间达到停止阈值，已停止备份')
eq(P.usageInfo({ used: null, quota: null, percent: null, warn: false, stopped: false }), null)
eq(P.stateInfo('empty').label, '未勾选'); eq(P.stateInfo(spare.state).label, '未勾选')

// Frequency and retention come from the computer's report (keep); without one, no number is promised (N5)
assert(P.keepText(desk.keep).includes('7 天') && P.keepText(desk.keep).includes('30 天') && P.keepText(desk.keep).includes('不能删除'))
assert(P.keepText(desk.keep, true).includes('30 天'))
eq(P.reportedEvery(desk.keep), '上次报告的备份频率：每 20 分钟', 'N7: the last report, not a promise')
eq(P.reportedEvery(null), '')
assert(P.historyKeep(desk.keep).includes('7 天'))
for (const text of [P.keepText(newpc.keep), P.keepText(newpc.keep, true), P.reportedEvery(newpc.keep), P.historyKeep(newpc.keep)]) {
  assert(!/\d/.test(text), `no number without a report: ${text}`)
}
assert(newpc.keep === null && spare.keep === null)

// Time: the server's now (overview.now), not the browser clock
eq(P.fmtDay('2026-12-13T09:12:00Z', OV.now), '今天'); eq(P.fmtDay('2026-12-12T23:00:00Z', OV.now), '昨天')
eq(P.fmtDay('2026-12-13T09:12:00Z', null), '2026 年 12 月 13 日', 'no server time yet: the full date')
eq(P.fmtDay('2026-12-14T09:12:00Z', OV.now), '明天')
// Validity of a restore command or a join code comes from the answer's expires and the server's now
const RC = FXALL('restore_command__file').response.body
eq(P.expiryText(RC.expires, OV.now), '15 分钟内有效（今天 12:00 失效）')
eq(P.expiryText(P.toSec(OV.now) + 24 * 3600, OV.now), '24 小时内有效（明天 11:45 失效）')
eq(P.expiryText(RC.expires, P.toSec(RC.expires)), '已经失效')
eq(P.expiryText(RC.expires, null), '2026 年 12 月 13 日 12:00 失效')

// Adding a computer: the last step tells the real state (a rejoined name keeps its selection)
eq(P.joinedInfo(desk), { text: 'PVE 上已经保存了这台电脑的勾选：3 项，按原来的勾选继续备份', items: 3 })
eq(P.joinedInfo(spare), { text: '还没有勾选任何内容，什么都不会备份', items: 0 })
eq(P.joinedInfo(null).items, null)
// Exactly one root to browse; none (or more) is an error the page shows, never a fallback to /
eq(P.pcRoot(desk), '/data'); eq(P.pcRoot({ ...desk, roots: [] }), null); eq(P.pcRoot({ ...desk, roots: ['/a', '/b'] }), null)
eq(P.pcRoot({ name: 'x' }), null); eq(P.pcRoot(null), null)
// A folder listed only in part: the number comes from the answer (live lists stop at 20,000, history lists at 5,000)
eq(P.truncatedText(true, FX('live_ls__too_many').total), '这个文件夹超过 20,000 项，只列出按名称排序的前 20,000 项。')
eq(P.truncatedText(false, 5000), '这个文件夹在这个时间点里超过 5,000 项，只列出按名称排序的前 5,000 项。')

// An answer that comes back late belongs to the computer, the opening of it (gen), path and view it was asked for
// (N4; review st3rr U3: the same computer opened again, e.g. after switching away and back, is another view)
const v = { pc: 'desktop', gen: 1, path: '/data/README.md', live: true, snap: null }
assert(P.sameView(v, { ...v }) && P.sameView(v, { ...v, snap: 'x' }), 'live: the time point does not matter')
assert(!P.sameView(v, { ...v, pc: 'studio' }), 'another computer with the same path')
assert(!P.sameView(v, { ...v, gen: 2 }), 'the same computer opened again')
assert(!P.sameView(v, { ...v, live: false, snap: 'a' }) && !P.sameView({ ...v, live: false, snap: 'a' }, { ...v, live: false, snap: 'b' }))

// Every notice the contract can return has a sentence that names the path
for (const code of ['merge_gitignore', 'restore_deletes', 'adds_whole', 'absorbs_excludes']) {
  const t = P.noticeText({ code, path: '/data/x', affected: ['/data/x/a', '/data/x/b'] })
  assert(t.length > 10 && t.includes('/data/x'), code)
}
eq(P.noticeText({ code: 'something_new', path: '/x', affected: [] }), '')
assert(P.noticeText({ code: 'absorbs_excludes', path: '/data/work', affected: ['/data/work/site'] }).includes('/data/work/site'))
// The page's own refusals at a click use PVE's sentence for the same code (invalid has the page's own sentences: the
// page itself refuses only the root and paths with glob characters, PVE's invalid covers many cases)
for (const code of ['last_unit', 'nested_unit', 'root_level_file']) eq(P.LOCAL_ERRORS[code], FX(`selection_post__error_${code}`).error.message, code)

// Icons
eq(P.entryIcon({ type: 'dir', name: 'a' }), 'i-folder'); eq(P.entryIcon({ type: 'dir', name: 'a', unreadable: true }), 'i-lock')
eq(P.entryIcon({ type: 'file', name: 'x.PNG' }), 'i-image'); eq(P.entryIcon({ type: 'file', name: 'x.md' }), 'i-text')
eq(P.entryIcon({ type: 'link', name: 'x' }), 'i-link'); eq(P.entryIcon({ type: 'file', name: 'x.bin' }), 'i-file')

// Every disagreement with the vectors (toggle, covered, widened), listed together at the end so one run shows them all
const probes = V.covered.reduce((n, c) => n + c.probes.length, 0)
eq([...differ, ...widenedDiffer], [], `${differ.length} toggle/covered and ${widenedDiffer.length} widened/narrowed disagreements ` +
  `(${V.toggle.length} toggle, ${probes} covered probes, ${V.widens.length} widens vectors)`)
console.log('ok')
