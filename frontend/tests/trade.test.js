// 纯函数单测：src/utils/trade.js
// 运行：npm test（等价于 node --test "tests/**/*.test.js"）
//
// 断言按 Trade.vue 抽走前的实际行为写：
//   · 模拟盘持仓走 stock_code / stock_name / quantity / available / cost_price /
//     current_price / profit_pct（比率），profit_pct 在视图里 ×100；
//   · 实盘持仓走 stock_code / stock_name / count / avg_cost / current_price /
//     change_pct（已是百分数），count 同时充当可卖量（holdings 表没有 available 列）；
//   · 卖出请求体键名对齐 backend/api/routes.py:368 的 TradeRequest。
import { test } from 'node:test'
import assert from 'node:assert/strict'

import { holdingOptions, sellPayload, validateSell } from '../src/utils/trade.js'

// 模拟盘：后端 Position 模型（backend/models.py:53）的字段
const SIM_ROWS = [
  {
    stock_code: '512480', stock_name: '半导体ETF',
    quantity: 1000, available: 600,
    cost_price: 0.749, current_price: 0.812, profit_pct: 0.0841,
  },
  {
    stock_code: '600519', stock_name: '',
    quantity: 100, available: 0,
    cost_price: 1500, current_price: null, profit_pct: 0,
  },
]

// 实盘：MySQL holdings 原始行（docker/mysql/init.sql:5）的字段
const REAL_ROWS = [
  {
    id: 1, module: '手动', stock_code: '510300', stock_name: '沪深300ETF',
    count: 500, avg_cost: 3.9212, current_price: 4.012, change_pct: 2.32,
  },
  {
    id: 2, module: '手动', stock_code: 159915, stock_name: '',
    count: 0, avg_cost: 2.1, current_price: 1.98, change_pct: -5.69,
  },
]

// ---------------------------------------------------------------------------
// holdingOptions：两套字段名
// ---------------------------------------------------------------------------

test('模拟盘持仓：cost_price / quantity / available / profit_pct 映射正确', () => {
  const [etf] = holdingOptions(SIM_ROWS, 'sim')

  assert.equal(etf.code, '512480')
  assert.equal(etf.name, '半导体ETF')
  assert.equal(etf.quantity, 1000)
  assert.equal(etf.available, 600)
  assert.equal(etf.cost, 0.749)
  assert.equal(etf.price, 0.812)
  // 模拟盘 profit_pct 是比率，视图按 pnlPct / 100 渲染 → 这里 ×100 保持原口径
  assert.equal(Number(etf.pnlPct.toFixed(4)), 8.41)
})

test('实盘持仓：count / avg_cost / change_pct 映射正确，代码统一转字符串', () => {
  const [etf, codeNum] = holdingOptions(REAL_ROWS, 'real')

  assert.equal(etf.code, '510300')
  assert.equal(etf.name, '沪深300ETF')
  assert.equal(etf.quantity, 500)
  assert.equal(etf.available, 500, 'holdings 表没有 available 列，可卖量按 count 算')
  assert.equal(etf.cost, 3.9212)
  assert.equal(etf.price, 4.012)
  // 实盘 change_pct 已是百分数，不能再 ×100
  assert.equal(etf.pnlPct, 2.32)

  assert.equal(codeNum.code, '159915', '数字型代码要转成字符串，否则 select 的 v-model 对不上')
  assert.equal(codeNum.pnlPct, -5.69)
})

test('实盘字段名兜底：没有 count / avg_cost 时读 quantity / cost_price', () => {
  const [row] = holdingOptions([{
    stock_code: '600000', stock_name: '浦发银行',
    quantity: 300, available_qty: 200,
    cost_price: 8.5, price: 8.9,
  }], 'real')

  assert.equal(row.quantity, 300)
  assert.equal(row.available, 200, 'available_qty 是另一套命名，兜底要认得')
  assert.equal(row.cost, 8.5)
  assert.equal(row.price, 8.9)
})

test('名称缺失回落代码，代码也缺失回落 -；raw 保留原对象引用', () => {
  const [, blank] = holdingOptions(SIM_ROWS, 'sim')
  assert.equal(blank.name, '600519', 'stock_name 为空串时回落 stock_code')
  assert.equal(blank.raw, SIM_ROWS[1], 'raw 必须是原对象，方便调用方兜底查字段')

  const [empty] = holdingOptions([{}], 'sim')
  assert.equal(empty.code, '')
  assert.equal(empty.name, '-')
  assert.equal(empty.quantity, 0)
  assert.equal(empty.available, 0)
  assert.equal(empty.cost, 0)
  assert.equal(empty.price, null)
  assert.equal(empty.pnlPct, 0)
})

test('available=0：持仓保留在下拉里，但可卖量为 0（不能回落成 quantity）', () => {
  const [, frozen] = holdingOptions(SIM_ROWS, 'sim')
  assert.equal(frozen.available, 0)
  assert.equal(frozen.quantity, 100)

  // 缺 available 也不能当成「全部可卖」，T+1 冻结的股数不可卖
  const [noAvail] = holdingOptions([{ stock_code: '600036', quantity: 1000, cost_price: 10 }], 'sim')
  assert.equal(noAvail.available, 0)
})

test('字段缺失 / 空串 / 非数组：给安全默认值，不抛错', () => {
  assert.deepEqual(holdingOptions(null, 'sim'), [])
  assert.deepEqual(holdingOptions(undefined, 'real'), [])
  assert.deepEqual(holdingOptions('not-an-array', 'sim'), [])

  const [row] = holdingOptions([{
    stock_code: '000001', quantity: '', available: 'abc',
    cost_price: null, current_price: '', profit_pct: undefined,
  }], 'sim')
  assert.equal(row.quantity, 0)
  assert.equal(row.available, 0)
  assert.equal(row.cost, 0)
  assert.equal(row.price, null, '没有行情价给 null，模板渲染「—」且「使用现价」保持禁用')
  assert.equal(row.pnlPct, 0)
})

