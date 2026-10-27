<template>
  <div class="terminal-root" :class="{ 'nav-open': navOpen }">
    <div class="bg-grid"></div>

    <!-- 抽屉遮罩：仅窄屏出现 -->
    <div class="nav-scrim" @click="navOpen = false"></div>

    <aside class="sidebar">
      <div class="logo">
        <span class="logo-icon">◈</span>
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
        <router-link v-for="item in navItems" :key="item.path"
          :to="item.path" class="nav-item" :class="{ active: $route.path === item.path }"
          @click="navOpen = false">
          <span class="nav-icon">{{ item.icon }}</span>
          <span class="nav-label">{{ item.label }}</span>
          <span class="nav-active-bar"></span>
        </router-link>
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
        <button class="theme-btn" @click="toggleNotify"
                :title="notifyEnabled ? '分析完成桌面通知：开' : '分析完成桌面通知：关'">
          {{ notifyEnabled ? '🔔' : '🔕' }}
        </button>
        <button class="theme-btn" @click="theme.toggle()" :title="theme.isDark ? '切换亮色' : '切换暗色'">
          {{ theme.isDark ? '☀' : '☾' }}
        </button>
      </div>
    </aside>

    <main class="main-area">
      <!-- 全局模式标头 -->
      <div class="mode-banner" :class="modeStore.mode">
        <!-- 抽屉开关：仅窄屏出现 -->
        <button class="nav-toggle" :aria-expanded="navOpen ? 'true' : 'false'"
          aria-label="导航菜单" @click="navOpen = !navOpen">☰</button>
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
            {{ feedBlocked.length }} 个接口熔断 · 最快 {{ feedRetry }}s 后重试
            <template v-if="feedAltCount"> · {{ feedAltCount }} 类数据走备源</template>
          </span>
        </div>
      </div>

      <router-view v-slot="{ Component }">
        <transition name="fade" mode="out-in">
          <component :is="Component" />
        </transition>
      </router-view>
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

