/* 备份与找回：页面逻辑。按选定的模板 A（仪表板式）实现。
 * 规则（是否正常、保护状态、与现在比较、找回路径与改名）都由后端给出，这里只负责展示与交互。 */
'use strict'

/* ======================= 图标与工具 ======================= */
const SVG = (inner, w = 1.8) => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="${w}" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${inner}</svg>`
const ICONS = {
  check: SVG('<polyline points="20 6 9 17 4 12"/>', 2.1),
  checkCircle: SVG('<path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/>'),
  alert: SVG('<circle cx="12" cy="12" r="9"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/>', 2),
  alertTriangle: SVG('<path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/>', 2),
  info: SVG('<circle cx="12" cy="12" r="9"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/>'),
  search: SVG('<circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/>', 1.9),
  refresh: SVG('<polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/>'),
  close: SVG('<line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>', 1.9),
  chevronRight: SVG('<polyline points="9 18 15 12 9 6"/>', 2),
  chevronLeft: SVG('<polyline points="15 18 9 12 15 6"/>', 2),
  arrowLeft: SVG('<line x1="19" y1="12" x2="5" y2="12"/><polyline points="12 19 5 12 12 5"/>', 2),
  history: SVG('<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/><polyline points="12 7 12 12 15 14"/>'),
  restore: SVG('<path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/>'),
  folder: SVG('<path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/>'),
  folderOpen: SVG('<path d="m6 14 1.45-2.9A2 2 0 0 1 9.24 10H20a2 2 0 0 1 1.94 2.5l-1.55 6a2 2 0 0 1-1.94 1.5H4a2 2 0 0 1-2-2V5c0-1.1.9-2 2-2h3.93a2 2 0 0 1 1.66.9l.82 1.2a2 2 0 0 0 1.66.9H18a2 2 0 0 1 2 2v2"/>'),
  file: SVG('<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/>'),
  link: SVG('<path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/>', 2),
  inbox: SVG('<polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/>'),
  hardDrive: SVG('<line x1="22" y1="12" x2="2" y2="12"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/><line x1="6" y1="16" x2="6.01" y2="16"/><line x1="10" y1="16" x2="10.01" y2="16"/>'),
  database: SVG('<ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"/><path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/>'),
  home: SVG('<path d="M3 9l9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><polyline points="9 22 9 12 15 12 15 22"/>'),
  clock: SVG('<circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15 14"/>'),
  calendar: SVG('<rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/>'),
  shield: SVG('<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><polyline points="9 12 11 14 15 10"/>'),
  copy: SVG('<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>'),
  lock: SVG('<rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>'),
  edit: SVG('<path d="M17 3a2.85 2.85 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5Z"/><path d="m15 5 4 4"/>'),
  plus: SVG('<line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/>', 2),
  list: SVG('<line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/>'),
  filter: SVG('<path d="M3 5h18"/><path d="M6 12h12"/><path d="M10 19h4"/>'),
  upload: SVG('<path d="M12 15V4"/><polyline points="7 9 12 4 17 9"/><path d="M4 15v4a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-4"/>'),
  chevronDown: SVG('<polyline points="6 9 12 15 18 9"/>', 2),
  folderPlus: SVG('<path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/><line x1="12" y1="11" x2="12" y2="17"/><line x1="9" y1="14" x2="15" y2="14"/>'),
  wifiOff: SVG('<line x1="2" y1="2" x2="22" y2="22"/><path d="M8.5 16.5a5 5 0 0 1 7 0"/><path d="M2 8.82a15 15 0 0 1 4.17-2.65"/><path d="M10.66 5c4.01-.36 8.14.9 11.34 3.76"/><path d="M16.85 11.25a10 10 0 0 1 2.22 1.68"/><path d="M5 13a10 10 0 0 1 5.24-2.76"/><line x1="12" y1="20" x2="12.01" y2="20"/>'),
}
const LOGO = '<svg viewBox="0 0 28 28" aria-hidden="true"><rect width="28" height="28" rx="8" fill="#106c5a"/><path d="M7.6 14.5a6.6 6.6 0 1 0 2-4.9L7.6 11.4M7.6 7.6v3.8h3.8" stroke="#fff" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" fill="none"/><path d="M14 10.6v3.9l2.6 1.5" stroke="#98e4c0" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" fill="none"/></svg>'

const $ = (s, r = document) => r.querySelector(s)
const $$ = (s, r = document) => [...r.querySelectorAll(s)]
const icon = (n) => ICONS[n] || ''
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c])
const pad = (n) => String(n).padStart(2, '0')
function hydrate(root = document) {
  $$('[data-icon]', root).forEach((el) => { if (!el.dataset.iconDone) { el.insertAdjacentHTML('afterbegin', icon(el.dataset.icon)); el.dataset.iconDone = '1' } })
}

/* ---------- 时间与大小 ---------- */
let SKEW = 0 // 服务端时间 - 本地时间，测试时服务端可固定“现在”
const now = () => Date.now() + SKEW
const hm = (t) => { const d = new Date(t); return `${pad(d.getHours())}:${pad(d.getMinutes())}` }
const mdhm = (t) => { const d = new Date(t); return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm(t)}` }
const dayKey = (t) => { const d = new Date(t); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}` }
const dayStart = (t) => { const d = new Date(t); d.setHours(0, 0, 0, 0); return d.getTime() }
// 不是今年的日期带上年份：例如 PVE 时钟被错设到 2126 年时，不能显示成看似今年的「12-13」
const otherYear = (t) => new Date(t).getFullYear() !== new Date(now()).getFullYear()
const mdhmY = (t) => (otherYear(t) ? `${dayKey(t)} ${hm(t)}` : mdhm(t))
const dayName = (t) => { const d = Math.round((dayStart(now()) - dayStart(t)) / 864e5); return d === 0 ? '今天' : d === 1 ? '昨天' : otherYear(t) ? dayKey(t) : mdhm(t).slice(0, 5) }
const when = (t) => (t == null ? '—' : `${dayName(t)} ${hm(t)}`)
// 超过一年不再给出天数：时钟出错时算出的「36524 天」没有意义（与后端 vault.dur 相同）
const dur = (ms) => { const m = Math.round(ms / 60e3); if (m < 60) return `${Math.max(m, 1)} 分钟`; if (m < 2880) return `${Math.floor(m / 60)} 小时`; if (m <= 366 * 1440) return `${Math.floor(m / 1440)} 天`; return '一年以上' }
const ago = (t) => (now() - t < 60e3 ? '刚刚' : `${dur(now() - t)}前`)
const KB = 1024, MB = KB * 1024, GB = MB * 1024, TB = GB * 1024
const fmtSize = (b) => (b == null ? '' : b < KB ? `${b} B` : b < MB ? `${+(b / KB).toFixed(b < 10 * KB ? 1 : 0)}K` : b < GB ? `${+(b / MB).toFixed(1)}M` : b < TB ? `${+(b / GB).toFixed(1)}G` : `${+(b / TB).toFixed(2)}T`)
const sec = (s) => (s == null ? null : s * 1000)

/* ---------- 接口 ---------- */
const TOKEN = $('meta[name="snapshot-token"]').content
const apiErr = (code, message) => Object.assign(new Error(message), { code })
async function api(path, body) {
  const opt = { headers: { 'X-Snapshot-Token': TOKEN }, cache: 'no-store' }
  if (body !== undefined) { opt.method = 'POST'; opt.headers['Content-Type'] = 'application/json'; opt.body = JSON.stringify(body) }
  let res
  try { res = await fetch(path, opt) } catch { throw apiErr('offline', '无法连接本机服务，请确认「备份与找回」服务在运行') }
  let data = null
  try { data = await res.json() } catch { data = null }
  if (!res.ok) throw apiErr(data?.code || 'http', data?.error || `请求失败（${res.status}）`)
  return data
}
const qs = (o) => new URLSearchParams(o).toString()

let toastTimer
function toast(msg, ms = 2800) { const el = $('#toast'); el.textContent = msg; el.hidden = false; clearTimeout(toastTimer); toastTimer = setTimeout(() => (el.hidden = true), ms) }
function copyText(text, what = '路径') {
  const done = () => toast(`已复制${what}`)
  if (navigator.clipboard?.writeText) navigator.clipboard.writeText(text).then(done, () => fallbackCopy(text, done))
  else fallbackCopy(text, done)
}
function fallbackCopy(text, done) {
  const ta = document.createElement('textarea'); ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0'
  document.body.appendChild(ta); ta.select()
  try { document.execCommand('copy'); done() } catch { toast('无法访问剪贴板，请手动选择复制') }
  ta.remove()
}

/* ======================= 数据 ======================= */
const PLANS = [
  { key: 'frequent', label: '15 分钟', every: '每 15 分钟' },
  { key: 'hourly', label: '每小时', every: '每小时' },
  { key: 'daily', label: '每天', every: '每天' },
  { key: 'weekly', label: '每周', every: '每周' },
  { key: 'manual', label: '手动' },
]
const planOf = (k) => PLANS.find((p) => p.key === k) || PLANS[0]
const KEEP_SPAN = { frequent: (n) => (n % 4 ? `${(n / 4).toFixed(1)} 小时` : `${n / 4} 小时`), hourly: (n) => (n >= 48 && n % 24 === 0 ? `${n / 24} 天` : `${n} 小时`), daily: (n) => `${n} 天`, weekly: (n) => `${n} 周` }
// 保留数量低于这些值时提示（不足 1 小时 / 1 天 / 1 周 / 4 周）
const KEEP_SMALL = { frequent: 4, hourly: 24, daily: 7, weekly: 4 }
const STATE_LABEL = { deleted: '已删除', modified: '已修改', same: '未变', unknown: '无法比较' }
const STATE_TIP = { deleted: '现在已不存在', modified: '现在的内容与快照不同', same: '与现在相同', unknown: '现在的位置无法读取，无法比较' }
// 现在的位置为什么无法比较（后端给出）：不把它们当成已删除
const WHY_TIP = { forbidden: '现在没有权限读取，无法比较，不代表已删除', error: '现在读取失败，无法比较，不代表已删除', link: '现在是一个链接，不跟随比较' }
const maxItems = () => ST?.limits?.restore_max_items || 500 // 一次最多找回的条目数，与后端一致
const P_ICON = { hold: 'lock', guard: 'shield', vault: 'hardDrive' }
const P_STATE = { on: '已启用', partial: '部分启用', off: '未启用', error: '异常' }
// 异地备份的结论（第九轮契约）：正常时与其他两层一样显示「已启用」
const V_VERDICT = { ok: '已启用', partial: '部分', failed: '失败', stale: '超时未备份', clock: '时钟异常', empty: '保险库为空', waiting: '等待同步' }
const staleHint = '应每 15 分钟生成一次。自动快照可能已停止，已有快照仍可正常找回文件。'

let ST = null // /api/status
const S = { root: null, type: 'frequent', snap: null, rel: '', filter: 'all', q: '', list: null, loading: false, error: null, sel: new Map(), seq: 0, limit: 300, focus: null }
const PAGE = 300 // 文件列表一次渲染的行数，大文件夹分批显示
let LAST_OK = null // 上次成功读取状态的时间（服务端时间，毫秒）
let ST_ERR = null // 最近一次刷新失败的原因；有值时总览显示「状态未知」

const roots = () => ST?.roots || []
const rootOf = (ds) => roots().find((r) => r.dataset === ds) || null
const curRoot = () => rootOf(S.root)
const snapsOf = (root) => root?.snaps || []
const typeList = (root, type) => snapsOf(root).filter((s) => s.label === type) // 由旧到新
const latestOf = (root, type) => { const l = typeList(root, type); return l[l.length - 1] || null }
/** 不晚于 t 的最近快照；同一时刻有多个类别时优先 prefer 类别 */
function resolveTime(root, t, type = null, prefer = null) {
  const list = type ? typeList(root, type) : snapsOf(root)
  let best = null
  for (const s of list) if (s.t <= t && (!best || s.t > best.t || (s.t === best.t && s.label === prefer))) best = s
  return best
}
const fullPath = (root, rel) => (root.mountpoint === '/' ? `/${rel}` : `${root.mountpoint}${rel ? '/' + rel : ''}`)
const parentRel = (rel) => (rel.includes('/') ? rel.slice(0, rel.lastIndexOf('/')) : '')
function commonDir(rels) {
  const parts = rels.map((r) => parentRel(r).split('/').filter(Boolean))
  if (!parts.length) return ''
  const out = []
  for (let i = 0; i < parts[0].length; i++) { if (parts.every((p) => p[i] === parts[0][i])) out.push(parts[0][i]); else break }
  return out.join('/')
}
const restorePreview = (snap, root, rels) => `${ST.restore_root}/${snap.name}${fullPath(root, commonDir(rels)).replace(/\/$/, '')}`

async function loadStatus() {
  const data = await api('/api/status')
  SKEW = data.now * 1000 - Date.now()
  data.roots.forEach((r) => { r.snaps = r.snapshots.map((s) => ({ ...s, t: s.creation * 1000 })) })
  ST = data; LAST_OK = data.now * 1000; ST_ERR = null
}

/* ======================= 总览 ======================= */
function renderOverview() {
  const st = ST.status, w = st.worst, latest = w?.latest ? sec(w.latest.creation) : null
  const nextFreq = ST.timers?.frequent ? sec(ST.timers.frequent) : null
  // 15 分钟快照的运行错误已在 problems 里；其他类别的错误作为提示
  const runWarn = Object.entries(ST.runs?.runs || {}).filter(([k, r]) => k !== 'frequent' && r && r.ok === false)
  const ov = $('#ovStatus')
  const stale = !st.ok && !st.clock_skew && latest && w.age > st.stale_seconds
  let head, line, sub, tone
  if (ST_ERR) {
    // 刷新失败：不能继续显示旧的“备份正常”，明确是未知，并给出上次成功读取的时间
    tone = 'unknown'; head = '状态未知'
    line = `无法读取最新状态：${ST_ERR}`
    sub = `上次成功读取 ${when(LAST_OK)}（${ago(LAST_OK)}），下面显示的是当时的信息。会每分钟自动重试，也可以点右上角刷新。`
  } else if (st.ok) {
    tone = ''; head = '备份正常'; line = `最新快照 ${when(latest)}（${ago(latest)}）`
    sub = `${nextFreq ? `下次运行 ${hm(nextFreq)} · ` : ''}每 15 分钟一次`
  } else {
    tone = 'bad'; head = '备份异常'
    line = stale ? `最新快照停在 ${when(latest)}，已经 ${dur(now() - latest)}没有新快照` : st.reason || '没有找到自动快照'
    sub = stale ? `${st.reason}。${staleHint}` : latest ? '已有快照仍可正常找回文件。' : staleHint
  }
  const more = ST_ERR ? [] : (st.problems || []).filter((x) => x !== line && !(stale && x === st.reason))
  ov.className = tone
  ov.innerHTML = `<div class="st-main"><span class="st-ico">${icon(tone === 'unknown' ? 'alert' : st.ok ? 'check' : 'alertTriangle')}</span><div>
    <h1>${head}</h1>
    <p>${esc(line)}</p>
    <div class="sub">${esc(sub)}</div>
    ${more.map((x) => `<div class="warnline">${esc(x)}</div>`).join('')}
    ${runWarn.map(([k, r]) => `<div class="warnline">${esc(`上次${planOf(k).label}快照出错${r.errors?.length ? '：' + r.errors[0] : ''}`)}</div>`).join('')}</div></div>`

  $('#ovDisk').innerHTML = (ST.pools || []).map((p) => `
    <div class="metric"><div class="cap">${icon('hardDrive')}磁盘 ${esc(p.name)}<span class="${p.health === 'ONLINE' ? 'ok' : 'ptone-bad'}">${esc(p.health)}${p.health === 'ONLINE' ? ' 正常' : ''}</span></div>
      <span class="bar" role="img" aria-label="已用 ${p.cap ?? '?'}%"><i style="width:${Math.min(p.cap ?? 0, 100)}%"></i></span>
      <div class="val">可用 <b>${fmtSize(p.free)}</b> / ${fmtSize(p.size)} · 已用 ${p.cap ?? '?'}%</div></div>`).join('') +
    `<div class="metric"><div class="cap">快照占用</div><div class="val">${roots().map((r) => `${esc(r.label)}${r.retired ? '（已停止）' : ''} <b>${fmtSize(r.snap_used) || '—'}</b>`).join(' · ') || '—'}</div></div>`

  const layers = ST.protection, n = layers.filter((p) => p.state === 'on').length
  const ptone = n === layers.length ? 'ok' : n === 0 ? 'bad' : 'part'
  $('#ovProtect').className = ptone
  $('#ovProtect').innerHTML = `<div class="ph"><b>防删保护</b><span class="sum ptone-${ptone}">${n === layers.length ? '全部启用' : n === 0 ? '未启用' : '部分启用'} ${n}/${layers.length}</span></div>
    ${layers.map(layerRow).join('')}`
  hydrate($('#ovProtect'))
}
function layerRow(p) {
  let detail = '', cls = '', title = p.how, extra = ''
  if (p.key === 'guard') {
    const G_ICON = { verified: 'check', configured: 'alert', missing: 'close' }
    const G_TIP = { verified: '已验证生效', configured: '检测到配置，未验证生效', missing: '未安装' }
    detail = `<span class="gitems">${p.items.map((i) => `<span class="gitem ${i.state === 'verified' ? 'ok' : i.state === 'configured' ? 'part' : ''}" title="${esc(`${i.label}：${G_TIP[i.state] || ''}${i.note ? `。${i.note}` : ''}\n${i.path}`)}">${icon(G_ICON[i.state] || 'close')}${esc(i.label)}</span>`).join('')}</span>`
    title = `${p.how}${p.reason ? '。' + p.reason : ''}`
  } else if (p.key === 'vault' && p.report) {
    const r = p.report
    // 「上次成功」只取报告的 last_success，不从快照列表推断
    const bits = [`上次成功 ${r.last_success ? when(sec(r.last_success)) : '无'}`, `${r.snapshot_count} 个快照`]
    const anomaly = anomalyText(r), offline = offlineText(r)
    // 上次成功等关键信息不收缩，始终可见；原因和提示放在后面，过长时截断，悬停或聚焦看全文
    detail = `<span class="vb">${esc(bits.join(' · '))}</span>`
    if (p.verdict !== 'ok' && p.reason) detail += `<span class="vnote ${['partial', 'empty', 'waiting'].includes(p.verdict) ? 'ptone-part' : 'ptone-bad'}" tabindex="0" title="${esc(p.reason)}">${esc(p.reason)}</span>`
    if (anomaly) detail += `<span class="vnote ptone-part anomaly-note" tabindex="0" title="${esc(anomalyFull(r))}">${icon('alertTriangle')}<span class="ellipsis">${esc(anomaly)}</span></span>`
    if (offline) detail += `<span class="vnote offline-note" tabindex="0" title="${esc(offlineTip(r))}">${icon('wifiOff')}<span class="ellipsis">${esc(offline)}</span></span>`
    cls = 'vault-how'
    title = [p.how, p.reason, anomalyFull(r), offline && offlineTip(r)].filter(Boolean).join('\n')
    extra = `${nowMini(p.now)}<button class="text" data-action="openVault" title="查看保险库快照">快照</button>`
  } else {
    detail = esc(p.state === 'on' ? p.reason || p.how : p.reason || p.how)
    cls = p.state === 'on' ? (p.reason ? 'warn' : '') : p.state === 'error' ? 'bad' : 'warn'
    if (p.key === 'hold' && p.missing?.length) title = `${p.how}\n没有锁的快照：\n${p.missing.slice(0, 12).join('\n')}`
    if (p.key === 'vault') { title = `${p.how}${p.reason ? '。' + p.reason : ''}`; extra = `${nowMini(p.now)}<button class="text" data-action="openVault" title="查看保险库">详情</button>` }
  }
  return `<div class="layer ${p.state === 'on' ? 'on' : 'off'}" data-layer="${p.key}">${icon(P_ICON[p.key])}<span class="nm">${esc(p.name)}</span>
    <span class="how ${cls}" title="${esc(title)}">${detail}</span>
    <span class="end"><span class="pstate ${p.state}">${(p.key === 'vault' && V_VERDICT[p.verdict]) || P_STATE[p.state] || p.state}</span>${extra}</span></div>`
}

/* ======================= 时间线 ======================= */
function keepText(type) {
  if (type === 'manual') return '手动快照不按计划清理，也不计入计划统计'
  const n = ST.config?.keep?.[type]
  return n ? `保留最近 ${n} 个，约 ${KEEP_SPAN[type](n)}` : ''
}
function renderTypes() {
  const r = curRoot(), counts = r?.counts || {}
  $('#typeSeg').innerHTML = PLANS.filter((p) => p.key !== 'manual' || counts.manual).map((p) => `<button data-action="type" data-type="${p.key}" aria-pressed="${S.type === p.key}">${p.label} <span class="n">${counts[p.key] ?? 0}</span></button>`).join('')
  $('#keepText').textContent = keepText(S.type)
}
function tickLabels(type, list) {
  if (type !== 'frequent' && type !== 'hourly') return list.map((s) => ({ text: mdhm(s.t), d: true }))
  const gap = type === 'frequent' ? 6 : 2
  const days = list.map((s, i) => i === 0 || dayKey(list[i - 1].t) !== dayKey(s.t))
  let last = -99
  return list.map((s, i) => {
    const d = new Date(s.t)
    if (days[i]) { last = i; return { text: mdhm(s.t).slice(0, 5), d: true } }
    const want = type === 'frequent' ? d.getMinutes() === 0 && d.getHours() % 2 === 0 : d.getHours() % 3 === 0
    const nearDay = days.some((x, j) => x && Math.abs(j - i) < gap)
    if (!want || nearDay || i - last < gap) return null
    last = i; return { text: hm(s.t) }
  })
}
function renderStrip() {
  const root = curRoot(), list = typeList(root, S.type), strip = $('#strip')
  if (!list.length) {
    const next = ST.timers?.[S.type]
    strip.innerHTML = `<div class="strip-empty">${icon('info')}${S.type === 'manual' ? '没有手动快照。' : `还没有${planOf(S.type).label}快照${next ? `，首次将在 ${mdhm(sec(next))} 生成` : ''}。`}</div>`
    return
  }
  const labels = tickLabels(S.type, list), st = ST.status
  const freq = latestOf(root, 'frequent')
  // 只有最新的 15 分钟快照确实过期时才标出断档（其他原因的“异常”不画断档）
  const gap = freq && now() - freq.t > st.stale_seconds * 1000 && (S.type === 'frequent' || S.type === 'hourly')
  strip.innerHTML = `<div class="ticks-row"><div class="ticks ${list.length < 12 ? 'few' : ''}" id="ticks" role="group" aria-label="${planOf(S.type).label}快照">${list.map((s, i) => {
    const lb = labels[i], d = new Date(s.t)
    const major = S.type !== 'frequent' || d.getMinutes() === 0
    const day = i > 0 && dayKey(list[i - 1].t) !== dayKey(s.t)
    return `<button class="tk ${major ? 'major' : ''} ${day ? 'day' : ''}" data-action="pick" data-name="${esc(s.name)}" aria-pressed="${S.snap?.name === s.name}" aria-label="${when(s.t)} 快照" title="${when(s.t)} · ${esc(s.name)}">${lb ? `<span class="lb ${lb.d ? 'd' : ''}">${lb.text}</span>` : ''}</button>`
  }).join('')}</div>${gap ? `<div class="gapnote" title="${esc(staleHint)}">${icon('alertTriangle')}${hm(freq.t)} 之后没有新快照</div>` : ''}</div>`
  const cur = $('#ticks [aria-pressed="true"]')
  if (cur) strip.scrollLeft = cur.offsetLeft - strip.clientWidth / 2
}
function selectSnap(snap, keepType = false) {
  if (!snap) return
  S.snap = snap
  if (!keepType) S.type = snap.label
  $('#jDate').value = dayKey(snap.t); $('#jTime').value = hm(snap.t)
  S.sel.clear()
  renderTypes(); renderStrip(); load()
}
function pickInitial() {
  const root = curRoot()
  for (const t of ['frequent', 'hourly', 'daily', 'weekly', 'manual']) { const s = latestOf(root, t); if (s) return s }
  return null
}

/* ======================= 文件区 ======================= */
const isDir = (it) => it.kind === 'dir'
const fIcon = (it) => `<span class="ficon ${isDir(it) ? 'dir' : ''} ${it.state === 'deleted' ? 'del' : ''}">${icon(isDir(it) ? 'folder' : 'file')}</span>`
const badge = (s, why = '') => `<span class="badge ${s}" title="${esc((s === 'unknown' && WHY_TIP[why]) || STATE_TIP[s] || '')}">${STATE_LABEL[s] || s}</span>`
function renderBar() {
  const root = curRoot()
  $('#rootSeg').innerHTML = roots().map((r) => `<button data-action="root" data-ds="${esc(r.dataset)}" aria-pressed="${S.root === r.dataset}" class="${r.retired ? 'retired' : ''}" title="${esc(`${r.mountpoint}（${r.dataset}）${r.retired ? '：已停止备份，快照过期前仍可浏览和找回' : ''}`)}">${icon(r.retired ? 'history' : r.mountpoint === '/home' ? 'home' : 'folder')}${esc(r.label)}${r.retired ? '<span class="ret">已停止</span>' : ''}</button>`).join('')
  if (!root) { $('#crumbs').innerHTML = ''; $('#filterSeg').innerHTML = ''; $('#fInfo').innerHTML = ''; return }
  const segs = S.rel ? S.rel.split('/') : []
  $('#crumbs').innerHTML = [`<button data-action="cd" data-rel="" title="${esc(root.mountpoint)}">${esc(root.mountpoint)}</button>`, ...segs.map((s, i) => `<span class="sep">/</span><button data-action="cd" data-rel="${esc(segs.slice(0, i + 1).join('/'))}" title="${esc(s)}">${esc(s)}</button>`)].join('')
  const items = S.list?.items || [], n = (s) => items.filter((i) => i.state === s).length
  $('#filterSeg').innerHTML = [['all', '全部', items.length], ['deleted', '已删除', n('deleted')], ['modified', '已修改', n('modified')]].map(([k, t, c]) => `<button data-action="filter" data-f="${k}" aria-pressed="${S.filter === k}">${t} <span class="n">${S.list ? c : ''}</span></button>`).join('')
  const L = S.list
  const notes = []
  if (L?.skipped) notes.push(`<span class="skip" title="没有权限读取的条目不会显示">${L.skipped} 项无权限读取，已跳过</span>`)
  if (L?.truncated) notes.push(`<span class="skip" title="${esc(L.truncated)}">${icon('alert')}结果不完整：${esc(L.truncated)}</span>`)
  if (L?.unknown) notes.push(`<span class="skip" title="${esc(WHY_TIP[L.live] || '现在的位置无法读取')}">${icon('alert')}${L.unknown} 项无法与现在比较（${esc(L.live === 'forbidden' ? '没有权限' : L.live === 'link' ? '现在是链接' : '读取失败')}），不代表已删除</span>`)
  if (L?.incomplete) notes.push(`<span class="skip" title="${esc(L.incomplete)}">${icon('alert')}结果不完整：${esc(L.incomplete)}</span>`)
  if (root.retired) notes.unshift(`<span class="skip retired-note" title="不再拍新快照；已有快照按保留规则过期，过期前可以浏览和找回">${icon('history')}已停止备份，快照过期前可找回</span>`)
  $('#fInfo').innerHTML = S.snap ? `<span class="snapchip ellipsis" title="${esc(`${root.mountpoint}/.zfs/snapshot/${S.snap.name}`)}">${icon('clock')}正在查看 <b>${when(S.snap.t)}</b> 的快照 <span class="mono">${esc(S.snap.name)}</span></span>${notes.join('')}
    <span class="ro">${icon('lock')}<span>快照只读，找回只会复制到 ${esc(ST.restore_root)}，不会覆盖现有文件</span></span>` : ''
}
function renderTable() {
  const t = $('#table'), root = curRoot()
  const ae = document.activeElement
  if (ae && ae !== t && t.contains(ae)) S.focus = { rel: ae.closest('[data-rel]')?.dataset.rel ?? null, act: ae.dataset.action || null }
  else if (ae === t) S.focus = { table: true }
  drawTable(t, root)
  if (S.focus && !S.loading) {
    const f = S.focus; S.focus = null
    const lost = !document.activeElement || document.activeElement === document.body || t.contains(document.activeElement)
    if (lost) {
      const row = f.rel != null ? $(`.tr[data-rel="${CSS.escape(f.rel)}"]`, t) : null
      const el = (row && (f.act ? $(`[data-action="${f.act}"]`, row) : $('.nm', row))) || (f.act === 'more' && $('[data-action="more"]', t)) || $('.tr:not(.th) .nm', t) || t
      el.focus()
    }
  }
}
function drawTable(t, root) {
  const head = `<div class="tr th"><span></span><span>名称</span><span>与现在相比</span><span>快照中修改时间</span><span style="text-align:right;padding-right:6px">大小</span><span></span></div>`
  if (!root) { t.innerHTML = `<div class="center"><div class="box err">${icon('alertTriangle')}<h3>没有可浏览的备份</h3><p>配置里的目录都不在 ZFS 上，或者无法读取 ZFS 信息。</p></div></div>`; return }
  if (!S.snap) {
    const other = snapsOf(root).length
    t.innerHTML = `<div class="center"><div class="box">${icon('clock')}<h3>${other ? `还没有${planOf(S.type).label}快照` : '这里还没有快照'}</h3><p>${other ? '可以切换到其他类别查看。' : '自动快照生成后即可浏览。'}</p></div></div>`
    return
  }
  if (S.loading) { t.innerHTML = head + Array.from({ length: 8 }, (_, i) => `<div class="skrow"><span></span><span class="skel" style="width:${40 + ((i * 37) % 40)}%"></span><span class="skel" style="width:50px"></span><span class="skel"></span><span class="skel"></span><span></span></div>`).join(''); return }
  if (S.error) {
    const e = S.error, gone = e.code === 'gone'
    const missing = e.code === 'missing' || e.code === 'not_dir' || e.code === 'link'
    t.innerHTML = `<div class="center"><div class="box err">${icon('alertTriangle')}<h3>${esc(missing ? `${when(S.snap.t)} 的快照里没有这个文件夹` : e.message)}</h3>
      <p>${gone ? '快照会按保留数量自动清理。请改选更新的时间点，或切换到更长周期的快照。' : missing ? '它可能是之后才创建的，可以改选更晚的快照，或返回上一级。' : e.code === 'forbidden' ? '当前用户没有读取权限。' : '读取快照失败。'}</p>
      <div class="acts">${gone ? '<button class="primary" data-action="pickLatest">改看最新快照</button>' : ''}${missing && S.rel ? '<button class="line" data-action="up" data-icon="arrowLeft">返回上一级</button>' : ''}<button class="line" data-action="reload" data-icon="refresh">重试</button></div></div></div>`
    hydrate(t); return
  }
  const L = S.list
  if (!L) { t.innerHTML = ''; return }
  const rows = L.items.filter((i) => S.filter === 'all' || i.state === S.filter)
  if (!rows.length) {
    const here = S.rel ? S.rel.split('/').pop() : root.mountpoint
    const msg = S.q ? `在 ${esc(here)} 里没有找到“${esc(S.q)}”` : L.items.length ? `这里没有${S.filter === 'deleted' ? '被删除' : '被修改'}的条目` : '这个文件夹在快照里是空的'
    t.innerHTML = head + `<div class="center"><div class="box">${icon(S.q ? 'search' : 'folderOpen')}<h3>${msg}</h3>${S.q ? '<p>搜索范围是当前文件夹及其子文件夹。</p>' : ''}</div></div>`
    return
  }
  const shown = rows.slice(0, S.limit), rest = rows.length - shown.length
  t.innerHTML = head + shown.map((it) => {
    const sub = S.q && it.rel.includes('/') ? parentRel(it.rel).slice(S.rel ? S.rel.length + 1 : 0) : ''
    const sel = S.sel.has(it.rel)
    return `<div class="tr ${it.state} ${sel ? 'sel' : ''}" data-rel="${esc(it.rel)}">
      <span class="c-chk"><input type="checkbox" data-action="check" ${sel ? 'checked' : ''} aria-label="选择 ${esc(it.name)}" /></span>
      <span class="c-name">${fIcon(it)}<button class="nm ${isDir(it) ? 'd' : ''}" data-action="${isDir(it) ? 'open' : 'check'}" title="${esc(isDir(it) ? '打开 ' + it.name : it.name)}">${esc(it.name)}</button>${it.kind === 'link' ? `<span class="linkmark" title="链接到 ${esc(it.link)}">${icon('link')}</span>` : ''}${sub ? `<span class="sub">${esc(sub)}/</span>` : ''}</span>
      <span class="c-state">${badge(it.state, it.why)}</span>
      <span class="c-time">${mdhm(sec(it.mtime))}</span>
      <span class="c-size">${isDir(it) ? '—' : fmtSize(it.size)}</span>
      <span class="c-act"><button class="icon" data-action="restoreOne" data-icon="restore" aria-label="找回 ${esc(it.name)}" title="找回：复制到 ${esc(ST.restore_root)}，不覆盖现有文件"></button></span></div>`
  }).join('') + (rest > 0 ? `<div class="more-row"><button class="line" data-action="more">再显示 ${Math.min(PAGE, rest)} 项（还有 ${rest} 项）</button></div>` : '')
  hydrate(t)
}
function renderSel() {
  const bar = $('#selbar'), n = S.sel.size
  bar.hidden = !n
  if (!n) return
  bar.innerHTML = `<div class="grow"><b>已选 ${n} 项${n >= maxItems() ? `（一次最多 ${maxItems()} 项）` : ''}</b><small class="path">复制到 ${esc(restorePreview(S.snap, curRoot(), [...S.sel.keys()]))}/ ，不会覆盖现有文件</small></div>
    <button class="line" data-action="clearSel">取消选择</button><button class="primary" data-action="restoreSel" data-icon="restore">找回 ${n} 项</button>`
  hydrate(bar)
}
function renderFiles() { renderBar(); renderTable(); renderSel() }
async function load() {
  const seq = ++S.seq
  if (!S.snap || !curRoot()) { S.list = null; renderFiles(); return }
  S.loading = true; S.error = null; S.limit = PAGE; renderFiles()
  const p = { ds: S.root, snap: S.snap.name, path: S.rel }
  try {
    const list = S.q ? await api('/api/search?' + qs({ ...p, q: S.q })) : await api('/api/list?' + qs(p))
    if (seq !== S.seq) return
    S.list = list
  } catch (e) { if (seq !== S.seq) return; S.error = e; S.list = null }
  S.loading = false; renderFiles()
}
function cd(rel) { S.rel = rel; S.q = ''; $('#q').value = ''; S.filter = 'all'; S.sel.clear(); load() }
function switchRoot(ds) {
  const prev = S.snap, root = rootOf(ds)
  if (!root) return
  S.root = ds; S.rel = root.start_rel || ''; S.q = ''; $('#q').value = ''; S.filter = 'all'; S.sel.clear()
  const snap = prev ? resolveTime(root, prev.t, null, S.type) || pickInitial() : pickInitial()
  if (snap) selectSnap(snap, snap.label === S.type)
  else { S.snap = null; renderTypes(); renderStrip(); load() }
}

/* ======================= 找回 ======================= */
const R = { snap: null, root: null, items: [], phase: 'confirm', job: null, error: null, timer: null }
function openRestore(snap, root, items) {
  clearTimeout(R.timer)
  Object.assign(R, { snap, root, items, phase: 'confirm', job: null, error: null })
  renderRestore(); $('#restoreDlg').showModal()
}
function renderRestore() {
  const { snap, root, items, job } = R, n = items.length
  const baseRel = commonDir(items.map((i) => i.rel))
  const folder = restorePreview(snap, root, items.map((i) => i.rel))
  const failed = R.phase === 'done' && job.result === 'failed'
  $('#rTitle').textContent = R.phase === 'done' ? (failed ? '找回失败' : job.result === 'partial' ? '部分找回' : '已找回') : R.phase === 'lost' ? '无法获取找回进度' : `找回 ${n} 项`
  if (R.phase === 'lost') {
    $('#rBody').innerHTML = `<div class="alert-box">${icon('alert')}<div class="grow">${esc(R.error)}<small>找回可能仍在后台进行。稍后可以到 <span class="path">${esc(folder)}/</span> 查看，确认后再决定是否重新找回，重新找回不会覆盖已有文件。</small></div></div>`
    $('#rFoot').innerHTML = `<button class="primary" data-action="closeRestore">关闭</button>`
  } else if (R.phase === 'running') {
    const counting = job?.state === 'counting' || !job
    const pct = job && job.total_bytes ? Math.min(100, Math.round((job.done_bytes / job.total_bytes) * 100)) : 0
    $('#rBody').innerHTML = `<div class="lbl">${counting ? '正在统计要复制的内容…' : `正在复制 ${job.processed} / ${job.total_files} 个文件`}</div>
      <span class="progress ${counting ? 'indet' : ''}" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct}" aria-label="找回进度"><i style="width:${pct}%"></i></span>
      <small>${counting ? '' : `${fmtSize(job.done_bytes)} / ${fmtSize(job.total_bytes)}`}　复制到 <span class="path">${esc(folder)}/</span></small>`
    $('#rFoot').innerHTML = `<button class="primary" disabled><span class="spin"></span>正在复制…</button>`
  } else if (R.phase === 'done') {
    const renamed = job.items.filter((i) => i.renamed).length
    const counts = [`已复制 ${job.copied} 个文件`, job.failed ? `${job.failed} 项失败` : '', job.skipped ? `跳过 ${job.skipped} 项` : ''].filter(Boolean).join('，')
    const errs = job.failed ? `<div class="alert-box" role="alert">${icon('alert')}<div class="grow">${job.failed} 项未能复制（例如没有读取权限、磁盘已满）。${job.failed > job.errors.length ? `下面列出前 ${job.errors.length} 项。` : ''}<div class="errlist">${job.errors.map(esc).join('<br>')}</div></div></div>` : ''
    const skip = job.skipped ? `<small>跳过 ${job.skipped} 个特殊文件（设备、管道等），它们无法复制。</small>` : ''
    if (failed) {
      $('#rBody').innerHTML = `<div class="done-box bad"><h3>${icon('alertTriangle')}没有找回任何内容</h3><p>${job.message && job.message !== '没有找回任何内容' ? `${esc(job.message)}。` : ''}原位置的文件没有改动，找回目录里也没有留下不完整的文件。</p></div>${errs}${skip}`
      $('#rFoot').innerHTML = `<button class="primary" data-action="closeRestore">关闭</button>`
    } else {
      $('#rBody').innerHTML = `<div class="done-box ${job.result === 'partial' ? 'part' : ''}"><h3>${icon(job.result === 'partial' ? 'alertTriangle' : 'checkCircle')}${esc(counts)}</h3><p>原位置的文件没有改动。${renamed ? `其中 ${renamed} 项在找回目录里已有同名内容，已自动加序号。` : ''}${job.failed ? '失败的文件没有留下不完整的副本。' : ''}</p></div>
        <div class="done-list">${job.items.slice(0, 8).map((i) => `<div>${icon('file')}<span class="path">${esc(i.target)}${i.renamed ? `<span class="ren">同名已存在，改名为「${esc(i.target.split('/').pop())}」</span>` : ''}${i.partial ? '<span class="ren">其中有内容未能复制</span>' : ''}</span></div>`).join('')}
          ${job.items.length > 8 ? `<small>另外 ${job.items.length - 8} 项</small>` : ''}</div>
        ${errs}${skip}
        <div class="copyline"><span class="path">${esc(job.folder)}/</span><button data-action="copy" data-text="${esc(job.folder)}" data-icon="copy" aria-label="复制路径" title="复制路径"></button></div>`
      $('#rFoot').innerHTML = `<button class="line" data-action="closeRestore">完成</button><button class="primary" data-action="openFolder" data-icon="folderOpen">打开所在文件夹</button>`
    }
  } else {
    const still = items.filter((i) => i.state !== 'deleted').length
    const known = items.filter((i) => i.size != null && !isDir(i))
    const size = known.reduce((a, i) => a + i.size, 0)
    const pool = ST.pools?.[0]
    $('#rBody').innerHTML = `
      <dl class="kv"><dt>来自</dt><dd>${when(snap.t)} 的快照 <span class="mono" style="color:var(--muted)">${esc(snap.name)}</span></dd>
        <dt>原位置</dt><dd class="path">${esc(fullPath(root, baseRel).replace(/\/$/, ''))}/</dd></dl>
      <div class="items">${items.slice(0, 5).map((i) => `<div>${fIcon(i)}<span class="ellipsis" title="${esc(i.rel)}">${esc(baseRel ? i.rel.slice(baseRel.length + 1) : i.rel)}</span>${badge(i.state)}<span class="sz">${isDir(i) ? '' : fmtSize(i.size)}</span></div>`).join('')}
        ${n > 5 ? `<div class="more">另外 ${n - 5} 项</div>` : ''}</div>
      <div><div class="lbl" style="margin-bottom:4px">复制到</div><div class="copyline"><span class="path">${esc(folder)}/</span><button data-action="copy" data-text="${esc(folder)}" data-icon="copy" aria-label="复制路径" title="复制路径"></button></div></div>
      <div class="safe">${icon('shield')}<div><b>只复制，不覆盖。</b>现有文件不会被改动或删除。找回目录里已有同名内容时自动加序号，例如「名字 (2)」。${still ? `<br>其中 ${still} 项现在仍存在，找回的是快照里的版本，与现有文件并存。` : ''}</div></div>
      ${R.error ? `<div class="alert-box">${icon('alert')}<div class="grow">${esc(R.error)}</div></div>` : ''}
      ${known.length ? `<small>文件大小约 ${fmtSize(size)}${items.some(isDir) ? '（不含文件夹内容）' : ''}${pool ? `，磁盘可用 ${fmtSize(pool.free)}` : ''}</small>` : ''}`
    $('#rFoot').innerHTML = `<button class="line" data-action="closeRestore">取消</button><button class="primary" data-action="doRestore">${icon('restore')}开始找回</button>`
  }
  hydrate($('#restoreDlg'))
}
/** 提交前重新核对：位置还在可浏览范围内、快照还在、条目数量在上限以内 */
function restoreProblem() {
  const root = rootOf(R.root?.dataset)
  if (!root) return '这个位置已不在可浏览的范围内，请关闭后重新选择'
  if (!snapsOf(root).some((x) => x.name === R.snap?.name)) return '这个快照已不存在（可能已按保留规则清理），请关闭后重新选择时间'
  if (!R.items.length) return '没有选择要找回的条目'
  if (R.items.length > maxItems()) return `一次最多找回 ${maxItems()} 项，请分批找回`
  return ''
}
async function doRestore() {
  const bad = restoreProblem()
  if (bad) { R.error = bad; renderRestore(); return }
  R.phase = 'running'; R.error = null; R.job = null; renderRestore()
  try {
    R.job = await api('/api/restore', { ds: R.root.dataset, snap: R.snap.name, paths: R.items.map((i) => i.rel) })
    pollRestore()
  } catch (e) { R.phase = 'confirm'; R.error = e.message; renderRestore() }
}
async function pollRestore(tries = 0) {
  let j
  try { j = await api(`/api/restore/${R.job.id}`) } catch (e) {
    // 偶发连接失败时重试几次；仍然失败就如实说明，不退回确认页（避免重复找回）
    if (tries < 5) { R.timer = setTimeout(() => pollRestore(tries + 1), 1000); return }
    R.phase = 'lost'; R.error = `无法获取找回进度：${e.message}`; renderRestore(); return
  }
  R.job = j
  if (j.state === 'done' || j.state === 'failed') {
    R.phase = 'done'
    if (j.items.length) { S.sel.clear(); renderSel(); renderTable() }
    renderRestore(); $('#rFoot .primary')?.focus(); return
  }
  renderRestore()
  R.timer = setTimeout(pollRestore, 400)
}
async function openFolder() {
  try {
    const r = await api('/api/open-folder', { job: R.job?.id })
    toast(r.ok ? `已在文件管理器中打开 ${r.folder}` : r.error)
  } catch (e) { toast(e.message) }
}

/* ======================= 找回误删的文件（抽屉） ======================= */
const G = { places: [], place: null, placeKey: null, time: null, date: '', clock: '', res: null, resKey: null, loading: false, error: null, checked: new Set(), seq: 0 }
const placeKey = (p) => (p ? `${p.ds}:${p.rel}` : null)
const gPlace = () => (G.place != null ? G.places[G.place] || null : null)
const gSnap = () => { const p = gPlace(), r = p && rootOf(p.ds); return r && G.time != null ? resolveTime(r, G.time, null, 'frequent') : null }
const gKey = () => { const p = gPlace(), s = gSnap(); return p && s ? `${placeKey(p)}@${s.name}` : null }
const gValid = () => !!G.res && G.resKey === gKey() // 结果必须对应当前的位置和快照
function placesFromConfig() {
  const out = [], seen = new Set()
  const add = (ds, rel, label, kind) => { const k = `${ds}:${rel}`; if (seen.has(k) || !rootOf(ds)) return; seen.add(k); out.push({ ds, rel, label, kind }) }
  const cur = curRoot()
  if (cur && S.rel && S.rel !== cur.start_rel) add(cur.dataset, S.rel, '当前浏览的文件夹', 'cur')
  for (const d of ST.dirs) {
    const r = rootOf(d.dataset); if (!r) continue
    const rel = d.path === r.mountpoint ? '' : d.path.slice(r.mountpoint === '/' ? 1 : r.mountpoint.length + 1)
    add(r.dataset, rel, d.path, 'dir')
  }
  for (const r of roots().filter((x) => x.retired)) add(r.dataset, '', `${r.mountpoint}`, 'retired')
  return { out, add }
}
function syncPlace() {
  // 位置列表每次重建，序号会变：按位置键重新找到原来选的位置；找不到就清空，旧结果作废
  const i = G.placeKey ? G.places.findIndex((p) => placeKey(p) === G.placeKey) : -1
  G.place = i >= 0 ? i : null
  if (i < 0) G.placeKey = null
  if (!gValid()) { G.res = null; G.resKey = null; G.checked.clear() }
}
async function openGuide() {
  const { out, add } = placesFromConfig()
  G.places = out
  syncPlace()
  renderGuide(); openDrawer('guide')
  if (gPlace() && gSnap() && !G.res && !G.loading) guideLoad()
  // 再补上每个备份目录下一层的文件夹（取自最新快照），方便直接选
  for (const p of out.filter((x) => x.kind === 'dir')) {
    const root = rootOf(p.ds), snap = pickLatestAny(root)
    if (!snap) continue
    try {
      const l = await api('/api/list?' + qs({ ds: p.ds, snap: snap.name, path: p.rel }))
      l.items.filter(isDir).slice(0, 8).forEach((i) => add(p.ds, i.rel, fullPath(root, i.rel), 'sub'))
    } catch { /* 读取失败时只保留备份目录本身 */ }
  }
  G.places = out
  syncPlace()
  if (!$('#guide').hidden) renderGuide()
}
const pickLatestAny = (root) => { const l = snapsOf(root); return l[l.length - 1] || null }
function renderGuide() {
  const place = gPlace(), snap = gSnap(), root = place ? rootOf(place.ds) : curRoot()
  const oldest = snapsOf(root)[0]
  const t0 = now(), today8 = dayStart(t0) + 8 * 3600e3
  const quick = [['1 小时前', t0 - 3600e3], ...(t0 > today8 ? [['今天 08:00', today8]] : []), ['昨天此时', t0 - 864e5], ...(oldest ? [[`最早 ${mdhm(oldest.t)}`, oldest.t]] : [])]
  let res = ''
  if (place && snap) {
    if (G.loading) res = `<div class="dlist">${Array.from({ length: 4 }, () => '<div class="dl-row"><span></span><span></span><span class="skel"></span><span></span></div>').join('')}</div><small>正在对比 ${when(snap.t)} 的快照与现在…</small>`
    else if (G.error) res = `<div class="alert-box">${icon('alert')}<div class="grow">${esc(G.error)}</div></div>`
    else if (gValid()) {
      const items = G.res.items, lim = maxItems(), over = items.length > lim
      const ex = G.res.unknown_examples?.length ? `<small class="mono">${esc(G.res.unknown_examples.join('、'))}</small>` : ''
      const notes = `${G.res.truncated ? `<div class="alert-box warnish">${icon('alert')}<div class="grow">结果不完整：${esc(G.res.truncated)}。请选更小的文件夹再试。</div></div>` : ''}${G.res.incomplete ? `<div class="alert-box warnish" role="status">${icon('alert')}<div class="grow">结果不完整：${esc(G.res.incomplete)}。这些位置里的文件没有列入下面的结果。${ex}</div></div>` : ''}${G.res.skipped ? `<small>快照里 ${G.res.skipped} 项无权限读取，已跳过。</small>` : ''}`
      if (!items.length) res = G.res.incomplete || G.res.truncated
        ? `${notes}<small>在能读取的位置里，没有找到 ${when(snap.t)} 之后被删除的文件。</small>`
        : `<div class="center" style="padding:16px"><div class="box">${icon('checkCircle')}<h3>那时有的文件现在都还在</h3><p>${when(snap.t)} 之后，${esc(fullPath(root, place.rel))} 里没有文件被删除。可以试试更早的时间。</p></div></div>${notes}`
      else res = `${notes}<label class="dl-all"><input type="checkbox" data-gaction="all" ${G.checked.size && G.checked.size === Math.min(items.length, lim) ? 'checked' : ''} />${over ? `选中前 ${lim} 项（共 ${items.length} 项，一次最多找回 ${lim} 项，请分批）` : `全选（${items.length} 项）`}</label>
        <div class="dlist">${items.map((i) => `<label class="dl-row"><input type="checkbox" data-gaction="one" data-rel="${esc(i.rel)}" ${G.checked.has(i.rel) ? 'checked' : ''} />${fIcon(i)}<span class="nm"><b>${esc(i.name)}</b><small>${esc(fullPath(root, parentRel(i.rel)).replace(/\/$/, ''))}/</small></span><span class="sz">${isDir(i) ? '文件夹' : fmtSize(i.size)}</span></label>`).join('')}</div>`
    }
  }
  $('#guideBody').innerHTML = `
    <div class="step ${place ? 'done' : ''}"><h3><span class="no">1</span>文件原来在哪个文件夹？</h3>
      <div class="opts">${G.places.map((p, i) => {
        const full = fullPath(rootOf(p.ds), p.rel)
        const [name, side] = p.kind === 'cur' ? [p.label, full] : p.kind === 'sub' ? [full.split('/').pop(), full.slice(0, full.lastIndexOf('/') + 1)] : [full, p.kind === 'retired' ? '已停止备份' : '备份目录']
        return `<button class="opt" data-gaction="place" data-i="${i}" aria-pressed="${G.place === i}" title="${esc(full)}">${icon(p.kind === 'cur' ? 'clock' : p.kind === 'retired' ? 'history' : 'folder')}<span class="ol">${esc(name)}</span><span class="path">${esc(side)}</span></button>`
      }).join('') || '<small>没有可用的备份目录。</small>'}</div></div>
    <div class="step ${snap ? 'done' : ''}"><h3><span class="no">2</span>什么时候它还在？</h3>
      <div class="chips">${quick.map(([t, v]) => `<button data-gaction="time" data-t="${v}" aria-pressed="${G.time === v && !G.date}">${t}</button>`).join('')}</div>
      <div class="dt-row">或指定<input class="field" type="date" id="gDate" value="${G.date}" aria-label="日期" /><input class="field" type="time" id="gTime" value="${G.clock}" aria-label="时间" /></div>
      ${place && snap ? `<div class="resolved">${icon('clock')}将对比 ${when(snap.t)} 的快照（${planOf(snap.label).label}）</div>` : place && G.time != null ? `<div class="resolved" style="color:var(--red)">${icon('alert')}${oldest ? `比最早的快照（${mdhm(oldest.t)}）还早，没有可用的快照` : '这里还没有快照'}</div>` : ''}</div>
    <div class="step"><h3><span class="no">3</span>那时有、现在没有的文件${gValid() && !G.loading ? `（${G.res.items.length}）` : ''}</h3>
      ${res || '<small>选好文件夹和时间后，这里会列出结果。</small>'}</div>`
  const n = gValid() ? G.checked.size : 0
  $('#guideFoot').innerHTML = `<button class="line" data-gaction="view" ${place && snap ? '' : 'disabled'}>在文件区查看</button><button class="primary" data-gaction="restore" ${n && n <= maxItems() ? '' : 'disabled'}>${icon('restore')}找回 ${n || ''} 项</button>`
}
async function guideLoad() {
  const place = gPlace(), snap = gSnap(), key = gKey()
  const seq = ++G.seq
  G.res = null; G.resKey = null; G.error = null; G.checked.clear()
  if (!place || !snap) { G.loading = false; renderGuide(); return }
  G.loading = true; renderGuide()
  try {
    const res = await api('/api/deleted?' + qs({ ds: place.ds, snap: snap.name, path: place.rel }))
    if (seq !== G.seq) return
    G.res = res; G.resKey = key // 不默认全选：由用户勾选要找回的条目
  } catch (e) { if (seq !== G.seq) return; G.error = e.message }
  G.loading = false; renderGuide()
}

/* ======================= 备份目录（抽屉） ======================= */
const D = { flash: null, edit: null } // edit: { scope: 'local' | 'vault', path, value }
const EDIT_NOTE = {
  local: '旧目录如果不再被任何目录覆盖，它的快照会按保留规则逐步过期，不会立即删除。',
  vault: '旧目录在保险库里的历史会保留，并受保护。',
}
function editRow(scope, path) {
  return `<form class="diredit" data-edit-form="${scope}">
    <label class="lbl" for="editInput">把 <span class="mono">${esc(path)}</span> 改为</label>
    <div class="row-input"><input id="editInput" class="field mono" value="${esc(D.edit.value)}" autocomplete="off" spellcheck="false" />
      <button type="button" class="line" data-action="cancelEdit">取消</button><button type="submit" class="primary" data-icon="lock">保存</button></div>
    <small>${esc(EDIT_NOTE[scope])}${scope === 'vault' ? esc(vaultDirRule()) : ''}保存时只需输入一次管理员密码，修改失败时配置保持不变。</small>
  </form>`
}
function startEdit(scope, path) {
  D.edit = { scope, path, value: path }
  renderDirs()
  const input = $('#editInput'); input.focus(); input.select()
  $('#dirsBody .diredit').scrollIntoView({ block: 'nearest' }) // 连同下方提示一起露出
}
function cancelEdit() {
  const ed = D.edit; D.edit = null; renderDirs()
  if (ed) $(`#dirsBody button[data-action=editDir][data-scope="${ed.scope}"][data-path="${CSS.escape(ed.path)}"]`)?.focus()
}
async function saveEdit() {
  const ed = D.edit; if (!ed) return
  const nv = $('#editInput').value.trim().replace(/(.)\/+$/, '$1')
  if (!nv.startsWith('/')) { toast('请输入以 / 开头的完整路径'); $('#editInput').focus(); return }
  if (nv === ed.path) { cancelEdit(); return }
  D.edit = null // 无论结果如何，之后都按配置重新显示：失败时恢复原值
  if (ed.scope === 'vault') await adminDo('vault-replace-dir', [ed.path, nv], `保险库目录 ${ed.path} 改为 ${nv}`)
  else await adminDo('replace-dir', [ed.path, nv], `备份目录 ${ed.path} 改为 ${nv}`, (r) => (r.retired_dataset ? `。${r.retired_dataset} 不再被任何目录覆盖，它的快照会按保留规则逐步过期，不会立即删除` : ''))
}
const vaultLayer = () => ST?.protection.find((p) => p.key === 'vault')
function renderDirs() {
  const cfg = ST.config, keep = cfg.keep, v = cfg.vault, lim = ST.limits
  const rep = vaultLayer()?.report, nowSt = vaultLayer()?.now, de = v.dir_excludes || {}
  const fk = D.flash?.kind
  const flash = D.flash ? `<div class="${fk === 'ok' ? 'safe' : fk === 'cancel' ? 'alert-box warnish' : 'alert-box'}" role="status">${icon(fk === 'ok' ? 'checkCircle' : 'alert')}<div class="grow">${esc(D.flash.text)}</div>${D.flash.now && canRequest(nowSt) ? '<button class="line flash-now" data-action="vaultNow" data-icon="upload">立即备份</button>' : ''}</div>` : ''
  const spans = PLANS.slice(0, 4).map((p) => `${p.label}快照约 ${KEEP_SPAN[p.key](keep[p.key])}`).join('、')
  const small = PLANS.slice(0, 4).some((p) => keep[p.key] < KEEP_SMALL[p.key])
  const localRows = ST.dirs.map((d) => {
    if (D.edit?.scope === 'local' && D.edit.path === d.path) return editRow('local', d.path)
    const lt = d.latest ? sec(d.latest.creation) : null
    const sub = d.error ? d.error : lt ? ago(lt) : `${d.latest_manual ? `最近手动快照 ${mdhm(sec(d.latest_manual.creation))} · ` : ''}${ST.timers?.frequent ? `下次运行 ${hm(sec(ST.timers.frequent))}` : '等待首次运行'}`
    return `<div class="dirrow"><span class="p">${esc(d.path)}</span>
      <span class="lt ${lt ? '' : 'wait'}">${d.error ? '无法快照' : lt ? when(lt) : '等待首次自动快照'}<small>${esc(sub)}</small></span>
      <span class="acts"><button class="icon" data-action="editDir" data-scope="local" data-path="${esc(d.path)}" data-icon="edit" aria-label="修改 ${esc(d.path)}" title="修改目录"></button><button class="icon" data-action="rmDir" data-path="${esc(d.path)}" data-icon="close" aria-label="停止备份 ${esc(d.path)}" title="${ST.dirs.length <= 1 ? '至少要保留一个备份目录' : '停止备份（已有快照保留到过期）'}" ${ST.dirs.length <= 1 ? 'disabled' : ''}></button></span>
      <span class="ds">${icon('database')}${esc(d.dataset || '不在 ZFS 上')}${d.peers.length ? ` · 与 ${esc(d.peers.join('、'))} 同数据集` : ''}</span></div>`
  }).join('')
  const cover = roots().map((r) => {
    const ex = r.also.examples, exc = r.also.excluded
    if (!ex.length && !exc.length) return ''
    return `<div class="safe">${icon('info')}<div><b class="mono">${esc(r.dataset)}</b>：${ex.length ? `同一数据集里的 ${esc(ex.join('、'))}${r.also.more ? ` 等 ${ex.length + r.also.more} 个目录` : ''} 也会一并备份。` : ''}${exc.length ? `不包括单独的数据集 ${esc(exc.join('、'))}。` : ''}</div></div>`
  }).join('')
  const num = (scope, key, val, range, label, hint) => `<label class="numbox"><span>${label}</span><span class="row"><input class="field" type="number" inputmode="numeric" min="${range.min}" max="${range.max}" value="${val}" data-num="${scope}:${key}" data-orig="${val}" aria-label="${label}" /><button class="line" data-action="saveNum" data-num="${scope}:${key}" disabled>保存</button></span>${hint ? `<small>${hint}</small>` : ''}</label>`
  const vrow = (p) => `<div class="dirrow simple"><span class="p">${esc(p)}</span><span class="acts"><button class="icon" data-action="vaultExclude" data-path="${esc(p)}" data-icon="filter" aria-label="排除设置 ${esc(p)}" title="设置不备份的子目录"></button><button class="icon" data-action="editDir" data-scope="vault" data-path="${esc(p)}" data-icon="edit" aria-label="修改 ${esc(p)}" title="修改目录"></button><button class="icon" data-action="rmVaultDir" data-path="${esc(p)}" data-icon="close" aria-label="不再拉取 ${esc(p)}" title="不再拉取（保险库里的历史按保留规则过期）"></button></span>
        ${vaultDirResult(rep, p, (de[p] || []).length)}</div>`
  const vEmpty = `<div class="vt-empty" role="status">${icon('inbox')}<span>保险库为空，拖入文件夹开始备份</span></div>`
  const vaultEdit = `      ${v.dirs.map((p) => (D.edit?.scope === 'vault' && D.edit.path === p ? editRow('vault', p) : vrow(p))).join('') || vEmpty}
      <div class="vt-drop" id="dropZone">${icon('folderPlus')}<b>把文件夹拖到这里加入备份</b><small>也可以拖到桌面的「备份与找回」图标上，或在文件管理器里右键 → 脚本 → 加入备份</small><button class="line" data-action="vaultManual" data-icon="plus">输入路径</button></div>
      <h4>全局排除规则 <small>对所有目录生效</small></h4>
      <div class="excl">${v.exclude.map((x) => `<span class="chip">${esc(x)}<button data-action="rmExclude" data-pattern="${esc(x)}" data-icon="close" aria-label="删除排除规则 ${esc(x)}" title="删除这条规则"></button></span>`).join('') || '<small>没有排除规则。</small>'}</div>
      <form class="addrow" id="exclForm"><input class="field" id="exclInput" placeholder="例如 dist/ 或 *.log" autocomplete="off" spellcheck="false" aria-label="新的排除规则" /><button class="line" type="submit" data-icon="plus">添加规则</button></form>`
  // PVE 管理时：目录以 PVE 最近一次实际同步的为准（报告里的），只显示、不在这里改
  const vaultPart = ST.vault_managed
    ? `${managedNote()}${(rep?.settings?.dirs || v.dirs).map((p) => `<div class="dirrow simple"><span class="p">${esc(p)}</span></div>`).join('') || vEmpty}`
    : vaultEdit
  $('#dirsBody').innerHTML = `${flash}
    ${cfg.error ? `<div class="alert-box">${icon('alert')}<div class="grow">${esc(cfg.error)}<small>${esc(cfg.path)}</small></div></div>` : ''}
    <section class="dsec" aria-labelledby="secLocal">
      <h3 id="secLocal">${icon('database')}<span class="grow">本机快照</span><button class="line" data-action="addDir" data-scope="local" data-icon="plus">添加目录</button></h3>
      <p class="dnote">ZFS 按数据集拍快照，同一数据集里的其他目录会一并备份。${cfg.using_default ? '当前使用默认配置。' : ''}</p>
      ${localRows}
      <div class="cover">${cover}</div>
      <h4>每类保留数量</h4>
      <div class="keepgrid">${PLANS.slice(0, 4).map((p) => num('keep', p.key, keep[p.key], lim.keep, p.label, `约 ${KEEP_SPAN[p.key](keep[p.key])}`)).join('')}</div>
      <div class="alert-box warnish" id="keepWarn" ${small ? '' : 'hidden'} style="margin-top:8px">${icon('alert')}<div class="grow">设得很小时，误删后发现得晚就只能靠更长周期的快照或保险库。</div></div>
      <div class="safe" style="margin-top:8px;background:var(--paper);color:var(--muted)">${icon('history')}<div>移除目录只表示以后不再新拍快照，已有快照按保留数量自然过期（${esc(spans)}）。整个数据集都不再备份时，它会出现在文件区的「已停止」位置里，过期前仍可浏览和找回。调小保留数量后，超出的旧快照会在下次运行时清理。</div></div>
    </section>
    <section class="dsec" aria-labelledby="secVault">
      <h3 id="secVault">${icon('hardDrive')}<span class="grow">异地保险库（只备份代码）</span><span id="vNowBtn">${nowButton(nowSt)}</span><button class="text" data-action="openVault" data-icon="list">保险库快照</button></h3>
      <div id="vNowBox">${nowBox(nowSt)}</div>
      <p class="dnote">PVE 每 ${v.every_minutes} 分钟用 rsync 拉取下面的目录，按排除规则跳过依赖和缓存，拉完在 PVE 上拍快照并加锁。${esc(vaultDirRule())}</p>
      ${vaultPart}
      <h4>选项</h4>
      <label class="toggle"><input type="checkbox" data-toggle="keep_env" ${v.keep_env ? 'checked' : ''} aria-describedby="keepEnvNote" />保留 .env 密钥文件</label>
      <small class="tnote" id="keepEnvNote">开启时即使 .gitignore 忽略了 .env 也照样备份。关闭只是不再强制备份，并不会排除 .env；要排除请在上面添加规则，例如 .env</small>
      <label class="toggle"><input type="checkbox" data-toggle="respect_gitignore" ${v.respect_gitignore ? 'checked' : ''} />遵守各仓库的 .gitignore</label>
      <div class="setgrid" style="margin-top:6px">
        ${num('vault', 'every_minutes', v.every_minutes, lim.vault.every_minutes, '频率（分钟）', `${lim.vault.every_minutes.min}–${lim.vault.every_minutes.max}`)}
        ${num('vault', 'keep_all_days', v.keep_all_days, lim.vault.keep_all_days, '全部保留（天）', '这些天内每次拉取都保留')}
        ${num('vault', 'keep_daily_days', v.keep_daily_days, lim.vault.keep_daily_days, '每天一份保留（天）', '不少于全部保留的天数')}
      </div>
      ${rep && effectiveLine(rep) ? `<small>${esc(effectiveLine(rep))}</small>` : ''}
      <div class="safe floor">${icon('shield')}<div><b>${esc(floorText(rep))}</b>AI 无法通过改设置删掉保险库里的历史。</div></div>
    </section>`
  hydrate($('#dirsBody'))
}
function floorText(rep) {
  const s = rep?.settings || {}
  return `PVE 端保底：${s.keep_all_days_floor || 7} 天内全部保留，每天一份保留 ${s.keep_daily_days_floor || 30} 天，本机无法改短。`
}
function vaultDirResult(rep, path, nEx = 0) {
  const ex = nEx ? `<span class="ex">单独排除 ${nEx} 项</span>` : ''
  const eff = rep?.settings?.dirs || [], norm = (x) => x.replace(/\/+$/, '')
  const note = !rep ? '等待 PVE 首次备份' : !eff.length ? '' : eff.some((d) => norm(d) === norm(path)) ? 'PVE 最近一次运行已包含' : 'PVE 最近一次运行还没有包含这个目录'
  return ex || note ? `<span class="ds">${[ex, esc(note)].filter(Boolean).join(' · ')}</span>` : ''
}
function effectiveLine(rep) {
  const s = rep.settings, bits = []
  if (s.every_minutes) bits.push(`每 ${s.every_minutes} 分钟`)
  if (s.keep_all_days) bits.push(`全部保留 ${s.keep_all_days} 天`)
  if (s.keep_daily_days) bits.push(`每天一份 ${s.keep_daily_days} 天`)
  const line = bits.length ? `PVE 上次运行使用的设置：${bits.join(' · ')}` : ''
  return s.using_fallback_config ? `${line}${line ? '。' : ''}PVE 没取到最新配置，沿用了上次的有效配置` : line
}
function keepSpanUpdate(el) { // 输入保留数量时实时显示大约能保留多久
  const name = el.dataset.num.split(':')[1], n = Number(el.value), r = ST.limits.keep, hint = el.closest('.numbox')?.querySelector('small')
  if (hint) hint.textContent = Number.isInteger(n) && n >= r.min && n <= r.max ? `约 ${KEEP_SPAN[name](n)}` : `请输入 ${r.min}–${r.max} 的整数`
}
function keepWarnUpdate() {
  const small = $$('#dirsBody [data-num^="keep:"]').some((el) => el.tagName === 'INPUT' && Number(el.value) > 0 && Number(el.value) < KEEP_SMALL[el.dataset.num.split(':')[1]])
  const w = $('#keepWarn'); if (w) w.hidden = !small
}

