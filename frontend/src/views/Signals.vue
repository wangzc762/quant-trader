<template>
  <div ref="rootEl">
    <div class="page-header">
      <div>
        <div class="page-title">信号<span class="page-kicker">SIGNALS</span></div>
        <div class="page-subtitle">AI 分析信号 · {{ modeStore.mode === 'real' ? '实盘持仓分析' : '模拟标的分析' }}</div>
      </div>
      <input class="search-input" v-model="filterCode" placeholder="代码/名称筛选..." />
    </div>

    <!-- 筛选栏 -->
    <div class="filter-bar">
      <div class="filter-group">
        <span class="filter-label">操作</span>
        <button v-for="o in actionOpts" :key="o.v" class="filter-pill"
                :class="{ on: filterAction === o.v }" @click="filterAction = o.v">{{ o.l }}</button>
      </div>
      <div class="filter-group">
        <span class="filter-label">风控</span>
        <button v-for="o in riskOpts" :key="o.v" class="filter-pill"
                :class="{ on: filterRisk === o.v }" @click="filterRisk = o.v">{{ o.l }}</button>
      </div>
      <span v-if="!loadErr" class="filter-summary">{{ filteredTotal }} 条 · {{ groups.length }} 批次</span>
    </div>

    <!-- 失败态优先：接口挂了 ≠ 今天没有信号。以前 load() 没有 catch，失败时 signals
         还是空数组，页面就落进下面的空态说「暂无信号记录」。这里先说清楚是失败，
         并就地给一条重试；旧数据不清空，但也不渲染成表格，免得拿上一次的结果冒充这一次 -->
    <div v-if="loadErr" class="empty-state state-error" role="alert">
      <p class="empty-title">信号加载失败</p>
      <p class="empty-hint state-error-msg" :title="loadErr">{{ loadErr }}</p>
      <button class="btn btn-ghost btn-sm" @click="load">重试</button>
    </div>

    <div v-if="!loadErr && !groups.length" class="card">
      <div class="empty-state"><div class="empty-icon">◉</div>{{ signals.length ? '无匹配信号，试试调整筛选' : '暂无信号记录' }}</div>
    </div>

    <!-- 按分析批次分组（有 loadErr 时整块不渲染；条件里不碰 v-for 作用域） -->
    <div v-if="!loadErr" class="card batch-card" v-for="g in groups" :key="g.key">
      <div class="batch-header" @click="toggleBatch(g.key)">
        <div class="bh-left">
          <span class="bh-caret">{{ collapsed[g.key] ? '▸' : '▾' }}</span>
          <span class="bh-title">{{ g.intraday ? '盘中监控' : (g.batch ? '分析批次' : '历史信号') }}</span>
          <span class="bh-time num">{{ g.label }}</span>
        </div>
        <div class="bh-counts num">
          <span class="bh-n">{{ g.signals.length }} 只</span>
          <span v-if="g.buy"  class="bhc buy">买 {{ g.buy }}</span>
          <span v-if="g.sell" class="bhc sell">卖 {{ g.sell }}</span>
          <span v-if="g.hold" class="bhc hold">持 {{ g.hold }}</span>
          <span class="bh-dot">·</span>
          <span class="bhc pass">通过 {{ g.pass }}</span>
          <span v-if="g.block" class="bhc block">拦截 {{ g.block }}</span>
        </div>
      </div>
      <div class="table-wrap" v-show="!collapsed[g.key]">
      <table class="data-table">
        <thead><tr>
          <th class="hide-sm" data-tip="信号产生时间">时间</th>
          <th data-tip="股票代码">代码</th>
          <th data-tip="股票/基金名称">名称</th>
          <th data-tip="AI 给出的操作建议">信号</th>
          <th class="hide-sm hide-md" data-tip="AI 对本次分析结论的把握程度（0~100%），越高越可靠">置信度</th>
          <th class="hide-sm" data-tip="风险评分（0-1），越低风险越小">风险</th>
          <th class="hide-sm hide-lg" data-tip="AI 预测的合理目标价格">目标价</th>
          <th data-tip="结合选股、AI和资金风控后的最终执行建议">最终建议</th>
          <th class="hide-sm" data-tip="是否通过风控规则（仓位/置信度/熔断等）">风控</th>
          <th class="hide-sm hide-lg" data-tip="风控拦截原因或AI分析摘要（鼠标悬停查看完整内容）">摘要</th>
        </tr></thead>
        <tbody>
          <template v-for="s in g.signals" :key="s.id">
            <tr class="signal-row" :class="{ active: expandedId === s.id }" @click="toggle(s.id)"
                tabindex="0" role="button" :aria-expanded="expandedId === s.id"
                @keydown.enter.prevent="toggle(s.id)" @keydown.space.prevent="toggle(s.id)">
              <td class="num hide-sm" style="color:var(--qt-text-2);font-size:var(--qt-fs-2xs)">{{ s.created_at }}</td>
              <td class="num amber">{{ s.stock_code }}</td>
              <td style="max-width:80px" :data-tip="`${s.candidate_name || s.holding_name || ''}${s.instrument_type ? ' · ' + typeLabel(s.instrument_type) : ''}`">{{ s.candidate_name || s.holding_name || '-' }}</td>
              <td><span :class="actionTag(s.action)" class="tag">{{ s.action }}</span></td>
              <td class="hide-sm hide-md">
                <div class="conf-wrap" :data-tip="`置信度 ${(s.confidence*100).toFixed(0)}%：${confHint(s.confidence)}`">
                  <div class="mini-bar"><div class="mini-fill" :style="{width:(s.confidence*100)+'%',background:confColor(s.confidence)}"></div></div>
                  <span class="num" style="font-size:var(--qt-fs-xs)">{{ (s.confidence*100).toFixed(0) }}%</span>
                </div>
              </td>
              <td class="hide-sm">
                <span class="tag" :class="riskTag(s.risk_score)"
                  :data-tip="`风险 ${(s.risk_score*100).toFixed(0)}：${riskHint(s.risk_score)}`">
                  {{ riskLabel(s.risk_score) }}
                </span>
              </td>
              <td class="num hide-sm hide-lg" :data-tip="s.target_price ? `预测合理价：¥${s.target_price.toFixed(2)}` : '未提取到目标价'">
                {{ s.target_price ? `¥${s.target_price.toFixed(2)}` : '-' }}
              </td>
              <td>
                <div class="final-cell">
                  <span class="tag" :class="decisionTag(s.decision_stage)">{{ s.decision_status || '-' }}</span>
                  <small v-if="s.final_quantity">{{ s.final_quantity }} 股/份 · {{ money(s.final_amount) }}</small>
                </div>
              </td>
              <td class="hide-sm">
                <div class="risk-tags">
                  <span :class="s.passed_risk ? 'tag-pass' : 'tag-block'" class="tag"
                    :data-tip="s.passed_risk ? '已通过风控' : (s.reject_reason||'风控拦截')">
                    {{ s.passed_risk ? '通过' : '拦截' }}
                  </span>
                  <span v-if="s.passed_risk && s.exec_status && s.exec_status !== 'filled'"
                    class="tag tag-block"
                    :data-tip="`风控放行但撮合被拒：${s.exec_reason||'原因未记录'}`">
                    未成交
                  </span>
                  <span v-if="s.umpire" class="tag" :class="umpireClass(s.umpire)"
                    :data-tip="`ML裁判：${s.umpire.reason || '原因未记录'}`">
                    ⚖ {{ umpireText(s.umpire) }}
                  </span>
                </div>
              </td>
              <td class="hide-sm hide-lg" style="max-width:260px">
                <div class="text-clip" :data-tip="s.reasoning">
                  {{ s.reject_reason || s.reasoning || '-' }}
                </div>
              </td>
            </tr>
            <tr v-if="expandedId === s.id" class="detail-row">
              <td colspan="10">
                <div class="detail-panel">
                  <div class="detail-main">
                    <div class="detail-title">
                      <span class="num amber">{{ s.stock_code }}</span>
                      <span v-if="s.candidate_name">{{ s.candidate_name }}</span>
                      <span :class="actionTag(s.action)" class="tag">{{ s.action }}</span>
                      <span class="time">{{ s.created_at }}</span>
                    </div>
                    <div class="decision-box">
                      <div class="section-label">最终决策</div>
                      <div class="decision-grid">
                        <div class="metric">
                          <label>状态</label>
                          <strong>{{ s.decision_status || '-' }}</strong>
                          <small>{{ s.decision_reason || actionAdvice(s.action) }}</small>
                        </div>
                        <div class="metric">
                          <label>建议数量</label>
                          <strong>{{ s.final_quantity ? `${s.final_quantity} 股/份` : '-' }}</strong>
                          <small>{{ s.final_amount ? `预计金额 ${money(s.final_amount)}` : '暂无可执行金额' }}</small>
                        </div>
                        <div class="metric">
                          <label>可用资金</label>
                          <strong>{{ money(s.available_cash) }}</strong>
                          <small>{{ s.candidate_weight_pct ? `本次建议占比 ${s.candidate_weight_pct}%` : '按当前账户资金估算' }}</small>
                        </div>
                      </div>
                    </div>
                    <div v-if="s.candidate_reason || s.candidate_detail" class="candidate-box">
                      <div class="section-label">选股依据</div>
                      <p>{{ s.candidate_reason || '暂无候选说明' }}</p>
                      <div class="detail-tags">
                        <span v-if="s.candidate_score" class="tag tag-hold">评分 {{ scoreText(s.candidate_score) }}</span>
                        <span v-if="s.instrument_type || s.candidate_type" class="tag tag-pass">{{ typeLabel(s.instrument_type || s.candidate_type) }}</span>
                        <span v-if="s.candidate_detail?.rank" class="tag tag-pending">排名 #{{ s.candidate_detail.rank }}</span>
                        <span v-if="s.candidate_detail?.liquidity" class="tag tag-pass">流动性 {{ s.candidate_detail.liquidity }}</span>
                        <span v-if="s.candidate_detail?.momentum" class="tag tag-pending">{{ s.candidate_detail.momentum }}</span>
                      </div>
                      <div v-if="s.candidate_detail?.money_rule" class="money-rule">{{ s.candidate_detail.money_rule }}</div>
                    </div>
                    <div class="kline-box">
                      <div class="section-label">日线走势（虚线为信号当天）</div>
                      <KlineChart :code="String(s.stock_code)" :height="280"
                        :markDate="(s.created_at || '').slice(0, 10)"
                        :marks="s.target_price ? [{ label:'目标价', value:s.target_price, color:'red' }] : []" />
                    </div>
                    <div class="reason-box">
                      <div class="section-label">AI 分析原文</div>
                      <p>{{ s.reasoning || '暂无分析内容' }}</p>
                    </div>
                    <div v-if="s.reject_reason" class="reject-box">
                      <div class="section-label">风控拦截原因</div>
                      <p>{{ s.reject_reason }}</p>
                    </div>
                  </div>
                  <div class="detail-side">
                    <div class="metric">
                      <label>目标价</label>
                      <strong>{{ s.target_price ? `¥${s.target_price.toFixed(2)}` : '-' }}</strong>
                    </div>
                    <div class="metric">
                      <label>置信度</label>
                      <strong :style="{color: confColor(s.confidence)}">{{ (s.confidence*100).toFixed(0) }}%</strong>
                      <small>{{ confHint(s.confidence) }}</small>
                    </div>
                    <div class="metric">
                      <label>风险评分</label>
                      <strong>{{ (s.risk_score*100).toFixed(0) }}/100</strong>
                      <small>{{ riskHint(s.risk_score) }}</small>
                    </div>
                    <div class="metric">
                      <label>风控状态</label>
                      <strong :style="{ color: s.passed_risk ? 'var(--qt-ok)' : 'var(--qt-danger)' }">{{ s.passed_risk ? '通过' : '拦截' }}</strong>
                      <small>{{ s.passed_risk ? actionAdvice(s.action) : '先不要执行，检查拦截原因' }}</small>
                    </div>
                    <div class="metric">
                      <label>标的类型</label>
                      <strong>{{ typeLabel(s.instrument_type || s.candidate_type) }}</strong>
                      <small>{{ s.instrument_type ? '台账已落库' : (s.candidate_type ? '来自选股候选' : '历史信号，未记录类型') }}</small>
                    </div>
                    <div class="metric" v-if="s.holding_quantity">
                      <label>当前持仓</label>
                      <strong>{{ s.holding_name || String(s.stock_code) }} · {{ s.holding_quantity }} 份</strong>
                      <small class="holding-line">
                        成本 ¥{{ Number(s.holding_cost || 0).toFixed(3) }}<template v-if="s.holding_pnl_pct != null"> · 浮动
                        <span :style="{ color: s.holding_pnl_pct >= 0 ? 'var(--qt-up)' : 'var(--qt-down)' }">{{ s.holding_pnl_pct >= 0 ? '+' : '' }}{{ Number(s.holding_pnl_pct).toFixed(2) }}%</span></template><template v-if="s.holding_weight_pct != null"> · 占比 {{ Number(s.holding_weight_pct).toFixed(1) }}%</template>
                      </small>
                    </div>
                    <div class="metric" v-if="s.umpire">
                      <label>ML 裁判</label>
                      <strong :style="{color: s.umpire.verdict === 'pass' ? 'var(--qt-ok)' : 'var(--qt-danger)'}">
                        {{ s.umpire.verdict === 'pass' ? '放行' : '否决' }} · {{ (s.umpire.probability*100).toFixed(0) }}%
                      </strong>
                      <small>{{ s.umpire.reason }}</small>
                    </div>
                  </div>
                  <div class="detail-hint">↑ / ↓ 切换信号 · Esc 收起</div>
                </div>
              </td>
            </tr>
          </template>
        </tbody>
      </table>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted, nextTick, watch, defineAsyncComponent, h } from 'vue'
