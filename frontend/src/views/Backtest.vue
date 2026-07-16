<template>
  <div>
    <div class="page-header">
      <div>
        <div class="page-title">BACKTEST</div>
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
              <input class="cfg-input" type="date" v-model="form.start_date" />
            </div>
            <div class="cfg-group">
              <label class="cfg-label">结束日期</label>
              <input class="cfg-input" type="date" v-model="form.end_date" />
            </div>
            <div class="cfg-group">
              <label class="cfg-label">初始资金</label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="form.initial_cash" min="10000" step="100000" /><span class="unit">元</span></div>
            </div>
          </div>
          <div class="bt-row">
            <div class="cfg-group">
              <label class="cfg-label">每日买入上限</label>
              <input class="cfg-input" type="number" v-model.number="form.top_n" min="1" max="10" />
            </div>
            <div class="cfg-group">
              <label class="cfg-label">最大持仓数</label>
              <input class="cfg-input" type="number" v-model.number="form.max_stocks" min="1" max="20" />
            </div>
            <div class="cfg-group">
              <label class="cfg-label">单股仓位上限</label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="form.max_position_pct" min="5" max="100" step="5" /><span class="unit">%</span></div>
            </div>
          </div>
          <div class="bt-row">
            <div class="cfg-group">
              <label class="cfg-label">止损线</label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="form.stop_loss_pct" min="3" max="30" /><span class="unit">%</span></div>
            </div>
            <div class="cfg-group">
              <label class="cfg-label">止盈线</label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="form.take_profit_pct" min="5" max="200" /><span class="unit">%</span></div>
            </div>
            <div class="cfg-group" style="flex:2">
              <label class="cfg-label">回测标的（逗号分隔，留空用监控列表）</label>
              <input class="cfg-input" type="text" v-model="form.universe_str" placeholder="例如: 600519,000858,512480" />
            </div>
          </div>
          <button class="btn btn-primary" style="width:100%;margin-top:8px" :disabled="running" @click="startBacktest">
            {{ running ? `回测中 ${progress.pct||0}%...` : '开始回测' }}
          </button>
          <div v-if="running" class="bt-progress">
            <div class="bt-progress-bar"><div class="bt-progress-fill" :style="{width: (progress.pct||0)+'%'}"></div></div>
            <span class="bt-progress-text">{{ progress.message || '运行中...' }}</span>
          </div>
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
            <strong>{{ result.metrics.total_return }}%</strong>
          </div>
          <div class="summary-item" :class="result.metrics.annual_return >= 0 ? 'profit' : 'loss'">
            <label>年化收益</label>
            <strong>{{ result.metrics.annual_return }}%</strong>
          </div>
          <div class="summary-item loss">
            <label>最大回撤</label>
            <strong>{{ result.metrics.max_drawdown }}%</strong>
          </div>
          <div class="summary-item">
            <label>夏普比率</label>
            <strong>{{ result.metrics.sharpe }}</strong>
          </div>
          <div class="summary-item">
            <label>胜率</label>
            <strong>{{ result.metrics.win_rate }}%</strong>
          </div>
          <div class="summary-item">
            <label>盈亏比</label>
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
                <th>日期</th><th>代码</th><th>方向</th><th>价格</th>
                <th>数量</th><th>金额</th><th>盈亏</th><th>持仓天数</th><th>原因</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(o, i) in result.orders" :key="i"
                  :class="o.action === '卖出' ? (o.pnl >= 0 ? 'row-profit' : 'row-loss') : ''">
                <td class="mono">{{ o.date }}</td>
                <td class="mono">{{ o.code }}</td>
                <td>{{ o.action }}</td>
                <td class="mono">{{ o.price }}</td>
                <td class="mono">{{ o.quantity }}</td>
                <td class="mono">{{ o.amount?.toLocaleString() }}</td>
                <td class="mono" :class="o.pnl > 0 ? 'c-up' : o.pnl < 0 ? 'c-down' : ''">{{ o.pnl != null ? o.pnl.toFixed(2) : '' }}</td>
                <td class="mono">{{ o.hold_days ?? '' }}</td>
                <td>{{ o.reason || (o.score ? `评分${o.score}` : '') }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </template>

    <!-- 历史回测列表 -->
    <div class="card" v-if="history.length && !result">
      <div class="card-header">历史回测</div>
      <div class="table-wrap">
        <table class="data-table">
          <thead><tr><th>时间</th><th>区间</th><th>标的数</th><th>总收益</th><th>最大回撤</th><th>夏普</th><th>操作</th></tr></thead>
          <tbody>
            <tr v-for="h in history" :key="h.task_id">
              <td class="mono">{{ h.created_at?.slice(0,16) }}</td>
              <td class="mono">{{ h.config?.start_date }} ~ {{ h.config?.end_date }}</td>
              <td>{{ h.config?.universe?.length || 0 }}</td>
              <td class="mono" :class="(h.metrics?.total_return||0) >= 0 ? 'c-up' : 'c-down'">{{ h.metrics?.total_return }}%</td>
              <td class="mono">{{ h.metrics?.max_drawdown }}%</td>
              <td class="mono">{{ h.metrics?.sharpe }}</td>
              <td><button class="btn btn-ghost btn-sm" @click="loadResult(h.task_id)">查看</button></td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { api } from '../api'
import { use } from 'echarts/core'
import { LineChart, BarChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, DataZoomComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import VChart from 'vue-echarts'

use([LineChart, BarChart, GridComponent, TooltipComponent, DataZoomComponent, CanvasRenderer])

const today = new Date()
const threeMonthsAgo = new Date(today)
threeMonthsAgo.setMonth(threeMonthsAgo.getMonth() - 3)
const fmtDate = d => d.toISOString().slice(0, 10)

const form = ref({
  start_date: fmtDate(threeMonthsAgo),
  end_date: fmtDate(today),
  initial_cash: 1000000,
  top_n: 3,
  max_stocks: 5,
  max_position_pct: 20,
  stop_loss_pct: 8,
  take_profit_pct: 20,
  universe_str: '',
})

const running  = ref(false)
const progress = ref({})
const result   = ref(null)
const history  = ref([])
let pollTimer  = null

onMounted(loadHistory)

async function loadHistory() {
  try {
    const res = await api.getBacktestHistory(20)
    history.value = res.data || []
  } catch {}
}

async function startBacktest() {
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
        stop_loss_pct: f.stop_loss_pct / 100,
        take_profit_pct: f.take_profit_pct / 100,
      },
    })
    const taskId = res.data.task_id
    pollTimer = setInterval(() => pollTask(taskId), 2000)
  } catch (e) {
    running.value = false
    alert('提交失败: ' + (e.response?.data?.detail || e.message))
  }
}

