<template>
  <div>
    <div class="page-header">
      <div>
        <div class="page-title">SIGNALS</div>
        <div class="page-subtitle">AI 分析信号 · {{ modeStore.mode === 'real' ? '实盘持仓分析' : '模拟标的分析' }}</div>
      </div>
      <input class="search-input" v-model="filterCode" placeholder="代码筛选..." @input="load" />
    </div>

    <div class="card">
      <div class="card-header">
        信号历史
        <span class="num" style="color:var(--text-dim)">{{ signals.length }} 条</span>
      </div>
      <table class="data-table" v-if="signals.length">
        <thead><tr>
          <th data-tip="信号产生时间">时间</th>
          <th data-tip="股票代码">代码</th>
          <th data-tip="AI 给出的操作建议">信号</th>
          <th data-tip="AI 对本次分析结论的把握程度（0~100%），越高越可靠">置信度</th>
          <th data-tip="风险评分（0-1），越低风险越小">风险</th>
          <th data-tip="AI 预测的合理目标价格">目标价</th>
          <th data-tip="是否通过风控规则（仓位/置信度/熔断等）">风控</th>
          <th data-tip="风控拦截原因或AI分析摘要（鼠标悬停查看完整内容）">摘要</th>
        </tr></thead>
        <tbody>
          <tr v-for="s in signals" :key="s.id">
            <td class="num" style="color:var(--text-dim);font-size:11px">{{ s.created_at }}</td>
            <td class="num amber">{{ s.stock_code }}</td>
            <td><span :class="actionTag(s.action)" class="tag">{{ s.action }}</span></td>
            <td>
              <div class="conf-wrap" :data-tip="`置信度 ${(s.confidence*100).toFixed(0)}%：${confHint(s.confidence)}`">
                <div class="mini-bar"><div class="mini-fill" :style="{width:(s.confidence*100)+'%',background:confColor(s.confidence)}"></div></div>
                <span class="num" style="font-size:12px">{{ (s.confidence*100).toFixed(0) }}%</span>
              </div>
            </td>
            <td>
              <span class="tag" :class="riskTag(s.risk_score)"
                :data-tip="`风险 ${(s.risk_score*100).toFixed(0)}：${riskHint(s.risk_score)}`">
                {{ riskLabel(s.risk_score) }}
              </span>
            </td>
            <td class="num" :data-tip="s.target_price ? `预测合理价：¥${s.target_price.toFixed(2)}` : '未提取到目标价'">
              {{ s.target_price ? `¥${s.target_price.toFixed(2)}` : '-' }}
            </td>
            <td>
              <span :class="s.passed_risk ? 'tag-pass' : 'tag-block'" class="tag"
                :data-tip="s.passed_risk ? '已生成订单' : (s.reject_reason||'风控拦截')">
                {{ s.passed_risk ? '通过' : '拦截' }}
              </span>
            </td>
            <td style="max-width:260px">
              <div class="text-clip" :data-tip="s.reasoning">
                {{ s.reject_reason || s.reasoning || '-' }}
              </div>
            </td>
          </tr>
        </tbody>
      </table>
      <div v-else class="empty-state"><div class="empty-icon">◉</div>暂无信号记录</div>
    </div>
  </div>
</template>

<script setup>
import { ref, onMounted, watch } from 'vue'
import { api } from '../api'
import { useModeStore } from '../stores/mode'

const signals    = ref([])
const filterCode = ref('')
const modeStore  = useModeStore()

onMounted(load)
watch(() => modeStore.mode, load)

async function load() {
  signals.value = (await api.getSignals(100, filterCode.value || undefined, modeStore.mode)).data
}

const actionTag = a => ({ '买入':'tag-buy','卖出':'tag-sell','持有':'tag-hold' }[a]||'tag-hold')
const confColor = v => v>=.8?'var(--green)':v>=.65?'var(--amber)':'var(--red)'
const confHint  = v => v>=.8?'信号可靠性高':v>=.65?'信号可靠性中等':'信号可靠性较低'
const riskTag   = v => v<=.3?'tag-pass':v<=.6?'tag-pending':'tag-rejected'
const riskLabel = v => v<=.3?'低':v<=.6?'中':'高'
const riskHint  = v => v<=.3?'市场风险较低':v<=.6?'存在一定不确定性':'市场风险偏高，谨慎'
</script>

<style scoped>
.search-input { background:var(--bg2);border:1px solid var(--border);border-radius:6px;padding:8px 14px;color:var(--text);font-family:var(--font-num);font-size:13px;outline:none;width:160px;transition:border-color .2s; }
.search-input:focus { border-color:var(--amber); }
.search-input::placeholder { color:var(--text-dim); }
.conf-wrap { display:flex;align-items:center;gap:8px; }
.mini-bar  { width:60px;height:3px;background:rgba(255,255,255,0.08);border-radius:2px;overflow:hidden; }
.mini-fill { height:100%;border-radius:2px;transition:width .4s; }
.text-clip { font-size:12px;color:var(--text-dim);overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;cursor:default; }
</style>