/* ---------- 保险库提示：大规模删除、电脑离线、立即备份 ---------- */
// 不显示精确的找回截止时间：保留期按 PVE 的运行时间计算，按墙钟算出的期限不准（A4）
function anomalyOne(a) {
  if (!a.last_snapshot_before) return '检测到大规模删除'
  const floor = vaultLayer()?.report?.settings?.keep_all_days_floor || 7
  return `检测到大规模删除，删除前的快照（${mdhmY(sec(a.last_snapshot_before))}）还在保险库里，PVE 至少保留 ${floor} 天，请尽快找回`
}
function anomalyText(r) {
  const a = r?.anomalies || []
  return a.length ? `${anomalyOne(a[0])}${a.length > 1 ? `（${a.length} 个目录）` : ''}` : ''
}
const anomalyFull = (r) => (r?.anomalies || []).map((a) => `${anomalyOne(a)}${a.dir || a.reason ? `：${[a.dir, a.reason].filter(Boolean).join(' ')}` : ''}`).join('\n')
// 离线次数取 unreachable_since_last_report：上一份报告之后电脑连不上的轮次
const offlineText = (r) => (r?.unreachable_since_last_report?.count ? `电脑离线期间未备份（${r.unreachable_since_last_report.count} 次）` : '')
function offlineTip(r) {
  const u = r.unreachable_since_last_report, span = u.first && u.last ? `（${when(sec(u.first))} 到 ${when(sec(u.last))}）` : ''
  return `上一份报告之后，PVE 有 ${u.count} 轮连不上这台电脑${span}，这些轮次没有备份。电脑在线时会自动继续，不算故障。`
}
const NOW_TIP = '不用等下次定时，请 PVE 尽快备份一次，最迟约 10 分钟内开始（不需要密码）'
const NOW_TEXT = {
  requested: (n) => `已请求，等待 PVE 备份 · ${hm(sec(n.requested_at))} 请求，最迟约 10 分钟内开始`,
  late: (n) => `${hm(sec(n.requested_at))} 请求后已过 10 分钟仍未开始。PVE 可能离线，请求会保留到下次连上。`,
  done: (n) => `已完成 · ${hm(sec(n.finished_at))} 按请求备份成功`,
  failed: (n) => `已按请求备份（${hm(sec(n.finished_at))}），但${n.status === 'failed' ? '备份失败' : n.status === 'partial' ? '有目录没有同步成功' : '检测到大规模删除'}，详见保险库快照`,
  not_installed: () => '保险库尚未安装，暂时不能立即备份',
  empty: () => '保险库为空，没有可备份的目录',
  unknown: (n) => `无法判断立即备份请求的状态：${n.error}`,
}
const NOW_ICON = { done: 'checkCircle', failed: 'alert', late: 'alert', not_installed: 'info', unknown: 'alert' }
const canRequest = (n) => !!n && ['idle', 'late', 'done', 'failed', 'unknown'].includes(n.state)
const nowBox = (n) => (!n || n.state === 'idle' || n.state === 'empty' ? '' : `<div class="vt-now ${n.state}" role="status" tabindex="-1">${NOW_ICON[n.state] ? icon(NOW_ICON[n.state]) : '<span class="spin"></span>'}<span>${esc(NOW_TEXT[n.state](n))}</span></div>`)
const nowButton = (n) => (canRequest(n) ? `<button class="text" data-action="vaultNow" data-icon="upload" title="${NOW_TIP}">立即备份</button>` : '')
function nowMini(n) {
  if (!n || n.state === 'not_installed' || n.state === 'empty') return ''
  if (n.state === 'requested') return `<span class="vt-mini" tabindex="0" title="${esc(NOW_TEXT.requested(n))}"><span class="spin"></span>等待 PVE</span>`
  if (n.state === 'done') return `<span class="vt-mini ok" tabindex="0" title="${esc(NOW_TEXT.done(n))}">${icon('check')}已完成</span>`
  return `<button class="text" data-action="vaultNow" title="${esc(n.state === 'idle' ? NOW_TIP : NOW_TEXT[n.state](n))}">立即备份</button>`
}
function renderNowSlots() {
  const n = vaultLayer()?.now
  if ($('#vNowBtn')) { $('#vNowBtn').innerHTML = nowButton(n); $('#vNowBox').innerHTML = nowBox(n); hydrate($('#vNowBtn')) }
  if (!canRequest(n)) $$('#dirsBody .flash-now').forEach((b) => b.remove())
}
async function vaultNow(fromDrawer) {
  let r
  try { r = await api('/api/vault/now', {}) } catch (e) { r = { ok: false, error: e.message } }
  if (!r.ok) { toast(r.error); return }
  toast(r.repeated ? '已经请求过，正在等待 PVE 备份' : '已请求立即备份，最迟约 10 分钟内开始')
  const p = vaultLayer(); if (p) p.now = r.now
  renderOverview(); renderNowSlots()
  if (fromDrawer) $('#vNowBox .vt-now')?.focus()
  else $('#ovProtect [data-layer=vault] .vt-mini')?.focus()
}

