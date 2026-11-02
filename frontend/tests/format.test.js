// 纯函数单测：src/utils/format.js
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

const DASH = '—'
const MINUS = '\u2212' // U+2212，不是 ASCII 的 '-'

test('fmtMoney: 0 / 正数 / 负数', () => {
  assert.equal(fmtMoney(0), '¥0.00')
  assert.equal(fmtMoney(1234.5), '¥1,234.50')
  assert.equal(fmtMoney(-1234.5), '-¥1,234.50')
  assert.equal(fmtMoney(-0), '¥0.00', '负零不应显示成 -¥0.00')
})

test('fmtMoney: 千分位与小数位', () => {
  assert.equal(fmtMoney(1234567.891), '¥1,234,567.89')
  assert.equal(fmtMoney(1234567.891, 3), '¥1,234,567.891')
  assert.equal(fmtMoney(1234.5, 0), '¥1,235')
  assert.equal(fmtMoney(1.2, 3), '¥1.200')
})

test('fmtMoney: 四舍五入（0.005 / 1.005 在 Node 24 的 ICU 下稳定进位）', () => {
  assert.equal(fmtMoney(0.005), '¥0.01')
  assert.equal(fmtMoney(1.005), '¥1.01')
  assert.equal(fmtMoney(2.675), '¥2.68')
  // 二进制精确值，任何引擎都不会漂
  assert.equal(fmtMoney(0.625), '¥0.63')
})

test('fmtSignedMoney: 正负号、U+2212 减号', () => {
  assert.equal(fmtSignedMoney(1234.56), '+¥1,234.56')
  assert.equal(fmtSignedMoney(-1234.56), `${MINUS}¥1,234.56`)
  assert.equal(fmtSignedMoney(-1234.56).charCodeAt(0), 0x2212, '减号必须是 U+2212')
  assert.notEqual(fmtSignedMoney(-1234.56)[0], '-')
  assert.equal(fmtSignedMoney(-1234567.891), `${MINUS}¥1,234,567.89`)
})

test('fmtSignedMoney(0) 无符号', () => {
  assert.equal(fmtSignedMoney(0), '¥0.00')
  assert.ok(!fmtSignedMoney(0).includes('+'))
  assert.ok(!fmtSignedMoney(0).includes(MINUS))
  // 四舍五入到 0 的小额也不挂符号
  assert.equal(fmtSignedMoney(-0.001), '¥0.00')
  assert.equal(fmtSignedMoney(0.001), '¥0.00')
})

test('fmtPct: 入参是比例', () => {
  assert.equal(fmtPct(0.5), '50.00%')
  assert.equal(fmtPct(0), '0.00%')
  assert.equal(fmtPct(0.1234), '12.34%')
  assert.equal(fmtPct(-0.1234), '-12.34%')
  assert.equal(fmtPct(1, 1), '100.0%')
  assert.equal(fmtPct(0.005), '0.50%')
})

test('fmtSignedPct: 正负号与零', () => {
  assert.equal(fmtSignedPct(0.0123), '+1.23%')
  assert.equal(fmtSignedPct(-0.0123), `${MINUS}1.23%`)
  assert.equal(fmtSignedPct(-0.0123).charCodeAt(0), 0x2212, '减号必须是 U+2212')
  assert.equal(fmtSignedPct(0), '0.00%')
  assert.equal(fmtSignedPct(-0.000001), '0.00%', '四舍五入到 0 不挂符号')
})

test('fmtPrice: 个股两位、ETF 三位', () => {
  assert.equal(fmtPrice(1439.98), '¥1,439.98')
  assert.equal(fmtPrice(0.749, 3), '¥0.749')
  assert.equal(fmtPrice(0.75), '¥0.75')
  assert.equal(fmtPrice(1234567.891, 3), '¥1,234,567.891')
})

test('无效值兜底：null / undefined / 空串 / NaN → —', () => {
  for (const bad of [null, undefined, '', '   ', NaN, 'abc', Infinity]) {
    assert.equal(fmtMoney(bad), DASH, `fmtMoney(${String(bad)})`)
    assert.equal(fmtSignedMoney(bad), DASH, `fmtSignedMoney(${String(bad)})`)
    assert.equal(fmtPct(bad), DASH, `fmtPct(${String(bad)})`)
    assert.equal(fmtSignedPct(bad), DASH, `fmtSignedPct(${String(bad)})`)
    assert.equal(fmtPrice(bad), DASH, `fmtPrice(${String(bad)})`)
  }
})

test('字符串数字按数字格式化', () => {
  assert.equal(fmtMoney('1234.5'), '¥1,234.50')
  assert.equal(fmtSignedMoney('-1234.5'), `${MINUS}¥1,234.50`)
  assert.equal(fmtPct('0.5'), '50.00%')
})

test('digitsOf: 基金 3 位、个股 2 位、缺省 2 位', () => {
  assert.equal(digitsOf('510300'), 3)
  assert.equal(digitsOf('600519'), 2)
  assert.equal(digitsOf(undefined), 2)

  // 六类基金前缀
  for (const code of ['510300', '561000', '588000', '159915', '160000', '500000']) {
    assert.equal(digitsOf(code), 3, code)
  }
  // 数字型代码与带后缀代码
  assert.equal(digitsOf(510300), 3)
  assert.equal(digitsOf('510300.SH'), 3)
  // 非基金
  for (const code of ['600519', '000001', '300750', '830799']) {
    assert.equal(digitsOf(code), 2, code)
  }
  assert.equal(digitsOf(null), 2)
  assert.equal(digitsOf(''), 2)
})

test('fmtNum: 纯数字千分位，不带货币符号', () => {
  assert.equal(fmtNum(1234567.891), '1,234,567.89')
  assert.equal(fmtNum(-5), '-5.00')
  assert.equal(fmtNum(-0.001), '0.00')
  assert.equal(fmtNum(0, 0), '0')
  assert.equal(fmtNum(1234.5, 0), '1,235')
  assert.equal(fmtNum(null), '—')
  assert.equal(fmtNum('abc'), '—')
})

test('fmtPct: 默认 2 位小数，digits=0 时取整', () => {
  assert.equal(fmtPct(0.1234), '12.34%', '默认保留 2 位')
  assert.equal(fmtPct(0.1234, 0), '12%', '显式 0 位应四舍五入到整数百分比')
  assert.equal(fmtPct(0.1234, 2), fmtPct(0.1234), '默认值等价于显式传 2')
})

test('digitsOf: 未知代码与缺省值都回落 2 位，ETF 为 3 位', () => {
  assert.equal(digitsOf('999999'), 2, '不命中任何基金前缀 → 个股 2 位')
  assert.equal(digitsOf(undefined), 2, '代码缺失 → 2 位')
  assert.equal(digitsOf('510300'), 3, '510 开头是沪市 ETF → 3 位')
})

test('fmtSignedPct: 正号 / 零 / 负号（负号是 U+2212）', () => {
  assert.equal(fmtSignedPct(0.0123), '+1.23%')
  assert.equal(fmtSignedPct(0), '0.00%', '零不挂符号')
  assert.equal(fmtSignedPct(-0.2), `${MINUS}20.00%`, '负号是 U+2212，不是 ASCII "-"')
  assert.equal(fmtSignedPct(-0.2).charCodeAt(0), 0x2212)
})
