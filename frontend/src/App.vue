<template>
  <div class="terminal-root" :class="{ 'nav-open': navOpen }">
    <div class="bg-grid"></div>

    <!-- 抽屉遮罩：仅窄屏出现 -->
    <div class="nav-scrim" @click="navOpen = false"></div>

    <aside class="sidebar" id="app-sidebar">
      <div class="logo">
        <span class="logo-icon">
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <path d="M12 3l7 4v10l-7 4-7-4V7z" />
            <path d="M8.5 14.5l2.5-3 2 1.8 2.5-3.3" />
          </svg>
        </span>
        <div class="logo-text">
          <span class="logo-title">QUANT</span>
          <span class="logo-sub">TERMINAL</span>
        </div>
      </div>

      <!-- 模式切换 -->
      <div class="mode-switcher">
        <button class="mode-btn" :class="{ active: modeStore.mode === 'sim' }"
          title="模拟账户" @click="modeStore.setMode('sim')">
          <span class="mode-dot sim"></span><span class="mode-label">模拟</span>
        </button>
        <button class="mode-btn" :class="{ active: modeStore.mode === 'real' }"
          title="实盘账户" @click="modeStore.setMode('real')">
          <span class="mode-dot real"></span><span class="mode-label">实盘</span>
        </button>
      </div>

      <nav class="nav-menu">
        <div v-for="g in navGroups" :key="g.label" class="nav-group">
          <div class="nav-group-label">{{ g.label }}</div>
          <router-link v-for="item in g.items" :key="item.path"
            :to="item.path" class="nav-item" :class="{ active: $route.path === item.path }"
            @click="navOpen = false">
            <svg class="nav-icon" viewBox="0 0 24 24" aria-hidden="true">
              <path :d="ICONS[item.icon]" />
            </svg>
            <span class="nav-label">{{ item.label }}</span>
          </router-link>
        </div>
      </nav>

      <!-- 进度指示（点击跳转日志页看实时输出） -->
      <div v-if="progressStore.isActive" class="sidebar-progress" data-tip="点击查看实时分析日志"
           @click="$router.push('/logs')">
        <div class="sp-bar"><div class="sp-fill" :style="{width:progressStore.pct+'%'}"></div></div>
        <span class="sp-text">{{ progressStore.pct }}% · {{ progressStore.current?.message?.slice(0,20) }}</span>
      </div>

      <div class="sidebar-footer">
        <div class="ws-dot" :class="wsConnected ? 'live' : 'dead'"></div>
        <span class="ws-text">{{ wsConnected ? 'LIVE' : 'OFF' }}</span>
        <span class="ws-time">{{ currentTime }}</span>
        <div class="ws-actions">
        <button class="theme-btn" @click="toggleNotify"
                :aria-label="notifyEnabled ? '分析完成桌面通知：已开启' : '分析完成桌面通知：已关闭'"
                :aria-pressed="notifyEnabled ? 'true' : 'false'"
                :title="notifyEnabled ? '分析完成桌面通知：开' : '分析完成桌面通知：关'">
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <path d="M18 8a6 6 0 1 0-12 0c0 7-2 8-2 8h16s-2-1-2-8M10.3 20a2 2 0 0 0 3.4 0" />
            <path v-if="!notifyEnabled" class="slash" d="M4 4l16 16" />
          </svg>
        </button>
        <button class="theme-btn" @click="theme.toggle()"
                :aria-label="theme.isDark ? '切换到浅色主题' : '切换到深色主题'"
                :title="theme.isDark ? '切换到浅色主题' : '切换到深色主题'"
                :aria-pressed="theme.isDark ? 'false' : 'true'">
          <svg v-if="theme.isDark" viewBox="0 0 24 24" aria-hidden="true">
            <circle cx="12" cy="12" r="4" />
            <path d="M12 2v2M12 20v2M2 12h2M20 12h2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M19.1 4.9l-1.4 1.4M6.3 17.7l-1.4 1.4" />
          </svg>
          <svg v-else viewBox="0 0 24 24" aria-hidden="true">
            <path d="M21 13.2A8.6 8.6 0 1 1 10.8 3a6.8 6.8 0 0 0 10.2 10.2z" />
          </svg>
        </button>
        </div>
      </div>
    </aside>

    <main class="main-area">
      <!-- 全局状态条：模式 + 数据来源 + 分析进度 + 大盘 + 行情源 -->
      <div class="topbar" :class="modeStore.mode">
        <!-- 抽屉开关：仅窄屏出现 -->
        <button class="nav-toggle" :aria-expanded="navOpen ? 'true' : 'false'"
          :aria-label="navOpen ? '关闭导航' : '打开导航'"
          aria-controls="app-sidebar" @click="navOpen = !navOpen">☰</button>
        <span class="mode-badge">
          <span class="mode-dot" :class="modeStore.mode"></span>
          {{ modeStore.mode === 'sim' ? '模拟账户' : '实盘账户' }}
        </span>
        <span class="mode-hint">{{ modeStore.mode === 'sim' ? '数据来源：内部 SQLite' : '数据来源：MySQL · home 库' }}</span>

        <!-- 分析状态带（运行时常驻，点击进日志）-->
        <div v-if="progressStore.isActive" class="analysis-strip" @click="$router.push('/logs')"
             data-tip="点击查看实时分析日志">
          <span class="as-pulse"></span>
          <span class="as-stage">{{ stripStageLabel }}</span>
          <span class="as-count">{{ progressStore.current?.current || 0 }}/{{ progressStore.current?.total || 0 }}</span>
          <div class="as-bar"><div class="as-fill" :style="{ width: progressStore.pct + '%' }"></div></div>
          <span class="as-current" v-if="stripCurrentStock">{{ stripCurrentStock }}</span>
          <span class="as-eta" v-if="stripEta">≈剩 {{ stripEta }}</span>
        </div>

        <!-- 大盘防御/中性时常驻提示：这直接决定今天还开不开仓 -->
        <div v-if="regime.regime && regime.regime !== '进攻' && regime.regime !== '未知'"
             class="regime-strip" :class="regime.allow_buy ? 'neutral' : 'defensive'"
             :data-tip="regime.reason">
          <span class="rs-dot"></span>
          <span class="rs-text">大盘{{ regime.regime }}</span>
          <span class="rs-detail">
            {{ regime.allow_buy ? `仓位 ${Math.round(regime.position_scale * 100)}%`
               : regime.allow_buy_broad ? '个股/行业 ETF 停开仓 · 宽基/策略 ETF 半仓'
               : '暂停新开仓' }}
            · 沪深300 {{ regime.close }}
          </span>
        </div>

        <!-- 行情源被限流时才出现：否则数据停更却看不出原因 -->
        <div v-if="feedBlocked.length" class="feed-strip" @click="$router.push('/settings')"
             :data-tip="feedTip">
          <span class="fs-icon">⚠</span>
          <span class="fs-text">{{ feedAltCount ? '已切换备用源' : '行情源限流中' }}</span>
          <span class="fs-detail">
            {{ feedBlocked.length }} 个接口熔断 · 最快 {{ feedRetryText }}后重试
            <template v-if="feedAltCount"> · {{ feedAltCount }} 类数据走备源</template>
          </span>
        </div>
      </div>

      <!-- 页面级渲染兜底：视图抛错时只替换这一块，侧栏/顶栏照常可用 -->
      <ErrorBoundary>
        <router-view v-slot="{ Component }">
          <transition name="fade" mode="out-in">
            <component :is="Component" />
          </transition>
        </router-view>
      </ErrorBoundary>
    </main>

    <HelpBubble />
    <ToastHost />
  </div>
