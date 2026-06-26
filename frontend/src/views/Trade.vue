<template>
  <div>
    <div class="page-header">
      <div>
        <div class="page-title">TRADE</div>
        <div class="page-subtitle">手动交易 · {{ isSim ? '模拟账户' : '实盘账户' }}</div>
      </div>
    </div>

    <div class="grid-2">

      <!-- ── 买入 ──────────────────────────────────────────────── -->
      <div class="card">
        <div class="card-header" style="color:var(--red)">买入下单</div>
        <div class="card-body">

          <div class="form-group">
            <label class="form-label" data-tip="输入6位股票/ETF代码，输入后按回车或点击查询">股票代码</label>
            <div class="code-row">
              <input class="trade-input" v-model="buy.code" placeholder="如 512480"
                maxlength="10" @keyup.enter="fetchBuyPrice" />
              <button class="btn btn-ghost" @click="fetchBuyPrice" :disabled="!buy.code || buy.loading">
                {{ buy.loading ? '查询中...' : '查询现价' }}
              </button>
            </div>
            <div v-if="buy.stockInfo" class="stock-info">
              <span class="num amber">{{ buy.code }}</span>
              <span class="stock-type-tag" :style="typeStyle(buy.stockInfo.type)">{{ typeLabel(buy.stockInfo.type) }}</span>
            </div>
          </div>

          <div class="form-group">
            <label class="form-label" data-tip="交易价格，可修改为限价">买入价格（元）</label>
            <div class="price-row">
              <input class="trade-input" type="number" v-model.number="buy.price"
                step="0.01" min="0" placeholder="输入或自动获取" />
              <button class="btn btn-ghost" @click="fetchBuyPrice" :disabled="!buy.code || buy.loading">↻ 刷新</button>
            </div>
            <div v-if="buy.price" class="price-hint">
              参考现价：<span class="num amber">¥{{ buy.price.toFixed(4) }}</span>
            </div>
          </div>

          <div class="form-group" v-if="!isSim">
            <label class="form-label" data-tip="实际买入日期，用于补全历史数据。留空则默认今天">购买日期</label>
            <input class="trade-input" type="date" v-model="buy.purchaseDate" :max="todayStr" />
            <div v-if="buy.purchaseDate && buy.purchaseDate !== todayStr" class="date-hint">
              将以 <span class="num amber">{{ buy.purchaseDate }}</span> 作为交易日期录入
            </div>
          </div>

          <div class="form-group">
            <label class="form-label" data-tip="购买股数，最小单位100股（ETF可1手=100份）">买入数量（股）</label>
            <div class="qty-row">
              <input class="trade-input" type="number" v-model.number="buy.quantity"
                step="100" min="100" placeholder="100" />
              <div class="quick-qty">
                <button v-for="n in [100,200,500,1000]" :key="n" class="qty-btn" @click="buy.quantity=n">{{ n }}</button>
              </div>
            </div>
            <div v-if="buy.price && buy.quantity" class="amount-preview">
              预计金额：<span class="num amber">¥{{ (buy.price * buy.quantity).toLocaleString('zh-CN',{minimumFractionDigits:2}) }}</span>
              <span style="color:var(--text-dim);font-size:11px">（+佣金万三）</span>
            </div>
          </div>

          <button class="trade-btn buy-btn" :disabled="!canBuy || buying"
            @click="executeBuy">
            {{ buying ? '提交中...' : `确认买入${buy.quantity ? ' '+buy.quantity+'股' : ''}` }}
          </button>

          <div v-if="buy.result" class="trade-result" :class="buy.result.ok ? 'ok' : 'fail'">
            {{ buy.result.msg }}
          </div>
        </div>
      </div>

      <!-- ── 卖出 ──────────────────────────────────────────────── -->
      <div class="card">
        <div class="card-header" style="color:var(--green)">卖出下单</div>
        <div class="card-body">

          <div class="form-group">
            <label class="form-label" data-tip="选择当前持有的标的">选择持仓</label>
            <select class="trade-select" v-model="sell.code" @change="onSelectHolding">
              <option value="">-- 选择持仓标的 --</option>
              <option v-for="h in sellHoldings" :key="h.code" :value="h.code">
                {{ h.code }} · {{ h.name }} · 可卖{{ h.available }}股
              </option>
            </select>
            <div v-if="selectedHolding" class="holding-info">
              <div class="holding-row">
                <span data-tip="当前持有总股数">持仓</span>
                <strong class="num">{{ selectedHolding.quantity }}股</strong>
              </div>
              <div class="holding-row">
                <span data-tip="T+1规则，昨日前买入的今日可卖">可卖</span>
                <strong class="num">{{ selectedHolding.available }}股</strong>
              </div>
              <div class="holding-row">
                <span data-tip="平均买入成本价">成本价</span>
                <strong class="num">¥{{ selectedHolding.cost.toFixed(4) }}</strong>
              </div>
              <div class="holding-row">
                <span data-tip="当前市场价格">现价</span>
                <strong class="num" :class="pnlCls(selectedHolding.pnlPct)">¥{{ selectedHolding.price?.toFixed(4) ?? '-' }}</strong>
              </div>
              <div class="holding-row">
                <span>浮动盈亏</span>
                <strong class="num" :class="pnlCls(selectedHolding.pnlPct)">
                  {{ selectedHolding.pnlPct >= 0 ? '+' : '' }}{{ selectedHolding.pnlPct?.toFixed(2) }}%
                </strong>
              </div>
            </div>
          </div>

          <div class="form-group" v-if="sell.code">
            <label class="form-label" data-tip="卖出成交价格，可按实际成交价手动填写">卖出价格（元）</label>
            <div class="price-row">
              <input class="trade-input" type="number" v-model.number="sell.price"
                step="0.01" min="0" placeholder="输入卖出价格" />
              <button class="btn btn-ghost" @click="sell.price = selectedHolding?.price || null" :disabled="!selectedHolding?.price">使用现价</button>
            </div>
          </div>

          <div class="form-group" v-if="sell.code">
            <label class="form-label" data-tip="卖出股数，不能超过可卖数量">卖出数量（股）</label>
            <div class="qty-row">
              <input class="trade-input" type="number" v-model.number="sell.quantity"
                step="100" min="100" :max="selectedHolding?.available" placeholder="100" />
              <div class="quick-qty">
                <button class="qty-btn" @click="sell.quantity = selectedHolding?.available">全部</button>
                <button class="qty-btn" @click="sell.quantity = Math.floor((selectedHolding?.available||0)/2/100)*100">半仓</button>
              </div>
            </div>
            <div v-if="sell.quantity && sell.price" class="amount-preview">
              预计到账：<span class="num green">
                ¥{{ (sell.price * sell.quantity * 0.999).toLocaleString('zh-CN',{minimumFractionDigits:2}) }}
              </span>
              <span style="color:var(--text-dim);font-size:11px">（扣印花税千一+佣金）</span>
            </div>
          </div>

          <button class="trade-btn sell-btn" :disabled="!canSell || selling"
            @click="executeSell">
            {{ selling ? '提交中...' : `确认卖出${sell.quantity ? ' '+sell.quantity+'股' : ''}` }}
          </button>

          <div v-if="sell.result" class="trade-result" :class="sell.result.ok ? 'ok' : 'fail'">
            {{ sell.result.msg }}
          </div>
        </div>
      </div>

    </div>

    <!-- 今日成交 -->
    <div class="card" style="margin-top:16px" v-if="trades.length">
      <div class="card-header">本次会话成交记录</div>
      <table class="data-table">
        <thead><tr>
          <th>时间</th><th>代码</th><th>方向</th><th>价格</th><th>数量</th><th>金额</th><th>状态</th>
        </tr></thead>
        <tbody>
          <tr v-for="t in trades" :key="t.id">
            <td class="num" style="font-size:11px;color:var(--text-dim)">{{ t.time }}</td>
            <td class="num amber">{{ t.code }}</td>
            <td><span :class="t.side==='买入'?'tag-buy':'tag-sell'" class="tag">{{ t.side }}</span></td>
            <td class="num">¥{{ t.price.toFixed(4) }}</td>
            <td class="num">{{ t.quantity }}</td>
            <td class="num">¥{{ t.amount.toLocaleString('zh-CN',{minimumFractionDigits:2}) }}</td>
            <td><span class="tag tag-filled">已成交</span></td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { usePortfolioStore } from '../stores/portfolio'
