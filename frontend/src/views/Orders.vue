<template>
  <div>
    <div class="page-header">
      <div>
        <div class="page-title">订单<span class="page-kicker">ORDERS</span></div>
        <div class="page-subtitle">{{ isSim ? '模拟成交记录' : '实盘交易记录 · MySQL transactions' }}</div>
      </div>
      <div class="filter-stack">
        <div class="filter-row">
          <label class="filter-label">日期</label>
          <template v-if="isSim">
            <input type="date" class="date-input" v-model="filterDate"
                   title="留空显示全部，选日期只看当天" @change="load" />
            <button v-if="filterDate" class="btn btn-ghost btn-xs" @click="filterDate = ''; load()">全部</button>
          </template>
          <select v-else class="date-input" v-model="filterModule" @change="load">
            <option value="">全部</option>
            <option v-for="m in modules" :key="m" :value="m">{{ m }}</option>
          </select>
        </div>
        <div v-if="isSim" class="filter-row">
          <label class="filter-label">方向</label>
          <button v-for="d in dirOptions" :key="d" class="filter-pill"
                  :class="{ on: dirFilter === d }" @click="dirFilter = d">{{ d }} {{ dirCount(d) }}</button>
          <span class="filter-gap" />
          <label class="filter-label">状态</label>
          <button v-for="s in statusOptions" :key="s.v" class="filter-pill"
                  :class="{ on: statusFilter === s.v }" @click="statusFilter = s.v">{{ s.t }}</button>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        {{ isSim ? '模拟订单记录' : '实盘交易记录' }}
        <span class="num" style="color:var(--qt-text-2)">
          {{ isSim && (dirFilter || statusFilter) ? `${shown.length} / ${items.length} 条` : `${items.length} 条` }}
        </span>
      </div>

      <!-- 接口失败只降级这一块：筛选条、日期、模块下拉与卡片头仍在，异常不再冒到 ErrorBoundary -->
      <div v-if="loadErr" class="empty-state state-error" role="alert">
        <p class="empty-title">订单加载失败</p>
        <p class="empty-hint state-error-msg" :title="loadErr">{{ loadErr }}</p>
        <button class="btn btn-ghost btn-sm" @click="load">重试</button>
      </div>

      <!-- 模拟订单 -->
      <div class="table-wrap" v-else-if="isSim && shown.length">
      <table class="data-table">
        <thead><tr>
          <th data-tip="订单创建时间">时间</th><th data-tip="股票代码">代码</th>
          <th data-tip="买入或卖出">方向</th><th data-tip="成交价格（保留原始精度）">成交价</th>
          <th data-tip="成交股数">数量</th><th class="c-opt" data-tip="成交金额">金额</th>
          <th class="c-opt" data-tip="佣金+印花税">费用</th><th data-tip="订单状态">状态</th>
          <th class="c-opt">备注</th>
        </tr></thead>
        <tbody>
          <tr v-for="o in shown" :key="o.id">
            <td class="num cell-time" :title="o.created_at">{{ fmtTime(o.created_at) }}</td>
            <td class="num amber">{{ o.stock_code }}</td>
            <td><span :class="o.action==='买入'?'tag-buy':'tag-sell'" class="tag">{{ o.action }}</span></td>
            <td class="num" :title="`¥${o.price}`">{{ fmtPrice(o.price, digitsOf(o.stock_code)) }}</td>
            <td class="num">{{ o.quantity }}</td>
            <td class="num c-opt">{{ fmtMoney(o.amount) }}</td>
            <td class="num c-opt cell-dim"
              :data-tip="`佣金 ${fmtMoney(o.commission)} + 印花税 ${fmtMoney(o.stamp_duty)}`">
              {{ fmtMoney(o.commission + o.stamp_duty) }}
            </td>
            <td><span :class="statusTag(o.status)" class="tag" :data-tip="statusHint(o.status)">{{ statusLabel(o.status) }}</span></td>
            <td class="c-opt cell-note">{{ o.reject_reason || '-' }}</td>
          </tr>
        </tbody>
      </table>
      </div>

      <!-- 实盘交易 -->
      <div class="table-wrap" v-else-if="!isSim && items.length">
      <table class="data-table">
        <thead><tr>
          <th data-tip="交易日期">日期</th><th class="c-opt">分类</th><th data-tip="股票/ETF代码">代码</th>
          <th class="c-opt" data-tip="名称">名称</th><th data-tip="交易方向">方向</th>
          <th data-tip="交易价格（元/份）">价格</th><th data-tip="交易数量">数量</th>
          <th class="c-opt" data-tip="交易金额（元）">金额</th><th class="c-opt" data-tip="手续费（元）">手续费</th>
          <th class="c-opt" data-tip="备注">备注</th>
        </tr></thead>
        <tbody>
          <tr v-for="t in items" :key="t.id">
            <td class="num" style="font-size:12px;color:var(--qt-text-2)">{{ t.purchase_date }}</td>
            <td class="c-opt"><span class="tag tag-hold" style="font-size:10px">{{ t.module }}</span></td>
            <td class="num amber">{{ t.stock_code || '-' }}<span v-if="t.stock_name" class="name-inline">{{ t.stock_name }}</span></td>
            <td class="c-opt" style="font-size:13px">{{ t.stock_name || '-' }}</td>
            <td><span :class="t.trans_type==='buy'?'tag-buy':'tag-sell'" class="tag">{{ t.trans_type==='buy'?'买入':'卖出' }}</span></td>
            <td class="num">{{ t.price ? fmtPrice(t.price, digitsOf(t.stock_code)) : '-' }}</td>
            <td class="num">{{ t.quantity ?? '-' }}</td>
            <td class="num c-opt">{{ fmtMoney(t.amount) }}</td>
            <td class="num" style="color:var(--qt-text-2)">{{ t.commission != null ? fmtMoney(t.commission) : '-' }}</td>
            <td class="c-opt" style="font-size:12px;color:var(--qt-text-2)">{{ t.notes || '-' }}</td>
          </tr>
        </tbody>
      </table>
      </div>

      <div v-else class="empty-state">
        <div class="empty-icon">◳</div>
        <!-- 模拟盘有筛选：是筛选筛空了，不是没下过单 -->
        <template v-if="isSim && (dirFilter || statusFilter)">
          <p class="empty-title">没有符合筛选条件的订单</p>
          <p class="empty-hint">换个方向或状态看看，也可以清空筛选显示全部</p>
          <button class="btn btn-ghost" @click="clearFilters">清空筛选</button>
        </template>
        <!-- 模拟盘无筛选：真的还没下过单 -->
        <template v-else-if="isSim">
          <p class="empty-title">暂无记录</p>
          <p class="empty-hint">在交易页下单后，这里会出现成交记录</p>
          <button class="btn btn-ghost" @click="$router.push('/trade')">去交易</button>
        </template>
        <!-- 实盘：记录来自 MySQL，说明同步节奏，避免误以为坏了 -->
        <template v-else>
          <p class="empty-title">暂无实盘成交</p>
          <p class="empty-hint">实盘记录来自 MySQL 成交表，下单后约 1 分钟内同步到这里；未成交的建议不会出现在这里</p>
          <button class="btn btn-ghost" @click="$router.push('/trade')">去交易页</button>
        </template>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, watch } from 'vue'
