<template>
  <div>
    <div class="page-header">
      <div>
        <div class="page-title">行情<span class="page-kicker">QUOTE</span></div>
        <div class="page-subtitle">行情看板 · K线与因子评分</div>
      </div>
      <div class="q-search">
        <input class="cfg-input" v-model="input" placeholder="输入代码，如 600519 / 512890"
          @keyup.enter="go" maxlength="6" />
        <button class="btn btn-primary" @click="go">查看</button>
      </div>
    </div>

    <!-- 常看的标的：自选池 + 持仓 -->
    <div class="card" v-if="quick.length || quickErr">
      <div class="card-body">
        <span v-if="quickErr" class="quick-err" :title="quickErr">自选/持仓读取失败，快速列表可能不全</span>
        <div class="q-quick">
          <button v-for="q in quick" :key="q.code" class="q-chip"
            :class="{ on: code === q.code }" @click="code = q.code">
            <span class="qc-name" v-if="q.name && q.name !== q.code">{{ q.name }}</span>
            <span class="qc-code">{{ q.code }}</span>
            <span class="qc-src">{{ q.src }}</span>
          </button>
        </div>
      </div>
    </div>

    <div class="q-grid">
      <div class="card">
        <div class="card-header">日线走势</div>
        <div class="card-body">
          <KlineChart :key="code" :code="code" :height="600" show-trades />
        </div>
      </div>

      <div class="card">
        <div class="card-header" data-tip="8个技术因子各自的投票，加权后得到综合评分；选股时用的就是这套">
          因子评分
          <span v-if="ev.score != null" class="tag"
            :class="ev.score >= 0.6 ? 'tag-pass' : ev.score >= 0.45 ? 'tag-hold' : 'tag-veto'">
            {{ fmtNum(ev.score * 100, 0) }} 分
          </span>
        </div>
        <div class="card-body">
          <div v-if="evLoading" class="q-empty">评估中…</div>
          <div v-else-if="evError" class="q-empty q-err">因子评估失败：{{ evError }}</div>
          <div v-else-if="!ev.signals?.length" class="q-empty">暂无因子数据</div>
          <div v-else class="q-factors">
            <div v-for="s in ev.signals" :key="s.name" class="q-factor">
              <div class="qf-top">
                <span class="qf-name">{{ s.name }}</span>
                <span class="qf-vote" :class="voteCls(s.vote)">{{ voteLabel(s.vote) }}</span>
              </div>
              <div class="qf-bar">
                <div class="qf-bar-mid"></div>
                <div class="qf-bar-fill" :class="voteCls(s.vote)"
                  :style="barStyle(s.vote)"></div>
              </div>
              <div class="qf-reason">{{ s.reason }}</div>
            </div>
          </div>
          <div class="q-note">
            票值 −1（强烈看空）～ +1（强烈看多）。IC 分析显示只有 RSRS、ARBR
            有正向预测力，Aroon 是反指 —— 别只看总分。
          </div>
          <div v-if="loadedAt" class="q-updated">更新于 {{ fmtTime(loadedAt) }}</div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, watch, onMounted } from 'vue'
import { api } from '../api'
import KlineChart from '../components/charts/KlineChart.vue'
import { useToastStore } from '../stores/toast'
import { fmtNum } from '../utils/format.js'
import { errBrief } from '../utils/errors.js'

const toast = useToastStore()
const code  = ref(localStorage.getItem('quote.code') || '600519')
const input = ref('')
const quick = ref([])
const quickErr = ref('')
const ev    = ref({})
const evLoading = ref(false)
const evError   = ref('')
const loadedAt  = ref(null)

function go() {
  const c = input.value.trim()
  if (!/^\d{6}$/.test(c)) { toast.error('请输入 6 位数字代码'); return }
  code.value = c
  input.value = ''
}

function voteLabel(v) {
  if (v >= 0.6) return '看多'
  if (v >= 0.2) return '偏多'
  if (v <= -0.6) return '看空'
  if (v <= -0.2) return '偏空'
  return '中性'
}
function voteCls(v) { return v > 0.15 ? 'up' : v < -0.15 ? 'down' : 'flat' }
function barStyle(v) {
  const pct = Math.min(Math.abs(v), 1) * 50
  return v >= 0 ? { left: '50%', width: pct + '%' } : { right: '50%', width: pct + '%' }
}

function fmtTime(d) {
  return d ? new Date(d).toLocaleTimeString('zh-CN', { hour12: false }) : ''
}

