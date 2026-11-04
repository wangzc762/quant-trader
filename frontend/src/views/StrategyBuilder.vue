<template>
  <div>
    <div class="page-header">
      <div>
        <div class="page-title">策略实验室<span class="page-kicker">STRATEGY LAB</span></div>
        <div class="page-subtitle">策略工坊 · 因子组合 · 参数寻优</div>
      </div>
    </div>

    <div class="lab-grid">
      <!-- 因子权重 -->
      <div class="card">
        <div class="card-header">
          因子权重
          <button class="btn btn-ghost btn-sm" @click="resetWeights">恢复默认</button>
        </div>
        <div class="card-body">
          <div class="factor-row" v-for="f in factors" :key="f.name">
            <label class="factor-toggle" :data-tip="f.description">
              <input type="checkbox" v-model="f.enabled" />
              <span class="factor-name">{{ f.name }}</span>
            </label>
            <input class="factor-slider" type="range" min="-1" max="2" step="0.1"
                   v-model.number="f.weight" :disabled="!f.enabled" />
            <span class="factor-weight num" :class="{dim: !f.enabled, neg: f.enabled && f.weight < 0}">{{ f.enabled ? f.weight.toFixed(1) : '—' }}</span>
          </div>
          <div class="factor-summary">
            启用 <b class="amber num">{{ enabledCount }}</b> / {{ factors.length }} 个因子
          </div>

          <div class="apply-box">
            <div class="apply-status">
              <template v-if="appliedCount > 0">
                <span class="apply-dot on"></span>
                选股正在使用<b class="amber">自定义权重（{{ appliedCount }} 因子）</b>
                <a class="apply-restore" @click="restoreScreening">恢复内置权重</a>
              </template>
              <template v-else>
                <span class="apply-dot"></span>
                选股正在使用内置默认权重
              </template>
            </div>
            <button class="btn btn-primary" style="width:100%" :disabled="!enabledCount || applying" @click="applyToScreening"
                    data-tip="之后每次选股评分都按当前权重计算，AI 分析与裁判随之受益">
              {{ applying ? '应用中...' : '⚡ 应用到选股' }}
            </button>
            <div class="apply-hint">应用后全市场选股与监控标的的技术评分立即按此权重计算</div>
          </div>
        </div>
      </div>

      <div class="lab-col">
        <!-- 回测参数 -->
        <div class="card">
          <div class="card-header">回测参数</div>
          <div class="card-body">
            <div class="param-grid">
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
                <input class="cfg-input" type="number" v-model.number="form.initial_cash" min="10000" step="100000" />
              </div>
              <div class="cfg-group">
                <label class="cfg-label">每日买入上限</label>
                <input class="cfg-input" type="number" v-model.number="form.top_n" min="1" max="10" />
              </div>
              <div class="cfg-group">
                <label class="cfg-label" data-tip="pct=固定百分比；atr=按入场日波动率锁定止损线">止损模式</label>
                <select class="cfg-input" v-model="form.stop_loss_mode">
                  <option value="pct">固定百分比</option>
                  <option value="atr">ATR 动态</option>
                </select>
              </div>
              <div class="cfg-group" v-if="form.stop_loss_mode === 'pct'">
                <label class="cfg-label">止损线 %</label>
                <input class="cfg-input" type="number" v-model.number="form.stop_loss_pct" min="3" max="30" />
              </div>
              <div class="cfg-group" v-else>
                <label class="cfg-label">ATR 止损倍数</label>
                <input class="cfg-input" type="number" v-model.number="form.atr_stop_multiplier" min="1" max="5" step="0.5" />
              </div>
              <div class="cfg-group">
                <label class="cfg-label">止盈线 %</label>
                <input class="cfg-input" type="number" v-model.number="form.take_profit_pct" min="5" max="200" />
              </div>
            </div>
            <div class="cfg-group" style="margin-bottom:0">
              <label class="cfg-label">回测标的（逗号分隔，留空用监控列表）</label>
              <input class="cfg-input" type="text" v-model="form.universe_str" placeholder="例如: 600519,000858,512480" />
            </div>
          </div>
        </div>

        <!-- 策略预设 -->
        <div class="card">
          <div class="card-header">策略预设</div>
          <div class="card-body">
            <div class="preset-save">
              <input class="cfg-input" type="text" v-model="presetName" placeholder="预设名称..." />
              <button class="btn btn-primary" :disabled="!presetName.trim()" @click="savePreset">保存</button>
            </div>
            <!-- 接口失败只降级这一块：给出原因 + 重试，别让预设区看起来像「一个都没存过」 -->
            <div v-if="presetsErr" class="empty-state state-error" role="alert">
              <p class="empty-title">预设策略加载失败</p>
              <p class="empty-hint state-error-msg" :title="presetsErr">{{ presetsErr }}</p>
              <button class="btn btn-ghost btn-sm" @click="loadPresets">重试</button>
            </div>
            <div class="preset-list" v-else-if="presets.length">
              <div class="preset-item" v-for="p in presets" :key="p._id">
                <div class="preset-info" @click="loadPreset(p)" :data-tip="p.description || '点击加载此预设'">
                  <span class="preset-name">{{ p.name }}</span>
                  <span class="preset-meta num">{{ Object.values(p.factor_weights||{}).filter(w=>w!=0).length }} 因子 · {{ p.updated_at?.slice(0,10) }}</span>
                </div>
                <button class="btn-del" @click="removePreset(p)" data-tip="删除预设">✕</button>
              </div>
            </div>
            <div v-else class="preset-empty">暂无预设，调好因子权重后保存</div>
          </div>
        </div>
      </div>
    </div>

    <!-- 因子有效性 IC -->
    <div class="card">
      <div class="card-header" data-tip="IC = 因子值与未来N日收益的横截面相关性，直接衡量单个因子的预测力">
        <span>📊 因子有效性（IC 分析）</span>
        <span v-if="ic.meta" class="num" style="color:var(--qt-text-3);text-transform:none">
          {{ ic.meta.universe_size }} 只 × {{ ic.meta.sample_dates }} 采样日 · 未来{{ ic.meta.forward_days }}日
        </span>
      </div>
      <div class="card-body">
        <div class="param-grid">
          <div class="cfg-group">
            <label class="cfg-label">开始日期</label>
            <input class="cfg-input" type="date" v-model="icForm.start_date" />
          </div>
          <div class="cfg-group">
            <label class="cfg-label">结束日期</label>
            <input class="cfg-input" type="date" v-model="icForm.end_date" />
          </div>
          <div class="cfg-group">
            <label class="cfg-label" data-tip="用未来几个交易日的收益来检验因子（常用5日）">未来收益天数</label>
            <input class="cfg-input" type="number" v-model.number="icForm.forward_days" min="1" max="20" />
          </div>
        </div>
        <div class="cfg-group">
          <label class="cfg-label" data-tip="横截面IC需要足够多标的，建议15只以上跨行业；留空用监控列表">
            标的池（逗号分隔，建议 15 只以上跨行业）
          </label>
          <textarea class="cfg-input ic-universe" rows="2" v-model="icForm.universe_str"
                    placeholder="600519,000858,601318,..."></textarea>
        </div>
        <button class="btn btn-primary" style="width:100%" :disabled="icRunning" @click="runIC">
          {{ icRunning ? `分析中 ${icProgress.pct||0}%...` : '📊 分析因子有效性' }}
        </button>
        <div v-if="icRunning" class="lab-progress">
          <div class="lab-progress-bar"><div class="lab-progress-fill" :style="{width:(icProgress.pct||0)+'%'}"></div></div>
          <span class="lab-progress-text">{{ icProgress.message || '运行中...' }}</span>
        </div>

        <!-- 警告 -->
        <div v-for="(w,i) in (ic.warnings||[])" :key="i" class="ic-warn">⚠ {{ w }}</div>

        <!-- 结果表 -->
        <div class="table-wrap" v-if="ic.factors?.length">
          <table class="data-table ic-table">
            <thead><tr>
              <th>因子</th>
              <th data-tip="因子值高的标的，后续是涨(正向)还是跌(反向)">方向</th>
              <th data-tip="Spearman 排名相关性，抗极值，业内主用">RankIC</th>
              <th data-tip="Pearson 线性相关性">IC</th>
              <th data-tip="IC均值/IC标准差，衡量稳定性，>0.3 算稳">ICIR</th>
              <th data-tip="IC>0 的采样日占比，衡量方向一致性">正IC率</th>
              <th data-tip="因子值最高20% 与最低20% 的未来收益差(百分点)">层差</th>
              <th data-tip="按业内经验阈值的定性评级">评级</th>
              <th data-tip="按 IC 强度建议的权重；反向因子建议0(当前投票体系无法反着用)">建议权重</th>
            </tr></thead>
            <tbody>
              <tr v-for="f in ic.factors" :key="f.name" :class="{ 'ic-composite': f.name === '综合评分' }">
                <td>{{ f.name }}</td>
                <td><span class="ic-dir" :class="dirCls(f.direction)">{{ f.direction }}</span></td>
                <td class="num" :class="icCls(f.rank_ic)"><b>{{ f.rank_ic > 0 ? '+' : '' }}{{ f.rank_ic }}</b></td>
                <td class="num" :class="icCls(f.mean_ic)">{{ f.mean_ic > 0 ? '+' : '' }}{{ f.mean_ic }}</td>
                <td class="num">{{ f.icir > 0 ? '+' : '' }}{{ f.icir }}</td>
                <td class="num">{{ f.positive_rate }}%</td>
                <td class="num" :class="icCls(f.spread)">{{ f.spread != null ? (f.spread>0?'+':'')+f.spread : '-' }}</td>
                <td><span class="ic-grade" :class="gradeCls(f.grade)">{{ f.grade }}</span></td>
                <td class="num"><b :style="{color: f.suggest_weight > 0 ? 'var(--qt-accent)' : (f.suggest_weight < 0 ? 'var(--qt-down)' : 'var(--qt-text-3)')}">{{ f.suggest_weight }}</b></td>
              </tr>
            </tbody>
          </table>
        </div>

        <div v-if="ic.factors?.length" class="ic-actions">
          <button class="btn btn-primary" :disabled="icUnreliable"
            :data-tip="icUnreliable ? icUnreliableWhy : undefined"
            @click="applyIcWeights">⚡ 按 IC 建议设置权重</button>
          <span v-if="icUnreliable" class="ic-blocked">
            ⚠ 本次结果样本太小，不能拿来调权重：{{ icUnreliableWhy }}
          </span>
          <span class="ic-hint">
            经验阈值：|IC|≥0.05 有效 · ≥0.03 弱有效 · &lt;0.02 接近噪音 · ICIR&gt;0.3 稳定。
            <b>反向因子</b>说明它有预测力但方向与当前投票相反，直接加权会起反作用，建议先关闭。
          </span>
        </div>
      </div>
    </div>

    <!-- 快速回测 -->
    <div class="card">
      <div class="card-header">
        策略回测
        <span v-if="btResult" class="num" style="color:var(--qt-text-3)">{{ btResult.config?.start_date }} ~ {{ btResult.config?.end_date }}</span>
      </div>
      <div class="card-body">
        <button class="btn btn-primary" style="width:100%" :disabled="btRunning || !enabledCount" @click="runBacktest">
          {{ btRunning ? `回测中 ${btProgress.pct||0}%...` : '▶ 用当前因子组合回测' }}
        </button>
        <div v-if="btRunning" class="lab-progress">
          <div class="lab-progress-bar"><div class="lab-progress-fill" :style="{width:(btProgress.pct||0)+'%'}"></div></div>
          <span class="lab-progress-text">{{ btProgress.message || '运行中...' }}</span>
        </div>
        <div class="bt-metrics" v-if="btResult?.metrics">
          <div class="bt-metric" :class="btResult.metrics.total_return >= 0 ? 'profit' : 'loss'">
            <label>总收益</label><strong>{{ btResult.metrics.total_return }}%</strong>
          </div>
          <div class="bt-metric" :class="btResult.metrics.annual_return >= 0 ? 'profit' : 'loss'">
            <label>年化</label><strong>{{ btResult.metrics.annual_return }}%</strong>
          </div>
          <div class="bt-metric loss"><label>最大回撤</label><strong>{{ btResult.metrics.max_drawdown }}%</strong></div>
          <div class="bt-metric"><label>夏普</label><strong>{{ btResult.metrics.sharpe }}</strong></div>
          <div class="bt-metric"><label>胜率</label><strong>{{ btResult.metrics.win_rate }}%</strong></div>
          <div class="bt-metric"><label>总盈亏比</label><strong>{{ btResult.metrics.profit_factor }}</strong></div>
          <div class="bt-metric"><label>交易数</label><strong>{{ btResult.metrics.total_trades }}</strong></div>
          <div class="bt-metric"><label>均持仓天</label><strong>{{ btResult.metrics.avg_hold_days }}</strong></div>
        </div>
      </div>
    </div>

    <!-- 网格搜索 -->
    <div class="card">
      <div class="card-header" data-tip="用多组参数批量回测，按夏普比率排名找最优组合">参数网格搜索</div>
      <div class="card-body">
        <div class="param-grid">
          <div class="cfg-group" v-if="form.stop_loss_mode === 'pct'">
            <label class="cfg-label">止损线候选 %（逗号分隔）</label>
            <input class="cfg-input" type="text" v-model="grid.stop_loss_str" placeholder="5, 8, 10" />
          </div>
          <div class="cfg-group" v-else>
            <label class="cfg-label" data-tip="搜索不同 ATR 止损倍数的表现">ATR 止损倍数候选</label>
            <input class="cfg-input" type="text" v-model="grid.atr_mult_str" placeholder="1.5, 2, 2.5" />
          </div>
          <div class="cfg-group">
            <label class="cfg-label">止盈线候选 %</label>
            <input class="cfg-input" type="text" v-model="grid.take_profit_str" placeholder="15, 20, 30" />
          </div>
          <div class="cfg-group">
            <label class="cfg-label">每日买入上限候选</label>
            <input class="cfg-input" type="text" v-model="grid.top_n_str" placeholder="2, 3" />
          </div>
        </div>
        <div class="grid-hint num">组合数 = {{ comboCount }}（上限 30）</div>
        <button class="btn btn-primary" style="width:100%" :disabled="gridRunning || comboCount === 0 || comboCount > 30" @click="runGridSearch">
          {{ gridRunning ? `搜索中 ${gridProgress.done||0}/${gridProgress.total||0}...` : '⚙ 开始网格搜索' }}
        </button>
        <div v-if="gridRunning" class="lab-progress">
          <div class="lab-progress-bar"><div class="lab-progress-fill" :style="{width: gridPct+'%'}"></div></div>
          <span class="lab-progress-text">{{ gridProgress.message || '运行中...' }}</span>
        </div>

        <div class="table-wrap" v-if="gridResults.length">
          <table class="data-table">
            <thead><tr>
              <th>#</th><th>参数组合</th><th>总收益</th><th>最大回撤</th>
              <th>夏普</th><th>胜率</th><th>交易数</th><th></th>
            </tr></thead>
            <tbody>
              <tr v-for="(r, i) in gridResults" :key="i" :class="{'best-row': i === 0}">
                <td class="num">{{ i + 1 }}<span v-if="i === 0" style="margin-left:4px">🏆</span></td>
                <td class="num param-cell">{{ formatParams(r.params) }}</td>
                <td class="num" :class="(r.metrics.total_return||0) >= 0 ? 'c-up' : 'c-down'">{{ r.metrics.total_return }}%</td>
                <td class="num">{{ r.metrics.max_drawdown }}%</td>
                <td class="num">{{ r.metrics.sharpe }}</td>
                <td class="num">{{ r.metrics.win_rate }}%</td>
                <td class="num">{{ r.metrics.total_trades }}</td>
                <td><button class="btn btn-ghost btn-sm" @click="applyParams(r.params)">应用</button></td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { api } from '../api'
