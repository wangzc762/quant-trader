// 卖出侧纯函数：持仓 → 下拉选项 / 卖出请求体 / 表单校验
// （从 views/Trade.vue 内联实现原样抽出，口径与文案保持不变）
//
// 抽出来的原因：模拟盘和实盘走两套持仓字段，是长期没有单测覆盖的路径——
//   · 模拟盘：store.portfolio.positions，后端 Position 模型（backend/models.py:53）
//       stock_code / stock_name / quantity / available / cost_price /
//       current_price / profit_pct（比率，0.0123 = +1.23%）
//   · 实盘：GET /api/mysql/holdings，MySQL holdings 表原始行（docker/mysql/init.sql:5）
//       stock_code / stock_name / count / avg_cost / current_price /
//       change_pct（已经是百分数，3.2 = 3.2%），表里没有 available 列，
//       T+1 可卖量只能按 count 算。
// 两套字段都按 mode 取主字段，同时对另一套字段名留兜底：接口改名或调用方传错
// 分支时至少还能渲染出选项，而不是一整列 undefined。

const EMPTY_NAME = '-'

/** 数字兜底：null / undefined / '' / NaN / Infinity → null（不要用全局 isNaN） */
function toNumber(v) {
  if (v === null || v === undefined) return null
  if (typeof v === 'string' && v.trim() === '') return null
  const n = Number(v)
  return Number.isFinite(n) ? n : null
}

/** 数字兜底到指定默认值（缺省 0） */
function num(v, fallback = 0) {
  const n = toNumber(v)
  return n === null ? fallback : n
}

/** 取第一个有值的字段（跳过 null / undefined / 空串，保留 0 —— 0 是合法数值） */
function pick(...vals) {
  for (const v of vals) {
    if (v !== null && v !== undefined && v !== '') return v
  }
  return undefined
}

/**
 * 价格缺失给 null 而不是 0：
 *   · 模板 fmtPrice(null) 渲染「—」，语义是「没有行情价」；
 *   · 「使用现价」按钮 :disabled="!selectedHolding?.price" 依靠它保持禁用。
 * 若给 0，会显示 ¥0.00 且按钮判断逻辑也随之改变。
 */
function priceOrNull(v) {
  return toNumber(v)
}

/**
 * 持仓 → 卖出下拉选项（模板直接消费的视图模型）。
 *
 * @param {Array<object>|null|undefined} positions 模拟盘 positions 或实盘 holdings 原始行
 * @param {'sim'|'real'} [mode='sim'] 持仓来源；除 'real' 外一律按模拟盘口径
 * @returns {Array<{
 *   code: string, name: string, quantity: number, available: number,
 *   cost: number, price: number|null, pnlPct: number, raw: object
 * }>} 入参不是数组时返回空数组；raw 保留原对象引用，方便调用方兜底查字段
 */
export function holdingOptions(positions, mode = 'sim') {
  const rows = Array.isArray(positions) ? positions : []
  const isReal = mode === 'real'

  return rows.map(raw => {
    const p = raw || {}
    const codeRaw = pick(p.stock_code, p.code)
    const code = codeRaw === undefined ? '' : String(codeRaw)
    const name = pick(p.stock_name, p.name) || code || EMPTY_NAME

    if (isReal) {
      return {
        code,
        name,
        // 实盘持仓表只有 count：总持仓即可卖（没有 T+1 冻结列）
        quantity: num(pick(p.count, p.quantity), 0),
        available: num(pick(p.available, p.available_qty, p.count), 0),
        cost: num(pick(p.avg_cost, p.cost_price), 0),
        price: priceOrNull(pick(p.current_price, p.price)),
        // 实盘 change_pct 已经是百分数，模板按 pnlPct / 100 交给 fmtSignedPct
        pnlPct: num(p.change_pct, 0),
        raw: p,
      }
    }

    return {
      code,
      name,
      quantity: num(p.quantity, 0),
      // 缺 available 不能回落成 quantity：T+1 未解锁的股数不可卖，宁可显示 0
      available: num(p.available, 0),
      cost: num(pick(p.cost_price, p.avg_cost), 0),
      price: priceOrNull(pick(p.current_price, p.price)),
      // 模拟盘 profit_pct 是比率；模板按 pnlPct / 100 渲染，所以这里 ×100 保持原口径
      pnlPct: num(p.profit_pct, 0) * 100,
      raw: p,
    }
  })
}

/**
 * 卖出请求体。键名必须与 backend/api/routes.py:433 POST /trade/sell 的
 * TradeRequest（backend/api/routes.py:368）对齐：
 *   code / quantity / price / mode / idempotency_key
 * 入参用 camelCase，出参用后端 snake_case。
 *
 * @param {{code?: string|number, quantity?: number|string, price?: number|null,
 *          mode?: string, idempotencyKey?: string|null}} [form]
 * @returns {{code: string, quantity: *, price: *, mode: *, idempotency_key?: string}}
 */