import { api } from '../api'
import { useModeStore } from '../stores/mode'

// ── KlineChart 懒加载 ────────────────────────────────────────────────
// KlineChart 内部 import 了 echarts/core（≈491KB）。静态 import 会把它绑进本页
// 路由 chunk 的依赖图，等于首屏就下载 ECharts；改成 defineAsyncComponent 后，
// 只有当某条信号的 detail-row 真的展开（v-if 为真）时才去拉图表 chunk。
// 占位必须与图表等高：:height="280" 是 KlineChart 的组件总高（含 29px 头部），
// 所以占位也是 280px（border-box，1px 虚线框算在内），展开瞬间就占住高度，
// chunk 到位后换成图表不会引起面板跳动。
// 占位里的 inheritAttrs:false：loadingComponent 会原样收到异步组件的 props
// （code / height / markDate / marks），不关掉透传就会变成 div 上的脏属性，
// marks 还会被字符串化成 marks="[object Object]"。
const KlineLoading = {
  inheritAttrs: false,
  render: () => h('div', { class: 'kline-loading' }, '加载走势图…'),
}
// 发版后旧 hash 的 chunk 404 时兜底，别在详情里留一块空白。
// inheritAttrs:false 是为了不让 errorComponent 收到的 error prop 落到 DOM 属性上。
const KlineLoadError = {
  inheritAttrs: false,
  render: () => h('div', { class: 'kline-loading is-err' }, '走势图加载失败'),
}
const KlineChart = defineAsyncComponent({
  loader: () => import('../components/charts/KlineChart.vue'),
  loadingComponent: KlineLoading,
  errorComponent: KlineLoadError,
  delay: 0,        // 不排定时器（Vue 内部 delayed = !!delay），首帧直接渲染占位
  timeout: 15000,
})

