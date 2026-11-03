<template>
  <div>
    <div class="page-header">
      <div>
        <div class="page-title">持仓<span class="page-kicker">POSITIONS</span></div>
        <div class="page-subtitle">{{ isSim ? '模拟持仓管理' : '实盘持仓管理 · MySQL' }}</div>
      </div>
      <div style="display:flex;gap:8px">
        <template v-if="!isSim">
          <select class="mini-select" v-model="realModule" @change="loadReal">
            <option value="">全部</option>
            <option v-for="m in realModules" :key="m" :value="m">{{ m }}</option>
          </select>
          <button class="btn btn-ghost" @click="syncAndReload" :disabled="syncing">
            {{ syncing ? '↻ 同步中...' : '↻ 同步现价' }}
          </button>
        </template>
        <button class="btn btn-ghost" @click="refresh">↻ 刷新</button>
      </div>
    </div>

    <div class="grid-2">
      <!-- 持仓明细 -->
      <div class="card" style="grid-column:1/2">
        <div class="card-header">{{ isSim ? '模拟持仓明细' : '实盘持仓明细' }}</div>

        <!-- 模拟：接口失败要说清原因并给重试；与「暂无持仓」分开，不然读者会当成真的空仓 -->
        <div v-if="isSim && loadErr.sim" class="empty-state state-error" role="alert">
          <p class="empty-title">持仓加载失败</p>
          <p class="empty-hint state-error-msg" :title="loadErr.sim">{{ loadErr.sim }}</p>
          <button class="btn btn-ghost btn-sm" @click="reloadSim">重试</button>
        </div>

        <!-- 模拟 -->
        <div class="table-wrap" v-if="isSim && positions.length">
        <table class="data-table">
          <thead><tr>
            <th data-tip="股票代码">代码</th><th class="c-opt" data-tip="股票/基金名称">名称</th><th data-tip="持有股数">持仓量</th>
            <th data-tip="T+1规则下可卖出股数">可卖量</th><th class="c-opt" data-tip="平均成本价">成本价</th>
            <th class="c-opt" data-tip="当前市场价格">现价</th><th class="c-opt" data-tip="当前持仓总市值">市值</th>
            <th data-tip="浮动盈亏">盈亏</th>
          </tr></thead>
          <tbody>
            <template v-for="pos in positions" :key="pos.stock_code">
              <tr class="row-click" :class="{ open: expanded === pos.stock_code }"
                @click="toggle(pos.stock_code)">
                <td class="num amber">
                  <span class="row-caret">{{ expanded === pos.stock_code ? '▾' : '▸' }}</span>
                  {{ pos.stock_code }}
                </td>
                <td class="c-opt">{{ pos.stock_name || '-' }}</td>
                <td class="num">{{ pos.quantity }}</td>
                <td class="num" :data-tip="t1Tip(pos)">
                  {{ pos.available }}
                  <span v-if="t1Locked(pos)" class="t1-note"
                    :class="{ 't1-frozen': !t1IsToday(pos) }">{{ t1Note(pos) }}</span>
                </td>
                <td class="num c-opt">{{ fmtPrice(pos.cost_price, digitsOf(pos.stock_code)) }}</td>
                <td class="num c-opt">{{ fmtPrice(pos.current_price, digitsOf(pos.stock_code)) }}</td>
                <td class="num c-opt">{{ fmt(pos.market_value) }}</td>
                <td>
                  <div class="num" :class="pnlCls(pos.profit)">{{ fmtPnl(pos.profit) }}</div>
                  <div class="num" :class="pnlCls(pos.profit_pct)" style="font-size:11px">{{ fmtPct(pos.profit_pct) }}</div>
                </td>
              </tr>
              <tr v-if="expanded === pos.stock_code" class="row-chart">
                <td colspan="8">
                  <KlineChart :code="pos.stock_code" :height="300" show-trades
                    :marks="[{ label:'成本', value: pos.cost_price, color:'amber' }]" />
                </td>
              </tr>
            </template>
          </tbody>
        </table>
        </div>

        <!-- 实盘：只报实盘自己的错，模拟成功也不该把这里刷成空 -->
        <div v-if="!isSim && loadErr.real" class="empty-state state-error" role="alert">
          <p class="empty-title">持仓加载失败</p>
          <p class="empty-hint state-error-msg" :title="loadErr.real">{{ loadErr.real }}</p>
          <button class="btn btn-ghost btn-sm" @click="loadReal">重试</button>
        </div>

        <!-- 实盘 -->
        <div class="table-wrap" v-if="!isSim && realHoldings.length">
        <table class="data-table">
          <thead><tr>
            <th>分类</th><th data-tip="代码">代码</th><th>名称</th>
            <th data-tip="持有数量">数量</th><th data-tip="平均成本价（元）">成本价</th>
            <th data-tip="最新同步价格">现价</th><th data-tip="当前市值">市值</th>
            <th data-tip="成本金额（买入总花费）">成本额</th>
            <th data-tip="持仓盈亏%">盈亏%</th><th>更新时间</th>
          </tr></thead>
          <tbody>
            <template v-for="h in realHoldings" :key="h.id">
              <tr class="row-click" :class="{ open: expanded === h.stock_code }"
                @click="toggle(h.stock_code)">
                <td><span class="tag tag-hold" style="font-size:10px">{{ h.module }}</span></td>
                <td class="num amber">
                  <span class="row-caret">{{ expanded === h.stock_code ? '▾' : '▸' }}</span>
                  {{ h.stock_code }}
                </td>
                <td>{{ h.stock_name || '-' }}</td>
                <td class="num">{{ h.count ?? '-' }}</td>
                <td class="num">{{ fmtPrice(h.avg_cost, digitsOf(h.stock_code)) }}</td>
                <td class="num">{{ fmtPrice(h.current_price, digitsOf(h.stock_code)) }}</td>
                <td class="num">{{ h.current_amount != null ? fmt(h.current_amount) : '-' }}</td>
                <td class="num" style="color:var(--qt-text-2)">{{ h.cost_amount != null ? fmt(h.cost_amount) : '-' }}</td>
                <td class="num" :class="pnlCls(h.change_pct)"
                  :data-tip="`成本价 ${fmtPrice(h.avg_cost, digitsOf(h.stock_code))}，当前盈亏 ${h.change_pct != null ? fmtSignedPct(h.change_pct / 100) : '-'}`">
                  {{ h.change_pct != null ? fmtSignedPct(h.change_pct / 100) : '-' }}
                </td>
                <td style="font-size:11px;color:var(--qt-text-2)">{{ h.last_update?.slice(0,16)||'-' }}</td>
              </tr>
              <tr v-if="expanded === h.stock_code" class="row-chart">
                <td colspan="10">
                  <KlineChart :code="String(h.stock_code)" :height="300" show-trades
                    :marks="[{ label:'成本', value: h.avg_cost, color:'amber' }]" />
                </td>
              </tr>
            </template>
          </tbody>
        </table>
        </div>

        <!-- 空态按模式分岔：实盘数据来自 MySQL 账户，成交要 T+1 才会进持仓，
             不写清来源与延迟，用户会当成「同步坏了 / 页面没数据」。
             只在当前 tab 没有加载错误时出现（有错时上方错误块已经说明了原因）。 -->
        <div v-if="showEmpty" class="empty-state">
          <div class="empty-icon">▣</div>
          <p class="empty-title">{{ isSim ? '暂无持仓' : '实盘账户暂无持仓' }}</p>
          <p class="empty-hint" v-if="isSim">下单成交后，这里会显示成本、浮动盈亏与仓位占比</p>
          <p class="empty-hint" v-else>数据来自 MySQL 实盘账户；成交后 <strong class="empty-em">T+1</strong> 才会进入持仓列表，且仅在真实下单后同步</p>
          <button v-if="isSim" class="btn btn-ghost" @click="$router.push('/screening')">去看选股结果</button>
          <router-link v-else class="btn btn-ghost" to="/trade">去交易页</router-link>
        </div>
      </div>

      <!-- 右侧 -->
      <div style="display:flex;flex-direction:column;gap:16px">
        <div class="card">
          <div class="card-header">仓位分布</div>
          <div class="card-body" style="padding:12px">
            <PieChart :data="pieData" style="height:200px" />
          </div>
        </div>
        <div class="card" v-if="summary">
          <div class="card-header">{{ isSim ? '资金概览' : '账户概览' }}</div>
          <div style="padding:0">
            <div class="fund-row" v-for="row in summaryRows" :key="row.label"
              :data-tip="row.tip">
              <span>{{ row.label }}</span>
              <strong class="num" :class="row.cls">{{ row.value }}</strong>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 对账：实盘数据是手工录入的，需要校验 -->
    <div v-if="!isSim" style="margin-top:16px">
      <Reconcile />
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, watch } from 'vue'
import { usePortfolioStore } from '../stores/portfolio'
import { useModeStore } from '../stores/mode'
import { api } from '../api'
import PieChart from '../components/charts/PieChart.vue'
import KlineChart from '../components/charts/KlineChart.vue'
import Reconcile from '../components/Reconcile.vue'
import { t1Locked, t1IsToday, t1Note } from '../utils/position.js'
// 价格/百分比统一口径：ETF 3 位、个股 2 位；change_pct 是百分数数值，传比例给 fmtSignedPct
import { fmtMoney, fmtNum, fmtPct, fmtPrice, fmtSignedMoney, fmtSignedPct, digitsOf } from '../utils/format.js'

