<template>
  <v-chart :option="option" autoresize />
</template>

<script setup>
import { computed } from 'vue'
import { use } from 'echarts/core'
import { PieChart } from 'echarts/charts'
import { TooltipComponent, LegendComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import VChart from 'vue-echarts'
import { useChartPalette } from '../../composables/useChartPalette'
import { fmtMoney } from '../../utils/format.js'

use([PieChart, TooltipComponent, LegendComponent, CanvasRenderer])

const props = defineProps({ data: { type: Array, default: () => [] } })
const pal = useChartPalette()

// 8 个两两不同的分类色：前 3 个随主题走（accent / down / up），后 5 个是固定色相。
// ECharts 画布不解析 CSS 变量，所以系列色必须是 JS 值，不能写 var(--qt-*)。
const seriesColors = computed(() => [
  pal.value.accent,
  pal.value.down,
  pal.value.up,
  '#a98bff',
  '#22c3dd',
  '#5b8def',
  '#e0a02a',
  '#f472b6',
])

const option = computed(() => {
  const c = pal.value
  const colors = seriesColors.value
  return {
    backgroundColor: 'transparent',
    tooltip: {
      trigger: 'item',
      // tooltip 是渲染在组件 DOM 内的 HTML，可以吃 CSS 变量；画布里的 var() 无效。
      backgroundColor: 'var(--qt-bg-elev)',
      borderColor: 'color-mix(in srgb, var(--qt-accent) 20%, transparent)',
      textStyle: { color: 'var(--qt-text-2)', fontFamily: 'DM Mono', fontSize: 12 },
      formatter: ({ name, value, percent }) =>
        `<div style="font-size:11px;color:var(--qt-text-3)">${name}</div>
         <div style="color:var(--qt-accent)">${fmtMoney(value)} &nbsp; <b>${percent}%</b></div>`
    },
    legend: {
      orient: 'vertical', right: 8, top: 'center',
      textStyle: { color: c.axis, fontSize: 11, fontFamily: 'DM Mono' },
      itemWidth: 10, itemHeight: 10,
    },
    series: [{
      type: 'pie',
      radius: ['42%', '68%'],
      center: ['38%', '50%'],
      data: props.data.map((d, i) => ({ ...d, itemStyle: { color: colors[i % colors.length] } })),
      label: { show: false, color: c.tipSub },
      emphasis: { itemStyle: { shadowBlur: 12, shadowColor: `${c.accent}66` } },
      borderWidth: 2,
      borderColor: c.tipBg,
    }]
  }
})
</script>
