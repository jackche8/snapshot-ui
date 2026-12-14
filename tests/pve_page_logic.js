// web/pve/app.js 里不碰页面的那些函数。用法：node pve_page_logic.js <app.js>；全部通过时退出码为 0。
'use strict'
const assert = require('node:assert/strict')
const p = require(require('path').resolve(process.argv[2]))

// 状态：五种，其余一律按「等待」显示，不会把不认识的状态显示成「正常」
assert.deepEqual(['ok', 'failed', 'stale', 'empty', 'waiting'].map((s) => p.stateInfo(s).label), ['正常', '失败', '超时', '空', '等待'])
assert.equal(p.stateInfo('whatever').label, '等待')
assert.equal(p.stateInfo(undefined).label, '等待')

// 大小
assert.deepEqual([0, 1023, 1024, 1536, 10 * 1024 * 1024, 150 * 1024 * 1024, 3 * 1024 ** 3].map(p.fmtSize),
  ['0 B', '1023 B', '1 KB', '1.5 KB', '10 MB', '150 MB', '3 GB'])
assert.deepEqual([-1, NaN, null, '12'].map(p.fmtSize), ['', '', '', ''])

// 时间：今年的不写年份；时间点没有时间时从名字里读（UTC），读不出就显示名字本身
const now = Date.UTC(2026, 11, 13, 20, 0, 0) / 1000
const t = new Date(2026, 11, 13, 18, 40, 0).getTime() / 1000
assert.equal(p.fmtTime(t, now), '12 月 13 日 18:40')
assert.equal(p.fmtTime(new Date(2025, 0, 2, 3, 4, 0).getTime() / 1000, now), '2025 年 1 月 2 日 03:04')
assert.equal(p.fmtTime(null, now), '')
assert.equal(p.snapSeconds({ name: 'code-20261213T184000Z-0a1b2c3d', time: null }), Date.UTC(2026, 11, 13, 18, 40, 0) / 1000)
assert.equal(p.snapSeconds({ name: 'code-20261213T184000Z-0a1b2c3d', time: 5 }), 5)
assert.equal(p.snapSeconds({ name: 'something-else' }), null)
assert.equal(p.snapLabel({ name: 'something-else', complete: true }, now), 'something-else')
assert.equal(p.snapLabel({ name: 'x', time: t, complete: false }, now), '12 月 13 日 18:40（不完整）')

// 路径
assert.equal(p.joinPath('/', 'data'), '/data')
assert.equal(p.joinPath('/data/projects', 'a b.txt'), '/data/projects/a b.txt')
assert.deepEqual(['/data/projects/src', '/data', '/'].map(p.parentPath), ['/data/projects', '/', '/'])
assert.deepEqual(['/data/projects', '/'].map(p.baseName), ['projects', '/'])
assert.ok(p.isUnder('/data/projects/src', '/data/projects') && p.isUnder('/data', '/data') && p.isUnder('/x', '/'))
assert.ok(!p.isUnder('/data/projects-old', '/data/projects') && !p.isUnder('/etc', '/data'))

// 面包屑从选中的备份目录开始，走不到它外面
assert.deepEqual(p.crumbs('/data/projects', '/data/projects/src/lib'), [
  { label: 'projects', path: '/data/projects' }, { label: 'src', path: '/data/projects/src' }, { label: 'lib', path: '/data/projects/src/lib' }])
assert.deepEqual(p.crumbs('/data/projects', '/data/projects'), [{ label: 'projects', path: '/data/projects' }])
assert.deepEqual(p.crumbs('/data/projects', '/etc'), [{ label: 'projects', path: '/data/projects' }])

// 拖进来的文件夹：浏览器给了路径才用
const drop = (data) => p.droppedPath((type) => data[type])
assert.equal(drop({ 'text/uri-list': 'file:///data/my%20notes/\r\n' }), '/data/my notes')
assert.equal(drop({ 'text/uri-list': '# comment\nfile:///data/a' }), '/data/a')
assert.equal(drop({ 'text/plain': '/data/projects/' }), '/data/projects')
assert.equal(drop({ 'text/plain': 'projects' }), null)
assert.equal(drop({ 'text/uri-list': 'https://example.com/x' }), null)
assert.equal(drop({}), null)

