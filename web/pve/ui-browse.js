// 备份保险库（第一期 · 模板 D）「浏览」纯展示组件：
// 左栏目录树、中栏文件夹头部与文件表、右栏文件夹更改记录（展示组件）与文件版本+预览。

import {
  TEXT_EXT,
  backupItemOf,
  baseName,
  browseBreadcrumbs,
  entryIcon,
  fmtDayGroupTitle,
  fmtHm,
  fmtShortWhen,
  fmtSize,
  fmtSizeDash,
  fmtWhen,
  joinPath,
  snapLabel,
  snapSeconds,
  splitRelDirFile,
  truncatedText,
} from './logic.js'
import { btn, h, icoBtn, icon, pathNodes } from './dom.js'

const OP_WORDS = { add: '新增', mod: '修改', del: '删除', rename: '改名' }

function opTag(op) {
  const cls = op === 'add' ? 'add' : op === 'del' ? 'del' : 'mod'
  return h('span', { class: `tag ${cls}` }, OP_WORDS[op] || op)
}

function summarizeChanges(changes) {
  const c = { add: 0, mod: 0, del: 0, rename: 0 }
  for (const row of changes || []) if (Object.prototype.hasOwnProperty.call(c, row.op)) c[row.op] += 1
  return c
}

function countsRow(changes, total, truncated) {
  const c = summarizeChanges(changes)
  const hasAny = c.add || c.mod || c.del || c.rename
  if (!hasAny && !total) return null
  return h(
    'span',
    { class: 'cnt' },
    c.add ? h('span', { class: 'add' }, `新增 ${c.add}`) : null,
    c.mod ? h('span', { class: 'mod' }, `修改 ${c.mod}`) : null,
    c.del ? h('span', { class: 'del' }, `删除 ${c.del}`) : null,
    c.rename ? h('span', { class: 'mod' }, `改名 ${c.rename}`) : null,
    truncated && total ? h('span', { class: 'mute' }, `共 ${total} 项`) : null,
  )
}

// ---------- 左栏：目录树（仅桌面） ----------

export function DirectoryTree(props, callbacks) {
  const { pcName, items = [], cwd = '', expanded = new Set(), lists = new Map() } = props
  const { onOpenDir, onToggleExpand } = callbacks

  const renderNode = (path, label, depth) => {
    const L = lists.get(path)
    const open = expanded.has(path)
    const dirs = L && L.entries ? L.entries.filter((e) => e.type === 'dir') : null
    const canExpand = dirs === null || dirs.length > 0
    const loading = !!(L && L.loading && !L.entries)

    const row = h(
      'div',
      {
        class: cwd === path ? 'dtr on' : 'dtr',
        style: `--d:${depth}`,
        role: 'treeitem',
        'aria-expanded': canExpand ? String(open) : null,
      },
      canExpand
        ? h(
            'button',
            {
              type: 'button',
              class: 'chev',
              key: `dtree-exp:${path}`,
              'aria-label': `${open ? '收起' : '展开'} ${label}`,
              onclick: () => onToggleExpand(path),
            },
            icon(loading ? 'i-loader' : open ? 'i-down' : 'i-right', loading ? 'spin' : ''),
          )
        : h('span', { class: 'chev' }),
      h(
        'button',
        {
          type: 'button',
          class: 'dtn',
          key: `dtree:${path}`,
          title: path,
          onclick: () => onOpenDir(path),
        },
        icon('i-folder', 's'),
        h('span', { class: 'ell' }, label),
      ),
    )

    if (!open || !dirs) return [row]
    return [row, ...dirs.flatMap((d) => renderNode(joinPath(path, d.name), d.name, depth + 1))]
  }

  return h(
    'div',
    { role: 'tree', 'aria-label': `${pcName || ''} 的备份项` },
    h('div', { class: 'sh' }, `${pcName || ''} 的备份项`),
    h(
      'div',
      { class: cwd === '' ? 'dtr home on' : 'dtr home', role: 'treeitem' },
      h('span', { class: 'chev' }),
      h(
        'button',
        { type: 'button', class: 'dtn', key: 'dtree:home', onclick: () => onOpenDir('') },
        icon('i-home', 's'),
        h('span', { class: 'ell' }, '全部备份项'),
      ),
    ),
    ...items.flatMap((it) => renderNode(it.path, it.name, 0)),
  )
}