import { useToastStore } from '../stores/toast'
import { errBrief } from '../utils/errors.js'

const toast = useToastStore()

const factors = ref([])
const presets = ref([])
const presetsErr = ref('')
const presetName = ref('')
const appliedCount = ref(0)
const applying = ref(false)

const today = new Date()
const sixMonthsAgo = new Date(today)
sixMonthsAgo.setMonth(sixMonthsAgo.getMonth() - 6)
const fmtDate = d => d.toISOString().slice(0, 10)

const form = ref({
  start_date: fmtDate(sixMonthsAgo),
  end_date: fmtDate(today),
  initial_cash: 1000000,
  top_n: 3,
  stop_loss_mode: 'pct',
  stop_loss_pct: 8,
  atr_stop_multiplier: 2.0,
  take_profit_pct: 20,
  universe_str: '',
})

const btRunning = ref(false)
const btProgress = ref({})
const btResult = ref(null)
let btTimer = null

// ── 因子有效性 IC ──────────────────────────────────────
const DEFAULT_IC_POOL = '600519,000858,601318,000001,600036,002594,601899,600900,601088,600030,000333,600276,300750,002415,601012'
const icForm = ref({
  start_date: fmtDate(sixMonthsAgo),
  end_date: fmtDate(today),
  forward_days: 5,
  universe_str: DEFAULT_IC_POOL,
})
const ic = ref({})
const icRunning = ref(false)
const icProgress = ref({})
let icTimer = null