const signals    = ref([])
const loadErr    = ref('')     // 最近一次加载的错误原文；空串 = 这次拿到了数据
const filterCode = ref('')
const filterAction = ref('')   // '' | 买入 | 卖出 | 持有
const filterRisk   = ref('')   // '' | pass | block
const modeStore  = useModeStore()
const expandedId = ref(null)
const collapsed  = ref({})     // { batchKey: true } 折叠状态
const rootEl     = ref(null)   // 页面根节点，键盘导航只在它里面找 .signal-row

// 裁判标签：老台账里 probability 可能缺失（只有 verdict/reason），
// 之前直接乘 100 会渲染成「⚖ NaN%」
function umpireText(u) {
  if (!u) return ''
  if (u.verdict === 'unavailable') return '不可用'
  const p = u.probability
  if (p == null || Number.isNaN(Number(p))) return u.verdict === 'pass' ? '放行' : '否决'
  return `${Math.round(Number(p) * 100)}%`
}
function umpireClass(u) {
  if (!u) return 'tag-hold'
  if (u.verdict === 'pass') return 'tag-umpire-pass'
  if (u.verdict === 'unavailable') return 'tag-hold'
  return 'tag-umpire-veto'
}

const actionOpts = [
  { v: '', l: '全部' }, { v: '买入', l: '买入' }, { v: '卖出', l: '卖出' }, { v: '持有', l: '持有' },
]
const riskOpts = [
  { v: '', l: '全部' }, { v: 'pass', l: '通过' }, { v: 'block', l: '拦截' },
]

