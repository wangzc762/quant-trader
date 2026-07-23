import { defineStore } from 'pinia'
import { ref } from 'vue'

let _id = 0

export const useToastStore = defineStore('toast', () => {
  const toasts = ref([])   // { id, msg, type }

  function push(msg, type = 'info', duration = 3000) {
    if (!msg) return
    const id = ++_id
    toasts.value.push({ id, msg: String(msg), type })
    if (duration > 0) {
      setTimeout(() => dismiss(id), duration)
    }
    return id
  }

  function dismiss(id) {
    const i = toasts.value.findIndex(t => t.id === id)
    if (i !== -1) toasts.value.splice(i, 1)
  }

  const success = (m, d) => push(m, 'success', d)
  const error   = (m, d) => push(m, 'error', d ?? 5000)   // 错误停留久一点
  const info    = (m, d) => push(m, 'info', d)

  return { toasts, push, dismiss, success, error, info }
})
