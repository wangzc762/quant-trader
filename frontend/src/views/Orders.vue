<template>
  <div>
    <div class="page-header">
      <div>
        <div class="page-title">订单<span class="page-kicker">ORDERS</span></div>
        <div class="page-subtitle">{{ isSim ? '模拟成交记录' : '实盘交易记录 · MySQL transactions' }}</div>
      </div>
      <div class="filter-row">
        <label class="filter-label">日期</label>
        <input v-if="isSim" type="date" class="date-input" v-model="filterDate"
               title="留空显示全部，选日期只看当天" @change="load" />
        <button v-if="isSim && filterDate" class="btn btn-ghost btn-xs" @click="filterDate = ''; load()">全部</button>
        <select v-else class="date-input" v-model="filterModule" @change="load">
          <option value="">全部</option>
          <option v-for="m in modules" :key="m" :value="m">{{ m }}</option>
        </select>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        {{ isSim ? '模拟订单记录' : '实盘交易记录' }}
        <span class="num" style="color:var(--text-dim)">{{ items.length }} 条</span>
      </div>

      <!-- 模拟订单 -->
      <table class="data-table" v-if="isSim && items.length">
        <thead><tr>
          <th data-tip="订单创建时间">时间</th><th data-tip="股票代码">代码</th>
          <th data-tip="买入或卖出">方向</th><th data-tip="成交价格">成交价</th>
          <th data-tip="成交股数">数量</th><th data-tip="成交金额">金额</th>
          <th data-tip="佣金+印花税">费用</th><th data-tip="订单状态">状态</th>
          <th>备注</th>
        </tr></thead>
        <tbody>
          <tr v-for="o in items" :key="o.id">
            <td class="num" style="color:var(--text-dim);font-size:11px">{{ o.created_at }}</td>
            <td class="num amber">{{ o.stock_code }}</td>
            <td><span :class="o.action==='买入'?'tag-buy':'tag-sell'" class="tag">{{ o.action }}</span></td>
            <td class="num">¥{{ o.price.toFixed(2) }}</td>
            <td class="num">{{ o.quantity }}</td>
            <td class="num">¥{{ o.amount.toLocaleString('zh-CN',{minimumFractionDigits:2}) }}</td>
            <td class="num" style="font-size:11px;color:var(--text-dim)"
              :data-tip="`佣金 ¥${o.commission.toFixed(2)} + 印花税 ¥${o.stamp_duty.toFixed(2)}`">
              ¥{{ (o.commission+o.stamp_duty).toFixed(2) }}
            </td>
            <td><span :class="statusTag(o.status)" class="tag" :data-tip="statusHint(o.status)">{{ statusLabel(o.status) }}</span></td>
            <td style="font-size:12px;color:var(--text-dim)">{{ o.reject_reason || '-' }}</td>
          </tr>
        </tbody>
      </table>

      <!-- 实盘交易 -->
      <table class="data-table" v-else-if="!isSim && items.length">
        <thead><tr>
          <th data-tip="交易日期">日期</th><th>分类</th><th data-tip="股票/ETF代码">代码</th>
          <th data-tip="名称">名称</th><th data-tip="交易方向">方向</th>
          <th data-tip="交易价格（元/份）">价格</th><th data-tip="交易数量">数量</th>
          <th data-tip="交易金额（元）">金额</th><th data-tip="手续费（元）">手续费</th>
          <th data-tip="备注">备注</th>
        </tr></thead>
        <tbody>
          <tr v-for="t in items" :key="t.id">
            <td class="num" style="font-size:12px;color:var(--text-dim)">{{ t.purchase_date }}</td>
            <td><span class="tag tag-hold" style="font-size:10px">{{ t.module }}</span></td>
            <td class="num amber">{{ t.stock_code || '-' }}</td>
            <td style="font-size:13px">{{ t.stock_name || '-' }}</td>
            <td><span :class="t.trans_type==='buy'?'tag-buy':'tag-sell'" class="tag">{{ t.trans_type==='buy'?'买入':'卖出' }}</span></td>
            <td class="num">{{ t.price ? `¥${t.price.toFixed(4)}` : '-' }}</td>
            <td class="num">{{ t.quantity ?? '-' }}</td>
            <td class="num">¥{{ t.amount.toLocaleString('zh-CN',{minimumFractionDigits:2}) }}</td>
            <td class="num" style="color:var(--text-dim)">{{ t.commission ? `¥${t.commission.toFixed(2)}` : '-' }}</td>
            <td style="font-size:12px;color:var(--text-dim)">{{ t.notes || '-' }}</td>
          </tr>
        </tbody>
      </table>

      <div v-else class="empty-state"><div class="empty-icon">◳</div>暂无记录</div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, watch } from 'vue'
import { useModeStore } from '../stores/mode'
import { api } from '../api'

const modeStore    = useModeStore()
const isSim        = computed(() => modeStore.mode === 'sim')
const items        = ref([])
const filterDate   = ref('')
const filterModule = ref('')
const modules      = ref([])

onMounted(async () => {
  modules.value = (await api.getMysqlModules()).data
  await load()
})
watch(() => modeStore.mode, load)

async function load() {
  if (isSim.value) {
    items.value = (await api.getOrders(200, filterDate.value || undefined)).data
  } else {
    items.value = (await api.getMysqlTx(200, filterModule.value || undefined)).data
  }
}

const statusTag   = s => ({ filled:'tag-filled', rejected:'tag-rejected', pending:'tag-pending', cancelled:'tag-hold' }[s]||'tag-hold')
const statusLabel = s => ({ filled:'已成交', pending:'待成交', rejected:'已拒绝', cancelled:'已撤单' }[s]||s)
const statusHint  = s => ({ filled:'按市价成功撮合', pending:'等待撮合', rejected:'涨跌停/资金不足/T+1等原因被拒', cancelled:'已撤销' }[s]||'')
</script>

<style scoped>
.filter-row { display:flex;gap:8px;align-items:center; }
.filter-label { font-size:11px;letter-spacing:1.2px;text-transform:uppercase;color:var(--qt-text-3);font-family:var(--font-num); }
.date-input { background:var(--qt-surface-2);border:1px solid var(--qt-line);border-radius:var(--qt-radius-sm);padding:0 12px;height:36px;color:var(--qt-text);font-family:var(--font-num);font-size:13px;outline:none;transition:border-color .2s;cursor:pointer; }
.date-input:focus { border-color:var(--qt-accent); }
.date-input::-webkit-datetime-edit { color:var(--qt-text); }
.date-input::-webkit-datetime-edit-fields-wrapper { color:var(--qt-text); }
.date-input::-webkit-calendar-picker-indicator { cursor:pointer;opacity:.7; }
.date-input::-webkit-calendar-picker-indicator:hover { opacity:1; }
</style>