onMounted(() => {
  load()
  // 键盘导航只在本页挂载期间生效：onUnmounted 里就摘掉，不泄漏到其它路由
  window.addEventListener('keydown', onKeydown)
})
onUnmounted(() => {
  window.removeEventListener('keydown', onKeydown)
})
watch(() => modeStore.mode, load)

async function load() {
  try {
    signals.value = (await api.getSignals(200, undefined, modeStore.mode)).data || []
    loadErr.value = ''
    expandedId.value = null
  } catch (e) {
    // 只记错误、不动 signals / expandedId：刷新失败时继续留着上一次的数据，
    // 由模板的 loadErr 态说明「这次没拿到」，而不是把失败说成「没有信号」
    loadErr.value = e?.message || String(e)
  }
}

// ── 筛选 + 批次分组 ────────────────────────────────────
const filtered = computed(() => {
  const kw = filterCode.value.trim().toLowerCase()
  return signals.value.filter(s => {
    if (filterAction.value && s.action !== filterAction.value) return false
    if (filterRisk.value === 'pass'  && !s.passed_risk) return false
    if (filterRisk.value === 'block' &&  s.passed_risk) return false
    if (kw) {
      const hay = `${s.stock_code} ${s.candidate_name || ''}`.toLowerCase()
      if (!hay.includes(kw)) return false
    }
    return true
  })
})

