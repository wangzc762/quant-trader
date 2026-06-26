<template>
  <div>
    <div class="page-header">
      <div>
        <div class="page-title">SCREENING</div>
        <div class="page-subtitle">全市场 AI 选股 · 每日盘前自动执行</div>
      </div>
      <div style="display:flex;gap:8px">
        <button class="btn" :class="showHistory ? 'btn-dim' : ''" @click="toggleHistory">
          {{ showHistory ? '◁ 返回' : '◷ 历史' }}
        </button>
        <button class="btn btn-primary" @click="runScreen" :disabled="running">
          {{ running ? '◈ 扫描中...' : '◈ 立即选股' }}
        </button>
      </div>
    </div>

    <!-- 历史列表 -->
    <div v-if="showHistory" class="card">
      <div class="card-header">选股历史记录</div>
      <div v-if="!historyList.length" class="empty-state" style="padding:32px">
        <div class="empty-icon">◷</div>
        暂无历史记录
      </div>
      <table class="data-table" v-else>
        <thead>
          <tr>
            <th>时间</th>
            <th>模式</th>
            <th>候选数</th>
            <th>建议买入</th>
            <th>资金使用率</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="h in historyList" :key="h.id" class="history-row" :class="{ active: selectedHistoryId === h.id }">
            <td class="num">{{ fmtHistoryTime(h.screened_at) }}</td>
            <td><span class="tag" :class="h.mode === 'real' ? 'tag-pass' : 'tag-hold'">{{ h.mode === 'real' ? '实盘' : '模拟' }}</span></td>
            <td class="num">{{ h.total }} 只</td>
            <td class="num amber">{{ h.summary?.total_recommend_amount ? fmt(h.summary.total_recommend_amount) : '-' }}</td>
            <td class="num">{{ h.summary?.usage_pct != null ? h.summary.usage_pct.toFixed(1) + '%' : '-' }}</td>
            <td><button class="btn-link" @click="loadHistory(h.id)">查看详情</button></td>
          </tr>
        </tbody>
      </table>
    </div>

    <template v-if="!showHistory">
    <!-- 说明卡 -->
    <div class="card" style="margin-bottom:16px;padding:16px 20px">
      <div style="display:flex;gap:32px;flex-wrap:wrap;font-size:13px;color:var(--text-dim)">
        <span data-tip="每日盘前自动扫描全市场（约4000只A股），筛选出符合条件的候选股">◈ 全市场扫描</span>
        <span data-tip="候选股将自动加入当日分析队列，由多智能体进行深度 AI 分析">◉ 自动深度分析</span>
        <span data-tip="筛选规则：成交额≥5000万、量比≥1.2、排除ST、涨跌幅在合理范围">◳ 规则可在配置页调整</span>
        <span data-tip="选股结果存入 MongoDB，支持历史查询">◐ 结果持久化</span>
      </div>
    </div>

    <!-- 资金汇总 -->
    <div v-if="summary.available_cash" class="card summary-card">
      <div class="summary-grid">
        <div class="summary-item">
          <label>可用资金</label>
          <strong>{{ fmt(summary.available_cash) }}</strong>
        </div>
        <div class="summary-item highlight">
          <label>建议买入合计</label>
          <strong>{{ fmt(summary.total_recommend_amount) }}</strong>
          <small>{{ summary.buy_count }}/{{ summary.total_count }} 只可买</small>
        </div>
        <div class="summary-item">
          <label>买入后剩余</label>
          <strong>{{ fmt(summary.remaining_cash) }}</strong>
        </div>
        <div class="summary-item">
          <label>资金使用率</label>
          <strong class="usage-pct" :class="usageLevel">{{ summary.usage_pct?.toFixed(1) }}%</strong>
          <div class="usage-bar"><span :style="{width: `${Math.min(summary.usage_pct || 0, 100)}%`}"></span></div>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        {{ selectedHistoryId ? '历史选股结果' : '最新选股结果' }}
        <span class="num" style="color:var(--amber)">{{ candidates.length }} 只</span>
        <span v-if="screenedAt" class="screened-time">{{ screenedAt }}</span>
        <button v-if="selectedHistoryId" class="btn-link" style="margin-left:auto" @click="backToLatest">返回最新</button>
      </div>

      <div v-if="running" style="padding:48px;text-align:center;color:var(--amber);font-family:var(--font-num);letter-spacing:2px">
        <div style="font-size:28px;animation:pulse 1s infinite">◈</div>
        <div style="margin-top:12px;font-size:12px">正在扫描全市场...</div>
      </div>

      <table class="data-table" v-else-if="candidates.length">
        <thead>
          <tr>
            <th>#</th>
            <th data-tip="股票代码">代码</th>
            <th data-tip="股票名称">名称</th>
            <th data-tip="最新成交价格（元）">现价</th>
            <th data-tip="当日涨跌幅百分比">涨跌幅</th>
            <th data-tip="成交额（元），反映市场活跃度">成交额</th>
            <th data-tip="量比 = 当日成交量 / 近5日平均成交量，大于1表示放量">量比</th>
            <th data-tip="根据当前可用资金、单标仓位上限和最小交易单位估算">建议买入</th>
            <th data-tip="市盈率（动态），反映估值水平。越低相对越便宜，但需结合行业判断">市盈率</th>
            <th data-tip="市净率，股价与每股净资产的比值。越低越接近净资产价值">市净率</th>
            <th data-tip="总市值（元），反映公司规模">总市值</th>
          </tr>
        </thead>
        <tbody>
          <template v-for="(c, i) in candidates" :key="c.code">
            <tr class="screen-row" :class="{ active: expandedCode === c.code }" @click="toggle(c.code)">
              <td class="num" style="color:var(--text-dim)">{{ String(i+1).padStart(2,'0') }}</td>
              <td class="num amber">{{ c.code }}</td>
              <td>{{ c.name }}</td>
              <td class="num">{{ c.price?.toFixed(3) ?? '-' }}</td>
              <td class="num" :class="c.pct_chg > 0 ? 'profit' : c.pct_chg < 0 ? 'loss' : 'neutral'">
                {{ c.pct_chg != null ? (c.pct_chg > 0 ? '+' : '') + c.pct_chg.toFixed(2) + '%' : '-' }}
              </td>
              <td class="num" data-tip="单位：万元">{{ c.amount != null ? (c.amount/10000).toFixed(0)+'万' : '-' }}</td>
              <td class="num" :class="c.vol_ratio >= 2 ? 'profit' : ''">{{ c.vol_ratio?.toFixed(2) ?? '-' }}</td>
              <td class="num recommend" :class="{ disabled: !c.can_buy }">
                <div>{{ c.recommend_amount ? fmt(c.recommend_amount) : '暂不买' }}</div>
                <small>{{ c.recommend_quantity ? `${c.recommend_quantity} 股/份` : minLotText(c) }}</small>
              </td>
              <td class="num" :data-tip="peHint(c.pe)">{{ c.pe?.toFixed(1) ?? '-' }}</td>
              <td class="num">{{ c.pb?.toFixed(2) ?? '-' }}</td>
              <td class="num" style="color:var(--text-dim)">{{ c.total_mv != null ? (c.total_mv/1e8).toFixed(1)+'亿' : '-' }}</td>
            </tr>
            <tr v-if="expandedCode === c.code" class="detail-row">
              <td colspan="11">
                <div class="detail-panel">
                  <div class="detail-main">
                    <div class="detail-title">
                      <span class="amber">{{ c.code }}</span>
                      <span>{{ c.name }}</span>
                      <span class="tag tag-hold">{{ typeLabel(c.instrument_type) }}</span>
                    </div>
                    <p class="reason">{{ c.recommend_reason || '暂无推荐理由' }}</p>
                    <div v-if="c.detail?.score_reason" class="factor-summary">{{ c.detail.score_reason }}</div>
                    <div class="metric-grid">
                      <div class="metric">
                        <label>可用资金</label>
                        <strong>{{ fmt(c.available_cash) }}</strong>
                      </div>
                      <div class="metric">
                        <label>建议金额</label>
                        <strong>{{ fmt(c.recommend_amount || 0) }}</strong>
                      </div>
                      <div class="metric">
                        <label>建议数量</label>
                        <strong>{{ c.recommend_quantity || 0 }}</strong>
                      </div>
                      <div class="metric">
                        <label>资金占比</label>
                        <strong>{{ c.recommend_weight_pct?.toFixed(2) ?? '0.00' }}%</strong>
                      </div>
                    </div>
                    <div v-if="factorScores(c)" class="factor-grid">
                      <div v-for="f in factorScores(c)" :key="f.key" class="factor-item">
                        <div>
                          <label>{{ f.label }}</label>
                          <strong>{{ f.value }}</strong>
                        </div>
                        <div class="factor-bar"><span :style="{width: `${f.pct}%`}"></span></div>
                      </div>
                    </div>
                    <div v-if="c.qbot_strategy_summary || c.detail?.qbot_strategy_summary" class="strategy-box">
                      <div class="section-title">Qbot 策略共振</div>
                      <div class="strategy-summary">
                        <strong>{{ scorePct(c.qbot_strategy_score ?? c.detail?.qbot_strategy_score) }}</strong>
                        <span>{{ c.qbot_strategy_summary || c.detail?.qbot_strategy_summary }}</span>
                      </div>
                      <div class="strategy-tags">
                        <span v-for="s in strategySignals(c)" :key="s.name" class="tag" :class="strategyTag(s.vote)" :data-tip="s.reason">
                          {{ s.name }}
                        </span>
                      </div>
                      <div class="money-rule">机器学习类策略需要训练模型和因子数据，当前作为后续扩展：{{ modelExtensions(c) }}</div>
                    </div>
                    <div v-if="hasNewsData(c)" class="news-box">
                      <div class="section-title">新闻舆情分析</div>
                      <div class="news-header">
                        <div class="news-score-badge">
                          <strong>{{ scorePct(newsScore(c)) }}</strong>
                          <span class="news-label">关键词情绪</span>
                        </div>
                        <span v-if="newsLlmSentiment(c)" class="tag" :class="sentimentTag(newsLlmSentiment(c))">
                          {{ newsLlmSentiment(c) }}
                        </span>
                        <span v-if="newsRiskFlag(c)" class="tag tag-block news-risk">⚠ 风险预警</span>
                      </div>
                      <div v-if="newsSummary(c)" class="news-summary keyword">{{ newsSummary(c) }}</div>
                      <div v-if="newsLlmSummary(c)" class="news-summary llm">AI 研判：{{ newsLlmSummary(c) }}</div>
                      <div v-if="newsHeadlines(c).length" class="news-headlines">
                        <div v-for="(h, hi) in newsHeadlines(c)" :key="hi" class="headline-item">
                          <span class="headline-time">{{ h.time?.slice(5, 16) || '' }}</span>
                          <span class="headline-title">{{ h.title }}</span>
                        </div>
                      </div>
                    </div>
                  </div>
                  <div class="detail-side">
                    <div class="detail-line"><span>评分等级</span><b>{{ c.detail?.score_level || '-' }}</b></div>
                    <div class="detail-line"><span>流动性</span><b>{{ c.detail?.liquidity || '-' }}</b></div>
                    <div class="detail-line"><span>动量状态</span><b>{{ c.detail?.momentum || '-' }}</b></div>
                    <div class="detail-line"><span>量能状态</span><b>{{ c.detail?.volume || '-' }}</b></div>
                    <div class="risk-note">{{ c.detail?.risk_note || '-' }}</div>
                    <div class="money-rule">{{ c.detail?.money_rule || '' }}</div>
                  </div>
                </div>
              </td>
            </tr>
          </template>
        </tbody>
      </table>

      <div v-else class="empty-state">
        <div class="empty-icon">◈</div>
        暂无选股结果，点击「立即选股」开始扫描
      </div>
    </div>
    </template><!-- v-if="!showHistory" -->
  </div>