const navItems = [
  { path: '/',          icon: '◎', label: '总览' },
  { path: '/positions', icon: '▣', label: '持仓' },
  { path: '/quote',     icon: '◪', label: '行情' },
  { path: '/signals',   icon: '◉', label: '信号' },
  { path: '/orders',    icon: '◳', label: '订单' },
  { path: '/screening', icon: '◈', label: '选股' },
  { path: '/trade',     icon: '◆', label: '交易' },
  { path: '/stats',     icon: '◧', label: '统计' },
  { path: '/backtest',  icon: '◱', label: '回测' },
  { path: '/strategy',  icon: '⚙', label: '策略' },
  { path: '/logs',      icon: '≣', label: '日志' },
  { path: '/scheduler', icon: '◷', label: '任务' },
  { path: '/settings',  icon: '◐', label: '配置' },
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
  store.fetch()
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
      store.fetch()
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
:root, [data-theme="dark"] {
  --bg:       #070b14; --bg2: #0d1424; --bg3: #121a2e; --bg-card: #0d1424;
  --border:   rgba(240,165,0,0.15);
  --amber:    #f0a500; --amber-dim: #a06e00;
  --green:    #00e5a0; --red: #ff3d6e;
  --text:     #c8d4e8; --text-dim: #5a6a84;
  --shadow:   0 4px 24px rgba(0,0,0,0.4);
  --font-num: 'DM Mono', monospace;
  --font-ui:  'Outfit', sans-serif;
  --font-ttl: 'Bebas Neue', sans-serif;
  --radius:   8px;
}
[data-theme="light"] {
  --bg: #f0f2f7; --bg2: #ffffff; --bg3: #e8ecf4; --bg-card: #ffffff;
  --border: rgba(30,60,120,0.12);
  --amber: #c47d00; --amber-dim: #e09000;
  --green: #00935e; --red: #d4003f;
  --text: #1a2340; --text-dim: #6b7a99;
  --shadow: 0 4px 24px rgba(0,0,0,0.08);
}

* { margin:0; padding:0; box-sizing:border-box; }
body { background:var(--bg); color:var(--text); font-family:var(--font-ui); transition:background .25s,color .25s; }
a { text-decoration:none; color:inherit; }

/* dvh 而不是 vh：手机浏览器地址栏收放时 vh 不变，页面会被顶出去一截 */
.terminal-root { display:flex; height:100vh; height:100dvh; overflow:hidden; }
.bg-grid {
  position:fixed; inset:0; z-index:0; pointer-events:none;
  background-image: linear-gradient(rgba(240,165,0,0.025) 1px,transparent 1px),
                    linear-gradient(90deg,rgba(240,165,0,0.025) 1px,transparent 1px);
  background-size:40px 40px;
}
[data-theme="light"] .bg-grid {
  /* 亮色下 0.04 的蓝线在白底上像方格纸，压到 0.02 并换成中性灰 */
  background-image: linear-gradient(rgba(15,23,42,0.022) 1px,transparent 1px),
                    linear-gradient(90deg,rgba(15,23,42,0.022) 1px,transparent 1px);
}

/* ── 侧边栏 ──────────────────────────────────────────────── */
.sidebar {
  width:200px; flex-shrink:0;
  background:var(--bg2); border-right:1px solid var(--border);
  display:flex; flex-direction:column; z-index:10;
  transition:background .25s;
}
.logo { display:flex;align-items:center;gap:10px;padding:20px 20px 16px;border-bottom:1px solid var(--border); }
.logo-icon { font-size:22px;color:var(--amber);animation:pulse 2s ease-in-out infinite; }
.logo-text { display:flex;flex-direction:column;line-height:1; }
.logo-title { font-family:var(--font-ttl);font-size:18px;color:var(--amber);letter-spacing:3px; }
.logo-sub   { font-family:var(--font-num);font-size:9px;color:var(--text-dim);letter-spacing:4px;margin-top:2px; }

/* 模式切换 */
.mode-switcher {
  display:flex; gap:4px; padding:10px 12px;
  border-bottom:1px solid var(--border);
}
.mode-btn {
  flex:1; display:flex; align-items:center; justify-content:center; gap:6px;
  padding:7px 0; border-radius:6px; border:none;
  background:transparent; color:var(--text-dim);
  font-family:var(--font-ui); font-size:13px; cursor:pointer;
  transition:all .2s;
}
.mode-btn:hover { color:var(--text); }
.mode-btn.active { background:var(--bg3); color:var(--text); font-weight:600; }
.mode-dot { width:7px;height:7px;border-radius:50%;flex-shrink:0; }
.mode-dot.sim  { background:#4d9fff; }
.mode-dot.real { background:var(--green); }
.mode-btn.active .mode-dot.sim  { box-shadow:0 0 6px #4d9fff; }
.mode-btn.active .mode-dot.real { box-shadow:0 0 6px var(--green); animation:blink 2s infinite; }

.nav-menu { flex:1; padding:8px 0; overflow-y:auto; }
.nav-item {
  display:flex;align-items:center;gap:12px;padding:11px 20px;
  position:relative;cursor:pointer;transition:all .2s;
  color:var(--text-dim);font-size:14px;letter-spacing:.5px;
}
.nav-item:hover { color:var(--text);background:rgba(240,165,0,0.05); }
.nav-item.active { color:var(--amber);background:rgba(240,165,0,0.08); }
.nav-active-bar { position:absolute;right:0;top:6px;bottom:6px;width:3px;border-radius:2px;background:transparent;transition:background .2s; }
.nav-item.active .nav-active-bar { background:var(--amber); }
.nav-icon { font-size:16px;width:20px;text-align:center; }

.sidebar-footer { padding:12px 16px;border-top:1px solid var(--border);display:flex;align-items:center;gap:8px;font-family:var(--font-num);font-size:11px; }
.ws-dot { width:7px;height:7px;border-radius:50%;flex-shrink:0; }
.ws-dot.live { background:var(--green);box-shadow:0 0 6px var(--green);animation:blink 2s infinite; }
.ws-dot.dead { background:var(--red); }
.ws-text { color:var(--text-dim);letter-spacing:1px; }
.ws-time { margin-left:auto;color:var(--amber);opacity:.7; }
.theme-btn { background:none;border:none;cursor:pointer;color:var(--text-dim);font-size:14px;padding:2px 4px;border-radius:4px;transition:all .2s;flex-shrink:0; }
.theme-btn:hover { color:var(--amber); }

/* ── 主内容 ──────────────────────────────────────────────── */
.main-area { flex:1;overflow-y:auto;display:flex;flex-direction:column;position:relative;z-index:1; }

/* 模式 Banner */
.mode-banner {
  display:flex;align-items:center;gap:12px;
  padding:8px 32px;
  border-bottom:1px solid var(--border);
  font-size:12px;font-family:var(--font-num);
  background:var(--bg2);
  transition:background .25s;
  flex-shrink:0;
}
.mode-banner.sim  { border-bottom-color:rgba(77,159,255,0.2); }
.mode-banner.real { border-bottom-color:rgba(0,229,160,0.2); }
.mode-badge { display:flex;align-items:center;gap:6px;font-weight:600;letter-spacing:1px; }
.mode-banner.sim  .mode-badge { color:#4d9fff; }
.mode-banner.real .mode-badge { color:var(--green); }
.mode-hint { color:var(--text-dim);letter-spacing:.5px; }

/* 大盘择时状态带：防御=红（停开仓），中性=琥珀（减半仓） */
.regime-strip {
  margin-left:auto;
  display:flex;align-items:center;gap:8px;
  padding:4px 14px;border-radius:20px;font-size:11px;cursor:help;
}
.regime-strip.defensive { background:rgba(255,61,110,0.08);border:1px solid rgba(255,61,110,0.32); }
.regime-strip.neutral   { background:rgba(240,165,0,0.08);border:1px solid rgba(240,165,0,0.3); }
.rs-dot { width:7px;height:7px;border-radius:50%;flex-shrink:0; }
.regime-strip.defensive .rs-dot { background:var(--red); }
.regime-strip.neutral   .rs-dot { background:var(--amber); }
.rs-text { font-weight:600;letter-spacing:.5px;flex-shrink:0; }
.regime-strip.defensive .rs-text { color:var(--red); }
.regime-strip.neutral   .rs-text { color:var(--amber); }
.rs-detail { color:var(--text-dim);font-family:var(--font-num);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0; }
/* 两条状态带同时出现时挨着排 */
.regime-strip + .feed-strip { margin-left:10px; }

/* 行情源限流状态带（仅异常时出现，所以用红色而非琥珀色，和分析中区分开）*/
.feed-strip {
  margin-left:auto;
  display:flex;align-items:center;gap:8px;
  padding:4px 14px;border-radius:20px;
  background:rgba(255,61,110,0.08);
  border:1px solid rgba(255,61,110,0.32);
  cursor:pointer;transition:all .18s;font-size:11px;
}
.feed-strip:hover { background:rgba(255,61,110,0.15);border-color:var(--red); }
.fs-icon { color:var(--red);font-size:12px;flex-shrink:0; }
.fs-text { color:var(--red);font-weight:600;letter-spacing:.5px;flex-shrink:0; }
.fs-detail { color:var(--text-dim);font-family:var(--font-num);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0; }
/* 分析中和限流同时出现时，两条带子挨着排 */
.analysis-strip + .feed-strip { margin-left:10px; }

/* 分析状态带 */
.analysis-strip {
  margin-left:auto;
  display:flex;align-items:center;gap:10px;
  padding:4px 14px;border-radius:20px;
  background:rgba(240,165,0,0.08);
  border:1px solid rgba(240,165,0,0.3);
  cursor:pointer;transition:all .18s;
  font-size:11px;
}
.analysis-strip:hover { background:rgba(240,165,0,0.14);border-color:var(--amber); }
.as-pulse { width:7px;height:7px;border-radius:50%;background:var(--amber);flex-shrink:0;animation:pulse 1.2s infinite; }
.as-stage { color:var(--amber);font-weight:600;letter-spacing:.5px; }
.as-count { color:var(--text);font-family:var(--font-num); }
.as-bar { width:70px;height:4px;border-radius:2px;background:rgba(255,255,255,0.1);overflow:hidden;flex-shrink:0; }
.as-fill { height:100%;background:var(--amber);border-radius:2px;transition:width .4s ease; }
.as-current { color:var(--text-dim);font-family:var(--font-num); }
.as-eta { color:var(--text-dim);font-family:var(--font-num);padding-left:2px; }
@media (max-width:820px) { .as-current, .as-eta { display:none; } }

/* ── 窄屏适配 ─────────────────────────────────────────────
   侧栏原来固定 200px，375px 屏幕下 main 只剩 175px、卡片 109px，整个应用没法用。
   分两级：≤1000px 收成图标栏（导航仍常驻）；≤640px 变抽屉（把宽度全让给内容）。*/

.nav-toggle { display:none; }        /* 默认隐藏，只在抽屉档出现 */
.nav-scrim { display:none; }

@media (max-width:1000px) {
  .sidebar { width:56px; }
  .logo { justify-content:center; padding:16px 0; gap:0; }
  .logo-text { display:none; }
  .mode-switcher { flex-direction:column; gap:6px; padding:8px 6px; }
  .mode-btn { padding:6px 0; }
  .mode-label { display:none; }
  .nav-item { justify-content:center; padding:12px 0; gap:0; }
  .nav-icon { width:auto; font-size:17px; }
  /* 标签收起后从右侧飞出，纯 CSS，不用原生 title 打扰宽屏 */
  .nav-label {
    position:absolute; left:100%; top:50%; transform:translateY(-50%);
    margin-left:8px; padding:5px 10px; border-radius:6px; white-space:nowrap;
    background:var(--bg3); border:1px solid var(--border); color:var(--text);
    font-size:13px; box-shadow:var(--shadow); pointer-events:none;
    opacity:0; visibility:hidden; transition:opacity .15s; z-index:30;
  }
  .nav-item:hover .nav-label { opacity:1; visibility:visible; }
  .sidebar-footer { flex-direction:column; gap:6px; padding:10px 4px; }
  .ws-text, .ws-time { display:none; }
  .sidebar-progress { padding:6px 4px; }
  .sp-text { display:none; }
  .main-area > :last-child { padding:16px; }
  .mode-banner { padding:8px 16px; }
}

@media (max-width:640px) {
  /* 抽屉：侧栏脱离文档流，内容拿到整屏宽度 */
  .sidebar {
    position:fixed; top:0; bottom:0; left:0; width:190px; z-index:60;
    transform:translateX(-100%); transition:transform .22s ease;
    box-shadow:6px 0 24px rgba(0,0,0,.4);
  }
  .nav-open .sidebar { transform:none; }
  /* 抽屉里空间够，把收起的文字放回来 */
  .logo { justify-content:flex-start; padding:18px 16px; gap:10px; }
  .logo-text { display:flex; }
  .mode-switcher { flex-direction:row; gap:4px; padding:10px 12px; }
  .mode-label { display:inline; }
  .nav-item { justify-content:flex-start; padding:12px 18px; gap:12px; }
  .nav-icon { width:20px; }
  .nav-label {
    position:static; transform:none; margin:0; padding:0; border:0;
    background:none; box-shadow:none; opacity:1; visibility:visible;
    color:inherit; font-size:14px;
  }
  .sidebar-footer { flex-direction:row; gap:8px; padding:12px 16px; }
  .ws-text, .ws-time, .sp-text { display:initial; }

  .nav-scrim {
    display:block; position:fixed; inset:0; z-index:55;
    background:rgba(0,0,0,.5); opacity:0; pointer-events:none;
    transition:opacity .22s;
  }
  .nav-open .nav-scrim { opacity:1; pointer-events:auto; }

  .nav-toggle {
    display:block; background:none; border:1px solid var(--border);
    border-radius:6px; color:var(--text-dim); font-size:15px; line-height:1;
    padding:5px 9px; cursor:pointer; flex-shrink:0; transition:all .2s;
  }
  .nav-toggle:hover { color:var(--amber); border-color:var(--amber); }

  .mode-banner { flex-wrap:wrap; gap:8px; padding:8px 12px; }
  /* 窄屏：两条状态带各占整行，长说明截断（完整内容在 data-tip 里） */
  .regime-strip, .feed-strip, .analysis-strip { width:100%; margin-left:0; min-width:0; }
  .page-header { flex-wrap:wrap; gap:10px; }
  .mode-hint { display:none; }        /* 窄屏放不下，模式徽标已经说明了来源 */
  .feed-strip { margin-left:0; }      /* 换行后不该再被推到最右 */
  .main-area > :last-child { padding:12px 12px 76px; }
}

/* 页面内容区 */
.main-area > :last-child { padding:24px 32px;flex:1;overflow-y:auto; }

/* ── 通用组件 ─────────────────────────────────────────────── */
.page-header { display:flex;align-items:flex-end;justify-content:space-between;margin-bottom:24px; }
.page-title  { font-family:var(--font-ttl);font-size:32px;letter-spacing:3px;color:var(--amber);line-height:1; }
.page-subtitle { font-size:12px;color:var(--text-dim);font-family:var(--font-num);letter-spacing:1px;margin-top:4px; }

.card { background:var(--bg-card);border:1px solid var(--border);border-radius:var(--radius);position:relative;box-shadow:var(--shadow);transition:background .25s,border-color .25s; }
.card::before { content:'';position:absolute;top:0;left:0;right:0;height:1px;background:linear-gradient(90deg,transparent,var(--amber-dim),transparent);opacity:.4; }
.card-header { display:flex;align-items:center;justify-content:space-between;padding:14px 20px;border-bottom:1px solid var(--border);font-family:var(--font-num);font-size:10px;letter-spacing:2px;color:var(--text-dim);text-transform:uppercase; }
.card-body { padding:20px; }

.num     { font-family:var(--font-num); }
.profit  { color:var(--red); }
.loss    { color:var(--green); }
.neutral { color:var(--text); }
.amber   { color:var(--amber); }

.btn { display:inline-flex;align-items:center;gap:6px;padding:8px 16px;border-radius:6px;font-size:13px;font-family:var(--font-ui);cursor:pointer;border:none;transition:all .2s;font-weight:500;letter-spacing:.3px; }
/* 亮色下 `.btn` 没有自己的底色，会落到浏览器默认按钮色（浅灰），与白卡片几乎同色；
   这里只补亮色的底，暗色仍走原生按钮色（tokens.css 里 color-scheme: dark） */
[data-theme="light"] .btn:not(.btn-primary) { background: var(--bg3); }
.btn-primary { background:var(--amber);color:#000; }
.btn-primary:hover { filter:brightness(1.1);transform:translateY(-1px); }
.btn-primary:disabled { opacity:.5;cursor:not-allowed;transform:none; }
.btn-ghost { background:transparent;border:1px solid var(--border);color:var(--text-dim); }
.btn-ghost:hover { border-color:var(--amber);color:var(--amber); }

.tag { display:inline-flex;align-items:center;padding:2px 8px;border-radius:4px;font-size:11px;font-family:var(--font-num);font-weight:500;letter-spacing:.5px;white-space:nowrap; }
.tag-buy      { background:rgba(255,61,110,0.15); color:var(--red);      border:1px solid rgba(255,61,110,0.3); }
.tag-sell     { background:rgba(0,229,160,0.12);  color:var(--green);    border:1px solid rgba(0,229,160,0.3); }
.tag-hold     { background:rgba(200,212,232,0.08);color:var(--text-dim); border:1px solid var(--border); }
.tag-pass     { background:rgba(0,229,160,0.12);  color:var(--green);    border:1px solid rgba(0,229,160,0.3); }
.tag-block    { background:rgba(240,165,0,0.12);  color:var(--amber);    border:1px solid rgba(240,165,0,0.3); }
.tag-filled   { background:rgba(0,229,160,0.12);  color:var(--green);    border:1px solid rgba(0,229,160,0.3); }
.tag-rejected { background:rgba(255,61,110,0.12); color:var(--red);      border:1px solid rgba(255,61,110,0.3); }
.tag-pending  { background:rgba(240,165,0,0.12);  color:var(--amber);    border:1px solid rgba(240,165,0,0.3); }

[data-tip] { position:relative;cursor:default; }
[data-tip]::after { content:attr(data-tip);position:absolute;bottom:calc(100% + 8px);left:50%;transform:translateX(-50%);background:var(--bg3);border:1px solid var(--border);color:var(--text);font-size:11px;font-family:var(--font-num);white-space:nowrap;padding:5px 10px;border-radius:5px;pointer-events:none;opacity:0;transition:opacity .2s;z-index:9999;letter-spacing:.3px; }
[data-tip]:hover::after { opacity:1; }

.data-table { width:100%;border-collapse:collapse; }
.data-table th { font-family:var(--font-num);font-size:10px;letter-spacing:2px;color:var(--text-dim);text-transform:uppercase;text-align:left;padding:10px 16px;border-bottom:1px solid var(--border);font-weight:400; }
.data-table td { padding:12px 16px;font-size:13px;border-bottom:1px solid rgba(240,165,0,0.04); }
.data-table tr:last-child td { border-bottom:none; }
.data-table tr:hover td { background:rgba(240,165,0,0.02); }

.grid-2 { display:grid;grid-template-columns:1fr 1fr;gap:16px; }
.grid-3 { display:grid;grid-template-columns:1fr 1fr 1fr;gap:16px; }
.grid-4 { display:grid;grid-template-columns:repeat(4,1fr);gap:16px; }

/* 窄屏收拢列数。Dashboard 用内联 style 覆盖过 gridTemplateColumns，
   所以这里必须 !important 才压得住，否则手机上仍是 5 列、横向溢出 */
@media (max-width:1000px) {
  .grid-3, .grid-4 { grid-template-columns:repeat(2,1fr) !important; }
}
/* 平板上先收一层：估值/量比这类"详情里也看得到"的列让位，免得卡片内横向拖 */
@media (max-width:900px) {
  .hide-md { display:none !important; }
}
@media (max-width:640px) {
  .grid-2, .grid-3, .grid-4 { grid-template-columns:1fr !important; gap:12px; }
  /* 手机上只留能一眼看懂的列，其余在详情里看；避免每行都要横向拖 */
  .hide-sm { display:none !important; }
  /* 只有手机才收的列（平板上保留） */
  .hide-xs { display:none !important; }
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
.cfg-label { display:block;font-size:11px;font-family:var(--font-num);letter-spacing:1.5px;color:var(--text-dim);text-transform:uppercase;margin-bottom:6px;cursor:default; }
.cfg-input { width:100%;background:var(--bg);border:1px solid var(--border);border-radius:6px;padding:9px 12px;color:var(--text);font-family:var(--font-num);font-size:13px;outline:none;transition:border-color .2s; }
.cfg-input:focus { border-color:var(--amber); }
.risk-row { display:flex;align-items:center;gap:8px; }
.risk-row .cfg-input { flex:1; }
.unit { font-family:var(--font-num);font-size:13px;color:var(--amber);flex-shrink:0; }

.fade-enter-active,.fade-leave-active { transition:opacity .18s ease; }
.fade-enter-from,.fade-leave-to { opacity:0; }

.empty-state { padding:48px;text-align:center;color:var(--text-dim);font-family:var(--font-num);font-size:12px;letter-spacing:2px; }
.empty-state .empty-icon { font-size:32px;margin-bottom:12px;opacity:.3; }

::-webkit-scrollbar { width:5px;height:5px; }
::-webkit-scrollbar-track { background:transparent; }
::-webkit-scrollbar-thumb { background:rgba(240,165,0,0.2);border-radius:3px; }

/* 侧边栏进度 */
.sidebar-progress {
  margin:0 12px 8px;padding:8px 10px;
  background:rgba(240,165,0,0.06);border:1px solid rgba(240,165,0,0.2);
  border-radius:6px;cursor:pointer;
}
.sp-bar { height:3px;background:rgba(255,255,255,0.08);border-radius:2px;overflow:hidden;margin-bottom:4px; }
.sp-fill { height:100%;background:var(--amber);transition:width .5s ease;border-radius:2px; }
.sp-text { font-size:10px;color:var(--amber);font-family:var(--font-num);letter-spacing:.5px; }

@keyframes pulse { 0%,100%{opacity:1} 50%{opacity:.5} }
@keyframes blink { 0%,100%{opacity:1} 50%{opacity:.4} }
</style>
