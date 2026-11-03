<template>
  <div>
    <div class="page-header">
      <div>
        <div class="page-title">总览<span class="page-kicker">DASHBOARD</span></div>
        <div class="page-subtitle">{{ today }}</div>
      </div>
      <div style="display:flex;gap:10px">
        <button v-if="!isSim" class="btn btn-ghost" @click="syncPrices" :disabled="syncing">
          {{ syncing ? '↻ 同步中...' : '↻ 同步现价' }}
        </button>
        <button class="btn btn-ghost" @click="doScreen" :disabled="screening || analyzing">
          {{ screening ? '◈ 选股中...' : '◈ 立即选股' }}
        </button>
        <button class="btn btn-ghost btn-fast" @click="doAnalyze(true)" :disabled="analyzing || screening"
          data-tip="跳过多智能体辩论，用技术面+新闻面快速判断有无异常，约10秒/只">
          {{ analyzing === 'fast' ? '⚡ 巡检中...' : '⚡ 快速巡检' }}
        </button>
        <button class="btn btn-primary" @click="doAnalyze(false)" :disabled="analyzing || screening"
          data-tip="完整多空辩论+风险讨论，约4~5分钟/只，加仓决策前用">
          {{ analyzing === 'deep' ? '◉ 深度分析中...' : '◉ 深度分析' }}
        </button>
      </div>
    </div>

    <!-- 有几处请求失败时页面会把空值渲染成「0 个接口熔断」「总资产 0」，看着像正常数据。
         这里把失败聚合出来，只在这些请求真挂了时占位。 -->
    <div v-if="loadIssues.length" class="load-issues" role="alert">
      <span>部分数据没加载出来：{{ loadIssues.join('、') }}</span>
      <span class="load-issues-msg" :title="loadIssueMsg">{{ loadIssueMsg }}</span>
      <button class="btn btn-ghost btn-sm" @click="reloadAll">重试</button>
    </div>

    <div v-if="statusMsg" class="status-bar"><span class="status-dot"></span>{{ statusMsg }}</div>

    <!-- 今日待办（AI 决策清单）-->
    <TodayActions />

    <!-- 大盘状态：防御档会拦掉所有新开仓，必须能在这里看见 -->
    <div v-if="regime" class="card regime-card" :style="{ borderLeftColor: regimeColor }">
      <span class="rc-label" :style="{ color: regimeColor }">
        大盘：{{ regime.regime }}
      </span>
      <span class="rc-reason">{{ regime.reason }}</span>
      <span v-if="regime.regime==='防御'" class="rc-note">
        {{ regime.allow_buy_broad ? '个股/行业 ETF 停新开仓，宽基/策略型 ETF 可半仓' : '所有新开仓都会被风控拦下' }}
      </span>
      <span v-else-if="regime.regime==='未知'" class="rc-note">
        未做大盘过滤
      </span>
    </div>

    <!-- 今天盘前没跑成：演练里出现过「自动化开、任务却 failed」，没有横幅时首页只能靠翻任务中心 -->
    <div v-if="dataStatus && dataStatus.failed" class="card fresh-card" style="border-left-color:var(--qt-danger)">
      <span class="fc-label" style="color:var(--qt-danger)">盘前分析失败</span>
      <span class="fc-text" style="color:var(--qt-danger)">{{ dataStatus.reason || '今天的盘前信号没产出来' }}</span>
      <router-link to="/scheduler" class="fc-link">去任务中心看原因 →</router-link>
      <span class="fc-time">{{ (dataStatus.checked_at || '').slice(5, 16).replace('T', ' ') }}</span>
    </div>

    <!-- 数据体检：分析用的数据齐不齐（取 08:20 预检的结论） -->
    <div v-else-if="freshness && freshness.available" class="card fresh-card"
         :style="{ borderLeftColor: freshness.ok && !freshness.stale ? 'var(--qt-ok)' : 'var(--qt-warn)' }">
      <span class="fc-label">数据体检</span>
      <span class="fc-text" :style="{ color: healthTone }">{{ healthText }}</span>
      <span v-if="freshness.warnings && freshness.warnings.length"
            class="fc-warn" :title="freshness.warnings.join('；')">{{ freshness.warnings[0] }}</span>
      <span v-if="freshness.stale" class="fc-time" :title="'最近一次预检：' + (freshness.checked_at || '—')">
        预检已 {{ Math.round(freshness.age_hours || 0) }} 小时未更新
      </span>
      <span v-else class="fc-time">
        {{ (freshness.checked_at || '').slice(5, 16).replace('T', ' ') }} 预检
      </span>
    </div>

    <!-- 统计卡：一条带分隔的指标带，而不是四张漂浮的卡 -->
    <div class="card stat-strip" :class="{ 'stat-strip--real': !isSim }">
      <template v-if="isSim && sim">
        <StatCard label="总资产"   :value="fmtMoney(sim.total_assets)"      tip="账户总资产 = 持仓市值 + 可用资金" />
        <StatCard label="可用资金" :value="fmtMoney(sim.cash)"               tip="可立即用于买入的现金余额"
          :sub="`仓位 ${posRatio(sim)}%`" />
        <StatCard label="今日盈亏" :value="fmtSignedMoney(sim.daily_profit)"    tip="今日盈亏 = 当前总资产 - 昨日收盘总资产"
          :valueClass="pnlCls(sim.daily_profit)" :sub="fmtPct(sim.daily_profit_pct)" :subClass="pnlCls(sim.daily_profit_pct)" />
        <StatCard label="累计收益率" :value="fmtPct(sim.total_profit_pct)" tip="累计总盈亏 / 初始资金"
          :valueClass="pnlCls(sim.total_profit_pct)" :sub="`净值 ${simNav}`" />
      </template>
      <template v-else-if="!isSim && real">
        <StatCard label="总资产"   :value="fmtMoney(real.total_assets)"  tip="手动维护的账户总资产"
          :sub="`持仓 + 可用`" />
        <StatCard label="今日盈亏" :value="fmtSignedMoney(real.day_pnl)"    tip="今日盈亏 = 持仓按最新价 vs 昨日收盘价的浮动（每 5 分钟随价格同步更新）"
          :valueClass="pnlCls(real.day_pnl)" :sub="fmtPct((real.day_pnl_pct||0)/100)" :subClass="pnlCls(real.day_pnl)" />
        <StatCard label="累计盈亏" :value="fmtSignedMoney(real.profit)"    tip="持仓市值 - 持仓成本"
          :valueClass="pnlCls(real.profit)" :sub="fmtPct(real.profit_pct)" :subClass="pnlCls(real.profit_pct)" />
        <StatCard label="当前市值" :value="fmtMoney(real.total_value)"   tip="按最新价计算的持仓总市值"
          :sub="`更新: ${real.updated_at?.slice(0,16)||'-'}`" />
        <StatCard label="可用资金" :value="fmtMoney(real.available_cash)" tip="未投入的可用现金余额"
          :sub="`仓位 ${realPosRatio}%`" clickable @click="showCashModal=true" />
      </template>
      <template v-else>
        <div v-for="i in 4" :key="i" class="stat-skel"></div>
      </template>
    </div>

    <!-- 图表 + 信号 -->
    <div class="grid-2" style="margin-bottom:16px">
      <div class="card">
        <div class="card-header">{{ isSim ? '净值曲线' : '资产曲线（每日市值 vs 成本）' }}</div>
        <div class="chart-box">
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
          <th data-tip="今日盈亏金额">今日盈亏</th><th data-tip="今日涨跌幅">今日%</th>
          <th data-tip="持仓盈亏百分比">持仓盈亏%</th>
        </tr></thead>
        <tbody>
          <tr v-for="h in real.holdings" :key="h.id">
            <td><span class="tag tag-hold" style="font-size:10px">{{ h.module }}</span></td>
            <td class="num amber">{{ h.stock_code }}</td>
            <td>{{ h.stock_name || '-' }}</td>
            <td class="num">{{ h.count ?? '-' }}</td>
            <td class="num">{{ h.avg_cost != null ? fmtPrice(h.avg_cost, digitsOf(h.stock_code)) : '-' }}</td>
            <td class="num">{{ h.current_price != null ? fmtPrice(h.current_price, digitsOf(h.stock_code)) : '-' }}</td>
            <td class="num">{{ h.current_amount != null ? fmtMoney(h.current_amount) : '-' }}</td>
            <td class="num" :class="pnlCls(h.day_pnl)">
              {{ h.day_pnl != null ? fmtSignedMoney(h.day_pnl) : '-' }}
            </td>
            <td class="num" :class="pnlCls(h.day_pnl_pct)">
              {{ h.day_pnl_pct != null ? fmtSignedPct(h.day_pnl_pct / 100) : '-' }}
            </td>
            <td class="num" :class="pnlCls(h.change_pct)">
              {{ h.change_pct != null ? fmtSignedPct(h.change_pct / 100) : '-' }}
            </td>
          </tr>
        </tbody>
      </table>
      <div v-else class="empty-state" style="padding:24px"><div class="empty-icon">▣</div>暂无实盘持仓</div>
    </div>

    <!-- 入金/出金弹窗 -->
    <div v-if="showCashModal" class="modal-overlay" @click.self="showCashModal=false">
      <div class="modal-box">
        <div class="modal-header">资金管理</div>
        <div class="modal-body">
          <div class="cash-tabs">
            <button :class="['cash-tab', cashAction==='deposit'&&'active']" @click="cashAction='deposit'">入金</button>
            <button :class="['cash-tab', cashAction==='withdraw'&&'active']" @click="cashAction='withdraw'">出金</button>
          </div>
          <div style="margin:16px 0">
            <label class="field-label">{{ cashAction === 'deposit' ? '入金金额' : '出金金额' }}</label>
            <input v-model.number="cashAmount" type="number" step="100" min="0" class="field-input"
              :placeholder="cashAction === 'deposit' ? '输入入金金额' : `最多 ${fmtMoney(real?.available_cash ?? 0)}`" />
          </div>
          <div v-if="cashMsg" class="cash-msg" :class="cashMsgOk?'ok':'err'">{{ cashMsg }}</div>
        </div>
        <div class="modal-footer">
          <button class="btn btn-ghost" @click="showCashModal=false">取消</button>
          <button class="btn btn-primary" @click="submitCash" :disabled="cashLoading || !cashAmount">
            {{ cashLoading ? '处理中...' : '确认' }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, watch, defineAsyncComponent, h } from 'vue'