</template>

<script setup>
import { ref, watch, onMounted, onUnmounted } from 'vue'
import { useRoute } from 'vue-router'
import { createWS, api } from './api'
import { usePortfolioStore } from './stores/portfolio'
import { useThemeStore } from './stores/theme'
import { useModeStore } from './stores/mode'
import { useProgressStore } from './stores/progress'
import { useToastStore } from './stores/toast'
import { useEscClose } from './composables/useEscClose'
import { computed } from 'vue'
import HelpBubble from './components/HelpBubble.vue'
import ToastHost from './components/ToastHost.vue'
import ErrorBoundary from './components/ErrorBoundary.vue'

const wsConnected   = ref(false)
const currentTime   = ref('')
const store         = usePortfolioStore()
const route         = useRoute()
const theme         = useThemeStore()
const modeStore     = useModeStore()
const progressStore = useProgressStore()
const toast         = useToastStore()

// 分析完成桌面通知
const notifyEnabled = ref(localStorage.getItem('notifyEnabled') === '1')
async function toggleNotify() {
  if (notifyEnabled.value) {
    notifyEnabled.value = false
    localStorage.setItem('notifyEnabled', '0')
    toast.info('已关闭分析完成桌面通知')
    return
  }
  if (!('Notification' in window)) {
    toast.error('当前浏览器不支持桌面通知')
    return
  }
  let perm = Notification.permission
  if (perm === 'default') perm = await Notification.requestPermission()
  if (perm === 'granted') {
    notifyEnabled.value = true
    localStorage.setItem('notifyEnabled', '1')
    toast.success('已开启：分析完成后桌面通知你')
  } else {
    toast.error('通知权限被拒绝，请在浏览器地址栏站点设置里允许')
  }
}

let _notifiedTask = null
async function notifyDone(data) {
  if (!notifyEnabled.value || Notification.permission !== 'granted') return
  if (!data || data.status !== 'done') return
  if (data.task_id && data.task_id === _notifiedTask) return   // 防重复
  _notifiedTask = data.task_id
  const modeLabel = data.mode === 'real' ? '实盘' : '模拟'
  const stageLabel = (data.stage === 'screening' || data.stage === 'screen-deep') ? '选股' : '分析'
  let body = data.message || `${data.total || 0} 只标的已完成`
  try {
    const t = (await api.getTodayActions(data.mode)).data
    if (t?.summary) {
      const s = t.summary
      body = `建议买入 ${s.buy} · 卖出 ${s.sell} · 预警 ${s.watch} · 拦截 ${s.blocked}`
    }
  } catch {}
  try {
    const n = new Notification(`AI ${stageLabel}完成 · ${modeLabel}`, {
      body, icon: '/favicon.ico', tag: 'quant-analysis',
    })
    n.onclick = () => { window.focus(); n.close() }
  } catch {}
}

/* 导航图标：内联 SVG 描边（24×24），不依赖字体里有没有那个字形 */
const ICONS = {
  home:      'M4 10.5 12 4l8 6.5V20a1 1 0 0 1-1 1h-4v-6H9v6H5a1 1 0 0 1-1-1z',
  positions: 'M3 8h18v11H3zM8 8V6a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2M3 13h18',
  quote:     'M4 4v16h16M8 15l3.5-4.5L15 13l4-6',
  signals:   'M3 12h4l2.5-6 4 12 2.5-6h5',
  screening: 'M3 5h18l-7 8.2V19l-4 2v-7.8z',
  trade:     'M8 6h11l-3.5-3.5M16 18H5l3.5 3.5',
  orders:    'M6 3h9l4 4v14H6zM9 11h6M9 15h6M9 19h3',
  stats:     'M5 20V11M10 20V5M15 20v-6M20 20V8',
  backtest:  'M4 19V5M4 19h16M7 14l4-4.5 3 2.5 5.5-6',
  strategy:  'M12 3l2.6 6.4L21 12l-6.4 2.6L12 21l-2.6-6.4L3 12l6.4-2.6z',
  logs:      'M4 5h16v14H4zM8 9l3 3-3 3M13 15h4',
  scheduler: 'M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM12 7.5V12l3 2',
  settings:  'M12 15.5a3.5 3.5 0 1 0 0-7 3.5 3.5 0 0 0 0 7zM4 8h5M15 8h5M4 16h3M11 16h9',
}

const navGroups = [
  { label: '交易', items: [
    { path: '/',          icon: 'home',      label: '总览' },
    { path: '/positions', icon: 'positions', label: '持仓' },
    { path: '/quote',     icon: 'quote',     label: '行情' },
    { path: '/signals',   icon: 'signals',   label: '信号' },
    { path: '/screening', icon: 'screening', label: '选股' },
    { path: '/trade',     icon: 'trade',     label: '交易' },
    { path: '/orders',    icon: 'orders',    label: '订单' },
  ] },
  { label: '研究', items: [
    { path: '/stats',    icon: 'stats',    label: '统计' },
    { path: '/backtest', icon: 'backtest', label: '回测' },
    { path: '/strategy', icon: 'strategy', label: '策略' },
  ] },
  { label: '系统', items: [
    { path: '/scheduler', icon: 'scheduler', label: '任务' },
    { path: '/logs',      icon: 'logs',      label: '日志' },
    { path: '/settings',  icon: 'settings',  label: '配置' },
  ] },
]

const stripStageLabel = computed(() => {
  const c = progressStore.current
  if (!c) return ''
  const m = c.mode === 'real' ? '实盘' : '模拟'
  return (c.stage === 'screening' || c.stage === 'screen-deep') ? `${m}·选股中` : `${m}·分析中`
})

const stripCurrentStock = computed(() => {
  const steps = progressStore.current?.steps || []
  const running = steps.filter(s => s.status === 'running')
  if (!running.length) return ''
  return running.length > 1
    ? `${running[0].stock} +${running.length - 1}`   // 并行时显示第一只 +N
    : running[0].stock
})

const stripEta = computed(() => {
  const c = progressStore.current
  if (!c || !c.total) return ''
  const done = (c.steps || []).filter(s => s.status === 'done' && s.elapsed > 0)
  if (done.length < 1) return ''
  const avg = done.reduce((s, x) => s + x.elapsed, 0) / done.length
  // 并行度：正在跑的步骤数（至少 1）
  const running = (c.steps || []).filter(s => s.status === 'running').length || 1
  const remaining = Math.max(c.total - c.current, 0)
  const sec = Math.round(remaining * avg / running)
  if (sec <= 0) return ''
  if (sec < 60) return `${sec}秒`
  return `${Math.floor(sec / 60)}分${sec % 60 ? (sec % 60) + '秒' : ''}`
})

// 大盘择时。防御档会暂停新开仓，这事必须在界面上看得见 ——
// 否则「今天怎么一单没买」会变成一个查不出原因的问题。
const regime = ref({})

async function loadRegime() {
  try {
    const r = await fetch('/api/market/regime')
    regime.value = await r.json()
  } catch {}
}

