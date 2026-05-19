<template>
  <div class="card">
    <div class="card-header">最新信号</div>
    <div v-if="signals.length" style="padding:4px 0">
      <div v-for="s in signals" :key="s.id" class="signal-row">
        <span :class="actionTag(s.action)" class="tag">{{ s.action }}</span>
        <span class="num signal-code">{{ s.stock_code }}</span>
        <div class="signal-conf-wrap">
          <div class="conf-track">
            <div class="conf-fill" :style="{ width:(s.confidence*100)+'%', background:confColor(s.confidence) }"></div>
          </div>
          <span class="num conf-pct" :style="{ color:confColor(s.confidence) }">
            {{ (s.confidence*100).toFixed(0) }}%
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
defineProps({ signals: { type: Array, default: () => [] } })
const actionTag = a => ({'买入':'tag-buy','卖出':'tag-sell','持有':'tag-hold'}[a]||'tag-hold')
const confColor = v => v>=.8?'var(--green)':v>=.65?'var(--amber)':'var(--red)'
</script>

<style scoped>
.signal-row {
  display: grid;
  grid-template-columns: 44px 76px 1fr 36px;
  align-items: center;
  gap: 10px;
  padding: 10px 20px;
  border-bottom: 1px solid rgba(240,165,0,0.05);
}
.signal-row:last-child { border-bottom: none; }
.signal-code { font-size:13px; }
.signal-conf-wrap { display:flex; align-items:center; gap:8px; min-width:0; }
.conf-track { flex:1; height:3px; background:rgba(255,255,255,0.08); border-radius:2px; overflow:hidden; }
.conf-fill  { height:100%; border-radius:2px; transition:width .4s ease; }
.conf-pct   { font-size:11px; white-space:nowrap; flex-shrink:0; }
.signal-status { justify-content:center; }
</style>
