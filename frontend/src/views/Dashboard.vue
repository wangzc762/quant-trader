<template>
  <div>
    <div class="page-header">
      <div>
        <div class="page-title">DASHBOARD</div>
        <div class="page-subtitle">{{ today }}</div>
      </div>
      <div style="display:flex;gap:10px">
        <template v-if="isSim">
          <button class="btn btn-ghost" @click="doScreen" :disabled="screening">{{ screening ? '◈ 选股中...' : '◈ 立即选股' }}</button>
          <button class="btn btn-primary" @click="doAnalyze" :disabled="analyzing">{{ analyzing ? '◉ 分析中...' : '◉ 立即分析' }}</button>
        </template>
        <template v-else>
          <button class="btn btn-ghost" @click="syncPrices" :disabled="syncing">{{ syncing ? '↻ 同步中...' : '↻ 同步现价' }}</button>
          <button class="btn btn-ghost" @click="doScreen" :disabled="screening">{{ screening ? '◈ 选股中...' : '◈ 立即选股' }}</button>
          <button class="btn btn-primary" @click="doAnalyze" :disabled="analyzing">{{ analyzing ? '◉ 分析中...' : '◉ 立即分析' }}</button>
        </template>
      </div>
    </div>

    <div v-if="statusMsg" class="status-bar"><span class="status-dot"></span>{{ statusMsg }}</div>

    <!-- 统计卡 -->
    <div class="grid-4" style="margin-bottom:16px">
      <template v-if="isSim && sim">
        <StatCard label="总资产"   :value="fmt(sim.total_assets)"      tip="账户总资产 = 持仓市值 + 可用资金" />
        <StatCard label="可用资金" :value="fmt(sim.cash)"               tip="可立即用于买入的现金余额"
          :sub="`仓位 ${posRatio(sim)}%`" />
        <StatCard label="今日盈亏" :value="fmtPnl(sim.daily_profit)"    tip="今日盈亏 = 当前总资产 - 昨日收盘总资产"
          :valueClass="pnlCls(sim.daily_profit)" :sub="fmtPct(sim.daily_profit_pct)" :subClass="pnlCls(sim.daily_profit_pct)" />
        <StatCard label="累计收益率" :value="fmtPct(sim.total_profit_pct)" tip="累计总盈亏 / 初始资金"
          :valueClass="pnlCls(sim.total_profit_pct)" :sub="`净值 ${simNav}`" />
      </template>
      <template v-else-if="!isSim && real">
        <StatCard label="总投入"   :value="fmt(real.total_cost)"   tip="所有持仓的总买入成本金额" />
        <StatCard label="当前市值" :value="fmt(real.total_value)"  tip="按最新价计算的持仓总市值"
          :sub="`更新: ${real.updated_at?.slice(0,16)||'-'}`" />
        <StatCard label="累计盈亏" :value="fmtPnl(real.profit)"   tip="当前市值 - 总投入成本"
          :valueClass="pnlCls(real.profit)" :sub="fmtPct(real.profit_pct)" :subClass="pnlCls(real.profit_pct)" />
        <StatCard label="收益率"   :value="fmtPct(real.profit_pct)" tip="累计盈亏 / 总投入成本"
          :valueClass="pnlCls(real.profit_pct)" :sub="`${real.holdings?.length||0} 只持仓`" />
      </template>
      <template v-else>
        <div v-for="i in 4" :key="i" class="card" style="padding:20px;height:90px"></div>
      </template>
    </div>

    <!-- 图表 + 信号 -->
    <div class="grid-2" style="margin-bottom:16px">
      <div class="card">
        <div class="card-header">{{ isSim ? '净值曲线' : '资产曲线（每日市值 vs 成本）' }}</div>
        <div style="padding:16px">
          <NavChart v-if="isSim"  :data="store.nav"  style="height:200px" />
          <RealChart v-else       :data="realDailyPnl" style="height:200px" />
        </div>
      </div>
      <SignalPanel :signals="recentSignals" />
    </div>

    <!-- 持仓 -->
    <HoldingsTable v-if="isSim"  :positions="sim?.positions||[]" title="模拟持仓" />
    <div class="card" v-else>
      <div class="card-header">实盘持仓</div>
      <table class="data-table" v-if="real?.holdings?.length">
        <thead><tr>
          <th>分类</th><th data-tip="股票/ETF代码">代码</th><th>名称</th>
          <th data-tip="持有数量">数量</th><th data-tip="买入平均成本价">成本价</th>
          <th data-tip="最近同步价格">现价</th><th data-tip="当前市值">市值</th>
          <th data-tip="持仓盈亏百分比">盈亏%</th>
        </tr></thead>
        <tbody>
          <tr v-for="h in real.holdings" :key="h.id">
            <td><span class="tag tag-hold" style="font-size:10px">{{ h.module }}</span></td>
            <td class="num amber">{{ h.stock_code }}</td>
            <td>{{ h.stock_name || '-' }}</td>
            <td class="num">{{ h.count ?? '-' }}</td>
            <td class="num">{{ h.avg_cost?.toFixed(4) ?? '-' }}</td>
            <td class="num">{{ h.current_price?.toFixed(4) ?? '-' }}</td>
            <td class="num">{{ h.current_amount ? fmt(h.current_amount) : '-' }}</td>
            <td class="num" :class="pnlCls(h.change_pct)">
              {{ h.change_pct != null ? (h.change_pct>0?'+':'')+h.change_pct.toFixed(2)+'%' : '-' }}
            </td>
          </tr>
        </tbody>
      </table>
      <div v-else class="empty-state" style="padding:24px"><div class="empty-icon">◫</div>暂无实盘持仓</div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, watch } from 'vue'