// 窄屏抽屉。宽屏时侧栏常驻，这个状态不参与布局
const navOpen = ref(false)
useEscClose(navOpen, () => { navOpen.value = false })
// 路由一变就收起：比只在 nav-item 上挂 @click 稳，程序化跳转也能覆盖
watch(() => route.path, () => { navOpen.value = false })

// ── 行情源限流状态 ──────────────────────────────────────────
// 之前被东财限流时，K线库悄悄停更、资金流因子缺失，界面上完全看不出原因，
// 只能翻容器日志。这里做成只在异常时才出现的状态带。
const feedStatus = ref({})

const feedBlocked = computed(() =>
  Object.entries(feedStatus.value.breakers || {})
    .filter(([, b]) => b.state === 'open'))

const feedRetry = computed(() => {
  if (!feedBlocked.value.length) return 0
  return Math.min(...feedBlocked.value.map(([, b]) => b.retry_in || 0))
})
// 343s 这种原始秒数读着费劲：超过一分钟说「约 N 分钟」
const feedRetryText = computed(() => {
  const s = feedRetry.value
  if (!s) return ''
  const m = Math.round(s / 60)
  return m >= 1 ? `约 ${m} 分钟` : `${Math.round(s)} 秒`
})

// 有几类数据正在走备用源 —— 换源成功时状态带的措辞要跟着变，
// 否则会让人以为数据断了，其实分析照常
const feedAltCount = computed(() =>
  Object.values(feedStatus.value.active_sources || {}).filter(v => v.src !== 'em').length)

const feedTip = computed(() => {
  const names = feedBlocked.value.map(([n]) => n).join('、')
  const alt = Object.entries(feedStatus.value.active_sources || {})
    .filter(([, v]) => v.src !== 'em')
    .map(([k, v]) => `${k}→${v.label}`).join('、')
  return `${names} 正被限流，已暂停请求以免延长封禁。`
    + (alt ? `已自动换源：${alt}，分析不受影响。` : '')
    + `点击去配置页看详情`
})

async function loadFeedStatus() {
  try {
    const r = await fetch('/api/feed/status')
    feedStatus.value = await r.json()
  } catch {}
}

// 加载指定模式的进度/历史（按请求发起时的模式保存：结果归属发起模式，
// 快速连续切换时不会被旧响应污染其他模式的分桶）
async function loadProgressFor(mode) {
  const seq = progressStore.nextReq(mode)          // 本轮请求序号（最后发起者优先）
  const expectWsRev = progressStore.wsRevOf(mode)  // 请求发起时的 WS 版本
  try {
    const res = await fetch('/api/progress?mode=' + mode)
    const data = await res.json()
    // 双通道旧响应保护：
    // 1) 期间有更新的 WS 推送（版本变化）→ 丢弃，WS 是实时权威；
    // 2) 已有更新的 HTTP 补查（序号过期）→ 丢弃，只有最后发起者能应用。
    // 两个条件都满足才应用，绝不把状态倒退到更旧的时间点。
    if (progressStore.wsRevOf(mode) !== expectWsRev) return
    if (seq !== progressStore.reqSeqOf(mode)) return
    if (data.current) {
      progressStore.update(data.current, { fromWs: false })
    } else {
      // 服务器确认该模式无任务：清掉之前缓存的陈旧运行状态，
      // 避免「错过结束推送 → 切换模式补查为 null → 页面仍显示运行中」
      progressStore.clear(mode)
    }
    progressStore.loadHistory(data.history || [], mode)
  } catch {}
}

let timer = null
let feedTimer = null
// WS 句柄提升到 setup 作用域：卸载时统一关闭，防止幽灵重连
let sock = null
onMounted(async () => {
  // 拉取失败由页面自己的错误态兜底，这里不能产生未捕获的 rejection
  store.fetch().catch(() => {})
  loadFeedStatus()
  loadRegime()
  feedTimer = setInterval(() => { loadFeedStatus(); loadRegime() }, 30000)
  loadProgressFor(modeStore.mode)
  // 切换模式立即补查该模式的任务进度，而不是一直显示空闲直到下一条 WS 消息
  watch(() => modeStore.mode, m => loadProgressFor(m))

  // 【2026-09-29 P1 修复】重连由 createWS 内部持有（指数退避），
  // 这里只通过 onStatus 观察状态——不得再覆盖 onclose（正是 OFF 不恢复的根因）
  sock = createWS(msg => {
    if (msg.type === 'refresh' || msg.type === 'signal' || msg.type === 'price_update') {
      store.fetch().catch(() => {})
      if (msg.type === 'price_update') store.triggerPriceUpdate()
    }
    if (msg.type === 'progress') {
      progressStore.update(msg.data)
      if (msg.data?.status === 'done') notifyDone(msg.data)
    }
  }, ok => { wsConnected.value = ok })
  const tick = () => { currentTime.value = new Date().toLocaleTimeString('zh-CN', { hour12: false }) }
  tick(); timer = setInterval(tick, 1000)
})
onUnmounted(() => {
  clearInterval(timer)
  clearInterval(feedTimer)
  sock && sock.close()
})
</script>

<style>
/* ── CSS 变量 ─────────────────────────────────────────────── */
/* 组件历史引用的短名（字体/圆角/阴影/卡底）在这里映射到 tokens.css；
   品牌色/文本色/背景色的旧名已在 11-02 全量迁走（--amber/--text/--bg… 归零），不再保留兼容层 */
:root, [data-theme="dark"] {
  --bg-card: var(--qt-bg-card);
  --shadow: var(--qt-shadow-card);
  --font-num: var(--qt-font-num);
  --font-ui: var(--qt-font-ui);
  --font-ttl: var(--qt-font-ttl);
  --radius: var(--qt-radius-lg);
}

* { margin:0; padding:0; box-sizing:border-box; }
body { background:var(--qt-bg-page); color:var(--qt-text-1); font-family:var(--font-ui); transition:background .25s,color .25s; }
a { text-decoration:none; color:inherit; }

/* dvh 而不是 vh：手机浏览器地址栏收放时 vh 不变，页面会被顶出去一截 */
.terminal-root { display:flex; height:100vh; height:100dvh; overflow:hidden; }
.bg-grid {
  position:fixed; inset:0; z-index:0; pointer-events:none;
  background:
    radial-gradient(900px 520px at 8% -8%, rgba(242,169,0,0.07), transparent 62%),
    radial-gradient(760px 480px at 100% 108%, rgba(91,157,255,0.05), transparent 60%);
}
[data-theme="light"] .bg-grid {
  background:
    radial-gradient(900px 520px at 6% -10%, rgba(196,125,0,0.06), transparent 60%),
    radial-gradient(760px 480px at 100% 110%, rgba(37,99,235,0.05), transparent 58%);
}

/* ── 侧边栏 ──────────────────────────────────────────────── */
.sidebar {
  width:236px; flex-shrink:0;
  background:var(--qt-bg-card); border-right:1px solid var(--qt-line);
  display:flex; flex-direction:column; z-index:10;
  transition:background .25s;
}
.logo { display:flex;align-items:center;gap:11px;padding:18px 18px 16px; }
.logo-icon {
  width:34px;height:34px;border-radius:var(--qt-radius-md);
  display:grid;place-items:center;flex-shrink:0;
  background:var(--qt-accent-bg);border:1px solid var(--qt-accent-border-soft);
  color:var(--qt-accent);
}
.logo-icon svg { width:20px;height:20px;fill:none;stroke:currentColor;stroke-width:1.6;stroke-linejoin:round;stroke-linecap:round; }
.logo-text { display:flex;flex-direction:column;line-height:1;gap:3px; }
.logo-title { font-family:var(--font-ttl);font-size:19px;color:var(--qt-text-1);letter-spacing:2.5px; }
.logo-sub   { font-family:var(--font-num);font-size:9px;color:var(--qt-text-3);letter-spacing:3.4px; }

