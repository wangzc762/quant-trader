<template>
  <div class="card today-card">
    <div class="card-header today-head">
      <span>◆ 今日待办 · AI 决策清单</span>
      <span class="today-meta">
        <span v-if="data?.analyzed_at" class="num">分析于 {{ data.analyzed_at?.slice(5,16) }}</span>
        <span v-if="stale" class="stale-tip" title="数据超过 2 天未更新">· 数据已 {{ staleDays }} 天未更新，模拟盘自动分析可能未开启</span>
        <button class="today-refresh" @click="load" :disabled="loading" :aria-label="loading ? '正在刷新待办' : '刷新待办'" :aria-busy="loading ? 'true' : 'false'" data-tip="刷新待办">↻</button>
      </span>
    </div>

    <div class="today-body">
      <!-- 空态 -->
      <div v-if="!loading && isEmpty" class="today-empty">
        <span class="te-icon">✓</span>
        <div>
          <div class="te-title">暂无待办</div>
          <div class="te-sub">{{ data?.analyzed_at ? '最近一次分析没有需要立即处理的建议' : '还没有分析结果，点右上角「立即分析」开始' }}</div>
        </div>
      </div>

      <div v-else class="today-grid">
        <!-- 建议卖出（持仓） -->
        <div v-if="data.sell?.length" class="act-col">
          <div class="act-col-head sell">建议卖出 <b>{{ data.sell.length }}</b></div>
          <div v-for="a in data.sell" :key="'s'+a.code" class="act-item" @click="openDetail(a, 'sell')">
            <div class="act-line1">
              <span class="act-code">{{ a.code }}</span>
              <span class="act-name">{{ a.name || '' }}</span>
              <span class="act-kind sell">{{ a.kind }}</span>
            </div>
            <div class="act-line2">
              持有 {{ a.held_qty }} 股
              <span v-if="a.pnl_pct != null" :class="a.pnl_pct >= 0 ? 'c-up' : 'c-down'">· 盈亏 {{ fmtPct(a.pnl_pct / 100) }}</span>
            </div>
            <div class="act-reason">{{ a.reason }}</div>
            <div class="act-more">点击查看原因 →</div>
          </div>
        </div>

        <!-- 建议买入 -->
        <div v-if="data.buy?.length" class="act-col">
          <div class="act-col-head buy">建议买入 <b>{{ data.buy.length }}</b></div>
          <div v-for="a in data.buy" :key="'b'+a.code" class="act-item" @click="openDetail(a, 'buy')">
            <div class="act-line1">
              <span class="act-code">{{ a.code }}</span>
              <span class="act-name">{{ a.name || '' }}</span>
              <span v-if="a.umpire" class="act-umpire" :class="a.umpire.verdict === 'pass' ? 'pass' : 'veto'">⚖{{ fmtPct(a.umpire.probability || 0) }}</span>
            </div>
            <div class="act-line2">
              <span v-if="a.confidence != null">置信 {{ fmtPct(a.confidence) }}</span>
              <span v-if="a.final_quantity">· 建议 {{ a.final_quantity }} 股</span>
              <span v-if="a.final_amount">· {{ fmtMoney(a.final_amount, 0) }}</span>
            </div>
            <div class="act-reason">{{ a.reason }}</div>
            <div class="act-more">点击查看原因 →</div>
          </div>
        </div>

        <!-- 持仓预警 -->
        <div v-if="data.watch?.length" class="act-col">
          <div class="act-col-head watch">持仓预警 <b>{{ data.watch.length }}</b></div>
          <div v-for="a in data.watch" :key="'w'+a.code" class="act-item" @click="openDetail(a, 'watch')">
            <div class="act-line1">
              <span class="act-code">{{ a.code }}</span>
              <span class="act-name">{{ a.name || '' }}</span>
              <span class="act-kind watch">近止损</span>
            </div>
            <div class="act-line2">
              现价 {{ fmtPrice(a.price, digitsOf(a.code)) }} · 止损线 {{ fmtPrice(a.stop_line, digitsOf(a.code)) }}
              <span class="c-down">· 距 {{ fmtPct(a.gap_pct / 100) }}</span>
            </div>
            <div class="act-more">点击查看原因 →</div>
          </div>
        </div>

        <!-- 已拦截 -->
        <div v-if="data.blocked?.length" class="act-col">
          <div class="act-col-head blocked">AI想买·被拦 <b>{{ data.blocked.length }}</b></div>
          <div v-for="a in data.blocked" :key="'k'+a.code" class="act-item" @click="openDetail(a, 'blocked')">
            <div class="act-line1">
              <span class="act-code">{{ a.code }}</span>
              <span class="act-name">{{ a.name || '' }}</span>
            </div>
            <div class="act-reason block-reason">{{ a.reject_reason }}</div>
            <div class="act-more">点击查看原因 →</div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <!-- 详情弹窗：说明为什么这么建议 -->
  <teleport to="body">
    <transition name="ta-modal">
      <div v-if="selected" class="ta-mask" @click.self="selected = null">
        <div class="ta-modal">
          <div class="ta-modal-head" :class="selected.cat">
            <div class="tmh-left">
              <span class="tmh-code">{{ selected.item.code }}</span>
              <span class="tmh-name">{{ selected.item.name }}</span>
              <span class="tmh-tag" :class="selected.cat">{{ catLabel(selected.cat, selected.item) }}</span>
            </div>
            <button class="ta-close" @click="selected = null" aria-label="关闭详情">✕</button>
          </div>

          <div class="ta-modal-body">
            <!-- 关键指标 -->
            <div class="tm-metrics">
              <div v-for="m in metrics(selected)" :key="m.k" class="tm-metric">
                <label>{{ m.k }}</label>
                <strong :class="m.cls">{{ m.v }}</strong>
              </div>
            </div>

            <!-- K线：把目标价/止损位画在图上，比数字直观 -->
            <div class="tm-section">
              <div class="tm-label">📈 日线走势</div>
              <KlineChart :code="selected.item.code" :height="260"
                :marks="klineMarks(selected)" :markDate="signalDate(selected)" />
            </div>

            <!-- 一句话建议 -->
            <div class="tm-section">
              <div class="tm-label">{{ whyLabel(selected.cat) }}</div>
              <p class="tm-why">{{ selected.item.reason || selected.item.reject_reason || '无补充说明' }}</p>
            </div>

            <!-- ML 裁判 -->
            <div class="tm-section" v-if="selected.item.umpire">
              <div class="tm-label">⚖ ML 交易裁判</div>
              <p class="tm-umpire" :class="selected.item.umpire.verdict === 'pass' ? 'pass' : 'veto'">
                {{ selected.item.umpire.verdict === 'pass' ? '放行' : '否决' }} ·
                预测盈利概率 {{ fmtPct(selected.item.umpire.probability || 0) }}
                <span class="tm-umpire-reason">{{ selected.item.umpire.reason }}</span>
              </p>
            </div>

            <!-- 选股依据 -->
            <div class="tm-section" v-if="selected.item.candidate_reason">
              <div class="tm-label">◈ 选股入选依据</div>
              <p class="tm-text">{{ selected.item.candidate_reason }}</p>
            </div>

            <!-- AI 分析原文 -->
            <div class="tm-section" v-if="selected.item.reasoning && selected.item.reasoning !== selected.item.reason">
              <div class="tm-label">📄 AI 分析原文</div>
              <p class="tm-text">{{ selected.item.reasoning }}</p>
            </div>

            <div class="tm-foot">
              分析于 {{ selected.item.created_at }} ·
              <router-link to="/signals" @click="selected = null">前往信号页看完整分析 →</router-link>
            </div>
          </div>
        </div>
      </div>
    </transition>
  </teleport>
