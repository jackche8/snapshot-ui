// 给 web/pve/app.js 用的极小页面环境：没有浏览器时，用 node 把页面脚本真的跑起来，对着真实的页面服务操作。
// 用法：node pve_page_dom.js <app.js> <http://127.0.0.1:端口>，然后从标准输入一行一条 JSON 命令，每条回一行 JSON。
// 只实现 app.js 用到的那一小部分 DOM；它不排版、不画图，所以只能检查「页面上有什么字、能点什么、点了之后发生什么」。
'use strict'

const [appJs, base] = process.argv.slice(2)

class Node {
  constructor() { this.parent = null; this.children = [] }
  remove() {
    if (!this.parent) return
    this.parent.children = this.parent.children.filter((c) => c !== this)
    this.parent = null
  }
}
class Text extends Node {
  constructor(text) { super(); this.text = String(text) }
  get textContent() { return this.text }
}
class Element extends Node {
  constructor(tag) {
    super()
    this.tagName = tag.toLowerCase(); this.attrs = {}; this.listeners = {}; this.dataset = {}; this.value = ''; this.checked = false
    const self = this
    this.classList = {
      add(c) { if (!self.classes().includes(c)) self.attrs.class = [...self.classes(), c].join(' ') },
      remove(c) { self.attrs.class = self.classes().filter((x) => x !== c).join(' ') },
      contains: (c) => self.classes().includes(c),
    }
  }
  classes() { return (this.attrs.class || '').split(/\s+/).filter(Boolean) }
  get className() { return this.attrs.class || '' }
  set className(v) { this.attrs.class = String(v) }
  get id() { return this.attrs.id || '' }
  get firstChild() { return this.children[0] || null }
  setAttribute(k, v) {
    this.attrs[k] = String(v)
    if (k === 'value') this.value = String(v)
    if (k === 'checked') this.checked = true
  }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null }
  appendChild(kid) { kid.remove(); kid.parent = this; this.children.push(kid); return kid }
  replaceChildren(...kids) {
    for (const c of this.children) c.parent = null
    this.children = []
    for (const k of kids) this.appendChild(k)
  }
  get textContent() { return this.children.map((c) => c.textContent).join('') }
  set textContent(v) { this.replaceChildren(...(v === '' ? [] : [new Text(v)])) }
  set innerHTML(_) { throw new Error('innerHTML is not allowed on this page') }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn) }
  removeEventListener(type, fn) { this.listeners[type] = (this.listeners[type] || []).filter((f) => f !== fn) }
  focus() { document.activeElement = this }
  select() {}
  async fire(type, extra) {
    const ev = { type, target: this, preventDefault() {}, stopPropagation() {}, ...(extra || {}) }
    for (const fn of [...(this.listeners[type] || [])]) await fn(ev)
  }
  walk(out = []) {
    for (const c of this.children) if (c instanceof Element) { out.push(c); c.walk(out) }
    return out
  }
  matches(simple) {
    const m = /^([a-z0-9]*)((?:[.#][\w-]+)*)$/i.exec(simple)
    if (!m) throw new Error('selector not supported: ' + simple)
    if (m[1] && m[1].toLowerCase() !== this.tagName) return false
    for (const part of m[2].match(/[.#][\w-]+/g) || []) {
      if (part[0] === '.' ? !this.classes().includes(part.slice(1)) : this.id !== part.slice(1)) return false
    }
    return true
  }
  querySelectorAll(selector) {
    const chains = selector.split(',').map((s) => s.trim().split(/\s+/))
    return this.walk().filter((el) => chains.some((chain) => {
      if (!el.matches(chain[chain.length - 1])) return false
      let up = el.parent
      for (let i = chain.length - 2; i >= 0; i--) {
        while (up && up !== this.parent && !(up instanceof Element && up.matches(chain[i]))) up = up.parent
        if (!up || up === this.parent) return false
        up = up.parent
      }
      return true
    }))
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null }
}

const body = new Element('body')
const roots = {}
for (const id of ['app', 'layer', 'toast']) { roots[id] = new Element('div'); roots[id].setAttribute('id', id); body.appendChild(roots[id]) }
const docListeners = {}
const document = {
  body, activeElement: null, hidden: false,
  getElementById: (id) => roots[id] || body.walk().find((el) => el.id === id) || null,
  createElement: (tag) => new Element(tag),
  createElementNS: (_ns, tag) => new Element(tag),
  createTextNode: (text) => new Text(text),
  addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn) },
  removeEventListener(type, fn) { docListeners[type] = (docListeners[type] || []).filter((f) => f !== fn) },
  execCommand: () => false,
}

// 浏览器会自己带上 Cookie 和 Origin；这里照做，别的什么都不加。
let cookie = ''
const calls = [], realFetch = globalThis.fetch
async function pageFetch(path, opts = {}) {
  const headers = { ...(opts.headers || {}) }
  if (cookie) headers.Cookie = cookie
  if ((opts.method || 'GET') !== 'GET') headers.Origin = base
  calls.push(`${opts.method || 'GET'} ${path.split('?')[0]}`)
  const resp = await realFetch(base + path, { method: opts.method, headers, body: opts.body, redirect: 'manual' })
  for (const line of resp.headers.getSetCookie()) {
    const pair = line.split(';')[0]
    cookie = /=$/.test(pair) || /max-age=0/i.test(line) ? '' : pair
  }
  return resp
}

const timers = new Set()
const globals = {
  document, fetch: pageFetch,
  window: { matchMedia: () => ({ matches: process.env.PAGE_NARROW !== '1' }), isSecureContext: false },
}
for (const [name, value] of Object.entries(globals)) Object.defineProperty(globalThis, name, { value, configurable: true, writable: true })
const realInterval = setInterval
globalThis.setInterval = (fn, ms) => { const t = realInterval(fn, Math.min(ms, 200)); timers.add(t); return t }

require(require('path').resolve(appJs))

// ---------------------------------------------------------------- 命令
const visible = () => [roots.layer, roots.app]
const all = () => visible().flatMap((r) => r.walk())
const label = (el) => [el.textContent.trim(), el.attrs.title, el.attrs['aria-label']].filter(Boolean)
const clickable = (el) => ['button', 'a'].includes(el.tagName)
function find(cmd) {
  // 弹窗开着时只看弹窗（和真实页面里被遮住一样）。
  const scope = roots.layer.children.length && !cmd.anywhere ? roots.layer.walk() : all()
  const hits = scope.filter((el) => (cmd.tag ? el.tagName === cmd.tag : clickable(el)) && (cmd.cls ? el.classes().includes(cmd.cls) : true)
    && label(el).some((t) => (cmd.exact === false ? t.includes(cmd.text) : t === cmd.text)))
  return hits[cmd.nth || 0] || null
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const escText = (t) => String(t).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
function toHtml(node) {
  if (node instanceof Text) return escText(node.text)
  const attrs = { ...node.attrs }
  if (node.tagName === 'input' && node.value) attrs.value = node.attrs.type === 'password' ? '•'.repeat(node.value.length) : node.value
  if (node.tagName === 'input' && node.attrs.type === 'checkbox') { if (node.checked) attrs.checked = ''; else delete attrs.checked }
  if (node.tagName === 'option' && node.parent && node.parent.value) {
    if (node.parent.value === attrs.value) attrs.selected = ''; else delete attrs.selected
  }
  const open = `<${node.tagName}${Object.entries(attrs).map(([k, v]) => ` ${k}="${escText(v).replace(/"/g, '&quot;')}"`).join('')}>`
  if (['input', 'img', 'use'].includes(node.tagName)) return node.tagName === 'use' ? open.replace(/>$/, '/>') : open
  const inner = node.tagName === 'textarea' ? escText(node.value) : node.children.map(toHtml).join('')
  return `${open}${inner}</${node.tagName}>`
}
const snapshot = () => ({
  app: roots.app.textContent, layer: roots.layer.textContent, toast: roots.toast.textContent,
  view: body.dataset.view || null, pane: body.dataset.pane || null,
})

const commands = {
  async wait(cmd) {
    const until = Date.now() + (cmd.timeout || 15000)
    for (;;) {
      const s = snapshot()
      const hay = cmd.in ? s[cmd.in] : s.app + '\n' + s.layer + '\n' + s.toast
      if (cmd.gone ? !hay.includes(cmd.text) : hay.includes(cmd.text)) return { ok: true, ...s }
      if (Date.now() > until) return { ok: false, error: `timed out waiting for ${cmd.gone ? 'no ' : ''}"${cmd.text}"`, ...s }
      await sleep(40)
    }
  },
  async click(cmd) {
    const el = find(cmd)
    if (!el) return { ok: false, error: `nothing to click named "${cmd.text}"`, ...snapshot() }
    if ('disabled' in el.attrs) return { ok: false, disabled: true, error: `"${cmd.text}" is disabled` }
    await el.fire('click')
    return { ok: true, href: el.attrs.href || null }
  },
  async state(cmd) {
    const el = find(cmd)
    return { ok: true, found: !!el, disabled: !!el && 'disabled' in el.attrs, attrs: el ? el.attrs : null, text: el ? el.textContent : null }
  },
  async type(cmd) {
    const el = all().find((e) => e.id === cmd.id)
    if (!el) return { ok: false, error: `no field #${cmd.id}` }
    el.value = cmd.value
    return { ok: true }
  },
  async field(cmd) {
    const el = all().find((e) => (cmd.id ? e.id === cmd.id : e.tagName === cmd.tag))
    return { ok: !!el, value: el ? el.value : null, checked: el ? el.checked : null, attrs: el ? el.attrs : null }
  },
  async check(cmd) {
    const el = all().find((e) => e.id === cmd.id && e.attrs.type === 'checkbox')
    if (!el) return { ok: false, error: `no checkbox #${cmd.id}` }
    el.checked = !!cmd.on
    await el.fire('change')
    return { ok: true }
  },
  async submit() {
    const form = all().find((e) => e.tagName === 'form')
    if (!form) return { ok: false, error: 'no form on the page' }
    await form.fire('submit')
    return { ok: true }
  },
  async choose(cmd) {
    const sel = all().find((e) => e.tagName === 'select')
    if (!sel) return { ok: false, error: 'no time point picker' }
    const options = sel.walk().filter((e) => e.tagName === 'option').map((o) => ({ value: o.attrs.value, text: o.textContent }))
    if (cmd.value) { sel.value = cmd.value; await sel.fire('change') }
    return { ok: true, options }
  },
  async list(cmd) {
    return { ok: true, items: all().filter((e) => e.classes().includes(cmd.cls)).map((e) => ({
      text: e.textContent, tag: e.tagName, cls: e.className, disabled: 'disabled' in e.attrs, attrs: e.attrs })) }
  },
  async key(cmd) {
    for (const fn of [...(docListeners.keydown || [])]) await fn({ key: cmd.key, preventDefault() {} })
    return { ok: true }
  },
  async drop(cmd) {
    const ev = { preventDefault() {}, dataTransfer: { getData: (type) => (cmd.data || {})[type] || '' } }
    for (const fn of [...(docListeners.drop || [])]) await fn(ev)
    return { ok: true }
  },
  async calls() { return { ok: true, calls: calls.splice(0) } },
  // 把页面脚本搭出来的内容写成 HTML（docs/pve-page/render.py 用它出截图）。
  async html() { return { ok: true, html: [roots.app, roots.layer, roots.toast].map(toHtml).join(''), ...snapshot() } },
  async snapshot() { return { ok: true, ...snapshot() } },
}

let chain = Promise.resolve()
require('readline').createInterface({ input: process.stdin }).on('line', (line) => {
  chain = chain.then(async () => {
    let out
    try {
      const cmd = JSON.parse(line)
      out = commands[cmd.do] ? await commands[cmd.do](cmd) : { ok: false, error: 'unknown command' }
    } catch (e) {
      out = { ok: false, error: String((e && e.stack) || e) }
    }
    process.stdout.write(JSON.stringify(out) + '\n')
  })
}).on('close', () => chain.then(() => process.exit(0)))
process.on('unhandledRejection', (e) => { process.stdout.write(JSON.stringify({ ok: false, crash: String((e && e.stack) || e) }) + '\n') })
