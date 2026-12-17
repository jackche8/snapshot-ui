// 备份保险库（第一期 · 模板 D）「备份范围」纯展示组件：
// 左栏已选备份项、中栏勾选目录树（复用现有实时/离线三态）、右栏只读规则说明、底部保存条（含 202 待确认与差异）。

import {
  HISTORY_PARTIAL,
  appliedText,
  baseName,
  crumbs,
  draftCheck,
  entryIcon,
  entryNote,
  fmtCount,
  fmtSize,
  footSummary,
  isUnitDir,
  joinPath,
  retentionText,
  shownCheck,
  sizeCell,
  toggleSel,
  truncatedText,
} from './logic.js'
import { btn, h, icon, pathNodes } from './dom.js'

export function ScopeDirs(props, callbacks) {
  const { pcName, root, units = [], cwd } = props
  const { onOpenDir } = callbacks

  if (!root) {
    return [h('div', { class: 'sh' }, `${pcName || ''} 的备份范围`), h('p', { class: 'hint' }, '没有可浏览的目录。')]
  }

  return [
    h('div', { class: 'sh' }, `${pcName} 的目录与备份项`),
    h(
      'button',
      { type: 'button', class: cwd === root ? 'dirrow on' : 'dirrow', key: `sdir:${root}`, onclick: () => onOpenDir(root) },
      icon('i-home', 's'),
      h('b', { class: 'ell' }, '全部目录'),
      h('small', { class: 'mono ell', title: root }, root),
    ),
    ...units.map((u) => {
      const name = baseName(u.path)
      const on = cwd === u.path
      const sub = u.include ? `已选部分（${u.include.length} 项）` : u.exclude && u.exclude.length ? `排除 ${u.exclude.length} 项` : '整个文件夹'
      return h(
        'button',
        { type: 'button', class: on ? 'dirrow on' : 'dirrow', key: `sdir:${u.path}`, onclick: () => onOpenDir(u.path) },
        icon('i-folder', 's'),
        h('b', { class: 'ell' }, name),
        h('small', { class: 'mono ell', title: u.path }, u.path),
        h('small', null, sub),
      )
    }),
    !units.length ? h('p', { class: 'hint' }, '还没有勾选任何目录。在中间勾选要备份的文件夹并保存。') : null,
  ]
}