/* ---------- 修改配置：都经 pkexec，由系统弹出密码框 ---------- */
let authBusy = false
// 保险库目录和排除规则改由 PVE 页面管理后（ST.vault_managed），本机不再改它们：不弹密码框，直接说明去哪里改。
// 后端对同一组操作也会拒绝（snapshot_ui/admin.py 的 VAULT_DIR_ACTIONS）；频率、保留天数等 vault-set 不在其内。
const pveManagedAction = (action) => !!ST?.vault_managed && action.startsWith('vault-') && action !== 'vault-set'
const managedNote = () => (ST?.vault_managed
  ? `<div class="safe" role="note">${icon('info')}<div class="grow">这台电脑的保险库目录和排除规则在 PVE 的保险库页面上管理，浏览和找回保险库里的文件也在那里。<a href="${esc(ST.vault_managed.url)}" target="_blank" rel="noopener noreferrer">打开保险库页面</a></div></div>`
  : '')
// 拖入文件夹、桌面图标和右键菜单的「加入备份」：PVE 管理时不打开加入窗口，打开目录抽屉，那里有保险库页面的链接
function managedStop() {
  if (!ST?.vault_managed) return false
  toast('保险库目录现在在 PVE 的保险库页面上管理，请到那里加入文件夹', 6000)
  if ($('#dirs').hidden) openDrawer('dirs')
  renderDirs()
  return true
}
async function adminDo(action, args, label, okExtra = null) {
  if (authBusy) return { ok: false, busy: true }
  if (pveManagedAction(action)) {
    const error = '保险库目录现在在 PVE 页面上管理，请到那里修改'
    D.flash = { kind: 'err', text: `未保存：${error}` }
    toast(D.flash.text)
    if (!$('#dirs').hidden) renderDirs()
    return { ok: false, managed: true, url: ST.vault_managed.url, error }
  }
  authBusy = true
  $('#aAction').textContent = label
  $('#authDlg').showModal()
  let r
  try { r = await api('/api/config', { action, args }) } catch (e) { r = { ok: false, error: e.message } }
  $('#authDlg').close()
  authBusy = false
  D.flash = r.ok ? { kind: 'ok', text: `已保存：${label}${okExtra ? okExtra(r) : ''}` } : { kind: r.canceled ? 'cancel' : 'err', text: r.canceled ? '已取消，配置未变' : `未保存：${r.error}` }
  toast(D.flash.text)
  try { await loadStatus(); renderAll(false) } catch (e) { toast(e.message) }
  if (!$('#dirs').hidden) renderDirs()
  return r
}
const DLG = { resolve: null }
// 保险库根目录由后端配置（vault.root，默认 /data）；界面只显示，不自己判断
const vaultRoot = () => (ST.config?.vault?.root || '/data').replace(/\/+$/, '') || '/'
const vaultDirRule = () => `保险库目录必须在 ${vaultRoot()} 下，且不能与已有目录互相包含。`
let checkTimer, checkSeq = 0
function openDirDlg() {
  $('#dirTitle').textContent = '添加本机快照目录'
  $('#dirHint').textContent = 'ZFS 按数据集拍快照，同一数据集里的其他目录会一并备份。保存时需要输入系统管理员密码。'
  $('#dirPath').value = ''
  $('#dirPreview').innerHTML = '<small>输入路径后显示它所在的数据集。</small>'
  $('#dirSave').disabled = true
  $('#dirDlg').showModal()
  setTimeout(() => $('#dirPath').focus(), 30)
}
async function previewDir() {
  const p = $('#dirPath').value.trim(), box = $('#dirPreview')
  $('#dirSave').disabled = !p.startsWith('/')
  if (!p) { box.innerHTML = '<small>输入路径后显示它所在的数据集。</small>'; return }
  const seq = ++checkSeq
  let r
  try { r = await api('/api/config/check-dir', { path: p }) } catch (e) { r = { ok: false, error: e.message } }
  if (seq !== checkSeq) return
  $('#dirSave').disabled = !r.ok
  if (!r.ok) { box.innerHTML = `<div class="alert-box">${icon('alert')}<div class="grow">${esc(r.error)}</div></div>`; return }
  box.innerHTML = `<dl class="kv"><dt>数据集</dt><dd class="mono">${esc(r.dataset)}</dd><dt>挂载点</dt><dd class="mono">${esc(r.mountpoint)}</dd></dl>
    <div class="safe">${icon('info')}<div>${r.already_covered_by.length ? `这个目录与 <b>${esc(r.already_covered_by.join('、'))}</b> 同在 ${esc(r.dataset)}，现在已经随数据集一起被快照。添加后会单独列出。` : `添加后，${esc(r.dataset)} 整个数据集都会被快照，浏览时会多出 ${esc(r.mountpoint)} 这个位置。`}</div></div>`
}
async function saveDir() {
  const p = $('#dirPath').value.trim()
  if (!p.startsWith('/') || $('#dirSave').disabled) return
  $('#dirDlg').close()
  await adminDo('add-dir', [p], `添加备份目录 ${p}`)
}
function confirmBox(title, html, okText) {
  $('#cTitle').textContent = title; $('#cBody').innerHTML = html
  $('#cOk').innerHTML = `${icon('lock')}${esc(okText)}`
  hydrate($('#cBody'))
  $('#confirmDlg').showModal()
  return new Promise((resolve) => { DLG.resolve = resolve })
}
function confirmDone(ok) { $('#confirmDlg').close(); const r = DLG.resolve; DLG.resolve = null; if (r) r(ok) }
async function removeLocalDir(path) {
  const d = ST.dirs.find((x) => x.path === path); if (!d) return
  const spans = PLANS.slice(0, 4).map((p) => `${p.label}约 ${KEEP_SPAN[p.key](ST.config.keep[p.key])}`).join('、')
  const html = `<div class="safe">${icon('history')}<div><b>已有快照不会被删除。</b>它们按保留数量自然过期（${esc(spans)}），过期前仍可找回。</div></div>
    ${d.peers.length
      ? `<div class="alert-box warnish">${icon('info')}<div class="grow">${esc(path)} 与 ${esc(d.peers.join('、'))} 同在 ${esc(d.dataset)}。只是从列表中移除，该数据集仍在备份，${esc(path)} 仍会随它一起被快照。</div></div>`
      : d.dataset ? `<p>以后不再为 <span class="mono">${esc(d.dataset)}</span> 新拍快照。${esc(d.mountpoint)} 会移到文件区的「已停止」位置，快照过期前仍可浏览和找回。</p>` : ''}`
  if (await confirmBox(`停止备份 ${path}？`, html, '停止备份')) await adminDo('remove-dir', [path], `移除备份目录 ${path}`)
}
async function removeVaultDir(path) {
  const html = `<p>以后 PVE 不再拉取 <span class="mono">${esc(path)}</span>。</p>
    <div class="safe">${icon('shield')}<div>保险库里已有的历史按保留规则过期，不会因为这次修改被立即删除。${esc(floorText(vaultLayer()?.report))}</div></div>`
  if (await confirmBox(`保险库不再拉取 ${path}？`, html, '不再拉取')) await adminDo('vault-remove-dir', [path], `保险库移除目录 ${path}`)
}
const VAULT_NUM_LABEL = { every_minutes: '频率', keep_all_days: '全部保留天数', keep_daily_days: '每天一份保留天数' }
async function saveNum(key) {
  const input = $(`#dirsBody input[data-num="${key}"]`); if (!input) return
  const [scope, name] = key.split(':'), n = Number(input.value)
  const range = scope === 'keep' ? ST.limits.keep : ST.limits.vault[name]
  if (!Number.isInteger(n) || n < range.min || n > range.max) { toast(`请输入 ${range.min}–${range.max} 之间的整数`); input.focus(); return }
  if (scope === 'keep') await adminDo('set-keep', [name, n], `${planOf(name).label}快照保留 ${n} 个`)
  else await adminDo('vault-set', [name, n], `保险库${VAULT_NUM_LABEL[name] || name}改为 ${n}`)
}

