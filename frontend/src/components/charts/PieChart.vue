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

use([PieChart, TooltipComponent, LegendComponent, CanvasRenderer])

const props = defineProps({ data: { type: Array, default: () => [] } })

const COLORS = ['#ff8a4c','#12b981','#ff5c6c','#5b8def','#a98bff','#ff8a4c','#12b981']

const option = computed(() => ({
  backgroundColor: 'transparent',
  tooltip: {
    trigger: 'item',
    backgroundColor: '#0d1424',
    borderColor: 'color-mix(in srgb, var(--qt-accent) 20%, transparent)',
    textStyle: { color: '#c8d4e8', fontFamily: 'DM Mono', fontSize: 12 },
    formatter: ({ name, value, percent }) =>
      `<div style="font-size:11px;color:#5a6a84">${name}</div>
       <div style="color:#ff8a4c">¥${value.toLocaleString('zh-CN',{minimumFractionDigits:2})} &nbsp; <b>${percent}%</b></div>`
  },
  legend: {
    orient: 'vertical', right: 8, top: 'center',
    textStyle: { color: '#5a6a84', fontSize: 11, fontFamily: 'DM Mono' },
    itemWidth: 10, itemHeight: 10,
  },
  series: [{
    type: 'pie',
    radius: ['42%', '68%'],
    center: ['38%', '50%'],
    data: props.data.map((d, i) => ({ ...d, itemStyle: { color: COLORS[i % COLORS.length] } })),
    label: { show: false },
    emphasis: { itemStyle: { shadowBlur: 12, shadowColor: 'color-mix(in srgb, var(--qt-accent) 30%, transparent)' } },
    borderWidth: 2,
    borderColor: '#070b14',
  }]
}))
</script>
