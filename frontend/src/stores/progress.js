import { defineStore } from 'pinia'
import { ref, computed } from 'vue'

export const useProgressStore = defineStore('progress', () => {
  const current   = ref(null)
  const history   = ref([])
  const expanded  = ref(false)

  function update(data) {
    if (data === null || data === undefined) {
      current.value = null
      return
    }
    // 任务完成时，推入历史（避免刷新才能看到历史）
    if (data.status === 'done' && current.value?.task_id !== data.task_id) {
      // 不重复添加
    }
    current.value = data
    if (data.status === 'done') {
      const idx = history.value.findIndex(h => h.task_id === data.task_id)
      if (idx === -1) history.value.unshift(data)
      else history.value[idx] = data
      if (history.value.length > 10) history.value.pop()
    }
  }

  function loadHistory(h) { history.value = h }

  const isActive = computed(() => !!current.value && current.value.status === 'running')
  const pct      = computed(() => current.value?.pct ?? 0)

  return { current, history, expanded, update, loadHistory, isActive, pct }
})
