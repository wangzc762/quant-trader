<template>
  <div>
    <div class="page-header">
      <div>
        <div class="page-title">交易<span class="page-kicker">TRADE</span></div>
        <div class="page-subtitle">手动交易 · {{ isSim ? '模拟账户' : '实盘账户' }}</div>
      </div>
    </div>

    <div class="grid-2">

      <!-- ── 买入 ──────────────────────────────────────────────── -->
      <div class="card" @focusin="onFeeFocus('buy')" @pointerdown="onFeeFocus('buy')">
        <div class="card-header" style="color:var(--qt-up)">买入下单</div>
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
              <span class="stock-type-tag" :style="typeStyleOf(buy.stockInfo.type, true)">{{ typeLabelOf(buy.stockInfo.type) }}</span>
            </div>
          </div>

          <div class="form-group">
            <label class="form-label" :data-tip="isSim ? '模拟盘按卖一价成交，这里填的价格只用来估算金额与费用' : '实盘交易价格，按你填的价格记账'">
              {{ isSim ? '参考价（元）' : '买入价格（元）' }}
            </label>
            <div class="price-row">
              <input class="trade-input" type="number" v-model.number="buy.price"
                step="0.01" min="0" placeholder="输入或自动获取" />
              <button class="btn btn-ghost" @click="fetchBuyPrice" :disabled="!buy.code || buy.loading">↻ 刷新</button>
            </div>
            <div v-if="buy.price" class="price-hint">
              <template v-if="isSim">参考现价：<span class="num amber">{{ fmtPrice(buy.price, 4) }}</span> · 成交价以卖一价为准</template>
              <template v-else>参考现价：<span class="num amber">{{ fmtPrice(buy.price, 4) }}</span></template>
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
            <div v-if="buyError && buyTouched" class="field-err">{{ buyError }}</div>
            <div v-if="buyCost" class="fee-block" :class="{ 'fee-collapsed': isNarrow && !buyFeeOpen }">
              <div v-if="isNarrow" class="fee-head">
                <span v-if="!buyFeeOpen" class="fee-summary">预估费用 ≈ <span class="num">{{ fmtMoney(buyCost.commission) }}</span> · 合计 <span class="num fee-sum-strong">{{ fmtMoney(buyCost.total) }}</span></span>
                <span v-else class="fee-summary fee-summary-title">费用明细</span>
                <button type="button" class="fee-toggle" :aria-expanded="buyFeeOpen ? 'true' : 'false'"
                  aria-controls="buy-fee-detail" @click="toggleFee('buy')">{{ buyFeeOpen ? '收起' : '明细' }}</button>
              </div>
              <div v-show="!isNarrow || buyFeeOpen" id="buy-fee-detail" class="fee-detail">
                <div class="fee-row"><span data-tip="价格 × 数量">成交金额</span><span class="num">{{ fmtMoney(buyCost.amount) }}</span></div>
                <div class="fee-row">
                  <span data-tip="佣金 = max(金额 × 佣金率, 最低佣金)">佣金</span>
                  <span class="num">{{ fmtMoney(buyCost.commission) }}</span>
                </div>
                <div class="fee-row fee-total"><span>合计支出</span><span class="num">{{ fmtMoney(buyCost.total) }}</span></div>
                <div v-if="isSim && simCash != null" class="fee-row" :class="{ 'fee-over': buyCost.over }">
                  <span>下单后可用</span>
                  <span class="num">{{ fmtMoney(buyCost.cashAfter) }}</span>
                </div>
                <div v-if="buyCost.over" class="fee-warn">
                  还差 {{ fmtMoney(buyCost.total - simCash) }}，请减少数量
                </div>
                <div v-if="isSim" class="fee-note">按参考价估算；模拟盘实际按卖一价成交</div>
              </div>
              <div v-if="isNarrow && !buyFeeOpen && buyCost.over" class="fee-warn">
                还差 {{ fmtMoney(buyCost.total - simCash) }}，请减少数量
              </div>
            </div>
          </div>

          <div v-if="isSim && simCash != null" class="cash-hint">
            可用资金 <span class="num">{{ fmtMoney(simCash) }}</span>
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
      <div class="card" @focusin="onFeeFocus('sell')" @pointerdown="onFeeFocus('sell')">
        <div class="card-header" style="color:var(--qt-down)">卖出下单</div>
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
                <strong class="num">{{ fmtPrice(selectedHolding.cost, 4) }}</strong>
              </div>
              <div class="holding-row">
                <span data-tip="当前市场价格">现价</span>
                <strong class="num" :class="pnlCls(selectedHolding.pnlPct)">{{ fmtPrice(selectedHolding.price, 4) }}</strong>
              </div>
              <div class="holding-row">
                <span>浮动盈亏</span>
                <strong class="num" :class="pnlCls(selectedHolding.pnlPct)">
                  {{ selectedHolding.pnlPct != null ? fmtSignedPct(selectedHolding.pnlPct / 100) : '—' }}
                </strong>
              </div>
            </div>
            <!-- 还没选持仓：按钮是灰的，先说明原因（首屏 sellTouched=false 不显示） -->
            <div v-if="sellTouched && !sell.code" class="field-err">{{ sellHint }}</div>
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
            <!-- 数量侧「为什么不能卖」：T+1 冻结 / 空值 / 非整手 / 超过可卖，动过表单才出现 -->
            <div v-if="sellTouched && sellHint" class="field-err">{{ sellHint }}</div>
            <div v-if="sellCost" class="fee-block" :class="{ 'fee-collapsed': isNarrow && !sellFeeOpen }">
              <div v-if="isNarrow" class="fee-head">
                <span v-if="!sellFeeOpen" class="fee-summary">预估费用 ≈ <span class="num">{{ fmtMoney(r2(sellCost.commission + sellCost.stamp)) }}</span> · 到账 <span class="num fee-sum-strong green">{{ fmtMoney(sellCost.net) }}</span></span>
                <span v-else class="fee-summary fee-summary-title">费用明细</span>
                <button type="button" class="fee-toggle" :aria-expanded="sellFeeOpen ? 'true' : 'false'"
                  aria-controls="sell-fee-detail" @click="toggleFee('sell')">{{ sellFeeOpen ? '收起' : '明细' }}</button>
              </div>
              <div v-show="!isNarrow || sellFeeOpen" id="sell-fee-detail" class="fee-detail">
                <div class="fee-row"><span data-tip="价格 × 数量">成交金额</span><span class="num">{{ fmtMoney(sellCost.amount) }}</span></div>
                <div class="fee-row"><span>佣金</span><span class="num">{{ fmtSignedMoney(0 - sellCost.commission) }}</span></div>
                <div class="fee-row" :class="{ 'fee-zero': !sellCost.stamp }">
                  <span data-tip="个股 0.05%；ETF、可转债免征">印花税</span>
                  <span class="num">{{ sellCost.stamp ? fmtSignedMoney(0 - sellCost.stamp) : '免征' }}</span>
                </div>
                <div class="fee-row fee-total">
                  <span>预计到账</span>
                  <span class="num green">{{ fmtMoney(sellCost.net) }}</span>
                </div>
                <div v-if="isSim && simCash != null" class="fee-row">
                  <span>卖出后可用</span>
                  <span class="num">{{ fmtMoney(sellCost.cashAfter) }}</span>
                </div>
              </div>
            </div>
          </div>

          <div v-if="!sellHoldings.length" class="sell-empty">
            <div class="se-icon">▣</div>
            <div>当前没有可卖持仓</div>
            <div class="se-tip">模拟盘还没有成交过；等信号成交或用左侧买入建仓后，这里会出现可卖标的。</div>
          </div>

          <button v-else class="trade-btn sell-btn" :disabled="!canSell || selling"
            @click="executeSell">
            {{ selling ? '提交中...' : `确认卖出${sell.quantity ? ' '+sell.quantity+'股' : ''}` }}
          </button>

          <div v-if="sell.result" class="trade-result" :class="sell.result.ok ? 'ok' : 'fail'">
            {{ sell.result.msg }}
          </div>
        </div>
      </div>

    </div>

    <!-- 到价提醒 -->
    <div class="card" style="margin-top:16px">
      <div class="card-header" data-tip="交易时段每 5 分钟检查一次价格，触发后邮件通知（一次性，可重新启用）">
        ⏰ 到价提醒
        <span class="num" style="color:var(--qt-text-2)">{{ alerts.length }} 条<template v-if="alertsErr && alerts.length"> · 上次结果</template></span>
      </div>
      <div class="card-body">
        <div class="alert-form">
          <input class="trade-input" v-model="alertForm.code" placeholder="代码 如 600519" maxlength="10" style="width:130px" />
          <select class="trade-input" v-model="alertForm.condition" style="width:110px">
            <option value="above">≥ 涨到</option>
            <option value="below">≤ 跌到</option>
          </select>
          <input class="trade-input" v-model.number="alertForm.price" type="number" step="0.01" min="0" placeholder="目标价" style="width:110px" />
          <input class="trade-input" v-model="alertForm.note" placeholder="备注（可选）" style="flex:1;min-width:120px" />
          <button class="btn btn-primary" :disabled="!alertForm.code || !alertForm.price || alertAdding" @click="addAlert">
            {{ alertAdding ? '添加中...' : '+ 添加提醒' }}
          </button>
        </div>

        <!-- 接口失败：只报原因 + 重试，已有列表保留在下面（拿不到 ≠ 没有提醒） -->
        <div v-if="alertsErr" class="alert-err" role="alert">
          <span>提醒加载失败</span>
          <span class="alert-err-msg" :title="alertsErr">{{ alertsErr }}</span>
          <button class="btn btn-ghost btn-sm" :disabled="alertsLoading" @click="loadAlerts">
            {{ alertsLoading ? '重试中...' : '重试' }}
          </button>
        </div>

        <table class="data-table" v-if="alerts.length" style="margin-top:12px">
          <thead><tr>
            <th>代码</th><th>条件</th><th>目标价</th><th>状态</th><th>备注</th><th>操作</th>
          </tr></thead>
          <tbody>
            <tr v-for="a in alerts" :key="a._id">
              <td class="num amber">{{ a.stock_code }}<span v-if="a.name" style="color:var(--qt-text-1);margin-left:6px">{{ a.name }}</span></td>
              <td><span class="tag" :class="a.condition === 'above' ? 'tag-buy' : 'tag-sell'">{{ a.condition === 'above' ? '≥ 涨到' : '≤ 跌到' }}</span></td>
              <td class="num">{{ fmtPrice(a.target_price) }}</td>
              <td>
                <!-- 三种态只由后端真实字段推出：triggered_at / enabled（无 status、无 expires_at） -->
                <span v-if="alertState(a) === 'triggered'" class="tag alert-tag triggered"
                  :data-tip="`触发价 ¥${a.triggered_price} · ${a.triggered_at}`">已触发</span>
                <span v-else-if="alertState(a) === 'pending'" class="tag alert-tag pending"
                  :data-tip="`创建于 ${a.created_at || '时间未知'}`">待触发</span>
                <span v-else class="tag alert-tag disabled"
                  :data-tip="`创建于 ${a.created_at || '时间未知'} · 未触发过，已手动停用`">已停用</span>
              </td>
              <td style="color:var(--qt-text-2);font-size:12px;max-width:200px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{{ a.note || '-' }}</td>
              <td>
                <button v-if="!a.enabled" class="btn btn-ghost btn-sm" @click="toggleAlert(a, true)">重新启用</button>
                <button v-else class="btn btn-ghost btn-sm" @click="toggleAlert(a, false)">停用</button>
                <button class="btn btn-ghost btn-sm" style="margin-left:4px" @click="removeAlert(a)">删除</button>
              </td>
            </tr>
          </tbody>
        </table>
        <!-- 成功且空才叫「暂无」：加载中 / 失败都不冒充空态 -->
        <div v-else-if="alertsLoaded && !alertsErr" class="alert-empty">暂无提醒 — 设定目标价，盘中到价自动邮件通知你</div>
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
            <td class="num" style="font-size:11px;color:var(--qt-text-2)">{{ t.time }}</td>
            <td class="num amber">{{ t.code }}</td>
            <td><span :class="t.side==='买入'?'tag-buy':'tag-sell'" class="tag">{{ t.side }}</span></td>
            <td class="num">{{ fmtPrice(t.price, 4) }}</td>
            <td class="num">{{ t.quantity }}</td>
            <td class="num">{{ fmtMoney(t.amount) }}</td>
            <td><span class="tag tag-filled">已成交</span></td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onBeforeUnmount, watch } from 'vue'
