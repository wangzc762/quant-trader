// 纯函数单测：src/utils/instrumentType.js
// 运行：npm test（等价于 node --test tests/）
import { test } from 'node:test'
import assert from 'node:assert/strict'

import {
  TYPE_META,
  typeOptions,
  screenTypeOptions,
  typeColorOf,
  typeLabelOf,
  typeStyleOf,
} from '../src/utils/instrumentType.js'

// 源码 constants 快照（instrumentType.js:21 与 :4-9）
const FALLBACK_COLOR = '#8b95a7'
const STOCK_COLOR = '#5b8def'

test('typeOptions() 默认返回 6 项，字段完整且 value 唯一', () => {
  const opts = typeOptions()
  assert.equal(opts.length, 6)

  for (const o of opts) {
    assert.deepEqual(Object.keys(o).sort(), ['color', 'label', 'value'])
    assert.equal(typeof o.value, 'string')
    assert.ok(o.value.length > 0)
    assert.equal(typeof o.label, 'string')
    assert.ok(o.label.length > 0)
    assert.match(o.color, /^#[0-9a-fA-F]{6}$/)
  }

  const values = opts.map(o => o.value)
  assert.equal(new Set(values).size, 6, 'value 必须唯一')
  assert.deepEqual(values, Object.keys(TYPE_META), '顺序/内容应与 TYPE_META 一致')
  assert.ok(values.includes('hk'))
})

test('typeOptions(false) 返回 5 项且不含 hk', () => {
  const opts = typeOptions(false)
  assert.equal(opts.length, 5)
  assert.ok(!opts.some(o => o.value === 'hk'))
  assert.ok(!opts.some(o => o.label === '港股通'))
})

test('screenTypeOptions() 5 项、不含 hk、每项都带非空 desc', () => {
  const opts = screenTypeOptions()
  assert.equal(opts.length, 5)
  assert.ok(!opts.some(o => o.value === 'hk'))

  const allowed = new Set(Object.keys(TYPE_META).filter(v => v !== 'hk'))
  for (const o of opts) {
    assert.ok(allowed.has(o.value), `意外 value: ${o.value}`)
    assert.equal(typeof o.desc, 'string')
    assert.ok(o.desc.length > 0, `${o.value} 的 desc 不应为空`)
    assert.equal(o.label, TYPE_META[o.value].label)
    assert.equal(o.color, TYPE_META[o.value].color)
  }

  // 顺序与 typeOptions(false) 一致
  assert.deepEqual(opts.map(o => o.value), typeOptions(false).map(o => o.value))
})

test('typeColorOf: 已知值取 TYPE_META.color，未知值回落 #8b95a7', () => {
  assert.equal(typeColorOf('etf_strategy'), TYPE_META.etf_strategy.color)
  assert.equal(typeColorOf('etf_strategy'), '#f0ab3c')

  // 源码: TYPE_META[val]?.color || fallback，fallback 默认 FALLBACK_COLOR
  assert.equal(typeColorOf('not_a_type'), FALLBACK_COLOR)
  assert.equal(typeColorOf(undefined), FALLBACK_COLOR)
  assert.equal(typeColorOf(''), FALLBACK_COLOR)

  // 第二参数可覆盖 fallback
  assert.equal(typeColorOf('not_a_type', '#000000'), '#000000')
  // 原型链上的 key 不应误命中（TYPE_META 是普通对象字面量，无 'constructor' 条目）
  assert.equal(typeColorOf('constructor'), FALLBACK_COLOR)
})

test('typeLabelOf: 已知值返回中文标签，未知值原样返回输入', () => {
  assert.equal(typeLabelOf('etf_broad'), TYPE_META.etf_broad.label)
  assert.equal(typeLabelOf('etf_broad'), '宽基ETF')

  // 源码: TYPE_META[val]?.label || val
  assert.equal(typeLabelOf('not_a_type'), 'not_a_type')
  assert.equal(typeLabelOf(''), '')
  assert.equal(typeLabelOf(undefined), undefined)
})

test('typeStyleOf(val) 返回 color/borderColor/background 且无 border', () => {
  const style = typeStyleOf('stock')
  assert.deepEqual(style, {
    color: STOCK_COLOR,
    borderColor: STOCK_COLOR + '44',
    background: STOCK_COLOR + '11',
  })
  assert.ok(!('border' in style))

  // 未知值走 FALLBACK_COLOR 派生
  assert.deepEqual(typeStyleOf('not_a_type'), {
    color: FALLBACK_COLOR,
    borderColor: FALLBACK_COLOR + '44',
    background: FALLBACK_COLOR + '11',
  })
})

test('typeStyleOf(val, true) 仅追加 border，color/borderColor/background 不变', () => {
  const plain = typeStyleOf('stock')
  const bordered = typeStyleOf('stock', true)

  // 源码实际行为：withBorder 只影响是否加 border:'1px solid'，
  // color / borderColor / background 两次调用完全相同（instrumentType.js:55-61）
  assert.equal(bordered.color, plain.color)
  assert.equal(bordered.borderColor, plain.borderColor)
  assert.equal(bordered.background, plain.background)
  assert.deepEqual(plain.borderColor, bordered.borderColor)
  assert.deepEqual(plain.background, bordered.background)

  // 唯一差异：border
  assert.equal(bordered.border, '1px solid')
  assert.ok(!('border' in plain))
  assert.deepEqual(bordered, { ...plain, border: '1px solid' })

  // 对象形式 { withBorder: true } 等价
  assert.deepEqual(typeStyleOf('stock', { withBorder: true }), bordered)
  assert.deepEqual(typeStyleOf('stock', {}), plain)
})

test('typeStyleOf 不对每次调用返回共享引用（可安全内联修改）', () => {
  const a = typeStyleOf('etf_broad')
  const b = typeStyleOf('etf_broad')
  assert.notEqual(a, b)
  assert.deepEqual(a, b)
  a.color = '#ffffff'
  assert.equal(typeStyleOf('etf_broad').color, '#12a05c')
})

test('TYPE_META 六类颜色两两不同（v3 调色板约定）', () => {
  const colors = Object.values(TYPE_META).map(m => m.color)
  assert.equal(colors.length, 6)
  assert.equal(new Set(colors).size, 6)
})