const store     = usePortfolioStore()
const modeStore = useModeStore()
const isSim     = computed(() => modeStore.mode === 'sim')
const p         = computed(() => store.portfolio)
const positions = computed(() => p.value?.positions || [])

const realHoldings = ref([])
const realModules  = ref([])
const realModule   = ref('')
const syncing      = ref(false)
const expanded     = ref(null)          // 展开K线的持仓代码
/* 加载失败 ≠ 真的空仓：模拟/实盘各记一条，谁失败谁报错，不互相覆盖。
   （以前 Promise.all 失败被 catch 吞掉，页面只剩「暂无持仓」，读者分不清接口挂了还是没仓位） */
const loadErr = ref({ sim: '', real: '' })
const setLoadErr = (k, v) => { loadErr.value = { ...loadErr.value, [k]: v } }
// 错误摘要：优先后端 detail（可能是对象），否则 e.message；压成一行并截断，错误块只放「为什么失败」
const errBrief = e => {
  const d = e && e.response && e.response.data && e.response.data.detail
  const raw = typeof d === 'string' && d.trim() ? d : ((e && e.message) || '')
  const line = String(raw).replace(/\s+/g, ' ').trim()
  if (!line) return '请求失败（未返回错误信息）'
  return line.length > 120 ? `${line.slice(0, 120)}…` : line
}