import { usePortfolioStore } from '../stores/portfolio'
import { useModeStore } from '../stores/mode'
import { useToastStore } from '../stores/toast'
import { api } from '../api'
import { typeLabelOf, typeStyleOf } from '../utils/instrumentType'
import { fmtMoney, fmtPrice, fmtSignedMoney, fmtSignedPct } from '../utils/format.js'
import { errBrief } from '../utils/errors.js'
import { holdingOptions, sellPayload, validateBuy, validateSell } from '../utils/trade.js'

const toast = useToastStore()

const store     = usePortfolioStore()
const modeStore = useModeStore()
const isSim     = computed(() => modeStore.mode === 'sim')

// ── 窄屏（≤640）：费用块默认收成一行摘要，桌面保持全量展开 ──────
// 初始值同步 matchMedia，避免首屏先渲染全量明细再折叠闪一下。
const isNarrow   = ref(typeof window !== 'undefined' && window.matchMedia('(max-width: 640px)').matches)
const buyFeeOpen = ref(false)
const sellFeeOpen = ref(false)
let narrowMq = null
let activeFeeSide = 'buy'

function onNarrowChange(e) {
  isNarrow.value = e.matches
  // 回到桌面宽度时一并收起，下次再缩窄时从折叠态开始
  if (!e.matches) {
    buyFeeOpen.value = false
    sellFeeOpen.value = false
  }
}