import { usePortfolioStore } from '../stores/portfolio'
import { useModeStore } from '../stores/mode'
import { api } from '../api'
import StatCard      from '../components/StatCard.vue'
import SignalPanel   from '../components/SignalPanel.vue'
import HoldingsTable from '../components/HoldingsTable.vue'
import TodayActions  from '../components/TodayActions.vue'
import { useEscClose } from '../composables/useEscClose'
import { fmtMoney, fmtSignedMoney, fmtPct, fmtSignedPct, fmtNum, fmtPrice, digitsOf } from '../utils/format.js'
import { errBrief } from '../utils/errors.js'

// 图表组件内部都 import 了 echarts/core（~491KB）。改成异步后，首屏只加载入口 + 本页路由 chunk，
// echarts 等图表真正要挂载时再拉；NavChart / RealChart 各自一个 chunk，只拉当前分支那个。
const ChartLoading = { render: () => h('div', { class: 'chart-loading' }, '加载图表…') }
const NavChart  = defineAsyncComponent({ loader: () => import('../components/charts/NavChart.vue'),  loadingComponent: ChartLoading, delay: 150, timeout: 15000 })
const RealChart = defineAsyncComponent({ loader: () => import('../components/charts/RealChart.vue'), loadingComponent: ChartLoading, delay: 150, timeout: 15000 })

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
const regime    = ref(null)
const freshness = ref(null)
const dataStatus = ref(null)
const healthText = computed(() => {
  const f = freshness.value
  // 没有预检（或预检过期）时，别让首页只显示三个「?」——用盘前/选股的状态顶上。
  if (!f?.available) return f?.fallback_reason || f?.reason || '数据体检未知'
  if (f.stale && f.fallback_reason) return `预检已过期 · ${f.fallback_reason}`
  const stages = f.stages || {}
  return [['bars', '日线'], ['metrics', '指标'], ['suspend', '停牌']].map(([key, label]) => {
    const s = stages[key] || {}
    const mark = s.status === 'ok' ? '✓' : s.status === 'skipped' ? '·' : s.status === 'failed' ? '✗' : '?'
    return `${label} ${mark}${s.note ? ' ' + s.note : ''}`
  }).join('　')
})
const healthTone = computed(() => {
  if (!freshness.value?.available) return 'var(--qt-text-3)'
  if (freshness.value.stale) return 'var(--qt-warn)'
  return freshness.value.ok ? 'var(--qt-text-2)' : 'var(--qt-warn)'
})
const regimeColor = computed(() => ({
  进攻:'var(--qt-ok)', 中性:'var(--qt-warn)', 防御:'var(--qt-danger)',
})[regime.value?.regime] || 'var(--qt-text-3)')
// 资金管理
const showCashModal = ref(false)
useEscClose(showCashModal, () => { showCashModal.value = false })
const cashAction    = ref('deposit')
const cashAmount    = ref(null)
const cashLoading   = ref(false)
const cashMsg       = ref('')
const cashMsgOk     = ref(true)
const today = new Date().toLocaleDateString('zh-CN', {year:'numeric',month:'long',day:'numeric',weekday:'long'})
const simNav = computed(() => store.nav.length ? fmtNum(store.nav[store.nav.length-1].nav, 4) : '1.0000')