/* 模式切换：分段控件 */
.mode-switcher {
  display:flex; gap:3px; margin:0 14px 12px; padding:3px;
  background:var(--qt-surface); border-radius:var(--qt-radius-md);
  border:1px solid var(--qt-line-soft);
}
.mode-btn {
  flex:1; display:flex; align-items:center; justify-content:center; gap:7px;
  padding:6px 0; border-radius:calc(var(--qt-radius-md) - 3px); border:none;
  background:transparent; color:var(--qt-text-3);
  font-family:var(--font-ui); font-size:12.5px; font-weight:500; cursor:pointer;
  transition:background .18s, color .18s;
}
.mode-btn:hover { color:var(--qt-text-1); }
.mode-btn.active { background:var(--qt-bg-card); color:var(--qt-text-1); box-shadow:var(--qt-shadow-1); }
.mode-dot { width:6px;height:6px;border-radius:50%;flex-shrink:0; }
.mode-dot.sim  { background:var(--qt-info); }
.mode-dot.real { background:var(--qt-down); }
.mode-btn.active .mode-dot.real { box-shadow:0 0 0 3px var(--qt-down-bg); }

.nav-menu { flex:1; padding:4px 10px 12px; overflow-y:auto; }
.nav-group + .nav-group { margin-top:14px; }
.nav-group-label {
  font-family:var(--font-num); font-size:10px; letter-spacing:2.4px;
  color:var(--qt-text-3); opacity:.75; padding:6px 10px 6px;
}
.nav-item {
  display:flex;align-items:center;gap:11px;
  height:38px;padding:0 10px;margin:1px 0;
  position:relative;cursor:pointer;border-radius:var(--qt-radius-sm);
  color:var(--qt-text-2);font-size:13.5px;letter-spacing:.2px;
  transition:background .16s, color .16s;
}
.nav-item:hover { color:var(--qt-text-1); background:var(--qt-hover); }
.nav-item.active { color:var(--qt-accent); background:var(--qt-accent-bg); font-weight:500; }
.nav-item.active::before {
  content:''; position:absolute; left:-10px; top:9px; bottom:9px; width:3px;
  border-radius:0 3px 3px 0; background:var(--qt-accent);
}
.nav-icon { width:18px;height:18px;flex-shrink:0;fill:none;stroke:currentColor;stroke-width:1.65;stroke-linecap:round;stroke-linejoin:round; opacity:.9; }
.nav-item.active .nav-icon { opacity:1; }

.sidebar-footer { padding:12px 16px;border-top:1px solid var(--qt-line-soft);display:flex;align-items:center;gap:8px;font-family:var(--font-num);font-size:11px; }
.ws-dot { width:6px;height:6px;border-radius:50%;flex-shrink:0; }
.ws-dot.live { background:var(--qt-down);box-shadow:0 0 0 3px var(--qt-down-bg);animation:blink 2.4s infinite; }
.ws-dot.dead { background:var(--qt-up); }
.ws-text { color:var(--qt-text-3);letter-spacing:1.2px;font-size:10px; }
.ws-time { color:var(--qt-text-2);opacity:.8;font-size:10.5px; }
.ws-actions { margin-left:auto;display:flex;align-items:center;gap:2px; }
.theme-btn { background:none;border:none;cursor:pointer;color:var(--qt-text-3);padding:6px;border-radius:var(--qt-radius-xs);transition:all .18s;flex-shrink:0;display:grid;place-items:center;min-width:34px;min-height:34px; }
.theme-btn svg { width:16px;height:16px;fill:none;stroke:currentColor;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round; }
.theme-btn svg .slash { stroke: currentColor; opacity:.55; }
.theme-btn:hover { color:var(--qt-accent); background:var(--qt-accent-bg-weak); }

/* ── 主内容 ──────────────────────────────────────────────── */
.main-area { flex:1;overflow-y:auto;display:flex;flex-direction:column;position:relative;z-index:1; }

/* 顶部状态条：模式 + 数据来源 + 分析进度 + 大盘 + 行情源 */
.topbar {
  display:flex;align-items:center;gap:10px;
  padding:10px 36px; min-height:56px;
  border-bottom:1px solid var(--qt-line-soft);
  background:color-mix(in srgb, var(--qt-bg-page) 88%, transparent);
  backdrop-filter:blur(10px);
  position:sticky; top:0; z-index:20; flex-shrink:0;
  transition:background .25s;
}
.mode-badge {
  display:inline-flex;align-items:center;gap:7px;
  font-weight:600;letter-spacing:.4px;font-size:12.5px;
  padding:4px 11px;border-radius:999px;
  background:var(--qt-surface);border:1px solid var(--qt-line-soft);
}
.topbar.sim  .mode-badge { color:var(--qt-info); background:var(--qt-info-bg); border-color:transparent; }
.topbar.real .mode-badge { color:var(--qt-down); background:var(--qt-down-bg); border-color:transparent; }
.mode-hint { color:var(--qt-text-3);letter-spacing:.2px;font-size:11.5px; }

/* 大盘择时状态带：防御=红（停开仓），中性=琥珀（减半仓） */
.regime-strip {
  margin-left:auto;
  display:flex;align-items:center;gap:8px;
  padding:5px 13px;border-radius:999px;font-size:11.5px;cursor:help;
  border:1px solid transparent;
}
.regime-strip.defensive { background:var(--qt-up-bg);border-color:var(--qt-danger-border); }
.regime-strip.neutral   { background:var(--qt-warn-bg);border-color:rgba(245,166,35,.28); }
.rs-dot { width:6px;height:6px;border-radius:50%;flex-shrink:0; }
.regime-strip.defensive .rs-dot { background:var(--qt-up); }
.regime-strip.neutral   .rs-dot { background:var(--qt-warn); }
.rs-text { font-weight:600;letter-spacing:.3px;flex-shrink:0; }
.regime-strip.defensive .rs-text { color:var(--qt-up); }
.regime-strip.neutral   .rs-text { color:var(--qt-warn); }
.rs-detail { color:var(--qt-text-2);font-family:var(--font-num);font-size:10.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0; }
/* 两条状态带同时出现时挨着排 */
.regime-strip + .feed-strip { margin-left:8px; }

/* 行情源限流状态带（仅异常时出现）*/
.feed-strip {
  margin-left:auto;
  display:flex;align-items:center;gap:8px;
  padding:5px 13px;border-radius:999px;
  background:var(--qt-up-bg);
  border:1px solid var(--qt-danger-border);
  cursor:pointer;transition:all .18s;font-size:11.5px;
  min-width:0;max-width:min(46vw, 520px);
}
.feed-strip:hover { border-color:var(--qt-danger-border-strong); }
.fs-icon { color:var(--qt-up);font-size:12px;flex-shrink:0; }
.fs-text { color:var(--qt-up);font-weight:600;letter-spacing:.3px;flex-shrink:0; }
.fs-detail { color:var(--qt-text-2);font-family:var(--font-num);font-size:10.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0; }
/* 分析中和限流同时出现时，两条带子挨着排 */
.analysis-strip + .feed-strip { margin-left:8px; }

