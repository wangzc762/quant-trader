<template>
  <div class="kline-wrap" :style="{ height: height + 'px' }">
    <div v-if="loading" class="kline-state">加载 K 线…</div>
    <div v-else-if="error" class="kline-state kline-err">{{ error }}</div>
    <template v-else>
      <div ref="headRef" class="kline-head">
        <span v-if="meta.name && meta.name !== meta.code" class="kh-name">{{ meta.name }}</span>
        <span class="kh-code">{{ meta.code }}</span>
        <span class="kh-price" :class="lastChg >= 0 ? 'up' : 'down'">
          {{ lastClose.toFixed(precision) }}
        </span>
        <span class="kh-chg" :class="lastChg >= 0 ? 'up' : 'down'">
          {{ lastChg >= 0 ? '+' : '' }}{{ lastChg.toFixed(2) }}%
        </span>
        <span v-if="showTrades && tradeCount" class="kh-trades"
          :title="'图上标出了你的买卖点，悬停看成交价与数量'">
          ▲{{ tradeCount.buy }} ▼{{ tradeCount.sell }}
        </span>
        <span class="kh-spacer"></span>
        <button v-for="d in RANGES" :key="d.v" class="kh-range"
          :class="{ on: days === d.v }" @click="days = d.v">{{ d.t }}</button>
      </div>
      <v-chart ref="chartRef" class="kline-chart" :option="option" :theme="null" autoresize />
    </template>
  </div>
</template>

<script setup>
import { ref, computed, watch, onMounted, onBeforeUnmount } from 'vue'
import { use } from 'echarts/core'
import { CandlestickChart, LineChart, BarChart } from 'echarts/charts'
import {
  GridComponent, TooltipComponent, AxisPointerComponent,
  DataZoomComponent, MarkLineComponent, MarkPointComponent, LegendComponent,
} from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import VChart from 'vue-echarts'
import { useChartPalette } from '../../composables/useChartPalette'
import { useThemeStore } from '../../stores/theme'

use([CandlestickChart, LineChart, BarChart, GridComponent, TooltipComponent,
  AxisPointerComponent, DataZoomComponent, MarkLineComponent, MarkPointComponent,
  LegendComponent, CanvasRenderer])

const RANGES = [{ t: '3月', v: 60 }, { t: '6月', v: 120 }, { t: '1年', v: 250 }, { t: '2年', v: 500 }]
const HEAD_H = 29          // .kline-head 的兜底高度：SSR / 首帧 / 量不到 ref 时用，行为同改造前

const props = defineProps({
  code:       { type: String, required: true },
  type:       { type: String, default: null },
  height:     { type: Number, default: 340 },
  /** 横向标记线：[{ label:'成本', value:12.34, color:'amber'|'red'|'green'|'dim' }] */
  marks:      { type: Array, default: () => [] },
  /** 纵向标记线：信号/建仓当天 */
  markDate:   { type: String, default: null },
  showVolume: { type: Boolean, default: true },
  /** 在图上标出自己的真实买卖点 */
  showTrades: { type: Boolean, default: false },
})

// —— .kline-head 实测高度 ——
// 原来写死 29：chip 抬到 min-height:30px 后，移动端 head 实际 38~40px，
// 于是 grid 的 top/height 比真实画布多算约 10px。
const headRef  = ref(null)    // .kline-head 元素
const chartRef = ref(null)    // <v-chart>，headH 变化后手动 resize 用
const headH    = ref(HEAD_H)  // 量不到时保持 29，首帧/SSR 与改造前一致
// 画布实际高度 = 组件总高 - 头部实测高度（兜底 80，避免极小 height 时 grid 为负）
const chartH = computed(() => Math.max(80, props.height - headH.value))

function syncHeadH() {
  headH.value = headRef.value?.offsetHeight || HEAD_H
}

let headObserver = null
// .kline-head 只在 v-else 分支里，loading/error 切换会销毁再创建，
// 所以跟随模板 ref 挂/卸 observer，而不是只在 onMounted 量一次
function watchHead(el) {
  headObserver?.disconnect()
  headObserver = null
  if (!el) return
  syncHeadH()                                     // 先同步量一次
  if (typeof ResizeObserver === 'undefined') return
  // 断点切换 / chip 换行 / 字体加载都会改高度，交给 RO 持续跟进
  headObserver = new ResizeObserver(syncHeadH)
  headObserver.observe(el)
}

const theme   = useThemeStore()
const pal     = useChartPalette()   // 涨跌色走调色板（v3 令牌），不再读 CSS 变量
const days    = ref(120)
const bars    = ref([])
const trades  = ref([])
const meta    = ref({ code: props.code, name: props.code })
const loading = ref(true)
const error   = ref('')

