// 备份保险库（第二版 · 模板 D）安全 DOM 原语与弹窗宿主。
// 所有来自电脑和后端的文字一律走 textContent，不使用任何 HTML 拼接注入接口。

import { pathSegments } from './logic.js'

const SVG_NS = 'http://www.w3.org/2000/svg'

export function icon(name, cls = '') {
  const svg = document.createElementNS(SVG_NS, 'svg')
  const use = document.createElementNS(SVG_NS, 'use')
  const id = name.startsWith('i-') ? name : `i-${name}`
  svg.setAttribute('class', cls ? `i ${cls}` : 'i')
  svg.setAttribute('aria-hidden', 'true')
  use.setAttribute('href', `#${id}`)
  svg.appendChild(use)
  return svg
}

export function h(tag, attrs, ...kids) {
  const el = document.createElement(tag)
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === false || v === null || v === undefined) continue
    if (k.startsWith('on') && typeof v === 'function') {
      el.addEventListener(k.slice(2), v)
    } else if (k === 'class') {
      el.className = v
    } else if (k === 'key') {
      el.dataset.key = String(v)
    } else if (k === 'value' && ('value' in el)) {
      el.value = String(v)
    } else if (v === true) {
      el.setAttribute(k, '')
    } else {
      el.setAttribute(k, String(v))
    }
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue
    el.appendChild(typeof kid === 'string' || typeof kid === 'number' ? document.createTextNode(String(kid)) : kid)
  }
  return el
}

export function btn(cls, ic, label, onclick, extra) {
  return h(
    'button',
    { type: 'button', class: cls ? `btn ${cls}` : 'btn', onclick, title: label || undefined, ...(extra || {}) },
    ic ? icon(ic) : null,
    label ? h('span', { class: 'lbl' }, label) : null,
  )
}

// 一条可复制的命令（sm：状态行、横幅里用的小号）
export function cmdBox(text, onCopy, { sm = false } = {}) {
  return h(
    'div',
    { class: sm ? 'cmd sm' : 'cmd' },
    h('code', { tabindex: '0' }, text),
    h(
      'button',
      { type: 'button', class: 'btn', title: '复制命令', 'aria-label': '复制命令', onclick: () => onCopy(text) },
      icon('i-copy', 's'),
      h('span', null, '复制'),
    ),
  )
}

export function icoBtn(ic, title, onclick, extra) {
  return h(
    'button',
    { type: 'button', class: 'btn ico', title, 'aria-label': title, onclick, ...(extra || {}) },
    icon(ic),
  )
}

// SPEC §3：长路径只在「/」后面换行，且 textContent 与原路径完全一致、不夹带零宽字符
export function pathNodes(path, extraAttrs) {
  const children = []
  for (const seg of pathSegments(path)) {
    if (seg.text) children.push(h('span', { class: 'nw' }, seg.text))
    if (seg.slashAfter) {
      children.push('/')
      children.push(document.createElement('wbr'))
    }
  }
  return h('span', { class: 'mono pth', ...(extraAttrs || {}) }, children)
}

export function fixIndeterminate(root) {
  if (!root) return
  root.querySelectorAll('input[type="checkbox"][data-part="1"]').forEach((el) => {
    el.indeterminate = true
  })
}

export function createToastHost(container) {
  return function showToast(text, bad = false) {
    if (!container || !text) return
    const el = h('div', { class: bad ? 'bad' : '' }, text)
    container.appendChild(el)
    setTimeout(() => el.remove(), bad ? 6500 : 3500)
  }
}

export async function copyText(text, { onToast, quiet = false, okText = '已复制' } = {}) {
  const s = String(text ?? '')
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(s)
      if (!quiet && onToast) onToast(okText, false)
      return true
    }
  } catch (_) {
    // 非 HTTPS 局域网走回退
  }
  const ta = h('textarea', {
    readonly: true,
    'aria-hidden': 'true',
    style: 'position:fixed;top:0;left:0;opacity:0;pointer-events:none',
  })
  ta.value = s
  document.body.appendChild(ta)
  ta.select()
  let ok = false
  try {
    ok = document.execCommand('copy')
  } catch (_) {
    ok = false
  }
  ta.remove()
  if (!quiet && onToast) {
    onToast(ok ? okText : '没能复制，请手动选中文字复制', !ok)
  }
  return ok
}

