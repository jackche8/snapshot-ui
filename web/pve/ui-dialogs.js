// 备份保险库（模板 D）弹窗：恢复弹窗（另存一份）、保存确认/冲突/离线拒绝/切电脑保护、添加电脑与修复向导、改密码、移除电脑。

import {
  baseName,
  expiryText,
  fmtHm,
  joinedInfo,
  retentionText,
  noticeText,
  restoreTargetPath,
  snapLabel,
  wizardSteps,
} from './logic.js'
import { btn, cmdBox, h, icoBtn, icon, pathNodes } from './dom.js'

// ---------- 第一期恢复弹窗（沿用现有 POST /api/restore-command，另存一份到 /data/restore/） ----------

export function openRestoreDialog({ dialogs, pcName, isDir, path, snapObj, nowSec, requestCommand, onCopy, backKey }) {
  const name = baseName(path) + (isDir ? '/' : '')
  const destPath = restoreTargetPath(snapObj, path) + (isDir ? '/' : '')
  const snapText = snapLabel(snapObj, nowSec())

  const state = { loading: true, data: null, error: null }
  let closed = false

  const dlg = dialogs.open({
    title: `恢复 ${baseName(path)}`,
    icon: 'i-restore',
    backKey,
    onClose: () => {
      closed = true
    },
    body: null,
    footer: null,
  })

  function draw() {
    if (closed) return
    const what = h(
      'div',
      { class: 'rs-what' },
      icon(isDir ? 'i-folder' : 'i-file'),
      h('b', null, name),
      h('div', { class: 'mono' }, pathNodes(path)),
      h('div', { class: 'from' }, `来自 ${snapText} 的时间点`),
    )

    const after = h(
      'div',
      { class: 'rs-sec' },
      h('div', { class: 'lbl' }, '放到哪里'),
      h(
        'ul',
        { class: 'after' },
        h('li', null, icon('i-check', 's'), h('span', null, '另存到 ', pathNodes(destPath), '，不覆盖电脑上现有的文件（同名自动加序号）')),
        h('li', null, icon('i-check', 's'), h('span', null, '运行后在电脑上的 ', h('span', { class: 'mono' }, '/data/restore/'), ' 里即可找到恢复出来的文件')),
      ),
    )

    let cmdSec
    let foot
    if (state.loading) {
      cmdSec = h('div', { class: 'banner' }, icon('i-loader', 's spin'), h('span', { class: 'txt' }, '正在生成恢复命令…'))
      foot = [btn('', null, '关闭', () => dlg.close(), { 'data-focus': true })]
    } else if (state.error) {
      cmdSec = h('div', { class: 'banner bad', role: 'alert' }, icon('i-alert', 's'), h('span', { class: 'txt' }, `生成命令失败：${state.error.message}`))
      foot = [
        btn('', null, '关闭', () => dlg.close()),
        btn('pri', 'i-restore', '重试', () => load(), { 'data-focus': true }),
      ]
    } else {
      const exp = expiryText(state.data.expires, nowSec())
      cmdSec = h(
        'div',
        { class: 'rs-sec' },
        h('div', { class: 'lbl' }, `在 ${pcName} 的终端里粘贴运行`, exp ? h('small', null, `${exp}，只能用一次`) : null),
        cmdBox(state.data.command, onCopy),
      )
      foot = [
        btn('', null, '关闭', () => dlg.close()),
        btn('pri', 'i-copy', '复制命令', () => onCopy(state.data.command), { 'data-focus': true }),
      ]
    }

    dlg.setContent(h('div', { class: 'rs' }, what, after, cmdSec), foot)
    if (!state.loading) dlg.focusDefault()
  }

  async function load() {
    state.loading = true
    state.error = null
    draw()
    try {
      const data = await requestCommand()
      if (closed) return
      state.loading = false
      state.data = data
      draw()
    } catch (e) {
      if (closed) return
      state.loading = false
      state.error = e
      draw()
    }
  }

  load()
  return dlg
}

// ---------- 保存确认、离线拒绝、冲突重载、切电脑丢草稿保护 ----------

function changeList(rows, cls = '') {
  return h(
    'ul',
    { class: cls ? `chg ${cls}` : 'chg' },
    rows.map((r) =>
      h('li', null, h('span', { class: `tag ${r.add ? 'add' : 'del'}` }, r.label), h('span', { class: 'mono ell sp', title: r.path }, r.path)),
    ),
  )
}

function changeBlock(L) {
  return [
    L.places.length ? changeList(L.places) : h('p', null, '备份的内容没有变化。'),
    L.ops.length ? h('p', { class: 'mute' }, '页面上的操作（已经算在上面的变化里，不另计数）：') : null,
    L.ops.length ? changeList(L.ops, 'ops') : null,
  ]
}