const filteredTotal = computed(() => filtered.value.length)

const groups = computed(() => {
  const map = new Map()   // key -> group
  for (const s of filtered.value) {
    const intraday = typeof s.batch === 'string' && s.batch.startsWith('盘中')
    // 批次键：有 batch 用 batch，否则回退按日期（历史信号）
    const key = s.batch || ('日 ' + (s.created_at || '').slice(0, 10))
    let g = map.get(key)
    if (!g) {
      g = { key, batch: s.batch, intraday,
            label: (s.batch ? s.batch.replace('盘中监控 ', '') : (s.created_at || '').slice(0, 10)),
            signals: [], buy: 0, sell: 0, hold: 0, pass: 0, block: 0 }
      map.set(key, g)
    }
    g.signals.push(s)
    if (s.action === '买入') g.buy++
    else if (s.action === '卖出') g.sell++
    else g.hold++
    if (s.passed_risk) g.pass++; else g.block++
  }
  return [...map.values()]
})

function toggleBatch(key) { collapsed.value[key] = !collapsed.value[key] }

// ── 键盘导航：↑/↓ 在可见信号行之间移动焦点（详情开着时详情跟随），Esc 收起 ──
// 遍历顺序 = 批次分组后的 DOM 顺序；折叠批次跳过，与页面看到的行一致
const visibleSignals = computed(() => groups.value
  .filter(g => !collapsed.value[g.key])
  .flatMap(g => g.signals))

function isTypingTarget(el) {
  return !!(el && typeof el.closest === 'function' && el.closest('input, select, textarea, [contenteditable]'))
}

// 折叠批次靠 v-show 隐藏、行还留在 DOM 里，只取真的渲染出来的行
function visibleRows() {
  if (!rootEl.value) return []
  return [...rootEl.value.querySelectorAll('.signal-row')].filter(el => el.offsetParent !== null)
}

