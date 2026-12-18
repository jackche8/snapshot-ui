// 备份保险库（第一期 · 模板 D）纯函数层：无 DOM、无网络。
// 时间/路径格式化遵循 SPEC §1 & §3；勾选规范形纯函数沿用现网（与 system/code_vault_common.py 向量逐条一致）。

const PAD = (n) => String(n).padStart(2, '0')

// ---------- 状态、大小、时间 ----------

const STATES = {
  ok: { label: '正常', icon: 'i-ok', tone: 'ok' },
  partial: { label: '部分异常', icon: 'i-alert', tone: 'off' },
  failed: { label: '出错', icon: 'i-alert', tone: 'bad' },
  stale: { label: '超时', icon: 'i-clock', tone: 'off' },
  offline: { label: '离线', icon: 'i-plug', tone: 'off' },
  waiting: { label: '等待第一轮', icon: 'i-wait', tone: 'mute' },
  empty: { label: '未勾选', icon: 'i-info', tone: 'mute' },
}

// 不认识的状态一律按等待显示，绝不显示成「正常」
export const stateInfo = (state) => STATES[state] || STATES.waiting

export function fmtSize(n) {
  if (typeof n !== 'number' || !Number.isFinite(n) || n < 0) return ''
  if (n < 1024) return `${Math.round(n)} B`
  const units = ['KB', 'MB', 'GB', 'TB']
  let v = n / 1024
  let i = 0
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024
    i++
  }
  return `${v >= 100 ? Math.round(v) : v.toFixed(1).replace(/\.0$/, '')} ${units[i]}`
}

export const fmtSizeDash = (n) => fmtSize(n) || '—'

export function fmtCount(n) {
  if (typeof n !== 'number' || !Number.isFinite(n)) return ''
  return String(Math.round(n)).replace(/\B(?=(\d{3})+(?!\d))/g, ',')
}

export function fmtEvery(mins) {
  if (typeof mins !== 'number' || !Number.isFinite(mins) || mins <= 0) return ''
  if (mins % 1440 === 0) return `每 ${mins / 1440} 天`
  if (mins % 60 === 0) return `每 ${mins / 60} 小时`
  return `每 ${Math.round(mins)} 分钟`
}

export function toSec(t) {
  if (typeof t === 'number' && Number.isFinite(t)) return t
  if (typeof t === 'string' && t) {
    const ms = Date.parse(t)
    return Number.isFinite(ms) ? ms / 1000 : null
  }
  return null
}

function localDayStart(d) {
  return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime()
}

function dayDiff(t, now) {
  const s = toSec(t)
  const ns = toSec(now)
  if (s === null || ns === null) return null
  return Math.round((localDayStart(new Date(ns * 1000)) - localDayStart(new Date(s * 1000))) / 86400000)
}

export function fmtHm(t) {
  const s = toSec(t)
  if (s === null) return ''
  const d = new Date(s * 1000)
  return `${PAD(d.getHours())}:${PAD(d.getMinutes())}`
}

function fmtDate(t, now) {
  const s = toSec(t)
  if (s === null) return ''
  const d = new Date(s * 1000)
  const md = `${d.getMonth() + 1}月${d.getDate()}日`
  const ns = toSec(now)
  if (ns === null) return `${d.getFullYear()}年${md}`
  const n = new Date(ns * 1000)
  return d.getFullYear() === n.getFullYear() ? md : `${d.getFullYear()}年${md}`
}

function fmtDay(t, now) {
  const diff = dayDiff(t, now)
  if (diff === 0) return '今天'
  if (diff === 1) return '昨天'
  if (diff === -1) return '明天'
  return fmtDate(t, now)
}

export function fmtWhen(t, now) {
  const s = toSec(t)
  return s === null ? '' : `${fmtDay(s, now)} ${fmtHm(s)}`
}

export function fmtShortWhen(t, now) {
  const s = toSec(t)
  if (s === null) return ''
  return dayDiff(s, now) === 0 ? fmtHm(s) : fmtWhen(s, now)
}

