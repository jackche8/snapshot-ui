// 备份保险库（第一期 · 模板 D）外壳纯展示组件：登录、顶栏、电脑菜单、状态行、三栏与手机骨架。
// 对接现有 /api/overview 字段（不编造没有的数据，去掉第一期不做的首次设密码和设置按钮）。

import {
  fmtAgoParen,
  fmtEvery,
  fmtShortWhen,
  pcRoot,
  stateInfo,
  usageInfo,
} from './logic.js'
import { btn, h, icoBtn, icon } from './dom.js'

// ---------- 登录（沿用现有 /api/session + /api/login） ----------

export function LoginView(props, callbacks) {
  const { passwordSet = true, submitting = false, error = '' } = props
  const { onLogin } = callbacks

  const input = h('input', {
    id: 'login-password',
    type: 'password',
    autocomplete: 'current-password',
    'aria-label': '密码',
    placeholder: '密码',
    required: true,
    disabled: submitting,
  })
  const form = h(
    'form',
    {
      onsubmit: (ev) => {
        ev.preventDefault()
        onLogin(input.value)
      },
    },
    h('h1', null, h('span', { class: 'logo' }, icon('i-shield')), '备份保险库'),
    h('p', { class: 'mute login-sub' }, '局域网里的 PVE 页面，登录后管理所有电脑的备份。'),
    passwordSet
      ? null
      : h('div', { class: 'mute login-sub' }, '还没有设置登录密码。在 PVE 上运行 deploy/pve/install.sh 会生成一个；改密码的命令见 docs/pve-deploy.md。'),
    input,
    h('div', { class: 'err', role: 'alert' }, error),
    h(
      'button',
      { type: 'submit', class: 'btn pri', disabled: submitting },
      icon(submitting ? 'i-loader' : 'i-lock', submitting ? 'spin' : ''),
      submitting ? '正在登录…' : '登录',
    ),
  )
  return h('div', { class: 'login' }, form)
}

// ---------- 顶栏与电脑菜单 ----------

export function PcMenu(props, callbacks) {
  const { computers = [], currentPc = null, nowSec = null } = props
  const { onSelectPc, onOpenAddPc, onCloseMenu } = callbacks

  const onMenuKeyDown = (ev) => {
    const items = [...ev.currentTarget.querySelectorAll('button[role="menuitem"]')]
    if (!items.length) return
    const idx = items.indexOf(document.activeElement)
    if (ev.key === 'ArrowDown') {
      ev.preventDefault()
      items[(idx + 1 + items.length) % items.length].focus()
    } else if (ev.key === 'ArrowUp') {
      ev.preventDefault()
      items[(idx - 1 + items.length) % items.length].focus()
    } else if (ev.key === 'Home') {
      ev.preventDefault()
      items[0].focus()
    } else if (ev.key === 'End') {
      ev.preventDefault()
      items[items.length - 1].focus()
    } else if (ev.key === 'Escape') {
      ev.preventDefault()
      if (onCloseMenu) onCloseMenu()
    }
  }

  const rows = computers.map((c) => {
    const info = stateInfo(c.online ? c.state : 'offline')
    const whenText = c.last_backup ? `上次 ${fmtShortWhen(c.last_backup, nowSec)}` : '还没有备份'
    const on = c.name === currentPc
    return h(
      'button',
      {
        type: 'button',
        class: on ? 'pcm on' : 'pcm',
        role: 'menuitem',
        'aria-current': on ? 'true' : null,
        key: `menu:pc:${c.name}`,
        onclick: () => onSelectPc(c.name),
      },
      h('span', { class: `dot ${info.tone}`, 'aria-hidden': 'true' }),
      h('span', { class: 'ell' }, c.name),
      h('small', null, `${info.label} · ${whenText}`),
    )
  })

  return h(
    'div',
    { class: 'menu', role: 'menu', 'aria-label': '切换电脑', onkeydown: onMenuKeyDown },
    rows.length ? rows : h('div', { class: 'menu-empty' }, '还没有电脑'),
    h('hr'),
    h(
      'button',
      { type: 'button', role: 'menuitem', key: 'menu:addpc', onclick: () => onOpenAddPc() },
      icon('i-plus', 's'),
      '添加电脑',
    ),
  )
}