export function openConfirmSaveDialog({ dialogs, retention, flow, lists, notices, onConfirm, onCancel }) {
  const removes = [...lists.places, ...lists.ops].some((r) => !r.add)
  let confirmed = false
  const dlg = dialogs.open({
    title: lists.places.length ? `保存 ${lists.places.length} 处改动` : '保存勾选',
    icon: 'i-check',
    backKey: 'foot:save',
    onClose: () => {
      if (!confirmed && onCancel) onCancel()
    },
    body: h(
      'div',
      null,
      flow.tidied
        ? h('p', { class: 'tidied' }, icon('i-info', 's c-teal'), h('span', null, 'PVE 按规则整理了这份勾选，和页面上的草稿不完全一样。下面是整理后的改动，保存的也是整理后的勾选。'))
        : null,
      ...changeBlock(lists),
      notices.length
        ? h(
            'ul',
            { class: 'notes-list' },
            notices.map((n) => h('li', null, icon('i-info', 's c-teal'), h('span', null, noticeText(n) || n.code))),
          )
        : null,
      removes ? h('div', { class: 'keep-box' }, icon('i-shield', 's c-teal'), h('span', null, retentionText(retention))) : null,
      h('p', { class: 'mute' }, '保存后，下一次成功备份时生效。'),
    ),
    footer: [
      btn('', null, '返回修改', () => dlg.close(), { key: 'dlg:back' }),
      btn(
        'pri',
        'i-check',
        '保存',
        () => {
          confirmed = true
          dlg.close()
          onConfirm()
        },
        { key: 'dlg:save', 'data-focus': true },
      ),
    ],
  })
  return dlg
}

export function openOfflineRefusedDialog({ dialogs, title, lists, onUndo }) {
  const dlg = dialogs.open({
    title,
    icon: 'i-plug',
    backKey: 'foot:save',
    body: h(
      'div',
      null,
      h('p', null, '离线时只能取消勾选。PVE 试算的结果是这次改动会扩大备份范围，要等电脑上线后再保存' + (lists.places.length ? '。这次的改动：' : '。')),
      ...changeBlock(lists),
      h('p', { class: 'mute' }, '可以先撤销全部改动，只取消勾选后保存；或者等电脑上线。'),
    ),
    footer: [
      btn('', null, '返回', () => dlg.close(), { key: 'dlg:back', 'data-focus': true }),
      btn(
        '',
        'i-undo',
        '撤销全部改动',
        () => {
          dlg.close()
          onUndo()
        },
        { key: 'dlg:undo' },
      ),
    ],
  })
  return dlg
}

export function openConflictDialog({ dialogs, message, onReload }) {
  const dlg = dialogs.open({
    title: '勾选已经在别处改过',
    icon: 'i-info',
    body: h(
      'div',
      null,
      h('p', null, message),
      h('p', { class: 'mute' }, '重新载入会丢掉这里还没保存的改动，然后显示 PVE 上现在保存的勾选。'),
    ),
    footer: [
      btn('', null, '返回', () => dlg.close(), { key: 'dlg:back' }),
      btn(
        'pri',
        'i-undo',
        '重新载入勾选',
        () => {
          dlg.close()
          onReload()
        },
        { key: 'dlg:reload', 'data-focus': true },
      ),
    ],
  })
  return dlg
}

export function openSwitchGuardDialog({ dialogs, fromPc, toPc, count, onDiscard }) {
  const dlg = dialogs.open({
    title: '还有没保存的改动',
    icon: 'i-info',
    body: h('p', null, `${fromPc} 上有 ${count || 1} 处勾选改动还没保存。切换到 ${toPc} 会丢掉这些改动。`),
    footer: [
      btn('', null, '返回', () => dlg.close(), { key: 'dlg:back', 'data-focus': true }),
      btn(
        'warn',
        'i-x',
        `丢掉改动，切换到 ${toPc}`,
        () => {
          dlg.close()
          onDiscard()
        },
        { key: 'dlg:discard' },
      ),
    ],
  })
  return dlg
}

// ---------- 添加电脑向导（/api/join 4 步）；修复 = 同一个向导，按原来的名字和根目录自动生成命令 ----------
// POST /api/join 的请求体（契约 JOIN_START_BODY）只在这里组装：填表添加、修复、重试、重新开始、改用电脑上的名字都走它。
// 没给地址时为 null（PVE 按电脑报到时的地址自动识别），没给端口时用 22。
function joinRequest({ name, root, host = null, port = null }) {
  return { name, root, host: host || null, port: port || 22 }
}

// fix：{ name, root, host?, port } 时是「修复 <name>」，打开就按这台电脑自己的名字、根目录、地址、端口生成命令
// （PVE 不知道根目录时先填表）；完成后不再给卸载命令。

