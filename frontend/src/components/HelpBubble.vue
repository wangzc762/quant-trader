<template>
  <!-- 悬浮问号（可拖拽） -->
  <div class="help-bubble" :class="{ dragging, open: panelOpen }"
       :style="{ left: pos.x + 'px', top: pos.y + 'px' }"
       @pointerdown="onPointerDown" ref="bubbleEl">
    <span class="help-q">?</span>
  </div>

  <!-- 帮助面板 -->
  <transition name="help-pop">
    <div v-if="panelOpen" class="help-panel" :style="panelStyle" @pointerdown.stop>
      <div class="hp-header">
        <div class="hp-title">
          <span class="hp-icon">◈</span>
          {{ help.title }}
        </div>
        <button class="hp-close" @click="panelOpen = false">✕</button>
      </div>
      <div class="hp-body">
        <p class="hp-intro">{{ help.intro }}</p>
        <div v-for="(sec, i) in help.sections" :key="i" class="hp-section">
          <div class="hp-section-title">{{ sec.h }}</div>
          <ul class="hp-list">
            <li v-for="(item, j) in sec.items" :key="j">{{ item }}</li>
          </ul>
        </div>
        <div class="hp-foot">拖动 <b>?</b> 图标可移动位置 · 点击空白处关闭</div>
      </div>
    </div>
  </transition>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { getHelp } from '../helpContent'

const BUBBLE = 44           // 气泡直径
const PANEL_W = 400         // 面板宽度
const MARGIN = 12

const route = useRoute()
const router = useRouter()
const help = computed(() => getHelp(route.path))

const panelOpen = ref(false)
const dragging = ref(false)
const bubbleEl = ref(null)

// ── 位置（localStorage 记忆）────────────────────────────
function defaultPos() {
  return { x: window.innerWidth - BUBBLE - 24, y: window.innerHeight - BUBBLE - 24 }
}
function loadPos() {
  try {
    const saved = JSON.parse(localStorage.getItem('help-bubble-pos'))
    if (saved && Number.isFinite(saved.x) && Number.isFinite(saved.y)) return clamp(saved)
  } catch {}
  return defaultPos()
}
function clamp(p) {
  return {
    x: Math.min(Math.max(p.x, MARGIN), window.innerWidth - BUBBLE - MARGIN),
    y: Math.min(Math.max(p.y, MARGIN), window.innerHeight - BUBBLE - MARGIN),
  }
}
const pos = ref(loadPos())

// ── 拖拽 vs 点击 ────────────────────────────────────────
let drag = null

function onPointerDown(e) {
  drag = { sx: e.clientX, sy: e.clientY, ox: pos.value.x, oy: pos.value.y, moved: false }
  dragging.value = true
  window.addEventListener('pointermove', onPointerMove)
  window.addEventListener('pointerup', onPointerUp)
  e.preventDefault()
}
function onPointerMove(e) {
  if (!drag) return
  const dx = e.clientX - drag.sx
  const dy = e.clientY - drag.sy
  if (Math.abs(dx) + Math.abs(dy) > 5) drag.moved = true
  if (drag.moved) pos.value = clamp({ x: drag.ox + dx, y: drag.oy + dy })
}
function onPointerUp() {
  window.removeEventListener('pointermove', onPointerMove)
  window.removeEventListener('pointerup', onPointerUp)
  dragging.value = false
  if (drag) {
    if (drag.moved) {
      localStorage.setItem('help-bubble-pos', JSON.stringify(pos.value))
    } else {
      panelOpen.value = !panelOpen.value
    }
  }
  drag = null
}

// ── 面板定位：按气泡所在象限翻转 ─────────────────────────
const panelStyle = computed(() => {
  const onRight = pos.value.x + BUBBLE / 2 > window.innerWidth / 2
  const onBottom = pos.value.y + BUBBLE / 2 > window.innerHeight / 2
  // 手机上 400px 比视口还宽，面板会被裁掉一截
  const style = { width: Math.min(PANEL_W, window.innerWidth - MARGIN * 2) + 'px' }
  if (onRight) style.right = Math.max(window.innerWidth - pos.value.x - BUBBLE, MARGIN) + 'px'
  else         style.left  = Math.max(pos.value.x, MARGIN) + 'px'
  if (onBottom) style.bottom = Math.max(window.innerHeight - pos.value.y + 10, MARGIN) + 'px'
  else          style.top    = Math.min(pos.value.y + BUBBLE + 10, window.innerHeight - 200) + 'px'
  return style
})

// ── 全局交互 ────────────────────────────────────────────
function onDocDown(e) {
  if (panelOpen.value && bubbleEl.value && !bubbleEl.value.contains(e.target)) {
    panelOpen.value = false
  }
}
function onResize() { pos.value = clamp(pos.value) }
function onKeydown(e) { if (e.key === 'Escape') panelOpen.value = false }

onMounted(() => {
  document.addEventListener('pointerdown', onDocDown)
  window.addEventListener('resize', onResize)
  window.addEventListener('keydown', onKeydown)
  // 等初始导航完成再检查 help 参数，避免被 route watch 立即关闭
  router.isReady().then(() => {
    if (new URLSearchParams(location.search).get('help') === '1') panelOpen.value = true
  })
})
onUnmounted(() => {
  document.removeEventListener('pointerdown', onDocDown)
  window.removeEventListener('resize', onResize)
  window.removeEventListener('keydown', onKeydown)
})