// 锚点：有展开详情就用展开行，否则用焦点所在行；两者都没有就把方向键留给页面滚动
function currentRowIndex(rows) {
  if (expandedId.value != null) {
    const i = visibleSignals.value.findIndex(s => s.id === expandedId.value)
    if (i !== -1) return i
  }
  const el = document.activeElement
  const row = el && typeof el.closest === 'function' ? el.closest('.signal-row') : null
  return row ? rows.indexOf(row) : -1
}

function onKeydown(e) {
  // Ctrl/⌘/Alt 组合键留给浏览器
  if (e.metaKey || e.ctrlKey || e.altKey) return
  // 输入框、下拉、可编辑区域里的按键不抢（含 Esc，和选股页一致）
  if (isTypingTarget(e.target)) return

  if (e.key === 'Escape') {
    if (expandedId.value == null) return
    expandedId.value = null
    return
  }

  const step = e.key === 'ArrowDown' ? 1 : e.key === 'ArrowUp' ? -1 : 0
  if (!step) return
  const rows = visibleRows()
  const i = currentRowIndex(rows)
  if (i === -1) return
  const next = i + step
  // 边界（第一条再↑ / 最后一条再↓）停住：按键照样吃掉，免得整页跟着滚
  e.preventDefault()
  if (next < 0 || next >= rows.length) return

  const target = rows[next]
  // 详情开着就跟着走；没开就只移动焦点，回车/空格再展开
  if (expandedId.value != null) expandedId.value = visibleSignals.value[next]?.id ?? null
  // 等展开行换完再定位：只滚到「能看见」为止，不把页面顶走
  nextTick(() => {
    target.focus({ preventScroll: true })
    target.scrollIntoView({ block: 'nearest' })
  })
}

const actionTag = a => ({ '买入':'tag-buy','卖出':'tag-sell','持有':'tag-hold' }[a]||'tag-hold')
// 置信度只是「模型有多确定」，低分不是危险信号，用红色会和涨色撞
const confColor = v => v>=.8?'var(--qt-ok)':v>=.65?'var(--qt-accent)':'var(--qt-text-3)'
const confHint  = v => v>=.8?'信号可靠性高':v>=.65?'信号可靠性中等':'信号可靠性较低'
const riskTag   = v => v<=.3?'tag-pass':v<=.6?'tag-pending':'tag-rejected'
const riskLabel = v => v<=.3?'低':v<=.6?'中':'高'
const riskHint  = v => v<=.3?'市场风险较低':v<=.6?'存在一定不确定性':'市场风险偏高，谨慎'
const toggle = id => { expandedId.value = expandedId.value === id ? null : id }
const decisionTag = stage => ({
  executable: 'tag-pass',
  confirmed: 'tag-pending',
  watch: 'tag-hold',
  blocked: 'tag-block'
}[stage] || 'tag-hold')
const money = v => Number(v || 0) > 0 ? `¥${Number(v).toFixed(2)}` : '-'
const scoreText = v => Number(v).toFixed(3)
const typeLabel = t => ({
  stock: 'A股',
  etf_broad: '宽基ETF',
  etf_strategy: '策略ETF',
  etf_sector: '行业ETF',
  bond_convert: '可转债',
  hk: '港股通'
}[t] || t || '-')
const actionAdvice = a => {
  if (a === '买入') return '可进入交易页，结合仓位和价格确认'
  if (a === '卖出') return '可检查持仓，按计划分批处理'
  return '保持观察，等待更明确的买卖信号'
}
</script>

<style scoped>
.search-input { background:var(--qt-bg-card);border:1px solid var(--qt-line);border-radius:var(--qt-radius-sm);padding:8px 14px;color:var(--qt-text-1);font-family:var(--qt-font-num);font-size:var(--qt-fs-sm);outline:none;width:180px;transition:border-color .2s; }

