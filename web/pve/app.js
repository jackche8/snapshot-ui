// 备份保险库（第二版第一期 · 模板 D）页面协调层：
// 负责状态管理、路由（页签/目录/文件/时间点）、请求与异步并发规则、弹窗协调。
// 展示组件只接收数据与回调（ui-chrome / ui-browse / ui-scope / ui-dialogs）。

import {
  LOCAL_ERRORS,
  backupItemsFromUnits,
  baseName,
  canonSel,
  changeLists,
  cloneSel,
  containerAlert,
  isUnder,
  joinPath,
  parentPath,
  pcRoot,
  relOf,
  sameSel,
  selDiff,
  toSec,
  toggleSel,
} from './logic.js'
import { AsyncGuard, OrderedGate, createApiClient } from './api.js'
import { byKey, copyText, createDialogHost, createToastHost, fixIndeterminate } from './dom.js'
import { AlertBar, LoginView, ShellLayout, StatusBar, TopBar } from './ui-chrome.js'
import { BrowseMiddle, DirectoryTree, FileVersionsPanel, HistoryPanel } from './ui-browse.js'
import { ScopeDirs, ScopeRulesPanel, ScopeSaveBar, ScopeTreePanel } from './ui-scope.js'
import {
  openAddPcWizard,
  openConfirmSaveDialog,
  openConflictDialog,
  openOfflineRefusedDialog,
  openPasswordDialog,
  openRemoveDialog,
  openRestoreDialog,
  openSwitchGuardDialog,
} from './ui-dialogs.js'

const POLL_MS = 30000

const appEl = document.getElementById('app')
const layerEl = document.getElementById('layer')
const toastEl = document.getElementById('toast')

const toast = createToastHost(toastEl)
const dialogs = createDialogHost(layerEl, appEl)
const ovGate = new OrderedGate()
const guard = new AsyncGuard()

const S = {
  // 登录
  started: false,
  loginShown: false,
  passwordSet: true,
  loginSubmitting: false,
  loginError: '',

  // 总览与当前电脑
  computers: [],
  retention: '', // 保留规则（总览的 retention，宿主机程序里写死的那一条），原样显示
  overviewLoading: false,
  serverNow: null,
  seenAt: 0,
  pc: null,
  root: null,
  tab: 'browse', // 'browse' | 'scope'
  menu: null, // null | 'pc'（切换电脑） | 'more'（当前电脑的「⋯」）
  mview: 'list', // 手机端浏览页：'list'（文件列表） | 'recs'（更改记录 / 文件详情）

  // 共享数据与异步保存状态机
  sel: null,
  selError: null,
  draft: null,
  reading: false,
  freeze: null,
  moved: null,
  submitted: new Map(), // pc -> { root, base, sel, id }
  sensitive: new Set(), // `${pc}\n${path}`
  snaps: [],
  snapsError: null,
  backupSending: false,
  join: null,
  fixJoin: null, // 「修复」用的加入进度，和「添加电脑」分开
  removing: new Set(), // 已提交移除的电脑：总览里消失时是预期的，不报错

  // 浏览页状态
  browseCwd: '',
  browseExp: new Set(),
  browseSelectedSnap: null,
  browseAtTime: false,
  browseFile: null,
  browseFileSnap: null,
  browsePreview: null,
  browseVersions: null,
  browseLists: new Map(), // `${pc}\n${snap}\n${path}` -> { stamp, entries, total, tooMany, loading, error }
  browseHistory: new Map(), // `${pc}\n${path}` -> { path, rounds, scanned, hasMore, nextBefore, loading, loadingMore, error }

  // 备份范围页状态
  scopeCwd: null,
  scopeLive: true,
  scopeLists: new Map(), // `${pc}\n${live ? 'live' : snap}\n${path}` -> { stamp, live, entries, next, total, tooMany, histPartial, loading, more, error }
}

let pollTimer = null
let overviewInFlight = false

const api = createApiClient({
  onUnauthorized: () => showLogin(true),
})

// ---------- 辅助查询 ----------

const nowSec = () => (S.serverNow == null ? Date.now() / 1000 : S.serverNow + (Date.now() / 1000 - S.seenAt))
const comp = (name = S.pc) => S.computers.find((c) => c.name === name) || null
const baseRev = () => (S.sel ? S.sel.revision : null)
const appliedRev = () => {
  const c = comp()
  return c && c.selection ? c.selection.applied_revision : null
}
const savedSel = () => (S.sel ? S.sel.selection : { units: [] })
const draftSel = () => S.draft || savedSel()
const editable = () => !!(S.sel && S.draft)
const busyText = () => (S.freeze ? '正在保存勾选，请稍等' : S.reading ? '正在读取勾选，请稍等' : '')
const isOffline = () => {
  const c = comp()
  return !!c && !c.online
}
const dirty = () => editable() && !sameSel(savedSel(), S.draft)
const pendingDiff = () => (dirty() ? selDiff(savedSel(), S.draft) : [])
const sensKey = (pc, path) => `${pc}\n${path}`
const isSensitive = (path) => S.sensitive.has(sensKey(S.pc, path))
const latestSnap = () => (S.snaps.length ? S.snaps[0].name : null)
const activeBrowseSnap = () => (S.browseAtTime && S.browseSelectedSnap ? S.browseSelectedSnap : latestSnap())
const backupItems = () => backupItemsFromUnits(savedSel().units || [])

const submittedNow = (sub) => !!(S.sel && S.sel.revision === sub.base && S.draft && sameSel(S.draft, sub.sel))
const submitted = () => {
  const sub = S.submitted.get(S.pc)
  return sub && sub.id && sub.root === S.root && submittedNow(sub) ? sub : null
}
const baseMoved = () => !!(S.moved && S.sel && S.moved.rev > S.sel.revision)