// 首页有几处请求各自独立失败：失败后对应区块会停在「0 个接口熔断」「总资产 0」这类空值上，
// 看起来和真实数据没区别。这里按区块名聚合失败，交给页头的告警条；成功就把该区块摘掉。
const loadIssues = ref([])    // 例如 ['大盘档位', '数据体检', '盘前状态', '实盘账户']
const loadIssueMsg = ref('')  // 最近一条失败原因（errBrief 压成一句）
function markIssue(name, on) {
  const has = loadIssues.value.includes(name)
  if (on) {
    if (!has) loadIssues.value = [...loadIssues.value, name]
    return
  }
  if (has) loadIssues.value = loadIssues.value.filter(n => n !== name)
  // 全好了就连原因一起清掉，免得下次别的区块失败时 title 里还挂着上一条
  if (!loadIssues.value.length) loadIssueMsg.value = ''
}
function failIssue(name, e) {
  markIssue(name, true)
  loadIssueMsg.value = errBrief(e)
}

// 四块数据各自兜错：一处挂了不能牵连其它块；首次加载和「重试」都复用这几个函数。
async function loadRegime() {
  try { regime.value = (await api.getMarketRegime()).data; markIssue('大盘档位', false) }
  catch (e) { failIssue('大盘档位', e) }
}
async function loadFreshness() {
  try { freshness.value = (await api.getFreshness()).data; markIssue('数据体检', false) }
  catch (e) { failIssue('数据体检', e) }
}
async function loadDataStatus() {
  try { dataStatus.value = (await api.getDataStatus()).data; markIssue('盘前状态', false) }
  catch (e) { failIssue('盘前状态', e) }
}
async function loadRealPortfolio() {
  // 模拟模式下首页不显示实盘账户，真实账户接口挂了也不该给模拟用户报「实盘账户加载失败」
  if (isSim.value) { markIssue('实盘账户', false); return }
  try { real.value = (await api.getRealPortfolio()).data; markIssue('实盘账户', false) }
  catch (e) { failIssue('实盘账户', e) }
}
// 告警条上的「重试」：只重拉这几块，不整页刷新
async function reloadAll() {
  await Promise.all([loadRegime(), loadFreshness(), loadDataStatus(), loadRealPortfolio()])
}

