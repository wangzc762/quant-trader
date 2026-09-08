import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import { useModeStore } from './mode'

// 任务进度按模式（sim/real）分桶：实盘任务结束/运行不会影响模拟模式显示。
// 后端 WS 推送与 /api/progress 均带 mode 字段；展示层 current 始终是
// 当前界面模式的任务。
export const useProgressStore = defineStore('progress', () => {
  const byMode  = ref({ sim: null, real: null })
  const historyByMode = ref({ sim: [], real: [] })
  const expanded = ref(false)

  const modeStore = useModeStore()

  function update(data) {
    if (!data || !data.mode) return          // 空推送/null 不误清其他模式
    const m = data.mode
    const prev = byMode.value[m]
    byMode.value[m] = data
    if (data.status === 'done' || data.status === 'error') {
      const h = historyByMode.value[m]
      const idx = h.findIndex(x => x.task_id === data.task_id)
      if (idx === -1) h.unshift(data)
      else h[idx] = data
      if (h.length > 10) h.pop()
    }
  }

  function loadHistory(h, mode) {
    if (mode && Array.isArray(h)) historyByMode.value[mode] = h
  }

  // 服务器确认某模式没有任务（/api/progress 返回 current: null）时清空其分桶。
  // 用于错过结束推送后切换模式补查：陈旧缓存若不清，页面会一直显示“运行中”。
  // 短暂的竞态误清（null 响应与新的 running 推送交错）会随下一条 WS 推送自愈。
  function clear(mode) {
    if (mode) byMode.value[mode] = null
  }

  const current = computed(() => byMode.value[modeStore.mode])
  const isActive = computed(() => !!current.value && current.value.status === 'running')
  const pct      = computed(() => current.value?.pct ?? 0)

  return { byMode, historyByMode, expanded, update, loadHistory, clear,
           current, isActive, pct }
})