const scopeKey = (path, live = S.scopeLive, snap = latestSnap()) => `${S.pc}\n${live ? 'live' : snap || ''}\n${path}`
const freshScope = (L) => !!L && L.stamp.root === S.root && L.stamp.rev === baseRev() && L.stamp.applied === appliedRev()
const scopeListOf = (path) => {
  const L = S.scopeLists.get(scopeKey(path))
  return freshScope(L) ? L : null
}

const browseKey = (path, snap = activeBrowseSnap()) => `${S.pc}\n${snap || ''}\n${path}`
const browseListOf = (path, snap = activeBrowseSnap()) => {
  if (!snap) return null
  const L = S.browseLists.get(browseKey(path, snap))
  return L && L.stamp.root === S.root && L.stamp.applied === appliedRev() ? L : null
}
const browseEntryAt = (path) => {
  const L = browseListOf(parentPath(path))
  return L && L.entries ? L.entries.find((e) => e.name === baseName(path)) || null : null
}
const browseHistoryKey = (path) => `${S.pc}\n${path}`
const browseHistoryOf = (path) => (path ? S.browseHistory.get(browseHistoryKey(path)) || null : null)

const ticket = (target = null) => guard.ticket(S.pc, target, { root: S.root, rev: baseRev(), applied: appliedRev() })
const current = (t) => guard.isCurrent(t, S.pc)

// ---------- 总览与异步保存状态机（沿用既有全部竞态规则） ----------

function applyOverview(data) {
  const prevApplied = appliedRev()
  S.computers = data.computers || []
  S.retention = data.retention || ''
  S.serverNow = toSec(data.now)
  S.seenAt = Date.now() / 1000
  const c = comp()

  if (S.pc && !c) {
    const gone = S.pc
    const hadFreeze = !!S.freeze
    const nextPc = S.computers.length ? S.computers[0].name : null
    const removed = S.removing.delete(gone)
    openPc(nextPc, { why: removed ? `未保存：${gone} 已移除` : `未保存：PVE 上已经没有 ${gone} 这台电脑` })
    if (removed) toast(`${gone} 已移除，历史已封存为只读`)
    else if (!hadFreeze) toast(`PVE 上已经没有 ${gone} 这台电脑`, true)
    return
  }
  if (c && pcRoot(c) !== S.root) {
    openPc(c.name, { mview: S.mview, why: '未保存：PVE 上这台电脑的根目录变了，页面已经重新读取' })
    return
  }
  if (!S.pc && S.computers.length) {
    openPc(S.computers[0].name)
    return
  }
  if (c && !c.online && S.scopeLive) {
    goScopeOffline('电脑离线，已切到最近的时间点')
  } else if (c && c.online && !S.scopeLive) {
    S.scopeLive = true
    toast(`${c.name} 已上线，已切回实时目录`)
    if (S.tab === 'scope' && S.scopeCwd) loadScopeDir(S.scopeCwd, { force: true })
  }
  if (c) {
    noteBase(c)
    if (appliedRev() !== prevApplied) {
      refreshScope()
      refreshBrowse()
    }
    settle(false)
  }
  render()
}

async function loadOverview({ quiet = false, skipIfInFlight = false } = {}) {
  if (skipIfInFlight && overviewInFlight) return
  overviewInFlight = true
  const n = ovGate.next()
  if (!S.computers.length) {
    S.overviewLoading = true
    render()
  }
  try {
    const data = await api.getOverview()
    if (!ovGate.accept(n)) return
    S.overviewLoading = false
    applyOverview(data)
  } catch (e) {
    if (!ovGate.isFresh(n)) return
    S.overviewLoading = false
    render()
    if (quiet) throw e
    if (e.status !== 401) toast(e.message, true)
  } finally {
    overviewInFlight = false
  }
}

async function readSelection(why) {
  if (S.reading) return
  const t = ticket()
  S.reading = true
  render()
  let data
  try {
    data = await api.getSelection(t.pc)
  } catch (e) {
    if (!current(t)) return
    S.reading = false
    if (e.status !== 401) {
      if (S.sel) toast(`读不到勾选：${e.message}`, true)
      else S.selError = e.message
    }
    render()
    return
  }
  if (!current(t)) return
  S.reading = false
  const before = S.sel
  let sub = S.submitted.get(t.pc) || null
  if (sub && sub.root !== t.root) {
    S.submitted.delete(t.pc)
    sub = null
    toast('这台电脑的根目录变了，之前提交的勾选不再等待确认，页面按 PVE 上现在的勾选显示')
  }
  S.sel = data
  S.selError = null
  if (sub && data.revision === sub.base) {
    S.draft = cloneSel(sub.sel)
  } else {
    S.draft = cloneSel(data.selection)
    if (sub) {
      S.submitted.delete(t.pc)
      toast(sameSel(data.selection, sub.sel) ? '已保存' : 'PVE 上的勾选和提交的不一样，页面按 PVE 上的显示')
    } else if (why === 'follow') {
      toast('PVE 上的勾选已更新，页面已经重新读取')
    }
  }
  if (before && before.revision !== data.revision) {
    refreshScope()
    if (why !== 'follow') loadOverview()
  }
  const c = comp()
  if (c) noteBase(c)
  render()
  if (why !== 'settled') settle(why === 'recheck')
}

