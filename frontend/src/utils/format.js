// 金额 / 百分比 / 价格的唯一格式化口径（HoldingsTable、Orders、Reconcile 共用）。
// 约定：无有效值一律显示「—」；带符号变体的负号用 U+2212，和 Reconcile 原有观感一致。

const EMPTY = '—'
const MINUS = '\u2212'

/** null / undefined / '' / NaN / Infinity → null，其余转数字 */
function toNum(v) {
  if (v === null || v === undefined) return null
  if (typeof v === 'string' && v.trim() === '') return null
  const n = Number(v)
  return Number.isFinite(n) ? n : null
}

/** 小数位兜底：Intl 只接受 0–20 的整数 */
function normDigits(digits) {
  return Number.isInteger(digits) && digits >= 0 && digits <= 20 ? digits : 2
}

/** 千分位正文；调用方只传绝对值，符号自己拼，避免出现「¥-」 */
function amountText(abs, digits) {
  return abs.toLocaleString('zh-CN', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
    useGrouping: true,
  })
}

/** 百分数正文：不带千分位（12,345.00% 不是常见写法） */
function pctText(abs, digits) {
  return (abs * 100).toLocaleString('zh-CN', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
    useGrouping: false,
  })
}

/** 四舍五入后全是 0（如 -0.001 → "0.00"）时不再挂符号 */
function isZero(text) {
  return !/[1-9]/.test(text)
}

/**
 * 金额：¥1,234.56；无效值 → —
 * @param {number|string|null|undefined} v
 * @param {number} [digits=2]
 */
export function fmtMoney(v, digits = 2) {
  const n = toNum(v)
  if (n === null) return EMPTY
  const d = normDigits(digits)
  const text = amountText(Math.abs(n), d)
  const sign = n < 0 && !isZero(text) ? '-' : ''
  return `${sign}¥${text}`
}

/**
 * 带符号金额：+¥1,234.56 / −¥1,234.56（U+2212）；0 → ¥0.00，无效值 → —
 * @param {number|string|null|undefined} v
 * @param {number} [digits=2]
 */
export function fmtSignedMoney(v, digits = 2) {
  const n = toNum(v)
  if (n === null) return EMPTY
  const d = normDigits(digits)
  const text = amountText(Math.abs(n), d)
  if (isZero(text)) return `¥${text}`
  return `${n > 0 ? '+' : MINUS}¥${text}`
}

/**
 * 比例 → 百分比：0.5 → 50.00%；无效值 → —
 * @param {number|string|null|undefined} v 比例（不是已经乘过 100 的数）
 * @param {number} [digits=2]
 */
export function fmtPct(v, digits = 2) {
  const n = toNum(v)
  if (n === null) return EMPTY
  const d = normDigits(digits)
  const text = pctText(Math.abs(n), d)
  const sign = n < 0 && !isZero(text) ? '-' : ''
  return `${sign}${text}%`
}

/**
 * 带符号百分比：+1.23% / −1.23%（U+2212）；0 → 0.00%，无效值 → —
 * @param {number|string|null|undefined} v 比例
 * @param {number} [digits=2]
 */
export function fmtSignedPct(v, digits = 2) {
  const n = toNum(v)
  if (n === null) return EMPTY
  const d = normDigits(digits)
  const text = pctText(Math.abs(n), d)
  if (isZero(text)) return `${text}%`
  return `${n > 0 ? '+' : MINUS}${text}%`
}

/**
 * 价格：¥1,439.98；ETF 传 digits=3 → ¥0.749；无效值 → —
 * @param {number|string|null|undefined} v
 * @param {number} [digits=2]
 */
export function fmtNum(v, digits = 2) {
  const n = toNum(v)
  if (n === null) return EMPTY
  const d = normDigits(digits)
  const text = amountText(Math.abs(n), d)
  const sign = n < 0 && !isZero(text) ? '-' : ''
  return `${sign}${text}`
}

export function fmtPrice(v, digits = 2) {
  return fmtMoney(v, digits)
}

// 沪市 51/56/58/50、深市 15/16 开头的是基金（ETF/LOF），价格按 3 位小数
const FUND_PREFIXES = ['51', '56', '58', '15', '16', '50']

/**
 * 按代码判断价格小数位：基金 3 位，个股 2 位；undefined/空 → 2
 * @param {string|number|null|undefined} code
 * @returns {2|3}
 */
export function digitsOf(code) {
  if (code === null || code === undefined) return 2
  const s = String(code).trim()
  return FUND_PREFIXES.some(p => s.startsWith(p)) ? 3 : 2
}
