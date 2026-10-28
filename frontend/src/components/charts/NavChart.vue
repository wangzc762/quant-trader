<template>
  <div class="nav-chart">
    <v-chart v-if="hasData" :option="option" autoresize />
    <div v-else class="nav-empty">
      <div class="nav-empty-icon">◔</div>
      <div class="nav-empty-text">{{ emptyText }}</div>
    </div>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { use } from 'echarts/core'
import { LineChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, MarkLineComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import VChart from 'vue-echarts'
import { useChartPalette } from '../../composables/useChartPalette'

use([LineChart, GridComponent, TooltipComponent, MarkLineComponent, CanvasRenderer])

const props = defineProps({ data: { type: Array, default: () => [] } })
const pal = useChartPalette()

const hasData = computed(() => props.data.length >= 2)
const emptyText = computed(() => props.data.length
  ? '只有 1 个净值点，还不够画曲线（等今天这只成交）'
  : '模拟盘还没有成交，净值恒为 1.0000')

// 平盘（只交易过一两次、净值几乎没变）时，ECharts 自动量程会把 1.0 顶到边角。
// 这里给一个「以当前净值为中心、上下留 1%」的窗口，平线才会落在中间。
const yRange = computed(() => {
  const vals = props.data.map(d => +d.nav).filter(v => Number.isFinite(v))
  if (!vals.length) return {}
  const lo = Math.min(...vals), hi = Math.max(...vals)
  if (hi - lo < 0.002) {
    const c = (hi + lo) / 2
    return { min: +(c - 0.01).toFixed(4), max: +(c + 0.01).toFixed(4) }
  }
  const pad = (hi - lo) * 0.12
  return { min: +(lo - pad).toFixed(4), max: +(hi + pad).toFixed(4) }
})

const option = computed(() => {
  const c = pal.value
  return {
  backgroundColor: 'transparent',
  tooltip: {
    trigger: 'axis',
    backgroundColor: c.tipBg,
    borderColor: c.tipBorder,
    textStyle: { color: c.tipText, fontFamily: 'DM Mono', fontSize: 12 },
    formatter: params => {
      const p = params[0]
      const v = +p.value
      const color = v >= 1 ? c.up : c.down
      return `<div style="font-size:11px;color:${c.tipSub};margin-bottom:4px">${p.name}</div>
              <div>净值 <span style="color:${color};font-weight:600">${v.toFixed(4)}</span></div>`
    }
  },
  grid: { left: 55, right: 20, top: 16, bottom: 28 },
  xAxis: {
    type: 'category',
    data: props.data.map(d => d.date),
    axisLabel: { color: c.axis, fontSize: 10, fontFamily: 'DM Mono' },
    axisLine: { lineStyle: { color: c.axisLine } },
    splitLine: { show: false },
  },
  yAxis: {
    type: 'value',
    min: yRange.value.min,
    max: yRange.value.max,
    axisLabel: { color: c.axis, fontSize: 10, fontFamily: 'DM Mono', formatter: v => v.toFixed(3) },
    splitLine: { lineStyle: { color: c.split, type: 'dashed' } },
  },
  series: [{
    type: 'line',
    data: props.data.map(d => d.nav),
    smooth: 0.3,
    symbol: 'none',
    lineStyle: { width: 2, color: c.accent },
    areaStyle: {
      color: {
        type: 'linear', x: 0, y: 0, x2: 0, y2: 1,
        colorStops: [
          { offset: 0, color: c.areaTop },
          { offset: 1, color: c.areaBottom }
        ]
      }
    },
    markLine: {
      silent: true,
      symbol: 'none',
      label: { show: false },   /* 默认会把 1.000 标在右端，看起来像多出来一个数字 */
      data: [{ yAxis: 1, lineStyle: { color: c.split, type: 'dashed', width: 1 } }]
    }
  }]
  }
})
</script>

<style scoped>
.nav-chart { height: 100%; display: flex; align-items: stretch; }
.nav-chart > div { flex: 1; min-height: 0; }
.nav-empty {
  flex: 1; display: flex; flex-direction: column; align-items: center;
  justify-content: center; gap: 8px; color: var(--qt-text-3);
}
.nav-empty-icon { font-size: 26px; opacity: .5; }
.nav-empty-text { font-size: 12px; }
</style>