async function settle(manual) {
  const sub = submitted()
  if (!sub || S.reading) return
  const t = ticket()
  let res = null
  let err = null
  try {
    res = await api.getSelectionResult(sub.id)
  } catch (e) {
    err = e
  }
  if (!current(t) || submitted() !== sub || S.reading) return
  if (err) {
    if (manual && err.status !== 401) toast(`问不到这次提交的结果：${err.message}`, true)
    return
  }
  if (res.state === 'pending') {
    if (manual) toast('PVE 还没有处理完，请稍后再刷新')
    return
  }
  if (res.state === 'saved') {
    readSelection('settled')
    return
  }
  S.submitted.delete(t.pc)
  render()
  if (res.state === 'refused') saveRefused(res.refused)
  else toast('未保存：PVE 上没有这次提交的记录，请核对勾选后重新保存', true)
}

function noteBase(c) {
  const rev = c && c.selection ? c.selection.revision : null
  if (!S.sel || rev == null || rev <= S.sel.revision) S.moved = null
  else if (!S.moved || S.moved.rev !== rev) S.moved = { rev, tried: false }
  followBase()
}

function followBase() {
  if (!baseMoved() || S.moved.tried || S.reading || S.freeze || (dirty() && !submitted())) return
  S.moved.tried = true
  readSelection('follow')
}

async function loadSnaps() {
  const t = ticket()
  try {
    const data = await api.getSnapshots(t.pc)
    if (current(t)) {
      S.snaps = data.snapshots || []
      S.snapsError = null
    }
  } catch (e) {
    if (current(t) && e.status !== 401) {
      S.snaps = []
      S.snapsError = e
    }
  }
}

async function retrySnaps() {
  const t = ticket()
  S.snapsError = null
  render()
  await loadSnaps()
  if (!current(t)) return
  if (!S.snapsError && S.snaps.length) {
    if (S.tab === 'browse' && S.browseCwd) {
      loadBrowseDir(S.browseCwd)
      loadBrowseHistory(S.browseCwd, { force: true })
    }
    if (S.tab === 'scope' && !S.scopeLive && S.scopeCwd) loadScopeDir(S.scopeCwd)
  }
  render()
}

// ---------- 电脑切换与页签切换 ----------

function selectPc(name) {
  S.menu = null
  if (name === S.pc && S.sel) {
    S.mview = 'list'
    render()
    return
  }
  if (S.freeze) {
    toast('正在保存勾选，请稍等', true)
    render()
    return
  }
  if (name !== S.pc && dirty() && !submitted()) {
    openSwitchGuardDialog({
      dialogs,
      fromPc: S.pc,
      toPc: name,
      count: pendingDiff().length,
      onDiscard: () => openPc(name),
    })
    render()
    return
  }
  openPc(name)
}

async function openPc(name, { mview = 'list', why = null } = {}) {
  dropSave(why)
  S.pc = name
  guard.bumpGen()
  const c = comp()
  const root = pcRoot(c)
  S.root = root
  S.mview = mview
  S.sel = null
  S.selError = null
  S.draft = null
  S.reading = false
  S.moved = null
  S.snaps = []
  S.snapsError = null

  S.browseCwd = ''
  S.browseExp = new Set()
  S.browseSelectedSnap = null
  S.browseAtTime = false
  S.browseFile = null
  S.browseFileSnap = null
  S.browsePreview = null
  S.browseVersions = null
  S.browseLists.clear()
  S.browseHistory.clear()

  S.scopeCwd = root
  S.scopeLive = !!(c && c.online)
  S.scopeLists.clear()

  const t = ticket()
  if (!c || !root) {
    render()
    return
  }
  render()
  await Promise.all([readSelection('open'), loadSnaps()])
  if (!current(t)) return
  if (S.tab === 'scope' && S.scopeCwd) loadScopeDir(S.scopeCwd)
  else render()
}

function switchTab(nextTab) {
  if (S.tab === nextTab) return
  S.tab = nextTab
  S.menu = null
  S.mview = 'list'
  render()
  if (nextTab === 'scope' && S.root) {
    if (!S.scopeCwd) S.scopeCwd = S.root
    if (!scopeListOf(S.scopeCwd)) loadScopeDir(S.scopeCwd)
  } else if (nextTab === 'browse' && S.browseCwd) {
    if (!browseListOf(S.browseCwd)) loadBrowseDir(S.browseCwd)
    if (!browseHistoryOf(S.browseCwd)) loadBrowseHistory(S.browseCwd)
  }
}

// ---------- 浏览页（目录树、文件列表、更改记录、文件版本+预览、恢复命令） ----------

function closeBrowseFile() {
  S.browseFile = null
  S.browseFileSnap = null
  S.browsePreview = null
  S.browseVersions = null
  if (S.mview === 'recs') S.mview = 'list'
}

function openBrowseDir(path) {
  S.browseCwd = path || ''
  closeBrowseFile()
  S.mview = 'list'
  S.browseSelectedSnap = S.browseAtTime ? S.browseSelectedSnap : null
  if (S.browseCwd) {
    const items = backupItems()
    const item = items.find((it) => isUnder(S.browseCwd, it.path))
    const stop = item ? item.path : S.root || '/'
    for (let p = S.browseCwd; ; p = parentPath(p)) {
      S.browseExp.add(p)
      if (p === stop || p === '/') break
    }
    loadBrowseDir(S.browseCwd)
    loadBrowseHistory(S.browseCwd)
  }
  render()
}

function toggleBrowseExpand(path) {
  if (S.browseExp.has(path)) {
    S.browseExp.delete(path)
    render()
    return
  }
  S.browseExp.add(path)
  if (!browseListOf(path)) loadBrowseDir(path)
  else render()
}

function refreshBrowse() {
  if (S.tab !== 'browse' || !S.root || !S.browseCwd) return
  if (!browseListOf(S.browseCwd)) loadBrowseDir(S.browseCwd)
}