export function byKey(root, key) {
  if (!root || !key) return null
  for (const el of root.querySelectorAll('[data-key]')) {
    if (el.dataset.key === key) return el
  }
  return null
}

// 弹窗栈：支持焦点圈定（Tab / Shift+Tab）、背景 inert、Esc 关最上层、关闭回焦
export function createDialogHost(layerEl, appEl) {
  const stack = []

  const syncBackdrop = () => {
    if (!appEl) return
    const hasOpen = stack.length > 0
    appEl.inert = hasOpen
    if (hasOpen) appEl.setAttribute('aria-hidden', 'true')
    else appEl.removeAttribute('aria-hidden')
  }

  function open({ title, icon: icName, cls = '', body, footer, onClose, backKey }) {
    const prev = document.activeElement
    const prevKey = backKey || (prev && prev.dataset ? prev.dataset.key : null)

    const titleEl = h('span', { class: 'sp ell' }, title)
    const bodyEl = h('div', { class: 'body' })
    const footEl = h('footer')

    const closeBtn = icoBtn('i-x', '关闭', () => api.close(), { class: 'btn ico plain' })
    const box = h(
      'div',
      { class: cls ? `dlg ${cls}` : 'dlg', role: 'dialog', 'aria-modal': 'true', 'aria-label': title },
      h('header', null, icName ? icon(icName) : null, titleEl, closeBtn),
      bodyEl,
      footEl,
    )
    const shade = h(
      'div',
      {
        class: 'shade',
        onmousedown: (ev) => {
          if (ev.target === shade) api.close()
        },
      },
      box,
    )

    const focusables = () =>
      [...box.querySelectorAll('button,a[href],input,select,textarea,[tabindex]:not([tabindex="-1"])')].filter(
        (el) => !el.disabled && el.getClientRects().length > 0,
      )

    const onKeyDown = (ev) => {
      if (stack[stack.length - 1] !== api) return
      if (ev.key === 'Escape') {
        ev.preventDefault()
        api.close()
        return
      }
      if (ev.key !== 'Tab') return
      const list = focusables()
      if (!list.length) return
      const idx = list.indexOf(document.activeElement)
      if (ev.shiftKey && idx <= 0) {
        ev.preventDefault()
        list[list.length - 1].focus()
      } else if (!ev.shiftKey && (idx < 0 || idx === list.length - 1)) {
        ev.preventDefault()
        list[0].focus()
      }
    }

    const api = {
      el: box,
      bodyEl,
      footEl,
      setTitle(nextTitle) {
        titleEl.textContent = nextTitle
        box.setAttribute('aria-label', nextTitle)
      },
      setContent(nextBody, nextFoot) {
        if (nextBody !== undefined) {
          bodyEl.replaceChildren(...[nextBody].flat(Infinity).filter((x) => x !== null && x !== undefined && x !== false))
        }
        if (nextFoot !== undefined) {
          footEl.replaceChildren(...[nextFoot].flat(Infinity).filter((x) => x !== null && x !== undefined && x !== false))
        }
        fixIndeterminate(box)
      },
      focusDefault() {
        const target =
          box.querySelector('[data-focus]:not(:disabled)') ||
          box.querySelector('input:not(:disabled),select:not(:disabled),textarea:not(:disabled)') ||
          footEl.querySelector('button:not(:disabled)') ||
          closeBtn
        if (target && target.focus) target.focus()
      },
      close() {
        const i = stack.indexOf(api)
        if (i < 0) return
        stack.splice(i, 1)
        shade.remove()
        document.removeEventListener('keydown', onKeyDown)
        syncBackdrop()
        if (onClose) onClose()
        if (stack.length > 0) return
        const back =
          !backKey && prev && prev !== document.body && document.contains(prev)
            ? prev
            : prevKey
              ? byKey(appEl || document, prevKey)
              : null
        if (back && back.focus) back.focus()
      },
    }

    api.setContent(body, footer)
    document.addEventListener('keydown', onKeyDown)
    layerEl.appendChild(shade)
    stack.push(api)
    syncBackdrop()
    api.focusDefault()
    return api
  }

  return {
    open,
    hasOpen: () => stack.length > 0,
    closeAll() {
      for (const dlg of [...stack].reverse()) dlg.close()
    },
  }
}