async function runIC() {
  icRunning.value = true
  ic.value = {}
  icProgress.value = { pct: 0, message: '提交中...' }
  try {
    const res = await api.startFactorIC({
      start_date: icForm.value.start_date,
      end_date: icForm.value.end_date,
      forward_days: icForm.value.forward_days,
      universe: icForm.value.universe_str.split(/[,，\s]+/).filter(Boolean),
    })
    const tid = res.data.task_id
    icTimer = setInterval(async () => {
      try {
        const r = await api.getFactorIC(tid)
        if (r.data.status === 'running') { icProgress.value = r.data.progress || {}; return }
        clearInterval(icTimer); icRunning.value = false
        if (r.data.status === 'done') {
          ic.value = r.data
          toast.success(`因子分析完成：${r.data.factors?.length || 0} 个因子`)
        } else {
          toast.error('分析失败：' + (r.data.error || '未知错误'))
        }
      } catch { clearInterval(icTimer); icRunning.value = false }
    }, 3000)
  } catch (e) {
    icRunning.value = false
    toast.error(e.response?.data?.detail || e.message)
  }
}

// 样本太小时 IC 基本是噪音，按它调权重会悄悄把策略调坏 —— 直接禁掉按钮，
// 光给个警告不够，那个警告很容易被划过去。阈值与后端 factor_ic 保持一致。
const IC_MIN_UNIVERSE = 8
const IC_MIN_DATES = 10

