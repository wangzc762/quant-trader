<template>
  <div class="card">
    <div class="card-header">
      最新信号
      <span v-if="repeated > 0" class="header-note">同一标的只留最近一条</span>
    </div>
    <div v-if="merged.length" style="padding:4px 0">
      <div v-for="s in merged" :key="s.stock_code" class="signal-row"
           :data-tip="`${s.candidate_name || s.stock_code} · 最近 ${fmtTime(s.created_at)}${s.count > 1 ? `，共 ${s.count} 次` : ''}`">
        <span :class="actionTag(s.action)" class="tag">{{ s.action }}</span>
        <div class="signal-id">
          <span class="num signal-code">{{ s.stock_code }}<em v-if="s.count > 1" class="signal-count">×{{ s.count }}</em></span>
          <span class="signal-name">{{ s.candidate_name || s.holding_name || '—' }}</span>
        </div>
        <div class="signal-conf-wrap">
          <div class="conf-track">
            <div class="conf-fill" :style="{ width:(s.confidence*100)+'%', background:confColor(s.confidence) }"></div>
          </div>
          <span class="num conf-pct" :style="{ color:confColor(s.confidence) }">
            {{ fmtPct(s.confidence, 0) }}
          </span>
        </div>
        <span :class="s.passed_risk ? 'tag-pass' : 'tag-block'" class="tag signal-status"
          :data-tip="s.passed_risk ? '风控通过，已生成订单' : (s.reject_reason || '风控拦截')">
          {{ s.passed_risk ? '✓' : '✗' }}
        </span>
      </div>
    </div>
    <div v-else class="empty-state" style="padding:32px">
      <div class="empty-icon">◉</div>暂无信号
    </div>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { fmtPct } from '../utils/format.js'

const props = defineProps({ signals: { type: Array, default: () => [] } })

// 后端给的是按时间倒序的全量列表：模拟盘只有两只观察标的时，
// 8 条「最新信号」其实全是 600519/000858 的重复行，看不出变化。
// 这里按代码合并、保留最近一条，次数用 ×N 标出来。
const merged = computed(() => {
  const seen = new Map()
  for (const s of props.signals) {
    const key = s.stock_code
    if (seen.has(key)) { seen.get(key).count += 1; continue }
    seen.set(key, { ...s, count: 1 })
  }
  return [...seen.values()]
})
const repeated = computed(() => props.signals.length - merged.value.length)

const actionTag = a => ({'买入':'tag-buy','卖出':'tag-sell','持有':'tag-hold'}[a]||'tag-hold')
// 置信度低只代表「模型不确定」，不是危险，别用红色（会与涨色冲突）
const confColor = v => v>=.8?'var(--qt-ok)':v>=.65?'var(--qt-accent)':'var(--qt-text-3)'
const fmtTime = t => {
  if (!t) return '—'
  const s = String(t).replace('T', ' ')
  return s.slice(5, 16)
}
</script>

<style scoped>
.header-note { margin-left:8px; font-size:11px; color:var(--qt-text-3); font-weight:400; letter-spacing:0; }
.signal-row {
  display: grid;
  grid-template-columns: 44px 104px 1fr 34px;
  align-items: center;
  gap: 10px;
  padding: 8px 20px;
  border-bottom: 1px solid color-mix(in srgb, var(--qt-accent) 5%, transparent);
}
.signal-row:last-child { border-bottom: none; }
.signal-id { display:flex; flex-direction:column; min-width:0; gap:1px; }
.signal-code { font-size:13px; display:flex; align-items:center; gap:4px; }
.signal-count { font-style:normal; font-size:10px; color:var(--qt-text-3); }
.signal-name {
  font-size:11px; color:var(--qt-text-2);
  overflow:hidden; text-overflow:ellipsis; white-space:nowrap;
}
.signal-conf-wrap { display:flex; align-items:center; gap:8px; min-width:0; }
.conf-track { flex:1; height:4px; background:var(--qt-surface-3); border-radius:2px; overflow:hidden; }
.conf-fill  { height:100%; border-radius:2px; transition:width .4s ease; }
.conf-pct   { font-size:11px; white-space:nowrap; flex-shrink:0; }
.signal-status { justify-content:center; }
</style>
