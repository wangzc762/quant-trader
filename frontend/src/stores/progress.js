import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import { useModeStore } from './mode'

// 任务进度按模式（sim/real）分桶：实盘任务结束/运行不会影响模拟模式显示。
// 后端 WS 推送与 /api/progress 均带 mode 字段；展示层 current 始终是
// 当前界面模式的任务。
//
// 双通道旧响应保护（每模式独立）：
// - wsRev：仅 WS 推送应用时递增。HTTP 补查携带“发起时 wsRev”，返回后若
//   期间有 WS 推送（版本已变化）则该响应作废 —— 防止「旧空响应清除新任务」
//   「旧 running 响应把完成态改回运行中」（任务结束后未必再有推送，不能依赖
//   后续自愈）。
// - reqSeq：HTTP 补查携带“发起时请求序号”，只有最后发起的请求能应用结果。
//   先返回的旧请求因序号过期被丢弃且不触碰任何状态 —— 防止「请求 A 先返回
//   旧状态、请求 B 后返回最新状态却因版本不匹配被误杀」。
export const useProgressStore = defineStore('progress', () => {
  const byMode  = ref({ sim: null, real: null })
  const historyByMode = ref({ sim: [], real: [] })
  const expanded = ref(false)
  const wsRev = ref({ sim: 0, real: 0 })
  const reqSeq = ref({ sim: 0, real: 0 })

  const modeStore = useModeStore()

  function bumpWs(m) { wsRev.value[m] = (wsRev.value[m] || 0) + 1 }
  function wsRevOf(mode) { return mode ? (wsRev.value[mode] || 0) : 0 }
  function nextReq(mode) { return ++reqSeq.value[mode] }
  function reqSeqOf(mode) { return mode ? (reqSeq.value[mode] || 0) : 0 }

  function update(data, { fromWs = true } = {}) {
    if (!data || !data.mode) return          // 空推送/null 不误清其他模式
    const m = data.mode
    byMode.value[m] = data
    if (data.status === 'done' || data.status === 'error') {
      const h = historyByMode.value[m]
      const idx = h.findIndex(x => x.task_id === data.task_id)
      if (idx === -1) h.unshift(data)
      else h[idx] = data
      if (h.length > 10) h.pop()
    }
    if (fromWs) bumpWs(m)                    // 仅 WS 来源推进版本
  }

  function loadHistory(h, mode) {
    if (mode && Array.isArray(h)) historyByMode.value[mode] = h
  }

  // 服务器确认某模式没有任务（/api/progress 返回 current: null）时清空其分桶。
  // 用于错过结束推送后切换模式补查：陈旧缓存若不清，页面会一直显示“运行中”。
  function clear(mode) {
    if (mode) byMode.value[mode] = null
  }

  const current = computed(() => byMode.value[modeStore.mode])
  const isActive = computed(() => !!current.value && current.value.status === 'running')
  const pct      = computed(() => current.value?.pct ?? 0)

  return { byMode, historyByMode, expanded, update, loadHistory, clear,
           wsRevOf, nextReq, reqSeqOf, current, isActive, pct }
})