async function loadBrowseDir(path, { force = false } = {}) {
  const c = comp()
  const snap = activeBrowseSnap()
  if (!c || !path || !snap) {
    render()
    return
  }
  const key = browseKey(path, snap)
  const existing = browseListOf(path, snap)
  if (!force && existing && (existing.entries || existing.loading)) {
    render()
    return
  }
  const t = ticket(`browse-ls:${key}`)
  const stamp = { root: t.root, applied: t.applied }
  S.browseLists.set(key, { entries: existing && existing.entries ? existing.entries : null, stamp, loading: true, error: null })
  render()
  let next
  try {
    const data = await api.historyLs(c.name, snap, path)
    for (const e of data.entries || []) {
      if (e.sensitive) S.sensitive.add(sensKey(c.name, joinPath(path, e.name)))
    }
    next = { entries: data.entries || [], total: (data.entries || []).length, tooMany: !!data.truncated, error: null }
  } catch (e) {
    if (e.status === 401 || !current(t)) return
    next = { entries: null, error: e }
  }
  if (!current(t)) return
  S.browseLists.set(key, { ...next, stamp, loading: false })
  render()
}

async function loadBrowseHistory(path, { more = false, force = false } = {}) {
  const c = comp()
  if (!c || !path || !S.snaps.length) return
  const key = browseHistoryKey(path)
  const old = S.browseHistory.get(key)
  if (!more && !force && old && (old.rounds || old.loading)) {
    if (!S.browseAtTime && !S.browseSelectedSnap && old.rounds && old.rounds.length) {
      S.browseSelectedSnap = old.rounds[0].snap
      render()
    }
    return
  }
  if (more && (!old || !old.hasMore || !old.nextBefore || old.loadingMore)) return

  // 每个文件夹各自的票据：切到别的文件夹不作废这一个，回答照样存进它自己的缓存（review p1 B5）
  const t = ticket('browse-hist:' + key)
  const before = more ? old.nextBefore : undefined
  S.browseHistory.set(
    key,
    more
      ? { ...old, loadingMore: true, error: null }
      : { path, rounds: null, scanned: 0, hasMore: false, nextBefore: null, loading: true, loadingMore: false, error: null },
  )
  render()

  try {
    const data = await api.getHistory(c.name, path, before)
    if (!current(t)) return
    const rounds = more && old && old.rounds ? old.rounds.concat(data.rounds || []) : data.rounds || []
    S.browseHistory.set(key, {
      path: data.path || path,
      rounds,
      scanned: (more && old ? old.scanned : 0) + (data.scanned || 0),
      hasMore: !!data.has_more,
      nextBefore: data.next_before || null,
      loading: false,
      loadingMore: false,
      error: null,
    })
    if (!more && S.browseCwd === path && !S.browseAtTime && !S.browseSelectedSnap && rounds.length) {
      S.browseSelectedSnap = rounds[0].snap
    }
  } catch (e) {
    if (e.status === 401 || !current(t)) return
    if (more && old) {
      S.browseHistory.set(key, { ...old, loadingMore: false })
      if (S.browseCwd === path) toast(`加载更早记录失败：${e.message}`, true)
    } else {
      S.browseHistory.set(key, { path, rounds: null, scanned: 0, hasMore: false, nextBefore: null, loading: false, loadingMore: false, error: e })
    }
  }
  render()
}

function browseFileView() {
  return { pc: S.pc, gen: guard.gen, path: S.browseFile, snap: S.browseFileSnap }
}
const sameFileView = (a, b) => a.pc === b.pc && a.gen === b.gen && a.path === b.path && a.snap === b.snap

async function openBrowseFile(path, { keepVersions = false, snapOverride = null } = {}) {
  const c = comp()
  const snap = snapOverride || activeBrowseSnap()
  if (!c || !snap) return
  S.browseFile = path
  S.browseFileSnap = snap
  S.browsePreview = null
  if (!keepVersions) S.browseVersions = null
  S.mview = 'recs'

  const asked = browseFileView()
  const t = ticket('browse-preview')
  const same = () => current(t) && sameFileView(asked, browseFileView())

  if (isSensitive(path)) {
    const e = browseEntryAt(path)
    S.browsePreview = { kind: 'sensitive', size: e ? e.size : null, mtime: e ? e.mtime : null }
    render()
    return
  }
  render()
  try {
    const data = await api.historyPreview(c.name, asked.snap, path)
    if (data.kind === 'sensitive') S.sensitive.add(sensKey(c.name, path))
    if (same()) {
      S.browsePreview = data
      if (data.kind !== 'sensitive' && !keepVersions) loadBrowseVersions()
    }
  } catch (e) {
    if (e.status === 401 || !same()) return
    S.browsePreview = { error: e }
  }
  render()
}

async function loadBrowseVersions() {
  const c = comp()
  const asked = browseFileView()
  if (!c || !asked.path) return
  const t = ticket('browse-versions')
  const same = () => current(t) && asked.pc === S.pc && asked.gen === guard.gen && asked.path === S.browseFile
  S.browseVersions = null
  render()
  try {
    const data = await api.getVersions(c.name, asked.path)
    if (same()) S.browseVersions = data.versions || []
  } catch (e) {
    if (e.status === 401 || !same()) return
    S.browseVersions = { error: e }
  }
  render()
}

function setBrowseAtTime(on) {
  const want = !!on
  if (want && !S.browseSelectedSnap) S.browseSelectedSnap = latestSnap()
  if (S.browseAtTime === want) return
  S.browseAtTime = want
  if (S.browseCwd) loadBrowseDir(S.browseCwd)
  if (S.browseFile) openBrowseFile(S.browseFile, { keepVersions: true })
  else render()
}