import { useModeStore } from '../stores/mode'
import { api } from '../api'

const store     = usePortfolioStore()
const modeStore = useModeStore()
const isSim     = computed(() => modeStore.mode === 'sim')

const todayStr = new Date().toISOString().slice(0,10)
const buy = ref({ code:'', price:null, quantity:100, loading:false, result:null, stockInfo:null, purchaseDate:'' })
const sell= ref({ code:'', price:null, quantity:100, result:null })
const buying  = ref(false)
const selling = ref(false)
const trades  = ref([])

// 持仓列表（买/卖用）
const simPositions  = computed(() => store.portfolio?.positions || [])
const realHoldings  = ref([])

const sellHoldings = computed(() => {
  if (isSim.value) {
    return simPositions.value.map(p => ({
      code: p.stock_code, name: p.stock_code,
      quantity: p.quantity, available: p.available,
      cost: p.cost_price, price: p.current_price,
      pnlPct: p.profit_pct * 100,
    }))
  }
  return realHoldings.value.map(h => ({
    code: String(h.stock_code), name: h.stock_name || h.stock_code,
    quantity: h.count || 0, available: h.count || 0,
    cost: h.avg_cost || 0, price: h.current_price,
    pnlPct: h.change_pct || 0,
  }))
})

const selectedHolding = computed(() =>
  sellHoldings.value.find(h => h.code === sell.value.code)
)