export function fmtAgoParen(t, now) {
  const s = toSec(t)
  const ns = toSec(now)
  if (s === null || ns === null || dayDiff(s, ns) !== 0) return ''
  const deltaMin = Math.floor((ns - s) / 60)
  if (deltaMin < 0) return ''
  if (deltaMin < 1) return '（刚刚）'
  if (deltaMin < 60) return `（${deltaMin} 分钟前）`
  return `（${Math.floor(deltaMin / 60)} 小时前）`
}

export function fmtDayGroupTitle(t, now) {
  const diff = dayDiff(t, now)
  const date = fmtDate(t, now)
  if (!date) return ''
  if (diff === 0) return `今天 · ${date}`
  if (diff === 1) return `昨天 · ${date}`
  return date
}

export function expiryText(expires, now) {
  const t = toSec(expires)
  const n = toSec(now)
  if (t === null) return ''
  if (n === null) return `${fmtWhen(t, null)} 失效`
  const left = t - n
  if (left <= 0) return '已经失效'
  const m = Math.ceil(left / 60)
  return `${m < 120 ? `${m} 分钟` : `${Math.round(left / 3600)} 小时`}内有效（${fmtWhen(t, n)} 失效）`
}

export function snapSeconds(snap) {
  if (snap && typeof snap.time === 'number') return snap.time
  const m = /^code-(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z-/.exec((snap && snap.name) || '')
  return m ? Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6]) / 1000 : null
}

export function snapLabel(snap, now) {
  const sec = snapSeconds(snap)
  const base = sec === null ? (snap && snap.name) || '' : fmtWhen(sec, now)
  return snap && snap.complete === false ? `${base}（不完整）` : base
}

// ---------- 路径与浏览项 ----------

export const joinPath = (dir, name) => (dir === '/' ? '' : dir) + '/' + name
export const parentPath = (p) => {
  const i = p.lastIndexOf('/')
  return i <= 0 ? '/' : p.slice(0, i)
}
export const baseName = (p) => p.slice(p.lastIndexOf('/') + 1) || '/'
export const isUnder = (p, root) => p === root || p.startsWith(root === '/' ? '/' : root + '/')
export const relOf = (root, abs) => (abs === root ? '' : abs.slice(root === '/' ? 1 : root.length + 1))

export function pathSegments(p) {
  const s = String(p ?? '')
  const parts = s.split('/')
  return parts.map((text, idx) => ({ text, slashAfter: idx < parts.length - 1 }))
}

export function crumbs(root, cwd) {
  const out = [{ label: root, path: root }]
  if (!isUnder(cwd, root) || cwd === root) return out
  let acc = root
  for (const part of relOf(root, cwd).split('/')) {
    acc = joinPath(acc, part)
    out.push({ label: part, path: acc })
  }
  return out
}

// 第一期浏览第一层：以现有已保存的 units 为备份项，名字取最后一级（同名时附上一级区分）
export function backupItemsFromUnits(units) {
  const list = (units || []).map((u) => ({ path: u.path, name: baseName(u.path) }))
  const counts = new Map()
  for (const it of list) counts.set(it.name, (counts.get(it.name) || 0) + 1)
  return list.map((it) => ({
    ...it,
    name: counts.get(it.name) > 1 ? `${baseName(parentPath(it.path))}/${it.name}` : it.name,
  }))
}

export function backupItemOf(items, path) {
  if (!path) return null
  return (items || []).find((it) => isUnder(path, it.path)) || null
}

export function browseBreadcrumbs(items, cwd) {
  const out = [{ label: '全部备份项', path: '', isHome: true }]
  const it = backupItemOf(items, cwd)
  if (!it) return out
  out.push({ label: it.name, path: it.path, isHome: false })
  if (cwd === it.path) return out
  let acc = it.path
  for (const part of relOf(it.path, cwd).split('/').filter(Boolean)) {
    acc = joinPath(acc, part)
    out.push({ label: part, path: acc, isHome: false })
  }
  return out
}

export function splitRelDirFile(rel) {
  if (!rel) return { dir: '', name: '' }
  const i = rel.lastIndexOf('/')
  return i < 0 ? { dir: '', name: rel } : { dir: rel.slice(0, i + 1), name: rel.slice(i + 1) }
}