function toggle(code) {
  const c = String(code)
  expanded.value = expanded.value === c ? null : c
}

/* ── T+1 可卖说明 ─────────────────────────────────────────────
   available < quantity 不是「冻结故障」，而是 T+1：今天买入的那部分要等到
   下一个交易日才能卖，差额 quantity - available 就是还没解锁的股数。
   buy_date 后端记的是「最新一笔买入日」（加仓时会更新），所以只有它等于今天
   才能说「今日买入」；更早或没有记录时只写「T+1 冻结中」，不能谎称今天买的。
   判定与行内说明（t1Locked / t1IsToday / t1Note）已抽到 utils/position.js，
   下面只保留悬浮提示的整句。 */
const t1Tip     = pos => {
  const locked = t1Locked(pos)
  if (!locked) return '全部可卖'
  return t1IsToday(pos)
    ? `买入日 ${String(pos.buy_date).slice(0, 10)}，这 ${locked} 股按 T+1 明日才可卖`
    : `买入日 ${pos.buy_date || '未知'}，可卖 ${pos.available}/${pos.quantity} 股，T+1 解锁尚未生效`
}

onMounted(() => { reloadSim(); loadReal() })

// 模拟持仓：失败写 loadErr.sim，成功清空 —— 只有「无错误且无持仓」才是空态
async function reloadSim() {
  try {
    await store.fetch()
    setLoadErr('sim', '')
  } catch (e) {
    setLoadErr('sim', errBrief(e))
  }
}

// 后端每次价格同步时自动刷新实盘持仓（保留当前模块过滤）
watch(() => store.priceUpdateTs, () => { if (!isSim.value) loadReal() })

async function loadReal() {
  try {
    const [h, m] = await Promise.all([
      api.getMysqlHoldings(realModule.value || undefined),
      api.getMysqlModules(),
    ])
    realHoldings.value = h.data
    realModules.value  = m.data
    setLoadErr('real', '')
  } catch (e) {
    // 失败不清空已有数据：错误条与上一次的表格并存，比直接清成「暂无持仓」诚实
    setLoadErr('real', errBrief(e))
  }
}
async function refresh() { await Promise.all([reloadSim(), loadReal()]) }
async function syncAndReload() {
  syncing.value = true
  try { await api.syncPrices(); setTimeout(loadReal, 5000) }
  finally { setTimeout(() => { syncing.value = false }, 5000) }
}

// 空态判定：当前 tab 有错误时不显示「暂无持仓」，让错误块自己说原因并给重试
const showEmpty = computed(() => isSim.value
  ? !positions.value.length && !loadErr.value.sim
  : !realHoldings.value.length && !loadErr.value.real)

const pieData = computed(() => {
  if (isSim.value) {
    return [
      ...positions.value.map(pos => ({ name: pos.stock_name || pos.stock_code, value: pos.market_value })),
      ...(p.value ? [{ name: '现金', value: p.value.cash }] : [])
    ]
  }
  return realHoldings.value
    .filter(h => h.current_amount > 0)
    .map(h => ({ name: h.stock_name || h.stock_code, value: h.current_amount }))
})