// 主题色：涨跌跟 useChartPalette（v3 令牌，亮/暗各有一套 hex），其余仍读 CSS 变量
const css = (name, fallback) => {
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim()
  return v || fallback
}
// 透明度只能拼在 6 位 hex 后面；css() 可能回 rgb(...)/color-mix(...)，非 hex 时原样返回
const withAlpha = (c, a) => (/^#[0-9a-f]{6}$/i.test(c) ? c + a : c)
const palette = computed(() => {
  theme.isDark    // 依赖主题，切换时重算（pal 同源，data-theme 换完后 CSS 变量也是新值）
  return {
    up:    pal.value.up,                 // A股习惯：红涨绿跌
    down:  pal.value.down,
    // Signals.vue 传 color:'red' 画目标价线；缺这两个键会静默落到 amber（靛紫）
    red:   pal.value.up,
    green: pal.value.down,
    amber: css('--qt-accent', '#635bff'),
    text:  css('--qt-text-1', '#e9edf6'),
    dim:   css('--qt-text-2', '#8b95a7'),
    bg2:   css('--qt-bg-elev', '#10151f'),
    border: css('--qt-line', 'color-mix(in srgb, var(--qt-accent) 15%, transparent)'),
  }
})

// ETF 价格是 1.187 这种，个股是 1321.00，小数位要分开处理
const precision = computed(() => (lastClose.value < 10 ? 3 : 2))
const lastClose = computed(() => bars.value.at(-1)?.close ?? 0)
const lastChg = computed(() => {
  const n = bars.value.length
  if (n < 2) return 0
  const prev = bars.value[n - 2].close
  return prev ? (bars.value[n - 1].close - prev) / prev * 100 : 0
})

const tradeCount = computed(() => {
  if (!trades.value.length) return null
  const buy = trades.value.filter(t => t.action === 'buy').length
  return { buy, sell: trades.value.length - buy }
})

function ma(n) {
  const out = []
  for (let i = 0; i < bars.value.length; i++) {
    if (i < n - 1) { out.push('-'); continue }
    let s = 0
    for (let j = 0; j < n; j++) s += bars.value[i - j].close
    out.push(+(s / n).toFixed(3))
  }
  return out
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const q = new URLSearchParams({ days: String(days.value) })
    if (props.type) q.set('type', props.type)
    if (props.showTrades) q.set('with_trades', 'true')
    const r = await fetch(`/api/bars/${props.code}?${q}`)
    if (!r.ok) {
      const d = await r.json().catch(() => ({}))
      throw new Error(d.detail || `HTTP ${r.status}`)
    }
    const d = await r.json()
    bars.value = d.bars || []
    trades.value = d.trades || []
    meta.value = { code: d.code, name: d.name }
    if (!bars.value.length) error.value = '暂无 K 线数据'
  } catch (e) {
    error.value = 'K 线加载失败：' + (e.message || e)
  } finally {
    loading.value = false
  }
}

onMounted(() => {
  load()
  syncHeadH()   // 首帧 head 还没渲染（loading 中）时这里仍是 29 兜底
})
watch(() => [props.code, days.value], load)
// head 元素出现/消失（loading、error）后重新挂 ResizeObserver
watch(headRef, watchHead, { flush: 'post' })
// headH 变了 → chartH 变 → grid 像素布局变，ECharts 不会自己重排；
// autoresize 的 RO 有 100ms 节流，这里主动补一次 resize。
// resize 只读容器尺寸，不会改 headH / chartH，无循环。
watch(chartH, () => chartRef.value?.resize?.(), { flush: 'post' })
onBeforeUnmount(() => {
  headObserver?.disconnect()
  headObserver = null
})

