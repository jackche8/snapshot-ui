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

// The fixtures' own selection: draft three-state agrees with what the server said for each entry
const sel = FX('selection_get__normal').selection
const root = '/data'
for (const [fx, dir] of [['live_ls__root', '/data'], ['live_ls__unit_excludes', '/data/projects'], ['live_ls__include_mode', '/data/notes']]) {
  for (const e of FX(fx).entries) {
    if (e.check === 'blocked') continue
    const p = P.joinPath(dir, e.name)
    // build/ is in the include list though .gitignore names it: the explicit tick wins (contract fixture note)
    eq(P.draftCheck(sel.units, p, e.type === 'dir'), e.check, `${fx}: ${e.name}`)
    eq(P.shownCheck(e, p, sel, sel), e.check, `${fx}: ${e.name} (unchanged draft keeps the server's state)`)
  }
}

// Ticking and unticking (design §4.3); the results are what the page sends with dry_run first
const T = (s, p, isDir, on) => P.toggleSel(s, root, p, isDir, on)
const units = (r) => r.sel.units
let r = T(sel, '/data/projects/old', true, true)
eq(units(r)[0], { path: '/data/projects', include: null, exclude: ['a[1].log'] }, 're-tick an own exclusion: the rule goes')
r = T(sel, '/data/projects/app/x.js', false, false)
eq(units(r)[0].exclude, ['old/', 'a[1].log', 'app/x.js'], 'untick inside a unit: a relative raw exclusion')
r = T(sel, '/data/projects', true, false)
eq(units(r).map((u) => u.path), ['/data/docs', '/data/notes'], 'untick a whole unit')
r = T(sel, '/data/projects', true, true)
eq(units(r)[0], { path: '/data/projects', include: null, exclude: [] }, 'partial → all clears the exclusions')
r = T(sel, '/data/notes/other.txt', false, true)
eq(units(r)[2].include, ['todo.md', 'plan/', 'build/', 'other.txt'], 'include mode: add the top-level item')
r = T(sel, '/data/notes/zz/deep.txt', false, true)
eq(units(r)[2].include, ['todo.md', 'plan/', 'build/', 'zz/'], 'include mode: something deeper adds the whole top-level folder')
r = T(sel, '/data/notes/todo.md', false, false)
eq(units(r)[2].include, ['plan/', 'build/'])
r = T(sel, '/data/notes/plan/a.md', false, false)
eq(units(r)[2], { path: '/data/notes', include: ['todo.md', 'plan/', 'build/'], exclude: ['plan/a.md'] })
r = T(sel, '/data/restore', true, true)
eq(units(r).map((u) => u.path), ['/data/docs', '/data/notes', '/data/projects', '/data/restore'])
r = T({ ...sel, units: [{ path: '/data/a/b', include: null, exclude: ['x/'] }] }, '/data/a', true, true)
eq(units(r), [{ path: '/data/a', include: null, exclude: [] }], 'a folder above absorbs the units below it')
eq(T(sel, '/data/README.md', false, true).error, 'root_level_file')
eq(T(sel, '/data', true, true).error, 'invalid', 'the root itself is not a unit')
eq(T({ ...sel, units: [sel.units[1]] }, '/data/docs', true, false).error, 'last_unit')
r = T({ ...sel, units: [{ path: '/data/w/one', include: null, exclude: ['tmp/'] }] }, '/data/w/README.md', false, true)
eq(units(r), [{ path: '/data/w', include: ['one/', 'README.md'], exclude: ['one/tmp/'] }], 'a file next to a unit merges it into its parent')
eq(T({ ...sel, units: [{ path: '/data/w/one/two', include: null, exclude: [] }] }, '/data/w/README.md', false, true).error, 'nested_unit')
eq(T({ ...sel, units: [{ path: '/data/w/one', include: ['a'], exclude: [] }] }, '/data/w/README.md', false, true).error, 'nested_unit')
eq(sel.units[0].exclude, ['old/', 'a[1].log'], 'the input selection is never changed')
eq(Object.keys(P.cloneSel(sel)).sort(), ['globals', 'units'], 'only the keys the contract allows')
assert(P.isTopItem(sel.units, '/data/docs', true) && P.isTopItem(sel.units, '/data/notes/plan', true))
assert(!P.isTopItem(sel.units, '/data/projects/app', true) && !P.isTopItem(sel.units, '/data/restore', true))