async function loadSignals() {
  const res = await api.getSignals(8, undefined, modeStore.mode)
  recentSignals.value = res.data
}

onMounted(async () => {
  const [sigs, dpnl] = await Promise.allSettled([
    api.getSignals(8, undefined, modeStore.mode), api.getRealDailyPnl(90)
  ])
  if (sigs.status === 'fulfilled') recentSignals.value = sigs.value.data
  if (dpnl.status === 'fulfilled') realDailyPnl.value = dpnl.value.data
  await Promise.all([loadRealPortfolio(), loadRegime(), loadFreshness(), loadDataStatus()])
})

watch(() => modeStore.mode, m => {
  loadSignals()
  // 切到实盘时才拉实盘账户；切回模拟把这个区块的失败标记摘掉
  if (m === 'real') loadRealPortfolio(); else markIssue('实盘账户', false)
})

// 每次后端价格同步，刷新实盘持仓数据（只在实盘模式）
watch(() => store.priceUpdateTs, () => { if (!isSim.value) loadRealPortfolio() })

async function doAnalyze(fast = false) {
  analyzing.value = fast ? 'fast' : 'deep'
  statusMsg.value = fast
    ? `[${modeStore.mode}] 快速巡检已启动（约10秒/只）...`
    : `[${modeStore.mode}] 深度分析已启动（约4~5分钟/只，可在日志页跟踪）...`
  try { await api.analyzeNow(modeStore.mode, fast) }
  finally { setTimeout(()=>{analyzing.value=false;statusMsg.value=''}, 4000) }
}
async function doScreen() {
  screening.value = true; statusMsg.value = '正在扫描全市场...'
  try { await api.screenNow(modeStore.mode) } finally { setTimeout(()=>{screening.value=false;statusMsg.value=''},3000) }
}
async function syncPrices() {
  syncing.value = true; statusMsg.value = '正在同步实时价格...'
  try {
    await api.syncPrices()
    setTimeout(loadRealPortfolio, 6000)
  } finally { setTimeout(()=>{syncing.value=false;statusMsg.value=''},6000) }
}

