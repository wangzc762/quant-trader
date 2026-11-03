<template>
  <!-- key 挂在 slot 出口上：编译后成为 renderSlot 的 Fragment key，重试时整棵当前视图重建 -->
  <slot v-if="!state.err" :key="attempt" />

  <div v-else class="eb-wrap" role="alert">
    <div class="eb-card">
      <div class="eb-head">
        <span class="eb-dot" aria-hidden="true"></span>
        <h3 class="eb-title">这个模块渲染出错</h3>
      </div>

      <div class="eb-msg">
        <span class="eb-msg-text">{{ message }}</span>
      </div>

      <details class="eb-details">
        <summary class="eb-summary">查看错误详情</summary>
        <div class="eb-detail-body">
          <div class="eb-detail-head">
            <span class="eb-detail-label">message / stack（前 {{ STACK_LINES }} 行）</span>
            <button type="button" class="eb-btn eb-btn-sm" @click="copyDetail">
              {{ copied ? '已复制' : '复制' }}
            </button>
          </div>
          <pre class="eb-pre">{{ detailText }}</pre>
        </div>
      </details>

      <div class="eb-actions">
        <button type="button" class="eb-btn" @click="retry">重试本模块</button>
        <button type="button" class="eb-btn" @click="reload">重新加载页面</button>
      </div>

      <p class="eb-hint">已记录到控制台，不影响其他模块</p>
    </div>
  </div>
</template>

<script setup>
import { computed, reactive, onErrorCaptured, onUnmounted, ref } from 'vue'
import { useToastStore } from '../stores/toast'

const STACK_LINES = 12

// 子视图渲染 / 生命周期里抛出的错误只落在这一块，不再冒泡成整页白屏。
// 用 reactive 而不是 ref：卡片读 err.message，同时保留 info 方便对着控制台定位。
const state = reactive({ err: null, info: '' })

// attempt 只做 key：重试时 +1，强制 <slot> 里的视图重建
const attempt = ref(0)

// 复制按钮的短暂反馈（1.6s 后回到「复制」）
const copied = ref(false)
let copyTimer = 0

// toast 只是锦上添花：边界自己绝不能再抛一次，拿不到 store（如独立挂载/单测）就降级为无提示
let toast = null
try {
  toast = useToastStore()
} catch {
  toast = null
}

onErrorCaptured((err, instance, info) => {
  state.err = err
  state.info = info
  // 返回 false 会截断冒泡，全局 errorHandler 收不到，所以这里自己记一条；
  // 卡片上「已记录到控制台」指的就是这条。
  console.error('[error-boundary]', info, err)
  return false
})

onUnmounted(() => clearTimeout(copyTimer))

// err 可能不是 Error（比如 reject('xxx')），兜底转成字符串，别让卡片自己再抛一次
const message = computed(() => {
  const e = state.err
  if (!e) return ''
  return e.message || String(e)
})

// 详情区：完整 message + stack 前 12 行；读属性本身也兜底，避免怪对象把卡片带崩
const detailText = computed(() => {
  const e = state.err
  if (!e) return ''
  try {
    const msg = e.message ? String(e.message) : String(e)
    const stack = typeof e.stack === 'string' ? e.stack : ''
    const head = stack
      ? stack.split(/\r?\n/).slice(0, STACK_LINES).join('\n')
      : '（浏览器没有提供 stack）'
    return `message：${msg}\n\nstack：\n${head}`
  } catch {
    return '（错误对象无法序列化，详见控制台）'
  }
})

async function copyDetail() {
  // 非安全上下文 / 无权限 / 无剪贴板都只提示，绝不抛错
  try {
    const text = detailText.value
    if (!text) return
    if (!navigator.clipboard || typeof navigator.clipboard.writeText !== 'function') {
      throw new Error('clipboard unavailable')
    }
    await navigator.clipboard.writeText(text)
    copied.value = true
    clearTimeout(copyTimer)
    copyTimer = setTimeout(() => { copied.value = false }, 1600)
    try { toast?.success?.('错误详情已复制') } catch { /* 提示失败无所谓 */ }
  } catch {
    try { toast?.error?.('复制失败，请手动选中详情文本') } catch { /* 提示失败无所谓 */ }
  }
}

// 清空错误后靠递增 key 重建 <slot>：只重挂当前视图，侧栏 / URL / 其他模块状态都不丢
function retry() {
  state.err = null
  state.info = ''
  attempt.value += 1
}