// Size column (decision #15)
const rootLs = FX('live_ls__root').entries, byName = (list, n) => list.find((e) => e.name === n)
eq(P.sizeCell(byName(rootLs, 'docs'), 'all', true), { text: '约 1.1 GB · 3,120 个文件', short: '约 1.1 GB', title: '上一轮备份（11:20）时统计' })
eq(P.sizeCell(byName(rootLs, 'notes'), 'partial', true).text, '已选部分 约 51.2 KB')
eq(P.sizeCell(byName(rootLs, 'restore'), 'none', false), { text: '—', title: '勾选并保存后，下一轮备份时统计' })
eq(P.sizeCell(byName(rootLs, 'restore'), 'all', true), { text: '下一轮统计', title: '保存后，下一轮备份时统计', faint: true })
eq(P.sizeCell(byName(FX('live_ls__unit_excludes').entries, 'app'), 'all', false).text, '—', 'a subfolder inside a unit')
eq(P.sizeCell(byName(rootLs, 'README.md'), 'blocked', false).text, '2 KB')
eq(P.sizeCell(byName(rootLs, 'latest'), 'none', false).text, '链接')

// The line under a name
const inc = FX('live_ls__include_mode').entries, ux = FX('live_ls__unit_excludes').entries
eq(P.entryNote(byName(inc, 'build'), 'all'), '已勾选（会盖过 .gitignore 规则 build/）')
eq(P.entryNote(byName(inc, 'node_modules'), 'blocked'), '自动排除 · node_modules/')
eq(P.entryNote(byName(inc, 'sub.log'), 'blocked'), '自动排除 · .gitignore 规则 *.log')
eq(P.entryNote(byName(rootLs, 'README.md'), 'blocked'), '根目录下的文件不能单独勾选，请勾选所在的文件夹')
eq(P.entryNote(byName(rootLs, 'secret-vault'), 'none'), '没有读取权限')
eq(P.entryNote(byName(ux, '.env'), 'all'), '敏感文件：只显示信息，不预览内容')
eq(P.entryNote(byName(rootLs, 'latest'), 'none'), '链接 → projects/app')
eq(P.entryNote(byName(ux, 'old'), 'none'), '')

// Foot and quota, from the overview fixtures
const [desk, laptop, , newpc] = FX('overview__mixed').computers
eq(P.footSummary(desk.selection), '已选 3 项 · 约 7.8 GB · 212,440 个文件（上一轮统计） + 1 项待统计')
eq(P.footSummary(newpc.selection), '已选 1 项 + 1 项待统计')
eq(P.footSummary({ items: 0 }), '还没有选择任何内容')
eq(P.usageInfo(desk.vault_usage), { text: '保险库已用 39 GB / 50 GB（78%）', tone: '', alert: '', short: '' })
eq(P.usageInfo(laptop.vault_usage).alert, '保险库空间已用 88%，接近上限')
const stopped = FX('overview__quota_stopped').computers[0]
eq(P.usageInfo(stopped.vault_usage).alert, '保险库空间已满，已停止备份；已有的时间点不会被删除')
eq(P.usageInfo({ used: null, quota: null, percent: null, warn: false, stopped: false }), null)

// Every notice the contract can return has a sentence; retention wording
for (const n of ['merge_gitignore', 'restore_deletes', 'adds_whole', 'absorbs_excludes']) assert(P.noticeText(n).length > 10, n)
for (const n of FX('selection_post__dry_run').notices) assert(P.noticeText(n), n)
assert(P.KEEP.includes('7 天') && P.KEEP.includes('30 天') && P.KEEP.includes('不能删除'))
eq(P.LOCAL_ERRORS.last_unit, '至少保留一项'); eq(P.LOCAL_ERRORS.nested_unit, '请勾选上层文件夹')

// Icons
eq(P.entryIcon({ type: 'dir', name: 'a' }), 'i-folder'); eq(P.entryIcon({ type: 'dir', name: 'a', unreadable: true }), 'i-lock')
eq(P.entryIcon({ type: 'file', name: 'x.PNG' }), 'i-image'); eq(P.entryIcon({ type: 'file', name: 'x.md' }), 'i-text')
eq(P.entryIcon({ type: 'link', name: 'x' }), 'i-link'); eq(P.entryIcon({ type: 'file', name: 'x.bin' }), 'i-file')
console.log('ok')