const realPosRatio = computed(() => {
  if (!real.value) return '0.0'
  const assets = real.value.total_assets || 0
  const market = real.value.total_value || 0
  return assets > 0 ? fmtNum((market / assets) * 100, 1) : '0.0'
})

async function submitCash() {
  if (!cashAmount.value || cashAmount.value <= 0) return
  cashLoading.value = true; cashMsg.value = ''
  try {
    const fn = cashAction.value === 'deposit' ? api.depositCash : api.withdrawCash
    await fn(cashAmount.value)
    cashMsgOk.value = true
    cashMsg.value = `${cashAction.value === 'deposit' ? '入金' : '出金'} ${fmtMoney(cashAmount.value)} 成功`
    cashAmount.value = null
    // 刷新数据（取不到时 markIssue 会挂告警条，不再把失败混进「操作失败」）
    await loadRealPortfolio()
  } catch (e) {
    cashMsgOk.value = false
    cashMsg.value = e.response?.data?.detail || '操作失败'
  } finally { cashLoading.value = false }
}

const pnlCls  = v => +v>0?'profit':+v<0?'loss':'neutral'
const posRatio= p => p.total_assets>0?fmtNum((p.market_value/p.total_assets)*100,1):'0.0'
</script>

<style scoped>
/* 指标带：一张卡里用分隔线切开，比四张浮卡更像"一组数" */
.stat-strip {
  display:grid; gap:0; padding:0; margin-bottom:16px; overflow:hidden;
  /* 列数按模式写在 CSS 里（原来挂在模板内联 style 上，CSS 无法按模式区分，只能靠 !important 强压）。
     用 minmax(0,1fr) 而不是 1fr：1fr 的下界是 min-content，.stat-value 里「¥1,234,567.89」
     不可断行，会先把列顶住、再把卡片挤出视口。 */
  grid-template-columns: repeat(4, minmax(0,1fr));
}
/* 实盘多一张卡（总资产/今日盈亏/累计盈亏/当前市值/可用资金）。与基础规则同特异性，
   靠书写顺序生效；窄屏由下面 max-width:1024 的 !important 无条件压回两列。 */
.stat-strip--real { grid-template-columns: repeat(5, minmax(0,1fr)); }
.stat-strip > * + * { border-left:1px solid var(--qt-line); }
.stat-strip :deep(.stat-card) {
  border:0; border-radius:0; background:transparent; box-shadow:none;
  padding:14px 18px;
}
.stat-strip :deep(.stat-label) { margin-bottom:8px; font-size:10px; letter-spacing:1.6px; }
.stat-strip :deep(.stat-value) { font-size:23px; }
.stat-strip :deep(.stat-card:hover) { background:var(--qt-hover); }
.stat-strip :deep(.stat-card.clickable:hover) { border-color:transparent; }
.stat-skel { height:74px; }

/* 1025–1280：实盘 5 列时每列只有 ~154–193px，23px 的数值放不下「¥12,345,678.90」，
   会走省略号。这里只降字号、不动列数（列数仍由 .stat-strip--real 决定）：
   ¥12,345,678.90 共 14 字符，19px tabular-nums 下文本宽约 141px，卡片左右 18px padding
   后需要 ~177px 的列；1100 时内容区约 960px、单列约 192px，够用（1025 那头仍贴着边界）。
   区间与下面 max-width:1024 不相交，两种模式的列数规则不会互相打。 */
@media (min-width:1025px) and (max-width:1280px) {
  .stat-strip :deep(.stat-value) { font-size:19px; }
}