export function TopBar(props, callbacks) {
  const {
    computers = [],
    current = null,
    menuOpen = false,
    tab = 'browse',
    backupSending = false,
    nowSec = null,
  } = props
  const { onToggleMenu, onSelectPc, onOpenAddPc, onCloseMenu, onSwitchTab, onBackupNow, onLogout } = callbacks

  const info = current ? stateInfo(current.online ? current.state : 'offline') : { tone: 'mute', label: '' }
  const rooted = !!pcRoot(current)
  const picked = !!(current && current.selection && current.selection.items)
  const stopped = !!(current && current.vault_usage && current.vault_usage.stopped)
  const requested = !!(current && current.backup_requested)

  let backupDisabledReason = ''
  if (!current) backupDisabledReason = '还没有电脑'
  else if (!current.online) backupDisabledReason = '电脑离线，不能立即备份'
  else if (!rooted) backupDisabledReason = 'PVE 上没有登记这台电脑可浏览的目录'
  else if (!picked) backupDisabledReason = '还没有勾选要备份的内容'
  else if (stopped) backupDisabledReason = '保险库空间达到停止阈值，已停止备份'
  else if (requested) backupDisabledReason = '已请求立即备份，等 PVE 下一轮处理'

  const backupDisabled = backupSending || !!backupDisabledReason
  const backupLabel = backupSending ? '正在请求…' : requested ? '已请求备份' : '立即备份'

  return h(
    'header',
    { class: 'top' },
    h('div', { class: 'brand' }, h('span', { class: 'logo' }, icon('i-shield')), h('span', { class: 'bt' }, '备份保险库')),
    h(
      'div',
      { class: 'pcwrap' },
      h(
        'button',
        {
          type: 'button',
          class: 'pcbtn',
          key: 'top:pc',
          'aria-haspopup': 'menu',
          'aria-expanded': String(!!menuOpen),
          title: '切换电脑',
          'aria-label': current ? `切换电脑，当前 ${current.name}` : '切换电脑',
          onclick: () => onToggleMenu(),
        },
        icon('i-pc', 's'),
        h('span', { class: 'ell' }, current ? current.name : '没有电脑'),
        current ? h('span', { class: `dot ${info.tone}`, title: info.label }) : null,
        icon('i-down', 's'),
      ),
      menuOpen ? PcMenu({ computers, currentPc: current ? current.name : null, nowSec }, { onSelectPc, onOpenAddPc, onCloseMenu }) : null,
    ),
    h(
      'nav',
      { class: 'tabs', role: 'tablist', 'aria-label': '页面' },
      [
        ['browse', 'i-folder', '浏览'],
        ['scope', 'i-layers', '备份范围'],
      ].map(([key, icName, label]) =>
        h(
          'button',
          {
            type: 'button',
            role: 'tab',
            'aria-selected': String(tab === key),
            key: `tab:${key}`,
            onclick: () => onSwitchTab(key),
          },
          icon(icName, 's'),
          label,
        ),
      ),
    ),
    h('span', { class: 'sp' }),
    h(
      'button',
      {
        type: 'button',
        class: 'btn',
        key: 'top:backup',
        disabled: backupDisabled,
        title: backupDisabledReason || backupLabel,
        'aria-label': backupLabel,
        onclick: () => onBackupNow(),
      },
      icon(backupSending ? 'i-loader' : requested ? 'i-wait' : 'i-upload', backupSending ? 'spin' : ''),
      h('span', { class: 'lbl' }, backupLabel),
    ),
    icoBtn('i-out', '退出登录', () => onLogout(), { class: 'btn ico plain', key: 'top:logout' }),
  )
}

// ---------- 状态行（严格只展示现有 overview 真实字段，不编造下一轮时间） ----------