export function ScopeTreePanel(props, callbacks) {
  const {
    pcName,
    root,
    cwd,
    online = true,
    snaps = [],
    snapsError = null,
    list = null,
    savedSel,
    draftSel,
    editable = false,
    busyText = '',
    selError = null,
    baseMoved = false,
    dirty = false,
    submitted = false,
    reading = false,
  } = props
  const { onOpenDir, onToggleCheck, onLoadMore, onRetryList, onRetrySnaps, onReloadSelection } = callbacks

  if (!root) {
    return h(
      'div',
      { class: 'empty' },
      icon('i-bad', 'xl'),
      h('b', null, '没有可浏览的目录'),
      h('p', { class: 'mute' }, `PVE 上没有登记 ${pcName} 可以浏览的目录，不能勾选。请用「添加电脑」重新接入。`),
    )
  }

  const offline = !online
  const unticks = (chk) => chk === 'all' || (chk === 'partial' && offline)
  const untickBlocked = (path, isDir) => toggleSel(draftSel, root, path, isDir, false).error === 'last_unit'

  const renderCheck = (path, entry) => {
    const isDir = !entry || entry.type === 'dir'
    const chk = shownCheck(entry, path, savedSel, draftSel)
    const name = baseName(path)
    if (chk === 'blocked') {
      const why = entryNote(entry, 'blocked')
      return h(
        'span',
        { class: 'cbx', title: why, role: 'img', 'aria-label': `${name}：${why}` },
        icon(entry.block_reason === 'root_level_file' ? 'i-info' : 'i-ban', 's faint'),
      )
    }
    const on = !unticks(chk)
    let why = ''
    if (!editable) why = '正在读取勾选，请稍等'
    else if (busyText) why = busyText
    else if (on && offline) why = '电脑离线，暂时只能取消勾选'
    else if (!on && untickBlocked(path, isDir)) why = '至少保留一项'
    const label = { all: '已勾选', partial: '部分勾选', none: '未勾选' }[chk]
    const hint = chk === 'partial' ? (on ? '点一下全部勾选' : '点一下取消整项') : on ? '点一下勾选' : '点一下取消勾选'
    const box = h('input', {
      type: 'checkbox',
      key: `schk:${path}`,
      checked: chk === 'all',
      'data-part': chk === 'partial' ? '1' : null,
      disabled: !!why,
      'aria-label': `勾选 ${name}（${label}）`,
      onchange: () => onToggleCheck(path, isDir, on),
    })
    return h('label', { class: 'cbx', title: why || `${label}，${hint}` }, box)
  }

  const trail = crumbs(root, cwd || root)
  const head = h(
    'div',
    { class: 'tb-h' },
    h(
      'nav',
      { class: 'crumbs', 'aria-label': '当前位置' },
      trail.flatMap((x, i) => [
        i ? icon('i-right') : null,
        h(
          'button',
          { type: 'button', class: i ? 'ell' : 'ell mono', key: `scrumb:${x.path}`, title: x.path, onclick: () => onOpenDir(x.path) },
          x.label,
        ),
      ]),
    ),
    h('span', { class: 'mute' }, '勾选要备份的内容'),
  )

  const banners = []
  if (offline) {
    banners.push(
      h(
        'div',
        { class: 'banner off tb-banner', role: 'status' },
        icon('i-plug', 's'),
        h('span', { class: 'txt' }, `${pcName} 离线：下面是最近时间点的目录。现在只能取消勾选，要加新的内容等电脑上线。`),
      ),
    )
  }
  if (selError) {
    banners.push(h('div', { class: 'banner bad tb-banner', role: 'alert' }, icon('i-bad', 's'), h('span', { class: 'txt' }, `读不到勾选：${selError}`)))
  }
  if (baseMoved && !reading) {
    banners.push(
      h(
        'div',
        { class: 'banner off tb-banner', role: 'status' },
        icon('i-info', 's'),
        h(
          'span',
          { class: 'txt' },
          h('b', null, 'PVE 上的勾选已更新。'),
          dirty && !submitted ? '这里的改动是在旧的勾选上做的，保存时 PVE 会提示冲突；重新载入会丢掉这些改动。' : '页面上显示的还是旧的勾选。',
        ),
        btn('sm', 'i-undo', '重新载入勾选', () => onReloadSelection(), { key: 'scope:reload' }),
      ),
    )
  }

  let body
  if (offline && snapsError) {
    body = h(
      'div',
      { class: 'empty' },
      icon('i-bad', 'xl'),
      h('b', null, '读不到时间点'),
      h('p', { class: 'mute' }, snapsError.message),
      btn('', 'i-restore', '重试', () => onRetrySnaps(), { key: 'scope:retry-snaps' }),
    )
  } else if (offline && !snaps.length) {
    body = h('div', { class: 'empty' }, icon('i-clock', 'xl'), h('b', null, '还没有时间点'), h('p', { class: 'mute' }, '电脑离线且还没有历史时间点，暂时读不到目录。'))
  } else if (!list || (list.loading && !list.entries)) {
    body = [
      h(
        'div',
        { class: 'banner tb-banner', role: 'status' },
        icon('i-loader', 's spin'),
        h('span', { class: 'txt' }, online ? '正在从电脑读取 ' : '正在读取 ', pathNodes(cwd || root), online ? '…每次打开文件夹要 1 到 3 秒。' : '…'),
      ),
      ...Array.from({ length: 5 }, (_, i) =>
        h(
          'div',
          { class: 'tr' },
          h('span', { class: 'skel', style: 'width:16px' }),
          h('span', { class: 'skel', style: `width:${30 + (i * 17) % 40}%` }),
          h('span', { class: 'sp' }),
          h('span', { class: 'skel', style: 'width:64px' }),
        ),
      ),
    ]
  } else if (list.error) {
    const canBack = cwd && cwd !== root
    body = h(
      'div',
      { class: 'empty' },
      icon(list.error.code === 'unreadable' ? 'i-lock' : 'i-bad', 'xl'),
      h('b', null, list.error.code === 'unreadable' ? '没有读取权限' : list.error.message),
      list.error.code === 'unreadable' ? h('p', { class: 'mute' }, `${list.error.message}。这个文件夹仍然可以勾选，备份时读不到的部分会如实显示。`) : null,
      h(
        'div',
        { class: 'acts' },
        canBack ? btn('', 'i-back', '回到上一级', () => onOpenDir(cwd.slice(0, cwd.lastIndexOf('/')) || '/'), { key: 'scope:up' }) : null,
        !['unsupported_name', 'too_complex', 'unreadable', 'not_found', 'outside_root', 'is_link'].includes(list.error.code)
          ? btn('', 'i-restore', '重试', () => onRetryList(cwd), { key: 'scope:retry-list' })
          : null,
      ),
    )
  } else if (!list.entries.length) {
    body = h('div', { class: 'empty' }, icon('i-folder', 'xl'), h('b', null, '空文件夹'))
  } else {
    body = [
      list.tooMany ? h('div', { class: 'banner off tb-banner' }, icon('i-info', 's'), h('span', { class: 'txt' }, truncatedText(online, online ? list.total : list.entries.length))) : null,
      list.histPartial ? h('div', { class: 'banner off tb-banner', role: 'status' }, icon('i-info', 's'), h('span', { class: 'txt' }, HISTORY_PARTIAL)) : null,
      h(
        'div',
        { class: 'tree', role: 'list' },
        list.entries.map((e) => {
          const p = joinPath(cwd, e.name)
          const chk = editable ? shownCheck(e, p, savedSel, draftSel) : null
          const beforeChk = editable ? draftCheck(savedSel.units, p, e.type === 'dir') : null
          const afterChk = editable ? draftCheck(draftSel.units, p, e.type === 'dir') : null
          const rowDirty = editable && chk !== 'blocked' && beforeChk !== afterChk
          const note = online ? entryNote(e, chk) : ''
          const stopped = e.sync_state === 'stopped' && (chk === null || chk === 'none')
          const sz = online
            ? sizeCell(e, chk, isUnitDir(draftSel.units, p, e.type === 'dir'))
            : { text: e.type === 'file' ? fmtSize(e.size) : e.type === 'link' ? '链接' : '' }
          const cls = `tr${chk === 'blocked' || e.unreadable ? ' ex' : ''}${rowDirty ? ' dirty' : ''}`
          const nameEl =
            e.type === 'dir'
              ? h(
                  'button',
                  { type: 'button', class: 'nm nmbtn', key: `sopen:${p}`, title: `打开 ${e.name}`, onclick: () => onOpenDir(p) },
                  icon(entryIcon(e), 's'),
                  h('span', { class: 'ell' }, e.name),
                  e.sensitive ? h('span', { class: 'tag' }, '敏感') : null,
                  stopped ? h('span', { class: 'tag' }, '已停止同步') : null,
                )
              : h(
                  'span',
                  { class: 'nm' },
                  icon(entryIcon(e), 's'),
                  h('span', { class: 'ell' }, e.name),
                  e.sensitive ? h('span', { class: 'tag' }, '敏感') : null,
                  stopped ? h('span', { class: 'tag' }, '已停止同步') : null,
                )
          return h(
            'div',
            { class: cls, role: 'listitem' },
            editable ? renderCheck(p, e) : h('span', { class: 'cbx' }),
            nameEl,
            note ? h('span', { class: 'why', title: note }, note) : null,
            h('span', { class: sz.faint ? 'sz faint' : 'sz', title: sz.title || null }, sz.text),
          )
        }),
      ),
      list.next || list.more
        ? h(
            'div',
            { class: 'more-row' },
            `已显示 ${fmtCount(list.entries.length)} / ${fmtCount(list.total)} 项`,
            btn('sm', list.more ? 'i-loader' : 'i-down', list.more ? '正在加载…' : '再加载 200 项', () => onLoadMore(cwd), {
              disabled: !!list.more,
              key: 'scope:more',
            }),
          )
        : null,
    ]
  }

  return [head, banners, body]
}