/* 大盘/数据体检两条状态卡：宽屏一行，窄屏纵向堆叠（以前是内联 flex，手机上会被压成一列字） */
.regime-card { display:flex;align-items:center;gap:12px;padding:12px 16px;margin-bottom:16px;border-left:4px solid transparent; }
.rc-label  { font-weight:700;white-space:nowrap;flex-shrink:0; }
.rc-reason { color:var(--qt-text-2);font-size:13px;flex:1;min-width:0; }
.rc-note   { color:var(--qt-danger);font-size:12px;white-space:nowrap;flex-shrink:0; }
.fresh-card { display:flex;align-items:center;gap:12px;padding:10px 16px;margin-bottom:16px;font-size:13px;border-left:4px solid transparent; }
.fc-label { font-weight:700;white-space:nowrap;flex-shrink:0; }
.fc-text  { flex:1;min-width:0; }
.fc-warn  { color:var(--qt-warn);font-size:12px;max-width:40%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap; }
.fc-time  { color:var(--qt-text-3);font-size:12px;white-space:nowrap;flex-shrink:0; }
.fc-link  { color:var(--qt-accent);font-size:12px;text-decoration:none;white-space:nowrap;flex-shrink:0; }
.fc-link:hover { text-decoration:underline; }

/* 加载失败告警条：只在这几块真挂了时出现（v-if），不占位；平时页面高度不变 */
.load-issues { display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:14px;padding:10px 14px;border:1px solid var(--qt-warn);border-radius:var(--qt-radius-sm);background:color-mix(in srgb, var(--qt-warn) 8%, transparent);font-size:12px;color:var(--qt-text-2); }
.load-issues-msg { flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--qt-text-3); }

/* 平板 641–1024：统计带收成两列，模拟 4 张、实盘 5 张一样两列。
   列数已从模板内联 style 挪到上面的 .stat-strip / .stat-strip--real，这一层仍保留
   !important：它是「窄屏一律两列」的硬闸，!important 天然压过 .stat-strip--real 的 5 列，
   不需要再叠一层选择器，也不怕以后有人把列数写回内联样式。
   其余几行是配套：①minmax(0,1fr) 把列下界归零（1fr 的 auto 下界会被 .stat-value 的
   不可断行金额顶到 140~150px，768 下内容区只剩 ~440px，第 4/5 张卡就冲出视口）；
   ②卡片 min-width:0 允许收缩；③数值降一档 + nowrap/ellipsis，
   保证 4 位数（¥12,345.67）在 220px 列里不换行。 */
@media (max-width:1024px) {
  .stat-strip { grid-template-columns:repeat(2, minmax(0,1fr)) !important; }
  .stat-strip > * + * { border-left:0; }
  .stat-strip > * { border-top:1px solid var(--qt-line); }
  .stat-strip > *:nth-child(-n+2) { border-top:0; }
  .stat-strip > *:nth-child(even) { border-left:1px solid var(--qt-line); }
  .stat-strip :deep(.stat-card) { min-width:0; padding:12px 16px; overflow:hidden; }
  /* nowrap + ellipsis：数字本来就没有断行点，宁可裁一下也不让它跨到邻列分隔线上 */
  .stat-strip :deep(.stat-value) { font-size:20px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }

  /* 图表 + 信号：768 下两列各 ~211px，而信号行固定列 44+104+34 加间距/内边距
     最小就要 252px，会顶出卡片并撑出横向滚动条。平板上先纵排，不做别的重排。 */
  .grid-2 { grid-template-columns:minmax(0,1fr) minmax(0,1fr); }
  .grid-2 > * { min-width:0; }

  /* 大盘/数据体检条：说明文字是 nowrap，768 下一行放不下会把整页顶宽 */
  .regime-card, .fresh-card { flex-wrap:wrap; row-gap:var(--qt-space-1); }
  .rc-note { flex-shrink:1; min-width:0; white-space:normal; }
  .fc-warn { flex-shrink:1; }

  /* 实盘持仓 10 列，≤1000 时全局给 .data-table 上了 nowrap，比卡片宽一倍；
     卡片自己横向滚，别把页面顶宽（等价于其它页的 .table-wrap） */
  .card:has(> .data-table) { overflow-x:auto; }
}

/* 768 一带（内容区 440px）：图表和信号各占满一行 */
@media (max-width:900px) {
  .grid-2 { grid-template-columns:minmax(0,1fr); }
}