export function StatusBar(props, callbacks) {
  const { loading = false, current = null, retention = '', backupItems = [], snapsCount = 0, backupSending = false, nowSec = null } = props
  const { onRetryBackup } = callbacks

  if (loading && !current) {
    return h(
      'div',
      { class: 'statusbar loading', role: 'status', 'aria-label': '正在读取状态' },
      h('span', { class: 'skel', style: 'width:52px;height:20px;border-radius:10px' }),
      h('span', { class: 'skel', style: 'width:136px' }),
      h('span', { class: 'skel', style: 'width:108px' }),
      h('span', { class: 'skel hide-m', style: 'width:140px' }),
      h('span', { class: 'skel', style: 'width:104px' }),
    )
  }

  if (!current) {
    return h('div', { class: 'statusbar', role: 'status' }, h('span', { class: 'kv' }, '还没有电脑'))
  }

  const info = stateInfo(current.online ? current.state : 'offline')
  const rooted = !!pcRoot(current)
  const picked = !!(current.selection && current.selection.items)
  const use = usageInfo(current.vault_usage)
  const lastWhen = current.last_backup ? fmtShortWhen(current.last_backup, nowSec) : ''
  const lastAgo = current.last_backup ? fmtAgoParen(current.last_backup, nowSec) : ''
  const freqText = current.every_minutes ? `${fmtEvery(current.every_minutes)}一轮` : ''
  const itemNames = backupItems.map((x) => x.name)

  const notes = []
  const retryAllowed = current.online && rooted && picked && !(use && use.tone === 'bad')
  const retryBtn = (label, key) => {
    if (!retryAllowed) return null
    if (current.backup_requested) {
      return btn('sm', 'i-wait', '已请求立即备份', null, { disabled: true, title: '已请求立即备份，等 PVE 下一轮处理', key })
    }
    return h(
      'button',
      { type: 'button', class: 'btn sm warn', key, disabled: backupSending, onclick: () => onRetryBackup() },
      icon(backupSending ? 'i-loader' : 'i-upload', backupSending ? 's spin' : 's'),
      backupSending ? '正在请求…' : label,
    )
  }

  if (!current.online) {
    const seen = current.last_seen ? `从 ${fmtShortWhen(current.last_seen, nowSec)} 后没联系上，` : ''
    const extra = rooted ? '已有的时间点照常能看、能恢复；可以取消已勾选的内容，新增勾选要等电脑上线。' : ''
    notes.push(
      h(
        'div',
        { class: 'why why-off' },
        icon('i-plug', 's'),
        h('span', { class: 'txt' }, h('b', null, `${current.name} 离线。`), current.reason ? `${current.reason}。` : '', seen, extra),
      ),
    )
  } else if (['failed', 'partial', 'stale'].includes(current.state) && !(use && use.tone === 'bad')) {
    const reason = current.reason || ''
    const punct = reason && !/[。！？]$/.test(reason) ? '。' : ''
    const tail = snapsCount ? `已有的 ${snapsCount} 个时间点不受影响。` : ''
    notes.push(
      h(
        'div',
        { class: `why why-${info.tone}` },
        icon(info.icon, 's'),
        h('span', { class: 'txt' }, h('b', null, `${info.label}：`), `${reason}${punct}${tail}`),
        retryBtn('立即重试', 'status:retry'),
      ),
    )
  } else if (current.state === 'waiting') {
    const why = current.reason || '等待第一轮备份'
    const punct = !/[。！？]$/.test(why) ? '。' : ''
    notes.push(
      h('div', { class: 'why why-mute' }, icon('i-wait', 's'), h('span', { class: 'txt' }, `${why}${punct}`), retryBtn('立即备份', 'status:backup')),
    )
  }

  if (use && use.alert) {
    notes.push(
      h(
        'div',
        { class: `why why-${use.tone}` },
        icon('i-disk', 's'),
        h('span', { class: 'txt' }, h('b', null, use.alert), `。${use.text}，含历史时间点。`),
      ),
    )
  }

  return h(
    'div',
    { class: `statusbar ${info.tone}`, role: 'status' },
    h('span', { class: `chip ${info.tone}`, title: current.reason ? `${info.label}：${current.reason}` : info.label }, icon(info.icon), info.label),
    h('span', { class: 'kv' }, '上次备份 ', h('b', null, lastWhen || '还没有'), lastAgo ? h('span', null, lastAgo) : null),
    freqText ? h('span', { class: 'kv' }, '频率 ', h('b', null, freqText)) : null,
    retention ? h('span', { class: 'kv hide-m', title: retention }, icon('i-shield', 's'), '保留规则') : null,
    itemNames.length ? h('span', { class: 'kv hide-m' }, '备份项 ', h('b', null, itemNames.join('、'))) : null,
    use
      ? h(
          'span',
          { class: use.tone ? `kv kv-${use.tone}` : 'kv', title: `${use.text}（含历史时间点）` },
          icon('i-disk', 's'),
          '保险库已用 ',
          h('b', null, use.used),
        )
      : null,
    notes,
  )
}

// ---------- 桌面三栏与手机骨架 ----------

export function ShellLayout(props, callbacks) {
  const { tab = 'browse', mview = 'list', hasPcs = true, topBar, statusBar, slots = {} } = props
  const { onOpenAddPc } = callbacks

  let mainBody
  if (!hasPcs) {
    mainBody = h(
      'div',
      { class: 'empty-shell' },
      icon('i-pc', 'xl'),
      h('b', null, '还没有电脑'),
      h('p', { class: 'mute' }, '添加一台电脑：页面生成一条命令，在那台电脑上运行一次。'),
      btn('pri', 'i-plus', '添加电脑', () => onOpenAddPc && onOpenAddPc(), { key: 'empty:addpc' }),
    )
  } else if (tab === 'scope') {
    mainBody = h(
      'div',
      { class: 'scope' },
      h('aside', { class: 'dirs', 'data-keep': 'dirs', 'aria-label': '备份项' }, slots.scopeDirs || null),
      h('section', { class: 'treebox', 'data-keep': 'scope-tree', 'aria-label': '勾选树' }, slots.scopeTree || null),
      h('aside', { class: 'rules', 'data-keep': 'rules', 'aria-label': '规则' }, slots.scopeRules || null),
      slots.scopeSaveBar || h('div', { class: 'savebar', role: 'status' }),
    )
  } else {
    mainBody = h(
      'div',
      { class: 'browse' },
      h('aside', { class: 'dtree', 'data-keep': 'dtree', 'aria-label': '目录树' }, slots.browseTree || null),
      h('section', { class: 'mid', 'data-keep': 'mid', 'aria-label': '文件夹内容' }, slots.browseMid || null),
      h('aside', { class: 'recs', 'data-keep': 'recs', 'aria-label': slots.browseRightLabel || '更改记录' }, slots.browseRight || null),
    )
  }

  return h('div', { class: 'shell', 'data-mview': mview }, topBar, statusBar, h('main', { class: 'main' }, mainBody))
}