/* ======================= 加入保险库 / 排除设置（选定模板 A：对话框） =======================
 * 能否加入、包含关系、目录树里每个子目录会不会被备份、大小，都由 zfs-autosnap-admin 按真实 rsync 规则给出；
 * 这里只负责勾选：勾选子目录 sub 写成相对该保险库目录、锚定到根的规则 /sub/。 */
const V = { step: 'closed' }
let vSeq = 0
const SRC_TEXT = { ext: '来自桌面图标', ctx: '来自文件管理器右键', drop: '来自拖入，已识别路径', pick: '来自拖入，已确认位置', manual: '手动输入' }
const ADD_ERRORS = { not_dir: '只能加入文件夹，收到的不是文件夹', bad_path: '路径里有无法处理的字符', missing: '没有收到文件夹路径' }
// 排除规则写成 /完整相对路径/。路径里任何一级（包括上级目录和定位到的子目录本身）含通配符、反斜杠、控制字符、
// 首尾空白或 . / ..，rsync 都会按模式解释，可能连带排除同级的同名目录，所以这类路径不提供单独勾选。
const SEG_UNSAFE = /[*?[\]\\\x00-\x1f\x7f]|^\s|\s$|^\.{1,2}$/
const joinRel = (a, b) => (a && b ? `${a}/${b}` : a || b)
const UNSAFE_TIP = '路径里有通配符或特殊字符（例如 * ? [ ] \\），写成排除规则会连带排除其他同名目录，不能单独排除'
function relUnsafe(rel) {
  const full = joinRel(V.base, rel)
  const lim = ST?.limits?.vault_max_pattern_len || 200
  return !full || full.split('/').some((x) => !x || SEG_UNSAFE.test(x)) || full.length + 2 > lim
}
const patOf = (rel) => (rel || V.base ? `/${joinRel(V.base, rel)}/` : null)
function vReset(patch) {
  vSeq++
  Object.assign(V, { step: 'loading', mode: 'add', path: '', dir: '', base: '', src: '', name: '', cands: null, findErr: null, err: null, overlaps: [],
    previewFailed: false, tree: null, complete: null, incomplete: null, pats: new Set(), orig: [], open: new Set(), saveErr: null, loadingText: '' }, patch)
  return vSeq
}
function vShow(focusSel) { renderVaultDlg(focusSel); if (!$('#vaultDlg').open) $('#vaultDlg').showModal() }
async function vaultOpenPath(path, src) {
  const p = String(path || '').trim().replace(/(.)\/+$/, '$1')
  const seq = vReset({ path: p, src, loadingText: '正在检查这个目录…' }); vShow()
  let r
  try { r = await api(`/api/vault/check?${qs({ path: p })}`) } catch (e) { r = { ok: false, error: e.message, overlaps: [] } }
  if (seq !== vSeq) return
  if (r.ok) return vaultLoadTree(seq, { mode: 'add', dir: p })
  if (r.same) return vaultLoadTree(seq, { mode: 'exclude', dir: p })
  if (r.contained_in) return vaultLoadTree(seq, { mode: 'exclude', dir: r.contained_in, base: p.slice(r.contained_in.length + 1) })
  Object.assign(V, { step: 'error', err: r.error, overlaps: r.overlaps || [] }); renderVaultDlg()
}
function vaultOpenExclude(dir) { const seq = vReset({ path: dir }); vShow(); vaultLoadTree(seq, { mode: 'exclude', dir }) }
async function vaultLoadTree(seq, patch) {
  const orig = patch.mode === 'exclude' ? [...(ST?.config?.vault?.dir_excludes?.[patch.dir] || [])] : []
  Object.assign(V, { base: '' }, patch, { step: 'loading', orig, pats: new Set(orig), previewFailed: false, loadingText: '正在按备份规则预演会备份哪些内容，最多约 10 秒…' }); renderVaultDlg()
  let r
  try { r = await api(`/api/vault/preview?${qs({ path: V.path, depth: 2 })}`) } catch (e) { r = { ok: false, error: e.message } }
  if (seq !== vSeq) return
  if (!r.ok) { Object.assign(V, { step: 'error', err: r.error, previewFailed: true }); renderVaultDlg('[data-vact=retry]'); return }
  Object.assign(V, { tree: r.tree, complete: r.complete, incomplete: r.incomplete_reason, step: 'main' })
  if (V.base) V.open.add('')
  renderVaultDlg(V.base ? '[data-vex=""]' : null)
  if (V.base) $('#vTree .vt-row')?.scrollIntoView({ block: 'nearest' })
}
async function vaultOpenName(name, children) {
  const seq = vReset({ name, loadingText: `正在 ${vaultRoot()} 下查找「${name}」…` }); vShow()
  let r
  try { r = await api('/api/vault/candidates', { name, children }) } catch (e) { r = { ok: false, error: e.message } }
  if (seq !== vSeq) return
  V.cands = r.ok ? r.candidates : []
  V.findErr = r.ok ? null : r.error
  V.step = V.cands.length ? 'pick' : 'none'
  renderVaultDlg(V.step === 'pick' ? 'input[name=vcand]' : '#vManual')
}
function vaultOpenManual(step = 'manual', name = '') { vReset({ step, name }); vShow('#vManual') }

