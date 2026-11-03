<template>
  <div>
    <div class="page-header">
      <div>
        <div class="page-title">选股<span class="page-kicker">SCREENING</span></div>
        <div class="page-subtitle">全市场 AI 选股 · 每日盘前自动执行</div>
      </div>
      <div style="display:flex;gap:var(--qt-space-2)">
        <button class="btn" :class="showHistory ? 'btn-dim' : ''" @click="toggleHistory">
          {{ showHistory ? '◁ 收起历史' : '◷ 选择历史' }}
        </button>
        <button class="btn" @click="runDeepScreen" :disabled="running || deepRunning">
          {{ deepRunning ? '◉ 深度对比中...' : '◉ 深度选股' }}
        </button>
        <button class="btn btn-primary" @click="runScreen" :disabled="running || deepRunning">
          {{ running ? '◈ 扫描中...' : '◈ 立即选股' }}
        </button>
      </div>
    </div>

    <!-- 请求失败优先于「结果较旧」：接口挂了就直说挂了，别让用户读成「数据旧」 -->
    <div v-if="resultErr" class="result-stale result-fail" role="alert">
      <span class="rf-msg" :title="resultErr">{{ resultErr }}</span>
      <button type="button" class="link-btn" @click="load">重试</button>
    </div>
    <!-- 结果较旧：自动分析关掉后最新结果会停在上一次生成日，页面看着像坏了 -->
    <div v-else-if="resultStale" class="result-stale">
      <span>{{ resultStale }}</span>
      <router-link to="/scheduler">去任务中心</router-link>
    </div>

    <!-- 历史时间点选择 -->
    <div v-if="showHistory" class="card history-picker">
      <div class="card-header">
        历史选股时间
        <button v-if="histErr" type="button" class="hist-err" :title="histErr" @click="loadHistoryList">历史加载失败 · 重试</button>
        <button v-if="selectedHistoryId" class="btn-link" style="margin-left:auto" @click="backToLatest">返回最新</button>
      </div>
      <div v-if="!historyList.length" class="empty-state" style="padding:28px">
        <div class="empty-icon">◷</div>
        {{ histErr ? '历史列表没能加载出来' : '暂无历史选股记录' }}
      </div>
      <div v-else class="history-picker-body">
        <label class="history-label">选择一次选股执行时间</label>
        <select class="history-select" :value="selectedHistoryId" @change="selectHistory">
          <option value="">最新选股结果</option>
          <option v-for="h in historyList" :key="h.id" :value="h.id">
            {{ fmtHistoryTime(h.screened_at) }} · {{ h.mode === 'real' ? '实盘' : '模拟' }} · {{ h.total }} 只
          </option>
        </select>
        <div v-if="selectedHistory" class="history-meta">
          <span>候选 {{ selectedHistory.total }} 只</span>
          <span>建议买入 {{ selectedHistory.summary?.total_recommend_amount ? fmtMoney(selectedHistory.summary.total_recommend_amount) : '-' }}（生成时）</span>
          <span>资金使用率 {{ selectedHistory.summary?.usage_pct != null ? selectedHistory.summary.usage_pct.toFixed(1) + '%' : '-' }}（生成时）</span>
        </div>
      </div>
    </div>

    <!-- 说明卡 -->
    <div class="card" style="margin-bottom:16px;padding:16px 20px">
      <div style="display:flex;gap:32px;flex-wrap:wrap;font-size:var(--qt-fs-sm);color:var(--qt-text-2);align-items:center">
        <span data-tip="每日盘前自动扫描全市场（约4000只A股），筛选出符合条件的候选股">◈ 全市场扫描</span>
        <span data-tip="候选股将自动加入当日分析队列，由多智能体进行深度 AI 分析">◉ 自动深度分析</span>
        <span data-tip="筛选规则：成交额≥5000万、量比≥1.2、排除ST、涨跌幅在合理范围">◳ 规则可在配置页调整</span>
        <span data-tip="选股结果存入 MongoDB，支持历史查询">◐ 结果持久化</span>
        <router-link to="/strategy" class="weight-badge" :class="{ custom: customWeightCount > 0 }"
              :data-tip="customWeightCount > 0 ? '技术评分正在使用策略工坊应用的自定义因子权重，点击前往调整' : '技术评分使用系统内置默认权重，可到策略工坊自定义'">
          ⚖ 评分权重：{{ customWeightCount > 0 ? `自定义（${customWeightCount} 因子）` : '内置默认' }}
        </router-link>
      </div>
    </div>

    <!-- 多轮深度对比结论 -->
    <div v-if="comparison" class="card comparison-card">
      <div class="card-header">
        多轮深度对比结论
        <span class="tag tag-pass">{{ validRounds || 0 }}/{{ rounds || 0 }} 轮有效</span>
      </div>
      <div class="comparison-body">
        <p class="comparison-conclusion">{{ comparison.conclusion }}</p>
        <div v-if="comparison.position_advice || comparison.execution_order?.length" class="ai-review-strip">
          <span v-if="comparison.position_advice">仓位建议：{{ comparison.position_advice }}</span>
          <span v-if="comparison.execution_order?.length">执行顺序：{{ comparison.execution_order.join(' → ') }}</span>
        </div>
        <div class="comparison-groups">
          <div class="comparison-group">
            <label>优先买入</label>
            <strong>{{ codeList(comparison.stable_codes) }}</strong>
          </div>
          <div class="comparison-group">
            <label>重点观察</label>
            <strong>{{ codeList(comparison.watch_codes) }}</strong>
          </div>
          <div class="comparison-group">
            <label>谨慎观察</label>
            <strong>{{ codeList(comparison.cautious_codes) }}</strong>
          </div>
        </div>
        <div v-if="comparison.risk_notes?.length" class="risk-list">
          <label>AI 风险复核</label>
          <span v-for="(note, i) in comparison.risk_notes" :key="i">{{ note }}</span>
        </div>
      </div>
    </div>

    <!-- 资金汇总（生成时快照口径，历史记录不被实时账户改写） -->
    <div v-if="summary.available_cash" class="card summary-card">
      <div class="summary-grid">
        <div class="summary-item">
          <label data-tip="本次选股执行时的可用资金快照，不随之后账户变化改写">生成时可用资金</label>
          <strong>{{ fmtMoney(summary.available_cash) }}</strong>
          <small v-if="summary.snapshot">快照口径</small>
        </div>
        <div class="summary-item highlight">
          <label>{{ hasRealTarget ? '真能下手（过了买入线、防御档也放行）' : '建议买入合计（本轮预算内）' }}</label>
          <strong>{{ fmtMoney(primaryAmount) }}</strong>
          <small v-if="hasRealTarget">
            本轮分配合计 {{ fmtMoney(summary.total_recommend_amount) }}（含未过买入线与防御档会拦的）
          </small>
          <small>
            {{ summary.buy_count }}/{{ summary.total_count }} 只可买
            <template v-if="summary.allocatable_count != null && summary.allocatable_count < summary.buy_count">
              （其中分得出钱 {{ summary.allocatable_count }} 只）
            </template>
            <template v-if="summary.regime_blocked_count > 0">
              · {{ summary.regime }}档再拦 {{ summary.regime_blocked_count }} 只
              <em v-if="summary.buyable_in_regime_count != null">（真能买 {{ summary.buyable_in_regime_count }} 只）</em>
            </template>
          </small>
        </div>
        <div class="summary-item">
          <label>买入后剩余</label>
          <strong>{{ fmtMoney(summary.remaining_cash) }}</strong>
          <small v-if="summary.deploy_budget">本轮预算 {{ fmtMoney(summary.deploy_budget) }} · 已用 {{ summary.budget_used_pct?.toFixed(1) }}%</small>
        </div>
        <div class="summary-item">
          <label>资金使用率（对可用资金）</label>
          <strong class="usage-pct" :class="usageLevel">{{ summary.usage_pct?.toFixed(1) }}%</strong>
          <div class="usage-bar"><span :style="{width: `${Math.min(summary.usage_pct || 0, 100)}%`}"></span></div>
        </div>
      </div>
      <div v-if="currentCash != null" class="snapshot-note">
        当前可用资金 <strong>{{ fmtMoney(currentCash) }}</strong>
        <span v-if="currentCashAt" class="num">（读取于 {{ currentCashAt }}）</span>
        —— 与选股时点的快照不同属正常：历史建议按生成时资金解释，不做实时改写
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        {{ selectedHistoryId ? '历史选股结果' : '最新选股结果' }}
        <span class="num" style="color:var(--qt-accent)">{{ candidates.length }} 只</span>
        <span v-if="analysisType === 'multi_round'" class="tag tag-pass">多轮综合</span>
        <span v-if="screenedAt" class="screened-time">{{ screenedAt }}</span>
        <button v-if="selectedHistoryId" class="btn-link" style="margin-left:auto" @click="backToLatest">返回最新</button>
      </div>

      <div v-if="gateNotice.length" class="gate-notice">
        <span v-for="(n, i) in gateNotice" :key="i" class="gate-chip" :class="n.level">{{ n.text }}</span>
      </div>

      <div v-if="running || deepRunning" style="padding:48px;text-align:center;color:var(--qt-accent);font-family:var(--qt-font-num);letter-spacing:2px">
        <div style="font-size:28px;animation:pulse 1s infinite">◈</div>
        <div style="margin-top:12px;font-size:var(--qt-fs-xs)">{{ deepRunning ? '正在多轮选股并做深度对比...' : '正在扫描全市场...' }}</div>
      </div>

      <div class="table-wrap" v-else-if="candidates.length">
      <table class="data-table" ref="tableEl">
        <thead>
          <tr>
            <th class="hide-sm">#</th>
            <th data-tip="股票代码">代码</th>
            <th data-tip="股票名称">名称</th>
            <th class="hide-sm" data-tip="最新成交价格（元）">现价</th>
            <th class="hide-sm" data-tip="当日涨跌幅百分比">涨跌幅</th>
            <th class="hide-sm hide-lg" data-tip="成交额（元），反映市场活跃度">成交额</th>
            <th class="hide-sm hide-md hide-lg" data-tip="量比 = 当日成交量 / 近5日平均成交量，大于1表示放量">量比</th>
            <th data-tip="本轮预算 = 可用资金×动用比例；单标总持仓上限 = 账户总资产×单标最大仓位（2026-09 口径）">建议买入</th>
            <th class="hide-sm hide-md hide-lg" data-tip="市盈率（动态），反映估值水平。越低相对越便宜，但需结合行业判断">市盈率</th>
            <th class="hide-sm hide-md hide-lg" data-tip="市净率，股价与每股净资产的比值。越低越接近净资产价值">市净率</th>
            <th class="hide-sm hide-md hide-lg" data-tip="总市值（元），反映公司规模">总市值</th>
          </tr>
        </thead>
        <tbody>
          <template v-for="(c, i) in candidates" :key="c.code">
            <tr class="screen-row" :class="{ active: expandedCode === c.code }" @click="toggle(c.code)"
                tabindex="0" role="button" :aria-expanded="expandedCode === c.code"
                @keydown.enter.prevent="toggle(c.code)" @keydown.space.prevent="toggle(c.code)">
              <td class="num hide-sm" style="color:var(--qt-text-2)">{{ String(i+1).padStart(2,'0') }}</td>
              <td class="num amber">{{ c.code }}<span v-if="rowFlag(c)" class="row-flag" :class="rowFlag(c).level">{{ rowFlag(c).text }}</span></td>
              <td>{{ c.name }}</td>
              <td class="num hide-sm">{{ fmtPrice(c.price, digitsOf(c.code)) }}</td>
              <td class="num hide-sm" :class="c.pct_chg > 0 ? 'profit' : c.pct_chg < 0 ? 'loss' : 'neutral'">
                {{ c.pct_chg != null ? fmtSignedPct(c.pct_chg / 100) : '-' }}
              </td>
              <td class="num hide-sm hide-lg" data-tip="单位：万元">{{ c.amount != null ? (c.amount/10000).toFixed(0)+'万' : '-' }}</td>
              <td class="num hide-sm hide-md hide-lg" :class="c.vol_ratio >= 2 ? 'profit' : ''" :data-tip="volRatioSkipped ? '本次行情源未提供量比，该门槛未生效' : ''">{{ volRatioSkipped ? '未提供' : (c.vol_ratio?.toFixed(2) ?? '-') }}</td>
              <td class="num recommend" :class="{ disabled: !c.can_buy }">
                <div>{{ c.recommend_amount ? fmtMoney(c.recommend_amount) : '暂不买' }}</div>
                <small>{{ c.recommend_quantity ? `${c.recommend_quantity} 股/份` : minLotText(c) }}</small>
              </td>
              <td class="num hide-sm hide-md hide-lg" :data-tip="peHint(c.pe)">{{ c.pe?.toFixed(1) ?? '-' }}</td>
              <td class="num hide-sm hide-md hide-lg">{{ c.pb?.toFixed(2) ?? '-' }}</td>
              <td class="num hide-sm hide-md hide-lg" style="color:var(--qt-text-2)">{{ c.total_mv != null ? (c.total_mv/1e8).toFixed(1)+'亿' : '-' }}</td>
            </tr>
            <tr v-if="expandedCode === c.code" class="detail-row">
              <td colspan="11">
                <div class="detail-panel">
                  <div class="detail-main">
                    <div class="detail-title">
                      <span class="amber">{{ c.code }}</span>
                      <span>{{ c.name }}</span>
                      <span class="m-only num">{{ fmtPrice(c.price, digitsOf(c.code)) }} · {{ c.pct_chg != null ? fmtSignedPct(c.pct_chg / 100) : '-' }}</span>
                      <span class="tag tag-hold">{{ typeLabel(c.instrument_type) }}</span>
                      <span v-if="c.qbot_evaluable === false" class="tag tag-block" data-tip="K 线不足，本期未做完整复核；分数按中性处理，不参与推荐">数据不足<span v-if="dataGapLabel(c)">（{{ dataGapLabel(c) }}）</span></span>
                      <span class="detail-hint">↑ / ↓ 切换候选 · Esc 收起</span>
                    </div>
                    <p class="reason">{{ c.recommend_reason || '暂无推荐理由' }}</p>
                    <div v-if="c.multi_round" class="multi-round-box">
                      <div class="section-title">多轮稳定性</div>
                      <div class="multi-round-grid">
                        <div><label>出现次数</label><strong>{{ c.multi_round.appear_count }}/{{ c.multi_round.valid_rounds }}</strong></div>
                        <div><label>平均排名</label><strong>{{ c.multi_round.avg_rank }}</strong></div>
                        <div><label>稳定分</label><strong>{{ scorePct(c.multi_round.stability_score) }}</strong></div>
                        <div><label>最终判断</label><strong>{{ c.multi_round.ai_decision || c.multi_round.decision }}</strong></div>
                      </div>
                      <p>{{ c.multi_round.reason }}</p>
                      <p v-if="c.multi_round.ai_reason" class="ai-candidate-review">AI复核：{{ c.multi_round.ai_reason }}</p>
                    </div>
                    <div v-if="c.detail?.score_reason" class="factor-summary">{{ c.detail.score_reason }}</div>
                    <div class="metric-grid">
                      <div class="metric">
                        <label>生成时可用资金</label>
                        <strong>{{ fmtMoney(c.available_cash) }}</strong>
                      </div>
                      <div class="metric">
                        <label>建议金额（本轮预算内）</label>
                        <strong>{{ fmtMoney(c.recommend_amount || 0) }}</strong>
                      </div>
                      <div class="metric">
                        <label>建议数量</label>
                        <strong>{{ c.recommend_quantity || 0 }}</strong>
                      </div>
                      <div class="metric">
                        <label>占总资产</label>
                        <strong>{{ fmtPct((c.recommend_weight_pct ?? 0) / 100, 2) }}</strong>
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
      </div>

      <div v-else class="empty-state">
        <div class="empty-icon">◈</div>
        暂无选股结果，点击「立即选股」开始扫描
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted, nextTick, watch } from 'vue'
import { api } from '../api'
import { useModeStore } from '../stores/mode'
import { digitsOf, fmtMoney, fmtPct, fmtPrice, fmtSignedPct } from '../utils/format'
import { isStale, daysOld, snapshotTs } from '../utils/time.js'
import { errBrief } from '../utils/errors.js'