// 买入/卖出是同一页的两张卡：焦点切到另一侧时把已展开的费用明细收回，
// 满足「切换买入/卖出时重置为折叠」。
function onFeeFocus(side) {
  if (!isNarrow.value || activeFeeSide === side) return
  activeFeeSide = side
  buyFeeOpen.value = false
  sellFeeOpen.value = false
}

// 同一时间只展开一侧；再点一次收起
function toggleFee(side) {
  activeFeeSide = side
  if (side === 'buy') {
    buyFeeOpen.value = !buyFeeOpen.value
    if (buyFeeOpen.value) sellFeeOpen.value = false
  } else {
    sellFeeOpen.value = !sellFeeOpen.value
    if (sellFeeOpen.value) buyFeeOpen.value = false
  }
}

const todayStr = new Date().toISOString().slice(0,10)
const buy = ref({ code:'', price:null, quantity:100, loading:false, result:null, stockInfo:null, purchaseDate:'' })
const sell= ref({ code:'', price:null, quantity:100, result:null })
const buying  = ref(false)
const selling = ref(false)
const trades  = ref([])

// ── 成交幂等键（A）：同一笔成交重试复用同一键，服务器只记一次；
//    新成交（成功或改了参数）生成新键
let buyIdemKey = null
let sellIdemKey = null