/* ---------- 勾选树 ---------- */
function vEff(n, rel, off) { // [会备份的字节数, 是否为估算]
  if (off) return [0, false]
  const pat = patOf(rel), was = !!n.excluded_by && V.orig.includes(pat)
  if ((n.excluded_by && !was) || V.pats.has(pat)) return [0, false]
  if (was) return [n.total_bytes ?? 0, true] // 取消了已保存的排除：预演时它整体被排除，里面还会命中哪些规则要下次预演才知道
  let b = n.included_bytes, ap = false
  for (const c of n.children) { const [cb, ca] = vEff(c, joinRel(rel, c.name), false); b += cb - c.included_bytes; ap = ap || ca }
  return [b, ap]
}
function vWalk(fn) {
  const go = (n, rel, off) => { const pat = patOf(rel), mine = pat && V.pats.has(pat); fn(n, rel, off, pat, mine); n.children.forEach((c) => go(c, joinRel(rel, c.name), off || mine || (!!n.excluded_by && !V.orig.includes(pat)))) }
  if (V.base) go(V.tree, '', false); else V.tree.children.forEach((c) => go(c, c.name, false))
}
function vRow(n, rel, depth, parentOff, idx) {
  const pat = patOf(rel), was = !!n.excluded_by && V.orig.includes(pat)
  const locked = !!n.excluded_by && !was, mine = V.pats.has(pat)
  const off = parentOff || locked || mine
  const kids = n.children.length, open = V.open.has(rel), id = `vx-${idx}`
  const unsafe = !mine && !off && relUnsafe(rel)
  const rule = n.excluded_by || ''
  const tag = locked ? `<span class="vt-rule" title="已按规则自动排除：${esc(rule)}"><span class="full">${esc(rule)}</span><span class="short">${esc(rule.split(' ')[0])}</span></span>` : parentOff ? '<span class="vt-rule soft">随上级排除</span>' : ''
  const tot = n.total_bytes
  let size
  if (off) size = `<span class="vt-sz">${tot == null ? '—' : fmtSize(tot)}</span>`
  else {
    const [e, ap] = vEff(n, rel, false), a = ap ? '约 ' : ''
    size = tot != null && e < tot
      ? `<span class="vt-sz part ${e >= GB ? 'big' : ''}" title="会备份 ${a}${fmtSize(e)}，共 ${fmtSize(tot)}">${a}${fmtSize(e)}<small>/ ${fmtSize(tot)}</small></span>`
      : `<span class="vt-sz ${e >= GB ? 'big' : ''}">${a}${fmtSize(tot ?? e)}</span>`
  }
  const head = `<div class="vt-row ${off ? 'off' : ''} d${depth}" role="treeitem" aria-level="${depth + 1}" ${kids ? `aria-expanded="${open}"` : ''}>
      ${kids ? `<button class="icon vt-tw" data-vtw="${esc(rel)}" data-icon="${open ? 'chevronDown' : 'chevronRight'}" aria-label="${open ? '收起' : '展开'} ${esc(n.name)}" title="${open ? '收起' : '展开'}"></button>` : '<span class="vt-tw"></span>'}
      <input type="checkbox" id="${id}" data-vex="${esc(rel)}" ${off ? 'checked' : ''} ${locked || parentOff || unsafe ? 'disabled' : ''} aria-label="不备份 ${esc(joinRel(V.base, rel) || n.name)}" ${unsafe ? `title="${esc(UNSAFE_TIP)}"` : ''} />
      <label for="${id}" class="vt-nm">${icon('folder')}<span class="mono" title="${esc(n.name)}">${esc(n.name)}</span>${tag}</label>
      ${size}
    </div>`
  return head + (kids && open ? n.children.map((c, i) => vRow(c, joinRel(rel, c.name), depth + 1, off, `${idx}-${i}`)).join('') : '')
}
function vTreeHtml() {
  const t = V.tree
  const rows = V.base ? vRow(t, '', 0, false, '0') : t.children.map((c, i) => vRow(c, c.name, 0, false, String(i))).join('')
  return `<div class="vt-tree" role="tree" aria-label="${esc(V.path)} 的子目录">
    <div class="vt-head"><span></span><span>排除</span><span>子目录</span><span class="vt-sz-h">大小</span></div>
    ${rows || '<div class="vt-row files"><span class="vt-tw"></span><span></span><span class="vt-nm">没有子目录</span><span></span></div>'}
  </div>`
}
function vOthers() { // 树里显示不到的已有规则：保存时原样保留，也可以在这里删掉
  const shown = new Set(); vWalk((n, rel, off, pat) => pat && shown.add(pat))
  return [...V.pats].filter((p) => !shown.has(p))
}
function vEstimate() {
  const t = V.tree, [keep] = vEff(t, '', false), tot = t.total_bytes
  let mine = 0
  vWalk((n, rel, off, pat, isMine) => { if (isMine && !off) mine += n.excluded_by && V.orig.includes(pat) ? n.total_bytes ?? 0 : n.included_bytes })
  const rules = tot != null ? Math.max(0, tot - keep - mine) : null
  return `<div class="vt-est" aria-live="polite"><span>${V.base ? '这个子目录' : ''}预计备份 <b>约 ${fmtSize(keep)}</b></span><small>${tot != null ? `共 ${fmtSize(tot)} · 按规则自动排除 ${fmtSize(rules)} · ` : ''}你选择排除 ${fmtSize(mine)}</small></div>`
}
const vChanged = () => V.mode === 'add' || V.pats.size !== V.orig.length || V.orig.some((p) => !V.pats.has(p))