const icUnreliableWhy = computed(() => {
  const m = ic.value.meta
  if (!m) return ''
  const why = []
  if ((m.universe_size ?? 0) < IC_MIN_UNIVERSE) {
    why.push(`标的池只有 ${m.universe_size} 只（横截面 IC 需要 ${IC_MIN_UNIVERSE} 只以上，建议 15 只跨行业）`)
  }
  if ((m.sample_dates ?? 0) < IC_MIN_DATES) {
    why.push(`采样日只有 ${m.sample_dates} 个（需要 ${IC_MIN_DATES} 个以上，建议区间放宽到 6 个月）`)
  }
  return why.join('；')
})
const icUnreliable = computed(() => !!icUnreliableWhy.value)

function applyIcWeights() {
  if (icUnreliable.value) {          // 兜一道，防止绕过按钮禁用状态被调用
    toast.error('样本太小，IC 结果不可靠：' + icUnreliableWhy.value)
    return
  }
  const map = {}
  for (const f of ic.value.factors || []) map[f.name] = f.suggest_weight
  let on = 0, off = 0, neg = 0
  for (const f of factors.value) {
    const w = map[f.name]
    if (w == null) continue          // 本次未评估到的因子保持原样
    if (w != 0) { f.enabled = true; f.weight = w; on++; if (w < 0) neg++ }
    else { f.enabled = false; off++ }
  }
  toast.success(`已按 IC 设置：启用 ${on} 个因子（其中 ${neg} 个反指反号），关闭 ${off} 个（噪音）。可继续微调后「应用到选股」`)
}