/* 筛选栏 */
.filter-bar { display:flex;align-items:center;gap:20px;flex-wrap:wrap;margin-bottom:16px;padding:12px 18px;background:var(--qt-bg-card);border:1px solid var(--qt-line);border-radius:var(--qt-radius-md); }
.filter-group { display:flex;align-items:center;gap:var(--qt-space-2); }
.filter-label { font-size:var(--qt-fs-2xs);color:var(--qt-text-2);font-family:var(--qt-font-num);letter-spacing:1px; }
/* 17px = 34px 高度的一半，才是真胶囊；与 Orders.vue 的 .filter-pill 保持一致 */
.filter-pill { padding:0 14px;border-radius:17px;border:1px solid var(--qt-line);background:transparent;color:var(--qt-text-2);font-size:var(--qt-fs-xs);cursor:pointer;transition:all .15s;font-family:var(--qt-font-ui);min-height:34px;display:inline-flex;align-items:center; }
.filter-pill:hover { border-color:var(--qt-accent);color:var(--qt-text-1); }
.filter-pill.on { background:var(--qt-accent);border-color:var(--qt-accent);color:var(--qt-text-on-accent);font-weight:600; }
.filter-summary { margin-left:auto;font-size:var(--qt-fs-xs);color:var(--qt-text-2);font-family:var(--qt-font-num); }

/* 批次头 */
.batch-card { margin-bottom:14px; }
.batch-header { display:flex;align-items:center;justify-content:space-between;padding:12px 18px;cursor:pointer;border-bottom:1px solid var(--qt-line);transition:background .15s;gap:var(--qt-space-3);flex-wrap:wrap; }
.batch-header:hover { background:var(--qt-accent-bg-weak); }
.bh-left { display:flex;align-items:center;gap:10px;min-width:0; }
.bh-caret { color:var(--qt-accent);font-size:var(--qt-fs-2xs);width:12px;flex-shrink:0; }
.bh-title { font-size:var(--qt-fs-sm);color:var(--qt-text-1);font-weight:600;letter-spacing:.5px; }
.bh-time { font-size:var(--qt-fs-xs);color:var(--qt-text-2); }
.bh-counts { display:flex;align-items:center;gap:10px;font-size:var(--qt-fs-xs);flex-wrap:wrap; }
.bh-n { color:var(--qt-text-2); }
.bh-dot { color:var(--qt-text-2);opacity:.4; }
.bhc { padding:1px 8px;border-radius:var(--qt-radius-xs); }
.bhc.buy  { color:var(--qt-danger);background:var(--qt-danger-bg); }
.bhc.sell { color:var(--qt-ok);background:var(--qt-ok-bg); }
.bhc.hold { color:var(--qt-text-2);background:var(--qt-hold-bg); }
.bhc.pass { color:var(--qt-ok); }
.bhc.block{ color:var(--qt-accent); }
.search-input:focus { border-color:var(--qt-accent); }
.search-input::placeholder { color:var(--qt-text-2); }
.conf-wrap { display:flex;align-items:center;gap:var(--qt-space-2); }
.mini-bar  { width:60px;height:3px;background:var(--qt-surface-3);border-radius:2px;overflow:hidden; }
.mini-fill { height:100%;border-radius:2px;transition:width .4s; }
.text-clip { font-size:var(--qt-fs-xs);color:var(--qt-text-2);overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;cursor:default; }
.final-cell { display:flex;flex-direction:column;gap:var(--qt-space-1);align-items:flex-start; }
.risk-tags { display:flex;gap:var(--qt-space-1);flex-wrap:wrap; }
.tag-umpire-pass { color:var(--qt-ok);border:1px solid var(--qt-ok-border-strong);background:var(--qt-ok-bg); }
.tag-umpire-veto { color:var(--qt-danger);border:1px solid var(--qt-danger-border-strong);background:var(--qt-danger-bg); }
.final-cell small { color:var(--qt-text-2);font-size:var(--qt-fs-2xs);font-family:var(--qt-font-num);white-space:nowrap; }
.signal-row { cursor:pointer;transition:background .15s ease; }
.signal-row:hover,
.signal-row.active { background:var(--qt-accent-bg); }
/* 键盘聚焦必须看得见：行可 tabindex 聚焦，光有 aria 不够 */
.signal-row:focus { outline:none; }
.signal-row:focus-visible { outline:2px solid var(--qt-accent); outline-offset:-2px; background:var(--qt-accent-bg); }
.detail-row td { padding:0;border-top:none;background:var(--qt-surface-weak); }
.detail-panel { display:grid;grid-template-columns:minmax(0,1fr) 260px;gap:18px;padding:18px 20px;border-top:1px solid var(--qt-line);border-bottom:1px solid var(--qt-line); }
/* 键盘提示：放详情内容末尾，颜色/字号走现有 token，不新增全局样式 */
.detail-hint { grid-column:1 / -1;color:var(--qt-text-3);font-size:var(--qt-fs-2xs);line-height:1.5; }
.detail-title { display:flex;align-items:center;gap:10px;margin-bottom:12px;font-weight:700; }
.detail-title .time { margin-left:auto;color:var(--qt-text-2);font-family:var(--qt-font-num);font-size:var(--qt-fs-2xs);font-weight:400; }
.section-label { margin-bottom:8px;color:var(--qt-text-2);font-size:var(--qt-fs-2xs);font-family:var(--qt-font-num);letter-spacing:1px;text-transform:uppercase; }
.decision-box,
.candidate-box,
.kline-box,
.reason-box,
.reject-box { border:1px solid var(--qt-line);border-radius:var(--qt-radius-sm);padding:12px 14px;background:var(--qt-surface); }
.kline-box { margin-bottom:12px; }
/* 异步 KlineChart 的加载占位：必须与 :height="280" 严格等高，否则展开 / chunk 到位
   的瞬间面板会跳 280px。border-box + 1px 虚线边框合计仍是 280px。 */
