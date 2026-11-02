// 边界用例单测：src/utils/format.js 与 src/utils/position.js
// 覆盖范围：format 的 digitsOf / fmtPrice / fmtPct / fmtSignedPct / fmtMoney /
// fmtSignedMoney / fmtNum 的零值、负值、极端小数位、>100% 与无效入参；position 的
// t1Locked / t1IsToday / t1Note 在 quantity / available / buy_date 缺失、
// quantity=0、available ≥ quantity 与跨日边界（今天 / 昨天 / 7 天前 / 跨月）下的行为。
// position 的「今天」全部注入固定日期，断言不随真实日期漂移。
// 运行：npm test（等价于 node --test "tests/**/*.test.js"）
import { test } from 'node:test'
import assert from 'node:assert/strict'

import {
  fmtMoney,
  fmtSignedMoney,
  fmtPct,
  fmtSignedPct,
  fmtPrice,
  fmtNum,
  digitsOf,
} from '../src/utils/format.js'
import { t1Locked, t1IsToday, t1Note } from '../src/utils/position.js'

const DASH = '—'
const MINUS = '\u2212' // U+2212，不是 ASCII 的 '-'

// ---------------------------------------------------------------------------
// format.js
// ---------------------------------------------------------------------------

test('digitsOf: ETF 3 位 / 个股 2 位 / 空值回落 2 位', () => {
  assert.equal(digitsOf('510300'), 3, '沪市 51 开头是 ETF')
  assert.equal(digitsOf('600519'), 2, '沪市主板个股')
  assert.equal(digitsOf('000001'), 2, '深市 00 开头是个股，不是基金')
  assert.equal(digitsOf('159915'), 3, '深市 15 开头是 ETF')

  // 空值一律回落到 2 位
  assert.equal(digitsOf(''), 2)
  assert.equal(digitsOf(null), 2)
  assert.equal(digitsOf(undefined), 2)
  assert.equal(digitsOf('   '), 2, '纯空白串也回落 2 位')

  // 数字型代码与带前后空白的字符串
  assert.equal(digitsOf(510300), 3)
  assert.equal(digitsOf(' 510300 '), 3)
})

test('fmtPrice: 0 / 负数 / digits 0-4', () => {
  assert.equal(fmtPrice(0), '¥0.00')
  assert.equal(fmtPrice(0, 0), '¥0')
  assert.equal(fmtPrice(0, 3), '¥0.000')

  assert.equal(fmtPrice(-0.749, 3), '-¥0.749')
  assert.equal(fmtPrice(-10.5, 0), '-¥11')
  assert.equal(fmtPrice(-0.0001, 3), '¥0.000', '四舍五入到 0 的小负数不挂负号')

  assert.equal(fmtPrice(1.5, 0), '¥2')
  assert.equal(fmtPrice(1.23456, 1), '¥1.2')
  assert.equal(fmtPrice(1.23456, 2), '¥1.23')
  assert.equal(fmtPrice(1.23456, 3), '¥1.235')
  assert.equal(fmtPrice(1.23456, 4), '¥1.2346')
})

test('fmtPrice: null / undefined / 空串 / NaN → —', () => {
  for (const bad of [null, undefined, '', NaN]) {
    assert.equal(fmtPrice(bad), DASH, `fmtPrice(${String(bad)})`)
  }
  assert.equal(fmtPrice('', 3), DASH)
  assert.equal(fmtPrice(NaN, 3), DASH)
})

test('fmtPct / fmtSignedPct: 0、正负、digits 0 与 2', () => {
  assert.equal(fmtPct(0), '0.00%')
  assert.equal(fmtPct(0, 0), '0%')
  assert.equal(fmtSignedPct(0), '0.00%')
  assert.equal(fmtSignedPct(0, 0), '0%', '零不挂正负号')
  assert.ok(!fmtSignedPct(0).includes('+'))
  assert.ok(!fmtSignedPct(0).includes(MINUS))

  assert.equal(fmtPct(0.0123), '1.23%')
  assert.equal(fmtPct(-0.0123), '-1.23%', '无符号版本用 ASCII 负号')
  assert.equal(fmtSignedPct(0.0123), '+1.23%')
  assert.equal(fmtSignedPct(-0.0123, 2), `${MINUS}1.23%`)

  assert.equal(fmtPct(0.1234, 0), '12%')
  assert.equal(fmtSignedPct(0.1234, 0), '+12%')
  assert.equal(fmtSignedPct(-0.2, 0), `${MINUS}20%`)
  assert.equal(fmtPct(0.1234, 2), fmtPct(0.1234), '显式 2 位等价于默认值')
})