export function sellPayload({ code, quantity, price, mode, idempotencyKey } = {}) {
  const payload = {
    code: code === null || code === undefined ? '' : String(code),
    quantity,
    price,
    mode,
  }
  // 没有幂等键就不带这个字段（JSON.stringify 本来也会丢掉 undefined）
  if (idempotencyKey) payload.idempotency_key = idempotencyKey
  return payload
}

/**
 * 卖出表单校验。与 Trade.vue 原来的 canSell 同口径：
 * 数量 > 0、价格 > 0、数量 ≤ 可卖数量（选没选标的是视图层的事，这里不管 code）。
 *
 * @param {{quantity?: number|string|null, available?: number|string|null,
 *          price?: number|string|null}} [form]
 * @returns {{ok: boolean, reason: string}} ok=true 时 reason 为空串
 */
export function validateSell({ quantity, available, price } = {}) {
  const qty = toNumber(quantity)
  const avail = toNumber(available) ?? 0
  const px = toNumber(price)

  // 空串 / null / 非数字：v-model.number 在里面打字打到一半就是这种状态
  if (qty === null) return { ok: false, reason: '请输入卖出数量' }
  if (qty <= 0) return { ok: false, reason: '卖出数量必须大于 0' }
  if (qty > avail) return { ok: false, reason: `超过可卖数量（可卖 ${avail} 股）` }
  // 价格为 0 / 空：后端会拒绝（routes.py:382 要求有限正数），前端先拦
  if (px === null || px <= 0) return { ok: false, reason: '请输入卖出价格' }

  return { ok: true, reason: '' }
}

// 买入费用口径：与 Trade.vue 的 buyCost（默认值见 Trade.vue:390-392）及
// backend/engine/paper.py:92-105 一致——佣金 = max(金额 × 0.0003, 5)，买入无印花税。
const BUY_COMMISSION_RATE = 0.0003
const BUY_COMMISSION_MIN = 5

/** 金额按分四舍五入，与后端 _calc_cost 的 round(..., 2) / 视图 r2 同口径 */
function round2(v) {
  return Math.round(v * 100) / 100
}

/**
 * 买入表单校验（纯函数，按钮禁用与提交前共用）。
 *
 * 规则：
 *   · 代码必须是 6 位数字（[0-9]，不含空格/小数点）；
 *   · 价格必须是有限正数；
 *   · 数量必须是正整数且为 lot（默认 100）的整数倍。后端模拟撮合按
 *     paper.py:33 的 _round_lot 向下取整到手（不足一手在 paper.py:34-35 拒单），
 *     前端提前拦下，避免用户填 150 股却只成交 100 股；
 *   · 金额 + 佣金（仅买入，无印花税）不能超过可用资金 cash。
 *     cash 为 null/undefined 时不校验（实盘账户没有前端可读的可用资金）。
 *
 * @param {{code?: string|number|null, price?: number|string|null,
 *          qty?: number|string|null, cash?: number|string|null,
 *          lot?: number|string}} [form]
 * @returns {{ok: boolean, error: string}} ok=true 时 error 为空串
 */
export function validateBuy({ code, price, qty, cash, lot = 100 } = {}) {
  // 数字型代码（部分接口给 number）转字符串再判长度，600519 也当合法
  const codeStr = code === null || code === undefined ? '' : String(code).trim()
  if (!/^\d{6}$/.test(codeStr)) return { ok: false, error: '请填写 6 位股票代码' }

  const px = toNumber(price)
  if (px === null || px <= 0) return { ok: false, error: '价格需大于 0' }

  const lotNum = toNumber(lot)
  const unit = lotNum !== null && lotNum > 0 ? lotNum : 100
  const q = toNumber(qty)
  if (q === null || q <= 0 || !Number.isInteger(q) || q % unit !== 0) {
    return { ok: false, error: `数量需为 ${unit} 的整数倍` }
  }

  // 实盘没有可读的可用资金（Trade.vue 的 simCash 在 real 模式为 null），不拦
  const available = toNumber(cash)
  if (available === null) return { ok: true, error: '' }

  const amount = px * q
  const commission = Math.max(amount * BUY_COMMISSION_RATE, BUY_COMMISSION_MIN)
  const total = round2(amount + commission)
  // 1e-6 容差：0.812 × 300 这类浮点乘积不能因为末位误差误判「恰好够」
  if (total > available + 1e-6) {
    return { ok: false, error: `超出可用资金（还差 ¥${round2(total - available).toFixed(2)}）` }
  }

  return { ok: true, error: '' }
}
