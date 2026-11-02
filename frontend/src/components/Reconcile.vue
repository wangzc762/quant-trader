<template>
  <div class="card">
    <div class="card-header" data-tip="持仓和成交都是手工录入的，没有校验。一处份数敲错，成本价、盈亏、K线上的买卖点位置就全跟着错">
      对账 · 成交流水 vs 持仓
      <span v-if="d.ok" class="tag" :class="tagCls">{{ tagText }}</span>
      <button class="rc-refresh" :disabled="loading" @click="load" title="重新对账">↻</button>
    </div>

    <div class="card-body">
      <div v-if="loading && !d.ok" class="rc-empty">对账中…</div>
      <div v-else-if="!d.ok" class="rc-empty">{{ d.message || '暂无实盘数据' }}</div>

      <template v-else>
        <!-- 概览 -->
        <div class="rc-stats">
          <div class="rc-stat">
            <div class="rcs-val">{{ d.tx_count }}</div><div class="rcs-lab">成交记录</div>
          </div>
          <div class="rc-stat">
            <div class="rcs-val">{{ d.holding_count }}</div><div class="rcs-lab">当前持仓</div>
          </div>
          <div class="rc-stat">
            <div class="rcs-val" :class="d.error_count ? 'bad' : 'good'">{{ d.error_count }}</div>
            <div class="rcs-lab">错误</div>
          </div>
          <div class="rc-stat">
            <div class="rcs-val" :class="d.warn_count ? 'warn' : 'good'">{{ d.warn_count }}</div>
            <div class="rcs-lab">待确认</div>
          </div>
          <div class="rc-stat" :data-tip="realizedTip">
            <div class="rcs-val" :class="pnlCls(d.realized_total)">{{ money(d.realized_total) }}</div>
            <div class="rcs-lab">已实现盈亏（{{ d.realized_count }} 只清仓）</div>
          </div>
        </div>

        <!-- 问题清单 -->
        <div v-if="d.issues.length" class="rc-issues">
          <div v-for="(it, i) in d.issues" :key="i" class="rc-issue" :class="it.level">
            <div class="rci-head">
              <span class="rci-badge" :class="it.level">{{ it.level === 'error' ? '错误' : '待确认' }}</span>
              <span class="rci-code">{{ it.code }}</span>
              <span class="rci-name">{{ it.name !== it.code ? it.name : '' }}</span>
              <span class="rci-type">{{ it.type }}</span>
            </div>
            <p class="rci-detail">{{ it.detail }}</p>
          </div>
          <div class="rc-note">
            对账只报能确定的问题，不会自动改你的数据 —— 请到数据库或录入界面自行核对修正。
            <span v-if="d.realized_unknown?.length">
              {{ d.realized_unknown.join('、') }} 的数据不一致，已实现盈亏算不出来，未计入上面的合计。
            </span>
          </div>
        </div>
        <div v-else class="rc-ok">✓ 流水与持仓完全对得上，没有发现问题</div>

        <!-- 明细 -->
        <button class="rc-toggle" @click="showRows = !showRows">
          {{ showRows ? '▾' : '▸' }} 逐只明细（{{ d.rows.length }} 只）
        </button>
        <div v-if="showRows" class="rc-table-wrap">
          <table class="data-table rc-table">
            <thead><tr>
              <th>代码</th><th>名称</th><th data-tip="成交记录条数">笔数</th>
              <th data-tip="累计买入份数">买入</th><th data-tip="累计卖出份数">卖出</th>
              <th data-tip="按流水推算的净持仓">流水净量</th>
              <th data-tip="持仓表里记的份数">持仓量</th>
              <th data-tip="已清仓标的的卖出额减买入额">已实现</th>
              <th>状态</th>
            </tr></thead>
            <tbody>
              <tr v-for="r in d.rows" :key="r.code" :class="'rc-row-' + r.status">
                <td class="num amber">{{ r.code }}</td>
                <td>{{ r.name !== r.code ? r.name : '-' }}</td>
                <td class="num">{{ r.tx_count }}</td>
                <td class="num">{{ r.buy_qty || '-' }}</td>
                <td class="num">{{ r.sell_qty || '-' }}</td>
                <td class="num" :class="{ bad: r.tx_qty !== r.holding_qty }">{{ r.tx_qty }}</td>
                <td class="num" :class="{ bad: r.tx_qty !== r.holding_qty }">{{ r.holding_qty }}</td>
                <td class="num" :class="pnlCls(r.realized)">
                  {{ r.realized == null ? '-' : money(r.realized) }}
                </td>
                <td>
                  <span class="tag" :class="statusTag(r.status)">
                    {{ r.status === 'ok' ? '正常' : r.status === 'warn' ? '待确认' : '错误' }}
                  </span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="rc-time">对账于 {{ d.checked_at }}</div>
      </template>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'

const d = ref({})
const loading = ref(false)
const showRows = ref(false)

const tagCls = computed(() =>
  d.value.error_count ? 'tag-veto' : d.value.warn_count ? 'tag-hold' : 'tag-pass')