test('fmtPct / fmtSignedPct: >100% 的极端值', () => {
  assert.equal(fmtPct(2.5), '250.00%')
  assert.equal(fmtSignedPct(2.5), '+250.00%')
  assert.equal(fmtPct(-2.5), '-250.00%')
  assert.equal(fmtSignedPct(-2.5), `${MINUS}250.00%`)
  assert.equal(fmtSignedPct(-2.5).charCodeAt(0), 0x2212, '负号必须是 U+2212')

  assert.equal(fmtPct(12.3456), '1234.56%', '百分比不带千分位')
})

test('fmtPct / fmtSignedPct: 无效值 → —', () => {
  for (const bad of [null, undefined, '', NaN]) {
    assert.equal(fmtPct(bad), DASH, `fmtPct(${String(bad)})`)
    assert.equal(fmtSignedPct(bad), DASH, `fmtSignedPct(${String(bad)})`)
  }
})

test('fmtMoney / fmtSignedMoney: 千分位、负数、0、null', () => {
  assert.equal(fmtMoney(1234567.891), '¥1,234,567.89')
  assert.equal(fmtMoney(-1234.5), '-¥1,234.50')
  assert.equal(fmtMoney(-1234.5, 0), '-¥1,235')
  assert.equal(fmtMoney(0), '¥0.00')
  assert.equal(fmtMoney(null), DASH)
  assert.equal(fmtMoney(undefined), DASH)

  assert.equal(fmtSignedMoney(1234567.891), '+¥1,234,567.89')
  assert.equal(fmtSignedMoney(-1234.5), `${MINUS}¥1,234.50`)
  assert.equal(fmtSignedMoney(-1234.5).charCodeAt(0), 0x2212)
  assert.equal(fmtSignedMoney(0), '¥0.00')
  assert.equal(fmtSignedMoney(null), DASH)
  assert.equal(fmtSignedMoney(undefined), DASH)
})

test('fmtMoney / fmtSignedMoney: 四舍五入到 0 的小额不挂符号', () => {
  assert.equal(fmtMoney(-0.004), '¥0.00')
  assert.equal(fmtSignedMoney(-0.001), '¥0.00')
  assert.equal(fmtSignedMoney(0.001), '¥0.00')
  assert.ok(!fmtSignedMoney(-0.001).includes(MINUS))
})

test('fmtNum: 0、极大数、digits 0', () => {
  assert.equal(fmtNum(0), '0.00')
  assert.equal(fmtNum(0, 0), '0')
  assert.equal(fmtNum(-0.001), '0.00', '负零不显示 -')
  assert.equal(fmtNum(1e15), '1,000,000,000,000,000.00')
  assert.equal(fmtNum(1e15, 0), '1,000,000,000,000,000')
  assert.equal(fmtNum(1234567.891, 0), '1,234,568')
  assert.equal(fmtNum(null), DASH)
  assert.equal(fmtNum(undefined), DASH)
  assert.equal(fmtNum(NaN), DASH)
})

// ---------------------------------------------------------------------------
// position.js
// ---------------------------------------------------------------------------

// 固定「今天」= 本地 2026-11-02 12:00。所有 position 断言都注入它，
// 不读真实系统日期，因此不会随运行日期漂移。
const FIXED_TODAY = new Date(2026, 10, 2, 12, 0, 0)
const FIXED_DAY = '2026-11-02'

test('字段缺失：quantity / available / buy_date 缺省与空值', () => {
  assert.equal(t1Locked({}), 0)
  assert.equal(t1Locked({ quantity: 1000 }), 1000, 'available 缺失按 0 处理')
  assert.equal(t1Locked({ available: 1000 }), 0, 'quantity 缺失按 0 处理')
  assert.equal(t1Locked({ quantity: 0 }), 0)

  assert.equal(t1IsToday({}, FIXED_TODAY), false)
  assert.equal(t1IsToday({ buy_date: '' }, FIXED_TODAY), false)
  assert.equal(t1IsToday({ buy_date: null }, FIXED_TODAY), false)

  assert.equal(t1Note({}), '')
  assert.equal(t1Note({ quantity: 1000 }, FIXED_TODAY), 'T+1 冻结中', '有冻结但无买入日')
  assert.equal(t1Note({ quantity: 1000, available: 1000 }, FIXED_TODAY), '')
})