export function openAddPcWizard({ dialogs, api, getJoin, setJoin, getComputers, nowSec, onCopy, onRefreshOverview, onOpenComputer, onToast, backKey, fix = null }) {
  let timer = null
  let closed = false
  let starting = false
  let startError = ''

  const dlg = dialogs.open({
    title: fix ? `修复 ${fix.name}` : '添加电脑',
    icon: fix ? 'i-wrench' : 'i-pc',
    backKey,
    onClose: () => {
      closed = true
      if (timer) clearInterval(timer)
      onRefreshOverview()
    },
    body: null,
    footer: null,
  })

  async function startJoin(body, extra = {}) {
    starting = true
    startError = ''
    draw()
    try {
      const res = await api.joinStart(body)
      if (closed) return
      setJoin({ ...res, ...extra })
    } catch (e) {
      startError = e.message
    }
    starting = false
    draw()
  }

  // 修复的请求固定按这台电脑自己的名字、根目录、地址、端口
  function startFix() {
    startJoin(joinRequest(fix))
  }

  // 重新开始：修复直接重新生成命令；添加电脑回到填表
  function startOver() {
    setJoin(null)
    if (fix && fix.root) startFix()
    else draw()
  }

  function joinUpdate(view) {
    const was = getJoin()
    const next = { ...(was || {}), ...view }
    setJoin(next)
    if (view.state === 'done' && !(was && was.state === 'done')) {
      onRefreshOverview().then(() => {
        const cur = getJoin()
        if (!closed && cur && cur.code === view.code) {
          setJoin({ ...cur, checked: true })
          draw()
        }
      })
    }
    draw()
  }

  async function confirm(j, replaceHostKey) {
    try {
      joinUpdate(await api.joinConfirm(j.code, replaceHostKey))
    } catch (e) {
      onToast(e.message, true)
      // 例如 409：指纹变了但页面还没看到，重新读一次进度就会显示新旧指纹
      try {
        joinUpdate(await api.joinStatus(j.code))
      } catch (_) {
        // 已失效
      }
    }
  }

  async function cancel(j) {
    try {
      await api.joinCancel(j.code)
    } catch (_) {
      // 已失效
    }
    setJoin({ ...j, state: 'failed', error: '已取消' })
    draw()
  }

  function draw() {
    if (closed) return
    const j = getJoin()
    const st = wizardSteps(j)
    const num = (i) => h('span', { class: 'n' }, st[i] === 'done' ? icon('i-check') : st[i] === 'bad' ? icon('i-x') : String(i + 1))
    const step = (i, title, ...body) =>
      h('li', { class: st[i] === 'todo' ? '' : st[i], 'aria-current': st[i] === 'now' ? 'step' : null }, num(i), h('div', { class: 'sb' }, h('b', null, title), ...body))
    const restart = () => btn('', 'i-restore', fix ? '重新生成命令' : '重新开始', startOver)

    let s1
    if (!j && fix && fix.root) {
      s1 = step(
        0,
        '修复内容',
        h('div', { class: 'mute' }, `${fix.name} · 可浏览 ${fix.root}`),
        fixAfter(fix),
        starting ? h('ul', { class: 'checks' }, h('li', null, icon('i-loader', 's spin'), '正在生成修复命令…')) : null,
        startError ? h('div', { class: 'err', role: 'alert' }, startError) : null,
        startError ? btn('', 'i-restore', '重试', startFix, { 'data-focus': true }) : null,
      )
    } else if (!j) {
      const err = h('div', { class: 'err', role: 'alert' })
      const name = h('input', { id: 'j-name', class: 'inp', type: 'text', placeholder: 'laptop', spellcheck: 'false', autocomplete: 'off', maxlength: '32', required: true, value: fix ? fix.name : null })
      const root = h('input', { id: 'j-root', class: 'inp mono', type: 'text', placeholder: '/data', spellcheck: 'false', autocomplete: 'off', required: true })
      const host = h('input', { id: 'j-host', class: 'inp', type: 'text', placeholder: '留空自动识别', spellcheck: 'false', autocomplete: 'off' })
      const port = h('input', { id: 'j-port', class: 'inp', type: 'number', min: '1', max: '65535', value: String((fix && fix.port) || 22) })
      s1 = step(
        0,
        '填写电脑信息',
        h(
          'form',
          {
            onsubmit: async (ev) => {
              ev.preventDefault()
              err.textContent = ''
              const body = joinRequest({
                name: name.value.trim(),
                root: root.value.trim().replace(/(.)\/+$/, '$1'),
                host: host.value.trim(),
                port: parseInt(port.value, 10),
              })
              try {
                const res = await api.joinStart(body)
                if (closed) return
                setJoin(res)
                draw()
              } catch (e) {
                err.textContent = e.message
              }
            },
          },
          h('div', { class: 'field' }, h('label', { for: 'j-name' }, '电脑名'), name, h('small', null, '小写字母、数字和连字符。已经登记过的电脑填原来的名字，会按同一台电脑处理。')),
          h('div', { class: 'field' }, h('label', { for: 'j-root' }, '页面上可以浏览的目录'), root, h('small', null, '页面上只能浏览、勾选这个目录里的内容。例如 /data 或 /home/你的用户名。')),
          h(
            'details',
            { class: 'more' },
            h('summary', null, '更多选项（IP 地址与 SSH 端口）'),
            h(
              'div',
              { class: 'two', style: 'margin-top:8px' },
              h('div', { class: 'field' }, h('label', { for: 'j-host' }, '电脑地址'), host),
              h('div', { class: 'field' }, h('label', { for: 'j-port' }, 'SSH 端口'), port),
            ),
          ),
          err,
          h('button', { type: 'submit', class: 'btn pri' }, icon('i-term'), '生成命令'),
        ),
      )
    } else {
      s1 = step(
        0,
        fix ? '修复内容' : '填写电脑信息',
        h('div', { class: 'mute' }, [j.name, j.host, `可浏览 ${j.root}`].filter(Boolean).join(' · ') + (j.corrected ? '（已按这台电脑上登记的改正）' : '')),
        fix ? fixAfter(fix) : null,
        !fix && j.already_registered ? h('div', { class: 'mute' }, '这个名字已经登记过：按同一台电脑重新接入，不新建；主机指纹和原来不一样时会先请你核对。') : null,
      )
    }

    const s2kids = []
    // 命令只在等电脑报到时显示；报到以后它已经在电脑上跑了，留着只会让人以为还要再运行
    if (j && st[1] === 'now' && j.command) {
      if (j.corrected) s2kids.push(h('div', { class: 'banner ok', role: 'status' }, icon('i-info', 's'), h('span', { class: 'txt' }, `已改用 ${j.name}。这是新的命令，请在这台电脑上再运行一次。`)))
      s2kids.push(cmdBox(j.command, onCopy))
      s2kids.push(h('div', { class: 'mute' }, `加入码 ${expiryText(j.expires, nowSec())}，只能用一次。命令可以重复运行，已装好的部分会跳过。`))
      s2kids.push(h('ul', { class: 'checks' }, h('li', null, icon('i-loader', 's spin'), '等待这台电脑报到…（运行完这里会自动更新）')))
    } else if (j && st[1] === 'now') {
      s2kids.push(h('div', { class: 'mute' }, '命令只在生成时显示一次。要再看，请重新开始。'))
    } else if (j && st[1] === 'done') {
      s2kids.push(
        h(
          'ul',
          { class: 'checks' },
          h('li', null, icon('i-ok', 's c-ok'), j.hostname ? `电脑已报到（${j.hostname}）` : '电脑已报到'),
          h('li', null, icon(j.has_zfs ? 'i-ok' : 'i-info', j.has_zfs ? 's c-ok' : 's mute'), j.has_zfs ? '检测到 ZFS：安装本机快照，并加入保险库' : '没有 ZFS：只加入保险库'),
        ),
      )
    }
    if (j && st[1] === 'bad') {
      if (j.existing) s2kids.push(h('ul', { class: 'checks' }, h('li', null, icon('i-ok', 's c-ok'), j.hostname ? `电脑已报到（${j.hostname}）` : '电脑已报到')), nameMismatch(j))
      else s2kids.push(h('div', { class: 'err' }, j.state === 'expired' ? '加入码已过期。' : j.error || '失败'), restart())
    }
    const s2 = step(1, '在这台电脑的终端里运行一次', ...s2kids)

    const s3kids = []
    if (j && j.existing && st[1] === 'bad') {
      s3kids.push(h('div', null, '名字对上以后才到这一步'))
    } else if (j && j.host_key_changed && st[2] === 'now') {
      s3kids.push(hostKeyChanged(j))
    } else if (j && (j.fingerprints || []).length) {
      s3kids.push(...j.fingerprints.map((f) => h('code', { class: 'fp' }, f)))
      if (st[2] === 'now') {
        s3kids.push(h('div', { class: 'mute' }, '和终端里显示的指纹一样，再点确认。确认之前 PVE 上不会做任何登记。'))
        s3kids.push(
          h(
            'div',
            { class: 'acts' },
            btn('pri', 'i-check', '一致，继续', () => confirm(j, false), { 'data-focus': true }),
            btn('', 'i-x', '不一致', () => cancel(j)),
          ),
        )
      }
      if (st[2] === 'bad') {
        const why = j.host_key_changed
          ? '没有替换主机指纹，已取消。PVE 上原来的登记和信任的指纹都没变。'
          : '指纹不一致，已取消，PVE 上没有做任何登记。请确认命令是在正确的电脑上运行的。'
        s3kids.push(h('div', { class: 'err' }, why), restart())
      }
    }
    const s3 = step(2, '核对主机指纹', ...s3kids)

    const s4kids = []
    if (j && st[3] === 'now') {
      s4kids.push(
        h(
          'ul',
          { class: 'checks' },
          h('li', null, icon(j.state === 'queued' ? 'i-wait' : 'i-ok', j.state === 'queued' ? 's mute' : 's c-ok'), j.state === 'queued' ? 'PVE 正在登记这台电脑…' : 'PVE 已登记'),
          j.state === 'ready' ? h('li', null, icon('i-wait', 's mute'), '等待电脑上的命令写入只读拉取授权…') : null,
        ),
      )
    }
    if (j && st[3] === 'bad') s4kids.push(h('div', { class: 'err' }, j.state === 'expired' ? '加入码已过期。' : j.error || '登记失败'), restart())
    if (j && j.state === 'done' && fix) {
      s4kids.push(
        h('ul', { class: 'checks' }, h('li', null, icon('i-ok', 's c-ok'), '已写入只读拉取授权（只允许 PVE 的同步容器读取）')),
        h('div', { class: 'banner ok', role: 'status' }, icon('i-ok', 's'), h('span', { class: 'txt' }, h('b', null, '已修复。'), `${j.name} 已重新接入，下一轮备份照常进行。`)),
        h('div', { class: 'acts' }, btn('pri', null, '完成', () => dlg.close(), { 'data-focus': true })),
      )
    } else if (j && j.state === 'done') {
      const pc = getComputers().find((x) => x.name === j.name) || null
      const info = pc || !j.checked ? joinedInfo(pc) : { text: '总览里还没有这台电脑，稍后刷新页面查看', items: null }
      s4kids.push(
        h(
          'ul',
          { class: 'checks' },
          h('li', null, icon('i-ok', 's c-ok'), '已写入只读拉取授权（只允许 PVE 的同步容器读取）'),
          h('li', { class: 'joined' }, icon(info.items ? 'i-ok' : 'i-info', info.items ? 's c-ok' : 's mute'), info.text),
          h('li', null, icon('i-ok', 's c-ok'), '卸载时在这台电脑上运行：'),
        ),
        cmdBox(j.uninstall || 'sudo python3 /usr/local/lib/snapshot-ui/vault-uninstall.py', onCopy),
        h(
          'div',
          { class: 'acts' },
          btn(
            'pri',
            'i-folder',
            info.items ? '查看和修改勾选' : '选择要备份的内容',
            async () => {
              const nm = j.name
              setJoin(null)
              dlg.close()
              await onRefreshOverview()
              onOpenComputer(nm)
            },
            { 'data-focus': true },
          ),
        ),
      )
    }
    const s4 = step(3, j && j.state === 'done' ? '完成' : '登记并写入只读授权', ...s4kids)

    dlg.setContent(h('ol', { class: 'steps' }, s1, s2, s3, s4), j && j.state === 'done' ? [] : [btn('', null, '取消', () => dlg.close())])
    refocus(dlg)
  }

  // 电脑上已经登记了别的名字或根目录：停在第 2 步，给「改用电脑上的名字」，生成新命令再运行一次
  function nameMismatch(j) {
    const ex = j.existing
    const row = (label, mine, theirs) => h('tr', { class: mine === theirs ? '' : 'diff' }, h('td', null, label), h('td', { class: 'mono' }, theirs), h('td', { class: 'mono' }, mine))
    const head =
      ex.name !== j.name ? `这台电脑已经登记为 ${ex.name}，不能再用 ${j.name} 加入` : `这台电脑登记的根目录是 ${ex.root}，和这里填的不一样`
    return h(
      'div',
      { class: 'mismatch', role: 'alert' },
      h('b', null, icon('i-alert', 's'), head),
      h(
        'table',
        { class: 'cmp' },
        h('thead', null, h('tr', null, h('th', null, ''), h('th', null, '这台电脑上登记的'), h('th', null, '这里填的'))),
        h('tbody', null, row('电脑名', j.name, ex.name), row('根目录', j.root, ex.root)),
      ),
      h('span', null, '一台电脑只用一个名字，不然同一台电脑会有两份历史。已经停下，PVE 上什么都没登记。'),
      startError ? h('div', { class: 'err', role: 'alert' }, startError) : null,
      h(
        'div',
        { class: 'acts' },
        // 还是这台电脑：地址和端口沿用这次加入的（PVE 给的 host 是填写的地址，没填时是电脑报到的地址）
        btn('pri', 'i-check', `改用 ${ex.name}`, () => startJoin(joinRequest({ name: ex.name, root: ex.root, host: j.host, port: j.port }), { corrected: true }), {
          'data-focus': true,
          disabled: starting,
        }),
        btn('', 'i-restore', '重新开始', startOver),
      ),
    )
  }

  // 已登记的电脑报到时主机指纹变了：并排列出原来的和这次的，用户明确点「替换并继续」才带 replace_host_key
  function hostKeyChanged(j) {
    const list = (fps, cls) => fps.map((f) => h('div', { class: cls }, f))
    return h(
      'div',
      { class: 'mismatch', role: 'alert' },
      h('b', null, icon('i-alert', 's'), `${j.name} 的主机指纹和原来登记的不一样`),
      h(
        'table',
        { class: 'cmp keys' },
        h('thead', null, h('tr', null, h('th', null, '原来登记的'), h('th', null, '这次报到的'))),
        h(
          'tbody',
          null,
          h(
            'tr',
            null,
            h('td', { class: 'mono old' }, (j.old_fingerprints || []).length ? list(j.old_fingerprints, '') : h('span', { class: 'mute' }, '没有记录')),
            h('td', { class: 'mono' }, list(j.fingerprints || [], '')),
          ),
        ),
      ),
      h('span', null, '电脑重装过系统才会这样；不是你本人操作就不要替换。替换前先核对：「这次报到的」要和终端里显示的一样。'),
      h(
        'div',
        { class: 'acts' },
        btn('warn', 'i-key', '替换并继续', () => confirm(j, true), { key: 'dlg:replace-key' }),
        btn('', 'i-x', '不替换，取消', () => cancel(j), { 'data-focus': true }),
      ),
    )
  }

  timer = setInterval(async () => {
    const j = getJoin()
    if (closed || !j || !['new', 'hello', 'queued', 'ready'].includes(j.state)) return
    try {
      const view = await api.joinStatus(j.code)
      const cur = getJoin()
      if (!closed && cur && cur.code === view.code) {
        const changed =
          view.state !== cur.state || (view.fingerprints || []).length !== (cur.fingerprints || []).length || !!view.host_key_changed !== !!cur.host_key_changed
        if (changed) joinUpdate(view)
        else setJoin({ ...cur, ...view })
      }
    } catch (_) {
      // 下次轮询重试
    }
  }, 2000)

  if (fix && fix.root && !getJoin()) startFix()
  else draw()
  return dlg
}

