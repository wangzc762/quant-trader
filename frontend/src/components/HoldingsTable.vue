<template>
  <div class="card">
    <div class="card-header">{{ title }}</div>
    <table class="data-table" v-if="positions.length">
      <thead><tr>
        <th data-tip="股票代码">代码</th>
        <th data-tip="股票/基金名称">名称</th>
        <th data-tip="持有股数">持仓量</th>
        <th data-tip="T+1规则下可卖出股数">可卖量</th>
        <th data-tip="平均买入成本价">成本价</th>
        <th data-tip="当前实时价格">现价</th>
        <th data-tip="当前持仓总市值">市值</th>
        <th data-tip="浮动盈亏金额及百分比">浮动盈亏</th>
      </tr></thead>
      <tbody>
        <tr v-for="pos in positions" :key="pos.stock_code">
          <td class="num amber">{{ pos.stock_code }}</td>
          <td>{{ pos.stock_name || '-' }}</td>
          <td class="num">{{ pos.quantity }}</td>
          <td class="num"
            :data-tip="pos.available < pos.quantity ? 'T+1限制，部分今日不可卖' : '全部可卖'">
            {{ pos.available }}
          </td>
          <td class="num">{{ pos.cost_price.toFixed(2) }}</td>
          <td class="num">{{ pos.current_price.toFixed(2) }}</td>
          <td class="num">¥{{ pos.market_value.toLocaleString('zh-CN',{minimumFractionDigits:2}) }}</td>
          <td>
            <div class="num" :class="pnlCls(pos.profit)">{{ fmtPnl(pos.profit) }}</div>
            <div class="num" :class="pnlCls(pos.profit_pct)" style="font-size:11px">{{ fmtPct(pos.profit_pct) }}</div>
          </td>
        </tr>
      </tbody>
    </table>
    <div v-else class="empty-state" style="padding:36px 24px">
      <div class="empty-icon">
        <svg viewBox="0 0 24 24" aria-hidden="true">
          <rect x="3.5" y="4.5" width="17" height="15" rx="2.5" />
          <path d="M3.5 9.5h17M9 9.5v10" />
        </svg>
      </div>
      <p class="empty-title">暂无持仓</p>
      <p class="empty-hint">今天还没有成交。分析出的买入建议会先出现在「信号」里，成交后才会进这张表。</p>
    </div>
  </div>
</template>

<script setup>
defineProps({ positions: { type: Array, default: () => [] }, title: { type: String, default: '持仓' } })
const fmtPnl = v => `${+v>=0?'+':''}¥${Math.abs(+v).toLocaleString('zh-CN',{minimumFractionDigits:2})}`
const fmtPct = v => `${(+v*100).toFixed(2)}%`
const pnlCls = v => +v>0?'profit':+v<0?'loss':'neutral'
</script>