const candidates = ref([])
const summary    = ref({})
const currentCash = ref(null)
const currentCashAt = ref('')
const screenedAt = ref('')
const screenedAtRaw = ref('')
const running    = ref(false)
const deepRunning = ref(false)
const modeStore  = useModeStore()
const expandedCode = ref('')
const tableEl = ref(null)          // 候选表，用来找当前展开行做 scrollIntoView
const analysisType = ref('single')
const rounds = ref(null)
const validRounds = ref(null)
const comparison = ref(null)
const latestDoc  = ref({})
// 主结果拉取失败的原因。「结果较旧」只说明数据老，请求挂了是另一回事，
// 单独留一句，且优先级更高——否则接口 500 会被显示成「N 天前生成」。
const resultErr  = ref('')

// ── 门槛透明：哪些门槛真的跑了、哪些因为数据缺失没跑 ──────────
const buyLine = computed(() => Number(latestDoc.value.buy_line ?? 0.6))
const minCoverage = computed(() => Number(latestDoc.value.min_factor_coverage ?? 0.6))
const skippedGates = computed(() => (latestDoc.value.conditions?.skipped_gates) || [])
const volRatioSkipped = computed(() => skippedGates.value.some(g => String(g.gate || '').includes('量比')))

const gateNotice = computed(() => {
  const out = []
  const above = latestDoc.value.above_buy_line
  const total = latestDoc.value.total
  if (above != null && total != null) {
    out.push({
      level: above === 0 ? 'warn' : 'ok',
      text: above === 0
        ? `技术分没有一只越过买入线 ${buyLine.value.toFixed(2)}——本轮全部只能观察`
        : `技术分越过买入线 ${buyLine.value.toFixed(2)}：${above}/${total} 只`
    })
  }
  if (latestDoc.value.blocked_by_coverage > 0) {
    out.push({
      level: 'warn',
      text: `${latestDoc.value.blocked_by_coverage} 只因子覆盖不足 ${(minCoverage.value * 100).toFixed(0)}%，不计入可买`
    })
  }
  // 分得出钱 ≠ 能买：两者不一致时必须说清楚，否则「N 只可买」会被读成「有 N 个机会」
  const alloc = summary.value.allocatable_count
  const buy = summary.value.buy_count
  if (alloc != null && buy != null && alloc > 0 && buy === 0) {
    out.push({
      level: 'warn',
      text: `分得出资金的候选有 ${alloc} 只，但没有一只同时越过买入线且覆盖达标——今天不该下单`
    })
  }
  for (const g of skippedGates.value) {
    out.push({ level: 'warn', text: `门槛未生效：${g.gate} —— ${g.reason}` })
  }
  return out
})