import { usePortfolioStore } from '../stores/portfolio'
import { useModeStore } from '../stores/mode'
import { api } from '../api'
import NavChart      from '../components/charts/NavChart.vue'
import RealChart     from '../components/charts/RealChart.vue'
import StatCard      from '../components/StatCard.vue'
import SignalPanel   from '../components/SignalPanel.vue'
import HoldingsTable from '../components/HoldingsTable.vue'

const store     = usePortfolioStore()
const modeStore = useModeStore()
const isSim     = computed(() => modeStore.mode === 'sim')
const sim       = computed(() => store.portfolio)
const real      = ref(null)
const realDailyPnl = ref([])
const recentSignals = ref([])
const analyzing = ref(false)
const screening = ref(false)
const syncing   = ref(false)
const statusMsg = ref('')
const today = new Date().toLocaleDateString('zh-CN', {year:'numeric',month:'long',day:'numeric',weekday:'long'})
const simNav = computed(() => store.nav.length ? store.nav[store.nav.length-1].nav.toFixed(4) : '1.0000')

async function loadSignals() {
  const res = await api.getSignals(8, undefined, modeStore.mode)
  recentSignals.value = res.data
}

onMounted(async () => {
  const [sigs, rp, dpnl] = await Promise.allSettled([
    api.getSignals(8, undefined, modeStore.mode), api.getRealPortfolio(), api.getRealDailyPnl(90)
  ])
  if (sigs.status === 'fulfilled') recentSignals.value = sigs.value.data
  if (rp.status === 'fulfilled')   real.value = rp.value.data
  if (dpnl.status === 'fulfilled') realDailyPnl.value = dpnl.value.data
})

watch(() => modeStore.mode, loadSignals)

// 每次后端价格同步，刷新实盘持仓数据
watch(() => store.priceUpdateTs, async () => {
  try { real.value = (await api.getRealPortfolio()).data } catch {}
})

async function doAnalyze() {
  analyzing.value = true; statusMsg.value = `[${modeStore.mode}] 分析任务已启动...`
  try { await api.analyzeNow(modeStore.mode) } finally { setTimeout(()=>{analyzing.value=false;statusMsg.value=''},3000) }
}
async function doScreen() {
  screening.value = true; statusMsg.value = '正在扫描全市场...'
  try { await api.screenNow(modeStore.mode) } finally { setTimeout(()=>{screening.value=false;statusMsg.value=''},3000) }
}
async function syncPrices() {
  syncing.value = true; statusMsg.value = '正在同步实时价格...'
  try {
    await api.syncPrices()
    setTimeout(async () => { real.value = (await api.getRealPortfolio()).data }, 6000)
  } finally { setTimeout(()=>{syncing.value=false;statusMsg.value=''},6000) }
}

const fmt    = v => v!=null ? `¥${(+v).toLocaleString('zh-CN',{minimumFractionDigits:2})}` : '-'
const fmtPnl = v => v!=null ? `${+v>=0?'+':''}¥${Math.abs(+v).toLocaleString('zh-CN',{minimumFractionDigits:2})}` : '-'
const fmtPct = v => v!=null ? `${(+v*100).toFixed(2)}%` : '-'
const pnlCls  = v => +v>0?'profit':+v<0?'loss':'neutral'
const posRatio= p => p.total_assets>0?((p.market_value/p.total_assets)*100).toFixed(1):'0.0'
</script>

<style scoped>
.status-bar { display:flex;align-items:center;gap:8px;padding:10px 16px;background:rgba(240,165,0,0.07);border:1px solid rgba(240,165,0,0.2);border-radius:6px;margin-bottom:16px;font-size:13px;font-family:var(--font-num);color:var(--amber); }
.status-dot { width:6px;height:6px;border-radius:50%;background:var(--amber);animation:blink 1s infinite;flex-shrink:0; }
</style>