</template>

<script setup>
import { ref, computed, onMounted, watch, defineAsyncComponent, h } from 'vue'
import { api } from '../api'
import { fmtMoney, fmtNum, fmtPct, fmtPrice, digitsOf } from '../utils/format.js'

// KlineChart 内部 import echarts/core（≈491KB）。Dashboard 是首屏路由、本组件被它静态 import，
// 静态引用会让首屏就下载整个 ECharts；改成异步后只有真的打开「今日待办」详情才加载。
const TmChartLoading = { inheritAttrs: false, render: () => h('div', { class: 'tm-chart-loading' }, '加载走势图…') }
const TmChartError = { inheritAttrs: false, render: () => h('div', { class: 'tm-chart-loading is-err' }, '走势图加载失败') }
const KlineChart = defineAsyncComponent({
  loader: () => import('./charts/KlineChart.vue'),
  loadingComponent: TmChartLoading,
  errorComponent: TmChartError,
  delay: 0,
  timeout: 15000,
})
import { useEscClose } from '../composables/useEscClose'
import { useModeStore } from '../stores/mode'
import { usePortfolioStore } from '../stores/portfolio'

const modeStore = useModeStore()
const portfolioStore = usePortfolioStore()
const data = ref({})
const loading = ref(false)

const isEmpty = computed(() => {
  const d = data.value
  return !d || !((d.buy?.length) || (d.sell?.length) || (d.watch?.length) || (d.blocked?.length))
})