const canBuy  = computed(() => buy.value.code && buy.value.price > 0 && buy.value.quantity >= 100)
const canSell = computed(() => sell.value.code && sell.value.quantity > 0 &&
  sell.value.price > 0 && (selectedHolding.value?.available || 0) >= sell.value.quantity)

onMounted(async () => {
  store.fetch()
  try {
    realHoldings.value = (await api.getMysqlHoldings()).data
  } catch {}
})

function onSelectHolding() {
  sell.value.quantity = 100
  sell.value.price = selectedHolding.value?.price || null
  sell.value.result = null
}

async function fetchBuyPrice() {
  if (!buy.value.code) return
  buy.value.loading = true
  buy.value.result  = null
  try {
    const res = await fetch(`/api/price/${buy.value.code}`)
    if (!res.ok) throw new Error('获取失败')
    const data = await res.json()
    buy.value.price = data.price
    // 自动识别类型
    const dRes = await fetch(`/api/detect/${buy.value.code}`)
    const dData = await dRes.json()
    buy.value.stockInfo = dData
  } catch (e) {
    buy.value.result = { ok: false, msg: `查询失败：${e.message}，请手动填写价格` }
  } finally {
    buy.value.loading = false
  }
}

async function executeBuy() {
  if (!canBuy.value) return
  buying.value = true
  buy.value.result = null
  try {
    const res = await fetch('/api/trade/buy', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        code: buy.value.code,
        quantity: buy.value.quantity,
        price: buy.value.price,
        mode: modeStore.mode,
        purchase_date: buy.value.purchaseDate || undefined,
      })
    })
    const data = await res.json()
    if (!res.ok) throw new Error(data.detail || '交易失败')
    const amount = buy.value.price * buy.value.quantity
    trades.value.unshift({
      id: Date.now(), time: new Date().toLocaleTimeString('zh-CN'),
      code: buy.value.code, side: '买入',
      price: buy.value.price, quantity: buy.value.quantity, amount,
    })
    buy.value.result = { ok: true, msg: `买入成功 · ${buy.value.code} × ${buy.value.quantity}股 @ ¥${buy.value.price}` }
    store.fetch()
  } catch (e) {
    buy.value.result = { ok: false, msg: `买入失败：${e.message}` }
  } finally {
    buying.value = false
  }
}

async function executeSell() {
  if (!canSell.value) return
  selling.value = true
  sell.value.result = null
  const h = selectedHolding.value
  try {
    const res = await fetch('/api/trade/sell', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        code: sell.value.code,
        quantity: sell.value.quantity,
        price: sell.value.price,
        mode: modeStore.mode,
      })
    })
    const data = await res.json()
    if (!res.ok) throw new Error(data.detail || '交易失败')
    const price = sell.value.price || 0
    const amount = price * sell.value.quantity
    trades.value.unshift({
      id: Date.now(), time: new Date().toLocaleTimeString('zh-CN'),
      code: sell.value.code, side: '卖出',
      price, quantity: sell.value.quantity, amount,
    })
    sell.value.result = { ok: true, msg: `卖出成功 · ${sell.value.code} × ${sell.value.quantity}股` }
    sell.value.code = ''
    sell.value.price = null
    store.fetch()
    if (!isSim.value) realHoldings.value = (await api.getMysqlHoldings()).data
  } catch (e) {
    sell.value.result = { ok: false, msg: `卖出失败：${e.message}` }
  } finally {
    selling.value = false
  }
}