function viewAtRound(snapName) {
  S.browseSelectedSnap = snapName
  S.browseAtTime = true
  S.mview = 'list'
  if (S.browseCwd) loadBrowseDir(S.browseCwd)
  if (S.browseFile) openBrowseFile(S.browseFile, { keepVersions: true })
  else render()
}

function toggleRound(snapName) {
  if (S.browseSelectedSnap === snapName) {
    S.browseSelectedSnap = null
    if (S.browseAtTime) {
      S.browseAtTime = false
      if (S.browseCwd) loadBrowseDir(S.browseCwd)
      if (S.browseFile) openBrowseFile(S.browseFile, { keepVersions: true })
      else render()
      return
    }
    render()
    return
  }
  S.browseSelectedSnap = snapName
  if (S.browseAtTime) {
    if (S.browseCwd) loadBrowseDir(S.browseCwd)
    if (S.browseFile) openBrowseFile(S.browseFile, { keepVersions: true })
    else render()
    return
  }
  render()
}

function selectFileVersion(snapName) {
  if (S.browseFile) openBrowseFile(S.browseFile, { keepVersions: true, snapOverride: snapName })
}

function openRestore(path, isDir, snapName, backKey) {
  const c = comp()
  const snap = snapName || activeBrowseSnap()
  if (!c || !path || !snap) return
  const snapObj = S.snaps.find((s) => s.name === snap) || { name: snap }
  openRestoreDialog({
    dialogs,
    pcName: c.name,
    isDir,
    path,
    snapObj,
    nowSec,
    requestCommand: () => api.postRestoreCommand(c.name, snap, path),
    onCopy: doCopy,
    backKey,
  })
}

// ---------- 备份范围页（实时/离线目录树、勾选、试算与保存） ----------

function goScopeOffline(why) {
  S.scopeLive = false
  if (why) toast(why)
  if (S.tab === 'scope' && S.scopeCwd) loadScopeDir(S.scopeCwd)
  else render()
}

function refreshScope() {
  if (S.tab !== 'scope' || !S.root || !S.scopeCwd) return
  if (!scopeListOf(S.scopeCwd)) loadScopeDir(S.scopeCwd)
}

function openScopeDir(path) {
  S.scopeCwd = path
  loadScopeDir(path, { force: true })
}

async function loadScopeDir(path, { more = false, force = false } = {}) {
  const c = comp()
  const snap = latestSnap()
  if (!c || !path || (!S.scopeLive && !snap)) {
    render()
    return
  }
  const live = S.scopeLive
  const key = scopeKey(path, live, snap)
  const old = scopeListOf(path)
  if (!more && !force && old && (old.entries || old.loading)) {
    render()
    return
  }
  if (!old) more = false
  const t = ticket(`scope-ls:${key}`)
  const stamp = { root: t.root, rev: t.rev, applied: t.applied }
  S.scopeLists.set(key, { ...(old && !old.error ? old : { entries: null }), stamp, loading: !more, more: !!more, error: null })
  render()

  let next
  try {
    if (live) {
      const data = await api.liveLs(c.name, relOf(S.root, path), more ? old.next : undefined)
      for (const e of data.entries || []) {
        if (e.sensitive) S.sensitive.add(sensKey(c.name, joinPath(path, e.name)))
      }
      next = {
        live: true,
        entries: (more && old.entries ? old.entries : []).concat(data.entries || []),
        next: data.next_cursor,
        total: data.total,
        tooMany: !!data.too_many,
        histPartial: !!(more && old.histPartial) || data.history_complete !== true,
      }
    } else {
      const data = await api.historyLs(c.name, snap, path)
      for (const e of data.entries || []) {
        if (e.sensitive) S.sensitive.add(sensKey(c.name, joinPath(path, e.name)))
      }
      next = { entries: data.entries || [], next: null, total: (data.entries || []).length, tooMany: !!data.truncated }
    }
  } catch (e) {
    if (e.status === 401 || !current(t)) return
    if (live && e.code === 'offline') {
      c.online = false
      S.scopeLists.delete(key)
      goScopeOffline('电脑离线，已切到最近的时间点')
      return
    }
    next = { entries: null, error: e }
  }
  if (!current(t)) return
  S.scopeLists.set(key, { ...next, stamp, loading: false, more: false })
  render()
}

function toggleScope(path, isDir, on) {
  if (!editable() || busyText()) return
  const r = toggleSel(S.draft, S.root, path, isDir, on)
  if (r.error) {
    toast(r.message || LOCAL_ERRORS[r.error] || r.error, true)
    render()
    return
  }
  if (!S.scopeLive && isOffline() && on) {
    toast('电脑离线，暂时只能取消勾选', true)
    render()
    return
  }
  S.draft = r.sel
  followBase()
  render()
}

function undoScope() {
  if (busyText()) return
  S.draft = cloneSel(savedSel())
  followBase()
  render()
}

const alive = (flow) => S.freeze === flow && current(flow.t)
const widens = (flow) => !!flow.dry && flow.dry.res.widens !== false
const flowLists = (flow) => changeLists(flow.rows, flow.dry && flow.dry.res)

async function dryRun(flow) {
  const body = { ...flow.body, dry_run: true }
  const res = await api.postSelection(body)
  flow.dry = { body: JSON.stringify(body), res }
  return res
}

function dropSave(why) {
  const flow = S.freeze
  if (!flow) return
  S.freeze = null
  if (flow.close) flow.close()
  if (!flow.posted && why) toast(why, true)
}