function fixAfter(fix) {
  return h(
    'ul',
    { class: 'after' },
    h('li', null, icon('i-check', 's'), h('span', null, `在 ${fix.name} 上重新装好备份程序和 PVE 的拉取授权，按原来的名字和根目录重新接入`)),
    h('li', null, icon('i-check', 's'), h('span', null, '已有的历史不受影响，照常能看、能恢复')),
  )
}

// ---------- 设置 · 修改登录密码（POST /api/password；密码规则由后端判断，这里只核对两次输入一致） ----------

export function openPasswordDialog({ dialogs, api, backKey }) {
  let sending = false
  const dlg = dialogs.open({ title: '设置 · 修改登录密码', icon: 'i-key', cls: 'narrow', backKey, body: null, footer: null })

  const field = (id, label, auto, hint) => {
    const input = h('input', { id, class: 'inp', type: 'password', autocomplete: auto, required: true, 'aria-describedby': `${id}-e` })
    const err = h('div', { class: 'err', id: `${id}-e`, role: 'alert' })
    const small = hint ? h('small', null, hint) : null
    return { input, err, el: h('div', { class: 'field' }, h('label', { for: id }, label), input, small, err) }
  }
  const cur = field('pw-cur', '现在的密码', 'current-password')
  const nw = field('pw-new', '新密码', 'new-password', '至少 10 个字符')
  const again = field('pw-again', '再输一次新密码', 'new-password')
  const general = h('div', { class: 'err', role: 'alert' })
  const submit = h('button', { type: 'submit', form: 'pw-form', class: 'btn pri', key: 'dlg:password' }, icon('i-check', 's'), h('span', null, '修改密码'))

  const mark = (f, msg) => {
    f.err.textContent = msg
    f.input.classList.toggle('bad', !!msg)
    if (msg) f.input.setAttribute('aria-invalid', 'true')
    else f.input.removeAttribute('aria-invalid')
  }
  const busy = (on) => {
    sending = on
    submit.disabled = on
    submit.replaceChildren(icon(on ? 'i-loader' : 'i-check', on ? 's spin' : 's'), h('span', null, on ? '正在修改…' : '修改密码'))
  }

  const form = h(
    'form',
    {
      id: 'pw-form',
      class: 'pwf',
      novalidate: true,
      onsubmit: async (ev) => {
        ev.preventDefault()
        if (sending) return
        for (const f of [cur, nw, again]) mark(f, '')
        general.textContent = ''
        if (!cur.input.value) return focusOn(cur, '先输入现在的密码')
        if (nw.input.value !== again.input.value) return focusOn(again, '两次输入的不一样')
        busy(true)
        try {
          const res = await api.changePassword(cur.input.value, nw.input.value)
          done(res)
        } catch (e) {
          busy(false)
          if (e.code === 'wrong_current_password') focusOn(cur, '现在的密码不对，再试一次')
          else if (e.code === 'invalid') focusOn(nw, e.message)
          else general.textContent = e.message
        }
      },
    },
    cur.el,
    nw.el,
    again.el,
    h('p', { class: 'note' }, '改好以后，这个浏览器保持登录，其他地方要用新密码重新登录。'),
    general,
  )
  function focusOn(f, msg) {
    mark(f, msg)
    f.input.focus()
    f.input.select()
  }
  function done(res) {
    dlg.setContent(
      h('div', { class: 'banner ok', role: 'status' }, icon('i-ok', 's'), h('span', { class: 'txt' }, sentenceOf(res.note))),
      [btn('pri', null, '完成', () => dlg.close(), { key: 'dlg:done', 'data-focus': true })],
    )
    dlg.focusDefault()
  }
  dlg.setContent(form, [btn('', null, '取消', () => dlg.close(), { key: 'dlg:cancel' }), submit])
  dlg.focusDefault()
  return dlg
}

