<template>
  <div class="toast-host">
    <transition-group name="toast-anim">
      <div v-for="t in toast.toasts" :key="t.id" class="toast-item" :class="t.type"
           @click="toast.dismiss(t.id)">
        <span class="toast-icon">{{ icon(t.type) }}</span>
        <span class="toast-msg">{{ t.msg }}</span>
      </div>
    </transition-group>
  </div>
</template>

<script setup>
import { useToastStore } from '../stores/toast'
const toast = useToastStore()
const icon = t => ({ success: '✓', error: '✕', info: 'ℹ' }[t] || 'ℹ')
</script>

<style scoped>
.toast-host {
  position: fixed;
  bottom: 24px; right: 24px;
  z-index: 1000;
  display: flex; flex-direction: column; gap: 10px;
  align-items: flex-end;
  pointer-events: none;
}
.toast-item {
  pointer-events: auto;
  display: flex; align-items: flex-start; gap: 10px;
  max-width: 420px;
  padding: 12px 16px;
  border-radius: 9px;
  background: var(--qt-bg-elev);
  border: 1px solid var(--qt-line);
  box-shadow: 0 8px 28px rgba(0,0,0,0.4);
  font-family: var(--font-num);
  font-size: 13px; line-height: 1.5;
  letter-spacing: .3px;
  color: var(--qt-text-1);
  cursor: pointer;
  backdrop-filter: blur(6px);
}
.toast-item.success { border-color: color-mix(in srgb, var(--qt-ok) 50%, transparent); }
.toast-item.error   { border-color: color-mix(in srgb, var(--qt-up) 50%, transparent); }
.toast-item.info    { border-color: color-mix(in srgb, var(--qt-accent) 45%, transparent); }
.toast-icon { flex-shrink: 0; font-weight: 700; }
.toast-item.success .toast-icon { color: var(--qt-down); }
.toast-item.error   .toast-icon { color: var(--qt-up); }
.toast-item.info    .toast-icon { color: var(--qt-accent); }
.toast-msg { white-space: pre-line; word-break: break-word; }

.toast-anim-enter-active { transition: all .25s cubic-bezier(.2,.8,.2,1); }
.toast-anim-leave-active { transition: all .18s ease; }
.toast-anim-enter-from { opacity: 0; transform: translateX(30px); }
.toast-anim-leave-to   { opacity: 0; transform: translateX(30px); }
.toast-anim-move { transition: transform .2s ease; }
</style>