// 与 vault_web/server.py（X-Restore-Snapshot）和 system/code-vault-restore 写入位置保持一致：/data/restore/<snap>/<原路径>
export function restoreTargetPath(snap, absPath) {
  const name = typeof snap === 'string' ? snap : snap && snap.name ? snap.name : ''
  const clean = absPath.startsWith('/') ? absPath : `/${absPath}`
  return name ? `/data/restore/${name}${clean}` : `/data/restore${clean}`
}

export function apiUrl(path, params) {
  const q = Object.entries(params || {})
    .filter(([, v]) => v !== undefined && v !== null)
    .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(v)}`)
    .join('&')
  return q ? `${path}?${q}` : path
}

export function wizardSteps(join) {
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
const CODE_EXT = /\.(js|ts|jsx|tsx|css|html?|py|sh|json|ya?ml|toml|rs|go|c|h|cpp|java|sql)$/i
export const TEXT_EXT = /\.(md|txt|json|ya?ml|toml|ini|cfg|conf|log|csv|py|js|ts|jsx|tsx|sh|css|html?|rs|go|c|h|cpp|java|sql)$/i

export function entryIcon(e) {
  if (e.type === 'dir') return e.unreadable ? 'i-lock' : 'i-folder'
  if (e.sensitive) return 'i-lock'
  if (e.type === 'link') return 'i-link'
  if (IMAGE_EXT.test(e.name)) return 'i-image'
  if (CODE_EXT.test(e.name)) return 'i-code'
  if (TEXT_EXT.test(e.name)) return 'i-text'
  return 'i-file'
}

// ---------- 勾选规范形（完整复用现网算法，逐条对应 system/code_vault_common.py） ----------

const isDirName = (n) => n.endsWith('/')
const relName = (rel, isDir) => rel + (isDir ? '/' : '')
const relUnder = (path, base) => (path.startsWith(base + '/') ? path.slice(base.length + 1) : null)

export function cloneSel(sel) {
  const g = (sel && sel.globals) || {}
  return {
    globals: { exclude: [...(g.exclude || [])], keep_env: !!g.keep_env, respect_gitignore: !!g.respect_gitignore },
    units: ((sel && sel.units) || []).map((u) => ({
      path: u.path,
      include: u.include ? [...u.include] : null,
      exclude: [...(u.exclude || [])],
    })),
  }
}

const unitOf = (units, path) => units.find((u) => u.path === path || relUnder(path, u.path) !== null) || null

function nameMatches(name, rel, isDir) {
  const body = name.replace(/\/+$/, '')
  if (rel === body) return isDir || !name.endsWith('/')
  return rel.startsWith(body + '/')
}

function includeMatches(name, rel, isDir) {
  if (name.endsWith('/')) return (rel === name.slice(0, -1) && isDir) || rel.startsWith(name)
  return rel === name && !isDir
}

export function covered(path, units, isDir) {
  const u = unitOf(units, path)
  if (!u) return false
  const rel = relUnder(path, u.path)
  if (rel === null) return isDir
  if (u.include !== null && !u.include.some((n) => includeMatches(n, rel, isDir))) return false
  return !u.exclude.some((n) => nameMatches(n, rel, isDir))
}

export function draftCheck(units, path, isDir) {
  const u = unitOf(units, path)
  if (!u) return units.some((x) => relUnder(x.path, path) !== null) ? 'partial' : 'none'
  const rel = relUnder(path, u.path)
  if (rel === null) return !isDir ? 'none' : u.include !== null || u.exclude.length ? 'partial' : 'all'
  if (!covered(path, [u], isDir)) return 'none'
  if (isDir && u.exclude.some((n) => n.startsWith(rel + '/'))) return 'partial'
  return 'all'
}

export const isUnitDir = (units, path, isDir) => isDir && units.some((u) => u.path === path)

export function shownCheck(entry, path, saved, draft) {
  if (entry && entry.check === 'blocked') return 'blocked'
  const isDir = !!entry && entry.type === 'dir'
  const before = draftCheck(saved.units, path, isDir)
  const after = draftCheck(draft.units, path, isDir)
  return entry && entry.check && before === after ? entry.check : after
}

export function cpCmp(a, b) {
  const A = Array.from(a)
  const B = Array.from(b)
  for (let i = 0; i < A.length && i < B.length; i++) {
    const d = A[i].codePointAt(0) - B[i].codePointAt(0)
    if (d) return d
  }
  return A.length - B.length
}

const uniqSorted = (xs) => [...new Set(xs)].sort(cpCmp)

export function canonSel(sel) {
  const s = cloneSel(sel)
  s.globals.exclude = uniqSorted(s.globals.exclude)
  for (const u of s.units) {
    if (u.include) u.include = uniqSorted(u.include)
    u.exclude = uniqSorted(u.exclude)
  }
  s.units.sort((a, b) => cpCmp(a.path, b.path))
  return s
}

export const sameSel = (a, b) => JSON.stringify(canonSel(a)) === JSON.stringify(canonSel(b))

const RANK = { none: 0, partial: 1, all: 2 }

function diffLabel(r, saved) {
  if (r.after === 'none') return '不再同步'
  if (r.before === 'partial') return '全部勾选'
  if (r.before === 'all') return '部分不再同步'
  const u = unitOf(saved.units, r.path)
  const rel = u ? relUnder(r.path, u.path) : null
  const was = rel !== null && u.exclude.some((n) => nameMatches(n, rel, r.isDir))
  return (was ? '恢复同步' : '新增') + (r.after === 'partial' ? '一部分' : '')
}

export function selDiff(saved, draft) {
  const bounds = new Map()
  const note = (p, isDir) => {
    if (!bounds.has(p)) bounds.set(p, isDir)
  }
  for (const s of [saved, draft]) {
    for (const u of s.units) {
      note(u.path, true)
      for (const n of [...(u.include || []), ...u.exclude]) note(joinPath(u.path, n.replace(/\/$/, '')), isDirName(n))
    }
  }
  const rows = [...bounds]
    .map(([path, isDir]) => ({ path, isDir, before: draftCheck(saved.units, path, isDir), after: draftCheck(draft.units, path, isDir) }))
    .filter((r) => r.before !== r.after)
  const inside = (r, a) => a.path !== r.path && isUnder(r.path, a.path)
  const kept = rows.filter((r) => !rows.some((a) => inside(r, a) && a.after !== 'partial'))
  return kept
    .filter((r) => !((r.before === 'partial' || r.after === 'partial') && kept.some((d) => inside(d, r))))
    .map((r) => ({ ...r, add: RANK[r.after] > RANK[r.before], label: diffLabel(r, saved) }))
    .sort((a, b) => cpCmp(a.path, b.path))
}

export function changeLists(rows, dry) {
  if (!dry) return { places: rows, ops: [] }
  const place = (path, add, label) => rows.find((r) => r.add === add && r.path === path) || { path, add, label }
  const places = [...dry.widened.map((p) => place(p, true, '备份范围有扩大')), ...dry.narrowed.map((p) => place(p, false, '不再同步'))].sort((a, b) =>
    cpCmp(a.path, b.path),
  )
  return { places, ops: rows.filter((r) => !places.includes(r)) }
}

const GLOB = /[*?[\]{}]/
const CONTROL = /[\u0000-\u001f\u007f]/

function selectionError(s) {
  if (!s.units.length) return { error: 'last_unit' }
  for (const u of s.units) {
    if (GLOB.test(u.path)) return { error: 'invalid', message: '路径里带 * ? [ ] { } 的文件夹不能单独勾选，请勾选不带这些字符的上层文件夹' }
    if (u.path.includes('\\')) return { error: 'invalid', message: '名字里有反斜杠（\\）的文件夹不能单独勾选，请勾选它的上一层文件夹' }
    if (CONTROL.test(u.path) || [...(u.include || []), ...u.exclude].some((n) => CONTROL.test(n))) {
      return { error: 'invalid', message: '名字里有控制字符，不能单独勾选，请勾选上层文件夹' }
    }
  }
  return null
}

function toggleRaw(sel, root, path, isDir, on) {
  const s = cloneSel(sel)
  let units = s.units
  let u = unitOf(units, path)
  const rel = u ? relUnder(path, u.path) : null
  if (u && rel === null && !isDir) {
    if (!on) return { sel: s }
    u = null
  }
  if (on && u && rel === null) {
    u.include = null
    u.exclude = []
  } else if (on && u) {
    if (u.include !== null && !u.include.some((n) => includeMatches(n, rel, isDir))) {
      const k = rel.indexOf('/')
      const top = k < 0 ? rel : rel.slice(0, k)
      u.include.push(k >= 0 || isDir ? top + '/' : top)
    }
    u.exclude = u.exclude.filter((n) => !(nameMatches(n, rel, isDir) || (isDir && n.startsWith(rel + '/'))))
  } else if (on && (path === root || relUnder(path, root) === null)) {
    return { error: 'invalid' }
  } else if (on && isDir) {
    units = units.filter((x) => relUnder(x.path, path) === null)
    units.push({ path, include: null, exclude: [] })
  } else if (on) {
    const parent = parentPath(path)
    if (parent === root) return { error: 'root_level_file' }
    const below = units.filter((x) => relUnder(x.path, parent) !== null)
    if (below.some((x) => parentPath(x.path) !== parent || x.include !== null)) return { error: 'nested_unit' }
    units = units.filter((x) => relUnder(x.path, parent) === null)
    units.push({
      path: parent,
      include: [...below.map((x) => baseName(x.path) + '/'), baseName(path)],
      exclude: below.flatMap((x) => x.exclude.map((n) => `${baseName(x.path)}/${n}`)),
    })
  } else if (!u) {
    units = units.filter((x) => relUnder(x.path, path) === null)
  } else if (rel === null) {
    units = units.filter((x) => x !== u)
  } else if (covered(path, [u], isDir)) {
    const top = (u.include || []).find((n) => n === relName(rel, isDir))
    if (top !== undefined) u.include = u.include.filter((n) => n !== top)
    else u.exclude.push(relName(rel, isDir))
    if (!covered(path, [u], true)) u.exclude = u.exclude.filter((n) => n === rel + '/' || !n.startsWith(rel + '/'))
    if (u.include && !u.include.length) units = units.filter((x) => x !== u)
  }
  s.units = units
  return selectionError(s) || { sel: s }
}

export function toggleSel(sel, root, path, isDir, on) {
  const r = toggleRaw(sel, root, path, isDir, on)
  return r.sel ? { sel: canonSel(r.sel) } : r
}

// ---------- 显示文案辅助（不硬编码保留天数/频率/有效期） ----------

const NO_TOTAL = '不单独统计：只统计备份项的总量'

export function sizeCell(e, chk, unit) {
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

export function entryNote(e, chk) {
  const ex = e.excluded
  const rule = ex && ex.rule ? ex.rule : ''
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

export function footSummary(sel) {
  if (!sel || !sel.items) return '还没有选择任何内容'
  let t = `已选 ${sel.items} 项`
  if (typeof sel.bytes === 'number') t += ` · 约 ${fmtSize(sel.bytes)}`
  if (typeof sel.files === 'number') t += ` · ${fmtCount(sel.files)} 个文件`
  if (typeof sel.bytes === 'number' || typeof sel.files === 'number') t += '（上一轮统计）'
  if (sel.pending_items) t += ` + ${sel.pending_items} 项待统计`
  return t
}

export function usageInfo(u) {
  if (!u || typeof u.used !== 'number') return null
  const pct = typeof u.percent === 'number' ? `（${Math.round(u.percent)}%）` : ''
  const used = fmtSize(u.used)
  const detail = `${used}${typeof u.quota === 'number' ? ` / ${fmtSize(u.quota)}` : ''}${pct}`
  const text = `保险库已用 ${detail}`
  if (u.stopped) return { used, detail, text, tone: 'bad', alert: '保险库空间达到停止阈值，已停止备份；已有的时间点不会被删除', short: '保险库空间达到停止阈值，已停止备份' }
  if (u.warn) {
    const alert = `保险库空间已用${typeof u.percent === 'number' ? ` ${Math.round(u.percent)}%` : '得较多'}，接近上限`
    return { used, detail, text, tone: 'off', alert, short: alert }
  }
  return { used, detail, text, tone: '', alert: '', short: '' }
}

export function noticeText(n) {
  if (!n || typeof n !== 'object') return ''
  const p = n.path
  const aff = (n.affected || []).join('、')
  switch (n.code) {
    case 'restore_deletes':
      return `重新勾选 ${p} 会恢复整个文件夹。停止同步期间在电脑上删掉的文件，也会从最新备份里删掉（以前的时间点仍然保留），可能出现「删除较多」的提醒。`
    case 'adds_whole':
      return `勾选里面的一项时，会加入整个 ${p}；保存后可以再取消不要的项。`
    case 'absorbs_excludes':
      return `勾选 ${p} 会备份它下面的全部内容，${aff} 里之前取消的项会恢复。`
    case 'merge_gitignore':
      return `${aff} 会并入 ${p}，${p} 的 .gitignore 规则也会作用到它们里面。`
    default:
      return ''
  }
}

export const LOCAL_ERRORS = {
  root_level_file: '根目录下的单个文件暂不支持，请勾选所在的文件夹',
  last_unit: '至少保留一项',
  nested_unit: '请勾选上层文件夹',
  invalid: '根目录本身不能勾选，请勾选里面的文件夹',
}

// retention：总览给的保留规则原文（宿主机程序里写死的那一条，页面不写天数）
export function retentionText(retention, short = false) {
  if (short) return '取消勾选只是以后不再同步，已有备份照常保留。'
  // retention 里已经说了备份怎么删（只能在 PVE 上用命令），这里不再另说一遍
  return retention
    ? `取消勾选只表示以后不再同步。已有的备份照常保留：${retention}`
    : '取消勾选只表示以后不再同步。已有的备份照常保留，页面上不能删除备份。'
}

export function appliedText(sel) {
  if (!sel || !sel.revision) return ''
  if (sel.pending_revision !== null && sel.pending_revision !== undefined) return '勾选在下一次成功备份时生效'
  return sel.applied_revision === sel.revision ? '勾选已生效' : ''
}

export const pcRoot = (c) => (c && Array.isArray(c.roots) && c.roots.length === 1 ? c.roots[0] : null)

export const HISTORY_PARTIAL = '这一层的「已停止同步」标注不完整，有些项可能没有标出来。'

export const truncatedText = (live, listed) =>
  live
    ? `这个文件夹超过 ${fmtCount(listed)} 项，只列出按名称排序的前 ${fmtCount(listed)} 项。`
    : `这个文件夹在这个时间点里超过 ${fmtCount(listed)} 项，只列出按名称排序的前 ${fmtCount(listed)} 项。`

export function joinedInfo(c) {
  if (!c) return { text: '正在读取这台电脑在 PVE 上的勾选…', items: null }
  const items = (c.selection && c.selection.items) || 0
  return items
    ? { text: `PVE 上已经保存了这台电脑的勾选：${items} 项，按原来的勾选继续备份`, items }
    : { text: '还没有勾选任何内容，什么都不会备份', items: 0 }
}

// ---------- 电脑的问题和该做什么（ppwiki #43，样式稿 A：问题出在哪里就在哪里说） ----------

export const SSH_RESTART_CMD = 'sudo systemctl restart ssh'
// 在 PVE 主机上看定时备份在不在跑（超过一天没成功、又没有失败记录时给出）
export const PVE_TIMER_CMDS = ['systemctl status code-vault-snap.timer', 'journalctl -u code-vault-snap -n 50']
// 电脑开着但拒绝了 PVE：授权或备份程序坏了，要在电脑上运行一次修复命令
const REFUSED_CODES = ['config_auth', 'rsync_auth']
// 同步容器停了：所有电脑一起停，顶部横幅说明，状态行不再重复
const CONTAINER_DOWN = 'sync_container_down'

const sentence = (s) => (s && !/[。！？]$/.test(s) ? `${s}。` : s || '')

// 一段时长的大白话（只用来显示「已经多久没成功」，提醒阈值由后端决定）
export function fmtSpan(sec) {
  if (typeof sec !== 'number' || !Number.isFinite(sec) || sec < 0) return ''
  const m = Math.floor(sec / 60)
  if (m < 60) return `${Math.max(m, 1)} 分钟`
  const hrs = Math.floor(m / 60)
  return hrs < 48 ? `${hrs} 小时` : `${Math.floor(hrs / 24)} 天`
}

// 状态行里这台电脑的提示：{ tone, icon, title, text, action }；没有要说的返回 null。
// action：ssh（给 restart ssh 命令）| fix（修复命令按钮）| retry | backup | pve（PVE 上看定时备份）| null
export function pcNotice(c, now, { rooted = true, snapsCount = 0, quotaStopped = false } = {}) {
  if (!c) return null
  const info = stateInfo(c.online ? c.state : 'offline')
  let note = null
  if (!c.online) {
    const seen = c.last_seen ? `从 ${fmtShortWhen(c.last_seen, now)} 后没联系上。` : ''
    const extra = rooted ? '已有的时间点照常能看、能恢复；可以取消已勾选的内容，新增勾选要等电脑上线。' : ''
    note = {
      tone: 'off',
      icon: 'i-plug',
      title: `${c.name} 离线。`,
      text: `${sentence(c.reason)}${seen}先看看电脑有没有开机、联网，恢复后会自动接着备份。${extra}`,
      action: 'ssh',
    }
  } else if (REFUSED_CODES.includes(c.error_code)) {
    note = {
      tone: 'bad',
      icon: 'i-ban',
      title: `${c.name} 拒绝了 PVE 的连接。`,
      text: `${sentence(c.reason)}电脑开着，但备份用的授权或程序坏了，不会自己恢复。在 ${c.name} 上运行一次修复命令，已有的历史不受影响。`,
      action: 'fix',
    }
  } else if (c.error_code === CONTAINER_DOWN || quotaStopped) {
    note = null
  } else if (['failed', 'partial', 'stale'].includes(c.state)) {
    const tail = snapsCount ? `已有的 ${snapsCount} 个时间点不受影响。` : ''
    note = { tone: info.tone, icon: info.icon, title: `${info.label}：`, text: `${sentence(c.reason)}${tail}`, action: 'retry' }
  } else if (c.state === 'waiting') {
    note = { tone: 'mute', icon: 'i-wait', title: '', text: sentence(c.reason || '等待第一轮备份'), action: 'backup' }
  }

  // 超过一天没有成功的一轮（后端判断，给 stale_alert）：提醒放在最前面，原来的「该做什么」照旧跟在后面；
  // 下一轮成功后后端不再给，提醒自己消失，页面不做「知道了」
  const stale = c.stale_alert
  if (!stale) return note
  const last = toSec(stale.last_success)
  const n = toSec(now)
  const title = last !== null && n !== null ? `已经 ${fmtSpan(n - last)}没有备份成功。` : `${c.name} 加入以来还没有备份成功过。`
  const text =
    (last !== null ? `上次成功 ${fmtWhen(last, n)}。` : '') +
    (stale.last_error ? `最近一次原因：${sentence(stale.last_error)}` : '没有失败记录，可能是 PVE 上的定时备份没在跑。')
  const action = stale.last_error ? (note ? note.action : null) : 'pve'
  return { tone: note && note.tone === 'bad' ? 'bad' : 'off', icon: 'i-clock', title, text, action }
}

// 顶部横幅：同步容器停了（后端原因里带着要在 PVE 上运行的 pct start 命令，取出来给复制按钮）
export function containerAlert(computers) {
  const c = (computers || []).find((x) => x && x.error_code === CONTAINER_DOWN)
  if (!c) return null
  const reason = c.reason || ''
  const m = /\bpct start \d+\b/.exec(reason)
  return { reason, command: m ? m[0] : null }
}
