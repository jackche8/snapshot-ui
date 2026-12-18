// 备份保险库（第一期 · 模板 D）请求层与异步并发守卫。
// 严格对接现有 vault_web/contract.py（不请求契约外路由）。

import { apiUrl } from './logic.js'

export const DEFAULT_TIMEOUT_MS = 50000

export class ApiError extends Error {
  constructor(status, code, message, requestId = null) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.code = code
    this.requestId = requestId
  }
}

export class OrderedGate {
  constructor() {
    this.sent = 0
    this.taken = 0
  }

  next() {
    return ++this.sent
  }

  accept(seq) {
    if (seq < this.taken) return false
    this.taken = seq
    return true
  }

  isFresh(seq) {
    return seq >= this.taken
  }

  reset() {
    this.taken = ++this.sent
  }
}

export class AsyncGuard {
  constructor() {
    this.gen = 0
    this.latest = new Map()
  }

  bumpGen() {
    this.gen += 1
    this.latest.clear()
    return this.gen
  }

  ticket(pc, target = null, extra = null) {
    const t = { pc, gen: this.gen, target, seq: 0, ...(extra || {}) }
    if (target) {
      t.seq = (this.latest.get(target) || 0) + 1
      this.latest.set(target, t.seq)
    }
    return t
  }

  isCurrent(t, currentPc) {
    if (!t) return false
    if (t.pc !== currentPc || t.gen !== this.gen) return false
    if (t.target && this.latest.get(t.target) !== t.seq) return false
    return true
  }
}

export function createApiClient({
  fetchImpl = (...args) => globalThis.fetch(...args),
  timeoutMs = DEFAULT_TIMEOUT_MS,
  onUnauthorized = null,
} = {}) {
  async function request(method, path, body) {
    const ctrl = new AbortController()
    const timer = setTimeout(() => ctrl.abort(), timeoutMs)
    let resp = null
    let data = null
    try {
      resp = await fetchImpl(path, {
        method,
        credentials: 'same-origin',
        cache: 'no-store',
        signal: ctrl.signal,
        headers: {
          'X-Requested-With': 'vault-web',
          ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}),
        },
        body: body !== undefined ? JSON.stringify(body) : undefined,
      })
      try {
        data = await resp.json()
      } catch (_) {
        data = null
      }
    } catch (_) {
      // 超时或断网在下方统一处理
    } finally {
      clearTimeout(timer)
    }

    if (ctrl.signal.aborted) {
      throw new ApiError(0, 'timeout', `保险库页面的服务 ${Math.round(timeoutMs / 1000)} 秒内没有回答，请稍后再试`)
    }
    if (!resp) {
      throw new ApiError(0, 'network', '连不上保险库页面的服务')
    }

    const err = data && data.error
    const code = err && typeof err === 'object' ? err.code : null
    const message =
      err && typeof err === 'object'
        ? err.message
        : typeof err === 'string'
          ? err
          : `请求失败（${resp.status}）`

    if (resp.status === 401 && path !== '/api/login') {
      if (onUnauthorized) onUnauthorized()
      throw new ApiError(401, code || 'unauthorized', message)
    }
    if (!resp.ok || resp.status === 202) {
      throw new ApiError(resp.status, code, message, (data && data.request_id) || null)
    }
    return data || {}
  }

  const get = (path, params) => request('GET', apiUrl(path, params))
  const post = (path, body) => request('POST', path, body === undefined ? {} : body)

  return {
    request,
    get,
    post,
    getSession: () => get('/api/session'),
    login: (password) => post('/api/login', { password }),
    logout: () => post('/api/logout', {}),
    changePassword: (current, next) => post('/api/password', { current, new: next }),
    removePc: (source, confirm) => post('/api/remove', { source, confirm }),
    removeResult: (id) => get('/api/remove/result', { id }),
    getOverview: () => get('/api/overview'),
    liveLs: (source, path, cursor) => get('/api/live/ls', { source, root: '0', path, cursor }),
    livePreview: (source, path) => get('/api/live/preview', { source, root: '0', path }),
    getSelection: (source) => get('/api/selection', { source }),
    postSelection: (body) => post('/api/selection', body),
    getSelectionResult: (id) => get('/api/selection/result', { id }),
    getSnapshots: (source) => get('/api/snapshots', { source }),
    historyLs: (source, snap, path) => get('/api/ls', { source, snap, path }),
    historyPreview: (source, snap, path) => get('/api/preview', { source, snap, path }),
    getVersions: (source, path) => get('/api/versions', { source, path }),
    getHistory: (source, path, before, limit) => get('/api/history', { source, path, before, limit }),
    fileUrl: (source, snap, path, inline) => apiUrl('/api/file', { source, snap, path, inline: inline ? '1' : undefined }),
    postRestoreCommand: (source, snap, path) => post('/api/restore-command', { source, snap, path }),
    postBackupNow: (source) => post('/api/backup-now', { source }),
    joinStart: (body) => post('/api/join', body),
    joinStatus: (code) => get('/api/join', { code }),
    // 主机指纹变了时，用户明确点了「替换并继续」才带 replace_host_key
    joinConfirm: (code, replaceHostKey = false) => post('/api/join/confirm', replaceHostKey ? { code, replace_host_key: true } : { code }),
    joinCancel: (code) => post('/api/join/cancel', { code }),
  }
}
