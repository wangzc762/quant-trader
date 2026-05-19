import { defineStore } from 'pinia'
import { ref } from 'vue'

export const useModeStore = defineStore('mode', () => {
  const mode = ref(localStorage.getItem('globalMode') || 'sim')

  function setMode(m) {
    mode.value = m
    localStorage.setItem('globalMode', m)
  }

  function toggle() {
    setMode(mode.value === 'sim' ? 'real' : 'sim')
  }

  const isSim  = () => mode.value === 'sim'
  const isReal = () => mode.value === 'real'

  return { mode, setMode, toggle, isSim, isReal }
})