const icCls = v => v == null ? '' : (v > 0 ? 'c-up' : v < 0 ? 'c-down' : '')
const dirCls = d => ({ '正向': 'dir-pos', '反向': 'dir-neg' }[d] || 'dir-none')
const gradeCls = g => {
  if (g === '强' || g === '有效') return 'g-strong'
  if (g === '弱有效') return 'g-ok'
  if (g && g.includes('反向')) return 'g-neg'
  return 'g-noise'
}

const grid = ref({ stop_loss_str: '5, 8, 10', atr_mult_str: '1.5, 2, 2.5', take_profit_str: '15, 20, 30', top_n_str: '3' })
const gridRunning = ref(false)
const gridProgress = ref({})
const gridResults = ref([])
let gridTimer = null

onMounted(async () => {
  try {
    const res = await api.getFactors()
    factors.value = (res.data || []).map(f => ({ ...f, enabled: true, weight: f.default_weight }))
  } catch {}
  loadPresets()
  loadAppliedState()
  // 回显最近一次 IC 分析
  api.getLatestFactorIC().then(r => {
    if (r.data?.factors?.length) ic.value = r.data
  }).catch(() => {})
})

async function loadAppliedState() {
  try {
    const cfg = (await api.getSettings()).data || {}
    const w = cfg.screening?.factor_weights || {}
    const entries = Object.entries(w).filter(([, v]) => v != 0)
    appliedCount.value = entries.length
    // 若选股已应用自定义权重，把它载入滑块方便微调
    if (entries.length && factors.value.length) {
      for (const f of factors.value) {
        const weight = w[f.name]
        f.enabled = weight != null && weight != 0
        if (f.enabled) f.weight = weight
      }
    }
  } catch {}
}

async function applyToScreening() {
  applying.value = true
  try {
    const res = await api.applyFactorWeights(factorWeights())
    appliedCount.value = Object.keys(res.data.factor_weights || {}).length
    toast.success(res.data.message + '\n提示：权重变更影响裁判评分分布，'
      + '建议用新权重多跑几次回测后重新训练 ML 裁判。', 6000)
  } catch (e) {
    toast.error(e.response?.data?.detail || e.message)
  } finally { applying.value = false }
}

async function restoreScreening() {
  if (!confirm('恢复选股为内置默认权重？')) return
  try {
    const res = await api.applyFactorWeights({})
    appliedCount.value = 0
    toast.success(res.data.message)
  } catch (e) {
    toast.error(e.response?.data?.detail || e.message)
  }
}

const enabledCount = computed(() => factors.value.filter(f => f.enabled).length)

const factorWeights = () => {
  const w = {}
  for (const f of factors.value) {
    if (f.enabled && f.weight != 0) w[f.name] = f.weight
  }
  return w
}

function resetWeights() {
  for (const f of factors.value) { f.enabled = true; f.weight = f.default_weight }
}

// ── 预设 ──────────────────────────────────────────────
async function loadPresets() {
  try {
    presets.value = (await api.getStrategies()).data || []
    presetsErr.value = ''
  } catch (e) {
    presetsErr.value = errBrief(e)
    presets.value = []
  }
}

async function savePreset() {
  try {
    await api.saveStrategy({
      name: presetName.value.trim(),
      factor_weights: factorWeights(),
      risk_overrides: {
        stop_loss_pct: form.value.stop_loss_pct / 100,
        take_profit_pct: form.value.take_profit_pct / 100,
      },
      top_n: form.value.top_n,
    })
    presetName.value = ''
    loadPresets()
    toast.success('策略预设已保存')
  } catch (e) { toast.error(e.response?.data?.detail || e.message) }
}