// 单行标记：低于买入线 / 覆盖不足 / 缺技术分
// 以服务端算好的 buyable 为准（它同时看了买入线与因子覆盖），
// 前端只在字段缺失时才自己推算，避免两处口径漂移。
function rowFlag(c) {
  const tech = c.qbot_strategy_score
  const cov = c.detail?.qbot_factor_coverage ?? c.qbot_factor_coverage
  const covLow = cov != null && Number.isFinite(Number(cov)) && Number(cov) < minCoverage.value
  const techLow = tech != null && Number.isFinite(Number(tech)) && Number(tech) < buyLine.value
  if (c.buyable === true) return null
  if (c.buyable === false) {
    if (covLow) return { text: `覆盖${(Number(cov) * 100).toFixed(0)}%`, level: 'bad' }
    if (techLow) return { text: `低于买入线${Number(tech).toFixed(2)}`, level: 'warn' }
    if (tech == null || !Number.isFinite(Number(tech))) return { text: '缺技术分', level: 'warn' }
    return { text: '不可买', level: 'warn' }
  }
  if (covLow) return { text: `覆盖${(Number(cov) * 100).toFixed(0)}%`, level: 'bad' }
  if (techLow) return { text: '低于买入线', level: 'warn' }
  return null
}

// ── 历史相关 ────────────────────────────────
const showHistory = ref(false)
const historyList = ref([])
// 历史列表拉取失败的原因。空列表本身分不清「没跑过」和「请求挂了」，这里单独留一句。
const histErr = ref('')
const selectedHistoryId = ref('')