import { useModeStore } from '../stores/mode'
import { api } from '../api'
import { fmtPrice, fmtMoney, digitsOf } from '../utils/format.js'

const modeStore    = useModeStore()
const isSim        = computed(() => modeStore.mode === 'sim')
const items        = ref([])
const filterDate   = ref('')
const filterModule = ref('')
const modules      = ref([])
const dirFilter    = ref('')
const statusFilter = ref('')
// 接口失败只降级成列表区的错误块（就地提示 + 重试），
// 以前异常一路冒到 ErrorBoundary，整个模块被换成「这个模块渲染出错」，筛选条也跟着消失
const loadErr      = ref('')

const dirOptions = ['全部', '买入', '卖出']
const statusOptions = [
  { v: '', t: '全部' }, { v: 'filled', t: '已成交' }, { v: 'pending', t: '待成交' },
  { v: 'rejected', t: '已拒绝' }, { v: 'cancelled', t: '已撤单' },
]

const shown = computed(() => items.value.filter(o => {
  if (dirFilter.value && dirFilter.value !== '全部' && o.action !== dirFilter.value) return false
  if (statusFilter.value && o.status !== statusFilter.value) return false
  return true
}))

const dirCount = d => (d === '全部' ? items.value.length : items.value.filter(o => o.action === d).length)

// 空态里的「清空筛选」：方向/状态是本地过滤，日期是后端参数，改过就要重查一次
function clearFilters() {
  const hadDate = !!filterDate.value
  dirFilter.value = ''
  statusFilter.value = ''
  filterDate.value = ''
  if (hadDate) load()
}

// 列表只需要 月-日 时:分，完整时间进 title
function fmtTime(t) {
  if (!t) return '-'
  const m = String(t).match(/(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})/)
  return m ? `${m[2]}-${m[3]} ${m[4]}:${m[5]}` : t
}