async function submitCheck(flow) {
  if (!flow.dry || flow.dry.body !== JSON.stringify({ ...flow.body, dry_run: true })) {
    return () => toast('未保存：要提交的勾选和最后一次试算的不一样，请重新保存', true)
  }
  try {
    await loadOverview({ quiet: true })
  } catch (e) {
    return e.status === 401 ? () => {} : () => toast(`未保存：读不到电脑现在的状态（${e.message}），请稍后再试`, true)
  }
  const pc = comp()
  if (pc && !pc.online && widens(flow)) return () => openOfflineRefused('电脑已经离线，这次改动暂时不能保存', flow)
  return null
}

function openOfflineRefused(title, flow) {
  openOfflineRefusedDialog({
    dialogs,
    title,
    lists: flowLists(flow),
    onUndo: undoScope,
  })
}

function saveRefused(e) {
  if (e.code === 'conflict') {
    openConflictDialog({
      dialogs,
      message: e.message,
      onReload: () => readSelection('reload'),
    })
    return
  }
  toast(`未保存：${e.message}`, true)
}

async function saveScope() {
  const c = comp()
  if (!c || !dirty() || busyText() || submitted()) return
  const flow = (S.freeze = {
    t: ticket(),
    saved: cloneSel(savedSel()),
    rows: selDiff(savedSel(), S.draft),
    body: { source: c.name, base_revision: S.sel.revision, selection: canonSel(S.draft) },
  })
  render()

  let dry
  try {
    dry = await dryRun(flow)
    if (!alive(flow)) return
    const got = canonSel(dry.selection)
    if (!sameSel(got, flow.body.selection)) {
      if (sameSel(got, flow.saved)) {
        S.freeze = null
        S.draft = cloneSel(flow.saved)
        render()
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
    S.freeze = null
    render()
    if (e.status !== 401) saveRefused(e)
    return
  }

  if (isOffline() && widens(flow)) {
    S.freeze = null
    render()
    openOfflineRefused('电脑离线，这次改动暂时不能保存', flow)
    return
  }
  const L = flowLists(flow)
  if (flow.tidied || (dry.notices || []).length || widens(flow) || L.ops.length || L.places.some((r) => !flow.rows.includes(r))) {
    const dlg = openConfirmSaveDialog({
      dialogs,
      retention: S.retention,
      flow,
      lists: L,
      notices: dry.notices || [],
      onConfirm: () => doSave(c, flow),
      onCancel: () => {
        if (S.freeze === flow) {
          S.freeze = null
          render()
        }
      },
    })
    flow.close = () => dlg.close()
  } else {
    doSave(c, flow)
  }
}

async function doSave(c, flow) {
  if (!alive(flow)) return
  flow.sending = true
  render()
  const refused = await submitCheck(flow)
  if (!alive(flow)) return
  if (refused) {
    S.freeze = null
    render()
    refused()
    return
  }
  flow.posted = true
  try {
    const res = await api.postSelection(flow.body)
    const sel = canonSel(res.selection)
    if (alive(flow)) {
      S.sel = { ...S.sel, revision: res.revision, selection: sel }
      S.draft = cloneSel(sel)
      S.submitted.delete(c.name)
      refreshScope()
    }
    toast(
      sameSel(sel, flow.body.selection)
        ? '已保存，下一次成功备份时生效'
        : '已保存，下一次成功备份时生效。PVE 整理后的勾选和提交的不完全一样，页面按 PVE 保存的显示',
    )
    loadOverview()
  } catch (e) {
    const sent = canonSel(flow.body.selection)
    if (e.code === 'accepted_pending') {
      if (alive(flow)) {
        S.submitted.set(c.name, { root: flow.t.root, base: flow.body.base_revision, sel: sent, id: e.requestId })
        S.draft = cloneSel(sent)
      }
      toast(e.message)
      loadOverview()
    } else if (e.status === 0) {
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
      if (alive(flow)) saveRefused(e)
      else toast(`未保存：${e.message}`, true)
    }
  } finally {
    if (S.freeze === flow) {
      S.freeze = null
      render()
    }
  }
}

// ---------- 立即备份、添加电脑、复制 ----------

async function backupNow() {
  const c = comp()
  if (!c || S.backupSending) return
  const name = c.name
  S.backupSending = true
  render()
  try {
    const res = await api.postBackupNow(name)
    toast(`${name}：${res.note || '已请求备份'}`)
    loadOverview()
  } catch (e) {
    if (e.status !== 401) toast(`${name}：${e.message}`, e.code !== 'accepted_pending')
  } finally {
    S.backupSending = false
    render()
  }
}

function openAddPc(backKey) {
  S.menu = null
  render()
  openAddPcWizard({
    dialogs,
    api,
    getJoin: () => S.join,
    setJoin: (v) => {
      S.join = v
    },
    getComputers: () => S.computers,
    nowSec,
    onCopy: doCopy,
    onRefreshOverview: () => loadOverview(),
    onOpenComputer: (nm) => {
      S.tab = 'scope'
      openPc(nm)
    },
    onToast: (msg, bad) => toast(msg, bad),
    backKey,
  })
}

// 修复：复用加入向导，按这台电脑原来的名字、根目录和端口生成一次性命令
function openFix(backKey) {
  const c = comp()
  if (!c) return
  S.menu = null
  render()
  const j = S.fixJoin
  if (!(j && j.name === c.name && ['new', 'hello', 'queued', 'ready'].includes(j.state))) S.fixJoin = null
  openAddPcWizard({
    dialogs,
    api,
    getJoin: () => S.fixJoin,
    setJoin: (v) => {
      S.fixJoin = v
    },
    getComputers: () => S.computers,
    nowSec,
    onCopy: doCopy,
    onRefreshOverview: () => loadOverview(),
    onOpenComputer: openPc,
    onToast: (msg, bad) => toast(msg, bad),
    backKey,
    // 总览不给电脑地址：host 为 null，PVE 按电脑报到时的地址自动识别
    fix: { name: c.name, root: pcRoot(c), host: null, port: c.port },
  })
}

function openRemove(backKey) {
  const c = comp()
  if (!c) return
  S.menu = null
  render()
  openRemoveDialog({
    dialogs,
    api,
    pcName: c.name,
    snapsCount: S.snaps.length,
    nowSec,
    onCopy: doCopy,
    onSubmitted: (nm) => S.removing.add(nm),
    onFailed: (nm) => S.removing.delete(nm),
    onRemoved: () => loadOverview(),
    backKey,
  })
}

function openSettings() {
  S.menu = null
  render()
  openPasswordDialog({ dialogs, api, backKey: 'top:settings' })
}

async function doCopy(text) {
  const ok = await copyText(text)
  toast(ok ? '已复制' : '浏览器不允许自动复制，请手动选中复制', !ok)
}

// ---------- 登录 / 退出 ----------

function stopPoll() {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

function startPoll() {
  stopPoll()
  pollTimer = setInterval(() => {
    if (S.started) loadOverview({ skipIfInFlight: true })
  }, POLL_MS)
}

function showLogin(passwordSet = true) {
  if (S.loginShown) return
  S.loginShown = true
  S.started = false
  S.passwordSet = passwordSet
  S.loginSubmitting = false
  S.loginError = ''
  S.menu = null
  dropSave()
  dialogs.closeAll()
  stopPoll()
  ovGate.reset()
  guard.bumpGen()
  S.computers = []
  S.pc = null
  S.root = null
  S.sel = null
  S.draft = null
  S.submitted.clear()
  S.sensitive.clear()
  S.browseLists.clear()
  S.browseHistory.clear()
  S.scopeLists.clear()
  render()
  const inp = document.getElementById('login-password')
  if (inp) inp.focus()
}

async function handleLogin(password) {
  if (S.loginSubmitting) return
  S.loginSubmitting = true
  S.loginError = ''
  render()
  try {
    await api.login(password)
    S.loginShown = false
    S.loginSubmitting = false
    start()
  } catch (e) {
    S.loginSubmitting = false
    S.loginError = e.message
    render()
    const inp = document.getElementById('login-password')
    if (inp) {
      inp.focus()
      inp.select()
    }
  }
}

async function handleLogout() {
  try {
    await api.logout()
  } catch (_) {
    // 退出后一律回到登录页
  }
  showLogin(true)
}

async function start() {
  if (S.started) return
  S.started = true
  S.loginShown = false
  render()
  await loadOverview()
  startPoll()
}

// ---------- 渲染 ----------

function render() {
  const focusedKey = document.activeElement && document.activeElement.dataset && !document.activeElement.closest('.dlg') ? document.activeElement.dataset.key : null
  const scrollMap = new Map()
  for (const el of appEl.querySelectorAll('[data-keep]')) scrollMap.set(el.dataset.keep, el.scrollTop)

  if (S.loginShown) {
    appEl.replaceChildren(
      LoginView(
        { passwordSet: S.passwordSet, submitting: S.loginSubmitting, error: S.loginError },
        { onLogin: handleLogin },
      ),
    )
    return
  }

  const c = comp()
  const items = backupItems()
  const now = nowSec()

  const topBar = TopBar(
    {
      computers: S.computers,
      current: c,
      menu: S.menu,
      tab: S.tab,
      backupSending: S.backupSending,
      nowSec: now,
    },
    {
      onToggleMenu: (which) => {
        S.menu = S.menu === which ? null : which
        render()
      },
      onSelectPc: selectPc,
      onOpenAddPc: () => openAddPc('top:pc'),
      onCloseMenu: closeMenu,
      onSwitchTab: switchTab,
      onBackupNow: backupNow,
      onLogout: handleLogout,
      onOpenFix: () => openFix('top:more'),
      onOpenRemove: () => openRemove('top:more'),
      onOpenSettings: openSettings,
    },
  )

  const alertBar = AlertBar({ alert: containerAlert(S.computers) }, { onCopy: doCopy })

  const statusBar = StatusBar(
    {
      loading: S.overviewLoading,
      current: c,
      retention: S.retention,
      backupItems: items,
      snapsCount: S.snaps.length,
      backupSending: S.backupSending,
      nowSec: now,
    },
    { onRetryBackup: backupNow, onOpenFix: () => openFix('status:fix'), onCopy: doCopy },
  )

  let slots = {}
  if (c) {
    if (S.tab === 'scope') {
      const sub = submitted()
      slots = {
        scopeDirs: ScopeDirs(
          { pcName: c.name, root: S.root, units: draftSel().units || [], cwd: S.scopeCwd },
          { onOpenDir: openScopeDir },
        ),
        scopeTree: ScopeTreePanel(
          {
            pcName: c.name,
            root: S.root,
            cwd: S.scopeCwd,
            online: S.scopeLive,
            snaps: S.snaps,
            snapsError: S.snapsError,
            list: S.scopeCwd ? scopeListOf(S.scopeCwd) : null,
            savedSel: savedSel(),
            draftSel: draftSel(),
            editable: editable(),
            busyText: busyText(),
            selError: S.selError,
            baseMoved: baseMoved(),
            dirty: dirty(),
            submitted: !!sub,
            reading: S.reading,
          },
          {
            onOpenDir: openScopeDir,
            onToggleCheck: toggleScope,
            onLoadMore: (p) => loadScopeDir(p, { more: true }),
            onRetryList: (p) => loadScopeDir(p, { force: true }),
            onRetrySnaps: retrySnaps,
            onReloadSelection: () => readSelection('reload'),
          },
        ),
        scopeRules: ScopeRulesPanel({ globals: savedSel().globals || null }),
        scopeSaveBar: ScopeSaveBar(
          {
            current: c,
            retention: S.retention,
            dirty: dirty(),
            pending: pendingDiff(),
            submitted: !!sub,
            busyText: busyText(),
            freezing: S.freeze,
            reading: S.reading,
            baseMoved: baseMoved(),
          },
          {
            onUndo: undoScope,
            onSave: saveScope,
            onRecheck: () => readSelection('recheck'),
          },
        ),
      }
    } else {
      const snap = activeBrowseSnap()
      const treeLists = new Map()
      for (const p of S.browseExp) {
        const L = browseListOf(p, snap)
        if (L) treeLists.set(p, L)
      }
      const hist = S.browseCwd ? browseHistoryOf(S.browseCwd) : null
      const roundsCount = hist && Array.isArray(hist.rounds) ? hist.rounds.length : S.snaps.length
      const curItem = items.find((it) => isUnder(S.browseCwd, it.path))
      const cwdLabel = !S.browseCwd ? '全部' : S.browseCwd === curItem?.path ? curItem.name : baseName(S.browseCwd)

      const fileSnap = S.browseFileSnap || snap
      const browseRight = S.browseFile
        ? FileVersionsPanel(
            {
              pcName: c.name,
              cwdLabel,
              filePath: S.browseFile,
              snap: fileSnap,
              snaps: S.snaps,
              preview: S.browsePreview,
              versions: S.browseVersions,
              fileDownloadUrl: fileSnap ? api.fileUrl(c.name, fileSnap, S.browseFile, false) : null,
              imageInlineUrl: fileSnap ? api.fileUrl(c.name, fileSnap, S.browseFile, true) : null,
              nowSec: now,
            },
            {
              onCloseFile: () => {
                closeBrowseFile()
                render()
              },
              onSelectSnap: selectFileVersion,
              onRestoreFile: (p, s) => openRestore(p, false, s, 'file:restore'),
              onCopyPath: doCopy,
              onRetryVersions: loadBrowseVersions,
            },
          )
        : HistoryPanel(
            {
              items,
              cwd: S.browseCwd,
              snaps: S.snaps,
              history: hist,
              selectedSnap: S.browseSelectedSnap,
              nowSec: now,
            },
            {
              onBackMobile: () => {
                S.mview = 'list'
                render()
              },
              onToggleRound: toggleRound,
              onViewAtRound: viewAtRound,
              onRestoreFolder: (s) => openRestore(S.browseCwd, true, s, 'hist:restore-dir'),
              onRestoreFile: (p, s) => openRestore(p, false, s, 'hist:restore-dir'),
              onLoadMoreHistory: () => loadBrowseHistory(S.browseCwd, { more: true }),
              onRetryHistory: () => loadBrowseHistory(S.browseCwd, { force: true }),
            },
          )

      slots = {
        browseTree: DirectoryTree(
          { pcName: c.name, items, cwd: S.browseCwd, expanded: S.browseExp, lists: treeLists },
          { onOpenDir: openBrowseDir, onToggleExpand: toggleBrowseExpand },
        ),
        browseMid: BrowseMiddle(
          {
            pcName: c.name,
            hasRoot: !!S.root,
            selLoading: S.reading && !S.sel,
            items,
            cwd: S.browseCwd,
            snaps: S.snaps,
            snapsError: S.snapsError,
            selectedSnap: S.browseSelectedSnap,
            atTime: S.browseAtTime,
            activeFile: S.browseFile,
            list: S.browseCwd ? browseListOf(S.browseCwd, snap) : null,
            roundsCount,
            nowSec: now,
          },
          {
            onOpenDir: openBrowseDir,
            onOpenFile: (p) => openBrowseFile(p),
            onSetAtTime: setBrowseAtTime,
            onOpenMobileHistory: () => {
              S.mview = 'recs'
              render()
            },
            onCopyPath: doCopy,
            onRetryList: (p) => loadBrowseDir(p, { force: true }),
            onRetrySnaps: retrySnaps,
            onGoScope: () => switchTab('scope'),
          },
        ),
        browseRight,
        browseRightLabel: S.browseFile ? '文件版本与预览' : '更改记录',
      }
    }
  }

  const shell = ShellLayout(
    {
      tab: S.tab,
      mview: S.mview,
      hasPcs: S.overviewLoading || S.computers.length > 0,
      topBar,
      alertBar,
      statusBar,
      slots,
    },
    { onOpenAddPc: () => openAddPc('empty:addpc') },
  )

  appEl.replaceChildren(shell)
  fixIndeterminate(appEl)

  for (const el of appEl.querySelectorAll('[data-keep]')) {
    const saved = scrollMap.get(el.dataset.keep)
    if (saved) el.scrollTop = saved
  }
  if (focusedKey && !dialogs.hasOpen()) {
    const el = byKey(appEl, focusedKey)
    if (el) el.focus({ preventScroll: true })
  }
}

// ---------- 全局事件与启动 ----------

// 关菜单后把焦点还给打开它的按钮
function closeMenu() {
  const which = S.menu
  S.menu = null
  render()
  const b = byKey(appEl, which === 'more' ? 'top:more' : 'top:pc')
  if (b) b.focus()
}

document.addEventListener('click', (ev) => {
  if (S.menu && !ev.target.closest('.pcwrap, .morewrap')) {
    S.menu = null
    render()
  }
})

document.addEventListener('keydown', (ev) => {
  if (ev.key === 'Escape' && S.menu && !dialogs.hasOpen()) closeMenu()
})

async function boot() {
  try {
    const sess = await api.getSession()
    if (sess.logged_in) start()
    else showLogin(sess.password_set !== false)
  } catch (e) {
    toast(e.message, true)
    showLogin(true)
  }
}

boot()