@media (max-width:640px) {
  .stat-strip { grid-template-columns:repeat(2, minmax(0,1fr)) !important; }
  .stat-strip > * + * { border-left:0; }
  .stat-strip > * { border-top:1px solid var(--qt-line); }
  .stat-strip > *:nth-child(-n+2) { border-top:0; }
  .stat-strip > *:nth-child(even) { border-left:1px solid var(--qt-line); }
  .stat-strip :deep(.stat-card) { padding:12px 14px; }
  .stat-strip :deep(.stat-value) { font-size:19px; }
  .regime-card, .fresh-card { flex-direction:column;align-items:flex-start;gap:6px; }
  .rc-note { white-space:normal; }
  .fc-warn { max-width:100%;white-space:normal; }
  /* 告警条：390 下「文案 + 原因 + 重试」一行放不下，靠 flex-wrap 折行；原因独占一行再省略 */
  .load-issues { align-items:flex-start;row-gap:6px; }
  .load-issues-msg { flex:1 1 100%; }
}

.status-bar { display:flex;align-items:center;gap:8px;padding:10px 16px;background:var(--qt-accent-bg);border:1px solid var(--qt-accent-border-soft);border-radius:12px;margin-bottom:16px;font-size:12.5px;font-family:var(--qt-font-ui);color:var(--qt-accent); }
/* 快速巡检按钮：与深度分析区分（青=快，靛紫=深）*/
.btn-fast { color:var(--qt-accent-2);border-color:color-mix(in srgb, var(--qt-accent-2) 45%, transparent); }
.btn-fast:not(:disabled):hover { border-color:var(--qt-accent-2);color:var(--qt-accent-2);background:color-mix(in srgb, var(--qt-accent-2) 10%, transparent); }
.status-dot { width:6px;height:6px;border-radius:50%;background:var(--qt-accent);animation:blink 1s infinite;flex-shrink:0; }

/* 弹窗 */
.modal-overlay { position:fixed;inset:0;background:rgba(0,0,0,0.6);display:flex;align-items:center;justify-content:center;z-index:9999; }
.modal-box { background:var(--qt-bg-elev);border:1px solid var(--qt-line);border-radius:10px;width:380px;box-shadow:0 8px 40px rgba(0,0,0,0.5); }
.modal-header { padding:16px 20px;border-bottom:1px solid var(--qt-line);font-family:var(--font-num);font-size:12px;letter-spacing:2px;color:var(--qt-text-2);text-transform:uppercase; }
.modal-body { padding:16px 20px; }
.modal-footer { padding:12px 20px;border-top:1px solid var(--qt-line);display:flex;justify-content:flex-end;gap:8px; }

.cash-tabs { display:flex;gap:4px; }
.cash-tab { flex:1;padding:8px;border:1px solid var(--qt-line);border-radius:6px;background:transparent;color:var(--qt-text-2);font-size:13px;cursor:pointer;font-family:var(--font-ui);transition:all .2s; }
.cash-tab:hover { border-color:var(--qt-accent);color:var(--qt-text-1); }
.cash-tab.active { background:color-mix(in srgb, var(--qt-accent) 10%, transparent);border-color:var(--qt-accent);color:var(--qt-accent);font-weight:600; }

.field-label { display:block;font-size:11px;color:var(--qt-text-2);font-family:var(--font-num);letter-spacing:1px;margin-bottom:6px; }
.field-input { width:100%;padding:10px 12px;border:1px solid var(--qt-line);border-radius:6px;background:var(--qt-bg-page);color:var(--qt-text-1);font-size:16px;font-family:var(--font-num);outline:none;transition:border-color .2s; }
.field-input:focus { border-color:var(--qt-accent); }
.field-input::placeholder { color:var(--qt-text-2);font-size:13px; }

.cash-msg { padding:8px 12px;border-radius:6px;font-size:12px;font-family:var(--font-num); }
.cash-msg.ok  { background:color-mix(in srgb, var(--qt-down) 10%, transparent);color:var(--qt-down); }
.cash-msg.err { background:color-mix(in srgb, var(--qt-up) 10%, transparent);color:var(--qt-up); }

/* 图表区高度固定：内容高 200px + 上下 padding 16px（全局 * { box-sizing:border-box }）。
   异步 chunk 还没到时，Vue 前 150ms 只渲染一个注释节点，若容器不定高这张卡会先塌下去再弹回。 */
.chart-box { padding:16px; height:232px; }
.chart-loading { height:100%;display:flex;align-items:center;justify-content:center;color:var(--qt-text-3);font-size:12px; }
</style>
