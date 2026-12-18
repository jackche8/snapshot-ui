// The page's pure functions (web/pve/logic.js & web/pve/api.js), with the contract fixtures as input where they apply.
// node tests/pve_page_logic.js web/pve/logic.js tests/fixtures/pve_api
'use strict'
process.env.TZ = 'UTC'
const assert = require('assert')
const fs = require('fs')
const path = require('path')
const { pathToFileURL } = require('url')

async function main() {
  const logicPath = path.resolve(process.argv[2] || 'web/pve/logic.js')
  const fixtureDir = path.resolve(process.argv[3] || 'tests/fixtures/pve_api')
  const P = await import(pathToFileURL(logicPath).href)
  const API = await import(pathToFileURL(path.join(path.dirname(logicPath), 'api.js')).href)
  const FX = (name) => JSON.parse(fs.readFileSync(path.join(fixtureDir, name + '.json'), 'utf8')).response.body
  const FXALL = (name) => JSON.parse(fs.readFileSync(path.join(fixtureDir, name + '.json'), 'utf8'))
  const eq = assert.deepStrictEqual

  // Sizes and times
  eq(P.fmtSize(0), '0 B'); eq(P.fmtSize(1023), '1023 B'); eq(P.fmtSize(1024), '1 KB'); eq(P.fmtSize(1536), '1.5 KB')
  eq(P.fmtSize(8412331008), '7.8 GB'); eq(P.fmtSize(150 * 1024 * 1024), '150 MB'); eq(P.fmtSize(null), ''); eq(P.fmtSize(-1), '')
  eq(P.fmtSizeDash(null), '—'); eq(P.fmtSizeDash(1536), '1.5 KB')
  eq(P.fmtCount(212440), '212,440'); eq(P.fmtCount(3), '3'); eq(P.fmtCount(null), '')
  eq(P.fmtHm('2026-12-13T11:20:00Z'), '11:20'); eq(P.fmtHm(null), ''); eq(P.fmtHm('nonsense'), '')
  const NOW = '2026-12-13T12:00:00Z'
  eq(P.fmtWhen('2026-12-13T01:00:00Z', NOW), '今天 01:00'); eq(P.fmtWhen('2026-12-12T23:00:00Z', NOW), '昨天 23:00')
  eq(P.fmtWhen('2026-12-01T10:00:00Z', NOW), '12月1日 10:00'); eq(P.fmtWhen('2025-01-02T10:00:00Z', NOW), '2025年1月2日 10:00')
  eq(P.fmtShortWhen('2026-12-13T11:20:00Z', NOW), '11:20')
  eq(P.fmtShortWhen('2026-12-12T23:00:00Z', NOW), '昨天 23:00')
  eq(P.fmtAgoParen('2026-12-13T11:55:00Z', NOW), '（5 分钟前）')
  eq(P.fmtAgoParen('2026-12-12T23:00:00Z', NOW), '')
  eq(P.fmtDayGroupTitle('2026-12-13T09:00:00Z', NOW), '今天 · 12月13日')
  eq(P.fmtDayGroupTitle('2026-12-12T09:00:00Z', NOW), '昨天 · 12月12日')
  eq(P.snapSeconds({ name: 'code-20261213T184000Z-abcd1234' }), Date.UTC(2026, 11, 13, 18, 40) / 1000)
  eq(P.snapSeconds({ name: 'x', time: 5 }), 5); eq(P.snapSeconds({ name: 'manual' }), null)
  eq(P.snapLabel({ name: 'manual', complete: false }), 'manual（不完整）')

  // Paths: relative, breadcrumbs, break segments, restore target (matches code-vault-restore: /data/restore/<snap>/<path>)
  eq(P.relOf('/data', '/data'), ''); eq(P.relOf('/data', '/data/projects/a b'), 'projects/a b'); eq(P.relOf('/', '/etc'), 'etc')
  eq(P.joinPath('/', 'a'), '/a'); eq(P.parentPath('/data/a'), '/data'); eq(P.parentPath('/data'), '/'); eq(P.baseName('/data/a[1].log'), 'a[1].log')
  assert(P.isUnder('/data/projects', '/data') && !P.isUnder('/database', '/data') && P.isUnder('/x', '/'))
  eq(P.crumbs('/data', '/data/projects/app').map((c) => c.label), ['/data', 'projects', 'app'])
  eq(P.crumbs('/data', '/etc').map((c) => c.path), ['/data'], 'never outside the root')
  eq(P.pathSegments('/data/projects/app/main.py').map((s) => s.text + (s.slashAfter ? '/' : '')), ['/', 'data/', 'projects/', 'app/', 'main.py'])
  eq(P.restoreTargetPath({ name: 'code-20261213T112000Z-k3v9d2qa' }, '/data/projects/package.json'),
    '/data/restore/code-20261213T112000Z-k3v9d2qa/data/projects/package.json')
  eq(P.apiUrl('/api/live/ls', { source: 'desktop', root: '0', path: '', cursor: undefined }), '/api/live/ls?source=desktop&root=0&path=')
  eq(P.apiUrl('/api/live/ls', { path: 'a b&c' }), '/api/live/ls?path=a%20b%26c')

  // Backup items & browse breadcrumbs
  const SEL = (name) => FX(`selection_get__${name}`)
  const sel = SEL('normal').selection
  const items = P.backupItemsFromUnits(sel.units)
  eq(items.map((x) => [x.name, x.path]), [['docs', '/data/docs'], ['notes', '/data/notes'], ['projects', '/data/projects']])
  eq(P.browseBreadcrumbs(items, '').map((c) => c.label), ['全部备份项'])
  eq(P.browseBreadcrumbs(items, '/data/projects/app').map((c) => [c.label, c.path]),
    [['全部备份项', ''], ['projects', '/data/projects'], ['app', '/data/projects/app']])

  // Computer states and wizard steps
  eq(P.stateInfo('ok').label, '正常'); eq(P.stateInfo('offline').label, '离线'); eq(P.stateInfo('weird').label, '等待第一轮')
  eq(P.wizardSteps(null), ['now', 'todo', 'todo', 'todo'])
  eq(P.wizardSteps({ state: 'hello', fingerprints: ['x'] }), ['done', 'done', 'now', 'todo'])
  eq(P.wizardSteps({ state: 'done' }), ['done', 'done', 'done', 'done'])
  eq(P.wizardSteps({ state: 'failed', fingerprints: ['x'], error: '已取消' }), ['done', 'done', 'bad', 'todo'])

  // Draft three-state agrees with server fixtures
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
      eq(P.draftCheck(s.units, p, e.type === 'dir'), e.check, `${fx}: ${e.name}`)
      eq(P.shownCheck(e, p, s, s), e.check, `${fx}: ${e.name} (unchanged draft keeps the server's state)`)
    }
  }

  // Every save pair in the fixtures matches what the page sends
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
    eq(FXALL(`selection_post__dry_run${pair}`).response.body.selection, r.sel, `dry_run${pair} answers the same selection`)
    eq(FXALL(`selection_post__saved${pair}`).response.body.selection, r.sel, `saved${pair} answers the same selection`)
  }

  // Every vector of tests/fixtures/selection_vectors.json (authoritative code_vault_common.py)
  const V = JSON.parse(fs.readFileSync(path.join(fixtureDir, '..', 'selection_vectors.json'), 'utf8'))
  eq(V.schema, 1)
  assert(V.toggle.length && V.covered.length && V.canonical.length)
  const differ = []
  const same = (a, b) => { try { eq(a, b); return true } catch (_) { return false } }
  for (const v of V.toggle) {
    const before = JSON.stringify(v.selection)
    const r = P.toggleSel(v.selection, V.root, v.path, v.is_dir, v.on)
    if (v.error ? r.error !== v.error || r.sel : !same(r.sel, v.result)) {
      differ.push(`toggle ${v.name}: page ${JSON.stringify(r.error || r.sel)} / python ${JSON.stringify(v.error || v.result)}`)
    }
    eq(JSON.stringify(v.selection), before, `toggle ${v.name}: the input selection is never changed`)
    for (const n of v.notices) assert(P.noticeText(n).includes(n.path), `toggle ${v.name}: notice ${n.code}`)
  }
  for (const c of V.covered) {
    for (const probe of c.probes) {
      const got = P.covered(probe.path, c.selection.units, probe.is_dir)
      if (got !== probe.covered) differ.push(`covered ${c.name} ${probe.path} is_dir=${probe.is_dir}: page ${got} / python ${probe.covered}`)
    }
  }
  const accepted = V.canonical.filter((x) => !x.error), refusedCodes = [...new Set(V.canonical.filter((x) => x.error).map((x) => x.error))]
  assert(accepted.length && refusedCodes.length)
  for (const c of accepted) eq(P.canonSel(c.input), c.result, `canonical ${c.name}`)
  for (const code of refusedCodes) {
    const file = path.join(fixtureDir, `selection_post__error_${code}.json`)
    assert(fs.existsSync(file), `refused canonical code ${code}: missing fixture`)
    const res = JSON.parse(fs.readFileSync(file, 'utf8')).response
    eq([res.status, res.body.error.code], [422, code], `selection_post__error_${code}`)
  }

  const T = (s, p, isDir, on) => P.toggleSel(s, root, p, isDir, on)
  eq(sel.units[2].exclude, ['a[1].log', 'old/'])
  eq(Object.keys(P.cloneSel(sel)).sort(), ['globals', 'units'])
  assert(P.isUnitDir(sel.units, '/data/docs', true) && !P.isUnitDir(sel.units, '/data/notes/plan', true) && !P.isUnitDir(sel.units, '/data/docs', false))
  assert(!P.isUnitDir(sel.units, '/data/projects/app', true) && !P.isUnitDir(sel.units, '/data/restore', true))
  eq(P.canonSel({ globals: { exclude: ['\u{10000}', '\ufffd', 'b', 'a', 'a'] }, units: [] }).globals.exclude, ['a', 'b', '\ufffd', '\u{10000}'])
  assert(P.cpCmp('\ufffd', '\u{10000}') < 0 && P.cpCmp('a', 'ab') < 0 && P.cpCmp('b', 'a') > 0 && P.cpCmp('x', 'x') === 0)

  // selDiff and changeLists
  const D = (from, to) => P.selDiff(from, to).map((x) => [x.path, x.before, x.after, x.label, x.add])
  const tick = (s, p, isDir) => T(s, p, isDir, true).sel, untick = (s, p, isDir) => T(s, p, isDir, false).sel
  let d = untick(tick(sel, '/data/projects/old/notes.txt', false), '/data/projects/old/notes.txt', false)
  eq(d.units[2].exclude, ['a[1].log', 'old/notes.txt'])
  assert(!P.sameSel(sel, d))
  eq(D(sel, d), [['/data/projects/old', 'none', 'partial', '恢复同步一部分', true]])
  eq(D(sel, untick(tick(sel, '/data/restore', true), '/data/restore', true)), [])
  assert(P.sameSel(sel, untick(tick(sel, '/data/projects/old', true), '/data/projects/old', true)))
  eq(D(sel, tick(sel, '/data/projects/old', true)), [['/data/projects/old', 'none', 'all', '恢复同步', true]])
  eq(D(sel, untick(sel, '/data/docs', true)), [['/data/docs', 'all', 'none', '不再同步', false]])
  eq(D(sel, untick(sel, '/data/docs/drafts', true)), [['/data/docs/drafts', 'all', 'none', '不再同步', false]])
  eq(D(sel, untick(sel, '/data/projects', true)), [['/data/projects', 'partial', 'none', '不再同步', false]])
  eq(D(sel, tick(sel, '/data/notes/archive/2018.md', false)), [['/data/notes/archive', 'none', 'all', '新增', true]])
  const studio = SEL('studio').selection
  eq(D(studio, tick(studio, '/data/work', true)), [['/data/work', 'partial', 'all', '全部勾选', true]])
  eq(D(studio, T(studio, '/data/work/README.md', false, true).sel), [['/data/work/README.md', 'none', 'all', '新增', true]])
  const laptop = SEL('laptop').selection
  eq(D(laptop, untick(laptop, '/home/alice/music', true)), [['/home/alice/music', 'partial', 'none', '不再同步', false]])

  const L = (saved, next, dry) => P.changeLists(P.selDiff(saved, next), dry).places.map((r) => [r.path, r.label, r.add])
  const OPS = (saved, next, dry) => P.changeLists(P.selDiff(saved, next), dry).ops.map((r) => [r.path, r.label, r.add])
  const widenedDiffer = []
  for (const v of V.toggle.filter((x) => !x.on && x.result && x.widens !== false)) widenedDiffer.push(`toggle ${v.name}: an untick widens`)
  const checkPlaces = (what, saved, next, res) => {
    eq(res.widens, res.widened.length > 0, `${what}: widens`)
    const rows = P.selDiff(saved, next), { places, ops } = P.changeLists(rows, res)
    const got = places.map((r) => [r.path, r.add]), want = [...res.widened.map((p) => [p, true]), ...res.narrowed.map((p) => [p, false])]
    const key = (x) => JSON.stringify(x)
    if (key(got.map(key).sort()) !== key(want.map(key).sort())) widenedDiffer.push(`${what}: places ${key(got)} / PVE ${key(want)}`)
    if (places.length + ops.length !== rows.length + places.filter((r) => !rows.includes(r)).length) widenedDiffer.push(`${what}: a page row lost`)
  }
  for (const w of V.widens) checkPlaces(`widens ${w.name}`, w.saved || { units: [] }, w.selection, w)
  for (const v of V.toggle.filter((x) => x.result)) checkPlaces(`toggle ${v.name}`, v.selection, v.result, v)
  const WHOLE = V.toggle.find((v) => v.name === 'check_partly_checked_unit')
  eq(L(WHOLE.selection, WHOLE.result, WHOLE), [['/data/projects/a[1].log', '备份范围有扩大', true],
    ['/data/projects/app/cache', '备份范围有扩大', true], ['/data/projects/old', '备份范围有扩大', true]])
  eq(OPS(WHOLE.selection, WHOLE.result, WHOLE), [['/data/projects', '全部勾选', true]])
  const R1 = FXALL('selection_post__dry_run_notes_whole_but_todo')
  eq(L(sel, R1.request.body.selection, R1.response.body), [['/data/notes', '备份范围有扩大', true], ['/data/notes/todo.md', '不再同步', false]])
  const S2 = FXALL('selection_post__dry_run_two_widen')
  eq(L(sel, S2.request.body.selection, S2.response.body),
    [['/data/notes', '备份范围有扩大', true], ['/data/notes/todo.md', '不再同步', false], ['/data/restore', '新增', true]])
  const NARROW = FXALL('selection_post__dry_run_notes_uncheck_todo')
  eq(L(sel, NARROW.request.body.selection, NARROW.response.body), [['/data/notes/todo.md', '不再同步', false]])
  const OLD = FXALL('selection_post__dry_run')
  eq(L(sel, OLD.request.body.selection, OLD.response.body), [['/data/projects/old', '恢复同步', true]])
  const DOWN = FXALL('selection_post__dry_run_unit_moves_down')
  eq(L(sel, DOWN.request.body.selection, DOWN.response.body), [['/data/projects', '不再同步', false], ['/data/projects/app', '备份范围有扩大', true]])
  eq(P.changeLists([], undefined), { places: [], ops: [] })

  // Size column & entryNote
  const rootLs = FX('live_ls__root').entries, byName = (list, n) => list.find((e) => e.name === n)
  eq(P.sizeCell(byName(rootLs, 'docs'), 'all', true), { text: '约 1.1 GB · 3,120 个文件', short: '约 1.1 GB', title: '上一轮备份（11:20）时统计' })
  eq(P.sizeCell(byName(rootLs, 'notes'), 'partial', true).text, '已选部分 约 51.2 KB')
  eq(P.sizeCell(byName(rootLs, 'restore'), 'none', false), { text: '—', title: '没有勾选' })
  eq(P.sizeCell(byName(rootLs, 'restore'), 'all', true), { text: '下一轮统计', title: '保存后，下一轮备份时统计', faint: true })
  eq(P.sizeCell(byName(FX('live_ls__unit_excludes').entries, 'app'), 'all', false).text, '—')
  eq(P.sizeCell({ type: 'dir', stats: null }, 'all', false), { text: '—', title: '不单独统计：只统计备份项的总量' })
  eq(P.sizeCell({ type: 'dir', stats: null }, 'partial', true).text, '下一轮统计')
  eq(P.sizeCell(byName(rootLs, 'README.md'), 'blocked', false).text, '2 KB')
  eq(P.sizeCell(byName(rootLs, 'latest'), 'none', false).text, '链接')

  const inc = FX('live_ls__include_mode').entries, ux = FX('live_ls__unit_excludes').entries
  eq(P.entryNote(byName(inc, 'build'), 'all'), '已勾选（会盖过 .gitignore 规则 build/）')
  eq(P.entryNote(byName(inc, 'build'), 'partial'), '已勾选一部分（会盖过 .gitignore 规则 build/）')
  eq(P.entryNote(byName(inc, 'node_modules'), 'blocked'), '自动排除 · node_modules/')
  eq(P.entryNote(byName(inc, 'sub.log'), 'blocked'), '自动排除 · .gitignore 规则 *.log')
  eq(P.entryNote(byName(rootLs, 'README.md'), 'blocked'), '根目录下的文件不能单独勾选，请勾选所在的文件夹')
  eq(P.entryNote(byName(rootLs, 'secret-vault'), 'none'), '没有读取权限')
  eq(P.entryNote(byName(ux, '.env'), 'all'), '敏感文件：只显示信息，不预览内容')
  eq(P.entryNote(byName(rootLs, 'latest'), 'none'), '链接 → projects/app')
  eq(P.entryNote(byName(ux, 'old'), 'none'), '')

  // Overview summaries, quota, retention, expiry
  const OV = FX('overview__mixed')
  const [desk, laptopPc, studioPc, newpc, spare] = OV.computers
  eq(P.footSummary(desk.selection), '已选 3 项 · 约 7.8 GB · 212,440 个文件（上一轮统计） + 1 项待统计')
  eq(P.footSummary(newpc.selection), '已选 1 项 + 1 项待统计')
  eq(P.footSummary(spare.selection), '还没有选择任何内容')
  eq(P.appliedText(desk.selection), '勾选在下一次成功备份时生效')
  eq(P.appliedText(studioPc.selection), '勾选已生效')
  eq(P.appliedText(newpc.selection), '勾选在下一次成功备份时生效')
  eq(P.appliedText(spare.selection), '')
  eq(P.appliedText({ ...desk.selection, pending_revision: null }), '')
  const deskUse = P.usageInfo(desk.vault_usage)
  eq([deskUse.text, deskUse.tone, deskUse.alert], ['保险库已用 39 GB / 50 GB（78%）', '', ''])
  eq(P.usageInfo(laptopPc.vault_usage).alert, '保险库空间已用 88%，接近上限')
  const stopped = FX('overview__quota_stopped').computers[0]
  eq(P.usageInfo(stopped.vault_usage).alert, '保险库空间达到停止阈值，已停止备份；已有的时间点不会被删除')
  eq(P.usageInfo({ used: null, quota: null, percent: null, warn: false, stopped: false }), null)
  eq(P.stateInfo(spare.state).label, '未勾选')

  // 保留规则只有总览给的那一条原文：页面照抄，不自己写天数，也没有可改的地方
  assert(OV.retention && P.retentionText(OV.retention).endsWith(OV.retention), 'the rule is shown as the overview gives it')
  for (const text of [P.retentionText(''), P.retentionText(OV.retention, true), P.retentionText('', true)]) {
    assert(!/\d/.test(text), `no number of days of the page's own: ${text}`)
  }
  for (const c of OV.computers) assert(!('keep' in c), `${c.name}: no retention days per computer`)

  const RC = FXALL('restore_command__file').response.body
  eq(P.expiryText(RC.expires, OV.now), '15 分钟内有效（今天 12:00 失效）')
  eq(P.expiryText(P.toSec(OV.now) + 24 * 3600, OV.now), '24 小时内有效（明天 11:45 失效）')
  eq(P.expiryText(RC.expires, P.toSec(RC.expires)), '已经失效')
  eq(P.expiryText(RC.expires, null), '2026年12月13日 12:00 失效')

  eq(P.joinedInfo(desk), { text: 'PVE 上已经保存了这台电脑的勾选：3 项，按原来的勾选继续备份', items: 3 })
  eq(P.joinedInfo(spare), { text: '还没有勾选任何内容，什么都不会备份', items: 0 })
  eq(P.joinedInfo(null).items, null)
  eq(P.pcRoot(desk), '/data'); eq(P.pcRoot({ ...desk, roots: [] }), null); eq(P.pcRoot({ ...desk, roots: ['/a', '/b'] }), null)
  eq(P.truncatedText(true, FX('live_ls__too_many').total), '这个文件夹超过 20,000 项，只列出按名称排序的前 20,000 项。')
  eq(P.truncatedText(false, 5000), '这个文件夹在这个时间点里超过 5,000 项，只列出按名称排序的前 5,000 项。')

  for (const code of ['merge_gitignore', 'restore_deletes', 'adds_whole', 'absorbs_excludes']) {
    const t = P.noticeText({ code, path: '/data/x', affected: ['/data/x/a', '/data/x/b'] })
    assert(t.length > 10 && t.includes('/data/x'), code)
  }
  for (const code of ['last_unit', 'nested_unit', 'root_level_file']) eq(P.LOCAL_ERRORS[code], FX(`selection_post__error_${code}`).error.message, code)

  eq(P.entryIcon({ type: 'dir', name: 'a' }), 'i-folder'); eq(P.entryIcon({ type: 'dir', name: 'a', unreadable: true }), 'i-lock')
  eq(P.entryIcon({ type: 'file', name: 'x.PNG' }), 'i-image'); eq(P.entryIcon({ type: 'file', name: 'x.md' }), 'i-text')
  eq(P.entryIcon({ type: 'link', name: 'x' }), 'i-link'); eq(P.entryIcon({ type: 'file', name: 'x.bin' }), 'i-file')

  // 状态行里「问题和该做什么」（ppwiki #43）：离线给 restart ssh，拒绝连接给修复命令，同步容器停了走顶部横幅
  const AUTH = FX('overview__auth_failed')
  const byPc = (ov, name) => ov.computers.find((c) => c.name === name)
  const refused = P.pcNotice(byPc(AUTH, 'desktop'), AUTH.now)
  eq([refused.tone, refused.action, refused.title], ['bad', 'fix', 'desktop 拒绝了 PVE 的连接。'])
  assert(refused.text.startsWith(byPc(AUTH, 'desktop').reason), 'the backend reason comes first')
  eq(P.pcNotice(byPc(AUTH, 'studio'), AUTH.now).action, 'fix')
  const off = P.pcNotice(byPc(AUTH, 'laptop'), AUTH.now)
  eq([off.tone, off.action], ['off', 'ssh'])
  assert(off.text.includes('从 11:40 后没联系上') && off.text.includes('开机、联网'), off.text)
  eq(P.pcNotice(byPc(OV, 'studio'), OV.now, { snapsCount: 2 }).action, 'retry')
  eq(P.pcNotice(byPc(OV, 'studio'), OV.now, { quotaStopped: true }), null)
  eq(P.pcNotice(desk, OV.now), null)
  eq(P.containerAlert(AUTH.computers), null)
  eq(P.containerAlert([{ ...byPc(AUTH, 'desktop'), error_code: 'sync_container_down', reason: '最近一次备份失败：同步容器 120 未运行且自动拉起失败，请在 PVE 上排查后运行：pct start 120' }]).command, 'pct start 120')
  eq(P.pcNotice({ ...byPc(AUTH, 'desktop'), error_code: 'sync_container_down' }, AUTH.now), null)

  // 超过一天没成功（后端给 stale_alert）：写多久没成功、上次成功时间和最近一次原因；没有失败记录时请看 PVE 上的定时备份
  const STALE = FX('overview__stale_alert')
  const sLaptop = P.pcNotice(byPc(STALE, 'laptop'), STALE.now)
  eq([sLaptop.title, sLaptop.action, sLaptop.icon], ['已经 36 小时没有备份成功。', 'ssh', 'i-clock'])
  assert(sLaptop.text.startsWith('上次成功 12月11日 23:00。最近一次原因：电脑现在连不上'), sLaptop.text)
  const sWork = P.pcNotice(byPc(STALE, 'workstation'), STALE.now)
  eq([sWork.title, sWork.action], ['已经 30 小时没有备份成功。', 'pve'])
  assert(sWork.text.includes('没有失败记录'), sWork.text)
  eq(P.pcNotice(byPc(STALE, 'newpc'), STALE.now).title, 'newpc 加入以来还没有备份成功过。')
  eq(P.pcNotice(byPc(STALE, 'desktop'), STALE.now), null)
  eq([P.fmtSpan(59), P.fmtSpan(3600 * 47 + 59), P.fmtSpan(3600 * 50), P.fmtSpan(-1)], ['1 分钟', '47 小时', '2 天', ''])

  // OrderedGate & AsyncGuard from api.js
  const gate = new API.OrderedGate()
  const s1 = gate.next(), s2 = gate.next()
  assert(gate.accept(s2) && !gate.accept(s1) && !gate.isFresh(s1))
  const ag = new API.AsyncGuard()
  const t1 = ag.ticket('desktop', 'ls'), t2 = ag.ticket('desktop', 'ls')
  assert(!ag.isCurrent(t1, 'desktop') && ag.isCurrent(t2, 'desktop'))
  ag.bumpGen()
  assert(!ag.isCurrent(t2, 'desktop'))

  const probes = V.covered.reduce((n, c) => n + c.probes.length, 0)
  eq([...differ, ...widenedDiffer], [], `${differ.length} toggle/covered and ${widenedDiffer.length} widened/narrowed disagreements (${V.toggle.length} toggle, ${probes} covered probes, ${V.widens.length} widens vectors)`)
  console.log('ok')
}

main().catch((err) => {
  console.error(err)
  process.exit(1)
})
