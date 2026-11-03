// 纯函数单测：src/utils/time.js（复盘快照相对时间 / 过期判定）
// 运行：npm test（等价于 node --test "tests/**/*.test.js"）
//
// 所有用例都显式注入 now（东八区 2026-11-02 22:39:00），不依赖真实时钟，
// 否则「刚刚 / 59 分钟前」会在分钟边界上随机翻车。
import { test } from 'node:test'
import assert from 'node:assert/strict'

import {
  SNAPSHOT_TZ,
  REFRESH_AFTER_DAYS,
  snapshotTs,
  agoText,
  isStale,
  daysOld,
} from '../src/utils/time.js'

const MIN = 60000
const HOUR = 60 * MIN
const DAY = 24 * HOUR

const NOW = Date.parse('2026-11-02T22:39:00+08:00') // = 2026-11-02T14:39:00Z
/** NOW 之前 ms 毫秒的时刻，输出带 Z 的 ISO 串 */
const ago = ms => new Date(NOW - ms).toISOString()

test('常量：SNAPSHOT_TZ 与 REFRESH_AFTER_DAYS 与后端口径一致', () => {
  assert.equal(SNAPSHOT_TZ, '+08:00')
  assert.equal(REFRESH_AFTER_DAYS, 2)
})

test('刚刚：0 秒 ~ 59 秒都算「刚刚」', () => {
  assert.equal(agoText(ago(0), NOW), '刚刚')
  assert.equal(agoText(ago(30 * 1000), NOW), '刚刚')
  assert.equal(agoText(ago(MIN - 1), NOW), '刚刚', '59.999 秒仍是「刚刚」，不能被 floor 成 1 分钟')
})

test('59 分钟前', () => {
  assert.equal(agoText(ago(59 * MIN), NOW), '59 分钟前')
  assert.equal(agoText(ago(59 * MIN + 59 * 1000), NOW), '59 分钟前')
  assert.equal(agoText(ago(MIN + 59 * 1000), NOW), '1 分钟前', '不足 2 分钟按 floor 成 1 分钟')
})

test('整 60 分钟 → 1 小时前（小时边界）', () => {
  assert.equal(agoText(ago(60 * MIN), NOW), '1 小时前')
  assert.equal(agoText(ago(60 * MIN - 1), NOW), '59 分钟前', '差 1 毫秒仍是 59 分钟')
  assert.equal(agoText(ago(119 * MIN), NOW), '1 小时前')
  assert.equal(agoText(ago(120 * MIN), NOW), '2 小时前')
})

test('23 小时 → 23 小时前（还没到天）', () => {
  assert.equal(agoText(ago(23 * HOUR), NOW), '23 小时前')
  assert.equal(agoText(ago(23 * HOUR + 59 * MIN), NOW), '23 小时前')
  assert.equal(agoText(ago(24 * HOUR - 1), NOW), '23 小时前', '差 1 毫秒不进位成 1 天')
})

test('1 天 → 1 天前（天边界）', () => {
  assert.equal(agoText(ago(DAY), NOW), '1 天前')
  assert.equal(agoText(ago(47 * HOUR + 59 * MIN), NOW), '1 天前')
  assert.equal(agoText(ago(2 * DAY - 1), NOW), '1 天前', '差 1 毫秒还是 1 天')
})

test('恰好 2 天：文案「2 天前」，但不 stale（严格大于才算过期）', () => {
  assert.equal(agoText(ago(2 * DAY), NOW), '2 天前')
  assert.equal(isStale(ago(2 * DAY), NOW), false, '与后端 age > timedelta(days=2) 一致：等于 2 天不算过期')
})

test('2 天零 1 分钟：文案仍是「2 天前」，但已 stale', () => {
  assert.equal(agoText(ago(2 * DAY + MIN), NOW), '2 天前')
  assert.equal(isStale(ago(2 * DAY + MIN), NOW), true)
  assert.equal(isStale(ago(2 * DAY + 1), NOW), true, '超 1 毫秒就算过期')
})

test('带 Z / 带 +08:00 / naive 的同一时刻解析结果一致', () => {
  const naive = '2026-11-02 22:39:00'
  const naiveT = '2026-11-02T22:39:00'
  const withOffset = '2026-11-02T22:39:00+08:00'
  const utc = '2026-11-02T14:39:00Z'
  const utcLower = '2026-11-02T14:39:00z'   // 小写 z 也要认
  const offsetNoColon = '2026-11-02T22:39:00+0800'
  for (const s of [naive, naiveT, withOffset, utc, utcLower, offsetNoColon]) {
    assert.equal(snapshotTs(s), NOW, `${s} 应解析成同一时刻`)
    assert.equal(agoText(s, NOW), '刚刚', `${s} 应显示「刚刚」`)
  }
  // naive 时间确实按 +08:00 解释，而不是按运行机器的本地时区
  assert.equal(snapshotTs(naive), NOW)
})

