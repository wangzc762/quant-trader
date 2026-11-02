// T+1 可卖判定（从 views/Positions.vue 内联实现原样抽出，口径不变）
//
// available < quantity 不是「冻结故障」，而是 T+1：今天买入的那部分要等到下一个
// 交易日才能卖，差额 quantity - available 就是还没解锁的股数。
// buy_date 后端记的是「最新一笔买入日」（加仓时会更新），所以只有它等于今天
// 才能说「今日买入」；更早或没有记录时只写「T+1 冻结中」，不能谎称今天买的。

const pad2 = n => String(n).padStart(2, '0')

// 「今天」一律按本地时区的 YYYY-MM-DD 算。不要用 toISOString().slice(0, 10)：
// 那是 UTC 日期，东八区 0-8 点会差一天。
function localDay(date) {
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`
}

// buy_date 可能是 ISO 串（'2026-11-02' / '2026-11-02T09:30:00'）、Date，或缺省。
// 字符串沿用原来的 slice(0, 10) 比较；Date 按其本地日历日取。
function buyDay(pos) {
  const raw = pos.buy_date
  if (!raw) return ''
  if (raw instanceof Date) return Number.isNaN(raw.getTime()) ? '' : localDay(raw)
  return String(raw).slice(0, 10)
}

/** 冻结（明日才可卖）的股数。available > quantity 的脏数据按 0 处理。 */
export function t1Locked(pos) {
  return Math.max((pos.quantity || 0) - (pos.available || 0), 0)
}

/** 买入日是否为「今天」（本地时区）。today 可注入，便于测试。 */
export function t1IsToday(pos, today = new Date()) {
  const day = buyDay(pos)
  return !!day && day === localDay(today)
}

/**
 * 可卖量下方的 T+1 说明。无冻结返回空串——模板用 v-if="t1Locked(pos)" 控制渲染，
 * 此时这段说明根本不出现；「全部可卖」是 t1Tip（悬浮提示）的文案。
 */
export function t1Note(pos, today = new Date()) {
  const locked = t1Locked(pos)
  if (!locked) return ''
  return t1IsToday(pos, today) ? `今日买入 ${locked} 股，明日可卖` : 'T+1 冻结中'
}
