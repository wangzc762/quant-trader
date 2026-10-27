// 图表配色：ECharts 的 option 是 JS 对象，拿不到 CSS 变量，这里按主题给一套。
// 深色沿用终端原色（琥珀坐标系），亮色把轴字/分隔线换成中性灰，避免白底上「看不见」。
import { computed } from 'vue'
import { useThemeStore } from '../stores/theme'

export function useChartPalette() {
  const theme = useThemeStore()
  return computed(() => theme.isDark
    ? {
        axis: '#8b95a8',
        axisLine: 'rgba(240,165,0,0.14)',
        split: 'rgba(240,165,0,0.08)',
        tipBg: '#0d1424',
        tipBorder: 'rgba(240,165,0,0.22)',
        tipText: '#c8d4e8',
        tipSub: '#8b95a8',
        up: '#ff3d6e',
        down: '#00e5a0',
        accent: '#f0a500',
        areaTop: 'rgba(240,165,0,0.2)',
        areaBottom: 'rgba(240,165,0,0.01)',
        downArea: 'rgba(0,229,160,0.12)',
      }
    : {
        axis: '#6b7482',
        axisLine: 'rgba(15,23,42,0.12)',
        split: 'rgba(15,23,42,0.07)',
        tipBg: '#ffffff',
        tipBorder: 'rgba(15,23,42,0.10)',
        tipText: '#1f2329',
        tipSub: '#5b6472',
        up: '#e11d48',
        down: '#0f9d68',
        accent: '#b7791f',
        areaTop: 'rgba(183,121,31,0.16)',
        areaBottom: 'rgba(183,121,31,0.01)',
        downArea: 'rgba(15,157,104,0.10)',
      })
}
