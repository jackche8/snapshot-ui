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
// 「今天」「昨天」「12 月 11 日」「2025 年 1 月 2 日」
function fmtDay(t, now) {
  const s = toSec(t)
  if (s === null) return ''
  const d = new Date(s * 1000), n = new Date(((toSec(now) !== null ? toSec(now) : Date.now() / 1000)) * 1000)
  const day = (x) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime()
  const diff = Math.round((day(n) - day(d)) / 86400000)
  if (diff === 0) return '今天'
  if (diff === 1) return '昨天'
  const md = `${d.getMonth() + 1} 月 ${d.getDate()} 日`
  return d.getFullYear() === n.getFullYear() ? md : `${d.getFullYear()} 年 ${md}`
}
function fmtWhen(t, now) {
  const s = toSec(t)
  return s === null ? '' : `${fmtDay(s, now)} ${fmtHm(s)}`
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
// 页面按 §4.3 把一次点击改成新的规范形；是否接受由后端的 canonical_selection 判定（保存前先 dry_run）。
const isDirName = (n) => n.endsWith('/')
const relName = (rel, isDir) => rel + (isDir ? '/' : '')
const topName = (rel, isDir) => { const i = rel.indexOf('/'); return i < 0 ? relName(rel, isDir) : rel.slice(0, i + 1) }
function cloneSel(sel) {
  const g = (sel && sel.globals) || {}
  return {
    globals: { exclude: [...(g.exclude || [])], keep_env: !!g.keep_env, respect_gitignore: !!g.respect_gitignore },
    units: ((sel && sel.units) || []).map((u) => ({ path: u.path, include: u.include ? [...u.include] : null, exclude: [...(u.exclude || [])] })),
  }
}
const unitOf = (units, path) => units.find((u) => isUnder(path, u.path)) || null
const inInclude = (u, rel, isDir) => u.include === null || u.include.includes(topName(rel, isDir))
function inExclude(u, rel, isDir) {
  const me = relName(rel, isDir)
  return u.exclude.some((e) => e === me || (isDirName(e) && rel.startsWith(e)))
}
// 按规范形算出的三态（不知道电脑上的规则，所以没有 blocked；blocked 只来自实时列表）
function draftCheck(units, path, isDir) {
  const u = unitOf(units, path)
  if (!u) return units.some((x) => x.path !== path && isUnder(x.path, path)) ? 'partial' : 'none'
  if (u.path === path) return u.include !== null || u.exclude.length ? 'partial' : 'all'
  const rel = relOf(u.path, path)
  if (!inInclude(u, rel, isDir) || inExclude(u, rel, isDir)) return 'none'
  if (isDir && u.exclude.some((e) => e.startsWith(rel + '/'))) return 'partial'
  return 'all'
}
// 这一项本身是不是单元或 include 项：第一期只有这一层有上一轮统计的大小（§5）
function isTopItem(units, path, isDir) {
  const u = unitOf(units, path)
  if (!u) return false
  if (u.path === path) return true
  const rel = relOf(u.path, path)
  return u.include !== null && !rel.includes('/') && u.include.includes(relName(rel, isDir))
}
// 显示的三态：没有改动时以后端给的为准；页面上改过的，按改后的规范形算。
function shownCheck(entry, path, saved, draft) {
  if (entry && entry.check === 'blocked') return 'blocked'
  const isDir = !!entry && entry.type === 'dir'
  const before = draftCheck(saved.units, path, isDir), after = draftCheck(draft.units, path, isDir)
  return entry && entry.check && before === after ? entry.check : after
}
const byPath = (a, b) => (a.path < b.path ? -1 : a.path > b.path ? 1 : 0)
function toggleSel(sel, root, path, isDir, on) {
  const s = cloneSel(sel)
  const u = unitOf(s.units, path)
  const drop = (pred) => { s.units = s.units.filter((x) => !pred(x)) }
  if (on) {
    if (u) {
      if (u.path === path) { u.include = null; u.exclude = []; return { sel: s } }
      const rel = relOf(u.path, path), me = relName(rel, isDir)
      if (!inInclude(u, rel, isDir)) u.include.push(topName(rel, isDir)) // 加入整个顶层项（adds_whole）
      // 重新勾选已取消的项：删掉那一条排除，整个恢复（restore_deletes）；部分勾选的文件夹：清掉里面的排除
      u.exclude = u.exclude.filter((e) => !(e === me || (isDirName(e) && rel.startsWith(e)) || (isDir && e.startsWith(rel + '/'))))
      return { sel: s }
    }
    if (path === root || !isUnder(path, root)) return { error: 'invalid' }
    if (isDir) { // 新单元；下面原有的单元全部吸收（absorbs_excludes）
      drop((x) => isUnder(x.path, path))
      s.units.push({ path, include: null, exclude: [] })
      s.units.sort(byPath)
      return { sel: s }
    }
    const p = parentPath(path)
    if (p === root) return { error: 'root_level_file' }
    const below = s.units.filter((x) => isUnder(x.path, p))
    if (below.some((x) => parentPath(x.path) !== p || x.include !== null)) return { error: 'nested_unit' }
    drop((x) => below.includes(x))
    s.units.push({ // 父目录成为 include 模式的单元；原来的直接子单元并进来（merge_gitignore）
      path: p,
      include: [...below.map((x) => baseName(x.path) + '/'), baseName(path)],
      exclude: below.flatMap((x) => x.exclude.map((e) => `${baseName(x.path)}/${e}`)),
    })
    s.units.sort(byPath)
    return { sel: s }
  }
  if (!u) drop((x) => isUnder(x.path, path)) // 部分勾选的上层：去掉下面所有单元
  else if (u.path === path) drop((x) => x === u)
  else {
    const rel = relOf(u.path, path), me = relName(rel, isDir)
    if (u.include !== null && !rel.includes('/') && u.include.includes(me)) {
      u.include = u.include.filter((n) => n !== me)
      if (isDir) u.exclude = u.exclude.filter((e) => !e.startsWith(me))
      if (!u.include.length) drop((x) => x === u)
    } else {
      u.exclude = u.exclude.filter((e) => !(isDir && e.startsWith(rel + '/')))
      u.exclude.push(me)
    }
  }
  if (!s.units.length) return { error: 'last_unit' }
  return { sel: s }
}

// ------------------------------------------------------------------------ 显示（设计 §5 的调整）
// 文件夹的大小：已勾选的单元和 include 项显示上一轮统计；新勾选的「下一轮统计」；未勾选「—」；单元里的子文件夹第一期「—」。
function sizeCell(e, chk, top) {
  if (e.type === 'file') return { text: fmtSize(e.size) }
  if (e.type === 'link') return { text: '链接' }
  if (e.type !== 'dir') return { text: '' }
  const st = e.stats
  const when = st ? `上一轮备份（${fmtHm(st.at)}）时统计` : ''
  if (chk === 'partial') return st ? { text: `已选部分 约 ${fmtSize(st.bytes)}`, short: `约 ${fmtSize(st.bytes)}`, title: `已选部分：${when}，只算已备份的部分` } : { text: '—', title: '下一轮备份时统计' }
  if (chk === 'all') {
    if (st) return { text: `约 ${fmtSize(st.bytes)} · ${fmtCount(st.files)} 个文件`, short: `约 ${fmtSize(st.bytes)}`, title: when }
    if (top) return { text: '下一轮统计', title: '保存后，下一轮备份时统计', faint: true }
    return { text: '—', title: '只统计勾选的那一层文件夹的大小' }
  }
  if (chk === 'blocked') return { text: '—', title: '不会备份' }
  return { text: '—', title: '勾选并保存后，下一轮备份时统计' }
}
// 名字下面的一行说明
function entryNote(e, chk) {
  const ex = e.excluded, rule = ex && ex.rule ? ex.rule : ''
  if (chk === 'all' && ex && ex.by !== 'dir_rule') return `已勾选（会盖过${ex.by === 'gitignore' ? ' .gitignore 规则' : '内置规则'} ${rule}）`.replace(' ）', '）')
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
  if (u.stopped) return { text, tone: 'failed', alert: '保险库空间已满，已停止备份；已有的时间点不会被删除', short: '保险库空间已满，已停止备份' }
  if (u.warn) {
    const alert = `保险库空间已用${typeof u.percent === 'number' ? ` ${Math.round(u.percent)}%` : '得较多'}，接近上限`
    return { text, tone: 'stale', alert, short: alert }
  }
  return { text, tone: '', alert: '', short: '' }
}
// dry_run 返回的提示（契约里只有代码，没有路径；改动清单另外列出）
const NOTICE_TEXT = {
  absorbs_excludes: '勾选上层文件夹会备份它下面的全部内容，之前在里面取消的项会恢复。',
  restore_deletes: '重新勾选之前取消的内容，会恢复整个文件夹。停止同步期间在电脑上删掉的文件，也会从最新备份里删掉（以前的时间点仍然保留），可能出现「删除较多」的提醒。',
  adds_whole: '勾选文件夹里的一项时，会加入它所在的整个顶层文件夹；保存后可以再取消不要的项。',
  merge_gitignore: '合并后，上层文件夹的 .gitignore 规则也会作用到原来单独勾选的文件夹里面。',
}
const noticeText = (code) => NOTICE_TEXT[code] || ''
// 页面自己在点击时就能看出来的（与后端同名错误码），用后端契约里的同一句话
const LOCAL_ERRORS = {
  root_level_file: '根目录下的单个文件暂不支持，请勾选所在的文件夹',
  last_unit: '至少保留一项',
  nested_unit: '请勾选上层文件夹',
  invalid: '根目录本身不能勾选，请勾选里面的文件夹',
}
const KEEP = '取消勾选只表示以后不再同步。已有的备份照常保留：最近 7 天的时间点全部保留，之后每天一份，保留到 30 天。页面上不能删除备份。'
const KEEP_SHORT = '取消勾选只是以后不再同步，已有备份照常保留（7 天全部，之后每天一份到 30 天）。'

if (typeof module !== 'undefined' && module.exports) {
  module.exports = { stateInfo, fmtSize, fmtCount, toSec, fmtHm, fmtDay, fmtWhen, snapSeconds, snapLabel, joinPath, parentPath,
    baseName, isUnder, relOf, absOf, crumbs, apiUrl, wizardSteps, entryIcon, cloneSel, draftCheck, isTopItem, shownCheck,
    toggleSel, sizeCell, entryNote, footSummary, usageInfo, noticeText, NOTICE_TEXT, LOCAL_ERRORS, KEEP, KEEP_SHORT }
}

// ======================================================================== 页面
if (typeof document !== 'undefined') (() => {
  const $app = document.getElementById('app'), $layer = document.getElementById('layer'), $toast = document.getElementById('toast')
  const SVG = 'http://www.w3.org/2000/svg'
  const S = {
    started: false, computers: [], pc: null, live: true, snaps: [], snap: null, cwd: null, file: null, preview: null, versions: null,
    lists: new Map(), sel: null, selError: null, draft: null, changes: new Map(), exp: new Set(), mview: 'list', saving: false, join: null,
  }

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
  const btn = (cls, ic, label, onclick, extra) => h('button', { type: 'button', class: 'btn ' + cls, onclick, title: label, ...(extra || {}) },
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
    constructor(status, code, message) { super(message); this.status = status; this.code = code }
  }
  async function api(method, path, body) {
    let resp
    try {
      resp = await fetch(path, {
        method, credentials: 'same-origin', cache: 'no-store',
        headers: { 'X-Requested-With': 'vault-web', ...(body ? { 'Content-Type': 'application/json' } : {}) },
        body: body ? JSON.stringify(body) : undefined,
      })
    } catch (_) {
      throw new ApiError(0, 'network', '连不上保险库页面的服务')
    }
    let data = null
    try { data = await resp.json() } catch (_) { /* 不是 JSON */ }
    const err = data && data.error
    const code = err && typeof err === 'object' ? err.code : null
    const message = err && typeof err === 'object' ? err.message : typeof err === 'string' ? err : `请求失败（${resp.status}）`
    if (resp.status === 401 && path !== '/api/login') { showLogin(); throw new ApiError(401, 'unauthorized', message) }
    if (!resp.ok || resp.status === 202) throw new ApiError(resp.status, code, message)
    return data || {}
  }
  const get = (path, params) => api('GET', apiUrl(path, params))
  const post = (path, body) => api('POST', path, body || {})

  // ---------- 数据 ----------
  const comp = () => S.computers.find((c) => c.name === S.pc) || null
  const rootOf = (c) => (c && c.roots && c.roots[0]) || '/'
  const keyOf = (path) => `${S.pc}\n${S.live ? 'live' : S.snap}\n${path}`
  const listOf = (path) => S.lists.get(keyOf(path)) || null
  const savedSel = () => (S.sel ? S.sel.selection : { units: [] })
  const draftSel = () => S.draft || savedSel()
  const editable = () => !!(S.sel && S.draft)
  const offline = () => { const c = comp(); return !!c && !c.online }
  const showChecks = () => editable() && (S.live || offline())
  const entryAt = (path) => { const L = listOf(parentPath(path)); return L && L.entries ? L.entries.find((e) => e.name === baseName(path)) || null : null }

  async function loadOverview() {
    try {
      const data = await get('/api/overview')
      S.computers = data.computers || []
      if (S.pc && !comp()) { S.pc = null; S.mview = 'list' }
      const c = comp()
      if (c && !c.online && S.live) goHistory('电脑离线，已切到最近的时间点')
      render()
    } catch (e) {
      if (e.status !== 401) toast(e.message, true)
    }
  }
  async function loadSelection() {
    const name = S.pc
    try {
      const data = await get('/api/selection', { source: name })
      if (S.pc !== name) return
      S.sel = data; S.selError = null; S.draft = cloneSel(data.selection); S.changes.clear()
    } catch (e) {
      if (S.pc !== name || e.status === 401) return
      S.sel = null; S.draft = null; S.selError = e.message
    }
    render()
  }
  async function loadSnaps() {
    const name = S.pc
    try {
      const data = await get('/api/snapshots', { source: name })
      if (S.pc === name) S.snaps = data.snapshots || []
    } catch (e) {
      if (S.pc === name && e.status !== 401) S.snaps = []
    }
  }

  async function selectPc(name) {
    S.pc = name
    const c = comp()
    S.cwd = rootOf(c); S.file = null; S.preview = null; S.versions = null
    S.exp = new Set([S.cwd]); S.lists.clear(); S.sel = null; S.draft = null; S.changes.clear(); S.snaps = []; S.snap = null
    S.live = !!c.online; S.mview = 'files'
    render()
    await Promise.all([loadSelection(), loadSnaps()])
    if (S.pc !== name) return
    if (!S.live) S.snap = S.snaps.length ? S.snaps[0].name : null
    openDir(S.cwd)
  }

  function goHistory(why) {
    S.live = false
    S.snap = S.snap || (S.snaps.length ? S.snaps[0].name : null)
    if (why) toast(why)
    refresh(false)
    if (S.file) openFile(S.file)
  }

  // 重新读取页面上看得见的文件夹：当前文件夹，和目录树里展开着的（它的上层都展开着）。
  // force=false 只读还没有的；force=true 全部重读，读的时候旧内容留在页面上。
  function refresh(force) {
    const c = comp()
    if (!c || !S.cwd) return
    const root = rootOf(c)
    const shown = (p) => { for (let q = p; q !== root; q = parentPath(q)) { if (q === '/' || !S.exp.has(parentPath(q))) return false } return true }
    const want = [S.cwd, ...[...S.exp].filter((p) => p !== S.cwd && isUnder(p, root) && shown(p))]
    for (const p of want) if (force || !listOf(p)) load(p)
  }

  function openDir(path) {
    S.cwd = path; S.file = null; S.preview = null; S.versions = null; S.mview = 'files'
    for (let p = path; ; p = parentPath(p)) { S.exp.add(p); if (p === rootOf(comp()) || p === '/') break }
    load(path)
  }

  async function load(path, more) {
    const c = comp()
    if (!c || (!S.live && !S.snap)) { render(); return }
    const key = keyOf(path), live = S.live, old = S.lists.get(key)
    S.lists.set(key, { ...(old && !old.error ? old : { entries: null }), loading: !more, more: !!more, error: null })
    render()
    let next
    try {
      if (live) {
        const data = await get('/api/live/ls', { source: c.name, root: '0', path: relOf(rootOf(c), path), cursor: more && old ? old.next : undefined })
        next = { entries: (more && old && old.entries ? old.entries : []).concat(data.entries), next: data.next_cursor, total: data.total, tooMany: data.too_many }
      } else {
        const data = await get('/api/ls', { source: c.name, snap: S.snap, path })
        next = { entries: data.entries, next: null, total: data.entries.length, tooMany: !!data.truncated }
      }
    } catch (e) {
      if (e.status === 401) return
      if (live && e.code === 'offline' && S.pc === c.name) {
        c.online = false
        S.lists.delete(key)
        goHistory('电脑离线，已切到最近的时间点')
        return
      }
      next = { entries: null, error: e }
    }
    S.lists.set(key, { ...next, loading: false, more: false })
    render()
  }

  async function openFile(path) {
    const c = comp()
    S.file = path; S.preview = null; S.versions = null; S.mview = 'preview'
    render()
    const live = S.live, snap = S.snap
    const same = () => S.file === path && S.live === live && S.snap === snap
    try {
      if (live) {
        const data = await get('/api/live/preview', { source: c.name, root: '0', path: relOf(rootOf(c), path) })
        if (same()) S.preview = { live: true, ...data }
      } else {
        get('/api/versions', { source: c.name, path }).then((v) => { if (same()) { S.versions = v.versions || []; render() } })
          .catch(() => { if (same()) { S.versions = []; render() } })
        const data = await get('/api/preview', { source: c.name, snap, path })
        if (same()) S.preview = data
      }
    } catch (e) {
      if (e.status === 401 || !same()) return
      if (live && e.code === 'offline') { c.online = false; goHistory('电脑离线，已切到最近的时间点'); return }
      S.preview = { error: e }
    }
    render()
  }

  function setView(v) {
    if (v === 'live') { if (offline()) return; S.live = true } else { S.live = false; S.snap = v }
    refresh(false)
    if (S.file) openFile(S.file); else render()
  }

  // ---------- 勾选 ----------
  function toggle(path, isDir, on) {
    if (!editable()) return
    if (on && !S.live) { toast('电脑离线，暂时只能取消勾选', true); render(); return }
    const r = toggleSel(S.draft, rootOf(comp()), path, isDir, on)
    if (r.error) { toast(LOCAL_ERRORS[r.error] || r.error, true); render(); return }
    S.draft = r.sel
    S.changes.set(path, { on, isDir })
    for (const [p, ch] of [...S.changes]) {
      if (draftCheck(savedSel().units, p, ch.isDir) === draftCheck(S.draft.units, p, ch.isDir)) S.changes.delete(p)
    }
    render()
  }
  function undo() { S.draft = cloneSel(savedSel()); S.changes.clear(); render() }

  async function save() {
    const c = comp()
    if (!c || !editable() || !S.changes.size || S.saving) return
    const body = { source: c.name, base_revision: S.sel.revision, selection: S.draft }
    S.saving = true; render()
    let dry
    try {
      dry = await post('/api/selection', { ...body, dry_run: true })
    } catch (e) {
      S.saving = false; render()
      if (e.status !== 401) saveRefused(e)
      return
    }
    S.saving = false; render()
    if ((dry.notices || []).length) confirmSave(c, body, dry.notices)
    else doSave(c, body)
  }
  async function doSave(c, body) {
    S.saving = true; render()
    try {
      const res = await post('/api/selection', body)
      if (S.pc === c.name) {
        S.sel = { ...S.sel, revision: res.revision, selection: cloneSel(body.selection) }
        S.draft = cloneSel(body.selection); S.changes.clear()
        staleLive(c.name)
      }
      toast(`已保存。下一轮备份（${fmtHm(res.applies_at)}）时生效`)
      loadOverview()
      if (S.pc === c.name && S.live) refresh(true)
    } catch (e) {
      if (e.status !== 401) saveRefused(e)
    } finally {
      S.saving = false; render()
    }
  }
  // 勾选变了以后，缓存的实时列表里的三态就旧了：看得见的马上重读，其余的下次展开时重读
  function staleLive(name) { for (const [k, L] of S.lists) if (k.startsWith(`${name}\nlive\n`)) L.stale = true }
  function saveRefused(e) {
    if (e.code === 'conflict') {
      const close = dialog('勾选已经在别处改过', 'i-info', h('div', null,
        h('p', null, e.message),
        h('p', { class: 'mute' }, '重新载入会丢掉这里还没保存的改动，然后显示 PVE 上现在保存的勾选。')),
      [btn('', null, '返回', () => close()), btn('pri', 'i-undo', '重新载入勾选', () => { close(); staleLive(S.pc); loadSelection().then(() => refresh(true)) })])
      return
    }
    toast(`未保存：${e.message}`, true)
  }
  function changeList() {
    return h('ul', { class: 'chg' }, [...S.changes].sort(([a], [b]) => (a < b ? -1 : 1)).map(([p, ch]) => h('li', null,
      h('span', { class: 'tag ' + (ch.on ? 'add' : 'del') }, ch.on ? '新增' : '不再同步'), h('span', { class: 'mono ell sp', title: p }, p))))
  }
  function confirmSave(c, body, notices) {
    const removes = [...S.changes.values()].some((ch) => !ch.on)
    const close = dialog(`保存 ${S.changes.size} 处改动`, 'i-save', h('div', null,
      changeList(),
      h('ul', { class: 'notes-list' }, notices.map((n) => h('li', null, icon('i-info', 's c-teal'), h('span', null, noticeText(n) || n)))),
      removes ? h('div', { class: 'keep' }, icon('i-shield', 's c-teal'), h('span', null, KEEP)) : null,
      h('p', { class: 'mute' }, c.next_round ? `保存后，下一轮备份（${fmtHm(c.next_round)}）时生效。` : '保存后，下一轮备份时生效。')),
    [btn('', null, '返回修改', () => close()), btn('pri', 'i-check', '保存', () => { close(); doSave(c, body) })])
  }

  async function backupNow() {
    const c = comp()
    if (!c) return
    try {
      const res = await post('/api/backup-now', { source: c.name })
      toast(res.note || '已请求备份')
    } catch (e) { if (e.status !== 401) toast(e.message, true) }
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
    if (S.mview === 'preview') { S.file = null; S.preview = null; S.versions = null; S.mview = 'files' } else S.mview = 'list'
    render()
  }
  function topBar() {
    const c = comp(), inside = S.mview !== 'list' && c
    return h('header', { class: 'top' },
      inside ? h('button', { type: 'button', class: 'btn ico plain only-m', title: '返回', 'aria-label': '返回', onclick: back }, icon('i-back')) : null,
      h('h1', null, h('span', { class: 'logo' + (inside ? ' only-d' : '') }, icon('i-shield')), h('span', { class: inside ? 'only-d' : '' }, '备份保险库'),
        inside ? h('span', { class: 'only-m ell' }, c.name) : null),
      h('span', { class: 'sp' }),
      btn('pri', 'i-plus', '添加电脑', () => openWizard()),
      icoBtn('i-out', '退出登录', logout))
  }

  // ---------- 左栏：电脑和目录树 ----------
  function stateChip(c) {
    const info = stateInfo(c.online || c.state === 'waiting' ? c.state : 'offline')
    return h('span', { class: 'chip ' + info.tone, title: c.reason ? `${info.label}：${c.reason}` : info.label }, icon(info.icon), info.label)
  }
  function side() {
    const kids = [h('div', { class: 'sh' }, icon('i-pc', 's'), h('span', { class: 'sp' }, `电脑 · ${S.computers.length} 台`))]
    for (const c of S.computers) {
      const on = c.name === S.pc, sel = c.selection || {}, use = usageInfo(c.vault_usage)
      const sub = [c.online ? '在线' : '离线', c.last_backup ? `上次 ${fmtWhen(c.last_backup)}` : '还没有备份',
        typeof sel.bytes === 'number' ? `已选 ${fmtSize(sel.bytes)}` : sel.items ? `已选 ${sel.items} 项` : null].filter(Boolean).join(' · ')
      kids.push(h('button', { type: 'button', class: 'pcrow' + (on ? ' on' : ''), 'aria-current': on ? 'true' : null, key: 'pc:' + c.name,
        onclick: () => selectPc(c.name) },
      h('span', { class: 'dot' + (c.online ? ' on' : ''), title: c.online ? '在线' : '离线' }), h('span', { class: 'nm ell' }, c.name), stateChip(c),
      h('span', { class: 'sub ell', title: sub }, sub),
      use && use.short ? h('span', { class: 'sub warnline ell c-' + use.tone, title: use.alert }, icon('i-disk', 's'), use.short) : null))
    }
    if (!S.computers.length) kids.push(h('div', { class: 'hint' }, '还没有电脑。点右上角的「添加电脑」。'))
    const c = comp()
    if (c) {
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
    const chk = showChecks() ? checkCell(path, entry, depth === 0) : null
    const rows = [h('div', { class: 'tr' + (S.cwd === path ? ' cur' : '') + (blocked ? ' ex' : ''), style: `--d:${depth}`, role: 'treeitem', 'aria-expanded': canExp ? String(open) : null },
      canExp ? h('button', { type: 'button', class: 'chev', 'aria-label': `${open ? '收起' : '展开'} ${baseName(path)}`, key: 'exp:' + path, onclick: () => {
        if (open) S.exp.delete(path); else { S.exp.add(path); const L0 = listOf(path); if (!L0 || L0.stale) { load(path); return } }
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
  // 复选框：三态；不能勾选的写明原因
  function checkCell(path, entry, isRoot) {
    const isDir = !entry || entry.type === 'dir'
    const chk = isRoot ? draftCheck(draftSel().units, path, true) : shownCheck(entry, path, savedSel(), draftSel())
    const name = baseName(path)
    if (chk === 'blocked') {
      const why = entryNote(entry, 'blocked')
      return h('span', { class: 'cbx', title: why, role: 'img', 'aria-label': `${name}：${why}` }, icon(entry.block_reason === 'root_level_file' ? 'i-info' : 'i-ban', 's c-faint'))
    }
    let why = ''
    if (isRoot) why = '根目录本身不能勾选，请勾选里面的文件夹'
    else if (chk === 'none' && !S.live) why = '电脑离线，暂时只能取消勾选'
    else if (chk === 'all' && toggleSel(draftSel(), rootOf(comp()), path, isDir, false).error === 'last_unit') why = '至少保留一项'
    const label = { all: '已勾选', partial: '部分勾选', none: '未勾选' }[chk]
    const box = h('input', { type: 'checkbox', key: 'chk:' + path, checked: chk === 'all', disabled: !!why, 'aria-label': `勾选 ${name}（${label}）`,
      onchange: () => toggle(path, isDir, chk !== 'all') })
    box.indeterminate = chk === 'partial'
    return h('label', { class: 'cbx', title: why || label }, box)
  }

  // ---------- 上栏：面包屑和「查看」 ----------
  function bar() {
    const c = comp()
    if (!c) return h('div', { class: 'bar' })
    const trail = crumbs(rootOf(c), S.cwd || rootOf(c))
    const nav = h('nav', { class: 'crumbs', 'aria-label': '当前位置' }, trail.flatMap((x, i) => [i ? icon('i-right') : null,
      h('button', { type: 'button', class: 'ell' + (i ? '' : ' mono'), title: x.path, key: 'crumb:' + x.path, onclick: () => openDir(x.path) }, x.label)]))
    const groups = []
    for (const s of S.snaps) {
      const day = fmtDay(snapSeconds(s)) || '时间不明'
      if (!groups.length || groups[groups.length - 1].day !== day) groups.push({ day, items: [] })
      groups[groups.length - 1].items.push(s)
    }
    const select = h('select', { 'aria-label': '查看电脑上的实时文件，或某个时间点的备份', key: 'view', onchange: (ev) => setView(ev.target.value) },
      h('option', { value: 'live', selected: S.live, disabled: !c.online }, c.online ? '现在 · 电脑上的实时文件' : '现在 · 电脑离线，不可用'),
      groups.map((g) => h('optgroup', { label: g.day }, g.items.map((s) => h('option', { value: s.name, selected: !S.live && s.name === S.snap }, snapLabel(s))))))
    const idx = S.live ? -1 : S.snaps.findIndex((s) => s.name === S.snap)
    const older = S.live ? (S.snaps[0] || null) : S.snaps[idx + 1] || null
    const newer = S.live ? null : idx > 0 ? S.snaps[idx - 1] : c.online ? 'live' : null
    return h('div', { class: 'bar' }, nav, h('span', { class: 'sp only-d' }),
      h('div', { class: 'when' + (S.live ? ' live' : '') }, h('span', { class: 'mute only-d' }, '查看'),
        icoBtn('i-left', '更早的时间点', () => setView(older.name), { disabled: !older }),
        select,
        icoBtn('i-right', '更新的时间点', () => setView(newer === 'live' ? 'live' : newer.name), { disabled: !newer })))
  }

  // ---------- 提示条 ----------
  function notes() {
    const c = comp(), out = []
    if (!c) return h('div', { class: 'notes' })
    const info = stateInfo(c.state), sel = c.selection || {}
    if (!c.online) {
      out.push(h('div', { class: 'banner stale', role: 'status' }, icon('i-plug'), h('span', { class: 'txt' },
        h('b', null, '电脑离线'), `（${c.reason || '连不上'}）。实时浏览不可用，正在查看最近的时间点；可以取消已勾选的内容，新增勾选要等电脑上线。`)))
    } else if (['failed', 'partial', 'stale'].includes(c.state) && !(c.vault_usage && c.vault_usage.stopped)) {
      const tail = S.snaps.length ? `已有的 ${S.snaps.length} 个时间点不受影响。` : ''
      out.push(h('div', { class: 'banner ' + info.tone, role: c.state === 'failed' ? 'alert' : 'status' }, icon(info.icon),
        h('span', { class: 'txt' }, h('b', null, `${info.label}：`), `${c.reason || ''}${/[。！？]$/.test(c.reason || '') ? '' : '。'}${tail}`),
        btn('sm', 'i-play', '立即重试', backupNow)))
    } else if (c.state === 'waiting') {
      out.push(h('div', { class: 'banner', role: 'status' }, icon('i-wait'), h('span', { class: 'txt' },
        `${c.reason || '等待第一轮备份'}${c.next_round ? `（${fmtHm(c.next_round)}）` : ''}。完成前还没有可以找回的时间点。`), btn('sm', 'i-play', '立即备份', backupNow)))
    }
    // 「已保存，下一轮生效」只在没有新的未保存改动时显示，免得和底栏的「未保存」同时出现
    if (!S.changes.size && c.online && c.state !== 'waiting' && sel.pending_revision !== null && sel.pending_revision !== undefined && sel.pending_revision !== sel.applied_revision) {
      out.push(h('div', { class: 'banner ok', role: 'status' }, icon('i-ok'), h('span', { class: 'txt' },
        h('b', null, '已保存。'), `下一轮备份${c.next_round ? `（${fmtHm(c.next_round)}）` : ''}时生效。`), btn('sm', 'i-play', '立即备份', backupNow)))
    }
    const use = usageInfo(c.vault_usage)
    if (use && use.alert) {
      out.push(h('div', { class: 'banner ' + use.tone, role: use.tone === 'failed' ? 'alert' : 'status' }, icon('i-disk'),
        h('span', { class: 'txt' }, h('b', null, use.alert), `。${use.text}，含历史时间点。`)))
    }
    if (S.selError) out.push(h('div', { class: 'banner failed', role: 'alert' }, icon('i-bad'), h('span', { class: 'txt' }, `读不到勾选：${S.selError}`)))
    return h('div', { class: 'notes' }, out)
  }

  // ---------- 中间：文件表 ----------
  function errorBlank(e, path) {
    const retry = btn('', 'i-play', '重试', () => load(path))
    switch (e.code) {
      case 'unreadable': return blank('i-lock', '没有读取权限', `${e.message}。这个文件夹仍然可以勾选，备份时读不到的部分会如实显示。`)
      case 'not_found': return blank('i-empty', e.message, '', btn('', 'i-back', '回到上一级', () => openDir(parentPath(path))))
      case 'is_link': case 'outside_root': return blank('i-link', e.message, '', btn('', 'i-back', '回到上一级', () => openDir(parentPath(path))))
      case 'timeout': case 'busy': return blank('i-late', e.message, '', retry)
      default: return blank('i-bad', e.status === 404 && !S.live ? '这个时间点里还没有这个文件夹' : e.message, '', S.live ? retry : null)
    }
  }
  function fileList() {
    const c = comp()
    if (!c) {
      return h('section', { class: 'list', 'aria-label': '文件' }, S.computers.length
        ? blank('i-pc', '选择左边的一台电脑', '可以浏览它上面的文件、勾选要备份的内容，也可以查看各个时间点的备份。')
        : blank('i-pc', '还没有电脑', '添加一台电脑：页面生成一条命令，在那台电脑上运行一次。', btn('pri', 'i-plus', '添加电脑', () => openWizard())))
    }
    const head = h('div', { class: 'thead' }, h('span'), h('span', null, '名称'), h('span', { class: 'sz' }, '大小'), h('span', { class: 'tm' }, '修改时间'), h('span'))
    let body
    const L = listOf(S.cwd)
    if (!S.live && !S.snaps.length) body = blank('i-hist', '还没有时间点', '第一轮备份完成后，这里可以按时间点查看和找回。')
    else if (!L || (L.loading && !L.entries)) {
      body = [h('div', { class: 'banner loadnote', role: 'status' }, icon('i-play', 'spin'), h('span', { class: 'txt' },
        S.live ? '正在从电脑读取 ' : '正在读取 ', h('b', { class: 'mono' }, S.cwd), S.live ? '…每次打开文件夹要 1 到 3 秒。' : '…')),
      h('div', { class: 'rows' }, Array.from({ length: 6 }, (_, i) => h('div', { class: 'skrow' }, h('span', { class: 'skel', style: 'width:16px' }),
        h('span', { class: 'skel', style: `width:${30 + (i * 17) % 40}%` }), h('span', { class: 'sp' }), h('span', { class: 'skel', style: 'width:60px' }))))]
    } else if (L.error) body = errorBlank(L.error, S.cwd)
    else if (!L.entries.length) body = blank('i-folder', '空文件夹', '')
    else {
      const rows = L.entries.map((e) => fileRow(e, joinPath(S.cwd, e.name)))
      body = [L.tooMany ? h('div', { class: 'banner stale slim' }, icon('i-info'), h('span', { class: 'txt' }, '这个文件夹超过 20,000 项，只列出按名称排序的前 20,000 项。')) : null,
        h('div', { class: 'rows', 'data-keep': 'rows', role: 'list' }, rows),
        L.next || L.more ? h('div', { class: 'more' }, `已显示 ${fmtCount(L.entries.length)} / ${fmtCount(L.total)} 项`,
          btn('sm', L.more ? 'i-wait' : 'i-down', L.more ? '正在加载…' : '再加载 200 项', () => load(S.cwd, true), { disabled: L.more })) : null]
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
      stopped ? h('span', { class: 'tag', title: '取消勾选后不再同步；最新备份里保留它的最后版本，不计入已选大小' }, '已停止同步，保留最后版本') : null),
    note ? h('small', { class: 'ell', title: note }, note) : null)
    const nameEl = openable
      ? h('button', { type: 'button', class: 'nmb', key: 'open:' + path, title: e.type === 'dir' ? `打开 ${e.name}` : `预览 ${e.name}`, onclick: act }, icon(entryIcon(e)), label)
      : h('span', { class: 'nmb', title: '链接和特殊文件只列出，不会被打开' }, icon(entryIcon(e)), label)
    const size = S.live ? sizeCell(e, chk, isTopItem(draftSel().units, path, e.type === 'dir'))
      : { text: e.type === 'file' ? fmtSize(e.size) : e.type === 'link' ? '链接' : '' }
    const end = !S.live && (e.type === 'dir' || e.type === 'file')
      ? icoBtn('i-term', `找回 ${e.name}`, () => restoreDialog(path), { class: 'btn ico sm plain' })
      : e.type === 'dir' ? h('span', { class: 'c-faint' }, icon('i-right', 's')) : h('span')
    return h('div', { class: cls, role: 'listitem' }, checks ? checkCell(path, e, false) : h('span'), nameEl,
      h('span', { class: 'sz' + (size.faint ? ' faint' : ''), title: size.title || null },
        size.short ? [h('span', { class: 'only-d' }, size.text), h('span', { class: 'only-m' }, size.short)] : size.text),
      h('span', { class: 'tm' }, fmtWhen(e.mtime)), end)
  }

  // ---------- 右栏：预览或文件夹信息 ----------
  function pane() {
    const c = comp()
    if (!c) return h('aside', { class: 'pv' })
    if (!S.file) {
      const L = listOf(S.cwd), entry = entryAt(S.cwd), isRoot = S.cwd === rootOf(c)
      const chk = isRoot ? draftCheck(draftSel().units, S.cwd, true) : entry ? shownCheck(entry, S.cwd, savedSel(), draftSel()) : null
      const auto = (L && L.entries ? L.entries : []).filter((e) => e.check === 'blocked' && e.block_reason !== 'root_level_file')
      const size = S.live && entry ? sizeCell(entry, chk, isTopItem(draftSel().units, S.cwd, true)) : null
      return h('aside', { class: 'pv', 'aria-label': '文件夹信息' },
        h('div', { class: 'pv-h' }, icon(entry && entry.unreadable ? 'i-lock' : 'i-folder', 'c-teal'), h('b', { class: isRoot ? 'mono' : '' }, isRoot ? S.cwd : baseName(S.cwd)),
          null),
        h('div', { class: 'meta' }, h('span', null, '位置'), h('b', { class: 'mono' }, S.cwd),
          size ? [h('span', null, '大小'), h('b', { title: size.title || null }, size.text)] : null,
          S.live && chk ? [h('span', null, '勾选'), h('b', null, { all: '整个文件夹已勾选', partial: '部分勾选', none: '未勾选', blocked: '自动排除，不会备份' }[chk])] : null,
          S.live && auto.length ? [h('span', null, '自动排除'), h('b', null, auto.map((e) => e.name).join('、'))] : null,
          S.live ? null : [h('span', null, '时间点'), h('b', null, snapLabel(S.snaps.find((s) => s.name === S.snap) || { name: S.snap || '' }))]),
        h('div', { class: 'pv-none' }, icon('i-eye', 'big'), h('span', null, S.live
          ? '点文件名预览内容。勾选框决定要不要备份，文件夹可以部分勾选。'
          : '点文件名预览这个时间点的内容、查看各个版本。')))
    }
    const name = baseName(S.file), p = S.preview, entry = entryAt(S.file)
    let head
    if (S.live) head = entry && showChecks() ? checkCell(S.file, entry, false) : null
    else {
      const ok = p && !p.error
      head = [ok ? h('a', { class: 'btn ico', href: apiUrl('/api/file', { source: c.name, snap: S.snap, path: S.file }), download: name, title: '下载这个版本', 'aria-label': '下载这个版本' }, icon('i-dl')) : null,
        btn('pri', 'i-term', '找回命令', () => restoreDialog(S.file), { disabled: !ok })]
    }
    const src = S.live
      ? h('div', { class: 'pv-src' }, icon('i-pc', 's'), ` 电脑上 · 实时${p && p.mtime ? ` · 修改于 ${fmtWhen(p.mtime)}` : ''}`)
      : h('div', { class: 'pv-src' }, icon('i-hist', 's'), ` ${snapLabel(S.snaps.find((s) => s.name === S.snap) || { name: S.snap || '' })} 的备份`)
    return h('aside', { class: 'pv', 'aria-label': `预览 ${name}` },
      h('div', { class: 'pv-h' }, icon(entry ? entryIcon(entry) : 'i-file', 'c-mute'), h('b', { title: S.file }, name), head),
      src, previewBody(p, name, entry),
      h('div', { class: 'pv-foot', 'data-keep': 'pvfoot' }, S.live ? fileMeta(p, entry) : versionsBox()))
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
      case 'sensitive': return none('i-lock', '敏感文件，只显示信息', '内容不会离开电脑，也不在页面上显示。备份照常进行。')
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
      h('span', null, '大小'), h('b', null, fmtSize(size) || '—'), h('span', null, '修改时间'), h('b', null, fmtWhen(mtime) || '—'))
  }
  function versionsBox() {
    if (!S.versions) return null
    const changed = S.versions.filter((v) => v.changed).length
    return [h('div', { class: 'vers-t' }, icon('i-layers', 's c-mute'), h('span', { class: 'sp' }, '这个文件在各个时间点的版本'),
      h('small', null, S.versions.length ? `${S.versions.length} 个时间点里有，${changed} 个不同的版本` : '没有')),
    S.versions.map((v) => {
      const cur = v.snap === S.snap
      return h('button', { type: 'button', class: 'ver' + (cur ? ' on' : ''), key: 'ver:' + v.snap, onclick: () => setView(v.snap) },
        icon('i-clock', 's c-mute'), h('span', { class: 'sp' }, snapLabel({ name: v.snap, time: v.time }) + (cur ? '（所选时间点）' : '')),
        h('small', null, (v.changed ? '有改动 · ' : '') + fmtSize(v.size)))
    })]
  }

  // ---------- 底栏 ----------
  function foot() {
    const c = comp()
    if (!c) return null
    const use = usageInfo(c.vault_usage)
    const useEl = use ? h('span', { class: 'usage ell' + (use.tone ? ' c-' + use.tone : ''), title: '含历史时间点' }, icon('i-disk', 's'), use.text) : null
    if (S.changes.size && editable()) {
      const add = [...S.changes.values()].filter((x) => x.on).length, del = S.changes.size - add
      return h('div', { class: 'foot dirty' }, h('span', { class: 'sum' }, footSummary(c.selection)),
        h('span', { class: 'dirtytxt sp' }, icon('i-info', 's'), `未保存：${[add ? `新增 ${add} 项` : '', del ? `取消 ${del} 项` : ''].filter(Boolean).join('，')}`),
        btn('', 'i-undo', '撤销', undo, { disabled: S.saving }),
        btn('pri', 'i-save', S.saving ? '正在保存…' : '保存勾选', save, { disabled: S.saving }),
        del ? h('span', { class: 'keepline' }, h('span', { class: 'only-d' }, KEEP), h('span', { class: 'only-m' }, KEEP_SHORT)) : null)
    }
    if (!S.live) {
      const snap = S.snaps.find((s) => s.name === S.snap)
      return h('div', { class: 'foot' }, icon('i-hist', 'c-mute'), h('span', { class: 'sum' }, snap ? `${snapLabel(snap)} 的时间点` : '还没有时间点'),
        h('span', { class: 'mute sp ell only-d' }, '最近 7 天的时间点全部保留，之后每天一份保留到 30 天'),
        snap ? btn('', 'i-term', '找回这个文件夹', () => restoreDialog(S.cwd)) : null)
    }
    if (!(c.selection && c.selection.items)) {
      return h('div', { class: 'foot' }, icon('i-info', 'c-mute'), h('span', { class: 'sum sp' }, '还没有选择任何内容。勾选文件夹或文件并保存后，每 20 分钟自动备份一次。'),
        btn('pri', 'i-save', '保存勾选', save, { disabled: true }))
    }
    return h('div', { class: 'foot' }, h('span', { class: 'sum' }, footSummary(c.selection)),
      h('span', { class: 'mute sp ell' }, c.next_round ? `每 20 分钟自动备份 · 下一轮 ${fmtHm(c.next_round)}` : ''), useEl,
      btn('', 'i-play', '立即备份', backupNow, { disabled: !(c.selection && c.selection.items) }))
  }

  // ---------- 弹窗 ----------
  const openDialogs = new Set()
  function dialog(title, ic, body, footer, onclose) {
    const prev = document.activeElement
    const close = () => {
      if (!openDialogs.delete(close)) return
      shade.remove(); document.removeEventListener('keydown', onkey)
      if (onclose) onclose()
      if (prev && prev.focus && document.contains(prev)) prev.focus()
    }
    const onkey = (ev) => { if (ev.key === 'Escape') close() }
    const box = h('div', { class: 'dlg', role: 'dialog', 'aria-modal': 'true', 'aria-label': title },
      h('header', null, icon(ic, 'c-teal'), h('span', { class: 'sp' }, title), icoBtn('i-x', '关闭', () => close(), { class: 'btn ico plain' })),
      h('div', { class: 'body' }, body), footer ? h('footer', null, footer) : null)
    const shade = h('div', { class: 'shade', onmousedown: (ev) => { if (ev.target === shade) close() } }, box)
    document.addEventListener('keydown', onkey)
    $layer.appendChild(shade)
    openDialogs.add(close)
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

  async function restoreDialog(path) {
    const c = comp()
    let data
    try { data = await post('/api/restore-command', { source: c.name, snap: S.snap, path }) } catch (e) { if (e.status !== 401) toast(e.message, true); return }
    const close = dialog('找回命令', 'i-term', h('div', null,
      h('div', { class: 'field' }, h('label', null, '要找回的内容'), h('div', { class: 'mono' }, path),
        h('small', null, `${snapLabel(S.snaps.find((s) => s.name === S.snap) || { name: S.snap })} 的时间点`)),
      h('p', null, `在 ${c.name} 的终端里运行：`), cmdBox(data.command),
      h('ul', { class: 'checks' },
        h('li', null, icon('i-ok', 's c-ok'), '文件放到 /data/restore/ 下，按时间点和原来的路径存放'),
        h('li', null, icon('i-ok', 's c-ok'), '不覆盖任何已有文件，同名自动加序号'),
        h('li', null, icon('i-clock', 's c-mute'), '这条命令 15 分钟内有效，只能用一次'))),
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
          S.join = { ...j, ...view }
          if (changed) draw()
        }
      } catch (_) { /* 下一次再问 */ }
    }, 2000)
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
      s2kids.push(h('div', { class: 'mute' }, '加入码 24 小时内有效，只能用一次。命令可以重复运行，已装好的部分会跳过。'))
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
            try { S.join = { ...j, ...(await post('/api/join/confirm', { code: j.code })) }; draw() } catch (e) { toast(e.message, true) }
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
      s4kids.push(h('ul', { class: 'checks' },
        h('li', null, icon('i-ok', 's c-ok'), '已写入只读拉取授权（只允许 PVE 的同步容器读取）'),
        h('li', null, icon('i-info', 's c-mute'), '还没有选择任何内容，什么都不会备份'),
        h('li', null, icon('i-ok', 's c-ok'), '卸载时在这台电脑上运行：')), cmdBox(j.uninstall || 'sudo python3 /usr/local/lib/snapshot-ui/vault-uninstall.py'),
      h('div', { class: 'acts' }, btn('pri', 'i-folder', '选择要备份的内容', async () => {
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