// ── 数据新鲜度 ────────────────────────────────────────
// 模拟盘自动分析关掉后，analyzed_at 会一直停在上次跑的时间，页面看起来「数据坏了」。
// 超过 2 天就在「分析于 …」后面挂一个提示，说明这是旧结果而不是接口挂了。
const STALE_MS = 2 * 24 * 60 * 60 * 1000   // 2 天

/** 后端时间串 → 本地 Date：兼容 'YYYY-MM-DD HH:mm:ss' 与 ISO；解析失败返回 null */
function parseLocalTime(v) {
  if (v == null || v === '') return null
  const s = String(v).trim()
  // 无时区的本地时间串手动拆字段，避免 Safari 把 'YYYY-MM-DD HH:mm:ss' 判为非法
  const m = s.match(/^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?$/)
  const d = m
    ? new Date(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +(m[6] || 0))
    : new Date(s)
  return Number.isNaN(d.getTime()) ? null : d
}

/** 距今天数（向下取整）；解析失败按 0 处理 */
const staleDays = computed(() => {
  const at = parseLocalTime(data.value?.analyzed_at)
  if (!at) return 0
  const diff = Date.now() - at.getTime()
  return diff > 0 ? Math.floor(diff / 86400000) : 0
})

/** 分析结果是否已过期（>2 天）；解析失败返回 false，不误报 */
const stale = computed(() => {
  const at = parseLocalTime(data.value?.analyzed_at)
  return !!at && Date.now() - at.getTime() > STALE_MS
})

async function load() {
  loading.value = true
  try { data.value = (await api.getTodayActions(modeStore.mode)).data || {} }
  catch { data.value = {} }
  finally { loading.value = false }
}

// ── 详情弹窗 ──────────────────────────────────────────
const selected = ref(null)   // { item, cat }
useEscClose(() => selected.value !== null, () => { selected.value = null })
function openDetail(item, cat) { selected.value = { item, cat } }

const catLabel = (cat, item) => ({
  sell: item.kind || '建议卖出', buy: '建议买入',
  watch: '持仓预警', blocked: 'AI想买·被拦',
}[cat] || '')

const whyLabel = cat => ({
  sell: '为什么建议卖出', buy: '为什么建议买入',
  watch: '为什么需要关注', blocked: '为什么 AI 想买却被拦下',
}[cat] || '决策说明')

/** K线上要画的横线：成本/现价/目标价/止损，按类别取有意义的那几条 */
function klineMarks(sel) {
  const a = sel.item, out = []
  const num = v => (v == null || v === '' ? null : +v)
  if (num(a.cost_price)) out.push({ label: '成本', value: num(a.cost_price), color: 'dim' })
  if (num(a.target_price)) {
    out.push({ label: sel.cat === 'sell' ? '参考价' : '目标价',
               value: num(a.target_price), color: 'red' })
  }
  if (num(a.stop_line)) out.push({ label: '止损', value: num(a.stop_line), color: 'green' })
  return out
}