.kline-loading { box-sizing:border-box;height:280px;width:100%;display:flex;
  align-items:center;justify-content:center;
  border:1px dashed var(--qt-line);border-radius:var(--qt-radius-sm);
  color:var(--qt-text-3);font-size:var(--qt-fs-xs);letter-spacing:.5px; }
.kline-loading.is-err { color:var(--qt-text-2);border-style:solid; }
.decision-box { margin-bottom:12px;background:var(--qt-accent-bg); }
.decision-grid { display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px; }
.candidate-box { margin-bottom:12px; }
.candidate-box p { margin:0 0 10px;line-height:1.7;color:var(--qt-text-1);font-size:var(--qt-fs-sm); }
.detail-tags { display:flex;flex-wrap:wrap;gap:6px; }
.money-rule { margin-top:10px;color:var(--qt-text-2);font-size:var(--qt-fs-xs);line-height:1.6; }
.reject-box { margin-top:12px;background:var(--qt-danger-bg); }
.reason-box p,
.reject-box p { margin:0;white-space:pre-wrap;line-height:1.75;color:var(--qt-text-1);font-size:var(--qt-fs-sm); }
.detail-side { display:grid;grid-template-columns:1fr;gap:10px; }
.metric { border:1px solid var(--qt-line);border-radius:var(--qt-radius-sm);padding:10px 12px;background:var(--qt-surface); }
.metric label { display:block;margin-bottom:5px;color:var(--qt-text-2);font-size:var(--qt-fs-2xs); }
.metric strong { display:block;font-family:var(--qt-font-num);font-size:17px; }
.metric small { display:block;margin-top:4px;color:var(--qt-text-2);font-size:var(--qt-fs-2xs);line-height:1.4; }
/* 失败态：全局 .empty-state / .empty-title / .empty-hint（App.vue 的 <style>）已经给了
   内边距、居中和灰字，本文件只补这一态要的配色与换行约束。错误原文可能是 axios 的
   「Request failed with status code 500」或后端 detail，一律允许在任意位置断行，
   窄屏下不撑出横向滚动；按钮沿用全局 .btn / .btn-sm */
.state-error .empty-title { color:var(--qt-up); }
.state-error-msg { max-width:52ch;word-break:break-all; }
@media (max-width:900px) {
  .detail-panel { grid-template-columns:1fr; }
  .decision-grid { grid-template-columns:1fr; }
  .detail-title { flex-wrap:wrap; }
  .detail-title .time { margin-left:0;width:100%; }
  /* 全局 .data-table 在 ≤1000 是 nowrap，展开行里的摘要会撑宽整张表 */
  .detail-row > td { white-space:normal; }
  .detail-panel { white-space:normal; }
  .detail-panel .tag { white-space:nowrap; }
}
</style>
