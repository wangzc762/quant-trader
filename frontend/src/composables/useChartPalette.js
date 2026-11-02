// 图表配色：ECharts 的 option 是 JS 对象，拿不到 CSS 变量，这里按主题给一套。
// v3（2026-11-02）：跟着「墨蓝工作台」走 —— 靛紫折线、冷灰坐标轴，不再用琥珀。
import { computed } from 'vue'
import { useThemeStore } from '../stores/theme'

export function useChartPalette() {
  const theme = useThemeStore()
  return computed(() => theme.isDark
    ? {
        axis: '#8a94a6',
        axisLine: 'rgba(148,163,184,0.16)',
        split: 'rgba(148,163,184,0.08)',
        tipBg: '#151b27',
        tipBorder: 'rgba(148,163,184,0.2)',
        tipText: '#e9edf6',
        tipSub: '#9aa5b8',
        up: '#ff5c6c',
        down: '#2bd48a',
        accent: '#8b84ff',
        areaTop: 'rgba(139,132,255,0.24)',
        areaBottom: 'rgba(139,132,255,0.01)',
        downArea: 'rgba(43,212,138,0.12)',
      }
    : {
        axis: '#8b95a7',
        axisLine: 'rgba(13,18,32,0.10)',
        split: 'rgba(13,18,32,0.06)',
        tipBg: '#ffffff',
        tipBorder: 'rgba(13,18,32,0.10)',
        tipText: '#0d1220',
        tipSub: '#5a6478',
        up: '#e5484d',
        down: '#12a05c',
        accent: '#635bff',
        areaTop: 'rgba(99,91,255,0.18)',
        areaBottom: 'rgba(99,91,255,0.01)',
        downArea: 'rgba(18,160,92,0.10)',
      })
}