/** 信号产生当天，在图上竖一条线 */
function signalDate(sel) {
  const t = sel.item.created_at
  return t ? String(t).slice(0, 10) : null
}

function metrics(sel) {
  const a = sel.item, out = []
  if (a.confidence != null) out.push({ k: '置信度', v: fmtPct(a.confidence) })
  if (a.risk_score != null) out.push({ k: '风险分', v: fmtNum(a.risk_score * 100, 0) + '/100' })
  if (sel.cat === 'buy') {
    if (a.target_price) out.push({ k: '目标价', v: fmtPrice(a.target_price, digitsOf(a.code)) })
    if (a.final_quantity) out.push({ k: '建议数量', v: a.final_quantity + ' 股' })
    if (a.final_amount) out.push({ k: '预计金额', v: fmtMoney(a.final_amount, 0) })
  } else if (sel.cat === 'sell') {
    if (a.held_qty) out.push({ k: '持有', v: a.held_qty + ' 股' })
    if (a.pnl_pct != null) out.push({ k: '浮动盈亏', v: fmtPct(a.pnl_pct / 100), cls: a.pnl_pct >= 0 ? 'c-up' : 'c-down' })
    if (a.target_price) out.push({ k: '参考价', v: fmtPrice(a.target_price, digitsOf(a.code)) })
  } else if (sel.cat === 'watch') {
    out.push({ k: '现价', v: fmtPrice(a.price, digitsOf(a.code)) })
    out.push({ k: '止损线', v: fmtPrice(a.stop_line, digitsOf(a.code)) })
    out.push({ k: '距止损', v: fmtPct(a.gap_pct / 100), cls: 'c-down' })
    if (a.pnl_pct != null) out.push({ k: '浮动盈亏', v: fmtPct(a.pnl_pct / 100), cls: a.pnl_pct >= 0 ? 'c-up' : 'c-down' })
  }
  return out
}

onMounted(load)
watch(() => modeStore.mode, load)
watch(() => portfolioStore.priceUpdateTs, load)   // 价格同步/新信号后刷新
defineExpose({ load })
</script>

<style scoped>
.today-card { margin-bottom:16px; }
.today-head { display:flex;align-items:center;justify-content:space-between; }
.today-meta { display:flex;align-items:center;gap:10px;color:var(--qt-text-3);font-size:11px;text-transform:none;letter-spacing:0; }
/* 旧数据提示：分析结果超过 2 天没更新（多半是模拟盘自动分析没开） */
.stale-tip { color:var(--qt-warn); font-size:var(--qt-fs-2xs); }
.today-refresh { background:transparent;border:1px solid var(--qt-line);border-radius:5px;color:var(--qt-text-3);cursor:pointer;width:30px;height:30px;transition:all .15s; }
.today-refresh:hover { border-color:var(--qt-accent);color:var(--qt-accent); }

.today-body { padding:16px 20px; }
.today-empty { display:flex;align-items:center;gap:14px;padding:8px 4px; }
.te-icon { font-size:26px;color:var(--qt-down);flex-shrink:0; }
.te-title { font-size:14px;color:var(--qt-text-1);margin-bottom:2px; }
.te-sub { font-size:12px;color:var(--qt-text-3); }

.today-grid { display:grid;grid-template-columns:repeat(auto-fit, minmax(230px, 1fr));gap:16px; }
.act-col-head { font-size:11px;font-family:var(--font-num);letter-spacing:1px;text-transform:uppercase;padding-bottom:8px;margin-bottom:8px;border-bottom:1px solid var(--qt-line);display:flex;justify-content:space-between; }
.act-col-head b { font-family:var(--font-num); }
.act-col-head.sell    { color:var(--qt-down);border-bottom-color:color-mix(in srgb, var(--qt-down) 30%, transparent); }
.act-col-head.buy     { color:var(--qt-up);border-bottom-color:color-mix(in srgb, var(--qt-up) 30%, transparent); }
.act-col-head.watch   { color:var(--qt-warn);border-bottom-color:color-mix(in srgb, var(--qt-warn) 30%, transparent); }
.act-col-head.blocked { color:var(--qt-text-3); }