const selectedHistory = computed(() => {
  return historyList.value.find(h => h.id === selectedHistoryId.value) || null
})

// 「结果较旧」：模拟盘自动分析关掉后，最新结果会一直停在上一次生成日，
// 页面看起来像坏了。以当前展示文档的时间为准，超过 2 天才提示；
// 时间缺失或解析不了就当作不知道，不提示。
const resultStale = computed(() => {
  const raw = latestDoc.value.screened_at || (historyList.value[0] && historyList.value[0].screened_at)
  if (!raw || !isStale(raw)) return ''
  // 解析与「几天前」都走 utils/time.js：isStale 已保证 snapshotTs(raw) 可解析，
  // 这里的 Date 只用于按本地时区渲染 MM-DD HH:mm，不再参与天数计算。
  const d = new Date(snapshotTs(raw))
  const pad = n => String(n).padStart(2, '0')
  const when = `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
  const why = modeStore.mode === 'real'
    ? '盘前任务未更新，去任务中心查看'
    : '模拟盘自动分析当前为「仅手动触发」'
  return `本次结果生成于 ${when}（${daysOld(raw)} 天前）· ${why}`
})

const usageLevel = computed(() => {
  const p = summary.value.usage_pct || 0
  if (p >= 70) return 'high'
  if (p >= 40) return 'mid'
  return 'low'
})

// 「分配合计」里有未过买入线的、也有防御档注定拦下的，两者差得远时
// 大字应该显示真能下手的钱，而不是把小字藏在下面（10-27 是 4159 对 1870）。
const hasRealTarget = computed(() => {
  const s = summary.value
  return s.total_recommend_amount_in_regime != null
    && s.total_recommend_amount != null
    && Math.abs(+s.total_recommend_amount_in_regime - +s.total_recommend_amount) > 0.01
})
const primaryAmount = computed(() => hasRealTarget.value
  ? summary.value.total_recommend_amount_in_regime
  : summary.value.total_recommend_amount)

const customWeightCount = ref(0)

onMounted(() => {
  load()
  // 键盘导航只在本页挂载期间生效：onUnmounted 里就摘掉，不泄漏到其它路由
  window.addEventListener('keydown', onKeydown)
  api.getSettings().then(res => {
    const w = res.data?.screening?.factor_weights || {}
    customWeightCount.value = Object.values(w).filter(v => v > 0).length
  }).catch(() => {})
})
onUnmounted(() => {
  window.removeEventListener('keydown', onKeydown)
})
watch(() => modeStore.mode, () => { selectedHistoryId.value = ''; load() })

async function load() {
  try {
    const res = await api.getScreening(modeStore.mode)
    _applyResult(res.data)
    resultErr.value = ''
  } catch (e) {
    // 失败时不动已展示的旧结果：latestDoc / candidates 原样留着，
    // 只在顶部点明「这次请求挂了」，可点重试。
    resultErr.value = '选股结果加载失败：' + errBrief(e)
  }
}

function _applyResult(data) {
  if (!data) data = {}
  latestDoc.value = Array.isArray(data) ? {} : (data || {})
  if (Array.isArray(data)) {
    candidates.value = data
    summary.value = {}
    currentCash.value = null
    currentCashAt.value = ''
    screenedAt.value = ''
    screenedAtRaw.value = ''
    analysisType.value = 'single'
    rounds.value = null
    validRounds.value = null
    comparison.value = null
  } else {
    candidates.value = data.candidates || []
    summary.value = data.summary || {}
    currentCash.value = data.current_cash ?? null
    currentCashAt.value = data.current_cash_at || ''
    screenedAtRaw.value = data.screened_at || ''
    screenedAt.value = data.screened_at ? formatTime(data.screened_at) : ''
    analysisType.value = data.analysis_type || 'single'
    rounds.value = data.rounds || null
    validRounds.value = data.valid_rounds || null
    comparison.value = data.comparison || null
  }
  expandedCode.value = candidates.value[0]?.code || ''
  // 有结果真正落到页面上就说明这次请求通了：历史加载、深度轮询成功也走这里，
  // 免得主结果刚失败过、随后成功刷新了却还挂着「加载失败」。
  resultErr.value = ''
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

async function runDeepScreen() {
  deepRunning.value = true
  selectedHistoryId.value = ''
  showHistory.value = false
  const previousTime = screenedAtRaw.value
  try {
    await api.screenDeep(modeStore.mode)
    await waitForDeepResult(previousTime)
  } finally {
    deepRunning.value = false
  }
}

async function waitForDeepResult(previousTime) {
  for (let i = 0; i < 120; i++) {
    await new Promise(r => setTimeout(r, 5000))
    const res = await api.getScreening(modeStore.mode)
    const data = res.data || {}
    const nextTime = data.screened_at || ''
    if (data.analysis_type === 'multi_round' && nextTime !== previousTime) {
      _applyResult(data)
      return
    }
  }
  await load()
}

async function toggleHistory() {
  showHistory.value = !showHistory.value
  if (showHistory.value) {
    await loadHistoryList()
  }
}

async function loadHistoryList() {
  try {
    const res = await api.getScreeningHistory(modeStore.mode)
    historyList.value = res.data || []
    histErr.value = ''
  } catch (e) {
    historyList.value = []
    histErr.value = errBrief(e)
  }
}

async function selectHistory(e) {
  const id = e.target.value
  if (!id) {
    backToLatest()
    return
  }
  await loadHistory(id)
}

async function loadHistory(id) {
  try {
    const res = await api.getScreeningById(id)
    _applyResult(res.data)
    selectedHistoryId.value = id
    showHistory.value = false
  } catch (e) {
    // 静默失败会让页面停在旧结果上、看着像「点了没反应」：复用主结果的红条点名这次请求挂了
    resultErr.value = '历史结果加载失败：' + errBrief(e)
  }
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

// ── 键盘导航：有展开候选时 ↑/↓ 换一只（按 candidates 顺序，到边界停住不循环），Esc 收起 ──
function isTypingTarget(el) {
  return !!(el && typeof el.closest === 'function' && el.closest('input, select, textarea, [contenteditable]'))
}

function activeRowEl() {
  return tableEl.value ? tableEl.value.querySelector('.screen-row.active') : null
}

function onKeydown(e) {
  // 没展开候选时这个页面不接受方向键，保持原有滚动行为
  if (!expandedCode.value) return
  // Ctrl/⌘/Alt 组合键留给浏览器
  if (e.metaKey || e.ctrlKey || e.altKey) return
  // 输入框、下拉、可编辑区域里的按键不抢
  if (isTypingTarget(e.target)) return

  if (e.key === 'Escape') {
    expandedCode.value = ''
    return
  }

  const step = e.key === 'ArrowDown' ? 1 : e.key === 'ArrowUp' ? -1 : 0
  if (!step) return
  const list = candidates.value || []
  const i = list.findIndex(c => c.code === expandedCode.value)
  if (i === -1) return
  const next = i + step
  // 边界（第一只再↑ / 最后一只再↓）停住：按键照样吃掉，免得整页跟着滚
  e.preventDefault()
  if (next < 0 || next >= list.length) return
  expandedCode.value = list[next].code
  // 等展开行渲染完再滚，只滚到「能看见」为止，不把页面顶走
  nextTick(() => {
    const row = activeRowEl()
    if (!row) return
    // 焦点跟着走：行本身可聚焦（tabindex=0），这里不抢滚动，紧接着用 scrollIntoView 统一保证可见
    row.focus({ preventScroll: true })
    row.scrollIntoView({ block: 'nearest' })
  })
}

function minLotText(c) {
  const minAmount = c.detail?.min_lot_amount
  return minAmount ? `一手约 ${fmtMoney(minAmount)}` : '-'
}

function typeLabel(t) {
  if (t === 'etf_broad') return '宽基ETF'
  if (t === 'etf_strategy') return '策略ETF'
  if (t === 'etf_sector') return '行业ETF'
  if (t === 'stock') return '股票'
  return t || '标的'
}

// 数据不足标签的括注：仅在 qbot_evaluable === false 时调用；
// data_gap 只认「非空字符串且不是 nan」，null/空串/"nan" 都不括注
function dataGapLabel(c) {
  if (c.qbot_evaluable !== false) return ''
  const gap = typeof c.data_gap === 'string' ? c.data_gap.trim() : ''
  return gap && gap.toLowerCase() !== 'nan' ? gap : ''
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

function codeList(items) {
  return items?.length ? items.join('、') : '-'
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
/* 评分权重来源徽章 */
.weight-badge { margin-left:auto;padding:3px 10px;border-radius:5px;border:1px solid var(--qt-line);font-size:var(--qt-fs-xs);color:var(--qt-text-2);text-decoration:none;transition:all .15s;font-family:var(--qt-font-num); }
.weight-badge:hover { border-color:var(--qt-accent);color:var(--qt-accent); }
.weight-badge.custom { color:var(--qt-accent);border-color:var(--qt-accent-border-strong);background:var(--qt-accent-bg-strong); }

/* ── 资金汇总卡片 ─────────────────────────────────── */
.summary-card { margin-bottom:16px;padding:18px 22px; }
.snapshot-note { margin-top:10px;padding:8px 12px;border-radius:var(--qt-radius-sm);background:var(--qt-ok-bg-soft);border:1px solid var(--qt-ok-border);font-size:var(--qt-fs-2xs);color:var(--qt-text-2);line-height:1.7; }
.snapshot-note strong { color:var(--qt-ok);font-family:var(--qt-font-num); }
.comparison-card { margin-bottom:16px; }
.comparison-body { padding:16px 20px; }
.comparison-conclusion { margin:0 0 14px;color:var(--qt-text-1);font-size:var(--qt-fs-sm);line-height:1.7; }
.ai-review-strip { display:flex;flex-wrap:wrap;gap:10px;margin-bottom:12px;color:var(--qt-accent);font-size:var(--qt-fs-xs);line-height:1.6; }
.ai-review-strip span { border:1px solid var(--qt-accent-border-soft);border-radius:var(--qt-radius-sm);padding:7px 10px;background:var(--qt-accent-bg); }
.comparison-groups { display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:var(--qt-space-3); }
.comparison-group { border:1px solid var(--qt-line);border-radius:var(--qt-radius-sm);padding:10px 12px;background:var(--qt-surface); }
.comparison-group label { display:block;color:var(--qt-text-2);font-size:var(--qt-fs-2xs);margin-bottom:6px; }
.comparison-group strong { color:var(--qt-accent);font-family:var(--qt-font-num);font-size:var(--qt-fs-xs);line-height:1.5;word-break:break-all; }
.risk-list { margin-top:12px;display:flex;flex-direction:column;gap:6px; }
.risk-list label { color:var(--qt-text-2);font-size:var(--qt-fs-2xs); }
.risk-list span { color:var(--qt-text-1);font-size:var(--qt-fs-xs);line-height:1.5; }
.summary-grid { display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:var(--qt-space-4); }
.summary-item { display:flex;flex-direction:column;gap:var(--qt-space-1); }
.summary-item label { font-size:var(--qt-fs-2xs);color:var(--qt-text-2);letter-spacing:0.5px; }
.summary-item strong { font-family:var(--qt-font-ui);font-size:19px;font-weight:650;letter-spacing:-.02em;font-variant-numeric:tabular-nums;color:var(--qt-text-1); }
.summary-item small { font-size:var(--qt-fs-2xs);color:var(--qt-text-2); }
.summary-item.highlight strong { color:var(--qt-accent); }
.usage-pct { font-size:22px !important; font-family:var(--qt-font-ui) !important; font-weight:650; letter-spacing:-.02em; }
/* 资金用得多不是「危险」，只是需要人看一眼；用琥珀提示，红色留给真失败 */
.usage-pct.low  { color:var(--qt-text-1) !important; }
.usage-pct.mid  { color:var(--qt-accent) !important; }
.usage-pct.high { color:var(--qt-warn) !important; }
.usage-bar { height:4px;border-radius:2px;background:var(--qt-surface-3);overflow:hidden;margin-top:4px; }
.usage-bar span { display:block;height:100%;border-radius:2px;background:var(--qt-accent);transition:width .4s ease; }
.screened-time { margin-left:auto;font-size:var(--qt-fs-2xs);color:var(--qt-text-2);font-family:var(--qt-font-num); }
/* 结果较旧提示：琥珀底色提醒「该看一眼」，不用红色——这不是失败 */
.result-stale { display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin: 0 0 12px; padding: 8px 12px; border-radius: 10px; background: color-mix(in srgb, var(--qt-warn) 10%, transparent); border: 1px solid color-mix(in srgb, var(--qt-warn) 28%, transparent); color: var(--qt-text-2); font-size: var(--qt-fs-xs); }
.result-stale a { color: var(--qt-accent); }
/* 主结果加载失败：同一套条状提示，换成 --qt-up（项目里错误态一贯用这个色）。
   它和「结果较旧」互斥，前者优先，模板里由 v-if / v-else-if 保证只出现一条。 */
.result-fail { color:var(--qt-up); border-color:color-mix(in srgb, var(--qt-up) 40%, transparent); background: color-mix(in srgb, var(--qt-up) 8%, transparent); }
.rf-msg { opacity:.8; min-width:0; overflow-wrap:anywhere; }
.link-btn { background:none;border:none;color:inherit;text-decoration:underline;cursor:pointer;font-size:inherit;font-family:inherit; }
.btn-dim { background:var(--qt-surface-2);color:var(--qt-text-2);border-color:var(--qt-line); }
.btn-dim:hover { color:var(--qt-text-1);border-color:var(--qt-accent); }
.btn-link { background:none;border:none;color:var(--qt-accent);cursor:pointer;font-size:var(--qt-fs-xs);padding:2px 6px;text-decoration:underline; }
.btn-link:hover { color:var(--qt-text-1); }
.history-picker { margin-bottom:16px; }
/* 历史列表请求失败：不占位（v-if），点一下重试；标题行是大写+字距，这里显式挡掉 */
.hist-err { margin-left:8px;margin-right:auto;color:var(--qt-warn);background:transparent;border:1px solid var(--qt-warn);border-radius:999px;padding:2px 10px;font-size:12px;cursor:pointer;letter-spacing:0;text-transform:none;font-family:var(--qt-font-ui);white-space:nowrap; }
.history-picker-body { display:grid;grid-template-columns:minmax(220px,320px) 1fr;gap:var(--qt-space-3) 16px;align-items:center;padding:16px 20px; }
.history-label { color:var(--qt-text-2);font-size:var(--qt-fs-xs); }
.history-select { width:100%;height:34px;border:1px solid var(--qt-line);border-radius:var(--qt-radius-sm);background:var(--qt-surface);color:var(--qt-text-1);padding:0 10px;font-family:var(--qt-font-num);outline:none; }
.history-select:focus { border-color:var(--qt-accent); }
.history-select option { background:var(--qt-bg-elev);color:var(--qt-text-1); }
.history-meta { grid-column:1 / -1;display:flex;flex-wrap:wrap;gap:var(--qt-space-4);color:var(--qt-text-2);font-size:var(--qt-fs-xs); }
.history-meta span { color:var(--qt-text-2); }
@media (max-width:900px) { .summary-grid { grid-template-columns:repeat(2,minmax(0,1fr)); } }

.screen-row { cursor:pointer; transition:background .15s ease; }
.screen-row:hover,
.screen-row.active { background:var(--qt-accent-bg); }
/* 键盘聚焦必须看得见：行可 tabindex 聚焦，光有 aria 不够 */
.screen-row:focus { outline:none; }
.screen-row:focus-visible { outline:2px solid var(--qt-accent); outline-offset:-2px; background:var(--qt-accent-bg); }
.recommend { min-width:112px; }
.recommend small { display:block;margin-top:2px;color:var(--qt-text-2);font-size:var(--qt-fs-2xs); }
.recommend.disabled { color:var(--qt-text-2); }
.detail-row td { padding:0;border-top:none;background:var(--qt-surface-weak); }
.detail-panel { display:grid;grid-template-columns:minmax(0,1.35fr) minmax(260px,.65fr);gap:18px;padding:18px 20px;border-top:1px solid var(--qt-line);border-bottom:1px solid var(--qt-line); }
.detail-title { display:flex;align-items:center;gap:10px;font-weight:700;margin-bottom:10px; }
/* 手机上表格隐藏了现价/涨跌幅列，改在详情标题里给 */
.m-only { display:none;color:var(--qt-text-2);font-weight:400;font-size:var(--qt-fs-xs); }
/* 键盘提示：放在详情标题行里，跟着 .detail-title 一起换行。
   不用 nowrap（390 宽会把面板撑出横向滚动），min-width:0 让它能被 flex 压缩。 */
.detail-hint { min-width:0;color:var(--qt-text-3);font-size:11px;font-weight:400;letter-spacing:0;line-height:1.5;white-space:normal; }
.reason { margin:0 0 14px;color:var(--qt-text-1);line-height:1.7;font-size:var(--qt-fs-sm); }
.factor-summary { margin:-4px 0 14px;color:var(--qt-accent);font-size:var(--qt-fs-xs);line-height:1.6; }
.metric-grid { display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px; }
.metric { border:1px solid var(--qt-line);border-radius:var(--qt-radius-sm);padding:10px 12px;background:var(--qt-surface); }
.metric label { display:block;font-size:var(--qt-fs-2xs);color:var(--qt-text-2);margin-bottom:6px; }
.metric strong { font-family:var(--qt-font-num);font-size:var(--qt-fs-num); }
.factor-grid { display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin-top:12px; }
.factor-item { border:1px solid var(--qt-line);border-radius:var(--qt-radius-sm);padding:9px 10px;background:var(--qt-surface-weak); }
.factor-item > div:first-child { display:flex;align-items:center;justify-content:space-between;gap:var(--qt-space-2);margin-bottom:7px; }
.factor-item label { color:var(--qt-text-2);font-size:var(--qt-fs-2xs); }
.factor-item strong { font-family:var(--qt-font-num);font-size:var(--qt-fs-xs); }
.factor-bar { height:3px;border-radius:2px;background:var(--qt-surface-3);overflow:hidden; }
.factor-bar span { display:block;height:100%;border-radius:2px;background:var(--qt-accent); }
.strategy-box { margin-top:12px;border:1px solid var(--qt-line);border-radius:var(--qt-radius-sm);padding:12px 14px;background:var(--qt-surface); }
.multi-round-box { margin:0 0 12px;border:1px solid var(--qt-accent-border);border-radius:var(--qt-radius-sm);padding:12px 14px;background:var(--qt-accent-bg); }
.multi-round-grid { display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:var(--qt-space-2);margin-bottom:8px; }
.multi-round-grid div { border:1px solid var(--qt-line);border-radius:var(--qt-radius-sm);padding:8px 10px;background:var(--qt-surface-weak); }
.multi-round-grid label { display:block;color:var(--qt-text-2);font-size:var(--qt-fs-2xs);margin-bottom:5px; }
.multi-round-grid strong { color:var(--qt-text-1);font-family:var(--qt-font-num);font-size:var(--qt-fs-sm); }
.multi-round-box p { margin:0;color:var(--qt-text-1);font-size:var(--qt-fs-xs);line-height:1.6; }
.multi-round-box .ai-candidate-review { margin-top:6px;color:var(--qt-accent); }
.section-title { margin-bottom:8px;color:var(--qt-text-2);font-size:var(--qt-fs-2xs);font-family:var(--qt-font-num);letter-spacing:1px;text-transform:uppercase; }
.strategy-summary { display:flex;align-items:center;gap:10px;margin-bottom:10px;font-size:var(--qt-fs-sm);line-height:1.6; }
.strategy-summary strong { color:var(--qt-accent);font-family:var(--qt-font-num);font-size:18px; }
.strategy-tags { display:flex;flex-wrap:wrap;gap:6px; }
/* 详情面板内的标签不参与 flex 压缩：全局 .tag 是 inline-flex 但没设 flex-shrink，
   .strategy-tags 放不下时会把 .tag 压到 65~70px，而文字仍占 100~134px，溢出胶囊底色。
   scoped 编译后为 .detail-panel .tag[data-v-x]（0,3,0），稳过全局 .tag（0,1,0）。 */
.detail-panel .tag { flex:0 0 auto; }
.detail-side { border-left:1px solid var(--qt-line);padding-left:18px;display:flex;flex-direction:column;gap:var(--qt-space-2); }
.detail-line { display:flex;justify-content:space-between;gap:var(--qt-space-4);font-size:var(--qt-fs-xs);color:var(--qt-text-2); }
.detail-line b { color:var(--qt-text-1);font-weight:600;text-align:right; }
.risk-note { margin-top:4px;padding:10px;border-radius:var(--qt-radius-sm);background:var(--qt-danger-bg);color:var(--qt-text-1);font-size:var(--qt-fs-xs);line-height:1.6; }
.money-rule { color:var(--qt-text-2);font-size:var(--qt-fs-2xs);line-height:1.5; }
.news-box { margin-top:12px;border:1px solid var(--qt-line);border-radius:var(--qt-radius-sm);padding:12px 14px;background:var(--qt-surface); }
.news-header { display:flex;align-items:center;gap:10px;margin-bottom:10px; }
.news-score-badge { display:flex;align-items:center;gap:6px; }
.news-score-badge strong { color:var(--qt-accent);font-family:var(--qt-font-num);font-size:18px; }
.news-label { color:var(--qt-text-2);font-size:var(--qt-fs-2xs); }
.news-risk { background:var(--qt-danger-bg-strong) !important;color:var(--qt-danger) !important;border-color:var(--qt-danger-border) !important; }
.news-summary { font-size:var(--qt-fs-xs);line-height:1.6;margin-bottom:6px; }
.news-summary.keyword { color:var(--qt-text-1); }
.news-summary.llm { color:var(--qt-accent);font-style:italic; }
.news-headlines { margin-top:8px;display:flex;flex-direction:column;gap:3px; }
.headline-item { display:flex;gap:var(--qt-space-2);font-size:var(--qt-fs-2xs);line-height:1.5; }
.headline-time { color:var(--qt-text-2);font-family:var(--qt-font-num);white-space:nowrap;min-width:72px; }
.headline-title { color:var(--qt-text-1);overflow:hidden;text-overflow:ellipsis;white-space:nowrap; }
@media (max-width:900px) {
  .detail-panel { grid-template-columns:1fr; display:block; padding:var(--qt-space-3); }
  .detail-side { border-left:0;border-top:1px solid var(--qt-line);padding-left:0;padding-top:14px; }
  .metric-grid { grid-template-columns:repeat(2,minmax(0,1fr)); }
  .factor-grid { grid-template-columns:1fr; }
  .comparison-groups,
  .multi-round-grid { grid-template-columns:1fr; }
  /* 全局 .data-table 在 ≤1000 是 nowrap，会把展开行里的长句子撑成一千多像素宽，
     连带整张表超出卡片（768 实测表宽 1150 / 容器 658）。详情行自己换行，胶囊保持 nowrap。 */
  .detail-row > td { white-space:normal; }
  .detail-panel { white-space:normal; }
  .detail-panel .tag { white-space:nowrap; }
}
/* 手机上展开行不再把整张表撑宽：列宽只按表头算，详情在窄列里自己换行 */
@media (max-width:640px) {
  /* 标题 + 失败胶囊 + 返回最新 在 320px 上放不下一行，允许换行，别横向撑宽 */
  .history-picker .card-header { flex-wrap:wrap; gap:6px 8px; }
  .m-only { display:inline; }
  .recommend { min-width:0; }
  /* 两列指标卡在 320px 屏上撑出表格宽度，单列排 */
  .metric-grid { grid-template-columns:1fr !important; }
  .detail-panel { padding:10px; }
  /* 名称列限宽，长名字省略号，否则它一项就能把表顶出屏 */
  .data-table th:nth-child(2), .data-table td:nth-child(2) { max-width:96px; overflow:hidden; text-overflow:ellipsis; }
  .detail-row > td { white-space:normal; }
  .detail-panel, .detail-panel * { min-width:0; max-width:100%; box-sizing:border-box; }
  /* 标签是 nowrap 胶囊，窄屏靠 max-width 收窄：再配合 .detail-panel .tag 的
     flex:0 0 auto，盒子不再被压到文字宽度以下，放不下就换行，不会内部溢出 */
  .strategy-tags { gap:5px; }
  .strategy-tags .tag { white-space:normal; overflow-wrap:anywhere; max-width:100%; }
  .detail-title { flex-wrap:wrap; }
  .news-headlines, .headline-item { min-width:0; }
  .headline-title { white-space:normal; }
}
.gate-notice { display:flex; flex-wrap:wrap; gap:var(--qt-space-2); padding:10px 14px 0; }
.gate-chip { font-size:var(--qt-fs-2xs); padding:3px 8px; border-radius:var(--qt-radius-2xs); font-family:var(--qt-font-num);
             border:1px solid var(--qt-line); color:var(--qt-text-2); }
.gate-chip.ok   { border-color:var(--qt-ok); color:var(--qt-ok); }
.gate-chip.warn { border-color:var(--qt-accent); color:var(--qt-accent); }
.row-flag { margin-left:6px; font-size:10px; padding:1px 5px; border-radius:2px;
            border:1px solid var(--qt-accent); color:var(--qt-accent); }
.row-flag.bad { border-color:var(--qt-danger); color:var(--qt-danger); }
</style>
