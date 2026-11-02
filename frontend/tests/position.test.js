// 纯函数单测：src/utils/position.js
// 运行：npm test（等价于 node --test "tests/**/*.test.js"）
//
// 断言按 Positions.vue:184-194 的源码实际行为写：
//   · t1Note 无冻结时返回空串（不是「全部可卖」，模板有 v-if 控制，压根不渲染）；
//   · 「全部可卖」和「买入日 YYYY-MM-DD，这 N 股按 T+1 明日才可卖」是 t1Tip
//     （悬浮提示）的文案，属于视图层，未抽到本模块；
//   · buy_date 不是今天时，t1Note 只给「T+1 冻结中」。
import { test } from 'node:test'
import assert from 'node:assert/strict'

import { t1Locked, t1IsToday, t1Note } from '../src/utils/position.js'

const pad2 = n => String(n).padStart(2, '0')
// 与实现同口径：本地时区的 YYYY-MM-DD
const localDay = d => `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`
const nDaysAgo = n => new Date(new Date().getFullYear(), new Date().getMonth(), new Date().getDate() - n, 12, 0, 0)

const TODAY = new Date()
const TODAY_ISO = localDay(TODAY)

test('全部可卖：quantity=1000, available=1000 → t1Locked=0、t1Note 为空串', () => {
  const pos = { quantity: 1000, available: 1000 }
  assert.equal(t1Locked(pos), 0)
  assert.equal(t1Note(pos), '')
  assert.equal(t1IsToday(pos), false, '没有 buy_date 不能算今日买入')
})

test('今日买入：quantity=1000, available=600, buy_date=今天 → 冻结 400、文案含「今日买入 400 股」', () => {
  const pos = { quantity: 1000, available: 600, buy_date: TODAY_ISO }
  assert.equal(t1Locked(pos), 400)
  assert.equal(t1IsToday(pos, TODAY), true)
  assert.equal(t1Note(pos, TODAY), '今日买入 400 股，明日可卖')
  assert.ok(t1Note(pos, TODAY).includes('今日买入 400 股'))
})

test('当日 00:30（东八区会被 toISOString 截成前一天）仍判定为今日', () => {
  const early = new Date(TODAY.getFullYear(), TODAY.getMonth(), TODAY.getDate(), 0, 30, 0)
  const pos = { quantity: 1000, available: 600, buy_date: localDay(early) }
  assert.equal(t1IsToday(pos, early), true, '「今天」必须按本地日期，不能按 UTC')
  assert.equal(t1Note(pos, early), '今日买入 400 股，明日可卖')
})

test('7 天前买入：t1IsToday=false，文案含「T+1」且不写「今日买入」', () => {
  const pos = { quantity: 1000, available: 600, buy_date: localDay(nDaysAgo(7)) }
  assert.equal(t1IsToday(pos, TODAY), false)
  assert.equal(t1Note(pos, TODAY), 'T+1 冻结中')
  assert.ok(t1Note(pos, TODAY).includes('T+1'))
  assert.ok(!t1Note(pos, TODAY).includes('今日买入'))
})

test('无 buy_date 且有冻结：只给「T+1 冻结中」，不抛错', () => {
  const pos = { quantity: 1000, available: 400 }
  assert.equal(t1Locked(pos), 600)
  let note
  assert.doesNotThrow(() => { note = t1Note(pos, TODAY) })
  assert.equal(note, 'T+1 冻结中')
  assert.ok(!note.includes('今日买入'))
  assert.equal(t1IsToday(pos, TODAY), false)
})

test('available 大于 quantity（脏数据）→ t1Locked=0、t1Note 为空串', () => {
  const pos = { quantity: 100, available: 300, buy_date: TODAY_ISO }
  assert.equal(t1Locked(pos), 0)
  assert.equal(t1Note(pos, TODAY), '')
})

test('pos 为空对象 → t1Locked=0、t1Note 为空串，不抛错', () => {
  assert.equal(t1Locked({}), 0)
  assert.equal(t1Note({}), '')
  assert.equal(t1IsToday({}), false)
})

test('buy_date 是 ISO 时间串 / Date：都按日期前 10 位比较', () => {
  const isoTime = `${TODAY_ISO}T09:30:00`
  assert.equal(t1IsToday({ buy_date: isoTime }, TODAY), true)
  assert.equal(t1Note({ quantity: 1000, available: 700, buy_date: isoTime }, TODAY), '今日买入 300 股，明日可卖')

  assert.equal(t1IsToday({ buy_date: TODAY }, TODAY), true, 'Date 入参按本地日历日处理')
  assert.equal(t1IsToday({ buy_date: nDaysAgo(1) }, TODAY), false)
  assert.equal(t1IsToday({ buy_date: new Date('invalid') }, TODAY), false, '无效 Date 不应算今日')
})

test('today 可注入：同一份数据随注入日期切换判定', () => {
  const buy = localDay(nDaysAgo(3))
  const pos = { quantity: 1000, available: 600, buy_date: buy }
  assert.equal(t1IsToday(pos, nDaysAgo(3)), true)
  assert.equal(t1Note(pos, nDaysAgo(3)), '今日买入 400 股，明日可卖')
  assert.equal(t1IsToday(pos, TODAY), false)
  assert.equal(t1Note(pos, TODAY), 'T+1 冻结中')
})

test('数量字段是字符串也能算（接口偶尔返回字符串）', () => {
  const pos = { quantity: '1000', available: '600', buy_date: TODAY_ISO }
  assert.equal(t1Locked(pos), 400)
  assert.equal(t1Note(pos, TODAY), '今日买入 400 股，明日可卖')
})
