<template>
  <div>
    <div class="page-header">
      <div>
        <div class="page-title">回测<span class="page-kicker">BACKTEST</span></div>
        <div class="page-subtitle">策略回测引擎</div>
      </div>
      <div style="display:flex;gap:8px;align-items:center">
        <button class="btn btn-ghost" @click="loadHistory">↻ 历史</button>
      </div>
    </div>

    <!-- 配置表单 -->
    <div class="card">
      <div class="card-header">回测配置</div>
      <div class="card-body">
        <div class="bt-form">
          <div class="bt-row">
            <div class="cfg-group">
              <label class="cfg-label">开始日期</label>
              <input class="cfg-input" type="date" v-model="form.start_date" :class="{ 'has-err': errors.start_date }" />
              <div v-if="errors.start_date" class="field-err">{{ errors.start_date }}</div>
            </div>
            <div class="cfg-group">
              <label class="cfg-label">结束日期</label>
              <input class="cfg-input" type="date" v-model="form.end_date" :class="{ 'has-err': errors.end_date }" />
              <div v-if="errors.end_date" class="field-err">{{ errors.end_date }}</div>
            </div>
            <div class="cfg-group">
              <label class="cfg-label">初始资金</label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="form.initial_cash" min="10000" step="100000" :class="{ 'has-err': errors.initial_cash }" /><span class="unit">元</span></div>
              <div v-if="errors.initial_cash" class="field-err">{{ errors.initial_cash }}</div>
            </div>
          </div>
          <div class="bt-row">
            <div class="cfg-group">
              <label class="cfg-label">每日买入上限</label>
              <input class="cfg-input" type="number" v-model.number="form.top_n" min="1" max="10" :class="{ 'has-err': errors.top_n }" />
              <div v-if="errors.top_n" class="field-err">{{ errors.top_n }}</div>
            </div>
            <div class="cfg-group">
              <label class="cfg-label">最大持仓数</label>
              <input class="cfg-input" type="number" v-model.number="form.max_stocks" min="1" max="20" :class="{ 'has-err': errors.max_stocks }" />
              <div v-if="errors.max_stocks" class="field-err">{{ errors.max_stocks }}</div>
            </div>
            <div class="cfg-group">
              <label class="cfg-label">单股仓位上限</label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="form.max_position_pct" min="5" max="100" step="5" :class="{ 'has-err': errors.max_position_pct }" /><span class="unit">%</span></div>
              <div v-if="errors.max_position_pct" class="field-err">{{ errors.max_position_pct }}</div>
            </div>
          </div>
          <div class="bt-row">
            <div class="cfg-group">
              <label class="cfg-label" data-tip="pct=固定百分比；atr=入场时按波动率锁定止损线（成本-N×ATR）">止损模式</label>
              <select class="cfg-input" v-model="form.stop_loss_mode">
                <option value="pct">固定百分比</option>
                <option value="atr">ATR 动态</option>
              </select>
            </div>
            <div class="cfg-group" v-if="form.stop_loss_mode === 'pct'">
              <label class="cfg-label">止损线</label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="form.stop_loss_pct" min="3" max="30" :class="{ 'has-err': errors.stop_loss_pct }" /><span class="unit">%</span></div>
              <div v-if="errors.stop_loss_pct" class="field-err">{{ errors.stop_loss_pct }}</div>
            </div>
            <div class="cfg-group" v-else>
              <label class="cfg-label" data-tip="止损线 = 买入价 - N × 入场日ATR">ATR 止损倍数</label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="form.atr_stop_multiplier" min="1" max="5" step="0.5" :class="{ 'has-err': errors.atr_stop_multiplier }" /><span class="unit">×ATR</span></div>
              <div v-if="errors.atr_stop_multiplier" class="field-err">{{ errors.atr_stop_multiplier }}</div>
            </div>
            <div class="cfg-group">
              <label class="cfg-label">止盈线</label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="form.take_profit_pct" min="5" max="200" :class="{ 'has-err': errors.take_profit_pct }" /><span class="unit">%</span></div>
              <div v-if="errors.take_profit_pct" class="field-err">{{ errors.take_profit_pct }}</div>
            </div>
          </div>
          <div class="bt-row">
            <div class="cfg-group">
              <label class="cfg-label" data-tip="pct=按仓位上限买入；atr=每笔风险额/波动率决定数量，波动大买得少">仓位模式</label>
              <select class="cfg-input" v-model="form.position_mode">
                <option value="pct">固定百分比</option>
                <option value="atr">ATR 动态</option>
              </select>
            </div>
            <div class="cfg-group" v-if="form.position_mode === 'atr'">
              <label class="cfg-label" data-tip="每笔交易愿意承担的风险占总资产比例">ATR 单笔风险</label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="form.atr_risk_pct" min="0.5" max="5" step="0.5" :class="{ 'has-err': errors.atr_risk_pct }" /><span class="unit">%</span></div>
              <div v-if="errors.atr_risk_pct" class="field-err">{{ errors.atr_risk_pct }}</div>
            </div>
            <div class="cfg-group" :class="{ 'span-2': form.position_mode !== 'atr' }">
              <label class="cfg-label">回测标的（逗号分隔，留空用监控列表）</label>
              <input class="cfg-input" type="text" v-model="form.universe_str" placeholder="例如: 600519,000858,512480" />
            </div>
          </div>
          <div class="cfg-actions">
            <span v-if="showHiddenHint" class="bt-hint">有其他模式下的参数不合法，切回对应模式可修改</span>
            <button class="btn btn-primary" :disabled="running || hasError" @click="startBacktest">
              {{ running ? `回测中 ${progress.pct||0}%...` : '开始回测' }}
            </button>
          </div>
          <div v-if="running" class="bt-progress">
            <div class="bt-progress-bar"><div class="bt-progress-fill" :style="{width: (progress.pct||0)+'%'}"></div></div>
            <span class="bt-progress-text">{{ progress.message || '运行中...' }}</span>
            <span v-if="pollErr" class="mini-err" :title="pollErr">结果获取失败 · <button type="button" class="link-btn" @click="pollTask(currentTaskId)">重试</button></span>
          </div>
        </div>
      </div>
    </div>

    <!-- ML 交易裁判 -->
    <div class="card">
      <div class="card-header" data-tip="从回测历史学习，自动否决与历史亏损交易特征相似的买入信号">
        <span>
          ⚖ ML 交易裁判
          <span v-if="umpire.trained" class="tag tag-pass" style="margin-left:8px">已训练</span>
          <!-- 状态没取到时别拿「未训练」冒充：那会把「接口挂了」说成「模型没练」 -->
          <span v-else-if="!umpireErr" class="tag tag-hold" style="margin-left:8px">未训练</span>
          <span v-if="umpireErr" class="mini-err" :title="umpireErr">裁判状态加载失败</span>
          <span v-if="umpire.new_samples > 0" class="tag tag-pending" style="margin-left:6px"
                :data-tip="`回测又积累了 ${umpire.new_samples} 笔新的已平仓样本，重训可让裁判学到最新经验`">
            +{{ umpire.new_samples }} 新样本，建议重训
          </span>
        </span>
      </div>
      <div class="card-body">
        <div class="umpire-row" v-if="umpire.trained">
          <div class="umpire-stat"><label>训练样本</label><strong>{{ umpire.n_samples }}</strong></div>
          <div class="umpire-stat"><label>历史胜率</label><strong>{{ fmtPct(umpire.win_ratio, 1) }}</strong></div>
          <div class="umpire-stat"><label>交叉验证准确率</label><strong>{{ fmtPct(umpire.accuracy, 1) }}</strong></div>
          <div class="umpire-stat"><label>否决阈值</label><strong>&lt; {{ fmtPct(umpire.veto_threshold, 1) }}</strong></div>
          <div class="umpire-stat"><label>训练时间</label><strong style="font-size:13px">{{ umpire.trained_at }}</strong></div>
        </div>
        <!-- 状态未知时不渲染「样本不足」的说明：那套数字是默认值，不是真实情况 -->
        <div v-else-if="!umpireErr" class="umpire-hint">
          裁判模型从回测交易记录中学习「什么样的买入信号最终赚钱」。
          当前可用训练样本：<b class="amber">{{ umpire.available_samples ?? 0 }}</b> 笔，
          其中盈利 <b class="amber">{{ umpire.available_positives ?? 0 }}</b> 笔。
          <template v-if="!canTrain">
            训练至少需要 <b>{{ umpire.min_positives ?? 20 }}</b> 笔盈利样本 ——
            胜率这么低时训出来的模型会把<b>所有</b>买入都判成低概率，那不是裁判，是停牌。
            请先多跑几次<span class="amber">盈利样本更多</span>的长区间回测。
          </template>
        </div>
        <div v-if="!umpire.trained && umpire.reason" class="umpire-warn">{{ umpire.reason }}</div>
        <div class="umpire-importance" v-if="umpire.trained && topFeatures.length">
          <label class="cfg-label" style="margin-bottom:6px">特征重要性 TOP5</label>
          <div class="imp-bars">
            <div class="imp-row" v-for="f in topFeatures" :key="f.name">
              <span class="imp-name">{{ featureLabel(f.name) }}</span>
              <div class="imp-bar"><div class="imp-fill" :style="{width: f.pct+'%'}"></div></div>
              <span class="imp-val num">{{ f.value }}</span>
            </div>
          </div>
        </div>
        <div class="cfg-actions">
          <button class="btn btn-primary" :disabled="training || !canTrain" @click="trainUmpire">
            {{ training ? '训练中...' : (umpire.trained ? '重新训练裁判' : (canTrain ? '训练裁判模型' : '盈利样本不足，暂不训练')) }}
          </button>
        </div>
      </div>
    </div>

    <!-- 结果展示 -->
    <template v-if="result">
      <!-- 指标卡片 -->
      <div class="card summary-card">
        <div class="summary-grid">
          <div class="summary-item" :class="result.metrics.total_return >= 0 ? 'profit' : 'loss'">
            <label>总收益</label>
            <strong>{{ fmtPct(result.metrics.total_return / 100) }}</strong>
          </div>
          <div class="summary-item" :class="result.metrics.annual_return >= 0 ? 'profit' : 'loss'">
            <label>年化收益</label>
            <strong>{{ fmtPct(result.metrics.annual_return / 100) }}</strong>
          </div>
          <div class="summary-item loss">
            <label>最大回撤</label>
            <strong>{{ fmtPct(result.metrics.max_drawdown / 100) }}</strong>
          </div>
          <div class="summary-item">
            <label>夏普比率</label>
            <strong>{{ result.metrics.sharpe }}</strong>
          </div>
          <div class="summary-item">
            <label>胜率</label>
            <strong>{{ fmtPct(result.metrics.win_rate / 100) }}</strong>
          </div>
          <div class="summary-item">
            <label>总盈亏比</label>
            <strong>{{ result.metrics.profit_factor }}</strong>
          </div>
          <div class="summary-item">
            <label>交易次数</label>
            <strong>{{ result.metrics.total_trades }}</strong>
          </div>
          <div class="summary-item">
            <label>平均持仓天数</label>
            <strong>{{ result.metrics.avg_hold_days }}</strong>
          </div>
        </div>
      </div>

      <!-- 净值曲线 -->
      <div class="card chart-card">
        <div class="card-header">净值曲线</div>
        <div class="chart-wrap" v-if="result.nav_curve && result.nav_curve.length">
          <v-chart :option="navOption" autoresize />
        </div>
      </div>

      <!-- 回撤曲线 -->
      <div class="card chart-card">
        <div class="card-header">回撤曲线</div>
        <div class="chart-wrap" v-if="result.nav_curve && result.nav_curve.length">
          <v-chart :option="drawdownOption" autoresize />
        </div>
      </div>

      <!-- 交易明细 -->
      <div class="card">
        <div class="card-header">交易明细（共 {{ result.orders.length }} 笔）</div>
        <div class="table-wrap" v-if="result.orders && result.orders.length">
          <table class="data-table">
            <thead>
              <tr>
                <th>日期</th><th>代码</th><th>方向</th><th class="c-opt">价格</th>
                <th class="c-opt">数量</th><th class="c-opt">金额</th><th>盈亏</th><th class="c-opt">持仓天数</th><th class="c-opt">原因</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(o, i) in result.orders" :key="i"
                  :class="o.action === '卖出' ? (o.pnl >= 0 ? 'row-profit' : 'row-loss') : ''">
                <td class="mono">{{ o.date }}</td>
                <td class="mono">{{ o.code }}</td>
                <td>{{ o.action }}</td>
                <td class="mono c-opt">{{ o.price }}</td>
                <td class="mono c-opt">{{ o.quantity }}</td>
                <td class="mono c-opt">{{ fmtNum(o.amount) }}</td>
                <td class="mono" :class="o.pnl > 0 ? 'c-up' : o.pnl < 0 ? 'c-down' : ''">{{ fmtMoney(o.pnl) }}</td>
                <td class="mono c-opt">{{ o.hold_days ?? '' }}</td>
                <td class="c-opt">{{ o.reason || (o.score ? `评分${o.score}` : '') }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </template>

    <!-- 回测对比 -->
    <div class="card" v-if="compare">
      <div class="card-header">
        回测对比（{{ compare.runs.length }} 次）
        <button class="btn btn-ghost btn-sm" @click="compare = null">✕ 关闭对比</button>
      </div>
      <div class="chart-wrap" style="height:340px">
        <v-chart :option="compareOption" autoresize />
      </div>
      <div class="table-wrap">
        <table class="data-table">
          <thead><tr><th></th><th>区间 · 参数</th><th>总收益</th><th class="c-opt">年化</th><th>最大回撤</th><th class="c-opt">夏普</th><th class="c-opt">胜率</th><th class="c-opt">交易数</th></tr></thead>
          <tbody>
            <tr v-for="(r, i) in compare.runs" :key="r.task_id" :class="{ 'best-row': i === compare.bestIdx }">
              <td><span class="cmp-dot" :style="{background: cmpColor(i)}"></span></td>
              <td class="mono">{{ r.label }}<span v-if="i === compare.bestIdx"> 🏆</span></td>
              <td class="mono" :class="(r.metrics?.total_return||0) >= 0 ? 'c-up' : 'c-down'">{{ fmtPct(r.metrics?.total_return / 100) }}</td>
              <td class="mono c-opt">{{ fmtPct(r.metrics?.annual_return / 100) }}</td>
              <td class="mono">{{ fmtPct(r.metrics?.max_drawdown / 100) }}</td>
              <td class="mono c-opt">{{ r.metrics?.sharpe }}</td>
              <td class="mono c-opt">{{ fmtPct(r.metrics?.win_rate / 100) }}</td>
              <td class="mono c-opt">{{ r.metrics?.total_trades }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 历史回测列表（请求失败时就地提示；空态只表示「确实没有历史」） -->
    <div class="card" v-if="!result">
      <div class="card-header">
        <span>
          历史回测
          <span v-if="compareSel.length" class="num" style="margin-left:8px;color:var(--qt-accent)">已选 {{ compareSel.length }}/4</span>
          <span v-if="histErr" class="mini-err" :title="histErr">历史加载失败 · <button type="button" class="link-btn" @click="loadHistory">重试</button></span>
        </span>
        <button v-if="compareSel.length >= 2" class="btn btn-primary btn-sm" :disabled="comparing" @click="runCompare">
          {{ comparing ? '加载中...' : '⊕ 对比选中' }}
        </button>
      </div>
      <div class="table-wrap" v-if="history.length">
        <table class="data-table">
          <thead><tr><th data-tip="勾选 2~4 次回测进行净值曲线对比"></th><th>时间</th><th class="hide-sm">区间</th><th class="c-opt">标的数</th><th>总收益</th><th class="hide-sm">最大回撤</th><th class="c-opt">夏普</th><th>操作</th></tr></thead>
          <tbody>
            <tr v-for="h in history" :key="h.task_id">
              <td><input type="checkbox" class="cmp-check" :checked="compareSel.includes(h.task_id)" @change="toggleCompare(h.task_id)" /></td>
              <td class="mono">{{ fmtShort(h.created_at) }}</td>
              <td class="mono hide-sm">{{ fmtRange(h.config?.start_date, h.config?.end_date) }}</td>
              <td class="c-opt">{{ h.config?.universe?.length || 0 }}</td>
              <td class="mono" :class="(h.metrics?.total_return||0) >= 0 ? 'c-up' : 'c-down'">{{ fmtPct(h.metrics?.total_return / 100) }}</td>
              <td class="mono hide-sm">{{ fmtPct(h.metrics?.max_drawdown / 100) }}</td>
              <td class="mono c-opt">{{ h.metrics?.sharpe }}</td>
              <td><button class="btn btn-ghost btn-sm" @click="loadResult(h.task_id)">查看</button></td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-else-if="!histErr" class="empty-state" style="padding:24px">暂无历史回测</div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { api } from '../api'
import { useToastStore } from '../stores/toast'
import { use } from 'echarts/core'
import { LineChart, BarChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, DataZoomComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import VChart from 'vue-echarts'
import { useChartPalette } from '../composables/useChartPalette'
import { fmtMoney, fmtNum, fmtPct } from '../utils/format.js'
import { errBrief } from '../utils/errors.js'

use([LineChart, BarChart, GridComponent, TooltipComponent, DataZoomComponent, CanvasRenderer])

const toast = useToastStore()
const pal = useChartPalette()

const today = new Date()
const threeMonthsAgo = new Date(today)
threeMonthsAgo.setMonth(threeMonthsAgo.getMonth() - 3)
const fmtDate = d => d.toISOString().slice(0, 10)
/* 手机上把「2026-07-17T21:31」和「2026-01-05 ~ 2026-06-30」压短，避免历史表被顶出屏 */
const fmtShort = t => (t ? String(t).slice(5, 16).replace('T', ' ') : '—')
const fmtRange = (a, b) => {
  if (!a || !b) return '—'
  return `${String(a).slice(5)} ~ ${String(b).slice(5)}`
}

const form = ref({
  start_date: fmtDate(threeMonthsAgo),
  end_date: fmtDate(today),
  initial_cash: 1000000,
  top_n: 3,
  max_stocks: 5,
  max_position_pct: 20,
  stop_loss_mode: 'pct',
  stop_loss_pct: 8,
  atr_stop_multiplier: 2.0,
  position_mode: 'pct',
  atr_risk_pct: 1,
  take_profit_pct: 20,
  universe_str: '',
})

// ── 客户端即时校验（与控件 min/max 对齐）────────────────
// min/max 只是 HTML 提示，脚本改值或粘贴能绕过，提交前必须自己再拦一次
const toNum = v => (v === '' || v === null || v === undefined) ? NaN : Number(v)
const inRange = (v, min, max) => {
  const n = toNum(v)
  return Number.isFinite(n) && n >= min && n <= max
}

// 第一层：全量校验。隐藏字段照常算，值留在 rawErrors 里，切回对应模式时提示不会丢
const rawErrors = computed(() => {
  const f = form.value
  const e = {}

  // 1) 初始资金：整数且 ≥ 10000
  const cash = toNum(f.initial_cash)
  if (Number.isNaN(cash)) e.initial_cash = '请填写初始资金'
  else if (!Number.isInteger(cash)) e.initial_cash = '需为整数'
  else if (cash < 10000) e.initial_cash = '至少 10000 元'

  // 2~8) 数字区间，与各自控件的 min/max 一致
  if (!inRange(f.top_n, 1, 10)) e.top_n = '范围 1–10'
  if (!inRange(f.max_stocks, 1, 20)) e.max_stocks = '范围 1–20'
  if (!inRange(f.max_position_pct, 5, 100)) e.max_position_pct = '范围 5–100'
  if (!inRange(f.stop_loss_pct, 3, 30)) e.stop_loss_pct = '范围 3–30'
  if (!inRange(f.atr_stop_multiplier, 1, 5)) e.atr_stop_multiplier = '范围 1–5'
  if (!inRange(f.take_profit_pct, 5, 200)) e.take_profit_pct = '范围 5–200'
  if (!inRange(f.atr_risk_pct, 0.5, 5)) e.atr_risk_pct = '范围 0.5–5'

  // 9) 区间：两端必填且 start ≤ end（日期是 YYYY-MM-DD，字符串比较即时间序）
  if (!f.start_date) e.start_date = '请选择开始日期'
  if (!f.end_date) e.end_date = '请选择结束日期'
  else if (f.start_date && f.start_date > f.end_date) e.end_date = '结束日期不能早于开始日期'

  return e
})

// 第二层：可见性。必须和模板里的 v-if/v-else 一一对齐，
// 否则又会出现「红字看不见、按钮却被按灰」
const visibleKeys = computed(() => {
  const f = form.value
  const keys = new Set([
    'start_date', 'end_date',          // 日期永远可见
    'initial_cash', 'top_n', 'max_stocks', 'max_position_pct', 'take_profit_pct',
  ])
  // 止损线(pct 支) 与 ATR 止损倍数(else 支) 二选一
  if (f.stop_loss_mode === 'pct') keys.add('stop_loss_pct')
  else keys.add('atr_stop_multiplier')
  // ATR 单笔风险只在 atr 仓位模式下渲染
  if (f.position_mode === 'atr') keys.add('atr_risk_pct')
  return keys
})

// 对外只暴露可见项：hasError / 按钮禁用 / startBacktest 拦截都看这一层
const errors = computed(() => Object.fromEntries(
  Object.entries(rawErrors.value).filter(([k]) => visibleKeys.value.has(k))
))

const hasError = computed(() => Object.keys(errors.value).length > 0)

// 隐藏字段有错但当前看不见时，按钮旁补一句原因，避免「灰着但没理由」
const hiddenErrorCount = computed(() =>
  Object.keys(rawErrors.value).filter(k => !visibleKeys.value.has(k)).length)
const showHiddenHint = computed(() => hiddenErrorCount.value > 0 && !hasError.value)

const running  = ref(false)
const progress = ref({})
const result   = ref(null)
const history  = ref([])
const umpire   = ref({ trained: false })
const training = ref(false)
// 三处请求失败的错误文本：留在页面上，才分得清「接口挂了」和「本来就没有」
const histErr       = ref('')
const umpireErr     = ref('')
const pollErr       = ref('')
const currentTaskId = ref('')
// 盈利样本不够时不许训：胜率 12% 的数据训出来只会「永久停牌」，按钮先禁掉。
const canTrain = computed(() => umpire.value.trained
  || (umpire.value.available_positives ?? 0) >= (umpire.value.min_positives ?? 20))
let pollTimer  = null

onMounted(() => { loadHistory(); loadUmpire() })

async function loadHistory() {
  try {
    const res = await api.getBacktestHistory(20)
    history.value = res.data || []
    histErr.value = ''
  } catch (e) {
    histErr.value = errBrief(e)
  }
}

async function loadUmpire() {
  try {
    umpire.value = (await api.umpireStatus()).data || { trained: false }
    umpireErr.value = ''
  } catch (e) {
    umpireErr.value = errBrief(e)
  }
}

async function trainUmpire() {
  training.value = true
  try {
    const res = await api.umpireTrain({})
    toast.success(`训练完成：${res.data.n_samples} 样本，交叉验证准确率 ${fmtPct(res.data.accuracy, 1)}`)
    await loadUmpire()
  } catch (e) {
    toast.error(e.response?.data?.detail || e.message)
  } finally { training.value = false }
}

const FEATURE_LABELS = {
  score: '综合评分', vote_boll: '布林线', vote_ma: '均线/EMA', vote_kdj_macd: 'KDJ+MACD',
  vote_rsi: 'RSI', vote_arbr: 'ARBR情绪', vote_aroon: 'Aroon趋势', vote_rsrs: 'RSRS择时',
  boll_position: '布林带位置', rsi14: 'RSI14', atr_ratio: 'ATR比率',
  day_pct_chg: '当日涨跌幅', volume_ratio: '量比',
}
const featureLabel = n => FEATURE_LABELS[n] || n

const topFeatures = computed(() => {
  const imp = umpire.value.feature_importance || {}
  const entries = Object.entries(imp).sort((a, b) => b[1] - a[1]).slice(0, 5)
  const max = entries[0]?.[1] || 1
  return entries.map(([name, value]) => ({ name, value, pct: Math.round(value / max * 100) }))
})

async function startBacktest() {
  // 只拦当前可见字段；隐藏模式下的非法值不阻止提交，原样发给后端由其兜底/取默认
  if (hasError.value) return   // 按钮已 disabled，这里再兜一道（脚本/回车触发）
  running.value = true
  result.value = null
  progress.value = { pct: 0, message: '提交中...' }
  try {
    const f = form.value
    const universe = f.universe_str.trim()
      ? f.universe_str.split(/[,，\s]+/).filter(Boolean)
      : []
    const res = await api.startBacktest({
      start_date: f.start_date,
      end_date: f.end_date,
      initial_cash: f.initial_cash,
      top_n: f.top_n,
      universe,
      risk_overrides: {
        max_stocks: f.max_stocks,
        max_position_pct: f.max_position_pct / 100,
        stop_loss_mode: f.stop_loss_mode,
        stop_loss_pct: f.stop_loss_pct / 100,
        atr_stop_multiplier: f.atr_stop_multiplier,
        position_mode: f.position_mode,
        atr_risk_pct: f.atr_risk_pct / 100,
        take_profit_pct: f.take_profit_pct / 100,
      },
    })
    const taskId = res.data.task_id
    currentTaskId.value = taskId
    pollErr.value = ''
    pollTimer = setInterval(() => pollTask(taskId), 2000)
  } catch (e) {
    running.value = false
    toast.error('提交失败: ' + (e.response?.data?.detail || e.message))
  }
}

async function pollTask(taskId) {
  try {
    const res = await api.getBacktest(taskId)
    const data = res.data
    pollErr.value = ''
    if (data.status === 'running') {
      progress.value = data.progress || progress.value
      // 失败重试进来时定时器已被清掉，这里补挂回去，进度才会继续走
      if (!pollTimer) pollTimer = setInterval(() => pollTask(taskId), 2000)
      return
    }
    clearInterval(pollTimer)
    pollTimer = null
    running.value = false
    if (data.status === 'done') {
      result.value = data
      loadHistory()
    } else {
      toast.error('回测失败: ' + (data.error || '未知错误'))
    }
  } catch (e) {
    clearInterval(pollTimer)
    pollTimer = null
    // 不再静默收工：保持 running，让进度条旁显示「结果获取失败 · 重试」
    pollErr.value = errBrief(e)
  }
}

async function loadResult(taskId) {
  try {
    const res = await api.getBacktest(taskId)
    result.value = res.data
  } catch (e) {
    // 点「查看」时静默失败会让用户以为这条记录空了
    toast.error('结果加载失败：' + errBrief(e))
  }
}

// ── 回测对比 ──────────────────────────────────────────
const compareSel = ref([])
const compare = ref(null)
const comparing = ref(false)
// 对比曲线配色：跟随主题（accent / up / down 取自 palette，青蓝为两套主题通用的补充色），保证 4 色两两不同
const cmpColors = computed(() => {
  const p = pal.value
  return [p.accent, p.up, '#22c3dd', p.down]
})
const cmpColor = i => cmpColors.value[i % cmpColors.value.length]

function toggleCompare(taskId) {
  const i = compareSel.value.indexOf(taskId)
  if (i >= 0) compareSel.value.splice(i, 1)
  else if (compareSel.value.length < 4) compareSel.value.push(taskId)
}

function shortLabel(cfg) {
  if (!cfg) return '?'
  const range = `${(cfg.start_date || '').slice(5)}~${(cfg.end_date || '').slice(5)}`
  const ro = cfg.risk_overrides || {}
  const parts = [range]
  if (ro.stop_loss_mode === 'atr') parts.push(`ATR×${ro.atr_stop_multiplier ?? 2}`)
  else if (ro.stop_loss_pct != null) parts.push(`止损${fmtPct(ro.stop_loss_pct, 0)}`)
  if (ro.take_profit_pct != null) parts.push(`止盈${fmtPct(ro.take_profit_pct, 0)}`)
  if (cfg.factor_weights && Object.keys(cfg.factor_weights).length) parts.push(`${Object.keys(cfg.factor_weights).length}因子`)
  return parts.join(' · ')
}

async function runCompare() {
  comparing.value = true
  try {
    const runs = []
    for (const tid of compareSel.value) {
      const res = await api.getBacktest(tid)
      const d = res.data
      if (d.status === 'done') {
        runs.push({
          task_id: tid,
          label: shortLabel(d.config),
          nav_curve: d.nav_curve || [],
          metrics: d.metrics || {},
        })
      }
    }
    if (runs.length < 2) { toast.error('可对比的完整结果不足 2 个'); return }
    let bestIdx = 0
    runs.forEach((r, i) => {
      if ((r.metrics.sharpe ?? -999) > (runs[bestIdx].metrics.sharpe ?? -999)) bestIdx = i
    })
    compare.value = { runs, bestIdx }
    result.value = null   // 收起单个结果视图，突出对比
  } finally { comparing.value = false }
}

const compareOption = computed(() => {
  if (!compare.value) return {}
  const series = compare.value.runs.map((r, i) => ({
    name: r.label,
    type: 'line',
    smooth: true,
    symbol: 'none',
    lineStyle: { width: 2, color: cmpColors.value[i % cmpColors.value.length] },
    itemStyle: { color: cmpColors.value[i % cmpColors.value.length] },
    data: r.nav_curve.map(p => [p.date, p.nav]),
  }))
  return {
    tooltip: { trigger: 'axis', valueFormatter: v => Number(v).toFixed(4) },
    legend: { textStyle: { color: pal.value.axis, fontSize: 11 }, top: 4, type: 'scroll' },
    grid: { left: 60, right: 20, top: 40, bottom: 30 },
    xAxis: { type: 'time', axisLabel: { color: pal.value.axis, fontSize: 10, hideOverlap: true, showMinLabel: false, showMaxLabel: false } },
    yAxis: { type: 'value', scale: true, axisLabel: { color: pal.value.axis, formatter: v => v.toFixed(2) },
             splitLine: { lineStyle: { color: pal.value.split } } },
    series,
  }
})

const navOption = computed(() => {
  if (!result.value?.nav_curve) return {}
  const curve = result.value.nav_curve
  return {
    tooltip: { trigger: 'axis', formatter: p => `${p[0].axisValue}<br/>净值: ${p[0].value}` },
    grid: { left: 60, right: 20, top: 20, bottom: 60 },
    xAxis: { type: 'category', data: curve.map(p => p.date), axisLabel: { color: pal.value.axis, fontSize: 10, hideOverlap: true, showMinLabel: false, showMaxLabel: false } },
    yAxis: { type: 'value', min: d => Math.floor(d.min * 100) / 100, axisLabel: { color: pal.value.axis }, splitLine: { lineStyle: { color: pal.value.split } } },
    dataZoom: [{ type: 'inside' }, { type: 'slider', height: 20, bottom: 5 }],
    series: [{
      type: 'line', data: curve.map(p => p.nav), smooth: true, symbol: 'none',
      lineStyle: { color: pal.value.accent, width: 2 },
      areaStyle: { color: { type: 'linear', x: 0, y: 0, x2: 0, y2: 1, colorStops: [{ offset: 0, color: pal.value.areaTop }, { offset: 1, color: pal.value.areaBottom }] } },
    }],
  }
})

const drawdownOption = computed(() => {
  if (!result.value?.nav_curve) return {}
  const curve = result.value.nav_curve
  const navs = curve.map(p => p.nav)
  let peak = navs[0]
  const dd = navs.map(n => {
    if (n > peak) peak = n
    return -((peak - n) / peak * 100)
  })
  return {
    tooltip: { trigger: 'axis', formatter: p => `${p[0].axisValue}<br/>回撤: ${p[0].value.toFixed(2)}%` },
    grid: { left: 60, right: 20, top: 20, bottom: 60 },
    xAxis: { type: 'category', data: curve.map(p => p.date), axisLabel: { color: pal.value.axis, fontSize: 10, hideOverlap: true, showMinLabel: false, showMaxLabel: false } },
    yAxis: { type: 'value', axisLabel: { color: pal.value.axis, formatter: v => v + '%' }, splitLine: { lineStyle: { color: pal.value.split } } },
    dataZoom: [{ type: 'inside' }, { type: 'slider', height: 20, bottom: 5 }],
    series: [{
      type: 'line', data: dd.map(v => Math.round(v * 100) / 100), smooth: true, symbol: 'none',
      lineStyle: { color: pal.value.down, width: 1.5 },
      areaStyle: { color: pal.value.downArea },
    }],
  }
})
</script>

<style scoped>
.card { margin-bottom:16px; }
.summary-card { padding:18px 22px; }
.chart-wrap { height:300px;padding:12px; }

.bt-form { display:flex;flex-direction:column;gap:12px; }
/* 1fr 的隐含下限是 auto（= min-content），日期/下拉的固有宽度会把轨道顶宽；minmax(0,1fr) 才允许列被压缩 */
.bt-row { display:grid;grid-template-columns:repeat(3, minmax(0, 1fr));gap:12px; }
/* 栅格项默认 min-width:auto，会把 input 的 min-content 传成轨道下限；归零后列宽只由容器决定 */
.bt-form .cfg-group { min-width:0; }
.bt-form .cfg-input { min-width:0;max-width:100%; }
/* 「回测标的」桌面占 2 列；用类而不是行内样式，窄屏才能整行铺满 */
.bt-form .cfg-group.span-2 { grid-column:span 2; }
/* 数字输入的单位做成「框内后缀」：全局 .risk-row 的 flex:1 会把 .unit 挤到框外 8px 的列边距里 */
.bt-form .risk-row { position:relative; }
.bt-form .risk-row .cfg-input { flex:1 1 auto;width:auto;min-width:0;padding-right:58px; }
.bt-form .risk-row .unit {
  position:absolute;right:14px;top:50%;transform:translateY(-50%);
  font-family:var(--qt-font-num);font-size:12px;color:var(--qt-text-3);
  letter-spacing:.01em;pointer-events:none;
}
/* 主操作按钮收窄右对齐：通栏大按钮像落地页，不像控制台 */
.cfg-actions { display:flex;justify-content:flex-end;align-items:center;gap:10px;flex-wrap:wrap;margin-top:4px; }
.cfg-actions .btn { min-width:168px; }
/* 隐藏模式参数非法时的就地说明：按钮仍可点，只是提醒切回去能改，故用警示色而非错误红 */
.bt-hint { font-size:11px;line-height:1.5;color:var(--qt-warn);text-align:right;max-width:34ch; }
.bt-progress { margin-top:8px; }
.bt-progress-bar { height:4px;border-radius:2px;background:var(--qt-line);overflow:hidden; }
.bt-progress-fill { height:100%;background:var(--qt-accent);transition:width .3s; }
.bt-progress-text { font-size:11px;color:var(--qt-text-2);margin-top:4px;display:block; }

/* 字段级校验：红字提示 + 输入框红边（--qt-up 在本文件即红色） */
.field-err { color:var(--qt-up); font-size:11px; margin-top:4px; }
input.has-err { border-color:var(--qt-up) !important; }

/* 接口失败的就地提示：用 warn 色（这不是校验错误），重试做成文字链 */
.mini-err { color:var(--qt-warn);font-size:12px; }
.link-btn { background:none;border:none;color:var(--qt-accent);text-decoration:underline;cursor:pointer;font-size:inherit;font-family:inherit; }

.umpire-row { display:grid;grid-template-columns:repeat(5,1fr);gap:12px;margin-bottom:12px; }
.umpire-stat { text-align:center;border:1px solid var(--qt-line);border-radius:6px;padding:10px;background:rgba(255,255,255,0.02); }
.umpire-stat label { display:block;font-size:11px;color:var(--qt-text-2);margin-bottom:4px; }
.umpire-stat strong { font-size:16px;font-family:var(--font-num); }
.umpire-hint { color:var(--qt-text-2);font-size:13px;line-height:1.7;padding:8px 4px;max-width:88ch; }
.umpire-warn { margin:0 4px 8px;font-size:12px;line-height:1.6;color:var(--qt-accent);
  border-left:2px solid var(--qt-accent);padding:6px 10px;background:rgba(245,158,11,0.06);border-radius:0 6px 6px 0; }
.umpire-hint .amber { color:var(--qt-accent);font-family:var(--font-num); }
.umpire-importance { margin-top:12px; }
.imp-bars { display:flex;flex-direction:column;gap:6px; }
.imp-row { display:flex;align-items:center;gap:10px; }
.imp-name { width:90px;font-size:12px;color:var(--qt-text-2);text-align:right;flex-shrink:0; }
.imp-bar { flex:1;height:6px;background:rgba(255,255,255,0.06);border-radius:3px;overflow:hidden; }
.imp-fill { height:100%;background:linear-gradient(90deg,var(--qt-accent),#f0c060);border-radius:3px; }
.imp-val { width:40px;font-size:11px;color:var(--qt-text-2); }

.summary-grid { display:grid;grid-template-columns:repeat(4, 1fr);gap:12px; }
.summary-item { text-align:center; }
.summary-item label { display:block;font-size:11px;color:var(--qt-text-2);margin-bottom:4px; }
.summary-item strong { font-size:18px;font-family:var(--font-num); }
.summary-item.profit strong { color:var(--qt-up); }    /* 红盈 */
.summary-item.loss strong { color:var(--qt-down); }    /* 绿亏 */

@media (max-width:900px) {
  .umpire-row { grid-template-columns:repeat(2,1fr); }
  .summary-grid { grid-template-columns:repeat(2,1fr); }
  .bt-row { grid-template-columns:1fr; }
  /* 单列时 .cfg-label 宽=整列，而 data-tip 气泡是 nowrap 的绝对定位盒，居中后有一半落到列外，
     给 .bt-form 平白加了 ~30px scrollWidth（390 下实测）。改成贴列左、可换行，宽高都算在列宽内 */
  .bt-form .cfg-label[data-tip]::after {
    left:0;transform:none;white-space:normal;
    max-width:100%;box-sizing:border-box;
  }
  /* 单列时 span 2 会多造一条 0px 隐式列，把同行的下拉压窄一个 gap */
  .bt-form .cfg-group.span-2 { grid-column:auto; }
}

.table-wrap { overflow-x:auto;max-height:500px;overflow-y:auto; }
@media (max-width:640px) {
  /* 手机上回测三种表都只留核心列（成交明细留 日期/代码/方向/盈亏），避免横向拖动 */
  .c-opt { display:none; }
  .data-table th, .data-table td { padding:6px 8px; }
  .table-wrap { max-height:none; }
}
.data-table { width:100%;border-collapse:collapse;font-size:12px;font-family:var(--font-num); }
.data-table th { position:sticky;top:0;background:var(--bg-card);padding:8px 10px;text-align:left;color:var(--qt-text-2);font-weight:500;border-bottom:1px solid var(--qt-line); }
.data-table td { padding:6px 10px;border-bottom:1px solid var(--qt-line); }
.data-table .mono { font-family:var(--font-num); }
.row-profit { background:color-mix(in srgb, var(--qt-up) 5%, transparent); }
.row-loss { background:color-mix(in srgb, var(--qt-down) 5%, transparent); }
.cmp-check { accent-color:var(--qt-accent);cursor:pointer;width:14px;height:14px; }
.cmp-dot { display:inline-block;width:10px;height:10px;border-radius:50%; }
.best-row td { background:color-mix(in srgb, var(--qt-accent) 6%, transparent); }
.c-up { color:var(--qt-up); }
.c-down { color:var(--qt-down); }
.btn-sm { padding:3px 10px;font-size:11px; }
</style>