const summary = computed(() => isSim.value ? p.value : true)
const summaryRows = computed(() => {
  if (isSim.value && p.value) {
    return [
      { label:'总资产', value:fmt(p.value.total_assets), tip:'账户总资产 = 持仓市值 + 可用资金' },
      { label:'持仓市值', value:fmt(p.value.market_value), tip:'所有持仓股票的当前总市值' },
      { label:'可用资金', value:fmt(p.value.cash), tip:'可立即用于买入的现金' },
      { label:'仓位比', value:`${p.value.total_assets>0 ? fmtNum((p.value.market_value/p.value.total_assets)*100, 1) : '0.0'}%`, tip:'持仓市值 / 总资产' },
      { label:'累计盈亏', value:fmtPnl(p.value.total_profit), cls:pnlCls(p.value.total_profit), tip:'累计总盈亏（含浮动）' },
    ]
  }
  const total = realHoldings.value.reduce((s,h) => s + (h.current_amount||0), 0)
  const cost  = realHoldings.value.reduce((s,h) => s + (h.cost_amount||0), 0)
  const pnl   = total - cost
  return [
    { label:'总市值', value:fmt(total), tip:'所有实盘持仓按现价的总市值' },
    { label:'总成本', value:fmt(cost),  tip:'所有实盘持仓的买入成本之和' },
    { label:'浮动盈亏', value:fmtPnl(pnl), cls:pnlCls(pnl), tip:'总市值 - 总成本' },
    { label:'盈亏率', value:fmtPct(cost>0?pnl/cost:0), cls:pnlCls(pnl), tip:'浮动盈亏 / 总成本' },
  ]
})

// 金额统一走 format.js：浮动盈亏负值不再丢符号、超 2 位小数不再露尾巴
const fmt    = v => v != null ? fmtMoney(v) : '-'
const fmtPnl = v => v != null ? fmtSignedMoney(v) : '-'
const pnlCls = v => +v>0?'profit':+v<0?'loss':'neutral'
</script>

<style scoped>
.fund-row { display:flex;justify-content:space-between;align-items:center;padding:12px 20px;border-bottom:1px solid color-mix(in srgb, var(--qt-accent) 5%, transparent);font-size:13px;color:var(--qt-text-2);cursor:default; }
.fund-row:last-child { border-bottom:none; }
.fund-row strong { color:var(--qt-text-1);font-weight:500; }
.mini-select { background:var(--qt-bg-page);border:1px solid var(--qt-line);border-radius:5px;padding:6px 10px;color:var(--qt-text-2);font-size:12px;font-family:var(--font-num);outline:none;cursor:pointer; }
.row-click { cursor:pointer;transition:background .15s; }
.row-click:hover { background:color-mix(in srgb, var(--qt-accent) 4%, transparent); }
.row-click.open { background:color-mix(in srgb, var(--qt-accent) 7%, transparent); }
.row-caret { display:inline-block;width:12px;color:var(--qt-text-2);font-size:10px; }
/* 实盘空态唯一的重点词是「T+1」这段延迟：只借二级文字色加重，不新增色值 */
.empty-em { color:var(--qt-text-2);font-weight:600; }
/* 错误态：结构复用全局 .empty-state，只把标题换成告警色；
   错误串可能是整段响应体，压宽并允许断词，别把卡片撑破 */
.state-error .empty-title { color:var(--qt-up); }
.state-error-msg { max-width:52ch;word-break:break-all; }
/* 「可卖」下面的 T+1 说明：今日买入按规则明日才可卖，是正常规则不是异常，
   所以走三级文字色、不上红；只有买日更早却还没解锁（调度/数据异常）才用 warn。 */
.t1-note {
  display:block;margin-top:2px;
  white-space:normal;              /* 盖掉窄屏 .data-table 的 nowrap，别把「可卖」列撑宽 */
  word-break:keep-all;             /* 中文按词断行，别出现「今日买 / 入」这种断字 */
  font-family:var(--qt-font-ui);font-size:var(--qt-fs-2xs);font-weight:400;
  line-height:1.35;letter-spacing:0;color:var(--qt-text-3);font-variant-numeric:tabular-nums;
}
.t1-note.t1-frozen { color:var(--qt-warn); }
.row-chart > td { padding:10px 16px 14px !important;background:var(--qt-bg-page); }
/* 窄屏下表格自身要横滚，图会跟着被拉到表格那么宽（900px+），得侧滑才看得见。
   用 sticky 把图钉在视口内，随表格横滚保持可见。 */
@media (max-width:1000px) {
  .row-chart > td > * { position:sticky;left:0;width:calc(100vw - 56px - 56px);max-width:100%; }
}
@media (max-width:640px) {
  .row-chart > td { padding:8px !important; }
  .row-chart > td > * { width:calc(100vw - 40px); }
  /* 手机上收起成本/现价/市值三列（列还在，只是不渲染）：给「可卖」里的 T+1
     说明腾宽度，也让盈亏列留在 390px 视口内。与其它页的 .c-opt 做法一致。 */
  .c-opt { display:none; }
}
</style>