function newIdemKey() {
  return (crypto?.randomUUID?.()
    || `${Date.now()}-${Math.random().toString(36).slice(2, 10)}`)
}

watch(() => [buy.value.code, buy.value.quantity, buy.value.price, buy.value.purchaseDate],
  () => { buyIdemKey = null })
watch(() => [sell.value.code, sell.value.quantity, sell.value.price],
  () => { sellIdemKey = null })

function buyKey() { if (!buyIdemKey) buyIdemKey = newIdemKey(); return buyIdemKey }
function sellKey() { if (!sellIdemKey) sellIdemKey = newIdemKey(); return sellIdemKey }

// 持仓列表（买/卖用）
const simPositions  = computed(() => store.portfolio?.positions || [])
const realHoldings  = ref([])

// 模拟盘 cost_price/available 与实盘 avg_cost/count 的字段差异收在 utils/trade.js，
// 这里只决定数据源；映射口径与单测在同一个文件里，改一处就能一起验。
const sellHoldings = computed(() =>
  holdingOptions(
    isSim.value ? simPositions.value : realHoldings.value,
    isSim.value ? 'sim' : 'real',
  )
)

const selectedHolding = computed(() =>
  sellHoldings.value.find(h => h.code === sell.value.code)
)

// 模拟盘直接读台账里的可用资金；实盘以券商账户为准，不在这里显示
const simCash = computed(() => isSim.value ? (store.portfolio?.cash ?? null) : null)

// ── 费用预估：与后端 paper._calc_cost 同口径 ──────────────
// 佣金 = max(金额 × 佣金率, 最低佣金)；印花税只对个股卖出收（ETF/可转债免征）。
const fees = ref({ rate: 0.0003, min: 5, stamp: 0.0005 })
const sellType = ref('stock')   // 卖出标的类型，决定印花税免不免
const r2 = v => Math.round(v * 100) / 100
async function loadFees() {
  try {
    const { data } = await api.getSettings()
    const m = data?.matching || {}
    fees.value = {
      rate:  Number(m.commission_rate  ?? 0.0003),
      min:   Number(m.commission_min   ?? 5),
      stamp: Number(m.stamp_duty_rate  ?? 0.0005),
    }
  } catch { /* 拿不到配置就用默认口径，预估仍比原来准 */ }
}

const buyCost = computed(() => {
  const price = +buy.value.price || 0
  const qty   = +buy.value.quantity || 0
  if (price <= 0 || qty <= 0) return null
  const amount     = r2(price * qty)
  const commission = r2(Math.max(amount * fees.value.rate, fees.value.min))
  const total      = r2(amount + commission)
  const cash       = simCash.value
  return {
    amount, commission, total,
    cashAfter: cash != null ? r2(cash - total) : null,
    over:      cash != null && total > cash + 1e-6,
  }
})

const sellCost = computed(() => {
  const price = +sell.value.price || 0
  const qty   = +sell.value.quantity || 0
  if (price <= 0 || qty <= 0) return null
  const amount     = r2(price * qty)
  const commission = r2(Math.max(amount * fees.value.rate, fees.value.min))
  const stamp      = sellType.value === 'stock' ? r2(amount * fees.value.stamp) : 0
  const net        = r2(amount - commission - stamp)
  const cash       = simCash.value
  return { amount, commission, stamp, net, cashAfter: cash != null ? r2(cash + net) : null }
})

