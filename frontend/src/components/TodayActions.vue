<template>
  <div class="card today-card">
    <div class="card-header today-head">
      <span>◆ 今日待办 · AI 决策清单</span>
      <span class="today-meta">
        <span v-if="data?.analyzed_at" class="num">分析于 {{ data.analyzed_at?.slice(5,16) }}</span>
        <button class="today-refresh" @click="load" :disabled="loading" data-tip="刷新待办">↻</button>
      </span>
    </div>

    <div class="today-body">
      <!-- 空态 -->
      <div v-if="!loading && isEmpty" class="today-empty">
        <span class="te-icon">✓</span>
        <div>
          <div class="te-title">暂无待办</div>
          <div class="te-sub">{{ data?.analyzed_at ? '最近一次分析没有需要立即处理的建议' : '还没有分析结果，点右上角「立即分析」开始' }}</div>
        </div>
      </div>

      <div v-else class="today-grid">
        <!-- 建议卖出（持仓） -->
        <div v-if="data.sell?.length" class="act-col">
          <div class="act-col-head sell">建议卖出 <b>{{ data.sell.length }}</b></div>
          <div v-for="a in data.sell" :key="'s'+a.code" class="act-item">
            <div class="act-line1">
              <span class="act-code">{{ a.code }}</span>
              <span class="act-name">{{ a.name || '' }}</span>
              <span class="act-kind sell">{{ a.kind }}</span>
            </div>
            <div class="act-line2">
              持有 {{ a.held_qty }} 股
              <span v-if="a.pnl_pct != null" :class="a.pnl_pct >= 0 ? 'c-up' : 'c-down'">· 盈亏 {{ a.pnl_pct }}%</span>
            </div>
            <div class="act-reason">{{ a.reason }}</div>
          </div>
        </div>

        <!-- 建议买入 -->
        <div v-if="data.buy?.length" class="act-col">
          <div class="act-col-head buy">建议买入 <b>{{ data.buy.length }}</b></div>
          <div v-for="a in data.buy" :key="'b'+a.code" class="act-item">
            <div class="act-line1">
              <span class="act-code">{{ a.code }}</span>
              <span class="act-name">{{ a.name || '' }}</span>
              <span v-if="a.umpire" class="act-umpire" :class="a.umpire.verdict === 'pass' ? 'pass' : 'veto'"
                    :data-tip="`ML裁判 ${a.umpire.reason}`">⚖{{ Math.round((a.umpire.probability||0)*100) }}%</span>
            </div>
            <div class="act-line2">
              <span v-if="a.confidence != null">置信 {{ Math.round(a.confidence*100) }}%</span>
              <span v-if="a.final_quantity">· 建议 {{ a.final_quantity }} 股</span>
              <span v-if="a.final_amount">· {{ money(a.final_amount) }}</span>
            </div>
            <div class="act-reason">{{ a.reason }}</div>
          </div>
        </div>

        <!-- 持仓预警 -->
        <div v-if="data.watch?.length" class="act-col">
          <div class="act-col-head watch">持仓预警 <b>{{ data.watch.length }}</b></div>
          <div v-for="a in data.watch" :key="'w'+a.code" class="act-item">
            <div class="act-line1">
              <span class="act-code">{{ a.code }}</span>
              <span class="act-name">{{ a.name || '' }}</span>
              <span class="act-kind watch">近止损</span>
            </div>
            <div class="act-line2">
              现价 ¥{{ a.price }} · 止损线 ¥{{ a.stop_line }}
              <span class="c-down">· 距 {{ a.gap_pct }}%</span>
            </div>
          </div>
        </div>

        <!-- 已拦截 -->
        <div v-if="data.blocked?.length" class="act-col">
          <div class="act-col-head blocked">AI想买·被拦 <b>{{ data.blocked.length }}</b></div>
          <div v-for="a in data.blocked" :key="'k'+a.code" class="act-item">
            <div class="act-line1">
              <span class="act-code">{{ a.code }}</span>
              <span class="act-name">{{ a.name || '' }}</span>
            </div>
            <div class="act-reason block-reason">{{ a.reject_reason }}</div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, watch } from 'vue'
import { api } from '../api'
import { useModeStore } from '../stores/mode'
import { usePortfolioStore } from '../stores/portfolio'

