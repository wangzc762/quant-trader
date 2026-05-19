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

const COLORS = ['#f0a500','#00e5a0','#ff3d6e','#4d9fff','#c77dff','#ff9f43','#26de81']

const option = computed(() => ({
  backgroundColor: 'transparent',
  tooltip: {
    trigger: 'item',
    backgroundColor: '#0d1424',
    borderColor: 'rgba(240,165,0,0.2)',
    textStyle: { color: '#c8d4e8', fontFamily: 'DM Mono', fontSize: 12 },
    formatter: ({ name, value, percent }) =>
      `<div style="font-size:11px;color:#5a6a84">${name}</div>
       <div style="color:#f0a500">¥${value.toLocaleString('zh-CN',{minimumFractionDigits:2})} &nbsp; <b>${percent}%</b></div>`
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
    emphasis: { itemStyle: { shadowBlur: 12, shadowColor: 'rgba(240,165,0,0.3)' } },
    borderWidth: 2,
    borderColor: '#070b14',
  }]
}))
</script>
