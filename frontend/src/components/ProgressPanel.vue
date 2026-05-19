<template>
  <div v-if="store.current || store.history.length" class="progress-panel">
    <!-- 折叠状态：总进度条 -->
    <div class="progress-header" @click="store.expanded = !store.expanded">
      <div class="prog-left">
        <span class="prog-stage-icon">{{ stageIcon }}</span>
        <div class="prog-info">
          <span class="prog-label">{{ stageLabel }}</span>
          <span class="prog-msg">{{ store.current?.message || '无任务运行' }}</span>
        </div>
      </div>
      <div class="prog-right">
        <div v-if="store.isActive" class="prog-bar-wrap" data-tip="当前任务完成进度">
          <div class="prog-bar">
            <div class="prog-fill" :style="{ width: store.pct + '%' }"></div>
          </div>
          <span class="prog-pct">{{ store.pct }}%</span>
        </div>
        <span v-else-if="store.current?.status === 'done'" class="prog-done">✓ 完成</span>
        <span class="prog-toggle">{{ store.expanded ? '▲' : '▼' }}</span>
      </div>
    </div>

    <!-- 展开状态：步骤明细 -->
    <div v-if="store.expanded" class="progress-body">
      <!-- 当前任务明细 -->
      <div v-if="store.current">
        <div class="prog-section-title">
          {{ store.current.stage === 'screening' ? '选股进度' : `分析进度（${store.current.mode === 'real' ? '实盘' : '模拟'}）` }}
          <span style="color:var(--text-dim)">{{ store.current.started_at }}</span>
        </div>
        <!-- 总体进度 -->
        <div class="step-row overall">
          <div class="step-bar-wrap">
            <div class="step-bar"><div class="step-fill" :style="{ width: store.pct + '%' }"></div></div>
          </div>
          <span class="step-count">{{ store.current.current }}/{{ store.current.total }}</span>
        </div>
        <!-- 每个标的 -->
        <div v-for="step in store.current.steps" :key="step.stock" class="step-row">
          <span class="step-icon" :class="step.status">{{ statusIcon(step.status) }}</span>
          <span class="step-stock">{{ step.stock }}</span>
          <span class="step-msg">{{ step.result || step.message }}</span>
          <span class="step-time" v-if="step.elapsed">{{ step.elapsed }}s</span>
        </div>
        <div v-if="!store.current.steps.length" class="step-empty">等待开始...</div>
      </div>

      <!-- 历史任务 -->
      <div v-if="store.history.length" style="margin-top:12px">
        <div class="prog-section-title">历史记录</div>
        <div v-for="task in [...store.history].reverse().slice(0,5)" :key="task.task_id" class="hist-row">
          <span class="hist-icon">{{ task.status === 'done' ? '✓' : '✗' }}</span>
          <span class="hist-label">{{ task.stage === 'screening' ? '选股' : `分析(${task.mode})` }}</span>
          <span class="hist-msg">{{ task.message }}</span>
          <span class="hist-time">{{ task.started_at }}{{ task.finished_at ? ' → '+task.finished_at : '' }}</span>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { useProgressStore } from '../stores/progress'

const store = useProgressStore()

const stageIcon = computed(() => {
  if (!store.current) return '◳'
  return store.current.stage === 'screening' ? '◈' : '◉'
})

const stageLabel = computed(() => {
  if (!store.current) return '无任务'
  const mode = store.current.mode === 'real' ? '实盘' : store.current.mode === 'manual' ? '手动' : '模拟'
  const stage = store.current.stage === 'screening' ? '全市场选股' : `AI深度分析`
  return `${stage} · ${mode}`
})

const statusIcon = s => ({
  running: '⟳', done: '✓', error: '✗', skipped: '—', pending: '○'
}[s] || '○')
</script>

<style scoped>
.progress-panel {
  position: fixed;
  bottom: 20px;
  right: 24px;
  width: 420px;
  background: var(--bg2);
  border: 1px solid var(--border);
  border-radius: 10px;
  box-shadow: 0 8px 32px rgba(0,0,0,0.4);
  z-index: 200;
  overflow: hidden;
  font-family: var(--font-num);
}

