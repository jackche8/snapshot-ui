// 保险库页面（PVE）· 模板 A「三栏文件管理器」（ppwiki 决策 #14、#15；接口见 vault_web/contract.py）。
// 没有构建步骤；所有来自电脑的文字（文件名、路径、原因）只用 textContent 放进页面。
// 这个页面能做的改动只有三类：保存勾选（先 dry_run 再保存）、请求立即备份、添加电脑。
// 它没有删除时间点、解锁、缩短保留期的入口，后端也没有这样的地址。
'use strict'

// ======================================================================== 纯函数（tests/pve_page_logic.js 用 node 测）
const STATES = {
  ok: { label: '正常', icon: 'i-ok', tone: 'ok' },
  partial: { label: '部分异常', icon: 'i-bad', tone: 'stale' },
  failed: { label: '失败', icon: 'i-bad', tone: 'failed' },
  stale: { label: '超时', icon: 'i-late', tone: 'stale' },
  offline: { label: '离线', icon: 'i-plug', tone: '' },
  waiting: { label: '等待第一轮', icon: 'i-wait', tone: '' },
  empty: { label: '未勾选', icon: 'i-empty', tone: '' },
}
// 不认识的状态一律按「等待」显示，不会显示成「正常」
const stateInfo = (state) => STATES[state] || STATES.waiting

function fmtSize(n) {
  if (typeof n !== 'number' || !isFinite(n) || n < 0) return ''
  if (n < 1024) return `${n} B`
  const units = ['KB', 'MB', 'GB', 'TB']
  let v = n / 1024, i = 0
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++ }
  return `${v >= 100 ? Math.round(v) : v.toFixed(1).replace(/\.0$/, '')} ${units[i]}`
}
const fmtCount = (n) => (typeof n === 'number' && isFinite(n) ? String(Math.round(n)).replace(/\B(?=(\d{3})+(?!\d))/g, ',') : '')

// 接口里的时间是 ISO（UTC）；历史接口沿用 A 版，是秒数。页面一律按浏览器所在时区显示。
// 「今天」「昨天」按服务器时间（总览的 now）算，不按浏览器的时钟。
function toSec(t) {
  if (typeof t === 'number' && isFinite(t)) return t
  if (typeof t === 'string') { const ms = Date.parse(t); return isFinite(ms) ? ms / 1000 : null }
  return null
}
const pad = (n) => String(n).padStart(2, '0')
function fmtHm(t) {
  const s = toSec(t)
  if (s === null) return ''
  const d = new Date(s * 1000)
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`
}
// 「今天」「昨天」「12 月 11 日」「2025 年 1 月 2 日」；不知道服务器时间时写全日期
function fmtDay(t, now) {
  const s = toSec(t), ns = toSec(now)
  if (s === null) return ''
  const d = new Date(s * 1000)
  const md = `${d.getMonth() + 1} 月 ${d.getDate()} 日`
  if (ns === null) return `${d.getFullYear()} 年 ${md}`
  const n = new Date(ns * 1000)
  const day = (x) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime()
  const diff = Math.round((day(n) - day(d)) / 86400000)
  if (diff === 0) return '今天'
  if (diff === 1) return '昨天'
  if (diff === -1) return '明天'
  return d.getFullYear() === n.getFullYear() ? md : `${d.getFullYear()} 年 ${md}`
}
function fmtWhen(t, now) {
  const s = toSec(t)
  return s === null ? '' : `${fmtDay(s, now)} ${fmtHm(s)}`
}
// 一次性命令、加入码的有效期：按回答里的 expires 和服务器时间算，不写死时长
function expiryText(expires, now) {
  const t = toSec(expires), n = toSec(now)
  if (t === null) return ''
  if (n === null) return `${fmtWhen(t, null)} 失效`
  const left = t - n
  if (left <= 0) return '已经失效'
  const m = Math.ceil(left / 60)
  return `${m < 120 ? `${m} 分钟` : `${Math.round(left / 3600)} 小时`}内有效（${fmtWhen(t, n)} 失效）`
}

// 时间点的时间：报告里有就用报告的；没有就从名字里读（code-20261213T184000Z-xxxxxxxx 是 UTC）。
function snapSeconds(snap) {
  if (snap && typeof snap.time === 'number') return snap.time
  const m = /^code-(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z-/.exec((snap && snap.name) || '')
  return m ? Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6]) / 1000 : null
}
function snapLabel(snap, now) {
  const sec = snapSeconds(snap)
  const base = sec === null ? snap.name : fmtWhen(sec, now)
  return snap.complete === false ? `${base}（不完整）` : base
}

// 路径：页面内部一律用绝对路径；实时接口要的是相对根目录的路径（根目录本身是 ""）。
const joinPath = (dir, name) => (dir === '/' ? '' : dir) + '/' + name
const parentPath = (p) => { const i = p.lastIndexOf('/'); return i <= 0 ? '/' : p.slice(0, i) }
const baseName = (p) => p.slice(p.lastIndexOf('/') + 1) || '/'
const isUnder = (p, root) => p === root || p.startsWith(root === '/' ? '/' : root + '/')
const relOf = (root, abs) => (abs === root ? '' : abs.slice(root === '/' ? 1 : root.length + 1))
const absOf = (root, rel) => (rel ? joinPath(root, rel) : root)

// 面包屑从根目录开始，走不到它外面。
function crumbs(root, cwd) {
  const out = [{ label: root, path: root }]
  if (!isUnder(cwd, root) || cwd === root) return out
  let acc = root
  for (const part of relOf(root, cwd).split('/')) {
    acc = joinPath(acc, part)
    out.push({ label: part, path: acc })
  }
  return out
}

function apiUrl(path, params) {
  const q = Object.entries(params || {}).filter(([, v]) => v !== undefined && v !== null)
    .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(v)}`).join('&')
  return q ? `${path}?${q}` : path
}

// 添加电脑的四步各自的状态：done / now / bad / todo（沿用 a489992）。
function wizardSteps(join) {
  const order = ['new', 'hello', 'queued', 'ready', 'done']
  if (!join) return ['now', 'todo', 'todo', 'todo']
  const st = join.state
  if (st === 'failed' || st === 'expired') {
    const at = join.fingerprints && join.fingerprints.length ? (join.error === '已取消' ? 2 : 3) : 1
    return [0, 1, 2, 3].map((i) => (i < at ? 'done' : i === at ? 'bad' : 'todo'))
  }
  const pos = order.indexOf(st)
  const nowAt = pos <= 0 ? 1 : pos === 1 ? 2 : pos < 4 ? 3 : 4
  return [0, 1, 2, 3].map((i) => (i < nowAt ? 'done' : i === nowAt ? 'now' : 'todo'))
}

const IMAGE_EXT = /\.(png|jpe?g|gif|webp|bmp|ico|svg)$/i
const TEXT_EXT = /\.(md|txt|json|ya?ml|toml|ini|cfg|conf|log|csv|py|js|ts|jsx|tsx|sh|css|html?|rs|go|c|h|cpp|java|sql)$/i
function entryIcon(e) {
  if (e.type === 'dir') return e.unreadable ? 'i-lock' : 'i-folder'
  if (e.type === 'link') return 'i-link'
  if (IMAGE_EXT.test(e.name)) return 'i-image'
  if (TEXT_EXT.test(e.name)) return 'i-text'
  return 'i-file'
}

// ------------------------------------------------------------------------ 勾选（设计 §4.1、§4.3）
// 规范形：{globals, units:[{path, include: null | [顶层原名…], exclude: [相对原名…]}]}，目录名以 / 结尾，不转义。
// 页面按 §4.3 把一次点击改成新的规范形，规则逐条对应 system/code_vault_common.py 的 toggle_selection、covered
// （tests/pve_page_logic.js 用 tests/fixtures/selection_vectors.json 逐条比对）；是否接受仍由服务端判定（保存前先 dry_run）。
const isDirName = (n) => n.endsWith('/')
const relName = (rel, isDir) => rel + (isDir ? '/' : '')
const relUnder = (path, base) => (path.startsWith(base + '/') ? path.slice(base.length + 1) : null)
function cloneSel(sel) {
  const g = (sel && sel.globals) || {}
  return {
    globals: { exclude: [...(g.exclude || [])], keep_env: !!g.keep_env, respect_gitignore: !!g.respect_gitignore },
    units: ((sel && sel.units) || []).map((u) => ({ path: u.path, include: u.include ? [...u.include] : null, exclude: [...(u.exclude || [])] })),
  }
}
const unitOf = (units, path) => units.find((u) => u.path === path || relUnder(path, u.path) !== null) || null
// 一条排除是否作用到 rel：它本身或它所在的文件夹（rsync 不会进入被规则挡住的文件夹）；x/ 只匹配文件夹，x 文件和文件夹都匹配
function nameMatches(name, rel, isDir) {
  const body = name.replace(/\/+$/, '')
  if (rel === body) return isDir || !name.endsWith('/')
  return rel.startsWith(body + '/')
}
// include 的顶层原名严格区分类型（决策 #19）：文件夹 x/ 包含文件夹 x 和它里面的一切；文件 x 只包含文件 x
function includeMatches(name, rel, isDir) {
  if (name.endsWith('/')) return (rel === name.slice(0, -1) && isDir) || rel.startsWith(name)
  return rel === name && !isDir
}
// 这份勾选是否备份 path：在某个单元里、被 include 包含（include 模式时），并且没有被排除。
// 单元是文件夹：占了单元路径的文件不备份（rsync 拿到的是 <单元>/）
function covered(path, units, isDir) {
  const u = unitOf(units, path)
  if (!u) return false
  const rel = relUnder(path, u.path)
  if (rel === null) return isDir
  if (u.include !== null && !u.include.some((n) => includeMatches(n, rel, isDir))) return false
  return !u.exclude.some((n) => nameMatches(n, rel, isDir))
}
// 按规范形算出的三态（不知道电脑上的规则，所以没有 blocked；blocked 只来自实时列表）
function draftCheck(units, path, isDir) {
  const u = unitOf(units, path)
  if (!u) return units.some((x) => relUnder(x.path, path) !== null) ? 'partial' : 'none'
  const rel = relUnder(path, u.path)
  if (rel === null) return !isDir ? 'none' : u.include !== null || u.exclude.length ? 'partial' : 'all' // 占了单元路径的文件：不备份
  if (!covered(path, [u], isDir)) return 'none'
  if (isDir && u.exclude.some((n) => n.startsWith(rel + '/'))) return 'partial'
  return 'all'
}
// 这一项是不是单元（整个勾选的文件夹）：第一期只有单元有文件夹总量（决策 #23）；include 里的文件夹不统计
const isUnitDir = (units, path, isDir) => isDir && units.some((u) => u.path === path)
// 显示的三态：没有改动时以后端给的为准；页面上改过的，按改后的规范形算。
function shownCheck(entry, path, saved, draft) {
  if (entry && entry.check === 'blocked') return 'blocked'
  const isDir = !!entry && entry.type === 'dir'
  const before = draftCheck(saved.units, path, isDir), after = draftCheck(draft.units, path, isDir)
  return entry && entry.check && before === after ? entry.check : after
}
// 规范形里的列表按码点排序、不重复，单元按 path 排序（与 vault_web/contract.py 相同）：同一份勾选只有一种写法。
function cpCmp(a, b) {
  const A = Array.from(a), B = Array.from(b)
  for (let i = 0; i < A.length && i < B.length; i++) {
    const d = A[i].codePointAt(0) - B[i].codePointAt(0)
    if (d) return d
  }
  return A.length - B.length
}
const uniqSorted = (xs) => [...new Set(xs)].sort(cpCmp)
function canonSel(sel) {
  const s = cloneSel(sel)
  s.globals.exclude = uniqSorted(s.globals.exclude)
  for (const u of s.units) { if (u.include) u.include = uniqSorted(u.include); u.exclude = uniqSorted(u.exclude) }
  s.units.sort((a, b) => cpCmp(a.path, b.path))
  return s
}
const sameSel = (a, b) => JSON.stringify(canonSel(a)) === JSON.stringify(canonSel(b))
// 已保存的勾选和草稿之间实际改变的备份范围：两边出现过的每个单元、include 项和排除项，前后三态不同的列出来。
// 已经包含在上层「整个勾选」或「不再同步」里的不再单列；上层的部分勾选变化由下面列出的项说明时，上层也不列。
const RANK = { none: 0, partial: 1, all: 2 }
function selDiff(saved, draft) {
  const bounds = new Map()
  const note = (p, isDir) => { if (!bounds.has(p)) bounds.set(p, isDir) }
  for (const s of [saved, draft]) {
    for (const u of s.units) {
      note(u.path, true)
      for (const n of [...(u.include || []), ...u.exclude]) note(joinPath(u.path, n.replace(/\/$/, '')), isDirName(n))
    }
  }
  const rows = [...bounds].map(([path, isDir]) => ({ path, isDir, before: draftCheck(saved.units, path, isDir), after: draftCheck(draft.units, path, isDir) }))
    .filter((r) => r.before !== r.after)
  const inside = (r, a) => a.path !== r.path && isUnder(r.path, a.path)
  const kept = rows.filter((r) => !rows.some((a) => inside(r, a) && a.after !== 'partial'))
  return kept.filter((r) => !((r.before === 'partial' || r.after === 'partial') && kept.some((d) => inside(d, r))))
    .map((r) => ({ ...r, add: RANK[r.after] > RANK[r.before], label: diffLabel(r, saved) }))
    .sort((a, b) => cpCmp(a.path, b.path))
}
function diffLabel(r, saved) {
  if (r.after === 'none') return '不再同步'
  if (r.before === 'partial') return '全部勾选'
  if (r.before === 'all') return '部分不再同步'
  const u = unitOf(saved.units, r.path)
  const rel = u ? relUnder(r.path, u.path) : null
  const was = rel !== null && u.exclude.some((n) => nameMatches(n, rel, r.isDir))
  return (was ? '恢复同步' : '新增') + (r.after === 'partial' ? '一部分' : '')
}
// 试算之后的改动清单（决策 #20、#21，复审 N1）：PVE 给出的每一处扩大（widened）和不再备份（narrowed）是「备份范围的
// 变化」，标题按它计数；页面自己算出的同一路径、同一方向的那一行只用来给它更具体的说法（新增、恢复同步……）。
// 页面算出的其余行是「页面上的操作」（例如部分勾选的文件夹改成全部勾选），另外列出，不计数。哪里扩大、哪里缩小只看 PVE。
function changeLists(rows, dry) {
  if (!dry) return { places: rows, ops: [] }
  const place = (path, add, label) => rows.find((r) => r.add === add && r.path === path) || { path, add, label }
  const places = [...dry.widened.map((p) => place(p, true, '备份范围有扩大')), ...dry.narrowed.map((p) => place(p, false, '不再同步'))]
    .sort((a, b) => cpCmp(a.path, b.path))
  return { places, ops: rows.filter((r) => !places.includes(r)) }
}
function toggleSel(sel, root, path, isDir, on) {
  const r = toggleRaw(sel, root, path, isDir, on)
  return r.sel ? { sel: canonSel(r.sel) } : r
}
// 勾选（on）或取消勾选 path。取消本来就不备份的项、勾选已经备份的项：不变。
function toggleRaw(sel, root, path, isDir, on) {
  const s = cloneSel(sel)
  let units = s.units
  let u = unitOf(units, path)
  const rel = u ? relUnder(path, u.path) : null
  if (u && rel === null && !isDir) {
    // 占了单元路径的文件不备份（covered）：取消它不变；勾选它就是在父目录里勾选这个文件（单元一起并进父目录）
    if (!on) return { sel: s }
    u = null
  }
  if (on && u && rel === null) { // 单元本身：整个文件夹
    u.include = null; u.exclude = []
  } else if (on && u) {
    if (u.include !== null && !u.include.some((n) => includeMatches(n, rel, isDir))) {
      const k = rel.indexOf('/'), top = k < 0 ? rel : rel.slice(0, k)
      u.include.push(k >= 0 || isDir ? top + '/' : top) // 加入整个顶层项（adds_whole）
    }
    // 勾选未勾选的项或它里面的一项：删掉挡住它的那一条排除，整个恢复（restore_deletes）；部分勾选的文件夹：清掉里面的排除
    u.exclude = u.exclude.filter((n) => !(nameMatches(n, rel, isDir) || (isDir && n.startsWith(rel + '/'))))
  } else if (on && (path === root || relUnder(path, root) === null)) {
    return { error: 'invalid' }
  } else if (on && isDir) { // 新单元；下面原有的单元全部吸收（absorbs_excludes）
    units = units.filter((x) => relUnder(x.path, path) === null)
    units.push({ path, include: null, exclude: [] })
  } else if (on) { // 文件：父目录成为 include 模式的单元；原来的直接子单元并进来（merge_gitignore）
    const parent = parentPath(path)
    if (parent === root) return { error: 'root_level_file' }
    const below = units.filter((x) => relUnder(x.path, parent) !== null)
    if (below.some((x) => parentPath(x.path) !== parent || x.include !== null)) return { error: 'nested_unit' }
    units = units.filter((x) => relUnder(x.path, parent) === null)
    units.push({ path: parent, include: [...below.map((x) => baseName(x.path) + '/'), baseName(path)],
      exclude: below.flatMap((x) => x.exclude.map((n) => `${baseName(x.path)}/${n}`)) })
  } else if (!u) { // 部分勾选的上层：去掉下面所有单元
    units = units.filter((x) => relUnder(x.path, path) === null)
  } else if (rel === null) {
    units = units.filter((x) => x !== u)
  } else if (covered(path, [u], isDir)) {
    const top = (u.include || []).find((n) => n === relName(rel, isDir))
    if (top !== undefined) u.include = u.include.filter((n) => n !== top)
    else u.exclude.push(relName(rel, isDir))
    // 取消之后已经没有备份的文件夹 rel 时，它下面的排除一起去掉；同名文件夹还在备份时（文件 x 和文件夹 x/ 都包含，只取消了文件）保留
    if (!covered(path, [u], true)) u.exclude = u.exclude.filter((n) => n === rel + '/' || !n.startsWith(rel + '/'))
    if (u.include && !u.include.length) units = units.filter((x) => x !== u)
  }
  s.units = units
  return selectionError(s) || { sel: s }
}
// 服务端 canonical_selection 会拒绝、而点击能产生的情况，先在页面上拦下（错误码相同）
const GLOB = /[*?[\]{}]/, CONTROL = /[\u0000-\u001f\u007f]/
function selectionError(s) {
  if (!s.units.length) return { error: 'last_unit' }
  for (const u of s.units) {
    if (GLOB.test(u.path)) return { error: 'invalid', message: '路径里带 * ? [ ] { } 的文件夹不能单独勾选，请勾选不带这些字符的上层文件夹' }
    // 单元路径里不能有反斜杠（决策 #24）；单元里面的名字可以有，取消勾选照常写排除
    if (u.path.includes('\\')) return { error: 'invalid', message: '名字里有反斜杠（\\）的文件夹不能单独勾选，请勾选它的上一层文件夹' }
    if (CONTROL.test(u.path) || [...(u.include || []), ...u.exclude].some((n) => CONTROL.test(n))) {
      return { error: 'invalid', message: '名字里有控制字符，不能单独勾选，请勾选上层文件夹' }
    }
  }
  return null
}