// 买入校验：按钮禁用与 executeBuy 提交前共用同一个 validateBuy 结果
// （代码 6 位 / 价格 > 0 / 整手 / 金额 + 佣金 ≤ 可用资金）
const buyCheck = computed(() => validateBuy({
  code: buy.value.code,
  price: buy.value.price,
  qty: buy.value.quantity,
  cash: simCash.value,
}))
const buyError = computed(() => buyCheck.value.ok ? '' : buyCheck.value.error)
const canBuy   = computed(() => buyCheck.value.ok)
// 首屏不该先报错：用户碰过买入表单（或点过提交）之后才展示第一条提示
const buyTouched = ref(false)
watch(
  [() => buy.value.code, () => buy.value.price, () => buy.value.quantity],
  () => { if (buy.value.code || buy.value.price || buy.value.quantity) buyTouched.value = true },
  // sync：成交成功后复位的 false 才不会被这一拍异步回调改回 true（否则提示会残留）
  { flush: 'sync' },
)
// 禁用条件不变：先选了持仓，再校验数量（非空/正数/不超可卖）与价格
const sellCheck = computed(() => validateSell({
  quantity: sell.value.quantity,
  available: selectedHolding.value?.available || 0,
  price: sell.value.price,
}))
const canSell = computed(() => !!sell.value.code && sellCheck.value.ok)

// 卖出侧「为什么不能卖」：和买入同一条思路——别只把按钮变灰，把原因写在数量框下面。
// 首屏保持安静：用户动过卖出表单（任一字段非空）之后才展示第一条提示。
const sellTouched = ref(false)
watch(
  [() => sell.value.code, () => sell.value.price, () => sell.value.quantity],
  () => { if (sell.value.code || sell.value.price || sell.value.quantity) sellTouched.value = true },
  // sync：成交清空字段后复位的 false 才不会被这一拍异步回调改回 true
  { flush: 'sync' },
)

// 文案优先级：没选持仓 → 可卖 0（T+1 冻结，最常见）→ 数量空/非正 → 非整手
// → 超过可卖 → 其余原因（价格等）。除两处定制文案外一律复用 validateSell 原文案。
const sellHint = computed(() => {
  if (!sell.value.code || !selectedHolding.value) return '请先选择要卖出的持仓'

  // 今日买入的股份 T+1 才解锁：可卖为 0 时填多少都过不了校验，先解释原因
  const available = selectedHolding.value.available || 0
  if (available === 0) return '可卖 0 股：今日买入的股份 T+1 后才能卖出'

  // 空值 / 0 / 负数：沿用 validateSell 的原文案（frontend/src/utils/trade.js:135-136）
  const qty = +sell.value.quantity
  if (!sell.value.quantity || !Number.isFinite(qty) || qty <= 0) return sellCheck.value.reason

  // 模拟盘 place_order 会按整手向下取整（backend/engine/paper.py:33/211-212），非整手是「静默少卖」；
  // 实盘允许零股卖出（real_account.validate_quantity 只要求正整数），所以只在模拟盘提示。
  if (isSim.value && qty % 100 !== 0) {
    return `模拟盘按整手成交：${qty} 股只会成交 ${Math.floor(qty / 100) * 100} 股`
  }

  // 超过可卖：把上限写进文案，省得回上面持仓行看「可卖 N 股」
  if (qty > available) return `可卖 ${available} 股，最多卖这么多`

  // 兜底：价格没填等剩余原因，仍用 validateSell 原文案
  return sellCheck.value.reason
})

onMounted(async () => {
  narrowMq = window.matchMedia('(max-width: 640px)')
  isNarrow.value = narrowMq.matches
  narrowMq.addEventListener('change', onNarrowChange)
  store.fetch()
  loadFees()
  try {
    realHoldings.value = (await api.getMysqlHoldings()).data
  } catch {}
  loadAlerts()
})

onBeforeUnmount(() => {
  narrowMq?.removeEventListener('change', onNarrowChange)
  narrowMq = null
})

// ── 到价提醒 ──────────────────────────────────────────
const alerts = ref([])
const alertsErr = ref('')
const alertsLoaded = ref(false)   // 至少成功加载过一次（空态只在这之后才成立）
const alertsLoading = ref(false)
const alertForm = ref({ code: '', condition: 'above', price: null, note: '' })
const alertAdding = ref(false)

// 后端 price_alerts 只有 {enabled, triggered_at, triggered_price, created_at, condition,
// target_price}（backend/engine/price_alerts.py:4-5），没有 status / expires_at。
// 所以状态只读这两个真实字段，不用「当前价是否已满足」去猜：
//   triggered_at 有值 → 已触发（一次性，触发后 enabled=False）
//   enabled=True     → 待触发
//   其余             → 已停用（未触发过、被手动关掉）
function alertState(a) {
  if (a.triggered_at) return 'triggered'
  if (a.enabled) return 'pending'
  return 'disabled'
}