const option = computed(() => {
  const p = palette.value
  const dates = bars.value.map(b => b.date)
  // ECharts 蜡烛图数据顺序：[开, 收, 低, 高]
  const candles = bars.value.map(b => [b.open, b.close, b.low, b.high])
  const vols = bars.value.map((b, i) => ({
    value: b.volume,
    itemStyle: { color: withAlpha(b.close >= b.open ? p.up : p.down, '66') },
  }))
  const volH = props.showVolume ? 58 : 0
  // 画布高度见外层 chartH（随 .kline-head 实测高度变化）

  const markLines = props.marks
    .filter(m => m.value != null && isFinite(m.value))
    .map(m => ({
      yAxis: m.value,
      label: {
        formatter: `${m.label} ${(+m.value).toFixed(precision.value)}`,
        position: 'insideEndTop', color: p[m.color] || p.amber,
        fontSize: 10, fontFamily: 'DM Mono',
      },
      lineStyle: { color: p[m.color] || p.amber, type: 'dashed', width: 1 },
    }))
  if (props.markDate && dates.includes(props.markDate)) {
    markLines.push({
      xAxis: props.markDate,
      label: { formatter: '信号', position: 'start', color: p.amber, fontSize: 10 },
      lineStyle: { color: p.amber, type: 'dotted', width: 1.5 },
    })
  }

  // 真实买卖点：买画在K线下方（▲向上），卖画在上方（▼向下），不遮蜡烛
  const tradePoints = trades.value
    .filter(t => dates.includes(t.date))
    .map(t => {
      const buy = t.action === 'buy'
      const bar = bars.value[dates.indexOf(t.date)]
      return {
        name: buy ? '买入' : '卖出',
        coord: [t.date, buy ? bar.low : bar.high],
        value: buy ? '买' : '卖',
        // 卖出用 path 直接画倒三角。不用 symbolRotate:180 —— 旋转会连带
        // 影响 symbolOffset 的方向，负偏移可能被翻成正的、跑到K线下方去
        symbol: buy ? 'triangle' : 'path://M0,0 L20,0 L10,17 Z',
        symbolSize: 11,
        symbolOffset: buy ? [0, 14] : [0, -14],
        itemStyle: { color: buy ? p.up : p.down },
        label: {
          show: true, position: buy ? 'bottom' : 'top', distance: 3,
          color: buy ? p.up : p.down, fontSize: 10, fontFamily: 'DM Mono',
        },
        tradeInfo: t,
      }
    })

  const axisLabel = { color: p.dim, fontSize: 10, fontFamily: 'DM Mono' }
  const splitLine = { lineStyle: { color: p.border, type: 'dashed', opacity: .5 } }

  return {
    backgroundColor: 'transparent',
    animation: false,
    legend: {
      data: ['MA5', 'MA10', 'MA20'], top: 0, right: 8, itemWidth: 14, itemHeight: 2,
      textStyle: { color: p.dim, fontSize: 10, fontFamily: 'DM Mono' },
    },
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'cross', lineStyle: { color: p.dim, type: 'dashed' } },
      backgroundColor: p.bg2, borderColor: p.border,
      textStyle: { color: p.text, fontFamily: 'DM Mono', fontSize: 11 },
      formatter: ps => {
        const k = ps.find(x => x.seriesType === 'candlestick')
        if (!k) return ''
        const [o, c, l, h] = k.data.slice(1)
        const i = k.dataIndex
        const prev = i > 0 ? bars.value[i - 1].close : o
        const chg = prev ? (c - prev) / prev * 100 : 0
        const col = chg >= 0 ? p.up : p.down
        const f = v => (+v).toFixed(precision.value)
        const mas = ps.filter(x => x.seriesType === 'line' && x.value !== '-')
          .map(x => `<span style="color:${x.color}">${x.seriesName} ${f(x.value)}</span>`).join('　')
        return `<div style="font-size:10px;color:${p.dim};margin-bottom:5px">${k.name}</div>
          <div style="display:grid;grid-template-columns:auto auto;gap:2px 14px">
            <span style="color:${p.dim}">开</span><span>${f(o)}</span>
            <span style="color:${p.dim}">高</span><span>${f(h)}</span>
            <span style="color:${p.dim}">低</span><span>${f(l)}</span>
            <span style="color:${p.dim}">收</span><span style="color:${col};font-weight:600">${f(c)}</span>
            <span style="color:${p.dim}">涨跌</span><span style="color:${col}">${chg >= 0 ? '+' : ''}${chg.toFixed(2)}%</span>
          </div>${mas ? `<div style="margin-top:5px;font-size:10px">${mas}</div>` : ''}`
      },
    },
    axisPointer: { link: [{ xAxisIndex: 'all' }] },
    grid: [
      { left: 52, right: 46, top: 18, height: chartH.value - 46 - volH },
      ...(props.showVolume
        ? [{ left: 52, right: 46, top: chartH.value - 20 - volH, height: volH - 16 }]
        : []),
    ],
    xAxis: [
      {
        type: 'category', data: dates, boundaryGap: true,
        axisLabel: props.showVolume ? { show: false } : { ...axisLabel, rotate: 0, hideOverlap: true, interval: 'auto' },
        axisLine: { lineStyle: { color: p.border } },
        splitLine: { show: false },
      },
      ...(props.showVolume
        ? [{
            type: 'category', data: dates, gridIndex: 1, boundaryGap: true,
            axisLabel, axisLine: { lineStyle: { color: p.border } },
            splitLine: { show: false },
          }]
        : []),
    ],
    yAxis: [
      {
        scale: true, position: 'left',
        axisLabel: { ...axisLabel, formatter: v => (+v).toFixed(precision.value) },
        splitLine,
      },
      ...(props.showVolume
        ? [{
            scale: true, gridIndex: 1, splitNumber: 2,
            axisLabel: { ...axisLabel, formatter: v => (v >= 1e8 ? (v / 1e8).toFixed(1) + '亿'
                                                       : v >= 1e4 ? (v / 1e4).toFixed(0) + '万' : v) },
            splitLine: { show: false },
          }]
        : []),
    ],
    dataZoom: [
      { type: 'inside', xAxisIndex: props.showVolume ? [0, 1] : [0], start: 40, end: 100 },
      {
        type: 'slider', xAxisIndex: props.showVolume ? [0, 1] : [0],
        bottom: 2, height: 14, start: 40, end: 100,
        borderColor: p.border, fillerColor: withAlpha(p.amber, '22'),
        handleStyle: { color: p.amber }, moveHandleSize: 3,
        textStyle: { color: p.dim, fontSize: 9, fontFamily: 'DM Mono' },
        dataBackground: { lineStyle: { color: p.dim, opacity: .4 }, areaStyle: { color: p.dim, opacity: .15 } },
        selectedDataBackground: { lineStyle: { color: p.amber }, areaStyle: { color: p.amber, opacity: .2 } },
      },
    ],
    series: [
      {
        name: 'K线', type: 'candlestick', data: candles,
        itemStyle: {
          color: p.up, color0: p.down,           // 阳线实心红 / 阴线实心绿
          borderColor: p.up, borderColor0: p.down,
        },
        markLine: markLines.length
          ? { symbol: 'none', silent: true, data: markLines }
          : undefined,
        markPoint: tradePoints.length
          ? {
              data: tradePoints,
              tooltip: {
                formatter: pt => {
                  const t = pt.data.tradeInfo
                  const col = t.action === 'buy' ? p.up : p.down
                  const n = t.count > 1 ? `（${t.count} 笔均价）` : ''
                  return `<div style="font-size:10px;color:${p.dim}">${t.date} · ${t.source}</div>
                    <div style="color:${col};font-weight:600">${t.action === 'buy' ? '买入' : '卖出'}
                    ${t.quantity} 份 @ ${(+t.price).toFixed(precision.value)}</div>
                    ${n ? `<div style="font-size:10px;color:${p.dim}">${n}</div>` : ''}`
                },
              },
            }
          : undefined,
      },
      { name: 'MA5',  type: 'line', data: ma(5),  smooth: true, symbol: 'none',
        lineStyle: { width: 1, color: p.amber } },
      { name: 'MA10', type: 'line', data: ma(10), smooth: true, symbol: 'none',
        lineStyle: { width: 1, color: '#4a9eff' } },
      { name: 'MA20', type: 'line', data: ma(20), smooth: true, symbol: 'none',
        lineStyle: { width: 1, color: '#b07cff' } },
      ...(props.showVolume
        ? [{ name: '成交量', type: 'bar', data: vols, xAxisIndex: 1, yAxisIndex: 1 }]
        : []),
    ],
  }
})
</script>