// ------------------------------------------------------------------------ 显示（设计 §5 的调整）
// 文件夹的大小（决策 #23）：第一期只有单元（unit）有总量，显示上一轮统计，还没算出来时「下一轮统计」；
// 单元里面的文件夹（包括 include 的文件夹）一律「—」，不承诺以后统计；未勾选「—」。文件显示自己的大小。
// 是不是单元按草稿算（unit）：合并进别的单元的旧单元，列表里还带着上一轮的统计，也不再显示
const NO_TOTAL = '不单独统计：第一期只统计备份单元的总量'
function sizeCell(e, chk, unit) {
  if (e.type === 'file') return { text: fmtSize(e.size) }
  if (e.type === 'link') return { text: '链接' }
  if (e.type !== 'dir') return { text: '' }
  const st = unit ? e.stats : null
  const when = st ? `上一轮备份（${fmtHm(st.at)}）时统计` : ''
  const next = unit ? { text: '下一轮统计', title: '保存后，下一轮备份时统计', faint: true } : { text: '—', title: NO_TOTAL }
  if (chk === 'partial') return st ? { text: `已选部分 约 ${fmtSize(st.bytes)}`, short: `约 ${fmtSize(st.bytes)}`, title: `已选部分：${when}，只算已备份的部分` } : next
  if (chk === 'all') return st ? { text: `约 ${fmtSize(st.bytes)} · ${fmtCount(st.files)} 个文件`, short: `约 ${fmtSize(st.bytes)}`, title: when } : next
  if (chk === 'blocked') return { text: '—', title: '不会备份' }
  return { text: '—', title: '没有勾选' }
}
// 名字下面的一行说明
function entryNote(e, chk) {
  const ex = e.excluded, rule = ex && ex.rule ? ex.rule : ''
  if ((chk === 'all' || chk === 'partial') && ex && ex.by !== 'dir_rule') {
    return `${chk === 'all' ? '已勾选' : '已勾选一部分'}（会盖过${ex.by === 'gitignore' ? ' .gitignore 规则' : '内置规则'} ${rule}）`.replace(' ）', '）')
  }
  if (chk === 'blocked') {
    if (e.block_reason === 'root_level_file') return '根目录下的文件不能单独勾选，请勾选所在的文件夹'
    if (e.block_reason === 'gitignore') return `自动排除 · .gitignore 规则 ${rule}`.trim()
    return `自动排除 · ${rule || '内置规则'}`
  }
  if (e.unreadable) return '没有读取权限'
  if (e.sensitive) return '敏感文件：只显示信息，不预览内容'
  if (e.type === 'link') return `链接 → ${e.link_target || ''}`
  return ''
}
// 底栏：已选 N 项 · 约 X · Y 个文件（上一轮统计）+ M 项待统计
function footSummary(sel) {
  if (!sel || !sel.items) return '还没有选择任何内容'
  let t = `已选 ${sel.items} 项`
  if (typeof sel.bytes === 'number') t += ` · 约 ${fmtSize(sel.bytes)}`
  if (typeof sel.files === 'number') t += ` · ${fmtCount(sel.files)} 个文件`
  if (typeof sel.bytes === 'number' || typeof sel.files === 'number') t += '（上一轮统计）'
  if (sel.pending_items) t += ` + ${sel.pending_items} 项待统计`
  return t
}
// 保险库已用（含历史时间点）/ 配额
function usageInfo(u) {
  if (!u || typeof u.used !== 'number') return null
  const pct = typeof u.percent === 'number' ? `（${Math.round(u.percent)}%）` : ''
  const text = `保险库已用 ${fmtSize(u.used)}${typeof u.quota === 'number' ? ` / ${fmtSize(u.quota)}` : ''}${pct}`
  // 停止备份的阈值可以低于 100%（复审 N4）：不说「已满」，说达到停止阈值
  if (u.stopped) return { text, tone: 'failed', alert: '保险库空间达到停止阈值，已停止备份；已有的时间点不会被删除', short: '保险库空间达到停止阈值，已停止备份' }
  if (u.warn) {
    const alert = `保险库空间已用${typeof u.percent === 'number' ? ` ${Math.round(u.percent)}%` : '得较多'}，接近上限`
    return { text, tone: 'stale', alert, short: alert }
  }
  return { text, tone: '', alert: '', short: '' }
}
// dry_run 返回的提示：{code, path, affected}；path 是被勾选、恢复或加入的那一项，affected 是被吸收或合并的原单元
function noticeText(n) {
  if (!n || typeof n !== 'object') return ''
  const p = n.path, aff = (n.affected || []).join('、')
  switch (n.code) {
    case 'restore_deletes': return `重新勾选 ${p} 会恢复整个文件夹。停止同步期间在电脑上删掉的文件，也会从最新备份里删掉（以前的时间点仍然保留），可能出现「删除较多」的提醒。`
    case 'adds_whole': return `勾选里面的一项时，会加入整个 ${p}；保存后可以再取消不要的项。`
    case 'absorbs_excludes': return `勾选 ${p} 会备份它下面的全部内容，${aff} 里之前取消的项会恢复。`
    case 'merge_gitignore': return `${aff} 会并入 ${p}，${p} 的 .gitignore 规则也会作用到它们里面。`
    default: return ''
  }
}
// 页面自己在点击时就能看出来的（与后端同名错误码），用后端契约里的同一句话
const LOCAL_ERRORS = {
  root_level_file: '根目录下的单个文件暂不支持，请勾选所在的文件夹',
  last_unit: '至少保留一项',
  nested_unit: '请勾选上层文件夹',
  invalid: '根目录本身不能勾选，请勾选里面的文件夹',
}
// 频率和保留天数来自电脑报告的设置（总览里的 keep）；还没有报告时不写具体数字
function keepText(keep, short) {
  if (keep) {
    return short
      ? `取消勾选只是以后不再同步，已有备份照常保留（${keep.keep_all_days} 天全部，之后每天一份到 ${keep.keep_daily_days} 天）。`
      : `取消勾选只表示以后不再同步。已有的备份照常保留：最近 ${keep.keep_all_days} 天的时间点全部保留，之后每天一份，保留到 ${keep.keep_daily_days} 天。页面上不能删除备份。`
  }
  return short ? '取消勾选只是以后不再同步，已有备份按保留规则照常保留。'
    : '取消勾选只表示以后不再同步。已有的备份按这台电脑的保留规则照常保留，页面上不能删除备份。'
}
const historyKeep = (keep) => (keep ? `最近 ${keep.keep_all_days} 天的时间点全部保留，之后每天一份保留到 ${keep.keep_daily_days} 天` : '时间点按这台电脑的保留规则保留')
// 底栏悬停提示里的频率：总览的 keep 来自电脑上次的报告，电脑上的设置可能已经改了，只说是上次报告的（N7）；
// 页面上的文字不写具体频率
const reportedEvery = (keep) => (keep ? `上次报告的备份频率：每 ${keep.every_minutes} 分钟` : '')
// 保存过的勾选是否已经生效（pending_revision、applied_revision；第一期不预测时间）。没有保存过、或者 PVE 用不了
// 这份勾选（pending_revision 为空但还没生效，原因在提示条里）时不说
function appliedText(sel) {
  if (!sel || !sel.revision) return ''
  if (sel.pending_revision !== null && sel.pending_revision !== undefined) return '勾选在下一次成功备份时生效'
  return sel.applied_revision === sel.revision ? '勾选已生效' : ''
}
// 添加电脑完成时按 PVE 上的真实勾选说明（已经登记过的电脑重新接入时保留原来的勾选）
// 这台电脑可浏览的根目录：契约要求恰好一个；没有（或不止一个）时返回 null，页面显式报错，不退回到 /
const pcRoot = (c) => (c && Array.isArray(c.roots) && c.roots.length === 1 ? c.roots[0] : null)
// 实时列表里「已停止同步」的标注要问最新的时间点；问不全时（history_complete 为 false）列表照常，标注可能缺
const HISTORY_PARTIAL = '这一层的「已停止同步」标注不完整，有些项可能没有标出来。'
// 文件夹太大、只列出了一部分：数量取自回答本身（实时浏览上限 20,000，历史列表上限 5,000，各自不同）
const truncatedText = (live, listed) => (live
  ? `这个文件夹超过 ${fmtCount(listed)} 项，只列出按名称排序的前 ${fmtCount(listed)} 项。`
  : `这个文件夹在这个时间点里超过 ${fmtCount(listed)} 项，只列出按名称排序的前 ${fmtCount(listed)} 项。`)
function joinedInfo(c) {
  if (!c) return { text: '正在读取这台电脑在 PVE 上的勾选…', items: null }
  const items = (c.selection && c.selection.items) || 0
  return items ? { text: `PVE 上已经保存了这台电脑的勾选：${items} 项，按原来的勾选继续备份`, items }
    : { text: '还没有勾选任何内容，什么都不会备份', items: 0 }
}
// 异步读回来的预览、版本还属不属于现在看着的那一项：电脑、打开版本号（gen）、路径、实时或哪个时间点都要相同
const sameView = (a, b) => a.pc === b.pc && a.gen === b.gen && a.path === b.path && a.live === b.live && (a.live || a.snap === b.snap)

if (typeof module !== 'undefined' && module.exports) {
  module.exports = { stateInfo, fmtSize, fmtCount, toSec, fmtHm, fmtDay, fmtWhen, snapSeconds, snapLabel, joinPath, parentPath,
    baseName, isUnder, relOf, absOf, crumbs, apiUrl, wizardSteps, entryIcon, cloneSel, canonSel, sameSel, cpCmp, covered, draftCheck,
    isUnitDir, shownCheck, toggleSel, selDiff, changeLists, sizeCell, entryNote, footSummary, usageInfo, noticeText, LOCAL_ERRORS,
    keepText, historyKeep, reportedEvery, appliedText, joinedInfo, sameView, expiryText, pcRoot, truncatedText, HISTORY_PARTIAL }
}