.act-item { padding:8px 10px;margin-bottom:8px;border-radius:7px;background:rgba(255,255,255,0.02);border:1px solid var(--qt-line);transition:border-color .15s,background .15s;cursor:pointer;position:relative; }
.act-item:hover { border-color:color-mix(in srgb, var(--qt-accent) 50%, transparent);background:color-mix(in srgb, var(--qt-accent) 4%, transparent); }
.act-more { font-size:10px;color:var(--qt-accent);opacity:0;transition:opacity .15s;margin-top:4px;font-family:var(--font-num); }
.act-item:hover .act-more { opacity:.85; }
.act-line1 { display:flex;align-items:center;gap:7px;margin-bottom:4px;flex-wrap:wrap; }
.act-code { font-family:var(--font-num);color:var(--qt-accent);font-weight:600;font-size:13px; }
.act-name { font-size:12px;color:var(--qt-text-1);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:96px; }
.act-kind { font-size:10px;padding:1px 7px;border-radius:4px;font-family:var(--font-num);margin-left:auto;flex-shrink:0; }
.act-kind.sell  { color:var(--qt-down);border:1px solid color-mix(in srgb, var(--qt-down) 40%, transparent);background:color-mix(in srgb, var(--qt-down) 8%, transparent); }
.act-kind.watch { color:var(--qt-warn);border:1px solid color-mix(in srgb, var(--qt-warn) 40%, transparent);background:color-mix(in srgb, var(--qt-warn) 8%, transparent); }
.act-umpire { font-size:10px;padding:1px 6px;border-radius:4px;font-family:var(--font-num);margin-left:auto;flex-shrink:0; }
.act-umpire.pass { color:var(--qt-down);border:1px solid color-mix(in srgb, var(--qt-down) 40%, transparent); }
.act-umpire.veto { color:var(--qt-up);border:1px solid color-mix(in srgb, var(--qt-up) 40%, transparent); }
.act-line2 { font-size:11px;color:var(--qt-text-3);font-family:var(--font-num);margin-bottom:4px; }
.act-reason { font-size:11px;color:var(--qt-text-2);line-height:1.5;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical; }
.block-reason { color:var(--qt-up);opacity:.85; }
.c-up { color:var(--qt-up); }
.c-down { color:var(--qt-down); }

/* 详情弹窗 */
.ta-mask { position:fixed;inset:0;z-index:900;background:rgba(0,0,0,0.55);backdrop-filter:blur(3px);display:flex;align-items:center;justify-content:center;padding:24px; }
.ta-modal { width:min(680px, 94vw);max-height:86vh;display:flex;flex-direction:column;background:var(--qt-bg-elev);border:1px solid var(--qt-line);border-radius:12px;box-shadow:0 16px 50px rgba(0,0,0,0.5);overflow:hidden; }
.ta-modal-head { display:flex;align-items:center;justify-content:space-between;padding:16px 20px;border-bottom:1px solid var(--qt-line); }
.ta-modal-head.sell  { border-top:3px solid var(--qt-down); }
.ta-modal-head.buy   { border-top:3px solid var(--qt-up); }
.ta-modal-head.watch { border-top:3px solid var(--qt-warn); }
.ta-modal-head.blocked { border-top:3px solid var(--qt-text-3); }
.tmh-left { display:flex;align-items:center;gap:10px;flex-wrap:wrap; }
.tmh-code { font-family:var(--font-num);color:var(--qt-accent);font-weight:700;font-size:17px; }
.tmh-name { font-size:15px;color:var(--qt-text-1);font-weight:600; }
.tmh-tag { font-size:11px;padding:2px 10px;border-radius:5px;font-family:var(--font-num); }
.tmh-tag.sell  { color:var(--qt-down);border:1px solid color-mix(in srgb, var(--qt-down) 40%, transparent);background:color-mix(in srgb, var(--qt-down) 8%, transparent); }
.tmh-tag.buy   { color:var(--qt-up);border:1px solid color-mix(in srgb, var(--qt-up) 40%, transparent);background:color-mix(in srgb, var(--qt-up) 8%, transparent); }
.tmh-tag.watch { color:var(--qt-warn);border:1px solid color-mix(in srgb, var(--qt-warn) 40%, transparent);background:color-mix(in srgb, var(--qt-warn) 8%, transparent); }
.tmh-tag.blocked { color:var(--qt-text-3);border:1px solid var(--qt-line); }
.ta-close { background:transparent;border:none;color:var(--qt-text-3);cursor:pointer;font-size:15px;width:28px;height:28px;border-radius:6px;transition:all .15s; }
.ta-close:hover { color:var(--qt-text-1);background:rgba(255,255,255,0.06); }