async function pollTask(taskId) {
  try {
    const res = await api.getBacktest(taskId)
    const data = res.data
    if (data.status === 'running') {
      progress.value = data.progress || progress.value
      return
    }
    clearInterval(pollTimer)
    running.value = false
    if (data.status === 'done') {
      result.value = data
      loadHistory()
    } else {
      alert('回测失败: ' + (data.error || '未知错误'))
    }
  } catch {
    clearInterval(pollTimer)
    running.value = false
  }
}

async function loadResult(taskId) {
  try {
    const res = await api.getBacktest(taskId)
    result.value = res.data
  } catch {}
}

const navOption = computed(() => {
  if (!result.value?.nav_curve) return {}
  const curve = result.value.nav_curve
  return {
    tooltip: { trigger: 'axis', formatter: p => `${p[0].axisValue}<br/>净值: ${p[0].value}` },
    grid: { left: 60, right: 20, top: 20, bottom: 60 },
    xAxis: { type: 'category', data: curve.map(p => p.date), axisLabel: { color: '#888', fontSize: 10 } },
    yAxis: { type: 'value', min: d => Math.floor(d.min * 100) / 100, axisLabel: { color: '#888' }, splitLine: { lineStyle: { color: 'rgba(255,255,255,0.06)' } } },
    dataZoom: [{ type: 'inside' }, { type: 'slider', height: 20, bottom: 5 }],
    series: [{
      type: 'line', data: curve.map(p => p.nav), smooth: true, symbol: 'none',
      lineStyle: { color: '#f0a500', width: 2 },
      areaStyle: { color: { type: 'linear', x: 0, y: 0, x2: 0, y2: 1, colorStops: [{ offset: 0, color: 'rgba(240,165,0,0.25)' }, { offset: 1, color: 'rgba(240,165,0,0.02)' }] } },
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
    xAxis: { type: 'category', data: curve.map(p => p.date), axisLabel: { color: '#888', fontSize: 10 } },
    yAxis: { type: 'value', axisLabel: { color: '#888', formatter: v => v + '%' }, splitLine: { lineStyle: { color: 'rgba(255,255,255,0.06)' } } },
    dataZoom: [{ type: 'inside' }, { type: 'slider', height: 20, bottom: 5 }],
    series: [{
      type: 'line', data: dd.map(v => Math.round(v * 100) / 100), smooth: true, symbol: 'none',
      lineStyle: { color: '#e74c3c', width: 1.5 },
      areaStyle: { color: 'rgba(231,76,60,0.15)' },
    }],
  }
})
</script>

<style scoped>
.bt-form { display:flex;flex-direction:column;gap:12px; }
.bt-row { display:grid;grid-template-columns:repeat(3, 1fr);gap:12px; }
.bt-progress { margin-top:8px; }
.bt-progress-bar { height:4px;border-radius:2px;background:var(--border);overflow:hidden; }
.bt-progress-fill { height:100%;background:var(--amber);transition:width .3s; }
.bt-progress-text { font-size:11px;color:var(--text-dim);margin-top:4px;display:block; }

.summary-grid { display:grid;grid-template-columns:repeat(4, 1fr);gap:12px; }
.summary-item { text-align:center; }
.summary-item label { display:block;font-size:11px;color:var(--text-dim);margin-bottom:4px; }
.summary-item strong { font-size:18px;font-family:var(--font-num); }
.summary-item.profit strong { color:var(--green); }
.summary-item.loss strong { color:var(--red); }

.chart-wrap { height:300px; }

.table-wrap { overflow-x:auto;max-height:500px;overflow-y:auto; }
.data-table { width:100%;border-collapse:collapse;font-size:12px;font-family:var(--font-num); }
.data-table th { position:sticky;top:0;background:var(--bg-card);padding:8px 10px;text-align:left;color:var(--text-dim);font-weight:500;border-bottom:1px solid var(--border); }
.data-table td { padding:6px 10px;border-bottom:1px solid var(--border); }
.data-table .mono { font-family:var(--font-num); }
.row-profit { background:rgba(39,174,96,0.05); }
.row-loss { background:rgba(231,76,60,0.05); }
.c-up { color:var(--green); }
.c-down { color:var(--red); }
.btn-sm { padding:3px 10px;font-size:11px; }
</style>
