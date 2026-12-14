// 保险库页面（PVE）。没有构建步骤；所有来自电脑的文字（文件名、路径、原因）只用 textContent 放进页面。
// 这个页面能做的改动：每台电脑改目录和排除规则、请求立即备份；添加电脑；全局配置（备份间隔、保留时间、登录密码等）。
// 它没有删除时间点的入口，后端也没有这样的地址；保留时间改短由 PVE 宿主机推迟生效，而且不会低于宿主机的下限。
'use strict'

// ---------------------------------------------------------------- 纯函数（tests/pve_page_logic.test.js 用 node 测）
const STATES = {
  ok: { label: '正常', icon: 'i-ok', tone: 'i-ok' },
  failed: { label: '失败', icon: 'i-bad', tone: 'i-red' },
  stale: { label: '超时', icon: 'i-late', tone: 'i-amber' },
  empty: { label: '空', icon: 'i-empty', tone: 'i-mute' },
  waiting: { label: '等待', icon: 'i-wait', tone: 'i-mute' },
}
const stateInfo = (state) => STATES[state] || STATES.waiting

function fmtSize(n) {
  if (typeof n !== 'number' || !isFinite(n) || n < 0) return ''
  if (n < 1024) return `${n} B`
  const units = ['KB', 'MB', 'GB', 'TB']
  let v = n / 1024, i = 0
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++ }
  return `${v >= 100 ? Math.round(v) : v.toFixed(1).replace(/\.0$/, '')} ${units[i]}`
}

const pad = (n) => String(n).padStart(2, '0')
function fmtTime(sec, now) {
  if (typeof sec !== 'number' || !isFinite(sec)) return ''
  const d = new Date(sec * 1000), y = new Date((now || Date.now() / 1000) * 1000).getFullYear()
  const day = `${d.getMonth() + 1} 月 ${d.getDate()} 日 ${pad(d.getHours())}:${pad(d.getMinutes())}`
  return d.getFullYear() === y ? day : `${d.getFullYear()} 年 ${day}`
}

// 时间点的时间：报告里有就用报告的；没有就从名字里读（code-20261213T184000Z-xxxxxxxx 是 UTC）。
function snapSeconds(snap) {
  if (snap && typeof snap.time === 'number') return snap.time
  const m = /^code-(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z-/.exec((snap && snap.name) || '')
  return m ? Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6]) / 1000 : null
}
function snapLabel(snap, now) {
  const sec = snapSeconds(snap)
  const base = sec === null ? snap.name : fmtTime(sec, now)
  return snap.complete === false ? `${base}（不完整）` : base
}

const joinPath = (dir, name) => (dir === '/' ? '' : dir) + '/' + name
const parentPath = (p) => { const i = p.lastIndexOf('/'); return i <= 0 ? '/' : p.slice(0, i) }
const baseName = (p) => p.slice(p.lastIndexOf('/') + 1) || '/'
const isUnder = (p, root) => p === root || p.startsWith(root === '/' ? '/' : root + '/')

// 面包屑：从选中的备份目录开始，不让人走到它外面去。
function crumbs(dir, cwd) {
  const out = [{ label: baseName(dir), path: dir }]
  if (!isUnder(cwd, dir) || cwd === dir) return out
  let acc = dir
  for (const part of cwd.slice(dir === '/' ? 1 : dir.length + 1).split('/')) {
    acc = joinPath(acc, part)
    out.push({ label: part, path: acc })
  }
  return out
}

// 拖进来的东西里有没有一个文件夹的完整路径。浏览器通常不给本机路径（出于隐私），给了才用。
function droppedPath(get) {
  for (const type of ['text/uri-list', 'text/x-moz-url', 'text/plain']) {
    const raw = (get(type) || '').split(/\r?\n/).map((s) => s.trim()).find((s) => s && !s.startsWith('#'))
    if (!raw) continue
    if (raw.startsWith('file://')) {
      try { return decodeURIComponent(new URL(raw).pathname).replace(/\/+$/, '') || '/' } catch (_) { continue }
    }
    if (raw.startsWith('/') && !raw.includes('\n')) return raw.replace(/\/+$/, '') || '/'
  }
  return null
}