// 地址里的参数都要转义（文件名里可以有 & ? # 和空格）
assert.equal(p.apiUrl('/api/ls', { source: 'desktop', snap: 's1', path: '/data/a b&c?#' }),
  '/api/ls?source=desktop&snap=s1&path=%2Fdata%2Fa%20b%26c%3F%23')
assert.equal(p.apiUrl('/api/overview'), '/api/overview')
assert.equal(p.apiUrl('/api/x', { a: null, b: undefined, c: 0 }), '/api/x?c=0')

// 保留说明只讲规则，不给出按墙钟算的到期时间
const note = p.keepNote({ keep: { keep_all_days: 7, keep_daily_days: 30, every_minutes: 20 } }, 12)
assert.equal(note, '共 12 个时间点；最近 7 天的全部保留，之后每天一份，保留 30 天')
assert.ok(!/到期|截止|\d{4}/.test(note))
assert.equal(p.keepNote({ keep: null }, 0), '共 0 个时间点')

// 添加电脑的四步
const steps = (j) => p.wizardSteps(j).join(' ')
assert.equal(steps(null), 'now todo todo todo')
assert.equal(steps({ state: 'new' }), 'done now todo todo')
assert.equal(steps({ state: 'hello', fingerprints: ['SHA256:x'] }), 'done done now todo')
assert.equal(steps({ state: 'queued', fingerprints: ['SHA256:x'] }), 'done done done now')
assert.equal(steps({ state: 'ready', fingerprints: ['SHA256:x'] }), 'done done done now')
assert.equal(steps({ state: 'done', fingerprints: ['SHA256:x'] }), 'done done done done')
assert.equal(steps({ state: 'expired', fingerprints: [] }), 'done bad todo todo')
assert.equal(steps({ state: 'failed', fingerprints: ['SHA256:x'], error: '已取消' }), 'done done bad todo')
assert.equal(steps({ state: 'failed', fingerprints: ['SHA256:x'], error: '主机密钥不一致' }), 'done done done bad')

// 图标
assert.deepEqual([{ type: 'dir', name: 'a.png' }, { type: 'link', name: 'x' }, { type: 'file', name: 'A.PNG' }, { type: 'file', name: 'a.py' },
  { type: 'fifo', name: 'p' }].map(p.entryIcon), ['i-folder', 'i-link', 'i-image', 'i-file', 'i-file'])

// 设置密码 / 改密码：先在页面上拦住太短和两次不一样的
assert.equal(p.passwordProblem('short', 'short'), '密码至少 10 个字符')
assert.equal(p.passwordProblem('long enough one', 'long enough two'), '两次输入的密码不一样')
assert.equal(p.passwordProblem('long enough one', 'long enough one'), '')

// 全局配置表单 → 请求体：整数变成数字，别的原样交给后端去说明；配额统一成大写
assert.deepEqual(p.settingsBody({ every_minutes: ' 30 ', keep_all_days: '14', keep_daily_days: '60', keep_env: true, respect_gitignore: false, quota: ' 200g ' }),
  { every_minutes: 30, keep_all_days: 14, keep_daily_days: 60, keep_env: true, respect_gitignore: false, quota: '200G' })
const odd = p.settingsBody({ every_minutes: '', keep_all_days: '7.5', keep_daily_days: '-1', keep_env: false, respect_gitignore: true, quota: '' })
assert.deepEqual([odd.every_minutes, odd.keep_all_days, odd.keep_daily_days, odd.quota], ['', '7.5', '-1', ''])
assert.deepEqual(Object.keys(p.settingsBody({ every_minutes: 1, keep_all_days: 1, keep_daily_days: 1, quota: 'x', keep_all_days_floor: 1, min_interval_minutes: 1 })).sort(),
  ['every_minutes', 'keep_all_days', 'keep_daily_days', 'keep_env', 'quota', 'respect_gitignore'])

// 还没到期的「改短保留时间」：说清楚现在按什么执行、将来改成什么、怎么取消
assert.equal(p.pendingNote(null, { keep_all_days: 14, keep_daily_days: 60 }, 0), '')
const pend = p.pendingNote({ keep_all_days: 7, keep_daily_days: 30, effective_at: 1797242400 }, { keep_all_days: 14, keep_daily_days: 60 }, 1796637600)
assert.ok(pend.includes('改为：全部保留 7 天，每天一份保留 30 天') && pend.includes('仍按全部保留 14 天、每天一份保留 60 天执行') && pend.includes('想取消'))
console.log('ok')