/* 分析状态带 */
.analysis-strip {
  margin-left:auto;
  display:flex;align-items:center;gap:9px;
  padding:5px 13px;border-radius:999px;
  background:var(--qt-accent-bg);
  border:1px solid var(--qt-accent-border);
  cursor:pointer;transition:all .18s;
  font-size:11.5px;
}
.analysis-strip:hover { border-color:var(--qt-accent-border-strong); }
.as-pulse { width:6px;height:6px;border-radius:50%;background:var(--qt-accent);flex-shrink:0;animation:pulse 1.4s infinite; }
.as-stage { color:var(--qt-accent);font-weight:600;letter-spacing:.2px; }
.as-count { color:var(--qt-text-1);font-family:var(--font-num);font-size:11px; }
.as-bar { width:64px;height:4px;border-radius:2px;background:var(--qt-surface-2);overflow:hidden;flex-shrink:0; }
.as-fill { height:100%;background:var(--qt-accent);border-radius:2px;transition:width .4s ease; }
.as-current { color:var(--qt-text-3);font-family:var(--font-num);font-size:10.5px; }
.as-eta { color:var(--qt-text-3);font-family:var(--font-num);font-size:10.5px;padding-left:2px; }
@media (max-width:820px) { .as-current, .as-eta { display:none; } }

/* ── 窄屏适配 ─────────────────────────────────────────────
   分两级：≤1000px 收成图标栏（导航仍常驻）；≤640px 变抽屉（把宽度全让给内容）。*/

.nav-toggle { display:none; }        /* 默认隐藏，只在抽屉档出现 */
.nav-scrim { display:none; }

@media (max-width:1000px) {
  .sidebar { width:68px; }
  .logo { justify-content:center; padding:16px 0 12px; gap:0; }
  .logo-text { display:none; }
  .mode-switcher { flex-direction:column; gap:4px; margin:0 10px 10px; padding:3px; }
  .mode-btn { padding:7px 0; }
  .mode-label { display:none; }
  .nav-menu { padding:4px 10px 12px; }
  .nav-group + .nav-group { margin-top:8px; }
  .nav-group-label { display:none; }
  .nav-item { justify-content:center; padding:0; gap:0; height:40px; }
  .nav-item.active::before { left:-10px; }
  /* 标签收起后从右侧飞出，纯 CSS，不用原生 title 打扰宽屏 */
  .nav-label {
    position:absolute; left:100%; top:50%; transform:translateY(-50%);
    margin-left:10px; padding:6px 11px; border-radius:var(--qt-radius-sm); white-space:nowrap;
    background:var(--qt-bg-elev); border:1px solid var(--qt-line); color:var(--qt-text-1);
    font-size:12.5px; box-shadow:var(--qt-shadow-2); pointer-events:none;
    opacity:0; visibility:hidden; transition:opacity .15s; z-index:30;
  }
  .nav-item:hover .nav-label { opacity:1; visibility:visible; }
  .sidebar-footer { flex-direction:column; gap:6px; padding:10px 4px; }
  .ws-text, .ws-time { display:none; }
  .sidebar-progress { padding:6px 4px; }
  .sp-text { display:none; }
  .main-area > :last-child { padding:20px 20px; }
  .topbar { padding:8px 20px; }
}

@media (max-width:640px) {
  /* 抽屉：侧栏脱离文档流，内容拿到整屏宽度 */
  .sidebar {
    position:fixed; top:0; bottom:0; left:0; width:236px; z-index:60;
    transform:translateX(-100%); transition:transform .22s ease;
    box-shadow:var(--qt-shadow-2);
  }
  .nav-open .sidebar { transform:none; }
  /* 抽屉里空间够，把收起的文字放回来 */
  .logo { justify-content:flex-start; padding:18px 18px 14px; gap:11px; }
  .logo-text { display:flex; }
  .mode-switcher { flex-direction:row; gap:3px; margin:0 14px 10px; }
  .mode-label { display:inline; }
  .nav-menu { padding:4px 10px 12px; }
  .nav-group + .nav-group { margin-top:12px; }
  .nav-group-label { display:block; }
  .nav-item { justify-content:flex-start; padding:0 10px; gap:11px; height:40px; }
  .nav-label {
    position:static; transform:none; margin:0; padding:0; border:0;
    background:none; box-shadow:none; opacity:1; visibility:visible;
    color:inherit; font-size:13.5px;
  }
  .nav-item.active::before { left:-10px; }
  .sidebar-footer { flex-direction:row; gap:8px; padding:12px 16px; }
  .ws-text, .ws-time, .sp-text { display:initial; }

  .nav-scrim {
    display:block; position:fixed; inset:0; z-index:55;
    background:rgba(0,0,0,.5); opacity:0; pointer-events:none;
    transition:opacity .22s;
  }
  .nav-open .nav-scrim { opacity:1; pointer-events:auto; }

  .nav-toggle {
    display:inline-flex; align-items:center; justify-content:center;
    min-width:34px; min-height:34px;
    background:none; border:1px solid var(--qt-line);
    border-radius:var(--qt-radius-sm); color:var(--qt-text-2); font-size:15px; line-height:1;
    padding:5px 9px; cursor:pointer; flex-shrink:0; transition:all .2s;
  }
  .nav-toggle:hover { color:var(--qt-accent); border-color:var(--qt-accent-border); }

  .topbar { flex-wrap:wrap; gap:8px; padding:8px 12px; }
  /* 窄屏：两条状态带各占整行，长说明截断（完整内容在 data-tip 里） */
  .regime-strip, .feed-strip, .analysis-strip { width:100%; margin-left:0; min-width:0; }
  .page-header { flex-wrap:wrap; gap:10px; }
  .mode-hint { display:none; }        /* 窄屏放不下，模式徽标已经说明了来源 */
  .main-area > :last-child { padding:14px 12px 76px; }
}

/* 页面内容区 */
.main-area > :last-child { padding:28px 36px 48px;flex:1;overflow-y:auto;max-width:1720px;margin:0 auto;width:100%; }

/* ── 通用组件 ─────────────────────────────────────────────── */
.page-header { display:flex;align-items:flex-end;justify-content:space-between;margin-bottom:26px;gap:16px; }
.page-title  { font-family:var(--font-ttl);font-size:31px;letter-spacing:1.4px;color:var(--qt-accent);line-height:1; }
.page-subtitle { font-size:11.5px;color:var(--qt-text-3);font-family:var(--font-num);letter-spacing:.4px;margin-top:7px; }

.card { background:var(--qt-bg-card);border:1px solid var(--qt-line);border-radius:var(--qt-radius-lg);position:relative;box-shadow:var(--qt-shadow-card);transition:background .25s,border-color .25s; }
.card-header { display:flex;align-items:center;justify-content:space-between;gap:12px;padding:15px 20px;border-bottom:1px solid var(--qt-line-soft);font-family:var(--font-num);font-size:10.5px;letter-spacing:1.6px;color:var(--qt-text-3);text-transform:uppercase; }
.card-body { padding:20px; }

.num     { font-family:var(--font-num); }
.profit  { color:var(--qt-up); }
.loss    { color:var(--qt-down); }
.neutral { color:var(--qt-text-1); }
.amber   { color:var(--qt-accent); }

