<template>
  <div>
    <div class="page-header">
      <div>
        <div class="page-title">SCREENING</div>
        <div class="page-subtitle">全市场 AI 选股 · 每日盘前自动执行</div>
      </div>
      <button class="btn btn-primary" @click="runScreen" :disabled="running">
        {{ running ? '◈ 扫描中...' : '◈ 立即选股' }}
      </button>
    </div>

    <!-- 说明卡 -->
    <div class="card" style="margin-bottom:16px;padding:16px 20px">
      <div style="display:flex;gap:32px;flex-wrap:wrap;font-size:13px;color:var(--text-dim)">
        <span data-tip="每日盘前自动扫描全市场（约4000只A股），筛选出符合条件的候选股">◈ 全市场扫描</span>
        <span data-tip="候选股将自动加入当日分析队列，由多智能体进行深度 AI 分析">◉ 自动深度分析</span>
        <span data-tip="筛选规则：成交额≥5000万、量比≥1.2、排除ST、涨跌幅在合理范围">◳ 规则可在配置页调整</span>
        <span data-tip="选股结果存入 MongoDB，支持历史查询">◐ 结果持久化</span>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        最新选股结果
        <span class="num" style="color:var(--amber)">{{ candidates.length }} 只</span>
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
            <th data-tip="市盈率（动态），反映估值水平。越低相对越便宜，但需结合行业判断">市盈率</th>
            <th data-tip="市净率，股价与每股净资产的比值。越低越接近净资产价值">市净率</th>
            <th data-tip="总市值（元），反映公司规模">总市值</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(c, i) in candidates" :key="c.code">
            <td class="num" style="color:var(--text-dim)">{{ String(i+1).padStart(2,'0') }}</td>
            <td class="num amber">{{ c.code }}</td>
            <td>{{ c.name }}</td>
            <td class="num">{{ c.price?.toFixed(2) ?? '-' }}</td>
            <td class="num" :class="c.pct_chg > 0 ? 'profit' : c.pct_chg < 0 ? 'loss' : 'neutral'">
              {{ c.pct_chg != null ? (c.pct_chg > 0 ? '+' : '') + c.pct_chg.toFixed(2) + '%' : '-' }}
            </td>
            <td class="num" data-tip="单位：万元">{{ c.amount != null ? (c.amount/10000).toFixed(0)+'万' : '-' }}</td>
            <td class="num" :class="c.vol_ratio >= 2 ? 'profit' : ''">{{ c.vol_ratio?.toFixed(2) ?? '-' }}</td>
            <td class="num" :data-tip="peHint(c.pe)">{{ c.pe?.toFixed(1) ?? '-' }}</td>
            <td class="num">{{ c.pb?.toFixed(2) ?? '-' }}</td>
            <td class="num" style="color:var(--text-dim)">{{ c.total_mv != null ? (c.total_mv/1e8).toFixed(1)+'亿' : '-' }}</td>
          </tr>
        </tbody>
      </table>

      <div v-else class="empty-state">
        <div class="empty-icon">◈</div>
        暂无选股结果，点击「立即选股」开始扫描
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, onMounted, watch } from 'vue'
import { api } from '../api'
import { useModeStore } from '../stores/mode'

const candidates = ref([])
const running    = ref(false)
const modeStore  = useModeStore()

onMounted(load)
watch(() => modeStore.mode, load)

async function load() {
  try {
    const res = await api.getScreening(modeStore.mode)
    candidates.value = res.data || []
  } catch {}
}

async function runScreen() {
  running.value = true
  try {
    await api.screenNow(modeStore.mode)
    await new Promise(r => setTimeout(r, 8000))
    await load()
  } finally {
    running.value = false
  }
}

function peHint(pe) {
  if (pe == null) return '暂无数据'
  if (pe < 0)    return 'PE为负：公司当前亏损'
  if (pe < 15)   return 'PE较低，可能被低估（或行业特殊）'
  if (pe < 30)   return 'PE适中，估值合理'
  if (pe < 60)   return 'PE偏高，需关注成长性'
  return 'PE过高，估值风险较大'
}
</script>
