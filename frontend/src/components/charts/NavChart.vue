<template>
  <v-chart :option="option" autoresize />
</template>

<script setup>
import { computed } from 'vue'
import { use } from 'echarts/core'
import { LineChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, MarkLineComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import VChart from 'vue-echarts'

use([LineChart, GridComponent, TooltipComponent, MarkLineComponent, CanvasRenderer])

const props = defineProps({ data: { type: Array, default: () => [] } })

const option = computed(() => ({
  backgroundColor: 'transparent',
  tooltip: {
    trigger: 'axis',
    backgroundColor: '#0d1424',
    borderColor: 'rgba(240,165,0,0.2)',
    textStyle: { color: '#c8d4e8', fontFamily: 'DM Mono', fontSize: 12 },
    formatter: params => {
      const p = params[0]
      const v = +p.value
      const color = v >= 1 ? '#ff3d6e' : '#00e5a0'
      return `<div style="font-size:11px;color:#5a6a84;margin-bottom:4px">${p.name}</div>
              <div>净值 <span style="color:${color};font-weight:600">${v.toFixed(4)}</span></div>`
    }
  },
  grid: { left: 55, right: 20, top: 16, bottom: 28 },
  xAxis: {
    type: 'category',
    data: props.data.map(d => d.date),
    axisLabel: { color: '#3a4a64', fontSize: 10, fontFamily: 'DM Mono' },
    axisLine: { lineStyle: { color: 'rgba(240,165,0,0.1)' } },
    splitLine: { show: false },
  },
  yAxis: {
    type: 'value',
    scale: true,
    axisLabel: { color: '#3a4a64', fontSize: 10, fontFamily: 'DM Mono', formatter: v => v.toFixed(3) },
    splitLine: { lineStyle: { color: 'rgba(240,165,0,0.06)', type: 'dashed' } },
  },
  series: [{
    type: 'line',
    data: props.data.map(d => d.nav),
    smooth: 0.3,
    symbol: 'none',
    lineStyle: { width: 2, color: '#f0a500' },
    areaStyle: {
      color: {
        type: 'linear', x: 0, y: 0, x2: 0, y2: 1,
        colorStops: [
          { offset: 0, color: 'rgba(240,165,0,0.2)' },
          { offset: 1, color: 'rgba(240,165,0,0.01)' }
        ]
      }
    },
    markLine: {
      silent: true,
      symbol: 'none',
      data: [{ yAxis: 1, lineStyle: { color: 'rgba(240,165,0,0.3)', type: 'dashed', width: 1 } }]
    }
  }]
}))
</script>