// 弹窗内容换了一屏（焦点所在的按钮被换掉，或焦点还停在右上角的关闭按钮）时，把焦点放到这一屏的默认操作上
function refocus(dlg) {
  const a = document.activeElement
  if (!dlg.bodyEl.contains(a) && !dlg.footEl.contains(a)) dlg.focusDefault()
}

const sentenceOf = (s) => (s ? (/[。！？]$/.test(s) ? s : `${s}。`) : '')

// ---------- 移除电脑（POST /api/remove，可能 202 排队后轮询 /api/remove/result）：历史封存为只读，不删除 ----------

export function openRemoveDialog({ dialogs, api, pcName, snapsCount = 0, nowSec, onCopy, onSubmitted, onFailed, onRemoved, backKey }) {
  let timer = null
  let closed = false
  let st = { phase: 'confirm', error: '' } // confirm | sending | queued | done | failed
  const stamps = {}
  const hm = () => fmtHm(nowSec())

  const dlg = dialogs.open({
    title: `移除电脑 ${pcName}`,
    icon: 'i-archive',
    cls: 'danger-dlg',
    backKey,
    onClose: () => {
      closed = true
      stopPoll()
    },
    body: null,
    footer: null,
  })
  const stopPoll = () => {
    if (timer) clearInterval(timer)
    timer = null
  }

  const input = h('input', {
    id: 'rm-name',
    class: 'inp mono',
    type: 'text',
    autocomplete: 'off',
    spellcheck: 'false',
    placeholder: pcName,
    'aria-describedby': 'rm-name-e',
    oninput: () => {
      goBtn.disabled = input.value.trim() !== pcName
    },
    onkeydown: (ev) => {
      if (ev.key === 'Enter' && !goBtn.disabled) {
        ev.preventDefault()
        submit()
      }
    },
  })
  const goBtn = h('button', { type: 'button', class: 'btn danger', key: 'dlg:remove', disabled: true, onclick: () => submit() }, icon('i-archive', 's'), h('span', null, `移除 ${pcName}`))

  async function submit() {
    const typed = input.value.trim()
    stopPoll()
    stamps.sent = hm()
    set({ phase: 'sending' })
    onSubmitted(pcName)
    try {
      finish(await api.removePc(pcName, typed))
    } catch (e) {
      if (e.status === 202 && e.requestId) {
        set({ phase: 'queued' })
        timer = setInterval(() => poll(e.requestId), 2000)
      } else if (e.code === 'invalid') {
        onFailed(pcName)
        set({ phase: 'confirm', error: e.message })
      } else {
        fail(e.message)
      }
    }
  }
  async function poll(id) {
    try {
      const r = await api.removeResult(id)
      if (closed || r.state === 'pending') return
      stopPoll()
      if (r.state === 'done' && r.result) finish(r.result)
      else if (r.state === 'refused') fail((r.refused && r.refused.message) || 'PVE 拒绝了这次移除')
      else fail(`查不到这次移除的结果。刷新页面看看 ${pcName} 还在不在电脑列表里；还在的话可以再移除一次。`)
    } catch (_) {
      // 下次轮询重试
    }
  }
  function finish(res) {
    stamps.done = hm()
    set({ phase: 'done', res })
    onRemoved(pcName)
  }
  function fail(msg) {
    stamps.failed = hm()
    onFailed(pcName)
    set({ phase: 'failed', error: msg })
  }
  function set(next) {
    st = next
    if (!closed) draw()
  }

  function draw() {
    const okI = () => icon('i-ok', 's c-ok')
    const step = (cls, ic, title, when) => h('li', { class: cls }, ic, h('b', null, title), h('small', null, when || ''))
    let body
    let foot
    if (st.phase === 'confirm') {
      const item = (cls, ic, ...kids) => h('li', { class: cls }, icon(ic, 's'), h('span', null, ...kids))
      body = h(
        'div',
        null,
        h('p', { class: 'lead' }, `移除 ${pcName} 会发生这些事：`),
        h(
          'ul',
          { class: 'what' },
          item('', 'i-lock', `PVE 上 ${pcName} 的历史`, h('b', null, '封存为只读'), snapsCount ? `：${snapsCount} 个时间点，` : '：已有的时间点', h('b', null, '一个都不删'), '。'),
          item('', 'i-ban', '这台电脑', h('b', null, '不再备份'), '，它的登记撤掉，页面上不再显示它。'),
          item('', 'i-undo', `以后可以用同一个名字 ${pcName} 重新添加，那时`, h('b', null, '从头开始备份'), '；封存的历史在 PVE 上另外保留。'),
          item('warnish', 'i-term', '电脑上的备份程序不会自动卸载。移除完成后，这里给你一条卸载命令。'),
        ),
        h('div', { class: 'confirm-in' }, h('label', { for: 'rm-name' }, '输入电脑名 ', h('code', null, pcName), ' 确认'), input, h('div', { class: 'err', id: 'rm-name-e', role: 'alert' }, st.error)),
      )
      goBtn.disabled = input.value.trim() !== pcName
      foot = [btn('', null, '取消', () => dlg.close(), { key: 'dlg:cancel' }), goBtn]
    } else if (st.phase === 'sending' || st.phase === 'queued') {
      const queued = st.phase === 'queued'
      body = h(
        'div',
        null,
        h(
          'ol',
          { class: 'prog' },
          step('', queued ? okI() : icon('i-loader', 's spin c-teal'), '已提交', stamps.sent),
          step(queued ? 'now' : 'todo', queued ? icon('i-loader', 's spin c-teal') : icon('i-wait', 's'), '排队中，等 PVE 处理…'),
          step('todo', icon('i-wait', 's'), '封存历史、撤掉登记'),
        ),
        h('p', { class: 'mute' }, '关掉这个窗口不会中断处理。完成后卸载命令显示在这里，电脑列表里也就没有 ' + pcName + ' 了。'),
      )
      foot = [btn('', null, '关闭', () => dlg.close(), { key: 'dlg:close', 'data-focus': true })]
    } else if (st.phase === 'failed') {
      body = h(
        'div',
        null,
        h('ol', { class: 'prog' }, step('', okI(), '已提交', stamps.sent), step('', icon('i-bad', 's c-red'), '没有移除成功', stamps.failed)),
        h(
          'div',
          { class: 'banner bad', role: 'alert' },
          icon('i-alert', 's'),
          h('span', { class: 'txt' }, h('b', null, '移除没有完成：'), sentenceOf(st.error), `${pcName} 的历史一个时间点都没动。`),
        ),
      )
      foot = [btn('', null, '关闭', () => dlg.close(), { key: 'dlg:close' }), btn('pri', 'i-restore', '重试', () => submit(), { key: 'dlg:retry', 'data-focus': true })]
    } else {
      const res = st.res
      body = h(
        'div',
        null,
        h('ol', { class: 'prog' }, step('', okI(), '已提交', stamps.sent), step('', okI(), '完成', stamps.done)),
        h(
          'div',
          { class: 'stack' },
          h(
            'div',
            { class: 'banner ok', role: 'status' },
            icon('i-ok', 's'),
            h('span', { class: 'txt' }, h('b', null, `${pcName} 已移除。`), '已有的时间点在 PVE 上封存为只读，一个没删；登记已撤掉。', res.archived_dataset ? h('span', { class: 'mono' }, `（${res.archived_dataset}）`) : null),
          ),
          h(
            'div',
            { class: 'rs-sec' },
            h('div', { class: 'lbl' }, `最后一步：在 ${pcName} 的终端里运行卸载命令`),
            cmdBox(res.uninstall, onCopy),
            h(
              'ul',
              { class: 'after', style: 'margin-top:8px' },
              h('li', null, icon('i-check', 's'), h('span', null, '只撤掉加入时装的程序、账号和授权，不动这台电脑上的文件和本机快照')),
              h('li', null, icon('i-check', 's'), h('span', null, '这台电脑已经不用了、开不了机，可以不运行')),
            ),
          ),
        ),
      )
      foot = [btn('pri', null, '完成', () => dlg.close(), { key: 'dlg:done', 'data-focus': true })]
    }
    dlg.setContent(body, foot)
    refocus(dlg)
  }

  draw()
  return dlg
}
