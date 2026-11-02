// 标的类型 → 标签 / 颜色的唯一来源（Settings、Trade 等页面共用）。
// 六类颜色两两不同：v3 中间调，hk 不再与 etf_sector 撞色。
export const TYPE_META = {
  stock:        { label: 'A股个股', color: '#5b8def' },
  etf_broad:    { label: '宽基ETF', color: '#12a05c' },
  etf_strategy: { label: '策略ETF', color: '#f0ab3c' },
  etf_sector:   { label: '行业ETF', color: '#ff8a4c' },
  bond_convert: { label: '可转债',  color: '#a98bff' },
  hk:           { label: '港股通',  color: '#22c3dd' },
}

// 选股配置里的补充说明（A 股接口不含港股，故没有 hk）
const TYPE_DESC = {
  stock:        '沪深两市普通股',
  etf_broad:    '沪深300/中证500等',
  etf_strategy: '红利/低波/价值等',
  etf_sector:   '半导体/新能源等',
  bond_convert: '交易所上市可转债',
}

const FALLBACK_COLOR = '#8b95a7'

/**
 * 类型下拉/图例列表。
 * @param {boolean} includeHk 是否包含「港股通」（选股页传 false）
 * @returns {{value:string,label:string,color:string}[]}
 */
export function typeOptions(includeHk = true) {
  return Object.entries(TYPE_META)
    .filter(([value]) => includeHk || value !== 'hk')
    .map(([value, { label, color }]) => ({ value, label, color }))
}

/**
 * 选股页的类型多选项（在 typeOptions(false) 基础上补 desc）。
 * @returns {{value:string,label:string,color:string,desc:string}[]}
 */
export function screenTypeOptions() {
  return typeOptions(false).map(o => ({ ...o, desc: TYPE_DESC[o.value] || '' }))
}

export function typeColorOf(val, fallback = FALLBACK_COLOR) {
  return TYPE_META[val]?.color || fallback
}

export function typeLabelOf(val) {
  return TYPE_META[val]?.label || val
}

/**
 * 标签/按钮的内联样式。
 * @param {string} val 类型值
 * @param {boolean|{withBorder?:boolean}} withBorder 是否补 border:'1px solid'（Trade 的 tag 需要）
 */
export function typeStyleOf(val, withBorder = false) {
  const border = typeof withBorder === 'object' ? !!withBorder?.withBorder : !!withBorder
  const color = typeColorOf(val)
  const style = { color, borderColor: color + '44', background: color + '11' }
  if (border) style.border = '1px solid'
  return style
}
