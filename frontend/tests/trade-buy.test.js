// 纯函数单测：src/utils/trade.js 的 validateBuy（买入表单校验）
// 运行：npm test（等价于 node --test "tests/**/*.test.js"）
//
// 口径来源：
//   · 整手：config.yaml:91 lot_size=100（最小交易单位）；模拟撮合
//     backend/engine/paper.py:33 用 _round_lot（paper.py:211-212）向下取整到手，
//     不足一手在 paper.py:34-35 拒单 —— 前端提前拦下非整手，避免静默少买；
//   · 费用：佣金 = max(金额 × 0.0003, 5)，仅买入、无印花税
//     （Trade.vue:390-392 默认值 / backend/engine/paper.py:92-105）。
import { test } from 'node:test'
import assert from 'node:assert/strict'

import { validateBuy } from '../src/utils/trade.js'

// ---------------------------------------------------------------------------
// 合法单
// ---------------------------------------------------------------------------

test('合法买单：6 位代码 + 正价格 + 整手 + 资金充足 → ok，error 为空串', () => {
  const r = validateBuy({ code: '512480', price: 0.812, qty: 100, cash: 1000 })
  assert.deepEqual(r, { ok: true, error: '' })

  // 金额 = 81.2，佣金 = max(0.02436, 5) = 5，合计 86.2，远低于 1000
  assert.equal(validateBuy({ code: '600519', price: 1500, qty: 100, cash: 200000 }).ok, true)
})

test('代码允许数字类型（接口偶尔给 number），前后空格可容忍', () => {
  assert.equal(validateBuy({ code: 600519, price: 10, qty: 100, cash: 2000 }).ok, true)
  assert.equal(validateBuy({ code: ' 512480 ', price: 10, qty: 100, cash: 2000 }).ok, true)
})

// ---------------------------------------------------------------------------
// 代码：必须 6 位数字
// ---------------------------------------------------------------------------

test('代码非 6 位数字 → 拦截', () => {
  for (const bad of ['', null, undefined, '51248', '5124800', '60051a', '600 519', '60051.']) {
    const r = validateBuy({ code: bad, price: 10, qty: 100, cash: 2000 })
    assert.equal(r.ok, false, `code=${JSON.stringify(bad)} 不应通过`)
    assert.equal(r.error, '请填写 6 位股票代码')
  }
})

// ---------------------------------------------------------------------------
// 价格：> 0
// ---------------------------------------------------------------------------

test('价格为 0 / 空 / 非数字 / 负数 → 拦截', () => {
  for (const bad of [0, '0', null, undefined, '', 'abc', -1, '-0.01']) {
    const r = validateBuy({ code: '512480', price: bad, qty: 100, cash: 2000 })
    assert.equal(r.ok, false, `price=${JSON.stringify(bad)} 不应通过`)
    assert.equal(r.error, '价格需大于 0')
  }
})

// ---------------------------------------------------------------------------
// 数量：正整数且为 100 的整数倍
// ---------------------------------------------------------------------------

test('数量非整手 / 非正整数 → 拦截', () => {
  for (const bad of [150, 250, 0, -100, 100.5, null, undefined, '', 'abc']) {
    const r = validateBuy({ code: '512480', price: 1, qty: bad, cash: 2000 })
    assert.equal(r.ok, false, `qty=${JSON.stringify(bad)} 不应通过`)
    assert.equal(r.error, '数量需为 100 的整数倍')
  }
})

test('lot 可覆盖：默认 100，传 200 时按 200 校验并出现在文案里', () => {
  const bad = validateBuy({ code: '600519', price: 10, qty: 300, cash: 100000, lot: 200 })
  assert.equal(bad.ok, false)
  assert.equal(bad.error, '数量需为 200 的整数倍')

  assert.deepEqual(
    validateBuy({ code: '600519', price: 10, qty: 400, cash: 100000, lot: 200 }),
    { ok: true, error: '' },
  )
})

// ---------------------------------------------------------------------------
// 资金：金额 + 佣金（含最低佣金）≤ cash
// ---------------------------------------------------------------------------

test('最低佣金边界：合计 1005，恰好 1005 通过，少 1 分拦截', () => {
  // price 10 × 100 股 = 1000；佣金 max(0.3, 5) = 5 → 合计 1005
  assert.deepEqual(
    validateBuy({ code: '600519', price: 10, qty: 100, cash: 1005 }),
    { ok: true, error: '' },
    '恰好等于可用资金应通过',
  )

  const short = validateBuy({ code: '600519', price: 10, qty: 100, cash: 1004.99 })
  assert.equal(short.ok, false)
  assert.equal(short.error, '超出可用资金（还差 ¥0.01）')
})

test('佣金率边界：10 万金额按 0.0003 收 30 元，正好 100030 通过', () => {
  // price 100 × 1000 股 = 100000；佣金 max(30, 5) = 30 → 合计 100030
  assert.deepEqual(
    validateBuy({ code: '600519', price: 100, qty: 1000, cash: 100030 }),
    { ok: true, error: '' },
  )

  const short = validateBuy({ code: '600519', price: 100, qty: 1000, cash: 100029.5 })
  assert.equal(short.ok, false)
  assert.equal(short.error, '超出可用资金（还差 ¥0.50）')
})

test('浮点乘积不误判：0.812 × 300 恰好够时通过', () => {
  // 金额 = 243.59999999999997，佣金 5，round2 后合计 248.6
  assert.deepEqual(
    validateBuy({ code: '512480', price: 0.812, qty: 300, cash: 248.6 }),
    { ok: true, error: '' },
  )
})

test('cash 缺失（实盘没有前端可用资金）→ 跳过资金校验，其余规则照常', () => {
  assert.deepEqual(
    validateBuy({ code: '600519', price: 1500, qty: 100, cash: null }),
    { ok: true, error: '' },
  )
  assert.deepEqual(
    validateBuy({ code: '600519', price: 1500, qty: 100 }),
    { ok: true, error: '' },
  )
  // 但代码 / 价格 / 整手仍然要过
  assert.equal(validateBuy({ code: '60051', price: 1500, qty: 100, cash: null }).ok, false)
})
