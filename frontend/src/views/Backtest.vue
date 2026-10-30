<template>
  <div>
    <div class="page-header">
      <div>
        <div class="page-title">BACKTEST</div>
        <div class="page-subtitle">绛栫暐鍥炴祴寮曟搸</div>
      </div>
      <div style="display:flex;gap:8px;align-items:center">
        <button class="btn btn-ghost" @click="loadHistory">鈫?鍘嗗彶</button>
      </div>
    </div>

    <!-- 閰嶇疆琛ㄥ崟 -->
    <div class="card">
      <div class="card-header">鍥炴祴閰嶇疆</div>
      <div class="card-body">
        <div class="bt-form">
          <div class="bt-row">
            <div class="cfg-group">
              <label class="cfg-label">寮€濮嬫棩鏈?/label>
              <input class="cfg-input" type="date" v-model="form.start_date" />
            </div>
            <div class="cfg-group">
              <label class="cfg-label">缁撴潫鏃ユ湡</label>
              <input class="cfg-input" type="date" v-model="form.end_date" />
            </div>
            <div class="cfg-group">
              <label class="cfg-label">鍒濆璧勯噾</label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="form.initial_cash" min="10000" step="100000" /><span class="unit">鍏?/span></div>
            </div>
          </div>
          <div class="bt-row">
            <div class="cfg-group">
              <label class="cfg-label">姣忔棩涔板叆涓婇檺</label>
              <input class="cfg-input" type="number" v-model.number="form.top_n" min="1" max="10" />
            </div>
            <div class="cfg-group">
              <label class="cfg-label">鏈€澶ф寔浠撴暟</label>
              <input class="cfg-input" type="number" v-model.number="form.max_stocks" min="1" max="20" />
            </div>
            <div class="cfg-group">
              <label class="cfg-label">鍗曡偂浠撲綅涓婇檺</label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="form.max_position_pct" min="5" max="100" step="5" /><span class="unit">%</span></div>
            </div>
          </div>
          <div class="bt-row">
            <div class="cfg-group">
              <label class="cfg-label" data-tip="pct=鍥哄畾鐧惧垎姣旓紱atr=鍏ュ満鏃舵寜娉㈠姩鐜囬攣瀹氭鎹熺嚎锛堟垚鏈?N脳ATR锛?>姝㈡崯妯″紡</label>
              <select class="cfg-input" v-model="form.stop_loss_mode">
                <option value="pct">鍥哄畾鐧惧垎姣?/option>
                <option value="atr">ATR 鍔ㄦ€?/option>
              </select>
            </div>
            <div class="cfg-group" v-if="form.stop_loss_mode === 'pct'">
              <label class="cfg-label">姝㈡崯绾?/label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="form.stop_loss_pct" min="3" max="30" /><span class="unit">%</span></div>
            </div>
            <div class="cfg-group" v-else>
              <label class="cfg-label" data-tip="姝㈡崯绾?= 涔板叆浠?- N 脳 鍏ュ満鏃TR">ATR 姝㈡崯鍊嶆暟</label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="form.atr_stop_multiplier" min="1" max="5" step="0.5" /><span class="unit">脳ATR</span></div>
            </div>
            <div class="cfg-group">
              <label class="cfg-label">姝㈢泩绾?/label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="form.take_profit_pct" min="5" max="200" /><span class="unit">%</span></div>
            </div>
          </div>
          <div class="bt-row">
            <div class="cfg-group">
              <label class="cfg-label" data-tip="pct=鎸変粨浣嶄笂闄愪拱鍏ワ紱atr=姣忕瑪椋庨櫓棰?娉㈠姩鐜囧喅瀹氭暟閲忥紝娉㈠姩澶т拱寰楀皯">浠撲綅妯″紡</label>
              <select class="cfg-input" v-model="form.position_mode">
                <option value="pct">鍥哄畾鐧惧垎姣?/option>
                <option value="atr">ATR 鍔ㄦ€?/option>
              </select>
            </div>
            <div class="cfg-group" v-if="form.position_mode === 'atr'">
              <label class="cfg-label" data-tip="姣忕瑪浜ゆ槗鎰挎剰鎵挎媴鐨勯闄╁崰鎬昏祫浜ф瘮渚?>ATR 鍗曠瑪椋庨櫓</label>
              <div class="risk-row"><input class="cfg-input" type="number" v-model.number="form.atr_risk_pct" min="0.5" max="5" step="0.5" /><span class="unit">%</span></div>
            </div>
            <div class="cfg-group" :style="form.position_mode === 'atr' ? '' : 'grid-column: span 2'">
              <label class="cfg-label">鍥炴祴鏍囩殑锛堥€楀彿鍒嗛殧锛岀暀绌虹敤鐩戞帶鍒楄〃锛?/label>
              <input class="cfg-input" type="text" v-model="form.universe_str" placeholder="渚嬪: 600519,000858,512480" />
            </div>
          </div>
          <div class="cfg-actions">
            <button class="btn btn-primary" :disabled="running" @click="startBacktest">
              {{ running ? `鍥炴祴涓?${progress.pct||0}%...` : '寮€濮嬪洖娴? }}
            </button>
          </div>
          <div v-if="running" class="bt-progress">
            <div class="bt-progress-bar"><div class="bt-progress-fill" :style="{width: (progress.pct||0)+'%'}"></div></div>
            <span class="bt-progress-text">{{ progress.message || '杩愯涓?..' }}</span>
          </div>
        </div>
      </div>
    </div>

    <!-- ML 浜ゆ槗瑁佸垽 -->
    <div class="card">
      <div class="card-header" data-tip="浠庡洖娴嬪巻鍙插涔狅紝鑷姩鍚﹀喅涓庡巻鍙蹭簭鎹熶氦鏄撶壒寰佺浉浼肩殑涔板叆淇″彿">
        <span>
          鈿?ML 浜ゆ槗瑁佸垽
          <span v-if="umpire.trained" class="tag tag-pass" style="margin-left:8px">宸茶缁?/span>
          <span v-else class="tag tag-hold" style="margin-left:8px">鏈缁?/span>
          <span v-if="umpire.new_samples > 0" class="tag tag-pending" style="margin-left:6px"
                :data-tip="`鍥炴祴鍙堢Н绱簡 ${umpire.new_samples} 绗旀柊鐨勫凡骞充粨鏍锋湰锛岄噸璁彲璁╄鍒ゅ鍒版渶鏂扮粡楠宍">
            +{{ umpire.new_samples }} 鏂版牱鏈紝寤鸿閲嶈
          </span>
        </span>
      </div>
      <div class="card-body">
        <div class="umpire-row" v-if="umpire.trained">
          <div class="umpire-stat"><label>璁粌鏍锋湰</label><strong>{{ umpire.n_samples }}</strong></div>
          <div class="umpire-stat"><label>鍘嗗彶鑳滅巼</label><strong>{{ (umpire.win_ratio*100).toFixed(0) }}%</strong></div>
          <div class="umpire-stat"><label>浜ゅ弶楠岃瘉鍑嗙‘鐜?/label><strong>{{ (umpire.accuracy*100).toFixed(0) }}%</strong></div>
          <div class="umpire-stat"><label>鍚﹀喅闃堝€?/label><strong>&lt; {{ (umpire.veto_threshold*100).toFixed(0) }}%</strong></div>
          <div class="umpire-stat"><label>璁粌鏃堕棿</label><strong style="font-size:13px">{{ umpire.trained_at }}</strong></div>
        </div>
        <div v-else class="umpire-hint">
          瑁佸垽妯″瀷浠庡洖娴嬩氦鏄撹褰曚腑瀛︿範銆屼粈涔堟牱鐨勪拱鍏ヤ俊鍙锋渶缁堣禋閽便€嶃€?          褰撳墠鍙敤璁粌鏍锋湰锛?b class="amber">{{ umpire.available_samples ?? 0 }}</b> 绗旓紝
          鍏朵腑鐩堝埄 <b class="amber">{{ umpire.available_positives ?? 0 }}</b> 绗斻€?          <template v-if="!canTrain">
            璁粌鑷冲皯闇€瑕?<b>{{ umpire.min_positives ?? 20 }}</b> 绗旂泩鍒╂牱鏈?鈥斺€?            鑳滅巼杩欎箞浣庢椂璁嚭鏉ョ殑妯″瀷浼氭妸<b>鎵€鏈?/b>涔板叆閮藉垽鎴愪綆姒傜巼锛岄偅涓嶆槸瑁佸垽锛屾槸鍋滅墝銆?            璇峰厛澶氳窇鍑犳<span class="amber">鐩堝埄鏍锋湰鏇村</span>鐨勯暱鍖洪棿鍥炴祴銆?          </template>
        </div>
        <div v-if="!umpire.trained && umpire.reason" class="umpire-warn">{{ umpire.reason }}</div>
        <div class="umpire-importance" v-if="umpire.trained && topFeatures.length">
          <label class="cfg-label" style="margin-bottom:6px">鐗瑰緛閲嶈鎬?TOP5</label>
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
            {{ training ? '璁粌涓?..' : (umpire.trained ? '閲嶆柊璁粌瑁佸垽' : (canTrain ? '璁粌瑁佸垽妯″瀷' : '鐩堝埄鏍锋湰涓嶈冻锛屾殏涓嶈缁?)) }}
          </button>
        </div>
      </div>
    </div>

    <!-- 缁撴灉灞曠ず -->
    <template v-if="result">
      <!-- 鎸囨爣鍗＄墖 -->
      <div class="card summary-card">
        <div class="summary-grid">
          <div class="summary-item" :class="result.metrics.total_return >= 0 ? 'profit' : 'loss'">
            <label>鎬绘敹鐩?/label>
            <strong>{{ result.metrics.total_return }}%</strong>
          </div>
          <div class="summary-item" :class="result.metrics.annual_return >= 0 ? 'profit' : 'loss'">
            <label>骞村寲鏀剁泭</label>
            <strong>{{ result.metrics.annual_return }}%</strong>
          </div>
          <div class="summary-item loss">
            <label>鏈€澶у洖鎾?/label>
            <strong>{{ result.metrics.max_drawdown }}%</strong>
          </div>
          <div class="summary-item">
            <label>澶忔櫘姣旂巼</label>
            <strong>{{ result.metrics.sharpe }}</strong>
          </div>
          <div class="summary-item">
            <label>鑳滅巼</label>
            <strong>{{ result.metrics.win_rate }}%</strong>
          </div>
          <div class="summary-item">
            <label>鐩堜簭姣?/label>
            <strong>{{ result.metrics.profit_factor }}</strong>
          </div>
          <div class="summary-item">
            <label>浜ゆ槗娆℃暟</label>
            <strong>{{ result.metrics.total_trades }}</strong>
          </div>
          <div class="summary-item">
            <label>骞冲潎鎸佷粨澶╂暟</label>
            <strong>{{ result.metrics.avg_hold_days }}</strong>
          </div>
        </div>
      </div>

      <!-- 鍑€鍊兼洸绾?-->
      <div class="card chart-card">
        <div class="card-header">鍑€鍊兼洸绾?/div>
        <div class="chart-wrap" v-if="result.nav_curve && result.nav_curve.length">
          <v-chart :option="navOption" autoresize />
        </div>
      </div>

      <!-- 鍥炴挙鏇茬嚎 -->
      <div class="card chart-card">
        <div class="card-header">鍥炴挙鏇茬嚎</div>
        <div class="chart-wrap" v-if="result.nav_curve && result.nav_curve.length">
          <v-chart :option="drawdownOption" autoresize />
        </div>
      </div>

      <!-- 浜ゆ槗鏄庣粏 -->
      <div class="card">
        <div class="card-header">浜ゆ槗鏄庣粏锛堝叡 {{ result.orders.length }} 绗旓級</div>
        <div class="table-wrap" v-if="result.orders && result.orders.length">
          <table class="data-table">
            <thead>
              <tr>
                <th>鏃ユ湡</th><th>浠ｇ爜</th><th>鏂瑰悜</th><th>浠锋牸</th>
                <th class="c-opt">鏁伴噺</th><th>閲戦</th><th>鐩堜簭</th><th class="c-opt">鎸佷粨澶╂暟</th><th class="c-opt">鍘熷洜</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(o, i) in result.orders" :key="i"
                  :class="o.action === '鍗栧嚭' ? (o.pnl >= 0 ? 'row-profit' : 'row-loss') : ''">
                <td class="mono">{{ o.date }}</td>
                <td class="mono">{{ o.code }}</td>
                <td>{{ o.action }}</td>
                <td class="mono">{{ o.price }}</td>
                <td class="mono c-opt">{{ o.quantity }}</td>
                <td class="mono">{{ o.amount?.toLocaleString() }}</td>
                <td class="mono" :class="o.pnl > 0 ? 'c-up' : o.pnl < 0 ? 'c-down' : ''">{{ o.pnl != null ? o.pnl.toFixed(2) : '' }}</td>
                <td class="mono c-opt">{{ o.hold_days ?? '' }}</td>
                <td class="c-opt">{{ o.reason || (o.score ? `璇勫垎${o.score}` : '') }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </template>

    <!-- 鍥炴祴瀵规瘮 -->
    <div class="card" v-if="compare">
      <div class="card-header">
        鍥炴祴瀵规瘮锛坽{ compare.runs.length }} 娆★級
        <button class="btn btn-ghost btn-sm" @click="compare = null">鉁?鍏抽棴瀵规瘮</button>
      </div>
      <div class="chart-wrap" style="height:340px">
        <v-chart :option="compareOption" autoresize />
      </div>
      <div class="table-wrap">
        <table class="data-table">
          <thead><tr><th></th><th>鍖洪棿 路 鍙傛暟</th><th>鎬绘敹鐩?/th><th class="c-opt">骞村寲</th><th>鏈€澶у洖鎾?/th><th class="c-opt">澶忔櫘</th><th class="c-opt">鑳滅巼</th><th class="c-opt">浜ゆ槗鏁?/th></tr></thead>
          <tbody>
            <tr v-for="(r, i) in compare.runs" :key="r.task_id" :class="{ 'best-row': i === compare.bestIdx }">
              <td><span class="cmp-dot" :style="{background: CMP_COLORS[i % CMP_COLORS.length]}"></span></td>
              <td class="mono">{{ r.label }}<span v-if="i === compare.bestIdx"> 馃弳</span></td>
              <td class="mono" :class="(r.metrics?.total_return||0) >= 0 ? 'c-up' : 'c-down'">{{ r.metrics?.total_return }}%</td>
              <td class="mono c-opt">{{ r.metrics?.annual_return }}%</td>
              <td class="mono">{{ r.metrics?.max_drawdown }}%</td>
              <td class="mono c-opt">{{ r.metrics?.sharpe }}</td>
              <td class="mono c-opt">{{ r.metrics?.win_rate }}%</td>
              <td class="mono c-opt">{{ r.metrics?.total_trades }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 鍘嗗彶鍥炴祴鍒楄〃 -->
    <div class="card" v-if="history.length && !result">
      <div class="card-header">
        <span>
          鍘嗗彶鍥炴祴
          <span v-if="compareSel.length" class="num" style="margin-left:8px;color:var(--amber)">宸查€?{{ compareSel.length }}/4</span>
        </span>
        <button v-if="compareSel.length >= 2" class="btn btn-primary btn-sm" :disabled="comparing" @click="runCompare">
          {{ comparing ? '鍔犺浇涓?..' : '鈯?瀵规瘮閫変腑' }}
        </button>
      </div>
      <div class="table-wrap">
        <table class="data-table">
          <thead><tr><th data-tip="鍕鹃€?2~4 娆″洖娴嬭繘琛屽噣鍊兼洸绾垮姣?></th><th>鏃堕棿</th><th class="hide-xs">鍖洪棿</th><th class="c-opt">鏍囩殑鏁?/th><th>鎬绘敹鐩?/th><th class="hide-xs">鏈€澶у洖鎾?/th><th class="c-opt">澶忔櫘</th><th>鎿嶄綔</th></tr></thead>
          <tbody>
            <tr v-for="h in history" :key="h.task_id">
              <td><input type="checkbox" class="cmp-check" :checked="compareSel.includes(h.task_id)" @change="toggleCompare(h.task_id)" /></td>
              <td class="mono">{{ fmtShort(h.created_at) }}</td>
              <td class="mono hide-xs">{{ fmtRange(h.config?.start_date, h.config?.end_date) }}</td>
              <td class="c-opt">{{ h.config?.universe?.length || 0 }}</td>
              <td class="mono" :class="(h.metrics?.total_return||0) >= 0 ? 'c-up' : 'c-down'">{{ h.metrics?.total_return }}%</td>
              <td class="mono hide-xs">{{ h.metrics?.max_drawdown }}%</td>
              <td class="mono c-opt">{{ h.metrics?.sharpe }}</td>
              <td><button class="btn btn-ghost btn-sm" @click="loadResult(h.task_id)">鏌ョ湅</button></td>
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
import { useToastStore } from '../stores/toast'
import { use } from 'echarts/core'
import { LineChart, BarChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, DataZoomComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import VChart from 'vue-echarts'
import { useChartPalette } from '../composables/useChartPalette'

use([LineChart, BarChart, GridComponent, TooltipComponent, DataZoomComponent, CanvasRenderer])

const toast = useToastStore()
const pal = useChartPalette()

const today = new Date()
const threeMonthsAgo = new Date(today)
threeMonthsAgo.setMonth(threeMonthsAgo.getMonth() - 3)
const fmtDate = d => d.toISOString().slice(0, 10)
/* 鎵嬫満涓婃妸銆?026-07-17T21:31銆嶅拰銆?026-01-05 ~ 2026-06-30銆嶅帇鐭紝閬垮厤鍘嗗彶琛ㄨ椤跺嚭灞?*/
const fmtShort = t => (t ? String(t).slice(5, 16).replace('T', ' ') : '鈥?)
const fmtRange = (a, b) => {
  if (!a || !b) return '鈥?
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

const running  = ref(false)
const progress = ref({})
const result   = ref(null)
const history  = ref([])
const umpire   = ref({ trained: false })
const training = ref(false)
// 鐩堝埄鏍锋湰涓嶅鏃朵笉璁歌锛氳儨鐜?12% 鐨勬暟鎹鍑烘潵鍙細銆屾案涔呭仠鐗屻€嶏紝鎸夐挳鍏堢鎺夈€?const canTrain = computed(() => umpire.value.trained
  || (umpire.value.available_positives ?? 0) >= (umpire.value.min_positives ?? 20))
let pollTimer  = null

onMounted(() => { loadHistory(); loadUmpire() })

async function loadHistory() {
  try {
    const res = await api.getBacktestHistory(20)
    history.value = res.data || []
  } catch {}
}

async function loadUmpire() {
  try { umpire.value = (await api.umpireStatus()).data || { trained: false } } catch {}
}

async function trainUmpire() {
  training.value = true
  try {
    const res = await api.umpireTrain({})
    toast.success(`璁粌瀹屾垚锛?{res.data.n_samples} 鏍锋湰锛屼氦鍙夐獙璇佸噯纭巼 ${(res.data.accuracy*100).toFixed(0)}%`)
    await loadUmpire()
  } catch (e) {
    toast.error(e.response?.data?.detail || e.message)
  } finally { training.value = false }
}

const FEATURE_LABELS = {
  score: '缁煎悎璇勫垎', vote_boll: '甯冩灄绾?, vote_ma: '鍧囩嚎/EMA', vote_kdj_macd: 'KDJ+MACD',
  vote_rsi: 'RSI', vote_arbr: 'ARBR鎯呯华', vote_aroon: 'Aroon瓒嬪娍', vote_rsrs: 'RSRS鎷╂椂',
  boll_position: '甯冩灄甯︿綅缃?, rsi14: 'RSI14', atr_ratio: 'ATR姣旂巼',
  day_pct_chg: '褰撴棩娑ㄨ穼骞?, volume_ratio: '閲忔瘮',
}
const featureLabel = n => FEATURE_LABELS[n] || n

const topFeatures = computed(() => {
  const imp = umpire.value.feature_importance || {}
  const entries = Object.entries(imp).sort((a, b) => b[1] - a[1]).slice(0, 5)
  const max = entries[0]?.[1] || 1
  return entries.map(([name, value]) => ({ name, value, pct: Math.round(value / max * 100) }))
})

async function startBacktest() {
  running.value = true
  result.value = null
  progress.value = { pct: 0, message: '鎻愪氦涓?..' }
  try {
    const f = form.value
    const universe = f.universe_str.trim()
      ? f.universe_str.split(/[,锛孿s]+/).filter(Boolean)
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
    pollTimer = setInterval(() => pollTask(taskId), 2000)
  } catch (e) {
    running.value = false
    toast.error('鎻愪氦澶辫触: ' + (e.response?.data?.detail || e.message))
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
      toast.error('鍥炴祴澶辫触: ' + (data.error || '鏈煡閿欒'))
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

// 鈹€鈹€ 鍥炴祴瀵规瘮 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
const compareSel = ref([])
const compare = ref(null)
const comparing = ref(false)
const CMP_COLORS = ['#f0a500', '#58a6ff', '#c77dff', '#26de81']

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
  if (ro.stop_loss_mode === 'atr') parts.push(`ATR脳${ro.atr_stop_multiplier ?? 2}`)
  else if (ro.stop_loss_pct != null) parts.push(`姝㈡崯${Math.round(ro.stop_loss_pct * 100)}%`)
  if (ro.take_profit_pct != null) parts.push(`姝㈢泩${Math.round(ro.take_profit_pct * 100)}%`)
  if (cfg.factor_weights && Object.keys(cfg.factor_weights).length) parts.push(`${Object.keys(cfg.factor_weights).length}鍥犲瓙`)
  return parts.join(' 路 ')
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
    if (runs.length < 2) { toast.error('鍙姣旂殑瀹屾暣缁撴灉涓嶈冻 2 涓?); return }
    let bestIdx = 0
    runs.forEach((r, i) => {
      if ((r.metrics.sharpe ?? -999) > (runs[bestIdx].metrics.sharpe ?? -999)) bestIdx = i
    })
    compare.value = { runs, bestIdx }
    result.value = null   // 鏀惰捣鍗曚釜缁撴灉瑙嗗浘锛岀獊鍑哄姣?  } finally { comparing.value = false }
}

const compareOption = computed(() => {
  if (!compare.value) return {}
  const series = compare.value.runs.map((r, i) => ({
    name: r.label,
    type: 'line',
    smooth: true,
    symbol: 'none',
    lineStyle: { width: 2, color: CMP_COLORS[i % CMP_COLORS.length] },
    itemStyle: { color: CMP_COLORS[i % CMP_COLORS.length] },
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
    tooltip: { trigger: 'axis', formatter: p => `${p[0].axisValue}<br/>鍑€鍊? ${p[0].value}` },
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
    tooltip: { trigger: 'axis', formatter: p => `${p[0].axisValue}<br/>鍥炴挙: ${p[0].value.toFixed(2)}%` },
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
.bt-row { display:grid;grid-template-columns:repeat(3, 1fr);gap:12px; }
/* 涓绘搷浣滄寜閽敹绐勫彸瀵归綈锛氶€氭爮澶ф寜閽儚钀藉湴椤碉紝涓嶅儚鎺у埗鍙?*/
.cfg-actions { display:flex;justify-content:flex-end;margin-top:4px; }
.cfg-actions .btn { min-width:168px; }
.bt-progress { margin-top:8px; }
.bt-progress-bar { height:4px;border-radius:2px;background:var(--border);overflow:hidden; }
.bt-progress-fill { height:100%;background:var(--amber);transition:width .3s; }
.bt-progress-text { font-size:11px;color:var(--text-dim);margin-top:4px;display:block; }

.umpire-row { display:grid;grid-template-columns:repeat(5,1fr);gap:12px;margin-bottom:12px; }
.umpire-stat { text-align:center;border:1px solid var(--border);border-radius:6px;padding:10px;background:rgba(255,255,255,0.02); }
.umpire-stat label { display:block;font-size:11px;color:var(--text-dim);margin-bottom:4px; }
.umpire-stat strong { font-size:16px;font-family:var(--font-num); }
.umpire-hint { color:var(--text-dim);font-size:13px;line-height:1.7;padding:8px 4px; }
.umpire-warn { margin:0 4px 8px;font-size:12px;line-height:1.6;color:var(--amber);
  border-left:2px solid var(--amber);padding:6px 10px;background:rgba(245,158,11,0.06);border-radius:0 6px 6px 0; }
.umpire-hint .amber { color:var(--amber);font-family:var(--font-num); }
.umpire-importance { margin-top:12px; }
.imp-bars { display:flex;flex-direction:column;gap:6px; }
.imp-row { display:flex;align-items:center;gap:10px; }
.imp-name { width:90px;font-size:12px;color:var(--text-dim);text-align:right;flex-shrink:0; }
.imp-bar { flex:1;height:6px;background:rgba(255,255,255,0.06);border-radius:3px;overflow:hidden; }
.imp-fill { height:100%;background:linear-gradient(90deg,var(--amber),#f0c060);border-radius:3px; }
.imp-val { width:40px;font-size:11px;color:var(--text-dim); }

.summary-grid { display:grid;grid-template-columns:repeat(4, 1fr);gap:12px; }
.summary-item { text-align:center; }
.summary-item label { display:block;font-size:11px;color:var(--text-dim);margin-bottom:4px; }
.summary-item strong { font-size:18px;font-family:var(--font-num); }
.summary-item.profit strong { color:var(--red); }    /* 绾㈢泩 */
.summary-item.loss strong { color:var(--green); }    /* 缁夸簭 */

@media (max-width:900px) {
  .umpire-row { grid-template-columns:repeat(2,1fr); }
  .summary-grid { grid-template-columns:repeat(2,1fr); }
  .bt-row { grid-template-columns:1fr; }
}

.table-wrap { overflow-x:auto;max-height:500px;overflow-y:auto; }
@media (max-width:640px) {
  /* 鎵嬫満涓婂洖娴嬩笁绉嶈〃閮藉彧鐣欐牳蹇冨垪锛岄伩鍏?600~800px 鐨勬í鍚戞嫋鍔?*/
  .c-opt { display:none; }
  .data-table th, .data-table td { padding:6px 8px; }
  .table-wrap { max-height:none; }
}
.data-table { width:100%;border-collapse:collapse;font-size:12px;font-family:var(--font-num); }
.data-table th { position:sticky;top:0;background:var(--bg-card);padding:8px 10px;text-align:left;color:var(--text-dim);font-weight:500;border-bottom:1px solid var(--border); }
.data-table td { padding:6px 10px;border-bottom:1px solid var(--border); }
.data-table .mono { font-family:var(--font-num); }
.row-profit { background:rgba(255,61,110,0.05); }
.row-loss { background:rgba(0,229,160,0.05); }
.cmp-check { accent-color:var(--amber);cursor:pointer;width:14px;height:14px; }
.cmp-dot { display:inline-block;width:10px;height:10px;border-radius:50%; }
.best-row td { background:rgba(240,165,0,0.06); }
.c-up { color:var(--red); }
.c-down { color:var(--green); }
.btn-sm { padding:3px 10px;font-size:11px; }
</style>