// ---------- 中栏：文件夹头部与文件表 ----------

export function BrowseMiddle(props, callbacks) {
  const {
    pcName,
    hasRoot = true,
    selLoading = false,
    items = [],
    cwd = '',
    snaps = [],
    snapsError = null,
    selectedSnap = null,
    atTime = false,
    activeFile = null,
    list = null,
    roundsCount = 0,
    nowSec = null,
  } = props
  const { onOpenDir, onOpenFile, onSetAtTime, onOpenMobileHistory, onCopyPath, onRetryList, onRetrySnaps, onGoScope } = callbacks

  if (!hasRoot) {
    return h(
      'div',
      { class: 'empty-shell' },
      icon('i-bad', 'xl'),
      h('b', null, '没有可浏览的目录'),
      h('p', { class: 'mute' }, `PVE 上没有登记 ${pcName} 可以浏览的目录，不能浏览或查看时间点。请用「添加电脑」按原来的名字重新接入。`),
    )
  }

  const trail = browseBreadcrumbs(items, cwd)
  const nav = h(
    'nav',
    { class: 'crumbs', 'aria-label': '当前位置' },
    trail.flatMap((c, i) => [
      i ? icon('i-right') : null,
      h(
        'button',
        {
          type: 'button',
          class: 'ell',
          key: `bcrumb:${c.path || 'home'}`,
          title: c.path || c.label,
          'aria-label': c.isHome ? '全部备份项' : undefined,
          onclick: () => onOpenDir(c.path),
        },
        c.isHome ? icon('i-home', 's') : c.label,
      ),
    ]),
  )

  const curItem = backupItemOf(items, cwd)
  const title = !cwd ? `${pcName} 的备份项` : cwd === curItem?.path ? curItem.name : baseName(cwd)
  const selObj = selectedSnap ? snaps.find((s) => s.name === selectedSnap) || { name: selectedSnap } : null
  const selShort = selObj ? fmtShortWhen(snapSeconds(selObj), nowSec) || selObj.name : ''

  const seg =
    selObj && snaps.length
      ? h(
          'div',
          { class: 'seg hide-m', role: 'group', 'aria-label': '看哪个时间' },
          h('button', { type: 'button', key: 'browse:now', 'aria-pressed': String(!atTime), onclick: () => onSetAtTime(false) }, '现在'),
          h(
            'button',
            { type: 'button', key: 'browse:attime', 'aria-pressed': String(atTime), onclick: () => onSetAtTime(true) },
            icon('i-clock', 's'),
            `${selShort} 的样子`,
          ),
        )
      : null

  const sub = cwd
    ? h(
        'div',
        { class: 'loc' },
        h('span', { class: 'lk' }, '电脑上的位置'),
        h('span', { class: 'lp' }, pathNodes(cwd)),
        icoBtn('i-copy', '复制路径', () => onCopyPath(cwd), { class: 'btn ico sm plain', key: 'browse:copyloc' }),
      )
    : h('div', { class: 'loc' }, items.length ? `${items.length} 个备份项 · 点名字进入` : '还没有勾选备份项，请去「备份范围」勾选')

  const head = h(
    'div',
    { class: 'mh' },
    nav,
    h(
      'div',
      { class: 'mh-t' },
      h('h2', { class: 'ell' }, title),
      seg,
      h(
        'button',
        { type: 'button', class: 'btn only-m', key: 'browse:mhist', onclick: () => onOpenMobileHistory() },
        icon('i-clock', 's'),
        roundsCount ? `更改记录（${roundsCount}）` : '更改记录',
      ),
    ),
    sub,
  )

  const atBar =
    atTime && selObj
      ? h(
          'div',
          { class: 'atbar', role: 'status' },
          icon('i-clock', 's'),
          h('span', null, '正在看 ', h('b', null, selShort), ' 的样子'),
          h('span', { class: 'sp' }),
          btn('sm', 'i-undo', '回到现在', () => onSetAtTime(false), { key: 'browse:backnow' }),
        )
      : null

  let tableBody
  if (snapsError) {
    tableBody = h(
      'div',
      { class: 'empty' },
      icon('i-bad', 'xl'),
      h('b', null, '读不到时间点'),
      h('p', { class: 'mute' }, snapsError.message),
      btn('', 'i-restore', '重试', () => onRetrySnaps(), { key: 'browse:retry-snaps' }),
    )
  } else if (!snaps.length) {
    tableBody = h(
      'div',
      { class: 'empty' },
      icon('i-clock', 'xl'),
      h('b', null, '还没有时间点'),
      h('p', { class: 'mute' }, items.length ? '第一轮备份完成后，这里可以浏览文件和恢复历史版本。' : '还没有选择要备份的目录，去「备份范围」勾选。'),
      !items.length ? btn('pri', 'i-layers', '去选备份范围', () => onGoScope(), { key: 'browse:goscope' }) : null,
    )
  } else if (!cwd) {
    if (selLoading) {
      tableBody = [
        h('div', { class: 'fhead' }, h('span', null, '名称'), h('span', { class: 'r' }, '路径'), h('span', { class: 'tmc' }, '状态')),
        ...Array.from({ length: 3 }, (_, i) =>
          h(
            'div',
            { class: 'frow' },
            h('span', { class: 'skel', style: `width:${34 + i * 14}%` }),
            h('span', { class: 'skel', style: 'width:90px;justify-self:end' }),
            h('span', { class: 'skel tmc', style: 'width:48px' }),
          ),
        ),
      ]
    } else if (!items.length) {
      tableBody = h(
        'div',
        { class: 'empty' },
        icon('i-folder', 'xl'),
        h('b', null, '还没有备份项'),
        btn('pri', 'i-layers', '去「备份范围」勾选', () => onGoScope(), { key: 'browse:goscope' }),
      )
    } else {
      tableBody = [
        h('div', { class: 'fhead' }, h('span', null, '名称'), h('span', { class: 'r' }, '路径'), h('span', { class: 'tmc' }, '状态')),
        ...items.map((it) =>
          h(
            'div',
            { class: 'frow' },
            h(
              'button',
              { type: 'button', class: 'fname', key: `open:${it.path}`, onclick: () => onOpenDir(it.path) },
              icon('i-folder', 's c-dir'),
              h('span', { class: 'ell' }, it.name),
            ),
            h('span', { class: 'sm r mono ell', title: it.path }, it.path),
            h('span', { class: 'sm tmc' }, '已备份'),
          ),
        ),
      ]
    }
  } else if (!list || (list.loading && !list.entries)) {
    tableBody = [
      h('div', { class: 'fhead' }, h('span', null, '名称'), h('span', { class: 'r' }, '大小'), h('span', { class: 'tmc' }, '修改时间')),
      ...Array.from({ length: 4 }, (_, i) =>
        h(
          'div',
          { class: 'frow' },
          h('span', { class: 'skel', style: `width:${36 + (i * 15) % 35}%` }),
          h('span', { class: 'skel', style: 'width:52px;justify-self:end' }),
          h('span', { class: 'skel tmc', style: 'width:68px' }),
        ),
      ),
    ]
  } else if (list.error) {
    tableBody = h(
      'div',
      { class: 'empty' },
      icon('i-bad', 'xl'),
      h('b', null, '读不到这个文件夹'),
      h('p', { class: 'mute' }, list.error.message),
      btn('', 'i-restore', '重试', () => onRetryList(cwd), { key: 'browse:retry-list' }),
    )
  } else if (!list.entries.length) {
    tableBody = h('div', { class: 'empty' }, icon('i-folder', 'xl'), h('b', null, '这个文件夹是空的'))
  } else {
    const entries = [...list.entries].sort((a, b) => (a.type === b.type ? a.name.localeCompare(b.name) : a.type === 'dir' ? -1 : 1))
    const hasStopped = entries.some((e) => e.sync_state === 'stopped')
    tableBody = [
      list.tooMany ? h('div', { class: 'banner off slim-note' }, icon('i-info', 's'), h('span', { class: 'txt' }, truncatedText(false, list.entries.length))) : null,
      h('div', { class: 'fhead' }, h('span', null, '名称'), h('span', { class: 'r' }, '大小'), h('span', { class: 'tmc' }, '修改时间')),
      ...entries.map((e) => {
        const p = joinPath(cwd, e.name)
        const dir = e.type === 'dir'
        const openable = dir || e.type === 'file'
        const stopped = e.sync_state === 'stopped'
        return h(
          'div',
          { class: `${activeFile === p ? 'frow on' : 'frow'}${stopped ? ' stopped' : ''}` },
          openable
            ? h(
                'button',
                {
                  type: 'button',
                  class: 'fname',
                  key: `open:${p}`,
                  title: dir ? `打开 ${e.name}` : `查看 ${e.name}`,
                  onclick: () => (dir ? onOpenDir(p) : onOpenFile(p)),
                },
                icon(entryIcon(e), dir ? 's c-dir' : 's'),
                h('span', { class: 'ell' }, e.name),
                e.sensitive ? h('span', { class: 'tag' }, '敏感') : null,
                stopped ? h('span', { class: 'tag' }, '已停止同步') : null,
              )
            : h('span', { class: 'fname mute' }, icon(entryIcon(e), 's'), h('span', { class: 'ell' }, e.name)),
          h('span', { class: 'sm r' }, e.type === 'file' ? fmtSizeDash(e.size) : e.type === 'link' ? '链接' : '—'),
          h('span', { class: 'sm tmc' }, e.mtime ? fmtShortWhen(e.mtime, nowSec) : '—'),
        )
      }),
      hasStopped
        ? h(
            'div',
            { class: 'fnote' },
            icon('i-ban', 's'),
            h('span', null, '标有「已停止同步」的项目保留了最后版本，可照常查看和恢复；如需重新同步，请到「备份范围」勾选。'),
          )
        : null,
    ]
  }

  return [head, atBar, h('div', { class: 'ftab', 'data-keep': `ftab:${cwd}` }, tableBody)]
}