<style scoped>
.kline-wrap { position:relative;width:100%;display:flex;flex-direction:column; }
.kline-chart { flex:1;min-height:0; }
.kline-state { flex:1;display:flex;align-items:center;justify-content:center;
  color:var(--qt-text-2);font-size:12px;font-family:var(--font-num); }
.kline-err { color:var(--qt-text-2); }
.kline-head { display:flex;align-items:baseline;gap:8px;padding:0 4px 6px;flex-wrap:wrap; }
.kh-name { font-size:13px;font-weight:600;color:var(--qt-text-1); }
.kh-code { font-size:11px;color:var(--qt-text-2);font-family:var(--font-num); }
.kh-price { font-size:16px;font-weight:600;font-family:var(--font-num); }
.kh-chg { font-size:12px;font-family:var(--font-num); }
.up { color:var(--qt-up); }
.down { color:var(--qt-down); }
.kh-trades { font-size:11px;font-family:var(--font-num);color:var(--qt-text-2);
  border:1px solid var(--qt-line);border-radius:4px;padding:1px 6px;cursor:help; }
.kh-spacer { flex:1; }
.kh-range { background:transparent;border:1px solid var(--qt-line);color:var(--qt-text-2);
  border-radius:4px;min-height:30px;display:inline-flex;align-items:center;padding:0 12px;
  font-size:11px;cursor:pointer;transition:all .15s;
  font-family:var(--font-num); }
.kh-range:hover { color:var(--qt-accent); }
.kh-range.on { background:color-mix(in srgb, var(--qt-accent) 12%, transparent);border-color:var(--qt-accent);color:var(--qt-accent); }
</style>