export function ScopeRulesPanel(props) {
  const { globals = null } = props
  const excludes = (globals && globals.exclude) || []

  return [
    h('h3', null, icon('i-shield', 's c-teal'), '备份规则（只读）'),
    h('p', null, '按当前全局规则执行，规则在目录树中自动生效。'),
    h(
      'ul',
      { class: 'rl' },
      globals && globals.keep_env ? h('li', null, h('span', { class: 'mono' }, '.env*'), h('span', { class: 'mute' }, '保留敏感配置文件')) : null,
      globals && globals.respect_gitignore ? h('li', null, h('span', { class: 'mono' }, '.gitignore'), h('span', { class: 'mute' }, '遵守项目忽略规则')) : null,
    ),
    h('h3', null, icon('i-ban', 's faint'), '自动排除'),
    h('p', null, '这些不会备份，目录树里灰色显示。'),
    excludes.length
      ? h(
          'ul',
          { class: 'rl' },
          excludes.map((p) => h('li', null, h('span', { class: 'mono' }, p), h('span', { class: 'mute' }, '自动排除'))),
        )
      : h('p', null, '暂无额外排除规则'),
  ]
}

export function ScopeSaveBar(props, callbacks) {
  const { current, retention = '', dirty = false, pending = [], submitted = false, busyText = '', freezing = null, reading = false, baseMoved = false } = props
  const { onUndo, onSave, onRecheck } = callbacks

  if (!current) return h('div', { class: 'savebar', role: 'status' })

  if (dirty && submitted) {
    return h(
      'div',
      { class: 'savebar', role: 'status' },
      h('div', { class: 'dt' }, icon('i-wait', 's c-teal'), h('b', null, '已提交，正在等待 PVE 确认'), h('span', { class: 'mute' }, footSummary(current.selection))),
      btn('', 'i-restore', '刷新', () => onRecheck(), { disabled: reading, title: '看 PVE 是否已经保存了这次勾选', key: 'foot:recheck' }),
    )
  }

  if (dirty) {
    const adds = pending.filter((r) => r.add)
    const dels = pending.filter((r) => !r.add)
    const fmtNames = (xs) => xs.slice(0, 2).map((r) => baseName(r.path)).join('、') + (xs.length > 2 ? ` 等 ${xs.length} 项` : '')
    return h(
      'div',
      { class: 'savebar dirty', role: 'status' },
      h(
        'div',
        { class: 'dt' },
        icon('i-info', 's c-teal'),
        h('b', null, '还没保存'),
        adds.length ? [h('span', { class: 'plus' }, `新增 ${adds.length} 项`), h('span', { class: 'mute' }, `（${fmtNames(adds)}）`)] : null,
        dels.length ? [h('span', { class: 'minus' }, `取消 ${dels.length} 项`), h('span', { class: 'mute' }, `（${fmtNames(dels)}）`)] : null,
        !adds.length && !dels.length ? h('span', { class: 'mute' }, '勾选有调整') : null,
        dels.length ? h('span', { class: 'keepline' }, retentionText(retention, true)) : null,
      ),
      btn('', 'i-undo', '撤销', () => onUndo(), { disabled: !!busyText, key: 'foot:undo' }),
      btn('pri', 'i-check', !freezing ? '保存' : freezing.sending ? '正在保存…' : '正在确认…', () => onSave(), {
        disabled: !!busyText,
        key: 'foot:save',
      }),
    )
  }

  const applied = baseMoved ? '' : appliedText(current.selection)
  const summary = [footSummary(current.selection), applied].filter(Boolean).join(' · ')
  return h(
    'div',
    { class: 'savebar', role: 'status' },
    h('div', { class: 'dt' }, icon('i-ok', 's c-ok'), h('span', { class: 'mute' }, summary)),
    btn('', 'i-undo', '撤销', () => onUndo(), { disabled: true, key: 'foot:undo' }),
    btn('pri', 'i-check', '保存', () => onSave(), { disabled: true, key: 'foot:save' }),
  )
}
