<template>
  <div>
    <div class="page-header">
      <div>
        <div class="page-title">统计<span class="page-kicker">STATISTICS</span></div>
        <div class="page-subtitle">{{ isReal ? '实盘每日盈亏统计（MySQL 账户）' : '模拟账户每日盈亏统计（内部 SQLite 台账）' }}</div>
      </div>
      <div style="display:flex;gap:8px;align-items:center">
        <select class="range-select" v-model.number="days" @change="load">
          <option :value="30">近 30 天</option>
          <option :value="60">近 60 天</option>
          <option :value="90">近 90 天</option>
          <option :value="180">近 180 天</option>
          <option :value="365">近 1 年</option>
        </select>
        <button class="btn btn-ghost" @click="load" :disabled="refreshing">{{ refreshing ? '↻ 刷新中...' : '↻ 刷新' }}</button>
      </div>
    </div>

    <!-- 汇总卡片 -->
    <div class="card summary-card" v-if="summary.total_investment">
      <div class="summary-grid">
        <div class="summary-item">
          <label>{{ isReal ? '总投入' : '初始资金' }}</label>
          <strong>{{ fmt(summary.total_investment) }}</strong>
        </div>
        <div class="summary-item">
          <label>总资产</label>
          <strong>{{ fmt(summary.total_assets) }}</strong>
        </div>
        <div class="summary-item" :class="+summary.total_pnl > 0 ? 'profit' : +summary.total_pnl < 0 ? 'loss' : 'neutral'">
          <label>累计盈亏</label>
          <strong>{{ pnlFmt(summary.total_pnl) }}</strong>
          <small>{{ pctFmt(summary.total_pnl_pct) }}</small>
        </div>
        <div class="summary-item">
          <label>持仓数 / 可用资金</label>
          <strong>{{ summary.holding_count }} 只 / {{ fmt(summary.available_cash) }}</strong>
        </div>
      </div>
    </div>

    <!-- 每日盈亏金额折线图 -->
    <div class="card chart-card">
      <div class="card-header">每日盈亏金额</div>
      <div class="chart-wrap" v-if="daily.length && hasPnl">
        <v-chart :option="dayPnlOption" autoresize />
      </div>
      <div v-else class="empty-state">
        <div class="empty-icon">◷</div>
        <p class="empty-title">还没有盈亏曲线</p>
        <p class="empty-hint">{{ daily.length ? '账户尚无盈亏变动（没有成交，曲线是一条零线）' : '暂无每日盈亏数据，请先执行价格同步' }}</p>
        <div v-if="daily.length" class="empty-sub">下方便捷曲线（盈亏百分比 / 累计盈亏）在有成交后自动出现</div>
      </div>
    </div>

    <!-- 每日盈亏百分比折线图 -->
    <div class="card chart-card" v-if="daily.length && hasPnl">
      <div class="card-header">每日盈亏百分比</div>
      <div class="chart-wrap">
        <v-chart :option="dayPnlPctOption" autoresize />
      </div>
    </div>

    <!-- 累计盈亏曲线 -->
    <div class="card chart-card" v-if="daily.length && hasPnl">
      <div class="card-header">累计盈亏</div>
      <div class="chart-wrap">
        <v-chart :option="cumPnlOption" autoresize />
      </div>
    </div>

    <!-- 信号复盘 -->
    <div class="card chart-card">
      <div class="card-header">
        信号复盘（AI 信号 5 日后表现）
        <span class="review-stamp">{{ review.computed_at ? '数据时间 ' + review.computed_at.slice(0,16) : '' }}</span>
        <!-- 快照时效：computed_at 是后端落库时算好存下来的，这里只把它换算成相对时间，
             不参与任何统计口径；超过 2 天（REFRESH_AFTER_DAYS）转 warn 色并追加「建议重算」，
             没有 computed_at 时不渲染这一行 -->
        <span class="review-ago" :class="{ stale: reviewStale }" v-if="computedAgo"
              :title="'快照时间 ' + review.computed_at">
          快照 {{ computedAgo }}<template v-if="reviewStale">（超过 2 天，建议重算）· 16:20 盘后任务自动重算</template>
        </span>
        <!-- 口径入口统一到标题行：只有一枚 62×24 小胶囊，右对齐贴着标题行，不再单独占一整行 -->
        <span class="help-anchor" v-if="review.available">
          <button type="button" class="help-btn" :aria-expanded="helpOpen === 'review' ? 'true' : 'false'" aria-controls="metric-help"
                  @click.stop="toggleHelp('review')">
            口径<span class="help-q">?</span>
          </button>
          <transition name="help-fade">
            <div class="metric-help" id="metric-help" role="dialog" aria-label="指标口径" v-if="helpOpen === 'review'" @click.stop>
              <div class="metric-help-title">三个口径</div>
              <ul>
                <li><b>命中</b>：买入看 5 个交易日后是否上涨，卖出看是否下跌。</li>
                <li><b>跑赢</b>：相对沪深300 的超额收益为正（买入）/为负（卖出）的比例。</li>
                <li><b>样本</b>：只看 AI 分析信号，止盈/止损等机械信号不参与；持有不计命中。</li>
              </ul>
            </div>
          </transition>
        </span>
      </div>
      <!-- 三态按顺序判定：加载中 → 失败（带重试）→ 有数据 / 空态。
           以前失败被 catch 吞掉，卡片只剩「暂无复盘数据」一片空白，读者无法自救 -->
      <div v-if="loading" class="empty-state state-loading">
        <div class="empty-icon">◷</div>
        <p class="empty-title">加载中…</p>
        <p class="empty-hint">正在拉取信号复盘数据</p>
      </div>
      <div v-else-if="loadError && !review.available" class="empty-state state-error" role="alert">
        <div class="empty-icon">!</div>
        <p class="empty-title">复盘数据加载失败</p>
        <p class="empty-hint state-error-msg" :title="loadError">{{ loadError }}</p>
        <button type="button" class="btn btn-ghost btn-sm state-retry" @click="load">重试</button>
      </div>
      <!-- 有旧数据但本次刷新失败：不遮数据，只在上方提示，给一条自救路径 -->
      <p v-if="loadError && review.available" class="stale-warn" role="status">
        本次刷新失败，显示的是上次数据（{{ loadError }}）
        <button type="button" class="btn btn-ghost btn-sm" @click="load">重试</button>
      </p>
      <div class="chart-wrap" style="height:auto" v-else-if="review.available">
        <!-- 几句结论：数字再多，读者也是先想知道「这说明什么」 -->
        <ul class="lessons" v-if="(review.lessons || []).length">
          <li v-for="(l, i) in review.lessons" :key="i" :class="'lesson-' + (l.tone || 'info')">
            <span class="lesson-dot"></span>{{ l.text }}
          </li>
        </ul>
        <div class="review-grid">
          <div class="review-item">
            <label>买入信号</label>
            <strong>{{ review.overall.buy.n }} 条 · <span :title="TIP_HIT">命中 {{ rateFmt(review.overall.buy.hit_rate) }}</span></strong>
            <small :title="TIP_RET">平均5日收益 {{ pctFmt2(review.overall.buy.avg_ret_pct) }}</small>
          </div>
          <div class="review-item">
            <label>卖出信号</label>
            <strong>{{ review.overall.sell.n }} 条 · <span :title="TIP_HIT">命中 {{ rateFmt(review.overall.sell.hit_rate) }}</span></strong>
            <small :title="TIP_RET">平均5日收益 {{ pctFmt2(review.overall.sell.avg_ret_pct) }}</small>
          </div>
          <div class="review-item">
            <label>持有信号</label>
            <strong :title="TIP_SAMPLE">{{ review.overall.hold.n }} 条</strong>
            <small :title="TIP_RET">平均5日收益 {{ pctFmt2(review.overall.hold.avg_ret_pct) }}</small>
          </div>
          <div class="review-item">
            <label>全部信号</label>
            <strong :title="TIP_SAMPLE"><span :title="TIP_HIT">命中 {{ rateFmt(review.overall.hit_rate) }}</span></strong>
            <small :title="TIP_RET">平均5日收益 {{ pctFmt2(review.overall.avg_ret_pct) }}</small>
            <small v-if="review.overall.beat_rate != null">
              相对沪深300：<span :title="TIP_BEAT">跑赢 {{ rateFmt(review.overall.beat_rate) }}</span>（<span :title="TIP_EXCESS">平均超额 {{ pctFmt2(review.overall.avg_excess_pct) }}</span>）
            </small>
          </div>
        </div>
        <!-- 按类型：标题行本身就是折叠开关（默认展开）。折叠只切 v-show，不动任何数字 -->
        <div class="sec" v-if="typeRows.length || review.by_type?.['类型未知']?.n">
          <button type="button" class="sec-head" aria-controls="review-type-body"
                  :aria-expanded="secOpen.type ? 'true' : 'false'"
                  :title="secOpen.type ? '收起按类型' : '展开按类型'"
                  @click="toggleSect('type')">
            <span class="sec-title">按类型</span>
            <span class="sec-meta">{{ typeRows.length }} 类</span>
            <span class="sec-mark" aria-hidden="true">{{ secOpen.type ? '▾' : '▸' }}</span>
          </button>
          <div class="sec-body" id="review-type-body" v-show="secOpen.type">
            <div class="type-grid" v-if="typeRows.length">
              <div class="review-item type-item" v-for="t in typeRows" :key="t.label">
                <label>{{ t.label }}</label>
                <strong><span :title="isSmallN(t.n) ? TIP_SMALL_N : null">{{ t.n }} 条</span><span
                      class="small-n" v-if="isSmallN(t.n)"
                      role="button" tabindex="0"
                      :aria-expanded="helpOpen === 'review' ? 'true' : 'false'"
                      :aria-pressed="helpOpen === 'review' ? 'true' : 'false'"
                      aria-controls="metric-help" aria-label="样本少：展开或收起本卡口径说明" title="点击查看口径说明"
                      @click.stop="toggleHelp('review')"
                      @keydown.enter.prevent.stop="toggleHelp('review')"
                      @keydown.space.prevent.stop="toggleHelp('review')">样本少</span><template v-if="t.hit_rate != null"> · <span :title="TIP_HIT">命中 {{ rateFmt(t.hit_rate) }}</span></template></strong>
                <small><span :title="TIP_RET">平均5日收益 {{ pctFmt2(t.avg_ret_pct) }}</span><template v-if="t.beat_rate != null"> · <span :title="TIP_BEAT">跑赢 {{ rateFmt(t.beat_rate) }}</span></template></small>
              </div>
            </div>
            <div class="type-note" v-if="review.by_type?.['类型未知']?.n">
              按标的类型分桶：{{ review.by_type['类型未知'].n }} 条「类型未知」是 instrument_type 落库之前的历史信号，新信号都会带类型。
            </div>
          </div>
        </div>
        <!-- 成交状态：实盘建议按 MySQL 流水自动对账，命中率才有真实战绩的含义 -->
        <div class="exec-line" v-if="execRows.length">
          <span class="exec-title">成交状态</span>
          <span class="exec-chip" v-for="e in execRows" :key="e.label"
                :class="{ on: e.label === '已成交' }">
            {{ e.label }} {{ e.n }} 条<template v-if="e.hit_rate != null"> · <span :title="TIP_HIT">命中 {{ rateFmt(e.hit_rate) }}</span></template>
          </span>
          <span class="exec-hint">实盘建议与 MySQL 成交流水按「代码 + 方向 + 3 日内」自动对账；「无台账」是 exec_status 落库之前的历史行。</span>
        </div>
        <!-- 风控拦截复盘：防御档连续拦截时，要回答「是躲过下跌还是错过反弹」 -->
        <div class="blocked-box" v-if="review.blocked?.n">
          <div class="blocked-head">
            <!-- 折叠按钮放最左，口径 ? 胶囊仍在行末（margin-left:auto），两者不抢位置 -->
            <button type="button" class="blocked-toggle" aria-controls="review-blocked-body"
                    :aria-expanded="secOpen.blocked ? 'true' : 'false'"
                    :title="secOpen.blocked ? '收起风控拦截复盘' : '展开风控拦截复盘'"
                    @click="toggleSect('blocked')">
              <span class="blocked-title">风控拦截复盘</span>
              <span class="sec-mark" aria-hidden="true">{{ secOpen.blocked ? '▾' : '▸' }}</span>
            </button>
            <span class="blocked-total">共 {{ review.blocked.n }} 条</span>
            <span class="blocked-top" v-if="blockedTop" title="多数来自同一类拦截">其中主要来自「{{ blockedTop.label }}」，占 {{ blockedTop.pct }}%（{{ blockedTop.n }}/{{ blockedTop.total }}）</span>
            <span class="blocked-chip" v-for="a in blockedActions" :key="a.action">
              {{ a.action }} {{ a.n }} 条 · 拦对 {{ rateFmt(a.correct_rate) }}
            </span>
            <span class="blocked-side" v-if="review.blocked.avoided_loss_pct != null">躲过下跌 {{ pctFmt2(review.blocked.avoided_loss_pct) }}</span>
            <span class="blocked-side warn" v-if="review.blocked.missed_upside_pct != null">错过上涨 {{ pctFmt2(review.blocked.missed_upside_pct) }}</span>
            <!-- 拦截桶同样把「口径 ?」收进本块标题行右端：分桶旁的「样本少」胶囊点开的正是这一层 -->
            <span class="help-anchor">
              <button type="button" class="help-btn" :aria-expanded="helpOpen === 'blocked' ? 'true' : 'false'" aria-controls="blocked-help"
                      @click.stop="toggleHelp('blocked')">
                口径<span class="help-q">?</span>
              </button>
              <transition name="help-fade">
                <div class="metric-help" id="blocked-help" role="dialog" aria-label="风控拦截口径" v-if="helpOpen === 'blocked'" @click.stop>
                  <div class="metric-help-title">拦截复盘口径</div>
                  <p class="metric-help-text">{{ BLOCKED_NOTE }}</p>
                </div>
              </transition>
            </span>
          </div>
          <div class="sec-body blocked-body" id="review-blocked-body" v-show="secOpen.blocked">
            <div class="blocked-grid">
              <div class="review-item blocked-item" v-for="b in blockedRows" :key="b.label">
                <label>{{ b.label }}</label>
                <strong><span :title="isSmallN(b.n) ? TIP_SMALL_N : null">{{ b.n }} 条</span><span
                      class="small-n" v-if="isSmallN(b.n)"
                      role="button" tabindex="0"
                      :aria-expanded="helpOpen === 'blocked' ? 'true' : 'false'"
                      :aria-pressed="helpOpen === 'blocked' ? 'true' : 'false'"
                      aria-controls="blocked-help" aria-label="样本少：展开或收起拦截复盘口径" title="点击查看拦截复盘口径"
                      @click.stop="toggleHelp('blocked')"
                      @keydown.enter.prevent.stop="toggleHelp('blocked')"
                      @keydown.space.prevent.stop="toggleHelp('blocked')">样本少</span><template v-if="b.correct_rate != null"> · 拦对 {{ rateFmt(b.correct_rate) }}</template></strong>
                <small>平均5日收益 {{ pctFmt2(b.avg_ret_pct) }}</small>
              </div>
            </div>
            <div class="blocked-note">口径：{{ BLOCKED_NOTE }}</div>
          </div>
        </div>
        <div class="review-warn" v-if="review.execution_caveat">⚠ {{ review.execution_caveat }}</div>
        <div class="review-note">口径：买入命中 = 信号后 5 个交易日上涨；卖出命中 = 下跌；跑赢 = 相对沪深300 超额为正（买入）/为负（卖出）。仅统计 AI 分析信号，止盈/止损等机械信号不参与；「全部信号」也只算买入/卖出 —— 持有不判命中，只统计平均收益。由盘后任务每日自动重算。</div>
      </div>
      <div v-else class="empty-state">
        <div class="empty-icon">◷</div>
        <p class="empty-title">暂无复盘数据</p>
        <p class="empty-hint">盘后任务（16:20 复算）会自动把最近 5 个交易日的信号结果算出来</p>
      </div>
    </div>

    <!-- 持仓相关性 -->
    <div class="card chart-card" v-if="isReal && corr.available">
      <div class="card-header">
        持仓相关性（近 {{ corr.days }} 个交易日）
        <span v-if="corr.warning" class="corr-warn">⚠ 平均两两相关 {{ corr.avg_pairwise_corr }}，实际分散不足</span>
        <span v-else style="margin-left:auto;font-size:11px;color:var(--qt-text-2)">平均两两相关 {{ corr.avg_pairwise_corr }}</span>
      </div>
      <div class="chart-wrap" style="height:auto">
        <table class="corr-table">
          <tr><th></th><th v-for="c in corr.codes" :key="c" class="num">{{ c }}</th></tr>
          <tr v-for="c1 in corr.codes" :key="c1">
            <td class="num">{{ c1 }}</td>
            <td v-for="c2 in corr.codes" :key="c2" class="num"
                :style="{color: c1===c2 ? 'var(--qt-text-2)' : corrColor(corr.matrix[c1][c2])}">
              {{ c1===c2 ? '—' : (corr.matrix[c1]?.[c2] ?? '').toFixed(2) }}
            </td>
          </tr>
        </table>
        <div class="review-note">口径：日收益的皮尔逊相关（近 60 个交易日交集）。ETF 组合里同涨同跌的持仓多时，分散只是形式上的 —— 平均相关超过 0.85 提示留意。</div>
      </div>
    </div>

    <!-- 每日盈亏表格（统计页最后一段「最近明细」长块）：标题行即折叠开关，默认展开 -->
    <div class="card">
      <div class="card-header">
        <button type="button" class="sec-head-flat" aria-controls="stats-detail-body"
                :aria-expanded="secOpen.detail ? 'true' : 'false'"
                :title="secOpen.detail ? '收起每日盈亏明细' : '展开每日盈亏明细'"
                @click="toggleSect('detail')">
          <span class="sec-title">每日盈亏明细</span>
          <span class="num" style="color:var(--qt-text-2)">{{ daily.length }} 天</span>
          <span class="sec-mark" aria-hidden="true">{{ secOpen.detail ? '▾' : '▸' }}</span>
        </button>
      </div>
      <div class="table-wrap" id="stats-detail-body" v-show="secOpen.detail">
        <table class="data-table" v-if="daily.length">
          <thead>
            <tr>
              <th>日期</th>
              <th v-if="isReal">持仓市值</th>
              <th v-if="isReal" class="c-opt">持仓成本</th>
              <th v-if="!isReal">总资产</th>
              <th>当日盈亏</th>
              <th class="c-opt">当日涨跌</th>
              <th>累计盈亏</th>
              <th class="c-opt">累计收益率</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="d in dailyReversed" :key="d.date">
              <td class="num">{{ d.date }}</td>
              <template v-if="isReal">
                <td class="num">{{ fmt(d.total_value) }}</td>
                <td class="num c-opt" style="color:var(--qt-text-2)">{{ fmt(d.total_cost) }}</td>
              </template>
              <td v-else class="num">{{ fmt(d.total_assets) }}</td>
              <td class="num" :class="d.day_pnl > 0 ? 'profit' : d.day_pnl < 0 ? 'loss' : ''">{{ pnlFmt(d.day_pnl) }}</td>
              <td class="num c-opt" :class="d.day_pnl_pct > 0 ? 'profit' : d.day_pnl_pct < 0 ? 'loss' : ''">{{ pctFmt(d.day_pnl_pct) }}</td>
              <td class="num" :class="d.cum_pnl > 0 ? 'profit' : d.cum_pnl < 0 ? 'loss' : ''">{{ pnlFmt(d.cum_pnl) }}</td>
              <td class="num c-opt" :class="d.cum_pnl_pct > 0 ? 'profit' : d.cum_pnl_pct < 0 ? 'loss' : ''">{{ pctFmt(d.cum_pnl_pct) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onBeforeUnmount, watch } from 'vue'
import { api } from '../api'
import { usePortfolioStore } from '../stores/portfolio'
import { useModeStore } from '../stores/mode'
import { use } from 'echarts/core'
import { LineChart, BarChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, MarkLineComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import VChart from 'vue-echarts'
import { useChartPalette } from '../composables/useChartPalette'
import { useEscClose } from '../composables/useEscClose'

use([LineChart, BarChart, GridComponent, TooltipComponent, MarkLineComponent, CanvasRenderer])

const store = usePortfolioStore()
const modeStore = useModeStore()
const isReal  = computed(() => modeStore.mode === 'real')
const days    = ref(90)
const daily   = ref([])
const summary = ref({})
const review  = ref({})
const corr    = ref({})
const refreshing = ref(false)
// 复盘卡的三态：loading（整轮拉取中）/ loadError（失败）/ 无数据。
// loadError 只存一行摘要（e.message 或后端 detail），不存堆栈 —— 错误块要能塞进 390px 卡片。
// loading 初始为 true：组件挂载就 load()，先显示「加载中…」比先闪一下「暂无复盘数据」更诚实。
const loading   = ref(true)
const loadError = ref('')

// 「口径 ?」浮层：全页只有一个开关，helpOpen 存的是「当前展开的是哪一块口径」——
// 'review'（信号复盘卡）/ 'blocked'（风控拦截块，它是复盘卡里的子块，口径文案不同）/ ''（全关）。
// 分桶旁的「样本少」胶囊调同一个 toggleHelp(key)，所以点胶囊 == 点该分桶所属卡片标题旁的「口径 ?」。
// 按钮、胶囊、浮层都 @click.stop，否则冒泡到 document 会立刻被同一次点击关掉。
const helpOpen = ref('')
const toggleHelp = key => { helpOpen.value = helpOpen.value === key ? '' : key }
const closeHelp  = () => { helpOpen.value = '' }
const onHelpDocClick = () => { if (helpOpen.value) closeHelp() }
// Esc 关闭复用项目里的 useEscClose（只在浮层打开时挂 window 监听，关掉即摘）
useEscClose(() => !!helpOpen.value, closeHelp)

// 复盘区三个长分块（按类型 / 风控拦截复盘 / 每日盈亏明细）各配一个折叠开关：
// 默认全部展开 —— 首屏观感、截图和统计口径都与折叠前一致。
// 折叠只用 v-show 切显示，不动任何 computed、不动 lessons 句子条。
// 状态存 sessionStorage（key: qt.stats.sec）：路由切走再回来组件重建时沿用上次的收起/展开，
// 但只在当前标签页会话内有效，不落 localStorage 做长期持久化。
const SEC_KEY = 'qt.stats.sec'
const SEC_DEFAULT = { type: true, blocked: true, detail: true }
// 读：无值 / 解析失败 / 存储不可用一律回退全展开，逐字段兜底避免旧数据缺字段
const loadSecOpen = () => {
  try {
    const raw = sessionStorage.getItem(SEC_KEY)
    if (!raw) return { ...SEC_DEFAULT }
    const saved = JSON.parse(raw)
    if (!saved || typeof saved !== 'object') return { ...SEC_DEFAULT }
    return {
      type:    typeof saved.type    === 'boolean' ? saved.type    : SEC_DEFAULT.type,
      blocked: typeof saved.blocked === 'boolean' ? saved.blocked : SEC_DEFAULT.blocked,
      detail:  typeof saved.detail  === 'boolean' ? saved.detail  : SEC_DEFAULT.detail
    }
  } catch (e) {
    return { ...SEC_DEFAULT }
  }
}
const secOpen = ref(loadSecOpen())
// 写：顺手落盘，存储不可用（隐私模式/配额满）时静默降级，不影响折叠本身
const saveSecOpen = () => {
  try { sessionStorage.setItem(SEC_KEY, JSON.stringify(secOpen.value)) } catch (e) { /* 忽略 */ }
}
const toggleSect = key => {
  secOpen.value[key] = !secOpen.value[key]
  saveSecOpen()
}

// 原生 title 兜底：桌面悬停、移动端长按都能读到同一份口径（浮层只是更显眼的那层）
const TIP_HIT    = '命中：买入看信号后 5 个交易日是否上涨，卖出看是否下跌。'
const TIP_RET    = '平均5日收益：信号后 5 个交易日的平均涨跌幅。'
const TIP_BEAT   = '跑赢：相对沪深300 的超额收益为正（买入）/为负（卖出）的比例。'
const TIP_EXCESS = '平均超额：信号后 5 个交易日相对沪深300 的平均超额收益。'
const TIP_SAMPLE = '样本：仅统计 AI 分析信号，止盈/止损等机械信号不参与；持有不判命中，只统计平均收益。'
// 分桶样本门槛：n<5 时比例（命中率 / 拦对率）波动极大，一个样本翻转就是 100% ↔ 0%，
// 所以小桶必须显式打标，别让读者把 n=1 的 100% 当成结论。
const SMALL_N     = 5
const TIP_SMALL_N = 'n<5 时比例波动很大，别据此下结论'
// 拦截复盘的字段口径：正文常驻在 .blocked-note，拦截块的「口径 ?」浮层复用同一份文案 ——
// 只写一处，避免「常驻一段、浮层再改写成另一段」的走样。
const BLOCKED_NOTE = '买入被拦后跌 = 拦对（躲过亏损）、涨 = 错过；卖出被拦后涨 = 拦对（没卖飞）。这些信号没有真的下单，收益按持仓假设起算 5 个交易日。按理由分桶后每桶独立统计，样本小的桶仅供参考。'
// 分桶卡片（类型 / 拦截理由）共用：只有真实存在且 <5 的桶才算小样本
const isSmallN = n => n != null && +n > 0 && +n < SMALL_N

const dailyReversed = computed(() => [...daily.value].reverse())

// 全部为 0 时画出来是一条压在 0 轴上的直线 + 0~1 的假坐标，看着像坏了；
// 这种情况直接给「尚无盈亏变动」的空态。
const hasPnl = computed(() =>
  daily.value.some(d => Math.abs(d.day_pnl) > 1e-9 || Math.abs(d.day_pnl_pct) > 1e-9 || Math.abs(d.cum_pnl) > 1e-9)
)

// 按标的类型拆的复盘：宽基/策略/行业 ETF 的三分类到底哪类更准，
// 这里直接看（后端 signal_review.by_type 已经算好）。
const TYPE_ORDER = ['宽基ETF', '策略ETF', '行业ETF', '个股', '可转债', '类型未知']
const typeRows = computed(() => {
  const bt = review.value.by_type || {}
  return TYPE_ORDER
    .filter(k => bt[k] && bt[k].n)
    .map(k => ({ label: k, ...bt[k] }))
})

// 风控拦截复盘：按拦截理由分桶（大盘防御档 / 资金仓位不足 / T+1 …）。
const BLOCK_ORDER = ['大盘防御档', '单日亏损超限', 'T+1 可卖为 0', '未持有', '置信度低于阈值', '资金/仓位不足', '集中度超限', '已有持仓', '涨跌停', '其他']
const blockedRows = computed(() => {
  const br = review.value.blocked?.by_reason || {}
  return BLOCK_ORDER
    .filter(k => br[k] && br[k].n)
    .map(k => ({ label: k, ...br[k] }))
})
// 一句话归因：只有一个拦截理由占绝对多数（≥70%）时才说「主要来自」。
// 分母用 review.blocked.n（前端已有数据，不再发请求）；理由是分摊的就不点名，
// 否则挑一桶出来说「主要来自」等于替读者下了一个数据不支持的结论。
const blockedTop = computed(() => {
  const total = +(review.value.blocked?.n || 0)
  const rows = blockedRows.value
  if (!total || !rows.length) return null
  let top = null
  for (const r of rows) {
    if (!top || +(r.n || 0) > +(top.n || 0)) top = r
  }
  if (!top) return null
  const share = +(top.n || 0) / total
  if (share < 0.7) return null
  return { label: top.label, n: +top.n, total, pct: (share * 100).toFixed(1) }
})

// 买入与卖出的「拦对」方向相反，必须分开显示，不能合成一个总数。
const blockedActions = computed(() => {
  const ba = review.value.blocked?.by_action || {}
  return ['买入', '卖出']
    .filter(k => ba[k] && ba[k].n)
    .map(k => ({ action: k, ...ba[k] }))
})

// 成交状态：backend 已经算好 filled / not_executed / unknown 三桶，
// 以前只在 caveat 里说「无法判断」，现在直接把三桶摆出来。
const execRows = computed(() => {
  const e = review.value.execution || {}
  const rows = [
    { label: '已成交', n: e.filled || 0, hit_rate: e.filled_hit_rate },
    { label: '未成交', n: e.not_executed || 0, hit_rate: e.not_executed_hit_rate },
    { label: '拦截未下单', n: e.blocked || 0, hit_rate: null },
    { label: '无台账', n: e.unknown || 0, hit_rate: null },
  ]
  return rows.filter(r => r.n > 0)
})

// ── 复盘快照时效 ────────────────────────
// computed_at 由后端落库时写成「%Y-%m-%d %H:%M:%S」（naive，服务器本地时间）。
// 与 backend/engine/signal_review.py::_snapshot_expired 同一口径：不带时区的一律按 +08:00 解析。
// 这里只换算「快照是多久之前算的」这一行小字，不参与任何统计 / 折叠逻辑。
const SNAPSHOT_TZ = '+08:00'
const REFRESH_AFTER_DAYS = 2   // 对齐 backend/engine/signal_review.py 的 REFRESH_AFTER_DAYS
// 空值 / 解析失败返回 null：宁可整行不显示，也不渲染「快照 NaN 天前」
const snapshotTs = iso => {
  const s = String(iso || '').trim()
  if (!s) return null
  let norm = s.replace(' ', 'T')
  if (!norm.includes('T')) norm += 'T00:00:00'                              // 只给了日期的兜底
  if (!/(?:z|[+-]\d{2}:?\d{2})$/i.test(norm)) norm += SNAPSHOT_TZ           // 无时区按东八区
  const t = Date.parse(norm)
  return Number.isNaN(t) ? null : t
}
// 相对时间：<1 分钟「刚刚」、<60 分钟「N 分钟前」、<24 小时「N 小时前」，再往上「N 天前」
const agoText = iso => {
  const t = snapshotTs(iso)
  if (t == null) return ''
  // 时钟偏差导致时间戳在未来时按 0 处理，别显示「-3 分钟前」
  const mins = Math.floor(Math.max(0, Date.now() - t) / 60000)
  if (mins < 1) return '刚刚'
  if (mins < 60) return `${mins} 分钟前`
  const hours = Math.floor(mins / 60)
  return hours < 24 ? `${hours} 小时前` : `${Math.floor(hours / 24)} 天前`
}
const computedAgo = computed(() => agoText(review.value.computed_at))
// 严格「超过 2 天」才提示重算，与后端 _snapshot_expired 的 age > timedelta(days=2) 一致
const reviewStale = computed(() => {
  const t = snapshotTs(review.value.computed_at)
  return t != null && Date.now() - t > REFRESH_AFTER_DAYS * 86400000
})

onMounted(() => {
  load()
  // 点浮层外部关闭（Esc 交给 useEscClose，不再自己挂 keydown）
  document.addEventListener('click', onHelpDocClick)
})
onBeforeUnmount(() => {
  document.removeEventListener('click', onHelpDocClick)
})

// 后端价格同步后自动刷新
watch(() => store.priceUpdateTs, () => { load() })
// 切换模拟/实盘时换数据源（模拟读 SQLite 台账，实盘读 MySQL 账户）
watch(() => modeStore.mode, () => { load() })

// 错误摘要：优先后端 detail（FastAPI 的 detail 有时是对象），否则 e.message；
// 压成一行并截断，错误块里只放「为什么失败」，不把整段响应体 / 堆栈铺进卡片。
const errBrief = e => {
  const d = e && e.response && e.response.data && e.response.data.detail
  const raw = typeof d === 'string' && d.trim() ? d : ((e && e.message) || '')
  const line = String(raw).replace(/\s+/g, ' ').trim()
  if (!line) return '请求失败（未返回错误信息）'
  return line.length > 120 ? `${line.slice(0, 120)}…` : line
}

async function load() {
  refreshing.value = true
  loading.value = true
  loadError.value = ''
  try {
    const res = isReal.value
      ? await api.getRealStats(days.value)     // 实盘：MySQL 账户
      : await api.getPaperStats(days.value)    // 模拟：SQLite 台账
    const data = res.data || {}
    daily.value = data.daily || []
    summary.value = data.summary || {}
  } catch (e) {
    // 失败不清空已有数据：错误态由复盘卡统一展示，图表保留上一次成功的结果
    loadError.value = errBrief(e)
  } finally {
    refreshing.value = false
  }
  // 复盘数据是这张卡的主角：以前 .catch(() => {}) 把失败静默吞掉，
  // 卡片只会一直停在「暂无复盘数据」，读者分不清「真的没数据」和「接口挂了」。
  // 现在等它落地：失败写进 loadError（stats 已失败时保留先到的错误），卡片走错误态。
  try {
    const r = await api.getSignalsReview()
    review.value = r.data || {}
  } catch (e) {
    review.value = {}
    if (!loadError.value) loadError.value = errBrief(e)
  } finally {
    loading.value = false
  }
  api.getCorrelation().then(r => { corr.value = r.data || {} }).catch(() => {})
}

const pctFmt2 = v => v == null ? '-' : `${(+v).toFixed(1)}%`
// hit_rate / beat_rate 是 0~1 的比例（后端算出来的），别直接当百分数渲染
const rateFmt = v => v == null ? '-' : `${((+v) * 100).toFixed(1)}%`
const corrColor = v => {
  if (v == null) return 'var(--qt-text-2)'
  const a = Math.abs(v)
  return a >= 0.85 ? 'var(--qt-warn)' : a >= 0.6 ? 'var(--qt-up)' : 'var(--qt-text-1)'
}

const fmt = v => v != null ? `¥${(+v).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}` : '-'
const pnlFmt = v => {
  if (v == null) return '-'
  const s = (+v).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  return v > 0 ? `+${s}` : s
}
const pctFmt = v => {
  if (v == null) return '-'
  return v > 0 ? `+${(+v).toFixed(2)}%` : `${(+v).toFixed(2)}%`
}

// ── 公共样式 ────────────────────────────
const pal = useChartPalette()
// palette 给的是 6 位 hex；原图的柱/面积带透明度，这里补成 8 位 hex（#RRGGBBAA），zrender 原生支持
const tint = (hex, a) => `${hex}${Math.round(a * 255).toString(16).padStart(2, '0')}`
const axisStyle = () => ({
  axisLabel: { color: pal.value.axis, fontSize: 10, fontFamily: 'DM Mono' },
  axisLine:  { lineStyle: { color: pal.value.axisLine } },
  splitLine: { lineStyle: { color: pal.value.split, type: 'dashed' } },
})

function tooltipBase(unit) {
  return {
    trigger: 'axis',
    backgroundColor: pal.value.tipBg,
    borderColor: pal.value.tipBorder,
    textStyle: { color: pal.value.tipText, fontFamily: 'DM Mono', fontSize: 12 },
    formatter: params => {
      const p = params[0]
      const v = +p.value
      const color = v >= 0 ? pal.value.up : pal.value.down   // 红涨绿跌
      const prefix = v > 0 ? '+' : ''
      return `<div style="font-size:11px;color:${pal.value.tipSub};margin-bottom:4px">${p.name}</div>
              <div style="color:${color};font-weight:600">${prefix}${v.toFixed(2)}${unit}</div>`
    }
  }
}

// ── 每日盈亏金额图 ──────────────────────
const dayPnlOption = computed(() => ({
  backgroundColor: 'transparent',
  tooltip: tooltipBase(''),
  grid: { left: 65, right: 20, top: 20, bottom: 30 },
  xAxis: { type: 'category', data: daily.value.map(d => d.date), ...axisStyle(), splitLine: { show: false } },
  yAxis: { type: 'value', ...axisStyle() },
  series: [{
    type: 'bar',
    data: daily.value.map(d => ({
      value: d.day_pnl,
      itemStyle: { color: tint(d.day_pnl >= 0 ? pal.value.up : pal.value.down, 0.7) }
    })),
    barMaxWidth: 16,
    markLine: {
      silent: true, symbol: 'none',
      data: [{ yAxis: 0, lineStyle: { color: 'color-mix(in srgb, var(--qt-accent) 30%, transparent)', type: 'dashed', width: 1 } }]
    }
  }]
}))

// ── 每日盈亏百分比图 ─────────────────────
const dayPnlPctOption = computed(() => ({
  backgroundColor: 'transparent',
  tooltip: tooltipBase('%'),
  grid: { left: 55, right: 20, top: 20, bottom: 30 },
  xAxis: { type: 'category', data: daily.value.map(d => d.date), ...axisStyle(), splitLine: { show: false } },
  yAxis: { type: 'value', ...axisStyle(), axisLabel: { ...axisStyle()().axisLabel, formatter: v => v.toFixed(1) + '%' } },
  series: [{
    type: 'bar',
    data: daily.value.map(d => ({
      value: d.day_pnl_pct,
      itemStyle: { color: tint(d.day_pnl_pct >= 0 ? pal.value.up : pal.value.down, 0.7) }
    })),
    barMaxWidth: 16,
    markLine: {
      silent: true, symbol: 'none',
      data: [{ yAxis: 0, lineStyle: { color: 'color-mix(in srgb, var(--qt-accent) 30%, transparent)', type: 'dashed', width: 1 } }]
    }
  }]
}))

// ── 累计盈亏曲线 ────────────────────────
const cumPnlOption = computed(() => {
  const vals = daily.value.map(d => d.cum_pnl)
  const isProfit = vals.length ? vals[vals.length - 1] >= 0 : true
  const lineColor = isProfit ? pal.value.up : pal.value.down   // 红盈绿亏
  const areaTop = tint(lineColor, 0.2)
  const areaBot = tint(lineColor, 0.01)

  return {
    backgroundColor: 'transparent',
    tooltip: tooltipBase(''),
    grid: { left: 65, right: 20, top: 20, bottom: 30 },
    xAxis: { type: 'category', data: daily.value.map(d => d.date), ...axisStyle(), splitLine: { show: false } },
    yAxis: { type: 'value', ...axisStyle() },
    series: [{
      type: 'line',
      data: vals,
      smooth: 0.3,
      symbol: 'none',
      lineStyle: { width: 2, color: lineColor },
      areaStyle: {
        color: { type: 'linear', x: 0, y: 0, x2: 0, y2: 1, colorStops: [{ offset: 0, color: areaTop }, { offset: 1, color: areaBot }] }
      },
      markLine: {
        silent: true, symbol: 'none',
        data: [{ yAxis: 0, lineStyle: { color: 'color-mix(in srgb, var(--qt-accent) 30%, transparent)', type: 'dashed', width: 1 } }]
      }
    }]
  }
})
</script>

<style scoped>
.summary-card { margin-bottom:16px;padding:18px 22px; }
.summary-grid { display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:16px; }
.summary-item { display:flex;flex-direction:column;gap:4px; }
.summary-item label { font-size:11px;color:var(--qt-text-2);letter-spacing:0.5px; }
.summary-item strong { font-family:var(--qt-font-num);font-size:18px;color:var(--qt-text-1); }
.summary-item small { font-size:12px;font-family:var(--qt-font-num); }
.summary-item.profit strong,
.summary-item.profit small { color:var(--qt-up); }
.summary-item.loss strong,
.summary-item.loss small { color:var(--qt-down); }

.chart-card { margin-bottom:16px; }
.chart-wrap { height:280px;padding:8px 16px 16px; }
.chart-wrap .review-grid { height:auto; }
.empty-sub { margin-top:10px;font-size:11.5px;color:var(--qt-text-2);letter-spacing:.5px;opacity:.8; }
.review-stamp { font-size:11px;color:var(--qt-text-2);white-space:nowrap; }
/* 快照时效：11px 小字，挂在标题行右端、紧挨「口径 ?」胶囊。
   .review-ago 自己吃掉标题与右端之间的空隙；它后面紧跟口径按钮时把 auto 边距让出去，
   否则两处 margin-left:auto 会平分空白、把这一行挤到标题行中间。
   超过 2 天（REFRESH_AFTER_DAYS）整行转 warn 色；文字允许折行，窄屏不撑出横向滚动 */
.review-ago { margin-left:auto;font-size:11px;color:var(--qt-text-2);line-height:1.6;letter-spacing:.2px; }
.review-ago.stale { color:var(--qt-warn); }
.review-ago + .help-anchor { margin-left:0; }

/* 复盘卡三态：全局 .empty-state 已给内边距 / 居中 / 灰字，这里只补错误态的配色与换行约束。
   错误摘要可能是 axios 的「Request failed with status code 500」或后端 detail，
   一律允许在任意位置断行（overflow-wrap:anywhere），390px 下不撑出横向滚动 */
.state-error .empty-icon { color:var(--qt-warn);font-size:15px;font-weight:700; }
.state-error .empty-title { color:var(--qt-warn); }
.state-error .state-error-msg {
  margin:0 auto 14px;padding:0 2px;
  font-family:var(--qt-font-ui);font-size:12px;line-height:1.7;letter-spacing:0;
  color:var(--qt-text-2);
  white-space:normal;overflow-wrap:anywhere;word-break:break-word;
}
.state-retry { margin:0 auto; }
/* 有旧数据但刷新失败：一行提示，不遮数据 */
.stale-warn {
  margin:0 0 10px;padding:8px 12px;border-radius:var(--qt-radius-md);
  border:1px solid color-mix(in srgb, var(--qt-warn) 30%, transparent);
  background:color-mix(in srgb, var(--qt-warn) 8%, transparent);
  font-family:var(--qt-font-ui);font-size:12px;line-height:1.6;color:var(--qt-text-2);
  display:flex;align-items:center;gap:10px;flex-wrap:wrap;
}
.stale-warn .btn { padding:2px 10px;font-size:11.5px; }

/* 分块折叠：标题行本身就是开关（button），默认全展开 —— 口径、截图观感与折叠前一致。
   390px 下靠 flex + min-width:0 让标题自己换行，▾/▸ 用 flex:none 永远贴右，不撑出横向滚动 */
.sec { margin:0 0 10px; }
.sec-head {
  display:flex;align-items:center;gap:8px;
  width:100%;min-width:0;box-sizing:border-box;
  padding:8px 4px;border:0;border-bottom:1px solid var(--qt-line);
  background:transparent;color:var(--qt-text-2);
  font-family:var(--qt-font-ui);font-size:11.5px;font-weight:600;letter-spacing:.5px;
  text-align:left;cursor:pointer;
  transition:color .15s ease,border-color .15s ease;
}
.sec-head:hover { color:var(--qt-text-1);border-color:var(--qt-accent-border); }
.sec-head:focus-visible { outline:none;box-shadow:var(--qt-focus); }
.sec-title { flex:1 1 auto;min-width:0;white-space:normal;overflow-wrap:anywhere; }
.sec-meta { flex:none;font-family:var(--qt-font-num);font-size:11px;font-weight:400;color:var(--qt-text-2); }
.sec-mark { flex:none;font-family:var(--qt-font-num);font-size:12px;line-height:1;color:var(--qt-text-2); }
.sec-head:hover .sec-mark { color:var(--qt-accent); }
.sec-body { min-width:0; }
.sec-head + .sec-body { padding-top:8px; }
/* 「每日盈亏明细」的标题行：不碰 .card-header 的内边距/描边（手机端仍是 12px 14px），只把整行内容做成按钮 */
.sec-head-flat {
  display:flex;align-items:center;gap:10px;
  flex:1 1 auto;min-width:0;
  margin:0;padding:0;border:0;background:transparent;
  font:inherit;color:inherit;letter-spacing:inherit;text-transform:inherit;
  text-align:left;cursor:pointer;
}
.sec-head-flat:hover .sec-title,
.sec-head-flat:hover .sec-mark { color:var(--qt-accent); }
.sec-head-flat:focus-visible { outline:none;box-shadow:var(--qt-focus);border-radius:4px; }

.review-grid { display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;padding:16px 4px 8px; }
/* 复盘笔记：结论比数字先读，所以放在卡片最上面 */
.lessons { list-style:none;margin:0;padding:14px 4px 0;display:flex;flex-direction:column;gap:6px; }
.lessons li { display:flex;align-items:flex-start;gap:8px;font-size:12px;line-height:1.65;color:var(--qt-text-2); }
.lesson-dot { flex:none;width:6px;height:6px;border-radius:50%;margin-top:6px;background:var(--qt-text-2); }
.lesson-warn { color:var(--qt-text-1) !important; }
.lesson-warn .lesson-dot { background:var(--qt-warn); }
.lesson-ok .lesson-dot { background:var(--qt-down); }
.lesson-info .lesson-dot { background:var(--qt-text-2); }
.review-item { display:flex;flex-direction:column;gap:4px;padding:12px 14px;border:1px solid var(--qt-line);border-radius:8px;background:var(--qt-surface); }
.review-item label { font-size:11px;color:var(--qt-text-2); }
.review-item strong { font-family:var(--qt-font-num);font-size:14px;color:var(--qt-accent); }
.review-item small { font-size:11px;font-family:var(--qt-font-num);color:var(--qt-text-2); }
/* 小样本：n<5 的桶，比例几乎由一两条信号决定 —— 胶囊打标，别让 100% 看起来像结论。
   胶囊同时是「展开本卡口径」的开关（role=button），所以要有 pointer、hover 反馈和焦点环 */
.small-n {
  display:inline-block;margin-left:6px;padding:0 6px;
  font-family:var(--qt-font-ui);font-size:11px;font-weight:500;line-height:16px;
  color:var(--qt-warn);
  background:color-mix(in srgb, var(--qt-warn) 12%, transparent);
  border:1px solid color-mix(in srgb, var(--qt-warn) 30%, transparent);
  border-radius:999px;white-space:nowrap;vertical-align:1px;letter-spacing:.2px;
  cursor:pointer;user-select:none;transition:background .15s ease,border-color .15s ease;
}
.small-n:hover { background:color-mix(in srgb, var(--qt-warn) 22%, transparent);border-color:color-mix(in srgb, var(--qt-warn) 48%, transparent); }
.small-n:focus-visible { outline:none;box-shadow:var(--qt-focus); }
/* 展开时保持高亮：读者能看出是「这一枚」打开了哪一块口径 */
.small-n[aria-pressed="true"] { background:color-mix(in srgb, var(--qt-warn) 22%, transparent);border-color:var(--qt-warn); }
.type-grid { display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;padding:0 4px 6px; }
.type-grid .type-item { padding:10px 12px;background:var(--qt-surface-weak); }
.type-grid .type-item strong { font-size:13px;color:var(--qt-text-1); }
.type-note { padding:0 4px 10px;font-size:11px;color:var(--qt-text-2);line-height:1.6; }
.exec-line { display:flex;flex-wrap:wrap;align-items:center;gap:8px;padding:2px 4px 10px; }
.exec-title { font-size:11px;letter-spacing:1px;color:var(--qt-text-2);text-transform:uppercase; }
.exec-chip { font-size:11px;padding:2px 9px;border-radius:999px;border:1px solid var(--qt-line);
             color:var(--qt-text-2);font-family:var(--qt-font-num); }
.exec-chip.on { color:var(--qt-down);border-color:color-mix(in srgb, var(--qt-down) 40%, transparent);background:color-mix(in srgb, var(--qt-down) 8%, transparent); }
.exec-hint { font-size:10px;color:var(--qt-text-2);opacity:.75; }
/* 风控拦截复盘：拦对/错过两个方向分开显示，别只看一个「平均收益」 */
.blocked-box { margin:0 4px 10px;padding:12px;border:1px solid color-mix(in srgb, var(--qt-warn) 22%, transparent);border-radius:10px;background:color-mix(in srgb, var(--qt-warn) 5%, transparent); }
.blocked-head { display:flex;flex-wrap:wrap;align-items:center;gap:10px; }
/* 拦截块的标题行自带 warn 配色：折叠按钮只包「标题 + 指示符」并放在最左，
   右侧仍是「主要来自」/动作胶囊/躲过-错过/口径 ?（help-anchor 的 margin-left:auto 保持不变） */
.blocked-toggle {
  display:inline-flex;align-items:center;gap:6px;min-width:0;
  margin-left:-6px;padding:2px 6px;border:1px solid transparent;border-radius:6px;
  background:transparent;cursor:pointer;text-align:left;
  transition:background .15s ease,border-color .15s ease;
}
.blocked-toggle:hover { background:color-mix(in srgb, var(--qt-warn) 10%, transparent);border-color:color-mix(in srgb, var(--qt-warn) 28%, transparent); }
.blocked-toggle:focus-visible { outline:none;box-shadow:var(--qt-focus); }
.blocked-toggle .sec-mark { color:var(--qt-warn);opacity:.85; }
/* 折叠态的间距交给 body 的 margin-top，收起时 .blocked-head 不再留一截空底 */
.blocked-body { margin-top:10px; }
.blocked-title { font-size:12px;font-weight:600;color:var(--qt-warn);min-width:0;white-space:normal;overflow-wrap:anywhere; }
.blocked-total { font-size:12px;color:var(--qt-text-2); }
.blocked-total b { color:var(--qt-text-1);font-family:var(--qt-font-num); }
/* 拦截集中度：多数拦截来自同一个理由时先点破，否则读者会以为 15 条是 15 种原因各拦一次 */
.blocked-top { font-size:11px;padding:1px 8px;border-radius:6px;font-family:var(--qt-font-num);
               color:var(--qt-warn);background:color-mix(in srgb, var(--qt-warn) 12%, transparent);
               border:1px solid color-mix(in srgb, var(--qt-warn) 28%, transparent);white-space:nowrap; }
.blocked-chip { font-size:11px;padding:1px 8px;border-radius:6px;background:var(--qt-surface-2);color:var(--qt-text-2);font-family:var(--qt-font-num); }
.blocked-side { font-size:11px;padding:1px 7px;border-radius:6px;background:color-mix(in srgb, var(--qt-down) 10%, transparent);color:var(--qt-down); }
.blocked-side.warn { background:color-mix(in srgb, var(--qt-warn) 12%, transparent);color:var(--qt-warn); }
.blocked-grid { display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px; }
.blocked-item { padding:8px 10px;background:var(--qt-surface-weak); }
.blocked-item strong { font-size:13px;color:var(--qt-text-1); }
.blocked-note { margin-top:8px;font-size:11px;color:var(--qt-text-2);line-height:1.6; }
.review-note { padding:4px 4px 12px;font-size:11px;color:var(--qt-text-2);line-height:1.6; }
/* 口径就地解释：小按钮 + 浮层。颜色全部走 v3 令牌，亮/暗自动跟随。
   入口只有 .help-btn 一枚 62×24 胶囊，挂在卡片标题行末（margin-left:auto）；
   原来的 .review-help 整行容器已删除，不再出现「宽 328 的行里塞一个小胶囊」。 */
.help-anchor { position:relative;display:inline-flex;align-items:center;margin-left:auto; }
.help-btn {
  display:inline-flex;align-items:center;gap:5px;height:24px;padding:0 10px 0 9px;
  border:1px solid var(--qt-accent-border);border-radius:999px;
  background:var(--qt-accent-bg);color:var(--qt-accent);
  font-family:var(--qt-font-ui);font-size:11px;letter-spacing:.4px;line-height:1;
  cursor:pointer;transition:background .15s ease,border-color .15s ease,color .15s ease;
}
.help-btn:hover { background:var(--qt-accent-bg-strong);border-color:var(--qt-accent-border-strong); }
.help-btn:focus-visible { outline:none;box-shadow:var(--qt-focus); }
.help-q {
  display:inline-grid;place-items:center;width:13px;height:13px;border-radius:50%;
  background:var(--qt-accent);color:var(--qt-text-on-accent);
  font-family:var(--qt-font-num);font-size:9px;font-weight:600;
}
/* 锚在 .help-anchor（标题行右端）上向下展开：right:0 从胶囊右缘往左长，
   宽度由 min(320px, 100vw - 32px) 卡死 —— 390px 竖屏也不会把页面撑出横向滚动 */
.metric-help {
  position:absolute;z-index:30;top:calc(100% + 8px);right:0;
  width:max-content;max-width:min(320px, calc(100vw - 32px));
  padding:12px 14px;border:1px solid var(--qt-line);border-radius:var(--qt-radius-sm);
  background:var(--qt-bg-elev);box-shadow:var(--qt-shadow-2);
  color:var(--qt-text-1);font-size:11.5px;line-height:1.65;text-align:left;white-space:normal;
  /* 浮层现在挂在 .card-header 内部，显式挡掉标题行的大写 / 1.6px 字距 / 数字字体，观感与原先一致 */
  font-family:var(--qt-font-ui);letter-spacing:normal;text-transform:none;
}
.metric-help::before {
  content:'';position:absolute;top:-5px;right:14px;width:8px;height:8px;
  background:var(--qt-bg-elev);border-left:1px solid var(--qt-line);border-top:1px solid var(--qt-line);
  transform:rotate(45deg);
}
.metric-help-text { margin:0; }
.metric-help-title { margin-bottom:6px;font-size:10px;letter-spacing:1px;color:var(--qt-text-2);text-transform:uppercase; }
.metric-help ul { list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:5px; }
.metric-help li { position:relative;padding-left:10px;color:var(--qt-text-1); }
.metric-help li::before { content:'';position:absolute;left:0;top:7px;width:4px;height:4px;border-radius:50%;background:var(--qt-accent); }
.metric-help b { font-weight:600;color:var(--qt-accent); }
.help-fade-enter-active, .help-fade-leave-active { transition:opacity .14s ease, transform .14s ease; }
.help-fade-enter-from, .help-fade-leave-to { opacity:0;transform:translateY(4px); }
.review-warn { margin:0 4px 4px;padding:8px 12px;border:1px solid color-mix(in srgb, var(--qt-warn) 35%, transparent);border-radius:8px;background:color-mix(in srgb, var(--qt-warn) 8%, transparent);font-size:11px;line-height:1.6;color:var(--qt-warn); }

.corr-warn { margin-left:auto;font-size:11px;color:var(--qt-warn); }
.corr-table { width:100%;border-collapse:collapse;font-family:var(--qt-font-num);font-size:12px;margin:8px 0; }
.corr-table th, .corr-table td { padding:6px 8px;border:1px solid var(--qt-line);text-align:center; }
.corr-table th { color:var(--qt-text-2);font-weight:500;font-size:11px; }

.range-select {
  height:32px;padding:0 10px;border:1px solid var(--qt-line);border-radius:6px;
  background:var(--qt-surface);color:var(--qt-text-1);font-family:var(--qt-font-num);
  font-size:12px;outline:none;cursor:pointer;
}
.range-select:focus { border-color:var(--qt-accent); }
.range-select option { background:var(--qt-bg-elev);color:var(--qt-text-1); }

td.profit { color:var(--qt-up); }
td.loss   { color:var(--qt-down); }

@media (max-width:900px) {
  .summary-grid { grid-template-columns:repeat(2,minmax(0,1fr)); }
  .chart-wrap { height:220px; }
}
.table-wrap { overflow-x:auto; }
@media (max-width:640px) {
  /* 手机上只留「日期 / 资产 / 当日盈亏 / 累计盈亏」，其余列收进横向滚动或隐藏 */
  .c-opt { display:none; }
  .data-table { font-size:11px; }
  .data-table th, .data-table td { padding:6px 8px; }
  /* 复盘四宫格固定 4 列会把「买入信号 3 条」挤成竖排 */
  .review-grid { grid-template-columns:repeat(2,minmax(0,1fr)); }
  /* auto-fit 在 330px 上退化成单列，每张卡只放一行字，太浪费竖屏 */
  .type-grid { grid-template-columns:repeat(2,minmax(0,1fr)); }
  .blocked-grid { grid-template-columns:repeat(2,minmax(0,1fr)); }
  /* 空态卡在手机上 48px 内边距太高，一屏只放得下空话 */
  .chart-card .empty-state { padding:28px 16px !important; }
  /* 复盘标题 + 数据时间：手机上别挤在一行里折行 */
  .card-header { flex-wrap:wrap; gap:4px 8px; }
  .review-stamp { margin-left:0;white-space:normal; }
  /* 口径浮层：390px 下依旧从胶囊右缘向左展开，宽度由 min() 卡死 —— 不出视口、不撑横向滚动 */
  .metric-help { left:auto;right:0;width:max-content;max-width:min(320px, calc(100vw - 32px)); }
}
</style>
