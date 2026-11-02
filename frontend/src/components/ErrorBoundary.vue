<template>
  <slot v-if="!state.err" />

  <div v-else class="eb-wrap" role="alert">
    <div class="eb-card">
      <div class="eb-head">
        <span class="eb-dot" aria-hidden="true"></span>
        <h3 class="eb-title">这个模块渲染出错</h3>
      </div>

      <div class="eb-msg">
        <span class="eb-msg-text">{{ message }}</span>
      </div>

      <div class="eb-actions">
        <button type="button" class="eb-btn" @click="reload">重新加载页面</button>
      </div>

      <p class="eb-hint">已记录到控制台，不影响其他模块</p>
    </div>
  </div>
</template>

<script setup>
import { computed, reactive, onErrorCaptured } from 'vue'

// 子视图渲染 / 生命周期里抛出的错误只落在这一块，不再冒泡成整页白屏。
// 用 reactive 而不是 ref：卡片读 err.message，同时保留 info 方便对着控制台定位。
const state = reactive({ err: null, info: '' })

onErrorCaptured((err, instance, info) => {
  state.err = err
  state.info = info
  // 返回 false 会截断冒泡，全局 errorHandler 收不到，所以这里自己记一条；
  // 卡片上「已记录到控制台」指的就是这条。
  console.error('[error-boundary]', info, err)
  return false
})

// err 可能不是 Error（比如 reject('xxx')），兜底转成字符串，别让卡片自己再抛一次
const message = computed(() => {
  const e = state.err
  if (!e) return ''
  return e.message || String(e)
})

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

.eb-actions {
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

.eb-hint {
  margin: 10px 0 0;
  font-family: var(--qt-font-ui);
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--qt-text-2);
}
</style>