</template>

<script setup>
import { ref, computed, onMounted, watch } from 'vue'
import { api } from '../api'
import { useModeStore } from '../stores/mode'

const candidates = ref([])
const summary    = ref({})
const screenedAt = ref('')
const running    = ref(false)
const modeStore  = useModeStore()
const expandedCode = ref('')

// ── 历史相关 ────────────────────────────────
const showHistory = ref(false)
const historyList = ref([])
const selectedHistoryId = ref('')

const usageLevel = computed(() => {
  const p = summary.value.usage_pct || 0
  if (p >= 70) return 'high'
  if (p >= 40) return 'mid'
  return 'low'
})

onMounted(load)
watch(() => modeStore.mode, () => { selectedHistoryId.value = ''; load() })

async function load() {
  try {
    const res = await api.getScreening(modeStore.mode)
    _applyResult(res.data)
  } catch {}
}

function _applyResult(data) {
  if (!data) data = {}
  if (Array.isArray(data)) {
    candidates.value = data
    summary.value = {}
    screenedAt.value = ''
  } else {
    candidates.value = data.candidates || []
    summary.value = data.summary || {}
    screenedAt.value = data.screened_at ? formatTime(data.screened_at) : ''
  }
  expandedCode.value = candidates.value[0]?.code || ''
}