.btn { display:inline-flex;align-items:center;justify-content:center;gap:6px;height:34px;padding:0 15px;border-radius:var(--qt-radius-sm);font-size:13px;font-family:var(--font-ui);cursor:pointer;border:none;transition:background .18s,border-color .18s,color .18s,transform .12s;font-weight:500;letter-spacing:.2px; }
/* 亮色下 `.btn` 没有自己的底色，会落到浏览器默认按钮色（浅灰），与白卡片几乎同色 */
[data-theme="light"] .btn:not(.btn-primary) { background: var(--qt-surface); }
.btn-primary { background:var(--qt-accent-grad);color:var(--qt-text-on-accent);box-shadow:0 6px 18px -10px var(--qt-accent); }
.btn-primary:hover { filter:brightness(1.06);transform:translateY(-1px); }
.btn-primary:disabled { opacity:.45;cursor:not-allowed;transform:none;box-shadow:none; }
.btn-ghost { background:transparent;border:1px solid var(--qt-line);color:var(--qt-text-2); }
.btn-ghost:hover { border-color:var(--qt-accent-border-strong);color:var(--qt-accent); }
.btn-sm { height:28px;padding:0 11px;font-size:12px; }

.tag { display:inline-flex;align-items:center;padding:2px 8px;border-radius:var(--qt-radius-xs);font-size:10.5px;font-family:var(--font-num);font-weight:500;letter-spacing:.3px;white-space:nowrap; }
.tag-buy      { background:var(--qt-up-bg); color:var(--qt-up);      border:1px solid var(--qt-danger-border); }
.tag-sell     { background:var(--qt-down-bg);  color:var(--qt-down);    border:1px solid var(--qt-ok-border); }
.tag-hold     { background:var(--qt-hold-bg);color:var(--qt-text-2); border:1px solid var(--qt-line); }
.tag-pass     { background:var(--qt-down-bg);  color:var(--qt-down);    border:1px solid var(--qt-ok-border); }
.tag-block    { background:var(--qt-warn-bg);  color:var(--qt-warn);    border:1px solid rgba(245,166,35,.26); }
.tag-filled   { background:var(--qt-down-bg);  color:var(--qt-down);    border:1px solid var(--qt-ok-border); }
.tag-rejected { background:var(--qt-up-bg); color:var(--qt-up);      border:1px solid var(--qt-danger-border); }
.tag-pending  { background:var(--qt-warn-bg);  color:var(--qt-warn);    border:1px solid rgba(245,166,35,.26); }

[data-tip] { position:relative;cursor:default; }
[data-tip]::after { content:attr(data-tip);position:absolute;bottom:calc(100% + 9px);left:50%;transform:translateX(-50%);background:var(--qt-bg-elev);border:1px solid var(--qt-line);color:var(--qt-text-1);font-size:11px;font-family:var(--font-num);white-space:nowrap;padding:6px 11px;border-radius:var(--qt-radius-sm);pointer-events:none;opacity:0;transition:opacity .2s;z-index:9999;letter-spacing:.2px;box-shadow:var(--qt-shadow-2); }
[data-tip]:hover::after { opacity:1; }

.data-table { width:100%;border-collapse:collapse; }
.data-table th { font-family:var(--font-num);font-size:10px;letter-spacing:1.6px;color:var(--qt-text-3);text-transform:uppercase;text-align:left;padding:11px 16px;border-bottom:1px solid var(--qt-line);font-weight:400; }
.data-table td { padding:12px 16px;font-size:13px;border-bottom:1px solid var(--qt-line-soft); }
.data-table tr:last-child td { border-bottom:none; }
.data-table tbody tr { transition:background .14s; }
.data-table tbody tr:hover td { background:var(--qt-surface-weak); }

.grid-2 { display:grid;grid-template-columns:1fr 1fr;gap:16px; }
.grid-3 { display:grid;grid-template-columns:1fr 1fr 1fr;gap:16px; }
.grid-4 { display:grid;grid-template-columns:repeat(4,1fr);gap:16px; }

/* 窄屏收拢列数。Dashboard 用内联 style 覆盖过 gridTemplateColumns，
   所以这里必须 !important 才压得住，否则手机上仍是 5 列、横向溢出 */
@media (max-width:1000px) {
  .grid-3, .grid-4 { grid-template-columns:repeat(2,1fr) !important; }
}
/* 640 / 900 / 1280 三档：数字就是阈值宽度，新增列按同一体系起名 */
/* 平板上先收一层：估值/量比这类"详情里也看得到"的列让位，免得卡片内横向拖 */
@media (max-width:900px) {
  .hide-md { display:none !important; }
}
/* 640 / 900 / 1280 三档：数字就是阈值宽度，新增列按同一体系起名 */
/* 笔记本一档（≤1280）：/screening、/signals 这类十列以上的宽表先收次要列，
   否则 1024–1280 要在卡片里横向拖（实测 852px 表塞进 694px 容器） */
@media (max-width:1280px) {
  .hide-lg { display:none !important; }
}
/* 640 / 900 / 1280 三档：数字就是阈值宽度，新增列按同一体系起名。
   ≤640 只有 hide-sm（hide-xs 是历史命名，已合并进 hide-sm，没有单独的 480 档） */
@media (max-width:640px) {
  .grid-2, .grid-3, .grid-4 { grid-template-columns:1fr !important; gap:12px; }
  /* 手机上只留能一眼看懂的列，其余在详情里看；避免每行都要横向拖 */
  .hide-sm { display:none !important; }
  /* 只有手机才收的列（平板上保留） */
  /* 列变少后别再按桌面内边距撑宽，否则 4 列也放不进 324px */
  .data-table th, .data-table td { padding:6px 8px; }
  /* 状态条上的长说明在手机上截断，完整内容看悬停/详情 */
  .rs-detail, .fs-detail { max-width:46vw; }
}
/* 表格在窄屏放不下，让它自己横向滚，而不是把整页撑宽。
   注意：别给 <table> 设 display:block —— 那会让列宽计算失效（代码列会被撑到半屏）。 */
@media (max-width:1000px) {
  .table-wrap { overflow-x:auto; }
  .data-table { white-space:nowrap; }
}

/* 页头：标题 + 一排操作按钮，窄屏必须换行，否则会把整页顶宽 */
@media (max-width:1000px) {
  .page-header { flex-wrap:wrap; gap:12px; align-items:center; }
  .page-header > div:last-child { flex-wrap:wrap; }
}
@media (max-width:640px) {
  .page-title { font-size:24px; }
  .page-header { margin-bottom:16px; }
  .btn { padding:7px 12px; font-size:12px; }
  /* 20px 的内边距在 375px 屏上要吃掉 40px，图表和表格都被挤没 */
  .card-body { padding:12px; }
  .card-header { padding:12px 14px; }
}

/* 通用表单（各页面共享） */
.cfg-group { margin-bottom:12px; }
.cfg-label { display:block;font-size:11px;font-family:var(--font-num);letter-spacing:1.5px;color:var(--qt-text-2);text-transform:uppercase;margin-bottom:6px;cursor:default; }
.cfg-input { width:100%;background:var(--qt-bg-page);border:1px solid var(--qt-line);border-radius:6px;padding:9px 12px;color:var(--qt-text-1);font-family:var(--font-num);font-size:13px;outline:none;transition:border-color .2s; }
.cfg-input:focus { border-color:var(--qt-accent); }
.risk-row { display:flex;align-items:center;gap:8px; }
.risk-row .cfg-input { flex:1; }
.unit { font-family:var(--font-num);font-size:13px;color:var(--qt-accent);flex-shrink:0; }