onMounted(async () => {
  // 模块下拉只是辅助筛选：拿不到就留空，不阻断下面的订单列表
  try {
    modules.value = (await api.getMysqlModules()).data || []
  } catch (e) {
    modules.value = []
    console.warn('[orders] 实盘模块列表加载失败', e)
  }
  await load()
})
watch(() => modeStore.mode, load)

async function load() {
  try {
    if (isSim.value) {
      items.value = (await api.getOrders(200, filterDate.value || undefined)).data
    } else {
      items.value = (await api.getMysqlTx(200, filterModule.value || undefined)).data
    }
    loadErr.value = ''
  } catch (e) {
    // 就地降级：错误文案写进 loadErr 交给模板，异常不再外抛（否则 ErrorBoundary 接管整个模块）
    loadErr.value = e?.message || String(e)
  }
}

const statusTag   = s => ({ filled:'tag-filled', rejected:'tag-rejected', pending:'tag-pending', cancelled:'tag-hold' }[s]||'tag-hold')
const statusLabel = s => ({ filled:'已成交', pending:'待成交', rejected:'已拒绝', cancelled:'已撤单' }[s]||s)
const statusHint  = s => ({ filled:'按市价成功撮合', pending:'等待撮合', rejected:'涨跌停/资金不足/T+1等原因被拒', cancelled:'已撤销' }[s]||'')
</script>

<style scoped>
.filter-stack { display:flex;flex-direction:column;gap:8px;align-items:flex-end; }
.filter-row { display:flex;gap:8px;align-items:center;flex-wrap:wrap;justify-content:flex-end; }
.filter-gap { width:6px; }
.filter-label { font-size:11px;letter-spacing:1.2px;text-transform:uppercase;color:var(--qt-text-3);font-family:var(--font-num); }
/* 390px 下 pill 只有 ~23px 高，指头点不中：抬到 34px 触控高度；
   原先这里没有皮肤（裸 button），与信号页不一致，顺手补成同一套胶囊。 */
.filter-pill { display:inline-flex;align-items:center;min-height:34px;padding:0 14px;border-radius:17px;
  border:1px solid var(--qt-line);background:transparent;color:var(--qt-text-2);font-size:var(--qt-fs-xs);
  font-family:var(--qt-font-ui);cursor:pointer;transition:all .15s; }
.filter-pill:hover { border-color:var(--qt-accent-border);color:var(--qt-text-1); }
.filter-pill.on { color:var(--qt-bg-page);background:var(--qt-accent);border-color:var(--qt-accent); }
.cell-time { color:var(--qt-text-3);font-size:12px;white-space:nowrap; }
.cell-dim { font-size:11px;color:var(--qt-text-3); }
.cell-note { font-size:12px;color:var(--qt-text-3);max-width:180px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap; }
/* 桌面端名称是独立列；手机上该列收起，名称改挂在代码下方 */
.name-inline { display:none; }
.date-input { background:var(--qt-surface-2);border:1px solid var(--qt-line);border-radius:var(--qt-radius-sm);padding:0 12px;height:36px;color:var(--qt-text-1);font-family:var(--font-num);font-size:13px;outline:none;transition:border-color .2s;cursor:pointer; }
.date-input:focus { border-color:var(--qt-accent); }
.date-input::-webkit-datetime-edit { color:var(--qt-text-1); }
.date-input::-webkit-datetime-edit-fields-wrapper { color:var(--qt-text-1); }
.date-input::-webkit-calendar-picker-indicator { cursor:pointer;opacity:.7; }
.date-input::-webkit-calendar-picker-indicator:hover { opacity:1; }
/* 列表区错误态：全局 .empty-state 已给内边距/居中，这里只补配色与错误摘要的换行约束 ——
   摘要可能是 axios 的「Request failed with status code 500」或后端 detail，长串要能在 390px 内断行 */
.state-error .empty-title { color:var(--qt-up); }
.state-error-msg { max-width:52ch;word-break:break-all; }

@media (max-width: 640px) {
  .filter-stack { align-items:stretch; }
  .filter-row { justify-content:flex-start; }
  /* 手机上分类/备注没有信息量，名称与代码重复：三列都藏掉；
     只剩 7 列仍放不下，名称改挂在代码下方 */
  .c-opt { display:none; }
  .name-inline {
    display:block;max-width:72px;margin-top:2px;
    overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
    font-size:10px;line-height:1.2;font-weight:400;font-family:var(--qt-font-ui);
    color:var(--qt-text-3);
  }
  .cell-time { font-size:11px; }
  /* 金额=价格×数量（可派生）、手续费是小钱：手机上先让位给「时间/代码/方向/价格/数量/状态」 */
  .data-table th, .data-table td { padding:5px 6px; }
}
</style>