function loadPreset(p) {
  const w = p.factor_weights || {}
  for (const f of factors.value) {
    const weight = w[f.name]
    f.enabled = weight != null && weight != 0
    f.weight = f.enabled ? weight : f.default_weight
  }
  if (p.risk_overrides?.stop_loss_pct) form.value.stop_loss_pct = Math.round(p.risk_overrides.stop_loss_pct * 100)
  if (p.risk_overrides?.take_profit_pct) form.value.take_profit_pct = Math.round(p.risk_overrides.take_profit_pct * 100)
  if (p.top_n) form.value.top_n = p.top_n
}

async function removePreset(p) {
  if (!confirm(`删除预设「${p.name}」？`)) return
  try { await api.deleteStrategy(p._id); loadPresets() } catch {}
}

// ── 快速回测 ──────────────────────────────────────────
function universeList() {
  return form.value.universe_str.trim()
    ? form.value.universe_str.split(/[,，\s]+/).filter(Boolean)
    : []
}

async function runBacktest() {
  btRunning.value = true
  btResult.value = null
  btProgress.value = { pct: 0, message: '提交中...' }
  try {
    const res = await api.startBacktest({
      start_date: form.value.start_date,
      end_date: form.value.end_date,
      initial_cash: form.value.initial_cash,
      top_n: form.value.top_n,
      universe: universeList(),
      factor_weights: factorWeights(),
      risk_overrides: {
        stop_loss_mode: form.value.stop_loss_mode,
        stop_loss_pct: form.value.stop_loss_pct / 100,
        atr_stop_multiplier: form.value.atr_stop_multiplier,
        take_profit_pct: form.value.take_profit_pct / 100,
      },
    })
    const taskId = res.data.task_id
    btTimer = setInterval(async () => {
      try {
        const r = await api.getBacktest(taskId)
        if (r.data.status === 'running') { btProgress.value = r.data.progress || {}; return }
        clearInterval(btTimer)
        btRunning.value = false
        if (r.data.status === 'done') btResult.value = r.data
        else toast.error('回测失败: ' + (r.data.error || '未知错误'))
      } catch { clearInterval(btTimer); btRunning.value = false }
    }, 2000)
  } catch (e) {
    btRunning.value = false
    toast.error(e.response?.data?.detail || e.message)
  }
}

// ── 网格搜索 ──────────────────────────────────────────
const parseNums = s => s.split(/[,，\s]+/).map(Number).filter(n => !isNaN(n) && n > 0)

const comboCount = computed(() => {
  const slStr = form.value.stop_loss_mode === 'atr' ? grid.value.atr_mult_str : grid.value.stop_loss_str
  const a = parseNums(slStr).length || 1
  const b = parseNums(grid.value.take_profit_str).length || 1
  const c = parseNums(grid.value.top_n_str).length || 1
  const hasAny = parseNums(slStr).length + parseNums(grid.value.take_profit_str).length + parseNums(grid.value.top_n_str).length
  return hasAny ? a * b * c : 0
})

const gridPct = computed(() => {
  const p = gridProgress.value
  return p.total ? Math.round(p.done / p.total * 100) : 0
})

async function runGridSearch() {
  gridRunning.value = true
  gridResults.value = []
  gridProgress.value = {}
  const param_grid = {}
  const isAtr = form.value.stop_loss_mode === 'atr'
  const sl = parseNums(isAtr ? grid.value.atr_mult_str : grid.value.stop_loss_str)
  const tp = parseNums(grid.value.take_profit_str)
  const tn = parseNums(grid.value.top_n_str)
  if (sl.length) {
    if (isAtr) param_grid.atr_stop_multiplier = sl
    else param_grid.stop_loss_pct = sl.map(v => v / 100)
  }
  if (tp.length) param_grid.take_profit_pct = tp.map(v => v / 100)
  if (tn.length) param_grid.top_n = tn.map(v => Math.round(v))
  try {
    const res = await api.gridSearch({
      start_date: form.value.start_date,
      end_date: form.value.end_date,
      initial_cash: form.value.initial_cash,
      top_n: form.value.top_n,
      universe: universeList(),
      factor_weights: factorWeights(),
      risk_overrides: { stop_loss_mode: form.value.stop_loss_mode },
      param_grid,
    })
    const taskId = res.data.task_id
    gridTimer = setInterval(async () => {
      try {
        const r = await api.gridSearchStatus(taskId)
        gridProgress.value = r.data.progress || {}
        if (r.data.status === 'running') return
        clearInterval(gridTimer)
        gridRunning.value = false
        if (r.data.status === 'done') gridResults.value = r.data.results || []
        else toast.error('网格搜索失败: ' + (r.data.error || '未知错误'))
      } catch { clearInterval(gridTimer); gridRunning.value = false }
    }, 3000)
  } catch (e) {
    gridRunning.value = false
    toast.error(e.response?.data?.detail || e.message)
  }
}

