// 纯函数单测：src/utils/errors.js（errBrief —— 把错误压成一句能显示给人看的话）
// 运行：npm test（等价于 node --test "tests/**/*.test.js"）
//
// 约定（与源码一致）：
//   1. e 为 falsy → ''
//   2. 优先 e.response.data.detail：非空字符串直接用；对象则 JSON.stringify
//   3. 否则 e.message，再否则 String(e)
//   4. 空白折叠成单空格
//   5. 超过 max 截断并补 '…'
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
