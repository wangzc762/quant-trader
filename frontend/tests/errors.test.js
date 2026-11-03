// 纯函数单测：src/utils/errors.js（errBrief —— 把错误压成一句能显示给人看的话）
// 运行：npm test（等价于 node --test "tests/**/*.test.js"）
//
// 约定（与源码一致）：
//   1. e 为 falsy → ''
//   2. 优先 e.response.data.detail：非空字符串直接用；对象则 JSON.stringify
//   3. 否则 e.message，再否则 String(e)
//   4. 空白折叠成单空格
//   5. 超过 max 截断并补 '…'
//   6. 有 e.config 且能取到 url 时，前面补「METHOD /api/path → 状态码」(2026-11-03)
//      - 路径只留 `/api...`：绝对 URL 的 origin、baseURL 前缀、query、hash 都丢掉
//      - 没有 config（或 config 拿不到 url）时不补状态码，文案与以前完全一致
import { test } from 'node:test'
import assert from 'node:assert/strict'

import { errBrief } from '../src/utils/errors.js'

// 造一个 axios 风格错误：{response:{data:{detail}}}
const axiosErr = detail => ({ response: { data: { detail } } })

test('falsy 输入：null / undefined（以及 0、空串、false）→ 空串', () => {
  assert.equal(errBrief(null), '')
  assert.equal(errBrief(undefined), '')
  // 源码是 `if (!e) return ''`，其余 falsy 值也走这条早退，不该崩
  for (const v of [0, '', false, NaN]) assert.equal(errBrief(v), '', `${JSON.stringify(v)} 应返回空串`)
})

test('字符串 detail：{response:{data:{detail:"boom"}}} → "boom"', () => {
  assert.equal(errBrief(axiosErr('boom')), 'boom')
  // 字符串 detail 两端空白被 trim，内部空白仍走折叠
  assert.equal(errBrief(axiosErr('  boom  ')), 'boom')
})

test('对象 detail：{response:{data:{detail:{a:1}}}} → 含 {"a":1} 的字符串', () => {
  const out = errBrief(axiosErr({ a: 1 }))
  assert.equal(typeof out, 'string')
  assert.ok(out.includes('{"a":1}'), `实际输出：${out}`)
  assert.equal(out, '{"a":1}')
  // 嵌套对象 / 数组也走 JSON.stringify
  assert.equal(errBrief(axiosErr({ a: [1, 2], b: { c: 'd' } })), '{"a":[1,2],"b":{"c":"d"}}')
})

test('无 detail 的 axios 风格错误：只有 message → 原样返回', () => {
  const e = { message: 'Request failed with status code 500' }
  assert.equal(errBrief(e), 'Request failed with status code 500')
  // response 存在但 data 里没有 detail，同样回落到 message
  assert.equal(errBrief({ message: 'Request failed with status code 500', response: { data: {} } }), 'Request failed with status code 500')
  assert.equal(errBrief({ message: 'Network Error', response: undefined }), 'Network Error')
})

test('普通 new Error("x") → "x"', () => {
  assert.equal(errBrief(new Error('x')), 'x')
  const e = new TypeError('bad type')
  assert.equal(errBrief(e), 'bad type')
})

test('空白折叠：{message:"a\\n\\n  b   c"} → "a b c"', () => {
  assert.equal(errBrief({ message: 'a\n\n  b   c' }), 'a b c')
  assert.equal(errBrief({ message: 'a\t\tb\r\nc' }), 'a b c')
  // detail 路径同样折叠
  assert.equal(errBrief(axiosErr('a\n\n  b   c')), 'a b c')
})

test('截断：200 个 x 传 max=10 → 长度 11、以 … 结尾、前 10 位是 10 个 x', () => {
  const out = errBrief({ message: 'x'.repeat(200) }, 10)
  assert.equal(out.length, 11, '10 个字符 + 省略号恰好 11')
  assert.ok(out.endsWith('…'), `实际输出：${out}`)
  assert.equal(out, 'x'.repeat(10) + '…')
  // 边界：恰好 max 个字符不截断；多 1 个才截断
  assert.equal(errBrief({ message: 'abcde' }, 5), 'abcde')
  assert.equal(errBrief({ message: 'abcdef' }, 5), 'abcde…')
})

test('非 Error 对象（{foo:1}，无 message / detail）→ String(e) 的结果，不抛异常', () => {
  assert.doesNotThrow(() => errBrief({ foo: 1 }))
  assert.equal(errBrief({ foo: 1 }), '[object Object]')
  assert.equal(errBrief([1, 2]), '1,2')
})

test('max=Infinity 不截断：长消息原样返回', () => {
  const long = 'x'.repeat(5000)
  const out = errBrief({ message: long }, Infinity)
  assert.equal(out, long)
  assert.equal(out.length, 5000)
  // 默认 max=120：121 字符会被截成 120 + '…'
  const over = 'y'.repeat(121)
  assert.equal(errBrief({ message: over }).length, 121)
  assert.equal(errBrief({ message: over }).endsWith('…'), true)
})

test('优先级与回落：detail 胜过 message；空 detail 回落到 message', () => {
  assert.equal(errBrief({ message: 'msg', response: { data: { detail: 'detail' } } }), 'detail')
  // 纯空白字符串 detail 被 trim 后为空 → 回落
  assert.equal(errBrief({ message: 'msg', response: { data: { detail: '   ' } } }), 'msg')
  // detail 不是字符串也不是对象（如数字）→ 回落
  assert.equal(errBrief({ message: 'msg', response: { data: { detail: 42 } } }), 'msg')
  // JSON.stringify 失败（循环引用）→ 回落而不是抛异常
  const circular = {}
  circular.self = circular
  const e = { message: 'circular detail', response: { data: { detail: circular } } }
  assert.doesNotThrow(() => errBrief(e))
  assert.equal(errBrief(e), 'circular detail')
})