const PARAM_LABELS = { stop_loss_pct: '止损', take_profit_pct: '止盈', top_n: '买入上限', max_stocks: '持仓上限', atr_stop_multiplier: 'ATR倍数' }
function formatParams(params) {
  return Object.entries(params).map(([k, v]) => {
    const label = PARAM_LABELS[k] || k
    if (k === 'atr_stop_multiplier') return `${label} ${v}×`
    return k.endsWith('_pct') ? `${label} ${(v*100).toFixed(0)}%` : `${label} ${v}`
  }).join(' · ')
}

function applyParams(params) {
  if (params.stop_loss_pct) form.value.stop_loss_pct = Math.round(params.stop_loss_pct * 100)
  if (params.atr_stop_multiplier) form.value.atr_stop_multiplier = params.atr_stop_multiplier
  if (params.take_profit_pct) form.value.take_profit_pct = Math.round(params.take_profit_pct * 100)
  if (params.top_n) form.value.top_n = params.top_n
}
</script>

<style scoped>
/* 用 minmax(0,Nfr) 而不是 Nfr：1fr 的下限是 min-content，
   因子行里的滑块会把整列顶到 366px —— 375px 的屏刚好看不出来，
   360px 的安卓机就溢出了 */
.lab-grid { display:grid;grid-template-columns:minmax(0,5fr) minmax(0,7fr);gap:16px;margin-bottom:16px; }
.lab-col { display:flex;flex-direction:column;gap:16px;min-width:0; }
.lab-grid .card { margin-bottom:0; }
@media (max-width:1100px) { .lab-grid { grid-template-columns:minmax(0,1fr); } }

/* 因子行 */
.factor-row { display:flex;align-items:center;gap:12px;padding:9px 0;border-bottom:1px solid rgba(255,255,255,0.04); }
.factor-row:last-of-type { border-bottom:none; }
.factor-toggle { display:flex;align-items:center;gap:8px;width:130px;flex-shrink:0;cursor:pointer; }
.factor-toggle input { accent-color:var(--qt-accent);cursor:pointer; }
.factor-name { font-size:13px; }
.factor-slider { flex:1;min-width:0;accent-color:var(--qt-accent);cursor:pointer;height:4px; }
.factor-slider:disabled { opacity:.3;cursor:not-allowed; }
.factor-weight { width:34px;text-align:right;font-size:13px;color:var(--qt-accent); }
.factor-weight.neg { color:var(--qt-down); }
.factor-weight.dim { color:var(--qt-text-3);opacity:.5; }
.factor-summary { margin-top:12px;padding-top:10px;border-top:1px solid var(--qt-line);font-size:12px;color:var(--qt-text-3); }
.factor-summary .amber { color:var(--qt-accent); }

.apply-box { margin-top:12px;padding:12px;border:1px solid color-mix(in srgb, var(--qt-accent) 25%, transparent);border-radius:8px;background:color-mix(in srgb, var(--qt-accent) 4%, transparent); }
.apply-status { display:flex;align-items:center;gap:7px;font-size:12px;color:var(--qt-text-2);margin-bottom:10px;flex-wrap:wrap; }
.apply-status .amber { color:var(--qt-accent); }
.apply-dot { width:7px;height:7px;border-radius:50%;background:var(--qt-text-3);opacity:.5;flex-shrink:0; }
.apply-dot.on { background:var(--qt-accent);opacity:1;box-shadow:0 0 6px var(--qt-accent); }
.apply-restore { margin-left:auto;color:var(--qt-text-3);cursor:pointer;font-size:11px;text-decoration:underline;text-underline-offset:3px; }
.apply-restore:hover { color:var(--qt-accent); }
.apply-hint { margin-top:8px;font-size:11px;color:var(--qt-text-3);text-align:center;letter-spacing:.3px; }

.param-grid { display:grid;grid-template-columns:repeat(3,1fr);gap:12px; }

/* 预设 */
.preset-save { display:flex;gap:8px;margin-bottom:12px; }
.preset-save .cfg-input { flex:1; }
.preset-list { display:flex;flex-direction:column;gap:6px;max-height:180px;overflow-y:auto; }
.preset-item { display:flex;align-items:center;gap:8px;border:1px solid var(--qt-line);border-radius:6px;padding:8px 12px;background:rgba(255,255,255,0.02);transition:border-color .15s; }
.preset-item:hover { border-color:var(--qt-accent); }
.preset-info { flex:1;display:flex;justify-content:space-between;align-items:center;cursor:pointer;min-width:0; }
.preset-name { font-size:13px;font-weight:500;white-space:nowrap;overflow:hidden;text-overflow:ellipsis; }
.preset-meta { font-size:11px;color:var(--qt-text-3);flex-shrink:0;margin-left:8px; }
.preset-empty { color:var(--qt-text-3);font-size:12px;text-align:center;padding:16px 0; }
/* 预设加载失败态：结构复用全局 .empty-state（App.vue），这里只补告警配色与错误摘要的换行约束 */
.state-error .empty-title { color:var(--qt-up); }
.state-error-msg { max-width:52ch;word-break:break-all; }
.btn-del { background:transparent;border:none;color:var(--qt-text-3);cursor:pointer;font-size:12px;padding:2px 6px;border-radius:4px;transition:color .15s; }
.btn-del:hover { color:var(--qt-danger); }