async function loadAlerts() {
  alertsLoading.value = true
  try {
    alerts.value = (await api.getAlerts()).data || []
    alertsErr.value = ''
    alertsLoaded.value = true
  } catch (e) {
    // 只记原因，不清空 alerts：接口失败 ≠ 没有提醒（清空会把「加载失败」伪装成空态）
    alertsErr.value = errBrief(e)
  } finally {
    alertsLoading.value = false
  }
}

async function addAlert() {
  alertAdding.value = true
  try {
    await api.createAlert({
      stock_code: alertForm.value.code.trim(),
      condition: alertForm.value.condition,
      target_price: alertForm.value.price,
      note: alertForm.value.note.trim(),
    })
    alertForm.value = { code: '', condition: 'above', price: null, note: '' }
    loadAlerts()
    toast.success('到价提醒已添加')
  } catch (e) {
    toast.error(e.response?.data?.detail || e.message)
  } finally { alertAdding.value = false }
}

async function toggleAlert(a, enabled) {
  try {
    await api.toggleAlert(a._id, enabled)
    loadAlerts()
  } catch (e) {
    // 原来 catch {} 会让「点了没反应」；失败也走 errBrief，和加载失败同一套文案
    toast.error(`操作失败：${errBrief(e)}`)
  }
}

async function removeAlert(a) {
  if (!confirm(`删除 ${a.stock_code} 的提醒？`)) return
  try {
    await api.deleteAlert(a._id)
    loadAlerts()
  } catch (e) {
    toast.error(`删除失败：${errBrief(e)}`)
  }
}

function onSelectHolding() {
  sell.value.quantity = 100
  sell.value.price = selectedHolding.value?.price || null
  sell.value.result = null
  sellType.value = selectedHolding.value?.type || 'stock'
  if (sell.value.code) detectSellType(sell.value.code)
}

// 卖出侧持仓没有类型字段，单独问一次（印花税要靠它判断免不免）
async function detectSellType(code) {
  try {
    const res = await fetch(`/api/detect/${code}`)
    if (!res.ok) return
    const data = await res.json()
    if (sell.value.code === code && data?.type) sellType.value = data.type
  } catch { /* 拿不到就按个股口径，印花税多条提示而已 */ }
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
  // 提交前再走一次校验（buyCheck 就是 validateBuy），防止按钮状态与表单不同步
  if (!buyCheck.value.ok) return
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
        idempotency_key: buyKey(),          // 同笔重试复用，成功后自动换新键
      })
    })
    const data = await res.json()
    if (!res.ok) throw new Error(data.detail || '交易失败')
    buyIdemKey = null                       // 成交成功 → 下一笔是新成交
    // 模拟盘按卖一价成交，以接口返回的成交价为准；实盘按填的价格记账
    const fill = +(data?.result?.price ?? buy.value.price) || buy.value.price
    const amount = fill * buy.value.quantity
    trades.value.unshift({
      id: Date.now(), time: new Date().toLocaleTimeString('zh-CN'),
      code: buy.value.code, side: '买入',
      price: fill, quantity: buy.value.quantity, amount,
    })
    buy.value.result = {
      ok: true,
      msg: `买入成功 · ${buy.value.code} × ${buy.value.quantity}股 @ ¥${fill}`
        + (isSim.value && fill !== buy.value.price ? `（填的 ${buy.value.price}，模拟盘按卖一价成交）` : ''),
    }
    buy.value.price = fill
    buyTouched.value = false                // 成交后表单回到「安静」态，再次动手才提示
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
      body: JSON.stringify(sellPayload({
        code: sell.value.code,
        quantity: sell.value.quantity,
        price: sell.value.price,
        mode: modeStore.mode,
        idempotencyKey: sellKey(),          // 同笔重试复用，成功后自动换新键
      }))
    })
    const data = await res.json()
    if (!res.ok) throw new Error(data.detail || '交易失败')
    sellIdemKey = null                      // 成交成功 → 下一笔是新成交
    // 成交价以接口返回为准（模拟盘按买一价成交，实盘按填的价格）
    const price = +(data?.result?.price ?? sell.value.price) || (sell.value.price || 0)
    const amount = price * sell.value.quantity
    trades.value.unshift({
      id: Date.now(), time: new Date().toLocaleTimeString('zh-CN'),
      code: sell.value.code, side: '卖出',
      price, quantity: sell.value.quantity, amount,
    })
    sell.value.result = { ok: true, msg: `卖出成功 · ${sell.value.code} × ${sell.value.quantity}股 @ ¥${price}` }
    sell.value.code = ''
    sell.value.price = null
    sellTouched.value = false               // 成交后表单回到「安静」态，再次动手才提示
    store.fetch()
    if (!isSim.value) realHoldings.value = (await api.getMysqlHoldings()).data
  } catch (e) {
    sell.value.result = { ok: false, msg: `卖出失败：${e.message}` }
  } finally {
    selling.value = false
  }
}