// ---------- 右栏：文件夹更改记录（展示组件：支持后端 zfs diff 新数据 + 当前快照时间线回退） ----------

export function HistoryPanel(props, callbacks) {
  const {
    items = [],
    cwd = '',
    snaps = [],
    history = null, // 后端新接口落地后传 { loading, error, rounds, hasMore }；当前为 null 时按 snaps 渲染时间线
    selectedSnap = null,
    nowSec = null,
  } = props
  const { onBackMobile, onToggleRound, onViewAtRound, onRestoreFolder, onRestoreFile, onLoadMoreHistory, onRetryHistory } = callbacks

  const curItem = backupItemOf(items, cwd)
  const folderName = !cwd ? '' : cwd === curItem?.path ? curItem.name : baseName(cwd)
  const canRestoreDir = !!cwd && snaps.length > 0

  const head = h(
    'div',
    { class: 'rh' },
    icoBtn('i-back', '返回文件列表', () => onBackMobile(), { class: 'btn ico plain only-m', key: 'hist:back' }),
    h(
      'div',
      { class: 'rh-t' },
      h('b', { class: 'ell' }, folderName ? `${folderName} 的更改记录` : '全部更改记录'),
      h('small', null, folderName ? '包括里面的子文件夹' : '所有备份项'),
    ),
    cwd
      ? btn('', 'i-restore', '恢复这个文件夹…', () => onRestoreFolder(selectedSnap || (snaps[0] && snaps[0].name)), {
          disabled: !canRestoreDir,
          title: canRestoreDir ? '把这个文件夹另存恢复一份' : '还没有可恢复的时间点',
          key: 'hist:restore-dir',
        })
      : null,
  )

  let body
  if (cwd && history && history.loading && !history.rounds) {
    body = h('div', { class: 'empty' }, icon('i-loader', 'xl spin'), h('span', null, '正在读取更改记录…'))
  } else if (cwd && history && history.error) {
    body = h(
      'div',
      { class: 'empty' },
      icon('i-bad', 'xl'),
      h('b', null, '读不到更改记录'),
      h('p', { class: 'mute' }, history.error.message),
      btn('', 'i-restore', '重试', () => onRetryHistory(), { key: 'hist:retry' }),
    )
  } else if (cwd && history && Array.isArray(history.rounds)) {
    body = renderChangeRounds(history, {
      cwd,
      selectedSnap,
      nowSec,
      onToggleRound,
      onViewAtRound,
      onRestoreFolder,
      onRestoreFile,
      onLoadMoreHistory,
    })
  } else if (!snaps.length) {
    body = h('div', { class: 'empty' }, icon('i-clock', 'xl'), h('b', null, '还没有时间点'))
  } else {
    // 全部备份项层：按天展示快照时间点（进入具体文件夹后显示该文件夹的 zfs diff 更改记录）
    const groups = []
    for (const s of snaps) {
      const sec = snapSeconds(s)
      const dayTitle = fmtDayGroupTitle(sec, nowSec) || '更早'
      if (!groups.length || groups[groups.length - 1].title !== dayTitle) groups.push({ title: dayTitle, list: [] })
      groups[groups.length - 1].list.push(s)
    }
    body = [
      !cwd
        ? h('div', { class: 'fnote' }, icon('i-info', 's'), h('span', null, '点左侧或列表里的备份项，查看该文件夹里的更改记录。'))
        : null,
      ...groups.flatMap((g) => [
        h('div', { class: 'day' }, g.title),
        ...g.list.map((s) => {
          const on = selectedSnap === s.name
          const hm = fmtHm(snapSeconds(s)) || s.name
          return h(
            'div',
            { class: 'rec' },
            h(
              'button',
              {
                type: 'button',
                class: on ? 'rd on' : 'rd',
                key: `round:${s.name}`,
                'aria-expanded': String(on),
                onclick: () => onToggleRound(s.name),
              },
              h('span', { class: 'node' }),
              h('span', { class: 'tm' }, hm),
              h('span', { class: 'mute ell' }, s.complete === false ? '时间点（不完整）' : '时间点'),
            ),
            on
              ? h(
                  'div',
                  { class: 'rbody' },
                  h(
                    'div',
                    { class: 'acts' },
                    btn('sm', 'i-eye', '看这时的样子', () => onViewAtRound(s.name), { key: `round-view:${s.name}` }),
                    cwd
                      ? btn('sm ghost-teal', 'i-restore', '恢复这个文件夹到这时', () => onRestoreFolder(s.name), {
                          key: `round-restore:${s.name}`,
                        })
                      : null,
                  ),
                )
              : null,
          )
        }),
      ]),
    ]
  }

  return [head, h('div', { class: 'rlist', 'data-keep': `recs:${cwd}` }, body)]
}