.ta-modal-body { padding:18px 20px;overflow-y:auto; }
.tm-metrics { display:grid;grid-template-columns:repeat(auto-fit, minmax(88px,1fr));gap:10px;margin-bottom:18px; }
.tm-metric { border:1px solid var(--qt-line);border-radius:8px;padding:10px 12px;background:rgba(255,255,255,0.02);text-align:center; }
.tm-metric label { display:block;font-size:10px;color:var(--qt-text-3);margin-bottom:5px;letter-spacing:.5px; }
.tm-metric strong { font-size:15px;font-family:var(--font-num);color:var(--qt-text-1); }
.tm-section { margin-bottom:16px; }
/* 异步 K 线占位：与 :height="260" 严格等高，避免展开瞬间面板跳动 */
.tm-chart-loading { box-sizing:border-box;height:260px;width:100%;display:flex;align-items:center;justify-content:center;
  border:1px dashed var(--qt-line);border-radius:var(--qt-radius-sm);color:var(--qt-text-3);font-size:var(--qt-fs-xs);letter-spacing:.5px; }
.tm-chart-loading.is-err { color:var(--qt-text-2);border-style:solid; }
.tm-label { font-size:11px;font-family:var(--font-num);letter-spacing:1px;color:var(--qt-accent);text-transform:uppercase;margin-bottom:7px; }
.tm-why { margin:0;font-size:13.5px;line-height:1.8;color:var(--qt-text-1);padding:12px 14px;background:color-mix(in srgb, var(--qt-accent) 6%, transparent);border-left:3px solid var(--qt-accent);border-radius:0 7px 7px 0; }
.tm-text { margin:0;font-size:13px;line-height:1.8;color:var(--qt-text-2);white-space:pre-wrap; }
.tm-umpire { margin:0;font-size:13px;font-family:var(--font-num);padding:10px 12px;border-radius:7px; }
.tm-umpire.pass { color:var(--qt-down);background:color-mix(in srgb, var(--qt-down) 6%, transparent);border:1px solid color-mix(in srgb, var(--qt-down) 25%, transparent); }
.tm-umpire.veto { color:var(--qt-up);background:color-mix(in srgb, var(--qt-up) 6%, transparent);border:1px solid color-mix(in srgb, var(--qt-up) 25%, transparent); }
.tm-umpire-reason { display:block;margin-top:4px;color:var(--qt-text-2);font-size:12px; }
.tm-foot { margin-top:6px;padding-top:12px;border-top:1px dashed var(--qt-line);font-size:11px;color:var(--qt-text-3);font-family:var(--font-num); }
.tm-foot a { color:var(--qt-accent);text-decoration:none; }
.tm-foot a:hover { text-decoration:underline; }

.ta-modal-enter-active, .ta-modal-leave-active { transition:opacity .2s ease; }
.ta-modal-enter-active .ta-modal, .ta-modal-leave-active .ta-modal { transition:transform .2s ease; }
.ta-modal-enter-from, .ta-modal-leave-to { opacity:0; }
.ta-modal-enter-from .ta-modal, .ta-modal-leave-to .ta-modal { transform:scale(.96) translateY(10px); }
</style>