/* 回测结果指标 */
.bt-metrics { display:grid;grid-template-columns:repeat(8,minmax(0,1fr));gap:10px;margin-top:14px; }
@media (max-width:1100px) { .bt-metrics { grid-template-columns:repeat(4,minmax(0,1fr)); } }
@media (max-width:560px) {
  .bt-metrics { grid-template-columns:repeat(2,minmax(0,1fr)); }
  .param-grid { grid-template-columns:minmax(0,1fr); }
  .factor-toggle { width:104px; }        /* 因子名占太宽会把滑块挤没 */
}
.bt-metric { text-align:center;border:1px solid var(--qt-line);border-radius:6px;padding:10px 6px;background:rgba(255,255,255,0.02); }
.bt-metric label { display:block;font-size:11px;color:var(--qt-text-3);margin-bottom:4px; }
.bt-metric strong { font-size:16px;font-family:var(--qt-font-num); }
.bt-metric.profit strong { color:var(--qt-up); }    /* 红盈 */
.bt-metric.loss strong { color:var(--qt-down); }    /* 绿亏 */

/* 进度条 */
.lab-progress { margin-top:10px; }
.lab-progress-bar { height:4px;border-radius:2px;background:var(--qt-line);overflow:hidden; }
.lab-progress-fill { height:100%;background:var(--qt-accent);transition:width .3s; }
.lab-progress-text { font-size:11px;color:var(--qt-text-3);margin-top:4px;display:block; }

/* 因子有效性 IC */
.ic-universe { resize:vertical;line-height:1.6;font-size:12px; }
.ic-warn { margin-top:10px;padding:8px 12px;border-radius:6px;font-size:12px;line-height:1.6;
           color:var(--qt-warn);background:color-mix(in srgb, var(--qt-warn) 7%, transparent);border:1px solid color-mix(in srgb, var(--qt-warn) 25%, transparent); }
.ic-table { font-size:12px;margin-top:14px; }
.ic-table th { white-space:nowrap; }
.ic-table td { padding:7px 10px; }
.ic-composite td { background:color-mix(in srgb, var(--qt-accent) 5%, transparent);font-weight:600; }
.ic-dir { font-size:10px;padding:1px 8px;border-radius:4px;font-family:var(--qt-font-num);white-space:nowrap; }
.dir-pos  { color:var(--qt-up);border:1px solid color-mix(in srgb, var(--qt-up) 40%, transparent);background:color-mix(in srgb, var(--qt-up) 7%, transparent); }
.dir-neg  { color:var(--qt-down);border:1px solid color-mix(in srgb, var(--qt-down) 40%, transparent);background:color-mix(in srgb, var(--qt-down) 7%, transparent); }
.dir-none { color:var(--qt-text-3);border:1px solid var(--qt-line); }
.ic-grade { font-size:10px;padding:1px 8px;border-radius:4px;font-family:var(--qt-font-num);white-space:nowrap; }
.g-strong { color:var(--qt-accent);border:1px solid color-mix(in srgb, var(--qt-accent) 45%, transparent);background:color-mix(in srgb, var(--qt-accent) 10%, transparent);font-weight:600; }
.g-ok     { color:var(--qt-text-1);border:1px solid var(--qt-line); }
.g-neg    { color:#a98bff;border:1px solid rgba(199,125,255,0.45);background:rgba(199,125,255,0.08); }
.g-noise  { color:var(--qt-text-3);border:1px solid var(--qt-line);opacity:.75; }
.ic-actions { display:flex;align-items:flex-start;gap:14px;margin-top:14px;flex-wrap:wrap; }
.ic-hint { flex:1;min-width:240px;font-size:11px;color:var(--qt-text-2);line-height:1.7; }
.ic-hint b { color:#a98bff; }
.ic-blocked { width:100%;font-size:12px;line-height:1.6;color:var(--qt-text-1);
  background:color-mix(in srgb, var(--qt-warn) 7%, transparent);border:1px solid color-mix(in srgb, var(--qt-warn) 25%, transparent);
  border-radius:6px;padding:9px 12px;order:-1; }

/* 网格搜索 */
.grid-hint { font-size:11px;color:var(--qt-text-3);margin:2px 0 10px; }
.table-wrap { overflow-x:auto;margin-top:14px;max-height:400px;overflow-y:auto; }
.param-cell { font-size:12px; }
.best-row td { background:color-mix(in srgb, var(--qt-accent) 6%, transparent); }
.c-up { color:var(--qt-up); }
.c-down { color:var(--qt-down); }
.btn-sm { padding:3px 10px;font-size:11px; }

.card { margin-bottom:16px; }
</style>