function renderChangeRounds(history, ctx) {
  const { cwd, selectedSnap, nowSec, onToggleRound, onViewAtRound, onRestoreFolder, onRestoreFile, onLoadMoreHistory } = ctx
  const rounds = history.rounds || []
  const basePath = history.path || cwd
  const hasMore = !!history.hasMore
  const loadingMore = !!history.loadingMore

  if (!rounds.length) {
    return [
      h(
        'div',
        { class: 'empty' },
        icon('i-clock', 'xl'),
        h('b', null, '这段时间没有改动记录'),
        history.scanned ? h('p', { class: 'mute' }, `已检查最近 ${history.scanned} 轮相邻备份，这个文件夹没有变化。`) : null,
      ),
      hasMore
        ? h(
            'button',
            { type: 'button', class: 'older', disabled: loadingMore, key: 'hist:older', onclick: () => onLoadMoreHistory() },
            icon(loadingMore ? 'i-loader' : 'i-right', loadingMore ? 's spin' : 's'),
            h('span', { class: 'sp' }, loadingMore ? '正在加载更早的记录…' : '更早的记录'),
          )
        : null,
    ]
  }

  const groups = []
  for (const r of rounds) {
    const sec = snapSeconds({ name: r.snap, time: r.time != null ? r.time : r.at })
    const dayTitle = fmtDayGroupTitle(sec, nowSec) || '更早'
    if (!groups.length || groups[groups.length - 1].title !== dayTitle) groups.push({ title: dayTitle, items: [] })
    groups[groups.length - 1].items.push({ r, sec })
  }

  const out = groups.flatMap((g) => [
    h('div', { class: 'day' }, g.title),
    ...g.items.map(({ r, sec }) => {
      const rid = r.snap
      const on = selectedSnap === rid
      const hm = fmtHm(sec) || rid
      const unknown = r.status === 'unknown'
      const rows = r.changes || []
      const previewNames = unknown
        ? r.reason || '无法列出这一轮的改动明细'
        : rows.length > 0
          ? rows
              .slice(0, 3)
              .map((c) => baseName(c.path))
              .join('、') + (rows.length > 3 || r.truncated ? ` 等 ${r.total || rows.length} 项` : '')
          : ''

      return h(
        'div',
        { class: 'rec' },
        h(
          'button',
          {
            type: 'button',
            class: `${on ? 'rd on' : 'rd'}${unknown ? ' unk' : ''}`,
            key: `round:${rid}`,
            'aria-expanded': String(on),
            onclick: () => onToggleRound(rid),
          },
          h('span', { class: 'node' }),
          h('span', { class: 'tm' }, hm),
          unknown ? h('span', { class: 'tag del' }, '明细未知') : countsRow(rows, r.total, r.truncated),
          previewNames ? h('span', { class: unknown ? 'names c-amber ell' : 'names ell' }, previewNames) : null,
        ),
        on
          ? h(
              'div',
              { class: 'rbody' },
              unknown
                ? h(
                    'div',
                    { class: 'banner off slim-note' },
                    icon('i-alert', 's'),
                    h('span', { class: 'txt' }, r.reason || '这一轮无法对比出明细，但快照本身仍在，可以查看或恢复这个文件夹。'),
                  )
                : rows.length
                  ? h(
                      'ul',
                      { class: 'cfl' },
                      rows.map((c) => {
                        const fullPath = joinPath(basePath, c.path)
                        const { dir, name } = splitRelDirFile(c.path)
                        const restoreSnap = c.op === 'del' ? r.prev_snap || rid : rid
                        const renameHint = c.op === 'rename' && c.old_path ? `（原 ${c.old_path}）` : ''
                        return h(
                          'li',
                          { class: 'cf' },
                          h(
                            'div',
                            { class: 'cfr' },
                            opTag(c.op),
                            h(
                              'span',
                              { class: 'p ell', title: c.old_path ? `${c.old_path} → ${fullPath}` : fullPath },
                              dir ? h('span', { class: 'mute' }, dir) : null,
                              name,
                              renameHint ? h('span', { class: 'mute' }, ` ${renameHint}`) : null,
                            ),
                            c.sensitive ? h('span', { class: 'tag' }, '敏感') : null,
                            h(
                              'button',
                              {
                                type: 'button',
                                class: 'btn sm plain',
                                key: `rfile:${rid}:${c.op}:${c.path}`,
                                'aria-label': `恢复 ${baseName(c.path)}`,
                                title: c.op === 'del' ? '恢复删除前的版本' : '恢复这一版',
                                onclick: () => onRestoreFile(fullPath, restoreSnap),
                              },
                              icon('i-restore', 's'),
                              '恢复',
                            ),
                          ),
                        )
                      }),
                    )
                  : null,
              !unknown && r.truncated
                ? h('div', { class: 'mute trunc-note' }, `本轮共改动 ${r.total} 项，仅列出前 ${rows.length} 项。`)
                : null,
              h(
                'div',
                { class: 'acts' },
                btn('sm', 'i-eye', '看这时的样子', () => onViewAtRound(rid), { key: `round-view:${rid}` }),
                cwd
                  ? btn('sm ghost-teal', 'i-restore', '恢复这个文件夹到这时', () => onRestoreFolder(rid), {
                      key: `round-restore:${rid}`,
                    })
                  : null,
              ),
            )
          : null,
      )
    }),
  ])

  if (hasMore) {
    out.push(
      h(
        'button',
        { type: 'button', class: 'older', disabled: loadingMore, key: 'hist:older', onclick: () => onLoadMoreHistory() },
        icon(loadingMore ? 'i-loader' : 'i-right', loadingMore ? 's spin' : 's'),
        h('span', { class: 'sp' }, loadingMore ? '正在加载更早的记录…' : '更早的记录'),
      ),
    )
  }
  return out
}