test('纯日期 YYYY-MM-DD：补 T00:00:00 后按 +08:00 解析（不是 ECMAScript 的 UTC 零点）', () => {
  const t = snapshotTs('2026-11-02')
  assert.equal(t, Date.parse('2026-11-02T00:00:00+08:00'))
  // 陷阱：Date.parse('2026-11-02') 按规范是 UTC 零点，比东八区口径早 8 小时
  assert.equal(Date.parse('2026-11-02') - t, 8 * HOUR)
  assert.equal(agoText('2026-11-02', NOW), '22 小时前', '22:39 往前推到当天 00:00 是 22 小时 39 分')
})

test('未来时间：按 0 处理显示「刚刚」，不显示负数，也不算 stale', () => {
  assert.equal(agoText(new Date(NOW + 3 * MIN).toISOString(), NOW), '刚刚')
  assert.equal(agoText(new Date(NOW + 30 * DAY).toISOString(), NOW), '刚刚')
  assert.equal(isStale(new Date(NOW + 30 * DAY).toISOString(), NOW), false)
})

test('空串 / 只有空白 / null / undefined → 空文案、null 时间戳、不 stale', () => {
  for (const v of ['', '   ', '\n\t', null, undefined, 0]) {
    assert.equal(snapshotTs(v), null, `${JSON.stringify(v)} 应返回 null`)
    assert.equal(agoText(v, NOW), '', `${JSON.stringify(v)} 应返回空串`)
    assert.equal(isStale(v, NOW), false, `${JSON.stringify(v)} 不应 stale`)
  }
})

test('垃圾串 → 空文案而不是 NaN / Invalid Date', () => {
  for (const v of ['not-a-date', 'garbage', '2026-13-45', '2026-11-02T25:00:00', '[object Object]', '2026/11/02']) {
    assert.equal(snapshotTs(v), null, `${v} 应解析失败返回 null`)
    assert.equal(agoText(v, NOW), '', `${v} 应返回空串`)
    assert.equal(isStale(v, NOW), false)
  }
})

test('isStale 与 agoText 在同一时间点一致：同源于 snapshotTs，天数口径不打架', () => {
  const cases = [
    { ms: 0, text: '刚刚', stale: false },
    { ms: 59 * MIN, text: '59 分钟前', stale: false },
    { ms: 60 * MIN, text: '1 小时前', stale: false },
    { ms: 23 * HOUR, text: '23 小时前', stale: false },
    { ms: DAY, text: '1 天前', stale: false },
    { ms: 2 * DAY - 1, text: '1 天前', stale: false },
    { ms: 2 * DAY, text: '2 天前', stale: false },
    { ms: 2 * DAY + 1, text: '2 天前', stale: true },
    { ms: 3 * DAY, text: '3 天前', stale: true },
    { ms: 30 * DAY, text: '30 天前', stale: true },
  ]
  for (const { ms, text, stale } of cases) {
    const iso = ago(ms)
    assert.equal(agoText(iso, NOW), text, `age=${ms}ms 的文案`)
    assert.equal(isStale(iso, NOW), stale, `age=${ms}ms 的 stale 判定`)
    // 两条口径必须都由 snapshotTs 推导：stale 当且仅当真实年龄 > 2 天
    assert.equal(isStale(iso, NOW), NOW - snapshotTs(iso) > REFRESH_AFTER_DAYS * DAY)
    // 一旦 stale，文案必须已经落在「N 天前」，不能还是小时 / 分钟
    if (stale) assert.match(agoText(iso, NOW), /^\d+ 天前$/)
  }
})

test('不注入 now 时默认取当前时间（Stats.vue 的调用形式）', () => {
  // 只验证不传 now 也能正常出文案，且与显式传入相近时刻的结果一致
  const iso = new Date().toISOString()
  assert.equal(agoText(iso), '刚刚')
  assert.equal(isStale(iso), false)
  assert.equal(typeof agoText('2026-11-02 22:39:00'), 'string')
})

test('daysOld：向下取整的整天数，未来/解析失败按 0（首页与选股页的「N 天未更新」用）', () => {
  assert.equal(daysOld(ago(0), NOW), 0)
  assert.equal(daysOld(ago(DAY - 1), NOW), 0)
  assert.equal(daysOld(ago(DAY), NOW), 1)
  assert.equal(daysOld(ago(2 * DAY + 3600000), NOW), 2)
  assert.equal(daysOld(ago(55 * DAY), NOW), 55)
  // 未来时刻（时钟偏差）不能被算成负数，也不能触发 stale
  assert.equal(daysOld(ago(-3 * HOUR), NOW), 0)
  assert.equal(isStale(ago(-3 * HOUR), NOW), false)
  // 非法输入
  for (const v of ['', null, undefined, 'not-a-date']) assert.equal(daysOld(v, NOW), 0)
})