// ---- 以下为「方法 + 路径」新增契约（2026-11-03）----

// 造一个真实的 axios 错误形状：config 里是 baseURL='/api' + 相对 url，response 带状态码
const axiosCfgErr = (config, status, detail) => ({
  config,
  response: { status, data: { detail } },
  message: `Request failed with status code ${status}`,
})

test('axios 500 带 config：补上「方法 路径 → 状态码」', () => {
  const e = axiosCfgErr({ method: 'get', url: '/screening', baseURL: '/api' }, 500, 'boom')
  assert.equal(errBrief(e), 'GET /api/screening → 500 boom')
  // POST + query：query 丢弃，只留路径
  assert.equal(
    errBrief(axiosCfgErr({ method: 'post', url: '/screen?mode=sim', baseURL: '/api' }, 422, 'bad')),
    'POST /api/screen → 422 bad',
  )
  // 方法大小写归一
  assert.equal(
    errBrief(axiosCfgErr({ method: 'Delete', url: '/alerts/7', baseURL: '/api' }, 500, 'x')),
    'DELETE /api/alerts/7 → 500 x',
  )
  // 有 config 但 response 没有 status（网络错误 / 超时）→ 只留方法+路径
  assert.equal(
    errBrief({ config: { method: 'get', url: '/nav', baseURL: '/api' }, message: 'Network Error' }),
    'GET /api/nav → Network Error',
  )
  // 截断仍以 max 为准：前缀保留，长消息尾巴被砍
  const long = errBrief(
    axiosCfgErr({ method: 'get', url: '/x', baseURL: '/api' }, 500, 'y'.repeat(200)),
    20,
  )
  assert.equal(long.length, 21)
  assert.ok(long.startsWith('GET /api/x → 500 '), `实际输出：${long}`)
  assert.ok(long.endsWith('…'))
})

test('无 config（非 axios 错误）：文案与以前完全一致，不补状态码', () => {
  // 只有 response 没有 config：旧行为就是只给 detail
  assert.equal(errBrief({ response: { status: 500, data: { detail: 'boom' } } }), 'boom')
  assert.equal(errBrief(new Error('Network Error')), 'Network Error')
  assert.equal(errBrief('plain string'), 'plain string')
  assert.equal(errBrief(undefined), '')
  // config 存在但取不到 url → 同样走原文案
  assert.equal(errBrief({ config: {}, response: { status: 500, data: { detail: 'boom' } } }), 'boom')
  assert.equal(errBrief({ config: { method: 'get' }, response: { status: 500, data: { detail: 'boom' } } }), 'boom')
})

test('config.url 是绝对 URL：剥掉 origin，只留 /api...，且不重复拼 baseURL', () => {
  // 绝对 URL + query
  assert.equal(
    errBrief(axiosCfgErr({ method: 'get', url: 'http://localhost:8000/api/screening?mode=sim', baseURL: '/api' }, 500, 'boom')),
    'GET /api/screening → 500 boom',
  )
  // https + 自定义域名 + 端口
  assert.equal(
    errBrief(axiosCfgErr({ method: 'put', url: 'https://quant.example.com:8443/api/settings/risk' }, 500, 'nope')),
    'PUT /api/settings/risk → 500 nope',
  )
  // baseURL 本身是绝对地址、url 是相对路径 → 拼完再剥 origin
  assert.equal(
    errBrief(axiosCfgErr({ method: 'get', url: '/mysql/stats', baseURL: 'http://127.0.0.1:8001/api' }, 503, 'down')),
    'GET /api/mysql/stats → 503 down',
  )
  // url 已含 /api，不应再拼一次 baseURL 出双份
  assert.equal(
    errBrief(axiosCfgErr({ method: 'get', url: '/api/alerts' }, 500, 'x')),
    'GET /api/alerts → 500 x',
  )
})

test('detail 是对象（pydantic 错误）：转 JSON，绝不出现 [object Object]', () => {
  const pydantic = [{ type: 'missing', loc: ['body', 'amount'], msg: 'Field required' }]
  const out = errBrief(axiosCfgErr({ method: 'post', url: '/mysql/deposit', baseURL: '/api' }, 422, pydantic))
  assert.equal(
    out,
    'POST /api/mysql/deposit → 422 [{"type":"missing","loc":["body","amount"],"msg":"Field required"}]',
  )
  assert.ok(!out.includes('[object Object]'), `实际输出：${out}`)
  // 对象 detail 且 message 本身是 '[object Object]' 时也不泄漏
  const e2 = {
    config: { method: 'post', url: '/backtest', baseURL: '/api' },
    message: '[object Object]',
    response: { status: 400, data: { detail: { message: 'bad payload' } } },
  }
  assert.equal(errBrief(e2), 'POST /api/backtest → 400 {"message":"bad payload"}')
  // 循环引用 detail（JSON.stringify 失败）→ 回落 message，仍带前缀且不抛异常
  const circular = {}
  circular.self = circular
  const e3 = {
    config: { method: 'get', url: '/logs', baseURL: '/api' },
    message: 'bad',
    response: { status: 500, data: { detail: circular } },
  }
  assert.doesNotThrow(() => errBrief(e3))
  assert.equal(errBrief(e3), 'GET /api/logs → 500 bad')
})