/* ---------- 对话框内容 ---------- */
function vHead() {
  return `<div class="vt-path">${icon('folder')}<span class="mono">${esc(V.path)}</span></div>${V.src && SRC_TEXT[V.src] ? `<small class="vt-src">${esc(SRC_TEXT[V.src])}</small>` : ''}`
}
const manualInput = (label) => `<label class="lbl" for="vManual">${label}</label><input class="field mono" id="vManual" placeholder="${esc(vaultRoot())}/…" autocomplete="off" spellcheck="false" />`
function vBody() {
  if (V.step === 'loading') return `${V.path ? vHead() : ''}<div class="waitbox"><span class="spin"></span><p>${esc(V.loadingText)}</p></div>`
  if (V.step === 'pick') {
    const why = (c) => (c.exact ? `名称和第一层 ${c.total} 项完全一致` : c.total ? `名称相同，第一层 ${c.matched}/${c.total} 项一致` : '名称相同')
    return `<p>拖进来的是文件夹 <b class="mono">${esc(V.name)}</b>。浏览器不提供它的完整路径，按名称和第一层内容在 ${esc(vaultRoot())} 下找到：</p>
      <div class="vt-cands" role="radiogroup" aria-label="候选位置">${V.cands.map((c, i) => `<label class="vt-cand"><input type="radio" name="vcand" value="${esc(c.path)}" ${i === 0 ? 'checked' : ''} /><span class="mono">${esc(c.path)}</span><small>${esc(why(c))}</small></label>`).join('')}</div>
      <button class="text" data-vact="notThese" style="justify-self:start">都不是</button>`
  }
  if (V.step === 'none') {
    return `<div class="alert-box warnish">${icon('alert')}<div class="grow">${V.name ? `没能确定 <b class="mono">${esc(V.name)}</b> 在哪里。` : '没能确定拖入的是哪个文件夹。'}浏览器出于安全限制不提供拖入文件夹的完整路径。${V.findErr ? `<small>${esc(V.findErr)}</small>` : ''}</div></div>
      <ol class="vt-ways"><li>把文件夹拖到桌面上的「备份与找回」图标上</li><li>在文件管理器里右键文件夹 → 脚本 → 加入备份</li><li><span class="grow">或者直接输入完整路径</span></li></ol>
      ${manualInput('文件夹完整路径')}`
  }
  if (V.step === 'manual') return `${manualInput('要加入的文件夹（完整路径）')}<small>${esc(vaultDirRule())}下一步会列出它的子目录，可以勾掉不需要备份的部分。</small>`
  if (V.step === 'error') {
    const kids = V.overlaps.filter((o) => o.startsWith(`${V.path}/`))
    return `${V.path ? vHead() : ''}<div class="alert-box">${icon('alert')}<div class="grow">${V.previewFailed ? '没能列出会备份的内容' : '不能加入保险库'}<small class="mono">${esc(V.err)}</small></div></div>
      ${kids.length ? `<div class="safe">${icon('info')}<div class="grow">它包含已在保险库里的 <b class="mono">${esc(kids.join('、'))}</b>，不能再整体加入。可以把列表里的目录改成它，或只加入其他子目录。</div></div>` : ''}`
  }
  const nDirs = ST?.config?.vault?.dirs?.length ?? 0
  const lead = V.mode === 'add'
    ? `<div class="vt-ok">${icon('checkCircle')}可以加入：在 ${esc(vaultRoot())} 下，与已有的 ${nDirs} 个目录不重叠</div>`
    : V.base
      ? `<div class="safe">${icon('info')}<div class="grow">它已经包含在 <b class="mono">${esc(V.dir)}</b> 里，会一起备份，不用再加入。只想少备份一些内容，在下面勾选不需要的部分，保存到 ${esc(V.dir)} 的排除设置。</div></div>`
      : `<small>这里勾选的只对 ${esc(V.dir)} 生效；全局规则对所有目录生效。</small>`
  const others = vOthers()
  const partial = V.complete === false
    ? `<div class="alert-box warnish vt-incomplete" role="status">${icon('alert')}<div class="grow"><b>预计不完整</b><small>${esc(V.incomplete || '预演时有内容没能读取，原因未知')}</small><small>仍可保存。实际备份时如果这些内容同样读不到，那一轮会标为「部分」。</small></div></div>` : ''
  return `${vHead()}${lead}${partial}
    <h4>勾选不需要备份的子目录</h4>
    <small>带「全局」「.gitignore」等标记的已按规则自动排除，不用再勾。</small>
    <div id="vTree">${vTreeHtml()}</div>
    ${others.length ? `<div><small>${esc(V.dir)} 的其他单独排除规则（保存时保留）</small><div class="excl">${others.map((p) => `<span class="chip">${esc(p)}<button data-vunpat="${esc(p)}" data-icon="close" aria-label="删除排除规则 ${esc(p)}" title="删除这条规则"></button></span>`).join('')}</div></div>` : ''}
    ${V.saveErr ? `<div class="alert-box" role="alert">${icon('alert')}<div class="grow">未保存<small class="mono">${esc(V.saveErr)}</small></div></div>` : ''}`
}
function vFoot() {
  const cancel = '<button class="line" data-vact="close">取消</button>'
  if (V.step === 'loading') return cancel
  if (V.step === 'pick') return `${cancel}<button class="primary" data-vact="usePick">用这个目录</button>`
  if (V.step === 'none' || V.step === 'manual') return `${cancel}<button class="primary" data-vact="useManual" id="vManualGo" disabled>继续</button>`
  if (V.step === 'error') return `${V.previewFailed ? '<button class="line" data-vact="retry" data-icon="refresh">重试</button>' : ''}<button class="primary" data-vact="close">关闭</button>`
  const label = V.mode === 'add' ? '加入保险库' : '保存排除设置'
  return `${vEstimate()}${cancel}<button class="primary" data-vact="save" data-icon="lock" ${vChanged() ? '' : 'disabled title="没有改动"'}>${label}</button>`
}
function renderVaultDlg(focusSel) {
  $('#vTitle').textContent = V.step === 'pick' ? '确认是哪个文件夹' : V.mode === 'exclude' && V.step !== 'error' ? '排除设置' : '加入保险库备份'
  $('#vBody').innerHTML = vBody(); $('#vFoot').innerHTML = vFoot()
  hydrate($('#vaultDlg'))
  if (focusSel) setTimeout(() => $(focusSel, $('#vaultDlg'))?.focus(), 0)
}
function vRefreshTree(focusSel) {
  const box = $('#vTree'); if (!box) return
  box.innerHTML = vTreeHtml(); $('#vFoot').innerHTML = vFoot()
  hydrate($('#vaultDlg'))
  $(focusSel, $('#vaultDlg'))?.focus()
}
async function vaultSave() {
  const pats = [...V.pats], n = pats.length
  const label = V.mode === 'add' ? `保险库加入 ${V.dir}${n ? `，单独排除 ${n} 项` : ''}` : `${V.dir} 的排除设置（单独排除 ${n} 项）`
  V.saveErr = null
  const r = await adminDo(V.mode === 'add' ? 'vault-add-dir' : 'vault-set-dir-excludes', [V.dir, ...pats], label)
  if (r.ok) {
    $('#vaultDlg').close()
    D.flash.now = true; D.edit = null
    if ($('#dirs').hidden) openDrawer('dirs')
    renderDirs()
  } else if (!r.canceled && !r.busy) { V.saveErr = r.error; renderVaultDlg() }
}
function vAction(a) {
  if (a === 'close') $('#vaultDlg').close()
  else if (a === 'notThese') { V.step = 'none'; renderVaultDlg('#vManual') }
  else if (a === 'usePick') { const c = $('input[name=vcand]:checked', $('#vaultDlg')); if (c) vaultOpenPath(c.value, 'pick') }
  else if (a === 'useManual') { const v = $('#vManual').value.trim(); if (v.startsWith('/')) vaultOpenPath(v, 'manual') }
  else if (a === 'retry') { const seq = ++vSeq; vaultLoadTree(seq, { mode: V.mode, dir: V.dir, base: V.base }) }
  else if (a === 'save') vaultSave()
}