function formatTime(ts) {
  if (!ts) return ''
  const d = new Date(ts)
  if (isNaN(d.getTime())) return ''
  return `${d.getMonth()+1}/${d.getDate()} ${String(d.getHours()).padStart(2,'0')}:${String(d.getMinutes()).padStart(2,'0')}`
}

function fmtHistoryTime(ts) {
  if (!ts) return '-'
  const d = new Date(ts)
  if (isNaN(d.getTime())) return ts
  const pad = n => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

async function runScreen() {
  running.value = true
  selectedHistoryId.value = ''
  showHistory.value = false
  try {
    await api.screenNow(modeStore.mode)
    await new Promise(r => setTimeout(r, 8000))
    await load()
  } finally {
    running.value = false
  }
}

async function toggleHistory() {
  showHistory.value = !showHistory.value
  if (showHistory.value) {
    try {
      const res = await api.getScreeningHistory(modeStore.mode)
      historyList.value = res.data || []
    } catch { historyList.value = [] }
  }
}

async function loadHistory(id) {
  try {
    const res = await api.getScreeningById(id)
    _applyResult(res.data)
    selectedHistoryId.value = id
    showHistory.value = false
  } catch {}
}

function backToLatest() {
  selectedHistoryId.value = ''
  load()
}

function peHint(pe) {
  if (pe == null) return '暂无数据'
  if (pe < 0)    return 'PE为负：公司当前亏损'
  if (pe < 15)   return 'PE较低，可能被低估（或行业特殊）'
  if (pe < 30)   return 'PE适中，估值合理'
  if (pe < 60)   return 'PE偏高，需关注成长性'
  return 'PE过高，估值风险较大'
}

function toggle(code) {
  expandedCode.value = expandedCode.value === code ? '' : code
}

const fmt = v => v != null ? `¥${(+v).toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2})}` : '-'

function minLotText(c) {
  const minAmount = c.detail?.min_lot_amount
  return minAmount ? `一手约 ${fmt(minAmount)}` : '-'
}

function typeLabel(t) {
  if (t === 'etf_broad') return '宽基ETF'
  if (t === 'etf_sector') return '行业ETF'
  if (t === 'stock') return '股票'
  return t || '标的'
}

function factorScores(c) {
  const s = c.factor_scores || c.detail?.factor_scores
  if (!s) return null
  return [
    { key:'liquidity', label:'流动性', raw:s.liquidity },
    { key:'volume', label:'量能', raw:s.volume },
    { key:'momentum', label:'动量', raw:s.momentum },
    { key:'value', label:'估值/规模', raw:s.value },
    { key:'quality', label:'质量/稳定', raw:s.quality },
    { key:'risk_penalty', label:'风险扣分', raw:s.risk_penalty },
  ].map(item => ({
    ...item,
    value: Number(item.raw || 0).toFixed(3),
    pct: Math.max(4, Math.min(100, Number(item.raw || 0) * 100))
  }))
}

function strategySignals(c) {
  return c.qbot_strategy_signals || c.detail?.qbot_strategy_signals || []
}

function strategyTag(v) {
  if (Number(v) > 0.3) return 'tag-pass'
  if (Number(v) < -0.3) return 'tag-block'
  return 'tag-hold'
}

function scorePct(v) {
  return v != null ? `${(Number(v) * 100).toFixed(0)}分` : '-'
}

function modelExtensions(c) {
  const items = c.qbot_model_extensions || c.detail?.qbot_model_extensions || []
  return items.length ? items.join('、') : '暂无'
}

// ── 新闻舆情 ──────────────────────────────────────
function hasNewsData(c) {
  return newsScore(c) != null || newsLlmSentiment(c) || newsSummary(c)
}
function newsScore(c) {
  return c.news_sentiment_score ?? c.detail?.news_sentiment_score ?? null
}
function newsSummary(c) {
  return c.news_sentiment_summary || c.detail?.news_sentiment_summary || ''
}
function newsHeadlines(c) {
  return c.news_headlines || c.detail?.news_headlines || []
}
function newsLlmSentiment(c) {
  return c.news_llm_sentiment || c.detail?.news_llm_sentiment || ''
}
function newsRiskFlag(c) {
  return c.news_llm_risk_flag ?? c.detail?.news_llm_risk_flag ?? false
}
function newsLlmSummary(c) {
  return c.news_llm_summary || c.detail?.news_llm_summary || ''
}
function sentimentTag(s) {
  if (s === '偏多') return 'tag-pass'
  if (s === '偏空') return 'tag-block'
  return 'tag-hold'
}
</script>

<style scoped>
/* ── 资金汇总卡片 ─────────────────────────────────── */
.summary-card { margin-bottom:16px;padding:18px 22px; }
.summary-grid { display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:16px; }
.summary-item { display:flex;flex-direction:column;gap:4px; }
.summary-item label { font-size:11px;color:var(--text-dim);letter-spacing:0.5px; }
.summary-item strong { font-family:var(--font-num);font-size:18px;color:var(--text); }
.summary-item small { font-size:11px;color:var(--text-dim); }
.summary-item.highlight strong { color:var(--amber); }
.usage-pct { font-size:22px !important; }
.usage-pct.low  { color:var(--green, #22c55e) !important; }
.usage-pct.mid  { color:var(--amber) !important; }
.usage-pct.high { color:var(--red, #ff3d6e) !important; }
.usage-bar { height:4px;border-radius:2px;background:rgba(255,255,255,0.08);overflow:hidden;margin-top:4px; }
.usage-bar span { display:block;height:100%;border-radius:2px;background:var(--amber);transition:width .4s ease; }
.screened-time { margin-left:auto;font-size:11px;color:var(--text-dim);font-family:var(--font-num); }
.btn-dim { background:rgba(255,255,255,0.06);color:var(--text-dim);border-color:var(--border); }
.btn-dim:hover { color:var(--text);border-color:var(--amber); }
.btn-link { background:none;border:none;color:var(--amber);cursor:pointer;font-size:12px;padding:2px 6px;text-decoration:underline; }
.btn-link:hover { color:var(--text); }
.history-row { cursor:default;transition:background .15s ease; }
.history-row:hover { background:rgba(240,165,0,0.06); }
.history-row.active { background:rgba(240,165,0,0.1); }
@media (max-width:900px) { .summary-grid { grid-template-columns:repeat(2,minmax(0,1fr)); } }

.screen-row { cursor:pointer; transition:background .15s ease; }
.screen-row:hover,
.screen-row.active { background:rgba(240,165,0,0.06); }
.recommend { min-width:112px; }
.recommend small { display:block;margin-top:2px;color:var(--text-dim);font-size:11px; }
.recommend.disabled { color:var(--text-dim); }
.detail-row td { padding:0;border-top:none;background:rgba(255,255,255,0.02); }
.detail-panel { display:grid;grid-template-columns:minmax(0,1.35fr) minmax(260px,.65fr);gap:18px;padding:18px 20px;border-top:1px solid var(--border);border-bottom:1px solid var(--border); }
.detail-title { display:flex;align-items:center;gap:10px;font-weight:700;margin-bottom:10px; }
.reason { margin:0 0 14px;color:var(--text);line-height:1.7;font-size:13px; }
.factor-summary { margin:-4px 0 14px;color:var(--amber);font-size:12px;line-height:1.6; }
.metric-grid { display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px; }
.metric { border:1px solid var(--border);border-radius:6px;padding:10px 12px;background:rgba(255,255,255,0.03); }
.metric label { display:block;font-size:11px;color:var(--text-dim);margin-bottom:6px; }
.metric strong { font-family:var(--font-num);font-size:15px; }
.factor-grid { display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin-top:12px; }
.factor-item { border:1px solid var(--border);border-radius:6px;padding:9px 10px;background:rgba(255,255,255,0.025); }
.factor-item > div:first-child { display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:7px; }
.factor-item label { color:var(--text-dim);font-size:11px; }
.factor-item strong { font-family:var(--font-num);font-size:12px; }
.factor-bar { height:3px;border-radius:2px;background:rgba(255,255,255,0.08);overflow:hidden; }
.factor-bar span { display:block;height:100%;border-radius:2px;background:var(--amber); }
.strategy-box { margin-top:12px;border:1px solid var(--border);border-radius:6px;padding:12px 14px;background:rgba(255,255,255,0.03); }
.section-title { margin-bottom:8px;color:var(--text-dim);font-size:11px;font-family:var(--font-num);letter-spacing:1px;text-transform:uppercase; }
.strategy-summary { display:flex;align-items:center;gap:10px;margin-bottom:10px;font-size:13px;line-height:1.6; }
.strategy-summary strong { color:var(--amber);font-family:var(--font-num);font-size:18px; }
.strategy-tags { display:flex;flex-wrap:wrap;gap:6px; }
.detail-side { border-left:1px solid var(--border);padding-left:18px;display:flex;flex-direction:column;gap:8px; }
.detail-line { display:flex;justify-content:space-between;gap:16px;font-size:12px;color:var(--text-dim); }
.detail-line b { color:var(--text);font-weight:600;text-align:right; }
.risk-note { margin-top:4px;padding:10px;border-radius:6px;background:rgba(255,61,110,0.08);color:var(--text);font-size:12px;line-height:1.6; }
.money-rule { color:var(--text-dim);font-size:11px;line-height:1.5; }
.news-box { margin-top:12px;border:1px solid var(--border);border-radius:6px;padding:12px 14px;background:rgba(255,255,255,0.03); }
.news-header { display:flex;align-items:center;gap:10px;margin-bottom:10px; }
.news-score-badge { display:flex;align-items:center;gap:6px; }
.news-score-badge strong { color:var(--amber);font-family:var(--font-num);font-size:18px; }
.news-label { color:var(--text-dim);font-size:11px; }
.news-risk { background:rgba(255,61,110,0.18) !important;color:#ff3d6e !important;border-color:rgba(255,61,110,0.3) !important; }
.news-summary { font-size:12px;line-height:1.6;margin-bottom:6px; }
.news-summary.keyword { color:var(--text); }
.news-summary.llm { color:var(--amber);font-style:italic; }
.news-headlines { margin-top:8px;display:flex;flex-direction:column;gap:3px; }
.headline-item { display:flex;gap:8px;font-size:11px;line-height:1.5; }
.headline-time { color:var(--text-dim);font-family:var(--font-num);white-space:nowrap;min-width:72px; }
.headline-title { color:var(--text);overflow:hidden;text-overflow:ellipsis;white-space:nowrap; }
@media (max-width:900px) {
  .detail-panel { grid-template-columns:1fr; }
  .detail-side { border-left:0;border-top:1px solid var(--border);padding-left:0;padding-top:14px; }
  .metric-grid { grid-template-columns:repeat(2,minmax(0,1fr)); }
  .factor-grid { grid-template-columns:1fr; }
}
</style>