.fade-enter-active,.fade-leave-active { transition:opacity .18s ease; }
.fade-enter-from,.fade-leave-to { opacity:0; }

.empty-state { padding:52px 24px;text-align:center;color:var(--qt-text-3);font-family:var(--font-num);font-size:12px;letter-spacing:1px; }
.empty-state .empty-icon { font-size:30px;margin-bottom:12px;opacity:.3; }
.empty-state .empty-title { margin:0 0 6px;color:var(--qt-text-1);font-size:14px;letter-spacing:1px; }
.empty-state .empty-hint { margin:0 0 16px;font-family:var(--font-ui);font-size:12px;letter-spacing:0;line-height:1.65;color:var(--qt-text-3); }
.empty-state .btn { display:inline-flex;margin:0 auto; }

::-webkit-scrollbar { width:6px;height:6px; }
::-webkit-scrollbar-track { background:transparent; }
::-webkit-scrollbar-thumb { background:var(--qt-surface-3);border-radius:3px; }
::-webkit-scrollbar-thumb:hover { background:var(--qt-accent-border); }

/* 侧边栏进度 */
.sidebar-progress {
  margin:0 12px 8px;padding:9px 11px;
  background:var(--qt-accent-bg);border:1px solid var(--qt-accent-border-soft);
  border-radius:var(--qt-radius-sm);cursor:pointer;
}
.sp-bar { height:3px;background:var(--qt-surface-2);border-radius:2px;overflow:hidden;margin-bottom:5px; }
.sp-fill { height:100%;background:var(--qt-accent);transition:width .5s ease;border-radius:2px; }
.sp-text { font-size:10px;color:var(--qt-accent);font-family:var(--font-num);letter-spacing:.3px; }

@keyframes pulse { 0%,100%{opacity:1} 50%{opacity:.5} }
@keyframes blink { 0%,100%{opacity:1} 50%{opacity:.4} }

/* ════════════════════════════════════════════════════════════
   设计 v3（2026-11-02）：墨蓝工作台。这一层压在旧样式之后，
   只改「骨架 + 通用件」的观感，不改任何选择器的语义，
   所以每个页面不用动也能整体换成新风格。
   ════════════════════════════════════════════════════════════ */

/* 背景：一层很淡的品牌光，暗色下只剩一点点 */
.bg-grid {
  background:
    radial-gradient(1200px 620px at 6% -12%, var(--qt-accent-bg), transparent 62%),
    radial-gradient(900px 520px at 102% 112%, rgba(34, 195, 221, .06), transparent 60%);
}

/* 侧栏：更宽一点，底色和页面分开，靠一条细线切 */
.sidebar {
  width: 248px;
  background: var(--qt-bg-card);
  border-right: 1px solid var(--qt-line);
  padding: 6px 0 0;
}
.logo { padding: 20px 20px 18px; gap: 12px; }
.logo-icon {
  width: 38px; height: 38px; border: none; color: #fff;
  background: var(--qt-brand-grad);
  box-shadow: 0 8px 20px -10px var(--qt-accent);
}
.logo-icon svg { width: 21px; height: 21px; stroke-width: 1.7; }
.logo-title { font-family: var(--qt-font-ui); font-size: 16px; font-weight: 650; letter-spacing: .16em; }
.logo-sub { font-size: 9px; letter-spacing: .34em; color: var(--qt-text-3); }

/* 模式切换：嵌入式分段，选中是「白胶囊」而不是描边 */
.mode-switcher {
  margin: 0 16px 14px; padding: 3px; gap: 2px;
  background: var(--qt-bg-sunken); border: 1px solid var(--qt-line-soft);
  border-radius: 11px;
}
.mode-btn { padding: 7px 0; border-radius: 9px; font-size: 12px; letter-spacing: .04em; }
.mode-btn.active {
  background: var(--qt-bg-card); color: var(--qt-text-1);
  box-shadow: 0 1px 2px rgba(13,18,32,.08), 0 0 0 1px var(--qt-line);
}
[data-theme="dark"] .mode-btn.active { background: var(--qt-bg-elev); }

/* 导航 */
.nav-menu { padding: 2px 12px 14px; }
.nav-group + .nav-group { margin-top: 18px; }
.nav-group-label {
  font-family: var(--qt-font-ui); font-size: 10px; font-weight: 600;
  letter-spacing: .16em; opacity: .62; padding: 6px 10px 8px;
}
.nav-item {
  height: 40px; gap: 11px; padding: 0 11px; border-radius: 11px;
  font-size: 13px; color: var(--qt-text-2);
}
.nav-item:hover { background: var(--qt-hover); color: var(--qt-text-1); }
.nav-item.active {
  color: var(--qt-accent); background: var(--qt-accent-bg-strong);
  font-weight: 600;
}
.nav-item.active::before {
  left: -12px; width: 3px; top: 10px; bottom: 10px;
  border-radius: 0 3px 3px 0; background: var(--qt-accent);
}
.nav-icon { width: 17px; height: 17px; stroke-width: 1.7; }
.sidebar-footer { border-top: 1px solid var(--qt-line-soft); padding: 12px 18px; }

/* 顶栏：更扁、更安静 */
.topbar {
  min-height: 58px; padding: 9px 32px; gap: 10px;
  border-bottom: 1px solid var(--qt-line);
  background: color-mix(in srgb, var(--qt-bg-page) 82%, transparent);
  backdrop-filter: blur(14px) saturate(1.15);
}
.mode-badge {
  padding: 5px 12px; border-radius: 9px; font-size: 12px; font-weight: 600;
  letter-spacing: .02em; background: var(--qt-surface); border: 1px solid var(--qt-line);
}
.topbar.sim .mode-badge { background: var(--qt-info-bg); color: var(--qt-info); border-color: transparent; }
.topbar.real .mode-badge { background: var(--qt-down-bg); color: var(--qt-down); border-color: transparent; }
.mode-hint { font-size: 11.5px; letter-spacing: .01em; }

/* 内容区：留白加大，页宽收一点，读起来不散 */
.main-area > :last-child { padding: 30px 40px 56px; max-width: 1640px; }

/* 页头：标题不再用窄体大字号，改成「中文字标 + 英文小标」的双层结构 */
.page-header { align-items: center; margin-bottom: 24px; }
.page-title {
  font-family: var(--qt-font-ui); font-size: 22px; font-weight: 650;
  letter-spacing: 0; color: var(--qt-text-1); line-height: 1.15;
  display: flex; align-items: baseline; gap: 10px;
}
.page-kicker {
  font-size: 10px; font-weight: 600; letter-spacing: .18em;
  text-transform: uppercase; color: var(--qt-text-3); opacity: .8;
}
.page-subtitle {
  font-size: 12px; letter-spacing: .01em; margin-top: 6px;
  color: var(--qt-text-3); font-family: var(--qt-font-ui);
}