/* ---------- 拖入：整页都接收（实测：Chrome 只给名称和第一层子项；Firefox 拖 /data 下的文件夹给 file:// 路径） ---------- */
function readDrop(dt) {
  for (const t of ['text/uri-list', 'text/x-moz-url']) {
    const line = (dt.getData(t) || '').split(/\r?\n/).find((l) => l && !l.startsWith('#'))
    if (line?.startsWith('file:///')) {
      try { return Promise.resolve({ kind: 'path', path: decodeURIComponent(new URL(line).pathname).replace(/(.)\/+$/, '$1') }) } catch { /* 不是合法的 file URL，按名称处理 */ }
    }
  }
  const item = [...(dt.items || [])].find((i) => i.kind === 'file')
  const en = item?.webkitGetAsEntry?.()
  if (!en) return Promise.resolve({ kind: 'none' })
  if (!en.isDirectory) return Promise.resolve({ kind: 'file', name: en.name })
  return new Promise((res) => {
    const names = [], reader = en.createReader()
    const more = () => reader.readEntries((list) => {
      list.forEach((c) => names.push(c.name))
      if (list.length && names.length < 500) more(); else res({ kind: 'name', name: en.name, children: names })
    }, () => res({ kind: 'name', name: en.name, children: names }))
    more()
  })
}
const DROP_TYPES = ['Files', 'text/uri-list', 'text/x-moz-url']
const dropOk = (e) => [...(e.dataTransfer?.types || [])].some((t) => DROP_TYPES.includes(t)) && !document.querySelector('dialog[open]:not(#vaultDlg)') && !!ST
let dragDepth = 0
function dropMask(on) { $('#dropmask').hidden = !on; $('#dropZone')?.classList.toggle('over', on) }
document.addEventListener('dragenter', (e) => { if (!dropOk(e)) return; e.preventDefault(); dragDepth++; dropMask(true) })
document.addEventListener('dragover', (e) => { if (!dropOk(e)) return; e.preventDefault(); e.dataTransfer.dropEffect = 'copy' })
document.addEventListener('dragleave', (e) => { if (!dropOk(e)) return; if (--dragDepth <= 0) { dragDepth = 0; dropMask(false) } })
document.addEventListener('drop', async (e) => {
  if (!dropOk(e)) return
  e.preventDefault(); dragDepth = 0; dropMask(false)
  if (managedStop()) return
  const r = await readDrop(e.dataTransfer)
  if (r.kind === 'path') vaultOpenPath(r.path, 'drop')
  else if (r.kind === 'name') vaultOpenName(r.name, r.children)
  else if (r.kind === 'file') toast(`只能加入文件夹，「${r.name}」是文件`)
  else vaultOpenManual('none')
})
/* 桌面图标、右键菜单：启动脚本以 ?add=<路径>&src=ext|ctx 打开页面；读取后从地址栏去掉，刷新不会重复打开 */
function takeAddParams() {
  const q = new URLSearchParams(location.search)
  if (!q.has('add') && !q.has('add_error')) return null
  history.replaceState(null, '', location.pathname)
  return { path: q.get('add') || '', src: ['ext', 'ctx'].includes(q.get('src')) ? q.get('src') : 'ext', error: q.get('add_error') }
}
function openFromParams(p) {
  if (!p || managedStop()) return
  if (p.error || !p.path) { vReset({ step: 'error', path: p.path, src: p.src, err: ADD_ERRORS[p.error] || ADD_ERRORS.missing }); vShow('[data-vact=close]') }
  else vaultOpenPath(p.path, p.src)
}

/* ======================= 保险库快照（抽屉） ======================= */
// 命令固定不变，不拼接报告或目录里的任何值；尖括号是占位符，由用户替换。落点必须是新建的空目录，
// rsync 加 --ignore-existing，不覆盖任何已有文件，也不加 --delete。
const VAULT_STEPS = `# 第 1 步（在 PVE 上）：列出这台电脑在保险库里的快照
zfs list -t snapshot -o name,creation -s creation vault/sources/<电脑名>

# 第 2 步（在 PVE 上）：查看某个快照里的目录，目录按原路径存放
ls -la /vault/sources/<电脑名>/.zfs/snapshot/<快照名>/<原路径>/

# 第 3 步（在本机）：新建一个全新的空目录作为落点。提示已存在时换一个名字，不要复用已有目录
mkdir -p /data/restore
mkdir /data/restore/vault-<快照名>

# 第 4 步（在本机）：从 PVE 复制到这个新目录。--ignore-existing 保证不覆盖任何已有文件，不要加 --delete
rsync -rlptD --ignore-existing root@<PVE 地址>:/vault/sources/<电脑名>/.zfs/snapshot/<快照名>/<原路径>/ /data/restore/vault-<快照名>/`
function vaultStepsBox(rep) {
  // 示例取最新的完整快照；没有完整快照时不给示例
  const snap = rep?.snapshots?.find((x) => x.complete === true)?.name, dir = ST.config?.vault?.dirs?.[0]
  const eg = (v) => (v ? `，例如 <span class="mono">${esc(v)}</span>` : '')
  return `<h4 style="margin:14px 0 6px">从保险库找回</h4>
    <p class="dnote" style="padding-top:0">需要在 PVE 和本机上手动操作，这一版不做远程找回。命令是固定的，把尖括号里的占位符换成实际值再执行：</p>
    <div class="stepsbox"><pre class="steps">${esc(VAULT_STEPS)}</pre><button class="icon" data-action="copy" data-what="步骤" data-text="${esc(VAULT_STEPS)}" data-icon="copy" aria-label="复制步骤" title="复制步骤"></button></div>
    <dl class="kv ph">
      <dt class="mono">&lt;电脑名&gt;</dt><dd>这台电脑在保险库里的名字${eg(rep?.source)}</dd>
      <dt class="mono">&lt;快照名&gt;</dt><dd>第 1 步列出的快照名，优先选完整的快照：下方快照列表里标「部分」的有目录没同步成功，内容可能不全${eg(snap)}</dd>
      <dt class="mono">&lt;原路径&gt;</dt><dd>要找回的目录，去掉开头的 /${eg(dir ? dir.replace(/^\/+|\/+$/g, '') : '')}。含空格时把整段路径放进引号</dd>
      <dt class="mono">&lt;PVE 地址&gt;</dt><dd>PVE 主机的地址</dd>
    </dl>
    <small>落点必须是第 3 步新建的空目录；复制完核对内容，再手动挪回需要的位置。</small>`
}
const TRUNC_TEXT = { snapshots: '快照列表', anomalies: '异常', errors: '错误', payload: '报告内容' }
const SNAP_TAG = { false: ['部分', 'part', '拍这个快照时有目录没有同步成功，内容可能不全'] } // complete 一定是布尔值：无效条目后端已丢弃
function renderVault() {
  const p = vaultLayer(), rep = p?.report
  const stepsBox = vaultStepsBox(rep)
  if (!rep) {
    const head = p?.verdict === 'empty' ? '保险库为空' : p?.state === 'error' ? '保险库报告异常' : '保险库还没有运行'
    $('#vaultBody').innerHTML = `${managedNote()}<div class="center"><div class="box ${p?.state === 'error' ? 'err' : ''}">${icon(p?.state === 'error' ? 'alertTriangle' : p?.verdict === 'empty' ? 'inbox' : 'hardDrive')}<h3>${head}</h3><p>${esc(p?.reason || '')}</p></div></div>${stepsBox}`
    hydrate($('#vaultBody')); return
  }
  const tone = { ok: 'ok', partial: 'part', empty: 'part', waiting: 'part' }[p.verdict] || 'bad'
  const t = (x) => (x ? when(sec(x)) : '无')
  const u = rep.unreachable_since_last_report
  const eff = effectiveLine(rep)
  const errs = p.reason && rep.errors[0] && p.reason.includes(rep.errors[0]) ? rep.errors.slice(1) : rep.errors // 第一条已在结论里
  $('#vaultBody').innerHTML = `${managedNote()}
    <div class="vsum">
      <div>状态<b class="ptone-${tone}">${p.verdict === 'ok' ? '正常' : V_VERDICT[p.verdict]}</b></div>
      <div>上次成功<b>${t(rep.last_success)}</b></div>
      <div>最新快照<b>${t(rep.last_snapshot)}</b></div>
      <div>最近报告<b>${t(rep.host_time)}</b></div>
      <div>快照<b>${rep.snapshot_count} 个（完整 ${rep.complete_count}）</b></div>
    </div>
    ${p.verdict !== 'ok' && p.reason ? `<div class="alert-box ${['partial', 'empty', 'waiting'].includes(p.verdict) ? 'warnish' : ''}">${icon('alert')}<div class="grow">${esc(p.reason)}</div></div>` : ''}
    ${rep.anomalies.map((a) => `<div class="alert-box warnish">${icon('alertTriangle')}<div class="grow"><b>${esc(anomalyOne(a))}</b>${a.dir || a.reason ? `<small>${esc([a.dir, a.reason].filter(Boolean).join('：'))}</small>` : ''}</div></div>`).join('')}
    ${u.count ? `<div class="safe offline">${icon('wifiOff')}<div class="grow">${esc(offlineText(rep))}<small>${esc(offlineTip(rep))}</small></div></div>` : ''}
    <div class="warnlist">${errs.map((w) => `<div class="alert-box">${icon('alert')}<div class="grow">${esc(w)}</div></div>`).join('')}
      ${rep.truncated ? `<div class="alert-box warnish">${icon('alert')}<div class="grow">报告内容过多，已截断${rep.truncated_fields.length ? `：${esc(rep.truncated_fields.map((f) => TRUNC_TEXT[f] || f).join('、'))}` : ''}。下面只显示收到的部分。</div></div>` : ''}</div>
    ${eff ? `<small>${esc(eff)}</small>` : ''}
    ${stepsBox}
    <h4 class="vsnap-h" style="margin:14px 0 4px">快照列表 <small>${rep.snapshot_count} 个，完整 ${rep.complete_count} 个，PVE 时间</small></h4>
    <div>${rep.snapshots.map((s) => {
      const [tag, cls, tip] = SNAP_TAG[s.complete] || ['', '', '']
      return `<div class="vsnap"><span class="t">${s.time ? mdhmY(sec(s.time)) : '—'}</span><span class="nm"><span class="ellipsis" title="${esc(s.name)}">${esc(s.name)}</span></span><span class="r ${cls}" ${tip ? `title="${esc(tip)}"` : ''}>${tag}</span></div>`
    }).join('') || '<small>报告里没有快照列表。</small>'}</div>`
  hydrate($('#vaultBody'))
}