test('数量字段是字符串也能映射（接口偶尔返回字符串）', () => {
  const [row] = holdingOptions([{
    stock_code: '512480', stock_name: '半导体ETF',
    quantity: '1000', available: '600',
    cost_price: '0.749', current_price: '0.812', profit_pct: '0.05',
  }], 'sim')

  assert.equal(row.quantity, 1000)
  assert.equal(row.available, 600)
  assert.equal(row.cost, 0.749)
  assert.equal(row.price, 0.812)
  assert.equal(row.pnlPct, 5)
})

test('mode 缺省按模拟盘口径；只有明确传 real 才走实盘口径', () => {
  const [byDefault] = holdingOptions(SIM_ROWS)
  assert.equal(byDefault.code, '512480')
  assert.equal(byDefault.pnlPct, SIM_ROWS[0].profit_pct * 100)

  const [unknown] = holdingOptions(SIM_ROWS, 'SIM')
  assert.equal(unknown.pnlPct, SIM_ROWS[0].profit_pct * 100,
    '只有明确传 real 才走实盘口径')
})

// ---------------------------------------------------------------------------
// validateSell：数量 / 可卖量 / 价格
// ---------------------------------------------------------------------------

test('正常卖出：数量 ≤ 可卖且价格 > 0 → ok，reason 为空串', () => {
  assert.deepEqual(validateSell({ quantity: 100, available: 600, price: 0.812 }),
    { ok: true, reason: '' })
  // 全部卖出（数量正好等于可卖）也算合法
  assert.deepEqual(validateSell({ quantity: 600, available: 600, price: 0.812 }),
    { ok: true, reason: '' })
})

test('数量为空 / 非数字 → 提示输入数量', () => {
  for (const bad of ['', null, undefined, 'abc', '   ']) {
    const r = validateSell({ quantity: bad, available: 600, price: 1 })
    assert.equal(r.ok, false, `quantity=${JSON.stringify(bad)} 不应通过`)
    assert.equal(r.reason, '请输入卖出数量')
  }
})

test('数量为 0 / 负数 → 提示必须大于 0', () => {
  for (const bad of [0, -100, '0', '-1']) {
    const r = validateSell({ quantity: bad, available: 600, price: 1 })
    assert.equal(r.ok, false, `quantity=${JSON.stringify(bad)} 不应通过`)
    assert.equal(r.reason, '卖出数量必须大于 0')
  }
})

test('数量超过可卖 → 拦截，reason 带上可卖股数', () => {
  const r = validateSell({ quantity: 700, available: 600, price: 1 })
  assert.equal(r.ok, false)
  assert.equal(r.reason, '超过可卖数量（可卖 600 股）')
})

test('available=0 → 任何正数量都被拦截；available 缺失按 0 处理', () => {
  const zero = validateSell({ quantity: 100, available: 0, price: 1 })
  assert.equal(zero.ok, false)
  assert.equal(zero.reason, '超过可卖数量（可卖 0 股）')

  const missing = validateSell({ quantity: 100, price: 1 })
  assert.equal(missing.ok, false, '没有可用持仓时不能提交卖出')
  assert.equal(missing.reason, '超过可卖数量（可卖 0 股）')
})

test('价格为 0 / 空 / 非数字 → 拦截', () => {
  for (const bad of [0, null, undefined, '', 'abc', -1]) {
    const r = validateSell({ quantity: 100, available: 600, price: bad })
    assert.equal(r.ok, false, `price=${JSON.stringify(bad)} 不应通过`)
    assert.equal(r.reason, '请输入卖出价格')
  }
})

test('价格是数值字符串也能通过（v-model.number 偶尔留字符串）', () => {
  assert.deepEqual(validateSell({ quantity: '100', available: '600', price: '0.812' }),
    { ok: true, reason: '' })
})

// ---------------------------------------------------------------------------
// sellPayload：键名必须与后端 TradeRequest 一致
// ---------------------------------------------------------------------------

test('正常卖出 payload：键名 code / quantity / price / mode / idempotency_key', () => {
  const payload = sellPayload({
    code: '512480', quantity: 200, price: 0.8, mode: 'real', idempotencyKey: 'k-1',
  })

  assert.deepEqual(Object.keys(payload),
    ['code', 'quantity', 'price', 'mode', 'idempotency_key'])
  assert.deepEqual(payload, {
    code: '512480',
    quantity: 200,
    price: 0.8,
    mode: 'real',
    idempotency_key: 'k-1',
  })
  // executeSell 里就是 JSON.stringify(payload) 直接发出去
  assert.equal(JSON.stringify(payload),
    '{"code":"512480","quantity":200,"price":0.8,"mode":"real","idempotency_key":"k-1"}')
})

test('没有幂等键时不带 idempotency_key 字段', () => {
  const payload = sellPayload({ code: '600519', quantity: 100, price: 1500, mode: 'sim' })
  assert.deepEqual(Object.keys(payload), ['code', 'quantity', 'price', 'mode'])
})

test('数字型代码转字符串；空入参不抛错', () => {
  assert.equal(sellPayload({ code: 600519, quantity: 100, price: 1500, mode: 'sim' }).code,
    '600519')
  assert.deepEqual(sellPayload(), { code: '', quantity: undefined, price: undefined, mode: undefined })
})