/* 卡片：描边压细、圆角加大、阴影只留一层极淡的 */
.card {
  background: var(--qt-bg-card);
  border: 1px solid var(--qt-line);
  border-radius: 18px;
  box-shadow: var(--qt-shadow-card);
}
.card-header {
  padding: 15px 20px; font-family: var(--qt-font-ui); font-size: 12px;
  font-weight: 600; letter-spacing: .02em; text-transform: none;
  color: var(--qt-text-2); border-bottom: 1px solid var(--qt-line-soft);
}
.card-body { padding: 20px; }

/* 按钮：更小一点的字、更方的圆角；主按钮用品牌渐变 */
.btn { height: 34px; padding: 0 14px; border-radius: 10px; font-size: 12.5px; font-weight: 550; letter-spacing: .01em; }
.btn-primary { background: var(--qt-accent-grad); box-shadow: 0 10px 22px -14px var(--qt-accent); }
.btn-primary:hover { filter: brightness(1.05); transform: translateY(-1px); }
.btn-ghost { background: var(--qt-bg-card); border: 1px solid var(--qt-line); color: var(--qt-text-2); }
.btn-ghost:hover { border-color: var(--qt-accent-border-strong); color: var(--qt-accent); background: var(--qt-accent-bg-weak); }
.btn-sm { height: 28px; border-radius: 8px; }

/* 表格：表头小号大写、行高一点、悬停用品牌色很淡的一层 */
.data-table th {
  font-family: var(--qt-font-ui); font-size: 10.5px; font-weight: 600;
  letter-spacing: .1em; color: var(--qt-text-3); padding: 12px 16px;
  border-bottom: 1px solid var(--qt-line);
}
.data-table td { padding: 13px 16px; font-size: 13px; border-bottom: 1px solid var(--qt-line-soft); }
.data-table tbody tr:hover td { background: var(--qt-accent-bg-weak); }
.data-table .num, .num { letter-spacing: -.01em; }

/* 标签：从等宽小字改成紧凑胶囊 */
.tag {
  border-radius: 7px; padding: 2.5px 8px; font-size: 10.5px;
  font-family: var(--qt-font-ui); font-weight: 600; letter-spacing: .02em;
}

/* 网格间距跟着加大 */
.grid-2, .grid-3, .grid-4 { gap: 18px; }

/* 空状态：图标放进一枚淡色圆章里，比一个孤零零的字符更像设计过的 */
.empty-state { padding: 52px 24px; text-align: center; color: var(--qt-text-3); font-size: 12.5px; letter-spacing: 0; }
.empty-state .empty-icon {
  width: 44px; height: 44px; margin: 0 auto 14px;
  display: grid; place-items: center;
  border-radius: 14px; color: var(--qt-text-3);
  background: var(--qt-surface); border: 1px solid var(--qt-line);
  opacity: 1; font-size: 17px; line-height: 1;
}
.empty-state .empty-icon svg {
  width: 21px; height: 21px; fill: none; stroke: currentColor;
  stroke-width: 1.6; stroke-linecap: round; stroke-linejoin: round; opacity: .85;
}
.empty-state .empty-title { margin: 0 0 6px; color: var(--qt-text-1); font-size: 13.5px; font-weight: 600; letter-spacing: 0; }
.empty-state .empty-hint { margin: 0 auto; max-width: 380px; font-size: 12px; line-height: 1.7; color: var(--qt-text-3); }
/* 大号数字用 UI 字体 + tabular-nums：比等宽字体更干净，列也对得齐 */
.stat-value,
.summary-item strong,
.metric-value {
  font-family: var(--qt-font-ui) !important;
  font-variant-numeric: tabular-nums;
  font-weight: 650;
  letter-spacing: -.02em;
}

/* 滚动条更细更淡 */
::-webkit-scrollbar { width: 8px; height: 8px; }
::-webkit-scrollbar-thumb { background: var(--qt-surface-3); border-radius: 8px; }
::-webkit-scrollbar-thumb:hover { background: var(--qt-accent-border); }

@media (max-width: 640px) {
  .page-title { font-size: 19px; }
  .page-kicker { display: none; }
  .main-area > :last-child { padding: 18px 14px 80px; }
  .card-header { font-size: 11.5px; }

  /* 状态带（大盘防御 / 行情源熔断 / 分析进度）在窄屏要独占整行：
     上面的 v3 覆盖块把 width 改回了收缩宽度，这里用更高特异性压回来，
     否则 nowrap 的明细会把 390px 的顶栏撑到 560px。 */
  .topbar .regime-strip,
  .topbar .feed-strip,
  .topbar .analysis-strip { flex: 1 1 100%; width: auto; max-width: 100%; margin-left: 0; overflow: hidden; }
  .topbar .rs-detail,
  .topbar .fs-detail,
  .topbar .as-current { flex: 1 1 auto; min-width: 0; }
  /* 顶栏在手机上还留着桌面的 32px 内边距，等于白丢 40px 宽度 */
  .topbar { padding: 8px 14px; gap: 8px; }
}

/* 平板（641–1024px）顶栏也会挤：状态带内容是 nowrap，768px 时 regime-strip
   右缘能到 789px。这里允许换行并让状态带可收缩，明细用省略号收尾。 */
@media (max-width: 1024px) {
  .topbar { flex-wrap: wrap; row-gap: 8px; }
  .topbar .regime-strip,
  .topbar .feed-strip,
  .topbar .analysis-strip { max-width: 100%; min-width: 0; overflow: hidden; }
  .topbar .rs-detail,
  .topbar .fs-detail,
  .topbar .as-current { flex: 1 1 auto; min-width: 0; }
}

/* 侧栏两档响应式：v3 覆盖层写在所有媒体查询之后且不带断点，
   `.sidebar{width:248px}` 会盖掉 ≤1000 的 68px 图标栏与 ≤640 的 236px 抽屉。
   这里在更后面按同样的两档重新声明，只覆盖宽度/留白，不新增交互。 */
@media (min-width: 641px) and (max-width: 1000px) {
  .sidebar { width: 68px; }
  .sidebar .logo { justify-content: center; padding: 16px 0 12px; gap: 0; }
  .sidebar .logo-text { display: none; }
  .sidebar .mode-switcher { flex-direction: column; gap: 4px; margin: 0 10px 10px; padding: 3px; }
  .sidebar .mode-label { display: none; }
  .sidebar .nav-menu { padding: 4px 10px 12px; }
  .sidebar .nav-group-label { display: none; }
  .sidebar .nav-item { justify-content: center; padding: 0; gap: 0; height: 40px; }
  .sidebar .sidebar-footer { flex-direction: column; gap: 6px; padding: 10px 4px; }
  .sidebar .ws-text, .sidebar .ws-time, .sidebar .sp-text { display: none; }
  .main-area > :last-child { padding: 20px 20px 56px; }
  .topbar { padding: 8px 16px; }
}

@media (max-width: 640px) {
  /* 抽屉宽度：v3 的 248px 会盖掉原来的 236px */
  .sidebar { width: 236px; }
}

/* v3 覆盖块在第 928 行，源序晚于 640px 媒体查询，同特异性把手机端单元格
   内边距压回 13px 16px —— 全站表格因此在 390px 下各多出 16px。用更晚的
   源序把它修正回来。 */
@media (max-width: 640px) {
  .data-table th, .data-table td { padding: 6px 8px; }
  /* 错误态里的「重试」：btn-sm 是 28px，手机上要给到 34px 才够点 */
  .state-error .btn-sm { height: 34px; padding: 0 14px; }
}
</style>