function reload() {
  location.reload()
}
</script>

<style scoped>
/* 出错时用一张卡片替换掉坏掉的子树；宽高都收着，不把页面撑开 */
.eb-wrap {
  display: flex;
  justify-content: center;
  align-items: flex-start;
  width: 100%;
}

.eb-card {
  width: 100%;
  max-width: 560px;
  margin-top: 8px;
  padding: 20px 22px;
  background: var(--qt-bg-card);
  border: 1px solid var(--qt-line);
  border-radius: var(--qt-radius-lg);
  box-shadow: var(--qt-shadow-card);
}

.eb-head {
  display: flex;
  align-items: center;
  gap: 9px;
}

.eb-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex-shrink: 0;
  background: var(--qt-up);
}

.eb-title {
  margin: 0;
  font-family: var(--qt-font-ui);
  font-size: 14px;
  font-weight: 600;
  letter-spacing: .01em;
  color: var(--qt-text-1);
}

.eb-msg {
  margin-top: 12px;
  padding: 10px 12px;
  background: var(--qt-surface-2);
  border-radius: var(--qt-radius-sm);
}

/* 最多两行：line-clamp 生效时出省略号，不支持时靠 max-height 兜底截断 */
.eb-msg-text {
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  max-height: 3.2em;
  overflow: hidden;
  white-space: pre-wrap;
  word-break: break-word;
  font-family: var(--qt-font-num);
  font-size: 12px;
  line-height: 1.6;
  color: var(--qt-text-2);
}

/* 折叠区：默认收起，展开显示完整 message 与 stack 前 12 行 */
.eb-details {
  margin-top: 12px;
  padding-top: 10px;
  border-top: 1px solid var(--qt-line);
}

.eb-summary {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  list-style: none;
  cursor: pointer;
  border-radius: var(--qt-radius-sm);
  font-family: var(--qt-font-ui);
  font-size: 12px;
  line-height: 1.4;
  color: var(--qt-text-2);
  user-select: none;
}

.eb-summary::-webkit-details-marker { display: none; }

.eb-summary::before {
  content: '▸';
  font-size: 10px;
  line-height: 1;
  transition: transform .18s ease;
}

.eb-details[open] .eb-summary::before { transform: rotate(90deg); }

.eb-summary:hover { color: var(--qt-up); }

.eb-summary:focus-visible {
  outline: none;
  box-shadow: var(--qt-focus);
}

.eb-detail-body { margin-top: 8px; }

.eb-detail-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 6px;
}

.eb-detail-label {
  min-width: 0;
  font-family: var(--qt-font-ui);
  font-size: 11px;
  line-height: 1.4;
  color: var(--qt-text-3);
  word-break: break-word;
}

/* 详情：等宽、可选中、只纵向滚动；pre-wrap + anywhere 保证 390 宽堆栈也不横向溢出 */
.eb-pre {
  margin: 0;
  max-width: 100%;
  max-height: 160px;
  overflow-x: hidden;
  overflow-y: auto;
  padding: 9px 10px;
  background: var(--qt-surface-2);
  border: 1px solid var(--qt-line);
  border-radius: var(--qt-radius-sm);
  font-family: var(--qt-font-num);
  font-size: 11.5px;
  line-height: 1.55;
  color: var(--qt-text-2);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  word-break: break-word;
  user-select: text;
  -webkit-user-select: text;
}

.eb-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  margin-top: 14px;
}

.eb-btn {
  height: 32px;
  padding: 0 14px;
  border: 1px solid var(--qt-line);
  border-radius: var(--qt-radius-sm);
  background: var(--qt-bg-card);
  color: var(--qt-text-1);
  font-family: var(--qt-font-ui);
  font-size: 12.5px;
  font-weight: 550;
  letter-spacing: .01em;
  cursor: pointer;
  transition: border-color .18s, color .18s;
}

.eb-btn:hover {
  border-color: var(--qt-up);
  color: var(--qt-up);
}

.eb-btn:focus-visible {
  outline: none;
  box-shadow: var(--qt-focus);
}

/* 复制按钮在详情标题行里，比主按钮小一号 */
.eb-btn-sm {
  flex-shrink: 0;
  height: 24px;
  padding: 0 10px;
  font-size: 11.5px;
}

.eb-hint {
  margin: 10px 0 0;
  font-family: var(--qt-font-ui);
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--qt-text-2);
}
</style>