// 切换页面自动收起
watch(() => route.path, () => { panelOpen.value = false })
</script>

<style scoped>
.help-bubble {
  position: fixed;
  width: 44px; height: 44px;
  border-radius: 50%;
  background: linear-gradient(135deg, color-mix(in srgb, var(--qt-accent) 16%, transparent), color-mix(in srgb, var(--qt-accent) 6%, transparent));
  border: 1px solid color-mix(in srgb, var(--qt-accent) 45%, transparent);
  backdrop-filter: blur(6px);
  display: flex; align-items: center; justify-content: center;
  cursor: grab;
  z-index: 320;
  box-shadow: 0 4px 18px rgba(0,0,0,0.35), 0 0 12px color-mix(in srgb, var(--qt-accent) 12%, transparent);
  transition: transform .18s ease, box-shadow .18s ease, border-color .18s ease;
  user-select: none;
  touch-action: none;
}
.help-bubble:hover {
  transform: scale(1.08);
  border-color: var(--qt-accent);
  box-shadow: 0 6px 22px rgba(0,0,0,0.4), 0 0 18px color-mix(in srgb, var(--qt-accent) 25%, transparent);
}
.help-bubble.dragging { cursor: grabbing; transform: scale(1.12); transition: none; }
.help-bubble.open { border-color: var(--qt-accent); background: color-mix(in srgb, var(--qt-accent) 22%, transparent); }.help-q {
  font-family: var(--font-ttl), var(--font-num), monospace;
  font-size: 20px; font-weight: 700;
  color: var(--qt-accent);
  text-shadow: 0 0 8px color-mix(in srgb, var(--qt-accent) 40%, transparent);
  pointer-events: none;
}

.help-panel {
  position: fixed;
  z-index: 310;
  background: var(--qt-bg-elev);
  border: 1px solid var(--qt-line);
  border-radius: 12px;
  box-shadow: 0 12px 48px rgba(0,0,0,0.5), 0 0 0 1px color-mix(in srgb, var(--qt-accent) 6%, transparent);
  overflow: hidden;
  max-height: min(70vh, 640px);
  display: flex; flex-direction: column;
}
.help-panel::before {
  content: '';
  position: absolute; top: 0; left: 0; right: 0; height: 2px;
  background: linear-gradient(90deg, transparent, var(--qt-accent), transparent);
  opacity: .6;
}

.hp-header {
  display: flex; align-items: center; justify-content: space-between;
  padding: 14px 18px;
  border-bottom: 1px solid var(--qt-line);
  flex-shrink: 0;
}
.hp-title {
  display: flex; align-items: center; gap: 8px;
  font-family: var(--font-ttl);
  font-size: 15px; letter-spacing: 1px;
  color: var(--qt-accent);
}
.hp-icon { font-size: 13px; opacity: .8; }
.hp-close {
  background: transparent; border: none; cursor: pointer;
  color: var(--qt-text-2); font-size: 13px;
  width: 26px; height: 26px; border-radius: 6px;
  transition: all .15s;
}
.hp-close:hover { color: var(--qt-text-1); background: rgba(255,255,255,0.06); }

.hp-body { padding: 14px 18px 12px; overflow-y: auto; }
.hp-intro {
  margin: 0 0 14px;
  color: var(--qt-text-1);
  font-size: 13px; line-height: 1.7;
  padding: 10px 12px;
  background: color-mix(in srgb, var(--qt-accent) 6%, transparent);
  border-left: 2px solid var(--qt-accent);
  border-radius: 0 6px 6px 0;
}
.hp-section { margin-bottom: 14px; }
.hp-section-title {
  font-family: var(--font-num);
  font-size: 11px; letter-spacing: 2px;
  color: var(--qt-accent);
  text-transform: uppercase;
  margin-bottom: 7px;
  display: flex; align-items: center; gap: 8px;
}
.hp-section-title::after {
  content: ''; flex: 1; height: 1px;
  background: linear-gradient(90deg, color-mix(in srgb, var(--qt-accent) 25%, transparent), transparent);
}
.hp-list { margin: 0; padding: 0 0 0 4px; list-style: none; }
.hp-list li {
  position: relative;
  padding: 3px 0 3px 16px;
  font-size: 12.5px; line-height: 1.65;
  color: var(--qt-text-2);
}
.hp-list li::before {
  content: '·';
  position: absolute; left: 4px;
  color: var(--qt-accent);
  font-weight: 700;
}
.hp-foot {
  margin-top: 4px; padding-top: 10px;
  border-top: 1px dashed var(--qt-line);
  font-size: 11px; color: var(--qt-text-2);
  text-align: center; letter-spacing: .5px;
}
.hp-foot b { color: var(--qt-accent); }

.help-pop-enter-active { transition: opacity .18s ease, transform .18s ease; }
.help-pop-leave-active { transition: opacity .12s ease, transform .12s ease; }
.help-pop-enter-from, .help-pop-leave-to { opacity: 0; transform: translateY(8px) scale(.98); }
</style>