const tagText = computed(() =>
  d.value.error_count ? `${d.value.error_count} 处错误`
  : d.value.warn_count ? `${d.value.warn_count} 处待确认` : '全部对上')

const realizedTip = computed(() => {
  const u = d.value.realized_unknown || []
  const base = '已清仓标的的卖出额减买入额；未含手续费'
  return u.length ? `${base}。${u.join('、')} 数据不一致，未计入` : base
})

const money = v => v == null ? '-'
  : `${+v >= 0 ? '+' : '−'}¥${Math.abs(+v).toLocaleString('zh-CN', { minimumFractionDigits: 2 })}`
// A股习惯：红盈绿亏
const pnlCls = v => v == null || +v === 0 ? '' : (+v > 0 ? 'up' : 'down')
const statusTag = s => s === 'ok' ? 'tag-pass' : s === 'warn' ? 'tag-hold' : 'tag-veto'

async function load() {
  loading.value = true
  try {
    const r = await fetch('/api/reconcile')
    d.value = await r.json()
  } catch (e) {
    d.value = { ok: false, message: '对账失败：' + e }
  } finally { loading.value = false }
}

onMounted(load)
defineExpose({ load })
</script>

<style scoped>
.rc-refresh { float:right;background:none;border:none;color:var(--qt-text-2);cursor:pointer;
  font-size:13px;padding:0 4px;transition:color .2s; }
.rc-refresh:hover { color:var(--qt-accent); }
.rc-empty, .rc-ok { color:var(--qt-text-2);font-size:12px;text-align:center;padding:18px 0; }
.rc-ok { color:var(--qt-down); }
.rc-stats { display:grid;grid-template-columns:repeat(5,1fr);gap:10px;margin-bottom:14px; }
.rc-stat { background:var(--qt-bg-page);border:1px solid var(--qt-line);border-radius:6px;
  padding:11px 10px;text-align:center; }
.rcs-val { font-family:var(--font-num);font-size:19px;font-weight:600;color:var(--qt-text-1);line-height:1.2; }
.rcs-lab { font-size:10px;color:var(--qt-text-2);margin-top:5px; }
.rcs-val.good { color:var(--qt-down); }
.rcs-val.warn { color:var(--qt-accent); }
.rcs-val.bad  { color:var(--qt-up); }
.up   { color:var(--qt-up); }
.down { color:var(--qt-down); }
.num.bad { color:var(--qt-up);font-weight:600; }

.rc-issues { display:flex;flex-direction:column;gap:8px;margin-bottom:12px; }
.rc-issue { border:1px solid var(--qt-line);border-radius:6px;padding:10px 12px; }
.rc-issue.error { background:color-mix(in srgb, var(--qt-up) 7%, transparent);border-color:color-mix(in srgb, var(--qt-up) 28%, transparent); }
.rc-issue.warn  { background:color-mix(in srgb, var(--qt-accent) 6%, transparent);border-color:color-mix(in srgb, var(--qt-accent) 25%, transparent); }
.rci-head { display:flex;align-items:baseline;gap:8px;flex-wrap:wrap;margin-bottom:5px; }
.rci-badge { font-size:10px;padding:1px 6px;border-radius:3px;font-weight:600; }
/* 用描边不用填色：同色系的底会把文字对比度吃掉（实测亮色主题下
   琥珀字压琥珀底只有 2.99，发虚）。描边后对比度回到全站既有水平 */
.rci-badge.error { border:1px solid color-mix(in srgb, var(--qt-up) 45%, transparent);color:var(--qt-up); }
.rci-badge.warn  { border:1px solid color-mix(in srgb, var(--qt-accent) 50%, transparent);color:var(--qt-accent); }
.rci-code { font-family:var(--font-num);font-size:12px;color:var(--qt-accent); }
.rci-name { font-size:12px;color:var(--qt-text-1); }
.rci-type { font-size:11px;color:var(--qt-text-2);margin-left:auto; }
.rci-detail { margin:0;font-size:12px;line-height:1.65;color:var(--qt-text-1); }
.rc-note { font-size:11px;color:var(--qt-text-2);line-height:1.6;padding:8px 12px;
  background:var(--qt-bg-page);border:1px solid var(--qt-line);border-radius:6px; }

.rc-toggle { background:none;border:none;color:var(--qt-text-2);cursor:pointer;font-size:12px;
  padding:6px 0;font-family:var(--font-ui); }
.rc-toggle:hover { color:var(--qt-accent); }
.rc-table-wrap { overflow-x:auto; }
.rc-table { font-size:12px; }
.rc-row-error { background:color-mix(in srgb, var(--qt-up) 5%, transparent); }
.rc-row-warn  { background:color-mix(in srgb, var(--qt-accent) 4%, transparent); }
.rc-time { font-size:10px;color:var(--qt-text-2);text-align:right;margin-top:8px;
  font-family:var(--font-num); }
@media (max-width:900px) { .rc-stats { grid-template-columns:repeat(2,1fr); } }
</style>
