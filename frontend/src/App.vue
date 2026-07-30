<template>
  <div class="terminal-root">
    <div class="bg-grid"></div>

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
          @click="modeStore.setMode('sim')">
          <span class="mode-dot sim"></span>模拟
        </button>
        <button class="mode-btn" :class="{ active: modeStore.mode === 'real' }"
          @click="modeStore.setMode('real')">
          <span class="mode-dot real"></span>实盘
        </button>
      </div>

      <nav class="nav-menu">
        <router-link v-for="item in navItems" :key="item.path"
          :to="item.path" class="nav-item" :class="{ active: $route.path === item.path }">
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

        <!-- 行情源被限流时才出现：否则数据停更却看不出原因 -->
        <div v-if="feedBlocked.length" class="feed-strip" @click="$router.push('/settings')"
             :data-tip="feedTip">
          <span class="fs-icon">⚠</span>
          <span class="fs-text">行情源限流中</span>
          <span class="fs-detail">{{ feedBlocked.length }} 个接口熔断 · 最快 {{ feedRetry }}s 后重试</span>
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
import { ref, onMounted, onUnmounted } from 'vue'
import { createWS, api } from './api'
import { usePortfolioStore } from './stores/portfolio'
import { useThemeStore } from './stores/theme'
import { useModeStore } from './stores/mode'
import { useProgressStore } from './stores/progress'
import { useToastStore } from './stores/toast'
import { computed } from 'vue'
import HelpBubble from './components/HelpBubble.vue'
import ToastHost from './components/ToastHost.vue'

const wsConnected   = ref(false)
const currentTime   = ref('')
const store         = usePortfolioStore()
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
  const stageLabel = data.stage === 'screening' ? '选股' : '分析'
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
  { path: '/positions', icon: '◫', label: '持仓' },
  { path: '/quote',     icon: '◪', label: '行情' },
  { path: '/signals',   icon: '◉', label: '信号' },
  { path: '/orders',    icon: '◳', label: '订单' },
  { path: '/screening', icon: '◈', label: '选股' },
  { path: '/trade',     icon: '◆', label: '交易' },
  { path: '/stats',     icon: '◧', label: '统计' },
  { path: '/backtest',  icon: '◱', label: '回测' },
  { path: '/strategy',  icon: '⚙', label: '策略' },
  { path: '/logs',      icon: '≣', label: '日志' },
  { path: '/settings',  icon: '◐', label: '配置' },
]

const stripStageLabel = computed(() => {
  const c = progressStore.current
  if (!c) return ''
  const m = c.mode === 'real' ? '实盘' : '模拟'
  return c.stage === 'screening' ? `${m}·选股中` : `${m}·分析中`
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

const feedTip = computed(() => {
  const names = feedBlocked.value.map(([n]) => n).join('、')
  return `${names} 正被行情源限流，已暂停请求以免延长封禁。`
    + `期间 K 线走 BaoStock 兜底、资金流因子缺失。点击去配置页看详情`
})

async function loadFeedStatus() {
  try {
    const r = await fetch('/api/feed/status')
    feedStatus.value = await r.json()
  } catch {}
}

let timer = null
let feedTimer = null
onMounted(async () => {
  store.fetch()
  loadFeedStatus()
  feedTimer = setInterval(loadFeedStatus, 30000)   // 30s 一次，够了
  // 加载历史进度
  try {
    const res = await fetch('/api/progress')
    const data = await res.json()
    if (data.current) progressStore.update(data.current)
    progressStore.loadHistory(data.history || [])
  } catch {}

  const ws = createWS(msg => {
    if (msg.type === 'refresh' || msg.type === 'signal' || msg.type === 'price_update') {
      store.fetch()
      if (msg.type === 'price_update') store.triggerPriceUpdate()
    }
    if (msg.type === 'progress') {
      progressStore.update(msg.data)
      if (msg.data?.status === 'done') notifyDone(msg.data)
    }
  })
  ws.onopen  = () => { wsConnected.value = true }
  ws.onclose = () => { wsConnected.value = false }
  const tick = () => { currentTime.value = new Date().toLocaleTimeString('zh-CN', { hour12: false }) }
  tick(); timer = setInterval(tick, 1000)
})
onUnmounted(() => {
  clearInterval(timer)
  clearInterval(feedTimer)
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

.terminal-root { display:flex; height:100vh; overflow:hidden; }
.bg-grid {
  position:fixed; inset:0; z-index:0; pointer-events:none;
  background-image: linear-gradient(rgba(240,165,0,0.025) 1px,transparent 1px),
                    linear-gradient(90deg,rgba(240,165,0,0.025) 1px,transparent 1px);
  background-size:40px 40px;
}
[data-theme="light"] .bg-grid {
  background-image: linear-gradient(rgba(30,60,120,0.04) 1px,transparent 1px),
                    linear-gradient(90deg,rgba(30,60,120,0.04) 1px,transparent 1px);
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
.fs-detail { color:var(--text-dim);font-family:var(--font-num);white-space:nowrap; }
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