// ---------- 右栏：文件版本 + 预览（点文件 → 直接露出「恢复这一版」，≤2 次点击拿到命令） ----------

export function FileVersionsPanel(props, callbacks) {
  const {
    pcName,
    cwdLabel = '全部',
    filePath,
    snap = null,
    snaps = [],
    preview = null,
    versions = null,
    fileDownloadUrl = null,
    imageInlineUrl = null,
    nowSec = null,
  } = props
  const { onCloseFile, onSelectSnap, onRestoreFile, onCopyPath, onRetryVersions } = callbacks

  const name = baseName(filePath)
  const sens = !!(preview && preview.kind === 'sensitive')
  const curSnapObj = snaps.find((s) => s.name === snap) || (snap ? { name: snap } : null)
  const canRestore = !!snap && (!preview || !preview.error || sens)

  const head = h(
    'div',
    { class: 'rh' },
    h(
      'button',
      { type: 'button', class: 'btn sm plain back', key: 'file:back', onclick: () => onCloseFile() },
      icon('i-back', 's'),
      h('span', { class: 'ell hide-m' }, `${cwdLabel} 的更改记录`),
      h('span', { class: 'only-m' }, `返回 ${cwdLabel}`),
    ),
  )

  const fileHeader = [
    h(
      'div',
      { class: 'fp-t' },
      icon(sens ? 'i-lock' : entryIcon({ type: 'file', name }), 'mute'),
      h('b', { class: 'ell', title: filePath }, name),
      h('span', { class: 'sp' }),
      !sens && fileDownloadUrl && preview && !preview.error
        ? h(
            'a',
            {
              class: 'btn ico sm',
              href: fileDownloadUrl,
              download: name,
              title: '下载这个版本',
              'aria-label': '下载这个版本',
              key: 'file:dl',
            },
            icon('i-dl', 's'),
          )
        : null,
      btn('pri sm', 'i-restore', '恢复这一版', () => onRestoreFile(filePath, snap), {
        disabled: !canRestore,
        key: 'file:restore',
      }),
    ),
    h(
      'div',
      { class: 'fp-loc' },
      h(
        'div',
        { class: 'loc' },
        h('span', { class: 'lk' }, '电脑上的位置'),
        h('span', { class: 'lp' }, pathNodes(filePath)),
        icoBtn('i-copy', '复制路径', () => onCopyPath(filePath), { class: 'btn ico sm plain', key: 'file:copyloc' }),
      ),
    ),
  ]

  let pvBox
  if (!preview) {
    pvBox = h('div', { class: 'pv-empty' }, icon('i-loader', 'spin'), h('span', null, '正在读取预览…'))
  } else if (preview.error) {
    pvBox = h('div', { class: 'pv-empty' }, icon('i-bad', 'c-red'), h('b', null, preview.error.message))
  } else if (preview.kind === 'text') {
    const lines = (preview.text || '').replace(/\n$/, '').split('\n')
    pvBox = h(
      'div',
      { class: 'pv-box' },
      preview.truncated ? h('div', { class: 'pv-note' }, `文件较大（${fmtSize(preview.size)}），只显示开头部分。完整内容请下载或恢复。`) : null,
      h(
        'pre',
        { class: TEXT_EXT.test(name) && !/\.(md|txt|log|csv)$/i.test(name) ? 'code' : 'code wrap', tabindex: '0' },
        lines.map((l) => h('span', null, l)),
      ),
    )
  } else if (preview.kind === 'image') {
    pvBox = h('div', { class: 'pv-img' }, h('img', { alt: `${name} 的预览`, src: imageInlineUrl }))
  } else if (preview.kind === 'sensitive') {
    pvBox = h(
      'div',
      { class: 'pv-empty' },
      icon('i-lock', 'l'),
      h('b', null, '敏感文件，不显示内容'),
      h('span', { class: 'mute' }, '密码、密钥一类的文件只在页面上显示大小和时间，可以照常点「恢复这一版」在电脑上恢复。'),
      h('span', { class: 'mute' }, `${fmtSizeDash(preview.size)}${curSnapObj ? ` · ${snapLabel(curSnapObj, nowSec)}` : ''}`),
    )
  } else {
    pvBox = h(
      'div',
      { class: 'pv-empty' },
      icon('i-box', 'l'),
      h('b', null, '这种文件不能预览内容'),
      h('span', { class: 'mute' }, `${fmtSizeDash(preview.size)} · 可以下载或点「恢复这一版」。`),
    )
  }

  let verSection = null
  if (!sens) {
    if (!versions) {
      verSection = h('div', { class: 'fs-sec mute' }, icon('i-loader', 's spin'), '正在读取各个版本…')
    } else if (versions.error) {
      verSection = h(
        'div',
        { class: 'fs-sec' },
        icon('i-bad', 's c-red'),
        h('span', { class: 'sp' }, `读不到各个版本：${versions.error.message}`),
        btn('sm', 'i-restore', '重试', () => onRetryVersions(), { key: 'file:retry-ver' }),
      )
    } else {
      const changed = versions.filter((v) => v.changed).length
      verSection = [
        h(
          'div',
          { class: 'fs-sec' },
          icon('i-commit', 's'),
          '各个版本',
          h('small', null, versions.length ? `${versions.length} 个时间点里有，${changed} 个不同版本` : '没有'),
        ),
        h(
          'ol',
          { class: 'vers' },
          versions.map((v) => {
            const on = v.snap === snap
            return h(
              'li',
              { class: on ? 'on' : '' },
              h(
                'button',
                {
                  type: 'button',
                  class: 'vb',
                  key: `ver:${v.snap}`,
                  'aria-current': on ? 'true' : null,
                  onclick: () => onSelectSnap(v.snap),
                },
                h('span', { class: 'node' }),
                h('span', { class: 'ell' }, h('b', null, fmtWhen(snapSeconds({ name: v.snap, time: v.time }), nowSec) || v.snap)),
                v.changed ? h('span', { class: 'tag mod' }, '有改动') : h('span', { class: 'tag' }, '未变'),
                h('span', { class: 'szc' }, fmtSizeDash(v.size)),
              ),
            )
          }),
        ),
      ]
    }
  }

  return [
    head,
    h('div', { class: 'rlist', 'data-keep': `vers:${pcName}:${filePath}` }, fileHeader, pvBox, verSection),
  ]
}