// 标的类型标签/颜色统一来自 utils/instrumentType.js（tag 用 typeStyleOf(val, true) 补 1px 实边）

const pnlCls    = v => v > 0 ? 'profit' : v < 0 ? 'loss' : 'neutral'
</script>

<style scoped>
.form-group { margin-bottom:20px; }
.form-label { display:block;font-size:11px;font-family:var(--font-num);letter-spacing:1.5px;color:var(--qt-text-2);text-transform:uppercase;margin-bottom:8px;cursor:default; }

.trade-input {
  background:var(--qt-bg-page);border:1px solid var(--qt-line);border-radius:6px;
  padding:10px 14px;color:var(--qt-text-1);font-family:var(--font-num);font-size:14px;
  outline:none;transition:border-color .2s;width:100%;
}
.trade-input:focus { border-color:var(--qt-accent); }

/* 到价提醒 */
.alert-form { display:flex;gap:8px;flex-wrap:wrap;align-items:center; }
.alert-form .trade-input { width:auto;padding:8px 12px;font-size:13px; }
.alert-empty { color:var(--qt-text-2);font-size:12px;text-align:center;padding:18px 0;letter-spacing:.5px; }
.alert-err{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:8px 0;font-size:12px;color:var(--qt-up)}
.alert-err-msg{flex:1 1 auto;min-width:0;color:var(--qt-text-3);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
/* 状态标签：待触发=info / 已触发=warn / 已停用=text-3（后端没有 expired 态，不复用 tag-pending 的琥珀色） */
.alert-tag { border:1px solid transparent; }
.alert-tag.pending   { color:var(--qt-info);   background:var(--qt-info-bg); border-color:var(--qt-info-border); }
.alert-tag.triggered { color:var(--qt-warn);   background:var(--qt-warn-bg); border-color:color-mix(in srgb, var(--qt-warn) 26%, transparent); }
.alert-tag.disabled  { color:var(--qt-text-3); background:var(--qt-hold-bg); border-color:var(--qt-line); }
.btn-sm { padding:3px 10px;font-size:11px; }

.trade-select {
  width:100%;background:var(--qt-bg-page);border:1px solid var(--qt-line);border-radius:6px;
  padding:10px 14px;color:var(--qt-text-1);font-family:var(--font-ui);font-size:13px;
  outline:none;cursor:pointer;transition:border-color .2s;
}
.trade-select:focus { border-color:var(--qt-accent); }

.code-row  { display:flex;gap:8px; }
.code-row .trade-input { flex:1; }
.price-row { display:flex;gap:8px; }
.price-row .trade-input { flex:1; }

.stock-info { display:flex;align-items:center;gap:8px;margin-top:6px; }
.stock-type-tag { padding:2px 8px;border-radius:4px;font-size:11px;font-family:var(--font-num); }

.price-hint  { margin-top:5px;font-size:12px;color:var(--qt-text-2);font-family:var(--font-num); }
.date-hint   { margin-top:5px;font-size:12px;color:var(--qt-accent);font-family:var(--font-num); }

.qty-row     { display:flex;gap:8px;align-items:center; }
.qty-row .trade-input { width:120px;flex-shrink:0; }
.quick-qty   { display:flex;gap:4px;flex-wrap:wrap; }
.qty-btn     { padding:5px 10px;border-radius:5px;border:1px solid var(--qt-line);background:var(--qt-bg-page);color:var(--qt-text-2);font-size:12px;font-family:var(--font-num);cursor:pointer;transition:all .15s; }
.qty-btn:hover { border-color:var(--qt-accent);color:var(--qt-accent); }
.field-err   { margin-top:6px;font-size:12px;font-family:var(--font-num);color:var(--qt-up); }

.amount-preview { margin-top:5px;font-size:12px;color:var(--qt-text-2);font-family:var(--font-num); }
.green { color:var(--qt-down); }

/* 费用预估：金额 / 佣金 / 印花税 / 合计，右对齐等宽数字 */
.fee-block {
  margin-top:8px;padding:9px 11px;border:1px solid var(--qt-line-soft);border-radius:9px;
  background:var(--qt-bg-sunken);font-size:12px;
}
.fee-row { display:flex;justify-content:space-between;align-items:baseline;gap:12px;padding:2px 0;color:var(--qt-text-2); }
.fee-row .num { color:var(--qt-text-1);font-size:12.5px; }
.fee-row.fee-total {
  margin-top:4px;padding-top:6px;border-top:1px dashed var(--qt-line);
  color:var(--qt-text-1);font-weight:600;
}
.fee-row.fee-total .num { font-size:14px;color:var(--qt-accent); }
.fee-row.fee-zero .num { color:var(--qt-text-3);font-weight:400; }
.fee-row.fee-over .num { color:var(--qt-up); }
.fee-warn { margin-top:5px;font-size:11.5px;color:var(--qt-up); }
.fee-note { margin-top:4px;font-size:11px;color:var(--qt-text-3);line-height:1.5; }

/* 窄屏折叠态：左侧一行「预估费用 ≈ ¥5.00 · 合计 ¥79.30」，右侧「明细」 */
.fee-head { display:flex;align-items:center;justify-content:space-between;gap:7px;min-height:24px; }
.fee-summary {
  min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
  font-size:11px;line-height:1.45;letter-spacing:-.1px;color:var(--qt-text-2);font-family:var(--font-num);
}
.fee-summary .num { color:var(--qt-text-1); }
.fee-summary .fee-sum-strong { color:var(--qt-accent);font-weight:600; }
.fee-summary-title { color:var(--qt-text-1);letter-spacing:.3px; }
.fee-toggle {
  display:inline-flex;align-items:center;justify-content:center;flex-shrink:0;
  min-height:24px;padding:0 7px;border:1px solid var(--qt-line);border-radius:5px;
  background:var(--qt-bg-page);color:var(--qt-text-2);font-family:var(--font-ui);
  font-size:11px;line-height:1;cursor:pointer;transition:border-color .15s,color .15s;
}
.fee-toggle:hover, .fee-toggle:focus-visible { border-color:var(--qt-accent);color:var(--qt-accent); }
.fee-block.fee-collapsed { padding:7px 10px; }
.fee-block.fee-collapsed .fee-head { min-height:20px; }

.trade-btn {
  width:100%;padding:14px;border-radius:8px;border:none;
  font-size:15px;font-family:var(--font-ui);font-weight:600;
  cursor:pointer;transition:all .2s;letter-spacing:.5px;margin-top:4px;
}
/* 禁用态：红/绿底 + 0.4 透明度在亮色主题下是「粉底粉字」，改成中性灰 */
.trade-btn:disabled {
  background: var(--qt-surface-2); color: var(--qt-text-3);
  border-color: var(--qt-line); opacity: 1; cursor: not-allowed;
}
.buy-btn  { background:color-mix(in srgb, var(--qt-up) 15%, transparent);color:var(--qt-up);border:1px solid color-mix(in srgb, var(--qt-up) 30%, transparent); }
.buy-btn:not(:disabled):hover { background:var(--qt-up);color:#fff; }
.sell-btn { background:color-mix(in srgb, var(--qt-down) 12%, transparent);color:var(--qt-down);border:1px solid color-mix(in srgb, var(--qt-down) 30%, transparent); }
.sell-btn:not(:disabled):hover { background:var(--qt-down);color:#000; }

.trade-result { margin-top:10px;padding:10px 14px;border-radius:6px;font-size:13px;font-family:var(--font-num); }
.trade-result.ok   { background:color-mix(in srgb, var(--qt-down) 10%, transparent);color:var(--qt-down);border:1px solid color-mix(in srgb, var(--qt-down) 30%, transparent); }
.trade-result.fail { background:color-mix(in srgb, var(--qt-up) 10%, transparent);color:var(--qt-up);border:1px solid color-mix(in srgb, var(--qt-up) 30%, transparent); }

.holding-info { margin-top:10px;border:1px solid var(--qt-line);border-radius:6px;overflow:hidden; }
.holding-row  { display:flex;justify-content:space-between;padding:8px 12px;font-size:13px;border-bottom:1px solid color-mix(in srgb, var(--qt-accent) 5%, transparent);color:var(--qt-text-2); }
.holding-row:last-child { border-bottom:none; }
.holding-row strong { color:var(--qt-text-1); }

.cash-hint { display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:2px 0 4px;font-size:12px;color:var(--qt-text-2); }
.cash-hint .num { color:var(--qt-text-1); }
.cash-over { color:var(--qt-up);font-size:11px; }
.sell-empty {
  margin-top:14px;padding:26px 16px;border:1px dashed var(--qt-line);border-radius:8px;
  text-align:center;color:var(--qt-text-2);font-size:13px;
}
.sell-empty .se-icon { font-size:22px;opacity:.45;margin-bottom:6px; }
.sell-empty .se-tip { margin-top:6px;font-size:11px;color:var(--qt-text-3);line-height:1.6; }
</style>