.progress-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 12px 16px;
  cursor: pointer;
  gap: 12px;
  border-bottom: 1px solid transparent;
  transition: background .15s;
}
.progress-header:hover { background: rgba(240,165,0,0.04); }

.prog-left  { display:flex;align-items:center;gap:10px;flex:1;min-width:0; }
.prog-stage-icon { font-size:18px;color:var(--amber);animation:pulse 1.5s infinite;flex-shrink:0; }
.prog-info  { display:flex;flex-direction:column;gap:2px;min-width:0; }
.prog-label { font-size:12px;color:var(--text);letter-spacing:.5px;font-weight:600; }
.prog-msg   { font-size:11px;color:var(--text-dim);letter-spacing:.3px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap; }

.prog-right { display:flex;align-items:center;gap:10px;flex-shrink:0; }
.prog-bar-wrap { display:flex;align-items:center;gap:6px; }
.prog-bar  { width:80px;height:4px;background:rgba(255,255,255,0.08);border-radius:2px;overflow:hidden; }
.prog-fill { height:100%;background:var(--amber);border-radius:2px;transition:width .4s ease; }
.prog-pct  { font-size:11px;color:var(--amber);min-width:28px;text-align:right; }
.prog-done { font-size:11px;color:var(--green); }
.prog-toggle { font-size:10px;color:var(--text-dim); }

.progress-body {
  padding: 12px 16px;
  border-top: 1px solid var(--border);
  max-height: 320px;
  overflow-y: auto;
}

.prog-section-title {
  font-size:10px;letter-spacing:2px;color:var(--text-dim);text-transform:uppercase;
  margin-bottom:8px;display:flex;justify-content:space-between;
}

/* 总进度 */
.step-row.overall { display:flex;align-items:center;gap:8px;margin-bottom:10px; }
.step-bar-wrap { flex:1; }
.step-bar { height:5px;background:rgba(255,255,255,0.06);border-radius:3px;overflow:hidden; }
.step-fill { height:100%;background:linear-gradient(90deg,var(--amber),var(--green));border-radius:3px;transition:width .5s ease; }
.step-count { font-size:11px;color:var(--amber);flex-shrink:0;min-width:40px;text-align:right; }

/* 步骤行 */
.step-row {
  display: grid;
  grid-template-columns: 20px 80px 1fr 36px;
  align-items: center;
  gap: 8px;
  padding: 5px 0;
  border-bottom: 1px solid rgba(240,165,0,0.04);
  font-size: 12px;
}
.step-row:last-child { border-bottom:none; }
.step-icon { text-align:center;font-size:12px; }
.step-icon.running { color:var(--amber);animation:pulse 1s infinite; }
.step-icon.done    { color:var(--green); }
.step-icon.error   { color:var(--red); }
.step-icon.skipped { color:var(--text-dim); }
.step-stock { color:var(--amber);font-weight:600; }
.step-msg   { color:var(--text-dim);overflow:hidden;text-overflow:ellipsis;white-space:nowrap; }
.step-time  { color:var(--text-dim);text-align:right;font-size:10px; }
.step-empty { color:var(--text-dim);font-size:11px;text-align:center;padding:8px 0; }

/* 历史 */
.hist-row { display:grid;grid-template-columns:20px 70px 1fr auto;gap:8px;padding:5px 0;font-size:11px;border-bottom:1px solid rgba(240,165,0,0.04);align-items:center; }
.hist-row:last-child { border-bottom:none; }
.hist-icon  { text-align:center;color:var(--green); }
.hist-label { color:var(--amber); }
.hist-msg   { color:var(--text-dim);overflow:hidden;text-overflow:ellipsis;white-space:nowrap; }
.hist-time  { color:var(--text-dim);font-size:10px;flex-shrink:0; }
</style>