// ======================================================================== 页面
if (typeof document !== 'undefined') (() => {
  const $app = document.getElementById('app'), $layer = document.getElementById('layer'), $toast = document.getElementById('toast')
  const SVG = 'http://www.w3.org/2000/svg'
  const S = {
    started: false, computers: [], pc: null, live: true, snaps: [], snapsError: null, snap: null, cwd: null, file: null, preview: null,
    versions: null, lists: new Map(), sel: null, selError: null, draft: null, freeze: null, exp: new Set(), mview: 'list', join: null,
    serverNow: null, seenAt: 0, sensitive: new Set(),
    // submitted：已经交给 PVE、还没等到结果的正式保存，每台电脑一份：电脑名 → {root, base, sel, id}（见 doSave、settle）
    submitted: new Map(),
    // root：打开这台电脑时它的根目录（总览更新后根目录变了就重新打开）；gen：每次打开加一（请求令牌，见 ticket）
    root: null, gen: 0,
    // reading：正在读勾选，期间不能改勾选、撤销或保存；moved：总览里 PVE 保存的修订号比页面的基线新 {rev, tried}
    reading: false, moved: null,
  }
  // 请求令牌：发出时记下电脑、打开版本号（gen，每次 openPc 加一）、根目录和页面基线修订号（S.sel.revision）；目录列表、
  // 预览和版本还按目标（target：某个文件夹的列表、'preview'、'versions'）带一个递增序号。回答（包括出错）时电脑和 gen
  // 对得上、并且是这个目标最新的一次请求才采用：电脑重新打开后、或者同一目标又发了新请求后，旧的回答一律不用。
  // 目录列表按发出时的根目录、基线修订号和已生效的修订号盖戳，戳和现在不一样的列表当作没有（fresh、listOf）
  const latest = new Map()  // target → 最新一次请求的序号
  const baseRev = () => (S.sel ? S.sel.revision : null)
  // 已经生效的那一版勾选（总览给的 applied_revision，一轮备份按新勾选跑完后才变）
  const appliedRev = () => { const c = S.computers.find((x) => x.name === S.pc); return c ? c.selection.applied_revision : null }
  function ticket(target) {
    const t = { pc: S.pc, gen: S.gen, root: S.root, rev: baseRev(), applied: appliedRev(), target, n: 0 }
    if (target) { t.n = (latest.get(target) || 0) + 1; latest.set(target, t.n) }
    return t
  }
  const current = (t) => t.pc === S.pc && t.gen === S.gen && (!t.target || latest.get(t.target) === t.n)
  // 服务器时间：总览给的 now，加上从那以后过去的时间
  const nowSec = () => (S.serverNow === null ? null : S.serverNow + (Date.now() / 1000 - S.seenAt))
  const when = (t) => fmtWhen(t, nowSec())
  const snapText = (snap) => snapLabel(snap, nowSec())

  // ---------- 小工具 ----------
  function icon(name, cls) {
    const svg = document.createElementNS(SVG, 'svg'), use = document.createElementNS(SVG, 'use')
    svg.setAttribute('class', 'i' + (cls ? ' ' + cls : ''))
    svg.setAttribute('aria-hidden', 'true')
    use.setAttribute('href', '#' + name)
    svg.appendChild(use)
    return svg
  }
  // h('div', {class: 'x', onclick: fn}, child, '文字', …)：文字一律作为文本节点。
  function h(tag, attrs, ...kids) {
    const el = document.createElement(tag)
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === false || v === null || v === undefined) continue
      if (k.startsWith('on')) el.addEventListener(k.slice(2), v)
      else if (k === 'class') el.className = v
      else if (k === 'key') el.dataset.key = v
      else if (v === true) el.setAttribute(k, '')
      else el.setAttribute(k, v)
    }
    for (const kid of kids.flat(Infinity)) {
      if (kid === null || kid === undefined || kid === false) continue
      el.appendChild(typeof kid === 'string' || typeof kid === 'number' ? document.createTextNode(String(kid)) : kid)
    }
    return el
  }
  const btn = (cls, ic, label, onclick, extra) => h('button', { type: 'button', class: 'btn ' + (cls || ''), onclick, title: label, ...(extra || {}) },
    ic ? icon(ic) : null, label ? h('span', { class: 'lbl' }, label) : null)
  const icoBtn = (ic, title, onclick, extra) => h('button', { type: 'button', class: 'btn ico', title, 'aria-label': title, onclick, ...(extra || {}) }, icon(ic))
  const blank = (ic, title, text, ...more) => h('div', { class: 'blank' }, icon(ic, 'big'), h('b', null, title), text ? h('p', null, text) : null, ...more)

  function toast(text, bad) {
    const el = h('div', { class: bad ? 'bad' : '' }, text)
    $toast.appendChild(el)
    setTimeout(() => el.remove(), bad ? 7000 : 3500)
  }

  // ---------- 请求 ----------
  class ApiError extends Error {
    constructor(status, code, message, requestId) { super(message); this.status = status; this.code = code; this.requestId = requestId || null }
  }
  // 每个请求最多等 50 秒（页面服务等宿主机最多 43 秒，common 的 LIVE_WEB_SECONDS）：超时按失败处理，调用的地方照常
  // 放开读取锁、留着草稿、给重试（N14）。下载和图片走浏览器自己的链接，不经过这里
  const API_TIMEOUT_MS = 50000
  async function api(method, path, body) {
    const stop = new AbortController(), timer = setTimeout(() => stop.abort(), API_TIMEOUT_MS)
    let resp = null, data = null
    try {
      resp = await fetch(path, {
        method, credentials: 'same-origin', cache: 'no-store', signal: stop.signal,
        headers: { 'X-Requested-With': 'vault-web', ...(body ? { 'Content-Type': 'application/json' } : {}) },
        body: body ? JSON.stringify(body) : undefined,
      })
      try { data = await resp.json() } catch (_) { /* 不是 JSON */ }
    } catch (_) { /* 连不上，或者超时 */ }
    clearTimeout(timer)
    if (stop.signal.aborted) throw new ApiError(0, 'timeout', '保险库页面的服务 50 秒内没有回答，请稍后再试')
    if (!resp) throw new ApiError(0, 'network', '连不上保险库页面的服务')
    const err = data && data.error
    const code = err && typeof err === 'object' ? err.code : null
    const message = err && typeof err === 'object' ? err.message : typeof err === 'string' ? err : `请求失败（${resp.status}）`
    if (resp.status === 401 && path !== '/api/login') { showLogin(); throw new ApiError(401, 'unauthorized', message) }
    if (!resp.ok || resp.status === 202) throw new ApiError(resp.status, code, message, data && data.request_id)
    return data || {}
  }
  const get = (path, params) => api('GET', apiUrl(path, params))
  const post = (path, body) => api('POST', path, body || {})

  // ---------- 数据 ----------
  const comp = () => S.computers.find((c) => c.name === S.pc) || null
  const rootOf = pcRoot
  const keyOf = (path) => `${S.pc}\n${S.live ? 'live' : S.snap}\n${path}`
  // 列表里每一项的三态（check）是 PVE 按某个根目录、某一版勾选算出来的，「已停止同步」的标注按已经生效的那一版：
  // 只用戳和现在的根目录、基线修订号、已生效的修订号都一致的列表，其余的当作没有（不显示、不拿它的三态），看得见时重读（refresh）
  const fresh = (L) => !!L && L.stamp.root === S.root && L.stamp.rev === baseRev() && L.stamp.applied === appliedRev()
  const listOf = (path) => { const L = S.lists.get(keyOf(path)); return fresh(L) ? L : null }
  const savedSel = () => (S.sel ? S.sel.selection : { units: [] })
  const draftSel = () => S.draft || savedSel()
  const editable = () => !!(S.sel && S.draft)
  // 勾选暂时不能改的原因：正在保存（冻结的那份不能再变），或者正在读勾选（读完再放开）
  const busy = () => (S.freeze ? '正在保存勾选，请稍等' : S.reading ? '正在读取勾选，请稍等' : '')
  const offline = () => { const c = comp(); return !!c && !c.online }
  const showChecks = () => editable() && (S.live || offline())
  const dirty = () => editable() && !sameSel(savedSel(), S.draft)
  const pending = () => (dirty() ? selDiff(savedSel(), S.draft) : [])
  const sensKey = (pc, path) => `${pc}\n${path}`
  const entryAt = (path) => { const L = listOf(parentPath(path)); return L && L.entries ? L.entries.find((e) => e.name === baseName(path)) || null : null }

  function applyOverview(data) {
    const applied = appliedRev()
    S.computers = data.computers || []
    S.serverNow = toSec(data.now); S.seenAt = Date.now() / 1000
    const c = comp()
    // 电脑不见了，或者根目录变了（第一轮之后从不知道变成知道，或者反过来）：按打开电脑的流程重来，旧的目录、勾选、
    // 时间点、浏览结果和进行中的保存都不再用；手机留在原来那一屏
    if (S.pc && !c) { openPc(null, 'list', `未保存：PVE 上已经没有 ${S.pc} 这台电脑`); return }
    if (c && rootOf(c) !== S.root) { openPc(c.name, S.mview === 'list' ? 'list' : 'files', '未保存：PVE 上这台电脑的根目录变了，页面已经重新读取'); return }
    if (c && !c.online && S.live) goHistory('电脑离线，已切到最近的时间点')
    if (c) {
      noteBase(c)
      if (appliedRev() !== applied) refresh()  // 生效的那一版变了：列表的戳旧了，看得见的重读
      settle()                                 // 等着结果的保存再问一次
    }
    render()
  }
  // 总览：每次请求带一个自增序号，比已经采用的旧的回答（成功或失败）直接丢掉，不会再触发重新打开电脑（U3②）。
  // quiet：读不到时不提示，把错误交给调用的地方（正式保存前的复核）
  let ovSent = 0, ovTaken = 0
  async function loadOverview(quiet) {
    const n = ++ovSent
    try {
      const data = await get('/api/overview')
      if (n < ovTaken) return
      ovTaken = n
      applyOverview(data)
    } catch (e) {
      if (n < ovTaken) return
      if (quiet) throw e
      if (e.status !== 401) toast(e.message, true)
    }
  }
  // 读勾选：打开电脑、冲突后「重新载入勾选」、待确认时「刷新」、PVE 上的修订号变了（followBase）、问到一次提交已经保存
  // （settle）、正式保存没等到回答（doSave）都走这里，同一时间只有一个。读的时候不能改勾选、撤销或保存（busy）；读不到时
  // 草稿和按钮保持读之前的样子。why：open / reload / recheck / follow / settled / unanswered，只影响提示
  async function readSelection(why) {
    if (S.reading) return
    const t = ticket()
    S.reading = true; render()
    let data
    try {
      data = await get('/api/selection', { source: t.pc })
    } catch (e) {
      if (!current(t)) return
      S.reading = false
      if (e.status !== 401) { if (S.sel) toast(`读不到勾选：${e.message}`, true); else S.selError = e.message }
      render()
      return
    }
    if (!current(t)) return
    S.reading = false
    const before = S.sel
    let sub = S.submitted.get(t.pc) || null
    if (sub && sub.root !== t.root) {  // 待确认的提交属于原来的根目录：不再等它，也不拿它当现在这个根目录的草稿（V3）
      S.submitted.delete(t.pc); sub = null
      toast('这台电脑的根目录变了，之前提交的勾选不再等待确认，页面按 PVE 上现在的勾选显示')
    }
    S.sel = data; S.selError = null
    if (sub && data.revision === sub.base) {
      // PVE 上还是提交时的那一版（重新打开电脑后也一样）：草稿是提交的那份，这次提交的结果下面问 PVE（settle）
      S.draft = cloneSel(sub.sel)
    } else {
      S.draft = cloneSel(data.selection)
      if (sub) { S.submitted.delete(t.pc); toast(sameSel(data.selection, sub.sel) ? '已保存' : 'PVE 上的勾选和提交的不一样，页面按 PVE 上的显示') }
      else if (why === 'follow') toast('PVE 上的勾选已更新，页面已经重新读取')
    }
    if (before && before.revision !== data.revision) {  // 换了一版勾选：所有列表的戳都旧了，看得见的马上重读
      refresh()
      if (why !== 'follow') loadOverview()
    }
    noteBase(comp())  // 和已经采用的总览再核对一次：总览先到、勾选后到时，总览里更新的修订号不会漏掉（N16）
    render()
    if (why !== 'settled') settle(why === 'recheck')
  }
  // 已经交给 PVE、还没等到结果的保存：凭提交时 PVE 给的编号问这次提交的结果（GET /api/selection/result），同一次提交
  // 同一时间只问一次。只在页面还等着它的时候问（submitted：打开着这台电脑、勾选还是提交时的那一版、草稿还是提交的那份）：
  // 每次读到的勾选还是原来那一版（readSelection）、每次采用总览（applyOverview）之后。回答 200 就是这次提交确定的状态：
  // 还在排队就继续等；保存了就读 PVE 上的勾选（readSelection 照常核对、提示）；被拒绝、或者 PVE 上没有它的记录，
  // 就不再等：草稿留着，当作没保存的改动，并说明原因。问不到（别的状态码、没有回答）不算结果，继续等。
  // 读勾选的时候不问、问到的也不用：读完会再问一次，草稿只由读到的勾选和那时还在的提交记录决定。
  // manual：用户点的「刷新」，还在排队、问不到时也说一声
  let settling = null
  async function settle(manual) {
    const sub = submitted()
    if (!sub || settling === sub || S.reading) return
    const t = ticket()
    settling = sub
    let res = null, err = null
    try { res = await get('/api/selection/result', { id: sub.id }) } catch (e) { err = e }
    if (settling === sub) settling = null
    if (!current(t) || submitted() !== sub || S.reading) return  // 换了电脑、重新打开过、勾选又改了、这次提交已经有了结论，或者正在读勾选
    if (err) { if (manual && err.status !== 401) toast(`问不到这次提交的结果：${err.message}`, true); return }
    if (res.state === 'pending') { if (manual) toast('PVE 还没有处理完，请稍后再刷新'); return }
    if (res.state === 'saved') { readSelection('settled'); return }
    S.submitted.delete(t.pc)
    render()
    if (res.state === 'refused') saveRefused(res.refused)
    else toast('未保存：PVE 上没有这次提交的记录，请核对勾选后重新保存', true)
  }
  // PVE 上保存的勾选比页面的基线新（总览里的修订号更大，U2）。没有本地改动（草稿就是基线，或者是在等确认的那份提交）
  // 时重新读勾选，每个新修订号自动读一次；读不到、或者有本地改动时，提示条里说明并给「重新载入勾选」，草稿留着
  // （保存时 PVE 按修订号核对，会提示冲突）
  const baseMoved = () => !!(S.moved && S.sel && S.moved.rev > S.sel.revision)
  function noteBase(c) {
    const rev = c.selection.revision
    if (!S.sel || rev <= S.sel.revision) S.moved = null
    else if (!S.moved || S.moved.rev !== rev) S.moved = { rev, tried: false }
    followBase()
  }
  function followBase() {
    if (!baseMoved() || S.moved.tried || S.reading || S.freeze || (dirty() && !submitted())) return
    S.moved.tried = true
    readSelection('follow')
  }
  // 读不到时间点时记下错误（页面显示错误和重试），不当成「还没有时间点」
  async function loadSnaps() {
    const t = ticket()
    try {
      const data = await get('/api/snapshots', { source: t.pc })
      if (current(t)) { S.snaps = data.snapshots || []; S.snapsError = null }
    } catch (e) {
      if (current(t) && e.status !== 401) { S.snaps = []; S.snapsError = e }
    }
  }
  async function retrySnaps() {
    const t = ticket()
    S.snapsError = null; render()
    await loadSnaps()
    if (!current(t)) return
    if (!S.live && !S.snapsError) { S.snap = S.snap || (S.snaps.length ? S.snaps[0].name : null); refresh() }
    render()
  }

  // 有没保存的改动时先问一句，免得切走就丢了
  function selectPc(name) {
    if (name === S.pc && S.sel) { S.mview = 'files'; render(); return }
    if (S.freeze) { toast('正在保存勾选，请稍等', true); return }
    if (name !== S.pc && dirty() && !submitted()) {
      const n = pending().length
      const close = dialog('还有没保存的改动', 'i-info', h('div', null,
        h('p', null, `${S.pc} 上有 ${n || 1} 处勾选改动还没保存。切换到 ${name} 会丢掉这些改动。`)),
      [btn('', null, '返回', () => close(), { key: 'dlg:back' }), btn('warn', 'i-x', `丢掉改动，切换到 ${name}`, () => { close(); openPc(name) }, { key: 'dlg:discard' })])
      return
    }
    openPc(name)
  }
  // 打开电脑（name 为 null：电脑从总览里消失了）。打开版本号加一，之前发出的请求都不再采用；进行中的保存流程作废（dropSave）。
  // view：打开后显示哪一屏（手机）；总览让页面重新打开时留在原来那一屏（N10）。why：作废进行中的保存时告诉用户的话
  async function openPc(name, view = 'files', why) {
    dropSave(why)
    S.pc = name
    S.gen++
    const c = comp(), t = ticket()
    S.root = S.cwd = rootOf(c); S.file = null; S.preview = null; S.versions = null; S.mview = view
    S.exp = new Set(S.cwd ? [S.cwd] : []); S.lists.clear(); S.sel = null; S.selError = null; S.draft = null
    S.reading = false; S.moved = null  // 待确认的提交（S.submitted 里这台电脑的那份）留着：同一个根目录、还是提交时的修订号就继续等（U2），根目录变了 readSelection 作废它（V3）
    S.snaps = []; S.snapsError = null; S.snap = null
    if (!S.cwd) { render(); return }
    S.live = !!c.online
    render()
    await Promise.all([readSelection('open'), loadSnaps()])
    if (!current(t)) return
    if (!S.live) S.snap = S.snaps.length ? S.snaps[0].name : null
    showDir(S.cwd)
  }

  function goHistory(why) {
    S.live = false
    S.snap = S.snap || (S.snaps.length ? S.snaps[0].name : null)
    if (why) toast(why)
    if (!S.snap) closeFile()  // 没有时间点：不请求历史预览，清掉实时的预览，文件区显示「还没有时间点」（N12）
    refresh()
    if (S.file) openFile(S.file); else render()
  }

  // 页面上看得见的文件夹（当前文件夹，和目录树里展开着的、上层都展开着的）里，还没有或者戳旧了的列表重新读。
  // 正在读的那份已经带着新戳，不会重复请求
  function refresh() {
    const c = comp()
    if (!c || !S.cwd) return
    const root = rootOf(c)
    const shown = (p) => { for (let q = p; q !== root; q = parentPath(q)) { if (q === '/' || !S.exp.has(parentPath(q))) return false } return true }
    const want = [S.cwd, ...[...S.exp].filter((p) => p !== S.cwd && isUnder(p, root) && shown(p))]
    for (const p of want) if (!listOf(p)) load(p)
  }

  // 用户打开一个文件夹：手机切到文件页。页面自己重新打开电脑时用 showDir，手机留在原来那一屏（N10）
  function openDir(path) { S.mview = 'files'; showDir(path) }
  function showDir(path) {
    S.cwd = path; S.file = null; S.preview = null; S.versions = null
    for (let p = path; ; p = parentPath(p)) { S.exp.add(p); if (p === rootOf(comp()) || p === '/') break }
    load(path)
  }
  function closeFile() { S.file = null; S.preview = null; S.versions = null; if (S.mview === 'preview') S.mview = 'files' }

  // 读一个文件夹（more：接着读下一页）。令牌的目标是这个文件夹在这个视图里的列表：同一列表只采用最新一次请求的回答。
  // 列表带着发出时的戳；戳旧了的不能接着读下一页，从头读
  async function load(path, more) {
    const c = comp()
    if (!c || (!S.live && !S.snap)) { render(); return }
    const key = keyOf(path), live = S.live, old = listOf(path), t = ticket(key), stamp = { root: t.root, rev: t.rev, applied: t.applied }
    if (!old) more = false
    S.lists.set(key, { ...(old && !old.error ? old : { entries: null }), stamp, loading: !more, more: !!more, error: null })
    render()
    let next
    try {
      if (live) {
        const data = await get('/api/live/ls', { source: c.name, root: '0', path: relOf(rootOf(c), path), cursor: more ? old.next : undefined })
        for (const e of data.entries) if (e.sensitive) S.sensitive.add(sensKey(c.name, joinPath(path, e.name)))
        next = { live: true, entries: (more && old.entries ? old.entries : []).concat(data.entries), next: data.next_cursor, total: data.total, tooMany: data.too_many,
          histPartial: !!(more && old.histPartial) || data.history_complete !== true }
      } else {
        const data = await get('/api/ls', { source: c.name, snap: S.snap, path })
        for (const e of data.entries) if (e.sensitive) S.sensitive.add(sensKey(c.name, joinPath(path, e.name)))
        next = { entries: data.entries, next: null, total: data.entries.length, tooMany: !!data.truncated }
      }
    } catch (e) {
      if (e.status === 401 || !current(t)) return
      if (live && e.code === 'offline') {
        c.online = false
        S.lists.delete(key)
        goHistory('电脑离线，已切到最近的时间点')
        return
      }
      next = { entries: null, error: e }
    }
    if (!current(t)) return  // 换了电脑、这台电脑重新打开过，或者这个列表后来又读过：这份回答不再用
    S.lists.set(key, { ...next, stamp, loading: false, more: false })
    render()
  }

  // 敏感文件（.env 一类）：实时列表和历史列表都由服务端标出（sensitive），页面不自己判断名字。
  // 在历史里只显示信息，不请求预览、不取版本、不经浏览器下载；服务端万一答 kind=sensitive 也一样处理
  const isSensitive = (path) => S.sensitive.has(sensKey(S.pc, path))
  // 预览和版本：令牌（目标 'preview'、'versions'：只采用最新一次请求的回答，N13），并且还是现在看着的那一项（sameView）
  const view = () => ({ pc: S.pc, gen: S.gen, path: S.file, live: S.live, snap: S.snap })
  async function openFile(path) {
    const c = comp()
    S.file = path; S.preview = null; S.versions = null; S.mview = 'preview'
    const asked = view(), t = ticket('preview')
    const same = () => current(t) && sameView(asked, view())
    if (!asked.live && isSensitive(path)) {
      const e = entryAt(path)
      S.preview = { kind: 'sensitive', size: e ? e.size : null, mtime: e ? e.mtime : null }
      render()
      return
    }
    render()
    try {
      if (asked.live) {
        const data = await get('/api/live/preview', { source: c.name, root: '0', path: relOf(rootOf(c), path) })
        if (data.kind === 'sensitive') S.sensitive.add(sensKey(c.name, path))
        if (same()) S.preview = { live: true, ...data }
      } else {
        const data = await get('/api/preview', { source: c.name, snap: asked.snap, path })
        if (data.kind === 'sensitive') S.sensitive.add(sensKey(c.name, path))
        if (same()) { S.preview = data; if (data.kind !== 'sensitive') loadVersions() }
      }
    } catch (e) {
      if (e.status === 401 || !same()) return
      if (asked.live && e.code === 'offline') { c.online = false; goHistory('电脑离线，已切到最近的时间点'); return }
      S.preview = { error: e }
    }
    render()
  }
  // 读不到版本时显示错误和重试，不当成「没有版本」
  async function loadVersions() {
    const asked = view(), t = ticket('versions'), c = comp()
    const same = () => current(t) && sameView(asked, view())
    S.versions = null
    try {
      const v = await get('/api/versions', { source: c.name, path: asked.path })
      if (same()) S.versions = v.versions || []
    } catch (e) {
      if (e.status === 401 || !same()) return
      S.versions = { error: e }
    }
    render()
  }

  function setView(v) {
    if (v === 'live') { if (offline()) return; S.live = true } else { S.live = false; S.snap = v }
    refresh()
    if (S.file) openFile(S.file); else render()
  }

  // ---------- 勾选 ----------
  // 草稿和已保存的勾选的差别只按两份规范形算（selDiff），不记点击；离线时只接受缩小备份范围的改动。
  function toggle(path, isDir, on) {
    if (!editable() || busy()) return
    const r = toggleSel(S.draft, rootOf(comp()), path, isDir, on)
    if (r.error) { toast(r.message || LOCAL_ERRORS[r.error] || r.error, true); render(); return }
    // 离线时只接受取消勾选：取消勾选从不扩大备份范围（selection_vectors 的 toggle 向量核对过），保存时再以试算的 widens 为准
    if (!S.live && offline() && on) { toast('电脑离线，暂时只能取消勾选', true); render(); return }
    S.draft = r.sel
    followBase()  // 改回了基线、而 PVE 上已经有新的一版：没有本地改动了，读 PVE 上的
    render()
  }
  function undo() { if (busy()) return; S.draft = cloneSel(savedSel()); followBase(); render() }

  // 保存：先冻结要提交的勾选和改动清单（保存流程 S.freeze）；试算、确认清单、正式保存都用这一份，期间不能再改。
  // 勾选以 PVE 的回答为准（selection 是 canonical_selection 的结果）：试算答回来的和草稿不同时，
  // 按 PVE 整理后的勾选再试算一次、列出整理后的改动，请用户确认后才保存。
  // 是否扩大备份范围只看最后一次试算的 widens / widened（决策 #20、#21，服务端判断）：扩大时在线一律先确认、
  // 列出每一处扩大；电脑离线时一律不保存。PVE 给出的变化和页面自己的清单对不上时（多出位置或多出操作），也先确认。
  // 正式提交前一律复核（submitCheck）：要提交的就是最后一次试算的请求体；电脑现在是否在线重新读总览。
  // 流程绑定（U4）：第一次冻结时记下电脑和打开版本号（flow.t），试算、再次试算、确认和正式提交每一步都核对（alive）；
  // 电脑重新打开时 openPc 废弃整个流程、关掉确认框（dropSave）
  const alive = (flow) => S.freeze === flow && current(flow.t)
  async function save() {
    const c = comp()
    if (!c || !dirty() || busy() || submitted()) return
    const flow = S.freeze = { t: ticket(), saved: cloneSel(savedSel()), rows: selDiff(savedSel(), S.draft),
      body: { source: c.name, base_revision: S.sel.revision, selection: canonSel(S.draft) } }
    render()
    let dry
    try {
      dry = await dryRun(flow)
      if (!alive(flow)) return
      const got = canonSel(dry.selection)
      if (!sameSel(got, flow.body.selection)) {
        if (sameSel(got, flow.saved)) {
          S.freeze = null; S.draft = cloneSel(flow.saved); render()
          toast('PVE 整理后的勾选和已保存的一样，没有要保存的改动')
          return
        }
        Object.assign(flow, { tidied: true, rows: selDiff(flow.saved, got), body: { ...flow.body, selection: got } })
        render()
        dry = await dryRun(flow)
        if (!alive(flow)) return
        if (!sameSel(dry.selection, got)) throw { message: 'PVE 整理勾选的结果前后不一致，请刷新页面后再试' }
      }
    } catch (e) {
      if (!alive(flow)) return
      S.freeze = null; render()
      if (e.status !== 401) saveRefused(e)
      return
    }
    if (offline() && widens(flow)) { S.freeze = null; render(); offlineRefused('电脑离线，这次改动暂时不能保存', flow); return }
    const { places, ops } = lists(flow)
    if (flow.tidied || (dry.notices || []).length || widens(flow) || ops.length || places.some((r) => !flow.rows.includes(r))) {
      confirmSave(c, flow, dry.notices || [])
    } else doSave(c, flow)
  }
  // 试算一次，并记下这次试算的请求体和回答：正式保存只发这一份（去掉 dry_run），扩大与否也只看这一次的 widens / widened
  async function dryRun(flow) {
    const body = { ...flow.body, dry_run: true }
    const res = await post('/api/selection', body)
    flow.dry = { body: JSON.stringify(body), res }
    return res
  }
  const widens = (flow) => !!flow.dry && flow.dry.res.widens !== false
  const lists = (flow) => changeLists(flow.rows, flow.dry && flow.dry.res)
  // 电脑重新打开（或者从总览里消失）：进行中的保存流程作废，确认框关掉（U4）。已经发出的正式保存照常等结果、照实提示
  function dropSave(why) {
    const flow = S.freeze
    if (!flow) return
    S.freeze = null
    if (flow.close) flow.close()
    if (!flow.posted && why) toast(why, true)
  }
  // 正式提交前的复核；不通过时返回要告诉用户的话（一个函数），通过时返回 null。电脑不见了、根目录变了时，
  // 读总览本身会让 openPc 废弃这次保存（doSave 接着用 alive 核对）
  async function submitCheck(flow) {
    if (!flow.dry || flow.dry.body !== JSON.stringify({ ...flow.body, dry_run: true })) {
      return () => toast('未保存：要提交的勾选和最后一次试算的不一样，请重新保存', true)
    }
    try {
      await loadOverview(true)
    } catch (e) {
      return e.status === 401 ? () => {} : () => toast(`未保存：读不到电脑现在的状态（${e.message}），请稍后再试`, true)
    }
    const pc = comp()
    if (pc && !pc.online && widens(flow)) return () => offlineRefused('电脑已经离线，这次改动暂时不能保存', flow)
    return null
  }
  async function doSave(c, flow) {
    if (!alive(flow)) return
    flow.sending = true; render()
    const refused = await submitCheck(flow)
    if (!alive(flow)) return
    if (refused) { S.freeze = null; render(); refused(); return }
    flow.posted = true
    try {
      const res = await post('/api/selection', flow.body)
      const sel = canonSel(res.selection)
      if (alive(flow)) {
        S.sel = { ...S.sel, revision: res.revision, selection: sel }
        S.draft = cloneSel(sel)
        S.submitted.delete(c.name)
        refresh()  // 新的一版勾选：列表的戳都旧了
      }
      // 第一期不预测生效时间：只说下一次成功的备份按它来
      toast(sameSel(sel, flow.body.selection) ? '已保存，下一次成功备份时生效'
        : '已保存，下一次成功备份时生效。PVE 整理后的勾选和提交的不完全一样，页面按 PVE 保存的显示')
      loadOverview()
    } catch (e) {
      const sent = canonSel(flow.body.selection)
      if (e.code === 'accepted_pending') {
        // 正式保存已经交给 PVE，只是没等到结果（N5）：不说「未保存」。记下这次提交（根目录、基准修订号、实际提交的
        // 规范形——PVE 整理过时是整理后的那份——和 PVE 给这次提交的编号），草稿换成提交的那份，标成已提交；
        // 结果凭编号问 PVE（settle），读到 PVE 上的新一版时以它为准（readSelection）
        if (alive(flow)) {
          S.submitted.set(c.name, { root: flow.t.root, base: flow.body.base_revision, sel: sent, id: e.requestId })
          S.draft = cloneSel(sent)
        }
        toast(e.message)
        loadOverview()
      } else if (e.status === 0) {
        // 没有等到回答（超时或者连不上）：不知道 PVE 收没收下，不说「未保存」。马上读一次 PVE 上的勾选：已经是新的一版
        // 就按它核对、提示（这次提交没有编号，只当作一份待核对的提交记下，读完就不留）；还是原来那一版就把草稿留着，
        // 照实说不确定。PVE 稍后才保存的话，总览里修订号变了页面会提示（baseMoved）
        if (alive(flow)) {
          const sub = { root: flow.t.root, base: flow.body.base_revision, sel: sent, id: null }
          S.submitted.set(c.name, sub)
          S.draft = cloneSel(sent)
          await readSelection('unanswered')
          if (S.submitted.get(c.name) !== sub) return
          S.submitted.delete(c.name)
        }
        toast(`没有等到保存的回答（${e.message}），不确定 PVE 有没有保存。这次的改动还留在页面上；PVE 保存了的话，页面会提示`, true)
      } else if (e.status !== 401) {
        if (alive(flow)) saveRefused(e); else toast(`未保存：${e.message}`, true)
      }
    } finally {
      if (S.freeze === flow) { S.freeze = null; render() }
    }
  }
  // 已提交、还在等 PVE 确认的草稿：只认这台电脑自己的那份提交（PVE 收下了、给了编号的）、同一个根目录、同一个基准修订号
  // （页面上的勾选还是提交时的那一版），草稿也还是提交的那份；再改就是新的草稿。结果凭编号问 PVE（settle）；「刷新」和
  // 总览里修订号变了时按 readSelection 的规则核对
  const submittedNow = (sub) => !!(S.sel && S.sel.revision === sub.base && S.draft && sameSel(S.draft, sub.sel))
  const submitted = () => { const sub = S.submitted.get(S.pc); return sub && sub.id && sub.root === S.root && submittedNow(sub) ? sub : null }
  // 离线时不能扩大备份范围：不提交，说明原因（试算后就看出来的，和正式提交前复核时才发现的，用同一个说明），
  // 并列出这次的全部改动（扩大的和不再同步的都逐条列出，和确认框同一份清单）
  function offlineRefused(title, flow) {
    const L = lists(flow)
    const close = dialog(title, 'i-plug', h('div', null,
      h('p', null, '离线时只能取消勾选。PVE 试算的结果是这次改动会扩大备份范围，要等电脑上线后再保存' + (L.places.length ? '。这次的改动：' : '。')),
      ...changeBlock(L),
      h('p', { class: 'mute' }, '可以先撤销全部改动，只取消勾选后保存；或者等电脑上线。')),
    [btn('', null, '返回', () => close(), { key: 'dlg:back' }), btn('', 'i-undo', '撤销全部改动', () => { close(); undo() }, { key: 'dlg:undo' })], null, 'foot:save')
  }
  function saveRefused(e) {
    if (e.code === 'conflict') {
      const close = dialog('勾选已经在别处改过', 'i-info', h('div', null,
        h('p', null, e.message),
        h('p', { class: 'mute' }, '重新载入会丢掉这里还没保存的改动，然后显示 PVE 上现在保存的勾选。')),
      [btn('', null, '返回', () => close(), { key: 'dlg:back' }),
        btn('pri', 'i-undo', '重新载入勾选', () => { close(); readSelection('reload') }, { key: 'dlg:reload' })])
      return
    }
    toast(`未保存：${e.message}`, true)
  }
  const changeList = (rows, cls = '') => h('ul', { class: 'chg' + cls }, rows.map((r) => h('li', null,
    h('span', { class: 'tag ' + (r.add ? 'add' : 'del') }, r.label), h('span', { class: 'mono ell sp', title: r.path }, r.path))))
  // 备份范围的变化（计数的那份），再加上不计数的页面操作
  const changeBlock = (L) => [L.places.length ? changeList(L.places) : h('p', null, '备份的内容没有变化。'),
    L.ops.length ? h('p', { class: 'mute' }, '页面上的操作（已经算在上面的变化里，不另计数）：') : null,
    L.ops.length ? changeList(L.ops, ' ops') : null]
  function confirmSave(c, flow, notices) {
    const L = lists(flow), removes = [...L.places, ...L.ops].some((r) => !r.add)
    let confirmed = false
    const close = flow.close = dialog(L.places.length ? `保存 ${L.places.length} 处改动` : '保存勾选', 'i-save', h('div', null,
      flow.tidied ? h('p', { class: 'tidied' }, icon('i-info', 's c-teal'),
        h('span', null, 'PVE 按规则整理了这份勾选，和页面上的草稿不完全一样。下面是整理后的改动，保存的也是整理后的勾选。')) : null,
      ...changeBlock(L),
      h('ul', { class: 'notes-list' }, notices.map((n) => h('li', null, icon('i-info', 's c-teal'), h('span', null, noticeText(n) || n.code)))),
      removes ? h('div', { class: 'keep' }, icon('i-shield', 's c-teal'), h('span', null, keepText(c.keep))) : null,
      h('p', { class: 'mute' }, '保存后，下一次成功备份时生效。')),
    [btn('', null, '返回修改', () => close(), { key: 'dlg:back' }), btn('pri', 'i-check', '保存', () => { confirmed = true; close(); doSave(c, flow) }, { key: 'dlg:save' })],
    () => { if (!confirmed && S.freeze === flow) { S.freeze = null; render() } }, 'foot:save')
  }

  // 立即备份是用户的操作，结果只用来提示（不改页面上的任何状态），回来时照实说，并写明是哪台电脑的（N15：
  // 回来时页面可能已经换到了别的电脑）
  async function backupNow() {
    const c = comp()
    if (!c) return
    const name = c.name
    try {
      const res = await post('/api/backup-now', { source: name })
      toast(`${name}：${res.note || '已请求备份'}`)
    } catch (e) { if (e.status !== 401) toast(`${name}：${e.message}`, e.code !== 'accepted_pending') }
  }

  // ---------- 登录 ----------
  let loginShown = false, pollTimer = null
  function showLogin(passwordSet = true) {
    if (loginShown) return
    loginShown = true
    S.started = false
    for (const close of [...openDialogs]) close()
    clearInterval(pollTimer)
    const err = h('div', { class: 'err', role: 'alert' })
    const input = h('input', { id: 'login-password', type: 'password', autocomplete: 'current-password', 'aria-label': '密码', placeholder: '密码', required: true })
    const form = h('form', { onsubmit: async (ev) => {
      ev.preventDefault()
      err.textContent = ''
      try {
        await post('/api/login', { password: input.value })
        loginShown = false
        start()
      } catch (e) { err.textContent = e.message; input.select() }
    } },
    h('h1', null, h('span', { class: 'logo' }, icon('i-shield')), '备份保险库'),
    h('span', { class: 'mute' }, '局域网里的 PVE 页面，登录后管理所有电脑的备份。'),
    passwordSet ? null : h('div', { class: 'mute' }, '还没有设置登录密码。在 PVE 上运行 deploy/pve/install.sh 会生成一个；改密码的命令见 docs/pve-deploy.md。'),
    input, err, h('button', { type: 'submit', class: 'btn pri' }, icon('i-lock'), '登录'))
    document.body.dataset.mview = 'list'
    $app.replaceChildren(h('div', { class: 'login' }, form))
    input.focus()
  }
  async function logout() {
    try { await post('/api/logout') } catch (_) { /* 已经退出 */ }
    showLogin()
  }

  // ---------- 渲染 ----------
  function render() {
    if (!S.started) return
    const keep = {}
    document.querySelectorAll('[data-keep]').forEach((el) => { keep[el.dataset.keep] = el.scrollTop })
    const focusKey = document.activeElement && document.activeElement.dataset ? document.activeElement.dataset.key : null
    document.body.dataset.mview = S.mview
    $app.replaceChildren(h('div', { class: 'shell' }, topBar(), side(), bar(), notes(), fileList(), pane(), foot()))
    document.querySelectorAll('[data-keep]').forEach((el) => { if (keep[el.dataset.keep]) el.scrollTop = keep[el.dataset.keep] })
    if (focusKey && !document.querySelector('.shade')) {
      const el = [...document.querySelectorAll('[data-key]')].find((x) => x.dataset.key === focusKey)
      if (el) el.focus()
    }
  }

  function back() {
    if (S.mview === 'preview') closeFile(); else S.mview = 'list'
    render()
  }
  function topBar() {
    const c = comp(), inside = S.mview !== 'list' && c
    return h('header', { class: 'top' },
      inside ? h('button', { type: 'button', class: 'btn ico plain only-m', title: '返回', 'aria-label': '返回', onclick: back, key: 'top:back' }, icon('i-back')) : null,
      h('h1', null, h('span', { class: 'logo' + (inside ? ' only-d' : '') }, icon('i-shield')), h('span', { class: inside ? 'only-d' : '' }, '备份保险库'),
        inside ? h('span', { class: 'only-m ell' }, c.name) : null),
      h('span', { class: 'sp' }),
      btn('pri', 'i-plus', '添加电脑', () => openWizard(), { key: 'top:add' }),
      icoBtn('i-out', '退出登录', logout, { key: 'top:logout' }))
  }

  // ---------- 左栏：电脑和目录树 ----------
  function stateChip(c) {
    const info = stateInfo(c.online ? c.state : 'offline')
    return h('span', { class: 'chip ' + info.tone, title: c.reason ? `${info.label}：${c.reason}` : info.label }, icon(info.icon), info.label)
  }
  function side() {
    const kids = [h('div', { class: 'sh' }, icon('i-pc', 's'), h('span', { class: 'sp' }, `电脑 · ${S.computers.length} 台`))]
    for (const c of S.computers) {
      const on = c.name === S.pc, sel = c.selection || {}, use = usageInfo(c.vault_usage)
      const sub = [c.online ? '在线' : c.last_seen ? `离线（最后在线 ${when(c.last_seen)}）` : '离线', c.last_backup ? `上次 ${when(c.last_backup)}` : '还没有备份',
        typeof sel.bytes === 'number' ? `已选 ${fmtSize(sel.bytes)}` : sel.items ? `已选 ${sel.items} 项` : null].filter(Boolean).join(' · ')
      kids.push(h('button', { type: 'button', class: 'pcrow' + (on ? ' on' : ''), 'aria-current': on ? 'true' : null, key: 'pc:' + c.name,
        onclick: () => selectPc(c.name) },
      h('span', { class: 'dot' + (c.online ? ' on' : ''), title: c.online ? '在线' : '离线' }), h('span', { class: 'nm ell' }, c.name), stateChip(c),
      h('span', { class: 'sub ell', title: sub }, sub),
      use && use.short ? h('span', { class: 'sub warnline ell c-' + use.tone, title: use.alert }, icon('i-disk', 's'), use.short) : null))
    }
    if (!S.computers.length) kids.push(h('div', { class: 'hint' }, '还没有电脑。点右上角的「添加电脑」。'))
    const c = comp()
    if (c && rootOf(c)) {
      const title = S.live ? `${c.name} 上可浏览的目录` : offline() ? `${c.name} 在这个时间点的目录（离线）` : `${c.name} 在这个时间点的目录`
      kids.push(h('div', { class: 'side-sec' }, h('div', { class: 'sh' }, icon('i-folder', 's'), h('span', { class: 'sp ell' }, title)),
        h('div', { class: 'tree', role: 'tree', 'aria-label': title }, treeNode(rootOf(c), null, 0))))
    }
    return h('aside', { class: 'side', 'data-keep': 'side', 'aria-label': '电脑和目录' }, kids)
  }
  function treeNode(path, entry, depth) {
    const L = listOf(path)
    const blocked = entry && (entry.check === 'blocked' || entry.unreadable)
    const canExp = !blocked && (!entry || entry.type === 'dir')
    const open = canExp && S.exp.has(path)
    const chk = showChecks() ? checkCell(path, entry, depth === 0, 'tree') : null
    const rows = [h('div', { class: 'tr' + (S.cwd === path ? ' cur' : '') + (blocked ? ' ex' : ''), style: `--d:${depth}`, role: 'treeitem', 'aria-expanded': canExp ? String(open) : null },
      canExp ? h('button', { type: 'button', class: 'chev', 'aria-label': `${open ? '收起' : '展开'} ${baseName(path)}`, key: 'exp:' + path, onclick: () => {
        if (open) S.exp.delete(path); else { S.exp.add(path); if (!listOf(path)) { load(path); return } }
        render()
      } }, icon(open ? 'i-down' : 'i-right')) : h('span', { class: 'chev' }),
      chk,
      h('button', { type: 'button', class: 'nmb', key: 'tree:' + path, title: path, onclick: () => openDir(path) },
        icon(entry && entry.unreadable ? 'i-lock' : 'i-folder', 's'), h('span', { class: 'ell' + (depth ? '' : ' mono') }, depth ? baseName(path) : path)))]
    if (!open || !L) return rows
    if (L.loading && !L.entries) rows.push(h('div', { class: 'tr inl', style: `--d:${depth + 1}` }, icon('i-play', 's spin'), '正在读取…'))
    for (const e of L.entries || []) if (e.type === 'dir') rows.push(...treeNode(joinPath(path, e.name), e, depth + 1))
    return rows
  }
  // 复选框：三态；不能勾选的写明原因。部分勾选的项在线时点一下全部勾选，离线时（只能缩小范围）点一下取消整项。
  // where 区分目录树、文件表和预览栏里的同一项，焦点标识才唯一。
  const unticks = (chk) => chk === 'all' || (chk === 'partial' && offline())
  function checkCell(path, entry, isRoot, where) {
    const isDir = !entry || entry.type === 'dir'
    const chk = isRoot ? draftCheck(draftSel().units, path, true) : shownCheck(entry, path, savedSel(), draftSel())
    const name = baseName(path)
    if (chk === 'blocked') {
      const why = entryNote(entry, 'blocked')
      return h('span', { class: 'cbx', title: why, role: 'img', 'aria-label': `${name}：${why}` }, icon(entry.block_reason === 'root_level_file' ? 'i-info' : 'i-ban', 's c-faint'))
    }
    const on = !unticks(chk)
    let why = ''
    if (isRoot) why = '根目录本身不能勾选，请勾选里面的文件夹'
    else if (busy()) why = busy()
    else if (on && offline()) why = '电脑离线，暂时只能取消勾选'
    else if (!on && untickBlocked(path, isDir)) why = '至少保留一项'
    const label = { all: '已勾选', partial: '部分勾选', none: '未勾选' }[chk]
    const hint = chk === 'partial' ? (on ? '点一下全部勾选' : '点一下取消整项') : on ? '点一下勾选' : '点一下取消勾选'
    const box = h('input', { type: 'checkbox', key: `${where}-chk:${path}`, checked: chk === 'all', disabled: !!why, 'aria-label': `勾选 ${name}（${label}）`,
      onchange: () => toggle(path, isDir, on) })
    box.indeterminate = chk === 'partial'
    return h('label', { class: 'cbx', title: why || `${label}，${hint}` }, box)
  }
  const untickBlocked = (path, isDir) => toggleSel(draftSel(), rootOf(comp()), path, isDir, false).error === 'last_unit'

  // ---------- 上栏：面包屑和「查看」 ----------
  function bar() {
    const c = comp()
    if (!c) return h('div', { class: 'bar' })
    const trail = rootOf(c) ? crumbs(rootOf(c), S.cwd || rootOf(c)) : []  // 不知道根目录：没有位置可显示（原来会留一个空按钮）
    const nav = h('nav', { class: 'crumbs', 'aria-label': '当前位置' }, trail.flatMap((x, i) => [i ? icon('i-right') : null,
      h('button', { type: 'button', class: 'ell' + (i ? '' : ' mono'), title: x.path, key: 'crumb:' + x.path, onclick: () => openDir(x.path) }, x.label)]))
    const groups = []
    for (const s of S.snaps) {
      const day = fmtDay(snapSeconds(s), nowSec()) || '时间不明'
      if (!groups.length || groups[groups.length - 1].day !== day) groups.push({ day, items: [] })
      groups[groups.length - 1].items.push(s)
    }
    const select = h('select', { 'aria-label': '查看电脑上的实时文件，或某个时间点的备份', key: 'view', onchange: (ev) => setView(ev.target.value) },
      h('option', { value: 'live', selected: S.live, disabled: !c.online }, c.online ? '现在 · 电脑上的实时文件' : '现在 · 电脑离线，不可用'),
      groups.map((g) => h('optgroup', { label: g.day }, g.items.map((s) => h('option', { value: s.name, selected: !S.live && s.name === S.snap }, snapText(s))))))
    const idx = S.live ? -1 : S.snaps.findIndex((s) => s.name === S.snap)
    const older = S.live ? (S.snaps[0] || null) : S.snaps[idx + 1] || null
    const newer = S.live ? null : idx > 0 ? S.snaps[idx - 1] : c.online ? 'live' : null
    return h('div', { class: 'bar' }, nav, h('span', { class: 'sp only-d' }),
      h('div', { class: 'when' + (S.live ? ' live' : '') }, h('span', { class: 'mute only-d' }, '查看'),
        icoBtn('i-left', '更早的时间点', () => setView(older.name), { disabled: !older, key: 'bar:older' }),
        select,
        icoBtn('i-right', '更新的时间点', () => setView(newer === 'live' ? 'live' : newer.name), { disabled: !newer, key: 'bar:newer' })))
  }

  // ---------- 提示条 ----------
  function notes() {
    const c = comp(), out = []
    if (!c) return h('div', { class: 'notes' })
    const info = stateInfo(c.state), rooted = !!rootOf(c), picked = !!(c.selection && c.selection.items)
    // 已经请求过立即备份、PVE 还没处理时，不再重复请求；不知道根目录、或者还没有勾选任何内容（N11）时 PVE 会拒绝，
    // 不给这个按钮，只说原因
    const nowBtn = (label, key) => (!rooted || !picked ? null : c.backup_requested
      ? btn('sm', 'i-wait', '已请求立即备份', null, { disabled: true, title: '已请求立即备份，等 PVE 下一轮处理', key })
      : btn('sm', 'i-play', label, backupNow, { key }))
    if (!c.online) {
      const seen = c.last_seen ? `最后在线 ${when(c.last_seen)}。` : ''
      out.push(h('div', { class: 'banner stale', role: 'status' }, icon('i-plug'), h('span', { class: 'txt' },
        h('b', null, '电脑离线'), `（${c.reason || '连不上'}）。${seen}`,
        rooted ? '实时浏览不可用，正在查看最近的时间点；可以取消已勾选的内容，新增勾选要等电脑上线。' : '')))
    } else if (['failed', 'partial', 'stale'].includes(c.state) && !(c.vault_usage && c.vault_usage.stopped)) {
      const tail = S.snaps.length ? `已有的 ${S.snaps.length} 个时间点不受影响。` : ''
      out.push(h('div', { class: 'banner ' + info.tone, role: c.state === 'failed' ? 'alert' : 'status' }, icon(info.icon),
        h('span', { class: 'txt' }, h('b', null, `${info.label}：`), `${c.reason || ''}${/[。！？]$/.test(c.reason || '') ? '' : '。'}${tail}`),
        nowBtn('立即重试', 'note:retry')))
    } else if (c.state === 'waiting') {
      // 只显示 PVE 的原因：不接时间（第一期不预测时间），也不推断有没有可以找回的时间点（N6：等待中也可能已有时间点）
      const why = c.reason || '等待第一轮备份'
      out.push(h('div', { class: 'banner', role: 'status' }, icon('i-wait'), h('span', { class: 'txt' },
        `${why}${/[。！？]$/.test(why) ? '' : '。'}`), nowBtn('立即备份', 'note:backup')))
    }
    // 保存过、还没生效的勾选只在底栏说（appliedText），这里不再重复
    const use = usageInfo(c.vault_usage)
    if (use && use.alert) {
      out.push(h('div', { class: 'banner ' + use.tone, role: use.tone === 'failed' ? 'alert' : 'status' }, icon('i-disk'),
        h('span', { class: 'txt' }, h('b', null, use.alert), `。${use.text}，含历史时间点。`)))
    }
    if (S.selError) out.push(h('div', { class: 'banner failed', role: 'alert' }, icon('i-bad'), h('span', { class: 'txt' }, `读不到勾选：${S.selError}`)))
    // PVE 上有了新的一版勾选、页面还没换过去（有本地改动，或者自动读取没读到）：草稿留着，用户决定什么时候重新载入
    if (baseMoved() && !S.reading) {
      out.push(h('div', { class: 'banner stale', role: 'status' }, icon('i-info'), h('span', { class: 'txt' }, h('b', null, 'PVE 上的勾选已更新。'),
        dirty() && !submitted() ? '这里的改动是在旧的勾选上做的，保存时 PVE 会提示冲突；重新载入会丢掉这些改动。' : '页面上显示的还是旧的勾选。'),
      btn('sm', 'i-undo', '重新载入勾选', () => readSelection('reload'), { key: 'note:reload' })))
    }
    return h('div', { class: 'notes' }, out)
  }

  // ---------- 中间：文件表 ----------
  // 读不到文件夹：能重试的给「重试」；「回到上一级」不会走出根目录（在根目录时只给重试）。
  // 名字暂不支持（路径里有反斜杠）或这一层内容太多（too_complex）时重试也没用：只给「回到上一级」，在上一层勾选或取消整个文件夹
  function errorBlank(e, path) {
    const atRoot = path === rootOf(comp())
    const retry = btn('', 'i-play', '重试', () => load(path), { key: 'blank:retry' })
    const back = atRoot ? null : btn('', 'i-back', '回到上一级', () => openDir(parentPath(path)), { key: 'blank:up' })
    const up = back || retry
    switch (e.code) {
      case 'unsupported_name': case 'too_complex': return blank('i-bad', e.message, '', back)
      case 'unreadable': return blank('i-lock', '没有读取权限', `${e.message}。这个文件夹仍然可以勾选，备份时读不到的部分会如实显示。`)
      case 'not_found': return S.live ? blank('i-empty', e.message, '', up) : blank('i-empty', '这个时间点里没有这个文件夹', e.message, up)
      case 'is_link': case 'outside_root': return blank('i-link', e.message, '', up)
      case 'timeout': case 'busy': return blank('i-late', e.message, '', retry)
      default: return e.status === 404 && !S.live ? blank('i-bad', '这个时间点里没有这个文件夹', e.message, up) : blank('i-bad', e.message, '', retry)
    }
  }
  function fileList() {
    const c = comp()
    if (!c) {
      return h('section', { class: 'list', 'aria-label': '文件' }, S.computers.length
        ? blank('i-pc', '选择左边的一台电脑', '可以浏览它上面的文件、勾选要备份的内容，也可以查看各个时间点的备份。')
        : blank('i-pc', '还没有电脑', '添加一台电脑：页面生成一条命令，在那台电脑上运行一次。', btn('pri', 'i-plus', '添加电脑', () => openWizard())))
    }
    if (!rootOf(c)) {
      return h('section', { class: 'list', 'aria-label': '文件' }, blank('i-bad', '没有可浏览的目录',
        `PVE 上没有登记 ${c.name} 可以浏览的目录，不能浏览、勾选或查看时间点。请用「添加电脑」按原来的名字重新接入这台电脑。`))
    }
    const head = h('div', { class: 'thead' }, h('span'), h('span', null, '名称'), h('span', { class: 'sz' }, '大小'), h('span', { class: 'tm' }, '修改时间'), h('span'))
    let body
    const L = listOf(S.cwd)
    if (!S.live && S.snapsError) {
      body = blank('i-bad', '读不到时间点', S.snapsError.message, btn('', 'i-play', '重试', retrySnaps, { key: 'blank:retry-snaps' }))
    } else if (!S.live && !S.snaps.length) body = blank('i-hist', '还没有时间点', '第一轮备份完成后，这里可以按时间点查看和找回。')
    else if (!L || (L.loading && !L.entries)) {
      body = [h('div', { class: 'banner loadnote', role: 'status' }, icon('i-play', 'spin'), h('span', { class: 'txt' },
        S.live ? '正在从电脑读取 ' : '正在读取 ', h('b', { class: 'mono' }, S.cwd), S.live ? '…每次打开文件夹要 1 到 3 秒。' : '…')),
      h('div', { class: 'rows' }, Array.from({ length: 6 }, (_, i) => h('div', { class: 'skrow' }, h('span', { class: 'skel', style: 'width:16px' }),
        h('span', { class: 'skel', style: `width:${30 + (i * 17) % 40}%` }), h('span', { class: 'sp' }), h('span', { class: 'skel', style: 'width:60px' }))))]
    } else if (L.error) body = errorBlank(L.error, S.cwd)
    else if (!L.entries.length) body = blank('i-folder', '空文件夹', '')
    else {
      const rows = L.entries.map((e) => fileRow(e, joinPath(S.cwd, e.name)))
      body = [L.tooMany ? h('div', { class: 'banner stale slim' }, icon('i-info'), h('span', { class: 'txt' }, truncatedText(S.live, L.live ? L.total : L.entries.length))) : null,
        L.histPartial ? h('div', { class: 'banner stale slim histnote', role: 'status' }, icon('i-info'), h('span', { class: 'txt' }, HISTORY_PARTIAL)) : null,
        h('div', { class: 'rows', 'data-keep': 'rows', role: 'list' }, rows),
        L.next || L.more ? h('div', { class: 'more' }, `已显示 ${fmtCount(L.entries.length)} / ${fmtCount(L.total)} 项`,
          btn('sm', L.more ? 'i-wait' : 'i-down', L.more ? '正在加载…' : '再加载 200 项', () => load(S.cwd, true), { disabled: L.more, key: 'list:more' })) : null]
    }
    return h('section', { class: 'list', 'aria-label': S.live ? '电脑上的文件' : '这个时间点的文件' }, head, body)
  }
  function fileRow(e, path) {
    const checks = showChecks()
    const chk = checks ? shownCheck(e, path, savedSel(), draftSel()) : null
    const note = S.live ? entryNote(e, chk) : ''
    const stopped = e.sync_state === 'stopped' && (chk === null || chk === 'none')
    const openable = e.type === 'dir' || e.type === 'file' || (S.live && e.type === 'link')
    const act = e.type === 'dir' ? () => openDir(path) : () => openFile(path)
    const cls = 'trow' + (chk === 'blocked' ? ' ex' : '') + (e.unreadable ? ' deny' : '') + (S.file === path ? ' cur' : '')
    const label = h('span', { class: 'n2' }, h('span', { class: 'nm1' }, h('span', { class: 'ell' }, e.name),
      // 手机上名字那一栏放不下整句（会把名字挤没），标签只写「已停止同步」
      stopped ? h('span', { class: 'tag', title: '取消勾选后不再同步；最新备份里保留它的最后版本，不计入已选大小' },
        h('span', { class: 'only-d' }, '已停止同步，保留最后版本'), h('span', { class: 'only-m' }, '已停止同步')) : null),
    note ? h('small', { class: 'ell', title: note }, note) : null)
    const nameEl = openable
      ? h('button', { type: 'button', class: 'nmb', key: 'open:' + path, title: e.type === 'dir' ? `打开 ${e.name}` : `预览 ${e.name}`, onclick: act }, icon(entryIcon(e)), label)
      : h('span', { class: 'nmb', title: '链接和特殊文件只列出，不会被打开' }, icon(entryIcon(e)), label)
    const size = S.live ? sizeCell(e, chk, isUnitDir(draftSel().units, path, e.type === 'dir'))
      : { text: e.type === 'file' ? fmtSize(e.size) : e.type === 'link' ? '链接' : '' }
    const end = !S.live && (e.type === 'dir' || e.type === 'file')
      ? icoBtn('i-term', `找回 ${e.name}`, () => restoreDialog(path), { class: 'btn ico sm plain', key: 'restore:' + path })
      : e.type === 'dir' ? h('span', { class: 'c-faint' }, icon('i-right', 's')) : h('span')
    return h('div', { class: cls, role: 'listitem' }, checks ? checkCell(path, e, false, 'row') : h('span'), nameEl,
      h('span', { class: 'sz' + (size.faint ? ' faint' : ''), title: size.title || null },
        size.short ? [h('span', { class: 'only-d' }, size.text), h('span', { class: 'only-m' }, size.short)] : size.text),
      h('span', { class: 'tm' }, when(e.mtime)), end)
  }

  // ---------- 右栏：预览或文件夹信息 ----------
  function pane() {
    const c = comp()
    if (!c || !rootOf(c)) return h('aside', { class: 'pv' })
    if (!S.file) {
      const L = listOf(S.cwd), entry = entryAt(S.cwd), isRoot = S.cwd === rootOf(c)
      const chk = isRoot ? draftCheck(draftSel().units, S.cwd, true) : entry ? shownCheck(entry, S.cwd, savedSel(), draftSel()) : null
      const auto = (L && L.entries ? L.entries : []).filter((e) => e.check === 'blocked' && e.block_reason !== 'root_level_file')
      const size = S.live && entry ? sizeCell(entry, chk, isUnitDir(draftSel().units, S.cwd, true)) : null
      // 明确的「取消勾选」：部分勾选的文件夹也能一次取消整项（离线时同样可以），最后一项不能取消
      const canUntick = showChecks() && !isRoot && (chk === 'all' || chk === 'partial')
      const blockedWhy = canUntick ? busy() || (untickBlocked(S.cwd, true) ? '至少保留一项' : '') : ''
      return h('aside', { class: 'pv', 'aria-label': '文件夹信息' },
        h('div', { class: 'pv-h' }, icon(entry && entry.unreadable ? 'i-lock' : 'i-folder', 'c-teal'), h('b', { class: 'ell' + (isRoot ? ' mono' : ''), title: S.cwd }, isRoot ? S.cwd : baseName(S.cwd)),
          canUntick ? btn('sm', 'i-x', '取消勾选', () => toggle(S.cwd, true, false), { disabled: !!blockedWhy, title: blockedWhy || `取消勾选整个 ${baseName(S.cwd)}`, key: 'pv:untick' }) : null),
        h('div', { class: 'meta' }, h('span', null, '位置'), h('b', { class: 'mono' }, S.cwd),
          size ? [h('span', null, '大小'), h('b', { title: size.title || null }, size.text)] : null,
          showChecks() && chk ? [h('span', null, '勾选'), h('b', null, { all: '整个文件夹已勾选', partial: '部分勾选', none: '未勾选', blocked: '自动排除，不会备份' }[chk])] : null,
          S.live && auto.length ? [h('span', null, '自动排除'), h('b', null, auto.map((e) => e.name).join('、'))] : null,
          S.live ? null : [h('span', null, '时间点'), h('b', null, snapText(S.snaps.find((s) => s.name === S.snap) || { name: S.snap || '' }))]),
        h('div', { class: 'pv-none' }, icon('i-eye', 'big'), h('span', null, S.live
          ? '点文件名预览内容。勾选框决定要不要备份，文件夹可以部分勾选。'
          : '点文件名预览这个时间点的内容、查看各个版本。')))
    }
    const name = baseName(S.file), p = S.preview, entry = entryAt(S.file)
    const sens = !!p && p.kind === 'sensitive'
    let head
    if (S.live) head = entry && showChecks() ? checkCell(S.file, entry, false, 'pv') : null
    else {
      // 敏感文件没有浏览器下载，只有找回命令（决策 #17）
      const ok = !!p && !p.error && !sens
      head = [ok ? h('a', { class: 'btn ico', href: apiUrl('/api/file', { source: c.name, snap: S.snap, path: S.file }), download: name, title: '下载这个版本', 'aria-label': '下载这个版本', key: 'pv:dl' }, icon('i-dl')) : null,
        btn('pri', 'i-term', '找回命令', () => restoreDialog(S.file), { disabled: !(ok || sens), key: 'pv:restore' })]
    }
    const src = S.live
      ? h('div', { class: 'pv-src' }, icon('i-pc', 's'), ` 电脑上 · 实时${p && p.mtime ? ` · 修改于 ${when(p.mtime)}` : ''}`)
      : h('div', { class: 'pv-src' }, icon('i-hist', 's'), ` ${snapText(S.snaps.find((s) => s.name === S.snap) || { name: S.snap || '' })} 的备份`)
    return h('aside', { class: 'pv', 'aria-label': `预览 ${name}` },
      h('div', { class: 'pv-h' }, icon(entry ? entryIcon(entry) : 'i-file', 'c-mute'), h('b', { title: S.file }, name), head),
      src, previewBody(p, name, entry),
      h('div', { class: 'pv-foot', 'data-keep': 'pvfoot' }, S.live || sens ? fileMeta(p, entry) : versionsBox()))
  }
  function previewBody(p, name, entry) {
    if (!p) return h('div', { class: 'pv-none' }, icon('i-play', 'big spin'), h('span', null, S.live ? '正在从电脑读取…' : '正在读取…'))
    if (p.error) return h('div', { class: 'pv-none' }, icon('i-bad', 'big'), h('b', null, p.error.message), S.live ? null : h('span', null, '下面列出了有这个文件的时间点。'))
    const none = (ic, title, text) => h('div', { class: 'pv-none' }, icon(ic, 'big'), h('b', null, title), text ? h('span', null, text) : null)
    switch (p.kind) {
      case 'text': {
        const lines = p.text.replace(/\n$/, '').split('\n')
        return h('div', { class: 'pv-body' },
          p.truncated ? h('div', { class: 'pv-note' }, `文件较大（${fmtSize(p.size)}），只显示开头 256 KB。完整内容请下载或找回。`) : null,
          h('pre', { class: 'code' + (TEXT_EXT.test(name) && !/\.(md|txt|log|csv)$/i.test(name) ? '' : ' wrap'), tabindex: '0' }, lines.map((l) => h('span', null, l))))
      }
      case 'image':
        return h('div', { class: 'pv-img' }, h('img', { alt: `${name} 的预览`, src: p.live
          ? `data:${p.mime};base64,${p.data_b64}`
          : apiUrl('/api/file', { source: S.pc, snap: S.snap, path: S.file, inline: 1 }) }))
      case 'sensitive': return none('i-lock', '敏感文件，只显示信息', '内容不在页面上显示，也不能在浏览器里下载。' +
        (S.live ? '备份照常进行。' : '需要时用「找回命令」在那台电脑上找回。'))
      case 'too_large': return none('i-file', '文件太大，不能预览', `${fmtSize(p.size)}。文本最多预览 256 KB，图片最多 2 MB。`)
      case 'link': return none('i-link', '这是一个链接', entry && entry.link_target ? `指向 ${entry.link_target}。链接按链接本身备份，不跟进去。` : '链接按链接本身备份，不跟进去。')
      case 'special': return none('i-file', '特殊文件，不能预览', '设备、管道一类的文件只列出。')
      default: return none('i-box', '这种文件不能预览', `${fmtSize(p.size)}。${S.live ? '' : '可以下载，或者生成找回命令。'}`)
    }
  }
  function fileMeta(p, entry) {
    const size = p && typeof p.size === 'number' ? p.size : entry ? entry.size : null
    const mtime = p && p.mtime ? p.mtime : entry ? entry.mtime : null
    return h('div', { class: 'meta' }, h('span', null, '位置'), h('b', { class: 'mono' }, S.file),
      h('span', null, '大小'), h('b', null, fmtSize(size) || '—'), h('span', null, '修改时间'), h('b', null, when(mtime) || '—'))
  }
  function versionsBox() {
    if (!S.versions) return null
    if (S.versions.error) {
      return h('div', { class: 'vers-t' }, icon('i-bad', 's c-red'), h('span', { class: 'sp' }, `读不到这个文件的各个版本：${S.versions.error.message}`),
        btn('sm', 'i-play', '重试', loadVersions, { key: 'pv:versions-retry' }))
    }
    const changed = S.versions.filter((v) => v.changed).length
    return [h('div', { class: 'vers-t' }, icon('i-layers', 's c-mute'), h('span', { class: 'sp' }, '这个文件在各个时间点的版本'),
      h('small', null, S.versions.length ? `${S.versions.length} 个时间点里有，${changed} 个不同的版本` : '没有')),
    S.versions.map((v) => {
      const cur = v.snap === S.snap
      return h('button', { type: 'button', class: 'ver' + (cur ? ' on' : ''), key: 'ver:' + v.snap, onclick: () => setView(v.snap) },
        icon('i-clock', 's c-mute'), h('span', { class: 'sp' }, snapText({ name: v.snap, time: v.time }) + (cur ? '（所选时间点）' : '')),
        h('small', null, (v.changed ? '有改动 · ' : '') + fmtSize(v.size)))
    })]
  }

  // ---------- 底栏 ----------
  function foot() {
    const c = comp()
    if (!c) return null
    const use = usageInfo(c.vault_usage)
    const useEl = use ? h('span', { class: 'usage ell' + (use.tone ? ' c-' + use.tone : ''), title: '含历史时间点' }, icon('i-disk', 's'), use.text) : null
    // 立即备份：电脑在线时，实时和时间点两种底栏都有；离线、不知道根目录、还没有勾选任何内容（N11）时 PVE 会拒绝，不给
    const backupBtn = () => (!c.online || !(c.selection && c.selection.items) ? null : c.backup_requested
      ? btn('', 'i-wait', '已请求立即备份', null, { disabled: true, title: '已请求立即备份，等 PVE 下一轮处理', key: 'foot:backup' })
      : btn('', 'i-play', '立即备份', backupNow, { key: 'foot:backup' }))
    if (dirty() && submitted()) {
      return h('div', { class: 'foot' }, h('span', { class: 'sum' }, footSummary(c.selection)),
        h('span', { class: 'dirtytxt sp' }, icon('i-wait', 's'), '已提交，正在等待 PVE 确认'),
        btn('', 'i-play', '刷新', () => readSelection('recheck'), { disabled: S.reading, title: '看 PVE 是否已经保存了这次勾选', key: 'foot:recheck' }))
    }
    if (dirty()) {
      const rows = pending(), add = rows.filter((r) => r.add).length, del = rows.length - add
      const what = [add ? `新增 ${add} 项` : '', del ? `取消 ${del} 项` : ''].filter(Boolean).join('，') || '勾选有调整'
      return h('div', { class: 'foot dirty' }, h('span', { class: 'sum' }, footSummary(c.selection)),
        h('span', { class: 'dirtytxt sp' }, icon('i-info', 's'), `未保存：${what}`),
        btn('', 'i-undo', '撤销', undo, { disabled: !!busy(), key: 'foot:undo' }),
        btn('pri', 'i-save', !S.freeze ? '保存勾选' : S.freeze.sending ? '正在保存…' : '正在确认…', save, { disabled: !!busy(), key: 'foot:save' }),
        del ? h('span', { class: 'keepline' }, h('span', { class: 'only-d' }, keepText(c.keep)), h('span', { class: 'only-m' }, keepText(c.keep, true))) : null)
    }
    // 不知道根目录：不能勾选，也不能立即备份（PVE 会拒绝）；原因在上面的提示和文件区里，这里不再说怎么勾选
    if (!rootOf(c)) {
      return h('div', { class: 'foot' }, icon('i-info', 'c-mute'),
        h('span', { class: 'sum sp' }, c.selection && c.selection.items ? footSummary(c.selection) : '还没有选择任何内容。'), useEl)
    }
    if (!S.live) {
      const snap = S.snaps.find((s) => s.name === S.snap)
      return h('div', { class: 'foot' }, icon('i-hist', 'c-mute'), h('span', { class: 'sum' }, snap ? `${snapText(snap)} 的时间点` : S.snapsError ? '读不到时间点' : '还没有时间点'),
        h('span', { class: 'mute sp ell only-d' }, historyKeep(c.keep)),
        snap ? btn('', 'i-term', '找回这个文件夹', () => restoreDialog(S.cwd), { key: 'foot:restore' }) : null, backupBtn())
    }
    if (!(c.selection && c.selection.items)) {
      return h('div', { class: 'foot' }, icon('i-info', 'c-mute'),
        h('span', { class: 'sum sp', title: reportedEvery(c.keep) || null }, '还没有选择任何内容。勾选文件夹或文件并保存后会定时自动备份。'),
        btn('pri', 'i-save', '保存勾选', save, { disabled: true, key: 'foot:save' }))
    }
    // 不预测下一轮的时间：只说上次成功的备份和这份勾选是否已经生效；备份频率放在悬停提示里。
    // PVE 上已经是新的一版、页面还显示旧的时（baseMoved），不说生效与否：那说的是页面上没有显示的那一版
    const status = [c.last_backup ? `上次成功备份 ${when(c.last_backup)}` : '还没有成功备份', baseMoved() ? '' : appliedText(c.selection)].filter(Boolean).join(' · ')
    return h('div', { class: 'foot' }, h('span', { class: 'sum' }, footSummary(c.selection)),
      h('span', { class: 'mute sp ell', title: [status, reportedEvery(c.keep)].filter(Boolean).join('。') }, status), useEl, backupBtn())
  }

  // ---------- 弹窗 ----------
  // 只有最上面的弹窗响应按键；Tab 在弹窗里循环；关闭后焦点回到打开它的控件（页面重画过时按 data-key 找回新的那个）。
  const openDialogs = []
  const byKey = (key) => [...document.querySelectorAll('[data-key]')].find((x) => x.dataset.key === key) || null
  // backKey：打开弹窗的控件在这期间可能被禁用或重画（例如保存时冻结的「保存勾选」），关闭后按它找回焦点
  function dialog(title, ic, body, footer, onclose, backKey) {
    const prev = document.activeElement
    const prevKey = backKey || (prev && prev.dataset ? prev.dataset.key : null)
    const close = () => {
      const i = openDialogs.indexOf(close)
      if (i < 0) return
      openDialogs.splice(i, 1)
      shade.remove(); document.removeEventListener('keydown', onkey)
      if (onclose) onclose()
      if (document.querySelector('.shade')) return
      const back = !backKey && prev && prev !== document.body && document.contains(prev) ? prev : prevKey ? byKey(prevKey) : null
      if (back && back.focus) back.focus()
    }
    const focusables = () => [...box.querySelectorAll('button,a[href],input,select,textarea,[tabindex]:not([tabindex="-1"])')]
      .filter((el) => !el.disabled && el.getClientRects().length)
    const onkey = (ev) => {
      if (openDialogs[openDialogs.length - 1] !== close) return
      if (ev.key === 'Escape') { ev.preventDefault(); close(); return }
      if (ev.key !== 'Tab') return
      const f = focusables()
      if (!f.length) return
      const i = f.indexOf(document.activeElement)
      if (ev.shiftKey && i <= 0) { ev.preventDefault(); f[f.length - 1].focus() } else if (!ev.shiftKey && (i < 0 || i === f.length - 1)) { ev.preventDefault(); f[0].focus() }
    }
    const box = h('div', { class: 'dlg', role: 'dialog', 'aria-modal': 'true', 'aria-label': title },
      h('header', null, icon(ic, 'c-teal'), h('span', { class: 'sp' }, title), icoBtn('i-x', '关闭', () => close(), { class: 'btn ico plain' })),
      h('div', { class: 'body' }, body), footer ? h('footer', null, footer) : null)
    const shade = h('div', { class: 'shade', onmousedown: (ev) => { if (ev.target === shade) close() } }, box)
    document.addEventListener('keydown', onkey)
    $layer.appendChild(shade)
    openDialogs.push(close)
    const first = box.querySelector('input,textarea,select,.body button,footer button')
    if (first) first.focus()
    return close
  }

  async function copyText(text) {
    try {
      if (navigator.clipboard && window.isSecureContext) { await navigator.clipboard.writeText(text); toast('已复制'); return }
    } catch (_) { /* 走下面的办法 */ }
    // 页面用 http 打开时浏览器不提供剪贴板接口：选中一个临时文本框再复制。
    const ta = h('textarea', { readonly: true, style: 'position:fixed;top:0;left:0;opacity:0' })
    ta.value = text
    document.body.appendChild(ta)
    ta.select()
    let ok = false
    try { ok = document.execCommand('copy') } catch (_) { ok = false }
    ta.remove()
    toast(ok ? '已复制' : '没能复制，请手动选中命令复制', !ok)
  }
  const cmdBox = (text) => h('div', { class: 'cmd' }, h('code', { tabindex: '0' }, text), icoBtn('i-copy', '复制', () => copyText(text)))

  // 回来时已经换了电脑、或者电脑重新打开过：不再弹出（也不提示）旧的找回命令
  async function restoreDialog(path) {
    const c = comp(), t = ticket(), snap = S.snap
    let data
    try { data = await post('/api/restore-command', { source: c.name, snap, path }) } catch (e) { if (e.status !== 401 && current(t)) toast(e.message, true); return }
    if (!current(t)) return
    const close = dialog('找回命令', 'i-term', h('div', null,
      h('div', { class: 'field' }, h('label', null, '要找回的内容'), h('div', { class: 'mono' }, path),
        h('small', null, `${snapText(S.snaps.find((s) => s.name === snap) || { name: snap })} 的时间点`)),
      h('p', null, `在 ${c.name} 的终端里运行：`), cmdBox(data.command),
      h('ul', { class: 'checks' },
        h('li', null, icon('i-ok', 's c-ok'), '文件放到 /data/restore/ 下，按时间点和原来的路径存放'),
        h('li', null, icon('i-ok', 's c-ok'), '不覆盖任何已有文件，同名自动加序号'),
        h('li', null, icon('i-clock', 's c-mute'), `这条命令 ${expiryText(data.expires, nowSec())}，只能用一次`))),
    [btn('pri', 'i-copy', '复制命令', () => copyText(data.command)), btn('', null, '好', () => close())])
  }

  // ---------- 添加电脑：一个弹窗里的分步清单（沿用 a489992） ----------
  let wizardTimer = null, wizardClose = null
  function openWizard() {
    if (wizardClose) return
    const box = h('div')
    wizardClose = dialog('添加电脑', 'i-pc', box, null, () => { clearInterval(wizardTimer); wizardTimer = null; wizardClose = null; loadOverview() })
    const draw = () => box.replaceChildren(wizardBody(draw))
    draw()
    wizardTimer = setInterval(async () => {
      const j = S.join
      if (!j || !['new', 'hello', 'queued', 'ready'].includes(j.state)) return
      try {
        const view = await get('/api/join', { code: j.code })
        if (S.join && S.join.code === view.code) {
          const changed = view.state !== j.state || (view.fingerprints || []).length !== (j.fingerprints || []).length
          if (changed) joinUpdate(view, draw); else S.join = { ...j, ...view }
        }
      } catch (_) { /* 下一次再问 */ }
    }, 2000)
  }
  // 加入完成时重新读总览：完成这一步要按 PVE 上这台电脑的真实勾选说明（同名电脑重新接入会保留原来的勾选）
  function joinUpdate(view, draw) {
    const was = S.join
    S.join = { ...(was || {}), ...view }
    if (view.state === 'done' && !(was && was.state === 'done')) {
      loadOverview().then(() => { if (S.join && S.join.code === view.code) { S.join = { ...S.join, checked: true }; draw() } })
    }
    draw()
  }
  function wizardBody(draw) {
    const j = S.join, st = wizardSteps(j)
    const num = (i) => h('span', { class: 'n' }, st[i] === 'done' ? icon('i-check') : st[i] === 'bad' ? icon('i-x') : String(i + 1))
    const step = (i, title, ...body) => h('li', { class: st[i] === 'todo' ? '' : st[i], 'aria-current': st[i] === 'now' ? 'step' : null },
      num(i), h('div', { class: 'sb' }, h('b', null, title), ...body))
    const restart = () => btn('', 'i-play', '重新开始', () => { S.join = null; draw() })

    let s1
    if (!j) {
      const err = h('div', { class: 'err', role: 'alert' })
      const name = h('input', { id: 'j-name', type: 'text', placeholder: 'laptop', spellcheck: 'false', autocomplete: 'off', maxlength: '32', required: true })
      const root = h('input', { id: 'j-root', type: 'text', placeholder: '/home/alice', spellcheck: 'false', autocomplete: 'off', required: true })
      const host = h('input', { id: 'j-host', type: 'text', placeholder: '留空则自动识别', spellcheck: 'false', autocomplete: 'off' })
      const port = h('input', { id: 'j-port', type: 'number', min: '1', max: '65535', value: '22' })
      s1 = step(0, '填写电脑信息', h('form', { onsubmit: async (ev) => {
        ev.preventDefault()
        err.textContent = ''
        try {
          S.join = await post('/api/join', { name: name.value.trim(), root: root.value.trim().replace(/(.)\/+$/, '$1'),
            host: host.value.trim() || null, port: parseInt(port.value, 10) || 22 })
          draw()
        } catch (e) { err.textContent = e.message }
      } },
      h('div', { class: 'field' }, h('label', { for: 'j-name' }, '电脑名'), name, h('small', null, '小写字母、数字和连字符。已经登记过的电脑填原来的名字，会按同一台电脑处理。')),
      h('div', { class: 'field' }, h('label', { for: 'j-root' }, '页面上可以浏览的目录'), root,
        h('small', null, '页面上只能浏览、勾选这个目录里的内容，看不到电脑上的其他位置。例如 /data 或 /home/你的用户名。')),
      h('div', { class: 'two' },
        h('div', { class: 'field' }, h('label', { for: 'j-host' }, '电脑的 IP 地址'), host),
        h('div', { class: 'field' }, h('label', { for: 'j-port' }, 'SSH 端口'), port)),
      err, h('button', { type: 'submit', class: 'btn pri' }, icon('i-term'), '生成命令')))
    } else {
      s1 = step(0, '填写电脑信息', h('div', { class: 'mute' }, [j.name, j.host, `可浏览 ${j.root}`].filter(Boolean).join(' · ')),
        j.already_registered ? h('div', { class: 'mute' }, '这个名字已经登记过：主机密钥对得上才会继续，按同一台电脑处理，不新建、不换密钥。') : null)
    }

    const s2kids = []
    if (j && j.command) {
      s2kids.push(cmdBox(j.command))
      s2kids.push(h('div', { class: 'mute' }, `加入码 ${expiryText(j.expires, nowSec())}，只能用一次。命令可以重复运行，已装好的部分会跳过。`))
      if (st[1] === 'now') s2kids.push(h('ul', { class: 'checks' }, h('li', null, icon('i-play', 's spin'), '等待这台电脑报到…')))
      if (st[1] === 'done') {
        s2kids.push(h('ul', { class: 'checks' },
          h('li', null, icon('i-ok', 's c-ok'), j.hostname ? `电脑已报到（${j.hostname}）` : '电脑已报到'),
          h('li', null, icon(j.has_zfs ? 'i-ok' : 'i-empty', j.has_zfs ? 's c-ok' : 's c-mute'),
            j.has_zfs ? '检测到 ZFS：安装本机快照，并加入保险库' : '没有 ZFS：只加入保险库')))
      }
    } else if (j) {
      s2kids.push(h('div', { class: 'mute' }, '命令只在生成时显示一次。要再看，请重新开始。'))
    }
    if (j && st[1] === 'bad') s2kids.push(h('div', { class: 'err' }, j.state === 'expired' ? '加入码已过期。' : (j.error || '失败')), restart())
    const s2 = step(1, '在这台电脑的终端里运行一次', ...s2kids)

    const s3kids = []
    if (j && (j.fingerprints || []).length) {
      s3kids.push(...j.fingerprints.map((f) => h('code', { class: 'fp' }, f)))
      if (st[2] === 'now') {
        s3kids.push(h('div', { class: 'mute' }, '和终端里显示的指纹一样，再点确认。确认之前 PVE 上不会做任何登记。'))
        s3kids.push(h('div', { class: 'acts' },
          btn('pri', 'i-check', '一致，继续', async () => {
            try { joinUpdate(await post('/api/join/confirm', { code: j.code }), draw) } catch (e) { toast(e.message, true) }
          }),
          btn('', 'i-x', '不一致', async () => {
            try { await post('/api/join/cancel', { code: j.code }) } catch (_) { /* 已失效 */ }
            S.join = { ...j, state: 'failed', error: '已取消' }
            draw()
          })))
      }
      if (st[2] === 'bad') s3kids.push(h('div', { class: 'err' }, '指纹不一致，已取消，PVE 上没有做任何登记。请确认命令是在正确的电脑上运行的。'), restart())
    }
    const s3 = step(2, '核对主机指纹', ...s3kids)

    const s4kids = []
    if (j && st[3] === 'now') {
      s4kids.push(h('ul', { class: 'checks' },
        h('li', null, icon(j.state === 'queued' ? 'i-wait' : 'i-ok', j.state === 'queued' ? 's c-mute' : 's c-ok'), j.state === 'queued' ? 'PVE 正在登记这台电脑…' : 'PVE 已登记'),
        j.state === 'ready' ? h('li', null, icon('i-wait', 's c-mute'), '等待电脑上的命令写入只读拉取授权…') : null))
    }
    if (j && st[3] === 'bad') s4kids.push(h('div', { class: 'err' }, j.state === 'expired' ? '加入码已过期。' : (j.error || '登记失败')), restart())
    if (j && j.state === 'done') {
      const pc = S.computers.find((x) => x.name === j.name) || null
      const info = pc || !j.checked ? joinedInfo(pc) : { text: '总览里还没有这台电脑，稍后刷新页面查看', items: null }
      s4kids.push(h('ul', { class: 'checks' },
        h('li', null, icon('i-ok', 's c-ok'), '已写入只读拉取授权（只允许 PVE 的同步容器读取）'),
        h('li', { class: 'joined' }, icon(info.items ? 'i-ok' : 'i-info', info.items ? 's c-ok' : 's c-mute'), info.text),
        h('li', null, icon('i-ok', 's c-ok'), '卸载时在这台电脑上运行：')), cmdBox(j.uninstall || 'sudo python3 /usr/local/lib/snapshot-ui/vault-uninstall.py'),
      h('div', { class: 'acts' }, btn('pri', 'i-folder', info.items ? '查看和修改勾选' : '选择要备份的内容', async () => {
        const name = j.name
        S.join = null
        wizardClose()
        await loadOverview()
        if (S.computers.some((x) => x.name === name)) selectPc(name)
      })))
    }
    const s4 = step(3, j && j.state === 'done' ? '完成' : '登记并写入只读授权', ...s4kids)
    return h('ol', { class: 'steps' }, s1, s2, s3, s4)
  }

  // ---------- 启动 ----------
  async function start() {
    let session
    try { session = await get('/api/session') } catch (e) { if (e.status !== 401) showLogin(); return }
    if (!session.logged_in) { showLogin(session.password_set); return }
    S.started = true
    S.mview = 'list'
    await loadOverview()
    if (!S.pc && S.computers.length && window.matchMedia('(min-width: 761px)').matches) selectPc(S.computers[0].name)
    else render()
    clearInterval(pollTimer)
    pollTimer = setInterval(() => { if (!loginShown && !document.hidden) loadOverview() }, 30000)
  }
  start()
})()