async function loadFactors() {
  evLoading.value = true
  evError.value = ''
  ev.value = {}
  loadedAt.value = null
  try {
    const r = await fetch(`/api/bars/${code.value}?days=60&with_signals=true`)
    if (r.ok) {
      ev.value = await r.json()
      loadedAt.value = new Date()
    } else {
      evError.value = `HTTP ${r.status}`
    }
  } catch (e) {
    evError.value = e?.message || '评估请求失败'
  } finally { evLoading.value = false }
}

onMounted(async () => {
  const seen = new Set()
  const quickErrs = []
  try {
    const cfg = (await api.getSettings()).data
    for (const w of cfg.watchlist || []) {
      const c = String(w.code).padStart(6, '0')
      if (!seen.has(c)) { seen.add(c); quick.value.push({ code: c, name: w.name || c, src: '自选' }) }
    }
  } catch (e) { quickErrs.push('自选：' + errBrief(e)) }
  try {
    const hs = (await api.getMysqlHoldings()).data || []
    for (const h of hs) {
      const c = String(h.stock_code || h.code || '').padStart(6, '0')
      if (c && !seen.has(c)) {
        seen.add(c)
        quick.value.push({ code: c, name: h.stock_name || h.name || c, src: '持仓' })
      }
    }
  } catch (e) { quickErrs.push('持仓：' + errBrief(e)) }
  // 两处都成功才清空；有一处失败就把原因留在快速列表上方
  quickErr.value = quickErrs.join('；')
  loadFactors()
})

watch(code, c => { localStorage.setItem('quote.code', c); loadFactors() })
</script>

<style scoped>
.q-search { display:flex;gap:8px;align-items:center; }
.q-search .cfg-input { width:220px; }
.q-quick { display:flex;flex-wrap:wrap;gap:8px; }
.quick-err { display:block;margin:4px 0;font-size:12px;color:var(--qt-warn); }
.q-chip { display:flex;align-items:center;gap:7px;background:var(--qt-bg-page);
  border:1px solid var(--qt-line);border-radius:6px;padding:6px 11px;cursor:pointer;
  transition:all .15s;color:var(--qt-text-1); }
.q-chip:hover { border-color:var(--qt-accent); }
.q-chip.on { background:color-mix(in srgb, var(--qt-accent) 12%, transparent);border-color:var(--qt-accent); }
.qc-name { font-size:12px;font-weight:600; }
.qc-code { font-size:11px;color:var(--qt-text-2);font-family:var(--font-num); }
.qc-src  { font-size:10px;color:var(--qt-text-2);border:1px solid var(--qt-line);
  border-radius:3px;padding:0 4px; }
.q-grid { display:grid;grid-template-columns:1.55fr 1fr;gap:14px;align-items:start; }
@media (max-width:1100px) { .q-grid { grid-template-columns:1fr; } }
.q-empty { color:var(--qt-text-2);font-size:12px;text-align:center;padding:24px 0; }
.q-err { color:var(--qt-up); }
.q-factors { display:flex;flex-direction:column;gap:11px; }
.q-factor { border-bottom:1px solid var(--qt-line);padding-bottom:9px; }
.q-factor:last-child { border-bottom:none;padding-bottom:0; }
.qf-top { display:flex;justify-content:space-between;align-items:baseline;margin-bottom:5px; }
.qf-name { font-size:12px;color:var(--qt-text-1); }
.qf-vote { font-size:11px;font-family:var(--font-num); }
.qf-bar { position:relative;height:4px;background:var(--qt-bg-page);border-radius:2px;overflow:hidden; }
.qf-bar-mid { position:absolute;left:50%;top:0;bottom:0;width:1px;background:var(--qt-line); }
.qf-bar-fill { position:absolute;top:0;bottom:0;border-radius:2px; }
.qf-reason { font-size:11px;color:var(--qt-text-2);margin-top:4px;line-height:1.5; }
.up   { color:var(--qt-up); }   .qf-bar-fill.up   { background:var(--qt-up); }
.down { color:var(--qt-down); } .qf-bar-fill.down { background:var(--qt-down); }
.flat { color:var(--qt-text-2); } .qf-bar-fill.flat { background:var(--qt-text-2); }
.q-note { margin-top:12px;font-size:11px;color:var(--qt-text-2);line-height:1.6;
  background:color-mix(in srgb, var(--qt-accent) 5%, transparent);border:1px solid var(--qt-line);border-radius:6px;padding:9px 12px; }
.q-updated { margin-top:8px;font-size:11px;color:var(--qt-text-2);text-align:right;font-family:var(--font-num); }
</style>