const modeStore = useModeStore()
const portfolioStore = usePortfolioStore()
const data = ref({})
const loading = ref(false)

const isEmpty = computed(() => {
  const d = data.value
  return !d || !((d.buy?.length) || (d.sell?.length) || (d.watch?.length) || (d.blocked?.length))
})

async function load() {
  loading.value = true
  try { data.value = (await api.getTodayActions(modeStore.mode)).data || {} }
  catch { data.value = {} }
  finally { loading.value = false }
}

const money = v => Number(v || 0) > 0 ? `¥${Number(v).toLocaleString('zh-CN', {maximumFractionDigits:0})}` : ''

onMounted(load)
watch(() => modeStore.mode, load)
watch(() => portfolioStore.priceUpdateTs, load)   // 价格同步/新信号后刷新
defineExpose({ load })
</script>

<style scoped>
.today-card { margin-bottom:16px; }
.today-head { display:flex;align-items:center;justify-content:space-between; }
.today-meta { display:flex;align-items:center;gap:10px;color:var(--text-dim);font-size:11px;text-transform:none;letter-spacing:0; }
.today-refresh { background:transparent;border:1px solid var(--border);border-radius:5px;color:var(--text-dim);cursor:pointer;width:24px;height:24px;transition:all .15s; }
.today-refresh:hover { border-color:var(--amber);color:var(--amber); }

.today-body { padding:16px 20px; }
.today-empty { display:flex;align-items:center;gap:14px;padding:8px 4px; }
.te-icon { font-size:26px;color:var(--green);flex-shrink:0; }
.te-title { font-size:14px;color:var(--text);margin-bottom:2px; }
.te-sub { font-size:12px;color:var(--text-dim); }

.today-grid { display:grid;grid-template-columns:repeat(auto-fit, minmax(230px, 1fr));gap:16px; }
.act-col-head { font-size:11px;font-family:var(--font-num);letter-spacing:1px;text-transform:uppercase;padding-bottom:8px;margin-bottom:8px;border-bottom:1px solid var(--border);display:flex;justify-content:space-between; }
.act-col-head b { font-family:var(--font-num); }
.act-col-head.sell    { color:var(--green);border-bottom-color:rgba(0,229,160,0.3); }
.act-col-head.buy     { color:var(--red);border-bottom-color:rgba(255,61,110,0.3); }
.act-col-head.watch   { color:var(--amber);border-bottom-color:rgba(240,165,0,0.3); }
.act-col-head.blocked { color:var(--text-dim); }

.act-item { padding:8px 10px;margin-bottom:8px;border-radius:7px;background:rgba(255,255,255,0.02);border:1px solid var(--border);transition:border-color .15s; }
.act-item:hover { border-color:rgba(240,165,0,0.35); }
.act-line1 { display:flex;align-items:center;gap:7px;margin-bottom:4px;flex-wrap:wrap; }
.act-code { font-family:var(--font-num);color:var(--amber);font-weight:600;font-size:13px; }
.act-name { font-size:12px;color:var(--text);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:96px; }
.act-kind { font-size:10px;padding:1px 7px;border-radius:4px;font-family:var(--font-num);margin-left:auto;flex-shrink:0; }
.act-kind.sell  { color:var(--green);border:1px solid rgba(0,229,160,0.4);background:rgba(0,229,160,0.08); }
.act-kind.watch { color:var(--amber);border:1px solid rgba(240,165,0,0.4);background:rgba(240,165,0,0.08); }
.act-umpire { font-size:10px;padding:1px 6px;border-radius:4px;font-family:var(--font-num);margin-left:auto;flex-shrink:0; }
.act-umpire.pass { color:var(--green);border:1px solid rgba(0,229,160,0.4); }
.act-umpire.veto { color:var(--red);border:1px solid rgba(255,61,110,0.4); }
.act-line2 { font-size:11px;color:var(--text-dim);font-family:var(--font-num);margin-bottom:4px; }
.act-reason { font-size:11px;color:var(--text-dim);line-height:1.5;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical; }
.block-reason { color:var(--red);opacity:.85; }
.c-up { color:var(--red); }
.c-down { color:var(--green); }
</style>
