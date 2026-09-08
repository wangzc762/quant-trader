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
  // 每模式版本号：任何 WS/补查成功应用都会递增。
  // HTTP 补查携带“发起时版本”，回来后版本若已变化说明期间有更
  // 新的 WS 推送，该响应作废 —— 防止「旧空响应清除新任务」、
  // 「旧 running 响应把完成状态改回运行中」。
  const rev = ref({ sim: 0, real: 0 })

  const modeStore = useModeStore()

  function bump(m) { rev.value[m] = (rev.value[m] || 0) + 1 }
  function revOf(mode) { return mode ? (rev.value[mode] || 0) : 0 }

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
    bump(m)
  }

  function loadHistory(h, mode) {
    if (mode && Array.isArray(h)) {
      historyByMode.value[mode] = h
      bump(mode)
    }
  }

  // 服务器确认某模式没有任务（/api/progress 返回 current: null）时清空其分桶。
  // 用于错过结束推送后切换模式补查：陈旧缓存若不清，页面会一直显示“运行中”。
  function clear(mode) {
    if (mode) {
      byMode.value[mode] = null
      bump(mode)
    }
  }

  const current = computed(() => byMode.value[modeStore.mode])
  const isActive = computed(() => !!current.value && current.value.status === 'running')
  const pct      = computed(() => current.value?.pct ?? 0)

  return { byMode, historyByMode, expanded, update, loadHistory, clear,
           revOf, current, isActive, pct }
})