// 标的类型
const typeOptions = [
  { value:'stock',        label:'A股个股', color:'#4d9fff' },
  { value:'etf_broad',   label:'宽基ETF', color:'#00e5a0' },
  { value:'etf_sector',  label:'行业ETF', color:'#f0a500' },
  { value:'bond_convert',label:'可转债',  color:'#c77dff' },
  { value:'hk',          label:'港股通',  color:'#ff9f43' },
]
const typeStyle = val => { const t=typeOptions.find(x=>x.value===val); return t?{color:t.color,borderColor:t.color+'44',background:t.color+'11',border:'1px solid'}:{} }
const typeLabel = val => typeOptions.find(x=>x.value===val)?.label || val
const pnlCls    = v => v > 0 ? 'profit' : v < 0 ? 'loss' : 'neutral'
</script>

<style scoped>
.form-group { margin-bottom:20px; }
.form-label { display:block;font-size:11px;font-family:var(--font-num);letter-spacing:1.5px;color:var(--text-dim);text-transform:uppercase;margin-bottom:8px;cursor:default; }

.trade-input {
  background:var(--bg);border:1px solid var(--border);border-radius:6px;
  padding:10px 14px;color:var(--text);font-family:var(--font-num);font-size:14px;
  outline:none;transition:border-color .2s;width:100%;
}
.trade-input:focus { border-color:var(--amber); }

.trade-select {
  width:100%;background:var(--bg);border:1px solid var(--border);border-radius:6px;
  padding:10px 14px;color:var(--text);font-family:var(--font-ui);font-size:13px;
  outline:none;cursor:pointer;transition:border-color .2s;
}
.trade-select:focus { border-color:var(--amber); }

.code-row  { display:flex;gap:8px; }
.code-row .trade-input { flex:1; }
.price-row { display:flex;gap:8px; }
.price-row .trade-input { flex:1; }

.stock-info { display:flex;align-items:center;gap:8px;margin-top:6px; }
.stock-type-tag { padding:2px 8px;border-radius:4px;font-size:11px;font-family:var(--font-num); }

.price-hint  { margin-top:5px;font-size:12px;color:var(--text-dim);font-family:var(--font-num); }
.date-hint   { margin-top:5px;font-size:12px;color:var(--amber);font-family:var(--font-num); }

.qty-row     { display:flex;gap:8px;align-items:center; }
.qty-row .trade-input { width:120px;flex-shrink:0; }
.quick-qty   { display:flex;gap:4px;flex-wrap:wrap; }
.qty-btn     { padding:5px 10px;border-radius:5px;border:1px solid var(--border);background:var(--bg);color:var(--text-dim);font-size:12px;font-family:var(--font-num);cursor:pointer;transition:all .15s; }
.qty-btn:hover { border-color:var(--amber);color:var(--amber); }

.amount-preview { margin-top:5px;font-size:12px;color:var(--text-dim);font-family:var(--font-num); }
.green { color:var(--green); }

.trade-btn {
  width:100%;padding:14px;border-radius:8px;border:none;
  font-size:15px;font-family:var(--font-ui);font-weight:600;
  cursor:pointer;transition:all .2s;letter-spacing:.5px;margin-top:4px;
}
.trade-btn:disabled { opacity:.4;cursor:not-allowed; }
.buy-btn  { background:rgba(255,61,110,0.15);color:var(--red);border:1px solid rgba(255,61,110,0.3); }
.buy-btn:not(:disabled):hover { background:var(--red);color:#fff; }
.sell-btn { background:rgba(0,229,160,0.12);color:var(--green);border:1px solid rgba(0,229,160,0.3); }
.sell-btn:not(:disabled):hover { background:var(--green);color:#000; }

.trade-result { margin-top:10px;padding:10px 14px;border-radius:6px;font-size:13px;font-family:var(--font-num); }
.trade-result.ok   { background:rgba(0,229,160,0.1);color:var(--green);border:1px solid rgba(0,229,160,0.3); }
.trade-result.fail { background:rgba(255,61,110,0.1);color:var(--red);border:1px solid rgba(255,61,110,0.3); }

.holding-info { margin-top:10px;border:1px solid var(--border);border-radius:6px;overflow:hidden; }
.holding-row  { display:flex;justify-content:space-between;padding:8px 12px;font-size:13px;border-bottom:1px solid rgba(240,165,0,0.05);color:var(--text-dim); }
.holding-row:last-child { border-bottom:none; }
.holding-row strong { color:var(--text); }
</style>