/* ======================= 抽屉与整体渲染 ======================= */
let lastFocus = null
function openDrawer(id) {
  lastFocus = document.activeElement
  $$('.drawer').forEach((d) => (d.hidden = d.id !== id))
  $('#shade').hidden = false
  setTimeout(() => $(`#${id} .d-head button`).focus(), 20)
}
function closeDrawer() { $('#shade').hidden = true; $$('.drawer').forEach((d) => (d.hidden = true)); lastFocus?.focus?.() }
const FOCUSABLE = 'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])'
function trapDrawerTab(e) { // 抽屉是模态的：Tab / Shift+Tab 在抽屉内循环
  if (e.key !== 'Tab' || $('#shade').hidden || document.querySelector('dialog[open]')) return
  const d = $$('.drawer').find((x) => !x.hidden); if (!d) return
  const list = $$(FOCUSABLE, d).filter((el) => !el.disabled && el.offsetParent !== null)
  if (!list.length) return
  const first = list[0], last = list[list.length - 1], cur = document.activeElement
  if (!d.contains(cur)) { e.preventDefault(); (e.shiftKey ? last : first).focus() }
  else if (e.shiftKey && cur === first) { e.preventDefault(); last.focus() }
  else if (!e.shiftKey && cur === last) { e.preventDefault(); first.focus() }
}
function renderAll(reloadFiles = true) {
  renderOverview()
  const root = curRoot()
  if (!root) { S.root = roots()[0]?.dataset || null; if (S.root) { S.rel = curRoot().start_rel || ''; S.snap = null } }
  if (S.snap) {
    const same = snapsOf(curRoot()).find((s) => s.name === S.snap.name)
    if (same) S.snap = same
    else if (!reloadFiles) { renderTypes(); renderStrip(); renderBar(); return } // 当前快照已被清理：保留界面，下次加载时提示
  }
  if (!S.snap && curRoot()) { const s = pickInitial(); if (s) { selectSnap(s); return } }
  renderTypes(); renderStrip()
  if (reloadFiles) load(); else renderBar()
}

/* ======================= 事件 ======================= */
document.addEventListener('click', (e) => {
  const el = e.target.closest('[data-action]'); if (!el || el.disabled) return
  const a = el.dataset.action, row = el.closest('[data-rel]')
  const item = row && S.list?.items.find((i) => i.rel === row.dataset.rel)
  switch (a) {
    case 'type': {
      S.type = el.dataset.type
      const s = latestOf(curRoot(), S.type)
      if (s) selectSnap(s)
      else { S.snap = null; S.list = null; S.error = null; S.sel.clear(); S.seq++; renderTypes(); renderStrip(); renderFiles() } // 没有这一类快照：清掉旧快照的结果和选择
      break
    }
    case 'pick': selectSnap(snapsOf(curRoot()).find((s) => s.name === el.dataset.name), true); break
    case 'step': {
      const l = typeList(curRoot(), S.type), i = l.findIndex((s) => s.name === S.snap?.name), n = l[i + Number(el.dataset.dir)]
      if (i >= 0 && n) selectSnap(n, true); else toast(Number(el.dataset.dir) < 0 ? '已经是最早的快照' : '已经是最新的快照'); break
    }
    case 'jump': {
      if (!$('#jDate').value || !$('#jTime').value) { toast('请选择日期和时间'); break }
      const t = new Date(`${$('#jDate').value}T${$('#jTime').value}`).getTime(), s = resolveTime(curRoot(), t, null, S.type)
      if (!s) { const o = snapsOf(curRoot())[0]; toast(o ? `最早的快照是 ${mdhm(o.t)}` : '这里还没有快照'); break }
      selectSnap(s); if (Math.abs(s.t - t) >= 60e3) toast(`已跳到不晚于该时间的最近快照：${when(s.t)}`); break
    }
    case 'root': switchRoot(el.dataset.ds); break
    case 'cd': cd(el.dataset.rel); break
    case 'up': cd(parentRel(S.rel)); break
    case 'open': cd(item.rel); break
    case 'filter': S.filter = el.dataset.f; renderFiles(); break
    case 'check': {
      if (!item) break
      if (e.target.tagName !== 'INPUT') e.preventDefault()
      if (S.sel.has(item.rel)) S.sel.delete(item.rel)
      else if (S.sel.size >= maxItems()) toast(`一次最多找回 ${maxItems()} 项，请先找回已选的，再分批选择`)
      else S.sel.set(item.rel, item)
      renderTable(); renderSel(); break
    }
    case 'more': S.limit += PAGE; renderTable(); break
    case 'clearSel': S.sel.clear(); renderTable(); renderSel(); break
    case 'restoreOne': openRestore(S.snap, curRoot(), [item]); break
    case 'restoreSel': openRestore(S.snap, curRoot(), [...S.sel.values()]); break
    case 'doRestore': doRestore(); break
    case 'closeRestore': if (R.phase !== 'running') $('#restoreDlg').close(); break
    case 'copy': copyText(el.dataset.text, el.dataset.what || '路径'); break
    case 'openFolder': openFolder(); break
    case 'pickLatest': { const s = pickInitial(); if (s) selectSnap(s); break }
    case 'reload': load(); break
    case 'refresh': refresh(true); break
    case 'openGuide': openGuide(); break
    case 'openDirs': D.flash = null; D.edit = null; renderDirs(); openDrawer('dirs'); break
    case 'openVault': renderVault(); openDrawer('vault'); break
    case 'closeDrawer': closeDrawer(); break
    case 'addDir': openDirDlg(); break
    case 'vaultExclude': vaultOpenExclude(el.dataset.path); break
    case 'vaultManual': vaultOpenManual(); break
    case 'vaultNow': vaultNow(!!el.closest('#dirs')); break
    case 'closeDirDlg': $('#dirDlg').close(); break
    case 'rmDir': removeLocalDir(el.dataset.path); break
    case 'rmVaultDir': removeVaultDir(el.dataset.path); break
    case 'editDir': startEdit(el.dataset.scope, el.dataset.path); break
    case 'cancelEdit': cancelEdit(); break
    case 'rmExclude': adminDo('vault-remove-exclude', [el.dataset.pattern], `删除排除规则 ${el.dataset.pattern}`); break
    case 'saveNum': saveNum(el.dataset.num); break
    case 'confirmYes': confirmDone(true); break
    case 'confirmNo': confirmDone(false); break
  }
})
$('#guide').addEventListener('click', (e) => {
  const el = e.target.closest('[data-gaction]'); if (!el || el.disabled) return
  const a = el.dataset.gaction
  if (a === 'place') { G.place = Number(el.dataset.i); G.placeKey = placeKey(gPlace()); guideLoad() }
  if (a === 'time') { G.time = Number(el.dataset.t); G.date = ''; G.clock = ''; guideLoad() }
  if (a === 'one') {
    e.stopPropagation()
    if (!gValid()) return
    if (el.checked && G.checked.size >= maxItems()) { el.checked = false; toast(`一次最多找回 ${maxItems()} 项，请分批找回`); return }
    el.checked ? G.checked.add(el.dataset.rel) : G.checked.delete(el.dataset.rel); renderGuide()
  }
  if (a === 'all') { if (!gValid()) return; G.checked.clear(); if (el.checked) G.res.items.slice(0, maxItems()).forEach((i) => G.checked.add(i.rel)); renderGuide() }
  if (a === 'view') {
    const p = gPlace(), s = gSnap()
    if (!p || !s) { toast('请先选择位置和时间'); return }
    closeDrawer()
    S.root = p.ds; S.rel = p.rel; S.q = ''; $('#q').value = ''; S.filter = 'deleted'; selectSnap(s)
  }
  if (a === 'restore') {
    // 提交前核对：结果必须仍对应当前的位置和快照，否则重新对比
    if (!gValid()) { toast('位置或时间已变化，已重新对比，请重新选择要找回的条目'); guideLoad(); return }
    const p = gPlace()
    openRestore(gSnap(), rootOf(p.ds), G.res.items.filter((i) => G.checked.has(i.rel)))
  }
})
$('#guide').addEventListener('change', (e) => {
  if (e.target.id !== 'gDate' && e.target.id !== 'gTime') return
  G.date = $('#gDate').value; G.clock = $('#gTime').value
  if (G.date && G.clock) { G.time = new Date(`${G.date}T${G.clock}`).getTime(); guideLoad() }
})
$('#dirs').addEventListener('input', (e) => {
  const el = e.target
  if (el.dataset.num) {
    const b = $(`#dirsBody button[data-num="${el.dataset.num}"]`); if (b) b.disabled = el.value === el.dataset.orig || el.value === ''
    if (el.dataset.num.startsWith('keep:')) keepSpanUpdate(el)
    keepWarnUpdate()
  }
  if (el.id === 'editInput' && D.edit) D.edit.value = el.value
})
$('#dirs').addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && e.target.dataset?.num) { e.preventDefault(); saveNum(e.target.dataset.num) }
  if (e.key === 'Escape' && e.target.id === 'editInput') { e.preventDefault(); e.stopPropagation(); cancelEdit() }
})
$('#dirs').addEventListener('change', async (e) => {
  const el = e.target, key = el.dataset.toggle; if (!key) return
  const label = { keep_env: '保留 .env 密钥文件', respect_gitignore: '遵守各仓库的 .gitignore' }[key]
  const want = el.checked
  el.checked = !want // 以保存结果为准
  await adminDo('vault-set', [key, want], `${want ? '开启' : '关闭'}「${label}」`)
})
$('#dirs').addEventListener('submit', (e) => {
  if (e.target.dataset.editForm) { e.preventDefault(); saveEdit(); return }
  if (e.target.id !== 'exclForm') return
  e.preventDefault()
  const v = $('#exclInput').value.trim()
  if (!v) { toast('请输入排除规则'); return }
  adminDo('vault-add-exclude', [v], `添加排除规则 ${v}`)
})
$('#dirForm').addEventListener('submit', (e) => { e.preventDefault(); saveDir() })
$('#vaultDlg').addEventListener('click', (e) => {
  const tw = e.target.closest('[data-vtw]')
  if (tw) { const r = tw.dataset.vtw; V.open.has(r) ? V.open.delete(r) : V.open.add(r); vRefreshTree(`[data-vtw="${CSS.escape(r)}"]`); return }
  const un = e.target.closest('[data-vunpat]')
  if (un) { V.pats.delete(un.dataset.vunpat); renderVaultDlg('[data-vact=save]'); return }
  const b = e.target.closest('[data-vact]'); if (b && !b.disabled) vAction(b.dataset.vact)
})
$('#vaultDlg').addEventListener('change', (e) => {
  const c = e.target.closest('[data-vex]'); if (!c || V.step !== 'main') return
  const pat = patOf(c.dataset.vex); c.checked ? V.pats.add(pat) : V.pats.delete(pat)
  V.saveErr = null
  vRefreshTree(`[data-vex="${CSS.escape(c.dataset.vex)}"]`)
})
$('#vaultDlg').addEventListener('input', (e) => { if (e.target.id === 'vManual') $('#vManualGo').disabled = !e.target.value.trim().startsWith('/') })
$('#vaultDlg').addEventListener('keydown', (e) => { if (e.key === 'Enter' && e.target.id === 'vManual') { e.preventDefault(); vAction('useManual') } })
// close 事件是异步派发的：关掉后马上又打开（例如紧接着又拖入一次）时不能作废新的流程
$('#vaultDlg').addEventListener('close', () => { if (!$('#vaultDlg').open) { vSeq++; V.step = 'closed' } })
$('#dirPath').addEventListener('input', () => { clearTimeout(checkTimer); checkTimer = setTimeout(previewDir, 250) })
$('#confirmDlg').addEventListener('cancel', (e) => { e.preventDefault(); confirmDone(false) })
$('#authDlg').addEventListener('cancel', (e) => e.preventDefault())
$('#restoreDlg').addEventListener('cancel', (e) => { if (R.phase === 'running') e.preventDefault() })
$('#restoreDlg').addEventListener('close', () => clearTimeout(R.timer))
let qTimer
$('#q').addEventListener('input', (e) => { clearTimeout(qTimer); qTimer = setTimeout(() => { S.q = e.target.value.trim(); S.sel.clear(); load() }, 300) })
$('#strip').addEventListener('keydown', (e) => {
  if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return
  e.preventDefault(); $(`[data-action="step"][data-dir="${e.key === 'ArrowLeft' ? -1 : 1}"]`).click()
  setTimeout(() => $('#ticks [aria-pressed="true"]')?.focus(), 0)
})
document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !$('#shade').hidden && !document.querySelector('dialog[open]')) closeDrawer() })
document.addEventListener('keydown', trapDrawerTab)

/* ======================= 启动 ======================= */
async function refresh(manual = false) {
  try {
    await loadStatus()
    renderAll(manual)
    if (!$('#vault').hidden) renderVault()
    if (!$('#dirs').hidden) renderNowSlots()
    if (manual) toast('已刷新')
  } catch (e) {
    ST_ERR = e.message
    if (ST) renderOverview()
    else { $('#ovStatus').className = 'unknown'; $('#ovStatus').innerHTML = `<div class="st-main"><span class="st-ico">${icon('alert')}</span><div><h1>状态未知</h1><p>${esc(`无法读取备份状态：${e.message}`)}</p><div class="sub">会每分钟自动重试，也可以点右上角刷新。</div></div></div>` }
    toast(e.message, 5000)
  }
}
$('#brand').innerHTML = `${LOGO}备份与找回`
hydrate()
;(async () => {
  const addParams = takeAddParams()
  await refresh()
  openFromParams(addParams)
  setInterval(() => { if (!document.hidden && !authBusy) refresh(false) }, 60e3)
})()