function apiUrl(path, params) {
  const q = Object.entries(params || {}).filter(([, v]) => v !== undefined && v !== null)
    .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(v)}`).join('&')
  return q ? `${path}?${q}` : path
}

// 保留说明：只说规则，不按墙钟算出某个时间点「哪天到期」（PVE 按自己的运行时间计，停机不算）。
function keepNote(src, count) {
  const n = `共 ${count} 个时间点`
  const k = src && src.keep
  return k ? `${n}；最近 ${k.keep_all_days} 天的全部保留，之后每天一份，保留 ${k.keep_daily_days} 天` : n
}

// 添加电脑的四步各自的状态：done / now / bad / todo。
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

// 设置或修改密码时，提交前先在页面上查一遍；返回要显示的问题，没问题返回空串。长度规则和后端一致（后端仍会再查）。
const MIN_PASSWORD_LEN = 10
function passwordProblem(password, again) {
  if (password.length < MIN_PASSWORD_LEN) return `密码至少 ${MIN_PASSWORD_LEN} 个字符`
  return password === again ? '' : '两次输入的密码不一样'
}

// 全局配置表单 → 请求体。数字框里不是整数的原样交给后端，由后端说明哪一项不对。
const SETTING_NUMBERS = ['every_minutes', 'keep_all_days', 'keep_daily_days']
function settingsBody(form) {
  const num = (raw) => (/^\d{1,9}$/.test(String(raw).trim()) ? Number(String(raw).trim()) : String(raw))
  const out = { keep_env: !!form.keep_env, respect_gitignore: !!form.respect_gitignore, quota: String(form.quota).trim().toUpperCase() }
  for (const key of SETTING_NUMBERS) out[key] = num(form[key])
  return out
}
// 还没到期的「改短保留时间」：表单里填的是将要改成的值，这句话说明现在按什么执行、怎么取消。
function pendingNote(pending, values, now) {
  if (!pending) return ''
  return `保留时间将在 ${fmtTime(pending.effective_at, now)} 改为：全部保留 ${pending.keep_all_days} 天，每天一份保留 ${pending.keep_daily_days} 天。` +
    `在那之前仍按全部保留 ${values.keep_all_days} 天、每天一份保留 ${values.keep_daily_days} 天执行；想取消，把下面两项改回这两个数再保存。`
}

const IMAGE_EXT = /\.(png|jpe?g|gif|webp|bmp|ico|svg)$/i
const entryIcon = (e) => (e.type === 'dir' ? 'i-folder' : e.type === 'link' ? 'i-link' : IMAGE_EXT.test(e.name) ? 'i-image' : 'i-file')

if (typeof module !== 'undefined' && module.exports) {
  module.exports = { stateInfo, fmtSize, fmtTime, snapSeconds, snapLabel, joinPath, parentPath, baseName, isUnder, crumbs,
    droppedPath, apiUrl, keepNote, wizardSteps, entryIcon, passwordProblem, settingsBody, pendingNote }
}

// ---------------------------------------------------------------- 页面
if (typeof document !== 'undefined') (() => {
  const $app = document.getElementById('app'), $layer = document.getElementById('layer'), $toast = document.getElementById('toast')
  const SVG = 'http://www.w3.org/2000/svg'
  const S = { now: 0, sources: [], emptyText: '', sel: null, snaps: [], snap: null, cwd: null, list: null, file: null,
    preview: null, versions: null, join: null, seq: 0 }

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
      else if (v === true) el.setAttribute(k, '')
      else el.setAttribute(k, v)
    }
    for (const kid of kids.flat()) {
      if (kid === null || kid === undefined || kid === false) continue
      el.appendChild(typeof kid === 'string' || typeof kid === 'number' ? document.createTextNode(String(kid)) : kid)
    }
    return el
  }
  const btn = (cls, ic, label, onclick, extra) => h('button', { type: 'button', class: 'btn ' + cls, onclick, ...(extra || {}) },
    ic ? icon(ic, cls.includes('pri') ? 'i-w' : (extra && extra.tone) || '') : null, label ? h('span', { class: 'lbl' }, label) : null)
  const icoBtn = (ic, title, onclick, tone) => h('button', { type: 'button', class: 'btn ico', title, 'aria-label': title, onclick }, icon(ic, tone))

  function toast(text, bad) {
    const el = h('div', { class: bad ? 'bad' : '' }, text)
    $toast.appendChild(el)
    setTimeout(() => el.remove(), bad ? 7000 : 3500)
  }

  class ApiError extends Error {
    constructor(status, message) { super(message); this.status = status }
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
      throw new ApiError(0, '连不上保险库页面的服务')
    }
    let data = null
    try { data = await resp.json() } catch (_) { /* 不是 JSON */ }
    if (resp.status === 401 && path !== '/api/login') { showLogin(); throw new ApiError(401, '请先登录') }
    if (!resp.ok || resp.status === 202) throw new ApiError(resp.status, (data && data.error) || `请求失败（${resp.status}）`)
    return data || {}
  }
  const get = (path, params) => api('GET', apiUrl(path, params))
  const post = (path, body) => api('POST', path, body || {})
  // 改动类请求：成功提示一句；202 表示已提交但 PVE 还没处理完，不算失败。
  async function act(fn, okText) {
    try {
      const res = await fn()
      toast((res && res.note) || okText)
      return true
    } catch (e) {
      if (e.status === 401) return false
      toast(e.message, e.status !== 202)
      return e.status === 202
    } finally {
      refresh()
    }
  }

  // ---------- 登录 ----------
  let loginShown = false, pollTimer = null
  const pwInput = (id, label, auto) => h('input', { id, type: 'password', autocomplete: auto, 'aria-label': label, placeholder: label, required: true })
  // 还没有登录密码（刚装好，第一次打开）时，这里是「设置密码」；之后是「登录」。
  function showLogin(passwordSet = true) {
    if (loginShown) return
    loginShown = true
    for (const close of [...openDialogs]) close()
    clearInterval(pollTimer)
    const err = h('div', { class: 'err', role: 'alert' })
    const input = passwordSet ? pwInput('login-password', '密码', 'current-password')
      : pwInput('login-password', `新密码（至少 ${MIN_PASSWORD_LEN} 个字符）`, 'new-password')
    const again = passwordSet ? null : pwInput('login-password2', '再输入一次', 'new-password')
    const form = h('form', { onsubmit: async (ev) => {
      ev.preventDefault()
      err.textContent = again ? passwordProblem(input.value, again.value) : ''
      if (err.textContent) return
      try {
        await post(again ? '/api/setup' : '/api/login', { password: input.value })
        loginShown = false
        start()
      } catch (e) {
        if (again && e.status === 409) { loginShown = false; showLogin(); toast(e.message, true); return } // 别处刚设好了密码
        err.textContent = e.message; input.select()
      }
    } },
    h('h1', null, h('span', { class: 'logo' }, icon('i-shield', 'i-w')), '保险库'),
    again ? h('div', { class: 'mute' }, '第一次使用：请先设置登录密码。以后打开这个页面都用它登录，可以在「全局配置」里修改。') : null,
    input, again, err, h('button', { type: 'submit', class: 'btn pri' }, icon('i-lock', 'i-w'), again ? '设置密码并进入' : '登录'))
    $app.replaceChildren(h('div', { class: 'login' }, form))
    input.focus()
  }

  // ---------- 数据 ----------
  const source = (name) => S.sources.find((s) => s.name === name) || null
  const selSource = () => (S.sel ? source(S.sel.source) : null)

  async function refresh() {
    try {
      const data = await get('/api/overview')
      S.now = data.now; S.sources = data.sources; S.emptyText = data.empty_text
      if (S.sel && (!source(S.sel.source) || (S.sel.dir && !source(S.sel.source).dirs.some((d) => d.path === S.sel.dir)))) {
        S.sel = null; S.snaps = []; S.snap = null; S.list = null; S.file = null
        document.body.dataset.view = 'list'
      }
      renderSide(); renderHead()
      if (!S.sel) renderWork()
    } catch (e) {
      if (e.status !== 401) toast(e.message, true)
    }
  }

  async function select(name, dir) {
    S.sel = { source: name, dir }
    S.snaps = []; S.snap = null; S.cwd = dir; S.list = null; S.file = null; S.preview = null; S.versions = null
    document.body.dataset.view = 'detail'; document.body.dataset.pane = 'files'
    renderSide(); renderHead(); renderWork()
    const seq = ++S.seq
    try {
      const data = await get('/api/snapshots', { source: name })
      if (seq !== S.seq) return
      S.snaps = data.snapshots; S.snap = S.snaps.length ? S.snaps[0].name : null
      renderHead()
      if (S.snap) await openDir(dir)
      else { S.list = { entries: [], none: true }; renderWork() }
    } catch (e) {
      if (seq !== S.seq) return
      S.list = { error: e.message }; renderWork()
    }
  }
  function selectLocal(name) {
    S.sel = { source: name, local: true }; S.seq++
    document.body.dataset.view = 'detail'
    renderSide(); renderHead(); renderWork()
  }
  const where = (path) => ({ source: S.sel.source, snap: S.snap, path })

  async function openDir(path) {
    S.cwd = path; S.list = null; S.file = null; S.preview = null; S.versions = null
    document.body.dataset.pane = 'files'
    renderWork()
    const seq = ++S.seq
    try {
      const data = await get('/api/ls', where(path))
      if (seq === S.seq) { S.list = data; renderWork() }
    } catch (e) {
      if (seq !== S.seq) return
      S.list = { error: e.status === 404 ? '这个时间点里还没有这个文件夹' : e.message, missing: e.status === 404 }
      renderWork()
    }
  }
  async function openFile(path) {
    S.file = path; S.preview = null
    document.body.dataset.pane = 'preview'
    renderWork()
    const seq = ++S.seq
    get('/api/versions', { source: S.sel.source, path }).then((v) => {
      if (S.file === path) { S.versions = v.versions; renderWork() }
    }).catch(() => { if (S.file === path) { S.versions = []; renderWork() } })
    try {
      const data = await get('/api/preview', where(path))
      if (seq === S.seq) { S.preview = data; renderWork() }
    } catch (e) {
      if (seq !== S.seq) return
      S.preview = { error: e.status === 404 ? '这个时间点里没有这个文件' : e.message }
      renderWork()
    }
  }
  async function pickSnap(name) {
    if (!name || name === S.snap) return
    const file = S.file, versions = S.versions
    S.snap = name
    renderHead()
    await openDir(S.cwd)
    if (file && S.snap === name) { S.versions = versions; await openFile(file) }
  }

  // ---------- 左侧：电脑和目录 ----------
  let $side = null, $main = null, $head = null, $work = null
  function shell() {
    $side = h('nav', { class: 'side', 'aria-label': '备份目录' })
    $head = h('div')
    $work = h('div', { class: 'main' })
    $main = h('main', { class: 'main' }, $head, $work)
    if (!document.body.dataset.view) document.body.dataset.view = 'list' // 手机上先看目录列表；宽屏两栏都在，这个值不起作用
    $app.replaceChildren(h('div', { class: 'app' },
      h('header', { class: 'top' },
        h('button', { type: 'button', class: 'btn ico only-m', 'aria-label': '备份目录', title: '备份目录',
          onclick: () => { document.body.dataset.view = 'list' } }, icon('i-menu')),
        h('h1', null, h('span', { class: 'logo' }, icon('i-shield', 'i-w')), '保险库'),
        btn('pri', 'i-plus', '添加电脑', () => openWizard()),
        icoBtn('i-gear', '全局配置', () => openSettings(), 'i-mute'),
        icoBtn('i-out', '退出登录', async () => { try { await post('/api/logout') } catch (_) { /* 已退出 */ } showLogin() }, 'i-mute')),
      $side, $main))
  }

  function stateIcon(state, reason) {
    const info = stateInfo(state)
    const el = icon(info.icon, info.tone)
    el.setAttribute('aria-hidden', 'false')
    el.setAttribute('role', 'img')
    el.setAttribute('aria-label', info.label)
    const title = document.createElementNS(SVG, 'title')
    title.textContent = reason ? `${info.label}：${reason}` : info.label
    el.appendChild(title)
    return el
  }

  function renderSide() {
    if (!$side) return
    const kids = []
    for (const src of S.sources) {
      kids.push(h('div', { class: 'pc' }, icon('i-pc', 'i-mute'), h('span', { class: 'grow', title: src.name }, src.name),
        stateIcon(src.state, src.reason),
        h('button', { type: 'button', class: 'btn ico', title: src.backup_requested ? '已请求备份' : '立即备份', 'aria-label': `立即备份 ${src.name}`,
          disabled: src.backup_requested || !src.dirs.length, onclick: () => backupNow(src.name) }, icon('i-play', 'i-teal'))))
      kids.push(h('div', { class: 'grp' }, '保险库（PVE）'))
      for (const d of src.dirs) {
        const on = S.sel && S.sel.source === src.name && S.sel.dir === d.path
        kids.push(h('button', { type: 'button', class: 'dir' + (on ? ' on' : ''), 'aria-current': on ? 'true' : null,
          onclick: () => select(src.name, d.path) },
        icon('i-folder', on ? 'i-teal' : 'i-mute'), h('span', { class: 'grow', title: d.path }, d.path), stateIcon(d.state, d.reason)))
      }
      if (!src.dirs.length) kids.push(h('div', { class: 'hint' }, src.root ? S.emptyText : '等待这台电脑的第一轮同步'))
      kids.push(h('button', { type: 'button', class: 'dir add', disabled: !src.root, onclick: () => addDirDialog(src.name) },
        icon('i-plus', 'i-teal'), h('span', { class: 'grow' }, '加入保险库')))
      kids.push(h('div', { class: 'grp' }, '本机快照'))
      const on = S.sel && S.sel.source === src.name && S.sel.local
      kids.push(h('button', { type: 'button', class: 'dir' + (on ? ' on' : ''), onclick: () => selectLocal(src.name) },
        icon('i-layers', on ? 'i-teal' : 'i-mute'), h('span', { class: 'grow' }, '在这台电脑上查看'), icon('i-right', 'i-mute')))
    }
    if (!S.sources.length) kids.push(h('div', { class: 'hint' }, '还没有电脑。点右上角的「添加电脑」。'))
    $side.replaceChildren(...kids)
  }

  // ---------- 右侧上半：标题、操作、时间点 ----------
  function renderHead() {
    if (!$head) return
    const src = selSource()
    if (!src || !S.sel.dir) { $head.replaceChildren(); return }
    const dir = src.dirs.find((d) => d.path === S.sel.dir)
    if (!dir) { $head.replaceChildren(); return }
    const info = stateInfo(dir.state)
    const idx = S.snaps.findIndex((s) => s.name === S.snap)
    const kids = [h('div', { class: 'head' },
      h('h2', null, icon('i-folder', 'i-teal'), h('span', { class: 'grow', title: dir.path }, dir.path)),
      h('span', { class: 'chip ' + dir.state }, icon(info.icon), info.label),
      h('span', { class: 'sp' }),
      btn('', 'i-play', src.backup_requested ? '已请求备份' : '立即备份', () => backupNow(src.name), { disabled: src.backup_requested, tone: 'i-teal', title: '立即备份' }),
      btn('', 'i-filter', '排除规则', () => excludeDialog(src.name, dir.path), { title: '排除规则' }),
      btn('danger', 'i-minus', '移出保险库', () => removeDialog(src.name, dir.path), { tone: 'i-red', title: '移出保险库' }))]
    if (dir.state !== 'ok' && dir.reason) {
      const reason = /[。！？.!?]$/.test(dir.reason) ? dir.reason : dir.reason + '。'
      const tail = dir.state === 'failed' && S.snaps.length ? `已有的 ${S.snaps.length} 个时间点不受影响。` : ''
      kids.push(h('div', { class: 'banner ' + dir.state, role: dir.state === 'failed' ? 'alert' : 'status' },
        icon(info.icon), h('span', { class: 'grow' }, reason + tail)))
    }
    if (S.snaps.length) {
      const sel = h('select', { 'aria-label': '时间点', onchange: (ev) => pickSnap(ev.target.value) },
        S.snaps.map((s) => h('option', { value: s.name, selected: s.name === S.snap }, snapLabel(s, S.now))))
      kids.push(h('div', { class: 'time' },
        h('button', { type: 'button', class: 'btn ico', title: '更早', 'aria-label': '更早的时间点', disabled: idx < 0 || idx >= S.snaps.length - 1,
          onclick: () => pickSnap(S.snaps[idx + 1].name) }, icon('i-left')),
        sel,
        h('button', { type: 'button', class: 'btn ico', title: '更晚', 'aria-label': '更晚的时间点', disabled: idx <= 0,
          onclick: () => pickSnap(S.snaps[idx - 1].name) }, icon('i-right')),
        h('span', { class: 'note' }, keepNote(src, S.snaps.length))))
    }
    $head.replaceChildren(...kids)
  }

  // ---------- 右侧下半：文件和预览 ----------
  const blank = (ic, title, text, ...more) => h('div', { class: 'blank' }, icon(ic, 'i-mute big'), h('b', null, title), text ? h('p', null, text) : null, ...more)

  function renderWork() {
    if (!$work) return
    const src = selSource()
    if (!S.sources.length) {
      $work.replaceChildren(blank('i-pc', '还没有电脑', '添加一台电脑：页面生成一条命令，在那台电脑上运行一次。',
        btn('pri', 'i-plus', '添加电脑', () => openWizard())))
    } else if (!src && !S.sources.some(x => x.dirs.length)) {
      const ready = S.sources.find(x => x.root)   // 还没有任何目录：直接给出加目录的入口
      $work.replaceChildren(ready
        ? blank('i-folder', S.emptyText, '加入之后，PVE 在下一轮开始同步这个文件夹。', btn('pri', 'i-plus', '加入保险库', () => addDirDialog(ready.name)))
        : blank('i-clock', '等待第一轮同步', '第一轮同步完成后，就可以在这里加入要备份的文件夹。'))
    } else if (!src) {
      $work.replaceChildren(blank('i-folder', '选择左侧的一个目录', '可以浏览它在各个时间点的内容、预览文件、生成找回命令。'))
    } else if (S.sel.local) {
      $work.replaceChildren(blank('i-layers', `${src.name} 的本机快照`,
        '本机快照保存在那台电脑自己的硬盘上，PVE 读不到它们，也没有进入那台电脑的通道。请在那台电脑上打开本机页面查看和找回：',
        h('code', { class: 'fp' }, 'http://127.0.0.1:4330'),
        h('p', null, '没有 ZFS 的电脑没有本机快照，只有保险库里的时间点。')))
    } else if (S.list === null) {
      $work.replaceChildren(blank('i-wait', '正在读取', ''))
    } else if (S.list.none) {
      $work.replaceChildren(blank('i-clock', '还没有时间点', '第一轮备份完成后，这里会出现可以浏览的时间点。'))
    } else {
      $work.replaceChildren(h('div', { class: 'work' }, filesPane(), previewPane()))
    }
  }

  function filesPane() {
    const trail = crumbs(S.sel.dir, S.cwd)
    const bar = h('div', { class: 'crumbs' }, icon('i-folder', 'i-mute'),
      trail.flatMap((c, i) => [i ? icon('i-right', 'i-mute') : null,
        h('button', { type: 'button', title: c.path, onclick: () => openDir(c.path) }, c.label)]))
    let body
    if (S.list.error) {
      body = blank(S.list.missing ? 'i-empty' : 'i-bad', S.list.error, S.list.missing ? '换一个更晚的时间点试试。' : '')
    } else if (!S.list.entries.length) {
      body = blank('i-empty', '这个文件夹是空的', '')
    } else {
      const rows = S.list.entries.map((e) => {
        const path = joinPath(S.cwd, e.name), on = S.file === path
        const meta = e.type === 'file' ? fmtSize(e.size) : e.type === 'dir' ? '' : e.type === 'link' ? '链接' : '特殊文件'
        const kids = [icon(entryIcon(e), e.type === 'dir' ? 'i-teal' : 'i-mute'), h('span', { class: 'grow', title: e.name }, e.name), h('small', null, meta)]
        if (e.type === 'dir') return h('button', { type: 'button', class: 'row', onclick: () => openDir(path) }, kids)
        if (e.type === 'file') return h('button', { type: 'button', class: 'row' + (on ? ' on' : ''), onclick: () => openFile(path) }, kids)
        return h('div', { class: 'row mute', title: '链接和特殊文件只列出，不会被打开' }, kids)
      })
      if (S.list.truncated) rows.push(h('div', { class: 'row mute' }, '这个文件夹里的项目太多，只列出了前 5000 个'))
      body = h('div', { class: 'rows' }, rows)
    }
    const up = S.cwd !== S.sel.dir && isUnder(S.cwd, S.sel.dir)
      ? h('button', { type: 'button', class: 'row', onclick: () => openDir(parentPath(S.cwd)) }, icon('i-up', 'i-mute'), h('span', { class: 'grow' }, '上一级'))
      : null
    const folderActs = h('div', { class: 'pv-head' }, h('b', { title: S.cwd }, baseName(S.cwd)),
      btn('', 'i-term', '找回这个文件夹', () => restoreDialog(S.cwd), { disabled: !!S.list.error, title: '找回这个文件夹' }))
    return h('section', { class: 'pane files', 'aria-label': '文件' }, bar, folderActs, up, body)
  }

  function previewPane() {
    if (!S.file) return h('section', { class: 'pane preview', 'aria-label': '预览' }, blank('i-file', '选择一个文件', '文本、代码和图片可以直接预览；其他文件可以下载或找回。'))
    const p = S.preview, name = baseName(S.file)
    const back = h('button', { type: 'button', class: 'btn ico only-m', title: '返回文件列表', 'aria-label': '返回文件列表',
      onclick: () => { document.body.dataset.pane = 'files' } }, icon('i-left'))
    const ok = p && !p.error
    const head = h('div', { class: 'pv-head' }, back, h('b', { title: S.file }, name),
      ok ? h('a', { class: 'btn', href: apiUrl('/api/file', where(S.file)), download: name }, icon('i-dl'), h('span', { class: 'lbl' }, '下载')) : null,
      btn('pri', 'i-term', '找回命令', () => restoreDialog(S.file), { disabled: !ok }))
    let body
    if (!p) body = blank('i-wait', '正在读取', '')
    else if (p.error) body = blank('i-empty', p.error, '下面列出了有这个文件的时间点。')
    else if (p.kind === 'text') {
      const lines = p.text.replace(/\n$/, '').split('\n')
      body = h('div', { class: 'pv-body' },
        p.truncated ? h('div', { class: 'pv-note' }, `文件较大（${fmtSize(p.size)}），只显示开头 256 KB。完整内容请下载或找回。`) : null,
        h('pre', { class: 'code', tabindex: '0' }, lines.map((line) => h('span', null, line))))
    } else if (p.kind === 'image') {
      body = h('div', { class: 'pv-img' }, h('img', { src: apiUrl('/api/file', { ...where(S.file), inline: 1 }), alt: name }))
    } else {
      body = blank('i-file', '这种文件不能预览', `${fmtSize(p.size)}。可以下载，或者生成找回命令。`)
    }
    return h('section', { class: 'pane preview', 'aria-label': '预览' }, head, body, versionsBox())
  }

  function versionsBox() {
    if (!S.versions) return null
    const rows = S.versions.map((v) => {
      const cur = v.snap === S.snap
      return h('button', { type: 'button', class: 'row' + (cur ? ' on' : ''), onclick: () => pickSnap(v.snap) },
        icon('i-clock', cur ? 'i-teal' : 'i-mute'),
        h('span', { class: 'grow' }, snapLabel({ name: v.snap, time: v.time }, S.now) + (cur ? '（当前）' : '')),
        h('small', null, (v.changed ? '有改动 · ' : '') + fmtSize(v.size)))
    })
    const changed = S.versions.filter((v) => v.changed).length
    return h('div', { class: 'vers' },
      h('div', { class: 'row title' }, icon('i-layers', 'i-mute'), h('span', { class: 'grow' }, '这个文件在各个时间点的版本'),
        h('small', null, S.versions.length ? `${S.versions.length} 个时间点里有，${changed} 个不同的版本` : '没有')),
      rows)
  }

  // ---------- 弹窗 ----------
  const openDialogs = new Set()
  function dialog(title, ic, body, footer, onclose) {
    const prev = document.activeElement
    const close = () => {
      if (!openDialogs.delete(close)) return
      shade.remove(); document.removeEventListener('keydown', onkey)
      if (onclose) onclose()
      if (prev && prev.focus) prev.focus()
    }
    const onkey = (ev) => { if (ev.key === 'Escape') close() }
    const box = h('div', { class: 'dlg', role: 'dialog', 'aria-modal': 'true', 'aria-label': title },
      h('header', null, icon(ic, 'i-teal'), h('span', { class: 'grow' }, title), icoBtn('i-x', '关闭', () => close())),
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

  async function backupNow(name) {
    await act(() => post('/api/backup-now', { source: name }), '已请求备份')
  }

  function addDirDialog(name, preset) {
    const src = source(name)
    if (!src || !src.root) { toast('还没有这台电脑的同步结果，等第一轮完成后再加目录', true); return }
    const err = h('div', { class: 'err', role: 'alert' })
    const input = h('input', { type: 'text', id: 'add-dir', spellcheck: 'false', autocomplete: 'off', value: preset || (src.root === '/' ? '/' : src.root + '/') })
    const go = async () => {
      const dir = input.value.trim().replace(/\/+$/, '')
      if (!dir.startsWith('/')) { err.textContent = '要写成以 / 开头的完整路径'; return }
      if (!isUnder(dir, src.root)) { err.textContent = `这台电脑只能备份 ${src.root} 之下的文件夹`; return }
      close()
      if (await act(() => post('/api/dirs', { source: name, action: 'add', dir }), '已加入，下一轮开始同步')) select(name, dir)
    }
    const close = dialog(`加入保险库：${name}`, 'i-plus', h('form', { onsubmit: (ev) => { ev.preventDefault(); go() } },
      h('div', { class: 'field' }, h('label', { for: 'add-dir' }, '这台电脑上的文件夹路径'), input,
        h('small', null, `要在 ${src.root} 之下。从文件管理器把文件夹拖到这个页面上，浏览器给出路径时会自动填好。`)), err),
    [btn('', null, '取消', () => close()), btn('pri', 'i-plus', '加入', go)])
  }

  function removeDialog(name, dir) {
    const close = dialog('移出保险库', 'i-minus', h('div', null,
      h('p', null, h('b', null, dir)),
      h('p', null, '移出之后不再同步这个文件夹。已有的时间点不会被删除，照常按保留规则保留，在其他目录的时间点里仍然可以浏览和找回它。'),
      h('p', { class: 'mute' }, '这个页面没有删除时间点的功能。')),
    [btn('', null, '取消', () => close()), btn('danger', 'i-minus', '移出', async () => {
      close()
      await act(() => post('/api/dirs', { source: name, action: 'remove', dir }), '已移出，以后不再同步')
    }, { tone: 'i-red' })])
  }

  function excludeDialog(name, dir) {
    const src = source(name), d = src && src.dirs.find((x) => x.path === dir)
    if (!d) return
    const lines = (ta) => ta.value.split('\n').map((s) => s.trim()).filter(Boolean)
    const own = h('textarea', { id: 'ex-dir', spellcheck: 'false' }); own.value = (d.exclude || []).join('\n')
    const all = h('textarea', { id: 'ex-all', spellcheck: 'false' }); all.value = (src.exclude || []).join('\n')
    const close = dialog('排除规则', 'i-filter', h('div', null,
      h('div', { class: 'field' }, h('label', { for: 'ex-dir' }, `只对 ${dir}`), own, h('small', null, '每行一条，例如 node_modules/ 或 *.log')),
      h('div', { class: 'field' }, h('label', { for: 'ex-all' }, `对 ${name} 的所有目录`), all),
      h('p', { class: 'mute' }, '排除只影响以后的同步。已有时间点里的文件不会被删除。')),
    [btn('', null, '取消', () => close()), btn('pri', 'i-check', '保存', async () => {
      close()
      await act(() => post('/api/dirs', { source: name, action: 'excludes', dir, dir_exclude: lines(own), exclude: lines(all) }), '已保存，下一轮生效')
    })])
  }

  // ---------- 全局配置：对所有电脑生效的参数，和登录密码 ----------
  async function openSettings() {
    let data
    try { data = await get('/api/settings') } catch (e) { if (e.status !== 401) toast(e.message, true); return }
    const v = { ...data.values, ...(data.pending ? { keep_all_days: data.pending.keep_all_days, keep_daily_days: data.pending.keep_daily_days } : {}) }
    const lim = data.limits
    const field = (input, label, hint) => h('div', { class: 'field' }, h('label', { for: input.id }, label), input, hint ? h('small', null, hint) : null)
    const num = (key) => h('input', { id: 'set-' + key, type: 'number', inputmode: 'numeric', min: String(lim[key][0]), max: String(lim[key][1]), value: String(v[key]) })
    const check = (key, label) => {
      const input = h('input', { id: 'set-' + key, type: 'checkbox', checked: !!v[key] })
      return [input, h('label', { class: 'check' }, input, label)]
    }
    const every = num('every_minutes'), keepAll = num('keep_all_days'), keepDaily = num('keep_daily_days')
    const [keepEnv, keepEnvRow] = check('keep_env', '保留 .env 密钥文件')
    const [gitignore, gitignoreRow] = check('respect_gitignore', '遵守各仓库的 .gitignore')
    const quota = h('input', { id: 'set-quota', type: 'text', spellcheck: 'false', autocomplete: 'off', value: v.quota })
    const err = h('div', { class: 'err', role: 'alert' })
    const save = async () => {
      err.textContent = ''
      const settings = settingsBody({ every_minutes: every.value, keep_all_days: keepAll.value, keep_daily_days: keepDaily.value,
        keep_env: keepEnv.checked, respect_gitignore: gitignore.checked, quota: quota.value })
      try {
        const res = await post('/api/settings', { settings })
        close()
        toast(res.note || '已保存')
        refresh()
      } catch (e) {
        if (e.status === 401) return
        if (e.status === 202) { close(); toast(e.message); return }
        err.textContent = e.message
      }
    }

    const pwErr = h('div', { class: 'err', role: 'alert' })
    const cur = pwInput('pw-current', '现在的密码', 'current-password')
    const next = pwInput('pw-new', `新密码（至少 ${MIN_PASSWORD_LEN} 个字符）`, 'new-password')
    const again = pwInput('pw-again', '再输入一次新密码', 'new-password')
    const changePassword = async (ev) => {
      ev.preventDefault()
      pwErr.textContent = passwordProblem(next.value, again.value)
      if (pwErr.textContent) return
      try {
        const res = await post('/api/password', { current: cur.value, new: next.value })
        for (const el of [cur, next, again]) el.value = ''
        toast(res.note || '密码已修改')
      } catch (e) { if (e.status !== 401) pwErr.textContent = e.message }
    }

    const close = dialog('全局配置', 'i-gear', h('div', null,
      data.error ? h('p', { class: 'warn', role: 'alert' }, data.error) : null,
      data.pending ? h('p', { class: 'warn' }, pendingNote(data.pending, data.values, S.now)) : null,
      h('h3', null, '备份'),
      h('p', { class: 'mute' }, data.saved ? '对所有电脑生效。' : '对所有电脑生效。还没有保存过：下面是各台电脑现在在用的值，保存后以这里为准，各台电脑自己设的频率和保留时间不再使用。'),
      field(every, '自动备份间隔（分钟）', `${lim.every_minutes[0]}–${lim.every_minutes[1]}。PVE 每隔这么久同步一次每台电脑。`),
      field(keepAll, '全部保留（天）', `这些天内的每个时间点都保留。不少于 ${lim.keep_all_days[0]} 天。`),
      field(keepDaily, '每天一份保留（天）', `更早的每天留一份。不少于 ${lim.keep_daily_days[0]} 天，也不少于上面的天数。`),
      h('p', { class: 'mute' }, `保留时间改长立即生效；改短要等 ${data.delay_days} 天才生效，这期间可以改回来。不会低于 PVE 宿主机设定的下限。`),
      keepEnvRow, gitignoreRow,
      field(quota, '新加电脑的空间配额', '只对以后添加的电脑生效，例如 50G、200G、1T。'),
      err,
      h('div', { class: 'acts' }, btn('pri', 'i-check', '保存', save)),
      h('h3', null, '登录密码'),
      h('form', { onsubmit: changePassword }, field(cur, '现在的密码'), field(next, '新密码'), field(again, '再输入一次'), pwErr,
        h('div', { class: 'acts' }, h('button', { type: 'submit', class: 'btn' }, icon('i-lock'), h('span', null, '修改密码')))),
      h('p', { class: 'mute' }, '忘记密码时，在 PVE 上重设，命令见 docs/pve-deploy.md。')),
    null)
  }

  async function restoreDialog(path) {
    let data
    try { data = await post('/api/restore-command', where(path)) } catch (e) { if (e.status !== 401) toast(e.message, true); return }
    const close = dialog('找回命令', 'i-term', h('div', null,
      h('p', null, '在要找回文件的那台电脑上运行：'), cmdBox(data.command),
      h('ul', { class: 'checks' },
        h('li', null, icon('i-ok', 'i-ok'), '文件放到 /data/restore/ 下，按时间点和原来的路径存放'),
        h('li', null, icon('i-ok', 'i-ok'), '不覆盖任何已有文件，同名自动加序号'),
        h('li', null, icon('i-clock', 'i-mute'), '这条命令 15 分钟内有效，只能用一次'))),
    [btn('pri', null, '好', () => close())])
  }

  // 整页都能接住拖进来的文件夹：浏览器给出路径就填好，没给就请人填。
  let dragDepth = 0
  document.addEventListener('dragover', (ev) => { if (S.sources.length) ev.preventDefault() })
  document.addEventListener('dragenter', () => { dragDepth++; if ($work && $work.firstChild) $work.firstChild.classList.add('drop') })
  document.addEventListener('dragleave', () => { if (--dragDepth <= 0) { dragDepth = 0; if ($work && $work.firstChild) $work.firstChild.classList.remove('drop') } })
  document.addEventListener('drop', (ev) => {
    dragDepth = 0
    if ($work && $work.firstChild) $work.firstChild.classList.remove('drop')
    if (!S.sources.length || loginShown) return
    ev.preventDefault()
    const path = droppedPath((type) => { try { return ev.dataTransfer.getData(type) } catch (_) { return '' } })
    const src = selSource() || S.sources.find((s) => s.root && path && isUnder(path, s.root)) || S.sources[0]
    if (!path) toast('浏览器没有给出这个文件夹的完整路径，请在下面填写')
    addDirDialog(src.name, path || undefined)
  })

  // ---------- 添加电脑：一个弹窗里的分步清单 ----------
  let wizardTimer = null, wizardClose = null
  function openWizard() {
    if (wizardClose) return
    const box = h('div')
    wizardClose = dialog('添加电脑', 'i-pc', box, null, () => { clearInterval(wizardTimer); wizardTimer = null; wizardClose = null; refresh() })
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
    const num = (i) => h('span', { class: 'n' }, st[i] === 'done' ? icon('i-check', 'i-w') : st[i] === 'bad' ? icon('i-x', 'i-w') : String(i + 1))
    const step = (i, title, ...body) => h('li', { class: st[i] === 'todo' ? '' : st[i], 'aria-current': st[i] === 'now' ? 'step' : null },
      num(i), h('div', { class: 'sbody' }, h('b', null, title), ...body))
    const restart = () => btn('', 'i-play', '重新开始', () => { S.join = null; draw() })

    // 1 填写电脑信息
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
      h('div', { class: 'field' }, h('label', { for: 'j-root' }, '备份根目录'), root, h('small', null, '这台电脑上要备份的文件夹都在它之下，例如 /data 或 /home/你的用户名。')),
      h('div', { class: 'two' },
        h('div', { class: 'field' }, h('label', { for: 'j-host' }, '电脑的 IP 地址'), host),
        h('div', { class: 'field' }, h('label', { for: 'j-port' }, 'SSH 端口'), port)),
      err, h('button', { type: 'submit', class: 'btn pri' }, icon('i-term', 'i-w'), '生成命令')))
    } else {
      s1 = step(0, '填写电脑信息', h('div', { class: 'mute' }, [j.name, j.host, `备份 ${j.root} 之下的文件夹`].filter(Boolean).join(' · ')),
        j.already_registered ? h('div', { class: 'mute' }, '这个名字已经登记过：主机密钥对得上才会继续，按同一台电脑处理，不新建、不换密钥。') : null)
    }

    // 2 在电脑上运行一次
    const s2kids = []
    if (j && j.command) {
      s2kids.push(cmdBox(j.command))
      s2kids.push(h('div', { class: 'mute' }, '加入码 24 小时内有效，只能用一次。命令可以重复运行，已装好的部分会跳过。'))
      if (st[1] === 'now') s2kids.push(h('ul', { class: 'checks' }, h('li', null, icon('i-wait', 'i-mute'), '等待这台电脑报到…')))
      if (st[1] === 'done') {
        s2kids.push(h('ul', { class: 'checks' },
          h('li', null, icon('i-ok', 'i-ok'), j.hostname ? `电脑已报到（${j.hostname}）` : '电脑已报到'),
          h('li', null, icon(j.has_zfs ? 'i-ok' : 'i-empty', j.has_zfs ? 'i-ok' : 'i-mute'),
            j.has_zfs ? '检测到 ZFS：安装本机快照，并加入保险库' : '没有 ZFS：只加入保险库')))
      }
    } else if (j) {
      s2kids.push(h('div', { class: 'mute' }, '命令只在生成时显示一次。要再看，请重新开始。'))
    }
    if (j && st[1] === 'bad') s2kids.push(h('div', { class: 'err' }, j.state === 'expired' ? '加入码已过期。' : (j.error || '失败')), restart())
    const s2 = step(1, '在这台电脑的终端里运行一次', ...s2kids)

    // 3 核对主机指纹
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

    // 4 登记并写入只读授权
    const s4kids = []
    if (j && st[3] === 'now') {
      s4kids.push(h('ul', { class: 'checks' },
        h('li', null, icon(j.state === 'queued' ? 'i-wait' : 'i-ok', j.state === 'queued' ? 'i-mute' : 'i-ok'), j.state === 'queued' ? 'PVE 正在登记这台电脑…' : 'PVE 已登记'),
        j.state === 'ready' ? h('li', null, icon('i-wait', 'i-mute'), '等待电脑上的命令写入只读拉取授权…') : null))
    }
    if (j && st[3] === 'bad') s4kids.push(h('div', { class: 'err' }, j.state === 'expired' ? '加入码已过期。' : (j.error || '登记失败')), restart())
    if (j && j.state === 'done') {
      s4kids.push(h('ul', { class: 'checks' },
        h('li', null, icon('i-ok', 'i-ok'), '已写入只读拉取授权（只允许 PVE 的同步容器读取）'),
        h('li', null, icon('i-ok', 'i-ok'), '卸载时在这台电脑上运行：')), cmdBox(j.uninstall || 'sudo python3 /usr/local/lib/snapshot-ui/vault-uninstall.py'),
      h('div', { class: 'acts' }, btn('pri', 'i-folder', '选择要备份的文件夹', async () => {
        const name = j.name
        S.join = null
        wizardClose()
        await refresh()
        const src = source(name)
        if (src && src.root) addDirDialog(name)
        else toast('第一轮同步完成后，就可以给这台电脑加入文件夹')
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
    shell()
    await refresh()
    renderWork()
    if (!S.sel && window.matchMedia('(min-width: 761px)').matches) {
      const first = S.sources.find((s) => s.dirs.length)
      if (first) select(first.name, first.dirs[0].path)
    }
    clearInterval(pollTimer)
    pollTimer = setInterval(() => { if (!loginShown && !document.hidden) refresh() }, 30000)
  }
  start()
})()