test('quantity=0：t1Locked=0、t1Note 为空串', () => {
  assert.equal(t1Locked({ quantity: 0, available: 0 }), 0)
  assert.equal(t1Locked({ quantity: 0, available: 100 }), 0, 'available > quantity 也按 0')
  assert.equal(t1Note({ quantity: 0, available: 0, buy_date: FIXED_DAY }, FIXED_TODAY), '')
  assert.equal(t1IsToday({ quantity: 0, buy_date: FIXED_DAY }, FIXED_TODAY), true, '判定只看买入日')
})

test('available ≥ quantity（含相等与脏数据）：t1Locked=0、t1Note 为空串', () => {
  assert.equal(t1Locked({ quantity: 100, available: 100 }), 0)
  assert.equal(t1Locked({ quantity: 100, available: 300 }), 0)
  assert.equal(t1Note({ quantity: 100, available: 100, buy_date: FIXED_DAY }, FIXED_TODAY), '')
  assert.equal(t1Note({ quantity: 100, available: 300 }, FIXED_TODAY), '')
})

test('跨天边界：今天 / 昨天 / 7 天前（today 注入，不随真实日期漂移）', () => {
  const base = { quantity: 1000, available: 600 }

  assert.equal(t1IsToday({ ...base, buy_date: FIXED_DAY }, FIXED_TODAY), true)
  assert.equal(t1Note({ ...base, buy_date: FIXED_DAY }, FIXED_TODAY), '今日买入 400 股，明日可卖')

  assert.equal(t1IsToday({ ...base, buy_date: '2026-11-01' }, FIXED_TODAY), false, '昨天不算今天')
  assert.equal(t1Note({ ...base, buy_date: '2026-11-01' }, FIXED_TODAY), 'T+1 冻结中')

  assert.equal(t1IsToday({ ...base, buy_date: '2026-10-26' }, FIXED_TODAY), false, '7 天前不算今天')
  assert.equal(t1Note({ ...base, buy_date: '2026-10-26' }, FIXED_TODAY), 'T+1 冻结中')
  assert.ok(!t1Note({ ...base, buy_date: '2026-10-26' }, FIXED_TODAY).includes('今日买入'))
})

test('跨月 / 跨年边界按本地日历日比较', () => {
  const newYear = new Date(2026, 0, 1, 12, 0, 0) // 2026-01-01
  const pos = { quantity: 1000, available: 600 }

  assert.equal(t1IsToday({ ...pos, buy_date: '2026-01-01' }, newYear), true)
  assert.equal(t1IsToday({ ...pos, buy_date: '2025-12-31' }, newYear), false, '跨年不等于今天')

  const monthStart = new Date(2026, 11, 1, 12, 0, 0) // 2026-12-01
  assert.equal(t1IsToday({ ...pos, buy_date: '2026-12-01' }, monthStart), true)
  assert.equal(t1IsToday({ ...pos, buy_date: '2026-11-30' }, monthStart), false, '跨月不等于今天')
})

test('buy_date 是 Date / ISO 时间串时按本地日期比较', () => {
  assert.equal(t1IsToday({ buy_date: new Date(2026, 10, 2, 9, 30, 0) }, FIXED_TODAY), true)
  assert.equal(t1IsToday({ buy_date: '2026-11-02T23:59:59' }, FIXED_TODAY), true, '时间串取前 10 位')
  assert.equal(t1IsToday({ buy_date: '2026-11-01T23:59:59' }, FIXED_TODAY), false)
  assert.equal(t1IsToday({ buy_date: new Date('invalid') }, FIXED_TODAY), false, '无效 Date 不算今天')
  assert.equal(t1Note({ quantity: 1000, available: 700, buy_date: new Date(2026, 10, 2, 9, 30, 0) }, FIXED_TODAY), '今日买入 300 股，明日可卖')
})

test('today 注入不同日期时判定随之切换（同一份数据）', () => {
  const pos = { quantity: 1000, available: 600, buy_date: '2026-11-02' }
  assert.equal(t1IsToday(pos, new Date(2026, 10, 2, 8, 0, 0)), true)
  assert.equal(t1IsToday(pos, new Date(2026, 10, 3, 8, 0, 0)), false)
  assert.equal(t1Note(pos, new Date(2026, 10, 3, 8, 0, 0)), 'T+1 冻结中')
})
