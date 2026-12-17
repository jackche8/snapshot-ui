// 备份保险库（第一期 · 模板 D）弹窗：恢复弹窗（另存一份）、保存确认/冲突/离线拒绝/切电脑保护、添加电脑向导。

import {
  baseName,
  expiryText,
  joinedInfo,
  retentionText,
  noticeText,
  restoreTargetPath,
  snapLabel,
  wizardSteps,
} from './logic.js'
import { btn, h, icoBtn, icon, pathNodes } from './dom.js'

function cmdBox(text, onCopy) {
  return h(
    'div',
    { class: 'cmd' },
    h('code', { tabindex: '0' }, text),
    h(
      'button',
      { type: 'button', class: 'btn', title: '复制命令', 'aria-label': '复制命令', onclick: () => onCopy(text) },
      icon('i-copy', 's'),
      h('span', null, '复制'),
    ),
  )
}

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

// ---------- 添加电脑向导（沿用现有 /api/join 4 步，换模板 D 样式） ----------

export function openAddPcWizard({ dialogs, api, getJoin, setJoin, getComputers, nowSec, onCopy, onRefreshOverview, onOpenComputer, onToast, backKey }) {
  let timer = null
  let closed = false

  const dlg = dialogs.open({
    title: '添加电脑',
    icon: 'i-pc',
    backKey,
    onClose: () => {
      closed = true
      if (timer) clearInterval(timer)
      onRefreshOverview()
    },
    body: null,
    footer: null,
  })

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

  function draw() {
    if (closed) return
    const j = getJoin()
    const st = wizardSteps(j)
    const num = (i) => h('span', { class: 'n' }, st[i] === 'done' ? icon('i-check') : st[i] === 'bad' ? icon('i-x') : String(i + 1))
    const step = (i, title, ...body) =>
      h('li', { class: st[i] === 'todo' ? '' : st[i], 'aria-current': st[i] === 'now' ? 'step' : null }, num(i), h('div', { class: 'sb' }, h('b', null, title), ...body))
    const restart = () =>
      btn('', 'i-restore', '重新开始', () => {
        setJoin(null)
        draw()
      })

    let s1
    if (!j) {
      const err = h('div', { class: 'err', role: 'alert' })
      const name = h('input', { id: 'j-name', class: 'inp', type: 'text', placeholder: 'laptop', spellcheck: 'false', autocomplete: 'off', maxlength: '32', required: true })
      const root = h('input', { id: 'j-root', class: 'inp mono', type: 'text', placeholder: '/data', spellcheck: 'false', autocomplete: 'off', required: true })
      const host = h('input', { id: 'j-host', class: 'inp', type: 'text', placeholder: '留空自动识别', spellcheck: 'false', autocomplete: 'off' })
      const port = h('input', { id: 'j-port', class: 'inp', type: 'number', min: '1', max: '65535', value: '22' })
      s1 = step(
        0,
        '填写电脑信息',
        h(
          'form',
          {
            onsubmit: async (ev) => {
              ev.preventDefault()
              err.textContent = ''
              try {
                const res = await api.joinStart({
                  name: name.value.trim(),
                  root: root.value.trim().replace(/(.)\/+$/, '$1'),
                  host: host.value.trim() || null,
                  port: parseInt(port.value, 10) || 22,
                })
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
        '填写电脑信息',
        h('div', { class: 'mute' }, [j.name, j.host, `可浏览 ${j.root}`].filter(Boolean).join(' · ')),
        j.already_registered ? h('div', { class: 'mute' }, '这个名字已经登记过：主机密钥对得上才会继续，按同一台电脑处理，不新建、不换密钥。') : null,
      )
    }

    const s2kids = []
    if (j && j.command) {
      s2kids.push(cmdBox(j.command, onCopy))
      s2kids.push(h('div', { class: 'mute' }, `加入码 ${expiryText(j.expires, nowSec())}，只能用一次。命令可以重复运行，已装好的部分会跳过。`))
      if (st[1] === 'now') s2kids.push(h('ul', { class: 'checks' }, h('li', null, icon('i-loader', 's spin'), '等待这台电脑报到…')))
      if (st[1] === 'done') {
        s2kids.push(
          h(
            'ul',
            { class: 'checks' },
            h('li', null, icon('i-ok', 's c-ok'), j.hostname ? `电脑已报到（${j.hostname}）` : '电脑已报到'),
            h(
              'li',
              null,
              icon(j.has_zfs ? 'i-ok' : 'i-info', j.has_zfs ? 's c-ok' : 's mute'),
              j.has_zfs ? '检测到 ZFS：安装本机快照，并加入保险库' : '没有 ZFS：只加入保险库',
            ),
          ),
        )
      }
    } else if (j) {
      s2kids.push(h('div', { class: 'mute' }, '命令只在生成时显示一次。要再看，请重新开始。'))
    }
    if (j && st[1] === 'bad') s2kids.push(h('div', { class: 'err' }, j.state === 'expired' ? '加入码已过期。' : j.error || '失败'), restart())
    const s2 = step(1, '在这台电脑的终端里运行一次', ...s2kids)

    const s3kids = []
    if (j && (j.fingerprints || []).length) {
      s3kids.push(...j.fingerprints.map((f) => h('code', { class: 'fp' }, f)))
      if (st[2] === 'now') {
        s3kids.push(h('div', { class: 'mute' }, '和终端里显示的指纹一样，再点确认。确认之前 PVE 上不会做任何登记。'))
        s3kids.push(
          h(
            'div',
            { class: 'acts' },
            btn(
              'pri',
              'i-check',
              '一致，继续',
              async () => {
                try {
                  joinUpdate(await api.joinConfirm(j.code))
                } catch (e) {
                  onToast(e.message, true)
                }
              },
              { 'data-focus': true },
            ),
            btn('', 'i-x', '不一致', async () => {
              try {
                await api.joinCancel(j.code)
              } catch (_) {
                // 已失效
              }
              setJoin({ ...j, state: 'failed', error: '已取消' })
              draw()
            }),
          ),
        )
      }
      if (st[2] === 'bad') s3kids.push(h('div', { class: 'err' }, '指纹不一致，已取消，PVE 上没有做任何登记。请确认命令是在正确的电脑上运行的。'), restart())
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
    if (j && j.state === 'done') {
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
  }

  timer = setInterval(async () => {
    const j = getJoin()
    if (closed || !j || !['new', 'hello', 'queued', 'ready'].includes(j.state)) return
    try {
      const view = await api.joinStatus(j.code)
      const cur = getJoin()
      if (!closed && cur && cur.code === view.code) {
        const changed = view.state !== cur.state || (view.fingerprints || []).length !== (cur.fingerprints || []).length
        if (changed) joinUpdate(view)
        else setJoin({ ...cur, ...view })
      }
    } catch (_) {
      // 下次轮询重试
    }
  }, 2000)

  draw()
  return dlg
}
